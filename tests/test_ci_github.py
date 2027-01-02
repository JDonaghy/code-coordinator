"""Tests for #3114: threading a failing job's name/step/log excerpt into a
ci-fix briefing instead of a bare one-line `checks_summary`.

Covers:
- `coord.github_ops.get_job_log` — the single `gh` sink for a job's raw log
- `coord.ci_github.GitHubCi._fetch_jobs` — carries the job id
  (`JobRun.job_id`) `get_job_log` needs, on top of #1892's existing fields
- `coord.ci_github.build_ci_failure_detail` — the pure-ish orchestration
  that turns a `CiStore` + repo/PR into a `CIFailureDetail`, fetching the
  job's log exactly once and failing soft on any error
- `coord.ci_github._bound_log_excerpt` — the position-based (tail) bound,
  still used as a last-resort fallback (#3245)
- `coord.ci_github._extract_relevant_log_lines` (#3245) — the relevance-
  based extraction that replaced tail-truncation as the primary path: for
  a script-final job, the tail is the runner echoing its own script source
  and post-job cleanup, not the error (quadraui#913 evidence in #3245)
"""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

from coord import github_ops
from coord.ci_github import (
    CI_FIX_LOG_MAX_BYTES,
    CI_FIX_LOG_MAX_LINES,
    CI_FIX_MULTI_CHECK_LOG_MIN_BYTES,
    CI_FIX_MULTI_CHECK_LOG_MIN_LINES,
    CIFailureCheckDetail,
    GitHubCi,
    _bound_log_excerpt,
    _extract_relevant_log_lines,
    _extract_step_command,
    build_ci_failure_detail,
    build_ci_failure_details,
    check_detail_to_failure_detail,
    ci_failure_check_details_from_json,
    ci_failure_check_details_to_json,
    primary_check_detail,
)
from coord.ci_store import CheckRun, JobRun, JobStep


