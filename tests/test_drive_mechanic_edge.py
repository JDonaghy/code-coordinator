"""#4212: the drive's Test-failure edge drives BOTH halves of the #4094
mechanic lane — the dispatch, even once the ordinary fix-round ceiling is
reached, and the grading of the leg's own diff once it finishes.

`coord.drive._decide_test` routes a `mechanical` triage verdict to `coord
mechanic-dispatch` (which reaches `coord.board_doctor_permissions.
sweep_dispatch_mechanic_leg` via `coord.board_doctor_policy.
dispatch_mechanic_leg_for_triage`), and, once the dispatched leg's own row
reads `done` with no Test verdict of its own, to `coord mechanic-grade`
(`coord.board_doctor_permissions.sweep_grade_mechanic_leg`, which grades the
pushed diff through `mechanic_leg_verdict`/`mechanic_leg_within_bound` and
falls back through `_mechanic_fallback_fix_round`). Without the dispatch
half a mechanical Test failure discovered on the fix round that happens to
hit `max_fix_rounds` died outright (claude-coordinator#4202); without the
grading half every leg was briefed on a bound nothing applied, and a scoped
Test pass was unreachable.

Reuses `tests/test_drive.py`'s `FakeVerifier`/`step`/`done_work` helpers
directly, the same sibling-module pattern `tests/test_drive_machine_fault.py`
already uses — this is deliberately not inlined into that (already very
large) file.
"""

from __future__ import annotations

import pytest

import coord.failure_triage as failure_triage
from coord.audit import query_audit_log, record_audit
from coord.board_doctor_permissions import (
    MECHANIC_LEG_ATTESTATION_MARKER,
    MECHANIC_LEG_DISPATCHED_EVENT,
    latest_mechanic_leg_dispatch,
    parse_mechanic_leg_attestation,
    sweep_grade_mechanic_leg,
)
from coord.config import Config
from coord.drive import DriveCounters, DriveOptions
from coord.models import Assignment, Board, Machine, Repo
from tests.test_drive import done_work, step, FakeVerifier

MECHANICAL_VERDICT = failure_triage.TriageVerdict(
    bucket=failure_triage.BUCKET_MECHANICAL,
    diagnosis="ratchet off by one in tests/test_foo.py",
    repro_capability=None,
    proposed_scope=failure_triage.ProposedScope(
        files=("tests/test_foo.py",), estimated_line_delta=1,
    ),
    confidence=0.95,
    via="model",
)

SUBSTANTIVE_VERDICT = failure_triage.TriageVerdict(
    bucket=failure_triage.BUCKET_SUBSTANTIVE,
    diagnosis="a real design disagreement in the diff",
    repro_capability=None,
    proposed_scope=failure_triage.ProposedScope(),
    confidence=0.8,
    via="model",
)


def _at_ceiling_counters(max_fix_rounds: int = 2) -> tuple[DriveCounters, DriveOptions]:
    """A #4202-shaped drive state: `max_fix_rounds` fix rounds already
    spent at a prior sha — exactly the state a third, mechanical Test
    failure at a fresh sha would find waiting for it."""
    counters = DriveCounters(fix_rounds=max_fix_rounds)
    opts = DriveOptions(machine="precision", max_fix_rounds=max_fix_rounds)
    return counters, opts


def test_mechanical_verdict_dispatches_the_mechanic_leg_past_the_ceiling():
    """A replay of the #4202 shape — the fix-round ceiling is already
    reached, the triage verdict is `mechanical` — dispatches one mechanic
    leg within this same tick instead of dying. The fix-round counter is
    left exactly where the ceiling put it."""
    sha = "ccc"
    counters, opts = _at_ceiling_counters()
    v = FakeVerifier(head_sha=sha, triage_verdict=MECHANICAL_VERDICT)
    s = done_work(work_test_state="failed", work_test_reason="ratchet off by one")

    action = step(s, opts, counters=counters, verifier=v)

    assert not action.is_exit
    assert action.command[0] == "mechanic-dispatch"
    assert counters.fix_rounds == opts.max_fix_rounds
    assert counters.test_retry_sha == sha


