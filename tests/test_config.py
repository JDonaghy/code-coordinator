"""Tests for coord.config — YAML loading and validation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from coord import config as coord_config
from coord.config import (
    ConfigError,
    PipelineConfig,
    ProviderDef,
    ProvidersConfig,
    SmokeRule,
    StoreConfig,
    _parse_board_doctor,
    _parse_board_doctor_repo_config,
    _parse_concurrency,
    _parse_merge,
    _parse_store,
    is_native_visible,
    load,
    native_execution_capability,
    resolve_local_machine,
)
from coord.uat_checks import HeaderAssertion

# Captured at import time — before `tests/conftest.py`'s autouse
# `_no_real_tailscale_probe` stub replaces the module attribute — so
# `TestTailscaleSelfDnsName` below can put the real probe back.
_REAL_TAILSCALE_SELF_DNS = coord_config._tailscale_self_dns_name


def test_load_valid_config(valid_config_path: Path) -> None:
    cfg = load(valid_config_path)
    assert [r.name for r in cfg.repos] == ["api", "shared"]
    assert cfg.repo("api").depends_on == ["shared"]
    assert cfg.repo("api").default_branch == "main"
    assert [m.name for m in cfg.machines] == ["laptop", "server"]
    assert cfg.machines[0].repos == ["api", "shared"]


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load(tmp_path / "missing.yml")


def test_empty_file(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text("")
    with pytest.raises(ConfigError, match="empty"):
        load(p)


def test_invalid_yaml(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text("repos: [\n  - name: api\n")  # unterminated
    with pytest.raises(ConfigError, match="Invalid YAML"):
        load(p)


def test_missing_repos(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text("machines: []\n")
    with pytest.raises(ConfigError, match="repos"):
        load(p)


def test_missing_machines(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text("repos:\n  - name: a\n    github: acme/a\n")
    with pytest.raises(ConfigError, match="machines"):
        load(p)


def test_repo_missing_github(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="github"):
        load(p)


def test_repo_bad_github_format(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: not-a-slug\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="owner/repo"):
        load(p)


def test_duplicate_repo(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "  - name: api\n    github: b/b\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="duplicate repo"):
        load(p)


def test_machine_references_unknown_repo(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [ghost]\n"
    )
    with pytest.raises(ConfigError, match="unknown repos"):
        load(p)


def test_machine_max_workers_parsed(tmp_path: Path) -> None:
    """#1417: machines[].max_workers overrides the fleet-wide
    concurrency.max_workers for capacity checks (e.g. `coord retry`)."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: tiny\n    host: h\n    repos: [api]\n    max_workers: 2\n"
        "  - name: big\n    host: h2\n    repos: [api]\n"
    )
    cfg = load(p)
    by_name = {m.name: m for m in cfg.machines}
    assert by_name["tiny"].max_workers == 2
    # Unset stays None — callers fall back to concurrency.max_workers.
    assert by_name["big"].max_workers is None


def test_machine_max_workers_rejects_non_integer(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n    max_workers: \"lots\"\n"
    )
    with pytest.raises(ConfigError, match="max_workers must be an integer"):
        load(p)


def test_machine_max_workers_rejects_zero_or_negative(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n    max_workers: 0\n"
    )
    with pytest.raises(ConfigError, match="max_workers must be at least 1"):
        load(p)


# ── #3340: per-machine /health reachability-probe timeout floor ────────────


def test_machine_health_timeout_parsed(tmp_path: Path) -> None:
    """#3340: machines[].health_timeout raises the effective
    `network.check_machine` budget for one machine (e.g. a macOS agent whose
    cold /health outruns DEFAULT_TIMEOUT) without touching every other
    machine's default."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: slow\n    host: h\n    repos: [api]\n    health_timeout: 8.5\n"
        "  - name: normal\n    host: h2\n    repos: [api]\n"
    )
    cfg = load(p)
    by_name = {m.name: m for m in cfg.machines}
    assert by_name["slow"].health_timeout == 8.5
    # Unset stays None — callers fall back to network.DEFAULT_TIMEOUT.
    assert by_name["normal"].health_timeout is None


def test_machine_health_timeout_accepts_integer(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n    health_timeout: 10\n"
    )
    cfg = load(p)
    assert cfg.machines[0].health_timeout == 10.0


def test_machine_health_timeout_rejects_non_number(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n    health_timeout: \"slow\"\n"
    )
    with pytest.raises(ConfigError, match="health_timeout must be a number"):
        load(p)


def test_machine_health_timeout_rejects_zero_or_negative(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n    health_timeout: 0\n"
    )
    with pytest.raises(ConfigError, match="health_timeout must be greater than 0"):
        load(p)


# ── #3366: per-machine init-system override ─────────────────────────────────


def test_machine_supervisor_parsed(tmp_path: Path) -> None:
    """#3366: `supervisor: launchd` on a machine's config entry is the
    fallback `coord.restart_cmd.resolve_supervisor` uses whenever a live
    `/health` self-report isn't available (an already-down host, which is
    exactly the case the SSH escalation and its remediation text need it
    for)."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: mac\n    host: h\n    repos: [api]\n    supervisor: launchd\n"
        "  - name: linux\n    host: h2\n    repos: [api]\n"
    )
    cfg = load(p)
    by_name = {m.name: m for m in cfg.machines}
    assert by_name["mac"].supervisor == "launchd"
    # Unset stays None — every config that predates this field, unchanged.
    assert by_name["linux"].supervisor is None


def test_machine_supervisor_rejects_unknown_value(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n    supervisor: launchD\n"
    )
    with pytest.raises(ConfigError, match="supervisor must be 'systemd' or 'launchd'"):
        load(p)


# ── #1862: per-machine quiet hours ──────────────────────────────────────────


def test_machine_quiet_hours_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: elitebook\n    host: h\n    repos: [api]\n"
        "    quiet_hours:\n"
        "      start: \"23:00\"\n"
        "      end: \"08:00\"\n"
        "      tz: America/Chicago\n"
        "  - name: server\n    host: h2\n    repos: [api]\n"
    )
    cfg = load(p)
    by_name = {m.name: m for m in cfg.machines}
    qh = by_name["elitebook"].quiet_hours
    assert qh is not None
    assert (qh.start.hour, qh.start.minute) == (23, 0)
    assert (qh.end.hour, qh.end.minute) == (8, 0)
    assert qh.tz == "America/Chicago"
    # No `quiet_hours:` block at all → None, unchanged pre-#1862 behaviour.
    assert by_name["server"].quiet_hours is None


def test_machine_quiet_hours_requires_tz(tmp_path: Path) -> None:
    """#1862: tz must never default silently — a naive comparison against
    the daemon's own UTC clock fires at the wrong wall-clock hour for any
    non-UTC operator."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "    quiet_hours:\n"
        "      start: \"23:00\"\n"
        "      end: \"08:00\"\n"
    )
    with pytest.raises(ConfigError, match="tz is required"):
        load(p)


def test_machine_quiet_hours_rejects_unknown_tz(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "    quiet_hours:\n"
        "      start: \"23:00\"\n"
        "      end: \"08:00\"\n"
        "      tz: Not/AZone\n"
    )
    with pytest.raises(ConfigError, match="not a known IANA zone"):
        load(p)


@pytest.mark.parametrize("bad", ["25:00", "9:00", "09:60", "abc", "9am"])
def test_machine_quiet_hours_rejects_malformed_time(tmp_path: Path, bad: str) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "    quiet_hours:\n"
        f"      start: \"{bad}\"\n"
        "      end: \"08:00\"\n"
        "      tz: UTC\n"
    )
    with pytest.raises(ConfigError, match="HH:MM"):
        load(p)


def test_machine_quiet_hours_rejects_equal_start_end(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "    quiet_hours:\n"
        "      start: \"08:00\"\n"
        "      end: \"08:00\"\n"
        "      tz: UTC\n"
    )
    with pytest.raises(ConfigError, match="start and end must differ"):
        load(p)


def test_machine_quiet_hours_rejects_non_mapping(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "    quiet_hours: \"nope\"\n"
    )
    with pytest.raises(ConfigError, match="quiet_hours.*must be a mapping"):
        load(p)


def test_machine_quiet_hours_accepts_non_wrapping_window(tmp_path: Path) -> None:
    """13:00 -> 14:00: start < end, same-day window."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "    quiet_hours:\n"
        "      start: \"13:00\"\n"
        "      end: \"14:00\"\n"
        "      tz: UTC\n"
    )
    cfg = load(p)
    qh = cfg.machines[0].quiet_hours
    assert qh is not None
    assert (qh.start.hour, qh.end.hour) == (13, 14)


def test_unknown_dependency(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    depends_on: [ghost]\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="depends_on unknown repos"):
        load(p)


def test_release_dependencies_parse_and_default_empty(tmp_path: Path) -> None:
    """#4346: a repo's `release_dependencies` loads as a list of repo names
    and defaults to empty, without tripping the unknown-key warning."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: files\n    github: a/files\n    release_dependencies: [ui]\n"
        "  - name: ui\n    github: a/ui\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [files, ui]\n"
    )
    cfg = load(p)
    assert cfg.repo("files").release_dependencies == ["ui"]
    assert cfg.repo("ui").release_dependencies == []


@pytest.mark.parametrize(
    ("value", "match"),
    [
        ("[ghost]", "release_dependencies unknown repos"),
        ("[files]", "cannot be its own release dependency"),
        ("ui", "release_dependencies must be a list"),
    ],
)
def test_release_dependencies_validation(tmp_path: Path, value: str, match: str) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        f"  - name: files\n    github: a/files\n    release_dependencies: {value}\n"
        "  - name: ui\n    github: a/ui\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [files, ui]\n"
    )
    with pytest.raises(ConfigError, match=match):
        load(p)


def test_self_dependency(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    depends_on: [api]\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="cannot depend on itself"):
        load(p)


def test_repo_unknown_key_warns_but_does_not_raise(tmp_path: Path) -> None:
    """#2783: an unrecognised repos[] key (e.g. the dead `exclusive_files`)
    must not fail config loading — it is unread, not invalid."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    bogus_key: [x]\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)  # must not raise ConfigError
    assert len(cfg.warnings) == 1
    assert "api" in cfg.warnings[0]
    assert "bogus_key" in cfg.warnings[0]


def test_repo_known_keys_produce_no_warnings(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    depends_on: []\n"
        "    default_branch: main\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.warnings == []


def test_config_cmd_surfaces_unknown_repo_key(tmp_path: Path) -> None:
    """Black-box: `coord config` names the unrecognised key without extra flags."""
    from click.testing import CliRunner  # noqa: PLC0415

    from coord.cli import main  # noqa: PLC0415

    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    bogus_key: [x]\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    result = CliRunner().invoke(main, ["config", "--config", str(p)])
    assert result.exit_code == 0
    assert "bogus_key" in result.output
    assert "api" in result.output


def test_store_backend_cmd_defaults_to_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3085: `coord store-backend` -- the accessor `deploy/coord-db-backup.sh`
    consumes -- must answer "sqlite" when no `store:` block is configured at
    all, same fail-open contract as `coord.db.resolve_store_backend()`."""
    from click.testing import CliRunner  # noqa: PLC0415

    from coord.cli import main  # noqa: PLC0415

    monkeypatch.setenv("COORD_CONFIG", str(tmp_path / "no-such-coordinator.yml"))
    result = CliRunner().invoke(main, ["store-backend"])
    assert result.exit_code == 0
    assert result.output.strip() == "sqlite"


def test_store_backend_cmd_reports_postgres_with_redacted_dsn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured postgres backend prints its name plus a host/dbname-only
    target -- never the raw DSN (the password must not leak into a log a
    shell script might echo)."""
    from click.testing import CliRunner  # noqa: PLC0415

    from coord.cli import main  # noqa: PLC0415

    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos: []\nmachines: []\n"
        "store:\n  backend: postgres\n  dsn: postgresql://user:sekret@dbhost:5432/coord\n"
    )
    monkeypatch.setenv("COORD_CONFIG", str(p))
    result = CliRunner().invoke(main, ["store-backend"])
    assert result.exit_code == 0
    assert result.output.startswith("postgres")
    assert "sekret" not in result.output
    assert "dbhost" in result.output


def test_store_backend_cmd_fails_loud_on_malformed_store_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit-but-invalid `store:` block must exit non-zero rather than
    silently answering "sqlite" -- the one config problem
    `resolve_store_backend()` deliberately lets raise. This is what makes
    `deploy/coord-db-backup.sh` refuse instead of guessing when the config is
    simply broken."""
    from click.testing import CliRunner  # noqa: PLC0415

    from coord.cli import main  # noqa: PLC0415

    p = tmp_path / "coordinator.yml"
    p.write_text("repos: []\nmachines: []\nstore:\n  backend: not-a-real-backend\n")
    monkeypatch.setenv("COORD_CONFIG", str(p))
    result = CliRunner().invoke(main, ["store-backend"])
    assert result.exit_code != 0


def test_store_backend_cmd_prints_curated_message_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3085 fix-review: a malformed `store:` block must still exit
    non-zero (see the test above), but the failure a shell script's `fail()`
    embeds verbatim should be one curated line, not a raw Python traceback --
    a `deploy/coord-db-backup.sh` failure ends up in the systemd journal an
    on-call engineer reads."""
    from click.testing import CliRunner  # noqa: PLC0415

    from coord.cli import main  # noqa: PLC0415

    p = tmp_path / "coordinator.yml"
    p.write_text("repos: []\nmachines: []\nstore:\n  backend: not-a-real-backend\n")
    monkeypatch.setenv("COORD_CONFIG", str(p))
    result = CliRunner().invoke(main, ["store-backend"])
    assert result.exit_code != 0
    assert "Traceback (most recent call last)" not in result.output
    assert "store-backend" in result.output


_EXAMPLE_CONFIG = Path(__file__).resolve().parents[1] / "coordinator.yml"


@pytest.mark.skipif(not _EXAMPLE_CONFIG.exists(), reason="coordinator.yml is gitignored")
def test_example_config_at_repo_root() -> None:
    """The committed coordinator.yml must parse cleanly."""
    cfg = load(_EXAMPLE_CONFIG)
    assert len(cfg.repos) > 0
    assert len(cfg.machines) > 0


def test_repo_housekeeping_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    housekeeping:\n"
        "      - pip install -e .\n"
        "      - make build\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").housekeeping == ["pip install -e .", "make build"]


