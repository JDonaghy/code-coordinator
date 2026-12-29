"""Tests for `coord.reconcile.reconcile_stacked_children` (#4489 tranche 3)
— the sweep that decides, per stacked row, whether its parent landed,
moved, or closed without merging, and carries out the resulting
`coord.branch_model.StackedChildPlan` (or hands a rebase conflict to the
existing conflict-fix dispatch path).

The actual git rebase mechanics (`coord.merge_queue.
apply_stacked_child_plan`) are covered separately with real git fixtures
in `tests/test_merge_queue_stack_rebase_4491.py` — these tests stub it out
to pin down the SWEEP's own decision wiring: which plan it derives from
which live facts, and what it does with each plan's outcome.
"""

from __future__ import annotations

import pytest

from coord.config import Config
from coord.merge_queue import StackRebaseResult
from coord.models import Assignment, Board, Repo
from coord.reconcile import reconcile_stacked_children


@pytest.fixture
def config() -> Config:
    return Config(
        repos=[
            Repo(name="acme", github="acme/acme", default_branch="main"),
        ],
        machines=[],
    )


def _child_work(
    *, stacked_on: str = "acme#10@deadbeef", issue_number: int = 11,
    branch: str = "issue-11-child", status: str = "done",
) -> Assignment:
    return Assignment(
        machine_name="laptop", repo_name="acme", issue_number=issue_number,
        issue_title="child", status=status, assignment_id="child-1",
        branch=branch, type="work", stacked_on=stacked_on,
        dispatched_at=100.0,
    )


def _parent_work(
    *, issue_number: int = 10, branch: str = "issue-10-parent",
    status: str = "done", dispatched_at: float = 50.0,
) -> Assignment:
    return Assignment(
        machine_name="laptop", repo_name="acme", issue_number=issue_number,
        issue_title="parent", status=status, assignment_id="parent-1",
        branch=branch, type="work", dispatched_at=dispatched_at,
    )


def _patch_drive_queue_row(monkeypatch, stacked_on: str | None):
    from coord import state

    calls: list[tuple] = []
    if stacked_on is None:
        monkeypatch.setattr(state, "get_drive_queue_entry", lambda repo, issue: None)
    else:
        monkeypatch.setattr(
            state, "get_drive_queue_entry",
            lambda repo, issue: {"stacked_on": stacked_on},
        )

    def _update(repo, issue, **fields):
        calls.append((repo, issue, fields))
        return True

    monkeypatch.setattr(state, "update_drive_queue_entry", _update)
    return calls


