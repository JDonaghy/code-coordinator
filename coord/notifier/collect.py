"""Turn the live fleet into a :class:`PipelineSnapshot` (#1632).

This is the *only* module in the notifier that does I/O.  The predicate
next door is pure and knows nothing about boards, agents or HTTP, which is
what lets the acceptance tests drive the whole decision path without a
network.

**Every source here fails open to "nothing".**  A board read that times
out, an agent that will not answer, a merge queue table that does not
exist yet — each degrades to an empty list for that source alone rather
than aborting the tick.  A notifier that stops working because one of its
inputs is unavailable is a notifier that goes silent exactly when the
fleet is in trouble.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Mapping, Sequence

from coord.notifier.baseline import UNTIERED, tier_from_labels
from coord.notifier.predicate import (
    FleetCrit,
    HaltedDrive,
    ParkedGate,
    PipelineSnapshot,
    WorkerProbe,
)
from coord.notifier.store import NotifierState, nudge_for, urgent_key, urgent_keys

log = logging.getLogger(__name__)

#: Fleet CRITs that invalidate *in-flight work*, as opposed to CRITs that
#: merely need attention eventually.  Disk mainly (#1625): a verdict
#: recorded under disk pressure is worse than a red one, because a red one
#: is at least honest.  Deliberately an allowlist — every other check
#: belongs to `coord health`, not to a phone at 3pm.
#:
#: These come from ``machine_health`` rows (scope="machine"/"checkout"
#: checks, nested per machine).  See ``FLEET_SCOPE_INVALIDATING_CHECK_IDS``
#: for the sibling list covering scope="fleet" checks, which live in a
#: separate, flat ``fleet_checks`` list instead.
INVALIDATING_CHECK_IDS = frozenset({"disk", "cargo_targets"})

#: Scope="fleet" check_ids that degrade in-flight work on a busy machine
#: (#3780).  A machine whose CPU has stayed pinned for the whole metrics
#: window is not corrupting what gets recorded the way disk pressure does
#: — it is just making every leg on that machine slower, which is still
#: fleet degradation nobody downstream of this collector would otherwise
#: notice.
FLEET_SCOPE_INVALIDATING_CHECK_IDS = frozenset({"fleet_sustained_cpu"})

#: Board statuses that mean the leg is in flight right now.
_ACTIVE_STATUSES = frozenset({"running"})

AgentStatusFn = Callable[[str], "dict | None"]


def _default_agent_status(host: str) -> dict | None:
    from coord.notify import _agent_status  # noqa: PLC0415

    return _agent_status(host)


def issue_label_index() -> dict[tuple[str, int], list[str]]:
    """``(repo, issue) -> labels`` for tier stratification.

    Tier lives on the GitHub issue (``tier:large``), never on the
    assignment row, so the baseline's third stratification axis needs this
    join.  An unavailable issue cache degrades to ``{}``, which puts every
    leg in the ``untiered`` bucket — a coarser baseline, not a wrong one.
    """
    try:
        from coord.dao import SqliteStore  # noqa: PLC0415

        rows = SqliteStore().list_issues()
    except Exception as exc:  # noqa: BLE001 — see module docstring
        log.debug("notifier: issue labels unavailable (%s)", exc)
        return {}

    index: dict[tuple[str, int], list[str]] = {}
    for row in rows:
        try:
            repo = str(row.get("repo_name") or "")
            number = int(row.get("number"))
        except (TypeError, ValueError):
            continue
        labels = row.get("labels") or []
        if isinstance(labels, list):
            index[(repo, number)] = [str(x) for x in labels]
    return index


def history_rows() -> list[dict]:
    """Historical assignment rows the baseline is learned from.

    ``fetch_usage_rows`` deliberately returns full history rather than the
    retention-capped board projection — a baseline computed over the last
    few hours would track the incident it is supposed to detect.
    """
    try:
        from coord.usage import fetch_usage_rows  # noqa: PLC0415

        return list(fetch_usage_rows())
    except Exception as exc:  # noqa: BLE001
        log.debug("notifier: usage history unavailable (%s)", exc)
        return []


def _board_active() -> list[Any]:
    try:
        from coord.state import build_board  # noqa: PLC0415

        board = build_board()
    except Exception as exc:  # noqa: BLE001
        log.debug("notifier: board unavailable (%s)", exc)
        return []
    return list(getattr(board, "active", []) or [])


def running_probes(
    config: Any,
    *,
    now: float,
    notifier_state: NotifierState,
    labels_by_issue: Mapping[tuple[str, int], list[str]] | None = None,
    agent_status: AgentStatusFn | None = None,
    active: Sequence[Any] | None = None,
) -> list[WorkerProbe]:
    """One :class:`WorkerProbe` per in-flight assignment — but NOT for an
    assignment the owning agent itself reports ``completed`` (#2657): that
    is positive proof the leg finished, stronger than anything a probe
    could conclude from silence, so no probe is emitted for it at all and
    the stale board row (reconciled on the next ``coord notify`` run) never
    gets to page.

    ``stuck_message`` and ``last_output_at`` come from the owning machine's
    agent ``/status`` — the coordinator cannot stat a log file on another
    host, so an unreachable agent leaves both ``None`` and the silence and
    STUCK probes simply decline to fire for that worker.  "We failed to
    look" must never be reported as "it went quiet".  ``agent_reachable``
    (#2657) records *why* ``last_output_at`` came back ``None`` — the agent
    never answered (``False``), or it answered and simply does not list
    this id as running (``True``) — so the predicate can tell "we failed to
    look" apart from "we looked, and it is not there" instead of collapsing
    both into an "agent unreachable" claim the collector never established.
    """
    labels_by_issue = labels_by_issue or {}
    agent_status = agent_status or _default_agent_status
    urgent = urgent_keys(notifier_state, now=now)
    rows = list(active) if active is not None else _board_active()
    rows = [a for a in rows if str(getattr(a, "status", "")) in _ACTIVE_STATUSES]
    if not rows:
        return []

    hosts = {m.name: m.host for m in getattr(config, "machines", []) or []}
    wanted = {str(getattr(a, "machine_name", "")) for a in rows}
    statuses: dict[str, dict] = {}
    reachable: dict[str, bool] = {}
    for machine in sorted(n for n in wanted if n):
        host = hosts.get(machine)
        if not host:
            continue
        try:
            payload = agent_status(host)
        except Exception as exc:  # noqa: BLE001
            log.debug("notifier: agent %s unreachable (%s)", machine, exc)
            payload = None
        # A machine we actually asked gets a definite True/False here even
        # when the payload is empty — `reachable` answers "did the agent
        # answer at all", not "did it have anything to say".  A machine
        # with no configured host is never asked and stays out of this
        # dict entirely, which the predicate reads as "unknown", not
        # "unreachable" (#2657) — see `WorkerProbe.agent_reachable`.
        reachable[machine] = payload is not None
        if payload:
            statuses[machine] = payload

    by_id: dict[str, dict] = {}
    completed_by_id: dict[str, dict] = {}
    for payload in statuses.values():
        for entry in payload.get("active") or []:
            if isinstance(entry, dict) and entry.get("id"):
                by_id[str(entry["id"])] = entry
        for entry in payload.get("completed") or []:
            if isinstance(entry, dict) and entry.get("id"):
                completed_by_id[str(entry["id"])] = entry

    probes: list[WorkerProbe] = []
    for assignment in rows:
        aid = str(getattr(assignment, "assignment_id", "") or "")
        if not aid:
            continue
        if aid in completed_by_id:
            # The owning agent has already moved this id to its `completed`
            # list — the leg exited, and the board's `in_progress` row just
            # has not been reconciled yet (up to two notifier ticks land in
            # that gap, #2657).  This is stronger evidence than any probe
            # below could produce, so skip the assignment entirely rather
            # than let a stale board row page.
            continue
        repo = str(getattr(assignment, "repo_name", "") or "")
        issue = getattr(assignment, "for_issue_number", None) or getattr(
            assignment, "issue_number", None
        )
        try:
            issue = int(issue)
        except (TypeError, ValueError):
            continue

        machine = str(getattr(assignment, "machine_name", "") or "")
        entry = by_id.get(aid) or {}
        progress = entry.get("progress") or {}
        stuck = progress.get("stuck") if isinstance(progress, dict) else None
        last_output_at = entry.get("last_output_at")
        try:
            last_output_at = None if last_output_at is None else float(last_output_at)
        except (TypeError, ValueError):
            last_output_at = None

        nudge = nudge_for(notifier_state, repo, issue) or {}
        probes.append(
            WorkerProbe(
                assignment_id=aid,
                repo=repo,
                issue=issue,
                type=str(getattr(assignment, "type", "work") or "work"),
                tier=tier_from_labels(labels_by_issue.get((repo, issue))) or UNTIERED,
                machine=machine,
                issue_title=str(getattr(assignment, "issue_title", "") or ""),
                dispatched_at=getattr(assignment, "dispatched_at", None),
                last_output_at=last_output_at,
                agent_reachable=reachable.get(machine),
                stuck_message=str(stuck) if stuck else None,
                nudged_at=nudge.get("at"),
                stalled_for=nudge.get("stalled_for"),
                urgent=urgent_key(repo, issue) in urgent,
            )
        )
    return probes


def parked_gates(*, notifier_state: NotifierState, now: float) -> list[ParkedGate]:
    """Merge-queue entries parked at ``HUMAN_REQUIRED``.

    Terminal by construction: the merge queue will not retry these, and
    ``_RETRYABLE_MERGE_STATUSES`` in `drive` pointedly excludes the state.
    Nobody is coming unless the operator comes.
    """
    try:
        from coord import merge_queue as mq  # noqa: PLC0415

        entries = mq.load_queue()
    except Exception as exc:  # noqa: BLE001
        log.debug("notifier: merge queue unavailable (%s)", exc)
        return []

    urgent = urgent_keys(notifier_state, now=now)
    out: list[ParkedGate] = []
    for entry in entries:
        if str(getattr(entry, "state", "")) != "human_required":
            continue
        repo = str(getattr(entry, "repo_name", "") or "")
        try:
            issue = int(getattr(entry, "issue_number", 0) or 0)
        except (TypeError, ValueError):
            continue
        out.append(
            ParkedGate(
                repo=repo,
                issue=issue,
                reason=str(getattr(entry, "error", "") or ""),
                assignment_id=getattr(entry, "assignment_id", None),
                gate="merge",
                urgent=urgent_key(repo, issue) in urgent,
            )
        )
    return out


def halted_drives(*, notifier_state: NotifierState, now: float) -> list[HaltedDrive]:
    """Drives that stopped and recorded an escalation.

    A ``drive_escalations`` row is exactly the condition this feature
    exists for: the drive reached a decision it cannot make, exited, and
    nothing will tick that issue again until a human looks.

    One queue-level row is the exception: `plan_tick`'s step 4 writes a
    "nothing eligible to launch" record on an ordinary quiet tick whenever
    every stalled entry is a benign deferral rather than an actual block —
    self-healing (the next tick that finds something to launch clears it)
    and carrying no real fix, which is exactly why its ``proposed_command``
    is left at ``QUEUE_ALERT_NO_REMEDY_COMMAND`` instead of naming one (see
    that constant). `coord drive-queue status` still shows it on request;
    this function just stops it from becoming a push. A queue-level alert
    that DOES carry a real ``proposed_command`` (because step 4 found at
    least one genuinely blocked entry) is never a sentinel match here, so it
    pages like any other halted drive.

    #3983: the benign-sentinel skip above is exactly the gap that let
    quadraui#2341 page nobody for ~13h. That row's own last_reason (a #3931
    needs-decomposition park) qualifies `coord.drive_queue.
    detect_unreachable_waits`'s #2944/#2978 guaranteed-false-wait shape, but
    its 13 `waiting` dependents never reach `blocked` — `_resolve_prereqs`
    treats a `parked` pre-req as an ordinary unsatisfied deferral, never the
    unsatisfiable one a `blocked`/`failed` pre-req gets — so step 4 kept
    re-writing the SAME benign sentinel over the root's own finding, every
    3-minute tick, for as long as the dependents sat `waiting`. The
    board-doctor alert tier (#3979's CAUSE_NEEDS_DECOMPOSITION) would also
    page this root, but ships dry-run by default (#3758) and its own
    hourly sweep is a separate, operator-armed opt-in — not something this
    function may assume is on. So this directly re-derives the same live
    finding `coord drive-queue status`'s `alert:` line and `coord doctor`'s
    `wedged_drive_queue` WARN already show, straight from the queue, with
    the REAL (repo, issue) of the root rather than the synthetic
    `QUEUE_ALERT_REPO`/`QUEUE_ALERT_ISSUE` key step 4 writes to — one
    detection (`detect_unreachable_waits`), three surfaces that can never
    say different things (#2096).

    A root already carrying its OWN real escalation record (any stage) is
    skipped here — that record is richer (board-doctor's cause-specific
    diagnosis, when it ran) and must not be shadowed by this generic
    fallback finding the identical row a second time under a different
    reason string.

    #4264: `coord.notify.ensure_stalled_root_push`'s own
    ``(stalled-root:<repo>)`` bookkeeping row is excluded the same way the
    benign queue-alert sentinel above is. That row is not a fresh
    escalation waiting for a push — it already IS one, delivered straight
    to the transport the moment it was written — so reading it back here
    would page the operator a second time for the same root on the very
    next tick.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        QUEUE_ALERT_ISSUE,
        QUEUE_ALERT_REPO,
        is_benign_queue_alert_command,
    )
    from coord.notify import is_stalled_root_guard_repo  # noqa: PLC0415

    try:
        from coord.state import list_drive_escalations  # noqa: PLC0415

        records = list_drive_escalations()
    except Exception as exc:  # noqa: BLE001
        log.debug("notifier: drive escalations unavailable (%s)", exc)
        records = []

    urgent = urgent_keys(notifier_state, now=now)
    out: list[HaltedDrive] = []
    escalated_keys: set[tuple[str, int]] = set()
    for record in records:
        repo = str(record.get("repo_name") or "")
        try:
            issue = int(record.get("issue_number"))
        except (TypeError, ValueError):
            continue
        if is_stalled_root_guard_repo(repo):
            continue
        command = str(record.get("proposed_command") or "").strip()
        if (
            repo == QUEUE_ALERT_REPO
            and issue == QUEUE_ALERT_ISSUE
            and is_benign_queue_alert_command(command)
        ):
            continue
        if (repo, issue) != (QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE):
            escalated_keys.add((repo, issue))
        stage = str(record.get("stage") or "").strip()
        reason = str(record.get("reason") or "").strip()
        out.append(
            HaltedDrive(
                repo=repo,
                issue=issue,
                reason=f"{stage + ': ' if stage else ''}{reason}".strip(),
                urgent=urgent_key(repo, issue) in urgent,
                proposed_command=command or None,
            )
        )

    out.extend(
        _unreachable_wait_halted_drives(escalated_keys, urgent=urgent, now=now)
    )
    return out


def _unreachable_wait_halted_drives(
    escalated_keys: set[tuple[str, int]], *, urgent: set[str], now: float
) -> list[HaltedDrive]:
    """#3983: live `detect_unreachable_waits` roots, as `HaltedDrive`s.

    ``proposed_command`` is picked PER ROOT by
    `coord.drive_queue.unreachable_wait_remedy_command` — never the blanket
    `remove`+`add` requeue. For the three terminal-park causes (#3979's
    `needs-decomposition`/`premise-refusal`/`upstream-gap-park`) that
    requeue is actively wrong: the row's own `last_reason` already asserts
    no relaunch can resolve it, and a requeue just relaunches the drive
    straight back into re-emitting the identical park (the #3922
    needs-decomposition incident `coord.drive_queue.
    unreachable_wait_remedy_command`'s own docstring names). Those three
    get the same read-only `coord drive-queue list` fallback #3016's
    `merge_gate_remedy_command` uses for its own no-safe-command shapes
    instead — the manual next step is still named inline in ``reason`` via
    `describe_unreachable_wait`.

    Fails open to ``[]`` like every other source in this module — a queue
    read that errors must degrade silently, never take the whole notifier
    tick down with it.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        describe_unreachable_wait,
        detect_unreachable_waits,
        entries_from_rows,
        parse_key,
        unreachable_wait_remedy_command,
    )

    try:
        from coord.state import list_drive_queue  # noqa: PLC0415

        waits = detect_unreachable_waits(entries_from_rows(list_drive_queue()))
    except Exception as exc:  # noqa: BLE001
        log.debug("notifier: drive queue unavailable for unreachable-wait check (%s)", exc)
        return []

    out: list[HaltedDrive] = []
    for wait in waits:
        parsed = parse_key(wait.key)
        if parsed is None:
            continue
        repo, issue = parsed
        if (repo, issue) in escalated_keys:
            continue
        out.append(
            HaltedDrive(
                repo=repo,
                issue=issue,
                reason=(
                    "guaranteed-false wait (#2944/#2978): "
                    + describe_unreachable_wait(wait, now=now)
                ),
                urgent=urgent_key(repo, issue) in urgent,
                proposed_command=unreachable_wait_remedy_command(wait),
            )
        )
    return out


def drain_overdue(*, now: float, deadline: float | None = None) -> list[HaltedDrive]:
    """Release cordons that have outlived ``--drain-deadline`` (#2101 trap C
    / #2595).

    `coord release propagate` already computes exactly this condition
    (:func:`coord.release_cordon.Cordon.overdue`) and already prints a loud
    ``DRAIN OVERDUE:`` line the moment it fires — #2136's escalation. But
    that print happens inside a ``Type=oneshot`` timer unit, so it reaches
    the journal and nothing else: a cordon can sit 18x past its own
    deadline (#2595's ``dellserver``, cordoned 27.9h against a 90m
    deadline) with no operator told. This reads the SAME live cordon store
    `coord status`/`coord doctor` read (:func:`coord.machine_pause.cordons`,
    daemon-aware, fail-soft — never the propagation journal, which is a
    file on whichever host happens to run the timer and does not exist at
    all on a thin client) and reuses :class:`~coord.release_cordon.
    DrainEscalation` for the exact wording `_escalate_drain` already prints,
    so this channel and that one never say the condition two different ways.

    Fires per-host, keyed into a unique ``HaltedDrive`` subject
    (``(release-cordon:<machine>)``) rather than the synthetic
    ``(release-cordon)``/issue-0 key `coord release propagate` writes into
    the drive-escalations table — that key collides across hosts (only the
    LAST overdue host survives a write there); this collector recomputes
    the condition fresh from live state instead, so every overdue host gets
    its own notification and its own dedupe identity.

    ``urgent=True`` unconditionally: a blown drain deadline already means
    "new work is NOT being routed there" — the same class of deadline the
    notifier's own contract (#1632 rule) treats as opting out of quiet
    hours, not a severity judgement.
    """
    from coord.machine_pause import cordons as fetch_cordons  # noqa: PLC0415
    from coord.release_cordon import (  # noqa: PLC0415
        DEFAULT_DRAIN_DEADLINE_SECONDS,
        DrainEscalation,
    )

    limit = DEFAULT_DRAIN_DEADLINE_SECONDS if deadline is None else deadline
    try:
        live = fetch_cordons(now=now)
    except Exception as exc:  # noqa: BLE001 — see module docstring
        log.debug("notifier: cordon store unavailable (%s)", exc)
        return []

    out: list[HaltedDrive] = []
    for machine, cordon in sorted(live.items()):
        if not cordon.overdue(now, limit):
            continue
        escalation = DrainEscalation(
            machine=machine,
            waited_seconds=cordon.age(now),
            deadline_seconds=limit,
            target_version=cordon.target_version,
        )
        out.append(
            HaltedDrive(
                repo=f"(release-cordon:{machine})",
                issue=0,
                reason=escalation.message,
                urgent=True,
            )
        )
    return out


def _host_versions(fleet_health: Mapping[str, Any] | None) -> dict[str, str | None]:
    """Machine name -> reported running version, from the SAME fleet-health
    snapshot ``coord.serve_app`` threads into every notifier tick (#4417).

    ``machine_health`` rows' ``agent_runtime_version`` is literally that
    machine's own ``/health`` response's top-level ``version`` field
    (:func:`coord.health.fleet_snapshot.FleetHealthRefresher.refresh`) —
    the identical fact `coord doctor` reads straight off its own per-machine
    ``/health`` fetch into ``host_versions`` for the exact same
    :func:`coord.release_cordon.version_drift` call. Degrades to ``{}`` on
    any shape surprise (no snapshot yet, an old caller passing ``None``) —
    a missing version reads as "unknown" to ``version_drift`` which already
    fails toward not flagging, never toward a wrong drift count.
    """
    if not isinstance(fleet_health, Mapping):
        return {}
    rows = fleet_health.get("machine_health")
    if not isinstance(rows, list):
        return {}
    out: dict[str, str | None] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("machine"):
            out[str(row["machine"])] = row.get("agent_runtime_version")
    return out


def idle_release_cordon_crits(
    config: Any, *, now: float, fleet_health: Mapping[str, Any] | None = None,
) -> list[HaltedDrive]:
    """CRITs for an idle host a release cordon should be naming, but whose
    severity never reaches anyone away from a terminal (#4417).

    Two pure decisions from :mod:`coord.release_cordon`, both already
    rendered by `coord status`/`coord doctor` and reused verbatim here so
    the wording can never drift between the terminal and the phone:

    * :func:`~coord.release_cordon.idle_overdue_cordons` — an ACTIVE cordon
      on a host with zero active work, past its drain deadline (#2595).
      `coord.health.checks.release_cordon`'s `release_cordon_idle` probe
      already computes this per-machine, but a machine-scope CRIT can only
      reach this notifier via `fleet_crits`, which unconditionally requires
      the machine to be BUSY — the opposite of what this condition means by
      construction, so it can never arrive that way. See the module
      docstring's #4417 section.
    * :func:`~coord.release_cordon.uncordoned_behind_hosts` — the mirror
      case (#4392): a host a past `coord release propagate` tick's own
      verdict already named for cordoning, now idle, behind, and carrying
      no active cordon at all. Sourced from the SAME propagation-journal
      read (:func:`coord.commands.release._last_tick_cordoned_hosts`)
      `coord doctor` uses for *confirmed_cordoned*/*confirmed_target_version*
      — using that tick's own target as *target_version* too, so the
      equality :func:`uncordoned_behind_hosts` itself requires is satisfied
      by construction rather than needing a second, PyPI-resolved "current
      expected version" call on every notifier tick.

    Modelled directly on :func:`drain_overdue` above, not routed through
    the health-check registry: both conditions need the canonical board
    (for "idle"), the canonical cordon store, and the propagation journal —
    a view that is only trustworthy gathered centrally, on the one host
    actually running this collector, the same reason `drain_overdue` reads
    the cordon store directly rather than through a machine-scope probe.

    One ``HaltedDrive`` per affected host per condition, keyed uniquely so
    every host gets its own notification and its own dedupe identity.
    ``urgent=True`` unconditionally, same rule `drain_overdue` applies: a
    host already excluded from (or wrongly left eligible for) new dispatch
    is the #1632 "opts out of quiet hours" class, not a severity judgement.

    Fails CLOSED on a board read failure, deliberately the opposite of this
    module's own "fail open to nothing" rule (see the module docstring):
    both conditions below mean "idle", and the module-level
    ``_board_active()`` helper (used by :func:`running_probes`, where
    "nothing active" safely means "no probes to emit") degrades a board
    failure to an empty list — which here would read as *every configured
    machine is idle* and invent a CRIT for every busy, cordoned host.
    ``coord doctor`` (``coord/commands/status.py``) makes the same choice
    for the identical input, for the identical reason: a board we can't
    read tells us nothing about which hosts are idle, so we skip both
    checks rather than guess.
    """
    from coord.commands.release import _last_tick_cordoned_hosts  # noqa: PLC0415
    from coord.machine_pause import cordons as fetch_cordons  # noqa: PLC0415
    from coord.release_cordon import (  # noqa: PLC0415
        idle_overdue_cordons,
        uncordoned_behind_hosts,
    )
    from coord.state import build_board  # noqa: PLC0415

    try:
        live = fetch_cordons(now=now)
    except Exception as exc:  # noqa: BLE001 — see module docstring
        log.debug("notifier: cordon store unavailable (%s)", exc)
        live = {}

    try:
        board = build_board()
    except Exception as exc:  # noqa: BLE001 — fail CLOSED, see docstring above
        log.debug("notifier: board unavailable, skipping idle cordon checks (%s)", exc)
        return []

    machine_names = {m.name for m in getattr(config, "machines", ()) or () if m.name}
    busy_names = {
        str(getattr(a, "machine_name", "") or "")
        for a in getattr(board, "active", []) or []
        if str(getattr(a, "status", "")) in _ACTIVE_STATUSES
    }
    idle_names = machine_names - busy_names
    host_versions = _host_versions(fleet_health)

    out: list[HaltedDrive] = []

    try:
        overdue_idle = idle_overdue_cordons(
            live, now=now, idle_hosts=idle_names, host_versions=host_versions,
        )
    except Exception as exc:  # noqa: BLE001 — see module docstring
        log.debug("notifier: idle_overdue_cordons failed (%s)", exc)
        overdue_idle = ()
    for item in overdue_idle:
        out.append(
            HaltedDrive(
                repo=f"(release-cordon-idle:{item.machine})",
                issue=0,
                reason=item.message,
                urgent=True,
            )
        )

    try:
        confirmed_cordoned, confirmed_target = _last_tick_cordoned_hosts()
    except Exception as exc:  # noqa: BLE001 — see module docstring
        log.debug("notifier: propagation journal unavailable (%s)", exc)
        confirmed_cordoned, confirmed_target = [], None

    try:
        behind = uncordoned_behind_hosts(
            host_versions=host_versions,
            target_version=confirmed_target,
            cordons=live,
            idle_hosts=idle_names,
            now=now,
            confirmed_cordoned=confirmed_cordoned,
            confirmed_target_version=confirmed_target,
        )
    except Exception as exc:  # noqa: BLE001 — see module docstring
        log.debug("notifier: uncordoned_behind_hosts failed (%s)", exc)
        behind = ()
    for item in behind:
        out.append(
            HaltedDrive(
                repo=f"(release-cordon-behind:{item.machine})",
                issue=0,
                reason=item.message,
                urgent=True,
            )
        )

    return out


def fleet_crits(
    fleet_health: Mapping[str, Any] | None,
    *,
    busy_machines: set[str],
) -> list[FleetCrit]:
    """CRITs that invalidate in-flight work, on machines that have some.

    Two filters, both deliberate.  The check-id allowlists keep this from
    becoming a general health pager — `coord health` is that, and it is a
    terminal surface by design.  ``busy_machines`` keeps a CRIT on an idle
    box out of the channel entirely: nothing is in flight, so nothing is
    being invalidated, so nobody needs to be interrupted.

    Two shapes of CRIT, because fleet-health snapshots carry them in two
    different places: ``machine_health`` rows nest scope="machine"/
    "checkout" results under a per-row ``machine`` key, while scope="fleet"
    results (sustained CPU pinning among them) land flat in ``fleet_checks``
    with their own ``subject`` field standing in for the machine name.
    """
    if not fleet_health or not busy_machines:
        return []

    out: list[FleetCrit] = []

    rows = fleet_health.get("machine_health")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            machine = str(row.get("machine") or "")
            if machine not in busy_machines:
                continue
            for result in row.get("results") or []:
                if not isinstance(result, dict):
                    continue
                if str(result.get("severity") or "") != "crit":
                    continue
                check_id = str(result.get("check_id") or "")
                if check_id not in INVALIDATING_CHECK_IDS:
                    continue
                out.append(
                    FleetCrit(
                        machine=machine,
                        check_id=check_id,
                        detail=str(result.get("detail") or result.get("title") or check_id),
                    )
                )

    fleet_checks = fleet_health.get("fleet_checks")
    if isinstance(fleet_checks, list):
        for result in fleet_checks:
            if not isinstance(result, dict):
                continue
            if str(result.get("severity") or "") != "crit":
                continue
            check_id = str(result.get("check_id") or "")
            if check_id not in FLEET_SCOPE_INVALIDATING_CHECK_IDS:
                continue
            machine = str(result.get("subject") or "")
            if not machine or machine not in busy_machines:
                continue
            out.append(
                FleetCrit(
                    machine=machine,
                    check_id=check_id,
                    # `headroom` is the rendered, load-bearing field for a
                    # fleet check (`coord.health.models.CheckResult`) — it
                    # already carries the duration/percent the operator
                    # needs ("cpu >=85% for 6.0h (857/900 samples)"),
                    # unlike `detail`, which is a secondary elaboration.
                    detail=str(result.get("headroom") or result.get("detail") or check_id),
                )
            )

    return out


def collect(
    config: Any,
    *,
    now: float,
    notifier_state: NotifierState,
    agent_status: AgentStatusFn | None = None,
    fleet_health: Mapping[str, Any] | None = None,
) -> PipelineSnapshot:
    """Build the snapshot the predicate consumes."""
    labels = issue_label_index()
    probes = running_probes(
        config,
        now=now,
        notifier_state=notifier_state,
        labels_by_issue=labels,
        agent_status=agent_status,
    )
    busy = {p.machine for p in probes if p.machine}
    return PipelineSnapshot(
        now=now,
        probes=probes,
        parked=parked_gates(notifier_state=notifier_state, now=now),
        halted=halted_drives(notifier_state=notifier_state, now=now)
        + drain_overdue(now=now)
        + idle_release_cordon_crits(config, now=now, fleet_health=fleet_health),
        fleet_crits=fleet_crits(fleet_health, busy_machines=busy),
        web_base_url=getattr(getattr(config, "notifications", None), "web_base_url", None),
    )
