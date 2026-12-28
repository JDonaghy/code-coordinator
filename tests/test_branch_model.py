"""Unit tests for `coord/branch_model.py` (#934, docs/PIPELINE_V2.md "Git
model") — the develop + feature-branch-per-milestone base-branch resolver.

The whole point of #934's design is that it's OPT-IN and fails open to
today's flat `default_branch` behavior: these tests pin that contract down
so a future change can't silently start routing non-opted-in repos through
a feature branch that doesn't exist.
"""

from __future__ import annotations

from coord.branch_model import (
    ensure_feature_branch_exists,
    feature_branch_name,
    fetch_issue_milestone_number,
    resolve_base_branch,
    resolve_base_branch_for_issue,
)
from coord.models import Repo


def _repo(**kw) -> Repo:
    return Repo(name="api", github="acme/api", **kw)


class TestFeatureBranchName:
    def test_format(self) -> None:
        assert feature_branch_name(42) == "feature/ms-42"


class TestResolveBaseBranch:
    def test_no_develop_branch_falls_back_to_default(self) -> None:
        """Repo never opted in — always default_branch, milestone or not."""
        repo = _repo(default_branch="main")
        assert resolve_base_branch(repo, 42) == "main"
        assert resolve_base_branch(repo, None) == "main"

    def test_develop_branch_but_no_milestone_falls_back_to_default(self) -> None:
        """Repo opted in, but this issue has no milestone — unaffected."""
        repo = _repo(default_branch="main", develop_branch="develop")
        assert resolve_base_branch(repo, None) == "main"

    def test_develop_branch_and_milestone_resolves_feature_branch(self) -> None:
        repo = _repo(default_branch="main", develop_branch="develop")
        assert resolve_base_branch(repo, 42) == "feature/ms-42"

    def test_default_branch_falls_back_to_main_when_unset(self) -> None:
        repo = _repo(default_branch="", develop_branch=None)
        assert resolve_base_branch(repo, None) == "main"

    def test_tolerates_repo_stand_in_missing_develop_branch_attr(self) -> None:
        """Some tests construct a minimal Repo-shaped stand-in that predates
        `develop_branch` — must fail open to default_branch, not AttributeError."""
        class _BareRepo:
            default_branch = "main"

        assert resolve_base_branch(_BareRepo(), 42) == "main"


class TestResolveBaseBranchForIssue:
    def test_derives_milestone_from_issue_dict(self) -> None:
        repo = _repo(default_branch="main", develop_branch="develop")
        issue_data = {"number": 7, "milestone": {"number": 9, "title": "M"}}
        assert resolve_base_branch_for_issue(repo, issue_data) == "feature/ms-9"

    def test_no_milestone_on_issue_falls_back(self) -> None:
        repo = _repo(default_branch="main", develop_branch="develop")
        issue_data = {"number": 7, "milestone": None}
        assert resolve_base_branch_for_issue(repo, issue_data) == "main"


