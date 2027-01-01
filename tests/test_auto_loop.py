"""Tests for coord/auto_loop.py — automated review → fix → re-review cycle."""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from coord.auto_loop import (
    LoopAction,
    _build_fix_briefing,
    _dispatch_fix,
    _fix_model_for_iteration,
    _post_max_iterations_notice,
    fix_round_title,
    last_fix_model_for_branch,
    next_fix_iteration,
    next_fix_iteration_for_branch,
    process_review_completion,
    propagate_review_verdict,
    run_for_fix_transition,
    run_for_review_transition,
)
from coord.config import Config, ModelsConfig, PipelineConfig, ReviewsConfig
from coord.models import (
    MODE_SINGLE,
    MODE_WORKFLOW,
    MODE_WORKFLOW_DEGRADED,
    Assignment,
    Board,
    Machine,
    Repo,
)
from coord.network import StatusResult
from coord.review import (
    CEILING_MODEL_ENV_VAR,
    CeilingModelDecision,
    ReviewFindings,
    _ceiling_continue_override_count,
    decide_ceiling_action,
    dispatch_pending_reviews,
)


def _reachable_status_fetcher(machine: Machine) -> StatusResult:
    """#3208: `_dispatch_fix` now probes reachability (`coord.dispatch.
    select_fix_machine`, via `coord.network.fetch_status`) before ever
    picking a machine. Every pre-#3208 test here dispatches against a fake
    ``*.tail`` hostname that isn't actually resolvable, so without this
    stub every one of them would now fail machine selection before reaching
    whatever they actually mean to exercise. Reports every machine reachable
    — the pre-#3208 default behavior — so those tests keep testing what they
    said they test; the reachability-fallback behavior itself gets its own
    tests below (`TestDispatchFixReachabilityFallback`)."""
    return StatusResult(data={})


def _unreachable_status_fetcher(*unreachable_names: str):
    """A status fetcher that reports the named machines unreachable and
    every other machine reachable — for tests of the #3208 fallback/refusal
    behavior itself."""

    def _fetch(machine: Machine) -> StatusResult:
        if machine.name in unreachable_names:
            return StatusResult(error="timeout")
        return StatusResult(data={})

    return _fetch


@pytest.fixture(autouse=True)
def _default_all_machines_reachable(monkeypatch):
    """#3208: `select_fix_machine` (via `_dispatch_fix`) now probes
    reachability with `coord.network.fetch_status` before picking a machine
    for a same-branch fix. Every test in this module predates that probe and
    dispatches against fake `*.tail` hostnames that don't actually resolve —
    default every machine to reachable, fleet-wide for this test module, so
    the ~30 existing `process_review_completion`/`_dispatch_fix` call sites
    keep exercising what they said they exercise rather than all failing
    machine selection before reaching it. Tests of the #3208
    fallback/refusal behavior itself (`TestSelectFixMachine`,
    `TestDispatchFixReachabilityFallback`) override this per-test via
    `monkeypatch.setattr` or an explicit `status_fetcher=`."""
    monkeypatch.setattr(
        "coord.network.fetch_status",
        lambda machine, timeout=3.0: StatusResult(data={}),
    )


# ── Shared fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def repo() -> Repo:
    return Repo(name="api", github="acme/api", depends_on=[], default_branch="main")


@pytest.fixture
def machine(repo: Repo) -> Machine:
    return Machine(
        name="laptop",
        host="laptop.tail",
        capabilities=["python"],
        repos=["api"],
        repo_paths={"api": "/work/api"},
    )


@pytest.fixture
def config(repo: Repo, machine: Machine) -> Config:
    return Config(
        repos=[repo],
        machines=[machine],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
        pipeline=PipelineConfig(auto_loop=True, max_review_iterations=3),
    )


@pytest.fixture
def config_loop_disabled(repo: Repo, machine: Machine) -> Config:
    return Config(
        repos=[repo],
        machines=[machine],
        pipeline=PipelineConfig(auto_loop=False),
    )


@pytest.fixture
def config_path(tmp_path, coord_db):
    """Write a minimal coordinator.yml so `coord bounce` can `_load_config` it.

    `coord_db` is requested to set up the per-test SQLite home — the
    bounce CLI loads/saves the board through that DB.
    """
    _ = coord_db  # required for save_board / load_board path
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n    default_branch: main\n"
        "machines:\n"
        "  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        "    repo_paths:\n      api: /work/api\n"
        "pipeline:\n  auto_loop: true\n  max_review_iterations: 3\n"
    )
    return p


def _work_assignment(
    assignment_id: str = "work-abc",
    branch: str = "issue-1-fix",
    review_iteration: int = 0,
    type: str = "work",  # noqa: A002 - matches Assignment's field name
    for_issue_number: int | None = None,
) -> Assignment:
    return Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1,
        issue_title="Fix the thing",
        briefing="Original briefing text.",
        assignment_id=assignment_id,
        status="done",
        branch=branch,
        pr_url="https://github.com/acme/api/pull/42",
        dispatched_at=0.0,
        finished_at=1.0,
        type=type,
        review_state="dispatched",
        review_iteration=review_iteration,
        for_issue_number=for_issue_number,
    )


def _review_assignment(
    assignment_id: str = "review-xyz",
    review_of: str = "work-abc",
) -> Assignment:
    return Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1,
        issue_title="[review] Fix the thing",
        assignment_id=assignment_id,
        status="done",
        branch="issue-1-fix",
        dispatched_at=1.0,
        finished_at=2.0,
        type="review",
        review_of_assignment_id=review_of,
    )


def _board_with(work: Assignment, review: Assignment | None = None) -> Board:
    completed = [work]
    if review is not None:
        completed.append(review)
    return Board(
        repos=[Repo(name="api", github="acme/api")],
        machines=[],
        active=[],
        completed=completed,
    )


def _approve_findings() -> ReviewFindings:
    return ReviewFindings(verdict="approve", body="LGTM — all tests pass.")


def _request_changes_findings() -> ReviewFindings:
    return ReviewFindings(
        verdict="request-changes",
        body="## Issues\n- Missing test coverage for edge case X\n- Typo in docstring",
    )


# Default non-terminal stub for the #522 guard is provided by the autouse
# `_non_terminal_work` fixture in conftest.py — tests below opt into terminal
# behaviour by patching `coord.github_ops.work_is_terminal`.


# ── Unit tests: process_review_completion ───────────────────────────────────


class TestProcessReviewCompletion:
    def test_auto_loop_disabled_returns_disabled_action(
        self, config_loop_disabled: Config
    ) -> None:
        review = _review_assignment()
        work = _work_assignment()
        board = _board_with(work, review)

        actions = process_review_completion(
            review, board, config_loop_disabled, log_path=None
        )

        assert len(actions) == 1
        assert actions[0].kind == "disabled"

    def test_no_log_path_returns_no_findings(self, config: Config) -> None:
        review = _review_assignment()
        work = _work_assignment()
        board = _board_with(work, review)

        actions = process_review_completion(
            review, board, config, log_path=None
        )

        assert len(actions) == 1
        assert actions[0].kind == "no_findings"

    def test_log_parse_fails_returns_no_findings(
        self, config: Config, tmp_path
    ) -> None:
        log_file = tmp_path / "review.log"
        log_file.write_text("No structured output here.")

        review = _review_assignment()
        work = _work_assignment()
        board = _board_with(work, review)

        actions = process_review_completion(
            review, board, config, log_path=str(log_file)
        )

        assert len(actions) == 1
        assert actions[0].kind == "no_findings"

    def test_approve_verdict_returns_approved(self, config: Config, tmp_path) -> None:
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "Some preamble.\n\n"
            "REVIEW_VERDICT: approve\n"
            "REVIEW_BODY:\n"
            "LGTM — all tests pass.\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment()
        board = _board_with(work, review)

        actions = process_review_completion(
            review, board, config, log_path=str(log_file)
        )

        assert len(actions) == 1
        assert actions[0].kind == "approved"
        # Work assignment review_state updated
        assert work.review_state == "done"

    def test_approve_verdict_skips_review_state_update_when_work_not_found(
        self, config: Config, tmp_path
    ) -> None:
        """Approved verdict with no parent assignment on board should not crash."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: approve\nREVIEW_BODY:\nGood.\nEND_REVIEW\n"
        )
        review = _review_assignment(review_of="nonexistent-id")
        board = Board(completed=[review])

        actions = process_review_completion(
            review, board, config, log_path=str(log_file)
        )

        assert actions[0].kind == "approved"  # should not raise

    def test_approve_verdict_targets_feature_branch_for_opted_in_milestone(
        self, tmp_path, coord_db,
    ) -> None:
        """#934 review should-fix: _advance_pipeline's milestone-aware
        target_branch (coord/auto_loop.py:329-343) shipped with no test.
        A repo that opted into the git model, approving work on an issue
        that belongs to a milestone, must refresh the merge-queue entry
        with target_branch=feature/ms-NN, not default_branch."""
        from coord import merge_queue as mq

        opted_in_repo = Repo(
            name="api", github="acme/api", default_branch="main",
            develop_branch="develop",
        )
        opted_in_config = Config(
            repos=[opted_in_repo],
            machines=[Machine(
                name="laptop", host="laptop.tail", capabilities=["python"],
                repos=["api"], repo_paths={"api": "/work/api"},
            )],
            reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
            pipeline=PipelineConfig(auto_loop=True, max_review_iterations=3),
        )

        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: approve\nREVIEW_BODY:\nLGTM.\nEND_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment()
        board = _board_with(work, review)

        with patch("coord.github_ops.get_issue",
                   return_value={"milestone": {"number": 9, "title": "M9"}}), \
             patch("coord.github_ops.get_branch_diff_size", return_value=0):
            actions = process_review_completion(
                review, board, opted_in_config, log_path=str(log_file)
            )

        assert actions[0].kind == "approved"
        items = mq.load_queue()
        assert len(items) == 1
        assert items[0].target_branch == "feature/ms-9"

    def test_approve_verdict_targets_default_branch_when_no_milestone(
        self, config: Config, tmp_path, coord_db,
    ) -> None:
        """Default `config` fixture's repo has no develop_branch — the
        existing (un-opted-in) behavior is unchanged."""
        from coord import merge_queue as mq

        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: approve\nREVIEW_BODY:\nLGTM.\nEND_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment()
        board = _board_with(work, review)

        with patch("coord.github_ops.get_issue") as get_issue, \
             patch("coord.github_ops.get_branch_diff_size", return_value=0):
            actions = process_review_completion(
                review, board, config, log_path=str(log_file)
            )

        get_issue.assert_not_called()
        assert actions[0].kind == "approved"
        items = mq.load_queue()
        assert len(items) == 1
        assert items[0].target_branch == "main"

    def test_request_changes_dispatches_fix_worker(
        self, config: Config, tmp_path
    ) -> None:
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "Missing tests for edge case X.\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=0)
        board = _board_with(work, review)

        fake_agent_resp = {"id": "fix-001"}
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = fake_agent_resp
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert len(actions) == 1
        assert actions[0].kind == "fix_dispatched"
        # Fix worker was added to board.active
        assert len(board.active) == 1
        fix = board.active[0]
        assert fix.type == "work"
        assert fix.review_iteration == 1
        assert fix.branch == "issue-1-fix"
        assert fix.review_of_assignment_id == "work-abc"

        # #target_branch: the dispatch payload MUST tell the agent to
        # check out the original work's branch.  Without this the agent
        # would derive a new branch from the `[fix-1] …` slugified
        # title and the fix commits would land on an orphan branch
        # instead of the existing PR's branch.
        call_args = mock_http.post.call_args
        sent_payload = call_args.kwargs["json"]
        assert sent_payload["target_branch"] == "issue-1-fix", (
            f"fix dispatch must pin target_branch to the original work's "
            f"branch; got {sent_payload.get('target_branch')!r}"
        )

    def test_request_changes_dispatch_clears_a_stale_uat_verdict(
        self, config: Config, tmp_path
    ) -> None:
        """#3210: a request-changes review is itself proof the branch is
        about to be rewritten. If the reviewed work already carries a UAT
        verdict — passed OR failed — it describes code this fix round is
        about to supersede. Passed is the dangerous direction: left in
        place, a fix landing on top of it would clear the merge gate for a
        rewrite nobody has looked at."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "Missing tests for edge case X.\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=0)
        work.uat_state = "passed"
        work.uat_actor = "operator"
        board = _board_with(work, review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-001"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"
        assert work.uat_state is None
        assert work.uat_reason is None
        assert work.uat_actor is None

    def test_request_changes_work_not_on_board_returns_no_work_found(
        self, config: Config, tmp_path
    ) -> None:
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nFix things.\nEND_REVIEW\n"
        )
        review = _review_assignment(review_of="missing-id")
        board = Board(completed=[review])

        actions = process_review_completion(
            review, board, config, log_path=str(log_file)
        )

        assert actions[0].kind == "no_work_found"

    def test_max_iterations_stops_loop(self, config: Config, tmp_path) -> None:
        """When work.review_iteration == max_review_iterations, stop and notify."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nStill broken.\nEND_REVIEW\n"
        )
        # work.review_iteration == max_review_iterations → next would be 4 > 3
        review = _review_assignment()
        work = _work_assignment(review_iteration=3)  # already at max
        board = _board_with(work, review)

        with patch("coord.auto_loop._post_max_iterations_notice") as mock_notice:
            actions = process_review_completion(
                review, board, config, log_path=str(log_file)
            )

        assert actions[0].kind == "max_iterations"
        mock_notice.assert_called_once()
        # No new assignment dispatched
        assert len(board.active) == 0

    def test_fix_iteration_increments_correctly(
        self, config: Config, tmp_path
    ) -> None:
        """review_iteration on the fix worker = work.review_iteration + 1."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nFix again.\nEND_REVIEW\n"
        )
        # Simulate a second round: fix_1 (review_iteration=1) was just reviewed
        review = _review_assignment(assignment_id="review-2", review_of="fix-1")
        fix_1 = _work_assignment(assignment_id="fix-1", review_iteration=1)
        board = Board(completed=[fix_1, review])

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-2"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"
        fix_2 = board.active[0]
        assert fix_2.review_iteration == 2

    def test_max_iterations_boundary_last_allowed_fix(
        self, config: Config, tmp_path
    ) -> None:
        """Iteration 3 (== max) should still dispatch the fix."""
        # config.pipeline.max_review_iterations == 3
        # work.review_iteration == 2 → next is 3 == max, which is still allowed
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nFix it.\nEND_REVIEW\n"
        )
        review = _review_assignment(assignment_id="review-3", review_of="fix-2")
        fix_2 = _work_assignment(assignment_id="fix-2", review_iteration=2)
        board = Board(completed=[fix_2, review])

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-3"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        # iteration 3 <= max(3) → dispatch allowed
        assert actions[0].kind == "fix_dispatched"
        fix_3 = board.active[0]
        assert fix_3.review_iteration == 3

    # ── #476 decision gate: advisory-only request-changes ────────────────────

    def test_request_changes_no_blocking_advances_with_nits(
        self, config: Config, tmp_path
    ) -> None:
        """request-changes with only non-blocking findings must NOT dispatch a
        fix — it advances the pipeline as approve-with-nits (#476).

        Since #1456 the gate requires POSITIVE evidence of zero blocking
        findings: an explicit (empty) blocking section, not merely the absence
        of one.  The fixture therefore carries `## Blocking findings` / `None`
        alongside the #532-style non-blocking bullets.
        """
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "None — nothing here blocks the merge.\n"
            "## Minor observations (not blocking)\n"
            "- Low-value test could exercise the real handler\n"
            "- Pre-existing issue in main, not this PR\n"
            "- Spec-wording nuance\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=2)
        board = _board_with(work, review)

        mock_http = MagicMock()  # must NOT be used — no dispatch expected
        with patch("coord.auto_loop._post_advisory_nits_notice") as mock_notice:
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "approved_with_nits"
        # No fix worker dispatched.
        assert len(board.active) == 0
        mock_http.post.assert_not_called()
        # Pipeline advanced: work marked review-done, verdict recorded as approve
        # so the merge gate lets it through.
        assert work.review_state == "done"
        assert review.review_verdict == "approve"
        # #1456: the override is recorded, not silent — the reviewer's own
        # verdict stays readable alongside the coordinator's.
        assert review.review_verdict_original == "request-changes"
        assert "blocking=0" in (review.review_verdict_override_reason or "")
        # #1956: this IS a coordinator override of the reviewer's own
        # verdict — provenance must say so, with the same reason.
        assert review.verdict_source == "overridden"
        assert review.verdict_source_reason == review.review_verdict_override_reason
        mock_notice.assert_called_once()
        # The GitHub notice must name the reviewer's original verdict.
        assert mock_notice.call_args.kwargs["original_verdict"] == "request-changes"

    def test_request_changes_superseded_by_prior_approval_is_non_blocking(
        self, config: Config, tmp_path
    ) -> None:
        """#4002: an approve on the current head is final. A SECOND review of
        the EXACT SAME commit that comes back request-changes after an
        earlier approve of that commit must not dispatch a fix round (and
        so never increments ``fix_rounds``) — the findings are recorded as
        non-blocking instead of reopening an already-approved item.

        This reproduces the quadraui#2356 shape: two independent reviews of
        commit ``deadbeef1234`` — one approve, one request-changes — in the
        SAME work chain.
        """
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "- Looks like a real problem from this reviewer's own vantage.\n"
            "END_REVIEW\n"
        )
        work = _work_assignment(review_iteration=0)
        prior_approval = _review_assignment(
            assignment_id="review-approved-1", review_of="work-abc",
        )
        prior_approval.review_verdict = "approve"
        prior_approval.review_head_sha = "deadbeef1234"
        review = _review_assignment(assignment_id="review-xyz", review_of="work-abc")
        review.review_head_sha = "deadbeef1234"

        board = Board(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            active=[],
            completed=[work, prior_approval, review],
        )

        mock_http = MagicMock()  # must NOT be used — no dispatch expected
        with patch(
            "coord.auto_loop._post_superseded_by_approval_notice"
        ) as mock_notice:
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert len(actions) == 1
        assert actions[0].kind == "superseded_by_approval"
        # No fix worker dispatched — this is exactly the ceiling-wasting
        # fix round 2 the quadraui#2356 incident describes.
        assert len(board.active) == 0
        mock_http.post.assert_not_called()
        # The reviewer's own genuine verdict is preserved on ITS row...
        assert review.review_verdict == "request-changes"
        # ...but the work row is left untouched (not reopened to
        # request-changes) — `propagate_review_verdict` is never reached.
        assert work.review_verdict != "request-changes"
        mock_notice.assert_called_once()

    def test_superseded_by_approval_notice_upserts_not_appends(
        self, config: Config, tmp_path
    ) -> None:
        """The notice is posted via `coord.state.upsert_issue_comment`
        (marker-keyed edit-in-place, #2109) rather than a bare
        `post_issue_comment` — this outcome can legitimately be recomputed
        more than once for the SAME review row (the #1582 stalled-pipeline
        sweep re-runs `process_review_completion` while this row's
        fix-less request-changes stays outstanding), and a bare post would
        append a duplicate comment on every such re-run instead of being a
        no-op."""
        from coord.auto_loop import _post_superseded_by_approval_notice

        work = _work_assignment()
        review = _review_assignment(assignment_id="review-xyz", review_of="work-abc")
        review.review_head_sha = "deadbeef1234"

        with patch("coord.state.upsert_issue_comment") as mock_upsert:
            _post_superseded_by_approval_notice(review, work, config)

        mock_upsert.assert_called_once()
        args, kwargs = mock_upsert.call_args
        body = args[2] if len(args) > 2 else kwargs["body"]
        assert "coord:event=auto_loop_superseded_by_approval" in body

    def test_request_changes_with_new_commit_after_approval_still_dispatches_fix(
        self, config: Config, tmp_path
    ) -> None:
        """#4002 acceptance: a NEW commit (different head SHA) still gets a
        fresh review and, on request-changes, a fresh fix round — only an
        EXACT-same-commit request-changes is superseded."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "- Still broken after the new commit.\n"
            "END_REVIEW\n"
        )
        work = _work_assignment(review_iteration=1)
        prior_approval = _review_assignment(
            assignment_id="review-approved-1", review_of="work-abc",
        )
        prior_approval.review_verdict = "approve"
        prior_approval.review_head_sha = "deadbeef1234"
        # A fresh commit landed — this review covers a DIFFERENT SHA.
        review = _review_assignment(assignment_id="review-xyz2", review_of="work-abc")
        review.review_head_sha = "cafef00dcafe"

        board = Board(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            active=[],
            completed=[work, prior_approval, review],
        )

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-002"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"
        assert len(board.active) == 1

    def test_request_changes_with_blocking_still_dispatches_fix(
        self, config: Config, tmp_path
    ) -> None:
        """A real blocking finding (alongside nits) must still dispatch a fix —
        the #476 gate only suppresses advisory-only reviews."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking\n"
            "- Silent failure: toast suppression hides the error\n"
            "## Minor observations (not blocking)\n"
            "- Comment is slightly misleading\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=0)
        board = _board_with(work, review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-001"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"
        assert len(board.active) == 1
        assert board.active[0].review_iteration == 1

    def test_request_changes_unparseable_counts_dispatches_fix(
        self, config: Config, tmp_path
    ) -> None:
        """When the body has no recognisable section headings, the gate cannot
        prove there are zero blocking findings → fall back to dispatching a fix
        (preserves pre-#476 behaviour, fail-safe)."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "This is broken, please fix the parser.\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=0)
        board = _board_with(work, review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-001"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"

    # ── #1456: the gate must never read "unknown" as "zero" ─────────────────

    def test_1445_prose_request_changes_survives(
        self, config: Config, tmp_path
    ) -> None:
        """#1456 regression: the #1445 review body — a well-formed prose
        `request-changes` with no blocking heading but a nits heading that
        parses as 0 — must stay `request-changes` and dispatch a fix.

        Before the fix, `estimate_review_counts` returned
        ``blocking=None nonblocking=None nits=0``; `parsed_any` was satisfied by
        that single 0 and `bool(None)` was False, so the #476 gate rewrote the
        verdict to `approve` and marked the work merge-ready — the only
        fail-OPEN defect found on 2026-07-26.
        """
        body = (
            "The PR does what the issue asks, but two problems block it.\n\n"
            "The leaked worktree is never cleaned up when the early-exit path\n"
            "fires, which undermines the PR's core \"fail cheaply\" premise.\n"
            "The new test also reads the real ~/.claude/settings.json, so it\n"
            "will flake on machines whose settings contain certain keys — a\n"
            "real and somewhat likely occurrence given the fleet already has\n"
            "this exact pattern on dellserver.\n\n"
            "#### Nits\n"
            "Nothing worth calling out.\n\n"
            "Given the leaked-worktree bug and the test-hermeticity gap, I'm\n"
            "requesting changes rather than approving as-is.\n"
        )
        # Guard the premise: this really is the (None, None, 0) shape that used
        # to trip the gate.  If the heuristic ever changes, this assertion tells
        # the next reader the fixture stopped reproducing #1445.
        from coord.review import estimate_review_counts

        assert estimate_review_counts(body) == (None, None, 0)

        log_file = tmp_path / "review.log"
        log_file.write_text(
            f"REVIEW_VERDICT: request-changes\nREVIEW_BODY:\n{body}END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=0)
        board = _board_with(work, review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-1445"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"
        assert review.review_verdict == "request-changes"
        assert review.review_verdict_original is None
        assert review.review_verdict_override_reason is None
        # #1663 changed how "the pipeline was NOT advanced as an approval" is
        # spelled here.  This used to read `work.review_state != "done"`, on the
        # reasoning that only `_advance_pipeline` ever wrote that column — but
        # `review_state` is a *stage* marker, not a verdict, and the fix path
        # now writes it too (the second #1663 gap: a real rejection used to
        # leave the parent row at `dispatched`/NULL, illegible to `coord drive`,
        # the TUI's Review stage, and any state-derived sweep).  What #1445 is
        # actually about is the VERDICT: a prose request-changes must never be
        # rewritten to `approve` and marked merge-ready.  Assert that directly,
        # plus the merge gate it feeds — neither of which `review_state` was
        # ever an input to.
        assert work.review_verdict == "request-changes"
        from coord.merge_queue import has_approved_review

        assert not has_approved_review(work, board), (
            "#1445: a prose request-changes must not satisfy the merge gate"
        )

    def test_nits_zero_alone_never_downgrades(
        self, config: Config, tmp_path
    ) -> None:
        """#1456: a parsed count in ANY bucket other than blocking is not
        evidence about blocking findings.  Minimal form of the #1445 bug."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Nits\n"
            "## Summary\n"
            "The retry loop swallows the timeout — please fix before merge.\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        board = _board_with(_work_assignment(review_iteration=0), review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-1"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"
        assert review.review_verdict == "request-changes"

    # ── #3835 Trigger A: nit-only request-changes → finisher leg ───────────

    def test_confirmed_absent_routes_to_finisher_when_dispatch_confirmed(
        self, config: Config, tmp_path
    ) -> None:
        """When `dispatch_nit_only_finisher` reports a successful dispatch
        (tier opted in, machine available, nothing already in flight), the
        review is routed to a finisher leg instead of #476's silent
        approve-with-nits: the pipeline action becomes
        ``"finisher_dispatched"`` and the work row's verdict stays
        `request-changes` (still an active fix round, not a merge-ready
        approval) — mirroring `_dispatch_fix_for_review`'s own bookkeeping.
        """
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "None — nothing here blocks the merge.\n"
            "## Minor observations (not blocking)\n"
            "- Low-value test could exercise the real handler\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=2)
        board = _board_with(work, review)

        mock_http = MagicMock()
        with (
            patch(
                "coord.board_doctor_policy.dispatch_nit_only_finisher",
                return_value=True,
            ) as mock_finisher,
            patch("coord.auto_loop._post_advisory_nits_notice") as mock_notice,
        ):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "finisher_dispatched"
        mock_finisher.assert_called_once()
        assert mock_finisher.call_args.args[0] == review.repo_name
        assert mock_finisher.call_args.args[1] == review.issue_number
        # The #476 override path must not have run at all.
        mock_notice.assert_not_called()
        assert review.review_verdict == "request-changes"
        assert review.review_verdict_original is None
        assert work.review_verdict == "request-changes"
        from coord.merge_queue import has_approved_review

        assert not has_approved_review(work, board)

    def test_confirmed_absent_falls_through_when_finisher_declines(
        self, config: Config, tmp_path
    ) -> None:
        """When `dispatch_nit_only_finisher` returns `False` (tier off,
        not opted in, or declined for any other reason), behavior must be
        byte-for-byte identical to before #3835: the #476 approve-with-nits
        override still runs."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "None — nothing here blocks the merge.\n"
            "## Minor observations (not blocking)\n"
            "- Low-value test could exercise the real handler\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=2)
        board = _board_with(work, review)

        mock_http = MagicMock()
        with (
            patch(
                "coord.board_doctor_policy.dispatch_nit_only_finisher",
                return_value=False,
            ) as mock_finisher,
            patch("coord.auto_loop._post_advisory_nits_notice") as mock_notice,
        ):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        mock_finisher.assert_called_once()
        assert actions[0].kind == "approved_with_nits"
        assert len(board.active) == 0
        assert work.review_state == "done"
        assert review.review_verdict == "approve"
        assert review.review_verdict_original == "request-changes"
        mock_notice.assert_called_once()

    def test_confirmed_absent_dispatch_fixes_false_never_calls_finisher(
        self, config: Config, tmp_path
    ) -> None:
        """The #1663 daemon-drain caller (`dispatch_fixes=False`) must never
        spawn a finisher leg either — same blast-radius rule that already
        gates `_dispatch_fix_for_review`."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "None — nothing here blocks the merge.\n"
            "## Minor observations (not blocking)\n"
            "- Low-value test could exercise the real handler\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=2)
        board = _board_with(work, review)

        mock_http = MagicMock()
        with (
            patch(
                "coord.board_doctor_policy.dispatch_nit_only_finisher",
            ) as mock_finisher,
            patch("coord.auto_loop._post_advisory_nits_notice"),
        ):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
                dispatch_fixes=False,
            )

        mock_finisher.assert_not_called()
        assert actions[0].kind == "approved_with_nits"

    def test_confirmed_absent_terminal_work_never_calls_finisher(
        self, config: Config, tmp_path
    ) -> None:
        """#522: a finisher leg is still a fix round against the reviewed
        work row, so merged/closed work must not be re-dispatched onto by
        Trigger A either — same guard `_dispatch_fix_for_review` applies."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "None — nothing here blocks the merge.\n"
            "## Minor observations (not blocking)\n"
            "- Low-value test could exercise the real handler\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=2)
        board = _board_with(work, review)

        mock_http = MagicMock()
        with (
            patch("coord.github_ops.work_is_terminal", return_value=True),
            patch(
                "coord.board_doctor_policy.dispatch_nit_only_finisher",
            ) as mock_finisher,
            patch("coord.auto_loop._post_advisory_nits_notice") as mock_notice,
        ):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        mock_finisher.assert_not_called()
        assert actions[0].kind == "approved_with_nits"
        mock_notice.assert_called_once()

    def test_confirmed_absent_ceiling_blocked_never_calls_finisher(
        self, config: Config, tmp_path
    ) -> None:
        """#3756: a drive-queue row that already gave up on the fix-round
        ceiling for this (repo, issue) must stop Trigger A too, not just
        `_dispatch_fix_for_review` — falls through to the #476 override
        instead of dead-ending the review."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "None — nothing here blocks the merge.\n"
            "## Minor observations (not blocking)\n"
            "- Low-value test could exercise the real handler\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=2)
        board = _board_with(work, review)

        mock_http = MagicMock()
        with (
            patch(
                "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
                return_value=True,
            ) as mock_blocked,
            patch(
                "coord.board_doctor_policy.dispatch_nit_only_finisher",
            ) as mock_finisher,
            patch("coord.auto_loop._post_advisory_nits_notice") as mock_notice,
        ):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        mock_blocked.assert_called_once_with("api", 1)
        mock_finisher.assert_not_called()
        assert actions[0].kind == "approved_with_nits"
        mock_notice.assert_called_once()

    def test_confirmed_absent_passes_reviewer_nits_text_to_finisher(
        self, config: Config, tmp_path
    ) -> None:
        """The finisher leg must receive the reviewer's actual nit text
        (#3835 finding f), not just a bare count — `dispatch_nit_only_finisher`
        gets called with ``nits=`` containing the "Minor observations"
        section body."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "None — nothing here blocks the merge.\n"
            "## Minor observations (not blocking)\n"
            "- Rename `tmp` to `scratch` for clarity\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=2)
        board = _board_with(work, review)

        mock_http = MagicMock()
        with patch(
            "coord.board_doctor_policy.dispatch_nit_only_finisher",
            return_value=True,
        ) as mock_finisher:
            process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        mock_finisher.assert_called_once()
        nits_kwarg = mock_finisher.call_args.kwargs["nits"]
        assert len(nits_kwarg) == 1
        assert "Rename `tmp` to `scratch`" in nits_kwarg[0]

    def test_real_blocking_finding_never_calls_finisher(
        self, config: Config, tmp_path
    ) -> None:
        """A real blocking finding must take the normal fix-dispatch path —
        `dispatch_nit_only_finisher` is only ever consulted once
        `classify_blocking_evidence` has confirmed the blocking section is
        empty, regardless of tier state."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking\n"
            "- Silent failure: toast suppression hides the error\n"
            "## Minor observations (not blocking)\n"
            "- Comment is slightly misleading\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=0)
        board = _board_with(work, review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-001"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with (
            patch("coord.auto_loop.record_dispatched_assignment"),
            patch(
                "coord.board_doctor_policy.dispatch_nit_only_finisher",
            ) as mock_finisher,
        ):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        mock_finisher.assert_not_called()
        assert actions[0].kind == "fix_dispatched"

    def test_prose_findings_under_blocking_heading_dispatch_fix(
        self, config: Config, tmp_path
    ) -> None:
        """#1456: a blocking section whose findings are paragraphs rather than
        bullets counts as unreadable, not empty — the bullet counter would
        otherwise report 0 and fail open."""
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "The worktree created on the early-exit path is never removed, so "
            "every failed dispatch leaks a directory until the disk fills.\n"
            "## Nits\n"
            "- Comment typo\n"
            "END_REVIEW\n"
        )
        review = _review_assignment()
        board = _board_with(_work_assignment(review_iteration=0), review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-1"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"
        assert review.review_verdict == "request-changes"


# ── Unit tests: _build_fix_briefing ─────────────────────────────────────────


class TestTerminalGuard522:
    """#522: never dispatch a fix / re-review for work whose issue is already
    closed or whose PR is already merged — root cause of the 2026-06-09 launch
    flood (#349 ×4, #194).  The guard is fail-open, so these tests opt in by
    patching the github_ops helpers (stubbed non-terminal by default)."""

    def _request_changes_log(self, tmp_path):
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\nMissing tests.\nEND_REVIEW\n"
        )
        return log_file

    def test_skips_fix_when_issue_closed(
        self, config: Config, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setattr("coord.github_ops.work_is_terminal", lambda *a, **k: True)
        review = _review_assignment()
        work = _work_assignment(review_iteration=0)
        board = _board_with(work, review)

        mock_http = MagicMock()
        actions = process_review_completion(
            review, board, config,
            log_path=str(self._request_changes_log(tmp_path)),
            http_client=mock_http,
        )

        assert [a.kind for a in actions] == ["terminal_skip"]
        assert board.active == []                  # nothing dispatched
        mock_http.post.assert_not_called()         # no agent /assign POST
        assert work.review_state == "done"         # review marked resolved

    def test_skips_fix_when_pr_merged_even_if_issue_open(
        self, config: Config, tmp_path, monkeypatch
    ) -> None:
        # issue stays OPEN (default stub); only the PR is merged — the quadraui
        # develop-merge case where merging does NOT auto-close the issue.
        # (work_is_terminal collapses both signals; the github_ops unit tests
        # cover the issue-open/PR-merged split directly.)
        monkeypatch.setattr("coord.github_ops.work_is_terminal", lambda *a, **k: True)
        review = _review_assignment()
        work = _work_assignment(review_iteration=0)
        board = _board_with(work, review)

        mock_http = MagicMock()
        actions = process_review_completion(
            review, board, config,
            log_path=str(self._request_changes_log(tmp_path)),
            http_client=mock_http,
        )

        assert [a.kind for a in actions] == ["terminal_skip"]
        assert board.active == []
        mock_http.post.assert_not_called()

    def test_dispatches_fix_when_not_terminal(
        self, config: Config, tmp_path
    ) -> None:
        # Default stub → non-terminal → the normal fix dispatch still fires.
        # Regression guard: the #522 check must not block legitimate fixes.
        review = _review_assignment()
        work = _work_assignment(review_iteration=0)
        board = _board_with(work, review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-001"}
        mock_http.post.return_value.raise_for_status = MagicMock()
        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(self._request_changes_log(tmp_path)),
                http_client=mock_http,
            )

        assert any(a.kind == "fix_dispatched" for a in actions)
        assert len(board.active) == 1
        mock_http.post.assert_called_once()

    def test_fix_completion_skips_rereview_when_terminal(
        self, config: Config, coord_db, monkeypatch
    ) -> None:
        from coord.state import load_board, save_board

        monkeypatch.setattr("coord.github_ops.work_is_terminal", lambda *a, **k: True)

        fix = _work_assignment(assignment_id="fix-1", review_iteration=1)
        fix.issue_title = "[fix-1] Fix the thing"
        fix.review_of_assignment_id = "work-abc"
        fix.review_state = "pending"
        save_board(Board(completed=[fix]))

        dispatched: dict = {}

        def fake_dispatch_review(*a, **k):
            dispatched["called"] = True
            return None

        monkeypatch.setattr("coord.auto_loop.dispatch_review", fake_dispatch_review)

        actions = run_for_fix_transition("fix-1", config)

        assert [a.kind for a in actions] == ["terminal_skip"]
        assert "called" not in dispatched          # dispatch_review never called
        loaded = load_board()
        assert loaded is not None
        reloaded = loaded.find_by_id("fix-1")
        assert reloaded is not None
        assert reloaded.review_state == "done"     # persisted to the board

    def test_fix_completion_skips_rereview_when_interactive(
        self, config: Config, coord_db, monkeypatch
    ) -> None:
        """#555: an *interactive* (provider_name='claude-pty') fix gets its
        re-review from the human-attended TUI flow, never a headless
        `claude -p` review — so the auto-loop dispatches nothing for it."""
        from coord.state import load_board, save_board

        fix = _work_assignment(assignment_id="fix-1", review_iteration=1)
        fix.issue_title = "[fix-1] Fix the thing"
        fix.review_of_assignment_id = "work-abc"
        fix.review_state = "pending"
        fix.provider_name = "claude-pty"
        save_board(Board(completed=[fix]))

        dispatched: dict = {}

        def fake_dispatch_review(*a, **k):
            dispatched["called"] = True
            return None

        monkeypatch.setattr("coord.auto_loop.dispatch_review", fake_dispatch_review)

        actions = run_for_fix_transition("fix-1", config)

        assert [a.kind for a in actions] == ["interactive_skip"]
        assert "called" not in dispatched          # no headless review dispatched
        _ = load_board()

    # The #349-×4 cache-collapse behaviour now lives in
    # coord.github_ops.work_is_terminal and is covered by
    # tests/test_github_ops.py::TestWorkIsTerminal::test_cache_collapses_repeat_calls.


class TestBuildFixBriefing:
    def test_contains_reviewer_findings(self) -> None:
        work = _work_assignment()
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "Missing test coverage for edge case X" in briefing

    def test_contains_iteration_info(self) -> None:
        work = _work_assignment()
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=2, max_iter=3)
        assert "iteration 2" in briefing
        assert "3" in briefing  # max shown

    def test_contains_branch_name(self) -> None:
        work = _work_assignment(branch="issue-42-cool-feature")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "issue-42-cool-feature" in briefing

    def test_contains_original_briefing(self) -> None:
        work = _work_assignment()
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "Original briefing text." in briefing

    def test_no_crash_when_work_has_no_briefing(self) -> None:
        work = replace(_work_assignment(), briefing="")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "Original work briefing" not in briefing  # omitted when empty

    def test_contains_do_not_change_branch_instruction(self) -> None:
        work = _work_assignment()
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "do not change the branch name" in briefing.lower()

    def test_requires_only_blocking_findings(self) -> None:
        work = _work_assignment()
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "Fix **every** item under the reviewer's *Blocking findings*" in briefing
        assert "Fix **every** issue identified by the reviewer" not in briefing
        assert "Address all findings completely" not in briefing

    def test_findings_without_a_blocking_section_are_all_blocking(self) -> None:
        work = _work_assignment()
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "treat every finding as blocking" in briefing

    def test_non_blocking_items_are_optional_and_confined(self) -> None:
        work = _work_assignment()
        findings = ReviewFindings(
            verdict="request-changes",
            body=(
                "## Blocking findings\n- Missing dependency in CI install\n\n"
                "## Non-blocking concerns\n- Export the new module in __all__\n\n"
                "## Nits\n- Docstring describes a call the example never makes"
            ),
        )
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        lowered = briefing.lower()
        assert "*non-blocking concerns* and *nits* are optional" in lowered
        assert "inside a file this branch already changes" in lowered
        assert "do **not** add a new file" in lowered
        assert "public api" in lowered
        assert "list each non-blocking concern or nit" in lowered
        assert "Missing dependency in CI install" in briefing
        assert "Export the new module in __all__" in briefing


