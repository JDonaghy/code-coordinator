"""#1632: the collector — the only part of the notifier that does I/O.

Its contract is "every source fails open to nothing": a board read that
times out, an agent that will not answer, a table that does not exist yet.
A notifier that stops working because one input is unavailable is a
notifier that goes silent exactly when the fleet is in trouble.
"""

from __future__ import annotations

import types

from coord.notifier import collect
from coord.notifier.store import NotifierState

NOW = 2_000_000.0


class FakeMachine:
    def __init__(self, name, host):
        self.name = name
        self.host = host


class FakeConfig:
    def __init__(self, machines=()):
        self.machines = list(machines)
        self.notifications = types.SimpleNamespace(web_base_url="http://d:7434")


def assignment(**kw):
    base = dict(
        assignment_id="a1",
        repo_name="coord",
        issue_number=42,
        for_issue_number=None,
        type="work",
        machine_name="dellserver",
        issue_title="do the thing",
        status="running",
        dispatched_at=NOW - 600.0,
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


CONFIG = FakeConfig([FakeMachine("dellserver", "dellserver")])


def test_probe_carries_stuck_and_last_output_from_the_agent():
    status = {
        "active": [
            {
                "id": "a1",
                "progress": {"stuck": "need a decision"},
                "last_output_at": NOW - 120.0,
            }
        ]
    }
    probes = collect.running_probes(
        CONFIG,
        now=NOW,
        notifier_state=NotifierState(),
        active=[assignment()],
        agent_status=lambda host: status,
    )
    assert len(probes) == 1
    assert probes[0].stuck_message == "need a decision"
    assert probes[0].last_output_at == NOW - 120.0
    assert probes[0].agent_reachable is True


def test_an_unreachable_agent_leaves_the_probe_blind_rather_than_absent():
    """A machine that will not answer must not silently look like a worker
    that went quiet — both fields stay None so the silence and STUCK probes
    decline to fire, while the elapsed probe still works off the board.
    ``agent_reachable`` records the confirmed failure (#2657) so the
    elapsed probe's "agent unreachable" escape hatch can tell this apart
    from a reachable agent that just does not list the id."""
    probes = collect.running_probes(
        CONFIG,
        now=NOW,
        notifier_state=NotifierState(),
        active=[assignment()],
        agent_status=lambda host: None,
    )
    assert len(probes) == 1
    assert probes[0].last_output_at is None
    assert probes[0].stuck_message is None
    assert probes[0].dispatched_at == NOW - 600.0
    assert probes[0].agent_reachable is False


def test_a_reachable_agent_that_does_not_list_the_id_is_marked_reachable():
    """#2657: the collector's fix for the false-page bug. The agent answers
    `/status` — payload has BOTH an empty `active` and an empty
    `completed` for this id (e.g. a payload that raced a fresh dispatch) —
    so `last_output_at` is still `None`, but `agent_reachable` is `True`,
    not `False`. That is what lets the predicate distinguish "we failed to
    look" from "we looked, and it just is not there"."""
    probes = collect.running_probes(
        CONFIG,
        now=NOW,
        notifier_state=NotifierState(),
        active=[assignment()],
        agent_status=lambda host: {"active": [], "completed": []},
    )
    assert len(probes) == 1
    assert probes[0].last_output_at is None
    assert probes[0].agent_reachable is True


def test_an_assignment_the_agent_reports_completed_produces_no_probe():
    """#2657 root cause: the board row can still say `running` for up to
    two notifier ticks after the agent has already moved the id to
    `completed` (the reconcile gap `coord-notify.timer`'s 5-minute cadence
    leaves open). The agent's own `completed` list is positive proof the
    leg finished — stronger than anything a probe could conclude from
    silence — so no probe must be produced for it at all, regardless of
    what the board still says."""
    status = {
        "active": [],
        "completed": [{"id": "a1", "status": "done", "exit_code": 0}],
    }
    probes = collect.running_probes(
        CONFIG,
        now=NOW,
        notifier_state=NotifierState(),
        active=[assignment()],
        agent_status=lambda host: status,
    )
    assert probes == []


def test_replay_the_two_observed_false_pages_yields_zero_events():
    """#2657 acceptance: replay the incident shape verbatim — a leg
    dispatched 19 minutes ago whose owning agent answers with an empty
    `active` list and the id present in `completed` with `exit_code: 0`.
    Before this fix this produced an `over_baseline` page blaming "agent
    unreachable" 3m49s / 5s after the leg had already exited 0; after the
    fix it must produce zero probes and therefore zero events end to end."""
    from coord.notifier.baseline import build_baselines
    from coord.notifier.predicate import PipelineSnapshot, evaluate

    status = {
        "active": [],
        "completed": [{"id": "a1", "status": "done", "exit_code": 0}],
    }
    probes = collect.running_probes(
        CONFIG,
        now=NOW,
        notifier_state=NotifierState(),
        active=[assignment(dispatched_at=NOW - 19 * 60.0)],
        agent_status=lambda host: status,
    )
    assert probes == []

    events = evaluate(PipelineSnapshot(now=NOW, probes=probes), build_baselines([]))
    assert events == []


def test_an_agent_that_raises_does_not_abort_the_sweep():
    def boom(host):
        raise OSError("connection reset")

    probes = collect.running_probes(
        CONFIG, now=NOW, notifier_state=NotifierState(),
        active=[assignment()], agent_status=boom,
    )
    assert len(probes) == 1


def test_only_running_assignments_become_probes():
    probes = collect.running_probes(
        CONFIG, now=NOW, notifier_state=NotifierState(),
        active=[assignment(status="done"), assignment(assignment_id="a2", status="running")],
        agent_status=lambda host: None,
    )
    assert [p.assignment_id for p in probes] == ["a2"]


def test_tier_comes_from_the_issue_labels():
    probes = collect.running_probes(
        CONFIG, now=NOW, notifier_state=NotifierState(),
        active=[assignment()],
        labels_by_issue={("coord", 42): ["bug", "tier:large"]},
        agent_status=lambda host: None,
    )
    assert probes[0].tier == "large"


def test_a_drive_nudge_is_read_off_the_store():
    """The notifier consumes drive's stall decision (#1593) rather than
    recomputing one."""
    state = NotifierState(nudges={"coord#42": {"at": NOW - 3600.0, "stalled_for": 1800.0}})
    probes = collect.running_probes(
        CONFIG, now=NOW, notifier_state=state,
        active=[assignment()], agent_status=lambda host: None,
    )
    assert probes[0].nudged_at == NOW - 3600.0
    assert probes[0].stalled_for == 1800.0


def test_urgency_is_read_off_the_store():
    state = NotifierState(urgent={"coord#42": NOW + 3600.0})
    probes = collect.running_probes(
        CONFIG, now=NOW, notifier_state=state,
        active=[assignment()], agent_status=lambda host: None,
    )
    assert probes[0].urgent is True


def test_an_expired_urgency_no_longer_pierces():
    state = NotifierState(urgent={"coord#42": NOW - 1.0})
    probes = collect.running_probes(
        CONFIG, now=NOW, notifier_state=state,
        active=[assignment()], agent_status=lambda host: None,
    )
    assert probes[0].urgent is False


def test_for_issue_number_wins_over_issue_number():
    """Attribution follows `effective_issue_number` — a smoke/review leg is
    stratified and linked against the issue it is FOR."""
    probes = collect.running_probes(
        CONFIG, now=NOW, notifier_state=NotifierState(),
        active=[assignment(issue_number=999, for_issue_number=42)],
        agent_status=lambda host: None,
    )
    assert probes[0].issue == 42


# ── fleet CRIT filtering ─────────────────────────────────────────────────


def _health(machine="dellserver", check_id="disk", severity="crit"):
    return {
        "machine_health": [
            {"machine": machine, "results": [
                {"check_id": check_id, "severity": severity, "detail": "2% free"}
            ]}
        ]
    }


def test_an_invalidating_crit_on_a_busy_machine_fires():
    crits = collect.fleet_crits(_health(), busy_machines={"dellserver"})
    assert [c.check_id for c in crits] == ["disk"]


def test_a_crit_on_an_idle_machine_is_not_an_event():
    """Nothing is in flight there, so nothing is being invalidated, so
    nobody needs to be interrupted."""
    assert collect.fleet_crits(_health(), busy_machines={"precision"}) == []


def test_a_non_invalidating_crit_is_left_to_coord_health():
    assert collect.fleet_crits(
        _health(check_id="tui_binary"), busy_machines={"dellserver"}
    ) == []


def test_a_warn_is_not_a_crit():
    assert collect.fleet_crits(
        _health(severity="warn"), busy_machines={"dellserver"}
    ) == []


def test_missing_health_data_is_not_an_event():
    assert collect.fleet_crits(None, busy_machines={"dellserver"}) == []
    assert collect.fleet_crits({}, busy_machines={"dellserver"}) == []
    assert collect.fleet_crits({"machine_health": "nonsense"},
                               busy_machines={"dellserver"}) == []


# ── sustained-CPU fleet CRIT (#3780) ──────────────────────────────────────
#
# `fleet_sustained_cpu` is a scope="fleet" check, so its result lives in
# the flat `fleet_checks` list, not nested under a `machine_health` row —
# a different shape from every other test in this section, and the exact
# gap this check closes.


def _fleet_checks(machine="macmini", check_id="fleet_sustained_cpu", severity="crit"):
    return {
        "fleet_checks": [
            {
                "check_id": check_id,
                "subject": machine,
                "severity": severity,
                "headroom": "cpu ≥85% for 6.0h (857/900 samples)",
                "detail": "peak 97%, mean 91% over 900 ok samples",
            }
        ]
    }


def test_a_sustained_cpu_crit_on_a_busy_machine_fires():
    crits = collect.fleet_crits(_fleet_checks(), busy_machines={"macmini"})
    assert [c.check_id for c in crits] == ["fleet_sustained_cpu"]
    assert crits[0].machine == "macmini"
    # The headroom string, not detail, is what names the duration.
    assert "6.0h" in crits[0].detail


def test_a_sustained_cpu_crit_on_an_idle_machine_is_not_an_event():
    assert collect.fleet_crits(_fleet_checks(), busy_machines={"precision"}) == []


def test_a_non_invalidating_fleet_scope_crit_is_left_to_coord_health():
    assert collect.fleet_crits(
        _fleet_checks(check_id="some_other_fleet_check"), busy_machines={"macmini"}
    ) == []


def test_a_sustained_cpu_warn_is_not_a_crit():
    assert collect.fleet_crits(
        _fleet_checks(severity="warn"), busy_machines={"macmini"}
    ) == []


def test_machine_health_and_fleet_checks_crits_combine():
    """One snapshot can carry both shapes at once — a disk CRIT on one
    machine and a sustained-CPU CRIT on another must both surface."""
    health = _health()
    health.update(_fleet_checks(machine="macmini"))
    crits = collect.fleet_crits(health, busy_machines={"dellserver", "macmini"})
    assert sorted((c.machine, c.check_id) for c in crits) == [
        ("dellserver", "disk"),
        ("macmini", "fleet_sustained_cpu"),
    ]


# ── every source fails open ──────────────────────────────────────────────


def test_an_unavailable_merge_queue_yields_no_parked_gates(monkeypatch):
    import coord.merge_queue as mq

    monkeypatch.setattr(
        mq, "load_queue", lambda: (_ for _ in ()).throw(RuntimeError("no such table"))
    )
    assert collect.parked_gates(notifier_state=NotifierState(), now=NOW) == []


def test_an_unavailable_escalation_table_yields_no_halted_drives(monkeypatch):
    import coord.state as state_mod

    monkeypatch.setattr(
        state_mod, "list_drive_escalations",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("db gone")),
    )
    assert collect.halted_drives(notifier_state=NotifierState(), now=NOW) == []