class TestFetchIssueMilestoneNumber:
    def test_returns_milestone_number(self) -> None:
        calls = []

        def fake_get_issue(repo_github, issue_number):
            calls.append((repo_github, issue_number))
            return {"milestone": {"number": 5, "title": "M"}}

        import coord.branch_model as bm
        from unittest.mock import patch

        with patch.object(bm.github_ops, "get_issue", fake_get_issue):
            result = fetch_issue_milestone_number("acme/api", 7)
        assert result == 5
        assert calls == [("acme/api", 7)]

    def test_no_milestone_returns_none(self) -> None:
        import coord.branch_model as bm
        from unittest.mock import patch

        with patch.object(bm.github_ops, "get_issue", lambda *a: {"milestone": None}):
            assert fetch_issue_milestone_number("acme/api", 7) is None

    def test_fails_open_on_gh_error(self) -> None:
        import coord.branch_model as bm
        from unittest.mock import patch

        def boom(*a):
            raise RuntimeError("gh: not authenticated")

        with patch.object(bm.github_ops, "get_issue", boom):
            assert fetch_issue_milestone_number("acme/api", 7) is None

    def test_fails_open_on_gh_timeout(self) -> None:
        """Review finding #2: a `gh` hang past the 30s subprocess timeout
        raises subprocess.TimeoutExpired, NOT RuntimeError — the fail-open
        contract must cover this too, or one slow issue lookup aborts an
        entire dispatch/review/merge/reconcile batch pass."""
        import subprocess
        import coord.branch_model as bm
        from unittest.mock import patch

        def boom(*a):
            raise subprocess.TimeoutExpired(cmd="gh", timeout=30)

        with patch.object(bm.github_ops, "get_issue", boom):
            assert fetch_issue_milestone_number("acme/api", 7) is None

    def test_fails_open_on_malformed_json(self) -> None:
        """Review finding #2: truncated/malformed `gh` output raises
        json.JSONDecodeError from inside github_ops.get_issue — also not a
        RuntimeError, also must fail open."""
        import json
        import coord.branch_model as bm
        from unittest.mock import patch

        def boom(*a):
            raise json.JSONDecodeError("Expecting value", "", 0)

        with patch.object(bm.github_ops, "get_issue", boom):
            assert fetch_issue_milestone_number("acme/api", 7) is None

    def test_cache_avoids_second_call(self) -> None:
        calls = []

        def fake_get_issue(repo_github, issue_number):
            calls.append((repo_github, issue_number))
            return {"milestone": {"number": 5}}

        import coord.branch_model as bm
        from unittest.mock import patch

        cache: dict = {}
        with patch.object(bm.github_ops, "get_issue", fake_get_issue):
            fetch_issue_milestone_number("acme/api", 7, cache=cache)
            fetch_issue_milestone_number("acme/api", 7, cache=cache)
        assert len(calls) == 1


class TestEnsureFeatureBranchExists:
    def test_raises_when_repo_not_opted_in(self) -> None:
        repo = _repo(default_branch="main", develop_branch=None)
        try:
            ensure_feature_branch_exists(repo, 42)
            raise AssertionError("expected ValueError")
        except ValueError:
            pass

    def test_noop_when_branch_already_exists(self) -> None:
        repo = _repo(default_branch="main", develop_branch="develop")
        created = []
        result = ensure_feature_branch_exists(
            repo, 42,
            exists=lambda gh, b: True,
            get_sha=lambda gh, b: (_ for _ in ()).throw(AssertionError("should not fetch sha")),
            create=lambda gh, b, sha: created.append((gh, b, sha)) or True,
        )
        assert result == "feature/ms-42"
        assert created == []

    def test_creates_branch_off_develop_when_missing(self) -> None:
        repo = _repo(default_branch="main", develop_branch="develop")
        created = []
        result = ensure_feature_branch_exists(
            repo, 42,
            exists=lambda gh, b: False,
            get_sha=lambda gh, b: "deadbeef" if b == "develop" else "wrong",
            create=lambda gh, b, sha: created.append((gh, b, sha)) or True,
        )
        assert result == "feature/ms-42"
        assert created == [("acme/api", "feature/ms-42", "deadbeef")]

    def test_raises_when_create_reports_failure(self) -> None:
        """Review finding #1: github_ops.create_remote_branch catches its
        own RuntimeError and returns False on failure rather than raising.
        ensure_feature_branch_exists must check that return value and raise
        itself — otherwise it silently returns a branch name that doesn't
        exist on the remote, and callers relying on `except (ValueError,
        RuntimeError)` (e.g. milestone_dispatch.dispatch_entry) never catch
        the failure."""
        repo = _repo(default_branch="main", develop_branch="develop")
        try:
            ensure_feature_branch_exists(
                repo, 42,
                exists=lambda gh, b: False,
                get_sha=lambda gh, b: "deadbeef",
                create=lambda gh, b, sha: False,
            )
            raise AssertionError("expected RuntimeError")
        except RuntimeError:
            pass