def test_substantive_verdict_still_dies_at_the_ceiling():
    """A `substantive` verdict gets no ceiling bypass — the row dies at
    the ceiling with the ordinary exhausted-budget message."""
    sha = "ccc"
    counters, opts = _at_ceiling_counters()
    v = FakeVerifier(head_sha=sha, triage_verdict=SUBSTANTIVE_VERDICT)
    s = done_work(work_test_state="failed", work_test_reason="3 failed")

    action = step(s, opts, counters=counters, verifier=v)

    assert action.is_exit
    assert f"after {opts.max_fix_rounds} fix round(s)" in action.message


def test_no_verdict_still_dies_at_the_ceiling():
    """A degraded `None` triage verdict (no classifier available) still
    dies at the ceiling, exactly like `substantive` — only `mechanical`
    bypasses it."""
    sha = "ccc"
    counters, opts = _at_ceiling_counters()
    v = FakeVerifier(head_sha=sha, triage_bucket=None)
    s = done_work(work_test_state="failed", work_test_reason="3 failed")

    action = step(s, opts, counters=counters, verifier=v)

    assert action.is_exit
    assert f"after {opts.max_fix_rounds} fix round(s)" in action.message


def test_second_failure_at_the_same_sha_does_not_redispatch_a_mechanic_leg():
    """A second Test failure at the SAME head sha, still at the ceiling,
    does not dispatch a second mechanic leg — it dies, exactly like any
    other exhausted-ceiling row, without re-running the triage classifier a
    second time for this sha."""
    sha = "ccc"
    counters, opts = _at_ceiling_counters()
    v = FakeVerifier(head_sha=sha, triage_verdict=MECHANICAL_VERDICT)
    s = done_work(work_test_state="failed", work_test_reason="ratchet off by one")

    first = step(s, opts, counters=counters, verifier=v)
    assert first.command[0] == "mechanic-dispatch"

    # Simulate the drive warning on a decline (`on_error="warn"`) and
    # polling again at the same sha. `test_state` is still "failed" — the
    # outcome is unaffected by whether `mechanic-dispatch` also annotated
    # `work_test_reason` in between, since this branch keys off
    # `test_retry_sha`, not the reason text.
    second = step(s, opts, counters=counters, verifier=v)

    assert second.is_exit
    assert f"after {opts.max_fix_rounds} fix round(s)" in second.message
    assert v.triage_test_failure_calls == 1
    assert counters.fix_rounds == opts.max_fix_rounds


def test_mechanical_verdict_below_the_ceiling_is_unaffected():
    """A `mechanical` verdict with fix rounds still available dispatches
    the mechanic leg the same way it does at the ceiling, spending neither
    the retry latch's sibling budget nor a fix round."""
    sha = "aaa"
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_fix_rounds=2)
    v = FakeVerifier(head_sha=sha, triage_verdict=MECHANICAL_VERDICT)
    s = done_work(work_test_state="failed", work_test_reason="ratchet off by one")

    action = step(s, opts, counters=counters, verifier=v)

    assert action.command[0] == "mechanic-dispatch"
    assert counters.fix_rounds == 0


def test_mechanical_verdict_dispatches_past_the_ceiling_with_no_head_sha():
    """The other half of the new `elif ceiling_reached` branch: no `branch_
    sha` at all (the verifier can't resolve one) still dies at the ceiling,
    the same as a second failure at an already-routed sha — the triage
    classifier is never even reached without a sha to key the retry/
    mechanic-leg budgets on."""
    counters, opts = _at_ceiling_counters()
    v = FakeVerifier(head_sha=None, triage_verdict=MECHANICAL_VERDICT)
    s = done_work(work_test_state="failed", work_test_reason="ratchet off by one")

    action = step(s, opts, counters=counters, verifier=v)

    assert action.is_exit
    assert f"after {opts.max_fix_rounds} fix round(s)" in action.message
    assert v.triage_test_failure_calls == 0


