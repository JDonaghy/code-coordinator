"""#4234 (part 2 of #4220): the in-leg implement -> review -> fix ->
re-review orchestrator.

`coord.workflow_leg.run_workflow_leg` is provider-agnostic — it drives
phases through an injected `run_phase` callable, never spawning a real
`claude -p` subprocess itself (that's `coord.agent.AgentServer.
_run_workflow_phase`'s job, exercised at the integration level, not here).
These tests use a scripted fake runner so the control flow (the bound, the
#476/#1456 verdict decision, which phase runs next, per-phase recording) is
pinned down without any real subprocess.
"""

from __future__ import annotations

import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from coord.agent import (
    CANCELLED,
    DONE,
    FAILED,
    AgentServer,
    AssignmentSpec,
    _WorkflowPhaseOutcome,
)
from coord.dispatch import ride_along_briefing_block
from coord.models import (
    PHASE_TYPE_FIX,
    PHASE_TYPE_IMPLEMENT,
    PHASE_TYPE_REVIEW,
    PhaseRecord,
    parse_issue_resolution,
)
from coord.review import ReviewFindings, classify_blocking_evidence, parse_review_from_log
from coord.workflow_leg import (
    DEFAULT_MAX_FIX_ROUNDS,
    PhaseResult,
    WorkflowLegResult,
    decide_review_verdict,
    parse_ride_along_coverage,
    parse_riding_along,
    run_workflow_leg,
)


@dataclass
class _ScriptedRunner:
    """Fake `PhaseRunner` (#4234): replays a scripted sequence of
    `PhaseResult`s, one per call, and records every call it saw so tests
    can assert on exactly what the orchestrator asked it to run."""

    results: list[PhaseResult]
    calls: list[tuple[str, str, str]] = field(default_factory=list)
    _n: int = 0

    def __call__(self, phase_type: str, briefing: str, label: str) -> PhaseResult:
        self.calls.append((phase_type, briefing, label))
        res = self.results[self._n]
        self._n += 1
        return res


def _approve_result(log_path: str = "/tmp/approve.log") -> PhaseResult:
    return PhaseResult(ok=True, log_path=log_path, cost_usd=0.1, duration_seconds=1.0)


def _fake_review_findings(findings_by_log: dict[str, ReviewFindings | None]):
    """Build a `parse_review_from_log` stand-in keyed by log path."""

    def _parse(log_path: str) -> ReviewFindings | None:
        return findings_by_log.get(log_path)

    return _parse


def _orchestrate(
    runner: _ScriptedRunner,
    *,
    parse_review_from_log=None,
    max_fix_rounds: int = DEFAULT_MAX_FIX_ROUNDS,
    recorded: list[PhaseRecord] | None = None,
) -> WorkflowLegResult:
    if recorded is None:
        recorded = []
    return run_workflow_leg(
        run_phase=runner,
        implement_briefing="implement this issue",
        build_review_briefing=lambda: "review this diff",
        build_fix_briefing=lambda findings: f"fix it: {getattr(findings, 'body', '')}",
        record_phase=recorded.append,
        max_fix_rounds=max_fix_rounds,
        parse_review_from_log=parse_review_from_log,
    )


class TestHappyPathApprovedFirstReview:
    def test_implement_then_approve_review_completes(self) -> None:
        runner = _ScriptedRunner(
            results=[
                _approve_result("implement.log"),
                _approve_result("review.log"),
            ]
        )
        parse = _fake_review_findings(
            {"review.log": ReviewFindings(verdict="approve", body="## Blocking findings\nNone\n")}
        )
        recorded: list[PhaseRecord] = []
        result = _orchestrate(runner, parse_review_from_log=parse, recorded=recorded)

        assert result.degraded_reason is None
        assert result.approved is True
        assert result.bound_reached is False
        assert [p.type for p in result.phases] == [PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW]
        assert result.phases[1].verdict == "approve"
        assert result.final_log_path == "implement.log"
        # Every phase that ran was handed to `record_phase` as it completed.
        assert recorded == result.phases

        assert [c[0] for c in runner.calls] == [PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW]
        assert runner.calls[0][1] == "implement this issue"
        assert runner.calls[1][2] == "review"


class TestFixRoundThenApprove:
    def test_request_changes_dispatches_fix_then_reapproves(self) -> None:
        runner = _ScriptedRunner(
            results=[
                _approve_result("implement.log"),
                _approve_result("review1.log"),
                _approve_result("fix1.log"),
                _approve_result("review2.log"),
            ]
        )
        parse = _fake_review_findings(
            {
                "review1.log": ReviewFindings(
                    verdict="request-changes",
                    body="## Blocking findings\n- real bug\n## Non-blocking concerns\nNone\n## Nits\nNone\n",
                ),
                "review2.log": ReviewFindings(verdict="approve", body="## Blocking findings\nNone\n"),
            }
        )
        result = _orchestrate(runner, parse_review_from_log=parse)

        assert result.degraded_reason is None
        assert result.approved is True
        assert result.bound_reached is False
        assert [p.type for p in result.phases] == [
            PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW, PHASE_TYPE_FIX, PHASE_TYPE_REVIEW,
        ]
        assert result.phases[1].verdict == "request-changes"
        assert result.phases[3].verdict == "approve"
        assert result.final_log_path == "fix1.log"
        # The fix phase's briefing carries the prior review's findings body.
        fix_call = runner.calls[2]
        assert fix_call[0] == PHASE_TYPE_FIX
        assert "real bug" in fix_call[1]