def test_repo_housekeeping_default_empty(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").housekeeping == []


def test_repo_housekeeping_invalid_type(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    housekeeping: not-a-list\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="housekeeping must be a list of strings"):
        load(p)


def test_repo_housekeeping_invalid_element(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    housekeeping:\n"
        "      - 42\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="housekeeping must be a list of strings"):
        load(p)


# ── artifact_paths (#305) ──────────────────────────────────────────────────


def test_artifact_paths_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    artifact_paths:\n"
        "      - target/debug/examples/gui_*\n"
        "      - target/debug/mybin\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").artifact_paths == [
        "target/debug/examples/gui_*",
        "target/debug/mybin",
    ]


def test_artifact_paths_default_empty(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").artifact_paths == []


def test_artifact_paths_not_a_list(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    artifact_paths: target/debug/mybin\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="artifact_paths must be a list"):
        load(p)


def test_artifact_paths_non_string_element(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    artifact_paths:\n"
        "      - 42\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="artifact_paths\\[0\\] must be a string"):
        load(p)


# ── ancillary_files (#3707) ──────────────────────────────────────────────────


def test_ancillary_files_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    ancillary_files:\n"
        "      - CHANGELOG.md\n"
        "      - README.md\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").ancillary_files == ["CHANGELOG.md", "README.md"]


def test_ancillary_files_default_empty(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").ancillary_files == []


def test_ancillary_files_not_a_list(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    ancillary_files: CHANGELOG.md\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="ancillary_files must be a list"):
        load(p)


def test_ancillary_files_non_string_element(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    ancillary_files:\n"
        "      - 42\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="ancillary_files\\[0\\] must be a string"):
        load(p)


# ── integration_surfaces (#4151) ─────────────────────────────────────────────


def test_integration_surfaces_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    integration_surfaces:\n"
        "      - paths: [tests/ratchet.rs]\n"
        "        regen: RATCHET_WRITE=1 cargo test --test ratchet\n"
        "        check: cargo test --test ratchet\n"
        "      - paths: [scripts/baseline.json, scripts/other.json]\n"
        "        regen: python3 scripts/baseline.py --write\n"
        "        check: python3 scripts/baseline.py\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    surfaces = cfg.repo("api").integration_surfaces
    assert len(surfaces) == 2
    assert surfaces[0].paths == ["tests/ratchet.rs"]
    assert surfaces[0].regen == "RATCHET_WRITE=1 cargo test --test ratchet"
    assert surfaces[0].check == "cargo test --test ratchet"
    assert surfaces[1].paths == ["scripts/baseline.json", "scripts/other.json"]


def test_integration_surfaces_default_empty(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").integration_surfaces == []


def test_integration_surfaces_not_a_list(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    integration_surfaces: nope\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="integration_surfaces must be a list"):
        load(p)


def test_integration_surfaces_entry_not_a_mapping(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    integration_surfaces:\n"
        "      - nope\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="integration_surfaces\\[0\\] must be a mapping"):
        load(p)


def test_integration_surfaces_unknown_key(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    integration_surfaces:\n"
        "      - paths: [a.txt]\n"
        "        regen: foo\n"
        "        check: bar\n"
        "        extra: baz\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="unknown key"):
        load(p)


def test_integration_surfaces_missing_paths(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    integration_surfaces:\n"
        "      - regen: foo\n"
        "        check: bar\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="paths must be a non-empty list"):
        load(p)


def test_integration_surfaces_empty_paths(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    integration_surfaces:\n"
        "      - paths: []\n"
        "        regen: foo\n"
        "        check: bar\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="paths must be a non-empty list"):
        load(p)


def test_integration_surfaces_non_string_path(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    integration_surfaces:\n"
        "      - paths: [42]\n"
        "        regen: foo\n"
        "        check: bar\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="paths\\[0\\] must be a non-empty string"):
        load(p)


def test_integration_surfaces_missing_regen(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    integration_surfaces:\n"
        "      - paths: [a.txt]\n"
        "        check: bar\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="regen must be a non-empty string"):
        load(p)


def test_integration_surfaces_missing_check(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    integration_surfaces:\n"
        "      - paths: [a.txt]\n"
        "        regen: foo\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="check must be a non-empty string"):
        load(p)


# ── tranche (#4129/#4199) ────────────────────────────────────────────────────


def test_tranche_enabled_defaults_to_false(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").tranche.enabled is False


def test_tranche_enabled_true_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    tranche:\n"
        "      enabled: true\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").tranche.enabled is True


def test_tranche_not_a_mapping(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    tranche: nope\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="repos\\[0\\].tranche must be a mapping"):
        load(p)


def test_tranche_enabled_rejects_non_bool(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    tranche:\n"
        "      enabled: yes-please\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="repos\\[0\\].tranche.enabled must be a boolean"):
        load(p)


def test_tranche_unknown_key_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    tranche:\n"
        "      enabled: true\n"
        "      extra: nope\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="repos\\[0\\].tranche has unknown key"):
        load(p)


def test_parse_tranche_repo_config_none_returns_default() -> None:
    cfg = coord_config._parse_tranche_repo_config(None, 0)
    assert cfg.enabled is False
    assert cfg.auto is False


# ── tranche.auto (#4226) ─────────────────────────────────────────────────────


def test_tranche_auto_defaults_to_false(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    tranche:\n"
        "      enabled: true\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").tranche.auto is False


def test_tranche_auto_true_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    tranche:\n"
        "      enabled: true\n"
        "      auto: true\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").tranche.enabled is True
    assert cfg.repo("api").tranche.auto is True


def test_tranche_auto_rejects_non_bool(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    tranche:\n"
        "      enabled: true\n"
        "      auto: yes-please\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="repos\\[0\\].tranche.auto must be a boolean"):
        load(p)


# ── requires (#3351) ─────────────────────────────────────────────────────────


def test_repo_requires_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: vimcode\n"
        "    github: a/vimcode\n"
        "    requires: [nvim]\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [vimcode]\n"
    )
    cfg = load(p)
    assert cfg.repo("vimcode").requires == ["nvim"]


def test_repo_requires_default_empty(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").requires == []


def test_repo_requires_not_a_list_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    requires: nvim\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="requires must be a list of strings"):
        load(p)


def test_repo_requires_non_string_element_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "    requires:\n"
        "      - 42\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="requires must be a list of strings"):
        load(p)


def test_repo_requires_unrecognised_key_not_warned(tmp_path: Path) -> None:
    """`requires` must be in `_KNOWN_REPO_KEYS`, else it would raise a
    spurious "unrecognised key" warning for every repo that declares it."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: vimcode\n    github: a/vimcode\n    requires: [nvim]\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [vimcode]\n"
    )
    cfg = load(p)
    assert cfg.warnings == []


# ── uat_preview (#2687) ──────────────────────────────────────────────────────


def test_uat_preview_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    uat_preview: 'https://{pr_branch_slug}.natal-chart-3ew.pages.dev/'\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").uat_preview == (
        "https://{pr_branch_slug}.natal-chart-3ew.pages.dev/"
    )


def test_uat_preview_default_none(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").uat_preview is None


def test_uat_live_preview_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    uat_live_preview: true\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").uat_live_preview is True


def test_uat_live_preview_default_false(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").uat_live_preview is False


def test_uat_live_preview_non_bool_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    uat_live_preview: 'yes'\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="uat_live_preview must be a boolean"):
        load(p)


def test_worker_plugins_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    worker_plugins: true\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").worker_plugins is True


def test_worker_plugins_default_false(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").worker_plugins is False


def test_worker_plugins_non_bool_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    worker_plugins: 'yes'\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="worker_plugins must be a boolean"):
        load(p)


def test_uat_preview_non_string_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    uat_preview: 42\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="uat_preview must be a string"):
        load(p)


def test_uat_preview_empty_string_rejected(tmp_path: Path) -> None:
    # An explicit but blank uat_preview is almost certainly a copy-paste
    # mistake, not "opt out" — omitting the key entirely is how a repo opts
    # out, so a blank value is rejected loudly instead of silently disabling
    # the gate.
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    uat_preview: ''\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="uat_preview must be a non-empty string"):
        load(p)


def test_uat_preview_resolve_url_pr_branch_slug_no_longer_substituted() -> None:
    """#2948: `{pr_branch_slug}` was removed as a substitution variable —
    confirmed live against natal-chart that Cloudflare Pages publishes no
    branch-alias URL at all (not even for `main`), so no algorithm on the
    branch name alone could ever produce a working link. It is now just an
    unknown placeholder, left verbatim like any other typo (see
    ``test_uat_preview_resolve_url_unknown_placeholder_left_verbatim``) —
    a template author who still has it in `coordinator.yml` gets a visibly
    broken URL rather than a silently dead one.
    """
    from coord.models import Repo

    repo = Repo(
        name="natal-chart", github="acme/natal-chart",
        uat_preview="https://{pr_branch_slug}.natal-chart-3ew.pages.dev/",
    )
    url = repo.resolve_uat_preview_url(branch="issue-42-fix-chart-colors")
    assert url == "https://{pr_branch_slug}.natal-chart-3ew.pages.dev/"


def test_uat_preview_resolve_url_returns_none_when_unset() -> None:
    from coord.models import Repo

    repo = Repo(name="api", github="acme/api")
    assert repo.resolve_uat_preview_url(branch="worker/w1") is None


def test_uat_preview_resolve_url_other_substitutions() -> None:
    from coord.models import Repo

    repo = Repo(
        name="api", github="acme/api",
        uat_preview="https://preview/{repo}/{issue_number}/{pr_number}/{branch}",
    )
    url = repo.resolve_uat_preview_url(branch="b1", issue_number=42, pr_number=7)
    assert url == "https://preview/api/42/7/b1"


def test_uat_preview_resolve_url_unknown_placeholder_left_verbatim() -> None:
    # A typo in the template must not crash the merge gate — see
    # Repo.uat_preview's docstring.
    from coord.models import Repo

    repo = Repo(
        name="api", github="acme/api",
        uat_preview="https://{typo_field}.example.pages.dev/",
    )
    url = repo.resolve_uat_preview_url(branch="b1")
    assert url == "https://{typo_field}.example.pages.dev/"


# ── uat_checks (#3198) ───────────────────────────────────────────────────────


def test_uat_checks_default_none(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    # #3198 safe default: no declared checks means no change to the
    # existing (fully human) UAT gate behaviour.
    assert cfg.repo("api").uat_checks is None


def test_uat_checks_full_block_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    uat_checks:\n"
        "      expected_status: 200\n"
        "      headers_present:\n"
        "        - \"content-security-policy: connect-src 'none'\"\n"
        "        - x-frame-options\n"
        "      headers_absent:\n"
        "        - cf-access-jwt-assertion\n"
        "      body_contains: Format Converter\n"
        "      exempt: [3, 4, 5]\n"
        "      issues:\n"
        "        6:\n"
        "          body_contains: New Feature X\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    uat_checks = cfg.repo("api").uat_checks
    assert uat_checks is not None
    assert uat_checks.checks.expected_status == 200
    assert uat_checks.checks.headers_present == (
        HeaderAssertion(name="content-security-policy", contains="connect-src 'none'"),
        HeaderAssertion(name="x-frame-options", contains=None),
    )
    assert uat_checks.checks.headers_absent == ("cf-access-jwt-assertion",)
    assert uat_checks.checks.body_contains == ("Format Converter",)
    assert uat_checks.exempt_issues == frozenset({3, 4, 5})
    assert uat_checks.issue_checks[6].body_contains == ("New Feature X",)
    # The declared exemption + per-issue override shape the issue asks for:
    # exempt issues resolve to no check at all, an overridden issue gets its
    # own assertion set, and everything else falls back to the repo-wide one.
    assert uat_checks.resolve_for_issue(3) is None  # exempt
    assert uat_checks.resolve_for_issue(6).body_contains == ("New Feature X",)
    assert uat_checks.resolve_for_issue(2).expected_status == 200


def test_uat_checks_body_contains_accepts_a_single_string(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    uat_checks:\n"
        "      body_contains: hello\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").uat_checks.checks.body_contains == ("hello",)


def test_uat_checks_empty_block_is_legal_but_empty(tmp_path: Path) -> None:
    # An explicit `uat_checks: {}` is legal — it's how a repo could declare
    # only `exempt`/`issues` with no repo-wide base assertion set — but the
    # resulting UatChecks is empty and must never autopass anything.
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    uat_checks: {}\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    uat_checks = cfg.repo("api").uat_checks
    assert uat_checks is not None
    assert uat_checks.checks.is_empty()
    assert uat_checks.resolve_for_issue(1) is None


def test_uat_checks_not_a_mapping_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    uat_checks: nope\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="uat_checks must be a mapping"):
        load(p)


def test_uat_checks_unknown_top_level_key_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    uat_checks:\n"
        "      expected_statuz: 200\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="uat_checks has unrecognised key"):
        load(p)


def test_uat_checks_expected_status_non_int_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    uat_checks:\n"
        "      expected_status: '200'\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="expected_status must be an integer"):
        load(p)


def test_uat_checks_expected_status_out_of_range_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    uat_checks:\n"
        "      expected_status: 9000\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="valid HTTP status code"):
        load(p)


def test_uat_checks_exempt_non_list_rejected(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    uat_checks:\n"
        "      exempt: 3\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="uat_checks.exempt must be a list"):
        load(p)


def test_uat_checks_issues_override_cannot_nest_exempt(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    uat_checks:\n"
        "      issues:\n"
        "        6:\n"
        "          exempt: [6]\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="unrecognised key"):
        load(p)


def test_uat_checks_issues_key_must_be_an_issue_number(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    uat_checks:\n"
        "      issues:\n"
        "        not-a-number:\n"
        "          expected_status: 200\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="must be an issue number"):
        load(p)


# ── Config path resolution (~/.coord/coordinator.yml) ────────────────────────


def test_resolve_config_path_prefers_env(tmp_path, monkeypatch) -> None:
    from coord import config as cfgmod

    env_file = tmp_path / "env.yml"
    env_file.write_text("x")
    monkeypatch.setenv("COORD_CONFIG", str(env_file))
    assert cfgmod.resolve_config_path() == env_file


def test_resolve_config_path_prefers_user_home_over_cwd(tmp_path, monkeypatch) -> None:
    from coord import config as cfgmod

    monkeypatch.delenv("COORD_CONFIG", raising=False)
    home_cfg = tmp_path / "home.yml"
    home_cfg.write_text("x")
    cwd_cfg = tmp_path / "coordinator.yml"
    cwd_cfg.write_text("x")
    monkeypatch.setattr(cfgmod, "USER_CONFIG_PATH", home_cfg)
    monkeypatch.setattr(cfgmod, "DEFAULT_CONFIG_PATH", cwd_cfg)
    assert cfgmod.resolve_config_path() == home_cfg


def test_resolve_config_path_falls_back_to_cwd(tmp_path, monkeypatch) -> None:
    from coord import config as cfgmod

    monkeypatch.delenv("COORD_CONFIG", raising=False)
    home_cfg = tmp_path / "absent_home.yml"  # does NOT exist
    cwd_cfg = tmp_path / "coordinator.yml"
    cwd_cfg.write_text("x")
    monkeypatch.setattr(cfgmod, "USER_CONFIG_PATH", home_cfg)
    monkeypatch.setattr(cfgmod, "DEFAULT_CONFIG_PATH", cwd_cfg)
    assert cfgmod.resolve_config_path() == cwd_cfg


def test_resolve_config_path_defaults_to_user_home_when_none_exist(
    tmp_path, monkeypatch
) -> None:
    from coord import config as cfgmod

    monkeypatch.delenv("COORD_CONFIG", raising=False)
    home_cfg = tmp_path / "absent_home.yml"  # absent
    cwd_cfg = tmp_path / "absent_cwd.yml"  # absent
    monkeypatch.setattr(cfgmod, "USER_CONFIG_PATH", home_cfg)
    monkeypatch.setattr(cfgmod, "DEFAULT_CONFIG_PATH", cwd_cfg)
    # None exist → the canonical home path is returned so the error points there.
    assert cfgmod.resolve_config_path() == home_cfg


def test_load_with_no_arg_resolves_default(tmp_path, monkeypatch) -> None:
    from coord import config as cfgmod

    monkeypatch.delenv("COORD_CONFIG", raising=False)
    cfg_file = tmp_path / "home.yml"
    cfg_file.write_text(
        "repos:\n  - name: api\n    github: a/a\n"
        "machines:\n  - name: m\n    host: h\n    repos: [api]\n"
    )
    monkeypatch.setattr(cfgmod, "USER_CONFIG_PATH", cfg_file)
    cfg = cfgmod.load()  # no arg → resolves to USER_CONFIG_PATH
    assert cfg.path == cfg_file
    assert [r.name for r in cfg.repos] == ["api"]


# ── is_canonical_config_path (#2208) ─────────────────────────────────────────


def test_is_canonical_config_path_true_for_the_resolved_default(tmp_path, monkeypatch) -> None:
    from coord import config as cfgmod

    monkeypatch.delenv("COORD_CONFIG", raising=False)
    home_cfg = tmp_path / "home.yml"
    home_cfg.write_text("x")
    monkeypatch.setattr(cfgmod, "USER_CONFIG_PATH", home_cfg)
    monkeypatch.setattr(cfgmod, "DEFAULT_CONFIG_PATH", tmp_path / "absent-cwd.yml")

    assert cfgmod.is_canonical_config_path(home_cfg) is True
    # An equivalent (non-normalized) spelling of the same file still counts.
    assert cfgmod.is_canonical_config_path(tmp_path / "." / "home.yml") is True


def test_is_canonical_config_path_false_for_a_scratch_override(tmp_path, monkeypatch) -> None:
    """#2208: a throwaway --config pointed elsewhere is NOT canonical, even
    though coord.config.load() parses it fine."""
    from coord import config as cfgmod

    monkeypatch.delenv("COORD_CONFIG", raising=False)
    home_cfg = tmp_path / "home.yml"
    home_cfg.write_text("x")
    monkeypatch.setattr(cfgmod, "USER_CONFIG_PATH", home_cfg)
    monkeypatch.setattr(cfgmod, "DEFAULT_CONFIG_PATH", tmp_path / "absent-cwd.yml")

    scratch = tmp_path / "mini2.yml"
    scratch.write_text("machines:\n  - name: ci-runner\n    host: ci-runner\n")

    assert cfgmod.is_canonical_config_path(scratch) is False


def test_is_canonical_config_path_respects_coord_config_env(tmp_path, monkeypatch) -> None:
    """When $COORD_CONFIG is set, THAT is the canonical path for this
    environment — matching it counts as canonical, same as any other
    ordinary (non-override) resolution."""
    from coord import config as cfgmod

    env_file = tmp_path / "env.yml"
    env_file.write_text("x")
    monkeypatch.setenv("COORD_CONFIG", str(env_file))

    assert cfgmod.is_canonical_config_path(env_file) is True
    assert cfgmod.is_canonical_config_path(tmp_path / "other.yml") is False


# ── PipelineConfig helpers ──────────────────────────────────────────────────


def test_pipeline_test_precedes_review() -> None:
    """test_precedes_review() is True only when both gates are present and
    'test' is ordered before 'review' (the new default)."""
    assert PipelineConfig().test_precedes_review()  # new default is test-first
    assert PipelineConfig(
        default_gates=["test", "review", "merge"]
    ).test_precedes_review()
    assert not PipelineConfig(
        default_gates=["review", "test", "merge"]
    ).test_precedes_review()
    # Either gate absent → not gated.
    assert not PipelineConfig(default_gates=["review", "merge"]).test_precedes_review()
    assert not PipelineConfig(default_gates=["test", "merge"]).test_precedes_review()
    assert not PipelineConfig(default_gates=[]).test_precedes_review()


def test_pipeline_tracked_labels_defaults_to_coord(tmp_path: Path) -> None:
    """When pipeline.labels is unset, tracked_labels() returns ['coord']."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.pipeline.tracked_labels() == ["coord"]


def test_pipeline_tracked_labels_from_labels_keys(tmp_path: Path) -> None:
    """tracked_labels() always includes 'coord' plus sorted configured keys."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  labels:\n"
        "    hotfix: [merge]\n"
        "    feature: [review, merge]\n"
    )
    cfg = load(p)
    # 'coord' is always first; configured keys follow alphabetically.
    assert cfg.pipeline.tracked_labels() == ["coord", "feature", "hotfix"]


def test_pipeline_tracked_labels_coord_not_duplicated(tmp_path: Path) -> None:
    """When 'coord' is explicitly in labels, it is not duplicated."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  labels:\n"
        "    coord: [review, merge]\n"
        "    hotfix: [merge]\n"
    )
    cfg = load(p)
    assert cfg.pipeline.tracked_labels() == ["coord", "hotfix"]


def test_pipeline_gates_for_label_uses_override(tmp_path: Path) -> None:
    """gates_for_label() returns the override list when the label matches."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  labels:\n"
        "    hotfix: [merge]\n"
    )
    cfg = load(p)
    assert cfg.pipeline.gates_for_label("hotfix") == ["merge"]


def test_pipeline_gates_for_label_falls_back_to_default(tmp_path: Path) -> None:
    """When the label is not in labels, gates_for_label() returns default_gates."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    # Default default_gates: Test comes before Review (smoke before PR/review).
    assert cfg.pipeline.gates_for_label("coord") == ["test", "review", "merge"]
    assert cfg.pipeline.gates_for_label(None) == ["test", "review", "merge"]


# ── #3269: gate-name registry (S-1 of #3261) ────────────────────────────────


def test_pipeline_default_gates_rejects_unknown_name(tmp_path: Path) -> None:
    """A typo'd gate name in default_gates fails config load rather than
    parsing clean and silently dropping that gate fleet-wide (#3269)."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  default_gates: [test, reveiw, merge]\n"
    )
    with pytest.raises(ConfigError, match="default_gates"):
        load(p)


def test_pipeline_labels_rejects_unknown_gate_name(tmp_path: Path) -> None:
    """An unknown gate name in a label's gate list fails config load and
    names which label it came from (#3269)."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  labels:\n"
        "    hotfix: [merge, uatt]\n"
    )
    with pytest.raises(ConfigError, match="hotfix"):
        load(p)


def test_pipeline_all_known_gate_names_still_load(tmp_path: Path) -> None:
    """Every currently-known gate name (test/review/uat/merge), in both
    default_gates and labels, still loads exactly as before (#3269)."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  default_gates: [test, review, uat, merge]\n"
        "  labels:\n"
        "    hotfix: [test, merge]\n"
        "    full: [test, review, uat, merge]\n"
    )
    cfg = load(p)
    assert cfg.pipeline.default_gates == ["test", "review", "uat", "merge"]
    assert cfg.pipeline.gates_for_label("hotfix") == ["test", "merge"]
    assert cfg.pipeline.gates_for_label("full") == ["test", "review", "uat", "merge"]


# ── #4489/#4497: pipeline.stacking ──────────────────────────────────────────


def test_pipeline_stacking_defaults_every_repo_to_false() -> None:
    """Regression test: with no `pipeline.stacking` key at all (the common
    case for every repo today), `for_repo` must read `False` for any
    repo name — the pre-#4497 behaviour, unconditionally."""
    cfg = PipelineConfig()
    assert cfg.stacking.for_repo("acme") is False
    assert cfg.stacking.for_repo("anything") is False


def test_pipeline_stacking_opts_in_named_repo_only(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "  - name: web\n    github: a/w\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api, web]\n"
        "pipeline:\n"
        "  stacking:\n"
        "    api: true\n"
    )
    cfg = load(p)
    assert cfg.pipeline.stacking.for_repo("api") is True
    assert cfg.pipeline.stacking.for_repo("web") is False


def test_pipeline_stacking_rejects_non_mapping(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  stacking: true\n"
    )
    with pytest.raises(ConfigError, match="pipeline.stacking"):
        load(p)


def test_pipeline_stacking_rejects_non_bool_value(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  stacking:\n"
        "    api: yes-please\n"
    )
    with pytest.raises(ConfigError, match="pipeline.stacking"):
        load(p)


# ── #846: attention_thresholds / convergence_rounds ─────────────────────────


def test_pipeline_attention_thresholds_default() -> None:
    cfg = PipelineConfig()
    assert cfg.attention_threshold_for("work") == 45 * 60.0
    assert cfg.attention_threshold_for("review") == 15 * 60.0
    assert cfg.attention_threshold_for("smoke") == 20 * 60.0
    # #1133: headless types now have their own explicit defaults rather
    # than silently inheriting "work"'s threshold.
    assert cfg.attention_threshold_for("mock-author") == 30 * 60.0
    assert cfg.attention_threshold_for("test-author") == 30 * 60.0
    assert cfg.attention_threshold_for("plan") == 30 * 60.0
    assert cfg.attention_threshold_for("conflict-fix") == 60 * 60.0
    # A genuinely unlisted headless type still falls back to "work".
    assert cfg.attention_threshold_for("some-future-headless-type") == 45 * 60.0
    assert cfg.convergence_rounds == 3


def test_pipeline_attention_thresholds_interactive_types_exempt() -> None:
    """#1133: human-attended chat-style sessions never trip the wall-clock
    signal by default — they have no headless-convergence concept, so a
    multi-hour live session (the exact scenario that motivated #1133) must
    not be flagged as stuck.
    """
    cfg = PipelineConfig()
    for assignment_type in (
        "chat",
        "troubleshoot",
        "audit",
        "milestone-chat",
        "refinement",
        "new-issue-chat",
        "test-chat",
    ):
        assert cfg.attention_threshold_for(assignment_type) == float("inf")


def test_pipeline_attention_thresholds_explicit_override_wins_over_interactive_exemption() -> None:
    """An explicit user-configured threshold for an interactive type still
    applies — the #1133 exemption is a default, not unconditional.
    """
    cfg = PipelineConfig(attention_thresholds={"chat": 120.0})
    assert cfg.attention_threshold_for("chat") == 120.0
    # Other interactive types remain exempt.
    assert cfg.attention_threshold_for("troubleshoot") == float("inf")


def test_pipeline_attention_thresholds_interactive_fix_session_gets_conflict_fix_threshold() -> None:
    """#1137: an interactive ``--fix-of``/``--rework-of`` session shares
    ``type="work"`` with headless coding workers, so it's recognized by the
    compound discriminator (``provider_name="claude-pty"`` +
    ``review_of_assignment_id`` set) instead of a dedicated type — mirroring
    ``coord.reconcile.is_interactive_merge_session`` — and reuses
    ``conflict-fix``'s 60m threshold rather than plain ``work``'s 45m.
    """
    cfg = PipelineConfig()
    assert cfg.attention_threshold_for(
        "work", provider_name="claude-pty", review_of_assignment_id="rev-1",
    ) == 60 * 60.0


def test_pipeline_attention_thresholds_plain_work_unaffected_by_discriminator_kwargs() -> None:
    """A headless work assignment (no provider_name / no review_of_assignment_id)
    still gets plain ``work``'s 45m threshold — only the compound match bumps it.
    """
    cfg = PipelineConfig()
    # Headless — no provider_name at all.
    assert cfg.attention_threshold_for("work") == 45 * 60.0
    # Interactive but a FRESH session (#437), not continuing existing work.
    assert cfg.attention_threshold_for(
        "work", provider_name="claude-pty", review_of_assignment_id=None,
    ) == 45 * 60.0
    # review_of_assignment_id set but NOT the interactive provider (e.g. a
    # headless auto-loop fix dispatch, which also sets review_of_assignment_id).
    assert cfg.attention_threshold_for(
        "work", provider_name=None, review_of_assignment_id="rev-1",
    ) == 45 * 60.0


def test_pipeline_attention_thresholds_interactive_fix_explicit_conflict_fix_override_wins() -> None:
    """An explicit user-configured ``conflict-fix`` threshold applies to an
    interactive fix session too, since #1137 delegates to
    ``attention_threshold_for("conflict-fix")``. Mirrors #1133's
    ``INTERACTIVE_SESSION_TYPES`` precedent: overriding plain ``work`` does
    NOT re-arm/change the fix-session bump (it's checked first, exactly like
    the interactive-type exemption), only overriding the type it defers to
    does.
    """
    cfg = PipelineConfig(attention_thresholds={"conflict-fix": 5.0})
    assert cfg.attention_threshold_for(
        "work", provider_name="claude-pty", review_of_assignment_id="rev-1",
    ) == 5.0

    # Overriding "work" alone (leaving conflict-fix at its built-in default)
    # has no effect on the interactive-fix bump — same precedence rule as
    # the #1133 interactive-type exemption: only an override of the type
    # actually consulted (conflict-fix) changes the outcome.
    cfg2 = PipelineConfig(
        attention_thresholds={"work": 5.0, "conflict-fix": 60 * 60.0}
    )
    assert cfg2.attention_threshold_for(
        "work", provider_name="claude-pty", review_of_assignment_id="rev-1",
    ) == 60 * 60.0
    # Plain headless "work" (no discriminator match) still honors the override.
    assert cfg2.attention_threshold_for("work") == 5.0


@pytest.mark.parametrize("assignment_type", ["review", "smoke"])
def test_pipeline_attention_thresholds_interactive_session_gets_conflict_fix_threshold(
    assignment_type: str,
) -> None:
    """#1144: an interactive ``--review-of``/``--smoke-of`` session shares
    ``type="review"``/``type="smoke"`` with headless auto-review/smoke, so
    it's recognized by the same compound discriminator
    (``provider_name="claude-pty"`` + ``review_of_assignment_id`` set) that
    #1137 gave the interactive fix session — mirroring
    ``coord.reconcile.is_interactive_merge_session`` — and reuses
    ``conflict-fix``'s 60m threshold rather than plain review's 15m or
    smoke's 20m.
    """
    cfg = PipelineConfig()
    assert cfg.attention_threshold_for(
        assignment_type, provider_name="claude-pty", review_of_assignment_id="rev-1",
    ) == 60 * 60.0


@pytest.mark.parametrize("assignment_type", ["review", "smoke"])
def test_pipeline_attention_thresholds_plain_review_smoke_unaffected_by_discriminator_kwargs(
    assignment_type: str,
) -> None:
    """A headless review/smoke assignment (no provider_name / no
    review_of_assignment_id) still gets its own plain threshold — only the
    compound match bumps it to conflict-fix's.
    """
    cfg = PipelineConfig()
    plain_threshold = cfg.attention_threshold_for(assignment_type)
    assert plain_threshold in (15 * 60.0, 20 * 60.0)
    # Headless — no provider_name at all.
    assert cfg.attention_threshold_for(assignment_type) == plain_threshold
    # review_of_assignment_id set (headless auto-review/smoke also set this
    # to link back to the work assignment) but NOT the interactive provider.
    assert cfg.attention_threshold_for(
        assignment_type, provider_name=None, review_of_assignment_id="rev-1",
    ) == plain_threshold
    # Interactive provider but no review_of_assignment_id (shouldn't happen
    # in practice for review/smoke, but the discriminator requires both).
    assert cfg.attention_threshold_for(
        assignment_type, provider_name="claude-pty", review_of_assignment_id=None,
    ) == plain_threshold


@pytest.mark.parametrize("assignment_type", ["review", "smoke"])
def test_pipeline_attention_thresholds_interactive_review_smoke_explicit_conflict_fix_override_wins(
    assignment_type: str,
) -> None:
    """An explicit user-configured ``conflict-fix`` threshold applies to an
    interactive review/smoke session too, since #1144 delegates to
    ``attention_threshold_for("conflict-fix")`` the same way #1137 did for
    the interactive fix session. Overriding plain ``review``/``smoke`` alone
    does NOT change the interactive bump — only overriding the type it
    defers to (conflict-fix) does.
    """
    cfg = PipelineConfig(attention_thresholds={"conflict-fix": 5.0})
    assert cfg.attention_threshold_for(
        assignment_type, provider_name="claude-pty", review_of_assignment_id="rev-1",
    ) == 5.0

    cfg2 = PipelineConfig(
        attention_thresholds={assignment_type: 5.0, "conflict-fix": 60 * 60.0}
    )
    assert cfg2.attention_threshold_for(
        assignment_type, provider_name="claude-pty", review_of_assignment_id="rev-1",
    ) == 60 * 60.0
    # Plain headless review/smoke (no discriminator match) still honors the
    # override of its own type.
    assert cfg2.attention_threshold_for(assignment_type) == 5.0


def test_pipeline_attention_thresholds_parsed_from_yaml(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  attention_thresholds:\n"
        "    work: 90m\n"
        "    review: 600\n"
        "  convergence_rounds: 5\n"
    )
    cfg = load(p)
    assert cfg.pipeline.attention_threshold_for("work") == 90 * 60.0
    assert cfg.pipeline.attention_threshold_for("review") == 600.0
    # smoke wasn't overridden — falls back to this config's own "work"
    # value (the user's intent), not the hardcoded built-in default.
    assert cfg.pipeline.attention_threshold_for("smoke") == 90 * 60.0
    assert cfg.pipeline.convergence_rounds == 5


def test_pipeline_attention_thresholds_rejects_bad_duration(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  attention_thresholds:\n"
        "    work: not-a-duration\n"
    )
    with pytest.raises(ConfigError, match="attention_thresholds"):
        load(p)


# ── #4142: learned per-repo p90 attention threshold ──────────────────────────


def test_attention_threshold_no_repo_name_unaffected(monkeypatch) -> None:
    """Omitting repo_name (every pre-#4142 caller) must reproduce today's
    behaviour exactly — the learned path is only ever consulted when a
    caller opts in by passing repo_name.
    """
    import coord.usage as usage_mod

    def boom(*_a, **_kw):
        raise AssertionError("usage must not be consulted without repo_name")

    monkeypatch.setattr(usage_mod, "p90_attention_threshold", boom)
    cfg = PipelineConfig()
    assert cfg.attention_threshold_for("work") == 45 * 60.0


def test_attention_threshold_learned_replaces_builtin_default(monkeypatch) -> None:
    """#4142: with repo_name given and enough history, the learned p90
    replaces the un-overridden built-in "work" default — the exact quadraui
    false-alert scenario the issue describes (first-work legs normally run
    45-69m, past the fixed 45m guess).
    """
    import coord.usage as usage_mod

    cfg = PipelineConfig()
    monkeypatch.setattr(
        usage_mod, "p90_attention_threshold", lambda repo, atype: 69 * 60.0,
    )
    assert cfg.attention_threshold_for("work", repo_name="quadraui") == 69 * 60.0


def test_attention_threshold_learned_falls_back_when_cold(monkeypatch) -> None:
    """Too little history (usage.p90_attention_threshold returns None) keeps
    the fixed default — never a population-of-a-few guess.
    """
    import coord.usage as usage_mod

    cfg = PipelineConfig()
    monkeypatch.setattr(usage_mod, "p90_attention_threshold", lambda repo, atype: None)
    assert cfg.attention_threshold_for("work", repo_name="quadraui") == 45 * 60.0


def test_attention_threshold_explicit_override_wins_over_learned(monkeypatch) -> None:
    """A user who actually configured a non-default ``work`` threshold in
    coordinator.yml still wins outright — the learned substitution only
    ever replaces an UN-overridden built-in default, never a deliberate
    operator choice.
    """
    import coord.usage as usage_mod

    def boom(*_a, **_kw):
        raise AssertionError("usage must not be consulted for an explicit override")

    monkeypatch.setattr(usage_mod, "p90_attention_threshold", boom)
    cfg = PipelineConfig(attention_thresholds={"work": 5.0})
    assert cfg.attention_threshold_for("work", repo_name="quadraui") == 5.0


def test_attention_threshold_learn_flag_off_disables_lookup(monkeypatch) -> None:
    """``learn_attention_thresholds=False`` pins every type to its fixed
    default regardless of repo_name — the opt-out escape hatch.
    """
    import coord.usage as usage_mod

    def boom(*_a, **_kw):
        raise AssertionError("usage must not be consulted when the flag is off")

    monkeypatch.setattr(usage_mod, "p90_attention_threshold", boom)
    cfg = PipelineConfig(learn_attention_thresholds=False)
    assert cfg.attention_threshold_for("work", repo_name="quadraui") == 45 * 60.0


def test_pipeline_learn_attention_thresholds_parsed_from_yaml(
    tmp_path: Path, monkeypatch,
) -> None:
    """``pipeline.learn_attention_thresholds: false`` in coordinator.yml must
    actually reach ``PipelineConfig`` — the documented opt-out is read
    through ``load()``, not just constructible directly in Python.
    """
    import coord.usage as usage_mod

    def boom(*_a, **_kw):
        raise AssertionError("usage must not be consulted when the flag is off")

    monkeypatch.setattr(usage_mod, "p90_attention_threshold", boom)

    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  learn_attention_thresholds: false\n"
    )
    cfg = load(p)
    assert cfg.pipeline.learn_attention_thresholds is False
    assert cfg.pipeline.attention_threshold_for("work", repo_name="quadraui") == 45 * 60.0


def test_pipeline_learn_attention_thresholds_defaults_true_from_yaml(tmp_path: Path) -> None:
    """Omitting the key entirely keeps the documented default-on behaviour
    when loaded through a real coordinator.yml (not just the dataclass
    default)."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.pipeline.learn_attention_thresholds is True


def test_pipeline_learn_attention_thresholds_rejects_non_bool(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  learn_attention_thresholds: not-a-bool\n"
    )
    with pytest.raises(ConfigError, match="learn_attention_thresholds"):
        load(p)


def test_attention_threshold_learned_scoped_to_requested_type(monkeypatch) -> None:
    """The learned lookup is keyed by the ACTUAL assignment_type requested,
    not hardcoded to "work" — "per repo and leg type" per #4142.
    """
    import coord.usage as usage_mod

    seen: list[tuple[str, str]] = []

    def fake_p90(repo: str, atype: str) -> float | None:
        seen.append((repo, atype))
        return 12345.0

    monkeypatch.setattr(usage_mod, "p90_attention_threshold", fake_p90)
    cfg = PipelineConfig()
    assert cfg.attention_threshold_for("review", repo_name="quadraui") == 12345.0
    assert seen == [("quadraui", "review")]


# ── #2048: liveness_auditor ──────────────────────────────────────────────────


def test_liveness_auditor_defaults_off() -> None:
    """Ships dark — see LivenessAuditorConfig's docstring."""
    cfg = PipelineConfig()
    assert cfg.liveness_auditor.enabled is False
    assert cfg.liveness_auditor.strikes == 3
    assert cfg.liveness_auditor.debounce_seconds == 60.0
    assert cfg.liveness_auditor.model == "claude-haiku-4-5"
    assert cfg.liveness_auditor.claude_bin is None


def test_liveness_auditor_parsed_from_yaml(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  liveness_auditor:\n"
        "    enabled: true\n"
        "    strikes: 5\n"
        "    debounce_seconds: 2m\n"
        "    model: claude-haiku-4-5\n"
        "    timeout_seconds: 45\n"
        "    claude_bin: /usr/local/bin/claude\n"
    )
    cfg = load(p)
    la = cfg.pipeline.liveness_auditor
    assert la.enabled is True
    assert la.strikes == 5
    assert la.debounce_seconds == 120.0
    assert la.model == "claude-haiku-4-5"
    assert la.timeout_seconds == 45.0
    assert la.claude_bin == "/usr/local/bin/claude"


def test_liveness_auditor_absent_block_keeps_defaults(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.pipeline.liveness_auditor.enabled is False


def test_liveness_auditor_rejects_bad_strikes(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  liveness_auditor:\n"
        "    strikes: 0\n"
    )
    with pytest.raises(ConfigError, match="strikes"):
        load(p)


def test_liveness_auditor_rejects_non_bool_enabled(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  liveness_auditor:\n"
        "    enabled: yes-please\n"
    )
    with pytest.raises(ConfigError, match="enabled"):
        load(p)


def test_pipeline_convergence_rounds_rejects_non_positive(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
        "pipeline:\n"
        "  convergence_rounds: 0\n"
    )
    with pytest.raises(ConfigError, match="convergence_rounds"):
        load(p)


# ── concurrency: daemon-spawn stall mitigations (#299) ───────────────────────

def test_concurrency_defaults() -> None:
    cfg = _parse_concurrency(None)
    assert cfg.bash_wrap_spawn is True
    assert cfg.first_output_timeout == 600.0
    # #2638: generous 6h default, matching `coord.agent._DEFAULT_RUNTIME_CEILING_S`.
    assert cfg.runtime_ceiling_s == 6.0 * 60.0 * 60.0


def test_concurrency_bash_wrap_spawn_parses() -> None:
    assert _parse_concurrency({"bash_wrap_spawn": False}).bash_wrap_spawn is False
    assert _parse_concurrency({"bash_wrap_spawn": True}).bash_wrap_spawn is True


def test_concurrency_bash_wrap_spawn_rejects_non_bool() -> None:
    with pytest.raises(ConfigError, match="bash_wrap_spawn must be a boolean"):
        _parse_concurrency({"bash_wrap_spawn": "yes"})


def test_concurrency_first_output_timeout_parses() -> None:
    assert _parse_concurrency({"first_output_timeout": 0}).first_output_timeout == 0
    assert _parse_concurrency({"first_output_timeout": 120}).first_output_timeout == 120
    assert _parse_concurrency({"first_output_timeout": 90.5}).first_output_timeout == 90.5


def test_concurrency_first_output_timeout_rejects_negative() -> None:
    with pytest.raises(ConfigError, match="first_output_timeout must be a non-negative number"):
        _parse_concurrency({"first_output_timeout": -1})


def test_concurrency_first_output_timeout_rejects_bool() -> None:
    with pytest.raises(ConfigError, match="first_output_timeout must be a non-negative number"):
        _parse_concurrency({"first_output_timeout": True})


# ── concurrency: wall-clock runtime ceiling (#2638) ───────────────────────────

def test_concurrency_runtime_ceiling_s_parses() -> None:
    assert _parse_concurrency({"runtime_ceiling_s": 0}).runtime_ceiling_s == 0
    assert _parse_concurrency({"runtime_ceiling_s": 3600}).runtime_ceiling_s == 3600
    assert _parse_concurrency({"runtime_ceiling_s": 1800.5}).runtime_ceiling_s == 1800.5


def test_concurrency_runtime_ceiling_s_rejects_negative() -> None:
    with pytest.raises(ConfigError, match="runtime_ceiling_s must be a non-negative number"):
        _parse_concurrency({"runtime_ceiling_s": -1})


def test_concurrency_runtime_ceiling_s_rejects_bool() -> None:
    with pytest.raises(ConfigError, match="runtime_ceiling_s must be a non-negative number"):
        _parse_concurrency({"runtime_ceiling_s": True})


# ── run_cmd per repo (#296) ────────────────────────────────────────────────────

def test_repo_run_cmd_absent(tmp_path: Path) -> None:
    """run_cmd defaults to None when omitted."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").run_cmd is None


def test_repo_run_cmd_present(tmp_path: Path) -> None:
    """run_cmd is parsed and stored on the Repo when provided."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: ui\n"
        "    github: acme/ui\n"
        "    run_cmd: 'cargo run --example gtk_panel --features gtk'\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [ui]\n"
    )
    cfg = load(p)
    assert cfg.repo("ui").run_cmd == "cargo run --example gtk_panel --features gtk"


def test_repo_run_cmd_non_string_rejected(tmp_path: Path) -> None:
    """run_cmd must be a string; non-string values raise ConfigError."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n    run_cmd: 42\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="run_cmd must be a string"):
        load(p)


# ── native_run_cmd per repo (#4285) ─────────────────────────────────────────


def test_repo_native_run_cmd_absent(tmp_path: Path) -> None:
    """native_run_cmd defaults to None when omitted."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").native_run_cmd is None


def test_repo_native_run_cmd_present(tmp_path: Path) -> None:
    """native_run_cmd is parsed and stored on the Repo when provided."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadrapost\n"
        "    github: acme/quadrapost\n"
        "    native_run_cmd: 'node src/main.ts --gui'\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [quadrapost]\n"
    )
    cfg = load(p)
    assert cfg.repo("quadrapost").native_run_cmd == "node src/main.ts --gui"


def test_repo_native_run_cmd_non_string_rejected(tmp_path: Path) -> None:
    """native_run_cmd must be a string; non-string values raise ConfigError."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n    native_run_cmd: 42\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="native_run_cmd must be a string"):
        load(p)


def test_repo_native_run_cmd_unknown_key_not_warned(tmp_path: Path) -> None:
    """native_run_cmd is a known repo key — no unrecognised-key warning."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadrapost\n"
        "    github: acme/quadrapost\n"
        "    native_run_cmd: 'node src/main.ts --gui'\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [quadrapost]\n"
    )
    cfg = load(p)
    assert not any("native_run_cmd" in w for w in cfg.warnings)


# ── Repo.resolve_new_issue_guidance (#316) ───────────────────────────────────


def test_resolve_guidance_returns_default_when_none(tmp_path: Path) -> None:
    """When new_issue_guidance is None, a generic default is returned."""
    from coord.models import Repo

    repo = Repo(name="r", github="o/r", new_issue_guidance=None)
    guidance = repo.resolve_new_issue_guidance(tmp_path)
    assert "Title" in guidance
    assert "Acceptance" in guidance


def test_resolve_guidance_returns_inline_text(tmp_path: Path) -> None:
    """When the value doesn't look like a path, it is returned verbatim."""
    from coord.models import Repo

    text = "**Required:** Title (≤80 chars), What, Acceptance criteria"
    repo = Repo(name="r", github="o/r", new_issue_guidance=text)
    assert repo.resolve_new_issue_guidance(tmp_path) == text


def test_resolve_guidance_reads_file_when_path_exists(tmp_path: Path) -> None:
    """When the value is a path and the file exists, the file contents are returned."""
    from coord.models import Repo

    guidance_dir = tmp_path / "docs"
    guidance_dir.mkdir()
    (guidance_dir / "ISSUE_GUIDANCE.md").write_text("## Guidance\n- Step 1", encoding="utf-8")
    repo = Repo(name="r", github="o/r", new_issue_guidance="docs/ISSUE_GUIDANCE.md")
    result = repo.resolve_new_issue_guidance(tmp_path)
    assert "## Guidance" in result
    assert "Step 1" in result


def test_resolve_guidance_falls_back_to_inline_when_file_missing(tmp_path: Path) -> None:
    """When the value looks like a path but the file is absent, return the value verbatim."""
    from coord.models import Repo

    repo = Repo(name="r", github="o/r", new_issue_guidance="docs/MISSING.md")
    result = repo.resolve_new_issue_guidance(tmp_path)
    # File doesn't exist — value is returned as-is (path string).
    assert result == "docs/MISSING.md"


def test_resolve_guidance_txt_extension_treated_as_path(tmp_path: Path) -> None:
    """A .txt path is also resolved as a file."""
    from coord.models import Repo

    (tmp_path / "GUIDANCE.txt").write_text("Plain text guidance", encoding="utf-8")
    repo = Repo(name="r", github="o/r", new_issue_guidance="GUIDANCE.txt")
    result = repo.resolve_new_issue_guidance(tmp_path)
    assert result == "Plain text guidance"


def test_resolve_guidance_rejects_absolute_path(tmp_path: Path) -> None:
    """#316: an absolute path like `/etc/passwd.md` must not escape `repo_path`.

    `Path("/repo") / "/etc/passwd.md"` silently discards the base, so the
    repo-root confinement has to be enforced separately from the relative
    `../` check.  We expect the value to fall through to the inline branch
    rather than reading the absolute file.
    """
    from coord.models import Repo, _GUIDANCE_PATH_RE

    # Regex-level: absolute paths must not match the path-shaped pattern.
    assert not _GUIDANCE_PATH_RE.match("/etc/passwd.md")
    assert not _GUIDANCE_PATH_RE.match("/home/user/file.md")
    assert not _GUIDANCE_PATH_RE.match("\\windows\\system32\\config.md")

    # Behaviour: even if a future regex regression let the value through, the
    # `Path.resolve()` containment check inside `resolve_new_issue_guidance`
    # still prevents reading the absolute file.  Verify the public method
    # returns the value verbatim (inline-text path) rather than file contents.
    repo = Repo(name="r", github="o/r", new_issue_guidance="/etc/hostname.md")
    result = repo.resolve_new_issue_guidance(tmp_path)
    assert result == "/etc/hostname.md"


def test_resolve_guidance_rejects_symlink_escape(tmp_path: Path) -> None:
    """#316: a symlink under `repo_path` pointing outside must not be read.

    The `Path.resolve()` + `relative_to(base)` check inside
    `resolve_new_issue_guidance` catches symlink escapes that the regex alone
    cannot see.
    """
    from coord.models import Repo

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "SECRET.md"
    secret.write_text("top secret", encoding="utf-8")

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    link = repo_root / "leak.md"
    try:
        link.symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported on this platform")

    repo = Repo(name="r", github="o/r", new_issue_guidance="leak.md")
    result = repo.resolve_new_issue_guidance(repo_root)
    # Symlink resolves outside repo_root — treated as inline, NOT read.
    assert "top secret" not in result
    assert result == "leak.md"


def test_new_issue_guidance_loaded_from_config(tmp_path: Path) -> None:
    """new_issue_guidance is parsed from coordinator.yml and stored on Repo."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: acme/api\n"
        "    new_issue_guidance: 'Title, What, Acceptance'\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").new_issue_guidance == "Title, What, Acceptance"


def test_new_issue_guidance_non_string_rejected(tmp_path: Path) -> None:
    """new_issue_guidance must be a string; non-string raises ConfigError."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n    new_issue_guidance: 42\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="new_issue_guidance must be a string"):
        load(p)


# ── providers block (#323) ────────────────────────────────────────────────────


_MIN_CONFIG = (
    "repos:\n"
    "  - name: api\n    github: a/a\n"
    "machines:\n"
    "  - name: m\n    host: h\n    repos: [api]\n"
)


def test_providers_absent_block_defaults() -> None:
    """When 'providers' is absent, default='claude' and implicit 'claude' entry present."""
    cfg = ProvidersConfig()
    assert cfg.default == "claude"
    assert "claude" in cfg.definitions
    assert cfg.definitions["claude"].type == "claude"


def test_providers_absent_in_config_file(tmp_path: Path) -> None:
    """Loading a config without a 'providers' block produces the same defaults."""
    p = tmp_path / "coordinator.yml"
    p.write_text(_MIN_CONFIG)
    cfg = load(p)
    assert cfg.providers.default == "claude"
    assert "claude" in cfg.providers.definitions
    assert cfg.providers.definitions["claude"].type == "claude"


def test_providers_explicit_default_overrides_claude(tmp_path: Path) -> None:
    """providers.default can override the default provider name."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  default: fast-claude\n"
        "  definitions:\n"
        "    fast-claude:\n"
        "      type: claude\n"
        "      binary: fast-claude-cli\n"
    )
    cfg = load(p)
    assert cfg.providers.default == "fast-claude"
    defn = cfg.providers.definitions["fast-claude"]
    assert defn.type == "claude"
    assert defn.binary == "fast-claude-cli"


def test_providers_all_fields_parsed(tmp_path: Path) -> None:
    """All ProviderDef fields are parsed and stored correctly."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    my-provider:\n"
        "      type: claude\n"
        "      binary: /usr/local/bin/claude\n"
        "      model: sonnet\n"
        "      attach_url: http://localhost:9999\n"
        "      env:\n"
        "        FOO: bar\n"
        "        BAZ: qux\n"
        "      extra_args:\n"
        "        - --dangerously-skip-permissions\n"
        "        - --max-turns\n"
        "        - '100'\n"
    )
    cfg = load(p)
    defn = cfg.providers.definitions["my-provider"]
    assert defn.type == "claude"
    assert defn.binary == "/usr/local/bin/claude"
    assert defn.model == "sonnet"
    assert defn.attach_url == "http://localhost:9999"
    assert defn.env == {"FOO": "bar", "BAZ": "qux"}
    assert defn.extra_args == ["--dangerously-skip-permissions", "--max-turns", "100"]


def test_providers_env_var_expansion(tmp_path: Path, monkeypatch) -> None:
    """${VAR} placeholders in env values are expanded from os.environ."""
    monkeypatch.setenv("COORD_TEST_TOKEN", "secret-token-xyz")
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    remote:\n"
        "      type: claude\n"
        "      env:\n"
        "        API_TOKEN: '${COORD_TEST_TOKEN}'\n"
        "        STATIC_VAL: plain-value\n"
    )
    cfg = load(p)
    env = cfg.providers.definitions["remote"].env
    assert env["API_TOKEN"] == "secret-token-xyz"
    assert env["STATIC_VAL"] == "plain-value"


def test_providers_env_var_expansion_unset_var_left_as_is(tmp_path: Path, monkeypatch) -> None:
    """When ${VAR} is not set in os.environ, the literal placeholder is kept."""
    monkeypatch.delenv("COORD_DEFINITELY_UNSET_VAR", raising=False)
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    p:\n"
        "      type: claude\n"
        "      env:\n"
        "        KEY: '${COORD_DEFINITELY_UNSET_VAR}'\n"
    )
    cfg = load(p)
    # Unset var → placeholder stays as-is
    assert cfg.providers.definitions["p"].env["KEY"] == "${COORD_DEFINITELY_UNSET_VAR}"


def test_providers_implicit_claude_always_present(tmp_path: Path) -> None:
    """Even when definitions is supplied without 'claude', the implicit entry is added."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    other:\n"
        "      type: claude\n"
    )
    cfg = load(p)
    assert "claude" in cfg.providers.definitions
    assert cfg.providers.definitions["claude"].type == "claude"


def test_providers_not_a_mapping_raises(tmp_path: Path) -> None:
    """'providers' must be a mapping; a list raises ConfigError."""
    p = tmp_path / "coordinator.yml"
    p.write_text(_MIN_CONFIG + "providers: [a, b]\n")
    with pytest.raises(ConfigError, match="providers.*mapping"):
        load(p)


def test_providers_default_non_string_raises(tmp_path: Path) -> None:
    """providers.default must be a non-empty string."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  default: 42\n"
    )
    with pytest.raises(ConfigError, match="providers.default must be a non-empty string"):
        load(p)


def test_providers_definition_missing_type_raises(tmp_path: Path) -> None:
    """Each definition must have a 'type' field."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    notype:\n"
        "      binary: claude-bin\n"
    )
    with pytest.raises(ConfigError, match="type is required"):
        load(p)


def test_providers_definition_env_non_string_value_raises(tmp_path: Path) -> None:
    """Env values must be strings."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    p:\n"
        "      type: claude\n"
        "      env:\n"
        "        KEY: 42\n"
    )
    with pytest.raises(ConfigError, match="env must map strings to strings"):
        load(p)


# ── providers.definitions[*].env OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX (#2321) ─


def test_providers_output_token_max_valid_value_accepted(tmp_path: Path) -> None:
    """A bare positive-integer string is accepted and stored verbatim."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    oc:\n"
        "      type: opencode\n"
        "      env:\n"
        "        OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX: '131072'\n"
    )
    cfg = load(p)
    env = cfg.providers.definitions["oc"].env
    assert env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] == "131072"


@pytest.mark.parametrize(
    "bad_value",
    [
        "131072 ",  # trailing whitespace — opencode's parser silently discards
        " 131072",  # leading whitespace
        "131_072",  # underscore digit-grouping — Number() coercion rejects
        "0",  # not > 0
        "-1",  # not > 0, has a sign
        "1.5",  # decimal point
        "unlimited",  # non-numeric
        "",  # empty
    ],
)
def test_providers_output_token_max_bad_value_raises(
    tmp_path: Path, bad_value: str
) -> None:
    """A value opencode's own parser would silently discard is rejected
    loudly at config-parse time (#2321) instead of silently reverting to
    the 32000 default with no warning."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    oc:\n"
        "      type: opencode\n"
        "      env:\n"
        f"        OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX: {bad_value!r}\n"
    )
    with pytest.raises(ConfigError, match="OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"):
        load(p)


def test_providers_output_token_max_absent_does_not_raise(tmp_path: Path) -> None:
    """Not setting the key at all is fine — env() supplies its own default."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    oc:\n"
        "      type: opencode\n"
    )
    cfg = load(p)
    assert "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX" not in cfg.providers.definitions["oc"].env


def test_providers_output_token_max_validated_after_var_expansion(
    tmp_path: Path, monkeypatch
) -> None:
    """The value is validated AFTER ${VAR} expansion — an expanded bad
    value is caught, not just a literal one."""
    monkeypatch.setenv("COORD_TEST_BAD_TOKEN_MAX", "not-a-number")
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    oc:\n"
        "      type: opencode\n"
        "      env:\n"
        "        OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX: '${COORD_TEST_BAD_TOKEN_MAX}'\n"
    )
    with pytest.raises(ConfigError, match="OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"):
        load(p)


def test_providers_extra_args_non_string_element_raises(tmp_path: Path) -> None:
    """extra_args elements must be strings."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    p:\n"
        "      type: claude\n"
        "      extra_args:\n"
        "        - 99\n"
    )
    with pytest.raises(ConfigError, match="extra_args must be a list of strings"):
        load(p)


# ── providers.labels (#1889) ──────────────────────────────────────────────────


def test_providers_labels_absent_defaults_to_empty(tmp_path: Path) -> None:
    """No 'labels' key -> ProvidersConfig.labels is an empty dict."""
    p = tmp_path / "coordinator.yml"
    p.write_text(_MIN_CONFIG)
    cfg = load(p)
    assert cfg.providers.labels == {}


def test_providers_labels_parsed_when_provider_defined(tmp_path: Path) -> None:
    """A label -> provider mapping is parsed when the provider is a known
    definition (implicit 'claude' or an explicit entry)."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    opencode:\n"
        "      type: opencode\n"
        "  labels:\n"
        "    harness:opencode: opencode\n"
        "    harness:claude: claude\n"
    )
    cfg = load(p)
    assert cfg.providers.labels == {
        "harness:opencode": "opencode",
        "harness:claude": "claude",
    }


def test_providers_labels_not_a_mapping_raises(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(_MIN_CONFIG + "providers:\n  labels: [a, b]\n")
    with pytest.raises(ConfigError, match="providers.labels must be a mapping"):
        load(p)


def test_providers_labels_non_string_value_raises(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  labels:\n"
        "    harness:opencode: 42\n"
    )
    with pytest.raises(ConfigError, match="providers.labels must be a mapping"):
        load(p)


def test_providers_labels_unknown_provider_raises(tmp_path: Path) -> None:
    """#1889 acceptance: a providers.labels value naming an undefined
    provider fails coord.config.load — the same parse-time posture
    reviews.provider uses (#1811), so a typo'd label mapping is a
    config-load error, not a 2am dispatch-time surprise."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  labels:\n"
        "    harness:totally-unregistered: totally-unregistered\n"
    )
    with pytest.raises(
        ConfigError, match="providers.labels references unknown provider"
    ):
        load(p)


def test_providers_labels_validated_against_own_block_definitions(tmp_path: Path) -> None:
    """A provider defined in the SAME providers: block (not just the
    implicit 'claude') is a valid labels target — labels are validated
    after definitions are parsed."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        _MIN_CONFIG
        + "providers:\n"
        "  definitions:\n"
        "    fast-claude:\n"
        "      type: claude\n"
        "  labels:\n"
        "    tier:small: fast-claude\n"
    )
    cfg = load(p)
    assert cfg.providers.labels == {"tier:small": "fast-claude"}


# ── Repo.provider (#323) ──────────────────────────────────────────────────────


def test_repo_provider_absent_defaults_to_none(tmp_path: Path) -> None:
    """When 'provider' is absent from a repo entry, Repo.provider is None."""
    p = tmp_path / "coordinator.yml"
    p.write_text(_MIN_CONFIG)
    cfg = load(p)
    assert cfg.repo("api").provider is None


def test_repo_provider_parsed(tmp_path: Path) -> None:
    """Repo.provider is parsed and stored when present."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    provider: fast-claude\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").provider == "fast-claude"


def test_repo_provider_non_string_raises(tmp_path: Path) -> None:
    """repos[i].provider must be a string when present."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n    provider: 42\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="provider must be a string"):
        load(p)


# ── ProvidersConfig standalone tests ─────────────────────────────────────────


def test_providers_config_default_constructor() -> None:
    """ProvidersConfig() produces default='claude' with implicit claude entry."""
    cfg = ProvidersConfig()
    assert cfg.default == "claude"
    assert "claude" in cfg.definitions
    assert isinstance(cfg.definitions["claude"], ProviderDef)
    assert cfg.definitions["claude"].type == "claude"


def test_providers_config_explicit_claude_entry_not_duplicated() -> None:
    """When 'claude' is supplied explicitly, __post_init__ does not add a second one."""
    custom_def = ProviderDef(type="claude", binary="my-claude")
    cfg = ProvidersConfig(definitions={"claude": custom_def})
    assert cfg.definitions["claude"] is custom_def


def test_provider_def_defaults() -> None:
    """ProviderDef optional fields default to None / empty."""
    defn = ProviderDef(type="claude")
    assert defn.binary is None
    assert defn.model is None
    assert defn.attach_url is None
    assert defn.env == {}
    assert defn.extra_args == []


# ── #920: merge.sibling_overlap_aging_hours ─────────────────────────────────

def test_merge_defaults() -> None:
    cfg = _parse_merge(None)
    assert cfg.auto_drain is False
    assert cfg.sibling_overlap_aging_hours == 24.0


def test_merge_sibling_overlap_aging_hours_parses() -> None:
    assert _parse_merge({"sibling_overlap_aging_hours": 6}).sibling_overlap_aging_hours == 6.0
    assert _parse_merge({"sibling_overlap_aging_hours": 0}).sibling_overlap_aging_hours == 0.0
    assert _parse_merge(
        {"sibling_overlap_aging_hours": 12.5}
    ).sibling_overlap_aging_hours == 12.5


def test_merge_sibling_overlap_aging_hours_rejects_negative() -> None:
    with pytest.raises(
        ConfigError, match="sibling_overlap_aging_hours must be a non-negative number"
    ):
        _parse_merge({"sibling_overlap_aging_hours": -1})


def test_merge_sibling_overlap_aging_hours_rejects_bool() -> None:
    with pytest.raises(
        ConfigError, match="sibling_overlap_aging_hours must be a non-negative number"
    ):
        _parse_merge({"sibling_overlap_aging_hours": True})


def test_merge_sibling_overlap_aging_hours_rejects_non_number() -> None:
    with pytest.raises(
        ConfigError, match="sibling_overlap_aging_hours must be a non-negative number"
    ):
        _parse_merge({"sibling_overlap_aging_hours": "lots"})


# ── #2829: merge.auto_revalidate ────────────────────────────────────────────

def test_merge_auto_revalidate_defaults() -> None:
    """An absent merge: block (or one that omits auto_revalidate) means the
    daemon never starts a suite run on its own -- byte-identical to today."""
    cfg = _parse_merge(None)
    assert cfg.auto_revalidate is False
    assert cfg.auto_revalidate_max_batch == 3


def test_merge_auto_revalidate_parses_true() -> None:
    assert _parse_merge({"auto_revalidate": True}).auto_revalidate is True
    assert _parse_merge({"auto_revalidate": False}).auto_revalidate is False


def test_merge_auto_revalidate_rejects_non_bool() -> None:
    with pytest.raises(ConfigError, match="merge.auto_revalidate must be a boolean"):
        _parse_merge({"auto_revalidate": "true"})


def test_merge_auto_revalidate_max_batch_parses() -> None:
    assert _parse_merge({"auto_revalidate_max_batch": 1}).auto_revalidate_max_batch == 1
    assert _parse_merge({"auto_revalidate_max_batch": 5}).auto_revalidate_max_batch == 5


def test_merge_auto_revalidate_max_batch_rejects_non_positive() -> None:
    with pytest.raises(
        ConfigError, match="auto_revalidate_max_batch must be a positive integer"
    ):
        _parse_merge({"auto_revalidate_max_batch": 0})


def test_merge_auto_revalidate_max_batch_rejects_bool() -> None:
    with pytest.raises(
        ConfigError, match="auto_revalidate_max_batch must be a positive integer"
    ):
        _parse_merge({"auto_revalidate_max_batch": True})


def test_merge_auto_revalidate_max_batch_rejects_non_int() -> None:
    with pytest.raises(
        ConfigError, match="auto_revalidate_max_batch must be a positive integer"
    ):
        _parse_merge({"auto_revalidate_max_batch": "lots"})


# ── #827: store.backend / store.dsn ──────────────────────────────────────────


def test_store_defaults_to_sqlite_with_no_dsn() -> None:
    """Absent `store:` block == today's behaviour, byte-for-byte: SQLite,
    with `coord.db` resolving its own default path independently."""
    cfg = _parse_store(None)
    assert cfg == StoreConfig(backend="sqlite", dsn=None)


def test_store_explicit_sqlite_backend_needs_no_dsn() -> None:
    cfg = _parse_store({"backend": "sqlite"})
    assert cfg.backend == "sqlite"
    assert cfg.dsn is None


def test_store_postgres_backend_with_dsn_parses() -> None:
    cfg = _parse_store({"backend": "postgres", "dsn": "postgresql://user:pw@host:5432/db"})
    assert cfg.backend == "postgres"
    assert cfg.dsn == "postgresql://user:pw@host:5432/db"


def test_store_postgres_backend_without_dsn_rejected() -> None:
    with pytest.raises(ConfigError, match="store.dsn is required when store.backend is 'postgres'"):
        _parse_store({"backend": "postgres"})


def test_store_rejects_unknown_backend() -> None:
    with pytest.raises(ConfigError, match="store.backend must be one of"):
        _parse_store({"backend": "mysql"})


def test_store_rejects_non_string_backend() -> None:
    with pytest.raises(ConfigError, match="store.backend must be one of"):
        _parse_store({"backend": 1})


def test_store_rejects_empty_dsn() -> None:
    with pytest.raises(ConfigError, match="store.dsn must be a non-empty string"):
        _parse_store({"backend": "postgres", "dsn": ""})


def test_store_rejects_non_string_dsn() -> None:
    with pytest.raises(ConfigError, match="store.dsn must be a non-empty string"):
        _parse_store({"backend": "postgres", "dsn": 123})


def test_store_rejects_non_mapping() -> None:
    with pytest.raises(ConfigError, match="'store' must be a mapping"):
        _parse_store(["backend", "postgres"])


def test_store_dsn_ignored_when_backend_is_sqlite() -> None:
    """`dsn` is only consulted when `backend: postgres` (see StoreConfig's
    docstring) -- setting it alongside `backend: sqlite` is accepted, not an
    error, and simply carried through unused."""
    cfg = _parse_store({"backend": "sqlite", "dsn": "postgresql://unused@host/db"})
    assert cfg.backend == "sqlite"
    assert cfg.dsn == "postgresql://unused@host/db"


def test_full_config_wires_store_block_through(tmp_path: Path) -> None:
    """End-to-end: `store:` in a real coordinator.yml reaches `Config.store`
    via `load()`, not just the `_parse_store` unit."""
    config_path = tmp_path / "coordinator.yml"
    config_path.write_text(
        "repos:\n  - name: a\n    github: x/a\n"
        "machines:\n  - name: m\n    host: h\n    repos: [a]\n"
        "store:\n  backend: postgres\n  dsn: postgresql://user@host/db\n"
    )
    cfg = load(config_path)
    assert cfg.store == StoreConfig(backend="postgres", dsn="postgresql://user@host/db")


def test_full_config_defaults_store_when_block_absent(valid_config_path: Path) -> None:
    cfg = load(valid_config_path)
    assert cfg.store == StoreConfig()


# ── smoke_tests.capability_rules[].command (#3056) ──────────────────────────


def _write_smoke_config(tmp_path: Path, capability_rules_yaml: str) -> Path:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n"
        "    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n"
        "    host: dell64.tail\n"
        "    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  capability_rules:\n" + capability_rules_yaml
    )
    return p


def test_capability_rule_command_absent_is_none(tmp_path: Path) -> None:
    """No `command` key: byte-identical to pre-#3056 — the rule only routes."""
    cfg = load(
        _write_smoke_config(
            tmp_path,
            "    - files: ['src/win/']\n      requires: [windows]\n",
        )
    )
    rule = cfg.smoke_tests.capability_rules[0]
    assert rule.files == ["src/win/"]
    assert rule.requires == ["windows"]
    assert rule.command is None


def test_capability_rule_command_round_trips(tmp_path: Path) -> None:
    cfg = load(
        _write_smoke_config(
            tmp_path,
            "    - files: ['src/win/']\n"
            "      requires: [windows]\n"
            "      command: 'cargo xwin test --target x86_64-pc-windows-msvc'\n",
        )
    )
    rule = cfg.smoke_tests.capability_rules[0]
    assert rule.command == "cargo xwin test --target x86_64-pc-windows-msvc"


def test_capability_rule_command_rejects_non_string(tmp_path: Path) -> None:
    with pytest.raises(
        ConfigError,
        match=r"capability_rules\[0\]\.command must be a string",
    ):
        load(
            _write_smoke_config(
                tmp_path,
                "    - files: ['src/win/']\n"
                "      requires: [windows]\n"
                "      command: 42\n",
            )
        )


def test_capability_rule_command_rejects_empty_string(tmp_path: Path) -> None:
    with pytest.raises(
        ConfigError,
        match=r"capability_rules\[0\]\.command must be non-empty",
    ):
        load(
            _write_smoke_config(
                tmp_path,
                "    - files: ['src/win/']\n"
                "      requires: [windows]\n"
                "      command: ''\n",
            )
        )


def test_capability_rule_command_rejects_whitespace_only_string(
    tmp_path: Path,
) -> None:
    with pytest.raises(
        ConfigError,
        match=r"capability_rules\[0\]\.command must be non-empty",
    ):
        load(
            _write_smoke_config(
                tmp_path,
                "    - files: ['src/win/']\n"
                "      requires: [windows]\n"
                "      command: '   '\n",
            )
        )


def test_capability_rule_command_index_named_for_second_rule(tmp_path: Path) -> None:
    """Index in the error message matches the rule's position, so a config
    with several rules points the operator at the right one."""
    with pytest.raises(
        ConfigError,
        match=r"capability_rules\[1\]\.command must be a string",
    ):
        load(
            _write_smoke_config(
                tmp_path,
                "    - files: ['src/gtk/']\n"
                "      requires: [gtk]\n"
                "    - files: ['src/win/']\n"
                "      requires: [windows]\n"
                "      command: false\n",
            )
        )


# ── smoke_tests.capability_rules[].platforms (#3581) ────────────────────────


def test_capability_rule_platforms_absent_defaults_to_empty(tmp_path: Path) -> None:
    """A rule that never sets `platforms` behaves exactly as before #3581."""
    cfg = load(
        _write_smoke_config(
            tmp_path,
            "    - files: ['src/win/']\n      requires: [windows]\n",
        )
    )
    assert cfg.smoke_tests.capability_rules[0].platforms == []


def test_capability_rule_platforms_round_trips(tmp_path: Path) -> None:
    cfg = load(
        _write_smoke_config(
            tmp_path,
            "    - files: ['tui/']\n"
            "      requires: [rust]\n"
            "      platforms: [linux, macos]\n",
        )
    )
    rule = cfg.smoke_tests.capability_rules[0]
    assert rule.requires == ["rust"]
    assert rule.platforms == ["linux", "macos"]


def test_capability_rule_platforms_rejects_non_list(tmp_path: Path) -> None:
    with pytest.raises(
        ConfigError,
        match=r"capability_rules\[0\]\.platforms must be a list of strings",
    ):
        load(
            _write_smoke_config(
                tmp_path,
                "    - files: ['tui/']\n"
                "      requires: [rust]\n"
                "      platforms: macos\n",
            )
        )


def test_capability_rule_platforms_rejects_non_string_entries(tmp_path: Path) -> None:
    with pytest.raises(
        ConfigError,
        match=r"capability_rules\[0\]\.platforms must be a list of strings",
    ):
        load(
            _write_smoke_config(
                tmp_path,
                "    - files: ['tui/']\n"
                "      requires: [rust]\n"
                "      platforms: [42]\n",
            )
        )


def test_capability_rule_requires_optional_when_platforms_set(tmp_path: Path) -> None:
    """#3581 relaxes the old "requires is always mandatory" rule — a rule
    naming only `platforms` (each OS name IS a capability requirement) is
    valid without a separate `requires` list."""
    cfg = load(
        _write_smoke_config(
            tmp_path,
            "    - files: ['tui/']\n"
            "      platforms: [linux, macos]\n",
        )
    )
    rule = cfg.smoke_tests.capability_rules[0]
    assert rule.requires == []
    assert rule.platforms == ["linux", "macos"]


def test_capability_rule_rejects_neither_requires_nor_platforms(tmp_path: Path) -> None:
    with pytest.raises(
        ConfigError,
        match=r"capability_rules\[0\] must set 'requires' and/or 'platforms'",
    ):
        load(_write_smoke_config(tmp_path, "    - files: ['tui/']\n"))


# ── smoke_tests.native_execution_capabilities (#3455) ───────────────────────


def test_native_execution_capabilities_defaults_to_windows(tmp_path: Path) -> None:
    """#3455: the default must cover the incident this exists for
    (quadraui#1077, a WSL-hosted `windows` declaration) without any operator
    action — every pre-#3455 `coordinator.yml` gets this for free."""
    cfg = load(
        _write_smoke_config(
            tmp_path,
            "    - files: ['src/win/']\n      requires: [windows]\n",
        )
    )
    assert cfg.smoke_tests.native_execution_capabilities == ["windows"]


def test_native_execution_capabilities_round_trips(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  native_execution_capabilities: [windows, macos]\n"
    )
    cfg = load(p)
    assert cfg.smoke_tests.native_execution_capabilities == ["windows", "macos"]


def test_native_execution_capabilities_rejects_non_list(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  native_execution_capabilities: windows\n"
    )
    with pytest.raises(
        ConfigError,
        match="native_execution_capabilities must be a list of strings",
    ):
        load(p)


def test_native_execution_capabilities_rejects_non_string_entries(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  native_execution_capabilities: [42]\n"
    )
    with pytest.raises(
        ConfigError,
        match="native_execution_capabilities must be a list of strings",
    ):
        load(p)


# ── smoke_tests.max_load_per_core / reserve_sole_capability_hosts (#4130) ──


def test_max_load_per_core_defaults_to_none(tmp_path: Path) -> None:
    cfg = load(
        _write_smoke_config(
            tmp_path,
            "    - files: ['src/win/']\n      requires: [windows]\n",
        )
    )
    assert cfg.smoke_tests.max_load_per_core is None


def test_max_load_per_core_round_trips(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  max_load_per_core: 1.5\n"
    )
    cfg = load(p)
    assert cfg.smoke_tests.max_load_per_core == 1.5


def test_max_load_per_core_rejects_non_positive(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  max_load_per_core: 0\n"
    )
    with pytest.raises(ConfigError, match="max_load_per_core must be a positive number"):
        load(p)


def test_reserve_sole_capability_hosts_defaults_to_true(tmp_path: Path) -> None:
    cfg = load(
        _write_smoke_config(
            tmp_path,
            "    - files: ['src/win/']\n      requires: [windows]\n",
        )
    )
    assert cfg.smoke_tests.reserve_sole_capability_hosts is True


def test_reserve_sole_capability_hosts_round_trips_false(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  reserve_sole_capability_hosts: false\n"
    )
    cfg = load(p)
    assert cfg.smoke_tests.reserve_sole_capability_hosts is False


def test_reserve_sole_capability_hosts_rejects_non_bool(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  reserve_sole_capability_hosts: yes-please\n"
    )
    with pytest.raises(ConfigError, match="reserve_sole_capability_hosts must be a boolean"):
        load(p)


# ── smoke_tests.command_stages (#3696) ──────────────────────────────────────


def test_command_stages_absent_defaults_to_empty(tmp_path: Path) -> None:
    """A repo that hasn't opted into stage decomposition behaves exactly as
    before #3696 — `command_stages` is empty, so `resolve_stage_command`
    always returns `None` and nothing changes."""
    cfg = load(
        _write_smoke_config(
            tmp_path,
            "    - files: ['src/win/']\n      requires: [windows]\n",
        )
    )
    assert cfg.smoke_tests.command_stages == ()


def test_command_stages_round_trips(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages:\n"
        "    - name: build-gtk\n"
        "      command: cargo build --features gtk\n"
        "      requires: [gtk]\n"
        "    - name: build-win\n"
        "      command: cargo build --features win\n"
        "      requires: [windows]\n"
    )
    cfg = load(p)
    stages = cfg.smoke_tests.command_stages
    assert [s.name for s in stages] == ["build-gtk", "build-win"]
    assert stages[0].command == "cargo build --features gtk"
    assert stages[0].requires == ("gtk",)
    assert stages[1].requires == ("windows",)


def test_command_stages_requires_optional_defaults_to_empty_tuple(
    tmp_path: Path,
) -> None:
    """A stage with no `requires` (e.g. a shared lint step) is valid and
    lands on the first partition in every fan-out (#3696)."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages:\n"
        "    - name: lint\n"
        "      command: make lint\n"
    )
    cfg = load(p)
    assert cfg.smoke_tests.command_stages[0].requires == ()


def test_command_stages_rejects_non_list(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages: lint\n"
    )
    with pytest.raises(
        ConfigError, match="smoke_tests.command_stages must be a list"
    ):
        load(p)


def test_command_stages_rejects_non_mapping_entry(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages:\n"
        "    - lint\n"
    )
    with pytest.raises(
        ConfigError,
        match=r"smoke_tests\.command_stages\[0\] must be a mapping",
    ):
        load(p)


def test_command_stages_rejects_missing_name(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages:\n"
        "    - command: make lint\n"
    )
    with pytest.raises(
        ConfigError,
        match=r"smoke_tests\.command_stages\[0\]\.name must be a non-empty string",
    ):
        load(p)


def test_command_stages_rejects_empty_name(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages:\n"
        "    - name: ''\n      command: make lint\n"
    )
    with pytest.raises(
        ConfigError,
        match=r"smoke_tests\.command_stages\[0\]\.name must be a non-empty string",
    ):
        load(p)


def test_command_stages_rejects_duplicate_name(tmp_path: Path) -> None:
    """Index in the error message points at the SECOND occurrence, where the
    duplicate was detected."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages:\n"
        "    - name: build\n      command: make build\n"
        "    - name: build\n      command: make build-again\n"
    )
    with pytest.raises(
        ConfigError,
        match=r"smoke_tests\.command_stages\[1\]\.name 'build' is duplicated",
    ):
        load(p)


def test_command_stages_rejects_missing_command(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages:\n"
        "    - name: lint\n"
    )
    with pytest.raises(
        ConfigError,
        match=r"smoke_tests\.command_stages\[0\]\.command must be a non-empty string",
    ):
        load(p)


def test_command_stages_rejects_empty_command(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages:\n"
        "    - name: lint\n      command: '   '\n"
    )
    with pytest.raises(
        ConfigError,
        match=r"smoke_tests\.command_stages\[0\]\.command must be a non-empty string",
    ):
        load(p)


def test_command_stages_rejects_non_list_requires(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages:\n"
        "    - name: build-win\n      command: make build\n      requires: windows\n"
    )
    with pytest.raises(
        ConfigError,
        match=r"smoke_tests\.command_stages\[0\]\.requires must be a list of strings",
    ):
        load(p)


def test_command_stages_rejects_non_string_requires_entries(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: quadraui\n    github: acme/quadraui\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [quadraui]\n"
        "smoke_tests:\n"
        "  command_stages:\n"
        "    - name: build-win\n      command: make build\n      requires: [42]\n"
    )
    with pytest.raises(
        ConfigError,
        match=r"smoke_tests\.command_stages\[0\]\.requires must be a list of strings",
    ):
        load(p)


def test_native_execution_capability_naming_helper() -> None:
    """Single source of truth for the `<cap>-native` convention — mirrors
    `provider_capability`'s `provider:<type>` (#1711)."""
    assert native_execution_capability("windows") == "windows-native"
    assert native_execution_capability("macos") == "macos-native"


# ── is_native_visible (#4285) ───────────────────────────────────────────────


def test_is_native_visible_false_with_no_signal() -> None:
    """No native_run_cmd, no matching diff — not native-visible."""
    assert not is_native_visible(native_run_cmd=None)


def test_is_native_visible_true_on_issue_text_signal() -> None:
    """(a): repo has a native run command AND the issue body says native."""
    assert is_native_visible(
        native_run_cmd="node src/main.ts --gui",
        issue_body="The Send button is off-screen on macOS native.",
    )


def test_is_native_visible_true_on_label_signal() -> None:
    """(a): the native/GUI mention can come from a label instead of the body."""
    assert is_native_visible(
        native_run_cmd="node src/main.ts --gui",
        issue_body="Send button overflows.",
        labels=["bug", "gui"],
    )


def test_is_native_visible_false_without_native_run_cmd() -> None:
    """(a) requires BOTH signals — issue text alone is not enough when the
    repo has no declared native run command."""
    assert not is_native_visible(
        native_run_cmd=None,
        issue_body="Broken on macOS native with --gui.",
    )


def test_is_native_visible_false_without_native_keyword() -> None:
    """(a) requires BOTH signals — a native_run_cmd alone, with issue text
    that never says native/GUI, is not enough."""
    assert not is_native_visible(
        native_run_cmd="node src/main.ts --gui",
        issue_body="Fix the off-by-one in the pagination helper.",
    )


def test_is_native_visible_keyword_match_is_word_bounded() -> None:
    """"linguist" contains the substring "gui" but must not match — only
    the whole word "gui" (or a literal `--gui` flag) counts."""
    assert not is_native_visible(
        native_run_cmd="node src/main.ts --gui",
        issue_body="Rewrite the linguistics helper module.",
    )


def test_is_native_visible_true_on_diff_shape_signal() -> None:
    """(b): the diff touches a path a capability_rules entry already
    routes to a native-UI capability — no issue text needed at all."""
    assert is_native_visible(
        native_run_cmd=None,
        diff_paths=["src/macos/backend.rs"],
        capability_rules=[SmokeRule(files=["src/macos/"], requires=["macos"])],
    )


def test_is_native_visible_true_on_diff_shape_signal_gtk() -> None:
    """Same (b) signal, via a gtk-tagged rule instead of macos."""
    assert is_native_visible(
        native_run_cmd=None,
        diff_paths=["src/gtk/render.c"],
        capability_rules=[SmokeRule(files=["src/gtk/"], requires=["gtk"])],
    )


def test_is_native_visible_true_on_diff_shape_signal_windows() -> None:
    """Same (b) signal, via a windows-tagged rule instead of macos."""
    assert is_native_visible(
        native_run_cmd=None,
        diff_paths=["src/win/backend.rs"],
        capability_rules=[SmokeRule(files=["src/win/"], requires=["windows"])],
    )


def test_is_native_visible_true_on_diff_shape_signal_win_alias() -> None:
    """(b): a rule spelled with the short `win` alias (the exact shape
    docs/WSL_WINDOWS_WORKER.md tells operators to add — `src/win/` ->
    `requires: [win]`) is normalized onto `windows` before the
    native-capability check, so it is still detected."""
    assert is_native_visible(
        native_run_cmd=None,
        diff_paths=["src/win/backend.rs"],
        capability_rules=[SmokeRule(files=["src/win/"], requires=["win"])],
    )


def test_is_native_visible_true_on_diff_shape_signal_mac_alias() -> None:
    """(b): same alias normalization, via the short `mac` spelling."""
    assert is_native_visible(
        native_run_cmd=None,
        diff_paths=["src/macos/backend.rs"],
        capability_rules=[SmokeRule(files=["src/macos/"], requires=["mac"])],
    )


def test_is_native_visible_false_when_diff_misses_the_rule() -> None:
    """(b): a touched path outside any rule's `files` prefix is not
    native-visible even though a native rule exists in the config."""
    assert not is_native_visible(
        native_run_cmd=None,
        diff_paths=["src/cli.py"],
        capability_rules=[SmokeRule(files=["src/macos/"], requires=["macos"])],
    )


def test_is_native_visible_false_when_matched_rule_is_not_native() -> None:
    """(b): a matched rule whose capability is NOT in
    KNOWN_BACKEND_CAPABILITIES (e.g. a generic "linux" build requirement)
    is not native-visible."""
    assert not is_native_visible(
        native_run_cmd=None,
        diff_paths=["src/linux/backend.rs"],
        capability_rules=[SmokeRule(files=["src/linux/"], requires=["linux"])],
    )


# ── #3440: resolve_local_machine — the single shared "is this host local?"
# resolver. The macmini incident: OS hostname (`johns-mac-mini`, macOS's
# default) matches neither `name: macmini` nor the `macmini` label of
# `host: macmini.tailf46ef8.ts.net`, so the pre-#3440 hostname comparison
# alone resolved to "remote" and `coord assign --interactive` SSHed to
# itself. ────────────────────────────────────────────────────────────────


def _macmini_config_yaml(*, local_hostnames: bool = False) -> str:
    alias_line = "    local_hostnames: [johns-mac-mini]\n" if local_hostnames else ""
    return (
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: macmini\n    host: macmini.tailf46ef8.ts.net\n    repos: [api]\n"
        f"{alias_line}"
        "  - name: other\n    host: other.tailnet\n    repos: [api]\n"
    )


def test_local_hostnames_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(_macmini_config_yaml(local_hostnames=True))
    cfg = load(p)
    by_name = {m.name: m for m in cfg.machines}
    assert by_name["macmini"].local_hostnames == ["johns-mac-mini"]
    assert by_name["other"].local_hostnames == []


def test_local_hostnames_defaults_to_empty_list(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(_macmini_config_yaml(local_hostnames=False))
    cfg = load(p)
    assert cfg.machines[0].local_hostnames == []


def test_local_hostnames_rejects_non_list(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n    local_hostnames: \"nope\"\n"
    )
    with pytest.raises(ConfigError, match="local_hostnames must be a list of strings"):
        load(p)


def test_resolve_local_machine_via_alias_arm(tmp_path: Path, monkeypatch) -> None:
    """The macmini shape resolves to local via the `local_hostnames:` alias
    arm — with `tailscale` unavailable, proving the alias arm alone is
    sufficient and doesn't depend on the Tailscale tier."""
    p = tmp_path / "coordinator.yml"
    p.write_text(_macmini_config_yaml(local_hostnames=True))
    cfg = load(p)
    monkeypatch.setattr("coord.config._local_short_hostname", lambda: "johns-mac-mini")
    monkeypatch.setattr("coord.config._tailscale_self_dns_name", lambda **kw: None)

    resolved = resolve_local_machine(cfg)

    assert resolved is not None
    assert resolved.name == "macmini"


def test_resolve_local_machine_via_tailscale_arm(tmp_path: Path, monkeypatch) -> None:
    """The macmini shape (no alias configured) resolves to local via the
    Tailscale-identity arm: `Self.DNSName` equals `host:` exactly, which
    neither `name` nor the OS short hostname can."""
    p = tmp_path / "coordinator.yml"
    p.write_text(_macmini_config_yaml(local_hostnames=False))
    cfg = load(p)
    monkeypatch.setattr("coord.config._local_short_hostname", lambda: "johns-mac-mini")
    monkeypatch.setattr(
        "coord.config._tailscale_self_dns_name",
        lambda **kw: "macmini.tailf46ef8.ts.net",
    )

    resolved = resolve_local_machine(cfg)

    assert resolved is not None
    assert resolved.name == "macmini"


def test_resolve_local_machine_returns_none_with_no_signal(
    tmp_path: Path, monkeypatch
) -> None:
    """The gate must be able to fail: no alias, no Tailscale match, and an
    OS hostname that matches nothing — `resolve_local_machine` must say
    "unknown", never guess local or remote."""
    p = tmp_path / "coordinator.yml"
    p.write_text(_macmini_config_yaml(local_hostnames=False))
    cfg = load(p)
    monkeypatch.setattr("coord.config._local_short_hostname", lambda: "johns-mac-mini")
    monkeypatch.setattr("coord.config._tailscale_self_dns_name", lambda **kw: None)

    assert resolve_local_machine(cfg) is None


def test_resolve_local_machine_hostname_fallback_unchanged(
    tmp_path: Path, monkeypatch
) -> None:
    """The pre-#3440 behaviour — OS short hostname == machine name — still
    resolves for a normal fleet machine with no alias and no Tailscale
    match."""
    p = tmp_path / "coordinator.yml"
    p.write_text(_macmini_config_yaml(local_hostnames=False))
    cfg = load(p)
    monkeypatch.setattr("coord.config._local_short_hostname", lambda: "other")
    monkeypatch.setattr("coord.config._tailscale_self_dns_name", lambda **kw: None)

    resolved = resolve_local_machine(cfg)

    assert resolved is not None
    assert resolved.name == "other"


def test_resolve_local_machine_env_override_last_resort(
    tmp_path: Path, monkeypatch
) -> None:
    """`$COORD_LOCAL_MACHINE` (or *env*'s override) is the last-resort
    escape hatch for when none of the alias/Tailscale/hostname tiers can
    match at all."""
    p = tmp_path / "coordinator.yml"
    p.write_text(_macmini_config_yaml(local_hostnames=False))
    cfg = load(p)
    monkeypatch.setattr("coord.config._local_short_hostname", lambda: "totally-unrelated")
    monkeypatch.setattr("coord.config._tailscale_self_dns_name", lambda **kw: None)

    resolved = resolve_local_machine(cfg, env={"COORD_LOCAL_MACHINE": "macmini"})

    assert resolved is not None
    assert resolved.name == "macmini"


def test_resolve_local_machine_no_machines_is_none() -> None:
    assert resolve_local_machine(SimpleNamespace(machines=[])) is None


class TestTailscaleSelfDnsName:
    """The real probe itself, driven hermetically by stubbing
    `subprocess.run` rather than the probe function."""

    @pytest.fixture(autouse=True)
    def _real_tailscale_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Undo `tests/conftest.py`'s global `_no_real_tailscale_probe` stub
        for this class only.

        That stub keeps the rest of the suite from shelling out to a real
        `tailscale` binary via `resolve_local_machine`'s third tier. This
        class is the one place that must exercise the real function, and it
        does so hermetically by patching `config.subprocess.run`. A
        class-level autouse fixture is instantiated after the conftest-level
        one of the same scope, so this re-patch wins — same escape hatch as
        `tests/test_network.py::TestClaudeCredentialReachable`.
        """
        monkeypatch.setattr(
            coord_config, "_tailscale_self_dns_name", _REAL_TAILSCALE_SELF_DNS
        )

    def test_the_global_stub_is_overridden_here(self) -> None:
        """Guard the fixture above: if conftest's autouse stub ever won the
        ordering race, every test in this class would be asserting against
        `lambda **kw: None` and passing for the wrong reason."""
        assert coord_config._tailscale_self_dns_name is _REAL_TAILSCALE_SELF_DNS

    def test_degrades_quietly_when_binary_absent(self, monkeypatch) -> None:
        """#3440: `tailscale` missing must never raise — it's an optional
        identity signal, not a hard dependency."""

        def _raise(*args, **kwargs):
            raise FileNotFoundError("no such file or directory: 'tailscale'")

        monkeypatch.setattr("coord.config.subprocess.run", _raise)

        assert coord_config._tailscale_self_dns_name() is None

    def test_degrades_quietly_on_bad_json(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.config.subprocess.run",
            lambda *a, **kw: SimpleNamespace(returncode=0, stdout="not json"),
        )

        assert coord_config._tailscale_self_dns_name() is None

    def test_parses_self_dns_name(self, monkeypatch) -> None:
        payload = json.dumps({"Self": {"DNSName": "macmini.tailf46ef8.ts.net."}})
        monkeypatch.setattr(
            "coord.config.subprocess.run",
            lambda *a, **kw: SimpleNamespace(returncode=0, stdout=payload),
        )

        assert (
            coord_config._tailscale_self_dns_name() == "macmini.tailf46ef8.ts.net"
        )


class TestTailscaleSelfDnsCache:
    """#3440: `resolve_local_machine` runs on a timer in `coord serve`, so
    its Tailscale tier is memoized. A success is a stable fact and is cached
    for the process; a failure is a fact about the last few seconds only and
    must expire, or a daemon that started before `tailscaled` came up would
    be permanently, uncontradictably wrong about its own identity."""

    def _counting_probe(self, answer: str | None) -> tuple[object, list[int]]:
        calls: list[int] = []

        def probe(**_kw):
            calls.append(1)
            return answer

        return probe, calls

    def test_successful_answer_is_probed_once(self, monkeypatch) -> None:
        probe, calls = self._counting_probe("macmini.tailf46ef8.ts.net")
        monkeypatch.setattr(coord_config, "_tailscale_self_dns_name", probe)

        first = coord_config._cached_tailscale_self_dns_name(now=0.0)
        later = coord_config._cached_tailscale_self_dns_name(now=10_000.0)

        assert first == later == "macmini.tailf46ef8.ts.net"
        assert len(calls) == 1, "a stable identity must not be re-probed"

    def test_failed_probe_is_retried_after_the_negative_ttl(self, monkeypatch) -> None:
        probe, calls = self._counting_probe(None)
        monkeypatch.setattr(coord_config, "_tailscale_self_dns_name", probe)

        assert coord_config._cached_tailscale_self_dns_name(now=0.0) is None
        # Still inside the TTL: the miss is remembered, not re-probed.
        assert coord_config._cached_tailscale_self_dns_name(now=1.0) is None
        assert len(calls) == 1

        # Past the TTL, and `tailscaled` is up now — the cached negative must
        # not survive as a permanent verdict.
        monkeypatch.setattr(
            coord_config,
            "_tailscale_self_dns_name",
            lambda **kw: "macmini.tailf46ef8.ts.net",
        )
        assert (
            coord_config._cached_tailscale_self_dns_name(
                now=coord_config.TS_SELF_DNS_NEGATIVE_TTL + 1.0
            )
            == "macmini.tailf46ef8.ts.net"
        )

    def test_resolver_recovers_once_the_probe_starts_answering(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """End to end through the public resolver: a host whose first probe
        fails is "unknown", and becomes itself once the probe answers."""
        p = tmp_path / "coordinator.yml"
        p.write_text(_macmini_config_yaml(local_hostnames=False))
        cfg = load(p)
        monkeypatch.setattr(
            "coord.config._local_short_hostname", lambda: "johns-mac-mini"
        )
        monkeypatch.setattr(coord_config, "_tailscale_self_dns_name", lambda **kw: None)

        assert resolve_local_machine(cfg) is None

        monkeypatch.setattr(
            coord_config,
            "_tailscale_self_dns_name",
            lambda **kw: "macmini.tailf46ef8.ts.net",
        )
        coord_config.reset_tailscale_self_dns_cache()

        resolved = resolve_local_machine(cfg)
        assert resolved is not None
        assert resolved.name == "macmini"


# ── #3509: Tier-2 lane-kind entrypoints are additive-only, not sealed ───────
#
# Full behavioral coverage (sealed_paths/additive_only_entrypoints across
# flat and routed drivers) lives in tests/test_config_acceptance.py, which is
# where every existing sealed_paths/entrypoint test for AcceptanceConfig
# already lives (that file's own docstring: "Tests for the `acceptance:`
# block in coordinator.yml") — this is just the constant-level smoke test
# for the file this issue names explicitly.


def test_tier2_lane_kinds_constant_matches_bugbash_lane_driver_kinds() -> None:
    """coord.config.TIER2_LANE_KINDS is hand-synced with
    coord.bugbash.LANE_DRIVER_KINDS by design (coord.bugbash deliberately
    avoids importing coord.config — see TIER2_LANE_KINDS's own comment) —
    this test is the thing that notices if the two ever drift apart."""
    from coord.bugbash import LANE_DRIVER_KINDS

    assert coord_config.TIER2_LANE_KINDS == frozenset(LANE_DRIVER_KINDS)


# ── #3817: preflight_guard: fleet-wide kill switch + per-repo opt-in ────────


def test_preflight_guard_fleet_kill_switch_parses(tmp_path: Path) -> None:
    """The reserved top-level `enabled: false` (a bare boolean, not a
    mapping) is the fleet-wide kill switch — it must parse without being
    mistaken for a per-repo entry named "enabled", and must fully disable
    the guard even though `api` itself opted in."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [api]\n"
        "preflight_guard:\n"
        "  enabled: false\n"
        "  api:\n"
        "    enabled: true\n"
        "    triage_threshold: 5\n"
    )
    cfg = load(p)
    assert cfg.preflight_guard.enabled is False
    assert cfg.preflight_guard.for_repo("api").enabled is True
    # The fleet switch wins regardless of the per-repo opt-in.
    assert cfg.preflight_guard_enabled("api") is False


def test_preflight_guard_fleet_kill_switch_defaults_to_enabled(tmp_path: Path) -> None:
    """Omitting the top-level `enabled:` key defaults the fleet switch to
    on, so an opted-in repo's threshold fields actually take effect."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [api]\n"
        "preflight_guard:\n"
        "  api:\n"
        "    enabled: true\n"
    )
    cfg = load(p)
    assert cfg.preflight_guard.enabled is True
    assert cfg.preflight_guard_enabled("api") is True


def test_preflight_guard_absent_block_disables_every_repo(tmp_path: Path) -> None:
    """No `preflight_guard:` block at all -> no repo has opted in, matching
    today's behaviour (the gate never fires) rather than guessing a repo-wide
    default."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.preflight_guard_enabled("api") is False


# ── #3985: decomposition.auto_split — its own switch, not riding on ────────
# preflight_guard.enabled ────────────────────────────────────────────────


def test_auto_split_defaults_to_enabled_everywhere(tmp_path: Path) -> None:
    """No `decomposition:` block at all -> auto-split is on fleet-wide,
    independent of whatever `preflight_guard.enabled` says."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [api]\n"
        "preflight_guard:\n"
        "  enabled: false\n"
    )
    cfg = load(p)
    assert cfg.decomposition.auto_split.enabled is True
    assert cfg.auto_split_enabled("api") is True
    # The preflight guard being paused fleet-wide must not drag auto-split
    # down with it — the two are independent switches.
    assert cfg.preflight_guard_enabled("api") is False


def test_auto_split_fleet_kill_switch_disables_every_repo(tmp_path: Path) -> None:
    """`decomposition.auto_split.enabled: false` disables every repo that
    has not explicitly overridden it back on."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [api]\n"
        "decomposition:\n"
        "  auto_split:\n"
        "    enabled: false\n"
    )
    cfg = load(p)
    assert cfg.decomposition.auto_split.enabled is False
    assert cfg.auto_split_enabled("api") is False


def test_auto_split_per_repo_override_wins(tmp_path: Path) -> None:
    """A per-repo override beats the fleet-wide default in either
    direction: a repo can opt back in while the fleet default is off, or
    opt itself out while the fleet default is on."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n"
        "  - name: web\n    github: acme/web\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [api, web]\n"
        "decomposition:\n"
        "  auto_split:\n"
        "    enabled: false\n"
        "    api: true\n"
    )
    cfg = load(p)
    assert cfg.auto_split_enabled("api") is True
    assert cfg.auto_split_enabled("web") is False


def test_auto_split_invalid_value_is_config_error(tmp_path: Path) -> None:
    """A non-boolean `enabled` or per-repo override is a config error, not
    a silently-ignored value."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [api]\n"
        "decomposition:\n"
        "  auto_split:\n"
        "    enabled: 'nope'\n"
    )
    with pytest.raises(ConfigError, match="decomposition.auto_split.enabled"):
        load(p)

    p.write_text(
        "repos:\n"
        "  - name: api\n    github: acme/api\n"
        "machines:\n"
        "  - name: dell64\n    host: dell64.tail\n    repos: [api]\n"
        "decomposition:\n"
        "  auto_split:\n"
        "    api: 'nope'\n"
    )
    with pytest.raises(ConfigError, match="decomposition.auto_split"):
        load(p)