def test_unavailable_history_is_an_empty_population(monkeypatch):
    import coord.usage as usage_mod

    monkeypatch.setattr(
        usage_mod, "fetch_usage_rows",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("board unreachable")),
    )
    assert collect.history_rows() == []


def test_unavailable_labels_degrade_to_untiered(monkeypatch):
    import coord.dao as dao

    class Boom:
        def list_issues(self):
            raise RuntimeError("nope")

    monkeypatch.setattr(dao, "SqliteStore", Boom)
    assert collect.issue_label_index() == {}


# ── the step-4 queue alert is a halted drive only when it names a remedy ──
#
# `plan_tick`'s step 4 writes one `drive_escalations` row for the whole
# queue (keyed by `QUEUE_ALERT_REPO`/`QUEUE_ALERT_ISSUE`) whenever nothing
# launched. Whether that row should page is decided once, at the producer:
# `command` stays at `QUEUE_ALERT_NO_REMEDY_COMMAND` when every stalled
# entry is a benign deferral (nothing to fix, self-heals next tick), and
# carries a real remedy the moment even one entry is genuinely blocked.
# `halted_drives()` only ever reads that single field back.


def test_a_routine_nothing_eligible_queue_alert_is_not_a_halted_drive(monkeypatch):
    import coord.state as state_mod
    from coord.drive_queue import (
        QUEUE_ALERT_ISSUE,
        QUEUE_ALERT_NO_REMEDY_COMMAND,
        QUEUE_ALERT_REPO,
    )

    monkeypatch.setattr(
        state_mod, "list_drive_escalations",
        lambda *a, **kw: [
            {
                "repo_name": QUEUE_ALERT_REPO,
                "issue_number": QUEUE_ALERT_ISSUE,
                "stage": "drive-queue",
                "reason": "nothing eligible to launch: considered 3 waiting entries, 0 free slot(s)",
                "proposed_command": QUEUE_ALERT_NO_REMEDY_COMMAND,
            }
        ],
    )
    assert collect.halted_drives(notifier_state=NotifierState(), now=NOW) == []