class TestReconcileStackedChildrenNoop:
    def test_no_stacked_rows_is_a_noop(self, config: Config) -> None:
        board = Board(active=[], completed=[_parent_work()])
        assert reconcile_stacked_children(board, config) == []

    def test_parent_still_open_head_unchanged_is_a_noop(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord import github_ops, merge_queue as mq

        child = _child_work(stacked_on="acme#10@parentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        _patch_drive_queue_row(monkeypatch, "acme#10@parentsha")
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: set())
        monkeypatch.setattr(
            mq, "_stacked_parent_landed_live", lambda *a, **k: False,
        )
        monkeypatch.setattr(github_ops, "get_issue_state", lambda *a, **k: "open")
        monkeypatch.setattr(
            github_ops, "get_branch_sha", lambda *a, **k: "parentsha",
        )
        assert reconcile_stacked_children(board, config) == []


class TestReconcileStackedChildrenLand:
    def test_parent_merged_lands_and_clears_stacked_on(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord import merge_queue as mq

        child = _child_work(stacked_on="acme#10@parentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        calls = _patch_drive_queue_row(monkeypatch, "acme#10@parentsha")
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: {("acme", 10)})

        applied = {}

        def _fake_apply(plan, **kwargs):
            applied["plan"] = plan
            applied["kwargs"] = kwargs
            return StackRebaseResult(
                ok=True, conflict=False, old_head_sha="old", new_head_sha="new",
                content_identical=True, reaffirmed_review_id=None,
                detail="rebased and pushed",
            )

        monkeypatch.setattr(mq, "apply_stacked_child_plan", _fake_apply)

        actions = reconcile_stacked_children(board, config)

        assert applied["plan"].action == "land"
        assert applied["plan"].old_parent_sha == "parentsha"
        assert applied["kwargs"]["branch"] == "issue-11-child"
        assert calls == [("acme", 11, {"stacked_on": ""})]
        assert any("land acme#11" in a for a in actions)

    def test_out_of_band_merge_also_lands(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#4498's live fallback — a parent merged OUTSIDE the queue — must
        also clear a stacked child, not just a `merged_issue_keys` hit."""
        from coord import merge_queue as mq

        child = _child_work(stacked_on="acme#10@parentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        calls = _patch_drive_queue_row(monkeypatch, "acme#10@parentsha")
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: set())
        monkeypatch.setattr(mq, "_stacked_parent_landed_live", lambda *a, **k: True)
        monkeypatch.setattr(
            mq, "apply_stacked_child_plan",
            lambda plan, **kw: StackRebaseResult(
                True, False, "old", "new", True, None, "ok",
            ),
        )

        reconcile_stacked_children(board, config)
        assert calls == [("acme", 11, {"stacked_on": ""})]

    def test_dry_run_reports_without_mutating(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord import merge_queue as mq

        child = _child_work(stacked_on="acme#10@parentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        calls = _patch_drive_queue_row(monkeypatch, "acme#10@parentsha")
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: {("acme", 10)})

        def _must_not_be_called(*a, **k):
            raise AssertionError("apply_stacked_child_plan must not run under dry_run")

        monkeypatch.setattr(mq, "apply_stacked_child_plan", _must_not_be_called)

        actions = reconcile_stacked_children(board, config, dry_run=True)
        assert calls == []
        assert any("[dry-run]" in a for a in actions)


class TestReconcileStackedChildrenIdempotent:
    """A cleared `stacked_on` must stick — the second tick must derive no
    plan at all, even though the Assignment's own `stacked_on` attribute is
    frozen at dispatch time and still reads the old (pre-land) value."""

    def test_second_tick_with_cleared_row_is_a_noop(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord import merge_queue as mq

        child = _child_work(stacked_on="acme#10@parentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: {("acme", 10)})

        def _fake_apply(plan, **kwargs):
            return StackRebaseResult(
                ok=True, conflict=False, old_head_sha="old", new_head_sha="new",
                content_identical=True, reaffirmed_review_id=None,
                detail="rebased and pushed",
            )

        monkeypatch.setattr(mq, "apply_stacked_child_plan", _fake_apply)

        # First tick: the row doesn't exist yet, so it falls back to the
        # Assignment's frozen value, derives "land", and the row write at
        # the end of the sweep records the cleared value.
        calls_1 = _patch_drive_queue_row(monkeypatch, None)
        actions_1 = reconcile_stacked_children(board, config)
        assert calls_1 == [("acme", 11, {"stacked_on": ""})]
        assert any("land acme#11" in a for a in actions_1)

        # Second tick: the row now EXISTS with its `stacked_on` cleared to
        # "". The Assignment on board is unchanged (still the old frozen
        # "acme#10@parentsha") — only the live row reflects the land. The
        # sweep must read the row's own empty value as authoritative and
        # derive no plan at all, rather than falling back to the stale
        # Assignment and re-running "land" forever.
        def _must_not_be_called(*a, **k):
            raise AssertionError("apply_stacked_child_plan must not re-run")

        monkeypatch.setattr(mq, "apply_stacked_child_plan", _must_not_be_called)
        calls_2 = _patch_drive_queue_row(monkeypatch, "")
        actions_2 = reconcile_stacked_children(board, config)
        assert calls_2 == []
        assert actions_2 == []

    def test_own_issue_already_merged_is_skipped(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Even if the drive-queue row's own bookkeeping write never landed
        (so its `stacked_on` is still the old non-empty value), a candidate
        whose own PR has already merged must be skipped outright — it has
        nothing left to restack, land, or unstack, and replaying its
        already-merged commits onto a moved-on base is actively harmful."""
        from coord import merge_queue as mq

        child = _child_work(stacked_on="acme#10@parentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        # The CHILD's own issue (acme#11) is already merged — not the
        # parent's.
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: {("acme", 11)})
        calls = _patch_drive_queue_row(monkeypatch, "acme#10@parentsha")

        def _must_not_be_called(*a, **k):
            raise AssertionError("apply_stacked_child_plan must not run for a merged child")

        monkeypatch.setattr(mq, "apply_stacked_child_plan", _must_not_be_called)

        actions = reconcile_stacked_children(board, config)
        assert calls == []
        assert actions == []


class TestReconcileStackedChildrenRestack:
    def test_parent_moved_restacks_and_updates_stacked_on(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord import github_ops, merge_queue as mq

        child = _child_work(stacked_on="acme#10@oldparentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        calls = _patch_drive_queue_row(monkeypatch, "acme#10@oldparentsha")
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: set())
        monkeypatch.setattr(mq, "_stacked_parent_landed_live", lambda *a, **k: False)
        monkeypatch.setattr(github_ops, "get_issue_state", lambda *a, **k: "open")
        monkeypatch.setattr(
            github_ops, "get_branch_sha", lambda *a, **k: "newparentsha",
        )

        applied = {}

        def _fake_apply(plan, **kwargs):
            applied["plan"] = plan
            return StackRebaseResult(True, False, "old", "new", False, None, "ok")

        monkeypatch.setattr(mq, "apply_stacked_child_plan", _fake_apply)

        reconcile_stacked_children(board, config)

        assert applied["plan"].action == "restack"
        assert applied["plan"].new_base_ref == "newparentsha"
        assert calls == [("acme", 11, {"stacked_on": "acme#10@newparentsha"})]


class TestReconcileStackedChildrenUnstack:
    def test_parent_closed_without_merging_unstacks(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord import github_ops, merge_queue as mq

        child = _child_work(stacked_on="acme#10@parentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        calls = _patch_drive_queue_row(monkeypatch, "acme#10@parentsha")
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: set())
        monkeypatch.setattr(mq, "_stacked_parent_landed_live", lambda *a, **k: False)
        monkeypatch.setattr(github_ops, "get_issue_state", lambda *a, **k: "closed")

        applied = {}

        def _fake_apply(plan, **kwargs):
            applied["plan"] = plan
            return StackRebaseResult(True, False, "old", "new", True, None, "ok")

        monkeypatch.setattr(mq, "apply_stacked_child_plan", _fake_apply)

        reconcile_stacked_children(board, config)

        assert applied["plan"].action == "unstack"
        assert calls == [("acme", 11, {"stacked_on": ""})]


class TestReconcileStackedChildrenConflict:
    def test_conflict_dispatches_conflict_fix_and_leaves_stacked_on_alone(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord import conflict_fix, merge_queue as mq

        child = _child_work(stacked_on="acme#10@parentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        calls = _patch_drive_queue_row(monkeypatch, "acme#10@parentsha")
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: {("acme", 10)})
        monkeypatch.setattr(
            mq, "apply_stacked_child_plan",
            lambda plan, **kw: StackRebaseResult(
                False, True, "old", None, False, None, "rebase conflicted",
            ),
        )

        dispatched = {}

        def _fake_dispatch(entry, board_arg, config_arg):
            dispatched["entry"] = entry
            return Assignment(
                machine_name="laptop", repo_name="acme", issue_number=11,
                issue_title="fix", assignment_id="fix-1", type="conflict-fix",
            )

        monkeypatch.setattr(conflict_fix, "dispatch_conflict_fix", _fake_dispatch)

        actions = reconcile_stacked_children(board, config)

        assert calls == []  # stacked_on untouched — nothing landed yet
        assert dispatched["entry"].branch == "issue-11-child"
        assert "STACKED on acme#10" in dispatched["entry"].error
        assert "git rebase --onto" in dispatched["entry"].error
        assert any("dispatched conflict-fix" in a for a in actions)
        # `target_branch` is the row's own base branch — a real, resolvable
        # ref `coord.conflict_fix`'s briefing can interpolate into
        # `git pull --rebase origin {target_branch}` — never
        # `plan.new_base_ref`, which for a "restack" plan is a bare sha.
        assert dispatched["entry"].target_branch == "main"

    def test_conflict_on_restack_hands_off_the_branch_not_the_parent_sha(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A restack's `new_base_ref` is the parent's new head SHA, not a
        branch — the conflict hand-off must still carry the row's own
        base branch in `target_branch`, not that sha."""
        from coord import conflict_fix, github_ops, merge_queue as mq

        child = _child_work(stacked_on="acme#10@oldparentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        _patch_drive_queue_row(monkeypatch, "acme#10@oldparentsha")
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: set())
        monkeypatch.setattr(mq, "_stacked_parent_landed_live", lambda *a, **k: False)
        monkeypatch.setattr(github_ops, "get_issue_state", lambda *a, **k: "open")
        monkeypatch.setattr(github_ops, "get_branch_sha", lambda *a, **k: "newparentsha")
        monkeypatch.setattr(
            mq, "apply_stacked_child_plan",
            lambda plan, **kw: StackRebaseResult(
                False, True, "old", None, False, None, "rebase conflicted",
            ),
        )

        dispatched = {}

        def _fake_dispatch(entry, board_arg, config_arg):
            dispatched["entry"] = entry
            return Assignment(
                machine_name="laptop", repo_name="acme", issue_number=11,
                issue_title="fix", assignment_id="fix-1", type="conflict-fix",
            )

        monkeypatch.setattr(conflict_fix, "dispatch_conflict_fix", _fake_dispatch)

        reconcile_stacked_children(board, config)

        assert dispatched["entry"].target_branch == "main"
        assert "newparentsha" in dispatched["entry"].error

    def test_no_capable_machine_reports_decline(
        self, config: Config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord import conflict_fix, merge_queue as mq

        child = _child_work(stacked_on="acme#10@parentsha")
        parent = _parent_work()
        board = Board(active=[], completed=[child, parent])
        _patch_drive_queue_row(monkeypatch, "acme#10@parentsha")
        monkeypatch.setattr(mq, "merged_issue_keys", lambda: {("acme", 10)})
        monkeypatch.setattr(
            mq, "apply_stacked_child_plan",
            lambda plan, **kw: StackRebaseResult(
                False, True, "old", None, False, None, "rebase conflicted",
            ),
        )
        monkeypatch.setattr(conflict_fix, "dispatch_conflict_fix", lambda *a, **k: None)

        actions = reconcile_stacked_children(board, config)
        assert any("could not dispatch conflict-fix" in a for a in actions)


class TestTickStackedSweepBestEffort:
    """The drive-queue tick's stacked-child sweep never takes the tick down."""

    def test_unloadable_config_does_not_exit(self, monkeypatch):
        from coord.commands import _common
        from coord.commands import drive_queue as dq
        from coord.config import ConfigError

        monkeypatch.setattr("coord.board_service.resolve", lambda: None)

        def _boom(*_a, **_kw):
            raise ConfigError("no coordinator.yml")

        monkeypatch.setattr(_common, "resolve_and_load_config", _boom)
        called: list[object] = []
        monkeypatch.setattr(
            "coord.reconcile.reconcile_stacked_children",
            lambda *a, **kw: called.append(a) or [],
        )

        dq._reconcile_stacked_children_best_effort(None)

        assert called == []

    def test_thin_client_skips_the_local_board(self, monkeypatch):
        from coord.commands import drive_queue as dq

        monkeypatch.setattr("coord.board_service.resolve", lambda: object())

        def _forbidden():
            raise AssertionError("thin client must not read the local board")

        monkeypatch.setattr("coord.state.load_board", _forbidden)
        dq._reconcile_stacked_children_best_effort(None)

    def test_runs_the_sweep_and_echoes_its_lines(self, monkeypatch, capsys, config):
        from coord.commands import _common
        from coord.commands import drive_queue as dq

        monkeypatch.setattr("coord.board_service.resolve", lambda: None)
        monkeypatch.setattr(_common, "resolve_and_load_config", lambda _p: config)
        monkeypatch.setattr("coord.state.load_board", lambda: Board())
        monkeypatch.setattr(
            "coord.reconcile.reconcile_stacked_children",
            lambda board, cfg: ["restacked repo#2 onto repo#1"],
        )

        dq._reconcile_stacked_children_best_effort(None)

        assert "(stacked-child: restacked repo#2 onto repo#1)" in capsys.readouterr().out
