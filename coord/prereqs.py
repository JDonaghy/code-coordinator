"""External-tool prereq manifest and version probing (#1570 parts B/D/E).

coord shells out to a handful of external binaries — `git`, `gh`, and
whatever a machine's declared `capabilities:` promise (`cargo` for `rust`,
GTK4 dev libs for `gtk`, ...) — but until now it never checked any of them.
`shutil.which()` presence checks existed for a few binaries; nothing probed
*capability*, and nothing published what it found. #1564 fixed the sharpest
edge of this (the CI merge gate's `gh` floor, `GH_PR_CHECKS_JSON_MIN_VERSION`
in `coord/github_ops.py`) as a one-off inside the seam that needed it most.
This module generalizes that pattern into a manifest so the same probe/floor
machinery backs every tool coord depends on, not just `gh`:

- :func:`probe_all` — probe every baseline prereq plus whatever prereqs back
  a given set of capabilities. Used by `AgentServer.health()` (#1570 B) to
  publish resolved tool versions fleet-wide, and by `coord doctor` (#1570 E)
  to render a per-machine prereq report without SSHing anywhere.
- :func:`unmet_capabilities` — cross-reference a machine's *advertised*
  `capabilities:` claims against what its probes actually found, for the
  dispatcher to refuse routing capability-gated work to a machine that can't
  back its claim (#1570 D) instead of finding out 20 minutes into a worker.

A prereq's `min_version` is `None` until a floor has actually been confirmed
(the way #1564 confirmed gh's) — this module never invents one. `None` means
"probe for presence only," not "no requirement."
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from coord.claude_setup_token import (
    CLAUDE_OAUTH_TOKEN_ENV,
    MINT_HINT,
    load_setup_token,
)
from coord.config import provider_capability
from coord.github_ops import GH_PR_CHECKS_JSON_MIN_VERSION

DEFAULT_PROBE_TIMEOUT = 10.0


@dataclass(frozen=True)
class Prereq:
    """One external-tool dependency coord relies on.

    ``capability`` is ``None`` for a baseline prereq — required on every
    machine regardless of its declared `capabilities:` — or the
    `coordinator.yml` capability name (`"rust"`, `"gtk"`, ...) whose promise
    this tool backs.
    """

    tool: str
    binary: str
    version_args: tuple[str, ...]
    version_re: str
    min_version: str | None
    capability: str | None
    what_breaks: str
    # Escape hatch for a prereq whose real signal is not "is there a binary
    # named X on `PATH`" (#1678). When set, :func:`probe` delegates entirely
    # to this callable and ignores `binary`/`version_args`/`version_re`.
    # Called as `custom_probe(prereq, timeout)`; it must return a
    # :class:`ToolProbe` and, like :func:`probe`, never raise (:func:`probe`
    # wraps it defensively anyway).
    custom_probe: Callable[["Prereq", float], "ToolProbe"] | None = None


@dataclass(frozen=True)
class ToolProbe:
    """Result of probing one :class:`Prereq`. Never raises to build one."""

    tool: str
    capability: str | None
    found: bool
    version: str | None
    min_version: str | None
    meets_floor: bool | None  # None: no floor to check, or version unknown
    what_breaks: str
    # #3371: epoch-milliseconds expiry of whatever credential backs this
    # probe, when the probe can actually read one — today only the `claude`
    # baseline prereq on Linux populates this (from
    # `claudeAiOauth.refreshTokenExpiresAt`; darwin's Keychain-backed probe
    # is presence-only and leaves this `None`, see the module comment above
    # `_probe_claude_credentials_darwin`). `None` means "no expiry known",
    # not "never expires" — never treat it as a green signal.
    expires_at: float | None = None

    @property
    def ok(self) -> bool:
        """False when the tool is missing or fails its documented floor.

        A tool found but with an unparsable version (`meets_floor is None`
        with `min_version` set) is treated as ok=True — degrade to
        "unknown, assume fine" rather than false-failing on an output-format
        change, matching `_gh_version()`'s existing best-effort contract.
        """
        if not self.found:
            return False
        if self.min_version is not None and self.meets_floor is False:
            return False
        return True

    def to_dict(self) -> dict:
        return {
            "found": self.found,
            "version": self.version,
            "min_version": self.min_version,
            "meets_floor": self.meets_floor,
            "capability": self.capability,
            "ok": self.ok,
            "expires_at": self.expires_at,
        }


# --- `browser` capability: probe what the suite LAUNCHES (#1678) -----------
#
# The original `browser` prereq probed a literal `chromium` binary. That was
# wrong twice over on the one machine that advertises the capability:
#
#   1. the box has `google-chrome`/`firefox` but no binary spelled
#      `chromium`, so the capability read unmet and #1570 D refused to route
#      any `coord/dashboard/webapp/**` Test stage anywhere — forever, with
#      no smoke row and no board-visible reason (the #544 shape); and
#   2. more importantly, the suite never launches a system browser at all.
#      the webapp's `playwright.config.ts` (then at
#      `coord/dashboard/webapp/`, now the `coord-web` repo's root — #2009)
#      declares
#      `use: { ...devices['Desktop Chrome'] }` with no `channel` and no
#      `executablePath`, so `@playwright/test` runs its OWN bundled Chromium
#      out of the Playwright browser cache that `npx playwright install`
#      populates. Renaming the probed binary to `google-chrome` would have
#      flipped the capability green while still checking nothing the suite
#      touches — the same false green `deploy/coord-agent.service` warns
#      about for `cargo`-without-`rustc`.
#
# So `browser` is now backed by what `npm run test:e2e` actually needs:
# `node` + `npm` on the agent's PATH (a worker inherits it, venv-stripped —
# #402), and a populated Playwright browser cache. The `@playwright/test`
# package itself is deliberately NOT probed: it is a devDependency installed
# per-checkout by `npm ci`, not machine state, so its absence is a worker's
# problem to fix rather than a capability this machine lacks.

PLAYWRIGHT_BROWSERS_PATH_ENV = "PLAYWRIGHT_BROWSERS_PATH"

# `npx playwright install` writes this marker into a browser directory once
# the download unpacks cleanly, so it is the cheapest "this build is usable,
# not a half-extracted stub" signal.
_PLAYWRIGHT_INSTALL_MARKER = "INSTALLATION_COMPLETE"

# Chromium build directories are named `chromium-<build>` (headed) and
# `chromium_headless_shell-<build>`. Either backs `devices['Desktop Chrome']`.
_CHROMIUM_DIR_RE = re.compile(r"^chromium(?:_headless_shell)?-(\d+)$")

# Where the Chromium executable sits inside such a directory, across the
# layouts Playwright has shipped. Checked only as a FALLBACK for a cache
# directory with no marker file, so a future layout rename degrades to the
# marker rather than false-reporting the capability missing.
_CHROMIUM_EXECUTABLES: tuple[str, ...] = (
    "chrome-linux64/chrome",
    "chrome-linux/chrome",
    "chrome-headless-shell-linux64/chrome-headless-shell",
    "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
    "chrome-mac-arm64/Chromium.app/Contents/MacOS/Chromium",
    "chrome-headless-shell-mac/chrome-headless-shell",
    "chrome-win/chrome.exe",
    "chrome-headless-shell-win/chrome-headless-shell.exe",
)


def playwright_browsers_root() -> Path | None:
    """Directory `npx playwright install` populates on this machine.

    Honours `PLAYWRIGHT_BROWSERS_PATH`, including its documented `"0"` mode
    ("install into the package's own directory"), which makes the cache
    per-checkout rather than machine-wide — this machine-level probe cannot
    see that layout, so it returns None and the capability reads unmet
    rather than green-by-guess.
    """
    override = os.environ.get(PLAYWRIGHT_BROWSERS_PATH_ENV)
    if override:
        if override.strip() == "0":
            return None
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    if sys.platform.startswith("win"):
        local_appdata = os.environ.get("LOCALAPPDATA")
        base = Path(local_appdata) if local_appdata else Path.home() / "AppData" / "Local"
        return base / "ms-playwright"
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache).expanduser() if xdg_cache else Path.home() / ".cache"
    return base / "ms-playwright"


def _chromium_build_is_usable(path: Path) -> bool:
    try:
        if (path / _PLAYWRIGHT_INSTALL_MARKER).exists():
            return True
        return any((path / rel).exists() for rel in _CHROMIUM_EXECUTABLES)
    except OSError:
        return False


def installed_chromium_builds(root: Path | None = None) -> list[int]:
    """Playwright Chromium build numbers usable on this machine, ascending.

    Empty when the cache is absent, empty, or holds only half-extracted
    stubs. `root` defaults to :func:`playwright_browsers_root`.
    """
    if root is None:
        root = playwright_browsers_root()
    if root is None:
        return []
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    builds: set[int] = set()
    for entry in entries:
        match = _CHROMIUM_DIR_RE.match(entry.name)
        if match is None:
            continue
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        if _chromium_build_is_usable(entry):
            builds.add(int(match.group(1)))
    return sorted(builds)


def _probe_antigravity(prereq: Prereq, timeout: float) -> ToolProbe:
    """``custom_probe`` for the ``agy`` CLI backing ``provider:antigravity``."""
    binary_path = shutil.which(prereq.binary)
    if binary_path is None:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=prereq.what_breaks,
        )
    version: str | None = None
    try:
        result = subprocess.run(
            [prereq.binary, *prereq.version_args],
            capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode == 0:
            version = _parse_version(
                (result.stdout or "") + (result.stderr or ""), prereq.version_re
            )
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=True,
        version=version, min_version=prereq.min_version, meets_floor=None,
        what_breaks=prereq.what_breaks,
    )


def _probe_opencode(prereq: Prereq, timeout: float) -> ToolProbe:
    """``custom_probe`` for the ``opencode`` CLI backing the ``provider:
    opencode`` capability (#1711).

    Deliberately more lenient than the generic binary-probe path in
    :func:`probe`: :class:`coord.providers.opencode.OpenCodeProvider`'s own
    module docstring flags EVERY CLI-flag assumption as unverified — the
    real binary was never installed on the machine that wrote the
    provider, so a wrong ``--version`` flag is a real possibility. The
    generic :func:`probe` path treats any non-zero exit as "not found"
    (correct for a subcommand-lookup probe like ``pkg-config --modversion
    gtk4``, wrong here) — that would false-negative a machine that
    genuinely has ``opencode`` installed under a CLI surface this module
    hasn't confirmed yet. So: ``shutil.which`` alone decides ``found``;
    ``--version``'s output, only if the call happens to succeed, is a
    best-effort version string and never a reason to report
    ``found=False``.
    """
    binary_path = shutil.which(prereq.binary)
    if binary_path is None:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=prereq.what_breaks,
        )
    version: str | None = None
    try:
        result = subprocess.run(
            [prereq.binary, *prereq.version_args],
            capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode == 0:
            version = _parse_version(
                (result.stdout or "") + (result.stderr or ""), prereq.version_re
            )
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=True,
        version=version, min_version=prereq.min_version, meets_floor=None,
        what_breaks=prereq.what_breaks,
    )


def _probe_playwright_browsers(prereq: Prereq, _timeout: float) -> ToolProbe:
    """`custom_probe` for the Playwright browser cache — no binary to run."""
    builds = installed_chromium_builds()
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=bool(builds),
        version=str(builds[-1]) if builds else None,
        min_version=prereq.min_version, meets_floor=None,
        what_breaks=prereq.what_breaks,
    )


# --- Tier-2 lane driver dependencies (#3515) --------------------------------
#
# Epic #3482's Tier-2 lane drivers (`win-native`/`mac-native`/`gtk-native`,
# plus `tui-pty`'s `pyte`) each need Python packages that, until #3515, no
# fleet roll or agent update ever installed — the `pyproject.toml` extras
# existed but nothing pulled them onto the machines that run those lanes
# (`coord.acceptance_drivers.LANE_CAPABILITY_EXTRAS` is the install-side fix;
# these two helpers + the `Prereq` entries below are the VERIFY side, so a
# lane that silently lost its dependency on some future rebuild reads as a
# named, actionable `coord doctor` line instead of a stack trace the first
# time that lane's driver actually runs).

#: Shared `what_breaks` text for `pyte`'s three structurally-identical
#: `Prereq` entries below (`gtk`/`windows`/`macos`) — there is no standalone
#: `tui-pty` capability to key a single entry off of (see the comment above
#: the `gtk` one), so the entry itself has to be duplicated per capability;
#: this constant is the one place the actual remedy text lives, so a future
#: edit to it can't drift across the three copies.
_TUI_PTY_WHAT_BREAKS = (
    "the tui-pty acceptance driver cannot drive a real pty/ConPTY "
    "session — `pip install 'code-coordinator[tui-pty]'`"
)


def _probe_binary_presence_only(prereq: Prereq, _timeout: float) -> ToolProbe:
    """`custom_probe` for a binary with no reliable `--version` flag (#3515)
    — `shutil.which` alone decides `found`, the same lenient contract
    `_probe_opencode` above uses and for the same reason: `xwd` (no clean
    version flag at all) must not read "not found" just because a probe
    GUESS at a version flag exited nonzero — the generic `probe()` path
    treats ANY nonzero exit from `version_args` as "not found" (see its own
    comment on `gtk4`'s `pkg-config --modversion`), which is the right call
    for a subcommand-lookup probe but the wrong one for a bare presence
    check.
    """
    found = shutil.which(prereq.binary) is not None
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=found,
        version=None, min_version=prereq.min_version, meets_floor=None,
        what_breaks=prereq.what_breaks,
    )


def _probe_python_module(module_name: str) -> Callable[["Prereq", float], "ToolProbe"]:
    """Build a `custom_probe` reporting whether `module_name` resolves via
    `importlib.util.find_spec` in THIS interpreter — the agent's own venv,
    exactly where `pip install 'code-coordinator[<lane extra>]'` installs a
    lane driver's Python deps (#3515).

    Deliberately `find_spec`, never a real `import`: a GObject-introspection
    binding (`gi`) or a Quartz/AX binding (`pyobjc`) can have real side
    effects at import time (opening a display, touching the Accessibility
    API) that a prereq SWEEP — run on every `/health` poll — must never
    trigger just to answer "is it even installed".
    """

    def _probe(prereq: Prereq, _timeout: float) -> ToolProbe:
        try:
            found = importlib.util.find_spec(module_name) is not None
        except (ImportError, ValueError, ModuleNotFoundError, AttributeError):
            # A parent package missing (or a malformed one shadowing the
            # real module) all degrade to "not found" rather than taking
            # down the whole prereq sweep over one broken lane dependency.
            found = False
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=found,
            version="importable" if found else None,
            min_version=prereq.min_version, meets_floor=None,
            what_breaks=prereq.what_breaks,
        )

    return _probe


def _probe_comtypes(prereq: Prereq, timeout: float) -> ToolProbe:
    """`custom_probe` backing the `windows` capability's `comtypes` check
    (#3515) — the WSL-aware sibling of :func:`_probe_python_module`.

    A WSL-hosted agent (`coord.win_native_bridge.is_wsl_host`) can never see
    `comtypes` importable in ITS OWN (Linux) interpreter — `ctypes.windll`
    has no meaning there, full stop. So on a WSL host this checks the real
    Windows-side venv `coord.win_native_bridge.ensure_windows_win_native_venv`
    bootstraps instead (`import comtypes` run on THAT interpreter via a
    direct subprocess call, never the bootstrap itself — a probe must not
    have the side effect of installing something on every `/health` poll).
    `windows_venv_python` returns a Windows-path-shaped executable
    (`C:\\...`), which Linux's own `exec` can never resolve directly, so the
    `argv[0]` is translated WSL-ward through
    `coord.win_native_bridge._windows_exec_argv` first (#3519's fix,
    originally missed here — #3565, filed as a duplicate of #3550 whose own
    fix landed on `main` mislabeled) before the subprocess call. A missing
    Windows-side venv (never bootstrapped, `python.exe` unreachable through
    interop, or the `wslpath` translation itself failing) degrades to
    `found=False`, the same honest "not met yet" every other prereq in this
    module reports, never a crash.

    Everywhere else (native Windows, or a test harness with no `windows`
    capability in play at all) this is exactly
    `_probe_python_module("comtypes")`.
    """
    from coord.win_native_bridge import (  # noqa: PLC0415 — avoid an import cycle
        DEFAULT_WINDOWS_VENV_DIR,
        WinNativeBridgeError,
        _windows_exec_argv,
        is_wsl_host,
        windows_venv_python,
    )

    if not is_wsl_host():
        return _probe_python_module("comtypes")(prereq, timeout)

    venv_python = windows_venv_python(DEFAULT_WINDOWS_VENV_DIR)
    try:
        # `venv_python` is Windows-path-shaped (`C:\...`) — Linux `exec`
        # can't resolve that directly, so translate `argv[0]` WSL-ward
        # first (#3519's fix, missed here originally — #3565). A
        # translation failure (e.g. `wslpath` missing) degrades to
        # `found=False` exactly like the OSError/TimeoutExpired cases
        # below, never a crash.
        exec_argv = _windows_exec_argv(
            [venv_python, "-c", "import comtypes"], run=subprocess.run,
        )
        result = subprocess.run(
            exec_argv,
            capture_output=True, text=True, timeout=timeout,
        )
        found = result.returncode == 0
    except (OSError, subprocess.TimeoutExpired, WinNativeBridgeError):
        found = False
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=found,
        version="importable (Windows-side win-native bridge venv)" if found else None,
        min_version=prereq.min_version, meets_floor=None,
        what_breaks=prereq.what_breaks,
    )


# --- `windows` capability: the msvc cross-target lives per-toolchain (#2952) --
#
# dell64's Windows toolchain is a WSL-side cross-compile: `rustup target add
# x86_64-pc-windows-msvc` plus `cargo install cargo-xwin` (for the MSVC
# CRT/SDK cargo-xwin downloads and caches). `cargo-xwin` is an ordinary
# binary probe, same shape as `cargo`/`opencode` below. The target is not —
# `rustup target list --installed` is scoped to whichever toolchain is
# *active*, and quadraui pins a specific one in `rust-toolchain.toml`
# (`1.97.1` at the time of writing). Adding the target only to the default
# toolchain leaves the pinned one without it, and a probe that only checked
# the default would report MET while quadraui's own build still fails —
# laundering an unbacked claim into a verified one, which is worse than no
# probe at all. So this asserts the target against EVERY installed
# toolchain and names the offending one in `what_breaks` when it's missing
# from any of them.
WINDOWS_MSVC_TARGET = "x86_64-pc-windows-msvc"


def _rustup_toolchains(timeout: float) -> list[str]:
    """Names of every installed rustup toolchain (`rustup toolchain list`).

    Returns `[]` if `rustup` itself is missing or the call fails — the
    caller treats that as "cannot confirm the target is installed" rather
    than raising.
    """
    if shutil.which("rustup") is None:
        return []
    try:
        result = subprocess.run(
            ["rustup", "toolchain", "list"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    toolchains = []
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        # `rustup toolchain list` suffixes the active one with "(default)"
        # (and possibly "(override)") — strip it, `--toolchain` wants the
        # bare name.
        toolchains.append(line.split()[0])
    return toolchains


def _toolchain_has_target(toolchain: str, target: str, timeout: float) -> bool:
    try:
        result = subprocess.run(
            ["rustup", "target", "list", "--installed", "--toolchain", toolchain],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    installed = {line.strip() for line in (result.stdout or "").splitlines() if line.strip()}
    return target in installed


def _probe_windows_msvc_target(prereq: Prereq, timeout: float) -> ToolProbe:
    """`custom_probe` backing the `windows` capability's cross-target check
    (#2952). See the module comment above `WINDOWS_MSVC_TARGET` for why this
    cannot be a plain binary probe."""
    toolchains = _rustup_toolchains(timeout)
    if not toolchains:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=(
                "rustup reports no installed toolchains (or rustup itself "
                f"is missing on PATH) — {prereq.what_breaks}"
            ),
        )
    missing = [
        tc for tc in toolchains
        if not _toolchain_has_target(tc, WINDOWS_MSVC_TARGET, timeout)
    ]
    if missing:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=(
                f"{WINDOWS_MSVC_TARGET} missing from toolchain(s) "
                f"{', '.join(missing)} — {prereq.what_breaks}"
            ),
        )
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=True,
        version=", ".join(sorted(toolchains)), min_version=prereq.min_version,
        meets_floor=None, what_breaks=prereq.what_breaks,
    )


# --- `azure` capability: credential availability, not just the CLI (#3233) --
#
# #3230 (epic: infrastructure-as-code as a work target) v1 targets Azure
# only — the fleet already holds an Azure subscription (Key Vault + the
# restic backup storage account). This backs the `capability_rules` route
# for `**/*.tf` (the `terraform` driver kind, #3230 child 1) so the Test
# stage has somewhere to send `.tf` diffs. Deliberately does NOT probe
# `terraform` itself or attempt `terraform plan` — that's explicitly out of
# scope for this child (credential *availability*, not driving a plan).
#
# The #1678 lesson this exists to not repeat: `browser` sat UNMET for
# months with `dispatch_smoke` silently refusing to route and nothing ever
# saying so. So this must fail LOUDLY and visibly in `coord doctor` (via
# `unmet_capabilities`, same as every other capability here) whenever
# credentials are absent OR expired — a bare `az --version` probe would
# report the capability met on a box where `az` is installed but nobody
# has ever run `az login` (or the cached login has since expired), which is
# a false green worse than no probe at all.
#
# `az account show` is NOT the right probe here, even though it looks like
# it should be: it reads the locally cached account profile
# (`~/.azure/azureProfile.json`) and answers from that cache without making
# any network call or forcing a token refresh. It only errors when there is
# no cached account at all (never logged in, or explicitly `az logout`-ed).
# `docs/DISASTER_RECOVERY.md` already documents the exact failure mode that
# makes this the wrong command for these fleet boxes: "The az token on
# these boxes expires often (90 days idle). `az account show` still
# answers from cache while every ARM call 401s." A box whose cached login
# expired 91 days ago still has a subscription entry on disk, so
# `az account show` would report found=True while every real Azure call
# fails — exactly the silent-false-green the #1678 lesson (below) warns
# against.
#
# `az account get-access-token` is the cheapest call that actually forces
# real token acquisition/validation against Azure AD: it must either reuse
# a still-valid cached access token or use the cached refresh token to get
# a new one, and an expired refresh token fails that exchange with
# `AADSTS700082` (nonzero exit), exactly as loudly as never having logged
# in at all. That is the credential-validity signal this probe needs.
#
# The #1678 lesson this exists to not repeat: `browser` sat UNMET for
# months with `dispatch_smoke` silently refusing to route and nothing ever
# saying so. So this must fail LOUDLY and visibly in `coord doctor` (via
# `unmet_capabilities`, same as every other capability here) whenever
# credentials are absent OR expired — a bare `az --version` probe would
# report the capability met on a box where `az` is installed but nobody
# has ever run `az login` (or the cached login has since expired), which is
# a false green worse than no probe at all.
def _probe_azure_credentials(prereq: Prereq, timeout: float) -> ToolProbe:
    """`custom_probe` backing the `azure` capability (#3233).

    Two independent ways this can be unmet: the `az` CLI missing from PATH
    at all, or present but unable to actually acquire a valid access token
    (never logged in, or a cached login whose refresh token has since
    expired). Never raises — degrades to `found=False` with a
    `what_breaks` naming which of the two failed, same contract as every
    other probe in this module.
    """
    if shutil.which(prereq.binary) is None:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=f"az CLI not found on PATH — {prereq.what_breaks}",
        )
    try:
        result = subprocess.run(
            [prereq.binary, "account", "get-access-token", "--output", "json"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=(
                "`az account get-access-token` hung or could not run — "
                f"{prereq.what_breaks}"
            ),
        )
    if result.returncode != 0:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=(
                "`az account get-access-token` failed — credentials absent "
                "or expired, run `az login` on this machine "
                f"({prereq.what_breaks})"
            ),
        )
    # Best-effort: name the active subscription so `coord doctor` shows
    # WHICH account is live, not just that credentials are present. Never a
    # reason to report found=False — an unparsable response still proves
    # `az account get-access-token` succeeded (a real token was acquired),
    # which is the whole signal.
    subscription: str | None = None
    try:
        payload = json.loads(result.stdout or "{}")
        if isinstance(payload, dict):
            subscription = payload.get("subscription") or payload.get("tenant")
    except ValueError:
        pass
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=True,
        version=subscription, min_version=prereq.min_version, meets_floor=None,
        what_breaks=prereq.what_breaks,
    )


# --- `claude` provider: credential availability, not just the binary (#3326) -
#
# Every worker, reviewer, smoke, and fix leg this fleet dispatches is a
# `claude -p` subprocess (`coord.providers.claude.ClaudeProvider`) unless an
# assignment/repo/label override picks a different provider — and
# `providers_cfg.default` is `"claude"` (`coord.providers.__init__.
# resolve_provider_name`), so a plain repo with no provider config at all
# still lands here. That default has no matching `capabilities:` string the
# way `provider:opencode` does (`coord.config.provider_capability`) — a
# machine cannot opt OUT of being asked to run `claude`, only additionally
# advertise another provider — so this is a `BASELINE_PREREQS` entry, not a
# `CAPABILITY_PREREQS` one gated behind a capability nothing ever declares.
#
# `claude --version` is useless here, exactly like a bare `az --version`
# would be for azure (see `_probe_azure_credentials` above, the pattern this
# copies): it only proves the binary is on `PATH`, and a dead OAuth session
# leaves the binary perfectly runnable. The 2026-09-13 dellserver incident
# this closes: a failed background token refresh wrote back an EMPTY
# `accessToken`/`refreshToken` while leaving `refreshTokenExpiresAt` still in
# the future — so a naive "is the session expired" check reading only the
# expiry timestamps would have called this host healthy. The only signal
# that actually caught it is reading the tokens themselves.
#
# The reverse false-negative, #4011's precision incident: the CLI's own
# token-refresh rewrite left `refreshTokenExpiresAt` EARLIER than
# `expiresAt` while both tokens were present and the login kept refreshing
# normally — `refreshTokenExpiresAt` alone is not a field the CLI keeps
# meaningful, so this probe only trusts it as a "dead" signal when it is
# at least as far out as `expiresAt`; an inconsistent ordering degrades to
# "unknown, assume alive" rather than disqualifying the host.
#
# Deliberately does NOT spawn `claude -p` to verify the credential — `coord
# doctor` is documented as costing exactly what `coord status` costs, and
# runs fleet-wide, so a probe that spawned a billable subprocess per machine
# would break that contract. Reading and validating
# `~/.claude/.credentials.json` locally is free and sufficient: it is the
# exact file (and exact fields) `claude -p` itself reads before opening a
# session, so a probe that parses it directly cannot diverge from what the
# real dispatch will see.
#
# macOS does not use this file at all — Claude Code stores OAuth in the
# login Keychain there (`coord.machine_onboard`'s identity check hit this
# already, #3170). This probe branches the same way: presence-only via
# `security find-generic-password` on darwin (no `-w`, so it never reads the
# secret value and never risks a keychain-unlock prompt — same stance
# `machine_onboard.py` already takes), full token-content validation on
# every other platform.
CLAUDE_OAUTH_KEYCHAIN_SERVICE = "Claude Code-credentials"  # macOS only, #3170


def _claude_credentials_path() -> Path:
    return Path("~/.claude/.credentials.json").expanduser()


def _claude_not_found(prereq: Prereq, reason: str) -> ToolProbe:
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=False,
        version=None, min_version=prereq.min_version, meets_floor=None,
        what_breaks=f"{reason} — {prereq.what_breaks}",
    )


def _probe_claude_credentials_darwin(prereq: Prereq, timeout: float) -> ToolProbe:
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", CLAUDE_OAUTH_KEYCHAIN_SERVICE],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return _claude_not_found(
            prereq, "`security find-generic-password` hung or could not run"
        )
    if result.returncode != 0:
        return _claude_not_found(
            prereq,
            f"no {CLAUDE_OAUTH_KEYCHAIN_SERVICE!r} item in the login Keychain "
            f"and no long-lived credential — {MINT_HINT}",
        )
    # Presence only (see module comment above) — no subscription tier is
    # available on darwin without reading the secret value.
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=True,
        version=None, min_version=prereq.min_version, meets_floor=None,
        what_breaks=prereq.what_breaks,
    )


def _probe_claude_credentials_linux(prereq: Prereq, _timeout: float) -> ToolProbe:
    path = _claude_credentials_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return _claude_not_found(
            prereq,
            f"{path} does not exist or is unreadable and no long-lived "
            f"credential is configured — {MINT_HINT}",
        )
    oauth = None
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            oauth = data.get("claudeAiOauth")
    except ValueError:
        oauth = None
    if not isinstance(oauth, dict):
        return _claude_not_found(
            prereq,
            f"{path} is not valid JSON or has no claudeAiOauth block — run "
            "`claude` (interactive login) on this machine to recreate it",
        )
    access_token = oauth.get("accessToken") or ""
    refresh_token = oauth.get("refreshToken") or ""
    if not access_token or not refresh_token:
        return _claude_not_found(
            prereq,
            f"{path} holds an empty accessToken or refreshToken — a failed "
            "background refresh can blank these while leaving "
            "refreshTokenExpiresAt looking alive (#3326) — run `claude` "
            "(or `claude setup-token`) on this machine to re-authenticate",
        )
    expires_at = oauth.get("expiresAt")
    refresh_expires_at = oauth.get("refreshTokenExpiresAt")
    now_ms = time.time() * 1000.0
    expires_at_known = isinstance(expires_at, (int, float)) and expires_at > 0
    refresh_expires_at_known = (
        isinstance(refresh_expires_at, (int, float)) and refresh_expires_at > 0
    )
    # #4011: on precision, the CLI's own token refresh rewrote this file
    # and left `refreshTokenExpiresAt` EARLIER than `expiresAt` — the
    # access token's own, much shorter-lived expiry — while the login kept
    # refreshing normally. That ordering is impossible for a healthy
    # credential (the refresh token must outlive the access token it mints),
    # so it is inconsistent metadata, not a real signal the session is
    # dead: ignore `refreshTokenExpiresAt` entirely in that shape rather
    # than trust a field the CLI evidently does not keep meaningful.
    refresh_expiry_inconsistent = (
        expires_at_known and refresh_expires_at_known
        and refresh_expires_at < expires_at
    )
    refresh_expired = (
        refresh_expires_at_known
        and refresh_expires_at < now_ms
        and not refresh_expiry_inconsistent
    )
    if refresh_expired:
        return _claude_not_found(
            prereq,
            f"{path}'s refreshTokenExpiresAt is in the past — run "
            "`claude` (or `claude setup-token`) on this machine to "
            "re-authenticate",
        )
    tier = oauth.get("subscriptionType") or oauth.get("rateLimitTier")
    # #3371: surface "whatever expiry is knowable" — `refreshTokenExpiresAt`
    # is the SESSION lifetime (weeks), not the short-lived access token's
    # `expiresAt` (hours, auto-refreshed and therefore not the thing an
    # operator needs forward visibility into). Published whenever it parses
    # as a real positive timestamp, even the #4011 inconsistent shape
    # (earlier than `expiresAt`) that `refresh_expired` above ignores for
    # dead/alive purposes — a negative "already expired" reading there
    # already falls outside `claude_credential_expiry_warning`'s warn
    # window, so it can't surface as a misleading "expiring soon". A
    # missing/garbled field degrades to `None` ("no expiry known"), never
    # to a fabricated one.
    known_expires_at = (
        float(refresh_expires_at)
        if isinstance(refresh_expires_at, (int, float)) and refresh_expires_at > 0
        else None
    )
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=True,
        version=tier, min_version=prereq.min_version, meets_floor=None,
        what_breaks=prereq.what_breaks, expires_at=known_expires_at,
    )


def _probe_claude_setup_token(prereq: Prereq) -> ToolProbe | None:
    """#3371 Part A: report on this host's long-lived `claude setup-token`
    credential, or `None` when it has not adopted one.

    Ordered AHEAD of the interactive-session probe below because
    `coord.claude_setup_token.inject_setup_token` — the only place a
    headless worker's environment is built — resolves the credential in
    exactly that order too. The probe must report on the credential the
    next dispatch will actually authenticate with; a probe that ranked the
    two sources differently from dispatch would be a split-brain answer to
    one question (#2096), which is precisely the failure #3371 exists to
    close.

    `expires_at` stays `None`: a minted setup-token publishes no expiry
    anywhere we can read, and `ToolProbe.expires_at`'s contract is that
    `None` means "no expiry known", never "does not expire".
    """
    status = load_setup_token()
    if not status.present:
        return None
    if not status.usable:
        return _claude_not_found(prereq, status.problem or "unusable credential")
    version = "subscription (setup-token)"
    if status.source == "env":
        version += f" via ${CLAUDE_OAUTH_TOKEN_ENV}"
    if status.note:
        version += f" — {status.note}"
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=True,
        version=version, min_version=prereq.min_version, meets_floor=None,
        what_breaks=prereq.what_breaks,
    )


def _probe_claude_credentials(prereq: Prereq, timeout: float) -> ToolProbe:
    """`custom_probe` backing the baseline `claude` prereq (#3326).

    Never raises — every failure mode (binary missing, file missing,
    unparsable file, empty/expired tokens, a hung `security` call on darwin)
    degrades to `found=False` with a `what_breaks` naming which one and the
    remedy, same contract as every other probe in this module.
    """
    if shutil.which(prereq.binary) is None:
        return _claude_not_found(prereq, "claude CLI not found on PATH")
    long_lived = _probe_claude_setup_token(prereq)
    if long_lived is not None:
        return long_lived
    if sys.platform == "darwin":
        return _probe_claude_credentials_darwin(prereq, timeout)
    return _probe_claude_credentials_linux(prereq, timeout)


# --- `nvim` capability: vimcode's oracle suite hard-fails without one (#3351) -
#
# vimcode's `tests/nvim_conformance.rs` (1,436 oracle-backed cases,
# vimcode#865) hard-fails on EVERY lane — Work and Test alike — when `nvim`
# is missing, unparseable, or older than vimcode's own `MIN_NVIM_VERSION`.
# There is no cross-repo import seam for that constant the way
# `GH_PR_CHECKS_JSON_MIN_VERSION` gives `gh` above (#1564's precedent is
# INSIDE this repo; vimcode is a different repo entirely) — so
# `NVIM_MIN_VERSION` below is a comment-linked duplicate, not a shared
# source of truth, and must be bumped by hand if vimcode's ever moves. A new
# cross-repo dependency just to import one constant would be a worse trade
# than a documented duplicate.
#
# This is the one prereq in this module that deliberately does NOT follow
# the "unparseable version degrades to unknown, assume fine" contract
# `ToolProbe.ok` documents for every other probe here (see `probe`'s
# nonzero-returncode branch and `test_unparseable_version_degrades_to_
# unknown_not_failure`). vimcode#865 already made the opposite call for its
# own in-suite check — fail closed rather than pass 1,436 vacuous cases —
# specifically because a missing/broken oracle is indistinguishable from a
# real Vim-compat regression once the suite goes green. Silently trusting
# an unparseable `nvim --version` banner here would just move that same
# silent-false-green one layer up the stack, which is the exact failure
# this prereq exists to catch. So `_probe_nvim` refuses (`meets_floor=False`)
# rather than shrugs (`meets_floor=None`) when the banner can't be parsed,
# and reports `found=False` outright on a hang, a nonzero exit, or a
# missing binary — the same fail-closed posture, applied one layer up.
NVIM_MIN_VERSION = "0.12"  # vimcode's MIN_NVIM_VERSION (vimcode#865)


def _probe_nvim(prereq: Prereq, timeout: float) -> ToolProbe:
    """`custom_probe` backing the `nvim` capability (#3351).

    See the module comment above `NVIM_MIN_VERSION` for why this refuses
    outright on an unparseable banner rather than degrading to "unknown,
    assume fine" the way the generic `probe()` path does. Never raises —
    same contract as every other probe in this module.
    """
    if shutil.which(prereq.binary) is None:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=f"nvim not found on PATH — {prereq.what_breaks}",
        )
    try:
        result = subprocess.run(
            [prereq.binary, *prereq.version_args],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=(
                f"`nvim --version` hung or could not run — {prereq.what_breaks}"
            ),
        )
    if result.returncode != 0:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=(
                f"`nvim --version` exited nonzero — {prereq.what_breaks}"
            ),
        )
    version = _parse_version(
        (result.stdout or "") + (result.stderr or ""), prereq.version_re
    )
    if version is None:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=True,
            version=None, min_version=prereq.min_version, meets_floor=False,
            what_breaks=(
                "`nvim --version` output did not match the expected 'NVIM "
                f"v<version>' banner — {prereq.what_breaks}"
            ),
        )
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=True,
        version=version, min_version=prereq.min_version,
        meets_floor=meets_floor(version, prereq.min_version),
        what_breaks=prereq.what_breaks,
    )


# --- `macos` capability: Accessibility / Screen Recording TRUST, not just
# the pyobjc bindings being importable (#3566) ---------------------------
#
# 2026-10-03's live `mac-native` bugbash attempts established that
# `pyobjc-quartz`/`pyobjc-application-services` being importable (the two
# `_probe_python_module` entries just below) says nothing about whether
# macOS's TCC subsystem has actually GRANTED this identity Accessibility or
# Screen Recording — `AXIsProcessTrusted()` came back `False` in every
# dispatched worker even after granting Accessibility to Homebrew's
# `Python.app` and restarting the agent. `/health` had nothing that could
# have caught this: no prereq asked the trust question at all, so a `macos`
# machine with the binding installed but untrusted read as fully healthy
# right up until a worker's first real `CGEventPost`/AX call silently did
# nothing (or, worse, got worked around unsafely — see
# `coord.mac_native_driver`'s frontmost-refusal docstring for what that
# looked like in practice).
#
# **Identity decision (ask #1).** `AXIsProcessTrusted()`/
# `CGPreflightScreenCaptureAccess()` are per-PROCESS-IDENTITY questions, not
# per-binary-on-PATH ones — TCC's grant is keyed to a specific executable
# (its code signature / ad-hoc identity), so asking the question from the
# wrong process proves nothing. Granting Homebrew's `Python.app` and asking
# from the long-lived `coord agent` process (as the first live attempt did)
# answers "does the AGENT have trust", not "does a WORKER have trust" —
# those are different processes (`launchd -> Python.app (agent) -> claude -p
# -> shell -> python`), and granting the versioned `claude` binary a build
# number ago would silently stop working on the next Claude Code update.
# Neither identity is stable enough to be "the" answer long-term — the
# durable fix is the one named in the issue: a small SIGNED HELPER binary at
# a fixed, unversioned path that owns every real AX/CGEvent/screencapture
# call, granted trust exactly once. Until that helper exists, these two
# probes ask the question the same way :class:`coord.mac_native_driver
# .MacOSCalls` itself will be asked it at run time: a fresh `sys.executable`
# subprocess (never the long-lived agent process's own cached TCC state),
# the same interpreter a dispatched worker's `shell -> python` hop resolves
# to. This is deliberately injectable via `subprocess.run` (patched in
# `tests/test_prereqs.py` with a scripted fake) rather than importing
# `ApplicationServices`/`Quartz` in-process — unlike the presence-only
# `_probe_python_module` checks above, these calls are NOT side-effect-free
# across every macOS version (older releases could resurface a one-time
# consent prompt), so they must never run inside the long-lived `/health`
# process itself.
_AX_TRUST_SCRIPT = (
    "import sys\n"
    "import ApplicationServices\n"
    "sys.exit(0 if ApplicationServices.AXIsProcessTrusted() else 1)\n"
)

_SCREEN_RECORDING_SCRIPT = (
    "import sys\n"
    "import Quartz\n"
    "sys.exit(0 if Quartz.CGPreflightScreenCaptureAccess() else 1)\n"
)


def _run_macos_trust_probe(
    prereq: Prereq, timeout: float, *, script: str, denied_reason: str,
) -> ToolProbe:
    """Shared body for :func:`_probe_macos_accessibility_trust` and
    :func:`_probe_macos_screen_recording` — runs *script* in a fresh
    `sys.executable` subprocess and classifies its exit code / stderr. See
    the module comment above for why this is a subprocess probe rather than
    an in-process import."""
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=(
                f"the trust-check subprocess hung or could not run — "
                f"{prereq.what_breaks}"
            ),
        )
    if result.returncode == 0:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=True,
            version="trusted", min_version=prereq.min_version, meets_floor=None,
            what_breaks=prereq.what_breaks,
        )
    stderr = (result.stderr or "").strip()
    if "ModuleNotFoundError" in stderr or "ImportError" in stderr:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=(
                f"pyobjc is not importable from {sys.executable} — "
                f"{prereq.what_breaks}"
            ),
        )
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=False,
        version=None, min_version=prereq.min_version, meets_floor=None,
        what_breaks=f"{denied_reason} — {prereq.what_breaks}",
    )


def _probe_macos_accessibility_trust(prereq: Prereq, timeout: float) -> ToolProbe:
    """`custom_probe` backing the `macos` capability's Accessibility-trust
    check (#3566, ask #2) — see the module comment above
    `_AX_TRUST_SCRIPT` for the identity rationale."""
    return _run_macos_trust_probe(
        prereq, timeout, script=_AX_TRUST_SCRIPT,
        denied_reason=(
            "AXIsProcessTrusted() is False for this process identity — "
            "grant Accessibility to it in System Settings -> Privacy & "
            "Security -> Accessibility, then relaunch the agent (#3566)"
        ),
    )


def _probe_macos_screen_recording(prereq: Prereq, timeout: float) -> ToolProbe:
    """`custom_probe` backing the `macos` capability's Screen-Recording-trust
    check (#3566, ask #2) — see the module comment above
    `_SCREEN_RECORDING_SCRIPT` for the identity rationale."""
    return _run_macos_trust_probe(
        prereq, timeout, script=_SCREEN_RECORDING_SCRIPT,
        denied_reason=(
            "CGPreflightScreenCaptureAccess() is False for this process "
            "identity — grant Screen Recording in System Settings -> "
            "Privacy & Security -> Screen Recording, then relaunch the "
            "agent (#3566)"
        ),
    )


# Required on every machine, no matter its declared capabilities — coord
# itself doesn't function without these.
BASELINE_PREREQS: tuple[Prereq, ...] = (
    Prereq(
        tool="git", binary="git", version_args=("--version",),
        version_re=r"git version (\S+)", min_version=None, capability=None,
        what_breaks="coord cannot inspect, commit, or push any repo",
    ),
    Prereq(
        tool="gh", binary="gh", version_args=("--version",),
        version_re=r"gh version (\S+)",
        # Single source of truth stays coord.github_ops — imported, not
        # duplicated, so the two never drift (#1564's own comment on the
        # constant flags exactly this risk).
        min_version=GH_PR_CHECKS_JSON_MIN_VERSION, capability=None,
        what_breaks=(
            "the CI merge gate cannot read check status — see "
            "coord.github_ops.GhTooOldForJsonChecks (#1564)"
        ),
    ),
    # #3326: see the module comment above `_probe_claude_credentials` for
    # why this is baseline (no machine can opt out of being asked to run
    # the default provider) and why it validates the credential file rather
    # than spawning `claude -p`.
    Prereq(
        tool="claude", binary="claude", version_args=(), version_re="",
        min_version=None, capability=None,
        what_breaks=(
            "every claude-provider dispatch (worker, reviewer, smoke, fix) "
            "authenticates as api_error at turn 1 and burns zero turns / $0 "
            "while looking dispatched (#3326)"
        ),
        custom_probe=_probe_claude_credentials,
    ),
)

# Gate a `coordinator.yml` `capabilities:` entry. Only probed for a machine
# that actually claims the matching capability (see `probe_all`) — a plain
# CLI-only box is never dinged for lacking a browser or GTK4.
CAPABILITY_PREREQS: tuple[Prereq, ...] = (
    Prereq(
        tool="cargo", binary="cargo", version_args=("--version",),
        version_re=r"cargo (\S+)", min_version=None, capability="rust",
        what_breaks="rust-capability work (cargo build/test) cannot run",
    ),
    Prereq(
        tool="python3", binary="python3", version_args=("--version",),
        version_re=r"Python (\S+)", min_version=None, capability="python",
        what_breaks="python-capability work cannot run",
    ),
    # tui/'s `--features gtk` build links against GTK4 via pkg-config
    # (tui/Cargo.toml: "GTK binary requires the `gtk` feature"); probing
    # pkg-config's module lookup is the cheapest real signal that the dev
    # libs (not just a runtime GTK) are actually present.
    Prereq(
        tool="gtk4", binary="pkg-config", version_args=("--modversion", "gtk4"),
        version_re=r"(\S+)", min_version=None, capability="gtk",
        what_breaks="the coord-tui `--features gtk` build cannot link against GTK4",
    ),
    # #3515: the `gtk-native` acceptance driver's own dependencies —
    # `coord.gtk_native_driver` imports `gi.repository.Atspi` and shells out
    # to `xdotool`/`xwd` (see `coord/gtk_native_driver.py`'s module docstring
    # and `pyproject.toml`'s `gtk-native` extra comment for the full list).
    Prereq(
        tool="gi", binary="", version_args=(), version_re="",
        min_version=None, capability="gtk",
        what_breaks=(
            "the gtk-native acceptance driver cannot import "
            "gi.repository.Atspi — `pip install 'code-coordinator"
            "[gtk-native]'` (plus the gir1.2-atspi-2.0/at-spi2-core/build-"
            "header system packages named in pyproject.toml's `gtk-native` "
            "extra comment, which pip cannot install)"
        ),
        custom_probe=_probe_python_module("gi"),
    ),
    Prereq(
        tool="xdotool", binary="xdotool", version_args=(), version_re="",
        min_version=None, capability="gtk",
        what_breaks=(
            "the gtk-native driver cannot drive `key`/`click` steps — "
            "`apt install xdotool`"
        ),
        custom_probe=_probe_binary_presence_only,
    ),
    Prereq(
        tool="xwd", binary="xwd", version_args=(), version_re="",
        min_version=None, capability="gtk",
        what_breaks=(
            "the gtk-native driver's per-window `capture` step (the "
            "evidence attached to every failing step) cannot run — "
            "`apt install x11-apps`"
        ),
        custom_probe=_probe_binary_presence_only,
    ),
    # #3515: `tui-pty`'s `pyte` is not gated behind a `tui-pty` CAPABILITY —
    # unlike `gtk`/`windows`/`macos`, no machine declares `tui-pty` in its
    # `capabilities:` list (it's a property of which REPOS a host serves,
    # see `coord.acceptance_drivers.repos_requiring_tui_pty`), so there is no
    # single capability string to hang this prereq off of the way the other
    # three are. Registered under all three native capabilities instead —
    # the same conservative "a native lane also needs tui-pty" rule
    # `coord.acceptance_drivers.lane_extras_for_machine`'s own fallback
    # applies on the install side (every native lane in this issue's own
    # incident table needed `pyte` too). Harmless if a host has more than
    # one native capability: `probe_all` dedupes by tool name, and the
    # check itself is identical regardless of which capability triggered it.
    Prereq(
        tool="pyte", binary="", version_args=(), version_re="",
        min_version=None, capability="gtk",
        what_breaks=_TUI_PTY_WHAT_BREAKS,
        custom_probe=_probe_python_module("pyte"),
    ),
    # `browser` gates Playwright acceptance suites in the repos this fleet
    # drives — the `coord-web` repo's `test:e2e` -> `playwright test` (it
    # lived at `coord/dashboard/webapp` in THIS repo until #2009 moved it
    # out; the capability is unchanged, only its subject repo) and the same
    # shape in consuming projects. See the block above
    # `PLAYWRIGHT_BROWSERS_PATH_ENV` for why these three and not `chromium`.
    #
    # `node` and `npm` are probed SEPARATELY on purpose: nvm ships them
    # together, but a hand-rolled PATH fix that resolves only one of them
    # reports the capability met while `npm run test:e2e` still dies — the
    # cargo-without-rustc false green called out in deploy/coord-agent.service.
    Prereq(
        tool="node", binary="node", version_args=("--version",),
        version_re=r"v?(\d\S*)", min_version=None, capability="browser",
        what_breaks=(
            "the Playwright suite cannot start — a worker inherits this "
            "agent's PATH (#402), so install the ~/.local/bin Node shim "
            "(deploy/node-shim.sh, #1678)"
        ),
    ),
    Prereq(
        tool="npm", binary="npm", version_args=("--version",),
        version_re=r"v?(\d\S*)", min_version=None, capability="browser",
        what_breaks=(
            "`npm ci` / `npm run test:e2e` cannot run, so the suite's own "
            "@playwright/test devDependency can never be installed"
        ),
    ),
    Prereq(
        tool="playwright-browsers", binary="", version_args=(), version_re="",
        min_version=None, capability="browser",
        what_breaks=(
            "@playwright/test has no bundled Chromium to launch — run "
            "`npx playwright install chromium` on this machine"
        ),
        custom_probe=_probe_playwright_browsers,
    ),
    # #1711: backs the `provider:opencode` capability (see
    # `coord.config.provider_capability` / `coord.providers.
    # guard_provider_machine_capability`) — a machine that declares it can
    # run the `opencode` provider gets probed here so `coord doctor`
    # distinguishes DECLARED (capability string present in
    # machines[].capabilities) from PROBED-AND-MET (the binary this probe
    # found on PATH), the same way `rust`/`gtk`/`browser` already do. Tool
    # name matches `coord.providers.opencode.DEFAULT_OPENCODE_BINARY`.
    Prereq(
        tool="opencode", binary="opencode", version_args=("--version",),
        version_re=r"v?(\d\S*)", min_version=None, capability=provider_capability("opencode"),
        what_breaks=(
            "an opencode-provider assignment cannot spawn on this machine "
            "— install the opencode CLI (https://github.com/sst/opencode) "
            "or drop `provider:opencode` from this machine's capabilities"
        ),
        custom_probe=_probe_opencode,
    ),
    Prereq(
        tool="agy", binary="agy", version_args=("--version",),
        version_re=r"v?(\d\S*)", min_version=None,
        capability=provider_capability("antigravity"),
        what_breaks=(
            "an antigravity-provider assignment cannot spawn on this machine "
            "— install the Antigravity CLI (`agy`) or drop "
            "`provider:antigravity` from this machine's capabilities"
        ),
        custom_probe=_probe_antigravity,
    ),
    # #2952: backs the `windows` capability — dell64's WSL-side cross-compile
    # to `x86_64-pc-windows-msvc` via cargo-xwin, routing quadraui's
    # `src/win/` (and vimcode's equivalent) Win-GUI work. Two independent
    # things can silently regress in that one home directory: the
    # `cargo-xwin` binary (`~/.cargo/bin`) and the rustup target (see
    # `_probe_windows_msvc_target` above for why that one needs its own
    # custom probe rather than a plain binary check).
    Prereq(
        tool="cargo-xwin", binary="cargo-xwin", version_args=("--version",),
        version_re=r"(\d+\.\d+\.\d+\S*)", min_version=None, capability="windows",
        what_breaks=(
            "quadraui's `--target x86_64-pc-windows-msvc` cross-compile "
            "cannot link against the MSVC CRT/SDK — `cargo install "
            "cargo-xwin`"
        ),
    ),
    Prereq(
        tool="windows-msvc-target", binary="", version_args=(), version_re="",
        min_version=None, capability="windows",
        what_breaks=(
            f"`rustup target add {WINDOWS_MSVC_TARGET}` is missing from an "
            "installed toolchain — quadraui pins one in rust-toolchain.toml, "
            "so add the target to it explicitly, not just the default "
            "toolchain (#2952)"
        ),
        custom_probe=_probe_windows_msvc_target,
    ),
    # #3515: the `win-native` acceptance driver's own Python dependency.
    # `comtypes` carries a `sys_platform == 'win32'` marker in `pyproject.
    # toml` for a real reason a plain in-process probe cannot paper over:
    # dell64's `windows` capability is backed by a WSL-hosted (Linux) agent
    # venv, and `pip install` on Linux resolves the marker to "skip this
    # dependency" — there is structurally no way for an import check run in
    # THAT venv to ever see `comtypes` importable, no matter what gets
    # pip-installed into it. `_probe_comtypes` below is WSL-aware: on a WSL
    # host it checks the real Windows-side venv `coord.win_native_bridge`
    # bootstraps instead of this process's own interpreter (see that
    # module's docstring for the full WSL->Windows mechanism and
    # `coord.acceptance_drivers._run_win_native`, its one caller at run
    # time). Everywhere else (native Windows, or no `windows` capability at
    # all) this is exactly `_probe_python_module("comtypes")`.
    Prereq(
        tool="comtypes", binary="", version_args=(), version_re="",
        min_version=None, capability="windows",
        what_breaks=(
            "the win-native acceptance driver cannot import comtypes (the "
            "UI Automation client) — on native Windows, `pip install "
            "'code-coordinator[win-native]'`; on a WSL-hosted agent (e.g. "
            "dell64), `python -m coord.win_native_bridge --ensure` "
            "bootstraps the Windows-side venv this needs (also run "
            "automatically by `install-agent.sh`/a fleet roll when the "
            "`windows` capability is declared) — see that module's "
            "docstring if it still reads unmet after that"
        ),
        custom_probe=_probe_comtypes,
    ),
    Prereq(
        tool="pyte", binary="", version_args=(), version_re="",
        min_version=None, capability="windows",
        what_breaks=_TUI_PTY_WHAT_BREAKS,
        custom_probe=_probe_python_module("pyte"),
    ),
    # #3515: backs a future `macos` capability the same way `gtk`/`windows`
    # back `gtk-native`/`win-native` above — see `coord.acceptance_drivers
    # .LANE_CAPABILITY_EXTRAS`. No machine declares `macos` today (macmini's
    # own capabilities are `[python, rust]`, not `macos` — `docs/
    # MAC_MINI.md`), but `probe_all` only probes a capability a machine
    # actually claims, so registering these ahead of that declaration costs
    # nothing and avoids a second silent "no fleet roll ever installed
    # this" gap the moment an operator DOES add `macos` to a machine.
    Prereq(
        tool="pyobjc-quartz", binary="", version_args=(), version_re="",
        min_version=None, capability="macos",
        what_breaks=(
            "the mac-native acceptance driver cannot import Quartz (real "
            "CGEvent input) — `pip install 'code-coordinator[mac-native]'`"
        ),
        custom_probe=_probe_python_module("Quartz"),
    ),
    Prereq(
        tool="pyobjc-application-services", binary="", version_args=(),
        version_re="", min_version=None, capability="macos",
        what_breaks=(
            "the mac-native acceptance driver cannot probe the "
            "Accessibility (AX) tree — `pip install 'code-coordinator"
            "[mac-native]'`"
        ),
        custom_probe=_probe_python_module("ApplicationServices"),
    ),
    Prereq(
        tool="pyte", binary="", version_args=(), version_re="",
        min_version=None, capability="macos",
        what_breaks=_TUI_PTY_WHAT_BREAKS,
        custom_probe=_probe_python_module("pyte"),
    ),
    # #3566: TRUST, not just the binding being importable — see the module
    # comment above `_AX_TRUST_SCRIPT` for the full identity rationale. A
    # `macos` machine whose pyobjc bindings import fine but whose worker
    # identity was never granted Accessibility/Screen Recording must read
    # as UNMET here, so `dispatch_smoke`/bugbash refuse to route to it
    # instead of discovering the gap mid-run (ask #2's acceptance bar).
    Prereq(
        tool="macos-accessibility-trust", binary="", version_args=(),
        version_re="", min_version=None, capability="macos",
        what_breaks=(
            "the mac-native driver cannot send any CGEvent key/click or "
            "read the AX tree — every step after `launch` would fail (or, "
            "worse, a worker could improvise an unsafe workaround, #3566)"
        ),
        custom_probe=_probe_macos_accessibility_trust,
    ),
    Prereq(
        tool="macos-screen-recording", binary="", version_args=(),
        version_re="", min_version=None, capability="macos",
        what_breaks=(
            "the mac-native driver's `capture` / failing-step evidence "
            "step (`screencapture -l <window_id>`) produces an empty or "
            "permission-denied image — failures ship with no evidence"
        ),
        custom_probe=_probe_macos_screen_recording,
    ),
    # #3233: backs the `azure` capability routing `**/*.tf` (terraform
    # driver, #3230 child 1). See the module comment above
    # `_probe_azure_credentials` for why this cannot be a plain
    # `az --version` binary probe.
    Prereq(
        tool="az", binary="az", version_args=(), version_re="",
        min_version=None, capability="azure",
        what_breaks=(
            "terraform-lane (.tf) work routed to this machine cannot "
            "authenticate against Azure"
        ),
        custom_probe=_probe_azure_credentials,
    ),
    # #3351 (vimcode#865): backs the `nvim` capability — vimcode's own
    # nvim-conformance oracle (1,436 cases) hard-fails on every lane when
    # `nvim` is absent, unparseable, or below `NVIM_MIN_VERSION`. See the
    # module comment above `NVIM_MIN_VERSION` for the fail-closed posture
    # and why this cannot use the generic lenient probe path.
    Prereq(
        tool="nvim", binary="nvim", version_args=("--version",),
        version_re=r"NVIM v(\S+)", min_version=NVIM_MIN_VERSION,
        capability="nvim",
        what_breaks=(
            "the vimcode nvim-conformance suite hard-fails (vimcode#865), "
            "turning every vimcode leg red with a failure that looks like "
            "a Vim-compat regression"
        ),
        custom_probe=_probe_nvim,
    ),
)

ALL_PREREQS: tuple[Prereq, ...] = BASELINE_PREREQS + CAPABILITY_PREREQS

# Every capability name any `CAPABILITY_PREREQS` entry gates, in one place
# (#2913). `probe_all()` restricts probing to a caller-supplied capability
# set so a normal, fully-configured machine never pays to probe a browser
# or GTK4 it never claimed — but that same restriction silently defeats
# `unmet_capabilities()` for a config-free agent (docs/EPHEMERAL_WORKERS.md):
# its OWN `capabilities` is `[]` by construction (nothing to declare — the
# coordinator's `coordinator.yml` supplies capabilities at dispatch time,
# not this process), so `probe_all(self.capabilities)` never probes cargo,
# python3, or any other capability-gated tool, and the #1570 D cross-check
# has nothing to compare against. `AgentServer._cached_tool_versions`
# (coord/agent.py) passes this set instead of `self.capabilities` for a
# config-free agent, so `/health` always reports the truth about what is
# actually on the box regardless of what config, if any, this process
# itself holds.
ALL_CAPABILITY_NAMES: frozenset[str] = frozenset(
    p.capability for p in CAPABILITY_PREREQS if p.capability is not None
)


def _parse_version(text: str, pattern: str) -> str | None:
    match = re.search(pattern, text)
    return match.group(1) if match else None


def _version_tuple(version: str) -> tuple[int, ...]:
    """Best-effort numeric tuple for comparison ("2.86.0" -> (2, 86, 0)).

    Non-numeric segments (pre-release suffixes etc.) collapse to 0 rather
    than raising — this only needs to be right for well-formed dotted
    versions, and must never blow up a probe over an odd one.
    """
    parts = []
    for segment in re.split(r"[.\-+]", version):
        match = re.match(r"\d+", segment)
        parts.append(int(match.group(0)) if match else 0)
    return tuple(parts)


def meets_floor(version: str, min_version: str) -> bool:
    """Whether `version` is >= `min_version`, comparing dotted numerics.

    Zero-pads the shorter tuple before comparing — plain tuple comparison
    would otherwise rank "2.86" below "2.86.0" (a shorter-but-equal prefix
    tuple compares as less than a longer one), which is wrong: they're the
    same version.
    """
    v = _version_tuple(version)
    m = _version_tuple(min_version)
    width = max(len(v), len(m))
    v = v + (0,) * (width - len(v))
    m = m + (0,) * (width - len(m))
    return v >= m


def probe(prereq: Prereq, *, timeout: float = DEFAULT_PROBE_TIMEOUT) -> ToolProbe:
    """Run `prereq`'s version probe and classify the result.

    Never raises — a missing binary, a hang, or unparsable output all
    degrade to a `ToolProbe` describing that, rather than blowing up a
    `/health` response or a `coord doctor` sweep over one flaky tool.
    """
    if prereq.custom_probe is not None:
        try:
            return prereq.custom_probe(prereq, timeout)
        except Exception:
            # Same contract as the binary path: a broken probe degrades to
            # "not found" rather than taking down /health.
            return ToolProbe(
                tool=prereq.tool, capability=prereq.capability, found=False,
                version=None, min_version=prereq.min_version, meets_floor=None,
                what_breaks=prereq.what_breaks,
            )
    if shutil.which(prereq.binary) is None:
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=prereq.what_breaks,
        )
    try:
        result = subprocess.run(
            [prereq.binary, *prereq.version_args],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        # Present per `which` but unrunnable/hung — still "found" (the
        # binary exists), version simply couldn't be determined.
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=True,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=prereq.what_breaks,
        )
    if result.returncode != 0:
        # The binary exists (`which` found it) but the version probe itself
        # failed — e.g. `pkg-config --modversion gtk4` exits nonzero with a
        # "not found in the pkg-config search path" message on stdout/stderr
        # when the dev libs aren't installed. That error text is not a
        # version string, and for a subcommand-lookup probe like this one a
        # nonzero exit *is* the "not present" signal for the capability
        # being probed — treat it as not found rather than risk
        # `_parse_version` extracting a bogus token (e.g. "Package") from
        # the error message and reporting a garbage version as ok=True.
        return ToolProbe(
            tool=prereq.tool, capability=prereq.capability, found=False,
            version=None, min_version=prereq.min_version, meets_floor=None,
            what_breaks=prereq.what_breaks,
        )
    version = _parse_version((result.stdout or "") + (result.stderr or ""), prereq.version_re)
    floor_ok = None
    if version is not None and prereq.min_version is not None:
        floor_ok = meets_floor(version, prereq.min_version)
    return ToolProbe(
        tool=prereq.tool, capability=prereq.capability, found=True,
        version=version, min_version=prereq.min_version, meets_floor=floor_ok,
        what_breaks=prereq.what_breaks,
    )


def probe_all(
    capabilities: Iterable[str] = (), *, timeout: float = DEFAULT_PROBE_TIMEOUT
) -> dict[str, ToolProbe]:
    """Probe every baseline prereq plus every prereq gating a capability in
    `capabilities` (typically a machine's declared `capabilities:` list).

    Returns a dict keyed by tool name — JSON-friendly via `ToolProbe.to_dict`
    for embedding in a `/health` response.
    """
    caps = set(capabilities)
    relevant = list(BASELINE_PREREQS) + [
        p for p in CAPABILITY_PREREQS if p.capability in caps
    ]
    return {p.tool: probe(p, timeout=timeout) for p in relevant}


def tool_versions_summary(probes: dict[str, ToolProbe]) -> dict[str, dict]:
    """JSON-friendly form of `probe_all()`'s result."""
    return {tool: p.to_dict() for tool, p in probes.items()}


def tool_probe_from_dict(tool: str, info: dict) -> ToolProbe:
    """Reconstruct a :class:`ToolProbe` from one entry of a `/health`
    response's `tool_versions` dict (the shape :meth:`ToolProbe.to_dict`
    produces).

    #3371 / #2096 ("one question, one answer"): this is the ONE place a
    `/health` payload's raw probe dict is turned back into a `ToolProbe` so
    ``.ok`` can be asked of it. Before this existed, `coord doctor` did this
    reconstruction inline and nothing else could reuse it — a second caller
    (:func:`claude_credential_ok`, added the same issue) would otherwise
    have had to re-derive its own opinion of "is this probe OK" from the
    raw dict fields, which is exactly the split-brain #2096 warns about.
    `what_breaks` is not part of the wire payload (`to_dict()` omits it —
    it is prose for a human reading `coord doctor`'s own probe table, not a
    live probe's `Prereq.what_breaks`), so it is left empty here; nothing
    downstream reads it off a reconstructed probe.
    """
    return ToolProbe(
        tool=tool,
        capability=info.get("capability"),
        found=bool(info.get("found", False)),
        version=info.get("version"),
        min_version=info.get("min_version"),
        meets_floor=info.get("meets_floor"),
        what_breaks="",
        expires_at=info.get("expires_at"),
    )


def claude_credential_ok(tool_versions: dict | None) -> bool:
    """Can this machine's default-provider (`claude`) OAuth credential
    authenticate right now?

    Single source of truth for that question (#3371, #2096's "one question,
    one answer"): `coord doctor` and `coord plan`'s routing filter
    (`coord.brain.build_prompt`) must both answer it by calling THIS, not
    by maintaining two independent opinions derived from the same
    `tool_versions["claude"]` dict that could silently drift apart — see
    #3367/#3368/#3369's incident, where nothing upstream of a failed
    dispatch treated a dead credential as disqualifying at all.

    Degrades to `True` ("assume healthy") when `tool_versions` is missing
    entirely, or has no `claude` entry — an agent that predates #3326's
    probe, or one whose `/health` call itself failed and left this field
    unset, must not be newly treated as broken. That matches every other
    `tool_versions` consumer's degrade-to-unknown stance (`coord doctor`'s
    "no tool_versions in /health" branch; `unmet_capabilities`'s `p is
    None` skip).
    """
    if not tool_versions:
        return True
    info = tool_versions.get("claude")
    if not isinstance(info, dict):
        return True
    return tool_probe_from_dict("claude", info).ok


#: How far ahead of a KNOWN `claude` credential expiry `coord doctor` warns
#: (#3371 — the operator's own complaint was "no insight into when it
#: expires", not just "no insight that it already has"). 3 days: the fleet
#: table in #3371's evidence shows access-token churn on the order of
#: hours, but the underlying session/refresh-token lifetime is "a few
#: weeks" per the same report — 3 days gives a human time to notice a
#: `coord doctor` run and re-authenticate before the #3367 incident (four
#: zero-cost dispatch failures before anyone noticed) repeats. Only ever
#: fires when `expires_at` is actually known (see `ToolProbe.expires_at`'s
#: docstring) — silence here is "no expiry known", never "not expiring".
CLAUDE_CREDENTIAL_EXPIRY_WARN_SECONDS = 3 * 24 * 3600.0


def claude_credential_expiry_warning(info: dict, *, now: float | None = None) -> str | None:
    """Human-readable warning when *info* (one `tool_versions["claude"]`
    entry) names a known expiry within
    :data:`CLAUDE_CREDENTIAL_EXPIRY_WARN_SECONDS`, else `None`.

    Only meaningful for a probe that is currently `ok` — an already-dead
    credential is reported by the ordinary `✗ claude: ...` line `coord
    doctor` already renders (via `tool_probe_from_dict(...).ok`), and
    re-flagging it here as "expiring soon" would just be a second, weaker
    name for the same failure. Callers should check `.ok` first.

    *now* defaults to `time.time() * 1000` (`expires_at` is epoch
    milliseconds, matching `claudeAiOauth.refreshTokenExpiresAt`); overridable
    for tests.
    """
    expires_at = info.get("expires_at") if isinstance(info, dict) else None
    if not isinstance(expires_at, (int, float)) or expires_at <= 0:
        return None
    now_ms = (time.time() if now is None else now) * 1000.0
    remaining_seconds = (expires_at - now_ms) / 1000.0
    if remaining_seconds <= 0 or remaining_seconds > CLAUDE_CREDENTIAL_EXPIRY_WARN_SECONDS:
        return None
    remaining_days = remaining_seconds / 86400.0
    return (
        f"claude credential expires in ~{remaining_days:.1f} day(s) — "
        "re-authenticate (`claude` or `claude setup-token`) before it does "
        "(#3371)"
    )


def unmet_capabilities(
    capabilities: Iterable[str], probes: dict[str, ToolProbe]
) -> dict[str, list[str]]:
    """Cross-reference declared `capabilities` against `probes` (typically
    from a `/health` response's `tool_versions`, already restricted to that
    machine's own advertised capabilities).

    Returns `{capability: [reason, ...]}` for every capability whose backing
    tool(s) failed their probe — empty dict when everything declared checks
    out. A capability with no registered prereq (nothing in
    `CAPABILITY_PREREQS` names it) is silently skipped, not flagged — an
    unprobed claim is not (yet) a *known-broken* one; this only reports
    claims this module can actually verify.

    The `p is None` skip is meant for exactly one case: an agent whose
    `/health` predates this module probing that particular tool at all.
    Before #2913 it also silently swallowed a second, permanent case — a
    config-free agent (`self.capabilities == []`) whose `probes` therefore
    never included the caller's `required_caps` in the first place, so
    `dispatch_smoke`'s #1570 D cross-check verified nothing for exactly the
    machines it exists to protect. `AgentServer._cached_tool_versions`
    closes that by probing `ALL_CAPABILITY_NAMES` (not `self.capabilities`)
    when the agent is config-free, so `probes` passed in here now genuinely
    covers every capability this function is asked about, and `p is None`
    goes back to meaning only "predates the probe" — see coord/agent.py.
    """
    unmet: dict[str, list[str]] = {}
    for cap in capabilities:
        reasons = []
        for prereq in CAPABILITY_PREREQS:
            if prereq.capability != cap:
                continue
            p = probes.get(prereq.tool)
            if p is None:
                continue  # not probed — nothing to report either way
            if not p.found:
                reasons.append(f"{prereq.tool} not found ({prereq.what_breaks})")
            elif p.min_version is not None and p.meets_floor is False:
                reasons.append(
                    f"{prereq.tool} {p.version} < required {p.min_version} "
                    f"({prereq.what_breaks})"
                )
        if reasons:
            unmet[cap] = reasons
    return unmet