# ── the grading half: `coord mechanic-grade` ──────────────────────────────


SMALL_DIFF = (
    "diff --git a/tests/test_foo.py b/tests/test_foo.py\n"
    "--- a/tests/test_foo.py\n+++ b/tests/test_foo.py\n"
    "@@ -1,1 +1,1 @@\n-assert n == 2\n+assert n == 3\n"
)

BIG_DIFF = (
    "diff --git a/tests/test_foo.py b/tests/test_foo.py\n"
    "--- a/tests/test_foo.py\n+++ b/tests/test_foo.py\n"
    "@@ -1,1 +1,80 @@\n" + "".join(f"+line {i}\n" for i in range(80))
)

GREEN_ATTESTATION = (
    "### Summary\n"
    "Bumped the ratchet.\n"
    f"{MECHANIC_LEG_ATTESTATION_MARKER} repro=yes stages=green public-api=no\n"
)


def test_a_finished_mechanic_leg_is_graded_before_the_full_test_stage():
    """The leg's own row is the issue's newest work-like row and carries no
    Test verdict of its own. Instead of waiting for the full Test fan-out,
    the drive asks `coord mechanic-grade` to grade the pushed diff against
    #4094's bound first."""
    counters = DriveCounters(mechanic_leg_dispatched_sha="ccc")
    opts = DriveOptions(machine="precision", max_fix_rounds=2)
    s = done_work(work_aid="mech-1", work_test_state="")

    action = step(s, opts, counters=counters, verifier=FakeVerifier())

    assert action.command == ("mechanic-grade", s.repo, str(s.issue))
    # A decline is an ordinary outcome, exactly like the dispatch half's.
    assert action.on_error == "warn"
    assert counters.mechanic_leg_graded_aid == "mech-1"


def test_grading_is_asked_for_once_per_row():
    """`coord mechanic-grade` returns before the board shows what it wrote,
    so the next poll sees a byte-identical state — the latch is what keeps
    that from re-grading the same row every poll."""
    counters = DriveCounters(mechanic_leg_dispatched_sha="ccc")
    opts = DriveOptions(machine="precision", max_fix_rounds=2)
    s = done_work(work_aid="mech-1", work_test_state="")

    first = step(s, opts, counters=counters, verifier=FakeVerifier())
    assert first.command[0] == "mechanic-grade"

    second = step(s, opts, counters=counters, verifier=FakeVerifier())

    assert second.kind == "wait"
    assert not second.command


def test_a_row_with_no_mechanic_leg_dispatched_just_waits_for_the_test_stage():
    """Every ordinary row reaches the same `test_state == ""` branch — it
    must keep waiting for the Test stage coord dispatches itself, never pay
    for a grading call there is nothing to grade for."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_fix_rounds=2)
    s = done_work(work_aid="w1", work_test_state="")

    action = step(s, opts, counters=counters, verifier=FakeVerifier())

    assert action.kind == "wait"
    assert counters.mechanic_leg_graded_aid == ""


def test_the_dispatch_arms_the_grading_call_site():
    """The two halves are one lane: the same `_decide_test` call that
    dispatches the leg past the ceiling is what arms the grading call for
    the row that leg becomes."""
    sha = "ccc"
    counters, opts = _at_ceiling_counters()
    v = FakeVerifier(head_sha=sha, triage_verdict=MECHANICAL_VERDICT)
    failed = done_work(work_test_state="failed", work_test_reason="ratchet off by one")

    dispatch = step(failed, opts, counters=counters, verifier=v)
    assert dispatch.command[0] == "mechanic-dispatch"
    assert counters.mechanic_leg_dispatched_sha == sha

    # The leg's own fresh row, as the next poll finds it.
    leg_row = done_work(work_aid="mech-1", work_test_state="")
    grade = step(leg_row, opts, counters=counters, verifier=v)

    assert grade.command == ("mechanic-grade", leg_row.repo, str(leg_row.issue))
    assert counters.fix_rounds == opts.max_fix_rounds


# ── the leg's own attestation ─────────────────────────────────────────────


def test_attestation_parses_a_well_formed_marker():
    att = parse_mechanic_leg_attestation(GREEN_ATTESTATION)

    assert att.repro_succeeded is True
    assert att.stages_green is True
    assert att.touches_public_api is False


def test_attestation_fails_closed_without_a_marker():
    """A leg cannot earn a scoped Test pass by saying nothing — all three
    fields land on the refusing side, and the reason is carried into the
    fallback fix round's evidence rather than dropped."""
    att = parse_mechanic_leg_attestation("### Summary\nFixed it, pushed.\n")

    assert att.repro_succeeded is False
    assert att.stages_green is False
    assert att.touches_public_api is True
    assert att.notes
    assert any("no" in note.lower() for note in att.notes)