def test_a_queue_alert_naming_a_blocked_entrys_remedy_becomes_a_halted_drive(monkeypatch):
    """A step-4 alert produced with at least one genuinely `blocked` entry
    carries a real remedy command rather than the no-remedy sentinel, so it
    pages exactly like any other halted drive."""
    import coord.state as state_mod
    from coord.drive_queue import QUEUE_ALERT_ISSUE, QUEUE_ALERT_REPO

    monkeypatch.setattr(
        state_mod, "list_drive_escalations",
        lambda *a, **kw: [
            {
                "repo_name": QUEUE_ALERT_REPO,
                "issue_number": QUEUE_ALERT_ISSUE,
                "stage": "drive-queue",
                "reason": "nothing eligible to launch: considered 1 waiting entry, 0 free slot(s)",
                "proposed_command": (
                    "coord drive-queue remove <repo> <issue> && "
                    "coord drive-queue add <repo> <issue> — for each BLOCKED "
                    "entry named above"
                ),
            }
        ],
    )
    out = collect.halted_drives(notifier_state=NotifierState(), now=NOW)
    assert len(out) == 1
    assert out[0].repo == QUEUE_ALERT_REPO
    assert out[0].issue == QUEUE_ALERT_ISSUE
    assert out[0].proposed_command and "drive-queue remove" in out[0].proposed_command