# ── #4489/#4497 branch stacking ─────────────────────────────────────────────

from unittest.mock import patch

from coord.branch_model import (
    StackPrereqFacts,
    gather_stack_prereq_facts,
    resolve_stacking_base,
    resolve_stacking_for_dispatch,
)


def _facts(**kw) -> StackPrereqFacts:
    base = dict(repo="acme", issue=54, branch="issue-54-x", head_sha="deadbeef",
                pr_open=True, approved=True, already_stacked=False)
    base.update(kw)
    return StackPrereqFacts(**base)


class TestStackPrereqFacts:
    def test_in_flight_approved_requires_all_three(self) -> None:
        assert _facts().in_flight_approved is True
        assert _facts(branch="").in_flight_approved is False
        assert _facts(pr_open=False).in_flight_approved is False
        assert _facts(approved=False).in_flight_approved is False

    def test_label_format(self) -> None:
        assert _facts().label == "acme#54@deadbeef"


class TestResolveStackingBase:
    def test_no_unmet_edges_declines(self) -> None:
        assert resolve_stacking_base(unmet_after=[], facts_for=lambda d: _facts()) is None

    def test_more_than_one_unmet_edge_declines(self) -> None:
        assert resolve_stacking_base(
            unmet_after=["acme#54", "acme#55"], facts_for=lambda d: _facts()
        ) is None

    def test_exactly_one_in_flight_approved_edge_stacks(self) -> None:
        result = resolve_stacking_base(unmet_after=["acme#54"], facts_for=lambda d: _facts())
        assert result is not None
        assert result.label == "acme#54@deadbeef"

    def test_not_approved_declines(self) -> None:
        assert resolve_stacking_base(
            unmet_after=["acme#54"], facts_for=lambda d: _facts(approved=False)
        ) is None

    def test_no_open_pr_declines(self) -> None:
        assert resolve_stacking_base(
            unmet_after=["acme#54"], facts_for=lambda d: _facts(pr_open=False)
        ) is None

    def test_already_stacked_declines_one_level_only(self) -> None:
        """#4489's own scope: never chain onto a parent that is itself
        stacked on another parent."""
        assert resolve_stacking_base(
            unmet_after=["acme#54"], facts_for=lambda d: _facts(already_stacked=True)
        ) is None

    def test_facts_for_returning_none_declines(self) -> None:
        assert resolve_stacking_base(unmet_after=["acme#54"], facts_for=lambda d: None) is None


class _Assignment:
    """Minimal `coord.models.Assignment`-shaped stand-in."""

    def __init__(self, **kw) -> None:
        self.repo_name = kw.get("repo_name")
        self.issue_number = kw.get("issue_number")
        self.type = kw.get("type", "work")
        self.branch = kw.get("branch")
        self.assignment_id = kw.get("assignment_id")
        self.dispatched_at = kw.get("dispatched_at", 0.0)
        self.for_issue_number = kw.get("for_issue_number")
        self.status = kw.get("status", "done")
        self.completion_summary = kw.get("completion_summary")


class _Board:
    def __init__(self, active=(), completed=()) -> None:
        self.active = list(active)
        self.completed = list(completed)