class TestBuildFixBriefingTestAuthor:
    """#1176: a type="test-author" source row gets test-authoring-flavored
    fix instructions instead of the generic "implement + make tests pass"
    briefing — an oracle must stay RED, not turn green."""

    def test_contains_reviewer_findings(self) -> None:
        work = _work_assignment(type="test-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "Missing test coverage for edge case X" in briefing

    def test_does_not_instruct_making_tests_pass(self) -> None:
        """The generic fix briefing's "ensure all tests pass" is actively
        wrong guidance for an oracle that must stay RED until the real
        implementation lands — must not leak into the test-author variant."""
        work = _work_assignment(type="test-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "ensure all tests pass" not in briefing.lower()

    def test_instructs_staying_red(self) -> None:
        work = _work_assignment(type="test-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "red" in briefing.lower()

    def test_contains_branch_name(self) -> None:
        work = _work_assignment(type="test-author", branch="test-author-ms-3-slice-9")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "test-author-ms-3-slice-9" in briefing

    def test_contains_do_not_change_branch_instruction(self) -> None:
        work = _work_assignment(type="test-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "do not change the branch name" in briefing.lower()

    def test_contains_original_briefing(self) -> None:
        work = _work_assignment(type="test-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "Original briefing text." in briefing

    def test_work_type_still_gets_generic_briefing(self) -> None:
        """Regression guard: a plain type="work" bounce keeps today's
        wording unchanged."""
        work = _work_assignment(type="work")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "ensure all tests pass" in briefing.lower()


class TestBuildFixBriefingMockAuthor:
    """#2302: a type="mock-author" source row (Gate A) gets its own
    fix-briefing variant instead of the generic "implement + make tests
    pass" briefing — the diff is a specification (contract.md + rendered
    mocks), there is no suite to run, and the diff must stay confined to
    tests/acceptance/ms-NN/."""

    def test_contains_reviewer_findings(self) -> None:
        work = _work_assignment(type="mock-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "Missing test coverage for edge case X" in briefing

    def test_does_not_instruct_making_tests_pass(self) -> None:
        """The generic fix briefing's "ensure all tests pass" is wrong
        guidance for a specification diff with no suite behind it — must
        not leak into the mock-author variant."""
        work = _work_assignment(type="mock-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "ensure all tests pass" not in briefing.lower()
        assert "make them pass" not in briefing.lower()

    def test_instructs_confining_diff_to_acceptance_dir(self) -> None:
        work = _work_assignment(type="mock-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "tests/acceptance/ms-nn" in briefing.lower()
        assert "request-changes" in briefing.lower()

    def test_instructs_contract_and_mocks_agree_both_ways(self) -> None:
        work = _work_assignment(type="mock-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "both directions" in briefing.lower()

    def test_contains_branch_name(self) -> None:
        work = _work_assignment(type="mock-author", branch="ms-65-gate-a")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "ms-65-gate-a" in briefing

    def test_contains_do_not_change_branch_instruction(self) -> None:
        work = _work_assignment(type="mock-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "do not change the branch name" in briefing.lower()

    def test_contains_original_briefing(self) -> None:
        work = _work_assignment(type="mock-author")
        findings = _request_changes_findings()
        briefing = _build_fix_briefing(work, findings, iteration=1, max_iter=3)
        assert "Original briefing text." in briefing


# ── Unit tests: _fix_model_for_iteration ─────────────────────────────────────


def _config_with_models(
    *,
    default: str = "sonnet",
    escalation: list[str] | None = None,
    escalate_fix_model: bool = True,
) -> Config:
    """Build a Config with a tunable models ladder + escalate knob."""
    return Config(
        repos=[Repo(name="api", github="acme/api")],
        machines=[],
        models=ModelsConfig(
            default=default,
            escalation=escalation or ["haiku", "sonnet", "opus"],
        ),
        pipeline=PipelineConfig(escalate_fix_model=escalate_fix_model),
    )


class TestFixModelForIteration:
    def test_iteration_1_returns_base_default(self) -> None:
        cfg = _config_with_models(default="sonnet")
        assert _fix_model_for_iteration(cfg, 1) == "sonnet"

    def test_iteration_2_returns_next_rung(self) -> None:
        # default sonnet, ladder [haiku, sonnet, opus] → iter 2 escalates to opus
        cfg = _config_with_models(default="sonnet")
        assert _fix_model_for_iteration(cfg, 2) == "opus"

    def test_iteration_beyond_ladder_caps_at_top(self) -> None:
        cfg = _config_with_models(default="sonnet")
        # iter 3+ stays capped at the top of the ladder (opus)
        assert _fix_model_for_iteration(cfg, 3) == "opus"
        assert _fix_model_for_iteration(cfg, 10) == "opus"

    def test_escalates_one_rung_per_iteration_from_bottom(self) -> None:
        # default haiku, ladder [haiku, sonnet, opus]
        cfg = _config_with_models(default="haiku")
        assert _fix_model_for_iteration(cfg, 1) == "haiku"
        assert _fix_model_for_iteration(cfg, 2) == "sonnet"
        assert _fix_model_for_iteration(cfg, 3) == "opus"
        assert _fix_model_for_iteration(cfg, 4) == "opus"  # capped

    def test_returns_none_when_escalation_disabled(self) -> None:
        cfg = _config_with_models(escalate_fix_model=False)
        assert _fix_model_for_iteration(cfg, 1) is None
        assert _fix_model_for_iteration(cfg, 2) is None
        assert _fix_model_for_iteration(cfg, 5) is None

    def test_never_resolves_none_while_escalation_is_enabled(self) -> None:
        """#3322 acceptance: with `pipeline.escalate_fix_model: true`, no fix
        round may resolve `model=None`.

        quadraui#962's third round dispatched with no model at all, so the
        agent fell through to `claude -p`'s own default and the board kept no
        record of what actually ran. Every iteration a real chain can reach
        must name a model.
        """
        cfg = _config_with_models(default="sonnet")
        for iteration in range(1, 11):
            assert _fix_model_for_iteration(cfg, iteration) is not None

    def test_empty_default_falls_back_to_bottom_of_ladder(self) -> None:
        """#3322: an unset `models.default` must not silently disable the
        escalation ladder the operator explicitly turned on — fall back to the
        ladder's own bottom rung and climb from there."""
        cfg = _config_with_models(default="", escalation=["haiku", "sonnet", "opus"])
        assert _fix_model_for_iteration(cfg, 1) == "haiku"
        assert _fix_model_for_iteration(cfg, 2) == "sonnet"
        assert _fix_model_for_iteration(cfg, 3) == "opus"

    def test_none_only_when_there_is_no_model_to_name(self) -> None:
        """Both `models.default` and `models.escalation` empty is the one
        config that can still yield None — it names no model anywhere."""
        # `_config_with_models` treats an empty ladder as "use the default
        # ladder", so build this one directly.
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            models=ModelsConfig(default="", escalation=[]),
            pipeline=PipelineConfig(escalate_fix_model=True),
        )
        assert _fix_model_for_iteration(cfg, 1) is None


class TestFixModelForIterationClassifiesFailureText:
    """#3360: a compliance-nit failure text gates the LAST climb — the
    rung this iteration would otherwise buy on top of iteration-1's. Passing
    no `failure_text` (the default) preserves the old pure-iteration ladder
    exactly, so every test above is unaffected."""

    _RATCHET_TEXT = (
        "FAILED tests/test_sqlite_connect_ratchet.py::"
        "test_sqlite_connect_site_counts_are_pinned - the pinned count "
        "changed"
    )
    _BEHAVIOURAL_TEXT = (
        "FAILED tests/test_widget.py::test_returns_sorted - "
        "AssertionError: assert [3, 1, 2] == [1, 2, 3]"
    )

    def test_compliance_failure_stays_on_iteration_1s_rung(self) -> None:
        cfg = _config_with_models(default="sonnet")
        assert (
            _fix_model_for_iteration(cfg, 2, failure_text=self._RATCHET_TEXT)
            == "sonnet"
        )

    def test_capability_failure_still_climbs(self) -> None:
        cfg = _config_with_models(default="sonnet")
        assert (
            _fix_model_for_iteration(cfg, 2, failure_text=self._BEHAVIOURAL_TEXT)
            == "opus"
        )

    def test_no_failure_text_defaults_to_not_escalating(self) -> None:
        # #3360: "unknown" (no evidence) also defaults to NOT escalating —
        # explicit empty string, distinct from the `None` default below
        # which preserves the OLD pure-iteration behaviour for callers with
        # nothing to pass.
        cfg = _config_with_models(default="sonnet")
        assert _fix_model_for_iteration(cfg, 2, failure_text="") == "sonnet"

    def test_iteration_1_is_unaffected_by_failure_text(self) -> None:
        # Iteration 1 never climbs regardless — nothing to gate.
        cfg = _config_with_models(default="sonnet")
        assert (
            _fix_model_for_iteration(cfg, 1, failure_text=self._BEHAVIOURAL_TEXT)
            == "sonnet"
        )

    def test_omitting_failure_text_preserves_old_pure_iteration_ladder(self) -> None:
        cfg = _config_with_models(default="sonnet")
        assert _fix_model_for_iteration(cfg, 2) == "opus"


class TestFixModelForIterationHonoursPreviousRung:
    """#3360 round-2 review: the classifier gate must hold for EVERY bounce,
    not just iteration 1→2.

    The original implementation replayed the ladder from the iteration
    counter and only classified the LAST marginal step, so it assumed every
    earlier bounce had escalated. Under the repo's default ladder
    (``[haiku, sonnet, opus]``, default ``sonnet``) the SAME
    compliance-classified ratchet text repeated at every round still reached
    the top of the ladder by round 3::

        it=1 -> sonnet   it=2 -> sonnet   it=3 -> opus (WRONG)

    Threading ``previous_model`` (what round N-1 REALLY dispatched at, read
    off the board by ``last_fix_model_for_branch``) is what makes the gate
    stick.
    """

    _RATCHET_TEXT = (
        "FAILED tests/test_sqlite_connect_ratchet.py::"
        "test_sqlite_connect_site_counts_are_pinned - the pinned count "
        "changed"
    )
    _BEHAVIOURAL_TEXT = (
        "FAILED tests/test_widget.py::test_returns_sorted - "
        "AssertionError: assert [3, 1, 2] == [1, 2, 3]"
    )

    def test_repeated_compliance_failure_never_climbs_the_ladder(self) -> None:
        """The reviewer's exact repro, with the real previous rung fed back
        in each round: the ladder stays flat for every iteration inside
        `pipeline.max_review_iterations` (default 5)."""
        cfg = _config_with_models(default="sonnet")
        previous: str | None = None
        seen: list[str | None] = []
        for iteration in range(1, 6):
            model = _fix_model_for_iteration(
                cfg, iteration,
                failure_text=self._RATCHET_TEXT,
                previous_model=previous,
            )
            seen.append(model)
            previous = model
        assert seen == ["sonnet"] * 5

    def test_compliance_at_iteration_3_stays_on_the_real_previous_rung(self) -> None:
        cfg = _config_with_models(default="sonnet")
        assert (
            _fix_model_for_iteration(
                cfg, 3,
                failure_text=self._RATCHET_TEXT,
                previous_model="sonnet",
            )
            == "sonnet"
        )

    def test_capability_failure_climbs_one_rung_from_the_real_previous(self) -> None:
        # Round 3 after two compliance-gated rounds on sonnet: a genuine
        # behavioural failure buys exactly ONE rung, not the top of the
        # ladder the iteration counter would have assumed.
        cfg = _config_with_models(default="haiku")
        assert (
            _fix_model_for_iteration(
                cfg, 3,
                failure_text=self._BEHAVIOURAL_TEXT,
                previous_model="haiku",
            )
            == "sonnet"
        )

    def test_mixed_chain_climbs_only_on_the_capability_rounds(self) -> None:
        """A compliance round between two capability rounds must not be
        'made up for' later — the chain climbs once per capability failure
        and never more."""
        cfg = _config_with_models(default="haiku")
        texts = [
            self._BEHAVIOURAL_TEXT,   # it=1 (never climbs anyway)
            self._RATCHET_TEXT,       # it=2 → stays haiku
            self._BEHAVIOURAL_TEXT,   # it=3 → haiku → sonnet
            self._RATCHET_TEXT,       # it=4 → stays sonnet
            self._BEHAVIOURAL_TEXT,   # it=5 → sonnet → opus
        ]
        previous: str | None = None
        seen: list[str | None] = []
        for iteration, text in enumerate(texts, start=1):
            model = _fix_model_for_iteration(
                cfg, iteration, failure_text=text, previous_model=previous,
            )
            seen.append(model)
            previous = model
        assert seen == ["haiku", "haiku", "sonnet", "sonnet", "opus"]

    def test_previous_model_is_ignored_when_off_ladder(self) -> None:
        """An explicit `--model` the escalation list doesn't contain gives no
        rung to step from — fall back to the pure-iteration recompute rather
        than freezing escalation forever."""
        cfg = _config_with_models(default="sonnet")
        assert (
            _fix_model_for_iteration(
                cfg, 2,
                failure_text=self._BEHAVIOURAL_TEXT,
                previous_model="some-custom-model",
            )
            == "opus"
        )

    def test_previous_model_does_not_override_iteration_1(self) -> None:
        # Iteration 1 restarts the fix ladder at models.default regardless of
        # what any earlier row recorded.
        cfg = _config_with_models(default="sonnet")
        assert (
            _fix_model_for_iteration(
                cfg, 1,
                failure_text=self._BEHAVIOURAL_TEXT,
                previous_model="opus",
            )
            == "sonnet"
        )

    def test_omitting_previous_model_preserves_old_behaviour(self) -> None:
        cfg = _config_with_models(default="sonnet")
        assert _fix_model_for_iteration(cfg, 3) == "opus"
        assert _fix_model_for_iteration(cfg, 2) == "opus"


class TestFixModelForIterationLabelFloor:
    """The issue's ``models.labels`` model floors every fix rung."""

    def _cfg(self) -> Config:
        cfg = _config_with_models(default="sonnet")
        cfg.models.labels = {"tier:large": "opus", "tier:small": "haiku"}
        return cfg

    def test_first_fix_of_a_large_issue_starts_at_the_label_model(self) -> None:
        assert _fix_model_for_iteration(
            self._cfg(), 1, issue_labels=["tier:large"],
        ) == "opus"

    def test_compliance_nit_never_drops_below_the_label_model(self) -> None:
        assert _fix_model_for_iteration(
            self._cfg(), 3,
            failure_text="ratchet baseline exceeded",
            previous_model="sonnet",
            issue_labels=["tier:large"],
        ) == "opus"

    def test_a_lower_label_model_does_not_lower_the_default(self) -> None:
        assert _fix_model_for_iteration(
            self._cfg(), 1, issue_labels=["tier:small"],
        ) == "sonnet"

    def test_no_labels_keeps_the_default(self) -> None:
        assert _fix_model_for_iteration(self._cfg(), 1, issue_labels=None) == "sonnet"


class TestLastFixModelForBranch:
    """#3360 round-2 review: the board-backed answer to 'what rung did the
    previous fix round actually dispatch at?'."""

    def _row(
        self,
        assignment_id: str,
        *,
        iteration: int,
        model: str | None,
        branch: str = "issue-1-fix",
        dispatched_at: float = 0.0,
        repo_name: str = "api",
        issue_number: int = 1,
        type: str = "work",  # noqa: A002
    ) -> Assignment:
        return replace(
            _work_assignment(
                assignment_id=assignment_id,
                branch=branch,
                review_iteration=iteration,
                type=type,
            ),
            model=model,
            dispatched_at=dispatched_at,
            repo_name=repo_name,
            issue_number=issue_number,
        )

    def _board(self, *rows: Assignment) -> Board:
        return Board(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            active=[],
            completed=list(rows),
        )

    def _ask(self, board: Board, before: int) -> str | None:
        return last_fix_model_for_branch(
            board,
            repo_name="api",
            issue_number=1,
            branch="issue-1-fix",
            before_iteration=before,
        )

    def test_returns_none_on_a_fresh_chain(self) -> None:
        board = self._board(self._row("work-abc", iteration=0, model="opus"))
        assert self._ask(board, 1) is None

    def test_ignores_the_iteration_0_work_row(self) -> None:
        """Round 1 restarts at models.default — the original work dispatch's
        model (from labels/operator choice) is not a fix-ladder rung."""
        board = self._board(self._row("work-abc", iteration=0, model="opus"))
        assert self._ask(board, 2) is None

    def test_returns_the_highest_round_below_the_target(self) -> None:
        board = self._board(
            self._row("work-abc", iteration=0, model="sonnet"),
            self._row("fix-1", iteration=1, model="sonnet"),
            self._row("fix-2", iteration=2, model="haiku"),
        )
        assert self._ask(board, 3) == "haiku"
        assert self._ask(board, 2) == "sonnet"

    def test_ignores_rows_at_or_above_the_target_iteration(self) -> None:
        board = self._board(
            self._row("fix-1", iteration=1, model="sonnet"),
            self._row("fix-3", iteration=3, model="opus"),
        )
        assert self._ask(board, 3) == "sonnet"

    def test_skips_rows_with_no_recorded_model(self) -> None:
        board = self._board(
            self._row("fix-1", iteration=1, model="sonnet"),
            self._row("fix-2", iteration=2, model=None),
        )
        assert self._ask(board, 3) == "sonnet"

    def test_ties_break_on_most_recent_dispatch(self) -> None:
        board = self._board(
            self._row("fix-2a", iteration=2, model="haiku", dispatched_at=10.0),
            self._row("fix-2b", iteration=2, model="sonnet", dispatched_at=20.0),
        )
        assert self._ask(board, 3) == "sonnet"

    def test_scans_active_rows_too(self) -> None:
        board = self._board()
        board.active.append(self._row("fix-1", iteration=1, model="sonnet"))
        assert self._ask(board, 2) == "sonnet"

    def test_other_branches_repos_and_issues_do_not_leak(self) -> None:
        board = self._board(
            self._row("other-branch", iteration=1, model="opus", branch="issue-1-alt"),
            self._row("other-repo", iteration=1, model="opus", repo_name="web"),
            self._row("other-issue", iteration=1, model="opus", issue_number=2),
        )
        assert self._ask(board, 2) is None

    def test_review_rows_are_excluded(self) -> None:
        board = self._board()
        board.completed.append(
            replace(
                _review_assignment(assignment_id="review-1"),
                model="opus",
                review_iteration=1,
            )
        )
        assert self._ask(board, 2) is None


class TestFixModelDispatch:
    """The escalated model lands on both the POST payload and the Assignment."""

    def _dispatch(self, config: Config, tmp_path) -> tuple[Any, Any]:
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nFix.\nEND_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=0)
        board = _board_with(work, review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-001"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        sent_payload = mock_http.post.call_args.kwargs["json"]
        fix = board.active[0]
        return sent_payload, fix

    def test_payload_and_assignment_carry_base_model_on_first_fix(
        self, tmp_path
    ) -> None:
        cfg = Config(
            repos=[Repo(name="api", github="acme/api", default_branch="main")],
            machines=[
                Machine(
                    name="laptop", host="laptop.tail",
                    repos=["api"], repo_paths={"api": "/work/api"},
                )
            ],
            reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
            models=ModelsConfig(default="sonnet", escalation=["haiku", "sonnet", "opus"]),
            pipeline=PipelineConfig(auto_loop=True, escalate_fix_model=True),
        )
        # work.review_iteration=0 → next_iteration=1 → base model "sonnet"
        payload, fix = self._dispatch(cfg, tmp_path)
        assert payload["model"] == "sonnet"
        assert fix.model == "sonnet"

    def test_no_model_set_when_escalation_disabled(self, tmp_path) -> None:
        cfg = Config(
            repos=[Repo(name="api", github="acme/api", default_branch="main")],
            machines=[
                Machine(
                    name="laptop", host="laptop.tail",
                    repos=["api"], repo_paths={"api": "/work/api"},
                )
            ],
            reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
            pipeline=PipelineConfig(auto_loop=True, escalate_fix_model=False),
        )
        payload, fix = self._dispatch(cfg, tmp_path)
        assert "model" not in payload  # legacy behaviour: no model key
        assert fix.model is None


class TestRound3ComplianceBounceDoesNotEscalate:
    """#3360 round-2 review, end to end through the headless review→fix door.

    Drives `process_review_completion` on a chain that has ALREADY spent two
    compliance-gated fix rounds on ``sonnet`` and asserts round 3 dispatches
    on ``sonnet`` again — both on the wire payload and on the board row.
    Before the fix this dispatched ``opus``: the baseline rung was replayed
    from the iteration counter (which assumes every earlier round escalated)
    and only the last marginal step was ever classified.
    """

    _RATCHET_REVIEW_BODY = (
        "## Blocking findings\n"
        "- tests/test_sqlite_connect_ratchet.py fails: the pinned "
        "sqlite3.connect call-site count is stale. Update the ratchet.\n"
    )
    _BEHAVIOURAL_REVIEW_BODY = (
        "## Blocking findings\n"
        "- The sort comparator is wrong: assert [3, 1, 2] == [1, 2, 3] in "
        "tests/test_widget.py::test_returns_sorted.\n"
    )

    def _config(self) -> Config:
        return Config(
            repos=[Repo(name="api", github="acme/api", default_branch="main")],
            machines=[
                Machine(
                    name="laptop", host="laptop.tail",
                    repos=["api"], repo_paths={"api": "/work/api"},
                )
            ],
            reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
            models=ModelsConfig(
                default="sonnet", escalation=["haiku", "sonnet", "opus"],
            ),
            pipeline=PipelineConfig(auto_loop=True, escalate_fix_model=True),
        )

    def _dispatch_round_3(self, tmp_path, review_body: str) -> tuple[Any, Any]:
        log_file = tmp_path / "review.log"
        log_file.write_text(
            f"REVIEW_VERDICT: request-changes\nREVIEW_BODY:\n{review_body}\nEND_REVIEW\n"
        )
        # The chain so far: original work (round 0), then two fix rounds that
        # both stayed on sonnet because both failures were compliance nits.
        work0 = _work_assignment(assignment_id="work-abc", review_iteration=0)
        fix1 = replace(
            _work_assignment(assignment_id="fix-1", review_iteration=1),
            model="sonnet", dispatched_at=10.0,
        )
        fix2 = replace(
            _work_assignment(assignment_id="fix-2", review_iteration=2),
            model="sonnet", dispatched_at=20.0,
        )
        review = replace(
            _review_assignment(assignment_id="review-3", review_of="fix-2"),
            dispatched_at=30.0,
        )
        board = Board(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            active=[],
            completed=[work0, fix1, fix2, review],
        )

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-003"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            process_review_completion(
                review, board, self._config(),
                log_path=str(log_file),
                http_client=mock_http,
            )

        return mock_http.post.call_args.kwargs["json"], board.active[0]

    def test_third_compliance_bounce_stays_on_the_previous_rung(
        self, tmp_path
    ) -> None:
        payload, fix = self._dispatch_round_3(tmp_path, self._RATCHET_REVIEW_BODY)
        assert fix.review_iteration == 3
        assert payload["model"] == "sonnet"
        assert fix.model == "sonnet"

    def test_third_capability_bounce_still_climbs_exactly_one_rung(
        self, tmp_path
    ) -> None:
        payload, fix = self._dispatch_round_3(
            tmp_path, self._BEHAVIOURAL_REVIEW_BODY,
        )
        assert fix.review_iteration == 3
        assert payload["model"] == "opus"
        assert fix.model == "opus"


# ── Unit tests: config parsing ───────────────────────────────────────────────


class TestPipelineConfigParsing:
    def test_auto_loop_defaults_to_true(self, tmp_path) -> None:
        from coord.config import load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        )
        cfg = load(p)
        assert cfg.pipeline.auto_loop is True

    def test_max_review_iterations_defaults_to_5(self, tmp_path) -> None:
        from coord.config import load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        )
        cfg = load(p)
        assert cfg.pipeline.max_review_iterations == 5

    def test_can_disable_auto_loop(self, tmp_path) -> None:
        from coord.config import load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
            "pipeline:\n  auto_loop: false\n  max_review_iterations: 5\n"
        )
        cfg = load(p)
        assert cfg.pipeline.auto_loop is False
        assert cfg.pipeline.max_review_iterations == 5

    def test_invalid_auto_loop_raises(self, tmp_path) -> None:
        from coord.config import ConfigError, load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
            "pipeline:\n  auto_loop: yes_please\n"
        )
        with pytest.raises(ConfigError, match="pipeline.auto_loop must be a boolean"):
            load(p)

    def test_invalid_max_review_iterations_raises(self, tmp_path) -> None:
        from coord.config import ConfigError, load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
            "pipeline:\n  max_review_iterations: 0\n"
        )
        with pytest.raises(
            ConfigError, match="pipeline.max_review_iterations must be a positive integer"
        ):
            load(p)

    def test_escalate_fix_model_defaults_to_true(self, tmp_path) -> None:
        from coord.config import load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        )
        cfg = load(p)
        assert cfg.pipeline.escalate_fix_model is True

    def test_can_disable_escalate_fix_model(self, tmp_path) -> None:
        from coord.config import load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
            "pipeline:\n  escalate_fix_model: false\n"
        )
        cfg = load(p)
        assert cfg.pipeline.escalate_fix_model is False

    def test_invalid_escalate_fix_model_raises(self, tmp_path) -> None:
        from coord.config import ConfigError, load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
            "pipeline:\n  escalate_fix_model: maybe\n"
        )
        with pytest.raises(
            ConfigError, match="pipeline.escalate_fix_model must be a boolean"
        ):
            load(p)

    def test_auto_dispatch_stalled_defaults_to_false(self, tmp_path) -> None:
        """#1478: the stalled-pipeline sweeper's dispatch arm ships dark —
        detection/narration (#1441) is unconditional; only the action is
        gated, and it's opt-in."""
        from coord.config import load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        )
        cfg = load(p)
        assert cfg.pipeline.auto_dispatch_stalled is False

    def test_can_enable_auto_dispatch_stalled(self, tmp_path) -> None:
        from coord.config import load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
            "pipeline:\n  auto_dispatch_stalled: true\n"
        )
        cfg = load(p)
        assert cfg.pipeline.auto_dispatch_stalled is True

    def test_invalid_auto_dispatch_stalled_raises(self, tmp_path) -> None:
        from coord.config import ConfigError, load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
            "pipeline:\n  auto_dispatch_stalled: maybe\n"
        )
        with pytest.raises(
            ConfigError, match="pipeline.auto_dispatch_stalled must be a boolean"
        ):
            load(p)

    def test_auto_heal_phantom_rows_defaults_to_true(self, tmp_path) -> None:
        """#2536: unlike auto_dispatch_stalled, the phantom-row self-heal
        sweep ships lit — every action it takes is gated behind a
        confirmed-dead liveness read plus an aged-out wall-clock buffer, and
        it never dispatches work or touches a branch."""
        from coord.config import load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        )
        cfg = load(p)
        assert cfg.pipeline.auto_heal_phantom_rows is True

    def test_can_disable_auto_heal_phantom_rows(self, tmp_path) -> None:
        from coord.config import load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
            "pipeline:\n  auto_heal_phantom_rows: false\n"
        )
        cfg = load(p)
        assert cfg.pipeline.auto_heal_phantom_rows is False

    def test_invalid_auto_heal_phantom_rows_raises(self, tmp_path) -> None:
        from coord.config import ConfigError, load

        p = tmp_path / "coordinator.yml"
        p.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
            "pipeline:\n  auto_heal_phantom_rows: maybe\n"
        )
        with pytest.raises(
            ConfigError, match="pipeline.auto_heal_phantom_rows must be a boolean"
        ):
            load(p)