def _gh_result(stdout: str = "[]", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


# ── github_ops.get_job_log ──────────────────────────────────────────────────


class TestGetJobLog:
    def test_returns_raw_stdout(self, coord_db) -> None:
        with patch(
            "coord.github_ops.subprocess.run",
            return_value=_gh_result("line one\nline two\n"),
        ):
            assert github_ops.get_job_log("acme/api", "456") == "line one\nline two"

    def test_calls_the_documented_gh_api_endpoint(self, coord_db) -> None:
        with patch(
            "coord.github_ops.subprocess.run", return_value=_gh_result("log text"),
        ) as run:
            github_ops.get_job_log("acme/api", "456")
        assert run.call_args.args[0] == [
            "gh", "api", "repos/acme/api/actions/jobs/456/logs",
        ]

    def test_read_failure_raises(self, coord_db) -> None:
        with patch("coord.github_ops.subprocess.run", side_effect=FileNotFoundError):
            with pytest.raises(RuntimeError):
                github_ops.get_job_log("acme/api", "456")


# ── JobRun.job_id (#3114 addition on top of #1892's list_jobs_for_run) ──────


class TestListJobsForRunCarriesJobId:
    JOBS_PAYLOAD = json.dumps({
        "total_count": 1,
        "jobs": [
            {
                "id": 456, "run_id": 999, "name": "Test (Linux, headless)",
                "status": "completed", "conclusion": "failure",
                "runner_name": "GitHub Actions 1",
                "steps": [
                    {"name": "Set up job", "status": "completed", "conclusion": "success"},
                    {"name": "Run tests", "status": "completed", "conclusion": "failure"},
                ],
            },
        ],
    })

    def test_job_id_is_parsed(self) -> None:
        store = GitHubCi()
        with patch(
            "coord.ci_github.subprocess.run",
            return_value=_gh_result(self.JOBS_PAYLOAD),
        ):
            jobs = store.list_jobs_for_run("acme/api", "999")
        assert len(jobs) == 1
        assert jobs[0].job_id == "456"

    def test_missing_id_defaults_to_empty_string(self) -> None:
        store = GitHubCi()
        payload = json.dumps({"jobs": [{"name": "lint", "conclusion": "success", "steps": []}]})
        with patch("coord.ci_github.subprocess.run", return_value=_gh_result(payload)):
            jobs = store.list_jobs_for_run("acme/api", "1")
        assert jobs[0].job_id == ""


# ── _bound_log_excerpt ───────────────────────────────────────────────────────


class TestBoundLogExcerpt:
    def test_short_text_is_unchanged_and_not_truncated(self) -> None:
        text = "line1\nline2\n"
        excerpt, truncated = _bound_log_excerpt(text)
        assert excerpt == "line1\nline2"
        assert truncated is False

    def test_line_count_bound_keeps_the_tail(self) -> None:
        lines = [f"line{i}" for i in range(CI_FIX_LOG_MAX_LINES + 50)]
        excerpt, truncated = _bound_log_excerpt("\n".join(lines))
        assert truncated is True
        result_lines = excerpt.split("\n")
        assert len(result_lines) == CI_FIX_LOG_MAX_LINES
        # The tail, not the head, survives.
        assert result_lines[-1] == lines[-1]
        assert result_lines[0] == lines[50]

    def test_byte_count_bound_keeps_the_tail(self) -> None:
        # One line, no newlines to trip the line-count bound, but well over
        # the byte bound.
        text = "x" * (CI_FIX_LOG_MAX_BYTES * 2)
        excerpt, truncated = _bound_log_excerpt(text)
        assert truncated is True
        assert len(excerpt.encode("utf-8")) <= CI_FIX_LOG_MAX_BYTES
        assert excerpt == text[-len(excerpt):]


# ── _extract_relevant_log_lines (#3245) ──────────────────────────────────────


class TestExtractRelevantLogLines:
    def test_no_match_reports_unmatched(self) -> None:
        text = "running...\nsetup complete\ncleaning up...\n"
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is False
        assert truncated is False
        assert excerpt == ""

    def test_empty_text_reports_unmatched(self) -> None:
        excerpt, truncated, matched = _extract_relevant_log_lines("")
        assert (excerpt, truncated, matched) == ("", False, False)

    def test_annotation_error_line_is_selected(self) -> None:
        text = (
            "warning: use of deprecated function `foo`\n"
            "##[error]coord-tui fails to compile against this PR's quadraui\n"
            "Cleaning up orphan processes\n"
        )
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is True
        assert truncated is False
        assert "##[error]coord-tui fails to compile" in excerpt

    def test_rust_error_is_paired_with_its_location(self) -> None:
        text = (
            "Compiling coord-tui v0.1.0\n"
            "error[E0433]: failed to resolve: use of undeclared crate `foo`\n"
            " --> src/lib.rs:12:5\n"
            "  |\n"
            "12 | use foo::bar;\n"
            "  |     ^^^ use of undeclared crate `foo`\n"
        )
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is True
        assert excerpt == (
            "error[E0433]: failed to resolve: use of undeclared crate `foo`\n"
            " --> src/lib.rs:12:5"
        )

    def test_never_includes_runner_echo_of_step_script_or_cleanup(self) -> None:
        """quadraui#913, leg `453bc22c` (#3245's motivating evidence): the
        excerpt must contain the `##[error]` line and NOT the gate's own
        echoed bash source or the post-job git-config cleanup around it."""
        text = "\n".join([
            "warning: use of deprecated function `old_api` (edition 2024)",
            "warning: use of deprecated function `old_api2` (edition 2024)",
            'if [ "failure" = "failure" ]; then',
            '  echo "downstream consumer broke"',
            "fi",
            "##[error]coord-tui fails to compile against this PR's quadraui "
            "but builds fine against develop's tip",
            "Post job cleanup.",
            "/usr/bin/git config --local --unset-all http.https://github.com/.extraheader",
            "Node.js 16 actions are deprecated.",
        ])
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is True
        assert "##[error]coord-tui fails to compile" in excerpt
        assert 'if [ "failure" = "failure" ]' not in excerpt
        assert "echo " not in excerpt
        assert "git config" not in excerpt
        assert "Post job cleanup" not in excerpt

    def test_warnings_included_only_when_budget_remains(self) -> None:
        text = (
            "##[error]top priority line\n"
            "warning: this should still fit under budget\n"
        )
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is True
        assert truncated is False
        assert "top priority line" in excerpt
        assert "this should still fit under budget" in excerpt

    def test_warnings_dropped_before_higher_priority_lines_when_over_budget(self) -> None:
        # A rust diagnostic pair (2 lines, higher priority) plus enough
        # `warning:` units to blow the line-count budget on their own —
        # the diagnostic pair must survive intact and the LATEST warnings
        # (lowest priority, added last) are what gets cut, never the pair.
        warnings = [f"warning: noise line {i}" for i in range(CI_FIX_LOG_MAX_LINES + 10)]
        text = (
            "error[E0433]: unresolved import `foo`\n"
            " --> src/lib.rs:1:1\n" + "\n".join(warnings)
        )
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is True
        assert truncated is True
        assert "error[E0433]: unresolved import `foo`" in excerpt
        assert " --> src/lib.rs:1:1" in excerpt
        result_lines = excerpt.split("\n")
        assert len(result_lines) <= CI_FIX_LOG_MAX_LINES
        # The pair survives whole; some tail-of-priority-list warnings do
        # NOT survive (budget was deliberately blown).
        assert "noise line 0" in excerpt
        assert f"noise line {CI_FIX_LOG_MAX_LINES + 9}" not in excerpt

    def test_oversized_single_unit_falls_back_to_bounded_slice(self) -> None:
        text = "##[error]" + ("x" * (CI_FIX_LOG_MAX_BYTES * 2))
        excerpt, truncated, matched = _extract_relevant_log_lines(text)
        assert matched is True
        assert truncated is True
        assert excerpt != ""
        assert len(excerpt.encode("utf-8")) <= CI_FIX_LOG_MAX_BYTES


# ── build_ci_failure_detail ──────────────────────────────────────────────────


class _StubCiStore:
    def __init__(self, checks: list[CheckRun], jobs_by_run: dict[str, list[JobRun]]) -> None:
        self._checks = checks
        self._jobs_by_run = jobs_by_run

    def list_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]:
        return self._checks

    def list_jobs_for_run(self, repo: str, run_id: str) -> list[JobRun]:
        return self._jobs_by_run.get(run_id, [])


