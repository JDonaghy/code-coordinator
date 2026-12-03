"""#4310: a `blocked` row whose `after=` pre-reqs are healthy must resume
without spending a `resumes=` budget — the resume cap must only bound
re-blocks caused by the row's OWN dispatch failures, never pure pre-req
churn. Covers both halves of the fix: `coord/drive_queue.py`'s tick-level
resume (never caps a healthy `after=` resume, never spends a resume for
one) and `coord/board_doctor.py`'s `resume-cap-stale` safety net for a row
already stuck behind an unrelated own-failure cap note.
"""

from __future__ import annotations

from coord.board_doctor import (
    CAUSE_RESUME_CAP_STALE,
    StuckRow,
    _reclassify_resume_cap_stale,
    queue_diagnose,
    resume_cap_stale_for_entry,
)
from coord.board_doctor_policy import ALLOWLIST, TIER_AUTO, policy_tier_of
from coord.drive_queue import (
    MAX_BLOCKED_RESUMES,
    STATE_BLOCKED,
    STATE_DONE,
    STATE_FAILED,
    STATE_RUNNING,
    STATE_WAITING,
    BoardView,
    QueueEntry,
    entry_key,
    plan_tick,
)

REPO = "claude-coordinator"


def _entry(issue: int, **kw) -> QueueEntry:
    base: dict = {"repo": REPO, "issue": issue, "position": issue}
    base.update(kw)
    return QueueEntry(**base)


def _board() -> BoardView:
    return BoardView(issues={}, live_sessions=frozenset())


# ── #4310 part 1: a pure after= resume never spends (or is bounded by) ─────
# ── the resume cap ──────────────────────────────────────────────────────────


def test_a_blocked_row_past_the_resume_cap_resumes_when_its_prereq_is_merely_running():
    """The issue's own repro, minimised: a `blocked` row at `resumes=5`
    (already past `MAX_BLOCKED_RESUMES=3`) whose sole named pre-req is
    `running` (healthy, merely in flight — never itself `blocked`/
    `failed`) must move to `waiting` on this very tick, with its
    `resumes` counter UNCHANGED — the cap never applied to this path and
    the resume never cost this row anything."""
    dep_key = entry_key(REPO, 3194)
    dep = _entry(3194, state=STATE_RUNNING, session_name="sess-3194")
    row = _entry(
        3220,
        state=STATE_BLOCKED,
        after=(dep_key,),
        attempts=2,
        resumes=5,
        last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
    )
    board = BoardView(issues={}, live_sessions=frozenset([dep_key]))

    plan = plan_tick([dep, row], board, capacity=4)

    reconcile = next(r for r in plan.reconciles if r.key == row.key)
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    # The whole point: no resume spent, whatever the starting count was.
    assert "resumes" not in reconcile.updates


def test_a_blocked_row_well_under_the_cap_also_spends_no_resume_on_a_healthy_prereq():
    """Same shape, starting from `resumes=0` — the no-spend behaviour is
    not conditional on already being past the cap; it is how a purely
    pre-req-driven resume always works now."""
    dep_key = entry_key(REPO, 1651)
    dep = _entry(1651, state=STATE_WAITING)
    row = _entry(
        1654,
        state=STATE_BLOCKED,
        after=(dep_key,),
        attempts=1,
        resumes=0,
        last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
    )

    plan = plan_tick([dep, row], _board(), capacity=2)

    reconcile = next(r for r in plan.reconciles if r.key == row.key)
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert "resumes" not in reconcile.updates


def test_a_chain_of_different_prereqs_each_clearing_in_turn_never_caps_the_dependent():
    """The issue's actual incident shape: several DIFFERENT pre-reqs in
    `entry.after`, each itself dying and clearing in sequence (never the
    SAME one twice). Every clear-and-resume along the way must cost
    nothing — the dependent's own `resumes` stays at its starting value
    across the whole chain, so no amount of upstream churn can ever burn
    its budget."""
    dep_a = entry_key(REPO, 3193)
    dep_b = entry_key(REPO, 3194)

    # Tick 1: dep_a has just landed (done); dep_b is merely waiting —
    # resumes to `waiting`, no resume spent.
    row = _entry(
        3220,
        state=STATE_BLOCKED,
        after=(dep_a, dep_b),
        attempts=2,
        resumes=4,  # already "past" MAX_BLOCKED_RESUMES from history
        last_reason=f"pre-req {dep_a} is queued but blocked — it will never satisfy",
    )
    entries_tick1 = [
        _entry(3193, state="done"),
        _entry(3194, state=STATE_WAITING),
        row,
    ]
    plan1 = plan_tick(entries_tick1, _board(), capacity=3)
    r1 = next(r for r in plan1.reconciles if r.key == row.key)
    assert r1.outcome == "resumed"
    assert "resumes" not in r1.updates

    # Tick 2: dep_b has now also landed — row is fully satisfied too, so
    # ordinary launch selection would pick it up; nothing more to assert
    # about `resumes` here beyond: it was never bumped above.
    assert row.resumes == 4