# ── Unit tests: Assignment.review_iteration persistence ─────────────────────


class TestReviewIterationPersistence:
    def test_review_iteration_saved_and_loaded(self, coord_db) -> None:
        from coord.state import load_board, save_board

        work = _work_assignment(review_iteration=2)
        work.status = "done"
        board = Board(completed=[work])
        save_board(board)

        loaded = load_board()
        assert loaded is not None
        found = loaded.find_by_id("work-abc")
        assert found is not None
        assert found.review_iteration == 2

    def test_review_iteration_defaults_to_zero_when_absent(self, coord_db) -> None:
        from coord.state import load_board, save_board

        work = _work_assignment()  # review_iteration=0 by default
        work.status = "done"
        board = Board(completed=[work])
        save_board(board)

        loaded = load_board()
        assert loaded is not None
        found = loaded.find_by_id("work-abc")
        assert found is not None
        assert found.review_iteration == 0


# ── Integration test: full work → review → fix → review → approve cycle ─────


class TestFullCycle:
    """End-to-end simulation of the auto-loop using mocked HTTP and log files."""

    def test_work_review_fix_review_approve(self, config: Config, tmp_path, coord_db) -> None:
        """Simulate: work done → review requests changes → fix dispatched →
        second review approves → pipeline advances."""
        from coord.state import load_board, save_board

        # -- Round 1: work assignment completes --
        work = _work_assignment(assignment_id="w-1", review_iteration=0)
        board = Board(completed=[work])
        save_board(board)

        # -- Round 2: review requests changes --
        review_log = tmp_path / "review1.log"
        review_log.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "Missing input validation on the endpoint.\n"
            "END_REVIEW\n"
        )
        review1 = _review_assignment(assignment_id="r-1", review_of="w-1")
        review1.status = "done"
        board2 = load_board()
        assert board2 is not None
        board2.completed.append(review1)
        save_board(board2)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-1"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review1, board2, config,
                log_path=str(review_log),
                http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"
        fix1 = board2.active[0]
        assert fix1.assignment_id == "fix-1"
        assert fix1.review_iteration == 1
        assert "Missing input validation" in fix1.briefing
        save_board(board2)

        # -- Round 3: fix completes, second review approves --
        review2_log = tmp_path / "review2.log"
        review2_log.write_text(
            "REVIEW_VERDICT: approve\n"
            "REVIEW_BODY:\n"
            "Validation added. Tests pass. LGTM.\n"
            "END_REVIEW\n"
        )
        # Transition fix-1 to done
        board3 = load_board()
        assert board3 is not None
        fix1_on_board = board3.find_by_id("fix-1")
        assert fix1_on_board is not None
        assert fix1_on_board.review_iteration == 1
        fix1_on_board.status = "done"
        board3.completed.append(
            board3.active.pop(board3.active.index(fix1_on_board))
        )

        review2 = _review_assignment(assignment_id="r-2", review_of="fix-1")
        review2.status = "done"
        board3.completed.append(review2)
        save_board(board3)

        actions2 = process_review_completion(
            review2, board3, config,
            log_path=str(review2_log),
        )

        assert actions2[0].kind == "approved"
        # fix-1's review_state was updated to "done"
        fix1_final = board3.find_by_id("fix-1")
        assert fix1_final is not None
        assert fix1_final.review_state == "done"

    def test_scoped_rereview_linked_to_stale_round_re_parents_onto_newest(
        self, config: Config, tmp_path, coord_db,
    ) -> None:
        """#3891: a SCOPED re-review's ``review_of_assignment_id`` can stay
        anchored to an OLDER, superseded round on the same chain (the
        ``maybe_scoped_review_for_completed_fix``/``dispatch_scoped_review``
        claim-key shape) rather than the fix round it actually reviewed.

        work A → request-changes → fix round B → re-review completes, but
        is recorded with ``review_of_assignment_id=A`` (the stale anchor) —
        the approval must still land on B: B gets ``review_state="done"``,
        ``review_verdict="approve"``, and the review itself is re-parented
        onto B (in memory AND durably) so every later reader keyed on
        ``review_of_assignment_id`` (not just this one call) agrees.
        """
        from coord.state import load_board, save_board

        work = _work_assignment(assignment_id="w-1", review_iteration=0)
        board = Board(completed=[work])
        save_board(board)

        review_log = tmp_path / "review1.log"
        review_log.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "Missing input validation on the endpoint.\n"
            "END_REVIEW\n"
        )
        review1 = _review_assignment(assignment_id="r-1", review_of="w-1")
        review1.status = "done"
        board2 = load_board()
        assert board2 is not None
        board2.completed.append(review1)
        save_board(board2)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-1"}
        mock_http.post.return_value.raise_for_status = MagicMock()
        with patch("coord.auto_loop.record_dispatched_assignment"):
            process_review_completion(
                review1, board2, config,
                log_path=str(review_log),
                http_client=mock_http,
            )
        save_board(board2)

        board3 = load_board()
        assert board3 is not None
        fix1_on_board = board3.find_by_id("fix-1")
        assert fix1_on_board is not None
        fix1_on_board.status = "done"
        # The scoped re-review below must be able to prove it was actually
        # dispatched AFTER this round became ready — give it a real
        # `finished_at` rather than leaving the field unset.
        fix1_on_board.finished_at = (fix1_on_board.dispatched_at or 0.0) + 50.0
        board3.completed.append(
            board3.active.pop(board3.active.index(fix1_on_board))
        )

        # #3891: the scoped re-review is dispatched with the STALE anchor
        # ("w-1", the original round) as its review_of_assignment_id —
        # exactly the shape `dispatch_scoped_review` produces today — not
        # "fix-1", the round it actually reviewed. Its own dispatch happens
        # well AFTER fix-1 became ready, so it genuinely could have read
        # that head — the evidence the re-parent gate requires.
        review2_log = tmp_path / "review2.log"
        review2_log.write_text(
            "REVIEW_VERDICT: approve\n"
            "REVIEW_BODY:\n"
            "Validation added. Tests pass. LGTM.\n"
            "END_REVIEW\n"
        )
        review2 = _review_assignment(assignment_id="r-2", review_of="w-1")
        review2.status = "done"
        review2.dispatched_at = fix1_on_board.finished_at + 10.0
        review2.finished_at = review2.dispatched_at + 5.0
        board3.completed.append(review2)
        save_board(board3)

        actions2 = process_review_completion(
            review2, board3, config,
            log_path=str(review2_log),
        )

        assert actions2[0].kind == "approved"
        fix1_final = board3.find_by_id("fix-1")
        assert fix1_final is not None
        assert fix1_final.review_state == "done"
        assert fix1_final.review_verdict == "approve"
        # The original round must NOT have silently absorbed the approval.
        w1_final = board3.find_by_id("w-1")
        assert w1_final is not None
        assert w1_final.review_verdict != "approve"
        # The review itself is re-parented, in memory...
        assert review2.review_of_assignment_id == "fix-1"
        # ...and durably, so a fresh read agrees too.
        board4 = load_board()
        assert board4 is not None
        review2_reloaded = board4.find_by_id("r-2")
        assert review2_reloaded is not None
        assert review2_reloaded.review_of_assignment_id == "fix-1"

    def test_rereview_not_reparented_when_it_predates_the_newer_round(
        self, config: Config, coord_db,
    ) -> None:
        """A review that finished long BEFORE a newer round on the same
        chain was even dispatched has no way to have read that round's
        head. Crediting it anyway would invert #3668's guarantee that a
        review of an older leg never satisfies the review gate for a newer
        one — so the verdict must stay on the round it was actually
        dispatched to review, and the newer round must be left untouched.
        """
        from coord.state import save_board

        old_work = _work_assignment(assignment_id="w-1", review_iteration=0)
        new_work = _work_assignment(
            assignment_id="fix-1", review_iteration=1,
        )
        new_work.dispatched_at = 1000.0
        new_work.finished_at = 1050.0
        new_work.review_state = "dispatched"
        board = Board(completed=[old_work, new_work])
        save_board(board)

        # r-2 finished long before fix-1 was even dispatched — it could
        # only have reviewed w-1, regardless of which id it is parented to.
        review = _review_assignment(assignment_id="r-2", review_of="w-1")
        review.dispatched_at = 1.0
        review.finished_at = 2.0
        review.review_verdict = "approve"

        work = propagate_review_verdict(review, board, config)

        assert work is not None
        assert work.assignment_id == "w-1"
        assert review.review_of_assignment_id == "w-1"
        fix1 = board.find_by_id("fix-1")
        assert fix1 is not None
        assert fix1.review_state == "dispatched"
        assert fix1.review_verdict is None

    def test_scoped_rereview_reparents_via_review_scoped_work_id_despite_clock_skew(
        self, config: Config, coord_db,
    ) -> None:
        """#4029: the dispatch-time-recorded ``review_scoped_work_id`` must
        win over the #3891 timestamp heuristic — which compares the
        review's own ``dispatched_at`` (stamped by the coordinator process)
        against the fix round's ``finished_at`` (self-reported by the fix
        worker's OWN agent process, on a possibly different machine). A few
        seconds of clock skew between those two machines is exactly the
        shape that flipped ``review_could_have_seen_head`` false in
        production (claude-coordinator#4027, quadraui#2448) even though the
        scoped review was genuinely dispatched to review the fix round.
        """
        from coord.state import save_board

        work = _work_assignment(assignment_id="w-1", review_iteration=0)
        fix1 = _work_assignment(assignment_id="fix-1", review_iteration=1)
        # The fix worker's own agent clock reports it finished at 1050 —
        # but the scoped review below (dispatched by a DIFFERENT, skewed
        # coordinator-side clock) reports a `dispatched_at` BEFORE that,
        # which would make the old timestamp-only heuristic refuse to
        # credit it to fix-1 at all.
        fix1.dispatched_at = 1000.0
        fix1.finished_at = 1050.0
        fix1.review_state = "dispatched"
        board = Board(completed=[work, fix1])
        save_board(board)

        review = _review_assignment(assignment_id="r-2", review_of="w-1")
        # Clock-skewed: earlier than fix1.finished_at, so
        # `review_could_have_seen_head` alone would say "no".
        review.dispatched_at = 1020.0
        review.finished_at = 1030.0
        review.review_verdict = "approve"
        review.review_scoped = True
        # #4029: the exact id `dispatch_scoped_review` stamps at dispatch
        # time — deterministic, no clock comparison involved.
        review.review_scoped_work_id = "fix-1"

        work_result = propagate_review_verdict(review, board, config)

        assert work_result is not None
        assert work_result.assignment_id == "fix-1"
        assert review.review_of_assignment_id == "fix-1"
        fix1_final = board.find_by_id("fix-1")
        assert fix1_final is not None
        assert fix1_final.review_state == "done"
        assert fix1_final.review_verdict == "approve"
        # The original round must not have silently absorbed the approval.
        w1_final = board.find_by_id("w-1")
        assert w1_final is not None
        assert w1_final.review_verdict != "approve"

    def test_scoped_rereview_falls_through_when_review_scoped_work_id_is_stale(
        self, config: Config, coord_db,
    ) -> None:
        """#4029 review: a live merge-queue entry is only re-keyed to a
        newer round ON APPROVAL (``refresh_entry_assignment``), so a scoped
        re-review dispatched during a request-changes bounce can carry
        ``review_scoped_work_id`` pointed at the chain's ROOT work leg even
        though it actually reviewed a newer fix round. Trusting that stale
        id unconditionally reproduces #4029 exactly: the verdict lands on
        the root and the fix leg is left wedged at
        ``review_state='dispatched'`` forever. The composed resolution must
        recognize the recorded leg is older than the issue's newest done
        leg and fall through to the #3891 timestamp heuristic instead.
        """
        from coord.state import save_board

        root = _work_assignment(assignment_id="w-1", review_iteration=0)
        fix1 = _work_assignment(assignment_id="fix-1", review_iteration=1)
        fix1.dispatched_at = 1000.0
        fix1.finished_at = 1050.0
        fix1.review_state = "dispatched"
        board = Board(completed=[root, fix1])
        save_board(board)

        review = _review_assignment(assignment_id="r-2", review_of="w-1")
        # Dispatched well after fix-1's head was ready — genuinely could
        # have reviewed it.
        review.dispatched_at = 1100.0
        review.finished_at = 1150.0
        review.review_verdict = "approve"
        review.review_scoped = True
        # Stale: still keyed to the chain root, as a not-yet-re-keyed
        # merge-queue entry would be during a request-changes bounce.
        review.review_scoped_work_id = "w-1"

        work_result = propagate_review_verdict(review, board, config)

        assert work_result is not None
        assert work_result.assignment_id == "fix-1"
        assert review.review_of_assignment_id == "fix-1"
        fix1_final = board.find_by_id("fix-1")
        assert fix1_final is not None
        assert fix1_final.review_state == "done"
        assert fix1_final.review_verdict == "approve"
        w1_final = board.find_by_id("w-1")
        assert w1_final is not None
        assert w1_final.review_verdict != "approve"

    def test_max_iterations_stops_at_configured_limit(
        self, config: Config, tmp_path
    ) -> None:
        """After max_review_iterations fix rounds, the loop stops and posts notice."""
        review_log = tmp_path / "review.log"
        review_log.write_text(
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nStill broken.\nEND_REVIEW\n"
        )

        # work already at max (review_iteration == max_review_iterations == 3)
        work = _work_assignment(review_iteration=3)
        review = _review_assignment(review_of="work-abc")
        board = _board_with(work, review)

        with patch("coord.auto_loop._post_max_iterations_notice") as mock_notice:
            actions = process_review_completion(
                review, board, config, log_path=str(review_log)
            )

        assert actions[0].kind == "max_iterations"
        # #3322: the notice now carries the round count read off the whole
        # branch chain, so a sweep that hands us the iteration-0 row can't
        # tell the human "completed 0 fix round(s)".
        mock_notice.assert_called_once_with(work, config, completed_rounds=3)
        assert len(board.active) == 0  # no fix dispatched