class TestGatherStackPrereqFacts:
    def test_already_stacked_dep_short_circuits(self) -> None:
        with patch(
            "coord.state.get_drive_queue_entry",
            lambda repo, issue: {"stacked_on": "other#1@abc"},
        ):
            facts = gather_stack_prereq_facts(
                "acme#54", repo_github_for=lambda r: "acme/api", board=_Board(),
            )
        assert facts is not None
        assert facts.already_stacked is True
        assert facts.in_flight_approved is False

    def test_no_work_assignment_on_board_declines(self) -> None:
        with patch("coord.state.get_drive_queue_entry", lambda repo, issue: None):
            facts = gather_stack_prereq_facts(
                "acme#54", repo_github_for=lambda r: "acme/api", board=_Board(),
            )
        assert facts is None

    def test_no_github_slug_for_dep_repo_declines(self) -> None:
        board = _Board(completed=[
            _Assignment(repo_name="acme", issue_number=54, branch="issue-54-x")
        ])
        with patch("coord.state.get_drive_queue_entry", lambda repo, issue: None):
            facts = gather_stack_prereq_facts(
                "acme#54", repo_github_for=lambda r: None, board=board,
            )
        assert facts is None

    def test_full_in_flight_approved_chain(self) -> None:
        board = _Board(completed=[
            _Assignment(
                repo_name="acme", issue_number=54, branch="issue-54-x",
                assignment_id="a1", dispatched_at=100.0,
            )
        ])
        import coord.branch_model as bm

        with (
            patch("coord.state.get_drive_queue_entry", lambda repo, issue: None),
            patch.object(bm.github_ops, "find_pr_for_branch", lambda repo, branch: {"number": 1}),
            patch.object(bm.github_ops, "get_branch_sha", lambda repo, branch: "deadbeef"),
            patch("coord.merge_queue.head_already_approved", lambda board, **kw: True),
        ):
            facts = gather_stack_prereq_facts(
                "acme#54", repo_github_for=lambda r: "acme/api", board=board,
            )
        assert facts is not None
        assert facts.in_flight_approved is True
        assert facts.branch == "issue-54-x"
        assert facts.head_sha == "deadbeef"

    def test_no_open_pr_declines(self) -> None:
        board = _Board(completed=[
            _Assignment(repo_name="acme", issue_number=54, branch="issue-54-x")
        ])
        import coord.branch_model as bm

        with (
            patch("coord.state.get_drive_queue_entry", lambda repo, issue: None),
            patch.object(bm.github_ops, "find_pr_for_branch", lambda repo, branch: None),
        ):
            facts = gather_stack_prereq_facts(
                "acme#54", repo_github_for=lambda r: "acme/api", board=board,
            )
        assert facts is None

    def test_unparseable_dep_key_declines(self) -> None:
        assert gather_stack_prereq_facts(
            "not-a-valid-key", repo_github_for=lambda r: "acme/api", board=_Board(),
        ) is None