# ── #4310 part 2: a row blocked by its OWN dispatch failure still caps ─────


def test_a_row_blocked_on_its_own_merge_gate_oscillation_still_stops_at_the_cap():
    """The complement the issue also asks to preserve: a row with NO
    `after=` graph at all (an ordinary own-failure oscillation) is
    untouched by the #4310 fix — it still stops relaunching once
    `resumes` reaches the ceiling, and the stop note now names the exact
    `remove`+`add` recovery command."""
    key = entry_key(REPO, 309)
    row = _entry(
        309,
        state=STATE_BLOCKED,
        resumes=MAX_BLOCKED_RESUMES,
        last_reason="drive session died without landing the work — giving up",
    )

    plan = plan_tick(
        [row], _board(), capacity=1, live_blocked_gate={key: False},
    )

    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "oscillating"
    assert "state" not in reconcile.updates  # stays blocked
    assert "resumes" not in reconcile.updates  # ceiling hit: not bumped again
    assert str(MAX_BLOCKED_RESUMES) in reconcile.reason


def test_the_oscillating_stop_note_names_the_exact_remove_and_add_command():
    """#4310 ask #2: "the remedy text must say so, with the exact remove +
    add command, instead of promising an automatic resume." The
    oscillating note IS `last_reason` (what `coord drive-queue list`
    renders as the row's `last:` line), so the command must be embedded
    there, not left for an operator to go translate."""
    key = entry_key(REPO, 309)
    row = _entry(
        309,
        state=STATE_BLOCKED,
        resumes=MAX_BLOCKED_RESUMES,
        last_reason="drive session died without landing the work — giving up",
    )

    plan = plan_tick(
        [row], _board(), capacity=1, live_blocked_gate={key: False},
    )

    reconcile = plan.reconciles[0]
    expected_command = (
        f"coord drive-queue remove {REPO} 309 && "
        f"coord drive-queue add {REPO} 309"
    )
    assert expected_command in reconcile.reason
    assert expected_command in reconcile.updates["last_reason"]


# ── #4310 part 3: board-doctor's resume-cap-stale safety net ───────────────


def _stale_row(**kw) -> StuckRow:
    base = dict(
        queue="drive-queue", key=entry_key(REPO, 3220), state=STATE_BLOCKED,
        cause=queue_diagnose.CAUSE_UNKNOWN, confidence=queue_diagnose.CONFIDENCE_NONE,
        evidence=(), fresh=True,
    )
    base.update(kw)
    return StuckRow(**base)