def _failed_check(*, name: str = "Test (Linux, headless)", run_id: str = "999") -> CheckRun:
    return CheckRun(
        name=name, status="completed", conclusion="failure",
        url=f"https://github.com/acme/api/actions/runs/{run_id}",
        run_id=run_id, started_at=None, completed_at=None,
    )


class TestBuildCiFailureDetail:
    def test_no_failed_checks_returns_none(self) -> None:
        passing = CheckRun(
            name="lint", status="completed", conclusion="success",
            url="", run_id="1", started_at=None, completed_at=None,
        )
        store = _StubCiStore(checks=[passing], jobs_by_run={})
        assert build_ci_failure_detail(store, "acme/api", 42) is None

    def test_names_failing_job_and_step_and_carries_bounded_log(self) -> None:
        """#3114 black-box acceptance: the built detail names the failing
        test/job the CI-fix worker needs, straight from a fixture failed
        run — no `gh` rediscovery required.

        #3245: the log fixture uses a `##[error]` annotation line — exactly
        what GitHub Actions itself always appends to a failing step's log
        (at minimum `##[error]Process completed with exit code 1.`) — since
        `log_excerpt` is now extracted BY RELEVANCE rather than by tail
        position; plain unstructured text (the old fixture) would no
        longer surface at all.
        """
        check = _failed_check()
        job = JobRun(
            name=check.name, conclusion="failure", runner_name="GitHub Actions 1",
            steps=[
                JobStep(name="Set up job", conclusion="success"),
                JobStep(name="Run tests", conclusion="failure"),
            ],
            job_id="456",
        )
        store = _StubCiStore(checks=[check], jobs_by_run={"999": [job]})

        with patch(
            "coord.ci_github.github_ops.get_job_log",
            return_value=(
                "running...\n"
                "##[error]FAIL: test_i_0_ctrl_d_keys_off_last_keystroke\n"
            ),
        ) as get_log:
            detail = build_ci_failure_detail(store, "acme/api", 42)

        get_log.assert_called_once_with("acme/api", "456")
        assert detail is not None
        assert detail.check_name == check.name
        assert detail.job_name == check.name
        assert detail.step_name == "Run tests"
        assert "test_i_0_ctrl_d_keys_off_last_keystroke" in detail.log_excerpt
        assert detail.run_url == f"https://github.com/acme/api/actions/runs/999"
        assert detail.truncated is False
        assert detail.no_diagnostics_matched is False

    def test_verdictless_job_shape_sets_verdictless_job_true(self) -> None:
        """quadraui#3204's own shape (#4282): a job that never got past
        "Set up job" is `is_verdictless_job`-true — decided from job/step
        METADATA, carried straight through to `CIFailureDetail` so a
        caller never has to re-derive it from the (possibly empty, once
        filtered) log excerpt."""
        check = _failed_check()
        job = JobRun(
            name=check.name, conclusion="failure", runner_name="GitHub Actions 1",
            steps=[JobStep(name="Set up job", conclusion="failure")],
            job_id="456",
        )
        store = _StubCiStore(checks=[check], jobs_by_run={"999": [job]})

        with patch("coord.ci_github.github_ops.get_job_log", return_value=""):
            detail = build_ci_failure_detail(store, "acme/api", 42)

        assert detail is not None
        assert detail.verdictless_job is True

    def test_real_failing_step_sets_verdictless_job_false(self) -> None:
        """A job that ran a real "Run tests" step is NOT verdictless, even
        though its (relevance-filtered) log excerpt can independently come
        back empty for an unrelated reason (#4282 review) — the two
        questions are decided separately."""
        check = _failed_check()
        job = JobRun(
            name=check.name, conclusion="failure", runner_name="GitHub Actions 1",
            steps=[
                JobStep(name="Set up job", conclusion="success"),
                JobStep(name="Run tests", conclusion="failure"),
            ],
            job_id="456",
        )
        store = _StubCiStore(checks=[check], jobs_by_run={"999": [job]})

        with patch(
            "coord.ci_github.github_ops.get_job_log",
            return_value="FAILED tests/test_widget.py::test_shape\n",
        ):
            detail = build_ci_failure_detail(store, "acme/api", 42)

        assert detail is not None
        assert detail.verdictless_job is False

    def test_no_matching_job_leaves_job_and_step_empty(self) -> None:
        check = _failed_check()
        store = _StubCiStore(checks=[check], jobs_by_run={"999": []})
        detail = build_ci_failure_detail(store, "acme/api", 42)
        assert detail is not None
        assert detail.check_name == check.name
        assert detail.job_name == ""
        assert detail.step_name == ""
        assert detail.log_excerpt == ""

    def test_no_diagnostics_matched_set_when_fetched_log_has_no_diagnostics(self) -> None:
        """#3245 acceptance: a log with no matching diagnostics produces an
        explicit signal the briefing renders as a "no diagnostics" note,
        rather than silently falling back to a tail excerpt."""
        check = _failed_check()
        job = JobRun(
            name=check.name, conclusion="failure", runner_name="GitHub Actions 1",
            steps=[JobStep(name="Run tests", conclusion="failure")],
            job_id="456",
        )
        store = _StubCiStore(checks=[check], jobs_by_run={"999": [job]})

        with patch(
            "coord.ci_github.github_ops.get_job_log",
            return_value="Set up job\nRun tests\nCleaning up orphan processes\n",
        ):
            detail = build_ci_failure_detail(store, "acme/api", 42)

        assert detail is not None
        assert detail.log_excerpt == ""
        assert detail.no_diagnostics_matched is True

    def test_no_diagnostics_matched_false_when_log_never_fetched(self) -> None:
        """Distinct from the above: no job/job_id means no fetch was even
        attempted, which is "no log available", not "log had nothing"."""
        check = _failed_check()
        store = _StubCiStore(checks=[check], jobs_by_run={"999": []})
        detail = build_ci_failure_detail(store, "acme/api", 42)
        assert detail is not None
        assert detail.log_excerpt == ""
        assert detail.no_diagnostics_matched is False

    def test_log_fetch_failure_degrades_to_none_not_partial(self) -> None:
        """#3114's documented fail-soft contract: a throttled/rate-limited
        log fetch falls back to "today's one-line summary" — i.e. no
        detail at all — rather than raising or handing back a partial
        detail with an empty log excerpt."""
        check = _failed_check()
        job = JobRun(
            name=check.name, conclusion="failure", runner_name="r",
            steps=[JobStep(name="Run tests", conclusion="failure")],
            job_id="456",
        )
        store = _StubCiStore(checks=[check], jobs_by_run={"999": [job]})

        with patch(
            "coord.ci_github.github_ops.get_job_log",
            side_effect=RuntimeError("gh api ... rate limited"),
        ):
            detail = build_ci_failure_detail(store, "acme/api", 42)

        assert detail is None

    def test_checks_read_failure_returns_none_not_raises(self) -> None:
        """#3114 acceptance: a raising fetcher degrades gracefully — the
        caller (`coord.commands.merge._dispatch_ci_fixes`) falls back to
        the plain `checks_summary` briefing rather than being blocked."""
        class _RaisingCiStore:
            def list_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]:
                raise RuntimeError("gh throttled")

            def list_jobs_for_run(self, repo: str, run_id: str) -> list[JobRun]:
                return []

        assert build_ci_failure_detail(_RaisingCiStore(), "acme/api", 42) is None