class TestNitsOnlyRequestChangesIsNotBlocking:
    def test_confirmed_absent_blocking_section_skips_the_fix_round(self) -> None:
        """#476/#1456: a `request-changes` verdict whose own `## Blocking
        findings` section reads `None` is treated as approve-with-nits —
        the SAME override `coord.auto_loop` applies to an external
        reviewer's verdict, reused via `decide_review_verdict` rather than
        re-derived."""
        runner = _ScriptedRunner(
            results=[_approve_result("implement.log"), _approve_result("review.log")]
        )
        parse = _fake_review_findings(
            {
                "review.log": ReviewFindings(
                    verdict="request-changes",
                    body="## Blocking findings\nNone\n## Non-blocking concerns\nNone\n## Nits\n- rename a var\n",
                ),
            }
        )
        result = _orchestrate(runner, parse_review_from_log=parse)

        assert result.approved is True
        assert result.bound_reached is False
        assert len(runner.calls) == 2  # no fix round dispatched


class TestBoundExceededHandsOffToExternalReview:
    def test_repeated_blocking_review_stops_after_default_bound(self) -> None:
        blocking_findings = ReviewFindings(
            verdict="request-changes",
            body="## Blocking findings\n- still wrong\n## Non-blocking concerns\nNone\n## Nits\nNone\n",
        )
        runner = _ScriptedRunner(
            results=[
                _approve_result("implement.log"),
                _approve_result("review1.log"),
                _approve_result("fix1.log"),
                _approve_result("review2.log"),
                _approve_result("fix2.log"),
                _approve_result("review3.log"),
            ]
        )
        parse = _fake_review_findings(
            {
                "review1.log": blocking_findings,
                "review2.log": blocking_findings,
                "review3.log": blocking_findings,
            }
        )
        result = _orchestrate(runner, parse_review_from_log=parse, max_fix_rounds=2)

        assert result.degraded_reason is None
        assert result.approved is False
        assert result.bound_reached is True
        assert result.last_review_body == blocking_findings.body
        # implement, review, fix, review, fix, review — exactly 2 fix rounds.
        assert [p.type for p in result.phases] == [
            PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW, PHASE_TYPE_FIX,
            PHASE_TYPE_REVIEW, PHASE_TYPE_FIX, PHASE_TYPE_REVIEW,
        ]
        assert len([p for p in result.phases if p.type == PHASE_TYPE_FIX]) == 2
        # The diff is left pushed (the last fix phase's own session already
        # did that) — final_log_path points at the last code-producing phase.
        assert result.final_log_path == "fix2.log"


class TestPhaseDispatchFailureDegrades:
    def test_implement_dispatch_failure_records_degraded_with_zero_phases(self) -> None:
        runner = _ScriptedRunner(results=[PhaseResult(ok=False, error="boom")])
        recorded: list[PhaseRecord] = []
        result = _orchestrate(runner, recorded=recorded)

        assert result.degraded_reason is not None
        assert "implement phase dispatch failed" in result.degraded_reason
        assert "boom" in result.degraded_reason
        assert result.phases == []
        assert recorded == []

    def test_review_dispatch_failure_keeps_the_implement_phase_recorded(self) -> None:
        """A phase-dispatch failure partway through still leaves every
        phase that DID complete recorded — #4234's `record_phase` callback
        fires immediately per phase, not batched at the end."""
        runner = _ScriptedRunner(
            results=[_approve_result("implement.log"), PhaseResult(ok=False, error="no agent")]
        )
        recorded: list[PhaseRecord] = []
        result = _orchestrate(runner, recorded=recorded)

        assert result.degraded_reason is not None
        assert "review phase dispatch failed" in result.degraded_reason
        assert [p.type for p in result.phases] == [PHASE_TYPE_IMPLEMENT]
        assert recorded == result.phases

    def test_fix_dispatch_failure_after_a_blocking_review_degrades(self) -> None:
        runner = _ScriptedRunner(
            results=[
                _approve_result("implement.log"),
                _approve_result("review1.log"),
                PhaseResult(ok=False, error="spawn failed"),
            ]
        )
        parse = _fake_review_findings(
            {
                "review1.log": ReviewFindings(
                    verdict="request-changes",
                    body="## Blocking findings\n- bug\n## Non-blocking concerns\nNone\n## Nits\nNone\n",
                ),
            }
        )
        result = _orchestrate(runner, parse_review_from_log=parse)

        assert result.degraded_reason is not None
        assert "fix phase dispatch failed" in result.degraded_reason
        assert [p.type for p in result.phases] == [PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW]


