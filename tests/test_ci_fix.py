"""Tests for #2510: bounded auto-fix dispatch for a CONFIRMED CI checks_failed
merge-gate failure, plus HUMAN_REQUIRED escalation once the retry cap is
spent.

Covers:
- Briefing assembly
- Dispatcher integration with the board (reuses coord.auto_loop._dispatch_fix)
- Retry cap / active-fix-in-flight guards
- The CLI's `_dispatch_ci_fixes` classification wrapper (dispatch vs
  HUMAN_REQUIRED escalation)
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from coord.ci_fix import (
    MAX_CI_FIX_DISPATCHES,
    MAX_CI_FIX_NOOP_STREAK,
    CI_FIX_TITLE_PREFIX,
    CI_MECHANIC_TITLE_PREFIX,
    SEALED_STUCK_MARKER,
    build_ci_fix_briefing,
    dispatch_ci_fix,
    dispatch_was_noop,
    refund_noop_ci_fix,
    sealed_stuck_from_last_fix,
    sealed_stuck_paths_in_text,
    triage_ci_failure,
)
from coord.ci_github import _extract_relevant_log_lines
from coord.ci_store import CheckRun, CIFailureDetail, JobRun, JobStep
from coord.config import Config, ReviewsConfig
from coord.merge_queue import HUMAN_REQUIRED, PENDING, MergeEvent, QueuedMerge
from coord.models import Assignment, Board, Machine, Repo


# ── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture
def repo() -> Repo:
    return Repo(name="api", github="acme/api", default_branch="main", test_command="pytest")


@pytest.fixture
def two_machine_config(repo: Repo) -> Config:
    return Config(
        repos=[repo],
        machines=[
            Machine(
                name="laptop", host="laptop.tail",
                repos=["api"], repo_paths={"api": "/work/api"},
            ),
            Machine(
                name="server", host="server.tail",
                repos=["api"], repo_paths={"api": "/srv/api"},
            ),
        ],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=False),
    )


@pytest.fixture(autouse=True)
def _machines_always_reachable(monkeypatch: pytest.MonkeyPatch):
    """#3208: `dispatch_ci_fix` → `coord.auto_loop._dispatch_fix` now probes
    reachability (`coord.dispatch.select_fix_machine`, via `coord.network.
    fetch_status`) before picking a machine. This module's `laptop.tail`/
    `server.tail` hosts don't actually resolve — default them to reachable
    so these tests keep exercising CI-fix dispatch, not machine selection."""
    from coord.network import StatusResult

    monkeypatch.setattr(
        "coord.network.fetch_status",
        lambda machine, timeout=3.0: StatusResult(data={}),
    )


def _entry(*, error: str | None = "checks failed: acceptance (failure)") -> QueuedMerge:
    return QueuedMerge(
        assignment_id="w1",
        repo_name="api",
        repo_github="acme/api",
        branch="issue-1-fix",
        target_branch="main",
        issue_number=1,
        issue_title="Fix the thing",
        state=PENDING,
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        error=error,
    )


def _work_assignment(*, aid: str = "w1", status: str = "done") -> Assignment:
    return Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1,
        issue_title="Fix the thing",
        assignment_id=aid,
        status=status,
        type="work",
        branch="issue-1-fix",
        files_allowed=["src/foo.py"],
        files_forbidden=["docs/**"],
        dispatched_at=10.0,
    )


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


class _FakeHTTPClient:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.calls: list[tuple[str, dict]] = []

    def post(self, url: str, *, json: dict, timeout: float) -> _FakeHTTPResponse:
        self.calls.append((url, json))
        return _FakeHTTPResponse(self._payload)


# ── Briefing ─────────────────────────────────────────────────────────────────


class TestBuildBriefing:
    def test_contains_check_summary_and_issue(self) -> None:
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="acceptance (failure)", attempt=1,
        )
        assert "acceptance (failure)" in briefing
        assert "#1" in briefing
        assert "Fix the thing" in briefing
        assert "issue-1-fix" in briefing

    def test_includes_attempt_count(self) -> None:
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=2,
        )
        assert f"2/{MAX_CI_FIX_DISPATCHES}" in briefing

    def test_denies_gh_and_workflow_gaming(self) -> None:
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1,
        )
        assert "gh" in briefing
        assert "workflow config" in briefing

    def test_no_detail_is_byte_identical_to_pre_3114(self) -> None:
        """`detail=None` (the default) must not change the briefing at all —
        every pre-#3114 caller (and every un-updated call site) keeps
        getting exactly what it always got."""
        without_kw = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1,
        )
        with_explicit_none = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, detail=None,
        )
        assert without_kw == with_explicit_none


class TestBuildBriefingMergesBaseFirst:
    """GitHub Actions CI builds the PR's merge ref (this branch plus the
    current base), never the branch alone — the briefing must instruct the
    worker to reproduce exactly that tree before doing anything else, via a
    REBASE rather than a merge so the branch never picks up a merge commit
    that would knock it off GitHub's rebase-merge path."""

    def test_instructs_rebasing_onto_the_target_branch_first(self) -> None:
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1,
        )
        assert "git fetch origin && git rebase origin/main" in briefing
        assert "merge ref" in briefing
        assert "git merge" not in briefing

    def test_uses_this_entrys_own_target_branch(self) -> None:
        entry = _entry()
        entry.target_branch = "develop"
        briefing = build_ci_fix_briefing(
            entry=entry, checks_summary="x", attempt=1,
        )
        assert "origin/develop" in briefing
        assert "origin/main" not in briefing


class TestBuildBriefingSealedPathGuard:
    """#3882: a merged-tree failure confined to a sealed acceptance-oracle
    path must not be attempted by a plain ci-fix worker — the briefing
    tells it to stop with `STUCK:` instead, which the escalation path
    turns into a needs-a-design-decision page."""

    def test_no_sealed_paths_adds_no_stuck_guard(self) -> None:
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1,
        )
        assert "STUCK:" not in briefing

    def test_sealed_paths_adds_explicit_stuck_instruction(self) -> None:
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1,
            sealed_paths=["tests/acceptance/"],
        )
        assert "STUCK:" in briefing
        assert "tests/acceptance/" in briefing
        assert "do NOT attempt a fix" in briefing

    def test_sealed_paths_demands_the_exact_parseable_marker(self) -> None:
        """#3900: the briefing must ask for the SAME marker form
        `sealed_stuck_paths_in_text` parses back out — a prose "name the
        sealed file(s)" ask (pre-#3900) left nothing for the coordinator to
        read back after the leg finishes."""
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1,
            sealed_paths=["tests/acceptance/"],
        )
        assert SEALED_STUCK_MARKER in briefing
        assert f"{SEALED_STUCK_MARKER}tests/acceptance/test_x.py" in briefing

    def test_no_sealed_paths_kwarg_is_byte_identical_to_empty_default(self) -> None:
        without_kw = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1,
        )
        with_empty = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, sealed_paths=(),
        )
        assert without_kw == with_empty


class TestBuildBriefingWithDetail:
    """#3114: a fixture failed-run's `CIFailureDetail` — job name, failing
    step, and a bounded log excerpt — must show up in the built briefing,
    not just the one-line `checks_summary` rollup."""

    def test_names_failing_job_step_and_carries_log_excerpt(self) -> None:
        detail = CIFailureDetail(
            check_name="Test (Linux, headless)",
            job_name="Test (Linux, headless)",
            step_name="Run tests",
            log_excerpt=(
                "running suite...\n"
                "FAIL: test_i_0_ctrl_d_keys_off_last_keystroke\n"
                "AssertionError: expected buffer flush, got no-op"
            ),
            run_url="https://github.com/acme/api/actions/runs/999",
        )
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="checks failed: Test (Linux, headless) (failure)",
            attempt=1, detail=detail,
        )
        assert "Test (Linux, headless)" in briefing
        assert "Run tests" in briefing
        assert "https://github.com/acme/api/actions/runs/999" in briefing
        assert "test_i_0_ctrl_d_keys_off_last_keystroke" in briefing

    def test_truncation_is_visible_in_the_text(self) -> None:
        detail = CIFailureDetail(
            check_name="Test (Linux, headless)",
            job_name="Test (Linux, headless)",
            step_name="Run tests",
            log_excerpt="...tail of a much longer log...",
            run_url="https://github.com/acme/api/actions/runs/999",
            truncated=True,
        )
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, detail=detail,
        )
        assert "truncated" in briefing.lower()

    def test_no_truncation_marker_when_not_truncated(self) -> None:
        detail = CIFailureDetail(
            check_name="lint", job_name="lint", step_name="Run lint",
            log_excerpt="all fine, just short",
            run_url="https://github.com/acme/api/actions/runs/1",
            truncated=False,
        )
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, detail=detail,
        )
        assert "truncated" not in briefing.lower()

    def test_no_diagnostics_matched_renders_explicit_note_not_empty_excerpt(self) -> None:
        """#3245 acceptance: a log with no matching diagnostics must say so
        explicitly in the briefing, rather than silently omitting the
        excerpt or (worse) rendering an empty, misleadingly-substantive-
        looking "Log excerpt" code block."""
        detail = CIFailureDetail(
            check_name="lint", job_name="lint", step_name="Run lint",
            log_excerpt="",
            run_url="https://github.com/acme/api/actions/runs/1",
            truncated=False,
            no_diagnostics_matched=True,
        )
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, detail=detail,
        )
        assert "no diagnostic lines matched" in briefing.lower()
        assert "https://github.com/acme/api/actions/runs/1" in briefing
        assert "```" not in briefing

    def test_no_diagnostics_matched_without_run_url_still_notes_it(self) -> None:
        detail = CIFailureDetail(
            check_name="lint", job_name="lint", step_name="Run lint",
            log_excerpt="", run_url="", truncated=False,
            no_diagnostics_matched=True,
        )
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, detail=detail,
        )
        assert "no diagnostic lines matched" in briefing.lower()


