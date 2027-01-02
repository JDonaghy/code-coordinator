"""#4555: an unreachable agent is not a dead one.

The macmini incident (quadraui#4130): the agent wedged (swap full, every
connection reset: "Recv failure: Connection reset by peer") while its
worker kept running. Once the agent answered again, its own `/status`
still listed the assignment **active** — the board had (wrongly) reaped it
to `lost` in the meantime, and nothing ever corrected that back.

This module tests the three shapes #4555 asks for:

1. a connection-reset-shaped failure from `/status` leaves a `running` row
   non-terminal (never `lost` on the spot — only a sustained #4303 streak
   past `HOST_UNREACHABLE_LOST_MINUTES` does that);
2. an agent that comes back and still lists a `lost`-guessed assignment as
   `active` flips the board back to `running`, and resumes any
   drive-queue row that gave up specifically because of that assignment;
3. `release propagate` (covered in `tests/test_cli_release_propagate.py`)
   treats an open #4303 streak as busy.
"""

from __future__ import annotations

import time

import httpx

from coord.config import Config
from coord.models import Assignment, Board, Machine, Repo
from coord.reconcile import (
    HOST_UNREACHABLE_REASON_MARKER,
    NO_AGENT_RECORD_REASON,
    _query_agent,
    machine_unreachable_minutes,
    record_machine_unreachable,
    reconcile_completed_assignments,
    reconcile_late_agent_reports,
)


def _config() -> Config:
    return Config(
        repos=[Repo(name="cc", github="acme/cc")],
        machines=[Machine(name="precision", host="precision", repos=["cc"])],
    )


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(
        self, *, assignment_id, terminal_status, branch, review_state,
        failure_reason=None, exit_code=None,
    ) -> None:
        self.calls.append(
            {
                "assignment_id": assignment_id,
                "terminal_status": terminal_status,
                "branch": branch,
                "review_state": review_state,
                "failure_reason": failure_reason,
                "exit_code": exit_code,
            }
        )


class _RestoreRecorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, *, assignment_id, branch=None) -> None:
        self.calls.append({"assignment_id": assignment_id, "branch": branch})


# ── 1. connection-reset is unreachable, never an instant `lost` ────────────


def test_query_agent_returns_none_on_connection_reset(monkeypatch) -> None:
    """`_query_agent` must treat a connection-reset the same as a timeout —
    both are "could not get an answer", not "the agent answered and said
    no" — so the #4303 streak tracking (never an instant terminal write)
    is what handles it."""

    def _boom(*_a, **_k):
        raise httpx.ReadError("Recv failure: Connection reset by peer")

    monkeypatch.setattr(httpx, "get", _boom)
    assert _query_agent("macmini") is None


def test_connection_reset_leaves_a_running_row_non_terminal_not_lost(
    monkeypatch,
) -> None:
    """End to end: a `/status` poll that raises a connection-reset error
    must never write `lost` (or any terminal status) on the spot — the row
    stays `running`, exactly like an ordinary timeout, until the #4303
    streak itself crosses the threshold on a LATER tick."""

    def _boom(*_a, **_k):
        raise httpx.ReadError("Recv failure: Connection reset by peer")

    monkeypatch.setattr(httpx, "get", _boom)

    rec = _Recorder()
    row = Assignment(
        machine_name="precision", repo_name="cc",
        issue_number=4130, issue_title="t",
        status="running", assignment_id="work-1", type="work",
        branch="issue-4130-x", dispatched_at=time.time() - 3600.0,
    )
    out = reconcile_completed_assignments(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            active=[row],
        ),
        agent_status_fn=_query_agent,  # the real function — only httpx is faked
        update_state_fn=rec,
        capture_plan=False,
    )
    assert out == []
    assert rec.calls == [], "a connection-reset must never write a terminal status"
    assert row.status == "running"


# ── 2. correct on return: `active` again outranks a `lost` guess ──────────


def _lost_row(
    aid: str = "work-1", *, atype: str = "work", branch: str | None = "issue-4130-x",
    reason: str | None = None,
) -> Assignment:
    return Assignment(
        machine_name="precision", repo_name="cc",
        issue_number=4130, issue_title="t",
        status="lost", assignment_id=aid, type=atype, branch=branch,
        failure_reason=(
            reason
            if reason is not None
            else f"{HOST_UNREACHABLE_REASON_MARKER}precision — machine "
            "'precision' has failed `/status` continuously for 25.0 "
            "minutes (threshold 20, #4303)."
        ),
        finished_at=time.time() - 60.0,
    )


