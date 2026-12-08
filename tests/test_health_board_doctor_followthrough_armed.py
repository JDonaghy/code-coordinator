"""Unit tests for the `board_doctor_followthrough_armed` health check (#4339).

The motivating gap this file pins down: `coordinator.yml` opts a repo into
`board_doctor.followthrough`, the installed `coord-board-doctor.service`
is enabled and active (so `timer_active` reports green), but its
`ExecStart` still carries the packaged `--dry-run` default — so
follow-through never writes a thing, and nothing before this check ever
said so.
"""

from __future__ import annotations

from pathlib import Path

from coord.config import Config, HealthConfig
from coord.health.checks import board_doctor_followthrough_armed as bda
from coord.health.models import HealthContext, Severity
from coord.models import BoardDoctorRepoConfig, Repo

NOW = 1_800_000_000.0

_ARMED_SERVICE = (
    "[Service]\n"
    "ExecStart=%h/.coord-venv/bin/coord drive-queue sweep "
    "--config %h/.coord/coordinator.yml\n"
)

_DRY_RUN_SERVICE = (
    "[Service]\n"
    "ExecStart=%h/.coord-venv/bin/coord drive-queue sweep --dry-run "
    "--config %h/.coord/coordinator.yml\n"
)

_NO_EXEC_START_SERVICE = "[Service]\nType=oneshot\n"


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


def _install(tmp_path: Path, text: str) -> None:
    installed_dir = tmp_path / ".config" / "systemd" / "user"
    installed_dir.mkdir(parents=True)
    (installed_dir / bda._UNIT_NAME).write_text(text)


# ── _exec_start_has_dry_run — pure parsing ───────────────────────────────


def test_exec_start_with_dry_run_flag_detected() -> None:
    assert bda._exec_start_has_dry_run(_DRY_RUN_SERVICE) is True


def test_exec_start_without_dry_run_flag_detected() -> None:
    assert bda._exec_start_has_dry_run(_ARMED_SERVICE) is False


def test_no_exec_start_line_is_unreadable() -> None:
    assert bda._exec_start_has_dry_run(_NO_EXEC_START_SERVICE) is None


# ── probe_board_doctor_followthrough_armed — wiring ──────────────────────


def test_no_config_loaded_is_ok(tmp_path) -> None:
    result = bda.probe_board_doctor_followthrough_armed(make_ctx(tmp_path))
    assert result.severity is Severity.OK
    assert "no coordinator.yml" in result.headroom


def test_no_repo_opted_in_is_ok_even_with_dry_run_unit(tmp_path) -> None:
    _install(tmp_path, _DRY_RUN_SERVICE)
    ctx = make_ctx(tmp_path, config=_config(opted_in=False))
    result = bda.probe_board_doctor_followthrough_armed(ctx)
    assert result.severity is Severity.OK
    assert "no repo has board_doctor.followthrough enabled" in result.headroom


def test_fleet_wide_switch_off_is_ok_even_with_dry_run_unit(tmp_path) -> None:
    _install(tmp_path, _DRY_RUN_SERVICE)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True, fleet_wide=False))
    result = bda.probe_board_doctor_followthrough_armed(ctx)
    assert result.severity is Severity.OK


def test_unit_not_installed_is_ok(tmp_path) -> None:
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = bda.probe_board_doctor_followthrough_armed(ctx)
    assert result.severity is Severity.OK
    assert "is not installed" in result.headroom


def test_opted_in_repo_with_dry_run_unit_is_crit(tmp_path) -> None:
    """The #4339 repro: followthrough opted in, unit installed, still
    `--dry-run` — this is the case that silently never fires."""
    _install(tmp_path, _DRY_RUN_SERVICE)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = bda.probe_board_doctor_followthrough_armed(ctx)
    assert result.severity is Severity.CRIT
    assert "--dry-run" in result.headroom
    assert "quadraui" in result.headroom
    assert "daemon-reload" in result.detail
    assert result.values["followthrough_repos"] == ["quadraui"]
    assert result.values["exec_start_dry_run"] is True


def test_opted_in_repo_with_armed_unit_is_ok(tmp_path) -> None:
    _install(tmp_path, _ARMED_SERVICE)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = bda.probe_board_doctor_followthrough_armed(ctx)
    assert result.severity is Severity.OK
    assert "armed" in result.headroom
    assert result.values["exec_start_dry_run"] is False


def test_installed_unit_with_no_exec_start_is_unknown(tmp_path) -> None:
    _install(tmp_path, _NO_EXEC_START_SERVICE)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))
    result = bda.probe_board_doctor_followthrough_armed(ctx)
    assert result.severity is Severity.UNKNOWN


def test_unreadable_unit_file_is_unknown(tmp_path, monkeypatch) -> None:
    _install(tmp_path, _DRY_RUN_SERVICE)
    ctx = make_ctx(tmp_path, config=_config(opted_in=True))

    real_read_text = Path.read_text

    def _boom(self, *a, **kw):
        if self.name == bda._UNIT_NAME:
            raise OSError("permission denied")
        return real_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", _boom)
    result = bda.probe_board_doctor_followthrough_armed(ctx)
    assert result.severity is Severity.UNKNOWN
    assert result.error is not None