# ── #4566: command extraction + multi-check failure detail ─────────────────


def _group_log(
    step_name: str, command: str, *, env: dict[str, str] | None = None,
    extra_after: str = "",
) -> str:
    """Build a synthetic GitHub Actions job log containing exactly one
    `##[group]<step_name>` / `##[endgroup]` block for *step_name*, shaped
    the way GitHub's own log viewer renders a `run:` step (#4566) — a
    timestamp-prefixed command line, a `shell:` line, then (only when
    *env* is given) a bare `env:` line followed by indented pairs."""
    ts = "2026-05-24T12:34:56.0000000Z"
    lines = [f"{ts} ##[group]{step_name}", f"{ts} {command}", f"{ts} shell: /bin/bash -e {{0}}"]
    if env:
        lines.append(f"{ts} env:")
        for k, v in env.items():
            lines.append(f"{ts}   {k}: {v}")
    lines.append(f"{ts} ##[endgroup]")
    if extra_after:
        lines.append(f"{ts} {extra_after}")
    return "\n".join(lines) + "\n"


class TestExtractStepCommand:
    def test_extracts_command_and_env(self) -> None:
        log = _group_log("Run cargo package", "cargo package", env={"RUSTFLAGS": "-D warnings"})
        command, reason = _extract_step_command(log, "Run cargo package")
        assert reason == ""
        assert command == "RUSTFLAGS=-D warnings cargo package"

    def test_extracts_command_with_no_env(self) -> None:
        log = _group_log("Run cargo test", "cargo test -p foo --features bar")
        command, reason = _extract_step_command(log, "Run cargo test")
        assert reason == ""
        assert command == "cargo test -p foo --features bar"

    def test_missing_group_header_reports_unavailable(self) -> None:
        log = _group_log("Run cargo package", "cargo package")
        command, reason = _extract_step_command(log, "Run something else")
        assert command == ""
        assert "could not locate a log group" in reason

    def test_non_run_step_has_no_shell_line_reports_unavailable(self) -> None:
        ts = "2026-05-24T12:34:56.0000000Z"
        log = (
            f"{ts} ##[group]Run actions/checkout@v4\n"
            f"{ts} with:\n"
            f"{ts}   fetch-depth: 0\n"
            f"{ts} ##[endgroup]\n"
        )
        command, reason = _extract_step_command(log, "Run actions/checkout@v4")
        assert command == ""
        assert "not a `run:` step" in reason

    def test_empty_log_reports_unavailable(self) -> None:
        command, reason = _extract_step_command("", "Run cargo package")
        assert command == ""
        assert reason == "no job log was fetched for this check"

    def test_no_step_name_reports_unavailable(self) -> None:
        log = _group_log("Run cargo package", "cargo package")
        command, reason = _extract_step_command(log, "")
        assert command == ""
        assert reason == "no failing step was identified for this check"