# ── #3859: board_doctor.stale_race / repos[].board_doctor.stale_race ───────

def test_board_doctor_stale_race_defaults_to_true() -> None:
    """Absent `board_doctor:` -> the fleet-wide switch stays at its default
    (`True`); each repo's own switch (also default `True`, #4023) is the
    other half of the gate (see `_stale_race_tier_enabled`)."""
    cfg = _parse_board_doctor(None)
    assert cfg.stale_race is True


def test_board_doctor_stale_race_parses_bool() -> None:
    assert _parse_board_doctor({"stale_race": True}).stale_race is True
    assert _parse_board_doctor({"stale_race": False}).stale_race is False


def test_board_doctor_stale_race_rejects_non_bool() -> None:
    with pytest.raises(ConfigError, match="board_doctor.stale_race must be a boolean"):
        _parse_board_doctor({"stale_race": "true"})


def test_repo_board_doctor_stale_race_defaults_to_true() -> None:
    """#4023: unlike `investigate`/`finish`, the per-repo switch defaults
    `True` — the disposition only orders retries a repo is already
    exposed to, so it participates without an explicit opt-in."""
    cfg = _parse_board_doctor_repo_config(None, 0)
    assert cfg.stale_race is True


def test_repo_board_doctor_stale_race_parses_bool() -> None:
    assert _parse_board_doctor_repo_config({"stale_race": True}, 0).stale_race is True
    assert _parse_board_doctor_repo_config({"stale_race": False}, 0).stale_race is False