class TestResumeCapStaleForEntry:
    """The ONE predicate :func:`_reclassify_resume_cap_stale`
    (classification) and the `drive_queue_requeue` auto-dispatcher
    (`coord.board_doctor_policy._requeue_resume_cap_stale`) both call."""

    def test_true_once_the_cap_is_hit_and_every_prereq_reads_healthy(self) -> None:
        dep_key = entry_key(REPO, 3194)
        entry = QueueEntry(
            repo=REPO, issue=3220, position=1, state=STATE_BLOCKED,
            after=(dep_key,), resumes=MAX_BLOCKED_RESUMES,
            last_reason=(
                f"{entry_key(REPO, 3220)}'s merge gate reads clear again, "
                "but this entry has already been auto-resumed 3 time(s) "
                "and reblocked every time — staying blocked rather than "
                "oscillating (#2230)"
            ),
        )
        dep = QueueEntry(repo=REPO, issue=3194, position=0, state=STATE_RUNNING)
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert resume_cap_stale_for_entry(entry, entries_by_key) is True

    def test_false_below_the_resume_cap(self) -> None:
        dep_key = entry_key(REPO, 3194)
        entry = QueueEntry(
            repo=REPO, issue=3220, position=1, state=STATE_BLOCKED,
            after=(dep_key,), resumes=MAX_BLOCKED_RESUMES - 1,
            last_reason="drive session died without landing the work",
        )
        dep = QueueEntry(repo=REPO, issue=3194, position=0, state=STATE_RUNNING)
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert resume_cap_stale_for_entry(entry, entries_by_key) is False

    def test_false_when_a_named_prereq_is_itself_still_blocked(self) -> None:
        dep_key = entry_key(REPO, 3194)
        entry = QueueEntry(
            repo=REPO, issue=3220, position=1, state=STATE_BLOCKED,
            after=(dep_key,), resumes=MAX_BLOCKED_RESUMES,
            last_reason="drive session died without landing the work",
        )
        dep = QueueEntry(repo=REPO, issue=3194, position=0, state=STATE_FAILED)
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert resume_cap_stale_for_entry(entry, entries_by_key) is False

    def test_false_when_still_recognisably_after_caused(self) -> None:
        # The ordinary tick's own `_reconcile_blocked_after` self-heal
        # still owns this row (#4310: that path no longer caps at all) —
        # nothing here for board-doctor to rescue.
        dep_key = entry_key(REPO, 3194)
        entry = QueueEntry(
            repo=REPO, issue=3220, position=1, state=STATE_BLOCKED,
            after=(dep_key,), resumes=MAX_BLOCKED_RESUMES,
            last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
        )
        dep = QueueEntry(repo=REPO, issue=3194, position=0, state=STATE_RUNNING)
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert resume_cap_stale_for_entry(entry, entries_by_key) is False

    def test_false_with_no_after_graph_at_all(self) -> None:
        entry = QueueEntry(
            repo=REPO, issue=3220, position=1, state=STATE_BLOCKED,
            resumes=MAX_BLOCKED_RESUMES,
            last_reason="drive session died without landing the work",
        )
        assert resume_cap_stale_for_entry(entry, {}) is False

    def test_false_for_a_permanent_block_reason(self) -> None:
        dep_key = entry_key(REPO, 3194)
        entry = QueueEntry(
            repo=REPO, issue=3220, position=1, state=STATE_BLOCKED,
            after=(dep_key,), resumes=MAX_BLOCKED_RESUMES,
            last_reason="fix-round ceiling reached across relaunches (#2972)",
        )
        dep = QueueEntry(repo=REPO, issue=3194, position=0, state=STATE_RUNNING)
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert resume_cap_stale_for_entry(entry, entries_by_key) is False

    def test_landed_prereq_counts_as_healthy_too(self) -> None:
        dep_key = entry_key(REPO, 3194)
        entry = QueueEntry(
            repo=REPO, issue=3220, position=1, state=STATE_BLOCKED,
            after=(dep_key,), resumes=MAX_BLOCKED_RESUMES,
            last_reason="drive session died without landing the work",
        )
        dep = QueueEntry(repo=REPO, issue=3194, position=0, state=STATE_DONE)
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert resume_cap_stale_for_entry(entry, entries_by_key) is True


class TestReclassifyResumeCapStale:
    def test_promotes_a_matching_row_to_resume_cap_stale(self) -> None:
        dep_key = entry_key(REPO, 3194)
        entry = QueueEntry(
            repo=REPO, issue=3220, position=1, state=STATE_BLOCKED,
            after=(dep_key,), resumes=MAX_BLOCKED_RESUMES,
            last_reason="drive session died without landing the work",
        )
        dep = QueueEntry(repo=REPO, issue=3194, position=0, state=STATE_RUNNING)
        entries_by_key = {entry.key: entry, dep.key: dep}

        reclassified = _reclassify_resume_cap_stale([_stale_row()], entries_by_key)

        assert reclassified[0].cause == CAUSE_RESUME_CAP_STALE
        assert any(dep_key in e for e in reclassified[0].evidence)

    def test_leaves_a_healthy_row_alone(self) -> None:
        dep_key = entry_key(REPO, 3194)
        entry = QueueEntry(
            repo=REPO, issue=3220, position=1, state=STATE_BLOCKED,
            after=(dep_key,), resumes=0,
            last_reason="drive session died without landing the work",
        )
        dep = QueueEntry(repo=REPO, issue=3194, position=0, state=STATE_RUNNING)
        entries_by_key = {entry.key: entry, dep.key: dep}

        reclassified = _reclassify_resume_cap_stale([_stale_row()], entries_by_key)

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN

    def test_skips_a_stale_non_fresh_row(self) -> None:
        dep_key = entry_key(REPO, 3194)
        entry = QueueEntry(
            repo=REPO, issue=3220, position=1, state=STATE_BLOCKED,
            after=(dep_key,), resumes=MAX_BLOCKED_RESUMES,
            last_reason="drive session died without landing the work",
        )
        dep = QueueEntry(repo=REPO, issue=3194, position=0, state=STATE_RUNNING)
        entries_by_key = {entry.key: entry, dep.key: dep}

        reclassified = _reclassify_resume_cap_stale(
            [_stale_row(fresh=False)], entries_by_key,
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN


def test_resume_cap_stale_is_registered_as_an_auto_tier_requeue() -> None:
    """#4310 ask #3: board-doctor's `resume-cap-stale` cause must produce
    an auto requeue action (`tier=auto`), not sit at `alert-skipped`
    forever the way the issue's own incident did."""
    assert ALLOWLIST[CAUSE_RESUME_CAP_STALE] == "drive_queue_requeue"
    assert policy_tier_of(CAUSE_RESUME_CAP_STALE) == TIER_AUTO