def _check(*, name: str, run_id: str) -> CheckRun:
    return CheckRun(
        name=name, status="completed", conclusion="failure",
        url=f"https://github.com/acme/api/actions/runs/{run_id}",
        run_id=run_id, started_at=None, completed_at=None,
    )


class _MultiStubCiStore:
    """Like `_StubCiStore` above, but usable for a multi-check roster."""

    def __init__(self, checks: list[CheckRun], jobs_by_run: dict[str, list[JobRun]]) -> None:
        self._checks = checks
        self._jobs_by_run = jobs_by_run

    def list_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]:
        return self._checks

    def list_jobs_for_run(self, repo: str, run_id: str) -> list[JobRun]:
        return self._jobs_by_run.get(run_id, [])


class TestBuildCiFailureDetails:
    def test_no_failed_checks_returns_empty_list(self) -> None:
        passing = CheckRun(
            name="lint", status="completed", conclusion="success",
            url="", run_id="1", started_at=None, completed_at=None,
        )
        store = _MultiStubCiStore(checks=[passing], jobs_by_run={})
        assert build_ci_failure_details(store, "acme/api", 42) == []

    def test_checks_read_failure_returns_empty_list_not_raises(self) -> None:
        class _RaisingCiStore:
            def list_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]:
                raise RuntimeError("gh throttled")

            def list_jobs_for_run(self, repo: str, run_id: str) -> list[JobRun]:
                return []

        assert build_ci_failure_details(_RaisingCiStore(), "acme/api", 42) == []

    def test_two_failing_checks_both_named_each_with_own_command(self) -> None:
        """#4566 acceptance: a PR with two failing checks yields a roster
        naming BOTH, each carrying the exact command its own failing step
        ran — quadraui#4120's own shape (`cargo package` and
        `readme_truth.rs` red at once)."""
        check_a = _check(name="cargo package (build verification)", run_id="111")
        check_b = _check(name="readme_truth.rs (version-string guard)", run_id="222")
        job_a = JobRun(
            name=check_a.name, conclusion="failure", runner_name="r",
            steps=[JobStep(name="Run cargo package", conclusion="failure")],
            job_id="aaa",
        )
        job_b = JobRun(
            name=check_b.name, conclusion="failure", runner_name="r",
            steps=[JobStep(name="Run readme_truth test", conclusion="failure")],
            job_id="bbb",
        )
        store = _MultiStubCiStore(
            checks=[check_a, check_b],
            jobs_by_run={"111": [job_a], "222": [job_b]},
        )
        logs = {
            "aaa": _group_log(
                "Run cargo package", "cargo package", env={"RUSTFLAGS": "-D warnings"},
                extra_after="##[error]package verification failed",
            ),
            "bbb": _group_log(
                "Run readme_truth test", "cargo test -p quadraui --test readme_truth",
                extra_after="##[error]version string mismatch",
            ),
        }

        def _fake_get_job_log(repo: str, job_id: str) -> str:
            return logs[job_id]

        with patch("coord.ci_github.github_ops.get_job_log", side_effect=_fake_get_job_log):
            details = build_ci_failure_details(store, "acme/api", 42)

        assert [d.check_name for d in details] == [check_a.name, check_b.name]
        assert details[0].command == "RUSTFLAGS=-D warnings cargo package"
        assert details[0].command_unavailable_reason == ""
        assert details[1].command == "cargo test -p quadraui --test readme_truth"
        assert details[1].command_unavailable_reason == ""

    def test_command_unavailable_reason_set_when_command_cannot_be_read(self) -> None:
        """#4566 acceptance: a failing check whose command can't be read
        produces an explicit "unavailable" reason instead of a silent gap."""
        check = _check(name="lint", run_id="111")
        job = JobRun(
            name=check.name, conclusion="failure", runner_name="r",
            steps=[JobStep(name="Run lint", conclusion="failure")],
            job_id="aaa",
        )
        store = _MultiStubCiStore(checks=[check], jobs_by_run={"111": [job]})

        # The log has no `##[group]Run lint` block at all — e.g. a log
        # fetch that returned something unrelated/truncated.
        with patch(
            "coord.ci_github.github_ops.get_job_log",
            return_value="some other unrelated output\n",
        ):
            details = build_ci_failure_details(store, "acme/api", 42)

        assert len(details) == 1
        assert details[0].command == ""
        assert details[0].command_unavailable_reason != ""

    def test_one_check_enrichment_failure_does_not_drop_others(self) -> None:
        """Best-effort per-check: one check's log fetch raising must not
        drop it from the roster or take down the other, still-enrichable
        checks (#4566)."""
        check_a = _check(name="broken", run_id="111")
        check_b = _check(name="ok", run_id="222")
        job_a = JobRun(
            name=check_a.name, conclusion="failure", runner_name="r",
            steps=[JobStep(name="Run broken", conclusion="failure")], job_id="aaa",
        )
        job_b = JobRun(
            name=check_b.name, conclusion="failure", runner_name="r",
            steps=[JobStep(name="Run ok", conclusion="failure")], job_id="bbb",
        )
        store = _MultiStubCiStore(
            checks=[check_a, check_b], jobs_by_run={"111": [job_a], "222": [job_b]},
        )

        def _fake_get_job_log(repo: str, job_id: str) -> str:
            if job_id == "aaa":
                raise RuntimeError("gh throttled")
            return _group_log("Run ok", "cargo test")

        with patch("coord.ci_github.github_ops.get_job_log", side_effect=_fake_get_job_log):
            details = build_ci_failure_details(store, "acme/api", 42)

        assert [d.check_name for d in details] == [check_a.name, check_b.name]
        assert details[0].command == ""
        assert details[1].command == "cargo test"

    def test_total_log_budget_stays_bounded_with_many_failing_checks(self) -> None:
        """#4566 acceptance: the per-check log-excerpt budget shrinks as
        more checks fail, so a PR with many red checks doesn't multiply
        the single-check #3114 budget by however many there are."""
        n = 10
        checks = [_check(name=f"check-{i}", run_id=str(i)) for i in range(n)]
        jobs_by_run = {
            str(i): [
                JobRun(
                    name=f"check-{i}", conclusion="failure", runner_name="r",
                    steps=[JobStep(name=f"Run step {i}", conclusion="failure")],
                    job_id=f"job-{i}",
                )
            ]
            for i in range(n)
        }
        store = _MultiStubCiStore(checks=checks, jobs_by_run=jobs_by_run)
        # Every log carries far more `##[error]` lines than the per-check
        # share of the budget could ever hold.
        noisy_log = "\n".join(f"##[error]failure line {i}" for i in range(500)) + "\n"

        with patch("coord.ci_github.github_ops.get_job_log", return_value=noisy_log):
            details = build_ci_failure_details(store, "acme/api", 42)

        assert len(details) == n
        total_bytes = sum(len(d.log_excerpt.encode("utf-8")) for d in details)
        # Divided across 10 checks, bounded below by the per-check floor —
        # never anywhere near 10x the single-check CI_FIX_LOG_MAX_BYTES cap.
        assert total_bytes <= CI_FIX_LOG_MAX_BYTES + n * CI_FIX_MULTI_CHECK_LOG_MIN_BYTES
        for d in details:
            assert len(d.log_excerpt.encode("utf-8")) <= CI_FIX_MULTI_CHECK_LOG_MIN_BYTES
            assert len(d.log_excerpt.splitlines()) <= CI_FIX_MULTI_CHECK_LOG_MIN_LINES