# ── Unit tests: run_for_review_transition (notify integration) ───────────────


class TestRunForReviewTransition:
    def test_returns_disabled_when_auto_loop_off(
        self, config_loop_disabled: Config, coord_db
    ) -> None:
        from coord.state import save_board

        work = _work_assignment()
        review = _review_assignment()
        save_board(Board(completed=[work, review]))

        record = {"type": "review", "review_of_assignment_id": "work-abc"}
        entry = {"log_path": None}

        actions = run_for_review_transition(
            "review-xyz", record, entry, config_loop_disabled
        )
        assert actions[0].kind == "disabled"

    def test_returns_empty_for_non_review_type(self, config: Config, coord_db) -> None:
        record = {"type": "work"}
        entry: dict = {}
        actions = run_for_review_transition("some-id", record, entry, config)
        assert actions == []

    def test_returns_empty_when_no_board(self, config: Config) -> None:
        """If there is no saved board, run_for_review_transition returns []."""
        record = {"type": "review"}
        entry: dict = {}
        # coord_db fixture not used → no board exists; read_board() (#749)
        # falls back to an empty Board rather than None.
        with patch("coord.auto_loop.read_board", return_value=Board()):
            actions = run_for_review_transition("r-1", record, entry, config)
        assert actions == []

    def test_saves_board_when_fix_dispatched(
        self, config: Config, tmp_path, coord_db
    ) -> None:
        from coord.state import load_board, save_board

        review_log = tmp_path / "review.log"
        review_log.write_text(
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nFix it.\nEND_REVIEW\n"
        )
        work = _work_assignment()
        review = _review_assignment()
        board = Board(completed=[work, review])
        save_board(board)

        record = {"type": "review", "review_of_assignment_id": "work-abc"}
        entry = {"log_path": str(review_log)}

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-new"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"), \
             patch("coord.auto_loop.httpx", mock_http):
            actions = run_for_review_transition(
                "review-xyz", record, entry, config
            )

        assert any(a.kind == "fix_dispatched" for a in actions)
        # Board was saved: newly dispatched fix should appear in loaded board
        loaded = load_board()
        assert loaded is not None
        # The fix was added to board.active before save
        assert any(a.assignment_id == "fix-new" for a in loaded.active)

    def test_advisory_advance_persists_to_db(
        self, config: Config, tmp_path, coord_db
    ) -> None:
        """#476 follow-up: a request-changes review with no blocking findings
        advances the pipeline (approved_with_nits) — and that advance MUST be
        persisted (review_state="done" + review_verdict="approve") so the merge
        gate unblocks.  Regression guard for the save-condition gap that left
        an advisory-advanced PR silently un-mergeable."""
        from coord.state import load_board, save_board

        review_log = tmp_path / "review.log"
        # Body has an EXPLICITLY EMPTY blocking section plus non-blocking nits
        # — the only shape that may downgrade a verdict since #1456 (a missing
        # blocking section is "unknown", and fails closed).
        review_log.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "None.\n"
            "## Minor observations (not blocking)\n"
            "- nit one\n- nit two\n"
            "END_REVIEW\n"
        )
        work = _work_assignment()
        review = _review_assignment()
        board = Board(completed=[work, review])
        save_board(board)

        record = {"type": "review", "review_of_assignment_id": "work-abc"}
        entry = {"log_path": str(review_log)}

        with patch("coord.auto_loop._post_advisory_nits_notice"):
            actions = run_for_review_transition("review-xyz", record, entry, config)

        assert any(a.kind == "approved_with_nits" for a in actions)
        # The advance must have been SAVED — reload from DB and check.
        loaded = load_board()
        assert loaded is not None
        work_loaded = loaded.find_by_id("work-abc")
        assert work_loaded is not None
        assert work_loaded.review_state == "done", (
            "advisory-advance must persist review_state=done so the merge gate unblocks"
        )
        review_loaded = loaded.find_by_id("review-xyz")
        assert review_loaded is not None
        assert review_loaded.review_verdict == "approve"
        # #1456: the reviewer's own verdict must survive the override, and it
        # must survive the round-trip through the DB — otherwise the override
        # is unauditable exactly as it was on #1445.
        assert review_loaded.review_verdict_original == "request-changes"
        assert "blocking=0" in (review_loaded.review_verdict_override_reason or "")
        # #1456: the third leg of the audit trail — a durable business-tier
        # event, so "which merges rode an overridden verdict?" is answerable
        # after the issue is closed and the board row has aged out of view.
        from coord.audit import query_audit_log

        entries = query_audit_log(event_type="review_verdict_overridden")["entries"]
        assert len(entries) == 1, entries
        assert entries[0]["details"]["original_verdict"] == "request-changes"
        assert entries[0]["details"]["effective_verdict"] == "approve"
        assert entries[0]["details"]["blocking"] == 0

    def test_superseded_by_approval_persists_the_verdict_to_db(
        self, config: Config, tmp_path, coord_db
    ) -> None:
        """#4002 review follow-up: `superseded_by_approval` mutates
        `review.review_verdict` in place but was missing from
        `PERSIST_ACTION_KINDS` — so `run_for_review_transition` never wrote
        it back, the DB row stayed `review_verdict IS NULL`, and every
        later `coord notify` pass re-detected this exact row as the #1582
        "review done, no verdict ever captured" stall shape, which can
        escalate to deleting and re-dispatching the review (which the
        #4002 per-item gate then refuses, wedging the item for good).

        Regression guard: the request-changes verdict must round-trip
        through the DB as `request-changes` — recorded, not lost — and the
        work row must be untouched (not reopened).
        """
        from coord.state import load_board, save_board

        review_log = tmp_path / "review.log"
        review_log.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "- Looks like a real problem from this reviewer's own vantage.\n"
            "END_REVIEW\n"
        )
        work = _work_assignment()
        prior_approval = _review_assignment(
            assignment_id="review-approved-1", review_of="work-abc",
        )
        prior_approval.review_verdict = "approve"
        prior_approval.review_head_sha = "deadbeef1234"
        review = _review_assignment(assignment_id="review-xyz", review_of="work-abc")
        review.review_head_sha = "deadbeef1234"
        board = Board(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            active=[],
            completed=[work, prior_approval, review],
        )
        save_board(board)

        record = {"type": "review", "review_of_assignment_id": "work-abc"}
        entry = {"log_path": str(review_log)}

        with patch("coord.auto_loop._post_superseded_by_approval_notice"):
            actions = run_for_review_transition(
                "review-xyz", record, entry, config,
            )

        assert actions and actions[0].kind == "superseded_by_approval"
        loaded = load_board()
        assert loaded is not None
        review_loaded = loaded.find_by_id("review-xyz")
        assert review_loaded is not None
        assert review_loaded.review_verdict == "request-changes", (
            "the verdict must be durably recorded, not dropped — a #1582 "
            "stall-sweep re-run must see it and never re-process this row "
            "as 'no verdict ever captured'"
        )
        work_loaded = loaded.find_by_id("work-abc")
        assert work_loaded is not None
        assert work_loaded.review_state == "dispatched", (
            "the work row is left untouched — superseded is not a reopen"
        )

    def test_review_not_on_board_returns_empty(
        self, config: Config, tmp_path, coord_db
    ) -> None:
        from coord.state import save_board

        # Board has work but not the review
        work = _work_assignment()
        save_board(Board(completed=[work]))

        record = {"type": "review", "review_of_assignment_id": "work-abc"}
        entry = {"log_path": None}

        actions = run_for_review_transition(
            "review-xyz",  # not on board
            record, entry, config,
        )
        # Review not found on board → no actions (empty list or no_findings)
        # Should not raise; either returns [] or a no_findings/no_work_found action
        assert isinstance(actions, list)


# ── coord bounce CLI + HTTP fallback ────────────────────────────────────────


class TestProcessReviewCompletionAgentFallback:
    """When the local log isn't reachable, process_review_completion
    falls back to fetching the structured findings via the agent's
    `/logs/<id>` HTTP endpoint.  Closes the gap that left quadraui#166
    without an auto-fix dispatch."""

    def test_falls_back_to_agent_when_local_log_missing(
        self, config: Config, monkeypatch
    ) -> None:
        review = _review_assignment()
        work = _work_assignment()
        board = _board_with(work, review)

        # Local log doesn't exist; agent HTTP returns findings.
        from coord.review import ReviewFindings
        called = {}

        def fake_agent(host, aid, *args, **kwargs):
            called["host"] = host
            called["aid"] = aid
            return ReviewFindings(
                verdict="request-changes",
                body="Issue in src/main.py — handle None case.",
            )

        monkeypatch.setattr(
            "coord.auto_loop.parse_review_from_agent", fake_agent,
        )

        def fake_dispatch(*args, **kwargs):
            # Stub the dispatch so the test doesn't need an agent server.
            from coord.models import Assignment as A
            return A(
                machine_name="laptop", repo_name="api",
                issue_number=42, issue_title="t", briefing="",
                assignment_id="fix-1", status="running",
                type="work", review_iteration=1,
                review_of_assignment_id=work.assignment_id,
            )

        monkeypatch.setattr("coord.auto_loop._dispatch_fix", fake_dispatch)

        actions = process_review_completion(
            review,
            board,
            config,
            log_path=None,  # no local log
            machine_host="elitebook.tailnet",
        )

        assert called.get("host") == "elitebook.tailnet"
        assert called.get("aid") == review.assignment_id
        # Should have dispatched a fix worker via the HTTP-fetched findings.
        assert any(a.kind == "fix_dispatched" for a in actions), actions

    def test_no_fallback_when_no_host_supplied(
        self, config: Config, monkeypatch
    ) -> None:
        """Without a machine_host the function can't fall back — must
        still degrade to no_findings rather than crash."""
        review = _review_assignment()
        work = _work_assignment()
        board = _board_with(work, review)

        # The agent fallback must NOT be invoked when host is None.
        def boom(*args, **kwargs):
            raise AssertionError("parse_review_from_agent should not be called")

        monkeypatch.setattr("coord.auto_loop.parse_review_from_agent", boom)

        actions = process_review_completion(
            review, board, config, log_path=None, machine_host=None,
        )
        assert actions[0].kind == "no_findings"


class TestCoordBounceCommand:
    """The `coord bounce <review-id>` CLI command — manual trigger
    for the auto-loop's fix-dispatch path, used by the TUI's F key /
    'Address review findings' action."""

    def test_bounce_dispatches_when_verdict_is_request_changes(
        self, config_path, monkeypatch
    ) -> None:
        """Happy path: review with request-changes → fix worker
        dispatched, exit 0, board saved."""
        from click.testing import CliRunner
        from coord.cli import main as cli_main
        from coord.models import Assignment, Board
        from coord.state import save_board

        # Seed the board with paired work + review (request-changes).
        work = Assignment(
            machine_name="laptop", repo_name="api",
            issue_number=42, issue_title="t", briefing="b",
            assignment_id="work-1", status="done",
            type="work", branch="issue-42-t",
        )
        review = Assignment(
            machine_name="laptop", repo_name="api",
            issue_number=42, issue_title="t", briefing="",
            assignment_id="review-1", status="done",
            type="review", review_of_assignment_id="work-1",
            review_verdict="request-changes",
        )
        save_board(Board(completed=[work, review]))

        # Stub the dispatch so the test doesn't need a live agent.
        def fake_dispatch(*args, **kwargs):
            return Assignment(
                machine_name="laptop", repo_name="api",
                issue_number=42, issue_title="t", briefing="",
                assignment_id="fix-1", status="running",
                type="work", review_iteration=1,
                review_of_assignment_id="work-1",
            )

        monkeypatch.setattr("coord.auto_loop._dispatch_fix", fake_dispatch)

        # Stub findings — bypass the log/HTTP path entirely.
        from coord.review import ReviewFindings
        monkeypatch.setattr(
            "coord.auto_loop.parse_review_from_agent",
            lambda *a, **kw: ReviewFindings(verdict="request-changes", body="fix x"),
        )

        result = CliRunner().invoke(cli_main, [
            "bounce", "review-1", "--config", str(config_path),
        ])
        assert result.exit_code == 0, result.output
        assert "fix_dispatched" in result.output

    def test_bounce_refuses_when_verdict_is_approve(
        self, config_path
    ) -> None:
        from click.testing import CliRunner
        from coord.cli import main as cli_main
        from coord.models import Assignment, Board
        from coord.state import save_board

        review = Assignment(
            machine_name="laptop", repo_name="api",
            issue_number=42, issue_title="t", briefing="",
            assignment_id="review-2", status="done",
            type="review", review_of_assignment_id="work-1",
            review_verdict="approve",
        )
        save_board(Board(completed=[review]))

        result = CliRunner().invoke(cli_main, [
            "bounce", "review-2", "--config", str(config_path),
        ])
        # Refuses with a clear message; doesn't dispatch anything.
        assert result.exit_code != 0
        assert "request-changes" in result.output

    def test_bounce_refuses_when_assignment_not_review(
        self, config_path
    ) -> None:
        from click.testing import CliRunner
        from coord.cli import main as cli_main
        from coord.models import Assignment, Board
        from coord.state import save_board

        work = Assignment(
            machine_name="laptop", repo_name="api",
            issue_number=42, issue_title="t", briefing="b",
            assignment_id="work-3", status="done", type="work",
        )
        save_board(Board(completed=[work]))

        result = CliRunner().invoke(cli_main, [
            "bounce", "work-3", "--config", str(config_path),
        ])
        assert result.exit_code != 0
        assert "not 'review'" in result.output or "work" in result.output.lower()

    def test_bounce_unknown_assignment_id(self, config_path) -> None:
        from click.testing import CliRunner
        from coord.cli import main as cli_main
        from coord.models import Board
        from coord.state import save_board

        save_board(Board())

        result = CliRunner().invoke(cli_main, [
            "bounce", "nope", "--config", str(config_path),
        ])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_bounce_exits_cleanly_for_terminal_work(
        self, config_path, monkeypatch
    ) -> None:
        """#522: `coord bounce` on a request-changes review whose work is
        already merged/closed must skip the fix, exit **0** (not 1), and
        persist review_state="done". Regression for the gap the adversarial
        review of PR #523 caught."""
        from click.testing import CliRunner
        from coord.cli import main as cli_main
        from coord.models import Assignment, Board
        from coord.review import ReviewFindings
        from coord.state import load_board, save_board

        work = Assignment(
            machine_name="laptop", repo_name="api",
            issue_number=42, issue_title="t", briefing="b",
            assignment_id="work-term", status="done",
            type="work", branch="issue-42-t",
        )
        review = Assignment(
            machine_name="laptop", repo_name="api",
            issue_number=42, issue_title="t", briefing="",
            assignment_id="review-term", status="done",
            type="review", review_of_assignment_id="work-term",
            review_verdict="request-changes",
        )
        save_board(Board(completed=[work, review]))

        # Findings say request-changes, but the work is already terminal.
        monkeypatch.setattr(
            "coord.auto_loop.parse_review_from_agent",
            lambda *a, **kw: ReviewFindings(verdict="request-changes", body="x"),
        )
        monkeypatch.setattr("coord.github_ops.work_is_terminal", lambda *a, **k: True)
        # A fix must NOT be dispatched for terminal work.
        def _no_fix(*a, **k):
            raise AssertionError("must not dispatch a fix for terminal work")
        monkeypatch.setattr("coord.auto_loop._dispatch_fix", _no_fix)

        result = CliRunner().invoke(cli_main, [
            "bounce", "review-term", "--config", str(config_path),
        ])
        assert result.exit_code == 0, result.output
        assert "terminal_skip" in result.output
        reloaded = load_board().find_by_id("work-term")
        assert reloaded is not None and reloaded.review_state == "done"