class TestDecideReviewVerdict:
    def test_approve_is_never_blocking(self) -> None:
        findings = ReviewFindings(verdict="approve", body="## Blocking findings\nNone\n")
        assert decide_review_verdict(findings) == ("approve", False)

    def test_unparseable_review_is_blocking_fail_closed(self) -> None:
        """#1456: no positive evidence means the orchestration cannot
        confirm "nothing blocking" — fail closed, same as the external
        reviewer's own gate."""
        assert decide_review_verdict(None) == ("request-changes", True)

    def test_request_changes_with_real_blocking_finding_is_blocking(self) -> None:
        findings = ReviewFindings(
            verdict="request-changes",
            body="## Blocking findings\n- real issue\n## Non-blocking concerns\nNone\n## Nits\nNone\n",
        )
        assert decide_review_verdict(findings) == ("request-changes", True)

    def test_request_changes_with_confirmed_absent_blocking_is_approve(self) -> None:
        findings = ReviewFindings(
            verdict="request-changes",
            body="## Blocking findings\nNone\n## Non-blocking concerns\nNone\n## Nits\n- nit\n",
        )
        assert decide_review_verdict(findings) == ("approve", False)


class TestDecideReviewVerdictWithRiders:
    """#4247 (part 9 of #4220 Phase 2): a rider's own `RIDE_ALONG:` coverage
    line folds into the verdict, even overriding an `approve`."""

    def test_missing_ride_along_line_is_blocking_even_on_approve(self) -> None:
        findings = ReviewFindings(verdict="approve", body="## Blocking findings\nNone\n")
        assert decide_review_verdict(findings, riders=(101,)) == ("request-changes", True)

    def test_unaddressed_rider_is_blocking_even_on_approve(self) -> None:
        findings = ReviewFindings(
            verdict="approve",
            body=(
                "## Blocking findings\nNone\n\n"
                "RIDE_ALONG: #101 unaddressed: diff never touched the member's file\n"
            ),
        )
        assert decide_review_verdict(findings, riders=(101,)) == ("request-changes", True)

    def test_addressed_rider_lets_approve_through(self) -> None:
        findings = ReviewFindings(
            verdict="approve",
            body="## Blocking findings\nNone\n\nRIDE_ALONG: #101 addressed\n",
        )
        assert decide_review_verdict(findings, riders=(101,)) == ("approve", False)

    def test_one_addressed_one_missing_is_still_blocking(self) -> None:
        findings = ReviewFindings(
            verdict="approve",
            body="## Blocking findings\nNone\n\nRIDE_ALONG: #101 addressed\n",
        )
        assert decide_review_verdict(findings, riders=(101, 102)) == (
            "request-changes", True,
        )

    def test_unaddressed_rider_overrides_confirmed_absent_blocking_too(self) -> None:
        findings = ReviewFindings(
            verdict="request-changes",
            body=(
                "## Blocking findings\nNone\n## Non-blocking concerns\nNone\n"
                "## Nits\n- nit\n\nRIDE_ALONG: #101 unaddressed: missing\n"
            ),
        )
        assert decide_review_verdict(findings, riders=(101,)) == ("request-changes", True)

    def test_no_riders_matches_todays_behaviour_for_approve(self) -> None:
        findings = ReviewFindings(verdict="approve", body="## Blocking findings\nNone\n")
        assert decide_review_verdict(findings, riders=()) == decide_review_verdict(findings)
        assert decide_review_verdict(findings, riders=()) == ("approve", False)

    def test_no_riders_matches_todays_behaviour_for_nits_only_request_changes(self) -> None:
        findings = ReviewFindings(
            verdict="request-changes",
            body="## Blocking findings\nNone\n## Non-blocking concerns\nNone\n## Nits\n- nit\n",
        )
        assert decide_review_verdict(findings, riders=()) == decide_review_verdict(findings)
        assert decide_review_verdict(findings, riders=()) == ("approve", False)

    def test_no_riders_matches_todays_behaviour_for_blocking_request_changes(self) -> None:
        findings = ReviewFindings(
            verdict="request-changes",
            body="## Blocking findings\n- real issue\n## Non-blocking concerns\nNone\n## Nits\nNone\n",
        )
        assert decide_review_verdict(findings, riders=()) == decide_review_verdict(findings)
        assert decide_review_verdict(findings, riders=()) == ("request-changes", True)


class TestParseRidingAlong:
    """#4247: `parse_riding_along` reads the `## Riding along` briefing
    section `coord.dispatch.ride_along_briefing_block` (#4246) writes."""

    def test_returns_members_in_briefing_order(self) -> None:
        block = ride_along_briefing_block(
            [
                (101, "First member", "## What\n\nDo first thing.\n\n## Acceptance\n\n- [ ] first done\n"),
                (102, "Second member", "## What\n\nDo second thing.\n\n## Acceptance\n\n- [ ] second done\n"),
            ]
        )
        briefing = "## What\n\nAnchor stuff.\n\n## Acceptance\n\n- [ ] anchor done\n" + block
        assert parse_riding_along(briefing) == (101, 102)

    def test_no_section_returns_empty_tuple(self) -> None:
        assert parse_riding_along("## What\n\nJust an ordinary briefing.\n") == ()

    def test_empty_briefing_returns_empty_tuple(self) -> None:
        assert parse_riding_along("") == ()

    def test_empty_members_list_builds_no_section(self) -> None:
        assert ride_along_briefing_block([]) == ""
        assert parse_riding_along("## What\n\nordinary briefing\n" + ride_along_briefing_block([])) == ()


