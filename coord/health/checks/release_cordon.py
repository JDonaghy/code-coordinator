"""Machine-scope: is THIS host cordoned, idle, and past its drain deadline? (#2595)

`coord release propagate` cordons a host to make a rollable window (#2101),
and escalates loudly when a cordon outlives ``--drain-deadline`` (#2136) —
but "loudly" means a stderr line from a ``Type=oneshot`` timer, which goes
to the journal and nowhere an operator routinely looks. #2595's incident:
``precision`` sat cordoned and 22 releases behind, idle and reachable the
whole time, found only because someone happened to read the journal by
hand.

This check answers the sharpest form of that question directly, on the
machine it runs on: is the cordon here genuinely stuck? A cordoned host
with active work is "draining" — normal, temporary, no different from any
other in-progress roll. A cordoned host with **zero** active assignments
has nothing left to drain; if it is still cordoned past the deadline, it is
not in progress, it is a whole machine quietly pulled from the fleet.

Deliberately self-contained (the registry's own acceptance bar: adding a
check should touch exactly one file). It does its own I/O — the cordon
store and the board, both already daemon-aware and fail-soft
(:func:`coord.machine_pause.cordons`, :func:`coord.board_service.read_board`)
— rather than waiting on a fact the daemon's fleet-health tick would have to
be taught to gather first. ``cost="network"`` so ``--no-network``/timer
runs can skip it exactly like the other network-costed checks.

This check runs inside ``coord agent``'s ``/health`` route, i.e. on every
worker machine's own agent process — most of which are thin clients per
``docs/AGENT_OPERATIONS.md``'s ``board_service = "http://<daemon-host>:7435"``
per-machine config. ``coord.state.build_board()`` reconstructs the LOCAL,
non-canonical SQLite board on such a host and only warns (does not raise) on
the thin-client guard, so a genuinely busy thin client could silently read
back ``is_busy=False`` and fire a false CRIT. ``coord.board_service.read_board()``
is the fix: it GETs the daemon's canonical board when ``board_service`` is
configured and only falls back to the local DB otherwise — the same routing
``coord doctor`` uses for this identical idleness question (#2595 review).

The actual "cordoned + idle + overdue" decision is
:func:`coord.release_cordon.idle_overdue_cordons` — the SAME pure function
`coord status` and `coord doctor` call, so the wording and the threshold
can never drift apart between this check and those two surfaces.

#4417: THIS CHECK'S OWN CRIT NEVER REACHED A PHONE, AND NEITHER DOES THE
SIBLING #4392 CONDITION FROM HERE
--------------------------------------------------------------------------
This module stops at *producing* the CRIT above; it does not get it to
``coord.notifier`` on its own. ``coord.notifier.collect.fleet_crits`` is
the one path a machine-scope health CRIT can ride to the phone-push
pipeline, and it unconditionally requires the affected machine to be BUSY
(see that function's own docstring) — exactly backwards for a condition
that, by construction, is only ever true on an IDLE host. So
``coord.notifier.collect`` now computes both this condition and #4392's
mirror case (:func:`coord.release_cordon.uncordoned_behind_hosts`)
directly from live state instead, the same way it already does for the
sibling drain-deadline condition (:func:`~coord.notifier.collect.
drain_overdue`) — see :mod:`coord.release_cordon`'s own #4417 docstring
section for why, and :func:`~coord.notifier.collect.idle_release_cordon_crits`
for the implementation.

This module deliberately does NOT also grow a machine-scope probe for the
#4392 condition itself (``uncordoned_behind_hosts``'s own confirmed-cordoned
list, read via :func:`coord.commands.release._last_tick_cordoned_hosts`).
That function reads a propagation-journal file that is local to whichever
single host actually runs `coord release propagate` — a fact about the
FLEET's cordon decisions, not about the machine a `/health` probe happens
to be running on. A probe here could only ever answer "was *this* host
named by the last tick" when *this* host is itself the one with the
journal; on every other machine (almost always including whichever host
the condition actually describes) it would silently see no journal, by
construction never fire, and look identical to a check that is OK — the
unreachable-failing-verdict shape a per-machine probe must not have for a
question that is fleet-wide by nature. `coord doctor` and the notifier
both already read that journal from the one place it is trustworthy
(centrally, on the host running the collector); duplicating that into a
probe that can only ever be right about its own host would be a second,
narrower implementation of the same question, not a fix for the gap.
"""

from __future__ import annotations

import socket

from coord.health.models import CheckResult, HealthContext, Severity
from coord.health.registry import COST_NETWORK, check