class TestReviewFindingsDbCache:
    """The DB cache layer for review findings.  notify populates it on
    first parse; coord bounce reads it back near-instantly so we don't
    have to refetch the multi-MB worker log over Tailscale every time."""

    def test_save_and_load_roundtrip(self, coord_db) -> None:
        from coord.state import (
            update_assignment_review_findings,
            load_assignment_review_findings,
        )
        from coord.models import Assignment, Board
        from coord.state import save_board

        review = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title="t", briefing="",
            assignment_id="r1", status="done", type="review",
        )
        save_board(Board(completed=[review]))

        update_assignment_review_findings(
            "r1", verdict="request-changes",
            body="### Required changes\n- Handle None case",
        )
        result = load_assignment_review_findings("r1")
        assert result is not None
        verdict, body = result
        assert verdict == "request-changes"
        assert "Handle None case" in body

    def test_load_returns_none_when_unset(self, coord_db) -> None:
        from coord.state import (
            save_board, load_assignment_review_findings,
        )
        from coord.models import Assignment, Board

        review = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title="t", briefing="",
            assignment_id="r2", status="done", type="review",
        )
        save_board(Board(completed=[review]))
        # Never wrote findings — should be None.
        assert load_assignment_review_findings("r2") is None

    def test_load_returns_none_for_unknown_id(self, coord_db) -> None:
        from coord.state import load_assignment_review_findings
        assert load_assignment_review_findings("ghost") is None

    def test_load_findings_via_cache_skips_log_and_http(
        self, config: Config, coord_db, monkeypatch
    ) -> None:
        """When DB has the cached findings, neither the local log nor
        the agent HTTP fallback are touched."""
        from coord.auto_loop import _load_review_findings
        from coord.state import (
            update_assignment_review_findings, save_board,
        )
        from coord.models import Assignment, Board

        review = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title="t", briefing="",
            assignment_id="r3", status="done", type="review",
        )
        save_board(Board(completed=[review]))
        update_assignment_review_findings(
            "r3", verdict="approve", body="Looks good."
        )

        # If the function reached the HTTP fallback it would call this:
        def boom_http(*args, **kwargs):
            raise AssertionError(
                "DB cache should have served the request — HTTP fetch must not run"
            )

        def boom_log(*args, **kwargs):
            raise AssertionError(
                "DB cache should have served the request — log parse must not run"
            )

        monkeypatch.setattr("coord.auto_loop.parse_review_from_agent", boom_http)
        monkeypatch.setattr("coord.auto_loop.parse_review_from_log", boom_log)

        findings = _load_review_findings(review, log_path="/no/such", machine_host="x")
        assert findings is not None
        assert findings.verdict == "approve"
        assert findings.body == "Looks good."

    def test_falls_back_to_http_when_cache_empty(
        self, config: Config, coord_db, monkeypatch
    ) -> None:
        """When the DB row exists but review_findings is NULL (e.g. a
        review that completed before this cache landed), the loader
        falls back to local log → HTTP as before."""
        from coord.auto_loop import _load_review_findings
        from coord.state import save_board
        from coord.models import Assignment, Board
        from coord.review import ReviewFindings

        review = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title="t", briefing="",
            assignment_id="r4", status="done", type="review",
        )
        save_board(Board(completed=[review]))
        # No update_assignment_review_findings call — cache stays NULL.

        monkeypatch.setattr(
            "coord.auto_loop.parse_review_from_agent",
            lambda h, aid, *a, **kw: ReviewFindings(
                verdict="request-changes", body="from http"
            ),
        )
        findings = _load_review_findings(
            review, log_path=None, machine_host="elitebook.tail"
        )
        assert findings is not None
        assert findings.body == "from http"


# ── Unit tests: run_for_fix_transition ──────────────────────────────────────


def _fix_assignment(
    assignment_id: str = "fix-1",
    review_iteration: int = 1,
    review_of: str = "work-abc",
    test_state: str | None = "passed",
) -> Assignment:
    """Build a bounce-fix work assignment (the type dispatched by process_review_completion).

    ``test_state`` defaults to ``"passed"`` so callers that aren't exercising
    the #1612 test gate get the pre-#1612 dispatch-proceeds behaviour without
    having to think about it; tests targeting the gate itself pass an
    explicit ``test_state`` (``None``/``"running"``/``"failed"``).

    ``review_state`` is reset to ``None`` here (overriding
    ``_work_assignment``'s ``"dispatched"`` default, which models the
    *original* work row after its first review went out -- not a freshly
    completed fix worker, which carries ``review_state=None`` until
    ``run_for_fix_transition``/``dispatch_pending_reviews`` first touches
    it). This matters for #1612: the DB's whole-board upsert has a CAS
    guard (state.py's ``_UPSERT_SQL``, #1565) that refuses to revert an
    already-non-pending, non-NULL ``review_state`` back to ``"pending"`` --
    exactly what the #1612 gate-hold path writes. Seeding the fixture with
    the unrealistic ``"dispatched"`` default would trip that guard and mask
    a real write with a silently-discarded one.
    """
    a = _work_assignment(assignment_id=assignment_id, review_iteration=review_iteration)
    a.review_of_assignment_id = review_of
    a.issue_title = f"[fix-{review_iteration}] Fix the thing"
    a.test_state = test_state
    a.review_state = None
    return a


def _stub_review_assignment(assignment_id: str = "re-review-1") -> Assignment:
    """Build a minimal review assignment to stand in for dispatch_review's return value."""
    return Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1,
        issue_title="[review] Fix the thing",
        assignment_id=assignment_id,
        status="running",
        type="review",
        review_of_assignment_id="fix-1",
    )


class TestMultiReviewFixBriefing:
    """#3113: two reviews can complete for the same work assignment — a
    dispatch race (the vimcode#804 incident: two reviews 3 seconds apart,
    both to the same machine, $4.41 combined) or a legacy duplicate. The fix
    briefing must contain BOTH reviews' blocking findings, not just whichever
    review's completion happened to trigger the fix dispatch."""

    def test_fix_briefing_contains_both_reviews_findings_untruncated(
        self, config: Config, tmp_path, coord_db,
    ) -> None:
        """Black-box: drive `process_review_completion` (the real entry
        point `coord.notify` calls) for ONE of two completed reviews on the
        same work row, and assert the fix worker's actual dispatched
        briefing carries both reviews' full, untruncated findings."""
        from coord.state import save_board, update_assignment_review_findings

        work = _work_assignment(assignment_id="work-abc", review_iteration=0)
        review1 = _review_assignment(assignment_id="review-1", review_of="work-abc")
        review2 = _review_assignment(assignment_id="review-2", review_of="work-abc")
        board = Board(
            repos=[Repo(name="api", github="acme/api")],
            machines=[], active=[], completed=[work, review1, review2],
        )
        save_board(board)

        # review1's findings arrive via a local log (the path that triggers
        # this call) — the real perf-bug shape from the incident, sized like
        # the real ~1.9KB blocking section so this also proves nothing
        # upstream (briefing assembly) truncates it.
        first_finding = (
            "## Blocking findings\n\n- missing RED statement in the "
            "acceptance test scaffold. " * 30
        ).rstrip()
        assert len(first_finding) > 900
        log_file = tmp_path / "review1.log"
        log_file.write_text(
            f"REVIEW_VERDICT: request-changes\nREVIEW_BODY:\n{first_finding}\nEND_REVIEW\n"
        )

        # review2's findings are already cached on its own row (as they
        # would be after notify parsed ITS completion) — the loser of the
        # race in the real incident, whose findings used to be silently
        # discarded.
        second_finding = (
            "## Blocking findings\n\n- split_insert_undo_group() on every "
            "insert-mode arrow key makes finish_undo_group do an O(buffer) "
            "full-text clone per keystroke. " * 30
        ).rstrip()
        assert len(second_finding) > 900
        assert len(first_finding) + len(second_finding) > 2500  # > ISSUE_CONTEXT_MAX_CHARS
        update_assignment_review_findings(
            "review-2", verdict="request-changes", body=second_finding,
        )

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-mrg-1"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review1, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert len(actions) == 1
        assert actions[0].kind == "fix_dispatched"

        sent_payload = mock_http.post.call_args.kwargs["json"]
        briefing = sent_payload["briefing"]
        assert first_finding in briefing, "review1's blocking finding is missing/truncated"
        assert second_finding in briefing, (
            "review2's blocking finding — the one #3113 fixes — is missing/truncated"
        )
        assert "## Reviewer findings to address" in briefing

    def test_single_review_briefing_is_byte_identical_to_before(
        self, config: Config, tmp_path, coord_db,
    ) -> None:
        """Regression guard: the overwhelmingly common single-review case
        must render exactly as it did before #3113 — no extra wrapper text
        around the one review's body."""
        from coord.state import save_board

        work = _work_assignment(assignment_id="work-solo", review_iteration=0)
        review = _review_assignment(assignment_id="review-solo", review_of="work-solo")
        board = _board_with(work, review)
        save_board(board)

        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "Missing tests for edge case X.\n"
            "END_REVIEW\n"
        )
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-solo-1"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"
        briefing = mock_http.post.call_args.kwargs["json"]["briefing"]
        assert "Missing tests for edge case X." in briefing
        assert "Additional blocking findings" not in briefing


class TestRunForFixTransition:
    """run_for_fix_transition: auto-dispatch a fresh review when a fix worker completes."""

    def test_run_for_fix_transition_dispatches_review(
        self, config: Config, coord_db
    ) -> None:
        """Happy path: fix worker completes → fresh review dispatched, board saved."""
        from coord.state import load_board, save_board

        fix = _fix_assignment()
        board = Board(completed=[fix])
        save_board(board)

        stub_review = _stub_review_assignment()

        with patch("coord.auto_loop.dispatch_review", return_value=stub_review):
            actions = run_for_fix_transition("fix-1", config)

        assert len(actions) == 1
        assert actions[0].kind == "review_dispatched"
        assert actions[0].assignment_id == "fix-1"

        # Board was saved with the fix's review_state updated.
        loaded = load_board()
        assert loaded is not None
        found = loaded.find_by_id("fix-1")
        assert found is not None
        assert found.review_state == "dispatched"

    def test_run_for_fix_transition_prefers_scoped_review(
        self, config: Config, coord_db
    ) -> None:
        """#3161: tries the SCOPED path first — when it succeeds, the
        unconditional full ``dispatch_review`` this call site used to always
        reach for must NOT run (the other of the two callers that used to
        win the race against `dispatch_scoped_reviews_for_queue`)."""
        from coord.state import load_board, save_board

        fix = _fix_assignment()
        board = Board(completed=[fix])
        save_board(board)

        scoped_review = _stub_review_assignment("scoped-rev-1")

        with (
            patch(
                "coord.auto_loop.maybe_scoped_review_for_completed_fix",
                return_value=scoped_review,
            ) as mock_scoped,
            patch("coord.auto_loop.dispatch_review") as mock_full,
        ):
            actions = run_for_fix_transition("fix-1", config)

        assert len(actions) == 1
        assert actions[0].kind == "review_dispatched"
        mock_scoped.assert_called_once()
        mock_full.assert_not_called()

        loaded = load_board()
        found = loaded.find_by_id("fix-1")
        assert found.review_state == "dispatched"

    def test_run_for_fix_transition_skips_when_review_already_dispatched(
        self, config: Config, coord_db
    ) -> None:
        """#3161 review follow-up: within one ``coord notify`` pass,
        ``_dispatch_board_pending_reviews()`` can dispatch (and persist
        ``review_state="dispatched"`` for) a review against this exact fix
        leg BEFORE the ``fix_completions`` loop reaches
        ``run_for_fix_transition`` for the same assignment. Neither
        ``maybe_scoped_review_for_completed_fix`` nor ``dispatch_review``
        must be tried again — the freshly-read ``fix.review_state`` alone is
        enough to tell this call there is nothing left to do.
        """
        from coord.state import load_board, save_board

        fix = _fix_assignment()
        fix.review_state = "dispatched"  # set by the earlier bulk-scan call
        board = Board(completed=[fix])
        save_board(board)

        with (
            patch("coord.auto_loop.maybe_scoped_review_for_completed_fix") as mock_scoped,
            patch("coord.auto_loop.dispatch_review") as mock_full,
        ):
            actions = run_for_fix_transition("fix-1", config)

        assert len(actions) == 1
        assert actions[0].kind == "already_dispatched"
        mock_scoped.assert_not_called()
        mock_full.assert_not_called()

        # review_state is left exactly as found — this call didn't touch it.
        loaded = load_board()
        found = loaded.find_by_id("fix-1")
        assert found.review_state == "dispatched"

    def test_run_for_fix_transition_falls_back_when_scoped_declines(
        self, config: Config, coord_db
    ) -> None:
        """The scoped attempt returning None falls back to the ordinary
        full review — pre-#3161 behaviour, unchanged."""
        from coord.state import load_board, save_board

        fix = _fix_assignment()
        board = Board(completed=[fix])
        save_board(board)

        stub_review = _stub_review_assignment()

        with (
            patch(
                "coord.auto_loop.maybe_scoped_review_for_completed_fix",
                return_value=None,
            ),
            patch("coord.auto_loop.dispatch_review", return_value=stub_review) as mock_full,
        ):
            actions = run_for_fix_transition("fix-1", config)

        assert len(actions) == 1
        assert actions[0].kind == "review_dispatched"
        mock_full.assert_called_once()

        loaded = load_board()
        found = loaded.find_by_id("fix-1")
        assert found.review_state == "dispatched"

    def test_run_for_fix_transition_iteration_cap_hit(
        self, config: Config, coord_db
    ) -> None:
        """fix.review_iteration == max_review_iterations → no review dispatched."""
        from coord.state import save_board

        # review_iteration == max_review_iterations (3) → cap hit.
        fix = _fix_assignment(assignment_id="fix-3", review_iteration=3)
        board = Board(completed=[fix])
        save_board(board)

        with (
            patch("coord.auto_loop.dispatch_review") as mock_dispatch,
            patch("coord.auto_loop._post_max_iterations_notice") as mock_notice,
        ):
            actions = run_for_fix_transition("fix-3", config)

        assert len(actions) == 1
        assert actions[0].kind == "iteration_cap_hit"
        # dispatch_review must NOT be called when the cap is hit.
        mock_dispatch.assert_not_called()
        # GitHub notice must be posted when the cap is hit.
        mock_notice.assert_called_once()

    def test_run_for_fix_transition_cap_hit_posts_comment_and_marks_board(
        self, config: Config, coord_db
    ) -> None:
        """Cap-hit path posts a GitHub comment and persists review_state='cap_hit'."""
        from coord.state import load_board, save_board

        fix = _fix_assignment(assignment_id="fix-cap", review_iteration=3)
        board = Board(completed=[fix])
        save_board(board)

        with (
            patch("coord.auto_loop.dispatch_review"),
            patch("coord.auto_loop._post_max_iterations_notice") as mock_notice,
        ):
            actions = run_for_fix_transition("fix-cap", config)

        # GitHub comment was posted exactly once, with the fix assignment and config.
        # We check individual args rather than the whole object because `fix` is
        # mutated in-place (review_state set to "cap_hit") after the mock call.
        mock_notice.assert_called_once()
        called_with_fix, called_with_config = mock_notice.call_args[0]
        assert called_with_fix.assignment_id == "fix-cap"
        assert called_with_config is config

        # Board was saved with the fix marked as cap_hit.
        loaded = load_board()
        assert loaded is not None
        entry = loaded.find_by_id("fix-cap")
        assert entry is not None
        assert entry.review_state == "cap_hit"

        # Action kind confirms cap was hit.
        assert len(actions) == 1
        assert actions[0].kind == "iteration_cap_hit"

    def test_run_for_fix_transition_no_machine_available(
        self, config: Config, coord_db
    ) -> None:
        """dispatch_review returns None (no capable machine) → graceful no-op."""
        from coord.state import save_board

        fix = _fix_assignment()
        board = Board(completed=[fix])
        save_board(board)

        with patch("coord.auto_loop.dispatch_review", return_value=None):
            actions = run_for_fix_transition("fix-1", config)

        # No dispatch possible → empty list (caller can retry later).
        assert actions == []

    def test_run_for_fix_transition_disabled(
        self, config_loop_disabled: Config, coord_db
    ) -> None:
        """auto_loop=false → disabled action, no dispatch attempt."""
        from coord.state import save_board

        fix = _fix_assignment()
        board = Board(completed=[fix])
        save_board(board)

        with patch("coord.auto_loop.dispatch_review") as mock_dispatch:
            actions = run_for_fix_transition("fix-1", config_loop_disabled)

        assert len(actions) == 1
        assert actions[0].kind == "disabled"
        mock_dispatch.assert_not_called()

    def test_run_for_fix_transition_no_board(self, config: Config) -> None:
        """No saved board → returns empty list without raising."""
        # read_board() (#749) falls back to an empty Board rather than None.
        with patch("coord.auto_loop.read_board", return_value=Board()):
            actions = run_for_fix_transition("fix-1", config)
        assert actions == []

    def test_run_for_fix_transition_assignment_not_on_board(
        self, config: Config, coord_db
    ) -> None:
        """Fix assignment not found on board → returns empty list without raising."""
        from coord.state import save_board

        save_board(Board())  # empty board

        actions = run_for_fix_transition("nonexistent-id", config)
        assert actions == []

    def test_run_for_fix_transition_below_cap_dispatches(
        self, config: Config, coord_db
    ) -> None:
        """review_iteration < max_review_iterations → dispatch proceeds."""
        from coord.state import save_board

        # iteration=2, max=3 → still allowed.
        fix = _fix_assignment(assignment_id="fix-2", review_iteration=2)
        board = Board(completed=[fix])
        save_board(board)

        stub_review = _stub_review_assignment(assignment_id="re-review-2")

        with patch("coord.auto_loop.dispatch_review", return_value=stub_review):
            actions = run_for_fix_transition("fix-2", config)

        assert len(actions) == 1
        assert actions[0].kind == "review_dispatched"

    # ── #1612: fix-round reviews must not bypass the Test gate ─────────────

    @pytest.mark.parametrize("test_state", [None, "running", "failed"])
    def test_run_for_fix_transition_holds_for_untested_fix(
        self, config: Config, coord_db, test_state: str | None
    ) -> None:
        """#1612: default_gates=[test, review, merge] (test precedes review) and
        the fix carries no passed/skipped verdict → no review dispatched, and
        the row is handed to the ``dispatch_pending_reviews`` gated path
        instead of stranded (review_state set back to "pending"), not
        dispatched directly via the ungated path this function used to take.
        """
        from coord.state import load_board, save_board

        assert config.pipeline.test_precedes_review()  # sanity: default_gates order

        fix = _fix_assignment(assignment_id="fix-untested", test_state=test_state)
        board = Board(completed=[fix])
        save_board(board)

        with patch("coord.auto_loop.dispatch_review") as mock_dispatch:
            actions = run_for_fix_transition("fix-untested", config)

        mock_dispatch.assert_not_called()
        assert len(actions) == 1
        assert actions[0].kind == "test_gate_held"
        assert actions[0].assignment_id == "fix-untested"

        loaded = load_board()
        assert loaded is not None
        entry = loaded.find_by_id("fix-untested")
        assert entry is not None
        assert entry.review_state == "pending"

    def test_run_for_fix_transition_holds_for_baseline_red_fix(
        self, config: Config, coord_db
    ) -> None:
        """#4532: a baseline-red (#2170) classification is a statement
        about the Test machine's own merge-base, not the fix round — this
        call site is the OTHER auto-dispatch path
        `coord.review.bulk_review_eligibility_blockers` names in its own
        #4532 comment, and before this fix it alone could bypass that gate:
        `fix.test_state == "skipped"` satisfied the raw tuple check here
        and reached `dispatch_review` directly, without ever consulting
        `fix.test_confirmation`.
        """
        from coord.state import load_board, record_test_verdict, save_board

        assert config.pipeline.test_precedes_review()  # sanity: default_gates order

        fix = _fix_assignment(assignment_id="fix-baseline-red", test_state="skipped")
        board = Board(completed=[fix])
        save_board(board)
        # `save_board`'s whole-board upsert (#1337) excludes `test_confirmation`
        # the same way it excludes `test_reason` — stamp it via the real
        # single-row writer, mirroring every other test in this module that
        # needs a field outside the bulk upsert's column set.
        record_test_verdict(
            assignment_id="fix-baseline-red",
            test_state="skipped",
            test_confirmation="baseline_red",
        )

        with patch("coord.auto_loop.dispatch_review") as mock_dispatch:
            actions = run_for_fix_transition("fix-baseline-red", config)

        mock_dispatch.assert_not_called()
        assert len(actions) == 1
        assert actions[0].kind == "test_gate_held"
        assert actions[0].assignment_id == "fix-baseline-red"

        loaded = load_board()
        assert loaded is not None
        entry = loaded.find_by_id("fix-baseline-red")
        assert entry is not None
        assert entry.review_state == "pending"

    def test_run_for_fix_transition_held_fix_then_picked_up_by_dispatch_pending_reviews(
        self, config: Config, coord_db
    ) -> None:
        """#1612 regression: the hold is a deferral, not a drop. Once the
        held row's test verdict lands (passed), ``dispatch_pending_reviews``
        — the always-gated bulk path — must dispatch the review it deferred.

        ``run_for_fix_transition`` reads/writes the board through its own
        ``read_board()``/``write_board()`` calls (#749 routing), which is a
        distinct ``Board``/``Assignment`` object graph from whatever the test
        constructed locally — so the persisted state has to be re-fetched via
        ``load_board()`` afterward rather than asserted on the original local
        ``fix`` object, which ``run_for_fix_transition`` never touches.
        """
        from coord.review import dispatch_pending_reviews
        from coord.state import load_board, save_board

        fix = _fix_assignment(assignment_id="fix-deferred", test_state="running")
        board = Board(completed=[fix])
        save_board(board)

        with patch("coord.auto_loop.dispatch_review") as mock_dispatch:
            actions = run_for_fix_transition("fix-deferred", config)
        assert actions[0].kind == "test_gate_held"
        mock_dispatch.assert_not_called()

        board = load_board()
        assert board is not None
        held = board.find_by_id("fix-deferred")
        assert held is not None
        assert held.review_state == "pending"

        # Test verdict lands.
        held.test_state = "passed"

        stub_review = _stub_review_assignment(assignment_id="re-review-deferred")
        with patch("coord.review.dispatch_review", return_value=stub_review):
            dispatched = dispatch_pending_reviews(board, config)

        assert len(dispatched) == 1
        assert dispatched[0].assignment_id == "re-review-deferred"
        assert held.review_state == "dispatched"

    def test_run_for_fix_transition_held_fix_stays_held_when_test_fails(
        self, config: Config, coord_db
    ) -> None:
        """#1612: a "failed" verdict is still not a passed/skipped verdict —
        no review dispatched by either the fix-transition path or the bulk
        ``dispatch_pending_reviews`` path once the failure lands.

        See the previous test's docstring for why the board is re-fetched
        via ``load_board()`` rather than asserted on the local ``fix``.
        """
        from coord.review import dispatch_pending_reviews
        from coord.state import load_board, save_board

        fix = _fix_assignment(assignment_id="fix-failed", test_state="running")
        board = Board(completed=[fix])
        save_board(board)

        with patch("coord.auto_loop.dispatch_review") as mock_dispatch:
            actions = run_for_fix_transition("fix-failed", config)
        assert actions[0].kind == "test_gate_held"
        mock_dispatch.assert_not_called()

        board = load_board()
        assert board is not None
        held = board.find_by_id("fix-failed")
        assert held is not None
        held.test_state = "failed"

        with patch("coord.review.dispatch_review") as mock_bulk_dispatch:
            dispatched = dispatch_pending_reviews(board, config)

        assert dispatched == []
        mock_bulk_dispatch.assert_not_called()
        assert held.review_state == "pending"

    def test_run_for_fix_transition_test_after_review_gate_dispatches_immediately(
        self, repo: Repo, machine: Machine, coord_db
    ) -> None:
        """#1612: when default_gates orders review before test, the fix
        round must dispatch immediately — the configurable ordering itself
        must not regress."""
        from coord.state import save_board

        config = Config(
            repos=[repo],
            machines=[machine],
            reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
            pipeline=PipelineConfig(
                auto_loop=True,
                max_review_iterations=3,
                default_gates=["review", "test", "merge"],
            ),
        )
        assert not config.pipeline.test_precedes_review()

        fix = _fix_assignment(assignment_id="fix-untested-2", test_state=None)
        board = Board(completed=[fix])
        save_board(board)

        stub_review = _stub_review_assignment(assignment_id="re-review-3")
        with patch("coord.auto_loop.dispatch_review", return_value=stub_review):
            actions = run_for_fix_transition("fix-untested-2", config)

        assert len(actions) == 1
        assert actions[0].kind == "review_dispatched"

    # ── a fix leg superseded by a later leg must not be reviewed ───────────

    def test_run_for_fix_transition_defers_when_superseded_by_a_newer_leg(
        self, config: Config, coord_db,
    ) -> None:
        """Between `fix` finishing and this transition firing, a LATER leg
        on the same issue may already have completed and superseded it.
        Dispatching a review for `fix` here would anchor
        `review_of_assignment_id` to the WRONG (superseded) leg — defer to
        `dispatch_pending_reviews`, whose own eligibility filter already
        answers the identical "is this the newest leg" question
        (`coord.review.bulk_review_eligibility_blockers`), instead of
        dispatching unconditionally for `fix`.
        """
        from coord.state import load_board, save_board

        fix = _fix_assignment(assignment_id="fix-superseded")
        newer_leg = _work_assignment(assignment_id="newer-leg")
        newer_leg.dispatched_at = 5.0
        newer_leg.finished_at = 6.0
        board = Board(completed=[fix, newer_leg])
        save_board(board)

        with patch("coord.auto_loop.dispatch_review") as mock_dispatch:
            actions = run_for_fix_transition("fix-superseded", config)

        mock_dispatch.assert_not_called()
        assert len(actions) == 1
        assert actions[0].kind == "superseded_skip"
        assert "newer-leg" in actions[0].detail

        loaded = load_board()
        assert loaded is not None
        entry = loaded.find_by_id("fix-superseded")
        assert entry is not None
        assert entry.review_state == "pending"