class TestBuildBriefingWithDetails:
    """#4566: the multi-check roster names EVERY currently-failing check,
    each with the exact command its failing step ran — not just whichever
    one check the single-``detail`` path happened to pick (quadraui#4120's
    own shape: ``cargo package`` and ``readme_truth.rs`` both red at once,
    and the fix leg never ran either command CI actually failed on)."""

    def test_no_details_is_byte_identical_to_pre_4566(self) -> None:
        detail = CIFailureDetail(
            check_name="lint", job_name="lint", step_name="Run lint",
            log_excerpt="boom", run_url="https://github.com/acme/api/actions/runs/1",
        )
        with_empty = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, detail=detail, details=(),
        )
        without_param = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, detail=detail,
        )
        assert with_empty == without_param

    def test_two_failing_checks_both_named_each_with_own_command(self) -> None:
        from coord.ci_github import CIFailureCheckDetail

        details = [
            CIFailureCheckDetail(
                check_name="cargo package (build verification)",
                job_name="cargo package (build verification)",
                step_name="Run cargo package",
                run_url="https://github.com/acme/api/actions/runs/111",
                command="RUSTFLAGS=-D warnings cargo package",
            ),
            CIFailureCheckDetail(
                check_name="readme_truth.rs (version-string guard)",
                job_name="readme_truth.rs (version-string guard)",
                step_name="Run readme_truth test",
                run_url="https://github.com/acme/api/actions/runs/222",
                command="cargo test -p quadraui --test readme_truth",
            ),
        ]
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="checks failed: a, b", attempt=1,
            details=details,
        )
        assert "cargo package (build verification)" in briefing
        assert "readme_truth.rs (version-string guard)" in briefing
        assert "RUSTFLAGS=-D warnings cargo package" in briefing
        assert "cargo test -p quadraui --test readme_truth" in briefing
        assert "2 checks failing" in briefing
        # #4566 acceptance: the worker is told to run each listed command.
        assert "Run EVERY command listed" in briefing

    def test_command_unavailable_reason_rendered_explicitly(self) -> None:
        """#4566 acceptance: a check whose command couldn't be read says so
        in the briefing rather than leaving the gap silent."""
        from coord.ci_github import CIFailureCheckDetail

        details = [
            CIFailureCheckDetail(
                check_name="lint", job_name="lint", step_name="Run lint",
                command_unavailable_reason="no matching ##[group] header in the fetched log",
            ),
        ]
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, details=details,
        )
        assert "Command unavailable" in briefing
        assert "no matching ##[group] header" in briefing

    def test_details_supersedes_single_detail(self) -> None:
        """When both *detail* and *details* are given, the multi-check
        section renders — never both sections stacked."""
        from coord.ci_github import CIFailureCheckDetail

        detail = CIFailureDetail(check_name="old-single-check", job_name="old-single-check")
        details = [CIFailureCheckDetail(check_name="new-multi-check", job_name="new-multi-check")]
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, detail=detail, details=details,
        )
        assert "new-multi-check" in briefing
        assert "old-single-check" not in briefing

    def test_total_briefing_size_stays_bounded_with_many_failing_checks(self) -> None:
        """#4566 acceptance: rendering many failing checks must not blow
        past a reasonable multiple of the existing single-check budget."""
        from coord.ci_github import CI_FIX_LOG_MAX_BYTES, CIFailureCheckDetail

        n = 12
        details = [
            CIFailureCheckDetail(
                check_name=f"check-{i}", job_name=f"check-{i}",
                step_name=f"Run step {i}",
                log_excerpt="##[error]failure\n" * 50,
            )
            for i in range(n)
        ]
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, details=details,
        )
        # Generous bound: comfortably below "N times the single-check
        # budget", which is what an un-divided per-check excerpt budget
        # would have produced.
        assert len(briefing.encode("utf-8")) < n * CI_FIX_LOG_MAX_BYTES // 2


class TestBuildBriefingWithIssueBody:
    """#3456: the CI-fix briefing must carry the issue body — the only way
    an operator's diagnosis (recorded on the issue after reading the real
    CI logs by hand) ever reaches a ci-fix worker, since workers can't run
    `gh` themselves to read it any other way."""

    def test_no_issue_body_is_byte_identical_to_pre_3456(self) -> None:
        """`issue_body=None` (the default) must not change the briefing at
        all — every pre-#3456 caller (and every un-updated call site) keeps
        getting exactly what it always got."""
        without_kw = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1,
        )
        with_explicit_none = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, issue_body=None,
        )
        assert without_kw == with_explicit_none

    def test_blank_issue_body_adds_no_section(self) -> None:
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, issue_body="   ",
        )
        assert "## Issue body" not in briefing

    def test_issue_body_appears_in_briefing(self) -> None:
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1,
            issue_body="## Root cause\n\nDirectWrite word-wrap/clip bug in "
            "dialog.rs — see panic at dialog.rs:236:9.",
        )
        assert "## Issue body" in briefing
        assert "DirectWrite word-wrap/clip bug" in briefing
        assert "dialog.rs:236:9" in briefing

    def test_long_issue_body_is_truncated_keeping_the_tail(self) -> None:
        """Operator diagnosis is appended to the BOTTOM of the issue body
        after the original description — truncation must keep the tail so
        that diagnosis survives, even if the (often title-redundant)
        original description at the top gets cut."""
        from coord.ci_fix import ISSUE_BODY_MAX_CHARS

        original = "x" * (ISSUE_BODY_MAX_CHARS + 500)
        diagnosis = "\n\n## Root cause\n\nThe actual bug is a DirectWrite clip issue."
        body = original + diagnosis

        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, issue_body=body,
        )
        assert "The actual bug is a DirectWrite clip issue." in briefing
        assert "truncated" in briefing.lower()

    def test_short_issue_body_is_not_marked_truncated(self) -> None:
        briefing = build_ci_fix_briefing(
            entry=_entry(), checks_summary="x", attempt=1, issue_body="short body",
        )
        assert "## Issue body" in briefing
        assert "truncated to the last" not in briefing.lower()


