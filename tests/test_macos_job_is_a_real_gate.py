"""#4318 (#4314 remainder c): the `macos` job in .github/workflows/test.yml is
a REAL gate now.

#4312 added real macOS verification behind `continue-on-error: true` while
the darwin-specific failures it turned up were being triaged: #4316 closed
the remaining `coord/agent.py` failures, #4317 fixed the `readlink -f`/
`mv -T` portability bugs in `scripts/coord-venv-rollback.sh`, and this issue
fixed the last one — `tests/test_worktree.py::TestPullRebaseDefault` picking
up whatever `pull.rebase` the machine running the suite already has set in
its own `~/.gitconfig`, rather than the worktree-scoped value the test
exists to check.

With all of those fixed, `continue-on-error: true` is removed from the job.
This is the regression guard for that: without it, someone re-adding
`continue-on-error` (job-level or per-step) silently downgrades the job back
to a green screenshot — the same "a gate that has never failed is not a
gate" failure mode `tests/test_windows_job_is_a_real_gate_2000.py` guards for
the `windows` job and `tests/test_ci_acceptance_gate_1950.py` guards for the
`acceptance` job.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "test.yml"


def _load_workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text())


def _macos_job() -> dict:
    jobs = _load_workflow().get("jobs") or {}
    job = jobs.get("macos")
    assert job is not None, (
        f"expected a 'macos' job in {WORKFLOW_PATH} — jobs present: "
        f"{sorted(jobs)}. #4312 added real macOS verification; if it is "
        "gone, nothing checks that coord works on macOS at all."
    )
    return job


def test_macos_job_runs_the_suite() -> None:
    steps = _macos_job().get("steps") or []
    runs = [s.get("run") for s in steps if isinstance(s.get("run"), str)]
    assert any("pytest" in r for r in runs), (
        "no step in the 'macos' job runs pytest — the job's whole point is "
        f"running the suite on macos-latest. Steps: {runs}"
    )


def test_macos_job_does_not_neuter_a_red_result() -> None:
    """No `continue-on-error`, at job level or on any step (#4318).

    Job level is called out specifically because #2026 found it is *worse*
    than useless: it softens the workflow-run conclusion while the `macos`
    **check** still reports `failure` to the Checks API, and
    `coord.ci_store._PASSING_CONCLUSIONS` is {success, skipped, neutral} with
    no notion of a non-blocking check — exactly what stalled the whole drive
    queue overnight on 2026-08-08.
    """
    job = _macos_job()
    assert job.get("continue-on-error") is not True, (
        "the 'macos' job has continue-on-error: true at the JOB level — "
        "#4312's remainder issues (#4314, #4316, #4317, #4318) all landed, "
        "so the job is expected to pass; swallowing its result turns a real "
        "gate back into a green screenshot"
    )
    for index, step in enumerate(job.get("steps") or []):
        assert step.get("continue-on-error") is not True, (
            f"step {index} ({step.get('run') or step.get('uses')!r}) of the "
            "'macos' job has continue-on-error: true — the known "
            "darwin-specific failures are fixed, so the job is expected to "
            "pass; swallowing its result turns a real gate back into a "
            "green screenshot"
        )