class TestResolveStackingForDispatch:
    def test_empty_after_declines(self) -> None:
        result = resolve_stacking_for_dispatch(
            [], repo_github_for=lambda r: "acme/api", board=_Board(),
        )
        assert result.stack is None
        assert result.blocked is False

    def test_two_unmet_edges_blocks_dispatch(self) -> None:
        """#4497 review (blocking finding 1): more than one genuinely unmet
        edge at dispatch time must REFUSE, not silently fall back to the
        repo base branch."""
        result = resolve_stacking_for_dispatch(
            ["acme#1", "acme#2"],
            repo_github_for=lambda r: "acme/api",
            board=_Board(),
            issue_is_landed=lambda repo, issue: False,
        )
        assert result.stack is None
        assert result.blocked is True

    def test_one_landed_one_stackable_edge_stacks(self) -> None:
        board = _Board(completed=[
            _Assignment(
                repo_name="acme", issue_number=54, branch="issue-54-x",
                assignment_id="a1",
            )
        ])
        import coord.branch_model as bm

        with (
            patch("coord.state.get_drive_queue_entry", lambda repo, issue: None),
            patch.object(bm.github_ops, "find_pr_for_branch", lambda repo, branch: {"number": 1}),
            patch.object(bm.github_ops, "get_branch_sha", lambda repo, branch: "deadbeef"),
            patch("coord.merge_queue.head_already_approved", lambda board, **kw: True),
        ):
            result = resolve_stacking_for_dispatch(
                ["acme#1", "acme#54"],
                repo_github_for=lambda r: "acme/api",
                board=board,
                issue_is_landed=lambda repo, issue: issue == 1,
            )
        assert result.blocked is False
        assert result.stack is not None
        assert result.stack.label == "acme#54@deadbeef"

    def test_all_edges_landed_declines_without_blocking(self) -> None:
        """Every edge already landed (the ordinary, non-stacking case) must
        return a plain, non-blocking decline — the repo base branch is
        exactly right here, nothing should be refused."""
        result = resolve_stacking_for_dispatch(
            ["acme#1"],
            repo_github_for=lambda r: "acme/api",
            board=_Board(),
            issue_is_landed=lambda repo, issue: True,
        )
        assert result.stack is None
        assert result.blocked is False

    def test_one_unmet_edge_no_longer_stackable_blocks_dispatch(self) -> None:
        """#4497 review (blocking finding 1): the tick's own stale read
        thought this row's sole unmet edge was in-flight and approved;
        a fresh dispatch-time read finds it no longer qualifies (e.g. the
        approval no longer covers the branch's current head). Dispatch
        must refuse, never fall back to the repo base branch."""
        board = _Board(completed=[
            _Assignment(
                repo_name="acme", issue_number=54, branch="issue-54-x",
                assignment_id="a1",
            )
        ])
        import coord.branch_model as bm

        with (
            patch("coord.state.get_drive_queue_entry", lambda repo, issue: None),
            patch.object(bm.github_ops, "find_pr_for_branch", lambda repo, branch: {"number": 1}),
            patch.object(bm.github_ops, "get_branch_sha", lambda repo, branch: "deadbeef"),
            patch("coord.merge_queue.head_already_approved", lambda board, **kw: False),
        ):
            result = resolve_stacking_for_dispatch(
                ["acme#54"],
                repo_github_for=lambda r: "acme/api",
                board=board,
                issue_is_landed=lambda repo, issue: False,
            )
        assert result.stack is None
        assert result.blocked is True

    def test_default_issue_is_landed_uses_live_gh_check(self) -> None:
        import coord.branch_model as bm

        with patch.object(bm.github_ops, "get_issue", lambda repo, issue: {"state": "CLOSED"}):
            result = resolve_stacking_for_dispatch(
                ["acme#1"], repo_github_for=lambda r: "acme/api", board=_Board(),
            )
        # the only edge reads as landed -> nothing left to stack on, and
        # nothing to refuse either.
        assert result.stack is None
        assert result.blocked is False

    def test_default_closed_or_merged_falls_back_to_drive_queue_row_state(self) -> None:
        """#2096 review: a dep whose PR already merged into base but whose
        GitHub issue stayed open (the quadraui-style case) must still read
        as landed at dispatch time — via the dep's OWN persisted
        drive-queue row state — exactly like `facts.landed`/`already_done`
        already does at tick time."""
        import coord.branch_model as bm

        with (
            patch.object(bm.github_ops, "get_issue", lambda repo, issue: {"state": "OPEN"}),
            patch(
                "coord.state.get_drive_queue_entry",
                lambda repo, issue: {"state": "done"},
            ),
        ):
            result = resolve_stacking_for_dispatch(
                ["acme#1"], repo_github_for=lambda r: "acme/api", board=_Board(),
            )
        assert result.stack is None
        assert result.blocked is False

    def test_release_gated_closed_dep_still_reads_as_unmet(self) -> None:
        """#2096 review: a release-gated upstream-gap dep (#4346) whose
        issue is closed must NOT read as landed at dispatch time — exactly
        like `unmet_hard_after_for_stacking` already refuses to treat it as
        landed at tick time. Previously dispatch's raw `issue closed` check
        ignored release-gating entirely."""
        import coord.branch_model as bm

        with (
            patch.object(bm.github_ops, "get_issue", lambda repo, issue: {"state": "CLOSED"}),
            patch("coord.drive_queue.is_release_gated_upstream_gap", lambda *a: True),
        ):
            result = resolve_stacking_for_dispatch(
                ["acme#1"],
                repo_github_for=lambda r: "acme/api",
                board=_Board(),
                entry_repo="acme",
                entry_issue=99,
            )
        # the edge still reads as unmet (release-gated), and with only one
        # edge and no stackable parent facts available, dispatch must
        # refuse rather than silently use the base branch.
        assert result.stack is None
        assert result.blocked is True

    def test_default_issue_is_landed_fails_open_on_gh_error(self) -> None:
        """A gh error must read as "still unmet" (fail open to NOT landed),
        never silently treated as landed — and with no stackable parent
        facts available either, dispatch must refuse rather than fall back
        to the base branch."""
        import coord.branch_model as bm

        def boom(*a):
            raise RuntimeError("gh: not authenticated")

        with (
            patch.object(bm.github_ops, "get_issue", boom),
            patch("coord.state.get_drive_queue_entry", lambda repo, issue: None),
        ):
            result = resolve_stacking_for_dispatch(
                ["acme#1"], repo_github_for=lambda r: "acme/api", board=_Board(),
            )
        assert result.stack is None
        assert result.blocked is True