@pytest.mark.parametrize(
    "line",
    [
        f"{MECHANIC_LEG_ATTESTATION_MARKER} repro=yes stages=red public-api=no",
        f"{MECHANIC_LEG_ATTESTATION_MARKER} repro=no stages=green public-api=no",
        f"{MECHANIC_LEG_ATTESTATION_MARKER} repro=yes stages=green public-api=yes",
        f"{MECHANIC_LEG_ATTESTATION_MARKER} repro=yes stages=green",
        f"{MECHANIC_LEG_ATTESTATION_MARKER} nonsense",
    ],
)
def test_attestation_refuses_every_degraded_shape(line: str):
    att = parse_mechanic_leg_attestation(line)

    assert not (att.repro_succeeded and att.stages_green and not att.touches_public_api)
    assert att.notes


def test_attestation_takes_the_last_marker_line():
    att = parse_mechanic_leg_attestation(
        f"{MECHANIC_LEG_ATTESTATION_MARKER} repro=no stages=red public-api=yes\n"
        "Then I actually finished it.\n"
        f"{MECHANIC_LEG_ATTESTATION_MARKER} repro=yes stages=green public-api=no\n"
    )

    assert att.repro_succeeded is True
    assert att.touches_public_api is False


# ── sweep_grade_mechanic_leg: the production grading call ─────────────────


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


def _config() -> Config:
    return Config(
        repos=[
            Repo(
                name="api", github="acme/api", default_branch="main",
                test_command="pytest",
            ),
        ],
        machines=[
            Machine(
                name="laptop", host="laptop.tail",
                repos=["api"], repo_paths={"api": "/work/api"},
            ),
        ],
    )


def _leg(*, status: str = "done", summary: str | None = GREEN_ATTESTATION) -> Assignment:
    return Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1,
        issue_title="Fix the thing",
        assignment_id="mech-1",
        status=status,
        type="work",
        branch="issue-1-fix",
        dispatched_at=20.0,
        completion_summary=summary,
    )


def _board(leg: Assignment) -> Board:
    board = Board()
    older = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="Fix the thing", assignment_id="w1", status="done",
        type="work", branch="issue-1-fix", dispatched_at=10.0,
    )
    board.completed.append(older)
    if leg.status == "done":
        board.completed.append(leg)
    else:
        board.active.append(leg)
    return board


def _seed_rows(coord_db) -> None:
    for aid in ("w1", "mech-1"):
        coord_db.execute(
            "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
            "issue_number, issue_title, branch, type) "
            "VALUES (?, 'laptop', 'api', 1, 't', 'issue-1-fix', 'work')",
            (aid,),
        )
    coord_db.commit()