def test_repo_board_doctor_stale_race_rejects_non_bool() -> None:
    with pytest.raises(
        ConfigError, match=r"repos\[0\].board_doctor.stale_race must be a boolean"
    ):
        _parse_board_doctor_repo_config({"stale_race": "true"}, 0)


def test_repo_board_doctor_mechanic_defaults_to_false() -> None:
    """#4094: unlike `stale_race`, the mechanic leg dispatches a worker leg
    with its own bounded self-authority, so it needs an explicit per-repo
    opt-in — same safety-by-default posture as `investigate`/`finish`."""
    cfg = _parse_board_doctor_repo_config(None, 0)
    assert cfg.mechanic is False


def test_repo_board_doctor_mechanic_parses_bool() -> None:
    assert _parse_board_doctor_repo_config({"mechanic": True}, 0).mechanic is True
    assert _parse_board_doctor_repo_config({"mechanic": False}, 0).mechanic is False


def test_repo_board_doctor_mechanic_rejects_non_bool() -> None:
    with pytest.raises(
        ConfigError, match=r"repos\[0\].board_doctor.mechanic must be a boolean"
    ):
        _parse_board_doctor_repo_config({"mechanic": "true"}, 0)


# ── #4100: board_doctor.triage / repos[].board_doctor.triage / ────────────
# repos[].board_doctor.mechanic_leg_cap