def _this_machine_name(config: object) -> str | None:
    """The ``coordinator.yml`` machine entry for the host this runs on.

    Same hostname-matching rule :func:`coord.health.context.local_checkouts`
    uses: a machine whose ``name`` or ``host`` matches this box's short
    hostname. ``None`` when there is no config, or no match — a
    config-free agent (#1801) or a hostname that doesn't appear in
    ``coordinator.yml`` simply has nothing this check can say.
    """
    if config is None:
        return None
    try:
        local = socket.gethostname().split(".")[0]
    except OSError:  # pragma: no cover — gethostname basically cannot fail
        return None
    for machine in getattr(config, "machines", ()) or ():
        name = getattr(machine, "name", "")
        host = getattr(machine, "host", "")
        if name == local or (host and host.split(".")[0] == local):
            return name
    return None


@check(
    id="release_cordon_idle",
    scope="machine",
    title="cordoned but idle",
    cost=COST_NETWORK,
    order=30,
    description=(
        "A release cordon that has outlived its drain deadline on a host "
        "with zero active assignments — nothing left to drain, taking no "
        "new work, and invisible on every surface that only shows plain "
        "`online • idle` (#2595)."
    ),
)
def probe_release_cordon_idle(ctx: HealthContext) -> CheckResult | None:
    machine_name = _this_machine_name(ctx.config)
    if machine_name is None:
        return None

    from coord.machine_pause import cordons as fetch_cordons  # noqa: PLC0415
    from coord.release_cordon import (  # noqa: PLC0415
        DEFAULT_DRAIN_DEADLINE_SECONDS,
        idle_overdue_cordons,
    )

    deadline = (
        getattr(ctx.thresholds, "release_cordon_drain_deadline_secs", None)
        or DEFAULT_DRAIN_DEADLINE_SECONDS
    )

    try:
        live = fetch_cordons(now=ctx.now)
    except Exception as exc:  # noqa: BLE001 — a probe must never raise
        return CheckResult(
            check_id="release_cordon_idle",
            scope="machine",
            severity=Severity.UNKNOWN,
            headroom=f"could not read the cordon store: {exc}",
        )

    cordon = live.get(machine_name)
    if cordon is None:
        return CheckResult(
            check_id="release_cordon_idle",
            scope="machine",
            severity=Severity.OK,
            headroom="not cordoned",
        )

    # #2595 review: NOT `Board.idle_machines()` — that filters
    # `Board.machines`, which reflects machine registration/dispatch
    # history rather than `coordinator.yml`, so a host `read_board()` has
    # no row for would read as neither idle nor busy instead of idle. The
    # only fact that actually matters here is "does THIS host have a
    # `running` board row right now" — `Board.active` is authoritative for
    # that regardless of what `Board.machines` contains.
    #
    # NOT `coord.state.build_board()` — this check runs inside `coord
    # agent`'s /health route, i.e. on every worker machine's own process,
    # most of which are thin clients (see module docstring). A direct local
    # read would reconstruct the non-canonical local SQLite board and could
    # read a genuinely busy thin client as idle, firing a false CRIT.
    # `board_service.read_board()` GETs the daemon's canonical board when
    # `board_service` is configured and only falls back to the local DB
    # otherwise — the same routing `coord doctor` uses for this identical
    # question.
    try:
        from coord.board_service import read_board  # noqa: PLC0415

        is_busy = any(
            a.machine_name == machine_name and a.status == "running"
            for a in read_board().active
        )
    except Exception as exc:  # noqa: BLE001 — a probe must never raise
        return CheckResult(
            check_id="release_cordon_idle",
            scope="machine",
            severity=Severity.UNKNOWN,
            headroom=f"cordoned ({cordon.describe()}) — could not read the "
            f"board to tell whether it is idle: {exc}",
        )
    idle_names = set() if is_busy else {machine_name}

    found = idle_overdue_cordons(
        {machine_name: cordon}, now=ctx.now, idle_hosts=idle_names, deadline=deadline,
    )
    if found:
        overdue = found[0]
        return CheckResult(
            check_id="release_cordon_idle",
            scope="machine",
            severity=Severity.CRIT,
            headroom=f"cordoned and IDLE for {overdue.waited_seconds / 60.0:.0f}m "
            f"(deadline {deadline / 60.0:.0f}m) — taking no work",
            detail=overdue.message,
            threshold=f"crit when idle and cordoned past {deadline / 60.0:.0f}m",
            values=overdue.to_dict(),
        )

    if machine_name not in idle_names:
        return CheckResult(
            check_id="release_cordon_idle",
            scope="machine",
            severity=Severity.OK,
            headroom=f"cordoned, draining ({cordon.age(ctx.now) / 60.0:.0f}m) — has "
            "active work",
        )

    return CheckResult(
        check_id="release_cordon_idle",
        scope="machine",
        severity=Severity.OK,
        headroom=f"cordoned, idle, within deadline "
        f"({cordon.age(ctx.now) / 60.0:.0f}m/{deadline / 60.0:.0f}m)",
    )
