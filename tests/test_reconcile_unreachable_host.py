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
    HOST_UNREACHABLE_STREAK_IDLE_SECONDS,
    clear_machine_unreachable,
    machine_unreachable_minutes,
    reconcile_completed_assignments,
    reconcile_late_agent_reports,
    record_machine_unreachable,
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


def test_an_ongoing_outage_keeps_reporting_minutes_every_tick() -> None:
    """A streak whose failures keep arriving (a `running` row's poll keeps
    failing every tick) must never go idle-broken mid-outage — only the
    gap SINCE the last failure matters, not the outage's total length."""
    record_machine_unreachable("precision", now=1_000.0)
    record_machine_unreachable("precision", now=1_030.0)  # another tick's failure
    minutes = machine_unreachable_minutes("precision", now=1_060.0)
    assert minutes is not None
    assert minutes == pytest.approx((1_060.0 - 1_000.0) / 60.0)


def test_recovered_then_a_single_blip_does_not_read_as_still_unreachable() -> None:
    """#4303 review: once a host has been quiet (no recorded failure) for
    longer than `HOST_UNREACHABLE_STREAK_IDLE_SECONDS`, its frozen `since`
    from the ORIGINAL outage must stop being read as "still unreachable" —
    otherwise a single later transient blip at dispatch time reads against
    an hours-old streak and parks/reaps a healthy host."""
    outage_start = 1_000.0
    last_failure = outage_start + 60.0  # the poll just before the reap
    record_machine_unreachable("precision", now=outage_start)
    record_machine_unreachable("precision", now=last_failure)

    # Long after the reap, well past the idle window, with no failure since.
    moment = last_failure + HOST_UNREACHABLE_STREAK_IDLE_SECONDS + 1.0
    assert machine_unreachable_minutes("precision", now=moment) is None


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