class TestPrimaryCheckDetail:
    def test_empty_list_returns_none(self) -> None:
        assert primary_check_detail([]) is None

    def test_picks_first_enriched_entry(self) -> None:
        bare = CIFailureCheckDetail(check_name="bare")
        enriched = CIFailureCheckDetail(check_name="enriched", job_name="Job")
        assert primary_check_detail([bare, enriched]) is enriched

    def test_falls_back_to_first_when_none_enriched(self) -> None:
        first = CIFailureCheckDetail(check_name="first")
        second = CIFailureCheckDetail(check_name="second")
        assert primary_check_detail([first, second]) is first


class TestCheckDetailToFailureDetail:
    def test_narrows_to_ci_failure_detail_fields(self) -> None:
        detail = CIFailureCheckDetail(
            check_name="Test", job_name="Test", step_name="Run tests",
            log_excerpt="boom", run_url="https://example/run/1", truncated=True,
            no_diagnostics_matched=False, verdictless_job=False,
            command="cargo test", command_unavailable_reason="",
        )
        converted = check_detail_to_failure_detail(detail)
        assert converted.check_name == "Test"
        assert converted.job_name == "Test"
        assert converted.step_name == "Run tests"
        assert converted.log_excerpt == "boom"
        assert converted.run_url == "https://example/run/1"
        assert converted.truncated is True


class TestCiFailureCheckDetailsJson:
    def test_roundtrips_a_populated_list(self) -> None:
        details = [
            CIFailureCheckDetail(check_name="a", command="cargo package"),
            CIFailureCheckDetail(check_name="b", command_unavailable_reason="no log"),
        ]
        raw = ci_failure_check_details_to_json(details)
        assert ci_failure_check_details_from_json(raw) == details

    def test_empty_list_roundtrips(self) -> None:
        raw = ci_failure_check_details_to_json([])
        assert ci_failure_check_details_from_json(raw) == []

    def test_none_and_empty_raw_decode_to_none(self) -> None:
        assert ci_failure_check_details_from_json(None) is None
        assert ci_failure_check_details_from_json("") is None

    def test_malformed_json_fails_soft_to_none(self) -> None:
        assert ci_failure_check_details_from_json("{not json") is None

    def test_pre_4566_single_detail_object_decodes_to_none(self) -> None:
        """A pre-#4566 cached `CIFailureDetail` row is a JSON OBJECT, not a
        list — must fail soft, not raise, when read by the new decoder."""
        assert ci_failure_check_details_from_json(
            '{"check_name": "Test", "job_name": "Test"}',
        ) is None
