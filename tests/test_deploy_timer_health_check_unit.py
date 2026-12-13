"""Regression guard: `deploy/coord-timer-health-check.service` must load the
SAME ntfy env file `coord-failure-notify.service` does (#4423).

`fleet_watchdog.py`'s `page_coord_failure_notify` runs
`coord-failure-notify.sh` directly (not via `coord-failure-notify.service`),
copying this unit's own process environment into that subprocess. Without
`EnvironmentFile=` here, `COORD_FAILURE_NTFY_URL`/`_TOPIC`/`_TOKEN` are never
set, the script's own `[ -n "${COORD_FAILURE_NTFY_URL:-}" ]` guard fails
closed, and the direct page never reaches ntfy — the phone only ever gets
the generic `OnFailure=` backstop message. See
`deploy/coord-failure-notify.service`'s own `EnvironmentFile=` line, which
this must mirror.
"""

from __future__ import annotations

import configparser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
UNIT_PATH = REPO_ROOT / "deploy" / "coord-timer-health-check.service"
PACKAGED_UNIT_PATH = REPO_ROOT / "coord" / "deploy" / "coord-timer-health-check.service"


def _parse_unit(path: Path) -> configparser.RawConfigParser:
    cp = configparser.RawConfigParser(strict=False)
    cp.read(path)
    return cp


def test_unit_exists() -> None:
    assert UNIT_PATH.exists(), "deploy/coord-timer-health-check.service is missing"


def test_loads_the_same_ntfy_env_file_as_coord_failure_notify() -> None:
    unit = _parse_unit(UNIT_PATH)
    assert unit.has_option("Service", "EnvironmentFile"), (
        "without EnvironmentFile=, page_coord_failure_notify's direct "
        "coord-failure-notify.sh invocation never sees "
        "COORD_FAILURE_NTFY_URL/_TOPIC/_TOKEN and the ntfy push silently "
        "no-ops"
    )
    value = unit.get("Service", "EnvironmentFile")
    assert value == "-%h/.config/coord/failure-notify.env", (
        f"EnvironmentFile={value!r} must match coord-failure-notify.service's "
        "own env file, '-' prefixed so a missing file is non-fatal"
    )


def test_packaged_copy_matches() -> None:
    assert PACKAGED_UNIT_PATH.exists(), (
        "coord/deploy/coord-timer-health-check.service is missing"
    )
    assert PACKAGED_UNIT_PATH.read_bytes() == UNIT_PATH.read_bytes()