# ── #4190: bounded model decision at the max_review_iterations ceiling ─────


def _ceiling_decision(
    *, action: str = "escalate", confidence: float = 0.9,
    reasoning: str = "stub reasoning", remainder: str = "", fell_back: bool = False,
    repo_name: str = "api", issue_number: int = 1, assignment_id: str = "work-abc",
) -> CeilingModelDecision:
    return CeilingModelDecision(
        repo_name=repo_name, issue_number=issue_number, assignment_id=assignment_id,
        action=action, confidence=confidence, reasoning=reasoning,
        remainder=remainder, model_used="sonnet-stub", fell_back=fell_back,
    )


class TestDecideCeilingAction:
    """Pure-logic tests for `coord.review.decide_ceiling_action` (#4190) —
    the bounded sonnet call every auto-loop ceiling-hit site now consults
    once `coord.review.ceiling_model_decision_enabled()` is armed."""

    def _config(self, repo: Repo, machine: Machine) -> Config:
        return Config(
            repos=[repo], machines=[machine],
            pipeline=PipelineConfig(auto_loop=True, max_review_iterations=3),
        )

    def test_escalates_on_unparseable_model_response(
        self, repo: Repo, machine: Machine,
    ) -> None:
        config = self._config(repo, machine)
        decision = decide_ceiling_action(
            repo_name="api", issue_number=1, assignment_id="work-abc",
            branch="issue-1-fix", completed_rounds=3, max_iter=3,
            findings_body="still broken", config=config,
            invoke_model=lambda *a, **k: "not json at all",
        )
        assert decision.action == "escalate"
        assert decision.fell_back is True

    def test_escalates_when_model_call_raises(
        self, repo: Repo, machine: Machine,
    ) -> None:
        config = self._config(repo, machine)

        def _boom(*a, **k):
            raise RuntimeError("subprocess timed out")

        decision = decide_ceiling_action(
            repo_name="api", issue_number=1, assignment_id="work-abc",
            branch="issue-1-fix", completed_rounds=3, max_iter=3,
            findings_body="still broken", config=config, invoke_model=_boom,
        )
        assert decision.action == "escalate"
        assert decision.fell_back is True
        assert "subprocess timed out" in decision.reasoning

    def test_continue_granted_when_under_cap(
        self, repo: Repo, machine: Machine,
    ) -> None:
        config = self._config(repo, machine)
        raw = (
            '{"action": "continue", "confidence": 0.7, '
            '"reasoning": "one more round should close it", "remainder": ""}'
        )
        with patch(
            "coord.review._ceiling_continue_override_count", return_value=0,
        ), patch("coord.audit.record_audit"):
            decision = decide_ceiling_action(
                repo_name="api", issue_number=1, assignment_id="work-abc",
                branch="issue-1-fix", completed_rounds=3, max_iter=3,
                findings_body="narrow nit", config=config,
                invoke_model=lambda *a, **k: raw,
            )
        assert decision.action == "continue"
        assert decision.fell_back is False

    def test_continue_denied_once_override_cap_already_spent(
        self, repo: Repo, machine: Machine,
    ) -> None:
        """A second 'continue' for the same issue must fall back to
        escalate — `CEILING_MODEL_MAX_CONTINUE_OVERRIDES` is 1."""
        config = self._config(repo, machine)
        raw = (
            '{"action": "continue", "confidence": 0.7, '
            '"reasoning": "just one more", "remainder": ""}'
        )
        with patch(
            "coord.review._ceiling_continue_override_count", return_value=1,
        ), patch("coord.audit.record_audit"):
            decision = decide_ceiling_action(
                repo_name="api", issue_number=1, assignment_id="work-abc",
                branch="issue-1-fix", completed_rounds=5, max_iter=3,
                findings_body="still not fixed", config=config,
                invoke_model=lambda *a, **k: raw,
            )
        assert decision.action == "escalate"
        assert decision.fell_back is True
        assert "continue" in decision.reasoning

    def test_rescope_without_remainder_falls_back_to_escalate(
        self, repo: Repo, machine: Machine,
    ) -> None:
        config = self._config(repo, machine)
        raw = (
            '{"action": "rescope", "confidence": 0.8, '
            '"reasoning": "scope creep", "remainder": ""}'
        )
        with patch("coord.audit.record_audit"):
            decision = decide_ceiling_action(
                repo_name="api", issue_number=1, assignment_id="work-abc",
                branch="issue-1-fix", completed_rounds=3, max_iter=3,
                findings_body="out-of-scope ask", config=config,
                invoke_model=lambda *a, **k: raw,
            )
        assert decision.action == "escalate"
        assert decision.fell_back is True

    def test_rescope_with_remainder_is_honored(
        self, repo: Repo, machine: Machine,
    ) -> None:
        config = self._config(repo, machine)
        raw = (
            '{"action": "rescope", "confidence": 0.85, '
            '"reasoning": "delivered part is solid", '
            '"remainder": "add the admin-only variant"}'
        )
        with patch("coord.audit.record_audit"):
            decision = decide_ceiling_action(
                repo_name="api", issue_number=1, assignment_id="work-abc",
                branch="issue-1-fix", completed_rounds=3, max_iter=3,
                findings_body="admin variant missing", config=config,
                invoke_model=lambda *a, **k: raw,
            )
        assert decision.action == "rescope"
        assert decision.fell_back is False
        assert decision.remainder == "add the admin-only variant"

    def test_every_consulted_decision_is_audited(
        self, repo: Repo, machine: Machine,
    ) -> None:
        config = self._config(repo, machine)
        raw = (
            '{"action": "escalate", "confidence": 0.9, '
            '"reasoning": "unclear", "remainder": ""}'
        )
        with patch("coord.audit.record_audit") as mock_audit:
            decide_ceiling_action(
                repo_name="api", issue_number=1, assignment_id="work-abc",
                branch="issue-1-fix", completed_rounds=3, max_iter=3,
                findings_body="confusing findings", config=config,
                invoke_model=lambda *a, **k: raw,
            )
        mock_audit.assert_called_once()
        assert mock_audit.call_args.kwargs["event_type"] == "ceiling_model_decision"


class TestCeilingModelDecisionWiring:
    """`coord.review.ceiling_model_decision_enabled()` gates the #4190
    bounded-model path at all three ceiling-hit call sites — unset (the
    default), every site must keep the ORIGINAL blind-stop behavior
    byte-for-byte; set, each site must act on whatever
    `decide_ceiling_action` returns."""

    def test_default_off_never_consults_the_model(
        self, config: Config, tmp_path, monkeypatch,
    ) -> None:
        monkeypatch.delenv(CEILING_MODEL_ENV_VAR, raising=False)
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nStill broken.\nEND_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=3)  # already at max
        board = _board_with(work, review)

        with (
            patch("coord.auto_loop._post_max_iterations_notice") as mock_notice,
            patch("coord.auto_loop.decide_ceiling_action") as mock_decide,
        ):
            actions = process_review_completion(
                review, board, config, log_path=str(log_file)
            )

        assert actions[0].kind == "max_iterations"
        mock_notice.assert_called_once()
        mock_decide.assert_not_called()

    def test_continue_action_lets_dispatch_fix_for_review_proceed(
        self, config: Config, tmp_path, monkeypatch,
    ) -> None:
        monkeypatch.setenv(CEILING_MODEL_ENV_VAR, "1")
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nAlmost there.\nEND_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=3)  # already at max
        board = _board_with(work, review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-override"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with (
            patch(
                "coord.auto_loop.decide_ceiling_action",
                return_value=_ceiling_decision(action="continue"),
            ) as mock_decide,
            patch("coord.auto_loop._post_ceiling_decision_notice") as mock_post,
            patch("coord.auto_loop.record_dispatched_assignment"),
        ):
            actions = process_review_completion(
                review, board, config, log_path=str(log_file),
                http_client=mock_http,
            )

        mock_decide.assert_called_once()
        mock_post.assert_not_called()
        assert actions[0].kind == "fix_dispatched"

    def test_rescope_action_posts_notice_instead_of_dispatching(
        self, config: Config, tmp_path, monkeypatch,
    ) -> None:
        monkeypatch.setenv(CEILING_MODEL_ENV_VAR, "1")
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nScope creep.\nEND_REVIEW\n"
        )
        review = _review_assignment()
        work = _work_assignment(review_iteration=3)  # already at max
        board = _board_with(work, review)

        with (
            patch(
                "coord.auto_loop.decide_ceiling_action",
                return_value=_ceiling_decision(
                    action="rescope", remainder="ship the admin variant separately",
                ),
            ),
            patch("coord.auto_loop._post_ceiling_decision_notice") as mock_post,
        ):
            actions = process_review_completion(
                review, board, config, log_path=str(log_file),
            )

        assert actions[0].kind == "max_iterations_rescope"
        mock_post.assert_called_once()
        assert len(board.active) == 0  # no fix dispatched

    def test_run_for_fix_transition_default_off_never_consults_the_model(
        self, config: Config, coord_db, monkeypatch,
    ) -> None:
        monkeypatch.delenv(CEILING_MODEL_ENV_VAR, raising=False)
        from coord.state import save_board

        fix = _fix_assignment(assignment_id="fix-3", review_iteration=3)
        board = Board(completed=[fix])
        save_board(board)

        with (
            patch("coord.auto_loop.dispatch_review") as mock_dispatch,
            patch("coord.auto_loop._post_max_iterations_notice") as mock_notice,
            patch("coord.auto_loop.decide_ceiling_action") as mock_decide,
        ):
            actions = run_for_fix_transition("fix-3", config)

        assert actions[0].kind == "iteration_cap_hit"
        mock_dispatch.assert_not_called()
        mock_notice.assert_called_once()
        mock_decide.assert_not_called()

    def test_run_for_fix_transition_continue_action_dispatches_review(
        self, config: Config, coord_db, monkeypatch,
    ) -> None:
        monkeypatch.setenv(CEILING_MODEL_ENV_VAR, "1")
        from coord.state import save_board

        fix = _fix_assignment(assignment_id="fix-3", review_iteration=3)
        board = Board(completed=[fix])
        save_board(board)
        stub_review = _stub_review_assignment()

        with (
            patch(
                "coord.auto_loop.decide_ceiling_action",
                return_value=_ceiling_decision(action="continue"),
            ),
            patch("coord.auto_loop.dispatch_review", return_value=stub_review) as mock_dispatch,
            patch("coord.auto_loop._post_ceiling_decision_notice") as mock_post,
        ):
            actions = run_for_fix_transition("fix-3", config)

        mock_dispatch.assert_called_once()
        mock_post.assert_not_called()
        assert actions[0].kind == "review_dispatched"

    def test_run_for_fix_transition_split_action_marks_cap_hit(
        self, config: Config, coord_db, monkeypatch,
    ) -> None:
        monkeypatch.setenv(CEILING_MODEL_ENV_VAR, "1")
        from coord.state import load_board, save_board

        fix = _fix_assignment(assignment_id="fix-3", review_iteration=3)
        board = Board(completed=[fix])
        save_board(board)

        with (
            patch(
                "coord.auto_loop.decide_ceiling_action",
                return_value=_ceiling_decision(
                    action="split", remainder="split auth from billing",
                ),
            ),
            patch("coord.auto_loop.dispatch_review") as mock_dispatch,
            patch("coord.auto_loop._post_ceiling_decision_notice") as mock_post,
        ):
            actions = run_for_fix_transition("fix-3", config)

        mock_dispatch.assert_not_called()
        mock_post.assert_called_once()
        assert actions[0].kind == "iteration_cap_hit_split"
        loaded = load_board()
        assert loaded.find_by_id("fix-3").review_state == "cap_hit"

    def test_dispatch_pending_reviews_cap_guard_default_off(
        self, monkeypatch,
    ) -> None:
        monkeypatch.delenv(CEILING_MODEL_ENV_VAR, raising=False)
        capped = _work_assignment(
            assignment_id="fix-capped", review_iteration=2,
        )
        capped.review_state = None
        config = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            pipeline=PipelineConfig(auto_loop=True, max_review_iterations=2),
            reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
        )
        board = Board(completed=[capped])

        with (
            patch("coord.auto_loop._post_max_iterations_notice") as mock_notice,
            patch("coord.review.decide_ceiling_action") as mock_decide,
        ):
            dispatch_pending_reviews(board, config)

        mock_notice.assert_called_once()
        mock_decide.assert_not_called()
        assert capped.review_state == "cap_hit"

    def test_dispatch_pending_reviews_cap_guard_continue_leaves_row_eligible(
        self, monkeypatch,
    ) -> None:
        monkeypatch.setenv(CEILING_MODEL_ENV_VAR, "1")
        capped = _work_assignment(
            assignment_id="fix-capped", review_iteration=2,
        )
        capped.review_state = None
        config = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            pipeline=PipelineConfig(auto_loop=True, max_review_iterations=2),
            reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
        )
        board = Board(completed=[capped])

        with (
            patch(
                "coord.review.decide_ceiling_action",
                return_value=_ceiling_decision(
                    action="continue", assignment_id="fix-capped",
                ),
            ),
            patch("coord.auto_loop._post_ceiling_decision_notice") as mock_post,
            patch("coord.review.dispatch_review", return_value=None),
        ):
            dispatch_pending_reviews(board, config)

        mock_post.assert_not_called()
        # Left eligible (review_state untouched) rather than parked cap_hit.
        assert capped.review_state is None


class TestCeilingContinueOverrideSurvivesTheHop:
    """#4190 review follow-up: a granted "continue" override must survive
    the #1612 test-gate deferral between `run_for_fix_transition` and
    `dispatch_pending_reviews` — one grant must buy exactly one round, not
    get discarded when the deferred dispatch re-asks the model and finds
    the budget it just spent already gone."""

    def test_grant_survives_test_gate_deferral_and_buys_one_round(
        self, config: Config, coord_db, monkeypatch,
    ) -> None:
        monkeypatch.setenv(CEILING_MODEL_ENV_VAR, "1")
        from coord.state import load_board, save_board

        # Test precedes Review by default, and this fix's own test verdict
        # isn't in yet — forces run_for_fix_transition to defer to
        # dispatch_pending_reviews rather than dispatch directly, which is
        # exactly the hop the override used to get discarded across.
        fix = _fix_assignment(assignment_id="fix-3", review_iteration=3, test_state=None)
        board = Board(completed=[fix])
        save_board(board)

        continue_raw = (
            '{"action": "continue", "confidence": 0.8, '
            '"reasoning": "one more round should close it", "remainder": ""}'
        )
        model_calls = MagicMock(return_value=continue_raw)

        with patch("coord.review._invoke_ceiling_model", model_calls):
            actions = run_for_fix_transition("fix-3", config)

        assert actions[0].kind == "test_gate_held"
        model_calls.assert_called_once()
        loaded = load_board()
        assert loaded.find_by_id("fix-3").review_state == "pending"
        # The round the grant bought has not been dispatched yet — the
        # override must not read as spent while it's merely pending.
        assert _ceiling_continue_override_count("api", 1) == 0

        # The test verdict lands; dispatch_pending_reviews picks the row
        # back up and must NOT consult the model a second time.
        board2 = load_board()
        fix2 = board2.find_by_id("fix-3")
        fix2.test_state = "passed"

        stub_review = _stub_review_assignment(assignment_id="re-review-grant")
        with (
            patch("coord.review._invoke_ceiling_model", model_calls),
            patch(
                "coord.review.maybe_scoped_review_for_completed_fix",
                return_value=None,
            ),
            patch(
                "coord.review.dispatch_review", return_value=stub_review,
            ) as mock_dispatch,
        ):
            dispatch_pending_reviews(board2, config)

        # Still only the ONE model consultation across both passes — the
        # pending grant was reused, not re-asked for.
        model_calls.assert_called_once()
        mock_dispatch.assert_called_once()
        assert fix2.review_state == "dispatched"
        # NOW the round it bought has actually been dispatched — spent.
        assert _ceiling_continue_override_count("api", 1) == 1


class TestPostCeilingDecisionNotice:
    """`coord.auto_loop._post_ceiling_decision_notice` — the action half of
    a #4190 decision, once a call site has decided to stop rather than
    dispatch again."""

    def test_escalate_delegates_to_post_max_iterations_notice(
        self, config: Config,
    ) -> None:
        from coord.auto_loop import _post_ceiling_decision_notice

        work = _work_assignment()
        decision = _ceiling_decision(action="escalate")
        with patch("coord.auto_loop._post_max_iterations_notice") as mock_notice:
            _post_ceiling_decision_notice(work, config, decision, completed_rounds=3)
        mock_notice.assert_called_once_with(work, config, completed_rounds=3)

    def test_rescope_files_followup_issue_and_comments(
        self, config: Config,
    ) -> None:
        from coord.auto_loop import _post_ceiling_decision_notice

        work = _work_assignment()
        decision = _ceiling_decision(
            action="rescope", remainder="ship the admin-only variant separately",
        )
        with (
            patch(
                "coord.github_ops.create_issue",
                return_value={"number": 999, "url": "https://x/999"},
            ) as mock_create,
            patch("coord.github_ops.post_issue_comment") as mock_comment,
        ):
            _post_ceiling_decision_notice(work, config, decision, completed_rounds=3)

        mock_create.assert_called_once()
        mock_comment.assert_called_once()
        posted_body = mock_comment.call_args[0][2]
        assert "999" in posted_body
        assert "ship the admin-only variant separately" in posted_body

    def test_rescope_followup_filing_failure_still_posts_notice(
        self, config: Config,
    ) -> None:
        from coord.auto_loop import _post_ceiling_decision_notice

        work = _work_assignment()
        decision = _ceiling_decision(action="rescope", remainder="leftover scope")
        with (
            patch(
                "coord.github_ops.create_issue", side_effect=RuntimeError("gh down"),
            ),
            patch("coord.github_ops.post_issue_comment") as mock_comment,
        ):
            _post_ceiling_decision_notice(work, config, decision, completed_rounds=3)

        mock_comment.assert_called_once()
        posted_body = mock_comment.call_args[0][2]
        assert "file it manually" in posted_body

    def test_split_posts_notice_without_filing_an_issue(
        self, config: Config,
    ) -> None:
        from coord.auto_loop import _post_ceiling_decision_notice

        work = _work_assignment()
        decision = _ceiling_decision(action="split", remainder="split auth from billing")
        with (
            patch("coord.github_ops.create_issue") as mock_create,
            patch("coord.github_ops.post_issue_comment") as mock_comment,
        ):
            _post_ceiling_decision_notice(work, config, decision, completed_rounds=3)

        mock_create.assert_not_called()
        mock_comment.assert_called_once()
        posted_body = mock_comment.call_args[0][2]
        assert "split auth from billing" in posted_body


# ── #586: branch-not-on-remote guard in _dispatch_fix ───────────────────────


def _two_machine_config() -> Config:
    """Config with 'laptop' + 'server' both capable of 'api'."""
    return Config(
        repos=[Repo(name="api", github="acme/api", default_branch="main")],
        machines=[
            Machine(
                name="laptop", host="laptop.tail",
                capabilities=["python"], repos=["api"],
                repo_paths={"api": "/work/api"},
            ),
            Machine(
                name="server", host="server.tail",
                capabilities=["python"], repos=["api"],
                repo_paths={"api": "/srv/api"},
            ),
        ],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
        pipeline=PipelineConfig(auto_loop=True, max_review_iterations=3),
    )


class TestDispatchFixRemoteBranchGuard:
    """#586: _dispatch_fix must not route to a different machine when the
    branch isn't on the remote — that would crash the fix worker in 2 seconds
    with no commits and no exit code."""

    def _work(self, machine: str = "laptop") -> Assignment:
        return Assignment(
            machine_name=machine,
            repo_name="api",
            issue_number=5,
            issue_title="Fix thing",
            briefing="Original briefing.",
            assignment_id="work-586",
            status="done",
            branch="issue-5-fix-thing",
            dispatched_at=0.0,
            finished_at=1.0,
            type="work",
        )

    def test_same_machine_dispatch_skips_remote_check(self) -> None:
        """When the original worker machine is still available, _dispatch_fix
        routes to it directly — no remote check needed (branch is local)."""
        cfg = _two_machine_config()
        work = self._work(machine="laptop")
        board = Board(completed=[work])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-586-a"}
        mock_http.post.return_value.raise_for_status = MagicMock()
        # Checker that always returns False — should NOT be called when same machine.
        checker_called: list[bool] = []

        def _checker(repo: str, branch: str) -> bool:
            checker_called.append(True)
            return False

        with patch("coord.auto_loop.record_dispatched_assignment"):
            result = _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=1,
                http_client=mock_http,
                remote_branch_checker=_checker,
                status_fetcher=_reachable_status_fetcher,
            )

        assert result is not None
        assert result.machine_name == "laptop"
        # The remote check was NOT invoked — routing to same machine is safe.
        assert checker_called == []

    def test_cross_machine_dispatch_blocked_when_branch_not_on_remote(self) -> None:
        """When the original machine is paused/unavailable and the fallback
        machine is different, and the branch isn't on the remote,
        _dispatch_fix must return None rather than sending the assignment."""
        cfg = _two_machine_config()
        # Work done on 'laptop'; we'll pause laptop so the fallback picks 'server'.
        work = self._work(machine="laptop")
        board = Board(completed=[work])
        mock_http = MagicMock()

        with (
            patch("coord.machine_pause.paused_set", return_value={"laptop"}),
            patch("coord.auto_loop.record_dispatched_assignment"),
        ):
            result = _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=1,
                http_client=mock_http,
                remote_branch_checker=lambda repo, branch: False,
                status_fetcher=_reachable_status_fetcher,
            )

        assert result is None
        # The HTTP post must NOT have been called.
        mock_http.post.assert_not_called()

    def test_cross_machine_dispatch_proceeds_when_branch_on_remote(self) -> None:
        """When the fallback machine is different but the branch IS on the
        remote, the dispatch proceeds normally."""
        cfg = _two_machine_config()
        work = self._work(machine="laptop")
        board = Board(completed=[work])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-586-c"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with (
            patch("coord.machine_pause.paused_set", return_value={"laptop"}),
            patch("coord.auto_loop.record_dispatched_assignment"),
        ):
            result = _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=1,
                http_client=mock_http,
                remote_branch_checker=lambda repo, branch: True,
                status_fetcher=_reachable_status_fetcher,
            )

        assert result is not None
        assert result.machine_name == "server"


# ── #4235 (part 3 of #4220): fix dispatch follows the recorded mode ────────


