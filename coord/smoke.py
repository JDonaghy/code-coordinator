"""Smoke-test orchestration — auto-queue validation on a capable machine.

When a worker finishes, the work often needs validation hardware the worker
didn't have. Example: a GTK key-routing fix built on a no-GTK server needs a
machine with GTK to actually verify the popup works. This module:

1. Reads the worker's diff (which files changed).
2. Looks at `smoke_tests.capability_rules` — each rule maps a file-path
   prefix to a set of required machine capabilities.
3. Picks a machine that has all required capabilities, preferring one
   different from the worker.
4. Dispatches a `type="smoke"` assignment with a briefing that tells
   `claude -p` to fetch the branch, run the smoke command, and report
   pass/fail through its exit code.

Public entry points:

- `match_rules(touched_files, rules)`  — pure: returns the union of required
  capabilities for any rule whose `files` prefix matches a touched file.
- `required_capabilities(repo_requires, touched_files, rules)` (#3351) —
  pure: `match_rules`'s result UNION `repo_requires` (`Repo.requires` —
  capabilities every leg of a repo needs regardless of which files
  changed, e.g. vimcode's repo-wide nvim-conformance oracle). The single
  function both this module's own routing and `coord.dispatch.
  route_work_by_capability`'s Work-leg routing call, so the two answer
  "what does this diff need" identically.
- `partition_capability_requirements(touched_files, rules, capable_for)`
  (#3177) — pure: groups matched rules' requirements into the fewest
  capability sets a single configured machine can each satisfy, and reports
  separately any requirement no machine can EVER satisfy. `dispatch_smoke`
  uses it only to give an unroutable flat union a more accurate diagnosis
  (naming the machines that WOULD cover it split apart) — it does not yet
  drive an actual multi-leg dispatch; see the note above its definition.
- `resolve_smoke_command(repo, smoke_cfg, touched_files=None)` — pure: picks
  the Test-stage command, provenance included. A matched rule's own
  `command` (#3056) outranks the repo/fleet-wide sources — see
  `resolve_rule_command` for the multiple-matching-rules tiebreak.
- `partition_command_stages(stages, partitions)` / `resolve_stage_command(
  smoke_cfg, partition, partitions)` (#3696) — pure: when a repo declares
  `smoke_tests.command_stages`, assigns every stage to exactly one #3182
  fan-out partition (by capability superset) so each partition's leg runs
  only its own stages instead of the repo's whole command — see
  `_dispatch_smoke_fanout`.
- `rank_smoke_machines(required_caps, repo, worker_machine, board, config)` —
  every capability-matched machine, best first (#1672).
- `pick_smoke_machine(required_caps, worker_machine, board, config)` — picks
  a capable machine, preferring the worker's own (its build cache is warm —
  #1402); pass `prefer_worker=False` for the old different-machine-first
  order. Thin wrapper over `rank_smoke_machines` — the head of the ranking.
- `dispatch_smoke(completed, board, config, ...)` — the full path; called
  from reconcile when a work assignment transitions to done.
- `unverified_native_capabilities(required_caps, machine, native_execution_
  capabilities)` (#3455) — pure: which required capabilities the machine
  declares only the build/cross-compile side of, not the paired
  `coord.config.native_execution_capability` proof it runs that capability's
  suite on a genuinely native host (e.g. a WSL-hosted `windows` machine).
  Called twice: at DISPATCH time (`_walk_candidates_and_dispatch`, below) so
  the briefing tells the worker to caveat its own `SMOKE: pass` line — see
  `build_smoke_briefing`'s `native_unverified` parameter — and again at
  VERDICT-RECORDING time via `native_unverified_for_verdict`, which
  `coord.notify._record_smoke_verdict`'s PASS branches consult so the
  recorded `test_confirmation` reflects this leg's native-verification
  status regardless of whether the worker's own marker text carried the
  caveat.
- `native_unverified_for_verdict(repo, machine, smoke_cfg, touched_files)`
  (#3455) — pure: composes `required_capabilities` and
  `unverified_native_capabilities` for a leg that has already completed, so
  a caller with only the finished assignment's repo/machine/touched-files in
  hand (no live dispatch context) can ask the identical question
  `_walk_candidates_and_dispatch` asked at dispatch time. The single caller
  today is `coord.notify._record_smoke_verdict`.

#1819: the unit a Test run measures is the **(branch, base)** pair, not the
work row that asked for it. Three guards in `dispatch_smoke` follow from that
— a branch-scoped in-flight dedupe, a supersession check that skips a work row
a later row replaced on the same branch, and a refusal to stamp the transient
`running` marker over a verdict that already exists. Together they are what
stops a fix round (which reuses the branch by design, so one branch carries
two `work` rows) from putting two machines on the identical suite and then
looping forever as each re-dispatch retracts the verdict the last one landed.

Why a separate module from `coord/review.py`: smoke tests target machine
capabilities (GTK/terminal/CUDA), not session independence. The selection
algorithm is different — for reviews we want a *different* machine for
independence; for smoke we want a *capable* machine for hardware, and
"different" is only a tie-breaker.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Iterable, Sequence

if TYPE_CHECKING:
    from datetime import datetime

    from coord.merge_queue import GhOps

import httpx

from coord import github_ops
from coord.config import (
    Config,
    SmokeRule,
    SmokeStage,
    SmokeTestsConfig,
    native_execution_capability,
)
from coord.confirm_test import TEST_CONFIRMATION_CI_AND_WORKER
from coord.dispatch import AGENT_PORT, ASSIGN_POST_TIMEOUT_SECS, route_native_evidence_host
from coord.failure_evidence import FailureEvidence
# #3315 review: the shared environmental-retry-budget knob — see
# `ENVIRONMENTAL_SMOKE_RETRY_BUDGET` below for why this lives in
# `coord.failure_class` rather than as this module's own literal.
from coord.failure_class import ENVIRONMENTAL_RETRY_BUDGET
from coord.models import (
    SEALED_PATH_AUTHOR_TYPES,
    WORK_LIKE_TYPES,
    Assignment,
    Board,
    FanoutLegVerdict,
    Machine,
)
# #2170: the SAME marker/exit-code convention `scripts/coord-test-runner.sh`
# and `coord.revalidate` use for a red baseline — imported (not re-literalled)
# so the dispatched smoke agent's instructions can never drift from what the
# runner actually emits, or from what `coord.notify` parses back out of the
# agent's own transcript (see `_smoke_baseline_red_reason` there).
from coord.revalidate import BASELINE_RED_OUTPUT_MARKER, RUNNER_BASELINE_RED_EXIT
# The #3182 fan-out's on-the-board text encodings, DEFINED in a leaf module
# and re-exported here under their original spellings so every existing
# importer (`coord.notify`, `coord.diagnose`, `coord.reconcile`, the tests)
# still reads them off `coord.smoke`, with exactly one definition of each.
# See `coord/smoke_tags.py`'s docstring for why they were split out: they are
# pure `re`/`base64` string handling, and `coord.stage_projection` — a
# deliberately dependency-free leaf module — has to parse both to count Test
# rounds (#3191). Reaching them through THIS module would drag the whole
# dispatch stack (`coord.config`, `coord.dispatch`, `coord.github_ops`,
# `coord.revalidate`, `httpx`) into `coord serve`'s `/board` request path.
from coord.smoke_tags import (  # noqa: F401  (re-export; see note above)
    _FANOUT_MANIFEST_RE,
    _LEG_TAG_RE,
    _encode_fanout_manifest,
    _parse_fanout_manifest,
    smoke_leg_capabilities,
    smoke_leg_issue_title,
)

logger = logging.getLogger("coord.smoke")

# #2024: assignment ids whose `test-mode:smoke` Test-stage skip has already
# been reported this process (see `dispatch_pending_smoke`). Process-lifetime,
# not persisted — the point is one clear statement per daemon run, not an
# every-tick repeat of a refusal that is expected to hold for hours.
#
# Deliberately never pruned (e.g. when an operator clears the block with
# `coord set-test-mode <repo> <issue> auto` or records a verdict by hand):
# membership is a small, immutable assignment-id string per row that ever hit
# this skip, so the set's lifetime cost is bounded by "how many rows stalled
# on this policy while the daemon has been up" — negligible next to the board
# itself, and a daemon restart clears it for free (the next occurrence logs
# again, which is exactly when an operator wants to hear it).
_TEST_MODE_SKIP_LOGGED: set[str] = set()


SMOKE_SYSTEM_PROMPT = f"""\
You are a smoke-test runner dispatched by the coordinator. \
Your only job: pull the branch, run the smoke command, report pass/fail.

Rules:
- Do NOT edit source files. Do NOT push commits. You only validate.
- You MAY perform test-environment SETUP the smoke command needs — creating
  a venv, `pip install`-ing dev deps, writing build artifacts. None of that
  touches the branch's source; it is exactly what the smoke command itself
  does when run locally, so do it without asking.