def test_agent_still_active_restores_a_lost_row_to_running(monkeypatch) -> None:
    """Acceptance (#4555): the agent's `/status` still lists the `lost`-
    guessed assignment as `active` — the board must flip it back to
    `running`, via the restore seam (never `update_state_fn`, which is for
    terminal writes only)."""
    monkeypatch.setattr(
        "coord.state.get_drive_queue_entry", lambda repo, issue: None,
    )
    restore = _RestoreRecorder()
    rec = _Recorder()
    corrected = reconcile_late_agent_reports(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            completed=[_lost_row()],
        ),
        agent_status_fn=lambda host: {
            "active": [{"id": "work-1"}], "completed": [],
        },
        update_state_fn=rec,
        restore_running_fn=restore,
    )
    assert rec.calls == [], "this is a restore, never a terminal update_state_fn write"
    assert restore.calls == [{"assignment_id": "work-1", "branch": "issue-4130-x"}]
    assert corrected[0]["assignment_id"] == "work-1"
    assert corrected[0]["from_status"] == "lost"
    assert corrected[0]["to_status"] == "running"


def test_agent_still_active_resumes_a_blocked_row_that_cited_it(monkeypatch) -> None:
    """The row this false `lost` guess blocked — its own `last_reason`
    names the exact assignment id — is resumed back to `waiting`, not left
    permanently blocked on stale evidence that has since been disproved."""
    updates: list[dict] = []
    monkeypatch.setattr(
        "coord.state.get_drive_queue_entry",
        lambda repo, issue: {
            "repo": repo, "issue": issue, "state": "blocked",
            "last_reason": (
                "fix-round ceiling reached across relaunches (#2972): "
                "unexpected terminal work status 'lost' for work-1 — "
                "giving up rather than relaunching"
            ),
        },
    )

    def _update(repo, issue, **fields):
        updates.append({"repo": repo, "issue": issue, **fields})
        return True

    monkeypatch.setattr("coord.state.update_drive_queue_entry", _update)

    restore = _RestoreRecorder()
    corrected = reconcile_late_agent_reports(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            completed=[_lost_row()],
        ),
        agent_status_fn=lambda host: {
            "active": [{"id": "work-1"}], "completed": [],
        },
        update_state_fn=_Recorder(),
        restore_running_fn=restore,
    )
    assert corrected[0]["resumed_drive_queue_row"] is True
    assert len(updates) == 1
    assert updates[0]["repo"] == "cc"
    assert updates[0]["issue"] == 4130
    assert updates[0]["state"] == "waiting"
    assert updates[0]["attempts"] == 0
    assert "work-1" in updates[0]["last_reason"]


def test_does_not_resume_a_blocked_row_citing_a_different_assignment(
    monkeypatch,
) -> None:
    """A gate must be able to fail: a `blocked` row whose reason names a
    DIFFERENT assignment id is left untouched — the resume is keyed on the
    exact id that was just corrected, never a broader "this issue had some
    lost leg" inference."""
    updates: list[dict] = []
    monkeypatch.setattr(
        "coord.state.get_drive_queue_entry",
        lambda repo, issue: {
            "state": "blocked",
            "last_reason": "unexpected terminal work status 'lost' for "
            "some-other-assignment-id — giving up",
        },
    )
    monkeypatch.setattr(
        "coord.state.update_drive_queue_entry",
        lambda *a, **k: updates.append((a, k)) or True,
    )
    corrected = reconcile_late_agent_reports(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            completed=[_lost_row()],
        ),
        agent_status_fn=lambda host: {
            "active": [{"id": "work-1"}], "completed": [],
        },
        update_state_fn=_Recorder(),
        restore_running_fn=_RestoreRecorder(),
    )
    assert corrected[0]["resumed_drive_queue_row"] is False
    assert updates == []


def test_no_agent_record_guess_is_never_restored_from_active(monkeypatch) -> None:
    """Scoped exclusion: a `_reconcile_no_agent_record` guess
    (`failed`/`advisory`/...) already disproved `active` at guess time —
    finding the id active again here is a different, unresolved race this
    pass must never paper over by restoring it to `running`."""
    restore = _RestoreRecorder()
    no_record_row = Assignment(
        machine_name="precision", repo_name="cc",
        issue_number=4130, issue_title="t",
        status="failed", assignment_id="work-1", type="work",
        branch="issue-4130-x",
        failure_reason=NO_AGENT_RECORD_REASON,
        finished_at=time.time() - 60.0,
    )
    corrected = reconcile_late_agent_reports(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            completed=[no_record_row],
        ),
        agent_status_fn=lambda host: {
            "active": [{"id": "work-1"}], "completed": [],
        },
        update_state_fn=_Recorder(),
        restore_running_fn=restore,
    )
    assert corrected == []
    assert restore.calls == []


