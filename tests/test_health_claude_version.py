"""`claude_version` health check: drift against the host's own channel."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coord.config import HealthConfig
from coord.health.checks import claude_version as cv
from coord.health.models import HealthContext, Severity
from coord.health.registry import get

NOW = 1_800_000_000.0


def make_ctx(tmp_path: Path, channel: str | None = None) -> HealthContext:
    if channel is not None:
        (tmp_path / ".claude").mkdir(exist_ok=True)
        (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"autoUpdatesChannel": channel}))
    return HealthContext(
        thresholds=HealthConfig(), home=tmp_path, coord_dir=tmp_path / ".coord", now=NOW
    )


@pytest.fixture
def fake(monkeypatch):
    state = {"installed": "2.1.319", "tags": {"stable": "2.1.332", "latest": "2.1.346"}}
    monkeypatch.setattr("coord.test_orchestrator.resolve_claude_bin", lambda: "/x/claude")
    monkeypatch.setattr(cv, "installed_version", lambda _b: state["installed"])
    monkeypatch.setattr(cv, "channel_target", lambda ch: state["tags"][ch])
    return state


def test_parse_version():
    assert cv.parse_version("2.1.332 (Claude Code)") == (2, 1, 332)
    assert cv.parse_version("garbage") is None


def test_registered_with_fixer():
    assert get("claude_version").fix is cv.fix_claude_version


def test_default_channel_is_latest_and_behind_warns(tmp_path, fake):
    r = cv.probe_claude_version(make_ctx(tmp_path))
    assert r.severity is Severity.WARN
    assert r.values["channel"] == "latest" and r.values["target"] == "2.1.346"


def test_judged_against_own_channel(tmp_path, fake):
    fake["installed"] = "2.1.332"
    assert cv.probe_claude_version(make_ctx(tmp_path, "stable")).severity is Severity.OK
    assert cv.probe_claude_version(make_ctx(tmp_path, "latest")).severity is Severity.WARN


def test_ahead_of_channel_is_not_drift(tmp_path, fake):
    fake["installed"] = "2.1.346"
    assert cv.probe_claude_version(make_ctx(tmp_path, "stable")).severity is Severity.OK


def test_registry_failure_is_unknown(tmp_path, fake, monkeypatch):
    def boom(_ch):
        raise OSError("offline")

    monkeypatch.setattr(cv, "channel_target", boom)
    assert cv.probe_claude_version(make_ctx(tmp_path)).severity is Severity.UNKNOWN


def test_unreadable_version_is_unknown(tmp_path, fake):
    fake["installed"] = None
    assert cv.probe_claude_version(make_ctx(tmp_path)).severity is Severity.UNKNOWN


def test_fixer_updates_then_is_idempotent(tmp_path, fake, monkeypatch):
    ctx = make_ctx(tmp_path)
    behind = cv.probe_claude_version(ctx)
    calls = []

    def run(argv, **_kw):
        calls.append(argv)
        fake["installed"] = "2.1.346"
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(cv.subprocess, "run", run)
    out = cv.fix_claude_version(ctx, behind)
    assert out.status == "applied" and calls == [["/x/claude", "update"]]
    # Second pass over the now-OK probe does nothing.
    assert cv.fix_claude_version(ctx, cv.probe_claude_version(ctx)).status == "no_action"
    assert len(calls) == 1


def test_fixer_errors_when_version_unchanged(tmp_path, fake, monkeypatch):
    ctx = make_ctx(tmp_path)
    behind = cv.probe_claude_version(ctx)
    monkeypatch.setattr(
        cv.subprocess, "run", lambda argv, **_k: subprocess.CompletedProcess(argv, 0, "", "")
    )
    assert cv.fix_claude_version(ctx, behind).status == "error"