class TestParseRideAlongCoverage:
    def test_addressed_and_unaddressed_lines(self) -> None:
        body = (
            "RIDE_ALONG: #101 addressed\n"
            "RIDE_ALONG: #102 unaddressed: still missing the migration\n"
        )
        assert parse_ride_along_coverage(body) == {101: True, 102: False}

    def test_no_lines_returns_empty_dict(self) -> None:
        assert parse_ride_along_coverage("## Blocking findings\nNone\n") == {}

    def test_empty_body_returns_empty_dict(self) -> None:
        assert parse_ride_along_coverage("") == {}

    def test_last_occurrence_wins(self) -> None:
        body = "RIDE_ALONG: #101 unaddressed: nope\nRIDE_ALONG: #101 addressed\n"
        assert parse_ride_along_coverage(body) == {101: True}

    def test_backtick_quoted_mention_is_not_a_claim(self) -> None:
        # A reviewer explaining the contract, or quoting the marker text
        # while describing what is missing, is not thereby claiming
        # coverage — mirrors `parse_issue_resolution`'s own #3928 guard.
        body = (
            "I could not find `RIDE_ALONG: #101 addressed` anywhere in "
            "the diff.\n"
        )
        assert parse_ride_along_coverage(body) == {}

    def test_quoted_mention_cannot_override_a_real_earlier_line(self) -> None:
        # A real `unaddressed` line followed by a later BACKTICK-QUOTED
        # mention of `addressed` must not flip the member to covered.
        body = (
            "RIDE_ALONG: #101 unaddressed: still missing the migration\n"
            "(Note: once fixed, write `RIDE_ALONG: #101 addressed`.)\n"
        )
        assert parse_ride_along_coverage(body) == {101: False}

    def test_real_line_before_a_later_quoted_one_still_wins(self) -> None:
        # The real, unquoted claim earlier in the text still wins once
        # every later quoted mention has been skipped, rather than
        # falling all the way back to "no coverage at all".
        body = (
            "RIDE_ALONG: #101 addressed\n"
            "(For reference, the required format is "
            "`RIDE_ALONG: #101 unaddressed: <why>`.)\n"
        )
        assert parse_ride_along_coverage(body) == {101: True}


class TestReplayOf4174ShapeAgainstRealParsing:
    """#4174: a worker added a function with no production caller — the
    external reviewer flagged it as blocking dead code. This exercises the
    SAME `coord.review.parse_review_from_log` / `classify_blocking_evidence`
    machinery the in-leg review phase uses (no injected fake), proving the
    in-leg review can catch the identical shape with the identical rules.
    """

    def test_dead_function_review_is_classified_blocking(self, tmp_path) -> None:
        log_path = tmp_path / "review.log"
        log_path.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "- `helpers.py::compute_widget_total` is added but has no "
            "production caller anywhere in the diff.\n"
            "## Non-blocking concerns\n"
            "None\n"
            "## Nits\n"
            "None\n"
            "END_REVIEW\n",
            encoding="utf-8",
        )
        findings = parse_review_from_log(log_path)
        assert findings is not None
        assert findings.verdict == "request-changes"

        evidence = classify_blocking_evidence(findings.body)
        assert evidence.confirmed_absent is False

        verdict, blocking = decide_review_verdict(findings)
        assert verdict == "request-changes"
        assert blocking is True

    def test_in_leg_loop_dispatches_a_fix_round_for_that_shape(self, tmp_path) -> None:
        review_log = tmp_path / "review1.log"
        review_log.write_text(
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\n"
            "- dead function with no caller\n"
            "## Non-blocking concerns\nNone\n## Nits\nNone\n"
            "END_REVIEW\n",
            encoding="utf-8",
        )
        approve_log = tmp_path / "review2.log"
        approve_log.write_text(
            "REVIEW_VERDICT: approve\n"
            "REVIEW_BODY:\n"
            "## Blocking findings\nNone\n## Non-blocking concerns\nNone\n## Nits\nNone\n"
            "END_REVIEW\n",
            encoding="utf-8",
        )
        runner = _ScriptedRunner(
            results=[
                PhaseResult(ok=True, log_path=str(tmp_path / "implement.log")),
                PhaseResult(ok=True, log_path=str(review_log)),
                PhaseResult(ok=True, log_path=str(tmp_path / "fix1.log")),
                PhaseResult(ok=True, log_path=str(approve_log)),
            ]
        )
        # No `parse_review_from_log` override — uses the real one.
        result = _orchestrate(runner)

        assert result.degraded_reason is None
        assert result.approved is True
        assert [p.type for p in result.phases] == [
            PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW, PHASE_TYPE_FIX, PHASE_TYPE_REVIEW,
        ]
        assert result.phases[1].verdict == "request-changes"
        assert result.phases[3].verdict == "approve"


def test_default_max_fix_rounds_is_two() -> None:
    assert DEFAULT_MAX_FIX_ROUNDS == 2


def test_phase_result_defaults() -> None:
    res = PhaseResult(ok=True)
    assert res.log_path is None
    assert res.cost_usd is None
    assert res.duration_seconds is None
    assert res.error is None


def test_workflow_leg_result_defaults() -> None:
    result = WorkflowLegResult()
    assert result.phases == []
    assert result.degraded_reason is None
    assert result.approved is False
    assert result.bound_reached is False
    assert result.cancelled is False


