"""#4303: reap an assignment stuck `running` on a continuously-unreachable
host, and re-dispatch its stage elsewhere.

quadrafiles#48 is the worked example: precision went offline at ~11:00 UTC
(Tailscale showed it offline, sshd timed out at the banner exchange) and its
`[smoke]` Test leg sat `status="running"` for 5.5 hours — nothing reaped it,
nothing re-dispatched it, and the board doctor's `test-stale` action made it
worse by restaging the SAME leg back onto the SAME dead host. The only
manual way out was `coord stop <id>`.

Before this, an unreachable agent hit a bare `continue` in
`reconcile_completed_assignments` with no bound at all — "leave the row,
retry next tick", forever. This module tests the fix: track how long EACH
MACHINE has been continuously unreachable
(`coord.reconcile.machine_unreachable_minutes`), and reap every `running`
row on it to `lost` — a terminal state that is not a test/review verdict —
once that streak crosses `HOST_UNREACHABLE_LOST_MINUTES`.
"""

from __future__ import annotations

import time

import pytest

from coord.board_doctor import (
    CAUSE_HOST_UNREACHABLE,
    HOST_UNREACHABLE_ACTION,
    host_unreachable_rows,
)
from coord.config import Config
from coord.models import Assignment, Board, Machine, Repo
from coord.reconcile import (
    HOST_UNREACHABLE_LOST_MINUTES,
    HOST_UNREACHABLE_REASON_MARKER,
    clear_machine_unreachable,
    machine_unreachable_minutes,
    reconcile_completed_assignments,
    reconcile_late_agent_reports,
    record_machine_unreachable,
)


@pytest.fixture(autouse=True)
def _isolated_unreachable_state(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect the #4303 sidecar file away from the operator's real
    ``~/.coord`` — the same seam ``coord.machine_fault``'s own tests use for
    its sibling file."""
    monkeypatch.setenv(
        "COORD_MACHINE_UNREACHABLE_STATE", str(tmp_path / "machine_unreachable.json")
    )


def _config() -> Config:
    return Config(
        repos=[Repo(name="cc", github="acme/cc")],
        machines=[
            Machine(name="precision", host="precision", repos=["cc"]),
            Machine(name="dellserver", host="dellserver", repos=["cc"]),
        ],
    )


def _running(
    aid: str = "smoke-1",
    *,
    atype: str = "smoke",
    machine_name: str = "precision",
    branch: str | None = "issue-48-x",
    review_of: str | None = "work-1",
    dispatched_at: float | None = None,
) -> Assignment:
    return Assignment(
        machine_name=machine_name, repo_name="cc",
        issue_number=48, issue_title="t",
        status="running", assignment_id=aid, type=atype, branch=branch,
        review_of_assignment_id=review_of,
        dispatched_at=(
            time.time() - 3600.0 if dispatched_at is None else dispatched_at
        ),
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


def _unreachable_agent(_host: str) -> None:
    """A fake agent that always times out — `_query_agent`'s own return for
    any `httpx` failure."""
    return None


# ── streak tracking primitives ──────────────────────────────────────────────


def test_streak_starts_on_first_unreachable_poll_and_is_idempotent() -> None:
    first = record_machine_unreachable("precision", now=1_000.0)
    again = record_machine_unreachable("precision", now=5_000.0)
    assert first == 1_000.0
    assert again == 1_000.0, "a repeat poll must not restart the streak clock"


def test_clear_resets_the_streak() -> None:
    record_machine_unreachable("precision", now=1_000.0)
    clear_machine_unreachable("precision")
    assert machine_unreachable_minutes("precision") is None
    fresh = record_machine_unreachable("precision", now=9_000.0)
    assert fresh == 9_000.0, "a streak after a clear must start a fresh clock"


def test_minutes_is_none_with_no_recorded_streak() -> None:
    assert machine_unreachable_minutes("never-seen") is None


# ── reconcile_completed_assignments: the reap ───────────────────────────────


def test_short_outage_does_not_reap() -> None:
    """A host unreachable for well under the threshold must be left
    `running` — a rebooting machine must not be mistaken for a dead one."""
    rec = _Recorder()
    board = Board(
        repos=[Repo(name="cc", github="acme/cc")], machines=[],
        active=[_running()],
    )
    out = reconcile_completed_assignments(
        _config(), board=board, agent_status_fn=_unreachable_agent,
        update_state_fn=rec, capture_plan=False,
    )
    assert out == []
    assert rec.calls == []
    minutes = machine_unreachable_minutes("precision")
    assert minutes is not None and minutes < HOST_UNREACHABLE_LOST_MINUTES


def test_continuous_unreachable_past_threshold_reaps_to_lost_and_redispatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After `HOST_UNREACHABLE_LOST_MINUTES`, a `running` smoke row on the
    dead host becomes `lost` and the parent work row's `test_state` is
    cleared for `dispatch_pending_smoke` to re-dispatch Test elsewhere —
    never recorded as a work failure, since the machine disappearing is not
    evidence the code is broken."""
    verdicts: list[dict] = []
    monkeypatch.setattr(
        "coord.state.record_test_verdict", lambda **kw: verdicts.append(kw),
    )
    monkeypatch.setattr("coord.state.load_assignment_test_reason", lambda aid: None)

    # Seed the streak as already past threshold — equivalent to N minutes of
    # prior unreachable ticks without re-running them all here.
    record_machine_unreachable(
        "precision", now=time.time() - (HOST_UNREACHABLE_LOST_MINUTES + 1) * 60.0
    )

    work = Assignment(
        machine_name="dellserver", repo_name="cc",
        issue_number=48, issue_title="t",
        status="done", assignment_id="work-1", type="work",
        branch="issue-48-x", test_state="running",
    )
    smoke = _running("smoke-1")
    rec = _Recorder()

    out = reconcile_completed_assignments(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            active=[smoke], completed=[work],
        ),
        agent_status_fn=_unreachable_agent,
        update_state_fn=rec,
        capture_plan=False,
    )

    assert [c["assignment_id"] for c in rec.calls] == ["smoke-1"]
    assert rec.calls[0]["terminal_status"] == "lost"
    assert rec.calls[0]["terminal_status"] not in ("done", "failed", "advisory"), (
        "a host disappearing is not a test/review verdict"
    )
    assert HOST_UNREACHABLE_REASON_MARKER in rec.calls[0]["failure_reason"]
    assert out[0]["to_status"] == "lost"

    assert len(verdicts) == 1
    assert verdicts[0]["assignment_id"] == "work-1"
    assert verdicts[0]["test_state"] is None, (
        "cleared for automatic re-dispatch, not recorded as a work failure"
    )
    assert HOST_UNREACHABLE_REASON_MARKER in verdicts[0]["test_reason"]