def _record_dispatch(*, sha: str = "oldsha", assignment_id: str = "mech-1") -> None:
    record_audit(
        tier="operational",
        category="board_doctor",
        event_type=MECHANIC_LEG_DISPATCHED_EVENT,
        actor="daemon",
        summary="board-doctor dispatched a mechanic leg for api#1",
        repo="api",
        issue=1,
        assignment_id=assignment_id,
        machine="laptop",
        details={
            "cause": "test_triage_mechanical",
            "evidence": ["1 failed"],
            "sha": sha,
            "repro_capability": None,
            "failed_stage_commands": ["pytest tests/test_foo.py"],
            "diagnosis": "ratchet off by one in tests/test_foo.py",
            "proposed_files": ["tests/test_foo.py"],
            "proposed_line_delta": 1,
            "confidence": 0.95,
            "via": "model",
        },
    )


def _fake_git(monkeypatch, *, head_sha: str = "newsha", diff: str = SMALL_DIFF) -> None:
    monkeypatch.setattr(
        "coord.github_ops.get_branch_sha",
        lambda repo, branch, **kw: head_sha,
    )
    monkeypatch.setattr(
        "coord.github_ops.get_compare_diff", lambda repo, base, head: diff,
    )
    monkeypatch.setattr(
        "coord.github_ops.get_compare_files",
        lambda repo, base, head: ["tests/test_foo.py"],
    )


def test_dispatch_record_round_trips_the_verdict_it_was_dispatched_on():
    """The grading half grades against the SAME verdict the dispatch was
    decided on, read back out of the audit log rather than re-classified by
    a second model call that could answer differently."""
    _record_dispatch()

    record = latest_mechanic_leg_dispatch("api", 1)

    assert record is not None
    assert record.assignment_id == "mech-1"
    assert record.sha == "oldsha"
    verdict = record.triage_verdict()
    assert verdict.bucket == failure_triage.BUCKET_MECHANICAL
    assert verdict.diagnosis == "ratchet off by one in tests/test_foo.py"
    assert verdict.proposed_scope.files == ("tests/test_foo.py",)


def test_a_bounded_attested_diff_records_a_scoped_test_pass(coord_db, monkeypatch):
    """The acceptance path: after a scoped pass the row carries a green
    Test gate, so it continues to Review instead of a second full Test
    fan-out — and no fix round was spent getting there."""
    _seed_rows(coord_db)
    _record_dispatch()
    _fake_git(monkeypatch)
    leg = _leg()

    grade = sweep_grade_mechanic_leg("api", 1, _board(leg), _config())

    assert grade["graded"] is True
    assert grade["scoped_pass"] is True
    row = coord_db.execute(
        "SELECT test_state, test_reason FROM assignments "
        "WHERE assignment_id='mech-1'"
    ).fetchone()
    assert row["test_state"] == "passed"
    assert "mechanic-leg-scoped" in row["test_reason"]


def test_an_over_bound_diff_falls_back_to_an_ordinary_fix_round(coord_db, monkeypatch):
    """The gate's other verdict, reachable from the same production call: a
    diff past #4094's line bound records NO Test pass and goes through
    `_mechanic_fallback_fix_round` instead."""
    _seed_rows(coord_db)
    _record_dispatch()
    _fake_git(monkeypatch, diff=BIG_DIFF)
    leg = _leg()
    client = _FakeHTTPClient({"id": "fallback-1"})

    grade = sweep_grade_mechanic_leg(
        "api", 1, _board(leg), _config(), http_client=client,
    )

    assert grade["graded"] is True
    assert grade["scoped_pass"] is False
    assert "bound" in grade["detail"]
    # The fallback actually dispatched the ordinary fix round, carrying the
    # bound check's own reasons — not a silent no-op.
    assert client.calls
    row = coord_db.execute(
        "SELECT test_state FROM assignments WHERE assignment_id='mech-1'"
    ).fetchone()
    assert row["test_state"] is None
    log = query_audit_log(event_type="mechanic_leg_bound_exceeded", repo="api", issue=1)
    assert len(log["entries"]) == 1