def test_agent_unreachable_leaves_the_lost_guess_alone(monkeypatch) -> None:
    """The correction needs a live answer naming `active` — an unreachable
    agent (the common retry-next-tick case) must not be treated as
    evidence either way. It DOES still refresh the #4303 streak (#4555) —
    see `test_a_reaped_host_still_down_keeps_the_busy_gate_open` for why
    that refresh matters."""
    restore = _RestoreRecorder()
    now = time.time()
    corrected = reconcile_late_agent_reports(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            completed=[_lost_row()],
        ),
        agent_status_fn=lambda host: None,
        update_state_fn=_Recorder(),
        restore_running_fn=restore,
        now=now,
    )
    assert corrected == []
    assert restore.calls == []
    assert machine_unreachable_minutes("precision", now=now) is not None


# ── 4. the reviewed blocking finding: the gate must not go silent after the
#      reap, for as long as the SAME outage is still ongoing ───────────────


def test_a_reaped_host_still_down_keeps_the_busy_gate_open(monkeypatch) -> None:
    """Acceptance #4 regression, the macmini/quadraui#4130 incident shape
    exactly: the board said `lost` and a dry-run plan said "would roll"
    because nothing had refreshed the #4303 streak since the reap.

    `reconcile_completed_assignments` is the only OTHER writer of the
    streak, and it only ever polls a `running` row — once
    `_reconcile_host_unreachable` reaps that row to `lost`, it never polls
    this machine again. Simulate exactly the gap the review flagged: a
    streak whose `last_failed_at` has already sat idle past
    `HOST_UNREACHABLE_STREAK_IDLE_SECONDS` (so `machine_unreachable_minutes`
    reads `None` — confirming the premise before the fix is exercised),
    then run a late-report tick against the SAME still-unreachable host. It
    must refresh the streak, not leave it idle, because the host never
    actually recovered."""
    now = time.time()
    record_machine_unreachable("precision", now=now - 1000.0)
    # Premise: an un-refreshed streak from 1000s ago reads idle (streak-idle
    # threshold is 300s) — this is the exact silent-gate bug being fixed.
    assert machine_unreachable_minutes("precision", now=now) is None

    corrected = reconcile_late_agent_reports(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            completed=[_lost_row()],
        ),
        agent_status_fn=lambda host: None,  # still unreachable
        update_state_fn=_Recorder(),
        restore_running_fn=_RestoreRecorder(),
        now=now,
    )
    assert corrected == []
    minutes = machine_unreachable_minutes("precision", now=now)
    assert minutes is not None, (
        "a host still unreachable past its row's reap to `lost` must keep "
        "the #4303 streak alive for `_unreachable_machine_busy` to read, "
        "not go idle the instant the reap happens (#4555 blocking finding)"
    )


def test_restore_running_local_state_clears_finished_at_and_reason() -> None:
    """Unlike `_update_local_state` (every other writer in this module),
    the restore path must clear `finished_at`/`failure_reason` back to
    `NULL` — the row is un-finishing, not finishing a second time."""
    from coord import sql
    from coord.issue_store import _restore_running_local_state
    from coord.state import get_connection

    conn = get_connection()
    sql.execute(
        conn,
        "INSERT INTO assignments (assignment_id, status, finished_at, "
        "failure_reason, repo_name, issue_number, issue_title, machine_name, "
        "type, dispatched_at) VALUES (?, 'lost', ?, 'some stale reason', "
        "'cc', 4130, 't', 'precision', 'work', ?)",
        ("work-1", time.time(), time.time() - 3600.0),
    )
    conn.commit()

    _restore_running_local_state(assignment_id="work-1", branch="issue-4130-x")

    row = sql.execute(
        conn,
        "SELECT status, finished_at, failure_reason, branch FROM assignments "
        "WHERE assignment_id = ?",
        ("work-1",),
    ).fetchone()
    assert row["status"] == "running"
    assert row["finished_at"] is None
    assert row["failure_reason"] is None
    assert row["branch"] == "issue-4130-x"
