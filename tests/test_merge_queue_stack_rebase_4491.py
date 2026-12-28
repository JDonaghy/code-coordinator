"""Tests for the stacked-child rebase mechanics (#4489 tranche 3):

- `coord.merge_queue.apply_stacked_child_plan` — the real local-git
  `git rebase --onto` + force-with-lease push that carries out a
  `coord.branch_model.StackedChildPlan` ("land"/"restack"/"unstack")
  against a stacked row's actual branch, plus the #1475-style
  content-identical review carry-forward.
- `coord.merge_queue.stacked_rebase_pending_reason` — the merge-gate
  check that a merged parent alone does not clear until this row's own
  rebase has actually landed.

Real-git fixtures mirror `tests/test_tranche_merge_4201.py`'s own
bare-origin-plus-checkout pattern.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coord.branch_model import StackedChildPlan
from coord.merge_queue import (
    QueuedMerge,
    apply_stacked_child_plan,
    stacked_rebase_pending_reason,
)
from coord.models import Assignment


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
    )


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "main"], path)
    _git(["config", "user.email", "t@t.com"], path)
    _git(["config", "user.name", "Test"], path)


def _rev_parse(path: Path, ref: str) -> str:
    return _git(["rev-parse", ref], path).stdout.strip()


def _build_stack_fleet(tmp_path: Path) -> tuple[Path, Path, str, str, str]:
    """Bare ``origin`` plus a local checkout with:

    - ``main`` — one base commit.
    - ``issue-10-parent`` — one commit on top of ``main``, editing
      ``parent.txt``.
    - ``issue-11-child`` — branched off ``issue-10-parent``, one more
      commit editing a SEPARATE file, ``child.txt`` (never touches
      anything the parent's own commit touched, so every rebase below is
      conflict-free unless a test deliberately engineers one).

    Returns ``(checkout, origin, base_sha, parent_sha, child_sha)``.
    """
    seed = tmp_path / "seed"
    origin = tmp_path / "origin.git"
    checkout = tmp_path / "checkout"

    _init_repo(seed)
    (seed / "base.txt").write_text("base\n")
    _git(["add", "."], seed)
    _git(["commit", "-qm", "base"], seed)
    base_sha = _rev_parse(seed, "HEAD")

    _git(["checkout", "-qb", "issue-10-parent"], seed)
    (seed / "parent.txt").write_text("parent work\n")
    _git(["add", "."], seed)
    _git(["commit", "-qm", "parent work"], seed)
    parent_sha = _rev_parse(seed, "HEAD")

    _git(["checkout", "-qb", "issue-11-child"], seed)
    (seed / "child.txt").write_text("child work\n")
    _git(["add", "."], seed)
    _git(["commit", "-qm", "child work"], seed)
    child_sha = _rev_parse(seed, "HEAD")

    subprocess.run(
        ["git", "clone", "-q", "--bare", str(seed), str(origin)],
        check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(checkout)],
        check=True, capture_output=True, text=True,
    )
    _git(["config", "user.email", "t@t.com"], checkout)
    _git(["config", "user.name", "Test"], checkout)
    return checkout, origin, base_sha, parent_sha, child_sha


class _FakeConfig:
    """Minimal stand-in — `apply_stacked_child_plan` only ever calls
    `local_repo_dir(config, repo_name)`, and the test injects that
    callable directly, so this never needs to be a real `Config`."""


def _local_repo_dir(checkout: Path):
    return lambda config, repo_name: checkout


class TestApplyStackedChildPlanLand:
    @pytest.fixture(autouse=True)
    def _isolated_coord_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("coord.state.COORD_DIR", tmp_path / "coord-state")

    def test_clean_rebase_onto_merged_parent_is_content_identical(
        self, tmp_path: Path,
    ) -> None:
        checkout, origin, base_sha, parent_sha, child_sha = _build_stack_fleet(tmp_path)

        # Simulate the parent landing: `main` fast-forwards to the
        # parent's own commit, PLUS one more unrelated commit (another
        # sibling that merged afterward) — so rebasing the child onto
        # `main`'s current tip genuinely replays its commit onto a NEW
        # parent, rather than a no-op "already there" rebase.
        _git(["checkout", "-qb", "main-landed", parent_sha], checkout)
        (checkout / "sibling.txt").write_text("another sibling landed too\n")
        _git(["add", "."], checkout)
        _git(["commit", "-qm", "sibling work"], checkout)
        _git(["push", "origin", "main-landed:refs/heads/main"], checkout)

        plan = StackedChildPlan(
            action="land", parent_repo="acme", parent_issue=10,
            old_parent_sha=parent_sha, new_base_ref="main",
            target_branch="main", new_stacked_on=None,
            reason="parent acme#10 merged",
        )
        result = apply_stacked_child_plan(
            plan,
            assignment_id="child-work-1",
            repo_name="acme",
            repo_github="acme/acme",
            branch="issue-11-child",
            board=None,
            config=_FakeConfig(),
            local_repo_dir=_local_repo_dir(checkout),
        )

        assert result.ok, result.detail
        assert not result.conflict
        assert result.content_identical
        assert result.old_head_sha == child_sha
        assert result.new_head_sha is not None
        assert result.new_head_sha != child_sha

        # The pushed branch now has exactly ONE commit over `main` — the
        # child's own — never the parent's (dropped), never two commits.
        _git(["fetch", "origin"], checkout)
        count = _git(
            ["rev-list", "--count", "origin/main..origin/issue-11-child"], checkout,
        ).stdout.strip()
        assert count == "1"
        remote_sha = _git(["rev-parse", "origin/issue-11-child"], checkout).stdout.strip()
        assert remote_sha == result.new_head_sha

    def test_rebase_conflict_is_reported_and_nothing_is_pushed(
        self, tmp_path: Path,
    ) -> None:
        checkout, origin, base_sha, parent_sha, child_sha = _build_stack_fleet(tmp_path)

        # Engineer a conflict: the child ALSO edits `base.txt` (the same
        # file/line the new `main` tip is about to change underneath it).
        seed_child = checkout
        _git(["fetch", "origin"], seed_child)
        _git(["checkout", "-q", "issue-11-child"], seed_child)
        (seed_child / "base.txt").write_text("child changed base\n")
        _git(["add", "."], seed_child)
        _git(["commit", "-qm", "child also touches base.txt"], seed_child)
        moved_child_sha = _rev_parse(seed_child, "HEAD")
        _git(["push", "origin", "issue-11-child"], seed_child)

        # `main` moves with a CONFLICTING edit to the same line.
        _git(["checkout", "-q", "main"], seed_child)
        (seed_child / "base.txt").write_text("main changed base differently\n")
        _git(["add", "."], seed_child)
        _git(["commit", "-qm", "main diverges"], seed_child)
        _git(["push", "origin", "main"], seed_child)
        _git(["checkout", "-q", "issue-11-child"], seed_child)

        plan = StackedChildPlan(
            action="land", parent_repo="acme", parent_issue=10,
            old_parent_sha=parent_sha, new_base_ref="main",
            target_branch="main", new_stacked_on=None,
            reason="parent acme#10 merged",
        )
        result = apply_stacked_child_plan(
            plan,
            assignment_id="child-work-1",
            repo_name="acme",
            repo_github="acme/acme",
            branch="issue-11-child",
            board=None,
            config=_FakeConfig(),
            local_repo_dir=_local_repo_dir(checkout),
        )

        assert not result.ok
        assert result.conflict
        assert "conflicted" in result.detail

        # Nothing was pushed — the remote branch is exactly where the
        # setup left it.
        _git(["fetch", "origin"], checkout)
        remote_sha = _git(["rev-parse", "origin/issue-11-child"], checkout).stdout.strip()
        assert remote_sha == moved_child_sha

    def test_no_local_checkout_declines_gracefully(self) -> None:
        plan = StackedChildPlan(
            action="land", parent_repo="acme", parent_issue=10,
            old_parent_sha="deadbeef", new_base_ref="main",
            target_branch="main", new_stacked_on=None,
            reason="parent acme#10 merged",
        )
        result = apply_stacked_child_plan(
            plan,
            assignment_id="child-work-1",
            repo_name="acme",
            repo_github="acme/acme",
            branch="issue-11-child",
            board=None,
            config=_FakeConfig(),
            local_repo_dir=lambda config, repo_name: None,
        )
        assert not result.ok
        assert not result.conflict
        assert "no local repo checkout" in result.detail


class TestStackedRebasePendingReason:
    def test_none_when_not_stacked(self) -> None:
        a = Assignment(
            machine_name="m", repo_name="acme", issue_number=11,
            issue_title="t", files_allowed=[], files_forbidden=[], briefing="",
        )
        assert stacked_rebase_pending_reason(a) is None

    def test_none_when_parent_not_merged_yet(self) -> None:
        a = Assignment(
            machine_name="m", repo_name="acme", issue_number=11,
            issue_title="t", files_allowed=[], files_forbidden=[], briefing="",
            stacked_on="acme#10@deadbeef",
        )
        assert stacked_rebase_pending_reason(a) is None

    def test_blocks_when_parent_merged_but_row_unreadable(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import coord.merge_queue as mq_mod

        monkeypatch.setattr(mq_mod, "merged_issue_keys", lambda: {("acme", 10)})
        a = Assignment(
            machine_name="m", repo_name="acme", issue_number=11,
            issue_title="t", files_allowed=[], files_forbidden=[], briefing="",
            stacked_on="acme#10@deadbeef",
        )

        def _raise(*a, **k):
            raise RuntimeError("db unavailable")

        monkeypatch.setattr("coord.state.get_drive_queue_entry", _raise)
        reason = stacked_rebase_pending_reason(a)
        assert reason is not None
        assert "merged" in reason

    def test_blocks_while_live_stacked_on_is_still_set(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import coord.merge_queue as mq_mod

        monkeypatch.setattr(mq_mod, "merged_issue_keys", lambda: {("acme", 10)})
        a = Assignment(
            machine_name="m", repo_name="acme", issue_number=11,
            issue_title="t", files_allowed=[], files_forbidden=[], briefing="",
            stacked_on="acme#10@deadbeef",
        )
        monkeypatch.setattr(
            "coord.state.get_drive_queue_entry",
            lambda repo, issue: {"stacked_on": "acme#10@deadbeef"},
        )
        reason = stacked_rebase_pending_reason(a)
        assert reason is not None
        assert "not yet been rebased" in reason

    def test_clears_once_live_stacked_on_is_empty(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import coord.merge_queue as mq_mod

        monkeypatch.setattr(mq_mod, "merged_issue_keys", lambda: {("acme", 10)})
        a = Assignment(
            machine_name="m", repo_name="acme", issue_number=11,
            issue_title="t", files_allowed=[], files_forbidden=[], briefing="",
            stacked_on="acme#10@deadbeef",
        )
        monkeypatch.setattr(
            "coord.state.get_drive_queue_entry",
            lambda repo, issue: {"stacked_on": ""},
        )
        assert stacked_rebase_pending_reason(a) is None


class TestQueuedMergeStillConstructibleForConflictHandoff:
    """#4491: `coord.reconcile.reconcile_stacked_children` builds a minimal
    `QueuedMerge` to hand a rebase conflict to the existing conflict-fix
    dispatch path — pin that it stays constructible with only the fields
    that path actually needs."""

    def test_minimal_construction(self) -> None:
        entry = QueuedMerge(
            assignment_id="a1", repo_name="acme", repo_github="acme/acme",
            branch="issue-11-child", target_branch="main",
            issue_number=11, issue_title="child",
            error="stacked-child rebase conflict",
        )
        assert entry.branch == "issue-11-child"
        assert entry.error == "stacked-child rebase conflict"
