"""Is this machine's ``claude`` current on its own update channel?

Claude Code's built-in auto-updater only runs when an *interactive* session
starts.  Every worker, reviewer and fix leg is a headless ``claude -p``, so on
a host nobody sits at the install never updates itself: a fleet host sat on
2.1.319 for five weeks while its settings said "auto-updates: enabled".

This check reports the drift and, being an opt-in ``fix=`` check, ``coord
health --fix`` repairs it with ``claude update``.  The target is the version
the host's *own* channel points at (``autoUpdatesChannel`` in
``~/.claude/settings.json``, default ``latest``) — a host deliberately kept on
``stable`` is judged against ``stable``, never against ``latest``.

An install that is *ahead* of its channel (a host just switched ``latest`` ->
``stable``) is not drift: ``claude update`` would not move it and the channel
catches up on its own.
"""

from __future__ import annotations

import json
import re
import subprocess

from coord.health.models import CheckResult, FixOutcome, HealthContext, Severity
from coord.health.registry import COST_NETWORK, check

CHANNELS = ("latest", "stable")
DEFAULT_CHANNEL = "latest"
DIST_TAGS_URL = "https://registry.npmjs.org/-/package/@anthropic-ai/claude-code/dist-tags"
_VERSION_RE = re.compile(r"\d+(?:\.\d+)+")


def parse_version(text: str) -> tuple[int, ...] | None:
    """First dotted version in *text* (``"2.1.332 (Claude Code)"``) as ints."""
    m = _VERSION_RE.search(text or "")
    return tuple(int(p) for p in m.group(0).split(".")) if m else None


def read_channel(ctx: HealthContext) -> str:
    """The host's configured update channel; ``latest`` when unset/unreadable."""
    try:
        data = json.loads((ctx.home / ".claude" / "settings.json").read_text())
        value = data.get("autoUpdatesChannel")
    except (OSError, ValueError, AttributeError):
        return DEFAULT_CHANNEL
    return value if value in CHANNELS else DEFAULT_CHANNEL


def installed_version(claude_bin: str) -> str | None:
    """``claude --version`` as a bare version string, or ``None`` on failure."""
    try:
        out = subprocess.run(
            [claude_bin, "--version"], capture_output=True, text=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    parsed = parse_version(out)
    return ".".join(map(str, parsed)) if parsed else None


def channel_target(channel: str) -> str | None:
    """The version *channel* currently points at, from the npm dist-tags."""
    import httpx  # noqa: PLC0415 — keep import cost off the non-network path

    resp = httpx.get(DIST_TAGS_URL, timeout=10.0, follow_redirects=True)
    resp.raise_for_status()
    value = resp.json().get(channel)
    return value if isinstance(value, str) and parse_version(value) else None


def _fix_message(before: str, after: str | None) -> str:
    return f"claude update: {before} -> {after or 'unknown'}"


def fix_claude_version(ctx: HealthContext, result: CheckResult) -> FixOutcome:
    """Run ``claude update`` — idempotent, and safe under live workers.

    A native install swaps a symlink to a new versioned directory; a running
    ``claude`` keeps its already-mapped binary, so in-flight legs are not
    disturbed and the next leg simply starts on the new version.
    """
    values = result.values
    claude_bin = values.get("path")
    before = values.get("installed")
    if not values.get("behind") or not claude_bin or not before:
        return FixOutcome(
            check_id="claude_version", subject=None, status="no_action",
            message="not behind its channel — nothing to update",
        )
    try:
        proc = subprocess.run(
            [claude_bin, "update"], capture_output=True, text=True, timeout=600
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return FixOutcome(
            check_id="claude_version", subject=None, status="error",
            message="claude update did not run", error=f"{type(exc).__name__}: {exc}",
        )
    after = installed_version(claude_bin)
    if proc.returncode != 0 or after == before:
        tail = (proc.stderr or proc.stdout).strip()[-300:]
        return FixOutcome(
            check_id="claude_version", subject=None, status="error",
            message=f"claude update left the install at {after or before}",
            error=tail or f"exit {proc.returncode}",
        )
    return FixOutcome(
        check_id="claude_version", subject=None, status="applied",
        message=_fix_message(before, after),
    )


@check(
    id="claude_version",
    scope="machine",
    title="claude version",
    order=51,
    cost=COST_NETWORK,
    description="The installed claude is current on its configured update channel.",
    fix=fix_claude_version,
)
def probe_claude_version(ctx: HealthContext) -> CheckResult:
    from coord.test_orchestrator import resolve_claude_bin  # noqa: PLC0415

    path = resolve_claude_bin()
    channel = read_channel(ctx)
    installed = installed_version(path)
    values: dict = {"path": path, "channel": channel, "installed": installed}

    def result(severity: Severity, headroom: str, detail: str = "", **extra) -> CheckResult:
        return CheckResult(
            check_id="claude_version",
            scope="machine",
            severity=severity,
            headroom=headroom,
            threshold="warn when behind the channel",
            detail=detail,
            values={**values, **extra},
        )

    if installed is None:
        return result(Severity.UNKNOWN, "cannot read `claude --version`")
    try:
        target = channel_target(channel)
    except Exception as exc:  # noqa: BLE001 — registry unreachable is not a verdict
        return result(Severity.UNKNOWN, f"{installed} on {channel}; target unknown ({type(exc).__name__})")
    if target is None:
        return result(Severity.UNKNOWN, f"{installed} on {channel}; channel has no version")

    behind = parse_version(installed) < parse_version(target)  # type: ignore[operator]
    values.update(target=target, behind=behind)
    if not behind:
        return result(Severity.OK, f"{installed} ({channel})", target=target, behind=False)
    return result(
        Severity.WARN,
        f"{installed}, {channel} is {target}",
        detail=(
            "headless workers never trigger claude's auto-updater; "
            "run `coord health --fix --check claude_version` or `claude update`"
        ),
        target=target,
        behind=True,
    )