- A repo with a quadraui sibling PATH dependency (e.g. vimcode's
  `quadraui-pin.txt`, #638/#625) needs a `quadraui` checkout next to yours —
  but `~/src/quadraui` (and any `.../quadraui` symlink you find already in
  place) is ONE mutable checkout SHARED by every concurrent assignment on
  this machine (#2804). NEVER `git checkout`/`switch`/`pull` inside it and
  NEVER repoint a shared `quadraui` symlink — another assignment may be
  relying on it at a different rev *right now*, and moving it out from
  under that assignment is exactly the scheduling-dependent phantom
  red/green #2804 exists to stop. Give yourself a PRIVATE, disposable
  checkout instead: `git -C ~/src/quadraui worktree add --detach <a path
  inside YOUR OWN worktree, e.g. ./quadraui-sibling> <the exact pinned
  rev>`, then point your build's sibling reference at that private path.
  `git worktree add` never touches `~/src/quadraui`'s own HEAD or working
  tree, so it's safe no matter what else is running concurrently — remove
  it with `git -C ~/src/quadraui worktree remove <path>` when you're done,
  but if you can't, it dies with your worktree; either way, never leave
  `~/src/quadraui` itself checked out anywhere but its own branch.
- Do NOT run `gh` commands. The coordinator owns GitHub interactions.
- You MAY run git, build commands, and test commands.
- THE VERDICT IS THE LINE YOU PRINT, NOT YOUR EXIT CODE (#2244). Print \
exactly one final line at the start of a line: `SMOKE: pass`, \
`SMOKE: fail <one-line reason>`, or `SMOKE: baseline-red <one-line reason>` \
(see step 4). An `exit 1` inside a tool call ends that tool call, not this \
session — the coordinator sees exit 0 either way, so a run whose suite failed \
and whose marker is missing is recorded as NO verdict (never a pass) and the \
Test stage has to be re-run. Exit with the matching code as well, for the \
non-headless lanes that do read it.
- NEVER END YOUR TURN WITH THE SUITE STILL RUNNING (#2272). Your smoke \
command can easily exceed the ~600s Bash ceiling; when it does, the harness \
moves it to the BACKGROUND and hands you a task id instead of an exit status. \
That is not a result — it is "no answer yet". Narrating that you kicked the \
suite off and stopping there prints no marker, so the Test stage records NO \
verdict and re-dispatches; because the ceiling is deterministic, every \
re-dispatch does exactly the same thing, which is why this loop bills \
indefinitely. Instead: POLL the backgrounded task to completion from THIS \
same session with `BashOutput`/`TaskOutput` and the task id, and read its \
REAL exit status before you report anything.
- WAIT IN LONG, BOUNDED SLEEPS BETWEEN POLLS — DO NOT BUSY-POLL (#3571). \
Checking the backgrounded task again the instant you get an answer, every \
single turn, is what makes a long build expensive: a smoke leg has been \
measured at 721 turns / $16 and 515 turns / $8 doing exactly this, because \
each check is a full turn that re-reads the whole (growing) transcript, so \
cost grows roughly with the SQUARE of how long the build takes. Before every \
poll after the first, run `sleep 300` (never more than ~540s — still safely \
under the 600s ceiling) as its own Bash call, and only check status once \
that call returns; do not check more than once per sleep. A single bounded \
`sleep 300; <status check>` call like that is fine and the cheap way to \
wait — it is well under the ceiling. What is still banned is an UNBOUNDED \
foreground wait such as `until ! pgrep ...; do sleep ...; done`: that \
command can itself run past 600s and get backgrounded, which is the exact \
silent-mute failure the previous bullet exists to prevent.
- NEVER USE `Monitor` OR ANY OTHER AWAIT-A-NOTIFICATION TOOL TO WAIT FOR A \
RESULT (#2301). Those tools work by ending your turn so the harness can wake \
the model back up once the condition they're watching fires — that only \
resumes anything in an INTERACTIVE session. This is a one-shot `claude -p` \
session: ending your turn ends the session itself, permanently, and no \
notification will ever arrive to resume it. The backgrounded suite you were \
polling is then reaped mid-run by the coordinator, and you have printed no \
verdict marker — exactly the silent failure the previous bullet exists to \
prevent, just reached by a different tool. Only `BashOutput`/`TaskOutput` \
return synchronously without ending your turn; those are the only \
correct way to poll a backgrounded task from here. If you genuinely cannot \
obtain an exit status before you run out of room, print `SMOKE: fail <the \
smoke command never returned an exit status within this session>` rather \
than ending mute: a stated verdict is recoverable, silence is not.

Where you are:
- You are in a dedicated git worktree created for this run. Every git command \
below runs THERE, in your current directory.
- Do NOT `cd` to the machine's shared base checkout (`~/src/<repo>`), and do \
NOT `git checkout` / `git switch` inside it. Leaving that checkout parked on a \
feature branch makes every later dispatch against that branch on this machine \
fail (#1694).

Steps:
1. `git fetch origin && git checkout <branch>` (the branch is in your \
briefing) — in your worktree, never in the base checkout.
2. Run the smoke command from the briefing. Capture stdout/stderr. If the \
harness backgrounds it for exceeding the 600s Bash ceiling, poll that task to \
completion and use ITS exit status below — "I started it" is not an outcome \
(#2272).
3. If it exits 0 → print `SMOKE: pass` and exit 0.
4. If it exits {RUNNER_BASELINE_RED_EXIT} AND its output contains a line \
starting with literal text `{BASELINE_RED_OUTPUT_MARKER}` (#2170) — the smoke \
command already re-ran its own failures against the merge-base in this same \
environment and found every one of them fails there too. That is a statement \
about THIS MACHINE, not the branch: do NOT report it as `SMOKE: fail`, and do \
NOT report it as `SMOKE: pass` either (that would hide a red baseline). Print \
`SMOKE: baseline-red <one-line reason>` (reuse the runner's own \
`{BASELINE_RED_OUTPUT_MARKER}` line as the reason) and exit \
{RUNNER_BASELINE_RED_EXIT} yourself, matching the smoke command's own exit \
code.
5. Otherwise (any other non-zero exit, or a failure with no \
`{BASELINE_RED_OUTPUT_MARKER}` line) → print `SMOKE: fail <short reason>` and \
exit non-zero (any code other than 0 or {RUNNER_BASELINE_RED_EXIT}).
6. If your briefing gives you a `coord test ...` command, run it as your LAST \
step with the flag matching your verdict (#2244). That writes the verdict \
straight to the board and is authoritative; the printed marker is the backup. \
A `baseline-red` verdict has no `coord test` flag — print the marker only.
"""


# ── Rule matching ───────────────────────────────────────────────────────────


def _pattern_matches(path: str, pattern: str) -> bool:
    """Does `path` hit one `rule.files` pattern?

    Two forms: a bare `*.ext` suffix wildcard (#3233 — terraform `.tf` files
    live at arbitrary depth in a repo, so no single directory prefix can
    route them the way `src/gtk/` routes GTK work) matches by file
    extension regardless of directory; anything else is the original
    path-prefix match (`src/gtk/` matches `src/gtk/foo.c`). A pattern of
    just `"*"` or empty is never treated as a suffix wildcard — `pattern[1:]`
    would be empty and match every path, which is never the intent of an
    explicit rule.
    """
    if pattern.startswith("*.") and len(pattern) > 2:
        return path.endswith(pattern[1:])
    return path.startswith(pattern)


def _rule_matches(touched_files: list[str], rule: SmokeRule) -> bool:
    """Does any touched path hit any of `rule.files`'s patterns?

    The one "does this rule apply" test, shared by `match_rules` and
    `partition_capability_requirements` so the two matchers can't silently
    drift apart (e.g. one growing a case-insensitive or glob match the other
    doesn't) — see the #3177 review note this was factored out to satisfy.
    """
    return any(_pattern_matches(path, pattern) for path in touched_files for pattern in rule.files)


def match_rules(touched_files: list[str], rules: list[SmokeRule]) -> list[str]:
    """Return the union of `requires` for any rule that any touched file hits.

    Matching is path-prefix: a rule with `files=["src/gtk/"]` matches
    `src/gtk/foo.c` but not `src/cli.py`. A rule with `files=["src/gtk"]`
    (no slash) catches both `src/gtk/foo.c` and `src/gtk_helpers.c` — use
    the trailing slash form to be strict. A pattern of the form `"*.ext"`
    (#3233) is instead a suffix wildcard matching by file extension at any
    depth — `files=["*.tf"]` matches `infra/net/main.tf` the same as a
    root-level `main.tf`, which no directory prefix could express for files
    scattered across a repo the way terraform's are.

    Returns capabilities in deterministic order (first-seen across rules).

    #3177: this union assumes a SINGLE machine will satisfy everything it
    returns — true whenever the matched rules' capabilities all live on one
    machine, false the moment they don't (GTK+Windows vs. macOS: no machine
    ever has both). See `partition_capability_requirements` for the routing
    query that doesn't make that assumption.
    """
    seen: dict[str, None] = {}
    for rule in rules:
        if not _rule_matches(touched_files, rule):
            continue
        for cap in rule.requires:
            seen.setdefault(cap, None)
    return list(seen.keys())


def required_capabilities(
    repo_requires: Iterable[str], touched_files: list[str], rules: list[SmokeRule]
) -> list[str]:
    """Every capability a diff needs: `repo_requires` (`Repo.requires`,
    #3351 — capabilities EVERY leg of this repo needs regardless of which
    files changed, e.g. vimcode's repo-wide nvim-conformance oracle) UNION
    whichever `capability_rules` a touched file matches (`match_rules`).

    This is the single function both `dispatch_smoke` (Test-stage routing,
    below) and `coord.dispatch.route_work_by_capability` (#3241, Work-leg
    routing) call to answer "what does this diff need" — so the two can
    never drift into disagreeing answers (#2096, "one question, one
    answer"), the same guarantee `_rule_matches` already gives the
    file-based half of this question.

    Deterministic order: `repo_requires` first (declaration order), then
    any additional capability a matched rule contributes that isn't already
    in `repo_requires`.
    """
    seen: dict[str, None] = {}
    for cap in repo_requires:
        seen.setdefault(cap, None)
    for cap in match_rules(touched_files, rules):
        seen.setdefault(cap, None)
    return list(seen.keys())


def unverified_native_capabilities(
    required_caps: list[str],
    machine: Machine,
    native_execution_capabilities: Iterable[str],
) -> list[str]:
    """Which of *required_caps* are declared native-execution-only
    (*native_execution_capabilities*, `SmokeTestsConfig.
    native_execution_capabilities`, #3455) but *machine* doesn't ALSO
    declare `coord.config.native_execution_capability(cap)` for.

    The bug this closes: `machine.capabilities` containing e.g. `"windows"`
    has only ever meant "some build for this succeeds here" — a WSL/Linux
    coord agent satisfies it exactly as readily as a real Windows box, so
    `#[cfg(target_os = "windows")]` tests silently compile out and a Test
    leg reports a plain `pass` for a failure that only exists on native
    hardware (quadraui#1077 / claude-coordinator#3455: `dell64` declared
    `windows`, ran in WSL, and three Test legs all read `SMOKE: pass —
    UNCONFIRMED` while `windows-latest` failed the identical SHA every
    time). Two callers thread this list onward: `build_smoke_briefing`'s
    ``native_unverified`` parameter (dispatch time — tells the worker to
    caveat its own marker) and `native_unverified_for_verdict` below
    (verdict-recording time — lets `coord.notify._record_smoke_verdict`
    downgrade `test_confirmation` to ``TEST_CONFIRMATION_NATIVE_UNVERIFIED``
    on its own, without depending on the worker's marker text at all).

    Returns the sorted subset that is unverified — empty whenever
    *required_caps* needs no native-only capability at all, which is every
    diff/repo that predates #3455 and is therefore unaffected by this
    check.
    """
    native_only = set(native_execution_capabilities)
    return sorted(
        cap for cap in required_caps
        if cap in native_only
        and native_execution_capability(cap) not in machine.capabilities
    )


def native_unverified_for_verdict(
    *,
    repo,
    machine: Machine,
    smoke_cfg: SmokeTestsConfig,
    touched_files: list[str],
) -> list[str]:
    """The #3455 native-verification gap for a leg that has already
    completed, computed from the finished assignment's own repo/machine/
    diff rather than from live dispatch context.

    This asks `unverified_native_capabilities` the identical question
    `_walk_candidates_and_dispatch` asks at dispatch time — recomputed here
    because that leg's own dispatch-time answer isn't persisted anywhere a
    later verdict-recording pass can read back; recomputing from the same
    inputs (`repo.requires`, `smoke_cfg.capability_rules` matched against
    *touched_files*, `smoke_cfg.native_execution_capabilities`) gives the
    identical answer without a schema change.

    The single caller is `coord.notify._record_smoke_verdict`, which uses a
    non-empty result to downgrade a claimed pass's `test_confirmation` to
    `TEST_CONFIRMATION_NATIVE_UNVERIFIED` regardless of whether the worker's
    own `SMOKE:` marker carried the caveat this module's briefing asks for
    — closing the gap a purely advisory, worker-cooperation-dependent fix
    would leave open.

    Returns ``[]`` whenever *touched_files* needs no native-only capability
    at all (every diff/repo predating #3455).
    """
    required_caps = required_capabilities(
        repo.requires, touched_files, smoke_cfg.capability_rules
    )
    if not required_caps:
        return []
    return unverified_native_capabilities(
        required_caps, machine, smoke_cfg.native_execution_capabilities,
    )


# ── #3673: plain-runner policy ───────────────────────────────────────────────
#
# A Test-stage leg used to be a full `claude -p` session whose only real job
# was "pull the branch, run one command, report the exit code" — 568 legs /
# $210 / 144h over one week, 40% of fleet slot time, median 24-26min, with 54
# of 95 local transcripts busy-polling a backgrounded build in a `sleep` loop
# (#3673's own measurement). None of that needed an LLM: the verdict is
# already fully determined by the command's exit code. `coord.agent`'s
# `execute_plain_runner_smoke` is the actual executor (it runs on the agent,
# where the subprocess runs); this module only decides WHETHER a given leg
# qualifies for that path, same as everything else here decides routing/
# command selection without itself touching a subprocess or a `claude -p`
# argv.


def smoke_needs_judgement(
    required_caps: list[str], native_execution_capabilities: Iterable[str],
) -> bool:
    """True when this leg's required capabilities include one needing
    genuine judgement rather than a bare exit code (#3673) — GUI and
    real-host drivers, where "the suite exited 0" and "the feature actually
    works" can diverge (a headless GTK test harness exiting clean while the
    popup never rendered, a PTY driver racing its own teardown).

    Deliberately reuses `smoke_cfg.native_execution_capabilities` (#3455) —
    the SAME list that already marks "this capability needs a genuinely
    native host, not just a bare declaration" — as the one source of truth
    for "this also needs more than an exit code" rather than inventing a
    second, parallel capability list that could silently drift from it
    (#2096, "one question, one answer"): every capability #3455 already
    distrusts a bare machine declaration for is, by the same reasoning,
    exactly the kind of GUI/real-host surface #3673 says needs a human-
    judgement (LLM) pass rather than a plain runner.

    Pure and order-independent — returns `False` (plain runner applies) for
    every repo/diff that predates #3455, i.e. every config with the default
    `native_execution_capabilities: ["windows"]` and a diff that never
    touches a `windows`-requiring rule.
    """
    return bool(set(required_caps) & set(native_execution_capabilities))


@dataclass(frozen=True)
class PlainRunnerVerdict:
    """The Test-stage verdict a plain runner derives from a subprocess exit
    code alone (#3673) — no `claude -p` session involved. See
    `coord.agent.run_plain_runner_command` for the executor.
    """

    passed: bool
    exit_code: int
    log_tail: str
    #: #4092: mirrors `coord.agent.PlainRunnerVerdict.failure_evidence` —
    #: the structured record `coord.failure_evidence.
    #: extract_failure_evidence` pulled from the full (pre-truncation) log.
    #: `None` here, same as the executor-side field defaulting to one, is
    #: never constructed by this module (see the class docstring: this is
    #: a documentation mirror of the shape the OTHER process's verdict
    #: carries, not a value this side ever produces).
    failure_evidence: FailureEvidence | None = None


# #3673 item 2: "skip re-smoke when it adds nothing" — a work leg that
# self-recorded its own passing `coord test` verdict (#2217: the worker ran
# the suite itself as its last step and wrote the verdict straight onto its
# OWN row) is already the strongest form of evidence this board has
# (`coord.notify`'s own comment on the identical mechanism). When GitHub CI
# has ALSO gone green for that exact commit, the suite has now run twice
# against the identical SHA by two independent means (the worker's own
# session, and CI) — a THIRD run (a smoke leg) adds no new information, just
# the 24-26 minute median cost #3673 measured. 169 of 568 Test legs over one
# week were exactly this: redundant re-runs of a commit already proven twice.
SKIP_REASON_COVERED_BY_CI_AND_WORKER = "skipped (covered by CI + worker run)"


def _ci_green_for_sha(
    repo_github: str | None, branch: str, head_sha: str, config: Config,
) -> bool:
    """True iff *branch*'s open PR on GitHub reports every check green AND
    its live head SHA still matches *head_sha* (#3673).

    Reuses `coord.ci_store.build_ci_store` — the SAME CiStore construction
    `coord.gate_snapshot`/`coord.serve_app` use for the merge gate's own CI
    read — rather than inventing a second GitHub-CI reader (#2096, "one
    question, one answer"), and `coord.github_ops.get_branch_sha` — the SAME
    primitive the #1479 staleness check already reads the live branch head
    through — for the SHA pin.

    Fails CLOSED (returns `False`) on anything inconclusive: no `repo_github`
    configured, no open PR for *branch*, a CI backend that isn't available,
    no checks reported yet, any check still failed/in-flight, or a live SHA
    lookup that disagrees with *head_sha* (the branch moved since the
    worker's self-record — #1479's own staleness reasoning). A live Test
    dispatch is cheap to still run; a wrongly-skipped one is not recoverable
    after the fact, so every ambiguous case dispatches rather than skips.
    """
    if not repo_github:
        return False
    from coord.ci_store import build_ci_store, failed_checks, in_flight_checks  # noqa: PLC0415
    from coord.github_ops import find_pr_for_branch, get_branch_sha  # noqa: PLC0415

    pr = find_pr_for_branch(repo_github, branch)
    if not pr or not pr.get("number"):
        return False
    store = build_ci_store(
        config.ci_store.type, host=config.ci_store.host, token_env=config.ci_store.token_env,
    )
    if not store.is_available:
        return False
    checks = store.list_checks_for_pr(repo_github, int(pr["number"]))
    if not checks or failed_checks(checks) or in_flight_checks(checks):
        return False
    current_sha = get_branch_sha(repo_github, branch)
    return current_sha is not None and current_sha == head_sha


def _gate_covered_by_ci_and_worker_run(
    completed: Assignment, config: Config,
    *, ci_green: Callable[[str | None, str, str, Config], bool] = _ci_green_for_sha,
) -> bool:
    """#3673 item 2: refuse to dispatch — and record a `skipped` verdict
    carrying `test_confirmation=TEST_CONFIRMATION_CI_AND_WORKER` instead —
    when *completed* already self-recorded a `passed` `coord test` verdict
    for the exact commit GitHub CI has ALSO gone green on.

    Narrow by design: only fires when `completed.test_state == "passed"`
    (never `failed`/`blocked`/`running` — those still need a real Test leg)
    AND `completed.test_head_sha` is set AND still matches the branch's live
    HEAD (a later push invalidates this exactly like the #1479 staleness
    check does for any other `passed` verdict — `_ci_green_for_sha` re-reads
    the live SHA itself, so a push between the worker's self-record and this
    call is caught, not assumed stale) AND CI is independently green for
    that identical commit.

    Writes `test_state="skipped"`, `test_reason=SKIP_REASON_COVERED_BY_CI_
    AND_WORKER` — never `"passed"` (that already stands); `"skipped"` is the
    TEST STAGE's own statement that no further leg was needed, which
    `coord.merge_queue.has_smoke_verdict`'s #1732 structural-skip path
    already accepts.

    #3673 review round 1: UNLIKE the #1732 structural skip, this one is a
    claim pinned to exactly one `test_head_sha` ("tested at exactly this
    commit, confirmed by CI") — it decays the moment the branch moves past
    that SHA, the same way a `passed` verdict does. Recording it as a plain
    `skipped` row with no provenance would be indistinguishable from the
    permanent structural skip on every later read (`coord.merge_queue.
    evaluate_smoke_verdict` short-circuits ANY non-`baseline_red` `skipped`
    row to `SMOKE_OK` before any staleness check runs), which would let a
    bounce/fix round's *later*, never-tested commit ride on a stale CI run
    forever. `test_confirmation=TEST_CONFIRMATION_CI_AND_WORKER` gives this
    skip its own escape valve — mirroring `baseline_red`'s — so
    `evaluate_smoke_verdict` can and does run the full #1479 base/branch
    re-check against the live branch head for it, exactly as it already does
    for `passed`.

    Returns `True` (caller must stop, nothing more to dispatch) only once the
    skip verdict has actually been PERSISTED — `False` otherwise, including
    every inconclusive case `_ci_green_for_sha` fails closed on, and the
    (should-never-happen) case where *completed* carries no `assignment_id`
    to persist against: an in-memory-only mutation here would read as
    success to this call site while leaving every OTHER reader of the board
    none the wiser, so a missing `assignment_id` is treated as "could not
    record" rather than "nothing more to do."
    """
    if completed.test_state != "passed":
        return False
    head_sha = completed.test_head_sha
    if not head_sha or not completed.branch:
        return False
    repo = config.repo(completed.repo_name)
    if repo is None:
        return False
    if not ci_green(repo.github, completed.branch, head_sha, config):
        return False

    reason = SKIP_REASON_COVERED_BY_CI_AND_WORKER
    logger.info(
        "dispatch_smoke: %s#%s — %s (head %s)",
        completed.repo_name, completed.issue_number, reason, head_sha[:12],
    )
    if not completed.assignment_id:
        logger.error(
            "dispatch_smoke: completed work assignment for %s#%s has no "
            "assignment_id — cannot persist the #3673 CI+worker skip "
            "verdict; falling through to a real Test-stage dispatch instead "
            "of claiming an unrecorded skip",
            completed.repo_name, completed.issue_number,
        )
        return False
    try:
        from coord.state import record_test_verdict  # noqa: PLC0415

        record_test_verdict(
            assignment_id=completed.assignment_id,
            test_state="skipped",
            test_reason=reason,
            test_confirmation=TEST_CONFIRMATION_CI_AND_WORKER,
        )
    except Exception:  # noqa: BLE001 — reporting must never break dispatch
        logger.exception(
            "dispatch_smoke: failed to record the #3673 CI+worker skip "
            "verdict for %s", completed.assignment_id,
        )
        return True
    completed.test_state = "skipped"
    completed.test_reason = reason
    completed.test_confirmation = TEST_CONFIRMATION_CI_AND_WORKER
    return True


# ── #3673 item 4: per-machine cargo-heavy concurrency cap ───────────────────
#
# Smoke/work legs are the "cargo-heavy" ones — they build and run a real
# suite, unlike a plan/review/chat leg that only reads. #3673 measured the
# macmini hitting load ~30 on 8 cores with four concurrent cargo-heavy
# sessions. Reuses `coord.reconcile._machine_capacity` — the SAME per-machine
# capacity resolution (`machines[].max_workers` override, else `concurrency.
# max_workers`) every other dispatch-capacity question in this codebase
# already answers through (#2096, "one question, one answer") — rather than
# inventing a second, competing concurrency knob just for smoke routing.
_CARGO_HEAVY_TYPES: frozenset[str] = frozenset(WORK_LIKE_TYPES) | {"smoke"}


def cargo_heavy_legs_in_flight(board: Board, machine_name: str) -> int:
    """How many cargo-heavy (build/test) legs are already `pending`/`running`
    on *machine_name* — the count `machine_over_cargo_heavy_cap` compares
    against that machine's capacity.
    """
    return sum(
        1 for a in board.active
        if a.machine_name == machine_name
        and a.status in ("pending", "running")
        and a.type in _CARGO_HEAVY_TYPES
    )


def machine_over_cargo_heavy_cap(machine: Machine, board: Board, config: Config) -> bool:
    """True when *machine* already carries as many cargo-heavy legs as its
    effective capacity (`coord.reconcile._machine_capacity`) allows — i.e. a
    NEW smoke leg must not be routed here this round.

    A non-positive capacity (misconfiguration) fails OPEN — returns `False`
    — rather than silently excluding every machine from Test-stage routing
    forever; `coord.reconcile`'s own capacity check already treats a
    configured capacity as the operator's intent, this is purely an
    additional routing filter on top of it.
    """
    from coord.reconcile import _machine_capacity  # noqa: PLC0415 — avoid an import cycle

    cap = _machine_capacity(machine, config)
    if cap <= 0:
        return False
    return cargo_heavy_legs_in_flight(board, machine.name) >= cap


# ── Partitioning (#3177) ─────────────────────────────────────────────────────
#
# `match_rules` above returns ONE union — every capability any matched rule
# asked for, on the assumption a single machine will end up satisfying all of
# it. That assumption breaks the moment two matched rules need capabilities no
# single machine will ever carry together (GTK+Windows vs. macOS is the
# canonical case, #3177): the union becomes unroutable even though each half,
# routed separately, is perfectly satisfiable.
#
# `partition_capability_requirements` is the fix at the ROUTING layer: it
# groups matched rules' requirements into the fewest sets that some
# configured machine can each satisfy on its own, and separately reports any
# single rule's requirement that NO machine can ever satisfy (a config error,
# not a routing puzzle). It does not, by itself, dispatch more than one Test
# leg — `dispatch_smoke` still dispatches exactly one leg, sized to the first
# partition, and only *diagnoses* the multi-partition case (see its call site)
# so the failure names the real cause ("this needs N machines together")
# instead of the misleading "no machine declares capability X" a flat union
# produces. Actually fanning out into N concurrent smoke legs — and ANDing
# their verdicts into the parent's `test_state` — is real follow-up work: the
# rest of the pipeline (`coord.claim`'s branch-scoped smoke dedupe, the
# `test`-stage leg count in `coord.stage_projection._leg_count_for_stage`, the
# single-authoritative-write model in `coord.notify._record_smoke_verdict`,
# and the Rust mirror in `tui/src/app/pipeline.rs`) all currently assume
# exactly one smoke assignment represents one Test-stage attempt. Wiring
# concurrent siblings through those without turning "3 fan-out legs" into "3
# retries" on the board is a second, larger change on top of this one.


@dataclass(frozen=True)
class SmokePartition:
    """One capability set that some single configured machine can satisfy —
    i.e. one Test-stage leg, if/when the fan-out described above ships.

    `files` (#3298) are the touched paths that actually put THIS partition on
    the board — the union of files matched by whichever `capability_rules`
    entries contributed `capabilities`' requirements — as opposed to the
    diff's full `touched_files`. Resolving the Test-stage command against
    *this* narrower set, per partition, is what lets a `SmokeRule.command`
    declared on the contributing rule win for only its own leg instead of
    every leg in the fan-out (`coord.smoke.resolve_smoke_command`). Never
    empty for a partition `partition_capability_requirements` actually
    returns — every partition is built from at least one rule that matched at
    least one touched file.
    """

    capabilities: tuple[str, ...]
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class UnroutableCapability:
    """A matched rule's `requires` that NO configured machine satisfies at
    all — a config error, never a routing puzzle: no amount of splitting
    into more legs makes an uninstalled capability appear.
    """

    capabilities: tuple[str, ...]
    rule_index: int
    rule_files: tuple[str, ...]

    def describe(self) -> str:
        caps = ", ".join(self.capabilities)
        files = ", ".join(self.rule_files)
        return (
            f"capability set [{caps}] required by "
            f"smoke_tests.capability_rules[{self.rule_index}] (files={files!r}) "
            "— no configured machine declares all of it"
        )


def partition_capability_requirements(
    touched_files: list[str],
    rules: list[SmokeRule],
    capable_for: Callable[[list[str]], bool],
) -> tuple[list[SmokePartition], list[UnroutableCapability]]:
    """Group matched rules' `requires` into the fewest capability sets each
    satisfiable by a single machine, per the module-level note above.

    *capable_for(caps)* answers "does at least one configured machine (that
    can also build/test this repo) declare every capability in `caps`?" —
    callers pass a closure over :func:`_capability_matched_machines` so this
    function stays config/board-shape agnostic and unit-testable without a
    real `Config`.

    Algorithm: distinct non-empty `requires` sets are visited in first-match
    rule-declaration order (deterministic — that order is the config
    author's own explicit list, not set/dict iteration order). A set that no
    machine can satisfy AT ALL becomes an :class:`UnroutableCapability` and
    is never merged into anything (merging never helps — no machine gaining
    a partner requirement makes an absent capability present). Every
    routable set is greedily folded into the first existing partition whose
    UNION with it is still satisfiable by some one machine; if none accepts
    it, it starts a new partition.

    This is deliberately greedy, not minimum-partition-optimal: declaration
    order is a natural, predictable tiebreak, and the artifact under test —
    coordinator.yml's own hand-written rule list — is small enough that
    greedy-vs-optimal never actually differs in practice (see the module
    docstring's GTK+Windows / macOS example, where greedy already finds the
    2-partition optimum).

    Rules with an empty `requires` AND an empty `platforms` never enter this
    — they mean "no extra capability needed", already handled by the
    existing any-capable-machine path in `dispatch_smoke`, not a partition
    of their own.

    #3581: a rule's `platforms` (e.g. `["linux", "macos"]`) produces ONE KEY
    PER PLATFORM — `frozenset(rule.requires) | {platform}` — instead of the
    single `frozenset(rule.requires)` key a plain rule produces. This is
    what makes a `tui-pty`-style rule (one `UnixPtyChild` suite, two OSes)
    land in two separate partitions rather than one union a single machine
    would need to satisfy alone: no configured machine ever declares two
    OS capabilities together, so `capable_for` naturally keeps them from
    merging back into one partition below — no extra guard needed. A rule
    with no `platforms` (the default, every rule declared before #3581)
    produces exactly the one key it always has.

    #3298: each returned :class:`SmokePartition` also carries `files` — the
    touched paths matched by whichever rule(s) contributed its capabilities
    — so a caller can resolve the Test-stage command per partition, scoped to
    only the files that put THAT partition on the board, instead of the
    diff's full `touched_files`.
    """
    # #3298 fix-round-1: `seen` used to keep only the FIRST rule matching a
    # given `requires` set and silently drop every later one with the same
    # set — so a second rule sharing a capability set (e.g. a broad `gtk`
    # rule plus a narrower `gtk` override carrying its own `command`) never
    # entered `order`/`group_rule_indices` at all, and its files never made
    # it into the partition's `files`, so `resolve_rule_command` could never
    # see them and its `command` could never win. Every rule matching a
    # given key must accumulate here, not just the first.
    seen: dict[frozenset[str], list[int]] = {}
    order: list[frozenset[str]] = []
    for i, rule in enumerate(rules):
        if not rule.requires and not rule.platforms:
            continue
        if not _rule_matches(touched_files, rule):
            continue
        # #3581: one key per platform when `platforms` is set; otherwise the
        # original single-key behaviour (`platform_values = [None]`).
        platform_values: Sequence[str | None] = rule.platforms if rule.platforms else [None]
        for platform in platform_values:
            caps = set(rule.requires)
            if platform:
                caps.add(platform)
            key = frozenset(caps)
            if key not in seen:
                seen[key] = []
                order.append(key)
            seen[key].append(i)

    groups: list[set[str]] = []
    group_rule_indices: list[list[int]] = []
    unroutable: list[UnroutableCapability] = []
    for key in order:
        rule_indices_for_key = seen[key]
        caps = set(key)
        if not capable_for(sorted(caps)):
            # `rule_files` here is diagnostic text for `describe()` — the
            # DECLARED file patterns of every rule sharing this unroutable
            # capability set (e.g. `["src/cuda/"]`), same as pre-#3298-fix
            # for a single rule, just unioned (order-preserving, deduped)
            # across every rule now accumulated under this key instead of
            # only the first.
            rule_files: list[str] = []
            for rule_index in rule_indices_for_key:
                for f in rules[rule_index].files:
                    if f not in rule_files:
                        rule_files.append(f)
            unroutable.append(UnroutableCapability(
                capabilities=tuple(sorted(caps)),
                rule_index=rule_indices_for_key[0],
                rule_files=tuple(rule_files),
            ))
            continue
        merged = False
        for i, group in enumerate(groups):
            candidate = group | caps
            if capable_for(sorted(candidate)):
                groups[i] = candidate
                group_rule_indices[i].extend(rule_indices_for_key)
                merged = True
                break
        if not merged:
            groups.append(caps)
            group_rule_indices.append(list(rule_indices_for_key))

    partitions = [
        SmokePartition(
            capabilities=tuple(sorted(group)),
            files=tuple(sorted({
                path
                for rule_index in rule_indices
                for path in touched_files
                if _rule_matches([path], rules[rule_index])
            })),
        )
        for group, rule_indices in zip(groups, group_rule_indices)
    ]
    return partitions, unroutable


def partition_command_stages(
    stages: Sequence[SmokeStage],
    partitions: Sequence[SmokePartition],
) -> dict[tuple[str, ...], list[SmokeStage]]:
    """Assign every declared `command_stages` entry to exactly one fan-out
    partition (#3696).

    Each partition's own capability tuple is checked, in `partitions`
    order, for the first one whose capabilities are a superset of the
    stage's own `requires` — so a `[gtk+windows]` partition claims a stage
    that `requires=["windows"]` before a later `[macos]` partition is even
    considered. A stage with empty `requires` is capability-agnostic and
    always matches the first partition, by the same superset rule (every
    set is a superset of the empty set) — e.g. a shared lint/build step
    that does not vary per platform.

    Falls back to `partitions[0]` for a stage no partition's capabilities
    cover, so a misconfigured `requires` (one naming a capability no
    partition has) still runs it exactly once rather than silently
    dropping it — "no gap" is guaranteed by construction, never by the
    operator getting the config right.

    Returns one list of `SmokeStage`, in declaration order, per partition
    — keyed by `partition.capabilities` (unique per partition within one
    fan-out, built by `partition_capability_requirements`). A partition
    that claims no stage at all is simply absent from the returned dict.
    """
    assignments: dict[tuple[str, ...], list[SmokeStage]] = {}
    if not partitions:
        return assignments
    for stage in stages:
        requires = set(stage.requires)
        target = partitions[0]
        for partition in partitions:
            if requires <= set(partition.capabilities):
                target = partition
                break
        assignments.setdefault(target.capabilities, []).append(stage)
    return assignments


# ── Capability-partition fan-out (#3182) ─────────────────────────────────────
#
# `partition_capability_requirements` above is the ROUTING half: the fewest
# capability sets a single machine can each satisfy. This is the DISPATCH
# half — one smoke leg per partition — plus the bookkeeping that folds
# however many legs' terminal verdicts back into ONE aggregate verdict on the
# parent work row, which is what the module note above `partition_capability_
# requirements` flagged as "a second, larger change on top of this one".
#
# The trap: #1819 built a single-authoritative-write model on the assumption
# that a branch only ever has ONE Test-stage leg in flight — a smoke worker
# is told to self-record its verdict straight onto the parent row via `coord
# test --passed|--fail <parent>` (#2217). That is exactly right with one leg
# and exactly wrong with several: two concurrent legs racing to overwrite the
# SAME shared row reproduces #1797's shape, just via legitimate parallel legs
# instead of a duplicate dispatch. So a #3182 fan-out leg is NEVER told to
# self-record onto the parent (`build_smoke_briefing(parent_assignment_id=
# None, ...)` below) — only the `SMOKE: pass/fail` marker/exit-code path
# applies, and it is reused UNCHANGED (`coord.notify._record_smoke_verdict`),
# just retargeted at the LEG'S OWN assignment_id. (That id is only known
# *after* the dispatch POST returns, unlike the parent's, which already
# exists — so it could never have been embedded in the pre-dispatch briefing
# text regardless.)
#
# Folding those per-leg verdicts back together needs a way to find "my
# siblings" starting from any one leg's own id. A new query surface for that
# — a daemon HTTP route plus a client method, on top of the thin-client
# dual-path every read in this module already juggles — is real
# infrastructure for what is otherwise a handful of rows. Instead, the
# parent's own `test_reason` (already treated as significant free text
# elsewhere here — the #2272 mute-leg tally is the precedent) carries a small
# manifest of `leg_id=capabilities` pairs, written once at dispatch and
# preserved verbatim across every later rewrite of that field. Aggregation
# then reads it back with the SAME single-row, thin-client-safe accessors
# every other verdict read in this file already uses
# (`load_assignment_test_reason`/`load_assignment_test_state`) — no new
# endpoint, no new wire shape, and it degrades exactly like every other read
# here (best-effort, never raises).
#
# A gap this deliberately leaves open: a leg whose OWN retry budget exhausts
# (#2272's mute-leg counter, unchanged, now scoped per-leg) settles at
# `blocked` and stays there — it does not get a fresh replacement leg on the
# next tick. That is not a silent loop (the #1678 shape this issue is
# explicit about avoiding): the aggregate settles at `blocked`, `coord gates`
# and the TUI show it, and `coord.diagnose.sweep_stuck_test_state_rows`
# (#2803) is what eventually clears a wedged `running` parent for a fresh
# sweep if a partition never got a machine at all — the existing, generic
# mechanism, not a fan-out-specific reinvention of it.

# `smoke_leg_issue_title` / `smoke_leg_capabilities` (the `[smoke:<caps>]`
# tag on each leg's `issue_title`) and `_encode_fanout_manifest` /
# `_parse_fanout_manifest` (the `[[smoke-fanout:...]]` manifest on the
# parent's `test_reason`) used to be DEFINED here. They now live in
# `coord/smoke_tags.py` and are re-exported by the import at the top of this
# module, so `from coord.smoke import ...` is unchanged for every caller —
# see that module's docstring for why the split exists.


def _build_fanout_running_reason(
    leg_manifest: list[tuple[str, tuple[str, ...], str | None]],
    *,
    total_partitions: int,
    prior_env_legs: int,
    retried_tags: frozenset[str] = frozenset(),
) -> str:
    """The parent's ``running`` ``test_reason`` text for a #3182 fan-out
    round: the ``[[smoke-fanout:...]]`` manifest (:func:`_encode_fanout_manifest`)
    followed by a human-readable summary of every leg *leg_manifest* names,
    plus the #3315 environmental-retry tally when one is already accruing
    and the #4301 :data:`SMOKE_TIMEOUT_RETRY_MARKER` when any capability set
    has already spent its one low-load-timeout retry at this head.

    Factored out of what used to be `_dispatch_smoke_fanout`'s own inline
    stamp so :func:`coord.state.merge_smoke_fanout_manifest`'s DB-side
    read-merge-write (#3333 review) can build this exact text from whatever
    manifest IT just merged — which, under two concurrent ticks each
    claiming a different capability partition of the same parent, is not
    necessarily the same as either call's own partial `leg_manifest`.

    *retried_tags* MUST be carried forward from whatever the row's prior
    `test_reason` already named (:func:`smoke_timeout_retried_capability_sets`)
    — this call's own write is the ONLY place that reason field gets
    rewritten between `finalize_smoke_fanout` stamping the marker and the
    retried leg's own eventual verdict, so dropping it here erases the
    one-retry budget and `finalize_smoke_fanout` can never tell a second
    low-load timeout from a first one again (#4301 review).
    """
    summary = "; ".join(
        f"[{'+'.join(sorted(caps))}]" for _, caps, _ in leg_manifest
    )
    manifest_line = _encode_fanout_manifest(leg_manifest)
    running_reason = (
        f"{manifest_line}\nTest stage running across {total_partitions} "
        f"capability-partition leg(s) (#3182): {summary}."
    )
    if prior_env_legs:
        running_reason = (
            f"{running_reason}\n{environmental_smoke_tally(prior_env_legs)} "
            f"({prior_env_legs} of {ENVIRONMENTAL_SMOKE_RETRY_BUDGET} "
            "consecutive environmental fan-out-leg death(s) so far, #3315)"
        )
    if retried_tags:
        running_reason = (
            f"{running_reason}\n{smoke_timeout_retry_marker(retried_tags)}"
        )
    return running_reason


def _find_leg_for_partition(
    board: Board, *, repo_name: str, branch: str | None, capabilities: tuple[str, ...],
    review_of_assignment_id: str | None,
    current_head_sha: str | None = None,
) -> Assignment | None:
    """The most-recently-dispatched smoke leg belonging to the work row
    *review_of_assignment_id*, on ``(repo_name, branch)``, whose capability
    tag matches *capabilities*, from either ``board.active`` or
    ``board.completed``.

    The per-partition peer of ``coord.claim.has_active_branch_followup``
    (#1819), which dedupes at whole-branch granularity — exactly right for a
    single leg, but it would starve every OTHER partition's retry the moment
    any one partition's leg is in flight. Checking ``board.completed`` too
    (not active-only) matters because a fast leg can finish before its
    sibling partition ever gets a machine — a later tick must still recognise
    the finished one as already handled rather than re-dispatching a
    duplicate for it.

    #3328: matching is scoped to ``review_of_assignment_id`` — i.e. THIS
    work row's own legs — never just ``(repo_name, branch, capabilities)``.
    A branch acquires a new work row on every review bounce / retry, and a
    match on branch alone finds the PRIOR work row's already-terminal legs,
    wrongly credits them to the new row (writing foreign leg ids into its
    fan-out manifest) and dispatches nothing of its own — leaving the new
    row's ``test_state`` stuck at ``"running"`` with zero real children, an
    unrecoverable (and, via the #2803 sweep, self-re-triggering) wedge. Every
    work row must get its own legs, one way or another.

    A COMPLETED leg with no genuine verdict (``test_state`` still ``None``/
    ``"running"`` — an #1605 environmental death cleared it for retry, same
    as the single-leg path) is deliberately NOT treated as "already handled":
    unlike a single-leg row, a fan-out leg's own row never gets a fresh
    dispatch of its own once it's in ``board.completed``, so skipping it here
    would strand that partition forever instead of retrying it.

    #4467: *current_head_sha* — the branch's live head SHA this tick, or
    ``None`` when it couldn't be resolved — scopes a match to the SAME
    commit the candidate leg actually ran against. A leg whose own
    ``test_head_sha`` (stamped at dispatch time, `_dispatch_smoke_fanout`)
    disagrees with *current_head_sha* ran against an OLDER head — the branch
    moved since (a #241 conflict-fix push) — and is never "already handled":
    skipping it here is what lets the caller dispatch a FRESH leg for this
    partition instead of folding a stale leg's stale verdict onto the new
    head (`finalize_smoke_fanout` only ever sees what THIS function hands
    back). Fails open, the same #821/#1475 convention every other #1479
    staleness check in this codebase follows: a candidate leg predating this
    anchor (``test_head_sha is None``) or an unresolvable live SHA
    (*current_head_sha* ``is None``) is still treated as "already handled",
    identical to this function's behaviour before #4467.
    """
    if not branch:
        return None
    target = tuple(sorted(capabilities))
    best: Assignment | None = None
    for a in list(board.active) + list(board.completed):
        if a.type != "smoke" or a.repo_name != repo_name or a.branch != branch:
            continue
        if a.review_of_assignment_id != review_of_assignment_id:
            continue
        if smoke_leg_capabilities(a.issue_title) != target:
            continue
        if a.status not in ("running", "pending") and a.test_state in (None, "running"):
            continue  # terminal row, no real verdict — retryable, not "handled"
        leg_head_sha = getattr(a, "test_head_sha", None)
        if (
            current_head_sha is not None
            and leg_head_sha is not None
            and leg_head_sha != current_head_sha
        ):
            continue  # #4467: ran against a since-superseded head
        if best is None or (a.dispatched_at or 0.0) >= (best.dispatched_at or 0.0):
            best = a
    return best


#: Bound (characters) on the command snippet shown in a failure-evidence
#: header. A partition's resolved Test-stage command is an arbitrary shell
#: command (commas, brackets, newlines — anything #4166 forbids echoing
#: into a fix briefing wholesale); this is a label, not the command itself.
_COMMAND_LABEL_BUDGET = 80


def _bounded_command_label(command: str) -> str:
    """Collapse *command* to one line and cap it to `_COMMAND_LABEL_BUDGET`
    characters, so a 3KB+ multi-stage CI command never lands in a header
    verbatim — only enough to say which command this partition ran.
    """
    label = " ".join(command.split())
    if len(label) > _COMMAND_LABEL_BUDGET:
        label = label[:_COMMAND_LABEL_BUDGET].rstrip() + "…"
    return label


#: How many pre-existing-failure notes one leg may contribute. A leg writes
#: at most one, so >1 means something appended repeatedly; cap it rather
#: than let a pathological log pad the briefing.
_MAX_PRE_EXISTING_NOTES = 2


def _pre_existing_notes(leg_output: str) -> list[str]:
    """Every `coord.base_failure_cache` note line in *leg_output*, capped."""
    from coord.base_failure_cache import PRE_EXISTING_NOTE_PREFIX  # noqa: PLC0415

    notes = [
        line.strip()
        for line in leg_output.splitlines()
        if line.strip().startswith(PRE_EXISTING_NOTE_PREFIX)
    ]
    return notes[:_MAX_PRE_EXISTING_NOTES]


def _leg_test_output(leg_id: str) -> str | None:
    """The leg's own stored smoke log, or `None` when it was never
    persisted or can't be read — the ONE place that reads
    `coord.state.COORD_DIR / "test_output" / f"{leg_id}.txt"`, shared by
    :func:`_write_fanout_failure_evidence` and :func:`infra_timeout_leg`
    rather than each keeping its own copy of the same read (#2096).

    #4321: this is NOT the full pre-truncation log despite earlier
    docstrings here claiming otherwise. By the time a plain-runner
    timeout's output reaches this file, it has already been truncated
    twice — once to 8000 chars by `coord.agent._tail_text` (head + spliced
    evidence block + tail), then again to the last 4000 chars by
    `coord.progress._extract_smoke_verdict_from_text`'s own
    `coord.revalidate._tail` call, which drops everything but the raw
    tail, including the spliced evidence block. :func:`infra_timeout_leg`
    treats either truncation marker in the returned text as a signal that
    it cannot trust "no failed stage found in this text" and fails closed.
    """
    from coord.state import COORD_DIR  # noqa: PLC0415

    try:
        return (COORD_DIR / "test_output" / f"{leg_id}.txt").read_text()
    except OSError:
        return None


def _write_fanout_failure_evidence(
    work_parent_id: str,
    leg_states: list[tuple[str, tuple[str, ...], str | None, str | None, str | None]],
) -> None:
    """Compose a richer fix-briefing evidence body for *work_parent_id* out
    of each FAILING leg's own stored test output, and persist it where
    `coord fix` already looks first.

    Best-effort and silent on any read/write failure — this only enriches
    what the fix worker is briefed with; it must never block or alter the
    verdict :func:`finalize_smoke_fanout` is folding.
    """
    from coord.confirm_test import write_test_output_file  # noqa: PLC0415
    from coord.failure_evidence import (  # noqa: PLC0415
        extract_failure_evidence,
        extract_rendered_evidence_block,
        format_evidence_block,
    )

    sections: list[str] = []
    for leg_id, caps, state, reason, command in leg_states:
        if state != "failed":
            continue
        header = f"capability set [{'+'.join(caps)}] failed"
        if command:
            header += f" (ran `{_bounded_command_label(command)}`)"
        leg_output = _leg_test_output(leg_id) or ""
        # #4473: `coord.notify._record_standalone_smoke_leg_verdict` (and
        # `_record_smoke_verdict`'s identical branch) already persist a
        # RENDERED `format_evidence_block` into the leg's own stored
        # output via `render_persisted_test_output`. Re-running
        # `extract_failure_evidence` on that rendered text — rather than
        # the raw log it came from — mis-parses it into an empty record
        # (see `extract_rendered_evidence_block`'s docstring), so prefer
        # pulling the block back out verbatim and only fall back to
        # fresh extraction when the leg's output carries no rendered
        # block of its own (an older leg, or one that failed before this
        # persistence existed).
        block = extract_rendered_evidence_block(leg_output) if leg_output else None
        if block is None:
            block = format_evidence_block(extract_failure_evidence(leg_output)) if leg_output else ""
        # #4166: the extractor keeps compiler/test lines and drops
        # everything else, including the agent's own pre-existing-failure
        # note (`coord.base_failure_cache`) — the one line that tells a fix
        # worker this failure was already red on the base it branched from.
        # Carry it through explicitly; it is bounded by construction (see
        # `note_line`), so this cannot reintroduce unbounded log text.
        notes = _pre_existing_notes(leg_output)
        body = "\n".join([part for part in (block, *notes) if part])
        if body:
            sections.append(f"{header}\n{body}")
        elif reason:
            sections.append(f"{header} — {reason}")
        else:
            sections.append(header)
    if not sections:
        return
    try:
        write_test_output_file(work_parent_id, "\n\n".join(sections))
    except Exception:  # noqa: BLE001 — never break the caller's own fold
        logger.exception(
            "_write_fanout_failure_evidence: failed to persist evidence for %s",
            work_parent_id,
        )


def fanout_leg_verdicts(work_parent_id: str) -> list[FanoutLegVerdict]:
    """Every capability-partition leg of *work_parent_id*'s #3182 fan-out,
    with its own terminal verdict read back off the board (#4147).

    `[]` when *work_parent_id* carries no fan-out manifest (an ordinary
    single-leg row) — the same "not a fan-out row" signal
    :func:`finalize_smoke_fanout` treats as a no-op. A leg still `running`/
    unset reports `state=None`, same convention as everywhere else in this
    module; callers that need to wait for every leg to report in (like
    `finalize_smoke_fanout`) check for that themselves.

    The ONE reader of the `[[smoke-fanout:...]]` manifest plus each named
    leg's own `test_state`/`test_reason` — `finalize_smoke_fanout`'s own
    verdict fold and `coord.dispatch.select_fix_machine`'s capability-aware
    fix routing (#4147) both call this rather than each re-deriving the
    same per-leg verdict independently (#2096, "one question, one answer").
    """
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_reason,
        load_assignment_test_state,
    )

    legs = _parse_fanout_manifest(load_assignment_test_reason(work_parent_id))
    if not legs:
        return []
    return [
        FanoutLegVerdict(
            leg_id=leg_id,
            capabilities=caps,
            state=load_assignment_test_state(leg_id),
            reason=load_assignment_test_reason(leg_id),
            command=command,
        )
        for leg_id, caps, command in legs
    ]


def failing_capability_sets(work_parent_id: str) -> tuple[tuple[str, ...], ...]:
    """Each FAILED leg's own capability set out of *work_parent_id*'s
    #3182 fan-out (#4147) — e.g. ``(("macos",),)`` for the #2876 shape
    (only the macOS leg failed), or ``(("macos",), ("windows",))`` when
    two legs both failed. Empty when *work_parent_id* isn't a fan-out row,
    or every leg that has reported in so far passed/skipped.

    This is the input :func:`coord.dispatch.select_fix_machine` scores
    candidate machines against — see that function's *failing_capability_
    sets* parameter.
    """
    return tuple(
        v.capabilities for v in fanout_leg_verdicts(work_parent_id) if v.state == "failed"
    )


def finalize_smoke_fanout(work_parent_id: str) -> None:
    """#3182: fold every fan-out leg's own terminal verdict into ONE
    aggregate verdict on the parent work row, once enough of them are in.

    Called after every fan-out leg's own verdict is recorded — both the
    ``SMOKE:``-marker/exit-code path (``coord.notify._record_smoke_verdict``,
    retargeted at the leg's own id) and the crashed-worker path
    (``coord.reconcile.propagate_smoke_terminal_failure``, same retargeting).
    Always safe to call: a no-op when *work_parent_id* carries no fan-out
    manifest (an ordinary single-leg row), a no-op once the parent already
    carries a terminal verdict (protects a human's `coord test` override, and
    makes repeat calls as later legs land idempotent), and never raises.

    Severity order across legs, worst wins — the AND across legs #3182 asks
    for, with ``blocked``/``skipped`` filling in the same relative priority
    they already carry for a single leg in ``_record_smoke_verdict``:
    ``failed`` > ``blocked`` > ``skipped`` > ``passed``. Any leg still
    ``running``/unset holds the aggregate at ``running`` — not everyone has
    reported in yet.

    #3912: a leg whose own failure is a build/worktree infrastructure
    outage (two #3182 fan-out legs racing on one machine) never reaches this
    function as ``"failed"`` at all — every ``test_state="failed"`` write,
    including this leg's own, funnels through
    :func:`coord.state.record_test_verdict`'s
    :func:`coord.state._reclassify_infra_test_failure` choke point first,
    which already clears a :data:`coord.failure_class.KIND_INFRA` reason
    back to ``test_state=None`` (or parks it at
    :data:`TEST_STATE_BLOCKED` once its own retry budget is exhausted)
    before it ever lands. So by the time this loop reads the leg's state,
    an infra-flavoured failure already reads as ``None``/``TEST_STATE_
    BLOCKED`` — the existing "not everyone has reported in yet" guard below
    holds the aggregate at ``running`` for the former (never flips a
    passing sibling to ``failed``, and leaves the cleared partition for a
    fresh dispatch) and the existing terminal-state handling folds the
    latter like any other park. Nothing fan-out-specific is needed here:
    reusing the ONE choke point every other caller already goes through
    (:func:`coord.state.record_test_verdict`) rather than a second,
    independently-tuned copy of the same classify-and-clear logic.

    One trade-off of leaning on that per-row choke point rather than a
    fan-out-specific one: its retry budget is tracked on each write's own
    row, and a fan-out leg mints a fresh assignment id every retry (unlike
    an ordinary single-leg smoke row, which reuses the same id) — so a
    SUSTAINED infrastructure outage on one partition never reaches that
    budget and this fan-out keeps re-dispatching the broken partition
    indefinitely rather than parking. Acceptable for now: the alternative
    is a second, parent-scoped tally that only this function would ever
    exercise, which is exactly the "two independent implementations of one
    question" split #2085 warns against.
    """
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_reason,
        load_assignment_test_state,
        record_test_verdict,
        release_smoke_dispatch_claim,
    )

    try:
        current = load_assignment_test_state(work_parent_id)
        if current not in (None, "running"):
            return  # already terminal — never clobber (human override or
            # our own prior aggregate write; recomputing changes nothing).

        # #3298/#4147: `fanout_leg_verdicts` is the ONE reader of the
        # manifest plus each named leg's own `test_state`/`test_reason` —
        # carrying each leg's own resolved command forward from the
        # manifest (never re-read from the leg's row — `_record_smoke_
        # verdict` overwrites a leg's own `test_reason` with its terminal
        # verdict text, so the command it ran is only ever recoverable from
        # here) into the failure report, so two failing legs that ran
        # DIFFERENT commands (possible now that command resolution is
        # scoped per partition) read as distinguishable instead of two
        # identically-shaped failures.
        verdicts = fanout_leg_verdicts(work_parent_id)
        if not verdicts:
            return  # not a fan-out row

        leg_states: list[tuple[str, tuple[str, ...], str | None, str | None, str | None]] = [
            (v.leg_id, v.capabilities, v.state, v.reason, v.command) for v in verdicts
        ]
        if any(state in (None, "running") for _, _, state, _, _ in leg_states):
            return  # not everyone has reported in yet

        severity = {"failed": 3, TEST_STATE_BLOCKED: 2, "skipped": 1, "passed": 0}
        worst = max(
            (state for _, _, state, _, _ in leg_states if state in severity),
            key=lambda s: severity[s],
            default="passed",
        )
        summary = "; ".join(
            f"[{'+'.join(caps)}]={state}" for _, caps, state, _, _ in leg_states
        )
        manifest_line = _encode_fanout_manifest(
            [(lid, caps, command) for lid, caps, _, _, command in leg_states]
        )

        if worst == "failed":
            # #4301/#4321: a FAN-OUT-SPECIFIC shape — every failing leg's
            # timeout is infra per :func:`infra_timeout_leg` (a low host
            # load, OR a higher one with the leg's own untruncated log
            # showing no stage ever reported a verdict), while at least
            # one sibling leg passed — is infra, not a code failure, and
            # gets its own bounded one-retry-then-skip handling BEFORE the
            # ordinary "failed" fold below ever runs. Anything that does
            # not match (a genuine test failure, a load/log
            # `infra_timeout_leg` can't clear, no passing sibling) falls
            # straight through unchanged.
            failing_legs = [
                (leg_id, caps, reason)
                for leg_id, caps, state, reason, _command in leg_states
                if state == "failed"
            ]
            siblings_passed = any(
                state == "passed" for _, _, state, _, _ in leg_states
            )
            if (
                failing_legs
                and siblings_passed
                and all(
                    infra_timeout_leg(reason, _leg_test_output(leg_id)) is not None
                    for leg_id, _, reason in failing_legs
                )
            ):
                failing_tags = {"+".join(sorted(caps)) for _, caps, _ in failing_legs}
                parent_reason = load_assignment_test_reason(work_parent_id)
                retried_tags = smoke_timeout_retried_capability_sets(parent_reason)
                if not (failing_tags & retried_tags):
                    # First infra timeout (#4301/#4321) for every failing
                    # leg this round: clear each one's own row for a fresh
                    # dispatch — never written as "failed", since there is
                    # no code failure here to grade — and release its
                    # claim so the fan-out dispatcher picks it straight
                    # back up, this time at
                    # `SMOKE_TIMEOUT_RETRY_MULTIPLIER`x the timeout
                    # (`_dispatch_smoke_fanout` reads the SAME marker this
                    # write stamps on the parent, just below).
                    for leg_id, caps, _reason in failing_legs:
                        try:
                            record_test_verdict(
                                assignment_id=leg_id, test_state=None, test_reason=None,
                            )
                            release_smoke_dispatch_claim(
                                work_parent_id, "+".join(sorted(caps)),
                            )
                        except Exception:  # noqa: BLE001 — never block the fold
                            logger.exception(
                                "finalize_smoke_fanout: failed to clear "
                                "infra-timeout leg %s (#4301/#4321) for "
                                "parent %s",
                                leg_id, work_parent_id,
                            )
                    # Carry any #3315 environmental tally already accruing
                    # on the parent forward, the same way
                    # `_build_fanout_running_reason` does — this write
                    # replaces the whole reason field.
                    prior_env_legs = environmental_smoke_legs(parent_reason)
                    env_line = (
                        f"{environmental_smoke_tally(prior_env_legs)} "
                        f"({prior_env_legs} of {ENVIRONMENTAL_SMOKE_RETRY_BUDGET} "
                        "consecutive environmental fan-out-leg death(s) so far, #3315)\n"
                        if prior_env_legs else ""
                    )
                    record_test_verdict(
                        assignment_id=work_parent_id,
                        test_state=None,
                        test_reason=(
                            f"{manifest_line}\n{env_line}"
                            f"{smoke_timeout_retry_marker(retried_tags | failing_tags)}: "
                            "low-load smoke timeout (#4301) on capability "
                            f"set(s) {', '.join(sorted(failing_tags))} while "
                            "sibling leg(s) passed — re-dispatching once at "
                            f"{SMOKE_TIMEOUT_RETRY_MULTIPLIER}x the timeout, "
                            "not recorded as a test failure."
                        ),
                    )
                    return
                # Every failing tag already spent its one retry: a SECOND
                # low-load timeout at this same head is a structural
                # mismatch (the stage does not fit the timeout even warm),
                # not a transient blip — park as `skipped`, never spend a
                # fix round, and name the leg(s) for an operator to look
                # at by hand.
                record_test_verdict(
                    assignment_id=work_parent_id,
                    test_state="skipped",
                    test_reason=(
                        f"{manifest_line}\n"
                        f"{SMOKE_TIMEOUT_SKIPPED_MARKER}: capability set(s) "
                        f"{', '.join(sorted(failing_tags))} timed out at a "
                        "low host load twice in a row at this head, after "
                        f"already spending its one {SMOKE_TIMEOUT_RETRY_MULTIPLIER}x-"
                        "timeout retry, while sibling leg(s) passed — not a "
                        "test failure. Operator note: inspect capability "
                        f"set(s) {', '.join(sorted(failing_tags))} by hand."
                    ),
                )
                return
            named = "; ".join(
                f"capability set [{'+'.join(caps)}] failed"
                + (f" (ran `{_bounded_command_label(command)}`)" if command else "")
                + (f" — {reason}" if reason else "")
                for _, caps, state, reason, command in leg_states
                if state == "failed"
            )
            final_state, headline = "failed", f"Test stage failed (#3182): {named}."
            # `test_reason` above (echoed verbatim in a `coord fix` briefing
            # when no richer evidence exists) carries only each leg's own
            # one-line reason — a plain-runner leg's is routinely as bare as
            # "headless smoke" — plus the `[[smoke-fanout:...]]` manifest
            # blob, neither of which names a single compiler error, test
            # name, or `FAILED STAGES` line. Fold each FAILING leg's own
            # stored test output (`write_test_output_file`, keyed by the
            # LEG's id — see `coord.notify._record_smoke_verdict`'s
            # retargeting) through `coord.failure_evidence.
            # extract_failure_evidence` and persist the result on the
            # PARENT's own test-output file, which `coord fix`
            # (`coord.commands.plan_followup.fix`) already prefers over
            # `test_reason` whenever it exists — no reader-side change
            # needed for the fix briefing to pick this up.
            _write_fanout_failure_evidence(work_parent_id, leg_states)
        elif worst == TEST_STATE_BLOCKED:
            final_state, headline = TEST_STATE_BLOCKED, (
                "Test stage blocked (#3182): at least one capability-"
                "partition leg never reached a clean terminal verdict."
            )
        elif worst == "skipped":
            final_state, headline = "skipped", (
                "Test stage skipped (#3182): every leg either passed or hit "
                "baseline-red."
            )
        else:
            final_state, headline = "passed", (
                f"Test stage passed (#3182) across {len(leg_states)} "
                "capability-partition leg(s)."
            )

        record_test_verdict(
            assignment_id=work_parent_id,
            test_state=final_state,
            test_reason=f"{manifest_line}\n{headline} All legs: {summary}.",
        )
    except Exception:  # noqa: BLE001 — must never break the caller's own reap
        logger.exception(
            "finalize_smoke_fanout: failed to fold leg verdicts for parent %s",
            work_parent_id,
        )


# ── Machine selection ───────────────────────────────────────────────────────


@dataclass
class SmokeMachineChoice:
    machine: Machine
    is_worker: bool
    rationale: str


def _capability_matched_machines(
    required_caps: list[str], repo_name: str, config: Config,
    board: Board | None = None,
    *,
    exclude_machines: frozenset[str] = frozenset(),
) -> list[Machine]:
    """Every machine that can build *repo_name* and declares every one of
    *required_caps* — capability/repo matching only, no pause/quiet-hours or
    idle/busy filtering.

    Factored out of :func:`rank_smoke_machines` so a caller that sees an
    empty ranking can tell "nothing is capable" apart from "something is
    capable but every candidate is paused or in quiet hours" (#2636) without
    re-deriving the capability filter a second time.

    *board* (#3673, optional) also excludes a machine already at its
    cargo-heavy concurrency cap (:func:`machine_over_cargo_heavy_cap`) —
    `None` (the default, and every call site predating #3673) performs no
    such filtering, matching this function's exact pre-#3673 behaviour.

    *exclude_machines* (#4532) drops any machine named in it regardless of
    capability — empty (the default) for every pre-#4532 caller.
    """
    return [
        m for m in config.machines
        if m.can_work_on(repo_name)
        and all(cap in m.capabilities for cap in required_caps)
        and (board is None or not machine_over_cargo_heavy_cap(m, board, config))
        and m.name not in exclude_machines
    ]


def rank_smoke_machines(
    required_caps: list[str],
    repo_name: str,
    worker_machine_name: str,
    board: Board,
    config: Config,
    *,
    prefer_worker: bool = True,
    now: "datetime | None" = None,
    exclude_machines: frozenset[str] = frozenset(),
) -> list[SmokeMachineChoice]:
    """Every machine that can smoke-test `repo_name` with all `required_caps`,
    best candidate first (#1672).

    *exclude_machines* (#4532) drops any machine named in it from every
    tier below, regardless of capability, idle state, or worker identity —
    used to route a baseline-red-inconclusive re-dispatch
    (`coord.smoke.dispatch_pending_smoke`) away from the host whose own
    merge-base just read red, since running the identical suite there again
    answers nothing new. Empty (the default) for every pre-#4532 caller,
    identical to before this existed.

    Preference order (#1402):
    1. The worker's own machine, if capable and idle
    2. Idle, capable, different from worker (config order)
    3. The worker's own machine, if capable (busy — smoke will queue)
    4. Busy, capable, different from worker (config order; smoke will queue)

    #3455 review: when *required_caps* needs native execution
    (`config.smoke_tests.native_execution_capabilities`) AND the worker
    machine itself is only bare-declared for it (not native-verified — see
    `unverified_native_capabilities`) AND some OTHER capability-matched
    machine genuinely IS native-verified, tier 1/3's worker-preference boost
    above is suppressed for this call — the worker still appears (last
    resort, same as `prefer_worker=False`), but a native alternative is
    tried first regardless of idle/busy state parity within its own tier.
    Every other leg (no native-only capability required, or no native
    alternative exists in the fleet) is completely unaffected by this.

    Every candidate appears exactly once; the head of the list is exactly what
    :func:`pick_smoke_machine` used to return on its own.

    **Why a ranking and not a single pick (#1672).** ``dispatch_smoke`` has to
    reject a candidate *after* choosing it — its live ``/health`` probe can
    contradict the capabilities ``coordinator.yml`` declares for it (#1570 D),
    or it can turn out to have no ``repo_paths`` entry. Returning one machine
    meant a single bad candidate ended the whole Test stage: on 2026-08-01
    (#1678) the router picked the same unhealthy machine every 30 s forever
    while two other machines declared the same capability and were never
    tried. The caller now walks this list.

    **Capability matching is unchanged and is never relaxed.** Only machines
    that genuinely declare every required capability (and can work on the
    repo) are in the list at all — a fallback that dispatched to a machine
    lacking the capability would produce a green verdict from a machine that
    cannot run the suite, which is worse than refusing.

    **Why the worker machine is preferred.** This used to prefer a machine
    *different* from the worker.  That preference is right for **review**,
    where independence from the worker's context is the entire point — but a
    test run needs **capability**, not independence: it re-runs the suite
    against the pushed commit and the verdict is identical wherever it runs.
    Meanwhile the worker's machine is the one with a warm build cache
    (``coord.cargo_cache``, #1402) and, for a Rust repo, that is the
    difference between ~18 s and ~3 min.  Capability rules still bind
    absolutely: a GTK or browser suite goes to a capable machine even when
    the worker ran somewhere else, and a worker machine that lacks a required
    capability is never chosen.

    Pass ``prefer_worker=False`` to restore the different-machine-first
    ordering (used by callers that want independence, and by tests pinning
    the old behaviour).

    Returns an empty list when capabilities can't be matched.

    #2636: candidates are also filtered through pause/cordon state before
    ranking. #2636 originally routed this through ``follow_on_paused_set``
    (cordon-exempt), on the #2240 theory that a smoke leg is the tail of
    work already in flight and so must not be filtered by a release cordon.
    #3599 (2026-10-04) reverted that: a cordoned host kept getting fed
    smoke/review/fix legs round after round of a multi-leg drive, which is
    exactly what stopped it from ever draining. This now uses the FULL
    ``paused_set`` — a release cordon filters a smoke candidate out same as
    any other pause, routing to another capable, uncordoned machine or
    leaving the row to wait. An explicit `coord pause` and a `quiet_hours`
    window both still apply in full: the incident #2636 closed was a smoke
    leg landing on elitebook 82 minutes into its declared quiet-hours
    window, ten minutes before the operator suspended it.

    *now* (#2636) is forwarded to ``paused_set`` untouched —
    ``None`` (the default, and every production call site) evaluates quiet
    hours against the real clock. The seam exists purely so a test can pin a
    specific wall-clock moment instead of depending on whatever instant the
    suite happens to run at.
    """
    candidates = _capability_matched_machines(
        required_caps, repo_name, config, board, exclude_machines=exclude_machines,
    )
    if not candidates:
        return []

    from coord.machine_pause import paused_set  # noqa: PLC0415

    paused = paused_set(config.machines, now=now)
    candidates = [m for m in candidates if m.name not in paused]
    if not candidates:
        return []

    busy = {a.machine_name for a in board.active if a.status in ("pending", "running")}

    same = next((m for m in candidates if m.name == worker_machine_name), None)

    # #3455 review: a genuinely native-verified machine must be preferred
    # over one that only declares the bare/build side of a capability THIS
    # leg needs native execution for — otherwise the #1402 warm-cache
    # preference below can pick a WSL-hosted `windows` worker over an idle
    # native `windows` box sitting right next to it, even though a native
    # alternative was available the whole time. Only engages when this leg
    # actually needs native execution (`native_required`) — every other leg,
    # including every config that predates #3455, is completely unaffected.
    native_caps = set(config.smoke_tests.native_execution_capabilities)
    native_required = bool(set(required_caps) & native_caps)
    if native_required:
        def _native_ok(m: Machine) -> bool:
            return not unverified_native_capabilities(required_caps, m, native_caps)

        # Stable sort: native-verified candidates first, config order
        # preserved within each group — so a caller with two idle native
        # candidates still gets #1672's original best-first tie-break.
        candidates = sorted(candidates, key=lambda m: not _native_ok(m))
        if (
            prefer_worker
            and same is not None
            and not _native_ok(same)
            and any(_native_ok(m) for m in candidates if m.name != same.name)
        ):
            # The worker's warm build cache is not worth dispatching a leg
            # that structurally cannot catch a platform-conditional failure
            # when a genuinely native machine is idle/available for it —
            # fall back to the pre-#1402 different-machine-first ordering
            # (the exact mechanism `prefer_worker=False` already uses; the
            # worker is never dropped, only demoted to the last-resort tier
            # below).
            prefer_worker = False

    ranked: list[SmokeMachineChoice] = []
    seen: set[str] = set()

    def _add(choice: SmokeMachineChoice) -> None:
        if choice.machine.name in seen:
            return
        seen.add(choice.machine.name)
        ranked.append(choice)

    if prefer_worker and same is not None and same.name not in busy:
        _add(SmokeMachineChoice(
            machine=same,
            is_worker=True,
            rationale=(
                f"chose {same.name} — the worker machine, idle and has "
                f"{required_caps}; its build cache is already warm"
            ),
        ))

    for m in candidates:
        if m.name == worker_machine_name or m.name in busy:
            continue
        _add(SmokeMachineChoice(
            machine=m,
            is_worker=False,
            rationale=(
                f"chose {m.name} — idle and has {required_caps} "
                f"(worker was {worker_machine_name})"
            ),
        ))

    if prefer_worker and same is not None:
        _add(SmokeMachineChoice(
            machine=same,
            is_worker=True,
            rationale=(
                f"chose {same.name} — the worker machine has {required_caps} and a "
                "warm build cache; capable but busy, smoke will queue"
            ),
        ))

    for m in candidates:
        if m.name == worker_machine_name:
            continue
        _add(SmokeMachineChoice(
            machine=m,
            is_worker=False,
            rationale=(
                f"chose {m.name} — capable but busy; smoke will queue"
            ),
        ))

    if same is not None:
        _add(SmokeMachineChoice(
            machine=same,
            is_worker=True,
            rationale=(
                f"only the worker machine ({worker_machine_name}) has {required_caps}; "
                "smoke runs on the same machine"
            ),
        ))
    return ranked


#: #4286: filename-safe transform for a native-driver step's own `id`
#: (free text — a spec author's `id:` field, or the synthetic
#: `"NNN <kind>"` `NativeStep.step_id` default) into the on-disk capture
#: filename `run_native_evidence_capture` below writes.
_EVIDENCE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def run_native_evidence_capture(
    *,
    launch_command: str,
    cwd: str,
    evidence_dir: str,
    spec_text: str | None = None,
    calls: Any = None,
    timeout: float | None = None,
) -> tuple[list[dict], list[str]]:
    """Run a #4286 native-evidence capture in-process, on whichever host
    calls it — `dispatch_native_evidence` below calls it on its own host,
    which is not necessarily the one :func:`coord.dispatch.
    route_native_evidence_host` picked — and
    persist every PNG the run produced to real files under
    *evidence_dir*.

    Delegates the actual launch/settle/capture (or the issue/repo's own
    `mac-native` spec steps, via *spec_text*) to
    :func:`coord.mac_native_driver.run_evidence_capture` — no second
    launch path. *calls* is the same :class:`coord.mac_native_driver.
    MacCalls` injectable seam that function already takes (a real
    ``MacOSCalls()`` by default; a scripted fake in tests).

    Returns ``(tests, paths)``: *tests* is the driver's own normalized
    ``{"id", "status", ...}`` list, unchanged; *paths* is the on-disk PNG
    path written for each entry that carried a ``capture_b64`` (same
    order — an entry with no capture contributes no path). Writing evidence
    to a real file rather than inlining it reuses the SAME "a path/
    description, not an inline upload" convention
    :class:`coord.bugbash.BugFinding`'s own ``captures`` field already
    established (#3487 deliberately doesn't specify an artifact store) —
    the only sound choice anyway, since a real window screenshot's base64
    form routinely exceeds a GitHub issue comment's body-size limit.
    """
    from coord.mac_native_driver import run_evidence_capture  # noqa: PLC0415

    tests = run_evidence_capture(
        launch_command=launch_command, cwd=cwd, spec_text=spec_text,
        calls=calls, timeout=timeout,
    )
    paths: list[str] = []
    for t in tests:
        b64 = t.get("capture_b64")
        if not b64:
            continue
        os.makedirs(evidence_dir, exist_ok=True)
        step_id = _EVIDENCE_FILENAME_RE.sub("_", str(t.get("id") or "capture"))
        path = os.path.join(evidence_dir, f"{step_id}.png")
        with open(path, "wb") as f:
            f.write(base64.b64decode(b64))
        paths.append(path)
    return tests, paths


def _default_local_evidence_machine_name(config: Config) -> str | None:
    """The configured machine *this process* is actually running on, or
    ``None`` when this host isn't a recognized machine in
    ``coordinator.yml`` at all.

    Thin wrapper over :func:`coord.config.resolve_local_machine` — the one
    "is this local or remote" primitive every call site in the fleet must
    share (#2085/#3440) — isolated under its own name purely so
    `dispatch_native_evidence`'s *local_machine_name_fn* parameter has a
    real default to fall back to, mirroring `coord.nightly_runner`'s own
    `local_machine_name_fn` / `_default_local_machine_name` seam for the
    identical "did this actually run where it claims to have run" question
    (#966).
    """
    from coord.config import resolve_local_machine  # noqa: PLC0415

    machine = resolve_local_machine(config)
    return machine.name if machine is not None else None


def _default_upload_native_evidence_image(
    repo_github: str, branch: str, path: str, data: bytes,
) -> str:
    """Commit *data* (PNG bytes) to *path* on *branch* via the GitHub
    Contents API and return a ``raw.githubusercontent.com`` URL a Markdown
    image can embed directly.

    This is the "repo branch blob" option #4286's review named for getting
    a window capture actually IN FRONT of a human or the #4287 review
    gate, rather than a bare path on the capture host's own disk that
    nobody reading the PR or issue can open. Always creates a NEW file
    (the caller namespaces *path* by assignment id — see
    `dispatch_native_evidence`) rather than updating one in place, so this
    never needs the Contents API's optimistic-concurrency ``sha``
    (`coord.github_ops.update_repo_file`'s own requirement) at all.

    Calls :func:`coord.github_ops._gh` directly — the same cross-module
    private seam `coord.claim`/`coord.drive_queue`/`coord.refine_chat`
    already use — rather than adding a new public `github_ops` function
    for a single call site.
    """
    from coord import github_ops  # noqa: PLC0415

    github_ops._gh(  # noqa: SLF001
        "api", "-X", "PUT", f"repos/{repo_github}/contents/{path}",
        "-f", f"message=native evidence: {path}",
        "-f", f"content={base64.b64encode(data).decode()}",
        "-f", f"branch={branch}",
        caller="smoke._default_upload_native_evidence_image",
    )
    return f"https://raw.githubusercontent.com/{repo_github}/{branch}/{path}"


def dispatch_native_evidence(
    *,
    capability: str,
    repo_name: str,
    repo_github: str,
    issue_number: int,
    pr_number: int | None,
    worker_machine_name: str,
    board: Board,
    config: Config,
    assignment_id: str,
    launch_command: str,
    cwd: str,
    evidence_dir: str,
    spec_text: str | None = None,
    calls: Any = None,
    timeout: float | None = None,
    now: "datetime | None" = None,
    branch: str | None = None,
    local_machine_name_fn: "Callable[[Config], str | None] | None" = None,
    upload_image_fn: "Callable[[str, str, str, bytes], str] | None" = None,
) -> str | None:
    """#4286 end-to-end: route a native-evidence leg to a capability-
    matched host (:func:`coord.dispatch.route_native_evidence_host` —
    reusing this module's own :func:`rank_smoke_machines`, the same
    ranking an ordinary Test-stage fan-out leg uses), run the matching
    native driver there (:func:`run_native_evidence_capture`), and post
    the result as a ``coord:event=native_evidence`` comment
    (:func:`coord.comments.format_native_evidence`) on both *issue_number*
    and *pr_number* — on success as well as failure (#4284).

    Designed to be called FROM the routed leg's own execution context —
    exactly the same split `dispatch_smoke`'s own callers already observe
    between "decide where to run this" and "the dispatched leg actually
    runs it". Nothing in this slice yet ships the leg to the routed host —
    this call still runs the capture in-process, on whichever machine
    calls it. #4286 review: that means `route_native_evidence_host`'s
    return value is a ROUTING DECISION, never a report of where the
    capture below actually ran — reporting it as "Ran on" regardless would
    attribute a capture to a host that may never have run it (#2096,
    unconfirmed success). So the comment's "Ran on" is always this
    process's OWN resolved identity (*local_machine_name_fn*, default
    :func:`_default_local_evidence_machine_name`) — never the routing
    pick — with a *routing_note* surfaced whenever the two disagree, so a
    reader can see this leg hasn't actually been dispatched to the chosen
    host yet rather than silently trusting a label that doesn't match
    reality.

    When *branch* is given, every capture PNG is also committed there
    (:func:`_default_upload_native_evidence_image` / *upload_image_fn*)
    and linked into the comment as an inline image — otherwise the comment
    falls back to listing the bare on-disk path, which is not durably
    link-able from a PR or issue. A caller with a PR open should pass that
    PR's own head branch.

    Returns the machine name the leg actually ran on, or ``None`` when
    :func:`coord.dispatch.route_native_evidence_host` found no capable
    host at all — posted as a "needs native evidence, parked" comment
    rather than a silent skip, and never a merge (#4284).
    """
    from coord.comments import format_native_evidence  # noqa: PLC0415

    routed_machine_name = route_native_evidence_host(
        capability=capability, repo_name=repo_name,
        worker_machine_name=worker_machine_name, board=board, config=config,
        now=now,
    )
    if routed_machine_name is None:
        body = format_native_evidence(
            assignment_id=assignment_id, capability=capability,
            machine_name=None,
            unavailable_reason=(
                f"No configured machine declares capability {capability!r} "
                f"for `{repo_name}` right now (or every one that does is "
                "paused, cordoned, or in its quiet-hours window)."
            ),
        )
        github_ops.post_issue_comment(repo_github, issue_number, body)
        if pr_number is not None and pr_number != issue_number:
            github_ops.post_issue_comment(repo_github, pr_number, body)
        return None

    resolve_local = local_machine_name_fn or _default_local_evidence_machine_name
    actual_host_name = resolve_local(config) or "unrecognized-host"

    tests, capture_paths = run_native_evidence_capture(
        launch_command=launch_command, cwd=cwd, evidence_dir=evidence_dir,
        spec_text=spec_text, calls=calls, timeout=timeout,
    )

    capture_urls: list[str | None] = [None] * len(capture_paths)
    if branch:
        upload = upload_image_fn or _default_upload_native_evidence_image
        for i, path in enumerate(capture_paths):
            dest = f".coord-evidence/native/{assignment_id}/{os.path.basename(path)}"
            try:
                with open(path, "rb") as f:
                    data = f.read()
                capture_urls[i] = upload(repo_github, branch, dest, data)
            except Exception:  # noqa: BLE001 — an upload failure must never swallow the evidence comment itself
                logger.exception(
                    "dispatch_native_evidence: failed to upload %s to "
                    "%s@%s — falling back to the bare on-disk path",
                    path, repo_github, branch,
                )

    routing_note = None
    if actual_host_name != routed_machine_name:
        routing_note = (
            f"Routed to `{routed_machine_name}`, but no leg has been "
            f"dispatched there yet — this capture ran in-process on "
            f"`{actual_host_name}` instead."
        )

    body = format_native_evidence(
        assignment_id=assignment_id, capability=capability,
        machine_name=actual_host_name, tests=tests, capture_paths=capture_paths,
        capture_urls=capture_urls, routing_note=routing_note,
    )

    github_ops.post_issue_comment(repo_github, issue_number, body)
    if pr_number is not None and pr_number != issue_number:
        github_ops.post_issue_comment(repo_github, pr_number, body)
    return actual_host_name


# #3695: the exact bracketed capability list `_report_unroutable_smoke`
# embeds in every DURABLE routing-dead-end message it writes
# (``f"capability [{caps}] for repo ..."`` — see its own body above), and
# the one distinct substring that marks the OTHER durable shape, "no
# configured machine declares this capability at all" — a `coordinator.yml`
# config gap, not fleet state, so it is excluded on sight rather than
# re-checked tick after tick for a capability that was never going to
# appear on its own.
_CAPABILITY_BRACKET_RE = re.compile(r"capability \[([^\]]*)\]")
_NO_CONFIGURED_MACHINE_MARKER = "no configured machine declares capability"


def required_caps_from_test_reason(reason: str | None) -> list[str] | None:
    """Recover the capability list behind a Test-stage routing dead end.

    #3695: `coord.dead_end`'s ``test_stage_blocked`` shape interpolates the
    parent row's own ``test_reason`` — the exact string
    :func:`_report_unroutable_smoke` wrote when it first recorded
    ``TEST_STATE_BLOCKED`` — into the `DeadEnd.reason` that eventually lands
    in a drive-queue entry's ``last_reason``. Every one of that function's
    DURABLE messages (paused/quiet-hours, every candidate refused, or no
    configured machine at all) embeds the same
    ``f"capability [{caps}] for repo ..."`` fragment, so this is read back
    off of *reason* rather than re-deriving or re-storing the list anywhere
    new — #2096/#2085 "one question, one answer" applies to data, not just
    functions: there is exactly one place this list is written, and this is
    its one reader.

    Returns ``None`` — "nothing to re-check" — for two different reasons
    that both need to leave the row alone:

    * *reason* does not look like one of :func:`_report_unroutable_smoke`'s
      own messages at all (no bracketed capability list found) — some
      other `(#2019)` dead-end shape entirely (guard refusal, fix-round
      ceiling, an `after=` prerequisite, ...), none of which this issue
      touches.
    * *reason* carries :data:`_NO_CONFIGURED_MACHINE_MARKER` — "no
      configured machine declares capability [...] AND can build repo
      ...". That is a `coordinator.yml` gap, not transient fleet state: no
      amount of waiting makes an undeclared capability appear, so treating
      it as permanent (scenario (c) in the issue) is correct, not a bug.

    An empty list (as opposed to ``None``) means the dead end legitimately
    required no capability at all (``caps`` reads
    ``"(none — any capable machine)"`` — see the ``caps = ", ".join(...)``
    line above) — still worth a re-check, since "no capable machine" in
    that case can only mean every machine was paused/cordoned/refused the
    repo itself, which is exactly the fleet-state class this issue targets.
    """
    if not reason:
        return None
    if _NO_CONFIGURED_MACHINE_MARKER in reason:
        return None
    match = _CAPABILITY_BRACKET_RE.search(reason)
    if match is None:
        return None
    raw = match.group(1)
    if raw == "(none — any capable machine)":
        return []
    return [cap.strip() for cap in raw.split(",") if cap.strip()]


def test_stage_routable_now(
    required_caps: list[str],
    repo_name: str,
    board: Board,
    config: Config,
    *,
    payload: dict | None = None,
) -> bool:
    """#3695: is the Test stage routable RIGHT NOW — cheaply?

    Answers the SAME two questions dispatch-time :func:`rank_smoke_machines`
    already answers for a live dispatch, reused rather than re-derived
    (#2096/#2085 "one question, one answer"):

    1. Is there at least one capability-matched, unpaused, uncordoned,
       under-cap machine for *repo_name*? — :func:`rank_smoke_machines`
       itself, which composes :func:`_capability_matched_machines` and
       ``coord.machine_pause.paused_set`` exactly as dispatch does.
    2. Does its cached/last ``/health`` agree it is actually there? —
       ``coord.drive_state._unreachable_machine_names(payload)``, the SAME
       already-polled ``fleet_health.machine_health`` reading
       ``eligible_hosts_for_repo``/``pick_machine_choice`` already use for
       an identical reason, stated explicitly in their own docstrings: a
       live per-candidate ``/health`` GET on every tick does not scale.
       Deliberately NOT :func:`_capability_probe_reasons` — that makes a
       live HTTP call per machine and exists for dispatch time, where
       paying for one fresh probe per actual assignment is the point; a
       `blocked`-row re-check runs once per tick per blocked row and must
       stay cheap, per the issue's own "cheaply, config/board-first"
       requirement.

    *payload* is the board daemon's own ``/board`` response body (or
    ``None`` when no live fleet-health snapshot is available, e.g. in a
    unit test that only cares about capability/pause routing) — when
    ``None`` the health cross-check is simply skipped, matching
    `rank_smoke_machines`'s own graceful behaviour when a caller has
    nothing but config and board.

    Returns ``False`` the moment either question comes back empty-handed —
    this must be a genuinely reachable branch, not a default that always
    clears (#2096 "a gate must be able to fail"): a *required_caps* nothing
    currently declares, or every declared candidate still paused/cordoned/
    over-cap/unreachable, both return ``False`` unchanged.
    """
    candidates = rank_smoke_machines(required_caps, repo_name, None, board, config)
    if not candidates:
        return False
    if payload is not None:
        from coord.drive_state import _unreachable_machine_names  # noqa: PLC0415

        unreachable = _unreachable_machine_names(payload)
        candidates = [c for c in candidates if c.machine.name not in unreachable]
    return bool(candidates)


def pick_smoke_machine(
    required_caps: list[str],
    repo_name: str,
    worker_machine_name: str,
    board: Board,
    config: Config,
    *,
    prefer_worker: bool = True,
) -> SmokeMachineChoice | None:
    """The single best machine with all `required_caps` for `repo_name`.

    The head of :func:`rank_smoke_machines` — see there for the preference
    order and the reasoning. Returns None when capabilities can't be matched.

    ``dispatch_smoke`` uses the full ranking (#1672); this stays for callers
    that only ever want the first choice.
    """
    ranked = rank_smoke_machines(
        required_caps, repo_name, worker_machine_name, board, config,
        prefer_worker=prefer_worker,
    )
    return ranked[0] if ranked else None


def _capability_probe_reasons(
    machine: Machine,
    required_caps: list[str],
    *,
    http_client: httpx.Client | None = None,
    timeout: float = 5.0,
) -> dict[str, list[str]]:
    """Cross-reference `machine`'s live `/health` tool probes (#1570 B)
    against `required_caps` before routing smoke work to it (#1570 D).

    `pick_smoke_machine` only checks `machine.capabilities` — a hand-written
    claim in `coordinator.yml` that nothing has ever verified (#1570's whole
    point: `gh` was simply the first claim to bite). This asks the machine
    itself.

    Returns `{capability: [reason, ...]}` for any required capability whose
    backing tool the machine's own probe says is missing or too old — empty
    when everything checks out *or* when `/health` doesn't publish
    `tool_versions` yet (an agent that predates #1570 B). The latter fails
    OPEN, not closed: during rollout most of the fleet won't have the probe
    immediately, and refusing every smoke dispatch on missing telemetry
    would be strictly worse than the blind trust this replaces. Only an
    *explicit* probe failure refuses routing.

    #2913: this used to fail open the same way for a config-free agent too
    — `tool_versions` was present (baseline `git`/`gh`) but never covered
    `required_caps`, since a config-free agent has no `capabilities` of its
    own to probe against and `AgentServer._cached_tool_versions` used to
    restrict probing to exactly that empty list. `unmet_capabilities` then
    found nothing to compare and returned `{}`, indistinguishable from
    "probed and clean". Fixed at the source: a config-free agent now probes
    every known capability (`coord.prereqs.ALL_CAPABILITY_NAMES`) regardless
    of what it declares, so `tool_versions` here genuinely covers
    `required_caps` and this function's refusal path works the same for a
    config-free agent as for a fully-configured one.

    Never raises — a connectivity hiccup here just skips the extra check;
    the POST to `/assign` right after this call in `dispatch_smoke` is the
    real reachability test and fails closed on its own if the machine is
    down.
    """
    client = http_client or httpx
    try:
        resp = client.get(f"http://{machine.host}:{AGENT_PORT}/health", timeout=timeout)
        resp.raise_for_status()
        health = resp.json()
    except (httpx.HTTPError, httpx.TimeoutException, ValueError):
        # Any connectivity/parsing hiccup here just skips the extra check —
        # not widened to AttributeError: a caller's `http_client` double
        # should implement `.get` (real httpx.Client always does), so a
        # missing-method bug on our side surfaces instead of silently
        # degrading like a genuine reachability problem.
        return {}
    raw_probes = health.get("tool_versions") if isinstance(health, dict) else None
    if not raw_probes:
        return {}

    from coord.prereqs import tool_probe_from_dict, unmet_capabilities

    # #3371: the SAME reconstruction `coord doctor` and `coord.machine_onboard`
    # use (`tool_probe_from_dict`) — not a fourth independent copy of the same
    # dict->ToolProbe logic (#2096's "one question, one answer").
    probes = {
        tool: tool_probe_from_dict(tool, info)
        for tool, info in raw_probes.items()
        if isinstance(info, dict)
    }
    return unmet_capabilities(required_caps, probes)


def _load_probe_reason(
    machine: Machine,
    max_load_per_core: float | None,
    *,
    http_client: httpx.Client | None = None,
    timeout: float = 5.0,
) -> str | None:
    """#4130: is `machine` too loaded to admit a NEW Test leg right now?

    Reads the live `load` block `AgentServer.health` publishes
    (`coord.agent._current_load_snapshot`) and compares its 1-minute load
    average against `cpu_count * max_load_per_core`. Returns a human-
    readable refusal reason when it's over, else `None`.

    Fails OPEN on every "can't tell" shape, same discipline as the sibling
    `_capability_probe_reasons`: `max_load_per_core is None` (the default —
    the check is off), a connectivity/parse hiccup, a `/health` reply with
    no `load` block (an agent that predates #4130), or a host whose own
    `os.getloadavg()` is unavailable (`load` is `None` — e.g. Windows) all
    return `None` — never refuse a candidate on a reading this function
    could not actually take.
    """
    if max_load_per_core is None or max_load_per_core <= 0:
        return None
    client = http_client or httpx
    try:
        resp = client.get(f"http://{machine.host}:{AGENT_PORT}/health", timeout=timeout)
        resp.raise_for_status()
        health = resp.json()
    except (httpx.HTTPError, httpx.TimeoutException, ValueError):
        return None
    load = health.get("load") if isinstance(health, dict) else None
    if not isinstance(load, dict):
        return None
    load1 = load.get("load1")
    cpu_count = load.get("cpu_count")
    if not isinstance(load1, (int, float)) or not isinstance(cpu_count, (int, float)):
        return None
    if cpu_count <= 0:
        return None
    ceiling = max_load_per_core * cpu_count
    if load1 <= ceiling:
        return None
    return (
        f"1-minute load {load1:.2f} across {cpu_count:.0f} core(s) exceeds "
        f"the configured ceiling of {max_load_per_core:g}/core "
        f"({ceiling:.2f}) — #4130"
    )


# ── CI-equivalence of the Test-stage command (#2091) ────────────────────────


@dataclass(frozen=True)
class SmokeCommand:
    """Which command the Test stage will run, and how faithful it is to CI.

    #2091: the Test verdict is what gates review and merge, so what it
    *means* depends entirely on which suite produced it.  coord-portal #14
    recorded ``test_passed`` in 1m51s on a commit whose CI failed
    deterministically after 44m57s — the gate simply never ran the suite
    (``npm run test:e2e``) that catches it.  Resolution is therefore no
    longer an anonymous ``a or b``: the chosen command carries its
    provenance so callers can say out loud whether a green verdict is
    CI-equivalent or merely "some tests passed".

    ``ci_equivalent`` is a *declaration*, not a proof — it is True exactly
    when the operator pointed ``repos[].ci_command`` at what CI runs.  It
    can still be a lie if the config drifts from the workflow file; what it
    buys is that the un-declared case stops looking identical to the
    declared one.

    ``from_rule`` (#3056) is True when this command came from a matched
    ``smoke_tests.capability_rules[].command`` rather than a repo/fleet-wide
    source. A rule command is never ``ci_equivalent`` — it was hand-written
    for one path prefix, not declared as "what CI runs" — but it can be
    *broader* than CI's own leg for that path (e.g. a real device/VM run
    where CI only compiles) while still being *narrower* than the whole CI
    workflow. ``briefing_note`` says this explicitly so a transcript reader
    can tell a rule-command green from a repo-command green.

    ``from_stages`` (#3696) is True when this command was assembled from the
    subset of ``smoke_tests.command_stages`` that `partition_command_stages`
    assigned to one #3182 fan-out partition — see `resolve_stage_command`.
    Also never ``ci_equivalent``: it is a slice of the repo-wide command,
    not CI's own declared command, even when that slice happens to cover
    everything CI runs for this partition's capabilities.
    """

    command: str | None
    source: str
    ci_equivalent: bool
    from_rule: bool = False
    from_stages: bool = False

    def briefing_note(self) -> str:
        """One line for the smoke agent's briefing naming the command's origin."""
        if self.from_rule:
            return (
                f"- Suite: `{self.source}` — this comes from a matched "
                "`smoke_tests.capability_rules` entry (#3056), which "
                "outranks `ci_command`/`default_command`/`test_command` for "
                "this diff because it was written for exactly these files. "
                "It is not declared CI-equivalent: it may be BROADER than "
                "CI's own leg for these files, while still being NARROWER "
                "than the whole CI workflow. Passing here does not by "
                "itself prove CI is green."
            )
        if self.from_stages:
            return (
                f"- Suite: `{self.source}` — this is the subset of "
                "`smoke_tests.command_stages` (#3696) this capability "
                "partition owns, not the repo's whole Test-stage command. "
                "Other partitions in this fan-out cover the remaining "
                "stages; this leg's PASS does not by itself prove the "
                "stages another partition owns are green."
            )
        if self.ci_equivalent:
            return (
                f"- Suite: `{self.source}` — this is the repo's declared "
                "CI-equivalent command, so this verdict carries the same "
                "weight as a CI run."
            )
        return (
            f"- Suite: `{self.source}` — this repo has not declared a "
            "`ci_command`, so this run may be NARROWER than CI (#2091). "
            "Passing here does not prove CI is green."
        )


def resolve_rule_command(
    touched_files: list[str], rules: list[SmokeRule]
) -> SmokeCommand | None:
    """Return the `SmokeCommand` for the first `capability_rules` entry that
    matches *touched_files* and declares a `command` (#3056), or `None` if
    no matching rule declares one.

    **Multiple matching rules.** A diff can touch files matching more than
    one rule (e.g. a diff touching both a `gtk/` rule and a `win/` rule that
    each declare a `command`) — two commands cannot union, so this resolves
    the ambiguity by **first match wins, in `capability_rules` declaration
    order**. That order is the config author's own explicit list order, not
    dict/set iteration order, so it is stable across runs and processes.
    Rules with no `command` are skipped over (they never candidate here) but
    still participate in `match_rules`' capability routing as before.

    A rule's `SmokeCommand.ci_equivalent` is always False — see
    `SmokeCommand`'s docstring for why a rule command is neither assumed
    CI-equivalent nor assumed narrower; it's simply not the same claim.
    """
    for i, rule in enumerate(rules):
        if not rule.command:
            continue
        # #3233: reuses `_rule_matches` rather than re-deriving the same
        # "does this rule apply" test inline — this file used to carry TWO
        # independent copies of the plain prefix check (this one and
        # `_rule_matches`, which `match_rules`/`partition_capability_
        # requirements` share), which is exactly the split-brain #2096 warns
        # against: adding the `*.ext` suffix wildcard to only one of them
        # would have made a `.tf` rule that also declares `command` route
        # correctly but pick no override command, silently.
        if _rule_matches(touched_files, rule):
            return SmokeCommand(
                rule.command,
                f"smoke_tests.capability_rules[{i}] (files={rule.files!r})",
                False,
                from_rule=True,
            )
    return None


def resolve_stage_command(
    smoke_cfg: SmokeTestsConfig,
    partition: SmokePartition,
    partitions: Sequence[SmokePartition],
) -> SmokeCommand | None:
    """Return *partition*'s own command out of `smoke_tests.command_stages`
    (#3696), or `None` when the repo hasn't declared any — the pre-#3696
    behaviour, where this partition's leg falls all the way through to
    `resolve_smoke_command`'s repo/rule precedence unchanged.

    Only `_dispatch_smoke_fanout` calls this: `command_stages` is specifically
    a per-*partition* decomposition, and only a #3182 fan-out leg has a
    partition (with other partitions alongside it) to decompose against. The
    single-leg dispatch path has exactly one implicit "partition" covering
    every capability, so splitting stages there would buy nothing — it is
    unaffected, by construction, since it never calls this function.

    Stages this partition owns are joined with `&&` in `command_stages`
    declaration order, so an earlier stage failing stops the later ones from
    running — the same fail-fast shape as a single hand-written multi-step
    command.
    """
    if not smoke_cfg.command_stages:
        return None
    assignments = partition_command_stages(smoke_cfg.command_stages, partitions)
    stages = assignments.get(partition.capabilities, [])
    if not stages:
        return None
    command = " && ".join(stage.command for stage in stages)
    names = ", ".join(stage.name for stage in stages)
    return SmokeCommand(
        command,
        f"smoke_tests.command_stages ({names})",
        False,
        from_stages=True,
    )


def resolve_smoke_command(
    repo, smoke_cfg: SmokeTestsConfig, touched_files: list[str] | None = None,
) -> SmokeCommand:
    """Pick the Test-stage command for *repo*, best (most CI-faithful) first.

    Precedence, most-specific first:

    0. A matched `smoke_tests.capability_rules[].command` (#3056) — strictly
       more specific than any repo/fleet-wide command, since it was written
       for exactly the files the diff touches. Only consulted when
       *touched_files* is given (see `resolve_rule_command` for the
       multiple-matching-rules tiebreak); callers with no diff in hand
       (fleet config-health checks, repo onboarding) fall straight through
       to the pre-#3056 precedence below, unchanged.
    1. ``repos[].ci_command`` — what this repo's CI actually runs (#2091).
    2. ``smoke_tests.default_command`` — the fleet-wide fallback.
    3. ``repos[].test_command`` — the local/quick suite.

    ``smoke_tests.default_command`` outranking ``test_command`` is the
    pre-existing #1021 behaviour and is preserved; ``ci_command`` is inserted
    *above* both because a global default cannot possibly be more faithful to
    one repo's CI than that repo's own declaration. The #3056 rule command is
    inserted *above ci_command* because it is strictly narrower still — a
    rule that names exact files beats a repo-wide declaration every time it
    matches.
    """
    if touched_files is not None:
        rule_command = resolve_rule_command(touched_files, smoke_cfg.capability_rules)
        if rule_command is not None:
            return rule_command
    ci_command = (getattr(repo, "ci_command", None) or "").strip() or None
    if ci_command:
        return SmokeCommand(ci_command, f"repos[{repo.name}].ci_command", True)
    if smoke_cfg.default_command:
        return SmokeCommand(
            smoke_cfg.default_command, "smoke_tests.default_command", False
        )
    test_command = getattr(repo, "test_command", None)
    if test_command:
        return SmokeCommand(test_command, f"repos[{repo.name}].test_command", False)
    return SmokeCommand(None, "unconfigured", False)


# ── Briefing ────────────────────────────────────────────────────────────────


def build_smoke_briefing(
    *,
    repo_github: str,
    repo_name: str,
    branch: str,
    issue_number: int,
    issue_title: str,
    smoke_command: str,
    required_caps: list[str],
    timeout_seconds: int,
    is_worker: bool,
    command_source: SmokeCommand | None = None,
    parent_assignment_id: str | None = None,
    native_unverified: list[str] | None = None,
) -> str:
    """Build the smoke worker's briefing.

    *parent_assignment_id* (#2244) is the WORK assignment this Test stage
    certifies. When given, the briefing tells the worker to record its own
    verdict with ``coord test --passed|--fail <parent>`` — the authoritative
    board write, now reachable from a headless worker since #2217 — with the
    printed ``SMOKE:`` marker as the parseable backup. Omitted (``None``) the
    briefing asks for the marker alone, which is what every caller predating
    this got.

    *native_unverified* (#3455) is this leg's
    :func:`unverified_native_capabilities` result — non-empty means the
    machine this leg dispatched to declares the bare capability (e.g.
    ``windows``) but not the paired ``coord.config.
    native_execution_capability`` proof that it runs that capability's
    suite on a genuinely native host. When non-empty, the briefing tells
    the worker to caveat its own `SMOKE: pass` line rather than print a
    bare one — a bare pass here would read exactly like a native-verified
    run, which is the whole defect this exists to close.
    """
    lines: list[str] = []
    lines.append(f"# Smoke test: {repo_github} branch `{branch}`")
    lines.append("")
    lines.append(
        f"Validate the worker's fix for issue #{issue_number}: {issue_title}"
    )
    lines.append("")
    lines.append("## Context")
    lines.append(f"- Repo: {repo_github} (local name: {repo_name})")
    lines.append(f"- Branch: {branch}")
    if command_source is not None:
        # #2091: name the suite's provenance so a reader of the transcript can
        # tell a CI-equivalent green from a narrower one without going back to
        # coordinator.yml.
        lines.append(command_source.briefing_note())
    if required_caps:
        lines.append(f"- Required capabilities: {', '.join(required_caps)}")
    if native_unverified:
        # #3455: this machine declares the bare capability (build/cross-
        # compile) but not the paired native-execution one — say so up
        # front, not just in the verdict-reporting section below, so a
        # transcript reader sees it without scrolling to the end.
        lines.append(
            f"- NOT NATIVELY VERIFIED: {', '.join(native_unverified)} — this "
            "machine declares the bare capability (it can build/cross-"
            "compile for it) but not the paired native-execution capability "
            "(#3455). If it runs suite code under an OS-specific emulation "
            "or cross-build layer (e.g. a WSL host running a Linux kernel "
            "under `windows`), platform-conditional tests for it can "
            "silently compile out or never execute — a plain `SMOKE: pass` "
            "here would read exactly like a run confirmed on real hardware, "
            "which this one is not. See the verdict-reporting caveat below."
        )
    if is_worker:
        lines.append(
            "- NOTE: only this machine has the required capabilities, so the "
            "smoke test is running on the same machine that built the change. "
            "Test the *built artifact*, not the source — the build step here is "
            "your verification that the change compiles."
        )
    lines.append(f"- Timeout: {timeout_seconds}s")
    lines.append("")
    lines.append("## What to do")
    lines.append("")
    lines.append(
        "Run these in your **worktree** (your current directory). Do NOT "
        "`cd` into the machine's shared base checkout and do NOT "
        "`git checkout` there — leaving it parked on a feature branch breaks "
        "every later dispatch against that branch on this machine (#1694)."
    )
    lines.append("")
    lines.append("```bash")
    lines.append("git fetch origin")
    lines.append(f"git checkout {branch}")
    lines.append("git pull --ff-only origin " + branch)
    lines.append(smoke_command)
    lines.append("```")
    lines.append("")
    # #2272: the ceiling is the deterministic cause of a mute Test stage. A
    # suite this size routinely runs past 600s, the harness backgrounds it,
    # and an agent that narrates "I kicked it off" and stops prints no marker
    # — so the stage records NO verdict and re-dispatches, forever, at ~$0.12
    # a lap. Say it in the briefing as well as the system prompt: the briefing
    # is what the worker re-reads while it is deciding what to do next.
    lines.append("## If the suite runs past the 600s Bash ceiling (#2272)")
    lines.append("")
    lines.append(
        "Claude Code moves any Bash call past ~600s to the **background** and "
        "hands you a task id instead of an exit status. That is not a result. "
        "**Do not end your turn there** — poll the backgrounded task to "
        "completion from this same session (`BashOutput`/`TaskOutput` with "
        "the id) and read its real exit status before reporting."
    )
    lines.append("")
    lines.append(
        "**Wait in long, bounded sleeps between polls — do not busy-poll "
        "(#3571).** Checking again the instant you get an answer, every "
        "single turn, is what makes a long build expensive: real legs have "
        "run 500-700+ turns and $8-16 doing exactly this, because each "
        "check is a full turn that re-reads the whole growing transcript, "
        "so cost grows roughly with the square of how long the build "
        "takes. Before every poll after the first, run `sleep 300` (never "
        "more than ~540s — still safely under the 600s ceiling) as its own "
        "Bash call, then check status once it returns; don't check more "
        "than once per sleep. That single bounded `sleep 300; <status "
        "check>` call is fine — it's the cheap way to wait. What's still "
        "banned is an UNBOUNDED foreground wait like `until ! pgrep ...; do "
        "sleep ...; done` — that command can itself run past 600s and get "
        "backgrounded, defeating the point."
    )
    lines.append("")
    lines.append(
        "A turn that ends with the suite still running prints no marker, the "
        "Test stage records NO verdict, and it re-dispatches — and since the "
        "ceiling is deterministic, every re-dispatch stalls identically. If "
        "you truly cannot get an exit status, print `SMOKE: fail <the smoke "
        "command never returned an exit status within this session>` rather "
        "than ending mute."
    )
    lines.append("")
    lines.append(
        "## Reporting the verdict (#2244)"
    )
    lines.append("")
    lines.append(
        "Print ONE of these as a final line, at the start of the line — this "
        "line IS the verdict the coordinator reads:"
    )
    lines.append("")
    lines.append("- `SMOKE: pass` — the smoke command exited 0")
    lines.append("- `SMOKE: fail <one-line reason>` — it failed")
    lines.append(
        "- `SMOKE: baseline-red <one-line reason>` — every failure reproduces "
        "identically on the merge-base (#2170)"
    )
    if native_unverified:
        lines.append("")
        lines.append(
            f"**#3455 — this leg is NOT natively verified for "
            f"{', '.join(native_unverified)}.** If the suite passes, do NOT "
            "print a bare `SMOKE: pass` — that reads as proof the suite is "
            "green on real, native hardware, which this machine cannot "
            "show. Print instead:"
        )
        lines.append("")
        lines.append(
            f"- `SMOKE: pass — NOT {'/'.join(native_unverified)}-verified: "
            "this host declares the capability but not native execution "
            "for it (#3455)`"
        )
        lines.append("")
        lines.append(
            "A failure or baseline-red verdict needs no such caveat — a "
            "genuine failure is a genuine failure regardless of which host "
            "found it; the caveat exists only so a PASS here is never "
            "mistaken for a native-hardware green."
        )
    lines.append("")
    lines.append(
        "Your process exit code is NOT a verdict: an `exit 1` inside a tool "
        "call ends that tool call, not this session, so the coordinator sees "
        "exit 0 whatever the suite did. A run with no marker line is recorded "
        "as NO verdict (never a pass) and the Test stage gets re-run."
    )
    if parent_assignment_id:
        lines.append("")
        lines.append(
            "Then write the verdict to the board yourself — this is the "
            "authoritative record, the printed marker is the backup:"
        )
        lines.append("")
        lines.append("```bash")
        lines.append(
            f"coord test --passed {parent_assignment_id}"
            "                      # if the suite passed"
        )
        lines.append(
            f'coord test --fail --reason "<one-line reason>" '
            f"{parent_assignment_id}   # if it failed"
        )
        lines.append("```")
        lines.append("")
        lines.append(
            "That id is the WORK assignment being tested, not your own. Skip "
            "this command entirely for a `baseline-red` verdict (it has no "
            "flag — the marker line is the whole signal), and if `coord` "
            "isn't on your PATH or errors, just make sure the marker line is "
            "printed."
        )
    return "\n".join(lines)


# ── Diff lookup (which files did the worker change?) ────────────────────────


def _fetch_touched_files(repo_github: str, branch: str) -> list[str]:
    """Return the list of files changed on `branch` vs the base branch.

    Uses `gh pr view --json files` so the lookup works without a local
    checkout on the coordinator. Returns an empty list on lookup failure —
    the caller treats that as "no rules matched" and skips smoke.
    """
    pr = None
    try:
        pr = github_ops.find_pr_for_branch(repo_github, branch)
    except RuntimeError:
        pr = None
    if pr is None:
        return []
    try:
        raw = github_ops._gh(
            "pr", "view", str(pr["number"]),
            "--repo", repo_github,
            "--json", "files",
        )
    except RuntimeError:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    files = data.get("files", []) or []
    return [f.get("path", "") for f in files if f.get("path")]


def _fetch_deleted_files(repo_github: str, branch: str) -> list[str]:
    """Paths the diff on `branch` REMOVES ENTIRELY vs the base branch — a
    strict subset of :func:`_fetch_touched_files` (#4035).

    ``gh pr view --json files`` (what :func:`_fetch_touched_files` uses)
    carries no per-file status, so a file this branch only edited would be
    indistinguishable from one it deleted outright. The PR-files REST
    endpoint does carry one (``added``/``removed``/``modified``/
    ``renamed``), so this goes one level lower to it instead of trying to
    infer deletion from byte counts. ``--paginate``, like every sibling
    unpaginated REST listing in :mod:`coord.github_ops`
    (``list_remote_branch_names``, ``get_repo_milestones``, ...) — GitHub
    caps an unpaginated page at 30 files, so a PR touching more than that
    would otherwise silently see only its first page of deletions. Returns
    an empty list on any lookup failure, matching `_fetch_touched_files`'s
    own fail-open posture — the caller then simply finds no config-drift
    target, never a false one.
    """
    pr = None
    try:
        pr = github_ops.find_pr_for_branch(repo_github, branch)
    except RuntimeError:
        pr = None
    if pr is None:
        return []
    try:
        raw = github_ops._gh(
            "api", "--paginate", f"repos/{repo_github}/pulls/{pr['number']}/files",
            "--jq", '.[] | select(.status=="removed") | .filename',
            caller="smoke._fetch_deleted_files",
        )
    except RuntimeError:
        return []
    return [line for line in (ln.strip() for ln in raw.splitlines()) if line]


# ── Config drift (#4035) ─────────────────────────────────────────────────────

#: cargo's own per-target-kind directory convention — the file a
#: ``cargo <verb> --<kind> <name>`` flag resolves against when the
#: manifest carries no explicit ``[[bin]]``/``[[example]]``/... override.
#: The ONE table both this module's command-TEXT parser
#: (:func:`cargo_target_flags_in_command`) and
#: :mod:`coord.queue_diagnose`'s failing-OUTPUT parser
#: (:func:`~coord.queue_diagnose.classify_config_drift`, via
#: :func:`cargo_target_touches_path`) read, rather than two independently
#: maintained copies that could silently drift apart (#2096).
CARGO_TARGET_KIND_DIRS: dict[str, str] = {
    "example": "examples",
    "bin": "src/bin",
    "test": "tests",
    "bench": "benches",
}


def cargo_target_source_path(kind: str, name: str) -> str | None:
    """The file cargo's own ``--<kind> <name>`` convention names, or
    ``None`` for a *kind* this module does not recognise."""
    directory = CARGO_TARGET_KIND_DIRS.get(kind)
    if directory is None:
        return None
    return f"{directory}/{name}.rs"


def cargo_target_touches_path(kind: str, name: str, paths: Iterable[str]) -> bool:
    """True when *paths* contains the file cargo's own ``--<kind> <name>``
    convention maps *kind*/*name* to — matched either exactly or as a
    path-component suffix (``crates/foo/examples/win_panel.rs`` still
    matches ``examples/win_panel.rs`` from a workspace sub-crate), same
    suffix-match shape :func:`_fetch_touched_files`'s own callers already
    use elsewhere in this module for a path pattern inside a larger repo
    tree."""
    source = cargo_target_source_path(kind, name)
    if source is None:
        return False
    return any(p == source or p.endswith(f"/{source}") for p in paths)


#: Matches a cargo-style ``--example``/``--bin``/``--test``/``--bench``
#: flag naming one target in a configured smoke/test/build COMMAND string
#: (as opposed to :mod:`coord.queue_diagnose`'s
#: ``_DANGLING_CARGO_TARGET_RE``, which matches cargo's own FAILING-output
#: wording) — the `=`/space-separated value form cargo itself accepts.
_CARGO_TARGET_FLAG_RE = re.compile(r"--(example|bin|test|bench)[=\s]+(\S+)")


def cargo_target_flags_in_command(command: str) -> list[tuple[str, str, str]]:
    """Every ``(kind, name, token)`` a cargo-style *command* string names
    via ``--example``/``--bin``/``--test``/``--bench`` — *token* is the
    exact substring (flag + value) matched, so a caller that needs to
    remove precisely that text later (:func:`remove_dangling_target_token`)
    never has to re-derive it from *kind*/*name* alone (which would risk
    matching the wrong occurrence of an ambiguous flag spelling)."""
    return [
        (m.group(1), m.group(2), m.group(0))
        for m in _CARGO_TARGET_FLAG_RE.finditer(command or "")
    ]


def config_drift_target_in_command(
    command: str, deleted_paths: Iterable[str],
) -> tuple[str, str, str] | None:
    """First ``(kind, name, token)`` :func:`cargo_target_flags_in_command`
    finds in *command* whose source file *deleted_paths* shows the diff
    removes entirely (#4035's pre-smoke check) — ``None`` when *command*
    names no cargo target at all, or names one *deleted_paths* does not
    confirm as deleted. Only the FIRST dangling target: a diff that
    deletes two examples the command still names needs two Detect/Prevent
    cycles to clear, one token at a time."""
    deleted = list(deleted_paths)
    for kind, name, token in cargo_target_flags_in_command(command):
        if cargo_target_touches_path(kind, name, deleted):
            return kind, name, token
    return None


def remove_dangling_target_token(command: str, token: str) -> str | None:
    """Remove *token* from *command*, closing only the whitespace gap its
    removal leaves at that splice point (#4035's fix path) — never
    touching whitespace anywhere else in *command*, since nothing except
    the matched *token* may be edited.

    Returns ``None`` — never editing *command* at all — when *token*
    does not appear in it, or appears more than once: which exact
    occurrence dangles is not knowable from the token text alone, so an
    ambiguous match is left for a human rather than guessed at.
    """
    if command.count(token) != 1:
        return None
    index = command.index(token)
    before = command[:index].rstrip(" \t")
    after = command[index + len(token):].lstrip(" \t")
    gap = " " if before and after else ""
    return f"{before}{gap}{after}".strip()


# ── Unroutable reporting (#1672) ────────────────────────────────────────────


#: ``test_state`` recorded on the parent work row when no capability-matched
#: machine can run the Test stage and the condition will NOT clear on its own
#: (#1672). Deliberately distinct from ``"failed"``: nothing is wrong with the
#: branch, so this must never trigger a fix round — it is a fleet/config fault,
#: and every gate that asks for ``"passed"``/``"skipped"`` keeps the merge shut
#: exactly as it did while the state was NULL.
TEST_STATE_BLOCKED = "blocked"


#: The fixed ``capability_partition`` tag :func:`_dispatch_smoke_single_leg`
#: claims under via :func:`coord.state.claim_smoke_dispatch` (#3920) — the
#: single-leg path's peer of the #3182/#3333 fan-out's per-capability-set
#: tag. A single-leg row has exactly one partition by construction
#: (``dispatch_smoke`` only takes this path when at most one partition
#: survives — see its own docstring), so a single constant tag is enough to
#: make ``(work_assignment_id, tag)`` unique per row; there is no capability
#: set to derive it from the way the fan-out does.
SINGLE_LEG_SMOKE_PARTITION_TAG = "single-leg"


# ── #4098: pre-Test cross-platform compile check ────────────────────────────
#
# A Work leg can only compile its own platform — a Windows worker cannot
# build `macos`-feature code and a Linux worker cannot build `win` — so the
# first time any OTHER platform even *compiles* the branch used to be inside
# the full Test-stage fan-out (an ~11-minute, multi-machine run on
# quadraui). `smoke_tests.cross_platform_checks` (`coord.config.
# SmokeTestsConfig`) maps a LOCAL REPO NAME to a cheap, compile-only command
# per capability for that repo only; `_dispatch_cross_platform_precheck`
# runs whichever of the completed row's OWN repo's entries the Work leg's
# own machine can't itself verify (`pending_cross_platform_checks`) on a
# capability-matched machine OTHER than that one, BEFORE ever dispatching
# the real fan-out. A failure is recorded as a terminal `test_state="failed"`
# straight away — skipping the fan-out entirely and handing off to `coord
# drive`'s EXISTING triage-first routing in `_decide_test` (#4093/#4095),
# exactly like any other Test-stage failure, with no separate triage
# machinery of its own. A pass (or a leg that died with no verdict of its
# own — `_classify_xcheck_legs` fails OPEN rather than stranding the round)
# clears the row back to its pre-dispatch state (`test_state=None`) so the
# caller falls through to an ordinary, unmodified Test-stage dispatch next.
#
# The round's own two-leg-id manifest is stamped at the front of the
# parent's `test_reason` while it's in flight — the same on-the-board-text
# convention `_encode_fanout_manifest`/`_parse_fanout_manifest` use for the
# #3182 fan-out, deliberately under a DIFFERENT tag (`[[xcheck:...]]`, not
# `[[smoke-fanout:...]]`) so `finalize_smoke_fanout` — which aggregates
# every manifest-listed leg into ONE terminal verdict the moment they've all
# reported in — never mistakes an in-flight precheck round for a fan-out
# round and finalizes a premature `passed` before the real suite has even
# been dispatched. For the SAME reason, `coord.diagnose.
# sweep_stuck_test_state_rows` (the #2803 fleet-wide watchdog on a wedged
# `test_state="running"` row) checks for this tag before its own generic
# fan-out/single-leg classification runs — see that function's own
# `_heal_stuck_xcheck_row` helper — rather than letting a precheck leg's
# own compile-only verdict get propagated straight onto the parent's
# Test-stage `test_state`.
_XCHECK_MANIFEST_RE = re.compile(r"^\[\[xcheck:([^\]]*)\]\]\n?")


def _encode_xcheck_manifest(legs: list[tuple[str, str]]) -> str:
    """The manifest line stamped on the parent's ``test_reason`` for an
    in-flight #4098 precheck round: ``[[xcheck:<id>=<capability>,...]]``, one
    entry per dispatched leg.
    """
    body = ",".join(f"{leg_id}={capability}" for leg_id, capability in legs)
    return f"[[xcheck:{body}]]"


def _parse_xcheck_manifest(test_reason: str | None) -> list[tuple[str, str]] | None:
    """The ``(leg_id, capability)`` pairs :func:`_encode_xcheck_manifest`
    wrote, or ``None`` when *test_reason* carries no such manifest (not a
    #4098 precheck round). Tolerates a malformed entry by skipping just that
    entry, never raising.
    """
    if not test_reason:
        return None
    m = _XCHECK_MANIFEST_RE.match(test_reason)
    if not m:
        return None
    legs: list[tuple[str, str]] = []
    for entry in m.group(1).split(","):
        if not entry:
            continue
        leg_id, _, capability = entry.partition("=")
        if not leg_id or not capability:
            continue
        legs.append((leg_id, capability))
    return legs


def pending_cross_platform_checks(
    work_capabilities: Iterable[str], repo_name: str, config: Config,
) -> list[tuple[str, str]]:
    """Which of ``smoke_tests.cross_platform_checks[repo_name]`` still need
    to run for a Work leg whose own machine declares *work_capabilities*
    (#4098).

    Scoped to *repo_name* — ``cross_platform_checks`` is keyed by LOCAL repo
    name precisely so a compile-only command written for one repo (e.g.
    quadraui's `cargo check -p quadraui`) is never run inside a different
    repo's own worktree (see ``SmokeTestsConfig.cross_platform_checks``'s
    docstring).

    A capability already declared by the Work leg's own machine is excluded
    — that platform was already compiled (the Work leg's own build *is* the
    proof), so cross-checking it again on a different machine would be
    redundant. Declaration order of *repo_name*'s entry is preserved.

    Returns ``[]`` when `config.smoke_tests.cross_platform_checks` has no
    entry for *repo_name* (unconfigured — the default) or when the Work
    leg's own machine already covers every configured capability — both
    cases mean "nothing to check here," which is also what every caller of
    this function treats an empty result as: proceed exactly as if this
    feature did not exist.
    """
    smoke_cfg = getattr(config, "smoke_tests", None)
    all_checks = getattr(smoke_cfg, "cross_platform_checks", None) or {}
    checks = all_checks.get(repo_name) or {}
    have = set(work_capabilities)
    return [
        (capability, command)
        for capability, command in checks.items()
        if capability not in have
    ]


def _classify_xcheck_legs(
    legs: list[tuple[str, str]], board: Board,
) -> tuple[str, list[tuple[str, str | None]], list[str]]:
    """Pure (no writes) leg classification for an in-flight #4098 precheck
    round's *legs* — the ``(leg_id, capability)`` pairs
    :func:`_parse_xcheck_manifest` decoded off a parent's ``test_reason``.

    Returns ``(outcome, failed, dead_capabilities)``:

    * *outcome* is ``"pending"`` (at least one leg is genuinely still in
      flight), ``"failed"`` (every leg has reported in or died, and at
      least one real failure was recorded), or ``"passed"`` (every leg
      either passed or died with no verdict of its own, and none failed).
    * *failed* is the ``(capability, leg_test_reason)`` pairs of any REAL
      non-passing verdict (only populated when *outcome* is ``"failed"``).
    * *dead_capabilities* lists any leg whose own row reached a terminal
      ``status`` with no ``test_state`` of its own ever recorded — see
      :func:`_resolve_cross_platform_precheck`'s docstring for why that is
      classified apart from "still pending".

    Split out of :func:`_resolve_cross_platform_precheck` so a caller that
    must never write anything — :func:`coord.diagnose.sweep_stuck_test_state_rows`'s
    own ``dry_run`` peek — can ask the IDENTICAL question the live write
    path answers (#2085: one question, one answer, not two independently
    drifting classifications of the same manifest).
    """
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_reason,
        load_assignment_test_state,
    )

    board_by_id = {
        a.assignment_id: a
        for a in list(board.active) + list(board.completed)
        if a.assignment_id is not None
    }

    leg_states: list[tuple[str, str, str]] = []
    dead_capabilities: list[str] = []
    for leg_id, capability in legs:
        state = load_assignment_test_state(leg_id)
        if state in (None, "running"):
            leg = board_by_id.get(leg_id)
            leg_status = leg.status if leg is not None else None
            if leg_status in (None, "pending", "running"):
                return "pending", [], []
            dead_capabilities.append(capability)
            continue
        leg_states.append((leg_id, capability, state))

    failed = [
        (capability, load_assignment_test_reason(leg_id))
        for leg_id, capability, state in leg_states
        if state != "passed"
    ]
    return ("failed" if failed else "passed"), failed, dead_capabilities


def _resolve_cross_platform_precheck(
    completed: Assignment, board: Board,
) -> str | None:
    """Poll an in-flight #4098 precheck round for *completed* and resolve it
    once every leg it dispatched has reported in (or died without ever
    reporting one).

    Returns ``None`` when `completed`'s own (freshly re-read) ``test_reason``
    carries no ``[[xcheck:...]]`` manifest at all — an ordinary in-flight
    Test leg, or anything else that stamped ``test_state="running"`` — which
    the caller must treat exactly as it always has: leave the row alone,
    wait for its own completion.

    Returns ``"pending"`` when a manifest exists but at least one listed leg
    is genuinely still in flight — ``test_state`` is ``None``/``"running"``
    AND the leg's own row on *board* is still ``"pending"``/``"running"``
    (or not found there at all; a thin client's bounded ``board.completed``
    window may simply not carry a very recently dispatched leg yet).

    A leg whose ``test_state`` is ``None``/``"running"`` but whose OWN row
    has already reached a terminal ``status`` (``"done"``/``"failed"``/
    ``"cancelled"``/...) is DEAD, not pending: a #2272 mute clear
    (``coord.notify._record_smoke_verdict``) or a #1605 environmental-death
    clear (``coord.reconcile.propagate_smoke_terminal_failure``) both leave
    ``test_state=None`` on a row that, unlike a #3182 fan-out partition
    (``_find_leg_for_partition``), is never re-dispatched under the SAME leg
    id this manifest names — so treating it as "still pending" would strand
    this round at ``test_state="running"`` forever, with nothing but the
    #2803 stuck-row watchdog left to (mis)resolve it. A dead leg's
    capability is therefore excluded from both the pending and the failed
    set below and the round still resolves once every OTHER leg has:
    ``"failed"`` if a real failure was recorded elsewhere, otherwise
    ``"passed"`` (fail OPEN to the real Test-stage fan-out — this precheck
    is an optimisation, never a hard gate, mirroring the posture
    ``_dispatch_cross_platform_precheck`` already takes for an unroutable
    capability).

    Returns ``"failed"`` once every leg has reported in (or died) and at
    least one recorded a real, non-passing verdict: folds a terminal
    ``test_state="failed"`` onto *completed*'s own row (mutating both the
    persisted row and *completed* in place) — #4098's "goes straight to
    triage": the row is now in exactly the same failed-with-a-reason shape
    every other Test-stage failure reaches, so `coord drive`'s existing
    triage-first routing in ``_decide_test`` (#4093/#4095) takes over with
    no special case of its own, and the full fan-out this round would
    otherwise have paid for is never dispatched.

    Returns ``"passed"`` once every leg has either passed or died with no
    verdict and none recorded a real failure: CLEARS the row's verdict back
    to ``test_state=None`` (mutating both the persisted row and *completed*
    in place) — mirroring the #1479 stale-verdict clear a few lines below in
    `dispatch_pending_smoke` — so the caller falls through into an ordinary,
    unmodified Test-stage dispatch for the real suite. The written
    ``test_reason`` distinguishes a clean pass from a dead-leg fail-open
    (#2096: "unconfirmed success is a defect" — a dead leg's capability was
    never actually confirmed to compile, so this must never read as "every
    platform compiled cleanly") and carries forward any #2272/#3315/#3737
    retry tally already on the row — this write is NOT the row's final
    verdict, so a subsequent "running" stamp for the real fan-out must still
    be able to read those tallies back out of it (see
    `_dispatch_cross_platform_precheck`'s own carry-forward for why letting
    this write erase them reproduces the #2272 never-firing-budget shape).
    """
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_reason,
        record_test_verdict,
    )

    # #3343-style belt-and-braces: prefer the authoritative single-row read,
    # but fall back to the in-memory value a thin client or a stale remote
    # read might be the only copy of — either is sufficient to find the
    # manifest, and neither being a precheck round is the common case this
    # must stay cheap for.
    authoritative_reason = (
        load_assignment_test_reason(completed.assignment_id)
        if completed.assignment_id is not None
        else None
    )
    legs = _parse_xcheck_manifest(authoritative_reason)
    if legs is None:
        legs = _parse_xcheck_manifest(getattr(completed, "test_reason", None))
    if legs is None:
        return None

    outcome, failed, dead_capabilities = _classify_xcheck_legs(legs, board)
    if outcome == "pending":
        return "pending"

    board_reason = getattr(completed, "test_reason", None)
    prior_mute = max(
        mute_smoke_legs(authoritative_reason), mute_smoke_legs(board_reason),
    )
    prior_env = max(
        environmental_smoke_legs(authoritative_reason),
        environmental_smoke_legs(board_reason),
    )
    prior_abandoned = max(
        abandoned_background_smoke_legs(authoritative_reason),
        abandoned_background_smoke_legs(board_reason),
    )

    if failed:
        named = "; ".join(
            f"{capability}: {leg_reason or 'no reason recorded'}"
            for capability, leg_reason in failed
        )
        new_reason = (
            f"Pre-Test cross-platform check failed (#4098): {named}. The "
            "full Test fan-out was skipped — a compile failure here would "
            "fail every fan-out leg too, so it is not worth paying for one."
        )
        if dead_capabilities:
            new_reason = (
                f"{new_reason} (also never got a verdict for "
                f"{', '.join(sorted(dead_capabilities))} — excluded from "
                "this failure.)"
            )
        if completed.assignment_id is not None:
            record_test_verdict(
                assignment_id=completed.assignment_id,
                test_state="failed",
                test_reason=new_reason,
            )
        completed.test_state = "failed"
        completed.test_reason = new_reason
        return "failed"

    if dead_capabilities:
        new_reason = (
            "Pre-Test cross-platform check inconclusive for "
            f"{', '.join(sorted(dead_capabilities))} (#4098: the leg "
            "finished with no verdict of its own, and is never retried "
            "under this precheck round) — failing open to the full "
            "Test-stage fan-out rather than blocking on it."
        )
    else:
        new_reason = (
            "Pre-Test cross-platform check passed (#4098) — proceeding to "
            "the full Test-stage fan-out."
        )
    if prior_mute:
        new_reason = f"{new_reason}\n{mute_smoke_tally(prior_mute)}"
    if prior_env:
        new_reason = f"{new_reason}\n{environmental_smoke_tally(prior_env)}"
    if prior_abandoned:
        new_reason = (
            f"{new_reason}\n{abandoned_background_smoke_tally(prior_abandoned)}"
        )

    if completed.assignment_id is not None:
        record_test_verdict(
            assignment_id=completed.assignment_id,
            test_state=None,
            test_reason=new_reason,
        )
    completed.test_state = None
    completed.test_reason = new_reason
    return "passed"


def _dispatch_cross_platform_precheck(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    repo: Any,
    http_client: httpx.Client | None = None,
    now: float | None = None,
) -> list[Assignment] | None:
    """#4098: dispatch the pending ``smoke_tests.cross_platform_checks`` for
    *completed*, if any, in place of the real Test-stage dispatch this tick.

    Returns ``None`` when there is nothing for this feature to do — no
    cross-platform checks are configured at all, every configured
    capability is already covered by the Work leg's own machine
    (:func:`pending_cross_platform_checks`), or every pending capability
    failed to route to any capable machine (fails OPEN to the real
    Test-stage dispatch, the same posture every other unroutable-capability
    path in this module takes — a config/fleet gap must never permanently
    block the real suite). The caller falls through to its ordinary
    dispatch path completely unaffected.

    Returns a (possibly empty) list otherwise, meaning this call HANDLED
    *completed* for this tick — the caller must stop here rather than
    proceeding to the real Test-stage dispatch. Empty specifically means a
    precheck round for this exact row is already in flight (the same board-
    level `has_active_followup`/`has_active_branch_followup` dedupe
    `_dispatch_smoke_single_leg` uses — not the atomic `claim_smoke_dispatch`
    that path upgraded to after #3920; acceptable here since a genuine
    double-dispatch costs at most one extra cheap compile leg, never a
    wrong verdict).
    """
    smoke_cfg = getattr(config, "smoke_tests", SmokeTestsConfig())
    work_machine = next(
        (m for m in config.machines if m.name == completed.machine_name), None
    )
    work_caps = work_machine.capabilities if work_machine is not None else []
    pending = pending_cross_platform_checks(work_caps, completed.repo_name, config)
    if not pending:
        return None

    from coord.claim import (  # noqa: PLC0415
        has_active_branch_followup,
        has_active_followup,
    )

    if has_active_followup(
        board, of_assignment_id=completed.assignment_id, assignment_type="smoke"
    ) or has_active_branch_followup(
        board, repo_name=completed.repo_name, branch=completed.branch,
        assignment_type="smoke",
    ):
        logger.debug(
            "dispatch_cross_platform_precheck: %s#%s already has an active "
            "smoke follow-up in flight — skipping this tick (#4098).",
            completed.repo_name, completed.issue_number,
        )
        return []

    smoke_model_alias = config.models.default
    smoke_model_wire = config.models.resolve(smoke_model_alias)
    base_title = completed.issue_title

    leg_entries: list[tuple[str, str]] = []
    dispatched: list[Assignment] = []
    for capability, command in pending:
        candidates = rank_smoke_machines(
            [capability], completed.repo_name, completed.machine_name, board, config,
        )
        if not candidates:
            logger.warning(
                "dispatch_cross_platform_precheck: %s#%s — no capability-"
                "matched machine for the configured %r pre-Test cross-check "
                "(#4098); skipping it this round (failing open to the full "
                "Test-stage fan-out).",
                completed.repo_name, completed.issue_number, capability,
            )
            continue

        leg_title = smoke_leg_issue_title(base_title, (f"xcheck-{capability}",))

        def _build_briefing(
            is_worker: bool, native_unverified: list[str],
            *, _capability: str = capability, _command: str = command,
        ) -> str:
            return build_smoke_briefing(
                repo_github=repo.github,
                repo_name=repo.name,
                branch=completed.branch,
                issue_number=completed.issue_number,
                issue_title=(
                    f"#4098 pre-Test cross-check [{_capability}]: {base_title}"
                ),
                smoke_command=_command,
                required_caps=[_capability],
                timeout_seconds=smoke_cfg.timeout_seconds,
                is_worker=is_worker,
                command_source=SmokeCommand(
                    command=_command,
                    source=f"cross_platform_checks[{_capability}]",
                    ci_equivalent=False,
                ),
                # Deliberately NO parent_assignment_id: this leg's own PASS
                # must never self-record straight onto the parent work row
                # (the #2217 `coord test --passed <parent>` convention) — a
                # pass here is only the cheap precheck, never the Test
                # verdict itself. The tagged `issue_title` above already
                # routes this leg's own verdict onto ITS OWN row
                # (`coord.notify`'s `smoke_leg_capabilities` branch), never
                # straight onto the parent.
                parent_assignment_id=None,
                native_unverified=native_unverified,
            )

        dispatched_one, attempts = _walk_candidates_and_dispatch(
            candidates,
            completed=completed, repo=repo, required_caps=[capability],
            issue_title=leg_title,
            build_briefing=_build_briefing,
            smoke_model_wire=smoke_model_wire,
            http_client=http_client,
            native_execution_capabilities=smoke_cfg.native_execution_capabilities,
            smoke_command=command,
            smoke_needs_judgement=False,
            smoke_timeout_s=smoke_cfg.timeout_seconds,
            max_load_per_core=smoke_cfg.max_load_per_core,
        )
        if dispatched_one is None:
            logger.warning(
                "dispatch_cross_platform_precheck: %s#%s — every capability-"
                "matched machine for the %r pre-Test cross-check refused or "
                "was unreachable (#4098); skipping it this round (%d "
                "attempt(s)).",
                completed.repo_name, completed.issue_number, capability,
                len(attempts),
            )
            continue

        choice, briefing, agent_response = dispatched_one
        leg_id = agent_response.get("id") or uuid.uuid4().hex[:12]
        leg_assignment = Assignment(
            machine_name=choice.machine.name,
            repo_name=completed.repo_name,
            issue_number=completed.issue_number,
            issue_title=leg_title,
            files_allowed=[],
            files_forbidden=[],
            briefing=briefing,
            assignment_id=leg_id,
            status="running",
            branch=completed.branch,
            pr_url=completed.pr_url,
            dispatched_at=now if now is not None else time.time(),
            type="smoke",
            review_target=completed.branch,
            review_of_assignment_id=completed.assignment_id,
            model=smoke_model_alias,
        )
        board.active.append(leg_assignment)

        from coord.state import record_dispatched_assignment  # noqa: PLC0415

        record_dispatched_assignment(assignment=leg_assignment, repo_github=repo.github)
        leg_entries.append((leg_id, capability))
        dispatched.append(leg_assignment)

    if not leg_entries:
        # Every configured capability failed to route this round — fail
        # OPEN: return None so the caller proceeds exactly as if this
        # precheck did not exist, rather than permanently blocking the real
        # Test stage on a config/fleet gap.
        return None

    manifest = _encode_xcheck_manifest(leg_entries)
    running_reason = manifest
    if completed.assignment_id is not None:
        from coord.state import (  # noqa: PLC0415
            load_assignment_test_reason,
            load_assignment_test_state,
            record_test_verdict,
        )

        # #4098 review, #3343-style: re-check the authoritative `test_state`
        # ONE MORE TIME, right before this write — `_walk_candidates_and_
        # dispatch` above does an HTTP round trip PER pending capability, and
        # another in-flight leg on this same branch can land a terminal
        # verdict during that window. Trusting the pre-loop snapshot would
        # blindly clobber a just-landed `passed`/`skipped`/`failed`/
        # `TEST_STATE_BLOCKED` back to `"running"` — un-satisfying a gate
        # that was already satisfied (#1819) and deadlocking the merge
        # queue. Mirrors `_dispatch_smoke_single_leg`'s identical guard a few
        # hundred lines below.
        authoritative_state = load_assignment_test_state(completed.assignment_id)
        if authoritative_state in ("passed", "skipped", "failed", TEST_STATE_BLOCKED):
            completed.test_state = authoritative_state
            return dispatched

        # #4098 review: carry the #2272/#3315/#3737 retry tallies forward —
        # this write is the SAME kind of "running" stamp
        # `_dispatch_smoke_single_leg`/`_dispatch_smoke_fanout` already carry
        # them across (see their own docstrings), and this one runs FIRST on
        # exactly the re-dispatch ticks those tallies exist for (a mute or
        # environmentally-dead leg clears `test_state` back to `None`, which
        # is precisely when this hook fires next). Replacing `test_reason`
        # wholesale with just the manifest would silently reset every one of
        # those budgets to zero on every round — the never-firing-budget
        # shape behind the #2272/#3315 incidents.
        authoritative_reason = load_assignment_test_reason(completed.assignment_id)
        board_reason = getattr(completed, "test_reason", None)
        prior_mute = max(
            mute_smoke_legs(authoritative_reason), mute_smoke_legs(board_reason),
        )
        prior_env = max(
            environmental_smoke_legs(authoritative_reason),
            environmental_smoke_legs(board_reason),
        )
        prior_abandoned = max(
            abandoned_background_smoke_legs(authoritative_reason),
            abandoned_background_smoke_legs(board_reason),
        )
        if prior_mute:
            running_reason = f"{running_reason}\n{mute_smoke_tally(prior_mute)}"
        if prior_env:
            running_reason = f"{running_reason}\n{environmental_smoke_tally(prior_env)}"
        if prior_abandoned:
            running_reason = (
                f"{running_reason}\n{abandoned_background_smoke_tally(prior_abandoned)}"
            )

        record_test_verdict(
            assignment_id=completed.assignment_id,
            test_state="running",
            test_reason=running_reason,
        )
    completed.test_state = "running"
    completed.test_reason = running_reason
    return dispatched


def _test_verdict_is_stale(
    completed: Assignment,
    board: Board,
    config: Config,
    gh_ops: "GhOps | None",
) -> bool:
    """#3309: True when *completed*'s own recorded Test verdict is
    #1479-stale — recorded against a base/branch combination that has since
    moved (typically a #241 conflict-fix rebase).

    ``dispatch_pending_smoke`` used to treat ANY recorded ``test_state`` as
    "someone is already handling this row" and skip it forever. That is
    correct for a fresh verdict, but a rebase can make a ``passed`` verdict
    stale without ever clearing it — from that moment the merge gate reports
    ``smoke_required`` while this producer, its only automatic source, keeps
    skipping the row on every tick. Nothing else ever re-asks once the drive
    that recorded the original verdict has exited (that is what made the
    rebase necessary in the first place), so the entry deadlocks silently.

    Reuses :func:`coord.merge_queue.evaluate_smoke_verdict` — the SAME
    function ``coord merge``/``coord gates`` call to decide
    ``smoke_required`` — rather than a second implementation of the #1479
    freshness math that could silently drift from it (#2096, "one question,
    one answer"). Built via :func:`coord.merge_queue.live_gate_entry`, the
    one shared constructor for gate-checking a raw work
    :class:`~coord.models.Assignment` before it has gone through a live
    ``coord merge`` pass (#2085) — mirrors exactly what
    :func:`coord.gates.build_gate_report` does for the same reason.

    A genuinely :data:`~coord.merge_queue.SMOKE_STALE` result returns
    ``True`` — and so, since #4532, does
    :data:`~coord.merge_queue.SMOKE_BASELINE_RED_INCONCLUSIVE`: a baseline-
    red (#2170) classification below the #3386 streak limit is not a
    "fresh, satisfied" verdict either, it is a verdict that never actually
    answered the question. Re-dispatching it is the one thing that can turn
    it into a real answer, exactly like a #1479-stale verdict — the
    difference is WHY the recorded verdict doesn't count, not whether a
    fresh Test leg is the right response. :data:`~coord.merge_queue.
    SMOKE_BASELINE_RED_BLOCKED` (the streak exceeded) is deliberately
    excluded: that is a repo-wide problem for a human, not something
    another retry on another machine can out-run.
    That ALSO INCLUDES a ``"failed"`` verdict whose own anchor
    disagrees with the live head — but #4467 scopes that to a #3182 fan-out
    aggregate failure specifically (its ``test_reason`` carries a
    ``[[smoke-fanout:...]]`` manifest, the only shape that ever legitimately
    anchors ``test_head_sha`` on a failure): that row genuinely IS being
    asked to re-run, by the branch having moved past what it was tested
    against. A plain :data:`~coord.merge_queue.SMOKE_FAILED` result (a
    non-fan-out ``"failed"`` verdict — #1479's staleness anchors are stamped
    only for ``"passed"``/``"skipped"``, ``coord.state.
    _record_test_verdict_local``, so there is no anchor to compare, or the
    anchor is a leftover from an earlier unrelated pass on the same row) or
    a :data:`~coord.merge_queue.SMOKE_UNKNOWN` result (a live SHA lookup
    that could not be confirmed — a transient GitHub read failure) both
    return ``False``: re-dispatching on either would either resurrect a
    "failed" row nothing asked to re-run, or fire on a probe that never
    actually observed a discrepancy.

    ``gh_ops=None`` (or no ``repo.github``/``completed.branch``) fails open
    to ``False`` — the #821/#1475 convention every #1479 staleness check
    follows: with no live SHA to compare against, every anchor check inside
    ``evaluate_smoke_verdict`` is a no-op and it reports the verdict fresh,
    exactly as it did before this function existed.
    """
    if gh_ops is None or not completed.branch:
        return False
    repo = config.repo(completed.repo_name)
    if repo is None or not repo.github:
        return False

    from coord import merge_queue as mq  # noqa: PLC0415
    from coord.branch_model import resolve_base_branch_for_issue_number  # noqa: PLC0415

    target_branch = resolve_base_branch_for_issue_number(
        repo, repo.github, completed.issue_number,
    )
    entry = mq.live_gate_entry(completed, repo.github, target_branch, gh_ops)
    status = mq.evaluate_smoke_verdict(entry, board, gh_ops)
    return (not status.ok) and status.kind in (
        mq.SMOKE_STALE, mq.SMOKE_BASELINE_RED_INCONCLUSIVE,
    )


def _baseline_red_verdict_host(completed: Assignment, board: Board) -> str | None:
    """The machine that actually RAN *completed*'s current baseline-red
    (#2170) Test verdict — #4532's input for routing the re-dispatch to a
    different machine, since a host whose own baseline is red proves
    nothing by running again on the same host.

    ``record_test_verdict`` always writes onto the PARENT `type="work"` row
    (*completed* here), whose own ``machine_name`` is the WORK host, not
    the Test host — those are routinely different machines (`rank_smoke_
    machines` prefers the worker's machine for cache reasons, but capacity/
    capability can still route Test elsewhere). The leg that actually ran
    the suite is the `type="smoke"` child row pointing back at *completed*
    via ``review_of_assignment_id`` — mirrors `coord.board_doctor.
    host_env_baseline_red_host`'s identical `_test_host` lookup (#2096: one
    question, one answer), narrowed to just the single freshest child here
    rather than reconstructing a whole streak window.

    Falls back to *completed*'s own ``machine_name`` when no such child row
    is found (the row already IS the smoke leg itself, e.g. a #3182
    fan-out partition that self-records its own verdict) — never ``None``
    merely because there's nothing to prefer, so a caller with exactly one
    capable machine still gets *something* to exclude rather than crashing
    on it.
    """
    children = [
        a for a in (*board.active, *board.completed)
        if a.type == "smoke" and a.review_of_assignment_id == completed.assignment_id
    ]
    if children:
        newest = max(children, key=lambda a: a.finished_at or a.dispatched_at or 0.0)
        if newest.machine_name:
            return newest.machine_name
    return completed.machine_name


# ── Mute Test-stage legs: the retry budget (#2244/#2272) ────────────────────
#
# A Test-stage leg that finishes without printing a `SMOKE:` marker records NO
# verdict — never a pass (#2244). That is the right call, and it assumes
# re-running is USEFUL. #2272 is the case where it is not: on 2026-08-15 five
# consecutive legs against one work row each ran the suite past Claude Code's
# 600s Bash ceiling, got backgrounded, and ended mute. Deterministic cause,
# identical every lap, ~$0.12 and ~10 minutes each, and the board showed a
# healthy `running` Test stage throughout. It was stopped by hand.
#
# #2244 already intended a bound — "a SECOND mute run parks the row" — but it
# stored the evidence in the parent's `test_reason` and `dispatch_smoke`'s own
# `running` stamp overwrote that field on the very next dispatch. The counter
# was reset by the retry it was supposed to be counting, so the bound never
# fired. Hence two things here rather than one:
#
#   * a TALLY that is explicit and parseable (`no-verdict (#2244) x2`) rather
#     than a bare marker whose presence is the whole signal, and
#   * `dispatch_smoke` carrying that tally ACROSS its `running` stamp, so the
#     count survives the thing that kept destroying it.
#
# The generalisation matters more than the ceiling: whatever future cause
# leaves a Test stage mute — a dead harness, a machine that reboots mid-run, a
# prompt regression — it now costs a bounded number of legs and then names
# itself on the row, instead of billing forever. A cause the system cannot
# diagnose must still be a cause the system stops paying for.

#: The marker left in the parent work row's ``test_reason`` when a headless
#: Test stage produced no parseable verdict. Suffixed with `` xN`` from the
#: second leg on (see :func:`mute_smoke_tally`).
NO_SMOKE_VERDICT_MARKER = "no-verdict (#2244)"

#: How many CONSECUTIVE mute Test-stage legs one work row may burn before the
#: row is parked terminally instead of re-dispatched (#2272). Two — one lap of
#: genuine self-heal (the #1605 environmental-death shape really does clear on
#: a retry), then stop. Pinned by test: raising it raises the unattended spend
#: ceiling for every no-verdict cause at once, which is exactly the decision
#: that should be deliberate.
MUTE_SMOKE_LEG_BUDGET = 2

#: Matches the marker with or without its `` xN`` tally, so a reason written by
#: a pre-#2272 coordinator (bare marker, no count) still reads back as one leg
#: rather than zero — an upgrade mid-loop must not hand the row a fresh budget.
_MUTE_TALLY_RE = re.compile(
    re.escape(NO_SMOKE_VERDICT_MARKER) + r"(?:\s*x\s*(\d+))?", re.IGNORECASE
)


def mute_smoke_legs(test_reason: str | None) -> int:
    """How many mute Test-stage legs *test_reason* records (0 if none).

    Reads the tally back out of the parent work row's ``test_reason`` — the
    one field that survives from one Test-stage leg to the next. Tolerates:

    * ``None``/empty — no legs (the ordinary first dispatch),
    * the bare pre-#2272 marker with no count — one leg,
    * a truncated ``test_reason`` — the ``/board`` wire carries only a bounded
      preview (:func:`coord.state.load_assignment_test_reason`), so the tally
      is written at the FRONT of the reason where a preview still shows it.
    """
    if not test_reason:
        return 0
    match = _MUTE_TALLY_RE.search(test_reason)
    if match is None:
        return 0
    raw = match.group(1)
    if raw is None:
        return 1
    try:
        return max(1, int(raw))
    except ValueError:  # pragma: no cover — regex only matches digits
        return 1


def mute_smoke_tally(count: int) -> str:
    """The marker for *count* mute legs — ``"no-verdict (#2244) x2"``.

    A single leg renders as the bare marker, so an operator reading a row
    mid-loop sees a count only once there is a count worth seeing.
    """
    if count <= 1:
        return NO_SMOKE_VERDICT_MARKER
    return f"{NO_SMOKE_VERDICT_MARKER} x{count}"


# ── Environmental Test-stage retries: the rate-limit budget (#3315) ─────────
#
# A sustained Claude API 429 (the account's weekly usage limit exhausted
# mid-window, 2026-09-11/12) produced 542 Test-stage legs on one issue over
# 12h18m — every leg died at zero turns/zero tokens. Each death is correctly
# classified `environmental` by `coord.reconcile.propagate_smoke_terminal_
# failure` (#1605) and cleared back to `test_state=None` so the row isn't
# charged against the work-failure budget — right for a genuine blip, but
# that clear was UNCONDITIONAL, so `dispatch_pending_smoke` picked the row
# straight back up on the very next tick and re-dispatched into the same
# exhausted budget, forever. Nothing ever stopped it; the window resetting on
# its own is what ended the incident.
#
# The fix mirrors `coord/drive.py`'s WORK-stage environmental retry budget
# (`_ENVIRONMENTAL_WORK_RETRY_BUDGET`, #2360): "environmental" means "don't
# spend the WORK-failure budget on the provider's fault", never "retry
# infinitely". Same shape as the mute-leg budget just above — a marker +
# tally embedded in `test_reason`, the one field that survives across
# Test-stage legs — because it is the same problem: bound a retry that a
# naive re-dispatch treats as free.
#
# #3315 review: this is `coord.failure_class.ENVIRONMENTAL_RETRY_BUDGET`
# under a local name, not a second independently-tuned literal — smoke.py
# already has no reason to depend on `coord.drive` (nothing else here does),
# but it — like `coord.drive` — already depends on `coord.failure_class` for
# the environmental/work classification itself, so that leaf module is where
# the ONE shared number belongs. Importing it directly here (rather than
# threading it through every caller as a parameter) keeps this module's
# `_dispatch_smoke_single_leg`/`_dispatch_smoke_fanout` display text able to
# name the budget without a `coord.reconcile` round-trip.
ENVIRONMENTAL_SMOKE_RETRY_BUDGET = ENVIRONMENTAL_RETRY_BUDGET

#: The marker left in the parent work row's ``test_reason`` when an
#: environmental Test-stage death (#1605) is cleared for automatic
#: re-dispatch. Suffixed with `` xN`` from the second CONSECUTIVE leg on,
#: exactly like :data:`NO_SMOKE_VERDICT_MARKER` — see :func:`environmental_
#: smoke_tally`.
ENVIRONMENTAL_SMOKE_MARKER = "environmental-retry (#3315)"

#: Matches the marker with or without its `` xN`` tally — mirrors
#: :data:`_MUTE_TALLY_RE`.
_ENV_RETRY_TALLY_RE = re.compile(
    re.escape(ENVIRONMENTAL_SMOKE_MARKER) + r"(?:\s*x\s*(\d+))?", re.IGNORECASE
)


def environmental_smoke_legs(test_reason: str | None) -> int:
    """How many CONSECUTIVE environmental Test-stage deaths *test_reason*
    records (0 if none) — the reader half of the #3315 budget, mirroring
    :func:`mute_smoke_legs`.

    Any write that is NOT an environmental-death clear (a mute-leg record, a
    real pass/fail verdict, a fresh dispatch's plain "running" stamp) does not
    carry this marker, so the tally naturally resets to 0 the moment the row
    stops dying environmentally — exactly the behaviour the #3315 budget
    needs: only *consecutive* environmental deaths count against it.
    """
    if not test_reason:
        return 0
    match = _ENV_RETRY_TALLY_RE.search(test_reason)
    if match is None:
        return 0
    raw = match.group(1)
    if raw is None:
        return 1
    try:
        return max(1, int(raw))
    except ValueError:  # pragma: no cover — regex only matches digits
        return 1


def environmental_smoke_tally(count: int) -> str:
    """The marker for *count* consecutive environmental Test-stage deaths —
    mirrors :func:`mute_smoke_tally`."""
    if count <= 1:
        return ENVIRONMENTAL_SMOKE_MARKER
    return f"{ENVIRONMENTAL_SMOKE_MARKER} x{count}"


def environmental_smoke_tally_reset(test_reason: str | None) -> str:
    """*test_reason* with any #3315 environmental-tally marker (and its
    `` xN`` suffix) removed, trailing whitespace trimmed.

    Every OTHER writer of this tally (`_dispatch_smoke_single_leg`,
    `coord.reconcile.propagate_smoke_terminal_failure`'s single-leg branch)
    reconstructs its whole `test_reason` from scratch each time, so the old
    marker is simply never carried into the new string — no stripping
    needed. The #3182 fan-out PARENT row is the one exception: its
    `test_reason` starts with the `[[smoke-fanout:...]]` manifest
    `_parse_fanout_manifest`/`finalize_smoke_fanout` need to find every
    sibling leg again, so a re-stamp there must APPEND the updated tally
    onto that existing text rather than replacing it wholesale — and without
    this, repeated appends would pile up a duplicate marker per death
    instead of one running count.
    """
    if not test_reason:
        return ""
    return _ENV_RETRY_TALLY_RE.sub("", test_reason).rstrip()


# ── Abandoned-background Test-stage retries (#3737) ─────────────────────────
#
# A Test-stage leg that ends its one-shot turn with the smoke command still
# running in the background — session terminated, no `SMOKE:` marker printed
# — is an infra abort (the worker backgrounded a long build past its own
# turn and never came back to report an outcome), not a genuinely mute
# suite. `coord.notify._record_smoke_verdict` detects the hand-off
# (`coord.review.detect_abandoned_background_leg`) and clears the leg for an
# automatic re-dispatch without charging `MUTE_SMOKE_LEG_BUDGET` — but that
# clear still needs its OWN bounded budget (below), for exactly the #2272/
# #3315 reason: a cause the system cannot diagnose must still be a cause the
# system stops paying for. Co-located here with `NO_SMOKE_VERDICT_MARKER`/
# `ENVIRONMENTAL_SMOKE_MARKER` — not in `coord.notify`, where this used to
# live — because `_dispatch_smoke_single_leg`'s `running` stamp just below is
# the SAME writer that has to carry `mute_smoke_legs`/`environmental_smoke_
# legs` forward across its own re-dispatch, and a marker read by that writer
# but defined in a different module is exactly how the #2272 defect (the
# tally erased by the very retry it existed to count) happened in the first
# place.

#: The marker left in the parent work row's ``test_reason`` when a Test-stage
#: leg is cleared for re-dispatch because it ended with the smoke command
#: still backgrounded, rather than because the suite was genuinely mute.
#: Suffixed with `` xN`` from the second CONSECUTIVE leg on, mirroring
#: :func:`mute_smoke_tally`.
ABANDONED_BACKGROUND_SMOKE_MARKER = "abandoned-background (#3737)"

#: Bounded separately from `MUTE_SMOKE_LEG_BUDGET` — a direct "run it
#: synchronously" re-dispatch instruction is more likely to self-heal than a
#: genuinely silent suite, so it gets a little more room, but a cause the
#: system cannot diagnose must still be a cause the system stops paying for
#: (#3315's own rationale, applied here to a different cause).
ABANDONED_BACKGROUND_SMOKE_BUDGET = 3

#: Matches the marker with or without its `` xN`` tally — mirrors
#: :data:`_MUTE_TALLY_RE`.
_ABANDONED_BACKGROUND_TALLY_RE = re.compile(
    re.escape(ABANDONED_BACKGROUND_SMOKE_MARKER) + r"(?:\s*x\s*(\d+))?",
    re.IGNORECASE,
)


def abandoned_background_smoke_legs(test_reason: str | None) -> int:
    """How many CONSECUTIVE Test-stage legs in a row ended with the #3737
    abandoned-background hand-off (0 if none) — mirrors
    :func:`mute_smoke_legs`."""
    if not test_reason:
        return 0
    match = _ABANDONED_BACKGROUND_TALLY_RE.search(test_reason)
    if match is None:
        return 0
    raw = match.group(1)
    if raw is None:
        return 1
    try:
        return max(1, int(raw))
    except ValueError:  # pragma: no cover — regex only matches digits
        return 1


def abandoned_background_smoke_tally(count: int) -> str:
    """The marker for *count* consecutive abandoned-background legs — mirrors
    :func:`mute_smoke_tally`."""
    if count <= 1:
        return ABANDONED_BACKGROUND_SMOKE_MARKER
    return f"{ABANDONED_BACKGROUND_SMOKE_MARKER} x{count}"


# ── Worktree-collision Test-stage deferrals (#4537) ─────────────────────────
#
# A Test leg refused before it ever started because a SIBLING assignment
# still holds the branch's worktree (`coord.agent`'s #3670/#3912 refusal,
# classified by `coord.failure_class.classify_failure` as
# `KIND_WORKTREE_COLLISION`, #4536) is temporary: it clears on its own the
# instant the named holder assignment finishes. Before this, incident 1
# (claude-coordinator#4513) showed three such refusals read as silent #1605
# deaths and burn the WHOLE `ENVIRONMENTAL_SMOKE_RETRY_BUDGET`, parking the
# row `TEST_STATE_BLOCKED` on a collision that had, by the time anyone
# looked, already cleared.
#
# This marker — unlike `ENVIRONMENTAL_SMOKE_MARKER`/`ABANDONED_BACKGROUND_
# SMOKE_MARKER` above — carries no `xN` tally and spends no budget at all:
# `coord.reconcile.propagate_smoke_terminal_failure` clears the leg's row to
# `test_state=None` every time, unconditionally, and the holder's own id +
# the moment the wait started ride along in `test_reason` so
# `_worktree_collision_holder_outstanding` (used by
# :func:`dispatch_pending_smoke`) can defer re-dispatch until the board
# shows that holder terminal — or, failing that, until the bounded wait
# below elapses, mirroring `_work_completion_outstanding`'s own "dispatch
# once the real condition resolves, or once the bounded wait expires, never
# wait forever" shape.

#: The marker left in a Test-stage leg's own `test_reason` when it is
#: cleared for deferred re-dispatch because a sibling assignment still
#: holds the branch's worktree.
WORKTREE_COLLISION_SMOKE_MARKER = "worktree-collision (#4537)"

#: Matches the marker together with the holder's assignment id and the
#: epoch timestamp the wait started at — e.g. ``"worktree-collision
#: (#4537): waiting on assignment 'abc123' since 1798700000"``. The holder
#: id is whatever `coord.failure_class`'s own collision regex extracted
#: (an opaque token, never containing a quote), so a bare `[^']+` capture
#: is exact, not a heuristic.
_WORKTREE_COLLISION_SMOKE_RE = re.compile(
    re.escape(WORKTREE_COLLISION_SMOKE_MARKER)
    + r": waiting on assignment '(?P<holder>[^']+)' since (?P<since>[0-9.]+)",
)


def worktree_collision_smoke_reason(holder: str, *, now: float) -> str:
    """The `test_reason` to record for a Test-stage leg refused by a
    worktree collision with still-live assignment *holder*, stamped with
    *now* so :func:`_worktree_collision_holder_outstanding` can bound how
    long it defers re-dispatch."""
    return (
        f"{WORKTREE_COLLISION_SMOKE_MARKER}: waiting on assignment "
        f"{holder!r} since {now:.0f} — blocked by a sibling assignment that "
        "still holds this branch's worktree (#3670/#3912); deferred for "
        "automatic re-dispatch once it finishes, not counted against the "
        "Test-stage environmental-retry budget (#3315)."
    )


def worktree_collision_smoke_wait(
    test_reason: str | None,
) -> tuple[str | None, float | None]:
    """The ``(holder, since)`` pair :func:`worktree_collision_smoke_reason`
    embedded in *test_reason*, or ``(None, None)`` when it carries no
    worktree-collision deferral at all."""
    if not test_reason:
        return None, None
    match = _WORKTREE_COLLISION_SMOKE_RE.search(test_reason)
    if match is None:
        return None, None
    try:
        since = float(match.group("since"))
    except ValueError:  # pragma: no cover — regex only matches digits/dot
        since = None
    return match.group("holder"), since


#: #4537: the safety-net ceiling on how long a deferred leg waits on a
#: board-reported-live holder before dispatching anyway. Not the ordinary
#: case — the holder finishing (or the board already showing it terminal)
#: is what normally ends the wait, often in minutes — this bound exists
#: only so a holder whose liveness the board itself misreports (a stale
#: `active` entry, a crashed `_reap` thread — the #4536 incident-2 root
#: cause that fix hardens against, but "hardens against" is not "can never
#: recur") cannot strand the row forever. Generous on purpose: incident 1's
#: genuine holder ran for ~41 minutes, so a short bound would cut off a
#: perfectly ordinary wait.
WORKTREE_COLLISION_SMOKE_WAIT_SECONDS = 3600.0


def _worktree_collision_holder_outstanding(
    completed: Assignment,
    board: Board,
    *,
    now: float,
) -> str | None:
    """Why *completed* — a Test-stage leg cleared back to `test_state=None`
    by a worktree-collision deferral (#4537) — must NOT be re-dispatched
    just yet, or ``None`` when it may proceed.

    Mirrors :func:`_work_completion_outstanding`'s shape: returns a short,
    log-ready reason while the named holder is still live on *board* AND
    the bounded wait hasn't elapsed; ``None`` the moment EITHER condition
    flips, so a holder the board can no longer find at all (finished,
    reaped, or never on this board in the first place) never blocks a
    retry.
    """
    holder, since = worktree_collision_smoke_wait(completed.test_reason)
    if holder is None:
        return None
    from coord.dao import TERMINAL_STATUSES  # noqa: PLC0415

    holder_row = board.find_by_id(holder)
    holder_live = holder_row is not None and holder_row.status not in TERMINAL_STATUSES
    if not holder_live:
        return None
    if since is not None and (now - since) >= WORKTREE_COLLISION_SMOKE_WAIT_SECONDS:
        return None
    return (
        f"deferred by a worktree collision with still-live assignment "
        f"{holder!r}, which holds this branch's worktree (#3670/#3912/"
        "#4537) — waiting for it to finish before retrying"
    )


# ── Low-load fan-out smoke timeouts: no fix leg, one bigger retry (#4301) ───
#
# #4130 already classifies ANY Test-stage timeout-under-load
# (`coord.agent.format_timeout_load_note`'s "(host load at kill: ...)"
# suffix, folded into `test_reason` by `coord.notify`'s "headless smoke:
# {reason}" headline) as infra for `coord.drive._decide_test`'s
# triage-first routing — deliberately WITHOUT consulting the load figure at
# all, because a kill for hitting the wall-clock budget is infra regardless
# of how busy the host happened to be. That is still right for an ordinary
# single-leg Test stage.
#
# A #3182 capability-partition FAN-OUT is a different shape: quadraui#3193
# (PR#3219) and quadraui#3227 (PR#3230) each had their macOS leg alone time
# out — at a LOW 1-minute load, well under one per core — while every
# sibling leg (gtk+windows) passed and PR CI was green. The macOS stage
# legitimately takes ~18 minutes before clippy/check/doc even start, so
# #4130's own same-timeout retry (`coord diagnose --stage test --reset`,
# bounded by `max_work_retries`) just timed out again every time, exhausted
# that budget, and fell through to an ordinary `coord fix` round on a
# branch with nothing to fix — twice in one night, each time blocking every
# downstream quadraui row behind the fix-round ceiling.
#
# Scoped deliberately to the shape the incidents actually showed: EVERY
# failing leg in the fold is an infra timeout (:func:`infra_timeout_leg`
# below) AND at least one sibling leg passed. Anything that function cannot
# confirm — no timeout-kill shape at all, a load at/above its generous
# ceiling, or a stage that DID report a failure before the kill — is NOT
# this shape and falls straight through to the ordinary "failed" fold
# below, unchanged — #4130's existing behaviour the acceptance criteria ask
# to keep.
#
# #4321: `infra_timeout_leg` itself widens WHICH timeouts count past
# `low_load_timeout_leg`'s own narrow, load-only rule — see its own
# docstring just above `low_load_timeout_leg` for why a load-only ceiling
# stopped being enough once cargo's own build/test saturates every core.


def _parsed_timeout_kill_load(reason: str) -> tuple[float, int] | None:
    """``(load1, cores)`` parsed out of *reason*'s own
    ``coord.failure_triage._TIMEOUT_KILL_RE`` match — ``None`` for no match
    at all, or a load the host couldn't measure (``"unknown"``).

    The ONE place both :func:`low_load_timeout_leg` and
    :func:`infra_timeout_leg` pull the raw figures from (#2096) — neither
    keeps its own copy of the same regex-and-parse, so the two can never
    read the SAME marker text two different ways.
    """
    from coord.failure_triage import _TIMEOUT_KILL_RE  # noqa: PLC0415

    match = _TIMEOUT_KILL_RE.search(reason)
    if match is None or match.group(1) is None or match.group(2) is None:
        return None
    try:
        return float(match.group(1)), int(match.group(2))
    except ValueError:  # pragma: no cover — regex only matches digits
        return None


def low_load_timeout_leg(reason: str | None) -> tuple[float, int] | None:
    """``(load1, cores)`` when *reason* is a Test-stage leg's own ``"timed
    out ... (host load at kill: 1m=X, cores=Y)"`` marker AND that load was
    measured BELOW roughly one per core (#4301) — ``None`` for anything
    else: no match, an unmeasurable load (``"unknown"``), or a load at or
    above one per core, which leaves #4130's own unscoped handling in
    place.

    Reuses `coord.failure_triage`'s own ``_TIMEOUT_KILL_RE`` rather than a
    second, independently-tuned copy of the same pattern (#2096) — that
    module already owns "does this text describe a wall-clock-timeout
    kill"; this only adds the extra load-magnitude question #4130
    deliberately does not ask.
    """
    if not reason:
        return None
    parsed = _parsed_timeout_kill_load(reason)
    if parsed is None:
        return None
    load1, cores = parsed
    if cores <= 0 or load1 >= cores:
        return None
    return load1, cores


#: #4321: a Rust smoke's own `cargo test`/`clippy` saturates every core for
#: the whole run, so a genuine wall-clock timeout on a cargo repo routinely
#: measures load AT or ABOVE one per core — :func:`low_load_timeout_leg`'s
#: own ceiling — even though nothing is actually broken. That makes the
#: low-load rule almost never fire for exactly the repos #4301 was written
#: for, and the branch falls through to an ordinary `coord fix` round with
#: nothing to fix (quadraui#3241). Widening the LOAD ceiling alone would
#: risk calling a genuinely contended host "infra" on no evidence at all,
#: so :func:`infra_timeout_leg` widens the SIGNAL instead: a load up to
#: :data:`INFRA_TIMEOUT_LOAD_CEILING_MULTIPLIER` x the core count is also
#: infra, but only when the leg's own stored smoke log positively shows no
#: stage ever printed a verdict — no `FAILED STAGES` summary, no per-stage
#: cargo/pytest failure marker
#: (:func:`coord.failure_evidence.extract_failure_evidence`). A stage that
#: DID report a failure before the kill is a real, timing-adjacent failure,
#: never infra, regardless of how low the load was. The stored log is
#: itself truncated (twice — see :func:`_leg_test_output`), so "no failure
#: found in it" only counts when the log shows no sign of having been cut;
#: see :func:`_log_shows_truncation`.
INFRA_TIMEOUT_LOAD_CEILING_MULTIPLIER = 2

#: #4321: the exact marker substrings the two truncation layers between a
#: plain-runner timeout's full output and the leg's stored
#: `test_output/<leg_id>.txt` file splice in when they cut the text —
#: `coord.agent._tail_text`'s head+tail splice (`"...[truncated, "`) and
#: `coord.revalidate._tail`'s tail-only cut (`"…(truncated)…"`), the one
#: `coord.progress._extract_smoke_verdict_from_text` re-applies on top.
#: Either one present means the text :func:`infra_timeout_leg` is reading
#: is NOT the full log, so "no failed stage found in it" is not the same
#: claim as "no stage failed" — the real failure may simply have scrolled
#: out of whichever slice survived.
_TRUNCATION_MARKERS = ("…(truncated)…", "[truncated,")


def _log_shows_truncation(log: str) -> bool:
    """`True` when *log* carries either of :data:`_TRUNCATION_MARKERS` —
    i.e. the stored smoke log has had its own text actually cut, so a
    "no failure found" read of it cannot be trusted to mean "no stage
    failed" (#4321).
    """
    return any(marker in log for marker in _TRUNCATION_MARKERS)


def infra_timeout_leg(reason: str | None, log: str | None) -> tuple[float, int] | None:
    """``(load1, cores)`` when *reason*/*log* together prove a Test-stage
    leg's timeout was infra (#4321) — strictly a SUPERSET of
    :func:`low_load_timeout_leg`'s own narrower, load-only verdict, never a
    narrower one: whatever that function already grants, this grants too,
    with no *log* required.

    Beyond that floor, a load up to
    :data:`INFRA_TIMEOUT_LOAD_CEILING_MULTIPLIER` x the core count is ALSO
    infra, but only when *log* is non-empty, shows no sign of having been
    truncated (:func:`_log_shows_truncation`), and
    :func:`coord.failure_evidence.extract_failure_evidence` finds no
    ``failed_stages`` in it — i.e. the command was killed before any stage
    ever reported a verdict, success or failure. No *log* (never persisted,
    or a read failure) answers nothing either way and must never silently
    take the permissive branch (#2096) — it degrades to exactly
    :func:`low_load_timeout_leg`'s own verdict, nothing more. A *log* that
    HAS been truncated is the same "answers nothing" case: the real
    failure may have been cut away, so this fails closed (not infra)
    rather than trusting an absence it can't actually see.
    """
    narrow = low_load_timeout_leg(reason)
    if narrow is not None:
        return narrow
    if not reason or not log:
        return None
    parsed = _parsed_timeout_kill_load(reason)
    if parsed is None:
        return None
    load1, cores = parsed
    if cores <= 0 or load1 >= INFRA_TIMEOUT_LOAD_CEILING_MULTIPLIER * cores:
        return None
    if _log_shows_truncation(log):
        return None
    from coord.failure_evidence import extract_failure_evidence  # noqa: PLC0415

    evidence = extract_failure_evidence(log)
    if evidence.failed_stages or evidence.signals.test_assertion or evidence.signals.compile_error:
        return None
    return load1, cores


#: Marker embedded in the #3182 fan-out PARENT's own ``test_reason``, naming
#: every capability-set tag (``"+".join(sorted(caps))``, e.g. ``"macos"``)
#: that has already spent its ONE #4301 low-load-timeout retry at the
#: current head. Read back by :func:`smoke_timeout_retried_capability_sets`
#: — consulted by ``_dispatch_smoke_fanout`` to double that partition's own
#: timeout on the retry it grants, and by :func:`finalize_smoke_fanout` to
#: tell a first low-load timeout (worth one retry) from a second one at the
#: same head (worth recording as ``skipped``, never a fix round).
SMOKE_TIMEOUT_RETRY_MARKER = "low-load-timeout-retry (#4301)"

#: Exactly one retry per capability set per head — a structural mismatch
#: (the stage genuinely does not fit the timeout even on a warm target)
#: must stop retrying and park, not retry forever on the operator's behalf
#: (the same "a cause the system cannot diagnose must still be a cause the
#: system stops paying for" discipline #3315/#3737 already apply).
SMOKE_TIMEOUT_RETRY_BUDGET = 1

#: How much larger the retried partition's own Test-stage timeout gets —
#: "for example 2x" per the acceptance criteria.
SMOKE_TIMEOUT_RETRY_MULTIPLIER = 2

#: Matches :data:`SMOKE_TIMEOUT_RETRY_MARKER` plus its bracketed, comma-
#: separated list of already-retried capability-set tags.
_SMOKE_TIMEOUT_RETRY_RE = re.compile(
    re.escape(SMOKE_TIMEOUT_RETRY_MARKER) + r"\[([^\]]*)\]", re.IGNORECASE,
)


def smoke_timeout_retried_capability_sets(test_reason: str | None) -> frozenset[str]:
    """Which capability-set tags already spent their #4301 one-shot
    low-load-timeout retry, per *test_reason* (the fan-out PARENT's own
    field) — empty when none have, including a bare/absent *test_reason*.
    """
    if not test_reason:
        return frozenset()
    match = _SMOKE_TIMEOUT_RETRY_RE.search(test_reason)
    if match is None:
        return frozenset()
    return frozenset(tag for tag in match.group(1).split(",") if tag)


def smoke_timeout_retry_marker(tags: Iterable[str]) -> str:
    """The marker naming the already-retried capability-set *tags*."""
    return f"{SMOKE_TIMEOUT_RETRY_MARKER}[{','.join(sorted(set(tags)))}]"


#: Marker embedded in the #3182 fan-out PARENT's own ``test_reason`` when
#: :func:`finalize_smoke_fanout` parks the aggregate at ``skipped`` after a
#: SECOND low-load timeout on the same capability set(s) at the same head
#: (#4301) — read back by :func:`smoke_timeout_green_cause` so
#: ``coord.board_doctor`` can tell this terminal shape apart from any other
#: ``skipped`` verdict without re-deriving the #4301 wording itself (one
#: question, one answer, #2096).
SMOKE_TIMEOUT_SKIPPED_MARKER = "smoke-timeout-skipped (#4301)"


def smoke_timeout_green_cause(
    test_state: str | None, test_reason: str | None,
) -> bool:
    """Is *test_state*/*test_reason* this row's own #4301 terminal shape —
    a fan-out whose only red was a low-load timeout, parked at ``skipped``
    after spending its one retry, with every sibling leg green?

    The ONE question `coord.board_doctor`'s own ``smoke-timeout-green``
    reclassifier asks before recommending a position-0 requeue instead of
    the ordinary alert — answered here, from the SAME marker
    :func:`finalize_smoke_fanout` stamps, rather than a second,
    independently-tuned string match on worker-facing prose.
    """
    if test_state != "skipped" or not test_reason:
        return False
    return SMOKE_TIMEOUT_SKIPPED_MARKER in test_reason


# ── Board-doctor smoke-requeue retries (#3810) ──────────────────────────────
#
# `coord.board_doctor`'s unattended sweep re-dispatches a work row parked at
# the #2272 mute-leg budget (`MUTE_SMOKE_LEG_BUDGET`) instead of leaving it
# for a human (`coord.board_doctor_permissions.sweep_smoke_requeue`). A marker
# embedded in `test_reason` — the shape #3315/#3737 below use — does not
# survive here: the very next mute leg's `coord.notify._record_smoke_verdict`
# write OVERWRITES `test_reason` wholesale with nothing but its own
# `mute_smoke_tally`, discarding anything else that was there. So the
# requeue budget is tracked in `board_meta` instead
# (`coord.state.record_board_doctor_smoke_requeue` /
# `coord.state.board_doctor_smoke_requeue_count`), keyed by assignment id —
# nothing this module or `coord.notify` writes touches that table.
#: How many times board-doctor may requeue the SAME assignment off a #2272
#: mute-leg park before refusing and letting its convergence counter
#: escalate instead. Separate from `MUTE_SMOKE_LEG_BUDGET` — this bounds
#: board-doctor's own retry of an already-exhausted budget, not the mute
#: legs themselves.
BOARD_DOCTOR_REQUEUE_BUDGET = 2


#: Soft (transient) unroutable reports already logged this process, keyed by
#: ``(assignment_id, message)``. Transient conditions — a machine that is
#: merely unreachable right now — are left re-dispatchable so the stage
#: self-heals on a later tick; this memo is what stops the retry from also
#: re-logging every 30 s (#1672). Bounded so a long-lived daemon can't grow it
#: without limit.
_SOFT_REPORTS_SEEN: set[tuple[str, str]] = set()
_SOFT_REPORTS_MAX = 512


@dataclass
class SmokeAttempt:
    """One machine `dispatch_smoke` tried and could not use (#1672)."""

    machine_name: str
    reason: str
    #: True when the reason is expected to clear without operator action (a
    #: connectivity blip, or a load snapshot over the configured
    #: `max_load_per_core` multiple). False for durable faults — an explicit
    #: `/health` probe contradiction (#1570 D) or a missing `repo_paths`
    #: entry — which stay broken until somebody fixes the machine or the
    #: config.
    transient: bool = False

    def describe(self) -> str:
        return f"{self.machine_name}: {self.reason}"


def _describe_cordoned_capable(names: list[str]) -> str:
    """Human detail for cordoned machine *names* — ``"name (cordoned:
    draining for v0.5.598)"`` pairs, so the operator-facing reason names the
    cordon's own `reason`/`target_version` instead of leaving a release
    cordon reading like an indistinguishable `coord pause` (#3599 review).

    Display only: a failure to read the cordon store degrades to the bare
    name, never raises, and never affects the dispatch decision itself —
    that was already made by the caller before this is reached.
    """
    if not names:
        return ""
    try:
        from coord.machine_pause import cordons  # noqa: PLC0415

        records = cordons()
    except Exception:  # noqa: BLE001 — display only, never block on this
        records = {}
    parts = []
    for name in names:
        record = records.get(name)
        describe = getattr(record, "describe", None)
        parts.append(f"{name} ({describe()})" if callable(describe) else name)
    return ", ".join(parts)


def _transient_attempts_all_host_unreachable(
    attempts: list[SmokeAttempt],
) -> list[str] | None:
    """Machine names for every TRANSIENT attempt in *attempts* whose own
    #4303 unreachable streak (:func:`coord.reconcile.machine_unreachable_
    minutes`) has crossed :data:`coord.reconcile.HOST_UNREACHABLE_LOST_
    MINUTES` — or ``None`` when there were no transient attempts at all, or
    at least one hasn't (a genuine connectivity blip, still worth waiting
    out rather than parking).

    Reuses the exact same streak `coord.reconcile.reconcile_completed_
    assignments` tracks for its own ``lost`` reap (#2096: "one question,
    one answer") — this is the Test-stage side of the identical question
    "has this machine been unreachable long enough to stop waiting on it".
    """
    from coord.reconcile import (  # noqa: PLC0415
        HOST_UNREACHABLE_LOST_MINUTES,
        machine_unreachable_minutes,
    )

    transient_names = [a.machine_name for a in attempts if a.transient]
    if not transient_names:
        return None
    for name in transient_names:
        minutes = machine_unreachable_minutes(name)
        if minutes is None or minutes < HOST_UNREACHABLE_LOST_MINUTES:
            return None
    return transient_names


def _report_unroutable_smoke(
    completed: Assignment,
    required_caps: list[str],
    attempts: list[SmokeAttempt],
    *,
    paused_capable: list[str] | None = None,
    cordon_only_capable: list[str] | None = None,
    busy_capable: list[str] | None = None,
) -> None:
    """Report — once — that the Test stage has no machine it can run on.

    #3182: this used to also carry a *partition_hint* — the flat union of
    matched rules' capabilities is unroutable, but
    :func:`partition_capability_requirements` shows the SAME rules would be
    individually routable, split across more than one machine. That is now a
    REAL fan-out (see :func:`_dispatch_smoke_fanout`), not a diagnosis on a
    stuck flat union — a diff whose partitions are all individually routable
    dispatches a leg to each and never reaches this function for that reason
    anymore. What DOES still reach here per-partition is the ordinary
    "tried every capability-matched candidate, none worked" dead end (the
    *attempts*-driven branches below), same as the single-leg path always
    had; :func:`_report_unroutable_partitions` covers the OTHER, static case
    — a capability set no configured machine declares AT ALL, which is a
    config error no amount of splitting into more legs fixes.

    #1672/#1678: the old code logged a WARNING and returned. Nothing was
    written anywhere the TUI, `coord gates` or the board could show it, and
    the daemon re-ran the identical refusal every 30 s forever. The Test stage
    simply never started and the only trace was `journalctl` on the daemon
    host — the #1616 failure shape again: the pipeline stops and the product
    says nothing.

    Three outcomes, split on whether the condition can clear by itself:

    * **Durable** (every candidate hard-refused, there were no candidates at
      all, or every capability-matched candidate was explicitly
      paused/quiet-covered — see *paused_capable*) — record
      ``test_state=TEST_STATE_BLOCKED`` with the full reason on the parent
      work row. That is board state: `coord gates` prints it, the TUI reads
      it off the row, and `record_test_verdict` writes an ``test_blocked``
      audit row. It also ends the spin, because `dispatch_pending_smoke`
      skips rows that already carry a verdict — the escalation happens
      once, not every tick.
    * **Transient-connectivity** (at least one candidate failed only on
      connectivity) — do NOT poison the row. A machine that is rebooting
      comes back, and marking the row blocked would demand a manual
      `coord diagnose --reset` for what the next tick would have fixed for
      free. Log it once per process instead, and leave the row
      re-dispatchable.
    * **Transient-cordon** (#3599 — see *cordon_only_capable*): every
      capable candidate was filtered SOLELY by an active release cordon,
      with no explicit pause and no quiet-hours window in the mix. A cordon
      is this fleet's own bounded drain mechanism (it expires, or is lifted
      the moment the roll lands) — unlike an explicit pause, it is not an
      operator decision that needs a human to undo. Durably blocking here
      would wedge the row until a manual `coord diagnose --stage test
      --reset`, converting the TTL-bounded cordon wait into an unbounded
      one — exactly the #3599 failure this carve-out closes. Logged once
      and left re-dispatchable, same as transient-connectivity.
    * **Transient-busy** (#3692 — see *busy_capable*): every capable,
      unpaused candidate was filtered SOLELY by the #3673 cargo-heavy
      concurrency cap — it is merely busy, not missing. The cap is a
      snapshot of in-flight legs, not an operator decision, and clears
      itself the moment one of those legs finishes; durably blocking here
      would wedge the row on a `coord diagnose --reset` for what the very
      next tick would have resolved for free. Logged once and left
      re-dispatchable, same as transient-cordon.

    *paused_capable* (#2636): machine names that matched capability but were
    filtered out of `rank_smoke_machines`'s ranking by `paused_set` — an
    explicit `coord pause`, a `quiet_hours` window, or (#3599) a release
    cordon — before `dispatch_smoke` ever got to try them, so `attempts` is
    empty for a reason that has nothing to do with capability. Naming that
    here keeps the recorded reason from reading as "no capable machine"
    while capable machines are sitting right there, merely unavailable
    right now — #1678's failure mode by a different route.

    *cordon_only_capable* (#3599): the subset of *paused_capable* whose SOLE
    reason for being filtered is an active release cordon — i.e. none of
    them are also in `follow_on_paused_set()` (explicit pause ∪ quiet
    hours). When this is a non-empty subset of *paused_capable* that covers
    it entirely, the whole dead end is attributable to the cordon alone and
    is treated as transient (see above). When it is a STRICT subset (some
    capable machines are cordoned, others genuinely paused/quiet), the
    durable branch still applies — lifting the cordon alone would not make
    the row dispatchable, so a human still needs to look at the
    non-cordoned ones.

    *busy_capable* (#3692): machine names that matched capability, are NOT
    in `paused_set`, yet were still filtered out of `rank_smoke_machines`'s
    ranking because `machine_over_cargo_heavy_cap` says they are at their
    #3673 cargo-heavy concurrency cap. Disjoint from *paused_capable* by
    construction (the busy check only runs over machines already excluded
    from pause) — when non-empty it is treated as transient, same as a
    cordon-only dead end, since a load snapshot that will shift on its own
    is not grounds to demand a manual `coord diagnose --reset`.

    Never raises: a board-write failure must not take the caller down.
    """
    transient = any(a.transient for a in attempts)
    cordon_only_capable = cordon_only_capable or []
    cordon_fully_explains = bool(paused_capable) and set(paused_capable) <= set(
        cordon_only_capable
    )
    caps = ", ".join(required_caps) if required_caps else "(none — any capable machine)"
    if paused_capable and cordon_fully_explains:
        message = (
            f"Test stage cannot be routed: every machine that declares "
            f"capability [{caps}] for repo {completed.repo_name!r} is "
            f"cordoned for a release right now: "
            f"{_describe_cordoned_capable(cordon_only_capable)}. (#3599)"
        )
    elif paused_capable:
        # #3599 non-blocking review note: keep the pre-existing substring
        # ("paused or inside its quiet-hours window right now") byte-for-
        # byte so this stays backward compatible with #2636's own test —
        # only APPEND the cordon detail, parenthetically, when some (but
        # not all — see `cordon_fully_explains` above) of the capable
        # machines are cordoned rather than paused/quiet.
        cordon_note = (
            f" (cordoned for a release: {_describe_cordoned_capable(cordon_only_capable)})"
            if cordon_only_capable
            else ""
        )
        message = (
            f"Test stage cannot be routed: every machine that declares "
            f"capability [{caps}] for repo {completed.repo_name!r} is "
            f"paused or inside its quiet-hours window right now: "
            f"{', '.join(paused_capable)}{cordon_note}. (#2636)"
        )
    elif busy_capable:
        message = (
            f"Test stage cannot be routed: every machine that declares "
            f"capability [{caps}] for repo {completed.repo_name!r} is at its "
            f"cargo-heavy concurrency cap right now: "
            f"{', '.join(busy_capable)}. (#3673)"
        )
    elif attempts:
        message = (
            f"Test stage cannot be routed: every machine that declares "
            f"capability [{caps}] for repo {completed.repo_name!r} refused. "
            f"Tried {len(attempts)} — "
            + "; ".join(a.describe() for a in attempts)
            + "."
        )
    else:
        message = (
            f"Test stage cannot be routed: no configured machine declares "
            f"capability [{caps}] AND can build repo "
            f"{completed.repo_name!r} — the Test stage cannot run for this "
            f"completion until a capable machine is added."
        )

    def _log_once(level: int, text: str) -> None:
        """Log `text` at most once per (row, message) for this process.

        The board row is what normally makes the durable report fire once; a
        transient dead end deliberately does NOT write to the row (it must
        stay re-dispatchable), and a row with no assignment_id has nowhere to
        write at all — so both need this memo instead. Either way the daemon
        journal gets ONE line, never one every 30 s.
        """
        key = (completed.assignment_id or "", text)
        if key in _SOFT_REPORTS_SEEN:
            return
        if len(_SOFT_REPORTS_SEEN) >= _SOFT_REPORTS_MAX:
            _SOFT_REPORTS_SEEN.clear()
        _SOFT_REPORTS_SEEN.add(key)
        logger.log(
            level, "dispatch_smoke: %s#%s — %s",
            completed.repo_name, completed.issue_number, text,
        )

    if cordon_fully_explains:
        _log_once(
            logging.WARNING,
            f"{message} A release cordon is this fleet's own bounded drain "
            "mechanism, not an operator pause — leaving the row "
            "re-dispatchable; it retries once the cordon lifts or expires "
            "(#3599).",
        )
        return

    if busy_capable and not paused_capable:
        _log_once(
            logging.WARNING,
            f"{message} The cargo-heavy cap is a snapshot of in-flight work, "
            "not an operator decision — leaving the row re-dispatchable; it "
            "retries once a slot frees up (#3692).",
        )
        return

    if transient:
        unreachable_names = _transient_attempts_all_host_unreachable(attempts)
        if unreachable_names is None:
            _log_once(
                logging.WARNING,
                f"{message} Leaving the row re-dispatchable; a later tick "
                "retries. (#1672)",
            )
            return
        # #4303: every transient attempt is itself a sustained
        # host-unreachable machine — "a later tick retries" above is
        # pointless when the dead host answers exactly the same way every
        # time, so this falls through to the ordinary durable-park logic
        # below instead of returning early. The message carries the
        # `host-unreachable:` marker `coord.board_doctor`'s cause
        # classifier and `coord.reconcile.reconcile_late_agent_reports`'s
        # correction pass both key off (#2096: "one question, one answer").
        from coord.reconcile import (  # noqa: PLC0415
            HOST_UNREACHABLE_LOST_MINUTES,
            HOST_UNREACHABLE_REASON_MARKER,
        )

        message = (
            f"{message} {HOST_UNREACHABLE_REASON_MARKER}"
            f"{', '.join(sorted(set(unreachable_names)))} — every "
            "candidate that could still answer has failed `/status` "
            f"continuously for at least {HOST_UNREACHABLE_LOST_MINUTES:.0f} "
            "minutes (#4303)."
        )

    reason = (
        f"{message} Fix the machine (or add a capable one) and clear this "
        f"with `coord diagnose {completed.repo_name} "
        f"{completed.issue_number} --stage test --reset` to re-dispatch. "
        "(#1672)"
    )
    if completed.test_state == TEST_STATE_BLOCKED:
        return  # already recorded on the row — the report has been made
    if completed.assignment_id is None:
        # No row to write to (shouldn't happen for a board completion) — the
        # log is the only surface left, so at least don't repeat it forever.
        _log_once(logging.ERROR, reason)
        return
    logger.error(
        "dispatch_smoke: %s#%s — %s", completed.repo_name,
        completed.issue_number, reason,
    )
    try:
        from coord.state import record_test_verdict

        record_test_verdict(
            assignment_id=completed.assignment_id,
            test_state=TEST_STATE_BLOCKED,
            test_reason=reason,
        )
    except Exception:  # noqa: BLE001 — reporting must never break dispatch
        logger.exception(
            "dispatch_smoke: failed to record the blocked Test verdict for %s",
            completed.assignment_id,
        )
        return
    completed.test_state = TEST_STATE_BLOCKED
    completed.test_reason = reason


def _report_unroutable_partitions(
    completed: Assignment, unroutable: list[UnroutableCapability],
) -> None:
    """#3182: fail LOUDLY, at dispatch time, when a matched rule's own
    ``requires`` is a capability set NO configured machine declares at all.

    This is a `coordinator.yml` config error, never a routing puzzle — see
    :class:`UnroutableCapability`'s docstring: no amount of splitting into
    more legs makes an uninstalled capability appear. It is checked, and
    reported, BEFORE any partition is dispatched or any machine is tried —
    unlike :func:`_report_unroutable_smoke`, which covers the OTHER,
    per-partition case (every candidate that DOES declare the capability
    turned out to be unreachable/paused/refused at dispatch time).

    Recording ``test_state=blocked`` here (same terminal marker as every
    other unroutable report in this module) is what stops this from becoming
    the #1678 shape the issue calls out by name: a router that keeps
    re-trying the identical missing capability every 30s forever, with the
    Test stage never visibly moving. `dispatch_pending_smoke` skips any row
    already carrying a verdict, so this fires once.

    Never raises: a board-write failure must not take the caller down.
    """
    reason = (
        "Test stage cannot be routed (#3182): "
        + "; ".join(u.describe() for u in unroutable)
        + f". Add a machine that declares the missing capability, or adjust "
        f"smoke_tests.capability_rules, then clear this with `coord "
        f"diagnose {completed.repo_name} {completed.issue_number} --stage "
        "test --reset` to re-dispatch."
    )
    if completed.test_state == TEST_STATE_BLOCKED:
        return  # already recorded — the report has been made
    logger.error(
        "dispatch_smoke: %s#%s — %s", completed.repo_name,
        completed.issue_number, reason,
    )
    if completed.assignment_id is None:
        return
    try:
        from coord.state import record_test_verdict

        record_test_verdict(
            assignment_id=completed.assignment_id,
            test_state=TEST_STATE_BLOCKED,
            test_reason=reason,
        )
    except Exception:  # noqa: BLE001 — reporting must never break dispatch
        logger.exception(
            "dispatch_smoke: failed to record the blocked Test verdict for %s",
            completed.assignment_id,
        )
        return
    completed.test_state = TEST_STATE_BLOCKED
    completed.test_reason = reason


def _report_unconfigured_smoke_command(
    completed: Assignment, caps: list[str],
) -> None:
    """#3298: a capability-partition leg's own files resolve to NO smoke
    command at all — every source (`smoke_tests.capability_rules[].command`,
    `repos[].ci_command`, `smoke_tests.default_command`,
    `repos[].test_command`) came up empty for the files that put THIS
    partition on the board.

    A `coordinator.yml` config gap, never a routing puzzle — reported exactly
    like :func:`_report_unroutable_partitions`, but per partition and naming
    the capability set, so a misconfiguration on one platform (e.g. a repo
    whose `test_command` needs GTK, with a `macos` rule that carries no
    `command` override of its own) is never silently attributed to the whole
    fan-out — a sibling partition that DOES resolve a command still
    dispatches.

    Never raises: a board-write failure must not take the caller down.
    """
    caps_label = "+".join(caps) if caps else "(none)"
    reason = (
        f"Test stage cannot run capability-partition leg [{caps_label}] "
        f"(#3298): no smoke command is configured for repo "
        f"{completed.repo_name!r} for this partition's own files (checked "
        "smoke_tests.capability_rules[].command, repos[].ci_command, "
        "smoke_tests.default_command, and repos[].test_command). Configure "
        "one — e.g. a `command` on the capability_rules entry that created "
        "this partition — so it stops silently no-oping."
    )
    logger.warning(
        "dispatch_smoke: %s#%s — %s", completed.repo_name,
        completed.issue_number, reason,
    )
    if completed.test_state == TEST_STATE_BLOCKED:
        return  # already recorded — the report has been made
    if completed.assignment_id is None:
        return
    try:
        from coord.state import record_test_verdict

        record_test_verdict(
            assignment_id=completed.assignment_id,
            test_state=TEST_STATE_BLOCKED,
            test_reason=reason,
        )
    except Exception:  # noqa: BLE001 — reporting must never break dispatch
        logger.exception(
            "dispatch_smoke: failed to record the blocked Test verdict for %s",
            completed.assignment_id,
        )
        return
    completed.test_state = TEST_STATE_BLOCKED
    completed.test_reason = reason


# ── Dispatch ────────────────────────────────────────────────────────────────


PRLookup = Callable[..., dict | None]
DiffLookup = Callable[[str, str], list[str]]


def _walk_candidates_and_dispatch(
    candidates: list[SmokeMachineChoice],
    *,
    completed: Assignment,
    repo,
    required_caps: list[str],
    issue_title: str,
    build_briefing: Callable[[bool, list[str]], str],
    smoke_model_wire: str,
    http_client: httpx.Client | None,
    native_execution_capabilities: Iterable[str] = (),
    smoke_command: str | None = None,
    smoke_needs_judgement: bool = False,
    smoke_timeout_s: float | None = None,
    max_load_per_core: float | None = None,
) -> tuple[tuple[SmokeMachineChoice, str, dict] | None, list[SmokeAttempt]]:
    """Walk *candidates* best-first, probing then POSTing ``/assign`` — the
    #1672 full-candidate-list walk every smoke dispatch does. Returns the
    dispatched ``(choice, briefing, agent_response)`` (or ``None`` if every
    candidate was exhausted) and the `SmokeAttempt`\\ s burned getting there.

    *max_load_per_core* (#4130) skips a candidate whose live `/health` load
    reading is over this many times its CPU count (:func:`_load_probe_
    reason`) — a parallel cargo fan-out starving a cold target dir is
    exactly the shape that blew a sole-capability Test host's own timeout.
    `None` (the default) performs no such check, byte-for-byte the
    pre-#4130 behaviour.

    *build_briefing(is_worker, native_unverified)* builds the briefing for
    one candidate — a callback rather than a plain string because the
    briefing's "you are the worker machine" note (and, for a #3182 fan-out
    leg, whether it is told to self-record at all) depends on *which*
    candidate this is, and its #3455 native-verification caveat depends on
    whether THIS candidate declares native execution for every required
    capability in *native_execution_capabilities*
    (:func:`unverified_native_capabilities`).

    *smoke_command*/*smoke_needs_judgement* (#3673) ride along on the
    dispatch payload as `plain_runner`/`smoke_command`/`smoke_needs_
    judgement` — `coord.agent.AgentServer._spawn` reads them to decide
    whether to run *smoke_command* directly as a subprocess (no `claude -p`
    session) instead of the briefing-driven chat the SMOKE_SYSTEM_PROMPT
    above describes. `plain_runner` is unconditionally `True` on every
    dispatch this function makes — #3673's "make the Test stage a plain
    runner by default" policy. `smoke_needs_judgement` still rides along
    (GUI/real-host-driver specs, :func:`smoke_needs_judgement`) and is still
    read by this module's own dispatch bookkeeping, but #3736 removed its
    use in `_spawn` as a second gate: every `plain_runner` leg takes the
    subprocess path regardless, since `SMOKE_SYSTEM_PROMPT`'s chat path has
    no judgement logic of its own beyond polling the same command's exit
    code, and loses the Bash tool's 600s ceiling for nothing in return. The
    briefing text is sent either way so a plain-runner-ineligible agent (one
    whose `default_worker_command` predates #3673, or any OTHER assignment
    type reusing this wire shape) still gets a fully-formed `claude -p`
    session exactly as before.

    #3673 review round 1 (non-blocking, rollout-order dependency):
    `AssignmentSpec(**body)` (`coord.agent_app`'s `/assign` route) 400s on
    an unrecognized kwarg — every existing field on this payload already
    follows that discipline. Unlike an OPT-IN field, `plain_runner` rides
    on EVERY Test-stage dispatch this function makes, not a subset, so
    EVERY agent in the fleet must already recognize it (i.e. be deployed
    with #3673's `AssignmentSpec.plain_runner`/`smoke_command`/
    `smoke_needs_judgement`/`smoke_timeout_s` fields) at or before the
    coordinator that runs this code — an agent still on a pre-#3673 build
    receiving this payload refuses the whole dispatch with a 400, not just
    falls back to the old briefing-driven chat for that one leg.

    Factored out of what used to be a single dispatch path so the #3182
    fan-out path (:func:`_dispatch_smoke_fanout`) cannot silently drift from
    the probe/POST handling the pre-existing single-leg path
    (:func:`_dispatch_smoke_single_leg`) already got right — the same
    reasoning `_rule_matches` was pulled out for.
    """
    attempts: list[SmokeAttempt] = []
    client = http_client or httpx
    for choice in candidates:
        overloaded = _load_probe_reason(
            choice.machine, max_load_per_core, http_client=http_client,
        )
        if overloaded is not None:
            # #4130: requeue rather than dispatch into a host that is
            # already too busy to finish within its own Test-stage
            # timeout. #1672: per-machine, so keep walking the candidate
            # list instead of ending the stage — transient, unlike the
            # #1570 D capability-probe refusal just below: this host is
            # perfectly eligible again the moment its load drops.
            logger.warning(
                "dispatch_smoke: skipping machine %s for %s#%s — %s. "
                "Trying the next capability-matched machine (#1672, #4130).",
                choice.machine.name, completed.repo_name,
                completed.issue_number, overloaded,
            )
            attempts.append(SmokeAttempt(
                machine_name=choice.machine.name, reason=overloaded,
                transient=True,
            ))
            continue

        if required_caps:
            unmet = _capability_probe_reasons(
                choice.machine, required_caps, http_client=http_client
            )
            if unmet:
                # #1570 D: the machine *claims* every required capability in
                # `coordinator.yml`, but its own `/health` probe (#1570 B)
                # says otherwise — refuse to route HERE rather than dispatch
                # a worker that fails 20 minutes in with a confusing,
                # unrelated error. #1672: that refusal is per-machine, so
                # keep walking the candidate list instead of ending the
                # stage. Durable, not transient — the probe disagrees until
                # somebody installs the tool.
                logger.warning(
                    "dispatch_smoke: skipping machine %s for %s#%s — its own "
                    "/health probe disagrees with its declared capabilities "
                    "%s — %s — refusing to route (#1570 D). Trying the next "
                    "capability-matched machine (#1672); run `coord doctor` "
                    "to check the fleet.",
                    choice.machine.name, completed.repo_name,
                    completed.issue_number, required_caps, unmet,
                )
                attempts.append(SmokeAttempt(
                    machine_name=choice.machine.name,
                    reason=(
                        f"/health probe contradicts its declared capabilities "
                        f"{required_caps} — {unmet} (#1570 D)"
                    ),
                ))
                continue

        repo_path = choice.machine.repo_path(completed.repo_name)
        if repo_path is None:
            logger.warning(
                "dispatch_smoke: skipping machine %s for %s#%s — it has no "
                "repo_paths entry for %r.",
                choice.machine.name, completed.repo_name,
                completed.issue_number, completed.repo_name,
            )
            attempts.append(SmokeAttempt(
                machine_name=choice.machine.name,
                reason=f"no repo_paths entry for {completed.repo_name!r}",
            ))
            continue

        native_unverified = unverified_native_capabilities(
            required_caps, choice.machine, native_execution_capabilities,
        )
        if native_unverified:
            # #3455: log it at dispatch time too — an operator watching the
            # daemon log sees this the moment it happens, not only when they
            # later read the transcript for a `pass` that turns out to carry
            # a caveat.
            native_labels = [
                native_execution_capability(c) for c in native_unverified
            ]
            logger.warning(
                "dispatch_smoke: %s#%s — machine %s declares %s but not %s "
                "— this leg's verdict will NOT be native-hardware-verified "
                "for %s (#3455). A WSL/cross-build host satisfies the bare "
                "capability without ever running the suite there natively. "
                "Declare %s on a genuinely native machine to make a `pass` "
                "here mean what it reads like.",
                completed.repo_name, completed.issue_number,
                choice.machine.name, native_unverified, native_labels,
                native_unverified, native_labels,
            )

        briefing = build_briefing(choice.is_worker, native_unverified)

        payload = {
            "repo_name": completed.repo_name,
            "repo_path": repo_path,
            "issue_number": completed.issue_number,
            "issue_title": issue_title,
            "briefing": briefing,
            "files_allowed": [],
            "files_forbidden": [],
            "pull_repos": [],
            "type": "smoke",
            "system_prompt": SMOKE_SYSTEM_PROMPT,
            "review_target": completed.branch,
            # #255: smoke checks out the worker's PR branch but the agent still
            # consults `branch` as the integration base.
            "branch": repo.default_branch or "main",
            # Tells `AgentServer._setup_worktree` exactly which branch to
            # check out — the same `target_branch` mechanism the auto-loop's
            # fix dispatch uses — rather than letting it derive a (possibly
            # non-matching) branch name from this leg's own `issue_title`.
            "target_branch": completed.branch,
            "model": smoke_model_wire,
            # #3673: plain-runner wiring — see this function's own docstring.
            "plain_runner": True,
            "smoke_command": smoke_command,
            "smoke_needs_judgement": smoke_needs_judgement,
            "smoke_timeout_s": float(smoke_timeout_s) if smoke_timeout_s else None,
        }
        # #4531: only send worker_plugins when the repo explicitly opted in
        # (`Repo.worker_plugins: true`) — older agents don't have this field
        # and will reject the payload with a 400. Every other repo relies on
        # `AssignmentSpec.worker_plugins`'s own `False` default, which
        # suppresses this Test leg's Claude Code plugins (incl. LSP), the
        # same as `coord.dispatch.dispatch`'s identical wiring for Work/Fix/
        # Review legs.
        if repo is not None and repo.worker_plugins:
            payload["worker_plugins"] = True

        url = f"http://{choice.machine.host}:{AGENT_PORT}/assign"
        try:
            resp = client.post(url, json=payload, timeout=ASSIGN_POST_TIMEOUT_SECS)
            resp.raise_for_status()
            agent_response = resp.json()
        except (httpx.HTTPError, httpx.TimeoutException) as exc:
            # #1672: TRANSIENT — the machine is capable and its probe agreed,
            # it just didn't answer. Try the next candidate, but if none is
            # left the row stays re-dispatchable rather than blocked: a
            # rebooting machine comes back, and poisoning the row would cost
            # an operator a manual reset for something the next tick fixes.
            logger.warning(
                "dispatch_smoke: POST /assign to %s for %s#%s failed (%s) — "
                "trying the next capability-matched machine (#1672).",
                choice.machine.name, completed.repo_name,
                completed.issue_number, exc,
            )
            attempts.append(SmokeAttempt(
                machine_name=choice.machine.name,
                reason=f"POST /assign failed — {exc}",
                transient=True,
            ))
            continue

        # #4303: a successful `/assign` is live proof the machine answers
        # right now — clear any unreachable streak so a later transient
        # blip doesn't reap/park against a since-recovered host's
        # hours-old `since` timestamp.
        from coord.reconcile import clear_machine_unreachable  # noqa: PLC0415

        clear_machine_unreachable(choice.machine.name)

        return (choice, briefing, agent_response), attempts

    return None, attempts


def dispatch_smoke(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    http_client: httpx.Client | None = None,
    diff_lookup: DiffLookup = _fetch_touched_files,
    now: float | None = None,
) -> Assignment | None:
    """Queue a smoke test for a completed work-like assignment (#930: also
    ``type="mock-author"`` — see :data:`coord.models.WORK_LIKE_TYPES`).

    Returns the FIRST smoke `Assignment` dispatched this call, or None when
    nothing was dispatched (no rules matched, no capable machine, smoke
    disabled, already in flight, etc). The caller is responsible for
    persisting the board.

    #3182: a diff whose matched capability rules partition (#3177) into MORE
    THAN ONE machine-satisfiable set dispatches one leg PER partition — see
    `_dispatch_smoke_fanout`. This return value is then only the first of
    however many legs were dispatched; `board.active` (every leg is appended
    there, same as always) is the complete picture, and
    `dispatch_pending_smoke`'s own returned list carries every leg too (it
    calls the full-list-returning `_dispatch_smoke_legs` directly). A diff
    whose matched rules partition into at most one set is unaffected: it
    takes the pre-#3182 `_dispatch_smoke_single_leg` path unchanged.

    #1672: routing walks the FULL capability-matched candidate list (see
    :func:`rank_smoke_machines`) instead of standing or falling on one
    machine, and a dead end is reported on the row rather than re-logged on
    every daemon tick — see :func:`_report_unroutable_smoke`.
    """
    legs = _dispatch_smoke_legs(
        completed, board, config,
        http_client=http_client, diff_lookup=diff_lookup, now=now,
    )
    return legs[0] if legs else None


def _gate_zero_commit_branch(completed: Assignment, config: Config) -> bool:
    """#3305: refuse to dispatch a Test leg against a branch that carries no
    commits over its base — there is nothing to check out, so the leg fails
    at checkout and the next tick dispatches another, forever (the observed
    incident: claude-coordinator#3230's `epic-decompose` row spun 111 failed
    smoke legs, 83% of the fleet's 21-day failures, before an operator
    intervened by hand).

    This is `coord/review.py`'s #1534 zero-commit gate, ported to the Test
    stage one pipeline step earlier — same primitive
    (:func:`coord.github_ops.branch_commits_ahead_for_assignment`), same
    fail-open polarity: only a definite ``ahead == 0`` blocks. ``None`` (a
    ``gh api compare`` failure, or a repo missing from *config*) must dispatch
    exactly as today — a network blip must never strand a real Test run, and
    review.py already caught the case that matters (`review_state ==
    "zero_commits"`) independently, so this gate is a backstop, not the
    primary signal.

    Scoped to every `WORK_LIKE_TYPES` completion, not just `epic-decompose`:
    nothing about the failure shape is decompose-specific — any worker killed
    mid-session before its first push reproduces it.

    Returns ``True`` (and records a terminal ``TEST_STATE_BLOCKED`` verdict on
    the row, same as :func:`_report_unroutable_smoke`) when this completion
    must NOT be dispatched. The caller is responsible for stopping there.
    """
    ahead = github_ops.branch_commits_ahead_for_assignment(completed, config)
    if ahead != 0:
        return False

    reason = (
        f"Test stage refused: branch {completed.branch!r} carries 0 commits "
        f"ahead of its base — nothing was ever pushed (or the branch was "
        f"deleted), so a Test leg can only fail at checkout (#3305). "
        f"Re-dispatch the work instead of retrying Test; clear this with "
        f"`coord diagnose {completed.repo_name} {completed.issue_number} "
        f"--stage test --reset` once a real branch exists."
    )
    logger.warning(
        "dispatch_smoke: %s#%s — %s", completed.repo_name,
        completed.issue_number, reason,
    )
    if completed.assignment_id is None:
        # No row to write to (shouldn't happen for a board completion) — the
        # log above is the only surface left.
        return True
    try:
        from coord.state import record_test_verdict  # noqa: PLC0415

        record_test_verdict(
            assignment_id=completed.assignment_id,
            test_state=TEST_STATE_BLOCKED,
            test_reason=reason,
        )
    except Exception:  # noqa: BLE001 — reporting must never break dispatch
        logger.exception(
            "dispatch_smoke: failed to record the zero-commit Test verdict "
            "for %s", completed.assignment_id,
        )
        return True
    completed.test_state = TEST_STATE_BLOCKED
    completed.test_reason = reason
    return True


def _gate_already_terminal_work(completed: Assignment, config: Config) -> bool:
    """#3658: refuse to dispatch — or re-dispatch — a Test leg for a work
    row whose issue has already closed or whose branch has already merged
    on GitHub.

    This calls :func:`coord.github_ops.work_is_terminal` — the SAME #522
    chokepoint :func:`coord.review.dispatch_review` /
    :func:`coord.review.dispatch_scoped_review` already gate every review
    dispatch on, live and unconditionally — from :func:`_dispatch_smoke_legs`
    itself, the ONE function every smoke dispatch path funnels through
    (:func:`dispatch_smoke`'s direct call AND :func:`dispatch_pending_smoke`'s
    bulk scan both reach every leg here). Before this, the Test stage's
    equivalent liveness check (#3375/#3376) existed only as
    `dispatch_pending_smoke`'s own OPTIONAL `issue_liveness_fetcher`
    parameter — wired by its two production callers
    (`coord.reconcile.reconcile`, `coord.notify._dispatch_board_pending_
    smoke`) but invisible to `dispatch_smoke`'s direct-call path and to any
    future caller that reaches this function without threading that
    parameter through. #3658: exactly that gap let a review leg AND a smoke
    leg dispatch against quadraui#1353 after its PR had already merged and
    the issue had already closed, holding the repo's only drive slot.

    Live and unconditional, matching `dispatch_review`'s own posture for the
    identical question — not opt-in like `issue_liveness_fetcher` — so a
    caller that reaches this function always gets the check, with no
    parameter to forget to wire. Runs as a backstop ALONGSIDE (not instead
    of) `dispatch_pending_smoke`'s own pre-check: the two can disagree on
    phrasing but never on verdict, since both ultimately answer "is this
    issue closed / has this branch merged" from a live GitHub read.

    On a hit, records a `skipped` Test verdict — UNLESS the row already
    carries a real terminal verdict (`passed`/`failed`/`blocked`), which is
    left untouched (see `dispatch_pending_smoke`'s own #3416 comment for why
    overwriting a real verdict with `skipped` would destroy evidence a suite
    was ever run, or launder a gate-blocking `failed` into a
    gate-satisfying `skipped`). Returns ``True`` so the caller stops before
    any candidate machine is ever walked.
    """
    from coord.models import trust_issue_closed_for  # noqa: PLC0415

    repo = config.repo(completed.repo_name)
    if repo is None:
        return False
    if not github_ops.work_is_terminal(
        repo.github,
        completed.issue_number,
        completed.branch,
        trust_issue_closed=trust_issue_closed_for(completed.type),
    ):
        return False

    reason = (
        f"Test stage refused: issue #{completed.issue_number} is already "
        f"closed, or branch {completed.branch!r}'s PR has already merged "
        "on GitHub — dispatching now cannot matter (#3658, mirrors #522)."
    )
    logger.info(
        "_dispatch_smoke_legs: %s#%s row %s — %s", completed.repo_name,
        completed.issue_number, completed.assignment_id, reason,
    )
    if completed.assignment_id is None:
        return True
    try:
        from coord.state import (  # noqa: PLC0415
            load_assignment_test_state,
            record_test_verdict,
        )

        current_state = load_assignment_test_state(completed.assignment_id)
        if current_state is None:
            record_test_verdict(
                assignment_id=completed.assignment_id,
                test_state="skipped",
                test_reason=reason,
            )
            completed.test_state = "skipped"
        else:
            logger.info(
                "_dispatch_smoke_legs: %s#%s row %s already carries a "
                "terminal test_state=%r — the #3658 liveness refusal is "
                "logged only and leaves it untouched.",
                completed.repo_name, completed.issue_number,
                completed.assignment_id, current_state,
            )
    except Exception:  # noqa: BLE001 — reporting must never break dispatch
        logger.exception(
            "_dispatch_smoke_legs: failed to record the #3658 liveness "
            "Test verdict for %s", completed.assignment_id,
        )
    return True


def _gate_config_drift_target_deleted(
    completed: Assignment, config: Config, *, repo: Any, touched: list[str],
) -> bool:
    """#4035's Prevent step: refuse to dispatch a Test leg whose own
    configured command still names a cargo target this branch's diff just
    deleted — no code a worker could write will ever make a deleted
    ``--example``/``--bin``/``--test``/``--bench`` target reappear, so
    running the suite only burns a round on a config fault, repeating
    identically next time.

    Narrow by construction, and cheapest-check-first: this never calls
    :func:`_fetch_deleted_files` (a `gh` round-trip) unless the resolved
    command already names a cargo target via
    :func:`cargo_target_flags_in_command` — most commands name none, so
    this is a no-op for them with zero `gh` traffic. Only once that local
    filter passes does :func:`config_drift_target_in_command` confirm a
    hit against `_fetch_deleted_files`'s own positive "removed" status —
    never against *touched* alone, which would also match an ordinary
    edit to the same file and misclassify a real regression as drift.

    Mirrors `_gate_zero_commit_branch`/`_gate_already_terminal_work`'s own
    shape: records a `blocked` Test verdict (never `failed` — nothing
    about the BRANCH is wrong) naming the exact command source and token,
    and returns ``True`` so the caller stops before any machine is walked.
    """
    smoke_cfg = getattr(config, "smoke_tests", SmokeTestsConfig())
    command_obj = resolve_smoke_command(repo, smoke_cfg, touched)
    if not command_obj.command:
        return False

    # Cheap, local filter FIRST (#4035 review): most commands name no
    # cargo target at all, so this must rule those out before spending a
    # `gh` round-trip — `_fetch_deleted_files` runs on every Test-stage
    # dispatch for every repo, and the fleet-wide throttle/backoff (#2809)
    # pays for every one of those calls whether or not it ever finds drift.
    if not cargo_target_flags_in_command(command_obj.command):
        return False

    deleted = _fetch_deleted_files(repo.github, completed.branch)
    if not deleted:
        return False

    found = config_drift_target_in_command(command_obj.command, deleted)
    if found is None:
        return False
    kind, name, token = found

    reason = (
        f"Test stage refused: the configured command ({command_obj.source}) "
        f"still runs `{token}`, but this branch's own diff deletes the "
        f"{kind} it names (`{cargo_target_source_path(kind, name)}`) — "
        "config drift, not a code failure (#4035). Remove the token from "
        f"{command_obj.source} (set `board_doctor.config_drift_autofix: "
        "true` on this repo to have the board doctor do it automatically) "
        "instead of spending a fix round on it."
    )
    logger.warning(
        "_dispatch_smoke_legs: %s#%s — %s", completed.repo_name,
        completed.issue_number, reason,
    )
    if completed.assignment_id is None:
        return True
    try:
        from coord.state import record_test_verdict  # noqa: PLC0415

        record_test_verdict(
            assignment_id=completed.assignment_id,
            test_state=TEST_STATE_BLOCKED,
            test_reason=reason,
        )
    except Exception:  # noqa: BLE001 — reporting must never break dispatch
        logger.exception(
            "_dispatch_smoke_legs: failed to record the #4035 config-drift "
            "Test verdict for %s", completed.assignment_id,
        )
        return True
    completed.test_state = TEST_STATE_BLOCKED
    completed.test_reason = reason
    return True


def _dispatch_smoke_legs(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    http_client: httpx.Client | None = None,
    diff_lookup: DiffLookup = _fetch_touched_files,
    now: float | None = None,
    skip_cross_platform_precheck: bool = False,
    exclude_machines: frozenset[str] = frozenset(),
) -> list[Assignment]:
    """The real implementation behind :func:`dispatch_smoke` — returns EVERY
    leg dispatched this call (0, 1, or, for a #3182 fan-out, more). Also
    called directly by `dispatch_pending_smoke`'s bulk driver so a multi-leg
    dispatch is never silently truncated to one leg in its returned list.

    *skip_cross_platform_precheck* (#4098) is ``True`` for exactly one
    caller: `dispatch_pending_smoke`'s own fall-through right after it has
    just resolved a precheck round to "passed" for THIS row, THIS tick —
    without it, the dispatch below would see the row's verdict freshly
    cleared to `None` and immediately re-dispatch the same precheck round
    it just finished, forever. Every other caller leaves this `False` (the
    default) and is unaffected.

    *exclude_machines* (#4532) names machine(s) to leave out of candidate
    ranking regardless of capability/idle state — today populated only by
    `dispatch_pending_smoke`'s baseline-red-inconclusive re-dispatch, to
    route away from the host whose own merge-base just read red. Empty (the
    default) for every other caller, identical to before this existed.
    """
    smoke_cfg = getattr(config, "smoke_tests", SmokeTestsConfig())
    if not smoke_cfg.auto_queue:
        return []
    if completed.type not in WORK_LIKE_TYPES:
        return []
    if completed.status != "done":
        return []
    if not completed.branch:
        return []
    if completed.test_state == TEST_STATE_BLOCKED:
        # #1672: already reported as unroutable, with the reason on the row.
        # Re-probing the same broken fleet on every tick is exactly the spin
        # this issue is about — an operator clears it (`coord diagnose
        # --stage test --reset`) once the fleet is fixed. `dispatch_pending_
        # smoke` already skips rows with a verdict; this covers the callers
        # that hand us a row directly (reconcile).
        return []

    # #3673 item 2: a work leg that already self-recorded a `passed` verdict
    # on its own row AND whose exact commit GitHub CI has ALSO gone green on
    # needs no Test-stage leg of its own — see `_gate_covered_by_ci_and_
    # worker_run`'s docstring. Checked before the zero-commit/terminal-work
    # gates below: both of those exist to explain why a leg CAN'T run; this
    # one explains why a leg isn't NEEDED, which takes priority when both
    # could apply (there is no "the branch has 0 commits" state once a
    # worker self-recorded a real passing run against it).
    if _gate_covered_by_ci_and_worker_run(completed, config):
        return []

    if _gate_zero_commit_branch(completed, config):
        return []

    # #3658: the SAME terminal-work check `dispatch_review`/`dispatch_scoped_
    # review` already apply unconditionally, now applied here too — see
    # `_gate_already_terminal_work`'s docstring for why this cannot be left
    # to an opt-in parameter the way `dispatch_pending_smoke`'s own #3375
    # pre-check is.
    if _gate_already_terminal_work(completed, config):
        return []

    # #1819: a row that a LATER work-like row superseded on the same branch is
    # not a dispatch target at all. It did not produce the branch's current
    # content, so testing it burns a machine on a result the later row's own
    # dispatch already computes, and the verdict lands on a row nothing gates
    # on. This is what keeps the round-1 row (review=request-changes, fixed by
    # round 2) from consuming a machine every time the base moves.
    from coord.claim import superseding_work_row  # noqa: PLC0415

    superseded_by = superseding_work_row(board, completed)
    if superseded_by is not None:
        logger.debug(
            "dispatch_smoke: skipping %s#%s row %s — superseded on branch %s "
            "by the later work row %s (#1819).",
            completed.repo_name, completed.issue_number,
            completed.assignment_id, completed.branch,
            getattr(superseded_by, "assignment_id", None),
        )
        return []

    repo = config.repo(completed.repo_name)
    if repo is None:
        return []

    # #4098: a cheap, compile-only pre-Test cross-platform check — run ONLY
    # when configured, and ONLY once this row has already survived every
    # gate above (CI-covered, zero-commit, already-terminal-work,
    # superseded). `None` means there is nothing for this feature to do
    # (unconfigured, nothing pending for this platform, or nothing routable
    # this round) — fall through to the ordinary dispatch below completely
    # unaffected, byte-for-byte, exactly as before #4098 existed.
    if not skip_cross_platform_precheck:
        precheck_legs = _dispatch_cross_platform_precheck(
            completed, board, config, repo=repo,
            http_client=http_client, now=now,
        )
        if precheck_legs is not None:
            return precheck_legs

    touched = diff_lookup(repo.github, completed.branch)

    if _gate_config_drift_target_deleted(completed, config, repo=repo, touched=touched):
        return []

    # #3182: partition BEFORE computing the flat union — a diff whose matched
    # rules split across capability sets no one machine carries together must
    # dispatch one leg per partition, not silently narrow to (or fail on) the
    # flat union. See `partition_capability_requirements`'s module docstring.
    #
    # #3351: `repo.requires` (repo-wide capabilities, unconditional on
    # `touched`) is NOT folded into this partitioning step — only into the
    # flat `required_capabilities` union `_dispatch_smoke_single_leg` computes
    # below. That is exact for every repo declaring `requires` today (vimcode
    # has zero `capability_rules` entries of its own, so this always yields
    # `partitions == []` and the single-leg path runs). A future repo that
    # combines `requires` with its OWN multi-partition-triggering
    # `capability_rules` would need `repo.requires` folded in here too —
    # tracked as a known gap, not a silent one.
    def _capable_for(caps: list[str]) -> bool:
        return bool(_capability_matched_machines(caps, completed.repo_name, config))

    partitions, unroutable = partition_capability_requirements(
        touched, smoke_cfg.capability_rules, _capable_for
    )

    if not partitions and unroutable:
        # Nothing is routable at all — every matched rule's capability set
        # (a config error: a rule asks for a capability NO machine declares
        # at all) has no capable host, so there is no sibling partition to
        # protect. Fails LOUDLY at dispatch time, naming the capability and
        # the rule, rather than looping every tick against hardware that
        # will never appear (#1678's shape).
        #
        # Deliberately NOT just `if not partitions:` — `partitions` is also
        # empty, with `unroutable` ALSO empty, whenever no matched rule
        # contributes a `requires`/`platforms` at all (the ordinary, far
        # more common case: no capability-rule-worthy file was touched).
        # That case must fall through to the single-leg path below exactly
        # as it always has — it is not an unroutable diagnosis at all.
        _report_unroutable_partitions(completed, unroutable)
        return []

    # #3581 fix-round-1: a non-empty `unroutable` alongside at least one
    # routable partition must NOT abort the routable ones — that was exactly
    # this review's blocking finding. A `platforms`-bearing rule where only
    # SOME platforms have a capable host (the issue's own rollout scenario:
    # macOS not onboarded yet) used to report-and-return here, silently
    # dropping the Linux leg that was perfectly routable. `_dispatch_smoke_
    # fanout` already has the "report, don't drop, don't abort siblings"
    # shape for its own per-partition `blocking`/`unconfigured` cases — route
    # `unroutable` through it too instead of handling it here, so the
    # STILL-unroutable capability set is reported at the SAME point in the
    # fan-out (before the "running" stamp, so a mixed round correctly lands
    # on TEST_STATE_BLOCKED rather than a misleadingly clean "running").
    #
    # #3581: a `platforms`-bearing rule must always take the per-partition
    # path below, even when exactly one partition survives (e.g. a
    # single-element `platforms` list, or every-but-one platform being
    # unroutable). The single-leg path resolves its capabilities via
    # `required_capabilities`/`match_rules`, which know nothing about
    # `platforms` and would route on `rule.requires` alone — silently
    # losing the OS constraint `partition_capability_requirements` already
    # baked into this partition's own `SmokePartition.capabilities`.
    has_platform_rule = any(
        rule.platforms and _rule_matches(touched, rule)
        for rule in smoke_cfg.capability_rules
    )

    if len(partitions) <= 1 and not has_platform_rule and not unroutable:
        # Exactly today's behaviour — the pre-#3182 single-leg path.
        leg = _dispatch_smoke_single_leg(
            completed, board, config, touched=touched,
            http_client=http_client, now=now, exclude_machines=exclude_machines,
        )
        return [leg] if leg is not None else []

    return _dispatch_smoke_fanout(
        completed, board, config, touched=touched, partitions=partitions,
        unroutable=unroutable,
        http_client=http_client, now=now, exclude_machines=exclude_machines,
    )


def _dispatch_smoke_single_leg(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    touched: list[str],
    http_client: httpx.Client | None = None,
    now: float | None = None,
    exclude_machines: frozenset[str] = frozenset(),
) -> Assignment | None:
    """The pre-#3182 single-Test-stage-leg dispatch path — used whenever a
    diff's matched capability rules partition (#3177) into AT MOST one
    machine-satisfiable set. See `dispatch_smoke` for the #3182 fan-out this
    now sits beside for the multi-partition case.

    *exclude_machines* (#4532) forwards straight to `rank_smoke_machines` —
    see `_dispatch_smoke_legs`'s docstring for when it's non-empty.

    #3920: takes `claim_smoke_dispatch` (the same atomic DB-level claim
    `_dispatch_smoke_fanout` has taken since #3333) before dispatching, under
    the fixed `SINGLE_LEG_SMOKE_PARTITION_TAG` rather than a derived
    capability set. Before this, the dedupe below was BOARD READS only —
    `has_active_followup`/`has_active_branch_followup` — so two ticks that
    both read "nothing in flight" before either writes both fell through and
    both dispatched. See `claim_smoke_dispatch`'s docstring for the
    claude-coordinator#3920 incident this closes.
    """
    smoke_cfg = getattr(config, "smoke_tests", SmokeTestsConfig())
    repo = config.repo(completed.repo_name)
    if repo is None:
        return None

    # Dedupe: don't fire a second smoke if one's already in flight. Both
    # checks are BRANCH/ROW-wide — correct here because a single-leg row's
    # smoke assignment is untagged (`smoke_leg_capabilities` reads `None` off
    # it), so "any smoke on this branch" and "this partition's leg" are the
    # same question when there is only one partition. The #3182 fan-out path
    # does NOT use these (see `_dispatch_smoke_fanout`) — they would starve
    # every other partition's retry the moment any one partition's leg is in
    # flight.
    from coord.claim import has_active_branch_followup, has_active_followup  # noqa: PLC0415

    if has_active_followup(
        board, of_assignment_id=completed.assignment_id, assignment_type="smoke"
    ):
        return None

    # #1819: ...and don't fire one if another row on the SAME BRANCH already
    # has one in flight. The suite measures the branch, not the row that
    # pushed it; after a fix round (`--fix-of` reuses the branch by design)
    # one branch carries two `work` rows, and the row-keyed dedupe above
    # waved the sibling straight through — two machines ran the identical
    # suite on the identical branch and raced to write the verdict (#1797).
    if has_active_branch_followup(
        board,
        repo_name=completed.repo_name,
        branch=completed.branch,
        assignment_type="smoke",
    ):
        return None

    # #3351: `repo.requires` (repo-wide, e.g. vimcode's nvim oracle) UNION
    # whatever `capability_rules` this diff's touched files match — see
    # `required_capabilities`'s docstring for why this must be the one
    # function both routing paths call.
    required_caps = required_capabilities(repo.requires, touched, smoke_cfg.capability_rules)
    # #2091: resolve *with* provenance — the Test verdict this dispatch will
    # produce is only as meaningful as the suite behind it. #3056: pass the
    # touched files so a matching rule's own `command` (routing AND the
    # command that runs, not just routing) outranks the repo-wide sources.
    resolved = resolve_smoke_command(repo, smoke_cfg, touched_files=touched)
    smoke_command = resolved.command

    if not required_caps:
        # #1426: a capability-rule miss used to mean "skip silently" — the
        # exact blocker that kept the Test stage from ever dispatching for
        # any repo/diff not explicitly covered by a `capability_rules` entry
        # (historically only `tui/` and `coord/dashboard/webapp/` were
        # routed; everything else — most `coord/**` Python work included —
        # never got a headless Test-stage dispatch at all).
        #
        # It now means "no EXTRA hardware capability required", not "nothing
        # to test": a `type="work"` completion still dispatches, to any
        # machine that can build/test the repo at all, as long as a real
        # command is configured (`smoke_tests.default_command` or the repo's
        # `test_command`) — see `pick_smoke_machine`, which treats an empty
        # `required_caps` as "any capable-for-repo machine".
        #
        # `mock-author`/`test-author` (#930/#1176, `SEALED_PATH_AUTHOR_TYPES`)
        # keep the OLD skip-on-miss behavior: #1076/#1152 established that a
        # rule miss for THOSE types means "genuinely nothing to smoke-test"
        # (a Gate-A contract/fixture-only diff), and `dispatch_pending_
        # reviews` back-fills `test_state="skipped"` for them — dispatching a
        # real suite run here would duplicate that and burn a full test run
        # on a diff that never touches source.
        #
        # #3239: this used to read `completed.type != "work"`, which silently
        # folded `epic-decompose` (added to `WORK_LIKE_TYPES` by #3132, after
        # this line was written) into the same skip-on-miss bucket as
        # mock-author/test-author — even though an epic-decompose leg is a
        # REAL implementation diff against ordinary source (the epic's first
        # slice; see `CLOSES_ISSUE_TYPES`'s docstring), not a sealed-path
        # contract/fixture. A capability-rule miss on a plain repo like this
        # one (no `tui/`/`coord/dashboard/webapp/`-style rule ever matches
        # `coord/**`) meant the Test stage never dispatched at all for that
        # leg — `coord drive` then polled the completed `done` row forever,
        # since nothing downstream ever resolves `test_state` from `""`
        # (claude-coordinator#3226/#3239: 8h burned on an already-finished
        # leg). The correct predicate is `SEALED_PATH_AUTHOR_TYPES`
        # membership, not `!= "work"` — every WORK_LIKE_TYPES member that
        # ISN'T a sealed-path author still dispatches a real Test-stage run
        # on a miss, exactly like `"work"` always has.
        if completed.type in SEALED_PATH_AUTHOR_TYPES or smoke_command is None:
            return None

    if smoke_command is None:
        logger.warning(
            "dispatch_smoke: %s#%s needs capabilities %s but no smoke "
            "command is configured (repos[].ci_command, "
            "smoke_tests.default_command, or this repo's test_command) — "
            "skipping. Configure one so the Test stage stops silently "
            "no-oping for this repo.",
            completed.repo_name, completed.issue_number, required_caps,
        )
        return None

    if not resolved.ci_equivalent and repo.github:
        # #2091: the repo HAS CI (it has a `github:` slug, so a PR gets
        # checks) but has not declared what CI runs, so the verdict this
        # dispatch produces is "some tests passed", not "the branch is
        # good".  That is exactly the coord-portal #14 shape — a 1m51s green
        # Test verdict on a commit whose 44m57s CI run was red — so say it
        # once per dispatch rather than letting the gap stay invisible.
        logger.warning(
            "dispatch_smoke: %s#%s Test verdict will NOT be CI-equivalent — "
            "running %s (%s) while CI runs whatever %s's workflows say. Set "
            "repos[%s].ci_command to the command CI runs so a green Test "
            "verdict means the branch is good, not just that a subset "
            "passed (#2091).",
            completed.repo_name, completed.issue_number,
            smoke_command, resolved.source, repo.github, repo.name,
        )

    # #3920: `has_active_followup`/`has_active_branch_followup` above are
    # BOARD READS — two ticks that both read "nothing in flight" before
    # either writes both fall through to here and would both dispatch, the
    # exact race #3333 closed for the fan-out path (`_dispatch_smoke_fanout`)
    # but left open here. This atomic `INSERT ... OR IGNORE` closes the same
    # window on the single-leg path: exactly one caller ever wins
    # `claim_smoke_dispatch` for this `(work_assignment_id,
    # SINGLE_LEG_SMOKE_PARTITION_TAG)` pair. The loser skips this tick
    # entirely — never spending a metered Test-stage leg, candidate ranking,
    # or an `/assign` round trip — leaving it for a later tick's dedupe reads
    # above to find the winner's leg once it has actually landed on the
    # board. Released by `coord.state.release_smoke_claim_if_row_is_smoke_leg`
    # once the dispatched leg reaches a terminal transition (on the smoke
    # arms of `coord.notify.post_transition`) or a terminal status write, and
    # by the `dispatched is None`/exception paths just below when this call
    # won the claim but never actually dispatched anything with it.
    from coord.state import (  # noqa: PLC0415
        claim_smoke_dispatch,
        release_smoke_dispatch_claim,
    )

    if not claim_smoke_dispatch(
        completed.assignment_id or "", SINGLE_LEG_SMOKE_PARTITION_TAG,
    ):
        logger.debug(
            "dispatch_smoke: %s#%s — lost the atomic single-leg dispatch-"
            "claim race (#3920); another in-flight tick is dispatching it.",
            completed.repo_name, completed.issue_number,
        )
        return None

    # #1672: the FULL capability-matched candidate list, best first. Picking
    # one machine and giving up on it meant a single bad candidate ended the
    # whole Test stage — #1678, where the router re-chose the same unhealthy
    # machine every 30 s while two other machines declared the same
    # capability and were never tried. Capability matching itself is NOT
    # relaxed: `rank_smoke_machines` only ever yields machines that genuinely
    # declare every required capability.
    candidates = rank_smoke_machines(
        required_caps, completed.repo_name, completed.machine_name, board, config,
        exclude_machines=exclude_machines,
    )
    # #2636: an empty ranking is ambiguous by itself — capability-empty and
    # every-candidate-paused/quiet both come back as `[]`. Re-derive the
    # capability-only set (cheap: config-only, no network) so a downstream
    # unroutable report can name the real cause instead of the generic
    # "no capable machine" message while capable machines sit idle behind a
    # pause, a quiet-hours window, or (#3599) a release cordon.
    paused_capable: list[str] = []
    cordon_only_capable: list[str] = []
    busy_capable: list[str] = []
    if not candidates:
        capable = _capability_matched_machines(
            required_caps, completed.repo_name, config
        )
        if capable:
            from coord.machine_pause import (  # noqa: PLC0415
                follow_on_paused_set,
                paused_set,
            )

            paused = paused_set(config.machines)
            paused_capable = sorted(m.name for m in capable if m.name in paused)
            if paused_capable:
                # #3599: of the capable machines filtered out above, which
                # ones are filtered SOLELY by an active release cordon — not
                # also by an explicit pause or a quiet-hours window.
                # `follow_on_paused_set` is exactly `paused_set` minus
                # cordons, so a name present in `paused` but absent here has
                # no OTHER reason to be unavailable; see
                # `_report_unroutable_smoke`'s docstring for how this
                # distinguishes a bounded, self-clearing dead end from a
                # genuine one.
                non_cordon_paused = follow_on_paused_set(config.machines)
                cordon_only_capable = sorted(
                    name for name in paused_capable if name not in non_cordon_paused
                )
            # #3692: a capable, unpaused machine can still be missing from
            # `candidates` because the board-aware `_capability_matched_
            # machines` call inside `rank_smoke_machines` filtered it out
            # for sitting at its #3673 cargo-heavy concurrency cap — not
            # because it lacks the capability. That is self-clearing (the
            # cap frees up the moment one of its in-flight legs finishes),
            # same shape as a release cordon, so it must name the busy
            # machine and leave the row re-dispatchable rather than falling
            # through to the durable "no configured machine declares
            # capability" message — reusing `machine_over_cargo_heavy_cap`
            # (#2096: one question, one answer) rather than re-deriving the
            # cap check here.
            busy_capable = sorted(
                m.name for m in capable
                if m.name not in paused
                and machine_over_cargo_heavy_cap(m, board, config)
            )

    # #2168: pin the Test stage's model to avoid the agent falling through to
    # the machine's ambient `claude -p` default (Opus). Mirrors the review
    # path (coord/review.py, coord/gate_b.py): deliberately
    # `config.models.default`, NOT `config.models.labels` — the Test stage's
    # job (checkout, run one command, read an exit code) is a property of the
    # repo's test command, never of the issue's tier label, so label routing
    # (#1798) must not leak in here either.
    smoke_model_alias = config.models.default
    smoke_model_wire = config.models.resolve(smoke_model_alias)

    def _build_briefing(is_worker: bool, native_unverified: list[str]) -> str:
        return build_smoke_briefing(
            repo_github=repo.github,
            repo_name=repo.name,
            branch=completed.branch,
            issue_number=completed.issue_number,
            issue_title=completed.issue_title,
            smoke_command=smoke_command,
            required_caps=required_caps,
            timeout_seconds=smoke_cfg.timeout_seconds,
            is_worker=is_worker,
            command_source=resolved,
            parent_assignment_id=completed.assignment_id,
            native_unverified=native_unverified,
        )

    # #3920 review: everything from here through the
    # `record_dispatched_assignment` write below runs with the claim taken
    # above already held — mirroring `_dispatch_smoke_fanout`'s identical
    # `try`/`except` (#3333 review). A `dispatched is None` fall-through
    # releases it itself (nothing to persist, handled just below); an
    # exception ANYWHERE in this window must release it too, or it would
    # otherwise strand the claim with no assignment row and nothing in
    # `release_smoke_claim_if_row_is_smoke_leg`'s reach to ever find it.
    try:
        dispatched, attempts = _walk_candidates_and_dispatch(
            candidates,
            completed=completed, repo=repo, required_caps=required_caps,
            issue_title=f"[smoke] {completed.issue_title}",
            build_briefing=_build_briefing,
            smoke_model_wire=smoke_model_wire,
            http_client=http_client,
            native_execution_capabilities=smoke_cfg.native_execution_capabilities,
            smoke_command=smoke_command,
            smoke_needs_judgement=smoke_needs_judgement(
                required_caps, smoke_cfg.native_execution_capabilities,
            ),
            smoke_timeout_s=smoke_cfg.timeout_seconds,
            max_load_per_core=smoke_cfg.max_load_per_core,
        )

        if dispatched is None:
            # Every capability-matched machine was tried and none could take
            # it (or there were none at all, including "none — they're all
            # paused or in quiet hours right now", #2636). Report it where
            # the board can show it, exactly once — never the silent 30 s
            # spin of #1678. #3920: release the claim so a LATER tick (this
            # row still needs a leg either way) isn't permanently blocked by
            # an orphaned claim nothing will ever fulfill.
            release_smoke_dispatch_claim(
                completed.assignment_id or "", SINGLE_LEG_SMOKE_PARTITION_TAG,
            )
            _report_unroutable_smoke(
                completed, required_caps, attempts, paused_capable=paused_capable,
                cordon_only_capable=cordon_only_capable, busy_capable=busy_capable,
            )
            return None

        choice, briefing, agent_response = dispatched

        smoke_assignment = Assignment(
            machine_name=choice.machine.name,
            repo_name=completed.repo_name,
            issue_number=completed.issue_number,
            issue_title=f"[smoke] {completed.issue_title}",
            files_allowed=[],
            files_forbidden=[],
            briefing=briefing,
            assignment_id=agent_response.get("id") or uuid.uuid4().hex[:12],
            status="running",
            branch=completed.branch,
            pr_url=completed.pr_url,
            dispatched_at=now if now is not None else time.time(),
            type="smoke",
            review_target=completed.branch,
            review_of_assignment_id=completed.assignment_id,
            model=smoke_model_alias,
        )
        board.active.append(smoke_assignment)

        from coord.state import record_dispatched_assignment  # noqa: PLC0415

        record_dispatched_assignment(
            assignment=smoke_assignment,
            repo_github=repo.github,
        )
    except Exception:
        release_smoke_dispatch_claim(
            completed.assignment_id or "", SINGLE_LEG_SMOKE_PARTITION_TAG,
        )
        raise

    # #1395/#1426: mark the PARENT work row's Test verdict "running" the
    # moment the smoke assignment is dispatched — the same marker
    # `coord test --running` set for the old local-subprocess path, so the
    # board/TUI reads the Test box Active for the run's duration instead of
    # idle/Pending. Without this, dispatching the Test stage as a real
    # assignment would silently reopen the #1395 gap it was built to close:
    # `test_state` would stay NULL from dispatch until the terminal verdict
    # lands, indistinguishable from "not started yet".
    #
    # #1819: ...but NEVER over a terminal verdict. `running` is read as "no
    # verdict yet" by every gate (#1395), so stamping it on a row that already
    # says `passed`/`skipped` *un-satisfies a gate that was satisfied* — the
    # merge entry drops out of the queue and the whole cycle restarts. That is
    # the self-sustaining loop observed on #1797: verdict lands → merge
    # enqueues → a re-dispatch a minute later clobbers the gate field back to
    # `running` → the merge never fires → repeat. Dispatching a *fresh* run
    # must never, by itself, retract the previous answer; the new verdict
    # replaces the old one when it actually lands.
    #
    # #2272: ...and this stamp must CARRY THE MUTE-LEG TALLY FORWARD. That is
    # the whole bug behind the five-lap loop: `test_reason` is the only field
    # that survives between Test-stage legs, `_record_smoke_verdict` stores the
    # "this leg came back mute" evidence there, and this write used to replace
    # it with a flat literal. So the counter was erased by the very retry it
    # existed to count, `already_mute_once` read False forever, and #2244's
    # "a second mute run parks the row" bound could never fire. Re-reading and
    # re-stating the tally here also keeps the retry VISIBLE on the board:
    # before this, a row on its fifth mute lap rendered identically to one
    # whose Test stage had just started for the first time, which is why five
    # identical laps looked like progress.
    if completed.assignment_id is not None and completed.test_state not in (
        "passed", "skipped", "failed",
    ):
        from coord.state import (  # noqa: PLC0415
            load_assignment_test_reason,
            load_assignment_test_state,
            record_test_verdict,
        )

        # #3343: re-check the authoritative `test_state` ONE MORE TIME, right
        # before this write. `_dispatch_smoke_legs` (our caller) already
        # re-read it before choosing to call us at all, but the
        # `_walk_candidates_and_dispatch` call just above — machine ranking
        # plus an HTTP dispatch round trip — is exactly the window in which
        # ANOTHER already-in-flight smoke leg on this same branch can finish
        # and record a terminal verdict. Trusting `completed.test_
        # state` here (a snapshot from before that window) would blindly
        # overwrite a just-landed `passed`/`skipped`/`failed` back to
        # `running` — the precise defect reported in #3343: `smoke_test`
        # carries the terminal mirror (set together with the terminal write)
        # while `test_state` gets clobbered back to `running` by this stamp,
        # and every gate that reads `test_state` (the canonical column, per
        # `coord/gates.py`) then reports "no verdict recorded" forever, so
        # `dispatch_pending_smoke` keeps re-dispatching — one leg fired 4s
        # after the branch had already merged on the strength of the verdict
        # this stamp was about to erase.
        authoritative_state = load_assignment_test_state(completed.assignment_id)
        if authoritative_state in ("passed", "skipped", "failed"):
            completed.test_state = authoritative_state
            return smoke_assignment

        # Belt and braces: the authoritative single-row read, falling back to
        # the board-carried value when it is unavailable (thin client, remote
        # read failure). Both are bounded previews at worst and the tally is
        # written at the front of the reason, so either still carries it.
        authoritative_reason = load_assignment_test_reason(completed.assignment_id)
        board_reason = getattr(completed, "test_reason", None)
        prior_legs = max(
            mute_smoke_legs(authoritative_reason), mute_smoke_legs(board_reason),
        )
        # #3315: ...and this stamp must ALSO carry the ENVIRONMENTAL-retry
        # tally forward, for the identical #2272 reason above — a fresh
        # `record_test_verdict(test_state="running", ...)` call is the same
        # writer that used to erase the mute-leg count, and it erases this
        # tally exactly the same way if it isn't re-stated here. Without this,
        # the #3315 budget below (`coord.reconcile.propagate_smoke_terminal_
        # failure`) can never fire: every "running" stamp between two
        # environmental deaths would silently hand the row a fresh budget,
        # reproducing the 542-leg incident this exists to bound.
        prior_env_legs = max(
            environmental_smoke_legs(authoritative_reason),
            environmental_smoke_legs(board_reason),
        )
        # #3737: ...and this stamp must ALSO carry the ABANDONED-BACKGROUND
        # tally forward, for the identical #2272 reason above — without
        # re-stating it here, this same "running" write erases it on every
        # retry and the #3737 budget below (`_record_smoke_verdict`'s
        # abandoned-background branch) can never be reached: the row would
        # re-dispatch forever at full leg cost instead of eventually parking.
        prior_abandoned_legs = max(
            abandoned_background_smoke_legs(authoritative_reason),
            abandoned_background_smoke_legs(board_reason),
        )
        running_reason = "dispatched: Test stage running (#1426)"
        if prior_legs:
            running_reason = (
                f"{mute_smoke_tally(prior_legs)} — {running_reason}; "
                f"retry {prior_legs + 1} of {MUTE_SMOKE_LEG_BUDGET} after "
                f"{prior_legs} Test-stage leg(s) produced no verdict (#2272)"
            )
        if prior_env_legs:
            running_reason = (
                f"{environmental_smoke_tally(prior_env_legs)} — "
                f"{running_reason} ({prior_env_legs} of "
                f"{ENVIRONMENTAL_SMOKE_RETRY_BUDGET} consecutive "
                "environmental Test-stage death(s) so far, #3315)"
            )
        if prior_abandoned_legs:
            running_reason = (
                f"{abandoned_background_smoke_tally(prior_abandoned_legs)} — "
                f"{running_reason} ({prior_abandoned_legs} of "
                f"{ABANDONED_BACKGROUND_SMOKE_BUDGET} consecutive "
                "abandoned-background Test-stage leg(s) so far, #3737)"
            )

        record_test_verdict(
            assignment_id=completed.assignment_id,
            test_state="running",
            test_reason=running_reason,
        )
        completed.test_state = "running"
        completed.test_reason = running_reason

    return smoke_assignment


def _dispatch_smoke_fanout(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    touched: list[str],
    partitions: list[SmokePartition],
    unroutable: Sequence[UnroutableCapability] = (),
    http_client: httpx.Client | None = None,
    now: float | None = None,
    exclude_machines: frozenset[str] = frozenset(),
) -> list[Assignment]:
    """#3182: one smoke leg per capability partition — the fan-out
    `partition_capability_requirements` (#3177) routes for but never
    dispatched. Each leg is otherwise dispatched exactly like the single-leg
    path (`_walk_candidates_and_dispatch`: same #1672 full-candidate-list
    walk, same probe/POST handling) — what differs is bookkeeping: every
    leg's `issue_title` carries its own capability tag
    (`smoke_leg_issue_title`) so `coord.notify` can tell a fan-out leg's own
    verdict apart from the parent's, and the parent's `test_reason` carries
    the manifest `finalize_smoke_fanout` needs to fold them back together —
    see the module note above `smoke_leg_issue_title` for why.

    A partition with no dispatchable machine right now (every candidate
    transient, or none reachable) is left for a later tick — via
    `_find_leg_for_partition`'s per-partition dedupe, that tick fills in only
    the missing partition, never re-dispatching the ones that already
    succeeded. A partition every candidate DURABLY refuses (a `/health`
    probe contradiction, a missing `repo_paths` entry) is reported exactly
    like the single-leg unroutable case (`_report_unroutable_smoke`), naming
    that capability set — never a silent retry (#1678).

    *unroutable* (#3581 fix-round-1) is the OTHER, static flavour of the same
    "don't abort routable siblings" rule: capability sets that
    `partition_capability_requirements` could not even turn into a
    `SmokePartition` because NO configured machine declares them at all — the
    rollout-gap case the issue is named for (a `platforms`-bearing route with
    one OS not yet onboarded). `_dispatch_smoke_legs` used to report these and
    return `[]` BEFORE this function ever ran, which silently dropped every
    sibling platform partition that WAS routable too. Reported here instead,
    after every routable *partitions* entry above has already been
    dispatched — same place, same "report, don't drop" shape as the
    `blocking`/`unconfigured` loops below, and before the "running" stamp so
    a mixed round correctly lands on `TEST_STATE_BLOCKED` rather than a
    misleadingly clean "running" (see the comment above that stamp).

    #3298: the Test-stage command is resolved ONCE PER PARTITION, scoped to
    that partition's own `SmokePartition.files` — not once, up front, against
    the WHOLE diff's `touched` — so a `SmokeRule.command` declared on the
    rule that created one partition can win for only that partition's leg
    instead of leaking into every other leg in the fan-out. A repo with no
    rule-scoped `command` anywhere is unaffected: every partition then falls
    through the same `ci_command`/`default_command`/`test_command`
    precedence it always has, which does not vary with which files are
    passed, so this is a no-op for every repo that hasn't opted in.
    """
    smoke_cfg = getattr(config, "smoke_tests", SmokeTestsConfig())
    repo = config.repo(completed.repo_name)
    if repo is None:
        return []

    # #4467: the branch's live head SHA for THIS tick, resolved once up
    # front rather than once per partition — `_find_leg_for_partition`
    # needs it to tell a candidate leg that ran against the current head
    # apart from one that ran against a since-superseded one (a #241
    # conflict-fix push), and every freshly-dispatched leg below is anchored
    # to the SAME value so a LATER tick can make the same distinction.
    # Best-effort and `None` on anything inconclusive (no `repo.github`, no
    # branch, a `gh` hiccup) — `_find_leg_for_partition` already fails open
    # on `None`, the same #821/#1475 convention every other #1479 staleness
    # check follows, so this is a no-op (pre-#4467 behaviour) whenever the
    # live SHA can't be confirmed.
    current_head_sha = (
        github_ops.get_branch_sha(repo.github, completed.branch)
        if repo.github and completed.branch
        else None
    )
    if current_head_sha is not None and completed.assignment_id is not None:
        from coord.state import record_test_staleness_anchor  # noqa: PLC0415

        # `test_base_sha`/`test_patch_id=None` is deliberate, not an
        # accidental clobber: this row is about to go `running` (stamped
        # just below), so neither column means anything until a LATER
        # passed/skipped fold stamps them for real via
        # `_stamp_test_staleness_anchor` — only `test_head_sha` is read
        # back by anything before then (`_find_leg_for_partition`,
        # `evaluate_smoke_verdict`'s FAILED→STALE check).
        record_test_staleness_anchor(
            assignment_id=completed.assignment_id,
            test_head_sha=current_head_sha,
            test_base_sha=None,
            test_patch_id=None,
        )
        completed.test_head_sha = current_head_sha

    smoke_model_alias = config.models.default
    smoke_model_wire = config.models.resolve(smoke_model_alias)

    leg_manifest: list[tuple[str, tuple[str, ...], str | None]] = []
    new_legs: list[Assignment] = []
    blocking: list[tuple[list[str], list[SmokeAttempt]]] = []
    unconfigured: list[list[str]] = []

    # #4301: a capability set named in the parent's own `test_reason` by
    # `finalize_smoke_fanout`'s `SMOKE_TIMEOUT_RETRY_MARKER` already spent
    # its one low-load-timeout retry at this head — that partition's own
    # leg got cleared back to no-verdict for exactly this redispatch, at
    # `SMOKE_TIMEOUT_RETRY_MULTIPLIER`x the ordinary timeout (never the
    # ordinary one again, which is what just timed out on it).
    from coord.state import load_assignment_test_reason as _load_parent_test_reason  # noqa: PLC0415

    retried_tags = smoke_timeout_retried_capability_sets(
        _load_parent_test_reason(completed.assignment_id or "")
    )

    for partition in partitions:
        caps = list(partition.capabilities)
        partition_timeout_s = smoke_cfg.timeout_seconds
        if (
            partition_timeout_s
            and "+".join(sorted(partition.capabilities)) in retried_tags
        ):
            partition_timeout_s = partition_timeout_s * SMOKE_TIMEOUT_RETRY_MULTIPLIER

        # #3696: `command_stages` decomposes the repo's whole command into
        # capability-tagged steps, so a partition's own command is built by
        # claiming only ITS stages — checked first because it is strictly
        # more specific than anything `resolve_smoke_command` below can see
        # (that function has no notion of "this partition" at all, only
        # which files were touched). A repo with no `command_stages`
        # declared gets `None` here every time and falls straight through
        # to the pre-#3696 behaviour, unchanged.
        resolved = resolve_stage_command(smoke_cfg, partition, partitions)
        if resolved is None:
            # #3298: scope resolution to the files that put THIS partition
            # on the board — never the full diff's `touched` — so a
            # rule-scoped command is attributed to the one leg it was
            # written for. `partition.files` is never empty for a partition
            # this function actually returned (see `SmokePartition`'s
            # docstring); the `or touched` is a defensive fallback, not a
            # path this should ever take.
            resolved = resolve_smoke_command(
                repo, smoke_cfg, touched_files=list(partition.files) or touched,
            )
        smoke_command = resolved.command
        if smoke_command is None:
            # Skip this partition — `_report_unconfigured_smoke_command`
            # below logs and records the board-visible reason exactly once,
            # same convention as the `blocking`/`_report_unroutable_smoke`
            # path just below: no separate log here, or every unconfigured
            # partition would be logged twice.
            unconfigured.append(caps)
            continue
        if not resolved.ci_equivalent and repo.github:
            logger.warning(
                "dispatch_smoke: %s#%s — capability-partition leg %s Test "
                "verdict will NOT be CI-equivalent — running %s (%s) while "
                "CI runs whatever %s's workflows say. Set "
                "repos[%s].ci_command to the command CI runs (#2091).",
                completed.repo_name, completed.issue_number, caps,
                smoke_command, resolved.source, repo.github, repo.name,
            )

        existing = _find_leg_for_partition(
            board, repo_name=completed.repo_name, branch=completed.branch,
            capabilities=partition.capabilities,
            review_of_assignment_id=completed.assignment_id,
            current_head_sha=current_head_sha,
        )
        if existing is not None:
            # Already dispatched (still running, or already terminal) by an
            # earlier call for this same row — this tick just fills whatever
            # OTHER partition is still missing, never re-dispatches this one.
            leg_manifest.append(
                (existing.assignment_id or "", partition.capabilities, smoke_command)
            )
            continue

        # #3333: `_find_leg_for_partition` above is a READ of the board — two
        # ticks (`coord notify`, `coord drive-queue`, a drive session) that
        # both read "nothing dispatched yet" before either writes both fall
        # through to here and would both dispatch this exact partition. This
        # atomic `INSERT ... OR IGNORE` closes that window: exactly one
        # caller ever wins `claim_smoke_dispatch` for a given
        # `(work_assignment_id, capability_partition)` pair, mirroring
        # `claim_review_dispatch` (#3113). The loser skips this partition
        # entirely THIS tick rather than also spending a metered Test-stage
        # leg — a later tick's `_find_leg_for_partition` will find the
        # winner's leg once it has actually landed on the board.
        partition_tag = "+".join(sorted(partition.capabilities))
        from coord.state import (  # noqa: PLC0415
            claim_smoke_dispatch,
            release_smoke_dispatch_claim,
        )

        if not claim_smoke_dispatch(completed.assignment_id or "", partition_tag):
            logger.debug(
                "dispatch_smoke: %s#%s — lost the atomic dispatch-claim "
                "race for capability partition %s (#3333); another "
                "in-flight tick is dispatching it, leaving it for a later "
                "tick to pick up as `existing`.",
                completed.repo_name, completed.issue_number, caps,
            )
            continue

        candidates = rank_smoke_machines(
            caps, completed.repo_name, completed.machine_name, board, config,
            exclude_machines=exclude_machines,
        )

        def _build_briefing(
            is_worker: bool,
            native_unverified: list[str],
            _caps: list[str] = caps,
        ) -> str:
            return build_smoke_briefing(
                repo_github=repo.github,
                repo_name=repo.name,
                branch=completed.branch,
                issue_number=completed.issue_number,
                issue_title=completed.issue_title,
                smoke_command=smoke_command,
                required_caps=_caps,
                timeout_seconds=partition_timeout_s,
                is_worker=is_worker,
                command_source=resolved,
                # #3182: NEVER the parent — a fan-out leg self-recording onto
                # the shared parent row is exactly the concurrent-write race
                # this fan-out must not reintroduce (see the module note
                # above `smoke_leg_issue_title`). The leg's own id doesn't
                # exist yet at briefing-build time either way, so it is
                # identified purely from its `SMOKE:` marker/exit code in
                # `coord.notify`, once its own transition lands.
                parent_assignment_id=None,
                native_unverified=native_unverified,
            )

        # #3333 review (non-blocking): everything from here through the
        # `record_dispatched_assignment` write below runs with the claim
        # above already held. A `result is None` fall-through releases it
        # itself (nothing to persist). But an exception ANYWHERE in this
        # narrow window — a real `/assign` network call, `Assignment(...)`
        # construction, the DB write — would otherwise leave the claim held
        # with no assignment row and no manifest entry referencing it:
        # `release_smoke_claim_if_row_is_smoke_leg` can never find it (no
        # row exists), and `reset_work_test_state`'s manifest-driven release
        # can never find it either (it never made it into any manifest).
        # Recovery would require manual `smoke_claims` table surgery. Wrap
        # the whole window so any such exception releases the claim before
        # propagating, same as the ordinary `result is None` path just does
        # for the "no machine" case.
        try:
            result, attempts = _walk_candidates_and_dispatch(
                candidates,
                completed=completed, repo=repo, required_caps=caps,
                issue_title=smoke_leg_issue_title(completed.issue_title, partition.capabilities),
                build_briefing=_build_briefing,
                smoke_model_wire=smoke_model_wire,
                http_client=http_client,
                native_execution_capabilities=smoke_cfg.native_execution_capabilities,
                smoke_command=smoke_command,
                smoke_needs_judgement=smoke_needs_judgement(
                    caps, smoke_cfg.native_execution_capabilities,
                ),
                smoke_timeout_s=partition_timeout_s,
                max_load_per_core=smoke_cfg.max_load_per_core,
            )

            if result is None:
                # #3333: won the claim above but dispatched nothing with it —
                # release it so a LATER tick (this partition still needs a leg
                # either way) isn't permanently blocked by an orphaned claim
                # nothing will ever fulfill.
                release_smoke_dispatch_claim(completed.assignment_id or "", partition_tag)
                transient = any(a.transient for a in attempts)
                if transient or not attempts:
                    logger.warning(
                        "dispatch_smoke: %s#%s — capability set %s (fan-out leg) "
                        "found no reachable machine this tick; %d attempt(s): "
                        "%s. Leaving it for a later tick (#1672).",
                        completed.repo_name, completed.issue_number, caps,
                        len(attempts), "; ".join(a.describe() for a in attempts),
                    )
                else:
                    blocking.append((caps, attempts))
                continue

            choice, briefing, agent_response = result
            leg_id = agent_response.get("id") or uuid.uuid4().hex[:12]
            # Escape a literal backtick in the resolved command so it cannot
            # prematurely close the backtick-fenced span below — this
            # `test_reason` is informational display text only (the manifest
            # carries the authoritative base64-encoded copy), but a broken
            # fence is an easy, easily-avoided papercut.
            escaped_smoke_command = smoke_command.replace("`", "\\`")
            leg_assignment = Assignment(
                machine_name=choice.machine.name,
                repo_name=completed.repo_name,
                issue_number=completed.issue_number,
                issue_title=smoke_leg_issue_title(completed.issue_title, partition.capabilities),
                files_allowed=[],
                files_forbidden=[],
                briefing=briefing,
                assignment_id=leg_id,
                status="running",
                branch=completed.branch,
                pr_url=completed.pr_url,
                dispatched_at=now if now is not None else time.time(),
                type="smoke",
                review_target=completed.branch,
                review_of_assignment_id=completed.assignment_id,
                model=smoke_model_alias,
                test_state="running",
                test_reason=(
                    f"Test stage leg running — capability set {caps} using "
                    f"`{escaped_smoke_command}` (#3182/#3298)"
                ),
            )
            board.active.append(leg_assignment)

            from coord.state import record_dispatched_assignment  # noqa: PLC0415

            record_dispatched_assignment(assignment=leg_assignment, repo_github=repo.github)
            # #4467: anchor THIS leg to the head it is actually running
            # against — independent of whether it eventually passes or
            # fails — so a LATER tick's `_find_leg_for_partition` can tell
            # it apart from a leg dispatched before a since-landed push.
            if current_head_sha is not None:
                from coord.state import record_test_staleness_anchor  # noqa: PLC0415

                record_test_staleness_anchor(
                    assignment_id=leg_id,
                    test_head_sha=current_head_sha,
                    test_base_sha=None,
                    test_patch_id=None,
                )
                leg_assignment.test_head_sha = current_head_sha
        except Exception:
            release_smoke_dispatch_claim(completed.assignment_id or "", partition_tag)
            raise
        leg_manifest.append((leg_id, partition.capabilities, smoke_command))
        new_legs.append(leg_assignment)

    # A partition every candidate durably refused — report it exactly like
    # the single-leg unroutable case, naming that capability set. (One report
    # per blocked partition; each is independently idempotent.)
    for caps, attempts in blocking:
        _report_unroutable_smoke(completed, caps, attempts)

    # A partition whose own files resolve to NO smoke command at all — a
    # `coordinator.yml` config gap, never a routing puzzle (#3298). Reported
    # per partition, naming it, so a misconfiguration on one platform is
    # never silently attributed to the whole fan-out.
    for caps in unconfigured:
        _report_unconfigured_smoke_command(completed, caps)

    # #3581 fix-round-1: capability sets `partition_capability_requirements`
    # found NO configured machine for at all (e.g. a `platforms` entry with
    # no capable host for that OS) — reported here, AFTER every routable
    # partition above has already been dispatched, so this never drops the
    # sibling partitions that WERE routable. One report, same idempotent
    # once-per-row guard `_report_unroutable_partitions` already has.
    if unroutable:
        _report_unroutable_partitions(completed, list(unroutable))

    # Stamp the parent's aggregate "running" — carrying the manifest so
    # `finalize_smoke_fanout` can find every leg again from just this row —
    # covering EVERY known partition so far, even on a partial round (some
    # partition still missing a machine). #1819: never over a terminal
    # verdict already on the row. TEST_STATE_BLOCKED is included alongside
    # ("passed", "skipped", "failed") — NOT just those three — because a
    # mixed round (one partition durably unroutable via
    # `_report_unroutable_smoke`, or one capability set no machine declares
    # at all via `_report_unroutable_partitions` — #3581 — either above, a
    # sibling partition dispatched fine) leaves `completed.test_state`
    # freshly set to TEST_STATE_BLOCKED by that very call, a few lines up, in
    # this same synchronous invocation. Without
    # this exclusion the unconditional "running" stamp below would silently
    # clobber that blocked verdict back to "running" on the very next line,
    # AND the blocked partition is never added to `leg_manifest` (only
    # dispatched/already-existing legs are), so the manifest this stamp
    # writes would name only the routable partitions — `finalize_smoke_fanout`
    # would later see every *listed* leg terminal and resolve the aggregate
    # to e.g. "passed" with zero awareness the blocked partition ever
    # existed (#3182 review). Leaving the row at TEST_STATE_BLOCKED instead
    # keeps the failure loud and permanent: nothing else in this module
    # revisits a `blocked` parent row to relax it back to "running" or
    # "passed" — only an explicit `coord diagnose --stage test --reset`
    # clears it, same as the single-leg unroutable case.
    if leg_manifest and completed.assignment_id is not None and completed.test_state not in (
        "passed", "skipped", "failed", TEST_STATE_BLOCKED,
    ):
        from coord.state import merge_smoke_fanout_manifest  # noqa: PLC0415

        # #3333 review: this call's own `leg_manifest` only ever names the
        # partitions IT found already-existing or itself claimed-and-
        # dispatched THIS round — a concurrent call racing on a DIFFERENT
        # partition of the SAME parent has an equally partial view of its
        # own (the atomic `claim_smoke_dispatch` above is scoped per
        # partition, on purpose, precisely so two such calls can each win a
        # DIFFERENT partition rather than one starving the other). Writing
        # `leg_manifest` straight to `test_reason` here let whichever call's
        # write landed LAST silently erase the other's real, live leg from
        # the parent's manifest forever — nothing else ever re-derives it,
        # so that leg's eventual pass/fail was never folded into the
        # aggregate at all. `merge_smoke_fanout_manifest` instead performs
        # the read-current-manifest / merge-in *this call's* entries /
        # write-back cycle as ONE atomic step on whichever DB is canonical,
        # so the LAST call to reach this line always folds in every
        # partition any concurrent call has already committed.
        final_test_state, final_test_reason = merge_smoke_fanout_manifest(
            assignment_id=completed.assignment_id,
            new_entries=leg_manifest,
            total_partitions=len(partitions),
        )
        # Mirror whatever the row ACTUALLY ends up holding — which may
        # not be "running" with THIS call's own text: another call may have
        # already merged a superset (or a human/`finalize_smoke_fanout` may
        # have landed a terminal verdict in between). `dispatch_pending_
        # smoke`'s caller (`coord.notify._dispatch_board_pending_smoke`) can
        # follow this call with a bulk `write_board(board)` upsert of the
        # WHOLE in-memory board — if `completed.test_reason` here still held
        # only this call's partial view, that later upsert would silently
        # re-clobber the just-merged (or terminal) DB row right back down,
        # reproducing the exact bug this fix closes through a different seam.
        if final_test_state is not None:
            completed.test_state = final_test_state
        if final_test_reason is not None:
            completed.test_reason = final_test_reason

    return new_legs


# ── Bulk dispatch (#1426) ────────────────────────────────────────────────────


def _promote_advisory_row_if_commits_present(
    completed: Assignment, config: Config
) -> bool:
    """#3099: promote one ``status='advisory'`` row to ``'done'`` in place,
    IFF its branch is confirmed to carry commits ahead of the base branch —
    the #1357 false-positive signature.

    Mutates ``completed`` (the in-memory board row) AND persists the same
    two fields to the DB via :func:`coord.state.promote_advisory_with_commits`
    so the promotion survives even a tick that goes on to skip dispatching
    Test for this row for an unrelated reason (no capability-matched
    machine this pass, a dedupe hit, ...) — mirroring how `dispatch_smoke`
    itself already persists `test_state='running'`/`'blocked'` directly
    rather than relying solely on the caller's `if dispatched: write_board`.

    Returns whether the row is (now) eligible to fall through to the
    ordinary `status == 'done'` handling below — ``False`` for a genuinely
    empty branch (``ahead == 0``) or an unconfirmable one (``ahead is
    None``, e.g. a transient `gh api compare` failure or a repo missing
    from `config`), both of which are left at `'advisory'` for a LATER pass
    (or an operator) to resolve rather than guessed at here.
    """
    if not completed.assignment_id:
        return False
    ahead = github_ops.branch_commits_ahead_for_assignment(completed, config)
    if not (isinstance(ahead, int) and not isinstance(ahead, bool) and ahead > 0):
        return False
    from coord.state import promote_advisory_with_commits

    if not promote_advisory_with_commits(completed.assignment_id):
        # Lost a race — some other writer already moved this row off
        # 'advisory' (e.g. an operator's `coord retry`/`coord assign
        # --force` between this scan starting and this UPDATE running).
        # Don't guess at what it became; the normal `status != 'done'`
        # check right after this call handles every outcome correctly.
        return False
    completed.status = "done"
    if completed.review_state == "advisory":
        completed.review_state = None
    logger.info(
        "dispatch_pending_smoke: promoted %s#%s row %s from 'advisory' to "
        "'done' — branch %r carries %d confirmed commit(s) ahead of base "
        "(the #1357 signature, #3099).",
        completed.repo_name, completed.issue_number, completed.assignment_id,
        completed.branch, ahead,
    )
    return True


#: #3949: how long a work row may sit `status="done"` with NO completion
#: record (`coord.state.load_notified`'s ledger — written by `coord.notify.
#: post_transition`'s own `EVENT_COMPLETION`/`EVENT_ADVISORY`/... handling,
#: the step that posts the completion comment and runs the #1076/#1152
#: test-gate backfill) before :func:`dispatch_pending_smoke` dispatches the
#: Test stage for it anyway. Bounded, not unconditional: a `coord serve`
#: daemon tick runs `coord.reconcile.reconcile_completed_assignments` (the
#: `passive_reconcile` sweep that flips `running`→`done` from the agent's
#: own bare status poll) and `coord.notify.run_drain` (where the completion
#: record above actually lands) as TWO SEPARATE steps of the SAME tick —
#: Test dispatch is a documented "head start" that runs BEFORE `run_drain`'s
#: own transition detection (#2975) — so waiting for the completion record
#: unconditionally would strand a row forever if that record is ever lost
#: (a crashed drain pass, `coord-notify.timer` disabled fleet-wide). A few
#: drain cycles (`COORD_NOTIFY_DRAIN_INTERVAL`, default 60s) is ample time
#: for the ordinary case to resolve on its own.
TEST_DISPATCH_COMPLETION_WAIT_SECONDS = 180.0


def _work_completion_outstanding(
    completed: Assignment,
    notified_ledger: dict,
    *,
    now: float,
) -> str | None:
    """#3949: why *completed* — a work(-like) row already flipped
    ``status="done"`` — must NOT get its first Test-stage dispatch just
    yet, or ``None`` when it may proceed.

    claude-coordinator#3917 (#3920): both incidents' Test leg was dispatched
    while the work worker's own completion was still being processed —
    `coord.reconcile.reconcile_completed_assignments` (`passive_reconcile`)
    had flipped the row to `done` from a bare agent-status poll, but
    nothing had yet run the SLOWER completion path (`coord.notify.
    post_transition`'s `EVENT_COMPLETION` handling) that posts the
    completion comment, backfills the test gate, and — not incidentally —
    is what finishes the agent's own bookkeeping for the machine the
    worker just ran on. Dispatching Test into that window, often onto the
    SAME machine (`pick_smoke_machine`'s `prefer_worker` default, #1402,
    "its build cache is warm"), raced the agent's own teardown there and
    produced exactly the kind of environment-setup failure #3949's sibling
    fix (`_setup_failure_reason`) now also stops from being misrecorded as
    a genuine test result.

    Returns a short, log-ready reason naming the gap when *completed*'s own
    assignment id is absent from *notified_ledger* AND the bounded wait
    (:data:`TEST_DISPATCH_COMPLETION_WAIT_SECONDS`) since it went terminal
    has not yet elapsed — the caller should defer this row to a later tick.
    Once EITHER condition flips (the notification lands, or the wait
    expires), this returns ``None`` so a lost notification can never
    strand the row: the acceptance bar is "dispatch once the completion
    arrives, or once the bounded wait expires", never "wait forever".
    """
    if completed.assignment_id in notified_ledger:
        return None
    anchor = completed.finished_at
    if anchor is None:
        # No timestamp to bound the wait against at all — never block
        # dispatch on a measurement this function cannot make; the
        # #1426 auto-queue behaviour predating this gate already covered
        # this shape.
        return None
    elapsed = now - anchor
    if elapsed >= TEST_DISPATCH_COMPLETION_WAIT_SECONDS:
        return None
    return (
        f"the work worker's own completion record hasn't landed yet "
        f"({elapsed:.0f}s of the {TEST_DISPATCH_COMPLETION_WAIT_SECONDS:.0f}s "
        "bounded wait elapsed, #3949)"
    )


def dispatch_pending_smoke(
    board: Board,
    config: Config,
    *,
    now: float | None = None,
    gh_ops: "GhOps | None" = None,
    issue_liveness_fetcher: (
        Callable[[str, int, str | None], tuple[bool, bool]] | None
    ) = None,
) -> list[Assignment]:
    """Bulk Test-stage dispatch — the smoke analogue of
    :func:`coord.review.dispatch_pending_reviews`.

    #3949: a row's very FIRST Test dispatch is additionally held while the
    work worker's own completion is outstanding — see
    :func:`_work_completion_outstanding` for the incident and the bound.
    A re-dispatch (a #3309-stale verdict, a #4098 precheck resolving) never
    waits: that work completion was notified ticks or days ago.

    Scans the FULL completed backlog on `board` (not just rows that just
    transitioned this pass) for work-like completions with no FRESH test
    verdict yet, and dispatches a smoke assignment for each eligible one via
    :func:`dispatch_smoke` (which itself enforces `auto_queue`, the #459-style
    dedupe via `has_active_followup`, and capability routing).

    This is the single choke point both `reconcile()` (human-invoked `coord
    resume`) and `coord notify` (the unattended 5-minute timer) route bulk
    Test-stage dispatch through — mirroring `dispatch_pending_reviews`
    exactly. Before this, `dispatch_smoke` was only ever called from
    `reconcile()`'s per-item loop over that pass's newly-done rows, so a
    thin-client/timer-only setup with nobody running `coord resume` never
    dispatched the Test stage at all — the gap `drive-issue.sh` had to paper
    over with a local `scripts/coord-test-runner.sh` subprocess (#1395).

    #3309: a row carrying a recorded ``passed``/``failed``/``skipped``
    verdict is skipped UNLESS :func:`_test_verdict_is_stale` says that
    verdict is #1479-stale (a rebase moved the base or the branch out from
    under it) — see that function for why "stale" and "missing"/"unknown"
    get different treatment. *gh_ops* backs that live SHA comparison; the
    default ``None`` fails open (no live lookup, a recorded verdict is never
    treated as stale — identical to this function's behaviour before #3309),
    matching the #821/#1475 convention every other #1479 staleness check
    follows. Production callers (`coord.notify`, `coord.reconcile`) pass the
    real :mod:`coord.github_ops` explicitly, the same module every other
    live gate check in this codebase hands `merge_queue`'s gate functions.

    #3375: *issue_liveness_fetcher* is the SAME opt-in
    ``(repo_name, issue_number, branch) -> (issue_closed, branch_merged)``
    contract `coord.dispatch_liveness.check_dispatch_liveness` already
    gates `coord.dispatch.dispatch()` with (#3376) — but this stage never
    went through that call path. #3436: *branch* is `completed.branch` —
    the row's own branch, not merely some `issue-{N}-*` sibling — so a
    zero-commit review-leg branch cut from the default branch can no
    longer masquerade as "this issue's work already merged" and
    permanently skip the Test stage for the real, unmerged work branch.
    `dispatch_smoke`/`_dispatch_smoke_legs` POST
    straight to a machine's `/assign` over `httpx`, so #3376's dispatch-time
    gate never saw a Test-stage dispatch at all, and the five-smoke-agents
    incident that motivated both issues could still reproduce after #3376
    landed. Checked once per eligible row here, BEFORE any candidate is
    walked or any machine chosen (`_dispatch_smoke_legs` needs no machine
    name to know the issue is closed or the branch already merged) — a hit
    records a `skipped` verdict (there is nothing left to gate) via
    `record_test_verdict` and an audit row via
    `coord.dispatch_liveness.record_dispatch_refusal`, and the row is left
    alone rather than walking the candidate list for nothing. Default
    ``None`` refuses nothing — identical to every pre-#3375 caller.

    A confirmed-stale verdict is **cleared** (``record_test_verdict(...,
    test_state=None)``, mirrored in-memory on ``completed.test_state``)
    *before* the re-dispatch, not left in place — so the row reads
    "running"/unset for the duration of the new leg instead of still showing
    the old terminal verdict. Leaving the old verdict in place would (a) trip
    `_dispatch_smoke_single_leg`'s #1819 guard, which refuses to stamp
    "running" over any terminal verdict, so the new leg would never be
    recorded as in-flight and every following tick would re-probe and
    re-dispatch again; and (b) on completion, make
    `coord.notify._record_smoke_verdict` see the stale verdict as
    "already terminal", wrongly credit it to the worker's own `coord test`
    (#2217/#2464), and skip reading the new worker's actual verdict entirely
    — silently laundering a stale pass into a fresh-anchored one.

    Returns the list of smoke `Assignment`s actually dispatched. The caller
    is responsible for persisting the board.
    """
    smoke_cfg = getattr(config, "smoke_tests", None)
    if smoke_cfg is None or not smoke_cfg.auto_queue:
        return []

    from coord.state import (
        get_issue_test_mode,
        load_assignment_test_anchors,
        load_assignment_test_reason,
        load_assignment_test_state,
        load_notified,
    )

    # #3949: loaded ONCE for the whole scan (mirrors every other per-tick
    # lookup in this function, e.g. `get_issue_test_mode`) — the completion
    # ledger a row's assignment id lands in once `coord.notify.
    # post_transition` has processed its own completion, never per-row.
    notified_ledger = load_notified()
    effective_now = now if now is not None else time.time()

    dispatched: list[Assignment] = []
    for completed in board.completed:
        if completed.type not in WORK_LIKE_TYPES:
            continue
        if completed.status == "advisory":
            # #3099: an ADVISORY row whose branch demonstrably carries
            # commits is the #1357 false positive — `coord drive
            # --accept-advisory` already treats it as a good `done` that
            # got mis-flagged and falls through to the Test/Review/Merge
            # gates (`coord.drive._decide_advisory`), but the driver never
            # dispatches those stages itself (this function does, for
            # Test) — and this loop used to skip every `advisory` row
            # unconditionally, right below. That left the row stuck
            # forever: the driver prints "proceeding per
            # --accept-advisory" every poll, and nothing downstream ever
            # moves, because `status` never actually became `'done'`.
            #
            # The daemon has no session-scoped `--accept-advisory` flag to
            # consult (this runs unattended, independent of any particular
            # `coord drive` invocation), so it uses the same OBJECTIVE
            # signal `_decide_advisory` itself gates on: a confirmed,
            # positive commit count ahead of the base branch (#2553's
            # `branch_commits_ahead_for_assignment` — a `gh api compare`
            # call, no local checkout needed, unlike `coord.drive`'s own
            # git-based verifier). `ahead in (0, None)` — genuinely empty,
            # or unconfirmable — is left alone on purpose: those are
            # #2416's bounded `coord retry` loop's and #2426's "could not
            # verify, wait" case's territory respectively, not this one's.
            if not _promote_advisory_row_if_commits_present(completed, config):
                continue
        if completed.status != "done":
            continue

        # #3657: isolate this row's processing. Any one row's dispatch-
        # time work below does live `gh` round trips (`_test_verdict_is_
        # stale`, the `#3375` liveness fetcher) and can raise — review
        # dispatch already isolates each row this way for the identical
        # reason (#3668, `dispatch_pending_reviews`): without it, one
        # poisoned row's exception propagates out of this `for` loop and
        # aborts dispatch for every OTHER eligible row behind it on this
        # pass — and since `board.completed` is scanned in the same order
        # every ~60s tick, the same row re-aborts the identical call
        # indefinitely, starving the whole Test-stage backlog with no
        # smoke, no review, and no CI-fix round ever dispatched (#3657).
        # #4532: which machine(s) THIS row's re-dispatch, if any, should
        # avoid — populated only for a baseline-red-inconclusive re-dispatch
        # below; every other row dispatches with no exclusion, identical to
        # before this existed.
        exclude_machines: frozenset[str] = frozenset()
        try:
            # #3343/#4505: refresh `test_state`, `test_reason`, and the
            # #1479 freshness anchors (`test_head_sha`/`test_base_sha`/
            # `test_patch_id`) from the authoritative single-row store right
            # before evaluating any of them below. `completed` is a snapshot
            # taken once at the start of this tick, and a verdict landing on
            # this row mid-scan is invisible to it otherwise. All four
            # fields are refreshed together because a terminal
            # `passed`/`skipped` verdict always stamps its anchors in the
            # SAME write as `test_state`/`test_reason`
            # (`_record_test_verdict_local`) — refreshing the state without
            # the anchors lets a fresh pass get checked for #1479 staleness
            # against the PREVIOUS leg's SHAs. `None` (row unknown, or a
            # remote read failed) is left as-is per field, never worse than
            # what this loop already tolerated before #3343.
            if completed.assignment_id is not None:
                fresh_test_state = load_assignment_test_state(completed.assignment_id)
                if fresh_test_state is not None:
                    completed.test_state = fresh_test_state
                fresh_test_reason = load_assignment_test_reason(completed.assignment_id)
                if fresh_test_reason is not None:
                    completed.test_reason = fresh_test_reason
                fresh_head_sha, fresh_base_sha, fresh_patch_id = (
                    load_assignment_test_anchors(completed.assignment_id)
                )
                if fresh_head_sha is not None:
                    completed.test_head_sha = fresh_head_sha
                if fresh_base_sha is not None:
                    completed.test_base_sha = fresh_base_sha
                if fresh_patch_id is not None:
                    completed.test_patch_id = fresh_patch_id

            # #4505: a row a LATER work-like row has superseded on the same
            # branch (#1819) is never a dispatch target — `_dispatch_smoke_
            # legs` already refuses it, but only AFTER this function's own
            # #3309 staleness handling below has done a live `gh` round
            # trip and CLEARED the superseded row's verdict back to `None`
            # "for re-dispatch", a dispatch that then never happens. That
            # silent clear is what let this function re-process the same
            # superseded row, with a fresh live SHA probe, every tick
            # forever. Checked here, before any of that work runs, so a
            # superseded row is left completely untouched.
            from coord.claim import superseding_work_row as _superseding_work_row  # noqa: PLC0415

            _superseded_by = _superseding_work_row(board, completed)
            if _superseded_by is not None:
                logger.debug(
                    "dispatch_pending_smoke: skipping %s#%s row %s — "
                    "superseded on branch %s by the later work row %s "
                    "(#1819/#4505).",
                    completed.repo_name, completed.issue_number,
                    completed.assignment_id, completed.branch,
                    getattr(_superseded_by, "assignment_id", None),
                )
                continue

            # #3949: captured BEFORE the #4098 precheck / #3309 staleness
            # handling below can reset `completed.test_state` back to
            # `None` for a RE-dispatch — this must stay `True` only for a
            # row that has never carried any Test-stage verdict at all, the
            # one shape the #3949 completion-outstanding gate just below
            # applies to (a re-dispatch's own work completion landed, and
            # was notified, long ago).
            never_dispatched = completed.test_state is None

            # #4098: a "running" row might be an in-flight pre-Test
            # cross-platform precheck round rather than an ordinary Test
            # leg — poll it before falling into the unconditional skip below.
            # `precheck_resolved_pass` survives to the `_dispatch_smoke_legs`
            # call at the bottom of this row's processing, so a freshly
            # cleared pass doesn't immediately re-trigger the same round.
            precheck_resolved_pass = False
            if completed.test_state == "running":
                precheck_outcome = _resolve_cross_platform_precheck(completed, board)
                if precheck_outcome == "passed":
                    precheck_resolved_pass = True
                    # Falls through below exactly like a fresh, never-
                    # dispatched row: `_resolve_cross_platform_precheck`
                    # already cleared `completed.test_state` to `None`.
                elif precheck_outcome in ("pending", "failed"):
                    # "pending": still waiting on at least one leg — wait,
                    # same as an ordinary in-flight Test leg.
                    # "failed": already folded onto this row as a terminal
                    # `test_state="failed"` — `coord drive`'s existing
                    # triage-first routing takes it from here.
                    continue
                # `None` falls through to the unconditional "running" skip
                # just below — this is an ordinary in-flight Test leg (or
                # an interactive --smoke-of session), not a #4098 precheck.

            if completed.test_state in (TEST_STATE_BLOCKED, "running"):
                # "running" — someone (an interactive --smoke-of session, or a
                # smoke assignment already in flight) is genuinely handling this
                # row right now; skip unconditionally, no re-probing needed.
                #
                # #1672: "blocked" is also what makes the unroutable report fire
                # ONCE. `dispatch_smoke` records `test_state="blocked"` when no
                # capability-matched machine can take the stage, so the next tick
                # lands here and skips instead of re-probing a fleet that is
                # still broken and re-logging the identical refusal every 30 s
                # (#1678). Clearing it (`coord diagnose <repo> <issue> --stage
                # test --reset`) puts the row back in this scan.
                continue
            if completed.test_state is not None:
                # A terminal verdict exists ("passed"/"failed"/"skipped"). Before
                # #3309 presence alone was enough to skip forever — but a
                # "passed" verdict can go #1479-stale the moment the merge base
                # moves (a #241 conflict-fix rebase), and once the drive that
                # recorded it has exited nothing else ever asks for a fresh one:
                # the merge gate then reports `smoke_required` against a row this
                # producer, its only automatic source, believes is already
                # handled — and it deadlocks silently forever. Re-dispatch only
                # when the SAME staleness predicate the merge gate applies
                # (`_test_verdict_is_stale`, #1479) confirms the recorded verdict
                # is genuinely stale — never merely because it's missing or
                # unconfirmable (see that function's docstring).
                if not _test_verdict_is_stale(completed, board, config, gh_ops):
                    continue
                logger.info(
                    "dispatch_pending_smoke: %s#%s row %s carries a %r Test "
                    "verdict recorded against a base/branch that has since "
                    "moved (#1479) — re-dispatching instead of deadlocking "
                    "against the merge gate's `smoke_required` (#3309).",
                    completed.repo_name, completed.issue_number,
                    completed.assignment_id, completed.test_state,
                )
                # Clear the stale verdict BEFORE dispatching the re-run — both
                # the persisted row (`record_test_verdict(test_state=None)`, the
                # same "make this row eligible for re-dispatch" step every other
                # clearer in this codebase already takes: `coord/reconcile.py`'s
                # environmental-death clear, `coord/notify.py`'s mute-leg-budget
                # clear) and the in-memory `completed.test_state` this loop
                # itself is about to hand to `_dispatch_smoke_legs`.
                #
                # Skipping this step left the stale "passed" sitting on the row
                # for the ENTIRE duration of the new run: `_dispatch_smoke_single_
                # leg`'s own #1819 guard (never stamp "running" over a terminal
                # verdict) would refuse to record the new leg as in-flight, so
                # every subsequent tick still saw "passed" and kept re-dispatching,
                # AND — far worse — when the new leg completed,
                # `coord.notify._record_smoke_verdict` would wrongly conclude the
                # worker self-recorded it via `coord test` (#2217/#2464's branch)
                # and never inspect the new worker's actual `SMOKE:` verdict at
                # all. Clearing it here makes the row read "running" (or unset)
                # until the new leg's own verdict lands, exactly like every other
                # re-dispatch path.
                if completed.assignment_id is not None:
                    from coord.state import record_test_verdict  # noqa: PLC0415

                    # #4505: `_test_verdict_is_stale` just above did a live
                    # `gh` round trip — re-read the authoritative
                    # `test_state`/`test_reason` ONE MORE TIME, right before
                    # this destructive clear, and defer to the next tick if
                    # either changed since — otherwise a fresh verdict that
                    # landed while the probe was in flight gets silently
                    # destroyed. Compared against `fresh_test_state`/
                    # `fresh_test_reason` (the RAW values the top-of-loop
                    # refresh loaded, i.e. what `_test_verdict_is_stale`
                    # actually evaluated) rather than `completed.test_state`/
                    # `completed.test_reason`: those two skip the overwrite
                    # when a field's fresh read is `None`, so they can still
                    # hold the ORIGINAL stale snapshot value — comparing
                    # against them would read a genuinely-unchanged `None`
                    # reason as "changed" forever and never clear a truly
                    # stale verdict.
                    _authoritative_before_clear = load_assignment_test_state(
                        completed.assignment_id
                    )
                    _reason_before_clear = load_assignment_test_reason(
                        completed.assignment_id
                    )
                    _verdict_changed_during_probe = (
                        _authoritative_before_clear is not None
                        and (
                            _authoritative_before_clear != fresh_test_state
                            or _reason_before_clear != fresh_test_reason
                        )
                    )
                    if _verdict_changed_during_probe:
                        logger.info(
                            "dispatch_pending_smoke: %s#%s row %s's Test "
                            "verdict changed (state %r -> %r, reason %r -> "
                            "%r) while the #1479 staleness probe was in "
                            "flight — leaving it untouched this tick "
                            "(#4505) rather than clearing a verdict that "
                            "may no longer be the one just judged stale.",
                            completed.repo_name, completed.issue_number,
                            completed.assignment_id, fresh_test_state,
                            _authoritative_before_clear, fresh_test_reason,
                            _reason_before_clear,
                        )
                        continue
                    # #4532: a baseline-red-inconclusive re-dispatch (as
                    # opposed to an ordinary #1479-stale one) should prefer a
                    # machine OTHER than the one that just returned red — a
                    # host whose own merge-base is red proves nothing by
                    # running the identical suite again. `test_confirmation`
                    # is not part of the top-of-loop refresh above (only
                    # `test_state`/`test_reason`/the #1479 anchors are), so
                    # read it fresh here rather than trust the possibly-
                    # stale in-memory `completed.test_confirmation`.
                    from coord.state import (  # noqa: PLC0415
                        load_assignment_test_confirmation,
                    )

                    is_baseline_red_reroute = (
                        load_assignment_test_confirmation(completed.assignment_id)
                        == "baseline_red"
                    )
                    red_host = None
                    if is_baseline_red_reroute:
                        red_host = _baseline_red_verdict_host(completed, board)
                        if red_host:
                            exclude_machines = frozenset({red_host})
                        logger.info(
                            "dispatch_pending_smoke: %s#%s row %s's Test "
                            "verdict is baseline-red-inconclusive (#4532) — "
                            "re-dispatching with %s excluded from routing.",
                            completed.repo_name, completed.issue_number,
                            completed.assignment_id, red_host or "<unknown host>",
                        )
                    clear_reason = (
                        (
                            f"Cleared a baseline-red-inconclusive (#4532) Test "
                            f"verdict for re-dispatch on a different machine — "
                            f"{red_host or 'the host that recorded it'} proved "
                            "nothing about the branch, only that its own "
                            "merge-base is red right now."
                        )
                        if is_baseline_red_reroute
                        else (
                            f"Cleared a #1479-stale {completed.test_state!r} Test "
                            "verdict for re-dispatch — the recorded verdict was "
                            "against a base/branch that has since moved (#3309)."
                        )
                    )
                    record_test_verdict(
                        assignment_id=completed.assignment_id,
                        test_state=None,
                        test_reason=clear_reason,
                    )
                completed.test_state = None

            # #685: per-issue test-mode policy gates auto-smoke dispatch.
            #   test-mode:auto  → headless smoke (auto-dispatch here).
            #   test-mode:smoke → skip; the TUI offers the interactive smoke agent.
            #   no label        → no policy set → respect auto_queue (back-compat).
            test_mode = get_issue_test_mode(completed.repo_name, completed.issue_number)
            if test_mode == "smoke":
                # #2024: say so. This skip is CORRECT (the policy asked for a
                # human-attended Test stage) but it was completely silent, and
                # silence here is what dead-ends an unattended `--fix-of` round:
                # review dispatch is held until this row carries a passed/skipped
                # verdict (`pipeline.test_precedes_review`), and under this policy
                # no automatic component will ever produce one. Round 0 gets
                # attended because a human is watching; rounds 1..N complete at 3am
                # and sit there (vimcode#635: 25 min, then 160 min). The DRIVER now
                # recognises the shape from the same label and escalates instead of
                # counting (`coord.dead_end` shape 3) — this line is the daemon-side
                # half of the same statement, for whoever reads the log first.
                #
                # Deliberately NOT widened to "dispatch anyway for fix rounds":
                # that would silently override an explicit per-issue policy. The
                # answer to "nobody will produce a verdict" is to SAY so, not to
                # take the decision away from the operator who set the label.
                #
                # ONCE per row per process, not once per tick — #1678 is the
                # standing lesson that a refusal re-logged every 30 s against a
                # state that cannot change is its own kind of noise (this row can
                # sit here for hours by design). The daemon is long-lived, so the
                # set is the right lifetime; a restart re-states it, which is
                # exactly when an operator wants to hear it again.
                if completed.assignment_id in _TEST_MODE_SKIP_LOGGED:
                    continue
                if completed.assignment_id:
                    _TEST_MODE_SKIP_LOGGED.add(completed.assignment_id)
                logger.info(
                    "dispatch_pending_smoke: skipping %s#%s row %s — issue is "
                    "labelled `test-mode:smoke`, so the headless Test stage is off "
                    "for it by policy (#685) and NOTHING automatic will record a "
                    "verdict. Review dispatch stays held until one exists: `coord "
                    "test %s --passed|--skipped`, or run the attended stage with "
                    "`coord assign <machine> %s %s --smoke-of %s --interactive` "
                    "(#2024).",
                    completed.repo_name, completed.issue_number,
                    completed.assignment_id, completed.assignment_id,
                    completed.repo_name, completed.issue_number,
                    completed.assignment_id,
                )
                continue

            # #3375: refuse to dispatch a Test stage for a row whose issue has
            # already closed or whose branch has already merged — the liveness
            # precondition #3376 built for `coord.dispatch.dispatch()` but never
            # reached this stage, because smoke dispatch never calls it (see the
            # docstring above). Checked here, right before candidate walking,
            # because it needs no machine selection to answer. A hit records a
            # `skipped` verdict (there is nothing left for a Test verdict to
            # gate) instead of `None`/leaving it unset — leaving it unset would
            # re-enter this exact row on the very next tick and re-probe GitHub
            # forever for an answer that cannot change back.
            #
            # #3416: that `skipped` write is only correct when the row has NO
            # verdict yet. A liveness refusal fires on "issue closed OR branch
            # already merged" — a row can reach here carrying a real, terminal
            # verdict (`passed`/`failed`/`blocked`) recorded moments earlier by
            # `coord test`, and stamping `skipped` over it would destroy the
            # only evidence a suite was ever run (#3357 exists precisely so
            # `passed` reads differently from "nobody checked"), and — worse —
            # would silently turn a gate-BLOCKING `failed` into a gate-
            # SATISFYING `skipped`. Re-read the authoritative persisted state
            # right here rather than trusting `completed.test_state` (a
            # snapshot taken at the top of this loop, refreshed once at #3343
            # but not since): fill `skipped` only when that read comes back
            # empty; a terminal verdict is left exactly as it is, and the
            # refusal is still recorded via `record_dispatch_refusal` below so
            # it stays visible in the audit trail even when it changes nothing
            # on the row.
            if issue_liveness_fetcher is not None:
                from coord.dispatch_liveness import (  # noqa: PLC0415
                    check_dispatch_liveness,
                    record_dispatch_refusal,
                )

                issue_closed, branch_merged = issue_liveness_fetcher(
                    completed.repo_name, completed.issue_number, completed.branch
                )
                refusal = check_dispatch_liveness(
                    repo_name=completed.repo_name,
                    issue_number=completed.issue_number,
                    machine_name="(smoke: no machine selected yet)",
                    issue_closed=issue_closed,
                    branch_merged=branch_merged,
                )
                if refusal is not None:
                    if completed.assignment_id is not None:
                        from coord.state import record_test_verdict  # noqa: PLC0415

                        current_state = load_assignment_test_state(
                            completed.assignment_id
                        )
                        if current_state is None:
                            record_test_verdict(
                                assignment_id=completed.assignment_id,
                                test_state="skipped",
                                test_reason=(
                                    f"Test stage skipped — {refusal.reason} "
                                    "(#3375)"
                                ),
                            )
                            completed.test_state = "skipped"
                        else:
                            logger.info(
                                "dispatch_pending_smoke: %s#%s row %s already "
                                "carries a terminal test_state=%r — the #3375 "
                                "liveness refusal is logged/audited only and "
                                "leaves it untouched (#3416).",
                                completed.repo_name, completed.issue_number,
                                completed.assignment_id, current_state,
                            )
                    record_dispatch_refusal(
                        refusal,
                        repo_name=completed.repo_name,
                        issue_number=completed.issue_number,
                        machine_name="(smoke: no machine selected yet)",
                        assignment_type="smoke",
                    )
                    logger.info(
                        "dispatch_pending_smoke: refused to dispatch for %s#%s "
                        "row %s — %s",
                        completed.repo_name, completed.issue_number,
                        completed.assignment_id, refusal.reason,
                    )
                    continue

            # #4537: a row cleared back to `test_state=None` by
            # `coord.reconcile.propagate_smoke_terminal_failure`'s
            # worktree-collision branch must not be re-dispatched into the
            # SAME still-live holder it was just refused by — checked
            # unconditionally (not gated on `never_dispatched`: from this
            # function's own point of view a collision-deferred row always
            # looks "never dispatched", since it never recorded a non-None
            # `test_state`, but the check is correct either way) and before
            # any dispatch call below.
            if completed.assignment_id is not None:
                collision_outstanding = _worktree_collision_holder_outstanding(
                    completed, board, now=effective_now,
                )
                if collision_outstanding is not None:
                    logger.info(
                        "dispatch_pending_smoke: deferring %s#%s row %s — %s.",
                        completed.repo_name, completed.issue_number,
                        completed.assignment_id, collision_outstanding,
                    )
                    continue

            if never_dispatched and completed.assignment_id is not None:
                # #3949: the ONE check scoped to a row's FIRST-ever Test
                # dispatch — a re-dispatch (the #3309 staleness clear two
                # blocks up, or the #4098 precheck resolving) is for a work
                # completion that was notified long ago, so this is always
                # a no-op for those; it only ever defers a row this scan
                # would otherwise dispatch for the very first time.
                outstanding = _work_completion_outstanding(
                    completed, notified_ledger, now=effective_now,
                )
                if outstanding is not None:
                    logger.info(
                        "dispatch_pending_smoke: deferring %s#%s row %s — %s.",
                        completed.repo_name, completed.issue_number,
                        completed.assignment_id, outstanding,
                    )
                    continue

            # #3182: the full-list implementation — a capability fan-out
            # dispatches more than one leg per completion, so this loop cannot
            # go through the compat-wrapping `dispatch_smoke` (which only ever
            # returns the FIRST leg, for callers still expecting the pre-#3182
            # `Assignment | None` shape) without silently under-reporting the
            # rest in this function's own returned list. `board.active` (every
            # leg is appended there regardless of which entry point dispatched
            # it) is unaffected either way.
            dispatched.extend(
                _dispatch_smoke_legs(
                    completed, board, config, now=now,
                    # #4098: a round just resolved "passed" above must not
                    # immediately re-trigger itself — the row's own
                    # cross-platform coverage for THIS SHA is already
                    # established.
                    skip_cross_platform_precheck=precheck_resolved_pass,
                    # #4532: empty for every row except a baseline-red-
                    # inconclusive re-dispatch, computed just above.
                    exclude_machines=exclude_machines,
                )
            )
        except Exception:  # noqa: BLE001 — isolate; see #3657 comment above
            logger.exception(
                "dispatch_pending_smoke (#3657): dispatching Test for %s "
                "(%s #%s) raised — leaving it for the next pass and "
                "continuing with the remaining eligible rows",
                completed.assignment_id, completed.repo_name,
                completed.issue_number,
            )
            continue

    return dispatched


def cancel_stale_smoke_legs(
    board: Board,
    config: Config,
    *,
    repo_name: str,
    branch: str,
) -> list[Assignment]:
    """#3696: a new fix/conflict-fix round about to push fresh commits onto
    *branch* replaces the head any in-flight Test-stage leg for that branch
    is currently running against. Cancel every such leg (``type="smoke"``,
    still ``"running"`` or ``"pending"``) rather than let it burn a machine
    for 10-20+ minutes producing a verdict on a commit nobody will trust —
    the macmini overload (#3696) this exists for.

    Best-effort and never raises, mirroring :func:`coord.network.cancel_assignment`
    itself: a machine missing from config, or unreachable, is logged and
    skipped rather than blocking the fix dispatch that called this. Returns
    every matching leg this attempted to cancel (regardless of whether the
    cancel itself succeeded), so a caller can log/count them.

    Scoped to ``(repo_name, branch)`` only — not to any one work row's
    ``review_of_assignment_id`` — because the whole point is that EVERY
    leg still testing this branch is now stale, no matter which prior work
    row originally queued it.
    """
    from coord.network import cancel_assignment  # noqa: PLC0415

    stale = [
        a
        for a in board.active
        if a.type == "smoke"
        and a.repo_name == repo_name
        and a.branch == branch
        and a.status in ("running", "pending")
    ]
    for leg in stale:
        machine = next((m for m in config.machines if m.name == leg.machine_name), None)
        if machine is None:
            logger.warning(
                "cancel_stale_smoke_legs: machine %r not in config — "
                "cannot cancel leg %s for %s/%s",
                leg.machine_name, leg.assignment_id, repo_name, branch,
            )
            continue
        result = cancel_assignment(machine, leg.assignment_id)
        if not result.ok:
            logger.warning(
                "cancel_stale_smoke_legs: cancel failed for leg %s on %s "
                "(%s/%s): %s",
                leg.assignment_id, machine.name, repo_name, branch, result.error,
            )
        else:
            logger.info(
                "cancel_stale_smoke_legs: cancelled superseded leg %s on "
                "%s for %s/%s",
                leg.assignment_id, machine.name, repo_name, branch,
            )
    return stale