def test_a_genuine_queue_hold_alert_still_becomes_a_halted_drive(monkeypatch):
    """A hold/cordon/drift escalation names a real one-key fix, so it keeps
    producing a `HaltedDrive` even though it shares the same synthetic
    queue-alert key as the routine "nothing eligible" record."""
    import coord.state as state_mod
    from coord.drive_queue import QUEUE_ALERT_ISSUE, QUEUE_ALERT_REPO

    monkeypatch.setattr(
        state_mod, "list_drive_escalations",
        lambda *a, **kw: [
            {
                "repo_name": QUEUE_ALERT_REPO,
                "issue_number": QUEUE_ALERT_ISSUE,
                "stage": "drive-queue",
                "reason": "fleet hold: operator declared",
                "proposed_command": "coord drive-queue resume",
            }
        ],
    )
    out = collect.halted_drives(notifier_state=NotifierState(), now=NOW)
    assert len(out) == 1
    assert out[0].repo == QUEUE_ALERT_REPO
    assert out[0].issue == QUEUE_ALERT_ISSUE
    assert "fleet hold" in out[0].reason
    assert out[0].proposed_command == "coord drive-queue resume"


# ── #3983: a benign per-tick queue alert must not hide a wedged root ───────
#
# The quadraui#2341 incident: a `parked` needs-decomposition root
# (`attempts=0`) with 13 `waiting` dependents chained on it via `after=`.
# Those dependents never reach `blocked` (`_resolve_prereqs` gives a
# `parked` pre-req an ordinary deferral, not the unsatisfiable verdict a
# `blocked`/`failed` one gets), so step 4 kept re-writing the benign
# no-remedy sentinel over the root's own finding every tick — exactly the
# shape `test_a_routine_nothing_eligible_queue_alert_is_not_a_halted_drive`
# above already skips. `halted_drives` must still page on the root by
# re-deriving the live #2944/#2978 finding directly, independent of
# whatever (if anything) the escalations table holds.


