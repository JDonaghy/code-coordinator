"""Is coord-board-doctor's scheduled sweep actually armed to write? (#4339)

`board_doctor.followthrough`'s only automated trigger is `coord drive-queue
sweep`, which is itself only ever invoked on a schedule by
`deploy/coord-board-doctor.service` (paired with `.timer`). That service
ships DRY-RUN BY DEFAULT — #3758's deliberate safety requirement for the
investigate/mechanical tiers it also drives: the packaged `ExecStart`
passes `--dry-run`, and arming real dispatch requires an operator to drop
that flag. No doc or check ever named that step.

`timer_active` (#2082) only answers "is this unit enabled and active" — it
reports green for a `--dry-run` install exactly as readily as an armed one,
because enablement and `ExecStart` content are orthogonal to this specific
flag. That blind spot is how a repo can opt into
`board_doctor.followthrough: true` in `coordinator.yml` while the only
thing that could ever act on it keeps computing a disposition — and even
dispatching a real (read-only) plan leg every sweep — but, since
`run_followthrough`'s own `_finish` only calls `record()` `if not
dry_run`, never writes a follow-up, never closes the parent, and leaves no
audit-log trace distinguishing "swept, found nothing to do" from "never
swept at all".

This probe closes that gap by asking systemd for the *effective*
`ExecStart`, not by reading the installed unit file's own text. Editing
the installed base unit by hand does not last: `coord.deploy_units.
install_units` rewrites any installed unit that differs from the packaged
copy on the next propagation, and the packaged copy
(`deploy/coord-board-doctor.service`) still carries `--dry-run`, so a hand
edit to the base file is clobbered right back. The durable way to arm the
unit is a drop-in (`coord-board-doctor.service.d/*.conf`, e.g. via
`systemctl --user edit coord-board-doctor.service`), which `install_units`
never touches — but a plain read of the base file's `ExecStart=` line
cannot see a drop-in's override at all. `systemctl --user show -p
ExecStart` resolves base-plus-drop-ins exactly the way systemd itself
does (a blank `ExecStart=` in a drop-in resets the list before the next
`ExecStart=` appends) and is the only source that matches what actually
runs.

CRIT, not merely a passive note, fires when that effective `ExecStart`
still carries `--dry-run` while at least one repo has genuinely opted
into follow-through (`coord.board_doctor_followthrough.
followthrough_enabled` — #2096's "one question, one answer", never a
second gate re-derived here). Absence of the unit, or `--dry-run` with no
repo opted in, both read as OK: this probe has no opinion on topology, and
an operator who simply has not opted any repo in yet is not a fault.
"""

from __future__ import annotations

import subprocess

from coord.board_doctor_followthrough import followthrough_enabled
from coord.health.checks.unit_drift import resolve_systemd_user_dir
from coord.health.models import CheckResult, HealthContext, Severity
from coord.health.registry import check

_UNIT_NAME = "coord-board-doctor.service"

_DRY_RUN_FLAG = "--dry-run"

# systemctl is fast, but a wedged call must not eat the whole health-tick
# budget — same rationale/value as timer_active._SYSTEMCTL_TIMEOUT.
_SYSTEMCTL_TIMEOUT = 5.0


def _effective_exec_start(
    unit: str, *, runner=None, timeout: float = _SYSTEMCTL_TIMEOUT
) -> tuple[str | None, str | None]:
    """The ``ExecStart=`` value systemd will actually run for *unit*,
    merging the installed base file with any drop-in the way systemd
    itself does.

    Returns ``(value, error)``. *value* is the raw property text
    (``systemctl show`` prints something like ``{ path=... ; argv[]=...
    }`` for a resolved command, or an empty string when the unit has no
    ``ExecStart`` systemd can report — e.g. the unit does not exist).
    *error* is set only when the call itself could not be trusted (no
    systemd on this host, timeout, nonzero exit), mirroring
    ``timer_active._timer_states``'s "no data vs. crash" split; *runner*
    is injectable for tests the same way.
    """
    argv = ["systemctl", "--user", "show", "--property=ExecStart", unit]
    run = runner or subprocess.run
    try:
        proc = run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if proc.returncode != 0:
        return None, (proc.stderr or f"systemctl exited {proc.returncode}").strip()
    _key, sep, value = proc.stdout.strip().partition("=")
    if not sep:
        return None, "systemctl returned no ExecStart= property"
    return value, None


def _dry_run_in_exec_start(value: str) -> bool | None:
    """``True``/``False`` once *value* carries an actual command, else
    ``None`` when it is empty (systemd reports no command at all —
    e.g. the unit is not loaded)."""
    if not value.strip():
        return None
    return _DRY_RUN_FLAG in value