class TestShouldStopHaltsBeforeTheNextPhase:
    """#4234 fix round: `should_stop` is consulted before every phase
    dispatch, never mid-phase — a leg cancelled between phases must not
    have another phase dispatched, and must not be reported as a
    dispatch failure (which would trigger the single-session fallback)."""

    def test_cancelled_before_implement_dispatches_nothing(self) -> None:
        runner = _ScriptedRunner(results=[])
        result = run_workflow_leg(
            run_phase=runner,
            implement_briefing="implement this issue",
            build_review_briefing=lambda: "review this diff",
            build_fix_briefing=lambda findings: "fix it",
            should_stop=lambda: True,
        )
        assert result.cancelled is True
        assert result.degraded_reason is None
        assert result.phases == []
        assert runner.calls == []

    def test_cancelled_after_implement_stops_before_the_review(self) -> None:
        runner = _ScriptedRunner(results=[_approve_result("implement.log")])
        calls_before_stop = {"n": 0}

        def _should_stop() -> bool:
            # False the first time (before implement), True from then on.
            calls_before_stop["n"] += 1
            return calls_before_stop["n"] > 1

        result = run_workflow_leg(
            run_phase=runner,
            implement_briefing="implement this issue",
            build_review_briefing=lambda: "review this diff",
            build_fix_briefing=lambda findings: "fix it",
            should_stop=_should_stop,
        )
        assert result.cancelled is True
        assert result.degraded_reason is None
        assert [p.type for p in result.phases] == [PHASE_TYPE_IMPLEMENT]
        assert [c[0] for c in runner.calls] == [PHASE_TYPE_IMPLEMENT]

    def test_cancelled_after_a_blocking_review_stops_before_the_fix(self) -> None:
        runner = _ScriptedRunner(
            results=[_approve_result("implement.log"), _approve_result("review1.log")]
        )
        parse = _fake_review_findings(
            {
                "review1.log": ReviewFindings(
                    verdict="request-changes",
                    body="## Blocking findings\n- bug\n## Non-blocking concerns\nNone\n## Nits\nNone\n",
                ),
            }
        )
        calls_before_stop = {"n": 0}

        def _should_stop() -> bool:
            calls_before_stop["n"] += 1
            return calls_before_stop["n"] > 2

        result = run_workflow_leg(
            run_phase=runner,
            implement_briefing="implement this issue",
            build_review_briefing=lambda: "review this diff",
            build_fix_briefing=lambda findings: "fix it",
            parse_review_from_log=parse,
            should_stop=_should_stop,
        )
        assert result.cancelled is True
        assert result.degraded_reason is None
        assert result.bound_reached is False
        assert [p.type for p in result.phases] == [PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW]
        assert [c[0] for c in runner.calls] == [PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW]


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(path), check=True, capture_output=True)
    (path / "README").write_text("init\n")
    subprocess.run(["git", "add", "README"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(path), check=True, capture_output=True)
    return path


def _workflow_server(tmp_path: Path) -> AgentServer:
    repo = _init_repo(tmp_path / "repo")
    return AgentServer(
        machine_name="test",
        capabilities=["python"],
        repos=["api"],
        state_dir=tmp_path / "state",
        worker_command=lambda spec: [sys.executable, "-c", "pass"],
        repo_paths={"api": str(repo)},
    )


def _workflow_spec(repo_path: Path) -> AssignmentSpec:
    return AssignmentSpec(
        repo_name="api",
        repo_path=str(repo_path),
        issue_number=1,
        issue_title="t",
        briefing="implement the thing",
        branch="main",
        type="work",
        workflow=True,
    )


def _workflow_spec_with_rider(
    repo_path: Path, member: int = 101, title: str = "Member slice",
) -> AssignmentSpec:
    """#4247: a Work leg's spec whose briefing carries a `## Riding along`
    section (`coord.dispatch.ride_along_briefing_block`, #4246) naming one
    rider — the exact shape `coord.dispatch.dispatch()` builds for an
    anchor with a sibling rider still in state `"riding"`."""
    briefing = (
        "implement the anchor thing\n\n## Acceptance\n\n- [ ] anchor thing done\n"
        + ride_along_briefing_block(
            [(member, title, "## What\n\nDo the member's own thing.\n\n"
              "## Acceptance\n\n- [ ] member thing done\n")]
        )
    )
    return AssignmentSpec(
        repo_name="api",
        repo_path=str(repo_path),
        issue_number=1,
        issue_title="t",
        briefing=briefing,
        branch="main",
        type="work",
        workflow=True,
    )


def _wait_for_terminal(server: AgentServer, assignment_id: str, *, timeout: float = 10.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with server._lock:
            status = server._assignments[assignment_id].status
        if status not in ("pending", "running"):
            return status
        time.sleep(0.05)
    raise AssertionError(f"assignment {assignment_id} never reached a terminal status")


class TestAgentServerWorkflowDispatch:
    """Integration coverage for `coord.agent.AgentServer`'s #4234 wiring:
    `_spawn` routing a `spec.workflow=True` Work leg to `_run_workflow_leg`,
    the degraded fallback calling `_spawn_single_session`, and the approved
    path handing off to `_reap_guarded`. `_run_workflow_phase` — the one
    piece that actually shells out to `claude -p` — is monkeypatched here
    with a real-but-trivial subprocess (`python -c pass`) standing in for
    the worker; `coord.workflow_leg.run_workflow_leg`'s own control flow
    (the bound, the verdict decision) is covered directly, without any
    AgentServer, by the classes above.
    """

    def _fake_run_workflow_phase(self, scripts: dict[str, str], pids: dict[str, int] | None = None):
        """Return a stand-in for `AgentServer._run_workflow_phase` that
        spawns a real (near-instant) subprocess — so the handoff to
        `_reap_guarded` gets a genuine, already-exited `Popen` — and writes
        *scripts*[label] (or an empty file) as that phase's log. Records
        each label's `Popen.pid` into *pids*, when given, so a test can
        assert on exactly which phase's process the leg handed off."""

        def _run(assignment, repo_path, *, phase_type, briefing, label):
            from coord.workflow_leg import PhaseResult

            log_path = f"{assignment.log_path}.{label}"
            Path(log_path).write_text(scripts.get(label, ""), encoding="utf-8")
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            proc.wait(timeout=5)
            if pids is not None:
                pids[label] = proc.pid
            return _WorkflowPhaseOutcome(
                result=PhaseResult(ok=True, log_path=log_path, cost_usd=0.01, duration_seconds=0.01),
                proc=proc,
            )

        return _run

    def test_workflow_dispatch_approves_and_reaches_done(self, tmp_path) -> None:
        # #4234 fix round: phase records now live on the in-memory
        # `AgentAssignment.workflow_phases` (exposed read-only via
        # `/status`, exactly like `claude_session_id`) rather than being
        # written to `coord.state`'s board DB from inside the agent
        # process — that persistence now happens in the COORDINATOR
        # process (`coord.notify._capture_workflow_phases`), covered by
        # `tests/test_notify.py`, not here.
        server = _workflow_server(tmp_path)
        approve_script = (
            "REVIEW_VERDICT: approve\nREVIEW_BODY:\n"
            "## Blocking findings\nNone\n## Non-blocking concerns\nNone\n## Nits\nNone\n"
            "END_REVIEW\n"
        )
        pids: dict[str, int] = {}
        server._run_workflow_phase = self._fake_run_workflow_phase(
            {"review": approve_script}, pids,
        )

        spec = _workflow_spec(Path(server.repo_paths["api"]))
        assignment = server.assign(spec)

        status = _wait_for_terminal(server, assignment.id)
        # The fake phases never actually commit anything, so `_reap`'s own
        # zero-commit classification correctly lands this ADVISORY rather
        # than DONE — what matters here is that the handoff reaches `_reap`
        # at all (never FAILED/stuck) and that both phases were recorded.
        assert status in (DONE, "advisory")
        recorded = assignment.workflow_phases
        assert [p["type"] for p in recorded] == [PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW]
        assert recorded[1]["verdict"] == "approve"
        assert assignment.mode_degraded_reason is None
        # The handoff to `_reap` uses the IMPLEMENT phase's own process —
        # the last phase that actually produced the (pushed) diff — never
        # the review's, even though the review ran last.
        assert assignment.pid == pids["implement"]
        assert assignment.pid != pids["review"]

    def test_phase_dispatch_failure_falls_back_to_single_session(self, tmp_path) -> None:
        server = _workflow_server(tmp_path)
        calls: list[str] = []

        def _failing_run(assignment, repo_path, *, phase_type, briefing, label):
            from coord.workflow_leg import PhaseResult

            calls.append(phase_type)
            return _WorkflowPhaseOutcome(
                result=PhaseResult(ok=False, error="no capable machine"), proc=None,
            )

        server._run_workflow_phase = _failing_run

        single_session_calls: list[str] = []
        real_spawn_single_session = server._spawn_single_session

        def _spy_spawn_single_session(assignment, repo_path):
            single_session_calls.append(assignment.id)
            return real_spawn_single_session(assignment, repo_path)

        server._spawn_single_session = _spy_spawn_single_session

        spec = _workflow_spec(Path(server.repo_paths["api"]))
        assignment = server.assign(spec)

        status = _wait_for_terminal(server, assignment.id)
        assert calls == [PHASE_TYPE_IMPLEMENT]
        assert single_session_calls == [assignment.id]
        assert assignment.mode_degraded_reason is not None
        assert "implement phase dispatch failed" in assignment.mode_degraded_reason
        # The fallback ran the ordinary fake worker_command (`python -c
        # pass`) to completion — it has no git commits to push, but it must
        # still land on a real terminal status, never hang.
        assert status in (DONE, "advisory", "failed")

    def test_bound_reached_forwards_findings_to_the_main_log(self, tmp_path) -> None:
        """#4234 fix round: a leg that exhausts its fix-round bound still
        pushes, and hands the in-leg reviewer's last findings to the
        EXTERNAL Review via the same `### Summary` -> `completion_summary`
        pipeline a worker's own final message uses (`coord.progress.
        parse_completion_summary_from_log` / `coord.notify.
        _capture_completion_summary`)."""
        server = _workflow_server(tmp_path)
        blocking_script = (
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\n"
            "## Blocking findings\n- a distinctive unresolved bug\n"
            "## Non-blocking concerns\nNone\n## Nits\nNone\nEND_REVIEW\n"
        )
        server._run_workflow_phase = self._fake_run_workflow_phase(
            {
                "review": blocking_script,
                "review2": blocking_script,
                "review3": blocking_script,
            },
        )

        spec = _workflow_spec(Path(server.repo_paths["api"]))
        assignment = server.assign(spec)

        _wait_for_terminal(server, assignment.id)
        assert assignment.mode_degraded_reason is None
        log_text = Path(assignment.log_path).read_text(encoding="utf-8")
        assert "### Summary" in log_text
        assert "a distinctive unresolved bug" in log_text

        from coord.progress import parse_completion_summary_from_log  # noqa: PLC0415

        summary = parse_completion_summary_from_log(assignment.log_path)
        assert summary is not None
        assert "a distinctive unresolved bug" in summary

    def test_cancel_mid_leg_stops_without_resurrecting_or_reaping(self, tmp_path) -> None:
        """#4234 fix round: `coord stop` on a workflow leg must stop the
        orchestrator loop itself, not just the in-flight phase's process —
        otherwise the next phase gets dispatched into a worktree `cancel()`
        already tore down, or (worse) a phase-dispatch failure against that
        torn-down worktree degrades the leg into resurrecting it via
        `_spawn_single_session`."""
        import threading

        server = _workflow_server(tmp_path)
        implement_started = threading.Event()
        release_implement = threading.Event()
        calls: list[str] = []

        def _run(assignment, repo_path, *, phase_type, briefing, label):
            from coord.workflow_leg import PhaseResult

            calls.append(phase_type)
            implement_started.set()
            release_implement.wait(timeout=5)
            log_path = f"{assignment.log_path}.{label}"
            Path(log_path).write_text("", encoding="utf-8")
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            proc.wait(timeout=5)
            return _WorkflowPhaseOutcome(
                result=PhaseResult(ok=True, log_path=log_path), proc=proc,
            )

        server._run_workflow_phase = _run

        single_session_calls: list[str] = []
        real_spawn_single_session = server._spawn_single_session

        def _spy_spawn_single_session(assignment, repo_path):
            single_session_calls.append(assignment.id)
            return real_spawn_single_session(assignment, repo_path)

        server._spawn_single_session = _spy_spawn_single_session

        spec = _workflow_spec(Path(server.repo_paths["api"]))
        assignment = server.assign(spec)

        assert implement_started.wait(timeout=5)
        server.cancel(assignment.id)
        release_implement.set()

        status = _wait_for_terminal(server, assignment.id)
        assert status == CANCELLED
        # Only the implement phase ever ran — cancellation stopped the loop
        # before a review was ever dispatched.
        assert calls == [PHASE_TYPE_IMPLEMENT]
        assert single_session_calls == []
        assert assignment.mode_degraded_reason is None

    def test_phase_dispatch_crash_fails_the_assignment_rather_than_hanging(
        self, tmp_path,
    ) -> None:
        """#4234 fix round: an unexpected exception anywhere in the
        orchestration (not an ordinary `PhaseResult(ok=False)` dispatch
        failure) must still reach a terminal status — never leave the
        assignment stuck RUNNING with `wait_for` blocked forever."""
        server = _workflow_server(tmp_path)

        def _raising_run(assignment, repo_path, *, phase_type, briefing, label):
            raise RuntimeError("boom")

        server._run_workflow_phase = _raising_run

        spec = _workflow_spec(Path(server.repo_paths["api"]))
        assignment = server.assign(spec)

        status = _wait_for_terminal(server, assignment.id)
        assert status == FAILED
        assert assignment.error is not None

    def test_tranche_leg_never_routes_through_the_in_leg_orchestrator(self, tmp_path) -> None:
        """#4128's canned tranche recipe also sets `spec.workflow=True`
        (`is_workflow_leg` treats `coord:tranche` as implying the generic
        workflow opt-in) but is a different, already-shipped shape this
        issue never asked to replace — `_run_workflow_phase` must never be
        called for a tranche leg."""
        server = _workflow_server(tmp_path)
        calls: list[str] = []
        server._run_workflow_phase = lambda *a, **k: calls.append("called")

        spec = _workflow_spec(Path(server.repo_paths["api"]))
        spec = AssignmentSpec(**{**spec.__dict__, "tranche": True})
        assignment = server.assign(spec)

        _wait_for_terminal(server, assignment.id)
        assert calls == []


class TestRideAlongCoverageInLegReview:
    """#4247 (part 9 of #4220 Phase 2): a leg whose briefing carries a
    `## Riding along` section (#4246) must have its in-leg review judge
    the diff against the rider's own acceptance too, via the same
    `AgentServer._run_workflow_leg` path `TestAgentServerWorkflowDispatch`
    exercises above — just with a rider-bearing spec."""

    def _fake_run_workflow_phase(
        self,
        scripts: dict[str, str],
        briefings: dict[str, str] | None = None,
    ):
        """Like `TestAgentServerWorkflowDispatch._fake_run_workflow_phase`,
        but also records each phase's own *briefing* argument (keyed by
        label) so a test can assert on exactly what a dispatched fix/review
        phase was told."""

        def _run(assignment, repo_path, *, phase_type, briefing, label):
            from coord.workflow_leg import PhaseResult

            if briefings is not None:
                briefings[label] = briefing
            log_path = f"{assignment.log_path}.{label}"
            Path(log_path).write_text(scripts.get(label, ""), encoding="utf-8")
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            proc.wait(timeout=5)
            return _WorkflowPhaseOutcome(
                result=PhaseResult(ok=True, log_path=log_path, cost_usd=0.01, duration_seconds=0.01),
                proc=proc,
            )

        return _run

    def test_approve_missing_ride_along_line_dispatches_a_fix_naming_the_rider(
        self, tmp_path,
    ) -> None:
        server = _workflow_server(tmp_path)
        approve_no_coverage = (
            "REVIEW_VERDICT: approve\nREVIEW_BODY:\n"
            "## Blocking findings\nNone\n## Non-blocking concerns\nNone\n## Nits\nNone\n"
            "END_REVIEW\n"
        )
        approve_with_coverage = (
            "REVIEW_VERDICT: approve\nREVIEW_BODY:\n"
            "## Blocking findings\nNone\n## Non-blocking concerns\nNone\n## Nits\nNone\n"
            "RIDE_ALONG: #101 addressed\nEND_REVIEW\n"
        )
        briefings: dict[str, str] = {}
        server._run_workflow_phase = self._fake_run_workflow_phase(
            {"review": approve_no_coverage, "review2": approve_with_coverage},
            briefings=briefings,
        )

        spec = _workflow_spec_with_rider(Path(server.repo_paths["api"]), member=101)
        assignment = server.assign(spec)

        status = _wait_for_terminal(server, assignment.id)
        assert status in (DONE, "advisory")
        recorded = assignment.workflow_phases
        assert [p["type"] for p in recorded] == [
            PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW, PHASE_TYPE_FIX, PHASE_TYPE_REVIEW,
        ]
        # The first review's own verdict line said `approve`, but it never
        # emitted a `RIDE_ALONG: #101` line at all — fail-closed, so the
        # EFFECTIVE verdict recorded here is `request-changes`.
        assert recorded[1]["verdict"] == "request-changes"
        assert recorded[3]["verdict"] == "approve"
        assert assignment.mode_degraded_reason is None
        # The review briefing itself carries the `RIDE_ALONG:` contract
        # text (not just the issue number, which `spec.briefing`'s own
        # embedded `### #101:` heading would already satisfy on its own)
        # and names the rider, and so does the fix briefing dispatched
        # because of the missing coverage line.
        assert "#101" in briefings["review"]
        assert "RIDE_ALONG: #M addressed" in briefings["review"]
        assert "#101" in briefings["fix1"]

    def test_bound_reached_with_rider_still_unaddressed_writes_partial(
        self, tmp_path,
    ) -> None:
        unaddressed_script = (
            "REVIEW_VERDICT: approve\nREVIEW_BODY:\n"
            "## Blocking findings\nNone\n## Non-blocking concerns\nNone\n## Nits\nNone\n"
            "RIDE_ALONG: #101 unaddressed: diff never touched the member's own file\n"
            "END_REVIEW\n"
        )
        server = _workflow_server(tmp_path)
        server._run_workflow_phase = self._fake_run_workflow_phase(
            {
                "review": unaddressed_script,
                "review2": unaddressed_script,
                "review3": unaddressed_script,
            },
        )

        spec = _workflow_spec_with_rider(Path(server.repo_paths["api"]), member=101)
        assignment = server.assign(spec)

        _wait_for_terminal(server, assignment.id)
        assert assignment.mode_degraded_reason is None
        log_text = Path(assignment.log_path).read_text(encoding="utf-8")
        assert "### Summary" in log_text
        assert "ISSUE_RESOLUTION: partial" in log_text
        assert "#101" in log_text

        from coord.progress import parse_completion_summary_from_log  # noqa: PLC0415

        summary = parse_completion_summary_from_log(assignment.log_path)
        assert summary is not None
        assert "#101" in summary
        resolution = parse_issue_resolution(summary)
        assert resolution.value == "partial"

    def test_no_riders_produces_the_same_phases_and_summary_as_today(
        self, tmp_path,
    ) -> None:
        """#4247 acceptance: a leg with no riders is unaffected — same
        phases, briefing contract and summary shape as
        `TestAgentServerWorkflowDispatch.test_workflow_dispatch_approves_and_reaches_done`."""
        server = _workflow_server(tmp_path)
        approve_script = (
            "REVIEW_VERDICT: approve\nREVIEW_BODY:\n"
            "## Blocking findings\nNone\n## Non-blocking concerns\nNone\n## Nits\nNone\n"
            "END_REVIEW\n"
        )
        briefings: dict[str, str] = {}
        server._run_workflow_phase = self._fake_run_workflow_phase(
            {"review": approve_script}, briefings=briefings,
        )

        spec = _workflow_spec(Path(server.repo_paths["api"]))
        assignment = server.assign(spec)

        status = _wait_for_terminal(server, assignment.id)
        assert status in (DONE, "advisory")
        recorded = assignment.workflow_phases
        assert [p["type"] for p in recorded] == [PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW]
        assert recorded[1]["verdict"] == "approve"
        assert "## Riding along" not in briefings["review"]
        assert "RIDE_ALONG" not in briefings["review"]