class TestDispatchFixFollowsRecordedMode:
    """#4235: a review-triggered fix round must carry `workflow=True` on
    the wire exactly when the ORIGINAL work leg's own recorded
    `Assignment.mode` is `MODE_WORKFLOW` — not merely because the issue
    carries an opt-in label (#4174 shipped a fix round for a workflow-mode
    issue as a plain single session because nothing asked this question
    at all)."""

    def _work(self, mode: str | None) -> Assignment:
        return Assignment(
            machine_name="laptop",
            repo_name="api",
            issue_number=4235,
            issue_title="Fix thing",
            briefing="Original briefing.",
            assignment_id="work-4235",
            status="done",
            branch="issue-4235-fix-thing",
            dispatched_at=0.0,
            finished_at=1.0,
            type="work",
            mode=mode,
        )

    def _dispatch(self, work: Assignment) -> dict:
        cfg = _two_machine_config()
        board = Board(completed=[work])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-4235"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            result = _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=1,
                http_client=mock_http,
                remote_branch_checker=lambda repo, branch: True,
                status_fetcher=_reachable_status_fetcher,
            )
        assert result is not None
        return mock_http.post.call_args.kwargs["json"]

    def test_workflow_mode_work_leg_gets_workflow_true_fix(self) -> None:
        payload = self._dispatch(self._work(MODE_WORKFLOW))
        assert payload["workflow"] is True

    def test_single_mode_work_leg_keeps_plain_fix(self) -> None:
        payload = self._dispatch(self._work(MODE_SINGLE))
        assert "workflow" not in payload

    def test_workflow_degraded_work_leg_keeps_plain_fix(self) -> None:
        payload = self._dispatch(self._work(MODE_WORKFLOW_DEGRADED))
        assert "workflow" not in payload

    def test_unset_mode_keeps_plain_fix(self) -> None:
        """A row predating the `mode` column (`None`) reads as `"single"`
        — same as every pre-#3681 leg."""
        payload = self._dispatch(self._work(None))
        assert "workflow" not in payload


# ── #2538: persistent "database is locked" must decline, not crash ─────────


class TestDispatchFixDbContention:
    """coord-portal#2538: a concurrent writer (the daemon's own passive
    tick, another `coord merge`/`coord notify` invocation) can hold the DB
    at the exact moment `record_dispatched_assignment` tries to record a
    dispatched fix. `coord.state`'s own bounded retry
    (`coord.db.retry_on_locked`) already rides out a short collision; this
    covers what happens once that retry budget is well and truly exhausted
    — `_dispatch_fix` must degrade to its documented "None on failure"
    contract instead of letting the raw `sqlite3.OperationalError` crash
    the caller (`coord merge`'s CI-fix queue, the review auto-loop, …)."""

    def _work(self, machine: str = "laptop") -> Assignment:
        return Assignment(
            machine_name=machine,
            repo_name="api",
            issue_number=5,
            issue_title="Fix thing",
            briefing="Original briefing.",
            assignment_id="work-2538",
            status="done",
            branch="issue-5-fix-thing",
            dispatched_at=0.0,
            finished_at=1.0,
            type="work",
        )

    def test_persistent_lock_contention_returns_none_without_crashing(
        self,
    ) -> None:
        cfg = _two_machine_config()
        work = self._work()
        board = Board(completed=[work])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-2538-a"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch(
            "coord.auto_loop.record_dispatched_assignment",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            result = _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=1,
                http_client=mock_http,
                status_fetcher=_reachable_status_fetcher,
            )

        assert result is None

    def test_persistent_lock_contention_rolls_back_the_board_append(
        self,
    ) -> None:
        """The fix assignment is appended to `board.active` before the DB
        write is attempted (so a fully successful dispatch needs no extra
        round trip) — a failed write must undo that append, or a later
        `save_board` call (triggered by some OTHER entry succeeding in the
        same `coord merge` tick) would persist a phantom row that was never
        actually recorded."""
        cfg = _two_machine_config()
        work = self._work()
        board = Board(completed=[work])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-2538-b"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch(
            "coord.auto_loop.record_dispatched_assignment",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=1,
                http_client=mock_http,
                status_fetcher=_reachable_status_fetcher,
            )

        assert board.active == []

    def test_unrelated_operational_error_still_propagates(self) -> None:
        """A genuine bug (schema drift, a malformed statement) must not be
        swallowed as if it were routine transient contention — only the
        specific `database is locked` message is treated as declinable."""
        cfg = _two_machine_config()
        work = self._work()
        board = Board(completed=[work])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-2538-c"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch(
            "coord.auto_loop.record_dispatched_assignment",
            side_effect=sqlite3.OperationalError("no such column: bogus"),
        ):
            with pytest.raises(sqlite3.OperationalError, match="no such column"):
                _dispatch_fix(
                    work, "Fix briefing.", board, cfg, iteration=1,
                    http_client=mock_http,
                    status_fetcher=_reachable_status_fetcher,
                )


# ── #3696: a fresh fix round cancels stale Test-stage legs on the old head ──


class TestDispatchFixCancelsStaleSmokeLegs:
    """A dispatched fix round pushes new commits onto `work.branch` — any
    Test-stage leg still `running`/`pending` against that branch was
    testing the head this fix is about to replace. `_dispatch_fix` must
    cancel it rather than let it finish and either burn a machine for
    nothing or fold a stale verdict into the new head's outcome."""

    def _work(self, machine: str = "laptop") -> Assignment:
        return Assignment(
            machine_name=machine,
            repo_name="api",
            issue_number=5,
            issue_title="Fix thing",
            briefing="Original briefing.",
            assignment_id="work-3696",
            status="done",
            branch="issue-5-fix-thing",
            dispatched_at=0.0,
            finished_at=1.0,
            type="work",
        )

    def _stale_smoke_leg(self, *, status: str = "running") -> Assignment:
        return Assignment(
            machine_name="server",
            repo_name="api",
            issue_number=5,
            issue_title="Test: Fix thing",
            briefing="Smoke briefing.",
            assignment_id="smoke-3696",
            status=status,
            branch="issue-5-fix-thing",
            dispatched_at=0.0,
            type="smoke",
        )

    def test_successful_fix_dispatch_cancels_running_smoke_leg_on_same_branch(
        self,
    ) -> None:
        cfg = _two_machine_config()
        work = self._work(machine="laptop")
        stale_leg = self._stale_smoke_leg()
        board = Board(completed=[work], active=[stale_leg])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-3696-a"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        from coord.network import CancelResult

        cancelled: list[tuple[str, str]] = []

        def _fake_cancel(machine, assignment_id, **kwargs):
            cancelled.append((machine.name, assignment_id))
            return CancelResult(ok=True, status="cancelled")

        with (
            patch("coord.auto_loop.record_dispatched_assignment"),
            patch("coord.network.cancel_assignment", side_effect=_fake_cancel),
        ):
            result = _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=1,
                http_client=mock_http,
                status_fetcher=_reachable_status_fetcher,
            )

        assert result is not None
        assert cancelled == [("server", "smoke-3696")]

    def test_fix_dispatch_leaves_unrelated_branch_smoke_legs_alone(self) -> None:
        cfg = _two_machine_config()
        work = self._work(machine="laptop")
        unrelated_leg = self._stale_smoke_leg()
        unrelated_leg.branch = "issue-999-other"
        board = Board(completed=[work], active=[unrelated_leg])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-3696-b"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        cancelled: list[str] = []

        with (
            patch("coord.auto_loop.record_dispatched_assignment"),
            patch(
                "coord.network.cancel_assignment",
                side_effect=lambda machine, assignment_id, **kwargs: cancelled.append(
                    assignment_id
                ),
            ),
        ):
            result = _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=1,
                http_client=mock_http,
                status_fetcher=_reachable_status_fetcher,
            )

        assert result is not None
        assert cancelled == []


# ── #1176: test-author bounce gets a type="test-author" fix, not "work" ─────


class TestDispatchFixTestAuthorType:
    """A review bounce of a type="test-author" row must dispatch a
    type="test-author" fix (with TEST_AUTHOR_SYSTEM_PROMPT + its deny-list
    and permission to touch tests/acceptance/**), not a plain type="work"
    fix that is forbidden from the exact files it needs to fix."""

    def _dispatch(
        self, config: Config, *, work_type: str, for_issue_number: int | None = None
    ) -> tuple[dict, Assignment]:
        work = _work_assignment(
            assignment_id="ta-work-1",
            branch="test-author-ms-3-slice-9",
            type=work_type,
            for_issue_number=for_issue_number,
        )
        board = Board(completed=[work])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-ta-1"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            result = _dispatch_fix(
                work, "Fix briefing.", board, config, iteration=1,
                http_client=mock_http,
                status_fetcher=_reachable_status_fetcher,
            )

        assert result is not None
        sent_payload = mock_http.post.call_args.kwargs["json"]
        return sent_payload, result

    def test_payload_type_is_test_author(self, config: Config) -> None:
        payload, _ = self._dispatch(config, work_type="test-author")
        assert payload["type"] == "test-author"

    def test_assignment_type_is_test_author(self, config: Config) -> None:
        _, fix = self._dispatch(config, work_type="test-author")
        assert fix.type == "test-author"

    def test_payload_carries_test_author_system_prompt(self, config: Config) -> None:
        from coord.test_author import TEST_AUTHOR_SYSTEM_PROMPT

        payload, _ = self._dispatch(config, work_type="test-author")
        assert payload["system_prompt"] == TEST_AUTHOR_SYSTEM_PROMPT

    def test_payload_carries_test_author_deny_commands(self, config: Config) -> None:
        payload, _ = self._dispatch(config, work_type="test-author")
        assert "Bash(gh *)" in payload["deny_commands"]

    def test_files_forbidden_does_not_block_acceptance_path(
        self, config: Config
    ) -> None:
        """The source test-author row carries files_forbidden=[] (#931) —
        confirm the fix dispatch doesn't add tests/acceptance/ to it."""
        payload, _ = self._dispatch(config, work_type="test-author")
        assert not any(
            "tests/acceptance" in f for f in payload["files_forbidden"]
        )

    def test_for_issue_number_carried_over(self, config: Config) -> None:
        """#1084 JIT-slice correlation survives the bounce so the TUI still
        recognizes this fix as the same member issue's slice."""
        _, fix = self._dispatch(config, work_type="test-author", for_issue_number=42)
        assert fix.for_issue_number == 42

    def test_work_type_bounce_is_unchanged(self, config: Config) -> None:
        """Regression guard: a type="work" bounce still gets a plain "work"
        fix with no test-author system prompt or deny-list injected."""
        payload, fix = self._dispatch(config, work_type="work")
        assert payload["type"] == "work"
        assert fix.type == "work"
        assert "system_prompt" not in payload
        assert "deny_commands" not in payload


# ── #2302: mock-author bounce gets a type="mock-author" fix, not "work" ─────


class TestDispatchFixMockAuthorType:
    """A review bounce of a type="mock-author" (Gate A) row must dispatch a
    type="mock-author" fix, not a plain type="work" fix — `coord/review.py`
    only inverts the sealed-path tamper rule for
    `coord.models.SEALED_PATH_AUTHOR_TYPES`, so a "work"-typed fix confined
    to `tests/acceptance/ms-NN/**` trips "TAMPER DETECTED" on every round."""

    def _dispatch(
        self, config: Config, *, work_type: str, for_issue_number: int | None = None
    ) -> tuple[dict, Assignment]:
        work = _work_assignment(
            assignment_id="ma-work-1",
            branch="ms-65-gate-a",
            type=work_type,
            for_issue_number=for_issue_number,
        )
        board = Board(completed=[work])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-ma-1"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            result = _dispatch_fix(
                work, "Fix briefing.", board, config, iteration=1,
                http_client=mock_http,
                status_fetcher=_reachable_status_fetcher,
            )

        assert result is not None
        sent_payload = mock_http.post.call_args.kwargs["json"]
        return sent_payload, result

    def test_payload_type_is_mock_author(self, config: Config) -> None:
        payload, _ = self._dispatch(config, work_type="mock-author")
        assert payload["type"] == "mock-author"

    def test_assignment_type_is_mock_author(self, config: Config) -> None:
        _, fix = self._dispatch(config, work_type="mock-author")
        assert fix.type == "mock-author"

    def test_files_forbidden_does_not_block_acceptance_path(
        self, config: Config
    ) -> None:
        """The source mock-author row carries files_forbidden=[] — confirm
        the fix dispatch doesn't add tests/acceptance/ to it."""
        payload, _ = self._dispatch(config, work_type="mock-author")
        assert not any(
            "tests/acceptance" in f for f in payload["files_forbidden"]
        )

    def test_for_issue_number_carried_over(self, config: Config) -> None:
        _, fix = self._dispatch(config, work_type="mock-author", for_issue_number=65)
        assert fix.for_issue_number == 65

    def test_work_type_bounce_is_unchanged(self, config: Config) -> None:
        """Regression guard: a type="work" bounce still gets a plain "work"
        fix — untouched by the mock-author addition."""
        payload, fix = self._dispatch(config, work_type="work")
        assert payload["type"] == "work"
        assert fix.type == "work"


class TestFixDispatchTypesIncludesMockAuthor:
    """#2302: FIX_DISPATCH_TYPES must include every type `_dispatch_fix` can
    actually emit — this is the same drift class as #1141
    ("test-author was never added to WORK_LIKE_TYPES")."""

    def test_mock_author_is_a_member(self) -> None:
        from coord.auto_loop import FIX_DISPATCH_TYPES

        assert "mock-author" in FIX_DISPATCH_TYPES

    def test_all_sealed_path_author_types_are_members(self) -> None:
        from coord.auto_loop import FIX_DISPATCH_TYPES
        from coord.models import SEALED_PATH_AUTHOR_TYPES

        assert SEALED_PATH_AUTHOR_TYPES <= FIX_DISPATCH_TYPES


class TestProcessReviewCompletionTestAuthorType:
    """End-to-end: a `coord bounce` (via process_review_completion) of a
    request-changes review on a type="test-author" work row dispatches a
    type="test-author" fix carrying the reviewer's findings."""

    def test_full_cycle_dispatches_test_author_fix(
        self, config: Config, tmp_path
    ) -> None:
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "- Dead monkeypatch.setattr on a non-existent attribute\n"
            "- Fragile assertion would false-fail a correct implementation\n"
            "END_REVIEW\n"
        )
        work = _work_assignment(
            assignment_id="ta-work-2",
            branch="test-author-ms-3-slice-9",
            type="test-author",
        )
        review = _review_assignment(assignment_id="ta-review-2", review_of="ta-work-2")
        board = _board_with(work, review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-ta-2"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert any(a.kind == "fix_dispatched" for a in actions)
        sent_payload = mock_http.post.call_args.kwargs["json"]
        fix = board.active[0]

        assert sent_payload["type"] == "test-author"
        assert fix.type == "test-author"
        assert "Dead monkeypatch.setattr" in sent_payload["briefing"]
        assert "Fragile assertion" in sent_payload["briefing"]
        assert "ensure all tests pass" not in sent_payload["briefing"].lower()


class TestProcessReviewCompletionMockAuthorType:
    """End-to-end: a `coord bounce` (via process_review_completion) of a
    request-changes review on a type="mock-author" (Gate A) work row
    dispatches a type="mock-author" fix carrying the reviewer's findings —
    the #2289 shape this issue exists to fix."""

    def test_full_cycle_dispatches_mock_author_fix(
        self, config: Config, tmp_path
    ) -> None:
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "- Mock depicts a state the contract's own rules can't reach\n"
            "- Contract names a field the mocks never render\n"
            "END_REVIEW\n"
        )
        work = _work_assignment(
            assignment_id="ma-work-2",
            branch="ms-65-gate-a",
            type="mock-author",
        )
        review = _review_assignment(assignment_id="ma-review-2", review_of="ma-work-2")
        board = _board_with(work, review)

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-ma-2"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file),
                http_client=mock_http,
            )

        assert any(a.kind == "fix_dispatched" for a in actions)
        sent_payload = mock_http.post.call_args.kwargs["json"]
        fix = board.active[0]

        assert sent_payload["type"] == "mock-author"
        assert fix.type == "mock-author"
        assert "Mock depicts a state" in sent_payload["briefing"]
        assert "Contract names a field" in sent_payload["briefing"]
        assert "ensure all tests pass" not in sent_payload["briefing"].lower()
        assert "make them pass" not in sent_payload["briefing"].lower()


# ── #3208: reachability-aware machine selection for same-branch fix ────────


class TestSelectFixMachine:
    """`coord.dispatch.select_fix_machine` — the ONE function both doors
    onto `coord fix` (the review-verdict door and the failed-test/CI/
    acceptance/UAT door) use to answer "which machine should this same-
    branch fix run on", so the two can never disagree (#2096, #3208)."""

    def _machines(self) -> list[Machine]:
        return [
            Machine(
                name="laptop", host="laptop.tail",
                capabilities=["python"], repos=["api"],
                repo_paths={"api": "/work/api"},
            ),
            Machine(
                name="server", host="server.tail",
                capabilities=["python"], repos=["api"],
                repo_paths={"api": "/srv/api"},
            ),
        ]

    def test_picks_original_when_reachable(self) -> None:
        from coord.dispatch import select_fix_machine

        selection = select_fix_machine(
            original_machine_name="laptop",
            repo_name="api",
            machines=self._machines(),
            status_fetcher=_reachable_status_fetcher,
        )
        assert selection.machine is not None
        assert selection.machine.name == "laptop"
        assert selection.tried == []

    def test_falls_back_to_reachable_machine_when_original_unreachable(self) -> None:
        """#3208: the core fix — an original machine that's merely asleep
        must not stall the whole dispatch when another capable machine is
        up and the branch can be fetched from the remote."""
        from coord.dispatch import select_fix_machine

        selection = select_fix_machine(
            original_machine_name="laptop",
            repo_name="api",
            machines=self._machines(),
            status_fetcher=_unreachable_status_fetcher("laptop"),
        )
        assert selection.machine is not None
        assert selection.machine.name == "server"
        assert selection.tried == [("laptop", "timeout")]

    def test_none_reachable_names_every_candidate_tried(self) -> None:
        from coord.dispatch import select_fix_machine

        selection = select_fix_machine(
            original_machine_name="laptop",
            repo_name="api",
            machines=self._machines(),
            status_fetcher=_unreachable_status_fetcher("laptop", "server"),
        )
        assert selection.machine is None
        assert {name for name, _ in selection.tried} == {"laptop", "server"}

    def test_override_machine_restricts_candidates_to_just_that_one(self) -> None:
        """--machine pins the dispatch; no falling back to some OTHER
        machine the caller didn't ask for, even if one is reachable."""
        from coord.dispatch import select_fix_machine

        selection = select_fix_machine(
            original_machine_name="laptop",
            repo_name="api",
            machines=self._machines(),
            override_machine_name="server",
            status_fetcher=_reachable_status_fetcher,
        )
        assert selection.machine is not None
        assert selection.machine.name == "server"

    def test_override_machine_unreachable_is_named_not_silently_skipped(self) -> None:
        from coord.dispatch import select_fix_machine

        selection = select_fix_machine(
            original_machine_name="laptop",
            repo_name="api",
            machines=self._machines(),
            override_machine_name="server",
            status_fetcher=_unreachable_status_fetcher("server"),
        )
        assert selection.machine is None
        assert selection.tried == [("server", "timeout")]

    def test_override_machine_unknown_name_is_named(self) -> None:
        from coord.dispatch import select_fix_machine

        selection = select_fix_machine(
            original_machine_name="laptop",
            repo_name="api",
            machines=self._machines(),
            override_machine_name="nonexistent",
        )
        assert selection.machine is None
        assert selection.tried == [
            ("nonexistent", "not configured in coordinator.yml")
        ]

    def test_paused_machine_is_named_and_skipped(self) -> None:
        from coord.dispatch import select_fix_machine

        with patch(
            "coord.machine_pause.paused_set", return_value={"laptop"}
        ):
            selection = select_fix_machine(
                original_machine_name="laptop",
                repo_name="api",
                machines=self._machines(),
                status_fetcher=_reachable_status_fetcher,
            )
        assert selection.machine is not None
        assert selection.machine.name == "server"
        assert selection.tried == [("laptop", "paused via `coord pause`")]

    def test_cordoned_machine_is_named_as_cordoned_not_coord_pause(self) -> None:
        """#4414: a machine in `paused_set()`'s result because of an active
        release cordon must be reported with the cordon's own reason, not
        the flatly wrong "paused via `coord pause`" — that string sends an
        operator at `coord unpause`, which does nothing for a cordon."""
        from coord.dispatch import select_fix_machine
        from coord.release_cordon import Cordon

        cordon = Cordon(machine="laptop", target_version="0.5.953")
        with (
            patch("coord.machine_pause.paused_set", return_value={"laptop"}),
            patch("coord.machine_pause.cordons", return_value={"laptop": cordon}),
        ):
            selection = select_fix_machine(
                original_machine_name="laptop",
                repo_name="api",
                machines=self._machines(),
                status_fetcher=_reachable_status_fetcher,
            )
        assert selection.machine is not None
        assert selection.machine.name == "server"
        assert selection.tried == [
            ("laptop", "cordoned: draining for v0.5.953")
        ]

    def test_quiet_hours_machine_is_named_as_quiet_not_coord_pause(self) -> None:
        """#4414: `local_paused_set()` folds an active quiet-hours window
        into `paused_set()`'s result too, so this must not mislabel THAT
        case as a hand pause either — same bug, different `paused_set()`
        member."""
        from coord.dispatch import select_fix_machine
        from coord.machine_pause import PauseState

        quiet_state = PauseState(kind="quiet", detail="until 08:00 (UTC)")
        with (
            patch("coord.machine_pause.paused_set", return_value={"laptop"}),
            patch("coord.machine_pause.cordons", return_value={}),
            patch("coord.machine_pause.describe_pause_state", return_value=quiet_state),
        ):
            selection = select_fix_machine(
                original_machine_name="laptop",
                repo_name="api",
                machines=self._machines(),
                status_fetcher=_reachable_status_fetcher,
            )
        assert selection.machine is not None
        assert selection.machine.name == "server"
        assert selection.tried == [
            ("laptop", "in quiet hours until 08:00 (UTC)")
        ]

    def test_mixed_fleet_cordon_and_hand_pause_named_distinctly(self) -> None:
        """#4414: a cordoned machine and a hand-paused machine in the same
        `tried` list must each get their OWN reason, not both collapse to
        "paused via `coord pause`"."""
        from coord.dispatch import select_fix_machine
        from coord.release_cordon import Cordon

        cordon = Cordon(machine="laptop", target_version="0.5.953")
        with (
            patch(
                "coord.machine_pause.paused_set",
                return_value={"laptop", "server"},
            ),
            patch("coord.machine_pause.cordons", return_value={"laptop": cordon}),
        ):
            selection = select_fix_machine(
                original_machine_name="laptop",
                repo_name="api",
                machines=self._machines(),
                status_fetcher=_reachable_status_fetcher,
            )
        assert selection.machine is None
        assert selection.tried == [
            ("laptop", "cordoned: draining for v0.5.953"),
            ("server", "paused via `coord pause`"),
        ]


class TestDescribeFixMachineFailure:
    """`coord.dispatch.describe_fix_machine_failure` — the message BOTH
    doors onto `coord fix` render, so the operator sees the same actionable
    line (naming the unreachable machine + how to redirect) no matter which
    door they hit (#3208)."""

    def test_names_the_unreachable_machine_and_the_redirect_flag(self) -> None:
        from coord.dispatch import FixMachineSelection, describe_fix_machine_failure

        selection = FixMachineSelection(None, [("elitebook", "timeout")])
        msg = describe_fix_machine_failure("elitebook", selection)
        assert "elitebook" in msg
        assert "timeout" in msg
        assert "--machine" in msg

    def test_override_failure_names_the_override_not_the_original(self) -> None:
        from coord.dispatch import FixMachineSelection, describe_fix_machine_failure

        selection = FixMachineSelection(None, [("server", "timeout")])
        msg = describe_fix_machine_failure(
            "laptop", selection, override_machine_name="server",
        )
        assert "server" in msg


# ── #3208: `_dispatch_fix` end-to-end reachability fallback ────────────────


