"""Is coord-board-doctor's scheduled sweep actually armed to write? (#4339)

`board_doctor.followthrough`'s only automated trigger is `coord drive-queue
sweep`, which is itself only ever invoked on a schedule by
`deploy/coord-board-doctor.service` (paired with `.timer`). That service
ships DRY-RUN BY DEFAULT — #3758's deliberate safety requirement for the
investigate/mechanical tiers it also drives: the packaged `ExecStart`
passes `--dry-run`, and arming real dispatch requires an operator to edit
the *installed* copy by hand, after enabling the timer, to drop that flag.
No doc or check ever named that step.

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

This probe closes that: it reads the INSTALLED `coord-board-doctor.service`
(not the packaged reference `unit_drift` diffs against — the installed
copy is the one systemd actually runs) and flags CRIT, not merely a
passive note, when its `ExecStart` still carries `--dry-run` while at
least one repo has genuinely opted into follow-through
(`coord.board_doctor_followthrough.followthrough_enabled` — #2096's "one
question, one answer", never a second gate re-derived here). Absence of
the unit, or `--dry-run` with no repo opted in, both read as OK: this
probe has no opinion on topology, and an operator who simply has not
opted any repo in yet is not a fault.
"""

from __future__ import annotations

import re

from coord.board_doctor_followthrough import followthrough_enabled
from coord.health.checks.unit_drift import resolve_systemd_user_dir
from coord.health.models import CheckResult, HealthContext, Severity
from coord.health.registry import check

_UNIT_NAME = "coord-board-doctor.service"

_EXEC_START_RE = re.compile(r"^ExecStart\s*=\s*(.*)$", re.MULTILINE)

_DRY_RUN_FLAG = "--dry-run"


def _exec_start_has_dry_run(text: str) -> bool | None:
    """``True``/``False`` once an ``ExecStart=`` line is found, else
    ``None`` when the unit carries no such line at all (unreadable)."""
    match = _EXEC_START_RE.search(text)
    if match is None:
        return None
    return _DRY_RUN_FLAG in match.group(1)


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
    order=46,
    description=(
        "The installed coord-board-doctor.service's ExecStart does not "
        "still carry --dry-run while a repo has opted into "
        "board_doctor.followthrough (#4339) — a unit that is enabled and "
        "active (timer_active's own green) but still dry-run-only never "
        "writes a follow-up or closes a merged-partial issue, no matter "
        "how long it keeps firing."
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
        return CheckResult(
            check_id="board_doctor_followthrough_armed",
            scope="machine",
            severity=Severity.OK,
            headroom=f"{_UNIT_NAME} is not installed on this machine",
            values={"followthrough_repos": armed_repos},
        )

    try:
        text = unit_path.read_text()
    except OSError as exc:
        return CheckResult(
            check_id="board_doctor_followthrough_armed",
            scope="machine",
            severity=Severity.UNKNOWN,
            headroom="could not read the installed unit",
            error=str(exc),
            values={"followthrough_repos": armed_repos},
        )

    dry_run = _exec_start_has_dry_run(text)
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
            headroom=f"{_UNIT_NAME} has no ExecStart= line — could not verify",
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
                f"edit ~/.config/systemd/user/{_UNIT_NAME} to drop "
                "--dry-run from ExecStart, then "
                "'systemctl --user daemon-reload'"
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