class TestStackingLandedWitnessAgreement:
    """Tick time (`unmet_hard_after_for_stacking`, cached `BoardView`) and
    dispatch time (`resolve_stacking_for_dispatch`, live reads) must give
    the same "is this edge landed" answer for the same underlying facts."""

    # (gh state, stateReason, dep has a merged work assignment, queue row state)
    SCENARIOS = [
        ("CLOSED", "NOT_PLANNED", False, None),  # closed without any merge
        ("CLOSED", "COMPLETED", True, None),
        ("OPEN", "", True, None),  # merged, issue left open (quadraui-style)
        ("OPEN", "REOPENED", True, None),  # merged, then explicitly reopened
        ("OPEN", "", False, "done"),
        ("OPEN", "", False, "running"),
        ("OPEN", "", False, None),
    ]

    @staticmethod
    def _tick_landed(gh_state, reason, merged, row_state) -> bool:
        from coord.drive_queue import (
            BoardView,
            IssueFacts,
            QueueEntry,
            unmet_hard_after_for_stacking,
        )

        facts = IssueFacts(
            known=True,
            issue_state=gh_state.lower(),
            merged=merged,
            reopened=reason.lower() == "reopened",
        )
        view = BoardView(issues={"acme#1": facts})
        entry = QueueEntry(repo="acme", issue=99, position=1, after=("acme#1",))
        states = {"acme#1": row_state} if row_state else {}
        return unmet_hard_after_for_stacking(entry, view, states) == []

    @staticmethod
    def _dispatch_result(gh_state, reason, merged, row_state):
        import coord.branch_model as bm

        board = _Board(completed=[
            _Assignment(
                repo_name="acme", issue_number=1, status="merged" if merged else "done",
            )
        ])
        with (
            patch.object(
                bm.github_ops, "get_issue",
                lambda repo, issue: {"state": gh_state, "stateReason": reason},
            ),
            patch(
                "coord.state.get_drive_queue_entry",
                lambda repo, issue: {"state": row_state} if row_state else None,
            ),
        ):
            return resolve_stacking_for_dispatch(
                ["acme#1"],
                repo_github_for=lambda r: "acme/api",
                board=board,
                entry_repo="acme",
                entry_issue=99,
            )

    def test_tick_and_dispatch_agree_on_every_scenario(self) -> None:
        for scenario in self.SCENARIOS:
            tick_landed = self._tick_landed(*scenario)
            result = self._dispatch_result(*scenario)
            # A single edge landed at dispatch is a plain, non-blocked
            # resolution; unmet (with no stackable parent) is blocked.
            dispatch_landed = result.stack is None and not result.blocked
            assert dispatch_landed == tick_landed, scenario

    def test_closed_without_merge_is_released_by_the_tick_walk_too(self) -> None:
        """The tick's own pre-req walk releases a dependent whose dep closed
        without a merge (`IssueFacts.landed` counts a closed issue). The
        dispatch side must therefore also read it as landed: refusing it
        would refuse a launch the walk re-grants on every tick."""
        from coord.drive_queue import BoardView, IssueFacts, QueueEntry, _resolve_prereqs

        view = BoardView(issues={
            "acme#1": IssueFacts(known=True, issue_state="closed", merged=False),
        })
        entry = QueueEntry(repo="acme", issue=99, position=1, after=("acme#1",))
        assert _resolve_prereqs(entry, view, {}, {}).satisfied is True
        result = self._dispatch_result("CLOSED", "NOT_PLANNED", False, None)
        assert result.stack is None
        assert result.blocked is False

    def test_reopened_after_merge_reads_unmet_at_dispatch(self) -> None:
        result = self._dispatch_result("OPEN", "REOPENED", True, None)
        assert result.stack is None
        assert result.blocked is True

    def test_merged_assignment_with_open_issue_reads_landed_at_dispatch(self) -> None:
        result = self._dispatch_result("OPEN", "", True, None)
        assert result.stack is None
        assert result.blocked is False

    def test_already_done_refusal_reads_landed_at_dispatch(self) -> None:
        import coord.branch_model as bm

        board = _Board(completed=[
            _Assignment(
                repo_name="acme", issue_number=1, status="refused_premise",
                completion_summary="x",
            )
        ])
        with (
            patch.object(bm.github_ops, "get_issue", lambda repo, issue: {"state": "OPEN"}),
            patch("coord.state.get_drive_queue_entry", lambda repo, issue: None),
            patch(
                "coord.worker_events.classify_zero_commit_outcome",
                lambda summary: "already_done",
            ),
        ):
            result = resolve_stacking_for_dispatch(
                ["acme#1"], repo_github_for=lambda r: "acme/api", board=board,
            )
        assert result.stack is None
        assert result.blocked is False