def test_a_leg_that_attested_nothing_never_self_blesses(coord_db, monkeypatch):
    """A bounded diff is not enough on its own — a leg that did not attest
    a reproduction and green stages falls back, and what it DID say travels
    to the fix round as evidence."""
    _seed_rows(coord_db)
    _record_dispatch()
    _fake_git(monkeypatch)
    leg = _leg(summary="### Summary\nPushed something, not sure it helps.\n")
    client = _FakeHTTPClient({"id": "fallback-1"})

    grade = sweep_grade_mechanic_leg(
        "api", 1, _board(leg), _config(), http_client=client,
    )

    assert grade["graded"] is True
    assert grade["scoped_pass"] is False
    row = coord_db.execute(
        "SELECT test_state FROM assignments WHERE assignment_id='mech-1'"
    ).fetchone()
    assert row["test_state"] is None


def test_a_leg_that_pushed_nothing_never_self_blesses(coord_db, monkeypatch):
    """The caller's own observation overrides the attestation: a branch head
    still sitting on the dispatch SHA cannot have gotten the failed stage
    commands green, whatever the leg claimed."""
    _seed_rows(coord_db)
    _record_dispatch()
    _fake_git(monkeypatch, head_sha="oldsha", diff="")
    leg = _leg()
    client = _FakeHTTPClient({"id": "fallback-1"})

    grade = sweep_grade_mechanic_leg(
        "api", 1, _board(leg), _config(), http_client=client,
    )

    assert grade["graded"] is True
    assert grade["scoped_pass"] is False
    row = coord_db.execute(
        "SELECT test_state FROM assignments WHERE assignment_id='mech-1'"
    ).fetchone()
    assert row["test_state"] is None


def test_grading_declines_while_the_leg_is_still_running(coord_db, monkeypatch):
    _seed_rows(coord_db)
    _record_dispatch()
    _fake_git(monkeypatch)
    leg = _leg(status="running")

    grade = sweep_grade_mechanic_leg("api", 1, _board(leg), _config())

    assert grade["graded"] is False
    assert grade["scoped_pass"] is False
    assert "not finished" in grade["detail"]


def test_grading_declines_when_the_row_already_has_a_verdict(coord_db, monkeypatch):
    """A second call can never re-grade a row this already answered for."""
    _seed_rows(coord_db)
    _record_dispatch()
    _fake_git(monkeypatch)
    leg = _leg()
    config = _config()

    first = sweep_grade_mechanic_leg("api", 1, _board(leg), config)
    assert first["scoped_pass"] is True

    second = sweep_grade_mechanic_leg("api", 1, _board(leg), config)

    assert second["graded"] is False
    assert "already carries" in second["detail"]


def test_grading_declines_when_something_newer_superseded_the_leg(coord_db, monkeypatch):
    """Once a newer work-like row exists (a fallback fix round, an ordinary
    one), the mechanic leg is no longer the row the pipeline looks at —
    grading it would write a Test verdict onto history."""
    _seed_rows(coord_db)
    _record_dispatch()
    _fake_git(monkeypatch)
    leg = _leg()
    board = _board(leg)
    board.completed.append(
        Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title="Fix the thing", assignment_id="fix-2", status="done",
            type="work", branch="issue-1-fix", dispatched_at=30.0,
        )
    )

    grade = sweep_grade_mechanic_leg("api", 1, board, _config())

    assert grade["graded"] is False
    assert "no longer" in grade["detail"]


def test_grading_declines_for_an_issue_that_never_had_a_mechanic_leg(coord_db):
    _seed_rows(coord_db)

    grade = sweep_grade_mechanic_leg("api", 1, _board(_leg()), _config())

    assert grade["graded"] is False
    assert "no mechanic-leg dispatch on record" in grade["detail"]
