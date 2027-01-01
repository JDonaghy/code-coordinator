"""Tests for coord/drive.py — the `coord drive` state machine (#1392).

Every bug ``scripts/drive-issue.sh`` shipped was in decision logic, not in
subprocess orchestration:

- an ``advisory`` work row fell through to a bare ``sleep; continue`` — a silent
  240-minute spin (PR #1386)
- merge verification used ``merge-base --is-ancestor``, which is **always**
  wrong under ``coord merge --method rebase``
- unbounded merge retries until the deadline
- interactive work parked on a review that was never coming (#555)

In bash those were untestable. Here they are :func:`coord.drive.decide` /
:func:`coord.drive.preflight` calls, and this file is the "behaviour that must
survive the port" list from #1392, one test per item.

The other invariant under test is the CLI boundary: every board mutation must
go out as a ``coord`` subcommand argv, never a direct internal call. Calling
``record_test_verdict()`` instead of ``coord test --passed`` silently
reintroduces #1384 (the CLI mirrors ``test_state`` → the legacy ``smoke_test``
field; the function alone does not), which makes ``coord fix`` refuse to
dispatch. So the assertions below are on ``action.command``.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coord.config import (
    Config,
    PipelineConfig,
    ProviderDef,
    ProvidersConfig,
    UsageGateConfig,
)
from coord.drive import (
    EXIT_DEAD_END,
    EXIT_DEADLINE,
    EXIT_DISPATCH_REFUSED,
    EXIT_ESCALATED,
    EXIT_OK,
    EXIT_SELF_STALE,
    EXIT_TERMINAL_FAILURE,
    EXIT_USAGE,
    RUN,
    WAIT,
    Action,
    DriveCounters,
    DriveError,
    DriveOptions,
    Driver,
    EpicChecklistSnapshot,
    EpicChildStatus,
    FileLock,
    GitHubAcceptanceGateChecker,
    GitMergeVerifier,
    LockBusy,
    OracleDecision,
    _EPIC_DECOMPOSE_BATCH_SIZE,
    _UAT_FIXUP_DISPATCH_RETRY_LIMIT,
    _die,
    _epic_decompose_batch,
    _remote_matches_repo,
    coord_argv,
    decide,
    is_turn_ceiling_continuation,
    parse_continuation_marker,
    preflight,
    resolve_oracle_decision,
)
from coord.drive_state import IssueState
from coord.drive_queue import entry_key
from coord.entry_truth import EntryTruth
from coord.failure_class import environmental_backoff_secs
from coord.gates import GateDecision
from coord.models import (
    EPIC_DECOMPOSE_TYPE,
    NEEDS_DECOMPOSITION_MARKER,
    POLICY_REFUSAL_MARKER,
    PREMISE_REFUSAL_MARKER,
    Assignment,
    Board,
    Machine,
    Repo,
)
from coord.usage_limits import PlanLimits


REPO = "claude-coordinator"
ISSUE = 1392


def make_config() -> Config:
    return Config(
        repos=[Repo(name=REPO, github="john/claude-coordinator", test_command="pytest -q")],
        machines=[Machine(name="precision", host="precision", repos=[REPO])],
    )


def _config_with_triage_enabled() -> Config:
    """#4100: both switches `_triage_tier_enabled` reads armed for *REPO* —
    the fleet-wide `board_doctor.triage` (``True`` by default, same as
    `make_config()` already gets) and the per-repo opt-in (``False`` by
    default, so tests exercising the REAL classifier must opt in
    explicitly)."""
    cfg = make_config()
    cfg.repo(REPO).board_doctor.triage = True
    return cfg


def make_config_no_stall_overrides() -> Config:
    """#2649: ``make_config()`` with ``PipelineConfig.stall_thresholds``
    cleared. The generic re-nudge/monotonicity/fingerprint-clear tests below
    exercise the FLAT ``--stall`` mechanism in isolation using tiny
    fake-clock ``stall_mins`` values and ``board()``'s default
    ``type="work"`` — without this, the built-in ``work`` override
    (comfortably larger, by design, than anything those tests configure)
    would silently take over and the flat value they set would never
    govern anything."""
    cfg = make_config()
    cfg.pipeline.stall_thresholds = {}
    return cfg


def state(**kw) -> IssueState:
    base = dict(repo=REPO, issue=ISSUE, repo_github="john/claude-coordinator")
    base.update(kw)
    return IssueState(**base)


class FakeVerifier:
    """Stands in for git/gh so decision tests never touch the network."""

    def __init__(
        self,
        *,
        has_commits: bool | None = True,
        merged: bool = True,
        head_sha: str | None = "deadbeef" * 5,
        # #3246: the epic-decompose follow-up's fetched snapshot. `None`
        # (the default) is only ever OBSERVED for a non-`epic-decompose`
        # row — `_decide_epic_decompose_followup` short-circuits on
        # `work_type` before ever calling this, so every pre-#3246 test
        # (which never sets `work_type="epic-decompose"`) is unaffected.
        epic_snapshot: "EpicChecklistSnapshot | None" = None,
        # #3479: the #2704 unknown_head re-probe's own gate. `False` (the
        # default) is "no active backoff" — every pre-#3479 test never
        # touched this, so leaving it off preserves their assertions
        # byte-for-byte; the #3479 tests below override it explicitly.
        github_backoff: bool = False,
        # #3933: the live `EntryTruth` `GitMergeVerifier.entry_truth` would
        # return. `None` (the default) is "no live truth available" — every
        # pre-#3933 test never touched this, so `_decide_merge`'s truth-
        # driven override never fires and every existing assertion is
        # preserved byte-for-byte; the #3933 tests below pass a real
        # `EntryTruth` to exercise it.
        entry_truth: "EntryTruth | None" = None,
        # #4093: the triage bucket this fake returns from
        # `triage_test_failure`. `None` (the default) is "no verdict
        # available" — every pre-#4093 test never touched this, so
        # `_decide_test`'s retry-gate degrades to the unconditional
        # #3714 retry and every existing assertion is preserved
        # byte-for-byte; the #4093 tests below pass an explicit bucket.
        # Wrapped into a stub `TriageVerdict` by `triage_test_failure`
        # below — pass `triage_verdict` instead when a test needs to
        # control the diagnosis/confidence/`via`/repro-capability/
        # proposed-scope fields #4095 added call sites for.
        triage_bucket: str | None = None,
        # #4095: the full verdict this fake returns from
        # `triage_test_failure`, overriding `triage_bucket` above when
        # given. `None` (the default) falls back to `triage_bucket`'s
        # stub-wrapping behaviour, so every pre-#4095 test that only sets
        # `triage_bucket` is unaffected.
        triage_verdict: "TriageVerdict | None" = None,
        # #4114: what `GitMergeVerifier.has_scoped_review_candidate` would
        # find — `False` (the default) is "no live scoped-review candidate
        # found", which preserves every pre-#4114 test's escalate assertion
        # byte-for-byte; the #4114 tests below pass `True` to exercise the
        # re-review dispatch.
        scoped_review_candidate: bool = False,
    ) -> None:
        self._has_commits = has_commits
        self._merged = merged
        self._head_sha = head_sha
        self._epic_snapshot = epic_snapshot
        self._github_backoff = github_backoff
        self._entry_truth = entry_truth
        self._triage_bucket = triage_bucket
        self._triage_verdict = triage_verdict
        self._scoped_review_candidate = scoped_review_candidate
        self.commits_calls = 0
        self.merged_calls = 0
        self.head_sha_calls = 0
        self.epic_snapshot_calls = 0
        self.github_backoff_calls = 0
        self.entry_truth_calls = 0
        self.triage_test_failure_calls = 0
        self.scoped_review_candidate_calls = 0
        self.config = None
        self.set_config_calls = 0

    def branch_has_commits(self, s: IssueState) -> bool | None:
        self.commits_calls += 1
        return self._has_commits

    def verify_merged(self, s: IssueState) -> bool:
        self.merged_calls += 1
        return self._merged

    def branch_head_sha(self, s: IssueState) -> str | None:
        self.head_sha_calls += 1
        return self._head_sha

    def epic_checklist_snapshot(self, s: IssueState) -> "EpicChecklistSnapshot | None":
        self.epic_snapshot_calls += 1
        return self._epic_snapshot

    def github_backoff_active(self) -> bool:
        self.github_backoff_calls += 1
        return self._github_backoff

    def entry_truth(self, s: IssueState) -> "EntryTruth | None":
        self.entry_truth_calls += 1
        return self._entry_truth

    def set_config(self, config) -> None:
        self.set_config_calls += 1
        self.config = config

    def triage_test_failure(self, s: IssueState) -> "TriageVerdict | None":
        self.triage_test_failure_calls += 1
        if self._triage_verdict is not None:
            return self._triage_verdict
        if self._triage_bucket is None:
            return None
        from coord.failure_triage import ProposedScope, TriageVerdict

        return TriageVerdict(
            bucket=self._triage_bucket,
            diagnosis=f"stub diagnosis for bucket={self._triage_bucket}",
            repro_capability=None,
            proposed_scope=ProposedScope(),
            confidence=0.9,
            via="stub",
        )

    def has_scoped_review_candidate(self, s: IssueState) -> bool:
        self.scoped_review_candidate_calls += 1
        return self._scoped_review_candidate


def step(s: IssueState, opts: DriveOptions | None = None, **kw) -> Action:
    """One decide() call with sensible defaults."""
    verifier = kw.pop("verifier", None) or FakeVerifier()
    counters = kw.pop("counters", None) or DriveCounters()
    # A default gate_checker whose resolve_for_path() is a no-op (None, "no
    # --for-path needed") — every pre-#1453-review test drives an unrouted
    # (or no) acceptance config, so this preserves their assertions
    # byte-for-byte; oracle tests that care override it explicitly.
    gate_checker = kw.pop("gate_checker", None) or FakeGateChecker()
    return decide(
        s,
        opts or DriveOptions(machine="precision"),
        counters,
        verifier,
        machine=kw.pop("machine", "precision"),
        oracle=kw.pop("oracle", None),
        gate_checker=gate_checker,
        # #2304: absent by default, matching every pre-#2304 `decide()` call
        # site byte-for-byte — the dead-end reread tests below pass their own.
        reread_state=kw.pop("reread_state", None),
    )


# ═══════════════════════════════════════════════════════════════════════════
# preflight
# ═══════════════════════════════════════════════════════════════════════════


def test_preflight_resolves_the_least_loaded_machine_when_none_given():
    pre = preflight(state(picked_machine="dellserver"), DriveOptions())
    assert pre.machine == "dellserver"


def test_preflight_prefers_an_explicit_machine():
    pre = preflight(
        state(picked_machine="dellserver"), DriveOptions(machine="precision")
    )
    assert pre.machine == "precision"


def test_preflight_refuses_when_no_machine_hosts_the_repo():
    with pytest.raises(DriveError) as exc:
        preflight(state(), DriveOptions())
    assert "no unpaused machine hosts" in str(exc.value)
    assert exc.value.exit_code == EXIT_USAGE


def test_preflight_refuses_distinctly_when_hosts_exist_but_none_are_capable():
    """#1906: a fleet that DOES host the repo but has no machine advertising
    the resolved provider must not collapse into the generic 'no unpaused
    machine hosts' message — the two are different problems (add a machine
    vs. add a capability) with different fixes."""
    with pytest.raises(DriveError) as exc:
        preflight(
            state(picked_machine_no_capable=True, picked_machine_provider="opencode"),
            DriveOptions(),
        )
    message = str(exc.value)
    assert "no unpaused machine advertises" in message
    assert "opencode" in message
    assert "no unpaused machine hosts" not in message
    assert exc.value.exit_code == EXIT_USAGE


def test_preflight_explicit_machine_wins_even_when_selection_found_no_capable_host():
    """Explicit beats inferred (#1906 design point): an operator naming a
    machine is never silently re-routed or refused by THIS gate — #1711's
    dispatch-time guard is the one that gets to refuse an explicit but
    incapable machine, not the picker."""
    pre = preflight(
        state(picked_machine_no_capable=True, picked_machine_provider="opencode"),
        DriveOptions(machine="precision"),
    )
    assert pre.machine == "precision"


def test_preflight_warns_when_the_auto_loop_is_off():
    pre = preflight(state(picked_machine="m", auto_loop=False), DriveOptions())
    assert any("auto_loop is OFF" in w for w in pre.warnings)


# ── #555: interactive work is refused at PREFLIGHT, not at the review gate ──


def test_interactive_work_is_refused_at_preflight_not_after_the_test_suite():
    """#555 + the #1357 drive: a run must not burn ~6min of tests then park.

    `dispatch_pending_reviews` carries `provider_name != "claude-pty"`, so for
    interactive work the review is not late — it is never coming.
    """
    s = state(
        picked_machine="m",
        work_aid="w1",
        work_provider="claude-pty",
        work_status="done",
        work_branch="b",
    )
    with pytest.raises(DriveError) as exc:
        preflight(s, DriveOptions())
    assert "INTERACTIVELY" in str(exc.value)
    assert "--force-review" in str(exc.value)
    assert exc.value.exit_code == EXIT_USAGE


def test_force_review_turns_the_preflight_refusal_into_a_warning():
    s = state(
        picked_machine="m",
        work_aid="w1",
        work_provider="claude-pty",
        work_status="done",
    )
    pre = preflight(s, DriveOptions(force_review=True))
    assert any("--force-review set" in w for w in pre.warnings)


def test_preflight_allows_interactive_work_that_already_has_a_review():
    s = state(
        picked_machine="m",
        work_aid="w1",
        work_provider="claude-pty",
        review_aid="r1",
    )
    assert preflight(s, DriveOptions()).machine == "m"


def test_preflight_allows_headless_work():
    s = state(picked_machine="m", work_aid="w1", work_provider="claude-code")
    assert preflight(s, DriveOptions()).machine == "m"


# ── #1466: the Max-plan 5h/weekly usage gate ────────────────────────────────
#
# preflight() stays pure — it never probes itself. A black-box test drives
# it with a stubbed PlanLimits exactly like MergeVerifier/AcceptanceGate-
# Checker are stubbed elsewhere in this file.


def _config_with_gate(**gate_kw) -> Config:
    cfg = make_config()
    cfg.usage_gate = UsageGateConfig(**gate_kw)
    return cfg


def test_preflight_with_no_config_skips_the_gate_entirely():
    """Every pre-#1466 call site (and most of this file's own tests) passes
    no config at all — must behave exactly as before, gate or no gate."""
    pre = preflight(
        state(picked_machine="m"), DriveOptions(),
        usage_limits=PlanLimits(status="ok", session_pct=99.0, week_pct=99.0),
    )
    assert pre.machine == "m"
    assert pre.warnings == ()


def test_preflight_gate_disabled_mode_ignores_a_maxed_out_probe():
    cfg = _config_with_gate(mode="disabled", session_threshold_pct=1.0)
    pre = preflight(
        state(picked_machine="m"), DriveOptions(), cfg,
        usage_limits=PlanLimits(status="ok", session_pct=99.0),
    )
    assert pre.warnings == ()


def test_preflight_gate_below_threshold_proceeds_with_no_warning():
    cfg = _config_with_gate(mode="warn", session_threshold_pct=85.0, week_threshold_pct=90.0)
    pre = preflight(
        state(picked_machine="m"), DriveOptions(), cfg,
        usage_limits=PlanLimits(status="ok", session_pct=10.0, week_pct=10.0),
    )
    assert pre.warnings == ()


def test_preflight_gate_above_threshold_warns_by_default_and_still_proceeds():
    cfg = _config_with_gate(mode="warn", session_threshold_pct=85.0)
    pre = preflight(
        state(picked_machine="m"), DriveOptions(), cfg,
        usage_limits=PlanLimits(status="ok", session_pct=90.0, session_resets_at="8pm (UTC)"),
    )
    assert pre.machine == "m"
    assert any("90" in w and "8pm (UTC)" in w for w in pre.warnings)


def test_preflight_gate_block_mode_refuses_above_threshold():
    cfg = _config_with_gate(mode="block", week_threshold_pct=90.0)
    with pytest.raises(DriveError) as exc:
        preflight(
            state(picked_machine="m"), DriveOptions(), cfg,
            usage_limits=PlanLimits(status="ok", week_pct=95.0, week_resets_at="Aug 1"),
        )
    assert "week" in str(exc.value)
    assert "Aug 1" in str(exc.value)
    assert exc.value.exit_code == EXIT_USAGE


def test_preflight_gate_unavailable_probe_proceeds_even_in_block_mode():
    """A probe we can't trust must never block (or warn) a dispatch — see
    coord.usage_limits.evaluate_usage_gate's docstring."""
    cfg = _config_with_gate(mode="block", session_threshold_pct=1.0, week_threshold_pct=1.0)
    pre = preflight(
        state(picked_machine="m"), DriveOptions(), cfg,
        usage_limits=PlanLimits(status="unknown", error="claude -p /usage timed out"),
    )
    assert pre.machine == "m"
    assert pre.warnings == ()


def test_preflight_gate_no_usage_limits_passed_is_treated_as_unavailable():
    """config given but usage_limits omitted (e.g. a caller that skipped the
    probe) — never fabricate an "ok" reading."""
    cfg = _config_with_gate(mode="block", session_threshold_pct=1.0)
    pre = preflight(state(picked_machine="m"), DriveOptions(), cfg)
    assert pre.machine == "m"
    assert pre.warnings == ()


# ── Driver._loop wiring: the probe is consulted end-to-end ──────────────────


def test_driver_loop_surfaces_a_usage_gate_warning(driver_factory, capsys):
    cfg = _config_with_gate(mode="warn", session_threshold_pct=50.0)
    driver = driver_factory(
        [board(status="merged")],
        config=cfg,
        usage_prober=lambda: PlanLimits(status="ok", session_pct=95.0, session_resets_at="8pm"),
    )
    assert driver.run() == EXIT_OK
    assert "Max-plan usage near limit" in capsys.readouterr().err


def test_driver_loop_block_mode_refuses_before_dispatching(driver_factory, capsys):
    cfg = _config_with_gate(mode="block", session_threshold_pct=50.0)
    driver = driver_factory(
        [board(status="merged")],
        config=cfg,
        usage_prober=lambda: PlanLimits(status="ok", session_pct=95.0),
    )
    # DriveError propagates out of run() unhandled (the CLI boundary in
    # coord/commands/drive.py converts it to an exit code) — same contract
    # every other preflight refusal in this file already uses.
    with pytest.raises(DriveError) as exc:
        driver.run()
    assert "Max-plan usage near limit" in str(exc.value)
    assert exc.value.exit_code == EXIT_USAGE
    assert not driver.recorded  # never got as far as running a `coord` subcommand


def test_driver_loop_disabled_gate_never_calls_the_prober(driver_factory):
    cfg = _config_with_gate(mode="disabled")
    calls = []

    def prober():
        calls.append(1)
        return PlanLimits(status="ok", session_pct=99.0)

    driver = driver_factory([board(status="merged")], config=cfg, usage_prober=prober)
    assert driver.run() == EXIT_OK
    assert calls == []


# ── #1654: the poll loop re-reads coordinator.yml every tick ───────────────


def test_driver_loop_picks_up_a_mid_run_usage_gate_change_on_the_next_poll(
    driver_factory, capsys,
):
    """A `usage_gate.mode` edit made WHILE a drive is already polling must
    reach the very next dispatch decision, not just the next `coord drive`
    invocation (#1654's motivating #1653 scenario). Scripts a config_loader
    that hands back the construction-time (`warn`) config on the first
    reload and a `block`-mode config on every reload after — exactly like
    an operator editing coordinator.yml between two polls."""
    cfg_warn = _config_with_gate(mode="warn", session_threshold_pct=50.0)
    cfg_block = _config_with_gate(mode="block", session_threshold_pct=50.0)
    reloads = [cfg_warn, cfg_block]
    calls = {"n": 0}

    def loader(_path):
        idx = min(calls["n"], len(reloads) - 1)
        calls["n"] += 1
        return reloads[idx]

    driver = driver_factory(
        [{"assignments": []}],
        opts=DriveOptions(machine="precision", poll=1.0, deadline_mins=10.0),
        config=cfg_warn,
        usage_prober=lambda: PlanLimits(status="ok", session_pct=95.0),
        config_loader=loader,
    )
    with pytest.raises(DriveError) as exc:
        driver.run()
    assert exc.value.exit_code == EXIT_USAGE
    assert "block" in str(exc.value)
    # Exactly one `coord assign` reached the subprocess boundary — the FIRST
    # poll's reload still saw `warn` (construction-time config, unchanged),
    # so it dispatched; the SECOND poll's reload already saw `block`, so the
    # usage gate refused before a second `coord assign` was ever spawned.
    assert len(driver.recorded) == 1
    captured = capsys.readouterr()
    # The reload's own narration is informational (`self.log`, not
    # `self.warn`) — it goes to stdout, distinct from the usage gate's own
    # warn-level lines on stderr asserted above via `exc.value`.
    assert "usage_gate changed" in captured.out
    assert "'warn' -> 'block'" in captured.out


def test_driver_loop_survives_a_mid_run_config_parse_failure(driver_factory, capsys):
    """A coordinator.yml an operator is mid-editing (truncated write, a
    YAML typo) must never kill an otherwise-healthy drive: the last-good
    config stays in force, the drive keeps running to its deadline, and the
    warning is printed exactly once for the whole broken window — not once
    per poll."""
    cfg = make_config()

    def broken_loader(_path):
        raise ValueError("while parsing a block mapping")

    driver = driver_factory(
        [board(status="running")],
        opts=DriveOptions(machine="precision", poll=1.0, deadline_mins=2.5 / 60.0),
        config=cfg,
        config_loader=broken_loader,
    )
    assert driver.run() == EXIT_DEADLINE
    assert driver.config is cfg  # last-good snapshot, never replaced
    err = capsys.readouterr().err
    assert err.count("coordinator.yml reload failed") == 1


def test_driver_loop_config_reload_never_mutates_opts(driver_factory):
    """`self.opts` is this invocation's own identity (the CLI flags) — a
    config reload must never touch it, even across several successful
    reloads that DO change `self.config`."""
    cfg_a = _config_with_gate(mode="warn", session_threshold_pct=50.0)
    cfg_b = _config_with_gate(mode="disabled")
    reloads = [cfg_a, cfg_b, cfg_a, cfg_b]
    calls = {"n": 0}

    def loader(_path):
        idx = min(calls["n"], len(reloads) - 1)
        calls["n"] += 1
        return reloads[idx]

    opts = DriveOptions(machine="precision", poll=1.0, deadline_mins=3.5 / 60.0)
    driver = driver_factory(
        [board(status="running")], opts=opts, config=cfg_a, config_loader=loader,
    )
    assert driver.run() == EXIT_DEADLINE
    assert driver.opts is opts
    assert driver.opts.machine == "precision"
    assert driver.opts.poll == 1.0
    # The reload really did run (and really did change self.config) —
    # otherwise this test would trivially pass by never exercising reload.
    assert calls["n"] >= 2


# ═══════════════════════════════════════════════════════════════════════════
# no work yet: plan / dispatch
# ═══════════════════════════════════════════════════════════════════════════


def test_no_work_row_dispatches_work_through_the_cli():
    action = step(state())
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


def test_dispatch_work_passes_model_and_briefing_file():
    opts = DriveOptions(machine="precision", model="opus", briefing_file="/tmp/b.md")
    action = step(state(), opts)
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
        "--model", "opus",
        "--briefing-file", "/tmp/b.md",
    )


def test_epic_labelled_issue_dispatches_with_epic_decompose_type():
    """#3132: `state.issue_labels` carrying 'epic' must make the WORK stage
    dispatch `--type epic-decompose` instead of the ordinary type="work"
    default — otherwise `coord drive-queue add <repo> <epic>` still hits
    the #1314 guard exactly as before this issue, since decide() is what
    actually builds the `coord assign` argv the tick launches."""
    action = step(state(issue_labels=("epic",)))
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
        "--type", "epic-decompose",
    )


def test_non_epic_labels_dispatch_plain_work():
    action = step(state(issue_labels=("bug", "priority:high")))
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


def test_plan_flag_dispatches_a_plan_only_assignment_first():
    action = step(state(), DriveOptions(machine="precision", do_plan=True))
    assert action.command == (
        "assign", "--plan-only", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


def test_a_done_plan_is_auto_approved():
    action = step(
        state(plan_aid="p1", plan_status="done"),
        DriveOptions(machine="precision", do_plan=True),
    )
    assert action.command == ("approve-plan", "p1")


def test_a_failed_plan_is_terminal():
    action = step(
        state(plan_aid="p1", plan_status="failed"),
        DriveOptions(machine="precision", do_plan=True),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "plan assignment p1 failed" in action.message


def test_a_running_plan_just_waits():
    action = step(
        state(plan_aid="p1", plan_status="running"),
        DriveOptions(machine="precision", do_plan=True),
    )
    assert action.kind == WAIT


def test_anything_active_just_waits():
    action = step(state(active_count=1, active_types=("smoke",)))
    assert action.kind == WAIT


# ═══════════════════════════════════════════════════════════════════════════
# #1453: the oracle-loop JIT slice gate
# ═══════════════════════════════════════════════════════════════════════════


def make_config_with_acceptance_driver() -> Config:
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig

    return Config(
        repos=[Repo(name=REPO, github="john/claude-coordinator", test_command="pytest -q")],
        machines=[Machine(name="precision", host="precision", repos=[REPO])],
        acceptance=AcceptanceConfig(
            drivers={REPO: AcceptanceDriverConfig(kind="cli-pytest", run="pytest")}
        ),
    )


class FakeGateChecker:
    def __init__(
        self,
        *,
        exists: bool = True,
        for_path: str | None = None,
        for_path_error: Exception | None = None,
        exempt: bool = False,
        landed: bool = False,
    ) -> None:
        self._exists = exists
        self._for_path = for_path
        self._for_path_error = for_path_error
        self._exempt = exempt
        self._landed = landed
        self.calls: list[tuple[str, int]] = []
        self.for_path_calls: list[tuple[str, int]] = []
        self.exempt_calls: list[tuple[str, int, int, tuple[str, ...]]] = []
        self.landed_calls: list[tuple[str, int, int]] = []

    def contract_exists(self, repo_name: str, milestone_number: int) -> bool:
        self.calls.append((repo_name, milestone_number))
        return self._exists

    def resolve_for_path(self, repo_name: str, milestone_number: int) -> str | None:
        self.for_path_calls.append((repo_name, milestone_number))
        if self._for_path_error is not None:
            raise self._for_path_error
        return self._for_path

    def is_issue_exempt(
        self,
        repo_name: str,
        milestone_number: int,
        issue_number: int,
        issue_labels: tuple[str, ...],
    ) -> bool:
        self.exempt_calls.append((repo_name, milestone_number, issue_number, issue_labels))
        return self._exempt

    def has_authored_slice(
        self, repo_name: str, milestone_number: int, issue_number: int,
    ) -> bool:
        self.landed_calls.append((repo_name, milestone_number, issue_number))
        return self._landed


def oracle_state(**kw) -> IssueState:
    base = dict(milestone_number=38, milestone_tracking_issue=1120)
    base.update(kw)
    return state(**base)


# ── resolve_oracle_decision ──────────────────────────────────────────────────


def test_resolve_oracle_decision_is_inactive_without_no_acceptance_flag_by_default():
    """No acceptance driver configured at all -> normal drive, no GitHub call."""
    checker = FakeGateChecker()
    decision = resolve_oracle_decision(
        oracle_state(), DriveOptions(), make_config(), checker
    )
    assert decision.active is False
    assert "no acceptance.drivers entry" in decision.reason
    assert checker.calls == []


def test_resolve_oracle_decision_respects_no_acceptance_opt_out():
    checker = FakeGateChecker()
    decision = resolve_oracle_decision(
        oracle_state(),
        DriveOptions(no_acceptance=True),
        make_config_with_acceptance_driver(),
        checker,
    )
    assert decision.active is False
    assert "--no-acceptance" in decision.reason
    assert checker.calls == []


def test_resolve_oracle_decision_is_inactive_with_no_milestone():
    decision = resolve_oracle_decision(
        oracle_state(milestone_number=None),
        DriveOptions(),
        make_config_with_acceptance_driver(),
        FakeGateChecker(),
    )
    assert decision.active is False
    assert "no GitHub milestone" in decision.reason


def test_resolve_oracle_decision_is_inactive_with_no_tracking_issue():
    decision = resolve_oracle_decision(
        oracle_state(milestone_tracking_issue=None),
        DriveOptions(),
        make_config_with_acceptance_driver(),
        FakeGateChecker(),
    )
    assert decision.active is False
    assert "tracked milestone work order" in decision.reason


def test_resolve_oracle_decision_is_inactive_when_the_contract_is_not_merged_yet():
    checker = FakeGateChecker(exists=False)
    decision = resolve_oracle_decision(
        oracle_state(), DriveOptions(), make_config_with_acceptance_driver(), checker
    )
    assert decision.active is False
    assert "ms-38/contract.md" in decision.reason
    assert checker.calls == [(REPO, 38)]


def test_resolve_oracle_decision_is_active_when_everything_lines_up():
    checker = FakeGateChecker(exists=True)
    decision = resolve_oracle_decision(
        oracle_state(), DriveOptions(), make_config_with_acceptance_driver(), checker
    )
    assert decision.active is True
    assert decision.tracking_issue == 1120
    assert "ms-38" in decision.reason


def test_resolve_oracle_decision_is_inactive_for_an_exempt_issue():
    """#2171: an issue in `manifest.exempt` (or labelled `oracle:exempt`)
    has no sealed slice for a `type="test-author"` session to write — the
    same #1138 hard gate (`issue_oracle_ready`) would never block its Work
    dispatch on one either. `resolve_oracle_decision` must say so with
    `active=False` (not merely flag `issue_exempt=True` on an otherwise
    active decision) so `_dispatch_work_stage` dispatches Work directly
    instead of dead-ending on a test-author with nothing to author."""
    checker = FakeGateChecker(exists=True, exempt=True)
    decision = resolve_oracle_decision(
        oracle_state(issue_labels=("bug",)),
        DriveOptions(),
        make_config_with_acceptance_driver(),
        checker,
    )
    assert decision.active is False
    assert decision.issue_exempt is True
    assert "exempt" in decision.reason
    assert "ms-38" in decision.reason
    assert checker.exempt_calls == [(REPO, 38, ISSUE, ("bug",))]


def test_resolve_oracle_decision_issue_exempt_defaults_false_when_not_exempt():
    checker = FakeGateChecker(exists=True, exempt=False)
    decision = resolve_oracle_decision(
        oracle_state(), DriveOptions(), make_config_with_acceptance_driver(), checker
    )
    assert decision.active is True
    assert decision.issue_exempt is False


def test_resolve_oracle_decision_never_resolves_exempt_when_inactive():
    """No point paying the fetch when the trust gate wouldn't consult it
    anyway — every inactive branch returns before `is_issue_exempt` runs."""
    checker = FakeGateChecker(exists=False)
    decision = resolve_oracle_decision(
        oracle_state(), DriveOptions(), make_config_with_acceptance_driver(), checker
    )
    assert decision.active is False
    assert decision.issue_exempt is False
    assert checker.exempt_calls == []


def test_the_default_gate_checker_is_issue_exempt_reuses_the_1138_hard_gate():
    """#2199: must not re-derive `manifest.exempt`/`oracle:exempt` — reuse
    `coord.milestone_dispatch.issue_oracle_ready` (the #1138 hard gate)
    exactly, so the JIT-authoring gate and the trust gate can never
    disagree about which issues the oracle loop covers."""
    import inspect

    src = inspect.getsource(GitHubAcceptanceGateChecker.is_issue_exempt)
    assert "issue_oracle_ready" in src


def test_the_default_gate_checker_has_authored_slice_reuses_the_1138_hard_gate():
    """#2061: "has the slice landed?" must be answered from the SAME
    manifest-vs-default-branch read the #1138 hard gate performs
    (`issue_oracle_ready`'s `has_slice`), not a fresh re-derivation that
    could drift from it."""
    import inspect

    src = inspect.getsource(GitHubAcceptanceGateChecker.has_authored_slice)
    assert "issue_oracle_ready" in src


def test_the_default_gate_checker_reuses_gate_a_status_not_a_reimplementation():
    """#1453: must not drift from tui's gate_a_contract_exists_for /
    coord.milestone_dispatch.gate_a_status — both keyed on
    coord.acceptance.gate_a_contract_path.
    """
    import inspect

    src = inspect.getsource(GitHubAcceptanceGateChecker.contract_exists)
    assert "gate_a_status" in src


def test_the_default_gate_checker_delegates_for_path_to_the_shared_helper():
    """#1453 review finding 1: GitHubAcceptanceGateChecker.resolve_for_path
    must call coord.acceptance.resolve_for_path (the ONE shared derivation)
    rather than re-deriving --for-path itself."""
    import inspect

    src = inspect.getsource(GitHubAcceptanceGateChecker.resolve_for_path)
    assert "resolve_for_path(" in src


def test_the_default_gate_checker_resolve_for_path_is_wired_end_to_end(monkeypatch):
    """Exercises the real resolve_for_path() call through the checker with a
    stubbed mock-lister, rather than trusting the source-scan above alone."""
    calls = []

    def fake_list_repo_dir(repo: str, path: str, branch: str = "develop") -> list[str]:
        calls.append((repo, path, branch))
        return ["plans-base.screen"]

    monkeypatch.setattr("coord.github_ops.list_repo_dir", fake_list_repo_dir)

    from coord.config import AcceptanceConfig, AcceptanceDriverConfig

    cfg = Config(
        repos=[Repo(name=REPO, github="john/claude-coordinator")],
        machines=[],
        acceptance=AcceptanceConfig(
            drivers={
                REPO: AcceptanceDriverConfig(routes=[
                    AcceptanceDriverConfig(match="coord/**", kind="cli-pytest", run="pytest"),
                    AcceptanceDriverConfig(match="tui/**", kind="tui-tuidriver", run="cargo test"),
                ])
            }
        ),
    )
    checker = GitHubAcceptanceGateChecker(config=cfg)
    assert checker.resolve_for_path(REPO, 38) == "tui/**"
    assert calls == [
        ("john/claude-coordinator", "tests/acceptance/ms-38/mocks", "main"),
    ]


def test_the_default_gate_checker_resolve_for_path_returns_none_for_unknown_repo():
    checker = GitHubAcceptanceGateChecker(config=make_config())
    assert checker.resolve_for_path("no-such-repo", 38) is None


def test_gate_a_contract_path_agrees_across_python_dispatch_and_drive():
    """#1453's acceptance bar: "the gate matches the TUI's and Python's,
    with a test asserting the implementations agree."

    Three independent call sites decide whether a milestone's Gate-A
    contract exists:

    - coord-tui's ``src/app/pipeline.rs::gate_a_contract_exists_for`` — a
      local-fs check for the interactive JIT-author menu item (#1060).
    - ``coord.milestone_dispatch.gate_a_status`` — the #930 milestone-
      dispatch gate (GitHub-fetch based); also what #1453's
      ``GitHubAcceptanceGateChecker`` reuses (previous test).
    - ``coord.drive.resolve_oracle_decision`` (#1453, this issue) — the
      unattended driver's pre-work JIT-author gate.

    All three MUST derive the path from the ``tests/acceptance/ms-NN/
    contract.md`` convention — ``coord.acceptance.gate_a_contract_path`` on
    the Python side — rather than re-deriving their own. A drifted format is
    silent: the driver would wait forever for a contract that actually
    exists at a slightly different path.

    #2899 DROPPED THE RUST THIRD OF THIS TEST. It read
    ``tui/src/app/pipeline.rs`` as source text and regex-extracted its
    ``.join()`` segments; that file is not in this checkout any more, so the
    assertion is not weakened here — it is structurally impossible here. A
    single-checkout test cannot pin two repos. Re-establishing it is a
    CROSS-REPO drift net, which #2894 files as its own story precisely so a
    red there does not block this move; the natural home is coord-tui's CI,
    which already installs ``code-coordinator`` from PyPI for the
    ``generated.rs`` gate and can therefore import
    ``coord.acceptance.gate_a_contract_path`` and compare against its own
    ``pipeline.rs`` — the same direction the codegen and board-fixture gates
    now run.

    What survives here is the Python pair, which is what this checkout owns.

    #2896: ``gate_a_status``/``resolve_oracle_decision`` no longer call
    ``gate_a_contract_path`` directly — they go through
    ``coord.acceptance.gate_a_contract_candidates`` instead, since a bare
    milestone number can now resolve to more than one candidate path (the
    shared repo-root tree, or an entrypoint-linked driver's own relocated
    sibling dir). ``gate_a_contract_candidates`` is itself built on
    ``gate_a_contract_path`` (single source of truth preserved, just one
    layer removed), and for a repo with no entrypoint-linked driver — the
    Rust TUI side's own ``coordinator.yml`` shape isn't exercised here — it
    always resolves to exactly the same single legacy path, so the drift
    check below still holds by construction.

    #2785 review: ``gate_a_status`` is now a thin ``str | None`` wrapper
    around ``gate_a_probe`` (added so a caller can tell a confirmed-absent
    contract apart from an inconclusive/transient read — see
    ``GateAResult``'s docstring) — the actual existence check, and thus the
    ``gate_a_contract_candidates`` call, now lives in ``gate_a_probe``.
    Checking ``gate_a_status`` against the wrapper's own trivial source
    would trivially fail; the invariant this test actually cares about
    (single source of truth for the candidate paths) still holds, just one
    function over.
    """
    from coord.acceptance import gate_a_contract_path

    path = gate_a_contract_path(42)
    assert path == "tests/acceptance/ms-42/contract.md"

    # Python: coord.milestone_dispatch.gate_a_probe (gate_a_status's real
    # implementation, #2785) must go through gate_a_contract_candidates
    # (#2896) — itself built on gate_a_contract_path — not a private
    # re-derivation.
    import inspect

    from coord import milestone_dispatch

    assert "gate_a_contract_candidates(" in inspect.getsource(
        milestone_dispatch.gate_a_probe
    )

    # coord.drive: resolve_oracle_decision must do the same.
    from coord import drive

    assert "gate_a_contract_candidates(" in inspect.getsource(
        drive.resolve_oracle_decision
    )

    # And gate_a_contract_candidates itself must be built on
    # gate_a_contract_path, not a second re-derivation of the convention.
    from coord.acceptance import gate_a_contract_candidates

    assert "gate_a_contract_path(" in inspect.getsource(gate_a_contract_candidates)


# ── decide()/_dispatch_work_stage with an active oracle decision ────────────


def test_oracle_inactive_dispatches_work_directly_as_before():
    """oracle=None (the default) is byte-for-byte the pre-#1453 behaviour."""
    action = step(state())
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


def test_oracle_exempt_issue_dispatches_work_directly_no_test_author():
    """#2171: `resolve_oracle_decision` returns `active=False` for an exempt
    issue (see the regression test above), so `_dispatch_work_stage` must
    skip the JIT-authoring branch entirely and dispatch Work straight away
    — never a `coord acceptance author ...` for an issue with nothing to
    author."""
    oracle = OracleDecision(
        False,
        "#1392 is exempt in ms-38's manifest — normal drive",
        issue_exempt=True,
    )
    action = step(state(), oracle=oracle)
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


def test_dispatch_work_stage_also_guards_on_issue_exempt_defensively():
    """Belt-and-suspenders (mirrors `_decide_acceptance_gate`'s own guard):
    even if something ever constructed an `active=True, issue_exempt=True`
    decision, the work-stage dispatch must still skip authoring rather than
    trust `active` alone."""
    oracle = OracleDecision(
        True, "ORACLE DRIVE", tracking_issue=1120, issue_exempt=True,
    )
    action = step(state(), oracle=oracle)
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


def test_oracle_active_authors_the_slice_before_dispatching_work():
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(state(), oracle=oracle)
    assert action.kind == RUN
    assert action.command == (
        "acceptance", "author", REPO, "1120", "--issue", "1392",
    )


def test_oracle_active_skips_dispatching_a_new_author_when_the_slice_already_landed():
    """#2061 (coord-portal#13): a retry must not re-author a slice that
    already merged from an earlier attempt — ask the manifest, not just
    the (possibly missing/stale) assignment row, before dispatching."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    checker = FakeGateChecker(landed=True)
    action = step(oracle_state(), oracle=oracle, gate_checker=checker)
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )
    assert checker.landed_calls == [(REPO, 38, 1392)]


def test_oracle_active_waits_while_the_slice_is_still_authoring():
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    checker = FakeGateChecker()
    action = step(
        state(acceptance_author_aid="ta1", acceptance_author_status="running"),
        oracle=oracle,
        gate_checker=checker,
    )
    assert action.kind == WAIT
    # #2061: "still authoring" never needs the authoritative manifest read —
    # the slice cannot possibly be on the default branch yet, so this must
    # not pay a GitHub fetch on every poll tick.
    assert checker.landed_calls == []


def test_oracle_active_dispatches_work_once_the_slice_has_merged():
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(
        state(acceptance_author_aid="ta1", acceptance_author_status="merged"),
        oracle=oracle,
    )
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


def test_oracle_active_is_terminal_when_the_slice_authoring_fails():
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(
        state(acceptance_author_aid="ta1", acceptance_author_status="failed"),
        oracle=oracle,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "acceptance author ta1 failed" in action.message
    assert "--no-acceptance" in action.message


def test_oracle_active_failed_row_is_not_terminal_when_the_slice_already_landed():
    """#2061: a FAILED row describes what happened to THIS author, not
    whether the issue's slice exists — a stale/retried row can fail (or
    just be wrong) while an earlier attempt already merged the slice."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    checker = FakeGateChecker(landed=True)
    action = step(
        oracle_state(acceptance_author_aid="ta1", acceptance_author_status="failed"),
        oracle=oracle,
        gate_checker=checker,
    )
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


def test_oracle_active_is_terminal_when_the_slice_authoring_is_cancelled():
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(
        state(acceptance_author_aid="ta1", acceptance_author_status="cancelled"),
        oracle=oracle,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "cancelled" in action.message


def test_oracle_active_cancelled_row_is_not_terminal_when_the_slice_already_landed():
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    checker = FakeGateChecker(landed=True)
    action = step(
        oracle_state(acceptance_author_aid="ta1", acceptance_author_status="cancelled"),
        oracle=oracle,
        gate_checker=checker,
    )
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


# ── refused_policy: #2234 fix-1 — the acceptance-author half ────────────────
#
# `type="test-author"` is one of `_ZERO_COMMIT_TYPES` (coord.agent), so a JIT
# acceptance-author row goes through the identical `_looks_like_policy_
# refusal` classification as a plain `work` row and can reap
# `status="refused_policy"` just like it. Mirrors the `work_status ==
# "refused_policy"` tests above.


def test_oracle_active_is_terminal_when_the_slice_authoring_refuses_on_policy():
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(
        state(acceptance_author_aid="ta1", acceptance_author_status="refused_policy"),
        oracle=oracle,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert POLICY_REFUSAL_MARKER in action.message
    assert "needs the coordinator" in action.message.lower()


def test_oracle_active_refused_policy_row_is_not_terminal_when_the_slice_already_landed():
    """#2061: a stale/retried refusal row can still coexist with an earlier
    attempt's slice already landed — check the manifest before dying, same
    as the `failed`/`cancelled`/`advisory` branches above."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    checker = FakeGateChecker(landed=True)
    action = step(
        oracle_state(acceptance_author_aid="ta1", acceptance_author_status="refused_policy"),
        oracle=oracle,
        gate_checker=checker,
    )
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


def test_oracle_active_still_honours_do_plan_after_the_slice_has_landed():
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(
        state(acceptance_author_aid="ta1", acceptance_author_status="merged"),
        DriveOptions(machine="precision", do_plan=True),
        oracle=oracle,
    )
    assert action.command == (
        "assign", "--plan-only", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


# ── #1453 review finding 1: --for-path resolution for a routed repo ─────────


def test_oracle_active_appends_for_path_when_the_gate_checker_resolves_one():
    """A ROUTED repo's `coord acceptance author` hard-refuses with no
    --for-path (coord.test_author.dispatch_test_author) — the driver must
    resolve and pass it, not dispatch blind."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    checker = FakeGateChecker(for_path="tui/**")
    action = step(oracle_state(), oracle=oracle, gate_checker=checker)
    assert action.kind == RUN
    assert action.command == (
        "acceptance", "author", REPO, "1120", "--issue", "1392",
        "--for-path", "tui/**",
    )
    assert checker.for_path_calls == [(REPO, 38)]


def test_oracle_active_omits_for_path_for_an_unrouted_repo():
    """resolve_for_path() returning None means "no --for-path needed" (flat,
    unrouted driver config, or none at all) — command is unchanged from
    before #1453's review fix."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(oracle_state(), oracle=oracle, gate_checker=FakeGateChecker())
    assert action.command == (
        "acceptance", "author", REPO, "1120", "--issue", "1392",
    )


def test_oracle_active_dies_when_for_path_cannot_be_resolved():
    """An ambiguous/unresolvable routed config must report and stop — not
    dispatch a `coord acceptance author` that the CLI will reject anyway
    (coord.acceptance.ForPathResolutionError)."""
    from coord.acceptance import ForPathResolutionError

    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    checker = FakeGateChecker(
        for_path_error=ForPathResolutionError("no route matched")
    )
    action = step(oracle_state(), oracle=oracle, gate_checker=checker)
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "no route matched" in action.message


# ── #1453 review finding 2: an ADVISORY JIT slice must not spin forever ─────


def test_oracle_active_advisory_with_no_commits_retries_a_fresh_author_then_stops_at_the_cap():
    """#2334: this used to be an immediate, unconditional `_die()` — a
    deliberate copy of the pre-#2416 `_decide_advisory` dead end (its own
    comment said "Mirror `_decide_advisory` exactly", including the bug).
    Now it mirrors the FIXED `_decide_advisory`: a bounded number of fresh
    `coord acceptance author` dispatches (`opts.max_work_retries`) before
    finally giving up — same shape as
    `test_advisory_with_no_commits_retries_via_coord_retry_then_stops_at_the_cap`."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=False)
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = oracle_state(
        acceptance_author_aid="ta1",
        acceptance_author_status="advisory",
        acceptance_author_branch="",
    )

    first = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert first.kind == RUN
    assert first.command == (
        "acceptance", "author", REPO, "1120", "--issue", "1392",
    )
    assert counters.acceptance_author_retries == 1

    second = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert second.is_exit
    assert second.exit_code == EXIT_TERMINAL_FAILURE
    assert "no commits" in second.message
    assert "ta1" in second.message


def test_oracle_active_advisory_with_no_commits_retry_resolves_for_path():
    """#2334: the retry dispatch must reuse the SAME `--for-path` resolution
    as the first-ever dispatch (#1453 review finding 1) — a ROUTED repo's
    `coord acceptance author` hard-refuses without it, so a retry that
    skipped this would just dispatch a doomed command."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=False)
    checker = FakeGateChecker(for_path="tui/**")
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = oracle_state(
        acceptance_author_aid="ta1",
        acceptance_author_status="advisory",
        acceptance_author_branch="",
    )

    retry = step(
        s, opts, oracle=oracle, verifier=verifier, counters=counters,
        gate_checker=checker,
    )
    assert retry.kind == RUN
    assert retry.command == (
        "acceptance", "author", REPO, "1120", "--issue", "1392",
        "--for-path", "tui/**",
    )
    assert "#2334" in retry.label
    assert "attempt 1/1" in retry.label


def test_oracle_active_advisory_with_no_commits_is_not_terminal_when_the_slice_already_landed():
    """#2061: a commit-less ADVISORY row is exactly what a stale/retried
    author's row looks like when an earlier attempt already merged the
    slice — check the manifest before declaring failure."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=False)
    checker = FakeGateChecker(landed=True)
    action = step(
        oracle_state(
            acceptance_author_aid="ta1",
            acceptance_author_status="advisory",
            acceptance_author_branch="",
        ),
        oracle=oracle,
        verifier=verifier,
        gate_checker=checker,
    )
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )


def test_oracle_active_advisory_with_unverifiable_branch_waits():
    """#2426: `branch_has_commits` returning `None` (e.g. a `git fetch`
    failure) must NOT be treated as "no commits" — that misdiagnoses a
    transient verification failure as the terminal "nothing was authored"
    dead end (claude-coordinator#2286: a real, pushed commit sat on the
    remote while this exact path declared the branch commit-less). It must
    wait and let the next poll retry the check instead."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=None)
    action = step(
        oracle_state(
            acceptance_author_aid="ta1",
            acceptance_author_status="advisory",
            acceptance_author_branch="test-author-ms-65-slice-2286",
        ),
        oracle=oracle,
        verifier=verifier,
    )
    assert action.kind == WAIT
    assert not action.is_exit
    assert "no commits" not in (action.message or "")


def test_oracle_active_advisory_with_commits_requires_accept_advisory():
    """The #1357 false-positive shape — real commits, downgraded to
    advisory anyway — must not be treated as "still landing"; it needs the
    same --accept-advisory opt-in the main work row uses."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=True)
    action = step(
        oracle_state(
            acceptance_author_aid="ta1",
            acceptance_author_status="advisory",
            acceptance_author_branch="issue-1453-slice",
        ),
        oracle=oracle,
        verifier=verifier,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "--accept-advisory" in action.message


def test_oracle_active_advisory_with_commits_and_accept_advisory_lands_the_slice():
    """#2079: "proceeding per --accept-advisory" proceeds to the MERGE.

    It used to be a bare WAIT, which for an ADVISORY row can never resolve —
    `coord.reconcile` skips advisory rows in the Test/Review/Merge auto-loop.
    """
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=True)
    action = step(
        oracle_state(
            acceptance_author_aid="ta1",
            acceptance_author_status="advisory",
            acceptance_author_branch="issue-1453-slice",
        ),
        DriveOptions(machine="precision", accept_advisory=True),
        oracle=oracle,
        verifier=verifier,
    )
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "ta1", "--method", "rebase")
    assert any("--accept-advisory" in w for w in action.warnings)


def test_oracle_active_advisory_never_falls_through_to_a_bare_wait_label():
    """Regression guard for the #1453-review bug itself: an advisory JIT
    slice must never produce the generic "authoring/merging in progress"
    wait label — that label is the silent-spin signature (#1386's class)."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(
        oracle_state(
            acceptance_author_aid="ta1",
            acceptance_author_status="advisory",
            acceptance_author_branch="",
        ),
        oracle=oracle,
        verifier=FakeVerifier(has_commits=False),
    )
    assert "authoring/merging in progress" not in (action.label or "")


# ── #1535: a DONE JIT slice must not spin to --deadline on zero commits ─────


def test_oracle_active_done_with_no_commits_retries_a_fresh_author_then_stops_at_the_cap():
    """The advisory-path guard, applied to `done`: a terminal status whose
    branch has zero commits can never reach `merged` on its own — waiting
    burns the deadline with no diagnosis (#1526's defect, reborn here).

    #2334: this used to `_die()` on the very first observation — the third
    copy of the `_decide_advisory` dead end (the ADVISORY branch above is
    the second). Now bounded-retries a fresh author first, same as the
    ADVISORY branch, sharing the same `acceptance_author_retries` budget."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=False)
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = oracle_state(
        acceptance_author_aid="ta1",
        acceptance_author_status="done",
        acceptance_author_branch="test-author-ms-38-slice-1124",
    )

    first = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert first.kind == RUN
    assert first.command == (
        "acceptance", "author", REPO, "1120", "--issue", "1392",
    )
    assert counters.acceptance_author_retries == 1

    second = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert second.is_exit
    assert second.exit_code == EXIT_TERMINAL_FAILURE
    assert "test-author-ms-38-slice-1124" in second.message
    assert "no commits" in second.message
    assert "ta1" in second.message


def test_oracle_active_done_with_no_commits_is_not_terminal_when_the_slice_already_landed():
    """#2061 (coord-portal#13): the exact observed shape — a re-dispatched
    author lands in a world where the slice is already merged from an
    earlier attempt, correctly does nothing (DONE, zero commits), and
    drive must read that as "already done", not re-diagnose it as a
    failure and block the queue entry."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=False)
    checker = FakeGateChecker(landed=True)
    action = step(
        oracle_state(
            acceptance_author_aid="ta1",
            acceptance_author_status="done",
            acceptance_author_branch="test-author-ms-38-slice-1124",
        ),
        oracle=oracle,
        verifier=verifier,
        gate_checker=checker,
    )
    assert action.kind == RUN
    assert action.command == (
        "assign", "precision", REPO, "1392",
        "--driven-by", f"drive:{REPO}#1392",
    )
    assert checker.landed_calls == [(REPO, 38, 1392)]


def test_oracle_active_done_with_no_branch_eventually_terminal():
    """#2334: no branch at all is the same zero-commit dead-end signature as
    a branch verified empty — bounded retry, then terminal, same as
    `test_oracle_active_done_with_no_commits_retries_a_fresh_author_then_stops_at_the_cap`."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=False)
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = oracle_state(
        acceptance_author_aid="ta1",
        acceptance_author_status="done",
        acceptance_author_branch="",
    )

    first = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert first.kind == RUN

    second = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert second.is_exit
    assert second.exit_code == EXIT_TERMINAL_FAILURE
    assert "no commits" in second.message


def test_oracle_active_done_with_unverifiable_branch_waits():
    """#2426: the exact incident this issue documents — a terminal
    `test-author` DONE row whose branch really did carry a commit
    (claude-coordinator#2286's `test-author-ms-65-slice-2286`, commit
    `250b4df8`), observed through a `git fetch` failure. Must wait and
    retry, not declare DONE terminal-with-no-commits and burn a re-author
    cycle."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=None)
    action = step(
        oracle_state(
            acceptance_author_aid="ta1",
            acceptance_author_status="done",
            acceptance_author_branch="test-author-ms-65-slice-2286",
        ),
        oracle=oracle,
        verifier=verifier,
    )
    assert action.kind == WAIT
    assert not action.is_exit
    assert "no commits" not in (action.message or "")


def test_oracle_active_done_with_commits_lands_the_slice():
    """#2079: a DONE slice whose branch carries commits is MERGED by this
    driver, not waited on.

    Pre-#2079 this returned a bare WAIT on the theory that "coord's own tick
    loop drives Test → Review → Merge". Three of those four steps are indeed
    the daemon's, but the merge is `serve_app._auto_drain_tick`, gated on
    `merge.auto_drain` — off by default and off in the standing fleet config
    — so the wait was for an event that could not occur, and every oracle
    issue burned `2 × --deadline` and ended `blocked`.
    """
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=True)
    action = step(
        oracle_state(
            acceptance_author_aid="ta1",
            acceptance_author_status="done",
            acceptance_author_branch="test-author-ms-38-slice-1124",
        ),
        oracle=oracle,
        verifier=verifier,
    )
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "ta1", "--method", "rebase")
    assert action.serialize_merge
    assert action.merge_scope == "acceptance"
    assert action.label.startswith("ACCEPTANCE/")
    assert not action.is_exit
    assert verifier.commits_calls == 1


def test_oracle_active_advisory_behaviour_is_unchanged_by_the_done_fix():
    """Regression guard: the `done` probe must not leak into the `advisory`
    branch's own handling. #2334: both now bounded-retry before dying, so
    exhaust the (shared, budget-1) retry first."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    verifier = FakeVerifier(has_commits=False)
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = oracle_state(
        acceptance_author_aid="ta1",
        acceptance_author_status="advisory",
        acceptance_author_branch="",
    )

    first = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert first.kind == RUN

    second = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert second.is_exit
    assert second.exit_code == EXIT_TERMINAL_FAILURE
    assert "ADVISORY" in second.message


# ═══════════════════════════════════════════════════════════════════════════
# #2079: the JIT slice is LANDED, not merely watched
#
# The incident: coord-portal #32 sat `blocked` after two 240-minute attempts
# with no `issue-32-*` branch ever created — the worker never ran, because
# `issue_oracle_ready` reads the manifest from the DEFAULT BRANCH and the
# slice was still sitting on an unmerged branch behind a green,
# MERGEABLE/CLEAN PR. Nothing was wrong except that nothing merges a READY
# merge-queue entry when `merge.auto_drain` is false.
# ═══════════════════════════════════════════════════════════════════════════


def landing_state(**kw) -> IssueState:
    """An oracle state whose slice is authored, pushed and awaiting its
    merge — the shape the whole issue is about."""
    base = dict(
        acceptance_author_aid="ta1",
        acceptance_author_status="done",
        acceptance_author_branch="test-author-ms-38-slice-32",
        acceptance_author_test_state="passed",
        acceptance_review_aid="rv1",
        acceptance_review_verdict="approve",
        acceptance_merge_status="READY",
    )
    base.update(kw)
    return oracle_state(**base)


def landing_step(s: IssueState, opts: DriveOptions | None = None, **kw) -> Action:
    kw.setdefault("oracle", OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120))
    kw.setdefault("verifier", FakeVerifier(has_commits=True))
    return step(s, opts, **kw)


def test_ready_slice_is_merged_by_this_driver():
    """The fix, in one assertion: a READY slice queue entry gets the same
    bounded `coord merge --only <aid>` the work row already gets."""
    counters = DriveCounters()
    action = landing_step(landing_state(), counters=counters)
    assert action.command == ("merge", "--only", "ta1", "--method", "rebase")
    assert action.serialize_merge


def test_slice_merge_spends_its_own_budget_not_the_work_row_s():
    """Two PRs, two queues, two budgets. Landing the slice must not silently
    leave the issue's own merge with zero attempts left."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=3)
    for _ in range(3):
        assert landing_step(landing_state(), opts, counters=counters).kind == RUN
    assert counters.merge_attempts == 0
    assert counters.acceptance is not None
    assert counters.acceptance.merge_attempts == 3

    # ...and the budget really is bounded: the 4th poll gives up with the
    # captured diagnostic rather than retrying forever.
    action = landing_step(landing_state(), opts, counters=counters)
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "merge attempted 3 times" in action.message
    # ...and the message says WHICH merge. It is the only thing a human sees
    # once the pane is gone (it becomes the issue comment / queue stop reason).
    assert "JIT acceptance slice" in action.message
    assert "ta1" in action.message


def test_slice_merge_diagnostic_is_filed_against_the_slice_budget():
    """`merge_scope` is what stops a slice attempt's `coord merge --only`
    output from being read back as the work row's own diagnosis."""
    action = landing_step(landing_state())
    assert action.merge_scope == "acceptance"

    work = step(
        state(
            work_aid="w1",
            work_status="done",
            work_branch="issue-1392",
            work_test_state="passed",
            review_verdict="approve",
            merge_status="READY",
        )
    )
    assert work.command[0] == "merge"
    assert work.merge_scope == "work"


def test_already_merged_slice_waits_for_the_board_instead_of_escalating():
    """MERGED is not in `_RETRYABLE_MERGE_STATUSES`, so handing it straight
    to `_decide_merge` would escalate a success."""
    action = landing_step(landing_state(acceptance_merge_status="MERGED"))
    assert action.kind == WAIT
    assert not action.is_exit
    assert "MERGED" in action.label


def test_failed_slice_test_stops_with_the_fix_command():
    """Nothing dispatches a fix for a test-author row whose Test stage
    failed — so this must not be a wait."""
    action = landing_step(
        landing_state(acceptance_author_test_state="failed", acceptance_merge_status="")
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "coord fix ta1" in action.message


def test_slice_review_request_changes_dispatches_a_fix():
    """#2425: the JIT lane's own twin of the work row's `REVIEW:
    request-changes → fix round` arm — before this, a request-changes
    verdict on the slice was a dead end nothing ever dispatched a fix for
    (claude-coordinator#2286: 11 re-authoring retries over ~11h, never once
    addressing the review)."""
    counters = DriveCounters()
    action = landing_step(
        landing_state(
            acceptance_review_verdict="request-changes",
            acceptance_merge_status="",
        ),
        counters=counters,
    )
    assert action.kind == RUN
    assert action.command == ("fix", "rv1")
    assert "rv1" in action.label
    assert not action.is_exit
    # Spends the SLICE's own budget, not the work row's (#2079's rule,
    # extended to fix rounds): landing the slice must not silently leave
    # the issue's own fix budget at zero.
    assert counters.fix_rounds == 0
    assert counters.acceptance is not None
    assert counters.acceptance.fix_rounds == 1
    assert counters.acceptance.review_fix_dispatched_for == "rv1"


def test_slice_review_fix_already_dispatched_waits_for_the_board():
    """The de-dup latch: a second poll against the SAME review id must not
    spawn a second fix worker on the same branch (#476/#477)."""
    counters = DriveCounters()
    counters.slice_budget().review_fix_dispatched_for = "rv1"
    action = landing_step(
        landing_state(
            acceptance_review_verdict="request-changes",
            acceptance_merge_status="",
        ),
        counters=counters,
    )
    assert action.kind == WAIT
    assert "rv1" in action.label
    assert counters.acceptance.fix_rounds == 0


def test_slice_review_fix_rounds_are_bounded_then_die():
    """Bounded the same way the work row's fix loop is — a slice review that
    keeps coming back request-changes must eventually escalate, not spin."""
    opts = DriveOptions(machine="precision", max_fix_rounds=2)
    counters = DriveCounters()
    for expected_round in (1, 2):
        action = landing_step(
            landing_state(
                acceptance_review_verdict="request-changes",
                acceptance_merge_status="",
            ),
            opts,
            counters=counters,
        )
        assert action.kind == RUN
        assert action.command == ("fix", "rv1")
        assert counters.acceptance.fix_rounds == expected_round
        # Clear the latch between rounds the same way a changed review row
        # would on the real board (a fresh review after the fix landed).
        counters.acceptance.review_fix_dispatched_for = ""

    action = landing_step(
        landing_state(
            acceptance_review_verdict="request-changes",
            acceptance_merge_status="",
        ),
        opts,
        counters=counters,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "2 fix round(s)" in action.message
    assert "coord fix rv1" in action.message


def test_slice_review_request_changes_with_auto_loop_off_dies_without_dispatching():
    action = landing_step(
        landing_state(
            acceptance_review_verdict="request-changes",
            acceptance_merge_status="",
            auto_loop=False,
        )
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "auto_loop is OFF" in action.message
    assert "coord assign --interactive --fix-of rv1" in action.message


def test_slice_review_request_changes_with_no_review_id_refuses_to_guess():
    action = landing_step(
        landing_state(
            acceptance_review_verdict="request-changes",
            acceptance_merge_status="",
            acceptance_review_aid="",
        )
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "refusing to guess" in action.message


def test_no_merge_refuses_up_front_instead_of_idling_to_the_deadline():
    """`--no-merge` makes the run unable to progress at all (#1138 refuses
    the work dispatch until the slice lands) — say so immediately."""
    action = landing_step(
        landing_state(), DriveOptions(machine="precision", do_merge=False)
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "coord merge --only ta1" in action.message


def test_slice_still_awaiting_its_daemon_dispatched_test_verdict_waits():
    """The three stages the daemon DOES run unconditionally are still just
    observed — no `coord merge` is fired at a row that isn't enqueued."""
    action = landing_step(
        landing_state(
            acceptance_author_test_state="",
            acceptance_review_aid="",
            acceptance_review_verdict="",
            acceptance_merge_status="",
        )
    )
    # `merge_status=""` is retryable (the entry may simply not be enqueued
    # yet), so the driver attempts once and reads the refusal back — it never
    # sits silent.
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "ta1", "--method", "rebase")


def test_slice_escalation_names_the_tracking_issue_not_the_member_issue():
    """The slice's board row and queue entry are keyed on the milestone's
    TRACKING issue, so every command an escalation proposes must point
    there."""
    action = landing_step(landing_state(acceptance_merge_status="NEEDS_ATTENTION"))
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert "escalate" in action.command
    assert "1120" in action.command
    assert str(ISSUE) not in action.command


def test_slice_landing_never_touches_the_work_row_dispatch():
    """Belt and braces: while the slice is landing, `coord assign` must not
    be reachable — that is the #1138 refusal this whole path exists to
    avoid."""
    action = landing_step(landing_state())
    assert action.command[0] != "assign"


# ═══════════════════════════════════════════════════════════════════════════
# work-stage terminal states
# ═══════════════════════════════════════════════════════════════════════════


def test_failed_work_retries_through_the_cli_then_stops_at_the_cap():
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(work_aid="w1", work_status="failed", work_failure_reason="boom")

    first = step(s, opts, counters=counters)
    assert first.command == ("retry", "w1")
    assert counters.work_retries == 1

    second = step(s, opts, counters=counters)
    assert second.is_exit
    assert second.exit_code == EXIT_TERMINAL_FAILURE
    assert "boom" in second.message


_COLLISION_REASON = (
    "worktree setup failed: cannot create a worktree for branch "
    "'issue-4511-fix': the conflicting worktree "
    "'/home/agent/.coord/worktrees/71ec18a4d172' belongs to assignment "
    "'71ec18a4d172', which is still live (RUNNING/PENDING or an active "
    "tmux session). Refusing to remove it (#3912) — re-dispatch once that "
    "assignment finishes."
)


def _holder_assignment(status: str) -> Assignment:
    return Assignment(
        machine_name="dell64",
        repo_name=REPO,
        issue_number=ISSUE,
        issue_title="holder",
        assignment_id="71ec18a4d172",
        status=status,
    )


def test_worktree_collision_waits_without_spending_budget_while_holder_live(
    monkeypatch,
):
    """A fix/retry leg refused by coord.agent's worktree-collision guard
    must defer — never spend `work_retries`, never die — while the board
    still shows the named holder live."""
    monkeypatch.setattr(
        "coord.state.build_board",
        lambda: Board(active=[_holder_assignment("running")]),
    )
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="w1", work_status="failed", work_failure_reason=_COLLISION_REASON,
    )

    action = step(s, opts, counters=counters)

    assert action.kind == WAIT
    assert counters.work_retries == 0
    assert "71ec18a4d172" in action.label
    assert any("71ec18a4d172" in w for w in action.warnings)

    # And it keeps deferring — never escalates into the retry cap — across
    # repeated polls while the holder stays live.
    action2 = step(s, opts, counters=counters)
    assert action2.kind == WAIT
    assert counters.work_retries == 0


def test_worktree_collision_retries_once_holder_is_terminal_without_spending_budget(
    monkeypatch,
):
    """Once the board shows the named holder has finished, the refused leg
    auto-retries via a plain `coord retry` — not charged to `work_retries`,
    and never through `coord fix` again."""
    monkeypatch.setattr(
        "coord.state.build_board",
        lambda: Board(completed=[_holder_assignment("done")]),
    )
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="w1", work_status="failed", work_failure_reason=_COLLISION_REASON,
    )

    action = step(s, opts, counters=counters)

    assert action.kind == RUN
    assert action.command == ("retry", "w1")
    assert counters.work_retries == 0


def test_worktree_collision_retries_when_holder_is_gone_from_the_board(
    monkeypatch,
):
    """The holder aid no longer appearing on the board at all (gc'd, or the
    board read genuinely can't find it) is read the same as terminal — never
    as a reason to wait forever."""
    monkeypatch.setattr("coord.state.build_board", lambda: Board())
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="w1", work_status="failed", work_failure_reason=_COLLISION_REASON,
    )

    action = step(s, opts, counters=counters)

    assert action.kind == RUN
    assert action.command == ("retry", "w1")
    assert counters.work_retries == 0


def test_worktree_setup_failure_naming_no_holder_still_spends_the_retry_cap():
    """An ordinary `worktree setup failed:` reason that names no holder (a
    disk-full, a permissions error, anything the collision guard never
    raised) is NOT a worktree collision — `_decide_worktree_collision` must
    never even be reached, and this keeps spending `work_retries` through
    the ordinary (wider, environmental) budget until it caps and the row
    goes `blocked`, same as before this module started special-casing the
    collision shape."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="w1", work_status="failed",
        work_failure_reason="worktree setup failed: no space left on device",
    )

    seen_run = False
    action = None
    for _ in range(20):
        action = step(s, opts, counters=counters)
        if action.is_exit:
            break
        assert action.kind in (RUN, WAIT)
        if action.kind == RUN:
            seen_run = True

    assert seen_run, "an ordinary setup failure must still retry (and spend the budget)"
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert counters.work_retries > 0


def test_worktree_collision_refunds_a_pending_fix_round(monkeypatch):
    """A `coord fix` dispatch optimistically spends a fix round, then the
    fix worker itself is refused by a worktree collision before it ever
    starts — the round it was charged for must be paid back, not left
    permanently spent on a refusal that cleared on its own."""
    monkeypatch.setattr(
        "coord.state.build_board",
        lambda: Board(active=[_holder_assignment("running")]),
    )
    counters = DriveCounters(fix_rounds=1, fix_round_pending_refund=True)
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="fix-leg", work_status="failed",
        work_failure_reason=_COLLISION_REASON,
    )

    action = step(s, opts, counters=counters)

    assert action.kind == WAIT
    assert counters.fix_rounds == 0
    assert counters.fix_round_pending_refund is False


def test_worktree_collision_does_not_die_until_the_holder_clears(monkeypatch):
    """End-to-end: a fix leg refused by a worktree collision must NOT go
    `blocked` (a `coord drive` exit) on repeated polls while the holder is
    live, and must recover with no operator action once it finishes —
    never needing a manual `remove`+`add`+`coord fix`."""
    live_board = Board(active=[_holder_assignment("running")])
    monkeypatch.setattr("coord.state.build_board", lambda: live_board)
    counters = DriveCounters(fix_rounds=1, fix_round_pending_refund=True)
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="fix-leg", work_status="failed",
        work_failure_reason=_COLLISION_REASON,
    )

    for _ in range(5):
        action = step(s, opts, counters=counters)
        assert action.kind == WAIT, "must defer, never die, while the holder is live"
        assert counters.work_retries == 0

    # The holder finishes — the very next poll auto-retries with no
    # operator action, and the fix-round charge stays refunded.
    monkeypatch.setattr(
        "coord.state.build_board",
        lambda: Board(completed=[_holder_assignment("done")]),
    )
    final = step(s, opts, counters=counters)
    assert final.kind == RUN
    assert final.command == ("retry", "fix-leg")
    assert counters.work_retries == 0
    assert counters.fix_rounds == 0


def test_worktree_collision_recurring_after_clearance_backs_off_then_dies(
    monkeypatch,
):
    """Incident 2's actual shape: the board calls the holder terminal, the
    retry this returns mints a NEW assignment id, and that new assignment
    collides with the exact same holder again — because the AGENT's own
    liveness read (its `_assignments`/tmux state), not the board, disagreed.
    Keying the backoff on `waiting_aid:holder` would never see this repeat
    (a fresh aid every retry); keying it on `holder` alone must climb a
    backoff curve and eventually escalate instead of minting a new
    assignment on every single poll forever."""
    monkeypatch.setattr(
        "coord.state.build_board",
        lambda: Board(completed=[_holder_assignment("done")]),
    )
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=99)

    # Attempt 1: first time this holder is seen as "cleared" — retries
    # immediately, no backoff, no budget spent. This is the fast, common
    # path and must not regress.
    s1 = state(work_aid="w1", work_status="failed", work_failure_reason=_COLLISION_REASON)
    first = step(s1, opts, counters=counters)
    assert first.kind == RUN
    assert first.command == ("retry", "w1")
    assert counters.work_retries == 0

    # `coord retry w1` minted a NEW assignment ("w2") which collided with
    # the SAME holder again — a different `waiting_aid`, same `holder`.
    # This must NOT retry instantly again: it backs off first.
    s2 = state(work_aid="w2", work_status="failed", work_failure_reason=_COLLISION_REASON)
    second = step(s2, opts, counters=counters)
    assert second.kind == WAIT, "a repeat collision with the same holder must back off"
    assert counters.work_retries == 0

    # Once that backoff has elapsed, the NEXT poll (board/state unchanged —
    # nothing was dispatched during the wait) falls through to the actual
    # retry instead of returning the identical WAIT forever.
    third = step(s2, opts, counters=counters)
    assert third.kind == RUN
    assert third.command == ("retry", "w2")

    # Keep recurring with a fresh minted aid each time, forever — this
    # must eventually die instead of looping without bound.
    aid = 2
    last = third
    for _ in range(10):
        if last.is_exit:
            break
        aid += 1
        s_next = state(
            work_aid=f"w{aid}", work_status="failed",
            work_failure_reason=_COLLISION_REASON,
        )
        last = step(s_next, opts, counters=counters)
        if last.kind == WAIT:
            # fall through once the backoff this WAIT returned has elapsed
            last = step(s_next, opts, counters=counters)

    assert last.is_exit, "an unbounded holder-liveness disagreement must terminate"
    assert last.exit_code == EXIT_TERMINAL_FAILURE
    assert "71ec18a4d172" in last.message
    assert counters.work_retries == 0, "never spends the ordinary work-retry budget"


def test_usage_limit_kill_waits_instead_of_retrying_or_dying():
    """#1461: a usage-limit kill must WAIT (not retry, not die/escalate) —
    retrying before the reset just burns the same exhausted budget and fails
    again for no diagnostic reason. Must not consume the retry budget."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="w1", work_status="failed",
        work_failure_reason="usage limit — resets 8:30pm (America/Chicago)",
    )
    action = step(s, opts, counters=counters)
    assert action.kind == WAIT
    assert counters.work_retries == 0
    assert any("usage-limit" in w for w in action.warnings)
    assert "8:30pm (America/Chicago)" in action.warnings[0]

    # And it keeps waiting — never escalates into the retry-cap die either,
    # even across repeated polls.
    action2 = step(s, opts, counters=counters)
    assert action2.kind == WAIT
    assert counters.work_retries == 0


def test_usage_limit_kill_on_advisory_also_waits():
    """A kill has been observed landing ADVISORY (clean exit, 0 commits) just
    as often as FAILED — must be recognised regardless of which terminal
    status the agent's own reap chose."""
    action = step(
        state(
            work_aid="w1", work_status="advisory",
            work_failure_reason="usage limit — resets 8:30pm (America/Chicago)",
        ),
        verifier=FakeVerifier(has_commits=False),
    )
    assert action.kind == WAIT


def test_usage_limit_wait_surfaces_the_earliest_resume_time():
    """#1590 part 3/6: the `reset_at_raw` the detector has always parsed is now
    turned into an absolute earliest-resume instant and surfaced, so the
    operator knows when the node comes back rather than just that it's parked."""
    action = step(
        state(
            work_aid="w1", work_status="failed",
            work_failure_reason="usage limit — resets 8:30pm (America/Chicago)",
        ),
    )
    assert action.kind == WAIT
    joined = "\n".join(action.warnings)
    assert "environmental (usage limit)" in joined
    assert "earliest resume 20" in joined  # ISO-8601, 20:30 local to Chicago


def test_retry_cap_death_names_the_failure_class():
    """#1590 part 6: 'drive died 3x' used to send the next person looking at
    the work. The exhausted-retry message now states which class it was."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=0)

    work = step(
        state(work_aid="w1", work_status="failed", work_failure_reason="tests failed"),
        opts, counters=counters,
    )
    assert work.is_exit
    assert "cause: work failure" in work.message

    # #2360: an environmental failure now gets the WIDER
    # `_ENVIRONMENTAL_WORK_RETRY_BUDGET` budget regardless of this test's
    # `max_work_retries=0` — drive it through the whole budget (a backoff
    # WAIT, then the retry, repeated) before it finally dies and still names
    # the cause. The exact number of rounds is an implementation detail; this
    # only asserts it eventually gives up and still reports why.
    env_state = state(
        work_aid="w1", work_status="failed",
        work_failure_reason='API Error: 529 {"type":"overloaded_error"}',
    )
    env_counters = DriveCounters()
    env = step(env_state, opts, counters=env_counters)
    rounds = 0
    while not env.is_exit:
        assert env.kind in (WAIT, RUN)
        rounds += 1
        assert rounds < 100  # guard against an accidental infinite loop
        env = step(env_state, opts, counters=env_counters)
    assert env.is_exit
    assert "cause: environmental" in env.message
    assert "529" in env.message


def test_environmental_work_failure_backs_off_then_retries_with_a_wider_budget():
    """#2360: an environmental WORK-stage failure (a Claude API 5xx here — the
    #2335 incident's actual shape was an OAuth hiccup, but any classifier-
    recognised environmental signal exercises the same widened path) no
    longer dies after the flat `max_work_retries=1` budget. It backs off
    `environmental_backoff_secs` before each retry and keeps going past what
    the flat budget would have allowed, only dying once its own wider budget
    is exhausted.

    #2335: an OAuth-refresh hiccup died after exactly the flat one retry and
    sat `blocked` for ~19h even though the machine was fine the entire time —
    this is the gap that incident exposed."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="w1", work_status="failed",
        work_failure_reason='API Error: 529 {"type":"overloaded_error"}',
    )

    # Attempt 1: backs off before spending it — not an immediate retry.
    first = step(s, opts, counters=counters)
    assert first.kind == WAIT
    assert first.sleep_after == pytest.approx(environmental_backoff_secs(1))
    assert counters.work_retries == 0

    # The next poll (the backoff has "elapsed" by the time decide() is asked
    # again) actually fires the retry.
    retried = step(s, opts, counters=counters)
    assert retried.command == ("retry", "w1")
    assert counters.work_retries == 1

    # A SECOND failure keeps going past `max_work_retries=1` — a flat budget
    # would have died right here. Backoff grows with the attempt number.
    second_backoff = step(s, opts, counters=counters)
    assert second_backoff.kind == WAIT
    assert second_backoff.sleep_after == pytest.approx(environmental_backoff_secs(2))
    assert second_backoff.sleep_after > first.sleep_after
    assert counters.work_retries == 1

    second_retry = step(s, opts, counters=counters)
    assert second_retry.command == ("retry", "w1")
    assert counters.work_retries == 2

    # Eventually — after the wider budget, not the flat one — it still gives
    # up, and still names the cause.
    action = second_retry
    rounds = 0
    while not action.is_exit:
        assert action.kind in (WAIT, RUN)
        rounds += 1
        assert rounds < 100
        action = step(s, opts, counters=counters)
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "cause: environmental" in action.message
    assert counters.work_retries > opts.max_work_retries


def test_non_environmental_work_failure_still_dies_after_flat_max_work_retries():
    """#2360 acceptance: a real code-defect signature must NOT get the wider
    environmental budget — `classify_failure` calls it `work`, so it keeps
    today's tight `max_work_retries` budget completely unchanged, with no
    backoff wait inserted before the one retry it's allowed."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="w1", work_status="failed",
        work_failure_reason="AssertionError: expected 2 commits, got 0 — tests failed",
    )

    first = step(s, opts, counters=counters)
    assert first.kind == RUN
    assert first.command == ("retry", "w1")
    assert counters.work_retries == 1

    second = step(s, opts, counters=counters)
    assert second.is_exit
    assert second.exit_code == EXIT_TERMINAL_FAILURE
    assert "cause: work failure" in second.message


def test_usage_limit_wait_is_unaffected_by_the_wider_environmental_retry_budget():
    """#2360: the usage-limit branch is checked (and returns) BEFORE the
    bounded-retry code that now widens the budget for other environmental
    causes — it must keep waiting for the reset, never retrying, even across
    enough polls to have exhausted the new wider budget for any other
    environmental cause."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="w1", work_status="failed",
        work_failure_reason="usage limit — resets 8:30pm (America/Chicago)",
    )
    for _ in range(10):
        action = step(s, opts, counters=counters)
        assert action.kind == WAIT
        assert action.command == ()
        assert counters.work_retries == 0


def test_normal_advisory_failure_reason_is_not_mistaken_for_a_usage_limit():
    """A failure_reason that doesn't carry the exact stamped prefix must fall
    through to the ordinary retry-or-die path unchanged."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(
        work_aid="w1", work_status="failed",
        work_failure_reason="usage limit exceeded on some unrelated API call",
    )
    action = step(s, opts, counters=counters)
    assert action.command == ("retry", "w1")
    assert counters.work_retries == 1


def test_cancelled_work_is_terminal_and_says_how_to_re_dispatch():
    action = step(state(work_aid="w1", work_status="cancelled"))
    assert action.is_exit
    assert "--force" in action.message


# ── refused_policy: #2234's distinct terminal shape ─────────────────────────


def test_refused_policy_work_is_terminal_and_carries_the_2234_marker():
    """`coord.agent.REFUSED_POLICY` reaches here as `work_status ==
    "refused_policy"` and must exit — never wait, never treat it like a
    bounded-retry failure. The message embeds `POLICY_REFUSAL_MARKER` so
    `coord/drive_queue.py`'s `_reconcile_running` can recognise it out of
    this run's own `drive_exited` audit summary and park the queue entry
    (STATE_PARKED) instead of spending an attempt or landing in `blocked`
    — see tests/test_drive_queue.py's #2234 section for that half."""
    action = step(state(work_aid="w1", work_status="refused_policy"))
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert POLICY_REFUSAL_MARKER in action.message
    assert "needs the coordinator" in action.message.lower()


def test_refused_policy_still_blocking_names_the_assignment_and_age():
    """#2871: even the still-blocking case must stop reading as though a
    FRESH worker just refused again — the message names the pre-dispatch
    assignment it refused on and the row's age, not just generic prose."""
    action = step(
        state(
            work_aid="w1",
            work_status="refused_policy",
            work_finished_at=1000.0,
        )
    )
    assert action.is_exit
    assert "pre-dispatch refusal on assignment w1" in action.message
    assert "refused_policy" in action.message
    assert POLICY_REFUSAL_MARKER in action.message


def test_refused_policy_is_bypassed_when_the_issue_was_retargeted():
    """#2871 / CC#916: a `refused_policy` row is a verdict on the ASK the
    worker was shown, not a standing veto on the issue number forever.
    `coord.claim.find_work_claim` never even sees this row (terminal rows
    live in `board.completed`) — the reason a stale refusal vetoed every
    later drive was entirely in `decide()` reading the fossil row as "this
    run's" state before ever reaching dispatch. If the issue's title was
    rewritten after the row finished, the branch it would have produced no
    longer matches — that mismatch means the ask changed, so this must
    dispatch fresh work instead of dying on the old refusal again."""
    s = state(
        work_aid="w1",
        work_status="refused_policy",
        work_branch="issue-1392-old-pre-retarget-title",
        issue_title="A completely different retargeted deliverable",
        work_finished_at=1000.0,
    )
    action = step(s)
    assert action.kind == RUN
    assert action.command[0] == "assign"
    assert action.audit_event is not None
    event_type, summary, details = action.audit_event
    assert event_type == "refused_policy_stale"
    assert "w1" in summary
    assert details["stale_assignment_id"] == "w1"
    assert details["stale_branch"] == "issue-1392-old-pre-retarget-title"


def test_refused_policy_is_not_bypassed_when_the_title_is_unchanged():
    """The inverse of the retarget test above: the branch still matches
    `issue-{N}-{slugify(current title)}`, so nothing was retargeted — this
    must still die rather than silently re-dispatch over a worker that
    correctly refused."""
    from coord.agent import _slugify  # noqa: PLC0415

    # #4376: short enough that its slug is well under the 40-char
    # truncation point — a CONFIDENT "unchanged" fixture, not an
    # ambiguous one.
    title = "Exactly the same title as before"
    s = state(
        work_aid="w1",
        work_status="refused_policy",
        work_branch=f"issue-{ISSUE}-{_slugify(title)}",
        issue_title=title,
    )
    action = step(s)
    assert action.is_exit
    assert POLICY_REFUSAL_MARKER in action.message
    assert action.audit_event is None


def test_refused_policy_is_bypassed_when_already_durably_rechecked():
    """Once `work_premise_rechecked_at` is recorded against THIS assignment
    id — whether by `coord drive-queue clear-refusal` or by `Driver._loop`
    persisting an earlier automatic retarget bypass (see its own comment) —
    a LATER poll of the SAME fossil row must bypass on that durable fact,
    never re-deriving the live title-vs-branch staleness check from
    scratch: the live check only ever answers for the poll it runs on, and
    a later poll that still reads this row as the issue's latest work-like
    assignment must not be able to re-block on an assignment that was
    already cleared. Mirrors the identical `work_premise_rechecked_at`
    fallback `needs_decomposition` already has below."""
    # #4376: short enough that its slug is well under the 40-char
    # truncation point — a CONFIDENT "unchanged" fixture, not an
    # ambiguous one.
    title = "Exactly the same title as before"
    from coord.agent import _slugify  # noqa: PLC0415

    s = state(
        work_aid="w1",
        work_status="refused_policy",
        # Branch matches the CURRENT title — a live re-check right now
        # would read "unchanged" (not stale) on its own.
        work_branch=f"issue-{ISSUE}-{_slugify(title)}",
        issue_title=title,
        work_finished_at=1000.0,
        work_premise_rechecked_at=2000.0,
        work_premise_rechecked_reason="automatic retarget bypass confirmed earlier",
    )
    action = step(s)
    assert action.kind == RUN
    assert action.command[0] == "assign"
    assert action.audit_event is not None
    event_type, summary, details = action.audit_event
    assert event_type == "refused_policy_rechecked"
    assert "w1" in summary
    assert "automatic retarget bypass confirmed earlier" in summary
    assert details["stale_assignment_id"] == "w1"
    assert (
        details["premise_rechecked_reason"]
        == "automatic retarget bypass confirmed earlier"
    )


def test_refused_policy_still_blocking_distinguishes_uncertain_from_confident():
    """#2881: the original #2871 message collapsed "title didn't resolve
    from the board payload" and "title resolved but is unchanged" into the
    identical confident "retarget the issue, the next drive will see it"
    prose — which is exactly why the #2881 payload bug (``title`` missing
    from the daemon-host ``_local_issue_rows()`` SELECT) went unnoticed for a
    release cycle: every real drive silently landed in the uncertain case and
    nothing in the operator-facing text said so. The uncertain case (no
    branch recorded, or no title resolved) must say the driver could not
    confirm either way; the confident case (title resolved, branch
    unchanged) keeps the original #2871 remedy verbatim.
    """
    uncertain = step(
        state(work_aid="w1", work_status="refused_policy", work_finished_at=1000.0)
    )
    assert uncertain.is_exit
    assert "could not confirm" in uncertain.message.lower()
    assert "the next `coord drive` detects the retarget" not in uncertain.message

    from coord.agent import _slugify  # noqa: PLC0415

    # #4376: short enough that its slug is well under the 40-char
    # truncation point — a CONFIDENT "unchanged" fixture, not an
    # ambiguous one.
    title = "Exactly the same title as before"
    confident = step(
        state(
            work_aid="w1",
            work_status="refused_policy",
            work_branch=f"issue-{ISSUE}-{_slugify(title)}",
            issue_title=title,
            work_finished_at=1000.0,
        )
    )
    assert confident.is_exit
    assert "could not confirm" not in confident.message.lower()
    assert "the next `coord drive` detects the retarget" in confident.message


def test_refused_policy_retarget_hidden_by_40_char_slug_truncation_is_uncertain():
    """#4376: `_slugify` truncates to 40 characters, so a retarget that only
    rewords a title's TAIL — keeping its first ~40 slug characters intact —
    produces the IDENTICAL branch name as the pre-retarget title. Comparing
    branch strings alone (the original #2871 check) would then read this as
    a confidently-unchanged title and let the stale refusal keep vetoing
    dispatch forever, which is exactly the quadrafiles#52 incident this
    issue reports. It must land in the `uncertain` bucket instead — safe
    (still blocking) but honest that the live check could not actually
    confirm "unchanged" — rather than a false-confident `is_stale=False`."""
    from coord.agent import _slugify  # noqa: PLC0415

    pre_retarget_title = (
        "Port the file browser preview pane to the new quadraui widget "
        "(blocked on quadraui#2871)"
    )
    retargeted_title = (
        "Port the file browser preview pane to the new quadraui widget "
        "(quadraui#2871 shipped)"
    )
    # Both titles collapse to the identical 40-char slug prefix.
    assert _slugify(pre_retarget_title) == _slugify(retargeted_title)

    action = step(
        state(
            work_aid="w1",
            work_status="refused_policy",
            work_branch=f"issue-{ISSUE}-{_slugify(pre_retarget_title)}",
            issue_title=retargeted_title,
            work_finished_at=1000.0,
        )
    )
    assert action.is_exit, (
        "uncertain must still block — the automatic bypass only fires on a "
        "CONFIDENT retarget detection, never on an ambiguous one"
    )
    assert action.audit_event is None
    assert "could not confirm" in action.message.lower()
    assert "the next `coord drive` detects the retarget" not in action.message


# ── refused_premise: #3164's distinct terminal shape ────────────────────────


def test_refused_premise_work_is_terminal_and_carries_the_3164_marker():
    """`coord.agent.REFUSED_PREMISE` reaches here as `work_status ==
    "refused_premise"` and must exit — never wait, never treat it like a
    bounded-retry failure. The message embeds `PREMISE_REFUSAL_MARKER` so
    `coord/drive_queue.py`'s `_reconcile_running` can recognise it out of
    this run's own `drive_exited` audit summary and park the queue entry
    (STATE_PARKED) instead of spending an attempt or landing in `blocked`
    — see tests/test_drive_queue.py's #3164 section for that half."""
    action = step(state(work_aid="w1", work_status="refused_premise"))
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert PREMISE_REFUSAL_MARKER in action.message
    assert "needs the coordinator" in action.message.lower()


def test_refused_premise_still_blocking_names_the_assignment_and_age():
    """Mirrors refused_policy's #2871 naming guarantee: the message names
    the pre-dispatch assignment it refused on and the row's age."""
    action = step(
        state(
            work_aid="w1",
            work_status="refused_premise",
            work_finished_at=1000.0,
        )
    )
    assert action.is_exit
    assert "pre-dispatch refusal on assignment w1" in action.message
    assert "refused_premise" in action.message
    assert PREMISE_REFUSAL_MARKER in action.message


def test_refused_premise_remedy_never_mentions_a_retarget():
    """#3164's headline fix: unlike refused_policy, a premise refusal's
    remedy must never suggest rewriting the issue's title — a retarget
    cannot make a missing prerequisite exist. Also unlike refused_policy,
    there is no staleness bypass: a retargeted title still dies here, since
    #2871's title-vs-branch bypass is deliberately NOT wired for this
    status (see the `decide()` branch's own comment)."""
    from coord.agent import _slugify  # noqa: PLC0415

    title = "A completely different retargeted deliverable"
    action = step(
        state(
            work_aid="w1",
            work_status="refused_premise",
            work_branch=f"issue-{ISSUE}-{_slugify(title)}",
            issue_title=title,
            work_finished_at=1000.0,
        )
    )
    assert action.is_exit, (
        "a refused_premise row must still die even when the title was "
        "rewritten to match the branch — no #2871-style bypass applies here"
    )
    assert action.audit_event is None
    message_lower = action.message.lower()
    assert "retarget" not in message_lower
    assert "rewrite its title" not in message_lower
    assert "re-scope or close the issue" in message_lower
    assert "after=" in action.message


def test_refused_premise_remedy_names_clear_refusal_when_not_rechecked():
    """#3339: the still-blocking remedy must point at the ONE thing that
    actually clears this — `coord drive-queue clear-refusal` — not just
    `drive-queue remove`, which (per the bug report) is a no-op on its
    own: it clears the queue row, not this board verdict."""
    action = step(
        state(work_aid="w1", work_status="refused_premise", work_finished_at=1000.0)
    )
    assert action.is_exit
    assert "clear-refusal" in action.message


def test_refused_premise_is_bypassed_when_the_premise_was_rechecked():
    """#3339: unlike a title rewrite (which #2871's mechanism cannot apply
    here — see the sibling `..._never_mentions_a_retarget` test above), an
    explicit `coord drive-queue clear-refusal` assertion on THIS assignment
    id — the ONLY signal `decide()` has for "the prerequisite has since
    landed" — must dispatch fresh work instead of dying on the same old
    refusal again."""
    s = state(
        work_aid="w1",
        work_status="refused_premise",
        work_finished_at=1000.0,
        work_premise_rechecked_at=2000.0,
        work_premise_rechecked_reason="quadraui#971 landed",
    )
    action = step(s)
    assert action.kind == RUN
    assert action.command[0] == "assign"
    assert action.audit_event is not None
    event_type, summary, details = action.audit_event
    assert event_type == "refused_premise_rechecked"
    assert "w1" in summary
    assert "quadraui#971 landed" in summary
    assert details["stale_assignment_id"] == "w1"
    assert details["premise_rechecked_reason"] == "quadraui#971 landed"


def test_refused_premise_is_not_bypassed_without_an_explicit_recheck():
    """The inverse of the bypass test above: nothing was ever asserted
    (`work_premise_rechecked_at` unset, the overwhelming majority case), so
    this must still die exactly like before #3339 — no automatic staleness
    check of any kind applies to a premise refusal."""
    s = state(
        work_aid="w1",
        work_status="refused_premise",
        work_finished_at=1000.0,
    )
    action = step(s)
    assert action.is_exit
    assert PREMISE_REFUSAL_MARKER in action.message
    assert action.audit_event is None


# ── needs_decomposition: #3931's distinct terminal shape ────────────────────


def test_needs_decomposition_work_is_terminal_and_carries_the_3931_marker():
    """`coord.agent.NEEDS_DECOMPOSITION` reaches here as `work_status ==
    "needs_decomposition"` and must exit — never wait, never relaunch. The
    message embeds `NEEDS_DECOMPOSITION_MARKER` so `coord/drive_queue.py`'s
    `_reconcile_running` can recognise it out of this run's own
    `drive_exited` audit summary and park the queue entry (STATE_PARKED)
    without spending an attempt, instead of relaunching into the identical
    split proposal (#3922's incident)."""
    action = step(state(work_aid="w1", work_status="needs_decomposition"))
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert NEEDS_DECOMPOSITION_MARKER in action.message
    assert "needs the coordinator" in action.message.lower()


def test_needs_decomposition_still_blocking_names_the_assignment_and_age():
    """Mirrors refused_premise's naming guarantee: the message names the
    pre-dispatch assignment it refused on and the row's age."""
    action = step(
        state(
            work_aid="w1",
            work_status="needs_decomposition",
            work_finished_at=1000.0,
        )
    )
    assert action.is_exit
    assert "pre-dispatch refusal on assignment w1" in action.message
    assert "needs_decomposition" in action.message
    assert NEEDS_DECOMPOSITION_MARKER in action.message


def test_needs_decomposition_remedy_names_both_retarget_and_clear_refusal():
    """#3996: unlike the original #3931 cut, a `needs_decomposition` park is
    no longer a dead end — the still-blocking remedy must name BOTH escape
    hatches it now has: retargeting (automatic) and `clear-refusal`
    (manual), alongside the original "decompose" instruction."""
    from coord.agent import _slugify  # noqa: PLC0415

    # #4376: short enough that its slug is well under the 40-char
    # truncation point — a CONFIDENT "unchanged" fixture, not an
    # ambiguous one.
    title = "Exactly the same title as before"
    action = step(
        state(
            work_aid="w1",
            work_status="needs_decomposition",
            work_branch=f"issue-{ISSUE}-{_slugify(title)}",
            issue_title=title,
            work_finished_at=1000.0,
        )
    )
    assert action.is_exit
    message_lower = action.message.lower()
    assert "retarget" in message_lower
    assert "clear-refusal" in message_lower
    assert "decompose" in message_lower
    assert action.audit_event is None


def test_needs_decomposition_is_bypassed_when_the_issue_was_retargeted():
    """#3996: mirrors `test_refused_policy_is_bypassed_when_the_issue_was_
    retargeted` exactly — the SAME `_refused_policy_staleness` check, reused
    rather than reimplemented (#2096's "one question, one answer"). A
    re-scope that rewrites the issue's title makes the next `coord drive`
    detect it and dispatch fresh work instead of re-parking on the fossil
    row — the #3996 incident shape (quadraui#2341 re-scoped and requeued,
    but every relaunch re-read the stale decomposition verdict)."""
    s = state(
        work_aid="w1",
        work_status="needs_decomposition",
        work_branch="issue-1392-old-pre-rescope-title",
        issue_title="A completely different re-scoped deliverable",
        work_finished_at=1000.0,
    )
    action = step(s)
    assert action.kind == RUN
    assert action.command[0] == "assign"
    assert action.audit_event is not None
    event_type, summary, details = action.audit_event
    assert event_type == "needs_decomposition_stale"
    assert "w1" in summary
    assert details["stale_assignment_id"] == "w1"
    assert details["stale_branch"] == "issue-1392-old-pre-rescope-title"


def test_needs_decomposition_is_not_bypassed_when_the_title_is_unchanged():
    """The inverse of the retarget test above: the branch still matches
    `issue-{N}-{slugify(current title)}`, so the issue was NOT edited — this
    must still die rather than silently re-dispatch into the identical
    split proposal the worker already reported (#3922's incident)."""
    from coord.agent import _slugify  # noqa: PLC0415

    # #4376: short enough that its slug is well under the 40-char
    # truncation point — a CONFIDENT "unchanged" fixture, not an
    # ambiguous one.
    title = "Exactly the same title as before"
    s = state(
        work_aid="w1",
        work_status="needs_decomposition",
        work_branch=f"issue-{ISSUE}-{_slugify(title)}",
        issue_title=title,
        work_finished_at=1000.0,
    )
    action = step(s)
    assert action.is_exit
    assert NEEDS_DECOMPOSITION_MARKER in action.message
    assert action.audit_event is None


def test_needs_decomposition_still_blocking_distinguishes_uncertain_from_confident():
    """#2881 pattern, applied to #3996: when the retarget check genuinely
    can't be performed (no branch recorded on this row — the default test
    state), the remedy must say so plainly instead of confidently claiming
    the title is unchanged, and must point at the manual `clear-refusal`
    bypass as the only remaining option."""
    uncertain = step(
        state(
            work_aid="w1", work_status="needs_decomposition", work_finished_at=1000.0,
        )
    )
    assert uncertain.is_exit
    assert "could not confirm" in uncertain.message.lower()
    assert "clear-refusal" in uncertain.message

    from coord.agent import _slugify  # noqa: PLC0415

    # #4376: short enough that its slug is well under the 40-char
    # truncation point — a CONFIDENT "unchanged" fixture, not an
    # ambiguous one.
    title = "Exactly the same title as before"
    confident = step(
        state(
            work_aid="w1",
            work_status="needs_decomposition",
            work_branch=f"issue-{ISSUE}-{_slugify(title)}",
            issue_title=title,
            work_finished_at=1000.0,
        )
    )
    assert confident.is_exit
    assert "could not confirm" not in confident.message.lower()
    assert "retarget" in confident.message.lower()


def test_needs_decomposition_is_bypassed_when_clear_refusal_was_recorded():
    """#3339/#3996: `coord drive-queue clear-refusal` now also accepts a
    `needs_decomposition` assignment, writing the SAME
    `work_premise_rechecked_at`/`_reason` columns a premise recheck does —
    read back here identically, so a body-only re-scope (no title change,
    nothing the automatic check above can see) still gets to dispatch fresh
    work once the operator has explicitly asserted it was handled."""
    s = state(
        work_aid="w1",
        work_status="needs_decomposition",
        work_finished_at=1000.0,
        work_premise_rechecked_at=2000.0,
        work_premise_rechecked_reason="split into quadraui#2408-2410, re-scoped to part 4",
    )
    action = step(s)
    assert action.kind == RUN
    assert action.command[0] == "assign"
    assert action.audit_event is not None
    event_type, summary, details = action.audit_event
    assert event_type == "needs_decomposition_rechecked"
    assert "w1" in summary
    assert "re-scoped to part 4" in summary
    assert details["stale_assignment_id"] == "w1"
    assert details["premise_rechecked_reason"] == (
        "split into quadraui#2408-2410, re-scoped to part 4"
    )


def test_an_unknown_terminal_status_refuses_to_guess():
    """No terminal status may fall through to a bare wait (PR #1386)."""
    action = step(state(work_aid="w1", work_status="wat"))
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "refusing to guess" in action.message


def test_done_work_with_no_branch_is_terminal():
    action = step(state(work_aid="w1", work_status="done", work_branch=""))
    assert action.is_exit
    assert "no branch" in action.message


# ── advisory: distinguished by whether the branch actually carries commits ───


def test_advisory_with_no_commits_retries_via_coord_retry_then_stops_at_the_cap():
    """#2416: a genuine zero-commit ADVISORY row used to be an immediate,
    unconditional `_die()` — the ONE thing that can actually change it,
    `coord retry <aid>`'s zero-commit-advisory path (#1606: `ahead == 0` →
    reassign a fresh worker), was never invoked automatically, so every
    automatic retry (drive-queue's own included) just relaunched a whole new
    `coord drive` process, which re-observed the identical terminal row and
    died again in seconds — burning a queue attempt+backoff cycle for
    nothing (coord-portal#119, drive-queue entry 432). Now this is a bounded
    `coord retry` dispatch, same shape/budget as the `failed` branch's
    `work_retries` (`opts.max_work_retries`), mirroring
    `test_failed_work_retries_through_the_cli_then_stops_at_the_cap` above —
    before finally giving up for a human."""
    verifier = FakeVerifier(has_commits=False)
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(work_aid="w1", work_status="advisory", work_branch="b")

    first = step(s, opts, verifier=verifier, counters=counters)
    assert first.kind == RUN
    assert first.command == ("retry", "w1")
    assert counters.advisory_retries == 1

    second = step(s, opts, verifier=verifier, counters=counters)
    assert second.is_exit
    assert "no commits on its branch" in second.message
    assert "coord retry w1" in second.message
    assert verifier.commits_calls == 2


def test_advisory_with_unverifiable_branch_waits_without_spending_a_retry():
    """#2426: a `git fetch` failure while checking the branch is not proof
    it's empty. Must wait for the next poll rather than either spending an
    `advisory_retries` budget attempt or (once the budget is spent) dying
    with the terminal "no commits" message on evidence that never
    materialized."""
    verifier = FakeVerifier(has_commits=None)
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(work_aid="w1", work_status="advisory", work_branch="b")

    action = step(s, opts, verifier=verifier, counters=counters)
    assert action.kind == WAIT
    assert not action.is_exit
    assert counters.advisory_retries == 0


def test_advisory_with_no_commits_retry_is_unaffected_by_accept_advisory():
    """#1606: `--accept-advisory` exists to unblock the #1357 false-positive
    (real commits, downgraded status) — it must NOT adopt a genuine
    zero-commit advisory as though it were completed work. The zero-commit
    check (and its #2416 bounded retry) runs before the accept_advisory
    branch is ever consulted, so it behaves identically with or without the
    flag."""
    verifier = FakeVerifier(has_commits=False)
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", accept_advisory=True, max_work_retries=1)
    s = state(work_aid="w1", work_status="advisory", work_branch="b")

    first = step(s, opts, verifier=verifier, counters=counters)
    assert first.kind == RUN
    assert first.command == ("retry", "w1")

    second = step(s, opts, verifier=verifier, counters=counters)
    assert second.is_exit
    assert "no commits on its branch" in second.message


def test_advisory_with_commits_stops_and_names_1357_without_accept_advisory():
    action = step(
        state(work_aid="w1", work_status="advisory", work_branch="b"),
        verifier=FakeVerifier(has_commits=True),
    )
    assert action.is_exit
    assert "#1357" in action.message
    assert "--accept-advisory" in action.message


def test_advisory_with_commits_proceeds_under_accept_advisory():
    """PR #1386: this arm used to fall through to a bare sleep — a silent
    240-minute spin. It must reach the Test gate and warn while doing so."""
    action = step(
        state(work_aid="w1", work_status="advisory", work_branch="b", work_test_state=""),
        DriveOptions(machine="precision", accept_advisory=True),
        verifier=FakeVerifier(has_commits=True),
    )
    assert action.kind == WAIT  # waiting on coord to dispatch the Test stage
    assert any("--accept-advisory" in w for w in action.warnings)


def test_advisory_with_commits_and_a_passed_test_reaches_the_merge_stage():
    action = step(
        state(
            work_aid="w1",
            work_status="advisory",
            work_branch="b",
            work_test_state="passed",
            review_verdict="approve",
        ),
        DriveOptions(machine="precision", accept_advisory=True),
        verifier=FakeVerifier(has_commits=True),
    )
    assert action.command[:2] == ("merge", "--only")
    assert any("--accept-advisory" in w for w in action.warnings)


def test_advisory_with_no_branch_at_all_retries_then_is_eventually_terminal():
    """No branch at all is the same #2416 dead-end signature as a branch
    verified to carry zero commits — bounded `coord retry`, then terminal."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = state(work_aid="w1", work_status="advisory", work_branch="")

    first = step(s, opts, counters=counters)
    assert first.kind == RUN
    assert first.command == ("retry", "w1")

    second = step(s, opts, counters=counters)
    assert second.is_exit
    assert "no commits on its branch" in second.message


# ── analysis deliverable: done + 0 commits is a SUCCESS, not a dead end (#2188)


def test_analysis_deliverable_done_with_no_commits_succeeds():
    """#2188: `coord.agent.AgentServer._reap` never lands a `deliverable:
    analysis` issue's 0-commit exit on `advisory` — it lands DONE. `coord
    drive` must record that as a success instead of dying on 'no commits
    on its branch'/'no branch' the way an ordinary work row would."""
    action = step(
        state(
            work_aid="w1",
            work_status="done",
            work_branch="issue-2132-diagnose",
            issue_labels=("deliverable:analysis",),
        ),
        verifier=FakeVerifier(has_commits=False),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_OK
    assert "ANALYSIS" in action.message
    assert "deliverable:analysis" in action.message


def test_analysis_deliverable_done_with_unverifiable_branch_waits():
    """#2426: a `git fetch` failure while checking an analysis-labelled
    branch is neither "0-commit success" nor "commits pushed, fall
    through" — it's no evidence at all. Must wait for the next poll."""
    action = step(
        state(
            work_aid="w1",
            work_status="done",
            work_branch="issue-2132-diagnose",
            issue_labels=("deliverable:analysis",),
        ),
        verifier=FakeVerifier(has_commits=None),
    )
    assert action.kind == WAIT
    assert not action.is_exit


def test_analysis_deliverable_done_with_no_branch_at_all_succeeds():
    """Same as above when the reap never captured a branch name at all
    (e.g. the worktree was already gone) — `not state.work_branch` alone
    must be enough to take the analysis-deliverable exit, without ever
    calling `verifier.branch_has_commits` on an empty branch."""
    verifier = FakeVerifier(has_commits=True)
    action = step(
        state(
            work_aid="w1",
            work_status="done",
            work_branch="",
            issue_labels=("deliverable:analysis",),
        ),
        verifier=verifier,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_OK
    assert verifier.commits_calls == 0


def test_analysis_deliverable_done_with_commits_falls_through_unchanged():
    """The label describes the common case, not a hard rule: a
    `deliverable:analysis` issue whose worker DID push commits must reach
    the ordinary Test/Review/Merge pipeline exactly like any other done
    row, not the analysis short-circuit."""
    action = step(
        done_work(work_test_state="", issue_labels=("deliverable:analysis",)),
        verifier=FakeVerifier(has_commits=True),
    )
    assert action.kind == WAIT  # waiting on coord to dispatch the Test stage


def test_unlabelled_done_with_no_commits_is_unaffected_by_2188():
    """#2188 acceptance: an ordinary (unlabelled) issue must be completely
    unaffected by the analysis-deliverable short-circuit — `coord.agent.
    AgentServer._reap` never puts an unlabelled 0-commit work row on
    `done` in the first place (it stays `advisory`, covered by the tests
    above), but this guards `decide()`'s own logic in case a `done` row
    with no branch/commits reaches it some other way."""
    action = step(
        state(work_aid="w1", work_status="done", work_branch=""),
        verifier=FakeVerifier(has_commits=False),
    )
    assert action.is_exit
    assert "no branch" in action.message
    assert "ANALYSIS" not in action.message


# ═══════════════════════════════════════════════════════════════════════════
# the TEST gate
# ═══════════════════════════════════════════════════════════════════════════


def done_work(**kw) -> IssueState:
    base = dict(work_aid="w1", work_status="done", work_branch="issue-1392-x")
    base.update(kw)
    return state(**base)


# ═══════════════════════════════════════════════════════════════════════════
# #3672: turn-ceiling continuation is a resume, not a failure
# ═══════════════════════════════════════════════════════════════════════════


def test_parse_continuation_marker_extracts_handoff_text():
    summary = (
        "Implemented most of the parser.\n\n"
        "CONTINUATION: tests pass; still need to wire the CLI flag."
    )
    assert (
        parse_continuation_marker(summary)
        == "tests pass; still need to wire the CLI flag."
    )


def test_parse_continuation_marker_returns_none_without_a_marker():
    assert parse_continuation_marker("Finished everything, all tests pass.") is None
    assert parse_continuation_marker(None) is None
    assert parse_continuation_marker("") is None


def test_parse_continuation_marker_picks_the_last_occurrence():
    summary = (
        "CONTINUATION: first draft, incomplete.\n"
        "Actually finished the rest.\n"
        "CONTINUATION: final handoff — just the docs remain."
    )
    assert (
        parse_continuation_marker(summary) == "final handoff — just the docs remain."
    )


def test_is_turn_ceiling_continuation_requires_marker_and_turn_floor():
    """Both the explicit self-report AND the turn floor must hold (#3672) —
    neither alone is enough: a short leg that merely pastes the marker word
    into unrelated prose must not be mistaken for a real checkpoint, and a
    long-but-genuinely-finished leg (no marker) must not be mistaken for an
    incomplete one just because it ran a lot of turns."""
    marker_text = "CONTINUATION: ran out of room, tests still need fixtures."

    # Both signals present -> continuation.
    assert is_turn_ceiling_continuation(num_turns=160, completion_text=marker_text)
    # At the exact floor -> still continuation (">=", not ">").
    assert is_turn_ceiling_continuation(num_turns=150, completion_text=marker_text)

    # Marker present, but turns below the ceiling -> not a continuation.
    assert not is_turn_ceiling_continuation(num_turns=5, completion_text=marker_text)

    # Turns at/past the ceiling, but no marker -> a genuinely long finish,
    # not a continuation.
    assert not is_turn_ceiling_continuation(
        num_turns=300, completion_text="Finished everything, all tests pass."
    )
    assert not is_turn_ceiling_continuation(num_turns=300, completion_text=None)

    # num_turns=None ("never measured") must not be read as "turns is huge".
    assert not is_turn_ceiling_continuation(num_turns=None, completion_text=marker_text)


def test_decide_treats_turn_ceiling_continuation_as_a_resume_not_a_fix_round():
    """A `done` work row that checkpointed at the turn ceiling with commits
    pushed dispatches a fresh leg (the same `coord assign` the
    `refused_policy`-stale bypass already makes) instead of falling into the
    Test/Review machinery — and, critically, never touches `fix_rounds` or
    `work_retries`: those are ONLY spent inside the Test-failed/Review
    request-changes branches, which this never reaches."""
    counters = DriveCounters()
    s = done_work(
        work_num_turns=160,
        work_completion_summary=(
            "### Summary\n"
            "Committed and pushed the parser rewrite.\n\n"
            "CONTINUATION: tests pass; still need to wire the CLI flag."
        ),
    )
    action = step(s, counters=counters)

    assert action.kind == RUN
    assert action.command[0] == "assign"
    assert action.audit_event is not None
    event_type, summary, details = action.audit_event
    assert event_type == "turn_ceiling_continuation"
    assert "w1" in summary
    assert details["continued_assignment_id"] == "w1"
    assert details["num_turns"] == 160
    assert any("turn ceiling" in w for w in action.warnings)

    # The whole point (#3672): this must not spend either retry budget.
    assert counters.fix_rounds == 0
    assert counters.work_retries == 0


def test_decide_does_not_treat_an_ordinary_done_leg_as_a_continuation():
    """No `CONTINUATION:` marker at all -> falls through unchanged to the
    ordinary Test-gate machinery (a bare WAIT, matching
    ``test_non_oracle_drive_never_touches_the_trust_gate`` above) regardless
    of how many turns the leg took."""
    s = done_work(work_num_turns=300, work_test_state="", work_completion_summary=None)
    action = step(s)
    assert action.kind == WAIT
    assert action.command == ()


def test_decide_does_not_treat_a_short_leg_mentioning_the_marker_as_continuation():
    """A leg that merely discusses the marker in passing (well under the
    turn ceiling) must not be misread as a real checkpoint — the turn floor
    in `is_turn_ceiling_continuation` exists exactly for this."""
    s = done_work(
        work_num_turns=5,
        work_test_state="",
        work_completion_summary="CONTINUATION: this is just an example in my commit message.",
    )
    action = step(s)
    assert action.kind == WAIT
    assert action.command == ()


# ═══════════════════════════════════════════════════════════════════════════
# #3246/#3275: epic-decompose's steps 2/3, coordinator-side
# ═══════════════════════════════════════════════════════════════════════════
#
# `EPIC_DECOMPOSE_CONTRACT` used to ask the worker to queue the first batch
# of newly-filed children and re-queue the epic behind them — and across the
# only two legs that have ever run, that worked exactly once
# (claude-coordinator#3230); the other (#3226) reported both steps done and
# neither queue row ever existed. These tests cover the coordinator-side
# replacement: `_epic_decompose_batch` (pure planner over a fetched
# snapshot) and its wiring into `decide()`.
#
# #3275: claude-coordinator#3261 showed the "re-queue the epic behind the
# last child" half of that plan is a guaranteed dependency cycle, not a
# predictor false positive — the epic's own PR implements the first slice,
# so #2247's overlap predictor correctly chains a duplicate-slice child
# `--after` the epic, and re-queueing the epic `--after` that same child
# then closes the loop every time. The fix removes that half entirely: the
# batch now chains BEHIND the epic (first child `--after` the epic, not
# `--after` nothing) and the planner never touches the epic's own queue row.

EPIC = 3230
CHILD_A = 3232
CHILD_B = 3233
CHILD_C = 3234


def epic_done_work(**kw) -> IssueState:
    base = dict(
        work_aid="w1",
        work_status="done",
        work_branch="issue-3230-x",
        work_type=EPIC_DECOMPOSE_TYPE,
        issue=EPIC,
    )
    base.update(kw)
    return state(**base)


class TestEpicDecomposeBatchPlanner:
    """`_epic_decompose_batch` — pure, no network, asserts directly on the
    snapshot -> Action mapping."""

    def test_no_children_is_a_noop(self) -> None:
        """Step 1 (decompose) filing zero children is a DIFFERENT defect
        than the one #3246 closes — nothing to queue, so this function
        stays out of the way rather than guessing or dying."""
        snap = EpicChecklistSnapshot(children=(), queued_keys=frozenset(), epic_after=())
        assert _epic_decompose_batch(state(repo="r", issue=EPIC), snap) is None

    def test_first_unqueued_child_chains_after_the_epic(self) -> None:
        """#3275: the first batch child chains `--after` the EPIC, not
        nothing — the epic's own PR implements the slice this checklist
        builds on, so it must land first. `--reject-after` rides along so
        #2247's own predictor can never independently re-derive the reverse
        edge that deadlocked claude-coordinator#3261."""
        snap = EpicChecklistSnapshot(
            children=(EpicChildStatus(CHILD_A),),
            queued_keys=frozenset(),
            epic_after=(),
        )
        action = _epic_decompose_batch(state(repo="r", issue=EPIC), snap)
        assert action is not None
        assert action.command == (
            "drive-queue", "add", "r", str(CHILD_A),
            "--after", entry_key("r", EPIC),
            "--reject-after", entry_key("r", EPIC),
        )

    def test_second_child_chains_after_the_first(self) -> None:
        """The first child is already queued (a previous poll's action) —
        the next call must queue the second one chained behind IT, not
        behind the epic directly (and not re-queue the first)."""
        snap = EpicChecklistSnapshot(
            children=(EpicChildStatus(CHILD_A), EpicChildStatus(CHILD_B)),
            queued_keys=frozenset({entry_key("r", CHILD_A)}),
            epic_after=(),
        )
        action = _epic_decompose_batch(state(repo="r", issue=EPIC), snap)
        assert action is not None
        assert action.command == (
            "drive-queue", "add", "r", str(CHILD_B),
            "--after", entry_key("r", CHILD_A),
            "--reject-after", entry_key("r", EPIC),
        )

    def test_batch_fully_queued_is_a_noop(self) -> None:
        """#3275: once every batch child is queued there is nothing left to
        do — the epic's own queue row is never touched. The old plan's
        "re-queue the epic behind the last child" step is gone entirely,
        not merely reordered: that step is what turned #2247's (correct)
        `--after` from the first child onto the epic into a 2-cycle."""
        snap = EpicChecklistSnapshot(
            children=(EpicChildStatus(CHILD_A), EpicChildStatus(CHILD_B)),
            queued_keys=frozenset({entry_key("r", CHILD_A), entry_key("r", CHILD_B)}),
            epic_after=(),
        )
        assert _epic_decompose_batch(state(repo="r", issue=EPIC), snap) is None

    def test_everything_already_done_is_a_noop_regardless_of_epic_after(self) -> None:
        """Batch fully queued — nothing left to do, whether or not the
        epic's own queue row happens to carry an `after=` from some other
        source; the planner no longer reads that field at all (#3275)."""
        snap = EpicChecklistSnapshot(
            children=(EpicChildStatus(CHILD_A), EpicChildStatus(CHILD_B)),
            queued_keys=frozenset({entry_key("r", CHILD_A), entry_key("r", CHILD_B)}),
            epic_after=(entry_key("r", CHILD_B),),
        )
        assert _epic_decompose_batch(state(repo="r", issue=EPIC), snap) is None

    def test_closed_child_is_excluded_from_the_batch(self) -> None:
        """A child already closed (e.g. #1057/#1061-shaped: an existing
        issue adopted rather than re-filed, already done) never gets
        queued — there is nothing left to do for it."""
        snap = EpicChecklistSnapshot(
            children=(EpicChildStatus(CHILD_A, closed=True), EpicChildStatus(CHILD_B)),
            queued_keys=frozenset(),
            epic_after=(),
        )
        action = _epic_decompose_batch(state(repo="r", issue=EPIC), snap)
        assert action is not None
        # CHILD_B is first in the (closed-filtered) batch, so it chains
        # after the EPIC, same as any other first-in-batch child.
        assert action.command == (
            "drive-queue", "add", "r", str(CHILD_B),
            "--after", entry_key("r", EPIC),
            "--reject-after", entry_key("r", EPIC),
        )

    def test_child_blocked_on_an_open_dependency_is_skipped(self) -> None:
        """The claude-coordinator#3230 shape: an epic author marks a child
        conditional via `{after: #N}` onto something not yet closed — the
        SAME mechanism `ready_frontier` already respects — rather than this
        function ever having to parse free-form epic prose to find it."""
        snap = EpicChecklistSnapshot(
            children=(
                EpicChildStatus(CHILD_A),
                EpicChildStatus(CHILD_B, after=(9999,)),  # #9999 still open
                EpicChildStatus(CHILD_C),
            ),
            queued_keys=frozenset({entry_key("r", CHILD_A)}),
            epic_after=(),
        )
        action = _epic_decompose_batch(state(repo="r", issue=EPIC), snap)
        assert action is not None
        # CHILD_B is blocked, so CHILD_C is next after CHILD_A, not CHILD_B.
        assert action.command == (
            "drive-queue", "add", "r", str(CHILD_C),
            "--after", entry_key("r", CHILD_A),
            "--reject-after", entry_key("r", EPIC),
        )

    def test_blocked_child_becomes_eligible_once_its_dependency_closes(self) -> None:
        snap = EpicChecklistSnapshot(
            children=(EpicChildStatus(CHILD_A, after=(9999,)),),
            queued_keys=frozenset(),
            epic_after=(),
        )
        assert _epic_decompose_batch(state(repo="r", issue=EPIC), snap) is None

        snap_closed = EpicChecklistSnapshot(
            children=(
                EpicChildStatus(9999, closed=True),
                EpicChildStatus(CHILD_A, after=(9999,)),
            ),
            queued_keys=frozenset({entry_key("r", 9999)}),
            epic_after=(),
        )
        action = _epic_decompose_batch(state(repo="r", issue=EPIC), snap_closed)
        assert action is not None
        assert action.command == (
            "drive-queue", "add", "r", str(CHILD_A),
            "--after", entry_key("r", EPIC),
            "--reject-after", entry_key("r", EPIC),
        )

    def test_batch_is_capped_at_six(self) -> None:
        """With the whole eligible batch already queued, there is nothing
        left to do — the cap is never exceeded by chasing a 7th child, and
        (#3275) there is no epic re-queue step left to fall into either."""
        children = tuple(EpicChildStatus(3000 + i) for i in range(9))
        assert len(children) > _EPIC_DECOMPOSE_BATCH_SIZE
        queued = frozenset(
            entry_key("r", c.issue_number) for c in children[:_EPIC_DECOMPOSE_BATCH_SIZE]
        )
        snap = EpicChecklistSnapshot(children=children, queued_keys=queued, epic_after=())
        assert _epic_decompose_batch(state(repo="r", issue=EPIC), snap) is None

    def test_batch_cap_leaves_the_seventh_child_unqueued(self) -> None:
        """Only the first five of nine eligible children are queued — the
        6th (last slot in the batch) must be next, chained behind the 5th;
        the 7th (outside the cap) must never be reached."""
        children = tuple(EpicChildStatus(3000 + i) for i in range(9))
        cap = _EPIC_DECOMPOSE_BATCH_SIZE
        queued = frozenset(entry_key("r", c.issue_number) for c in children[: cap - 1])
        snap = EpicChecklistSnapshot(children=children, queued_keys=queued, epic_after=())
        action = _epic_decompose_batch(state(repo="r", issue=EPIC), snap)
        assert action is not None
        sixth = children[cap - 1].issue_number
        fifth = children[cap - 2].issue_number
        assert action.command == (
            "drive-queue", "add", "r", str(sixth),
            "--after", entry_key("r", fifth),
            "--reject-after", entry_key("r", EPIC),
        )


class TestEpicDecomposeFollowupWiring:
    """Integration through `decide()`/`step()` — the type gate, the
    fetch-failure wait, and the plain-`work` no-op."""

    def test_plain_work_never_calls_the_snapshot_fetch(self) -> None:
        """The overwhelming majority of rows are `type="work"` — the
        snapshot fetch (a live GitHub + drive-queue read) must never even
        run for them."""
        verifier = FakeVerifier(epic_snapshot=None)
        action = step(done_work(work_test_state=""), verifier=verifier)
        assert verifier.epic_snapshot_calls == 0
        assert action.kind == WAIT  # unaffected: normal Test-stage wait

    def test_snapshot_fetch_failure_waits_instead_of_guessing(self) -> None:
        verifier = FakeVerifier(epic_snapshot=None)
        action = step(epic_done_work(work_test_state=""), verifier=verifier)
        assert action.kind == WAIT
        assert "#3246" in action.label

    def test_pending_batch_item_short_circuits_the_test_gate(self) -> None:
        """While the batch is still being queued, `decide()` must hand back
        THAT `coord drive-queue add`, not fall through to whatever the Test
        gate would otherwise do."""
        snap = EpicChecklistSnapshot(
            children=(EpicChildStatus(CHILD_A),),
            queued_keys=frozenset(),
            epic_after=(),
        )
        verifier = FakeVerifier(epic_snapshot=snap)
        action = step(epic_done_work(work_test_state=""), verifier=verifier)
        assert action.kind == RUN
        assert action.command == (
            "drive-queue", "add", REPO, str(CHILD_A),
            "--after", entry_key(REPO, EPIC),
            "--reject-after", entry_key(REPO, EPIC),
        )

    def test_fully_satisfied_batch_falls_through_to_the_test_gate(self) -> None:
        """Nothing left to queue — must behave byte-identically to a plain
        `work` done row reaching the same point. #3275: the epic's own
        `epic_after` is irrelevant now — the planner never reads it."""
        snap = EpicChecklistSnapshot(
            children=(EpicChildStatus(CHILD_A),),
            queued_keys=frozenset({entry_key(REPO, CHILD_A)}),
            epic_after=(),
        )
        verifier = FakeVerifier(epic_snapshot=snap)
        action = step(epic_done_work(work_test_state=""), verifier=verifier)
        assert action.kind == WAIT  # same as test_non_oracle_drive_never_touches_the_trust_gate


# ── #2199: the oracle-loop TRUST GATE (`_decide_acceptance_gate`) ──────────
#
# Before #2199 nothing ever called `coord acceptance record` — an issue
# driven end-to-end by `coord drive` completed with `acceptance_state =
# None` forever, so `_maybe_clear_expected_red` could never clear
# (quadraui#542). These tests are the call site: it must fire between the
# dead-end predicate and the Test gate, run EXTERNALLY (this process, not
# the worker's), block (not warn) on a genuinely failed verdict, and never
# fire at all for an issue that opted out of the sealed suite.

TRUST_GATE_SHA = "deadbeef" * 5  # FakeVerifier's own default head_sha


def test_non_oracle_drive_never_touches_the_trust_gate():
    """`oracle=None` — every pre-#2199 call site — behaves byte-identically:
    straight through to the Test gate, `coord acceptance record` never
    dispatched, the SHA never even resolved."""
    verifier = FakeVerifier()
    action = step(done_work(work_test_state=""), verifier=verifier)
    assert action.kind == WAIT
    assert action.command == ()
    assert verifier.head_sha_calls == 0


def test_oracle_inactive_never_touches_the_trust_gate():
    """`oracle.active=False` (no driver, no milestone, `--no-acceptance`) —
    same as `oracle=None`."""
    verifier = FakeVerifier()
    oracle = OracleDecision(False, "no driver configured — normal drive")
    action = step(done_work(work_test_state=""), oracle=oracle, verifier=verifier)
    assert action.kind == WAIT
    assert action.command == ()
    assert verifier.head_sha_calls == 0


def test_oracle_active_but_issue_exempt_skips_the_gate():
    """`manifest.exempt`/`oracle:exempt` — #2199 acceptance criterion:
    exempt issues must not acquire a new blocking gate. Falls straight
    through to Test; `coord acceptance record` is never dispatched because
    there is no sealed slice for it to re-run."""
    verifier = FakeVerifier()
    oracle = OracleDecision(
        True, "ORACLE DRIVE", tracking_issue=1120, issue_exempt=True,
    )
    action = step(done_work(work_test_state=""), oracle=oracle, verifier=verifier)
    assert action.kind == WAIT
    assert action.command == ()
    assert verifier.head_sha_calls == 0


def test_oracle_active_dispatches_the_trust_gate_when_no_verdict_recorded():
    counters = DriveCounters()
    verifier = FakeVerifier(head_sha=TRUST_GATE_SHA)
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(
        done_work(work_test_state=""), oracle=oracle, verifier=verifier,
        counters=counters,
    )
    assert action.command == (
        "acceptance", "record", "--repo", REPO, "--issue", str(ISSUE),
        "--sha", TRUST_GATE_SHA,
    )
    # #2199: a red verdict must not crash the whole drive — see
    # `_decide_acceptance_gate`'s docstring for why this specific RUN
    # action is the one exception to the die-on-nonzero default.
    assert action.on_error == "warn"
    assert counters.acceptance_gate_attempts == 1


def test_trust_gate_passed_for_current_sha_falls_through_to_test():
    verifier = FakeVerifier(head_sha=TRUST_GATE_SHA)
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    s = done_work(
        work_test_state="",
        work_acceptance_state="passed",
        work_acceptance_sha=TRUST_GATE_SHA,
    )
    action = step(s, oracle=oracle, verifier=verifier)
    # Falls through to the REAL Test gate: work_test_state == "" waits for
    # coord's own dispatch, exactly like the non-oracle case.
    assert action.kind == WAIT
    assert action.command == ()


def test_trust_gate_failed_for_current_sha_loops_through_coord_fix():
    """#2199 acceptance: 'a failed trust gate must block, not warn ... at
    the same place a failed Test verdict does' — the SAME bounded fix-round
    loop `_decide_test` uses for a failed test."""
    counters = DriveCounters()
    verifier = FakeVerifier(head_sha=TRUST_GATE_SHA)
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    s = done_work(
        work_acceptance_state="failed",
        work_acceptance_sha=TRUST_GATE_SHA,
        work_acceptance_reason="2/4 acceptance red",
    )
    action = step(s, oracle=oracle, verifier=verifier, counters=counters)
    assert action.command == ("fix", "w1")
    assert counters.fix_rounds == 1


def test_trust_gate_fix_loop_is_bounded_by_max_fix_rounds():
    counters = DriveCounters()
    verifier = FakeVerifier(head_sha=TRUST_GATE_SHA)
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    opts = DriveOptions(machine="precision", max_fix_rounds=1)
    s = done_work(
        work_acceptance_state="failed",
        work_acceptance_sha=TRUST_GATE_SHA,
        work_acceptance_reason="2/4 acceptance red",
    )
    first = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert first.command == ("fix", "w1")
    exhausted = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert exhausted.is_exit
    assert exhausted.exit_code == EXIT_TERMINAL_FAILURE
    assert "after 1 fix round(s)" in exhausted.message
    assert "2/4 acceptance red" in exhausted.message


def test_trust_gate_reruns_record_against_a_fresh_sha_after_a_fix_round():
    """New commits landed (a fix round, a rebase) since the last recorded
    verdict — re-dispatch against the CURRENT sha, not the stale one that
    verdict was for (mirrors `review_head_sha` staleness detection)."""
    verifier = FakeVerifier(head_sha=TRUST_GATE_SHA)
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    s = done_work(
        work_acceptance_state="passed",
        work_acceptance_sha="stalestalestalestalestalestalestalestale",
    )
    action = step(s, oracle=oracle, verifier=verifier)
    assert action.command == (
        "acceptance", "record", "--repo", REPO, "--issue", str(ISSUE),
        "--sha", TRUST_GATE_SHA,
    )


def test_trust_gate_waits_when_the_sha_cannot_be_resolved():
    """GitHub unreachable or the branch vanished between polls — retry
    next poll rather than blocking a whole drive run on a transient
    lookup."""
    verifier = FakeVerifier(head_sha=None)
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(done_work(), oracle=oracle, verifier=verifier)
    assert action.kind == WAIT
    assert action.command == ()


def test_trust_gate_dispatch_attempts_are_bounded_by_max_work_retries():
    """A `coord acceptance record` that keeps erroring out before ever
    recording a verdict (broken checkout, driver crash) must reach a named
    terminal failure instead of re-running a full worktree + suite
    invocation every poll forever."""
    counters = DriveCounters()
    verifier = FakeVerifier(head_sha=TRUST_GATE_SHA)
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = done_work(work_test_state="")

    first = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert first.command[:2] == ("acceptance", "record")
    exhausted = step(s, opts, oracle=oracle, verifier=verifier, counters=counters)
    assert exhausted.is_exit
    assert exhausted.exit_code == EXIT_TERMINAL_FAILURE
    assert "never produced a verdict" in exhausted.message


def test_trust_gate_attempts_reset_for_a_fresh_sha_after_a_fix_round():
    """#2199 review (blocking finding 1): `acceptance_gate_attempts` must be
    scoped to ONE sha, not a lifetime total shared across every sha a drive
    ever sees. With default `opts` (`max_work_retries=1`), sharing one
    un-reset counter meant the legitimate SECOND dispatch — for the FRESH
    sha a fix round just pushed — inherited the first sha's already-spent
    budget and died immediately with a false "environment broken"
    diagnosis, even though the trust gate was working exactly as designed.
    This is quadraui#542's actual shape: one fix round, then this."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision")  # max_work_retries defaults to 1
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)

    sha1 = "a" * 40
    first = step(
        done_work(work_test_state=""), opts, oracle=oracle,
        verifier=FakeVerifier(head_sha=sha1), counters=counters,
    )
    assert first.command == (
        "acceptance", "record", "--repo", REPO, "--issue", str(ISSUE),
        "--sha", sha1,
    )
    assert counters.acceptance_gate_attempts == 1

    # A failed verdict recorded at sha1 spends the SHARED fix_rounds budget
    # (not acceptance_gate_attempts) and dispatches `coord fix`.
    s_failed = done_work(
        work_acceptance_state="failed", work_acceptance_sha=sha1,
        work_acceptance_reason="2/4 acceptance red",
    )
    fix = step(
        s_failed, opts, oracle=oracle, verifier=FakeVerifier(head_sha=sha1),
        counters=counters,
    )
    assert fix.command == ("fix", "w1")
    assert counters.fix_rounds == 1

    # coord fix pushed a new commit -> a fresh sha. The next poll must
    # dispatch `coord acceptance record` against it — NOT die claiming the
    # trust gate "never produced a verdict" — even though
    # acceptance_gate_attempts already sat at opts.max_work_retries (1)
    # from sha1's dispatch above.
    sha2 = "b" * 40
    second = step(
        done_work(work_test_state=""), opts, oracle=oracle,
        verifier=FakeVerifier(head_sha=sha2), counters=counters,
    )
    assert second.command == (
        "acceptance", "record", "--repo", REPO, "--issue", str(ISSUE),
        "--sha", sha2,
    )
    assert counters.acceptance_gate_attempts == 1
    assert counters.acceptance_gate_attempts_sha == sha2


def test_trust_gate_still_bounded_by_max_work_retries_for_the_same_sha():
    """The reset above must not turn the budget into an unbounded retry —
    two consecutive dispatch attempts for the SAME sha (never advancing to
    failed/passed) still exhausts `opts.max_work_retries` and dies."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    s = done_work(work_test_state="")

    first = step(s, opts, oracle=oracle, verifier=FakeVerifier(head_sha=TRUST_GATE_SHA), counters=counters)
    assert first.command[:2] == ("acceptance", "record")
    exhausted = step(s, opts, oracle=oracle, verifier=FakeVerifier(head_sha=TRUST_GATE_SHA), counters=counters)
    assert exhausted.is_exit
    assert exhausted.exit_code == EXIT_TERMINAL_FAILURE
    assert "never produced a verdict" in exhausted.message


# ── #2199 review (blocking finding 3): --for-path resolution for the gate ──


def test_trust_gate_appends_for_path_when_the_gate_checker_resolves_one():
    """A ROUTED repo's `coord acceptance record` hard-refuses with no
    --for-path (coord.commands.acceptance._resolve_driver's "no route
    matched") — the trust gate must resolve and pass it, exactly like
    `_decide_acceptance_author` already does, not dispatch blind."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    checker = FakeGateChecker(for_path="tui/**")
    action = step(
        done_work(work_test_state="", milestone_number=38), oracle=oracle,
        verifier=FakeVerifier(head_sha=TRUST_GATE_SHA), gate_checker=checker,
    )
    assert action.command == (
        "acceptance", "record", "--repo", REPO, "--issue", str(ISSUE),
        "--sha", TRUST_GATE_SHA, "--for-path", "tui/**",
    )
    assert checker.for_path_calls == [(REPO, 38)]


def test_trust_gate_omits_for_path_for_an_unrouted_repo():
    """resolve_for_path() returning None means "no --for-path needed" —
    command is unchanged from before this fix."""
    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    action = step(
        done_work(work_test_state=""), oracle=oracle,
        verifier=FakeVerifier(head_sha=TRUST_GATE_SHA), gate_checker=FakeGateChecker(),
    )
    assert action.command == (
        "acceptance", "record", "--repo", REPO, "--issue", str(ISSUE),
        "--sha", TRUST_GATE_SHA,
    )


def test_trust_gate_dies_when_for_path_cannot_be_resolved():
    """An ambiguous/unresolvable routed config must report and stop — not
    dispatch a `coord acceptance record` the CLI will reject anyway
    (coord.acceptance.ForPathResolutionError)."""
    from coord.acceptance import ForPathResolutionError

    oracle = OracleDecision(True, "ORACLE DRIVE", tracking_issue=1120)
    checker = FakeGateChecker(
        for_path_error=ForPathResolutionError("no route matched")
    )
    action = step(
        done_work(work_test_state=""), oracle=oracle,
        verifier=FakeVerifier(head_sha=TRUST_GATE_SHA), gate_checker=checker,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "no route matched" in action.message


def test_no_test_verdict_yet_waits_for_coord_to_dispatch_the_stage():
    """#1426: coord's own dispatch_pending_smoke runs the Test stage. Two
    drivers racing to dispatch the same thing is the #476/#477 incident."""
    action = step(done_work(work_test_state=""))
    assert action.kind == WAIT
    assert action.command == ()


def test_resuming_on_an_existing_pr_with_no_test_or_review_recorded_never_redispatches_work():
    """#3539: the exact quadraui#1109/PR#1253 shape, pinned at `decide()`
    itself — a `coord drive-queue add` the #2377/#3539 guard now ACCEPTS
    (CI green, but neither Test nor Review ever recorded) resumes by
    launching `coord drive` on this same (repo, issue) again. The guard's
    whole premise that this can only ever run the missing stage(s) forward,
    never restart Work, rests on `decide()` branching on `state.work_aid`
    alone (see its own `if not state.work_aid:` dispatch-work arm) — this
    pins that: a `work_aid`-bearing, branch-bearing, `done` state with BOTH
    gates unrecorded must wait for the Test stage, never re-dispatch Work."""
    action = step(done_work(work_test_state=""))
    assert action.kind == WAIT
    assert action.command == ()
    assert not action.label.startswith("WORK:")


def test_skip_test_records_the_verdict_through_the_test_cli():
    """The CLI, never record_test_verdict() — see #1384."""
    action = step(done_work(), DriveOptions(machine="precision", skip_test=True))
    assert action.command == (
        "test", "--skipped", "--reason", "coord drive --skip-test", "w1",
    )
    assert action.sleep_after == 5.0


def test_a_running_test_stage_just_waits():
    action = step(done_work(work_test_state="running"))
    assert action.kind == WAIT


def test_a_running_test_stage_with_no_smoke_child_still_just_waits():
    """A plain in-flight Test stage (smoke child still running, or none
    dispatched yet) is not the #1605 contradiction — must not be confused
    with a stranded one."""
    action = step(done_work(work_test_state="running", smoke_aid="s1", smoke_status="running"))
    assert action.kind == WAIT


def test_stuck_test_state_with_a_terminal_smoke_child_is_actionable_not_a_loop():
    """#1605: the Test-stage CHILD assignment (`type="smoke"`) already
    finished FAILED (a dead agent, a killed process group, a terminal API
    error — the #1598 incident's exact shape) but `test_state` was never
    resolved off it — stuck at `"running"` forever. Before this, `_decide_test`
    only ever looked at `work_test_state` and returned an unbounded `_wait()`
    here, which is exactly how #1598 polled a phantom Test stage for 2.5
    hours against three idle machines. This must terminate the drive loop
    with an actionable message instead."""
    action = step(done_work(
        work_test_state="running",
        smoke_aid="smoke-1605",
        smoke_status="failed",
        smoke_failure_reason="api_error: aborted_streaming",
    ))
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "smoke-1605" in action.message
    assert "api_error: aborted_streaming" in action.message
    assert "coord diagnose" in action.message


def test_stuck_test_state_with_a_cancelled_smoke_child_is_also_actionable():
    action = step(done_work(
        work_test_state="running", smoke_aid="smoke-2", smoke_status="cancelled",
    ))
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE


def test_a_done_smoke_child_with_lagging_test_state_still_just_waits():
    """A fresh `done` smoke completion has an expected, bounded propagation
    lag before `coord notify` records its verdict on the parent — that is
    NOT the #1605 bug and must not trip the contradiction check."""
    action = step(done_work(
        work_test_state="running", smoke_aid="smoke-3", smoke_status="done",
    ))
    assert action.kind == WAIT


def test_a_failed_test_retries_once_before_fix_round():
    """#3714: the first test failure at a given SHA retries the test stage
    via ``coord diagnose --stage test --reset`` before consuming a fix round."""
    counters = DriveCounters()
    s = done_work(work_test_state="failed", work_test_reason="3 failed")
    retry = step(s, counters=counters)
    assert retry.command[0] == "diagnose"
    assert "--reset" in retry.command
    assert counters.fix_rounds == 0

    # Second failure at the same SHA proceeds to the fix round.
    fix = step(s, counters=counters)
    assert fix.command == ("fix", "w1")
    assert counters.fix_rounds == 1
    assert "smoke_test" in fix.error_message
    assert fix.on_error == "die"


# ── #4093: gate the #3714 retry on the triage classifier's verdict ─────────


def test_a_flaky_triage_verdict_retries_once_before_fix_round():
    """#4093: an explicit ``flaky`` verdict behaves exactly like the
    no-verdict default — one retry, no fix round spent."""
    counters = DriveCounters()
    v = FakeVerifier(head_sha="aaa", triage_bucket="flaky")
    s = done_work(work_test_state="failed", work_test_reason="3 failed")

    retry = step(s, counters=counters, verifier=v)
    assert retry.command[0] == "diagnose"
    assert "--reset" in retry.command
    assert counters.fix_rounds == 0
    assert counters.test_retry_sha == "aaa"
    assert v.triage_test_failure_calls == 1


def test_a_substantive_triage_verdict_skips_the_retry():
    """#4093/#4095: quadraui#2992's shape — a compile error (or any other
    verdict that cannot change on an unmodified re-run) must not spend the
    #3714 retry; it goes straight to the fix round on the FIRST failure.

    #4096: the fix round itself now carries the SAME verdict into `coord
    fix --diagnosis ...`, mirroring the `mechanic-dispatch` arm's own
    verdict-to-CLI-options mapping."""
    counters = DriveCounters()
    v = FakeVerifier(head_sha="aaa", triage_bucket="substantive")
    s = done_work(work_test_state="failed", work_test_reason="error[E0063]: missing field")

    fix = step(s, counters=counters, verifier=v)
    assert fix.command == (
        "fix", "w1",
        "--diagnosis", "stub diagnosis for bucket=substantive",
        "--triage-confidence", "0.9",
    )
    assert counters.fix_rounds == 1
    # The one-shot latch is still recorded (at this SHA) even though no
    # retry Action was returned — a repeat `decide()` call before the fix
    # dispatch executes must not re-run the classifier.
    assert counters.test_retry_sha == "aaa"
    assert v.triage_test_failure_calls == 1
    assert "triage=substantive" in fix.label


def test_a_substantive_triage_verdict_carries_its_proposed_scope_into_the_fix_round():
    """#4096: `--proposed-file`/`--proposed-line-delta` are forwarded onto
    `coord fix` too, exactly like the `mechanic-dispatch` arm, when the
    verdict's own `proposed_scope` actually estimated one."""
    import coord.failure_triage as failure_triage

    counters = DriveCounters()
    verdict = failure_triage.TriageVerdict(
        bucket=failure_triage.BUCKET_SUBSTANTIVE,
        diagnosis="missing field on the Widget struct",
        repro_capability=None,
        proposed_scope=failure_triage.ProposedScope(
            files=("coord/widget.py",), estimated_line_delta=12,
        ),
        confidence=0.88,
        via="model",
    )
    v = FakeVerifier(head_sha="aaa", triage_verdict=verdict)
    s = done_work(work_test_state="failed", work_test_reason="error[E0063]: missing field")

    fix = step(s, counters=counters, verifier=v)
    assert fix.command == (
        "fix", "w1",
        "--diagnosis", "missing field on the Widget struct",
        "--triage-confidence", "0.88",
        "--proposed-file", "coord/widget.py",
        "--proposed-line-delta", "12",
    )
    assert counters.fix_rounds == 1


def test_no_triage_verdict_leaves_the_fix_round_command_unchanged():
    """No verdict available (the #4093 default) must not add anything onto
    `coord fix` — the pre-#4096 behaviour is preserved byte-for-byte."""
    counters = DriveCounters()
    s = done_work(work_test_state="failed", work_test_reason="3 failed")

    # First failure at this SHA spends the #3714 retry (no verdict at all).
    step(s, counters=counters)
    # Second failure at the same SHA proceeds to the fix round.
    fix = step(s, counters=counters)
    assert fix.command == ("fix", "w1")
    assert counters.fix_rounds == 1


# ── #4095: route the Test-failure edge on the triage verdict ───────────────


def test_a_mechanical_triage_verdict_dispatches_the_mechanic_leg():
    """#4095: `mechanical` routes to `coord mechanic-dispatch`, carrying the
    verdict's own diagnosis/confidence/via/repro-capability/proposed-scope —
    never a plain `coord fix`, and never spending the #3714 retry latch or
    a fix round on the FIRST failure at this SHA."""
    import coord.failure_triage as failure_triage

    counters = DriveCounters()
    verdict = failure_triage.TriageVerdict(
        bucket=failure_triage.BUCKET_MECHANICAL,
        diagnosis="ratchet off by one in tests/test_foo.py",
        repro_capability="windows",
        proposed_scope=failure_triage.ProposedScope(
            files=("tests/test_foo.py",), estimated_line_delta=1,
        ),
        confidence=0.95,
        via="model",
    )
    v = FakeVerifier(head_sha="aaa", triage_verdict=verdict)
    s = done_work(work_test_state="failed", work_test_reason="ratchet off by one")

    action = step(s, counters=counters, verifier=v)
    assert action.kind == RUN
    assert action.command == (
        "mechanic-dispatch", REPO, str(ISSUE), "aaa",
        "--diagnosis", "ratchet off by one in tests/test_foo.py",
        "--confidence", "0.95",
        "--via", "model",
        "--repro-capability", "windows",
        "--proposed-file", "tests/test_foo.py",
        "--proposed-line-delta", "1",
        "--evidence", "ratchet off by one",
    )
    assert action.on_error == "warn"
    assert counters.fix_rounds == 0
    assert counters.test_retry_sha == "aaa"
    assert "triage=mechanical" in action.label
    assert "ratchet off by one in tests/test_foo.py" in action.label


def test_a_mechanical_dispatch_carries_evidence_and_the_repo_test_command():
    """#4095 fix review: the mechanic leg's briefing is self-contradictory
    without BOTH the failure evidence and a bounded reproduce command — so
    `_decide_test` must forward `state.work_test_reason` as `--evidence` and
    `state.repo_test_command` (when configured) as `--failed-stage-command`,
    never drop either."""
    import coord.failure_triage as failure_triage

    counters = DriveCounters()
    verdict = failure_triage.TriageVerdict(
        bucket=failure_triage.BUCKET_MECHANICAL,
        diagnosis="off-by-one",
        repro_capability=None,
        proposed_scope=failure_triage.ProposedScope(),
        confidence=0.8,
        via="model",
    )
    v = FakeVerifier(head_sha="aaa", triage_verdict=verdict)
    s = done_work(
        work_test_state="failed",
        work_test_reason="FAILED tests/test_foo.py::test_bar - AssertionError",
        repo_test_command="pytest tests/test_foo.py",
    )

    action = step(s, counters=counters, verifier=v)
    assert action.kind == RUN
    assert "--evidence" in action.command
    idx = action.command.index("--evidence")
    assert action.command[idx + 1] == (
        "FAILED tests/test_foo.py::test_bar - AssertionError"
    )
    assert "--failed-stage-command" in action.command
    idx = action.command.index("--failed-stage-command")
    assert action.command[idx + 1] == "pytest tests/test_foo.py"


def test_a_declined_mechanic_leg_falls_back_to_an_ordinary_fix_round():
    """#4095: a decline (the CLI exits non-zero — tier off, no capable
    machine, budget already spent at this SHA, ...) is NOT fatal
    (`on_error="warn"`) — the next poll re-enters with the retry latch
    already set, so it falls straight through to an ordinary fix round."""
    counters = DriveCounters()
    v = FakeVerifier(head_sha="aaa", triage_bucket="mechanical")
    s = done_work(work_test_state="failed", work_test_reason="ratchet off by one")

    dispatch = step(s, counters=counters, verifier=v)
    assert dispatch.command[0] == "mechanic-dispatch"
    assert counters.fix_rounds == 0

    # Simulate the Driver warning on the decline (on_error="warn") and
    # polling again — nothing on the board changed, so `test_state` is
    # still "failed" at the same SHA.
    fix = step(s, counters=counters, verifier=v)
    assert fix.command == ("fix", "w1")
    assert counters.fix_rounds == 1
    # The classifier is not re-run a second time for the same SHA.
    assert v.triage_test_failure_calls == 1


def test_a_human_triage_verdict_stops_and_alerts_once():
    """#4095: `human` stops the row with the triage diagnosis as the
    reason (an `EXIT_ESCALATED` exit, same mechanism `_escalate_merge`
    uses to alert exactly once) — never a fix round re-briefing a worker on
    something only a human can decide."""
    import coord.failure_triage as failure_triage

    counters = DriveCounters()
    verdict = failure_triage.TriageVerdict(
        bucket=failure_triage.BUCKET_HUMAN,
        diagnosis="design disagreement: the spec itself is ambiguous",
        repro_capability=None,
        proposed_scope=failure_triage.ProposedScope(),
        confidence=0.9,
        via="model",
    )
    v = FakeVerifier(head_sha="aaa", triage_verdict=verdict)
    s = done_work(work_test_state="failed", work_test_reason="spec ambiguous")

    action = step(s, counters=counters, verifier=v)
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert action.command[:4] == ("escalate", "record", REPO, str(ISSUE))
    assert "--stage" in action.command
    idx = action.command.index("--stage")
    assert action.command[idx + 1] == "test"
    assert "design disagreement: the spec itself is ambiguous" in " ".join(action.command)
    assert "design disagreement: the spec itself is ambiguous" in action.message
    assert "triage=human" in action.message
    assert counters.fix_rounds == 0
    # #4095: the SAME diagnosis is also carried as `--annotate-test-reason`
    # so `escalate record` stamps it onto the work row's own `test_reason`
    # — `coord gates` then shows WHY without a second lookup.
    assert "--annotate-test-reason" in action.command
    idx = action.command.index("--annotate-test-reason")
    assert "design disagreement: the spec itself is ambiguous" in action.command[idx + 1]


def test_replay_quadraui_2992_reaches_review_with_one_mechanic_leg_no_fix_rounds():
    """#4095 acceptance: a replay of the quadraui#2992 sequence (an E0063
    compile error in macOS-only files plus a ratchet off-by-one, on a
    Windows-authored branch) — one triage-first Test failure, routed
    `mechanical`, reaches Review with zero fix rounds and zero #3714
    retries spent. The one Test fan-out and the one mechanic leg are each a
    single dispatch (the ORIGINAL Test run that produced this failure, and
    this `mechanic-dispatch` Action) — nothing here re-dispatches either."""
    import coord.failure_triage as failure_triage

    counters = DriveCounters()
    verdict = failure_triage.TriageVerdict(
        bucket=failure_triage.BUCKET_MECHANICAL,
        diagnosis="E0063 missing field in a macOS-only file, plus a ratchet off by one",
        repro_capability="mac",
        proposed_scope=failure_triage.ProposedScope(
            files=("tests/test_mac_native_driver.py",), estimated_line_delta=1,
        ),
        confidence=0.92,
        via="model",
    )
    v = FakeVerifier(head_sha="windows-sha", triage_verdict=verdict)
    s = done_work(
        work_test_state="failed",
        work_test_reason="error[E0063]: missing field `foo` — ratchet is off by one",
    )

    # The Test-stage fan-out that produced this failure already happened
    # (it's what populated `work_test_state="failed"` above) — this poll is
    # the triage-first REACTION to it, not a second fan-out.
    mechanic = step(s, counters=counters, verifier=v)
    assert mechanic.command[0] == "mechanic-dispatch"
    assert counters.fix_rounds == 0
    assert counters.test_retry_sha == "windows-sha"
    # One classifier call for this SHA, reused by the route above — never a
    # second, independent `triage_test_failure` run (#2096).
    assert v.triage_test_failure_calls == 1

    # The mechanic leg lands (a confirmed, scoped Test PASS on ITS OWN
    # work row — #4094's `mechanic_leg_verdict`) — from `coord drive`'s own
    # polling perspective, the board's winning work row now reads
    # `test_state="passed"` as a plain, ordinary green Test stage; nothing
    # in `coord.drive` needs to know it was mechanic-leg-scoped rather than
    # full-suite.
    s2 = done_work(work_test_state="passed")
    after = decide(s2, DriveOptions(machine="precision"), counters, v, machine="precision")
    # Same shape `test_a_passed_or_skipped_test_falls_through_to_the_review_
    # gate` asserts for a plain, non-triaged passed Test with no review row
    # yet: `WAIT` with an EMPTY command. A drive still parked at the Test
    # gate would have returned a RUN (another mechanic-dispatch/fix/retry)
    # here instead, so this is "Review, nothing to dispatch yet" — never
    # "Test, still failing".
    assert after.kind == WAIT
    assert after.command == ()
    assert counters.fix_rounds == 0


def test_no_triage_verdict_preserves_todays_unconditional_retry():
    """#4093: when the classifier has nothing to say (``None``), behaviour
    is byte-for-byte the pre-#4093 #3714 retry."""
    counters = DriveCounters()
    v = FakeVerifier(head_sha="aaa", triage_bucket=None)
    s = done_work(work_test_state="failed", work_test_reason="3 failed")

    retry = step(s, counters=counters, verifier=v)
    assert retry.command[0] == "diagnose"
    assert "--reset" in retry.command
    assert counters.fix_rounds == 0
    assert counters.test_retry_sha == "aaa"
    assert v.triage_test_failure_calls == 1


def test_an_infra_triage_verdict_retries_without_spending_the_latch():
    """#4093: an ``infra`` verdict retries like ``flaky``, but must NOT set
    ``test_retry_sha`` — an environmental hit deserves another retest, not
    a verdict charged against this SHA's one free #3714 retry. Uses a
    2-retry budget so the second retry (still within budget) is visibly
    distinct from the review-finding-2 exhaustion case below."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=2)
    v = FakeVerifier(head_sha="aaa", triage_bucket="infra")
    s = done_work(work_test_state="failed", work_test_reason="usage limit reached")

    retry = step(s, opts, counters=counters, verifier=v)
    assert retry.command[0] == "diagnose"
    assert "--reset" in retry.command
    assert counters.fix_rounds == 0
    assert counters.test_retry_sha == ""

    # A second failure at the SAME SHA retries AGAIN rather than proceeding
    # to the fix round, as long as triage keeps saying infra AND the
    # per-SHA infra budget (`opts.max_work_retries`) is not yet spent.
    retry_again = step(s, opts, counters=counters, verifier=v)
    assert retry_again.command[0] == "diagnose"
    assert counters.fix_rounds == 0
    assert counters.test_retry_sha == ""


def test_an_infra_triage_verdict_eventually_falls_through_to_fix_round():
    """#4093 review (blocking finding 2): the ``infra`` lane is NOT an
    unbounded re-test loop. Once its own per-SHA budget
    (``opts.max_work_retries``) is spent, a REPEATING ``infra`` verdict at
    the same SHA (a real multi-hour usage limit, a persistently UNMET
    capability, a model misclassification that keeps reproducing) falls
    through to the ordinary fix round instead of re-testing forever —
    making the `max_fix_rounds` `_die()` reachable again."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    v = FakeVerifier(head_sha="aaa", triage_bucket="infra")
    s = done_work(work_test_state="failed", work_test_reason="usage limit reached")

    retry = step(s, opts, counters=counters, verifier=v)
    assert retry.command[0] == "diagnose"
    assert counters.fix_rounds == 0
    assert counters.test_retry_sha == ""

    # Budget (1 retry) is now spent at this SHA. The SAME failure, still
    # classified `infra`, must stop re-testing and dispatch the fix round.
    fix = step(s, opts, counters=counters, verifier=v)
    assert fix.command == ("fix", "w1")
    assert counters.fix_rounds == 1
    assert counters.test_retry_sha == "aaa"

    # And a THIRD poll at the same SHA does not re-run the classifier or
    # re-enter the infra lane at all — `test_retry_sha` already matches this
    # SHA, so it goes straight back to dispatching a fix round (#3713's own
    # empty-fix-round undo fires first, since the branch still hasn't
    # advanced — net `fix_rounds` stays at 1, exactly like
    # `test_empty_fix_round_does_not_spend_the_budget` below).
    calls_before = v.triage_test_failure_calls
    fix_again = step(s, opts, counters=counters, verifier=v)
    assert fix_again.command == ("fix", "w1")
    assert counters.fix_rounds == 1
    assert v.triage_test_failure_calls == calls_before


# ── #4093 review (blocking finding 1): `GitMergeVerifier.triage_test_failure`
# itself, not just `FakeVerifier` — this is the seam the real fleet drives.


def test_git_merge_verifier_triage_test_failure_blank_reason_is_none(tmp_path):
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    s = state(work_test_reason="   ")
    assert verifier.triage_test_failure(s) is None


def test_git_merge_verifier_triage_test_failure_no_config_is_none(tmp_path, monkeypatch):
    """#4100: with no config at all (every real caller's `set_config` never
    ran — not the live fleet's shape, but the pre-opt-in-safe default
    regardless), the classifier must never even be called, never mind what
    it would have returned."""
    import coord.failure_triage as failure_triage

    calls = {"n": 0}

    def must_not_be_called(**_kw):
        calls["n"] += 1
        return failure_triage.TriageVerdict(
            bucket=failure_triage.BUCKET_SUBSTANTIVE,
            diagnosis="should never run",
            repro_capability=None,
            proposed_scope=failure_triage.ProposedScope(),
            confidence=0.9,
            via="model",
        )

    monkeypatch.setattr(failure_triage, "triage_failure", must_not_be_called)
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    s = state(work_test_reason="3 failed")
    assert verifier.triage_test_failure(s) is None
    assert calls["n"] == 0


def test_git_merge_verifier_triage_test_failure_repo_not_opted_in_is_none(
    tmp_path, monkeypatch
):
    """#4100/#4357: a config IS present and the fleet switch is armed, but
    THIS repo's own `board_doctor.triage` has been explicitly opted OUT
    — must behave exactly like "no config at all": the classifier never
    runs."""
    import coord.failure_triage as failure_triage

    calls = {"n": 0}

    def must_not_be_called(**_kw):
        calls["n"] += 1
        return failure_triage.TriageVerdict(
            bucket=failure_triage.BUCKET_SUBSTANTIVE,
            diagnosis="should never run",
            repro_capability=None,
            proposed_scope=failure_triage.ProposedScope(),
            confidence=0.9,
            via="model",
        )

    monkeypatch.setattr(failure_triage, "triage_failure", must_not_be_called)
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    cfg = make_config()
    cfg.repo(REPO).board_doctor.triage = False
    assert cfg.repo(REPO).board_doctor.triage is False
    verifier.set_config(cfg)
    s = state(work_test_reason="3 failed")
    assert verifier.triage_test_failure(s) is None
    assert calls["n"] == 0


def test_git_merge_verifier_triage_test_failure_fleet_kill_switch_is_none(
    tmp_path, monkeypatch
):
    """#4100: the repo opted in, but the fleet-wide `board_doctor.triage`
    kill switch is off — must still never reach the classifier."""
    import coord.failure_triage as failure_triage

    calls = {"n": 0}

    def must_not_be_called(**_kw):
        calls["n"] += 1
        return failure_triage.TriageVerdict(
            bucket=failure_triage.BUCKET_SUBSTANTIVE,
            diagnosis="should never run",
            repro_capability=None,
            proposed_scope=failure_triage.ProposedScope(),
            confidence=0.9,
            via="model",
        )

    monkeypatch.setattr(failure_triage, "triage_failure", must_not_be_called)
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    cfg = _config_with_triage_enabled()
    cfg.board_doctor.triage = False
    verifier.set_config(cfg)
    s = state(work_test_reason="3 failed")
    assert verifier.triage_test_failure(s) is None
    assert calls["n"] == 0


def test_git_merge_verifier_triage_test_failure_classifier_exception_is_none(
    tmp_path, monkeypatch
):
    """Classifier trouble (a raised exception from `triage_failure` itself)
    must never block drive — degrades to `None`, same as "nothing to
    classify"."""
    import coord.failure_triage as failure_triage

    def boom(**_kw):
        raise RuntimeError("claude binary not found")

    monkeypatch.setattr(failure_triage, "triage_failure", boom)
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    verifier.set_config(_config_with_triage_enabled())
    s = state(work_test_reason="3 failed")
    assert verifier.triage_test_failure(s) is None


@pytest.mark.parametrize("via", ["model:call_failed", "model:schema_error", "model:low_confidence"])
def test_git_merge_verifier_triage_test_failure_maps_degraded_verdict_to_none(
    tmp_path, monkeypatch, via
):
    """#4093 review (blocking finding 1): a classifier that is UNUSABLE
    (no ``claude`` on PATH, a timeout, a malformed reply, a low-confidence
    guess) returns `_fallback_substantive`'s sentinel — `bucket=
    "substantive"`, `confidence=0.0`. That sentinel is NOT a real verdict
    about the code and must map to `None` here, so `_decide_test` takes
    the "no verdict available" unconditional-retry arm instead of silently
    disabling #3714's retry on every usage-limit window / missing binary /
    low-confidence reply."""
    import coord.failure_triage as failure_triage

    def fake_triage_failure(**_kw):
        return failure_triage.TriageVerdict(
            bucket=failure_triage.BUCKET_SUBSTANTIVE,
            diagnosis="classifier unusable",
            repro_capability=None,
            proposed_scope=failure_triage.ProposedScope(),
            confidence=0.0,
            via=via,
        )

    monkeypatch.setattr(failure_triage, "triage_failure", fake_triage_failure)
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    verifier.set_config(_config_with_triage_enabled())
    s = state(work_test_reason="3 failed")
    assert verifier.triage_test_failure(s) is None


def test_git_merge_verifier_triage_test_failure_returns_a_real_substantive_verdict(
    tmp_path, monkeypatch
):
    """A REAL `substantive` verdict (full confidence, not a degraded
    fallback) must still come back as `"substantive"` — only the degraded
    sentinel maps to `None`, never every `substantive` bucket."""
    import coord.failure_triage as failure_triage

    def fake_triage_failure(**_kw):
        return failure_triage.TriageVerdict(
            bucket=failure_triage.BUCKET_SUBSTANTIVE,
            diagnosis="a real bug",
            repro_capability=None,
            proposed_scope=failure_triage.ProposedScope(),
            confidence=0.9,
            via="model",
        )

    monkeypatch.setattr(failure_triage, "triage_failure", fake_triage_failure)
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    verifier.set_config(_config_with_triage_enabled())
    s = state(work_test_reason="3 failed")
    assert verifier.triage_test_failure(s).bucket == "substantive"


def test_git_merge_verifier_triage_test_failure_compile_error_guard_is_not_degraded(
    tmp_path, monkeypatch
):
    """`"model:compile_error_guard"` is a confident, evidence-backed
    override (a compile error can never be flaky), not a "classifier is
    unusable" sentinel — it must be returned as `"substantive"`, not
    collapsed to `None`. Collapsing it would retry the exact
    quadraui#2992 compile-error shape #3714's rescope exists to stop
    retrying."""
    import coord.failure_triage as failure_triage

    assert not failure_triage.is_degraded_verdict(
        failure_triage.TriageVerdict(
            bucket=failure_triage.BUCKET_SUBSTANTIVE,
            diagnosis="guarded",
            repro_capability=None,
            proposed_scope=failure_triage.ProposedScope(),
            confidence=0.0,
            via="model:compile_error_guard",
        )
    )

    def fake_triage_failure(**_kw):
        return failure_triage.TriageVerdict(
            bucket=failure_triage.BUCKET_SUBSTANTIVE,
            diagnosis="guarded",
            repro_capability=None,
            proposed_scope=failure_triage.ProposedScope(),
            confidence=0.0,
            via="model:compile_error_guard",
        )

    monkeypatch.setattr(failure_triage, "triage_failure", fake_triage_failure)
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    verifier.set_config(_config_with_triage_enabled())
    s = state(work_test_reason="error[E0063]: missing field")
    assert verifier.triage_test_failure(s).bucket == "substantive"


def test_git_merge_verifier_triage_test_failure_feeds_diff_stat_declared_files_and_capabilities(
    tmp_path, monkeypatch,
):
    """The Test edge must feed `triage_failure`'s mechanical-confinement
    check a branch diff's touched files, the issue's own `## Files`
    declaration, and the capabilities of the machine that actually ran
    the Test leg — never leave them at their empty defaults when they are
    cheaply available (#2096: one classifier, fed consistently across
    edges).

    The Test leg's host is `state.smoke_machine` (the Test stage's own
    child row), NOT `state.work_machine` (the worker's host) — the two
    are set to different machines here to prove the capabilities come
    from the former. ``macos`` (a real `_PLATFORM_CAPABILITY_TOKENS`
    entry) is used, not a made-up token, so this also proves the value
    reaches `_infer_repro_capability` rather than just round-tripping
    through an opaque tuple."""
    import coord.failure_triage as failure_triage
    import coord.github_ops as github_ops

    captured: dict = {}

    def fake_triage_failure(**kw):
        captured.update(kw)
        return failure_triage.TriageVerdict(
            bucket=failure_triage.BUCKET_SUBSTANTIVE,
            diagnosis="a real bug",
            repro_capability=None,
            proposed_scope=failure_triage.ProposedScope(),
            confidence=0.9,
            via="model",
        )

    monkeypatch.setattr(failure_triage, "triage_failure", fake_triage_failure)
    monkeypatch.setattr(
        github_ops, "get_compare_diff",
        lambda repo, base, head: "diff --git a/src/foo.rs b/src/foo.rs",
    )
    monkeypatch.setattr(
        github_ops, "diff_file_paths", lambda diff_text: ["src/foo.rs"],
    )
    monkeypatch.setattr(
        github_ops, "get_issue",
        lambda repo, issue_number: {"body": "## Files\n- src/foo.rs\n"},
    )

    cfg = _config_with_triage_enabled()
    cfg.machines.append(
        Machine(name="linux1", host="linux1.tail", capabilities=["linux"])
    )
    cfg.machines.append(
        Machine(name="mac1", host="mac1.tail", capabilities=["macos", "rust"])
    )
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    verifier.set_config(cfg)
    s = state(
        work_test_reason="3 failed",
        work_branch="issue-4124-fix",
        work_machine="linux1",
        smoke_machine="mac1",
    )

    verdict = verifier.triage_test_failure(s)

    assert verdict is not None and verdict.bucket == "substantive"
    assert captured["diff_stat"].files == ("src/foo.rs",)
    assert captured["declared_files"] == ("src/foo.rs",)
    assert captured["machine_capabilities"] == ("macos", "rust")


def test_machine_capabilities_for_state_returns_empty_for_cross_machine_fanout(
    tmp_path,
):
    """A #3182 capability-partition fan-out across more than one machine
    has no single host to attribute a failure to — the helper must report
    "can't attribute" (``()``) rather than guessing one leg's host for
    all of them, even when `state.smoke_machine` itself resolves fine."""
    cfg = _config_with_triage_enabled()
    cfg.machines.append(
        Machine(name="mac1", host="mac1.tail", capabilities=["macos"])
    )
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    verifier.set_config(cfg)
    s = state(
        work_test_reason=(
            "[[smoke-fanout:leg1=macos=,leg2=linux=]]\n"
            "Test stage passed (#3182) across 2 capability-partition leg(s)."
        ),
        smoke_machine="mac1",
    )

    assert verifier._machine_capabilities_for_state(s) == ()


def test_machine_capabilities_for_state_single_fanout_leg_still_resolves(
    tmp_path,
):
    """A fan-out manifest with exactly ONE leg (every rule folded into a
    single capability partition) is not a cross-machine ambiguity — the
    smoke leg's own machine still resolves normally."""
    cfg = _config_with_triage_enabled()
    cfg.machines.append(
        Machine(name="mac1", host="mac1.tail", capabilities=["macos"])
    )
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    verifier.set_config(cfg)
    s = state(
        work_test_reason="[[smoke-fanout:leg1=macos=]]\nTest stage passed.",
        smoke_machine="mac1",
    )

    assert verifier._machine_capabilities_for_state(s) == ("macos",)


def test_git_merge_verifier_triage_test_failure_diff_declared_and_capabilities_fail_soft(
    tmp_path, monkeypatch,
):
    """#4124: a branch with no work branch/machine recorded yet (or a
    `gh`/network hiccup fetching them) must never block the classifier —
    each input degrades to its own empty default, exactly as before this
    wiring existed."""
    import coord.failure_triage as failure_triage

    captured: dict = {}

    def fake_triage_failure(**kw):
        captured.update(kw)
        return failure_triage.TriageVerdict(
            bucket=failure_triage.BUCKET_SUBSTANTIVE,
            diagnosis="a real bug",
            repro_capability=None,
            proposed_scope=failure_triage.ProposedScope(),
            confidence=0.9,
            via="model",
        )

    monkeypatch.setattr(failure_triage, "triage_failure", fake_triage_failure)
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    verifier.set_config(_config_with_triage_enabled())
    s = state(work_test_reason="3 failed")

    verdict = verifier.triage_test_failure(s)

    assert verdict is not None and verdict.bucket == "substantive"
    assert captured["diff_stat"].files == ()
    assert captured["declared_files"] == ()
    assert captured["machine_capabilities"] == ()


def test_diff_stat_and_machine_capabilities_fail_soft_on_raise(
    tmp_path, monkeypatch,
):
    """Unlike the "nothing recorded yet" fail-soft case above, this drives
    the two helpers' `except Exception` arms specifically: a real
    `work_branch`/`smoke_machine` IS on hand, but the read itself blows up
    (a throttled/malformed `gh api compare`, a `coord.smoke_tags` import
    or parse failure) — both must still degrade to their empty default
    rather than propagating."""
    import coord.github_ops as github_ops
    import coord.smoke_tags as smoke_tags

    def boom(*_a, **_kw):
        raise RuntimeError("gh api compare: rate limited")

    monkeypatch.setattr(github_ops, "get_compare_diff", boom)
    monkeypatch.setattr(smoke_tags, "_parse_fanout_manifest", boom)

    cfg = _config_with_triage_enabled()
    cfg.machines.append(
        Machine(name="mac1", host="mac1.tail", capabilities=["macos"])
    )
    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    verifier.set_config(cfg)
    s = state(
        work_test_reason="3 failed",
        work_branch="issue-4124-fix",
        smoke_machine="mac1",
    )

    assert verifier._diff_stat_for_test_state(s).files == ()
    assert verifier._machine_capabilities_for_state(s) == ()


def test_empty_fix_round_does_not_spend_the_budget():
    """#3713: if a fix worker pushes 0 commits (SHA unchanged), the fix_rounds
    increment is undone so an infra death doesn't consume the budget."""
    sha = "aaa"
    v = FakeVerifier(head_sha=sha)
    counters = DriveCounters(
        test_retry_sha=sha,  # #3714 retry already spent
        fix_rounds=1,
        fix_round_dispatched_sha=sha,  # previous fix dispatched at this SHA
    )
    s = done_work(work_test_state="failed", work_test_reason="3 failed")

    # SHA unchanged → #3713 undoes the increment, then re-dispatches.
    action = step(s, counters=counters, verifier=v)
    assert action.command == ("fix", "w1")
    assert counters.fix_rounds == 1  # net: undid 1→0, then dispatched 0→1
    assert counters.empty_fix_retried_sha == sha


def test_empty_fix_round_latch_prevents_infinite_undo():
    """#3713: the empty_fix_retried_sha latch prevents a second undo at the
    same SHA, so an infinitely-failing fix worker doesn't loop forever."""
    sha = "aaa"
    v = FakeVerifier(head_sha=sha)
    counters = DriveCounters(
        test_retry_sha=sha,
        fix_rounds=1,
        fix_round_dispatched_sha=sha,
        empty_fix_retried_sha=sha,  # latch already set for this SHA
    )
    opts = DriveOptions(machine="precision", max_fix_rounds=2)
    s = done_work(work_test_state="failed", work_test_reason="3 failed")

    # SHA unchanged but latch is set → fix_rounds is NOT undone.
    action = step(s, opts, counters=counters, verifier=v)
    assert action.command == ("fix", "w1")
    assert counters.fix_rounds == 2  # no undo: stayed at 1, then incremented to 2

    # A third attempt at the same SHA hits the ceiling.
    exhausted = step(s, opts, counters=counters, verifier=v)
    assert exhausted.is_exit
    assert "after 2 fix round(s)" in exhausted.message


def test_the_test_fix_loop_is_bounded_by_max_fix_rounds():
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_fix_rounds=2)
    s = done_work(work_test_state="failed", work_test_reason="3 failed")
    v = FakeVerifier(head_sha="aaa")

    # #3714 retry fires first.
    retry = step(s, opts, counters=counters, verifier=v)
    assert retry.command[0] == "diagnose"

    # Second failure at same SHA → fix round 1.
    assert step(s, opts, counters=counters, verifier=v).command == ("fix", "w1")
    assert counters.fix_rounds == 1

    # Simulate the fix worker pushing a commit (new SHA).
    v = FakeVerifier(head_sha="bbb")
    # #3714 retry fires at the new SHA.
    retry2 = step(s, opts, counters=counters, verifier=v)
    assert retry2.command[0] == "diagnose"
    # Second failure at new SHA → fix round 2.
    assert step(s, opts, counters=counters, verifier=v).command == ("fix", "w1")
    assert counters.fix_rounds == 2

    # Third attempt at yet another SHA → ceiling reached.
    v = FakeVerifier(head_sha="ccc")
    exhausted = step(s, opts, counters=counters, verifier=v)
    assert exhausted.is_exit
    assert exhausted.exit_code == EXIT_TERMINAL_FAILURE
    assert "after 2 fix round(s)" in exhausted.message
    assert "3 failed" in exhausted.message


def test_max_fix_rounds_zero_never_dispatches_a_fix():
    action = step(
        done_work(work_test_state="failed", work_test_reason="3 failed"),
        DriveOptions(machine="precision", max_fix_rounds=0),
    )
    assert action.is_exit


def test_a_failed_test_with_no_reason_refuses_to_dispatch_a_fix():
    """#2596: `test_state == 'failed'` with an EMPTY reason is not a graded
    failure — every real failure path (a worker's own `SMOKE: fail` text,
    `coord.confirm_test`'s "REFUTED by an independent re-run" wording)
    populates `test_reason`. An empty reason means the gate flipped red
    without ever extracting what failed — the 2026-08-22 incident's shape,
    which dispatched a worker (escalated to opus on retry) that ran 20
    minutes finding nothing because there was nothing to find. This must
    refuse to dispatch `coord fix` and surface the suspicious verdict
    instead of burning a round."""
    counters = DriveCounters()
    action = step(
        done_work(work_test_state="failed", work_test_reason=""), counters=counters,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert counters.fix_rounds == 0, "must not consume a fix round on nothing"
    assert "NO reason" in action.message
    assert "#2596" in action.message
    assert "coord diagnose" in action.message


def test_a_failed_test_with_whitespace_only_reason_also_refuses():
    """Whitespace is not a reason either — a stray newline must not slip
    past the #2596 guard the way it would past a bare truthiness check."""
    action = step(
        done_work(work_test_state="failed", work_test_reason="   \n  "),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert action.command == ()


def test_an_unexpected_test_state_warns_and_waits_rather_than_guessing():
    action = step(done_work(work_test_state="weird"))
    assert action.kind == WAIT
    assert any("weird" in w for w in action.warnings)


@pytest.mark.parametrize("verdict", ["passed", "skipped"])
def test_a_passed_or_skipped_test_falls_through_to_the_review_gate(verdict):
    action = step(done_work(work_test_state=verdict))
    assert action.kind == WAIT  # no review row yet
    assert action.command == ()


# ═══════════════════════════════════════════════════════════════════════════
# the REVIEW gate
# ═══════════════════════════════════════════════════════════════════════════


def work_tested(**kw) -> IssueState:
    return done_work(work_test_state="passed", **kw)


def test_no_review_row_yet_waits_for_coords_auto_dispatch():
    action = step(work_tested())
    assert action.kind == WAIT
    assert action.command == ()


# ───────────────────────────────────────────────────────────────────────────
# A SCOPED re-review's review_of_assignment_id can anchor to an OLDER round
# of the same chain (see coord.auto_loop.propagate_review_verdict's
# docstring) — `drive_state.project`'s review match, keyed on the exact
# current work id, finds nothing even though an approval genuinely landed.
# The merge queue's OWN gate (`merge_queue.has_approved_review`, tolerant of
# the same chain via branch/parent matching — #292) can still see it and
# report READY. `active_count == 0` is guaranteed by the time decide()
# reaches this arm (the active_count > 0 guard at the top of decide() would
# already have returned otherwise).
# ───────────────────────────────────────────────────────────────────────────


def test_missing_review_with_ready_gate_falls_through_to_merge():
    action = step(work_tested(merge_status="READY", merge_aid="w1"))
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")


def test_missing_review_waits_when_gate_is_only_pending():
    """The override is narrow: a merge_status of PENDING (not READY yet)
    must still wait on the review, exactly as before."""
    action = step(work_tested(merge_status="PENDING"))
    assert action.kind == WAIT
    assert action.command == ()


def test_request_changes_verdict_is_not_overridden_by_a_ready_gate():
    """The override only ever short-circuits a bare WAIT with no review row
    at all — a genuine request-changes verdict (a RUN fix dispatch) must
    never be swallowed just because some OTHER queue entry happens to read
    READY."""
    action = step(
        work_tested(
            review_aid="r1", review_verdict="request-changes",
            merge_status="READY",
        )
    )
    assert action.kind == RUN
    assert action.command == ("fix", "r1")


def test_fix_already_dispatched_latch_is_not_overridden_by_a_ready_gate():
    """A WAIT that already has a review row to explain itself — the "fix
    already dispatched, waiting for the fix row" latch — must keep waiting
    even when some OTHER queue entry happens to read READY; the override is
    for the "no verdict AND no review row at all" shape only."""
    counters = DriveCounters()
    counters.review_fix_dispatched_for = "r1"
    action = step(
        work_tested(
            review_aid="r1", review_verdict="request-changes",
            merge_status="READY",
        ),
        counters=counters,
    )
    assert action.kind == WAIT
    assert action.command == ()


def test_a_review_that_finished_with_no_verdict_is_terminal():
    action = step(work_tested(review_aid="r1", work_review_state="done"))
    assert action.is_exit
    assert "NO verdict" in action.message


# ───────────────────────────────────────────────────────────────────────────
# #3938: quadraui#2226 held a queue slot for 6+ hours with an approving
# review, a passing test and a mergeable PR, because the #3891 override
# above only fired on `merge_status == "READY"`. The merge queue had
# already ATTEMPTED the merge and recorded `PENDING` with a CI-failure
# reason — which, per `merge_queue._entry_gate_status`'s fixed gate order
# (review -> smoke -> uat -> CI -> merge mechanics), could only have been
# recorded after the review gate itself already passed. The override must
# fire on that shape too, not just on a bare READY.
# ───────────────────────────────────────────────────────────────────────────


def test_missing_review_falls_through_to_merge_on_a_confirmed_ci_failure():
    """A PENDING entry whose recorded reason is a confirmed CI failure could
    only have been written AFTER the review gate passed (#3938) — the
    override must fire, routing to the merge arm (which runs the #2252
    flake re-check / `_dispatch_ci_fixes`), not wait forever."""
    action = step(
        work_tested(
            merge_status="PENDING",
            merge_reason="checks failed: gtk (build, test, clippy) (failure)",
            merge_aid="w1",
        )
    )
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")


@pytest.mark.parametrize(
    "reason",
    [
        "CI running: gtk (build, test, clippy)",
        "CI infra: gtk (build, test, clippy) — no verdict about the code",
        "CI re-checking: gtk (build, test, clippy) — failing checks shifted",
        "merge gate reserved for coord-drive-quadraui-9999 until 2026-11-10",
    ],
)
def test_missing_review_falls_through_to_merge_on_other_ci_stage_reasons(reason):
    """Flake re-checks, CI-infra reasons and the #3886 per-repo merge-gate
    reservation are all evaluated strictly after the review gate — same
    override, same reasoning as the confirmed-failure case above."""
    action = step(
        work_tested(merge_status="PENDING", merge_reason=reason, merge_aid="w1")
    )
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")


def test_missing_review_still_waits_when_the_queues_own_reason_names_review():
    """The queue's own PENDING reason names the review gate itself ("review
    not approved") — the queue has NOT confirmed an approval here, so the
    override must not fire even though `merge_status` is nominally
    retryable."""
    action = step(
        work_tested(
            merge_status="PENDING", merge_reason="review not approved",
            merge_aid="w1",
        )
    )
    assert action.kind == WAIT
    assert action.command == ()


def test_missing_review_still_waits_on_an_unknown_branch_head():
    """`unknown_head` is ambiguous — review's own scan, or a later gate's,
    can equally produce it (see `_merge_gate_kind`'s docstring) — so it must
    not be read as "review confirmed" either."""
    from coord.merge_queue import UNKNOWN_BRANCH_HEAD_REASON

    action = step(
        work_tested(
            merge_status="PENDING",
            merge_reason=UNKNOWN_BRANCH_HEAD_REASON,
            merge_aid="w1",
        )
    )
    assert action.kind == WAIT
    assert action.command == ()


# ═══════════════════════════════════════════════════════════════════════════
# the dead-end predicate (#2019)
#
# `coord drive` could not tell "still working" from "finished in a state I
# cannot act on". Both rendered as `no state change`, and the second looped
# forever. claude-coordinator#1956, 2026-08-08: 140 minutes of a live drive
# session, a held queue slot and a held per-repo capacity slot (#1972),
# producing nothing, with `active=0` printed on every single line.
#
# WHY the pre-existing "review finished with no verdict" die above did not
# catch it: it keys on `work_review_state` — the WORK row's projected
# `review_state` — while the incident's board line read `review=done/-`,
# which is `review_status`, the REVIEW row's own status. Advancing the work
# row's `review_state` is exactly what recording a verdict does, so on the
# one board shape where the verdict is missing, the field the die reads is
# guaranteed to be stale. Two readings of "the review is done"; only one was
# ever checked.
# ═══════════════════════════════════════════════════════════════════════════


def test_a_terminal_review_with_no_verdict_escalates_instead_of_looping():
    """#2019 acceptance: "a board state of work=done test=passed
    review=done/verdict=None drives to escalation, not to a `no state change`
    loop", and "exits non-zero within one poll rather than looping".

    This is the #1956 incident state, verbatim, in ONE decide() call.
    """
    action = step(
        work_tested(review_aid="c9b489b2333e", review_status="done", review_verdict="")
    )
    assert action.is_exit
    assert action.exit_code == EXIT_DEAD_END
    # Distinguishable from a crash (1) and from a #1844 guard refusal (5) by
    # the exit code alone — that code is the only thing `drive_queue`'s tick
    # can read once the process is gone.
    assert action.exit_code not in (EXIT_TERMINAL_FAILURE, EXIT_DISPATCH_REFUSED)


def test_the_dead_end_message_names_the_dead_end_and_the_recovery_command():
    """#2019 ask 3. `no state change in 140.558m` is not actionable; the
    documented `coord report-result` relay is. And the reason must not send an
    operator to CLOSED #812 for a headless review that ran to completion."""
    action = step(
        work_tested(review_aid="c9b489b2333e", review_status="done", review_verdict="")
    )
    assert "review_terminal_no_verdict" in action.message
    assert "coord report-result --assignment c9b489b2333e" in action.message
    assert "--verdict-source recovered" in action.message
    assert "#812" not in action.message
    assert "no state change" not in action.message


def test_the_dead_end_records_a_board_visible_escalation_through_the_cli():
    """Same contract every other board mutation in this module honours: the
    write goes out as a `coord` subcommand argv (run by `_loop`'s exit
    handling), never a direct internal call. Without it the reason dies with
    the tmux pane — which is exactly how the 2026-07-27/28 run produced three
    unexplained deaths (#1526)."""
    action = step(
        work_tested(review_aid="c9b489b2333e", review_status="done", review_verdict="")
    )
    assert action.command[:4] == ("escalate", "record", REPO, str(ISSUE))
    assert "--stage" in action.command
    assert action.command[action.command.index("--stage") + 1] == "review"
    proposed = action.command[action.command.index("--command") + 1]
    assert proposed.startswith("coord report-result --assignment c9b489b2333e")
    assert action.command[action.command.index("--assignment") + 1] == "c9b489b2333e"


def test_a_long_running_stage_never_dead_ends_however_long_it_runs():
    """#2019 acceptance: "a genuinely long-running work stage (active=1) does
    NOT escalate, however long it runs."

    "However long" is enforced structurally rather than by a threshold: the
    predicate takes no clock at all (ask 4 — elapsed time must NOT be the
    trigger), so this is byte-for-byte the same call on poll 1 and poll
    10,000. The state is otherwise the full #1956 dead-end shape, so
    `active_count` is carrying the whole decision.
    """
    s = work_tested(
        review_aid="c9b489b2333e",
        review_status="done",
        review_verdict="",
        active_count=1,
        active_types=("work",),
    )
    for _ in range(3):  # identical result, poll after poll after poll
        action = step(s)
        assert action.kind == WAIT
        assert action.exit_code == 0


def test_a_failed_review_worker_is_still_retried_not_dead_ended():
    """Blast-radius bar. #1584's bounded `coord review` re-dispatch is a move
    that genuinely can succeed; a dead end must never steal it."""
    action = step(
        work_tested(
            review_aid="r1", review_status="failed",
            review_failure_reason="529 Overloaded",
        ),
        DriveOptions(machine="precision", max_work_retries=1),
    )
    assert action.kind == RUN
    assert action.command == ("review", "w1")


def test_a_blocked_test_stage_escalates_instead_of_warning_every_poll():
    """#1672 stamps `test_state="blocked"` when no capability-matched machine
    could run the suite, then deliberately never re-probes. Before #2019 this
    fell through `_decide_test` to a bare WAIT carrying an "unexpected
    test_state" warning — a spin with a note attached."""
    action = step(
        done_work(
            work_test_state="blocked",
            work_test_reason="no machine advertises capability 'gtk'",
        )
    )
    assert action.is_exit
    assert action.exit_code == EXIT_DEAD_END
    assert "test_stage_blocked" in action.message
    assert f"coord diagnose {REPO} {ISSUE} --stage test --reset" in action.message


def test_a_dead_end_exit_code_reaches_the_drive_exited_audit_row(
    driver_factory, monkeypatch, coord_db,
):
    """The end-to-end seam, through `Driver.run()`'s audit boundary (#1499).

    `details.exit_code == EXIT_DEAD_END` is the ONE fact
    `coord/commands/drive_queue.py`'s `_fetch_exit_reasons` reads to block the
    queue entry without spending an attempt — everything else about the run
    is gone by the time the tick looks.
    """
    monkeypatch.setattr(
        "coord.drive.Driver._post_escalation_comment", lambda *a, **kw: None
    )
    # Pin `coord_argv()`'s prefix to a single element so the `c[1:3]` slice
    # below is decided by the code under test, not by whether `coord` is on
    # the *host's* $PATH (#2564) — off-PATH, `coord_argv()`'s documented
    # fallback is `[sys.executable, "-m", "coord.cli"]`, three elements, which
    # shifts every recorded argv's ["escalate", "record"] out of [1:3].
    monkeypatch.setenv("COORD_DRIVE_COORD_BIN", "coord")
    payload = board(status="done", test_state="passed")
    payload["assignments"].append({
        "repo_name": REPO,
        "issue_number": ISSUE,
        "type": "review",
        "assignment_id": "c9b489b2333e",
        "review_of_assignment_id": "w1",
        "dispatched_at": 2.0,
        "status": "done",
        "review_verdict": None,
    })
    driver = driver_factory([payload])
    assert driver.run() == EXIT_DEAD_END

    rows = _drive_audit_rows(coord_db)
    assert [r["event_type"] for r in rows] == ["drive_started", "drive_exited"]
    details = json.loads(rows[1]["details_json"])
    assert details["exit_code"] == EXIT_DEAD_END
    assert "review_terminal_no_verdict" in rows[1]["summary"]
    # ...and the board-visible escalation went out as a `coord` argv, once.
    escalations = [c for c in driver.recorded if c[1:3] == ["escalate", "record"]]
    assert len(escalations) == 1


# ═══════════════════════════════════════════════════════════════════════════
# #2304: the dead-end predicate's confirmation re-read
#
# `detect_dead_end` judges a single snapshot and cannot tell "no verdict
# yet" from "no verdict, ever" — shape 1's predicate rests on an ABSENT
# field, so a snapshot taken a moment before the verdict write lands and
# evaluated a moment after it presents the identical forbidden combination.
# On quadraui#486 the verdict was durably on the board THREE SECONDS before
# the drive declared it permanently absent. `decide()`'s `reread_state` hook
# closes the race with one confirmation read before trusting the shape.
# ═══════════════════════════════════════════════════════════════════════════


def test_a_stale_no_verdict_snapshot_is_not_trusted_and_the_drive_continues():
    """quadraui#486, verbatim: the reread returns a row carrying a verdict —
    the dead end must not fire, and the drive must actually continue onto
    the fix arm the verdict unblocks, in this SAME `decide()` call (not
    merely suppress the escalation and wait out another poll)."""
    stale = work_tested(
        review_aid="c9b489b2333e", review_status="done", review_verdict=""
    )
    fresh = work_tested(
        review_aid="c9b489b2333e", review_status="done",
        review_verdict="request-changes",
    )
    action = step(stale, reread_state=lambda: fresh)
    assert action.kind == RUN
    assert action.command == ("fix", "c9b489b2333e")


def test_a_genuinely_verdict_less_review_still_dead_ends_after_the_reread():
    """#1956's real signature — the reread ALSO comes back with no verdict —
    must keep escalating. The confirmation read closes a race; it must never
    become a way to suppress a genuine dead end."""
    stale = work_tested(
        review_aid="c9b489b2333e", review_status="done", review_verdict=""
    )
    action = step(stale, reread_state=lambda: stale)
    assert action.is_exit
    assert action.exit_code == EXIT_DEAD_END
    assert "review_terminal_no_verdict" in action.message


def test_a_failed_reread_falls_back_to_the_stale_reading_rather_than_blocking():
    """A transport blip on the confirmation read (`None`, matching
    `Driver.read_state`'s own contract for exactly this failure) must not
    turn a genuine dead end into an indefinite wait — fall back to the one
    reading actually in hand."""
    stale = work_tested(
        review_aid="c9b489b2333e", review_status="done", review_verdict=""
    )
    action = step(stale, reread_state=lambda: None)
    assert action.is_exit
    assert action.exit_code == EXIT_DEAD_END


def test_the_default_call_site_shape_still_escalates_on_the_first_read():
    """Every pre-#2304 `decide()` call passed no `reread_state` at all —
    `step()`'s own default omits it — so the original #2019 behaviour (no
    confirmation, escalate immediately) must be exactly preserved."""
    action = step(
        work_tested(review_aid="c9b489b2333e", review_status="done", review_verdict="")
    )
    assert action.is_exit
    assert action.exit_code == EXIT_DEAD_END


def test_a_review_worker_that_died_retries_through_the_cli_then_stops_at_the_cap():
    """#1584: the review WORKER itself failed (transient API error, network
    drop, ...) before ever producing a verdict — `review_status="failed"`
    with `review_verdict=""`. Before #1584's reconcile-side fix, this could
    not be told apart from "no review dispatched yet" and silently waited
    out the full 240-minute deadline. Mirrors the WORK failed-retry bounded
    loop, but re-dispatches via `coord review <work_aid>` (NOT `coord retry
    <review_aid>` — that command's `_reassign` hardcodes `type="work"` on
    every re-dispatch and would silently create a bogus work assignment
    instead of a review) up to `max_work_retries`, then dies with the reason.
    """
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = work_tested(
        review_aid="r1", review_status="failed",
        review_failure_reason="529 Overloaded",
    )

    first = step(s, opts, counters=counters)
    assert first.command == ("review", "w1")
    assert counters.review_retries == 1

    second = step(s, opts, counters=counters)
    assert second.is_exit
    assert second.exit_code == EXIT_TERMINAL_FAILURE
    assert "529 Overloaded" in second.message


def test_a_usage_limit_killed_review_waits_instead_of_retrying_or_dying():
    """#1461/#1584: a review worker killed by the account's usage limit must
    WAIT like the work-side case — retrying before the reset just burns the
    same exhausted budget again."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_work_retries=1)
    s = work_tested(
        review_aid="r1", review_status="failed",
        review_failure_reason="usage limit — resets 8:30pm (America/Chicago)",
    )
    action = step(s, opts, counters=counters)
    assert action.kind == WAIT
    assert counters.review_retries == 0
    assert any("usage-limit" in w for w in action.warnings)


def requested_changes(**kw) -> IssueState:
    base = dict(
        review_aid="r1",
        review_verdict="request-changes",
        work_review_iter=1,
        max_review_iterations=5,
    )
    base.update(kw)
    return work_tested(**base)


def test_request_changes_dispatches_coord_fix_against_the_REVIEW_id():
    """#1692: this arm used to `_wait()` on a comment reading "the auto-loop
    dispatches the fix". That stopped being true when #1616 replaced the
    `coord notify` timer with the daemon drain — the drain deliberately
    excludes fix dispatch (#476/#477), `run_for_review_transition` never sees
    a transition the drain already consumed, and the #1478 stalled sweeper is
    off by default. The observed cost was a 50-minute park to the deadline
    with nothing dispatched (drive-batch 2026-08-02, #1630).

    The REVIEW id is the whole point: `coord fix <work_aid>` gates on the
    legacy `smoke_test == "fail"` field and would be refused here; `coord fix
    <review_aid>` is the #1622 door, built for exactly this and never wired up.
    """
    counters = DriveCounters()
    action = step(requested_changes(), counters=counters)
    assert action.kind == RUN
    assert action.command == ("fix", "r1")  # the REVIEW id, never work_aid
    assert counters.fix_rounds == 1
    assert action.on_error == "die"
    assert "--fix-of" in action.error_message  # the manual door, named


def test_the_review_fix_arm_shares_one_fix_budget_with_the_test_arm():
    """Not a parallel counter (#1692): a failing test and a request-changes
    review are two shapes of one loop, so a drive that bounces between them
    spends ONE budget. Two rounds of mixed kinds exhaust --max-fix-rounds 2."""
    sha = "aaa"
    v = FakeVerifier(head_sha=sha)
    counters = DriveCounters(test_retry_sha=sha)  # #3714 retry already spent
    opts = DriveOptions(machine="precision", max_fix_rounds=2)

    first = step(
        done_work(work_test_state="failed", work_test_reason="3 failed"),
        opts, counters=counters, verifier=v,
    )
    assert first.command == ("fix", "w1")  # test arm, round 1

    # Simulate the fix worker pushing (SHA advances).
    v2 = FakeVerifier(head_sha="bbb")
    second = step(requested_changes(), opts, counters=counters, verifier=v2)
    assert second.command == ("fix", "r1")  # review arm, round 2
    assert counters.fix_rounds == 2

    # A THIRD round of either kind is over budget.
    exhausted = step(requested_changes(review_aid="r2"), opts, counters=counters, verifier=v2)
    assert exhausted.is_exit
    assert exhausted.exit_code == EXIT_TERMINAL_FAILURE
    assert "after 2 fix round(s)" in exhausted.message
    assert "NOT exhausted" in exhausted.message  # says WHICH cap was hit

    # The test arm also stays exhausted (fix_rounds already at ceiling).
    still_exhausted = step(
        done_work(work_test_state="failed", work_test_reason="3 failed"),
        opts, counters=counters, verifier=v2,
    )
    assert still_exhausted.is_exit


def test_a_second_decide_on_an_unchanged_board_does_not_dispatch_a_second_fix():
    """THE guard against re-opening #476/#477 in a new dispatcher.

    `coord fix` returns as soon as the fix worker is dispatched, but the board
    this driver polls needs a beat to show the new row. Until it does, the
    state is byte-for-byte the one that triggered the dispatch — and a driver
    that re-fires on it puts a SECOND fix worker on the SAME branch. That is
    the #476/#477 incident shape (two uncoordinated dispatchers, conflicting
    branches, real money), and `max_fix_rounds` alone does not prevent it: it
    only decides how many duplicates get spawned before the drive gives up.

    Delete `counters.review_fix_dispatched_for` and this test must fail.
    """
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_fix_rounds=3)
    s = requested_changes()  # one board snapshot, reused verbatim

    assert step(s, opts, counters=counters).command == ("fix", "r1")
    assert counters.fix_rounds == 1

    for _ in range(3):
        again = step(s, opts, counters=counters)
        assert again.kind == WAIT, "re-dispatched a duplicate fix worker"
        assert again.command == ()
        assert counters.fix_rounds == 1, "burned a fix round on a no-op"
        assert "already dispatched" in again.label


def test_the_next_review_round_is_a_new_row_so_the_latch_does_not_wedge():
    """The de-dup latch keys on the review's assignment id, and a fix round
    produces a new work row and therefore a new review row (`drive_state.
    project` keys the review on the current work id). So the latch clears
    itself — it must not turn the second genuine round into a permanent wait.
    """
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_fix_rounds=3)

    assert step(requested_changes(), opts, counters=counters).command == ("fix", "r1")
    second_round = step(
        requested_changes(review_aid="r2", work_review_iter=2),
        opts,
        counters=counters,
    )
    assert second_round.command == ("fix", "r2")
    assert counters.fix_rounds == 2


def test_an_in_flight_fix_row_parks_on_the_active_guard_not_a_second_dispatch():
    """Once the dispatched fix row DOES appear on the board, `decide()`'s
    `active_count > 0` guard takes over before the review gate is reached."""
    counters = DriveCounters()
    action = step(
        requested_changes(active_count=1, active_types=("work",)), counters=counters
    )
    assert action.kind == WAIT
    assert counters.fix_rounds == 0


def test_request_changes_with_no_review_id_refuses_rather_than_guessing():
    """`review_verdict` and `review_aid` come off the same board row, so this
    is impossible today — assert it anyway. Everything past this point spends
    money keyed on that id, and `coord fix ""` is not a refusal this arm
    should have to interpret."""
    counters = DriveCounters()
    action = step(requested_changes(review_aid=""), counters=counters)
    assert action.is_exit
    assert action.command == ()
    assert counters.fix_rounds == 0


def test_request_changes_with_the_auto_loop_off_reports_and_stops():
    """`coord fix` routes through `auto_loop.process_review_completion`, whose
    first line refuses when `pipeline.auto_loop` is off. Dispatching a
    subprocess that can only fail would report a subprocess error; the
    preflight warning already promises "report the verdict and stop"."""
    counters = DriveCounters()
    action = step(requested_changes(auto_loop=False), counters=counters)
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "auto_loop is OFF" in action.message
    assert counters.fix_rounds == 0


def test_request_changes_stops_when_the_review_fix_loop_is_exhausted():
    action = step(
        work_tested(
            review_aid="r1",
            review_verdict="request-changes",
            work_review_iter=5,
            max_review_iterations=5,
        )
    )
    assert action.is_exit
    assert "fix loop is exhausted" in action.message


def test_max_review_iterations_dies_BEFORE_any_fix_is_dispatched():
    """#1692: the outer cap stays first. With the whole fix budget untouched
    the driver must still refuse — `max_review_iterations` bounds the ISSUE's
    review loop across every drive that ever touches it, and
    `_dispatch_fix_for_review` would refuse this dispatch anyway
    (`next_iteration > max_iter`), turning a clear cap message into an opaque
    subprocess failure. Nothing is spawned and no round is spent."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_fix_rounds=99)
    action = step(
        requested_changes(work_review_iter=5, max_review_iterations=5),
        opts,
        counters=counters,
    )
    assert action.is_exit
    assert action.command == ()
    assert counters.fix_rounds == 0
    assert counters.review_fix_dispatched_for == ""
    assert "fix loop is exhausted" in action.message


def test_max_fix_rounds_zero_never_dispatches_a_review_fix():
    """The test arm's `max_fix_rounds=0` guard, mirrored: a drive told to
    spend nothing must spend nothing on the review arm either."""
    counters = DriveCounters()
    action = step(
        requested_changes(),
        DriveOptions(machine="precision", max_fix_rounds=0),
        counters=counters,
    )
    assert action.is_exit
    assert action.command == ()
    assert counters.fix_rounds == 0


def test_interactive_work_requests_its_review_exactly_once_under_force_review():
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", force_review=True)
    s = work_tested(work_provider="claude-pty")

    first = step(s, opts, counters=counters)
    assert first.command == ("review", "w1")
    assert counters.review_dispatches == 1

    second = step(s, opts, counters=counters)
    assert second.is_exit
    assert "none appeared on the board" in second.message


def test_interactive_work_without_force_review_is_terminal_at_the_review_gate():
    action = step(work_tested(work_provider="claude-pty"))
    assert action.is_exit
    assert "#555" in action.message


def test_an_unexpected_review_verdict_warns_and_waits():
    action = step(work_tested(review_aid="r1", review_verdict="maybe"))
    assert action.kind == WAIT
    assert any("maybe" in w for w in action.warnings)


# ═══════════════════════════════════════════════════════════════════════════
# the MERGE stage
# ═══════════════════════════════════════════════════════════════════════════


def approved_work(**kw) -> IssueState:
    return work_tested(review_aid="r1", review_verdict="approve", **kw)


def test_no_merge_stops_after_the_review_approves():
    action = step(approved_work(), DriveOptions(machine="precision", do_merge=False))
    assert action.is_exit
    assert action.exit_code == EXIT_OK
    assert "coord merge --only w1" in action.message
    assert "review approved" in action.message


def test_no_merge_stops_on_a_ready_gate_with_no_review_row():
    """No review was actually observed here — the message must say the
    merge queue's own gate already passed review, not claim a review
    approval this driver never read."""
    action = step(
        work_tested(merge_status="READY", merge_aid="w1"),
        DriveOptions(machine="precision", do_merge=False),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_OK
    assert "coord merge --only w1" in action.message
    assert "merge queue's own review gate already passed" in action.message
    assert "review approved" not in action.message


def test_an_approved_review_merges_through_the_cli_under_the_merge_lock():
    action = step(approved_work())
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")
    assert action.serialize_merge is True
    # Tolerant: the first attempt often precedes enqueue_approved_work.
    assert action.on_error == "warn"


def test_the_merge_method_is_honoured():
    action = step(
        approved_work(), DriveOptions(machine="precision", merge_method="squash")
    )
    assert action.command[-1] == "squash"


def test_merge_uses_the_queue_entrys_assignment_id_when_it_differs():
    """A fix chain enqueues under an earlier work row; --only must match it."""
    action = step(approved_work(merge_aid="w0", merge_status=""))
    assert action.command == ("merge", "--only", "w0", "--method", "rebase")


def test_merge_retries_are_bounded():
    """Unbounded merge retries until the deadline was a real bug."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work()

    assert step(s, opts, counters=counters).kind == RUN
    assert step(s, opts, counters=counters).kind == RUN
    exhausted = step(s, opts, counters=counters)
    assert exhausted.is_exit
    assert "merge attempted 2 times without landing" in exhausted.message


def test_exhausted_merge_attempts_quotes_the_last_captured_diagnostic():
    """#2078: the give-up message used to echo the board's empty
    `merge_status`/`merge_reason` fields verbatim — 'status=none reason=none',
    carrying no diagnosis at all. `Driver._loop` now captures each `coord
    merge --only` attempt's own output (`_explain_missing_only_entry`'s
    diagnosis) into `counters.last_merge_diagnostic`; the die message must
    quote it instead of just the bare fields."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work()

    assert step(s, opts, counters=counters).kind == RUN
    # Simulate what Driver._loop does after the first attempt's subprocess
    # returns — captures its combined stdout+stderr, which for a row that
    # cannot be enqueued at all (no board row matches the identifier) reads
    # roughly like this.
    counters.last_merge_diagnostic = (
        "merge-queue: no entry found for 'w1' "
        "(tried assignment_id, repo#issue, issue number, and branch name)\n"
        "  no done work row on the board matches that identifier either — "
        "the identifier did not resolve."
    )
    assert step(s, opts, counters=counters).kind == RUN
    exhausted = step(s, opts, counters=counters)
    assert exhausted.is_exit
    assert "merge attempted 2 times without landing" in exhausted.message
    assert "no entry found for 'w1'" in exhausted.message
    assert "identifier did not resolve" in exhausted.message


def test_exhausted_merge_attempts_says_so_when_nothing_was_ever_captured():
    """`Driver._loop` failing to wire the capture up at all (or a test
    driving `decide()` directly, with no Driver in the loop) must not print
    a blank diagnostic block — say plainly that nothing was captured."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=1)
    s = approved_work()

    assert step(s, opts, counters=counters).kind == RUN
    exhausted = step(s, opts, counters=counters)
    assert exhausted.is_exit
    assert "no output captured from the merge attempts" in exhausted.message


# ═══════════════════════════════════════════════════════════════════════════
# #2157: an ALREADY-MERGED entry costs zero attempts
#
# coord-portal#51: the acceptance slice's PR landed 12 seconds into the
# drive's second attempt. Every `coord merge --only` after that exited 1 with
# "entry '84b8207f9660' is in state 'merged' (not PENDING) — cannot merge"
# while the board still projected `status=''`; the driver counted each as a
# failed merge attempt, exhausted the cap, and blocked the drive-queue entry
# (and the `after=`-dependent #55) for 5h47m. A successful merge reported as
# a failure, and the failure hard-blocking the queue.
# ═══════════════════════════════════════════════════════════════════════════

# The two `coord merge --only` wordings that mean "already merged": post-#2157
# (exit 0) and pre-#2157 (exit 1, still emitted by an older installed `coord`).
MERGED_DIAGNOSTIC = (
    "merge-queue: entry 'w1' already merged (PR #60) — nothing to do"
)
LEGACY_MERGED_DIAGNOSTIC = (
    "merge-queue: entry 'w1' is in state 'merged' (not PENDING) — cannot merge"
)


def test_an_already_merged_diagnostic_waits_instead_of_spending_an_attempt():
    """The incident in one assertion: the merge landed, so the next poll must
    not be attempt N+1 of `--max-merge-attempts`."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=3)
    s = approved_work()

    assert step(s, opts, counters=counters).kind == RUN
    assert counters.merge_attempts == 1
    counters.last_merge_diagnostic = MERGED_DIAGNOSTIC

    action = step(s, opts, counters=counters)
    assert action.kind == WAIT
    assert not action.is_exit
    assert counters.merge_attempts == 1, "an already-merged entry must cost 0 attempts"
    assert "ALREADY" in action.label
    assert "PR #60" in action.label


def test_an_already_merged_diagnostic_never_exhausts_the_cap():
    """Ten more polls, still no `exhausted` exit — because none of them is an
    attempt. Pre-#2157 the 2nd poll here died with `merge attempted 1 times
    without landing` and the drive-queue entry went `blocked`."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=1)
    s = approved_work()

    assert step(s, opts, counters=counters).kind == RUN
    counters.last_merge_diagnostic = MERGED_DIAGNOSTIC

    for _ in range(10):
        action = step(s, opts, counters=counters)
        assert action.kind == WAIT, action.message
    assert counters.merge_attempts == 1


def test_the_legacy_not_pending_merged_wording_is_recognised_too():
    """`coord drive` shells out to whatever `coord` is installed on the box,
    so a drive running against a pre-#2157 install must reach the same
    conclusion from the old exit-1 wording — otherwise a version skew
    reintroduces the exact incident."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=1)
    s = approved_work()

    assert step(s, opts, counters=counters).kind == RUN
    counters.last_merge_diagnostic = LEGACY_MERGED_DIAGNOSTIC

    action = step(s, opts, counters=counters)
    assert action.kind == WAIT
    assert counters.merge_attempts == 1


def test_a_conflict_diagnostic_still_spends_an_attempt():
    """The narrowing is to MERGED only. A CONFLICT entry's identically-shaped
    'not PENDING' refusal must keep counting against the cap — that is the
    #1474 behaviour the attempt-cap comment calls out on purpose."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=3)
    s = approved_work()

    assert step(s, opts, counters=counters).kind == RUN
    counters.last_merge_diagnostic = (
        "merge-queue: entry 'w1' is in state 'conflict' (not PENDING) "
        "— cannot merge"
    )
    assert step(s, opts, counters=counters).kind == RUN
    assert counters.merge_attempts == 2


def test_an_already_merged_entry_does_not_escalate_on_a_terminal_status():
    """Checked before the `_RETRYABLE_MERGE_STATUSES` escalation, so a stale
    NEEDS_ATTENTION left on the board by a conflict the merge then resolved
    cannot escalate a merge that landed."""
    counters = DriveCounters(last_merge_diagnostic=MERGED_DIAGNOSTIC)
    action = step(
        approved_work(merge_status="NEEDS_ATTENTION"), counters=counters
    )
    assert action.kind == WAIT
    assert not action.is_exit


def test_an_already_merged_slice_costs_the_slice_budget_nothing():
    """The slice lane goes through the same `_decide_merge`, so #2157 lands
    there too — and the slice lane is where the incident actually happened."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=1)

    assert landing_step(landing_state(), opts, counters=counters).kind == RUN
    assert counters.acceptance is not None
    counters.acceptance.last_merge_diagnostic = (
        "merge-queue: entry 'ta1' already merged (PR #60) — nothing to do"
    )

    action = landing_step(landing_state(), opts, counters=counters)
    assert action.kind == WAIT
    assert not action.is_exit
    assert counters.acceptance.merge_attempts == 1
    assert "ACCEPTANCE/" in action.label


def test_empty_status_with_a_known_gate_block_waits_instead_of_retrying_blind():
    """#2078 core fix: once a prior `coord merge --only` attempt's captured
    diagnostic already names an apparently un-satisfied review/smoke gate, a
    board `merge_status` of "" (no queue entry at all) is no longer treated
    as blindly retryable — it behaves like a BLOCKED entry (wait, re-check),
    the same as if the board itself had rendered BLOCKED with this reason.
    No merge attempt is spent on the FIRST few polls chasing a gate a retry
    is unlikely to change (bounded by #2149 below — it isn't a wait forever)."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=3)
    counters.last_merge_diagnostic = (
        "merge-queue: no entry found for 'w1', but 1 done work row(s) on the "
        "board match it:\n"
        "  claude-coordinator #1392 (assignment w1, branch fix-1392) — "
        "enqueue blocked by smoke gate — test verdict stale (recorded "
        "against base 5f34a46, base now ff1bd1f) (waive with --skip-smoke)"
    )
    s = approved_work()

    action = step(s, opts, counters=counters)
    assert action.kind == WAIT
    assert "not yet enqueued" in action.label
    assert "test verdict stale" in action.label
    assert counters.merge_attempts == 0
    assert counters.gate_wait_rounds == 1
    assert "1 check" in action.label


# ═══════════════════════════════════════════════════════════════════════════
# #2149: a cached gate block reason is a snapshot, not live state — the wait
# on it must be bounded and must eventually re-attempt for real, or a gate
# that clears on its own (coord-portal#50: a stale "review required" line
# reprinted ~145 times over 2h33m) is never noticed.
# ═══════════════════════════════════════════════════════════════════════════


def _blocked_diagnostic(gate: str = "review") -> str:
    return (
        "merge-queue: no entry found for 'w1', but 1 done work row(s) on the "
        "board match it:\n"
        "  claude-coordinator #1392 (assignment w1, branch fix-1392) — "
        f"enqueue blocked by {gate} gate — review required but not approved "
        "(waive with --skip-review)"
    )


def test_gate_wait_is_bounded_and_eventually_retries_for_real():
    """The exact regression: a gate reason cached from a past attempt must
    not be waited on forever. After `_MAX_GATE_WAIT_ROUNDS` cheap waits, the
    driver must fall through to a REAL `coord merge --only` attempt instead
    of reprinting the frozen reason again."""
    from coord.drive import _MAX_GATE_WAIT_ROUNDS

    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=3)
    counters.last_merge_diagnostic = _blocked_diagnostic()
    s = approved_work()

    for round_ in range(1, _MAX_GATE_WAIT_ROUNDS + 1):
        action = step(s, opts, counters=counters)
        assert action.kind == WAIT, f"round {round_} should still be a cheap wait"
        assert counters.merge_attempts == 0
        assert counters.gate_wait_rounds == round_

    # The next poll must stop waiting and spend a real attempt — this is what
    # notices a gate that has since cleared.
    action = step(s, opts, counters=counters)
    assert action.kind == RUN
    assert counters.merge_attempts == 1
    assert counters.gate_wait_rounds == 0


def test_gate_wait_never_spins_to_the_deadline():
    """coord-portal#50 in one assertion: many, many more polls than the
    incident saw must never all come back WAIT — the drive has to actually
    try the merge again well before any deadline."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=3)
    counters.last_merge_diagnostic = _blocked_diagnostic()
    s = approved_work()

    kinds = [step(s, opts, counters=counters).kind for _ in range(20)]
    assert RUN in kinds, "must eventually re-attempt instead of waiting forever"


def test_a_fresh_attempt_after_the_gate_wait_bound_resets_the_round_counter():
    """Once the bounded wait forces a real attempt, and that attempt's fresh
    diagnostic still names the same gate, the driver gets a fresh
    `_MAX_GATE_WAIT_ROUNDS`-sized budget of cheap waits again — a persistent
    but slow-clearing gate degrades to periodic re-checks, not a tight loop
    of real attempts."""
    from coord.drive import _MAX_GATE_WAIT_ROUNDS

    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=3)
    counters.last_merge_diagnostic = _blocked_diagnostic()
    s = approved_work()

    for _ in range(_MAX_GATE_WAIT_ROUNDS):
        step(s, opts, counters=counters)
    retry_action = step(s, opts, counters=counters)
    assert retry_action.kind == RUN
    assert counters.merge_attempts == 1

    # Simulate `Driver._loop` capturing the fresh attempt's output — still
    # blocked by the same gate.
    counters.last_merge_diagnostic = _blocked_diagnostic()
    action = step(s, opts, counters=counters)
    assert action.kind == WAIT
    assert counters.gate_wait_rounds == 1


def test_gate_wait_round_bound_lets_a_cleared_gate_merge_without_a_human():
    """The acceptance criterion from #2149, directly: seed a refused `coord
    merge --only`, then have the gate clear (the next real attempt lands),
    and assert the drive proceeds — no operator intervention, no waiting to
    a deadline."""
    from coord.drive import _MAX_GATE_WAIT_ROUNDS

    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=3)
    counters.last_merge_diagnostic = _blocked_diagnostic()
    s = approved_work()

    for _ in range(_MAX_GATE_WAIT_ROUNDS):
        action = step(s, opts, counters=counters)
        assert action.kind == WAIT

    # The gate cleared in the meantime — the bounded wait forces a real
    # attempt, which is what notices that.
    retry_action = step(s, opts, counters=counters)
    assert retry_action.kind == RUN
    assert retry_action.command == ("merge", "--only", "w1", "--method", "rebase")


def test_empty_status_still_retries_blind_when_the_diagnostic_names_no_gate():
    """The companion case: when the last captured diagnostic reports that
    every gate already passes (a genuine "not enqueued yet" timing gap) or
    that no board row matched at all, there is nothing to wait on — the
    bounded `--only` retry is still the right move, unchanged from before
    #2078."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    counters.last_merge_diagnostic = (
        "merge-queue: no entry found for 'w1', but 1 done work row(s) on the "
        "board match it:\n"
        "  claude-coordinator #1392 (assignment w1, branch fix-1392) — all "
        "merge gates pass; it was skipped for a non-gate reason (issue "
        "closed, branch missing from origin, or PR already merged), or the "
        "auto-enqueue scan has not run yet."
    )
    s = approved_work()

    action = step(s, opts, counters=counters)
    assert action.kind == RUN
    assert counters.merge_attempts == 1


def test_extract_gate_block_reason_parses_the_explain_missing_only_entry_line():
    from coord.drive import _extract_gate_block_reason

    assert _extract_gate_block_reason("") is None
    assert (
        _extract_gate_block_reason(
            "merge-queue: no entry found for 'w1', but 1 done work row(s) "
            "match it:\n"
            "  repo #1 (assignment w1, branch b) — enqueue blocked by "
            "review gate — review required but not approved "
            "(waive with --skip-review)"
        )
        == "review gate — review required but not approved "
        "(waive with --skip-review)"
    )
    assert (
        _extract_gate_block_reason(
            "  repo #1 (assignment w1, branch b) — all merge gates pass; "
            "it was skipped for a non-gate reason ..."
        )
        is None
    )


def test_human_required_merge_is_terminal_with_the_override_recipe():
    action = step(approved_work(merge_status="HUMAN_REQUIRED", merge_reason="semantic"))
    assert action.is_exit
    assert "--override-human-required" in action.message
    assert "semantic" in action.message


@pytest.mark.parametrize("status", ["HUMAN_REQUIRED", "human_required"])
def test_human_required_is_matched_case_insensitively(status):
    assert step(approved_work(merge_status=status)).is_exit


def test_human_required_message_claims_a_give_up_for_an_ordinary_conflict():
    """#3871: the generic exit text only claims "an automated conflict-fix
    already gave up" when `conflict_fix_actually_gave_up` confirms one
    actually did — an ordinary mechanical give-up message qualifies."""
    action = step(approved_work(
        merge_status="HUMAN_REQUIRED",
        merge_reason=(
            "Pull request #1 is not mergeable; conflict-fix worker did "
            "not resolve. Manual rebase required."
        ),
    ))
    assert action.is_exit
    assert "An automated conflict-fix already gave up." in action.message


def test_human_required_message_does_not_claim_a_give_up_when_head_unmoved():
    """#3871: a "branch head did not move" latch means the leg never
    actually pushed — no real conflict defeated it, so the exit text must
    not say one did."""
    action = step(approved_work(
        merge_status="HUMAN_REQUIRED",
        merge_reason=(
            "Pull request #1 is not mergeable; the conflict-fix worker "
            "completed but the branch head did not move (still abc123) "
            "— the push appears to be missing or was rejected, and a "
            "fresh automated conflict-fix could not be dispatched (no "
            "capable machine, or one already active) — push the fix by "
            "hand, or re-run `coord merge` once a machine is free."
        ),
    ))
    assert action.is_exit
    assert "An automated conflict-fix already gave up." not in action.message
    assert "No conflict-fix worker was defeated by a real conflict" in action.message


def test_a_conflict_runs_coord_merge_rather_than_waiting_forever():
    """#1474: `dispatch_conflict_fix` has exactly two sanctioned callers — an
    actual `coord merge` run, and the semantic-escalation variant reachable
    only from `coord resume` (human-invoked). A bare `_wait()` here means
    NOTHING ever dispatches the fix worker — the exact deadlock that stalled
    #1453/#1461 for ~14 hours. The regression test that would have caught
    it: CONFLICT must yield a RUN action (the `coord merge --only <aid>`
    that actually runs `classify_conflict` + `dispatch_conflict_fix`), not a
    WAIT with nothing behind it.
    """
    action = step(approved_work(merge_status="CONFLICT"))
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")


def test_conflict_retries_are_bounded_by_the_same_merge_attempt_cap():
    """CONFLICT falls through to the same bounded retry as every other
    non-terminal merge status — a `coord merge --only` that keeps landing
    back on CONFLICT must still terminate, not spin until the deadline."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(merge_status="CONFLICT")

    assert step(s, opts, counters=counters).kind == RUN
    assert step(s, opts, counters=counters).kind == RUN
    exhausted = step(s, opts, counters=counters)
    assert exhausted.is_exit
    assert "merge attempted 2 times without landing" in exhausted.message


def test_a_conflict_with_an_active_conflict_fix_waits_instead_of_re_dispatching():
    """Once a conflict-fix worker is actually dispatched, it is a
    `type="conflict-fix"` row scoped to this same issue — `decide()`'s own
    ``active_count`` gate (checked before the merge stage is ever reached)
    must park the run there, never re-attempt `coord merge --only` while one
    is already in flight. This is what makes the #1474 fix safe: RUN once
    to dispatch, then the board itself — not a flag `_decide_merge` has to
    track — is what prevents a duplicate dispatch on the next poll.
    """
    action = step(
        approved_work(
            merge_status="CONFLICT",
            active_count=1,
            active_types=("conflict-fix",),
        )
    )
    assert action.kind == WAIT


def test_a_blocked_merge_waits_and_reports_the_gate():
    action = step(approved_work(merge_status="BLOCKED", merge_reason="CI running"))
    assert action.kind == WAIT
    assert "CI running" in action.label


# ═══════════════════════════════════════════════════════════════════════════
# #1891: a CI verdict that has not arrived must not consume merge budget —
# checked off `merge_reason` (which falls back to the raw queue row's own
# persisted `error` when the board's live re-evaluation comes back empty),
# NOT off `merge_status` — so this fires regardless of whatever `merge_status`
# happens to read: "", "PENDING", "READY", or "BLOCKED" are all real values
# the board can show for the exact same still-pending checks, depending on
# whether `_gate_refresher`'s periodic snapshot caught up with a live `coord
# merge` attempt's own fresher read. See `coord.merge_queue.CI_PENDING_PREFIX`.
#
# #2814: budget-safe no longer means inert. The wait used to be a bare
# `_wait()` that made no `coord merge` call at all — fine on the HTTP
# `/board` path (the daemon's own `_gate_refresher` tick keeps the board
# fresh underneath it), but `BoardFetcher._fetch_local`'s standalone
# daemon-host path never computes a `merge_plan`, so nothing was ever
# rewriting the persisted `error` once CI actually resolved — a drive could
# park on a byte-identical line for the full 240m deadline, hours after CI
# went green. It is now a real, `--only`-scoped `coord merge` RUN action
# every poll, still exempt from `counters.merge_attempts` (see below), so it
# stays budget-safe while actually re-observing CI each time.
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("status", ["", "PENDING", "READY", "BLOCKED"])
def test_checks_pending_retries_for_real_regardless_of_which_status_the_board_shows(
    status,
):
    """The board can legitimately show any of these for the SAME still-pending
    checks (see the module comment above) — every one of them dispatches the
    same real, attempt-exempt `coord merge --only` re-check, as long as
    `merge_reason` names the pending checks."""
    action = step(
        approved_work(
            merge_status=status,
            merge_reason="CI running: build, lint",
        )
    )
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")
    assert action.serialize_merge is True
    assert "CI running: build, lint" in action.label
    assert "not spending an attempt" in action.label


def test_checks_pending_retries_for_real_without_spending_an_attempt():
    """Acceptance (#1891/#2814): `merge_attempts` does not increase across
    several polls while checks remain pending — the exact accounting bug the
    GitHub Actions outage of 2026-08-06 hit: three attempts, then `_die()`,
    for an entry whose checks were merely starved of runners, not failing —
    but each poll still dispatches a real `coord merge --only` RUN (#2814),
    so the persisted `error` (and, once CI resolves, the merge itself) keeps
    getting refreshed instead of freezing on a stale snapshot."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(merge_status="", merge_reason="CI running: build")

    for _ in range(5):
        action = step(s, opts, counters=counters)
        assert action.kind == RUN
        assert action.command == ("merge", "--only", "w1", "--method", "rebase")
        assert counters.merge_attempts == 0


def test_pending_status_whose_own_last_attempt_saw_ci_running_does_not_spend_an_attempt():
    """#4483 (quadraui#3885): the board's own `merge_reason` can lag this
    drive's own last `coord merge --only` attempt — a status='PENDING'
    reading with NO reason at all, right after a conflict-fix rebase
    restarted CI, while that same last attempt's own captured diagnostic
    plainly read `checks_pending — CI running: ...`. The
    `is_ci_pending_reason(state.merge_reason)` branch above cannot catch
    this (merge_reason is empty, not a status=="" case), but this drive's
    own first-hand diagnostic already answers the question — no attempt
    should be spent re-learning it."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    counters.last_merge_diagnostic = (
        "  quadraui #3885 (fix-3885): checks_pending — CI running: build, "
        "test, gtk, quadraui-py\n\nSummary (--only): pending=1"
    )
    s = approved_work(merge_status="PENDING", merge_reason="")

    for _ in range(5):
        action = step(s, opts, counters=counters)
        assert action.kind == RUN
        assert action.command == ("merge", "--only", "w1", "--method", "rebase")
        assert counters.merge_attempts == 0


def test_pending_status_with_a_stale_ci_running_diagnostic_eventually_spends_once_resolved():
    """Once a FRESH attempt's diagnostic no longer names CI as still
    running (the status quo once it resolves one way or the other), this
    drive falls back to spending an ordinary attempt — the #4483 exemption
    only ever defers, never waives, the budget."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    counters.last_merge_diagnostic = (
        "  quadraui #3885 (fix-3885): checks_failed — checks failed: build "
        "(failure)"
    )
    s = approved_work(merge_status="PENDING", merge_reason="")

    action = step(s, opts, counters=counters)
    assert action.kind == RUN
    assert counters.merge_attempts == 1


def test_checks_pending_reason_is_recognised_via_the_shared_predicate_not_ad_hoc_text():
    """Guards against a future edit accidentally narrowing the match to the
    board-render wording only — `process()`'s live `entry.error` uses the
    identical `CI_PENDING_PREFIX`, and both must keep working."""
    from coord.merge_queue import CI_PENDING_PREFIX, is_ci_pending_reason

    assert is_ci_pending_reason(f"{CI_PENDING_PREFIX} build")
    assert not is_ci_pending_reason("checks failed: build (failure)")
    assert not is_ci_pending_reason("")
    assert not is_ci_pending_reason(None)


def test_a_genuinely_failed_check_still_walks_the_bounded_retry_path():
    """Regression guard: this fix must not be readable as "ignore CI
    failures". A `checks_failed` reason — even reaching the drive through the
    SAME empty/PENDING/READY `merge_status` gap `checks_pending` can — is not
    an `is_ci_pending_reason` match, so it falls through unchanged to the
    existing bounded retry (RUN, capped, then exhausted)."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(merge_status="", merge_reason="checks failed: build (failure)")

    assert step(s, opts, counters=counters).kind == RUN
    assert counters.merge_attempts == 1
    assert step(s, opts, counters=counters).kind == RUN
    assert counters.merge_attempts == 2
    exhausted = step(s, opts, counters=counters)
    assert exhausted.is_exit
    assert "merge attempted 2 times without landing" in exhausted.message


def test_a_genuinely_failed_check_reported_as_blocked_still_just_waits_like_before():
    """When the board DOES correctly render `BLOCKED` for a failed check (the
    common case), behaviour is byte-for-byte unchanged from before #1891 —
    same as `test_a_blocked_merge_waits_and_reports_the_gate`, just with the
    CI-failed wording instead of CI-running."""
    action = step(approved_work(merge_status="BLOCKED", merge_reason="CI failed: build (failure)"))
    assert action.kind == WAIT
    assert "CI failed" in action.label


# ═══════════════════════════════════════════════════════════════════════════
# #1892: the sibling case — a CI verdict DID arrive, but every failing check
# carried no verdict about the code (never assigned a runner, or died before
# checkout). `coord merge`'s own live attempt auto-reruns CI for this case;
# the drive must not retry `coord merge` in a way that spends its
# merge-attempt budget on a no-op observation.
#
# #2814: on `BoardFetcher._fetch_local` (the standalone `coord drive` path)
# nothing periodic ever makes that "own live attempt" — see the #2814 module
# comment above `_decide_merge`'s CI-reason block — so this now dispatches
# the same real, attempt-exempt `coord merge --only` re-check every poll
# instead of a bare `_wait()`, exactly like #1891/#2347/#2252.
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("status", ["", "PENDING", "READY", "BLOCKED"])
def test_ci_infra_failure_retries_for_real_regardless_of_which_status_the_board_shows(
    status,
):
    action = step(
        approved_work(
            merge_status=status,
            merge_reason=(
                "CI infra: no-gh-on-path (cancelled) — no verdict about the "
                "code (never assigned a runner, or died before checkout)"
            ),
        )
    )
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")
    assert action.serialize_merge is True
    assert "auto-rerunning" in action.label
    assert "not spending an attempt" in action.label


def test_ci_infra_failure_retries_for_real_without_spending_an_attempt():
    """Acceptance (#1892/#2814): a PR whose failures are ALL verdictless does
    not consume a drive merge attempt across several polls, but — unlike the
    old bare `_wait()` — each poll still dispatches a real `coord merge
    --only` RUN, so `ci_infra_reruns` (and the persisted `error`) keep
    advancing on the standalone path instead of freezing on a stale
    snapshot (see the #2814 module comment above `_decide_merge`'s CI-reason
    block)."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(
        merge_status="",
        merge_reason="CI infra: e2e (failure) — no verdict about the code",
    )

    for _ in range(5):
        action = step(s, opts, counters=counters)
        assert action.kind == RUN
        assert action.command == ("merge", "--only", "w1", "--method", "rebase")
        assert counters.merge_attempts == 0


def test_ci_infra_reason_is_recognised_via_the_shared_predicate_not_ad_hoc_text():
    from coord.merge_queue import CI_INFRA_PREFIX, is_ci_infra_reason

    assert is_ci_infra_reason(f"{CI_INFRA_PREFIX} e2e (failure)")
    assert not is_ci_infra_reason("checks failed: build (failure)")
    assert not is_ci_infra_reason("CI running: build")
    assert not is_ci_infra_reason("")
    assert not is_ci_infra_reason(None)


def test_a_genuinely_failed_check_is_not_read_as_ci_infra():
    """Regression guard (acceptance criterion): a PR with ANY genuinely
    failed check must behave exactly as today — a plain 'checks failed: ...'
    reason (no CI_INFRA_PREFIX) still walks the bounded retry path, exactly
    like test_a_genuinely_failed_check_still_walks_the_bounded_retry_path."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(
        merge_status="",
        merge_reason=(
            "checks failed: build (failure) — auto-rerun budget exhausted "
            "(2/2); needs a human"
        ),
    )

    assert step(s, opts, counters=counters).kind == RUN
    assert counters.merge_attempts == 1


# ═══════════════════════════════════════════════════════════════════════════
# #2347: a THIRD sibling case, checked right after #1891 — the check-list
# FETCH itself failed (GitHub unreachable: a transient `gh pr checks` HTTP
# 5xx, an auth blip), so there is no CI verdict of ANY shape yet, not even a
# genuine "still running" one. `coord merge`'s own live attempt tracks a
# bounded count of consecutive fetch failures for this and keeps waiting
# either way — there is no CI to rerun and no gate to re-test, only more real
# time (GitHub answering again). The drive must not retry `coord merge` in a
# way that spends its merge-attempt budget on a no-op observation.
#
# #2814: same standalone-path gap as #1891/#1892/#2252 — nothing periodic
# makes that "own live attempt" on `BoardFetcher._fetch_local` (see the
# #2814 module comment above `_decide_merge`'s CI-reason block), so this now
# dispatches the same real, attempt-exempt `coord merge --only` re-check
# every poll instead of a bare `_wait()`.
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("status", ["", "PENDING", "READY", "BLOCKED"])
def test_ci_unreadable_retries_for_real_regardless_of_which_status_the_board_shows(
    status,
):
    action = step(
        approved_work(
            merge_status=status,
            merge_reason=(
                "CI unreadable: coord: could not read CI status for "
                "acme/api#99 (HTTP 503) (unknown) — GitHub could not be "
                "reached to read CI status; this is not a CI result"
            ),
        )
    )
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")
    assert action.serialize_merge is True
    assert "GitHub could not be reached" in action.label
    assert "not spending an attempt" in action.label


def test_ci_unreadable_retries_for_real_without_spending_an_attempt():
    """Acceptance (#2347/#2814): a PR whose CI status could not be read from
    GitHub does not consume a drive merge attempt across several polls, but
    each poll still dispatches a real `coord merge --only` RUN — mirroring
    the identical #1891/#1892/#2252 guarantees, so `ci_unreadable_reruns`
    (and the persisted `error`) keep advancing instead of freezing on a
    stale snapshot on the standalone path."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(
        merge_status="",
        merge_reason=(
            "CI unreadable: coord: could not read CI status for "
            "acme/api#99 (HTTP 503) (unknown) — GitHub could not be "
            "reached to read CI status; this is not a CI result"
        ),
    )

    for _ in range(5):
        action = step(s, opts, counters=counters)
        assert action.kind == RUN
        assert action.command == ("merge", "--only", "w1", "--method", "rebase")
        assert counters.merge_attempts == 0


def test_ci_unreadable_reason_is_recognised_via_the_shared_predicate_not_ad_hoc_text():
    from coord.merge_queue import CI_UNREADABLE_PREFIX, is_ci_unreadable_reason

    assert is_ci_unreadable_reason(f"{CI_UNREADABLE_PREFIX} build (unknown)")
    assert not is_ci_unreadable_reason("checks failed: build (failure)")
    assert not is_ci_unreadable_reason("CI running: build")
    assert not is_ci_unreadable_reason("CI infra: build (cancelled)")
    assert not is_ci_unreadable_reason("")
    assert not is_ci_unreadable_reason(None)


def test_a_genuinely_failed_check_is_not_read_as_ci_unreadable():
    """Regression guard: a plain 'checks failed: ...' reason (no
    CI_UNREADABLE_PREFIX) still walks the bounded retry path, exactly like
    test_a_genuinely_failed_check_still_walks_the_bounded_retry_path."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(
        merge_status="",
        merge_reason="checks failed: build (failure)",
    )

    assert step(s, opts, counters=counters).kind == RUN
    assert counters.merge_attempts == 1


# ═══════════════════════════════════════════════════════════════════════════
# #2704: the branch head itself could not be read (GitHub unreachable, `gh`
# unauthenticated, or a rate limit) — `coord.merge_queue.
# UNKNOWN_BRANCH_HEAD_REASON`. Before #2704 this fabricated a "review
# required but not approved" refusal (fails CLOSED with the WRONG reason) or
# a silently-passing smoke gate (fails OPEN). Now it is its own gate kind:
# the drive re-probes (or waits, while GitHub's shared backoff is active)
# rather than escalate a re-review/Test re-run for a gate nothing here
# actually refused.
#
# #3479: a bare `_wait()` here used to be the WHOLE story — nothing ever
# re-probed, so a latched reason from a cleared outage got re-read forever
# (quadraui#1083: 309 consecutive polls over 2.5h while GitHub was fully
# healthy, because the real block — a failing CI check — sat a few lines
# further down in `_decide_merge` and this arm always returned first). Now
# the arm checks the shared GitHub backoff (`verifier.github_backoff_active()`)
# before deciding: active → still a bare wait, no probe issued; clear →
# dispatch the SAME budget-exempt real `coord merge --only <aid>` re-check
# the CI-unreadable arm uses, which is what actually reaches a fresh
# CI-failed → ci-fix dispatch instead of a fabricated reading.
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("status", ["", "PENDING", "READY", "BLOCKED"])
def test_unknown_branch_head_waits_regardless_of_status_when_backoff_active(status):
    """#3479: while GitHub's shared backoff IS active, this arm must still
    be a bare wait — hammering GitHub mid-backoff only prolongs it (#2809)."""
    from coord.merge_queue import UNKNOWN_BRANCH_HEAD_REASON

    verifier = FakeVerifier(github_backoff=True)
    action = step(
        approved_work(merge_status=status, merge_reason=UNKNOWN_BRANCH_HEAD_REASON),
        verifier=verifier,
    )
    assert action.kind == WAIT
    assert "branch head unknown" in action.label
    assert "backoff active" in action.label
    assert verifier.github_backoff_calls == 1


def test_unknown_branch_head_never_spends_an_attempt_while_backoff_active():
    from coord.merge_queue import UNKNOWN_BRANCH_HEAD_REASON

    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    verifier = FakeVerifier(github_backoff=True)
    s = approved_work(merge_status="", merge_reason=UNKNOWN_BRANCH_HEAD_REASON)

    for _ in range(5):
        action = step(s, opts, counters=counters, verifier=verifier)
        assert action.kind == WAIT
        assert counters.merge_attempts == 0


def test_unknown_branch_head_does_not_escalate_a_fabricated_review_refusal():
    """#2704's core repro: the driver's OWN cached view already shows
    `review_verdict='approve'` (`approved_work`'s default) — exactly the
    incident's shape, where the approval WAS for the current head and
    `coord merge` simply couldn't confirm it. Before the fix this reason
    would have been classified as the "review" gate kind, and — because the
    driver's view contradicts a plain "review" refusal — escalated via
    `_merge_gate_divergence` proposing `coord review-reaffirm` for a review
    nothing actually refused. It must instead be its own kind and never
    escalate — regardless of whether the backoff check lands it on a wait
    or a re-check (#3479)."""
    from coord.merge_queue import UNKNOWN_BRANCH_HEAD_REASON

    action = step(
        approved_work(merge_status="BLOCKED", merge_reason=UNKNOWN_BRANCH_HEAD_REASON),
        verifier=FakeVerifier(github_backoff=True),
    )
    assert action.kind == WAIT
    assert not action.is_exit


def test_merge_gate_kind_recognises_unknown_branch_head_as_its_own_kind():
    from coord.drive import _merge_gate_kind
    from coord.merge_queue import UNKNOWN_BRANCH_HEAD_REASON

    assert _merge_gate_kind(UNKNOWN_BRANCH_HEAD_REASON) == "unknown_head"
    # Regression guard: must never be swallowed into "review" just because
    # `merge_gate_failures` reports it under `gate="review"`.
    assert _merge_gate_kind(UNKNOWN_BRANCH_HEAD_REASON) != "review"


# ═══════════════════════════════════════════════════════════════════════════
# #4330: a CONFIRMED-permanent branch absence (GitHub's own 404, not a
# transient read failure) must escalate on first encounter — the #3479
# wait/re-probe arm just above exists specifically for a probe that CAN
# still recover, and re-probing a dead branch forever would just keep
# reporting the identical confirmation every tick, which is exactly the
# claude-coordinator#3261/#3226 incident this closes.
# ═══════════════════════════════════════════════════════════════════════════


def test_confirmed_branch_gone_escalates_instead_of_waiting():
    from coord.merge_queue import unknown_branch_head_reason
    from coord.github_ops import GhBranchNotFoundError

    gate_reason = unknown_branch_head_reason(
        GhBranchNotFoundError("gh api ... failed: HTTP 404: Not Found")
    )
    action = step(
        approved_work(merge_status="BLOCKED", merge_reason=gate_reason),
        verifier=FakeVerifier(github_backoff=True),  # must not matter either way
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert "branch_confirmed_gone" in action.message
    assert "--drop" in action.message


def test_confirmed_branch_gone_escalates_even_with_backoff_clear():
    from coord.merge_queue import unknown_branch_head_reason
    from coord.github_ops import GhBranchNotFoundError

    gate_reason = unknown_branch_head_reason(
        GhBranchNotFoundError("gh api ... failed: HTTP 404: Not Found")
    )
    action = step(
        approved_work(merge_status="BLOCKED", merge_reason=gate_reason),
        verifier=FakeVerifier(github_backoff=False),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED


# ═══════════════════════════════════════════════════════════════════════════
# #3479: the re-probe itself — the #2704 wait arm must re-evaluate the gate
# once GitHub's shared backoff is no longer active, rather than latch onto
# the stale reason forever (quadraui#1083).
# ═══════════════════════════════════════════════════════════════════════════


def test_unknown_branch_head_reprobes_for_real_once_backoff_clears():
    """No active backoff: the drive's next decision must be a REAL
    (non-dry-run) `coord merge --only <aid>` re-check — never a bare
    `_wait()` — because that live attempt is what actually re-evaluates
    every gate (including a failing CI check) and reaches the SAME
    `checks_failed` → ci-fix dispatch path the quadraui#1083 incident's
    manual recovery (`coord merge --only <aid>`) took by hand."""
    from coord.merge_queue import UNKNOWN_BRANCH_HEAD_REASON

    verifier = FakeVerifier(github_backoff=False)
    counters = DriveCounters()
    s = approved_work(
        merge_status="BLOCKED",
        merge_reason=UNKNOWN_BRANCH_HEAD_REASON,
        merge_aid="m1",
    )
    action = step(s, counters=counters, verifier=verifier)

    assert action.kind == RUN
    assert action.command[:3] == ("merge", "--only", "m1")
    assert not action.is_exit
    # Budget-exempt, same as the CI-unreadable sibling arm (#2347/#2704):
    # an indefinitely-unreachable GitHub can never exhaust
    # `--max-merge-attempts` through THIS arm.
    assert counters.merge_attempts == 0
    assert verifier.github_backoff_calls == 1


def test_unknown_branch_head_reprobe_never_spends_an_attempt_across_polls():
    from coord.merge_queue import UNKNOWN_BRANCH_HEAD_REASON

    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    verifier = FakeVerifier(github_backoff=False)
    s = approved_work(merge_status="", merge_reason=UNKNOWN_BRANCH_HEAD_REASON)

    for _ in range(5):
        action = step(s, opts, counters=counters, verifier=verifier)
        assert action.kind == RUN
        assert counters.merge_attempts == 0


def test_unknown_branch_head_reprobe_checks_backoff_before_every_dispatch():
    """The backoff check is consulted on every poll — a backoff recorded
    BETWEEN two polls (e.g. this same `coord merge --only` re-check itself
    tripping a fresh 403) must be honoured on the very next one, not just
    the first."""
    from coord.merge_queue import UNKNOWN_BRANCH_HEAD_REASON

    s = approved_work(merge_status="", merge_reason=UNKNOWN_BRANCH_HEAD_REASON)

    clear_verifier = FakeVerifier(github_backoff=False)
    action = step(s, verifier=clear_verifier)
    assert action.kind == RUN

    active_verifier = FakeVerifier(github_backoff=True)
    action = step(s, verifier=active_verifier)
    assert action.kind == WAIT


# ═══════════════════════════════════════════════════════════════════════════
# #2947 (follow-up to #2687): the UAT gate. `coord/merge_queue.py` reports a
# missing/failed UAT verdict with the same `MergeGateFailure` shape as smoke
# and review, but before this fix `_merge_gate_kind` had no marker for it —
# every UAT block fell through the "real, persistent gate, wait cheaply" arm
# in `_effective_merge_gate_reason`, and the drive spent real `coord merge`
# attempts against a gate only a human can clear via `coord uat <id>
# --passed`, hit `max_merge_attempts`, and died with a terminal `blocked`
# drive-queue entry nothing re-evaluates.
# ═══════════════════════════════════════════════════════════════════════════

UAT_VERDICT_MISSING = (
    "uat verdict missing — preview: https://pr-123.natal-chart.pages.dev "
    "— run: coord uat w1 --passed|--failed"
)
UAT_VERDICT_FAILED = (
    "uat verdict FAILED: layout broke on mobile — preview: "
    "https://pr-123.natal-chart.pages.dev — run: coord uat w1 --passed|--failed"
)


def test_merge_gate_kind_recognises_uat_as_its_own_kind():
    from coord.drive import _merge_gate_kind

    assert _merge_gate_kind(UAT_VERDICT_MISSING) == "uat"
    assert _merge_gate_kind(UAT_VERDICT_FAILED) == "uat"
    # Regression guard: must never be swallowed into "review"/"smoke" — a UAT
    # block names neither.
    assert _merge_gate_kind(UAT_VERDICT_MISSING) not in ("review", "smoke")


@pytest.mark.parametrize("status", ["", "PENDING", "READY", "BLOCKED"])
def test_uat_gate_waits_regardless_of_which_status_the_board_shows(status):
    action = step(approved_work(merge_status=status, merge_reason=UAT_VERDICT_MISSING))
    assert action.kind == WAIT
    assert "UAT" in action.label
    assert "not retrying" in action.label
    # #2687: the exact clearing command and the resolved preview URL must
    # reach this driver's own STATUS:/coord status surface verbatim, not be
    # summarised away.
    assert "coord uat w1 --passed|--failed" in action.label
    assert "https://pr-123.natal-chart.pages.dev" in action.label


def test_uat_gate_never_spends_a_merge_attempt():
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(merge_status="", merge_reason=UAT_VERDICT_MISSING)

    for _ in range(5):
        action = step(s, opts, counters=counters)
        assert action.kind == WAIT
        assert counters.merge_attempts == 0


def test_uat_gate_does_not_escalate_a_fabricated_review_or_smoke_refusal():
    """The driver's own cached view already shows `review_verdict='approve'`
    and `work_test_state='passed'` (`approved_work`'s defaults). A UAT block
    must not be misread as a smoke/review divergence and escalate a
    re-test/re-review for a gate that was never actually about either —
    `_merge_gate_divergence` deliberately has no `"uat"` arm, so this only
    stays true if `_decide_merge` intercepts `"uat"` before that check runs."""
    action = step(approved_work(merge_status="BLOCKED", merge_reason=UAT_VERDICT_FAILED))
    assert action.kind == WAIT
    assert not action.is_exit


def test_uat_gate_reached_via_the_diagnostic_fallback_still_waits():
    """#2229 shape: the board's live reason names no gate (`merge_status=
    'READY'`, `merge_reason=''`), but this driver's OWN last `coord merge
    --only` attempt already captured the UAT refusal verbatim. Must still
    classify and wait, not fall into the bounded retry that burns attempts —
    mirroring `test_stale_smoke_only_in_the_captured_diagnostic_takes_the_
    retest_arm`'s shape, but for a gate with no automated retest arm at all."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(merge_status="READY", merge_reason="")
    counters.last_merge_diagnostic = (
        f"  gate uat: {UAT_VERDICT_MISSING} — will block this merge\n"
    )

    action = step(s, opts, counters=counters)
    assert action.kind == WAIT
    assert "UAT" in action.label
    assert counters.merge_attempts == 0


# ═══════════════════════════════════════════════════════════════════════════
# #3201: a FAILED UAT verdict (never a missing one) is actionable feedback —
# it must dispatch a same-branch fix leg carrying the reason, the same shape
# `coord test --fail --reason` already has, bounded by the same `fix_rounds`
# budget the test-failed/request-changes arms share, and escalate once that
# budget is spent (a UAT verdict that keeps failing is a design disagreement,
# not a bug).
# ═══════════════════════════════════════════════════════════════════════════


def test_uat_gate_dispatches_a_same_branch_fix_when_the_latest_verdict_failed():
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason=UAT_VERDICT_FAILED,
            work_uat_state="failed",
            work_uat_reason="layout broke on mobile",
        )
    )
    assert action.kind == RUN
    assert action.command[:4] == ("fix", "w1", "--force", "--guidance")
    assert "layout broke on mobile" in action.command[4]
    assert "UAT failed" in action.label
    assert "fix round 1/" in action.label


def test_uat_gate_never_dispatches_a_fix_for_a_missing_verdict():
    """The issue's own guard rail: absence means nobody has looked yet, so a
    missing (not failed) verdict must still just wait — even though
    `merge_reason` names the identical "uat" gate kind."""
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason=UAT_VERDICT_MISSING,
            work_uat_state="",
            work_uat_reason="",
        )
    )
    assert action.kind == WAIT
    assert not action.is_exit


def test_uat_gate_ignores_a_failed_verdict_with_no_recorded_reason():
    """Mirrors the #2596 empty-test-reason guard: a `uat_state='failed'` with
    nothing in `uat_reason` is not a brief a fix worker can act on, so this
    must not dispatch — same posture as a missing verdict."""
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason=UAT_VERDICT_FAILED,
            work_uat_state="failed",
            work_uat_reason="   ",
        )
    )
    assert action.kind == WAIT
    assert not action.is_exit


def test_uat_fix_briefing_attributes_a_customer_verdict():
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason=UAT_VERDICT_FAILED,
            work_uat_state="failed",
            work_uat_reason="the checkout button is unreadable on dark mode",
            work_uat_actor="customer",
        )
    )
    assert action.kind == RUN
    assert "customer" in action.command[4].lower()


def test_uat_fix_briefing_attributes_an_operator_verdict_by_default():
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason=UAT_VERDICT_FAILED,
            work_uat_state="failed",
            work_uat_reason="layout broke on mobile",
            work_uat_actor="",
        )
    )
    assert action.kind == RUN
    assert "operator" in action.command[4].lower()


def test_uat_fix_dispatch_is_bounded_by_max_fix_rounds_then_escalates():
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_fix_rounds=2)
    s = approved_work(
        merge_status="BLOCKED",
        merge_reason=UAT_VERDICT_FAILED,
        work_uat_state="failed",
        work_uat_reason="layout broke on mobile",
    )

    first = step(s, opts, counters=counters)
    assert first.kind == RUN
    # #3214: `decide()` no longer spends a fix round just for DECIDING to
    # dispatch (only a confirmed subprocess success does, via
    # `Driver._loop`) — simulate that confirmation here, the way a real
    # poll cycle's successful `coord fix` would.
    counters.fix_rounds += 1
    second = step(s, opts, counters=counters)
    assert second.kind == RUN
    counters.fix_rounds += 1
    exhausted = step(s, opts, counters=counters)
    assert exhausted.is_exit
    assert exhausted.exit_code == EXIT_ESCALATED
    assert "uat" in exhausted.message.lower()
    assert "layout broke on mobile" in exhausted.message


def test_uat_fix_dispatch_respects_max_fix_rounds_zero():
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason=UAT_VERDICT_FAILED,
            work_uat_state="failed",
            work_uat_reason="layout broke on mobile",
        ),
        DriveOptions(machine="precision", max_fix_rounds=0),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED


def test_uat_fix_dispatch_shares_the_fix_rounds_budget_with_test_failures():
    """The issue's own guard rail bounds "the loop" — singular — the way the
    fix budget already bounds test failures, not a second independent
    counter. One fix round already spent on a failed TEST verdict must count
    against a SUBSEQUENT UAT failure's budget on the same issue."""
    counters = DriveCounters(fix_rounds=1)
    opts = DriveOptions(machine="precision", max_fix_rounds=2)
    s = approved_work(
        merge_status="BLOCKED",
        merge_reason=UAT_VERDICT_FAILED,
        work_uat_state="failed",
        work_uat_reason="layout broke on mobile",
    )

    only_round_left = step(s, opts, counters=counters)
    assert only_round_left.kind == RUN
    counters.fix_rounds += 1  # #3214: simulate `Driver._loop` confirming it
    exhausted = step(s, opts, counters=counters)
    assert exhausted.is_exit
    assert exhausted.exit_code == EXIT_ESCALATED


def test_uat_gate_still_waits_on_smoke_or_review_divergence_precedence():
    """A failed UAT verdict must not be misread as a smoke/review divergence
    even once it dispatches a fix — `_merge_gate_divergence` deliberately has
    no `"uat"` arm, so this only stays true if `_decide_merge` intercepts
    `"uat"` (both the wait and the new fix-dispatch shapes) before that check
    runs."""
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason=UAT_VERDICT_FAILED,
            work_uat_state="failed",
            work_uat_reason="layout broke on mobile",
        )
    )
    assert action.kind == RUN
    assert action.command[0] == "fix"


# ═══════════════════════════════════════════════════════════════════════════
# #3214: format-converter#6 — a UAT fix-up dispatch (`coord fix --force`)
# that times out used to kill the WHOLE drive session with `exit_code=1`,
# twice, 19 minutes apart — the exact "continue by hand" outcome #3201
# existed to remove, and the issue was simultaneously sitting `waiting` in
# the drive queue the whole time. A dispatch that never reached a worker is
# an INFRASTRUCTURE failure, not a rejected fix: it must retry a bounded
# number of times, then park with the dispatch error named, WITHOUT dying
# and WITHOUT spending a fix round on an attempt that was never dispatched.
# ═══════════════════════════════════════════════════════════════════════════


def test_uat_fixup_dispatch_action_retries_on_a_transient_failure_instead_of_dying():
    """`on_error="warn"` is what lets `Driver._loop` retry next poll instead
    of raising `DriveError` and exiting 1 — the #3214 defect verbatim."""
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason=UAT_VERDICT_FAILED,
            work_uat_state="failed",
            work_uat_reason="layout broke on mobile",
        )
    )
    assert action.kind == RUN
    assert action.on_error == "warn"
    # `dispatch_kind` is what `Driver._loop` reads to track the bounded
    # retry counter and write the "dispatched"/"could not be dispatched"
    # audit events — see the field's own docstring.
    assert action.dispatch_kind == "uat_fixup"


def test_uat_fixup_dispatch_does_not_spend_a_fix_round_just_by_being_decided():
    """#2096 "unconfirmed success is a defect": `decide()` only ever DECIDES
    to try a dispatch — it cannot know the subprocess will succeed. Spending
    `fix_rounds` here (before `Driver._loop` ever ran the command) would
    silently eat the "design disagreement" budget on dispatch attempts that
    never reached a worker."""
    counters = DriveCounters()
    s = approved_work(
        merge_status="BLOCKED",
        merge_reason=UAT_VERDICT_FAILED,
        work_uat_state="failed",
        work_uat_reason="layout broke on mobile",
    )
    step(s, counters=counters)
    assert counters.fix_rounds == 0
    # ...but the label still narrates the round this attempt WOULD be, so an
    # operator watching the pane sees "fix round 1/3" on the very first try.
    action = step(s, counters=counters)
    assert "fix round 1/" in action.label


def test_uat_fixup_dispatch_parks_after_the_retry_limit_without_spending_a_fix_round():
    """Once `Driver._loop` has already recorded
    `_UAT_FIXUP_DISPATCH_RETRY_LIMIT` consecutive dispatch failures (the
    ONLY way this counter ever advances — see the field's docstring),
    `decide()` must stop retrying and park instead — even though
    `fix_rounds` itself was never touched and the design-disagreement budget
    is nowhere near exhausted."""
    counters = DriveCounters(
        uat_fixup_dispatch_failures=_UAT_FIXUP_DISPATCH_RETRY_LIMIT,
        last_uat_fixup_dispatch_error="error: dispatch failed: timed out",
    )
    opts = DriveOptions(machine="precision", max_fix_rounds=3)
    s = approved_work(
        merge_status="BLOCKED",
        merge_reason=UAT_VERDICT_FAILED,
        work_uat_state="failed",
        work_uat_reason="layout broke on mobile",
    )

    action = step(s, opts, counters=counters)
    assert action.is_exit
    # #1844's contract, reused here on purpose: EXIT_DISPATCH_REFUSED is what
    # lets `coord/drive_queue.py`'s tick block this entry WITHOUT spending a
    # queue launch attempt — never EXIT_ESCALATED, which still spends one.
    assert action.exit_code == EXIT_DISPATCH_REFUSED
    assert "timed out" in action.message
    assert f"{_UAT_FIXUP_DISPATCH_RETRY_LIMIT} attempt" in action.message
    assert action.command[:2] == ("escalate", "record")
    assert counters.fix_rounds == 0


def test_uat_fixup_dispatch_park_retry_command_survives_a_single_quote_in_the_reason():
    """Reviewer nit on #3214: `work_uat_reason` is free-text an operator or
    a UAT reviewer typed — it can itself contain a single quote (e.g. "the
    button's label is wrong"). The parked action's message embeds a
    hand-runnable ``coord fix ... --guidance <reason>`` command for the
    operator to copy-paste; a bare ``f"'{reason}'"`` wrap breaks out of its
    own quoting the moment the reason contains a ``'``, producing a command
    that is NOT directly copy-pasteable (exactly the nit called out in
    review). It must be shell-safe via proper quoting (`shlex.quote`), and
    round-tripping it through `shlex.split` must recover the original
    guidance text unchanged."""
    import shlex

    counters = DriveCounters(
        uat_fixup_dispatch_failures=_UAT_FIXUP_DISPATCH_RETRY_LIMIT,
        last_uat_fixup_dispatch_error="error: dispatch failed: timed out",
    )
    opts = DriveOptions(machine="precision", max_fix_rounds=3)
    reason_with_quote = "the button's label doesn't match the mock"
    s = approved_work(
        merge_status="BLOCKED",
        merge_reason=UAT_VERDICT_FAILED,
        work_uat_state="failed",
        work_uat_reason=reason_with_quote,
    )

    action = step(s, opts, counters=counters)
    assert action.is_exit

    # Pull the retry command out of the human-facing message and confirm a
    # shell can actually tokenize it (a bare `'...'` wrap around text that
    # itself contains `'` would raise ValueError here, or worse, silently
    # split mid-argument).
    line = next(
        ln for ln in action.message.splitlines() if "Retry by hand" in ln
    )
    retry_command = line.split(": ", 1)[1].strip()
    tokens = shlex.split(retry_command)
    assert tokens[:3] == ["coord", "fix", s.work_aid]
    assert "--guidance" in tokens
    guidance_idx = tokens.index("--guidance")
    assert tokens[guidance_idx + 1] == reason_with_quote


def test_driver_retries_a_failing_uat_fixup_dispatch_then_parks_without_a_work_attempt(
    driver_factory, monkeypatch, coord_db,
):
    """End-to-end through `Driver.run()` (#3214): a `coord fix --force` that
    fails the SAME way every time (a generic non-refusal failure — the
    incident's own `error: dispatch failed: timed out`) must retry exactly
    `_UAT_FIXUP_DISPATCH_RETRY_LIMIT` times, never raise `DriveError`/exit 1,
    and finish by parking on `EXIT_DISPATCH_REFUSED` with the failure named —
    the audit trail distinguishing every failed attempt from a (never
    reached) successful dispatch along the way.
    """
    monkeypatch.setattr(
        "coord.drive.Driver._post_escalation_comment", lambda *a, **kw: None
    )
    # Pin `coord_argv()`'s prefix to a single element so the recorded argvs
    # below are decided by the code under test, not by whether `coord` is on
    # the *host's* $PATH (#2564).
    monkeypatch.setenv("COORD_DRIVE_COORD_BIN", "coord")
    payload = board(
        status="done", test_state="passed", review_state="done", review_iteration=0,
        uat_state="failed", uat_reason="layout broke on mobile",
    )
    payload["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "done",
            "review_of_assignment_id": "w1",
            "review_verdict": "approve",
        }
    )
    payload["merge_plan"] = [
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "status": "BLOCKED",
            "reason": UAT_VERDICT_FAILED,
            "assignment_id": "w1",
        }
    ]
    driver = driver_factory(
        [payload],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_fix_rounds=3, deadline_mins=5.0,
        ),
    )
    calls: list[list[str]] = []

    def failing_dispatch(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv,
            1,
            "  escalating model: sonnet → opus\n",
            "error: dispatch failed: timed out",
        )

    monkeypatch.setattr("coord.drive.subprocess.run", failing_dispatch)
    assert driver.run() == EXIT_DISPATCH_REFUSED

    argvs = [" ".join(a) for a in calls]
    fix_attempts = [a for a in argvs if a.startswith("coord fix ")]
    assert len(fix_attempts) == _UAT_FIXUP_DISPATCH_RETRY_LIMIT
    assert any("escalate record" in a for a in argvs), argvs

    rows = _drive_audit_rows(coord_db)
    event_types = [r["event_type"] for r in rows]
    assert (
        event_types.count("uat_fixup_dispatch_failed")
        == _UAT_FIXUP_DISPATCH_RETRY_LIMIT
    )
    # Never once claimed a dispatch succeeded — the incident this closes.
    assert "uat_fixup_dispatched" not in event_types
    assert event_types[-1] == "drive_exited"
    exit_details = json.loads(rows[-1]["details_json"])
    assert exit_details["exit_code"] == EXIT_DISPATCH_REFUSED
    assert "timed out" in rows[-1]["summary"]


# ═══════════════════════════════════════════════════════════════════════════
# #2252: the OTHER sibling case — a CI verdict DID arrive AND said something
# real about the code, but `coord merge`'s own live attempt has only
# observed it fail ONCE so far and is already re-running the failed job(s)
# to rule out a flake before spending a drive attempt. The drive must not
# retry `coord merge` in a way that spends its merge-attempt budget on a
# no-op observation.
#
# #2814: same standalone-path gap as #1891/#1892/#2347 — nothing periodic
# makes that "own live attempt" on `BoardFetcher._fetch_local` (see the
# #2814 module comment above `_decide_merge`'s CI-reason block), so this now
# dispatches the same real, attempt-exempt `coord merge --only` re-check
# every poll instead of a bare `_wait()`.
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("status", ["", "PENDING", "READY", "BLOCKED"])
def test_ci_flaky_recheck_retries_for_real_regardless_of_which_status_the_board_shows(
    status,
):
    action = step(
        approved_work(
            merge_status=status,
            merge_reason=(
                "CI re-checking: build (failure) — re-running once before "
                "treating as broken (1/1, #2252)"
            ),
        )
    )
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")
    assert action.serialize_merge is True
    assert "rule out a flake" in action.label
    assert "not spending an attempt" in action.label


def test_ci_flaky_recheck_retries_for_real_without_spending_an_attempt():
    """Acceptance (#2252/#2814): a PR whose one re-check is still pending an
    answer does not consume a drive merge attempt across several polls, but
    each poll still dispatches a real `coord merge --only` RUN — mirroring
    the identical #1891/#1892/#2347 guarantees, so `ci_flaky_reruns` (and
    the persisted `error`) keep advancing instead of freezing on a stale
    snapshot on the standalone path."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(
        merge_status="",
        merge_reason="CI re-checking: build (failure) — re-running once (1/1, #2252)",
    )

    for _ in range(5):
        action = step(s, opts, counters=counters)
        assert action.kind == RUN
        assert action.command == ("merge", "--only", "w1", "--method", "rebase")
        assert counters.merge_attempts == 0


def test_ci_flaky_reason_is_recognised_via_the_shared_predicate_not_ad_hoc_text():
    from coord.merge_queue import CI_FLAKY_PREFIX, is_ci_flaky_reason

    assert is_ci_flaky_reason(f"{CI_FLAKY_PREFIX} build (failure)")
    assert not is_ci_flaky_reason("checks failed: build (failure)")
    assert not is_ci_flaky_reason("CI running: build")
    assert not is_ci_flaky_reason("CI infra: build (cancelled)")
    assert not is_ci_flaky_reason("")
    assert not is_ci_flaky_reason(None)


def test_a_confirmed_failure_after_the_recheck_walks_the_bounded_retry_path():
    """Regression guard (acceptance criterion): a check that fails TWICE
    behaves exactly as today once #2252's one re-check is exhausted — a
    plain 'checks failed: ...' reason (no CI_FLAKY_PREFIX) still walks the
    bounded retry path."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(
        merge_status="",
        merge_reason="checks failed: build (failure)",
    )

    assert step(s, opts, counters=counters).kind == RUN
    assert counters.merge_attempts == 1


# ═══════════════════════════════════════════════════════════════════════════
# #3886: a sibling entry deferred behind another row's per-repo merge-gate
# reservation (`coord.merge_queue.is_merge_gate_reserved_reason`) is NOT a
# CI reason, but is self-refreshing the identical way: nothing about
# retrying resolves it faster, only the holder merging/leaving the queue or
# the reservation's own TTL expiring does. Before this, `merge_status`
# stayed PENDING/READY (a `_RETRYABLE_MERGE_STATUSES` member) while this
# text sat on `merge_reason`, so a live `coord drive` session walked the
# GENERIC bounded retry instead — spending `counters.merge_attempts` on
# every poll and dying at `--max-merge-attempts` (default 3) while the
# reservation's own TTL (2h) still had most of its life left: a deferral
# that read, to the operator, as a terminal drive failure.
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("status", ["", "PENDING", "READY", "BLOCKED"])
def test_merge_gate_reserved_retries_for_real_regardless_of_which_status_the_board_shows(
    status,
):
    action = step(
        approved_work(
            merge_status=status,
            merge_reason="merge gate reserved for api#1 until 2026-01-01T00:00:00+00:00",
        )
    )
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")
    assert action.serialize_merge is True
    assert "merge gate reserved for api#1" in action.label
    assert "not spending an attempt" in action.label


def test_merge_gate_reserved_never_spends_a_merge_attempt():
    """Acceptance (#3886): the exact failure mode this closes — without the
    attempt-exempt arm, three polls would hit `--max-merge-attempts` and
    the drive would `_die()` while the reservation still had ~2h left."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(
        merge_status="",
        merge_reason="merge gate reserved for api#1 until 2026-01-01T00:00:00+00:00",
    )

    for _ in range(5):
        action = step(s, opts, counters=counters)
        assert action.kind == RUN
        assert action.command == ("merge", "--only", "w1", "--method", "rebase")
        assert counters.merge_attempts == 0


def test_merge_gate_reserved_reason_is_recognised_via_the_shared_predicate():
    from coord.merge_queue import (
        MERGE_GATE_RESERVED_PREFIX,
        is_merge_gate_reserved_reason,
    )

    assert is_merge_gate_reserved_reason(f"{MERGE_GATE_RESERVED_PREFIX}api#1 until x")
    assert not is_merge_gate_reserved_reason("checks failed: build (failure)")
    assert not is_merge_gate_reserved_reason("CI running: build")
    assert not is_merge_gate_reserved_reason("")
    assert not is_merge_gate_reserved_reason(None)


def test_merge_gate_reserved_reason_wins_over_a_stale_diagnostic_fallback():
    """#2229's fallback (`_extract_gate_refusal_reason` over a captured
    diagnostic) must never outrank this live board reason — mirrors the
    identical contract the four CI-outcome reasons already have in
    `_effective_merge_gate_reason`."""
    from coord.drive import _effective_merge_gate_reason

    counters = DriveCounters()
    counters.last_merge_diagnostic = "  gate review: review required but not approved — will block this merge"
    s = approved_work(
        merge_status="READY",
        merge_reason="merge gate reserved for api#1 until 2026-01-01T00:00:00+00:00",
    )

    reason, from_diagnostic = _effective_merge_gate_reason(s, counters)
    assert reason == s.merge_reason
    assert from_diagnostic is False


# ═══════════════════════════════════════════════════════════════════════════
# The out-of-delta merge gate (`coord.merge_queue.
# is_out_of_delta_full_review_reason`) is the identical self-refreshing
# shape as the reservation case above: `merge_queue.process()` itself
# already auto-dispatches the one full review that clears the gate the
# moment this reason is produced, so nothing about a `coord drive` retry
# here resolves it faster — only that review landing a verdict does. Without
# this arm the generic bounded retry below would spend `merge_attempts` on
# every poll and escalate to a human well before a review round-trip could
# complete, exactly the #3886 reservation failure mode this mirrors.
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("status", ["", "PENDING", "READY", "BLOCKED"])
def test_out_of_delta_full_review_retries_for_real_regardless_of_which_status_the_board_shows(
    status,
):
    action = step(
        approved_work(
            merge_status=status,
            merge_reason=(
                "full-review gate: a scoped re-review flagged a "
                "blocking finding outside its delta — one full review is "
                "required before merge"
            ),
        )
    )
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")
    assert action.serialize_merge is True
    assert "out-of-delta gate requires a full review" in action.label
    assert "not spending an attempt" in action.label


def test_out_of_delta_full_review_never_spends_a_merge_attempt():
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(
        merge_status="",
        merge_reason="full-review gate: one full review is required before merge",
    )

    for _ in range(5):
        action = step(s, opts, counters=counters)
        assert action.kind == RUN
        assert action.command == ("merge", "--only", "w1", "--method", "rebase")
        assert counters.merge_attempts == 0


def test_out_of_delta_full_review_reason_is_recognised_via_the_shared_predicate():
    from coord.merge_queue import (
        OUT_OF_DELTA_FULL_REVIEW_PREFIX,
        is_out_of_delta_full_review_reason,
    )

    assert is_out_of_delta_full_review_reason(
        f"{OUT_OF_DELTA_FULL_REVIEW_PREFIX}one full review is required"
    )
    assert not is_out_of_delta_full_review_reason("review required but not approved")
    assert not is_out_of_delta_full_review_reason("CI running: build")
    assert not is_out_of_delta_full_review_reason("")
    assert not is_out_of_delta_full_review_reason(None)


def test_out_of_delta_full_review_reason_wins_over_a_stale_diagnostic_fallback():
    from coord.drive import _effective_merge_gate_reason

    counters = DriveCounters()
    counters.last_merge_diagnostic = "  gate review: review required but not approved — will block this merge"
    s = approved_work(
        merge_status="READY",
        merge_reason="full-review gate: one full review is required before merge",
    )

    reason, from_diagnostic = _effective_merge_gate_reason(s, counters)
    assert reason == s.merge_reason
    assert from_diagnostic is False


# ═══════════════════════════════════════════════════════════════════════════
# #3254: the FIFTH CI-outcome case — #1904's `checks_absent`
# (`is_ci_absent_reason`): this repo declares CI but reported ZERO checks for
# the PR. Unlike #1891/#1892/#2252/#2347 above, this is NOT self-refreshing —
# no amount of waiting or re-polling ever makes GitHub build a check suite
# retroactively for the SAME head, so the drive must die immediately
# (never spending `counters.merge_attempts`) instead of looping forever on a
# reading that can never change.
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("status", ["", "PENDING", "READY", "BLOCKED"])
def test_ci_absent_dies_immediately_regardless_of_which_status_the_board_shows(
    status,
):
    action = step(
        approved_work(
            merge_status=status,
            merge_reason=(
                "CI never ran: no checks reported for PR #42 though this "
                "repo declares CI — merging would run untested code"
            ),
        )
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "push a new commit" in action.message
    assert "CI never ran" in action.message


def test_ci_absent_never_spends_a_merge_attempt():
    """Acceptance (#3254): unlike its four self-refreshing siblings, this
    dies on the FIRST poll rather than retrying — but `counters.
    merge_attempts` still reads 0, the same guarantee the other four give by
    looping instead."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=2)
    s = approved_work(
        merge_status="",
        merge_reason=(
            "CI never ran: no checks reported for PR #42 though this repo "
            "declares CI — merging would run untested code"
        ),
    )

    action = step(s, opts, counters=counters)
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert counters.merge_attempts == 0


def test_a_genuinely_absent_check_never_dispatches_a_retry():
    """Regression guard: this must not be readable as "keep polling, like the
    other four" — no RUN action, no `coord merge --only` dispatched at all,
    since nothing a re-check could observe would ever change without a new
    commit."""
    action = step(
        approved_work(
            merge_status="",
            merge_reason="CI never ran: no checks reported for PR #42",
        )
    )
    assert action.kind != RUN


def test_ci_absent_reason_is_recognised_via_the_shared_predicate_not_ad_hoc_text():
    from coord.merge_queue import CI_ABSENT_PREFIX, is_ci_absent_reason

    assert is_ci_absent_reason(f"{CI_ABSENT_PREFIX} no checks reported for PR #42")
    assert not is_ci_absent_reason("checks failed: build (failure)")
    assert not is_ci_absent_reason("CI running: build")
    assert not is_ci_absent_reason("CI infra: build (cancelled)")
    assert not is_ci_absent_reason("")
    assert not is_ci_absent_reason(None)


# ── #1505: escalate on a status retrying can't fix ──────────────────────────


def test_needs_attention_escalates_on_the_first_encounter_instead_of_retrying():
    """The #1477 bug: NEEDS_ATTENTION used to fall through to the same
    bounded retry as PENDING/CONFLICT, burning the whole merge-attempt
    budget on a status no retry could ever change. It must escalate
    immediately — `counters.merge_attempts` never even increments."""
    counters = DriveCounters()
    action = step(approved_work(merge_status="NEEDS_ATTENTION"), counters=counters)
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert counters.merge_attempts == 0
    assert action.command[:2] == ("escalate", "record")
    assert "NEEDS_ATTENTION" in action.message


def test_an_unrecognised_merge_status_also_escalates_rather_than_spinning():
    """Acceptance: "a driver reaching NEEDS_ATTENTION (or an unrecognised
    merge status) escalates" — not just the one named value."""
    action = step(approved_work(merge_status="SOME_FUTURE_STATUS"))
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED


def test_escalation_command_proposes_the_gh_pr_merge_recipe_when_a_pr_is_known():
    """Mirrors the #1477 resolution this issue was opened over: `gh pr merge
    --rebase` + `coord reconcile-merges` when a PR number is on the board."""
    action = step(
        approved_work(
            merge_status="NEEDS_ATTENTION",
            merge_pr_url="https://github.com/john/claude-coordinator/pull/1496",
        )
    )
    command_str = " ".join(action.command)
    assert "--command" in action.command
    idx = action.command.index("--command")
    assert action.command[idx + 1] == "gh pr merge 1496 --rebase && coord reconcile-merges"
    assert "--gate" in action.command
    assert "pr_url=https://github.com/john/claude-coordinator/pull/1496" in command_str


def test_escalation_command_falls_back_to_the_plan_view_with_no_known_pr():
    action = step(approved_work(merge_status="NEEDS_ATTENTION", merge_pr_url=""))
    idx = action.command.index("--command")
    assert "coord merge --plan --repo" in action.command[idx + 1]


def test_escalation_carries_the_assignment_id_and_gate_readings():
    action = step(
        approved_work(
            merge_status="NEEDS_ATTENTION",
            merge_reason="review not approved",
        )
    )
    assert "--assignment" in action.command
    idx = action.command.index("--assignment")
    assert action.command[idx + 1] == "w1"
    command_str = " ".join(action.command)
    assert "merge_reason=review not approved" in command_str
    assert "review_verdict=approve" in command_str


def test_a_conflict_status_still_retries_rather_than_escalating():
    """CONFLICT keeps its own #1474 dispatch path — it must NOT be swept
    into the new escalate branch alongside NEEDS_ATTENTION."""
    action = step(approved_work(merge_status="CONFLICT"))
    assert action.kind == RUN


def test_the_escalate_branch_runs_before_the_attempt_cap_is_checked():
    """Even with the cap already exhausted, NEEDS_ATTENTION escalates
    (distinct message/exit code) rather than reporting a generic
    'merge attempted N times' exhaustion."""
    counters = DriveCounters(merge_attempts=5)
    opts = DriveOptions(machine="precision", max_merge_attempts=1)
    action = step(approved_work(merge_status="NEEDS_ATTENTION"), opts, counters=counters)
    assert action.exit_code == EXIT_ESCALATED
    assert "attempted" not in action.message


# ═══════════════════════════════════════════════════════════════════════════
# #1526: driver/gate divergence — `coord merge`'s own reason overrides a
# stale-green `work_test_state`/`review_verdict` reading instead of being
# retried against blind.
# ═══════════════════════════════════════════════════════════════════════════


def test_smoke_required_with_a_passed_test_state_escalates_instead_of_retrying():
    """#1526 instance 1 (#1412): board shows test=passed, but `coord merge`
    left 'smoke test required but no verdict recorded' as the merge_reason
    (`merge_queue.process()`'s wording when `has_smoke_verdict` fails closed
    on a fresher check than `work_test_state` reflects). Retrying `coord
    merge --only` unchanged reproduces the identical refusal every time — the
    driver must name the gate and stop, not spend the retry budget on it.
    """
    counters = DriveCounters()
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="smoke test required but no verdict recorded",
        ),
        counters=counters,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert counters.merge_attempts == 0  # never even tried the doomed merge
    assert "smoke" in action.message.lower()
    assert "coord test w1 --passed" in " ".join(action.command)


def test_smoke_gate_agreeing_with_a_missing_verdict_still_retries():
    """Sanity check for the divergence gate: when `work_test_state` is
    genuinely blank (no verdict at all — the OTHER, non-divergent way to see
    a smoke_required reason), `_decide_test` — called earlier in `decide()`
    — already parks the run on a wait; `_decide_merge` is never even
    reached, so this never becomes an escalate-vs-retry question at all."""
    action = step(done_work(work_test_state=""))
    assert action.kind == WAIT


def test_stale_smoke_divergence_redispatches_the_test_stage_instead_of_escalating():
    """#1738: unlike the "missing verdict" divergence above, a STALE verdict
    (recorded, but against a base/branch that has since moved) has a safe,
    bounded self-service fix — re-run the Test stage — so the very first
    encounter must NOT escalate; it must clear the verdict via `coord
    diagnose --stage test --reset` (which `dispatch_pending_smoke` then
    re-dispatches on its own next tick)."""
    counters = DriveCounters()
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason=(
                "smoke test verdict is stale: recorded against base "
                "23acfbb, base is now b263929 — re-verify against the "
                "current base, then `coord test w1 --passed`"
            ),
        ),
        counters=counters,
    )
    assert action.kind == RUN
    assert not action.is_exit
    assert action.command == (
        "diagnose", REPO, str(ISSUE), "--stage", "test", "--reset",
    )
    assert counters.fix_rounds == 1
    assert counters.merge_attempts == 0  # never even tried the doomed merge


def test_stale_smoke_divergence_also_matches_the_plan_wording():
    """`merge_queue.plan()`'s board-render wording ("test verdict stale
    (...)") names the identical stale-verdict case in different words — same
    remedy."""
    counters = DriveCounters()
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason="test verdict stale (base moved b263929)",
        ),
        counters=counters,
    )
    assert action.kind == RUN
    assert action.command == (
        "diagnose", REPO, str(ISSUE), "--stage", "test", "--reset",
    )


# ═══════════════════════════════════════════════════════════════════════════
# #3933: live EntryTruth overrides a stale "smoke" classification — the
# quadraui#2173 replay (part of epic #3924, following #3922's EntryTruth).
# ═══════════════════════════════════════════════════════════════════════════


def test_entry_truth_review_unmet_overrides_a_stale_smoke_classification():
    """quadraui#2173: the board's persisted `merge_reason` named the SMOKE
    gate (a stale conclusion from an earlier attempt) while `work_test_state`
    read "passed" — the classic #1526 divergence. A live `EntryTruth`
    confirms test is genuinely fine and the gate ACTUALLY still unmet is
    review (voided by a patch-id change after `merge_reason` was captured).

    Expected: escalate naming the REVIEW gate, not the smoke re-test arm —
    never a direct `coord review` dispatch, which `dispatch_review` would
    hard-refuse outright (#3670, one review per leg) for exactly this
    voided-approval shape (`approved_work()` already carries a recorded
    `review_verdict="approve"`), so a bare command-argv assertion here would
    prove the request was issued without proving it could ever succeed.
    """
    counters = DriveCounters()
    truth = EntryTruth(
        repo_name=REPO,
        issue_number=ISSUE,
        test=GateDecision(gate="test", required=True, ok=True),
        review=GateDecision(
            gate="review", required=True, ok=False,
            reason="review voided by patch-id change",
        ),
        next_action="dispatch_review",
        next_action_reason="review voided by patch-id change",
    )
    verifier = FakeVerifier(entry_truth=truth)
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="smoke test required but no verdict recorded",
        ),
        counters=counters,
        verifier=verifier,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert "review voided by patch-id change" in action.message
    assert "review-reaffirm" in action.message
    assert counters.merge_attempts == 0
    assert counters.fix_rounds == 0  # no Test re-run was ever dispatched
    assert verifier.entry_truth_calls == 1


def test_entry_truth_review_unmet_overrides_the_stale_smoke_redispatch_arm_too():
    """Same override, against the OTHER smoke-divergence arm (#1738's
    already-stale, not merely missing, verdict wording) — the live truth
    must win regardless of which of the two smoke sub-cases classified the
    persisted reason."""
    truth = EntryTruth(
        repo_name=REPO,
        issue_number=ISSUE,
        test=GateDecision(gate="test", required=True, ok=True),
        review=GateDecision(gate="review", required=True, ok=False),
        next_action="dispatch_review",
        next_action_reason="review required but not approved",
    )
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason=(
                "smoke test verdict is stale: recorded against base "
                "23acfbb, base is now b263929 — re-verify against the "
                "current base, then `coord test w1 --passed`"
            ),
        ),
        verifier=FakeVerifier(entry_truth=truth),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert "review" in action.message.lower()


def test_entry_truth_unavailable_preserves_the_pre_3933_escalate_behaviour():
    """When `entry_truth()` returns `None` (no config, a board/gh read
    failure) the override never fires — every pre-#3933 assertion about this
    exact board shape (see `test_smoke_required_with_a_passed_test_state_
    escalates_instead_of_retrying` above) must still hold byte-for-byte."""
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="smoke test required but no verdict recorded",
        ),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert "coord test w1 --passed" in " ".join(action.command)


def test_entry_truth_not_consulted_when_there_is_no_smoke_divergence():
    """The live truth read is not free (`reconcile_entry` fetches the branch
    head, patch-id, issue state, PR lifecycle and CI summary) — it must only
    be consulted once a smoke divergence is already suspected, never on
    every merge-stage poll."""
    verifier = FakeVerifier()
    step(approved_work())  # no divergence at all: plain merge retry
    step(approved_work(), verifier=verifier)
    assert verifier.entry_truth_calls == 0


def test_entry_truth_not_consulted_during_a_github_backoff_window():
    """#2809/#3479: no probe (real or otherwise) is issued while a GitHub
    backoff window is in force — `entry_truth()` issues several of its own
    live `gh` reads, so it must respect the SAME guard every other live
    read in this function already does, rather than hammering GitHub while
    it's backing off."""
    verifier = FakeVerifier(
        github_backoff=True,
        entry_truth=EntryTruth(
            repo_name=REPO, issue_number=ISSUE, next_action="dispatch_review",
        ),
    )
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="smoke test required but no verdict recorded",
        ),
        verifier=verifier,
    )
    assert verifier.entry_truth_calls == 0
    # Unaffected: falls through to the pre-#3933 escalate behaviour.
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED


def test_entry_truth_review_ok_does_not_override_a_genuine_smoke_divergence():
    """A live truth that AGREES the test gate is fine but has nothing to say
    against review (review satisfied or not required) must change nothing —
    the override is specific to "review is the gate that's really unmet",
    not "any truth is available"."""
    truth = EntryTruth(
        repo_name=REPO,
        issue_number=ISSUE,
        test=GateDecision(gate="test", required=True, ok=True),
        review=GateDecision(gate="review", required=True, ok=True),
        next_action="merge",
    )
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="smoke test required but no verdict recorded",
        ),
        verifier=FakeVerifier(entry_truth=truth),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED


def test_stale_smoke_redispatch_is_bounded_by_max_fix_rounds():
    """The re-test arm shares the SAME `fix_rounds` budget as the test-failed
    and review-fix arms (#1738) — it must converge to an escalation, not spin
    forever, if the verdict keeps going stale.

    #3917: a board-sourced stale-smoke `merge_reason` is now latched exactly
    like a diagnostic-sourced one — `coord.merge_queue.process()` only ever
    rewrites the persisted `error` this reason is read from on a REAL merge
    attempt (#420), so re-testing it twice in a row with no such attempt in
    between would spend two `fix_rounds` on byte-identical evidence. Each
    re-test is now followed by a real `coord merge --only` attempt (which
    releases the latch and spends no `fix_rounds`) before the NEXT re-test
    is allowed to fire — so with `max_fix_rounds=2` the sequence is
    re-test / merge-attempt / re-test / merge-attempt / escalate, not the
    pre-#3917 back-to-back re-test / re-test / escalate."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_fix_rounds=2)
    s = approved_work(
        merge_status="READY",
        merge_reason="smoke test verdict is stale: recorded against base X, base is now Y",
    )

    first = step(s, opts, counters=counters)
    assert first.kind == RUN
    assert first.command[0] == "diagnose"
    assert counters.fix_rounds == 1

    # Latched: no real merge attempt has re-validated the first re-test yet,
    # so this poll re-attempts the merge for real instead of re-testing
    # again — and spends no `fix_rounds` unit doing so.
    second = step(s, opts, counters=counters)
    assert second.kind == RUN
    assert second.command[0] == "merge"
    assert counters.fix_rounds == 1
    assert counters.merge_attempts == 1

    # The real attempt above released the latch — a second re-test may fire.
    third = step(s, opts, counters=counters)
    assert third.kind == RUN
    assert third.command[0] == "diagnose"
    assert counters.fix_rounds == 2

    fourth = step(s, opts, counters=counters)
    assert fourth.kind == RUN
    assert fourth.command[0] == "merge"
    assert counters.fix_rounds == 2
    assert counters.merge_attempts == 2

    exhausted = step(s, opts, counters=counters)
    assert exhausted.is_exit
    assert exhausted.exit_code == EXIT_ESCALATED
    assert "smoke" in exhausted.message.lower()


def test_stale_smoke_redispatch_respects_max_fix_rounds_zero():
    """A drive told to spend zero fix rounds escalates on the very first
    stale-smoke encounter rather than dispatching a re-test it isn't allowed
    to spend budget on."""
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="smoke test verdict is stale: recorded against base X, base is now Y",
        ),
        DriveOptions(machine="precision", max_fix_rounds=0),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED


# ═══════════════════════════════════════════════════════════════════════════
# #3861: the latched stale-smoke `merge_reason` — `merge_queue.process()`
# only rewrites `entry.error`/`merge_reason` on a REAL merge attempt, never
# on the #1738 re-test arm above, so the SAME "recorded against branch
# <old>" text can keep reproducing on every poll even after a fresher Test
# pass already lands against the live head. quadraui#1975/PR#2008 passed
# Test on its current head TWICE and still never merged, because each poll
# re-read that stale text and burned a `fix_rounds` unit re-testing evidence
# that was not actually stale.
# ═══════════════════════════════════════════════════════════════════════════


def test_stale_smoke_refusal_superseded_by_a_fresher_pass_reattempts_merge():
    """The work row's own `test_head_sha` already matches a LIVE probe of
    the branch head — confirmed via `verifier.branch_head_sha`, not merely
    inferred from the refusal's own embedded (possibly equally stale) SHA
    text — so the refusal is itself outdated. The drive must re-attempt
    `coord merge` to refresh the gate, never re-test, and must not spend a
    `fix_rounds` unit on it."""
    counters = DriveCounters()
    live_head = "e8c8948" + "0" * 33
    action = step(
        approved_work(
            merge_status="PENDING",
            merge_reason=(
                "smoke test verdict is stale: recorded against branch "
                "3d2a8c8, branch is now e8c8948 — re-verify against the "
                "current base, then `coord test w1 --passed`"
            ),
            work_test_head_sha=live_head,
        ),
        verifier=FakeVerifier(head_sha=live_head),
        counters=counters,
    )
    assert action.kind == RUN
    assert not action.is_exit
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")
    assert counters.fix_rounds == 0
    assert "re-attempting merge" in action.label.lower()


def test_stale_smoke_refusal_still_retests_when_the_verdict_is_genuinely_stale():
    """Sibling negative case: `test_head_sha` does NOT match the live branch
    head (nothing has re-tested the current commit yet) — the verdict really
    is stale, so the existing bounded re-test arm still fires, unchanged."""
    counters = DriveCounters()
    action = step(
        approved_work(
            merge_status="PENDING",
            merge_reason=(
                "smoke test verdict is stale: recorded against branch "
                "3d2a8c8, branch is now e8c8948 — re-verify against the "
                "current base, then `coord test w1 --passed`"
            ),
            work_test_head_sha="3d2a8c8" + "0" * 33,
        ),
        verifier=FakeVerifier(head_sha="e8c8948" + "0" * 33),
        counters=counters,
    )
    assert action.kind == RUN
    assert action.command == (
        "diagnose", REPO, str(ISSUE), "--stage", "test", "--reset",
    )
    assert counters.fix_rounds == 1


def test_stale_smoke_anchor_distinguishes_branch_base_and_run():
    from coord.drive import _stale_smoke_anchor

    assert _stale_smoke_anchor(
        "smoke test verdict is stale: recorded against branch X, branch is "
        "now Y"
    ) == "branch"
    assert _stale_smoke_anchor(
        "test verdict stale (recorded against base X, base now Y)"
    ) == "base"
    assert _stale_smoke_anchor(
        "test verdict stale (Test stage stuck at 'running' with no live "
        "worker)"
    ) == "run"
    assert _stale_smoke_anchor("smoke test required but no verdict recorded") is None
    assert _stale_smoke_anchor("") is None
    assert _stale_smoke_anchor(None) is None


def test_missing_smoke_verdict_divergence_still_escalates_immediately():
    """Restates the #1526 "missing verdict" case side by side with the new
    #1738 "stale verdict" arm above so the two can't silently drift onto the
    same (wrong) behaviour — only staleness gets the automated re-test."""
    counters = DriveCounters()
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="smoke test required but no verdict recorded",
        ),
        counters=counters,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert counters.fix_rounds == 0


def test_review_required_with_an_approved_verdict_escalates_instead_of_retrying():
    """#1526 instance 2 (#1483): board shows review=approve, but `coord
    merge` leaves 'review required but not approved' as the merge_reason.
    Retrying cannot reconcile the two readings on its own.

    #4114: the default `FakeVerifier()` here reports no live scoped-review
    candidate (the production default too, whenever a local board/live
    `gh_ops` read fails) — this is the "can't confirm whether the approval
    is merely patch-id-stale" shape, which must still fail closed to an
    escalation naming the safe corrective action (a scoped reaffirm or a
    full re-review) rather than burn the merge-attempt budget three times
    over. See `test_review_approval_voided_only_by_a_patch_id_change_*`
    below for the case a LIVE check CAN confirm — that one must dispatch a
    re-review instead of escalating.
    """
    counters = DriveCounters()
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="review required but not approved",
        ),
        counters=counters,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert counters.merge_attempts == 0
    assert "review" in action.message.lower()
    command_str = " ".join(action.command)
    assert "review-reaffirm w1" in command_str
    assert "coord review w1" in command_str


# ═══════════════════════════════════════════════════════════════════════════
# #4114: a LIVE scoped-review-candidate confirmation distinguishes a
# patch-id-stale approval (a rebase, `coord merge`'s own conflict-fix, or a
# hand push — safe to re-review automatically) from a TRUE #1526 divergence
# (two sources disagreeing about the identical patch, which only a human can
# reconcile).
# ═══════════════════════════════════════════════════════════════════════════


def test_review_approval_voided_only_by_a_patch_id_change_dispatches_a_re_review():
    """Approval recorded against patch P1, branch now at P2 with no new
    tracked work leg (e.g. a hand-pushed fast-forward, quadraui#2992/#2825).
    `verifier.has_scoped_review_candidate` confirms a prior approval exists
    whose patch-id no longer matches the live one, so the drive's next
    action must be the same self-service re-review repair the stale-smoke
    arm already uses for Test (`coord diagnose --stage review --reset`),
    never an escalation."""
    counters = DriveCounters()
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="review required but not approved",
        ),
        counters=counters,
        verifier=FakeVerifier(scoped_review_candidate=True),
    )
    assert action.kind == RUN
    assert not action.is_exit
    assert action.command == (
        "diagnose", REPO, str(ISSUE), "--stage", "review", "--reset",
    )
    assert counters.fix_rounds == 1
    assert counters.merge_attempts == 0  # never even tried the doomed merge


def test_review_approval_voided_by_coord_merges_own_conflict_fix_rebase_dispatches_a_re_review():
    """Same shape, but the P1→P2 change comes from `coord merge`'s own
    conflict-fix rebase (quadraui#2869) rather than a hand push — the drive
    has no way to tell the two apart from `merge_reason`/`review_verdict`
    alone, so the same live confirmation must produce the same remedy."""
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason="review not approved",
        ),
        verifier=FakeVerifier(scoped_review_candidate=True),
    )
    assert action.kind == RUN
    assert not action.is_exit
    assert action.command == (
        "diagnose", REPO, str(ISSUE), "--stage", "review", "--reset",
    )


def test_review_divergence_with_no_live_candidate_still_escalates():
    """A genuine same-patch disagreement (or anything the live check can't
    confirm) must still escalate — the live confirmation only ever ADDS a
    safe automatic path, it never removes the pre-#4114 fail-closed
    default. Mirrors `test_review_required_with_an_approved_verdict_
    escalates_instead_of_retrying` but makes the `scoped_review_candidate`
    input explicit rather than relying on `FakeVerifier()`'s default."""
    counters = DriveCounters()
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="review required but not approved",
        ),
        counters=counters,
        verifier=FakeVerifier(scoped_review_candidate=False),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert counters.fix_rounds == 0


def test_review_scoped_candidate_not_consulted_during_a_github_backoff_window():
    """#2809/#3479: no probe (real or otherwise) is issued while a GitHub
    backoff window is in force — `has_scoped_review_candidate` issues its
    own live `gh` reads, so it must respect the same guard every other
    live read in this function already does."""
    verifier = FakeVerifier(github_backoff=True, scoped_review_candidate=True)
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="review required but not approved",
        ),
        verifier=verifier,
    )
    assert verifier.scoped_review_candidate_calls == 0
    # Unaffected: falls through to the pre-#4114 escalate behaviour.
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED


def test_review_scoped_candidate_redispatch_is_bounded_by_max_fix_rounds():
    """Shares the SAME `fix_rounds` budget as the stale-smoke re-test arm
    (#1738) — a verdict that keeps going patch-id-stale still converges to
    an escalation, not an infinite loop."""
    counters = DriveCounters(fix_rounds=3)
    opts = DriveOptions(machine="precision", max_fix_rounds=3)
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="review required but not approved",
        ),
        opts,
        counters=counters,
        verifier=FakeVerifier(scoped_review_candidate=True),
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED


def test_divergence_is_named_even_when_plans_own_gate_check_already_blocked():
    """The divergence can hide behind BLOCKED too — when `merge_queue.
    plan()`'s OWN render-time gate check caught the same disagreement (see
    `_entry_gate_status`) — not only behind a nominally-retryable status
    like READY. Either way this must escalate, never fall into the passive
    `_wait()` the plain BLOCKED branch uses for a merge-unrelated reason
    like 'CI running' (see `test_a_blocked_merge_waits_and_reports_the_gate`).
    """
    action = step(
        approved_work(
            merge_status="BLOCKED",
            merge_reason="test verdict missing",
        )
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED


def test_two_identical_merge_refusals_in_a_row_escalate_without_a_third_attempt():
    """#1526 black-box scenario (c): simulates the actual polling sequence —
    attempt 1 runs (merge_reason is still empty going in, so the divergence
    can't be seen yet), then `coord merge` leaves its refusal on the board.
    The SECOND `decide()` call, reading that refusal back against an
    unchanged 'passed' test_state, must escalate rather than spend a second
    (of three) attempts retrying the identical command."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=3)

    # Poll 1: nothing has run yet — merge_reason is empty, so there is
    # nothing to diverge from. A real attempt is still the right call.
    first = step(
        approved_work(merge_status="READY", merge_reason=""),
        opts,
        counters=counters,
    )
    assert first.kind == RUN
    assert counters.merge_attempts == 1

    # Poll 2: that attempt's own refusal is now on the board, and it
    # contradicts this same state's work_test_state="passed" — escalate
    # instead of burning attempt 2 (or, worse, all the way to 3).
    second = step(
        approved_work(
            merge_status="READY",
            merge_reason="smoke test required but no verdict recorded",
        ),
        opts,
        counters=counters,
    )
    assert second.is_exit
    assert second.exit_code == EXIT_ESCALATED
    assert counters.merge_attempts == 1  # unchanged — no second attempt spent


def test_merge_gate_kind_recognises_both_process_and_plan_wordings():
    from coord.drive import _merge_gate_kind

    assert _merge_gate_kind("smoke test required but no verdict recorded") == "smoke"
    assert _merge_gate_kind("test verdict missing") == "smoke"
    assert _merge_gate_kind("review required but not approved") == "review"
    assert _merge_gate_kind("review not approved") == "review"
    assert _merge_gate_kind("checks failed: build (failure)") is None
    assert _merge_gate_kind("") is None


def test_is_stale_smoke_reason_distinguishes_stale_from_missing():
    """#1738: the narrower predicate the re-test arm gates on — only the two
    STALE wordings qualify; "no verdict at all" wordings (still `_merge_gate_
    kind`'s "smoke") must not."""
    from coord.drive import _is_stale_smoke_reason

    assert _is_stale_smoke_reason(
        "smoke test verdict is stale: recorded against base X, base is now Y"
    )
    assert _is_stale_smoke_reason("test verdict stale (base moved)")
    assert not _is_stale_smoke_reason("smoke test required but no verdict recorded")
    assert not _is_stale_smoke_reason("test verdict missing")
    assert not _is_stale_smoke_reason("review required but not approved")
    assert not _is_stale_smoke_reason("")
    assert not _is_stale_smoke_reason(None)


# ═══════════════════════════════════════════════════════════════════════════
# #2229: the driver captured the exact merge refusal, printed it into its own
# death message, and never classified it.
#
# quadraui#309 sat blocked for 11h on a merge that landed first try by hand.
# `merge_queue.plan()` reported READY with NO reason (`_entry_gate_status`
# re-derives freshness at board-build time and degrades to a no-op without
# live SHA data — the #1640 door / #1566 "plan says ready, --only refuses"
# split), so `_merge_gate_divergence` had nothing to classify. Meanwhile every
# `coord merge --only` attempt captured "smoke test verdict is stale" into
# `counters.last_merge_diagnostic` — the exact string the #1738 auto-repair
# arm keys on — and used it for nothing but the give-up message.
#
# #2078's diagnostic fallback did not cover this: it lives inside the
# `status == ""` arm (#309's entry WAS enqueued) and matches only the
# not-yet-enqueued `enqueue blocked by <gate>` wording.
# ═══════════════════════════════════════════════════════════════════════════


def _stale_smoke_diagnostic() -> str:
    """The quadraui#309 diagnostic, verbatim in shape: `coord merge --only`'s
    own pre-`process()` gate line plus the `smoke_required` event."""
    return (
        "  gate smoke: test verdict stale (recorded against base f6216e4, "
        "base now c50e30c) — will block this merge\n"
        "  quadraui #309 (issue-309-drive-queue-bot): smoke_required — smoke "
        "test verdict is stale: recorded against base f6216e4, base is now "
        "c50e30c — re-verify against the current base, then `coord test "
        "41ae4f893239 --passed`"
    )


def _missing_smoke_diagnostic() -> str:
    return (
        "  gate smoke: smoke test required but no verdict recorded — will "
        "block this merge"
    )


def test_stale_smoke_only_in_the_captured_diagnostic_takes_the_retest_arm():
    """THE #2229 regression test. Board: `merge_status='READY'`,
    `merge_reason=''` — nothing to classify. Diagnostic: this driver's own
    last `coord merge --only`, saying the smoke verdict is stale. The #1738
    re-test must arm off that, instead of the three blind retries that ended
    in `exit_code=1` and an 11h stall."""
    counters = DriveCounters(last_merge_diagnostic=_stale_smoke_diagnostic())
    action = step(
        approved_work(merge_status="READY", merge_reason=""),
        counters=counters,
    )
    assert action.kind == RUN
    assert action.command == (
        "diagnose", REPO, str(ISSUE), "--stage", "test", "--reset",
    )
    assert counters.fix_rounds == 1
    assert counters.merge_attempts == 0  # no blind retry spent


def test_missing_verdict_in_the_captured_diagnostic_escalates_and_never_repairs():
    """`_STALE_SMOKE_MARKERS` stays a STRICT subset of `_SMOKE_GATE_MARKERS`
    on the diagnostic path too: a MISSING verdict is the #1640 lost-write
    shape, which a re-test cannot safely paper over. It escalates to a human
    on first encounter, exactly as it does off a board reason."""
    counters = DriveCounters(last_merge_diagnostic=_missing_smoke_diagnostic())
    action = step(
        approved_work(merge_status="READY", merge_reason=""),
        counters=counters,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert counters.fix_rounds == 0
    assert "smoke" in action.message.lower()


def test_diagnostic_derived_escalation_quotes_the_recovered_reason():
    """An escalation that says `reports ''` is unactionable — the whole #2229
    complaint. The recovered gate text has to reach the recorded reason."""
    action = step(
        approved_work(merge_status="READY", merge_reason=""),
        counters=DriveCounters(last_merge_diagnostic=_missing_smoke_diagnostic()),
    )
    assert action.is_exit
    assert "smoke test required but no verdict recorded" in " ".join(action.command)


def test_diagnostic_derived_retest_fires_once_per_captured_snapshot():
    """#2149's lesson as a latch: the diagnostic is a SNAPSHOT that nothing
    but a real attempt refreshes. `coord diagnose --stage test --reset` clears
    `test_state`, but the board needs a beat to show it — until then the state
    is byte-for-byte identical. One re-test per snapshot, then a REAL attempt
    has to re-validate; otherwise a lagging board burns the whole
    `max_fix_rounds` budget off one frozen line."""
    counters = DriveCounters(last_merge_diagnostic=_stale_smoke_diagnostic())
    opts = DriveOptions(machine="precision", max_fix_rounds=3)
    s = approved_work(merge_status="READY", merge_reason="")

    first = step(s, opts, counters=counters)
    assert first.command[0] == "diagnose"
    assert counters.fix_rounds == 1

    # Same frozen diagnostic, same board — must NOT spend a second fix round.
    second = step(s, opts, counters=counters)
    assert second.kind == RUN
    assert second.command == ("merge", "--only", "w1", "--method", "rebase")
    assert counters.fix_rounds == 1
    assert counters.merge_attempts == 1


def test_board_sourced_retest_fires_once_per_reason_too():
    """#3917 (quadraui#2173): the SAME one-re-test-per-snapshot latch the
    previous test proves for a diagnostic-sourced reason must ALSO cover a
    reason read straight off the board's own `merge_reason` — the incident
    this closes re-tested a board-sourced "smoke test verdict is stale"
    reason five times across two drive runs, all passing, because nothing
    had ever cleared the persisted `QueuedMerge.error` it was read from
    (#420) and the pre-#3917 latch only armed for the diagnostic source."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_fix_rounds=3)
    s = approved_work(
        merge_status="READY",
        merge_reason=(
            "smoke test verdict is stale: recorded against branch "
            "c6ef8e6, branch is now 4fb8bea — re-verify against the "
            "current base, then `coord test w1 --passed`"
        ),
    )

    first = step(s, opts, counters=counters)
    assert first.command[0] == "diagnose"
    assert counters.fix_rounds == 1

    # Same board reason, no real merge attempt in between — must NOT spend
    # a second fix round re-testing evidence that cannot have changed.
    second = step(s, opts, counters=counters)
    assert second.kind == RUN
    assert second.command == ("merge", "--only", "w1", "--method", "rebase")
    assert counters.fix_rounds == 1
    assert counters.merge_attempts == 1


def test_diagnostic_derived_retest_is_bounded_by_max_fix_rounds():
    """The re-test arm shares the same `fix_rounds` budget when it arms off
    the diagnostic — a board that never catches up must converge on an
    escalation, never spin to the deadline."""
    counters = DriveCounters(last_merge_diagnostic=_stale_smoke_diagnostic())
    opts = DriveOptions(machine="precision", max_fix_rounds=2, max_merge_attempts=99)
    s = approved_work(merge_status="READY", merge_reason="")

    actions = []
    for _ in range(12):
        action = step(s, opts, counters=counters)
        actions.append(action)
        if action.is_exit:
            break

    assert actions[-1].is_exit
    assert actions[-1].exit_code == EXIT_ESCALATED
    assert counters.fix_rounds == 2
    retests = [a for a in actions if a.command and a.command[0] == "diagnose"]
    assert len(retests) == 2


def test_a_board_reason_still_wins_over_the_captured_diagnostic():
    """The fallback is a fallback: `merge_reason` is live and re-read every
    poll, the diagnostic is only as fresh as the last attempt. When the board
    names a gate, that is what gets classified."""
    counters = DriveCounters(last_merge_diagnostic=_stale_smoke_diagnostic())
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="review required but not approved",
        ),
        counters=counters,
    )
    assert action.is_exit
    assert action.exit_code == EXIT_ESCALATED
    assert "review-reaffirm w1" in " ".join(action.command)
    assert counters.fix_rounds == 0


def test_an_enqueued_status_with_no_gate_in_the_diagnostic_still_retries_blind():
    """The companion case: an enqueued entry whose captured diagnostic names
    no gate at all has nothing to classify — the bounded `--only` retry is
    still the right move, unchanged."""
    counters = DriveCounters(
        last_merge_diagnostic="merge-queue: 1 entry processed; 0 merged"
    )
    action = step(
        approved_work(merge_status="READY", merge_reason=""),
        counters=counters,
    )
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")
    assert counters.merge_attempts == 1


def test_the_first_merge_poll_never_classifies_off_an_empty_diagnostic():
    """Before any attempt has run there is no diagnostic, so #2229 can never
    escalate (or re-test) a merge this drive has not even tried once."""
    counters = DriveCounters()
    action = step(
        approved_work(merge_status="READY", merge_reason=""), counters=counters
    )
    assert action.kind == RUN
    assert action.command[0] == "merge"


def test_the_empty_status_enqueue_blocked_path_is_unchanged_by_2229():
    """`status == ""` is #2078's shape and keeps #2078's bounded-wait arm:
    "no queue entry at all" is a different fact from "enqueued and refused",
    and the cheap wait is what lets a not-yet-enqueued row self-heal without
    spending a re-test on it."""
    counters = DriveCounters()
    opts = DriveOptions(machine="precision", max_merge_attempts=3)
    counters.last_merge_diagnostic = (
        "merge-queue: no entry found for 'w1', but 1 done work row(s) on the "
        "board match it:\n"
        "  claude-coordinator #1392 (assignment w1, branch fix-1392) — "
        "enqueue blocked by smoke gate — test verdict stale (recorded "
        "against base 5f34a46, base now ff1bd1f) (waive with --skip-smoke)"
    )
    action = step(approved_work(merge_status=""), opts, counters=counters)
    assert action.kind == WAIT
    assert "not yet enqueued" in action.label
    assert counters.fix_rounds == 0
    assert counters.gate_wait_rounds == 1


def test_a_live_ci_wait_still_wins_over_a_captured_gate_line():
    """#1891/#1892's CI-reason checks sit right after the divergence check
    and must keep winning: `merge_reason` carries a live, recognised signal
    whose only resolution is more real time. A snapshot from an older
    attempt must not divert the drive into a re-test while CI is still
    reporting — #2814's attempt-exempt `coord merge --only` re-check (not a
    stale-smoke re-test dispatch) is the correct arm to fire instead."""
    counters = DriveCounters(last_merge_diagnostic=_stale_smoke_diagnostic())
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="CI running: build, windows",
        ),
        counters=counters,
    )
    assert action.kind == RUN
    assert action.command[0] == "merge"
    assert counters.fix_rounds == 0
    assert counters.merge_attempts == 0


def test_a_live_ci_unreadable_wait_still_wins_over_a_captured_gate_line():
    """#2347's re-check (#2814: now a real attempt-exempt `coord merge
    --only`, not a bare wait) gets the SAME treatment as #1891/#1892 above: a
    snapshot from an older attempt must not divert the drive into a re-test
    while GitHub itself could not be reached to read CI status."""
    counters = DriveCounters(last_merge_diagnostic=_stale_smoke_diagnostic())
    action = step(
        approved_work(
            merge_status="READY",
            merge_reason="CI unreadable: coord: could not read CI status (unknown)",
        ),
        counters=counters,
    )
    assert action.kind == RUN
    assert counters.fix_rounds == 0
    assert counters.merge_attempts == 0


def test_a_conflict_status_still_reaches_its_own_conflict_fix_dispatch():
    """CONFLICT is a live merge-mechanics block with its own resolution path
    (#1474/#241, reached through the bounded `--only` retry). A re-test does
    not rebase a branch — diverting to one is this issue's stall, inverted."""
    counters = DriveCounters(last_merge_diagnostic=_stale_smoke_diagnostic())
    action = step(
        approved_work(merge_status="CONFLICT", merge_reason=""),
        counters=counters,
    )
    assert action.kind == RUN
    assert action.command == ("merge", "--only", "w1", "--method", "rebase")
    assert counters.fix_rounds == 0


def test_extract_gate_refusal_reason_reads_either_wording():
    from coord.drive import _extract_gate_refusal_reason

    assert "test verdict stale" in _extract_gate_refusal_reason(
        _stale_smoke_diagnostic()
    )
    assert _extract_gate_refusal_reason(
        "  gate review: review required but not approved — will block this merge"
    ) == "gate review: review required but not approved — will block this merge"
    # No gate named — nothing to classify.
    assert _extract_gate_refusal_reason("merge-queue: 1 merged") == ""
    assert _extract_gate_refusal_reason("") == ""
    assert _extract_gate_refusal_reason(None) == ""


def test_extract_gate_refusal_reason_ignores_a_gate_this_run_waived():
    """`coord merge --only --skip-smoke` prints the SAME gate line with
    "waived by this run" instead of "will block this merge". A waived gate
    refused nothing and must never be read back as a refusal."""
    from coord.drive import _extract_gate_refusal_reason

    waived = (
        "  gate smoke: test verdict stale (base moved) — waived by this run\n"
        "  --skip-smoke: interactive smoke-test gate bypassed (#465)"
    )
    assert _extract_gate_refusal_reason(waived) == ""


def test_a_waived_gate_in_the_diagnostic_leaves_the_merge_retryable():
    """End to end: the waiver guard above must not turn a merge that this run
    explicitly un-gated into an escalation or a re-test."""
    counters = DriveCounters(
        last_merge_diagnostic=(
            "  gate smoke: test verdict stale (base moved) — waived by this run"
        )
    )
    action = step(
        approved_work(merge_status="READY", merge_reason=""), counters=counters
    )
    assert action.kind == RUN
    assert action.command[0] == "merge"


# ── terminal: merged, verified ───────────────────────────────────────────────


def test_a_merged_board_row_is_verified_before_reporting_success():
    verifier = FakeVerifier(merged=True)
    action = step(approved_work(work_status="merged"), verifier=verifier)
    assert action.is_exit
    assert action.exit_code == EXIT_OK
    assert "MERGED" in action.message
    assert verifier.merged_calls == 1


def test_a_merged_board_row_that_did_not_actually_land_fails_loudly():
    action = step(
        approved_work(work_status="merged"), verifier=FakeVerifier(merged=False)
    )
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert "has NOT landed" in action.message


def test_merge_status_merged_is_also_a_terminal_success():
    action = step(approved_work(merge_status="MERGED"), verifier=FakeVerifier(merged=True))
    assert action.exit_code == EXIT_OK


def test_a_merged_row_with_no_branch_cannot_be_verified():
    action = step(approved_work(work_status="merged", work_branch=""))
    assert action.exit_code == EXIT_TERMINAL_FAILURE


# ═══════════════════════════════════════════════════════════════════════════
# GitMergeVerifier — never `merge-base --is-ancestor`
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture
def recorded_git(monkeypatch):
    """Capture every subprocess argv and script the return values.

    #1483 moved the ``gh pr view`` call in ``verify_merged`` behind the
    ``github_ops`` seam. Both ``coord.drive`` and ``coord.github_ops`` do a
    plain ``import subprocess``, so they share the same module-level
    ``subprocess.run`` attribute — patching it once via ``coord.drive.
    subprocess.run`` patches it for both call sites, and a single
    ``scripted`` dict drives both the git and gh sides of a scenario.

    #2437's ``_base()`` checkout-validation probes (``rev-parse
    --is-inside-work-tree`` and ``remote get-url origin``) default here to
    "yes, a real checkout of john/claude-coordinator" — the shape almost
    every test in this file wants — so only the handful of tests that
    exercise the validation itself need to override them.
    """
    calls: list[list[str]] = []
    scripted: dict[tuple[str, ...], tuple[int, str]] = {}

    def fake_run(argv, **kw):
        calls.append(list(argv))
        for needle, (rc, out) in scripted.items():
            if all(token in argv for token in needle):
                return subprocess.CompletedProcess(argv, rc, out, "")
        if "rev-parse" in argv and "--is-inside-work-tree" in argv:
            return subprocess.CompletedProcess(argv, 0, "true\n", "")
        if "remote" in argv and "get-url" in argv:
            return subprocess.CompletedProcess(
                argv, 0, "https://github.com/john/claude-coordinator.git\n", ""
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("coord.drive.subprocess.run", fake_run)
    return calls, scripted


def test_verify_merged_never_uses_merge_base_is_ancestor(recorded_git, tmp_path):
    """`--is-ancestor` is ALWAYS wrong under --method rebase/squash: both
    rewrite the commits, so a landed branch's tip is never an ancestor of the
    target. Verified against #1344 (merged via PR #1355, still says no)."""
    calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("cherry",)] = (0, "- abc123\n- def456\n")

    verifier = GitMergeVerifier(repo_path=str(tmp_path))
    s = state(work_branch="issue-1392-x", repo_github="", repo_default_branch="main")
    assert verifier.verify_merged(s) is True

    flat = [" ".join(c) for c in calls]
    assert not any("--is-ancestor" in c for c in flat), flat
    assert any("cherry" in c for c in flat), flat


def test_verify_merged_reports_unmerged_when_cherry_shows_a_plus(recorded_git, tmp_path):
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("cherry",)] = (0, "- abc123\n+ def456\n")
    s = state(work_branch="b", repo_github="", repo_default_branch="main")
    assert GitMergeVerifier(repo_path=str(tmp_path)).verify_merged(s) is False


def test_verify_merged_prefers_the_github_pr_state(recorded_git, tmp_path):
    calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("pr", "view")] = (0, "MERGED\n")

    s = state(work_branch="b", repo_github="john/x")
    assert GitMergeVerifier(repo_path=str(tmp_path)).verify_merged(s) is True
    # Authoritative: no git fallback needed.
    assert not any("cherry" in " ".join(c) for c in calls)


def test_verify_merged_rejects_a_closed_pr(recorded_git, tmp_path):
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("pr", "view")] = (0, "CLOSED\n")

    warned: list[str] = []
    verifier = GitMergeVerifier(repo_path=str(tmp_path), warn=warned.append)
    assert verifier.verify_merged(state(work_branch="b", repo_github="john/x")) is False
    assert any("CLOSED" in w for w in warned)


def test_verify_merged_falls_back_to_cherry_when_gh_finds_no_pr(
    recorded_git, tmp_path
):
    calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("pr", "view")] = (1, "")
    scripted[("cherry",)] = (0, "- abc\n")
    scripted[("remote", "get-url", "origin")] = (0, "git@github.com:john/x.git\n")
    s = state(work_branch="b", repo_github="john/x")
    assert GitMergeVerifier(repo_path=str(tmp_path)).verify_merged(s) is True
    assert any("cherry" in " ".join(c) for c in calls)


def test_verify_merged_cleans_up_its_verify_ref(recorded_git, tmp_path):
    calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("cherry",)] = (0, "- abc\n")
    s = state(work_branch="b", repo_github="", repo_default_branch="main")
    GitMergeVerifier(repo_path=str(tmp_path)).verify_merged(s)
    assert any("update-ref -d" in " ".join(c) for c in calls)


def test_branch_has_commits_counts_commits_the_default_branch_lacks(
    recorded_git, tmp_path
):
    calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("rev-list",)] = (0, "3\n")
    s = state(work_branch="b", repo_default_branch="main")
    assert GitMergeVerifier(repo_path=str(tmp_path)).branch_has_commits(s) is True
    assert any("origin/main..FETCH_HEAD" in " ".join(c) for c in calls)


def test_branch_has_commits_is_false_for_zero(recorded_git, tmp_path):
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("rev-list",)] = (0, "0\n")
    s = state(work_branch="b")
    assert GitMergeVerifier(repo_path=str(tmp_path)).branch_has_commits(s) is False


def test_branch_has_commits_is_none_when_rev_list_fails(recorded_git, tmp_path):
    """#2426: both fetches succeeded but `rev-list` itself failed — still no
    completed count, so still `None`, not `False`."""
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("rev-list",)] = (128, "")
    s = state(work_branch="b")
    assert GitMergeVerifier(repo_path=str(tmp_path)).branch_has_commits(s) is None


def test_branch_has_commits_is_none_when_rev_list_output_is_unparsable(
    recorded_git, tmp_path
):
    """#2426: a malformed count is the same "learned nothing" shape as a
    failed command — `None`, not `False`."""
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("rev-list",)] = (0, "not-a-number\n")
    s = state(work_branch="b")
    assert GitMergeVerifier(repo_path=str(tmp_path)).branch_has_commits(s) is None


def test_branch_has_commits_is_none_when_a_fetch_fails(recorded_git, tmp_path):
    """#2426: a `git fetch` failure (returncode 128 here covers both "branch
    genuinely doesn't exist on the remote" and "transient network/auth
    blip" — the two are indistinguishable from the exit code alone) must NOT
    collapse into `False`. `False` is reserved for a check that actually
    completed and counted zero commits; a failed fetch produced no such
    count, so it is `None` — "couldn't verify" — not "verified empty"."""
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("fetch", "b")] = (128, "")
    s = state(work_branch="b")
    assert GitMergeVerifier(repo_path=str(tmp_path)).branch_has_commits(s) is None


def test_branch_has_commits_is_none_when_the_target_fetch_fails(
    recorded_git, tmp_path
):
    """Same #2426 distinction, for the OTHER fetch (`origin/<target>`)."""
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("fetch", "main")] = (128, "")
    s = state(work_branch="b", repo_default_branch="main")
    assert GitMergeVerifier(repo_path=str(tmp_path)).branch_has_commits(s) is None


def test_the_verifiers_are_inert_without_a_local_checkout(tmp_path):
    """#2426: no local checkout means no evidence either way — `None`, not
    `False`. `verify_merged` is untouched by #2426 (GitHub is its primary
    source of truth, not this local checkout) and keeps its `False`."""
    verifier = GitMergeVerifier(repo_path=str(tmp_path / "nope"))
    s = state(work_branch="b", repo_github="")
    assert verifier.branch_has_commits(s) is None
    assert verifier.verify_merged(s) is False


def test_branch_has_commits_is_false_with_no_branch(tmp_path):
    assert GitMergeVerifier(repo_path=str(tmp_path)).branch_has_commits(state()) is False


# ═══════════════════════════════════════════════════════════════════════════
# GitMergeVerifier._base — checkout validation (#2437)
#
# A `.git` directory existing is necessary but not sufficient: an
# interrupted/stub `git init` (bare `.git/info/exclude`, no `HEAD`/
# `objects`/`refs`/`config` — the exact claude-coordinator#2286 incident)
# satisfies `(base / ".git").exists()` while being completely unusable for
# `git fetch`. `_base()` must actually probe the checkout and warn loudly
# (not just silently return `None`) the first time it finds one unusable.
# ═══════════════════════════════════════════════════════════════════════════


def test_base_rejects_a_stub_git_dir_that_is_not_a_real_work_tree(
    recorded_git, tmp_path
):
    """The exact #2437 incident: `.git` exists (so the old check passed) but
    it's not an actual git repository — `rev-parse --is-inside-work-tree`
    fails. Must be treated the same as no checkout at all: `None`, plus a
    loud warning naming the reason, not a silent retry-forever."""
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("rev-parse", "--is-inside-work-tree")] = (128, "")
    warned: list[str] = []
    verifier = GitMergeVerifier(repo_path=str(tmp_path), warn=warned.append)
    s = state(work_branch="b", repo_default_branch="main")
    assert verifier.branch_has_commits(s) is None
    assert any("not a usable git working tree" in w for w in warned), warned


def test_base_rejects_a_checkout_with_no_origin_remote(recorded_git, tmp_path):
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("remote", "get-url", "origin")] = (2, "")
    warned: list[str] = []
    verifier = GitMergeVerifier(repo_path=str(tmp_path), warn=warned.append)
    s = state(work_branch="b", repo_default_branch="main")
    assert verifier.branch_has_commits(s) is None
    assert any("no 'origin' remote configured" in w for w in warned), warned


def test_base_rejects_a_checkout_of_the_wrong_repo(recorded_git, tmp_path):
    """A perfectly valid checkout — just of the wrong project. Must not be
    trusted to answer merge-verification questions about *this* repo."""
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("remote", "get-url", "origin")] = (
        0,
        "https://github.com/john/some-other-repo.git\n",
    )
    warned: list[str] = []
    verifier = GitMergeVerifier(repo_path=str(tmp_path), warn=warned.append)
    s = state(work_branch="b", repo_default_branch="main")
    assert verifier.branch_has_commits(s) is None
    assert any(
        "does not match the expected repo" in w and "john/claude-coordinator" in w
        for w in warned
    ), warned


def test_base_skips_the_repo_match_check_when_repo_github_is_unset(
    recorded_git, tmp_path
):
    """Some callers (the ``verify_merged`` tests above) legitimately don't
    know the GitHub identifier yet — the match check must not fire and turn
    an otherwise-valid checkout into a false ``None``."""
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("remote", "get-url", "origin")] = (
        0,
        "https://github.com/someone/unrelated.git\n",
    )
    scripted[("rev-list",)] = (0, "2\n")
    s = state(work_branch="b", repo_github="", repo_default_branch="main")
    assert GitMergeVerifier(repo_path=str(tmp_path)).branch_has_commits(s) is True


def test_base_warns_only_once_for_the_same_broken_checkout(recorded_git, tmp_path):
    """A checkout that's been broken for days (the #2437 incident: 3 days, 6
    drive-queue attempts) must warn once, not once per poll — the whole
    point is a signal an operator can act on, not log spam that gets
    filtered out."""
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("rev-parse", "--is-inside-work-tree")] = (128, "")
    warned: list[str] = []
    verifier = GitMergeVerifier(repo_path=str(tmp_path), warn=warned.append)
    s = state(work_branch="b", repo_default_branch="main")
    for _ in range(6):
        assert verifier.branch_has_commits(s) is None
    assert len(warned) == 1, warned


def test_base_accepts_a_genuinely_valid_checkout(recorded_git, tmp_path):
    """The happy path: a real work tree, an `origin` matching the expected
    repo — no warning, and verification proceeds as normal."""
    _calls, scripted = recorded_git
    (tmp_path / ".git").mkdir()
    scripted[("rev-list",)] = (0, "1\n")
    warned: list[str] = []
    verifier = GitMergeVerifier(repo_path=str(tmp_path), warn=warned.append)
    s = state(work_branch="b", repo_default_branch="main")
    assert verifier.branch_has_commits(s) is True
    assert warned == []


# ═══════════════════════════════════════════════════════════════════════════
# GitMergeVerifier.github_backoff_active — #3479's real backoff read
# ═══════════════════════════════════════════════════════════════════════════


def test_github_backoff_active_is_false_with_no_recorded_backoff():
    assert GitMergeVerifier().github_backoff_active() is False


def test_github_backoff_active_is_true_once_a_hit_is_recorded():
    from coord.github_throttle import local_record

    local_record(reason="secondary_rate_limit", status=403, request_id=None, retry_after_s=None)
    assert GitMergeVerifier().github_backoff_active() is True


def test_github_backoff_active_clears_once_the_window_expires():
    from coord.github_throttle import local_record

    local_record(
        reason="secondary_rate_limit", status=403, request_id=None,
        retry_after_s=1, now=1000.0,
    )
    # `consult()` defaults to the real wall clock, which is long past the
    # `now=1000.0` + 1s window this recorded — same "fails open once
    # expired" contract `coord.github_throttle.current()` documents.
    assert GitMergeVerifier().github_backoff_active() is False


# ═══════════════════════════════════════════════════════════════════════════
# GitMergeVerifier.entry_truth — #3933's live-truth seam
# ═══════════════════════════════════════════════════════════════════════════


def test_entry_truth_returns_none_without_a_config():
    """No `config` was ever threaded through (an older construction site, or
    a test double that never set it) — fail closed to "no truth available",
    never attempt the live reads at all."""
    assert GitMergeVerifier(config=None).entry_truth(state()) is None


def test_entry_truth_calls_reconcile_entry_with_the_live_seams(monkeypatch):
    """The happy path: `build_board()` and `reconcile_entry()` are called
    with exactly the arguments the one existing production call site
    (`coord.commands.gates.gates`) uses — same `gh_ops` module, same
    `GitHubCi` — so this driver's truth can never silently diverge from what
    `coord gates` would print for the identical issue."""
    import coord.drive as drive_mod

    sentinel_board = object()
    sentinel_truth = object()
    captured: dict = {}

    def fake_build_board():
        return sentinel_board

    def fake_reconcile_entry(board, config, repo, issue, *, gh_ops=None, ci_store=None):
        captured["board"] = board
        captured["config"] = config
        captured["repo"] = repo
        captured["issue"] = issue
        captured["gh_ops"] = gh_ops
        captured["ci_store"] = ci_store
        return sentinel_truth

    monkeypatch.setattr("coord.state.build_board", fake_build_board)
    monkeypatch.setattr("coord.entry_truth.reconcile_entry", fake_reconcile_entry)

    cfg = make_config()
    verifier = GitMergeVerifier(config=cfg)
    result = verifier.entry_truth(state())

    assert result is sentinel_truth
    assert captured["board"] is sentinel_board
    assert captured["config"] is cfg
    assert captured["repo"] == REPO
    assert captured["issue"] == ISSUE
    import coord.github_ops as github_ops_mod

    assert captured["gh_ops"] is github_ops_mod
    assert captured["ci_store"] is not None


def test_entry_truth_fails_closed_to_none_on_any_live_read_exception(monkeypatch):
    """A board read that raises (daemon unreachable, DB locked, ...) must
    never propagate out of `_decide_merge`'s own poll loop — same fail-
    closed contract every other live read in this module already has."""
    def boom():
        raise RuntimeError("daemon unreachable")

    monkeypatch.setattr("coord.state.build_board", boom)
    verifier = GitMergeVerifier(config=make_config())
    assert verifier.entry_truth(state()) is None


# ═══════════════════════════════════════════════════════════════════════════
# GitMergeVerifier.has_scoped_review_candidate — #4114's live seam
# ═══════════════════════════════════════════════════════════════════════════


def test_has_scoped_review_candidate_false_without_a_work_aid():
    """No work row to check — fail closed without touching the board/gh at
    all."""
    assert (
        GitMergeVerifier(config=make_config()).has_scoped_review_candidate(state())
        is False
    )


def test_has_scoped_review_candidate_calls_the_live_scoped_review_seam(monkeypatch):
    """The happy path: `build_board()`, `merge_queue.live_gate_entry()` and
    `merge_queue.find_scoped_review_candidate()` are called with the live
    work row/board/gh_ops — the SAME function the #1476 scoped-review sweep
    (`coord.review.dispatch_scoped_reviews_for_queue`) and `coord
    review-reaffirm` already use to answer this exact question (#2096,
    "one question, one answer"), never a second, independently-derived
    patch-id comparison."""

    class StubWork:
        branch = "issue-1392-x"

    class StubBoard:
        def find_by_id(self, aid):
            assert aid == "w1"
            return StubWork()

    sentinel_board = StubBoard()
    sentinel_entry = object()
    sentinel_candidate = object()
    captured: dict = {}

    def fake_build_board():
        return sentinel_board

    def fake_live_gate_entry(work, repo_github, target_branch, gh_ops):
        captured["work"] = work
        captured["repo_github"] = repo_github
        captured["target_branch"] = target_branch
        return sentinel_entry

    def fake_find_scoped_review_candidate(entry, board, gh_ops=None, **kwargs):
        captured["entry"] = entry
        captured["board"] = board
        captured["config"] = kwargs.get("config")
        return sentinel_candidate

    monkeypatch.setattr("coord.state.build_board", fake_build_board)
    monkeypatch.setattr("coord.merge_queue.live_gate_entry", fake_live_gate_entry)
    monkeypatch.setattr(
        "coord.merge_queue.find_scoped_review_candidate",
        fake_find_scoped_review_candidate,
    )

    cfg = make_config()
    verifier = GitMergeVerifier(config=cfg)
    result = verifier.has_scoped_review_candidate(state(work_aid="w1"))

    assert result is True
    assert captured["work"].branch == "issue-1392-x"
    assert captured["repo_github"] == "john/claude-coordinator"
    assert captured["entry"] is sentinel_entry
    assert captured["board"] is sentinel_board
    assert captured["config"] is cfg


def test_has_scoped_review_candidate_false_when_nothing_found(monkeypatch):
    class StubWork:
        branch = "issue-1392-x"

    class StubBoard:
        def find_by_id(self, aid):
            return StubWork()

    monkeypatch.setattr("coord.state.build_board", lambda: StubBoard())
    monkeypatch.setattr(
        "coord.merge_queue.live_gate_entry",
        lambda work, repo_github, target_branch, gh_ops: object(),
    )
    monkeypatch.setattr(
        "coord.merge_queue.find_scoped_review_candidate",
        lambda entry, board, gh_ops=None, **kwargs: None,
    )

    verifier = GitMergeVerifier(config=make_config())
    assert verifier.has_scoped_review_candidate(state(work_aid="w1")) is False


def test_has_scoped_review_candidate_fails_closed_on_any_live_read_exception(
    monkeypatch,
):
    """A board/gh read that raises (daemon unreachable, DB locked, a patch-id
    `gh api compare` failure, ...) must never propagate out of
    `_decide_merge`'s own poll loop — same fail-closed contract every other
    live read in this module already has."""
    def boom():
        raise RuntimeError("daemon unreachable")

    monkeypatch.setattr("coord.state.build_board", boom)
    verifier = GitMergeVerifier(config=make_config())
    assert verifier.has_scoped_review_candidate(state(work_aid="w1")) is False


@pytest.mark.parametrize(
    "remote_url",
    [
        "https://github.com/john/claude-coordinator.git",
        "https://github.com/john/claude-coordinator",
        "git@github.com:john/claude-coordinator.git",
        "git@github.com:john/claude-coordinator",
        "ssh://git@github.com/john/claude-coordinator.git",
    ],
)
def test_remote_matches_repo_accepts_every_url_shape_git_produces(remote_url):
    assert _remote_matches_repo(remote_url, "john/claude-coordinator") is True


@pytest.mark.parametrize(
    "remote_url",
    [
        "https://github.com/john/some-other-repo.git",
        "git@github.com:someone-else/claude-coordinator.git",
        "",
    ],
)
def test_remote_matches_repo_rejects_a_mismatch(remote_url):
    assert _remote_matches_repo(remote_url, "john/claude-coordinator") is False


# ═══════════════════════════════════════════════════════════════════════════
# locking
# ═══════════════════════════════════════════════════════════════════════════


_needs_real_flock = pytest.mark.skipif(
    sys.platform == "win32",
    reason="FileLock is backed by fcntl.flock() (coord/filelock.py) — POSIX-only "
    "advisory locking, no Windows lock backend implemented yet",
)


@pytest.mark.posix_only
@_needs_real_flock
def test_a_second_lock_holder_is_refused_immediately(tmp_path):
    first = FileLock(tmp_path / "l")
    first.acquire(timeout=0.0)
    try:
        with pytest.raises(LockBusy):
            FileLock(tmp_path / "l").acquire(timeout=0.0)
    finally:
        first.release()
    # Released: it can be taken again.
    second = FileLock(tmp_path / "l")
    second.acquire(timeout=0.0)
    second.release()


@pytest.mark.posix_only
@_needs_real_flock
def test_lock_is_released_on_context_exit(tmp_path):
    with FileLock(tmp_path / "l"):
        pass
    FileLock(tmp_path / "l").acquire(timeout=0.0)


# ═══════════════════════════════════════════════════════════════════════════
# the Driver loop (I/O shell)
# ═══════════════════════════════════════════════════════════════════════════


class FakeFetcher:
    """Serves a scripted sequence of board payloads, repeating the last."""

    def __init__(
        self,
        payloads: list[dict] | None = None,
        error: Exception | None = None,
        error_on_call: int = 1,
    ):
        self.payloads = payloads or []
        self.error = error
        self.error_on_call = error_on_call
        self.calls = 0

    def fetch(self) -> dict:
        self.calls += 1
        if self.error is not None and self.calls == self.error_on_call:
            raise self.error
        if not self.payloads:
            return {"assignments": []}
        idx = min(self.calls - 1, len(self.payloads) - 1)
        return self.payloads[idx]


def board(**kw) -> dict:
    a = {
        "repo_name": REPO,
        "issue_number": ISSUE,
        "type": "work",
        "assignment_id": "w1",
        "dispatched_at": 1.0,
        "status": "done",
        "branch": "issue-1392-x",
        "machine_name": "precision",
    }
    a.update(kw)
    return {"assignments": [a]}


@pytest.fixture
def driver_factory(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("coord.drive_state.scratch_dir", lambda: tmp_path)
    monkeypatch.setattr("coord.drive.scratch_dir", lambda: tmp_path)
    # #2170-class isolation, fixture-wide: `run_notify()` takes a REAL flock
    # on `notify_lock_path()` (`Path.home()/".coord"/"notify.lock"`, resolved
    # at call time) whenever `DriveOptions(notify=True)` is in play. Any
    # driver test in this module can turn that on, and without isolating it
    # the lock contends with whatever else on the host legitimately holds it
    # — on a machine that actually runs the fleet, `coord-notify.timer`
    # (5-minute cadence) and the board daemon's own drain both hold it for
    # the length of a full notify pass. The test then burns up to the full
    # 5-minute `timeout=300` per acquire, logs "could not take
    # ~/.coord/notify.lock within 5m — skipping nudge", and fails with an
    # empty call list. That is a race with whatever else is running on the
    # machine, not a signal about the code under test — exactly the class
    # `tests/test_ambient_home_isolation.py` and the `populated-home` CI job
    # exist to keep out.
    #
    # Redirecting $HOME is the whole mechanism, and it subsumes the earlier
    # #2536 fix (which pinned `coord.drive.notify_lock_path` at
    # `tmp_path/"notify.lock"` instead): `notify_lock_path()` resolves
    # `Path.home()` at call time, so the lock lands at
    # `tmp_path/".coord"/"notify.lock"` either way — but $HOME also covers
    # everything *else* in the driver that reaches for `~/.coord`, and it
    # needs no upkeep as call sites move. Deliberately NOT belt-and-braces:
    # re-pinning `notify_lock_path` on top of this would move the lock back
    # out of the redirected $HOME and silently defeat
    # `test_notify_nudges_coord_notify_under_the_shared_lock`, whose whole
    # job is to assert the redirection took.
    monkeypatch.setenv("HOME", str(tmp_path))

    def make(
        payloads, *, opts=None, verifier=None, config=None, oracle_gate=None,
        usage_prober=None, self_head_probe=None, config_loader=None, ticks=200,
    ):
        clock = {"t": 0.0}
        recorded: list[list[str]] = []

        def fake_run(argv, **kw):
            recorded.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "ok\n", "")

        monkeypatch.setattr("coord.drive.subprocess.run", fake_run)

        resolved_config = config or make_config()
        driver = Driver(
            repo=REPO,
            issue=ISSUE,
            opts=opts or DriveOptions(machine="precision", poll=1.0),
            config=resolved_config,
            fetcher=FakeFetcher(payloads),
            verifier=verifier or FakeVerifier(),
            oracle_gate=oracle_gate,
            # #1654: default to a no-op reload (hands back the SAME config
            # object every poll) — a real driver re-reads coordinator.yml
            # from disk every tick, but defaulting to that here would make
            # every existing test in this module implicitly depend on
            # `$COORD_CONFIG`/`~/.coord/coordinator.yml` resolving
            # successfully (or silently latching the one-warn-only path),
            # neither of which is what those tests are about. Tests
            # exercising the reload itself pass their own.
            config_loader=config_loader or (lambda _path: resolved_config),
            # #1466: never let a Driver test shell out to a real `claude -p
            # "/usage"` — default to a stub reporting "unknown" (same as no
            # probe at all), which the gate always treats as "proceed,
            # silently". Tests exercising the gate itself pass their own.
            usage_prober=usage_prober or (lambda: PlanLimits(status="unknown")),
            # #2443: default to a stub reporting a constant, never-moving
            # HEAD — same "opt in only the test that needs it" posture as
            # *usage_prober* above. Without this, every driver test would
            # exercise the REAL probe (a handful of local `git` reads
            # against this actual checkout, routed through `fake_run` above
            # since `coord.self_health` imports the same `subprocess`
            # module object) — harmless, but tying every other test's
            # behaviour to this repo's own git state is exactly the kind of
            # incidental coupling worth avoiding.
            self_head_probe=self_head_probe or (lambda: "unchanging-sha"),
            sleeper=lambda secs: clock.__setitem__("t", clock["t"] + secs),
            clock=lambda: clock["t"],
        )
        driver.recorded = recorded  # type: ignore[attr-defined]
        return driver

    return make


def test_driver_exits_zero_on_a_verified_merge(driver_factory, capsys):
    driver = driver_factory([board(status="merged")])
    assert driver.run() == EXIT_OK
    assert "MERGED" in capsys.readouterr().out


def test_driver_persists_the_retarget_bypass_so_a_later_poll_cannot_reblock(
    driver_factory, monkeypatch,
):
    """End-to-end through `Driver.run()`: when `decide()`'s automatic
    retarget bypass fires (`refused_policy_stale`), the loop must persist it
    onto the SAME assignment id via `coord.state.mark_premise_rechecked` —
    not just record it in the audit log — so a LATER poll that re-reads the
    identical fossil row (because the dispatch this poll just made has not
    yet produced a newer work-like row on the board) finds `work_premise_
    rechecked_at` already set and bypasses on that durable fact instead of
    re-deriving the live title-vs-branch check from scratch. `decide()`'s
    own unit test
    (`test_refused_policy_is_bypassed_when_already_durably_rechecked`)
    covers the READ half of this; this covers the WRITE half actually firing
    from the real loop."""
    recorded_rechecks: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "coord.state.mark_premise_rechecked",
        lambda assignment_id, reason: recorded_rechecks.append(
            (assignment_id, reason)
        ),
    )
    retargeted_title = "A completely different retargeted deliverable"
    first = board(
        status="refused_policy",
        assignment_id="w1",
        dispatched_at=1.0,
        branch=f"issue-{ISSUE}-old-pre-retarget-title",
    )
    first["issues"] = [
        {"repo_name": REPO, "number": ISSUE, "title": retargeted_title}
    ]
    # The bypass dispatch this poll makes (`fake_run` always returns rc=0,
    # see `driver_factory`) never produces a NEW work-like row on the
    # board — the second poll still reads the IDENTICAL `w1` fossil.
    # Terminating the loop here (instead of looping on the same bypass
    # forever) is `status="merged"`, which short-circuits before `decide()`
    # ever re-reaches the `refused_policy` branch — this test is about
    # whether the FIRST bypass persisted, not about a third poll.
    second = board(
        status="merged",
        assignment_id="w1",
        dispatched_at=1.0,
        branch=f"issue-{ISSUE}-old-pre-retarget-title",
    )
    # `first` appears twice: `Driver._loop`'s own preflight read consumes
    # index 0 before the poll loop starts (see
    # `test_driver_drives_on_when_the_slice_merges_mid_run`'s identical
    # convention), so index 1 is what the loop's FIRST iteration actually
    # decides on.
    driver = driver_factory([first, first, second])
    assert driver.run() == EXIT_OK
    assert recorded_rechecks
    aid, reason = recorded_rechecks[0]
    assert aid == "w1"
    assert "w1" in reason
    assert "retargeted" in reason.lower()


def _mixed_fleet_drive_config() -> Config:
    """#1906 acceptance fixture: one claude-only machine, one that also
    advertises `provider:opencode`, wired through `providers.labels` so a
    `harness:opencode` label resolves the effective provider."""
    return Config(
        repos=[Repo(name=REPO, github="john/claude-coordinator", test_command="pytest -q")],
        machines=[
            Machine(name="claude-only", host="claude-only", repos=[REPO]),
            Machine(
                name="opencode-box", host="opencode-box", repos=[REPO],
                capabilities=["provider:opencode"],
            ),
        ],
        providers=ProvidersConfig(
            definitions={"opencode": ProviderDef(type="opencode")},
            labels={"harness:opencode": "opencode"},
        ),
    )


def test_driver_auto_picks_the_capable_machine_for_an_opencode_labelled_issue(
    driver_factory, capsys,
):
    """#1906 end-to-end acceptance: no `--machine`, the issue's cached label
    resolves to `opencode`, and the dispatched `coord assign` argv — the
    actual dispatch target, not just the absence of a #1711 exception —
    names the capable machine, never the incapable one."""
    payload = {
        "assignments": [],
        "issues": [{"repo_name": REPO, "number": ISSUE, "labels": ["harness:opencode"]}],
    }
    driver = driver_factory(
        [payload],
        opts=DriveOptions(machine="", poll=1.0, deadline_mins=0.5 / 60.0),
        config=_mixed_fleet_drive_config(),
    )
    assert driver.run() == EXIT_DEADLINE
    assert driver.recorded, "expected at least one dispatched coord command"
    dispatched = driver.recorded[0]
    assert "assign" in dispatched
    assert "opencode-box" in dispatched
    assert "claude-only" not in dispatched
    assert "opencode" in capsys.readouterr().out  # the provider provenance log line


def test_driver_reports_the_distinct_no_capable_machine_error(driver_factory):
    """The fleet hosts the repo but nobody advertises `opencode` — must not
    read as the generic 'no unpaused machine hosts' message (#1906)."""
    config = _mixed_fleet_drive_config()
    config.machines = [config.machines[0]]  # claude-only survives; opencode-box doesn't
    payload = {
        "assignments": [],
        "issues": [{"repo_name": REPO, "number": ISSUE, "labels": ["harness:opencode"]}],
    }
    driver = driver_factory(
        [payload], opts=DriveOptions(machine=""), config=config,
    )
    with pytest.raises(DriveError) as exc:
        driver.run()
    message = str(exc.value)
    assert "no unpaused machine advertises" in message
    assert "opencode" in message
    assert exc.value.exit_code == EXIT_USAGE


def test_driver_warns_loudly_when_the_pause_set_is_unreadable(driver_factory, capsys, monkeypatch):
    """#2807: an unreadable pause set must not silently degrade to "nothing
    is paused" with no trace anywhere. `pick_machine_choice` still fails
    open (auto-picks "precision" — the sole host), but the driver's own
    startup log must carry a loud warning about it, the same way it already
    surfaces the #1906 provider provenance line."""

    def _boom(*a, **k):
        raise OSError("permission denied")

    monkeypatch.setattr("coord.machine_pause.paused_set", _boom)
    driver = driver_factory(
        [board(status="running")],
        opts=DriveOptions(machine="", poll=1.0, deadline_mins=0.5 / 60.0),
    )
    assert driver.run() == EXIT_DEADLINE
    err = capsys.readouterr().err
    assert "pause set unreadable" in err
    assert "permission denied" in err


def test_driver_stays_quiet_about_pause_reads_when_an_explicit_machine_is_given(
    driver_factory, capsys, monkeypatch,
):
    """An explicit `--machine` bypasses the auto-pick entirely (#1906's own
    `opts.machine` short-circuit) — the pause-read warning is only
    meaningful for an auto-pick, so it must not fire here."""

    def _boom(*a, **k):
        raise OSError("permission denied")

    monkeypatch.setattr("coord.machine_pause.paused_set", _boom)
    driver = driver_factory(
        [board(status="running")],
        opts=DriveOptions(machine="precision", poll=1.0, deadline_mins=0.5 / 60.0),
    )
    assert driver.run() == EXIT_DEADLINE
    assert "pause set unreadable" not in capsys.readouterr().err


# ═══════════════════════════════════════════════════════════════════════════
# #1499: audit events at the driver's own boundaries
# ═══════════════════════════════════════════════════════════════════════════


def _drive_audit_rows(coord_db):
    rows = coord_db.execute(
        "SELECT event_type, actor, category, repo, issue, summary, details_json "
        "FROM audit_log WHERE category = 'drive' ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def test_run_records_drive_started_and_drive_exited_on_a_clean_finish(
    driver_factory, coord_db, capsys
):
    driver = driver_factory([board(status="merged")])
    assert driver.run() == EXIT_OK
    capsys.readouterr()

    rows = _drive_audit_rows(coord_db)
    assert [r["event_type"] for r in rows] == ["drive_started", "drive_exited"]
    for r in rows:
        assert r["actor"] == "drive"
        assert r["repo"] == REPO
        assert r["issue"] == ISSUE
    exit_details = json.loads(rows[1]["details_json"])
    assert exit_details["exit_code"] == EXIT_OK


def test_run_records_drive_exited_with_the_terminal_failure_reason(
    driver_factory, coord_db, capsys
):
    # A work assignment that failed outright is a terminal DriveError exit —
    # the exact "why did it stop?" the audit trail needs to answer after the
    # driver process is long gone.
    driver = driver_factory([board(status="failed")])
    code = driver.run()
    capsys.readouterr()
    assert code == EXIT_TERMINAL_FAILURE

    rows = _drive_audit_rows(coord_db)
    assert [r["event_type"] for r in rows] == ["drive_started", "drive_exited"]
    exit_details = json.loads(rows[1]["details_json"])
    assert exit_details["exit_code"] == EXIT_TERMINAL_FAILURE
    assert "failed" in rows[1]["summary"]


# ── #1453: the preflight banner never leaves oracle mode unstated ───────────


def test_driver_banner_reports_normal_drive_when_no_acceptance_driver_is_configured(
    driver_factory, capsys,
):
    driver = driver_factory([board(status="merged")])
    assert driver.run() == EXIT_OK
    out = capsys.readouterr().out
    assert "acceptance" in out
    assert "no acceptance.drivers entry" in out


def test_driver_banner_reports_oracle_drive_when_the_gate_is_satisfied(
    driver_factory, capsys,
):
    payload = board(status="merged")
    payload["issues"] = [{"repo_name": REPO, "number": ISSUE, "milestone_number": 38}]
    payload["milestone_work_orders"] = [
        {"repo_name": REPO, "tracking_issue": 1120, "nodes": [{"issue_number": ISSUE}]}
    ]
    driver = driver_factory(
        [payload],
        config=make_config_with_acceptance_driver(),
        oracle_gate=FakeGateChecker(exists=True),
    )
    assert driver.run() == EXIT_OK
    out = capsys.readouterr().out
    assert "ORACLE DRIVE" in out
    assert "ms-38" in out


def test_driver_banner_reports_normal_drive_under_no_acceptance(driver_factory, capsys):
    payload = board(status="merged")
    payload["issues"] = [{"repo_name": REPO, "number": ISSUE, "milestone_number": 38}]
    payload["milestone_work_orders"] = [
        {"repo_name": REPO, "tracking_issue": 1120, "nodes": [{"issue_number": ISSUE}]}
    ]
    driver = driver_factory(
        [payload],
        opts=DriveOptions(machine="precision", poll=1.0, no_acceptance=True),
        config=make_config_with_acceptance_driver(),
        oracle_gate=FakeGateChecker(exists=True),
    )
    assert driver.run() == EXIT_OK
    out = capsys.readouterr().out
    assert "--no-acceptance set" in out


def test_deadline_exit_names_the_merge_only_wait_when_review_approved_and_test_passed(
    driver_factory, capsys,
):
    """#4120 (quadraui#3009): this observer's own wall-clock budget running
    out must not read as a work/fix-round problem when the last state it
    read already shows review approved and Test passed — CI is the only
    gate still open, and no amount of relaunching a work/fix leg could
    have changed that. The exit message is the one place this driver's own
    voice survives into `coord.drive_queue`'s reconciliation and an
    operator's own reading of the audit trail, so it must say so plainly
    instead of a bare "deadline exceeded"."""
    payload = board(
        status="done", test_state="passed", review_state="done", review_iteration=0,
    )
    payload["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "done",
            "review_of_assignment_id": "w1",
            "review_verdict": "approve",
        }
    )
    # A raw merge-queue row still reading `CI running:` — `_decide_merge`
    # WAITs on this (see `test_a_blocked_merge_waits_and_reports_the_gate`)
    # rather than dispatching another `coord merge --only` attempt, so the
    # loop idles all the way to the deadline with review/test untouched.
    payload["merge_queue"] = [
        {
            "repo_name": REPO, "issue_number": ISSUE, "assignment_id": "w1",
            "state": "pending", "error": "CI running: build",
        }
    ]
    driver = driver_factory(
        [payload],
        opts=DriveOptions(machine="precision", poll=1.0, deadline_mins=0.2),
    )
    assert driver.run() == EXIT_DEADLINE
    err = capsys.readouterr().err
    assert "deadline of" in err
    assert "merge-only wait" in err
    assert "(#4120)" in err


def test_deadline_exit_stays_generic_without_a_confirmed_approve_and_pass(
    driver_factory, capsys,
):
    """The #4120 annotation must never fire on a guess — a plain `advisory`
    row with no review/test gates satisfied gets the ORIGINAL bare
    "deadline exceeded" wording, unchanged."""
    driver = driver_factory(
        [board(status="advisory", branch="issue-1392-x")],
        opts=DriveOptions(machine="precision", poll=1.0, deadline_mins=0.2),
        verifier=FakeVerifier(has_commits=None),
    )
    assert driver.run() == EXIT_DEADLINE
    err = capsys.readouterr().err
    assert "deadline of" in err
    assert "merge-only wait" not in err
    assert "(#4120)" not in err


def test_driver_shells_out_to_coord_and_never_calls_internals(driver_factory):
    """The CLI boundary, end to end: the merge really is a `coord` argv."""
    payload = board(
        status="done", test_state="passed", review_state="done", review_iteration=0
    )
    payload["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "done",
            "review_of_assignment_id": "w1",
            "review_verdict": "approve",
        }
    )
    driver = driver_factory(
        [payload],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_merge_attempts=1, deadline_mins=1.0
        ),
    )
    assert driver.run() == EXIT_TERMINAL_FAILURE  # cap reached, never landed
    argvs = [" ".join(a) for a in driver.recorded]  # type: ignore[attr-defined]
    assert any("merge --only w1 --method rebase" in a for a in argvs), argvs


def test_driver_captures_the_merge_attempts_own_diagnostic_into_the_die_message(
    driver_factory, monkeypatch, capsys,
):
    """#2078 end to end: `Driver._loop` must actually capture each `coord
    merge --only` attempt's stdout/stderr (what `_explain_missing_only_entry`
    prints when there's no queue entry) and thread it through to the final
    give-up message — not just leave the pure-decide()-level plumbing
    (`counters.last_merge_diagnostic`) unwired.

    The diagnostic here deliberately reports "identifier did not resolve"
    (no board row matched at all) rather than a named gate — a named-gate
    diagnostic exercises the WAIT-instead-of-retry arm (covered at the pure
    `decide()` level by `test_empty_status_with_a_known_gate_block_waits_
    instead_of_retrying_blind`), which would make this run stall out at the
    deadline instead of reaching the exhausted-attempts die this test wants.
    """
    payload = board(
        status="done", test_state="passed", review_state="done", review_iteration=0
    )
    payload["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "done",
            "review_of_assignment_id": "w1",
            "review_verdict": "approve",
        }
    )
    driver = driver_factory(
        [payload],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_merge_attempts=1, deadline_mins=1.0
        ),
    )

    def fake_run(argv, **kw):
        if "merge" in argv and "--only" in argv:
            return subprocess.CompletedProcess(
                argv, 1,
                "merge-queue: no entry found for 'w1' (tried assignment_id, "
                "repo#issue, issue number, and branch name)\n"
                "  no done work row on the board matches that identifier "
                "either — the identifier did not resolve.\n",
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    monkeypatch.setattr("coord.drive.subprocess.run", fake_run)

    assert driver.run() == EXIT_TERMINAL_FAILURE
    err = capsys.readouterr().err
    assert "no entry found for 'w1'" in err
    assert "identifier did not resolve" in err


def _oracle_slice_payload(*, author_status: str, work: dict | None = None) -> dict:
    """#2157 fixture: an oracle-mode board whose JIT acceptance slice is
    authored, tested, approved — with *author_status* deciding whether its
    row has reconciled to 'merged' yet — and NO merge-queue entry visible at
    all (`merge_status == ''`), which is exactly what coord-portal#51's board
    reported while the slice's queue entry already read 'merged'."""
    return {
        "assignments": [
            {
                "repo_name": REPO,
                "issue_number": 1120,          # the milestone TRACKING issue
                "for_issue_number": ISSUE,     # ...scoped to THIS issue
                "type": "test-author",
                "assignment_id": "ta1",
                "dispatched_at": 1.0,
                "status": author_status,
                "branch": "test-author-ms-38-slice-1392",
                "machine_name": "precision",
                "test_state": "passed",
            },
            {
                "repo_name": REPO,
                "issue_number": 1120,
                "type": "review",
                "assignment_id": "rv1",
                "dispatched_at": 2.0,
                "status": "done",
                "review_of_assignment_id": "ta1",
                "review_verdict": "approve",
            },
            *([work] if work else []),
        ],
        "issues": [{"repo_name": REPO, "number": ISSUE, "milestone_number": 38}],
        "milestone_work_orders": [
            {"repo_name": REPO, "tracking_issue": 1120, "nodes": [{"issue_number": ISSUE}]}
        ],
    }


def test_driver_drives_on_when_the_slice_merges_mid_run(driver_factory, monkeypatch):
    """#2157 end to end — the coord-portal#51 regression.

    The slice's PR lands mid-drive, so `coord merge --only ta1` reports it as
    already merged. Pre-#2157 that reading was a failed attempt: with the cap
    at 1 the very next poll died `EXIT_TERMINAL_FAILURE` ("merge attempted 1
    times without landing"), which `coord drive-queue` turns into a `blocked`
    entry — for an issue whose merge had SUCCEEDED. It must instead wait out
    the board reconciling and then dispatch the work it was gating.
    """
    payloads = [
        # The preflight banner's own fetch.
        _oracle_slice_payload(author_status="done"),
        # Poll 1: the slice is authored/tested/approved with no visible queue
        # entry — the driver spends its one attempt on `coord merge --only`,
        # which reports the entry has already merged.
        _oracle_slice_payload(author_status="done"),
        # Poll 2: the board STILL has not reconciled. With max_merge_attempts=1
        # this is exactly where the old code died with `exhausted`.
        _oracle_slice_payload(author_status="done"),
        # Poll 3: the board reconciles — the #1138 gate is satisfied and the
        # work this whole run exists to dispatch finally goes out.
        _oracle_slice_payload(author_status="merged"),
        # Poll 4: that work lands.
        _oracle_slice_payload(
            author_status="merged",
            work={
                "repo_name": REPO,
                "issue_number": ISSUE,
                "type": "work",
                "assignment_id": "w1",
                "dispatched_at": 3.0,
                "status": "merged",
                "branch": "issue-1392-x",
                "machine_name": "precision",
            },
        ),
    ]
    driver = driver_factory(
        payloads,
        opts=DriveOptions(
            machine="precision", poll=1.0, max_merge_attempts=1, deadline_mins=1.0
        ),
        config=make_config_with_acceptance_driver(),
        oracle_gate=FakeGateChecker(exists=True),
    )

    recorded: list[list[str]] = []

    def fake_run(argv, **kw):
        recorded.append(list(argv))
        if "merge" in argv and "--only" in argv:
            # Post-#2157 `coord merge --only` on a merged entry: exit 0.
            return subprocess.CompletedProcess(
                argv, 0,
                "merge-queue: entry 'ta1' already merged (PR #60) "
                "— nothing to do\n",
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    monkeypatch.setattr("coord.drive.subprocess.run", fake_run)

    assert driver.run() == EXIT_OK
    argvs = [" ".join(a) for a in recorded]
    # It really did reach the work-dispatch step the slice was gating...
    assert any("assign precision" in a for a in argvs), argvs
    # ...and it spent exactly ONE merge attempt doing so, not the cap.
    assert sum("merge --only ta1" in a for a in argvs) == 1, argvs


def test_driver_still_gives_up_when_the_merge_genuinely_never_lands(
    driver_factory, monkeypatch,
):
    """The other half of #2157: narrowing the guard to MERGED must not turn a
    slice that never lands into an unbounded spin. A CONFLICT refusal still
    burns the cap and still exits terminally."""
    driver = driver_factory(
        [_oracle_slice_payload(author_status="done")],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_merge_attempts=1, deadline_mins=1.0
        ),
        config=make_config_with_acceptance_driver(),
        oracle_gate=FakeGateChecker(exists=True),
    )

    recorded: list[list[str]] = []

    def fake_run(argv, **kw):
        recorded.append(list(argv))
        if "merge" in argv and "--only" in argv:
            return subprocess.CompletedProcess(
                argv, 1,
                "merge-queue: entry 'ta1' is in state 'conflict' (not PENDING) "
                "— cannot merge\n",
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    monkeypatch.setattr("coord.drive.subprocess.run", fake_run)

    assert driver.run() == EXIT_TERMINAL_FAILURE
    argvs = [" ".join(a) for a in recorded]
    assert not any("assign precision" in a for a in argvs), argvs


def test_driver_escalates_and_writes_the_record_via_the_cli(driver_factory):
    """#1505 end to end: a NEEDS_ATTENTION merge status escalates instead of
    burning `max_merge_attempts` on `coord merge --only`, and the write goes
    out as a `coord escalate record` argv — the CLI-is-the-contract rule,
    executed by the I/O shell (`Driver.run`), never `decide()` directly."""
    payload = board(
        status="done", test_state="passed", review_state="done", review_iteration=0
    )
    payload["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "done",
            "review_of_assignment_id": "w1",
            "review_verdict": "approve",
        }
    )
    payload["merge_plan"] = [
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "status": "NEEDS_ATTENTION",
            "assignment_id": "w1",
            "pr_url": "https://github.com/john/claude-coordinator/pull/1496",
        }
    ]
    driver = driver_factory(
        [payload],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_merge_attempts=3, deadline_mins=1.0
        ),
    )
    assert driver.run() == EXIT_ESCALATED
    argvs = [" ".join(a) for a in driver.recorded]  # type: ignore[attr-defined]
    assert any("escalate record" in a for a in argvs), argvs
    assert any("gh pr merge 1496 --rebase" in a for a in argvs), argvs
    assert not any(" merge --only" in a for a in argvs), argvs


def test_driver_escalates_a_gate_divergence_without_ever_attempting_the_merge(
    driver_factory,
):
    """#1526 end to end: `/board`'s `merge_plan` reads READY (a normal
    daemon-backed board build — `merge_queue.plan()`'s own render-time gate
    check didn't have the live SHA data to catch the staleness a REAL `coord
    merge` attempt would), but its `reason` already carries a smoke refusal
    left over from state persisted on the raw queue row. `work_test_state`
    reads 'passed'. `coord merge --only` must never even run — the
    divergence escalates on the very first poll.
    """
    payload = board(
        status="done", test_state="passed", review_state="done", review_iteration=0
    )
    payload["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "done",
            "review_of_assignment_id": "w1",
            "review_verdict": "approve",
        }
    )
    payload["merge_plan"] = [
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "status": "READY",
            "reason": "smoke test required but no verdict recorded",
            "assignment_id": "w1",
        }
    ]
    driver = driver_factory(
        [payload],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_merge_attempts=3, deadline_mins=1.0
        ),
    )
    assert driver.run() == EXIT_ESCALATED
    argvs = [" ".join(a) for a in driver.recorded]  # type: ignore[attr-defined]
    assert any("escalate record" in a for a in argvs), argvs
    assert any("coord test w1 --passed" in a for a in argvs), argvs
    assert not any(" merge --only" in a for a in argvs), argvs


def test_driver_posts_a_durable_comment_when_a_gate_divergence_escalates(
    driver_factory, monkeypatch,
):
    """#1526: the tmux pane and the `coord escalate` board row are not
    enough — both disappear the moment the drive session ends unless an
    operator already knows to look. The escalation must also reach the
    issue itself. Stubs `github_ops.post_issue_comment` so this never
    shells out to a real `gh`.
    """
    posted: list[tuple[str, int, str]] = []
    monkeypatch.setattr(
        "coord.github_ops.post_issue_comment",
        lambda repo, issue, body: posted.append((repo, issue, body)),
    )
    payload = board(
        status="done", test_state="passed", review_state="done", review_iteration=0
    )
    payload["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "done",
            "review_of_assignment_id": "w1",
            "review_verdict": "approve",
        }
    )
    payload["merge_plan"] = [
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "status": "READY",
            "reason": "smoke test required but no verdict recorded",
            "assignment_id": "w1",
        }
    ]
    driver = driver_factory(
        [payload],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_merge_attempts=3, deadline_mins=1.0
        ),
    )
    assert driver.run() == EXIT_ESCALATED
    assert len(posted) == 1
    repo_github, issue_number, body = posted[0]
    assert repo_github == "john/claude-coordinator"
    assert issue_number == ISSUE
    assert "smoke" in body.lower()


def test_driver_does_not_post_a_comment_on_a_normal_merge(driver_factory, monkeypatch):
    """The new #1526 comment channel is scoped to escalations only — a
    normal verified merge must not grow a GitHub side-effect it never had
    before."""
    posted: list[tuple[str, int, str]] = []
    monkeypatch.setattr(
        "coord.github_ops.post_issue_comment",
        lambda repo, issue, body: posted.append((repo, issue, body)),
    )
    driver = driver_factory([board(status="merged")])
    assert driver.run() == EXIT_OK
    assert posted == []


def test_driver_retries_a_conflict_originated_needs_attention_instead_of_escalating(
    driver_factory,
):
    """#1505 review fix, end to end: a normal daemon-backed board populates
    `merge_plan` on nearly every `/board` build, and `merge_queue.plan()`
    collapses a fresh CONFLICT into "NEEDS_ATTENTION" for display — that is
    the value `_decide_merge` actually receives for a still-auto-fixable
    conflict, NOT the literal string "CONFLICT". If the raw `merge_queue`
    row isn't cross-checked (`drive_state._merge_entry`), this escalates
    immediately and never gives `coord merge --only` (and the
    `classify_conflict`/`dispatch_conflict_fix` machinery it runs, #1474)
    another poll to clear the conflict — the same failure shape #1505 was
    opened to fix, just moved from HUMAN_REQUIRED onto every ordinary
    conflict. The board here never actually changes state (no fake merge
    lands), so the run must exhaust its bounded attempt cap and die with
    the generic exhaustion message — never the escalate branch.
    """
    payload = board(
        status="done", test_state="passed", review_state="done", review_iteration=0
    )
    payload["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "done",
            "review_of_assignment_id": "w1",
            "review_verdict": "approve",
        }
    )
    payload["merge_plan"] = [
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "status": "NEEDS_ATTENTION",
            "assignment_id": "w1",
        }
    ]
    payload["merge_queue"] = [
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "state": "conflict",
            "error": "rebase failed",
            "assignment_id": "w1",
        }
    ]
    driver = driver_factory(
        [payload],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_merge_attempts=2, deadline_mins=1.0
        ),
    )
    assert driver.run() == EXIT_TERMINAL_FAILURE  # cap reached, never escalated
    argvs = [" ".join(a) for a in driver.recorded]  # type: ignore[attr-defined]
    assert any("merge --only w1 --method rebase" in a for a in argvs), argvs
    assert not any("escalate record" in a for a in argvs), argvs


def test_driver_returns_the_deadline_code_when_time_runs_out(driver_factory, capsys):
    driver = driver_factory(
        [board(status="done", test_state="")],
        opts=DriveOptions(machine="precision", poll=30.0, deadline_mins=1.0),
    )
    assert driver.run() == EXIT_DEADLINE
    assert "deadline" in capsys.readouterr().err


def test_driver_self_heals_when_code_moves_underneath_a_stuck_wait(
    driver_factory, capsys,
):
    """#2443: the claude-coordinator#2286 shape end to end. `_decide_
    advisory`'s "could not verify branch commits (git fetch failed),
    retrying" WAIT (#2426) repeats byte-for-byte every poll as long as
    nothing about the underlying condition changes — exactly what a stuck
    `git fetch` looks like, and exactly what a session running STALE
    in-memory `coord/drive.py` code can never resolve on its own (Python
    never reloads an already-imported module). If this session's own
    on-disk checkout moves while it is stuck in that loop, it must self-exit
    (`EXIT_SELF_STALE`) instead of polling the same dead logic to
    `--deadline` — the recovery is `coord drive-queue` relaunching fresh,
    not this process outliving its own bug fix."""
    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        # Call 1 is `_loop`'s own start-of-run baseline capture. Every call
        # after that is a self-heal re-check, made only once the WAIT
        # streak crosses the threshold — return a DIFFERENT sha from the
        # second call onward to simulate a fix landing mid-run.
        return "aaaaaaaaaaaa" if calls["n"] == 1 else "bbbbbbbbbbbb"

    driver = driver_factory(
        [board(status="advisory", branch="issue-1392-x")],
        opts=DriveOptions(machine="precision", poll=1.0, deadline_mins=60.0),
        verifier=FakeVerifier(has_commits=None),
        self_head_probe=probe,
    )
    assert driver.run() == EXIT_SELF_STALE
    err = capsys.readouterr().err
    assert "code changed underneath this session" in err
    assert "aaaaaaaa" in err  # the recorded start sha, truncated to 8 chars
    assert "bbbbbbbb" in err  # the recorded moved-to sha, truncated
    # It genuinely waited out the streak threshold instead of firing on the
    # very first repeat of the label — the start capture plus AT LEAST one
    # re-check, never on call 1 alone.
    assert calls["n"] >= 2


def test_driver_keeps_waiting_when_the_same_wait_repeats_but_code_has_not_moved(
    driver_factory, capsys,
):
    """The other half of #2443: an identical WAIT label repeating is not, on
    its own, grounds to self-exit — only a MOVED on-disk HEAD is. The
    ordinary, overwhelmingly common case (the underlying condition just
    genuinely has not resolved yet) must keep polling exactly as before,
    all the way to `--deadline` — this must never fire for a
    slow-but-progressing wait."""
    driver = driver_factory(
        [board(status="advisory", branch="issue-1392-x")],
        opts=DriveOptions(machine="precision", poll=1.0, deadline_mins=0.2),
        verifier=FakeVerifier(has_commits=None),
        self_head_probe=lambda: "unchanging-sha",
    )
    assert driver.run() == EXIT_DEADLINE
    assert "deadline" in capsys.readouterr().err


def test_driver_tolerates_a_transport_blip_mid_loop_and_retries(driver_factory, capsys):
    """A daemon blip must be a retry next poll, never a traceback."""
    driver = driver_factory([board(status="merged")])
    driver.fetcher = FakeFetcher(
        [board(status="merged")],
        error=RuntimeError("connection reset"),
        error_on_call=2,  # call 1 is the preflight read
    )
    assert driver.run() == EXIT_OK
    assert "state read failed" in capsys.readouterr().err


def test_a_blip_on_the_preflight_read_is_a_usage_error(driver_factory):
    """Preflight has nothing to resume from — mirrors the bash `die ... 2`."""
    driver = driver_factory([board(status="merged")])
    driver.fetcher = FakeFetcher([board()], error=RuntimeError("no route to host"))
    with pytest.raises(DriveError) as exc:
        driver.run()
    assert exc.value.exit_code == EXIT_USAGE


@pytest.mark.posix_only
@_needs_real_flock
def test_driver_refuses_a_second_run_on_the_same_issue(driver_factory, tmp_path):
    """A per-issue lock: two drivers on the same issue would double-dispatch."""
    held = FileLock(tmp_path / f"lock-{REPO}-{ISSUE}")
    held.acquire(timeout=0.0)
    (tmp_path / f"holder-{REPO}-{ISSUE}").write_text(
        "someone else (pid 1)\n", encoding="utf-8"
    )
    try:
        driver = driver_factory([board(status="merged")])
        with pytest.raises(DriveError) as exc:
            driver.run()
        assert "already driving" in str(exc.value)
        assert "someone else" in str(exc.value)
        assert exc.value.exit_code == EXIT_USAGE
    finally:
        held.release()


@pytest.mark.posix_only
@_needs_real_flock
def test_driver_allows_a_concurrent_run_on_a_different_issue(driver_factory, tmp_path):
    held = FileLock(tmp_path / f"lock-{REPO}-999")
    held.acquire(timeout=0.0)
    try:
        driver = driver_factory([board(status="merged")])
        assert driver.run() == EXIT_OK
    finally:
        held.release()


@pytest.mark.posix_only
@_needs_real_flock
def test_driver_releases_the_lock_and_removes_the_holder_file(driver_factory, tmp_path):
    driver = driver_factory([board(status="merged")])
    assert driver.run() == EXIT_OK
    assert not (tmp_path / f"holder-{REPO}-{ISSUE}").exists()
    FileLock(tmp_path / f"lock-{REPO}-{ISSUE}").acquire(timeout=0.0)


def test_dry_run_prints_the_state_and_exits_without_dispatching(driver_factory, capsys):
    driver = driver_factory(
        [board(status="done", test_state="")],
        opts=DriveOptions(machine="precision", dry_run=True),
    )
    assert driver.run() == EXIT_OK
    out = capsys.readouterr().out
    assert "WORK_AID" in out
    body = out[out.index("{") :]
    parsed = json.loads(body[: body.rindex("}") + 1])
    assert parsed["WORK_AID"] == "w1"
    assert driver.recorded == []  # type: ignore[attr-defined]


def test_driver_reports_an_unconfigured_repo_as_a_usage_error(driver_factory):
    driver = driver_factory([board()])
    driver.repo = "not-a-repo"
    with pytest.raises(DriveError) as exc:
        driver.run()
    assert exc.value.exit_code == EXIT_USAGE


def test_a_driveerror_raised_before_the_poll_loop_is_written_to_the_run_log(
    driver_factory, tmp_path,
):
    """#3600: `preflight()`'s own refusals (e.g. "no unpaused machine hosts
    ... — pass --machine", raised when a release cordon leaves an unpinned
    entry with zero candidates) happen BEFORE the poll loop's `decide()`
    ever runs — unlike #2712's `_die()` case, there is no `Action` for
    `run()`'s normal exit-narration to fold into the log, only a raised
    `DriveError` the surrounding `except BaseException` catches. Before this
    fix the run log held only the "drive loop started" marker: `self.log`/
    `self.warn` reach `self.out`/`self.err` only, and for a `--tmux` drive
    those are the tmux pane, destroyed the instant the session dies —
    exactly how quadraui#1102/#1103 died leaving nothing to diagnose from.
    Reusing the SAME failure this test's sibling above raises (an
    unconfigured repo) is enough to exercise the gap: any pre-loop
    `DriveError` takes the identical `run()` code path."""
    driver = driver_factory([board()])
    driver.repo = "not-a-repo"
    with pytest.raises(DriveError):
        driver.run()
    log_text = (tmp_path / f"not-a-repo-{ISSUE}.log").read_text(encoding="utf-8")
    assert "drive loop started" in log_text
    assert "drive exited" in log_text
    assert "not-a-repo" in log_text


def test_driver_writes_the_per_issue_run_log(driver_factory, tmp_path):
    payload = board(status="done", test_state="")
    driver = driver_factory(
        [payload], opts=DriveOptions(machine="precision", skip_test=True, poll=1.0,
                                     deadline_mins=0.05)
    )
    driver.run()
    log = tmp_path / f"{REPO}-{ISSUE}.log"
    assert log.exists() and "ok" in log.read_text(encoding="utf-8")


def test_die_exit_message_is_written_to_the_run_log_not_just_the_pane(
    driver_factory, tmp_path, monkeypatch
):
    """#2712 second defect: `_die()`'s message reached `self.warn` only —
    stderr, which for a `--tmux` drive is the tmux pane, destroyed the
    instant the session exits (the exact moment this fires). Without also
    appending it to `_run_log` (the file `launch_drive_in_tmux`'s own
    docstring calls out as the thing that survives the pane), a drive that
    dies mid-merge leaves `/tmp/coord-drive-issue-<uid>/<repo>-<issue>.log`
    simply stopping after its last narrated action with no explanation
    recorded anywhere — reading as "stalled" instead of "failed"."""
    driver = driver_factory([board(status="done", test_state="")])

    def fake_decide(*a, **kw):
        return _die(
            "merge attempted 3 times without landing.\n"
            "   Last board state: status='CONFLICT' reason='rebase failed'"
        )

    monkeypatch.setattr("coord.drive.decide", fake_decide)
    exit_code = driver.run()
    assert exit_code == EXIT_TERMINAL_FAILURE
    log_text = (tmp_path / f"{REPO}-{ISSUE}.log").read_text(encoding="utf-8")
    assert "merge attempted 3 times without landing." in log_text
    assert "Last board state: status='CONFLICT' reason='rebase failed'" in log_text


def test_a_die_exit_does_not_duplicate_its_reason_in_the_run_log(
    driver_factory, tmp_path, monkeypatch,
):
    """#3600 review round 1 non-blocking finding: `run()` used to append its
    own `drive_exited` summary on EVERY exit, including the ordinary
    `_die()`/`_succeed()` path `_loop` itself already appends
    `action.message` to (#2712) — so a `_die()` exit's explanation ended up
    in the run log TWICE (once plain, once re-wrapped as "drive exited for
    ... (exit_code=N): <same text>"), and even a clean run gained a
    redundant "drive exited for ... (exit_code=0): ok" line it never used
    to have. `run()` now skips its own append for that one path
    (`_exit_action_logged`) — every other terminal path is unaffected, see
    the sibling test below."""
    driver = driver_factory([board(status="done", test_state="")])

    def fake_decide(*a, **kw):
        return _die("boom — distinctive once-only text")

    monkeypatch.setattr("coord.drive.decide", fake_decide)
    exit_code = driver.run()
    assert exit_code == EXIT_TERMINAL_FAILURE
    log_text = (tmp_path / f"{REPO}-{ISSUE}.log").read_text(encoding="utf-8")
    assert log_text.count("boom — distinctive once-only text") == 1
    assert "drive exited for" not in log_text


def test_a_deadline_exit_still_logs_its_summary_exactly_once(driver_factory, tmp_path):
    """Unlike the `_die()`/`_succeed()` path above, `EXIT_DEADLINE` never
    goes through `_loop`'s `action.is_exit` branch — `self.warn()` only
    reaches the tmux pane, not `_run_log` — so `run()`'s own `drive_exited`
    summary append must stay the ONLY record for this path, unaffected by
    the #3600 review round 1 de-duplication above."""
    driver = driver_factory(
        [board(status="running")],
        opts=DriveOptions(machine="precision", poll=1.0, deadline_mins=2.5 / 60.0),
    )
    assert driver.run() == EXIT_DEADLINE
    log_text = (tmp_path / f"{REPO}-{ISSUE}.log").read_text(encoding="utf-8")
    assert log_text.count("drive exited for") == 1


def test_driver_writes_a_start_marker_even_when_the_loop_never_spawns_anything(
    driver_factory, tmp_path
):
    """#1606: `decide()`'s very first branch after "merged" is a pure `WAIT`
    with no command whenever `state.active_count > 0` — the ordinary,
    majority-case shape of attaching to an issue that already has another
    assignment active (a review or merge dispatched via the TUI's
    interactive-agent flow, or a drive re-attached after a previous tmux
    session died mid-run). That loop never calls `_spawn` (the only other
    writer of the run log), so it must sit alive-but-log-silent for the
    whole `--poll` interval — UNLESS `Driver.run()` itself stamps a start
    marker the instant its per-issue lock is acquired, which is what
    `launch_drive_in_tmux`'s post-launch verification (~8s window) actually
    relies on to avoid killing this exact healthy session."""
    payload = board(status="dispatched")  # non-terminal → counted in `active`
    driver = driver_factory(
        [payload],
        opts=DriveOptions(machine="precision", poll=1.0, deadline_mins=0.001),
    )
    exit_code = driver.run()
    assert exit_code == EXIT_DEADLINE
    assert driver.recorded == []  # never spawned a `coord` subcommand
    log = tmp_path / f"{REPO}-{ISSUE}.log"
    assert log.exists()
    assert "drive loop started" in log.read_text(encoding="utf-8")


def test_a_die_on_error_action_raises_a_drive_error(driver_factory, monkeypatch):
    driver = driver_factory([board(status="failed", failure_reason="boom")])

    def failing_run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "nope")

    monkeypatch.setattr("coord.drive.subprocess.run", failing_run)
    with pytest.raises(DriveError) as exc:
        driver.run()
    assert exc.value.exit_code == EXIT_TERMINAL_FAILURE


# ═══════════════════════════════════════════════════════════════════════════
# #2618: surviving a `coord-serve` restart mid-drive. `_spawn` is the ONE
# place every daemon-mutating `coord` subcommand this driver runs actually
# executes — see its own #2618 comment in coord/drive.py for the full
# investigation. These exercise `_spawn` directly (not through the whole
# `decide()`/`_loop()` machinery) so the retry/give-up boundary is pinned
# precisely, independent of which Action happened to trigger it.
# ═══════════════════════════════════════════════════════════════════════════


def test_spawn_retries_a_clean_connection_refusal_and_recovers(
    driver_factory, monkeypatch,
):
    driver = driver_factory([board(status="merged")])
    calls: list[list[str]] = []

    def flaky_run(argv, **kw):
        calls.append(list(argv))
        if len(calls) <= 2:
            # httpx's own wording for an ECONNREFUSED, as seen in a `coord`
            # subcommand's captured stderr when the daemon isn't listening
            # yet (a `coord-serve` restart in progress).
            return subprocess.CompletedProcess(
                argv, 1, "",
                "httpx.ConnectError: [Errno 111] Connection refused",
            )
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    monkeypatch.setattr("coord.drive.subprocess.run", flaky_run)
    rc = driver._spawn(["coord", "test", "--passed", "w1"])
    assert rc == 0
    assert len(calls) == 3  # two refusals ridden out, then the real attempt
    assert driver._last_run_output == "ok"


def test_spawn_gives_up_after_the_retry_budget_on_a_connection_refusal(
    driver_factory, monkeypatch,
):
    from coord.drive import _DAEMON_CONN_REFUSED_RETRIES

    driver = driver_factory([board(status="merged")])
    calls: list[list[str]] = []

    def always_refused(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 1, "",
            "requests.exceptions.ConnectionError: Failed to establish a new "
            "connection: [Errno 111] Connection refused",
        )

    monkeypatch.setattr("coord.drive.subprocess.run", always_refused)
    rc = driver._spawn(["coord", "test", "--passed", "w1"])
    assert rc == 1  # a genuinely-down daemon still surfaces as a failure
    assert len(calls) == _DAEMON_CONN_REFUSED_RETRIES + 1  # bounded, not infinite


def test_spawn_does_not_retry_an_ordinary_command_failure(driver_factory, monkeypatch):
    """A ValueError from bad input, a guard refusal, a stack trace — none of
    these carry the connection-refused signature, so retrying would just
    delay a real failure's diagnosis for no reason (and, for a
    non-idempotent RUN action, risk a double-dispatch on top)."""
    driver = driver_factory([board(status="merged")])
    calls: list[list[str]] = []

    def failing_run(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 1, "", "ValueError: no such machine 'elitebook'",
        )

    monkeypatch.setattr("coord.drive.subprocess.run", failing_run)
    rc = driver._spawn(["coord", "assign", "precision", REPO, str(ISSUE)])
    assert rc == 1
    assert len(calls) == 1  # not retried


def test_looks_like_daemon_connection_refused_matches_known_signatures():
    from coord.drive import _looks_like_daemon_connection_refused as looks

    assert looks("httpx.ConnectError: [Errno 111] Connection refused")
    assert looks(
        "requests.exceptions.ConnectionError: Failed to establish a new "
        "connection: [Errno 111] Connection refused"
    )
    assert looks("Connection refused")  # bare OS-level wording
    assert not looks("ValueError: no such machine 'elitebook'")
    assert not looks("")
    # A reset or timeout mid-request is ambiguous (the daemon may already
    # have processed it) — deliberately NOT matched, see the #2618 comment.
    assert not looks("httpx.ReadTimeout: timed out")
    assert not looks("ConnectionResetError: [Errno 104] Connection reset by peer")


# ═══════════════════════════════════════════════════════════════════════════
# #4533: a `coord fix` dispatch that hits an AMBIGUOUS transient failure (a
# read timeout, a connection reset, a 5xx) must not cost the drive its exit
# (and the repo its running slot) on the first hit. `_run_fix_dispatch` is
# the ONE place this retry loop lives; these exercise it directly (the same
# posture the #2618 `_spawn` tests above take for the connection-refused
# case) so the retry/give-up/already-landed boundaries are pinned precisely.
# ═══════════════════════════════════════════════════════════════════════════


def test_fix_dispatch_retries_a_transient_timeout_then_succeeds(
    driver_factory, monkeypatch,
):
    """#4533 acceptance bullet 1: a dispatch that raises `httpx.ReadTimeout`
    twice then succeeds results in one dispatched fix and no drive exit."""
    driver = driver_factory([board(status="merged")])
    driver.fix_already_landed = lambda *a, **k: False  # never landed
    calls: list[list[str]] = []

    def flaky_run(argv, **kw):
        calls.append(list(argv))
        if len(calls) <= 2:
            return subprocess.CompletedProcess(
                argv, 1, "", "error: dispatch failed: httpx.ReadTimeout: timed out",
            )
        return subprocess.CompletedProcess(argv, 0, "Fix-up worker dispatched\n", "")

    monkeypatch.setattr("coord.drive.subprocess.run", flaky_run)
    action = Action(
        kind=RUN, command=("fix", "w1"), error_message="coord fix w1 failed to dispatch.",
    )
    rc = driver._run_fix_dispatch(action)
    assert rc == 0
    assert len(calls) == 3  # two timeouts ridden out, then the real attempt
    assert driver._transient_dispatch_retry_exhausted is False


def test_fix_dispatch_detects_a_late_landing_and_does_not_redispatch(
    driver_factory, monkeypatch,
):
    """#4533 acceptance bullet 2: a dispatch that times out on THIS client
    after the server actually created the assignment is detected on retry
    (via a board re-check) and never dispatched a second time."""
    driver = driver_factory([board(status="merged")])
    landed_checks: list[tuple[str, float]] = []

    def fake_landed(work_aid: str, since: float, cfg=None) -> bool:
        landed_checks.append((work_aid, since))
        return True  # the server DID create the follow-up assignment

    driver.fix_already_landed = fake_landed
    calls: list[list[str]] = []

    def always_times_out(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 1, "", "error: dispatch failed: httpx.ReadTimeout: timed out",
        )

    monkeypatch.setattr("coord.drive.subprocess.run", always_times_out)
    action = Action(
        kind=RUN, command=("fix", "w1"), error_message="coord fix w1 failed to dispatch.",
    )
    rc = driver._run_fix_dispatch(action)
    assert rc == 0, "a confirmed late landing must read as success, not a failure"
    assert len(calls) == 1, "the landed follow-up must never be dispatched a second time"
    assert len(landed_checks) == 1 and landed_checks[0][0] == "w1"


# ═══════════════════════════════════════════════════════════════════════════
# #4533 review round 1: `test_fix_dispatch_detects_a_late_landing_and_does_
# not_redispatch` above only proves `_run_fix_dispatch` obeys whatever
# `fix_already_landed` callback it's given — it never shows the REAL check
# (`coord.drive._live_fix_already_landed`, the default) can actually return
# `True` for the shape the incident was about: the POST reached the agent
# and the agent started the assignment, but the RESPONSE timed out on this
# client before `record_dispatched` ever wrote anything to the board. A
# board-only check structurally cannot see that — these drive the real
# check (never a stub) against a fake target-agent `/status` payload.
# ═══════════════════════════════════════════════════════════════════════════


def test_live_fix_already_landed_sees_an_agent_side_landing_the_board_missed(
    monkeypatch,
):
    from coord.drive import _live_fix_already_landed
    from coord.network import StatusResult

    # The original work assignment is on the board, but NO new work-type
    # assignment for it is — the exact shape of "the POST's response timed
    # out before record_dispatched ran", i.e. never written to the board.
    original = Assignment(
        machine_name="precision", repo_name=REPO, issue_number=ISSUE,
        issue_title="x", assignment_id="w1", branch="issue-1392-x",
        status="done", type="work",
    )
    fake_board = Board(active=[], completed=[original])
    monkeypatch.setattr("coord.board_service.read_board", lambda: fake_board)

    cfg = make_config()  # machines=[Machine(name="precision", host="precision", ...)]
    fetched_machines: list[str] = []

    def fake_status_fetcher(machine, **kw):
        fetched_machines.append(machine.name)
        return StatusResult(
            data={
                "active": [
                    {
                        "id": "new-fix-assignment",
                        "created_at": 1000.0,
                        "spec": {
                            "repo_name": REPO,
                            "issue_number": ISSUE,
                            "target_branch": "issue-1392-x",
                        },
                    }
                ],
                "completed": [],
            }
        )

    landed = _live_fix_already_landed(
        "w1", 500.0, cfg, status_fetcher=fake_status_fetcher,
    )
    assert landed is True
    assert fetched_machines == ["precision"]


def test_live_fix_already_landed_agent_check_is_false_when_nothing_matches(
    monkeypatch,
):
    """Same board shape as above, but the agent's `/status` shows nothing
    for this repo/issue/branch created after `since` — the real check must
    stay `False` (never assume a landing that isn't there) so the retry
    loop still retries."""
    from coord.drive import _live_fix_already_landed
    from coord.network import StatusResult

    original = Assignment(
        machine_name="precision", repo_name=REPO, issue_number=ISSUE,
        issue_title="x", assignment_id="w1", branch="issue-1392-x",
        status="done", type="work",
    )
    fake_board = Board(active=[], completed=[original])
    monkeypatch.setattr("coord.board_service.read_board", lambda: fake_board)

    cfg = make_config()

    def fake_status_fetcher(machine, **kw):
        return StatusResult(data={"active": [], "completed": []})

    landed = _live_fix_already_landed(
        "w1", 500.0, cfg, status_fetcher=fake_status_fetcher,
    )
    assert landed is False


def test_fix_dispatch_end_to_end_detects_an_agent_side_late_landing(
    driver_factory, monkeypatch,
):
    """`_run_fix_dispatch` wired to the REAL default `fix_already_landed`
    (never overridden with a test double) against a board that never got
    the new assignment written to it, but a target agent `/status` that
    did — the exact claude-coordinator#4511 incident shape. Must stop
    retrying and report success without a second dispatch."""
    from coord.network import StatusResult

    driver = driver_factory([board(status="merged")])
    # driver.config is `make_config()` via driver_factory's default —
    # machines=[Machine(name="precision", host="precision", repos=[REPO])],
    # matching board()'s default machine_name="precision" below.
    original = Assignment(
        machine_name="precision", repo_name=REPO, issue_number=ISSUE,
        issue_title="x", assignment_id="w1", branch="issue-1392-x",
        status="done", type="work",
    )
    monkeypatch.setattr(
        "coord.board_service.read_board",
        lambda: Board(active=[], completed=[original]),
    )
    monkeypatch.setattr(
        "coord.network.fetch_status",
        lambda machine, **kw: StatusResult(
            data={
                "active": [
                    {
                        "id": "new-fix-assignment",
                        # Must be >= `since` (a real `time.time()` captured
                        # right before this runs) — not a small fixture
                        # constant, unlike the direct-unit-test `since`
                        # above.
                        "created_at": time.time() + 5.0,
                        "spec": {
                            "repo_name": REPO,
                            "issue_number": ISSUE,
                            "target_branch": "issue-1392-x",
                        },
                    }
                ],
                "completed": [],
            }
        ),
    )
    calls: list[list[str]] = []

    def always_times_out(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 1, "", "error: dispatch failed: httpx.ReadTimeout: timed out",
        )

    monkeypatch.setattr("coord.drive.subprocess.run", always_times_out)
    action = Action(
        kind=RUN, command=("fix", "w1"), error_message="coord fix w1 failed to dispatch.",
    )
    rc = driver._run_fix_dispatch(action)
    assert rc == 0, "a confirmed agent-side landing must read as success"
    assert len(calls) == 1, "the landed follow-up must never be dispatched a second time"


def test_fix_dispatch_gives_up_after_the_retry_budget_and_tags_the_marker(
    driver_factory, monkeypatch,
):
    """Exhausting the bounded retry budget against a genuinely-dead daemon
    still surfaces as a failure (never an unbounded retry) — and tags
    `_transient_dispatch_retry_exhausted` so `_loop`'s failure-handling code
    can mark the eventual `DriveError` with
    `TRANSIENT_DISPATCH_RETRY_EXHAUSTED_MARKER` for #4533's "keep the slot"
    drive-queue behaviour."""
    from coord.drive import _TRANSIENT_DISPATCH_MAX_ATTEMPTS

    driver = driver_factory([board(status="merged")])
    driver.fix_already_landed = lambda *a, **k: False
    calls: list[list[str]] = []

    def always_times_out(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 1, "", "error: dispatch failed: httpx.ReadTimeout: timed out",
        )

    monkeypatch.setattr("coord.drive.subprocess.run", always_times_out)
    action = Action(
        kind=RUN, command=("fix", "w1"), error_message="coord fix w1 failed to dispatch.",
    )
    rc = driver._run_fix_dispatch(action)
    assert rc == 1
    assert len(calls) == _TRANSIENT_DISPATCH_MAX_ATTEMPTS  # bounded, not infinite
    assert driver._transient_dispatch_retry_exhausted is True


def test_fix_dispatch_does_not_retry_a_deterministic_refusal(
    driver_factory, monkeypatch,
):
    """A definite refusal (EXIT_DISPATCH_REFUSED — a 4xx, or a guard saying
    no) still exits at once: nothing about retrying it could change the
    outcome, and it is not one of the ambiguous transient shapes anyway."""
    driver = driver_factory([board(status="merged")])
    calls: list[list[str]] = []

    def refused_run(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv, EXIT_DISPATCH_REFUSED, "", "dispatch failed: no acceptance slice yet",
        )

    monkeypatch.setattr("coord.drive.subprocess.run", refused_run)
    action = Action(kind=RUN, command=("fix", "w1"))
    rc = driver._run_fix_dispatch(action)
    assert rc == EXIT_DISPATCH_REFUSED
    assert len(calls) == 1
    assert driver._transient_dispatch_retry_exhausted is False


def test_fix_dispatch_does_not_retry_an_ordinary_non_transient_failure(
    driver_factory, monkeypatch,
):
    """A plain failure (a bad briefing, a stack trace) carries none of the
    transient markers, so it is never retried — same posture as `_spawn`'s
    own connection-refused check, and critical for a non-idempotent RUN
    action: retrying a genuine failure risks a double dispatch for no
    reason."""
    driver = driver_factory([board(status="merged")])
    calls: list[list[str]] = []

    def failing_run(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 1, "", "ValueError: boom")

    monkeypatch.setattr("coord.drive.subprocess.run", failing_run)
    action = Action(kind=RUN, command=("fix", "w1"))
    rc = driver._run_fix_dispatch(action)
    assert rc == 1
    assert len(calls) == 1
    assert driver._transient_dispatch_retry_exhausted is False


def test_looks_like_transient_dispatch_failure_matches_known_signatures():
    from coord.drive import _looks_like_transient_dispatch_failure as looks

    assert looks("httpx.ReadTimeout: timed out")
    assert looks("Server error '503 Service Unavailable' for url '...'")
    assert looks("ConnectionResetError: [Errno 104] Connection reset by peer")
    assert not looks("ValueError: no such machine 'elitebook'")
    assert not looks("")
    # The #2618 clean-refusal shape is a DIFFERENT, unambiguous case — never
    # routed through the board-check retry this function gates.
    assert not looks("httpx.ConnectError: [Errno 111] Connection refused")
    # Review round 1 (#4533): the bare substring "timeout" used to match
    # any message that merely mentions the word, with no "timed out"
    # phrase or httpx timeout class name present — tightened away.
    assert not looks("ValueError: briefing validation timeout threshold misconfigured")
    assert looks("httpx.WriteTimeout")
    assert looks("httpx.PoolTimeout")


# ═══════════════════════════════════════════════════════════════════════════
# #1844: a permanent pre-dispatch refusal is NOT a generic RUN-action
# failure. `coord assign`/`coord approve-plan`/`coord fix` exit
# EXIT_DISPATCH_REFUSED (not the generic 1) when `enforce_oracle_readiness`/
# `enforce_epic_dispatch_guard` refuse deterministically; `_loop`'s RUN
# handling must re-raise with THAT exit code, carrying the child's own
# captured output (the guard's remedy, verbatim) rather than a synthesised
# "coord ... exited 5" — that captured text is what `_drive_exit_summary`
# folds into the `drive_exited` audit row, which is the only thing
# `coord/drive_queue.py`'s tick can read once this process is gone.
# ═══════════════════════════════════════════════════════════════════════════


def test_a_dispatch_refusal_raises_a_drive_error_with_the_distinct_exit_code(
    driver_factory, monkeypatch,
):
    driver = driver_factory([board(status="failed", failure_reason="boom")])
    refusal_text = (
        "  dispatch failed: Issue #1817 is part of oracle-opted-in milestone "
        "ms-51 (Gate A satisfied) but has no acceptance slice yet — run "
        "`coord acceptance author claude-coordinator <tracking_issue> "
        "--issue 1817` first."
    )

    def refused_run(argv, **kw):
        return subprocess.CompletedProcess(argv, EXIT_DISPATCH_REFUSED, "", refusal_text)

    monkeypatch.setattr("coord.drive.subprocess.run", refused_run)
    with pytest.raises(DriveError) as exc:
        driver.run()
    # THE two things #1844 exists for: the exit code is distinguishable from
    # a crash (EXIT_TERMINAL_FAILURE), and the message is the guard's OWN
    # text — including its remedy — not a generic "exited 5".
    assert exc.value.exit_code == EXIT_DISPATCH_REFUSED
    assert exc.value.exit_code != EXIT_TERMINAL_FAILURE
    assert "acceptance author" in str(exc.value)
    assert refusal_text.strip() in str(exc.value)


def test_a_dispatch_refusal_leads_with_the_cause_not_the_banner(
    driver_factory, monkeypatch,
):
    """#4004 (quadraui#2361, 2026-11-14): `coord assign`'s subprocess
    prints its own dispatch banner to stdout FIRST and the real cause
    ("  dispatch failed: ...") to stderr LAST. `Driver._spawn` concatenates
    `stdout + stderr` in that order, so the raw captured output reads
    banner-first — `coord drive-queue list`/the TUI render `last_reason` as
    a single line/short prefix, which showed only the banner in the
    incident, no error anywhere visible. The `DriveError` message must
    LEAD with the "dispatch failed:" line instead."""
    driver = driver_factory([board(status="failed", failure_reason="boom")])
    banner = "precision → quadraui #2361: Python asyncio runner: fix the thing"
    dispatch_failed_line = (
        "  dispatch failed: machine 'precision' failed a live "
        "health/credential probe — not routable (#3371/#3376): "
        "re-authenticate (`claude` or `claude setup-token`) on that host, "
        "or approve/assign this to a different machine. "
        "[credential-probe-refusal #4004]"
    )

    def refused_run(argv, **kw):
        return subprocess.CompletedProcess(
            argv, EXIT_DISPATCH_REFUSED, banner + "\n", dispatch_failed_line
        )

    monkeypatch.setattr("coord.drive.subprocess.run", refused_run)
    with pytest.raises(DriveError) as exc:
        driver.run()
    message = str(exc.value)
    assert message.strip().startswith("dispatch failed:")
    assert "machine 'precision'" in message
    # Nothing is discarded — the banner is still present, just no longer
    # leading.
    assert banner in message


def test_a_dispatch_refusals_reason_reaches_the_drive_exited_audit_row(
    driver_factory, monkeypatch, coord_db,
):
    """End-to-end through `Driver.run()`'s audit boundary (#1499): the
    `drive_exited` row's `details.exit_code` must be EXIT_DISPATCH_REFUSED —
    the ONE fact `coord/commands/drive_queue.py`'s `_fetch_exit_reasons`
    reads to tell a refusal apart from a genuine death — and its `summary`
    must carry the refusal's own text.
    """
    driver = driver_factory([board(status="failed", failure_reason="boom")])
    refusal_text = "refusing: no acceptance slice yet — run `coord acceptance author ...`"

    def refused_run(argv, **kw):
        return subprocess.CompletedProcess(argv, EXIT_DISPATCH_REFUSED, "", refusal_text)

    monkeypatch.setattr("coord.drive.subprocess.run", refused_run)
    with pytest.raises(DriveError):
        driver.run()

    rows = _drive_audit_rows(coord_db)
    assert [r["event_type"] for r in rows] == ["drive_started", "drive_exited"]
    details = json.loads(rows[1]["details_json"])
    assert details["exit_code"] == EXIT_DISPATCH_REFUSED
    assert refusal_text in rows[1]["summary"]


# ═══════════════════════════════════════════════════════════════════════════
# #2274: a non-refusal RUN-action failure (`coord assign` dying for a reason
# that is NOT the deterministic EXIT_DISPATCH_REFUSED — an API blip, a bad
# briefing file, a stack trace) used to discard the child's own captured
# stdout+stderr entirely, raising a bare "coord assign ... exited 1". That
# string — with zero diagnostic content — is what `drive_queue.last_reason`
# and `drive_escalations.reason` are stuck showing forever once the tmux
# session is gone (quadraui#508, coord-portal#83: ~20 minutes spent
# diagnosing a parked entry, ending only by re-running the command by hand).
# ═══════════════════════════════════════════════════════════════════════════


def test_a_non_refusal_run_failure_carries_the_childs_captured_output(
    driver_factory, monkeypatch,
):
    driver = driver_factory([board(status="failed", failure_reason="boom")])
    failure_text = "Traceback (most recent call last):\nValueError: no such machine 'elitebook'"

    def failing_run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", failure_text)

    monkeypatch.setattr("coord.drive.subprocess.run", failing_run)
    with pytest.raises(DriveError) as exc:
        driver.run()
    assert exc.value.exit_code == EXIT_TERMINAL_FAILURE
    # The action's own header (static, chosen when the Action was built) is
    # still there, but the child's own diagnostic text is now attached too —
    # the whole point.
    message = str(exc.value)
    assert message != failure_text  # a header still leads
    assert failure_text in message


def test_a_non_refusal_failures_exit_code_survives_a_dispatch_failed_hoist(
    driver_factory, monkeypatch,
):
    """#4004 review round 1: `_lead_with_dispatch_failure` hoists the FIRST
    "dispatch failed:" line to the front whenever the captured output
    contains one — including a non-refusal exit whose cause happens to be
    a `dispatch failed:` line printed for some OTHER reason than
    `EXIT_DISPATCH_REFUSED` (e.g. a flaky subprocess that both printed that
    text and exited non-deterministically). Before this fix, hoisting
    discarded `base_msg` (`action.error_message` or the `coord ... exited
    {rc}` fallback) entirely on that path — the exit-code context an
    operator needs to tell THIS failure apart from any other non-zero
    exit vanished the moment a `dispatch failed:` line was also present."""
    rc = 7
    driver = driver_factory([board(status="failed", failure_reason="boom")])
    failure_text = "some preamble\n  dispatch failed: something broke on the agent side"

    def failing_run(argv, **kw):
        return subprocess.CompletedProcess(argv, rc, "", failure_text)

    monkeypatch.setattr("coord.drive.subprocess.run", failing_run)
    with pytest.raises(DriveError) as exc:
        driver.run()
    message = str(exc.value)
    # The hoisted cause leads...
    assert message.strip().startswith("dispatch failed:")
    # ...but the action's own `base_msg` (here `action.error_message`,
    # which for this board state is "coord retry failed for w1") is NOT
    # silently dropped just because a `dispatch failed:` line was also
    # present in the captured output.
    assert "coord retry failed for w1" in message
    # Nothing discarded — the full captured output still follows.
    assert failure_text in message
    assert rc not in (0, EXIT_DISPATCH_REFUSED)  # a genuinely distinct exit


def test_a_non_refusal_run_failures_output_reaches_the_drive_exited_audit_row(
    driver_factory, monkeypatch, coord_db,
):
    """Same end-to-end path as the dispatch-refusal audit test above: the
    captured output must survive into the `drive_exited` row's `summary` —
    the ONE thing `coord/drive_queue.py`'s `_fetch_exit_reasons` can read
    once the tmux session and its scrollback are gone."""
    driver = driver_factory([board(status="failed", failure_reason="boom")])
    failure_text = "assign: dispatch to elitebook failed: connection refused"

    def failing_run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", failure_text)

    monkeypatch.setattr("coord.drive.subprocess.run", failing_run)
    with pytest.raises(DriveError):
        driver.run()

    rows = _drive_audit_rows(coord_db)
    assert [r["event_type"] for r in rows] == ["drive_started", "drive_exited"]
    assert failure_text in rows[1]["summary"]


def test_a_non_refusal_run_failures_output_is_bounded(driver_factory, monkeypatch):
    """#2274 asks for "a bounded tail ... a few KB is plenty" — this sits in
    a DB column the tick reads on every poll, not a log file. A runaway
    stderr (a giant repeated traceback, a misbehaving child dumping a whole
    file) must not blow that column up without limit."""
    from coord.drive import _CAPTURED_OUTPUT_LIMIT

    driver = driver_factory([board(status="failed", failure_reason="boom")])
    huge = "E" * (_CAPTURED_OUTPUT_LIMIT * 5) + "TAIL_MARKER_END"

    def failing_run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", huge)

    monkeypatch.setattr("coord.drive.subprocess.run", failing_run)
    with pytest.raises(DriveError) as exc:
        driver.run()
    message = str(exc.value)
    # The tail (where the actionable line lives) survives...
    assert "TAIL_MARKER_END" in message
    # ...but the captured blob itself is nowhere near the full 5x size.
    assert len(message) < _CAPTURED_OUTPUT_LIMIT * 2


# ═══════════════════════════════════════════════════════════════════════════
# A `coord review <work_aid>` retry that fails because the leg is ALREADY
# reviewed — the refusal shapes `dispatch_review` prints when a terminal
# verdict is already recorded, a scoped re-review already covers it, or the
# current head already has an approving review — must not kill the drive.
# The auto-loop (or an earlier poll of this same drive) has already won the
# dispatch race and resolved the real verdict; the next poll's fresh board
# read picks it up.
# ═══════════════════════════════════════════════════════════════════════════


def test_an_already_reviewed_refusal_does_not_kill_the_drive(
    driver_factory, monkeypatch, capsys,
):
    """A review attributed to this work row reads `failed` (a transient
    worker death), so `_decide_review` retries via `coord review w1` — but
    by the time that retry runs, the auto-loop has already dispatched and
    approved a review for this same leg. The retry's own `coord review`
    subprocess is the LOSER of that race and is refused with the "already
    has a recorded review verdict" text. A generic non-zero exit here would
    be a failure: `on_error` defaults to "die", so the drive would raise
    `DriveError` and exit — parking a green, approved row unmerged. Instead
    it warns and lets the next poll's fresh read resolve the real (approved)
    verdict, continuing on to merge.
    """
    stuck = board(status="done", test_state="passed")
    stuck["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "failed",
            "review_of_assignment_id": "w1",
            "review_verdict": "",
            "failure_reason": "529 Overloaded",
        }
    )
    # The poll AFTER the refused retry: the real review (dispatched and
    # approved by the auto-loop while this drive's retry was in flight) has
    # landed, and the work merged.
    recovered = board(status="merged", test_state="passed")

    driver = driver_factory(
        [stuck, stuck, recovered],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_work_retries=3, deadline_mins=5.0,
        ),
    )

    def fake_run(argv, **kw):
        if "review" in argv and "w1" in argv:
            return subprocess.CompletedProcess(
                argv, 1, "",
                "error: no review dispatched for w1 — assignment w1 already "
                "has a recorded review verdict 'approve' — refusing a "
                "second review (#3670)",
            )
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    monkeypatch.setattr("coord.drive.subprocess.run", fake_run)

    # The whole point: no DriveError, a clean EXIT_OK once the real verdict
    # surfaces — never the EXIT_TERMINAL_FAILURE a generic failure would
    # otherwise have produced.
    assert driver.run() == EXIT_OK
    err = capsys.readouterr().err
    assert "already reviewed" in err


def test_review_refusal_detector_matches_the_known_already_reviewed_shapes():
    from coord.drive import _review_refusal_is_already_resolved as resolved

    assert resolved(
        "assignment w1 already has a recorded review verdict 'approve' — "
        "refusing a second review (#3670)"
    )
    assert resolved(
        "assignment w1 already has a recorded review verdict in the "
        "database — refusing a second review (#3670, stale board snapshot)"
    )
    assert resolved(
        "assignment w1 is already covered by scoped review r2 (done) — "
        "refusing a second review"
    )
    assert resolved(
        "repo#1's current head deadbeef already has an approving review in "
        "its work chain — refusing a new review (#4002: an approve on the "
        "current head is final)"
    )
    # A genuine failure must NOT be swallowed — only the specific
    # already-resolved shapes above are.
    assert not resolved("no capable machine advertises this repo")
    assert not resolved("worktree conflict: belongs to assignment 9ab8235fb607")
    assert not resolved("")


def test_an_approve_recorded_under_a_different_review_lets_the_drive_merge(
    driver_factory, monkeypatch, capsys,
):
    """#4257: the ATTRIBUTED review row (`r1`, the latest-dispatched review
    on `w1` per `drive_state._latest`'s ``dispatched_at`` ordering) is
    `failed` — it lost a dispatch race, e.g. a worktree conflict, exactly
    like the incident's `9ab8235fb607`. Unlike the simpler warn-and-wait
    case above, the board here NEVER produces a later `status="merged"`
    snapshot — the point is that waiting for a fresher board read cannot
    work: a LATER-dispatched loser always outranks an EARLIER-dispatched
    winner under that same `dispatched_at` ordering, so every future poll
    would keep re-selecting `r1`. The work row's own `review_state="done"`
    is the only durable signal that some OTHER review already resolved
    this leg, so `_decide_review` must read the real verdict straight from
    the DB (mocked here) and resolve to it directly — proceeding to
    dispatch `coord merge` in the very same poll, not through another
    board read.
    """
    stuck = board(status="done", test_state="passed", review_state="done")
    stuck["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "failed",
            "review_of_assignment_id": "w1",
            "review_verdict": "",
            "failure_reason": (
                "the conflicting worktree .../r2 belongs to assignment r2 "
                "(#3912 refuse)"
            ),
        }
    )

    monkeypatch.setattr(
        "coord.state.load_assignment_review_verdict",
        lambda aid: ("done", "approve") if aid == "w1" else (None, None),
    )

    driver = driver_factory(
        [stuck],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_work_retries=3,
            deadline_mins=0.5 / 60.0,
        ),
    )

    # Bounded by the deadline, not by the board ever reporting "merged" —
    # the whole point is that it never does in this test.
    assert driver.run() == EXIT_DEADLINE
    assert driver.recorded, "expected at least one dispatched coord command"
    assert any("merge" in cmd for cmd in driver.recorded)
    assert not any(cmd and cmd[0] == "review" for cmd in driver.recorded)


def test_a_request_changes_recorded_under_a_different_review_dispatches_fix(
    driver_factory, monkeypatch, capsys,
):
    """Same race as the approve test above, but the review that actually
    won recorded request-changes, not approve. `_decide_review` must
    re-enter with the REAL review row (`r2`, found via
    `coord.review.recorded_review_for_work`) — not the attributed loser
    `r1` — so the fix dispatch below targets the review whose findings
    actually exist.
    """
    from coord.models import Assignment, Board

    stuck = board(status="done", test_state="passed", review_state="done")
    stuck["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "failed",
            "review_of_assignment_id": "w1",
            "review_verdict": "",
            "failure_reason": (
                "the conflicting worktree .../r2 belongs to assignment r2 "
                "(#3912 refuse)"
            ),
        }
    )

    monkeypatch.setattr(
        "coord.state.load_assignment_review_verdict",
        lambda aid: ("done", "request-changes") if aid == "w1" else (None, None),
    )
    real_review = Assignment(
        machine_name="precision", repo_name=REPO, issue_number=ISSUE,
        issue_title="x", assignment_id="r2", type="review", status="done",
        review_of_assignment_id="w1", review_verdict="request-changes",
    )
    monkeypatch.setattr(
        "coord.state.build_board", lambda: Board(completed=[real_review])
    )

    driver = driver_factory(
        [stuck],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_work_retries=3,
            deadline_mins=0.5 / 60.0,
        ),
    )

    assert driver.run() == EXIT_DEADLINE
    assert driver.recorded, "expected at least one dispatched coord command"
    assert any("fix" in cmd and "r2" in cmd for cmd in driver.recorded)


def test_auto_loop_review_in_flight_then_approved_drive_merges_without_a_second_dispatch(
    driver_factory, monkeypatch, capsys,
):
    """Issue #4257 acceptance #1, from the drive's observable side: while
    the auto-loop's own review (`auto-loop-r1`) is still RUNNING for this
    work leg, `coord drive` must not dispatch a second one of its own — the
    docstring on `_decide_review` is explicit that coord (the auto-loop)
    dispatches reviews itself once the Test verdict lands, and the drive
    only observes. It reaches its review step on every poll, waits while
    the review is in flight, and once that SAME review's real verdict
    (approve) lands, proceeds straight to merge. Across the whole run the
    drive itself issues zero `coord review` commands — the auto-loop's one
    dispatch is the only review ever created.
    """
    in_flight = board(status="done", test_state="passed")
    in_flight["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "auto-loop-r1",
            "dispatched_at": 2.0,
            "status": "running",
            "review_of_assignment_id": "w1",
            "review_verdict": "",
        }
    )
    approved = board(status="done", test_state="passed")
    approved["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "auto-loop-r1",
            "dispatched_at": 2.0,
            "status": "done",
            "review_of_assignment_id": "w1",
            "review_verdict": "approve",
        }
    )

    driver = driver_factory(
        [in_flight, in_flight, approved],
        opts=DriveOptions(
            machine="precision", poll=1.0, deadline_mins=2.5 / 60.0,
        ),
    )

    assert driver.run() == EXIT_DEADLINE
    # The drive never dispatches a review of its own — the one review on
    # the board throughout is entirely the auto-loop's.
    assert not any(cmd and "review" in cmd for cmd in driver.recorded)
    # Once the real verdict lands (poll 3), it proceeds to merge.
    assert any("merge" in cmd for cmd in driver.recorded)


def test_a_warn_on_error_action_keeps_looping(driver_factory, monkeypatch, capsys):
    """A failing `coord merge` is "try again next poll", not an abort."""
    payload = board(status="done", test_state="passed")
    payload["assignments"].append(
        {
            "repo_name": REPO,
            "issue_number": ISSUE,
            "type": "review",
            "assignment_id": "r1",
            "dispatched_at": 2.0,
            "status": "done",
            "review_of_assignment_id": "w1",
            "review_verdict": "approve",
        }
    )
    driver = driver_factory(
        [payload],
        opts=DriveOptions(
            machine="precision", poll=1.0, max_merge_attempts=2, deadline_mins=1.0
        ),
    )
    monkeypatch.setattr(
        "coord.drive.subprocess.run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "queue empty"),
    )
    assert driver.run() == EXIT_TERMINAL_FAILURE
    assert "returned non-zero" in capsys.readouterr().err


def test_notify_is_off_by_default(driver_factory, monkeypatch):
    """Two drivers racing to dispatch is #476/#477 — --notify is opt-in."""
    driver = driver_factory([board(status="merged")])
    called: list[str] = []
    monkeypatch.setattr(driver, "run_coord", lambda *a, **k: called.append("x") or 0)
    driver.run_notify()
    assert called == []


def test_notify_nudges_coord_notify_under_the_shared_lock(driver_factory, tmp_path):
    # #2170-class isolation: `run_notify()` takes a REAL flock on
    # `notify_lock_path()` — i.e. `Path.home()/".coord"/"notify.lock"`,
    # resolved at call time. `driver_factory` redirects $HOME to `tmp_path`
    # fixture-wide (see its definition) precisely so this doesn't contend
    # with whatever else on the host legitimately holds that lock (a live
    # `coord notify` / `run_drain` on a daemon host, or simply another
    # pytest worker running the sibling drain tests) and burn the full
    # 5-minute `timeout=300` before failing with an empty `seen`. This
    # assertion just confirms the redirection actually took.
    driver = driver_factory(
        [board(status="merged")], opts=DriveOptions(machine="precision", notify=True)
    )
    seen: list[tuple] = []
    driver.run_coord = lambda args, **kw: seen.append(args) or 0  # type: ignore[assignment]
    driver.run_notify()
    assert seen == [("notify",)]
    # The lock really was taken under the redirected $HOME, not the host's.
    assert (tmp_path / ".coord" / "notify.lock").exists()


def test_stalled_stage_gets_re_nudged_on_every_stall_window(driver_factory, capsys):
    """#1593: a stage stuck at the same fingerprint (the worker is still
    running) must be nudged repeatedly, not just once. The old one-shot latch
    (``nudged = False``/``True``, cleared only on a fingerprint change) fired
    a single nudge near the start of the stall and then went silent for the
    rest of it — `coord notify` correctly finds nothing to settle while the
    worker is mid-run, and nothing else ever re-checks. Observed live as
    30-40 minute dead-air gaps at every stage boundary."""
    driver = driver_factory(
        [board(status="running")],
        opts=DriveOptions(
            machine="precision",
            poll=1.0,
            stall_mins=1.0 / 60.0,  # 1 "second" in the fake clock's units
            deadline_mins=8.0 / 60.0,  # 8 units — spans several stall windows
            notify=True,
        ),
        # #2649: isolate the flat-`--stall` mechanism under test from the
        # new built-in per-type `work` override — see
        # `make_config_no_stall_overrides`'s docstring.
        config=make_config_no_stall_overrides(),
    )
    notify_calls: list[tuple] = []
    driver.run_coord = lambda args, **kw: notify_calls.append(args) or 0  # type: ignore[assignment]

    assert driver.run() == EXIT_DEADLINE
    assert notify_calls.count(("notify",)) > 1, notify_calls

    err = capsys.readouterr().err
    assert err.count("no state change in") > 1, err


def test_smaller_stall_never_produces_fewer_nudges(driver_factory):
    """Regression pin for the #1593 inversion: a SMALLER ``--stall`` must
    never yield fewer nudges than a larger one over the same run. Under the
    one-shot latch, lowering ``--stall`` made things actively worse — the
    single available nudge fired earlier, while the worker was reliably still
    busy, guaranteeing no follow-up ever recorded the completion."""

    def nudge_count(stall_mins: float) -> int:
        driver = driver_factory(
            [board(status="running")],
            opts=DriveOptions(
                machine="precision",
                poll=1.0,
                stall_mins=stall_mins,
                deadline_mins=12.0 / 60.0,
                notify=True,
            ),
            # #2649: see `test_stalled_stage_gets_re_nudged_on_every_stall_window`.
            config=make_config_no_stall_overrides(),
        )
        calls: list[tuple] = []
        driver.run_coord = lambda args, **kw: calls.append(args) or 0  # type: ignore[assignment]
        driver.run()
        return calls.count(("notify",))

    small = nudge_count(1.0 / 60.0)
    large = nudge_count(5.0 / 60.0)
    assert small >= large > 0, (small, large)


def test_stale_dispatched_review_relies_on_notify_not_a_separate_repair(
    driver_factory,
):
    """``review_state="dispatched"`` with NOTHING active and no review
    assignment on the board at all (a scoped re-review's verdict landed on
    a superseded round, leaving this one wedged) is repaired by
    ``coord.review.heal_unreviewed_newest_work_legs`` — which
    ``dispatch_pending_reviews`` calls before its eligibility filter runs,
    and which ``coord notify`` routes through. The stall path must keep
    relying on the existing ``coord notify`` nudge for this shape rather
    than firing a second, separate repair command: ``coord diagnose
    --stage review --reset`` answers a different question (an existing
    review ASSIGNMENT's own stale state) and does nothing for a plain
    ``type="work"`` row with no review assignment at all — see
    ``coord.diagnose.STAGE_ASSIGNMENT_TYPES``."""
    driver = driver_factory(
        [board(status="done", test_state="passed", review_state="dispatched")],
        opts=DriveOptions(
            machine="precision",
            poll=1.0,
            stall_mins=1.0 / 60.0,
            deadline_mins=5.0 / 60.0,
            notify=True,
        ),
        # #2649: see `test_stalled_stage_gets_re_nudged_on_every_stall_window`.
        config=make_config_no_stall_overrides(),
    )
    seen: list[tuple] = []
    driver.run_coord = lambda args, **kw: seen.append(args) or 0  # type: ignore[assignment]

    assert driver.run() == EXIT_DEADLINE
    assert not any(a and a[0] == "diagnose" for a in seen), seen
    assert seen.count(("notify",)) > 1, seen


def test_fingerprint_change_clears_the_published_stall_nudge(driver_factory, monkeypatch):
    """#2648: once the board fingerprint moves on, a nudge published for the
    stage that just finished must not go on convicting the NEXT stage's own
    assignment of the same stall — the notifier's `nudged_at` is per-ISSUE,
    not per-assignment, so a record left behind would re-fire
    ``stall_nudged`` for every later leg of this same issue.

    Spies on `_publish_stall_nudge`/`_clear_stall_nudge` directly (rather
    than reading final store state) because a long enough run can
    legitimately re-nudge the NEW fingerprint too — that's a fresh, correct
    stall, not the bug — and because `_clear_stall_nudge` also fires
    harmlessly on the very first tick (the initial "" fingerprint sentinel
    "changing" to whatever the board actually says). What must hold is the
    ORDER: the publish for the stalled stage is followed, later, by a
    clear — proof the fingerprint-change branch that retracts it actually
    ran after the nudge, not just once at start-up.
    """
    import coord.drive as drive_mod  # noqa: PLC0415

    events: list[tuple] = []
    monkeypatch.setattr(
        drive_mod, "_publish_stall_nudge",
        lambda repo, issue, **kw: events.append(("publish", repo, issue)),
    )
    monkeypatch.setattr(
        drive_mod, "_clear_stall_nudge",
        lambda repo, issue: events.append(("clear", repo, issue)),
    )

    stalled = board(status="running")
    advanced = board(status="running", test_state="passed")
    driver = driver_factory(
        # Long enough stalled to publish at least one nudge, then the
        # fingerprint moves — held there for the rest of the run.
        [stalled] * 6 + [advanced] * 20,
        opts=DriveOptions(
            machine="precision",
            poll=1.0,
            stall_mins=2.0 / 60.0,   # 2 "seconds" in the fake clock's units
            deadline_mins=6.0 / 60.0,
            notify=False,
        ),
        # #2649: see `test_stalled_stage_gets_re_nudged_on_every_stall_window`.
        config=make_config_no_stall_overrides(),
    )

    assert driver.run() == EXIT_DEADLINE
    assert ("publish", REPO, ISSUE) in events, events
    first_publish = events.index(("publish", REPO, ISSUE))
    # A clear for the SAME repo#issue must appear strictly after that
    # publish — the fingerprint-change branch retracting it once the
    # pipeline actually advances past the stalled stage.
    assert ("clear", REPO, ISSUE) in events[first_publish + 1:], events


def test_stall_threshold_per_type_override_suppresses_a_false_positive(
    driver_factory, capsys,
):
    """#2649: a `work` stage configured with its own (larger) stall override
    must not be nudged before THAT threshold elapses, even though the flat
    ``--stall`` fallback alone would have fired almost immediately. Proven
    by racing the override against the deadline: the run's whole life
    (4 fake-clock units) sits entirely under the 5-unit override, so if the
    flat 1-unit default were still governing, at least one nudge would have
    fired long before the deadline — none may.
    """
    cfg = make_config()
    cfg.pipeline.stall_thresholds = {"work": 5.0}
    driver = driver_factory(
        [board(status="running", type="work")],
        opts=DriveOptions(
            machine="precision",
            poll=1.0,
            stall_mins=1.0 / 60.0,  # flat fallback: 1 fake-clock unit
            deadline_mins=4.0 / 60.0,  # 4 units — under the 5-unit override
            notify=True,
        ),
        config=cfg,
    )
    notify_calls: list[tuple] = []
    driver.run_coord = lambda args, **kw: notify_calls.append(args) or 0  # type: ignore[assignment]

    assert driver.run() == EXIT_DEADLINE
    assert notify_calls.count(("notify",)) == 0, notify_calls
    err = capsys.readouterr().err
    assert "no state change" not in err, err


def test_stall_threshold_per_type_override_still_fires_once_exceeded(
    driver_factory,
):
    """The other half of the #2649 fix: a per-type override is a LARGER
    threshold, not a disabled one — once the stage genuinely outlives it,
    the nudge still fires."""
    cfg = make_config()
    cfg.pipeline.stall_thresholds = {"work": 2.0}
    driver = driver_factory(
        [board(status="running", type="work")],
        opts=DriveOptions(
            machine="precision",
            poll=1.0,
            stall_mins=1.0 / 60.0,
            deadline_mins=6.0 / 60.0,  # comfortably past the 2-unit override
            notify=True,
        ),
        config=cfg,
    )
    notify_calls: list[tuple] = []
    driver.run_coord = lambda args, **kw: notify_calls.append(args) or 0  # type: ignore[assignment]

    assert driver.run() == EXIT_DEADLINE
    assert notify_calls.count(("notify",)) >= 1, notify_calls


def test_stall_threshold_falls_back_to_flat_stall_for_an_unlisted_type(
    driver_factory,
):
    """A type with no ``stall_thresholds`` entry (e.g. ``review``) keeps
    exactly the pre-#2649 flat-``--stall`` behaviour — the per-type table
    must never silently apply to a type nobody configured."""
    cfg = make_config()
    cfg.pipeline.stall_thresholds = {"work": 999.0}  # would never fire in this run
    driver = driver_factory(
        [board(status="running", type="review")],
        opts=DriveOptions(
            machine="precision",
            poll=1.0,
            stall_mins=1.0 / 60.0,  # flat fallback: 1 fake-clock unit
            deadline_mins=4.0 / 60.0,
            notify=True,
        ),
        config=cfg,
    )
    notify_calls: list[tuple] = []
    driver.run_coord = lambda args, **kw: notify_calls.append(args) or 0  # type: ignore[assignment]

    assert driver.run() == EXIT_DEADLINE
    assert notify_calls.count(("notify",)) >= 1, notify_calls


def test_default_stall_thresholds_cover_the_2649_evidence():
    """Pin the #2649 built-in defaults: both measured false positives
    (a `work` stage at ~26m, the Test-stage `type="smoke"` at ~22m,
    claude-coordinator#2572) must sit comfortably under the built-in
    per-type threshold, and an unlisted type (`review`, measured at ~8m in
    that same run) must fall back to the caller's own default rather than
    picking up a `work`/`smoke`-sized threshold it never earned."""
    pipeline = make_config().pipeline
    assert pipeline.stall_threshold_secs(["work"], default_secs=1200.0) > 26 * 60.0
    assert pipeline.stall_threshold_secs(["smoke"], default_secs=1200.0) > 22 * 60.0
    assert pipeline.stall_threshold_secs(["review"], default_secs=1200.0) == 1200.0


def test_the_config_path_is_threaded_onto_every_coord_subprocess(driver_factory):
    """A `coord drive --config X` run must not dispatch against a different
    config than it reads. The bash driver ran a bare `coord` and had this gap."""
    driver = driver_factory(
        [board(status="failed", failure_reason="boom")],
        opts=DriveOptions(
            machine="precision",
            poll=1.0,
            deadline_mins=0.05,
            config_path="/tmp/custom.yml",
        ),
    )
    driver.run()
    argvs = driver.recorded  # type: ignore[attr-defined]
    assert argvs, "expected at least one coord subprocess"
    for argv in argvs:
        assert argv[-2:] == ["--config", "/tmp/custom.yml"], argv


def test_no_config_flag_is_added_when_none_was_given(driver_factory):
    driver = driver_factory(
        [board(status="failed", failure_reason="boom")],
        opts=DriveOptions(machine="precision", poll=1.0, deadline_mins=0.05),
    )
    driver.run()
    for argv in driver.recorded:  # type: ignore[attr-defined]
        assert "--config" not in argv


def test_coord_argv_is_overridable_for_tests(monkeypatch):
    monkeypatch.setenv("COORD_DRIVE_COORD_BIN", "/x/coord --config /y")
    assert coord_argv() == ["/x/coord", "--config", "/y"]


def test_coord_argv_falls_back_to_the_module_when_not_on_path(monkeypatch):
    monkeypatch.delenv("COORD_DRIVE_COORD_BIN", raising=False)
    monkeypatch.setattr("coord.drive.shutil.which", lambda name: None)
    assert coord_argv()[-2:] == ["-m", "coord.cli"]


# ── #1809: the fallback must actually run, not just be shaped right ─────────
#
# The two tests above assert on coord_argv()'s RETURN VALUE only. Nothing
# ever executed the argv it returns — so `coord/cli.py` shipped with no
# `if __name__ == "__main__":` guard, meaning `python -m coord.cli <args>`
# silently imported the module (building every click.group/add_command) and
# exited 0 having run nothing and printed nothing. That import-only exit is
# exactly the path `coord_argv()` falls back to whenever `coord` isn't on
# PATH — a venv whose bin isn't exported, a systemd user unit, a
# non-interactive ssh session (#402) — so on those hosts every `coord`
# subprocess the driver or the drive queue spawned (`coord assign`, `coord
# drive --tmux`, ...) was a silent no-op that reported success. Both tests
# below run a real subprocess and assert on its OUTPUT, not just its exit
# code, because the broken path also exits 0 — a bare `returncode == 0`
# assertion would pass against the very bug this guards against.

_REPO_ROOT = Path(__file__).resolve().parent.parent
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")


def test_python_dash_m_coord_cli_prints_version_and_exits_0():
    """The direct acceptance check: ``python -m coord.cli --version`` must
    actually run ``main()``, not just import the module and exit."""
    result = subprocess.run(
        [sys.executable, "-m", "coord.cli", "--version"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert _VERSION_RE.search(result.stdout), (
        f"expected a version string on stdout, got: {result.stdout!r} "
        f"(stderr={result.stderr!r})"
    )


def test_coord_argv_fallback_argv_is_actually_executable(monkeypatch):
    """The direct regression guard: with ``coord`` scrubbed from PATH (the
    #402 scenario), the argv ``coord_argv()`` hands to every driver/queue
    subprocess call must run a real command — invoked here exactly as
    ``Driver``/``launch_drive_in_tmux``/the drive queue invoke it (argv +
    extra args, no shell)."""
    monkeypatch.delenv("COORD_DRIVE_COORD_BIN", raising=False)
    monkeypatch.setattr("coord.drive.shutil.which", lambda name: None)
    argv = coord_argv()
    assert argv[-2:] == ["-m", "coord.cli"]

    result = subprocess.run(
        [*argv, "--version"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert _VERSION_RE.search(result.stdout), (
        f"expected a version string on stdout, got: {result.stdout!r} "
        f"(stderr={result.stderr!r})"
    )


# ═══════════════════════════════════════════════════════════════════════════
# #2024: a --fix-of round whose Test stage is human-attended by policy
#
# JDonaghy/vimcode#635, 2026-08-08. The issue carries `test-mode:smoke`, the
# per-issue policy (#685) that switches the HEADLESS Test stage off:
# `dispatch_pending_smoke` skips it on every tick by design. Review dispatch is
# meanwhile held until the CURRENT work row carries a passed/skipped verdict
# (`pipeline.test_precedes_review`). A fix round is a new work row with its own
# empty `test_state`, so an unattended round cannot advance at all — twice on
# one issue, 25 minutes then 160, each cleared within minutes of an operator
# running `coord test <fix_aid> --passed` by hand.
#
# Before this, `_decide_test` returned a bare `_wait()` for it — the same
# `no state change` counter #2019 is about, against an event that never comes.
# ═══════════════════════════════════════════════════════════════════════════


def fix_round_awaiting_attended_test(**kw) -> IssueState:
    base = dict(
        work_aid="78cfb47e0b99",
        work_test_state="",
        work_review_iter=1,
        issue_test_mode="smoke",
    )
    base.update(kw)
    return done_work(**base)


def test_a_fix_round_with_no_attended_test_stage_escalates_instead_of_waiting():
    action = step(fix_round_awaiting_attended_test())
    assert action.is_exit
    assert action.exit_code == EXIT_DEAD_END
    assert "test-mode:smoke" in action.message
    assert "coord test 78cfb47e0b99 --passed" in action.message
    assert "no state change" not in action.message


def test_the_attended_test_dead_end_records_a_test_stage_escalation():
    action = step(fix_round_awaiting_attended_test())
    assert action.command[:4] == ("escalate", "record", REPO, str(ISSUE))
    assert action.command[action.command.index("--stage") + 1] == "test"
    assert action.command[action.command.index("--assignment") + 1] == "78cfb47e0b99"


def test_an_unlabelled_issue_still_waits_for_coord_to_dispatch_the_stage():
    """The regression bar for #1426's wait: with no `test-mode:*` policy the
    daemon IS going to dispatch, so "no verdict yet" must stay a WAIT. This is
    the same assertion as
    `test_no_test_verdict_yet_waits_for_coord_to_dispatch_the_stage`, restated
    here because it is what stops the new shape from firing on every
    freshly-completed row on the fleet."""
    action = step(fix_round_awaiting_attended_test(issue_test_mode=""))
    assert action.kind == WAIT
    assert action.command == ()


def test_skip_test_still_records_a_verdict_under_test_mode_smoke():
    """`--skip-test` is a live Test-stage move the operator explicitly asked
    for; the dead end must not escalate past it."""
    action = step(
        fix_round_awaiting_attended_test(),
        DriveOptions(machine="precision", skip_test=True),
    )
    assert action.command == (
        "test", "--skipped", "--reason", "coord drive --skip-test", "78cfb47e0b99",
    )


def test_an_attended_test_stage_in_flight_is_not_a_dead_end():
    """The interactive smoke this policy asks for is a real board row, so it
    shows up as `active`. The predicate's hard precondition already refuses —
    asserted here through the driver, since this is the one thing standing
    between the shape and a false positive on the policy's happy path."""
    action = step(
        fix_round_awaiting_attended_test(active_count=1, active_types=("smoke",))
    )
    assert action.kind == WAIT