class TestParseStackedOn:
    def test_parses_repo_issue_sha(self) -> None:
        from coord.branch_model import parse_stacked_on

        ref = parse_stacked_on("acme#54@deadbeef")
        assert ref is not None
        assert (ref.repo, ref.issue, ref.head_sha) == ("acme", 54, "deadbeef")

    def test_none_for_empty(self) -> None:
        from coord.branch_model import parse_stacked_on

        assert parse_stacked_on(None) is None
        assert parse_stacked_on("") is None

    def test_none_for_unparseable(self) -> None:
        from coord.branch_model import parse_stacked_on

        assert parse_stacked_on("not-a-stacked-on-value") is None
        assert parse_stacked_on("acme#54") is None  # no @sha


class TestResolveReviewDiffBase:
    """#4489/#4490: the review leg's diff narrows to the recorded parent
    head for a stacked row; every other row keeps today's behavior."""

    def test_unstacked_falls_back_to_fallback_base(self) -> None:
        from coord.branch_model import resolve_review_diff_base

        base, parsed = resolve_review_diff_base(
            repo_name="acme", stacked_on=None, fallback_base="develop",
        )
        assert base == "develop"
        assert parsed is None

    def test_empty_stacked_on_falls_back(self) -> None:
        from coord.branch_model import resolve_review_diff_base

        base, parsed = resolve_review_diff_base(
            repo_name="acme", stacked_on="", fallback_base="main",
        )
        assert base == "main"
        assert parsed is None

    def test_stacked_resolves_to_parent_head_sha(self) -> None:
        from coord.branch_model import resolve_review_diff_base

        base, parsed = resolve_review_diff_base(
            repo_name="acme", stacked_on="acme#54@deadbeef", fallback_base="main",
        )
        assert base == "deadbeef"
        assert parsed is not None
        assert (parsed.repo, parsed.issue, parsed.head_sha) == ("acme", 54, "deadbeef")

    def test_unparseable_stacked_on_falls_back(self) -> None:
        from coord.branch_model import resolve_review_diff_base

        base, parsed = resolve_review_diff_base(
            repo_name="acme", stacked_on="garbage", fallback_base="main",
        )
        assert base == "main"
        assert parsed is None

    def test_cross_repo_parent_falls_back(self) -> None:
        """A stacked parent recorded for a DIFFERENT repo is never a valid
        compare base for THIS repo's branch — falls back rather than
        handing the reviewer a nonsense diff."""
        from coord.branch_model import resolve_review_diff_base

        base, parsed = resolve_review_diff_base(
            repo_name="web", stacked_on="acme#54@deadbeef", fallback_base="main",
        )
        assert base == "main"
        assert parsed is None