def test_board_doctor_triage_defaults_to_true() -> None:
    """Absent `board_doctor:` -> the fleet-wide switch stays at its
    default (`True`), and so does the per-repo switch below (#4357) — the
    triage-first system now ships ON everywhere a repo has not explicitly
    opted out, same posture as `auto_refile`/`auto_split`/
    `config_drift_autofix`."""
    cfg = _parse_board_doctor(None)
    assert cfg.triage is True


def test_board_doctor_triage_parses_bool() -> None:
    assert _parse_board_doctor({"triage": True}).triage is True
    assert _parse_board_doctor({"triage": False}).triage is False


def test_board_doctor_triage_rejects_non_bool() -> None:
    with pytest.raises(ConfigError, match="board_doctor.triage must be a boolean"):
        _parse_board_doctor({"triage": "true"})


def test_repo_board_doctor_triage_defaults_to_true() -> None:
    """#4357: mirroring `stale_race`, the triage-first system has a proven
    fleet-wide track record, so it now ships ON everywhere until a repo
    explicitly opts out."""
    cfg = _parse_board_doctor_repo_config(None, 0)
    assert cfg.triage is True


def test_repo_board_doctor_triage_parses_bool() -> None:
    assert _parse_board_doctor_repo_config({"triage": True}, 0).triage is True
    assert _parse_board_doctor_repo_config({"triage": False}, 0).triage is False


