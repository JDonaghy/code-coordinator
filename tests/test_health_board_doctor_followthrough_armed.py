"""Unit tests for the `board_doctor_followthrough_armed` health check (#4339).

The motivating gap this file pins down: `coordinator.yml` opts a repo into
`board_doctor.followthrough`, the installed `coord-board-doctor.service`
is enabled and active (so `timer_active` reports green), but its
*effective* `ExecStart` (base unit plus any drop-in) still carries the
packaged `--dry-run` default — so follow-through never writes a thing,
and nothing before this check ever said so.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from coord.config import Config, HealthConfig
from coord.health.checks import board_doctor_followthrough_armed as bda
from coord.health.models import HealthContext, Severity
from coord.models import BoardDoctorRepoConfig, Repo

NOW = 1_800_000_000.0

# `systemctl --user show --property=ExecStart <unit>` output shapes.
_ARMED_SHOW = (
    "ExecStart={ path=/h/.coord-venv/bin/coord ; argv[]=/h/.coord-venv/bin/"
    "coord drive-queue sweep --config x ; ignore_errors=no }\n"
)
_DRY_RUN_SHOW = (
    "ExecStart={ path=/h/.coord-venv/bin/coord ; argv[]=/h/.coord-venv/bin/"
    "coord drive-queue sweep --dry-run --config x ; ignore_errors=no }\n"
)
_EMPTY_SHOW = "ExecStart=\n"


class _FakeProc:
    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = ""):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


def _runner(stdout: str = "", returncode: int = 0, stderr: str = ""):
    def run(argv, **kwargs):
        return _FakeProc(stdout=stdout, returncode=returncode, stderr=stderr)

    return run


def _raising_runner(exc: Exception):
    def run(argv, **kwargs):
        raise exc

    return run


def make_ctx(tmp_path: Path, *, config=None) -> HealthContext:
    return HealthContext(
        thresholds=HealthConfig(),
        home=tmp_path,
        coord_dir=tmp_path / ".coord",
        now=NOW,
        checkouts=(),
        config=config,
    )


def _config(*, opted_in: bool = True, fleet_wide: bool = True) -> Config:
    repo = Repo(
        name="quadraui", github="acme/quadraui",
        board_doctor=BoardDoctorRepoConfig(followthrough=opted_in),
    )
    cfg = Config(repos=[repo], machines=[])
    cfg.board_doctor.followthrough = fleet_wide
    return cfg


def _install(tmp_path: Path) -> None:
    """Drop in a (content-irrelevant) base unit file — the probe only
    checks this file's *presence* now; its text is never read for
    ``ExecStart`` any more, systemd's own merged view is."""
    installed_dir = tmp_path / ".config" / "systemd" / "user"
    installed_dir.mkdir(parents=True)
    (installed_dir / bda._UNIT_NAME).write_text("[Service]\nType=oneshot\n")


# ── _dry_run_in_exec_start — pure parsing ────────────────────────────────


def test_dry_run_flag_detected() -> None:
    assert bda._dry_run_in_exec_start(_DRY_RUN_SHOW.partition("=")[2]) is True


def test_armed_flag_detected() -> None:
    assert bda._dry_run_in_exec_start(_ARMED_SHOW.partition("=")[2]) is False


def test_empty_value_is_unreadable() -> None:
    assert bda._dry_run_in_exec_start("") is None
    assert bda._dry_run_in_exec_start("   ") is None


# ── _effective_exec_start — systemctl wiring ─────────────────────────────


def test_effective_exec_start_parses_show_output() -> None:
    value, error = bda._effective_exec_start(
        bda._UNIT_NAME, runner=_runner(stdout=_DRY_RUN_SHOW)
    )
    assert error is None
    assert "--dry-run" in value


def test_effective_exec_start_reports_error_on_nonzero_exit() -> None:
    value, error = bda._effective_exec_start(
        bda._UNIT_NAME, runner=_runner(stdout="", returncode=1, stderr="boom")
    )
    assert value is None
    assert error == "boom"


def test_effective_exec_start_reports_error_on_missing_systemctl() -> None:
    value, error = bda._effective_exec_start(
        bda._UNIT_NAME, runner=_raising_runner(FileNotFoundError("no systemctl"))
    )
    assert value is None
    assert error is not None


def test_effective_exec_start_reports_error_on_timeout() -> None:
    value, error = bda._effective_exec_start(
        bda._UNIT_NAME,
        runner=_raising_runner(subprocess.TimeoutExpired(cmd="systemctl", timeout=5)),
    )
    assert value is None
    assert error is not None