class TestDispatchFixReachabilityFallback:
    """`_dispatch_fix` (used by both `coord fix <review_id>` and the
    review→fix auto-loop) must route around an unreachable original machine
    instead of stalling, and must surface a NAMED reason (via
    `failure_detail`) when nothing usable is left (#3208)."""

    def _work(self, machine: str = "laptop") -> Assignment:
        return Assignment(
            machine_name=machine,
            repo_name="api",
            issue_number=9,
            issue_title="Fix thing",
            briefing="Original briefing.",
            assignment_id="work-3208",
            status="done",
            branch="issue-9-fix-thing",
            dispatched_at=0.0,
            finished_at=1.0,
            type="work",
        )

    def test_falls_back_to_a_reachable_machine_when_original_is_asleep(self) -> None:
        cfg = _two_machine_config()
        work = self._work(machine="laptop")
        board = Board(completed=[work])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-3208-a"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            result = _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=1,
                http_client=mock_http,
                remote_branch_checker=lambda repo, branch: True,
                status_fetcher=_unreachable_status_fetcher("laptop"),
            )

        assert result is not None
        assert result.machine_name == "server"

    def test_names_the_unreachable_machine_when_nothing_is_usable(self) -> None:
        cfg = _two_machine_config()
        work = self._work(machine="laptop")
        board = Board(completed=[work])
        mock_http = MagicMock()
        failure_detail: list[str] = []

        with patch("coord.auto_loop.record_dispatched_assignment"):
            result = _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=1,
                http_client=mock_http,
                status_fetcher=_unreachable_status_fetcher("laptop", "server"),
                failure_detail=failure_detail,
            )

        assert result is None
        mock_http.post.assert_not_called()
        assert failure_detail
        assert "laptop" in failure_detail[0]
        assert "server" in failure_detail[0]
        assert "--machine" in failure_detail[0]

    def test_review_arm_surfaces_the_named_reason_not_the_generic_one(self) -> None:
        """`_dispatch_fix_for_review` (the review→fix auto-loop's own
        dispatch step, and what `coord fix <review_id>` ultimately calls)
        must forward the specific reason into its LoopAction detail instead
        of the old generic "agent unreachable or no capable machine" line
        that gave the operator nothing to act on."""
        from coord.auto_loop import _dispatch_fix_for_review

        cfg = _two_machine_config()
        work = _work_assignment(assignment_id="work-3208b")
        review = _review_assignment(assignment_id="review-3208b", review_of="work-3208b")
        board = _board_with(work, review)
        findings = ReviewFindings(
            verdict="request-changes", body="## Blocking\n- 1. fix it\n"
        )

        with patch("coord.auto_loop.record_dispatched_assignment"), patch(
            "coord.network.fetch_status",
            _unreachable_status_fetcher("laptop", "server"),
        ):
            actions = _dispatch_fix_for_review(review, findings, board, cfg)

        assert len(actions) == 1
        assert actions[0].kind == "no_work_found"
        assert "laptop" in actions[0].detail
        assert "server" in actions[0].detail
        assert "--machine" in actions[0].detail


# ── #3721: needs-redesign escalation instead of churning the same gate ───────


class TestNeedsRedesignEscalation:
    """A mechanical request-changes verdict on a structurally-unfixable gate
    (sealed-path, breaking public API) must get exactly one bounce before
    the issue is parked instead of re-dispatched."""

    def test_first_occurrence_dispatches_fix_normally(self, config: Config) -> None:
        from coord.auto_loop import _dispatch_fix_for_review

        work = _work_assignment(assignment_id="work-3721a")
        review = _review_assignment(
            assignment_id="review-3721a", review_of="work-3721a",
        )
        review.verdict_source = "mechanical"
        review.verdict_source_reason = (
            "sealed path(s) violated: tests/acceptance/foo.py"
        )
        board = _board_with(work, review)
        findings = ReviewFindings(
            verdict="request-changes", body="## Blocking\n- 1. don't touch it\n"
        )

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-3721a-2"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = _dispatch_fix_for_review(
                review, findings, board, config, http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"

    def test_second_occurrence_escalates_and_skips_dispatch(
        self, config: Config
    ) -> None:
        from coord.auto_loop import _dispatch_fix_for_review

        work = _work_assignment(assignment_id="work-3721b")
        prior_review = _review_assignment(
            assignment_id="review-3721b-1", review_of="work-3721b",
        )
        prior_review.verdict_source = "mechanical"
        prior_review.verdict_source_reason = (
            "sealed path(s) violated: tests/acceptance/bar.py"
        )
        review = _review_assignment(
            assignment_id="review-3721b-2", review_of="work-3721b",
        )
        review.verdict_source = "mechanical"
        review.verdict_source_reason = (
            "sealed path(s) violated: tests/acceptance/foo.py"
        )
        board = Board(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            active=[],
            completed=[work, prior_review, review],
        )
        findings = ReviewFindings(
            verdict="request-changes", body="## Blocking\n- 1. don't touch it\n"
        )

        with patch("coord.state.record_drive_escalation") as mock_escalate:
            actions = _dispatch_fix_for_review(review, findings, board, config)

        assert len(actions) == 1
        assert actions[0].kind == "needs_redesign"
        assert "sealed-path" in actions[0].detail
        assert "api#1" in actions[0].detail
        mock_escalate.assert_called_once()
        _, kwargs = mock_escalate.call_args
        assert kwargs["stage"] == "needs-redesign"
        assert kwargs["assignment_id"] == "work-3721b"
        # No fix worker dispatched.
        assert board.active == []

    def test_non_eligible_mechanical_kind_never_escalates(
        self, config: Config
    ) -> None:
        """A repeated coordinator-doc tamper is worker error, not a
        structural wall — it must keep bouncing through the normal fix
        loop, not get parked."""
        from coord.auto_loop import _dispatch_fix_for_review

        work = _work_assignment(assignment_id="work-3721c")
        prior_review = _review_assignment(
            assignment_id="review-3721c-1", review_of="work-3721c",
        )
        prior_review.verdict_source = "mechanical"
        prior_review.verdict_source_reason = (
            "coordinator-owned doc(s) edited: README.md"
        )
        review = _review_assignment(
            assignment_id="review-3721c-2", review_of="work-3721c",
        )
        review.verdict_source = "mechanical"
        review.verdict_source_reason = (
            "coordinator-owned doc(s) edited: CHANGELOG.md"
        )
        board = Board(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            active=[],
            completed=[work, prior_review, review],
        )
        findings = ReviewFindings(
            verdict="request-changes", body="## Blocking\n- 1. don't touch it\n"
        )

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-3721c-2"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"), patch(
            "coord.state.record_drive_escalation"
        ) as mock_escalate:
            actions = _dispatch_fix_for_review(
                review, findings, board, config, http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"
        mock_escalate.assert_not_called()


# ── #3756: honor the drive-queue's fix-round ceiling block fleet-wide ────────


class TestFixRoundCeilingBlockedFleetWide:
    """The review→fix dispatcher must not re-grant fix rounds past the
    #2972 ceiling just because its own `max_review_iterations` counter still
    has budget — once the drive-queue row for this (repo, issue) has given
    up (`STATE_BLOCKED` with a `(#2972)` reason), every dispatcher must honor
    that, not just the drive-queue's own relaunch loop (#3454)."""

    def test_blocked_row_skips_dispatch_and_posts_notice(
        self, config: Config
    ) -> None:
        from coord.auto_loop import _dispatch_fix_for_review

        work = _work_assignment(assignment_id="work-3756a")
        review = _review_assignment(
            assignment_id="review-3756a", review_of="work-3756a",
        )
        board = _board_with(work, review)
        findings = _request_changes_findings()

        with patch(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            return_value=True,
        ) as mock_blocked, patch(
            "coord.github_ops.post_issue_comment"
        ) as mock_post:
            actions = _dispatch_fix_for_review(review, findings, board, config)

        mock_blocked.assert_called_once_with("api", 1)
        assert len(actions) == 1
        assert actions[0].kind == "fix_round_ceiling_blocked"
        assert "ceiling" in actions[0].detail
        # No fix worker dispatched.
        assert board.active == []
        mock_post.assert_called_once()
        posted_body = mock_post.call_args[0][2]
        assert "fix-round ceiling" in posted_body.lower()

    def test_unblocked_row_dispatches_normally(self, config: Config) -> None:
        """Sanity check: when the drive-queue has no opinion (no row, or a
        row that isn't ceiling-blocked), the normal fix dispatch still
        fires — this guard must not false-positive."""
        from coord.auto_loop import _dispatch_fix_for_review

        work = _work_assignment(assignment_id="work-3756b")
        review = _review_assignment(
            assignment_id="review-3756b", review_of="work-3756b",
        )
        board = _board_with(work, review)
        findings = _request_changes_findings()

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-3756b-1"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            return_value=False,
        ), patch("coord.auto_loop.record_dispatched_assignment"):
            actions = _dispatch_fix_for_review(
                review, findings, board, config, http_client=mock_http,
            )

        assert actions[0].kind == "fix_dispatched"


# ── #3322: the fix-round counter is monotonic across every dispatch path ─────


def _fix_row(
    assignment_id: str,
    review_iteration: int,
    *,
    branch: str = "issue-1-fix",
    issue_number: int = 1,
    repo_name: str = "api",
    type: str = "work",  # noqa: A002 - matches Assignment's field name
    model: str | None = "sonnet",
    status: str = "done",
) -> Assignment:
    """A completed fix row on a branch, as `_dispatch_fix` would have left it."""
    return Assignment(
        machine_name="laptop",
        repo_name=repo_name,
        issue_number=issue_number,
        issue_title=f"[fix-{review_iteration}] Fix the thing",
        assignment_id=assignment_id,
        status=status,
        branch=branch,
        pr_url="https://github.com/acme/api/pull/42",
        dispatched_at=float(review_iteration),
        finished_at=float(review_iteration) + 0.5,
        type=type,
        review_state="done",
        review_iteration=review_iteration,
        model=model,
    )


class TestNextFixIteration:
    """The helper itself: max(review_iteration) over the branch chain, + 1."""

    def test_returns_one_for_a_fresh_original_work_row(self) -> None:
        work = _work_assignment(review_iteration=0)
        board = _board_with(work)
        assert next_fix_iteration(board, work) == 1

    def test_reads_the_max_over_the_chain_not_the_row_it_was_given(self) -> None:
        """The whole point of #3322: `work` is frequently NOT the newest row.

        The stalled-pipeline sweep resolves `work` from the stalled detection,
        which is the ORIGINAL iteration-0 row. `work.review_iteration + 1`
        therefore re-issued 1 on the third round (vimcode#940).
        """
        work = _work_assignment(review_iteration=0)
        board = _board_with(work)
        board.completed.append(_fix_row("fix-1", 1))
        board.completed.append(_fix_row("fix-2", 2))

        # Handed the ORIGINAL row, not the newest.
        assert next_fix_iteration(board, work) == 3

    def test_counts_rows_that_are_still_active(self) -> None:
        """A fix dispatched moments ago lives in `board.active`, not
        `completed` — it must still bump the counter."""
        work = _work_assignment(review_iteration=0)
        board = _board_with(work)
        board.active.append(_fix_row("fix-1", 1, status="running"))
        assert next_fix_iteration(board, work) == 2

    def test_ignores_rows_on_a_different_branch(self) -> None:
        work = _work_assignment(review_iteration=0)
        board = _board_with(work)
        board.completed.append(_fix_row("other", 7, branch="issue-1-second-attempt"))
        assert next_fix_iteration(board, work) == 1

    def test_ignores_rows_for_a_different_issue_or_repo(self) -> None:
        work = _work_assignment(review_iteration=0)
        board = _board_with(work)
        board.completed.append(_fix_row("other-issue", 9, issue_number=2))
        board.completed.append(_fix_row("other-repo", 9, repo_name="web"))
        assert next_fix_iteration(board, work) == 1

    def test_ignores_review_rows(self) -> None:
        """Review rows mirror the work row's counter rather than owning one."""
        work = _work_assignment(review_iteration=0)
        board = _board_with(work)
        stale_review = _review_assignment(assignment_id="rev-9")
        stale_review.review_iteration = 9
        board.completed.append(stale_review)
        assert next_fix_iteration(board, work) == 1

    def test_counts_sealed_path_author_rows(self) -> None:
        """`_dispatch_fix` emits test-author/mock-author fixes too — they share
        the branch and therefore the counter."""
        work = _work_assignment(review_iteration=0, type="test-author")
        board = _board_with(work)
        board.completed.append(_fix_row("ta-1", 2, type="test-author"))
        assert next_fix_iteration(board, work) == 3

    def test_never_regresses_below_the_row_it_was_given(self) -> None:
        """Even if the caller's own row somehow isn't on the board, its
        counter is a floor."""
        work = _work_assignment(review_iteration=4)
        board = Board(repos=[Repo(name="api", github="acme/api")])
        assert next_fix_iteration(board, work) == 5

    def test_branch_keyed_form_matches_the_assignment_keyed_form(self) -> None:
        work = _work_assignment(review_iteration=0)
        board = _board_with(work)
        board.completed.append(_fix_row("fix-1", 1))
        board.completed.append(_fix_row("fix-2", 2))

        assert next_fix_iteration_for_branch(
            board, repo_name="api", issue_number=1, branch="issue-1-fix",
        ) == next_fix_iteration(board, work)

    def test_branch_keyed_form_starts_at_one_with_no_history(self) -> None:
        board = Board(repos=[Repo(name="api", github="acme/api")])
        assert next_fix_iteration_for_branch(
            board, repo_name="api", issue_number=1, branch="issue-1-nothing",
        ) == 1


class TestFixIterationMonotonicAcrossDispatchPaths:
    """#3322 acceptance: a board with an original work row plus N fix rows on
    one branch — every fix dispatch must produce a `review_iteration` strictly
    greater than the max already present for that (repo, issue, branch)."""

    @staticmethod
    def _chain(n_fix_rows: int) -> tuple[Assignment, Assignment, Board]:
        """Original work row (iter 0) + *n_fix_rows* fix rows (iter 1..N), and
        a request-changes review pointing at the ORIGINAL row — the exact
        shape the stalled-pipeline sweep hands `process_review_completion`."""
        work = _work_assignment(review_iteration=0)
        review = _review_assignment(review_of="work-abc")
        board = _board_with(work, review)
        for i in range(1, n_fix_rows + 1):
            board.completed.append(_fix_row(f"fix-{i}", i))
        return work, review, board

    @staticmethod
    def _dispatch(review, board, config, tmp_path):
        log_file = tmp_path / "review.log"
        log_file.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\nStill broken.\nEND_REVIEW\n"
        )
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": uuid.uuid4().hex[:12]}
        mock_http.post.return_value.raise_for_status = MagicMock()
        with patch("coord.auto_loop.record_dispatched_assignment"):
            actions = process_review_completion(
                review, board, config,
                log_path=str(log_file), http_client=mock_http,
            )
        return actions, mock_http

    @pytest.mark.parametrize("existing_fix_rows", [0, 1, 2])
    def test_auto_loop_bounce_never_repeats_a_round(
        self, config: Config, tmp_path, existing_fix_rows: int
    ) -> None:
        config.pipeline.max_review_iterations = 10
        _work, review, board = self._chain(existing_fix_rows)
        prior_max = max(
            [a.review_iteration or 0 for a in board.completed if a.type == "work"]
        )

        actions, _ = self._dispatch(review, board, config, tmp_path)

        assert [a.kind for a in actions] == ["fix_dispatched"]
        fix = board.active[0]
        assert fix.review_iteration == prior_max + 1
        assert fix.review_iteration > prior_max

    def test_sweep_path_dispatch_climbs_instead_of_reusing_iteration_1(
        self, config: Config, tmp_path
    ) -> None:
        """vimcode#940's actual regression, through the sweep's own entry point.

        The sweep re-runs `process_review_completion` on a review whose
        `review_of_assignment_id` is the ORIGINAL iteration-0 work row while a
        fix at iteration 1 already exists on the branch. Before #3322 this
        produced iteration 1 *again* and de-escalated back to sonnet.
        """
        from coord.notify import StalledDetection, dispatch_stalled_pipeline_action

        config.pipeline.max_review_iterations = 10
        config.pipeline.auto_dispatch_stalled = True
        work, _review, board = self._chain(1)  # iter 0 work + iter 1 fix

        findings = ReviewFindings(
            verdict="request-changes", body="## Blocking\n- 1. still broken\n"
        )
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "sweep-fix"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        detection = StalledDetection(
            assignment_id=work.assignment_id,
            machine_name="laptop",
            repo_name="api",
            issue_number=1,
            reason="review_request_changes_no_fix",
            detail="review returned request-changes but no fix was dispatched",
        )

        with patch("coord.auto_loop.record_dispatched_assignment"), patch(
            "coord.auto_loop._load_review_findings", return_value=findings
        ), patch("coord.auto_loop.httpx.post", mock_http.post):
            action = dispatch_stalled_pipeline_action(
                detection, work, board, config,
            )

        assert action.kind == "fix_dispatch_attempted", action.detail
        dispatched = [a for a in board.active if a.type == "work"]
        assert len(dispatched) == 1
        fix = dispatched[0]
        assert fix.review_iteration == 2, (
            "the sweep read the counter off the original iteration-0 row and "
            f"re-issued a spent round: got {fix.review_iteration}"
        )
        # ...and the model escalated with it, instead of dropping back to
        # models.default (sonnet) forever.
        assert fix.model == "opus"
        assert fix.issue_title.startswith("[fix-2] ")

    def test_headless_dashboard_fix_shares_the_same_counter(
        self, config: Config
    ) -> None:
        """`coord.review.dispatch_headless_fix` — the phone/dashboard door —
        is the third writer of this counter and must agree with the other two."""
        from coord.review import dispatch_headless_fix

        config.pipeline.max_review_iterations = 10
        work, review, board = self._chain(2)  # iter 0 work + fixes at 1 and 2
        review.review_verdict = "request-changes"

        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "phone-fix"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"), patch(
            "coord.auto_loop._load_review_findings",
            return_value=ReviewFindings(verdict="request-changes", body="nope"),
        ), patch("coord.state.issue_context_block", return_value=""):
            fix = dispatch_headless_fix(
                work, board, config, parent_type="review", http_client=mock_http,
            )

        assert fix is not None
        assert fix.review_iteration == 3
        assert fix.model == "opus"

    def test_three_rounds_in_a_row_produce_1_2_3_and_escalate(
        self, config: Config, tmp_path
    ) -> None:
        """quadraui#951's correct shape, driven end to end: three consecutive
        bounces off the SAME original work row (the sweep's binding) climb
        0 → 1 → 2 → 3 and stay escalated once they leave the base rung."""
        config.pipeline.max_review_iterations = 10
        work = _work_assignment(review_iteration=0)
        review = _review_assignment(review_of="work-abc")
        board = _board_with(work, review)

        seen: list[tuple[int, str | None]] = []
        for _ in range(3):
            actions, _ = self._dispatch(review, board, config, tmp_path)
            assert [a.kind for a in actions] == ["fix_dispatched"], actions
            fix = board.active.pop()
            fix.status = "done"
            board.completed.append(fix)
            seen.append((fix.review_iteration, fix.model))
            # The review row is reused verbatim, still pointing at `work` —
            # exactly what the sweep does on each pass.
            work.review_state = "dispatched"

        assert [it for it, _ in seen] == [1, 2, 3]
        assert [m for _, m in seen] == ["sonnet", "opus", "opus"]

    def test_max_review_iterations_halts_a_chain_that_keeps_failing(
        self, config: Config, tmp_path
    ) -> None:
        """#3322 acceptance: the cap fires through the sweep's binding.

        With `max_review_iterations=3` and fix rows already at 1, 2 and 3, a
        further bounce off the ORIGINAL iteration-0 row used to compute 1 —
        under the cap — and dispatch forever. It must now stop.
        """
        config.pipeline.max_review_iterations = 3
        _work, review, board = self._chain(3)

        with patch("coord.auto_loop._post_max_iterations_notice") as notice:
            actions, mock_http = self._dispatch(review, board, config, tmp_path)

        assert [a.kind for a in actions] == ["max_iterations"]
        assert board.active == [], "no fix may be dispatched past the cap"
        mock_http.post.assert_not_called()
        # The human is told the real number of rounds spent, not the
        # iteration-0 row's counter.
        assert notice.call_args.kwargs["completed_rounds"] == 3

    def test_cap_still_allows_the_final_permitted_round(
        self, config: Config, tmp_path
    ) -> None:
        """One below the cap still dispatches — the guard bounds the chain, it
        doesn't shorten it."""
        config.pipeline.max_review_iterations = 3
        _work, review, board = self._chain(2)

        actions, _ = self._dispatch(review, board, config, tmp_path)

        assert [a.kind for a in actions] == ["fix_dispatched"]
        assert board.active[0].review_iteration == 3


class TestFixRoundTitle:
    """#3323: `fix_round_title` replaces the previous round's `[fix-N] ` /
    `[conflict-fix] ` marker instead of stacking another one in front of it."""

    def test_first_round_just_prepends(self) -> None:
        assert fix_round_title("macOS never emits WindowClose", 1) == (
            "[fix-1] macOS never emits WindowClose"
        )

    def test_second_round_replaces_the_first_marker_instead_of_stacking(self) -> None:
        round1 = fix_round_title("macOS never emits WindowClose", 1)
        round2 = fix_round_title(round1, 2)

        assert round2 == "[fix-2] macOS never emits WindowClose"
        assert "[fix-1]" not in round2

    def test_third_round_leaves_no_residue_of_earlier_rounds(self) -> None:
        title = "macOS never emits UiEvent::WindowClose"
        round1 = fix_round_title(title, 1)
        round2 = fix_round_title(round1, 2)
        round3 = fix_round_title(round2, 3)

        assert round3 == f"[fix-3] {title}"
        assert "[fix-1]" not in round3
        assert "[fix-2]" not in round3

    def test_applying_twice_at_the_same_iteration_is_idempotent(self) -> None:
        title = "macOS never emits WindowClose"
        once = fix_round_title(title, 2)
        twice = fix_round_title(once, 2)
        assert once == twice == "[fix-2] macOS never emits WindowClose"

    def test_strips_a_leading_conflict_fix_marker_too(self) -> None:
        conflict_titled = "[conflict-fix] macOS never emits WindowClose"
        result = fix_round_title(conflict_titled, 1)
        assert result == "[fix-1] macOS never emits WindowClose"

    def test_leaves_a_title_with_no_fix_marker_untouched_but_prepended(self) -> None:
        """`[review]` / `[smoke]` are applied by a DIFFERENT layer, on top of
        this function's output — `fix_round_title` itself is only ever
        called with a work row's own title (never a review/smoke row's), so
        it never sees a leg-type tag to preserve. Confirm a title with no
        `[fix-N]`/`[conflict-fix]` marker at all is left alone besides the
        new prefix — nothing is eaten that shouldn't be."""
        title = "[audit] macOS never emits WindowClose"
        result = fix_round_title(title, 2)
        assert result == "[fix-2] [audit] macOS never emits WindowClose"


class TestDispatchFixTitleDoesNotStack:
    """#3323 acceptance: `_dispatch_fix` (the headless auto-loop bounce) must
    build a round-N title off the PARENT row's title with any earlier
    `[fix-N]` marker stripped — both the outbound wire payload and the board
    record it keeps."""

    def _work(self, issue_title: str, review_iteration: int = 1) -> Assignment:
        return Assignment(
            machine_name="laptop",
            repo_name="api",
            issue_number=5,
            issue_title=issue_title,
            briefing="Original briefing.",
            assignment_id="work-3323",
            status="done",
            branch="issue-5-fix-thing",
            dispatched_at=0.0,
            finished_at=1.0,
            type="work",
            review_iteration=review_iteration,
        )

    def test_round_3_title_has_no_residue_of_rounds_1_and_2(self) -> None:
        cfg = _two_machine_config()
        # `work` is round 2's completed fix row — exactly what a third
        # review→fix bounce hands `_dispatch_fix`.
        work = self._work("[fix-2] [fix-1] macOS never emits WindowClose", 2)
        board = Board(completed=[work])
        mock_http = MagicMock()
        mock_http.post.return_value.json.return_value = {"id": "fix-round-3"}
        mock_http.post.return_value.raise_for_status = MagicMock()

        with patch("coord.auto_loop.record_dispatched_assignment"):
            result = _dispatch_fix(
                work, "Fix briefing.", board, cfg, iteration=3,
                http_client=mock_http,
                status_fetcher=_reachable_status_fetcher,
            )

        assert result is not None
        assert result.issue_title == "[fix-3] macOS never emits WindowClose"
        # The wire payload sent to the agent must match the board record.
        wire_title = mock_http.post.call_args.kwargs["json"]["issue_title"]
        assert wire_title == "[fix-3] macOS never emits WindowClose"