def test_a_wedged_parked_root_pages_even_with_only_a_benign_queue_alert(monkeypatch):
    import coord.state as state_mod
    from coord.drive_queue import (
        QUEUE_ALERT_ISSUE,
        QUEUE_ALERT_NO_REMEDY_COMMAND,
        QUEUE_ALERT_REPO,
    )

    monkeypatch.setattr(
        state_mod, "list_drive_escalations",
        lambda *a, **kw: [
            {
                "repo_name": QUEUE_ALERT_REPO,
                "issue_number": QUEUE_ALERT_ISSUE,
                "stage": "drive-queue",
                "reason": "nothing eligible to launch: considered 13 waiting entries, 3 free slot(s)",
                "proposed_command": QUEUE_ALERT_NO_REMEDY_COMMAND,
            }
        ],
    )
    root_row = {
        "repo_name": "quadraui",
        "issue_number": 2341,
        "position": 1,
        "state": "parked",
        "attempts": 0,
        "deferrals": 380,
        "last_reason": "needs_decomposition park [needs-decomposition #3931]",
        "after_json": [],
    }
    dependent_rows = [
        {
            "repo_name": "quadraui",
            "issue_number": 3000 + i,
            "position": 2 + i,
            "state": "waiting",
            "attempts": 0,
            "deferrals": 40,
            "last_reason": "",
            "after_json": ["quadraui#2341"],
        }
        for i in range(13)
    ]
    monkeypatch.setattr(
        state_mod, "list_drive_queue",
        lambda *a, **kw: [root_row, *dependent_rows],
    )

    out = collect.halted_drives(notifier_state=NotifierState(), now=NOW)
    assert len(out) == 1
    drive = out[0]
    assert drive.repo == "quadraui"
    assert drive.issue == 2341
    assert "380 deferrals" in drive.reason
    assert "13 dependent" in drive.reason
    # #3983 review: a needs-decomposition park is never cleared by a
    # `remove`+`add` requeue — that just relaunches the drive straight back
    # into re-emitting the identical split proposal. The remedy is
    # read-only here; the manual next step is named inline in `reason`.
    assert drive.proposed_command == "coord drive-queue list --repo quadraui"


def test_an_unreachable_wait_root_already_escalated_is_not_duplicated(monkeypatch):
    """A root that already has its OWN real escalation (e.g. board-doctor's
    cause-specific diagnosis) must page once, not twice under two different
    reason strings."""
    import coord.state as state_mod

    monkeypatch.setattr(
        state_mod, "list_drive_escalations",
        lambda *a, **kw: [
            {
                "repo_name": "quadraui",
                "issue_number": 2341,
                "stage": "board-doctor",
                "reason": "cause=needs_decomposition",
                "proposed_command": "coord log <aid>",
            }
        ],
    )
    monkeypatch.setattr(
        state_mod, "list_drive_queue",
        lambda *a, **kw: [
            {
                "repo_name": "quadraui",
                "issue_number": 2341,
                "position": 1,
                "state": "parked",
                "attempts": 0,
                "deferrals": 380,
                "last_reason": "needs_decomposition park [needs-decomposition #3931]",
                "after_json": [],
            }
        ],
    )

    out = collect.halted_drives(notifier_state=NotifierState(), now=NOW)
    assert len(out) == 1
    assert out[0].reason == "board-doctor: cause=needs_decomposition"