class TestDispatchCiFixFetchesIssueBody:
    """#3456: `dispatch_ci_fix` fetches the issue body itself (best-effort)
    and threads it into the briefing — a worker has no other path to an
    operator's diagnosis recorded on the issue."""

    def test_fetched_issue_body_lands_in_the_dispatched_briefing(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        client = _FakeHTTPClient({"id": "ci-fix-body"})

        with patch(
            "coord.ci_fix.github_ops.get_issue",
            return_value={"body": "## Root cause\n\nDirectWrite clip bug."},
        ) as get_issue:
            dispatch_ci_fix(
                _entry(), board, two_machine_config,
                checks_summary="acceptance (failure)", http_client=client,
            )

        get_issue.assert_called_once_with("acme/api", 1)
        _, payload = client.calls[0]
        assert "DirectWrite clip bug" in payload["briefing"]

    def test_issue_fetch_failure_is_fail_soft(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A failed issue-body fetch (rate-limited, `gh` unreachable, ...)
        must never block the dispatch — same posture as the #3114 detail
        fetch."""
        board = Board()
        board.completed.append(_work_assignment())
        client = _FakeHTTPClient({"id": "ci-fix-body-fail"})

        with patch(
            "coord.ci_fix.github_ops.get_issue",
            side_effect=RuntimeError("gh throttled"),
        ):
            result = dispatch_ci_fix(
                _entry(), board, two_machine_config,
                checks_summary="acceptance (failure)", http_client=client,
            )

        assert result is not None
        _, payload = client.calls[0]
        assert "## Issue body" not in payload["briefing"]


class TestDispatchCiFixThreadsSealedPaths:
    """#3882: `dispatch_ci_fix` must thread *entry*'s own repo's sealed
    acceptance-oracle paths (`config.acceptance.sealed_paths`) into the
    briefing, so a worker whose merged-tree reproduction fails only there
    knows to stop rather than attempt a fix `coord/review.py`'s mandatory
    tamper rule would reject anyway."""

    def test_sealed_paths_from_config_reach_the_briefing(
        self, repo: Repo, coord_db,
    ) -> None:
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        config = Config(
            repos=[repo],
            machines=[Machine(
                name="laptop", host="laptop.tail",
                repos=["api"], repo_paths={"api": "/work/api"},
            )],
            acceptance=AcceptanceConfig(
                drivers={"api": AcceptanceDriverConfig(kind="cli-pytest")},
            ),
        )
        board = Board()
        board.completed.append(_work_assignment())
        client = _FakeHTTPClient({"id": "ci-fix-sealed"})

        result = dispatch_ci_fix(_entry(), board, config, http_client=client)

        assert result is not None
        _, payload = client.calls[0]
        assert "STUCK:" in payload["briefing"]
        assert "tests/acceptance/" in payload["briefing"]

    def test_no_acceptance_driver_adds_no_stuck_guard(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        client = _FakeHTTPClient({"id": "ci-fix-no-sealed"})

        dispatch_ci_fix(_entry(), board, two_machine_config, http_client=client)

        _, payload = client.calls[0]
        assert "STUCK:" not in payload["briefing"]


# ── #3011: no-op leg detection/refund ────────────────────────────────────────


class TestDispatchWasNoop:
    def test_false_when_no_prior_dispatch(self) -> None:
        entry = _entry()
        entry.ci_fix_head_sha = ""
        entry.branch_head_sha = "abc123"
        assert dispatch_was_noop(entry) is False

    def test_false_when_current_sha_unknown(self) -> None:
        entry = _entry()
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = None
        assert dispatch_was_noop(entry) is False

    def test_false_when_branch_moved(self) -> None:
        entry = _entry()
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "def456"
        assert dispatch_was_noop(entry) is False

    def test_true_when_branch_unchanged(self) -> None:
        entry = _entry()
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"
        assert dispatch_was_noop(entry) is True


class TestRefundNoopCiFix:
    def test_decrements_dispatches_and_clears_sha(self) -> None:
        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"

        refund_noop_ci_fix(entry)

        assert entry.ci_fix_dispatches == 0
        assert entry.ci_fix_head_sha == ""
        assert entry.ci_fix_noop_streak == 1

    def test_does_not_go_below_zero(self) -> None:
        entry = _entry()
        entry.ci_fix_dispatches = 0
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"

        refund_noop_ci_fix(entry)

        assert entry.ci_fix_dispatches == 0

    def test_accumulates_streak_across_calls(self) -> None:
        entry = _entry()
        entry.ci_fix_dispatches = 2
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"

        refund_noop_ci_fix(entry)
        entry.ci_fix_head_sha = "abc123"  # a fresh dispatch would re-snapshot
        refund_noop_ci_fix(entry)

        assert entry.ci_fix_noop_streak == 2


class TestSealedStuckPathsInText:
    """#3900: parsing the `coord:sealed=<path>[,<path>]` marker out of a
    finished ci-fix leg's transcript — the exact form `build_ci_fix_briefing`
    now asks for."""

    def test_none_when_no_marker(self) -> None:
        assert sealed_stuck_paths_in_text("STATUS: rebased, running tests") is None

    def test_none_for_empty_or_none_text(self) -> None:
        assert sealed_stuck_paths_in_text("") is None
        assert sealed_stuck_paths_in_text(None) is None

    def test_single_path(self) -> None:
        text = (
            "STATUS: reproduced the failure\n"
            f"STUCK: {SEALED_STUCK_MARKER}tests/acceptance/test_x.py — "
            "confined to a sealed path"
        )
        assert sealed_stuck_paths_in_text(text) == ("tests/acceptance/test_x.py",)

    def test_multiple_comma_separated_paths(self) -> None:
        text = (
            f"STUCK: {SEALED_STUCK_MARKER}tests/acceptance/a.py,"
            "tests/acceptance/b.py — both confined"
        )
        assert sealed_stuck_paths_in_text(text) == (
            "tests/acceptance/a.py", "tests/acceptance/b.py",
        )

    def test_non_sealed_stuck_line_is_not_matched(self) -> None:
        """Regression guard: an ordinary `STUCK:` with no sealed marker
        must not be mistaken for a sealed-confined verdict."""
        text = "STUCK: hit a flaky network timeout fetching dependencies"
        assert sealed_stuck_paths_in_text(text) is None

    def test_decodes_stream_json_log(self) -> None:
        import json

        event = {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"STUCK: {SEALED_STUCK_MARKER}"
                            "tests/acceptance/test_x.py — confined"
                        ),
                    },
                ],
            },
        }
        raw = json.dumps(event) + "\n"
        assert sealed_stuck_paths_in_text(raw) == ("tests/acceptance/test_x.py",)


class TestSealedStuckFromLastFix:
    """#3900: `sealed_stuck_from_last_fix` finds the chain's latest
    ci-fix leg and reads its transcript for the sealed verdict."""

    def test_none_when_no_ci_fix_leg_in_chain(
        self, two_machine_config: Config,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        assert sealed_stuck_from_last_fix(entry, board, two_machine_config) is None

    def test_finds_latest_ci_fix_leg_and_reads_its_verdict(
        self, two_machine_config: Config,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        board.completed.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1,
            issue_title="[ci-fix] Fix the thing",
            assignment_id="ci-fix-1", status="done",
            type="work", review_of_assignment_id="w1", branch="issue-1-fix",
            dispatched_at=20.0,
        ))
        entry = _entry()

        with patch(
            "coord.ci_fix.detect_sealed_stuck",
            return_value=("tests/acceptance/test_x.py",),
        ) as detect:
            result = sealed_stuck_from_last_fix(entry, board, two_machine_config)

        assert result == ("tests/acceptance/test_x.py",)
        detect.assert_called_once()
        assert detect.call_args.kwargs["assignment_id"] == "ci-fix-1"
        assert detect.call_args.kwargs["host"] == "server.tail"

    def test_picks_the_most_recent_of_several_ci_fix_legs(
        self, two_machine_config: Config,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        board.completed.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title="[ci-fix] Fix the thing",
            assignment_id="ci-fix-1", status="done",
            type="work", review_of_assignment_id="w1", branch="issue-1-fix",
            dispatched_at=10.0,
        ))
        board.completed.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1,
            issue_title="[ci-fix] Fix the thing",
            assignment_id="ci-fix-2", status="done",
            type="work", review_of_assignment_id="w1", branch="issue-1-fix",
            dispatched_at=30.0,
        ))
        entry = _entry()

        with patch(
            "coord.ci_fix.detect_sealed_stuck", return_value=None,
        ) as detect:
            sealed_stuck_from_last_fix(entry, board, two_machine_config)

        assert detect.call_args.kwargs["assignment_id"] == "ci-fix-2"

    def test_none_when_detect_sealed_stuck_finds_no_marker(
        self, two_machine_config: Config,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        board.completed.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1,
            issue_title="[ci-fix] Fix the thing",
            assignment_id="ci-fix-1", status="done",
            type="work", review_of_assignment_id="w1", branch="issue-1-fix",
            dispatched_at=20.0,
        ))
        entry = _entry()

        with patch("coord.ci_fix.detect_sealed_stuck", return_value=None):
            result = sealed_stuck_from_last_fix(entry, board, two_machine_config)

        assert result is None


# ── Dispatch ────────────────────────────────────────────────────────────────


class TestDispatchCiFix:
    def test_appends_to_board_and_sends_payload(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        client = _FakeHTTPClient({"id": "ci-fix-1"})

        result = dispatch_ci_fix(
            _entry(), board, two_machine_config,
            checks_summary="acceptance (failure)", http_client=client,
        )

        assert result is not None
        assert result.type == "work"
        assert result.branch == "issue-1-fix"
        assert result.review_of_assignment_id == "w1"
        assert result.issue_title.startswith(CI_FIX_TITLE_PREFIX)
        assert result in board.active

        assert len(client.calls) == 1
        _, payload = client.calls[0]
        assert payload["target_branch"] == "issue-1-fix"
        assert "acceptance (failure)" in payload["briefing"]

    def test_increments_ci_fix_dispatches_on_success(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        assert entry.ci_fix_dispatches == 0

        dispatch_ci_fix(
            entry, board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "ci-fix-2"}),
        )

        assert entry.ci_fix_dispatches == 1

    def test_snapshots_branch_head_sha_on_success(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#3011: a successful dispatch snapshots the branch HEAD it saw so
        a later tick can tell whether THIS leg moved the branch."""
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.branch_head_sha = "abc123"

        dispatch_ci_fix(
            entry, board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "ci-fix-snap"}),
        )

        assert entry.ci_fix_head_sha == "abc123"

    def test_real_progress_resets_noop_streak(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#3011: if the branch moved past the sha a prior dispatch
        snapshotted, that prior leg was a genuine attempt — any no-op
        streak it left behind must not linger into this fresh dispatch."""
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.ci_fix_head_sha = "abc123"  # snapshot from a prior dispatch
        entry.ci_fix_noop_streak = 1  # e.g. an earlier, unrelated no-op
        entry.branch_head_sha = "def456"  # branch has since moved

        dispatch_ci_fix(
            entry, board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "ci-fix-progress"}),
        )

        assert entry.ci_fix_noop_streak == 0
        assert entry.ci_fix_head_sha == "def456"

    def test_falls_back_to_entry_error_when_no_summary_given(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        client = _FakeHTTPClient({"id": "ci-fix-3"})

        dispatch_ci_fix(_entry(), board, two_machine_config, http_client=client)

        _, payload = client.calls[0]
        assert "checks failed: acceptance (failure)" in payload["briefing"]

    def test_returns_none_when_work_assignment_not_found(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        result = dispatch_ci_fix(
            _entry(), Board(), two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
        )
        assert result is None

    def test_returns_none_when_retry_cap_spent(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.ci_fix_dispatches = MAX_CI_FIX_DISPATCHES

        result = dispatch_ci_fix(
            entry, board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
        )
        assert result is None
        assert entry.ci_fix_dispatches == MAX_CI_FIX_DISPATCHES

    def test_returns_none_when_a_fix_is_already_in_flight(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        board.active.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prior-fix", status="running",
            type="work", review_of_assignment_id="w1",
        ))
        result = dispatch_ci_fix(
            _entry(), board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
        )
        assert result is None

    def test_returns_none_when_http_fails(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        import httpx

        class _Failing:
            def post(self, url, *, json, timeout):
                raise httpx.ConnectError("offline")

        board = Board()
        board.completed.append(_work_assignment())
        result = dispatch_ci_fix(
            _entry(), board, two_machine_config, http_client=_Failing(),
        )
        assert result is None


# ── #4097: triage-first routing for the CI-red edge ──────────────────────────


class TestTriageCiFailureEvidenceReachability:
    """#4262 (quadraui#3200): the failing check/job's own NAME must reach
    the classifier even when ``coord.ci_github._extract_relevant_log_lines``
    filtered the job's log excerpt down to nothing recognisable — a plain
    stdout line from a non-Rust regen/ratchet script carries neither a
    ``##[error]`` annotation nor a rustc/rust-test-harness shape, so the
    excerpt alone is empty, and a classifier fed only that excerpt would
    never even attempt triage."""

    def test_wire_types_check_name_classifies_mechanical_with_empty_excerpt(
        self,
    ) -> None:
        detail = CIFailureDetail(
            check_name="Wire types (generated .pyi / .d.ts) staleness + type-check",
            job_name="wire-types",
            step_name="Run python3 scripts/gen_wire_types.py --check",
            log_excerpt="",
            no_diagnostics_matched=True,
        )
        verdict = triage_ci_failure(detail=detail)
        assert verdict is not None
        assert verdict.bucket == "mechanical"
        assert "generated_stale" in verdict.via

    def test_no_check_job_or_log_text_returns_none(self) -> None:
        detail = CIFailureDetail(
            check_name="", job_name="", step_name="", log_excerpt="",
        )
        assert triage_ci_failure(detail=detail) is None
        assert triage_ci_failure(detail=None) is None


class TestDispatchCiFixTriageMechanical:
    """A CI-red failure whose log is a small, confined clippy/compile-error
    signal routes to the #4094 mechanic leg instead of a full ci-fix
    worker."""

    @pytest.fixture(autouse=True)
    def _triage_enabled(self, two_machine_config: Config) -> None:
        # #4100/#4357: this class exercises the triage-first CI-red
        # route. `api`'s own `board_doctor.triage` now defaults `True`
        # (same as every other repo), but this stays explicit so the
        # class's intent reads on its own regardless of the default.
        two_machine_config.repo("api").board_doctor.triage = True

    def test_clippy_error_routes_to_mechanic_leg(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.branch_head_sha = "sha123"
        detail = CIFailureDetail(
            check_name="lint", job_name="lint", step_name="Run clippy",
            log_excerpt=(
                "error: this loop never actually loops\n"
                "  --> src/foo.rs:10:5\n"
                "   |\n"
                "10 |     loop {\n"
                "   |\n"
                "   = note: `#[deny(clippy::never_loop)]` on by default\n"
            ),
        )
        mechanic_fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title="Fix the thing", assignment_id="mech-1",
            status="pending", type="work", branch="issue-1-fix",
        )

        captured: dict = {}

        def _fake_dispatch(
            repo_name, issue_number, b, cfg, *,
            verdict, branch_sha, cause=None, evidence=(), http_client=None,
        ):
            assert verdict.bucket == "mechanical"
            assert branch_sha == "sha123"
            captured["cause"] = cause
            captured["evidence"] = evidence
            b.active.append(mechanic_fix)
            return True

        with (
            patch("coord.ci_fix.github_ops.get_issue", return_value={"body": ""}),
            patch("coord.ci_fix.github_ops.get_compare_diff", return_value="diff --git a/src/foo.rs"),
            patch("coord.ci_fix.github_ops.diff_file_paths", return_value=["src/foo.rs"]),
            patch(
                "coord.board_doctor_policy.dispatch_mechanic_leg_for_triage",
                side_effect=_fake_dispatch,
            ) as mech_dispatch,
        ):
            result = dispatch_ci_fix(
                entry, board, two_machine_config, detail=detail,
                http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            )

        mech_dispatch.assert_called_once()
        assert result is mechanic_fix
        assert result.issue_title.startswith(CI_MECHANIC_TITLE_PREFIX)
        assert entry.ci_fix_dispatches == 1
        assert entry.ci_fix_head_sha == "sha123"
        # #4097 review: the leg must be briefed with the REAL failure
        # evidence (job/step/log excerpt), not just the generic bucket
        # diagnosis — and must be audited/briefed as a CI-red cause, not
        # the Test-stage one.
        from coord.board_doctor_policy import CAUSE_CI_TRIAGE_MECHANICAL

        assert captured["cause"] == CAUSE_CI_TRIAGE_MECHANICAL
        evidence_text = "\n".join(captured["evidence"])
        assert "Failing job: lint" in evidence_text
        assert "Failing step: Run clippy" in evidence_text
        assert "this loop never actually loops" in evidence_text

    def test_declined_mechanic_leg_falls_back_to_ordinary_ci_fix_worker(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A mechanical verdict whose mechanic-leg dispatch declines (tier
        off, at capacity, already attempted at this SHA, ...) must fall
        straight through to the unconditional worker dispatch — never a
        worse outcome than before #4097."""
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.branch_head_sha = "sha123"
        detail = CIFailureDetail(
            check_name="lint", job_name="lint", step_name="Run clippy",
            log_excerpt=(
                "error: this loop never actually loops\n"
                "  --> src/foo.rs:10:5\n"
                "   = note: `#[deny(clippy::never_loop)]` on by default\n"
            ),
        )
        client = _FakeHTTPClient({"id": "ci-fix-fallback"})

        with (
            patch("coord.ci_fix.github_ops.get_issue", return_value={"body": ""}),
            patch("coord.ci_fix.github_ops.get_compare_diff", return_value="diff --git a/src/foo.rs"),
            patch("coord.ci_fix.github_ops.diff_file_paths", return_value=["src/foo.rs"]),
            patch(
                "coord.board_doctor_policy.dispatch_mechanic_leg_for_triage",
                return_value=False,
            ),
        ):
            result = dispatch_ci_fix(
                entry, board, two_machine_config, detail=detail, http_client=client,
            )

        assert result is not None
        assert result.issue_title.startswith(CI_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert "## Triage diagnosis" in payload["briefing"]


class TestDispatchCiFixCeilingBypass:
    """#4262 (quadraui#3200): once `entry.ci_fix_dispatches` already hit
    `MAX_CI_FIX_DISPATCHES`, a `mechanical` verdict must still reach a
    mechanic leg — the ceiling never gates that route — while a
    `substantive`/no-verdict failure still gets nothing, exactly as the
    ceiling intends."""

    @pytest.fixture(autouse=True)
    def _triage_enabled(self, two_machine_config: Config) -> None:
        two_machine_config.repo("api").board_doctor.triage = True

    def test_mechanical_verdict_bypasses_ceiling_already_spent(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.branch_head_sha = "sha123"
        entry.ci_fix_dispatches = MAX_CI_FIX_DISPATCHES
        detail = CIFailureDetail(
            check_name="Wire types (generated .pyi / .d.ts) staleness + type-check",
            job_name="wire-types", step_name="Run python3 scripts/gen_wire_types.py",
            log_excerpt="generated/types.pyi is out of date\n",
        )
        mechanic_fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title="Fix the thing", assignment_id="mech-ceiling",
            status="pending", type="work", branch="issue-1-fix",
        )

        def _fake_dispatch(
            repo_name, issue_number, b, cfg, *,
            verdict, branch_sha, cause=None, evidence=(), http_client=None,
        ):
            assert verdict.bucket == "mechanical"
            b.active.append(mechanic_fix)
            return True

        with (
            patch("coord.ci_fix.github_ops.get_issue", return_value={"body": ""}),
            patch("coord.ci_fix.github_ops.get_compare_diff", return_value=None),
            patch(
                "coord.board_doctor_policy.dispatch_mechanic_leg_for_triage",
                side_effect=_fake_dispatch,
            ) as mech_dispatch,
        ):
            result = dispatch_ci_fix(
                entry, board, two_machine_config, detail=detail,
                http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            )

        mech_dispatch.assert_called_once()
        assert result is mechanic_fix
        assert result.issue_title.startswith(CI_MECHANIC_TITLE_PREFIX)
        # #4262: a ceiling-bypass mechanic leg spends neither the ceiling
        # counter nor the infra-rerun budget — it is bounded only by its
        # own one-per-SHA budget.
        assert entry.ci_fix_dispatches == MAX_CI_FIX_DISPATCHES

    def test_substantive_failure_at_ceiling_gets_no_dispatch(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.branch_head_sha = "sha123"
        entry.ci_fix_dispatches = MAX_CI_FIX_DISPATCHES
        detail = CIFailureDetail(
            check_name="tests", job_name="tests", step_name="pytest",
            log_excerpt=(
                "FAILED tests/test_widget.py::test_shape - AssertionError: "
                "widget shape is wrong\n"
            ),
        )
        client = _FakeHTTPClient({"id": "would-not-fire"})

        with (
            patch("coord.ci_fix.github_ops.get_issue", return_value={"body": ""}),
            patch("coord.ci_fix.github_ops.get_compare_diff", return_value=None),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value = type(
                "Result", (), {"returncode": 1, "stdout": "", "stderr": "no claude binary"},
            )()
            result = dispatch_ci_fix(
                entry, board, two_machine_config, detail=detail, http_client=client,
            )

        assert result is None
        assert entry.ci_fix_dispatches == MAX_CI_FIX_DISPATCHES
        assert not board.active
        assert not client.calls


class TestDispatchCiFixTriageInfra:
    """A CI-red failure whose log says the runner/infrastructure itself
    failed (not the code) triggers a plain CI rerun instead of a worker."""

    @pytest.fixture(autouse=True)
    def _triage_enabled(self, two_machine_config: Config) -> None:
        # #4100: see TestDispatchCiFixTriageMechanical's own fixture.
        two_machine_config.repo("api").board_doctor.triage = True

    def test_runner_not_acquired_cancellation_routes_to_rerun(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.pr_number = 42
        detail = CIFailureDetail(
            check_name="Test (Linux)", job_name="Test (Linux)", step_name="",
            log_excerpt=(
                "Error: The runner has received a shutdown signal. This "
                "job was canceled because no hosted runner was ever "
                "acquired."
            ),
        )

        rerun_calls: list[tuple[str, int]] = []

        class _FakeCiStore:
            def rerun_for_pr(self, repo: str, number: int) -> bool:
                rerun_calls.append((repo, number))
                return True

        with (
            patch("coord.ci_fix.github_ops.get_issue", return_value={"body": ""}),
            patch("coord.ci_fix.github_ops.get_compare_diff", return_value=None),
            patch("coord.ci_store.build_ci_store", return_value=_FakeCiStore()),
        ):
            result = dispatch_ci_fix(
                entry, board, two_machine_config, detail=detail,
                http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            )

        assert result is None
        assert rerun_calls == [("acme/api", 42)]
        # Budgeted off the SAME counter `coord.merge_queue`'s own #1892
        # remedy spends — never a second, independent rerun budget.
        assert entry.ci_infra_reruns == 1
        assert entry.ci_fix_dispatches == 0
        assert "infra" in (entry.error or "").lower()
        # No worker was ever spawned — the rerun is the whole remedy.
        assert not board.active

    def test_rerun_failing_to_trigger_falls_through_to_ordinary_dispatch(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A rerun that cannot fire (no capability, the call itself
        failing) must fall straight through to the unconditional ci-fix
        worker dispatch — never stranded with no remedy and no worker,
        which would make the retry-cap/HUMAN_REQUIRED escalation
        unreachable."""
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.pr_number = 42
        detail = CIFailureDetail(
            check_name="Test (Linux)", job_name="Test (Linux)", step_name="",
            log_excerpt="Error: The runner has received a shutdown signal.",
        )
        client = _FakeHTTPClient({"id": "ci-fix-infra-fallback"})

        class _FailingCiStore:
            def rerun_for_pr(self, repo: str, number: int) -> bool:
                return False

        with (
            patch("coord.ci_fix.github_ops.get_issue", return_value={"body": ""}),
            patch("coord.ci_fix.github_ops.get_compare_diff", return_value=None),
            patch("coord.ci_store.build_ci_store", return_value=_FailingCiStore()),
        ):
            result = dispatch_ci_fix(
                entry, board, two_machine_config, detail=detail, http_client=client,
            )

        assert result is not None
        assert result.issue_title.startswith(CI_FIX_TITLE_PREFIX)
        assert entry.ci_infra_reruns == 0
        assert entry.ci_fix_dispatches == 1
        _, payload = client.calls[0]
        assert "## Triage diagnosis" in payload["briefing"]

    def test_infra_verdict_with_rerun_budget_already_exhausted_falls_through(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#4097 review: when `entry.ci_infra_reruns` is already at
        `MAX_CI_INFRA_RERUNS` (the budget `coord.merge_queue`'s own #1892
        remedy also spends from), an infra verdict must NOT open a second,
        independent rerun budget — it must fall straight through to the
        ordinary ci-fix worker dispatch exactly like a non-firing rerun
        does."""
        from coord.merge_queue import MAX_CI_INFRA_RERUNS

        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.pr_number = 42
        entry.ci_infra_reruns = MAX_CI_INFRA_RERUNS
        detail = CIFailureDetail(
            check_name="Test (Linux)", job_name="Test (Linux)", step_name="",
            log_excerpt="Error: The runner has received a shutdown signal.",
        )
        client = _FakeHTTPClient({"id": "ci-fix-infra-exhausted"})
        rerun_calls: list[tuple[str, int]] = []

        class _FakeCiStore:
            def rerun_for_pr(self, repo: str, number: int) -> bool:
                rerun_calls.append((repo, number))
                return True

        with (
            patch("coord.ci_fix.github_ops.get_issue", return_value={"body": ""}),
            patch("coord.ci_fix.github_ops.get_compare_diff", return_value=None),
            patch("coord.ci_store.build_ci_store", return_value=_FakeCiStore()),
        ):
            result = dispatch_ci_fix(
                entry, board, two_machine_config, detail=detail, http_client=client,
            )

        # Budget already exhausted — no rerun attempted at all.
        assert rerun_calls == []
        assert result is not None
        assert result.issue_title.startswith(CI_FIX_TITLE_PREFIX)
        assert entry.ci_infra_reruns == MAX_CI_INFRA_RERUNS
        assert entry.ci_fix_dispatches == 1


class TestDispatchCiFixTriageSubstantive:
    """A CI-red failure the deterministic rules can't resolve falls through
    to the ordinary ci-fix worker, now carrying the triage diagnosis."""

    @pytest.fixture(autouse=True)
    def _triage_enabled(self, two_machine_config: Config) -> None:
        # #4100: see TestDispatchCiFixTriageMechanical's own fixture.
        two_machine_config.repo("api").board_doctor.triage = True

    def test_test_assertion_dispatches_ci_fix_with_diagnosis(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        detail = CIFailureDetail(
            check_name="Test (Linux)", job_name="Test (Linux)", step_name="Run tests",
            log_excerpt=(
                "FAILED tests/test_foo.py::test_bar\n"
                "E   AssertionError: expected 1, got 2\n"
            ),
        )
        client = _FakeHTTPClient({"id": "ci-fix-substantive"})

        with (
            patch("coord.ci_fix.github_ops.get_issue", return_value={"body": ""}),
            patch("coord.ci_fix.github_ops.get_compare_diff", return_value=None),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value = type(
                "Result", (), {"returncode": 1, "stdout": "", "stderr": "no claude binary"},
            )()
            result = dispatch_ci_fix(
                entry, board, two_machine_config, detail=detail, http_client=client,
            )

        assert result is not None
        assert result.issue_title.startswith(CI_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert "## Triage diagnosis" in payload["briefing"]
        assert "model tier call failed" in payload["briefing"]


class TestDispatchCiFixTriageGating:
    """#4100/#4357: `api` explicitly opts OUT of `board_doctor.triage` —
    unlike every class above, no `_triage_enabled` autouse fixture arms it
    — so the triage-first route must never fire at all, even for a log
    that would otherwise classify mechanical."""

    @pytest.fixture(autouse=True)
    def _triage_disabled(self, two_machine_config: Config) -> None:
        two_machine_config.repo("api").board_doctor.triage = False

    def test_triage_opted_out_falls_through_to_ordinary_worker(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        assert two_machine_config.repo("api").board_doctor.triage is False
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.branch_head_sha = "sha123"
        detail = CIFailureDetail(
            check_name="lint", job_name="lint", step_name="Run clippy",
            log_excerpt=(
                "error: this loop never actually loops\n"
                "  --> src/foo.rs:10:5\n"
                "   = note: `#[deny(clippy::never_loop)]` on by default\n"
            ),
        )
        client = _FakeHTTPClient({"id": "ci-fix-no-triage"})

        with (
            patch("coord.ci_fix.github_ops.get_issue", return_value={"body": ""}),
            patch("coord.ci_fix.github_ops.get_compare_diff", return_value="diff --git a/src/foo.rs"),
            patch("coord.ci_fix.github_ops.diff_file_paths", return_value=["src/foo.rs"]),
            patch(
                "coord.board_doctor_policy.dispatch_mechanic_leg_for_triage",
            ) as mech_dispatch,
        ):
            result = dispatch_ci_fix(
                entry, board, two_machine_config, detail=detail, http_client=client,
            )

        # Never even asked the mechanic-leg primitive the question — the
        # classifier itself never ran.
        mech_dispatch.assert_not_called()
        assert result is not None
        assert result.issue_title.startswith(CI_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert "## Triage diagnosis" not in payload["briefing"]

    def test_fleet_kill_switch_overrides_a_repo_opt_in(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A repo that DID opt in still gets nothing once the fleet-wide
        switch is off — #4100's kill switch wins over the per-repo one."""
        two_machine_config.repo("api").board_doctor.triage = True
        two_machine_config.board_doctor.triage = False
        board = Board()
        board.completed.append(_work_assignment())
        entry = _entry()
        entry.branch_head_sha = "sha123"
        detail = CIFailureDetail(
            check_name="lint", job_name="lint", step_name="Run clippy",
            log_excerpt=(
                "error: this loop never actually loops\n"
                "  --> src/foo.rs:10:5\n"
                "   = note: `#[deny(clippy::never_loop)]` on by default\n"
            ),
        )
        client = _FakeHTTPClient({"id": "ci-fix-no-triage-2"})

        with (
            patch("coord.ci_fix.github_ops.get_issue", return_value={"body": ""}),
            patch("coord.ci_fix.github_ops.get_compare_diff", return_value="diff --git a/src/foo.rs"),
            patch("coord.ci_fix.github_ops.diff_file_paths", return_value=["src/foo.rs"]),
            patch(
                "coord.board_doctor_policy.dispatch_mechanic_leg_for_triage",
            ) as mech_dispatch,
        ):
            result = dispatch_ci_fix(
                entry, board, two_machine_config, detail=detail, http_client=client,
            )

        mech_dispatch.assert_not_called()
        assert result is not None
        _, payload = client.calls[0]
        assert "## Triage diagnosis" not in payload["briefing"]


# ── CLI classification wrapper ───────────────────────────────────────────────


class TestDispatchCiFixesWrapper:
    """`coord.commands.merge._dispatch_ci_fixes` — the same classify-and-
    dispatch shape as `_dispatch_conflict_fixes`, for the checks_failed event
    kind instead of conflict."""

    def _checks_failed_event(self, entry: QueuedMerge) -> MergeEvent:
        return MergeEvent(entry, "checks_failed", entry.error or "")

    def test_ignores_non_checks_failed_events(self) -> None:
        from coord.commands import merge as merge_cmd

        entry = _entry()
        events = [MergeEvent(entry, "checks_pending", "waiting")]
        with patch("coord.ci_fix.dispatch_ci_fix") as dispatch:
            merge_cmd._dispatch_ci_fixes(events, object(), dry_run=False)
        dispatch.assert_not_called()

    def test_dry_run_never_dispatches(self) -> None:
        from coord.commands import merge as merge_cmd

        entry = _entry()
        events = [self._checks_failed_event(entry)]
        with patch("coord.ci_fix.dispatch_ci_fix") as dispatch:
            merge_cmd._dispatch_ci_fixes(events, object(), dry_run=True)
        dispatch.assert_not_called()

    def test_successful_dispatch_leaves_entry_pending(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        board.completed.append(_work_assignment())
        save_board(board)

        entry = _entry()
        events = [self._checks_failed_event(entry)]

        with patch(
            "coord.ci_fix.dispatch_ci_fix",
            return_value=_work_assignment(aid="ci-fix-x", status="running"),
        ) as dispatch:
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        dispatch.assert_called_once()
        assert entry.state == PENDING

    def test_retry_cap_hit_escalates_to_human_required(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = MAX_CI_FIX_DISPATCHES
        events = [self._checks_failed_event(entry)]

        with patch("coord.ci_fix.dispatch_ci_fix", return_value=None):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        assert entry.state == HUMAN_REQUIRED
        # #4476 review: the written reason must be recognizable by
        # `coord.merge_queue.is_ci_fix_human_latch` — the one check that
        # keeps `reconcile_conflict_entries` from ever unparking this latch
        # on the strength of a `check_pr_mergeable` probe that says nothing
        # about CI.
        from coord import merge_queue as mq
        assert mq.is_ci_fix_human_latch(entry.error)
        assert entry.last_attempt is not None

    def test_declined_dispatch_under_budget_leaves_entry_pending(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """Budget remains but dispatch declined for another reason (no
        machine, agent unreachable, …) — leave PENDING for the next tick to
        retry, same as a declined conflict-fix dispatch."""
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        events = [self._checks_failed_event(entry)]

        with patch("coord.ci_fix.dispatch_ci_fix", return_value=None):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        assert entry.state == PENDING

    def test_declined_dispatch_under_budget_is_echoed(
        self, two_machine_config: Config, coord_db, capsys,
    ) -> None:
        """#2538: a declined dispatch (including `_dispatch_fix` hitting
        persistent DB-lock contention, which surfaces exactly like any
        other decline — see coord.auto_loop._dispatch_fix) must be visible
        in `coord merge` output, not silently dropped — otherwise an
        operator watching the run has no idea this entry didn't advance."""
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        events = [self._checks_failed_event(entry)]

        with patch("coord.ci_fix.dispatch_ci_fix", return_value=None):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        out = capsys.readouterr().out
        assert "ci-fix not dispatched" in out
        assert f"#{entry.issue_number}" in out


class TestNoopCiFixRefund:
    """#3011: a ci-fix leg that completes with the branch HEAD unchanged
    must be refunded, not counted toward MAX_CI_FIX_DISPATCHES — and must
    not silently walk the entry to HUMAN_REQUIRED on the strength of two
    correct declines."""

    def _checks_failed_event(self, entry: QueuedMerge) -> MergeEvent:
        return MergeEvent(entry, "checks_failed", entry.error or "")

    def test_noop_leg_is_refunded_and_not_dispatched_again(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"  # unchanged since that dispatch
        events = [self._checks_failed_event(entry)]

        with patch("coord.ci_fix.dispatch_ci_fix") as dispatch:
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        dispatch.assert_not_called()
        assert entry.ci_fix_dispatches == 0
        assert entry.ci_fix_noop_streak == 1
        assert entry.ci_fix_head_sha == ""
        assert entry.state == PENDING

    def test_noop_leg_is_echoed(
        self, two_machine_config: Config, coord_db, capsys,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"
        events = [self._checks_failed_event(entry)]

        with patch("coord.ci_fix.dispatch_ci_fix"):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        out = capsys.readouterr().out
        assert "pushed no commit" in out
        assert f"#{entry.issue_number}" in out

    def test_noop_streak_cap_escalates_to_human_required(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """Two CONSECUTIVE no-op legs — the exact coord-portal#164 shape —
        must still reach HUMAN_REQUIRED (a human needs to look), but via
        the noop-streak cap, not by exhausting MAX_CI_FIX_DISPATCHES."""
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_noop_streak = MAX_CI_FIX_NOOP_STREAK - 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"
        events = [self._checks_failed_event(entry)]

        with patch("coord.ci_fix.dispatch_ci_fix") as dispatch:
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        dispatch.assert_not_called()
        assert entry.ci_fix_noop_streak == MAX_CI_FIX_NOOP_STREAK
        assert entry.state == HUMAN_REQUIRED
        # #3011: never spent a real MAX_CI_FIX_DISPATCHES attempt getting
        # here — both legs were correct declines, refunded each time.
        assert entry.ci_fix_dispatches == 0
        # #4476 review: recognizable by `is_ci_fix_human_latch`, same as the
        # retry-cap shape — `reconcile_conflict_entries` must never unpark
        # either on the strength of a mergeability probe alone.
        from coord import merge_queue as mq
        assert mq.is_ci_fix_human_latch(entry.error)
        assert entry.last_attempt is not None

    def test_noop_streak_cap_hit_is_echoed_distinctly_from_retry_cap(
        self, two_machine_config: Config, coord_db, capsys,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_noop_streak = MAX_CI_FIX_NOOP_STREAK - 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"
        events = [self._checks_failed_event(entry)]

        with patch("coord.ci_fix.dispatch_ci_fix"):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        out = capsys.readouterr().out
        assert "not attributable to this branch" in out

    def test_no_prior_dispatch_falls_through_to_normal_flow(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A fresh confirmed failure (no ci-fix dispatched yet for this
        streak) must never be misclassified as a no-op — `ci_fix_head_sha`
        starts empty, so `dispatch_was_noop` is False and the normal
        dispatch path runs exactly as before #3011."""
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        assert entry.ci_fix_head_sha == ""
        events = [self._checks_failed_event(entry)]

        with patch("coord.ci_fix.dispatch_ci_fix", return_value=None) as dispatch:
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        dispatch.assert_called_once()

    def test_active_fix_in_flight_is_not_treated_as_noop(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """The blocking gap from review: a ci-fix leg stays PENDING for its
        WHOLE lifetime, so on the very next tick after dispatch — before the
        worker has had any chance to push — `entry.branch_head_sha` still
        equals `entry.ci_fix_head_sha` exactly like a genuine no-op would.
        `_has_active_fix` must be checked FIRST: while the fix worker is
        still running/pending, this must not be refunded, must not bump the
        noop streak, and must not dispatch a fresh attempt — the entry is
        left untouched for the next tick, same as the generic "already in
        flight" decline in `TestDispatchCiFixesWrapper`.
        """
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        board.completed.append(_work_assignment())
        # The in-flight ci-fix worker itself — chained to the original work
        # assignment via review_of_assignment_id, same linkage
        # `dispatch_ci_fix` records (see `test_returns_none_when_a_fix_is_
        # already_in_flight` in TestDispatchCiFix).
        board.active.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1,
            issue_title="[ci-fix] Fix the thing",
            assignment_id="prior-ci-fix", status="running",
            type="work", review_of_assignment_id="w1",
        ))
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        # The SHA the still-running leg was dispatched at — unchanged, just
        # like the genuine in-flight case, since the worker hasn't pushed
        # yet.
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"
        events = [self._checks_failed_event(entry)]

        with patch("coord.ci_fix.dispatch_ci_fix") as dispatch:
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        dispatch.assert_not_called()
        assert entry.ci_fix_dispatches == 1
        assert entry.ci_fix_noop_streak == 0
        assert entry.ci_fix_head_sha == "abc123"
        assert entry.state == PENDING

    def test_active_fix_in_flight_is_echoed(
        self, two_machine_config: Config, coord_db, capsys,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        board.completed.append(_work_assignment())
        board.active.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1,
            issue_title="[ci-fix] Fix the thing",
            assignment_id="prior-ci-fix", status="running",
            type="work", review_of_assignment_id="w1",
        ))
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"
        events = [self._checks_failed_event(entry)]

        with patch("coord.ci_fix.dispatch_ci_fix"):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        out = capsys.readouterr().out
        assert "already in flight" in out
        assert f"#{entry.issue_number}" in out


class TestSealedConfinedCiFixEscalation:
    """#3900: a ci-fix leg that finished with no new commits AND a
    `coord:sealed=...` verdict on its own `STUCK:` line must be latched
    for a human with a design-decision reason — never refunded/retried
    like an ordinary no-op — and a later `_dispatch_ci_fixes` pass over the
    same (still-failing) entry must dispatch nothing."""

    def _checks_failed_event(self, entry: QueuedMerge) -> MergeEvent:
        return MergeEvent(entry, "checks_failed", entry.error or "")

    def test_sealed_confined_noop_latches_human_required(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"  # unchanged — no commit pushed
        events = [self._checks_failed_event(entry)]

        with (
            patch("coord.ci_fix.dispatch_ci_fix") as dispatch,
            patch(
                "coord.ci_fix.sealed_stuck_from_last_fix",
                return_value=("tests/acceptance/test_x.py",),
            ),
        ):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        dispatch.assert_not_called()
        assert entry.state == HUMAN_REQUIRED
        assert "tests/acceptance/test_x.py" in (entry.error or "")
        assert "design decision" in (entry.error or "")
        # Never refunded/counted toward the noop streak — a sealed verdict
        # is a terminal classification, not a bounded retry signal.
        assert entry.ci_fix_noop_streak == 0
        # #4476 review: recognizable by `is_ci_fix_human_latch` — a sealed
        # latch's own text says retrying can never resolve it, so
        # `reconcile_conflict_entries` must never unpark it on the strength
        # of a mergeability probe that has nothing to do with CI.
        from coord import merge_queue as mq
        assert mq.is_ci_fix_human_latch(entry.error)
        assert entry.last_attempt is not None

    def test_sealed_confined_noop_is_echoed_with_the_file(
        self, two_machine_config: Config, coord_db, capsys,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"
        events = [self._checks_failed_event(entry)]

        with (
            patch("coord.ci_fix.dispatch_ci_fix"),
            patch(
                "coord.ci_fix.sealed_stuck_from_last_fix",
                return_value=("tests/acceptance/test_x.py",),
            ),
        ):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        out = capsys.readouterr().out
        assert "tests/acceptance/test_x.py" in out
        assert "design decision" in out

    def test_second_pass_dispatches_nothing_once_latched(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"
        events = [self._checks_failed_event(entry)]

        with (
            patch("coord.ci_fix.dispatch_ci_fix") as dispatch,
            patch(
                "coord.ci_fix.sealed_stuck_from_last_fix",
                return_value=("tests/acceptance/test_x.py",),
            ),
        ):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        dispatch.assert_not_called()
        assert entry.state == HUMAN_REQUIRED

    def test_non_sealed_noop_keeps_existing_refund_behaviour(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """Regression guard: a plain no-op (no sealed marker found on the
        finished leg's transcript) must still be refunded and retried, not
        latched for a human — today's #3011 behaviour is unchanged."""
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"
        events = [self._checks_failed_event(entry)]

        with (
            patch("coord.ci_fix.dispatch_ci_fix") as dispatch,
            patch(
                "coord.ci_fix.sealed_stuck_from_last_fix",
                return_value=None,
            ),
        ):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        dispatch.assert_not_called()
        assert entry.state == PENDING
        assert entry.ci_fix_noop_streak == 1
        assert entry.ci_fix_dispatches == 0

    def test_sealed_confined_records_drive_escalation(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import get_drive_escalation, save_board

        board = Board()
        save_board(board)

        entry = _entry()
        entry.ci_fix_dispatches = 1
        entry.ci_fix_head_sha = "abc123"
        entry.branch_head_sha = "abc123"
        events = [self._checks_failed_event(entry)]

        with (
            patch("coord.ci_fix.dispatch_ci_fix"),
            patch(
                "coord.ci_fix.sealed_stuck_from_last_fix",
                return_value=("tests/acceptance/test_x.py",),
            ),
        ):
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        escalation = get_drive_escalation(entry.repo_name, entry.issue_number)
        assert escalation is not None
        assert "tests/acceptance/test_x.py" in escalation["reason"]
        assert "design decision" in escalation["reason"]


# ── #3114: structured CI failure detail threaded into the ci-fix briefing ───


class _StubCiStoreForDetail:
    """Minimal duck-typed CiStore stand-in — only the two methods
    `build_ci_failure_detail` actually calls."""

    def __init__(self, checks: list, jobs_by_run: dict) -> None:
        self._checks = checks
        self._jobs_by_run = jobs_by_run

    def list_checks_for_pr(self, repo: str, number: int) -> list:
        return self._checks

    def list_jobs_for_run(self, repo: str, run_id: str) -> list:
        return self._jobs_by_run.get(run_id, [])


def _failed_check(*, name: str = "Test (Linux, headless)", run_id: str = "999") -> CheckRun:
    return CheckRun(
        name=name, status="completed", conclusion="failure",
        url=f"https://github.com/acme/api/actions/runs/{run_id}",
        run_id=run_id, started_at=None, completed_at=None,
    )


class TestDispatchCiFixesWithCiStore:
    """`_dispatch_ci_fixes` fetches `CIFailureDetail` at dispatch time when a
    `ci_store` is given, and passes it straight into `dispatch_ci_fix` —
    the wiring that closes #3114 (a ci-fix worker used to get only the
    one-line `checks_summary`, never the failing job/step/log)."""

    def test_fetches_and_forwards_detail_when_ci_store_given(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        # #3114 review fix: `_dispatch_ci_fixes` now only fetches CI-failure
        # detail once `coord.ci_fix.dispatch_precheck` confirms the entry is
        # otherwise dispatch-eligible — which requires the originating work
        # assignment to actually resolve on the board (see
        # `dispatch_precheck`'s docstring). An empty board made every entry
        # ineligible and this test's fetch assertion below would never fire.
        board.completed.append(_work_assignment())
        save_board(board)
        entry = _entry()
        events = [MergeEvent(entry, "checks_failed", entry.error or "")]
        check = _failed_check()
        job = JobRun(
            name=check.name, conclusion="failure", runner_name="GitHub Actions 1",
            steps=[
                JobStep(name="Set up job", conclusion="success"),
                JobStep(name="Run tests", conclusion="failure"),
            ],
            job_id="456",
        )
        ci_store = _StubCiStoreForDetail(checks=[check], jobs_by_run={"999": [job]})

        # #3245: the log fixture uses a `##[error]` annotation line — the
        # line GitHub Actions itself always appends to a failing step — so
        # this exercises the relevance-based extraction rather than a
        # tail-position cut. Plain unstructured text would no longer
        # survive into `log_excerpt` at all.
        with patch(
            "coord.ci_github.github_ops.get_job_log",
            return_value="line1\n##[error]AssertionError: boom\n",
        ), patch("coord.ci_fix.dispatch_ci_fix") as dispatch:
            merge_cmd._dispatch_ci_fixes(
                events, two_machine_config, ci_store, dry_run=False,
            )

        dispatch.assert_called_once()
        detail = dispatch.call_args.kwargs["detail"]
        assert detail is not None
        assert detail.job_name == check.name
        assert detail.step_name == "Run tests"
        assert "AssertionError: boom" in detail.log_excerpt

    def test_no_ci_store_forwards_detail_none(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        save_board(Board())
        entry = _entry()
        events = [MergeEvent(entry, "checks_failed", entry.error or "")]

        with patch("coord.ci_fix.dispatch_ci_fix") as dispatch:
            merge_cmd._dispatch_ci_fixes(events, two_machine_config, dry_run=False)

        dispatch.assert_called_once()
        assert dispatch.call_args.kwargs["detail"] is None

    def test_detail_fetch_failure_still_dispatches(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#3114 acceptance: a raising fetcher degrades to the plain
        checks_summary briefing (detail=None) rather than blocking dispatch."""
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        # #3114 review fix: the entry must be otherwise dispatch-eligible
        # (see `dispatch_precheck`) for `_dispatch_ci_fixes` to attempt the
        # fetch at all — an empty board would skip the fetch (and this
        # test's whole point) before the patched raising fetcher ever runs.
        board = Board()
        board.completed.append(_work_assignment())
        save_board(board)
        entry = _entry()
        events = [MergeEvent(entry, "checks_failed", entry.error or "")]
        ci_store = _StubCiStoreForDetail(checks=[], jobs_by_run={})

        with patch(
            "coord.ci_github.build_ci_failure_detail",
            side_effect=RuntimeError("gh throttled"),
        ), patch("coord.ci_fix.dispatch_ci_fix") as dispatch:
            merge_cmd._dispatch_ci_fixes(
                events, two_machine_config, ci_store, dry_run=False,
            )

        dispatch.assert_called_once()
        assert dispatch.call_args.kwargs["detail"] is None

    def test_declined_dispatch_with_ci_store_caches_detail_across_ticks(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#3114 review fix: a dispatch declined for a reason unrelated to
        CI (budget remains, but the underlying `dispatch_ci_fix` call
        itself returns None — no capable machine, agent unreachable, the
        #2538 DB-lock-contention case) leaves the entry PENDING for the
        next tick to retry. Before this fix, EVERY such retry re-fetched
        the failing job's log from `gh` — exactly the per-tick GitHub
        probing #2989/#2988 warn against. A second tick against the SAME
        still-failing `branch_head_sha` must reuse the cached detail
        instead of calling `build_ci_failure_detail` (and the `gh api
        .../logs` fetch behind it) again."""
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        board.completed.append(_work_assignment())
        save_board(board)

        entry = _entry()
        entry.branch_head_sha = "deadbeef"  # unchanged across both ticks
        check = _failed_check()
        job = JobRun(
            name=check.name, conclusion="failure", runner_name="GitHub Actions 1",
            steps=[
                JobStep(name="Set up job", conclusion="success"),
                JobStep(name="Run tests", conclusion="failure"),
            ],
            job_id="456",
        )
        ci_store = _StubCiStoreForDetail(checks=[check], jobs_by_run={"999": [job]})

        with patch(
            "coord.ci_github.github_ops.get_job_log",
            return_value="line1\nAssertionError: boom\n",
        ) as get_log, patch(
            "coord.ci_fix.dispatch_ci_fix", return_value=None,
        ) as dispatch:
            # Tick 1: dispatch declines (budget remains — see the module's
            # own `test_declined_dispatch_under_budget_leaves_entry_pending`
            # for the un-enriched twin of this scenario), but the detail
            # fetch runs because the entry is otherwise dispatch-eligible.
            events = [MergeEvent(entry, "checks_failed", entry.error or "")]
            merge_cmd._dispatch_ci_fixes(
                events, two_machine_config, ci_store, dry_run=False,
            )
            assert entry.state == PENDING
            assert get_log.call_count == 1
            first_detail = dispatch.call_args.kwargs["detail"]
            assert first_detail is not None
            assert first_detail.step_name == "Run tests"
            assert entry.ci_fix_detail_sha == "deadbeef"
            assert entry.ci_fix_detail_json is not None

            # Tick 2: same still-failing SHA, dispatch declines again — the
            # fetch must NOT run a second time.
            events = [MergeEvent(entry, "checks_failed", entry.error or "")]
            merge_cmd._dispatch_ci_fixes(
                events, two_machine_config, ci_store, dry_run=False,
            )
            assert get_log.call_count == 1, (
                "a repeat tick against the same still-failing SHA must "
                "reuse the cached detail, not re-fetch the log"
            )
            second_detail = dispatch.call_args.kwargs["detail"]
            assert second_detail == first_detail

    def test_two_failing_checks_forwards_a_roster_and_caches_it(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#4566: `_dispatch_ci_fixes` threads the FULL multi-check roster
        into `dispatch_ci_fix`'s `details=` kwarg — not just one check —
        and caches it across ticks the same way the #3114 single-detail
        cache already did."""
        from coord.commands import merge as merge_cmd
        from coord.state import save_board

        board = Board()
        board.completed.append(_work_assignment())
        save_board(board)

        entry = _entry()
        entry.branch_head_sha = "deadbeef"
        check_a = _failed_check(name="check-a", run_id="111")
        check_b = _failed_check(name="check-b", run_id="222")
        job_a = JobRun(
            name=check_a.name, conclusion="failure", runner_name="r",
            steps=[JobStep(name="Run a", conclusion="failure")], job_id="aaa",
        )
        job_b = JobRun(
            name=check_b.name, conclusion="failure", runner_name="r",
            steps=[JobStep(name="Run b", conclusion="failure")], job_id="bbb",
        )
        ci_store = _StubCiStoreForDetail(
            checks=[check_a, check_b], jobs_by_run={"111": [job_a], "222": [job_b]},
        )

        with patch(
            "coord.ci_github.github_ops.get_job_log", return_value="##[error]boom\n",
        ) as get_log, patch(
            "coord.ci_fix.dispatch_ci_fix", return_value=None,
        ) as dispatch:
            events = [MergeEvent(entry, "checks_failed", entry.error or "")]
            merge_cmd._dispatch_ci_fixes(
                events, two_machine_config, ci_store, dry_run=False,
            )
            first_details = dispatch.call_args.kwargs["details"]
            assert [d.check_name for d in first_details] == [check_a.name, check_b.name]
            assert get_log.call_count == 2

            # Tick 2: same still-failing SHA — reuse the cached roster,
            # never re-fetch either check's log.
            events = [MergeEvent(entry, "checks_failed", entry.error or "")]
            merge_cmd._dispatch_ci_fixes(
                events, two_machine_config, ci_store, dry_run=False,
            )
            assert get_log.call_count == 2, (
                "a repeat tick against the same still-failing SHA must "
                "reuse the cached roster, not re-fetch either check's log"
            )
            second_details = dispatch.call_args.kwargs["details"]
            assert second_details == first_details


# ── #3456: excerpt selection prefers the failing rust test over the ─────────
# ── generic "exit code" wrapper line ─────────────────────────────────────────


class TestExcerptPrefersFailingRustTestOverExitCode:
    """quadraui#1077: both ci-fix legs were briefed with nothing but
    `##[error]Process completed with exit code 1.` — the least useful line
    in the log — instead of the failing test name and panic message
    (`panicked at ... dialog.rs:236:9: tinted button label should paint
    ...`). `_extract_relevant_log_lines` must prefer the rust test-harness
    failure lines over that generic wrapper."""

    def test_exit_code_line_alone_is_not_matched(self) -> None:
        """The generic wrapper line carries no diagnostic value on its
        own — it must not be treated as a match at all (#3456), so the
        caller renders the explicit "no diagnostics matched" note instead
        of a briefing that looks substantive but says nothing."""
        text = (
            "running tests...\n"
            "##[error]Process completed with exit code 1.\n"
        )
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is False
        assert excerpt == ""

    def test_panic_and_test_result_preferred_over_exit_code(self) -> None:
        text = "\n".join([
            "running 42 tests",
            "---- dialog::tests::tinted_button_label_paints stdout ----",
            "thread 'main' panicked at dialog.rs:236:9:",
            "tinted button label should paint with the theme's accent color",
            "",
            "failures:",
            "    dialog::tests::tinted_button_label_paints",
            "",
            "test result: FAILED. 41 passed; 1 failed; 0 ignored",
            "##[error]Process completed with exit code 1.",
        ])
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is True
        assert "panicked at dialog.rs:236:9" in excerpt
        assert "tinted button label should paint" in excerpt
        assert "test result: FAILED" in excerpt
        assert "Process completed with exit code" not in excerpt

    def test_bare_panic_line_without_test_harness_header_still_matches(self) -> None:
        text = (
            "starting up...\n"
            "thread 'main' panicked at src/main.rs:10:5:\n"
            "index out of bounds\n"
            "##[error]Process completed with exit code 101.\n"
        )
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is True
        assert "panicked at src/main.rs:10:5" in excerpt
        assert "Process completed with exit code" not in excerpt

    def test_real_error_annotation_still_takes_priority(self) -> None:
        """A genuinely diagnostic `##[error]` line (not the generic exit-
        code wrapper) is still top priority, unaffected by this change."""
        text = (
            "##[error]coord-tui fails to compile against this PR's quadraui\n"
            "##[error]Process completed with exit code 1.\n"
        )
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is True
        assert "coord-tui fails to compile" in excerpt
        assert "Process completed with exit code" not in excerpt