def test_repo_board_doctor_triage_rejects_non_bool() -> None:
    with pytest.raises(
        ConfigError, match=r"repos\[0\].board_doctor.triage must be a boolean"
    ):
        _parse_board_doctor_repo_config({"triage": "true"}, 0)


# ── #4435: board_doctor.discover_relatedness_clusters ─────────────────────


def test_board_doctor_discover_relatedness_clusters_defaults_to_false() -> None:
    """Unlike `triage`/`auto_refile`/`auto_split`/`config_drift_autofix`,
    this is a brand new heuristic with a real false-positive risk (#4421),
    so absent `board_doctor:` it stays OFF until an operator explicitly
    arms it."""
    cfg = _parse_board_doctor(None)
    assert cfg.discover_relatedness_clusters is False


def test_board_doctor_discover_relatedness_clusters_parses_bool() -> None:
    assert _parse_board_doctor(
        {"discover_relatedness_clusters": True}
    ).discover_relatedness_clusters is True
    assert _parse_board_doctor(
        {"discover_relatedness_clusters": False}
    ).discover_relatedness_clusters is False


def test_board_doctor_discover_relatedness_clusters_rejects_non_bool() -> None:
    with pytest.raises(
        ConfigError,
        match="board_doctor.discover_relatedness_clusters must be a boolean",
    ):
        _parse_board_doctor({"discover_relatedness_clusters": "true"})