def test_a_wedged_parked_root_with_no_dependents_pages_without_claiming_a_chain(
    monkeypatch,
):
    import coord.state as state_mod

    monkeypatch.setattr(state_mod, "list_drive_escalations", lambda *a, **kw: [])
    monkeypatch.setattr(
        state_mod, "list_drive_queue",
        lambda *a, **kw: [
            {
                "repo_name": "quadraui",
                "issue_number": 2341,
                "position": 1,
                "state": "parked",
                "attempts": 0,
                "deferrals": 380,
                "last_reason": "needs_decomposition park [needs-decomposition #3931]",
                "after_json": [],
            }
        ],
    )

    out = collect.halted_drives(notifier_state=NotifierState(), now=NOW)
    assert len(out) == 1
    assert out[0].repo == "quadraui"
    assert out[0].issue == 2341
    assert "380 deferrals" in out[0].reason
    assert "dependent entr" not in out[0].reason
    assert "self-heal" not in out[0].reason


def test_a_board_doctor_diagnosis_survives_unabridged_into_a_halted_drive():
    """#3883: the rich diagnosis `coord.board_doctor_policy.
    escalation_alert_dispatcher` writes (cause, evidence, attempts,
    options with commands) must reach the phone alert whole — this proves
    the one hop `halted_drives` owns (`drive_escalations` row ->
    `HaltedDrive`) carries it through unabridged, the same real write path
    `coord drive-queue sweep` uses, not a hand-built fixture that could
    drift from what that writer actually produces.
    """
    from coord import state
    from coord.board_doctor import CAUSE_CEILING_BLOCKED_MERGEABLE, StuckRow
    from coord.board_doctor_policy import escalation_alert_dispatcher

    row = StuckRow(
        queue="drive-queue",
        key="acme/widgets#77",
        state="stuck",
        cause=CAUSE_CEILING_BLOCKED_MERGEABLE,
        confidence="medium",
        evidence=("coord gates: every required gate reads clear",),
        fresh=True,
    )
    assert escalation_alert_dispatcher(row) is True

    out = collect.halted_drives(notifier_state=NotifierState(), now=NOW)
    assert len(out) == 1
    drive = out[0]
    assert drive.repo == "acme/widgets"
    assert drive.issue == 77
    assert f"cause={CAUSE_CEILING_BLOCKED_MERGEABLE}" in drive.reason
    assert "options:" in drive.reason
    assert "[recommended]" in drive.reason
    assert drive.proposed_command == "coord status"

    state.dismiss_drive_escalation("acme/widgets", 77)


# ── #4264: the stalled-root guarantee's own bookkeeping row never pages ────
#
# `coord.notify.ensure_stalled_root_push` already delivers its push straight
# to the transport and only THEN writes a `(stalled-root:<repo>)` row to
# remember it did. That row must never be read back by `halted_drives` as a
# fresh escalation — the next notifier tick would build and page a SECOND
# `drive:(stalled-root:...) — drive halted` event for the exact same root,
# breaking "exactly one delivered operator push per root".


def test_the_stalled_root_guard_row_never_becomes_a_halted_drive():
    from coord import notify as notify_mod
    from coord.board_doctor import StuckRow

    row = StuckRow(
        queue="drive-queue", key="quadraui#2695", state="blocked",
        cause="premise-refusal", confidence="high", evidence=("blocked for 8h",),
    )
    delivered = notify_mod.ensure_stalled_root_push(
        row, blocked_dependents=3, now=1_000.0,
        notifier=lambda title, body: True,
    )
    assert delivered is True

    out = collect.halted_drives(notifier_state=NotifierState(), now=NOW)
    assert out == []
