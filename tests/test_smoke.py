"""Tests for smoke-test orchestration (coord/smoke.py)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from coord.config import (
    Config,
    SmokeRule,
    SmokeStage,
    SmokeTestsConfig,
    load,
    native_execution_capability,
)
from coord.models import Assignment, Board, Machine, Repo
from coord.smoke import (
    ENVIRONMENTAL_SMOKE_MARKER,
    ENVIRONMENTAL_SMOKE_RETRY_BUDGET,
    MUTE_SMOKE_LEG_BUDGET,
    NO_SMOKE_VERDICT_MARKER,
    SMOKE_SYSTEM_PROMPT,
    TEST_DISPATCH_COMPLETION_WAIT_SECONDS,
    WORKTREE_COLLISION_SMOKE_MARKER,
    WORKTREE_COLLISION_SMOKE_WAIT_SECONDS,
    SmokeCommand,
    SmokePartition,
    UnroutableCapability,
    build_smoke_briefing,
    cancel_stale_smoke_legs,
    dispatch_pending_smoke,
    dispatch_smoke,
    environmental_smoke_legs,
    environmental_smoke_tally,
    finalize_smoke_fanout,
    match_rules,
    mute_smoke_legs,
    mute_smoke_tally,
    partition_capability_requirements,
    partition_command_stages,
    pick_smoke_machine,
    required_capabilities,
    resolve_rule_command,
    resolve_smoke_command,
    resolve_stage_command,
    smoke_leg_capabilities,
    smoke_leg_issue_title,
    unverified_native_capabilities,
    worktree_collision_smoke_reason,
    worktree_collision_smoke_wait,
)


# ── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture
def repo() -> Repo:
    return Repo(
        name="api", github="acme/api", depends_on=[], default_branch="main",
        test_command="make test",
    )


def _machine(name: str, host: str, *, caps: list[str], path: str = "/work/api") -> Machine:
    return Machine(
        name=name, host=host, capabilities=caps, repos=["api"],
        repo_paths={"api": path},
    )


@pytest.fixture
def gtk_and_server_config(repo: Repo) -> Config:
    return Config(
        repos=[repo],
        machines=[
            _machine("server", "server.tail", caps=["python"], path="/srv/api"),
            _machine("desktop-a", "desktop-a.tail", caps=["python", "gtk"], path="/d/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["src/tui_main/"], requires=["terminal"]),
            ],
        ),
    )


def _completed(
    *, machine: str = "server", branch: str = "issue-1-fix", repo: str = "api",
) -> Assignment:
    return Assignment(
        machine_name=machine,
        repo_name=repo,
        issue_number=287,
        issue_title="GTK key routing fix",
        briefing="Worker briefing",
        assignment_id="abc123",
        status="done",
        branch=branch,
        dispatched_at=0.0,
        finished_at=1.0,
        type="work",
    )


# ── Rule matching ───────────────────────────────────────────────────────────


def test_match_rules_returns_required_capabilities() -> None:
    rules = [
        SmokeRule(files=["src/gtk/"], requires=["gtk"]),
        SmokeRule(files=["src/tui_main/"], requires=["terminal"]),
    ]
    caps = match_rules(["src/gtk/window.c", "src/lib/util.c"], rules)
    assert caps == ["gtk"]


def test_match_rules_unions_caps_across_rules() -> None:
    rules = [
        SmokeRule(files=["src/gtk/"], requires=["gtk"]),
        SmokeRule(files=["src/tui_main/"], requires=["terminal"]),
    ]
    caps = match_rules(["src/gtk/a.c", "src/tui_main/b.c"], rules)
    assert set(caps) == {"gtk", "terminal"}


def test_match_rules_returns_empty_for_no_match() -> None:
    rules = [SmokeRule(files=["src/gtk/"], requires=["gtk"])]
    assert match_rules(["docs/README.md", "src/core/util.c"], rules) == []


def test_match_rules_deduplicates_capabilities() -> None:
    rules = [
        SmokeRule(files=["src/gtk/"], requires=["gtk"]),
        SmokeRule(files=["app/gtk_main.c"], requires=["gtk"]),
    ]
    caps = match_rules(["src/gtk/x.c", "app/gtk_main.c"], rules)
    assert caps == ["gtk"]


def test_match_rules_no_trailing_slash_matches_files_too() -> None:
    """A rule `src/gtk` (no slash) is the loose form — catches gtk_helpers.c."""
    rules = [SmokeRule(files=["src/gtk"], requires=["gtk"])]
    assert match_rules(["src/gtk_helpers.c"], rules) == ["gtk"]


def test_match_rules_suffix_wildcard_matches_at_any_depth() -> None:
    """#3233: `*.tf` is a suffix wildcard, not a directory prefix — terraform
    files aren't confined to one directory tree the way GTK/browser sources
    are, so a root-level and a deeply-nested `.tf` file must both match."""
    rules = [SmokeRule(files=["*.tf"], requires=["azure"])]
    caps = match_rules(["main.tf", "infra/network/subnet.tf"], rules)
    assert caps == ["azure"]


def test_match_rules_suffix_wildcard_does_not_match_other_extensions() -> None:
    rules = [SmokeRule(files=["*.tf"], requires=["azure"])]
    assert match_rules(["main.tfvars", "src/cli.py"], rules) == []


def test_match_rules_bare_star_is_never_a_suffix_wildcard() -> None:
    """A pattern of exactly `"*"` isn't treated specially — `pattern[1:]`
    would be empty and match everything, which is never what an explicit
    rule author meant."""
    rules = [SmokeRule(files=["*"], requires=["azure"])]
    assert match_rules(["anything.py"], rules) == []


# ── required_capabilities (#3351) ────────────────────────────────────────────
#
# `Repo.requires` (repo-wide, unconditional on touched files — vimcode's
# nvim-conformance oracle is the motivating case) UNION `match_rules`'s
# file-matched result. Both `dispatch_smoke` and `coord.dispatch.
# route_work_by_capability` call this ONE function (#2096) rather than each
# computing the union themselves.


def test_required_capabilities_includes_repo_requires_with_no_files_matched() -> None:
    """The whole point: a repo's `requires` must gate a leg even when the
    diff touches nothing any `capability_rules` entry matches — vimcode has
    no `capability_rules` entry of its own at all."""
    caps = required_capabilities(["nvim"], ["src/parser.rs"], [])
    assert caps == ["nvim"]


def test_required_capabilities_unions_repo_requires_and_matched_rules() -> None:
    rules = [SmokeRule(files=["src/gtk/"], requires=["gtk"])]
    caps = required_capabilities(["nvim"], ["src/gtk/window.c"], rules)
    assert set(caps) == {"nvim", "gtk"}


def test_required_capabilities_deduplicates_when_both_sides_agree() -> None:
    rules = [SmokeRule(files=["src/gtk/"], requires=["nvim"])]
    caps = required_capabilities(["nvim"], ["src/gtk/window.c"], rules)
    assert caps == ["nvim"]


def test_required_capabilities_empty_repo_requires_matches_match_rules_exactly() -> None:
    """A repo declaring no `requires` at all must behave exactly like
    `match_rules` alone — no regression for the overwhelming majority of
    repos that never set this field."""
    rules = [SmokeRule(files=["src/gtk/"], requires=["gtk"])]
    touched = ["src/gtk/window.c", "src/lib/util.c"]
    assert required_capabilities([], touched, rules) == match_rules(touched, rules)


def test_required_capabilities_returns_empty_when_neither_side_matches() -> None:
    assert required_capabilities([], ["docs/README.md"], []) == []


# ── Native-execution verification (#3455) ────────────────────────────────────
#
# quadraui#1077 / claude-coordinator#3455: `dell64` declared `windows` while
# its coord agent ran inside WSL (Linux). Its `windows` declaration has
# always only meant "some build for this succeeds here" — a WSL/Linux agent
# satisfies it exactly as readily as a real Windows box — so
# `#[cfg(target_os = "windows")]` tests compiled out and the Test stage
# reported `pass` for a failure that only exists on native hardware.


def test_unverified_native_capabilities_flags_bare_declaration() -> None:
    """`windows` alone (no paired `windows-native`) is unverified."""
    machine = _machine("dell64", "dell64.tail", caps=["gtk", "windows"])
    assert unverified_native_capabilities(
        ["gtk", "windows"], machine, native_execution_capabilities=["windows"],
    ) == ["windows"]


def test_unverified_native_capabilities_empty_when_native_declared() -> None:
    """A machine that ALSO declares `windows-native` is verified — the gate
    can pass, and must, when the operator states the fact honestly."""
    machine = _machine(
        "realwin", "realwin.tail", caps=["gtk", "windows", "windows-native"],
    )
    assert unverified_native_capabilities(
        ["gtk", "windows"], machine, native_execution_capabilities=["windows"],
    ) == []


def test_unverified_native_capabilities_ignores_non_native_only_caps() -> None:
    """A capability outside `native_execution_capabilities` (e.g. `gtk`)
    never needs a paired `-native` declaration — only #3455's own list does."""
    machine = _machine("desktop", "desktop.tail", caps=["gtk"])
    assert unverified_native_capabilities(
        ["gtk"], machine, native_execution_capabilities=["windows"],
    ) == []


def test_unverified_native_capabilities_empty_when_not_required_at_all() -> None:
    machine = _machine("server", "server.tail", caps=["python"])
    assert unverified_native_capabilities(
        [], machine, native_execution_capabilities=["windows"],
    ) == []


def test_unverified_native_capabilities_sorted_and_deduplicated_shape() -> None:
    """Two native-only caps required, neither declared natively — both come
    back, sorted (deterministic for a caller building a log/briefing line)."""
    machine = _machine("dell64", "dell64.tail", caps=["windows", "macos"])
    assert unverified_native_capabilities(
        ["macos", "windows"], machine,
        native_execution_capabilities=["windows", "macos"],
    ) == ["macos", "windows"]


def test_native_execution_capability_naming_convention() -> None:
    assert native_execution_capability("windows") == "windows-native"


# ── `native_unverified_for_verdict` (#3455 review) ───────────────────────────
#
# The review found the whole #3455 fix advisory-only: `coord.notify.
# _record_smoke_verdict`'s PASS branches never actually consulted
# `unverified_native_capabilities` at verdict-recording time, so a leg's
# recorded `test_confirmation` stayed exactly what it would have been before
# #3455 regardless of the machine. `native_unverified_for_verdict` is the
# composition `coord.notify._native_unverified_capabilities` now calls to
# close that gap — these tests pin its pure behaviour independent of the
# notify-side wiring (covered in tests/test_notify.py).


def test_native_unverified_for_verdict_flags_a_wsl_windows_machine(
    repo: Repo,
) -> None:
    from coord.smoke import native_unverified_for_verdict  # noqa: PLC0415

    repo = replace(repo, requires=["windows"])
    machine = _machine("dell64", "dell64.tail", caps=["gtk", "windows"])
    smoke_cfg = SmokeTestsConfig(native_execution_capabilities=["windows"])
    assert native_unverified_for_verdict(
        repo=repo, machine=machine, smoke_cfg=smoke_cfg, touched_files=["src/x.rs"],
    ) == ["windows"]


def test_native_unverified_for_verdict_empty_for_a_native_machine(
    repo: Repo,
) -> None:
    from coord.smoke import native_unverified_for_verdict  # noqa: PLC0415

    repo = replace(repo, requires=["windows"])
    machine = _machine(
        "realwin", "realwin.tail", caps=["gtk", "windows", "windows-native"],
    )
    smoke_cfg = SmokeTestsConfig(native_execution_capabilities=["windows"])
    assert native_unverified_for_verdict(
        repo=repo, machine=machine, smoke_cfg=smoke_cfg, touched_files=["src/x.rs"],
    ) == []


def test_native_unverified_for_verdict_empty_when_no_capability_required(
    repo: Repo,
) -> None:
    from coord.smoke import native_unverified_for_verdict  # noqa: PLC0415

    machine = _machine("dell64", "dell64.tail", caps=["gtk", "windows"])
    smoke_cfg = SmokeTestsConfig(native_execution_capabilities=["windows"])
    assert native_unverified_for_verdict(
        repo=repo, machine=machine, smoke_cfg=smoke_cfg, touched_files=["docs/x.md"],
    ) == []


def test_native_unverified_for_verdict_via_matched_capability_rule(
    repo: Repo,
) -> None:
    """A file-matched rule (not just `repo.requires`) also feeds the check —
    the same union `required_capabilities` computes for dispatch."""
    from coord.smoke import native_unverified_for_verdict  # noqa: PLC0415

    smoke_cfg = SmokeTestsConfig(
        capability_rules=[SmokeRule(files=["win/"], requires=["windows"])],
        native_execution_capabilities=["windows"],
    )
    machine = _machine("dell64", "dell64.tail", caps=["windows"])
    assert native_unverified_for_verdict(
        repo=repo, machine=machine, smoke_cfg=smoke_cfg,
        touched_files=["win/dialog.rs"],
    ) == ["windows"]


def test_build_smoke_briefing_flags_unverified_native_capability() -> None:
    """The briefing must say, explicitly, that a `pass` on this leg would not
    be Windows-verified — never let the worker print a bare `SMOKE: pass`
    indistinguishable from a real Windows run."""
    briefing = build_smoke_briefing(
        repo_github="acme/quadraui",
        repo_name="quadraui",
        branch="issue-1-fix",
        issue_number=1077,
        issue_title="Windows dialog fix",
        smoke_command="cargo test -p quadraui --features win",
        required_caps=["gtk", "windows"],
        timeout_seconds=600,
        is_worker=False,
        native_unverified=["windows"],
    )
    assert "NOT NATIVELY VERIFIED" in briefing
    assert "#3455" in briefing
    assert "NOT windows-verified" in briefing


def test_build_smoke_briefing_omits_native_caveat_when_verified() -> None:
    """No `native_unverified` (the default, and every pre-#3455 call site) —
    the briefing carries none of the new caveat text at all."""
    briefing = build_smoke_briefing(
        repo_github="acme/quadraui",
        repo_name="quadraui",
        branch="issue-1-fix",
        issue_number=1077,
        issue_title="Windows dialog fix",
        smoke_command="cargo test -p quadraui --features win",
        required_caps=["gtk", "windows"],
        timeout_seconds=600,
        is_worker=False,
    )
    assert "NOT NATIVELY VERIFIED" not in briefing
    assert "#3455" not in briefing


def test_dispatch_smoke_briefs_wsl_windows_leg_with_native_caveat(
    repo: Repo,
) -> None:
    """Integration shape: the exact quadraui#1077 fleet (dell64 declares
    `gtk`+`windows`, no `windows-native`) dispatches, but the briefing the
    machine actually receives tells it not to report a bare `SMOKE: pass`."""
    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk", "windows"], path="/d/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/win/"], requires=["gtk", "windows"]),
            ],
        ),
    )
    completed = _completed()
    client = _MultiHostClient(assign={"dell64.tail": {"id": "dell64-leg"}})
    result = dispatch_smoke(
        completed, Board(), cfg,
        http_client=client,
        diff_lookup=lambda r, b: ["quadraui/src/win/dialog.rs"],
    )
    assert result is not None
    assert len(client.calls) == 1
    _url, payload = client.calls[0]
    assert "NOT NATIVELY VERIFIED: windows" in payload["briefing"]
    assert "#3455" in payload["briefing"]


def test_dispatch_smoke_briefing_has_no_native_caveat_for_declared_native_machine(
    repo: Repo,
) -> None:
    """A machine that HONESTLY declares `windows-native` gets no caveat — the
    gate must be able to both fire and not fire, not just always fire."""
    cfg = Config(
        repos=[repo],
        machines=[
            _machine(
                "realwin", "realwin.tail",
                caps=["gtk", "windows", "windows-native"], path="/r/api",
            ),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/win/"], requires=["gtk", "windows"]),
            ],
        ),
    )
    completed = _completed()
    client = _MultiHostClient(assign={"realwin.tail": {"id": "realwin-leg"}})
    result = dispatch_smoke(
        completed, Board(), cfg,
        http_client=client,
        diff_lookup=lambda r, b: ["quadraui/src/win/dialog.rs"],
    )
    assert result is not None
    assert len(client.calls) == 1
    _url, payload = client.calls[0]
    assert "NOT NATIVELY VERIFIED" not in payload["briefing"]
    assert "#3455" not in payload["briefing"]


# ── Partitioning (#3177) ─────────────────────────────────────────────────────
#
# The quadraui shape from the issue: `precision` has gtk, `dell64` has
# gtk+windows, `macmini` has macos. No machine ever has more than one of
# {gtk+windows, macos}. `capable_for` below mirrors
# `_capability_matched_machines` without needing a real Config/Machine.


_QUADRAUI_MACHINE_CAPS = {
    "precision": {"gtk"},
    "dell64": {"gtk", "windows"},
    "macmini": {"macos"},
}


def _quadraui_capable_for(caps: list[str]) -> bool:
    wanted = set(caps)
    return any(wanted <= have for have in _QUADRAUI_MACHINE_CAPS.values())


_QUADRAUI_RULES = [
    SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
    SmokeRule(files=["quadraui/src/win/"], requires=["windows"]),
    SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
]


def test_partition_merges_rules_one_machine_can_cover_together() -> None:
    """gtk + windows: no rule alone needs both, but dell64 has both, so they
    fold into ONE partition rather than becoming two legs for no reason."""
    partitions, unroutable = partition_capability_requirements(
        ["quadraui/src/gtk/a.rs", "quadraui/src/win/b.rs"],
        _QUADRAUI_RULES,
        _quadraui_capable_for,
    )
    assert unroutable == []
    assert partitions == [
        SmokePartition(
            capabilities=("gtk", "windows"),
            files=("quadraui/src/gtk/a.rs", "quadraui/src/win/b.rs"),
        )
    ]


def test_partition_splits_when_no_machine_covers_the_union() -> None:
    """The #831 4-backend shape: gtk+windows+macos in one diff. The flat
    union (all three) is unroutable — no machine has macos AND gtk/windows —
    but split into two groups, each IS routable: this is the fan-out the
    issue asks for at the routing layer."""
    partitions, unroutable = partition_capability_requirements(
        [
            "quadraui/src/gtk/a.rs",
            "quadraui/src/win/b.rs",
            "quadraui/src/macos/c.rs",
        ],
        _QUADRAUI_RULES,
        _quadraui_capable_for,
    )
    assert unroutable == []
    assert len(partitions) == 2
    cap_sets = {frozenset(p.capabilities) for p in partitions}
    assert cap_sets == {frozenset({"gtk", "windows"}), frozenset({"macos"})}


def test_partition_macos_only_diff_is_a_single_partition() -> None:
    partitions, unroutable = partition_capability_requirements(
        ["quadraui/src/macos/c.rs"], _QUADRAUI_RULES, _quadraui_capable_for,
    )
    assert unroutable == []
    assert partitions == [
        SmokePartition(capabilities=("macos",), files=("quadraui/src/macos/c.rs",))
    ]


def test_partition_reports_unroutable_when_no_machine_has_the_capability() -> None:
    """A capability nobody declares at all is a config error, not something
    splitting into more legs could ever fix."""
    rules = [SmokeRule(files=["src/cuda/"], requires=["cuda"])]
    partitions, unroutable = partition_capability_requirements(
        ["src/cuda/kernel.cu"], rules, _quadraui_capable_for,
    )
    assert partitions == []
    assert len(unroutable) == 1
    bad = unroutable[0]
    assert bad.capabilities == ("cuda",)
    assert bad.rule_index == 0
    assert bad.rule_files == ("src/cuda/",)
    assert "cuda" in bad.describe()
    assert "capability_rules[0]" in bad.describe()


def test_partition_returns_nothing_for_rules_with_no_requires() -> None:
    """An empty `requires` means 'no extra capability' — not a partition of
    its own; `dispatch_smoke`'s existing any-capable-machine path owns it."""
    rules = [SmokeRule(files=["src/cli/"], requires=[])]
    partitions, unroutable = partition_capability_requirements(
        ["src/cli/main.py"], rules, _quadraui_capable_for,
    )
    assert partitions == []
    assert unroutable == []


def test_partition_ignores_unmatched_rules() -> None:
    partitions, unroutable = partition_capability_requirements(
        ["docs/README.md"], _QUADRAUI_RULES, _quadraui_capable_for,
    )
    assert partitions == []
    assert unroutable == []


def test_partition_accumulates_files_from_every_rule_sharing_one_requires_set() -> None:
    """#3298 fix-round-1: `seen` used to key on `frozenset(rule.requires)`
    and keep only the FIRST matching rule for a given set — so a second rule
    declaring the identical capability set (a broad rule plus a narrower
    override for a subdirectory of the same platform, the exact shape the
    issue wants for vimcode/quadraui) never contributed its OWN files to the
    partition. Both rules' matched files must appear."""
    rules = [
        SmokeRule(files=["a/"], requires=["gtk"]),
        SmokeRule(files=["b/"], requires=["gtk"], command="test-b-only"),
    ]
    touched = ["a/x.rs", "b/y.rs"]
    partitions, unroutable = partition_capability_requirements(
        touched, rules, lambda caps: True,
    )
    assert unroutable == []
    assert partitions == [
        SmokePartition(capabilities=("gtk",), files=("a/x.rs", "b/y.rs")),
    ]


def test_partition_lets_a_shadowed_rules_command_win_for_its_own_partition() -> None:
    """End-to-end version of the above: with the files correctly accumulated,
    `resolve_rule_command` scoped to the partition's own files must resolve
    the SECOND rule's `command` — before the fix this came back `None`
    because `b/y.rs` never made it into `partition.files` at all."""
    rules = [
        SmokeRule(files=["a/"], requires=["gtk"]),
        SmokeRule(files=["b/"], requires=["gtk"], command="test-b-only"),
    ]
    touched = ["a/x.rs", "b/y.rs"]
    partitions, unroutable = partition_capability_requirements(
        touched, rules, lambda caps: True,
    )
    assert unroutable == []
    assert len(partitions) == 1
    resolved = resolve_rule_command(list(partitions[0].files), rules)
    assert resolved is not None
    assert resolved.command == "test-b-only"


def test_partition_unroutable_reports_files_from_every_rule_sharing_the_set() -> None:
    """The unroutable-diagnosis path shares the same `seen` accumulation —
    a second rule sharing an unroutable capability set must still contribute
    its own DECLARED file pattern to `rule_files`, not just the first rule's
    (matching pre-fix single-rule behaviour: `rule_files` is the rule's own
    `files` patterns, not the matched touched paths — see
    `SmokePartition.files` for that)."""
    rules = [
        SmokeRule(files=["src/cuda/kernels/"], requires=["cuda"]),
        SmokeRule(files=["src/cuda/tests/"], requires=["cuda"]),
    ]
    touched = ["src/cuda/kernels/a.cu", "src/cuda/tests/b.cu"]
    partitions, unroutable = partition_capability_requirements(
        touched, rules, _quadraui_capable_for,
    )
    assert partitions == []
    assert len(unroutable) == 1
    bad = unroutable[0]
    assert bad.capabilities == ("cuda",)
    assert bad.rule_files == ("src/cuda/kernels/", "src/cuda/tests/")


# ── `platforms` — one partition per OS (#3581) ──────────────────────────────
#
# vimcode's `tui-pty` shape: one driver (`UnixPtyChild`) covers BOTH Linux
# and macOS behind a single `requires: [rust]` — so flat capability routing
# always picked whichever Rust box sorted first (in practice always Linux)
# and macOS never got smoke-tested at all. `precision` below has the base
# capability + `linux`; `macmini` has it + `macos`; neither is a stand-in
# for the other.

_TUI_PTY_MACHINE_CAPS = {
    "precision": {"rust", "linux"},
    "macmini": {"rust", "macos"},
}


def _tui_pty_capable_for(caps: list[str]) -> bool:
    wanted = set(caps)
    return any(wanted <= have for have in _TUI_PTY_MACHINE_CAPS.values())


def test_partition_platforms_yields_one_partition_per_os() -> None:
    rules = [
        SmokeRule(files=["tui/"], requires=["rust"], platforms=["linux", "macos"]),
    ]
    partitions, unroutable = partition_capability_requirements(
        ["tui/src/app.rs"], rules, _tui_pty_capable_for,
    )
    assert unroutable == []
    cap_sets = {frozenset(p.capabilities) for p in partitions}
    assert cap_sets == {frozenset({"rust", "linux"}), frozenset({"rust", "macos"})}
    # Both partitions were put on the board by the SAME touched file — the
    # one rule matched once per platform, not once total.
    assert all(p.files == ("tui/src/app.rs",) for p in partitions)


def test_partition_platform_with_no_capable_host_is_unroutable_not_dropped() -> None:
    """Only `precision` (rust+linux) is configured — macOS has no capable
    host at all. The linux half must still resolve to a routable partition;
    the macOS half must be reported, not silently absent."""
    capable_for = lambda caps: set(caps) <= {"rust", "linux"}  # noqa: E731
    rules = [
        SmokeRule(files=["tui/"], requires=["rust"], platforms=["linux", "macos"]),
    ]
    partitions, unroutable = partition_capability_requirements(
        ["tui/src/app.rs"], rules, capable_for,
    )
    assert partitions == [
        SmokePartition(capabilities=("linux", "rust"), files=("tui/src/app.rs",)),
    ]
    assert len(unroutable) == 1
    assert set(unroutable[0].capabilities) == {"rust", "macos"}


def test_partition_platforms_rule_with_empty_requires_still_partitions() -> None:
    """A rule can declare `platforms` with no extra `requires` at all — each
    OS name alone is still a real capability requirement. `capable_for`
    mirrors two single-OS machines (no machine has both), so the generic
    greedy merge in `partition_capability_requirements` must NOT fold
    `{linux}`/`{macos}` back into one partition."""
    rules = [SmokeRule(files=["tui/"], requires=[], platforms=["linux", "macos"])]
    capable_for = lambda caps: set(caps) <= {"linux"} or set(caps) <= {"macos"}  # noqa: E731
    partitions, unroutable = partition_capability_requirements(
        ["tui/src/app.rs"], rules, capable_for,
    )
    assert unroutable == []
    cap_sets = {frozenset(p.capabilities) for p in partitions}
    assert cap_sets == {frozenset({"linux"}), frozenset({"macos"})}


def test_partition_rule_without_platforms_is_unchanged() -> None:
    """A rule that never sets `platforms` (every rule predating #3581)
    produces exactly its one `requires`-keyed partition, same as before."""
    rules = [SmokeRule(files=["tui/"], requires=["rust"])]
    partitions, unroutable = partition_capability_requirements(
        ["tui/src/app.rs"], rules, lambda caps: True,
    )
    assert unroutable == []
    assert partitions == [SmokePartition(capabilities=("rust",), files=("tui/src/app.rs",))]


def test_dispatch_smoke_fans_out_one_leg_per_platform(repo: Repo) -> None:
    """End-to-end #3581: a `tui-pty`-shaped rule with `platforms:
    [linux, macos]` dispatches ONE leg to each OS's own capable host —
    never both legs to whichever Rust box sorts first."""
    from coord.smoke import _dispatch_smoke_legs, smoke_leg_capabilities

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("precision", "precision.tail", caps=["rust", "linux"], path="/p/api"),
            _machine("macmini", "macmini.tail", caps=["rust", "macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["tui/"], requires=["rust"], platforms=["linux", "macos"]),
            ],
        ),
    )
    completed = _completed()
    board = Board()
    client = _MultiHostClient(assign={
        "precision.tail": {"id": "precision-leg"},
        "macmini.tail": {"id": "macmini-leg"},
    })
    legs = _dispatch_smoke_legs(
        completed, board, cfg, http_client=client,
        diff_lookup=lambda r, b: ["tui/src/app.rs"],
    )

    assert len(legs) == 2
    by_machine = {a.machine_name: a for a in legs}
    assert set(by_machine) == {"precision", "macmini"}
    assert smoke_leg_capabilities(by_machine["precision"].issue_title) == ("linux", "rust")
    assert smoke_leg_capabilities(by_machine["macmini"].issue_title) == ("macos", "rust")
    assert completed.test_state == "running"


# ── Rule command override (#3056) ───────────────────────────────────────────


@pytest.fixture
def win_repo() -> Repo:
    return Repo(
        name="quadraui", github="acme/quadraui", depends_on=[], default_branch="main",
        test_command="cargo check -p quadraui --features win",
    )


def test_resolve_rule_command_returns_none_when_no_rule_declares_one() -> None:
    """A rule with no `command` behaves exactly as before #3056 — routing
    only, no say over which command runs."""
    rules = [SmokeRule(files=["src/win/"], requires=["windows"])]
    assert resolve_rule_command(["src/win/gpu.rs"], rules) is None


def test_resolve_rule_command_returns_the_matched_rules_command() -> None:
    rules = [
        SmokeRule(files=["src/win/"], requires=["windows"], command="cargo xwin test"),
    ]
    resolved = resolve_rule_command(["src/win/gpu.rs"], rules)
    assert resolved is not None
    assert resolved.command == "cargo xwin test"
    assert resolved.ci_equivalent is False
    assert resolved.from_rule is True
    assert "capability_rules[0]" in resolved.source


def test_resolve_rule_command_ignores_a_non_matching_rule() -> None:
    rules = [
        SmokeRule(files=["src/gtk/"], requires=["gtk"], command="make gtk-smoke"),
    ]
    assert resolve_rule_command(["src/win/gpu.rs"], rules) is None


def test_resolve_rule_command_first_declared_match_wins() -> None:
    """#3056: a diff touching both a gtk/ rule and a win/ rule, each with its
    own `command`, cannot union the two — the FIRST rule in
    `capability_rules` declaration order wins, deterministically (not dict
    ordering)."""
    rules = [
        SmokeRule(files=["src/gtk/"], requires=["gtk"], command="make gtk-smoke"),
        SmokeRule(files=["src/win/"], requires=["windows"], command="cargo xwin test"),
    ]
    touched = ["src/win/gpu.rs", "src/gtk/window.c"]
    resolved = resolve_rule_command(touched, rules)
    assert resolved is not None
    assert resolved.command == "make gtk-smoke"

    # Declaration order controls the outcome, not the order files are listed
    # in the diff or the order rules match within it — swap the declaration
    # order and the winner swaps too.
    rules_reordered = [
        SmokeRule(files=["src/win/"], requires=["windows"], command="cargo xwin test"),
        SmokeRule(files=["src/gtk/"], requires=["gtk"], command="make gtk-smoke"),
    ]
    resolved2 = resolve_rule_command(touched, rules_reordered)
    assert resolved2 is not None
    assert resolved2.command == "cargo xwin test"


def test_resolve_rule_command_honours_the_suffix_wildcard_too() -> None:
    """#3233: `resolve_rule_command` used to re-derive its own prefix-only
    match instead of calling `_rule_matches` — a second implementation of
    the same "does this rule apply" question (#2096's split-brain shape).
    Now that they share one function, a `*.tf` rule with a `command`
    override must route through here exactly like `match_rules` does."""
    rules = [
        SmokeRule(files=["*.tf"], requires=["azure"], command="terraform validate"),
    ]
    resolved = resolve_rule_command(["infra/network/subnet.tf"], rules)
    assert resolved is not None
    assert resolved.command == "terraform validate"


def test_resolve_rule_command_skips_a_matching_rule_with_no_command() -> None:
    """A matching rule with no `command` is not a candidate — resolution
    keeps looking rather than stopping on it."""
    rules = [
        SmokeRule(files=["src/win/"], requires=["windows"]),
        SmokeRule(files=["src/win/gpu"], requires=["windows"], command="cargo xwin test"),
    ]
    resolved = resolve_rule_command(["src/win/gpu.rs"], rules)
    assert resolved is not None
    assert resolved.command == "cargo xwin test"


class TestResolveSmokeCommandRulePrecedence:
    """#3056: a matched rule's `command` must outrank every repo-wide
    source — that's the entire point of the feature."""

    def test_rule_command_outranks_ci_command(self, win_repo: Repo) -> None:
        smoke_cfg = SmokeTestsConfig(
            default_command="make smoke",
            capability_rules=[
                SmokeRule(
                    files=["src/win/"], requires=["windows"],
                    command="cargo xwin test",
                ),
            ],
        )
        repo = replace(win_repo, ci_command="cargo test -p quadraui --features win")
        resolved = resolve_smoke_command(
            repo, smoke_cfg, touched_files=["src/win/gpu.rs"]
        )
        assert resolved.command == "cargo xwin test"
        assert resolved.from_rule is True
        assert resolved.ci_equivalent is False

    def test_no_touched_files_falls_back_to_old_precedence(
        self, win_repo: Repo
    ) -> None:
        """Callers with no diff context (fleet-health, onboarding) are
        unaffected — the #3056 rule step is a no-op without `touched_files`."""
        smoke_cfg = SmokeTestsConfig(
            capability_rules=[
                SmokeRule(
                    files=["src/win/"], requires=["windows"],
                    command="cargo xwin test",
                ),
            ],
        )
        repo = replace(win_repo, ci_command="cargo test -p quadraui --features win")
        resolved = resolve_smoke_command(repo, smoke_cfg)
        assert resolved.command == "cargo test -p quadraui --features win"
        assert resolved.from_rule is False

    def test_non_matching_diff_falls_back_to_ci_command(self, win_repo: Repo) -> None:
        smoke_cfg = SmokeTestsConfig(
            capability_rules=[
                SmokeRule(
                    files=["src/win/"], requires=["windows"],
                    command="cargo xwin test",
                ),
            ],
        )
        repo = replace(win_repo, ci_command="cargo test -p quadraui --features win")
        resolved = resolve_smoke_command(
            repo, smoke_cfg, touched_files=["src/gtk/window.c"]
        )
        assert resolved.command == "cargo test -p quadraui --features win"
        assert resolved.from_rule is False

    def test_rule_with_no_command_is_byte_identical_to_pre_3056(
        self, win_repo: Repo
    ) -> None:
        smoke_cfg = SmokeTestsConfig(
            default_command="make smoke",
            capability_rules=[SmokeRule(files=["src/win/"], requires=["windows"])],
        )
        resolved = resolve_smoke_command(
            win_repo, smoke_cfg, touched_files=["src/win/gpu.rs"]
        )
        assert resolved.command == "make smoke"
        assert resolved.source == "smoke_tests.default_command"
        assert resolved.from_rule is False


class TestRuleCommandBriefingNote:
    def test_names_the_rule_as_provenance(self) -> None:
        resolved = resolve_rule_command(
            ["src/win/gpu.rs"],
            [
                SmokeRule(
                    files=["src/win/"], requires=["windows"],
                    command="cargo xwin test",
                ),
            ],
        )
        assert resolved is not None
        note = resolved.briefing_note()
        assert "capability_rules" in note
        assert "capability_rules[0]" in note

    def test_repo_command_note_is_unaffected_by_from_rule_default(self) -> None:
        """Back-compat: a plain repo-sourced SmokeCommand (from_rule defaults
        False) still gets the pre-#3056 briefing text."""
        note = SmokeCommand("npm test", "repos[portal].test_command", False).briefing_note()
        assert "NARROWER than CI" in note
        assert "capability_rules" not in note


# ── Machine selection ───────────────────────────────────────────────────────


def test_pick_smoke_prefers_capable_machine_different_from_worker(
    gtk_and_server_config: Config,
) -> None:
    """The worker machine (``server``) lacks ``gtk``, so the capable machine
    wins — #1402's worker preference never overrides a capability rule."""
    board = Board()
    choice = pick_smoke_machine(
        ["gtk"], "api", "server", board, gtk_and_server_config
    )
    assert choice is not None
    assert choice.machine.name == "desktop-a"
    assert choice.is_worker is False


def test_pick_smoke_returns_none_when_no_machine_has_capability(
    gtk_and_server_config: Config,
) -> None:
    cfg = replace(
        gtk_and_server_config,
        machines=[_machine("server", "server.tail", caps=["python"])],
    )
    choice = pick_smoke_machine(["gtk"], "api", "server", Board(), cfg)
    assert choice is None


def test_pick_smoke_falls_back_to_worker_machine_when_only_capable(
    repo: Repo,
) -> None:
    """Only the worker machine is capable — it is chosen either way."""
    cfg = Config(
        repos=[repo],
        machines=[_machine("desktop-a", "d.tail", caps=["python", "gtk"])],
        smoke_tests=SmokeTestsConfig(auto_queue=True),
    )
    choice = pick_smoke_machine(["gtk"], "api", "desktop-a", Board(), cfg)
    assert choice is not None
    assert choice.machine.name == "desktop-a"
    assert choice.is_worker is True

    # Same outcome with the pre-#1402 ordering — capability is the only
    # constraint that can be satisfied here.
    legacy = pick_smoke_machine(
        ["gtk"], "api", "desktop-a", Board(), cfg, prefer_worker=False
    )
    assert legacy is not None
    assert legacy.machine.name == "desktop-a"
    assert legacy.is_worker is True
    assert "same machine" in legacy.rationale


# ── #1402: the Test stage prefers the machine with the warm build cache ─────


def test_pick_smoke_prefers_idle_worker_machine_over_idle_other(repo: Repo) -> None:
    """#1402: with two equally capable idle machines, the worker's own wins —
    its cargo target cache is already warm (~18 s vs ~3 min cold)."""
    cfg = Config(
        repos=[repo],
        machines=[
            _machine("server", "server.tail", caps=["python", "gtk"]),
            _machine("desktop-a", "d.tail", caps=["python", "gtk"]),
        ],
        smoke_tests=SmokeTestsConfig(auto_queue=True),
    )
    choice = pick_smoke_machine(["gtk"], "api", "server", Board(), cfg)
    assert choice is not None
    assert choice.machine.name == "server"
    assert choice.is_worker is True
    assert "warm" in choice.rationale


def test_pick_smoke_prefer_worker_false_restores_different_machine_first(
    repo: Repo,
) -> None:
    """#1402: the old ordering is still reachable via ``prefer_worker=False``
    (review-style independence), so the flip is opt-out, not one-way."""
    cfg = Config(
        repos=[repo],
        machines=[
            _machine("server", "server.tail", caps=["python", "gtk"]),
            _machine("desktop-a", "d.tail", caps=["python", "gtk"]),
        ],
        smoke_tests=SmokeTestsConfig(auto_queue=True),
    )
    choice = pick_smoke_machine(
        ["gtk"], "api", "server", Board(), cfg, prefer_worker=False
    )
    assert choice is not None
    assert choice.machine.name == "desktop-a"
    assert choice.is_worker is False


def test_pick_smoke_worker_preference_never_beats_capability_rules(
    repo: Repo,
) -> None:
    """#1402 acceptance: capability rules still bind.  The worker machine is
    idle but has no ``gtk``, so the Test stage goes to the capable machine
    even though that means a cold build."""
    cfg = Config(
        repos=[repo],
        machines=[
            _machine("server", "server.tail", caps=["python"]),
            _machine("desktop-a", "d.tail", caps=["python", "gtk"]),
        ],
        smoke_tests=SmokeTestsConfig(auto_queue=True),
    )
    choice = pick_smoke_machine(["gtk"], "api", "server", Board(), cfg)
    assert choice is not None
    assert choice.machine.name == "desktop-a"
    assert choice.is_worker is False


def test_pick_smoke_busy_worker_machine_beats_busy_other(repo: Repo) -> None:
    """#1402: when every capable machine is busy the warm one still wins —
    the smoke queues on the worker machine rather than rebuilding cold."""
    cfg = Config(
        repos=[repo],
        machines=[
            _machine("server", "server.tail", caps=["python", "gtk"]),
            _machine("desktop-a", "d.tail", caps=["python", "gtk"]),
        ],
        smoke_tests=SmokeTestsConfig(auto_queue=True),
    )
    board = Board(active=[
        Assignment(
            machine_name="desktop-a", repo_name="api", issue_number=99,
            issue_title="other", status="running", assignment_id="x",
        ),
        Assignment(
            machine_name="server", repo_name="api", issue_number=98,
            issue_title="mine", status="running", assignment_id="y",
        ),
    ])
    choice = pick_smoke_machine(["gtk"], "api", "server", board, cfg)
    assert choice is not None
    assert choice.machine.name == "server"
    assert choice.is_worker is True
    assert "busy" in choice.rationale


def test_pick_smoke_idle_other_beats_busy_worker_machine(repo: Repo) -> None:
    """#1402: a warm-but-busy worker machine loses to an idle capable one —
    queueing behind another worker costs more than the cold build saves."""
    cfg = Config(
        repos=[repo],
        machines=[
            _machine("server", "server.tail", caps=["python", "gtk"]),
            _machine("desktop-a", "d.tail", caps=["python", "gtk"]),
        ],
        smoke_tests=SmokeTestsConfig(auto_queue=True),
    )
    board = Board(active=[
        Assignment(
            machine_name="server", repo_name="api", issue_number=98,
            issue_title="mine", status="running", assignment_id="y",
        )
    ])
    choice = pick_smoke_machine(["gtk"], "api", "server", board, cfg)
    assert choice is not None
    assert choice.machine.name == "desktop-a"
    assert choice.is_worker is False


# ── Config parsing ──────────────────────────────────────────────────────────


def test_smoke_config_defaults(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.smoke_tests.auto_queue is False
    assert cfg.smoke_tests.capability_rules == []


def test_smoke_config_parses_capability_rules(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        """\
repos:
  - name: api
    github: acme/api
machines:
  - name: laptop
    host: laptop.tail
    repos: [api]
smoke_tests:
  auto_queue: true
  default_command: "make smoke"
  timeout_seconds: 300
  capability_rules:
    - files: ["src/gtk/"]
      requires: [gtk]
    - files: ["src/tui_main/"]
      requires: [terminal]
"""
    )
    cfg = load(p)
    assert cfg.smoke_tests.auto_queue is True
    assert cfg.smoke_tests.default_command == "make smoke"
    assert cfg.smoke_tests.timeout_seconds == 300
    assert len(cfg.smoke_tests.capability_rules) == 2
    assert cfg.smoke_tests.capability_rules[0].requires == ["gtk"]


def test_smoke_config_rejects_empty_files_or_requires(tmp_path: Path) -> None:
    from coord.config import ConfigError

    p = tmp_path / "coordinator.yml"
    p.write_text(
        """\
repos:
  - name: api
    github: acme/api
machines:
  - name: laptop
    host: laptop.tail
    repos: [api]
smoke_tests:
  auto_queue: true
  capability_rules:
    - files: []
      requires: [gtk]
"""
    )
    with pytest.raises(ConfigError, match="files must be non-empty"):
        load(p)


# ── Briefing assembly ───────────────────────────────────────────────────────


def test_briefing_includes_branch_command_and_required_caps() -> None:
    briefing = build_smoke_briefing(
        repo_github="acme/api",
        repo_name="api",
        branch="issue-287-fix",
        issue_number=287,
        issue_title="GTK fix",
        smoke_command="make smoke",
        required_caps=["gtk"],
        timeout_seconds=600,
        is_worker=False,
    )
    assert "issue-287-fix" in briefing
    assert "make smoke" in briefing
    assert "gtk" in briefing
    assert "SMOKE: pass" in briefing
    assert "running on the same machine" not in briefing


def test_briefing_warns_when_run_on_worker_machine() -> None:
    briefing = build_smoke_briefing(
        repo_github="acme/api", repo_name="api", branch="b",
        issue_number=1, issue_title="X", smoke_command="cmd",
        required_caps=["gtk"], timeout_seconds=60, is_worker=True,
    )
    assert "running on the same machine" in briefing


# ── #2170: baseline-red is a third dispatch-time outcome, not folded into fail ─


def test_smoke_system_prompt_documents_baseline_red_outcome() -> None:
    """The dispatched headless smoke agent must be told about the third
    outcome (#2170): a smoke command that exits with the runner's reserved
    baseline-red code AND prints its marker is NOT a branch failure, and
    must be reported distinctly (`SMOKE: baseline-red ...`, not `SMOKE:
    fail`) so `coord.notify`'s completion handler can tell the two apart —
    see `TestSmokeCompletionBaselineRedVerdict` in tests/test_notify.py."""
    from coord.revalidate import BASELINE_RED_OUTPUT_MARKER, RUNNER_BASELINE_RED_EXIT

    assert "SMOKE: baseline-red" in SMOKE_SYSTEM_PROMPT
    assert BASELINE_RED_OUTPUT_MARKER in SMOKE_SYSTEM_PROMPT
    assert f"exits {RUNNER_BASELINE_RED_EXIT}" in SMOKE_SYSTEM_PROMPT
    # Still documents the ordinary two outcomes.
    assert "SMOKE: pass" in SMOKE_SYSTEM_PROMPT
    assert "SMOKE: fail" in SMOKE_SYSTEM_PROMPT


# ── #2244: the printed marker is the verdict, not the exit code ─────────────


def test_smoke_system_prompt_says_the_marker_is_the_verdict() -> None:
    """A `claude -p` worker cannot signal through its exit code (an `exit 1`
    inside a tool call ends the tool call, not the session), so the prompt
    must not tell it the coordinator reads that code — the printed `SMOKE:`
    line is the verdict. See tests/test_notify.py::TestSmokeVerdictFailsClosed.
    """
    assert "NOT YOUR EXIT CODE" in SMOKE_SYSTEM_PROMPT
    # No line of the prompt may itself start with the marker, or a transcript
    # that quotes the prompt back would parse as a verdict.
    assert not any(
        line.startswith("SMOKE:") for line in SMOKE_SYSTEM_PROMPT.splitlines()
    )


def test_briefing_tells_the_worker_to_record_the_verdict_itself() -> None:
    """#2244 belt (the #2217 fix applied to the Test stage): the worker gets
    the PARENT work assignment id and the exact `coord test` command, so the
    authoritative board write doesn't depend on a transcript parse."""
    briefing = build_smoke_briefing(
        repo_github="acme/api", repo_name="api", branch="b",
        issue_number=1, issue_title="X", smoke_command="cmd",
        required_caps=[], timeout_seconds=60, is_worker=False,
        parent_assignment_id="884e2fe6eb5b",
    )
    assert "coord test --passed 884e2fe6eb5b" in briefing
    assert "coord test --fail" in briefing
    assert "884e2fe6eb5b" in briefing
    assert not any(line.startswith("SMOKE:") for line in briefing.splitlines())


def test_briefing_omits_the_coord_test_command_without_a_parent_id() -> None:
    briefing = build_smoke_briefing(
        repo_github="acme/api", repo_name="api", branch="b",
        issue_number=1, issue_title="X", smoke_command="cmd",
        required_caps=[], timeout_seconds=60, is_worker=False,
    )
    assert "coord test" not in briefing
    assert "SMOKE: pass" in briefing


# ── #2272: the 600s Bash ceiling, and the mute-leg retry budget ─────────────


def test_smoke_system_prompt_tells_the_worker_to_poll_a_backgrounded_run() -> None:
    """#2272 half 1. The ceiling is the one outcome the prompt never covered.

    It told the worker what to do for exit 0, for the #2170 baseline-red exit,
    and for any other non-zero — but not for "your Bash call did not return a
    result at all", which is exactly what Claude Code's ~600s ceiling
    produces: the call is moved to the background and the agent gets a task
    id. On 2026-08-15 the smoke worker narrated that it had kicked the suite
    off and ended its turn, five times in a row.
    """
    prompt = SMOKE_SYSTEM_PROMPT
    assert "600s" in prompt, "the prompt must name the ceiling it has to survive"
    assert "NEVER END YOUR TURN WITH THE SUITE STILL RUNNING" in prompt
    # The instruction has to be actionable, not just a warning: say to poll,
    # and say what to print if polling genuinely can't produce a status.
    lowered = prompt.lower()
    assert "poll" in lowered
    assert "background" in lowered
    assert "exit status" in lowered
    # The escape hatch: a stated verdict beats silence.
    assert "rather than ending mute" in lowered
    # Same invariant as #2244 — no prompt line may itself parse as a verdict.
    assert not any(line.startswith("SMOKE:") for line in prompt.splitlines())


# ── #2301: Monitor is an await-a-notification tool — it ends a headless leg ─


def test_smoke_system_prompt_does_not_recommend_monitor_for_polling() -> None:
    """#2272's own fix text used to name `Monitor` as a sanctioned polling
    option alongside `BashOutput`/`TaskOutput`. Two real smoke legs took that
    literally on 2026-08-15: reached `Monitor` via ToolSearch, called it to
    "wait" for a backgrounded `cargo test`, and ended their turn — which IS
    the end of a one-shot `claude -p` session (#1394). Both legs died in
    16-24s, before the suite even finished compiling, with no verdict ever
    printed; the backgrounded suite was reaped ~30s later by the coordinator.
    `Monitor` must not appear as a recommended polling tool in this prompt
    any more — `BashOutput`/`TaskOutput` still do the job without ending the
    turn."""
    prompt = SMOKE_SYSTEM_PROMPT
    assert "BashOutput" in prompt
    assert "TaskOutput" in prompt
    # The old phrasing offered Monitor as an alternative poll mechanism
    # ("...with the id, or `Monitor`)") right next to BashOutput/TaskOutput
    # — that specific recommendation must be gone.
    assert "or `Monitor`" not in prompt


def test_smoke_system_prompt_states_monitor_ends_a_headless_session() -> None:
    """Positive statement, not just an absence: the prompt must explain WHY
    Monitor (and tools like it) are wrong here, or the next worker reaches
    for it again under a different name — mirrors the #2158 lesson that
    WORKER_SYSTEM_PROMPT's ONE-SHOT section bakes in for work legs."""
    prompt = SMOKE_SYSTEM_PROMPT
    assert "#2301" in prompt
    assert "Monitor" in prompt
    lowered = prompt.lower()
    assert "await-a-notification" in lowered
    assert "one-shot" in lowered
    # The actual mechanism, not just "don't do this": ending the turn to
    # await a notification ends the whole headless session, permanently.
    assert "ending your turn ends the session itself" in lowered


def test_briefing_tells_the_worker_to_poll_a_backgrounded_run() -> None:
    """The briefing carries the same instruction as the system prompt — it is
    what the worker re-reads while deciding what to do next."""
    briefing = build_smoke_briefing(
        repo_github="acme/api", repo_name="api", branch="b",
        issue_number=1, issue_title="X", smoke_command="pytest -q",
        required_caps=[], timeout_seconds=60, is_worker=False,
        parent_assignment_id="884e2fe6eb5b",
    )
    assert "600s" in briefing
    assert "background" in briefing.lower()
    assert "Do not end your turn there" in briefing
    assert not any(line.startswith("SMOKE:") for line in briefing.splitlines())


# ── #3571: bounded-sleep polling, not a busy-poll loop every turn ───────────


def test_smoke_system_prompt_tells_the_worker_to_sleep_between_polls() -> None:
    """The root cause of the $16/721-turn and $8/515-turn legs: the prompt
    told the worker to poll "in bounded steps" and separately banned any
    foreground sleep, which in practice reads as "check again immediately,
    every turn" — and each such check is a full turn re-reading the whole
    growing transcript, so cost grows roughly quadratically with build time.
    The fix is a concrete, bounded wait between polls, not a ban on sleeping
    at all."""
    prompt = SMOKE_SYSTEM_PROMPT
    assert "#3571" in prompt
    assert "sleep 300" in prompt
    lowered = prompt.lower()
    assert "busy-poll" in lowered
    # The instruction must be actionable: a number, not just "wait a bit".
    assert "300" in prompt
    # No line of the prompt may itself parse as a verdict.
    assert not any(line.startswith("SMOKE:") for line in prompt.splitlines())


def test_smoke_system_prompt_still_allows_a_single_bounded_sleep_call() -> None:
    """#2272's original wording banned *any* foreground
    `until ! pgrep ...; do sleep ...; done` wait, worded broadly enough that
    a worker reading it avoided sleeping at all. The ban must survive
    narrowed to the genuinely unbounded case — a single bounded
    `sleep 300; <check>` call is explicitly endorsed, not merely untouched
    by the ban."""
    prompt = SMOKE_SYSTEM_PROMPT
    assert "until ! pgrep" in prompt, (
        "the unbounded foreground loop must still be named and banned"
    )
    assert "unbounded" in prompt.lower()
    assert "sleep 300; <status check>" in prompt


def test_smoke_system_prompt_caps_the_sleep_below_the_bash_ceiling() -> None:
    """The sleep must stay comfortably under the 600s Bash ceiling, or the
    wait call itself gets backgrounded and defeats the point."""
    prompt = SMOKE_SYSTEM_PROMPT
    assert "540s" in prompt
    assert "600s" in prompt


def test_briefing_tells_the_worker_to_sleep_between_polls() -> None:
    """The briefing carries the same bounded-sleep instruction as the system
    prompt — it is what the worker re-reads while deciding what to do next."""
    briefing = build_smoke_briefing(
        repo_github="acme/api", repo_name="api", branch="b",
        issue_number=1, issue_title="X", smoke_command="pytest -q",
        required_caps=[], timeout_seconds=60, is_worker=False,
        parent_assignment_id="884e2fe6eb5b",
    )
    assert "#3571" in briefing
    assert "sleep 300" in briefing
    assert "busy-poll" in briefing.lower()
    assert "until ! pgrep" in briefing
    assert not any(line.startswith("SMOKE:") for line in briefing.splitlines())


@pytest.mark.parametrize(
    "reason, expected",
    [
        (None, 0),
        ("", 0),
        ("dispatched: Test stage running (#1426)", 0),
        ("headless smoke: 5 failed", 0),
        # Bare marker — what a pre-#2272 coordinator wrote. Reads back as ONE
        # leg, never zero: an upgrade mid-loop must not hand the row a fresh
        # budget and let the loop run the whole way again.
        ("no-verdict (#2244): the Test-stage worker abc ended without…", 1),
        ("no-verdict (#2244) x2: …", 2),
        ("no-verdict (#2244) x7 — parked", 7),
        # Case/spacing tolerance, so a hand-edited reason still counts.
        ("NO-VERDICT (#2244) X3", 3),
    ],
)
def test_mute_smoke_legs_reads_the_tally_back(reason, expected) -> None:
    assert mute_smoke_legs(reason) == expected


def test_mute_smoke_tally_round_trips_through_mute_smoke_legs() -> None:
    """The writer and the reader must agree, or the budget silently resets."""
    for count in range(1, 8):
        assert mute_smoke_legs(mute_smoke_tally(count)) == count
    # One leg renders bare — a count is only shown once there's one worth
    # seeing — but still reads back as one.
    assert mute_smoke_tally(1) == NO_SMOKE_VERDICT_MARKER


def test_dispatch_smoke_carries_the_mute_leg_tally_across_the_running_stamp(
    gtk_and_server_config: Config,
) -> None:
    """THE #2272 regression, and the reason #2244's bound never fired.

    `test_reason` is the ONLY field that survives from one Test-stage leg to
    the next, so it is where the "this leg came back mute" evidence lives.
    This stamp used to overwrite it with a flat literal — the counter was
    erased by the very retry it existed to count, so `already_mute_once` read
    False on every lap and the row re-dispatched forever (five legs observed,
    ~$0.12 each, stopped by hand).
    """
    parent = _completed(machine="server")
    parent.test_reason = f"{NO_SMOKE_VERDICT_MARKER}: worker abc ended mute"
    board = Board(completed=[parent])

    result = dispatch_smoke(
        parent, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-run"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )

    assert result is not None
    assert parent.test_state == "running"
    # The tally survived...
    assert mute_smoke_legs(parent.test_reason) == 1, (
        "the mute-leg tally must survive the `running` stamp, or the retry "
        f"budget can never fire — got {parent.test_reason!r}"
    )
    # ...and the row says, on the board, that it is a RETRY. Before this, a
    # row on its fifth mute lap rendered identically to one whose Test stage
    # had just started for the first time — which is why five identical laps
    # looked like progress.
    assert f"retry 2 of {MUTE_SMOKE_LEG_BUDGET}" in parent.test_reason
    assert "no verdict" in parent.test_reason


def test_dispatch_smoke_running_stamp_stays_plain_on_a_first_dispatch(
    gtk_and_server_config: Config,
) -> None:
    """The ordinary path is untouched: no mute history, no retry wording."""
    parent = _completed(machine="server")
    board = Board(completed=[parent])

    result = dispatch_smoke(
        parent, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-run"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )

    assert result is not None
    assert parent.test_state == "running"
    assert parent.test_reason == "dispatched: Test stage running (#1426)"
    assert mute_smoke_legs(parent.test_reason) == 0


def test_dispatch_smoke_refuses_a_row_parked_by_the_mute_budget(
    gtk_and_server_config: Config,
) -> None:
    """Once the budget parks the row, the dispatcher must not pick it back up
    — that refusal is what actually stops the billing."""
    from coord.smoke import TEST_STATE_BLOCKED  # noqa: PLC0415

    parent = _completed(machine="server")
    parent.test_state = TEST_STATE_BLOCKED
    parent.test_reason = f"{mute_smoke_tally(MUTE_SMOKE_LEG_BUDGET)}: parked"
    client = _FakeClient({"id": "smoke-run"})

    result = dispatch_smoke(
        parent, Board(completed=[parent]), gtk_and_server_config,
        http_client=client,
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )

    assert result is None
    assert client.calls == [], "a parked row must not dispatch another leg"


def test_environmental_death_preserves_the_mute_leg_tally(coord_db) -> None:
    """#2272: reconcile's #1605 environmental clear is the OTHER writer that
    replaces `test_reason` wholesale, and it must carry the tally too.

    `test_reason` is the only field that survives between Test-stage legs, so
    any writer that overwrites it hands the row a fresh retry budget. A row
    alternating "leg went mute" / "worker died environmentally" would then
    never reach the bound from either side — the same defect as the `running`
    stamp, one module over.
    """
    from coord.models import Assignment  # noqa: PLC0415
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        get_connection,
        record_test_verdict,
    )

    work = Assignment(
        assignment_id="w-env", machine_name="laptop", repo_name="api",
        issue_number=7, issue_title="X", type="work", status="done",
        branch="issue-7",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")
    record_test_verdict(
        assignment_id="w-env",
        test_state="running",
        test_reason=f"{mute_smoke_tally(1)} — dispatched: Test stage running",
    )

    propagate_smoke_terminal_failure(
        parent_assignment_id="w-env",
        failure_reason="api error 529",
    )

    row = get_connection().execute(
        "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
        ("w-env",),
    ).fetchone()
    # #1605's semantics are unchanged: cleared for automatic re-dispatch.
    assert row["test_state"] is None
    assert "died environmentally" in row["test_reason"]
    # ...but the mute count survives it.
    assert mute_smoke_legs(row["test_reason"]) == 1, (
        "the environmental clear must preserve the mute-leg tally, or a row "
        f"can ping-pong past the budget forever — got {row['test_reason']!r}"
    )


def test_environmental_death_adds_no_tally_when_there_is_none(coord_db) -> None:
    """The ordinary #1605 case is untouched — an environmental death is NOT a
    mute leg, and must not start the counter."""
    from coord.models import Assignment  # noqa: PLC0415
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        get_connection,
    )

    work = Assignment(
        assignment_id="w-env2", machine_name="laptop", repo_name="api",
        issue_number=8, issue_title="X", type="work", status="done",
        branch="issue-8",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

    propagate_smoke_terminal_failure(
        parent_assignment_id="w-env2",
        failure_reason="api error 529",
    )

    row = get_connection().execute(
        "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
        ("w-env2",),
    ).fetchone()
    assert row["test_state"] is None
    assert mute_smoke_legs(row["test_reason"]) == 0


def test_silent_test_death_with_no_failure_reason_clears_for_retry_not_fail(
    coord_db,
) -> None:
    """#3705: a Test-stage worker that died reporting literally nothing (no
    `failure_reason` at all — a dead agent, a killed process group) must be
    cleared for automatic re-dispatch exactly like an environmental death,
    never recorded as `test_state="failed"` with a synthetic placeholder
    reason. Recording it as `"failed"` is what drove the auto-loop to
    dispatch a full blind Work→Test→Review smoke-fix cycle with nothing
    actionable in the briefing."""
    from coord.models import Assignment  # noqa: PLC0415
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        get_connection,
    )

    work = Assignment(
        assignment_id="w-silent", machine_name="laptop", repo_name="api",
        issue_number=9, issue_title="X", type="work", status="done",
        branch="issue-9",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

    propagate_smoke_terminal_failure(
        parent_assignment_id="w-silent",
        failure_reason=None,
    )

    row = get_connection().execute(
        "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
        ("w-silent",),
    ).fetchone()
    assert row["test_state"] is None, (
        "a silent #1605 death with no failure_reason must clear the row for "
        f"automatic re-dispatch, never fail it — got {row['test_state']!r}"
    )
    assert "#1605" in (row["test_reason"] or "")


def test_work_failure_with_a_real_unrecognized_reason_still_fails(
    coord_db,
) -> None:
    """Regression guard for #3705: a Test-stage death that DOES carry real
    (if unrecognized) diagnostic text is a genuine work failure and must
    still record `test_state="failed"` with that text — the #3705 fix only
    changes the behavior for a truly EMPTY `failure_reason`, never for one
    `classify_failure` merely failed to recognize as environmental."""
    from coord.models import Assignment  # noqa: PLC0415
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        get_connection,
    )

    work = Assignment(
        assignment_id="w-real-fail", machine_name="laptop", repo_name="api",
        issue_number=10, issue_title="X", type="work", status="done",
        branch="issue-10",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

    propagate_smoke_terminal_failure(
        parent_assignment_id="w-real-fail",
        failure_reason="AssertionError: expected 3 got 4",
    )

    row = get_connection().execute(
        "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
        ("w-real-fail",),
    ).fetchone()
    assert row["test_state"] == "failed"
    assert row["test_reason"] == "AssertionError: expected 3 got 4"


# ── #3315: environmental Test-stage retries — the rate-limit budget ────────


@pytest.mark.parametrize(
    "reason, expected",
    [
        (None, 0),
        ("", 0),
        ("dispatched: Test stage running (#1426)", 0),
        ("headless smoke: 5 failed", 0),
        # Bare marker, no count — one leg.
        (f"{ENVIRONMENTAL_SMOKE_MARKER}: died environmentally", 1),
        (f"{ENVIRONMENTAL_SMOKE_MARKER} x2: …", 2),
        (f"{ENVIRONMENTAL_SMOKE_MARKER} x5: parked", 5),
        # Case/spacing tolerance, so a hand-edited reason still counts.
        ("ENVIRONMENTAL-RETRY (#3315) X3", 3),
    ],
)
def test_environmental_smoke_legs_reads_the_tally_back(reason, expected) -> None:
    assert environmental_smoke_legs(reason) == expected


def test_environmental_smoke_tally_round_trips_through_environmental_smoke_legs() -> None:
    """The writer and the reader must agree, or the budget silently resets."""
    for count in range(1, 8):
        assert environmental_smoke_legs(environmental_smoke_tally(count)) == count
    assert environmental_smoke_tally(1) == ENVIRONMENTAL_SMOKE_MARKER


def test_dispatch_smoke_carries_the_environmental_retry_tally_across_the_running_stamp(
    gtk_and_server_config: Config,
) -> None:
    """The #2272 regression, replayed for the #3315 environmental budget.

    `test_reason` is the only field that survives from one Test-stage leg to
    the next. If `dispatch_smoke`'s own "running" stamp does not re-state the
    environmental tally, the very next dispatch erases it — and
    `coord.reconcile.propagate_smoke_terminal_failure`'s budget (bounded at
    `ENVIRONMENTAL_SMOKE_RETRY_BUDGET`) can never fire, because every
    intervening dispatch resets the counter it is trying to bound.
    """
    parent = _completed(machine="server")
    parent.test_reason = f"{ENVIRONMENTAL_SMOKE_MARKER} x2: died environmentally"
    board = Board(completed=[parent])

    result = dispatch_smoke(
        parent, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-run"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )

    assert result is not None
    assert parent.test_state == "running"
    assert environmental_smoke_legs(parent.test_reason) == 2, (
        "the environmental-retry tally must survive the `running` stamp, or "
        f"the #3315 budget can never fire — got {parent.test_reason!r}"
    )
    assert f"{ENVIRONMENTAL_SMOKE_RETRY_BUDGET} consecutive" in parent.test_reason


def test_dispatch_smoke_carries_the_abandoned_background_tally_across_the_running_stamp(
    gtk_and_server_config: Config,
) -> None:
    """The #2272 regression, replayed again for the #3737 abandoned-
    background budget.

    `test_reason` is the only field that survives from one Test-stage leg to
    the next. If `dispatch_smoke`'s own "running" stamp does not re-state the
    #3737 tally, the very next dispatch erases it and
    `ABANDONED_BACKGROUND_SMOKE_BUDGET` can never fire — the row re-dispatches
    forever at full leg cost instead of eventually parking, the same #2272/
    #3315 failure mode replayed for a third cause.
    """
    from coord.smoke import (  # noqa: PLC0415
        ABANDONED_BACKGROUND_SMOKE_BUDGET,
        abandoned_background_smoke_legs,
        abandoned_background_smoke_tally,
    )

    parent = _completed(machine="server")
    parent.test_reason = (
        f"{abandoned_background_smoke_tally(2)}: still backgrounded"
    )
    board = Board(completed=[parent])

    result = dispatch_smoke(
        parent, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-run"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )

    assert result is not None
    assert parent.test_state == "running"
    assert abandoned_background_smoke_legs(parent.test_reason) == 2, (
        "the abandoned-background tally must survive the `running` stamp, "
        f"or the #3737 budget can never fire — got {parent.test_reason!r}"
    )
    assert f"{ABANDONED_BACKGROUND_SMOKE_BUDGET} consecutive" in parent.test_reason


def test_propagate_smoke_terminal_failure_parks_after_retry_budget_exhausted(
    coord_db,
) -> None:
    """#3315 acceptance core: a SUSTAINED environmental Test-stage death (a
    429 that never clears) must not clear `test_state` back to NULL forever
    — the observed incident was 542 such clears, every one a zero-token leg,
    over 12h18m before the account's weekly usage window reset on its own.

    After `ENVIRONMENTAL_SMOKE_RETRY_BUDGET` CONSECUTIVE environmental
    deaths on the same row, the row must park instead, with a reason an
    operator can act on without guessing (names the 429 / rate limit).
    """
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.smoke import TEST_STATE_BLOCKED  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        get_connection,
    )

    work = Assignment(
        assignment_id="w-429", machine_name="laptop", repo_name="api",
        issue_number=3315, issue_title="X", type="work", status="done",
        branch="issue-3315",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

    for _ in range(ENVIRONMENTAL_SMOKE_RETRY_BUDGET):
        propagate_smoke_terminal_failure(
            parent_assignment_id="w-429", failure_reason="api error 429",
        )

    row = get_connection().execute(
        "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
        ("w-429",),
    ).fetchone()
    assert row["test_state"] == TEST_STATE_BLOCKED, (
        "a sustained environmental failure must eventually park, not clear "
        f"forever — got test_state={row['test_state']!r}, "
        f"test_reason={row['test_reason']!r}"
    )
    assert "429" in row["test_reason"]
    assert "rate limit" in row["test_reason"].lower()

    # Exhausted stays exhausted — one more environmental death must not
    # un-park the row.
    propagate_smoke_terminal_failure(
        parent_assignment_id="w-429", failure_reason="api error 429",
    )
    row2 = get_connection().execute(
        "SELECT test_state FROM assignments WHERE assignment_id=?", ("w-429",),
    ).fetchone()
    assert row2["test_state"] == TEST_STATE_BLOCKED


def test_propagate_smoke_terminal_failure_does_not_park_a_transient_blip(
    coord_db,
) -> None:
    """The ordinary #1605 case is unchanged: ONE environmental death well
    under budget must still clear for automatic re-dispatch, never park."""
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        get_connection,
    )

    work = Assignment(
        assignment_id="w-blip", machine_name="laptop", repo_name="api",
        issue_number=3316, issue_title="X", type="work", status="done",
        branch="issue-3316",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

    propagate_smoke_terminal_failure(
        parent_assignment_id="w-blip", failure_reason="api error 529",
    )

    row = get_connection().execute(
        "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
        ("w-blip",),
    ).fetchone()
    assert row["test_state"] is None
    assert environmental_smoke_legs(row["test_reason"]) == 1


# ── #4537: a worktree-collision refusal must not spend the environmental-
# retry budget, and a deferred leg must auto-dispatch once the holder clears
# ──────────────────────────────────────────────────────────────────────────


def _collision_reason(holder: str = "310c1441cfb6") -> str:
    """The literal text `coord.agent`'s `AgentServer.assign` records on
    `AgentAssignment.error` (and from there the board's `failure_reason`)
    for a #3670/#3912 worktree-collision refusal — see `coord.failure_class`
    `_WORKTREE_COLLISION_RE` (#4536)."""
    return (
        f"worktree collision: blocked by still-live assignment {holder!r}, "
        "which holds this branch's worktree (#3670/#3912): cannot create a "
        "worktree for branch 'issue-4513-x'"
    )


def test_worktree_collision_refusal_is_not_an_environmental_death(
    coord_db,
) -> None:
    """claude-coordinator#4513 incident 1: three Test legs refused in a row
    by the SAME still-live holder must never be counted as environmental
    deaths (`ENVIRONMENTAL_SMOKE_RETRY_BUDGET` untouched) and must never
    dead-end the row — the bug was all three being misread as a silent
    #1605 death, spending the whole budget and landing the row at
    `TEST_STATE_BLOCKED`."""
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.smoke import TEST_STATE_BLOCKED  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        get_connection,
    )

    work = Assignment(
        assignment_id="w-4513", machine_name="precision", repo_name="api",
        issue_number=4513, issue_title="X", type="work", status="done",
        branch="issue-4513-x",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

    # Well more than ENVIRONMENTAL_SMOKE_RETRY_BUDGET consecutive refusals —
    # if this were spending that budget, the row would already be parked.
    for _ in range(ENVIRONMENTAL_SMOKE_RETRY_BUDGET + 2):
        propagate_smoke_terminal_failure(
            parent_assignment_id="w-4513",
            failure_reason=_collision_reason(),
        )
        row = get_connection().execute(
            "SELECT test_state, test_reason FROM assignments WHERE "
            "assignment_id=?",
            ("w-4513",),
        ).fetchone()
        assert row["test_state"] is None, (
            "a worktree-collision refusal must clear for deferred "
            f"re-dispatch, never fail or park — got {row['test_state']!r}"
        )
        assert row["test_state"] != TEST_STATE_BLOCKED
        assert environmental_smoke_legs(row["test_reason"]) == 0, (
            "a worktree-collision refusal must never be counted against "
            "the shared environmental-retry budget — "
            f"test_reason={row['test_reason']!r}"
        )
        assert WORKTREE_COLLISION_SMOKE_MARKER in row["test_reason"]
        assert "310c1441cfb6" in row["test_reason"]


def test_worktree_collision_overrides_a_caller_environmental_override(
    coord_db,
) -> None:
    """The collision classification is checked BEFORE any caller-supplied
    `environmental=` override (#4018's `_smoke_environmental_override` is
    exactly the shape that would otherwise short-circuit it, since the
    collision text lives on `AgentAssignment.error`, the #4018 fallback
    field) — it must still record the collision-specific, budget-free
    marker rather than the ordinary environmental-death one."""
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        get_connection,
    )

    work = Assignment(
        assignment_id="w-4018collision", machine_name="laptop", repo_name="api",
        issue_number=4018, issue_title="X", type="work", status="done",
        branch="issue-4018",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

    propagate_smoke_terminal_failure(
        parent_assignment_id="w-4018collision",
        failure_reason=_collision_reason(),
        environmental=True,
    )

    row = get_connection().execute(
        "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
        ("w-4018collision",),
    ).fetchone()
    assert row["test_state"] is None
    assert WORKTREE_COLLISION_SMOKE_MARKER in row["test_reason"]
    assert ENVIRONMENTAL_SMOKE_MARKER not in row["test_reason"]
    assert environmental_smoke_legs(row["test_reason"]) == 0


def test_worktree_collision_smoke_reason_round_trips_holder_and_timestamp() -> None:
    reason = worktree_collision_smoke_reason("abc123", now=1798700000.0)
    holder, since = worktree_collision_smoke_wait(reason)
    assert holder == "abc123"
    assert since == 1798700000.0


def test_dispatch_pending_smoke_defers_while_worktree_collision_holder_is_live(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """Sibling of `_work_completion_outstanding`'s own deferral tests: a Test
    row cleared by the #4537 worktree-collision branch must not be
    re-dispatched into the SAME still-live holder it was just refused by."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr("coord.state.load_notified", lambda: {"abc123": {}})

    # `type="smoke"` — a sibling Test-stage leg still holding the branch's
    # worktree, on the SAME branch as *row* (a worktree collision is always
    # same-branch, #3670/#3912) but NOT in `WORK_LIKE_TYPES`, so it never
    # trips the unrelated #1819/#4505 "later work row supersedes this one"
    # guard (`coord.claim.superseding_work_row`), which would otherwise
    # skip *row* for a different reason and make this test pass vacuously.
    holder = replace(
        _completed(), assignment_id="holder-1", status="running",
        finished_at=None, type="smoke",
    )
    row = replace(
        _completed(),
        test_state=None,
        test_reason=worktree_collision_smoke_reason("holder-1", now=1000.0),
        finished_at=1000.0,
    )
    board = Board(active=[holder], completed=[row])
    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config, now=1010.0)

    assert result == []
    assert not mock_dispatch.called, (
        "the named holder is still live on the board — the deferred leg "
        "must not be re-dispatched into the same collision"
    )


def test_dispatch_pending_smoke_dispatches_once_the_collision_holder_finishes(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """Sibling of the test above: once the holder reaches a terminal status,
    the deferred leg dispatches automatically — no operator action."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr("coord.state.load_notified", lambda: {"abc123": {}})

    # `type="smoke"` — see the sibling "defers" test above for why this
    # (rather than `type="work"`) avoids the unrelated #1819/#4505
    # superseding-row guard on the same branch.
    holder = replace(
        _completed(), assignment_id="holder-1", status="done", type="smoke",
    )
    row = replace(
        _completed(),
        test_state=None,
        test_reason=worktree_collision_smoke_reason("holder-1", now=1000.0),
        finished_at=1000.0,
    )
    board = Board(completed=[holder, row])
    with _patch("coord.smoke._dispatch_smoke_legs", return_value=[]) as mock_dispatch:
        dispatch_pending_smoke(board, gtk_and_server_config, now=1010.0)

    assert mock_dispatch.called, (
        "the named holder is terminal — the deferred leg must dispatch "
        "automatically with no operator action"
    )


def test_dispatch_pending_smoke_dispatches_after_the_collision_bounded_wait_even_if_holder_never_clears(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """A holder the board keeps reporting live forever (the shape #4536's
    own stale-liveness fix guards against, but not provably never recurs)
    must not strand the row past the bounded wait."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr("coord.state.load_notified", lambda: {"abc123": {}})

    holder = replace(
        _completed(), assignment_id="holder-1", status="running",
        finished_at=None, type="smoke",
    )
    row = replace(
        _completed(),
        test_state=None,
        test_reason=worktree_collision_smoke_reason("holder-1", now=1000.0),
        finished_at=1000.0,
    )
    board = Board(active=[holder], completed=[row])
    now = 1000.0 + WORKTREE_COLLISION_SMOKE_WAIT_SECONDS + 1.0
    with _patch("coord.smoke._dispatch_smoke_legs", return_value=[]) as mock_dispatch:
        dispatch_pending_smoke(board, gtk_and_server_config, now=now)

    assert mock_dispatch.called, (
        "the bounded wait elapsed with the holder still reported live — "
        "Test must dispatch anyway rather than strand the row forever"
    )


def test_sustained_429_caps_smoke_legs_and_parks_the_row(
    gtk_and_server_config: Config, coord_db,
) -> None:
    """#3315 end-to-end acceptance: drive the actual smoke DISPATCH path
    (`dispatch_smoke`) against a stubbed provider that always fails
    environmentally (a stand-in for a `claude -p` worker that immediately
    hits a 429 and never reaches the model, exactly the observed 541-of-542
    zero-turn/zero-token legs), and assert the number of legs actually
    dispatched is capped in the single digits rather than spinning for
    hours.

    Alternates a real `dispatch_smoke` call with the same
    `propagate_smoke_terminal_failure` outcome `coord.notify` records when a
    Test-stage worker dies without ever printing a verdict — the two
    together are exactly the "leg fails -> row clears -> next tick
    re-dispatches" loop the incident rode for 12h18m.
    """
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.smoke import TEST_STATE_BLOCKED  # noqa: PLC0415
    from coord.state import record_dispatched_assignment  # noqa: PLC0415

    completed = _completed()
    record_dispatched_assignment(assignment=completed, repo_github="acme/api")
    board = Board(completed=[completed])
    client = _FakeClient({"id": "smoke-run"})
    diff_lookup = lambda repo, branch: ["src/gtk/window.c"]  # noqa: E731

    dispatched_legs = 0
    for _ in range(ENVIRONMENTAL_SMOKE_RETRY_BUDGET + 3):
        result = dispatch_smoke(
            completed, board, gtk_and_server_config,
            http_client=client, diff_lookup=diff_lookup,
        )
        if result is not None:
            dispatched_legs += 1
        # The leg that just "ran" is no longer in flight by the next tick —
        # its own terminal event has already been reconciled, same as the
        # real board once `coord.notify` posts the failure comment.
        board.active = []
        propagate_smoke_terminal_failure(
            parent_assignment_id=completed.assignment_id,
            failure_reason="api error 429",
        )
        # Simulate the next tick's `read_board()` picking up what was just
        # persisted — `completed` is the same long-lived work row across
        # every iteration in production.
        row = coord_db.execute(
            "SELECT test_state, test_reason FROM assignments WHERE "
            "assignment_id=?", (completed.assignment_id,),
        ).fetchone()
        completed.test_state = row["test_state"]
        completed.test_reason = row["test_reason"]

    assert dispatched_legs <= ENVIRONMENTAL_SMOKE_RETRY_BUDGET, (
        "a sustained 429 must cap the number of dispatched Test-stage legs "
        f"at {ENVIRONMENTAL_SMOKE_RETRY_BUDGET} (single digits), not spin "
        f"like the 542-leg incident — dispatched {dispatched_legs}"
    )
    assert completed.test_state == TEST_STATE_BLOCKED
    assert "429" in (completed.test_reason or "")
    assert "rate limit" in (completed.test_reason or "").lower()

    # And the row stays quiet: one more tick must not dispatch another leg.
    calls_before = len(client.calls)
    result = dispatch_smoke(
        completed, board, gtk_and_server_config,
        http_client=client, diff_lookup=diff_lookup,
    )
    assert result is None
    assert len(client.calls) == calls_before, (
        "a parked row must not dispatch another leg — that refusal is what "
        "actually stops the billing (#3315)"
    )


def test_propagate_smoke_terminal_failure_fanout_tracks_budget_on_the_parent(
    coord_db,
) -> None:
    """#3315 review (blocking finding): a #3182 fan-out leg's death must
    bound the SAME environmental retry budget the single-leg path already
    bounds — tracked on the PERSISTENT parent row, never on the leg's own
    fresh one.

    Before the fix, `coord.notify`'s fan-out branch called
    `propagate_smoke_terminal_failure(parent_assignment_id=<leg's own id>,
    ...)` with no way to reach the real parent at all: every fan-out round
    mints a brand-new leg id (`_dispatch_smoke_fanout`'s
    `uuid.uuid4().hex[:12]`), so a tally read off that id was always empty
    and the budget could never fire — reproducing the unbounded-spin
    incident this issue exists to close, on the ONE call shape (fan-out)
    the original PR's tests never exercised.
    """
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.smoke import (  # noqa: PLC0415
        TEST_STATE_BLOCKED,
        _encode_fanout_manifest,
        _parse_fanout_manifest,
    )
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        get_connection,
        record_test_verdict,
    )

    parent = Assignment(
        assignment_id="w-fanout-429", machine_name="dell64", repo_name="api",
        issue_number=3315, issue_title="X", type="work", status="done",
        branch="issue-3315-fanout",
    )
    _record_dispatched_assignment_local(assignment=parent, repo_github="acme/api")
    # Seed the in-flight #3182 fan-out state `_dispatch_smoke_fanout` stamps
    # on a real dispatch: the manifest naming the two sibling legs, plus the
    # aggregate "running" verdict. `_record_dispatched_assignment_local`'s
    # own UPSERT never touches `test_state`/`test_reason` (#1426's dispatch
    # marker is a SEPARATE write in production too), so this mirrors that
    # second write explicitly.
    record_test_verdict(
        assignment_id="w-fanout-429",
        test_state="running",
        test_reason=(
            f"{_encode_fanout_manifest([('leg-gtk', ('gtk',), None), ('leg-win', ('windows',), None)])}\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [windows]."
        ),
    )

    def _row(assignment_id: str) -> dict:
        return get_connection().execute(
            "SELECT test_state, test_reason FROM assignments WHERE "
            "assignment_id=?", (assignment_id,),
        ).fetchone()

    # Every round mints a FRESH leg id — exactly the #3182 fan-out shape —
    # so the budget can only ever be reachable if it is tracked on the
    # parent, never on any one of these transient ids.
    for i in range(ENVIRONMENTAL_SMOKE_RETRY_BUDGET - 1):
        leg_id = f"leg-gtk-round{i}"
        _record_dispatched_assignment_local(
            assignment=Assignment(
                assignment_id=leg_id, machine_name="dell64", repo_name="api",
                issue_number=3315, issue_title="[smoke:gtk] X", type="smoke",
                status="failed", branch="issue-3315-fanout",
                review_of_assignment_id="w-fanout-429",
            ),
            repo_github="acme/api",
        )
        propagate_smoke_terminal_failure(
            parent_assignment_id=leg_id,
            failure_reason="api error 429",
            fanout_parent_id="w-fanout-429",
        )
        parent_row = _row("w-fanout-429")
        assert parent_row["test_state"] != TEST_STATE_BLOCKED, (
            f"parked too early, after only {i + 1} death(s) — got "
            f"{parent_row['test_reason']!r}"
        )
        assert environmental_smoke_legs(parent_row["test_reason"]) == i + 1
        # The manifest must survive every intermediate re-stamp — losing it
        # would strand `finalize_smoke_fanout`'s ability to ever find the
        # sibling legs again.
        assert _parse_fanout_manifest(parent_row["test_reason"]) is not None
        # The dying leg's OWN row is cleared for retry, exactly like the
        # single-leg path — `_find_leg_for_partition` needs this to treat it
        # as retryable.
        assert _row(leg_id)["test_state"] is None

    # The BUDGETth death — from a THIRD distinct, never-before-seen leg id —
    # must exhaust the shared budget and park the PARENT.
    final_leg_id = "leg-windows-final"
    _record_dispatched_assignment_local(
        assignment=Assignment(
            assignment_id=final_leg_id, machine_name="macmini", repo_name="api",
            issue_number=3315, issue_title="[smoke:windows] X", type="smoke",
            status="failed", branch="issue-3315-fanout",
            review_of_assignment_id="w-fanout-429",
        ),
        repo_github="acme/api",
    )
    propagate_smoke_terminal_failure(
        parent_assignment_id=final_leg_id,
        failure_reason="api error 429",
        fanout_parent_id="w-fanout-429",
    )

    parent_row = _row("w-fanout-429")
    assert parent_row["test_state"] == TEST_STATE_BLOCKED, (
        "a sustained fan-out-leg 429 must eventually park the PARENT row, "
        f"not clear forever — got {parent_row!r}"
    )
    assert "429" in parent_row["test_reason"]
    assert "rate limit" in parent_row["test_reason"].lower()
    # The leg that triggered the park reads consistently parked too.
    assert _row(final_leg_id)["test_state"] == TEST_STATE_BLOCKED


def test_dispatch_smoke_fanout_end_to_end_caps_legs_under_sustained_429(
    repo: Repo, coord_db,
) -> None:
    """#3315 review acceptance: drive the REAL `_dispatch_smoke_legs` fan-out
    path (not just `propagate_smoke_terminal_failure` in isolation) against a
    diff that partitions into two capability sets, with every leg dying
    environmentally — the #3182 shape the issue's own tests never covered.
    The number of legs dispatched across the whole outage must stay bounded
    (single digits), and the row must end up parked, not silently stuck
    `running` forever nor spinning without limit.
    """
    from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415
    from coord.smoke import (  # noqa: PLC0415
        TEST_STATE_BLOCKED,
        _dispatch_smoke_legs,
        smoke_leg_capabilities,
    )
    from coord.state import (  # noqa: PLC0415
        record_dispatched_assignment,
        release_smoke_dispatch_claim,
    )

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["windows"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["src/win/"], requires=["windows"]),
            ],
        ),
    )
    completed = _completed()
    record_dispatched_assignment(assignment=completed, repo_github="acme/api")
    board = Board(completed=[completed])
    diff = ["src/gtk/a.c", "src/win/b.c"]
    client = _MultiHostClient(assign={
        "dell64.tail": {"id": "dell64-leg"}, "macmini.tail": {"id": "macmini-leg"},
    })

    total_legs = 0
    for _ in range(ENVIRONMENTAL_SMOKE_RETRY_BUDGET + 3):
        if completed.test_state == TEST_STATE_BLOCKED:
            break
        legs = _dispatch_smoke_legs(
            completed, board, cfg, http_client=client, diff_lookup=lambda r, b: diff,
        )
        total_legs += len(legs)
        for leg in legs:
            propagate_smoke_terminal_failure(
                parent_assignment_id=leg.assignment_id,
                failure_reason="api error 429",
                fanout_parent_id=completed.assignment_id,
            )
            # #3333: production always releases a leg's `claim_smoke_
            # dispatch` claim as part of its own terminal-status write
            # (`release_smoke_claim_if_row_is_smoke_leg`, called from
            # `_update_local_state`/`_mark_notified_local` alongside —
            # never inside — `propagate_smoke_terminal_failure` itself).
            # This harness calls `propagate_smoke_terminal_failure` in
            # isolation without going through either chokepoint, so it must
            # release the claim by hand here or the next round's
            # `_dispatch_smoke_fanout` call would find every partition still
            # claimed and dispatch nothing at all.
            caps = smoke_leg_capabilities(leg.issue_title)
            if caps is not None:
                release_smoke_dispatch_claim(
                    completed.assignment_id or "", "+".join(sorted(caps)),
                )
        # Simulate the next tick's fresh `read_board()` — the legs that just
        # "ran" are no longer in flight, and `completed` (the same long-lived
        # work row across every iteration in production) reflects whatever
        # was just persisted.
        board.active = []
        row = coord_db.execute(
            "SELECT test_state, test_reason FROM assignments WHERE "
            "assignment_id=?", (completed.assignment_id,),
        ).fetchone()
        completed.test_state = row["test_state"]
        completed.test_reason = row["test_reason"]

    assert completed.test_state == TEST_STATE_BLOCKED, (
        "a sustained fan-out 429 must park the parent row instead of "
        f"leaving it stuck — got test_state={completed.test_state!r}, "
        f"test_reason={completed.test_reason!r}"
    )
    assert total_legs <= 2 * ENVIRONMENTAL_SMOKE_RETRY_BUDGET, (
        "a sustained 429 must cap the number of dispatched fan-out legs in "
        f"the single digits, not spin like the 542-leg incident — "
        f"dispatched {total_legs}"
    )
    assert "429" in (completed.test_reason or "")
    assert "rate limit" in (completed.test_reason or "").lower()


# ── dispatch_smoke (HTTP mocked) ────────────────────────────────────────────


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._p = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._p


class _FakeClient:
    def __init__(self, payload: dict, *, health: dict | None = None) -> None:
        self._p = payload
        self.calls: list[tuple[str, dict]] = []
        # #1570 D: dispatch_smoke's capability-probe check GETs /health
        # before it POSTs /assign. Default: no `tool_versions` key, mirroring
        # an agent that predates #1570 B — the check fails OPEN on that, so
        # existing tests (none of which care about this) are unaffected.
        # `get_calls` is tracked separately so `.calls`-based assertions
        # elsewhere (POST /assign only) don't need touching.
        self._health = health if health is not None else {}
        self.get_calls: list[str] = []

    def post(self, url, *, json, timeout) -> _FakeResp:
        self.calls.append((url, json))
        return _FakeResp(self._p)

    def get(self, url, *, timeout) -> _FakeResp:
        self.get_calls.append(url)
        return _FakeResp(self._health)


def test_dispatch_smoke_skipped_when_auto_queue_off(
    gtk_and_server_config: Config,
) -> None:
    cfg = replace(
        gtk_and_server_config,
        smoke_tests=replace(gtk_and_server_config.smoke_tests, auto_queue=False),
    )
    result = dispatch_smoke(
        _completed(), Board(), cfg,
        http_client=_FakeClient({"id": "x"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert result is None


def test_dispatch_smoke_dispatches_work_when_no_rule_matches_but_test_command_set(
    gtk_and_server_config: Config,
) -> None:
    """#1426: a capability-rule miss used to mean "skip silently" — the
    blocker that kept the Test stage from ever dispatching for any repo/diff
    not explicitly covered by `capability_rules` (only `tui/`-  and
    `coord/dashboard/webapp/`-style rules were ever routed; everything else,
    including most Python work, silently never got a headless Test-stage
    dispatch at all). It now means "no extra hardware capability required" —
    `type="work"` still dispatches, to any capable-for-repo machine, as long
    as a real command is configured."""
    result = dispatch_smoke(
        _completed(), Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "x"}),
        diff_lookup=lambda repo, branch: ["docs/README.md"],
    )
    assert result is not None
    assert result.type == "smoke"
    # No capability required → prefers the (idle) worker machine (#1402).
    assert result.machine_name == "server"


def test_dispatch_smoke_skipped_when_no_rule_matches_and_no_command_configured(
) -> None:
    """A repo with no `test_command` and no `smoke_tests.default_command`
    has genuinely nothing to run — this must stay a silent skip, not a
    dispatch of a command-less assignment."""
    bare_repo = Repo(
        name="api", github="acme/api", depends_on=[], default_branch="main",
    )
    cfg = Config(
        repos=[bare_repo],
        machines=[_machine("server", "server.tail", caps=["python"])],
        smoke_tests=SmokeTestsConfig(auto_queue=True),
    )
    result = dispatch_smoke(
        _completed(), Board(), cfg,
        http_client=_FakeClient({"id": "x"}),
        diff_lookup=lambda repo, branch: ["docs/README.md"],
    )
    assert result is None


def test_dispatch_smoke_skipped_for_mock_author_when_no_rule_matches(
    gtk_and_server_config: Config,
) -> None:
    """#930/#1176 + #1076/#1152: mock-author/test-author (Gate-A contract or
    fixture-only diffs) keep the OLD skip-on-miss behavior even though a real
    `test_command` is configured — a rule miss for these types means
    "genuinely nothing to smoke-test", and `dispatch_pending_reviews`
    back-fills `test_state="skipped"` for them. Dispatching a real suite run
    here would duplicate that and burn a full test run on a diff that never
    touches source."""
    mock_author = replace(_completed(), type="mock-author", assignment_id="ma1")
    result = dispatch_smoke(
        mock_author, Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "x"}),
        diff_lookup=lambda repo, branch: ["tests/acceptance/fixture.screen"],
    )
    assert result is None


def test_dispatch_smoke_skipped_for_failed_or_review(
    gtk_and_server_config: Config,
) -> None:
    failed = replace(_completed(), status="failed")
    review = replace(_completed(), type="review")
    diff = lambda repo, branch: ["src/gtk/x.c"]
    assert dispatch_smoke(
        failed, Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "x"}), diff_lookup=diff,
    ) is None
    assert dispatch_smoke(
        review, Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "x"}), diff_lookup=diff,
    ) is None


# ── #3305: zero-commit gate — port of review.py's #1534 gate one pipeline
# stage earlier, so a `status="done"` work-like row whose branch was never
# pushed cannot spin the Test stage forever. ────────────────────────────────


def test_dispatch_smoke_blocks_definite_zero_commit_branch(
    gtk_and_server_config: Config, monkeypatch, coord_db,
) -> None:
    """A confirmed `ahead == 0` must refuse to dispatch a Test leg — there is
    no branch to check out — and record a terminal, self-explaining verdict
    on the row instead of leaving it to spin every tick (claude-coordinator
    #3230's 111-failed-leg incident)."""
    from coord.state import record_dispatched_assignment
    from coord.smoke import TEST_STATE_BLOCKED

    monkeypatch.setattr(
        "coord.github_ops.branch_commits_ahead_for_assignment", lambda a, c: 0
    )
    completed = _completed()
    record_dispatched_assignment(assignment=completed, repo_github="acme/api")
    board = Board(completed=[completed])

    result = dispatch_smoke(
        completed, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "x"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )

    assert result is None
    assert completed.test_state == TEST_STATE_BLOCKED
    reason = completed.test_reason or ""
    assert completed.branch in reason
    assert "#3305" in reason
    assert "coord diagnose" in reason

    row = coord_db.execute(
        "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
        (completed.assignment_id,),
    ).fetchone()
    assert row["test_state"] == TEST_STATE_BLOCKED
    assert completed.branch in row["test_reason"]


def test_dispatch_smoke_dispatches_when_commit_count_unconfirmable(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """Fail OPEN: `ahead is None` (a `gh api compare` failure, or a repo
    missing from config) must dispatch exactly as if the gate didn't exist —
    a network blip must never strand a real Test run (mirrors review.py's
    #1534 fail-open polarity)."""
    monkeypatch.setattr(
        "coord.github_ops.branch_commits_ahead_for_assignment", lambda a, c: None
    )
    result = dispatch_smoke(
        _completed(), Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "x"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert result is not None
    assert result.type == "smoke"


def test_dispatch_smoke_unaffected_when_branch_has_commits(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """The ordinary, well-behaved case — a branch with real commits ahead of
    base — must dispatch exactly as before the gate existed."""
    monkeypatch.setattr(
        "coord.github_ops.branch_commits_ahead_for_assignment", lambda a, c: 4
    )
    result = dispatch_smoke(
        _completed(), Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "x"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert result is not None
    assert result.type == "smoke"


def test_dispatch_smoke_zero_commit_gate_scopes_to_every_work_like_type(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """#3305 explicitly scopes the gate to ALL of `WORK_LIKE_TYPES`, not just
    `epic-decompose` — any killed-mid-session worker of any work-like type
    reproduces the same unpushed-branch shape."""
    monkeypatch.setattr(
        "coord.github_ops.branch_commits_ahead_for_assignment", lambda a, c: 0
    )
    decompose = replace(_completed(), type="epic-decompose", assignment_id="ed1")
    result = dispatch_smoke(
        decompose, Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "x"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert result is None
    assert decompose.test_state == "blocked"


def test_dispatch_smoke_dispatches_for_mock_author_type(
    gtk_and_server_config: Config,
) -> None:
    """#930 fix: a completed ``type="mock-author"`` (Gate A) assignment must
    be eligible for automatic smoke dispatch, not just ``type="work"`` —
    mirrors the same fix applied to review/merge dispatch so the Test stage
    of Work -> Test -> Review -> Merge also fires for Gate A branches."""
    mock_author = replace(_completed(), type="mock-author", assignment_id="ma1")
    result = dispatch_smoke(
        mock_author, Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-ma"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert result is not None
    assert result.type == "smoke"
    assert result.review_of_assignment_id == "ma1"


def test_dispatch_smoke_dispatches_for_epic_decompose_when_no_rule_matches(
    gtk_and_server_config: Config,
) -> None:
    """claude-coordinator#3239/#3226: an `epic-decompose` completion is a
    REAL implementation diff against ordinary source (the epic's first
    slice — see `coord.models.CLOSES_ISSUE_TYPES`'s docstring), not a
    sealed-path contract/fixture like mock-author/test-author. Before this
    fix, `dispatch_smoke`'s capability-rule-miss branch read
    `completed.type != "work"` and silently folded `epic-decompose` (added
    to `WORK_LIKE_TYPES` by #3132, after that line was written) into the
    SAME skip-on-miss bucket as mock-author/test-author — so a repo like
    this one, where no `capability_rules` entry ever matches plain
    `coord/**`-style source, never dispatched a Test-stage leg for an
    epic-decompose completion at all. `test_state` then sat at `""`
    forever: nothing downstream resolves it, so `coord drive` polled the
    already-`done`, pushed, unreviewed work row for a full 240-minute
    deadline (twice) before giving up. `epic-decompose` must dispatch here
    exactly like `type="work"` already does."""
    epic_decompose = replace(
        _completed(), type="epic-decompose", assignment_id="ed1",
    )
    result = dispatch_smoke(
        epic_decompose, Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-ed"}),
        diff_lookup=lambda repo, branch: ["docs/README.md"],
    )
    assert result is not None
    assert result.type == "smoke"
    assert result.review_of_assignment_id == "ed1"


def test_dispatch_smoke_sends_to_capable_different_machine(
    gtk_and_server_config: Config,
) -> None:
    board = Board()
    client = _FakeClient({"id": "smoke-1"})
    result = dispatch_smoke(
        _completed(machine="server"), board, gtk_and_server_config,
        http_client=client,
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
        now=42.0,
    )
    assert result is not None
    assert result.type == "smoke"
    assert result.machine_name == "desktop-a"  # has gtk; server doesn't
    assert result.assignment_id == "smoke-1"
    assert result.review_of_assignment_id == "abc123"
    assert result.dispatched_at == 42.0
    assert board.active == [result]

    assert len(client.calls) == 1
    url, payload = client.calls[0]
    assert "desktop-a.tail" in url
    assert payload["type"] == "smoke"
    assert payload["system_prompt"] == SMOKE_SYSTEM_PROMPT
    assert payload["review_target"] == "issue-1-fix"
    assert payload["target_branch"] == "issue-1-fix"
    assert payload["repo_path"] == "/d/api"
    # Briefing should mention the test_command fallback (make test).
    assert "make test" in payload["briefing"]


def test_dispatch_smoke_routes_by_repo_requires_with_no_matching_file_rule(
    repo: Repo,
) -> None:
    """#3351: vimcode's shape — the repo declares `requires: [nvim]` but has
    NO `capability_rules` entry of its own at all, so the diff's touched
    files match nothing. The Test-stage leg must still route to the
    nvim-capable machine, never to "any capable-for-repo machine"."""
    nvim_repo = replace(repo, requires=["nvim"])
    cfg = Config(
        repos=[nvim_repo],
        machines=[
            _machine("no-nvim-box", "no-nvim.tail", caps=["python"], path="/srv/api"),
            _machine("nvim-box", "nvim.tail", caps=["python", "nvim"], path="/d/api"),
        ],
        smoke_tests=SmokeTestsConfig(auto_queue=True, capability_rules=[]),
    )
    board = Board()
    client = _FakeClient({"id": "smoke-1"})
    result = dispatch_smoke(
        _completed(machine="no-nvim-box"), board, cfg,
        http_client=client,
        diff_lookup=lambda repo, branch: ["src/parser.rs"],
    )
    assert result is not None
    assert result.machine_name == "nvim-box"


def test_dispatch_smoke_pins_model_to_models_default(
    gtk_and_server_config: Config,
) -> None:
    """#2168: the Test stage used to dispatch with no `model` at all, so the
    agent fell through to the machine's ambient `claude -p` default (Opus)
    instead of the configured `models.default`. Mirrors the review path
    (coord/review.py, coord/gate_b.py): the resolved alias lands on both the
    wire payload (what the agent actually runs with) and the returned
    `Assignment.model` (what `coord usage` reports)."""
    cfg = replace(
        gtk_and_server_config,
        models=replace(gtk_and_server_config.models, default="haiku"),
    )
    client = _FakeClient({"id": "smoke-1"})
    result = dispatch_smoke(
        _completed(), Board(), cfg,
        http_client=client,
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert result is not None
    assert result.model == "haiku"

    assert len(client.calls) == 1
    _, payload = client.calls[0]
    assert payload["model"] == "haiku"


def test_dispatch_smoke_model_pin_ignores_models_labels(
    gtk_and_server_config: Config,
) -> None:
    """#2168: the Test stage's difficulty is a property of the repo's test
    command, never the issue's tier label — mirrors #1430's review-path
    decision. A `models.labels` entry that would route a `type="work"`
    dispatch to `opus` must NOT leak into the Test stage's model pin; it
    must still resolve to `models.default`. Guards against re-introducing
    the #1798 label leak through this new path."""
    cfg = replace(
        gtk_and_server_config,
        models=replace(
            gtk_and_server_config.models,
            default="sonnet",
            labels={"tier:large": "opus"},
        ),
    )
    client = _FakeClient({"id": "smoke-1"})
    result = dispatch_smoke(
        _completed(), Board(), cfg,
        http_client=client,
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert result is not None
    assert result.model == "sonnet"

    assert len(client.calls) == 1
    _, payload = client.calls[0]
    assert payload["model"] == "sonnet"


def test_dispatch_smoke_refuses_machine_whose_probe_contradicts_its_capability(
    gtk_and_server_config: Config,
) -> None:
    """#1570 D: desktop-a *claims* gtk in coordinator.yml, but its own
    /health probe (#1570 B) says GTK4 isn't actually installed there —
    dispatch_smoke must refuse to route rather than dispatch a worker that
    fails deep into a smoke run for an unrelated-looking reason."""
    board = Board()
    client = _FakeClient(
        {"id": "smoke-1"},
        health={
            "tool_versions": {
                "gtk4": {
                    "found": False, "version": None, "min_version": None,
                    "meets_floor": None, "capability": "gtk", "ok": False,
                },
            }
        },
    )
    result = dispatch_smoke(
        _completed(machine="server"), board, gtk_and_server_config,
        http_client=client,
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert result is None
    assert board.active == []
    # Refused before ever POSTing /assign.
    assert client.calls == []
    assert client.get_calls == ["http://desktop-a.tail:7433/health"]


def test_dispatch_smoke_proceeds_when_health_has_no_tool_versions(
    gtk_and_server_config: Config,
) -> None:
    """#1570 D fails OPEN on missing telemetry: an agent that predates
    #1570 B (no `tool_versions` in /health) must not block smoke dispatch
    fleet-wide during rollout — only an explicit probe failure refuses."""
    board = Board()
    client = _FakeClient({"id": "smoke-2"}, health={})
    result = dispatch_smoke(
        _completed(machine="server"), board, gtk_and_server_config,
        http_client=client,
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert result is not None
    assert result.machine_name == "desktop-a"
    assert len(client.calls) == 1


def test_dispatch_smoke_marks_parent_test_state_running(
    gtk_and_server_config: Config,
) -> None:
    """#1395/#1426: dispatching the Test stage as a real assignment must not
    reopen the #1395 gap — the parent work row's `test_state` flips to
    'running' the moment the smoke assignment is dispatched, the same
    marker `coord test --running` set for the old local-subprocess path, so
    the board/TUI reads Test as Active for the run's duration instead of
    idle."""
    parent = _completed(machine="server")
    board = Board(completed=[parent])
    result = dispatch_smoke(
        parent, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-run"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert result is not None
    assert parent.test_state == "running"


def test_dispatch_smoke_uses_default_command_when_set(
    gtk_and_server_config: Config,
) -> None:
    cfg = replace(
        gtk_and_server_config,
        smoke_tests=replace(
            gtk_and_server_config.smoke_tests,
            default_command="make smoke",
        ),
    )
    client = _FakeClient({"id": "s2"})
    result = dispatch_smoke(
        _completed(), Board(), cfg, http_client=client,
        diff_lookup=lambda repo, branch: ["src/gtk/x.c"],
    )
    assert result is not None
    assert "make smoke" in client.calls[0][1]["briefing"]


def test_dispatch_smoke_returns_none_on_http_failure(
    gtk_and_server_config: Config,
) -> None:
    import httpx

    class _Bad:
        def post(self, url, *, json, timeout):
            raise httpx.ConnectError("unreachable")

        def get(self, url, *, timeout):
            raise httpx.ConnectError("unreachable")

    board = Board()
    result = dispatch_smoke(
        _completed(), board, gtk_and_server_config,
        http_client=_Bad(),
        diff_lookup=lambda repo, branch: ["src/gtk/x.c"],
    )
    assert result is None
    assert board.active == []


def test_dispatch_smoke_returns_none_when_no_capable_machine(
    repo: Repo,
) -> None:
    cfg = Config(
        repos=[repo],
        machines=[_machine("server", "server.tail", caps=["python"])],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[SmokeRule(files=["src/gtk/"], requires=["gtk"])],
        ),
    )
    result = dispatch_smoke(
        _completed(), Board(), cfg,
        http_client=_FakeClient({"id": "x"}),
        diff_lookup=lambda repo, branch: ["src/gtk/x.c"],
    )
    assert result is None


# ── #1672: candidate-list fallback + one-shot unroutable report ─────────────
#
# #1678 (2026-08-01): `dispatch_smoke` picked ONE capability-matched machine,
# its `/health` probe read UNMET, and the router refused — correctly (#1570 D)
# — and then stopped, even though two other machines declared the same
# capability. The Test stage never started, no smoke row was ever created, and
# the identical refusal re-logged every 30 s to the daemon journal with nothing
# on the board to show for it.


def _gtk_probe(*, found: bool) -> dict:
    """A `/health` body whose gtk4 probe reports `found`."""
    return {
        "tool_versions": {
            "gtk4": {
                "found": found,
                "version": "4.12.0" if found else None,
                "min_version": None,
                "meets_floor": True if found else None,
                "capability": "gtk",
                "ok": found,
            },
        }
    }


class _MultiHostClient:
    """Fake httpx client with PER-HOST `/health` and `/assign` behaviour.

    `_FakeClient` answers every host identically, which cannot express the
    #1672 case at all (first machine unhealthy, second healthy). Keyed by
    hostname so a test can say exactly which machine is broken and how.
    """

    def __init__(
        self,
        *,
        health: dict[str, dict] | None = None,
        assign: dict[str, dict | Exception] | None = None,
        default_assign: dict | None = None,
    ) -> None:
        self._health = health or {}
        self._assign = assign or {}
        self._default_assign = default_assign or {"id": "smoke-ok"}
        self.get_calls: list[str] = []
        self.calls: list[tuple[str, dict]] = []

    @staticmethod
    def _host(url: str) -> str:
        return url.split("//", 1)[1].split(":", 1)[0]

    @property
    def probed_hosts(self) -> list[str]:
        return [self._host(u) for u in self.get_calls]

    @property
    def assigned_hosts(self) -> list[str]:
        return [self._host(u) for u, _ in self.calls]

    def get(self, url, *, timeout) -> _FakeResp:
        self.get_calls.append(url)
        return _FakeResp(self._health.get(self._host(url), {}))

    def post(self, url, *, json, timeout) -> _FakeResp:
        self.calls.append((url, json))
        outcome = self._assign.get(self._host(url), self._default_assign)
        if isinstance(outcome, Exception):
            raise outcome
        return _FakeResp(outcome)


@pytest.fixture
def three_gtk_config(repo: Repo) -> Config:
    """One incapable worker machine + THREE machines declaring `gtk`.

    Mirrors the #1678 fleet shape (three machines declared `rust`; the router
    only ever tried one). `server` deliberately lacks gtk so every test here
    also proves capability matching is never relaxed to make routing succeed.
    """
    return Config(
        repos=[repo],
        machines=[
            _machine("server", "server.tail", caps=["python"], path="/srv/api"),
            _machine("desktop-a", "desktop-a.tail", caps=["python", "gtk"], path="/a/api"),
            _machine("desktop-b", "desktop-b.tail", caps=["python", "gtk"], path="/b/api"),
            _machine("desktop-c", "desktop-c.tail", caps=["python", "gtk"], path="/c/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[SmokeRule(files=["src/gtk/"], requires=["gtk"])],
        ),
    )


_GTK_DIFF = ["src/gtk/window.c"]


@pytest.fixture(autouse=True)
def _clear_soft_report_memo():
    """`coord.smoke._SOFT_REPORTS_SEEN` is process-global (it is what makes a
    transient dead end log once per daemon rather than every 30 s) — reset it
    around every test so one test's report can't silence another's."""
    from coord.smoke import _SOFT_REPORTS_SEEN

    _SOFT_REPORTS_SEEN.clear()
    yield
    _SOFT_REPORTS_SEEN.clear()


# ── rank_smoke_machines ─────────────────────────────────────────────────────


def test_rank_smoke_machines_returns_every_capable_machine_best_first(
    three_gtk_config: Config,
) -> None:
    from coord.smoke import rank_smoke_machines

    ranked = rank_smoke_machines(["gtk"], "api", "server", Board(), three_gtk_config)
    assert [c.machine.name for c in ranked] == ["desktop-a", "desktop-b", "desktop-c"]
    # The incapable worker machine is NOT in the list — capability matching is
    # the one thing a fallback must never relax.
    assert "server" not in [c.machine.name for c in ranked]


def test_rank_smoke_machines_excludes_named_machines(
    three_gtk_config: Config,
) -> None:
    """#4532: `exclude_machines` drops a candidate regardless of
    capability/idle state — it's what routes a baseline-red-inconclusive
    re-dispatch (`dispatch_pending_smoke`) away from the host whose own
    merge-base just read red, since running the identical suite there
    again would answer nothing new."""
    from coord.smoke import rank_smoke_machines

    ranked = rank_smoke_machines(
        ["gtk"], "api", "server", Board(), three_gtk_config,
        exclude_machines=frozenset({"desktop-a"}),
    )
    assert [c.machine.name for c in ranked] == ["desktop-b", "desktop-c"]


def test_rank_smoke_machines_head_is_exactly_pick_smoke_machine(
    three_gtk_config: Config, gtk_and_server_config: Config,
) -> None:
    """The refactor must not move the FIRST choice — only add the tail."""
    from coord.smoke import rank_smoke_machines

    boards = [
        Board(),
        Board(active=[replace(_completed(machine="desktop-a"), status="running")]),
    ]
    for cfg in (three_gtk_config, gtk_and_server_config):
        for board in boards:
            for worker in ("server", "desktop-a", "nowhere"):
                for prefer in (True, False):
                    ranked = rank_smoke_machines(
                        ["gtk"], "api", worker, board, cfg, prefer_worker=prefer,
                    )
                    pick = pick_smoke_machine(
                        ["gtk"], "api", worker, board, cfg, prefer_worker=prefer,
                    )
                    head = ranked[0].machine.name if ranked else None
                    assert head == (pick.machine.name if pick else None)


def test_rank_smoke_machines_puts_idle_before_busy(
    three_gtk_config: Config,
) -> None:
    busy = replace(_completed(machine="desktop-a"), status="running")
    board = Board(active=[busy])
    from coord.smoke import rank_smoke_machines

    ranked = rank_smoke_machines(["gtk"], "api", "server", board, three_gtk_config)
    names = [c.machine.name for c in ranked]
    assert names == ["desktop-b", "desktop-c", "desktop-a"]
    assert len(set(names)) == len(names)  # each candidate appears once


def test_rank_smoke_machines_empty_when_capability_unmatched(
    three_gtk_config: Config,
) -> None:
    from coord.smoke import rank_smoke_machines

    assert rank_smoke_machines(["cuda"], "api", "server", Board(), three_gtk_config) == []


# ── #3455 review: prefer a native candidate over the warm-cache worker ──────


@pytest.fixture
def wsl_and_native_windows_config(repo: Repo) -> Config:
    """`dell64` declares the bare `windows` capability from inside WSL (the
    quadraui#1077 incident shape); `realwin` declares the paired
    `windows-native` proof too."""
    return Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk", "windows"], path="/d/api"),
            _machine(
                "realwin", "realwin.tail",
                caps=["gtk", "windows", "windows-native"], path="/r/api",
            ),
        ],
        smoke_tests=SmokeTestsConfig(native_execution_capabilities=["windows"]),
    )


def test_rank_smoke_machines_prefers_native_over_the_wsl_worker(
    wsl_and_native_windows_config: Config,
) -> None:
    """The #3455 review's own scenario: the fleet has BOTH a genuinely
    native machine and a WSL-only one satisfying the bare `windows`
    capability — dispatch must prefer the native one even though the WSL
    machine is the (idle) worker with the warm build cache."""
    from coord.smoke import rank_smoke_machines

    ranked = rank_smoke_machines(
        ["windows"], "api", "dell64", Board(), wsl_and_native_windows_config,
    )
    assert [c.machine.name for c in ranked] == ["realwin", "dell64"], (
        "a native-verified machine must outrank the non-native worker for a "
        "leg that needs native execution (#3455)"
    )


def test_rank_smoke_machines_still_falls_back_to_the_wsl_worker_alone(
    repo: Repo,
) -> None:
    """No native alternative exists anywhere in the fleet — the WSL worker
    must still be dispatched (the #3455 fix downstream, `coord.notify.
    _record_smoke_verdict`, is what flags the resulting verdict; routing has
    nothing better to offer here)."""
    from coord.smoke import rank_smoke_machines

    cfg = Config(
        repos=[repo],
        machines=[_machine("dell64", "dell64.tail", caps=["gtk", "windows"])],
        smoke_tests=SmokeTestsConfig(native_execution_capabilities=["windows"]),
    )
    ranked = rank_smoke_machines(["windows"], "api", "dell64", Board(), cfg)
    assert [c.machine.name for c in ranked] == ["dell64"]


def test_rank_smoke_machines_native_preference_does_not_affect_other_caps(
    three_gtk_config: Config,
) -> None:
    """A leg that needs no `native_execution_capabilities` member at all
    (the overwhelming majority, including every pre-#3455 config) must rank
    exactly as before — `gtk` isn't in `native_execution_capabilities`."""
    from coord.smoke import rank_smoke_machines

    ranked = rank_smoke_machines(["gtk"], "api", "desktop-a", Board(), three_gtk_config)
    assert [c.machine.name for c in ranked][0] == "desktop-a", (
        "the idle worker's warm-cache preference must be untouched when "
        "native execution isn't even in question"
    )


# ── #2636: rank_smoke_machines consults pause state ─────────────────────────
#
# claude-coordinator#2569, 2026-08-22/23: a smoke leg landed on elitebook 82
# minutes into its declared `quiet_hours` window, and the operator suspended
# the machine ten minutes later — exactly what "no new dispatch in this
# window" invites. `rank_smoke_machines` consulted no pause state of any
# kind. The fix routes candidates through `paused_set` — #2636 originally
# used the #2240 `follow_on_paused_set` spelling so a release cordon would
# not block the tail of work already in flight, but #3599 (2026-10-04)
# found that bypass kept re-landing a multi-leg drive's smoke/review/fix
# legs on the exact host the cordon was waiting to drain, so a cordon now
# filters a smoke candidate out same as any other pause.


def test_rank_smoke_machines_skips_a_machine_inside_quiet_hours(
    three_gtk_config: Config,
) -> None:
    from datetime import datetime, time, timezone

    from coord.models import QuietHours
    from coord.smoke import rank_smoke_machines

    quiet_cfg = replace(
        three_gtk_config,
        machines=[
            m if m.name != "desktop-a" else replace(
                m, quiet_hours=QuietHours(start=time(22, 0), end=time(8, 0), tz="UTC"),
            )
            for m in three_gtk_config.machines
        ],
    )
    inside_window = datetime(2026, 8, 23, 5, 22, tzinfo=timezone.utc)  # 22:00-08:00
    outside_window = datetime(2026, 8, 23, 12, 0, tzinfo=timezone.utc)

    ranked = rank_smoke_machines(
        ["gtk"], "api", "server", Board(), quiet_cfg, now=inside_window,
    )
    names = [c.machine.name for c in ranked]
    # desktop-a declares gtk and would otherwise rank first (config order) —
    # it must be filtered by quiet hours, not merely reordered.
    assert "desktop-a" not in names
    assert names == ["desktop-b", "desktop-c"]

    # Outside its window the same machine is a normal, rankable candidate.
    ranked_awake = rank_smoke_machines(
        ["gtk"], "api", "server", Board(), quiet_cfg, now=outside_window,
    )
    assert "desktop-a" in [c.machine.name for c in ranked_awake]


def test_rank_smoke_machines_incident_shape_routes_to_the_idle_non_quiet_worker(
    repo: Repo,
) -> None:
    """The exact #2569 incident: the worker's own machine declares no quiet
    hours and is idle; the OTHER capability-matched machine is inside its
    quiet-hours window right now. Smoke must route to the worker — which is
    both the correct machine (#1402: warm build cache) and the only one not
    filtered out."""
    from datetime import datetime, time, timezone

    from coord.models import QuietHours
    from coord.smoke import rank_smoke_machines

    precision = _machine("precision", "precision.tail", caps=["python"], path="/p/api")
    elitebook = replace(
        _machine("elitebook", "elitebook.tail", caps=["python"], path="/e/api"),
        quiet_hours=QuietHours(start=time(22, 0), end=time(8, 0), tz="America/Chicago"),
    )
    cfg = Config(
        repos=[repo],
        machines=[elitebook, precision],
        smoke_tests=SmokeTestsConfig(auto_queue=True, capability_rules=[]),
    )
    # 2026-08-22 23:22 CDT == 2026-08-23 04:22 UTC — 82 minutes into the window,
    # the exact moment smoke leg 4aad0a84b510 was dispatched to elitebook.
    quiet_moment = datetime(2026, 8, 23, 4, 22, tzinfo=timezone.utc)

    ranked = rank_smoke_machines(
        [], "api", "precision", Board(), cfg, now=quiet_moment,
    )
    assert [c.machine.name for c in ranked] == ["precision"]


def test_rank_smoke_machines_skips_an_explicitly_paused_machine(
    three_gtk_config: Config,
) -> None:
    from coord.machine_pause import local_pause
    from coord.smoke import rank_smoke_machines

    local_pause("desktop-a")

    ranked = rank_smoke_machines(["gtk"], "api", "server", Board(), three_gtk_config)
    names = [c.machine.name for c in ranked]
    assert "desktop-a" not in names
    assert names == ["desktop-b", "desktop-c"]


def test_rank_smoke_machines_filters_a_cordoned_machine(
    three_gtk_config: Config,
) -> None:
    """#3599: a release cordon means "no NEW work", and a smoke leg is no
    longer exempt from that — #2240/#2636 originally exempted it on the
    theory that a smoke leg is the tail of work already in flight, but a
    multi-leg drive can re-dispatch indefinitely, and the exemption kept
    re-landing legs on the exact host the cordon was waiting to drain
    (vimcode#1745). A cordoned machine is now filtered out of the ranking
    exactly like an explicitly paused one."""
    from coord.machine_pause import local_set_cordon
    from coord.smoke import rank_smoke_machines

    local_set_cordon("desktop-a", target_version="0.5.77")

    ranked = rank_smoke_machines(["gtk"], "api", "server", Board(), three_gtk_config)
    names = [c.machine.name for c in ranked]
    assert "desktop-a" not in names
    assert names == ["desktop-b", "desktop-c"]


def test_rank_smoke_machines_operator_set_quiet_hours_bind_same_as_config(
    three_gtk_config: Config,
) -> None:
    """#2146: a window set via `coord quiet-hours` (no `quiet_hours:` block
    in `coordinator.yml` at all) must bind exactly like a config-declared
    one — the fix must go through `follow_on_paused_set`/
    `_quiet_covered_names`, never re-read `Machine.quiet_hours` directly,
    which would miss operator-set windows entirely."""
    from datetime import datetime, timezone

    from coord.machine_pause import local_set_quiet_hours
    from coord.smoke import rank_smoke_machines

    # None of `three_gtk_config`'s machines declare a `quiet_hours:` block —
    # this window comes ENTIRELY from the operator-set store.
    local_set_quiet_hours("desktop-a", start="22:00", end="08:00", tz="UTC")
    inside_window = datetime(2026, 8, 23, 5, 22, tzinfo=timezone.utc)

    ranked = rank_smoke_machines(
        ["gtk"], "api", "server", Board(), three_gtk_config, now=inside_window,
    )
    names = [c.machine.name for c in ranked]
    assert "desktop-a" not in names
    assert names == ["desktop-b", "desktop-c"]


def test_dispatch_smoke_blocked_reason_names_pause_not_capability(
    three_gtk_config: Config,
) -> None:
    """#2636 acceptance: when every capability-matched machine is paused or
    quiet-covered, the recorded reason must say so — NOT the generic
    capability-shaped message, which would read as "no capable machine"
    while an operator stares at three capable machines (#1678's failure mode
    by a different route)."""
    from coord.machine_pause import local_pause

    for name in ("desktop-a", "desktop-b", "desktop-c"):
        local_pause(name)

    completed = _completed(machine="server")
    board = Board(completed=[completed])
    result = dispatch_smoke(
        completed, board, three_gtk_config,
        http_client=_MultiHostClient(),
        diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is None
    assert completed.test_state == "blocked"
    reason = completed.test_reason or ""
    assert "paused or inside its quiet-hours window" in reason
    for name in ("desktop-a", "desktop-b", "desktop-c"):
        assert name in reason
    # Must NOT read as a capability miss — all three machines DO declare gtk.
    assert "no configured machine declares capability" not in reason


def test_dispatch_smoke_a_wholly_cordoned_fleet_leaves_the_row_waiting(
    three_gtk_config: Config,
) -> None:
    """#3599 blocking review finding: with `rank_smoke_machines` now
    cordon-aware, every capability-matched machine being cordoned (and
    NOTHING ELSE — no explicit pause, no quiet-hours window) must NOT
    durably poison the row the way an explicit pause does. A release
    cordon is a bounded, self-clearing drain mechanism; stamping
    `test_state=blocked` here would wedge the row until a human runs
    `coord diagnose --stage test --reset`, converting the cordon's own
    TTL-bounded wait into an unbounded one — exactly the bug this closes."""
    from coord.machine_pause import local_set_cordon

    for name in ("desktop-a", "desktop-b", "desktop-c"):
        local_set_cordon(name, target_version="0.5.598")

    completed = _completed(machine="server")
    board = Board(completed=[completed])
    result = dispatch_smoke(
        completed, board, three_gtk_config,
        http_client=_MultiHostClient(),
        diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is None
    # The whole point: NOT durably blocked. `test_state` must stay whatever
    # it was before this call (not the sticky "blocked") so a later tick —
    # once the cordon lifts or expires — genuinely retries dispatch instead
    # of finding a verdict already recorded and skipping the row forever.
    assert completed.test_state != "blocked"


def test_dispatch_smoke_a_cordoned_fleet_still_recovers_after_the_cordon_lifts(
    three_gtk_config: Config,
) -> None:
    """End-to-end consequence of the fix above: the row is still
    re-dispatchable after the cordon that caused the dead end is cleared —
    the exact assertion the #3599 review called for, not just the
    picker-level `== []`."""
    from coord.machine_pause import local_clear_cordon, local_set_cordon

    for name in ("desktop-a", "desktop-b", "desktop-c"):
        local_set_cordon(name, target_version="0.5.598")

    completed = _completed(machine="server")
    board = Board(completed=[completed])
    client = _MultiHostClient()
    first = dispatch_smoke(
        completed, board, three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert first is None
    assert completed.test_state != "blocked"

    for name in ("desktop-a", "desktop-b", "desktop-c"):
        local_clear_cordon(name)

    second = dispatch_smoke(
        completed, board, three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert second is not None, (
        "the row must still be re-dispatchable once the cordon clears — a "
        "durable block here would require a manual `coord diagnose --reset`"
    )
    assert completed.test_state == "running"


def test_dispatch_smoke_a_machine_at_its_cargo_heavy_cap_leaves_the_row_waiting(
    repo: Repo, caplog: pytest.LogCaptureFixture,
) -> None:
    """#3692: the only capability-matched machine is not paused and not
    missing — it is merely at its #3673 cargo-heavy concurrency cap right
    now. That is a load snapshot, not an operator decision, and clears
    itself the moment the in-flight leg finishes — same self-clearing
    shape as a release cordon (#3599) — so it must NOT durably block the
    row, the reason must name the busy machine, and a later call once the
    machine is back under its cap must dispatch to it."""
    desktop = Machine(
        name="desktop-a",
        host="desktop-a.tail",
        capabilities=["python", "gtk"],
        repos=["api"],
        repo_paths={"api": "/a/api"},
        max_workers=1,
    )
    cfg = Config(
        repos=[repo],
        machines=[desktop],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[SmokeRule(files=["src/gtk/"], requires=["gtk"])],
        ),
    )
    completed = _completed(machine="server")
    busy_leg = Assignment(
        machine_name="desktop-a",
        repo_name="api",
        issue_number=99,
        issue_title="other in-flight work",
        briefing="Worker briefing",
        assignment_id="busy-leg",
        status="running",
        branch="other-branch",
        dispatched_at=0.0,
        type="work",
    )
    board = Board(completed=[completed], active=[busy_leg])

    with caplog.at_level("WARNING", logger="coord.smoke"):
        result = dispatch_smoke(
            completed, board, cfg,
            http_client=_MultiHostClient(),
            diff_lookup=lambda r, b: _GTK_DIFF,
        )

    assert result is None
    assert completed.test_state != "blocked", (
        "a machine that is merely busy at its cargo-heavy cap must leave "
        "the row re-dispatchable, not durably block it"
    )
    # Transient dead ends are logged, not written to the board — the
    # message must name the busy machine, not read as a generic
    # capability miss.
    logged = "\n".join(r.message for r in caplog.records)
    assert "desktop-a" in logged
    assert "cargo-heavy concurrency cap" in logged
    assert "no configured machine declares capability" not in logged

    # Once the in-flight leg clears, the machine is back under its cap and
    # the very next call dispatches to it.
    board.active.remove(busy_leg)
    second = dispatch_smoke(
        completed, board, cfg,
        http_client=_MultiHostClient(),
        diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert second is not None, (
        "the row must dispatch once the machine is back under its cap"
    )
    assert completed.test_state == "running"


def test_dispatch_smoke_a_mixed_pause_and_cordon_fleet_still_durably_blocks(
    three_gtk_config: Config,
) -> None:
    """The flip side of the cordon-only carve-out: when AT LEAST ONE
    capable machine is unavailable for a reason that will NOT self-clear
    (an explicit pause here), lifting the cordon alone would not make the
    row dispatchable — the durable block must still fire, same as before
    #3599, so this doesn't regress into never blocking at all."""
    from coord.machine_pause import local_pause, local_set_cordon

    local_set_cordon("desktop-a", target_version="0.5.598")
    for name in ("desktop-b", "desktop-c"):
        local_pause(name)

    completed = _completed(machine="server")
    board = Board(completed=[completed])
    result = dispatch_smoke(
        completed, board, three_gtk_config,
        http_client=_MultiHostClient(),
        diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is None
    assert completed.test_state == "blocked"
    reason = completed.test_reason or ""
    assert "cordoned for a release" in reason
    assert "desktop-a" in reason and "desktop-b" in reason and "desktop-c" in reason


# ── Fallback: try the NEXT capability-matched machine ───────────────────────


def test_dispatch_smoke_falls_back_to_next_machine_when_first_probe_unhealthy(
    three_gtk_config: Config,
) -> None:
    """#1672 acceptance: N machines declare C, the first probes unhealthy —
    route to the next healthy candidate instead of ending the stage."""
    board = Board()
    completed = _completed(machine="server")
    client = _MultiHostClient(health={
        "desktop-a.tail": _gtk_probe(found=False),   # declared gtk, probe says no
        "desktop-b.tail": _gtk_probe(found=True),
        "desktop-c.tail": _gtk_probe(found=True),
    })
    result = dispatch_smoke(
        completed, board, three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is not None
    assert result.machine_name == "desktop-b"
    assert board.active == [result]
    # Probed a then b, stopped as soon as one was healthy — c untouched.
    assert client.probed_hosts == ["desktop-a.tail", "desktop-b.tail"]
    assert client.assigned_hosts == ["desktop-b.tail"]
    assert client.calls[0][1]["repo_path"] == "/b/api"
    assert completed.test_state == "running"


def test_dispatch_smoke_walks_past_several_unhealthy_machines(
    three_gtk_config: Config,
) -> None:
    board = Board()
    client = _MultiHostClient(health={
        "desktop-a.tail": _gtk_probe(found=False),
        "desktop-b.tail": _gtk_probe(found=False),
        "desktop-c.tail": _gtk_probe(found=True),
    })
    result = dispatch_smoke(
        _completed(machine="server"), board, three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is not None
    assert result.machine_name == "desktop-c"
    assert client.probed_hosts == [
        "desktop-a.tail", "desktop-b.tail", "desktop-c.tail",
    ]


def test_dispatch_smoke_falls_back_when_first_machine_has_no_repo_path(
    repo: Repo,
) -> None:
    """A machine that declares the capability but has no `repo_paths` entry is
    the same class of dead end as an unhealthy probe — skip it, don't stop."""
    no_path = Machine(
        name="desktop-a", host="desktop-a.tail",
        capabilities=["python", "gtk"], repos=["api"], repo_paths={},
    )
    cfg = Config(
        repos=[repo],
        machines=[
            _machine("server", "server.tail", caps=["python"]),
            no_path,
            _machine("desktop-b", "desktop-b.tail", caps=["python", "gtk"], path="/b/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[SmokeRule(files=["src/gtk/"], requires=["gtk"])],
        ),
    )
    client = _MultiHostClient(health={
        "desktop-a.tail": _gtk_probe(found=True),
        "desktop-b.tail": _gtk_probe(found=True),
    })
    result = dispatch_smoke(
        _completed(machine="server"), Board(), cfg,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is not None
    assert result.machine_name == "desktop-b"


def test_dispatch_smoke_healthy_first_machine_dispatches_with_no_extra_probing(
    three_gtk_config: Config,
) -> None:
    """The ordinary case is unchanged: one probe, one POST, first candidate."""
    board = Board()
    client = _MultiHostClient(health={
        "desktop-a.tail": _gtk_probe(found=True),
        "desktop-b.tail": _gtk_probe(found=True),
        "desktop-c.tail": _gtk_probe(found=True),
    })
    result = dispatch_smoke(
        _completed(machine="server"), board, three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is not None
    assert result.machine_name == "desktop-a"
    assert client.probed_hosts == ["desktop-a.tail"]
    assert client.assigned_hosts == ["desktop-a.tail"]


def test_dispatch_smoke_fallback_never_routes_to_an_incapable_machine(
    three_gtk_config: Config,
) -> None:
    """The guardrail: a green Test verdict from a machine that cannot run the
    suite is far worse than a refusal. When EVERY gtk machine is unhealthy the
    router must not fall back to `server`, which never declared gtk."""
    board = Board()
    completed = _completed(machine="server")
    client = _MultiHostClient(health={
        "desktop-a.tail": _gtk_probe(found=False),
        "desktop-b.tail": _gtk_probe(found=False),
        "desktop-c.tail": _gtk_probe(found=False),
    })
    result = dispatch_smoke(
        completed, board, three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is None
    assert board.active == []
    assert client.calls == []                      # nothing dispatched anywhere
    assert "server.tail" not in client.probed_hosts
    assert completed.test_state == "blocked"       # not "passed", not "skipped"


# ── Dead end: reported once, on the row ─────────────────────────────────────


def test_dispatch_smoke_records_blocked_reason_when_all_candidates_unhealthy(
    three_gtk_config: Config,
) -> None:
    """#1672 acceptance: with no healthy candidate the reason is persisted
    where the TUI/CLI can render it — not only in the daemon log."""
    completed = _completed(machine="server")
    board = Board(completed=[completed])
    client = _MultiHostClient(health={
        f"desktop-{s}.tail": _gtk_probe(found=False) for s in "abc"
    })
    result = dispatch_smoke(
        completed, board, three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is None
    assert completed.test_state == "blocked"
    reason = completed.test_reason or ""
    # Names the capability and EVERY machine it tried, so the operator can act
    # from the board alone.
    assert "gtk" in reason
    for name in ("desktop-a", "desktop-b", "desktop-c"):
        assert name in reason
    assert "coord diagnose" in reason  # states the recovery command
    assert "#1672" in reason


def test_dispatch_smoke_blocked_reason_is_persisted_to_the_db(
    three_gtk_config: Config, coord_db,
) -> None:
    """The row the CLI (`coord gates`) and the TUI read is the DB row."""
    from coord.state import record_dispatched_assignment

    completed = _completed(machine="server")
    record_dispatched_assignment(assignment=completed, repo_github="acme/api")
    board = Board(completed=[completed])
    client = _MultiHostClient(health={
        f"desktop-{s}.tail": _gtk_probe(found=False) for s in "abc"
    })
    assert dispatch_smoke(
        completed, board, three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    ) is None

    row = coord_db.execute(
        "SELECT test_state, test_reason, smoke_test FROM assignments "
        "WHERE assignment_id=?", (completed.assignment_id,),
    ).fetchone()
    assert row["test_state"] == "blocked"
    assert "desktop-a" in row["test_reason"]
    # The legacy pass/fail mirror stays NULL: nothing is wrong with the
    # branch, so `coord fix` must not become dispatchable off the back of it.
    assert row["smoke_test"] is None


def test_dispatch_smoke_blocked_report_fires_once_not_every_tick(
    three_gtk_config: Config, caplog,
) -> None:
    """#1672 acceptance: a single visible reason, not a silent retry loop.

    The second pass must not re-probe the fleet, must not re-record and must
    not re-log — that 30 s spin (#1678) is as much the bug as picking one
    machine was."""
    completed = _completed(machine="server")
    board = Board(completed=[completed])
    client = _MultiHostClient(health={
        f"desktop-{s}.tail": _gtk_probe(found=False) for s in "abc"
    })
    with caplog.at_level("WARNING", logger="coord.smoke"):
        assert dispatch_smoke(
            completed, board, three_gtk_config,
            http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
        ) is None
        first_round_probes = list(client.probed_hosts)
        assert len(first_round_probes) == 3

        for _ in range(5):
            assert dispatch_smoke(
                completed, board, three_gtk_config,
                http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
            ) is None
    assert client.probed_hosts == first_round_probes  # no re-probing
    assert client.calls == []
    summaries = [
        r for r in caplog.records if "cannot be routed" in r.getMessage()
    ]
    assert len(summaries) == 1
    assert summaries[0].levelname == "ERROR"  # loud, not a routine warning


def test_dispatch_pending_smoke_skips_a_blocked_row(
    three_gtk_config: Config, monkeypatch,
) -> None:
    """The bulk scan is the tick loop — a reported row must drop out of it."""
    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    completed = _completed(machine="server")
    board = Board(completed=[completed])
    client = _MultiHostClient(health={
        f"desktop-{s}.tail": _gtk_probe(found=False) for s in "abc"
    })
    import coord.smoke as _smoke

    # #3182: `dispatch_pending_smoke` now calls the full-list
    # `_dispatch_smoke_legs` (so a capability fan-out isn't undercounted in
    # its own returned list) rather than the compat-wrapping `dispatch_smoke`
    # — patch the seam it actually calls.
    real = _smoke._dispatch_smoke_legs
    monkeypatch.setattr(
        _smoke, "_dispatch_smoke_legs",
        lambda c, b, cfg, **kw: real(
            c, b, cfg, http_client=client,
            diff_lookup=lambda r, br: _GTK_DIFF, **kw,
        ),
    )
    assert dispatch_pending_smoke(board, three_gtk_config) == []
    assert completed.test_state == "blocked"
    probes_after_first_tick = list(client.probed_hosts)

    # Later ticks: the row carries a verdict now, so the scan skips it.
    assert dispatch_pending_smoke(board, three_gtk_config) == []
    assert dispatch_pending_smoke(board, three_gtk_config) == []
    assert client.probed_hosts == probes_after_first_tick


def test_dispatch_smoke_records_blocked_when_zero_capable_machines(
    repo: Repo,
) -> None:
    """Zero capability-matched machines is the same loud single report — the
    pre-#1672 code logged a WARNING and left the row indistinguishable from
    "not started yet"."""
    cfg = Config(
        repos=[repo],
        machines=[_machine("server", "server.tail", caps=["python"])],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[SmokeRule(files=["src/gtk/"], requires=["gtk"])],
        ),
    )
    completed = _completed()
    result = dispatch_smoke(
        completed, Board(), cfg,
        http_client=_MultiHostClient(),
        diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is None
    assert completed.test_state == "blocked"
    assert "gtk" in (completed.test_reason or "")


def test_dispatch_smoke_fans_out_one_leg_per_partition(repo: Repo) -> None:
    """#3182 acceptance: a diff touching src/gtk/, src/win/, and src/macos/
    produces legs that between them execute all three, on machines that can
    each run their own — gtk+windows dispatch together to dell64 (the one
    machine that carries both), macos dispatches separately to macmini. This
    used to be an unroutable flat union (#3177's own acceptance test, before
    #3182 wired up the actual fan-out this partitioning was computed for)."""
    from coord.smoke import _dispatch_smoke_legs, smoke_leg_capabilities

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("precision", "precision.tail", caps=["gtk"], path="/p/api"),
            _machine("dell64", "dell64.tail", caps=["gtk", "windows"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/win/"], requires=["windows"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        ),
    )
    completed = _completed()
    diff = [
        "quadraui/src/gtk/a.rs",
        "quadraui/src/win/b.rs",
        "quadraui/src/macos/c.rs",
    ]
    board = Board()
    client = _MultiHostClient(assign={
        "dell64.tail": {"id": "dell64-leg"},
        "macmini.tail": {"id": "macmini-leg"},
    })
    legs = _dispatch_smoke_legs(
        completed, board, cfg, http_client=client, diff_lookup=lambda r, b: diff,
    )

    assert len(legs) == 2
    by_machine = {a.machine_name: a for a in legs}
    assert set(by_machine) == {"dell64", "macmini"}
    assert smoke_leg_capabilities(by_machine["dell64"].issue_title) == ("gtk", "windows")
    assert smoke_leg_capabilities(by_machine["macmini"].issue_title) == ("macos",)
    # Every leg landed on `board.active`, same as a single-leg dispatch.
    assert board.active == legs

    # The parent's aggregate verdict is "running", carrying the manifest that
    # `finalize_smoke_fanout` needs to fold the legs back together.
    assert completed.test_state == "running"
    reason = completed.test_reason or ""
    assert "[[smoke-fanout:" in reason
    assert "dell64-leg" in reason and "macmini-leg" in reason
    assert "gtk+windows" in reason and "macos" in reason


def test_dispatch_smoke_fanout_second_work_row_gets_its_own_legs(repo: Repo) -> None:
    """#3328 regression: `_find_leg_for_partition`'s dedupe used to match on
    ``(repo_name, branch, capabilities)`` alone, so a SECOND work row on the
    same branch (the ordinary shape after a review bounce or a `coord retry`)
    matched the FIRST row's already-terminal legs, credited them into its own
    fan-out manifest, and dispatched no legs of its own — wedging the second
    row's `test_state` at `"running"` with zero real children forever (the
    #2803 sweep can never find a child to roll a verdict up from).

    Every work row must end up with at least one `type="smoke"` child of its
    own — either a fresh leg, or a reused one whose `review_of_assignment_id`
    is re-keyed onto it. This asserts the "fresh leg" half of that contract.
    """
    from coord.smoke import _dispatch_smoke_legs

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk", "windows"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/win/"], requires=["windows"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        ),
    )
    branch = "issue-952-fix"

    # The FIRST work row's fan-out already ran to a terminal verdict — both
    # legs are `board.completed`, exactly the shape a finished Test stage
    # leaves behind.
    first_parent_id = "work-first-111"
    board = Board(
        completed=[
            Assignment(
                machine_name="dell64", repo_name="api", issue_number=952,
                issue_title="[smoke:gtk+windows] fix", briefing="b",
                assignment_id="leg-gtk-win-first", status="done",
                branch=branch, dispatched_at=1.0, finished_at=2.0,
                type="smoke", review_of_assignment_id=first_parent_id,
                test_state="passed",
            ),
            Assignment(
                machine_name="macmini", repo_name="api", issue_number=952,
                issue_title="[smoke:macos] fix", briefing="b",
                assignment_id="leg-macos-first", status="done",
                branch=branch, dispatched_at=1.0, finished_at=2.0,
                type="smoke", review_of_assignment_id=first_parent_id,
                test_state="passed",
            ),
        ],
    )

    # The SECOND work row — a review bounce / retry landed a new SHA on the
    # same branch.
    second_completed = _completed(
        machine="dell64", branch=branch, repo="api",
    )
    second_completed.assignment_id = "work-second-222"
    diff = [
        "quadraui/src/gtk/a.rs",
        "quadraui/src/win/b.rs",
        "quadraui/src/macos/c.rs",
    ]
    client = _MultiHostClient(assign={
        "dell64.tail": {"id": "dell64-leg-second"},
        "macmini.tail": {"id": "macmini-leg-second"},
    })

    legs = _dispatch_smoke_legs(
        second_completed, board, cfg, http_client=client,
        diff_lookup=lambda r, b: diff,
    )

    # The second row must get legs OF ITS OWN — not "zero, because the
    # first row's legs already looked handled".
    assert len(legs) == 2
    assert {a.review_of_assignment_id for a in legs} == {"work-second-222"}
    assert {a.assignment_id for a in legs} == {
        "dell64-leg-second", "macmini-leg-second",
    }

    # The manifest on the second row must name ITS OWN new legs, never the
    # first row's foreign leg ids.
    reason = second_completed.test_reason or ""
    assert "[[smoke-fanout:" in reason
    assert "dell64-leg-second" in reason and "macmini-leg-second" in reason
    assert "leg-gtk-win-first" not in reason
    assert "leg-macos-first" not in reason
    assert second_completed.test_state == "running"


def test_find_leg_for_partition_skips_a_leg_anchored_to_a_stale_head() -> None:
    """#4467: a candidate leg whose own `test_head_sha` disagrees with the
    branch's live head ran against a commit the branch has since moved past
    (a #241 conflict-fix push) — it must never be treated as "already
    handled", or the stale leg's own stale verdict gets folded straight
    into a brand-new round instead of a fresh leg ever being dispatched.
    """
    from coord.smoke import _find_leg_for_partition

    def _leg(head_sha: str | None, *, state: str = "failed") -> Assignment:
        return Assignment(
            machine_name="dell64", repo_name="api", issue_number=1,
            issue_title="[smoke:gtk] fix", briefing="b",
            assignment_id="leg-1", status="done", branch="issue-1-fix",
            dispatched_at=1.0, finished_at=2.0, type="smoke",
            review_of_assignment_id="work-1", test_state=state,
            test_head_sha=head_sha,
        )

    board_stale = Board(completed=[_leg("oldsha")])
    assert _find_leg_for_partition(
        board_stale, repo_name="api", branch="issue-1-fix",
        capabilities=("gtk",), review_of_assignment_id="work-1",
        current_head_sha="newsha",
    ) is None

    board_fresh = Board(completed=[_leg("newsha")])
    found = _find_leg_for_partition(
        board_fresh, repo_name="api", branch="issue-1-fix",
        capabilities=("gtk",), review_of_assignment_id="work-1",
        current_head_sha="newsha",
    )
    assert found is not None and found.assignment_id == "leg-1"

    # Fails open — exactly the #821/#1475 convention every other #1479
    # staleness check follows — whenever either SHA is unknown: a leg that
    # predates this anchor (`test_head_sha=None`) or an unresolvable live
    # SHA (`current_head_sha=None`) is still treated as "already handled".
    board_no_anchor = Board(completed=[_leg(None)])
    found = _find_leg_for_partition(
        board_no_anchor, repo_name="api", branch="issue-1-fix",
        capabilities=("gtk",), review_of_assignment_id="work-1",
        current_head_sha="newsha",
    )
    assert found is not None and found.assignment_id == "leg-1"

    found = _find_leg_for_partition(
        board_fresh, repo_name="api", branch="issue-1-fix",
        capabilities=("gtk",), review_of_assignment_id="work-1",
        current_head_sha=None,
    )
    assert found is not None and found.assignment_id == "leg-1"


def test_dispatch_smoke_fanout_stale_leg_is_not_reaggregated_onto_new_head(
    repo: Repo, coord_db, monkeypatch,
) -> None:
    """#4467 regression (quadraui#3631/#3624 live incidents): a fan-out
    leg's own verdict must only ever count for the head SHA it actually ran
    against. `_find_leg_for_partition` used to match a candidate leg purely
    on ``(repo, branch, capabilities, review_of_assignment_id)`` — with no
    notion of WHICH commit the branch was at when that leg ran — so a
    conflict-fix push that landed a new head on the same branch still
    "found" the OLD, pre-push legs (one FAILED, from before the base was
    fixed) as already handling this round, folded their stale verdict
    straight into a brand-new manifest, and dispatched nothing fresh for
    the new head at all.
    """
    from coord.smoke import (
        _capability_matched_machines,
        _dispatch_smoke_fanout,
        partition_capability_requirements,
    )
    from coord.state import _record_dispatched_assignment_local, get_connection

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        ),
    )
    branch = "issue-3631-fix"
    work_parent_id = "work-3631"

    # The FIRST round, dispatched against an OLD head: the gtk leg FAILED
    # (develop was broken at the time — the analogous quadraui#3653), the
    # macos leg PASSED. Both legs are terminal and carry the OLD head's
    # anchor.
    board = Board(
        completed=[
            Assignment(
                machine_name="dell64", repo_name="api", issue_number=3631,
                issue_title="[smoke:gtk] fix", briefing="b",
                assignment_id="leg-gtk-old", status="done",
                branch=branch, dispatched_at=1.0, finished_at=2.0,
                type="smoke", review_of_assignment_id=work_parent_id,
                test_state="failed", test_head_sha="oldsha",
            ),
            Assignment(
                machine_name="macmini", repo_name="api", issue_number=3631,
                issue_title="[smoke:macos] fix", briefing="b",
                assignment_id="leg-macos-old", status="done",
                branch=branch, dispatched_at=1.0, finished_at=2.0,
                type="smoke", review_of_assignment_id=work_parent_id,
                test_state="passed", test_head_sha="oldsha",
            ),
        ],
    )

    # The branch has since moved — a conflict-fix push landed a new head.
    monkeypatch.setattr("coord.github_ops.get_branch_sha", lambda *a, **k: "newsha")

    completed = _completed(machine="dell64", branch=branch, repo="api")
    completed.assignment_id = work_parent_id
    _record_dispatched_assignment_local(assignment=completed, repo_github="acme/api")

    diff = ["quadraui/src/gtk/a.rs", "quadraui/src/macos/c.rs"]
    client = _MultiHostClient(assign={
        "dell64.tail": {"id": "leg-gtk-new"},
        "macmini.tail": {"id": "leg-macos-new"},
    })

    def _capable_for(caps: list[str]) -> bool:
        return bool(_capability_matched_machines(caps, "api", cfg))

    partitions, unroutable = partition_capability_requirements(
        diff, cfg.smoke_tests.capability_rules, _capable_for,
    )
    assert not unroutable

    new_legs = _dispatch_smoke_fanout(
        completed, board, cfg, touched=diff, partitions=partitions,
        http_client=client,
    )

    # Both partitions get FRESH legs — neither the old FAILED gtk leg nor
    # the old PASSED macos leg is reused, since both ran against a head the
    # branch has since moved past.
    assert len(new_legs) == 2
    assert {a.assignment_id for a in new_legs} == {"leg-gtk-new", "leg-macos-new"}

    reason = completed.test_reason or ""
    assert "leg-gtk-new" in reason and "leg-macos-new" in reason
    assert "leg-gtk-old" not in reason and "leg-macos-old" not in reason
    # The aggregate is genuinely `running` again — not immediately re-folded
    # to `failed` from the stale leg's verdict.
    assert completed.test_state == "running"

    # Every freshly-dispatched leg — and the parent itself — is anchored to
    # the NEW head, so a LATER tick (`_find_leg_for_partition`) or
    # `coord.merge_queue.evaluate_smoke_verdict` can tell it apart from a
    # verdict recorded against a since-superseded one.
    rows = get_connection().execute(
        "SELECT assignment_id, test_head_sha FROM assignments "
        "WHERE assignment_id IN (?, ?, ?)",
        ("leg-gtk-new", "leg-macos-new", work_parent_id),
    ).fetchall()
    anchors = {r["assignment_id"]: r["test_head_sha"] for r in rows}
    assert anchors["leg-gtk-new"] == "newsha"
    assert anchors["leg-macos-new"] == "newsha"
    assert anchors[work_parent_id] == "newsha"


def test_dispatch_smoke_fanout_concurrent_ticks_never_double_dispatch_a_partition(
    repo: Repo, coord_db,
) -> None:
    """#3333 regression (quadraui#952): two coordinator ticks racing each
    other — both reading a board snapshot BEFORE either has recorded its own
    dispatch — must not both dispatch the same capability partition for the
    same work row. Before the atomic claim, `coord-notify.timer` and
    `coord-drive-queue.timer` both saw "no leg yet" for `[smoke:macos]` on a
    `max_workers=1` host and both dispatched — overrunning the host and
    silently corrupting the parent's `[[smoke-fanout:...]]` manifest (the
    second dispatch's write overwrote the first's).

    `claim_smoke_dispatch` lives on the shared DB (`coord.state`), not on
    either tick's own in-memory `Board` — so even though this test hands
    each call its own fresh, empty `Board` (exactly what two racing
    processes would each observe), the second call must still lose.
    """
    from coord.smoke import (
        _capability_matched_machines,
        _dispatch_smoke_fanout,
        partition_capability_requirements,
    )

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk", "windows"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/win/"], requires=["windows"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        ),
    )
    diff = [
        "quadraui/src/gtk/a.rs",
        "quadraui/src/win/b.rs",
        "quadraui/src/macos/c.rs",
    ]

    def _capable_for(caps: list[str]) -> bool:
        return bool(_capability_matched_machines(caps, "api", cfg))

    partitions, unroutable = partition_capability_requirements(
        diff, cfg.smoke_tests.capability_rules, _capable_for
    )
    assert not unroutable

    client_a = _MultiHostClient(assign={
        "dell64.tail": {"id": "leg-gtk-win-a"},
        "macmini.tail": {"id": "leg-macos-a"},
    })
    client_b = _MultiHostClient(assign={
        "dell64.tail": {"id": "leg-gtk-win-b"},
        "macmini.tail": {"id": "leg-macos-b"},
    })

    completed_a = _completed(machine="dell64", branch="issue-952-fix", repo="api")
    completed_a.assignment_id = "work-952"
    legs_a = _dispatch_smoke_fanout(
        completed_a, Board(), cfg, touched=diff, partitions=partitions,
        http_client=client_a,
    )
    assert len(legs_a) == 2
    assert {a.assignment_id for a in legs_a} == {"leg-gtk-win-a", "leg-macos-a"}

    # The second tick: a SEPARATE `Assignment` object (same assignment_id —
    # the same work row) and a SEPARATE, empty `Board` — it has no idea the
    # first tick dispatched anything.
    completed_b = _completed(machine="dell64", branch="issue-952-fix", repo="api")
    completed_b.assignment_id = "work-952"
    legs_b = _dispatch_smoke_fanout(
        completed_b, Board(), cfg, touched=diff, partitions=partitions,
        http_client=client_b,
    )

    assert legs_b == []
    # No machine was ever contacted for the second tick's dispatch — this
    # loses the atomic claim BEFORE ranking candidates or spending a real
    # `/assign` call, never after.
    assert client_b.calls == []


def test_dispatch_smoke_single_leg_concurrent_ticks_never_double_dispatch(
    gtk_and_server_config: Config, coord_db,
) -> None:
    """#3920 regression (claude-coordinator#3917/#3918): two coordinator
    ticks racing each other on the SINGLE-leg path — `passive_reconcile` and
    a short-lived `coord notify`/`coord drive-queue` process, both reading
    "nothing in flight yet" before either records its own dispatch — must
    not both dispatch a Test-stage leg for the same work row. Before the
    atomic claim, the dedupe here was board reads only
    (`has_active_followup`/`has_active_branch_followup`), so the second tick
    sailed straight through: the real incident's first leg died in ~40s on
    an environment-setup failure and recorded `test_state="failed"`, and the
    second leg's genuine ~18-minute passing run had nowhere left to land.

    `claim_smoke_dispatch` lives on the shared DB, not on either tick's own
    in-memory `Board` — so even though this test hands each call its own
    fresh, empty `Board` (exactly what two racing processes would each
    observe), the second call must still lose.
    """
    diff = lambda repo, branch: ["docs/README.md"]  # noqa: E731 — no capability rule matches

    completed_a = _completed()
    legs_a = dispatch_smoke(
        completed_a, Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "leg-a"}),
        diff_lookup=diff,
    )
    assert legs_a is not None
    assert legs_a.assignment_id == "leg-a"

    # The second tick: a separate `Assignment` object (same assignment_id —
    # the same work row) and a separate, empty `Board` — it has no idea the
    # first tick dispatched anything.
    completed_b = _completed()
    client_b = _FakeClient({"id": "leg-b"})
    legs_b = dispatch_smoke(
        completed_b, Board(), gtk_and_server_config,
        http_client=client_b,
        diff_lookup=diff,
    )

    assert legs_b is None
    # No machine was ever contacted for the second tick's dispatch — this
    # loses the atomic claim BEFORE ranking candidates or spending a real
    # `/assign` call, never after.
    assert client_b.calls == []


def test_dispatch_smoke_single_leg_claim_released_once_leg_self_reports(
    gtk_and_server_config: Config, coord_db,
) -> None:
    """#3920: once the dispatched single leg's own assignment reaches a
    terminal status, its claim must release — a legitimate LATER retry
    (an environmental death, `coord diagnose --stage test --reset`) must
    never find the row permanently stranded behind a claim nothing will
    ever release again, the same guarantee #3333 already gives the fan-out
    path."""
    from coord.smoke import SINGLE_LEG_SMOKE_PARTITION_TAG
    from coord.state import claim_smoke_dispatch, release_smoke_claim_if_row_is_smoke_leg

    diff = lambda repo, branch: ["docs/README.md"]  # noqa: E731

    completed = _completed()
    leg = dispatch_smoke(
        completed, Board(), gtk_and_server_config,
        http_client=_FakeClient({"id": "leg-self-report"}),
        diff_lookup=diff,
    )
    assert leg is not None

    # The claim is held — a fresh dispatch attempt for the same row loses it.
    assert claim_smoke_dispatch(
        completed.assignment_id or "", SINGLE_LEG_SMOKE_PARTITION_TAG,
    ) is False

    # The leg's own terminal-status write (worker self-report / `coord
    # notify` reap) releases it.
    release_smoke_claim_if_row_is_smoke_leg(leg.assignment_id or "")

    assert claim_smoke_dispatch(
        completed.assignment_id or "", SINGLE_LEG_SMOKE_PARTITION_TAG,
    ) is True


def test_dispatch_smoke_fanout_concurrent_ticks_on_different_partitions_never_drop_either(
    repo: Repo, coord_db,
) -> None:
    """#3333 review: the sequential regression above
    (`..._never_double_dispatch_a_partition`) only proves that a SECOND call
    for the same work row, running AFTER the first call already finished
    dispatching (and manifesting) both partitions, is a safe no-op — its own
    `leg_manifest` ends up empty and it never touches `test_reason` at all.

    It does not exercise the gap the review actually flagged: two ticks
    racing on DIFFERENT partitions of the SAME parent each win
    `claim_smoke_dispatch` for their own partition (the claim is scoped
    per-partition on purpose — a fan-out legitimately dispatches several
    legs for one parent) and each then reaches the final manifest stamp with
    only ITS OWN partial `leg_manifest`. Before the #3333-review fix,
    whichever call's `record_test_verdict` write landed LAST silently
    overwrote the other's real, live leg out of the parent's
    `[[smoke-fanout:...]]` manifest forever — nothing else ever re-derives
    it, so the dropped leg's eventual pass/fail was never folded into the
    aggregate.

    Simulated deterministically: pre-claim the `macos` partition (as if tick
    A already won that race and is still mid-flight — a real `/assign` POST
    hasn't landed yet, so nothing is on the board or in the DB's manifest
    for `macos`) before running tick B, which can then only ever see (and
    itself win/dispatch) the `gtk+windows` partition. Tick B's own
    `leg_manifest` is then a strict SUBSET of the full fan-out — exactly
    what a call that lost a partition race produces. Once tick A's own
    (slower) dispatch finally lands its leg through the same merge seam, the
    parent's manifest must name BOTH partitions, never just whichever call
    wrote last.
    """
    from coord.smoke import (
        _capability_matched_machines,
        _dispatch_smoke_fanout,
        _parse_fanout_manifest,
        partition_capability_requirements,
    )
    from coord.state import (
        claim_smoke_dispatch,
        load_assignment_test_reason,
        merge_smoke_fanout_manifest,
        record_dispatched_assignment,
    )

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk", "windows"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/win/"], requires=["windows"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        ),
    )
    diff = [
        "quadraui/src/gtk/a.rs",
        "quadraui/src/win/b.rs",
        "quadraui/src/macos/c.rs",
    ]

    def _capable_for(caps: list[str]) -> bool:
        return bool(_capability_matched_machines(caps, "api", cfg))

    partitions, unroutable = partition_capability_requirements(
        diff, cfg.smoke_tests.capability_rules, _capable_for
    )
    assert not unroutable

    # The parent work row itself must exist on the shared DB for the
    # manifest merge below to have somewhere real to land — in production
    # `completed` always already went through `record_dispatched_assignment`
    # when the work itself was dispatched.
    record_dispatched_assignment(
        assignment=replace(
            _completed(machine="dell64", branch="issue-952-fix", repo="api"),
            assignment_id="work-952",
        ),
        repo_github=repo.github,
    )

    # Tick A "wins" the macos partition's claim first (as if it read-and-
    # claimed before tick B ever ran) but is still slow dispatching it —
    # simulated by taking the claim directly, with no corresponding board/DB
    # leg yet.
    assert claim_smoke_dispatch("work-952", "macos") is True

    client_b = _MultiHostClient(assign={
        "dell64.tail": {"id": "leg-gtk-win-b"},
        "macmini.tail": {"id": "leg-macos-b"},
    })
    completed_b = _completed(machine="dell64", branch="issue-952-fix", repo="api")
    completed_b.assignment_id = "work-952"

    legs_b = _dispatch_smoke_fanout(
        completed_b, Board(), cfg, touched=diff, partitions=partitions,
        http_client=client_b,
    )

    # Tick B only ever dispatches gtk+windows — it lost the (pre-seeded)
    # macos claim race before it ever attempted to dispatch it, and never
    # spent a real /assign call on the partition it lost.
    assert len(legs_b) == 1
    assert legs_b[0].assignment_id == "leg-gtk-win-b"
    assert "macmini.tail" not in client_b.assigned_hosts

    # Tick A now finishes its (slower) dispatch and lands its own leg into
    # the SAME parent's manifest through the identical #3333-review merge
    # seam `_dispatch_smoke_fanout` itself uses.
    merge_smoke_fanout_manifest(
        assignment_id="work-952",
        new_entries=[("leg-macos-a", ("macos",), "make smoke")],
        total_partitions=2,
    )

    # Whichever call's write landed last, the parent's manifest must name
    # BOTH legs — never just the last writer's own partial view.
    reason = load_assignment_test_reason("work-952")
    legs = _parse_fanout_manifest(reason)
    assert legs is not None
    leg_ids = {leg_id for leg_id, _, _ in legs}
    assert leg_ids == {"leg-gtk-win-b", "leg-macos-a"}


# ── #3298: per-partition command resolution ─────────────────────────────────


def test_dispatch_smoke_fanout_uses_identical_command_when_no_rule_overrides(
    repo: Repo,
) -> None:
    """#3298 no-op case: when no `capability_rules` entry declares its own
    `command`, every partition resolves to the SAME repo-wide command it
    always produced pre-#3298, byte for byte — this must not move for a repo
    that hasn't opted in."""
    from coord.smoke import _dispatch_smoke_legs

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk", "windows"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/win/"], requires=["windows"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        ),
    )
    completed = _completed()
    diff = [
        "quadraui/src/gtk/a.rs",
        "quadraui/src/win/b.rs",
        "quadraui/src/macos/c.rs",
    ]
    board = Board()
    client = _MultiHostClient(assign={
        "dell64.tail": {"id": "dell64-leg"},
        "macmini.tail": {"id": "macmini-leg"},
    })
    legs = _dispatch_smoke_legs(
        completed, board, cfg, http_client=client, diff_lookup=lambda r, b: diff,
    )

    assert len(legs) == 2
    # `repo`'s fixture declares `test_command="make test"` and nothing else —
    # both the 2-partition (gtk+windows) leg and the macos leg must run the
    # identical repo-wide command.
    for leg in legs:
        assert "make test" in leg.briefing


def test_dispatch_smoke_fanout_scopes_rule_command_to_its_own_partition(
    repo: Repo,
) -> None:
    """#3298 acceptance: a `SmokeRule.command` declared on the rule that
    creates ONE partition wins for only that partition's leg; the sibling
    partition still gets the repo's `test_command`, not the override."""
    from coord.smoke import _dispatch_smoke_legs

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk", "windows"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/win/"], requires=["windows"]),
                SmokeRule(
                    files=["quadraui/src/macos/"], requires=["macos"],
                    command="pytest quadraui/tests/macos_suite",
                ),
            ],
        ),
    )
    completed = _completed()
    diff = [
        "quadraui/src/gtk/a.rs",
        "quadraui/src/win/b.rs",
        "quadraui/src/macos/c.rs",
    ]
    board = Board()
    client = _MultiHostClient(assign={
        "dell64.tail": {"id": "dell64-leg"},
        "macmini.tail": {"id": "macmini-leg"},
    })
    legs = _dispatch_smoke_legs(
        completed, board, cfg, http_client=client, diff_lookup=lambda r, b: diff,
    )

    assert len(legs) == 2
    by_machine = {a.machine_name: a for a in legs}
    assert "pytest quadraui/tests/macos_suite" in by_machine["macmini"].briefing
    # The rule-command must not leak into the sibling gtk+windows leg — it
    # still runs the repo-wide command.
    assert "pytest quadraui/tests/macos_suite" not in by_machine["dell64"].briefing
    assert "make test" in by_machine["dell64"].briefing


def test_partition_command_does_not_leak_into_a_sibling_partition() -> None:
    """#3298: a `command` on the rule that creates ONE partition must not
    resolve for a DIFFERENT partition, even though `resolve_rule_command`
    scans every declared rule — scoping the touched files to just the ones
    that put each partition on the board is what keeps it out."""
    rules = [
        SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
        SmokeRule(files=["quadraui/src/win/"], requires=["windows"]),
        SmokeRule(
            files=["quadraui/src/macos/"], requires=["macos"],
            command="pytest macos_suite",
        ),
    ]
    touched = [
        "quadraui/src/gtk/a.rs",
        "quadraui/src/win/b.rs",
        "quadraui/src/macos/c.rs",
    ]
    partitions, unroutable = partition_capability_requirements(
        touched, rules, _quadraui_capable_for,
    )
    assert unroutable == []
    by_caps = {frozenset(p.capabilities): p for p in partitions}
    gtk_windows = by_caps[frozenset({"gtk", "windows"})]
    macos = by_caps[frozenset({"macos"})]

    # The macos rule's command must not leak into the gtk+windows partition —
    # none of ITS OWN files (scoped by `partition_capability_requirements`)
    # match that rule.
    assert resolve_rule_command(list(gtk_windows.files), rules) is None

    resolved_macos = resolve_rule_command(list(macos.files), rules)
    assert resolved_macos is not None
    assert resolved_macos.command == "pytest macos_suite"


# ── Stage-decomposed commands (#3696) ───────────────────────────────────────


_GTK_WINDOWS_PARTITION = SmokePartition(capabilities=("gtk", "windows"), files=())
_MACOS_PARTITION = SmokePartition(capabilities=("macos",), files=())
_STAGE_PARTITIONS = [_GTK_WINDOWS_PARTITION, _MACOS_PARTITION]


def test_partition_command_stages_assigns_each_stage_to_exactly_one_partition() -> None:
    """#3696 acceptance: every declared stage lands in exactly one
    partition's list — no gap, no duplicate — when each stage's `requires`
    is covered by exactly one of the fan-out's partitions."""
    stages = [
        SmokeStage(name="build-gtk", command="cargo build --features gtk", requires=["gtk"]),
        SmokeStage(name="build-win", command="cargo build --features win", requires=["windows"]),
        SmokeStage(name="build-macos", command="cargo build --features macos", requires=["macos"]),
    ]
    assignments = partition_command_stages(stages, _STAGE_PARTITIONS)

    all_assigned = [s for group in assignments.values() for s in group]
    assert sorted(s.name for s in all_assigned) == ["build-gtk", "build-macos", "build-win"]
    assert len(all_assigned) == len(stages)

    gtk_windows_names = {s.name for s in assignments[_GTK_WINDOWS_PARTITION.capabilities]}
    macos_names = {s.name for s in assignments[_MACOS_PARTITION.capabilities]}
    assert gtk_windows_names == {"build-gtk", "build-win"}
    assert macos_names == {"build-macos"}
    # No stage name appears in more than one partition's list.
    assert gtk_windows_names.isdisjoint(macos_names)


def test_partition_command_stages_capability_agnostic_stage_goes_to_first_partition() -> None:
    """A stage with empty `requires` (e.g. a shared lint step) always lands
    on `partitions[0]` — every capability set is a superset of the empty
    set, so the first-match-wins rule picks the first partition."""
    stages = [SmokeStage(name="lint", command="make lint", requires=[])]
    assignments = partition_command_stages(stages, _STAGE_PARTITIONS)
    assert assignments == {_GTK_WINDOWS_PARTITION.capabilities: stages}


def test_partition_command_stages_falls_back_to_first_partition_when_unrouted() -> None:
    """#3696 "no gap" guarantee: a stage whose `requires` names a capability
    NO partition has still gets assigned — to `partitions[0]` — rather than
    silently vanishing from every leg's command."""
    stages = [
        SmokeStage(name="android", command="./gradlew test", requires=["android"]),
    ]
    assignments = partition_command_stages(stages, _STAGE_PARTITIONS)
    assert assignments == {_GTK_WINDOWS_PARTITION.capabilities: stages}


def test_partition_command_stages_empty_partitions_assigns_nothing() -> None:
    stages = [SmokeStage(name="lint", command="make lint")]
    assert partition_command_stages(stages, []) == {}


def test_resolve_stage_command_returns_none_when_repo_declares_no_stages() -> None:
    """Pre-#3696 behaviour: a repo that hasn't opted into `command_stages`
    gets `None` here every time, so `_dispatch_smoke_fanout` falls straight
    through to `resolve_smoke_command` unchanged."""
    smoke_cfg = SmokeTestsConfig()
    resolved = resolve_stage_command(smoke_cfg, _GTK_WINDOWS_PARTITION, _STAGE_PARTITIONS)
    assert resolved is None


def test_resolve_stage_command_returns_none_when_partition_owns_no_stage() -> None:
    smoke_cfg = SmokeTestsConfig(
        command_stages=(
            SmokeStage(name="build-macos", command="cargo build --features macos", requires=("macos",)),
        ),
    )
    resolved = resolve_stage_command(smoke_cfg, _GTK_WINDOWS_PARTITION, _STAGE_PARTITIONS)
    assert resolved is None


def test_resolve_stage_command_joins_owned_stages_with_and_and() -> None:
    smoke_cfg = SmokeTestsConfig(
        command_stages=(
            SmokeStage(name="build-gtk", command="cargo build --features gtk", requires=("gtk",)),
            SmokeStage(name="test-gtk", command="cargo test --features gtk", requires=("gtk",)),
            SmokeStage(name="build-macos", command="cargo build --features macos", requires=("macos",)),
        ),
    )
    resolved = resolve_stage_command(smoke_cfg, _GTK_WINDOWS_PARTITION, _STAGE_PARTITIONS)
    assert resolved is not None
    assert resolved.command == "cargo build --features gtk && cargo test --features gtk"
    assert resolved.from_stages is True
    assert resolved.ci_equivalent is False
    assert "command_stages" in resolved.source

    resolved_macos = resolve_stage_command(smoke_cfg, _MACOS_PARTITION, _STAGE_PARTITIONS)
    assert resolved_macos is not None
    assert resolved_macos.command == "cargo build --features macos"


def test_dispatch_smoke_fanout_scopes_stage_command_to_its_own_partition(
    repo: Repo,
) -> None:
    """#3696 acceptance: with `command_stages` declared, each partition's
    leg command contains only ITS OWN stages — never a stage another
    partition owns — so a macmini `[macos]` leg no longer runs the
    cross-target Windows build the `[gtk+windows]` leg already covers."""
    from coord.smoke import _dispatch_smoke_legs

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk", "windows"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/win/"], requires=["windows"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
            command_stages=(
                SmokeStage(name="build-gtk", command="cargo build --features gtk", requires=("gtk",)),
                SmokeStage(name="build-win", command="cargo build --features win", requires=("windows",)),
                SmokeStage(name="build-macos", command="cargo build --features macos", requires=("macos",)),
            ),
        ),
    )
    completed = _completed()
    diff = [
        "quadraui/src/gtk/a.rs",
        "quadraui/src/win/b.rs",
        "quadraui/src/macos/c.rs",
    ]
    board = Board()
    client = _MultiHostClient(assign={
        "dell64.tail": {"id": "dell64-leg"},
        "macmini.tail": {"id": "macmini-leg"},
    })
    legs = _dispatch_smoke_legs(
        completed, board, cfg, http_client=client, diff_lookup=lambda r, b: diff,
    )

    assert len(legs) == 2
    by_machine = {a.machine_name: a for a in legs}

    dell64_briefing = by_machine["dell64"].briefing
    macmini_briefing = by_machine["macmini"].briefing

    # Every declared stage's command appears in EXACTLY ONE leg's briefing —
    # no gap, no duplicate.
    for stage_command in (
        "cargo build --features gtk",
        "cargo build --features win",
        "cargo build --features macos",
    ):
        appears_in = [
            b for b in (dell64_briefing, macmini_briefing) if stage_command in b
        ]
        assert len(appears_in) == 1, (
            f"{stage_command!r} must appear in exactly one leg, found in {len(appears_in)}"
        )

    assert "cargo build --features macos" not in dell64_briefing
    assert "cargo build --features gtk" not in macmini_briefing
    assert "cargo build --features win" not in macmini_briefing


def test_dispatch_smoke_fanout_reports_unconfigured_command_naming_the_partition() -> None:
    """#3298: a partition whose OWN files resolve to no smoke command at all
    (no matching rule `command`, and the repo declares no
    `ci_command`/`test_command`/`smoke_tests.default_command` either) is
    reported naming THAT capability set — never silently attributed to the
    whole fan-out — while a sibling partition that DOES resolve a command
    still dispatches."""
    from coord.smoke import TEST_STATE_BLOCKED, _dispatch_smoke_legs

    bare_repo = Repo(
        name="api", github="acme/api", depends_on=[], default_branch="main",
    )
    cfg = Config(
        repos=[bare_repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk", "windows"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(
                    files=["quadraui/src/gtk/"], requires=["gtk"],
                    command="cargo test --features gtk",
                ),
                SmokeRule(files=["quadraui/src/win/"], requires=["windows"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        ),
    )
    completed = _completed(repo="api")
    diff = [
        "quadraui/src/gtk/a.rs",
        "quadraui/src/win/b.rs",
        "quadraui/src/macos/c.rs",
    ]
    board = Board()
    client = _MultiHostClient(assign={"dell64.tail": {"id": "dell64-leg"}})
    legs = _dispatch_smoke_legs(
        completed, board, cfg, http_client=client, diff_lookup=lambda r, b: diff,
    )

    # gtk+windows resolves via the gtk rule's own command and dispatches.
    assert len(legs) == 1
    assert legs[0].machine_name == "dell64"

    # macos has no command anywhere and is reported BLOCKED, naming macos —
    # not gtk/windows, which dispatched fine.
    assert completed.test_state == TEST_STATE_BLOCKED
    reason = completed.test_reason or ""
    assert "[macos]" in reason
    assert "#3298" in reason


def test_dispatch_smoke_unroutable_partition_fails_loudly_at_dispatch(
    repo: Repo,
) -> None:
    """#3182 acceptance: a matched rule's capability that NO configured
    machine declares at all is a config error, not a routing puzzle — it
    must fail loudly (naming the capability and the rule) at dispatch time,
    never a silent retry loop (#1678's shape). Neither rule has a capable
    machine here (dell64 only has `windows`), so there is no routable
    sibling to protect — the dispatch-everything-routable case this would
    otherwise collide with is covered separately by
    `test_dispatch_smoke_fanout_dispatches_routable_sibling_when_one_
    capability_set_is_wholly_unroutable` below (#3581 fix-round-1)."""
    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["windows"], path="/d/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        ),
    )
    completed = _completed()
    diff = ["quadraui/src/gtk/a.rs", "quadraui/src/macos/c.rs"]
    result = dispatch_smoke(
        completed, Board(), cfg,
        http_client=_MultiHostClient(), diff_lookup=lambda r, b: diff,
    )
    assert result is None
    assert completed.test_state == "blocked"
    reason = completed.test_reason or ""
    assert "macos" in reason
    assert "capability_rules[1]" in reason
    assert "quadraui/src/macos/" in reason


def test_dispatch_smoke_fanout_dispatches_routable_sibling_when_one_capability_set_is_wholly_unroutable(
    repo: Repo,
) -> None:
    """#3581 fix-round-1 (the review's blocking finding): a `platforms`-
    bearing rule where only SOME platforms have a capable host — the
    issue's own rollout scenario, a macOS host not yet onboarded — must
    still dispatch the routable Linux leg. Before this fix,
    `_dispatch_smoke_legs` reported the unroutable macOS capability set and
    returned `[]` BEFORE ever looking at the routable Linux partition,
    silently dropping a leg that was perfectly routable — smoke-testing the
    diff on NEITHER OS, which is exactly the regression the review called
    out against the issue's own stated goal."""
    from coord.smoke import TEST_STATE_BLOCKED, _dispatch_smoke_legs, smoke_leg_capabilities

    cfg = Config(
        repos=[repo],
        machines=[
            # Only linux is onboarded — no machine anywhere declares macos.
            _machine("precision", "precision.tail", caps=["rust", "linux"], path="/p/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["tui/"], requires=["rust"], platforms=["linux", "macos"]),
            ],
        ),
    )
    completed = _completed()
    board = Board()
    client = _MultiHostClient(assign={"precision.tail": {"id": "precision-leg"}})
    legs = _dispatch_smoke_legs(
        completed, board, cfg, http_client=client,
        diff_lookup=lambda r, b: ["tui/src/app.rs"],
    )

    # The routable Linux partition still dispatches — a sibling platform
    # with no capable host must not hold it back.
    assert len(legs) == 1
    assert legs[0].machine_name == "precision"
    assert smoke_leg_capabilities(legs[0].issue_title) == ("linux", "rust")
    assert board.active == legs

    # The unroutable macOS capability set is reported on the parent row —
    # never silently dropped — and the aggregate lands on BLOCKED (not a
    # misleadingly clean "running") so an operator sees the gap.
    assert completed.test_state == TEST_STATE_BLOCKED
    reason = completed.test_reason or ""
    assert "macos" in reason
    assert "rust" in reason


def test_dispatch_smoke_fanout_mixed_round_keeps_blocked_partition_visible(
    repo: Repo,
) -> None:
    """#3182 review (blocking finding): a mixed fan-out round — one partition
    dispatches fine (gtk, to desktop-a), a sibling partition (browser) is
    durably unroutable because its only capable candidate's own `/health`
    probe contradicts its declared capability (#1570 D — `node` missing) —
    must leave the parent's aggregate at ``TEST_STATE_BLOCKED``, naming
    browser, and must NOT silently re-stamp it "running" once the routable
    leg's manifest entry is folded in. Before the fix, the unconditional
    "running" stamp at the end of `_dispatch_smoke_fanout` clobbered the
    blocked verdict `_report_unroutable_smoke` had just written on the very
    same row, in the same call — and the blocked partition, never added to
    `leg_manifest`, would vanish from the manifest `finalize_smoke_fanout`
    later folds, letting the aggregate resolve to "passed" once the
    desktop-a leg passed, with the browser partition never having been
    tested at all."""
    from coord.smoke import TEST_STATE_BLOCKED, _dispatch_smoke_legs

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("desktop-a", "desktop-a.tail", caps=["gtk"], path="/d/api"),
            _machine("ci-box", "ci-box.tail", caps=["browser"], path="/c/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[
                SmokeRule(files=["src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["src/e2e/"], requires=["browser"]),
            ],
        ),
    )
    completed = _completed()
    diff = ["src/gtk/a.c", "src/e2e/b.spec.ts"]
    board = Board()
    client = _MultiHostClient(
        health={
            # ci-box declares "browser" in coordinator.yml, but its own probe
            # says `node` is missing — the #1570 D durable refusal (a
            # registered CAPABILITY_PREREQS tool), not a transient
            # connectivity failure.
            "ci-box.tail": {
                "tool_versions": {
                    "node": {
                        "found": False, "version": None, "min_version": None,
                        "meets_floor": None, "capability": "browser", "ok": False,
                    },
                },
            },
        },
        assign={"desktop-a.tail": {"id": "desktop-a-leg"}},
    )
    legs = _dispatch_smoke_legs(
        completed, board, cfg, http_client=client, diff_lookup=lambda r, b: diff,
    )

    # The routable partition still dispatches — a durably-unroutable sibling
    # must not hold back a partition that CAN run.
    assert len(legs) == 1
    assert legs[0].machine_name == "desktop-a"
    assert board.active == legs

    # The parent's aggregate must stay BLOCKED, naming browser — never
    # silently re-stamped "running" (which would erase the blocked verdict
    # and let a later `finalize_smoke_fanout` resolve the aggregate to
    # "passed" once the desktop-a leg lands, with browser never having been
    # tested).
    assert completed.test_state == TEST_STATE_BLOCKED
    reason = completed.test_reason or ""
    assert "browser" in reason
    assert "[[smoke-fanout:" not in reason  # no manifest written over it


def test_dispatch_smoke_transient_post_failure_leaves_the_row_redispatchable(
    three_gtk_config: Config,
) -> None:
    """A machine that is merely unreachable must NOT poison the row.

    It comes back; marking it blocked would cost the operator a manual reset
    for something the next tick fixes for free. Distinct from an explicit
    probe contradiction, which stays broken until somebody acts."""
    import httpx

    completed = _completed(machine="server")
    board = Board()
    client = _MultiHostClient(
        health={f"desktop-{s}.tail": _gtk_probe(found=True) for s in "abc"},
        assign={
            f"desktop-{s}.tail": httpx.ConnectError("unreachable") for s in "abc"
        },
    )
    result = dispatch_smoke(
        completed, board, three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is None
    assert board.active == []
    assert completed.test_state is None          # still eligible next tick
    # It genuinely tried every capable machine before giving up.
    assert client.assigned_hosts == [
        "desktop-a.tail", "desktop-b.tail", "desktop-c.tail",
    ]


def test_dispatch_smoke_transient_dead_end_is_logged_once_per_row(
    three_gtk_config: Config, caplog,
) -> None:
    """Re-dispatchable is not a licence to re-log every tick (#1672)."""
    import httpx

    completed = _completed(machine="server")
    client = _MultiHostClient(
        health={f"desktop-{s}.tail": _gtk_probe(found=True) for s in "abc"},
        assign={
            f"desktop-{s}.tail": httpx.ConnectError("unreachable") for s in "abc"
        },
    )
    with caplog.at_level("WARNING", logger="coord.smoke"):
        for _ in range(4):
            assert dispatch_smoke(
                completed, Board(), three_gtk_config,
                http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
            ) is None
    summaries = [
        r for r in caplog.records if "cannot be routed" in r.getMessage()
    ]
    assert len(summaries) == 1
    assert "re-dispatchable" in summaries[0].getMessage()


def test_dispatch_smoke_parks_when_every_candidate_is_host_unreachable_past_threshold(
    three_gtk_config: Config,
) -> None:
    """#4303: a connectivity blip stays re-dispatchable (the test above), but
    once EVERY capability-matched candidate has itself been continuously
    unreachable for `HOST_UNREACHABLE_LOST_MINUTES`, retrying forever is
    pointless — this parks the row with a `host-unreachable:` reason naming
    the machine(s) instead of leaving it to spin against the wall."""
    import time

    import httpx

    from coord.reconcile import (
        HOST_UNREACHABLE_LOST_MINUTES,
        HOST_UNREACHABLE_REASON_MARKER,
        record_machine_unreachable,
    )

    since = time.time() - (HOST_UNREACHABLE_LOST_MINUTES + 1) * 60.0
    for name in ("desktop-a", "desktop-b", "desktop-c"):
        record_machine_unreachable(name, now=since)
        # Simulate the streak staying continuously fresh across every tick
        # of the outage (`reconcile_completed_assignments` re-records a
        # failure every ~30s a `running` row's own poll keeps failing) —
        # a single backdated call alone would also read as idle-broken
        # (#4303: see `HOST_UNREACHABLE_STREAK_IDLE_SECONDS`), which is
        # correct for a host that HAS since recovered but wrong here,
        # where the outage is still ongoing as of this dispatch attempt.
        record_machine_unreachable(name, now=time.time())

    completed = _completed(machine="server")
    client = _MultiHostClient(
        health={f"desktop-{s}.tail": _gtk_probe(found=True) for s in "abc"},
        assign={
            f"desktop-{s}.tail": httpx.ConnectError("unreachable") for s in "abc"
        },
    )
    result = dispatch_smoke(
        completed, Board(), three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is None
    assert completed.test_state == "blocked"
    assert HOST_UNREACHABLE_REASON_MARKER in (completed.test_reason or "")


def test_dispatch_smoke_recovered_host_a_single_blip_does_not_park(
    three_gtk_config: Config,
) -> None:
    """#4303 review: a streak from an outage that ended long ago (no
    failure recorded since) must not make a later, unrelated transient
    `/assign` blip read as "every candidate is durably unreachable" — the
    row stays re-dispatchable instead of parking on a host that has
    actually recovered."""
    import time

    import httpx

    from coord.reconcile import (
        HOST_UNREACHABLE_LOST_MINUTES,
        HOST_UNREACHABLE_STREAK_IDLE_SECONDS,
        record_machine_unreachable,
    )

    # The outage ended well outside the idle window — nothing has recorded
    # a NEW failure since, exactly the shape a reaped row with no running
    # leg to keep polling it leaves behind.
    last_failure = time.time() - (HOST_UNREACHABLE_LOST_MINUTES + 1) * 60.0 - (
        HOST_UNREACHABLE_STREAK_IDLE_SECONDS + 60.0
    )
    for name in ("desktop-a", "desktop-b", "desktop-c"):
        record_machine_unreachable(name, now=last_failure)

    completed = _completed(machine="server")
    client = _MultiHostClient(
        health={f"desktop-{s}.tail": _gtk_probe(found=True) for s in "abc"},
        assign={
            f"desktop-{s}.tail": httpx.ConnectError("unreachable") for s in "abc"
        },
    )
    result = dispatch_smoke(
        completed, Board(), three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is None
    assert completed.test_state is None  # left re-dispatchable, never parked


def test_dispatch_smoke_falls_back_from_an_unreachable_machine_to_a_live_one(
    three_gtk_config: Config,
) -> None:
    import httpx

    board = Board()
    client = _MultiHostClient(
        health={f"desktop-{s}.tail": _gtk_probe(found=True) for s in "abc"},
        assign={"desktop-a.tail": httpx.ConnectError("unreachable")},
    )
    result = dispatch_smoke(
        _completed(machine="server"), board, three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    )
    assert result is not None
    assert result.machine_name == "desktop-b"


def test_dispatch_smoke_mixed_hard_and_transient_failures_do_not_block(
    three_gtk_config: Config,
) -> None:
    """Two machines are durably broken, one is just down — still transient
    overall, because the fleet may route successfully on the next tick."""
    import httpx

    completed = _completed(machine="server")
    client = _MultiHostClient(
        health={
            "desktop-a.tail": _gtk_probe(found=False),
            "desktop-b.tail": _gtk_probe(found=False),
            "desktop-c.tail": _gtk_probe(found=True),
        },
        assign={"desktop-c.tail": httpx.ConnectError("unreachable")},
    )
    assert dispatch_smoke(
        completed, Board(), three_gtk_config,
        http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
    ) is None
    assert completed.test_state is None


# ── #685: get_issue_test_mode ───────────────────────────────────────────────


def test_get_issue_test_mode_returns_none_when_no_row(coord_db) -> None:
    """Returns None when the issue isn't in the local cache."""
    from coord.state import get_issue_test_mode

    assert get_issue_test_mode("api", 42) is None


def test_get_issue_test_mode_returns_none_when_no_label(coord_db) -> None:
    """Returns None when the issue row has no test-mode label."""
    import json
    from coord.state import get_issue_test_mode

    coord_db.execute(
        "INSERT INTO issues (repo_name, number, title, body, state, labels, synced_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("api", 42, "Fix bug", "", "open", json.dumps(["coord", "status:ready"]), 1.0),
    )
    coord_db.commit()
    assert get_issue_test_mode("api", 42) is None


def test_get_issue_test_mode_returns_smoke(coord_db) -> None:
    """Returns 'smoke' when the test-mode:smoke label is present."""
    import json
    from coord.state import get_issue_test_mode

    coord_db.execute(
        "INSERT INTO issues (repo_name, number, title, body, state, labels, synced_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("api", 42, "Fix bug", "", "open", json.dumps(["coord", "test-mode:smoke"]), 1.0),
    )
    coord_db.commit()
    assert get_issue_test_mode("api", 42) == "smoke"


def test_get_issue_test_mode_returns_auto(coord_db) -> None:
    """Returns 'auto' when the test-mode:auto label is present."""
    import json
    from coord.state import get_issue_test_mode

    coord_db.execute(
        "INSERT INTO issues (repo_name, number, title, body, state, labels, synced_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("api", 42, "Fix bug", "", "open", json.dumps(["coord", "test-mode:auto"]), 1.0),
    )
    coord_db.commit()
    assert get_issue_test_mode("api", 42) == "auto"


# ── #685: reconcile smoke-gate respects test-mode:smoke ───────────────────


def test_reconcile_skips_auto_smoke_for_smoke_mode_issue(
    gtk_and_server_config: Config, coord_db
) -> None:
    """reconcile() must NOT auto-dispatch smoke when the issue has test-mode:smoke."""
    import json
    from unittest.mock import patch as _patch
    from coord.reconcile import reconcile
    from coord.state import save_board

    # Seed the issue with test-mode:smoke.
    coord_db.execute(
        "INSERT INTO issues (repo_name, number, title, body, state, labels, synced_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("api", 287, "GTK fix", "", "open", json.dumps(["coord", "test-mode:smoke"]), 1.0),
    )
    coord_db.commit()

    completed_work = _completed(machine="server")
    board = Board(active=[completed_work])
    save_board(board)

    def _fake_agent(_host: str, _port: int = 7433, **kw):
        return {
            "completed": [
                {"id": "abc123", "status": "done", "branch": "issue-287-fix"}
            ]
        }

    with _patch("coord.reconcile._query_agent", side_effect=_fake_agent):
        reconcile(board, gtk_and_server_config)

    # A smoke assignment must NOT have been appended to the board.
    smoke_assignments = [a for a in board.active if a.type == "smoke"]
    assert smoke_assignments == [], (
        "Expected no auto-smoke dispatch for test-mode:smoke issue; "
        f"got {smoke_assignments}"
    )


def test_reconcile_dispatches_auto_smoke_for_auto_mode_issue(
    gtk_and_server_config: Config, coord_db
) -> None:
    """reconcile() MUST call dispatch_smoke when the issue has test-mode:auto."""
    import json
    from unittest.mock import patch as _patch
    from coord.reconcile import reconcile
    from coord.state import save_board

    coord_db.execute(
        "INSERT INTO issues (repo_name, number, title, body, state, labels, synced_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("api", 287, "GTK fix", "", "open", json.dumps(["coord", "test-mode:auto"]), 1.0),
    )
    coord_db.commit()

    completed_work = _completed(machine="server")
    board = Board(active=[completed_work])
    save_board(board)

    def _fake_agent(_host: str, _port: int = 7433, **kw):
        return {
            "completed": [
                {"id": "abc123", "status": "done", "branch": "issue-287-fix"}
            ]
        }

    with _patch("coord.reconcile._query_agent", side_effect=_fake_agent), \
         _patch("coord.smoke._dispatch_smoke_legs", return_value=[]) as mock_dispatch:
        reconcile(board, gtk_and_server_config)
        assert mock_dispatch.called, (
            "Expected dispatch_smoke to be called for test-mode:auto issue"
        )


def test_reconcile_thin_client_respects_smoke_mode_via_daemon(
    gtk_and_server_config: Config, coord_db, monkeypatch
) -> None:
    """#906 regression: reconcile() runs from the thin-client-reachable `coord
    resume` (not just the daemon tick loop, as an earlier #906 allowlist
    comment incorrectly assumed). On a thin client the local `issues` table
    is an empty stub, so ``get_issue_test_mode`` must read the daemon's issue
    row rather than the local (empty) table and silently falling through to
    auto-dispatching a headless smoke test for an issue explicitly labeled
    ``test-mode:smoke``.

    #1946: that read is ``GET /issue/{repo}/{n}`` + ``test_mode_from_labels``,
    replacing the deprecated ``POST /issue-test-mode`` projection. What must
    not regress is the *outcome* — the daemon is consulted for this exact
    issue, and no smoke assignment is dispatched.
    """
    import coord.client as cc
    from unittest.mock import patch as _patch
    from coord.reconcile import reconcile
    from coord.state import save_board

    # Local `issues` table is EMPTY — mirrors the thin-client reality that
    # triggered the #906 bug (a local read would return None here even though
    # the issue really has test-mode:smoke on the daemon/GitHub).
    assert coord_db.execute("SELECT COUNT(*) FROM issues").fetchone()[0] == 0

    # Seed the board locally first (as-if state.py's autouse fixture wrote it
    # before board_service was configured) so this setup step itself doesn't
    # trip the thin-client local-board guard.
    completed_work = _completed(machine="server")
    board = Board(active=[completed_work])
    save_board(board)

    class _FakeSvc:
        url = "http://daemon:7435"
        token = "t"

    monkeypatch.setattr(cc, "resolve_board_service", lambda *a, **k: _FakeSvc())

    daemon_calls: list[tuple[str, int]] = []

    def _fake_fetch_issue(svc, repo_name, number, **kw):
        daemon_calls.append((repo_name, number))
        return {"repo_name": repo_name, "number": number,
                "labels": ["coord", "test-mode:smoke"]}

    monkeypatch.setattr(cc, "fetch_issue", _fake_fetch_issue)

    def _fake_agent(_host: str, _port: int = 7433, **kw):
        return {
            "completed": [
                {"id": "abc123", "status": "done", "branch": "issue-287-fix"}
            ]
        }

    with _patch("coord.reconcile._query_agent", side_effect=_fake_agent):
        reconcile(board, gtk_and_server_config)

    # The daemon was consulted for this exact issue.
    assert ("api", 287) in daemon_calls

    # No smoke assignment must have been auto-dispatched.
    smoke_assignments = [a for a in board.active if a.type == "smoke"]
    assert smoke_assignments == [], (
        "Expected no auto-smoke dispatch for test-mode:smoke issue even though "
        "the local `issues` table is empty (daemon has the real label) — "
        f"got {smoke_assignments}"
    )

    # The local issues table was never populated — proves no local fallback read.
    assert coord_db.execute("SELECT COUNT(*) FROM issues").fetchone()[0] == 0


def test_reconcile_thin_client_falls_back_to_local_on_daemon_error(
    gtk_and_server_config: Config, coord_db, monkeypatch
) -> None:
    """If the daemon read for test-mode fails, get_issue_test_mode fails open to
    the (empty) local DB — matching pre-#906 "no label" behaviour rather than
    raising and breaking the whole reconcile pass."""
    import coord.client as cc
    from unittest.mock import patch as _patch
    from coord.reconcile import reconcile
    from coord.state import save_board

    completed_work = _completed(machine="server")
    board = Board(active=[completed_work])
    save_board(board)

    class _FakeSvc:
        url = "http://daemon:7435"
        token = "t"

    monkeypatch.setattr(cc, "resolve_board_service", lambda *a, **k: _FakeSvc())
    # #1946: the read is GET /issue/{repo}/{n} now — the fail-open posture is
    # what this test pins, not which route fails.
    monkeypatch.setattr(
        cc,
        "fetch_issue",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("daemon down")),
    )

    def _fake_agent(_host: str, _port: int = 7433, **kw):
        return {
            "completed": [
                {"id": "abc123", "status": "done", "branch": "issue-287-fix"}
            ]
        }

    with _patch("coord.reconcile._query_agent", side_effect=_fake_agent), \
         _patch("coord.smoke._dispatch_smoke_legs", return_value=[]) as mock_dispatch:
        reconcile(board, gtk_and_server_config)

    # Falls open to "no label" behaviour → respects auto_queue=True → dispatches.
    assert mock_dispatch.called


# ── #1426: dispatch_pending_smoke — bulk backlog dispatch ───────────────────


def test_dispatch_pending_smoke_off_when_auto_queue_disabled(
    gtk_and_server_config: Config,
) -> None:
    cfg = replace(
        gtk_and_server_config,
        smoke_tests=replace(gtk_and_server_config.smoke_tests, auto_queue=False),
    )
    board = Board(completed=[_completed()])
    assert dispatch_pending_smoke(board, cfg) == []


# ── #3949: don't dispatch Test off passive_reconcile alone while the work
# worker's own completion is outstanding ────────────────────────────────────


def test_dispatch_pending_smoke_holds_first_dispatch_while_completion_outstanding(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """claude-coordinator#3917 (#3920) incident shape: `passive_reconcile`
    (`coord.reconcile.reconcile_completed_assignments`) flips a work row's
    `status` to `done` from a bare agent-status poll; the SLOWER completion
    record (`coord.notify.post_transition`'s `EVENT_COMPLETION` handling,
    tracked in the `coord.state.load_notified` ledger) hasn't landed yet.
    The row's first-ever Test dispatch must wait, not fire off that bare
    status flip alone."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr("coord.state.load_notified", lambda: {})

    row = replace(_completed(), test_state=None, finished_at=1000.0)
    board = Board(completed=[row])
    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config, now=1010.0)

    assert result == []
    assert not mock_dispatch.called, (
        "the work worker's completion hadn't been recorded yet and the "
        "bounded wait hasn't elapsed — Test must not dispatch"
    )


def test_dispatch_pending_smoke_dispatches_once_the_completion_arrives(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """Sibling of the test above: the SAME row, moments later, once
    `coord.notify.post_transition` has recorded the work worker's
    completion — Test dispatches right away, well inside the bounded
    wait."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr(
        "coord.state.load_notified",
        lambda: {"abc123": {"event": "completion", "posted_at": 1005.0}},
    )

    row = replace(_completed(), test_state=None, finished_at=1000.0)
    board = Board(completed=[row])
    with _patch("coord.smoke._dispatch_smoke_legs", return_value=[]) as mock_dispatch:
        dispatch_pending_smoke(board, gtk_and_server_config, now=1010.0)

    assert mock_dispatch.called, (
        "the work worker's completion landed — Test must dispatch "
        "without waiting out the rest of the bounded wait"
    )


def test_dispatch_pending_smoke_dispatches_after_the_bounded_wait_even_if_completion_never_arrives(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """A completion record that never arrives (a lost notify-drain pass,
    `coord-notify.timer` disabled fleet-wide) must not strand the row
    forever — once the bounded wait elapses, Test dispatches anyway."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr("coord.state.load_notified", lambda: {})

    row = replace(_completed(), test_state=None, finished_at=1000.0)
    board = Board(completed=[row])
    now = 1000.0 + TEST_DISPATCH_COMPLETION_WAIT_SECONDS + 1.0
    with _patch("coord.smoke._dispatch_smoke_legs", return_value=[]) as mock_dispatch:
        dispatch_pending_smoke(board, gtk_and_server_config, now=now)

    assert mock_dispatch.called, (
        "the bounded wait elapsed with no completion record — Test must "
        "dispatch anyway rather than strand the row"
    )


def test_dispatch_pending_smoke_skips_rows_with_a_test_state(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """A row that already has ANY test_state (passed/failed/skipped/running)
    must not be re-dispatched — it either has a verdict already, or someone
    (an interactive --smoke-of session, or an in-flight smoke assignment) is
    already handling it."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    for state in ("passed", "failed", "skipped", "running"):
        row = replace(_completed(), test_state=state)
        board = Board(completed=[row])
        with _patch("coord.smoke.dispatch_smoke") as mock_dispatch:
            result = dispatch_pending_smoke(board, gtk_and_server_config)
        assert result == []
        assert not mock_dispatch.called, f"must not dispatch for test_state={state!r}"


def test_dispatch_pending_smoke_skips_test_mode_smoke(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """test-mode:smoke means the TUI offers the interactive smoke agent — the
    bulk headless path must not auto-dispatch for it."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: "smoke")

    board = Board(completed=[_completed()])
    with _patch("coord.smoke.dispatch_smoke") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)
    assert result == []
    assert not mock_dispatch.called


def test_dispatch_pending_smoke_ignores_non_work_like_and_non_done_rows(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    review_row = replace(_completed(), type="review", assignment_id="r1")
    active_row = replace(_completed(), status="running", assignment_id="w2")
    board = Board(completed=[review_row, active_row])
    with _patch("coord.smoke.dispatch_smoke") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)
    assert result == []
    assert not mock_dispatch.called


def test_dispatch_pending_smoke_calls_dispatch_smoke_for_eligible_rows(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    eligible = _completed()
    board = Board(completed=[eligible])
    sentinel = object()
    # #3182: patches the full-list seam `dispatch_pending_smoke` actually
    # calls (`_dispatch_smoke_legs`, not the compat-wrapping `dispatch_smoke`
    # — see that function's docstring for why).
    with _patch(
        "coord.smoke._dispatch_smoke_legs", return_value=[sentinel],
    ) as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)
    assert mock_dispatch.called
    call_args = mock_dispatch.call_args
    assert call_args[0][0] is eligible
    assert result == [sentinel]


def test_infra_reclassified_row_is_actually_picked_up_by_the_dispatcher(
    gtk_and_server_config: Config, monkeypatch, coord_db,
) -> None:
    """#3670 review: "cleared for automatic re-dispatch" must be confirmed
    by an OBSERVATION of the dispatcher (#2096's "a gate must be able to
    fail" rule, in reverse — a clear must be able to actually redispatch),
    never just inferred from the `test_state` column reading `None`.

    Chains the real write path end to end: `record_test_verdict` reclassifies
    a `test_state="failed"` write carrying an infra signature down to
    `test_state=None` (`coord.state._reclassify_infra_test_failure`), and
    THIS test confirms `dispatch_pending_smoke` actually treats the
    resulting row as eligible and calls through to the dispatcher — not a
    second, independent assertion on the DB column that could silently
    diverge from what the dispatcher itself checks.
    """
    from unittest.mock import patch as _patch

    from coord.models import Assignment  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        load_assignment_test_reason,
        load_assignment_test_state,
        record_test_verdict,
    )

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    work = Assignment(
        assignment_id="abc123", machine_name="server", repo_name="api",
        issue_number=287, issue_title="GTK key routing fix", type="work",
        status="done", branch="issue-1-fix", dispatched_at=0.0, finished_at=1.0,
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

    record_test_verdict(
        assignment_id="abc123",
        test_state="failed",
        test_reason="runner was killed before it could report",
    )
    # The reclassify already landed (covered on its own in
    # tests/test_state.py) — re-read it off the DB so this test's board
    # snapshot reflects exactly what a real reconcile tick would see.
    assert load_assignment_test_state("abc123") is None
    eligible = replace(
        _completed(),
        test_state=None,
        test_reason=load_assignment_test_reason("abc123"),
    )
    board = Board(completed=[eligible])
    sentinel = object()
    with _patch(
        "coord.smoke._dispatch_smoke_legs", return_value=[sentinel],
    ) as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)

    assert mock_dispatch.called
    assert mock_dispatch.call_args[0][0] is eligible
    assert result == [sentinel]


def test_dispatch_pending_smoke_isolates_a_row_whose_dispatch_raises(
    gtk_and_server_config: Config, monkeypatch, caplog,
) -> None:
    """#3657: one row's dispatch raising (a `gh` lookup that keeps failing,
    a transport error) must not abort the whole bulk Test-stage pass — every
    OTHER eligible row on the board, before and after the poisoned one, still
    gets dispatched, and the failure is retried on the next pass rather than
    silently starving the rest of the backlog forever (the #3668 shape,
    applied here to `dispatch_pending_smoke`)."""
    import logging

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    # #4505: distinct branches per row — three DIFFERENT issues sharing one
    # branch would make `superseding_work_row` (#1819) treat the
    # alphabetically-later assignment id as superseding the others, which
    # has nothing to do with what this test is isolating.
    good_a = replace(
        _completed(branch="issue-1-fix"), assignment_id="w1", issue_number=1,
    )
    poison = replace(
        _completed(branch="issue-7-fix"), assignment_id="poison7", issue_number=7,
    )
    good_b = replace(
        _completed(branch="issue-2-fix"), assignment_id="w2", issue_number=2,
    )
    board = Board(completed=[good_a, poison, good_b])

    def _dispatch_smoke_legs(completed, board, config, **kw):
        if completed.assignment_id == "poison7":
            raise RuntimeError("gh pr list: HTTP 502")
        return [completed.assignment_id]

    monkeypatch.setattr("coord.smoke._dispatch_smoke_legs", _dispatch_smoke_legs)

    with caplog.at_level(logging.ERROR, logger="coord.smoke"):
        result = dispatch_pending_smoke(board, gtk_and_server_config)

    assert sorted(result) == ["w1", "w2"]
    assert poison.test_state is None
    assert any(
        "poison7" in rec.getMessage() and "#3657" in rec.getMessage()
        for rec in caplog.records
    )

    # Next pass: the poisoned row is attempted again rather than dropped —
    # it still raises, and is still isolated, instead of ever propagating.
    with caplog.at_level(logging.ERROR, logger="coord.smoke"):
        dispatch_pending_smoke(board, gtk_and_server_config)
    assert poison.test_state is None
    assert sum(
        "poison7" in rec.getMessage() and "#3657" in rec.getMessage()
        for rec in caplog.records
    ) == 2


# ── #3309: dispatch_pending_smoke skips on verdict PRESENCE, the merge gate
# blocks on FRESHNESS — a rebase (moved base) makes a recorded `passed`
# verdict #1479-stale, and without a re-dispatch here nothing ever produces a
# fresh one: the row deadlocks (test skips forever, merge reports
# smoke_required forever). `_test_verdict_is_stale` reuses the SAME predicate
# `coord merge`/`coord gates` apply (`merge_queue.evaluate_smoke_verdict`),
# via a `gh_ops` stub mirroring `coord.merge_queue.GhOps`. ──────────────────


class _FakeGh:
    """Stub gh_ops — returns fixed SHAs/patch-id, mirrors tests/test_gates.py's
    own `FakeGh` for the identical `coord.merge_queue.GhOps` surface."""

    def __init__(self, *, branch_sha="branchsha", base_sha="basesha", patch_id="patchid"):
        self.branch_sha = branch_sha
        self.base_sha = base_sha
        self.patch_id = patch_id

    def get_branch_sha(self, repo: str, branch: str) -> str | None:
        return self.branch_sha if branch != "main" else self.base_sha

    def get_branch_patch_id(self, repo: str, base: str, branch: str) -> str | None:
        return self.patch_id


def test_dispatch_pending_smoke_redispatches_stale_passed_verdict(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """#3309 repro: a `passed` verdict recorded against an old base, and the
    branch itself was ALSO rebased onto the new base since (test_head_sha !=
    the live branch head) — must re-dispatch instead of skipping on presence
    alone forever.

    #3443: the branch head must actually differ here — a base move alone,
    with the branch head confirmed unchanged, is exactly the case that must
    NOT re-dispatch (see
    ``test_dispatch_pending_smoke_keeps_skipping_a_base_move_alone``); this
    test would otherwise silently stop exercising the genuine-rebase path
    #3309 was written for."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(
        _completed(), test_state="passed", test_reason="headless smoke",
        test_head_sha="oldbranchsha", test_base_sha="oldbase",
    )
    board = Board(completed=[row])
    sentinel = object()
    gh = _FakeGh(branch_sha="newbranchsha", base_sha="newbase", patch_id="samepatch")
    with _patch(
        "coord.smoke._dispatch_smoke_legs", return_value=[sentinel],
    ) as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)
    assert mock_dispatch.called
    assert mock_dispatch.call_args[0][0] is row
    assert result == [sentinel]


def test_dispatch_pending_smoke_redispatches_baseline_red_excluding_red_host(
    gtk_and_server_config: Config, monkeypatch, coord_db,
) -> None:
    """#4532 acceptance: a LONE baseline-red (#2170) Test verdict leaves the
    gate inconclusive (never a pass — see `evaluate_smoke_verdict`'s
    `SMOKE_BASELINE_RED_INCONCLUSIVE`) and must trigger a re-dispatch,
    routed away from the machine whose own merge-base just read red —
    re-running the identical suite there again would answer nothing new.

    `completed.test_confirmation` is not part of `dispatch_pending_smoke`'s
    top-of-loop refresh (only `test_state`/`test_reason`/the #1479 anchors
    are), so the exclusion logic reads it fresh from the DB — seed a real
    row via `record_test_verdict` rather than relying on the in-memory
    `Assignment` alone.
    """
    from unittest.mock import patch as _patch

    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        record_test_verdict,
    )

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(
        _completed(), test_state="skipped",
        test_reason=(
            "baseline-red (#2170): every failure reproduces identically "
            "on the merge-base"
        ),
        test_confirmation="baseline_red",
        test_head_sha="branchsha", test_base_sha="basesha", test_patch_id="patchid",
    )
    _record_dispatched_assignment_local(assignment=row, repo_github="acme/api")
    record_test_verdict(
        assignment_id=row.assignment_id,
        test_state="skipped",
        test_reason=row.test_reason,
        test_confirmation="baseline_red",
    )
    # The Test leg that actually produced the red verdict — a separate
    # `type="smoke"` child row, on a DIFFERENT machine than the work row's
    # own `machine_name` (#4532's `_baseline_red_verdict_host` docstring:
    # this split is the routine case, not an edge case).
    red_leg = replace(
        _completed(), type="smoke", assignment_id="redleg-1",
        machine_name="server", review_of_assignment_id=row.assignment_id,
        test_state="skipped", test_confirmation="baseline_red",
        dispatched_at=5.0, finished_at=6.0,
    )

    board = Board(completed=[row, red_leg])
    sentinel = object()
    gh = _FakeGh(branch_sha="branchsha", base_sha="basesha", patch_id="patchid")
    with _patch(
        "coord.smoke._dispatch_smoke_legs", return_value=[sentinel],
    ) as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)

    assert mock_dispatch.called
    assert mock_dispatch.call_args.kwargs["exclude_machines"] == frozenset({"server"})
    assert result == [sentinel]


def test_dispatch_pending_smoke_keeps_skipping_a_base_move_alone(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """#3443 repro (vimcode#523/#526): the target branch tip advances but
    THIS branch was never rebased (its head is confirmed identical to what
    was tested) — the smoke runner checks the branch out as-is, so an
    un-rebased branch head is not re-tested just because develop moved.
    Must stay skipped, never re-dispatch against an identical branch head."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(
        _completed(), test_state="passed", test_reason="headless smoke",
        test_head_sha="branchsha", test_base_sha="oldbase",
    )
    board = Board(completed=[row])
    gh = _FakeGh(branch_sha="branchsha", base_sha="newbase", patch_id="samepatch")
    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)
    assert result == []
    assert not mock_dispatch.called


def test_dispatch_pending_smoke_keeps_skipping_a_fresh_passed_verdict(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """Same anchors, but the live base/branch SHAs still match what the
    verdict was recorded against — genuinely fresh, must stay skipped even
    though a `gh_ops` is now supplied."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(
        _completed(), test_state="passed",
        test_head_sha="branchsha", test_base_sha="basesha",
        test_patch_id="patchid",
    )
    board = Board(completed=[row])
    gh = _FakeGh(branch_sha="branchsha", base_sha="basesha", patch_id="patchid")
    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)
    assert result == []
    assert not mock_dispatch.called


# ── #3375: the Test stage dispatches over `httpx` directly
# (`_dispatch_smoke_legs` -> `_walk_candidates_and_dispatch`), bypassing
# `coord.dispatch.dispatch()` entirely — so #3376's dispatch-liveness gate
# (issue closed / branch already merged) never reached it. These pin the
# opt-in `issue_liveness_fetcher` parameter this fix adds: a refusal must
# record a `skipped` verdict (never leave the row silent) AND never reach
# candidate walking; an "alive" answer must dispatch exactly as before. ──────


def test_dispatch_pending_smoke_refuses_when_issue_already_closed(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    from unittest.mock import patch as _patch

    from coord.state import _record_dispatched_assignment_local, load_assignment_test_state

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(_completed(), assignment_id="closed-issue-1")
    _record_dispatched_assignment_local(assignment=row, repo_github="acme/api")
    board = Board(completed=[row])

    def fetcher(
        repo_name: str, issue_number: int, branch: str | None = None
    ) -> tuple[bool, bool]:
        return True, False  # issue closed, branch not (necessarily) merged

    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(
            board, gtk_and_server_config, issue_liveness_fetcher=fetcher,
        )
    assert result == []
    assert not mock_dispatch.called, (
        "a closed issue must never reach candidate walking (#3375)"
    )
    assert load_assignment_test_state(row.assignment_id) == "skipped", (
        "a refused dispatch must record a verdict, not leave the gate "
        "silent — a silent gate is the #3375 loop condition"
    )


def test_dispatch_pending_smoke_refuses_when_branch_already_merged(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    from unittest.mock import patch as _patch

    from coord.state import _record_dispatched_assignment_local, load_assignment_test_state

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(_completed(), assignment_id="merged-branch-1")
    _record_dispatched_assignment_local(assignment=row, repo_github="acme/api")
    board = Board(completed=[row])

    def fetcher(
        repo_name: str, issue_number: int, branch: str | None = None
    ) -> tuple[bool, bool]:
        return False, True  # branch already merged

    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(
            board, gtk_and_server_config, issue_liveness_fetcher=fetcher,
        )
    assert result == []
    assert not mock_dispatch.called
    assert load_assignment_test_state(row.assignment_id) == "skipped"


def test_dispatch_pending_smoke_dispatches_when_liveness_fetcher_says_alive(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """The opt-in fetcher reporting an open issue and an unmerged branch
    must not change ordinary dispatch behaviour at all."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(_completed(), assignment_id="alive-1")
    board = Board(completed=[row])
    sentinel = object()

    def fetcher(
        repo_name: str, issue_number: int, branch: str | None = None
    ) -> tuple[bool, bool]:
        return False, False

    with _patch(
        "coord.smoke._dispatch_smoke_legs", return_value=[sentinel],
    ) as mock_dispatch:
        result = dispatch_pending_smoke(
            board, gtk_and_server_config, issue_liveness_fetcher=fetcher,
        )
    assert mock_dispatch.called
    assert result == [sentinel]


def test_dispatch_pending_smoke_passes_completed_branch_to_the_fetcher(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """#3436: the fetcher must see the ROW'S OWN branch, not just
    `(repo_name, issue_number)` — otherwise a merged, zero-commit
    `issue-{N}-*` sibling (e.g. a review-leg branch) can answer for a
    completely different, unmerged work branch on the same issue."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(_completed(branch="issue-287-real-work"), assignment_id="branch-fwd-1")
    board = Board(completed=[row])
    sentinel = object()
    seen: list[tuple] = []

    def fetcher(repo_name, issue_number, branch=None):
        seen.append((repo_name, issue_number, branch))
        return False, False

    with _patch(
        "coord.smoke._dispatch_smoke_legs", return_value=[sentinel],
    ):
        dispatch_pending_smoke(
            board, gtk_and_server_config, issue_liveness_fetcher=fetcher,
        )
    assert seen == [("api", 287, "issue-287-real-work")]


def test_dispatch_pending_smoke_default_fetcher_none_is_unaffected(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """No *issue_liveness_fetcher* wired in (the pre-#3375 default) refuses
    nothing — byte-for-byte the old behaviour."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(_completed(), assignment_id="no-fetcher-1")
    board = Board(completed=[row])
    sentinel = object()
    with _patch(
        "coord.smoke._dispatch_smoke_legs", return_value=[sentinel],
    ) as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)
    assert mock_dispatch.called
    assert result == [sentinel]


# ── #3416: a liveness refusal must fill an EMPTY verdict, never overwrite an
# existing terminal one. `test_dispatch_pending_smoke_refuses_when_*` above
# already pin the "empty -> skipped" half (the #3375 fix itself, which must
# keep working). These pin the other half: a refusal that fires while the
# persisted row already carries `passed`/`failed`/`blocked` must record the
# refusal as an audit-only log line and leave `test_state` exactly as it
# was — never destroy the only evidence a suite actually ran (#3357), and
# never turn a gate-BLOCKING `failed` into a gate-SATISFYING `skipped`.
#
# Reachability mirrors the #3343 repro just below: the liveness fetcher call
# happens strictly after this loop's top-of-row DB refresh, so a terminal
# verdict landed by a concurrent writer (another smoke leg's completion reap,
# or the operator's own `coord test`) WHILE the fetcher call is in flight is
# invisible to the in-memory snapshot but must still win over `skipped`. ──


@pytest.mark.parametrize("terminal_state", ["passed", "failed", "blocked"])
def test_dispatch_pending_smoke_liveness_refusal_preserves_existing_terminal_verdict(
    gtk_and_server_config: Config, monkeypatch, terminal_state: str,
) -> None:
    from unittest.mock import patch as _patch

    from coord.state import (
        _record_dispatched_assignment_local,
        load_assignment_test_state,
        record_test_verdict,
    )

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    parent = _completed(branch="issue-287-fix")
    parent = replace(parent, assignment_id=f"liveness-preserve-{terminal_state}")
    _record_dispatched_assignment_local(assignment=parent, repo_github="acme/api")

    # In-memory row predates any verdict — mirrors the top-of-loop refresh
    # finding nothing yet (`test_state=None`), exactly like the #3343 repro.
    stale_row = replace(parent, test_state=None)
    board = Board(completed=[stale_row])

    def fetcher(
        repo_name: str, issue_number: int, branch: str | None = None
    ) -> tuple[bool, bool]:
        # Simulate a concurrent writer landing a real, evidence-backed
        # terminal verdict on the persisted row WHILE this liveness lookup
        # is in flight — then report the issue closed, exactly like #1032
        # (merging the PR closed the issue in the same window).
        record_test_verdict(
            assignment_id=parent.assignment_id, test_state=terminal_state,
        )
        return True, False

    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(
            board, gtk_and_server_config, issue_liveness_fetcher=fetcher,
        )

    assert result == []
    assert not mock_dispatch.called
    assert load_assignment_test_state(parent.assignment_id) == terminal_state, (
        "a liveness refusal must never overwrite an existing terminal Test "
        "verdict with 'skipped' (#3416)"
    )


def test_dispatch_pending_smoke_liveness_refusal_still_fills_empty_verdict(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """The #3375 fix itself must keep working: a row with NO verdict at all
    still gets `skipped` recorded on a liveness refusal — only an already-
    terminal row is left alone (#3416)."""
    from unittest.mock import patch as _patch

    from coord.state import _record_dispatched_assignment_local, load_assignment_test_state

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(_completed(), assignment_id="liveness-fill-empty-1")
    _record_dispatched_assignment_local(assignment=row, repo_github="acme/api")
    board = Board(completed=[row])

    def fetcher(
        repo_name: str, issue_number: int, branch: str | None = None
    ) -> tuple[bool, bool]:
        return True, False

    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(
            board, gtk_and_server_config, issue_liveness_fetcher=fetcher,
        )

    assert result == []
    assert not mock_dispatch.called
    assert load_assignment_test_state(row.assignment_id) == "skipped"


# ── #3658: `dispatch_smoke`'s DIRECT-call path (no `issue_liveness_fetcher`
# wired at all — the shape `coord.reconcile`'s per-item loop used before it
# was routed through `dispatch_pending_smoke`, and any other future direct
# caller) must refuse against an already-closed issue / already-merged
# branch exactly like `dispatch_pending_smoke`'s own opt-in pre-check does.
# These pin `_gate_already_terminal_work`, the unconditional backstop added
# inside `_dispatch_smoke_legs` itself so this can never again depend on a
# caller remembering to thread a fetcher through. ──


def test_dispatch_smoke_direct_call_refuses_when_issue_already_closed(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    from coord.state import _record_dispatched_assignment_local, load_assignment_test_state

    monkeypatch.setattr(
        "coord.github_ops.work_is_terminal", lambda *a, **k: True,
    )

    row = replace(_completed(), assignment_id="direct-closed-1")
    _record_dispatched_assignment_local(assignment=row, repo_github="acme/api")
    client = _FakeClient({"id": "x"})

    result = dispatch_smoke(
        row, Board(completed=[row]), gtk_and_server_config,
        http_client=client,
        diff_lookup=lambda repo, branch: ["docs/README.md"],
    )

    assert result is None
    assert client.calls == [], (
        "a terminal issue/branch must never reach the candidate-walking "
        "POST /assign step (#3658)"
    )
    assert load_assignment_test_state(row.assignment_id) == "skipped"


def test_dispatch_smoke_direct_call_dispatches_when_not_terminal(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """Control for the test above: the #3658 backstop (`coord.github_ops.
    work_is_terminal` returning False, the autouse `_non_terminal_work`
    default) must not change ordinary direct-call dispatch at all."""
    client = _FakeClient({"id": "x"})

    result = dispatch_smoke(
        _completed(), Board(), gtk_and_server_config,
        http_client=client,
        diff_lookup=lambda repo, branch: ["docs/README.md"],
    )

    assert result is not None
    assert result.type == "smoke"
    assert len(client.calls) == 1


def test_dispatch_pending_smoke_skips_row_verdicted_after_the_scan_snapshot(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """#3343 repro: `board.completed`'s row is a snapshot that predates a
    verdict another smoke leg just recorded on the SAME row's DB record — the
    in-memory `test_state` still reads `None` ("no verdict yet"), but the
    persisted row already carries a fresh `passed`.

    Before this fix, this loop trusted the stale in-memory `test_state`
    unconditionally and dispatched a redundant leg — which then (via
    `_dispatch_smoke_single_leg`'s own #1819 "never stamp running over a
    terminal verdict" guard, ALSO reading the same stale snapshot) clobbered
    the just-recorded `passed` back to `running`, while the legacy
    `smoke_test` mirror (written together with the terminal verdict) was left
    untouched — producing exactly the `smoke_test=pass` / `test_state=running`
    split #3343 reports, and the merge gate reading "no verdict recorded"
    forever after. The fix re-reads the authoritative single-row `test_state`
    before evaluating the skip conditions, so a verdict landed by ANY writer
    since the snapshot was taken is honoured instead of overwritten.
    """
    from unittest.mock import patch as _patch

    from coord.state import _record_dispatched_assignment_local, record_test_verdict

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    parent = _completed()
    _record_dispatched_assignment_local(assignment=parent, repo_github="acme/api")
    # A verdict lands on the persisted row — e.g. another smoke leg's
    # completion reap, running concurrently with this scan.
    record_test_verdict(assignment_id=parent.assignment_id, test_state="passed")

    # The in-memory row this scan is holding was read BEFORE that write —
    # `test_state` is still unset.
    stale_row = replace(parent, test_state=None)
    board = Board(completed=[stale_row])

    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)

    assert result == []
    assert not mock_dispatch.called
    # The in-memory row is corrected to match reality...
    assert stale_row.test_state == "passed"
    # ...and the persisted verdict was never touched, let alone clobbered.
    from coord.state import load_assignment_test_state

    assert load_assignment_test_state(parent.assignment_id) == "passed"


def test_dispatch_pending_smoke_stale_check_is_off_by_default(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """No `gh_ops` supplied (the default) fails open exactly like before
    #3309 — never treats a recorded verdict as stale without a live SHA to
    compare against, so every pre-existing caller that doesn't pass `gh_ops`
    keeps behaving identically."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(
        _completed(), test_state="passed",
        test_head_sha="branchsha", test_base_sha="oldbase",
    )
    board = Board(completed=[row])
    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)
    assert result == []
    assert not mock_dispatch.called


@pytest.mark.parametrize("state", ["blocked", "running"])
def test_dispatch_pending_smoke_keeps_skipping_blocked_and_running_with_gh_ops(
    gtk_and_server_config: Config, monkeypatch, state: str,
) -> None:
    """#1672/#1678: `blocked` (unroutable fleet report, must fire ONCE, never
    re-probe) and `running` (genuinely in flight) must stay skipped even when
    a live `gh_ops` is available — staleness is not evaluated for either, by
    design."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(
        _completed(), test_state=state,
        test_head_sha="branchsha", test_base_sha="oldbase",
    )
    board = Board(completed=[row])
    gh = _FakeGh(branch_sha="branchsha", base_sha="newbase", patch_id="samepatch")
    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)
    assert result == []
    assert not mock_dispatch.called


def test_dispatch_pending_smoke_does_not_redispatch_a_failed_verdict(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """A `failed` verdict carries no #1479 staleness anchor at all (only
    `passed`/`skipped` get one stamped, `state._record_test_verdict_local`) —
    `evaluate_smoke_verdict` reports it SMOKE_MISSING, not SMOKE_STALE, so it
    must NOT be re-dispatched by this fix (a fix round is a NEW work row, not
    a re-run of the same failed suite)."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(_completed(), test_state="failed", test_reason="assertion error")
    board = Board(completed=[row])
    gh = _FakeGh(branch_sha="branchsha", base_sha="newbase", patch_id="samepatch")
    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)
    assert result == []
    assert not mock_dispatch.called


def test_verdict_is_stale_true_for_a_fanout_failed_verdict_whose_head_moved(
    gtk_and_server_config: Config,
) -> None:
    """#4467: a #3182 fan-out aggregate ``failed`` verdict (``test_reason``
    carries the ``[[smoke-fanout:...]]`` manifest — the only shape that
    ever legitimately anchors ``test_head_sha`` on a failure) whose anchor
    disagrees with the branch's live head IS genuinely stale —
    ``_test_verdict_is_stale`` (and, through it, ``dispatch_pending_smoke``)
    must re-dispatch it rather than leave it deadlocked at ``SMOKE_FAILED``
    forever."""
    from coord.smoke import _test_verdict_is_stale
    from coord.smoke_tags import _encode_fanout_manifest

    manifest = _encode_fanout_manifest([("leg1", ("gtk",), None)])
    row = replace(
        _completed(), test_state="failed",
        test_reason=f"{manifest}\nTest stage failed (#3182): develop was broken.",
        test_head_sha="oldsha",
    )
    board = Board(completed=[row])
    gh = _FakeGh(branch_sha="newsha")
    assert _test_verdict_is_stale(row, board, gtk_and_server_config, gh) is True


def test_verdict_is_stale_false_for_a_non_fanout_failed_verdict_with_leftover_anchor(
    gtk_and_server_config: Config,
) -> None:
    """#4467 review (blocking): a PLAIN ``failed`` verdict — no fan-out
    manifest — whose ``test_head_sha`` is a LEFTOVER anchor from an earlier,
    unrelated ``passed`` verdict on the same row (stamped only for
    passed/skipped, `coord.state._record_test_verdict_local`, and never
    cleared or re-stamped by a later failed write) must never read as
    stale, no matter how far the live branch head has since moved. Reading
    this as stale would erase a REAL failure at the current head and loop
    `dispatch_pending_smoke` forever re-dispatching and re-failing it."""
    from coord.smoke import _test_verdict_is_stale

    row = replace(
        _completed(), test_state="failed",
        test_reason="real regression at the new head",
        test_head_sha="oldsha-from-an-earlier-pass",
    )
    board = Board(completed=[row])
    gh = _FakeGh(branch_sha="newsha")
    assert _test_verdict_is_stale(row, board, gtk_and_server_config, gh) is False


def test_dispatch_pending_smoke_does_not_loop_a_genuine_failure_with_stale_anchor(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """#4467 review (blocking) regression: drive ``dispatch_pending_smoke``
    across TWO ticks for a row that passed at an old head (anchoring
    ``test_head_sha``), then genuinely failed at a NEW head without that
    anchor ever being cleared or re-stamped. Before the fix, tick 1 misread
    this as stale, cleared the real failure and re-dispatched; tick 2 would
    see the SAME stale-looking shape again (the anchor is still the old
    one) and loop forever. With the fix neither tick ever re-dispatches."""
    from unittest.mock import patch as _patch

    from coord.state import (
        _record_dispatched_assignment_local,
        load_assignment_test_state,
        record_test_staleness_anchor,
        record_test_verdict,
    )

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    parent = replace(_completed(), assignment_id="no-loop-1")
    _record_dispatched_assignment_local(assignment=parent, repo_github="acme/api")
    # Persist the real shape: an EARLIER pass anchored `test_head_sha` to
    # the old head, then a LATER genuine failure at the new head landed
    # without ever clearing or re-stamping that anchor — exactly what a
    # single-leg Test re-dispatch does today (only passed/skipped writes
    # stamp the anchor, `coord.state._record_test_verdict_local`).
    record_test_staleness_anchor(
        assignment_id=parent.assignment_id,
        test_head_sha="oldsha-from-an-earlier-pass",
        test_base_sha=None, test_patch_id=None,
    )
    record_test_verdict(
        assignment_id=parent.assignment_id, test_state="failed",
        test_reason="real regression at the new head",
    )
    gh = _FakeGh(branch_sha="newsha")

    for _tick in range(2):
        board = Board(completed=[replace(parent)])
        with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
            result = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)
        assert result == []
        assert not mock_dispatch.called
        assert load_assignment_test_state(parent.assignment_id) == "failed"


def test_dispatch_pending_smoke_keeps_skipping_skipped_verdict_with_gh_ops(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """#1732: `skipped` is a structural claim about the diff, not a
    measurement at a SHA — it can never go stale, base move or not."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(
        _completed(), test_state="skipped",
        test_head_sha="branchsha", test_base_sha="oldbase",
    )
    board = Board(completed=[row])
    gh = _FakeGh(branch_sha="branchsha", base_sha="newbase", patch_id="samepatch")
    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)
    assert result == []
    assert not mock_dispatch.called


def test_dispatch_pending_smoke_redispatch_round_trip_records_new_verdict_not_stale_one(
    gtk_and_server_config: Config, monkeypatch, tmp_path: Path,
) -> None:
    """#3309 review round trip: the earlier test suite mocked out
    `coord.smoke._dispatch_smoke_legs` entirely and only asserted it got
    *called* — it never exercised the real dispatch → `board.active` →
    completion path through `coord.notify._record_smoke_verdict`, which is
    exactly where the reviewer's blocking finding lived: a re-dispatch that
    never clears the stale verdict first leaves `_dispatch_smoke_single_
    leg`'s #1819 guard refusing to stamp "running", so the parent sits at
    the stale `passed` for the whole new run — and when that run completes,
    `_record_smoke_verdict` reads the still-"passed" row, wrongly credits it
    to the #2217/#2464 "worker self-recorded" branch, and never looks at the
    new leg's actual verdict at all.

    This drives the REAL `_dispatch_smoke_legs`/`_dispatch_smoke_single_leg`
    code (only the network POST and the diff lookup are stubbed — the same
    seams `dispatch_smoke`'s own direct tests stub), then completes the
    resulting smoke assignment with a verdict that CONTRADICTS the stale one
    (`SMOKE: fail` where the stale verdict was `passed`) and asserts the
    parent ends up `failed`, proving the new leg's verdict — not the
    laundered old one — is what actually lands.
    """
    import coord.smoke as smoke_mod
    from coord.notify import EVENT_COMPLETION, Transition, _record_smoke_verdict
    from coord.state import (
        _record_dispatched_assignment_local,
        load_assignment_test_reason,
        load_assignment_test_state,
        record_test_verdict,
    )

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    # Seed the parent work row exactly as a real drive would have left it
    # pre-rebase: done, with a `passed` verdict already recorded.
    parent = Assignment(
        assignment_id="work-1", machine_name="server", repo_name="api",
        issue_number=287, issue_title="GTK key routing fix", type="work",
        status="done", branch="issue-1-fix",
    )
    _record_dispatched_assignment_local(assignment=parent, repo_github="acme/api")
    record_test_verdict(
        assignment_id="work-1", test_state="passed",
        test_reason="headless smoke, pre-rebase",
    )

    # #3443: the branch head must actually move here too (not just the
    # base) — a base move alone, with the branch head confirmed unchanged,
    # is no longer treated as stale (the smoke runner tests the branch
    # as-is; see `test_dispatch_pending_smoke_keeps_skipping_a_base_move_
    # alone`), so this round-trip needs a genuine rebase to still exercise
    # the #3309 re-dispatch path it was written for.
    row = replace(
        parent, test_state="passed", test_reason="headless smoke, pre-rebase",
        test_head_sha="oldbranchsha", test_base_sha="oldbase",
    )
    board = Board(completed=[row])
    gh = _FakeGh(branch_sha="newbranchsha", base_sha="newbase", patch_id="samepatch")

    # Stub only the network-facing seams — everything else (the #1819 guard,
    # the `board.active` append, the clear-then-stamp this fix adds) runs
    # for real, through the actual `_dispatch_smoke_legs` implementation.
    real_dispatch_smoke_legs = smoke_mod._dispatch_smoke_legs
    fake_client = _FakeClient({"id": "smoke-1"})

    def _stubbed_network(completed, board, config, *, now=None, **kwargs):
        return real_dispatch_smoke_legs(
            completed, board, config,
            http_client=fake_client, diff_lookup=lambda r, b: [], now=now,
            **kwargs,
        )

    monkeypatch.setattr(smoke_mod, "_dispatch_smoke_legs", _stubbed_network)

    dispatched = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)

    assert len(dispatched) == 1
    smoke_assignment = dispatched[0]
    assert smoke_assignment.assignment_id == "smoke-1"
    assert board.active == [smoke_assignment]

    # The blocking finding: the stale "passed" must NOT survive the
    # dispatch, in memory or persisted — it must read "running" (or unset),
    # never the old terminal verdict, for the duration of the new run.
    assert row.test_state != "passed", (
        "the stale verdict must be cleared before dispatch, not left in "
        "place for the duration of the new run (#3309 review)"
    )
    assert load_assignment_test_state("work-1") != "passed"

    # Complete the NEW smoke leg with a verdict that CONTRADICTS the stale
    # one. Record it as an in-flight smoke row first (mirrors what the real
    # dispatch already wrote via `record_dispatched_assignment`).
    _record_dispatched_assignment_local(
        assignment=smoke_assignment, repo_github="acme/api",
    )
    log_path = tmp_path / "smoke-1.log"
    log_path.write_text("SMOKE: fail 3 tests failed\n", encoding="utf-8")
    transition = Transition(
        assignment_id="smoke-1", machine_name=smoke_assignment.machine_name,
        repo_name="api", issue_number=287, event=EVENT_COMPLETION, exit_code=0,
    )
    entry = {
        "started_at": 1000.0, "finished_at": 1010.0,
        "branch": "issue-1-fix", "log_path": str(log_path),
    }

    _record_smoke_verdict(transition, entry, "work-1")

    # If the stale "passed" had survived the dispatch, this would still read
    # "passed" (laundered via the #2217/#2464 self-recorded branch, never
    # having looked at the log above at all). With the fix, the new leg's
    # own `SMOKE: fail` verdict is what actually gets recorded.
    assert load_assignment_test_state("work-1") == "failed", (
        f"expected the NEW leg's verdict to win, got "
        f"{load_assignment_test_state('work-1')!r} — the stale verdict was "
        "laundered instead of being overwritten by a real observation"
    )
    reason = load_assignment_test_reason("work-1") or ""
    assert "self-recorded" not in reason, (
        "a freshly-observed failure must not carry the self-recorded-pass "
        f"audit trail meant for a different case: {reason!r}"
    )


def test_dispatch_pending_smoke_stale_clear_does_not_clobber_a_concurrent_fresh_verdict(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """#4505: `_test_verdict_is_stale` does a live `gh` round trip — the
    slowest step in this loop — and a completion can land on the SAME row
    while that probe is still in flight (a leg this scan read as a stale
    `passed` moments ago, or a human's `coord test`, recording a FRESH
    verdict). Before this fix, the #3309 clear that follows trusted the
    now-stale in-memory snapshot unconditionally and overwrote whatever had
    just landed back to `None` "for re-dispatch" — the
    `test_state='running'`-stamped-over-`'passed'` shape #4505 reported,
    which then re-dispatches yet another redundant Test-stage leg. The fix
    re-reads the authoritative `test_state` immediately before the
    destructive write and backs off the moment it has changed."""
    from unittest.mock import patch as _patch

    from coord.state import (
        _record_dispatched_assignment_local,
        load_assignment_test_reason,
        load_assignment_test_state,
        record_test_verdict,
    )

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    row = replace(_completed(), assignment_id="work-race-1")
    _record_dispatched_assignment_local(assignment=row, repo_github="acme/api")
    record_test_verdict(
        assignment_id="work-race-1", test_state="passed",
        test_reason="headless smoke, round 1",
    )
    row.test_state = "passed"

    def _stale_but_racy(completed, board, config, gh_ops):
        # Simulate a second Test-stage leg's completion landing on this
        # EXACT row while this (slow, live-`gh`) staleness probe is still
        # running — the fresh verdict a concurrent `coord.notify` reap just
        # recorded.
        record_test_verdict(
            assignment_id="work-race-1", test_state="passed",
            test_reason="headless smoke, round 2 — freshly observed",
        )
        return True  # stale, per the (now outdated) snapshot this call saw

    monkeypatch.setattr("coord.smoke._test_verdict_is_stale", _stale_but_racy)

    board = Board(completed=[row])
    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=object())

    assert result == []
    assert not mock_dispatch.called, (
        "a verdict that changed while the staleness probe was in flight "
        "must never reach a fresh dispatch this same tick — the next tick "
        "re-evaluates it from the now-current state"
    )
    assert load_assignment_test_state("work-race-1") == "passed"
    assert load_assignment_test_reason("work-race-1") == (
        "headless smoke, round 2 — freshly observed"
    ), (
        "the concurrently-landed fresh verdict must survive untouched — "
        "not be overwritten by the #3309 'Cleared a stale ... verdict' text"
    )


def test_dispatch_pending_smoke_incident_4505_three_leg_sequence(
    gtk_and_server_config: Config, monkeypatch, tmp_path: Path,
) -> None:
    """#4505 regression: the exact quadraui#4003 incident shape. Leg 1
    passed against an old head; the branch then genuinely moved (a real
    rebase, not just the base), so leg 1's verdict goes #1479-stale and
    `dispatch_pending_smoke` correctly clears it and dispatches leg 2. Leg 2
    then passes on the branch's now-CURRENT head.

    The tick that evaluates leg 2's pass is handed the board SNAPSHOT taken
    while leg 2 was still `running` — not a fresh re-read — because that is
    the actual incident shape: the tick that loaded the board had no way to
    see a completion that landed on this exact row after the load. Leg 2's
    own `passed` and its fresh anchors only exist in the single-row DB store
    this tick refreshes from, never in the stale snapshot it started with.
    The acceptance bar: once leg 2's pass is recorded, `dispatch_pending_
    smoke` must NOT dispatch a third, redundant leg against the same
    (unmoved-since) head — the `[leg1 pass → stale → leg2 pass → leg3 pass
    (redundant)]` loop the incident reported, broken only by a human's
    `coord test --passed`."""
    from unittest.mock import patch as _patch

    import coord.smoke as smoke_mod
    from coord.notify import EVENT_COMPLETION, Transition, _record_smoke_verdict
    from coord.state import (
        _record_dispatched_assignment_local,
        build_board,
        load_assignment_test_state,
        mark_notified,
        record_test_verdict,
    )

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    # `coord.state._stamp_test_staleness_anchor` (the write every genuine
    # `passed`/`skipped` verdict goes through) does its OWN live `config.
    # load()`/`coord.github_ops` round trip, independent of the `gh_ops`
    # stub `dispatch_pending_smoke` is handed directly — pin both to the
    # SAME fake so every anchor stamp and every live probe in this test
    # agree on "the branch's current head" at the moment each one runs.
    # `gh.branch_sha`/`gh.patch_id` are both mutated once below, between
    # leg 1's pass and tick 1, to model a genuine rebase with new content —
    # the branch head AND the tested diff both change, not merely a content-
    # identical rebase (#1847's escape hatch spares THAT case on purpose, so
    # this test must not accidentally reproduce it).
    gh = _FakeGh(branch_sha="headafterleg1", base_sha="basesha", patch_id="patchleg1")
    monkeypatch.setattr("coord.config.load", lambda *a, **k: gtk_and_server_config)
    monkeypatch.setattr("coord.github_ops.get_branch_sha", gh.get_branch_sha)
    monkeypatch.setattr("coord.github_ops.get_branch_patch_id", gh.get_branch_patch_id)

    parent = Assignment(
        assignment_id="work-1", machine_name="server", repo_name="api",
        issue_number=287, issue_title="GTK key routing fix", type="work",
        status="done", branch="issue-1-fix",
    )
    _record_dispatched_assignment_local(assignment=parent, repo_github="acme/api")
    # `_record_dispatched_assignment_local` stamps `status='running'` (it
    # models a dispatch in flight) — flip it to `status='done'` the same
    # way a real work completion does (`coord.notify.post_transition`'s
    # `EVENT_COMPLETION` handling), so `build_board()` below buckets this
    # row into `completed` rather than `active`.
    mark_notified("work-1", EVENT_COMPLETION, branch="issue-1-fix")
    # Leg 1's pass, anchored to the branch's head AT THAT TIME
    # ("headafterleg1"/"patchleg1", via the live `gh` stub above).
    record_test_verdict(
        assignment_id="work-1", test_state="passed",
        test_reason="headless smoke, leg 1",
    )

    # The branch is rebased onto a new base with new content — both the
    # head AND the tested diff move — making leg 1's anchored verdict
    # genuinely stale (#3443: the branch head itself must move, not just
    # the base; #1847: a content-identical rebase must not count, so the
    # patch id has to move too).
    gh.branch_sha = "headafterleg2"
    gh.patch_id = "patchleg2"

    row = replace(
        parent, test_state="passed", test_reason="headless smoke, leg 1",
        test_head_sha="headafterleg1", test_base_sha="basesha",
        test_patch_id="patchleg1",
    )
    board = Board(completed=[row])

    real_dispatch_smoke_legs = smoke_mod._dispatch_smoke_legs
    fake_client = _FakeClient({"id": "smoke-2"})

    def _stubbed_network(completed, board, config, *, now=None, **kwargs):
        return real_dispatch_smoke_legs(
            completed, board, config,
            http_client=fake_client, diff_lookup=lambda r, b: [], now=now,
            **kwargs,
        )

    monkeypatch.setattr(smoke_mod, "_dispatch_smoke_legs", _stubbed_network)

    # Tick 1: leg 1's verdict is stale (the branch moved) — cleared, and
    # leg 2 is dispatched against the branch's CURRENT head
    # ("headafterleg2"). Leg 2's work row now reads `test_state="running"`
    # in the DB, with its anchors still at leg 1's OLD values — the running
    # stamp never touches them.
    dispatched = dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)
    assert len(dispatched) == 1
    leg2 = dispatched[0]
    assert leg2.assignment_id == "smoke-2"

    # The race: capture the board snapshot a tick would have loaded RIGHT
    # NOW — while leg 2 is still `running`, anchors still leg 1's stale
    # ones — exactly what the production tick had in hand before leg 2's
    # completion ever landed.
    board_loaded_while_running = build_board()
    assert board_loaded_while_running.completed[0].test_state == "running"

    # Leg 2 completes — `SMOKE: pass`, on the branch's current head — AFTER
    # that snapshot was taken, landing fresh anchors the snapshot above
    # cannot see.
    _record_dispatched_assignment_local(assignment=leg2, repo_github="acme/api")
    log_path = tmp_path / "smoke-2.log"
    log_path.write_text("SMOKE: pass\n", encoding="utf-8")
    transition = Transition(
        assignment_id="smoke-2", machine_name=leg2.machine_name,
        repo_name="api", issue_number=287, event=EVENT_COMPLETION, exit_code=0,
    )
    entry = {
        "started_at": 1000.0, "finished_at": 1010.0,
        "branch": "issue-1-fix", "log_path": str(log_path),
        "spec": {"plain_runner": True},
    }
    _record_smoke_verdict(transition, entry, "work-1")

    assert load_assignment_test_state("work-1") == "passed", (
        "leg 2's SMOKE: pass on the branch's current head must land as "
        "test_state='passed'"
    )

    # Tick 2: handed the STALE snapshot taken while leg 2 was still
    # `running` — the actual incident shape, not a fresh `build_board()`
    # that would trivially already see leg 2's pass and its fresh anchors.
    # `dispatch_pending_smoke` must refresh BOTH the verdict and its
    # anchors from the single-row store before judging staleness, or it
    # reads leg 2's fresh pass against leg 1's stale anchors and wrongly
    # clears it.
    with _patch("coord.smoke._dispatch_smoke_legs") as mock_dispatch_tick2:
        result_tick2 = dispatch_pending_smoke(
            board_loaded_while_running, gtk_and_server_config, gh_ops=gh,
        )
    assert result_tick2 == []
    assert not mock_dispatch_tick2.called, (
        "a THIRD leg must never be dispatched once leg 2's pass is "
        "recorded against the branch's current (unmoved-since) head, even "
        "when this tick's own board snapshot predates leg 2's completion"
    )
    assert load_assignment_test_state("work-1") == "passed"


def _audit_event_types(coord_db, assignment_id: str) -> set[str]:
    return {
        row["event_type"]
        for row in coord_db.execute(
            "SELECT event_type FROM audit_log WHERE assignment_id=?",
            (assignment_id,),
        ).fetchall()
    }


def test_setup_failure_before_any_test_ran_is_infra_not_failed_and_a_later_pass_wins(
    tmp_path: Path, coord_db,
) -> None:
    """#3949 (claude-coordinator#3917 incident shape, from #3920): run A's
    Test-stage leg dies inside ``scripts/coord-test-runner.sh``'s own
    venv-install step ~40s in, before a single test executes; run B, on the
    SAME head, actually runs the suite moments later and passes.

    Expectation 1: a setup failure is not a test verdict. Run A's death
    must never land as a genuine ``test_state="failed"`` (no ``test_failed``
    audit event) — it is infra, so it clears for re-dispatch instead of
    spending the #3714 one-shot retry or a ``coord fix`` round on code that
    was never actually tested.

    Expectation 2: a later genuine result replaces an earlier infra-class
    terminal state. Run B's real, observed pass must be what the row ends
    up recording — nothing run A left behind may linger and block it.
    """
    from coord.notify import EVENT_COMPLETION, Transition, _record_smoke_verdict
    from coord.state import (
        _record_dispatched_assignment_local,
        load_assignment_test_state,
    )

    parent = Assignment(
        assignment_id="work-1", machine_name="server", repo_name="api",
        issue_number=287, issue_title="GTK key routing fix", type="work",
        status="done", branch="issue-1-fix",
    )
    _record_dispatched_assignment_local(assignment=parent, repo_github="acme/api")

    # Run A: the exact #3917 shape — scripts/coord-test-runner.sh's own
    # `run_python` dies installing `.[dev]` into the fresh venv, well
    # before `pytest` is ever invoked.
    log_a = tmp_path / "smoke-a.log"
    log_a.write_text(
        "    [test] creating venv + installing .[dev] (~12s)\n"
        "FAIL(python): could not install .[dev] into /tmp/wt-a/.venv — "
        "either this machine's environment or this branch's own packaging "
        "(pyproject.toml, a dependency pin); the pip output below says "
        "which\n"
        "      ERROR: Could not find a version that satisfies the "
        "requirement some-pkg==9.9.9\n"
        "RESULT: FAIL (python)\n"
        "SMOKE: fail exit=1\n",
        encoding="utf-8",
    )
    transition_a = Transition(
        assignment_id="smoke-a", machine_name="server", repo_name="api",
        issue_number=287, event=EVENT_COMPLETION, exit_code=0,
    )
    entry_a = {
        "started_at": 1000.0, "finished_at": 1040.0,
        "branch": "issue-1-fix", "log_path": str(log_a),
        # #3673: every Test-stage dispatch is a plain-runner leg today —
        # the exact shape the real incident ran under.
        "spec": {"plain_runner": True},
    }

    _record_smoke_verdict(transition_a, entry_a, "work-1")

    state_after_a = load_assignment_test_state("work-1")
    assert state_after_a != "failed", (
        "a setup failure before any test ran must never record as a "
        f"genuine test failure, got {state_after_a!r}"
    )
    assert "test_failed" not in _audit_event_types(coord_db, "work-1"), (
        "run A's setup failure must never emit a test_failed audit event"
    )

    # Run B: a fresh leg on the SAME head actually runs the suite and
    # passes for real.
    log_b = tmp_path / "smoke-b.log"
    log_b.write_text("SMOKE: pass\n", encoding="utf-8")
    transition_b = Transition(
        assignment_id="smoke-b", machine_name="server", repo_name="api",
        issue_number=287, event=EVENT_COMPLETION, exit_code=0,
    )
    entry_b = {
        "started_at": 2000.0, "finished_at": 2300.0,
        "branch": "issue-1-fix", "log_path": str(log_b),
        "spec": {"plain_runner": True},
    }

    _record_smoke_verdict(transition_b, entry_b, "work-1")

    assert load_assignment_test_state("work-1") == "passed", (
        "B's genuine, observed pass must win over whatever A's infra "
        f"death left behind, got {load_assignment_test_state('work-1')!r}"
    )
    assert "test_failed" not in _audit_event_types(coord_db, "work-1"), (
        "the recorded verdict is B's pass — no test_failed may ever have "
        "landed for this row"
    )


# ── #3099: an ADVISORY row with confirmed commits is the #1357 false
# positive and must be promoted to 'done' so Test actually dispatches,
# instead of being skipped forever (the livelock #3099 reports: `coord
# drive --accept-advisory` accepts the row locally, but nothing ever told
# `dispatch_pending_smoke` — the two halves of #1357 disagreed). ────────────


def test_dispatch_pending_smoke_promotes_advisory_row_with_confirmed_commits(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr(
        "coord.github_ops.branch_commits_ahead_for_assignment", lambda a, c: 3
    )
    monkeypatch.setattr(
        "coord.state.promote_advisory_with_commits", lambda aid: True
    )

    row = replace(_completed(), status="advisory", review_state="advisory")
    board = Board(completed=[row])
    sentinel = object()
    # #3182: patches the full-list seam `dispatch_pending_smoke` actually
    # calls (`_dispatch_smoke_legs`, not the compat-wrapping `dispatch_smoke`
    # — see that function's docstring for why).
    with _patch(
        "coord.smoke._dispatch_smoke_legs", return_value=[sentinel],
    ) as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)

    assert mock_dispatch.called, "promoted row must fall through to the normal 'done' dispatch"
    assert result == [sentinel]
    # The in-memory row is promoted too — a later dispatcher scanning the
    # SAME board object (e.g. dispatch_pending_reviews on a later tick) must
    # see 'done', not the stale 'advisory' this call started with.
    assert row.status == "done"
    assert row.review_state is None


def test_dispatch_pending_smoke_leaves_zero_commit_advisory_row_alone(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """`ahead == 0` is a genuinely empty branch — #2416's bounded `coord
    retry` loop owns that recovery, not an auto-promotion here."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr(
        "coord.github_ops.branch_commits_ahead_for_assignment", lambda a, c: 0
    )

    row = replace(_completed(), status="advisory")
    board = Board(completed=[row])
    with _patch("coord.smoke.dispatch_smoke") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)

    assert result == []
    assert not mock_dispatch.called
    assert row.status == "advisory"


def test_dispatch_pending_smoke_leaves_unconfirmable_advisory_row_alone(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """`ahead is None` (repo missing from config, a transient `gh api
    compare` failure) must never be read as "safe to promote" — #2426's
    same fail-closed polarity as the driver's own git-based check."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr(
        "coord.github_ops.branch_commits_ahead_for_assignment", lambda a, c: None
    )

    row = replace(_completed(), status="advisory")
    board = Board(completed=[row])
    with _patch("coord.smoke.dispatch_smoke") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)

    assert result == []
    assert not mock_dispatch.called
    assert row.status == "advisory"


def test_dispatch_pending_smoke_does_not_dispatch_when_the_db_promotion_races(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """`promote_advisory_with_commits` returning False means some other
    writer already resolved the row a different way between this scan
    starting and the UPDATE running (e.g. an operator's `coord retry`) — the
    in-memory row must be left exactly as read, not guessed at."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr(
        "coord.github_ops.branch_commits_ahead_for_assignment", lambda a, c: 5
    )
    monkeypatch.setattr(
        "coord.state.promote_advisory_with_commits", lambda aid: False
    )

    row = replace(_completed(), status="advisory")
    board = Board(completed=[row])
    with _patch("coord.smoke.dispatch_smoke") as mock_dispatch:
        result = dispatch_pending_smoke(board, gtk_and_server_config)

    assert result == []
    assert not mock_dispatch.called
    assert row.status == "advisory"


# ── #1819: one branch, one Test run ─────────────────────────────────────────
#
# After a fix round an issue has TWO `work` rows on the SAME branch
# (`--fix-of` reuses the branch by design). `dispatch_smoke`'s dedupe was
# keyed to a single work row, so both rows dispatched their own Test worker —
# two machines running the identical suite on the identical branch, racing to
# write a verdict (observed live on #1797, 2026-08-04). Worse, the re-dispatch
# stamped `test_state="running"` over a verdict that had already satisfied the
# merge gate, so a verdict landing → merge enqueuing → re-dispatch clobbering
# the gate field became a self-sustaining loop.


def _fix_round_pair(branch: str = "issue-1-fix") -> tuple[Assignment, Assignment]:
    """The real shape: round 1 (review=request-changes) + the fix round that
    superseded it, both `done`, both on the SAME branch."""
    round1 = replace(
        _completed(branch=branch),
        assignment_id="b8bff1ea023d",
        dispatched_at=100.0,
        review_verdict="request-changes",
    )
    round2 = replace(
        _completed(branch=branch),
        assignment_id="406bcf394032",
        dispatched_at=200.0,
        review_verdict="approve",
    )
    return round1, round2


def test_dispatch_smoke_dedupes_on_the_branch_not_the_work_row(
    gtk_and_server_config: Config,
) -> None:
    """#1819 criterion 1: two `work` rows on one branch produce exactly ONE
    smoke dispatch — counted, not inferred from the absence of an error."""
    round1, round2 = _fix_round_pair()
    board = Board(completed=[round1, round2])
    client = _FakeClient({"id": "smoke-1"})
    diff = lambda repo, branch: ["src/gtk/window.c"]

    dispatched = [
        dispatch_smoke(
            row, board, gtk_and_server_config,
            http_client=client, diff_lookup=diff,
        )
        for row in (round2, round1)
    ]

    assert len([d for d in dispatched if d is not None]) == 1
    assert len([a for a in board.active if a.type == "smoke"]) == 1
    assert len(client.calls) == 1


def test_dispatch_smoke_never_targets_a_superseded_work_row(
    gtk_and_server_config: Config,
) -> None:
    """#1819 criterion 2: the round-1 row is superseded by the fix round on
    the same branch, so it is never a Test dispatch target — not even with an
    empty board.active (i.e. no in-flight smoke for the branch dedupe to
    catch)."""
    round1, round2 = _fix_round_pair()
    board = Board(completed=[round1, round2])

    assert dispatch_smoke(
        round1, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-1"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    ) is None
    assert board.active == []
    # ...and the row is left untouched: no "running" marker on a row nothing
    # is going to run.
    assert round1.test_state is None


def test_dispatch_pending_smoke_never_clears_a_superseded_rows_stale_verdict(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """#4505 (quadraui#4003 incident): row `round1` is superseded by `round2`
    on the same branch and carries a STALE terminal verdict of its own (an
    old `failed`, anchored to a head the branch has since moved past).
    Before this fix, `dispatch_pending_smoke`'s own #3309 staleness handling
    ran UNCONDITIONALLY for every row carrying a terminal verdict — superseded
    or not — so it did a live `gh` staleness probe and then CLEARED
    `round1`'s verdict back to `None` "for re-dispatch", even though the real
    dispatch call a few lines later (`_dispatch_smoke_legs`) was always going
    to refuse it as superseded anyway. That left `round1` eligible again on
    every subsequent tick — re-probing GitHub and re-clearing an already-
    cleared verdict forever, exactly the `dispatch_pending_smoke: ... row
    7fe804a04c5d carries a 'failed' Test verdict ... re-dispatching` log loop
    from the incident. The superseded check must run BEFORE any of that, so
    a superseded row's own recorded verdict — stale or not — is left
    completely untouched."""
    from unittest.mock import patch as _patch

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    round1, round2 = _fix_round_pair()
    round1 = replace(
        round1, test_state="failed", test_reason="headless smoke: old failure",
    )
    # round2 (the superseding row) has never been dispatched at all — a
    # genuine, separate dispatch candidate in its own right, so this test
    # must not assert "nothing was dispatched at all", only that round1
    # specifically is never touched.
    board = Board(completed=[round1, round2])
    # A `gh_ops` that WOULD report staleness if the probe ever ran — proving
    # the early-exit, not merely a probe that happens to agree the row is
    # fresh.
    gh = _FakeGh(branch_sha="newbranchsha", base_sha="newbase", patch_id="newpatch")

    with _patch("coord.smoke._dispatch_smoke_legs", return_value=[]) as mock_dispatch:
        dispatch_pending_smoke(board, gtk_and_server_config, gh_ops=gh)

    dispatched_rows = [call.args[0] for call in mock_dispatch.call_args_list]
    assert round1 not in dispatched_rows, (
        "a superseded row must never reach real dispatch processing at all"
    )
    assert round1.test_state == "failed", (
        "a superseded row's own verdict must be left exactly as it was — "
        "never cleared 'for re-dispatch' on a row nothing will ever "
        "re-dispatch"
    )


def test_dispatch_smoke_superseded_by_a_still_running_fix_round(
    gtk_and_server_config: Config,
) -> None:
    """A fix round that is still RUNNING supersedes too — dispatching against
    the row it is rewriting tests a branch that is about to change."""
    round1, round2 = _fix_round_pair()
    round2 = replace(round2, status="running")
    board = Board(active=[round2], completed=[round1])

    assert dispatch_smoke(
        round1, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-1"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    ) is None


def test_dispatch_smoke_failed_later_row_does_not_supersede(
    gtk_and_server_config: Config,
) -> None:
    """A `failed` fix round produced nothing — the earlier row is still the
    branch's author and stays testable."""
    round1, round2 = _fix_round_pair()
    round2 = replace(round2, status="failed")
    board = Board(completed=[round1, round2])

    assert dispatch_smoke(
        round1, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-1"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    ) is not None


def test_dispatch_smoke_still_dispatches_per_branch_for_two_branches(
    gtk_and_server_config: Config,
) -> None:
    """#1819 criterion 4: the genuine multi-branch case is unaffected — two
    different branches still get their own smokes."""
    a = replace(
        _completed(branch="issue-1-fix"), assignment_id="w1", dispatched_at=100.0
    )
    b = replace(
        _completed(branch="issue-2-other"), assignment_id="w2", dispatched_at=110.0,
        issue_number=288,
    )
    board = Board(completed=[a, b])
    client = _FakeClient({"id": "smoke-x"})
    diff = lambda repo, branch: ["src/gtk/window.c"]

    first = dispatch_smoke(
        a, board, gtk_and_server_config, http_client=client, diff_lookup=diff
    )
    second = dispatch_smoke(
        b, board, gtk_and_server_config, http_client=client, diff_lookup=diff
    )
    assert first is not None and second is not None
    assert len([x for x in board.active if x.type == "smoke"]) == 2


def test_dispatch_pending_smoke_fix_round_shape_dispatches_once(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """#1819 criterion 5, through the bulk path the daemon actually runs.

    The real shape after the re-test arm clears the stale verdict (`coord
    diagnose --stage test --reset` NULLs `test_state` on every work row for
    the issue): two `work` rows sharing a branch, the earlier with
    `review_verdict=request-changes`. Before #1819 this dispatched twice.
    """
    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    round1, round2 = _fix_round_pair()
    board = Board(completed=[round1, round2])
    client = _FakeClient({"id": "smoke-1"})
    # `dispatch_pending_smoke` has no injection seam of its own — it builds
    # the real client, so stub the module's `httpx` handle instead.
    monkeypatch.setattr("coord.smoke.httpx", client)
    monkeypatch.setattr(
        "coord.smoke._fetch_touched_files", lambda repo, branch: ["src/gtk/window.c"]
    )

    dispatched = dispatch_pending_smoke(board, gtk_and_server_config)

    assert len(dispatched) == 1
    assert len([a for a in board.active if a.type == "smoke"]) == 1
    # The run is keyed to the CURRENT work row, not the superseded one.
    assert dispatched[0].review_of_assignment_id == round2.assignment_id


def test_dispatch_pending_smoke_fix_round_shape_with_running_markers(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """The exact board #1797 showed: both rows `test_state="running"`, the
    earlier `review_verdict=request-changes`. `running` is the #1395 transient
    marker, so the bulk scan must leave both alone rather than pile on a
    third and fourth Test worker.

    round2 keeps `test_state="running"` so it's caught by the pre-existing
    `test_state is not None` filter (verifying that path is untouched), but
    round1 is left with no verdict at all (`test_state=None`) so it actually
    reaches `dispatch_smoke` and must be skipped by the NEW #1819
    `superseding_work_row` check — round2 is the later work-like row on the
    same branch, so round1 is superseded and must not get a Test dispatch
    of its own. Without this, a bare `both running` board never drives that
    code path at all: the pre-existing filter would skip both rows before
    either reached `superseding_work_row`."""
    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    round1, round2 = _fix_round_pair()
    round2 = replace(round2, test_state="running")
    board = Board(completed=[round1, round2])

    assert dispatch_pending_smoke(board, gtk_and_server_config) == []


def test_dispatch_smoke_does_not_clobber_a_recorded_verdict(
    gtk_and_server_config: Config, coord_db,
) -> None:
    """#1819 (loop): dispatching a fresh Test run must not, BY ITSELF,
    un-satisfy a gate that was already satisfied.

    `running` is read as "no verdict yet" by every gate (#1395), so stamping
    it over a `passed` row retracts an answer the merge queue was already
    acting on — the clobber that made #1797 spin.
    """
    from coord.state import record_dispatched_assignment, record_test_verdict

    row = replace(_completed(), test_state="passed")
    board = Board(completed=[row])
    record_dispatched_assignment(assignment=row, repo_github="acme/api")
    record_test_verdict(assignment_id=row.assignment_id, test_state="passed")

    result = dispatch_smoke(
        row, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-1"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )

    assert result is not None          # the fresh run DID go out...
    assert row.test_state == "passed"  # ...and the verdict survived it
    persisted = coord_db.execute(
        "SELECT test_state FROM assignments WHERE assignment_id=?",
        (row.assignment_id,),
    ).fetchone()
    assert persisted["test_state"] == "passed"


def test_redispatch_keeps_the_entry_mergeable(
    gtk_and_server_config: Config,
) -> None:
    """#1819 (loop) criterion: verdict recorded → entry mergeable →
    re-dispatch fires → the entry is STILL mergeable.

    Asserting "exactly one dispatch happened" would pass on the old code path
    for a single-work-row issue and still ship the loop; this asserts the
    property the loop actually violated.
    """
    from coord.merge_queue import QueuedMerge, has_smoke_verdict

    round1, round2 = _fix_round_pair()
    # The verdict landed on the fix round, which is what the Test stage ran.
    round2 = replace(round2, test_state="passed", smoke_test="pass")
    board = Board(completed=[round1, round2])

    entry = QueuedMerge(
        assignment_id=round2.assignment_id,
        repo_name="api",
        repo_github="acme/api",
        branch=round2.branch,
        target_branch="main",
        issue_number=round2.issue_number,
        issue_title=round2.issue_title,
        assignment_type="work",
        required_gates=["smoke", "merge"],
    )
    assert has_smoke_verdict(entry, board)

    # A re-dispatch fires (base moved, operator hit the dashboard button, ...).
    smoke = dispatch_smoke(
        round2, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-redispatch"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )
    assert smoke is not None

    # The gate the merge queue reads is STILL satisfied — the loop is broken.
    assert has_smoke_verdict(entry, board)
    # ...and a THIRD run can't pile on while that one is in flight.
    assert dispatch_smoke(
        round2, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-third"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    ) is None


def test_dispatch_pending_smoke_says_why_it_skipped_test_mode_smoke(
    gtk_and_server_config: Config, monkeypatch, caplog,
) -> None:
    """#2024: the `test-mode:smoke` skip is correct but was completely SILENT,
    and silence is what dead-ends an unattended `--fix-of` round — review
    dispatch is held until this row carries a passed/skipped verdict
    (`pipeline.test_precedes_review`) and, under this policy, no automatic
    component will ever record one. The log line has to name the row and the
    two commands that clear it (vimcode#635: 25 min, then 160 min, each
    cleared by hand)."""
    import logging

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: "smoke")
    # Process-lifetime dedupe set — isolate this test from any earlier one.
    monkeypatch.setattr("coord.smoke._TEST_MODE_SKIP_LOGGED", set())

    board = Board(completed=[_completed()])
    with caplog.at_level(logging.INFO, logger="coord.smoke"):
        assert dispatch_pending_smoke(board, gtk_and_server_config) == []

    msg = "\n".join(r.getMessage() for r in caplog.records)
    assert "test-mode:smoke" in msg
    assert "abc123" in msg          # the row an operator has to act on
    assert "coord test" in msg      # ...and how
    assert "--smoke-of" in msg
    # The policy itself is untouched: still no dispatch, no verdict invented.
    assert board.active == []
    assert board.completed[0].test_state is None

    # ...and it says it ONCE per process, not once per tick. #1678 is the
    # standing lesson here: this row can legitimately sit unresolved for
    # hours, and a refusal re-logged every 30 s against a state that cannot
    # change is its own kind of noise.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="coord.smoke"):
        assert dispatch_pending_smoke(board, gtk_and_server_config) == []
    assert [r for r in caplog.records if "test-mode:smoke" in r.getMessage()] == []


def _fix_assignment(*, parent_id: str = "work-1", branch: str = "issue-1-fix") -> Assignment:
    """The literal shape `coord.auto_loop._dispatch_fix` produces for the
    common case: `type=fix_type` where `fix_type` is `"work"` unless the
    source row was `"test-author"`, `review_of_assignment_id=work.assignment_id`
    (link back to the row it fixes), `branch=work.branch` (same branch —
    `--fix-of` reuses it by design), `review_iteration=iteration` (the bounce
    counter). Not a hypothetical fixture — every field here is copied from
    `_dispatch_fix`'s actual `Assignment(...)` construction in
    `coord/auto_loop.py`.
    """
    return replace(
        _completed(branch=branch),
        assignment_id="fix-1",
        dispatched_at=200.0,
        review_of_assignment_id=parent_id,
        review_iteration=1,
    )


def test_dispatch_smoke_dispatches_for_a_fix_assignment(
    gtk_and_server_config: Config,
) -> None:
    """#2024 Ask 1, proved directly rather than asserted in a commit message:
    a completed **fix** assignment (see `_fix_assignment` above) gets a
    Test-stage `smoke` assignment dispatched — exactly like a fresh work row
    does. There never was a `type` filter excluding fix rows: `WORK_LIKE_TYPES`
    only discriminates on `type`, and a fix row's `type` IS `"work"`. The dead
    end this issue reports is specific to the `test-mode:smoke` per-issue
    POLICY skip covered above, not a structural gap in the dispatch path
    itself. Asserted on the board, per the issue's own acceptance criterion —
    not inferred from the gate summary.
    """
    parent = replace(_completed(), assignment_id="work-1", dispatched_at=100.0)
    fix = _fix_assignment()
    board = Board(completed=[parent, fix])

    dispatched = dispatch_smoke(
        fix, board, gtk_and_server_config,
        http_client=_FakeClient({"id": "smoke-fix-1"}),
        diff_lookup=lambda repo, branch: ["src/gtk/window.c"],
    )

    assert dispatched is not None
    assert dispatched.type == "smoke"
    assert dispatched.review_of_assignment_id == "fix-1"
    assert dispatched in board.active


def test_dispatch_pending_smoke_dispatches_for_a_fix_assignment_through_bulk_path(
    gtk_and_server_config: Config, monkeypatch,
) -> None:
    """Same claim as above, through `dispatch_pending_smoke` — the single
    choke point `reconcile()` (human-invoked `coord resume`) and `coord
    notify` (the unattended 5-minute timer) actually route bulk Test-stage
    dispatch through. Proving it only against `dispatch_smoke` would leave
    open the question this issue is actually about: does the UNATTENDED path
    reach a fix row at all. It does, with no per-issue test-mode policy set.
    """
    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)
    monkeypatch.setattr(
        "coord.smoke.httpx", _FakeClient({"id": "smoke-fix-1"}),
    )
    monkeypatch.setattr(
        "coord.smoke._fetch_touched_files", lambda repo, branch: ["src/gtk/window.c"]
    )

    parent = replace(_completed(), assignment_id="work-1", dispatched_at=100.0)
    fix = _fix_assignment()
    board = Board(completed=[parent, fix])

    dispatched = dispatch_pending_smoke(board, gtk_and_server_config)

    assert len(dispatched) == 1
    assert dispatched[0].type == "smoke"
    assert dispatched[0].review_of_assignment_id == "fix-1"
    assert dispatched[0] in board.active


# ── #3182: fan-out verdict aggregation (finalize_smoke_fanout) ──────────────


def _seed_fanout_parent(*, parent_id: str = "w-fanout") -> None:
    """Dispatch a bare WORK row so `record_test_verdict`/`load_assignment_
    test_*` have a real row to read/write — mirrors
    `test_environmental_death_preserves_the_mute_leg_tally`'s own setup."""
    from coord.models import Assignment  # noqa: PLC0415
    from coord.state import _record_dispatched_assignment_local  # noqa: PLC0415

    work = Assignment(
        assignment_id=parent_id, machine_name="dell64", repo_name="api",
        issue_number=7, issue_title="cross-platform fix", type="work",
        status="done", branch="issue-7",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")


def _seed_leg(*, leg_id: str, state: str | None, reason: str | None) -> None:
    from coord.models import Assignment  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        record_test_verdict,
    )

    leg = Assignment(
        assignment_id=leg_id, machine_name="dell64", repo_name="api",
        issue_number=7, issue_title="[smoke:gtk] leg", type="smoke",
        status="done" if state not in (None, "running") else "running",
        branch="issue-7", review_of_assignment_id="w-fanout",
    )
    _record_dispatched_assignment_local(assignment=leg, repo_github="acme/api")
    if state is not None or reason is not None:
        record_test_verdict(assignment_id=leg_id, test_state=state, test_reason=reason)


def test_finalize_smoke_fanout_waits_for_every_leg(coord_db) -> None:
    """Not everyone has reported in — the aggregate must stay `running`, not
    resolve early on the legs that happen to have finished first."""
    from coord.state import record_test_verdict  # noqa: PLC0415

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", state=None, reason=None)
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=windows]]\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [windows]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    from coord.state import load_assignment_test_state  # noqa: PLC0415

    assert load_assignment_test_state("w-fanout") == "running"


def test_finalize_smoke_fanout_fails_when_any_leg_fails(coord_db) -> None:
    """#3182 acceptance: the verdict is red when ANY leg is red, and the
    reason names which capability set failed rather than a bare failure."""
    from coord.state import record_test_verdict  # noqa: PLC0415

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", state="failed", reason="2 Win32 unit tests regressed")
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=windows]]\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [windows]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    from coord.state import (  # noqa: PLC0415
        load_assignment_test_reason,
        load_assignment_test_state,
    )

    assert load_assignment_test_state("w-fanout") == "failed"
    reason = load_assignment_test_reason("w-fanout") or ""
    assert "[windows] failed" in reason
    assert "2 Win32 unit tests regressed" in reason


def test_finalize_smoke_fanout_names_each_failed_legs_own_command(coord_db) -> None:
    """#3298: once command resolution is scoped per partition, two failing
    legs can have run DIFFERENT commands — the aggregate report must name
    which command EACH failing leg ran, or a red macOS leg and a red Windows
    leg read as identical failures."""
    from coord.smoke import _encode_fanout_manifest  # noqa: PLC0415
    from coord.state import record_test_verdict  # noqa: PLC0415

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="failed", reason="2 regressions")
    _seed_leg(leg_id="leg-b", state="failed", reason="3 regressions")
    manifest = _encode_fanout_manifest([
        ("leg-a", ("gtk", "windows"), "cargo xwin test"),
        ("leg-b", ("macos",), "pytest quadraui/tests/macos_suite"),
    ])
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            f"{manifest}\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk+windows]; [macos]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    from coord.state import load_assignment_test_reason  # noqa: PLC0415

    reason = load_assignment_test_reason("w-fanout") or ""
    assert "ran `cargo xwin test`" in reason
    assert "ran `pytest quadraui/tests/macos_suite`" in reason
    assert "2 regressions" in reason and "3 regressions" in reason


def test_finalize_smoke_fanout_folds_pre_3298_two_field_manifest(coord_db) -> None:
    """Backward compat: a manifest written before #3298 (no third
    `=<command_b64>` field) must still fold — `command` reads back as
    unknown (`None`) rather than raising or misparsing the entry."""
    from coord.state import record_test_verdict  # noqa: PLC0415

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", state="failed", reason="2 Win32 unit tests regressed")
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=windows]]\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [windows]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    from coord.state import (  # noqa: PLC0415
        load_assignment_test_reason,
        load_assignment_test_state,
    )

    assert load_assignment_test_state("w-fanout") == "failed"
    reason = load_assignment_test_reason("w-fanout") or ""
    assert "[windows] failed" in reason
    assert "2 Win32 unit tests regressed" in reason
    assert "ran `" not in reason  # no command known — never fabricated


def test_finalize_smoke_fanout_passes_when_every_leg_passes(coord_db) -> None:
    from coord.state import record_test_verdict  # noqa: PLC0415

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", state="passed", reason="ok")
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=windows]]\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [windows]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    from coord.state import load_assignment_test_state  # noqa: PLC0415

    assert load_assignment_test_state("w-fanout") == "passed"


def test_finalize_smoke_fanout_writes_per_leg_failure_evidence_to_parent_test_output(
    coord_db, tmp_path, monkeypatch,
) -> None:
    """Guards against a fix briefing that holds only a bare one-line reason
    (e.g. `headless smoke: exit=1`), the echoed `test_command`, and the
    `[[smoke-fanout:...]]` base64 blob — zero compiler errors, test names,
    or `FAILED STAGES` lines.

    Each failing leg's own stored test output (what a plain-runner leg
    writes via `coord.confirm_test.write_test_output_file`, keyed by the
    LEG's id) folds into the PARENT's own test-output file — the file
    `coord fix` reads ahead of the bare `test_reason` summary.
    """
    from coord.confirm_test import write_test_output_file  # noqa: PLC0415
    from coord.smoke import _encode_fanout_manifest  # noqa: PLC0415
    from coord.state import load_assignment_test_reason, record_test_verdict  # noqa: PLC0415

    coord_state_dir = tmp_path / "coord-state"
    monkeypatch.setattr("coord.state.COORD_DIR", coord_state_dir)

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="failed", reason="headless smoke")
    _seed_leg(leg_id="leg-b", state="failed", reason="headless smoke")
    write_test_output_file(
        "leg-a",
        "running stage 1/1: cargo test --workspace --lib\n"
        "error[E0308]: mismatched types\n"
        " --> src/widget.rs:120:9\n"
        "test result: FAILED. 0 passed; 1 failed\n"
        "FAILED STAGES (stage order, first is likely root): "
        "cargo test --workspace --lib\n"
        "SMOKE: fail exit=1\n",
    )
    write_test_output_file(
        "leg-b",
        "collected 2 items\n"
        "FAILED tests/test_widgets.py::test_widget_resize\n"
        "E       assert 80 == 100\n"
        "========================= 1 failed, 1 passed in 0.05s =====================\n"
        "SMOKE: fail exit=1\n",
    )
    manifest = _encode_fanout_manifest([
        ("leg-a", ("gtk",), "cargo test --workspace --lib"),
        ("leg-b", ("windows",), "pytest quadraui/tests"),
    ])
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            f"{manifest}\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [windows]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    stored = coord_state_dir / "test_output" / "w-fanout.txt"
    assert stored.exists()
    briefing_evidence = stored.read_text()

    assert "cargo test --workspace --lib" in briefing_evidence
    assert "error[E0308]: mismatched types" in briefing_evidence
    assert "FAILED tests/test_widgets.py::test_widget_resize" in briefing_evidence
    assert "E       assert 80 == 100" in briefing_evidence

    # Never the base64 fan-out manifest — that belongs on `test_reason` for
    # machine parsing, never quoted at a fix worker as evidence.
    assert "[[smoke-fanout:" not in briefing_evidence

    # The aggregate `test_reason` is untouched by this — still short, still
    # carries the manifest for `_parse_fanout_manifest`'s own readers.
    reason = load_assignment_test_reason("w-fanout") or ""
    assert "[[smoke-fanout:" in reason


def test_finalize_smoke_fanout_keeps_an_already_rendered_leg_block_verbatim(
    coord_db, tmp_path, monkeypatch,
) -> None:
    """#4473: a leg's own `test_output` can already be a RENDERED
    `format_evidence_block` (what `coord.notify._record_smoke_verdict` /
    `_record_standalone_smoke_leg_verdict` persist via
    `render_persisted_test_output`), not a raw log. Re-running
    `extract_failure_evidence` on that rendered text — rather than pulling
    the block back out verbatim — silently produces an EMPTY record for a
    pure ratchet failure (no error lines to fall back on), collapsing the
    fix briefing to a bare `capability set [...] failed` placeholder.
    """
    from coord.confirm_test import write_test_output_file  # noqa: PLC0415
    from coord.failure_evidence import (  # noqa: PLC0415
        extract_failure_evidence,
        render_persisted_test_output,
    )
    from coord.smoke import _encode_fanout_manifest  # noqa: PLC0415
    from coord.state import record_test_verdict  # noqa: PLC0415

    coord_state_dir = tmp_path / "coord-state"
    monkeypatch.setattr("coord.state.COORD_DIR", coord_state_dir)

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="failed", reason="headless smoke")

    evidence = extract_failure_evidence(
        "FAILED STAGES (stage order, first is likely root): "
        "9-backend-loc-ratchet\n"
        "quadraui-binding-core/src 16165 16003 16003 OVER\n"
    )
    # Exactly what `render_persisted_test_output` writes to the leg's own
    # `test_output` file — a rendered block spliced ahead of the bare
    # log-tail context, not the raw log itself.
    write_test_output_file(
        "leg-a", render_persisted_test_output(evidence.to_dict(), "exit=1"),
    )

    manifest = _encode_fanout_manifest([("leg-a", ("gtk",), None)])
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            f"{manifest}\n"
            "Test stage running across 1 capability-partition leg(s) (#3182): "
            "[gtk]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    stored = (coord_state_dir / "test_output" / "w-fanout.txt").read_text()
    assert "9-backend-loc-ratchet" in stored
    assert "capability set [gtk] failed — headless smoke" not in stored


def test_finalize_smoke_fanout_bounds_the_echoed_command_label(
    coord_db, tmp_path, monkeypatch,
) -> None:
    """A partition's resolved Test-stage command can be a multi-KB,
    CI-shaped multi-stage shell script (#4166) — the one payload the issue
    explicitly forbids echoing into a fix briefing. The header built from
    it must stay a short, single-line label, never the command verbatim.
    """
    from coord.confirm_test import write_test_output_file  # noqa: PLC0415
    from coord.smoke import _encode_fanout_manifest  # noqa: PLC0415
    from coord.state import record_test_verdict  # noqa: PLC0415

    coord_state_dir = tmp_path / "coord-state"
    monkeypatch.setattr("coord.state.COORD_DIR", coord_state_dir)

    huge_command = "set -x\n" + "\n".join(
        f"echo stage {i}; cargo test --features f{i} -p quadraui" for i in range(200)
    )
    assert len(huge_command) > 4000

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="failed", reason="headless smoke")
    write_test_output_file(
        "leg-a",
        "running stage 1/1: cargo test --workspace --lib\n"
        "error[E0308]: mismatched types\n"
        " --> src/widget.rs:120:9\n"
        "test result: FAILED. 0 passed; 1 failed\n"
        "FAILED STAGES (stage order, first is likely root): "
        "cargo test --workspace --lib\n",
    )
    manifest = _encode_fanout_manifest([("leg-a", ("gtk",), huge_command)])
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            f"{manifest}\n"
            "Test stage running across 1 capability-partition leg(s) (#3182): [gtk]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    stored = coord_state_dir / "test_output" / "w-fanout.txt"
    briefing_evidence = stored.read_text()

    assert huge_command not in briefing_evidence
    assert "error[E0308]: mismatched types" in briefing_evidence
    # The header carries only a short, bounded label of the command — never
    # the full multi-stage text.
    header_line = briefing_evidence.splitlines()[0]
    assert len(header_line) < 200

    # The aggregate `test_reason` is read as a briefing fallback when no
    # richer evidence file exists, so its own per-leg headline is bounded
    # the same way.
    from coord.state import load_assignment_test_reason  # noqa: PLC0415

    reason = load_assignment_test_reason("w-fanout") or ""
    assert huge_command not in reason
    assert "(ran `set -x echo stage 0" in reason


def test_finalize_smoke_fanout_carries_a_pre_existing_failure_note(
    coord_db, tmp_path, monkeypatch,
) -> None:
    """#4166: the agent writes a one-line pre-existing-failure note into a
    failing leg's own output when a sibling branch off the same base already
    failed the same way (`coord.base_failure_cache`). The evidence extractor
    keeps compiler/test lines only, so the note has to be carried through
    explicitly — otherwise the fix worker never learns the failure predates
    its branch.
    """
    from coord.base_failure_cache import PRE_EXISTING_NOTE_PREFIX  # noqa: PLC0415
    from coord.confirm_test import write_test_output_file  # noqa: PLC0415
    from coord.smoke import _encode_fanout_manifest  # noqa: PLC0415
    from coord.state import record_test_verdict  # noqa: PLC0415

    coord_state_dir = tmp_path / "coord-state"
    monkeypatch.setattr("coord.state.COORD_DIR", coord_state_dir)

    note = (
        f"{PRE_EXISTING_NOTE_PREFIX} this same failure was already recorded "
        "for quadraui at base 0123456789ab on branch issue-1 (2026-11-20) — "
        "it predates this branch."
    )

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="failed", reason="headless smoke")
    write_test_output_file(
        "leg-a",
        "running stage 1/1: cargo test --workspace --lib\n"
        "error[E0308]: mismatched types\n"
        " --> src/widget.rs:120:9\n"
        "FAILED STAGES (stage order, first is likely root): "
        "cargo test --workspace --lib\n"
        f"{note}\n",
    )
    manifest = _encode_fanout_manifest([("leg-a", ("gtk",), "cargo test --workspace --lib")])
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            f"{manifest}\n"
            "Test stage running across 1 capability-partition leg(s) (#3182): [gtk]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    briefing_evidence = (coord_state_dir / "test_output" / "w-fanout.txt").read_text()

    assert note in briefing_evidence
    assert "error[E0308]: mismatched types" in briefing_evidence


def test_pre_existing_notes_are_capped_and_everything_else_is_ignored() -> None:
    """A leg writes one note; a pathological log carrying many must not pad
    the briefing with all of them, and ordinary log lines never masquerade
    as notes."""
    from coord.base_failure_cache import PRE_EXISTING_NOTE_PREFIX  # noqa: PLC0415
    from coord.smoke import _MAX_PRE_EXISTING_NOTES, _pre_existing_notes  # noqa: PLC0415

    assert _pre_existing_notes("error[E0308]: mismatched types\nSMOKE: fail\n") == []

    many = "".join(f"{PRE_EXISTING_NOTE_PREFIX} note {i}\n" for i in range(20))
    notes = _pre_existing_notes("some log\n" + many)

    assert len(notes) == _MAX_PRE_EXISTING_NOTES
    assert notes[0] == f"{PRE_EXISTING_NOTE_PREFIX} note 0"


@pytest.mark.parametrize(
    "infra_reason",
    [
        "headless smoke: worktree /home/x/.coord/worktrees/leg-b was "
        "deleted out from under the running cargo build",
        # #3912's own two observed field shapes (vimcode#2126/PR#2130,
        # 2026-11-08) — a sibling fan-out leg's build deleting this leg's
        # dependency-info file mid-compile, and a worktree collision
        # removing the toolchain binary out from under the invoking
        # process. Both route through `record_test_verdict` exactly like
        # a worker's own `SMOKE: fail <reason>` would.
        "headless smoke: error: could not parse/generate dep info at: "
        "/home/john/.coord/cargo-target/vimcode/debug/deps/"
        "vimcode_core-623a3dccad0dbb40.d — No such file or directory",
        "headless smoke: could not execute process "
        "`/home/john/.rustup/toolchains/stable/bin/rustc --version` "
        "(No such file or directory (os error 2))",
    ],
)
def test_finalize_smoke_fanout_infra_failed_leg_does_not_clobber_sibling_pass(
    coord_db, infra_reason: str,
) -> None:
    """#3912: a leg whose own failure is a build/worktree infrastructure
    outage (two concurrent fan-out legs racing on one machine) must not fold
    in as a genuine `failed` — the aggregate must stay `running` (never flip
    the sibling's real `passed` to `failed`), and the infra leg's own row
    must clear back to retryable so only ITS partition gets a fresh leg.

    `_seed_leg` records through `coord.state.record_test_verdict` — the
    SAME production write path every real caller uses — so this exercises
    the actual choke point (`coord.state._reclassify_infra_test_failure`)
    that clears an infra-flavoured ``failed`` verdict before it ever lands,
    not a synthetic bypass of it. Confirmed failing against the dep-info/
    rustc-ENOENT reasons before `coord.failure_class._INFRA_RE` grew the
    two new alternatives for them (#3912 review round 1) — those two
    reasons used to classify `KIND_WORK`, so the leg landed as a genuine
    `failed`, folding the aggregate to `failed` and clobbering `leg-a`'s
    pass exactly as the issue report described.
    """
    from coord.state import record_test_verdict  # noqa: PLC0415

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", state="failed", reason=infra_reason)
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=windows]]\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [windows]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    from coord.state import (  # noqa: PLC0415
        load_assignment_test_state,
    )

    # The aggregate never flips to `failed` — the genuine pass survives.
    assert load_assignment_test_state("w-fanout") == "running"
    # The passing sibling's own row is untouched.
    assert load_assignment_test_state("leg-a") == "passed"
    # The infra-flavoured leg is cleared back to retryable, not left `failed`
    # — `_find_leg_for_partition` would otherwise treat it as "already
    # handled" and strand this partition forever.
    assert load_assignment_test_state("leg-b") is None


def test_finalize_smoke_fanout_infra_leg_parks_after_retry_budget_exhausted(
    coord_db,
) -> None:
    """#3912: a SUSTAINED infrastructure outage against the SAME leg row
    (e.g. a human-driven `coord diagnose --reset` that reuses the id, or a
    caller that writes repeated verdicts onto one row directly) still parks
    the fan-out instead of clearing it for retry forever — the shared
    #3315 budget `coord.state._reclassify_infra_test_failure` already
    enforces for every ``test_state="failed"`` write, fan-out leg or not.

    This fold-through-to-the-parent behaviour comes entirely from that one
    choke point (see `finalize_smoke_fanout`'s own #3912 docstring note) —
    `coord/smoke.py` has no fan-out-specific budget logic of its own. See
    `test_finalize_smoke_fanout_infra_leg_with_fresh_id_never_parks` right
    below for the known gap this leaves: a REAL #3182 fan-out leg mints a
    fresh assignment id every retry, so this budget never actually
    accumulates across retries of one partition in production.
    """
    from coord.smoke import (  # noqa: PLC0415
        ENVIRONMENTAL_SMOKE_RETRY_BUDGET,
        TEST_STATE_BLOCKED,
    )
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_state,
        record_test_verdict,
    )

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="passed", reason="ok")
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=windows]]\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [windows]."
        ),
    )

    infra_reason = (
        "headless smoke: worktree /home/x/.coord/worktrees/leg-b was "
        "deleted out from under the running cargo build"
    )
    for i in range(ENVIRONMENTAL_SMOKE_RETRY_BUDGET):
        # Same leg id every time — the row's own `test_reason` history is
        # what the choke point's tally is read off, so reusing it here is
        # what actually lets the budget accumulate across these calls.
        _seed_leg(leg_id="leg-b", state="failed", reason=infra_reason)
        finalize_smoke_fanout("w-fanout")
        parent_state = load_assignment_test_state("w-fanout")
        if i + 1 < ENVIRONMENTAL_SMOKE_RETRY_BUDGET:
            assert parent_state == "running", (
                f"parked too early, after only {i + 1} death(s)"
            )
            assert load_assignment_test_state("leg-b") is None
            record_test_verdict(
                assignment_id="w-fanout", test_state="running",
                test_reason=(
                    "[[smoke-fanout:leg-a=gtk,leg-b=windows]]\n"
                    "Test stage running across 2 capability-partition leg(s) "
                    "(#3182): [gtk]; [windows]."
                ),
            )

    assert load_assignment_test_state("w-fanout") == TEST_STATE_BLOCKED
    assert load_assignment_test_state("leg-b") == TEST_STATE_BLOCKED
    # The still-passing sibling is never touched by the park either.
    assert load_assignment_test_state("leg-a") == "passed"


def test_finalize_smoke_fanout_infra_leg_with_fresh_id_never_parks(
    coord_db,
) -> None:
    """#3912 review: documents the accepted trade-off of leaning on
    `coord.state`'s per-ROW retry budget rather than a fan-out-specific,
    parent-scoped one (see `finalize_smoke_fanout`'s docstring). A REAL
    #3182 fan-out leg mints a brand-new assignment id every re-dispatch
    (`coord.smoke._dispatch_smoke_fanout`), so the budget this test's
    sibling (`..._parks_after_retry_budget_exhausted`) exercises never
    actually accumulates in production: each fresh leg id's own row starts
    its tally at zero. The partition keeps re-dispatching indefinitely
    instead of parking — acceptable (see docstring), but worth pinning
    explicitly rather than leaving it an unstated difference from the old,
    unreachable fan-out-specific budget this PR removed.
    """
    from coord.smoke import ENVIRONMENTAL_SMOKE_RETRY_BUDGET  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_state,
        record_test_verdict,
    )

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="passed", reason="ok")
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=windows]]\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [windows]."
        ),
    )

    infra_reason = (
        "headless smoke: worktree /home/x/.coord/worktrees/leg-b was "
        "deleted out from under the running cargo build"
    )
    # One more death than the budget allows — but each one lands on a
    # BRAND-NEW leg id, exactly as a real fan-out retry would.
    for i in range(ENVIRONMENTAL_SMOKE_RETRY_BUDGET + 1):
        _seed_leg(leg_id=f"leg-b-retry-{i}", state="failed", reason=infra_reason)
        record_test_verdict(
            assignment_id="w-fanout", test_state="running",
            test_reason=(
                f"[[smoke-fanout:leg-a=gtk,leg-b-retry-{i}=windows]]\n"
                "Test stage running across 2 capability-partition leg(s) "
                f"(#3182): [gtk]; [windows]."
            ),
        )
        finalize_smoke_fanout("w-fanout")
        assert load_assignment_test_state("w-fanout") == "running"
        assert load_assignment_test_state(f"leg-b-retry-{i}") is None

    # Never parks, and the passing sibling is never touched either.
    assert load_assignment_test_state("w-fanout") == "running"
    assert load_assignment_test_state("leg-a") == "passed"


def test_finalize_smoke_fanout_is_a_noop_for_a_non_fanout_row(coord_db) -> None:
    """No manifest in `test_reason` — an ordinary single-leg row — must never
    be touched by the fan-out aggregator."""
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_state,
        record_test_verdict,
    )

    _seed_fanout_parent()
    record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason="dispatched: Test stage running (#1426)",
    )

    finalize_smoke_fanout("w-fanout")

    assert load_assignment_test_state("w-fanout") == "running"


def test_finalize_smoke_fanout_never_clobbers_an_already_terminal_parent(
    coord_db,
) -> None:
    """A human `coord test --passed` (or an earlier finalize call) already
    landed a terminal verdict — a later leg reporting in must not overwrite
    it."""
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_state,
        record_test_verdict,
    )

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", state="failed", reason="late straggler")
    record_test_verdict(
        assignment_id="w-fanout", test_state="passed",
        test_reason="human override via `coord test --passed`",
    )

    finalize_smoke_fanout("w-fanout")

    assert load_assignment_test_state("w-fanout") == "passed"


def test_smoke_leg_issue_title_round_trips_through_smoke_leg_capabilities() -> None:
    title = smoke_leg_issue_title("Fix cross-platform bug", ("windows", "gtk"))
    assert title == "[smoke:gtk+windows] Fix cross-platform bug"
    assert smoke_leg_capabilities(title) == ("gtk", "windows")
    # An ordinary, untagged single-leg row is never mistaken for a leg.
    assert smoke_leg_capabilities("[smoke] Fix cross-platform bug") is None
    assert smoke_leg_capabilities(None) is None


# ── #3695: re-checking a Test-stage routing dead end every tick ────────────
#
# `required_caps_from_test_reason` recovers the capability list a `(#1672)`
# "no capability-matched machine" reason embedded, EXCEPT when the reason's
# own cause is "no configured machine declares this capability at all" — a
# config gap, never self-clearing, which must read as `None` so the drive-
# queue sweep never mistakes it for a re-checkable fleet-state cause.
# `test_stage_routable_now` is the cheap per-tick recheck itself: it REUSES
# `rank_smoke_machines` rather than re-deriving routing logic, then crosses
# the result against the board daemon's cached `/health` payload.


def test_required_caps_from_test_reason_returns_none_for_no_reason() -> None:
    from coord.smoke import required_caps_from_test_reason

    assert required_caps_from_test_reason(None) is None
    assert required_caps_from_test_reason("") is None


def test_required_caps_from_test_reason_returns_none_for_no_configured_machine() -> None:
    """The #3695 scenario-(c) shape: a config gap, not fleet state — this is
    the ONE case `is_test_stage_routing_dead_end_reason` cannot itself tell
    apart from a self-clearing fleet-state cause, so the split is pinned
    here instead."""
    from coord.smoke import required_caps_from_test_reason

    reason = (
        "Test stage cannot be routed: no configured machine declares "
        "capability [gtk] AND can build repo 'api' — the Test stage cannot "
        "run for this completion until a capable machine is added."
    )
    assert required_caps_from_test_reason(reason) is None


def test_required_caps_from_test_reason_returns_none_with_no_bracket() -> None:
    from coord.smoke import required_caps_from_test_reason

    assert required_caps_from_test_reason("no capability bracket in this text") is None


def test_required_caps_from_test_reason_returns_empty_list_for_any_capable_machine() -> None:
    from coord.smoke import required_caps_from_test_reason

    reason = "capability [(none — any capable machine)] for repo 'api' is paused"
    assert required_caps_from_test_reason(reason) == []


def test_required_caps_from_test_reason_parses_a_real_bracketed_list() -> None:
    from coord.smoke import required_caps_from_test_reason

    reason = (
        "Test stage cannot be routed: every machine that declares capability "
        "[gtk, windows] for repo 'api' is paused or inside its quiet-hours "
        "window right now: desktop-a. (#2636)"
    )
    assert required_caps_from_test_reason(reason) == ["gtk", "windows"]


def test_stage_routable_now_is_true_when_a_capable_machine_is_free(
    three_gtk_config: Config,
) -> None:
    from coord.smoke import test_stage_routable_now

    assert test_stage_routable_now(["gtk"], "api", Board(), three_gtk_config) is True


def test_stage_routable_now_is_false_when_no_machine_declares_the_capability(
    three_gtk_config: Config,
) -> None:
    """Reuses `rank_smoke_machines` — no candidates at all means not
    routable, the same as a busy/paused/cordoned fleet would report."""
    from coord.smoke import test_stage_routable_now

    assert test_stage_routable_now(["cuda"], "api", Board(), three_gtk_config) is False


def test_stage_routable_now_is_false_when_the_only_candidate_is_unreachable(
    three_gtk_config: Config,
) -> None:
    """`rank_smoke_machines` alone would say "routable" here — the health
    cross-check against the board daemon's cached payload is what catches a
    machine that is capability-matched but not actually reachable right
    now."""
    from coord.config import Config as _Config

    single = _Config(
        repos=three_gtk_config.repos,
        machines=[m for m in three_gtk_config.machines if m.name == "desktop-a"],
        smoke_tests=three_gtk_config.smoke_tests,
    )
    payload = {
        "fleet_health": {
            "machine_health": [
                {"machine": "desktop-a", "state": "timeout", "stale": False},
            ],
        },
    }
    from coord.smoke import test_stage_routable_now

    assert (
        test_stage_routable_now(["gtk"], "api", Board(), single, payload=payload)
        is False
    )


def test_stage_routable_now_skips_the_health_cross_check_when_no_payload(
    three_gtk_config: Config,
) -> None:
    """`payload=None` (the shell's own fail-soft fallback when the board
    daemon fetch itself errors) must not block an otherwise-routable
    reading — only degrade to capability/pause/cordon routing alone."""
    from coord.smoke import test_stage_routable_now

    assert (
        test_stage_routable_now(["gtk"], "api", Board(), three_gtk_config, payload=None)
        is True
    )


# ── cancel_stale_smoke_legs (#3696) ─────────────────────────────────────────


def _smoke_leg(
    *,
    machine: str = "server",
    repo: str = "api",
    branch: str = "issue-287-fix",
    status: str = "running",
    assignment_id: str = "smoke1",
) -> Assignment:
    return Assignment(
        machine_name=machine,
        repo_name=repo,
        issue_number=287,
        issue_title="Test: GTK key routing fix",
        briefing="Smoke briefing",
        assignment_id=assignment_id,
        status=status,
        branch=branch,
        dispatched_at=0.0,
        type="smoke",
    )


def test_cancel_stale_smoke_legs_cancels_matching_running_leg(
    monkeypatch, gtk_and_server_config: Config,
) -> None:
    from coord.network import CancelResult

    seen: list[tuple[str, str]] = []

    def _fake_cancel(machine, assignment_id, **kwargs):
        seen.append((machine.name, assignment_id))
        return CancelResult(ok=True, status="cancelled")

    monkeypatch.setattr("coord.network.cancel_assignment", _fake_cancel)

    leg = _smoke_leg()
    board = Board(active=[leg])

    cancelled = cancel_stale_smoke_legs(
        board, gtk_and_server_config, repo_name="api", branch="issue-287-fix",
    )

    assert cancelled == [leg]
    assert seen == [("server", "smoke1")]


def test_cancel_stale_smoke_legs_cancels_pending_leg_too(
    monkeypatch, gtk_and_server_config: Config,
) -> None:
    from coord.network import CancelResult

    monkeypatch.setattr(
        "coord.network.cancel_assignment",
        lambda machine, assignment_id, **kwargs: CancelResult(ok=True, status="cancelled"),
    )

    leg = _smoke_leg(status="pending")
    board = Board(active=[leg])

    cancelled = cancel_stale_smoke_legs(
        board, gtk_and_server_config, repo_name="api", branch="issue-287-fix",
    )

    assert cancelled == [leg]


def test_cancel_stale_smoke_legs_ignores_other_branches_and_repos(
    monkeypatch, gtk_and_server_config: Config,
) -> None:
    called = []
    monkeypatch.setattr(
        "coord.network.cancel_assignment",
        lambda machine, assignment_id, **kwargs: called.append(assignment_id),
    )

    other_branch = _smoke_leg(branch="issue-999-fix", assignment_id="smoke-other-branch")
    other_repo = _smoke_leg(repo="other-repo", assignment_id="smoke-other-repo")
    board = Board(active=[other_branch, other_repo])

    cancelled = cancel_stale_smoke_legs(
        board, gtk_and_server_config, repo_name="api", branch="issue-287-fix",
    )

    assert cancelled == []
    assert called == []


def test_cancel_stale_smoke_legs_ignores_non_smoke_and_finished_legs(
    monkeypatch, gtk_and_server_config: Config,
) -> None:
    """A `type="work"` row and an already-`"done"` smoke leg on the exact
    same branch must not be touched — only in-flight (`running`/`pending`)
    `type="smoke"` legs are superseded by a new fix round."""
    called = []
    monkeypatch.setattr(
        "coord.network.cancel_assignment",
        lambda machine, assignment_id, **kwargs: called.append(assignment_id),
    )

    work_row = _completed(branch="issue-287-fix")
    done_smoke = _smoke_leg(status="done", assignment_id="smoke-done")
    board = Board(active=[work_row, done_smoke])

    cancelled = cancel_stale_smoke_legs(
        board, gtk_and_server_config, repo_name="api", branch="issue-287-fix",
    )

    assert cancelled == []
    assert called == []


def test_cancel_stale_smoke_legs_skips_machine_missing_from_config(
    monkeypatch, gtk_and_server_config: Config,
) -> None:
    """A leg's machine no longer in `config.machines` must be skipped —
    best-effort, never raising — rather than block the fix dispatch that
    called this."""
    called = []
    monkeypatch.setattr(
        "coord.network.cancel_assignment",
        lambda machine, assignment_id, **kwargs: called.append(assignment_id),
    )

    leg = _smoke_leg(machine="decommissioned-box")
    board = Board(active=[leg])

    cancelled = cancel_stale_smoke_legs(
        board, gtk_and_server_config, repo_name="api", branch="issue-287-fix",
    )

    assert cancelled == [leg]
    assert called == []


def test_cancel_stale_smoke_legs_tolerates_cancel_failure(
    monkeypatch, gtk_and_server_config: Config,
) -> None:
    """A failed agent-side cancel (machine unreachable, dirty worktree,
    etc.) is logged, not raised — the leg is still reported as
    attempted-cancel so the caller can count/log it."""
    from coord.network import CancelResult

    monkeypatch.setattr(
        "coord.network.cancel_assignment",
        lambda machine, assignment_id, **kwargs: CancelResult(
            ok=False, error="connection refused",
        ),
    )

    leg = _smoke_leg()
    board = Board(active=[leg])

    cancelled = cancel_stale_smoke_legs(
        board, gtk_and_server_config, repo_name="api", branch="issue-287-fix",
    )

    assert cancelled == [leg]


# ── #4098: pre-Test cross-platform compile check ────────────────────────────


def test_cross_platform_checks_config_defaults_to_empty() -> None:
    from coord.config import _parse_smoke_tests

    cfg = _parse_smoke_tests(None)
    assert cfg.cross_platform_checks == {}

    cfg2 = _parse_smoke_tests({"auto_queue": True})
    assert cfg2.cross_platform_checks == {}


def test_cross_platform_checks_config_parses_repo_scoped_capability_command_map() -> None:
    """#4098 review: keyed by LOCAL REPO NAME first, then capability — never
    a flat `{capability: command}` map, which would run one repo's compile
    command inside every OTHER repo's own worktree too."""
    from coord.config import _parse_smoke_tests

    cfg = _parse_smoke_tests({
        "auto_queue": True,
        "cross_platform_checks": {
            "quadraui": {
                "macos": "cargo check -p quadraui --features macos --all-targets",
                "win": (
                    "cargo check -p quadraui --features win --all-targets "
                    "--target x86_64-pc-windows-msvc"
                ),
            },
            "other-repo": {"macos": "make check-macos"},
        },
    })

    assert cfg.cross_platform_checks == {
        "quadraui": {
            "macos": "cargo check -p quadraui --features macos --all-targets",
            "win": (
                "cargo check -p quadraui --features win --all-targets "
                "--target x86_64-pc-windows-msvc"
            ),
        },
        "other-repo": {"macos": "make check-macos"},
    }


def test_cross_platform_checks_config_rejects_non_mapping() -> None:
    from coord.config import ConfigError, _parse_smoke_tests

    with pytest.raises(ConfigError, match="cross_platform_checks must be a mapping"):
        _parse_smoke_tests({"cross_platform_checks": ["not", "a", "mapping"]})


def test_cross_platform_checks_config_rejects_non_mapping_repo_value() -> None:
    from coord.config import ConfigError, _parse_smoke_tests

    with pytest.raises(ConfigError, match="mapping of capability to command"):
        _parse_smoke_tests({"cross_platform_checks": {"quadraui": "cargo check"}})


def test_cross_platform_checks_config_rejects_empty_repo_key() -> None:
    from coord.config import ConfigError, _parse_smoke_tests

    with pytest.raises(ConfigError, match="non-empty repo-name strings"):
        _parse_smoke_tests({"cross_platform_checks": {"": {"macos": "cargo check"}}})


def test_cross_platform_checks_config_rejects_empty_capability_key() -> None:
    from coord.config import ConfigError, _parse_smoke_tests

    with pytest.raises(ConfigError, match="non-empty capability strings"):
        _parse_smoke_tests({"cross_platform_checks": {"quadraui": {"": "cargo check"}}})


def test_cross_platform_checks_config_rejects_empty_command() -> None:
    from coord.config import ConfigError, _parse_smoke_tests

    with pytest.raises(ConfigError, match="non-empty command string"):
        _parse_smoke_tests({"cross_platform_checks": {"quadraui": {"macos": ""}}})


def test_pending_cross_platform_checks_excludes_the_work_machines_own_capabilities() -> None:
    """The literal #4098 acceptance line: the cross-check only runs for
    capabilities OTHER than the Work leg's own machine — a Windows worker
    already proved `win` compiles by building there, so only `macos` is
    still unverified."""
    from coord.config import Config
    from coord.smoke import pending_cross_platform_checks

    cfg = Config(
        repos=[], machines=[],
        smoke_tests=SmokeTestsConfig(cross_platform_checks={
            "api": {
                "macos": "cargo check --features macos",
                "win": "cargo check --features win",
            },
        }),
    )

    assert pending_cross_platform_checks(["win", "rust"], "api", cfg) == [
        ("macos", "cargo check --features macos"),
    ]


def test_pending_cross_platform_checks_empty_when_work_machine_covers_everything() -> None:
    from coord.config import Config
    from coord.smoke import pending_cross_platform_checks

    cfg = Config(
        repos=[], machines=[],
        smoke_tests=SmokeTestsConfig(cross_platform_checks={
            "api": {"macos": "cargo check --features macos"},
        }),
    )

    assert pending_cross_platform_checks(["macos", "rust"], "api", cfg) == []


def test_pending_cross_platform_checks_empty_when_unconfigured() -> None:
    """#4098 acceptance: no config, no behaviour change."""
    from coord.config import Config
    from coord.smoke import pending_cross_platform_checks

    assert pending_cross_platform_checks(["win"], "api", Config(repos=[], machines=[])) == []


def test_pending_cross_platform_checks_scoped_to_the_completed_rows_own_repo() -> None:
    """#4098 review (blocking): a `cross_platform_checks` entry configured
    for ONE repo must never apply to a different repo's own Work row — a
    `cargo check -p quadraui` command only compiles inside quadraui's own
    checkout, so it must not be dispatched for `other-repo` just because
    both repos share the one fleet-wide `smoke_tests:` block."""
    from coord.config import Config
    from coord.smoke import pending_cross_platform_checks

    cfg = Config(
        repos=[], machines=[],
        smoke_tests=SmokeTestsConfig(cross_platform_checks={
            "quadraui": {"macos": "cargo check -p quadraui --features macos"},
        }),
    )

    assert pending_cross_platform_checks(["win"], "other-repo", cfg) == []


def test_dispatch_smoke_legs_unaffected_when_cross_platform_checks_unconfigured(
    repo: Repo,
) -> None:
    """#4098 acceptance: with no `cross_platform_checks` configured, the
    ordinary single-leg Test-stage dispatch fires exactly as it always
    has — the precheck hook is a complete no-op."""
    from coord.smoke import _dispatch_smoke_legs

    cfg = Config(
        repos=[repo],
        machines=[_machine("server", "server.tail", caps=["python"])],
        smoke_tests=SmokeTestsConfig(auto_queue=True),
    )
    completed = _completed()
    client = _MultiHostClient(assign={"server.tail": {"id": "ordinary-leg"}})

    legs = _dispatch_smoke_legs(
        completed, Board(), cfg, http_client=client,
        diff_lookup=lambda r, b: [],
    )

    assert len(legs) == 1
    assert legs[0].assignment_id == "ordinary-leg"
    assert legs[0].issue_title == "[smoke] GTK key routing fix"


def test_dispatch_cross_platform_precheck_runs_only_missing_capability_on_another_machine(
    repo: Repo,
) -> None:
    """End-to-end #4098: the Work leg ran on `winbox` (declares `win`), so
    only the `macos` cross-check is pending, and it is dispatched to
    `macbox` — the one OTHER machine that declares it — never to `winbox`
    itself and never for `win`."""
    from coord.smoke import _dispatch_smoke_legs, _parse_xcheck_manifest

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("winbox", "winbox.tail", caps=["win"], path="/w/api"),
            _machine("macbox", "macbox.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            cross_platform_checks={
                "api": {
                    "win": "cargo check --features win",
                    "macos": "cargo check --features macos",
                },
            },
        ),
    )
    completed = _completed(machine="winbox")
    client = _MultiHostClient(assign={"macbox.tail": {"id": "macos-xcheck"}})

    legs = _dispatch_smoke_legs(
        completed, Board(), cfg, http_client=client,
        diff_lookup=lambda r, b: [],
    )

    assert len(legs) == 1
    assert legs[0].machine_name == "macbox"
    assert client.assigned_hosts == ["macbox.tail"]
    assert completed.test_state == "running"
    assert _parse_xcheck_manifest(completed.test_reason) == [("macos-xcheck", "macos")]


def test_dispatch_cross_platform_precheck_fails_open_when_unroutable(repo: Repo) -> None:
    """A configured capability with NO capable machine must never
    permanently block the real Test stage — it fails open (logs and
    proceeds) rather than returning an empty, stuck-forever precheck
    round."""
    from coord.smoke import _dispatch_smoke_legs

    cfg = Config(
        repos=[repo],
        machines=[_machine("winbox", "winbox.tail", caps=["win"], path="/w/api")],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            cross_platform_checks={"api": {"macos": "cargo check --features macos"}},
        ),
    )
    completed = _completed(machine="winbox")
    client = _MultiHostClient(assign={"winbox.tail": {"id": "ordinary-leg"}})

    legs = _dispatch_smoke_legs(
        completed, Board(), cfg, http_client=client,
        diff_lookup=lambda r, b: [],
    )

    # No machine declares `macos` — the precheck fails open, and the
    # ordinary single-leg dispatch (the only remaining capable machine,
    # `winbox` itself) runs exactly as if nothing were configured.
    assert len(legs) == 1
    assert legs[0].machine_name == "winbox"
    assert legs[0].assignment_id == "ordinary-leg"


def test_dispatch_cross_platform_precheck_carries_prior_retry_tallies_forward(
    repo: Repo, coord_db,
) -> None:
    """#4098 review (blocking): dispatching a precheck round must not
    replace `test_reason` wholesale — any #2272/#3315/#3737 retry tally
    already on the row (from an earlier REAL Test-stage dispatch attempt
    that this precheck now runs ahead of) must still be readable
    afterwards, or those budgets silently reset to zero every round."""
    from coord.smoke import (
        ENVIRONMENTAL_SMOKE_MARKER,
        NO_SMOKE_VERDICT_MARKER,
        _dispatch_smoke_legs,
        environmental_smoke_legs,
        mute_smoke_legs,
    )
    from coord.state import _record_dispatched_assignment_local

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("winbox", "winbox.tail", caps=["win"], path="/w/api"),
            _machine("macbox", "macbox.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            cross_platform_checks={"api": {"macos": "cargo check --features macos"}},
        ),
    )
    completed = _completed(machine="winbox")
    completed.assignment_id = "xcheck-tally-work"
    completed.test_reason = f"{NO_SMOKE_VERDICT_MARKER}\n{ENVIRONMENTAL_SMOKE_MARKER}"
    _record_dispatched_assignment_local(
        assignment=Assignment(
            assignment_id="xcheck-tally-work", machine_name="winbox", repo_name="api",
            issue_number=completed.issue_number, issue_title=completed.issue_title,
            type="work", status="done", branch=completed.branch,
        ),
        repo_github="acme/api",
    )
    client = _MultiHostClient(assign={"macbox.tail": {"id": "macos-xcheck"}})

    _dispatch_smoke_legs(
        completed, Board(), cfg, http_client=client,
        diff_lookup=lambda r, b: [],
    )

    assert mute_smoke_legs(completed.test_reason) == 1
    assert environmental_smoke_legs(completed.test_reason) == 1


def _seed_xcheck_work(*, assignment_id: str = "xcheck-work") -> None:
    """Dispatch a bare WORK row so `record_test_verdict`/`load_assignment_
    test_*` have a real row to read/write — mirrors `_seed_fanout_parent`'s
    own setup for the #3182 fan-out finalize tests."""
    from coord.state import _record_dispatched_assignment_local  # noqa: PLC0415

    work = Assignment(
        assignment_id=assignment_id, machine_name="winbox", repo_name="api",
        issue_number=77, issue_title="cross-platform fix", type="work",
        status="done", branch="issue-77-fix",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")


def _seed_xcheck_leg(
    *, leg_id: str, state: str | None, reason: str | None,
    parent_id: str = "xcheck-work",
) -> None:
    from coord.state import (  # noqa: PLC0415
        _record_dispatched_assignment_local,
        record_test_verdict,
    )

    leg = Assignment(
        assignment_id=leg_id, machine_name="macbox", repo_name="api",
        issue_number=77, issue_title="[smoke:xcheck-macos] leg", type="smoke",
        status="done" if state not in (None, "running") else "running",
        branch="issue-77-fix", review_of_assignment_id=parent_id,
    )
    _record_dispatched_assignment_local(assignment=leg, repo_github="acme/api")
    if state is not None or reason is not None:
        record_test_verdict(assignment_id=leg_id, test_state=state, test_reason=reason)


def _xcheck_completed(*, test_reason: str | None) -> Assignment:
    return Assignment(
        assignment_id="xcheck-work", machine_name="winbox", repo_name="api",
        issue_number=77, issue_title="cross-platform fix", type="work",
        status="done", branch="issue-77-fix", test_state="running",
        test_reason=test_reason,
    )


def test_resolve_cross_platform_precheck_is_a_noop_for_an_ordinary_running_leg(
    coord_db,
) -> None:
    """A plain in-flight Test leg (no `[[xcheck:...]]` manifest) is left
    completely untouched — this function must never mistake it for a
    #4098 precheck round."""
    from coord.smoke import _resolve_cross_platform_precheck

    completed = _xcheck_completed(test_reason="dispatched: Test stage running (#1426)")
    assert _resolve_cross_platform_precheck(completed, Board()) is None
    assert completed.test_state == "running"


def test_resolve_cross_platform_precheck_pending_when_a_leg_has_not_reported(
    coord_db,
) -> None:
    from coord.smoke import _encode_xcheck_manifest, _resolve_cross_platform_precheck
    from coord.state import record_test_verdict

    _seed_xcheck_work()
    _seed_xcheck_leg(leg_id="leg-macos", state="passed", reason="ok")
    _seed_xcheck_leg(leg_id="leg-win", state=None, reason=None)
    manifest = _encode_xcheck_manifest([("leg-macos", "macos"), ("leg-win", "win")])
    record_test_verdict(
        assignment_id="xcheck-work", test_state="running", test_reason=manifest,
    )
    completed = _xcheck_completed(test_reason=manifest)

    assert _resolve_cross_platform_precheck(completed, Board()) == "pending"
    assert completed.test_state == "running"


def test_resolve_cross_platform_precheck_failed_skips_fanout_and_triggers_triage(
    coord_db,
) -> None:
    """#4098 acceptance: a compile failure goes straight to triage — the
    row is folded onto a terminal `test_state="failed"` with a non-empty
    reason, the exact shape `coord drive`'s existing triage-first
    `_decide_test` routing requires (#2596's "never a bare failed with no
    reason") — no separate triage machinery of its own, and the full
    fan-out is never dispatched."""
    from coord.smoke import _encode_xcheck_manifest, _resolve_cross_platform_precheck
    from coord.state import load_assignment_test_state, record_test_verdict

    _seed_xcheck_work()
    _seed_xcheck_leg(leg_id="leg-macos", state="passed", reason="ok")
    _seed_xcheck_leg(
        leg_id="leg-win", state="failed",
        reason="error[E0599]: no field `foo` on type `Bar`",
    )
    manifest = _encode_xcheck_manifest([("leg-macos", "macos"), ("leg-win", "win")])
    record_test_verdict(
        assignment_id="xcheck-work", test_state="running", test_reason=manifest,
    )
    completed = _xcheck_completed(test_reason=manifest)

    outcome = _resolve_cross_platform_precheck(completed, Board())

    assert outcome == "failed"
    assert completed.test_state == "failed"
    assert completed.test_reason
    assert "error[E0599]: no field `foo` on type `Bar`" in completed.test_reason
    assert load_assignment_test_state("xcheck-work") == "failed"


def test_resolve_cross_platform_precheck_passed_clears_verdict_for_the_real_fanout(
    coord_db,
) -> None:
    """#4098 acceptance: a clean precheck proceeds to the fan-out — the
    row's verdict is CLEARED back to `None` rather than left `running` or
    stamped `passed`, so the next dispatch tick runs the real Test-stage
    suite exactly as if no precheck had ever happened."""
    from coord.smoke import _encode_xcheck_manifest, _resolve_cross_platform_precheck
    from coord.state import load_assignment_test_state, record_test_verdict

    _seed_xcheck_work()
    _seed_xcheck_leg(leg_id="leg-macos", state="passed", reason="ok")
    _seed_xcheck_leg(leg_id="leg-win", state="passed", reason="ok")
    manifest = _encode_xcheck_manifest([("leg-macos", "macos"), ("leg-win", "win")])
    record_test_verdict(
        assignment_id="xcheck-work", test_state="running", test_reason=manifest,
    )
    completed = _xcheck_completed(test_reason=manifest)

    outcome = _resolve_cross_platform_precheck(completed, Board())

    assert outcome == "passed"
    assert completed.test_state is None
    assert load_assignment_test_state("xcheck-work") is None


def test_resolve_cross_platform_precheck_dead_leg_fails_open(coord_db) -> None:
    """#4098 review (blocking): a leg cleared by a #2272 mute or #1605
    environmental-death path (`test_state=None`) while its own `status` has
    already reached `"done"` is never retried under this precheck's leg id
    — without this, `any(state in (None, "running") ...)` held the round at
    "pending" forever. The resolver must instead fail OPEN (proceed to the
    real Test-stage fan-out) rather than hang, distinguishing this from a
    genuinely still-running leg via the leg's own row on `board`."""
    from coord.smoke import _encode_xcheck_manifest, _resolve_cross_platform_precheck
    from coord.state import load_assignment_test_state, record_test_verdict

    _seed_xcheck_work()
    _seed_xcheck_leg(leg_id="leg-macos", state="passed", reason="ok")
    # `leg-win`'s own row reached `status="done"` but recorded NO verdict —
    # the dead-leg shape. `_seed_xcheck_leg`'s `state=None` branch already
    # leaves `test_state` unset; override its `status` to "done" directly.
    dead_leg = Assignment(
        assignment_id="leg-win", machine_name="macbox", repo_name="api",
        issue_number=77, issue_title="[smoke:xcheck-win] leg", type="smoke",
        status="done", branch="issue-77-fix", review_of_assignment_id="xcheck-work",
    )
    manifest = _encode_xcheck_manifest([("leg-macos", "macos"), ("leg-win", "win")])
    record_test_verdict(
        assignment_id="xcheck-work", test_state="running", test_reason=manifest,
    )
    completed = _xcheck_completed(test_reason=manifest)
    board = Board(completed=[dead_leg])

    outcome = _resolve_cross_platform_precheck(completed, board)

    assert outcome == "passed"
    assert completed.test_state is None
    assert load_assignment_test_state("xcheck-work") is None
    assert "inconclusive" in (completed.test_reason or "")
    assert "win" in (completed.test_reason or "")


def test_resolve_cross_platform_precheck_dead_leg_does_not_mask_a_real_failure(
    coord_db,
) -> None:
    """A dead leg never suppresses a REAL failure recorded by a sibling —
    fail-open only applies when nothing else failed."""
    from coord.smoke import _encode_xcheck_manifest, _resolve_cross_platform_precheck
    from coord.state import load_assignment_test_state, record_test_verdict

    _seed_xcheck_work()
    _seed_xcheck_leg(
        leg_id="leg-macos", state="failed", reason="compile error on macos",
    )
    dead_leg = Assignment(
        assignment_id="leg-win", machine_name="macbox", repo_name="api",
        issue_number=77, issue_title="[smoke:xcheck-win] leg", type="smoke",
        status="done", branch="issue-77-fix", review_of_assignment_id="xcheck-work",
    )
    manifest = _encode_xcheck_manifest([("leg-macos", "macos"), ("leg-win", "win")])
    record_test_verdict(
        assignment_id="xcheck-work", test_state="running", test_reason=manifest,
    )
    completed = _xcheck_completed(test_reason=manifest)
    board = Board(completed=[dead_leg])

    outcome = _resolve_cross_platform_precheck(completed, board)

    assert outcome == "failed"
    assert load_assignment_test_state("xcheck-work") == "failed"
    assert "compile error on macos" in (completed.test_reason or "")


def test_resolve_cross_platform_precheck_still_pending_when_leg_is_genuinely_running(
    coord_db,
) -> None:
    """A leg whose own row is still `"running"`/`"pending"` on `board` is
    genuinely in flight — never classified as dead just because
    `test_state` hasn't landed yet."""
    from coord.smoke import _encode_xcheck_manifest, _resolve_cross_platform_precheck
    from coord.state import record_test_verdict

    _seed_xcheck_work()
    _seed_xcheck_leg(leg_id="leg-macos", state="passed", reason="ok")
    running_leg = Assignment(
        assignment_id="leg-win", machine_name="macbox", repo_name="api",
        issue_number=77, issue_title="[smoke:xcheck-win] leg", type="smoke",
        status="running", branch="issue-77-fix", review_of_assignment_id="xcheck-work",
    )
    manifest = _encode_xcheck_manifest([("leg-macos", "macos"), ("leg-win", "win")])
    record_test_verdict(
        assignment_id="xcheck-work", test_state="running", test_reason=manifest,
    )
    completed = _xcheck_completed(test_reason=manifest)
    board = Board(active=[running_leg])

    assert _resolve_cross_platform_precheck(completed, board) == "pending"
    assert completed.test_state == "running"


def test_resolve_cross_platform_precheck_pass_carries_prior_retry_tallies_forward(
    coord_db,
) -> None:
    """#4098 review (blocking): a pass must not erase the #2272/#3315/#3737
    retry tallies already accrued on the row from an EARLIER real
    Test-stage dispatch attempt — a flat-prose replacement here would
    silently reset every one of those budgets to zero on every precheck
    round."""
    from coord.smoke import (
        ENVIRONMENTAL_SMOKE_MARKER,
        NO_SMOKE_VERDICT_MARKER,
        _encode_xcheck_manifest,
        _resolve_cross_platform_precheck,
        environmental_smoke_legs,
        mute_smoke_legs,
    )
    from coord.state import record_test_verdict

    _seed_xcheck_work()
    _seed_xcheck_leg(leg_id="leg-macos", state="passed", reason="ok")
    manifest = _encode_xcheck_manifest([("leg-macos", "macos")])
    # Simulate a round dispatched while an earlier REAL Test-stage attempt
    # had already accrued a mute-leg and an environmental-death tally.
    prior_reason = (
        f"{manifest}\n{NO_SMOKE_VERDICT_MARKER}\n{ENVIRONMENTAL_SMOKE_MARKER}"
    )
    record_test_verdict(
        assignment_id="xcheck-work", test_state="running", test_reason=prior_reason,
    )
    completed = _xcheck_completed(test_reason=prior_reason)

    outcome = _resolve_cross_platform_precheck(completed, Board())

    assert outcome == "passed"
    assert mute_smoke_legs(completed.test_reason) == 1
    assert environmental_smoke_legs(completed.test_reason) == 1


def test_dispatch_cross_platform_precheck_never_clobbers_a_verdict_that_landed_mid_dispatch(
    repo: Repo, coord_db,
) -> None:
    """#4098 review (blocking): mirrors `_dispatch_smoke_single_leg`'s own
    #3343 guard — if another in-flight leg on this branch lands a terminal
    verdict WHILE this precheck round's own candidate walk is still in
    flight, the final "running" stamp must never clobber it back."""
    from coord.smoke import _dispatch_smoke_legs
    from coord.state import _record_dispatched_assignment_local, record_test_verdict

    cfg = Config(
        repos=[repo],
        machines=[
            _machine("winbox", "winbox.tail", caps=["win"], path="/w/api"),
            _machine("macbox", "macbox.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            cross_platform_checks={"api": {"macos": "cargo check --features macos"}},
        ),
    )
    completed = _completed(machine="winbox")
    completed.assignment_id = "xcheck-race-work"
    _record_dispatched_assignment_local(
        assignment=Assignment(
            assignment_id="xcheck-race-work", machine_name="winbox", repo_name="api",
            issue_number=completed.issue_number, issue_title=completed.issue_title,
            type="work", status="done", branch=completed.branch,
        ),
        repo_github="acme/api",
    )

    class _LandsATerminalVerdictMidDispatchClient(_MultiHostClient):
        def post(self, url, *, json, timeout) -> _FakeResp:  # noqa: ANN001
            # Simulate another in-flight leg on this branch recording a
            # real Test-stage "passed" verdict WHILE this precheck round's
            # own HTTP dispatch is still happening.
            record_test_verdict(
                assignment_id="xcheck-race-work", test_state="passed",
                test_reason="a sibling leg already passed",
            )
            return super().post(url, json=json, timeout=timeout)

    client = _LandsATerminalVerdictMidDispatchClient(
        assign={"macbox.tail": {"id": "macos-xcheck"}},
    )

    _dispatch_smoke_legs(
        completed, Board(), cfg, http_client=client,
        diff_lookup=lambda r, b: [],
    )

    # The already-landed "passed" verdict must survive untouched — never
    # clobbered back to "running" by this precheck round's manifest stamp.
    assert completed.test_state == "passed"
    from coord.state import load_assignment_test_state  # noqa: PLC0415

    assert load_assignment_test_state("xcheck-race-work") == "passed"


def test_dispatch_pending_smoke_proceeds_to_the_real_fanout_after_a_passed_precheck(
    repo: Repo, monkeypatch, coord_db,
) -> None:
    """End-to-end #4098 acceptance: once a precheck round has resolved
    "passed" (the row's verdict freshly cleared back to `None`), the VERY
    SAME `dispatch_pending_smoke` tick falls through into an ordinary Test-
    stage dispatch for the row — with `skip_cross_platform_precheck=True`,
    so it never re-triggers the same precheck round it just resolved."""
    from unittest.mock import patch as _patch

    from coord.smoke import _encode_xcheck_manifest
    from coord.state import _record_dispatched_assignment_local, record_test_verdict

    monkeypatch.setattr("coord.state.get_issue_test_mode", lambda *a, **k: None)

    cfg = Config(
        repos=[repo],
        machines=[_machine("winbox", "winbox.tail", caps=["win"], path="/w/api")],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            cross_platform_checks={"api": {"macos": "cargo check --features macos"}},
        ),
    )

    work = Assignment(
        assignment_id="xcheck-work-2", machine_name="winbox", repo_name="api",
        issue_number=78, issue_title="cross-platform fix 2", type="work",
        status="done", branch="issue-78-fix",
    )
    _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")
    _seed_xcheck_leg(
        leg_id="leg-macos-2", state="passed", reason="ok", parent_id="xcheck-work-2",
    )
    manifest = _encode_xcheck_manifest([("leg-macos-2", "macos")])
    record_test_verdict(
        assignment_id="xcheck-work-2", test_state="running", test_reason=manifest,
    )
    work.test_state = "running"
    work.test_reason = manifest

    board = Board(completed=[work])
    sentinel = object()
    with _patch(
        "coord.smoke._dispatch_smoke_legs", return_value=[sentinel],
    ) as mock_dispatch:
        result = dispatch_pending_smoke(board, cfg)

    assert result == [sentinel]
    mock_dispatch.assert_called_once()
    assert mock_dispatch.call_args.kwargs["skip_cross_platform_precheck"] is True
    # The row's verdict was cleared BEFORE the fall-through dispatch, not
    # left `running` — the whole point of #4098's "a pass proceeds to the
    # fan-out exactly as if no precheck had run".
    assert work.test_state is None


# ── #4130: load-aware Test admission (_load_probe_reason) ──────────────────


def test_load_probe_reason_none_when_max_load_per_core_unset() -> None:
    from coord.smoke import _load_probe_reason

    machine = _machine("desktop-a", "desktop-a.tail", caps=["gtk"])
    client = _FakeClient({}, health={"load": {"load1": 99.0, "cpu_count": 2}})
    assert _load_probe_reason(machine, None, http_client=client) is None
    # Not even probed — the check is off, no network call made at all.
    assert client.get_calls == []


def test_load_probe_reason_refuses_over_the_ceiling() -> None:
    from coord.smoke import _load_probe_reason

    machine = _machine("desktop-a", "desktop-a.tail", caps=["gtk"])
    client = _FakeClient({}, health={"load": {"load1": 20.0, "cpu_count": 4}})
    reason = _load_probe_reason(machine, 1.5, http_client=client)
    assert reason is not None
    assert "20.0" in reason or "20.00" in reason
    assert client.get_calls == ["http://desktop-a.tail:7433/health"]


def test_load_probe_reason_none_when_under_the_ceiling() -> None:
    from coord.smoke import _load_probe_reason

    machine = _machine("desktop-a", "desktop-a.tail", caps=["gtk"])
    client = _FakeClient({}, health={"load": {"load1": 2.0, "cpu_count": 4}})
    assert _load_probe_reason(machine, 1.5, http_client=client) is None


def test_load_probe_reason_fails_open_when_health_has_no_load_block() -> None:
    """An agent that predates #4130 publishes no `load` key at all — never
    refuse a candidate on a reading this function could not take."""
    from coord.smoke import _load_probe_reason

    machine = _machine("desktop-a", "desktop-a.tail", caps=["gtk"])
    client = _FakeClient({}, health={})
    assert _load_probe_reason(machine, 1.5, http_client=client) is None


def test_load_probe_reason_fails_open_when_load_is_unmeasurable() -> None:
    """`load: null` — a host whose own `os.getloadavg()` is unavailable
    (e.g. Windows) — must never refuse either."""
    from coord.smoke import _load_probe_reason

    machine = _machine("desktop-a", "desktop-a.tail", caps=["gtk"])
    client = _FakeClient({}, health={"load": None})
    assert _load_probe_reason(machine, 1.5, http_client=client) is None


def test_load_probe_reason_fails_open_on_connectivity_error() -> None:
    import httpx

    from coord.smoke import _load_probe_reason

    class _BoomClient:
        def get(self, url, *, timeout):
            raise httpx.ConnectError("nope")

    machine = _machine("desktop-a", "desktop-a.tail", caps=["gtk"])
    assert _load_probe_reason(machine, 1.5, http_client=_BoomClient()) is None


def test_walk_candidates_and_dispatch_skips_overloaded_machine_then_tries_next(
    gtk_and_server_config: Config,
) -> None:
    """#4130: an overloaded capability-matched candidate is skipped (never
    dispatched to) and the walk proceeds to the next one — "requeue, or
    pick another capable host", never a dispatch straight into the
    overload."""
    from coord.smoke import SmokeMachineChoice, _walk_candidates_and_dispatch

    overloaded = _machine("desktop-a", "desktop-a.tail", caps=["python", "gtk"])
    idle = _machine("desktop-b", "desktop-b.tail", caps=["python", "gtk"])
    candidates = [
        SmokeMachineChoice(machine=overloaded, is_worker=False, rationale="r1"),
        SmokeMachineChoice(machine=idle, is_worker=False, rationale="r2"),
    ]

    class _PerHostClient:
        def __init__(self) -> None:
            self.posts: list[str] = []

        def get(self, url, *, timeout):
            if "desktop-a" in url:
                return _FakeResp({"load": {"load1": 50.0, "cpu_count": 4}})
            return _FakeResp({"load": {"load1": 1.0, "cpu_count": 4}})

        def post(self, url, *, json, timeout):
            self.posts.append(url)
            return _FakeResp({"id": "assigned"})

    client = _PerHostClient()
    dispatched, attempts = _walk_candidates_and_dispatch(
        candidates,
        completed=_completed(),
        repo=Repo(name="api", github="acme/api", depends_on=[], default_branch="main"),
        required_caps=[],
        issue_title="t",
        build_briefing=lambda is_worker, native_unverified: "briefing",
        smoke_model_wire="sonnet",
        http_client=client,
        smoke_timeout_s=600,
        max_load_per_core=1.0,
    )

    assert dispatched is not None
    assert dispatched[0].machine.name == "desktop-b"
    assert client.posts == ["http://desktop-b.tail:7433/assign"]
    assert any("desktop-a" in a.machine_name and "load" in a.reason for a in attempts)
    # #4130 review: a load spike is a snapshot that clears on its own, not a
    # durable fault — the attempt must carry `transient=True` so a dead end
    # built entirely from load skips (see
    # test_dispatch_smoke_all_overloaded_candidates_leaves_row_redispatchable
    # below) is not mistaken for one that needs a manual `--reset`.
    assert all(a.transient for a in attempts)


def test_walk_candidates_and_dispatch_carries_worker_plugins_opt_in() -> None:
    """#4531: a repo's `worker_plugins: true` opt-in must reach the Test
    stage's own `/assign` payload too — an opted-in repo's LSP plugins are
    just as wanted on a Test leg as on a Work leg."""
    from coord.smoke import SmokeMachineChoice, _walk_candidates_and_dispatch

    machine = _machine("desktop-a", "desktop-a.tail", caps=["python"])
    candidates = [SmokeMachineChoice(machine=machine, is_worker=False, rationale="r1")]

    class _PostCapturingClient:
        def __init__(self) -> None:
            self.posted_json: dict | None = None

        def get(self, url, *, timeout):
            return _FakeResp({"load": {"load1": 0.1, "cpu_count": 4}})

        def post(self, url, *, json, timeout):
            self.posted_json = json
            return _FakeResp({"id": "assigned"})

    client = _PostCapturingClient()
    dispatched, _attempts = _walk_candidates_and_dispatch(
        candidates,
        completed=_completed(),
        repo=Repo(name="api", github="acme/api", worker_plugins=True),
        required_caps=[],
        issue_title="t",
        build_briefing=lambda is_worker, native_unverified: "briefing",
        smoke_model_wire="sonnet",
        http_client=client,
        smoke_timeout_s=600,
    )

    assert dispatched is not None
    assert client.posted_json is not None
    assert client.posted_json["worker_plugins"] is True


def test_walk_candidates_and_dispatch_omits_worker_plugins_by_default() -> None:
    """The opposite: a repo that never set `worker_plugins` sends no such
    key — relying on `AssignmentSpec.worker_plugins`'s own `False` default
    to suppress this Test leg's plugins, same as every other optional wire
    field's "don't 400 an older agent" discipline."""
    from coord.smoke import SmokeMachineChoice, _walk_candidates_and_dispatch

    machine = _machine("desktop-a", "desktop-a.tail", caps=["python"])
    candidates = [SmokeMachineChoice(machine=machine, is_worker=False, rationale="r1")]

    class _PostCapturingClient:
        def __init__(self) -> None:
            self.posted_json: dict | None = None

        def get(self, url, *, timeout):
            return _FakeResp({"load": {"load1": 0.1, "cpu_count": 4}})

        def post(self, url, *, json, timeout):
            self.posted_json = json
            return _FakeResp({"id": "assigned"})

    client = _PostCapturingClient()
    dispatched, _attempts = _walk_candidates_and_dispatch(
        candidates,
        completed=_completed(),
        repo=Repo(name="api", github="acme/api"),  # no worker_plugins
        required_caps=[],
        issue_title="t",
        build_briefing=lambda is_worker, native_unverified: "briefing",
        smoke_model_wire="sonnet",
        http_client=client,
        smoke_timeout_s=600,
    )

    assert dispatched is not None
    assert client.posted_json is not None
    assert "worker_plugins" not in client.posted_json


def test_dispatch_smoke_all_overloaded_candidates_leaves_row_redispatchable(
    three_gtk_config: Config, caplog,
) -> None:
    """#4130 review: every capability-matched candidate is merely over its
    load ceiling — the macmini-is-the-only-`macos`-host shape, where the
    sole candidate list is entirely load-skipped. That must stay re-
    dispatchable, exactly like a connectivity blip or a cordon, not wedge
    the row into `TEST_STATE_BLOCKED` demanding a manual `coord diagnose
    ... --stage test --reset` for something the next tick clears for free.
    """
    three_gtk_config.smoke_tests.max_load_per_core = 1.0

    def _overloaded_gtk_health() -> dict:
        probe = _gtk_probe(found=True)
        probe["load"] = {"load1": 50.0, "cpu_count": 4}
        return probe

    completed = _completed(machine="server")
    client = _MultiHostClient(
        health={f"desktop-{s}.tail": _overloaded_gtk_health() for s in "abc"},
    )
    with caplog.at_level("WARNING", logger="coord.smoke"):
        result = dispatch_smoke(
            completed, Board(), three_gtk_config,
            http_client=client, diff_lookup=lambda r, b: _GTK_DIFF,
        )
    assert result is None
    # Still eligible next tick — never poisoned into a durable block.
    assert completed.test_state is None
    # Never actually dispatched into any of the overloaded candidates.
    assert client.calls == []
    summaries = [
        r for r in caplog.records if "cannot be routed" in r.getMessage()
    ]
    assert summaries, "expected the unroutable dead end to be logged once"
    assert "re-dispatchable" in summaries[0].getMessage()