# ── #4512: board_doctor.auto_file ───────────────────────────────────────


def test_board_doctor_auto_file_defaults_enabled_with_cap_two() -> None:
    cfg = _parse_board_doctor(None)
    assert cfg.auto_file.enabled is True
    assert cfg.auto_file.max_per_day == 2


def test_board_doctor_auto_file_parses_enabled_and_max_per_day() -> None:
    cfg = _parse_board_doctor({"auto_file": {"enabled": False, "max_per_day": 5}})
    assert cfg.auto_file.enabled is False
    assert cfg.auto_file.max_per_day == 5


def test_board_doctor_auto_file_rejects_non_mapping() -> None:
    with pytest.raises(ConfigError, match="board_doctor.auto_file must be a mapping"):
        _parse_board_doctor({"auto_file": "nope"})


def test_board_doctor_auto_file_enabled_rejects_non_bool() -> None:
    with pytest.raises(
        ConfigError, match="board_doctor.auto_file.enabled must be a boolean"
    ):
        _parse_board_doctor({"auto_file": {"enabled": "true"}})


def test_board_doctor_auto_file_max_per_day_rejects_negative() -> None:
    with pytest.raises(
        ConfigError,
        match="board_doctor.auto_file.max_per_day must be a non-negative integer",
    ):
        _parse_board_doctor({"auto_file": {"max_per_day": -1}})


def test_board_doctor_auto_file_max_per_day_rejects_non_int() -> None:
    with pytest.raises(
        ConfigError,
        match="board_doctor.auto_file.max_per_day must be a non-negative integer",
    ):
        _parse_board_doctor({"auto_file": {"max_per_day": True}})


def test_repo_board_doctor_mechanic_leg_cap_defaults_to_one() -> None:
    cfg = _parse_board_doctor_repo_config(None, 0)
    assert cfg.mechanic_leg_cap == 1


def test_repo_board_doctor_mechanic_leg_cap_parses_positive_int() -> None:
    assert _parse_board_doctor_repo_config({"mechanic_leg_cap": 3}, 0).mechanic_leg_cap == 3


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "3"])
def test_repo_board_doctor_mechanic_leg_cap_rejects_non_positive_int(bad) -> None:
    with pytest.raises(
        ConfigError,
        match=r"repos\[0\].board_doctor.mechanic_leg_cap must be a positive integer",
    ):
        _parse_board_doctor_repo_config({"mechanic_leg_cap": bad}, 0)
