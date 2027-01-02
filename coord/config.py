"""Parse and validate coordinator.yml."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import socket
import subprocess
import sys
# `from datetime import time` below shadows the stdlib `time` module in this
# namespace, so the monotonic clock is imported under an explicit alias.
import time as time_module
from dataclasses import dataclass, field, fields, replace
from datetime import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from coord.liveness_auditor import (
    DEFAULT_DEBOUNCE_SECONDS as DEFAULT_LIVENESS_DEBOUNCE_SECONDS,
    DEFAULT_MODEL as DEFAULT_LIVENESS_MODEL,
    DEFAULT_STRIKES as DEFAULT_LIVENESS_STRIKES,
    DEFAULT_TIMEOUT_SECONDS as DEFAULT_LIVENESS_TIMEOUT_SECONDS,
)
from coord.models import (
    BoardDoctorRepoConfig,
    IntegrationSurface,
    Machine,
    QuietHours,
    Repo,
    RideAlongRepoConfig,
    TrancheRepoConfig,
    WorkerPermissionsConfig,
)
from coord.platform_paths import default_coord_dir
from coord.sql import DIALECT_POSTGRES, DIALECT_SQLITE
from coord.uat_checks import HeaderAssertion, UatCheckConfig, UatChecks


DEFAULT_CONFIG_PATH = Path("coordinator.yml")

# Canonical config home — works on a machine that has no repo checkout, mirroring
# where ``~/.coord/coord.db`` and ``~/.coord/client.toml`` already live.  This is
# the recommended location; ``./coordinator.yml`` stays a development fallback.
#
# USER_CONFIG_PATH is resolved lazily via __getattr__ below (#2781), not bound
# here at import time -- see that function's docstring.


def __getattr__(name: str) -> Path:
    """PEP 562 lazy fallback for ``USER_CONFIG_PATH`` (#2781).

    Pre-#2781 this was bound eagerly at import time, so ``$COORD_DIR`` set
    *after* this module was first imported -- e.g. by a pytest fixture --
    never reached it, unlike :func:`default_coord_dir` itself which is
    "computed fresh on every call" by design. This only engages when the
    name hasn't been bound directly in this module's namespace, so
    ``monkeypatch.setattr(coord.config, "USER_CONFIG_PATH", ...)`` (used
    throughout the test suite) still takes priority exactly as before:
    Python calls ``__getattr__`` only when normal attribute lookup fails.
    """
    if name == "USER_CONFIG_PATH":
        return default_coord_dir() / "coordinator.yml"
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def resolve_config_path() -> Path:
    """Resolve which ``coordinator.yml`` to load when no explicit path is given.

    Search order (first existing file wins):

    1. ``$COORD_CONFIG`` (if set) — explicit override.
    2. ``~/.coord/coordinator.yml`` — the canonical home (no repo checkout needed).
    3. ``./coordinator.yml`` — CWD, for development / the repo checkout.

    When none exist the canonical home path is returned so the "not found" error
    points operators at the recommended location rather than at the CWD.
    """
    env = os.environ.get("COORD_CONFIG")
    if env:
        return Path(env).expanduser()
    user_config_path = sys.modules[__name__].USER_CONFIG_PATH
    for candidate in (user_config_path, DEFAULT_CONFIG_PATH):
        if candidate.exists():
            return candidate
    return user_config_path


def is_canonical_config_path(path: Path) -> bool:
    """Whether *path* is what :func:`resolve_config_path` resolves to *right now*.

    #2208: a coord command run with an explicit ``--config <file>`` pointed
    somewhere other than the fleet's real config — a scratch fixture, a
    CI-only stub someone wrote specifically so ``coord.config.load()`` has
    something to parse — is not a request to redefine the fleet. This gates
    the shared machines/pipeline DB snapshot (``_save_config_snapshot`` in
    ``coord/commands/_common.py``): only a *path* that matches the ordinary
    resolution order ($COORD_CONFIG → ``~/.coord/coordinator.yml`` →
    ``./coordinator.yml``) counts as canonical and is allowed to overwrite
    that shared table. An explicit ``--config`` that happens to name the
    same file the default resolution would have picked still counts as
    canonical — this only catches a genuine *override*.
    """
    candidate = Path(path).expanduser().resolve()
    canonical = resolve_config_path().expanduser().resolve()
    return candidate == canonical


# Safety-by-default: repos without explicit worker_permissions get this deny-list.
#
# #2314: every ``Bash(<verb> <flag> *)`` entry only matches *flag* IMMEDIATELY
# after *verb* — a worker that inserted one more flag first (or swapped a
# combined short flag's letter order) sailed straight through undetected. The
# `git push`/`rm` entries below each pair the original adjacent form with a
# reordering-safe one (an interior ``*`` before the flag, or — for `rm` — the
# `-fr` letter-swap of `-rf`); this is the "audit other Bash(...) deny
# patterns for the same positional weakness" half of #2314, not exhaustive
# (it does not attempt to catch shell chaining/subshells, which is a
# different, much larger problem than argv flag position).
DEFAULT_DENY_COMMANDS: list[str] = [
    "Bash(gh *)",
    "Bash(git push --force *)",
    "Bash(git push -f *)",
    "Bash(git push * --force *)",
    "Bash(git push * -f *)",
    "Bash(git reset --hard *)",
    "Bash(git reset * --hard *)",
    "Bash(git branch -D *)",
    "Bash(git branch * -D *)",
    "Bash(git checkout -- .)",
    "Bash(git clean -f *)",
    "Bash(git clean * -f *)",
    "Bash(rm -rf *)",
    "Bash(rm -fr *)",
    # #2314: a worker ran `pip install --break-system-packages -e .` — an
    # editable install of coord's own source re-links (or, combined with
    # `--user`/`--break-system-packages`, outright shadows) the interpreter
    # `coord` itself is running under, out from under this and every other
    # session on the box (see coord/cli.py's
    # `_warn_if_source_install_drift`/`_editable_checkout_drift`). The old
    # single `Bash(pip install -e *)` entry only matched `-e` IMMEDIATELY
    # after `install`, so putting any other flag first evaded it entirely.
    # Every entry below is duplicated with a leading `*` (covers `python -m
    # pip install ...` / `python3 -m pip install ...`, which reach the exact
    # same installer) and, for `-e`/`--editable` specifically, ALSO with an
    # interior `*` before the flag (covers it appearing anywhere in argv,
    # not just first) — the adjacent form alone still catches
    # `pip install -e --break-system-packages .` (the flag being pushed
    # AFTER `-e` doesn't break the immediate `install -e` adjacency), but
    # not `pip install --break-system-packages -e .` (something pushed
    # BEFORE it).
    "Bash(pip install -e *)",
    "Bash(*pip install -e *)",
    "Bash(pip install * -e *)",
    "Bash(*pip install * -e *)",
    "Bash(pip install --editable *)",
    "Bash(*pip install --editable *)",
    "Bash(pip install * --editable *)",
    "Bash(*pip install * --editable *)",
    # `--break-system-packages` / `--user` are denied INDEPENDENTLY of
    # `-e`/`--editable` — either flag alone, on a perfectly ordinary
    # non-editable `pip install`, still lets a worker write into (or
    # reconfigure) the interpreter coord itself runs under. No adjacency
    # requirement at all: both are boolean flags a real `pip install`
    # invocation can place anywhere after `install`.
    "Bash(pip install *--break-system-packages*)",
    "Bash(*pip install *--break-system-packages*)",
    "Bash(pip install *--user*)",
    "Bash(*pip install *--user*)",
]


class ConfigError(Exception):
    """Raised when coordinator.yml is missing, malformed, or fails validation."""


# #3489: default repo-relative directory a repo's shared, backend-neutral
# conformance scenarios live in when `reviews.require_shared_scenario`
# opts a repo in with `true` rather than an explicit path string. Matches
# quadraui's actual `tests/conformance/scenarios/*.scn.json` layout.
DEFAULT_SHARED_SCENARIO_DIR = "tests/conformance/scenarios"


@dataclass
class HooksConfig:
    on_round_complete: list[str] = field(default_factory=list)
    on_session_end: list[str] = field(default_factory=list)


@dataclass
class ReviewsConfig:
    """Adversarial code review settings.

    `enabled=True` by default. When enabled, `coord pr` auto-dispatches an
    adversarial review to a different machine after the PR worker is sent.
    Completion of a "work" assignment via reconciliation also triggers review
    dispatch automatically (see coord/review.py). Set `enabled: false` in
    coordinator.yml to opt out.
    """

    enabled: bool = True
    auto_dispatch: bool = True
    require_approval: bool = False
    # #1811: optional provider override for the REVIEW dispatch, independent
    # of the repo's own worker provider (`Repo.provider`). Threaded as
    # `spec_provider` at both `guard_unattended_dispatch` call sites in
    # coord/review.py — same precedence seam `resolve_provider_name` already
    # implements (spec > repo > providers.default), just given a review-only
    # entry point. `None` (the default) inherits `repo.provider` exactly as
    # before this field existed — no existing deployment's behavior changes.
    # Without this, the only way to review a repo pinned to a second backend
    # (e.g. `provider: opencode`) is to let the review silently inherit that
    # same backend — sharing the worker's model family removes the "zero
    # shared context" independence adversarial review depends on. Validated
    # against `providers.definitions` at parse time in `_parse_reviews` (an
    # unknown name is a config error, not a dispatch-time surprise); the
    # `human_attended_only` TOS gate (#437) still applies to whatever this
    # resolves to, same as `repo.provider`.
    provider: str | None = None
    reviewer_prompt: str = ""
    checklist: list[str] = field(default_factory=lambda: [
        "Check for platform-specific code in shared/cross-platform paths",
    ])
    repo_overrides: dict[str, list[str]] = field(default_factory=dict)
    # #3489: opt-in review rule — "if it works in one backend it works in
    # all" only holds when behaviour is tested ONCE, through a shared,
    # backend-neutral scenario suite every backend runs (quadraui's
    # `tests/conformance/scenarios/*.scn.json` through `ConformanceDriver`).
    # Without this, reviewers happily accept a single-backend test and the
    # suites go lopsided — vimcode's driver suites are ~277 GTK / ~159 TUI /
    # ~22 macOS / ~9 Windows `#[test]`s, and quadraui has only 19 shared
    # scenarios to date.
    #
    # Keyed by repo name -> the repo-relative directory its shared scenarios
    # live in (e.g. `tests/conformance/scenarios`). A repo absent from this
    # mapping has NOT opted in and the rule is completely inert for it —
    # `coord.review.diff_missing_shared_scenario` returns False before
    # looking at the diff at all, so repos that don't declare a conformance
    # suite see no behavior change from this feature existing. `true` (bool)
    # is shorthand for `_DEFAULT_SHARED_SCENARIO_DIR` (parsed in
    # `_parse_reviews`); an explicit string names a repo-specific location.
    #
    # Enforcement mirrors CLAUDE.md's existing black-box-coverage rule
    # (`coord.review.diff_missing_test_coverage`, #2192): a free, path-only,
    # non-blocking static nudge feeds the reviewer's own judgment via
    # `build_review_briefing`'s prompt text, which names the rule and the
    # repo's scenario directory and instructs the reviewer to request-changes
    # when a behaviour-changing diff adds only a single-backend test. Pure
    # refactors / internal-only changes stay exempt, the same way CLAUDE.md's
    # black-box rule exempts them — honored the same way, by the diff simply
    # touching no user-visible source, or by the worker's own stated
    # refactor/internal-only claim in `completion_summary`.
    require_shared_scenario: dict[str, str] = field(default_factory=dict)
    # Flood guard (incident 2026-06-08): bound *bulk* review dispatch so a
    # backlog "unmasking" (e.g. removing a gate that had been suppressing
    # reviews) can't fire hundreds of metered `claude -p` reviews in one pass.
    # See coord.review.dispatch_pending_reviews.
    max_auto_dispatch_per_pass: int = 5  # cap reviews dispatched per reconcile/notify pass (0 = unbounded)
    flood_threshold: int = 12  # if more rows than this are pending review in one pass, refuse all (0 = no surge gate)
    allow_review_flood: bool = False  # override the surge gate (or set env COORD_ALLOW_REVIEW_FLOOD=1)
    # #1488: sanity bound (additions+deletions) for `coord review-reaffirm` —
    # the audited escape hatch that re-points a stale-but-content-changed
    # approval's `review_head_sha` to the branch's current head instead of
    # requiring a full re-review. A mechanical conflict-resolution delta is
    # tens of lines; anything past this is refused outright (no override
    # flag) so the command can never be used to wave through a genuine
    # rewrite. 0 disables the bound (not recommended).
    reaffirm_max_diff_lines: int = 300
    # #4174: reuse check — ask the reviewer to search the repo for an
    # existing equivalent of every substantial new function/type/impl block
    # in a `type="work"` diff before accepting it, instead of only judging
    # the diff against CLAUDE.md and correctness. Defaults to `True` (unlike
    # `require_shared_scenario`, which defaults opted-out) because it adds
    # reviewer instructions, not a mechanical mandatory-request-changes gate
    # — a repo that wants the old behavior opts out with
    # `reviews.reuse_check: false`. See `coord.review.reuse_check_focus_lines`.
    reuse_check: bool = True


@dataclass
class ConcurrencyConfig:
    max_workers: int = 2
    stagger_seconds: float = 30.0
    backoff_base: float = 60.0
    max_retries: int = 3
    auto_reassign: bool = False
    stale_threshold: int = 3
    # Spawn `claude -p` through a transient `bash -c 'exec ...'` parent so the
    # immediate parent of claude is a short-lived shell. This is the upstream
    # headline fix for the daemon-spawn freeze (anthropics/claude-code#56268).
    bash_wrap_spawn: bool = True
    # First-output (TTFT) watchdog: if a worker produces zero output within
    # this many seconds, kill its process group and fail the assignment so the
    # auto_reassign path re-dispatches it. 0 disables the watchdog. This only
    # catches truly silent hangs — a rate-limited worker still emits output and
    # therefore passes the check.
    first_output_timeout: float = 600.0
    # Remote interactive-session staleness timeout (#588).  After a remote
    # ``claude-pty`` assignment has been running for longer than this many
    # hours, each reconcile pass probes the remote tmux session via SSH.  If
    # the session is dead (tmux has-session exits 1) the coordinator calls
    # ``finalize_remote_interactive_exit`` to push any commits and release the
    # machine slot.  If SSH is unreachable, a warning is emitted instead.
    # Default is 12 hours — generous enough that a genuinely long session is
    # never interrupted, but tight enough to catch orphaned rows from crashed
    # sessions overnight.  Set to 0 to disable the sweep entirely.
    interactive_session_timeout_hours: float = 12.0
    # #2638: wall-clock (NOT monotonic — see coord.agent's module comment on
    # `_wait_for_proc_or_result`) ceiling on how long a single leg's process
    # may run before it is killed and failed with a `runtime_ceiling_reason`.
    # A suspended/asleep host (a laptop lid closed mid-leg) held a gate for
    # 10.5h with nothing noticing before this existed. Generous default (6h,
    # matching `coord.agent._DEFAULT_RUNTIME_CEILING_S` — kept as a literal
    # here rather than imported, to avoid a config<->agent import cycle; keep
    # the two in sync by hand) — some legs legitimately run for hours. 0/None
    # disables the ceiling fleet-wide (pre-#2638 behaviour). RESTART-ONLY,
    # same class as `first_output_timeout`/`bash_wrap_spawn` above — read
    # once at `coord agent` startup, not refreshed by the config reload.
    runtime_ceiling_s: float = 6.0 * 60.0 * 60.0


@dataclass
class SmokeRule:
    """When a worker's diff touches any of `files`, the smoke machine must
    have all capabilities in `requires`.

    `files` patterns match by prefix against the relative paths returned by
    `gh pr view --json files`. A trailing `/` makes the prefix explicit; bare
    paths match if the touched path starts with the rule path (so `src/gtk`
    catches `src/gtk/foo.c` and `src/gtk_helpers.c`). Use `src/gtk/` to scope
    strictly to the directory. A `"*.ext"` pattern (#3233) is a suffix
    wildcard instead — matches by file extension at any depth (`"*.tf"`
    catches both `main.tf` and `infra/net/main.tf`) — for files that, unlike
    GTK/browser sources, aren't confined to one directory tree.

    `command` (#3056) is an optional override of the Test-stage command for
    a diff this rule matches — routing to the one machine with a capability
    is useless if the command that runs there is the same repo-wide command
    every other machine would run. When set, it OUTRANKS `repos[].ci_command`,
    `smoke_tests.default_command`, and `repos[].test_command` for a matched
    diff (see `coord.smoke.resolve_smoke_command`'s precedence). Absent
    (`None`, the default), a rule behaves exactly as before #3056 — it only
    contributes to `requires` routing, never to command selection. When more
    than one matching rule declares a `command`, the first one in
    `capability_rules` declaration order wins (`coord.smoke.resolve_rule_command`).
    """

    files: list[str] = field(default_factory=list)
    requires: list[str] = field(default_factory=list)
    command: str | None = None
    #: #3581: run this rule once per listed OS, each resolved to its OWN
    #: capable host, instead of once on whichever capable machine sorts
    #: first — the gap that left vimcode's `tui-pty` route (Linux+macOS via
    #: one shared `UnixPtyChild`, `capability: rust`) with no macOS lane at
    #: all: `requires`/capability routing picks exactly one machine, which in
    #: practice was always the Linux Rust box. There is no dedicated
    #: machine-OS field in this config (the `os:*` capability convention
    #: docs/CROSS_PLATFORM.md's #1159 sketches is still unbuilt) — rather
    #: than invent a second, parallel "what OS is this machine" vocabulary,
    #: each entry here is just another capability string a machine declares
    #: in its own `capabilities:` list (e.g. `macos`, `linux`), resolved by
    #: the EXACT SAME `capability in machine.capabilities` + `/health`
    #: probe-cross-check every other capability already uses (#2096 "one
    #: question, one answer") — see `coord.smoke.partition_capability_
    #: requirements` and `coord.bugbash._pick_lane_machine`. Empty (the
    #: default, and every rule written before #3581) means "behaves exactly
    #: as before this field existed" — one leg, routed by `requires` alone.
    platforms: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SmokeStage:
    """One named step of a repo's full Test-stage command (#3696).

    A plain-runner `default_command`/`ci_command`/`test_command` is one
    opaque shell string the Test stage runs verbatim. A #3182 fan-out leg
    still runs that whole string on every partition's machine — e.g.
    quadraui's `[macos]` leg ran all 8 stages of the plain-runner command,
    including Windows cross-builds the `[gtk+windows]` leg already covers,
    costing duplicated machine-hours on the one `macos` box. Declaring
    `command_stages` instead decomposes the command into stages tagged with
    the capabilities each one needs; `coord.smoke.partition_command_stages`
    assigns every stage to exactly one fan-out partition (the first whose
    own capabilities are a superset of `requires`), and each partition's
    leg runs only its own stages' commands joined together. A stage with no
    `requires` (the default) is capability-agnostic and lands on the first
    partition in declaration order.
    """

    name: str
    command: str
    requires: tuple[str, ...] = ()


@dataclass
class SmokeTestsConfig:
    """Smoke-test orchestration. Off by default — opt-in per project.

    `default_command` is the shell command the smoke agent runs (e.g.
    `make smoke` or `pytest tests/smoke`). Per-repo overrides flow through
    `Repo.test_command` already; this is the fallback when none is set.

    `native_execution_capabilities` (#3455) lists which bare capabilities
    (e.g. `"windows"`) merely mean "some machine can build/cross-compile
    for this" and do NOT by themselves prove a Test leg runs on that OS
    natively. `dell64` declared `windows` while its coord agent ran inside
    WSL (Linux); a #[cfg(target_os = "windows")] test compiled out and the
    Test stage reported `pass` for a failure GitHub's `windows-latest`
    runner caught every time (quadraui#1077). A machine must ALSO declare
    `coord.config.native_execution_capability(cap)` (e.g. `windows-native`)
    to certify it runs *that* capability's suite natively — see
    `coord.smoke.unverified_native_capabilities`, consulted at THREE points
    so the gap can't be closed by prompt-cooperation alone: routing
    (`coord.smoke.rank_smoke_machines` prefers a native-verified candidate
    over a bare one when both exist), dispatch (the briefing tells the
    worker to caveat its own marker), and verdict-recording
    (`coord.notify._record_smoke_verdict`'s PASS branches independently
    recompute this and record `test_confirmation="native_unverified"`
    regardless of what the worker's marker text says). Defaults to
    `["windows"]`, the one capability the incident this exists for actually
    involved; add more here (e.g. a future `"macos"` cross-build path)
    without any code change.

    `command_stages` (#3696) is an optional decomposition of the repo's full
    Test-stage command into named, capability-tagged steps — see
    `SmokeStage`. Empty (the default) means "behaves exactly as before this
    field existed": every #3182 fan-out leg runs the one repo-wide command
    from `default_command`/`repos[].ci_command`/`repos[].test_command` (or a
    matched rule's `command` override) in full, regardless of its own
    partition's capabilities. When set, `coord.smoke.partition_command_stages`
    takes over per-partition command construction instead — see that
    function and `coord.smoke._dispatch_smoke_fanout`.

    `cross_platform_checks` (#4098) maps a LOCAL REPO NAME (matching
    `repos[].name`) to a `{capability: command}` mapping of cheap,
    COMPILE-ONLY commands — e.g. `quadraui: {win: cargo check -p quadraui
    --features win --all-targets --target x86_64-pc-windows-msvc}`. Scoped
    per repo deliberately: the fleet runs many repos against this one
    `smoke_tests:` block, and a command like `cargo check -p quadraui`
    only compiles inside quadraui's own checkout — a flat
    `{capability: command}` map with no repo key would run quadraui's
    check inside every OTHER repo's worktree too, on any capability-
    matched machine, and fold the resulting unrelated compile failure onto
    that repo's row. A Work leg can only build its own platform (a Windows
    worker cannot build `macos`-feature code and a Linux worker cannot
    build `win`), so the first time any OTHER platform even compiles the
    branch used to be inside the full Test-stage fan-out — an ~11-minute,
    multi-machine run on quadraui. `coord.smoke.dispatch_pending_smoke`
    now runs each entry for the completed row's own `repo_name` whose
    capability the Work leg's own machine does NOT declare (`coord.smoke.
    pending_cross_platform_checks`) on a capability-matched machine OTHER
    than that one, BEFORE ever dispatching the real fan-out: a compile
    failure is recorded as a terminal `test_state="failed"` straight away
    (skipping the fan-out entirely and handing off to `coord drive`'s
    existing triage-first routing in `_decide_test`, exactly like any other
    Test-stage failure — no separate triage path of its own), and a pass
    clears the row back to its pre-dispatch state so the real fan-out runs
    exactly as it does today. Empty (the default), or a repo name absent
    from this mapping, means "behaves exactly as before this field
    existed" — no precheck of any kind, every repo without an entry here
    is byte-for-byte unaffected.
    """

    auto_queue: bool = False
    default_command: str | None = None
    timeout_seconds: int = 600
    capability_rules: list[SmokeRule] = field(default_factory=list)
    native_execution_capabilities: list[str] = field(default_factory=lambda: ["windows"])
    command_stages: tuple[SmokeStage, ...] = ()
    cross_platform_checks: dict[str, dict[str, str]] = field(default_factory=dict)
    #: #4130: load-aware Test-leg admission. `coord.smoke.rank_smoke_
    #: machines`/`_walk_candidates_and_dispatch` skip a capability-matched
    #: candidate whenever its last-probed 1-minute load average (the
    #: `/health` `load` block — `coord.agent._current_load_snapshot`)
    #: divided by its own CPU count exceeds this multiple: a parallel cargo
    #: fan-out starving a cold target dir is exactly the shape that blew
    #: macmini's sole `macos` Test leg into its own timeout (#4130). `None`
    #: (the default) disables the check entirely — a skipped candidate is
    #: still tried exactly as before this field existed, and still queues
    #: if genuinely busy. A candidate whose load could not be measured (no
    #: live `/health` reply, or the host's own `os.getloadavg()` is
    #: unavailable, e.g. Windows) is never skipped on this check alone —
    #: fails open, same discipline as the sibling `/health` tool-version
    #: probe (`coord.smoke._capability_probe_reasons`).
    max_load_per_core: float | None = None
    #: #4130: a host that is the ONLY configured holder of some capability
    #: (`coord.dispatch.sole_test_capabilities`) reserves its capacity for
    #: the Test leg only it can run: while that leg is `pending`/`running`
    #: there, `coord.dispatch.dispatch` reroutes a NEW `type="work"`
    #: dispatch proposed for that same host onto another repo-capable,
    #: unpaused, unreserved machine — or refuses outright when none exists.
    #: Defaults to `True`; set `False` to restore pre-#4130 behaviour (Work
    #: and Test compete for the same host with no reservation at all).
    reserve_sole_capability_hosts: bool = True


@dataclass
class AcceptanceDriverConfig:
    """One entry under ``acceptance.drivers.<repo_name>`` in coordinator.yml
    (#944, docs/ORACLE_LOOP.md), OR one entry in that repo's ``routes:`` list
    (#1125, in-repo path routing — see :class:`AcceptanceConfig.driver_for`).

    ``kind`` selects the framework-specific adapter that knows how to launch,
    drive, and parse a repo's sealed acceptance suite (``tui-tuidriver`` and
    ``cli-pytest`` are implemented; other kinds are declared here but
    rejected at run time by :mod:`coord.acceptance_drivers` until their
    issues land). ``run`` is the shell command that executes the suite and
    must print structured (JSON) verdicts to stdout — it may reference the
    ``{ms}`` template (substituted with the ``ms-NN`` milestone dirname by
    :func:`coord.acceptance_drivers.render_run_command`) to point at a
    milestone-scoped suite dir. ``mock`` is a glob (relative to the
    acceptance dir) for the viewable mock/assertion fixtures — ``*.screen``
    for ``tui-tuidriver``, ``*.out`` (expected CLI stdout) for
    ``cli-pytest`` — informational today, consumed by the future mock-author
    (#930). ``capability`` is the machine capability required to run this
    driver, intended to be routed the same way ``smoke_tests.capability_rules``
    routes smoke tests.

    ``setup`` (#1733) is an optional shell command run once, before ``run``,
    to provision whatever a driver needs that a bare ``git checkout``
    doesn't provide — e.g. ``npm ci`` for ``web-playwright``. It exists
    because ``coord acceptance record``'s whole design is a throwaway ``git
    worktree add --detach`` the worker never touches: that worktree has no
    ``node_modules`` (gitignored, never checked out) and no way to get one
    short of an explicit install step, so a JS driver's ``run`` failed with
    a bare ``exit 127`` (playwright not found) before ever producing a
    parsed verdict. ``tui-tuidriver`` (cargo fetches its own deps) and
    ``cli-pytest`` (runs against the ambient env) happen to self-provision,
    which is exactly why this went unnoticed until the first JS driver ran.
    Left empty (the default), no provisioning step runs — unchanged
    behaviour for every driver that doesn't need one. A non-zero exit from
    ``setup`` is reported as a distinct "provisioning failed" error rather
    than being folded into "tests failed"/"wrote no report" (see
    :func:`coord.acceptance_drivers.run_driver`).

    ``entrypoint`` (#1552) is the repo-root-relative file this driver's
    ``run`` command links its slices through — the sealed oracle's *crate
    root*, for a driver whose framework discovers tests via an entry point
    rather than by walking a directory. ``tui-tuidriver``'s
    ``cargo test --test acceptance`` cannot see
    ``tests/acceptance/ms-NN/slice.rs`` at all until
    ``tui/tests/acceptance.rs`` ``include!``s it, so that file is part of
    the oracle and must be declared here: it is folded into the sealed set
    (:meth:`AcceptanceConfig.sealed_paths`) so a ``test-author`` registering
    its slice there is expected rather than a scope violation, and a
    ``type="work"`` worker touching it still trips oracle tamper. Leave it
    empty for a directory-discovered suite — ``cli-pytest``'s
    ``pytest tests/acceptance/{ms}`` legitimately has no entry point, which
    is exactly why #1175's blanket refusal only ever broke the Rust route.

    #3509: the four Tier-2 lane kinds (:data:`TIER2_LANE_KINDS` —
    ``tui-pty``/``win-native``/``mac-native``/``gtk-native``) are the one
    exception to "folded into the sealed set" above. Their ``entrypoint:``
    is a smoke spec that ``coord bugbash`` (#3487) expects every fix to
    GROW, with no independent ``test-author`` the way ``tests/acceptance/``
    has one — full sealing made it impossible for a ``type="work"`` worker
    to add the smoke-spec step its own fix is required to ship. See
    :meth:`AcceptanceConfig.sealed_paths` and
    :meth:`AcceptanceConfig.additive_only_entrypoints` for the derived sets,
    and :func:`coord.review._lane_entrypoint_violation_lines` for the
    mandatory (but narrower) rule that still applies: additions are
    unrestricted, but removing or rewriting a pre-existing line is still a
    mandatory ``request-changes``.

    ``platforms`` (#3581) runs this driver once per listed OS instead of
    once on whichever capable machine sorts first — see
    :func:`coord.bugbash.discover_lanes` and :class:`SmokeRule.platforms`
    for the shared reasoning (same free-string-capability vocabulary, no
    dedicated machine-OS field). Empty (the default) means "behaves exactly
    as before this field existed" — one lane, routed by ``capability``
    alone, same as every driver declared before #3581.

    ``label`` (#3615) disambiguates two sibling ``routes:`` entries that
    declare the SAME ``kind`` for different purposes — e.g. vimcode's
    ``win-gui``/``win-terminal`` routes are both ``kind: win-native`` (one
    opens the GUI window, the other the console build), so without a
    ``label`` a bugbash lane built from either route carried the identical
    ``platform`` string ``"win-native"``, making ``coord bugbash --lane
    win-native`` unable to select just one of them and dedupe/titling
    unable to tell their findings apart (see :func:`coord.bugbash.
    discover_lanes`, which folds ``label`` into the lane's
    ``f"{kind}:{label}"`` platform string the same way #3581's
    ``platforms`` folds in ``:{os_name}``). Empty (the default) means "no
    change" — a route whose ``kind`` has no sibling in the same repo's
    ``routes:`` doesn't need one.

    ``match`` and ``routes`` implement #1125's in-repo path routing: a repo
    entry with a non-empty ``routes`` list is a *router* — its own
    ``kind``/``run``/``mock``/``capability``/``setup``/``entrypoint`` are
    unused and each element of ``routes`` is itself an
    ``AcceptanceDriverConfig`` with ``match`` set (a repo-root-relative
    glob, e.g. ``"coord/**"``). A route entry's own ``routes`` is always
    empty — nesting one level is the whole feature, not a recursive router.
    See :meth:`AcceptanceConfig.driver_for` for the resolution rule.

    ``capability`` IS consulted (#966): both ``coord acceptance run --all``
    and ``coord acceptance record`` preflight-check it against the invoking
    host via :func:`coord.acceptance.acceptance_capability_gap` and refuse
    loudly, naming a capable machine, rather than silently running on
    hardware that may not support the driver. #966 deliberately stopped
    there rather than building actual remote-exec routing (the way ``coord
    test``'s ``pick_smoke_machine``/``match_rules`` route smoke runs to
    capable hardware) — that's real new plumbing, unjustified until a driver
    with an *unroutable* capability mismatch actually exists; "fail loud
    instead of silently running wrong" was enough to unblock #944's only
    driver at the time. A daemon host must still satisfy every declared
    driver's capability itself, since ``record`` always executes wherever
    the daemon is (see ``coord.commands.acceptance._acceptance_record_via_daemon``)
    — that is a real, operator-facing constraint on which machine can be the
    daemon, not something this preflight check can route around.
    """

    kind: str = ""
    run: str = ""
    mock: str = ""
    capability: str = ""
    setup: str = ""
    entrypoint: str = ""
    match: str = ""
    label: str = ""
    platforms: list[str] = field(default_factory=list)
    routes: list["AcceptanceDriverConfig"] = field(default_factory=list)


# #944 sealing v1: the sealed acceptance tree, relative to the repo root.
# Kept here (rather than imported from `coord.acceptance`) so config parsing
# stays dependency-free; `coord.acceptance.ACCEPTANCE_DIRNAME` is the same
# directory without the trailing slash.
SEALED_ACCEPTANCE_DIR = "tests/acceptance/"

# #3509: the four Tier-2 (epic #3482) platform-lane acceptance driver kinds
# whose `entrypoint:` is a smoke spec `coord bugbash` (#3487) grows one step
# at a time, not an oracle a `test-author` writes once and a worker is
# graded against — see `AcceptanceConfig.sealed_paths`'s docstring for why
# that makes full sealing wrong for exactly these four kinds. Kept in sync
# with `coord.bugbash.LANE_DRIVER_KINDS` by hand rather than imported — the
# same hand-sync discipline `coord.acceptance_drivers.SUPPORTED_KINDS` and
# `coord.bugbash.LANE_DRIVER_KINDS` already use for each other, for the same
# reason: `coord.bugbash` deliberately takes a duck-typed `config: Any`
# rather than importing this (foundational, widely-imported) module, so
# this module returns the favor instead of introducing a config->feature
# dependency from the other side.
TIER2_LANE_KINDS = frozenset({"tui-pty", "win-native", "mac-native", "gtk-native"})


def entrypoint_sibling_acceptance_dir(entrypoint: str) -> str:
    """The ``acceptance/`` directory an entrypoint-linked driver ``include!``s
    its JIT-authored slices from (#2896), derived from the entrypoint path
    rather than hardcoded: ``"tui/tests/acceptance.rs"`` -> ``"tui/tests/
    acceptance/"``, ``"tests/acceptance.rs"`` -> ``"tests/acceptance/"``.

    Public (no leading underscore) — :mod:`coord.acceptance` imports this to
    resolve which directory a resolved driver's manifests/contracts actually
    live under (:func:`coord.acceptance.acceptance_root_for_driver`), the
    same derivation :meth:`AcceptanceConfig.sealed_paths` uses to seal it.

    ``_acceptance_entrypoint`` already rejects an ``entrypoint:`` with no
    basename or a directory (trailing slash), so *entrypoint* is always at
    least a bare filename here.
    """
    directory, _, _ = entrypoint.rpartition("/")
    prefix = f"{directory}/" if directory else ""
    return f"{prefix}acceptance/"


def grep_sealed_path_hits(
    sealed_paths: Sequence[str],
    repo_root: str | Path,
    patterns: Mapping[str, re.Pattern[str]],
) -> dict[str, list[str]]:
    """Search every real file under *sealed_paths* (the same shape
    :meth:`AcceptanceConfig.sealed_paths` itself returns — a directory
    prefix ending in ``/``, or an exact file) resolved against *repo_root*,
    for each of *patterns*' compiled regexes.

    #4176: the `coord.preflight_size.verify_split_proposal` sealed-amendment
    check needs to know whether a child's removed/newly-introduced symbol
    is still live in the target repo's own sealed acceptance suite — that
    is a real filesystem read, deliberately kept OUT of
    :meth:`AcceptanceConfig.sealed_paths` itself (that method, and its
    siblings :meth:`~AcceptanceConfig.entrypoints` /
    :meth:`~AcceptanceConfig.acceptance_search_roots`, are "path-independent
    by design" per their own docstrings — pure path-string computation, no
    I/O) and out of :mod:`coord.preflight_size` too (that module's own
    docstring: "no I/O of any kind" on the hot path). This is a MODULE-level
    function, not a method, for the same reason — :meth:`AcceptanceConfig.
    grep_sealed_path_hits` is a thin convenience wrapper over it, not the
    other way round.

    Returns ``{pattern_key: [sealed_relative_path, ...]}`` — only keys that
    hit at least once, each mapped to every sealed file (as a string,
    relative to *repo_root*) whose content matched, in sorted order. Empty
    input (no *sealed_paths*, no *patterns*) or a *repo_root* that doesn't
    exist on this machine (not every machine has every repo checked out —
    a normal, common case, not a fault) returns ``{}`` rather than raising,
    the same fail-open posture every other "no evidence available" signal
    in this fleet takes.
    """
    if not sealed_paths or not patterns:
        return {}
    root = Path(repo_root)
    if not root.is_dir():
        return {}

    files: list[Path] = []
    seen: set[Path] = set()
    for entry in sealed_paths:
        # An absolute entry, or one containing a `..` segment, would place
        # `target` (and the `path.relative_to(root)` below) outside *root*
        # — `Path("/repo") / "/etc/"` is `/etc/`, not `/repo/etc/` — which
        # contradicts this function's own "returns {} rather than raising"
        # contract. `sealed_paths()` entries are repo-relative in practice
        # (derived from configured `entrypoint:` values), but skip rather
        # than trust that here, same fail-open posture as the rest of this
        # function toward evidence it doesn't have.
        if Path(entry).is_absolute() or ".." in Path(entry).parts:
            continue
        target = root / entry
        if entry.endswith("/"):
            if not target.is_dir():
                continue
            candidates = sorted(p for p in target.rglob("*") if p.is_file())
        else:
            candidates = [target] if target.is_file() else []
        for p in candidates:
            if p not in seen:
                seen.add(p)
                files.append(p)

    hits: dict[str, list[str]] = {}
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = str(path.relative_to(root))
        for key, pattern in patterns.items():
            if pattern.search(text):
                hits.setdefault(key, []).append(rel)
    for matches in hits.values():
        matches.sort()
    return hits


@dataclass
class AcceptanceConfig:
    """``acceptance.drivers`` — repo name -> :class:`AcceptanceDriverConfig`."""

    drivers: dict[str, AcceptanceDriverConfig] = field(default_factory=dict)

    def _entrypoint_kind_pairs(self, repo_name: str) -> list[tuple[str, str]]:
        """``(entrypoint, kind)`` for every declared entrypoint of
        *repo_name*, deduped on the entrypoint, declaration order preserved
        — the one traversal :meth:`entrypoints`, :meth:`sealed_paths` and
        (#3509) :meth:`additive_only_entrypoints` all build on, so "which
        driver kind owns this entrypoint" is answered in exactly one place
        rather than three copies of the same ``for cfg in [entry,
        *entry.routes]`` walk silently drifting apart.
        """
        entry = self.drivers.get(repo_name)
        if entry is None:
            return []
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for cfg in [entry, *entry.routes]:
            ep = cfg.entrypoint.strip()
            if ep and ep not in seen:
                seen.add(ep)
                out.append((ep, cfg.kind))
        return out

    def entrypoints(self, repo_name: str) -> list[str]:
        """Every ``entrypoint:`` declared by *repo_name*'s acceptance driver
        (#1552), deduped, declaration order preserved.

        Path-independent by design, exactly like :meth:`has_driver` and for
        the same reason: the callers (sealing, the reviewer's scope rule,
        ``dispatch``'s forbid list) are deciding what the *whole repo's*
        oracle covers, not which single route a given file resolves to. A
        routed repo contributes one entry per route that declares one; a
        flat repo contributes at most its own. Repos with no driver — and
        drivers whose suite is directory-discovered (``cli-pytest``) —
        return ``[]``.

        Includes Tier-2 lane-kind entrypoints (:data:`TIER2_LANE_KINDS`) —
        this is "every entrypoint the repo declares", not "every SEALED
        entrypoint"; use :meth:`sealed_paths` for the sealed subset and
        :meth:`additive_only_entrypoints` for the lane-kind one (#3509).
        """
        return [ep for ep, _kind in self._entrypoint_kind_pairs(repo_name)]

    def additive_only_entrypoints(self, repo_name: str) -> list[str]:
        """(#3509) The subset of :meth:`entrypoints` declared by a Tier-2
        lane-kind driver (``tui-pty``/``win-native``/``mac-native``/
        ``gtk-native``, :data:`TIER2_LANE_KINDS`) — deliberately excluded
        from :meth:`sealed_paths`, see that method's docstring for why.

        These paths are not a free-for-all: :func:`coord.review
        ._lane_entrypoint_violation_lines` still mandatorily rejects a
        ``type="work"`` diff that removes or rewrites a pre-existing line in
        one of them (a deleted step, a loosened ``expect_*`` field, a raised
        latency budget, a shortened idle window) — only ADDING to them (a
        new step, or a wholly new spec file beside them) is unrestricted.
        """
        return [
            ep for ep, kind in self._entrypoint_kind_pairs(repo_name)
            if kind in TIER2_LANE_KINDS
        ]

    def sealed_paths(self, repo_name: str) -> list[str]:
        """The full sealed-oracle path set for *repo_name* (#944 sealing v1,
        #1552, #2896) — ``[]`` when the repo has no acceptance driver at all.

        Two kinds of entry, distinguished by the trailing slash:

        - a directory prefix (``"tests/acceptance/"``, and, per below, each
          entrypoint's own sibling ``.../acceptance/`` dir) — everything
          under it is sealed.
        - each declared driver ``entrypoint`` (e.g.
          ``"tui/tests/acceptance.rs"``) — an exact file.

        #1552: before this was derived, the set was a single hardcoded
        literal in ``coord.review``, which happened to fit ``cli-pytest``
        (pytest walks the directory) and was structurally unsatisfiable for
        ``tui-tuidriver`` (cargo needs a crate root that ``include!``s each
        slice). A ``test-author`` on the Rust route could either wire its
        slice in and trip a mandatory ``request-changes``, or leave it
        unwired and ship 476 lines of dead code. Deriving the set from the
        driver definition lets each route declare its own entry point
        instead.

        #2896: the repo-root ``tests/acceptance/`` tree no longer holds
        every milestone's slices — an entrypoint-linked driver's JIT-authored
        slices now live beside its own entrypoint (``tui/tests/
        acceptance.rs`` wires in ``tui/tests/acceptance/ms-NN/*.rs``, moved
        out of the repo root so the crate is self-contained), not under the
        shared root used by directory-discovered drivers like ``cli-pytest``
        (whose ``ms-37`` slices are still exactly there). So each entrypoint
        also seals its own sibling ``acceptance/`` directory — derived from
        the entrypoint path, not a second hardcoded literal, since a repo
        whose entrypoint already sits at the tree root (e.g. a future
        standalone ``coord-tui`` repo's flat ``tests/acceptance.rs``) has
        that sibling collapse onto ``SEALED_ACCEPTANCE_DIR`` itself — see the
        dedup below.

        #3509: a Tier-2 lane-kind entrypoint (:data:`TIER2_LANE_KINDS` —
        ``tui-pty``/``win-native``/``mac-native``/``gtk-native``) is
        deliberately excluded from this set, entrypoint AND sibling dir
        both. Those four kinds' ``entrypoint:`` is a smoke spec
        ``coord bugbash`` (#3487) files findings against on the acceptance
        line "the fix must add a Tier-1 shared conformance scenario or a
        Tier-2 smoke-spec step that fails first" — a regression ratchet
        every fix is expected to GROW, with no independent author the way
        ``tests/acceptance/`` has one. Full sealing made that structurally
        impossible: a ``type="work"`` diff adding the very step its own fix
        requires tripped the same mandatory tamper banner as rewriting the
        oracle it's graded against. Excluded here does not mean
        unrestricted — :func:`coord.review._lane_entrypoint_violation_lines`
        (fed by :meth:`additive_only_entrypoints`) still mandatorily rejects
        a diff that removes or weakens a pre-existing line in one of these
        files; only growing them is unconstrained. ``tui-tuidriver`` and
        ``cli-pytest`` are unaffected — neither kind is in
        :data:`TIER2_LANE_KINDS`, so their entrypoints stay fully sealed
        exactly as before.
        """
        if not self.has_driver(repo_name):
            return []
        out = [SEALED_ACCEPTANCE_DIR]
        for ep, kind in self._entrypoint_kind_pairs(repo_name):
            if kind in TIER2_LANE_KINDS:
                continue
            if ep not in out:
                out.append(ep)
            sibling = entrypoint_sibling_acceptance_dir(ep)
            if sibling not in out:
                out.append(sibling)
        return out

    def acceptance_search_roots(self, repo_name: str) -> list[str]:
        """Every directory (repo-relative, trailing-slash) that could hold
        *repo_name*'s milestone-scoped acceptance slices (#2896) — the
        directory entries of :meth:`sealed_paths`, i.e. that method's output
        with each declared ``entrypoint:`` FILE filtered back out, leaving
        just the repo-root shared tree (``tests/acceptance/`` — still where
        a directory-discovered driver's slices, e.g. ``cli-pytest``'s
        ms-37, live) plus each entrypoint-linked driver's own sibling
        ``acceptance/`` dir (e.g. ``tui/tests/acceptance/``, where a
        relocated slice like ms-65 now lives instead). ``[]`` when the repo
        has no acceptance driver at all — mirrors :meth:`sealed_paths`.

        Path-independent by design, like :meth:`has_driver`/
        :meth:`entrypoints`: for a caller that knows WHICH milestone/issue
        it's after but not (yet) which route governs it — Gate A signoff,
        oracle readiness, worker-briefing injection, JIT test-author
        dispatch (#2896 review) — there is no single path in hand to feed
        :meth:`driver_for`, so it must search every place that milestone
        could live rather than guess one. A milestone's slice lives under
        exactly one of these; callers try each until one has it.
        """
        return [p for p in self.sealed_paths(repo_name) if p.endswith("/")]

    def grep_sealed_path_hits(
        self,
        repo_name: str,
        repo_root: str | Path,
        patterns: Mapping[str, re.Pattern[str]],
    ) -> dict[str, list[str]]:
        """#4176: search real file content under :meth:`sealed_paths` for
        each of *patterns*' compiled regexes, resolved against *repo_root*
        (a local checkout — e.g. ``coord.repo_onboard.local_clone_path``'s
        return value).

        Returns ``{pattern_key: [sealed_relative_path, ...]}`` — only keys
        that actually hit at least once, each mapped to every sealed file
        (repo-root-relative, as a string) whose content matched. Thin
        convenience wrapper over the module-level
        :func:`grep_sealed_path_hits` so a caller that already has an
        :class:`AcceptanceConfig` in hand doesn't have to re-derive
        *repo_name*'s sealed set itself before calling it.
        """
        return grep_sealed_path_hits(self.sealed_paths(repo_name), repo_root, patterns)

    def driver_for(
        self, repo_name: str, path: str | None = None,
    ) -> AcceptanceDriverConfig | None:
        """Resolve *repo_name*'s acceptance driver, optionally routed by
        *path* (#1125, repo-root-relative — e.g. ``"coord/acceptance.py"``).

        - Unknown repo -> ``None``.
        - Repo entry has no ``routes`` (today's flat single-driver form,
          back-compat) -> the entry itself, regardless of *path*.
        - Repo entry has ``routes`` -> the **first** route whose ``match``
          glob matches *path* (``fnmatch`` semantics, e.g. ``"coord/**"``
          matches ``"coord/acceptance.py"``); first-match wins when more
          than one route's glob matches. ``path=None`` against a routed
          entry can't select a route, so it returns ``None`` rather than
          guessing one — callers that know they're driving a specific file
          (or an issue's manifest-mapped path) must pass it.

        Resolution rule when a milestone/issue's slice spans more than one
        route (#1125 review finding 4): this method makes no attempt to
        detect or merge across routes for a single call — it resolves
        exactly one *path* to exactly one route (or ``None``). A caller
        whose work spans multiple routes (e.g. a full-stack issue touching
        both ``coord/**`` and ``tui/**``) must pick ONE representative path
        for the invocation (or invoke once per route) rather than expect
        this method to fan out; callers driving a whole repo/milestone with
        no single path in hand (Gate A, sealing, briefing-injection) should
        use :meth:`has_driver` instead, which is path-independent by design.
        """
        entry = self.drivers.get(repo_name)
        if entry is None:
            return None
        if not entry.routes:
            return entry
        if path is None:
            return None
        for route in entry.routes:
            if fnmatch.fnmatch(path, route.match):
                return route
        return None

    def has_driver(self, repo_name: str) -> bool:
        """Path-independent "does this repo participate in the oracle loop
        at all" predicate (#1125 review finding 1).

        True when *repo_name* has ANY acceptance driver configured — flat
        or routed — regardless of which route a given path would resolve
        to. Use this for existence-only checks that must not silently flip
        the moment a repo adopts ``routes:`` — Gate A
        (``coord.milestone_dispatch.gate_a_status``), the ``tests/acceptance/``
        sealing/forbid list (``coord.dispatch.dispatch``), and the
        oracle-loop briefing-contract injection (``coord.dispatch.dispatch``)
        all only need "yes/no", never a concrete driver to run — use
        :meth:`driver_for` (with a *path*) for that.
        """
        return repo_name in self.drivers


@dataclass
class PrereviewGateRepoConfig:
    """One entry under ``prereview_gate.<repo_name>`` (#3674) — the
    deterministic, script-checkable rules run against a completed work
    leg's diff BEFORE a review is ever dispatched. Disabled by default
    (``enabled=False``): an absent or unconfigured repo's
    :func:`coord.prereview_gate.run_prereview_gate` call is a no-op,
    identical to today's behaviour.

    Each check below is independently opt-in — setting ``enabled: true``
    alone turns on only ``comment_lint`` (the one check with no further
    configuration needed); ``changelog_path``/``smoke_spec_paths``/
    ``semver_command``/``feature_matrix`` must each be set explicitly to
    turn on their own check, since each needs a repo-specific value this
    class cannot default sanely (a CHANGELOG path that doesn't exist, a
    semver command for a non-Rust repo, ...).
    """

    enabled: bool = False
    comment_lint: bool = True
    issue_ref_pattern: str = r"#\d+"
    history_phrases: tuple[str, ...] = (
        "previously",
        # "used to" (below) already matches "used to be" as a substring —
        # a separate "used to be" entry here would be dead weight (#3674
        # review round 1 nit).
        "used to",
        "before this change",
        "no longer",
        "formerly",
        "old behavior",
        "old behaviour",
        "in the past",
        "originally",
    )
    # #3674 review round 1 (nit): `#` below is unconditionally a "comment"
    # marker, but for a Rust repo (quadraui, this feature's own motivating
    # case) a `#`-prefixed line is usually an attribute/macro
    # (`#[derive(Debug)]`, `#![no_std]`), not a comment — override this
    # per repo if that ever produces a real false positive.
    comment_prefixes: tuple[str, ...] = ("//", "#", "/*", "*", "<!--", "--")
    changelog_path: str | None = None
    smoke_spec_paths: tuple[str, ...] = ()
    semver_command: str | None = None
    feature_matrix: tuple[str, ...] = ()
    feature_matrix_command_template: str = "cargo check --no-default-features --features {feature}"


@dataclass
class PrereviewGateConfig:
    """``prereview_gate:`` — repo name -> :class:`PrereviewGateRepoConfig`."""

    repos: dict[str, PrereviewGateRepoConfig] = field(default_factory=dict)

    def for_repo(self, repo_name: str) -> PrereviewGateRepoConfig:
        """*repo_name*'s gate config, or an all-disabled default when it
        has none configured — mirrors :meth:`AcceptanceConfig.has_driver`'s
        "absent means opted out, never a broken config" posture."""
        return self.repos.get(repo_name, PrereviewGateRepoConfig())


@dataclass
class PreflightGuardRepoConfig:
    """One entry under ``preflight_guard.<repo_name>`` (#3816) — the
    opt-in preflight decomposition guard: a size heuristic
    (:func:`coord.preflight_size.score_issue_size`) that decides whether an
    issue is worth the (paid) size-triage agent, and a mechanical gate
    (:func:`coord.preflight_size.verify_split_proposal`) that rejects a
    triage agent's SPLIT proposal before it is ever filed as a real epic.

    Disabled by default (``enabled=False``): an absent or unconfigured
    repo takes none of this epic's later rungs, identical to today's
    behaviour. The threshold fields below are all ``None`` by default —
    "use :data:`coord.preflight_size.DEFAULT_THRESHOLDS`'s own value" —
    so setting ``enabled: true`` alone opts a repo into the module's
    stock heuristic rather than requiring every knob to be re-specified.
    Wiring this config into an actual dispatch decision is child 4's job;
    this class only carries the knobs.
    """

    enabled: bool = False
    files_some: int | None = None
    files_many: int | None = None
    dirs_many: int | None = None
    criteria_some: int | None = None
    criteria_many: int | None = None
    triage_threshold: float | None = None
    # #4242: the score at or above which a `type="work"` leg for THIS repo
    # is chosen to run as a workflow leg instead of a single leg — see
    # `coord.preflight_size.choose_work_mode`. `None` (the default) means
    # this repo takes NO size rule at all: `choose_work_mode` falls back
    # to today's label-only answer, byte-identical to before this field
    # existed. The band this threshold opens is
    # `[workflow_threshold, triage_threshold)` PLUS any triage-cleared
    # issue scoring at or above `workflow_threshold` — see that function's
    # own docstring for why a trial `workflow_threshold >= triage_threshold`
    # does not switch the feature off.
    workflow_threshold: float | None = None
    # #3866: this repo's one-backend-per-issue backend names, e.g.
    # `["gtk", "cocoa", "windows", "tui"]` for a quadraui-style repo. Empty
    # (the default) means the repo has NOT declared a one-backend-per-issue
    # rule at all — the cross-backend decomposition check in
    # `coord.preflight_size.detect_cross_backend_scope` is completely inert
    # for it, same "absent means opted out" posture as `enabled` above. This
    # is a repo-topology fact the coordinator is told directly, not inferred
    # from parsing the target repo's own CLAUDE.md — see the explanatory
    # comment above `detect_cross_backend_scope` in
    # `coord/preflight_size.py` for why that distinction matters.
    backends: tuple[str, ...] = ()

    def resolve_thresholds(self) -> "SizeThresholds":
        """This repo's :class:`~coord.preflight_size.SizeThresholds`,
        overlaying only the fields this entry set onto
        :data:`~coord.preflight_size.DEFAULT_THRESHOLDS` — an unset
        (``None``) field keeps the module's own default rather than
        silently becoming ``0``, same "absent means default, not zero"
        posture the rest of this config file uses.
        """
        from coord.preflight_size import DEFAULT_THRESHOLDS

        overrides = {
            name: value
            for name, value in (
                ("files_some", self.files_some),
                ("files_many", self.files_many),
                ("dirs_many", self.dirs_many),
                ("criteria_some", self.criteria_some),
                ("criteria_many", self.criteria_many),
                ("triage_threshold", self.triage_threshold),
            )
            if value is not None
        }
        if not overrides:
            return DEFAULT_THRESHOLDS
        return replace(DEFAULT_THRESHOLDS, **overrides)


@dataclass
class PreflightGuardConfig:
    """``preflight_guard:`` — repo name -> :class:`PreflightGuardRepoConfig`,
    plus a fleet-wide ``enabled`` kill switch (#3817).

    ``enabled`` defaults ``True`` (fleet-wide gate open) so that, exactly
    like `BoardDoctorConfig.investigate`, the per-repo opt-in below is the
    only gate that matters until an operator explicitly disarms the whole
    fleet — flipping this to ``False`` bypasses the guard for every repo
    regardless of their own ``enabled`` setting, for an incident where the
    size-triage/verification pipeline itself needs to be taken out of the
    loop without editing every repo's entry one at a time.
    """

    enabled: bool = True
    repos: dict[str, PreflightGuardRepoConfig] = field(default_factory=dict)

    def for_repo(self, repo_name: str) -> PreflightGuardRepoConfig:
        """*repo_name*'s guard config, or an all-disabled default when it
        has none configured — mirrors :meth:`PrereviewGateConfig.for_repo`'s
        "absent means opted out" posture."""
        return self.repos.get(repo_name, PreflightGuardRepoConfig())


@dataclass
class AutoSplitConfig:
    """``decomposition.auto_split:`` (#3985) — the fleet-wide kill switch
    for :func:`coord.decomposition_chat.auto_split_needs_decomposition`,
    plus an optional per-repo override.

    This is deliberately its own switch, independent of
    :attr:`PreflightGuardConfig.enabled`. The preflight guard spends a
    (paid) triage leg *before* Work decides whether an issue is worth
    decomposing; the auto-split only acts on a split a Work leg already
    proposed unprompted, after the issue's own mechanical
    :func:`coord.preflight_size.verify_split_proposal` gate has passed it.
    Those are two separate decisions — a repo (or the whole fleet) can
    have one on without the other.

    Defaults ``enabled=True`` fleet-wide: a needs-decomposition split a
    Work leg proposes and the mechanical gate verifies files and queues
    automatically unless an operator opts a repo (or the whole fleet) out.
    """

    enabled: bool = True
    repo_overrides: dict[str, bool] = field(default_factory=dict)

    def for_repo(self, repo_name: str) -> bool:
        """Whether auto-split may fire for *repo_name*: the per-repo
        override wins when set, otherwise the fleet-wide default."""
        return self.repo_overrides.get(repo_name, self.enabled)


@dataclass
class StackingConfig:
    """``pipeline.stacking:`` (#4489/#4497) — per-repo opt-in to dispatching
    a drive-queue row's Work leg from an in-flight, approved hard pre-req's
    own branch instead of the repo's base/milestone branch, when that
    pre-req is the row's only outstanding edge.

    Unlike :class:`AutoSplitConfig` above there is no fleet-wide ``enabled``
    kill switch: the default for every repo is already ``False`` (no
    stacking at all — the pre-#4497 behaviour), so the ONLY way a repo
    gets this is an explicit entry in ``repo_overrides``. Mirrors
    ``repos: { <name>: true }`` in ``coordinator.yml``'s ``pipeline.
    stacking:`` block.

    See ``coord.branch_model.resolve_stacking_base`` for the actual
    one-level-only resolution this opt-in gates, and ``coord.dispatch.
    dispatch``/``coord.drive_queue._resolve_prereqs`` for the two call
    sites that consult :meth:`for_repo`.
    """

    repo_overrides: dict[str, bool] = field(default_factory=dict)

    def for_repo(self, repo_name: str) -> bool:
        """Whether *repo_name* opted into stacking — ``False`` (today's
        behaviour, unconditionally) for any repo absent from
        ``repo_overrides``."""
        return bool(self.repo_overrides.get(repo_name, False))


@dataclass
class DecompositionConfig:
    """``decomposition:`` — currently just :attr:`auto_split`, its own
    top-level key so future decomposition-related switches (preflight
    guard thresholds, etc.) do not have to cram into this one block."""

    auto_split: AutoSplitConfig = field(default_factory=AutoSplitConfig)


# #1430: plan-worker ESTIMATE -> escalation rung (see ModelsConfig.model_for_estimate).
_ESTIMATE_RUNG: dict[str, int] = {"trivial": 0, "small": 0, "medium": 1, "large": 2}


@dataclass
class ModelsConfig:
    """Model tier selection and escalation ladder for workers.

    `default` is the model passed to ``claude -p`` when an assignment doesn't
    specify one.  `escalation` is an ordered list of model aliases (low →
    high); when a worker fails or gets stuck, the coordinator escalates to
    the next entry via `next_model`.  `labels` is a per-issue-label override
    (e.g. ``documentation: haiku``) resolved via :meth:`model_for_labels` —
    consulted by every ``type="work"`` dispatch site (``coord plan`` /
    ``approve``, ``coord assign``, ``coord milestone dispatch``); plan-stage
    and review-stage dispatches deliberately stay on ``default`` (#1430).

    `versions` pins an alias to an exact model id, e.g.
    ``{sonnet: claude-sonnet-4-6, opus: claude-opus-4-7}``.  When set, the
    coordinator translates the alias to the exact id before passing it to
    ``claude -p --model`` on the worker.  Aliases not present in the map
    pass through unchanged, so ``claude -p`` falls back to its CLI default
    (which today is whatever the installed claude-cli treats as latest).

    `pinned` (#1650) maps an assignment ``type`` (``"review"``, ``"merge"``,
    ...) to a model route that must never be silently degraded by the
    escalation ladder, by ``labels``-derived routing, or by a usage-gate
    reroute — the final review gates every merge and is never skippable,
    so the model that performs it must never be the thing a cost-driven
    ladder economises on. A pinned type's route wins outright: every
    resolver in this module, and :func:`coord.dispatch.
    resolve_dispatch_model_alias`, checks ``pinned`` FIRST and returns
    immediately when it matches, so the ladder/labels/usage-gate are never
    even consulted for that dispatch — see :meth:`model_for_type`.
    ``"review_rereview"`` is a special pinned key consulted only by
    :meth:`model_for_review` for a re-review (``review_iteration > 0``) —
    see that method for why its fleet default (``sonnet``) is hardcoded
    there rather than living in this dataclass's own default factory.

    A route is either a bare model alias (resolved against the implicit
    ``claude`` provider's known aliases — ``default``/``escalation``/
    ``labels.values()``/``versions`` keys, plus the baseline
    ``haiku``/``sonnet``/``opus`` trio) or a ``provider/model`` pair (e.g.
    ``claude/opus``) naming a provider registered in ``providers.
    definitions``. Both forms are validated at config-parse time
    (``_parse_models``) — an unknown provider or an unrecognised model
    alias is a ``ConfigError`` at load, not a silent fall-through to the
    ladder discovered at 2am.

    Ships with a **default pin on `"review"`** (``opus``) rather than an
    empty mapping — an operator who never reads #1650 still gets the safe
    behaviour. An explicit ``pinned: {}`` in ``coordinator.yml`` opts out.
    """

    default: str = "sonnet"
    escalation: list[str] = field(
        default_factory=lambda: ["haiku", "sonnet", "opus"]
    )
    labels: dict[str, str] = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)
    pinned: dict[str, str] = field(default_factory=lambda: {"review": "opus"})

    def model_for_type(self, assignment_type: str | None) -> str | None:
        """Return the pinned route for *assignment_type*, if configured.

        #1650: this is the ONE question every resolver asks before
        consulting the escalation ladder, ``labels``, or a usage-gate
        reroute — callers short-circuit on a non-``None`` result and never
        fall through to those mechanisms, so a pin can't be shadowed by
        whatever any of them (including a not-yet-built usage-aware
        reroute) would otherwise have computed. Returns ``None`` (never
        ``default``) when *assignment_type* isn't pinned, or is ``None``
        itself — mirroring the None-passthrough style of :meth:`resolve`/
        :meth:`model_for_labels`.
        """
        if assignment_type is None:
            return None
        return self.pinned.get(assignment_type)

    def model_for_review(
        self, review_iteration: int, issue_labels: list[str] | None = None,
    ) -> str:
        """Return the model alias to dispatch a review leg on.

        *review_iteration* is the fix-round counter already carried by the
        work/fix :class:`~coord.models.Assignment` being reviewed (``0`` for
        the original work, ``N`` for the Nth bounce-fix round) — the same
        value every review row inherits via ``getattr(completed,
        "review_iteration", 0)`` (see :func:`coord.review.dispatch_review`).

        Iteration ``0`` (a first review) keeps today's behaviour: the
        ``models.pinned["review"]`` route (``opus`` by default) wins outright
        over ``models.default``, exactly as :meth:`model_for_type` already
        resolves it.

        Iteration ``> 0`` (a re-review after a fix round) resolves to
        ``models.pinned["review_rereview"]`` instead, with a **hardcoded**
        ``"sonnet"`` fallback when that key isn't configured — deliberately
        not derived from the ``pinned`` dict's own dataclass default, because
        setting ANY ``models.pinned`` in ``coordinator.yml`` replaces the
        whole mapping (see ``_parse_models``), which would otherwise silently
        drop this fleet-wide default for every operator who already pins
        ``"review"`` to something. A re-review is scoped to the incremental
        diff since the last fix round (see
        :func:`coord.merge_queue.find_scoped_review_candidate`), so a lighter
        model is both cheap and sufficient — operators who need a heavier
        (or different) re-review model still win outright by setting
        ``models.pinned["review_rereview"]`` explicitly, same as any other
        pinned route.

        *issue_labels* (the reviewed issue's GitHub labels) set a floor:
        when ``labels`` routes the issue to a model higher on
        ``escalation`` than the one chosen above, that model is used
        instead. A ``tier:large`` issue routed to ``opus`` therefore gets
        ``opus`` re-reviews rather than the ``sonnet`` re-review default.
        """
        if review_iteration > 0:
            model = self.pinned.get("review_rereview", "sonnet")
        else:
            model = self.model_for_type("review") or self.default
        return self.at_least(model, self.model_for_labels(issue_labels or []))

    def at_least(self, model: str | None, floor: str | None) -> str | None:
        """Return whichever of *model* and *floor* sits higher on ``escalation``.

        A ``None`` on either side yields the other. When either alias is
        off the ladder there is no order to compare, so *model* is
        returned unchanged.
        """
        if not floor:
            return model
        if not model:
            return floor
        if model not in self.escalation or floor not in self.escalation:
            return model
        if self.escalation.index(floor) > self.escalation.index(model):
            return floor
        return model

    def next_model(self, current: str) -> str:
        """Return the next model in the escalation ladder.

        If *current* is already at the top of the ladder, or isn't on the
        ladder at all, return *current* unchanged.
        """
        try:
            idx = self.escalation.index(current)
        except ValueError:
            return current
        if idx + 1 < len(self.escalation):
            return self.escalation[idx + 1]
        return current

    def resolve(self, alias: str | None) -> str | None:
        """Resolve an alias to its pinned exact model id, if configured.

        Returns *alias* unchanged when no mapping exists, and ``None`` when
        *alias* is ``None`` (preserves the "omit --model" code path).
        """
        if alias is None:
            return None
        return self.versions.get(alias, alias)

    def model_for_labels(self, issue_labels: list[str]) -> str | None:
        """Resolve an issue's GitHub labels to a model alias via ``labels``.

        #1430: ``labels`` used to be validated at parse time and read by
        nothing — every dispatch ran ``default`` regardless of the issue's
        tier/category label. This is the resolver every dispatch site now
        calls before falling back to ``default`` itself.

        Precedence when an issue carries several configured labels (e.g.
        both ``bug`` and ``tier:large``) — see
        :meth:`model_for_labels_with_reason` for the full rule (#1633).

        Returns ``None`` (never ``default``) when no configured label is
        present on the issue, or ``labels`` itself is empty — mirroring the
        None-passthrough style of :meth:`resolve`. Callers are expected to
        fall back to ``default`` themselves, e.g.::

            model = override or config.models.model_for_labels(issue_labels) or config.models.default
        """
        return self.model_for_labels_with_reason(issue_labels)[0]

    def model_for_labels_with_reason(
        self, issue_labels: list[str]
    ) -> tuple[str | None, str | None, list[str]]:
        """Like :meth:`model_for_labels`, but also returns the label that
        matched and any configured labels it shadowed.

        Returns ``(model, matched_label, shadowed_labels)``, or
        ``(None, None, [])`` under the same conditions
        :meth:`model_for_labels` returns ``None``.

        #1633: precedence used to be decided by *issue-label order* — the
        order GitHub happens to return the issue's own labels in, which
        nothing in this repo controls. That made ``tier:small``/
        ``tier:large`` no-ops on any issue that also carried a type label
        (``bug``/``enhancement``/...), and let the same issue re-route
        just by having a label removed and re-added. Precedence is now
        deterministic and config-driven instead:

        1. ``tier:*`` entries are checked first — they are documented as
           size-tier *overrides* over the type-label entries.
        2. All other entries are checked next.

        Within each group, ties are broken by ``labels``'s own iteration
        order (insertion order from ``coordinator.yml``), not the issue's
        label order — so the same issue + config always resolves to the
        same model, regardless of what order GitHub reports the issue's
        labels in.

        #1454: a silent fall-through to ``default`` (stale/missing label)
        looks identical to an intentional default from the CLI output
        alone. Callers use the matched label to print *why* a model was
        chosen, and *shadowed_labels* (every other configured label also
        present on the issue, in resolution order) to print what lost —
        see :func:`describe_model_choice`.
        """
        if not self.labels:
            return None, None, []
        present_in_config_order = [
            label for label in self.labels if label in issue_labels
        ]
        if not present_in_config_order:
            return None, None, []
        tier_candidates = [
            label for label in present_in_config_order if label.startswith("tier:")
        ]
        other_candidates = [
            label for label in present_in_config_order if not label.startswith("tier:")
        ]
        ordered_candidates = tier_candidates + other_candidates
        matched = ordered_candidates[0]
        shadowed = ordered_candidates[1:]
        return self.labels[matched], matched, shadowed

    def model_for_estimate(self, estimate: str | None) -> str | None:
        """Map a plan worker's ``ESTIMATE`` to a model alias via ``escalation``.

        #1430: once a plan has run, its ``ESTIMATE`` (trivial | small |
        medium | large — derived from actually reading the code) is a
        better-informed signal than the label chosen at issue-creation time,
        so ``approve_plan`` uses this to override the label-derived model
        for the work assignment it dispatches.

        ``trivial``/``small`` resolve to the lowest rung of ``escalation``,
        ``medium`` to the middle, ``large`` to the top — clamped to
        ``len(escalation) - 1`` so a short/custom ladder doesn't index out
        of range. Returns ``None`` for an empty/unrecognised estimate or an
        empty ``escalation`` list — callers fall back to the label-derived
        or default model themselves.
        """
        if not estimate or not self.escalation:
            return None
        idx = _ESTIMATE_RUNG.get(estimate.strip().lower())
        if idx is None:
            return None
        idx = min(idx, len(self.escalation) - 1)
        return self.escalation[idx]


def describe_model_choice(
    *,
    resolved_model: str,
    explicit_reason: str | None = None,
    matched_label: str | None = None,
    shadowed_labels: list[str] | None = None,
    pinned_type: str | None = None,
) -> str:
    """Format a one-line explanation of why *resolved_model* was chosen.

    #1454: dispatch used to print just the bare model name, so a silent
    mis-route to ``models.default`` (e.g. a tier label that hadn't been
    picked up yet) read identically to an intentional default — the exact
    ambiguity that made the stale-label-cache bug expensive to notice.

    *pinned_type*, when set (#1650), wins outright and reports
    ``"(pinned for type=<pinned_type>)"`` — a :attr:`ModelsConfig.pinned`
    match is a stronger, operator-declared signal than any label match or
    explicit reason, so callers pass it only when
    :meth:`ModelsConfig.model_for_type` actually matched for this
    dispatch.

    *explicit_reason*, when set, wins outright (e.g. ``"explicit --model"``
    or ``"resolved at plan time"``) — the caller already knows the model
    didn't come from a fresh label match. Otherwise *matched_label* (from
    :meth:`ModelsConfig.model_for_labels_with_reason`) selects between the
    "via label" and "default; no label match" phrasings.

    #1633: when the issue carried more than one configured label,
    *shadowed_labels* names the ones that lost, so a route that might look
    surprising (e.g. ``tier:large`` winning over ``enhancement``) is
    self-explaining at dispatch time instead of reading like the older,
    order-dependent bug.
    """
    if pinned_type:
        return f"{resolved_model} (pinned for type={pinned_type})"
    if explicit_reason:
        return f"{resolved_model} ({explicit_reason})"
    if matched_label:
        if shadowed_labels:
            shadowed_str = ", ".join(repr(label) for label in shadowed_labels)
            return (
                f"{resolved_model} (via label {matched_label!r}, "
                f"shadowing {shadowed_str})"
            )
        return f"{resolved_model} (via label {matched_label!r})"
    return f"{resolved_model} (default; no label match)"


@dataclass
class DispatchConfig:
    """Smart task-splitting configuration.

    When ``auto_split`` is ``True`` (the default), the ``coord approve``
    command analyses each proposal's ``files_likely`` list.  If the file
    count exceeds ``max_files_per_worker``, the work is shown to the user
    split into parallel/sequential chunks for confirmation before dispatch.

    Set ``auto_split: false`` to disable the splitting analysis entirely.

    When ``require_plan`` is ``True``, ``coord assign`` defaults to
    ``--plan-only`` behaviour — the worker reads the codebase and produces a
    structured plan without writing any code.  The user then runs
    ``coord approve-plan`` or ``coord reject-plan`` to act on the plan.
    Pass ``--no-plan`` to ``coord assign`` to override this default and
    dispatch a work assignment directly.  Assignments of type ``review``,
    ``smoke``, or ``plan`` are never affected by this setting.
    """

    max_files_per_worker: int = 8
    auto_split: bool = True
    require_plan: bool = False


@dataclass
class UsageGateConfig:
    """Pre-flight gate on the account's Max-plan 5h/weekly usage windows
    (#1466).  ``coord drive``'s ``preflight()`` and the ``coord approve``
    batch path probe ``claude -p "/usage"`` (see ``coord.usage_limits``) and
    consult this before dispatching, so a run doesn't start work that's
    certain to run straight into a 5-hour or weekly wall — the first sign of
    which was previously a worker dying mid-task with the branch stranded.

    ``mode`` is both the on/off switch and the enforcement level:

    - ``"disabled"``   — never probe, never gate. Pre-#1466 behaviour.
    - ``"warn"``  — probe and print a warning above threshold, but never
      refuse a dispatch. **The default** — until the probe's prose parse
      (``.result`` is NOT a stable contract, see ``coord.usage_limits``'s
      docstring) has enough field mileage to trust for blocking real work.
    - ``"block"`` — refuse to dispatch above threshold.
    - ``"reroute"`` (#1649) — above threshold, don't refuse OR silently
      proceed: pick the first rung of ``models.escalation`` whose provider
      is NOT the one the usage window is constraining, and dispatch there
      instead. Exists because once the escalation ladder can name a
      non-``claude`` provider (``provider/model`` rungs, same ``"/"``
      convention as ``models.pinned`` — see :func:`parse_model_route`), the
      operator's actual want when approaching a wall is "keep working on a
      cheaper/different backend", not "stop". Two cases fall back to
      ``reroute_fallback`` (never a silent dispatch anyway):
      :attr:`coord.config.ModelsConfig.pinned` stages (``"review"`` by
      default) are exempt from reroute by design — the sibling pin issue
      (#1650) says a pinned stage's model must never be degraded by ANY
      mechanism, including this one; and a ladder with no rung on a
      different provider (true for every deployment until #55's routes
      land, since every bare rung is implicitly ``claude``).

    A probe that fails or returns "unknown" (no OAuth subscription session,
    unparseable output, timeout, ...) NEVER blocks, warns, or reroutes
    regardless of ``mode`` — see ``coord.usage_limits.evaluate_usage_gate``.

    CAVEAT: Anthropic announced ``claude -p``/Agent SDK usage moving off the
    subscription windows onto a separate monthly credit pool; that rollout
    is paused as of 2026-06-15, so today this gate correctly predicts a
    headless worker running into the same session/weekly walls ``/usage``
    reports. If the rollout resumes, this gate stops being predictive and
    would need to switch to tracking credit balance instead.
    """

    mode: str = "warn"  # "disabled" | "warn" | "block" | "reroute"
    session_threshold_pct: float = 85.0
    week_threshold_pct: float = 90.0
    # ``mode="reroute"``'s own fallback when it can't reroute (pinned stage,
    # or no escalation rung escapes the constrained provider) — "warn" or
    # "block", same vocabulary as ``mode`` itself minus "disabled"/"reroute"
    # (a fallback that itself reroutes, or does nothing, would defeat the
    # "never silently dispatch anyway" guarantee above). Defaults to "warn"
    # — the same safe default ``mode`` itself ships with.
    reroute_fallback: str = "warn"  # "warn" | "block"


#: ``pacing.reset_weekday`` accepts one of these names (case-insensitive),
#: stored internally as its index — the same ``Mon=0..Sun=6`` convention
#: ``datetime.weekday()`` already uses, so ``coord.usage_limits`` never has
#: to re-derive the mapping.
WEEKDAY_NAMES: tuple[str, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


@dataclass
class PacingConfig:
    """``pacing:`` block (#4228) — budget-paced mode selection against the
    #1466 usage gate's own probe (``coord.usage_limits``).

    The operator's fixed weekly subscription budget pulls two goals against
    each other: efficiency (no tokens wasted on trivial single-issue
    re-review/CI churn) and wall-clock throughput (workflow/tranche legs
    finish a coherent batch far faster, but too many of them early in the
    week exhaust the window, and then nothing runs for days until it
    resets). The ideal is running out of budget shortly before the reset,
    having done as much as possible — so ``coord`` should pick *how* to run
    eligible work (single leg, ``coord:workflow`` leg, or a native tranche
    row — #4226/#4227) by spend pace, not by issue shape alone.

    ``enabled`` is ``False`` by default: an absent block means every
    dispatch keeps picking its mode exactly as it does today (issue shape
    alone), with no pacing signal consulted anywhere — see
    :func:`coord.usage_limits.evaluate_pace`.

    ``reset_weekday``/``reset_time``/``tz`` name the weekly reset instant
    the plan's own usage window resets against. This is stated directly by
    the operator rather than parsed out of ``PlanLimits.week_resets_at`` —
    that field is free-text prose from ``claude -p "/usage"``, not a stable
    contract to recover a recurring schedule from (see
    ``coord.usage_limits``'s module docstring). ``tz`` is REQUIRED when
    ``enabled`` is true, validated against the IANA database, and never
    defaults to the daemon's own UTC clock — the same posture
    ``quiet_hours``/:class:`QuietHours` already takes for the identical
    reason: a naive wall-clock time compared against a UTC daemon clock
    would silently misjudge the curve by the operator's own UTC offset.

    ``behind_gap_pct``/``ahead_gap_pct`` are the dead-band width (in
    percentage points) around the target curve before
    :func:`coord.usage_limits.evaluate_pace` calls the account "behind" or
    "ahead" of pace rather than "on pace" — without a dead band, noise
    right at the line would flip the mode decision every tick.

    ``behind_concurrency_multiplier``/``ahead_concurrency_multiplier`` scale
    the already-resolved concurrency ceiling (see
    ``coord.drive_queue.pace_adjusted_max_parallel``): behind pace raises
    it to buy wall-clock time; ahead of pace lowers it.

    ``session_near_limit_pct`` reuses the probe's own ``session_pct``
    (independent of the weekly curve) — at/above this threshold, a long
    workflow/tranche leg risks running into the 5h session wall mid-run, so
    :func:`coord.usage_limits.evaluate_pace` forces single-leg mode
    regardless of how far behind the weekly curve the account is.
    """

    enabled: bool = False
    reset_weekday: int = 5  # Saturday (Mon=0 .. Sun=6) — the operator's own reset day
    reset_time: time = field(default_factory=lambda: time(9, 0))
    tz: str = ""
    behind_gap_pct: float = 10.0
    ahead_gap_pct: float = 10.0
    session_near_limit_pct: float = 70.0
    behind_concurrency_multiplier: float = 1.5
    ahead_concurrency_multiplier: float = 0.5


@dataclass
class BudgetConfig:
    """``budget:`` block (#2131) — the per-leg spend ceiling.

    A single worker leg that runs away is the fleet's most expensive failure
    mode: over 2026-08-08 → 08-11 the twelve legs costing more than $10 were
    3% of all legs and 19% of the entire bill.  This block bounds that tail.

    ``per_leg_ceiling_usd`` is the ceiling in dollars applied to every
    assignment type that has no ``type_ceilings`` entry.  **``0.0`` — the
    default, and what an absent ``budget:`` block yields — means NO CEILING**,
    i.e. exactly today's behaviour, so upgrading can never start killing an
    existing deployment's legs.

    ``type_ceilings`` overrides it per assignment ``type``.  This matters:
    the same window's medians were $3.61 for a sonnet work leg, $6.61 for an
    opus one, $1.61 for a review and $0.44 for a smoke — an $8 ceiling that
    is right for ``work`` is wildly wrong for ``smoke``.  An explicit ``0``
    for a type disables the ceiling for that type alone.

    Resolution is :meth:`ceiling_for`.  The value is carried to the agent on
    the ``POST /assign`` wire (``AssignmentSpec.cost_ceiling_usd``) rather
    than read from an agent's own config, so a config-free agent
    (docs/EPHEMERAL_WORKERS.md) is covered too.

    **Headless legs only.**  Enforcement reads the worker's stream-json
    transcript, and interactive legs are precisely the logs that are not
    stream-json (#1710) — see :mod:`coord.spend_ceiling` for the full
    statement of that limit and of what the mid-flight number actually is.
    """

    per_leg_ceiling_usd: float = 0.0
    type_ceilings: dict[str, float] = field(default_factory=dict)

    def ceiling_for(self, assignment_type: str | None) -> float | None:
        """Ceiling (USD) for *assignment_type*, or ``None`` for no ceiling.

        A ``type_ceilings`` entry always wins — including an explicit ``0``,
        which disables the ceiling for that type rather than falling back to
        the global one.  Absent that, the global ``per_leg_ceiling_usd``
        applies, and ``0`` there means no ceiling at all.
        """
        if assignment_type and assignment_type in self.type_ceilings:
            value = self.type_ceilings[assignment_type]
            return value if value > 0 else None
        return self.per_leg_ceiling_usd if self.per_leg_ceiling_usd > 0 else None


# #846: default wall-clock thresholds (seconds) an assignment of a given
# `type` may run before `coord.notify.detect_needs_attention` flags it.
# Deliberately generous — this is a "human should glance at this" signal,
# not a kill switch (detection + surfacing only, see issue #846).
#
# These are all *headless* types — a `claude -p` worker converging toward a
# result with no one attending it live, so "running way longer than usual"
# is a meaningful stuck signal. `plan`/`mock-author`/`test-author` are
# lighter-weight than `work` (no code-writing convergence loop) but still
# headless, so they get their own explicit (rather than work-fallback)
# tuning. `conflict-fix` is dual-purpose — the automated #241 worker *and*
# the interactive `--merge-of` session share this type (see
# `coord.reconcile.is_interactive_merge_session`) — so it gets a little more
# headroom than `work` to cover a human resolving a semantic conflict.
#
# #1137 audit note: the #1133 follow-up asked whether `merge`/`fix` (the two
# types named in the original #846 ask but left unhandled by #1133) need
# their own entry. `merge` does NOT — there is no literal `type="merge"`
# (a dedicated value was tried and reverted, see
# `is_interactive_merge_session`'s docstring / tests/test_reap_merged_sessions.py
# DISCRIMINATOR NOTE); the interactive `--merge-of` session already shares
# `conflict-fix` above and is covered by its 60m threshold. `fix` (the
# interactive `--fix-of`/`--rework-of` human-attended session) DOES need
# handling — it shares `type="work"` with headless coding workers, so it
# can't get its own entry here either. Instead `attention_threshold_for`
# recognizes it via the same compound discriminator shape as
# `is_interactive_merge_session` — `provider_name="claude-pty"` +
# `review_of_assignment_id` set on a `type="work"` row — and reuses
# `conflict-fix`'s threshold (the same "human resolving someone else's
# feedback" scenario).
#
# #1144 audit note: the same dual-purpose shape exists for `review` and
# `smoke`. Headless auto-review (`coord.review`, no `provider_name`) and
# headless smoke (`coord.smoke`, no `provider_name`) share their types with
# the interactive `--review-of`/`--smoke-of` sessions
# (`coord.commands.dispatch_workers`, `provider_name="claude-pty"` +
# `review_of_assignment_id` set) - plain `review`/`smoke` are only 15m/20m,
# so a human reading a diff or babysitting a smoke run for that long is
# normal, not stuck. `attention_threshold_for` extends the same compound
# discriminator to `assignment_type in ("work", "review", "smoke")` and
# defers all three to `conflict-fix`'s 60m threshold rather than giving
# review/smoke their own tuned value - one interactive threshold for every
# "human attending a claude-pty session tied to an earlier assignment" case
# is easier to reason about than three, and 60m is already generous enough
# to cover a human reading a diff or watching a smoke run.
_DEFAULT_ATTENTION_THRESHOLDS: dict[str, float] = {
    "work": 45 * 60.0,
    "review": 15 * 60.0,
    "smoke": 20 * 60.0,
    "plan": 30 * 60.0,
    "mock-author": 30 * 60.0,
    "test-author": 30 * 60.0,
    "conflict-fix": 60 * 60.0,
}

# #1133: assignment types that are human-attended interactive sessions — a
# developer reading/thinking/typing at a live `claude` TTY (driven via
# `POST /inject/{id}` from the TUI), not a headless worker converging toward
# a result. These have no wall-clock "stuck" concept: a human legitimately
# spending hours reading an issue, chatting through a plan, or validating a
# diff is normal, not stalled (the #846 wall-clock check exists to catch a
# headless worker silently burning budget — see `attention_signal`'s
# docstring for the #448 motivation, which doesn't apply here). Exempt from
# the wall-clock signal unconditionally in `attention_threshold_for` —
# *not* merely by omission from `_DEFAULT_ATTENTION_THRESHOLDS` — so a user
# who overrides `pipeline.attention_thresholds.work` in `coordinator.yml`
# can't accidentally re-arm this check for a chat session via the
# fallback-to-"work" behaviour (see that method's docstring). A user who
# explicitly configures a threshold for one of these types still wins —
# this is a default exemption, not an unconditional one.
INTERACTIVE_SESSION_TYPES: frozenset[str] = frozenset({
    "chat",
    "troubleshoot",
    "audit",
    "milestone-chat",
    "refinement",
    "new-issue-chat",
    "test-chat",
})


# #2649: per-assignment-type overrides for `coord drive`'s OWN stall
# detector (`Driver._loop`'s "no state change in Nm" nudge) — a different
# signal from `_DEFAULT_ATTENTION_THRESHOLDS` above despite the similar
# shape. That one measures wall clock since a row was *dispatched*
# (`status="running"`); this one measures minutes since the drive's board
# *fingerprint* last changed while a stage sits active — the two can and do
# diverge (a worker can be actively producing output for well over an
# attention threshold without the board fingerprint moving at all).
#
# Seeded from one measured run (claude-coordinator#2572, 2026-08-23,
# dellserver): under the flat 20m default, a `work` stage completed at
# ~26m and the Test-stage (board `type="smoke"`) completed at ~22m — both
# routine, both false positives. `work`/`smoke` get raised, evidenced
# entries here; every other type (`review` at ~8m, `conflict-fix` at ~9m in
# that same run, plus `merge`/`plan`/`mock-author`/`test-author`/... with no
# counter-evidence at all) is intentionally left OFF this table and keeps
# falling back to the drive's own `--stall` value exactly as before —
# see `PipelineConfig.stall_threshold_secs`.
_DEFAULT_STALL_THRESHOLDS: dict[str, float] = {
    "work": 35 * 60.0,
    "smoke": 35 * 60.0,
}


@dataclass
class LivenessAuditorConfig:
    """#2048: cheap, independent per-turn liveness auditor tunables.

    ``enabled`` (default ``False``) — the auditor ships dark. It costs a
    ``claude -p`` subprocess spawn per debounced audit, so it earns trust
    the same way ``auto_dispatch_stalled``/``escalate_semantic_conflicts``
    did before it: off until an operator turns it on. Unlike a
    daemon-side setting, a config change here does NOT need a
    ``coord-serve`` restart: ``detect_liveness_stall`` only runs inside
    ``coord notify``'s ``run()``, invoked as a fresh CLI process by the
    ``coord-notify.timer`` systemd unit (or by ``coord drive``'s stall
    nudge) — each invocation loads this config fresh off disk, so an edit
    takes effect on the next timer tick (≤5 min), independent of any
    long-running daemon.

    ``strikes`` — consecutive ``blocked`` verdicts required before an
    ``EVENT_LIVENESS_STALL`` is raised. One bad turn is normal; this many
    in a row is a stall. Default 3 (matches OpenChamber's Session Goals,
    the prior art this borrows from).

    ``debounce_seconds`` — minimum wall-clock gap between audits for the
    same assignment. A stall is a multi-minute phenomenon; auditing every
    turn buys no extra signal and pays for a process spawn each time.
    Default 60s.

    ``model`` — the model the audit subprocess runs. Default
    ``"claude-haiku-4-5"``, the cheapest current model — the audit's whole
    design rests on a fixed ~1k-token context, so the cost stays flat
    regardless of session length (see ``coord/liveness_auditor.py``'s
    module docstring for the numbers).

    ``timeout_seconds`` — subprocess timeout per audit call. Default 30s.

    ``claude_bin`` — override the ``claude`` binary path/name, mirroring
    other subprocess-spawning config in this file. ``None`` (default) uses
    the CLI's own resolution of ``claude`` on ``$PATH``.
    """

    enabled: bool = False
    strikes: int = DEFAULT_LIVENESS_STRIKES
    debounce_seconds: float = DEFAULT_LIVENESS_DEBOUNCE_SECONDS
    model: str = DEFAULT_LIVENESS_MODEL
    timeout_seconds: float = DEFAULT_LIVENESS_TIMEOUT_SECONDS
    claude_bin: str | None = None


@dataclass
class BoardDoctorAutoFileConfig:
    """#4512: ``board_doctor.auto_file`` — the coordinator-bug auto-file
    sweep's own fleet-wide tunables. See :class:`BoardDoctorConfig`'s
    ``auto_file`` field for the full rationale.
    """

    enabled: bool = True
    max_per_day: int = 2


@dataclass
class BoardDoctorConfig:
    """#3771: fleet-wide tunables for the board-doctor investigate tier (C1).

    This is a SIBLING top-level section to ``pipeline:``, not nested under
    it — unlike ``LivenessAuditorConfig``. The investigate tier's actual
    on/off decision is two-part: a repo's own
    ``repos[].board_doctor.investigate`` (``Repo.board_doctor``, default
    ``True``) AND this fleet-wide switch must both be armed. Either one
    being ``False`` disarms the tier for that repo; a stuck row then falls
    through to the alert tier (C4) exactly as it did before the investigate
    tier existed.

    ``investigate`` defaults to ``True`` at the fleet level, same as the
    per-repo default — the tier has a proven fleet-wide track record, so
    neither layer requires an explicit opt-in anymore. This switch exists
    purely as an operator kill switch (e.g. during an incident, or while
    the investigate tier's dispatch budget is being tuned), not as a
    safety-by-default gate. ``coord drive-queue sweep --no-investigate``
    is the equivalent one-shot CLI override for a single sweep, without
    editing ``coordinator.yml``.

    `coord.board_doctor_policy._investigate_tier_enabled` is the single
    function that reads both this field and the per-repo opt-in — see its
    docstring for the full decision, so there is exactly one place to look.

    ``finish`` is the fleet-wide switch for Trigger A (#3835), mirroring
    ``investigate`` exactly: a repo must still opt in via its own
    ``repos[].board_doctor.finish`` (``BoardDoctorRepoConfig.finish``,
    default ``False``) for a nit-only `request-changes` to route to a
    finisher leg instead of the #476 gate's silent approve-with-nits.
    `coord.board_doctor_policy._finisher_tier_enabled` reads both this
    field and the per-repo opt-in.

    ``stale_race`` is the fleet-wide switch for #3859's checks-stale-race
    disposition. Unlike ``investigate``/``finish``, the per-repo field
    (``BoardDoctorRepoConfig.stale_race``) defaults ``True`` rather than
    ``False`` — the disposition only orders stale-rebase retries a repo is
    already exposed to, it does not dispatch anything new, so there is no
    safety case for requiring an explicit per-repo opt-in. A repo opts OUT
    by setting its own ``repos[].board_doctor.stale_race: false``.
    `coord.board_doctor_policy._stale_race_tier_enabled` reads both this
    field and the per-repo switch.

    ``followthrough`` is the fleet-wide switch for the merged-partial
    follow-through disposition, mirroring ``stale_race`` exactly: a repo's
    own ``repos[].board_doctor.followthrough`` (``BoardDoctorRepoConfig.
    followthrough``) defaults ``True`` too, since the disposition has the
    same proven fleet-wide track record — a repo opts OUT by setting its
    own field to ``false``. ``followthrough_cap`` is the per-issue budget
    — the most follow-up issues one plan may file; a plan proposing more
    is rejected and alerted instead of written.

    ``no_progress_minutes`` (#3888) is the fleet-wide threshold the sweep
    uses to decide whether a queue row that is not already in its stuck set
    (no `block_log` episode, no merge-queue entry) has gone long enough
    without progress to classify anyway — see
    :func:`coord.board_doctor.no_progress_rows`. A row inside this window
    is left alone; one outside it is always classified, down to
    :data:`coord.queue_diagnose.CAUSE_UNKNOWN` when nothing else fits.

    ``log_retention_days`` (#3889) is how long a decision-log entry
    (``coord drive-queue doctor-log``) survives in the ``board_doctor_log``
    table before age-based pruning drops it. Default 90 — matches
    :data:`coord.state.BOARD_DOCTOR_LOG_RETENTION_DAYS`, which is the
    fallback used when this is unset or unreadable (e.g. a thin client with
    no loaded config in scope).

    ``backoff_initial_hours``/``backoff_cap_hours`` (#3889, #3875 ask C) are
    the re-alert schedule for a row stuck on the SAME escalated cause: the
    wait before the FIRST re-alert, and the ceiling that wait doubles
    towards on every subsequent one. Defaults (1h / 24h) match
    :data:`coord.state.BOARD_DOCTOR_BACKOFF_INITIAL_HOURS` /
    :data:`coord.state.BOARD_DOCTOR_BACKOFF_CAP_HOURS`, the fallbacks used
    on the same read failure.

    ``fixit_leg_budget`` (#3889, #3875 ask B) is the investigate tier's own
    per-repo dispatch budget for fix-it worker legs, independent of a
    repo's ordinary ``max_parallel`` ceiling — see
    :data:`coord.board_doctor_policy.FIXIT_LEG_BUDGET_DEFAULT`, the
    fallback used on the same read failure. Read fresh every sweep
    (:func:`coord.board_doctor_policy.make_investigate_capacity_check`), so
    a change here needs no daemon restart to take effect.

    ``outcome_grace_hours`` (#3907) is how long an open outcome-log decision
    is left ungraded after it is logged, so a leg (or the row's drive) that
    is still running does not get graded `regressed` against work in
    flight. Default 3h — matches
    :data:`coord.state.BOARD_DOCTOR_OUTCOME_GRACE_HOURS`, the fallback used
    on the same read failure as every other knob in this section.

    ``auto_refile`` (#4038) is the fleet-wide switch for the auto-refile
    disposition, mirroring ``followthrough`` exactly: a repo's own
    ``repos[].board_doctor.auto_refile``
    (``BoardDoctorRepoConfig.auto_refile``) defaults ``True`` too, so a
    repo opts OUT by setting its own field to ``false``.

    ``auto_split`` (#4034) is the fleet-wide switch for the auto-split
    disposition, mirroring ``auto_refile`` exactly: a repo's own
    ``repos[].board_doctor.auto_split``
    (``BoardDoctorRepoConfig.auto_split``) defaults ``True`` too.

    ``config_drift_autofix`` (#4035) is the fleet-wide switch for the
    config-drift autofix disposition, mirroring ``auto_split`` exactly: a
    repo's own ``repos[].board_doctor.
    config_drift_autofix`` (``BoardDoctorRepoConfig.config_drift_autofix``)
    defaults ``True`` too.

    ``triage`` (#4100) is the fleet-wide kill switch for #4093's
    triage-first routing — every edge it reaches (the Test-stage retry/
    route table, the CI-red merge-gate route, the merge-conflict route)
    — mirroring ``auto_refile``/``auto_split``/``config_drift_autofix``
    exactly: a repo's own ``repos[].board_doctor.triage``
    (``BoardDoctorRepoConfig.triage``) defaults ``True`` too, so the
    system ships ON everywhere unless either this fleet switch or a
    repo's own field is explicitly set to ``false``. Read fresh on every
    call (``coord.board_doctor_policy._triage_tier_enabled``, never
    cached), so flipping it here takes effect on the very next tick/poll
    — no daemon or ``coord drive`` restart needed.

    ``discover_relatedness_clusters`` (#4435) is the fleet-wide opt-in for
    the standalone relatedness-cluster discovery sweep
    (``coord.board_doctor.run_relatedness_cluster_sweep``) — UNLIKE every
    switch above, it defaults ``False``: the sweep does its own fresh `gh
    issue list` read per configured repo (never reusing an ordinary
    sweep's already-fetched rows) and is a brand new heuristic with a
    real false-positive risk (#4421), so it ships off until an operator
    explicitly arms it here. There is no per-repo override — the sweep
    already walks every configured repo itself, so there is nothing for a
    per-repo field to narrow. Read fresh every call
    (``coord.board_doctor.run_sweep``'s own ``discover_relatedness_
    clusters_sweep`` parameter defaults to ``None`` and falls back to this
    field exactly when the caller does not explicitly pass ``True``/
    ``False``), so flipping it here takes effect on the very next
    scheduled sweep with no daemon restart.

    ``auto_file`` (#4512) is the fleet-wide knob for the coordinator-bug
    auto-file sweep (``coord.board_doctor_autofile.run_autofile_sweep``):
    ``board_doctor.auto_file.enabled`` (default ``True``) is the kill
    switch, mirroring ``discover_relatedness_clusters``'s own "whole sweep,
    no per-repo override" shape — a recurring coordinator-side cause is
    never scoped to one downstream repo. ``board_doctor.auto_file.
    max_per_day`` (default 2) is the cap on how many freshly filed issues
    one day may also queue; a filing past the cap still happens, it is
    just left unqueued with a single alert for the day instead of one per
    over-cap filing.
    """

    investigate: bool = True
    finish: bool = True
    stale_race: bool = True
    followthrough: bool = True
    followthrough_cap: int = 5
    no_progress_minutes: int = 60
    log_retention_days: int = 90
    backoff_initial_hours: float = 1.0
    backoff_cap_hours: float = 24.0
    fixit_leg_budget: int = 1
    outcome_grace_hours: float = 3.0
    auto_refile: bool = True
    auto_split: bool = True
    config_drift_autofix: bool = True
    triage: bool = True
    discover_relatedness_clusters: bool = False
    auto_file: BoardDoctorAutoFileConfig = field(default_factory=BoardDoctorAutoFileConfig)


KNOWN_GATE_NAMES = ("test", "review", "uat", "merge")
"""Gate names the pipeline currently understands, in ``pipeline.default_gates``
and any ``pipeline.labels[*]`` entry (#3269, S-1 of #3261).

This is a name registry only — validation that a gate name is *known* — not
yet the gate's real behavioural data (that starts with S-2 of #3261, which
turns each name into a ``GateSpec``). Mirrors the posture of
``coord.acceptance_drivers.SUPPORTED_KINDS``: a name may be declared ahead of
being wired up as real gate data, but naming something that doesn't exist at
all must fail config load, never parse clean and silently vanish (the
``"reveiw"`` typo #3269 was filed over — nothing consults it, and
``"review" in gates`` in ``coord.merge_queue`` never matches it).

Seeded with exactly the four gate names in use fleet-wide today:
``test``, ``review``, ``uat`` (#2687), ``merge``. Adding a fifth here is a
separate, deliberate change, not part of this slice.
"""


@dataclass
class PipelineConfig:
    """Assignment lifecycle gate configuration.

    ``default_gates`` is the list of approval steps required for every work
    assignment unless overridden by an issue label.  ``labels`` maps GitHub
    issue label names to gate lists, allowing per-label overrides — e.g.
    a ``hotfix`` label could bypass review with ``hotfix: [merge]``.

    ``auto_loop`` enables the automated review → fix → re-review cycle.
    When ``True`` (default), a review that requests changes automatically
    dispatches a fix worker.  The fix worker then receives a fresh review,
    and the cycle continues until the review approves or
    ``max_review_iterations`` is reached.

    ``max_review_iterations`` is the maximum number of fix rounds before
    the auto-loop stops and posts a notice asking for manual intervention.
    Default is 5.

    ``escalate_fix_model`` controls whether auto-dispatched fix workers
    escalate the model on each bounce iteration.  When ``True`` (default),
    the first fix stays on ``models.default`` and each subsequent fix
    iteration climbs one rung up ``models.escalation`` (capped at the top).
    When ``False``, fix dispatches set no model (today's behaviour: the
    agent falls back to ``claude -p``'s default).

    ``attention_thresholds`` (#846) maps assignment ``type`` (``"work"``,
    ``"review"``, ``"smoke"``, ...) to a wall-clock duration (seconds) that
    an assignment may sit in ``status="running"`` before
    ``coord.notify.detect_needs_attention`` flags it. A type not present in
    the mapping falls back to ``_DEFAULT_ATTENTION_THRESHOLDS``, *unless*
    it's a human-attended interactive type (#1133,
    :data:`INTERACTIVE_SESSION_TYPES` — ``"chat"``, ``"troubleshoot"``,
    ``"audit"``, ``"milestone-chat"``, ``"refinement"``,
    ``"new-issue-chat"``, ``"test-chat"``), which is exempt from the
    wall-clock check entirely by default — see
    :meth:`attention_threshold_for`. An interactive ``--fix-of``/
    ``--rework-of`` session (#1137) is also recognized there, by
    ``provider_name``/``review_of_assignment_id`` rather than ``type``
    (it shares ``type="work"`` with headless coding workers), and reuses
    ``conflict-fix``'s threshold. The interactive ``--review-of`` and
    ``--smoke-of`` sessions (#1144) are recognized the same way for
    ``type="review"``/``type="smoke"`` and also reuse ``conflict-fix``'s
    threshold, rather than plain review's 15m or smoke's 20m.

    ``escalate_semantic_conflicts`` (#1291) controls whether a conflict-fix
    worker that gives up on a **semantic** conflict (it emits the
    ``coord:conflict=semantic`` marker on its ``STUCK:`` line) gets ONE
    second attempt from a stronger model
    (``semantic_conflict_model``, default ``"opus"``) before the merge
    entry is parked ``HUMAN_REQUIRED``.  **Defaults to ``False``** — this
    ships dark until it earns trust on real conflicts.  The escalated
    attempt consumes the existing one-per-entry conflict-fix retry cap, so
    a second semantic failure goes to ``HUMAN_REQUIRED`` exactly as today;
    there is no loop.  It is still subject to every merge gate (tests,
    ``coord verify-merge``, CI, review) — nothing is force-merged.

    #2566: shipping dark by default means the tier this flag guards can
    look, from the outside, like it silently failed rather than never ran.
    When a conflict-fix worker's SEMANTIC verdict is read (see #2565) and
    this flag is off, ``coord.reconcile.on_conflict_fix_done`` says so
    explicitly in the parked entry's error and in the GitHub comment —
    :func:`coord.conflict_fix.semantic_escalation_disabled` is the
    predicate. That closes the *legibility* half of the gap; turning the
    tier on for real is still a ``coordinator.yml`` decision an operator
    makes deliberately, not something this repo's code can default for
    every fleet.

    ``convergence_rounds`` (#846) is the number of fix/review rounds
    (``Assignment.review_iteration``) an assignment may accumulate without
    reaching a green test verdict + approved review before it is flagged as
    non-converging (thrashing). Default 3.

    ``auto_dispatch_stalled`` (#1478) controls whether
    ``coord.notify.detect_stalled_pipeline`` (#1441) gets a dispatch arm in
    addition to its diagnostic GitHub comment. Detection + narration is
    always on (there is no flag for that half — it is cheap and has shipped
    since #1441); this flag gates only the *action*: enqueueing an
    ``approved_not_queued`` row for merge, dispatching a conflict-fix for a
    merge entry stuck ``CONFLICT``, or dispatching the fix/review a
    review-completion transition would have. **Defaults to ``False``** —
    ships dark, same posture as ``escalate_semantic_conflicts``, until
    unattended dispatch on a stalled row earns trust. The one-shot
    ``notified`` ledger keyed by ``_stalled_notified_key`` (shared with the
    comment) still applies, so a row is acted on once per tick-cycle, not
    every 5 minutes.

    ``liveness_auditor`` (#2048) configures the cheap, independent,
    per-turn liveness auditor — see :class:`LivenessAuditorConfig`. Off by
    default; gates nothing even when enabled (see
    :func:`coord.notify.detect_liveness_stall`).

    ``confirm_test_verdict`` (#2464) controls whether a Test-stage PASS
    claim is independently re-run before it is recorded — see
    :mod:`coord.confirm_test`. **Defaults to ``True``**, unlike the
    ships-dark flags above, and deliberately so: the thing it guards is a
    verdict the worker issued about its own work, and a correctness gate
    that must be switched on is the posture that let the defect ship. It is
    also cheap to leave on where it cannot apply — a machine with no local
    checkout of the repo returns "inconclusive" and the pre-#2464 behaviour
    stands. Costs one real suite run per Test-stage completion where it
    *can* apply; set ``false`` (or ``COORD_CONFIRM_TEST_VERDICT=0``) to opt
    back out.

    ``auto_heal_phantom_rows`` (#2536) controls whether
    ``coord.notify._sweep_phantom_rows`` gets to act, on
    ``coord-notify.timer``'s existing cadence, on a ``running`` board row
    its own recorded machine confirms is dead (see
    ``coord.diagnose.sweep_dead_running_rows``). **Defaults to ``True``**,
    the same posture as ``confirm_test_verdict`` and for the same reason:
    this closes a real bug (a phantom row silently holding its repo's
    entire drive-queue concurrency slot indefinitely — #2536) rather than
    adding a new capability, and every action it takes is gated behind a
    CONFIRMED-dead liveness read (never an ambiguous "unknown" one — #1870)
    plus a wall-clock buffer past the row's own ``needs_attention``
    threshold, so it never races a session that is merely idle between
    turns. Unlike ``auto_dispatch_stalled``/``escalate_semantic_conflicts``,
    it never dispatches new work and never touches a branch — the recovery
    is the same non-destructive one ``coord diagnose --reset`` already
    performs by hand (branch/commits preserved, stage re-dispatchable). Set
    ``false`` to require a human to run ``coord diagnose --reset``
    themselves, as before #2536.

    ``auto_heal_stuck_test_state`` (#2803) controls whether
    ``coord.notify._sweep_stuck_test_state`` gets to act, on the daemon's
    own tick (``coord.notify.run_drain``), on a work row wedged at
    ``test_state="running"`` well past its Test-stage child's own
    resolution — see ``coord.diagnose.sweep_stuck_test_state_rows``.
    **Defaults to ``True``**, the same posture as ``auto_heal_phantom_rows``
    and for the same reason: this closes a real bug (a lost Test-stage
    verdict write silently blocking the whole pipeline, and every
    ``after=``-chained drive-queue entry behind it, until a 240-minute drive
    deadline gives up with a misleading cause — vimcode#555) rather than
    adding a new capability. Every action it takes is gated on the Test-stage
    child having already reached a TERMINAL status (or never having existed
    at all) plus a fixed grace window past that — it never touches a child
    that is still genuinely running, which stays
    ``auto_heal_phantom_rows``'/``coord.notify.detect_needs_attention``'s
    job. It never fabricates a pass/fail verdict either: recovery always
    goes through ``coord.reconcile.propagate_smoke_terminal_failure``, the
    same environmental-vs-work classification the manual ``coord diagnose
    --stage test`` recovery already uses. Set ``false`` to require a human
    to run that command themselves, as before #2803.

    ``auto_heal_stuck_finalizing`` (#4556) controls whether
    ``coord.board_doctor.run_stuck_finalizing_heal_sweep`` gets to act,
    every plain (non-mechanical) ``coord.board_doctor.run_sweep`` round, on
    a size-triage or ordinary review LEG whose own row is wedged at
    ``status="finalizing"`` — the sibling gap ``auto_heal_stuck_test_state``
    above leaves: that one only ever heals a PARENT work row's
    ``test_state`` column from its Test-stage CHILD's resolution, never the
    leg's own row. See ``coord.diagnose.sweep_stuck_finalizing_rows`` for
    the independent-evidence gate (an already-recorded completion
    notification, a confirmed-dead agent session, or a parseable terminal
    verdict already sitting in the log) every action here still requires.
    **Defaults to ``True``**, same posture and same reasoning as
    ``auto_heal_stuck_test_state``: a lost verdict-capture step silently
    parks the drive-queue entry behind it forever, rather than this being a
    new capability. Set ``false`` to require a human to run that sweep (or
    ``coord diagnose --reset``) themselves.

    ``max_fix_rounds`` (#2604) is the fleet-wide default for a
    **tick-launched** ``coord drive --tmux --max-fix-rounds`` — set once here
    instead of on every ``coord drive-queue add``. ``None`` (the default)
    leaves each tick-launched drive at
    ``coord.drive_queue.DEFAULT_TICK_MAX_FIX_ROUNDS`` (2), deliberately lower
    than interactive ``coord drive``'s own default of 3: see that constant's
    docstring for why an unattended round costs more than an attended one.
    An entry's own ``coord drive-queue add --max-fix-rounds`` always wins
    over this — see ``coord.drive_queue.effective_max_fix_rounds`` for the
    full resolution order. This does **not** change interactive ``coord
    drive``'s own default; it is read only by the drive-queue tick.

    ``max_parallel_per_repo`` (#2573) is the fleet-wide default for
    ``coord drive-queue tick``'s per-repo concurrency ceiling (#1972,
    ``--max-parallel-per-repo`` — see ``docs/DRIVE_QUEUE.md`` §9). It exists
    so that value can live in ``coordinator.yml`` instead of a systemd
    drop-in: a drop-in has to restate the packaged unit's ENTIRE
    ``ExecStart=`` to change one flag, and that copy silently drifts —
    #2573 found dellserver's live drop-in reverting #2314's pinned-venv
    ``ExecStart`` path back to a worker-overwritable one, purely as a side
    effect of the drop-in also carrying this setting. ``None`` (the
    default) leaves the ceiling at
    ``coord.drive_queue.DEFAULT_MAX_PARALLEL_PER_REPO`` (1). An explicit
    ``coord drive-queue tick --max-parallel-per-repo N`` on the command line
    always wins over this fleet default — see
    ``coord.commands.drive_queue.drive_queue_tick`` for the resolution
    order, which mirrors ``max_fix_rounds`` above.

    ``stall_thresholds`` (#2649) maps assignment ``type`` to a per-type
    override (seconds) for ``coord drive``'s OWN stall detector — see
    :data:`_DEFAULT_STALL_THRESHOLDS` for the shape and the evidence behind
    its two seeded entries, and :meth:`stall_threshold_secs` for how a type
    absent from the table falls back to the drive's flat ``--stall`` value.

    ``max_parallel`` (#3388) is the fleet-wide default for ``coord
    drive-queue tick``'s GLOBAL concurrency ceiling (``--max-parallel``) —
    the sibling of ``max_parallel_per_repo`` above, added for the same
    reason: a systemd unit's hardcoded ``--max-parallel 4`` encoded a fact
    about the fleet (repo count times per-repo ceiling) that nobody revisited
    when either side changed, and two repos alone starved the other twelve
    once ``max_parallel_per_repo`` could exceed 1 (#2012, #2057, #2573).
    ``None`` (the default) leaves the ceiling at
    ``coord.drive_queue.default_max_parallel``'s derivation — ``repo_count *
    max_parallel_per_repo``, clamped to ``concurrency.max_workers`` — rather
    than a hand-maintained constant. An explicit ``coord drive-queue tick
    --max-parallel N`` on the command line always wins over this, exactly
    mirroring ``max_parallel_per_repo``'s own resolution order — see
    ``coord.commands.drive_queue.drive_queue_tick``.

    ``learn_attention_thresholds`` (#4142) controls whether
    :meth:`attention_threshold_for` replaces an un-overridden built-in
    default with the p90 duration of that repo's own successful legs of the
    same type (:func:`coord.usage.p90_attention_threshold`) once there is
    enough history — see that method's docstring for the full resolution
    order. **Defaults to ``True``**: the fixed 45m ``work`` default is a
    fleet-wide guess, and a repo whose first-work legs normally run
    45-69m (quadraui) fires a false alert on nearly every one under the
    fixed default alone. Set ``false`` to pin every type to its fixed
    default regardless of history — e.g. while validating a fleet
    migration, or if a repo's history is too noisy to trust.

    ``stacking`` (#4489/#4497) is :class:`StackingConfig`: per-repo opt-in,
    defaulting every repo to ``False`` (today's behaviour — a row's Work
    leg always branches from the repo's base/milestone branch). A repo
    that opts in lets a row whose ONLY unmet hard pre-req is in flight and
    approved dispatch its Work leg from that pre-req's own branch instead
    of waiting for it to land — see ``coord.branch_model.
    resolve_stacking_base``.
    """

    default_gates: list[str] = field(default_factory=lambda: ["test", "review", "merge"])
    labels: dict[str, list[str]] = field(default_factory=dict)
    auto_loop: bool = True
    max_review_iterations: int = 5
    escalate_fix_model: bool = True
    # #1291 — DEFAULT OFF. See the class docstring.
    escalate_semantic_conflicts: bool = False
    semantic_conflict_model: str = "opus"
    # #1478 — DEFAULT OFF. See the class docstring.
    auto_dispatch_stalled: bool = False
    attention_thresholds: dict[str, float] = field(
        default_factory=lambda: dict(_DEFAULT_ATTENTION_THRESHOLDS)
    )
    convergence_rounds: int = 3
    # #2048 — DEFAULT OFF. See LivenessAuditorConfig's docstring.
    liveness_auditor: LivenessAuditorConfig = field(default_factory=LivenessAuditorConfig)
    # #2464 — DEFAULT ON. See the class docstring.
    confirm_test_verdict: bool = True
    # #2536 — DEFAULT ON. See the class docstring.
    auto_heal_phantom_rows: bool = True
    # #2803 — DEFAULT ON. See the class docstring.
    auto_heal_stuck_test_state: bool = True
    # #4556 — DEFAULT ON. See the class docstring.
    auto_heal_stuck_finalizing: bool = True
    # #2604 — None means "use coord.drive_queue.DEFAULT_TICK_MAX_FIX_ROUNDS".
    # See the class docstring.
    max_fix_rounds: int | None = None
    # #2573 — None means "use coord.drive_queue.DEFAULT_MAX_PARALLEL_PER_REPO".
    # See the class docstring.
    max_parallel_per_repo: int | None = None
    # #2649 — per-type overrides for `coord drive`'s own stall detector.
    # See the class docstring / _DEFAULT_STALL_THRESHOLDS.
    stall_thresholds: dict[str, float] = field(
        default_factory=lambda: dict(_DEFAULT_STALL_THRESHOLDS)
    )
    # #3388 — None means "derive from the fleet shape", see
    # coord.drive_queue.default_max_parallel. See the class docstring.
    max_parallel: int | None = None
    # #4142 — DEFAULT ON. See the class docstring / attention_threshold_for.
    learn_attention_thresholds: bool = True
    # #4497 — DEFAULT: no repo opted in. See StackingConfig's own docstring.
    stacking: StackingConfig = field(default_factory=StackingConfig)

    def attention_threshold_for(
        self,
        assignment_type: str,
        *,
        provider_name: str | None = None,
        review_of_assignment_id: str | None = None,
        repo_name: str | None = None,
    ) -> float:
        """Wall-clock threshold (seconds) for *assignment_type*.

        Checked in order:

        1. **Interactive session sharing a headless type** (#1137/#1144):
           ``assignment_type in ("work", "review", "smoke")`` with
           ``provider_name == "claude-pty"`` and
           ``review_of_assignment_id`` set (the optional keyword-only args,
           passed by callers that have the full assignment record; both
           default to ``None`` so existing callers that only know the type
           are unaffected). This mirrors
           :func:`coord.reconcile.is_interactive_merge_session`'s compound
           discriminator — a dedicated ``type="fix"``/``type="review-of"``/
           ``type="smoke-of"`` was deliberately not introduced, for the same
           reason a dedicated ``type="merge"`` was reverted (see that
           function's docstring): each of these three shares its type with
           a headless counterpart (``work`` with headless coding workers,
           ``review`` with headless auto-review, ``smoke`` with headless
           smoke). A matching row defers to
           ``attention_threshold_for("conflict-fix")`` — the same "human
           attending a live session, not a worker silently converging"
           scenario that earned conflict-fix its extra headroom in #1133 —
           so an explicit user override of ``conflict-fix`` (but *not* of
           plain ``work``/``review``/``smoke``) still applies. Checked
           *before* the plain ``attention_thresholds`` lookup below for the
           same reason :data:`INTERACTIVE_SESSION_TYPES` is:
           ``attention_thresholds`` always carries built-in ``"work"``/
           ``"review"``/``"smoke"`` entries (the dataclass default copies
           the whole ``_DEFAULT_ATTENTION_THRESHOLDS`` dict), so checking
           that dict first would make this branch unreachable. Deliberately
           does *not* forward *repo_name* to the recursive ``conflict-fix``
           call — a human-attended session's duration says nothing about a
           headless leg's normal runtime, so it must never feed (or be
           judged against) the learned population below.
        2. **Explicit override** — an ``attention_thresholds`` entry for
           *this exact* ``assignment_type`` whose value DIFFERS from
           :data:`_DEFAULT_ATTENTION_THRESHOLDS` (i.e. a user actually typed
           something in ``coordinator.yml``) always wins outright, with no
           learned substitution. An entry equal to the built-in default —
           which is every type's normal state, since the dataclass default
           copies the whole built-in table — is treated the same as "not
           configured" by step 4 below: it's a default waiting to be
           replaced by something better, not a deliberate choice.
        3. **Interactive session type** (#1133,
           :data:`INTERACTIVE_SESSION_TYPES`) — human-attended
           chat/troubleshoot/review-style sessions with no
           headless-convergence concept — exempted (``inf``, never flagged)
           rather than inheriting a headless-worker threshold. Checked
           *before* step 4's learned substitution for the same reason it
           already precedes the fallback: a type with no wall-clock-stuck
           concept at all must never gain one just because a repo happens
           to have duration history under that type string.
        4. **Learned per-repo p90, then the fixed default** (#4142). When
           *repo_name* is given and :data:`learn_attention_thresholds` is
           on, :func:`coord.usage.p90_attention_threshold` is consulted for
           ``(repo_name, assignment_type)`` — the p90 duration of that
           repo's own successful legs of this type. A fixed 45m "work"
           default is a fleet-wide guess that doesn't fit every repo (a
           quadraui first-work leg normally runs 45-69m, well past the
           guess), so once there's enough same-repo history
           (``coord.usage.P90_ATTENTION_MIN_SAMPLES``) to trust, "what
           normal looks like here" replaces it. Falls back to this config's
           own ``"work"`` entry when there's no *repo_name*, the feature is
           off, or the repo/type is too new to have a learned population —
           the exact pre-#4142 behaviour — so a user who only overrides
           ``work`` still gets that value applied to unlisted *headless*
           types too, not the hardcoded default; the hardcoded default is
           reached only when even ``"work"`` was never configured. This
           fallback chain is deliberately scoped to headless types by the
           ``INTERACTIVE_SESSION_TYPES`` check above it: unlike an unlisted
           headless type (probably work-like), an unlisted interactive type
           has no wall-clock-stuck concept at all, so silently reusing
           ``"work"``'s threshold (learned or fixed) for it would be a
           category error, not a reasonable guess.
        """
        if (
            assignment_type in ("work", "review", "smoke")
            and provider_name == "claude-pty"
            and review_of_assignment_id is not None
        ):
            return self.attention_threshold_for("conflict-fix")

        if assignment_type in self.attention_thresholds:
            configured = self.attention_thresholds[assignment_type]
            builtin_default = _DEFAULT_ATTENTION_THRESHOLDS.get(assignment_type)
            if builtin_default is None or configured != builtin_default:
                return configured
            learned = self._learned_threshold(repo_name, assignment_type)
            return configured if learned is None else learned

        if assignment_type in INTERACTIVE_SESSION_TYPES:
            return float("inf")

        learned = self._learned_threshold(repo_name, assignment_type)
        if learned is not None:
            return learned
        return self.attention_thresholds.get(
            "work", _DEFAULT_ATTENTION_THRESHOLDS["work"]
        )

    def _learned_threshold(
        self, repo_name: str | None, assignment_type: str,
    ) -> float | None:
        """The learned per-repo p90 for *assignment_type* (#4142), or
        ``None`` when it isn't applicable/available — see
        :meth:`attention_threshold_for`'s step 4. Never raises: a usage-read
        failure must fall back to the fixed default, not break every caller
        of ``attention_threshold_for`` (the dashboard poller, the
        ``/api/pipeline`` field, every ``coord notify`` tick).
        """
        if repo_name is None or not self.learn_attention_thresholds:
            return None
        from coord.usage import p90_attention_threshold  # noqa: PLC0415

        return p90_attention_threshold(repo_name, assignment_type)

    def stall_threshold_secs(
        self, active_types: Iterable[str], *, default_secs: float
    ) -> float:
        """Seconds of no board-fingerprint-change before ``coord drive``
        nudges a stall, for a stage whose currently-active assignment types
        are *active_types* (``IssueState.active_types`` — usually one type,
        occasionally several when a Test-stage child overlaps its parent).

        A type present in ``stall_thresholds`` (built-in default or
        user-configured — see :data:`_DEFAULT_STALL_THRESHOLDS`) always
        wins over *default_secs*. When more than one active type has an
        entry, the LARGEST wins — a stage is not stalled while ANY of its
        concurrently-active types would still call it normal, so nudging on
        the smaller of two thresholds would defeat the point of the larger
        one. A type with no entry — including ``active_types`` being empty,
        e.g. no assignment is running and the board simply has not moved —
        falls back to *default_secs*, the caller's own ``--stall`` value:
        unlisted types keep exactly today's behaviour.
        """
        candidates = [
            self.stall_thresholds[t] for t in active_types if t in self.stall_thresholds
        ]
        if candidates:
            return max(candidates)
        return default_secs

    def tracked_labels(self) -> list[str]:
        """Return the GitHub issue labels considered part of the pipeline.

        Always includes ``'coord'`` so normal coordinator-tagged issues appear
        in the pipeline panel regardless of per-label gate configuration.
        Additional labels come from the ``labels`` dict keys, sorted for
        stable ordering.
        """
        if not self.labels:
            return ["coord"]
        keys = sorted(self.labels.keys())
        if "coord" not in keys:
            keys = ["coord"] + keys
        return keys

    def gates_for_label(self, label: str | None) -> list[str]:
        """Return the gate list for a specific label, falling back to defaults.

        ``label`` may be ``None`` (no matching tracked label found on the
        issue) — in that case the configured ``default_gates`` are returned.

        #2687: ``"uat"`` is a recognised gate name here alongside ``"test"``/
        ``"review"``/``"merge"`` — it may appear in ``default_gates`` or any
        label's gate list like any other gate. Ordered between ``"review"``
        and ``"merge"`` when present. Unlike the other three, its
        *enforcement* additionally requires the specific repo to have
        ``Repo.uat_preview`` or ``Repo.uat_live_preview`` configured (#2948;
        see ``coord.merge_queue.requires_uat``) — so listing ``"uat"`` here
        is necessary but not sufficient; it is the fleet-wide half of a
        two-part per-repo opt-in.
        """
        if label and label in self.labels:
            return list(self.labels[label])
        return list(self.default_gates)

    def test_precedes_review(self) -> bool:
        """True when the ``test`` gate is ordered *before* ``review`` in the
        default gate list — i.e. the smoke/test verdict gates review dispatch
        (Work → Test → Review), rather than gating only the merge.

        When both gates are present and ``test`` comes first, automatic review
        dispatch waits for a ``passed``/``skipped`` test verdict (see
        ``coord.review.dispatch_pending_reviews``); when ``review`` comes first
        (or either gate is absent) review fires on work completion as before.
        Consulted on the *default* policy only — this governs headless
        review *dispatch* timing (``coord.review.dispatch_pending_reviews``),
        which does not consult per-label overrides. This differs from the
        merge gate's ``requires_smoke``/``requires_review`` (`coord/
        merge_queue.py`), which *do* honour a work item's resolved
        ``required_gates`` (falling back to this default list) since #1213 —
        so a ``["merge"]``-only label can bypass the merge-time review/test
        gates even though a review may still be auto-dispatched under the
        default policy here.
        """
        gates = self.default_gates or []
        if "test" not in gates or "review" not in gates:
            return False
        return gates.index("test") < gates.index("review")


@dataclass
class MergeConfig:
    """Merge behaviour configuration.

    ``auto_drain`` enables automatic draining of READY merge-queue entries on
    each daemon passive tick.  **Default-off** — with no ``merge:`` block in
    ``coordinator.yml`` the daemon never merges automatically and existing
    behaviour is unchanged.

    When enabled, after the enqueue step in ``_tick_loop`` the daemon calls
    :func:`coord.serve_app._auto_drain_tick`, which evaluates the plan
    (review + smoke + CI gates) and merges exactly the entries marked
    ``READY``, in true ``sequence()`` order.  ``BLOCKED`` and terminal
    entries are never touched.  Every auto-merge is logged so the operator
    can audit what drained (#781).

    Set ``max_per_tick`` to cap how many merges the daemon may perform in a
    single tick (default ``0`` = unlimited).

    ``sibling_overlap_aging_hours`` (#920) gates
    :func:`coord.merge_queue.find_sibling_overlaps` — the "these approved
    branches will conflict if merged out of order or late" warning shown by
    ``coord status`` / ``coord merge --plan``. It's the number of hours the
    oldest entry in a file-overlapping cluster of approved (PENDING) queue
    entries must have been waiting before the warning fires. ``0`` disables
    the warning entirely. Default ``24.0``.

    ``auto_revalidate`` (#2829) lets the daemon's own tick resolve a
    stale-but-``passed`` verdict the same way an operator does by hand with
    ``coord merge --revalidate``: compose the candidate(s) onto the current
    base, run the suite once, merge on green. **Default-off**, and a
    strictly larger grant than ``auto_drain`` — it *starts test runs*, not
    just merges pre-approved ones — so it gets its own sibling trust bar
    (tracked in ``docs/MERGE_AUTO_DRAIN_TRUST_BAR.md``) rather than riding
    in on ``auto_drain``'s track record. See
    :func:`coord.serve_app._auto_revalidate_tick` for the lock-hold
    restructure this required: the composite runs OUTSIDE ``_merge_lock``
    and the lock is taken only to re-check the base hasn't moved and then
    merge, so an unattended composite (up to
    ``coord.revalidate.DEFAULT_TIMEOUT_SECONDS`` × ``1 +
    auto_revalidate_max_batch`` worst case) never wedges the whole fleet's
    merge lane the way running it inside the lock would.

    ``auto_revalidate_max_batch`` caps how many candidates one unattended
    composite may validate together — deliberately well under
    :data:`coord.revalidate.MAX_REVALIDATION_BATCH` (10), since a RED
    composite's 1+N solo-run fallback is what actually holds the lock once
    the merge step runs, and that cost must stay small when nobody is
    watching it happen. Default ``3``. Combined with the "at most one
    composite per tick, never a burst" rule ``_auto_revalidate_tick``
    enforces in code (not a config knob — there is nothing to tune), this
    is the per-tick ceiling the trust bar calls for, analogous to
    ``auto_drain``'s ``max_per_tick``.
    """

    auto_drain: bool = False
    max_per_tick: int = 0
    auto_reap_merged: bool = True
    sibling_overlap_aging_hours: float = 24.0
    auto_revalidate: bool = False
    auto_revalidate_max_batch: int = 3


@dataclass
class PropagationConfig:
    """``propagation:`` — the #2583 min-releases-behind auto-roll gate.

    ``min_releases_behind`` holds `coord release propagate` and `coord
    release nightly-window` as a REPORTED no-op (see each command's own
    ``--min-behind`` flag, which overrides this per-invocation) until the
    fleet has fallen at least this many releases behind PyPI's latest —
    counted the same way ``coord health``'s ``agent_version`` check counts
    it (:func:`coord.health.pypi.releases_behind`), never a second
    version-comparison path.

    Default **1**: any delta at all is enough, which is exactly today's
    behaviour — an absent ``propagation:`` block (or an explicit
    ``min_releases_behind: 1``) changes nothing. Raising it is opt-in, and
    deliberately not done by flipping this default: see
    ``docs/AGENT_OPERATIONS.md``'s "Auto-roll threshold gate" section for
    why the *current* fleet must take one manual roll onto a fixed
    propagation lane before this is ever set above 1 — the old, buggy lane
    is what is running until that happens, and raising the threshold first
    would aim it at the largest delta it has ever seen.
    """

    min_releases_behind: int = 1


@dataclass
class ReleaseGateRepoConfig:
    """One entry under ``release_gate.<repo_name>`` in coordinator.yml
    (#3488): this repo has opted into the cross-platform release gate.

    ``lanes`` names the Tier-2 smoke lanes (acceptance-driver kinds, e.g.
    ``tui-pty``/``win-native``/``mac-native``/``gtk-native`` —
    :data:`coord.acceptance_drivers.SUPPORTED_KINDS` is the source of truth
    for which actually exist) that must each show a PASSING result at the
    release SHA before a release is cuttable. ``bugbash_required`` (from the
    YAML's ``bugbash: required|off``) additionally requires the most recent
    ``coord bugbash`` run reachable from that SHA to have ended with zero
    new findings.

    ``nightly_artifacts``/``nightly_required`` (#3652, from the YAML's
    ``nightly: required|off`` plus ``nightly_artifacts: [...]``) additionally
    requires the most recent **real-platform** nightly smoke run
    (:mod:`coord.nightly_smoke` — a built-or-downloaded real artifact run on
    real capable hardware, distinct from the synthetic Tier-2 lanes above)
    to show a PASSING result AT THE RELEASE SHA for every named shipped
    artifact. Same #2096 discipline as ``lanes``: see
    :func:`coord.release_gate._nightly_artifact_step`.

    Nothing here runs the lanes, the bugbash loop, or the nightly runner
    itself — this is only the declaration the gate evaluates against
    observed results (see :mod:`coord.release_gate`). An empty ``lanes``
    list is rejected at parse time (see :func:`_parse_release_gate`) UNLESS
    ``bugbash_required`` or ``nightly_required`` is set — a repo that opts
    in with no lanes and no bugbash/nightly requirement has declared a gate
    that can never observe anything to fail on, which is exactly the "gate
    that cannot fail" trap (#2096); a lanes-less gate that still requires
    bugbash and/or nightly can fail on those, so that combination is
    allowed.
    """

    lanes: list[str] = field(default_factory=list)
    bugbash_required: bool = False
    nightly_required: bool = False
    nightly_artifacts: list[str] = field(default_factory=list)


@dataclass
class ReleaseGateConfig:
    """``release_gate:`` — repo name -> :class:`ReleaseGateRepoConfig`
    (#3488). Same per-repo-name-keyed-mapping shape as
    :class:`AcceptanceConfig`'s ``drivers`` (#944): opt-in, one entry per
    repo that wants the gate, nothing at all for every other repo. Absent
    entirely -> no repo has a release gate, and ``coord release gate``
    refuses to run for an unlisted repo rather than silently reporting a
    vacuous pass.
    """

    repos: dict[str, ReleaseGateRepoConfig] = field(default_factory=dict)

    def for_repo(self, name: str) -> ReleaseGateRepoConfig | None:
        return self.repos.get(name)


@dataclass
class MilestoneConfig:
    """Milestone-driven-workflow configuration (#767 / #769 Phase 1).

    ``auto_dispatch`` enables the daemon's tick loop to keep draining a
    milestone's declared work order after ``coord milestone dispatch``
    registers it: as issues reach a merged/terminal state, the newly-
    unblocked ready frontier is recomputed and dispatched automatically —
    no further human approval per issue, since the *declared* work order
    (the `## Work order` block) was the one-time approval unit.
    **Default-off** — with no ``milestone:`` block in ``coordinator.yml``
    the daemon never auto-dispatches and existing behaviour is unchanged;
    `coord milestone dispatch` still works as a one-shot manual drain.

    When enabled, :func:`coord.serve_app._milestone_drain_tick` runs on
    each daemon tick (after the reconcile step) for every milestone
    registered via a non-dry-run `coord milestone dispatch` call, and
    deregisters a milestone once its whole work order reaches a terminal
    state.

    Editing this wiring requires a **daemon restart** to take effect — the
    tick loop's closures are captured at ``coord serve`` startup time.
    """

    auto_dispatch: bool = False


@dataclass
class CiStoreConfig:
    """Backend selection for CI check visibility (#240).

    ``type`` is one of ``github`` (shell out to ``gh pr checks``),
    ``gitlab`` (#1897: GitLab Pipelines API via ``httpx``), or ``none``
    (always-empty :class:`coord.ci_store.NoOpCi`).  When the block is absent
    we default to ``github`` since it's a no-op upgrade for users who
    already have ``gh`` configured.  Future backends (Buildkite) add new
    ``type`` values without breaking existing configs.

    ``host``/``token_env`` are consumed only by ``type: gitlab`` — see
    :class:`coord.ci_gitlab.GitLabCi`. ``token_env`` names an environment
    variable holding a GitLab personal/project access token; the token
    itself is deliberately never accepted in this config (coordinator.yml
    is checked in / shared across machines, an env var is not).
    """

    type: str = "github"
    host: str = "gitlab.com"
    token_env: str = "GITLAB_TOKEN"


@dataclass
class StoreConfig:
    """``store:`` block (#827) — which database backend ``coord.db``/
    ``coord.dao`` open their connections against, via ``coord.sql``'s
    dialect-aware connection factory (``coord.sql.connect``).

    Absent block == ``backend: sqlite`` == today's behaviour, byte-for-byte:
    ``coord.db`` resolves its own on-disk path (``DB_PATH`` —
    ``~/.coord/coord.db`` by default, see ``coord/platform_paths.py``)
    completely independently of this config, so leaving this block out (or
    writing it with ``backend: sqlite`` explicitly) changes nothing about
    where an existing deployment's data lives or how it's opened.

    ``dsn`` is required, and only consulted, when ``backend: postgres`` — a
    libpq-style connection string (e.g.
    ``"postgresql://user:pass@host:5432/dbname"``) passed straight to
    ``psycopg`` (an optional dependency not declared anywhere in
    ``pyproject.toml`` — see ``coord/sql.py``'s ``row_factory_for`` — so a
    deployment that never sets ``backend: postgres`` never needs it
    installed).

    This is deliberately a **server-side-only** choice
    (``docs/STORE_SERVICE.md`` §4 — "Why a server-side feature flag is the
    wrong mechanism" carves out exactly this one exception): which storage
    engine is live is a deployment property, not something an individual
    client negotiates per request, so every machine pointed at the same
    ``coord serve`` daemon's database must set the same ``store:`` block (or
    none). ``coord doctor`` (#3084) cross-checks THIS machine's own
    resolved backend (:func:`coord.db.resolve_store_backend`) against the
    daemon's live ``GET /healthz`` ``store_backend`` when a ``board_service``
    is configured at all -- it does not (yet) sweep every OTHER machine in
    the fleet the way its per-machine ``/health`` loop does for
    capabilities, so a mismatch between two thin clients that never proxy
    through each other is still invisible (#829 territory).

    Setting this block chooses the connection target only — it says nothing
    about whether the schema has actually been migrated to Postgres (#828)
    or whether any machine in the fleet is pointed at one yet (#829).
    ``backend: postgres`` with no real server behind ``dsn`` just makes every
    DB open fail loudly at connect time, the same as a bad DSN always would;
    this block does not make Postgres "live" by itself.
    """

    backend: str = DIALECT_SQLITE
    dsn: str | None = None


@dataclass
class AuditConfig:
    """``audit:`` block (#1036/#1038/#3469) — the append-only ``audit_log``
    table's tunables.

    ``max_rows`` is a **tier-blind** retention cap, not a pruning sweep: when
    set above the default ``0`` (unlimited), :func:`coord.audit._maybe_trim`
    opportunistically deletes the oldest rows *by ``id``, across every tier*
    past that count after every insert. Plainly: capping ``max_rows`` on a
    busy ``operational``-tier writer (e.g. #1896's ``forge_availability``)
    can just as easily delete ``business``-tier history (dispatch / test /
    review / merge verdicts) to make room — it has no concept of tier at
    all. ``0`` means keep everything forever, still the default (retention
    policy was explicitly out of scope for the milestone that introduced
    this field). Use ``operational_retention_days`` below when the intent is
    "bound the operational tier without ever touching business rows" —
    that is the tier-aware knob #3469 added for exactly this gap.

    ``level`` (#1038) selects how much of the audit taxonomy is captured:
    ``"business"`` records only real board transitions (dispatch, verdicts,
    merge, ...); ``"operational"`` (the default) additionally records the
    daemon-tick's autonomic actions (passive reconcile, merge-queue
    enqueue/drain, conflict-fix dispatch, housekeeping sweeps) tagged
    ``tier="operational"``, ``actor="daemon"``.  Business-tier rows are
    always recorded regardless of ``level`` — this only gates the
    operational tier.

    ``operational_retention_days`` (#3469) is a time-window retention sweep
    scoped to ``tier="operational"`` rows only — :func:`coord.audit.
    sweep_operational_retention` deletes ``operational`` rows older than
    this many days and never touches a ``business`` row, no matter how old.
    Default ``0`` disables the sweep entirely (today's behaviour: keep
    everything). Wired into :func:`coord.housekeeping.sweep`'s low-cadence
    tick, same as every other retention sweep in this codebase.
    """

    max_rows: int = 0
    level: str = "operational"
    operational_retention_days: float = 0.0


@dataclass
class ForgeAvailabilityConfig:
    """``forge_availability:`` block (#3469) — retention tuning for the
    ``category="forge_availability"`` rows :mod:`coord.forge_availability`
    writes into ``audit_log`` (#1896/#2654/#2988).

    ``retention_days`` bounds how long a ``forge_availability`` row survives
    before :func:`coord.forge_availability._maybe_prune` deletes it. Default
    (30) is scoped to what ``coord diagnose --forge-availability`` actually
    reads by default (its own ``--window-days`` defaults to 30) rather than
    the historical hardcoded 90 — #3469 measured the 90-day steady state at
    ~9M rows / ~3GB for this one category alone. ``90`` remains the
    documented ceiling (:data:`coord.forge_availability.RETENTION_DAYS`):
    any configured value above it is silently clamped down to 90, never up
    — a config typo should not accidentally uncap the sweep.

    Note the ``0`` asymmetry against ``AuditConfig.operational_retention_days``
    above: there ``0`` means "sweep disabled, keep everything forever". Here
    ``0``/negative is rejected outright (must be a positive number) — there is
    no "never prune forge_availability" concept, since #1896/#2654/#2988 is
    exactly the unbounded-growth problem this knob exists to prevent, and
    disabling it by config would silently reopen that gap.
    """

    retention_days: float = 30.0


@dataclass
class ModelRates:
    """Per-1M-token USD rates for one canonical model (#1118 ``pricing:`` block).

    Consumed by :mod:`coord.usage_rollup`'s cost estimator for legs that have
    no captured ``cost_usd``. All four fields default to ``0.0`` so a
    partially-specified override (e.g. only ``input``) still produces a
    valid (if incomplete) rate rather than raising.
    """

    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_creation: float = 0.0


def _default_pricing() -> dict[str, ModelRates]:
    """Built-in per-1M-token rates for the four canonical model tiers.

    Official Anthropic list pricing at time of writing (Sonnet/Opus/Haiku/
    Fable input+output list price; cache_read = 0.1x input, cache_creation =
    1.25x input, the standard 5-minute-TTL cache economics) — pinned exactly
    by ``test_pricing_absent_defaults_to_builtin_rates`` in
    ``tests/test_config_pricing.py`` so it can't silently drift again. A
    ``pricing:`` block in coordinator.yml overrides or extends any of these.

    #1290: the Opus row previously carried ``15.00/75.00`` (Opus 3 / 4.0 /
    4.1 era pricing, mistakenly pinned as "verified" at #1118 review).
    Current Opus (4.6 through 4.8) list price is ``5.00/25.00`` — corrected
    here. Sonnet and Haiku were already correct.
    """
    return {
        "sonnet": ModelRates(input=3.00, output=15.00, cache_read=0.30, cache_creation=3.75),
        "opus": ModelRates(input=5.00, output=25.00, cache_read=0.50, cache_creation=6.25),
        "haiku": ModelRates(input=1.00, output=5.00, cache_read=0.10, cache_creation=1.25),
        "fable": ModelRates(input=10.00, output=50.00, cache_read=1.00, cache_creation=12.50),
    }


@dataclass
class PricingConfig:
    """``pricing:`` block (#1118) — per-1M-token USD rates, keyed by model.

    ``models`` maps a pricing key to its :class:`ModelRates`. The key shape
    is whatever :func:`coord.usage_rollup.normalize_model` resolves a leg's
    raw ``model`` field to, and there are exactly two cases (#1651):

    - One of the four built-in Anthropic tiers — ``"sonnet"``, ``"opus"``,
      ``"haiku"``, ``"fable"`` — which ``normalize_model`` also maps every
      versioned id of (e.g. ``"claude-sonnet-4-6"``) onto.
    - Any other model's **own route key, spelled exactly as the route that
      dispatches it identifies it** — e.g. the escalation ladder's (#55)
      OpenCode Zen ``provider/model`` strings, ``"opencode/glm-5.2"`` or
      ``"deepseek/deepseek-chat"`` (see ``ProviderDef.model`` /
      ``coord.config.model_plausible_for_provider_type``). There is
      deliberately only ONE spelling of a given non-Anthropic model across
      this config — the same string ``coordinator.yml``'s ``providers:`` /
      ``models.labels``/``escalation`` already uses to route to it — rather
      than a second "pricing alias" that could drift out of sync with the
      routing key.

    An absent ``pricing:`` block in coordinator.yml still yields the
    built-in Anthropic defaults via :func:`_default_pricing`; a
    non-Anthropic key is simply absent until an operator adds it. A model
    key with no entry here (e.g. ``"(unknown)"``, a genuinely unrecognized
    model string, or a real but un-configured route key) has no rate —
    :mod:`coord.usage_rollup` treats that as "no estimate possible" and
    flags the leg/group as unknown rather than silently reporting $0.
    """

    models: dict[str, ModelRates] = field(default_factory=_default_pricing)

    def rates_for(self, canonical_model: str) -> ModelRates | None:
        """Look up rates for a pricing key, or ``None`` if unpriced.

        *canonical_model* is whatever :func:`coord.usage_rollup.
        normalize_model` returned — a built-in Anthropic tier name, or a
        passed-through non-Anthropic route key (see the class docstring).
        """
        return self.models.get(canonical_model)


#: Open-but-finite vocabulary for ``reporting.cost_basis`` (#3471) — see
#: :class:`ReportingConfig` for what each value asserts.
COST_BASIS_CHOICES = ("api_equivalent", "billed")


@dataclass
class PublicReportingConfig:
    """``reporting.public:`` block (#3474) — the redaction policy for a
    report export meant to leave the fleet (``coord report export
    --public``, the dashboard's ``/reports`` "Share" button).

    A public export is for an audience that must never see a private repo's
    name, issue titles or numbers — someone evaluating the tool, or
    marketing material quoting "cost per merged issue". ``allowlist_repos``
    is the only field: the coord-local repo names (as declared under
    ``coordinator.yml``'s ``repos:``) that MAY be named verbatim in a public
    export. Every row about any other repo is redacted — aggregated into a
    single ``"private repo"`` row with no issue number, no title, and no
    repo name of its own (:func:`coord.reports.redact_report_for_public`).

    Default is empty, i.e. **redact everything** — the safe default for a
    config that predates this block, or one that simply never opted a repo
    in.
    """

    allowlist_repos: tuple[str, ...] = ()


@dataclass
class ReportingConfig:
    """``reporting:`` block (#3471) — what a cost-bearing report's dollar
    figure actually represents.

    Every cost-bearing report (``usage``, ``completed``, ``trend``,
    ``issue-cost``) sums ``cost_usd`` as captured off ``claude -p`` (or a
    token-count estimate priced by :class:`PricingConfig` when no
    ``cost_usd`` was captured at all). That figure is **always** an
    API-list-price equivalent — what the tokens would have cost if billed
    per call — which is NOT necessarily money actually billed: most of this
    fleet runs `claude -p` on a Max/Pro *subscription*, where no per-call
    invoice exists at all. ``cost_basis`` names which of those two things
    the number should be read as, and every cost-bearing report stamps it
    onto its cost ``ColumnMeta.basis`` (:mod:`coord.reports`) so a chart
    screenshotted out of context for external use still states its own
    basis rather than silently implying real billed spend.

    ``"api_equivalent"`` (the default) is the honest assumption for a
    subscription fleet: the number is a cost-equivalent, not an invoice
    line. ``"billed"`` asserts the fleet actually pays per-call API rates
    and the figure is real money charged — set it only when that is
    actually true; this config does no verification of its own; it only
    labels, on every report, what the operator asserts here.

    ``public`` (#3474) is the redaction policy for a report export that
    leaves the fleet entirely — see :class:`PublicReportingConfig`.
    """

    cost_basis: str = "api_equivalent"
    public: PublicReportingConfig = field(default_factory=PublicReportingConfig)


@dataclass
class ProviderDef:
    """Definition of a single named worker-command provider.

    Corresponds to one entry under ``providers.definitions`` in
    ``coordinator.yml``.  All fields except ``type`` are optional.

    Attributes:
        type: Provider backend type.  Currently supported values are
            ``"claude"`` (legacy ``claude -p`` stream-json worker, the
            default) and ``"claude-pty"`` (interactive ``claude`` spawned
            inside a PTY for subscription-billed runs — see #425).  The
            authoritative list of registered backends is built by
            :func:`coord.providers.build_provider`.
        binary: Override the worker binary path/name.  ``None`` means the
            provider uses its own default (``"claude"`` for the claude
            backend).
        model: Pin this provider to a specific model id or alias.  Used as
            the ``--model`` fallback in the provider's ``build_command``
            when neither an explicit per-call ``resolved_model`` nor
            ``AssignmentSpec.model`` is set. For definitions whose ``type``
            is **not** ``"claude"``/``"claude-pty"`` (e.g. ``"opencode"``),
            ``coord/dispatch.py``'s model resolution is provider-aware
            (#1706 review fix): when a dispatch has no explicit ``--model``
            and no label-routed model, and the effective provider's
            definition pins a ``model`` here, ``models.default`` is *not*
            applied and ``AssignmentSpec.model`` is left unset — so this
            field wins for the common "pin opencode to a model once" case.
            For definitions whose ``type`` IS ``claude``/``claude-pty``
            (regardless of what name they're registered under — see the
            ``fast-claude`` example in ``coordinator.example.yml``),
            ``models.default`` still always wins over this field when no
            explicit override is given, because ``AssignmentSpec.model``
            for those backends must go through ``models.resolve()``'s
            alias -> exact-id translation (``models.versions``), which a
            raw ``model`` value here would bypass.
        attach_url: Reserved for future attach-mode providers.
        env: Extra environment variables for the worker subprocess.
            Values may contain ``${VAR}`` placeholders which are expanded
            from :data:`os.environ` at parse time.
        extra_args: Additional command-line arguments appended to the
            worker argv.
    """

    type: str
    binary: str | None = None
    model: str | None = None
    attach_url: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    extra_args: list[str] = field(default_factory=list)


@dataclass
class ProvidersConfig:
    """Global provider registry.

    Parsed from the optional ``providers:`` block in ``coordinator.yml``.
    When the block is absent, ``default == "claude"`` and an implicit
    ``"claude"`` definition is present in ``definitions``.

    Attributes:
        default: The provider name used when no per-spec, per-label, or
            per-repo override is set.  Defaults to ``"claude"``.
        definitions: Named provider definitions keyed by provider name.
            An implicit ``"claude"`` entry is always materialised if absent.
        labels: Per-issue-label provider override (#1889), e.g.
            ``{"harness:opencode": "opencode"}`` — mirrors
            :attr:`ModelsConfig.labels`' shape and precedent, including its
            provenance reporting (:meth:`model_for_labels_with_reason`
            here becomes :meth:`provider_for_labels_with_reason`). Resolved
            via :func:`coord.providers.resolve_provider_name`'s
            ``issue_labels`` param, slotted into the precedence chain
            between *spec_provider* and *repo_provider* — see that
            function's docstring for the full chain. Values are validated
            against ``definitions`` at parse time in ``_parse_providers``
            (mirrors ``reviews.provider``, #1811): an unknown provider name
            here is a config-load error, not a dispatch-time surprise
            discovered at 2am. Every dispatch site gates this to
            ``type="work"`` proposals only, the same restriction
            ``models.labels`` uses (#1430) — plan/review/smoke dispatches
            must not inherit a harness-eval label meant for the eventual
            work dispatch.
    """

    default: str = "claude"
    definitions: dict[str, ProviderDef] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Always ensure the implicit "claude" definition exists so callers
        # can look it up by name without checking for its presence.
        if "claude" not in self.definitions:
            self.definitions["claude"] = ProviderDef(type="claude")

    def provider_for_labels(self, issue_labels: list[str]) -> str | None:
        """Resolve an issue's GitHub labels to a provider name via ``labels``.

        #1889: mirrors :meth:`ModelsConfig.model_for_labels` — see
        :meth:`provider_for_labels_with_reason` for the full precedence
        rule. Returns ``None`` (never *default* or *repo_provider*) when no
        configured label is present on the issue, or ``labels`` itself is
        empty. Callers are expected to fall back to *repo_provider*/
        ``default`` themselves (:func:`coord.providers.resolve_provider_name`
        does this).
        """
        return self.provider_for_labels_with_reason(issue_labels)[0]

    def provider_for_labels_with_reason(
        self, issue_labels: list[str]
    ) -> tuple[str | None, str | None, list[str]]:
        """Like :meth:`provider_for_labels`, but also returns the label that
        matched and any configured labels it shadowed.

        Returns ``(provider, matched_label, shadowed_labels)``, or
        ``(None, None, [])`` under the same conditions
        :meth:`provider_for_labels` returns ``None``.

        #1889: mirrors :meth:`ModelsConfig.model_for_labels_with_reason`
        (#1633)'s provenance shape, minus the ``tier:*`` grouping —
        ``providers.labels`` has no size-tier concept, so precedence among
        several configured labels present on the same issue (e.g. both
        ``harness:opencode`` and ``harness:claude``) is simply ``labels``'s
        own declaration order in ``coordinator.yml``, exactly like
        ``models.labels``' non-tier group. Ties are NOT broken by the
        issue's own label order (GitHub-controlled, not config-controlled)
        for the same reason #1633 fixed that for models: the same issue +
        config must always resolve to the same provider, regardless of
        what order GitHub reports the issue's labels in.
        """
        if not self.labels:
            return None, None, []
        present_in_config_order = [
            label for label in self.labels if label in issue_labels
        ]
        if not present_in_config_order:
            return None, None, []
        matched = present_in_config_order[0]
        shadowed = present_in_config_order[1:]
        return self.labels[matched], matched, shadowed


# #1711: provider-availability capability vocabulary.
#
# A machine advertises support for a given provider *backend type* the same
# way it advertises "rust"/"gtk"/"browser" — one more string in
# `machines[].capabilities`, e.g. `"provider:opencode"`. A dedicated
# `Machine.provider` field was considered and rejected: provider and machine
# are already orthogonal in this data model (a machine has no provider
# opinion of its own — `Repo.provider`/`providers.default` decide that), and
# "can this machine run backend X" is exactly the shape `smoke_tests.
# capability_rules` and `coord.prereqs` already solve for "rust"/"gtk"/
# "browser". Reusing that machinery (rather than inventing a parallel
# provider-routing concept) means `coord doctor`'s declared-vs-probed report
# and the `coordinator.yml` capability list both fall out for free.
#
# Keyed off `ProviderDef.type` (not the definition's arbitrary registered
# NAME) because type is what actually determines which binary a machine
# needs installed. An operator-named alias of a claude-backed provider (e.g.
# `fast-claude` in `coordinator.example.yml`, `type: claude`) never needs a
# capability declared — it still just runs the `claude` CLI. Only a
# genuinely different backend TYPE (today: `opencode`) needs one.
#
# `claude` and `claude-pty` are the IMPLICIT baseline: every machine is
# assumed to already have the `claude` CLI (this predates #1711, and
# probing for the `claude` binary itself is out of this issue's scope —
# see its non-goals), so neither needs a capability declared. This is what
# keeps every existing no-``providers:``-block deployment unaffected.
IMPLICIT_PROVIDER_TYPES: frozenset[str] = frozenset({"claude", "claude-pty"})


def provider_capability(provider_type: str) -> str:
    """The ``capabilities:`` string a machine advertises to declare it can
    run *provider_type* (#1711).

    ``provider_capability("opencode") == "provider:opencode"``. Single
    source of truth for the naming convention — every caller that declares,
    checks, or probes provider availability (`coord doctor`'s prereq
    manifest, `coord.providers.guard_provider_machine_capability`, `coord
    plan`'s proposal filter) calls this rather than hand-formatting the
    ``"provider:" + name`` string, so the convention can't drift between
    call sites.
    """
    return f"provider:{provider_type}"


def native_execution_capability(capability: str) -> str:
    """The ``capabilities:`` string a machine must ALSO declare, alongside
    *capability* itself, to certify it runs *capability*'s tests on a
    genuinely native host rather than merely building/cross-compiling for
    it (#3455).

    ``native_execution_capability("windows") == "windows-native"``. Same
    config-only-declaration shape as :func:`provider_capability` — a
    machine that lists ``windows`` in ``capabilities:`` can build for
    Windows (a WSL/Linux agent satisfies that today), but only one that
    ALSO lists ``windows-native`` has told the coordinator its Test-stage
    runs actually execute there. Single source of truth for the naming
    convention: `coord.smoke.unverified_native_capabilities` is the only
    caller, so the two can never disagree about the string (#2096, "one
    question, one answer").
    """
    return f"{capability}-native"


#: #4285: whole-word match for the issue-text signal `is_native_visible`
#: looks for — "native" or "gui" (covers a literal `--gui` flag mention
#: too, since `-` is a non-word character and `\b` sits right before the
#: `g`). Word-boundary matching keeps an unrelated word like "linguist"
#: from false-positiving on the "gui" substring.
_NATIVE_KEYWORD_RE = re.compile(r"\b(native|gui)\b", re.IGNORECASE)


def _mentions_native(issue_body: str, labels: Iterable[str]) -> bool:
    """Does *issue_body* or any of *labels* call out native/GUI work?"""
    if _NATIVE_KEYWORD_RE.search(issue_body or ""):
        return True
    return any(_NATIVE_KEYWORD_RE.search(label) for label in labels)


def is_native_visible(
    *,
    native_run_cmd: str | None,
    issue_body: str = "",
    labels: Iterable[str] = (),
    diff_paths: Iterable[str] = (),
    capability_rules: Sequence[SmokeRule] = (),
) -> bool:
    """Is this issue/diff native-visible (#4285)?

    Pure predicate, no dispatch and no posting — just the detection, so it
    can be unit-tested in isolation. True when EITHER:

    (a) *native_run_cmd* is set (`Repo.native_run_cmd` — this repo has a
        native UI mode at all, e.g. quadrapost's `node src/main.ts --gui`)
        AND the issue body or one of its labels mentions native/GUI work
        (`_mentions_native`) — the issue-TEXT signal, independent of any
        diff; or
    (b) *diff_paths* touches a path an existing `capability_rules` entry
        already routes to a native-UI capability
        (`coord.board_doctor_followthrough.KNOWN_BACKEND_CAPABILITIES`) —
        e.g. a rule `files=["src/macos/"], requires=["macos"]` plus a
        touched `src/macos/backend.rs` — the diff-SHAPE signal,
        independent of what the issue says. A rule may spell its
        capability with the short alias a plan leg uses (`requires=
        ["win"]`/`["mac"]`), so each matched capability is normalized
        with `normalize_capability` before the membership check — the
        same alias table `backend_capability_from_title` already reuses
        for the same reason, rather than a second copy of it.

    (b) reuses `coord.smoke.match_rules` rather than re-walking
    `capability_rules` with separate prefix-matching logic, so the two
    call sites can't silently disagree about which files a rule matches
    (#2096, "one question, one answer"). The import is deferred to call
    time: `coord.smoke` imports from this module at ITS top level, so
    importing it back from here at module-load time would be circular;
    by the time this function is actually called, both modules have
    already finished loading.
    """
    if native_run_cmd and _mentions_native(issue_body, labels):
        return True
    diff_paths = list(diff_paths)
    capability_rules = list(capability_rules)
    if not diff_paths or not capability_rules:
        return False

    from coord.board_doctor_followthrough import (  # noqa: PLC0415
        KNOWN_BACKEND_CAPABILITIES,
        normalize_capability,
    )
    from coord.smoke import match_rules  # noqa: PLC0415

    matched = match_rules(diff_paths, capability_rules)
    return any(
        normalize_capability(cap) in KNOWN_BACKEND_CAPABILITIES for cap in matched
    )


def parse_model_route(route: str, *, default_provider: str = "claude") -> tuple[str, str]:
    """Split a ``models.*`` route string into ``(provider_name, model_alias)``.

    A route is either a bare model alias — implicitly on *default_provider*
    (the ``claude``/``claude-pty`` namespace every pre-#1650 route lived
    in) — or a ``provider/model`` pair (e.g. ``"opencode/glm-5.2"``).
    Single source of truth for that ``"/"`` convention (#2096, "one
    question, one answer"): :func:`_validate_pinned_route`
    (``models.pinned``) and :func:`coord.usage_limits.select_reroute_route`
    (``models.escalation``, #1649) both ask "what provider does this route
    name" and must agree on the answer rather than re-deriving it with a
    second ``partition("/")`` that could silently drift from this one.

    Never raises: an empty *route* (not expected to reach here — both
    callers validate non-empty strings upstream) parses as
    ``(default_provider, "")``, same shape as any other no-``"/"`` input.
    """
    provider_name, sep, model = route.partition("/")
    if not sep:
        return default_provider, route
    return provider_name, model


def model_plausible_for_provider_type(model: str, provider_type: str) -> bool:
    """Namespace-shape sanity check: could *model* plausibly belong to
    *provider_type* (#1798)?

    A cheap, syntax-only heuristic — NOT a live catalog lookup (no network
    call, no per-provider model list to keep in sync). Every model
    identifier this coordinator actually resolves falls into one of two
    shapes, mirroring the two namespaces ``coord.dispatch.
    resolve_dispatch_model_alias`` already reasons about:

    * Claude aliases (``sonnet``, ``opus``, ``haiku``) and exact ids
      resolved via ``models.versions`` (``claude-sonnet-4-6``) — never
      contain a ``/``.
    * OpenCode Zen model strings are always ``provider/model``
      (``opencode/glm-5.2``, ``deepseek/deepseek-chat`` — see
      ``docs/OPENCODE_VERIFICATION.md``) — always contain a ``/``.

    That's enough signal to catch #1798's actual failure mode — a Claude
    alias handed to an opencode-type backend (or vice versa) — before a
    dispatch spends a worktree and a network round-trip discovering the
    backend rejects it mid-run. ``claude``/``claude-pty``
    (:data:`IMPLICIT_PROVIDER_TYPES`) require NO ``/``; every other
    (non-implicit) provider type requires one.
    """
    has_namespace = "/" in model
    if provider_type in IMPLICIT_PROVIDER_TYPES:
        return not has_namespace
    if provider_type == "antigravity":
        return not has_namespace and model.strip().lower() not in {
            "sonnet",
            "opus",
            "haiku",
            "fable",
        }
    return has_namespace


# #1628: default disk mount points the health engine probes.  "/" and "/home"
# are usually the two that matter (and were the two that mattered on
# 2026-07-30 — elitebook's /home hit 0 bytes free); "~/.coord" is separate
# because on some layouts the coordinator state dir is its own filesystem.
# Probing the same *device* twice is deduped at run time, so a machine with
# one big root filesystem still reports one line.
_DEFAULT_HEALTH_DISK_PATHS = ("/", "/home", "~/.coord")

# The systemd *user* units `spawned_coord` (#1834) introspects. Duplicated
# from `coord.health.checks.spawned_coord.DEFAULT_UNITS` rather than imported,
# same reason as AGENT_PORT in coord/commands/_common.py: config must not
# import the check registry (probes import config, not the other way round).
# tests/test_release_verify.py pins the two lists together.
_DEFAULT_SPAWNED_COORD_UNITS = (
    "coord-serve",
    "coord-agent",
    "coord-web",
    "coord-drive-queue",
    "coord-notify",
)


@dataclass
class HealthConfig:
    """Thresholds for the fleet-health check engine (#1628, ``coord health``).

    Every number here is a *default that would have caught the 2026-07-30
    incidents* — see ``tests/test_health_incident_regression.py``, which
    replays the recorded values against these defaults.  Loosening one is
    therefore a decision to stop catching a class of failure that has
    already happened once, not a tuning preference; the regression test is
    there to make that trade explicit rather than accidental.

    Disk thresholds are expressed as **percent free remaining** (headroom),
    not percent used, because headroom is the question the engine answers.
    """

    # Master switch.  False makes `coord health` report nothing rather than
    # being removed from the CLI — a disabled check must still be visible.
    enabled: bool = True
    # Check ids to skip, e.g. ["plan_usage"] on a machine with no OAuth login.
    disabled_checks: list[str] = field(default_factory=list)

    # ── disk free ─────────────────────────────────────────────────────────
    disk_paths: list[str] = field(
        default_factory=lambda: list(_DEFAULT_HEALTH_DISK_PATHS)
    )
    disk_warn_free_pct: float = 15.0
    disk_crit_free_pct: float = 7.0

    # ── cargo target/ total across known dirs ─────────────────────────────
    cargo_target_warn_gb: float = 40.0
    cargo_target_crit_gb: float = 60.0
    # Extra target dirs to total beyond the shared per-machine cache and each
    # known checkout's own target/.
    cargo_target_extra_dirs: list[str] = field(default_factory=list)
    # Walking a 78G target dir is not free.  The probe totals what it can in
    # this many seconds and reports a partial scan rather than blowing the
    # ~2s registry budget; a partial total is a *lower bound*, so a CRIT
    # derived from one is still trustworthy.
    cargo_scan_budget_secs: float = 1.5

    # ── stale worktrees under ~/.coord/worktrees ──────────────────────────
    # "Stale" here is deliberately DB-free (see the probe's docstring): a
    # worktree directory untouched for this long.  Counting live assignments
    # would need board state, which is H-3's job, not this child's.
    worktree_stale_hours: float = 48.0
    worktree_warn_count: int = 3
    worktree_crit_count: int = 10

    # ── stale .git/index.lock in a known checkout (#2206) ──────────────────
    # A few minutes is generous: real git index operations are sub-second,
    # so a lock this old is either a live operation on an enormous repo (rare
    # and worth a look anyway) or, far more often, a killed git process that
    # will never clean up after itself.  A lock younger than this is never
    # flagged regardless of holder; a lock held by a live process is never
    # flagged regardless of age.
    index_lock_stale_minutes: float = 10.0

    # ── agent install ─────────────────────────────────────────────────────
    # Absolute path to the agent venv's python.  None → autodetect
    # (~/.coord-venv/bin/python3, else the running interpreter).
    agent_venv_python: str | None = None
    agent_version_warn_behind: int = 1
    agent_version_crit_behind: int = 2
    # The *simple index*, not the JSON API: they flip independently in both
    # directions and only the simple index is what pip actually resolves
    # against, so a JSON-API answer can say "current" while pip disagrees.
    pypi_index_url: str = "https://pypi.org/simple"
    network_timeout_secs: float = 3.0

    # ── graphify graph freshness ──────────────────────────────────────────
    # A stale graph whose checkout has hooks disabled is CRIT regardless of
    # age: it structurally cannot self-heal, so time only makes it worse.
    graph_stale_warn_hours: float = 24.0
    graph_stale_crit_hours: float = 72.0

    # ── Max-plan usage windows (wraps coord.usage_limits) ─────────────────
    plan_usage_warn_pct: float = 85.0
    plan_usage_crit_pct: float = 95.0

    # ── fleet deploy lanes, daemon host only (#1630) ──────────────────────
    # These three name the two deploy lanes that live on the *daemon* host
    # rather than on an agent: the operator's CLI venv, and the locally-built
    # coord-tui binary.  All three follow `agent_venv_python`'s convention —
    # ``None`` means "use the documented default location", NOT "disable the
    # lane" — so the lanes are live on a stock install with no config at all,
    # and an operator only sets them when their layout differs.
    #
    # Absolute path to the operator CLI venv's python.  None →
    # ~/.coord-cli-venv/bin/python3 (what the install docs create).  This lane
    # exists because it was found three releases stale on 2026-07-29.
    cli_venv_python: str | None = None
    # Absolute path to the built coord-tui binary.  None → ~/.local/bin/coord-tui
    # (coord-tui's README: `cargo build && cp target/debug/coord-tui
    # ~/.local/bin/coord-tui`).
    tui_binary_path: str | None = None
    # Directory holding the coord-tui Rust sources the binary was built from
    # (#2899; before that split the crate lived at `tui/` inside THIS repo).
    # None → `<checkout>/src` for this machine's `coord-tui` checkout,
    # discovered the same way `coord_tui_checkout` is (see
    # `coord.health.checks.deploy_lane_facts.resolve_coord_tui_checkout`),
    # falling back to the pre-split `<checkout>/tui/src`.
    # Deliberately points at `src/`, not the crate root: rooting the mtime walk
    # above `target/` would sweep a multi-GB build dir on every refresh.
    tui_source_dir: str | None = None
    # Root of a local `coord-tui` checkout (#2899). None → discover it from
    # `repo_paths`/`ctx.checkouts` (a checkout named `coord-tui`, else one
    # carrying `src/app/data.rs`).  Same convention as the lanes above: None
    # means "discover it", never "disable the lane".
    coord_tui_checkout: str | None = None
    # Absolute path to the live `coord web --dist` bundle (#1834 lane 5).
    # None → ~/coord-web-dist — the symlink `deploy/coord-web-dist-build.timer`
    # atomically repoints at each new release (#1543).
    webapp_dist_path: str | None = None
    # Directory holding the `coord-web` sources the bundle was built from
    # (#2470; before epic #2002 split the webapp out into its own repo, this
    # was `coord/dashboard/webapp/` inside THIS repo).  None → `<checkout>/src`
    # for this machine's `coord-web` checkout, discovered the same way
    # `coord_web_checkout` is (see
    # `coord.health.checks.coord_web_ci_pin.resolve_coord_web_checkout`).
    # Same `src/`-not-root reasoning as `tui_source_dir`: rooting at the
    # webapp package root would sweep `node_modules`/`dist` were they not
    # already skipped by name.
    webapp_source_dir: str | None = None
    # Absolute path to the heartbeat coord-web-dist-build.sh writes on EVERY
    # invocation, whether or not there was anything to build (#2122). None →
    # ~/.coord-web-releases/.last-run-at — the sibling of $BLOCKED_SHA_FILE
    # in that same script. This is what lets `webapp_build_heartbeat`
    # distinguish "up to date" from "has not run since <time>": the timer
    # deliberately stopped logging its no-op tick to keep the journal quiet,
    # so this file is the only remaining proof of a live trigger.
    webapp_build_heartbeat_path: str | None = None
    # Age (minutes) past which a stale heartbeat is worth a look — 3x
    # coord-web-dist-build.timer's 10-minute cadence (#2122), so one or two
    # missed/overlapping ticks (flock contention, a slow npm build) never
    # trips this; a timer that is actually disabled or wedged does.
    webapp_build_heartbeat_warn_minutes: float = 30.0
    # Age (minutes) past which the timer has almost certainly stopped firing
    # altogether, not just missed a tick or two — 3 hours, ~18 missed fires
    # in a row at the 10-minute cadence.
    webapp_build_heartbeat_crit_minutes: float = 180.0
    # Root of a local `coord-web` checkout, whose CI workflow YAML names the
    # `coord` this fleet's frontend is proven against (#2006, epic #2002).
    # None → discover it from `repo_paths`/`ctx.checkouts` (a checkout named
    # `coord-web`, else one carrying `playwright.acceptance.config.ts` at its
    # root).  Same convention as the lanes above: None means "discover it",
    # never "disable the lane" — see
    # `coord.health.checks.coord_web_ci_pin` and docs/ADR_COORD_WEB_CI.md.
    coord_web_checkout: str | None = None

    # ── systemd unit-file drift (#1831) ────────────────────────────────────
    # `deploy/*.service`/`*.timer` is version-controlled and reviewed but
    # nothing installs it — a unit hand-copied at machine setup drifts
    # forever from what's checked in. These two follow the same convention
    # as the deploy-lane paths above: None means "use the documented default
    # location", not "disable the check".
    #
    # The reference directory — a FALLBACK only, since #1927. The check now
    # diffs against `coord/deploy/` inside the installed distribution (the
    # released artifact for the running version, which cannot drift with
    # this host); both this setting and the checkout scan below apply only
    # when the installed wheel ships no units of its own, and whatever they
    # point at is reported as an unverified working copy.
    # None -> `<checkout>/deploy` for the first configured local checkout
    # that has one (normally the code-coordinator checkout in repo_paths).
    deploy_dir: str | None = None
    # Where systemd user units actually live. None -> ~/.config/systemd/user.
    systemd_user_dir: str | None = None

    # ── what a running service actually spawns (#1834) ────────────────────
    # The systemd user units whose LIVE process environment `spawned_coord`
    # reads to predict which `coord` binary their subprocesses will get.
    # Unlike the path-ish options above, an EMPTY list here really does mean
    # "off" — the unit names are the check's entire subject, so there is no
    # documented default to fall back to once they are cleared.
    spawned_coord_units: list[str] = field(
        default_factory=lambda: list(_DEFAULT_SPAWNED_COORD_UNITS)
    )

    # ── PR churn — a branch whose PRs open and close in a loop (#3064) ─────
    # The #3063 incident opened and closed 102 PRs for a single branch over
    # ~10h while every other health signal (disk, unit drift, one transient
    # stalled-pipeline row) reported clean — every existing check is keyed to
    # a row *sitting still*, and a self-undoing loop never stalls. A normal
    # branch gets exactly one PR; a legitimately re-opened/rebased one a
    # handful at most, so any more than `pr_churn_crit_count` `merge_opened`
    # audit rows for one (repo, branch) inside a rolling
    # `pr_churn_window_hours` window is never legitimate.
    pr_churn_window_hours: float = 24.0
    pr_churn_crit_count: int = 3

    # ── off-box coordinator.yml drift (#3120, epic #3117 rung D1) ──────────
    # The daemon host's `~/.coord/coordinator.yml` is a symlink into a
    # private `coord-settings` checkout — the fleet's only off-box config
    # copy, and it only works as a backup if it's pushed. An unpushed commit
    # older than this is CRIT; any dirty tree or unpushed commit at all is
    # WARN regardless of age. See `coord.health.checks.config_drift`.
    config_drift_crit_hours: float = 24.0

    # ── sustained CPU pin, fleet scope (#3779) ─────────────────────────────
    # `psutil.cpu_percent` is normalized 0-100 **across all cores**, so 5
    # pinned cores on a 10-core box reads ~50%, not 100% — the motivating
    # incident for this check never crossed a "high" threshold like 85%,
    # it just sat at ~50% for hours. The discriminator that actually catches
    # it is the SUSTAINED window, not a high percent, so the default here is
    # moderate on purpose; raising it "to reduce noise" quietly re-opens the
    # gap this check exists to close. See `coord.health.checks.sustained_cpu`.
    sustained_cpu_percent: float = 50.0
    # Hours of history that must be covered — and found hot — before this
    # ever reaches CRIT.  `coord.machine_metrics.DEFAULT_MAX_SAMPLES` (1440)
    # holds 1439 *intervals*, so at the default 15s cadence the fullest
    # possible buffer spans `1439 * 15s` = ~5.996h.  This default sits
    # strictly below that representable maximum on purpose — at or above
    # 6.0h the CRIT branch is unreachable except via incidental poll-loop
    # slop, since the buffer can never actually cover a 6.0h window.  A
    # daemon that just started (not yet enough history) still reports
    # OK/UNKNOWN, never a false CRIT.
    sustained_cpu_window_hours: float = 5.5


@dataclass
class NotificationsConfig:
    """The phone-push channel (#1632, ``coord notifier``).

    Fires when the pipeline **has stopped, or is stalled, and will not
    advance without a human** — not when "something bad happened". The
    auto-loop already handles failed tests, request-changes reviews and
    mechanical merge conflicts; pushing those is the noise that trains an
    operator to mute the channel. In normal operation this fires
    approximately never.

    ``enabled`` defaults to **False**: a coordinator that starts pushing to
    a phone the moment it is upgraded, without anyone asking, is a worse
    failure than one that stays silent. Every deployment with no
    ``notifications:`` block behaves exactly as it did before.

    The whole subsystem is advisory and isolated — an unreachable ntfy
    server must not affect dispatch, routing, the board or any verdict.
    That is enforced in :mod:`coord.notifier.transport` and
    :mod:`coord.notifier.service`, not here, but it is the reason none of
    these settings are consulted by anything on the dispatch path.
    """

    # Master switch. False makes the tick a no-op; the CLI stays available
    # so `coord notifier status` can still explain why nothing is arriving.
    enabled: bool = False

    # ── transport ─────────────────────────────────────────────────────────
    # "ntfy" (self-hosted, over Tailscale) or "none" (predicate runs, the
    # ledger updates, nothing is delivered — useful for shaking out false
    # positives before pointing it at a phone).
    transport: str = "ntfy"
    # Server root, e.g. "http://dellserver:7440". Nothing leaves the
    # tailnet: event text carries repo names, issue titles and failure
    # detail, which is exactly why the server is self-hosted.
    ntfy_url: str | None = None
    ntfy_topic: str | None = None
    # Optional; a tailnet-only server often has nothing to authenticate.
    ntfy_token: str | None = None
    timeout_secs: float = 5.0

    # Origin of the `coord web` PWA, e.g. "http://dellserver:7434".
    # Notifications must be actionable from a phone, so every event that
    # names an issue links straight to that issue's pipeline view.
    web_base_url: str | None = None

    # ── quiet hours ───────────────────────────────────────────────────────
    # A DEFERRAL window, not a filter: events raised inside it are held,
    # coalesced, and delivered as one digest when it closes. Nothing is
    # discarded. No severity level pierces it — the only exception is a
    # drive the operator explicitly marked `--urgent`, which is a deadline
    # rather than a severity, and which expires with that drive.
    quiet_hours: QuietHours | None = None
    # How long a `coord drive --urgent` opt-out lasts. Scoped and expiring
    # so a forgotten flag cannot make every future night loud.
    urgent_ttl_hours: float = 12.0

    # ── baselines ─────────────────────────────────────────────────────────
    # Under this many completed legs a stratum has NO baseline and falls
    # back to a generous absolute ceiling, which the notification text says
    # out loud. Never fire off a population of one.
    min_samples: int = 5
    # Which percentile of the stratified population is "far too long".
    # p90 is the #1632 proposal; 2x median is the documented alternative,
    # reported alongside it by `coord notifier baselines` so the two can be
    # compared against real fleet data before either is committed to.
    percentile: float = 90.0
    # Silence threshold as a fraction of the stratum's median leg (clamped
    # in coord.notifier.baseline). A repo whose test suite takes 20 minutes
    # legitimately goes quiet; a fixed value would either spam that repo or
    # never fire on a fast one.
    silence_fraction: float = 0.5
    # How long a stall must survive `drive`'s nudge before the notifier
    # believes it. `drive` owns the definition of "stalled" (#1593) — this
    # only says how long to wait for the nudge to work.
    stall_grace_mins: float = 20.0
    # Cold-start ceilings, MINUTES, keyed by assignment type. Merged over
    # coord.notifier.baseline.DEFAULT_COLD_CEILINGS.
    cold_ceiling_mins: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class PortalProjectRepo:
    """One portal-project → coord-repo(s) mapping (ms-67 contract §2).

    ``project_id`` is the portal's own opaque identifier: coord never mints
    one and never validates its *shape*, only that it is non-empty and
    declared at most once. ``repos`` must each name a configured
    ``repos[].name`` — the same cross-reference posture
    :func:`_validate_dependencies` already applies to ``depends_on``.
    """

    project_id: str
    repos: list[str]


#: Every outbox row kind :mod:`coord.portal_sync` can enqueue. Duplicated
#: here as literals rather than imported from ``coord.portal_sync``'s
#: ``KIND_*`` constants: that module imports ``coord.portal_store`` which
#: imports ``coord.db``, and config must stay importable by everything.
#: ``tests/test_portal_config.py`` pins the two lists together so the copy
#: cannot silently drift.
PORTAL_OUTBOX_KINDS = (
    "status", "design_round", "question", "preview",
    # #2987: a relayed answer (#2986) pushed outbound for the client to
    # confirm/correct — see `coord.portal_sync.KIND_RELAYED_ANSWER`.
    "relayed_answer",
)

#: The draft gate's default policy (#2903, phase 1 of #2902): the two kinds
#: that carry **agent-authored prose to a customer** are held for an
#: operator; the two mechanical kinds are not.
#:
#: ``status`` and ``preview`` are deliberately ungated. A status is one of a
#: pinned vocabulary and a preview is a URL — neither is prose anybody would
#: read and rewrite, and gating them would produce a rubber-stamp queue of
#: "In progress" ×N that trains the operator to approve without reading,
#: which is the failure mode this gate exists to prevent (see epic #2902).
#: #2987: a relayed answer is prose an operator typed on the client's
#: behalf — "the most worth reading before it sends" (the issue's own
#: framing) — so it is gated like the other two prose kinds, not left
#: ungated like `status`/`preview`.
DEFAULT_PORTAL_APPROVAL: dict[str, bool] = {
    "status": False,
    "design_round": True,
    "question": True,
    "preview": False,
    "relayed_answer": True,
}


@dataclass
class PortalApprovalConfig:
    """Which outbox kinds land in ``draft`` instead of ``pending`` (#2903).

    An absent ``portal.approval`` block means :data:`DEFAULT_PORTAL_APPROVAL`
    exactly. A present block is **merged over** those defaults rather than
    replacing them, so ``approval: {question: false}`` still gates
    ``design_round`` — an operator relaxing one kind has not silently opened
    every other one.
    """

    kinds: dict[str, bool] = field(
        default_factory=lambda: dict(DEFAULT_PORTAL_APPROVAL)
    )

    def gates(self, kind: str) -> bool:
        """True when *kind* must be operator-approved before it can be sent.

        An unknown kind is **not** gated: a kind this build has never heard
        of cannot be one of the two prose kinds the gate is for, and failing
        closed on it would wedge a queue on an unrecognised row nobody can
        approve (there is no CLI verb for a kind that does not exist).
        """
        return bool(self.kinds.get(kind, False))


@dataclass
class PortalConfig:
    """The outbound client to coord-portal's sync bridge (#2179, ``docs/CUSTOMER_PORTAL.md``).

    Absent block == disabled == coord never talks to the portal — unchanged
    behaviour for every existing deployment, and the correct default until
    ``BRIDGE_CLIENT_ID``/``BRIDGE_CLIENT_SECRET`` actually exist in production
    (they do not, as of #2179: ``wrangler secret list`` on the portal has no
    entry for either).

    The portal is a third party from coord's perspective — a push failure
    must be retried and surfaced, never fatal to a merge or a dispatch.
    Nothing in :mod:`coord.portal_bridge` sits on the dispatch path; it is a
    client other code calls, not a check anything blocks on.
    """

    enabled: bool = False
    # e.g. "https://intake.heurontech.com". No default: a client pointed at
    # nothing by accident is worse than one that refuses to start.
    base_url: str | None = None
    # The Cloudflare Access service-token pair coord-portal's
    # ``isBridgeAuthorized`` requires as a matched, non-empty pair (half a
    # credential is not a credential, and it fails closed on exactly that).
    # Support ``${VAR}`` expansion (mirrors ``providers.definitions[*].env``)
    # so the real secret lives in the environment, never committed in
    # coordinator.yml.
    bridge_client_id: str | None = None
    bridge_client_secret: str | None = None
    timeout_secs: float = 10.0
    # Retries are for transient/5xx failures only — see
    # coord.portal_bridge.PortalBridgeClient. A 401 never retries: a bad
    # credential does not become a good one on attempt two.
    max_retries: int = 2
    # ms-67 contract §2: portal project ↔ coord repo(s). Absent == nothing
    # mapped == every lookup returns [], which the "Approved work items"
    # panel renders as its literal "— no mapping —" placeholder rather than
    # a blank cell. Mapping is *operator* knowledge (which repo a client's
    # project lands in), so it lives here and not in the portal's schema.
    project_repos: list[PortalProjectRepo] = field(default_factory=list)
    # #2903 — the draft gate. Absent block == DEFAULT_PORTAL_APPROVAL ==
    # design_round/question held for an operator, status/preview straight
    # through exactly as before.
    approval: PortalApprovalConfig = field(default_factory=PortalApprovalConfig)

    def repos_for_project(self, project_id: str) -> list[str]:
        """The coord repo name(s) *project_id* maps to — ``[]`` if unmapped.

        **Never raises.** An unmapped project is a valid, common state (a
        brand-new portal project the operator has not routed yet), not an
        error: the caller renders "no mapping", it does not fail. Returns a
        fresh list so a caller cannot mutate the parsed config.
        """
        wanted = (project_id or "").strip()
        if not wanted:
            return []
        for entry in self.project_repos:
            if entry.project_id == wanted:
                return list(entry.repos)
        return []


@dataclass
class Config:
    repos: list[Repo]
    machines: list[Machine]
    hooks: HooksConfig = field(default_factory=HooksConfig)
    reviews: ReviewsConfig = field(default_factory=ReviewsConfig)
    concurrency: ConcurrencyConfig = field(default_factory=ConcurrencyConfig)
    smoke_tests: SmokeTestsConfig = field(default_factory=SmokeTestsConfig)
    acceptance: AcceptanceConfig = field(default_factory=AcceptanceConfig)
    # #3674 — absent block == no repo has a gate configured == every repo's
    # dispatch_review call skips straight to the #3180 mechanical check,
    # today's behaviour untouched.
    prereview_gate: PrereviewGateConfig = field(default_factory=PrereviewGateConfig)
    # #3816 — absent block == no repo has opted in == every repo skips the
    # preflight decomposition guard entirely, today's behaviour untouched.
    preflight_guard: PreflightGuardConfig = field(default_factory=PreflightGuardConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    dispatch: DispatchConfig = field(default_factory=DispatchConfig)
    usage_gate: UsageGateConfig = field(default_factory=UsageGateConfig)
    # #4228 — absent block == disabled == every dispatch picks its mode
    # (single/workflow/tranche) and concurrency exactly as it does today,
    # with no pacing signal consulted anywhere.
    pacing: PacingConfig = field(default_factory=PacingConfig)
    # #2131 — absent block == no ceiling == today's behaviour.
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    ci_store: CiStoreConfig = field(default_factory=CiStoreConfig)
    # #827 — absent block == backend="sqlite" == today's behaviour untouched.
    store: StoreConfig = field(default_factory=StoreConfig)
    merge: MergeConfig = field(default_factory=MergeConfig)
    # #2583 — absent block == min_releases_behind=1 == today's behaviour
    # (any delta at all rolls, subject to quiescence/cordon as before).
    propagation: PropagationConfig = field(default_factory=PropagationConfig)
    # #3488 — absent block == no repo has a cross-platform release gate ==
    # today's behaviour (nothing stops a release from cutting).
    release_gate: ReleaseGateConfig = field(default_factory=ReleaseGateConfig)
    milestone: MilestoneConfig = field(default_factory=MilestoneConfig)
    providers: ProvidersConfig = field(default_factory=ProvidersConfig)
    audit: AuditConfig = field(default_factory=AuditConfig)
    forge_availability: ForgeAvailabilityConfig = field(
        default_factory=ForgeAvailabilityConfig
    )
    pricing: PricingConfig = field(default_factory=PricingConfig)
    # #3471 — absent block == cost_basis="api_equivalent" == today's honest
    # default for a subscription fleet (see ReportingConfig).
    reporting: ReportingConfig = field(default_factory=ReportingConfig)
    health: HealthConfig = field(default_factory=HealthConfig)
    # #1632 — absent block == disabled == today's behaviour (silence).
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    # #2179 — absent block == disabled == coord never talks to coord-portal.
    portal: PortalConfig = field(default_factory=PortalConfig)
    # #3771/#4357 — absent block == investigate=True fleet-wide, and every
    # repo's own board_doctor.investigate also defaults to True, so a repo
    # that says nothing participates in the investigate tier; it must set
    # the field to false to fall through to the alert tier instead.
    board_doctor: BoardDoctorConfig = field(default_factory=BoardDoctorConfig)
    # #3985 — absent block == auto_split.enabled=True fleet-wide (its own
    # switch, independent of preflight_guard.enabled).
    decomposition: DecompositionConfig = field(default_factory=DecompositionConfig)
    path: Path | None = None
    # #2783 — non-fatal parse-time warnings (e.g. an unrecognised repos[] key)
    # surfaced to an operator via `coord config` / `coord diagnose`. Never
    # gates loading — a warning is advisory, not a broken config.
    warnings: list[str] = field(default_factory=list)

    def repo(self, name: str) -> Repo | None:
        return next((r for r in self.repos if r.name == name), None)

    def preflight_guard_enabled(self, repo_name: str) -> bool:
        """Decide whether the preflight decomposition guard (#3816/#3817)
        may fire for *repo_name* — the one question/one answer combination
        of the fleet-wide kill switch and the per-repo opt-in, mirroring
        :func:`coord.board_doctor_policy._investigate_tier_enabled`'s shape
        for the same reason: a dispatch-time caller should never have to
        re-derive this from the two fields itself.

        Two gates, both must pass:

        1. :attr:`preflight_guard.enabled` — the fleet-wide switch
           (default ``True``, so the per-repo opt-in below is the only
           gate that matters until an operator explicitly disarms it).
        2. ``preflight_guard.<repo_name>.enabled`` — the per-repo opt-in
           (default ``False``): even with the fleet switch on, a repo
           that has not explicitly opted in dispatches every issue
           unchanged, today's behaviour before this guard existed.
        """
        if not self.preflight_guard.enabled:
            return False
        return self.preflight_guard.for_repo(repo_name).enabled

    def auto_split_enabled(self, repo_name: str) -> bool:
        """Whether :func:`coord.decomposition_chat.auto_split_needs_decomposition`
        may act on a needs-decomposition split for *repo_name* (#3985) —
        a switch of its own, deliberately independent of
        :meth:`preflight_guard_enabled`. The preflight guard decides
        whether an issue is worth a (paid) size-triage leg *before* Work;
        the auto-split only acts on a split a Work leg already proposed
        and the mechanical :func:`coord.preflight_size.verify_split_proposal`
        gate already passed — a repo can have either, both, or neither.

        :attr:`decomposition.auto_split.enabled` defaults ``True``
        fleet-wide; ``decomposition.auto_split.<repo_name>`` overrides it
        per repo when present, same "override wins, otherwise fall back
        to the fleet default" shape as every other per-repo knob in this
        file.
        """
        return self.decomposition.auto_split.for_repo(repo_name)


def _local_short_hostname() -> str:
    """The OS short hostname (split on '.', lowercased).

    Isolated so tests can patch ``coord.config._local_short_hostname``
    without monkey-patching the global ``socket`` module. This is the
    lowest-priority signal :func:`resolve_local_machine` consults — see
    its docstring.
    """
    return socket.gethostname().split(".")[0].lower()


def _tailscale_self_dns_name(*, timeout: float = 3.0) -> str | None:
    """This host's Tailscale DNS name via ``tailscale status --self --json``,
    or ``None`` when it can't be determined.

    ``Self.DNSName`` (falling back to ``Self.HostName``) is exactly what a
    machine's ``host:`` is set FROM in a Tailscale fleet (#3440) — e.g.
    ``macmini.tailf46ef8.ts.net``. Degrades quietly (never raises) when the
    ``tailscale`` binary is absent, the call times out, or the output isn't
    the JSON shape expected: this is an optional identity signal, one of
    several :func:`resolve_local_machine` tries, not a hard dependency.
    """
    try:
        result = subprocess.run(
            ["tailscale", "status", "--self", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or not result.stdout:
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    self_info = data.get("Self") if isinstance(data, dict) else None
    if not isinstance(self_info, dict):
        return None
    dns_name = self_info.get("DNSName") or self_info.get("HostName")
    if not isinstance(dns_name, str) or not dns_name:
        return None
    return dns_name.rstrip(".").lower()


# #3440: memo for :func:`_cached_tailscale_self_dns_name` — ``(monotonic
# deadline | None, answer)``. A ``None`` deadline means "never expires".
_TS_SELF_DNS_MEMO: tuple[float | None, str | None] | None = None

# How long a FAILED probe is remembered. Deliberately short and finite: see
# :func:`_cached_tailscale_self_dns_name`.
TS_SELF_DNS_NEGATIVE_TTL = 60.0


def reset_tailscale_self_dns_cache() -> None:
    """Forget the memoized Tailscale self-identity.

    Exported for tests (``tests/conftest.py`` resets it between tests, the
    same shape as ``reset_resource_route_support``): a module-level memo
    would otherwise leak one test's stubbed identity into the next.
    """
    global _TS_SELF_DNS_MEMO
    _TS_SELF_DNS_MEMO = None


def _cached_tailscale_self_dns_name(
    *, now: float | None = None,
) -> str | None:
    """:func:`_tailscale_self_dns_name`, memoized — the accessor
    :func:`resolve_local_machine` actually calls.

    Why memoize at all: ``resolve_local_machine`` is called on a timer by
    long-lived processes (``coord serve``'s reap ticks, every few seconds).
    On a host that matches no machine by hostname — precisely the #3440 host,
    and every thin client — the Tailscale tier is reached on EVERY call, so
    an unmemoized probe is a ``tailscale`` subprocess (up to a 3s timeout)
    every few seconds, forever.

    Why a SUCCESS is cached forever but a FAILURE is not (#2096): a host's
    Tailscale DNS name is a stable fact for the lifetime of a process, so
    re-probing after a successful answer buys nothing. A failed probe is
    *not* a fact about the host — it is a fact about the last 3 seconds
    (``tailscaled`` not up yet, the daemon started at boot before the network
    did). Caching that forever would turn a transient miss into a permanent,
    uncontradictable "this host is not in the fleet" verdict for a daemon
    that runs for days, which is the same class of bug as the one #3440 is
    fixing. So a negative answer is retried after
    ``TS_SELF_DNS_NEGATIVE_TTL`` seconds — bounded cost, self-healing.
    """
    global _TS_SELF_DNS_MEMO

    now = time_module.monotonic() if now is None else now
    memo = _TS_SELF_DNS_MEMO
    if memo is not None:
        expires_at, answer = memo
        if expires_at is None or now < expires_at:
            return answer

    answer = _tailscale_self_dns_name()
    _TS_SELF_DNS_MEMO = (
        None if answer else now + TS_SELF_DNS_NEGATIVE_TTL,
        answer,
    )
    return answer


def resolve_local_machine(
    config: "Config", *, env: "dict[str, str] | None" = None,
) -> "Machine | None":
    """The single answer to "which configured machine, if any, IS the host
    this process is running on?" (#3440).

    Every "is this local or remote" call site in the codebase must call
    this instead of keeping a private ``socket.gethostname()`` comparison —
    two independent implementations of the same question are a split-brain
    waiting to happen (see #2085). Tried in order, first match wins:

    1. Each machine's own ``local_hostnames:`` alias list (the operator's
       escape hatch) against the OS short hostname — for hosts whose OS
       hostname matches neither ``name`` nor ``host`` (macOS's default
       ``Johns-Mac-mini``, observed on macmini).
    2. The historical fallback: OS short hostname vs ``machine.name`` or
       the first label of ``machine.host``. Tried BEFORE the Tailscale
       probe below — deliberately: this comparison is pure and free, it
       resolves the overwhelming majority of fleet machines (whose OS
       hostname already agrees with `coordinator.yml`), and periodic
       callers (`coord serve`'s reap ticks) run it every few seconds —
       shelling out to `tailscale` that often, when a free comparison
       already answers the question, is both wasteful and, in one
       audited path, breaks a ToS no-unexpected-subprocess guardrail
       (`tests/test_reap_merged_sessions.py`).
    3. This host's Tailscale identity
       (:func:`_cached_tailscale_self_dns_name`) against ``machine.host``'s
       full DNS name, not just its first label — ``host:`` is set FROM the
       Tailscale DNS name in this fleet, so this is the tier that actually
       fixes #3440: it catches exactly the hosts step 2 cannot (an OS
       hostname with nothing to do with the fleet name). Only reached when
       steps 1–2 found nothing, AND memoized per process, so the subprocess
       cost is paid once by the hosts that actually need it rather than on
       every reap tick.
    4. ``$COORD_LOCAL_MACHINE`` (or *env*'s override) naming a machine by
       ``name`` exactly — the last-resort override for when none of the
       above can match at all.

    Returns ``None`` when nothing matches — callers must treat that as
    "this host isn't a recognized machine in coordinator.yml", never
    silently assume remote OR local.
    """
    local_hostname = _local_short_hostname()

    for machine in config.machines:
        # getattr, not a bare attribute read: some call sites pass
        # duck-typed test fixtures predating this field rather than a real
        # `coord.models.Machine` — treat "no attribute" the same as "empty
        # list" (this field's own documented default) rather than raising.
        aliases = {a.lower() for a in getattr(machine, "local_hostnames", None) or []}
        if local_hostname in aliases:
            return machine

    for machine in config.machines:
        if (
            machine.name.lower() == local_hostname
            or machine.host.split(".")[0].lower() == local_hostname
        ):
            return machine

    ts_dns = _cached_tailscale_self_dns_name()
    if ts_dns:
        for machine in config.machines:
            host = (machine.host or "").rstrip(".").lower()
            if host and host == ts_dns:
                return machine

    if env is None:
        env = os.environ
    override = env.get("COORD_LOCAL_MACHINE")
    if override:
        for machine in config.machines:
            if machine.name.lower() == override.lower():
                return machine

    return None


def load(path: str | Path | None = None) -> Config:
    """Load and validate a coordinator.yml file.

    When ``path`` is None the location is resolved via
    :func:`resolve_config_path` (``$COORD_CONFIG`` → ``~/.coord/coordinator.yml``
    → ``./coordinator.yml``), so the tool works on a machine without a repo
    checkout.
    """
    p = Path(path).expanduser() if path is not None else resolve_config_path()
    if not p.exists():
        raise ConfigError(
            f"Config file not found: {p}. Create it at {sys.modules[__name__].USER_CONFIG_PATH} "
            f"(recommended — works without a repo checkout), pass --config <path>, "
            f"or set $COORD_CONFIG."
        )

    try:
        raw = yaml.safe_load(p.read_text())
    except yaml.YAMLError as e:
        raise ConfigError(f"Invalid YAML in {p}: {e}") from e

    if raw is None:
        raise ConfigError(f"Config file is empty: {p}")

    return parse_mapping(raw, path=p)


def parse_mapping(raw: Any, *, path: Path | None = None) -> Config:
    """Validate an already-decoded coordinator.yml *mapping* into a :class:`Config`.

    :func:`load` is this plus "read the YAML off disk first". Split out (#1538)
    so callers that already hold the mapping — notably the ``coord web
    --fixture`` seeded-board server, whose fixture JSON may carry an inline
    ``config`` block — get the identical parsing/validation instead of a
    second, drifting hand-rolled Config builder.
    """
    if not isinstance(raw, dict):
        raise ConfigError(f"Top-level config must be a mapping, got {type(raw).__name__}")

    p = path
    repos, repo_warnings = _parse_repos(raw.get("repos"))
    machines = _parse_machines(raw.get("machines"), repos)
    _validate_dependencies(repos)
    hooks = _parse_hooks(raw.get("hooks"))
    # #1811: providers parsed before reviews so `reviews.provider` can be
    # validated against `providers.definitions` at parse time — mirrors how
    # `reviews.repo_overrides` validates against `repo_names` above.
    providers = _parse_providers(raw.get("providers"))
    reviews = _parse_reviews(
        raw.get("reviews"), {r.name for r in repos}, set(providers.definitions),
    )
    concurrency = _parse_concurrency(raw.get("concurrency"))
    smoke_tests = _parse_smoke_tests(raw.get("smoke_tests"))
    acceptance = _parse_acceptance(raw.get("acceptance"))
    prereview_gate = _parse_prereview_gate(raw.get("prereview_gate"))
    preflight_guard = _parse_preflight_guard(raw.get("preflight_guard"))
    decomposition = _parse_decomposition(raw.get("decomposition"))
    models = _parse_models(raw.get("models"), set(providers.definitions))
    pipeline = _parse_pipeline(raw.get("pipeline"))
    dispatch = _parse_dispatch(raw.get("dispatch"))
    usage_gate = _parse_usage_gate(raw.get("usage_gate"))
    pacing = _parse_pacing(raw.get("pacing"))
    budget = _parse_budget(raw.get("budget"))
    ci_store = _parse_ci_store(raw.get("ci_store"))
    store = _parse_store(raw.get("store"))
    merge = _parse_merge(raw.get("merge"))
    propagation = _parse_propagation(raw.get("propagation"))
    release_gate = _parse_release_gate(raw.get("release_gate"), {r.name for r in repos})
    milestone = _parse_milestone(raw.get("milestone"))
    audit = _parse_audit(raw.get("audit"))
    forge_availability = _parse_forge_availability(raw.get("forge_availability"))
    pricing = _parse_pricing(raw.get("pricing"))
    reporting = _parse_reporting(raw.get("reporting"))
    health = _parse_health(raw.get("health"))
    notifications = _parse_notifications(raw.get("notifications"))
    portal = _parse_portal(raw.get("portal"), {r.name for r in repos})
    board_doctor = _parse_board_doctor(raw.get("board_doctor"))

    return Config(
        repos=repos,
        machines=machines,
        hooks=hooks,
        reviews=reviews,
        concurrency=concurrency,
        smoke_tests=smoke_tests,
        acceptance=acceptance,
        prereview_gate=prereview_gate,
        preflight_guard=preflight_guard,
        decomposition=decomposition,
        models=models,
        pipeline=pipeline,
        dispatch=dispatch,
        usage_gate=usage_gate,
        pacing=pacing,
        budget=budget,
        ci_store=ci_store,
        store=store,
        merge=merge,
        propagation=propagation,
        release_gate=release_gate,
        milestone=milestone,
        providers=providers,
        audit=audit,
        forge_availability=forge_availability,
        pricing=pricing,
        reporting=reporting,
        health=health,
        notifications=notifications,
        portal=portal,
        board_doctor=board_doctor,
        path=p,
        warnings=repo_warnings,
    )


def _parse_board_doctor(raw: Any) -> BoardDoctorConfig:
    """Parse the top-level ``board_doctor:`` fleet-wide kill switch.

    Absent block == ``investigate=True`` == every repo's own
    ``board_doctor.investigate`` opt-in is the only gate that matters, i.e.
    today's behaviour before this fleet-wide switch existed. See
    :class:`BoardDoctorConfig` for the full rationale.
    """
    if raw is None:
        return BoardDoctorConfig()
    if not isinstance(raw, dict):
        raise ConfigError(f"board_doctor must be a mapping, got {type(raw).__name__}")

    cfg = BoardDoctorConfig()
    if "investigate" in raw:
        investigate = raw["investigate"]
        if not isinstance(investigate, bool):
            raise ConfigError("board_doctor.investigate must be a boolean")
        cfg.investigate = investigate
    if "finish" in raw:
        finish = raw["finish"]
        if not isinstance(finish, bool):
            raise ConfigError("board_doctor.finish must be a boolean")
        cfg.finish = finish
    if "stale_race" in raw:
        stale_race = raw["stale_race"]
        if not isinstance(stale_race, bool):
            raise ConfigError("board_doctor.stale_race must be a boolean")
        cfg.stale_race = stale_race
    if "followthrough" in raw:
        followthrough = raw["followthrough"]
        if not isinstance(followthrough, bool):
            raise ConfigError("board_doctor.followthrough must be a boolean")
        cfg.followthrough = followthrough
    if "followthrough_cap" in raw:
        cap = raw["followthrough_cap"]
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
            raise ConfigError("board_doctor.followthrough_cap must be a positive integer")
        cfg.followthrough_cap = cap
    if "no_progress_minutes" in raw:
        no_progress_minutes = raw["no_progress_minutes"]
        if (
            isinstance(no_progress_minutes, bool)
            or not isinstance(no_progress_minutes, int)
            or no_progress_minutes < 1
        ):
            raise ConfigError("board_doctor.no_progress_minutes must be a positive integer")
        cfg.no_progress_minutes = no_progress_minutes
    if "log_retention_days" in raw:
        log_retention_days = raw["log_retention_days"]
        if (
            isinstance(log_retention_days, bool)
            or not isinstance(log_retention_days, int)
            or log_retention_days < 1
        ):
            raise ConfigError("board_doctor.log_retention_days must be a positive integer")
        cfg.log_retention_days = log_retention_days
    if "backoff_initial_hours" in raw:
        backoff_initial_hours = raw["backoff_initial_hours"]
        if (
            isinstance(backoff_initial_hours, bool)
            or not isinstance(backoff_initial_hours, (int, float))
            or backoff_initial_hours <= 0
        ):
            raise ConfigError("board_doctor.backoff_initial_hours must be a positive number")
        cfg.backoff_initial_hours = float(backoff_initial_hours)
    if "backoff_cap_hours" in raw:
        backoff_cap_hours = raw["backoff_cap_hours"]
        if (
            isinstance(backoff_cap_hours, bool)
            or not isinstance(backoff_cap_hours, (int, float))
            or backoff_cap_hours <= 0
        ):
            raise ConfigError("board_doctor.backoff_cap_hours must be a positive number")
        cfg.backoff_cap_hours = float(backoff_cap_hours)
    if cfg.backoff_cap_hours < cfg.backoff_initial_hours:
        # Name which side is the untouched DEFAULT (#3889 review) — a config
        # that only sets `backoff_initial_hours` above the default cap would
        # otherwise read as if the cap it never wrote were the typo.
        cap_note = (
            "" if "backoff_cap_hours" in raw
            else f" (board_doctor.backoff_cap_hours was not set — defaults to {cfg.backoff_cap_hours})"
        )
        initial_note = (
            "" if "backoff_initial_hours" in raw
            else f" (board_doctor.backoff_initial_hours was not set — defaults to {cfg.backoff_initial_hours})"
        )
        raise ConfigError(
            "board_doctor.backoff_cap_hours must be >= "
            f"board_doctor.backoff_initial_hours{cap_note}{initial_note}"
        )
    if "fixit_leg_budget" in raw:
        fixit_leg_budget = raw["fixit_leg_budget"]
        if (
            isinstance(fixit_leg_budget, bool)
            or not isinstance(fixit_leg_budget, int)
            or fixit_leg_budget < 1
        ):
            raise ConfigError("board_doctor.fixit_leg_budget must be a positive integer")
        cfg.fixit_leg_budget = fixit_leg_budget
    if "outcome_grace_hours" in raw:
        outcome_grace_hours = raw["outcome_grace_hours"]
        if (
            isinstance(outcome_grace_hours, bool)
            or not isinstance(outcome_grace_hours, (int, float))
            or outcome_grace_hours <= 0
        ):
            raise ConfigError("board_doctor.outcome_grace_hours must be a positive number")
        cfg.outcome_grace_hours = float(outcome_grace_hours)
    if "auto_refile" in raw:
        auto_refile = raw["auto_refile"]
        if not isinstance(auto_refile, bool):
            raise ConfigError("board_doctor.auto_refile must be a boolean")
        cfg.auto_refile = auto_refile
    if "auto_split" in raw:
        auto_split = raw["auto_split"]
        if not isinstance(auto_split, bool):
            raise ConfigError("board_doctor.auto_split must be a boolean")
        cfg.auto_split = auto_split
    if "config_drift_autofix" in raw:
        config_drift_autofix = raw["config_drift_autofix"]
        if not isinstance(config_drift_autofix, bool):
            raise ConfigError("board_doctor.config_drift_autofix must be a boolean")
        cfg.config_drift_autofix = config_drift_autofix
    if "triage" in raw:
        triage = raw["triage"]
        if not isinstance(triage, bool):
            raise ConfigError("board_doctor.triage must be a boolean")
        cfg.triage = triage
    if "discover_relatedness_clusters" in raw:
        discover_relatedness_clusters = raw["discover_relatedness_clusters"]
        if not isinstance(discover_relatedness_clusters, bool):
            raise ConfigError(
                "board_doctor.discover_relatedness_clusters must be a boolean"
            )
        cfg.discover_relatedness_clusters = discover_relatedness_clusters
    if "auto_file" in raw:
        auto_file_raw = raw["auto_file"]
        if not isinstance(auto_file_raw, dict):
            raise ConfigError("board_doctor.auto_file must be a mapping")
        auto_file_cfg = BoardDoctorAutoFileConfig()
        if "enabled" in auto_file_raw:
            auto_file_enabled = auto_file_raw["enabled"]
            if not isinstance(auto_file_enabled, bool):
                raise ConfigError("board_doctor.auto_file.enabled must be a boolean")
            auto_file_cfg.enabled = auto_file_enabled
        if "max_per_day" in auto_file_raw:
            max_per_day = auto_file_raw["max_per_day"]
            if (
                isinstance(max_per_day, bool)
                or not isinstance(max_per_day, int)
                or max_per_day < 0
            ):
                raise ConfigError(
                    "board_doctor.auto_file.max_per_day must be a non-negative integer"
                )
            auto_file_cfg.max_per_day = max_per_day
        cfg.auto_file = auto_file_cfg
    return cfg


# #2783 — every key `_parse_repos` actually reads. Anything in a repos[] entry
# outside this set validates clean today (`entry.get(...)` silently returns
# None for a typo'd or dead key) but is read by no code in coord/ — see
# docs/ARCHITECTURE.md's `file_groups`/`exclusive_files` note for the
# motivating example. Kept as a warning, never an error: a forward-looking or
# hand-typed key is not a broken config, and every agent, the board daemon,
# and the drive-queue tick all load this same file.
_KNOWN_REPO_KEYS = frozenset(
    {
        "name",
        "github",
        "depends_on",
        "default_branch",
        "develop_branch",
        "build_command",
        "test_command",
        "ci_command",
        "run_cmd",
        "native_run_cmd",
        "worker_permissions",
        "housekeeping",
        "coordinator_only_files",
        "reference_repos",
        "release_dependencies",
        "new_issue_guidance",
        "artifact_paths",
        "ancillary_files",
        "integration_surfaces",
        "provider",
        "uat_preview",
        "uat_live_preview",
        "uat_checks",
        "requires",
        "max_parallel",
        "board_doctor",
        "precheck",
        "tranche",
        "ride_along",
        "worker_plugins",
    }
)

#: The `uat_checks:` (and each `uat_checks.issues[N]:` override) keys that
#: define an assertion set -- shared between the repo-wide block and every
#: per-issue override so both are parsed by the same function (#3198).
_UAT_CHECKS_BASE_KEYS = frozenset(
    {"expected_status", "headers_present", "headers_absent", "body_contains"}
)


def _parse_uat_header_assertion(raw: Any, ctx: str) -> HeaderAssertion:
    """Parse one `headers_present` entry: `"Name"` (present, any value) or
    `"Name: substring"` (present AND the value contains `substring`)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{ctx} must be a non-empty string")
    name, sep, contains = raw.partition(":")
    name = name.strip()
    if not name:
        raise ConfigError(f"{ctx}: header name must not be empty")
    contains = contains.strip() if sep else ""
    return HeaderAssertion(name=name, contains=contains or None)


def _parse_uat_checks_block(raw: Any, ctx: str) -> UatChecks:
    """Parse one assertion set -- either the repo-wide `uat_checks:` block
    or a single `uat_checks.issues[N]:` override (#3198). Both share the
    same four keys (`_UAT_CHECKS_BASE_KEYS`); the caller strips/validates
    the extra `exempt`/`issues` keys that only the repo-wide block allows.
    """
    if raw is None:
        return UatChecks()
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx} must be a mapping")

    expected_status = raw.get("expected_status")
    if expected_status is not None:
        if isinstance(expected_status, bool) or not isinstance(expected_status, int):
            raise ConfigError(f"{ctx}.expected_status must be an integer")
        if not (100 <= expected_status <= 599):
            raise ConfigError(
                f"{ctx}.expected_status must be a valid HTTP status code (100-599)"
            )

    headers_present_raw = raw.get("headers_present", []) or []
    if not isinstance(headers_present_raw, list):
        raise ConfigError(f"{ctx}.headers_present must be a list of strings")
    headers_present = tuple(
        _parse_uat_header_assertion(h, f"{ctx}.headers_present[{j}]")
        for j, h in enumerate(headers_present_raw)
    )

    headers_absent_raw = raw.get("headers_absent", []) or []
    if not isinstance(headers_absent_raw, list) or not all(
        isinstance(h, str) and h.strip() for h in headers_absent_raw
    ):
        raise ConfigError(f"{ctx}.headers_absent must be a list of non-empty strings")
    headers_absent = tuple(h.strip() for h in headers_absent_raw)

    body_contains_raw = raw.get("body_contains", []) or []
    if isinstance(body_contains_raw, str):
        body_contains_raw = [body_contains_raw]
    if not isinstance(body_contains_raw, list) or not all(
        isinstance(b, str) and b for b in body_contains_raw
    ):
        raise ConfigError(
            f"{ctx}.body_contains must be a string or a list of non-empty strings"
        )
    body_contains = tuple(body_contains_raw)

    return UatChecks(
        expected_status=expected_status,
        headers_present=headers_present,
        headers_absent=headers_absent,
        body_contains=body_contains,
    )


def _parse_uat_checks(raw: Any, repo_index: int) -> UatCheckConfig | None:
    """Parse a repo's `uat_checks:` block (#3198) -- the declared-checks
    third path for the UAT gate, alongside `uat_preview`/`uat_live_preview`.

    `None` (key absent) means "no declared checks", the safe default: the
    UAT gate stays exactly as human as it was before this feature existed
    (`coord.uat_checks.UatCheckConfig.resolve_for_issue`'s contract). An
    explicit but empty `uat_checks: {}` is legal, if pointless on its own —
    kept legal so a repo can declare only `exempt`/`issues` with no
    repo-wide base assertion set.
    """
    if raw is None:
        return None
    ctx = f"repos[{repo_index}].uat_checks"
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx} must be a mapping")

    unknown_top = sorted(set(raw) - _UAT_CHECKS_BASE_KEYS - {"exempt", "issues"})
    if unknown_top:
        raise ConfigError(f"{ctx} has unrecognised key(s): {unknown_top!r}")

    base = _parse_uat_checks_block(
        {k: v for k, v in raw.items() if k in _UAT_CHECKS_BASE_KEYS}, ctx
    )

    # #1138-style: mirrors `tests/acceptance/ms-NN/manifest.yml`'s `exempt:`
    # list -- issues with no user-visible surface at all skip the UAT gate
    # entirely (see `coord.merge_queue.requires_uat`), not just the
    # auto-check attempt.
    exempt_raw = raw.get("exempt", []) or []
    if not isinstance(exempt_raw, list) or not all(
        isinstance(n, int) and not isinstance(n, bool) for n in exempt_raw
    ):
        raise ConfigError(f"{ctx}.exempt must be a list of issue numbers")
    exempt_issues = frozenset(exempt_raw)

    issues_raw = raw.get("issues", {}) or {}
    if not isinstance(issues_raw, dict):
        raise ConfigError(
            f"{ctx}.issues must be a mapping of issue number -> assertion set"
        )
    issue_checks: dict[int, UatChecks] = {}
    for key, value in issues_raw.items():
        try:
            issue_number = int(key)
        except (TypeError, ValueError):
            raise ConfigError(f"{ctx}.issues key {key!r} must be an issue number")
        if not isinstance(value, dict):
            raise ConfigError(f"{ctx}.issues[{issue_number}] must be a mapping")
        unknown = sorted(set(value) - _UAT_CHECKS_BASE_KEYS)
        if unknown:
            raise ConfigError(
                f"{ctx}.issues[{issue_number}] has unrecognised key(s) "
                f"{unknown!r} -- 'exempt'/'issues' cannot nest inside a "
                "per-issue override; use the top-level 'exempt' list instead"
            )
        issue_checks[issue_number] = _parse_uat_checks_block(
            value, f"{ctx}.issues[{issue_number}]"
        )

    return UatCheckConfig(checks=base, issue_checks=issue_checks, exempt_issues=exempt_issues)


def _parse_repos(raw: Any) -> tuple[list[Repo], list[str]]:
    if raw is None:
        raise ConfigError("Config must define 'repos'")
    if not isinstance(raw, list):
        raise ConfigError("'repos' must be a list")
    if not raw:
        raise ConfigError("'repos' must contain at least one repo")

    repos: list[Repo] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"repos[{i}] must be a mapping, got {type(entry).__name__}")
        name = entry.get("name")
        github = entry.get("github")
        if not name or not isinstance(name, str):
            raise ConfigError(f"repos[{i}].name is required (string)")
        if not github or not isinstance(github, str):
            raise ConfigError(f"repos[{i}].github is required (string, 'owner/repo')")
        if "/" not in github:
            raise ConfigError(
                f"repos[{i}].github must be 'owner/repo', got {github!r}"
            )
        if name in seen:
            raise ConfigError(f"duplicate repo name: {name!r}")
        seen.add(name)

        unknown_keys = sorted(set(entry) - _KNOWN_REPO_KEYS)
        for key in unknown_keys:
            warnings.append(
                f"repos[{i}] ({name!r}): unrecognised key {key!r} — not read by "
                "any code in coord/ (see docs/ARCHITECTURE.md); check for a typo "
                "or drop it"
            )

        depends_on = entry.get("depends_on", []) or []
        if not isinstance(depends_on, list) or not all(isinstance(d, str) for d in depends_on):
            raise ConfigError(f"repos[{i}].depends_on must be a list of repo names")

        default_branch = entry.get("default_branch", "main")
        if not isinstance(default_branch, str):
            raise ConfigError(f"repos[{i}].default_branch must be a string")

        # #934: develop_branch — opt-in to the develop + feature-branch-
        # per-milestone git model (docs/PIPELINE_V2.md "Git model"). Absent
        # (None) by default so existing repos are unaffected.
        develop_branch = entry.get("develop_branch")
        if develop_branch is not None and not isinstance(develop_branch, str):
            raise ConfigError(f"repos[{i}].develop_branch must be a string")

        build_command = entry.get("build_command")
        if build_command is not None and not isinstance(build_command, str):
            raise ConfigError(f"repos[{i}].build_command must be a string")
        test_command = entry.get("test_command")
        if test_command is not None and not isinstance(test_command, str):
            raise ConfigError(f"repos[{i}].test_command must be a string")
        # #2091: ci_command — the command this repo's CI actually runs.  The
        # Test stage prefers it over `test_command` so a green Test verdict
        # is CI-equivalent instead of "some subset of CI passed".
        ci_command = entry.get("ci_command")
        if ci_command is not None and not isinstance(ci_command, str):
            raise ConfigError(f"repos[{i}].ci_command must be a string")
        if isinstance(ci_command, str) and not ci_command.strip():
            raise ConfigError(
                f"repos[{i}].ci_command must be a non-empty string (omit the "
                "key entirely to fall back to test_command)"
            )
        # #296: run_cmd — optional shell command to launch the app for manual
        # smoke testing.  Surfaced in the TUI Test stage detail panel.
        run_cmd = entry.get("run_cmd")
        if run_cmd is not None and not isinstance(run_cmd, str):
            raise ConfigError(f"repos[{i}].run_cmd must be a string")

        # #4285: native_run_cmd — the command that launches this repo's app
        # in its native (non-headless) UI mode. See `Repo.native_run_cmd`.
        native_run_cmd = entry.get("native_run_cmd")
        if native_run_cmd is not None and not isinstance(native_run_cmd, str):
            raise ConfigError(f"repos[{i}].native_run_cmd must be a string")

        # #4166: precheck — the repo's declared fast compliance set, run by
        # a work/fix leg before its final push.
        precheck = entry.get("precheck")
        if precheck is not None and not isinstance(precheck, str):
            raise ConfigError(f"repos[{i}].precheck must be a string")
        if isinstance(precheck, str) and not precheck.strip():
            raise ConfigError(
                f"repos[{i}].precheck must be a non-empty string (omit the "
                "key entirely to declare no precheck)"
            )

        worker_permissions = _parse_worker_permissions(entry.get("worker_permissions"), i)

        housekeeping = entry.get("housekeeping", []) or []
        if not isinstance(housekeeping, list) or not all(isinstance(h, str) for h in housekeeping):
            raise ConfigError(f"repos[{i}].housekeeping must be a list of strings")

        coordinator_only_files = entry.get("coordinator_only_files", []) or []
        if not isinstance(coordinator_only_files, list) or not all(isinstance(f, str) for f in coordinator_only_files):
            raise ConfigError(f"repos[{i}].coordinator_only_files must be a list of strings")

        # #268: reference_repos — sibling repos a worker may reference
        # for context but doesn't actually build against.
        reference_repos = entry.get("reference_repos", []) or []
        if not isinstance(reference_repos, list) or not all(isinstance(r, str) for r in reference_repos):
            raise ConfigError(f"repos[{i}].reference_repos must be a list of repo names")

        # #4346: release_dependencies — repos consumed only as a published
        # package release, so an `after=` edge into them is release-gated.
        release_dependencies = entry.get("release_dependencies", []) or []
        if not isinstance(release_dependencies, list) or not all(
            isinstance(r, str) for r in release_dependencies
        ):
            raise ConfigError(f"repos[{i}].release_dependencies must be a list of repo names")

        # #316: new_issue_guidance — inline markdown or repo-relative file path.
        new_issue_guidance = entry.get("new_issue_guidance")
        if new_issue_guidance is not None and not isinstance(new_issue_guidance, str):
            raise ConfigError(f"repos[{i}].new_issue_guidance must be a string")

        # #305: artifact_paths — glob patterns for build artifacts to stash.
        artifact_paths_raw = entry.get("artifact_paths", []) or []
        if not isinstance(artifact_paths_raw, list):
            raise ConfigError(f"repos[{i}].artifact_paths must be a list of strings")
        for j, p in enumerate(artifact_paths_raw):
            if not isinstance(p, str):
                raise ConfigError(
                    f"repos[{i}].artifact_paths[{j}] must be a string, "
                    f"got {type(p).__name__}"
                )
        artifact_paths: list[str] = list(artifact_paths_raw)

        # ancillary_files — filenames whose conflict resolution is always
        # mechanical (e.g. CHANGELOG.md, README.md), so a rebase delta
        # confined to them skips the scoped re-review.
        ancillary_files_raw = entry.get("ancillary_files", []) or []
        if not isinstance(ancillary_files_raw, list):
            raise ConfigError(f"repos[{i}].ancillary_files must be a list of strings")
        for j, p in enumerate(ancillary_files_raw):
            if not isinstance(p, str):
                raise ConfigError(
                    f"repos[{i}].ancillary_files[{j}] must be a string, "
                    f"got {type(p).__name__}"
                )
        ancillary_files: list[str] = list(ancillary_files_raw)

        # #4151: integration_surfaces — mechanically-derived files this
        # repo's CI regenerates from source, each with its own regen/check
        # command. See `IntegrationSurface`'s docstring for the shape; this
        # is parsing only — no sibling issue reads it yet.
        integration_surfaces = _parse_integration_surfaces(
            entry.get("integration_surfaces"), i
        )

        # #323: optional per-repo provider override.
        repo_provider = entry.get("provider")
        if repo_provider is not None and not isinstance(repo_provider, str):
            raise ConfigError(f"repos[{i}].provider must be a string")

        # #2687: uat_preview — per-PR preview URL template, and this repo's
        # opt-in into the pre-merge UAT gate (`coord.merge_queue.
        # requires_uat`). Absent (None) means "not opted in" regardless of
        # whether "uat" appears in `pipeline.default_gates` — see
        # `Repo.uat_preview`'s docstring.
        uat_preview = entry.get("uat_preview")
        if uat_preview is not None and not isinstance(uat_preview, str):
            raise ConfigError(f"repos[{i}].uat_preview must be a string")
        if isinstance(uat_preview, str) and not uat_preview.strip():
            raise ConfigError(
                f"repos[{i}].uat_preview must be a non-empty string (omit "
                "the key entirely to leave the UAT gate off for this repo)"
            )

        # #2948: uat_live_preview — the other half of the UAT gate's per-repo
        # opt-in, for a repo whose preview host has no templatable URL at all
        # (the common case — see `Repo.uat_live_preview`'s docstring). Either
        # this OR `uat_preview` alone is a full opt-in; a repo can also set
        # both (the `uat_preview` override then wins at evaluation time).
        uat_live_preview_raw = entry.get("uat_live_preview", False)
        if not isinstance(uat_live_preview_raw, bool):
            raise ConfigError(f"repos[{i}].uat_live_preview must be a boolean")

        # #3198: uat_checks — declared, machine-checkable UAT assertions,
        # the third way to satisfy the UAT gate. Independent of
        # uat_preview/uat_live_preview: a repo can declare checks without
        # either (they simply never get a preview URL to run against, so
        # the gate stays fully human), or set uat_preview/uat_live_preview
        # without checks (today's behaviour, unchanged).
        uat_checks = _parse_uat_checks(entry.get("uat_checks"), i)

        # #3351: requires — capabilities EVERY leg of this repo needs,
        # regardless of which files a diff touches. See `Repo.requires`'s
        # docstring for why this is a repo-scoped field rather than another
        # `smoke_tests.capability_rules` entry (that mechanism is keyed by
        # file-path prefix across the WHOLE fleet, not by repo, so it cannot
        # express "every leg of THIS repo" without risking over-matching
        # every other repo that happens to share a path prefix).
        requires = entry.get("requires", []) or []
        if not isinstance(requires, list) or not all(isinstance(r, str) for r in requires):
            raise ConfigError(f"repos[{i}].requires must be a list of strings")

        # #3423: max_parallel — THIS repo's own drive-queue concurrency
        # ceiling, overriding the fleet-wide `pipeline.max_parallel_per_repo`.
        # Absent (None) means "no opinion", i.e. exactly the pre-#3423
        # behaviour for that repo. See `Repo.max_parallel`'s docstring for
        # why this one override outranks an explicit CLI/systemd flag, and
        # `coord.drive_queue.resolve_repo_max_parallel` for the resolution.
        # `bool` is rejected explicitly: YAML's `max_parallel: true` parses
        # as a bool, which `isinstance(x, int)` would otherwise wave through
        # as 1 — a silently-wrong ceiling rather than a config error.
        repo_max_parallel = entry.get("max_parallel")
        if repo_max_parallel is not None:
            if isinstance(repo_max_parallel, bool) or not isinstance(repo_max_parallel, int):
                raise ConfigError(
                    f"repos[{i}].max_parallel must be an integer "
                    "(omit the key entirely to use pipeline.max_parallel_per_repo)"
                )
            if repo_max_parallel < 0:
                raise ConfigError(
                    f"repos[{i}].max_parallel must be 0 (no per-repo ceiling "
                    "for this repo) or more"
                )

        # #3771: board_doctor.investigate — this repo's opt-in to the
        # investigate tier. Absent/False means today's pre-#3771 behaviour
        # (a stuck row always falls through to the alert tier).
        board_doctor_cfg = _parse_board_doctor_repo_config(entry.get("board_doctor"), i)

        # #4129/#4199: tranche.enabled — this repo's opt-in to the native
        # tranche row kind. Absent/False means today's only decomposition
        # outcome (a serial chain of child issues) stays unchanged for this
        # repo — see `TrancheRepoConfig.enabled`'s docstring.
        tranche_cfg = _parse_tranche_repo_config(entry.get("tranche"), i)

        # #4243: ride_along — this repo's opt-in to bundling same-epic
        # siblings into one workflow-mode leg. Absent/False means today's
        # behaviour (every sibling dispatched as its own leg) stays
        # unchanged for this repo — see `RideAlongRepoConfig.enabled`'s
        # docstring.
        ride_along_cfg = _parse_ride_along_repo_config(entry.get("ride_along"), i)

        # #4531: worker_plugins — this repo's opt-in to let a headless leg
        # load the operator's own Claude Code plugins (incl. LSP plugins
        # like `rust-analyzer-lsp`, which start a per-worker language
        # server). Absent/False means every leg for this repo gets its
        # plugins suppressed — see `Repo.worker_plugins`'s docstring.
        worker_plugins_raw = entry.get("worker_plugins", False)
        if not isinstance(worker_plugins_raw, bool):
            raise ConfigError(f"repos[{i}].worker_plugins must be a boolean")

        repos.append(
            Repo(
                name=name,
                github=github,
                depends_on=depends_on,
                default_branch=default_branch,
                develop_branch=develop_branch,
                build_command=build_command,
                test_command=test_command,
                ci_command=ci_command,
                run_cmd=run_cmd,
                native_run_cmd=native_run_cmd,
                precheck=precheck,
                worker_permissions=worker_permissions,
                housekeeping=housekeeping,
                coordinator_only_files=coordinator_only_files,
                reference_repos=reference_repos,
                release_dependencies=release_dependencies,
                new_issue_guidance=new_issue_guidance,
                artifact_paths=artifact_paths,
                ancillary_files=ancillary_files,
                integration_surfaces=integration_surfaces,
                provider=repo_provider,
                uat_preview=uat_preview,
                uat_live_preview=uat_live_preview_raw,
                uat_checks=uat_checks,
                requires=list(requires),
                max_parallel=repo_max_parallel,
                board_doctor=board_doctor_cfg,
                tranche=tranche_cfg,
                ride_along=ride_along_cfg,
                worker_plugins=worker_plugins_raw,
            )
        )
    return repos, warnings


def _parse_worker_permissions(raw: Any, repo_index: int) -> WorkerPermissionsConfig:
    """Parse the ``worker_permissions`` block for a single repo.

    When *raw* is ``None`` (key absent from YAML), the default deny-list is
    applied — safety by default.  An explicit ``deny: []`` clears restrictions.
    """
    if raw is None:
        return WorkerPermissionsConfig(deny=list(DEFAULT_DENY_COMMANDS))

    if not isinstance(raw, dict):
        raise ConfigError(
            f"repos[{repo_index}].worker_permissions must be a mapping"
        )

    allow = raw.get("allow", []) or []
    if not isinstance(allow, list) or not all(isinstance(a, str) for a in allow):
        raise ConfigError(
            f"repos[{repo_index}].worker_permissions.allow must be a list of strings"
        )

    deny = raw.get("deny", []) or []
    if not isinstance(deny, list) or not all(isinstance(d, str) for d in deny):
        raise ConfigError(
            f"repos[{repo_index}].worker_permissions.deny must be a list of strings"
        )

    return WorkerPermissionsConfig(allow=allow, deny=deny)


def _parse_integration_surfaces(raw: Any, repo_index: int) -> list[IntegrationSurface]:
    """Parse the ``integration_surfaces`` list for a single repo (#4151).

    ``raw`` is absent/``None`` by default, meaning this repo declares no
    surfaces -- every call site that will eventually read this list treats
    an empty list identically to "not configured". Each entry is a mapping
    with a required non-empty ``paths`` list and required non-empty
    ``regen``/``check`` command strings; validated the same way
    ``ancillary_files`` is, just with more fields per entry.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"repos[{repo_index}].integration_surfaces must be a list")

    surfaces: list[IntegrationSurface] = []
    for j, entry in enumerate(raw):
        ctx = f"repos[{repo_index}].integration_surfaces[{j}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{ctx} must be a mapping")

        unknown = sorted(set(entry) - {"paths", "regen", "check"})
        if unknown:
            raise ConfigError(f"{ctx} has unknown key(s): {', '.join(unknown)}")

        paths_raw = entry.get("paths")
        if not isinstance(paths_raw, list) or not paths_raw:
            raise ConfigError(f"{ctx}.paths must be a non-empty list of strings")
        for k, p in enumerate(paths_raw):
            if not isinstance(p, str) or not p.strip():
                raise ConfigError(
                    f"{ctx}.paths[{k}] must be a non-empty string, "
                    f"got {type(p).__name__}"
                )

        regen = entry.get("regen")
        if not isinstance(regen, str) or not regen.strip():
            raise ConfigError(f"{ctx}.regen must be a non-empty string")

        check = entry.get("check")
        if not isinstance(check, str) or not check.strip():
            raise ConfigError(f"{ctx}.check must be a non-empty string")

        surfaces.append(
            IntegrationSurface(paths=list(paths_raw), regen=regen, check=check)
        )
    return surfaces


def _parse_board_doctor_repo_config(raw: Any, repo_index: int) -> BoardDoctorRepoConfig:
    """Parse the ``board_doctor`` block for a single repo.

    When *raw* is ``None`` (key absent from YAML), ``finish`` stays at its
    safety-by-default ``False``, while ``investigate``/``stale_race``/
    ``followthrough``/``auto_refile``/``auto_split``/
    ``config_drift_autofix``/``triage`` all stay at their
    participate-by-default ``True`` — see :class:`BoardDoctorRepoConfig`.
    """
    if raw is None:
        return BoardDoctorRepoConfig()

    if not isinstance(raw, dict):
        raise ConfigError(f"repos[{repo_index}].board_doctor must be a mapping")

    cfg = BoardDoctorRepoConfig()
    if "investigate" in raw:
        investigate = raw["investigate"]
        if not isinstance(investigate, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.investigate must be a boolean"
            )
        cfg.investigate = investigate
    if "finish" in raw:
        finish = raw["finish"]
        if not isinstance(finish, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.finish must be a boolean"
            )
        cfg.finish = finish
    if "stale_race" in raw:
        stale_race = raw["stale_race"]
        if not isinstance(stale_race, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.stale_race must be a boolean"
            )
        cfg.stale_race = stale_race
    if "followthrough" in raw:
        followthrough = raw["followthrough"]
        if not isinstance(followthrough, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.followthrough must be a boolean"
            )
        cfg.followthrough = followthrough
    if "followthrough_auto_queue" in raw:
        auto_queue = raw["followthrough_auto_queue"]
        if not isinstance(auto_queue, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.followthrough_auto_queue must be a boolean"
            )
        cfg.followthrough_auto_queue = auto_queue
    if "auto_refile" in raw:
        auto_refile = raw["auto_refile"]
        if not isinstance(auto_refile, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.auto_refile must be a boolean"
            )
        cfg.auto_refile = auto_refile
    if "auto_split" in raw:
        auto_split = raw["auto_split"]
        if not isinstance(auto_split, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.auto_split must be a boolean"
            )
        cfg.auto_split = auto_split
    if "config_drift_autofix" in raw:
        config_drift_autofix = raw["config_drift_autofix"]
        if not isinstance(config_drift_autofix, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.config_drift_autofix "
                "must be a boolean"
            )
        cfg.config_drift_autofix = config_drift_autofix
    if "mechanic" in raw:
        mechanic = raw["mechanic"]
        if not isinstance(mechanic, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.mechanic must be a boolean"
            )
        cfg.mechanic = mechanic
    if "triage" in raw:
        triage = raw["triage"]
        if not isinstance(triage, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.triage must be a boolean"
            )
        cfg.triage = triage
    if "mechanic_leg_cap" in raw:
        mechanic_leg_cap = raw["mechanic_leg_cap"]
        if (
            isinstance(mechanic_leg_cap, bool)
            or not isinstance(mechanic_leg_cap, int)
            or mechanic_leg_cap < 1
        ):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.mechanic_leg_cap must be "
                "a positive integer"
            )
        cfg.mechanic_leg_cap = mechanic_leg_cap
    if "auto_close_already_done" in raw:
        auto_close_already_done = raw["auto_close_already_done"]
        if not isinstance(auto_close_already_done, bool):
            raise ConfigError(
                f"repos[{repo_index}].board_doctor.auto_close_already_done "
                "must be a boolean"
            )
        cfg.auto_close_already_done = auto_close_already_done
    return cfg


def _parse_tranche_repo_config(raw: Any, repo_index: int) -> TrancheRepoConfig:
    """Parse the ``tranche`` block for a single repo (#4129/#4199, ``auto``
    added by #4226).

    When *raw* is ``None`` (key absent from YAML), both ``enabled`` and
    ``auto`` stay at their opt-in-required-default ``False`` — see
    :class:`TrancheRepoConfig`.
    """
    if raw is None:
        return TrancheRepoConfig()

    if not isinstance(raw, dict):
        raise ConfigError(f"repos[{repo_index}].tranche must be a mapping")

    unknown = sorted(set(raw) - {"enabled", "auto"})
    if unknown:
        raise ConfigError(
            f"repos[{repo_index}].tranche has unknown key(s): {', '.join(unknown)}"
        )

    cfg = TrancheRepoConfig()
    if "enabled" in raw:
        enabled = raw["enabled"]
        if not isinstance(enabled, bool):
            raise ConfigError(f"repos[{repo_index}].tranche.enabled must be a boolean")
        cfg.enabled = enabled
    if "auto" in raw:
        auto = raw["auto"]
        if not isinstance(auto, bool):
            raise ConfigError(f"repos[{repo_index}].tranche.auto must be a boolean")
        cfg.auto = auto
    return cfg


def _parse_ride_along_repo_config(raw: Any, repo_index: int) -> RideAlongRepoConfig:
    """Parse the ``ride_along`` block for a single repo (#4243).

    When *raw* is ``None`` (key absent from YAML), ``enabled`` stays at
    its opt-in-required-default ``False`` and ``max_members``/
    ``max_combined_score`` stay at :class:`RideAlongRepoConfig`'s own
    defaults.
    """
    if raw is None:
        return RideAlongRepoConfig()

    if not isinstance(raw, dict):
        raise ConfigError(f"repos[{repo_index}].ride_along must be a mapping")

    unknown = sorted(set(raw) - {"enabled", "max_members", "max_combined_score"})
    if unknown:
        raise ConfigError(
            f"repos[{repo_index}].ride_along has unknown key(s): {', '.join(unknown)}"
        )

    cfg = RideAlongRepoConfig()
    if "enabled" in raw:
        enabled = raw["enabled"]
        if not isinstance(enabled, bool):
            raise ConfigError(f"repos[{repo_index}].ride_along.enabled must be a boolean")
        cfg.enabled = enabled
    if "max_members" in raw:
        max_members = raw["max_members"]
        if isinstance(max_members, bool) or not isinstance(max_members, int):
            raise ConfigError(
                f"repos[{repo_index}].ride_along.max_members must be an integer"
            )
        if max_members < 1:
            raise ConfigError(
                f"repos[{repo_index}].ride_along.max_members must be 1 or more"
            )
        cfg.max_members = max_members
    if "max_combined_score" in raw:
        max_combined_score = raw["max_combined_score"]
        if isinstance(max_combined_score, bool) or not isinstance(
            max_combined_score, (int, float)
        ):
            raise ConfigError(
                f"repos[{repo_index}].ride_along.max_combined_score must be a number"
            )
        if max_combined_score <= 0:
            raise ConfigError(
                f"repos[{repo_index}].ride_along.max_combined_score must be more than 0"
            )
        cfg.max_combined_score = float(max_combined_score)
    return cfg


# #1862: 24h "HH:MM" — the only shape `quiet_hours.start`/`.end` accept.
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _parse_hhmm(raw: Any, *, field_path: str) -> time:
    if not isinstance(raw, str):
        raise ConfigError(
            f"{field_path} must be a 24h 'HH:MM' string, got {type(raw).__name__}"
        )
    m = _HHMM_RE.match(raw)
    if not m:
        raise ConfigError(f"{field_path} must be 24h 'HH:MM' (e.g. '23:00'), got {raw!r}")
    return time(int(m.group(1)), int(m.group(2)))


def parse_quiet_hours_window(
    start: Any, end: Any, tz: Any, *, prefix: str = "quiet_hours"
) -> QuietHours:
    """Validate a raw ``start``/``end``/``tz`` triple into a `QuietHours`.

    #2146: THE definition of "a valid quiet-hours window", shared by the
    YAML path (`_parse_quiet_hours_block` below, i.e.
    ``machines[i].quiet_hours`` and ``notifications.quiet_hours``) and by
    the operator-set store path (`coord.machine_pause.local_set_quiet_hours`,
    written by `coord quiet-hours` / the daemon's `/pause` endpoint).

    The two sources must never diverge on what they accept: a window a
    `coord quiet-hours` call takes but `coordinator.yml` rejects (or vice
    versa) would make `--print-yaml`'s promotion path — the whole point of
    which is "make this temporary window permanent" — emit a block that
    fails to load. One validator, one answer.

    Raises `ConfigError` (with *prefix* naming the offending field) on
    anything invalid; the daemon endpoint relays that message verbatim in
    its 400 so an operator sees the real reason, not "bad request".
    """
    parsed_start = _parse_hhmm(start, field_path=f"{prefix}.start")
    parsed_end = _parse_hhmm(end, field_path=f"{prefix}.end")

    if not tz or not isinstance(tz, str):
        raise ConfigError(
            f"{prefix}.tz is required (IANA zone name, e.g. 'America/Chicago') — "
            "quiet hours never default to the daemon's own UTC clock, since that "
            "would silently fire at the wrong local hour"
        )
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:
        raise ConfigError(f"{prefix}.tz {tz!r} is not a known IANA zone name: {e}") from e

    if parsed_start == parsed_end:
        raise ConfigError(
            f"{prefix}: start and end must differ ('always quiet' is ambiguous — "
            "use `coord pause` to take a machine out of rotation indefinitely instead)"
        )

    return QuietHours(start=parsed_start, end=parsed_end, tz=tz)


def _parse_quiet_hours_block(raw: Any, *, prefix: str) -> QuietHours | None:
    """Parse a ``{start, end, tz}`` quiet-hours mapping. ``None`` → ``None``.

    Shared by ``machines[i].quiet_hours`` (#1862, a *dispatch* window) and
    ``notifications.quiet_hours`` (#1632, a *deferral* window). The two
    windows mean different things, but "what a quiet-hours block looks
    like and which of its fields are mandatory" must not fork — a second,
    independently-drifting parser is how a fleet ends up with two clocks
    that disagree.

    ``tz`` is REQUIRED and validated against the IANA database: `coord
    serve` runs on UTC, so a naive time-of-day compared against the
    daemon's own clock would silently fire hours off from what a non-UTC
    operator wrote — a quiet-hours feature that activates early is worse
    than none, because it silently pulls the machine out of the fleet
    during the working day. Fail loudly here rather than default quietly.

    #2146: the field-level rules themselves now live in
    `parse_quiet_hours_window` above, so the operator-set store validates
    identically to this YAML path.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"{prefix} must be a mapping")

    return parse_quiet_hours_window(
        raw.get("start"), raw.get("end"), raw.get("tz"), prefix=prefix
    )


def _parse_quiet_hours(raw: Any, *, machine_index: int, machine_name: str) -> QuietHours | None:
    """Parse ``machines[i].quiet_hours`` (#1862) — see
    :func:`_parse_quiet_hours_block` for the shape and the ``tz`` rule."""
    return _parse_quiet_hours_block(
        raw, prefix=f"machines[{machine_index}] ({machine_name!r}).quiet_hours"
    )


# #2915: appended to both "unknown repo" refusals in `_parse_machines`.
#
# Onboarding dell64 on 2026-08-28, a `repo_paths` KEY named the checkout's
# DIRECTORY (`claude-coordinator`) instead of the fleet's REPO NAME
# (`code-coordinator`). The two differ by design here — see the #2104 note in
# coordinator.example.yml — so the mistake is easy and the blast radius is
# total: this raise aborts the whole load, which takes `coordinator.yml` down
# for EVERY machine, not just the one with the typo. The old message named the
# bad key and stopped there, leaving an operator to work out that keys and
# values are drawn from different vocabularies. `coord machine add` now
# validates this before writing; this hint is for every config edited by hand.
_REPO_NAME_HINT = (
    "In `repo_paths`, the KEY is the repo NAME from this file's own `repos:` "
    "block and the VALUE is the on-disk path — they routinely differ (a repo "
    "renamed on GitHub keeps its old checkout directory). Note this error "
    "aborts the ENTIRE config load, so it takes every machine down, not just "
    "this one. `coord machine add` validates repo names before writing; "
    "`coord machine doctor <name>` checks the rest."
)


def _parse_machines(raw: Any, repos: list[Repo]) -> list[Machine]:
    if raw is None:
        raise ConfigError("Config must define 'machines'")
    if not isinstance(raw, list):
        raise ConfigError("'machines' must be a list")
    if not raw:
        raise ConfigError("'machines' must contain at least one machine")

    repo_names = {r.name for r in repos}
    machines: list[Machine] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"machines[{i}] must be a mapping, got {type(entry).__name__}")
        name = entry.get("name")
        host = entry.get("host")
        if not name or not isinstance(name, str):
            raise ConfigError(f"machines[{i}].name is required (string)")
        if not host or not isinstance(host, str):
            raise ConfigError(f"machines[{i}].host is required (string, tailscale hostname)")
        if name in seen:
            raise ConfigError(f"duplicate machine name: {name!r}")
        seen.add(name)

        capabilities = entry.get("capabilities", []) or []
        if not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities):
            raise ConfigError(f"machines[{i}].capabilities must be a list of strings")

        machine_repos = entry.get("repos", []) or []
        if not isinstance(machine_repos, list) or not all(isinstance(r, str) for r in machine_repos):
            raise ConfigError(f"machines[{i}].repos must be a list of repo names")

        unknown = [r for r in machine_repos if r not in repo_names]
        if unknown:
            raise ConfigError(
                f"machines[{i}] ({name!r}) references unknown repos: {unknown} "
                f"— configured repos are {sorted(repo_names)}. {_REPO_NAME_HINT}"
            )

        repo_paths = entry.get("repo_paths", {}) or {}
        if not isinstance(repo_paths, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in repo_paths.items()
        ):
            raise ConfigError(f"machines[{i}].repo_paths must be a mapping of repo name → local path")
        unknown_paths = [r for r in repo_paths if r not in repo_names]
        if unknown_paths:
            raise ConfigError(
                f"machines[{i}] ({name!r}) repo_paths references unknown repos: "
                f"{unknown_paths} — configured repos are {sorted(repo_names)}. "
                f"{_REPO_NAME_HINT}"
            )

        # #1417: optional per-machine capacity override. `None` (unset)
        # means "use concurrency.max_workers" — see Machine.max_workers.
        machine_max_workers = entry.get("max_workers")
        if machine_max_workers is not None:
            if isinstance(machine_max_workers, bool) or not isinstance(machine_max_workers, int):
                raise ConfigError(f"machines[{i}].max_workers must be an integer")
            if machine_max_workers < 1:
                raise ConfigError(f"machines[{i}].max_workers must be at least 1")

        quiet_hours = _parse_quiet_hours(
            entry.get("quiet_hours"), machine_index=i, machine_name=name,
        )

        # #3440: optional alias list of OS short hostnames that should be
        # treated as "this machine" by `resolve_local_machine` — the
        # operator's escape hatch for hosts whose OS hostname (e.g. macOS's
        # `Johns-Mac-mini` default) matches neither `name` nor `host`.
        local_hostnames = entry.get("local_hostnames", []) or []
        if not isinstance(local_hostnames, list) or not all(
            isinstance(h, str) for h in local_hostnames
        ):
            raise ConfigError(f"machines[{i}].local_hostnames must be a list of strings")

        # #3366: optional fact about which init system supervises this
        # host's `coord agent` — see `Machine.supervisor`'s docstring for
        # why it isn't inferred. Validated against the two names
        # `coord.restart_cmd` actually knows rather than left free-form,
        # so a typo (`launchD`, `Systemd`) fails config load loudly
        # instead of silently falling through to the systemd default the
        # same way an unset field does.
        machine_supervisor = entry.get("supervisor")
        if machine_supervisor is not None:
            if not isinstance(machine_supervisor, str) or machine_supervisor not in (
                "systemd", "launchd",
            ):
                raise ConfigError(
                    f"machines[{i}].supervisor must be 'systemd' or 'launchd', "
                    f"got {machine_supervisor!r}"
                )

        # #3340: optional per-machine floor for the `/health` reachability
        # probe timeout — see `Machine.health_timeout`'s docstring for why
        # this exists instead of just raising `network.DEFAULT_TIMEOUT`.
        machine_health_timeout = entry.get("health_timeout")
        if machine_health_timeout is not None:
            if isinstance(machine_health_timeout, bool) or not isinstance(
                machine_health_timeout, (int, float)
            ):
                raise ConfigError(f"machines[{i}].health_timeout must be a number (seconds)")
            if machine_health_timeout <= 0:
                raise ConfigError(f"machines[{i}].health_timeout must be greater than 0")
            machine_health_timeout = float(machine_health_timeout)

        machines.append(
            Machine(
                name=name,
                host=host,
                capabilities=capabilities,
                repos=machine_repos,
                repo_paths=repo_paths,
                max_workers=machine_max_workers,
                quiet_hours=quiet_hours,
                health_timeout=machine_health_timeout,
                supervisor=machine_supervisor,
                local_hostnames=local_hostnames,
            )
        )
    return machines


KNOWN_HOOKS = {"close_merged_issues", "summary_report"}


def _parse_hooks(raw: Any) -> HooksConfig:
    if raw is None:
        return HooksConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'hooks' must be a mapping")
    hooks = HooksConfig()
    for event_name in ("on_round_complete", "on_session_end"):
        entries = raw.get(event_name)
        if entries is None:
            continue
        if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
            raise ConfigError(f"hooks.{event_name} must be a list of hook names")
        unknown = [e for e in entries if e not in KNOWN_HOOKS]
        if unknown:
            raise ConfigError(
                f"hooks.{event_name} references unknown hooks: {unknown}. "
                f"Known: {sorted(KNOWN_HOOKS)}"
            )
        setattr(hooks, event_name, entries)
    return hooks


def _parse_reviews(
    raw: Any, repo_names: set[str], provider_names: set[str] | None = None,
) -> ReviewsConfig:
    if raw is None:
        return ReviewsConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'reviews' must be a mapping")

    cfg = ReviewsConfig()

    # #1811: reviews.provider — validated against providers.definitions the
    # same way reviews.repo_overrides is validated against repo_names below,
    # so an unknown name is a config error at parse time, not a silent
    # dispatch-time fallback.
    if "provider" in raw:
        value = raw["provider"]
        if not isinstance(value, str) or not value:
            raise ConfigError("reviews.provider must be a non-empty string")
        if provider_names is not None and value not in provider_names:
            raise ConfigError(
                f"reviews.provider references unknown provider: {value!r}"
            )
        cfg.provider = value

    for bool_field in (
        "enabled", "auto_dispatch", "require_approval", "allow_review_flood",
        "reuse_check",
    ):
        if bool_field in raw:
            value = raw[bool_field]
            if not isinstance(value, bool):
                raise ConfigError(f"reviews.{bool_field} must be a boolean")
            setattr(cfg, bool_field, value)

    for int_field in ("max_auto_dispatch_per_pass", "flood_threshold", "reaffirm_max_diff_lines"):
        if int_field in raw:
            value = raw[int_field]
            # bool is a subclass of int — reject it explicitly so a stray
            # `flood_threshold: true` doesn't silently become 1.
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ConfigError(f"reviews.{int_field} must be a non-negative integer")
            setattr(cfg, int_field, value)

    if "reviewer_prompt" in raw:
        value = raw["reviewer_prompt"]
        if not isinstance(value, str):
            raise ConfigError("reviews.reviewer_prompt must be a string")
        cfg.reviewer_prompt = value

    checklist = raw.get("checklist", []) or []
    if not isinstance(checklist, list) or not all(isinstance(c, str) for c in checklist):
        raise ConfigError("reviews.checklist must be a list of strings")
    cfg.checklist = checklist

    overrides = raw.get("repo_overrides", {}) or {}
    if not isinstance(overrides, dict):
        raise ConfigError("reviews.repo_overrides must be a mapping of repo → list of strings")
    for repo_name, items in overrides.items():
        if not isinstance(repo_name, str):
            raise ConfigError("reviews.repo_overrides keys must be repo names")
        if repo_name not in repo_names:
            raise ConfigError(
                f"reviews.repo_overrides references unknown repo: {repo_name!r}"
            )
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            raise ConfigError(
                f"reviews.repo_overrides[{repo_name}] must be a list of strings"
            )
    cfg.repo_overrides = overrides

    # #3489: require_shared_scenario — opt-in per repo, keyed by repo name.
    # Value is either `true` (shorthand for DEFAULT_SHARED_SCENARIO_DIR) or
    # an explicit non-empty string naming the repo-relative scenario
    # directory. A repo absent from this mapping is NOT opted in.
    shared_scenario_raw = raw.get("require_shared_scenario", {}) or {}
    if not isinstance(shared_scenario_raw, dict):
        raise ConfigError(
            "reviews.require_shared_scenario must be a mapping of repo → "
            "scenario dir (string) or true"
        )
    shared_scenario: dict[str, str] = {}
    for repo_name, value in shared_scenario_raw.items():
        if not isinstance(repo_name, str):
            raise ConfigError("reviews.require_shared_scenario keys must be repo names")
        if repo_name not in repo_names:
            raise ConfigError(
                f"reviews.require_shared_scenario references unknown repo: {repo_name!r}"
            )
        if value is True:
            shared_scenario[repo_name] = DEFAULT_SHARED_SCENARIO_DIR
        elif isinstance(value, str) and value.strip():
            shared_scenario[repo_name] = value.strip()
        else:
            raise ConfigError(
                f"reviews.require_shared_scenario[{repo_name}] must be `true` "
                "or a non-empty string (the repo-relative scenario directory)"
            )
    cfg.require_shared_scenario = shared_scenario
    return cfg


def _parse_concurrency(raw: Any) -> ConcurrencyConfig:
    if raw is None:
        return ConcurrencyConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'concurrency' must be a mapping")
    cfg = ConcurrencyConfig()
    for key in (
        "max_workers", "stagger_seconds", "backoff_base", "max_retries",
        "stale_threshold", "first_output_timeout", "interactive_session_timeout_hours",
        "runtime_ceiling_s",
    ):
        val = raw.get(key)
        if val is None:
            continue
        if key in ("max_retries", "max_workers", "stale_threshold"):
            if not isinstance(val, int) or val < 0:
                raise ConfigError(f"concurrency.{key} must be a non-negative integer")
        else:
            # bool is a subclass of int — reject it explicitly for numeric keys.
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                raise ConfigError(f"concurrency.{key} must be a non-negative number")
        setattr(cfg, key, val)
    if "auto_reassign" in raw:
        val = raw["auto_reassign"]
        if not isinstance(val, bool):
            raise ConfigError("concurrency.auto_reassign must be a boolean")
        cfg.auto_reassign = val
    if "bash_wrap_spawn" in raw:
        val = raw["bash_wrap_spawn"]
        if not isinstance(val, bool):
            raise ConfigError("concurrency.bash_wrap_spawn must be a boolean")
        cfg.bash_wrap_spawn = val
    return cfg


def _parse_smoke_tests(raw: Any) -> SmokeTestsConfig:
    if raw is None:
        return SmokeTestsConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'smoke_tests' must be a mapping")

    cfg = SmokeTestsConfig()
    if "auto_queue" in raw:
        value = raw["auto_queue"]
        if not isinstance(value, bool):
            raise ConfigError("smoke_tests.auto_queue must be a boolean")
        cfg.auto_queue = value

    if "default_command" in raw:
        value = raw["default_command"]
        if value is not None and not isinstance(value, str):
            raise ConfigError("smoke_tests.default_command must be a string")
        cfg.default_command = value

    if "timeout_seconds" in raw:
        value = raw["timeout_seconds"]
        if not isinstance(value, int) or value <= 0:
            raise ConfigError("smoke_tests.timeout_seconds must be a positive integer")
        cfg.timeout_seconds = value

    if "native_execution_capabilities" in raw:
        value = raw["native_execution_capabilities"]
        if not isinstance(value, list) or not all(isinstance(c, str) for c in value):
            raise ConfigError(
                "smoke_tests.native_execution_capabilities must be a list of strings"
            )
        cfg.native_execution_capabilities = value

    if "max_load_per_core" in raw:
        value = raw["max_load_per_core"]
        if value is not None and (
            not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0
        ):
            raise ConfigError(
                "smoke_tests.max_load_per_core must be a positive number or null"
            )
        cfg.max_load_per_core = float(value) if value is not None else None

    if "reserve_sole_capability_hosts" in raw:
        value = raw["reserve_sole_capability_hosts"]
        if not isinstance(value, bool):
            raise ConfigError(
                "smoke_tests.reserve_sole_capability_hosts must be a boolean"
            )
        cfg.reserve_sole_capability_hosts = value

    rules_raw = raw.get("capability_rules", []) or []
    if not isinstance(rules_raw, list):
        raise ConfigError("smoke_tests.capability_rules must be a list")
    rules: list[SmokeRule] = []
    for i, entry in enumerate(rules_raw):
        if not isinstance(entry, dict):
            raise ConfigError(
                f"smoke_tests.capability_rules[{i}] must be a mapping"
            )
        files = entry.get("files", []) or []
        requires = entry.get("requires", []) or []
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            raise ConfigError(
                f"smoke_tests.capability_rules[{i}].files must be a list of strings"
            )
        if not isinstance(requires, list) or not all(isinstance(r, str) for r in requires):
            raise ConfigError(
                f"smoke_tests.capability_rules[{i}].requires must be a list of strings"
            )
        if not files:
            raise ConfigError(
                f"smoke_tests.capability_rules[{i}].files must be non-empty"
            )
        platforms = entry.get("platforms", []) or []
        if not isinstance(platforms, list) or not all(isinstance(p, str) for p in platforms):
            raise ConfigError(
                f"smoke_tests.capability_rules[{i}].platforms must be a list of strings"
            )
        # #3581: `requires` alone used to be mandatory -- a rule now
        # satisfies that same "name at least one capability" intent via
        # `platforms` instead (each platform IS a capability requirement,
        # just resolved once per OS rather than once overall), so the
        # not-both-empty check below replaces the old requires-only one
        # rather than narrowing it.
        if not requires and not platforms:
            raise ConfigError(
                f"smoke_tests.capability_rules[{i}] must set 'requires' and/or 'platforms'"
            )
        command = entry.get("command")
        if command is not None:
            if not isinstance(command, str):
                raise ConfigError(
                    f"smoke_tests.capability_rules[{i}].command must be a string"
                )
            if not command.strip():
                raise ConfigError(
                    f"smoke_tests.capability_rules[{i}].command must be non-empty"
                )
        rules.append(
            SmokeRule(files=files, requires=requires, command=command, platforms=platforms)
        )
    cfg.capability_rules = rules

    stages_raw = raw.get("command_stages", []) or []
    if not isinstance(stages_raw, list):
        raise ConfigError("smoke_tests.command_stages must be a list")
    stages: list[SmokeStage] = []
    seen_names: set[str] = set()
    for i, entry in enumerate(stages_raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"smoke_tests.command_stages[{i}] must be a mapping")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(
                f"smoke_tests.command_stages[{i}].name must be a non-empty string"
            )
        if name in seen_names:
            raise ConfigError(
                f"smoke_tests.command_stages[{i}].name {name!r} is duplicated"
            )
        seen_names.add(name)
        stage_command = entry.get("command")
        if not isinstance(stage_command, str) or not stage_command.strip():
            raise ConfigError(
                f"smoke_tests.command_stages[{i}].command must be a non-empty string"
            )
        stage_requires = entry.get("requires", []) or []
        if not isinstance(stage_requires, list) or not all(
            isinstance(r, str) for r in stage_requires
        ):
            raise ConfigError(
                f"smoke_tests.command_stages[{i}].requires must be a list of strings"
            )
        stages.append(
            SmokeStage(name=name, command=stage_command, requires=tuple(stage_requires))
        )
    cfg.command_stages = tuple(stages)

    checks_raw = raw.get("cross_platform_checks", {}) or {}
    if not isinstance(checks_raw, dict):
        raise ConfigError("smoke_tests.cross_platform_checks must be a mapping")
    checks: dict[str, dict[str, str]] = {}
    for repo_name, repo_checks_raw in checks_raw.items():
        if not isinstance(repo_name, str) or not repo_name.strip():
            raise ConfigError(
                "smoke_tests.cross_platform_checks keys must be non-empty "
                "repo-name strings"
            )
        if not isinstance(repo_checks_raw, dict):
            raise ConfigError(
                f"smoke_tests.cross_platform_checks[{repo_name!r}] must be a "
                "mapping of capability to command"
            )
        repo_checks: dict[str, str] = {}
        for capability, command in repo_checks_raw.items():
            if not isinstance(capability, str) or not capability.strip():
                raise ConfigError(
                    f"smoke_tests.cross_platform_checks[{repo_name!r}] keys "
                    "must be non-empty capability strings"
                )
            if not isinstance(command, str) or not command.strip():
                raise ConfigError(
                    f"smoke_tests.cross_platform_checks[{repo_name!r}]"
                    f"[{capability!r}] must be a non-empty command string"
                )
            repo_checks[capability] = command
        checks[repo_name] = repo_checks
    cfg.cross_platform_checks = checks
    return cfg


def _parse_prereview_gate(raw: Any) -> PrereviewGateConfig:
    """Parse the ``prereview_gate:`` block (#3674).

    ``prereview_gate.<repo_name>`` maps a local repo name (as declared under
    ``repos:``) to its :class:`PrereviewGateRepoConfig`. Absent entirely ->
    no repo has a gate configured, matching today's behaviour (every
    ``dispatch_review`` call's gate check is a no-op).
    """
    if raw is None:
        return PrereviewGateConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'prereview_gate' must be a mapping")

    repos: dict[str, PrereviewGateRepoConfig] = {}
    for repo_name, entry in raw.items():
        if not isinstance(entry, dict):
            raise ConfigError(f"prereview_gate[{repo_name!r}] must be a mapping")

        cfg = PrereviewGateRepoConfig()
        if "enabled" in entry:
            value = entry["enabled"]
            if not isinstance(value, bool):
                raise ConfigError(f"prereview_gate[{repo_name!r}].enabled must be a boolean")
            cfg.enabled = value
        if "comment_lint" in entry:
            value = entry["comment_lint"]
            if not isinstance(value, bool):
                raise ConfigError(f"prereview_gate[{repo_name!r}].comment_lint must be a boolean")
            cfg.comment_lint = value
        if "issue_ref_pattern" in entry:
            value = entry["issue_ref_pattern"]
            if not isinstance(value, str) or not value:
                raise ConfigError(
                    f"prereview_gate[{repo_name!r}].issue_ref_pattern must be a non-empty string"
                )
            cfg.issue_ref_pattern = value
        if "history_phrases" in entry:
            value = entry["history_phrases"]
            if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
                raise ConfigError(
                    f"prereview_gate[{repo_name!r}].history_phrases must be a list of strings"
                )
            cfg.history_phrases = tuple(value)
        if "comment_prefixes" in entry:
            value = entry["comment_prefixes"]
            if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
                raise ConfigError(
                    f"prereview_gate[{repo_name!r}].comment_prefixes must be a list of strings"
                )
            cfg.comment_prefixes = tuple(value)
        if "changelog_path" in entry:
            value = entry["changelog_path"]
            if value is not None and not isinstance(value, str):
                raise ConfigError(
                    f"prereview_gate[{repo_name!r}].changelog_path must be a string"
                )
            cfg.changelog_path = value
        if "smoke_spec_paths" in entry:
            value = entry["smoke_spec_paths"]
            if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
                raise ConfigError(
                    f"prereview_gate[{repo_name!r}].smoke_spec_paths must be a list of strings"
                )
            cfg.smoke_spec_paths = tuple(value)
        if "semver_command" in entry:
            value = entry["semver_command"]
            if value is not None and not isinstance(value, str):
                raise ConfigError(
                    f"prereview_gate[{repo_name!r}].semver_command must be a string"
                )
            cfg.semver_command = value
        if "feature_matrix" in entry:
            value = entry["feature_matrix"]
            if not isinstance(value, list) or not all(isinstance(f, str) for f in value):
                raise ConfigError(
                    f"prereview_gate[{repo_name!r}].feature_matrix must be a list of strings"
                )
            cfg.feature_matrix = tuple(value)
        if "feature_matrix_command_template" in entry:
            value = entry["feature_matrix_command_template"]
            if not isinstance(value, str) or "{feature}" not in value:
                raise ConfigError(
                    f"prereview_gate[{repo_name!r}].feature_matrix_command_template must be "
                    "a string containing '{feature}'"
                )
            cfg.feature_matrix_command_template = value
        repos[repo_name] = cfg

    return PrereviewGateConfig(repos=repos)


def _parse_preflight_guard(raw: Any) -> PreflightGuardConfig:
    """Parse the ``preflight_guard:`` block (#3816, fleet switch #3817).

    ``preflight_guard.<repo_name>`` maps a local repo name (as declared
    under ``repos:``) to its :class:`PreflightGuardRepoConfig`. Absent
    entirely -> no repo has opted in, matching today's behaviour (no issue
    takes any rung of this epic's size-triage / mechanical-verification
    pipeline). The threshold fields are left ``None`` unless explicitly set,
    so an entry with only ``enabled: true`` inherits
    :data:`coord.preflight_size.DEFAULT_THRESHOLDS` via
    :meth:`PreflightGuardRepoConfig.resolve_thresholds` rather than silently
    becoming ``0``.

    ``workflow_threshold`` (#4242) is a separate knob, not part of
    :class:`~coord.preflight_size.SizeThresholds` — it is read directly by
    :func:`coord.preflight_size.choose_work_mode`, never folded into the
    scorer's own thresholds. ``None`` (absent) means this repo's
    `type="work"` legs take no size rule at all. A value ``<= 0`` is
    rejected at load time — it would make every scored issue a workflow
    leg, since a score is never negative.

    ``backends:`` (#3866) is a flat list of backend names declaring this
    repo's one-backend-per-issue rule — absent or empty means the repo has
    no such rule and the cross-backend decomposition check never fires for
    it, same "absent means opted out" posture as every other knob here.

    A reserved top-level ``enabled:`` key (a bare boolean, not a mapping)
    is the fleet-wide kill switch (:attr:`PreflightGuardConfig.enabled`),
    mirroring ``board_doctor.investigate``'s split between a fleet switch
    and per-repo opt-in but without a second top-level config key, since
    every real per-repo entry's value is a mapping and can never collide
    with this bare-boolean sentinel.
    """
    if raw is None:
        return PreflightGuardConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'preflight_guard' must be a mapping")

    fleet_enabled = True
    raw_entries = dict(raw)
    if "enabled" in raw_entries and isinstance(raw_entries["enabled"], bool):
        fleet_enabled = raw_entries.pop("enabled")

    repos: dict[str, PreflightGuardRepoConfig] = {}
    for repo_name, entry in raw_entries.items():
        if not isinstance(entry, dict):
            raise ConfigError(f"preflight_guard[{repo_name!r}] must be a mapping")

        cfg = PreflightGuardRepoConfig()
        if "enabled" in entry:
            value = entry["enabled"]
            if not isinstance(value, bool):
                raise ConfigError(f"preflight_guard[{repo_name!r}].enabled must be a boolean")
            cfg.enabled = value
        for int_field in ("files_some", "files_many", "dirs_many", "criteria_some", "criteria_many"):
            if int_field in entry:
                value = entry[int_field]
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ConfigError(
                        f"preflight_guard[{repo_name!r}].{int_field} must be an integer"
                    )
                setattr(cfg, int_field, value)
        if "triage_threshold" in entry:
            value = entry["triage_threshold"]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(
                    f"preflight_guard[{repo_name!r}].triage_threshold must be a number"
                )
            cfg.triage_threshold = float(value)
        if "workflow_threshold" in entry:
            value = entry["workflow_threshold"]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(
                    f"preflight_guard[{repo_name!r}].workflow_threshold must be a number"
                )
            # #4242: <= 0 would make every scored issue (score is never
            # negative) a workflow leg — reject at load time rather than
            # silently turning the trial into "always workflow" the first
            # time an operator fat-fingers the knob.
            if value <= 0:
                raise ConfigError(
                    f"preflight_guard[{repo_name!r}].workflow_threshold must be > 0"
                )
            cfg.workflow_threshold = float(value)
        if "backends" in entry:
            value = entry["backends"]
            if not isinstance(value, list) or not all(
                isinstance(b, str) and b.strip() for b in value
            ):
                raise ConfigError(
                    f"preflight_guard[{repo_name!r}].backends must be a list "
                    "of non-empty strings"
                )
            cfg.backends = tuple(value)
        repos[repo_name] = cfg

    return PreflightGuardConfig(enabled=fleet_enabled, repos=repos)


def _parse_decomposition(raw: Any) -> DecompositionConfig:
    """Parse the ``decomposition:`` block (#3985).

    Currently just ``decomposition.auto_split`` — the kill switch for
    :func:`coord.decomposition_chat.auto_split_needs_decomposition`,
    deliberately its own switch rather than riding on
    ``preflight_guard.enabled`` (see :class:`AutoSplitConfig`'s docstring
    for why those are two independent decisions).

    ``auto_split.enabled`` is the fleet-wide default (``True`` when
    absent). Every other key under ``auto_split`` is a repo name mapping
    to a bare boolean override — unlike ``preflight_guard.<repo_name>``,
    there is nothing else to configure per repo here, so the override is
    the value itself rather than a nested mapping.
    """
    if raw is None:
        return DecompositionConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'decomposition' must be a mapping")

    auto_split_raw = raw.get("auto_split")
    if auto_split_raw is None:
        return DecompositionConfig()
    if not isinstance(auto_split_raw, dict):
        raise ConfigError("'decomposition.auto_split' must be a mapping")

    fleet_enabled = True
    entries = dict(auto_split_raw)
    if "enabled" in entries:
        value = entries.pop("enabled")
        if not isinstance(value, bool):
            raise ConfigError("decomposition.auto_split.enabled must be a boolean")
        fleet_enabled = value

    repo_overrides: dict[str, bool] = {}
    for repo_name, value in entries.items():
        if not isinstance(value, bool):
            raise ConfigError(
                f"decomposition.auto_split[{repo_name!r}] must be a boolean"
            )
        repo_overrides[repo_name] = value

    return DecompositionConfig(
        auto_split=AutoSplitConfig(enabled=fleet_enabled, repo_overrides=repo_overrides)
    )


def _parse_acceptance(raw: Any) -> AcceptanceConfig:
    """Parse the ``acceptance:`` block (#944, docs/ORACLE_LOOP.md).

    ``acceptance.drivers`` maps a local repo name (as declared under
    ``repos:``) to its driver config. Absent entirely -> no repo has a sealed
    acceptance suite, and ``coord acceptance run/record`` refuses with a
    clear error rather than guessing a default.
    """
    if raw is None:
        return AcceptanceConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'acceptance' must be a mapping")

    drivers_raw = raw.get("drivers", {}) or {}
    if not isinstance(drivers_raw, dict):
        raise ConfigError(
            "acceptance.drivers must be a mapping of repo name -> driver config"
        )

    drivers: dict[str, AcceptanceDriverConfig] = {}
    for repo_name, entry in drivers_raw.items():
        if not isinstance(entry, dict):
            raise ConfigError(f"acceptance.drivers[{repo_name!r}] must be a mapping")

        routes_raw = entry.get("routes")
        if routes_raw is not None:
            # #1125 review finding 5: a routed entry's flat kind/run/mock/
            # capability fields are unused (each route carries its own) — an
            # operator who sets both almost certainly meant one or the
            # other, so reject it rather than silently discarding the flat
            # fields.
            flat_fields = [
                f for f in ("kind", "run", "mock", "capability", "setup", "entrypoint", "platforms", "label")
                if entry.get(f)
            ]
            if flat_fields:
                raise ConfigError(
                    f"acceptance.drivers[{repo_name!r}] sets both 'routes' "
                    f"and flat field(s) {flat_fields!r} — a routed entry's "
                    "driver is entirely per-route; remove the flat fields "
                    "(they would otherwise be silently ignored)"
                )
            drivers[repo_name] = AcceptanceDriverConfig(
                routes=_parse_acceptance_routes(repo_name, routes_raw),
            )
            continue

        kind = entry.get("kind")
        if not kind or not isinstance(kind, str):
            raise ConfigError(f"acceptance.drivers[{repo_name!r}].kind is required")

        run = entry.get("run")
        if not run or not isinstance(run, str):
            raise ConfigError(f"acceptance.drivers[{repo_name!r}].run is required")

        mock = entry.get("mock", "") or ""
        if not isinstance(mock, str):
            raise ConfigError(f"acceptance.drivers[{repo_name!r}].mock must be a string")

        capability = entry.get("capability", "") or ""
        if not isinstance(capability, str):
            raise ConfigError(
                f"acceptance.drivers[{repo_name!r}].capability must be a string"
            )

        setup = entry.get("setup", "") or ""
        if not isinstance(setup, str):
            raise ConfigError(f"acceptance.drivers[{repo_name!r}].setup must be a string")

        entrypoint = _acceptance_entrypoint(
            entry, f"acceptance.drivers[{repo_name!r}].entrypoint"
        )

        platforms = _acceptance_platforms(entry, f"acceptance.drivers[{repo_name!r}].platforms")

        drivers[repo_name] = AcceptanceDriverConfig(
            kind=kind, run=run, mock=mock, capability=capability, setup=setup,
            entrypoint=entrypoint, platforms=platforms,
        )

    return AcceptanceConfig(drivers=drivers)


def _acceptance_platforms(entry: dict, field_path: str) -> list[str]:
    """Parse a driver/route entry's ``platforms`` (#3581) — a list of OS
    names (free-form strings, the same vocabulary ``capability`` already
    uses) this driver runs once per, each on its own capable host. Empty
    (the default) is the pre-#3581 behaviour: one lane, routed by
    ``capability`` alone."""
    platforms = entry.get("platforms", []) or []
    if not isinstance(platforms, list) or not all(isinstance(p, str) for p in platforms):
        raise ConfigError(f"{field_path} must be a list of strings")
    return platforms


def _parse_acceptance_routes(
    repo_name: str, routes_raw: Any,
) -> list[AcceptanceDriverConfig]:
    """Parse ``acceptance.drivers.<repo_name>.routes`` (#1125) into a list of
    ``AcceptanceDriverConfig`` route entries, each with ``match`` set.

    Each element is validated the same way as a flat driver entry
    (``kind``/``run`` required, ``mock``/``capability``/``setup``/``label``
    optional strings), plus a required ``match`` glob.
    """
    if not isinstance(routes_raw, list) or not routes_raw:
        raise ConfigError(
            f"acceptance.drivers[{repo_name!r}].routes must be a non-empty list"
        )

    routes: list[AcceptanceDriverConfig] = []
    for i, route_entry in enumerate(routes_raw):
        if not isinstance(route_entry, dict):
            raise ConfigError(
                f"acceptance.drivers[{repo_name!r}].routes[{i}] must be a mapping"
            )

        match = route_entry.get("match")
        if not match or not isinstance(match, str):
            raise ConfigError(
                f"acceptance.drivers[{repo_name!r}].routes[{i}].match is required"
            )

        kind = route_entry.get("kind")
        if not kind or not isinstance(kind, str):
            raise ConfigError(
                f"acceptance.drivers[{repo_name!r}].routes[{i}].kind is required"
            )

        run = route_entry.get("run")
        if not run or not isinstance(run, str):
            raise ConfigError(
                f"acceptance.drivers[{repo_name!r}].routes[{i}].run is required"
            )

        mock = route_entry.get("mock", "") or ""
        if not isinstance(mock, str):
            raise ConfigError(
                f"acceptance.drivers[{repo_name!r}].routes[{i}].mock must be a string"
            )

        capability = route_entry.get("capability", "") or ""
        if not isinstance(capability, str):
            raise ConfigError(
                f"acceptance.drivers[{repo_name!r}].routes[{i}].capability must be a string"
            )

        setup = route_entry.get("setup", "") or ""
        if not isinstance(setup, str):
            raise ConfigError(
                f"acceptance.drivers[{repo_name!r}].routes[{i}].setup must be a string"
            )

        label = route_entry.get("label", "") or ""
        if not isinstance(label, str):
            raise ConfigError(
                f"acceptance.drivers[{repo_name!r}].routes[{i}].label must be a string"
            )

        entrypoint = _acceptance_entrypoint(
            route_entry, f"acceptance.drivers[{repo_name!r}].routes[{i}].entrypoint"
        )

        platforms = _acceptance_platforms(
            route_entry, f"acceptance.drivers[{repo_name!r}].routes[{i}].platforms"
        )

        routes.append(
            AcceptanceDriverConfig(
                kind=kind, run=run, mock=mock, capability=capability, setup=setup,
                match=match, entrypoint=entrypoint, platforms=platforms, label=label,
            )
        )

    return routes


def _acceptance_entrypoint(entry: dict, label: str) -> str:
    """Validate an acceptance driver's optional ``entrypoint:`` (#1552).

    Must be a repo-root-relative *file* path — for most ``kind`` values it
    is folded into the sealed set as an exact-match entry
    (:meth:`AcceptanceConfig.sealed_paths`), so an absolute path or a
    trailing-slash directory would silently seal nothing at all. (#3509:
    the four Tier-2 lane kinds in :data:`TIER2_LANE_KINDS` are the one
    exception — their entrypoint is additive-only, not sealed — but the
    same validation still applies: a malformed path there would just as
    silently defeat :meth:`AcceptanceConfig.additive_only_entrypoints`.)
    Reject both malformations here rather than at review time, where the
    only symptom would be a `test-author` bounced for a scope violation it
    cannot fix.
    """
    raw = entry.get("entrypoint", "") or ""
    if not isinstance(raw, str):
        raise ConfigError(f"{label} must be a string")
    value = raw.strip()
    if not value:
        return ""
    if value.startswith("/") or value.startswith("~"):
        raise ConfigError(
            f"{label} must be repo-root-relative, not an absolute path "
            f"(got {value!r})"
        )
    if value.endswith("/"):
        raise ConfigError(
            f"{label} must name a FILE (the driver's crate-root/entry point), "
            f"not a directory (got {value!r})"
        )
    return value


def _parse_models(raw: Any, known_providers: set[str] | None = None) -> ModelsConfig:
    if raw is None:
        return ModelsConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'models' must be a mapping")

    cfg = ModelsConfig()
    if "default" in raw:
        value = raw["default"]
        if not isinstance(value, str) or not value:
            raise ConfigError("models.default must be a non-empty string")
        cfg.default = value

    if "escalation" in raw:
        value = raw["escalation"]
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ConfigError("models.escalation must be a list of non-empty strings")
        cfg.escalation = list(value)
        # #1649 review (non-blocking finding 1): a "provider/model" rung's
        # provider half is now load-bearing for usage-gate reroute
        # (`select_reroute_route`) — previously irrelevant for disabled/
        # warn/block modes, where `models.escalation` is only ever consulted
        # for Claude-model-alias escalation. Validate it the same way
        # `_validate_pinned_route` already validates `models.pinned`'s
        # provider half, so a typo'd provider name fails loudly at config
        # load instead of silently falling through to "no rung escapes the
        # constrained provider" at actual reroute/dispatch time. The model
        # half is deliberately NOT checked here, same exemption
        # `_validate_pinned_route` applies to a non-claude provider's model:
        # it's a backend-specific free string, not validated anywhere else
        # in this module.
        for rung in cfg.escalation:
            if "/" not in rung:
                continue
            rung_provider, rung_model = parse_model_route(rung)
            if rung_provider not in (known_providers or {"claude"}):
                raise ConfigError(
                    f"models.escalation references unknown provider "
                    f"{rung_provider!r} (got rung {rung!r})"
                )
            if not rung_model:
                raise ConfigError(
                    f"models.escalation rung {rung!r} is missing a model "
                    "after the provider"
                )

    if "labels" in raw:
        value = raw["labels"]
        if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()
        ):
            raise ConfigError(
                "models.labels must be a mapping of label name → model alias"
            )
        cfg.labels = dict(value)

    if "versions" in raw:
        value = raw["versions"]
        if not isinstance(value, dict) or not all(
            isinstance(k, str) and k and isinstance(v, str) and v
            for k, v in value.items()
        ):
            raise ConfigError(
                "models.versions must be a mapping of alias → exact model id"
            )
        cfg.versions = dict(value)

    # #1650: `pinned` is validated LAST — it references `cfg.default`/
    # `cfg.escalation`/`cfg.labels`/`cfg.versions` (all parsed above) to
    # build the known-alias vocabulary a bare (no-provider-prefix) route is
    # checked against.
    if "pinned" in raw:
        value = raw["pinned"]
        if not isinstance(value, dict) or not all(
            isinstance(k, str) and k and isinstance(v, str) and v
            for k, v in value.items()
        ):
            raise ConfigError(
                "models.pinned must be a mapping of assignment type → model route"
            )
        cfg.pinned = dict(value)
        for assignment_type, route in cfg.pinned.items():
            _validate_pinned_route(
                assignment_type, route, cfg, known_providers or {"claude"},
            )
    # Explicit `pinned: {}` is a deliberate opt-out — otherwise the dataclass
    # default (`{"review": "opus"}`) already stands and needs no validation
    # here (it's valid by construction: "opus" is in the baseline alias set
    # checked below regardless of a custom `escalation`/`labels`/`versions`).

    return cfg


#: #1650: the baseline Anthropic model aliases recognised regardless of what
#: `models.escalation`/`models.labels`/`models.versions` a deployment
#: configures — keeps the shipped default pin (`review: opus`) valid even
#: for a coordinator.yml that never mentions "opus" anywhere else.
_BASELINE_MODEL_ALIASES: frozenset[str] = frozenset({"haiku", "sonnet", "opus"})


def _validate_pinned_route(
    assignment_type: str, route: str, cfg: ModelsConfig, known_providers: set[str],
) -> None:
    """Validate one ``models.pinned[assignment_type]`` route at parse time.

    #1650: a typo here must fail loudly at config load, not silently fall
    through to the ladder/labels at dispatch time. A route is either a bare
    model alias (checked against the known alias vocabulary for the
    implicit ``claude`` provider — see :data:`_BASELINE_MODEL_ALIASES`) or a
    ``provider/model`` pair, e.g. ``claude/opus`` — the provider half is
    checked against *known_providers* (``providers.definitions``, which
    always includes the implicit ``"claude"`` entry); the model half is only
    checked when that provider is ``claude``/``claude-pty``-shaped (named
    ``"claude"`` here, since ``_parse_providers`` hasn't run far enough by
    this point to carry provider *types* — every registered claude-backed
    provider is reachable by its own name, so this only validates the
    common, un-aliased case). A non-claude provider's model half is a
    backend-specific free string — not validated here, same as
    ``ProviderDef.model`` isn't validated anywhere else in this module.
    """
    if "/" in route:
        provider_name, model = parse_model_route(route)
        if provider_name not in known_providers:
            raise ConfigError(
                f"models.pinned[{assignment_type!r}] references unknown "
                f"provider {provider_name!r} (got route {route!r})"
            )
        if not model:
            raise ConfigError(
                f"models.pinned[{assignment_type!r}] is missing a model "
                f"after the provider (got route {route!r})"
            )
        if provider_name != "claude":
            return
        model_alias = model
    else:
        model_alias = route

    known_aliases = (
        _BASELINE_MODEL_ALIASES
        | {cfg.default}
        | set(cfg.escalation)
        | set(cfg.labels.values())
        | set(cfg.versions.keys())
    )
    if model_alias not in known_aliases:
        raise ConfigError(
            f"models.pinned[{assignment_type!r}] references unknown model "
            f"{model_alias!r} (got route {route!r}); known aliases: "
            f"{sorted(known_aliases)!r}"
        )


def _parse_pipeline(raw: Any) -> PipelineConfig:
    if raw is None:
        return PipelineConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'pipeline' must be a mapping")

    cfg = PipelineConfig()

    if "default_gates" in raw:
        value = raw["default_gates"]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError("pipeline.default_gates must be a list of strings")
        unknown = [v for v in value if v not in KNOWN_GATE_NAMES]
        if unknown:
            raise ConfigError(
                f"pipeline.default_gates has unknown gate name(s) {unknown!r} "
                f"(known: {', '.join(KNOWN_GATE_NAMES)})"
            )
        cfg.default_gates = list(value)

    if "labels" in raw:
        value = raw["labels"]
        if not isinstance(value, dict):
            raise ConfigError("pipeline.labels must be a mapping of label → list of strings")
        for k, v in value.items():
            if not isinstance(k, str):
                raise ConfigError("pipeline.labels keys must be strings")
            if not isinstance(v, list) or not all(isinstance(g, str) for g in v):
                raise ConfigError(
                    f"pipeline.labels[{k!r}] must be a list of gate name strings"
                )
            unknown = [g for g in v if g not in KNOWN_GATE_NAMES]
            if unknown:
                raise ConfigError(
                    f"pipeline.labels[{k!r}] has unknown gate name(s) {unknown!r} "
                    f"(known: {', '.join(KNOWN_GATE_NAMES)})"
                )
        cfg.labels = {k: list(v) for k, v in value.items()}

    if "auto_loop" in raw:
        value = raw["auto_loop"]
        if not isinstance(value, bool):
            raise ConfigError("pipeline.auto_loop must be a boolean")
        cfg.auto_loop = value

    if "confirm_test_verdict" in raw:
        value = raw["confirm_test_verdict"]
        if not isinstance(value, bool):
            raise ConfigError("pipeline.confirm_test_verdict must be a boolean")
        cfg.confirm_test_verdict = value

    if "auto_heal_phantom_rows" in raw:
        value = raw["auto_heal_phantom_rows"]
        if not isinstance(value, bool):
            raise ConfigError("pipeline.auto_heal_phantom_rows must be a boolean")
        cfg.auto_heal_phantom_rows = value

    if "auto_heal_stuck_test_state" in raw:
        value = raw["auto_heal_stuck_test_state"]
        if not isinstance(value, bool):
            raise ConfigError("pipeline.auto_heal_stuck_test_state must be a boolean")
        cfg.auto_heal_stuck_test_state = value

    if "auto_heal_stuck_finalizing" in raw:
        value = raw["auto_heal_stuck_finalizing"]
        if not isinstance(value, bool):
            raise ConfigError("pipeline.auto_heal_stuck_finalizing must be a boolean")
        cfg.auto_heal_stuck_finalizing = value

    if "max_review_iterations" in raw:
        value = raw["max_review_iterations"]
        if not isinstance(value, int) or value < 1:
            raise ConfigError("pipeline.max_review_iterations must be a positive integer")
        cfg.max_review_iterations = value

    if "escalate_fix_model" in raw:
        value = raw["escalate_fix_model"]
        if not isinstance(value, bool):
            raise ConfigError("pipeline.escalate_fix_model must be a boolean")
        cfg.escalate_fix_model = value

    if "escalate_semantic_conflicts" in raw:
        value = raw["escalate_semantic_conflicts"]
        if not isinstance(value, bool):
            raise ConfigError("pipeline.escalate_semantic_conflicts must be a boolean")
        cfg.escalate_semantic_conflicts = value

    if "semantic_conflict_model" in raw:
        value = raw["semantic_conflict_model"]
        if not isinstance(value, str) or not value.strip():
            raise ConfigError("pipeline.semantic_conflict_model must be a non-empty string")
        cfg.semantic_conflict_model = value.strip()

    if "auto_dispatch_stalled" in raw:
        value = raw["auto_dispatch_stalled"]
        if not isinstance(value, bool):
            raise ConfigError("pipeline.auto_dispatch_stalled must be a boolean")
        cfg.auto_dispatch_stalled = value

    if "attention_thresholds" in raw:
        value = raw["attention_thresholds"]
        if not isinstance(value, dict):
            raise ConfigError(
                "pipeline.attention_thresholds must be a mapping of "
                "assignment type -> duration (e.g. '45m', '15m', or seconds)"
            )
        parsed: dict[str, float] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ConfigError("pipeline.attention_thresholds keys must be strings")
            parsed[k] = _parse_duration_seconds(
                v, context=f"pipeline.attention_thresholds[{k!r}]"
            )
        cfg.attention_thresholds = parsed

    if "learn_attention_thresholds" in raw:
        value = raw["learn_attention_thresholds"]
        if not isinstance(value, bool):
            raise ConfigError("pipeline.learn_attention_thresholds must be a boolean")
        cfg.learn_attention_thresholds = value

    if "convergence_rounds" in raw:
        value = raw["convergence_rounds"]
        if not isinstance(value, int) or value < 1:
            raise ConfigError("pipeline.convergence_rounds must be a positive integer")
        cfg.convergence_rounds = value

    if "liveness_auditor" in raw:
        cfg.liveness_auditor = _parse_liveness_auditor(raw["liveness_auditor"])

    if "max_fix_rounds" in raw:
        value = raw["max_fix_rounds"]
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value < 1
        ):
            raise ConfigError(
                "pipeline.max_fix_rounds must be a positive integer or null"
            )
        cfg.max_fix_rounds = value

    if "max_parallel_per_repo" in raw:
        value = raw["max_parallel_per_repo"]
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value < 0
        ):
            raise ConfigError(
                "pipeline.max_parallel_per_repo must be a non-negative "
                "integer or null (0 disables the per-repo ceiling)"
            )
        cfg.max_parallel_per_repo = value

    if "max_parallel" in raw:
        value = raw["max_parallel"]
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value < 0
        ):
            raise ConfigError(
                "pipeline.max_parallel must be a non-negative integer or "
                "null (0 = reconcile-only, launch nothing)"
            )
        cfg.max_parallel = value

    if "stall_thresholds" in raw:
        value = raw["stall_thresholds"]
        if not isinstance(value, dict):
            raise ConfigError(
                "pipeline.stall_thresholds must be a mapping of "
                "assignment type -> duration (e.g. '35m', '20m', or seconds)"
            )
        parsed_stall: dict[str, float] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ConfigError("pipeline.stall_thresholds keys must be strings")
            parsed_stall[k] = _parse_duration_seconds(
                v, context=f"pipeline.stall_thresholds[{k!r}]"
            )
        cfg.stall_thresholds = parsed_stall

    if "stacking" in raw:
        cfg.stacking = _parse_stacking(raw["stacking"])

    return cfg


def _parse_stacking(raw: Any) -> StackingConfig:
    if raw is None:
        return StackingConfig()
    if not isinstance(raw, dict):
        raise ConfigError(
            "'pipeline.stacking' must be a mapping of repo name -> boolean"
        )
    parsed: dict[str, bool] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            raise ConfigError("pipeline.stacking keys must be repo name strings")
        if not isinstance(v, bool):
            raise ConfigError(f"pipeline.stacking[{k!r}] must be a boolean")
        parsed[k] = v
    return StackingConfig(repo_overrides=parsed)


def _parse_liveness_auditor(raw: Any) -> LivenessAuditorConfig:
    if raw is None:
        return LivenessAuditorConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'pipeline.liveness_auditor' must be a mapping")

    cfg = LivenessAuditorConfig()

    if "enabled" in raw:
        value = raw["enabled"]
        if not isinstance(value, bool):
            raise ConfigError("pipeline.liveness_auditor.enabled must be a boolean")
        cfg.enabled = value

    if "strikes" in raw:
        value = raw["strikes"]
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ConfigError("pipeline.liveness_auditor.strikes must be a positive integer")
        cfg.strikes = value

    if "debounce_seconds" in raw:
        cfg.debounce_seconds = _parse_duration_seconds(
            raw["debounce_seconds"], context="pipeline.liveness_auditor.debounce_seconds"
        )

    if "model" in raw:
        value = raw["model"]
        if not isinstance(value, str) or not value.strip():
            raise ConfigError("pipeline.liveness_auditor.model must be a non-empty string")
        cfg.model = value.strip()

    if "timeout_seconds" in raw:
        cfg.timeout_seconds = _parse_duration_seconds(
            raw["timeout_seconds"], context="pipeline.liveness_auditor.timeout_seconds"
        )

    if "claude_bin" in raw:
        value = raw["claude_bin"]
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ConfigError(
                "pipeline.liveness_auditor.claude_bin must be a non-empty string or null"
            )
        cfg.claude_bin = value.strip() if isinstance(value, str) else None

    return cfg


_DURATION_UNIT_SECONDS: dict[str, float] = {
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
}


def _parse_duration_seconds(value: Any, *, context: str) -> float:
    """Parse a duration into seconds. Accepts a bare number (seconds) or a
    string like ``"45m"``, ``"15m"``, ``"2h"``, ``"90s"``. Used for
    ``pipeline.attention_thresholds`` (#846)."""
    if isinstance(value, bool):
        raise ConfigError(f"{context} must be a number of seconds or a duration string")
    if isinstance(value, (int, float)):
        if value <= 0:
            raise ConfigError(f"{context} must be a positive duration")
        return float(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text and text[-1] in _DURATION_UNIT_SECONDS and text[:-1].strip():
            number_part = text[:-1].strip()
            try:
                number = float(number_part)
            except ValueError:
                pass
            else:
                if number <= 0:
                    raise ConfigError(f"{context} must be a positive duration")
                return number * _DURATION_UNIT_SECONDS[text[-1]]
        try:
            number = float(text)
        except ValueError:
            raise ConfigError(
                f"{context} must be a number of seconds or a duration string "
                f"like '45m', '15m', '2h' (got {value!r})"
            ) from None
        if number <= 0:
            raise ConfigError(f"{context} must be a positive duration")
        return number
    raise ConfigError(f"{context} must be a number of seconds or a duration string")


def _parse_dispatch(raw: Any) -> DispatchConfig:
    if raw is None:
        return DispatchConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'dispatch' must be a mapping")

    cfg = DispatchConfig()

    if "max_files_per_worker" in raw:
        value = raw["max_files_per_worker"]
        if not isinstance(value, int) or value < 1:
            raise ConfigError("dispatch.max_files_per_worker must be a positive integer")
        cfg.max_files_per_worker = value

    if "auto_split" in raw:
        value = raw["auto_split"]
        if not isinstance(value, bool):
            raise ConfigError("dispatch.auto_split must be a boolean")
        cfg.auto_split = value

    if "require_plan" in raw:
        value = raw["require_plan"]
        if not isinstance(value, bool):
            raise ConfigError("dispatch.require_plan must be a boolean")
        cfg.require_plan = value

    return cfg


def _parse_usage_gate(raw: Any) -> UsageGateConfig:
    if raw is None:
        return UsageGateConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'usage_gate' must be a mapping")

    cfg = UsageGateConfig()

    if "mode" in raw:
        value = raw["mode"]
        if value not in ("disabled", "warn", "block", "reroute"):
            raise ConfigError(
                "usage_gate.mode must be one of: disabled, warn, block, reroute"
            )
        cfg.mode = value

    for key in ("session_threshold_pct", "week_threshold_pct"):
        if key in raw:
            value = raw[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 <= value <= 100):
                raise ConfigError(f"usage_gate.{key} must be a number between 0 and 100")
            setattr(cfg, key, float(value))

    if "reroute_fallback" in raw:
        value = raw["reroute_fallback"]
        if value not in ("warn", "block"):
            raise ConfigError("usage_gate.reroute_fallback must be one of: warn, block")
        cfg.reroute_fallback = value

    return cfg


def _parse_pacing(raw: Any) -> PacingConfig:
    """Parse the top-level ``pacing:`` block (#4228).

    Absent block (``None``) yields ``PacingConfig(enabled=False)`` —
    exactly today's behaviour: no pacing signal, every dispatch picks its
    mode by issue shape alone, same as before this block existed.
    """
    if raw is None:
        return PacingConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'pacing' must be a mapping")

    cfg = PacingConfig()

    known = {
        "enabled",
        "reset_weekday",
        "reset_time",
        "tz",
        "behind_gap_pct",
        "ahead_gap_pct",
        "session_near_limit_pct",
        "behind_concurrency_multiplier",
        "ahead_concurrency_multiplier",
    }
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"pacing has unknown key(s): {', '.join(unknown)}")

    if "enabled" in raw:
        value = raw["enabled"]
        if not isinstance(value, bool):
            raise ConfigError("pacing.enabled must be a boolean")
        cfg.enabled = value

    if "reset_weekday" in raw:
        value = raw["reset_weekday"]
        if not isinstance(value, str) or value.lower() not in WEEKDAY_NAMES:
            raise ConfigError(
                "pacing.reset_weekday must be one of: " + ", ".join(WEEKDAY_NAMES)
            )
        cfg.reset_weekday = WEEKDAY_NAMES.index(value.lower())

    if "reset_time" in raw:
        cfg.reset_time = _parse_hhmm(raw["reset_time"], field_path="pacing.reset_time")

    if "tz" in raw:
        tz = raw["tz"]
        if not isinstance(tz, str) or not tz:
            raise ConfigError("pacing.tz must be a non-empty IANA zone name string")
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError, OSError) as e:
            raise ConfigError(f"pacing.tz {tz!r} is not a known IANA zone name: {e}") from e
        cfg.tz = tz

    for key in ("behind_gap_pct", "ahead_gap_pct", "session_near_limit_pct"):
        if key in raw:
            value = raw[key]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not (0 <= value <= 100)
            ):
                raise ConfigError(f"pacing.{key} must be a number between 0 and 100")
            setattr(cfg, key, float(value))

    for key in ("behind_concurrency_multiplier", "ahead_concurrency_multiplier"):
        if key in raw:
            value = raw[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ConfigError(f"pacing.{key} must be a positive number")
            setattr(cfg, key, float(value))

    if cfg.enabled and not cfg.tz:
        raise ConfigError(
            "pacing.tz is required when pacing.enabled is true (IANA zone name, "
            "e.g. 'America/Chicago') — pacing never defaults to the daemon's own "
            "UTC clock, since that would silently misjudge the weekly curve by "
            "the operator's own UTC offset"
        )

    return cfg


def _parse_budget(raw: Any) -> BudgetConfig:
    """Parse the optional ``budget:`` block (#2131).

    An absent block yields the all-zero default, which
    :meth:`BudgetConfig.ceiling_for` reports as "no ceiling" — so an existing
    deployment upgrading into this release keeps today's behaviour exactly.
    """
    if raw is None:
        return BudgetConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'budget' must be a mapping")

    cfg = BudgetConfig()

    if "per_leg_ceiling_usd" in raw:
        value = raw["per_leg_ceiling_usd"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ConfigError(
                "budget.per_leg_ceiling_usd must be a non-negative number "
                "(0 disables the ceiling)"
            )
        cfg.per_leg_ceiling_usd = float(value)

    overrides = raw.get("type_ceilings", {}) or {}
    if not isinstance(overrides, dict):
        raise ConfigError(
            "budget.type_ceilings must be a mapping of assignment type → USD ceiling"
        )
    parsed: dict[str, float] = {}
    for type_name, value in overrides.items():
        if not isinstance(type_name, str) or not type_name:
            raise ConfigError("budget.type_ceilings keys must be assignment type names")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ConfigError(
                f"budget.type_ceilings[{type_name!r}] must be a non-negative "
                "number (0 disables the ceiling for that type)"
            )
        parsed[type_name] = float(value)
    cfg.type_ceilings = parsed

    return cfg


# #1628: (field name, minimum) for every numeric knob in the `health:` block.
# A single table rather than a per-field branch, because the whole point of
# the block is that adding a check adds a threshold — and if adding one meant
# hand-writing another eight-line validator, the "adding a check touches one
# file" property would rot on the config side instead.
_HEALTH_FLOAT_FIELDS: dict[str, float] = {
    "disk_warn_free_pct": 0.0,
    "disk_crit_free_pct": 0.0,
    "cargo_target_warn_gb": 0.0,
    "cargo_target_crit_gb": 0.0,
    "cargo_scan_budget_secs": 0.0,
    "worktree_stale_hours": 0.0,
    "index_lock_stale_minutes": 0.0,
    "network_timeout_secs": 0.0,
    "graph_stale_warn_hours": 0.0,
    "graph_stale_crit_hours": 0.0,
    "plan_usage_warn_pct": 0.0,
    "plan_usage_crit_pct": 0.0,
    "webapp_build_heartbeat_warn_minutes": 0.0,
    "webapp_build_heartbeat_crit_minutes": 0.0,
    "pr_churn_window_hours": 0.0,
    "config_drift_crit_hours": 0.0,
    # Unlike every other entry above, `0` is not "disabled" for these two —
    # `sustained_cpu_percent: 0` makes every sample "hot" (cpu_percent is
    # never negative) and `sustained_cpu_window_hours: 0` makes any history
    # at all "enough span", so either one at 0 is an instant fleet-wide CRIT
    # rather than a no-op. Floor both above zero instead of at it.
    "sustained_cpu_percent": 1.0,
    "sustained_cpu_window_hours": 0.1,
}
_HEALTH_INT_FIELDS: tuple[str, ...] = (
    "worktree_warn_count",
    "worktree_crit_count",
    "agent_version_warn_behind",
    "agent_version_crit_behind",
    "pr_churn_crit_count",
)
_HEALTH_STR_LIST_FIELDS: tuple[str, ...] = (
    "disabled_checks",
    "disk_paths",
    "cargo_target_extra_dirs",
    "spawned_coord_units",
)
# Path-ish overrides: a string, or null to mean "use the documented default".
# Table-driven for the same reason as the numeric fields above — a new deploy
# lane should not need its own hand-written eight-line validator.
_HEALTH_OPT_STR_FIELDS: tuple[str, ...] = (
    "agent_venv_python",
    "cli_venv_python",
    "tui_binary_path",
    "tui_source_dir",
    "coord_tui_checkout",
    "deploy_dir",
    "systemd_user_dir",
    "webapp_dist_path",
    "webapp_source_dir",
    "webapp_build_heartbeat_path",
    "coord_web_checkout",
)
# Pairs that must not be inverted.  A config where warn is stricter than crit
# silently makes the crit level unreachable — the check keeps reporting WARN
# for a machine that is actually on fire, which is exactly the failure this
# milestone exists to prevent.  Reject it at load rather than at 3am.
_HEALTH_ORDERED_PAIRS: tuple[tuple[str, str, str], ...] = (
    # (warn_field, crit_field, direction) — "asc": crit must be >= warn.
    ("cargo_target_warn_gb", "cargo_target_crit_gb", "asc"),
    ("graph_stale_warn_hours", "graph_stale_crit_hours", "asc"),
    ("plan_usage_warn_pct", "plan_usage_crit_pct", "asc"),
    ("worktree_warn_count", "worktree_crit_count", "asc"),
    ("agent_version_warn_behind", "agent_version_crit_behind", "asc"),
    (
        "webapp_build_heartbeat_warn_minutes",
        "webapp_build_heartbeat_crit_minutes",
        "asc",
    ),
    # Disk thresholds are *headroom* percentages, so crit must be the lower
    # number: warn at 15% free, crit at 7% free.
    ("disk_warn_free_pct", "disk_crit_free_pct", "desc"),
)


def _parse_health(raw: Any) -> HealthConfig:
    """Parse the optional ``health:`` block from coordinator.yml (#1628).

    An absent block returns :class:`HealthConfig` defaults — the thresholds
    that would have fired on the 2026-07-30 incidents.
    """
    if raw is None:
        return HealthConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'health' must be a mapping")

    cfg = HealthConfig()
    known = {f.name for f in fields(HealthConfig)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(
            f"unknown health option(s): {', '.join(unknown)} "
            f"(valid: {', '.join(sorted(known))})"
        )

    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise ConfigError("health.enabled must be a boolean")
        cfg.enabled = raw["enabled"]

    for key in _HEALTH_OPT_STR_FIELDS:
        if key in raw:
            value = raw[key]
            if value is not None and not isinstance(value, str):
                raise ConfigError(f"health.{key} must be a string or null")
            # An empty/whitespace string is an operator typo, not "disabled":
            # accepting it would silently resolve the lane to the CWD.
            if isinstance(value, str) and not value.strip():
                raise ConfigError(f"health.{key} must be a non-empty string or null")
            setattr(cfg, key, value.strip() if isinstance(value, str) else None)

    if "pypi_index_url" in raw:
        value = raw["pypi_index_url"]
        if not isinstance(value, str) or not value.strip():
            raise ConfigError("health.pypi_index_url must be a non-empty string")
        # Canonicalise the trailing slash here so the value that ends up in
        # the check's reported `values["index_url"]` is the same string
        # whichever way the operator wrote it.
        cfg.pypi_index_url = value.strip().rstrip("/")

    for key in _HEALTH_STR_LIST_FIELDS:
        if key in raw:
            value = raw[key]
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ConfigError(f"health.{key} must be a list of strings")
            setattr(cfg, key, list(value))

    for key, minimum in _HEALTH_FLOAT_FIELDS.items():
        if key in raw:
            value = raw[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"health.{key} must be a number")
            if value < minimum:
                raise ConfigError(f"health.{key} must be >= {minimum}")
            if key.endswith("_pct") and value > 100:
                raise ConfigError(f"health.{key} must be between 0 and 100")
            setattr(cfg, key, float(value))

    for key in _HEALTH_INT_FIELDS:
        if key in raw:
            value = raw[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ConfigError(f"health.{key} must be a non-negative integer")
            setattr(cfg, key, value)

    for warn_key, crit_key, direction in _HEALTH_ORDERED_PAIRS:
        warn_value = getattr(cfg, warn_key)
        crit_value = getattr(cfg, crit_key)
        inverted = crit_value < warn_value if direction == "asc" else crit_value > warn_value
        if inverted:
            relation = ">=" if direction == "asc" else "<="
            raise ConfigError(
                f"health.{crit_key} ({crit_value}) must be {relation} "
                f"health.{warn_key} ({warn_value}) — otherwise the crit level "
                f"is unreachable and a failing machine only ever reports WARN"
            )

    return cfg


#: Transports `notifications.transport` accepts.  Adding one here is not
#: enough — `coord.notifier.transport.build_transport` must know it too.
_NOTIFICATION_TRANSPORTS = ("ntfy", "none")

_NOTIFICATIONS_STR_FIELDS = ("ntfy_url", "ntfy_topic", "ntfy_token", "web_base_url")
_NOTIFICATIONS_FLOAT_FIELDS: dict[str, tuple[float, float | None]] = {
    # name -> (minimum, maximum or None)
    "timeout_secs": (0.1, 120.0),
    "urgent_ttl_hours": (0.1, 24.0 * 14),
    "percentile": (50.0, 100.0),
    "silence_fraction": (0.05, 10.0),
    "stall_grace_mins": (0.0, 24.0 * 60),
}


def _parse_notifications(raw: Any) -> NotificationsConfig:
    """Parse the optional ``notifications:`` block from coordinator.yml (#1632).

    An absent block returns a **disabled** :class:`NotificationsConfig` —
    unchanged behaviour for every existing deployment.
    """
    if raw is None:
        return NotificationsConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'notifications' must be a mapping")

    cfg = NotificationsConfig()
    known = {f.name for f in fields(NotificationsConfig)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(
            f"unknown notifications option(s): {', '.join(unknown)} "
            f"(valid: {', '.join(sorted(known))})"
        )

    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise ConfigError("notifications.enabled must be a boolean")
        cfg.enabled = raw["enabled"]

    if "transport" in raw:
        value = raw["transport"]
        if value not in _NOTIFICATION_TRANSPORTS:
            raise ConfigError(
                f"notifications.transport must be one of "
                f"{', '.join(_NOTIFICATION_TRANSPORTS)}, got {value!r}"
            )
        cfg.transport = value

    for key in _NOTIFICATIONS_STR_FIELDS:
        if key in raw:
            value = raw[key]
            if value is not None and not isinstance(value, str):
                raise ConfigError(f"notifications.{key} must be a string or null")
            # An empty string is an operator typo, not "unset": accepting it
            # would produce an ntfy URL like "/topic" and a silent 404 on
            # every send, which is the hardest possible failure to notice on
            # a channel whose healthy state is silence.
            if isinstance(value, str) and not value.strip():
                raise ConfigError(f"notifications.{key} must be a non-empty string or null")
            setattr(cfg, key, value.strip().rstrip("/") if isinstance(value, str) else None)

    if "min_samples" in raw:
        value = raw["min_samples"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 2:
            raise ConfigError(
                "notifications.min_samples must be an integer >= 2 — a baseline "
                "derived from a population of one is not a baseline"
            )
        cfg.min_samples = value

    for key, (minimum, maximum) in _NOTIFICATIONS_FLOAT_FIELDS.items():
        if key in raw:
            value = raw[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"notifications.{key} must be a number")
            if value < minimum or (maximum is not None and value > maximum):
                bound = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
                raise ConfigError(f"notifications.{key} must be {bound}")
            setattr(cfg, key, float(value))

    if "cold_ceiling_mins" in raw:
        value = raw["cold_ceiling_mins"]
        if not isinstance(value, dict):
            raise ConfigError(
                "notifications.cold_ceiling_mins must be a mapping of "
                "assignment type -> minutes"
            )
        ceilings: dict[str, float] = {}
        for atype, minutes in value.items():
            if not isinstance(atype, str) or not atype.strip():
                raise ConfigError(
                    "notifications.cold_ceiling_mins keys must be assignment "
                    "type names (strings)"
                )
            if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes <= 0:
                raise ConfigError(
                    f"notifications.cold_ceiling_mins[{atype!r}] must be a positive number "
                    "of minutes"
                )
            ceilings[atype.strip()] = float(minutes)
        cfg.cold_ceiling_mins = ceilings

    cfg.quiet_hours = _parse_quiet_hours_block(
        raw.get("quiet_hours"), prefix="notifications.quiet_hours"
    )

    if cfg.enabled and cfg.transport == "ntfy" and not (cfg.ntfy_url and cfg.ntfy_topic):
        raise ConfigError(
            "notifications.enabled is true with transport 'ntfy' but "
            "ntfy_url/ntfy_topic are not both set — a notifier that silently "
            "delivers nothing is indistinguishable from a healthy fleet, which "
            "is the one failure this feature exists to prevent"
        )

    return cfg


def _parse_ci_store(raw: Any) -> CiStoreConfig:
    if raw is None:
        return CiStoreConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'ci_store' must be a mapping")

    cfg = CiStoreConfig()
    if "type" in raw:
        value = raw["type"]
        if not isinstance(value, str) or value not in ("github", "gitlab", "none"):
            raise ConfigError("ci_store.type must be one of: github, gitlab, none")
        cfg.type = value
    if "host" in raw:
        value = raw["host"]
        if not isinstance(value, str) or not value:
            raise ConfigError("ci_store.host must be a non-empty string")
        cfg.host = value
    if "token_env" in raw:
        value = raw["token_env"]
        if not isinstance(value, str) or not value:
            raise ConfigError("ci_store.token_env must be a non-empty string")
        cfg.token_env = value
    return cfg


def _parse_store(raw: Any) -> StoreConfig:
    if raw is None:
        return StoreConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'store' must be a mapping")

    cfg = StoreConfig()
    if "backend" in raw:
        value = raw["backend"]
        if not isinstance(value, str) or value not in (DIALECT_SQLITE, DIALECT_POSTGRES):
            raise ConfigError(
                f"store.backend must be one of: {DIALECT_SQLITE}, {DIALECT_POSTGRES}"
            )
        cfg.backend = value
    if "dsn" in raw:
        value = raw["dsn"]
        if value is not None and (not isinstance(value, str) or not value):
            raise ConfigError("store.dsn must be a non-empty string (or omitted)")
        cfg.dsn = value
    if cfg.backend == DIALECT_POSTGRES and not cfg.dsn:
        raise ConfigError("store.dsn is required when store.backend is 'postgres'")
    return cfg


def _parse_merge(raw: Any) -> MergeConfig:
    """Parse the optional ``merge:`` block from coordinator.yml.

    An absent block returns ``MergeConfig()`` — ``auto_drain=False`` —
    preserving existing behaviour: the daemon never merges automatically.
    """
    if raw is None:
        return MergeConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'merge' must be a mapping")

    cfg = MergeConfig()
    if "auto_drain" in raw:
        value = raw["auto_drain"]
        if not isinstance(value, bool):
            raise ConfigError("merge.auto_drain must be a boolean")
        cfg.auto_drain = value
    if "max_per_tick" in raw:
        value = raw["max_per_tick"]
        if not isinstance(value, int) or value < 0:
            raise ConfigError("merge.max_per_tick must be a non-negative integer")
        cfg.max_per_tick = value
    if "auto_reap_merged" in raw:
        value = raw["auto_reap_merged"]
        if not isinstance(value, bool):
            raise ConfigError("merge.auto_reap_merged must be a boolean")
        cfg.auto_reap_merged = value
    if "sibling_overlap_aging_hours" in raw:
        value = raw["sibling_overlap_aging_hours"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ConfigError(
                "merge.sibling_overlap_aging_hours must be a non-negative number"
            )
        cfg.sibling_overlap_aging_hours = float(value)
    if "auto_revalidate" in raw:
        value = raw["auto_revalidate"]
        if not isinstance(value, bool):
            raise ConfigError("merge.auto_revalidate must be a boolean")
        cfg.auto_revalidate = value
    if "auto_revalidate_max_batch" in raw:
        value = raw["auto_revalidate_max_batch"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(
                "merge.auto_revalidate_max_batch must be a positive integer"
            )
        cfg.auto_revalidate_max_batch = value
    return cfg


def _parse_propagation(raw: Any) -> PropagationConfig:
    """Parse the optional ``propagation:`` block from coordinator.yml (#2583).

    An absent block returns ``PropagationConfig()`` — ``min_releases_behind=1``
    — preserving existing behaviour: `coord release propagate` and `coord
    release nightly-window` act on any delta at all, exactly as before this
    gate existed.
    """
    if raw is None:
        return PropagationConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'propagation' must be a mapping")

    known = {f.name for f in fields(PropagationConfig)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(
            f"unknown propagation option(s): {', '.join(unknown)} "
            f"(valid: {', '.join(sorted(known))})"
        )

    cfg = PropagationConfig()
    if "min_releases_behind" in raw:
        value = raw["min_releases_behind"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(
                "propagation.min_releases_behind must be an integer >= 1"
            )
        cfg.min_releases_behind = value
    return cfg


_RELEASE_GATE_BUGBASH_VALUES = ("required", "off")


def _parse_release_gate(raw: Any, repo_names: set[str]) -> ReleaseGateConfig:
    """Parse the ``release_gate:`` block (#3488, opt-in cross-platform
    release gate). Absent entirely -> no repo has one, matching
    ``_parse_acceptance``'s own "absent means nothing is sealed/gated"
    stance — this is opt-in per repo, never a default every app inherits.
    """
    if raw is None:
        return ReleaseGateConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'release_gate' must be a mapping of repo name -> gate config")

    repos: dict[str, ReleaseGateRepoConfig] = {}
    for repo_name, entry in raw.items():
        if repo_name not in repo_names:
            raise ConfigError(
                f"release_gate references unknown repo {repo_name!r} — "
                "it must match a name under 'repos:'"
            )
        if not isinstance(entry, dict):
            raise ConfigError(f"release_gate[{repo_name!r}] must be a mapping")

        known = {"lanes", "bugbash", "nightly", "nightly_artifacts"}
        unknown = sorted(set(entry) - known)
        if unknown:
            raise ConfigError(
                f"release_gate[{repo_name!r}]: unknown option(s) {', '.join(unknown)} "
                f"(valid: {', '.join(sorted(known))})"
            )

        lanes_raw = entry.get("lanes", []) or []
        if not isinstance(lanes_raw, list) or not all(
            isinstance(x, str) and x for x in lanes_raw
        ):
            raise ConfigError(
                f"release_gate[{repo_name!r}].lanes must be a list of non-empty strings"
            )

        bugbash_raw = entry.get("bugbash", "off")
        if bugbash_raw not in _RELEASE_GATE_BUGBASH_VALUES:
            raise ConfigError(
                f"release_gate[{repo_name!r}].bugbash must be one of "
                f"{_RELEASE_GATE_BUGBASH_VALUES!r}, got {bugbash_raw!r}"
            )

        # #3652: `nightly: required|off` mirrors `bugbash` exactly — the
        # real-platform nightly smoke runner's own per-repo gate.
        nightly_raw = entry.get("nightly", "off")
        if nightly_raw not in _RELEASE_GATE_BUGBASH_VALUES:
            raise ConfigError(
                f"release_gate[{repo_name!r}].nightly must be one of "
                f"{_RELEASE_GATE_BUGBASH_VALUES!r}, got {nightly_raw!r}"
            )
        nightly_required = nightly_raw == "required"

        nightly_artifacts_raw = entry.get("nightly_artifacts", []) or []
        if not isinstance(nightly_artifacts_raw, list) or not all(
            isinstance(x, str) and x for x in nightly_artifacts_raw
        ):
            raise ConfigError(
                f"release_gate[{repo_name!r}].nightly_artifacts must be a list "
                "of non-empty strings"
            )
        if nightly_required and not nightly_artifacts_raw:
            # #2096: `nightly: required` with no named artifacts could never
            # observe anything either — same vacuous-pass trap as the
            # lanes/bugbash check below, called out separately because it's
            # easy to set `nightly: required` and forget the artifact list.
            raise ConfigError(
                f"release_gate[{repo_name!r}].nightly_artifacts must be "
                "non-empty when nightly: required is set — a nightly gate "
                "with no named artifacts can never observe a failure"
            )
        if nightly_artifacts_raw and not nightly_required:
            raise ConfigError(
                f"release_gate[{repo_name!r}].nightly_artifacts is set but "
                "nightly: required is not — either set nightly: required or "
                "remove nightly_artifacts"
            )

        if not lanes_raw and bugbash_raw != "required" and not nightly_required:
            # #2096: a gate declared over zero lanes AND no bugbash/nightly
            # requirement can never observe a failure — it would always
            # report a vacuous pass. Reject it at parse time rather than
            # let an operator believe a repo is gated when it cannot
            # actually fail on anything. A lanes-less gate that still
            # requires bugbash and/or nightly is fine — `evaluate_release_
            # gate` can still fail it on a red/unverified run — so that
            # combination is allowed through.
            raise ConfigError(
                f"release_gate[{repo_name!r}].lanes must be non-empty unless "
                "bugbash: required and/or nightly: required is set — a repo "
                "opted into the release gate must be able to observe at "
                "least one failure"
            )

        repos[repo_name] = ReleaseGateRepoConfig(
            lanes=list(lanes_raw),
            bugbash_required=(bugbash_raw == "required"),
            nightly_required=nightly_required,
            nightly_artifacts=list(nightly_artifacts_raw),
        )

    return ReleaseGateConfig(repos=repos)


def _parse_milestone(raw: Any) -> MilestoneConfig:
    """Parse the optional ``milestone:`` block from coordinator.yml.

    An absent block returns ``MilestoneConfig()`` — ``auto_dispatch=False`` —
    preserving existing behaviour: the daemon never auto-drains a milestone's
    work order; `coord milestone dispatch` still dispatches the ready
    frontier once per invocation.
    """
    if raw is None:
        return MilestoneConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'milestone' must be a mapping")

    cfg = MilestoneConfig()
    if "auto_dispatch" in raw:
        value = raw["auto_dispatch"]
        if not isinstance(value, bool):
            raise ConfigError("milestone.auto_dispatch must be a boolean")
        cfg.auto_dispatch = value
    return cfg


_VALID_AUDIT_LEVELS = ("business", "operational")


def _parse_audit(raw: Any) -> AuditConfig:
    """Parse the optional ``audit:`` block from coordinator.yml (#1036/#1038).

    An absent block returns ``AuditConfig()`` — ``max_rows=0`` (unlimited)
    and ``level="operational"`` — preserving existing behaviour:
    ``coord.audit.record_audit`` never trims and captures both tiers.
    """
    if raw is None:
        return AuditConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'audit' must be a mapping")

    cfg = AuditConfig()
    if "max_rows" in raw:
        value = raw["max_rows"]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ConfigError("audit.max_rows must be a non-negative integer")
        cfg.max_rows = value
    if "level" in raw:
        value = raw["level"]
        if not isinstance(value, str) or value not in _VALID_AUDIT_LEVELS:
            raise ConfigError(
                f"audit.level must be one of {_VALID_AUDIT_LEVELS!r}, got {value!r}"
            )
        cfg.level = value
    if "operational_retention_days" in raw:
        value = raw["operational_retention_days"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ConfigError(
                "audit.operational_retention_days must be a non-negative number"
            )
        cfg.operational_retention_days = float(value)
    return cfg


def _parse_forge_availability(raw: Any) -> ForgeAvailabilityConfig:
    """Parse the optional ``forge_availability:`` block (#3469).

    An absent block returns ``ForgeAvailabilityConfig()`` — the new 30-day
    default, itself a deliberate change from the pre-#3469 hardcoded 90-day
    retention (see that dataclass's docstring for the measured why).
    """
    if raw is None:
        return ForgeAvailabilityConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'forge_availability' must be a mapping")

    cfg = ForgeAvailabilityConfig()
    if "retention_days" in raw:
        value = raw["retention_days"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError("forge_availability.retention_days must be a positive number")
        cfg.retention_days = float(value)
    return cfg


_PRICING_RATE_FIELDS = ("input", "output", "cache_read", "cache_creation")


def _parse_pricing(raw: Any) -> PricingConfig:
    """Parse the optional ``pricing:`` block from coordinator.yml (#1118).

    An absent block returns ``PricingConfig()`` — the built-in sonnet/opus/
    haiku defaults from :func:`_default_pricing`. Each entry under
    ``pricing:`` overrides or extends a canonical model key; unspecified
    rate fields on an *existing* key (e.g. ``opus``) keep the built-in
    default rather than being zeroed, so an operator can bump just
    ``pricing.opus.output`` without restating the other three rates. A
    wholly new model key starts from ``ModelRates()`` (all zero) and is
    filled in from whatever fields are given.
    """
    models = _default_pricing()
    if raw is None:
        return PricingConfig(models=models)
    if not isinstance(raw, dict):
        raise ConfigError("'pricing' must be a mapping of model name -> rates")

    for model_key, entry in raw.items():
        if not isinstance(model_key, str) or not model_key:
            raise ConfigError("pricing keys must be non-empty strings")
        if not isinstance(entry, dict):
            raise ConfigError(f"pricing[{model_key!r}] must be a mapping")

        base = models.get(model_key, ModelRates())
        rates = ModelRates(
            input=base.input,
            output=base.output,
            cache_read=base.cache_read,
            cache_creation=base.cache_creation,
        )
        for rate_field in _PRICING_RATE_FIELDS:
            if rate_field not in entry:
                continue
            value = entry[rate_field]
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
                raise ConfigError(
                    f"pricing[{model_key!r}].{rate_field} must be a non-negative number"
                )
            setattr(rates, rate_field, float(value))
        models[model_key] = rates

    return PricingConfig(models=models)


def _parse_reporting(raw: Any) -> ReportingConfig:
    """Parse the optional ``reporting:`` block from coordinator.yml (#3471).

    An absent block returns ``ReportingConfig()`` — ``cost_basis:
    "api_equivalent"``, the honest default for a subscription fleet.
    """
    if raw is None:
        return ReportingConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'reporting' must be a mapping")

    cfg = ReportingConfig()
    if "cost_basis" in raw:
        value = raw["cost_basis"]
        if not isinstance(value, str) or value not in COST_BASIS_CHOICES:
            raise ConfigError(
                "reporting.cost_basis must be one of: "
                + ", ".join(COST_BASIS_CHOICES)
            )
        cfg.cost_basis = value
    if "public" in raw:
        public_raw = raw["public"]
        if public_raw is None:
            public_raw = {}
        if not isinstance(public_raw, dict):
            raise ConfigError("'reporting.public' must be a mapping")
        allowlist = public_raw.get("allowlist_repos", [])
        if allowlist is None:
            allowlist = []
        if not isinstance(allowlist, list) or not all(
            isinstance(x, str) for x in allowlist
        ):
            raise ConfigError(
                "reporting.public.allowlist_repos must be a list of repo names"
            )
        cfg.public = PublicReportingConfig(allowlist_repos=tuple(allowlist))
    return cfg


_ENV_VAR_RE = re.compile(r"\$\{([^}]+)\}")


def _expand_env_vars(value: str) -> str:
    """Expand ``${VAR}`` placeholders in *value* using :data:`os.environ`.

    Unset variables are left as-is (e.g. ``${MISSING}`` stays
    ``"${MISSING}"``).  Only ``${VAR}`` syntax is supported — bare ``$VAR``
    is not expanded.
    """

    def _replace(m: re.Match) -> str:  # type: ignore[type-arg]
        var = m.group(1)
        return os.environ.get(var, m.group(0))

    return _ENV_VAR_RE.sub(_replace, value)


def has_unexpanded_env_var(value: str | None) -> bool:
    """Whether *value* still contains an unexpanded ``${VAR}`` placeholder.

    #2336: :func:`_expand_env_vars` leaves an unset variable's placeholder
    untouched — ``${MISSING}`` stays the literal string ``"${MISSING}"`` —
    so a plain ``bool(value)`` check on the *result* can't tell "this
    resolved to a real secret" from "the env var was never set in this
    process's environment": both are non-empty strings. This is the
    "actually resolved" check the config's own env-var expansion needs a
    caller to run afterward — e.g. ``coord portal status``'s
    ``credentials_set`` used to report ``true`` for
    ``portal.bridge_client_id: "${BRIDGE_CLIENT_ID}"`` even when
    ``BRIDGE_CLIENT_ID`` was never exported into the shell the command ran
    in, which read as "credentials fine" while troubleshooting what was
    actually a missing-env-var problem.

    ``None`` is treated as not-a-placeholder (``False``) — an unset field is
    a separate "not configured" state, distinct from "configured but the
    env var didn't resolve".
    """
    if value is None:
        return False
    return bool(_ENV_VAR_RE.search(value))


#: Matches exactly what opencode's own ``OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX``
#: parser (#2321) accepts as a *string form* of a number: one or more ASCII
#: digits, nothing else — no sign, no decimal point, no whitespace, no
#: underscore digit-grouping. Combined with the ``> 0`` check below this
#: mirrors opencode's own rule (integer, ``> 0``) closely enough to reject
#: every value opencode is documented to silently discard: ``"131072 "``
#: (trailing whitespace), ``"131_072"`` (underscore grouping — Python's
#: ``int()`` would accept this but JS ``Number()`` coercion does not),
#: ``"0"`` (fails ``> 0``), ``"1.5"`` (decimal point), and ``"unlimited"``
#: (non-numeric).
_OPENCODE_OUTPUT_TOKEN_MAX_RE = re.compile(r"[0-9]+")

#: The env var name gated by :data:`_OPENCODE_OUTPUT_TOKEN_MAX_RE` — kept as
#: a constant rather than a literal so config.py and opencode.py can be
#: grepped for the exact same string (deliberately NOT imported from
#: coord.providers.opencode: config.py must not depend on provider modules).
OPENCODE_OUTPUT_TOKEN_MAX_ENV_VAR = "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"


def _validate_opencode_output_token_max_env(value: str, *, context: str) -> None:
    """Reject an ``OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX`` override that
    opencode's own parser would silently discard (#2321).

    opencode's env-var parser demands an integer ``> 0``; anything else
    (a non-numeric string, a decimal, a value with surrounding whitespace
    or underscore digit-grouping, zero or negative) maps to ``undefined``
    internally, which silently restores opencode's 32,000-token default
    with **no warning anywhere** — exactly the failure mode #2321 exists
    to end. Config-parse time is the only point where "silently reverted
    to 32,000" can be turned into a loud, actionable error instead of a
    truncated worker run discovered hours later.

    Raises:
        ConfigError: when *value* is not a bare positive-integer string.
    """
    if not _OPENCODE_OUTPUT_TOKEN_MAX_RE.fullmatch(value) or int(value) <= 0:
        raise ConfigError(
            f"{context} must be a positive integer string with no "
            "surrounding whitespace, sign, decimal point, or underscores "
            "(opencode's OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX parser "
            "silently discards anything else and reverts to its 32000 "
            f"default) — got {value!r}"
        )


_PORTAL_PLAIN_STR_FIELDS = ("base_url",)
_PORTAL_SECRET_STR_FIELDS = ("bridge_client_id", "bridge_client_secret")


def _parse_portal(raw: Any, repo_names: set[str] | None = None) -> PortalConfig:
    """Parse the optional ``portal:`` block from coordinator.yml (#2179).

    An absent block returns a **disabled** :class:`PortalConfig` — unchanged
    behaviour for every existing deployment, and the correct default until
    ``BRIDGE_CLIENT_ID``/``BRIDGE_CLIENT_SECRET`` exist in production.

    *repo_names* (ms-67 contract §2) is the set of configured ``repos[].name``
    that ``project_repos[*].repos`` entries are cross-checked against, the
    same way ``reviews.repo_overrides`` already is. ``None`` skips that one
    check (for callers that parse the block in isolation); every other
    validation still applies.
    """
    if raw is None:
        return PortalConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'portal' must be a mapping")

    cfg = PortalConfig()
    known = {f.name for f in fields(PortalConfig)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(
            f"unknown portal option(s): {', '.join(unknown)} "
            f"(valid: {', '.join(sorted(known))})"
        )

    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise ConfigError("portal.enabled must be a boolean")
        cfg.enabled = raw["enabled"]

    for key in _PORTAL_PLAIN_STR_FIELDS:
        if key in raw:
            value = raw[key]
            if value is not None and not isinstance(value, str):
                raise ConfigError(f"portal.{key} must be a string or null")
            if isinstance(value, str) and not value.strip():
                raise ConfigError(f"portal.{key} must be a non-empty string or null")
            setattr(cfg, key, value.strip().rstrip("/") if isinstance(value, str) else None)

    for key in _PORTAL_SECRET_STR_FIELDS:
        if key in raw:
            value = raw[key]
            if value is not None and not isinstance(value, str):
                raise ConfigError(f"portal.{key} must be a string or null")
            if isinstance(value, str):
                # ${VAR} expansion (mirrors providers.definitions[*].env) so the
                # real secret lives in the environment, never committed here —
                # coordinator.yml is public-repo-adjacent operator config, and
                # these two values are exactly what coord-portal is public
                # about NOT holding on its own side of the boundary.
                value = _expand_env_vars(value).strip()
                if not value:
                    raise ConfigError(f"portal.{key} must be a non-empty string or null")
            setattr(cfg, key, value if isinstance(value, str) else None)

    if "timeout_secs" in raw:
        value = raw["timeout_secs"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError("portal.timeout_secs must be a positive number")
        cfg.timeout_secs = float(value)

    if "max_retries" in raw:
        value = raw["max_retries"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError("portal.max_retries must be a non-negative integer")
        cfg.max_retries = value

    if "project_repos" in raw:
        cfg.project_repos = _parse_portal_project_repos(raw["project_repos"], repo_names)

    if "approval" in raw:
        cfg.approval = _parse_portal_approval(raw["approval"])

    if cfg.enabled and not (cfg.base_url and cfg.bridge_client_id and cfg.bridge_client_secret):
        # Half a credential is not a credential — coord-portal's
        # isBridgeAuthorized takes the identical position and fails closed on
        # exactly this. Refuse at parse time rather than 401-looping forever.
        raise ConfigError(
            "portal.enabled is true but base_url/bridge_client_id/bridge_client_secret "
            "are not all set"
        )

    return cfg


def _parse_portal_approval(raw: Any) -> PortalApprovalConfig:
    """Parse ``portal.approval`` — the draft gate's per-kind policy (#2903).

    ``None`` (key present but empty) and an absent key both mean
    :data:`DEFAULT_PORTAL_APPROVAL`. Anything present is merged OVER those
    defaults — see :class:`PortalApprovalConfig` for why merge and not
    replace. Every key must name a real outbox kind
    (:data:`PORTAL_OUTBOX_KINDS`) and every value must be a bool: a typo'd
    kind that parsed silently would read as "gated: no" and quietly send
    agent prose to a customer, which is precisely the outcome this block
    exists to prevent.
    """
    if raw is None:
        return PortalApprovalConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'portal.approval' must be a mapping of kind -> boolean")

    unknown = sorted(set(raw) - set(PORTAL_OUTBOX_KINDS))
    if unknown:
        raise ConfigError(
            f"unknown portal.approval kind(s): {', '.join(unknown)} "
            f"(valid: {', '.join(PORTAL_OUTBOX_KINDS)})"
        )

    kinds = dict(DEFAULT_PORTAL_APPROVAL)
    for kind, value in raw.items():
        if not isinstance(value, bool):
            raise ConfigError(f"portal.approval.{kind} must be a boolean")
        kinds[kind] = value
    return PortalApprovalConfig(kinds=kinds)


def _parse_portal_project_repos(
    raw: Any, repo_names: set[str] | None
) -> list[PortalProjectRepo]:
    """Parse ``portal.project_repos`` (ms-67 contract §2).

    Rejects at LOAD, never at use — the same posture every other
    ``portal.*`` field takes, and the reason
    :meth:`PortalConfig.repos_for_project` can promise never to raise.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError("portal.project_repos must be a list of mappings")

    parsed: list[PortalProjectRepo] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"portal.project_repos[{i}] must be a mapping")
        unknown = sorted(set(entry) - {"project_id", "repos"})
        if unknown:
            raise ConfigError(
                f"unknown portal.project_repos[{i}] option(s): {', '.join(unknown)} "
                "(valid: project_id, repos)"
            )
        project_id = entry.get("project_id")
        if not isinstance(project_id, str) or not project_id.strip():
            raise ConfigError(
                f"portal.project_repos[{i}].project_id must be a non-empty string"
            )
        project_id = project_id.strip()
        if project_id in seen:
            raise ConfigError(
                f"portal.project_repos has duplicate project_id {project_id!r}"
            )
        seen.add(project_id)

        repos_raw = entry.get("repos")
        if (
            not isinstance(repos_raw, list)
            or not repos_raw
            or not all(isinstance(r, str) and r.strip() for r in repos_raw)
        ):
            raise ConfigError(
                f"portal.project_repos[{i}].repos must be a non-empty list of repo names"
            )
        repos = [r.strip() for r in repos_raw]
        if repo_names is not None:
            unknown_repos = [r for r in repos if r not in repo_names]
            if unknown_repos:
                raise ConfigError(
                    f"portal.project_repos[{i}] ({project_id}) references unknown "
                    f"repos: {unknown_repos}"
                )
        parsed.append(PortalProjectRepo(project_id=project_id, repos=repos))
    return parsed


def _parse_providers(raw: Any) -> ProvidersConfig:
    """Parse the optional ``providers:`` block from coordinator.yml.

    An absent block returns ``ProvidersConfig()`` — ``default == "claude"``
    and an implicit ``"claude"`` definition present.  An explicit block may
    override ``default`` and/or add named definitions.  Values in
    ``definitions[*].env`` undergo ``${VAR}`` expansion against
    :data:`os.environ`.
    """
    if raw is None:
        return ProvidersConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'providers' must be a mapping")

    cfg = ProvidersConfig()

    if "default" in raw:
        value = raw["default"]
        if not isinstance(value, str) or not value:
            raise ConfigError("providers.default must be a non-empty string")
        cfg.default = value

    defs_raw = raw.get("definitions", {}) or {}
    if not isinstance(defs_raw, dict):
        raise ConfigError("providers.definitions must be a mapping")

    for def_name, def_raw in defs_raw.items():
        if not isinstance(def_name, str):
            raise ConfigError("providers.definitions keys must be strings")
        if not isinstance(def_raw, dict):
            raise ConfigError(
                f"providers.definitions[{def_name!r}] must be a mapping"
            )

        ptype = def_raw.get("type")
        if not ptype or not isinstance(ptype, str):
            raise ConfigError(
                f"providers.definitions[{def_name!r}].type is required (string)"
            )

        binary = def_raw.get("binary")
        if binary is not None and not isinstance(binary, str):
            raise ConfigError(
                f"providers.definitions[{def_name!r}].binary must be a string"
            )

        model = def_raw.get("model")
        if model is not None and not isinstance(model, str):
            raise ConfigError(
                f"providers.definitions[{def_name!r}].model must be a string"
            )

        attach_url = def_raw.get("attach_url")
        if attach_url is not None and not isinstance(attach_url, str):
            raise ConfigError(
                f"providers.definitions[{def_name!r}].attach_url must be a string"
            )

        env_raw = def_raw.get("env", {}) or {}
        if not isinstance(env_raw, dict):
            raise ConfigError(
                f"providers.definitions[{def_name!r}].env must be a mapping"
            )
        for k, v in env_raw.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise ConfigError(
                    f"providers.definitions[{def_name!r}].env must map strings to strings"
                )
        # Expand ${VAR} in env values.
        env: dict[str, str] = {k: _expand_env_vars(v) for k, v in env_raw.items()}

        # #2321: an operator override of opencode's output-token-cap knob
        # must be a value opencode's own parser will actually honour — see
        # _validate_opencode_output_token_max_env for why a bad value here
        # (e.g. a trailing space) is worse than a normal type error: it
        # doesn't fail, it silently reverts to the 32000 default.
        if OPENCODE_OUTPUT_TOKEN_MAX_ENV_VAR in env:
            _validate_opencode_output_token_max_env(
                env[OPENCODE_OUTPUT_TOKEN_MAX_ENV_VAR],
                context=(
                    f"providers.definitions[{def_name!r}].env"
                    f"[{OPENCODE_OUTPUT_TOKEN_MAX_ENV_VAR!r}]"
                ),
            )

        extra_args_raw = def_raw.get("extra_args", []) or []
        if not isinstance(extra_args_raw, list) or not all(
            isinstance(a, str) for a in extra_args_raw
        ):
            raise ConfigError(
                f"providers.definitions[{def_name!r}].extra_args must be a list of strings"
            )
        extra_args: list[str] = list(extra_args_raw)

        cfg.definitions[def_name] = ProviderDef(
            type=ptype,
            binary=binary,
            model=model,
            attach_url=attach_url,
            env=env,
            extra_args=extra_args,
        )

    # Belt-and-suspenders: ProvidersConfig.__post_init__ already
    # materialises the implicit "claude" entry when ProvidersConfig() is
    # constructed above (line ~904), so this branch is unreachable under
    # current code.  Kept as a guard against future refactors that might
    # construct ProvidersConfig differently (e.g. via dict-update or
    # bypassing __post_init__ with object.__new__) — the invariant
    # "definitions always contains 'claude'" is load-bearing for
    # resolve_provider_name() callers that look up the definition
    # without checking presence first.
    if "claude" not in cfg.definitions:
        cfg.definitions["claude"] = ProviderDef(type="claude")

    # #1889: providers.labels — an issue-level lever mirroring
    # models.labels (label name -> provider name), parsed AFTER
    # cfg.definitions above so it can be validated against the very
    # registry it references. Validated at parse time, the same pattern
    # reviews.provider uses (#1811) — an unknown provider name here is a
    # config-load error, not a dispatch-time surprise discovered at 2am.
    labels_raw = raw.get("labels", {}) or {}
    if not isinstance(labels_raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in labels_raw.items()
    ):
        raise ConfigError(
            "providers.labels must be a mapping of label name → provider name"
        )
    unknown_providers = sorted(set(labels_raw.values()) - set(cfg.definitions))
    if unknown_providers:
        raise ConfigError(
            f"providers.labels references unknown provider(s): {unknown_providers}"
        )
    cfg.labels = dict(labels_raw)

    return cfg


def _validate_dependencies(repos: list[Repo]) -> None:
    from coord.deps import detect_cycles

    repo_names = {r.name for r in repos}
    for r in repos:
        unknown = [d for d in r.depends_on if d not in repo_names]
        if unknown:
            raise ConfigError(
                f"repo {r.name!r} depends_on unknown repos: {unknown}"
            )
        if r.name in r.depends_on:
            raise ConfigError(f"repo {r.name!r} cannot depend on itself")

        # #268: reference_repos go through the same name-resolution as
        # depends_on but DO NOT feed into the cycle detector — the
        # intent is precisely to allow back-references (vimcode →
        # quadraui in depends_on; quadraui → vimcode in reference_repos)
        # that would be cycles if treated as build deps.
        unknown_ref = [r2 for r2 in r.reference_repos if r2 not in repo_names]
        if unknown_ref:
            raise ConfigError(
                f"repo {r.name!r} reference_repos unknown repos: {unknown_ref}"
            )
        if r.name in r.reference_repos:
            raise ConfigError(
                f"repo {r.name!r} cannot reference itself"
            )

        # #4346: release_dependencies resolve names the same way, and stay
        # out of the cycle detector for the same reason as reference_repos.
        unknown_rel = [r2 for r2 in r.release_dependencies if r2 not in repo_names]
        if unknown_rel:
            raise ConfigError(
                f"repo {r.name!r} release_dependencies unknown repos: {unknown_rel}"
            )
        if r.name in r.release_dependencies:
            raise ConfigError(
                f"repo {r.name!r} cannot be its own release dependency"
            )

    cycles = detect_cycles(repos)
    if cycles:
        cycle_str = " → ".join(cycles[0])
        raise ConfigError(f"circular dependency detected: {cycle_str}")