class TestResolveStackedChildPlan:
    """#4491 tranche 3: the pure "what does this stacked row's branch need
    right now" decision — no git, no network, every live fact supplied by
    the caller via `StackedParentStatus`."""

    def test_not_stacked_at_all_is_a_noop(self) -> None:
        from coord.branch_model import StackedParentStatus, resolve_stacked_child_plan

        plan = resolve_stacked_child_plan(
            stacked_on=None, repo_name="acme", target_branch="main",
            status=StackedParentStatus(),
        )
        assert plan is None

    def test_cross_repo_parent_is_a_noop(self) -> None:
        from coord.branch_model import StackedParentStatus, resolve_stacked_child_plan

        plan = resolve_stacked_child_plan(
            stacked_on="other#54@deadbeef", repo_name="acme", target_branch="main",
            status=StackedParentStatus(merged=True),
        )
        assert plan is None

    def test_parent_still_open_head_unchanged_is_a_noop(self) -> None:
        from coord.branch_model import StackedParentStatus, resolve_stacked_child_plan

        plan = resolve_stacked_child_plan(
            stacked_on="acme#54@deadbeef", repo_name="acme", target_branch="main",
            status=StackedParentStatus(current_head_sha="deadbeef"),
        )
        assert plan is None

    def test_parent_merged_lands_onto_target_branch_and_clears(self) -> None:
        from coord.branch_model import StackedParentStatus, resolve_stacked_child_plan

        plan = resolve_stacked_child_plan(
            stacked_on="acme#54@deadbeef", repo_name="acme", target_branch="main",
            status=StackedParentStatus(merged=True),
        )
        assert plan is not None
        assert plan.action == "land"
        assert (plan.parent_repo, plan.parent_issue) == ("acme", 54)
        assert plan.old_parent_sha == "deadbeef"
        assert plan.new_base_ref == "main"
        assert plan.target_branch == "main"
        assert plan.new_stacked_on is None

    def test_parent_terminal_unmerged_unstacks_and_clears(self) -> None:
        from coord.branch_model import StackedParentStatus, resolve_stacked_child_plan

        plan = resolve_stacked_child_plan(
            stacked_on="acme#54@deadbeef", repo_name="acme", target_branch="main",
            status=StackedParentStatus(terminal_unmerged=True),
        )
        assert plan is not None
        assert plan.action == "unstack"
        assert plan.old_parent_sha == "deadbeef"
        assert plan.new_base_ref == "main"
        assert plan.new_stacked_on is None

    def test_parent_moved_restacks_onto_new_head_and_updates(self) -> None:
        from coord.branch_model import StackedParentStatus, resolve_stacked_child_plan

        plan = resolve_stacked_child_plan(
            stacked_on="acme#54@deadbeef", repo_name="acme", target_branch="main",
            status=StackedParentStatus(current_head_sha="cafef00d"),
        )
        assert plan is not None
        assert plan.action == "restack"
        assert plan.old_parent_sha == "deadbeef"
        assert plan.new_base_ref == "cafef00d"
        assert plan.target_branch == "main"
        assert plan.new_stacked_on == "acme#54@cafef00d"

    def test_merged_wins_over_a_stale_moved_head(self) -> None:
        """A parent that merged is reported as `land`, never `restack`,
        even if the caller also supplies a (now-irrelevant) moved head."""
        from coord.branch_model import StackedParentStatus, resolve_stacked_child_plan

        plan = resolve_stacked_child_plan(
            stacked_on="acme#54@deadbeef", repo_name="acme", target_branch="main",
            status=StackedParentStatus(merged=True, current_head_sha="cafef00d"),
        )
        assert plan is not None
        assert plan.action == "land"