# ── probe_board_doctor_followthrough_armed — wiring ──────────────────────


def _probe(ctx: HealthContext, *, runner, monkeypatch) -> object:
    orig = bda._effective_exec_start
    monkeypatch.setattr(
        bda, "_effective_exec_start", lambda unit, **kw: orig(unit, runner=runner)
    )
    return bda.probe_board_doctor_followthrough_armed(ctx)


def test_no_config_loaded_is_ok(tmp_path) -> None:
    result = bda.probe_board_doctor_followthrough_armed(make_ctx(tmp_path))
    assert result.severity is Severity.OK
    assert "no coordinator.yml" in result.headroom


def test_no_repo_opted_in_is_ok_even_with_dry_run_unit(tmp_path, monkeypatch) -> None:
    _install(tmp_path)
    ctx = make_ctx(tmp_path, config=_config(opted_in=False))
    result = _probe(ctx, monkeypatch=monkeypatch, runner=_runner(stdout=_DRY_RUN_SHOW))
    assert result.severity is Severity.OK
    assert "no repo has board_doctor.followthrough enabled" in result.headroom


def test_fleet_wide_switch_off_is_ok_even_with_dry_run_unit(tmp_path, monkeypatch) -> None:
    _install(tmp_path)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True, fleet_wide=False))
    result = _probe(ctx, monkeypatch=monkeypatch, runner=_runner(stdout=_DRY_RUN_SHOW))
    assert result.severity is Severity.OK


def test_unit_not_installed_is_ok_on_non_daemon_host(tmp_path) -> None:
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = bda.probe_board_doctor_followthrough_armed(ctx)
    assert result.severity is Severity.OK
    assert "is not installed" in result.headroom
    assert result.values["is_daemon_host"] is False


def test_unit_not_installed_is_warn_on_daemon_host(tmp_path) -> None:
    coord_dir = tmp_path / ".coord"
    coord_dir.mkdir()
    (coord_dir / "coord.db").write_text("")
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = bda.probe_board_doctor_followthrough_armed(ctx)
    assert result.severity is Severity.WARN
    assert "board daemon host" in result.headroom
    assert result.values["is_daemon_host"] is True


def test_opted_in_repo_with_dry_run_unit_is_crit(tmp_path, monkeypatch) -> None:
    """The #4339 repro: followthrough opted in, unit installed, still
    `--dry-run` in its *effective* ExecStart — this is the case that
    silently never fires."""
    _install(tmp_path)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = _probe(ctx, monkeypatch=monkeypatch, runner=_runner(stdout=_DRY_RUN_SHOW))
    assert result.severity is Severity.CRIT
    assert "--dry-run" in result.headroom
    assert "quadraui" in result.headroom
    assert "systemctl --user edit" in result.detail
    assert result.values["followthrough_repos"] == ["quadraui"]
    assert result.values["exec_start_dry_run"] is True


def test_opted_in_repo_with_dry_run_in_base_but_drop_in_resets_it_is_ok(tmp_path, monkeypatch) -> None:
    """A drop-in's `ExecStart=` reset (systemd semantics: a blank
    `ExecStart=` clears the list before the next one appends) must be
    honoured — this is exactly the case a raw read of the base file
    cannot see, and the reason this probe queries systemd instead."""
    _install(tmp_path)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = _probe(ctx, monkeypatch=monkeypatch, runner=_runner(stdout=_ARMED_SHOW))
    assert result.severity is Severity.OK
    assert "armed" in result.headroom
    assert result.values["exec_start_dry_run"] is False


def test_opted_in_repo_with_armed_unit_is_ok(tmp_path, monkeypatch) -> None:
    _install(tmp_path)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = _probe(ctx, monkeypatch=monkeypatch, runner=_runner(stdout=_ARMED_SHOW))
    assert result.severity is Severity.OK
    assert "armed" in result.headroom
    assert result.values["exec_start_dry_run"] is False


def test_empty_effective_exec_start_is_unknown(tmp_path, monkeypatch) -> None:
    _install(tmp_path)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = _probe(ctx, monkeypatch=monkeypatch, runner=_runner(stdout=_EMPTY_SHOW))
    assert result.severity is Severity.UNKNOWN


def test_systemctl_failure_is_unknown(tmp_path, monkeypatch) -> None:
    _install(tmp_path)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = _probe(ctx, monkeypatch=monkeypatch, runner=_runner(stdout="", returncode=1, stderr="boom"))
    assert result.severity is Severity.UNKNOWN
    assert result.error == "boom"