def _followthrough_repos(config: object) -> list[str]:
    """Every repo name with follow-through genuinely armed.

    Reuses :func:`followthrough_enabled` outright (#2096) rather than
    re-deriving its fleet-wide-switch-plus-per-repo-opt-in gate here.
    """
    return sorted(
        r.name for r in config.repos if followthrough_enabled(r.name, config)
    )


@check(
    id="board_doctor_followthrough_armed",
    scope="machine",
    title="board-doctor followthrough armed",
    order=53,
    description=(
        "coord-board-doctor.service's effective (base-plus-drop-ins) "
        "ExecStart does not still carry --dry-run while a repo has opted "
        "into board_doctor.followthrough (#4339) — a unit that is enabled "
        "and active (timer_active's own green) but still dry-run-only "
        "never writes a follow-up or closes a merged-partial issue, no "
        "matter how long it keeps firing."
    ),
)
def probe_board_doctor_followthrough_armed(ctx: HealthContext) -> CheckResult:
    if ctx.config is None:
        return CheckResult(
            check_id="board_doctor_followthrough_armed",
            scope="machine",
            severity=Severity.OK,
            headroom="no coordinator.yml loaded",
        )

    armed_repos = _followthrough_repos(ctx.config)
    if not armed_repos:
        return CheckResult(
            check_id="board_doctor_followthrough_armed",
            scope="machine",
            severity=Severity.OK,
            headroom="no repo has board_doctor.followthrough enabled",
            values={"followthrough_repos": []},
        )

    installed_dir = resolve_systemd_user_dir(ctx)
    unit_path = installed_dir / _UNIT_NAME
    if not unit_path.exists():
        # #2096's own daemon-host signal: a thin client can't tell which
        # host owns the sweep, so absence there is not a fault. But on the
        # box that actually owns ~/.coord/coord.db, a missing unit is just
        # as fatal to follow-through as a dry-run one.
        is_daemon_host = (ctx.coord_dir / "coord.db").exists()
        return CheckResult(
            check_id="board_doctor_followthrough_armed",
            scope="machine",
            severity=Severity.WARN if is_daemon_host else Severity.OK,
            headroom=(
                f"{_UNIT_NAME} is not installed on this machine"
                + (
                    " — this is the board daemon host, so follow-through "
                    "never fires"
                    if is_daemon_host
                    else ""
                )
            ),
            values={"followthrough_repos": armed_repos, "is_daemon_host": is_daemon_host},
        )

    exec_start, error = _effective_exec_start(_UNIT_NAME)
    if error is not None:
        return CheckResult(
            check_id="board_doctor_followthrough_armed",
            scope="machine",
            severity=Severity.UNKNOWN,
            headroom="could not query the unit's effective ExecStart",
            error=error,
            values={"followthrough_repos": armed_repos},
        )

    dry_run = _dry_run_in_exec_start(exec_start)
    values = {
        "followthrough_repos": armed_repos,
        "unit": _UNIT_NAME,
        "exec_start_dry_run": dry_run,
    }
    if dry_run is None:
        return CheckResult(
            check_id="board_doctor_followthrough_armed",
            scope="machine",
            severity=Severity.UNKNOWN,
            headroom=f"{_UNIT_NAME} reports no effective ExecStart — could not verify",
            values=values,
        )
    if dry_run:
        repo_list = ", ".join(armed_repos)
        return CheckResult(
            check_id="board_doctor_followthrough_armed",
            scope="machine",
            severity=Severity.CRIT,
            headroom=(
                f"{_UNIT_NAME} ExecStart still passes --dry-run while "
                f"{len(armed_repos)} repo(s) ({repo_list}) have "
                "board_doctor.followthrough enabled — merged-partial rows "
                "will classify (and even dispatch a read-only plan leg) "
                "but never file a follow-up or close the parent"
            ),
            detail=(
                f"'systemctl --user edit {_UNIT_NAME}' and add an ExecStart= "
                "override dropping --dry-run (a drop-in survives the next "
                f"release propagation; hand-editing {unit_path} does not — "
                "install_units rewrites it back to the packaged --dry-run "
                "default), then 'systemctl --user daemon-reload'"
            ),
            threshold=(
                "crit when a followthrough-opted-in repo's sweep unit is "
                "still dry-run-only"
            ),
            values=values,
        )
    return CheckResult(
        check_id="board_doctor_followthrough_armed",
        scope="machine",
        severity=Severity.OK,
        headroom=f"{_UNIT_NAME} is armed (no --dry-run) for {len(armed_repos)} repo(s)",
        values=values,
    )