def test_continuous_unreachable_review_leg_reopens_parent_for_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead `type="review"` leg must not leave the parent work row's
    `review_state="dispatched"` forever — `dispatch_pending_reviews` only
    ever picks up `None`/`"pending"`."""
    pending_calls: list[str] = []
    monkeypatch.setattr(
        "coord.state.mark_work_leg_review_pending",
        lambda aid: pending_calls.append(aid),
    )
    record_machine_unreachable(
        "precision", now=time.time() - (HOST_UNREACHABLE_LOST_MINUTES + 1) * 60.0
    )

    work = Assignment(
        machine_name="dellserver", repo_name="cc",
        issue_number=48, issue_title="t",
        status="done", assignment_id="work-1", type="work",
        branch="issue-48-x", review_state="dispatched",
    )
    review = _running(
        "review-1", atype="review", machine_name="precision", review_of="work-1",
    )
    rec = _Recorder()

    out = reconcile_completed_assignments(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            active=[review], completed=[work],
        ),
        agent_status_fn=_unreachable_agent,
        update_state_fn=rec,
        capture_plan=False,
    )

    assert [c["assignment_id"] for c in rec.calls] == ["review-1"]
    assert rec.calls[0]["terminal_status"] == "lost"
    assert out[0]["to_status"] == "lost"
    assert pending_calls == ["work-1"]


def test_host_answers_again_within_window_reaps_nothing() -> None:
    """A host that answers `/status` again before the threshold must clear
    the streak and leave the row untouched — no reap at all."""
    record_machine_unreachable("precision", now=time.time() - 60.0)  # 1 minute

    rec = _Recorder()
    out = reconcile_completed_assignments(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            active=[_running()],
        ),
        agent_status_fn=lambda host: {
            "active": [{"id": "smoke-1"}], "completed": [],
        },
        update_state_fn=rec,
        capture_plan=False,
    )
    assert out == []
    assert rec.calls == []
    assert machine_unreachable_minutes("precision") is None, (
        "a reachable poll must clear the streak so a LATER outage starts a "
        "fresh clock rather than inheriting an elapsed one"
    )


def test_attended_session_is_never_reaped() -> None:
    """An interactive (`claude-pty`) session is never an agent subprocess —
    its host being unreachable says nothing about whether it is alive,
    mirroring the #2275 no-record arm's own exclusion."""
    record_machine_unreachable(
        "precision", now=time.time() - (HOST_UNREACHABLE_LOST_MINUTES + 1) * 60.0
    )
    attended = _running("i1", atype="work")
    attended.provider_name = "claude-pty"

    rec = _Recorder()
    out = reconcile_completed_assignments(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            active=[attended],
        ),
        agent_status_fn=_unreachable_agent,
        update_state_fn=rec,
        capture_plan=False,
    )
    assert out == []
    assert rec.calls == []