def test_collect_rows_wires_host_unreachable_ahead_of_test_stale_restage(
    monkeypatch,
) -> None:
    """The real sweep entry point (:func:`coord.board_doctor.collect_rows`),
    not a direct call to :func:`host_unreachable_rows` — #4303's review
    finding was that production never called it at all.

    `queue_diagnose.run_pass` is made to diagnose ``cc#48`` as
    `CAUSE_TEST_STALE` (the restage-onto-the-same-dead-host cause the
    incident hit), while the board's own live leg for that key sits
    `running` on a host the reconcile streak says has been unreachable
    past the threshold. The sweep must report `CAUSE_HOST_UNREACHABLE`
    for that key, never the test-stale restage.
    """
    import coord.board_doctor as board_doctor_mod
    from coord.drive_queue import QueueEntry
    from coord.queue_diagnose import CAUSE_TEST_STALE, CONFIDENCE_HIGH, Diagnosis

    entry = QueueEntry(repo="cc", issue=48, state="blocked")
    board = Board(
        repos=[Repo(name="cc", github="acme/cc")], machines=[],
        active=[_running()],
    )
    diagnosis = Diagnosis(
        key="cc#48", state="blocked", stated_reason="x",
        cause=CAUSE_TEST_STALE, confidence=CONFIDENCE_HIGH,
    )

    monkeypatch.setattr(
        "coord.reconcile.machine_unreachable_minutes",
        lambda name: HOST_UNREACHABLE_LOST_MINUTES + 5.0,
    )
    monkeypatch.setattr(board_doctor_mod, "merge_queue_rows", lambda *a, **k: [])
    monkeypatch.setattr(board_doctor_mod, "merged_partial_rows", lambda *a, **k: [])
    monkeypatch.setattr(board_doctor_mod, "no_progress_rows", lambda *a, **k: [])
    monkeypatch.setattr(board_doctor_mod, "smoke_no_verdict_rows", lambda *a, **k: [])
    monkeypatch.setattr(board_doctor_mod, "stranded_prereq_rows", lambda *a, **k: [])
    monkeypatch.setattr(board_doctor_mod, "branch_merged_guard_rows", lambda *a, **k: [])
    monkeypatch.setattr(board_doctor_mod, "config_drift_rows", lambda *a, **k: [])
    monkeypatch.setattr(
        board_doctor_mod.queue_diagnose, "run_pass", lambda *a, **k: [diagnosis]
    )
    monkeypatch.setattr(
        board_doctor_mod, "_refresh_ceiling_blocked_settled_rows",
        lambda *a, **k: ([], []),
    )
    monkeypatch.setattr("coord.block_log.episodes", lambda *a, **k: [])
    monkeypatch.setattr("coord.block_log.read_events", lambda *a, **k: [])
    monkeypatch.setattr(
        "coord.commands.drive_queue._fetch_board_view_with_retry",
        lambda: (_ for _ in ()).throw(RuntimeError("no board view in this test")),
    )
    monkeypatch.setattr("coord.commands.drive_queue._local_host_id", lambda: "host")
    monkeypatch.setattr("coord.drive.list_drive_sessions", lambda: [])
    monkeypatch.setattr(
        "coord.health.aggregate.local_fleet_health_block", lambda *a, **k: {},
    )
    monkeypatch.setattr("coord.merge_queue.load_queue", lambda: [])
    monkeypatch.setattr("coord.state.baseline_red_merge_blocked", lambda *a, **k: False)
    monkeypatch.setattr("coord.state.baseline_red_streaks", lambda: {})
    monkeypatch.setattr("coord.state.build_board", lambda: board)
    monkeypatch.setattr("coord.state.list_drive_queue", lambda: [entry.__dict__])
    monkeypatch.setattr("coord.drive_queue.entries_from_rows", lambda rows: [entry])
    monkeypatch.setattr("coord.drive_queue.read_systemd_max_parallel_flags", lambda: {})

    config = Config(repos=[Repo(name="cc", github="acme/cc")], machines=[])
    rows = board_doctor_mod.collect_rows(config=config)

    matching = [r for r in rows if r.key == "cc#48"]
    assert matching, "expected exactly one row for cc#48"
    assert all(r.cause == CAUSE_HOST_UNREACHABLE for r in matching)
    assert not any(r.cause == CAUSE_TEST_STALE for r in matching)


# ── "lost" is terminal everywhere a leg's in-flight-ness is read ────────────


def test_lost_is_terminal_in_all_three_mirrored_sets() -> None:
    """#2096: `coord.dao.TERMINAL_STATUSES`, `coord.entry_truth.
    _TERMINAL_STATUSES` and `coord.drive_state.TERMINAL_STATUSES` must
    agree on every terminal status, or a reaped `lost` leg reads as still
    in flight through whichever of the three a given caller happens to
    import — forever, since nothing else ever changes a `lost` row's
    status again."""
    from coord.dao import TERMINAL_STATUSES as dao_terminal
    from coord.drive_state import TERMINAL_STATUSES as drive_state_terminal
    from coord.entry_truth import _TERMINAL_STATUSES as entry_truth_terminal

    assert "lost" in dao_terminal
    assert "lost" in drive_state_terminal
    assert "lost" in entry_truth_terminal


def test_entry_truth_next_action_does_not_wait_on_a_lost_worker_leg() -> None:
    """A `lost` latest-worker-leg status must fall through to the normal
    gate evaluation instead of `NEXT_ACTION_WAIT` — otherwise the row the
    #4303 incident was about can never progress once reaped."""
    from coord.entry_truth import NEXT_ACTION_WAIT, EntryTruth, _derive_next_action

    truth = EntryTruth(
        repo_name="cc", issue_number=48,
        head_sha="deadbeef", head_probe_attempted=True,
        latest_worker_status="lost", latest_worker_assignment_id="smoke-1",
        pr_state="none",
    )

    action, _reason, _escalate = _derive_next_action(truth, test_precedes_review=True)
    assert action != NEXT_ACTION_WAIT