# ── reconcile_late_agent_reports: the #2547-style correction, never a clobber ──


def test_late_report_corrects_a_lost_guess_without_touching_test_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late, authoritative `failed` report from the recovered host
    corrects the `lost` guess's OWN row — and never re-runs the #1605
    Test-stage propagation, so it can never clobber a newer leg's verdict
    (a re-dispatched leg owns its own fresh `assignment_id` and writes the
    parent's `test_state` on its own terminal transition)."""
    propagate_calls: list[dict] = []
    monkeypatch.setattr(
        "coord.state.record_test_verdict",
        lambda **kw: propagate_calls.append(kw),
    )
    monkeypatch.setattr("coord.state.load_assignment_test_reason", lambda aid: None)

    lost_row = Assignment(
        machine_name="precision", repo_name="cc",
        issue_number=48, issue_title="t",
        status="lost", assignment_id="smoke-1", type="smoke",
        branch="issue-48-x", review_of_assignment_id="work-1",
        failure_reason=f"{HOST_UNREACHABLE_REASON_MARKER}precision — machine "
        "'precision' has failed `/status` continuously for 25.0 minutes "
        "(threshold 20, #4303).",
        finished_at=time.time() - 60.0,
    )

    rec = _Recorder()
    corrected = reconcile_late_agent_reports(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            completed=[lost_row],
        ),
        agent_status_fn=lambda host: {
            "active": [],
            "completed": [{"id": "smoke-1", "status": "failed", "branch": "issue-48-x"}],
        },
        update_state_fn=rec,
    )

    assert [c["assignment_id"] for c in rec.calls] == ["smoke-1"]
    assert rec.calls[0]["terminal_status"] == "failed"
    # Never touches the parent's test_state — only a fresh leg's own
    # terminal transition does that, so an old guess's correction can never
    # overwrite a newer leg's real verdict.
    assert propagate_calls == []
    assert corrected[0]["assignment_id"] == "smoke-1"


def test_late_report_leaves_a_lost_row_alone_when_still_no_record() -> None:
    """The agent still has no record for the row — nothing to correct with
    yet, so the `lost` guess stands untouched."""
    lost_row = Assignment(
        machine_name="precision", repo_name="cc",
        issue_number=48, issue_title="t",
        status="lost", assignment_id="smoke-1", type="smoke",
        branch="issue-48-x", review_of_assignment_id="work-1",
        failure_reason=f"{HOST_UNREACHABLE_REASON_MARKER}precision — unreachable",
        finished_at=time.time() - 60.0,
    )
    rec = _Recorder()
    corrected = reconcile_late_agent_reports(
        _config(),
        board=Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            completed=[lost_row],
        ),
        agent_status_fn=lambda host: {"active": [], "completed": []},
        update_state_fn=rec,
    )
    assert corrected == []
    assert rec.calls == []


# ── board_doctor: cause + action ─────────────────────────────────────────────


def test_board_doctor_host_unreachable_cause_and_action() -> None:
    board = Board(
        repos=[Repo(name="cc", github="acme/cc")], machines=[],
        active=[_running()],
    )
    rows = host_unreachable_rows(
        board, unreachable_minutes_fn=lambda name: HOST_UNREACHABLE_LOST_MINUTES + 5.0,
    )
    assert len(rows) == 1
    row = rows[0]
    assert row.cause == CAUSE_HOST_UNREACHABLE == "host-unreachable"
    assert any(f"action={HOST_UNREACHABLE_ACTION}" in e for e in row.evidence)
    assert HOST_UNREACHABLE_ACTION == "reap + re-dispatch"


def test_board_doctor_does_not_flag_a_short_outage() -> None:
    board = Board(
        repos=[Repo(name="cc", github="acme/cc")], machines=[],
        active=[_running()],
    )
    rows = host_unreachable_rows(board, unreachable_minutes_fn=lambda name: 1.0)
    assert rows == []


def test_board_doctor_does_not_flag_a_reachable_machine() -> None:
    board = Board(
        repos=[Repo(name="cc", github="acme/cc")], machines=[],
        active=[_running()],
    )
    rows = host_unreachable_rows(board, unreachable_minutes_fn=lambda name: None)
    assert rows == []
