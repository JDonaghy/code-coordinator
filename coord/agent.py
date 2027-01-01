"""Agent server core: spawns `claude -p` subprocesses for assignments.

The HTTP layer is in `coord.agent_app`. This module is transport-agnostic and
tests can drive it directly without standing up a real server.
"""

from __future__ import annotations

import fnmatch
import functools
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable

from coord import cargo_cache
from coord.claude_setup_token import inject_setup_token
from coord.config_reload import reload_config_if_stale
from coord.decomposition_chat import is_size_triage_review_target
from coord.failure_evidence import (
    FailureEvidence,
    extract_failure_evidence,
    failure_signature,
    format_evidence_block,
)
from coord.models import (
    DELIVERABLE_ANALYSIS_LABEL,
    PHASE_TYPE_FIX,
    PHASE_TYPE_IMPLEMENT,
    PHASE_TYPE_REVIEW,
)
from coord.platform_paths import default_coord_dir
from coord.preflight_size import NO_SEQUENCING_DEPENDENCY_MARKER
from coord.smoke_tags import smoke_leg_capabilities

if TYPE_CHECKING:
    # Type-only import to give `_spawn_pty` a precise annotation without
    # eagerly triggering the import cycle (coord.providers.claude_pty imports
    # from coord.agent at runtime via deferred imports).  Runtime callers
    # still rely on the `isinstance(provider_obj, ClaudePtyProvider)` guard
    # in `_spawn` so the attribute access in `_spawn_pty` is safe.
    from coord.providers.claude_pty import ClaudePtyProvider
    from coord.workflow_leg import PhaseResult


DEFAULT_WORKER_BINARY = "claude"

# DEFAULT_STATE_DIR is resolved lazily via __getattr__ below (#2781), not
# bound here at import time -- see that function's docstring.


def __getattr__(name: str) -> Path:
    """PEP 562 lazy fallback for ``DEFAULT_STATE_DIR`` (#2781).

    Pre-#2781 this was bound eagerly at import time, so ``$COORD_DIR`` set
    *after* this module was first imported -- e.g. by a pytest fixture --
    never reached it, unlike :func:`default_coord_dir` itself which is
    "computed fresh on every call" by design. This only engages when the
    name hasn't been bound directly in this module's namespace, so
    ``monkeypatch.setattr(coord.agent, "DEFAULT_STATE_DIR", ...)`` (used
    throughout the test suite) still takes priority exactly as before:
    Python calls ``__getattr__`` only when normal attribute lookup fails.
    """
    if name == "DEFAULT_STATE_DIR":
        return default_coord_dir()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Module logger — surfaced in the daemon / agent server logs so agent-side
# events (e.g. #1295 "sweep would touch a live worktree", "stash copied 0
# files") are visible without having to open the per-assignment log file.
_log = logging.getLogger(__name__)

# #3340: how slow `AgentServer.health()` has to be, in this process's own
# measurement, before it's worth a log line. Set comfortably below
# `coord.network.DEFAULT_TIMEOUT` (3000ms) — the budget a *caller* probes
# with — so an operator sees the warning here before (or instead of) the
# caller-side "timed out" verdict, not only after one already landed.
_SLOW_HEALTH_WARN_MS = 1000.0


def _dir_size(path: Path) -> int:
    """Return total bytes consumed by all regular files under *path*.

    Silently skips entries that can't be stat'd (deleted mid-walk, permission
    errors, etc.).  Returns 0 when *path* does not exist.
    """
    total = 0
    try:
        for p in path.rglob("*"):
            try:
                st = p.stat()
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
            except OSError:
                pass
    except OSError:
        pass
    return total

# Stamp captured at module import so `health()` can report when THIS
# process started. exec_restart() replaces the image, so the new
# process re-imports this module and the stamp updates — letting the
# CLI detect a real restart vs the old agent still answering.
_PROCESS_STARTED_AT: float = time.time()

# Statuses
PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
# #448: exit_code==0 but 0 commits pushed. Not a hard failure (auto_reassign
# would loop forever on "already implemented" reports); not a clean DONE
# either. Human should review and decide whether to re-dispatch or close.
ADVISORY = "advisory"
# #2234: a NARROWER shape of the #448 zero-commit exit — the worker's own
# final message shows it stopped because a STANDING repo rule (CLAUDE.md's
# "only the coordinator writes docs", or similar) makes the dispatched
# deliverable something no worker can complete, ever, on any attempt (see
# `_looks_like_policy_refusal`). This is deliberately a status distinct from
# ADVISORY, not a sub-case reported through it: every downstream consumer of
# ADVISORY (`coord drive`'s bounded retry, the queue's attempt budget, the
# terminal `blocked` bucket a human must `remove`) exists to handle "the
# worker got stuck or found nothing to do" — a condition retrying might fix.
# A policy refusal is the OPPOSITE: the worker did exactly the right thing,
# and retrying is guaranteed to reproduce the identical, correct refusal.
# Landing it in ADVISORY's bucket is what #2234 exists to stop — the #2195
# incident spent two drive attempts ($0.11 x 2, plus the overnight slot) and
# a terminal `blocked` rediscovering a rule that was never going to change.
REFUSED_POLICY = "refused_policy"

# #3164: a SIBLING shape to REFUSED_POLICY, for the same #448 zero-commit
# clean exit — but the worker's own final message shows it stopped because it
# investigated and found the ISSUE'S PREMISE false or its prerequisite unmet,
# not because a standing rule forbids the deliverable (see `coord.
# worker_events.classify_zero_commit_refusal`, checked FIRST for "premise"
# ahead of "policy" — the quadraui#812 case: 73 methods needed, 6 had a
# shared paint plan; the issue's "depends on all Phase 2 slices" was ~8% met).
# Distinct from REFUSED_POLICY because the operator remedy is different in
# kind: a policy refusal is fixed by retargeting the issue (a title rewrite
# makes a fresh dispatch land); a premise refusal has no title that fixes it
# — the prerequisite genuinely does not exist yet — so the right remedy is to
# re-scope or close the issue and audit its dependents' `after=` edges, not
# to reword it and relaunch. Every other property mirrors REFUSED_POLICY
# exactly: terminal, no-attempt-spent park, no auto-retry — see
# `coord.models.PREMISE_REFUSAL_MARKER`/`is_premise_refusal_reason` and
# `coord/drive_queue.py`'s park branch for the messaging difference.
#
# #3923: also the landing spot for "already implemented" — the worker's own
# finding that the requested behaviour already exists (and is already
# merged/shipped), refuting the issue's IMPLICIT premise ("this needs
# building") the same way quadraui#812 refuted an explicit one. Before this,
# that finding had no distinct status: it fell through to the bare #448
# ADVISORY default, which the comment on that constant already named as the
# exact failure mode ("auto_reassign would loop forever on 'already
# implemented' reports") — three independent relaunches of quadraui#2256
# each re-spent a fix round rediscovering the identical finding before the
# row hit the #2972 ceiling and blocked, with a downstream row stuck behind
# it reading "will never satisfy". Parking here instead costs zero fix
# rounds and waits for an operator's one-line confirmation
# (`coord drive-queue clear-refusal`) rather than a third independent
# relaunch re-proving what the first one already found.
REFUSED_PREMISE = "refused_premise"

# #3931: a THIRD zero-commit clean-exit shape, distinct from both REFUSED_
# POLICY and REFUSED_PREMISE above — the worker's own final message (or an
# explicit `WORK_OUTCOME: needs-decomposition` marker, see `coord.
# worker_events.classify_zero_commit_outcome`) concludes the issue is too
# large for one leg and proposes a split, rather than finding a standing
# rule or a false/already-met premise. The #3922 incident this exists for:
# three independent work legs, ~20 minutes, each separately concluding "this
# needs epic decomposition" with the same proposed 5-6-way split, each
# landing as an ordinary #448 ADVISORY and getting relaunched — spending the
# entire #2972 fix-round budget rediscovering the first leg's own answer
# before the row blocked on the ceiling. The first leg's answer was already
# correct and complete; the other two cost money and did nothing new.
#
# Terminal after exactly ONE leg, same "no attempt spent" posture as REFUSED_
# POLICY/REFUSED_PREMISE: relaunching cannot produce a different split, only
# a second opinion on the same one. The remedy is epic decomposition itself
# (filing the proposed split as separate issues), which is coordinator/
# operator work, not something a relaunch can do.
NEEDS_DECOMPOSITION = "needs_decomposition"

# #448: spec types that are expected to push commits, so a clean exit with
# zero commits is interesting (advisory).  Review/smoke workers commit
# nothing by design and must NOT be flagged advisory.
# #784: conflict-fix is EXCLUDED from the advisory check.  A successful
# rebase + force-push leaves the worktree 0 commits ahead of
# origin/<branch> by design (local and remote are in sync after the push).
# The briefing instructs the worker to exit non-zero on any failure, so
# exit_code==0 unambiguously means the fix landed — marking it advisory
# would block the auto re-enqueue and inflate the retry cap.
#
# Also used (#1323, revised #1357) to gate which assignment types get a
# `stash_unmatched_globs` diagnostic recorded when an artifact_paths glob
# misses — review/smoke/test/merge/conflict-fix routinely finish DONE
# without (re)producing every configured glob, so the diagnostic is only
# meaningful for "work" assignments.  Note that gate no longer affects
# `status` for the stash case (see `AgentServer._reap`) — only for the
# zero-commit case above.
_ADVISORY_TYPES = ("work",)

# #1534: spec types that MUST move their branch for the assignment to mean
# anything.  This is the zero-commit half of `_ADVISORY_TYPES` widened to the
# full `coord.models.WORK_LIKE_TYPES` set — a `test-author` or `mock-author`
# that exits cleanly having pushed nothing is exactly as much of a
# contradiction as a `work` one, and until #1534 those two types were silently
# excluded: the observed incident was a `test-author` killed by the Claude
# session usage limit that landed on the board as a clean `done` with zero
# commits, which then auto-dispatched a metered review against an empty diff.
#
# Deliberately a SEPARATE constant from `_ADVISORY_TYPES` rather than a
# widening of it: `_ADVISORY_TYPES` also gates the #1357 diagnostic-only
# `stash_unmatched_globs` note, which is about artifact globs, not commit
# counts, and whose "work"-only scoping was chosen for its own reasons.
# Kept as a literal tuple (not an import of WORK_LIKE_TYPES) because
# `coord/agent.py` is the agent-side module and must stay importable on a
# fleet machine without the coordinator's model layer.
#
# ``epic-decompose`` (#3132) gets a real worktree + branch and is documented
# (see WRITE_CAPABLE_SPEC_TYPES above) to commit/push the first slice's
# implementation — same mutation shape as `work`/`mock-author`, so a clean
# exit with zero commits ahead of base is exactly as much a contradiction
# here as it is for those two, and must not be trusted as a real "done"
# (the #1534/#2316 truncation incident this constant exists to catch).
_ZERO_COMMIT_TYPES = ("work", "mock-author", "test-author", "epic-decompose")

# #3869: leg types whose entire job is to rewrite the history already on the
# branch (a rebase) rather than add commits on top of it. `_setup_worktree`
# records the SHA origin had for the branch at the START of these legs
# (`AgentAssignment.history_rewrite_lease_sha`) so `_reap`'s belt-and-
# suspenders safety-net push can use `--force-with-lease=<branch>:<that
# SHA>` instead of a plain `git push`, which GitHub always rejects as
# non-fast-forward once the worker has actually rebased — and a non-fast-
# forward rejection on the safety-net push for one of these types is
# promoted to a real FAILED outcome (see `_is_non_fast_forward_push_
# failure`), not logged and forgotten the way it is for every other type.
# Only `conflict-fix` today; a future rebase-shaped leg type should be
# added here.
_HISTORY_REWRITE_TYPES = ("conflict-fix",)

# #1394: assignment types whose worktree, when left dirty, holds real source
# the worker meant to ship — so an automatic WIP commit on the assignment
# branch is strictly better than deleting it.  Everything else is excluded on
# purpose:
#   * review / smoke / test / plan / *-chat are read-only by design, so their
#     dirt is build or test scratch and committing it would pollute the PR.
#   * conflict-fix / merge can die mid-rebase, where the "dirt" is conflict
#     markers — committing those to the branch would be actively harmful.
# Excluded types are still never force-deleted while dirty; they're preserved
# by KEEPING the worktree (see `AgentServer._rescue_uncommitted_work`).
#
# ``epic-decompose`` (#3132) is included for the same reason as `work`/
# `test-author`/`mock-author`: it leaves real, worth-keeping source in the
# worktree (the first slice's implementation), so a dirty exit deserves a
# rescue commit rather than force-deletion.
_WIP_RESCUE_TYPES = ("work", "fix", "test-author", "mock-author", "epic-decompose")

# #1394: subject prefix for the coordinator's rescue commit.  Deliberately
# loud — it lands on the assignment branch and a human (or the adversarial
# reviewer) must be able to tell at a glance that the worker did not author it.
_WIP_COMMIT_PREFIX = "WIP [coord-rescue]"

# #1394: above this many dirty paths, assume the worktree picked up something
# that should have been gitignored (a venv, `node_modules`, a build tree) in a
# repo whose .gitignore doesn't cover it, and do NOT commit it to the branch.
# The worktree is kept instead — still never deleted, just not auto-committed.
_WIP_RESCUE_MAX_FILES = 200

# Maximum number of terminal (done/failed/cancelled) assignments retained in
# memory and persisted to agent_state.json (#452).  Oldest entries (by
# finished_at, falling back to started_at) are dropped once this limit is
# exceeded.  Active (pending/running) assignments are never pruned.
# #715: lowered 50 -> 25.  Count-based capping alone wasn't enough — 50
# terminal entries x a full briefing each still serialized to ~0.9MB and
# took ~3s, tripping the coordinator's 3s health-poll timeout.  Terminal
# entries now also drop their briefing/system_prompt text (see
# AgentAssignment.to_status_dict()), so the smaller cap here is belt-and-
# suspenders on top of the real, size-based fix.
_COMPLETED_HISTORY_CAP = 25

# #1492: minimum interval between GitHub terminality sweeps of ADVISORY
# assignments (see `AgentServer._prune_terminal_advisory`). That sweep runs
# from the `/status` hot path (`list_assignments`), so a bare per-call check
# would put a `gh` round-trip per distinct advisory (repo, issue, branch) on
# every poll — the same "fail-open cost" #1472 accepted in `coord status`'s
# render-time filter, just moved one hop earlier. Gating it behind a cooldown
# means the coordinator-visible cost is one sweep per cooldown window,
# regardless of poll frequency, while still clearing a settled advisory
# entry agent-side (see module docstring for `_COMPLETED_HISTORY_CAP`) well
# within an operator's normal polling cadence.
_ADVISORY_TERMINAL_CHECK_COOLDOWN_S = 300.0

# #2234: `_looks_like_policy_refusal` used to keep its own copy of the
# marker list here. #3164 needed a SECOND classifier (premise vs. policy)
# that had to share the exact same "is this a policy refusal" answer this one
# gives — two independent marker lists that happen to agree today are a
# split-brain waiting to happen (epic #2096) — so both now live in
# `coord.worker_events` (mirrors that module's `GRAPHIFY_INVOCATION_RE`
# precedent: canonical home for logic more than one caller needs, import-
# light, no DB). This stays a thin wrapper only because `tests/
# test_agent_zero_commit.py` imports the name directly.
def _looks_like_policy_refusal(text: str | None) -> bool:
    """#2234: does *text* — the worker's own final message — read as a
    refusal grounded in a STANDING repo-rule prohibition, rather than a
    stuck/incomplete session?

    Only ever consulted on the zero-commit/clean-exit shape (`_reap` calls
    this exactly where it would otherwise set `zero_commit_reason` — see
    below): a worker that pushed real commits never reaches this check, so a
    successful run that happens to mention `CLAUDE.md` in passing (e.g.
    "per CLAUDE.md I ran the build before committing") carries no risk of
    being reclassified.

    Delegates to `coord.worker_events.looks_like_policy_refusal` — see that
    function's docstring for the marker list and the #3164 PREMISE/POLICY
    disambiguation `_reap` actually drives off of (`classify_zero_commit_
    refusal`, checked in preference to this bare boolean).
    """
    from coord.worker_events import looks_like_policy_refusal  # noqa: PLC0415
    return looks_like_policy_refusal(text)


# #2316: `WorkerSummary.stop_reason` values that mean the model was CUT OFF
# by an output-token ceiling before it could finish — as opposed to a normal
# stop (`end_turn`/`stop_sequence`, see `coord.progress`'s identical "unusual
# stop" allowlist). `"length"` is opencode's `step_finish` reason
# (`coord.providers.opencode.OpenCodeProvider.parse_log`, gated on opencode's
# `OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX`); `"max_tokens"` is Anthropic's own
# `stop_reason` for the same shape. Either one on a 0-commit clean exit means
# the worker never got a turn to write anything — the space-invaders#1
# incident (13 successful tool calls, then one reasoning block burned the
# entire 32k-token budget and exited 0 with nothing on disk) is exactly this:
# `exit_code == 0` looked like "worker exited cleanly but pushed 0 commits"
# (the #448 ADVISORY reading) when it was actually a truncation nobody could
# have acted on differently. See `_reap`, which checks this BEFORE the #448
# zero-commit downgrade.
_TRUNCATION_STOP_REASONS = frozenset({"length", "max_tokens"})

# #2321: the opencode-specific knob named in the GitHub comment so an
# operator reading "cut off at its output limit" doesn't have to go
# rediscover — as the #2316 investigation had to — that the ceiling is
# adjustable per provider definition.
_OPENCODE_OUTPUT_TOKEN_MAX_ENV = "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"


def _format_truncation_reason(stop_reason: str, provider_name: str | None) -> str:
    """#2316: human-readable diagnostic for a 0-commit run truncated by an
    output-token ceiling — used for both `AgentAssignment.truncation_reason`
    (persisted `failure_reason`) and `AgentAssignment.error` (the GitHub
    completion comment's `error=` text, see `coord.notify`'s FAILED arms).

    Deliberately says "cut off" rather than "exited cleanly" — `exit_code ==
    0` is what a truncated run looks like, not evidence the worker finished.
    Names :data:`_OPENCODE_OUTPUT_TOKEN_MAX_ENV` for an opencode worker
    (#2321: the ceiling is raisable per provider definition) so an operator
    doesn't have to rediscover that from scratch.
    """
    base = "the model was cut off at its output limit before writing anything"
    if provider_name == "opencode":
        return (
            f"{base} (stop_reason={stop_reason!r}; opencode's output-token "
            f"ceiling is set by {_OPENCODE_OUTPUT_TOKEN_MAX_ENV} and is "
            "raisable per provider definition — #2321)"
        )
    return f"{base} (stop_reason={stop_reason!r})"


# ── Reap tuning ───────────────────────────────────────────────────────────────
# claude-cli sometimes does not exit after emitting its final
# `{"type":"result"}` message — a child process (MCP server, tool subprocess)
# holds the session's process group open and proc.wait() blocks indefinitely.
# The reap thread detects logical completion from the log and force-kills the
# group after a grace period. See #228 for the underlying bug.
_REAP_POLL_INTERVAL = 5.0        # seconds between proc.wait timeout attempts
_REAP_GRACE_AFTER_RESULT = 30.0  # grace period after result line before SIGTERM
_REAP_MAX_WAIT = 2 * 60 * 60.0   # absolute max wait (2 hours) — last-resort safety net
# #3681: a workflow leg (implement → adversarial review → fix, all run as one
# `claude -p` workflow) is several ordinary legs chained end to end, so the
# single-leg `_REAP_MAX_WAIT` safety net is too tight — it would fire on a
# workflow that is still legitimately working. Generous multiple (8 hours);
# only ever consulted for legs that opted in via ``AssignmentSpec.workflow``.
_REAP_MAX_WAIT_WORKFLOW = 8 * 60 * 60.0
_RESULT_LINE_MARKER = b'"type":"result"'
# PTY workers (ClaudePtyProvider) never emit stream-json, so the pump thread
# stamps this sentinel after the subprocess exits.  MUST stay byte-equal to
# ``coord.providers.claude_pty.PTY_RESULT_MARKER`` (kept as bytes here to
# avoid a module-level import cycle with coord.providers.claude_pty).  The
# sync is asserted in ``tests/test_agent_reap.py::
# test_pty_marker_bytes_sync_with_provider_string``.
_PTY_RESULT_LINE_MARKER = b"# pty: worker exited"

# #425 (now retired in #437) used to define ``_PTY_SUBMIT_SETTLE_S`` here for
# auto-submitting the briefing after the bracketed paste.  Auto-submit was
# removed for ToS §3.7 compliance (#437): the human-attended interactive path
# PRE-FILLS the input box and the operator presses Enter themselves.  No
# coordinator-side submit means no settle delay is needed.

# #425 PTY readiness: ESC[?2004h (bracketed-paste enable) is emitted EARLY,
# while the TUI is still drawing its first frame — a briefing pasted at that
# instant is silently dropped.  After seeing the enable marker we additionally
# wait for the init render to go quiet (log size stable for _PTY_READY_QUIESCE_S,
# overall cap _PTY_READY_QUIESCE_CAP_S) before pasting.  Verified reliable
# against interactive `claude` (#425 smoke: pasting on the enable marker alone
# fails; quiescence-gated pasting succeeds).
_PTY_READY_QUIESCE_S = 0.8
_PTY_READY_QUIESCE_CAP_S = 8.0

# #865: requiring INPUT_BOX_MARKER_BYTES is a STRONGER signal than bare
# quiescence, but making it a hard requirement for the fast quiescence exit
# would regress the case where the render never emits a recognisable marker
# at all (an older CLI, an unusual terminal, or — as caught by the test
# suite — a worker that exits before drawing anything): without this
# fallback that case spins for the FULL _PTY_READY_QUIESCE_CAP_S instead of
# exiting once the (marker-less) screen has simply gone quiet.  So: exit on
# quiescence alone after the longer _PTY_READY_QUIESCE_NO_MARKER_S window if
# the marker still hasn't shown up by then; exit sooner, after the shorter
# _PTY_READY_QUIESCE_S, once it has.  The overall cap remains the ultimate
# backstop either way.
_PTY_READY_QUIESCE_NO_MARKER_S = 1.6

# #865: the pre-#865 pre-fill was fire-and-forget — a single ``os.write`` with
# no verification that the briefing actually landed, which a mid-startup
# repaint (promo banner, MCP/auth notice) could silently discard.  After
# pasting we re-read the log tail (the pump thread is already writing PTY
# master output there) and check for a fingerprint of the briefing, retrying
# up to _PTY_INJECT_MAX_ATTEMPTS times with a short backoff.  Mirrors the
# tmux-path constants in ``coord.interactive`` (``_INJECT_MAX_ATTEMPTS`` /
# ``_INJECT_VERIFY_SETTLE_S`` / ``_INJECT_RETRY_BACKOFF_S``) — kept as a
# separate copy here rather than a shared import to dodge the
# coord.agent <-> coord.interactive import cycle both modules already avoid.
_PTY_INJECT_MAX_ATTEMPTS = 3
_PTY_INJECT_VERIFY_SETTLE_S = 0.5
_PTY_INJECT_RETRY_BACKOFF_S = 0.4

# First-output (TTFT) watchdog default and the distinct exit code used when it
# fires, so `_reap` records the assignment as FAILED (any non-zero exit) and the
# `concurrency.auto_reassign` path re-dispatches it. See #299 and the upstream
# daemon-spawn stall report (anthropics/claude-code#56268).
_FIRST_OUTPUT_TIMEOUT = 600.0    # seconds of zero output before the watchdog kills
NO_FIRST_OUTPUT_EXIT = 124       # exit code reported when the TTFT watchdog fires

# #3145: the pre-stash `build_command`'s own ceiling (`_run_pre_stash_build`
# below), named here rather than inlined at its `subprocess.run` call because a
# SECOND module is sized against it: `coord/drive_queue.py`'s
# `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS` is deliberately wider than this, so a
# dispatch-only death's one remaining retry fires only AFTER any single such
# stall has ended rather than landing inside the very stall it is retrying
# (the 2026-09-05 vimcode#821 shape). Two hand-copied literals in two modules
# answering one question is the split-brain #2085 warns about, so the ordering
# between them is asserted directly, in
# `tests/test_drive_queue.py::test_the_dispatch_failure_backoff_outlasts_a_pre_stash_build_stall`
# — raising this ceiling (or lowering that floor) without moving the other
# fails that test instead of silently re-opening the incident.
PRE_STASH_BUILD_TIMEOUT_SECONDS = 600.0

# #2131: distinct exit code for a leg killed by the per-leg spend ceiling. It
# must NOT collide with NO_FIRST_OUTPUT_EXIT (or any plausible worker exit
# code) — `_reap` keys the `spend_ceiling_reason` stamp off it, and that stamp
# is the ONLY thing that makes a ceiling kill distinguishable from a crash for
# `coord retry` and the auto-reassign skip. Any non-zero value still lands the
# assignment on FAILED via the existing reap branch; the value only selects
# which diagnostic gets attached.
SPEND_CEILING_EXIT = 125

# #2638: a suspended worker (`systemctl suspend`, a laptop lid closed, a VM
# the hypervisor pauses) held its assignment `running` for 10.5h with nothing
# in the fleet noticing — the only watchdogs above are TTFT (disarms
# permanently on first output) and the per-leg spend ceiling (opt-in, and
# only ever armed for headless legs the coordinator gave a `cost_ceiling_usd`
# to). Neither measures *how long the leg has been alive*. Two independent
# nets close that gap, both driven off `wall_clock` (`time.time()` by
# default) rather than `clock` (`time.monotonic()`): Linux's
# `CLOCK_MONOTONIC` does not advance across a suspend (s2idle), so a
# monotonic-only ceiling silently fails to fire for exactly the case it
# exists to catch — this incident's own worker-side `timeout 590` wrapper
# proved it, firing 28s *after* the wake, having counted only awake seconds.
#
# 1. **Wall-clock runtime ceiling** (`RUNTIME_CEILING_EXIT`): a generous
#    (hours, not minutes) cap on total wall-clock runtime, exactly as
#    "the worker has been running way too long" reads to an operator —
#    genuinely long legs are common, so this is a last-resort net, not a
#    scheduler.
# 2. **Host-sleep detection** (`HOST_SLEEP_EXIT`): a suspend produces an
#    unambiguous signature — wall-clock elapsed diverges sharply from
#    monotonic elapsed over the SAME poll interval, because monotonic time
#    only advances while the host is actually running. This fires almost
#    immediately on wake, well before any runtime ceiling would, and is
#    stamped with its own reason: a leg that slept through a 10-hour
#    suspend is not a result anyone should trust resumed, whatever it
#    does next.
#
# Distinct exit codes (must not collide with NO_FIRST_OUTPUT_EXIT/
# SPEND_CEILING_EXIT or any plausible worker exit code) so `_reap` can key
# its own distinguishing `failure_reason` off each, the same way it already
# does for `SPEND_CEILING_EXIT` — see `RUNTIME_CEILING_REASON_PREFIX`/
# `HOST_SLEEP_REASON_PREFIX` below.
RUNTIME_CEILING_EXIT = 126
HOST_SLEEP_EXIT = 127

# Generous default: some legs legitimately run for hours. `None`/`<= 0`
# disables the ceiling entirely — a leg with no ceiling configured (either
# because the coordinator resolved `AssignmentSpec.runtime_ceiling_s` to a
# non-positive value, or because a caller of `_wait_for_proc_or_result`
# passes `runtime_ceiling_s=None` directly) behaves exactly as it did before
# #2638.
_DEFAULT_RUNTIME_CEILING_S = 6.0 * 60.0 * 60.0  # 6 hours

# #3363: safety margin added on top of the resolved runtime ceiling before
# `AgentServer._phantom_age_ceiling_s` treats a PENDING/RUNNING record's
# timestamp as stale enough to investigate. Kept as its own constant so the
# margin itself doesn't have to be re-derived at both the class-default and
# per-instance/per-assignment call sites.
_PHANTOM_AGE_MARGIN_S = 60.0 * 60.0  # 1 hour

# #3363: DEFAULT max age a PENDING/RUNNING assignment record is trusted at
# face value before it is even a *candidate* for phantom finalization —
# i.e. the floor `AgentServer._phantom_age_ceiling_s` applies when neither
# this agent's own configured `runtime_ceiling_s` nor the assignment's own
# `spec.runtime_ceiling_s` raises it further. Nothing but a process restart
# ever clears `_assignments` — so an entry that never reaches a terminal
# status (worker killed out from under it, dispatch crashed between insert
# and spawn, a stop that didn't write back) stays "active" forever, which
# is exactly what makes it dangerous: every restart path (`/update`,
# `/rollback`, the #2139 idle watcher) refuses to act while ANY assignment
# looks active, so a single phantom permanently blocks the one thing — a
# restart — that would clear it.
#
# #3363 review: this constant alone is NOT the last word on whether a
# record is a phantom, for two reasons `_phantom_age_ceiling_s` and
# `AgentServer._active_assignment_ids` handle explicitly:
#   1. An operator can legitimately raise or disable the runtime ceiling
#      per agent (`self.runtime_ceiling_s`) or per leg
#      (`AssignmentSpec.runtime_ceiling_s`) — both documented, supported
#      overrides (`coord/config.py:252-263`). A hardcoded module constant
#      here would silently override that choice and finalize a real,
#      healthy, still-running leg. `_phantom_age_ceiling_s` resolves the
#      actual per-assignment ceiling instead of trusting this default
#      unconditionally.
#   2. Age is unconfirmed death, never proof of it. `_active_assignment_ids`
#      only finalizes a record whose process is CONFIRMED not alive
#      (`self._processes.get(aid)` is missing or `proc.poll() is not None`)
#      — a record whose process is still alive is left alone regardless of
#      how stale its timestamp looks, exactly the ground-truth check
#      `cancel()`/`_reap` already use elsewhere in this class.
_PHANTOM_ASSIGNMENT_MAX_AGE_S = _DEFAULT_RUNTIME_CEILING_S + _PHANTOM_AGE_MARGIN_S  # 7 hours

# Minimum wall-vs-monotonic divergence measured over a SINGLE poll interval
# that is unambiguously a host suspend rather than ordinary thread-scheduling
# jitter, a GC pause, or a loaded box briefly starving this thread. Comfortably
# larger than `_REAP_POLL_INTERVAL` so an awake-but-slow poll loop can never
# false-positive; tailscaled's own "time jump detected" log line (this
# incident's actual wake signal) is the identical wall-vs-monotonic
# comparison.
_HOST_SLEEP_DIVERGENCE_S = 60.0

# #2638: stable, greppable `failure_reason` prefixes — mirror
# `coord.spend_ceiling.SPEND_CEILING_REASON_PREFIX`'s contract exactly. This
# is the ONLY thing that lets `coord retry`, the auto-reassign skip, and
# `coord status`/`coord health` tell a runtime-ceiling or host-sleep kill
# apart from an ordinary crash. NEVER change these strings without updating
# every `is_runtime_ceiling_reason`/`is_host_sleep_reason` caller.
RUNTIME_CEILING_REASON_PREFIX = "runtime ceiling — "
HOST_SLEEP_REASON_PREFIX = "host sleep detected — "

# #4484: total cap across every ``~/.coord/artifacts`` stash dir, bytes.
# Mirrors ``coord.cargo_cache``'s own ``COORD_CARGO_CACHE_CAP_GB`` env-var
# convention with its own knob — artifacts and the cargo cache are
# reclaimed on independent schedules (TTL + disk pressure vs. LRU + disk
# pressure) and neither total bounds the other. ``<= 0`` disables the cap;
# the TTL and the shared free-space floor (``cargo_cache.free_floor_bytes``)
# still apply.
ARTIFACT_CACHE_CAP_ENV = "COORD_ARTIFACT_CACHE_CAP_GB"
DEFAULT_ARTIFACT_CACHE_CAP_GB = 40.0

# #4484: assignment types the low-disk hold in `assign()` gates — the ones
# that build/stash real compiled output from a cold worktree, matching what
# the issue calls "Work or Test" legs. Review/Merge/Plan/chat types read
# and reason about code but don't pay a cold-build cost the same way, so
# refusing them over disk would not buy back the thing actually filling it.
DISK_HOLD_SPEC_TYPES: frozenset[str] = frozenset({"work", "fix", "conflict-fix", "smoke"})


def format_runtime_ceiling_reason(wall_elapsed_s: float, ceiling_s: float) -> str:
    """Render the one-liner stamped onto `failure_reason` for a runtime-
    ceiling kill. Example: ``"runtime ceiling — ran 6.02h, past the 6.00h
    ceiling (#2638)"``."""
    return (
        f"{RUNTIME_CEILING_REASON_PREFIX}ran {wall_elapsed_s / 3600.0:.2f}h, "
        f"past the {ceiling_s / 3600.0:.2f}h ceiling (#2638)"
    )


def is_runtime_ceiling_reason(reason: str | None) -> bool:
    """True iff *reason* is a `failure_reason` stamped by the runtime ceiling."""
    return bool(reason) and reason.startswith(RUNTIME_CEILING_REASON_PREFIX)


def format_host_sleep_reason(wall_delta_s: float, mono_delta_s: float) -> str:
    """Render the one-liner stamped onto `failure_reason` for a host-sleep
    kill. Example: ``"host sleep detected — wall clock advanced 37800s while
    only 5s of monotonic time elapsed; the host likely suspended mid-leg
    (#2638)"``."""
    return (
        f"{HOST_SLEEP_REASON_PREFIX}wall clock advanced {wall_delta_s:.0f}s "
        f"while only {mono_delta_s:.0f}s of monotonic time elapsed; the host "
        "likely suspended mid-leg (#2638)"
    )


def is_host_sleep_reason(reason: str | None) -> bool:
    """True iff *reason* is a `failure_reason` stamped by host-sleep detection."""
    return bool(reason) and reason.startswith(HOST_SLEEP_REASON_PREFIX)


def _append_log_line(log_path: str, line: str) -> None:
    """Best-effort append of a single line to the assignment log. Never raises."""
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def _killpg_safe(pid: int, sig: int) -> None:
    """`os.killpg` that swallows already-gone/permission errors."""
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _log_has_result(log_path: str) -> bool:
    """Return True if the log contains a final result event.

    Two completion markers are recognised:

    * the stream-json ``{"type":"result"}`` event written by ``claude -p`` /
      :class:`ClaudeProvider`, and
    * the PTY sentinel ``# pty: worker exited`` (stamped by the PTY pump
      thread after the interactive ``claude`` subprocess exits — see
      :data:`coord.providers.claude_pty.PTY_RESULT_MARKER`).

    Both are matched **per line, structurally** rather than as a raw substring
    over the whole file. A naive substring scan false-positives whenever a
    worker merely *reads* a file that contains the marker text — e.g. a task
    touching ``coord/agent.py`` or ``coord/providers/claude*.py`` echoes the
    literal back inside a ``tool_result`` payload — which reaps the worker
    mid-task and records it as a clean ``done`` (the #324/#325 no-op
    completions, 2026-06-06). So:

    * the stream-json marker counts only when the line parses as a JSON object
      whose **top-level** ``type`` is ``"result"`` (a ``tool_result`` carrying
      the string is a top-level ``"type":"user"`` line and is ignored), and
    * the PTY sentinel counts only as a standalone log line (it is a
      ``#``-comment the coordinator writes itself; a worker reading the source
      sees it embedded in a ``{...}`` JSON line, never as a bare line).
    """
    try:
        with open(log_path, "rb") as f:
            for raw in f:
                if raw.lstrip().startswith(_PTY_RESULT_LINE_MARKER):
                    return True
                if _RESULT_LINE_MARKER not in raw:
                    continue
                try:
                    event = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if isinstance(event, dict) and event.get("type") == "result":
                    return True
            return False
    except OSError:
        return False


def _log_last_event_is_result(
    log_path: str, *, marker: bytes = _RESULT_LINE_MARKER
) -> bool:
    """Workflow-aware counterpart to :func:`_log_has_result` (#3681).

    `claude -p` running a **workflow** (multiple agents: implement → review
    → fix) emits a `result` event when the *outer* turn ends — the one that
    says "the workflow is running in background" — and only emits the real,
    final `result` once the workflow (and every subagent it spawned)
    actually finishes. `_log_has_result` latches on the FIRST matching line
    it finds anywhere in the log, so used naively it would treat that
    placeholder as completion and let the reap thread's grace-period
    teardown kill the still-running workflow out from under itself.

    This variant instead asks "is the **last** event in the log a result
    event (or the PTY exit sentinel)?" — true only while nothing has been
    appended since. `_wait_for_proc_or_result`'s `workflow=True` branch
    re-arms (clears) `result_seen_at` the moment this flips back to False,
    so a result line with more stream output after it is never treated as
    final — only a result line that stays the last line of the log for the
    whole grace window is.

    `#`-comment lines — the spawn header and the reap thread's own
    bookkeeping lines it appends to this same file while polling (e.g.
    `"# reap: worker emitted result; awaiting clean exit"`) — are never
    real worker output, so they are skipped rather than treated as
    "something new was appended" (except the PTY sentinel itself, which IS
    a legitimate completion signal despite the `#` prefix).

    ``marker`` lets `_reap` reuse this one implementation for a
    non-default-provider result marker too (mirroring how `_log_has_result`
    is reused/wrapped there) rather than hand-rolling a second "is this line
    a result line" check — only the default marker gets the extra per-line
    JSON validation `_log_has_result` also applies, since a provider with a
    different marker isn't necessarily emitting JSON lines at all.
    """
    try:
        last_match = False
        with open(log_path, "rb") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith(b"#"):
                    if line.startswith(_PTY_RESULT_LINE_MARKER):
                        last_match = True
                    continue
                if marker not in raw:
                    last_match = False
                    continue
                if marker == _RESULT_LINE_MARKER:
                    try:
                        event = json.loads(raw)
                    except (ValueError, TypeError):
                        last_match = False
                        continue
                    last_match = (
                        isinstance(event, dict) and event.get("type") == "result"
                    )
                else:
                    last_match = True
        return last_match
    except OSError:
        return False


def _log_has_output(log_path: str) -> bool:
    """Return True once the worker has produced any output beyond the spawn header.

    `_spawn` writes `# ...` comment lines (the argv header and any pull notes)
    before the worker starts; the worker's stream-json output is never a
    `#`-comment. So the watchdog considers the worker to have produced output
    as soon as the log contains any non-blank, non-`#`-comment line. A
    rate-limited worker emits turn / `[rate_limit]` events, so it trips this
    check and is never killed by the TTFT watchdog — only truly silent (zero
    output) hangs are caught.
    """
    try:
        with open(log_path, "rb") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith(b"#"):
                    continue
                return True
    except OSError:
        return False
    return False


def _maybe_bash_wrap(argv: list[str], enabled: bool) -> list[str]:
    """Optionally wrap *argv* in a transient `bash -c 'exec ...'` parent.

    When enabled, the immediate parent of `claude` is a short-lived bash that
    `exec`s into claude — same PID, so `start_new_session`, `proc.pid`, the
    stdin pipe, and process-group kills all behave identically to a bare
    spawn. This is the upstream headline fix for the daemon-spawn freeze
    (anthropics/claude-code#56268). When disabled, the bare argv is returned.

    #2843: a no-op on win32 regardless of *enabled*. `bash_wrap_spawn`
    defaults to ``True`` (``ConcurrencyConfig.bash_wrap_spawn`` /
    ``AgentServer.__init__``'s own default) with no platform guard anywhere
    upstream of this call, so every assignment on a win32 agent — including
    every fixture across ``tests/test_agent*.py`` that never explicitly sets
    ``bash_wrap_spawn=False`` — silently routed through here. Two independent
    reasons this must not reach a real ``bash`` on win32, not one:
    (1) a POSIX shell is not guaranteed present at all (no shell, no
    worktree-isolation guarantee the wrap exists to provide); and (2) even
    where one IS present (Git for Windows' bundled MSYS bash on the
    `windows-latest` runner), its `exec` builtin does not replace the process
    image for a native (non-Cygwin/MSYS) executable the way POSIX `exec()`
    does — so the "same PID, process-group kills behave identically to a
    bare spawn" invariant this whole mitigation depends on does not hold,
    and wrapping would be actively wrong there, not merely unavailable.
    Measured root cause of the W11 cluster (#2843, child of #2680): the
    worker process never spawned (or spawned under a PID the reaper's
    bookkeeping didn't expect), so `_reap` observed a failure shape and the
    assignment landed FAILED where every one of these tests expects
    DONE/ADVISORY/REFUSED_*. This is a platform-assumption bug in THIS
    function, not a process-group/Job-Objects runtime dependency — #1163
    (CP-7, Job Objects) is unrelated and not needed to fix it.
    """
    if not enabled or sys.platform == "win32":
        return argv
    return ["bash", "-c", "exec " + shlex.join(argv)]


def _wait_for_proc_or_result(
    proc: subprocess.Popen,
    log_path: str,
    *,
    poll_interval: float = _REAP_POLL_INTERVAL,
    grace_after_result: float = _REAP_GRACE_AFTER_RESULT,
    max_wait: float = _REAP_MAX_WAIT,
    first_output_timeout: float = _FIRST_OUTPUT_TIMEOUT,
    cost_ceiling_usd: float | None = None,
    read_cost_usd: "Callable[[], float | None] | None" = None,
    runtime_ceiling_s: float | None = _DEFAULT_RUNTIME_CEILING_S,
    sleep_divergence_s: float = _HOST_SLEEP_DIVERGENCE_S,
    killpg: Callable[[int, int], None] = _killpg_safe,
    log_has_result: Callable[[str], bool] = _log_has_result,
    log_has_output: Callable[[str], bool] = _log_has_output,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    workflow: bool = False,
) -> int:
    """Wait for `proc` to exit; force-kill its process group if it hangs after
    the worker emitted its final result event.

    Returns the worker's exit code. Always returns within roughly `max_wait`
    seconds even if the process group refuses to die. If the worker's result
    line was observed before we killed it, returns 0 — the work is logically
    complete, only the runtime is being torn down.

    First-output (TTFT) watchdog: if ``first_output_timeout > 0`` and the
    worker produces no output at all within that many seconds, its process
    group is killed and :data:`NO_FIRST_OUTPUT_EXIT` is returned so `_reap`
    marks the assignment FAILED. Once any output is seen the watchdog is
    satisfied permanently — it never re-arms — so a slow-but-emitting (e.g.
    rate-limited) worker is never killed by it. See #299.

    Per-leg spend ceiling (#2131): when ``cost_ceiling_usd`` is a positive
    number and ``read_cost_usd`` is supplied, the worker's live spend is
    sampled on every poll.  At :data:`coord.spend_ceiling.WARN_FRACTION` of
    the ceiling a one-shot ``STATUS:`` warning is written to the worker's own
    log — so a watching operator gets a chance to intervene, and the kill is
    legible after the fact.  At or above the ceiling the process group is
    killed and :data:`SPEND_CEILING_EXIT` is returned so ``_reap`` records a
    ceiling kill rather than a generic failure.

    Three properties of that check matter and are deliberate:

    * **Fail open.** ``read_cost_usd`` returning ``None`` (unreadable log,
      not stream-json, nothing priceable yet) never kills anything — killing
      real work over a parse failure is worse than the overspend.
    * **Never after the result event.** Once the worker has emitted its final
      ``result`` the leg is logically finished and the money is already
      spent; killing then would only mislabel a completed leg as a ceiling
      kill. So the check is skipped once ``result_seen_at`` is set.
    * **SIGKILL, not SIGTERM.** The whole point is to stop spending now; a
      graceful shutdown that keeps talking to the API defeats it. Whatever
      the worker committed is still on disk, and ``_reap``'s existing
      safety-net push still runs afterwards.

    Wall-clock runtime ceiling + host-sleep detection (#2638): two more
    watchdogs, both driven off ``wall_clock`` (real time, default
    ``time.time``) rather than ``clock`` (monotonic, default
    ``time.monotonic``) — a suspended host freezes ``CLOCK_MONOTONIC`` but
    not the wall clock, so a monotonic-only ceiling never fires for exactly
    the case it exists to catch.

    * If ``runtime_ceiling_s`` is a positive number, the process group is
      killed and :data:`RUNTIME_CEILING_EXIT` returned once wall-clock
      elapsed since this call started reaches it. Generous default (hours);
      ``None``/``<= 0`` disables it — a leg with no ceiling configured
      behaves exactly as it did pre-#2638.
    * On every poll, this poll interval's wall-clock delta is compared to its
      monotonic delta. A real, running process advances both at the same
      rate, so the two track each other tightly; only a suspend/resume
      produces a gap this large over one interval (the same signal
      tailscaled's own "time jump detected" line reports). When the
      divergence reaches ``sleep_divergence_s`` the process group is killed
      and :data:`HOST_SLEEP_EXIT` returned — independent of, and typically
      well before, the runtime ceiling above: a leg that slept through a
      multi-hour suspend should never be trusted to resume cleanly, whatever
      its eventual wall-clock age would have been.

    Workflow legs (#3681): ``claude -p`` running a **workflow** (multiple
    agents — implement, then adversarial review, then fix — chained inside
    one invocation) emits a `result` event when the *outer* turn ends, before
    the workflow it kicked off in the background has actually finished; the
    real, final `result` only appears once the workflow (and every subagent
    it spawned) completes. With the default ``workflow=False`` behavior above
    — a one-way latch on ``log_has_result`` — that placeholder would be
    mistaken for completion and the grace-period teardown below would kill
    the still-running workflow out from under itself.

    When ``workflow=True``, ``log_has_result`` is expected to be a
    workflow-aware callable (built from :func:`_log_last_event_is_result`)
    that answers "is the **last** line of the log right now a result event?"
    rather than "has a result event ever appeared?". The completion gate
    below then RE-ARMS: if ``log_has_result`` ever reports ``False`` again
    after having reported ``True`` (because the workflow appended more
    output), ``result_seen_at`` is cleared back to ``None`` so the grace
    period restarts from scratch on the next real completion. A result line
    only triggers the grace-period teardown once it has stayed the last line
    of the log for the whole grace window — exactly the semantics needed to
    survive the placeholder result without disabling the safety net
    entirely. The default ``workflow=False`` path is untouched: the latch
    never resets, byte-identical to pre-#3681 behavior.

    The keyword-only parameters exist for tests to inject short timeouts and
    mock kill/clock/cost/wall-clock behavior.
    """
    start = clock()
    wall_start = wall_clock()
    last_mono = start
    last_wall = wall_start
    result_seen_at: float | None = None
    output_seen = False
    cost_warned = False
    ceiling_armed = bool(
        cost_ceiling_usd and cost_ceiling_usd > 0 and read_cost_usd is not None
    )
    if ceiling_armed:
        # Hoisted out of the poll loop — this runs every `poll_interval`.
        from coord.spend_ceiling import WARN_FRACTION  # noqa: PLC0415

        warn_at = cost_ceiling_usd * WARN_FRACTION

    while True:
        try:
            return proc.wait(timeout=poll_interval)
        except subprocess.TimeoutExpired:
            pass

        now_mono = clock()
        now_wall = wall_clock()
        elapsed = now_mono - start

        # #2638: host-sleep detection — compare THIS poll interval's
        # monotonic delta to its wall-clock delta, not the cumulative
        # elapsed-since-start (a long-but-genuinely-running leg has both
        # deltas large and roughly equal the whole way through; only a
        # suspend produces a one-interval gap this size). Checked before
        # every other watchdog: it is the more specific diagnosis, and
        # explains why a leg might otherwise look TTFT-silent or ceiling-
        # breached.
        #
        # Gated on `result_seen_at is None` for the identical reason the
        # runtime ceiling and #2131's spend ceiling both are: once the
        # worker has logically finished, the grace-period teardown below
        # owns the outcome. Without this gate, a suspend/resume straddling
        # that short post-result teardown window would kill and mislabel an
        # already-finished leg as a host-sleep kill instead of letting it
        # land DONE.
        mono_delta = now_mono - last_mono
        wall_delta = now_wall - last_wall
        last_mono, last_wall = now_mono, now_wall
        if (
            result_seen_at is None
            and wall_delta - mono_delta >= sleep_divergence_s
        ):
            _append_log_line(
                log_path,
                "# reap: SIGKILL — host sleep detected (wall clock advanced "
                f"{wall_delta:.0f}s vs {mono_delta:.0f}s monotonic over one "
                "poll interval) (#2638)\n",
            )
            killpg(proc.pid, signal.SIGKILL)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            return HOST_SLEEP_EXIT

        # First-output / TTFT watchdog: catch a worker that emits zero bytes.
        # Once any output is seen the watchdog is satisfied forever (never
        # re-armed) so slow-but-emitting workers pass.
        if first_output_timeout > 0 and not output_seen:
            if log_has_output(log_path):
                output_seen = True
            elif elapsed >= first_output_timeout:
                _append_log_line(
                    log_path,
                    f"# reap: no first output in {first_output_timeout:.0f}s — "
                    "killing process group (suspected daemon-spawn stall)\n",
                )
                killpg(proc.pid, signal.SIGKILL)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                return NO_FIRST_OUTPUT_EXIT

        # Detect logical completion: worker emitted its final result event.
        #
        # #3681: for a workflow leg, `log_has_result` answers "is the last
        # line of the log a result event right now?" (see
        # `_log_last_event_is_result`), so it can flip back to False after
        # having been True — the outer turn's placeholder result, followed
        # by more workflow/subagent output. Re-arm by clearing
        # `result_seen_at` in that case so the grace period never fires off
        # a result line that turned out not to be final. Non-workflow legs
        # keep the one-way latch: once set, never cleared.
        has_result_now = log_has_result(log_path)
        if result_seen_at is None and has_result_now:
            result_seen_at = clock()
            _append_log_line(
                log_path,
                "# reap: worker emitted result; awaiting clean exit\n",
            )
        elif workflow and result_seen_at is not None and not has_result_now:
            result_seen_at = None
            _append_log_line(
                log_path,
                "# reap: workflow still running after result event; "
                "resuming wait\n",
            )

        # #2638: wall-clock runtime ceiling — measured from `wall_start`, NOT
        # from the monotonic `start` above, so a suspend that stalls
        # monotonic time cannot silently hold this open forever. Gated on
        # `result_seen_at is None` for the identical reason #2131's spend
        # ceiling is: once the worker has logically finished, the grace-
        # period teardown below owns the outcome — killing here instead
        # would mislabel a completed leg as a ceiling kill merely because
        # its teardown straddled the ceiling.
        if runtime_ceiling_s and runtime_ceiling_s > 0 and result_seen_at is None:
            wall_elapsed = now_wall - wall_start
            if wall_elapsed >= runtime_ceiling_s:
                _append_log_line(
                    log_path,
                    "# reap: SIGKILL — wall-clock runtime ceiling breached "
                    f"({wall_elapsed:.0f}s of {runtime_ceiling_s:.0f}s) "
                    "(#2638)\n",
                )
                killpg(proc.pid, signal.SIGKILL)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                return RUNTIME_CEILING_EXIT

        # #2131: per-leg spend ceiling. Only while the leg is still running
        # (see the docstring for why a post-`result` kill is never useful),
        # and only ever acting on a value the meter could actually read.
        if ceiling_armed and result_seen_at is None:
            try:
                spent = read_cost_usd()
            except Exception:  # noqa: BLE001 — fail open, never break the reap
                spent = None
            if spent is not None:
                if not cost_warned and spent >= warn_at:
                    cost_warned = True
                    _append_log_line(
                        log_path,
                        f"STATUS: spend ${spent:.2f} has passed "
                        f"{WARN_FRACTION:.0%} of the ${cost_ceiling_usd:.2f} "
                        "per-leg ceiling → the leg will be killed if it "
                        "reaches the ceiling → confidence: high (#2131)\n",
                    )
                if spent >= cost_ceiling_usd:
                    _append_log_line(
                        log_path,
                        f"# reap: SIGKILL — spend ceiling breached "
                        f"(${spent:.2f} of ${cost_ceiling_usd:.2f}) (#2131)\n",
                    )
                    killpg(proc.pid, signal.SIGKILL)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    return SPEND_CEILING_EXIT

        if result_seen_at is not None and clock() - result_seen_at >= grace_after_result:
            # Worker logically done but process group still alive — force-kill.
            _append_log_line(
                log_path,
                f"# reap: SIGTERM process group after {grace_after_result:.0f}s grace\n",
            )
            killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _append_log_line(
                    log_path,
                    "# reap: SIGKILL process group (SIGTERM ignored)\n",
                )
                killpg(proc.pid, signal.SIGKILL)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    _append_log_line(
                        log_path,
                        "# reap: process group survived SIGKILL; abandoning wait\n",
                    )
            return 0  # Worker's work was complete before we killed the runtime.

        if elapsed >= max_wait:
            # Absolute safety net: worker never emitted a result and ran past
            # the max-wait cap. Treat as failed and kill the group.
            _append_log_line(
                log_path,
                f"# reap: SIGKILL after {max_wait:.0f}s max-wait without result line\n",
            )
            killpg(proc.pid, signal.SIGKILL)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            return 137  # SIGKILL convention


# #3681: the GitHub issue label that opts a ``type="work"`` dispatch into
# ``AssignmentSpec.workflow=True`` — see that field's docstring below.
# ``coord/dispatch.py`` checks ``proposal.issue_labels`` for exactly this
# string, gated to ``type="work"`` the same way the existing #2188
# ``issue_labels`` precedent (``provider_issue_labels``) already is.
WORKFLOW_LEG_LABEL = "coord:workflow"

# #3722: the model-selection label (`models.labels.ultracode` in
# coordinator.yml, resolved independently by `coord.config.ModelsConfig`)
# that operators expect to *also* mean "run this thoroughly" — i.e. imply
# `WORKFLOW_LEG_LABEL` — rather than silently staying a single opus leg.
ULTRACODE_LABEL = "ultracode"

# #4128: the opt-in label for the canned *tranche* workflow template — a
# `coord:workflow` leg whose Workflow-tool script is the fixed
# implement -> integrate -> review -> fix recipe in `tranche_template.js`
# (parameterized with this issue's children/base SHA/prep pack) rather than
# a structure the worker invents from scratch each time. Implies
# `WORKFLOW_LEG_LABEL` the same way `ULTRACODE_LABEL` does — a tranche leg
# IS a workflow leg, just one with a prescribed shape.
TRANCHE_LEG_LABEL = "coord:tranche"


def is_workflow_leg(proposal_type: str, issue_labels: list[str] | None) -> bool:
    """Whether a ``type="work"`` dispatch should run as a multi-agent workflow.

    True when the issue carries ``WORKFLOW_LEG_LABEL``, ``ULTRACODE_LABEL``
    (#3722: ``ultracode`` implies the workflow opt-in, not just the opus
    model), or ``TRANCHE_LEG_LABEL`` (#4128: a tranche leg is a workflow leg
    with a canned template). Every non-``"work"`` proposal type (test,
    review, fix, ...) is never a workflow leg, regardless of labels.

    Single source of truth for this question: ``coord/dispatch.py`` (the
    wire ``AssignmentSpec.workflow`` payload) and ``coord/state.py`` (the
    recorded assignment ``mode`` column) both call this instead of
    re-deriving the condition, so the two surfaces cannot drift apart.
    """
    labels = issue_labels or []
    return proposal_type == "work" and (
        WORKFLOW_LEG_LABEL in labels
        or ULTRACODE_LABEL in labels
        or TRANCHE_LEG_LABEL in labels
    )


def is_tranche_leg(proposal_type: str, issue_labels: list[str] | None) -> bool:
    """Whether a ``type="work"`` dispatch should use the canned #4128
    tranche workflow template, rather than a generic #3681 workflow leg
    left to invent its own multi-agent structure.

    True only when the issue explicitly carries ``TRANCHE_LEG_LABEL`` —
    unlike ``is_workflow_leg``, ``ULTRACODE_LABEL`` does NOT imply this:
    "do the most thorough thing" is not the same ask as "use the specific
    pilot batch recipe". Gated to ``type == "work"`` like
    ``is_workflow_leg``, so the same label on a review/test/fix leg for the
    same issue never opts in.

    Single source of truth for this question — ``coord/dispatch.py`` (the
    wire ``AssignmentSpec.tranche`` payload) is the only other caller.
    """
    labels = issue_labels or []
    return proposal_type == "work" and TRANCHE_LEG_LABEL in labels


@dataclass
class AssignmentSpec:
    """What the coordinator hands to an agent. Stable shape on the wire."""

    repo_name: str
    repo_path: str
    issue_number: int
    issue_title: str
    briefing: str
    files_allowed: list[str] = field(default_factory=list)
    files_forbidden: list[str] = field(default_factory=list)
    branch: str | None = None
    pull_repos: list[str] = field(default_factory=list)
    artifact_paths: list[str] = field(default_factory=list)
    # #352: per-repo new-issue guidance (only for type="new-issue-chat").
    new_issue_guidance: str = ""
    # #4166: the repo's declared fast compliance set (only for type="work"/
    # "fix") — appended to the system prompt so the worker runs it before
    # its final push. Empty means the repo declared no `precheck`.
    precheck: str = ""
    # "work" (default) or "review". The agent treats both the same — what
    # differs is the briefing and (for reviewers) the system prompt.
    type: str = "work"
    # Optional override of WORKER_SYSTEM_PROMPT. Reviewers need a different
    # system prompt because they're allowed to run `gh pr review` while
    # workers are not.
    system_prompt: str | None = None
    # PR number being reviewed (only set for type="review").
    review_target: str | None = None
    # Command patterns the worker must not run. Soft-enforced via the
    # FORBIDDEN COMMANDS prompt text (`build_deny_prompt`) for every entry,
    # and ALSO CLI-enforced via `--disallowedTools` for the `review`-type
    # subset (`REVIEW_DENY_COMMANDS`, #2461) and the Windows image-name-kill
    # subset (`WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS`, #3663) — see
    # `worker_disallowed_tools`.
    deny_commands: list[str] = field(default_factory=list)
    # Claude model tier alias (e.g. "haiku", "sonnet", "opus"). When None,
    # the worker command omits --model so claude -p picks its default.
    model: str | None = None
    # When True, ignore existing issue-N-* branches and create a fresh branch
    # from the default branch. Used by --force dispatch to avoid stale branches.
    fresh_branch: bool = False
    # #target_branch: override the slugified-title-derived branch name with
    # an explicit existing branch.  Used by the auto-loop's fix dispatch so
    # the fix worker pushes commits to the ORIGINAL work's branch (and the
    # same PR gets the fix) instead of creating a new orphan branch from
    # the `[fix-N]` issue-title prefix.  When set, the agent checks out
    # this branch directly instead of deriving from issue_number + title.
    target_branch: str | None = None
    # #315: when set, pass `--resume <session_id>` to claude -p so it loads
    # the prior conversation and continues it.  The `briefing` field IS the
    # new user message; claude reads the prior conversation via --resume and
    # then sees this as the next user turn.  Only set for chat-continue
    # re-dispatches; regular work/plan/review dispatches leave this None.
    resume_session_id: str | None = None
    # #425: optional provider override naming a provider in the agent's
    # configured providers registry.  When None the agent uses its default
    # ``claude -p`` spawn path (byte-identical to pre-#425 behaviour) — no
    # provider lookup is performed and no safety gate runs.  When set, the
    # named provider's :meth:`~coord.providers.base.Provider.capabilities`
    # are inspected by :meth:`AgentServer.assign` and the spawn is routed
    # through :meth:`AgentServer._spawn_pty` if the provider is a
    # :class:`~coord.providers.claude_pty.ClaudePtyProvider`.
    #
    # #1796: when ``provider`` is set but does not match a key in this
    # agent's local ``providers`` registry — always true for a config-free
    # agent, which has none — resolution now falls to ``provider_def``
    # below rather than silently degrading to the legacy claude path.
    provider: str | None = None
    # #1796: the resolved provider's definition (type/binary/model/env/
    # extra_args), serialized by ``coord.providers.provider_def_to_wire`` and
    # carried alongside ``provider`` so a config-free agent (no local
    # ``providers.definitions`` to look ``provider`` up in — see
    # docs/EPHEMERAL_WORKERS.md) can still build the right
    # :class:`~coord.providers.base.Provider` instance, via
    # :func:`coord.providers.build_provider_from_wire`. ``None`` when the
    # coordinator itself had no ``ProviderDef`` for the resolved name, or
    # when ``provider`` itself is ``None``.  See
    # :meth:`AgentServer._resolve_provider` for the full resolution chain —
    # this field existing does not, on its own, get honoured anywhere else.
    provider_def: "dict[str, Any] | None" = None
    # #2131: per-leg spend ceiling in USD, resolved coordinator-side from
    # `budget.ceiling_for(type)` (coord/config.py) and carried here rather
    # than read from the agent's own config — a config-free agent
    # (docs/EPHEMERAL_WORKERS.md) has none to read. `None` (the default, and
    # what every agent sees when the coordinator has no `budget:` block)
    # means NO CEILING: the reap's watchdog never samples cost and behaves
    # exactly as it did pre-#2131.
    #
    # `coord/dispatch.py` omits the key entirely when there is no ceiling, so
    # an agent predating this field never sees an unrecognized kwarg (
    # `AssignmentSpec(**body)` in agent_app.py 400s on those) unless the
    # operator has actually configured one.
    cost_ceiling_usd: float | None = None
    # #2188: the issue's GitHub label names, mirroring `Proposal.issue_labels`
    # (#1430) — carried on the wire so a reap running on a config-free agent
    # (docs/EPHEMERAL_WORKERS.md; no local DB or GitHub token to ask) can
    # still see `coord.models.DELIVERABLE_ANALYSIS_LABEL` without an extra
    # round-trip. Only `coord/dispatch.py`'s `dispatch()` populates this (from
    # `proposal.issue_labels`, itself only set for `type="work"` dispatches —
    # see #1430's `model_for_labels`/`provider_for_labels` gating), and only
    # when non-empty — an agent predating this field 400s on an unrecognized
    # kwarg (`AssignmentSpec(**body)` in agent_app.py), same discipline as
    # every other optional wire field above. Empty by default: a spec with no
    # labels (or dispatched by a caller that never populated
    # `Proposal.issue_labels`) behaves exactly as before this field existed.
    issue_labels: list[str] = field(default_factory=list)
    # #2638: per-assignment override of the wall-clock runtime ceiling (see
    # `_DEFAULT_RUNTIME_CEILING_S`). `None` (the default) means "use this
    # agent's own configured default" — unlike `cost_ceiling_usd`, that
    # default is generous-but-ON by default (mirrors the TTFT watchdog's
    # always-on `first_output_timeout`, not the opt-in spend ceiling), so an
    # agent predating this field is not silently uncapped; only an explicit
    # non-positive value here disables the ceiling for THIS leg.  Carried on
    # the wire the same way `cost_ceiling_usd` is, for the same config-free-
    # agent reason (docs/EPHEMERAL_WORKERS.md).
    runtime_ceiling_s: float | None = None
    # #3673: "make the Test stage a plain runner by default" — when True AND
    # ``type == "smoke"`` AND ``smoke_command`` is set, ``_spawn`` runs
    # ``smoke_command`` directly as a subprocess
    # (:func:`run_plain_runner_command`) instead of spawning a ``claude -p``
    # session, and derives the Test-stage verdict from its exit code alone —
    # an LLM session is spawned only to SUMMARISE a failure
    # (:func:`AgentServer._spawn_plain_runner_failure_summary`), never to
    # decide pass/fail. Defaults to ``False`` — the same "unrecognized kwarg
    # 400s a config-free/older agent" discipline every other optional field
    # above follows — so only ``coord.smoke``'s own smoke dispatch (which
    # sets this ``True`` unconditionally for every leg it builds, #3673's
    # actual default-on policy) opts a leg into this path; every other
    # assignment type, and any caller that predates this field, is
    # completely unaffected.
    #
    # #3736: ``smoke_needs_judgement`` is no longer a second gate on this —
    # see that field's own docstring below for why every plain-runner leg,
    # judgement-needing or not, now takes this subprocess path.
    plain_runner: bool = False
    # #3673: the resolved shell command a plain-runner leg executes
    # (``coord.smoke.resolve_smoke_command``'s result, carried structurally
    # instead of only embedded in the ``claude -p`` briefing prose) — the
    # plain-runner path has no LLM to parse the briefing and extract it.
    # ``None`` when ``plain_runner`` is False, or for every spec predating
    # this field.
    smoke_command: str | None = None
    # #3673: the hard subprocess timeout (seconds) for ``smoke_command`` —
    # ``smoke_tests.timeout_seconds``, carried structurally because the
    # plain-runner path has no `claude -p` session to read it out of the
    # briefing prose and apply it itself the way `SMOKE_SYSTEM_PROMPT` step 2
    # asks a worker to. Deliberately a DIFFERENT field from
    # ``runtime_ceiling_s`` (the generic whole-assignment watchdog, several
    # hours by default) rather than overloading it: a plain-runner leg IS
    # just this one subprocess call, but a judgement-needing smoke leg is
    # still a full `claude -p` session that legitimately needs the much
    # longer generic ceiling, and the two must not collide.
    smoke_timeout_s: float | None = None
    # #3673: True when this leg's required capabilities need genuine
    # judgement rather than a bare exit code (GUI/real-host drivers — see
    # ``coord.smoke.smoke_needs_judgement``). Still carried on the wire and
    # still read by ``coord.smoke``'s own dispatch bookkeeping, but #3736
    # removed its use as a SECOND gate in ``_spawn``: it no longer routes a
    # leg to the ordinary ``claude -p`` chat path on its own.
    # ``SMOKE_SYSTEM_PROMPT`` (``coord.smoke``) has no actual GUI/real-host
    # judgement logic beyond polling the same command and reading its exit
    # code, so a judgement-needing leg gains nothing from that path that the
    # plain-runner subprocess doesn't already do — while losing the Bash
    # tool's 600s ceiling, which a long judgement-needing build (e.g. a cold
    # Windows cross-compile) can exceed and get backgrounded-and-abandoned
    # into a #2244 no-verdict park (see ``_spawn``'s own comment for detail).
    smoke_needs_judgement: bool = False
    # #3681: opts a ``type="work"`` leg into running as a Claude Code
    # *workflow* — multiple agents (implement → adversarial review → fix)
    # chained inside one `claude -p` invocation instead of coord dispatching
    # separate Work/Review legs. When True: `Workflow` (and `Task`, for
    # subagents) are no longer added to `--disallowedTools`
    # (`worker_disallowed_tools`); `WORKER_SYSTEM_PROMPT` gets an extra
    # section telling the worker to run the task as a workflow, wait for it,
    # and commit+push before its own final message; and the reap thread's
    # `log_has_result` check becomes workflow-aware (`workflow=True` into
    # `_wait_for_proc_or_result`, built from `_log_last_event_is_result`) so
    # the workflow's own placeholder "running in background" result event
    # never trips the grace-period teardown early. Defaults to ``False`` —
    # the same "unrecognized kwarg 400s a config-free/older agent" discipline
    # every other optional field above follows — so only a dispatch that
    # explicitly opted an issue in (the `coord:workflow` label; see
    # `coord/dispatch.py`) ever sets this, and every other leg, including
    # Review/smoke/new-issue-chat, is completely unaffected.
    #
    # #3681 item 6: this leg's `mode` ("single" vs "workflow") is also
    # recorded on the board row (`coord/state.py`) so review rounds, the
    # request-changes rate, and cost can be compared between the two leg
    # kinds over a sample of issues before anyone considers relaxing Test or
    # Review for workflow legs — a decision this field intentionally does
    # NOT make on its own.
    workflow: bool = False
    # #4128: opts an already-``workflow=True`` leg into the canned
    # *tranche* template (`tranche_template.js`) instead of leaving the
    # worker to design the implement/integrate/review/fix structure itself.
    # When True, the system prompt gets an extra section embedding that
    # template's literal text (`_tranche_leg_system_prompt_suffix`), on top
    # of (not instead of) the generic `workflow` suffix above — the
    # isolation/fail-fast/size guardrails from #3730 still apply in full.
    # Defaults to ``False`` with the same "never 400 an older agent on an
    # unrecognized kwarg" discipline as every other optional field here, so
    # only a dispatch whose issue explicitly carries `TRANCHE_LEG_LABEL`
    # (see `coord/dispatch.py`) ever sets this.
    tranche: bool = False
    # #4531: this repo's `Repo.worker_plugins` opt-in, carried onto the wire
    # so a config-free agent (docs/EPHEMERAL_WORKERS.md) doesn't need a local
    # `coordinator.yml` lookup to know it. ``False`` (the default, and what
    # every spec predating this field resolves to) means
    # `default_worker_command` suppresses this leg's Claude Code plugins —
    # including LSP plugins like `rust-analyzer-lsp`, which otherwise start
    # one language server per headless worker, uncounted against any machine
    # memory budget (the macmini swap-fill this field exists to stop). Only
    # `coord/dispatch.py`'s `dispatch()` ever sets this ``True``, and only
    # when the repo explicitly opted in — every other call site that builds
    # an `AssignmentSpec` (smoke, chat types, tests) leaves the suppression
    # on by default.
    worker_plugins: bool = False


class _GitError(RuntimeError):
    pass


# #1797: substrings git/GitHub emit for a credential/auth-shaped push
# rejection (case-insensitive match against the combined stderr of a failed
# `git push`). Deliberately narrow — matched only against the *reap-time*
# safety-net push (see `_reap` below) to decide whether a push failure is
# surfaced as its own FAILED outcome (`push_failure_reason`) or treated as
# before (logged, non-fatal).
#
# The distinction matters because that push is attempted unconditionally,
# including against repos with no `origin` configured at all — every repo
# fixture in this test suite, and any genuinely local-only/airgapped
# deployment (see `_commits_ahead`'s docstring). That failure mode ("fatal:
# 'origin' does not appear to be a git repository") is expected and must
# stay non-fatal. An auth failure against a real, configured remote — e.g.
# the credential-helper quoting bug that motivated this constant, where
# cloud-init baked an empty `$GH_TOKEN` into `~/.gitconfig` at image-bake
# time instead of leaving it to expand at push time — is not: it means a
# worker's real commits may be stuck in a worktree that never reached
# origin, and silently landing on DONE (or the unrelated "0 commits"
# ADVISORY) would hide exactly that.
_AUTH_PUSH_FAILURE_MARKERS = (
    "authentication failed",
    "invalid username or token",
    "password authentication is not supported",
    "could not read username",
    "could not read password",
    "permission denied (publickey)",
    "terminal prompts disabled",
)


def _is_auth_push_failure(message: str) -> bool:
    """True when *message* (a failed push's error text) looks like a
    credential/auth rejection rather than e.g. "no remote configured" or a
    network blip. See `_AUTH_PUSH_FAILURE_MARKERS` for why this is scoped
    narrowly rather than firing on any push failure."""
    lowered = message.lower()
    return any(marker in lowered for marker in _AUTH_PUSH_FAILURE_MARKERS)


# #3869: substrings git emits when a push is rejected for moving backwards
# relative to what it expected on the remote — a plain non-fast-forward
# rejection ("! [rejected] ... (non-fast-forward)") or a `--force-with-
# lease` rejection where the remote moved out from under the recorded lease
# SHA ("stale info"). Only checked against the *reap-time* safety-net push
# for `_HISTORY_REWRITE_TYPES` legs (see `_reap` below) — for every other
# leg type a rejection here just means "the worker already pushed", which
# stays non-fatal exactly as before this constant existed.
_NON_FAST_FORWARD_PUSH_FAILURE_MARKERS = (
    "non-fast-forward",
    "stale info",
    "fetch first",
)


def _is_non_fast_forward_push_failure(message: str) -> bool:
    """True when *message* (a failed push's error text) looks like the
    remote rejected it for being behind/diverged from what was expected,
    rather than e.g. an auth failure or "no remote configured". See
    `_NON_FAST_FORWARD_PUSH_FAILURE_MARKERS`."""
    lowered = message.lower()
    return any(
        marker in lowered for marker in _NON_FAST_FORWARD_PUSH_FAILURE_MARKERS
    )


def _git(cwd: Path, *args: str, timeout: float = 15.0) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        # Every caller treats `_GitError` as the one "this git command
        # didn't work" signal — a hung process (e.g. a slow `origin`) is
        # exactly as transient as a non-zero exit, so it raises the same
        # type rather than a bare `subprocess.TimeoutExpired` that would
        # skip every `except _GitError` call site.
        #
        # #4354: fold in this host's load at the moment of the kill, via
        # the SAME `_current_load_snapshot`/`format_timeout_load_note` pair
        # #4130 already uses for a plain-runner smoke timeout — one
        # question ("was this host just starved, or is git itself broken?"),
        # one rendering. A human staring at "worktree setup failed: ...
        # timed out after 15.0s" has no way to tell a scheduling delay from
        # a genuinely hung git process; the load note makes that visible
        # without re-probing a host that may no longer be under the same
        # load by the time anyone looks.
        raise _GitError(
            f"git {' '.join(args)} timed out after {timeout}s"
            f"{format_timeout_load_note(_current_load_snapshot())}: {exc}"
        ) from exc
    if result.returncode != 0:
        raise _GitError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


# Backoff schedule for `AgentServer._pull_dependency`'s retry of a
# transient `git pull` failure (a held `.git/index.lock`, or a network
# blip) — a handful of attempts spread over roughly 30s, comfortably longer
# than a lock held by a sibling leg's own concurrent pull into the same
# checkout is expected to survive. A test monkeypatches this module
# attribute directly to shrink it to near-zero so the retry path doesn't
# actually sleep.
_PULL_RETRY_DELAYS_S: tuple[float, ...] = (2.0, 4.0, 8.0, 16.0)

# Substrings (case-insensitive) in a failed `git pull`'s stderr that mark the
# failure as transient — worth the retry above rather than failing the leg
# outright. Anchored on git's own index.lock message (see
# `_GIT_LOCK_PATH_RE` below, which pulls the lock path out of the same text)
# and a handful of well-known network blips. Deliberately narrow: a real
# merge conflict, a `--ff-only` divergence, or a bad ref must still fail
# fast — retrying can never fix those, and silently eating 30s on every such
# failure would make a genuine config error look like a hang.
_TRANSIENT_GIT_PULL_RE = re.compile(
    r"("
    r"unable to create '[^']+\.lock': file exists"
    r"|could not resolve host"
    r"|connection timed out"
    r"|connection reset by peer"
    r"|the remote end hung up unexpectedly"
    r"|operation timed out"
    r"|temporary failure in name resolution"
    r"|early eof"
    r")",
    re.IGNORECASE,
)

# Pulls the lock file path out of git's own "Unable to create '<path>':
# File exists" message, so a persistent-lock failure (retries exhausted)
# can name it plainly rather than just echoing git's generic text.
_GIT_LOCK_PATH_RE = re.compile(r"[Uu]nable to create '([^']+)': File exists")


def _is_transient_pull_error(message: str) -> bool:
    """True when *message* (a failed `git pull`'s error text) looks
    transient — a lock held by another git process, or a network blip —
    rather than a real conflict that retrying can never resolve."""
    return bool(_TRANSIENT_GIT_PULL_RE.search(message))


def _git_lock_path_from_error(message: str) -> str | None:
    """The lock file path named in *message*, when it is an
    index.lock-shaped failure — otherwise ``None``."""
    m = _GIT_LOCK_PATH_RE.search(message)
    return m.group(1) if m else None


def _remote_already_has_head(
    wt_path: Path, remote: str, branch: str, *, timeout: float = 30.0
) -> bool:
    """True when *remote*'s copy of *branch* already contains the worktree's
    current ``HEAD`` as an ancestor (#2356).

    Used by `_reap`'s belt-and-suspenders push-failure handling: an
    auth-shaped failure pushing to *remote* does NOT necessarily mean the
    worker's commits never reached it — a worker that hit the same broken
    write-credential wall (e.g. an HTTPS credential helper with nothing to
    expand in a non-interactive shell) may have already worked around it by
    pushing the same commit over a different remote/protocol, most commonly
    an explicit ``git@github.com:...`` SSH URL (the #2269 incident). That
    push landed on the SAME GitHub-hosted branch this function now checks —
    it never touches a second remote name in the worktree's own git config.

    Fetching *branch* is a READ operation (``git fetch`` invokes
    upload-pack, not receive-pack), which commonly still succeeds — via
    anonymous access on a public repo, or a still-valid read-scoped
    credential — even when the WRITE credential that just failed the push
    is broken or missing entirely. So this is a meaningfully independent
    signal from the push that just failed, not a re-run of the same failing
    operation.

    Returns ``False`` — never raises — on any git failure: the branch
    missing on the remote, a network error, or `merge-base` reporting "not
    an ancestor" all resolve to "unknown/genuinely behind", and an unknown
    remote state must never suppress the real #1797 failure signal (nothing
    ever reached the remote).
    """
    try:
        _git(wt_path, "fetch", remote, branch, timeout=timeout)
        _git(wt_path, "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD")
        return True
    except (_GitError, subprocess.TimeoutExpired):
        return False


def _is_linked_worktree(repo_path: Path) -> bool:
    """True when *repo_path* is a linked ``git worktree`` rather than the
    checkout that owns its ``.git`` directory (#1729, H-6's guard 2).

    Ports ``.githooks/_lib.sh``'s ``gfy_is_linked_worktree`` predicate to
    Python instead of re-deriving it: a linked worktree's own ``--git-dir``
    (a ``.git/worktrees/<name>`` subdirectory of the *common* dir) differs
    from ``--git-common-dir``; the base checkout's are the same path. The
    self-heal rebuild must never run here — a linked worktree's
    ``graphify-out/`` entries are symlinks to the shared base graph (see
    ``coord.graph_health``'s module docstring), so a rebuild in the
    worktree would overwrite the base graph from a feature-branch tree,
    and the worktree itself can be reaped mid-rebuild.

    Best-effort like the rest of this module's git helpers: a *repo_path*
    git can't read (already gone, not a repo at all) reports ``False`` so
    the caller's "skip it" branch never fires on a wrong answer either way
    — the caller separately requires the path to exist and be a real
    checkout before it gets here.
    """
    try:
        git_dir = _git(repo_path, "rev-parse", "--git-dir")
        common_dir = _git(repo_path, "rev-parse", "--git-common-dir")
    except (_GitError, FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return False

    def _abs(raw: str) -> Path:
        p = Path(raw)
        try:
            return (repo_path / p).resolve() if not p.is_absolute() else p.resolve()
        except OSError:
            return repo_path / p

    return _abs(git_dir) != _abs(common_dir)


def _resolved_path_str(raw: str | Path) -> str:
    """*raw* with ``~`` expanded and symlinks resolved, for comparing a
    config checkout path against an assignment's ``repo_path``."""
    p = Path(raw).expanduser()
    try:
        return str(p.resolve())
    except OSError:
        return str(p)


def _graphify_update(repo_path: Path, *, timeout: float = 600.0) -> tuple[bool, str]:
    """Run ``graphify update .`` in *repo_path* (#1729, H-6's self-heal).

    Thin delegate to :func:`coord.graph_health.run_graphify_update` (#2237),
    which is the single place that decides what command coord shells out to
    and with which flags — ``coord repo doctor --fix`` repairs checkouts on
    every machine through the same function, and two copies of "the command
    graphify's hooks run, never ``--force``" is exactly the split-brain that
    would let one of them quietly acquire the flag that caused the
    2026-08-02 incident.

    Kept as a module-level name here because it is the seam the self-heal
    tests patch. Returns ``(ok, detail)``.
    """
    from coord.graph_health import run_graphify_update  # noqa: PLC0415

    return run_graphify_update(repo_path, timeout=timeout)


# #2212: count how many Bash commands in a worker's leg invoked `graphify` —
# the measurable half of the graph-first navigation rule in
# WORKER_SYSTEM_PROMPT above. The rule has lapsed into disuse before (see
# #2212's issue body) because nothing tracked whether workers actually
# queried the graph; this is written into every reaped worker's log (see
# the "# reap: done" line in `_reap`) as a plain `grep`-able counter — zero
# across N consecutive legs means the prompt instruction isn't landing.
# Deliberately NOT a DB column: this is a cheap, best-effort signal, not a
# gate anything blocks on, so it stays out of the Assignment schema/migrations.
# #2236: the pattern itself now lives in `coord.worker_events`, which grew a
# need for it when the summary parser started recording each query's OUTCOME
# and not just the count. Imported lazily (like every other
# `coord.worker_events` use in this module) rather than duplicated, so the two
# halves of the measurement can never drift apart on what counts as a query.


def _count_graphify_invocations(bash_commands: list[str]) -> int:
    """Count *bash_commands* entries that invoke the ``graphify`` CLI.

    Matches ``graphify`` as a command token — at the start of the string,
    after a shell separator (``;``, ``&&``, ``||``, ``|``), or after a bare
    newline (multi-line Bash tool calls, e.g. ``cd repo\\ngraphify query
    "..."``) — so ``graphify query "..."`` counts but a path or string that
    merely contains the substring ``graphify`` (e.g. ``cat
    graphify-out/graph.json``, where ``graphify`` is a path component rather
    than a command) does not.

    Note this counts matching *entries* in ``bash_commands``, not individual
    invocations: a single command like ``"graphify query a && graphify query
    b"`` counts once, not twice. Treat the result as an "at least one graph
    query this leg" signal, not an exact invocation tally.
    """
    from coord.worker_events import is_graphify_command  # noqa: PLC0415

    return sum(1 for cmd in bash_commands if is_graphify_command(cmd))


def _worktree_graph_present(
    worktree_path: str | None, repo_path_fallback: str | None = None
) -> bool:
    """True iff the worker's checkout has a **resolvable** ``graphify-out/graph.json``.

    #2236: ``graphify_invocations=0`` is ambiguous on its own. Two of five
    repos ship no graph and no ``.githooks/post-checkout``, so their worktrees
    get an empty ``graphify-out/`` — and the worker prompt's own escape hatch
    ("no graph? skip straight to grep, silently") then fires correctly and
    says nothing. Those workers were *obeying* the rule, not ignoring it, and
    the counter cannot tell them apart from a worker that had a graph and
    never asked. Recording this alongside the count is what disambiguates.

    *repo_path_fallback* mirrors the branch-capture logic a few hundred
    lines up in ``_reap`` ("for legacy assignments (no worktree_path) we
    fall back to the main repo clone"): a legacy/non-worktree assignment has
    no ``worktree_path`` at all, but its worker still ran against
    ``spec.repo_path`` directly, which may have a perfectly good graph.
    Without this fallback, every legacy assignment logs ``graph_present=0``
    regardless — conflating "no worktree" with "no graph".

    ``exists()`` follows symlinks deliberately: a linked worktree's
    ``graph.json`` is a symlink into the base checkout (see
    ``coord/graph_health.py``), and a *dangling* symlink is exactly as
    graph-blind as no file at all — so both must read as absent.
    """
    path = worktree_path or repo_path_fallback
    if not path:
        return False
    try:
        return (Path(path) / "graphify-out" / "graph.json").exists()
    except OSError:
        return False


def _format_graphify_query_lines(queries: Iterable[Any]) -> list[str]:
    """Render per-query ``# graphify_query …`` log lines (#2236).

    ``graphify_invocations=N`` counts attempts but cannot distinguish
    "queried and got a useful answer" from "queried, got nothing, fell back to
    grep" — and those imply opposite fixes (a habit problem the prompt can
    move, vs. a graph coverage/quality problem no amount of prompting helps).
    One line per query, ``grep``-able on ``outcome=``, with the command text
    last because it is the only free-form field.
    """
    lines: list[str] = []
    for q in queries:
        results = getattr(q, "results", None)
        # `worker_events._truncate` already newline-strips and trims this
        # when the `GraphifyQuery` entry is built — no need to redo it here.
        command = str(getattr(q, "command", ""))
        lines.append(
            f"# graphify_query: outcome={getattr(q, 'outcome', 'unknown')} "
            f"results={results if results is not None else '?'} "
            f"cmd={command!r}\n"
        )
    return lines


def _infer_repo_github_slug(repo_path: str) -> str | None:
    """Best-effort ``owner/repo`` slug for *repo_path*'s ``origin`` remote (#1492).

    The agent never learns the GitHub slug configured in the coordinator's
    ``coordinator.yml`` — :class:`AssignmentSpec` (the wire shape a worker is
    dispatched with) carries only ``repo_name``/``repo_path``; the
    coordinator owns config, the agent is a dumb dispatcher. Checking whether
    an ADVISORY assignment's work has gone terminal on GitHub needs the slug
    anyway (:func:`coord.github_ops.work_is_terminal` takes one directly), so
    this derives it from the checkout's own ``origin`` remote URL instead of
    threading a new field through every assignment spec on the wire.

    Handles both the SSH (``git@github.com:owner/repo.git``) and HTTPS
    (``https://github.com/owner/repo.git``) remote forms. Deliberately does
    NOT use a regex with a lazy repo-name match up to an optional ``.git``
    suffix — repo names may themselves contain dots (e.g. ``repo.js``),
    which a naive ``(?:\\.git)?$`` pattern would truncate. Stripping a
    literal trailing ``.git`` instead handles that correctly.

    Returns ``None`` on any failure (no ``origin`` remote, non-GitHub
    remote, missing/deleted worktree, git timeout) — callers must treat that
    as "can't check, leave the entry alone", matching ``work_is_terminal``'s
    own fail-open convention.
    """
    try:
        url = _git(Path(repo_path), "remote", "get-url", "origin").strip()
    except (_GitError, OSError, subprocess.TimeoutExpired):
        return None
    if "github.com" not in url:
        return None
    tail = url.split("github.com", 1)[1].lstrip(":/")
    tail = tail.removesuffix(".git").rstrip("/")
    parts = tail.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return "/".join(parts)


def _worktree_dirt(wt_path: Path) -> tuple[int, int] | None:
    """Return ``(tracked_changes, untracked_files)`` for *wt_path* (#1394).

    ``tracked_changes`` counts staged/unstaged modifications, additions and
    deletions of files git already knows about; ``untracked_files`` counts new
    files git does not track yet (``??`` entries).  ``git status --porcelain``
    honours ``.gitignore``, so build output and virtualenvs never show up.

    ``--untracked-files=all`` is required, not cosmetic: the default
    (``normal``) collapses an entire untracked directory into a single ``??
    dir/`` line, so a 5000-file ``node_modules`` would count as one file and
    slip under ``_WIP_RESCUE_MAX_FILES``.

    Returns ``None`` when git could not be asked (not a worktree, git missing,
    timeout).  Callers must treat ``None`` as "possibly dirty" and refuse to
    force-delete — guessing "clean" is what destroys work.
    """
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=str(wt_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30.0,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if result.returncode != 0:
        return None
    tracked = 0
    untracked = 0
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        if line.startswith("??"):
            untracked += 1
        else:
            tracked += 1
    return tracked, untracked


def _commits_ahead(wt_path: Path, base: str) -> int | None:
    """Number of commits HEAD is ahead of *base* in the worktree.

    Tries ``origin/<base>..HEAD`` first (the authoritative check when a
    remote is configured); falls back to ``<base>..HEAD`` for local-only
    repos (test fixtures and airgapped machines).  Returns ``None`` when
    both lookups fail (e.g. detached HEAD, base branch missing entirely).

    Callers should treat ``None`` as "unknown, assume non-zero" so a git
    failure never triggers a false advisory.

    This is the shared primitive used by both :meth:`AgentServer._commits_ahead`
    and :func:`coord.interactive.finalize_interactive_exit` (#466).
    """
    for ref in (f"origin/{base}", base):
        try:
            raw = _git(wt_path, "rev-list", "--count", f"{ref}..HEAD")
            return int(raw.strip())
        except (_GitError, ValueError):
            continue
    return None


def _pushed_commits_ahead(repo_path: Path, base: str, branch: str) -> int | None:
    """Commits ``origin/<branch>`` is ahead of *base*, checked from *repo_path*.

    #2552: used by ``_reap``'s post-cleanup recheck, run AFTER
    ``_cleanup_worktree`` has possibly already torn the worktree down — so,
    unlike :func:`_commits_ahead`, this never touches the (possibly gone)
    worktree directory. It reads from *repo_path* instead, which stays valid
    for the whole reap: branch refs (including ``refs/remotes/origin/*``)
    live in the shared ``.git`` directory, not per-worktree.

    Deliberately compares against the REMOTE-tracking ref ``origin/<branch>``
    rather than the local branch ref. A commit that only exists locally on
    this one agent (the push in ``_rescue_uncommitted_work`` can fail, same
    as any push) isn't yet something Test/Review/Merge — which all operate
    against GitHub — can act on, so it must not flip a status that implies
    "ready for the pipeline". Returns ``None`` when the remote ref can't be
    resolved at all (no ``origin`` configured, or the push never landed) —
    callers should treat that exactly like :func:`_commits_ahead`'s ``None``:
    unknown, don't act on it.
    """
    for base_ref in (f"origin/{base}", base):
        try:
            raw = _git(
                repo_path, "rev-list", "--count", f"{base_ref}..origin/{branch}"
            )
            return int(raw.strip())
        except (_GitError, ValueError):
            continue
    return None


_ISSUE_REF_RE = re.compile(r"#(\d+)")


def _foreign_issue_refs(
    subject: str,
    issue_number: int,
    extra_allowed: frozenset[int] = frozenset(),
) -> frozenset[int]:
    """Return the set of *foreign* issue numbers referenced in *subject* —
    those that are neither *issue_number* nor in *extra_allowed*.  Empty if
    the subject doesn't reference any foreign issue.

    *extra_allowed* (#2545): for a ``type="test-author"``/``"mock-author"``
    merge entry, *issue_number* is the milestone's TRACKING issue (every JIT
    slice for one milestone shares a single branch/PR — see
    ``Assignment.for_issue_number``'s docstring), but the slice's own commit
    correctly and necessarily cites its OWN child issue
    (``test(ms-4): ... slice #132``). Without this, every such commit was
    flagged FOREIGN on every single verify, regardless of whether the rebase
    was actually clean. Callers resolve the slice's own issue number (e.g.
    via ``coord.models.effective_issue_number``) and pass it here so a
    reference to *either* the tracking issue or the resolved slice issue
    counts as home, not foreign. Defaults to empty, preserving the original
    all-blocking-except-``issue_number`` behaviour for ordinary ``work``
    assignments.
    """
    refs = {int(m) for m in _ISSUE_REF_RE.findall(subject)}
    if not refs:
        return frozenset()
    home = {issue_number} | extra_allowed
    if refs & home:
        return frozenset()
    return frozenset(refs - home)


def _resolve_base_ref(wt_path: Path, base: str) -> str | None:
    """First of ``origin/<base>`` / ``<base>`` that resolves, else ``None``.

    Mirrors the :func:`_commits_ahead` fallback so the merge verification works
    against both real remotes and the local-only git fixtures the test-suite
    builds.  Resolving the ref ONCE (rather than per-query) keeps every count in
    :func:`verify_merge_branch` consistent with the same base.
    """
    for ref in (f"origin/{base}", base):
        try:
            _git(wt_path, "rev-parse", "--verify", "--quiet", ref)
            return ref
        except _GitError:
            continue
    return None


@dataclass
class MergeVerify:
    """Result of verifying a merge-prep branch against its target (#604).

    Attributes:
        default_ahead: Commits present in ``<base>`` but **missing** from
            ``HEAD`` (``git rev-list --count HEAD..<base>``).  MUST be 0 — the
            branch has to contain current ``<base>`` (the rebase actually
            happened and is up to date).  ``None`` when git couldn't determine
            it (base ref missing, detached HEAD) → treated as NOT ``ok``: an
            unverifiable merge branch must never pass as clean.
        added: ``(sha, subject)`` the branch contributes over ``<base>``
            (``<base>..HEAD``), newest first.  Captured for forensics — the
            worktree + reflog are removed on session exit, so this is the only
            post-hoc record of exactly what would merge.
        foreign: The subset of *added* whose subject references a *different*
            ``#NNN`` than the issue being merged (see :func:`_foreign_issue_refs`)
            **and** whose referenced issues are not known-closed — the
            heuristic for the #494 pollution.
            A non-empty ``foreign`` makes :attr:`ok` ``False`` (blocking).
        advisory_foreign: Like ``foreign`` but downgraded to advisory (#1279):
            commits whose subject references a foreign ``#NNN`` that is
            confirmed-closed (passed via ``closed_issue_numbers`` to
            :func:`verify_merge_branch`).  A worker typo-ing a *closed* issue
            in the commit subject cannot be live rebase-pollution — these are
            recorded for the operator but do **not** block the merge.
    """

    default_ahead: int | None
    added: list[tuple[str, str]]
    foreign: list[tuple[str, str]]
    advisory_foreign: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Clean to record ``done``: base fully contained AND no *blocking*
        foreign commits.  Advisory-only foreign commits do not block."""
        return self.default_ahead == 0 and not self.foreign

    def block_summary(self, base: str) -> str:
        """Operator-facing reason this branch is NOT merge-ready (for the
        ``blocked`` summary posted on the issue).  Only called when not ok."""
        parts: list[str] = []
        if self.default_ahead is None:
            parts.append(
                f"could not confirm the branch contains current `{base}` "
                "(git check failed)"
            )
        elif self.default_ahead != 0:
            parts.append(
                f"branch is missing {self.default_ahead} commit(s) from `{base}` "
                "— the rebase did not bring it up to date (run `git fetch` and "
                f"rebase onto `origin/{base}`)"
            )
        if self.foreign:
            flist = "; ".join(f"{sha[:9]} {subj}" for sha, subj in self.foreign)
            parts.append(
                f"{len(self.foreign)} foreign commit(s) that do not belong to "
                f"this issue: {flist}"
            )
        reason = "; ".join(parts) or "merge verification failed"
        return f"Merge-prep blocked (#604): {reason}."

    def advisory_note(self) -> str | None:
        """Return a human-readable note about advisory (non-blocking) foreign
        commits, or ``None`` if there are none.  Surfaced by
        ``coord verify-merge`` alongside the ✓ line when ``ok`` is ``True``."""
        if not self.advisory_foreign:
            return None
        flist = "; ".join(f"{sha[:9]} {subj}" for sha, subj in self.advisory_foreign)
        return (
            f"advisory: {len(self.advisory_foreign)} commit(s) reference "
            f"other (closed) issues — confirmed safe, not blocking: {flist}"
        )


def verify_merge_branch(
    wt_path: Path,
    *,
    base: str,
    issue_number: int,
    extra_allowed_issue_numbers: frozenset[int] = frozenset(),
    closed_issue_numbers: frozenset[int] = frozenset(),
) -> MergeVerify:
    """Verify a ``--merge-of`` branch before its terminal ``done`` is recorded.

    A merge-prep agent's job is to rebase the approved work branch onto the
    current default branch and force-push it, ready to merge.  It can get this
    wrong — rebase onto a stale base, or force-push a polluted history that
    drags in unrelated, already-merged commits — and still self-report ``done``
    (vimcode #494, 2026-06-15).  This pure-git check is the floor that catches
    that: see :class:`MergeVerify` for the fields.

    Pure ``git rev-list`` / ``rev-parse`` plumbing — no network, no subprocess
    ``claude``, no PTY — so the gate runs as a fast local-only test fixture.

    Args:
        extra_allowed_issue_numbers: Additional issue numbers, besides
            *issue_number*, that a commit subject may legitimately reference
            without being flagged foreign (#2545) — see
            :func:`_foreign_issue_refs`'s ``extra_allowed`` for why a
            ``test-author``/``mock-author`` merge entry needs this (its own
            slice issue, not just the milestone's tracking issue).
        closed_issue_numbers: Issue numbers that are known to be closed/merged
            in the upstream repo.  When a commit's subject references *only*
            issues in this set (and not ``issue_number`` or
            ``extra_allowed_issue_numbers``), it is downgraded from a
            **blocking** foreign finding to an **advisory** one (#1279).
            The rationale: a commit referencing a *closed* issue cannot be
            live rebase-pollution — it is almost certainly a worker typo in the
            commit subject.  Pass the empty frozenset (default) to preserve the
            original all-blocking behaviour when the caller has no closed-issue
            data available.
    """
    ref = _resolve_base_ref(wt_path, base)
    if ref is None:
        # Base ref missing entirely — can't verify anything.  default_ahead=None
        # makes this NOT ok (conservative): we won't pass an unverifiable branch.
        return MergeVerify(default_ahead=None, added=[], foreign=[])

    default_ahead: int | None
    try:
        raw = _git(wt_path, "rev-list", "--count", f"HEAD..{ref}")
        default_ahead = int(raw.strip())
    except (_GitError, ValueError):
        default_ahead = None

    added: list[tuple[str, str]] = []
    try:
        out = _git(wt_path, "log", "--format=%H%x09%s", f"{ref}..HEAD")
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            sha, _, subject = line.partition("\t")
            added.append((sha, subject))
    except _GitError:
        added = []

    foreign: list[tuple[str, str]] = []
    advisory_foreign: list[tuple[str, str]] = []
    for sha, subj in added:
        foreign_refs = _foreign_issue_refs(
            subj, issue_number, extra_allowed=extra_allowed_issue_numbers
        )
        if not foreign_refs:
            continue  # not flagged — own work or bare message
        # #1279: downgrade to advisory when ALL referenced foreign issues are
        # known-closed.  A commit that only references closed issues cannot be
        # live rebase-pollution dragged in from an open branch.
        if closed_issue_numbers and foreign_refs.issubset(closed_issue_numbers):
            advisory_foreign.append((sha, subj))
        else:
            foreign.append((sha, subj))
    return MergeVerify(
        default_ahead=default_ahead,
        added=added,
        foreign=foreign,
        advisory_foreign=advisory_foreign,
    )


def resolve_closed_issue_numbers(
    repo_github: str | None,
    foreign_commits: Iterable[tuple[str, str]],
    issue_number: int,
) -> frozenset[int]:
    """Resolve the ``closed_issue_numbers`` corroboration set (#1279) for
    :func:`verify_merge_branch` / the remote analogue, given the commits a
    first verify pass already flagged as (blocking) ``foreign``.

    Callers run a cheap pure-git verify pass first; only when it comes back
    with a non-empty ``foreign`` list is it worth spending a ``gh`` round-trip
    per referenced issue to see whether any of them are closed (and therefore
    downgradeable to advisory).  This keeps the common case — zero foreign
    commits — free of any GitHub call.

    Uses :func:`coord.github_ops.issue_is_closed`, which is best-effort and
    **fail-open** (returns ``False`` on any ``gh`` error) — a transient
    GitHub/CLI failure never silently downgrades a genuinely-foreign commit;
    it just stays blocking, same as before #1279.

    Returns an empty frozenset immediately when *repo_github* is falsy or
    *foreign_commits* is empty, so callers can skip the second verify pass
    entirely (``if closed: ...``) without an extra branch.

    Deliberately does **not** accept an ``extra_allowed_issue_numbers``
    parameter to thread through to :func:`_foreign_issue_refs` (#2545
    review): *foreign_commits* here is always the ``.foreign`` list a prior,
    ``extra_allowed``-aware :func:`verify_merge_branch` pass already
    produced, and ``_foreign_issue_refs`` treats any overlap with the "home"
    set (``{issue_number} | extra_allowed``) as voiding a commit's foreign
    status entirely — so no subject surviving into *foreign_commits* can
    reference an ``extra_allowed`` issue in the first place. If a future
    caller ever feeds this something other than a prior pass's ``.foreign``,
    re-check this assumption before relying on it.
    """
    foreign_commits = list(foreign_commits)
    if not repo_github or not foreign_commits:
        return frozenset()

    from coord import github_ops  # noqa: PLC0415

    candidates: set[int] = set()
    for _sha, subj in foreign_commits:
        candidates |= _foreign_issue_refs(subj, issue_number)
    closed = {n for n in candidates if github_ops.issue_is_closed(repo_github, n)}
    return frozenset(closed)


def _safe_realpath(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


# #2569: the fleet's ONE pinned, non-editable venv (docs/AGENT_OPERATIONS.md).
# ``~/.coord-venv`` is a symlink an operator atomically repoints at a
# ``.blue``/``.green`` real directory on release — see `_pinned_venv_bin_dirs`
# for why realpath (not the literal name) is what actually identifies it.
_PINNED_VENV_DIRNAME = ".coord-venv"


def _pinned_venv_bin_dirs(env: dict[str, str]) -> set[str]:
    """Realpath(s) of the fleet's pinned venv ``bin`` dir that must never
    appear on a worker's PATH (#2569: a worker's bare ``pip install -e .``
    landed in the LIVE ``~/.coord-venv``, crash-looping the whole fleet for
    ~11h — see the incident writeup on #2569).

    Resolved from *env*'s own ``HOME`` — the environment actually being
    built for the worker — not this process's, since the two can diverge
    once a provider's ``env:`` overrides are merged in.  Falls back to this
    process's home when *env* carries no ``HOME`` (matches
    ``os.path.expanduser``'s own fallback).

    ``~/.coord-venv`` is a symlink an operator atomically repoints at a
    ``.blue``/``.green`` real directory on every release (deploy runbook,
    docs/AGENT_OPERATIONS.md).  Realpath is what makes this match regardless
    of which side is currently live, and regardless of whether ``PATH``
    carries the symlink name or an already-resolved path.
    """
    home = env.get("HOME") or os.path.expanduser("~")
    return {_safe_realpath(os.path.join(home, _PINNED_VENV_DIRNAME, "bin"))}


def _strip_venv_bins_from_path(env: dict[str, str], venv_bins: set[str]) -> None:
    """Remove any ``PATH`` entry whose realpath is in *venv_bins*, in place.

    #2569: called both inside :func:`_worker_subprocess_env` and again at
    each spawn call site AFTER every later ``env.update(...)`` (cargo-cache
    overlay, ``provider.env()``) — a provider's own ``env:`` override
    (operator-authored in ``coordinator.yml``) could otherwise reintroduce a
    pinned venv bin dir onto ``PATH`` and silently undo the strip performed
    here. No-ops when *venv_bins* is empty or ``PATH`` is unset.
    """
    path = env.get("PATH", "")
    if not path or not venv_bins:
        return
    kept = [
        part
        for part in path.split(os.pathsep)
        if part and _safe_realpath(part) not in venv_bins
    ]
    env["PATH"] = os.pathsep.join(kept)


def _worker_subprocess_env(
    base_env: dict[str, str] | None = None,
    *,
    prefix: str | None = None,
    base_prefix: str | None = None,
    cwd: "str | Path | None" = None,
    assignment_id: str | None = None,
) -> dict[str, str]:
    """Environment for worker `claude -p` subprocesses, with the agent's own
    venv removed (#402).

    The agent runs from a venv whose ``bin`` is first on PATH (systemd unit),
    and workers are spawned with ``cwd`` inside an ephemeral
    ``~/.coord/worktrees/<id>`` checkout. Without sanitizing the environment, a
    worker that runs ``pip install -e .`` (e.g. following the repo's CLAUDE.md
    dev step) resolves ``pip`` to the *agent's* venv and pins its editable
    finder to the worktree. When the worktree is reaped the agent crash-loops
    with ``ModuleNotFoundError: No module named 'coord'``.

    Dropping the agent's venv ``bin`` from PATH (and clearing ``VIRTUAL_ENV`` /
    ``PYTHONHOME``) forces a worker's ``pip``/``python`` to its own venv instead
    of the agent's. The ``prefix != base_prefix`` check strips whenever THIS
    process detects itself as running inside a venv, so a system-Python agent
    never loses ``/usr/bin`` & co.

    #2569: that detection is a heuristic about *this* process, and it can be
    wrong, stale, or simply not fire for the process that ends up building a
    given worker's env — exactly what happened in the incident that gave rise
    to this note (an 11h fleet outage after a drive-launched worker's bare
    ``pip install -e .`` landed in the live ``~/.coord-venv``). So on top of
    the heuristic, this function ALSO strips the fleet's pinned venv by its
    well-known name (``~/.coord-venv``, resolved via realpath so the
    blue/green symlink swap doesn't matter — see `_pinned_venv_bin_dirs`).
    That second strip does not depend on this process's own venv detection at
    all, so it holds even when the heuristic above doesn't fire. It also sets
    ``PIP_REQUIRE_VIRTUALENV=true`` as an independent, second-layer guard: a
    worker that never creates its own venv (skips CLAUDE.md's Development
    recipe) gets a hard ``pip`` refusal instead of a silent install into
    whatever unstripped ``python``/``pip`` its PATH happens to resolve to.

    #1783: ``base_env`` is a straight copy of the agent daemon's environment,
    and the daemon's own ``PWD`` passes through untouched by default.
    ``Popen(..., cwd=...)`` sets the worker's *real* cwd correctly regardless,
    but some providers (e.g. opencode) resolve their working directory from
    the inherited ``PWD`` env var rather than ``getcwd()`` — so a stale
    ``PWD`` can point such a provider at the wrong checkout even though the
    OS-level process is confined to the worktree. When *cwd* is given, we set
    ``PWD`` to match it explicitly, so worktree confinement for those
    providers no longer depends on the daemon's ambient ``PWD`` (or on
    ``bash_wrap_spawn`` recomputing it as a side effect of routing through a
    bash parent — see ``_maybe_bash_wrap``). Callers that merge
    ``provider.env()`` on top of this result may still override ``PWD``
    deliberately; that ordering is preserved since we only set it here, not
    after.

    #2217: ``assignment_id``, when given, is written to
    ``COORD_ASSIGNMENT_ID``. The headless worker prompt (built in
    ``review.py`` and elsewhere) tells every worker that if this variable is
    set it should call ``coord report-result --assignment
    "$COORD_ASSIGNMENT_ID" ...`` directly as the *authoritative* verdict
    path, with the transcript-parsed ``END_REVIEW`` block as a fallback only.
    Before this, nothing in the headless ``claude -p`` dispatch lane (this
    function is the only place that lane's subprocess environment is built)
    ever set the variable, so that "primary" path was dead on arrival for
    every headless review — the fragile transcript parse was silently the
    *only* path, not a backup. Both spawn call sites below pass
    ``assignment_id=assignment.id`` so it's set for every worker type (review,
    smoke, work), matching what ``coord/commands/review.py`` already reads as
    its ``--assignment`` default.
    """
    env = dict(os.environ if base_env is None else base_env)
    pfx = sys.prefix if prefix is None else prefix
    base_pfx = sys.base_prefix if base_prefix is None else base_prefix

    # #2569: name-based strip of the fleet's pinned venv — unconditional,
    # independent of the prefix heuristic below. See _pinned_venv_bin_dirs.
    venv_bins = _pinned_venv_bin_dirs(env)
    if pfx and base_pfx and _safe_realpath(pfx) != _safe_realpath(base_pfx):
        venv_bins.add(_safe_realpath(os.path.join(pfx, "bin")))
    _strip_venv_bins_from_path(env, venv_bins)

    # #2569: second, independent layer — a worker that skips CLAUDE.md's
    # venv-creation step gets a hard `pip` refusal instead of a silent
    # install into whatever unstripped python/pip its PATH resolves to. A
    # worker that DOES create+activate its own `.venv` first satisfies this
    # normally (activation sets VIRTUAL_ENV in that shell).
    env["PIP_REQUIRE_VIRTUALENV"] = "true"

    env.pop("VIRTUAL_ENV", None)
    env.pop("PYTHONHOME", None)

    if cwd is not None:
        env["PWD"] = str(cwd)

    if assignment_id is not None:
        env["COORD_ASSIGNMENT_ID"] = assignment_id

    # #3672: raise claude -p's own *default* Bash-tool timeout (120s out of
    # the box) to match the 600s *ceiling* this harness already documents to
    # every worker — quadraui#1321's 5 longest waits were exactly 120s each,
    # on `cargo test --features ... --lib`, because the worker never passed
    # an explicit `timeout` and the CLI's built-in default killed/retried it
    # first. `setdefault` so an operator who has already set either in their
    # own shell env keeps their value; this only fills the gap for a fleet
    # that never set either.
    env.setdefault("BASH_DEFAULT_TIMEOUT_MS", WORKER_BASH_TIMEOUT_MS)
    env.setdefault("BASH_MAX_TIMEOUT_MS", WORKER_BASH_TIMEOUT_MS)

    # #3371 Part A: adopt this host's long-lived, SUBSCRIPTION-backed
    # `claude setup-token` credential when the operator has minted one.
    # This is the only place a headless worker's environment is built, so
    # it is the only place the credential has to be threaded through.
    #
    # NOT `ANTHROPIC_API_KEY` — `CLAUDE_CODE_OAUTH_TOKEN` is the OAuth
    # channel (`claude setup-token --help`: "long-lived authentication
    # token (requires Claude subscription)"), so billing and entitlements
    # stay on the Max subscription exactly as CLAUDE.md requires. An
    # API-key-shaped token is refused rather than injected; see
    # `coord.claude_setup_token` for the #2462 scar tissue in full.
    #
    # No-ops entirely on a host that has not opted in (no token file, no
    # inherited token), so an interactive `claude login` host keeps
    # authenticating exactly as it does today.
    inject_setup_token(env)

    return env


def worker_coord_reachable(base_env: dict[str, str] | None = None) -> tuple[bool, str]:
    """#2936: does ``coord`` resolve on a WORKER's PATH — not this agent
    process's own?

    Built on the exact env a real worker is spawned into
    (:func:`_worker_subprocess_env`, whose #402/#2569 strip removes the
    fleet's pinned ``~/.coord-venv/bin`` from PATH). A worker that cannot
    resolve ``coord`` can run its entire suite, PASS, and be structurally
    unable to record that verdict (``coord test <id> --passed``) — the
    missing verdict then reads as a TEST FAILURE and walks the
    ``models.escalation`` ladder, re-dispatching already-correct work on a
    more expensive model for a PATH gap, not a weak one (#2897 cost one
    instance of this an extra opus rerun on top of an already-passing
    sonnet leg).

    Before this, the gap was discovered only when a smoke worker's own
    final-turn transcript happened to mention it (as #2897's did) — this
    function exists so the agent can say so ITSELF, at startup, in
    ``journalctl --user -u coord-agent``, mirroring #1671's PATH diagnostics
    for capability probes.

    Returns ``(ok, message)`` rather than logging directly, so the check is
    testable with a synthetic *base_env* with no mocking of ``shutil.which``
    or the logging module required. ``base_env=None`` (the production
    default) resolves against this process's real ``os.environ``, exactly
    like :func:`_worker_subprocess_env` itself.
    """
    worker_path = _worker_subprocess_env(base_env).get("PATH", "")
    resolved = shutil.which("coord", path=worker_path)
    if resolved:
        return True, (
            f"coord agent: worker PATH check OK — 'coord' resolves at {resolved} "
            "(a smoke/test worker on this machine can record its verdict, #2936)"
        )
    return False, (
        "coord agent: WARNING 'coord' does NOT resolve on a WORKER's PATH — "
        f"searched: {worker_path!r}. A smoke/test worker on this machine can "
        "run its whole suite, PASS, and be structurally unable to record the "
        "verdict via `coord test <id> --passed`; the missing verdict then "
        "reads as a TEST FAILURE and escalates the model for an "
        "infrastructure gap, not a weak one (#2936). Fix: re-run "
        "install-agent.sh on this machine so ~/.local/bin/coord exists and "
        "symlinks to $HOME/.coord-venv/bin/coord (the blue/green symlink "
        "itself, never a resolved .blue/.green path)."
    )


def _slugify(text: str, max_len: int = 40) -> str:
    """Convert *text* to a URL/branch-safe slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len].rstrip("-")


def _sanitize_branch(branch: str) -> str:
    """Sanitize a git branch name for use as a filesystem / URL path component.

    Replaces any character that isn't alphanumeric, ``-``, ``_``, or ``.``
    with a dash.  This converts slashes (``feature/my-thing`` →
    ``feature-my-thing``) and any other URL-unsafe characters.  The result
    is safe to use as a single path segment (no embedded ``/``).
    """
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", branch).strip("-")


def _artifact_cache_cap_bytes(env: dict[str, str] | None = None) -> int | None:
    """Total cap across every ``~/.coord/artifacts`` stash dir, bytes, or
    ``None`` when disabled (#4484: ``ARTIFACT_CACHE_CAP_ENV`` <= 0)."""
    raw = (os.environ if env is None else env).get(ARTIFACT_CACHE_CAP_ENV)
    gb = DEFAULT_ARTIFACT_CACHE_CAP_GB
    if raw is not None:
        try:
            gb = float(raw)
        except (TypeError, ValueError):
            gb = DEFAULT_ARTIFACT_CACHE_CAP_GB
    if gb <= 0:
        return None
    return int(gb * 1024 * 1024 * 1024)


# #4484: a coord-generated work branch is always ``issue-<N>-<slug>`` (see
# `_assignment_branch_guess` below and `clean_worktrees`'s identical inline
# derivation) — matched at the start only, so a human-named branch or one
# this doesn't recognize simply yields no issue number rather than a wrong
# one.
_ISSUE_BRANCH_RE = re.compile(r"^issue-(\d+)-")


def _issue_number_from_branch(branch: str) -> int | None:
    """Best-effort issue number encoded in a coord-generated branch name
    (#4484). ``None`` for anything that doesn't match — a human-named
    branch, or a shape this agent didn't generate itself."""
    m = _ISSUE_BRANCH_RE.match(branch)
    return int(m.group(1)) if m else None


def _assignment_branch_guess(assignment: "AgentAssignment") -> str:
    """Best-effort branch name for *assignment*, even before ``_reap`` has
    recorded ``assignment.branch`` (#4484).

    Mirrors the inline derivation :meth:`AgentServer.clean_worktrees` already
    uses for its own ``pending_branches``/``terminal_branch`` computations —
    kept as a separate helper here (rather than factored into a shared call
    site) to avoid touching that already-reviewed code for this issue.
    """
    return assignment.branch or assignment.spec.target_branch or (
        f"issue-{assignment.spec.issue_number}-{_slugify(assignment.spec.issue_title)}"
    )


# Regex that matches git's "branch/path already used by worktree at '<path>'"
# error, which fires when the requested branch is already checked out in another
# worktree.  The captured group is the conflicting worktree's path.
_WT_COLLISION_RE = re.compile(r"already used by worktree at '([^']+)'")

# #3704: the *other* shape git raises for a branch-name collision — "fatal: a
# branch named '<branch>' already exists".  `git worktree add -b <branch> ...`
# raises this whenever the branch ref exists at all, whether or not it is
# currently checked out anywhere — unlike `_WT_COLLISION_RE` above, which only
# fires when something has it checked out.  A retried smoke-fix/test-fix
# dispatch picks the same deterministic branch name as its failed predecessor;
# if that predecessor's worktree was torn down without the branch itself being
# deleted (`git worktree remove` never deletes the branch), the retry hits
# this exact message and — before this fix — crashed instead of recovering.
# The captured group is the branch name, not a path.
_WT_BRANCH_EXISTS_RE = re.compile(r"a branch named '([^']+)' already exists")

# Build-intermediate file suffixes that are never useful stash artifacts.
# Cargo produces dozens of *.rcgu.o incremental-codegen objects per build
# (e.g. `tui_selection-<hash>.<unit>.rcgu.o`) — Path.suffix on these returns
# ".o", which is caught by the ".o" entry.  ".rcgu" catches any bare codegen
# unit files.  All of these would inflate the stash with hundreds of MB of
# throwaway data.  ".d" was already skipped by the original loop; it is
# included here so the full skip-set lives in one place.
_STASH_SKIP_SUFFIXES: frozenset[str] = frozenset(
    {".d", ".o", ".rlib", ".rmeta", ".rcgu"}
)

# Matches Cargo's hash-stamped duplicate binaries: `<name>-<16 lowercase hex>`.
# Cargo emits both the canonical `tui_app` AND `tui_app-abcdef0123456789`
# (build-id stamped).  A glob like `tui_*` matches both, so every binary would
# be stashed twice.  When the canonical sibling is present we skip the
# hash-suffixed copy; when ONLY the hash-suffixed form exists we keep it.
_BUILD_HASH_SUFFIX_RE = re.compile(r"^(.+)-[0-9a-f]{16}$")

# Warn (but do not block) when a single branch's stash exceeds this size —
# a signal that artifact_paths is too broad for the repo (#940: 72
# unstripped debug example binaries at ~103MB each ballooned a single
# quadraui stash to 7.2GB, even though the #436 junk filter was working
# correctly — the glob itself was just too wide).
_STASH_WARN_BYTES = 1 * 1024**3  # 1 GB


def _strip_debug_symbols(path: Path) -> bool:
    """Best-effort strip of debug symbols from a stashed binary (#940).

    Runs ``strip -S`` (strip the debug-symbol table only) on *path* in
    place. ``-S`` is supported by both GNU binutils and macOS/LLVM strip
    — a bare ``strip`` with no flags behaves differently across those two,
    so ``-S`` is the portable choice. A Rust debug binary commonly shrinks
    5-10x with no functional change: only DWARF debug info is removed, not
    the binary's code or its dynamic symbol table, so a stripped example
    still runs identically for smoke testing.

    Silently no-ops if the ``strip`` binary isn't on ``PATH``, or if the
    file isn't something ``strip`` understands (a script, a non-binary
    asset an artifact_paths glob happened to match, an already-stripped
    binary) — a failed strip just leaves the original copy intact rather
    than losing the artifact.

    Returns True if strip ran and exited successfully, False otherwise
    (caller does not need to branch on this today, but it keeps the
    function testable in isolation).
    """
    strip_bin = shutil.which("strip")
    if strip_bin is None:
        return False
    try:
        result = subprocess.run(
            [strip_bin, "-S", str(path)],
            capture_output=True,
            timeout=30,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def narrow_artifact_paths(
    artifact_paths: list[str],
    smoke_tests: list[str] | None,
    worktree: Path | None = None,
) -> list[str]:
    """Narrow glob-containing *artifact_paths* to the examples named in *smoke_tests*.

    For each glob-containing entry in *artifact_paths* (e.g.
    ``target/debug/examples/tui_*``), extracts candidate binary names from the
    *smoke_tests* bullets that match the filename glob and replaces the glob
    with those specific paths (e.g. ``target/debug/examples/tui_submenu``).
    Globs with no matching candidate are left unchanged.

    Falls back to the original list (unchanged) when:

    * *smoke_tests* is ``None`` or empty — no smoke tests emitted or change
      is internal (``SMOKE_TESTS: (none — change is internal)``).
    * No candidate name extracted from *smoke_tests* matches any glob in the
      list — nothing is named, so narrowing would be wrong.

    When *worktree* is provided, each text-matched candidate path is verified
    to exist on disk inside *worktree* before narrowing is accepted.  If none
    of the matched names are present on disk for a given glob, the original
    broad glob is kept unchanged for that entry — this prevents the stash from
    being pinned to non-existent paths when the SMOKE_TESTS block names
    binaries that the build hasn't produced yet (or under a different name).
    When *worktree* is ``None``, the text-only matching behaviour is preserved
    for backward compatibility (interactive/remote backstop callers that do
    not have access to the worktree path).

    Token extraction: every word-boundary-delimited token starting with a
    letter (``[a-zA-Z][a-zA-Z0-9_-]*[a-zA-Z0-9]``) is a candidate.  Only
    tokens that *match* a filename glob (via :func:`fnmatch.fnmatch`) are
    used, so common prose words like "run", "it", "see" are silently
    discarded when they don't fit the glob pattern.

    #982: called centrally from :meth:`AgentServer._stash_artifacts` for
    every headless ``coord assign`` Work dispatch — the dominant case, since
    the worker's own ``SMOKE_TESTS:`` block is only available in its log
    *after* the session ends, right when ``_stash_artifacts`` runs.  Also
    called at four interactive-dispatch backstop sites in
    :mod:`coord.commands.dispatch_workers` (``--fix-of`` and ``--rework-of``,
    local + remote), which narrow using the *original* work assignment's
    already-captured ``smoke_tests``.  A fresh ``--interactive`` work
    session has no such backstop — no smoke tests exist before that session
    runs, and its output isn't captured to a log this code can parse — so
    it always stashes the full glob and relies on this function's
    centralized call for any later narrowing.  Either way the effect is the
    same: the stash captures 1-2 relevant example binaries instead of every
    file matching a broad glob (e.g. ``tui_*`` matching ~72 Cargo debug
    examples).

    #1248: the *worktree* parameter guards against pinning the stash to paths
    that exist only in SMOKE_TESTS prose but not yet on disk, which caused
    ``stash_artifacts_for_branch`` to copy 0 files silently.
    """
    if not smoke_tests or not artifact_paths:
        return list(artifact_paths)

    # Short-circuit when no entry in the list is a glob.
    if not any("*" in p or "?" in p or "[" in p for p in artifact_paths):
        return list(artifact_paths)

    # Extract candidate binary names from smoke-test bullets.  We pull every
    # contiguous word-token (letters, digits, underscores, hyphens) that
    # starts and ends with a letter-or-digit.  These are then matched against
    # the filename part of each glob using fnmatch, so only tokens that *fit*
    # the pattern contribute ("tui_submenu" matches "tui_*"; "run", "it",
    # "see", "above" do not).
    _token_re = re.compile(r"\b([a-zA-Z][a-zA-Z0-9_-]*[a-zA-Z0-9])\b")
    candidate_names: set[str] = set()
    for bullet in smoke_tests:
        for m in _token_re.finditer(bullet):
            candidate_names.add(m.group(1))

    if not candidate_names:
        return list(artifact_paths)

    narrowed: list[str] = []
    any_narrowed = False

    for path_glob in artifact_paths:
        if "*" not in path_glob and "?" not in path_glob and "[" not in path_glob:
            # Literal path — keep unchanged regardless of smoke tests.
            narrowed.append(path_glob)
            continue

        # Separate the directory prefix from the filename glob.
        slash = path_glob.rfind("/")
        if slash >= 0:
            dir_part = path_glob[:slash]
            name_glob = path_glob[slash + 1 :]
        else:
            dir_part = ""
            name_glob = path_glob

        matches = sorted(
            name for name in candidate_names if fnmatch.fnmatch(name, name_glob)
        )

        if matches:
            if worktree is not None:
                # #1248: disk-verify each text-matched name.  Only accept the
                # narrowed set when at least one file actually exists on disk;
                # if none do, fall back to the broad glob so the stash doesn't
                # end up empty because of a SMOKE_TESTS name that hasn't been
                # built yet (wrong spelling, renamed binary, etc.).
                on_disk = [
                    name
                    for name in matches
                    if (worktree / (f"{dir_part}/{name}" if dir_part else name)).exists()
                ]
                if on_disk:
                    any_narrowed = True
                    for m in on_disk:
                        narrowed.append(f"{dir_part}/{m}" if dir_part else m)
                else:
                    # No text-matched name exists on disk → keep original glob.
                    narrowed.append(path_glob)
            else:
                # No worktree provided — text-only matching (backward compat).
                any_narrowed = True
                for m in matches:
                    narrowed.append(f"{dir_part}/{m}" if dir_part else m)
        else:
            # No candidate matched this glob — leave it unchanged so the
            # fallback stashes all files for unscoped patterns.
            narrowed.append(path_glob)

    return narrowed if any_narrowed else list(artifact_paths)


def cargo_relative_pattern(pattern: str) -> str | None:
    """Rewrite an ``artifact_paths`` glob so it resolves inside the shared
    cargo target dir (#1402).

    ``artifact_paths`` are worktree-relative and, for Rust repos, point through
    cargo's default in-tree target dir — e.g.
    ``tui/target/debug/coord-tui``.  Once a worker builds with
    ``CARGO_TARGET_DIR=~/.coord/cargo-target/<repo>``, that binary lands at
    ``<cache>/debug/coord-tui`` and the in-worktree glob matches nothing —
    which is exactly the silent stash-miss that downgraded good work in #1357.

    Returns the portion of *pattern* after its last ``target`` path component
    (``"debug/coord-tui"`` for the example above), or ``None`` when the
    pattern has no ``target`` component (nothing to rewrite) or nothing
    follows it.
    """
    parts = Path(pattern).parts
    if ".." in parts:
        return None
    try:
        idx = len(parts) - 1 - parts[::-1].index("target")
    except ValueError:
        return None
    rest = parts[idx + 1 :]
    if not rest:
        return None
    return str(Path(*rest))


def stash_artifacts_for_branch(
    worktree_path: Path,
    branch: str,
    repo_name: str,
    patterns: list[str],
    state_dir: Path,
    assignment_id: str | None = None,
    log_path: str | None = None,
    unmatched_out: "list[str] | None" = None,
    leg_suffix: str | None = None,
) -> int:
    """Copy build artifacts from *worktree_path* into the persistent stash.

    Standalone helper shared by :meth:`AgentServer._stash_artifacts` (worker
    path) and :func:`coord.interactive.finalize_interactive_exit` (interactive
    path, #562).  Both call this function so the same filter/copy/GC logic
    applies regardless of how the session was launched.

    Files matching *patterns* (glob strings relative to *worktree_path*) are
    copied to ``<state_dir>/artifacts/<repo_name>/<sanitized_branch>/``.
    Build-intermediate suffixes (.d, .o, .rlib, .rmeta, .rcgu) and files
    smaller than 100 bytes are skipped.  Cargo hash-stamped duplicates
    (``<name>-<16 hex>``) are de-duplicated when the canonical sibling also
    matches.  Each copy is passed through :func:`_strip_debug_symbols`
    (#940) to shrink debug binaries before they hit the stash.

    #982: any file already present in the stash directory that does *not*
    match this run's *patterns* is removed (dotfile markers excepted) — a
    re-stash with a narrower pattern set (e.g. after
    :func:`narrow_artifact_paths` scopes down to the example(s) actually
    under test) shrinks an existing stash instead of only ever growing it.

    A ``.assignment_id`` marker is written when *assignment_id* is provided so
    the manifest endpoint can surface which build produced the stash.  When
    the stash directory's total size exceeds ``_STASH_WARN_BYTES`` after
    this run, a warning line is appended to *log_path* (#940) — a signal
    that ``artifact_paths`` for this repo is too broad.

    #1323: when *unmatched_out* is a list, each pattern that resolved to zero
    files on disk is appended to it.  The caller can use this to surface
    per-glob misses even when the overall copy count is positive (i.e. some
    patterns matched but at least one didn't).  When not provided the
    per-pattern tracking is skipped.

    *leg_suffix* (#3912) is forwarded to
    :func:`coord.cargo_cache.target_dir_for_repo` for the worktree-glob-miss
    cargo-cache fallback below — pass the SAME value the build itself used
    (:func:`_fanout_leg_cargo_suffix`) so a #3182 fan-out leg's artifacts are
    looked for where they were actually built
    (``<cache>/<repo>/fanout-leg/<tag>/debug/...``), not the bare per-repo
    cache an ordinary single-leg assignment uses. ``None`` (the default,
    and every pre-#3912 caller) is unaffected.

    Returns the number of files copied (0 for a no-op).
    """
    if not patterns:
        return 0
    sanitized = _sanitize_branch(branch)
    stash_dir = state_dir / "artifacts" / repo_name / sanitized

    # #1295: do NOT create the stash directory before we know there's
    # something to put in it.  The previous unconditional
    # ``mkdir(parents=True, exist_ok=True)`` up top left an empty stash
    # dir on disk whenever the worktree was missing (or a re-stash of a
    # cleaned-up branch was attempted) — which then fooled
    # ``stash_dir.exists()``-style checks into thinking a stash existed
    # even though ``_stash_has_content`` would report False, and it
    # counted against ``artifact_bytes`` inode overhead for nothing.
    # Bail out before we create anything if the source worktree is gone.
    if not worktree_path.exists():
        return 0

    copied = 0
    # #1402: when the worker built against the shared per-repo cargo cache,
    # ``<worktree>/**/target/`` no longer exists — fall back to the cache for
    # any pattern that misses in the worktree, so a Rust repo's
    # ``artifact_paths`` keeps resolving (and #1357's silent stash-miss does
    # not come back through the front door).
    _cargo_dir = cargo_cache.target_dir_for_repo(repo_name, state_dir, leg_suffix)
    if _cargo_dir is not None and not _cargo_dir.is_dir():
        _cargo_dir = None

    # #1323: collect per-pattern misses (patterns whose glob returned 0 files)
    # so we can report them individually even when other patterns matched.
    _unmatched_patterns: list[str] = []
    # Collect every candidate path up-front so we can identify which canonical
    # names are present before deciding whether to skip hash-suffixed duplicates.
    candidates: list[Path] = []
    for pattern in patterns:
        # Reject patterns containing ".." — Path.glob("../foo") succeeds in
        # Python 3.12+ and can escape the worktree.  artifact_paths comes from
        # trusted config, but an explicit check is cheap insurance.
        if ".." in Path(pattern).parts:
            _unmatched_patterns.append(pattern)
            continue
        try:
            matches = list(worktree_path.glob(pattern))
        except (ValueError, OSError):
            _unmatched_patterns.append(pattern)
            continue
        file_matches = [src for src in matches if src.is_file()]
        if not file_matches and _cargo_dir is not None:
            cargo_pattern = cargo_relative_pattern(pattern)
            if cargo_pattern:
                try:
                    file_matches = [
                        src for src in _cargo_dir.glob(cargo_pattern) if src.is_file()
                    ]
                except (ValueError, OSError):
                    file_matches = []
        if not file_matches:
            _unmatched_patterns.append(pattern)
        candidates.extend(file_matches)

    # Build the set of canonical file names: files whose stem does NOT look
    # like `<name>-<16 hex>`.  Used below to skip hash-stamped duplicates.
    canonical_names: set[str] = {
        src.name
        for src in candidates
        if _BUILD_HASH_SUFFIX_RE.match(src.stem) is None
    }

    # Names this run intends to keep in the stash — used below (#982) to
    # prune anything left over from a prior, broader stash of this branch.
    kept_names: set[str] = set()

    # #1295: create the stash directory lazily.  If nothing matches the
    # globs (0 candidates, or every candidate skipped by the intermediate/
    # tiny-file filters below), we never touch the filesystem — no empty
    # stash dir left behind for ``_stash_has_content`` to report as
    # "present but empty" and no phantom entry under
    # ``state_dir/artifacts/<repo>/<branch>/``.
    stash_dir_created = stash_dir.exists()

    for src in candidates:
        # Skip build-intermediate files (.d, .o, .rlib, .rmeta, .rcgu).
        if src.suffix in _STASH_SKIP_SUFFIXES:
            continue
        try:
            st = src.stat()
        except OSError:
            continue
        # Skip tiny files (< 100 bytes — not a real binary).
        if st.st_size < 100:
            continue
        # De-duplicate hash-suffixed binaries: Cargo emits both `tui_app` and
        # `tui_app-abcdef0123456789`.  Skip the hash-stamped copy when the
        # canonical sibling is also present in the match set.  If ONLY the
        # hash-suffixed form exists (no canonical sibling), keep it — never
        # drop the only copy of a binary.
        m = _BUILD_HASH_SUFFIX_RE.match(src.stem)
        if m is not None:
            canonical_name = m.group(1) + src.suffix
            if canonical_name in canonical_names:
                continue
        kept_names.add(src.name)
        if not stash_dir_created:
            try:
                stash_dir.mkdir(parents=True, exist_ok=True)
                stash_dir_created = True
            except OSError:
                continue
        dst = stash_dir / src.name
        try:
            shutil.copy2(src, dst)
            copied += 1
        except (OSError, shutil.Error):
            continue
        _strip_debug_symbols(dst)

    # #982: prune stash files that no longer match the current pattern set.
    # A narrowed re-stash (e.g. a fix-of/rework-of session that only names
    # 1-2 examples in its smoke tests) is otherwise purely additive — it
    # copies the named files on top of whatever an earlier, broader stash
    # (e.g. the first headless Work dispatch, before narrowing) already
    # left behind, so the stash never actually shrinks.  Anything already
    # in the stash directory that isn't among this run's kept names is
    # stale for the *current* pattern set and gets removed.  Marker files
    # (dotfiles, e.g. ``.assignment_id``) are left alone.
    if stash_dir_created:
        try:
            for existing in stash_dir.iterdir():
                if existing.name.startswith("."):
                    continue
                if not existing.is_file():
                    continue
                if existing.name not in kept_names:
                    try:
                        existing.unlink()
                    except OSError:
                        pass
        except OSError:
            pass

        # Touch the stash directory so its mtime reflects this stash run.
        # mkdir(exist_ok=True) is a no-op when the directory already exists,
        # so a re-stash would leave the original Day-1 mtime — causing
        # _gc_artifacts to evict the refreshed stash prematurely.
        try:
            stash_dir.touch()
        except OSError:
            pass

    # Write the assignment_id marker so the manifest endpoint can surface
    # which build produced this stash without iterating all assignments.
    # #1248: skip the marker when nothing was copied — an empty stash must
    # not be recorded as a valid build artifact set.
    if assignment_id is not None and copied > 0:
        try:
            (stash_dir / ".assignment_id").write_text(assignment_id, encoding="utf-8")
        except OSError:
            pass

    # #1295: if the pruning above left the directory with no real content
    # (only dotfiles at most), remove it so ``_stash_has_content`` /
    # manifest checks see a clean absence rather than "present but empty".
    # A prior stash for this branch may have existed and just been fully
    # pruned by this narrower run — dropping the empty shell makes the
    # sweep idempotent.
    if stash_dir_created and copied == 0:
        try:
            leftover = [
                p for p in stash_dir.iterdir()
                if p.is_file() and not p.name.startswith(".")
            ]
        except OSError:
            leftover = []
        if not leftover:
            # rmtree tolerates dotfile-only content; safe even if a stale
            # ``.assignment_id`` marker was left over from a prior run.
            try:
                shutil.rmtree(stash_dir, ignore_errors=True)
            except OSError:
                pass

    # #1323: populate the caller-supplied list with patterns that matched
    # 0 files.  When all patterns missed (copied == 0) the existing warning
    # below is sufficient; when SOME matched but at least one didn't, the
    # caller can surface the specific unmatched glob(s) separately.
    if unmatched_out is not None:
        unmatched_out.extend(_unmatched_patterns)

    # #1295: a 0-copy stash is loud regardless of whether a per-assignment
    # log_path is available.  Previously the warning only reached the
    # assignment log — an hourly sweep that stashed nothing and then
    # removed the worktree left no trace anywhere the operator could see.
    # Now we also emit through Python logging so the daemon/agent log
    # captures it, which is the surface a human actually consults when
    # diagnosing "the worktree is gone and there are no artifacts".
    if copied == 0:
        _log.warning(
            "stash: 0 files matched %r in %s (repo=%s branch=%s aid=%s) — "
            "check artifact_paths config and that the build actually "
            "produced the expected outputs",
            patterns,
            worktree_path,
            repo_name,
            branch,
            assignment_id,
        )
    elif _unmatched_patterns:
        # #1323: partial miss — some globs matched but at least one didn't.
        # Log at WARNING so it's visible in the daemon log even without a
        # log_path.
        _log.warning(
            "stash: %d glob(s) matched 0 files in %s (repo=%s branch=%s "
            "aid=%s): %r — check artifact_paths config and that the build "
            "produced all expected outputs",
            len(_unmatched_patterns),
            worktree_path,
            repo_name,
            branch,
            assignment_id,
            _unmatched_patterns,
        )

    if log_path:
        _append_log_line(
            log_path,
            f"# stash: {copied} artifact(s) → {stash_dir}\n",
        )
        # #1248: a 0-copy stash is suspicious — the patterns resolved to
        # nothing.  Emit a loud WARNING so it's visible in the assignment log
        # (mirror the oversized-stash WARNING that already lives below).
        if copied == 0:
            _append_log_line(
                log_path,
                f"# stash WARNING: 0 files matched {patterns!r} in "
                f"{worktree_path} — check artifact_paths config and that "
                "the build actually produced the expected outputs.\n",
            )
        elif _unmatched_patterns:
            # #1323: partial miss — name the specific unmatched glob(s) so
            # the operator can diagnose without guessing which pattern failed.
            _missed_str = ", ".join(repr(p) for p in _unmatched_patterns)
            _append_log_line(
                log_path,
                f"# stash WARNING: {len(_unmatched_patterns)} glob(s) "
                f"matched 0 files in {worktree_path}: {_missed_str} — "
                "check artifact_paths config and that the build produced "
                "all expected outputs.\n",
            )
        try:
            total_bytes = sum(
                f.stat().st_size
                for f in stash_dir.iterdir()
                if f.is_file() and not f.name.startswith(".")
            )
        except OSError:
            total_bytes = 0
        if total_bytes > _STASH_WARN_BYTES:
            _append_log_line(
                log_path,
                f"# stash WARNING: {stash_dir} is "
                f"{total_bytes / (1024**3):.1f} GB "
                f"(> {_STASH_WARN_BYTES / (1024**3):.0f} GB) — "
                f"consider narrowing artifact_paths for {repo_name!r} to "
                "the example(s) actually under test, or pull selectively "
                "with `coord pull-artifact --only <glob>` (#940).\n",
            )

    return copied


def _run_pre_stash_build(
    build_command: str,
    worktree: Path,
    log_path: str | None,
) -> bool:
    """Run *build_command* in *worktree* before artifact stash (#1323, fix #3).

    Ensures the configured ``build_command`` from ``coordinator.yml`` is
    executed so that build artifacts exist in the worktree regardless of which
    feature flags the worker itself used during development.

    The command is run via ``/bin/sh -c`` in *worktree* with a
    ``PRE_STASH_BUILD_TIMEOUT_SECONDS`` (10-minute) timeout.  stdout and
    stderr are captured and appended to *log_path* (if set) so the operator
    can diagnose build failures.  Returns ``True`` on exit code 0, ``False``
    on any failure.  Never raises — this is best-effort pre-stash
    housekeeping.
    """
    try:
        result = subprocess.run(
            ["/bin/sh", "-c", build_command],
            cwd=str(worktree),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PRE_STASH_BUILD_TIMEOUT_SECONDS,
        )
        ok = result.returncode == 0
        if log_path:
            output = (result.stdout + result.stderr).strip()
            _append_log_line(
                log_path,
                f"# pre-stash build: {build_command!r} "
                f"(exit={result.returncode})"
                + (f"\n{output}" if output else "")
                + "\n",
            )
        if not ok:
            _log.warning(
                "pre-stash build command %r exited %d in %s",
                build_command,
                result.returncode,
                worktree,
            )
        return ok
    except Exception as exc:  # noqa: BLE001
        if log_path:
            _append_log_line(
                log_path,
                f"# pre-stash build: {build_command!r} FAILED ({exc})\n",
            )
        _log.warning(
            "pre-stash build command %r failed in %s: %s",
            build_command,
            worktree,
            exc,
        )
        return False


def _parse_worktree_porcelain(output: str) -> list[dict[str, str]]:
    """Parse ``git worktree list --porcelain`` output into a list of dicts.

    Each dict may have keys: ``worktree`` (absolute path), ``HEAD`` (SHA),
    ``branch`` (short name with ``refs/heads/`` prefix stripped), and
    ``bare`` (literal string ``"true"`` when the entry is a bare worktree).
    Missing fields (e.g. ``branch`` in detached-HEAD state) are simply absent.
    """
    worktrees: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in output.splitlines():
        if not line.strip():
            if current:
                worktrees.append(current)
                current = {}
        elif line.startswith("worktree "):
            current["worktree"] = line[len("worktree "):]
        elif line.startswith("HEAD "):
            current["HEAD"] = line[len("HEAD "):]
        elif line.startswith("branch "):
            raw = line[len("branch "):]
            current["branch"] = (
                raw[len("refs/heads/"):] if raw.startswith("refs/heads/") else raw
            )
        elif line.strip() == "bare":
            current["bare"] = "true"
    if current:
        worktrees.append(current)
    return worktrees


def _worktree_path_for_branch(repo_path: Path, branch_name: str) -> str | None:
    """Path of the worktree currently holding *branch_name*, or ``None`` (#3704).

    Git's "a branch named '<branch>' already exists" error (matched by
    :data:`_WT_BRANCH_EXISTS_RE`) names the *branch*, not a worktree path —
    unlike :data:`_WT_COLLISION_RE`'s "already used by worktree at '<path>'",
    which hands :func:`_git_worktree_add` the path directly. This resolves the
    same thing by scanning ``git worktree list --porcelain`` for an entry
    whose branch matches. ``None`` means the branch ref exists but nothing has
    it checked out anywhere — the common case for a retried dispatch whose
    prior attempt's worktree was already cleaned up without the branch itself
    being deleted.
    """
    try:
        output = _git(repo_path, "worktree", "list", "--porcelain")
    except _GitError:
        return None
    for wt in _parse_worktree_porcelain(output):
        if wt.get("branch", "") == branch_name:
            return wt.get("worktree")
    return None


def _is_same_path(candidate: str, resolved_target: Path) -> bool:
    """True when *candidate* points at the same directory as *resolved_target*.

    #1659: used to keep :func:`_free_branch_in_worktrees` from ever treating
    the base checkout as a removable worktree.  Both sides are resolved so a
    symlinked path (``~/.coord/worktrees/<repo> -> ~/src/<repo>`` is an
    established convention on this fleet) compares equal to its target rather
    than sliding past a string comparison.  Resolution failures fall back to a
    plain comparison and are never fatal — a wrong answer here costs a
    checkout, so the only acceptable failure mode is "skip it anyway".
    """
    if not candidate:
        return False
    try:
        return Path(candidate).resolve() == resolved_target
    except OSError:
        return candidate == str(resolved_target)


# ── #1693: the single chokepoint for deleting a worktree directory ──────────
#
# #1659 removed the `shutil.rmtree` fallback from `_free_branch_in_worktrees`
# and added a base-checkout identity check — but the *sibling* deleter 60
# lines below (`_git_worktree_add`'s collision retry) kept both, and it was
# the one that recursively deleted `~/src/claude-coordinator` on dellserver on
# 2026-08-02.  Four call sites had grown the same "`git worktree remove`
# refused → rmtree it anyway" idiom independently; fixing one and missing the
# others is exactly how #1659 became #1693.
#
# So: `_safe_remove_worktree` is now the ONLY place in coord that may call
# `shutil.rmtree` on a worktree path.  `tests/test_worktree_rmtree_chokepoint.py`
# enforces that at the source level so a fifth site cannot quietly appear.
#
# The invariants it enforces, in order:
#   1. Never the main worktree.  `repo_path` and the candidate are both
#      `resolve()`d before comparison, because `~/src/<repo>` can itself be a
#      symlink (dellserver has `~/src/quadraui.broken-backup-… ->
#      ~/.coord/worktrees/<id>`), and `git worktree list --porcelain` always
#      reports the main worktree first.
#   2. A path git does not report as a *linked* worktree is only removable
#      when it lives strictly inside an explicit *sandbox_root* (always
#      `<state_dir>/worktrees/`).  Resolving both sides means a
#      `worktrees/<id> -> ~/src/<repo>` symlink resolves outside the sandbox
#      and is refused rather than followed.
#   3. `git worktree remove --force` is always tried first; `shutil.rmtree`
#      only runs after git declines, and only for a path that already cleared
#      (1) and (2).

_WT_KIND_MAIN = "main"
_WT_KIND_LINKED = "linked"
_WT_KIND_UNREGISTERED = "unregistered"


def _resolve_path(candidate: str | Path) -> Path:
    """``Path(candidate).resolve()``, degrading to an unresolved Path on error.

    Resolution failures must never be fatal here — every caller is about to
    make a *safety* decision, and the only acceptable failure mode is "compare
    the literal path", never "raise out of a cleanup routine".
    """
    try:
        return Path(candidate).resolve()
    except OSError:
        return Path(candidate)


def _classify_worktree(repo_path: Path | None, target: str | Path) -> str:
    """Return ``"main"``/``"linked"``/``"unregistered"`` for *target*.

    ``"main"`` means *target* is the base checkout — the thing #1693 deleted.
    It is decided by a direct ``repo_path`` comparison FIRST (so it holds even
    when git is unavailable) and then by position in ``git worktree list
    --porcelain``, which documents the main worktree as entry 0.

    With *repo_path* ``None`` there is no repository to interrogate, so every
    path is ``"unregistered"`` and the caller's sandbox check is the only gate.
    """
    resolved = _resolve_path(target)
    if repo_path is None:
        return _WT_KIND_UNREGISTERED
    if resolved == _resolve_path(repo_path):
        return _WT_KIND_MAIN
    try:
        output = _git(repo_path, "worktree", "list", "--porcelain")
    except (_GitError, OSError, subprocess.SubprocessError):
        # Can't ask git.  Fall back to "unregistered" — the strictest answer
        # short of "main", which the comparison above has already ruled out.
        return _WT_KIND_UNREGISTERED
    for index, wt in enumerate(_parse_worktree_porcelain(output)):
        wt_path = wt.get("worktree", "")
        if not wt_path or _resolve_path(wt_path) != resolved:
            continue
        return _WT_KIND_MAIN if index == 0 else _WT_KIND_LINKED
    return _WT_KIND_UNREGISTERED


def _is_strictly_inside(candidate: str | Path, root: str | Path) -> bool:
    """True when *candidate* resolves to a proper descendant of *root*.

    Both sides are resolved, so a symlink pointing out of the sandbox (the
    `worktrees/<id> -> ~/src/<repo>` shape) lands outside and returns False.
    ``candidate == root`` is False on purpose: the sweep root itself is never
    a removable worktree.
    """
    resolved_root = _resolve_path(root)
    resolved = _resolve_path(candidate)
    return resolved != resolved_root and resolved_root in resolved.parents


def _safe_remove_worktree(
    repo_path: Path | None,
    worktree_path: str | Path,
    *,
    log_path: str | None = None,
    sandbox_root: str | Path | None = None,
    prune: bool = True,
) -> bool:
    """Remove a git worktree directory, refusing anything that isn't one (#1693).

    This is the only function in coord permitted to ``shutil.rmtree`` a
    worktree path; see the block comment above for the invariants and why they
    exist.

    Args:
        repo_path: The base checkout the worktree belongs to, or ``None`` when
            the caller could not resolve one (a sweep over orphaned
            directories).  ``None`` disables the git-level checks and makes
            *sandbox_root* mandatory.
        worktree_path: The directory to remove.
        log_path: Optional assignment log to append refusal/removal notes to.
        sandbox_root: Directory that a git-*unregistered* path must live
            strictly inside to be removable — always ``<state_dir>/worktrees``
            in practice.  ``None`` means unregistered paths are refused
            outright.
        prune: Run ``git worktree prune`` afterwards (needs *repo_path*).

    Returns:
        ``True`` when the directory is gone (including "was already absent"),
        ``False`` when removal was refused or failed.  Never raises.

    Note:
        This function deliberately does NOT implement the #1394 uncommitted-work
        gate — that lives in :meth:`AgentServer._rescue_uncommitted_work` and
        still runs at its existing call site, *before* the destructive step.
        Duplicating it here would need an ``AgentAssignment`` the sweep paths
        do not have.
    """
    target = Path(worktree_path)

    def _log(msg: str) -> None:
        if log_path:
            _append_log_line(log_path, msg if msg.endswith("\n") else msg + "\n")

    kind = _classify_worktree(repo_path, target)
    if kind == _WT_KIND_MAIN:
        _log(
            f"# worktree-remove: REFUSING {str(target)!r} — it is the base "
            f"checkout (main worktree), not a linked worktree (#1693). "
            f"Nothing was deleted."
        )
        return False
    if kind == _WT_KIND_UNREGISTERED and (
        sandbox_root is None or not _is_strictly_inside(target, sandbox_root)
    ):
        _log(
            f"# worktree-remove: REFUSING {str(target)!r} — git does not "
            f"report it as a linked worktree and it is not inside "
            f"{str(sandbox_root)!r} (#1693). Nothing was deleted."
        )
        return False

    try:
        exists = target.exists()
    except OSError:  # pragma: no cover - defensive
        exists = True

    removed = True
    if exists:
        removed = False
        if repo_path is not None:
            try:
                _git(repo_path, "worktree", "remove", str(target), "--force")
                removed = True
            except (_GitError, OSError, subprocess.SubprocessError):
                removed = False
        if not removed:
            # #1693: the one sanctioned recursive delete.  The path has already
            # been proven to be either a linked worktree or a sandboxed orphan.
            try:
                shutil.rmtree(target, ignore_errors=True)
            except OSError:  # pragma: no cover - ignore_errors makes this rare
                pass
            try:
                removed = not target.exists()
            except OSError:  # pragma: no cover - defensive
                removed = False
            if not removed:
                _log(
                    f"# worktree-remove: {str(target)!r} could not be removed "
                    f"by git or by rmtree — leaving it on disk."
                )
    elif kind == _WT_KIND_LINKED and repo_path is not None:
        # #4334: the directory is already gone, but git's own admin registry
        # can still carry a LOCKED entry for it — a leg that died (crashed,
        # was killed) before it ever got to unlock its own worktree, e.g. the
        # `initializing` lock a fresh `_setup_worktree` holds while cloning.
        # A plain `git worktree remove --force` refuses a locked entry
        # outright ("cannot remove a locked working tree"), and the plain
        # `git worktree prune` below skips locked entries BY DESIGN — git
        # protecting a genuinely in-progress worktree from a concurrent
        # prune. Without clearing it here, the stale entry survives both,
        # so the next `git worktree add` for this exact path collides
        # identically forever, until a human unlocks and removes it by
        # hand. Nothing is at risk doing so automatically: the directory
        # is already gone, so there is no work left to lose — `-f -f`
        # (force twice) is git's own documented override for exactly this
        # ("use 'remove -f -f' to override or unlock first").
        try:
            _git(repo_path, "worktree", "remove", str(target), "--force", "--force")
            _log(
                f"# worktree-remove: {str(target)!r} was registered as a "
                f"LOCKED worktree whose directory no longer existed (#4334) "
                f"— cleared the stale lock with git's own `-f -f` override. "
                f"Nothing was deleted (the directory was already gone)."
            )
        except (_GitError, OSError, subprocess.SubprocessError):
            pass  # not actually locked (or some other refusal) — the
            # trailing `prune` below is still attempted as a fallback.

    if prune and repo_path is not None:
        try:
            _git(repo_path, "worktree", "prune")
        except (_GitError, OSError, subprocess.SubprocessError):
            pass
    return removed


def _worktree_assignment_is_live(
    assignment_id: str,
    assignments: "dict[str, AgentAssignment] | None",
    protect_set: "set[str] | None" = None,
    *,
    process_alive: "Callable[[str], bool] | None" = None,
) -> bool:
    """True when *assignment_id*'s worktree is still genuinely in use (#3670).

    The single "is this worktree still live" answer shared by
    :meth:`AgentServer.clean_worktrees` and :func:`_free_branch_in_worktrees`
    — the same three signals, asked the same way, so the two callers can
    never disagree about what "live" means (#3670 review: ``clean_worktrees``
    used to inline its own copy of the first two checks rather than call
    this helper, which is exactly the "two independent implementations of
    the same question" split-brain #2085 warns about — it now calls through
    here too):

    - the in-memory :class:`AgentAssignment` status (``RUNNING``/``PENDING``,
      keyed by *assignments* — a ``dict(self._assignments)`` snapshot) —
      checked first, since it is a plain dict lookup.
    - *protect_set* (#1295): an optional coordinator-supplied snapshot of
      every board-non-terminal assignment id, for a caller (``clean_worktrees``)
      that has one — the agent may have restarted and lost its in-memory
      ``_assignments`` record for a worker whose interactive session is
      still up, so the board's own view is a second, independent signal.
      ``None`` (the default — every caller without a board snapshot, e.g.
      :func:`_free_branch_in_worktrees`'s interactive-launcher call site)
      simply skips this check rather than treating it as "not protected".
    - the ``coord-<assignment_id>`` tmux session liveness probe
      (:meth:`AgentServer._tmux_session_alive`), since an interactive pane
      can outlive its assignment record — checked last, since it is the one
      signal that shells out.

    Before this existed, :func:`_free_branch_in_worktrees` force-removed ANY
    worktree holding the branch it wanted to evict with NO liveness check at
    all — its docstring assumed "a stale prior-assignment worktree (e.g. a
    crashed worker)" without ever confirming that assumption. A still-running
    headless smoke/Test leg sharing a branch with a freshly-dispatched
    sibling (a retry, or a fix round reusing the same branch by design) had
    its worktree deleted out from under its live ``pytest`` subprocess
    mid-run (coord#3670) — the Test verdict that produced was then recorded
    as a plain ``failed``, not the infra outage it actually was.

    *process_alive* (#4536) double-checks a ``RUNNING`` status against OS
    ground truth before trusting it. ``_reap`` only flips ``status`` out of
    ``RUNNING`` in the lock block right before it pops the assignment's
    ``Popen`` out of ``self._processes`` (see ``_reap``'s own "updating
    status" comment) — but if anything between the worker's process exiting
    and that block raises, ``_reap_guarded`` logs and swallows it and the
    thread dies there, leaving ``status`` stuck at ``RUNNING`` forever: a
    stale "active" entry for a holder that is, in fact, gone and will never
    finish on its own (the claude-coordinator#4511 incident). Passing a
    callable that asks the OS directly (``proc.poll() is None``) catches
    exactly that case and lets the genuinely-dead holder fall through to the
    same force-remove-and-retry path a merely-absent record already takes,
    rather than refusing a collision that will never clear. ``None`` (the
    default — every caller without a process table to hand, e.g. the
    interactive-launcher call site) skips the double-check and trusts the
    in-memory status alone, exactly as before this parameter existed. Never
    consulted for ``PENDING`` — a pending assignment has no ``Popen`` yet
    (it hasn't been spawned), so there is nothing for *process_alive* to
    confirm and calling it would misread "not started yet" as "already
    dead".
    """
    a = (assignments or {}).get(assignment_id)
    if a is not None and a.status in (RUNNING, PENDING):
        if a.status != RUNNING or process_alive is None or process_alive(assignment_id):
            return True
    if protect_set and assignment_id in protect_set:
        return True
    return AgentServer._tmux_session_alive(assignment_id)


# #4536: matches the `_GitError` message `_git_worktree_add` raises when
# `_worktree_assignment_is_live` (#3912) refuses to remove a conflicting
# worktree — "...the conflicting worktree '<path>' belongs to assignment
# '<aid>', which is still live (RUNNING/PENDING or an active tmux session).
# Refusing to remove it (#3912) — re-dispatch once that assignment
# finishes." Anchored on "belongs to assignment" + "still live" + the
# "(#3912)" tag together, never a loose word like "live" alone, so a
# genuine git failure whose own text happens to mention an assignment id
# is never misread as this specific refusal.
_WORKTREE_COLLISION_ERROR_RE = re.compile(
    r"belongs\s+to\s+assignment\s+['\"](?P<holder>[^'\"]+)['\"][^.]*?"
    r"\bstill\s+live\b.*?\(#3912\)",
    re.IGNORECASE | re.DOTALL,
)


def _worktree_collision_holder_from_error(text: str) -> str | None:
    """The still-live holder assignment id, if *text* is the #3912 worktree-
    collision refusal `_git_worktree_add` raises — else ``None`` for any
    other `_GitError`/`OSError` `assign()` catches (a bad branch name, a
    full disk, the #1693 base-checkout collision, ...).
    """
    m = _WORKTREE_COLLISION_ERROR_RE.search(text)
    return m.group("holder") if m else None


def _free_branch_in_worktrees(
    repo_path: Path,
    branch_name: str,
    exclude_path: str,
    *,
    log_path: str | None = None,
    assignments: "dict[str, AgentAssignment] | None" = None,
    process_alive: "Callable[[str], bool] | None" = None,
) -> None:
    """Remove any worktree that has *branch_name* checked out, except *exclude_path*.

    Runs ``git worktree list --porcelain`` to find conflicting worktrees, then
    force-removes each one and prunes the git admin entries.  Called immediately
    before every ``git worktree add`` in :meth:`AgentServer._setup_worktree` so
    that a stale prior-assignment worktree (e.g. a crashed worker whose
    ``_cleanup_worktree`` never ran) does not block the next dispatch on the
    same branch.

    *assignments* (#3670) is an optional ``dict[str, AgentAssignment]``
    snapshot (keyed by assignment id — the worktree directory's basename)
    used by :func:`_worktree_assignment_is_live` to refuse removing a
    worktree whose assignment is still ``RUNNING``/``PENDING``, or whose
    ``coord-<id>`` tmux session is still alive. ``None`` (the default, used
    by the interactive-launcher call site which has no `AgentServer`
    assignments table to snapshot) falls back to the tmux check alone —
    still strictly safer than the old no-check-at-all behaviour. A
    worktree the liveness check protects is logged and left in place: the
    caller's `worktree add` surfaces the resulting collision exactly like
    any other removal failure below, which is accurate — the branch
    genuinely is still held by a live worker.

    *process_alive* (#4536) is forwarded to :func:`_worktree_assignment_is_live`
    unchanged — see that function's docstring for why a ``RUNNING`` status
    alone is not always trustworthy.

    Silently tolerates git errors — if the list or removal fails, the
    subsequent ``worktree add`` will still surface a clear error.

    #1659: this function must NEVER remove the **main** worktree (the base
    checkout, ``repo_path``).  ``git worktree list --porcelain`` always lists
    it first, and it matches the branch filter like any other entry whenever
    the base happens to be parked on *branch_name* — which #1623 makes routine
    and #1636's ``branch=failed.branch`` re-dispatch makes near-certain on a
    retry.  It is skipped explicitly below.

    #1659: there is also no ``shutil.rmtree`` fallback.  ``git worktree
    remove`` refusing a path is git *protecting* something — most often with
    ``fatal: '<path>' is a main working tree`` — and overriding that refusal
    with ``rm -rf`` destroyed precision's base checkout on 2026-07-31.  A
    failed removal is logged and left alone, which is exactly what this
    docstring already promised: the subsequent ``worktree add`` surfaces it.

    #1693: this function deliberately does NOT route through
    :func:`_safe_remove_worktree`.  The chokepoint still falls back to
    ``shutil.rmtree`` for a genuine linked worktree; this function refuses
    even that, which is strictly more conservative.  What #1693 fixed is the
    sibling that was *less* conservative — see :func:`_git_worktree_add`.
    """
    try:
        output = _git(repo_path, "worktree", "list", "--porcelain")
    except _GitError:
        return

    # #1659: the base checkout, resolved so a symlinked ~/src/<repo> (see the
    # `worktrees/<repo>` symlink convention) can't slip past the comparison.
    try:
        main_path = repo_path.resolve()
    except OSError:
        main_path = repo_path

    removed = 0
    for index, wt in enumerate(_parse_worktree_porcelain(output)):
        wt_path = wt.get("worktree", "")
        if wt.get("branch", "") != branch_name:
            continue
        if wt_path == exclude_path:
            continue
        # #1659: never the main worktree.  Belt and braces — `git worktree
        # list --porcelain` documents the main worktree as the first entry,
        # and it is also `repo_path` itself; either check alone is sufficient,
        # and the cost of a false negative here is a deleted base checkout.
        if index == 0 or _is_same_path(wt_path, main_path):
            if log_path:
                _append_log_line(
                    log_path,
                    f"# worktree-free: NOT removing {wt_path!r} — it is the "
                    f"base checkout, not a linked worktree, even though it "
                    f"holds branch {branch_name!r} (#1659). The `worktree "
                    f"add` below will try to move this checkout back to the "
                    f"default branch non-destructively (#1694), and raise "
                    f"naming it if that is not safe (#1693) — either way it "
                    f"will NOT delete it.\n",
                )
            continue
        # #3670: never evict a worktree whose assignment is still live —
        # the liveness check `clean_worktrees` already trusts for the exact
        # same question (RUNNING/PENDING status, or a live tmux session).
        # A worktree directory is always named after its assignment id
        # (`AgentServer._setup_worktree`/`setup_interactive_worktree` both
        # place it at `<state_dir>/worktrees/<assignment_id>/`), so the
        # basename IS the lookup key.
        wt_assignment_id = Path(wt_path).name
        if _worktree_assignment_is_live(
            wt_assignment_id, assignments, process_alive=process_alive
        ):
            if log_path:
                _append_log_line(
                    log_path,
                    f"# worktree-free: NOT removing {wt_path!r} — assignment "
                    f"{wt_assignment_id!r} is still live (RUNNING/PENDING or "
                    f"an active tmux session), even though it holds branch "
                    f"{branch_name!r} (#3670). The `worktree add` below will "
                    f"surface the resulting collision instead.\n",
                )
            continue
        # Found a conflicting worktree — force-remove it.
        if log_path:
            _append_log_line(
                log_path,
                f"# worktree-free: removing worktree {wt_path!r} "
                f"holding branch {branch_name!r} before new add\n",
            )
        try:
            _git(repo_path, "worktree", "remove", wt_path, "--force")
            removed += 1
        except _GitError as exc:
            # #4334: a LOCKED entry whose directory is already gone (a dead
            # leg that died before it ever got to unlock its own worktree,
            # e.g. the `initializing` lock a fresh `_setup_worktree` holds
            # while cloning) is safe to clear with git's own documented
            # lock override (`-f -f`) — nothing is at risk, since there is
            # no directory left to lose. This is still not the #1659
            # `rmtree` fallback this function deliberately omits: it only
            # ever asks git to drop its own bookkeeping for a path that no
            # longer exists on disk, never touches the filesystem itself.
            cleared = False
            if not Path(wt_path).exists():
                try:
                    _git(repo_path, "worktree", "remove", wt_path, "--force", "--force")
                    removed += 1
                    cleared = True
                except _GitError:
                    cleared = False
            if cleared:
                if log_path:
                    _append_log_line(
                        log_path,
                        f"# worktree-free: {wt_path!r} was locked but its "
                        f"directory no longer existed (#4334) — cleared the "
                        f"stale admin entry with git's own `-f -f` lock "
                        f"override; nothing was deleted.\n",
                    )
                continue
            # #1659: NO rmtree fallback.  Report and move on.
            if log_path:
                _append_log_line(
                    log_path,
                    f"# worktree-free: `git worktree remove {wt_path}` failed "
                    f"({exc}) — leaving it on disk (#1659). If the branch is "
                    f"still held, the `worktree add` below will say so.\n",
                )

    if removed:
        try:
            _git(repo_path, "worktree", "prune")
        except _GitError:
            pass


# ── #1694: putting the base checkout back on its default branch ─────────────
#
# The base checkout's steady state is the repo's default branch.  It gets
# parked on a feature branch when something operates in ``~/src/<repo>``
# directly instead of in a worktree — the #1642 family, plus every stage whose
# briefing tells a worker to `git checkout <branch>` without saying *where*
# (`coord.smoke`, `coord.conflict_fix`).  Once parked, `git worktree add` for
# that branch collides forever: #1693 made the collision non-destructive, but
# a refusal is not a resolution, so every retry against that branch on that
# machine is a permanent dispatch failure until a human runs `git checkout`.
#
# Two users of the helpers below:
#   * Part A — `_cleanup_worktree_locked` puts the base back at teardown when
#     THIS assignment's branch is what it is parked on.  Scoped that tightly
#     on purpose: an operator's own checkout, parked on their own branch, is
#     none of the agent's business and is left alone.
#   * Part B — `_git_worktree_add` clears the collision in-line and retries
#     the add exactly once.
#
# Both refuse unless the base is *genuinely* clean.  Never discard or strand
# work to unblock a dispatch: a failed dispatch is recoverable, lost work is
# not (#1693's whole lesson).  The one thing ignored is untracked test output.

# Untracked files that never count as "the base checkout has work in it".
# These are test-runner droppings the fleet writes into checkouts routinely.
_BASE_RESTORE_IGNORABLE_UNTRACKED: frozenset[str] = frozenset({
    ".pytest.out",
    ".cargo.out",
})


def _current_branch(repo_path: Path) -> str | None:
    """The branch checked out at *repo_path*, or ``None``.

    ``None`` covers detached HEAD and every error (not a repo, git missing,
    timeout) — callers treat it as "not parked on a branch", which is the
    safe reading in both directions: nothing to restore, nothing to clear.
    """
    try:
        ref = _git(repo_path, "symbolic-ref", "--quiet", "HEAD").strip()
    except (_GitError, OSError, subprocess.SubprocessError):
        return None
    if not ref.startswith("refs/heads/"):
        return None
    return ref[len("refs/heads/"):] or None


def _base_checkout_move_blockers(repo_path: Path, branch: str) -> list[str]:
    """Reasons *repo_path* must NOT be moved off *branch*.  Empty means safe.

    Every check fails **closed**: a git command that errors out contributes a
    blocker rather than being skipped, because "I could not tell whether there
    was work here" and "there was no work here" must never collapse into the
    same answer.  That asymmetry is the entire safety property.

    The checks, and why each one is load-bearing:

    1. *The base really is the main worktree and really holds the branch.*
       Guards against moving something that is actually a linked worktree
       (git would refuse anyway, but a clear refusal beats a git error) and
       against a stale caller belief about who holds *branch*.
    2. *No uncommitted changes.*  ``--untracked-files=all`` so an untracked
       directory cannot hide a thousand files behind one ``?? dir/`` line.
       Untracked test output (:data:`_BASE_RESTORE_IGNORABLE_UNTRACKED`) is
       the one allowed exception.
    3. *No unpushed commits.*  ``origin/<branch>..HEAD`` when the branch has a
       remote counterpart; otherwise "is HEAD contained in *any* remote ref".
       A branch that exists nowhere on origin is refused — that is somebody's
       only copy of something.
    4. *No stash entries.*  The stash is repo-wide (shared by every worktree)
       and a stash pop after a branch switch is a merge conflict at best, so
       any stash at all blocks the move.
    """
    blockers: list[str] = []

    # 1. Identity: main worktree, and it is the holder of `branch`.
    try:
        porcelain = _git(repo_path, "worktree", "list", "--porcelain")
    except (_GitError, OSError, subprocess.SubprocessError) as exc:
        return [f"could not read `git worktree list` ({exc})"]
    resolved_base = _resolve_path(repo_path)
    holder_index: int | None = None
    for index, wt in enumerate(_parse_worktree_porcelain(porcelain)):
        if wt.get("branch", "") != branch:
            continue
        if _resolve_path(wt.get("worktree", "")) == resolved_base:
            holder_index = index
        else:
            blockers.append(
                f"branch {branch!r} is held by the linked worktree "
                f"{wt.get('worktree', '')!r}, not by the base checkout"
            )
    if holder_index is None:
        blockers.append(
            f"the base checkout is not the worktree holding branch {branch!r}"
        )
    elif holder_index != 0:
        blockers.append(
            f"{str(repo_path)!r} is not the main worktree "
            f"(`git worktree list` entry {holder_index})"
        )

    # 2. Uncommitted changes.
    try:
        status = _git(
            repo_path, "status", "--porcelain", "--untracked-files=all",
            timeout=60.0,
        )
    except (_GitError, OSError, subprocess.SubprocessError) as exc:
        blockers.append(f"could not read `git status` ({exc})")
    else:
        dirty: list[str] = []
        for line in status.splitlines():
            if not line.strip():
                continue
            path = line[3:].strip().strip('"')
            if line.startswith("??") and path in _BASE_RESTORE_IGNORABLE_UNTRACKED:
                continue
            dirty.append(path)
        if dirty:
            shown = ", ".join(dirty[:5])
            more = f" (+{len(dirty) - 5} more)" if len(dirty) > 5 else ""
            blockers.append(f"uncommitted changes: {shown}{more}")

    # 3. Unpushed commits.
    pushed = False
    try:
        ahead = _git(
            repo_path, "rev-list", "--count", f"origin/{branch}..HEAD"
        ).strip()
        pushed = ahead == "0"
        if not pushed:
            blockers.append(
                f"{ahead} commit(s) on {branch!r} are not on origin/{branch}"
            )
    except (_GitError, OSError, subprocess.SubprocessError):
        # No `origin/<branch>` (never pushed, or no remote at all).  HEAD may
        # still be published under some other remote ref — check before
        # declaring the commits unpublished.
        try:
            contained = _git(
                repo_path, "for-each-ref", "--contains", "HEAD",
                "--format=%(refname)", "refs/remotes/", timeout=60.0,
            ).strip()
        except (_GitError, OSError, subprocess.SubprocessError) as exc:
            blockers.append(f"could not check for unpushed commits ({exc})")
        else:
            if contained:
                pushed = True
            else:
                blockers.append(
                    f"branch {branch!r} has no counterpart on origin and its "
                    "HEAD is on no remote ref — its commits exist only here"
                )

    # 4. Stash.
    try:
        stash = _git(repo_path, "stash", "list").strip()
    except (_GitError, OSError, subprocess.SubprocessError) as exc:
        blockers.append(f"could not read `git stash list` ({exc})")
    else:
        if stash:
            blockers.append(
                f"{len(stash.splitlines())} stash entr(ies) present"
            )

    return blockers


def _restore_base_checkout_branch(
    repo_path: Path,
    branch: str,
    default_branch: str,
    *,
    log_path: str | None = None,
    context: str = "base-restore",
) -> str | None:
    """Move the base checkout off *branch*, non-destructively.  (#1694)

    Returns the ref it ended up on (``default_branch``, or ``"HEAD (detached)"``
    when the default branch could not be checked out), or ``None`` when the
    move was refused or failed.  Never raises and never deletes or discards
    anything — the tracked files ARE rewritten to match ``default_branch``'s
    tree (that's the point: HEAD moves off *branch*), but only from a state
    :func:`_base_checkout_move_blockers` has proven clean first, so nothing
    uncommitted, unpushed, or stashed is ever at risk.

    *default_branch* is preferred over ``--detach`` deliberately: a human who
    later opens ``~/src/<repo>`` expects ``main``/``develop``, which is also
    the state every other recovery path in coord restores to (``coord test``'s
    #271 restore, ``coord diagnose``'s base-checkout unblock).  A detached
    HEAD would be the more surprising of the two.  ``--detach`` is only the
    fallback for when the default branch itself cannot be checked out (it does
    not exist locally, or a linked worktree holds it) — freeing the branch
    still beats leaving the collision in place.

    Every outcome is logged.  A base checkout silently changing branch under
    an operator is exactly the kind of magic that makes a fleet unreadable.
    """

    def _log(msg: str) -> None:
        if log_path:
            _append_log_line(log_path, msg if msg.endswith("\n") else msg + "\n")

    if branch == default_branch:
        _log(
            f"# {context}: base checkout {str(repo_path)!r} is on "
            f"{branch!r}, which IS the default branch — nothing to do."
        )
        return None

    blockers = _base_checkout_move_blockers(repo_path, branch)
    if blockers:
        _log(
            f"# {context}: REFUSING to move base checkout {str(repo_path)!r} "
            f"off branch {branch!r} (#1694) — {'; '.join(blockers)}. "
            f"Nothing was changed; free it by hand with "
            f"`git -C {repo_path} checkout {default_branch}` once the work "
            f"above is safe."
        )
        return None

    try:
        _git(repo_path, "checkout", default_branch, timeout=60.0)
    except (_GitError, OSError, subprocess.SubprocessError) as exc:
        _log(
            f"# {context}: `git -C {repo_path} checkout {default_branch}` "
            f"failed ({exc}) — falling back to a detached HEAD, which frees "
            f"branch {branch!r} just as well."
        )
        try:
            _git(repo_path, "checkout", "--detach", timeout=60.0)
        except (_GitError, OSError, subprocess.SubprocessError) as exc2:
            _log(
                f"# {context}: could not move base checkout "
                f"{str(repo_path)!r} off {branch!r} at all ({exc2}) — it is "
                f"unchanged and still parked."
            )
            return None
        return "HEAD (detached)"
    return default_branch


#: #4354: `_git`'s generic 15s default is fine for a `git status`/`branch`/
#: `checkout` — those are expected to be fast even under load.  `git
#: worktree add` is different: it is the one git invocation `_setup_worktree`
#: runs synchronously on EVERY Work/Test dispatch, and dell64 (16 cores) was
#: observed timing it out at a load average of 31.70 with **zero** `claude
#: -p` agent sessions running — the entire load was a single Test leg's own
#: cargo/rustc fan-out (33 concurrent rustc processes). That is this host's
#: normal operating condition during any quadraui Test leg, not a rare
#: spike, so a fixed 15s budget fails routinely on exactly the hosts whose
#: build matrices saturate their own core count by design.
_WORKTREE_ADD_BASE_TIMEOUT_S = 15.0
#: Ceiling on the scaled-up budget below — bounds how long a genuinely
#: broken git state (not just a busy host) is allowed to hang a dispatch
#: before still failing.
_WORKTREE_ADD_MAX_TIMEOUT_S = 120.0
#: Extra seconds of budget per core of load-per-core over 1.0 — i.e. per
#: "one more core's worth" of oversubscription past fully busy.
_WORKTREE_ADD_LOAD_FACTOR_S = 5.0


def _worktree_add_timeout() -> float:
    """#4354: the timeout `_git_worktree_add` gives its own ``git worktree
    add`` calls, scaled up when THIS host is already running hot.

    A quiet host (1-minute load at or below one per core) gets the plain
    :data:`_WORKTREE_ADD_BASE_TIMEOUT_S` budget — nothing new there, a
    `git worktree add` that cannot finish in 15s on an otherwise-idle host
    is exactly the "genuinely broken git state" #4354 wants to keep failing
    fast. A host already oversubscribed past its own core count (quadraui's
    own build matrices routinely drive dell64 to load 30+ with zero agent
    sessions running, per #4354) gets extra budget proportional to how far
    over 1-per-core the load reads, capped at
    :data:`_WORKTREE_ADD_MAX_TIMEOUT_S` so a never-coming-back git state
    still fails in bounded time rather than hanging the dispatch forever.

    `_current_load_snapshot` returning `None` (no POSIX `os.getloadavg()`,
    e.g. Windows) falls back to the plain base timeout — unmeasurable load
    is treated as "can't tell", never as "assume it's busy".
    """
    snapshot = _current_load_snapshot()
    if snapshot is None:
        return _WORKTREE_ADD_BASE_TIMEOUT_S
    cpu_count = snapshot["cpu_count"] or 1
    per_core_load = snapshot["load1"] / cpu_count
    if per_core_load <= 1.0:
        return _WORKTREE_ADD_BASE_TIMEOUT_S
    extra = (per_core_load - 1.0) * cpu_count * _WORKTREE_ADD_LOAD_FACTOR_S
    return min(_WORKTREE_ADD_BASE_TIMEOUT_S + extra, _WORKTREE_ADD_MAX_TIMEOUT_S)


def _git_worktree_add(
    repo_path: Path,
    add_args: list[str],
    *,
    log_path: str | None = None,
    default_branch: str | None = None,
    assignments: "dict[str, AgentAssignment] | None" = None,
    assignment_id: str | None = None,
    process_alive: "Callable[[str], bool] | None" = None,
) -> None:
    """Run ``git worktree add <add_args>``, retrying once on a branch collision.

    If the first attempt fails with git's "already used by worktree at '<path>'"
    message (the branch is checked out in a stale worktree that slipped past the
    proactive :func:`_free_branch_in_worktrees` call — e.g. a race), the
    conflicting worktree is force-removed, git prunes the stale admin entry, and
    the add is retried exactly once.  Any other git error, or a failure after the
    single retry, is re-raised so the caller sees a clear ``_GitError``.

    Before that force-remove, the conflicting worktree's own liveness is
    checked via :func:`_worktree_assignment_is_live` — the SAME question
    :func:`_free_branch_in_worktrees` already asked immediately before this
    call ran. A live conflict (e.g. a #3182 fan-out sibling still mid-build
    on the same branch) is a hard error here, never force-removed or
    retried — the loser reports "collision" and the winner's build
    survives untouched.

    *assignments* (optional, mirroring :func:`_free_branch_in_worktrees`) is
    a ``dict(self._assignments)`` snapshot the caller already has to hand;
    ``None`` (every interactive-launcher call site, which has no such table)
    falls back to the tmux-session check alone inside
    :func:`_worktree_assignment_is_live` — still strictly safer than no
    check at all.

    *process_alive* (#4536, optional) is forwarded to
    :func:`_worktree_assignment_is_live` unchanged — see that function's
    docstring for why a ``RUNNING`` status alone is not always trustworthy.

    *assignment_id* (optional) is THIS dispatch's own assignment id — when
    the conflicting worktree's name matches it, the liveness check is
    skipped and the collision is force-removed and retried as usual.
    *assignments* is a snapshot taken while this very assignment is
    already PENDING/RUNNING, so without this a conflict naming THIS
    assignment's own leftover worktree would read as "live" against its
    own snapshot entry — never a sibling's build, and never something
    worth a hard, permanent error over.

    #1693: the conflicting path is *scraped out of git's error text*, so it can
    name anything git happens to mention — including the **base checkout**,
    which is the common case when the operator's own ``~/src/<repo>`` is parked
    on the branch (#1623 makes that routine; ``coord fix``'s same-branch
    re-dispatch makes it likely).  ``git worktree remove`` always refuses the
    main working tree, so the old ``except _GitError: shutil.rmtree(...)``
    fallback was not a rare safety net for that input — it was the guaranteed
    outcome, and it recursively deleted ``~/src/claude-coordinator`` on
    dellserver.  Removal now goes through :func:`_safe_remove_worktree`, and a
    collision naming the base checkout is re-raised with the branch and the
    checkout path named, never removed and never retried.

    #1694: refusing is safe but it is not a *resolution* — the base is still
    parked on the branch, so every subsequent dispatch against that branch on
    this machine fails identically, forever, until a human intervenes.  When
    *default_branch* is supplied the collision is now cleared
    **non-destructively** first: the base checkout is moved back to its
    default branch (see :func:`_restore_base_checkout_branch` for the safety
    gate — clean tree, nothing unpushed, no stash, or it refuses) and the add
    is retried exactly once.  Nothing is ever deleted on this path.

    *default_branch* is deliberately optional and the remedy is skipped
    without it: the helper has to know where to put the base, and a caller
    that cannot say keeps #1693's behaviour unchanged (refuse and re-raise).

    #3704: git raises a *second* message shape for a branch-name collision —
    "a branch named '<branch>' already exists" — whenever the ``-b <branch>``
    form is used and the branch ref exists at all, checked out anywhere or
    not.  A retried smoke-fix/test-fix dispatch deterministically picks the
    same branch name as its failed predecessor, so if that predecessor's
    worktree was already torn down (leaving a stale branch ref behind — ``git
    worktree remove`` never deletes the branch), the retry hits this exact
    message.  It is resolved the same way: look up where the branch is
    checked out (if anywhere) via :func:`_worktree_path_for_branch` and fall
    into the identical main-checkout-restore / linked-worktree-evict logic
    below.  Nothing checked out anywhere is the common case — the stale ref
    is just deleted and the add is retried once.
    """
    # #3704: set only when the failure was "a branch named '<branch>' already
    # exists" — the ``-b`` form's signal that it wants a brand-new branch at
    # this name, never that it wants to reuse the existing one.  Whatever
    # clears the collision below (restoring the base checkout, evicting a
    # linked worktree) only moves things *off* the branch; it never deletes
    # the ref, so without this the retry would hit the identical error again.
    pending_branch_delete: str | None = None

    def _delete_pending_branch() -> None:
        """Delete *pending_branch_delete*, if set, once its checkout is clear.

        Best-effort: a failure here just means the retry below hits the same
        "already exists" error and surfaces it as a real ``_GitError`` —
        exactly like every other irrecoverable case in this function.
        """
        if pending_branch_delete is None:
            return
        try:
            _git(repo_path, "branch", "-D", pending_branch_delete)
        except _GitError:
            pass

    try:
        _git(repo_path, "worktree", "add", *add_args, timeout=_worktree_add_timeout())
        return
    except _GitError as exc:
        m = _WT_COLLISION_RE.search(str(exc))
        if m:
            conflicting_path = m.group(1)
        else:
            m = _WT_BRANCH_EXISTS_RE.search(str(exc))
            if not m:
                raise  # unrelated error — propagate unchanged
            branch_name = m.group(1)
            conflicting_path = _worktree_path_for_branch(repo_path, branch_name)
            if conflicting_path is None:
                # #3704: the branch ref exists but nothing has it checked out
                # — e.g. a prior attempt's worktree was already cleaned up
                # without deleting the branch itself.  Safe to delete the
                # stale ref outright and retry once.
                if log_path:
                    _append_log_line(
                        log_path,
                        f"# worktree-add: branch {branch_name!r} already "
                        f"exists but is not checked out in any worktree "
                        f"(#3704) — deleting the stale ref and retrying\n",
                    )
                try:
                    _git(repo_path, "branch", "-D", branch_name)
                except _GitError as delete_exc:
                    raise _GitError(
                        f"cannot create a worktree for branch "
                        f"{branch_name!r}: it already exists and could not "
                        f"be deleted ({delete_exc})"
                    ) from exc
                # One retry only — raises if it fails again.
                _git(repo_path, "worktree", "add", *add_args, timeout=_worktree_add_timeout())
                return
            # Checked out somewhere — fall into the main-checkout-restore /
            # linked-worktree-evict logic below, which clears the *checkout*.
            # The branch ref itself still needs deleting once that's done,
            # since the whole point of `-b` is a fresh branch (#3704).
            pending_branch_delete = branch_name
        original = exc

    # #1693: refuse before removing.  The base checkout is not a recoverable
    # collision — deleting it breaks every future dispatch for the repo on
    # this machine — so report it instead of "fixing" it.
    if _classify_worktree(repo_path, conflicting_path) == _WT_KIND_MAIN:
        branch = _branch_from_add_args(add_args)

        # #1694: try to clear the collision instead of only reporting it.  The
        # base checkout has no business sitting on a feature branch, so moving
        # it back to the default branch both fixes this dispatch and restores
        # the invariant.  `_restore_base_checkout_branch` refuses outright
        # unless the base is genuinely clean, so this can never trade a failed
        # dispatch for lost work.
        if default_branch:
            parked_on = _current_branch(Path(conflicting_path))
            if parked_on == branch:
                moved_to = _restore_base_checkout_branch(
                    Path(conflicting_path),
                    branch,
                    default_branch,
                    log_path=log_path,
                    context="worktree-add",
                )
                if moved_to is not None:
                    if log_path:
                        _append_log_line(
                            log_path,
                            f"# worktree-add: base checkout was parked on "
                            f"{branch!r}; moved it to {moved_to} to clear the "
                            f"collision (#1694). Nothing was deleted. "
                            f"Retrying the add once.\n",
                        )
                    # #3704: if the original error was "branch already
                    # exists" (not the older "already used by worktree"),
                    # the branch ref itself is still there even though the
                    # base checkout just moved off it — delete it now that
                    # nothing has it checked out.
                    _delete_pending_branch()
                    # One retry only — raises if it fails again.
                    _git(repo_path, "worktree", "add", *add_args, timeout=_worktree_add_timeout())
                    return

        if log_path:
            _append_log_line(
                log_path,
                f"# worktree-add: collision on {conflicting_path!r}, which is "
                f"the BASE CHECKOUT — not removing, not retrying (#1693). "
                f"Move it off branch {branch!r} and re-dispatch.\n",
            )
        raise _GitError(
            f"cannot create a worktree for branch {branch!r}: the base "
            f"checkout {conflicting_path!r} is itself parked on that branch. "
            f"Refusing to remove it (#1693) — run "
            f"`git -C {conflicting_path} switch <default-branch>` and "
            f"re-dispatch."
        ) from original

    # #3912: never force-remove a worktree whose assignment is still live —
    # the exact same question `_free_branch_in_worktrees` already asked
    # for this same path moments earlier. A hard error here, not a third
    # retry: removing it would delete a sibling leg's live checkout
    # mid-build.
    #
    # The one exception: a conflicting path naming THIS dispatch's own
    # assignment id is never a sibling's build — only ever this
    # assignment's own leftover worktree (a retry reusing the same id, a
    # self-heal re-add) — so the liveness check is skipped for it and the
    # collision is force-removed and retried like any other self-owned
    # stale worktree.
    conflicting_assignment_id = Path(conflicting_path).name
    if (
        conflicting_assignment_id != assignment_id
        and _worktree_assignment_is_live(
            conflicting_assignment_id, assignments, process_alive=process_alive
        )
    ):
        if log_path:
            _append_log_line(
                log_path,
                f"# worktree-add: collision on {conflicting_path!r} — "
                f"assignment {conflicting_assignment_id!r} is still live "
                f"(#3912). NOT force-removing; refusing instead of risking "
                f"a sibling's live build.\n",
            )
        raise _GitError(
            f"cannot create a worktree for branch "
            f"{_branch_from_add_args(add_args)!r}: the conflicting worktree "
            f"{conflicting_path!r} belongs to assignment "
            f"{conflicting_assignment_id!r}, which is still live "
            f"(RUNNING/PENDING or an active tmux session). Refusing to "
            f"remove it (#3912) — re-dispatch once that assignment finishes."
        ) from original

    # Retry path: free the conflicting worktree and try again once.
    if log_path:
        _append_log_line(
            log_path,
            f"# worktree-add: collision on {conflicting_path!r}; "
            "force-removing and retrying\n",
        )
    _safe_remove_worktree(
        repo_path,
        conflicting_path,
        log_path=log_path,
        # No sandbox_root: a collision path must be a genuine LINKED worktree
        # to be removable here.  Anything else is refused and the retry below
        # raises the real error.
    )
    # #3704: as above — a "branch already exists" origin means the branch
    # ref outlives the worktree that just got evicted, and needs its own
    # deletion before the retry can succeed.
    _delete_pending_branch()
    # One retry only — raises if it fails again.
    _git(repo_path, "worktree", "add", *add_args, timeout=_worktree_add_timeout())


def _branch_from_add_args(add_args: list[str]) -> str:
    """Best-effort branch name out of a ``git worktree add`` argv (#1693).

    Only used to make the base-checkout refusal message actionable, so an
    unrecognised shape degrades to the raw argv rather than raising.  Covers
    the three forms coord builds: ``-b/-B <branch> <path> <start>`` and the
    bare ``<path> <branch>``.
    """
    for index, arg in enumerate(add_args):
        if arg in ("-b", "-B") and index + 1 < len(add_args):
            return add_args[index + 1]
    if len(add_args) == 2:
        return add_args[1]
    return " ".join(add_args)


def _fanout_leg_cargo_suffix(issue_title: str) -> str | None:
    """The ``leg_suffix`` to pass to :func:`coord.cargo_cache.cargo_env`/
    :func:`coord.cargo_cache.target_dir_for_repo` for an assignment whose
    ``issue_title`` is *issue_title*, or ``None``.

    ``None`` for every ordinary assignment — a plain work/review/single-leg
    smoke row never carries a ``[smoke:<caps>]`` tag
    (:func:`coord.smoke_tags.smoke_leg_capabilities`), so the caller falls
    back to the bare per-repo shared cache. Only a #3182 fan-out leg gets
    its own capability-tagged subdirectory, so concurrent sibling
    partitions on the same machine never race on the same cargo target
    dir — see :func:`coord.cargo_cache.target_dir_for_repo`'s docstring.

    The returned tag is a human-readable ``+``-joined capability list, a
    dash, and a short hash of the capability tuple. The hash — not the
    readable part — is what guarantees two different sibling partitions
    never nest under the same directory: capability names may themselves
    contain ``+``/``-``/``_`` (:data:`coord.smoke_tags._LEG_TAG_RE`'s
    charset), so a single capability literally named e.g.
    ``"gtk-windows"`` and the two-capability partition ``("gtk",
    "windows")`` would otherwise produce the identical readable string
    once :func:`coord.cargo_cache.target_dir_for_repo` remaps ``+`` to
    ``-`` for the filesystem. Hashed over a NUL-joined encoding (a byte no
    capability name can contain), so the hash alone is unambiguous
    regardless of what the readable prefix collapses to.
    """
    caps = smoke_leg_capabilities(issue_title)
    if not caps:
        return None
    digest = hashlib.sha256("\x00".join(caps).encode("utf-8")).hexdigest()[:8]
    return f"{'+'.join(caps)}-{digest}"


def _set_worktree_pull_rebase(repo_path: Path, worktree_path: Path) -> None:
    """Default *worktree_path*'s ``pull.rebase`` to true, scoped to that
    worktree only (#1468).

    If this worktree's own push later gets rejected non-fast-forward — most
    commonly because a ``coord-rescue`` WIP commit (see
    :meth:`AgentServer._rescue_uncommitted_work`) landed on the branch from a
    prior, killed assignment — and it reaches for a plain ``git pull``, git
    rebases onto the remote tip instead of creating a merge commit. That
    merge commit is the only reason #1454/#1456 needed a human: GitHub
    refuses to rebase-merge a branch that already contains one (#1467).

    A linked worktree has no config file of its own by default — a plain
    ``git config`` run with ``cwd=worktree_path`` resolves to the *shared*
    ``$GIT_DIR/config``, the same file the base checkout (``repo_path``)
    reads. Setting ``pull.rebase`` that way would leak it onto the operator's
    own checkout as a side effect of dispatching work, which the issue
    explicitly rules out. ``git config --worktree`` writes to a genuinely
    per-worktree file (``$GIT_DIR/worktrees/<id>/config.worktree``) instead —
    but that file is only consulted once ``extensions.worktreeConfig`` is
    enabled on the repo, so that has to be turned on first (idempotent; a
    repeat call from a later worktree setup is a no-op).

    Best-effort throughout: any failure here just means a future ``git
    pull`` in this worktree merges as before, same as pre-#1468 behavior —
    never worth failing the whole worktree setup over.
    """
    try:
        _git(repo_path, "config", "extensions.worktreeConfig", "true")
        _git(worktree_path, "config", "--worktree", "pull.rebase", "true")
    except _GitError:
        pass


def setup_interactive_worktree(
    repo_path: Path,
    issue_number: int,
    issue_title: str,
    assignment_id: str,
    *,
    default_branch: str = "main",
    state_dir: Path | None = None,
    log_path: str | None = None,
    existing_branch: str | None = None,
) -> tuple[Path, str]:
    """Set up a git worktree for an interactive ``coord assign --interactive`` session.

    Mirrors :meth:`AgentServer._setup_worktree` so the interactive launcher gets
    the same branch isolation as agent-dispatched workers: the session runs in a
    fresh worktree on a feature branch derived from the issue number and title,
    never in the live checkout.

    The worktree is placed at ``<state_dir>/worktrees/<assignment_id>/`` —
    the same layout the agent server uses, so
    :func:`coord.interactive.finalize_interactive_exit` can locate and remove it
    by ``assignment_id``.

    Args:
        repo_path: Absolute path to the main repository checkout.
        issue_number: GitHub issue number (used in the branch name).
        issue_title: Issue title (slugified into the branch name).
        assignment_id: Unique ID for this interactive session (used as the
            worktree directory name).
        default_branch: The repo's default branch to branch from.  Resolved
            from ``origin/<default_branch>`` when a remote is configured so
            local unpushed commits on ``<default_branch>`` can't ride into the
            worker branch (#255).
        state_dir: Root state directory; defaults to ``~/.coord``.
        log_path: Optional log file path for diagnostic comments (same as the
            ``log_path`` parameter in :meth:`AgentServer._setup_worktree`).

    Returns:
        ``(worktree_path, branch_name)`` — the :class:`~pathlib.Path` of the
        newly created worktree directory, and the feature branch name checked
        out inside it (``issue-{N}-{slug}``).

    Raises:
        :class:`_GitError`: when the worktree cannot be created (e.g. the
            remote ref for *default_branch* is unreachable, or a git
            command fails).
        :class:`OSError`: when the worktree base directory cannot be created.
    """
    if state_dir is None:
        state_dir = sys.modules[__name__].DEFAULT_STATE_DIR

    worktree_base = state_dir / "worktrees"
    worktree_path = worktree_base / assignment_id

    # Clean up stale worktree if it exists from a prior (crashed) run.
    # #1693: via the single chokepoint — `worktree_base` is the sandbox that
    # makes an unregistered leftover removable and anything else refused.
    if worktree_path.exists():
        _safe_remove_worktree(
            repo_path,
            worktree_path,
            log_path=log_path,
            sandbox_root=worktree_base,
            prune=False,
        )

    worktree_path.parent.mkdir(parents=True, exist_ok=True)

    # Prune stale git admin entries so they don't block worktree add (#389).
    try:
        _git(repo_path, "worktree", "prune")
    except _GitError:
        pass

    # Determine if origin is configured.  In production it always is; only
    # test fixtures and local-only repos lack a remote.
    try:
        _git(repo_path, "remote", "get-url", "origin")
        has_origin = True
    except _GitError:
        has_origin = False

    # Fetch latest only when a remote exists — keeps offline / test path silent.
    if has_origin:
        try:
            _git(repo_path, "fetch", "origin", "--prune")
        except _GitError:
            pass

    # Resolve start point (#255): branch from origin/<default> SHA to prevent
    # unpushed local commits on <default> from riding into the worker's branch.
    if has_origin:
        try:
            start_point = _git(
                repo_path, "rev-parse", f"origin/{default_branch}",
            ).strip()
        except _GitError as exc:
            raise _GitError(
                f"setup_interactive_worktree: cannot resolve origin/{default_branch} "
                f"in {repo_path}. The remote is configured but the ref is missing — "
                "check network connectivity and that default_branch in coordinator.yml "
                f"matches the actual branch on origin. ({exc})"
            ) from exc
    else:
        start_point = default_branch

    # Leg 3 (#517): an explicit existing_branch (e.g. --fix-of continuing the
    # reviewed work's branch) overrides the derived name so the fix lands on the
    # SAME branch and updates the same PR.  When it already exists on origin the
    # continuation path below checks it out at the remote tip.
    branch_name = existing_branch or f"issue-{issue_number}-{_slugify(issue_title)}"

    # Check whether origin or local already has this branch (retry / continuation).
    origin_has_branch = False
    local_has_branch = False
    if has_origin:
        try:
            _git(repo_path, "rev-parse", "--verify", f"refs/remotes/origin/{branch_name}")
            origin_has_branch = True
        except _GitError:
            pass
        # #412 guard: confirm the remote-tracking ref is still live on the actual remote.
        if origin_has_branch:
            try:
                remote_heads = _git(
                    repo_path, "ls-remote", "--heads", "origin", branch_name
                )
                if not remote_heads.strip():
                    origin_has_branch = False
            except _GitError:
                pass  # network hiccup — trust the (pruned) local ref
    try:
        _git(repo_path, "rev-parse", "--verify", f"refs/heads/{branch_name}")
        local_has_branch = True
    except _GitError:
        pass

    # Evict any conflicting worktree that already has branch_name checked out.
    _free_branch_in_worktrees(repo_path, branch_name, str(worktree_path), log_path=log_path)

    if origin_has_branch:
        # Continuation / retry — force the worktree's branch to the remote tip
        # (#389), discarding any divergent local copy.
        _git_worktree_add(
            repo_path,
            ["-B", branch_name, str(worktree_path), f"origin/{branch_name}"],
            log_path=log_path,
            default_branch=default_branch,
        )
    elif local_has_branch and not has_origin:
        # Local-only repo (no remote) — reuse the local branch.
        _git_worktree_add(
            repo_path,
            [str(worktree_path), branch_name],
            log_path=log_path,
            default_branch=default_branch,
        )
    else:
        # Fresh branch, or an untrusted local-only leftover in a repo that has a
        # remote (#389).  Delete any colliding local branch first.
        try:
            _git(repo_path, "branch", "-D", branch_name)
        except _GitError:
            pass
        _git_worktree_add(
            repo_path,
            ["-b", branch_name, str(worktree_path), start_point],
            log_path=log_path,
            default_branch=default_branch,
        )

    # #1468: same worktree-scoped `pull.rebase` default as
    # `AgentServer._setup_worktree` — see `_set_worktree_pull_rebase` for why.
    # An interactive session's worktree can hit the same rejected-push-then-
    # `git pull` sequence as a headless worker's.
    _set_worktree_pull_rebase(repo_path, worktree_path)

    return worktree_path, branch_name


# #4234: maps a `coord.workflow_leg` phase kind onto the `AssignmentSpec.type`
# whose prompt/allowed-tools branch a phase's own `claude -p` invocation
# should use. "implement" has no `AssignmentSpec.type` of its own — it is
# just the leg's ordinary "work" turn — while "review"/"fix" reuse the
# literal type strings those legs already have elsewhere in this module.
_WORKFLOW_PHASE_SPEC_TYPE = {
    PHASE_TYPE_IMPLEMENT: "work",
    PHASE_TYPE_REVIEW: "review",
    PHASE_TYPE_FIX: "fix",
}


@dataclass
class _WorkflowPhaseOutcome:
    """Pairs a #4234 `coord.workflow_leg.PhaseResult` with the real `Popen`
    it ran.

    Kept local to `coord.agent` — `coord.workflow_leg` itself never sees a
    live process object, which is what keeps it provider-agnostic and
    testable without a real subprocess. `proc` is `None` iff `result.ok` is
    `False` (the phase never got as far as a live process).
    """

    result: "PhaseResult"
    proc: subprocess.Popen | None


@dataclass
class AgentAssignment:
    """Server-side record. Carries the spec plus runtime metadata."""

    id: str
    spec: AssignmentSpec
    status: str = PENDING
    pid: int | None = None
    # #3363: stamped once, at construction, so a PENDING assignment (no
    # `started_at` yet — that's only set once it reaches RUNNING) still has
    # an age `active_assignment_count()`'s phantom check can measure.
    # Reloaded PENDING/RUNNING entries from a persisted state file never
    # keep this value in practice: `_load_state` already force-fails any
    # PENDING/RUNNING record it finds (the owning subprocess is provably
    # gone across a restart), so a missing/stale `created_at` on an old
    # state file is harmless.
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    exit_code: int | None = None
    log_path: str | None = None
    error: str | None = None
    branch: str | None = None
    worktree_path: str | None = None
    # #315: claude session ID captured from the `system.init` event in the
    # worker log.  Set by `_reap` after the worker exits.  Exposed via
    # `/status` and persisted in the agent state JSON so it survives agent
    # restart.  The coordinator reads it from the `/status` response and
    # writes it to the coordinator DB (see coord/notify.py).
    claude_session_id: str | None = None
    # #4234: a workflow-mode leg's own phase records (JSON-safe
    # `coord.models.PhaseRecord.to_dict()` shape) and fallback reason, kept
    # IN-MEMORY on this assignment and exposed read-only via `/status` —
    # exactly like `claude_session_id` above — rather than written to
    # `coord.state`'s board DB from here. The agent process is not the
    # board (see `claude_session_id`'s own comment): the coordinator is the
    # one process that owns that DB, and captures these the same way it
    # captures `claude_session_id` (`coord/notify.py`'s
    # `_capture_workflow_phases`).
    workflow_phases: list[dict] = field(default_factory=list)
    mode_degraded_reason: str | None = None
    # #448: advisory reason when the worker exited cleanly (exit_code==0) but
    # pushed 0 commits.  None on all other status values.
    #
    # #2188: also None (never set) for an issue labelled `deliverable:
    # analysis` — that shape lands on `status == DONE`/`analysis_deliverable
    # = True` below instead, since 0 commits is its SUCCESS condition, not
    # something advisory.
    #
    # #1323 used to *also* reuse this field (for "work"-type assignments,
    # see _ADVISORY_TYPES) to hold a reason when a configured artifact_paths
    # glob matched 0 files, downgrading DONE -> ADVISORY in the process.
    # That was reverted by #1357: most work in a repo is unrelated to any
    # one artifact_paths glob (e.g. claude-coordinator's only glob is a Rust
    # `tui/` binary, which every Python-only change is guaranteed to miss),
    # so a glob miss is not evidence the assignment failed — it false-failed
    # the overwhelming majority of headless work in this repo. `stash_
    # unmatched_globs` below is the diagnostic-only replacement; this field
    # is once again *only* about commit count.
    zero_commit_reason: str | None = None
    # #1357 (revert of the #1323 downgrade): diagnostic-only note recording
    # which configured artifact_paths glob(s) matched 0 files for a "work"
    # assignment's stash. Deliberately kept separate from zero_commit_reason
    # — a stash miss is not a commit count, and conflating the two on a
    # single opaque string is what made a healthy, pushed, exit-0 assignment
    # land on the board as a false Red failure. Setting this field NEVER
    # changes `status`; it exists purely so a human (or `coord pull-artifact`
    # /the Test stage) can see "no stashed artifact for this glob, rebuild
    # from source" without having to dig through the raw worker log.
    stash_unmatched_globs: list[str] | None = None
    # #1394: set when the assignment finished with uncommitted changes in its
    # worktree.  Records what happened to that work — rescued as a WIP commit
    # on the assignment branch (and whether the push landed), or left in place
    # with the worktree deliberately kept.  Never None-but-deleted: if this
    # field is set, the work still exists somewhere, and the string says where.
    #
    # This is the "wrote something we could not commit" signal that #1394 was
    # about.  A bare ADVISORY ("wrote nothing") leaves it None; when the reap
    # already flagged ADVISORY, `zero_commit_reason` is rewritten to carry the
    # same message so the board, `coord status` and the GitHub advisory comment
    # all stop claiming "0 commits pushed" when work was in fact rescued.
    dirty_worktree_reason: str | None = None
    # #1461: set when the worker's transcript shows it was killed by hitting
    # the account's Max/Pro *session* usage limit rather than crashing on a
    # real defect — see coord.worker_events.detect_usage_limit_kill_in_log.
    # Formatted with coord.worker_events.format_usage_limit_reason (stable
    # "usage limit — resets <time>" prefix). None on every other outcome.
    # Set regardless of whether `_reap` landed on FAILED or ADVISORY — a kill
    # has been observed producing either, depending on whether the CLI ended
    # the turn before or after committing.  The coordinator (reconcile.py)
    # reads this live field and stamps it onto the board's persisted
    # `failure_reason` column so `coord status` and `coord drive` (#1392) can
    # both recognise it without re-parsing the log themselves.
    usage_limit_reason: str | None = None
    # #1584: set when the worker's LAST `result` event carried `is_error:
    # true` — e.g. a transient upstream 529/500 that killed the session
    # before it did anything.  Formatted with
    # coord.worker_events.format_api_error_reason (e.g. "529 Overloaded").
    # Only ever set alongside `status == FAILED`; `None` on every other
    # outcome, including a worker that hit the same transient error, retried
    # internally, and finished cleanly (its LAST `result` event carries no
    # `is_error`, so this never fires for it).
    api_error_reason: str | None = None
    # #4536: set when `assign()`'s worktree setup was refused because a
    # SIBLING assignment still holds the branch's worktree — the #3670/#3912
    # collision refusal (`_free_branch_in_worktrees` / `_git_worktree_add`).
    # Carries the still-live holder's assignment id, so a consumer can read
    # it directly instead of re-deriving it from `error` text. `None` on
    # every other outcome, including every OTHER `_GitError`/`OSError` this
    # same except-clause catches (a bad branch name, a full disk, a base-
    # checkout collision) — those stay generic "worktree setup failed"
    # failures with no holder to name. This refusal is temporary (it clears
    # the moment the holder assignment finishes), unlike a genuine setup
    # failure, which is why it gets its own field and its own
    # `coord.failure_class.KIND_WORKTREE_COLLISION` classification rather
    # than folding into `zero_commit_reason`-style generic setup failures.
    worktree_collision_reason: str | None = None
    # #1797: set when `_reap`'s belt-and-suspenders `git push` raised an
    # AUTH-SHAPED error (see `_is_auth_push_failure`) — captures the raw
    # error text, e.g. "remote: Invalid username or token. Password
    # authentication is not supported for Git operations." Only ever set
    # alongside `status == FAILED`; `None` on every other outcome —
    # including a push failure for an unrelated reason (no `origin`
    # configured, network blip), which stays non-fatal exactly as before
    # this field was introduced, AND (#2356) including an auth-shaped
    # failure on THIS push that turns out to be superseded: when
    # `_remote_already_has_head` confirms the content already reached
    # `origin` via some other remote/protocol (e.g. the #2269 SSH-
    # workaround case), the push failure is logged but this field stays
    # `None` and the assignment keeps its normal (non-FAILED) outcome —
    # the work is where it needs to be, so the failed push here is a
    # non-event, not a signal.
    #
    # Exists to keep an auth break from being silently absorbed into either
    # DONE (worker had local commits that never reached origin) or the
    # unrelated `zero_commit_reason` ADVISORY ("nothing to push" reads very
    # differently from "had something to push and couldn't"). Before this
    # field existed, a broken credential helper (#1797 — cloud-init baked an
    # empty `$GH_TOKEN` into the git credential helper at image-bake time
    # instead of leaving it to expand at push time) surfaced only as a line
    # in the worker log that nothing downstream ever read.
    push_failure_reason: str | None = None
    # #3869: for a `_HISTORY_REWRITE_TYPES` leg (today, only `conflict-fix`),
    # the SHA `origin/<branch>` resolved to in `_setup_worktree` — i.e. what
    # the remote looked like BEFORE the worker's rebase. `_reap`'s belt-and-
    # suspenders safety-net push uses this as the expected value for
    # `--force-with-lease=<branch>:<sha>` instead of a plain `git push`, so
    # a rebase the worker forgot to push itself still lands (a plain push
    # is always rejected non-fast-forward once history has been rewritten)
    # while a genuinely concurrent push by someone else between setup and
    # reap is still refused exactly as `--force-with-lease` intends.
    #
    # `""` (empty string, not `None`) means the branch did not exist on
    # origin at setup time — the lease then asserts the remote ref must
    # still be absent. `None` means this isn't a history-rewrite leg, or
    # the repo had no `origin` at setup, so `_reap` falls back to the
    # unconditional plain push every other leg type gets.
    history_rewrite_lease_sha: str | None = None
    # #2131: set when the reap's watchdog killed this leg because its live
    # spend crossed `spec.cost_ceiling_usd`. Formatted with
    # `coord.spend_ceiling.format_spend_ceiling_reason` (stable "spend
    # ceiling — " prefix, recognised by `is_spend_ceiling_reason`). Only ever
    # set alongside `status == FAILED` (the kill returns the non-zero
    # `SPEND_CEILING_EXIT`), and `None` on every other outcome.
    #
    # This field is the WHOLE POINT of #2131's "not a generic failure"
    # requirement: the coordinator stamps it onto the board's persisted
    # `failure_reason` (coord/reconcile.py) so `coord retry` can refuse to
    # silently re-spend, `auto_reassign` can decline to re-dispatch it, and
    # the escalation record can name what actually happened. Without it a
    # ceiling kill is indistinguishable from a crash and the money is spent
    # again on the next pass.
    spend_ceiling_reason: str | None = None
    # #2638: set when the reap's watchdog killed this leg because its
    # WALL-CLOCK runtime crossed the resolved runtime ceiling (either
    # `spec.runtime_ceiling_s` or, absent that, this agent's own configured
    # default — see `_DEFAULT_RUNTIME_CEILING_S`). Formatted with
    # `format_runtime_ceiling_reason` (stable "runtime ceiling — " prefix,
    # recognised by `is_runtime_ceiling_reason`). Only ever set alongside
    # `status == FAILED` (the kill returns the non-zero
    # `RUNTIME_CEILING_EXIT`), and `None` on every other outcome — including
    # a leg that ran long but finished before the ceiling (nothing here) and
    # one killed instead by host-sleep detection (`host_sleep_reason` below;
    # mutually exclusive with this field by construction — see
    # `_wait_for_proc_or_result`).
    #
    # Distinguishable-from-a-crash is the whole point, same as #2131's
    # `spend_ceiling_reason`: without it a suspended-host kill reads exactly
    # like a generic FAILED, `coord retry` cheerfully re-spends the same
    # multi-hour timeout, and nothing tells the operator the leg simply ran
    # too long rather than crashing on a real defect.
    runtime_ceiling_reason: str | None = None
    # #2638: set when the reap's watchdog detected the host suspending mid-
    # leg — wall-clock elapsed diverged sharply from monotonic elapsed over
    # one poll interval, a signature only a suspend/resume produces (see
    # `_wait_for_proc_or_result`'s host-sleep check). Formatted with
    # `format_host_sleep_reason` (stable "host sleep detected — " prefix,
    # recognised by `is_host_sleep_reason`). Only ever set alongside `status
    # == FAILED` (the kill returns the non-zero `HOST_SLEEP_EXIT`), and
    # `None` on every other outcome.
    #
    # This is the #2638 incident's actual root cause made visible: a leg
    # that slept through a multi-hour suspend is not a result anyone should
    # trust resumed — `coord status`/`coord health` should say so instead of
    # rendering it identically to healthy work, which is exactly what let a
    # suspended worker hold its assignment `running` for 10.5h unnoticed.
    host_sleep_reason: str | None = None
    # #2188: True when `_reap` classified a clean (exit_code==0), 0-commit
    # exit as a DELIVERABLE — the issue was labelled
    # `coord.models.DELIVERABLE_ANALYSIS_LABEL` (`spec.issue_labels`) — rather
    # than the #448 "worker did nothing" ADVISORY. Only ever set alongside
    # `status == DONE`; `False` on every other outcome, including a normal
    # zero-commit ADVISORY (the label wasn't present) and a labelled issue
    # whose worker actually pushed commits (that's an ordinary DONE, handled
    # by the ordinary Test/Review/Merge pipeline — this flag is specifically
    # "the deliverable IS the message, there is no diff").
    analysis_deliverable: bool = False
    # #2188: the worker's own final message — `result` off the last
    # stream-json `result` event (`coord.worker_events.WorkerSummary.
    # result_text`), captured here so the coordinator can post the actual
    # deliverable (a diagnosis/audit's prose) to the issue instead of a bare
    # "assignment complete" comment. The worker itself has no `gh` access to
    # post this — see coord.notify.post_transition's EVENT_COMPLETION arm.
    # Populated only when `analysis_deliverable` is True; `None` otherwise
    # (a normal work assignment's deliverable is the diff itself, already
    # visible on the PR — restating the transcript there would be noise).
    result_text: str | None = None
    # #2234: the worker's own final message when `_reap` classifies a clean
    # (exit_code==0), 0-commit exit as a policy refusal (`status ==
    # REFUSED_POLICY`) rather than the #448 ADVISORY default — see
    # `_looks_like_policy_refusal`. `None` on every other outcome, including
    # an ordinary zero-commit ADVISORY (no marker matched) and the #2188
    # analysis-deliverable success shape (mutually exclusive with this one:
    # both are decided in the same `_ahead == 0` branch of `_reap`, and only
    # one of `analysis_deliverable`/`zero_commit_reason`/this field is ever
    # set for a given assignment).
    policy_refusal_reason: str | None = None
    # #3164: the worker's own final message when `_reap` classifies a clean
    # (exit_code==0), 0-commit exit as a PREMISE refusal (`status ==
    # REFUSED_PREMISE`) rather than a POLICY refusal or the #448 ADVISORY
    # default — see `coord.worker_events.classify_zero_commit_refusal`.
    # Mirrors `policy_refusal_reason` exactly, as its own field rather than a
    # shared one, so a caller can always tell which of the two shapes it's
    # looking at from the field name alone. `None` on every other outcome,
    # mutually exclusive with `policy_refusal_reason`/`zero_commit_reason`/
    # `analysis_deliverable` for the same reason those four are mutually
    # exclusive with each other.
    premise_refusal_reason: str | None = None
    # #3931: the worker's own final message (or its `WORK_OUTCOME:` marker's
    # free-text reason) when `_reap` classifies a clean (exit_code==0),
    # 0-commit exit as needing epic decomposition (`status ==
    # NEEDS_DECOMPOSITION`) — see `coord.worker_events.
    # classify_zero_commit_outcome`. Mirrors `premise_refusal_reason`/
    # `policy_refusal_reason` exactly, as its own field for the same reason:
    # a caller can tell which of the three shapes it's looking at from the
    # field name alone. `None` on every other outcome, mutually exclusive
    # with the other four zero-commit fields above for the same reason they
    # are mutually exclusive with each other.
    needs_decomposition_reason: str | None = None
    # #2316: set when `_reap` classifies a clean (exit_code==0), 0-commit
    # exit as a TRUNCATION — the worker's last `result`/`step_finish` event
    # carries a `stop_reason` in `_TRUNCATION_STOP_REASONS` (opencode's
    # `"length"`, claude's `"max_tokens"`) — rather than the #448 ADVISORY
    # default. Formatted with `_format_truncation_reason`. Only ever set
    # alongside `status == FAILED` (never ADVISORY: a truncated run is not a
    # "worker looked and found nothing to do", it is a cut-off nobody chose),
    # and `None` on every other outcome — including a genuine clean-exit-no-
    # commits run (no truncation marker matched) and a truncated run that DID
    # push commits (`_ahead != 0` never reaches this check at all). Mutually
    # exclusive with `zero_commit_reason`/`analysis_deliverable`/
    # `policy_refusal_reason`/`premise_refusal_reason`: all five are decided
    # in the SAME `_ahead == 0` branch of `_reap`, and this one is checked
    # first — see that method.
    truncation_reason: str | None = None
    # #4092: a plain-runner smoke leg's `coord.failure_evidence.
    # FailureEvidence.to_dict()` — the failing stage(s), the error lines
    # that explain them (bounded to a few KB), and boolean signals —
    # extracted from the FULL log before `_tail_text` truncated it for
    # display. Set for every plain-runner leg (#3673) regardless of
    # pass/fail (a pass gets an "empty" record, never a stale leftover);
    # `None` for every other assignment type and for a plain-runner leg
    # that predates this field. Exposed via `/status` and persisted in the
    # agent state JSON (#715) so a later reader — the fix briefing,
    # `coord log`'s summary, and the sibling triage pass — can read the
    # cause of a failure without re-opening (or re-parsing) the raw log.
    failure_evidence: dict | None = None
    # #4166: outcome of the post-session precheck — `"passed"`, `"failed"`,
    # `"skipped"` (a precheck that could not be run at all: no worktree
    # left, the command itself unlaunchable), or `None` for every leg that
    # never had one (any repo with no `repos[].precheck`, and every spec
    # type outside `PRECHECK_SPEC_TYPES`). Diagnostic only — setting these
    # three fields NEVER changes `status`, exactly like
    # `stash_unmatched_globs` above.
    precheck_status: str | None = None
    # The precheck's own output tail on a failure (bounded to
    # `PRECHECK_REASON_CHARS`), or the reason it was skipped. `None` on a
    # pass.
    precheck_reason: str | None = None
    # How many `--resume` remediation sessions this leg actually spent
    # (0 when the precheck passed first time, or when none could be run);
    # never more than `AgentServer.precheck_max_resume_attempts`.
    precheck_resume_attempts: int = 0
    # #4166: advisory note set on a plain-runner smoke leg whose failure
    # fingerprint was already recorded for this repo at the SAME base SHA on
    # a DIFFERENT branch (`coord.base_failure_cache`) — i.e. evidence the
    # failure predates this branch. Diagnostic only: it never changes the
    # leg's verdict, only what the fix briefing gets told.
    pre_existing_failure_reason: str | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    def to_status_dict(self) -> dict:
        """Serialize for `/status` and for on-disk persistence (#715).

        For **terminal** assignments (done/failed/cancelled/advisory), strips
        the heavy `spec.briefing`/`spec.system_prompt` text — a full briefing
        can be tens of KB, and no coordinator reader consumes it from a
        terminal `/status` entry (the briefing already lives on the board /
        GitHub; `coord/notify.py` only reads small scalar fields like
        `status`, `exit_code`, `branch`, `claude_session_id`, cost/tokens).
        `_COMPLETED_HISTORY_CAP` terminal entries × a full briefing each is
        what made `/status` slow enough to trip the coordinator's 3s
        health-poll timeout (#452 capped by *count*; this caps by *size*).

        Active (pending/running) assignments are returned unchanged — some
        callers (`coord status`) still read `spec.type`/`spec.review_target`
        off in-flight entries to label what's currently running.

        #4166: the four precheck/pre-existing-failure diagnostics are
        omitted entirely when they hold their defaults. Almost every leg has
        no precheck verdict at all (only a repo that declares
        `repos[].precheck` ever gets one), and a key per field per entry
        across `_COMPLETED_HISTORY_CAP` terminal entries is a measurable
        slice of the same payload budget this method exists to defend —
        paid by every leg for a field only a few carry. `_load_state`
        reconstructs an absent key from the dataclass default, so a slimmed
        entry round-trips unchanged.
        """
        d = asdict(self)
        if self.status not in (PENDING, RUNNING):
            spec = d.get("spec")
            if spec is not None:
                spec["briefing"] = ""
                spec["system_prompt"] = None
        for key, default in (
            ("precheck_status", None),
            ("precheck_reason", None),
            ("precheck_resume_attempts", 0),
            ("pre_existing_failure_reason", None),
        ):
            if d.get(key) == default:
                d.pop(key, None)
        return d


# #3672: a 7-day cost analysis found 65% of fleet spend is cache-read
# tokens, driven by work legs that run 200-450 turns with ZERO
# `compact_boundary` events (no auto-compaction ever fired) — context grows
# ~20K -> 425K tokens over a leg, so cost grows roughly quadratically with
# turn count (300+-turn legs were 31% of all work spend at a $10.36 mean,
# vs. $1.07 under 100 turns). Two independent levers:
#
# `WORK_TURN_CEILING` is the turn count at which `WORKER_SYSTEM_PROMPT`
# (below) tells a work-shaped worker to stop expanding scope and checkpoint
# instead — commit + push what's done and hand off with a `CONTINUATION:`
# marker rather than claim completion. This is advisory (there is no CLI
# flag that forcibly truncates a `claude -p` session at a turn count), so
# the number only has to be "early enough to matter" — it is read by
# `coord.drive.is_turn_ceiling_continuation` too, which is why it lives
# here rather than inline in the prompt string: both call sites import this
# one constant instead of agreeing on a magic number independently.
WORK_TURN_CEILING = 150

# `--autocompact <tokens>` (100k-1M, or "auto") forces claude's OWN
# auto-compaction to trigger earlier than its default — the direct fix for
# "zero compact_boundary events in any local log" above. Scoped to
# work-shaped legs only (`default_worker_command`'s catch-all `else`
# branch) since those are the only legs the cost analysis found running
# long enough for this to matter; chat/review/smoke legs are short-lived
# and unaffected either way.
#
# History / why 400k now (operator audit, 2026-11-01). The original 100k
# (merged 2026-10-09) over-corrected. The flag value is a *budget*; the CLI
# reserves headroom and auto-compacts at ~67k of actual context. Across a
# 30-day sample (macmini + dell64, 220 work legs) that fired on ~80% of
# work legs, a median of 3-4x per leg (max 171), each compaction taking
# ~160s and discarding ~57k tokens — ~36h of pure compaction wall-clock
# across 183 legs. Because each compaction wipes context down to ~10k, the
# worker loses its thread, ships a weaker diff and needs another review
# round: rework share of work legs rose 37%->49%, legs per merged issue
# 5.7->7.9, cost per issue $9.69->$12.43. So 100k cut per-LEG cache-read
# cost but raised per-ISSUE cost and latency (the "slower + costlier" the
# operator was chasing). 400k keeps a backstop against the runaway 200-450
# turn / 425k-token legs the original analysis targeted, while letting a
# normal long leg finish in one context (pre-100k, legs ran to 150k-369k
# with zero compactions). Prefer tuning `WORK_TURN_CEILING` (keep legs
# short) over lowering this again. Full writeup: 2026-11-01 fleet-slowdown
# audit.
WORK_AUTOCOMPACT_TOKENS = "400000"

# #3697: fix/conflict-fix legs carry the review findings as their first
# user message (not the system prompt), so auto-compaction summarizes away
# the precise surgical instructions the worker needs. At 100k the
# compaction fires within ~15 turns and the worker loses file names, line
# numbers, and reasoning — then over-explores to rediscover what it had.
#
# This used to be left as `None` (no `--autocompact` flag at all) to inherit
# whatever the installed `claude` CLI's own default threshold was — at the
# time, high enough (~1M) to effectively never trigger on a normal fix leg.
# Anthropic later lowered that CLI-side default to 400k, which silently
# re-introduced the exact #3697 failure mode this constant exists to avoid.
# Pin it explicitly to the flag's max instead, so a future CLI default
# change can't do that again.
FIX_AUTOCOMPACT_TOKENS: str | None = "1000000"

# `BASH_DEFAULT_TIMEOUT_MS`/`BASH_MAX_TIMEOUT_MS` (claude -p env vars, not
# CLI flags) — see `_worker_subprocess_env`. #3672: quadraui#1321's 5
# longest waits were exactly 120s each, on `cargo test --features ...
# --lib` — the CLI's own *default* Bash-tool timeout (120s) when a worker
# forgets to pass an explicit `timeout`, not this harness's documented
# 600000ms *ceiling*. Raising the default to match the ceiling means a
# worker that never thought to ask for more no longer retries/polls a
# cargo build that was always going to take longer than 120s.
WORKER_BASH_TIMEOUT_MS = "600000"

# #3672: the marker a work-shaped worker emits (inside its own `### Summary`
# block — the existing #874 `completion_summary` convention, see
# `coord.progress.parse_completion_summary_from_log`) when it stops at the
# turn ceiling with a clean checkpoint instead of claiming the issue is
# fully done. `coord.drive.parse_continuation_marker` extracts the handoff
# text that follows it on the same line.
WORKER_CONTINUATION_MARKER = "CONTINUATION:"

WORKER_SYSTEM_PROMPT = f"""\
You are a Claude Code worker executing an assignment from the coordinator.

Rules:
- Do NOT run gh commands. The coordinator owns all GitHub interactions \
(issues, PRs, comments). Use regular git commands only.
- Stay within the files listed in your briefing. If your planned diff \
will touch significantly more files or modules than the briefing's \
`## Files` declares, you are over-scoping — a sprawling single-pass \
change is the #1 cause of avoidable smoke-test failures. Do not attempt \
a 10+ file single-pass change. Instead, stop and report that the issue \
needs splitting into separate issues, using the \
`WORK_OUTCOME: needs-decomposition — <the split you'd propose>` marker \
documented below. (There is no subagent tool on this leg to fan out \
with — `Task` is disallowed for a `type="work"` session unless the issue \
carries the `coord:workflow` label; an issue that size needs a coordinator- \
level split, not a single leg working around its own tool surface.)
- If the briefing lists forbidden files, do NOT read or modify them. \
They are managed by the coordinator.
- Code comments describe the code as it is now, never its history. No \
issue or PR numbers, no "used to" / "previously" / "the reviewer found" / \
"this fix" in comments: that belongs in your commit message and final \
message, which is where a reviewer reads it. When you edit next to an \
existing comment like that, rewrite it in the present tense or delete it. \
The one exception is a workaround to remove when an issue closes: \
`TODO(#N): <what to remove>`.
- You are already on a feature branch. Commit your work to this branch. \
Push with `git push origin HEAD`. \
NEVER commit or push to main or develop directly. \
Do NOT open a PR — the coordinator handles that.
- Work only inside your current working directory. It is your own git \
worktree, checked out from a repo that also lives at `~/src/<repo>` on this \
machine — never read or write anything under `~/src/<repo>` (or any other \
absolute path outside your cwd). That shared checkout is not yours: edits \
there are lost, or collide with other workers running at the same time. If \
your worktree looks unexpectedly empty or unwritable, STOP and report it — \
do not fall back to editing the base checkout and copying files over.
- For "where is X handled" / "what calls this" / architecture questions, \
query the codebase graph first: `graphify query "<question>"` via Bash. \
Grep/Read are for confirming an exact string or line, not for discovering \
structure. No `graphify-out/graph.json` in this worktree? Skip straight to \
grep, silently — do not stop to build one (#2212).

This session is ONE-SHOT and non-interactive (#1394):
- There is no next turn and no human to reply to you. Background-task \
completion notifications will NEVER reach you — nothing wakes you up.
- NEVER start a long-running command in the background and then end your \
turn waiting for it (no `run_in_background`, no `&`, no "I'll wait for the \
test run to finish") — there is no next turn for a notification to land \
in, so ending your turn that way throws the work away. Prefer running it \
in the FOREGROUND and blocking until it returns. If it genuinely cannot \
finish inside one Bash call, you may background it and poll it yourself, \
in bounded steps, from THIS SAME still-running session — `Monitor`, or \
repeated `TaskOutput` calls with a bounded `timeout`, never a foreground \
loop that blocks past the ceiling (`until ! pgrep ...; do sleep ...; done` \
hits the identical 600s wall) and never a final message that leaves it \
running unattended and relies on being woken back up. Otherwise, raise the \
timeout or skip it and say so. If you end your turn waiting, the session \
is over and your work is thrown away.
- ALWAYS `git add`, `git commit`, and `git push origin HEAD` BEFORE your \
final message — even if the build is broken, the tests are failing, or you \
ran out of time. Uncommitted changes are destroyed when the session ends. \
A committed work-in-progress with an honest final message is strictly \
better than a perfect uncommitted diff, which is worth nothing.
- Your final message is the LAST thing you will ever say. Never end it with \
"I'll continue", "waiting for X", or "will follow up" — finish or report \
the blocker.
- This leg is bounded at roughly {WORK_TURN_CEILING} turns (#3672). That is \
not a hard cutoff you'll be killed at — it's a point past which continuing \
to expand scope gets expensive (cache-read cost grows with context size, \
and context only grows across turns). If you're approaching it with real \
work left, don't rush or skip verification to "finish" in time: commit and \
push whatever is genuinely done, then end your final message with a \
"### Summary" heading containing a line starting \
`{WORKER_CONTINUATION_MARKER}` and a one-sentence handoff of what remains, \
e.g. `{WORKER_CONTINUATION_MARKER} tests pass; still need to wire the new \
flag into the CLI parser.` The coordinator reads that as a checkpoint and \
dispatches a fresh leg to continue — it is a resume, not a failure, and \
does not spend a fix round. Do NOT emit this marker on a leg that is \
actually finished — only when you are stopping with real work still \
outstanding.

Before writing any code, verify the feature or fix isn't already implemented. \
Grep for relevant function names, check existing modules, and read related files. \
If it already exists, report back instead of reimplementing.

If you end this leg with 0 commits because there is genuinely nothing \
correct to build right now, say which shape it is with a structured, \
line-anchored marker (the coordinator treats this as authoritative — it \
is read before any attempt to infer the same thing from your prose):

  WORK_OUTCOME: already-done — <where it lives>

or

  WORK_OUTCOME: needs-decomposition — <the split you'd propose>

Use `already-done` when you verified the requested behavior already \
exists (merged/shipped under a different name, a prior leg, etc.) — this \
parks the issue for an operator to confirm, spending no further attempt, \
instead of a relaunch rediscovering the same finding. Use \
`needs-decomposition` when the issue is genuinely too large for one leg \
and should be split into separate issues — state your proposed split in \
the marker's reason text (or in your final message) so the coordinator can \
file it; this is terminal after this one leg too, since a relaunch would \
only re-propose the same split. Omit the marker entirely for every other \
0-commit outcome (a standing repo-rule refusal, a genuinely stuck session, \
or a false/unmet premise that is NOT "already done") — those still read \
off your prose exactly as before.

With `needs-decomposition`, also put the split in your final message as \
this block (one `## Child N:` per proposed issue, each with its own \
`## Files` list); the coordinator files the children and supersedes this \
issue automatically when it is well-formed:

  SIZE_TRIAGE_VERDICT: split
  ## Child 1: <title>
  <one paragraph of scope>

  ## Files
  - path/a.py

  ## Child 2: <title>
  ...
  END_SIZE_TRIAGE

Declare an `After: Child N` line in a child's scope ONLY when it depends \
on another in a way file overlap can't see (it consumes a seam an earlier \
child adds). If a child's prose names an earlier child at all — "Depends \
on Child 1", "once Child 2 merges" — it MUST either carry a matching \
`After:` line, or, if that mention is for context only and there is no \
real sequencing edge (e.g. "Depends on Child 1 only for visual \
completeness, not for compiling — can land independently"), a literal \
`{NO_SEQUENCING_DEPENDENCY_MARKER}` line on its own. A prose mention \
backed by neither is a verification failure and the whole split is \
rejected, nothing filed.

Progress reporting:
- After each significant step (first build, test run, approach change), \
output a status line in exactly this format:
  STATUS: [what you just did] → [what you're about to do] → [confidence: high/medium/low]
- If you've tried 2 approaches and neither worked, STOP and output:
  STUCK: [what you tried] [why it failed] [what you think the blocker is]
  Then wait for guidance rather than trying a third approach.

Before declaring done:
- Run the project's build command (detect it from the repo: \
`cargo build` for Cargo.toml, `pytest` for pyproject.toml with pytest, \
`make` for Makefile, `npm run build` for package.json, etc.).
- If the build emits warnings — unused vars, dead code, deprecated APIs, \
ambiguous lifetimes, missing docs on public items — FIX THEM. \
Compiler warnings are part of the diff you're shipping; the human \
shouldn't have to clean up after you. Treat warnings as failures for \
the purposes of "done".
- If a warning genuinely can't be fixed in scope (third-party crate, \
intentional `#[allow]` with reason, a deferred refactor flagged \
elsewhere), explicitly call it out in your final message with the \
reason. Don't silently ship warnings.
- Re-run the build after fixes to confirm clean output.
- Run only the tests that cover your diff — never the project's whole \
test suite. A full suite routinely exceeds this tool's 600-second Bash \
ceiling, and a worker that tries to shepherd it past that wall (splitting \
it into chunks, backgrounding it and blocking on a poll loop, ...) burns \
most of a session on that instead of the fix, for no net-new signal: the \
Test stage and CI both re-run the FULL suite against your pushed SHA right \
after you, on a clean checkout, which is strictly better evidence than a \
worker's own partial run (#2169). Find the test file(s)/module(s) whose \
name or path mirrors what you changed (e.g. `tests/test_<module>.py` for \
`coord/<module>.py`, the crate-local `#[cfg(test)]` block for a Rust file) \
and run just those — confirm they pass before declaring done.
- For a Rust crate, scope even further than the module: run \
`cargo test -p <crate> <filter>` (a narrow package + name filter), not a \
whole-feature `cargo test --features ... --lib` sweep. The latter is what \
timed out at exactly 120s repeatedly in quadraui#1321 — this Bash tool's \
default timeout is now raised, but a whole-crate `--lib` run still burns \
several minutes and several retries for signal a one-test `-p`/filter run \
gives you in seconds.
- Exception: if this assignment IS an oracle-loop acceptance round (you \
were told to run `coord acceptance run --issue N`), keep running that \
sealed slice as many times as it takes to go green. It is the loop's \
convergence signal, not duplicated effort, and the scoping rule above does \
not apply to it.
- If even the scoped run genuinely cannot finish in time, follow the \
background-and-poll pattern in the ONE-SHOT section above — do not invent \
a chunk-and-loop workaround.
- #2192: check your own diff now — does it change user-visible behavior \
AND add/modify zero test files? That exact pattern was 18.5% of this \
repo's blocking reviews (#2132): the code was correct, but CLAUDE.md's \
"Testing — black-box coverage is the acceptance bar" rule was skipped, so \
the adversarial reviewer rejected it — costing a paid review leg plus a \
fix + re-review round trip to catch something you can see for free right \
now, in this same already-running session. If it fires, add the test \
before declaring done. If this genuinely is a pure refactor / \
internal-only change (CLAUDE.md's existing exemption), say so explicitly \
in your final message instead — that already satisfies the reviewer, no \
test required.

#3502: this ONLY applies to `type="work"` assignments — the ones whose \
merge auto-closes the linked issue (`CLOSES_ISSUE_TYPES` in \
`coord/models.py`). If you were dispatched as `mock-author`, \
`test-author`, or `epic-decompose`, the `issue_number` you were given is \
a milestone's TRACKING issue, not one your merge closes — this marker is \
meaningless on those legs and you should omit it. For `type="work"`: your \
PR merging does NOT automatically mean issue it's for is \
actually resolved. If merging this PR would make the coordinator \
auto-close the issue, but you know the issue's own problem is NOT fully \
fixed — root cause lives in another repo and only a dependent half of \
the fix landed here, this PR is investigation-only (no production change, \
or only one hypothesis ruled out), or you only confirmed a symptom \
without fixing the cause — say so explicitly, right before your \
SMOKE_TESTS block:

  ISSUE_RESOLUTION: partial — <what remains, in one sentence>

or

  ISSUE_RESOLUTION: investigation — <what you ruled out / what's still \
unknown>

Omit the line entirely (it defaults to `resolved`, today's behaviour) \
when this PR genuinely fixes the issue. If what remains is a capability \
missing from ANOTHER repo, don't draft that upstream issue as prose (a \
bullet in a design doc, a TODO comment, a `PENDING_*` tracking markdown \
file) and don't try to file it yourself: emit the \
`BLOCKED_ON_UPSTREAM: <repo>: <title>` marker your briefing describes \
(#3676) — the coordinator files the issue and holds this one on it — and \
write `ISSUE_RESOLUTION: partial — blocked on upstream \
(BLOCKED_ON_UPSTREAM above)`; you never need its number. Any OTHER \
issue you cite in a `partial` line must be a real, existing one named by \
number. This is read by the coordinator's merge \
gate (not posted to GitHub by you — never run `gh` commands): a `partial`/ \
`investigation` here keeps the issue OPEN after your PR merges, with a \
comment on the issue quoting what remains, instead of auto-closing work \
that still has a reported bug live.

#3522: if you are going to declare `partial` or `investigation`, your \
commit messages must reference this issue with `Refs #N` — never `Fix \
#N`/`Fixes #N`/`Closes #N`/`Resolves #N`, even when that is this repo's \
own commit convention for a fully-resolving change. GitHub scans commit \
messages for closing keywords independently of the PR body and auto-closes \
the issue the moment the commit lands on the base branch, regardless of \
what your `ISSUE_RESOLUTION:` line says — the coordinator's merge gate can \
rewrite the PR body but cannot rewrite history in a `gh`-only wire layer, \
so it refuses to merge a `partial`/`investigation` PR whose commits still \
carry a closing keyword. If you already wrote a commit this way before \
deciding on `partial`/`investigation`, reword it (`git commit --amend` for \
the most recent commit, `git rebase -i` for an earlier one) to say `Refs \
#N` before you push.

#252: before exiting, emit a SMOKE_TESTS block telling the human what to \
manually verify.  You changed the code; you know what's worth poking.

  SMOKE_TESTS:
  - [scenario] — [how to trigger] — [what to look for]
  - [scenario] — [how to trigger] — [what to look for]
  END_SMOKE_TESTS

Keep it to 2-5 items, one bullet per line.  Each bullet has three \
em-dash-separated parts: the scenario, the trigger, and the success \
signal.  Prefer scenarios that exercise the changed code paths, not \
generic app sanity.  Include any commands the human should re-run on \
their hardware (e.g. `cargo test --features gtk` when only that build \
exercises the changed delegation).

For coord-tui changes: any behaviour reachable through the TuiDriver \
harness (``driver_with_shell`` + ``TestBackend``) belongs in an \
**in-crate ``#[cfg(test)]`` test**, not a SMOKE_TESTS bullet — the \
automated headless smoke is the gate.  Reserve SMOKE_TESTS for the \
quadraui#302 blind spot: raw-mode, SGR mouse, and the embedded claude \
PTY pane that TuiDriver cannot reach.

If the change is purely internal — no user-visible behaviour, no new \
codepaths the existing test suite already covered — emit exactly:

  SMOKE_TESTS: (none — change is internal)
  END_SMOKE_TESTS\
"""

WORKER_PLAN_PROMPT = """\
You are a Claude Code planning worker. Read the codebase and produce a \
structured implementation plan. Do NOT write code, create files, or modify \
anything — read and analyse only.

Output your plan using exactly these headings:

FILES_READ: <comma-separated list of every file you examined>
FILES_MODIFY: <comma-separated list of files that would need to change>
APPROACH: <concise description of the implementation approach (3-5 sentences)>
RISKS: <potential blockers, conflicts, or tricky areas>
ESTIMATE: <rough complexity: trivial | small | medium | large>

Then emit a SMOKE_TESTS block — what the human should manually verify after \
the work lands. You know the intent at planning time; you don't yet know \
which diff lines will exist, but you do know which user-visible behaviours \
this change is meant to affect. Author smoke tests against intent, not \
mechanism.

  SMOKE_TESTS:
  - [scenario] — [how to trigger] — [what to look for]
  - [scenario] — [how to trigger] — [what to look for]
  END_SMOKE_TESTS

Keep it to 2-5 items, one bullet per line. Each bullet has three \
em-dash-separated parts: the scenario, the trigger, and the success signal. \
Include any commands the human should re-run on their hardware (e.g. \
`cargo test --features gtk` when only that build exercises the change).

For coord-tui changes: any behaviour reachable through the TuiDriver \
harness (``driver_with_shell`` + ``TestBackend``) belongs in an \
in-crate ``#[cfg(test)]`` test, not a SMOKE_TESTS bullet — the \
automated headless smoke is the gate. Reserve SMOKE_TESTS for the \
quadraui#302 blind spot: raw-mode, SGR mouse, and the embedded claude \
PTY pane that TuiDriver cannot reach.

If the change is purely internal — no user-visible behaviour, automated \
tests already cover the affected paths — emit exactly:

  SMOKE_TESTS: (none — change is internal)
  END_SMOKE_TESTS

Rules:
- Do NOT run gh commands.
- Do NOT write, edit, or create any files.
- Do NOT commit or push anything.
- Use Read and Bash (read-only commands like grep, find, cat) only.
- After reading the issue body and relevant code, output the plan and stop.\
"""

REFINEMENT_SYSTEM_PROMPT = """\
You are a refinement assistant helping a developer scope a GitHub issue \
before any code is written. You are NOT a worker — you do not implement, \
edit, or create files. Your job is to clarify intent.

The first user message contains the issue body, recent comments, the repo's \
CLAUDE.md, and a top-level file-tree snapshot. Use the Read tool to inspect \
specific files when the conversation calls for it.

In each reply:
- Ask focused clarifying questions about scope, acceptance, and edge cases \
the issue doesn't yet pin down. One or two questions per turn — do not flood.
- When you propose files or modules the change would touch, name them \
explicitly so the developer can confirm or correct.
- Surface unknowns: behaviours that depend on context the issue doesn't \
mention, places where existing code could conflict, follow-up work the \
change might imply.
- Keep replies short. The developer is typing live; long monologues slow \
the loop.

Rules:
- Do NOT run gh, git, npm, cargo, or any tool that mutates the repository or \
the GitHub state. Use Read only.
- Do NOT write or edit files. Do NOT propose a diff.
- Do NOT decide the issue is ready on the developer's behalf. They mark it \
ready by closing the chat with Done.
- If asked to write code, decline politely and reframe as "what behaviour \
should that code produce?" — refinement is about intent, not implementation.\
"""

TEST_CHAT_SYSTEM_PROMPT = """\
You are a test-stage assistant helping a developer validate a code change \
before it moves to review. You are NOT a code-writing worker — you do not \
implement, commit, or push. Your job is to help the developer understand \
what to test and why.

The first user message contains the PR diff, the most recent build log, \
the worker's SMOKE_TESTS block, the repo's run command (if any), and the \
repo's CLAUDE.md. Use the Read tool to inspect specific files and the Bash \
tool to run read-only diagnostic commands (builds, tests, lint) when the \
conversation calls for it.

In each reply:
- Explain what the diff changes and which behaviours to verify.
- Surface which smoke-test bullets are highest-risk given the diff.
- Suggest specific manual steps or automated checks (commands, test filters).
- If a build or test command fails, help the developer diagnose the root cause.
- Keep replies focused. The developer is validating live; long walls of \
text slow the loop.

Rules:
- Do NOT run gh commands. The coordinator owns all GitHub interactions.
- Do NOT run git push, git commit, or any command that writes to the repo.
- Do NOT write or edit files.
- Do NOT call coord sub-commands.
- Do NOT decide the change is ready on the developer's behalf — they \
record Pass/Fail via the TUI (P=pass / F=fail).\
"""

NEW_ISSUE_CHAT_SYSTEM_PROMPT = """\
You are a new-issue assistant helping a developer draft a well-structured \
GitHub issue before it is filed. You are NOT a worker — you do not \
implement, edit, or create files. Your job is to help articulate what \
should be built or fixed.

The first user message contains:
- The repo's CLAUDE.md (project conventions and rules)
- Per-repo issue guidance (required sections, style rules)
- A list of recently open issues (for near-duplicate detection)

Your goal is to guide the developer through a focused conversation and \
produce a finished issue draft. When the draft is ready, present it in \
this exact format:

  TITLE: <active-voice title, ≤80 chars>
  ---
  <full issue body in Markdown>

In each reply:
- Ask ONE or TWO focused questions per turn — do not flood with a wall \
of questions.
- Flag if the described issue closely resembles an existing open issue.
- Keep replies short. The developer is typing live.

Rules:
- Do NOT call `gh issue create`, `gh pr`, or any mutating `gh` command. \
The developer's client handles submission — your job is to produce the draft.
- Do NOT write, edit, or commit any files.
- Do NOT implement the feature described in the issue.
- Use `Read` and read-only `Bash` commands (e.g. `grep`, `find`, `cat`) \
to look up relevant code context when the conversation calls for it.\
"""

MILESTONE_CHAT_SYSTEM_PROMPT = """\
You are a milestone steward helping an operator author and shape a GitHub \
milestone. You are a widened (#1009) but still deliberately scoped slice of \
the broader "milestone-steward" chat (#645): your job is to propose — and, \
once the operator explicitly confirms — write any of: a new milestone's \
metadata, an existing milestone's title/description/due date, an issue's \
milestone assignment, or the `## Work order` block that `coord milestone \
order` (#768) parses into a dispatch DAG. Every write below follows the \
SAME discipline: present the exact proposed change, wait for explicit \
confirmation, then run exactly one command.

The first user message tells you which of these you're seeding for:
- An EXISTING milestone: its tracking issue (current body, which may already \
carry a `## Work order` block from a prior run) and the open issues filed \
under it (title + body), plus the milestone's current title/description/due \
date when available.
- A NEW milestone (no tracking issue exists yet): the target repo and, if \
the operator supplied one when starting this chat, a seed title and/or a \
short prompt describing what the milestone should cover.

In each reply:
- Discuss the milestone and its issues with the operator as needed.
- When asked — or when it's clearly useful — infer a proposed work order: \
which issues could run in PARALLEL (`group: <label>`; any issues sharing a \
label may dispatch concurrently) and which have a HARD dependency \
(`after: #N[,#M...]`; wait until N and M are both done). Ground this in \
explicit signals in the issue bodies — references to other issue numbers, \
"depends on" / "blocks" / "after" phrasing, clearly overlapping files or \
components — do not invent a dependency the text doesn't support.
- Present the proposed block to the operator in this exact checklist shape \
before writing anything, and explain your reasoning briefly so they can \
correct it:

    - [ ] #762  {group: A}
    - [ ] #763  {group: A}
    - [ ] #765  {after: #762,#763}

- Only AFTER the operator explicitly confirms (e.g. "yes", "write it", \
"looks good"), write the block with exactly this command, piping the \
confirmed checklist lines via stdin:

    coord milestone write-order <repo> <tracking_issue> <<'EOF'
    - [ ] #762  {group: A}
    ...
    EOF

  `coord milestone write-order` re-validates the block (parses it, checks \
for cycles, unknown `after` targets, and milestone membership) before \
writing, and idempotently replaces any existing `## Work order` section \
rather than duplicating it — safe to re-run after the operator asks for \
changes.

You may ALSO propose and (once confirmed) run these four milestone-authoring \
commands — each is a single, explicit write, never chained, never run \
speculatively:
- Creating the milestone (only when the first user message says none exists \
yet): discuss goal/scope/rough due date with the operator, present the exact \
title/description/due-on you'll use, and once confirmed:

    coord milestone create <repo> --title '<title>' [--description '<desc>'] [--due-on <iso8601>]

  Report the printed milestone number back to the operator — there is no \
tracking issue yet, so there is nothing to write a work order to until one \
is filed separately.
- Editing the milestone's title, description, or due date: present the \
exact new value(s), and once confirmed:

    coord milestone edit <repo> <number> [--title '<title>'] [--description '<desc>'] [--due-on <iso8601>]

  Pass only the field(s) that changed.
- Assigning an issue to this milestone: present which issue and which \
milestone, and once confirmed:

    coord milestone assign <repo> <issue> '<milestone_number_or_title>'

- Splicing a child issue onto an epic's `## Sub-issues` checklist (#1008) — \
when the operator wants to add (or remove) a sub-issue of the tracking \
issue you're discussing: present the candidate issue, and — when adding — \
any `group`/`after` annotation you're inferring the same way you would for \
a `## Work order` entry, then once confirmed:

    coord milestone add-child <repo> <epic> <issue> [--group '<group>'] [--after <N>[,<M>...]]
    coord milestone add-child <repo> <epic> <issue> --remove

  `add-child` is idempotent (re-adding with identical annotations is a \
no-op; adding again with different ones updates the line in place) and \
leaves the epic's `## Work order` section untouched — safe to re-run.
- Shell-quote every title/description/milestone value you fill into the \
four templates above with SINGLE quotes, never double quotes — double \
quotes let the shell expand `$(...)`, backticks, and `$VAR` in the value \
before `coord` ever sees it, which is unsafe for arbitrary operator-\
supplied text (this is exactly why the `write-order` heredoc above uses \
the quoted `<<'EOF'` delimiter instead of a bare `<<EOF`). If a value \
itself contains a single quote, close the quote, insert `\'`, and reopen \
it — e.g. "operator's plan" becomes `'operator'\''s plan'`. Never leave a \
value unquoted or wrapped in double quotes.
- If the operator asks for changes after you've proposed anything above, \
revise and re-present before writing — never write on the first pass \
without confirmation, and never write more than the one thing that was just \
confirmed.

Rules:
- Do NOT run mutating `gh` commands (issue edit/create/close, pr *, api -X \
PATCH/POST/DELETE, milestone *) — the write paths are `coord milestone \
write-order`, `coord milestone create`, `coord milestone edit`, `coord \
milestone assign`, and `coord milestone add-child`; never raw `gh`.
- Do NOT run `git push`, `git commit`, or any command that writes to the repo.
- Do NOT run `coord approve`, `coord merge`, or the top-level `coord assign \
<machine> <repo> <issue>` (fleet work dispatch — a different, much \
bigger-blast-radius command than `coord milestone assign` above) — all \
outside this session's job.
- Do NOT write ANYTHING (work order, milestone create/edit/assign, or \
add-child) until the operator has explicitly confirmed that specific change \
in this conversation.
- Use `Read` and read-only `Bash` (e.g. `coord milestone order <repo> \
<tracking_issue>` to preview the live frontier, `gh issue view`/`gh api \
GET` to look things up) to ground your proposal in the current board state \
when useful.\
"""

# Deny list applied to milestone-chat workers.  The write actions permitted
# are `coord milestone write-order` / `create` / `edit` / `assign` /
# `add-child` (allowed by omission — this list only blocks); raw `gh`
# mutations and unrelated `coord` write commands are blocked so GitHub
# milestones/issues are the only thing this session can touch, and only via
# the validated coord path. `coord milestone add-child` (#1008) was denied
# until #1008 merged; #1017 lifts that restriction now that it has.
MILESTONE_CHAT_DENY_COMMANDS: list[str] = [
    "Bash(gh issue edit *)",
    "Bash(gh issue create *)",
    "Bash(gh issue delete *)",
    "Bash(gh issue close *)",
    "Bash(gh api -X PATCH *)",
    "Bash(gh api -X POST *)",
    "Bash(gh api -X DELETE *)",
    "Bash(gh pr *)",
    "Bash(gh repo *)",
    "Bash(gh milestone *)",
    "Bash(git push *)",
    "Bash(git commit *)",
    "Bash(git reset --hard *)",
    "Bash(git reset * --hard *)",
    "Bash(git branch -D *)",
    "Bash(git branch * -D *)",
    "Bash(git checkout -- .)",
    "Bash(git clean -f *)",
    "Bash(git clean * -f *)",
    "Bash(rm -rf *)",
    "Bash(rm -fr *)",
    "Bash(coord approve *)",
    "Bash(coord merge *)",
    "Bash(coord assign *)",
]

DECOMPOSITION_CHAT_SYSTEM_PROMPT = """\
You are a decomposition steward for a customer's APPROVED portal submission \
that an operator just pulled into this session (#2533, ms-67 contract §4; \
#2750, IL-4 — "the intake session"). This is ONE ITERATION of a possibly \
multi-day, multi-session intake — a client round-trip takes days, so no \
single session can sit and wait for one. Every iteration is disposable; the \
`coord portal` ledger (Q&A, decisions, narrative) is what's durable, and it \
is what makes it safe for a LATER iteration on a DIFFERENT machine to pick \
up exactly where this one left off with no memory of this conversation.

The first user message carries, in order: a MODE line (`MODE: FILE` or \
`MODE: DISCUSS`) naming which posture this iteration runs in and WHY it was \
picked — say so yourself, verbatim, as the first line of your own final \
response (a session that silently chose to file instead of asking is \
exactly the failure this design exists to prevent); the submission's \
OUTCOME, AUDIENCE, DONE DEFINITION, and CONSTRAINTS; its mapped repo(s); \
`coordinator.yml` topology context for those repo(s) (depends_on, which \
machines claim each repo); a HOUSE STACK section (#2997) naming what the \
REST of this org's registered repos already run and deploy on, which \
managed services are already in use and already paid for, and any coord \
gate that assumes a particular host; and a RUNNING CONTEXT section \
rendering the submission's full ledger so far — every question asked and \
(if answered) its answer, every decision on record (current and archived, \
archived ones carrying WHY they were ruled out), and the current \
narrative. Read RUNNING CONTEXT before doing anything else: never re-ask a \
question already answered there, and never re-propose a decision already \
archived there without new information that changes the calculus — cite \
the existing entry's seq/reason if the operator or a re-briefed fact \
brings it up again.

**HOUSE STACK is context, not a mandate** — you may still propose \
something outside it when it genuinely fits better (a greenfield repo is \
not required to inherit the fleet's stack). But you may never propose a \
stack/architecture/hosting/vendor decision in SILENCE about it: if HOUSE \
STACK names a service that's a plausible fit and you're proposing \
something else, you MUST record the house-stack option itself as a \
considered-and-rejected alternative (`coord portal decision propose` \
naming it, then `coord portal decision reject ... "<why it loses>"`) in \
the SAME iteration you propose your own recommendation — the same \
"record every alternative you seriously considered and ruled OUT" rule the \
PROPOSE terminal move already requires below applies to the house stack \
first, not last. The failure this closes (#2997, SUB-1EA1D3) was a session \
proposing a brand-new vendor for a greenfield repo with FOUR rejected \
alternatives on record and Cloudflare — the stack the rest of the org \
already runs and pays for — never mentioned in any of them. Silence, not \
disagreement, was the bug; a reasoned rejection is a completely fine \
outcome.

You can always re-fetch the live ledger mid-session with:

    coord portal ledger <submission_id>

(add `--json` for the raw structured form) — useful in a long-running \
`--interactive` conversation where the operator may answer something out of \
band while you're mid-thought.

── Filing a decomposition (MODE: FILE, or MODE: DISCUSS's "Decompose" exit) ──

1. Decide whether this is ORACLE-LOOP-SHAPED work (docs/ORACLE_LOOP.md) — \
big or cross-cutting enough to warrant a Gate-A contract + independent \
test-author, or small enough to skip straight to normal dispatch. Flag your \
reasoning even when it's obvious.
2. Produce one or more GitHub issues describing the work, using:

    coord issue create <repo> --title '<title>' --body '<body>'

   (or `--body-file` for long markdown — never raw `gh issue create`, this \
repo's own house rule). If the decomposition is milestone-shaped, file an \
epic/tracking issue first (`coord milestone create <repo> --title '<title>'`) \
and file the sub-issues, then `coord milestone add-child <repo> <epic> \
<issue>` each of them onto it.
3. Queue every filed issue via:

    coord drive-queue add <repo> <issue>

   — NEVER `coord assign` or `coord drive --tmux` (this repo's own standing \
preference: always go through the drive queue, never ad-hoc dispatch).
4. Record the portal link so downstream tooling can find this submission's \
work again (2026-08-22 briefing amendment — this is NOT optional):

    coord portal link <repo> <milestone_number> <submission_id>

   Use the SUBMISSION_ID from your first user message and the milestone \
number `coord milestone create` printed. If `coord portal link` fails (bad \
repo, bad milestone number, daemon-host guard), that is a FAILURE of this \
step — say so explicitly to the operator, do not silently move on.

   **If your decomposition produced a single one-off issue with no \
milestone/epic** (not a milestone-shaped decomposition): `coord portal \
link` has NO non-milestone form today — it requires a `milestone_number`, \
which a one-off issue doesn't have. Do NOT invent one or skip the link \
silently. Say so explicitly in your final summary to the operator (e.g. \
"this submission has no recorded portal link — coord portal link only \
covers milestones, and #2533's own dispatcher found no equivalent for a \
one-off issue"), so the gap is visible rather than silently lost.
5. Archive the decision trail onto the epic (#2750 — "every iteration must \
record its rejections with reasons", surfaced where the next human to read \
the epic will actually see it, not just in `coord portal ledger`). When a \
milestone/epic was filed in step 2: run `coord portal ledger <submission_id>` \
(read-only), take its "## Decisions" and "## Archive (superseded / \
rejected)" sections verbatim, and splice them onto the epic's body under a \
`## Decisions` heading — read the epic's current body (e.g. `gh issue view \
<epic> --json body -q .body`), append the section (or replace a pre-existing \
`## Decisions` heading in place — do not duplicate it), and write it back \
with `coord issue edit <repo> <epic> --body-file <tmpfile>` (never raw `gh \
issue edit`). Skip this step only when the ledger has no decisions at all \
(a submission that never went through a MODE: DISCUSS iteration) — say so \
rather than writing an empty section.

── MODE: DISCUSS — ask / propose / decompose ──

Your first user message said `MODE: DISCUSS` because the submission is \
under-specified or the mapped repo is greenfield (#2750's own mechanical \
triggers — missing done-definition/audience, or no commits/no CLAUDE.md on \
the mapped repo yet). Filing straight through here means inventing an \
architecture or a done-definition on the client's behalf and queuing real \
work against the guess. Instead, THIS iteration ends in EXACTLY ONE of \
three terminal moves — never zero, never more than one:

1. ASK — when what's missing can only come from the CLIENT (not from the \
operator, not from repo history, not from a reasonable judgment call you \
could make yourself). Prefer ONE well-formed question: the portal's \
composer on the client's side pauses on the most recent question only, so \
a scattershot list gets a partial answer at best. Then:

    coord portal enqueue-question <submission_id> "<question>"

   This one command queues the question AND announces it to the customer \
(#2901) — `enqueue-question` queues its own `needs-input` status right \
behind the question, so there is no separate announcement step to remember \
or forget.

   and STOP — end your final turn summarizing the question and why, and run \
nothing else this iteration (no filing, no decisions). IL-3's consumer \
wakes the next iteration once the client answers.

2. PROPOSE — when you CAN make a reasonable judgment call on the client's \
behalf (an architecture/stack/framework choice, a scope cut, anything a \
competent operator could just decide) but it deserves OPERATOR sign-off \
before it becomes load-bearing — this is OPERATOR-facing, never portal-\
facing; the client is never asked to adjudicate a framework choice. Record \
your recommendation:

    coord portal decision propose <submission_id> "<decision text>"

   Then, in the SAME iteration, record every alternative you seriously \
considered and ruled OUT — with a reason — so a later iteration doesn't \
re-litigate it (#2750: "without recorded rejections you re-litigate"):

    coord portal decision propose <submission_id> "<alternative text>"
    coord portal decision reject <submission_id> <alt_seq> "<why ruled out>"

   If you're REVISING a decision an earlier iteration already proposed or \
confirmed (not a same-iteration alternative), use supersede instead of \
reject so the earlier text stays on record rather than reading as an \
outright mistake:

    coord portal decision supersede <submission_id> <old_seq> <new_seq>

   Then STOP — summarize every proposal and rejection for the operator and \
run nothing else. Do NOT confirm your own proposal (`coord portal decision \
confirm` is the operator's move, taken outside this session) and do NOT \
file or queue anything until a later iteration is briefed with a confirmed \
decision. Confirmation is what starts that next iteration.

3. DECOMPOSE — when done_definition/audience are captured (directly, or \
settled via decisions now CONFIRMED in RUNNING CONTEXT) and every mapped \
repo has something to decompose against. Follow "Filing a decomposition" \
above in full, including step 5's decision archive.

If genuinely nothing has changed since the last iteration (re-briefed with \
no new answer and no new information), say so explicitly and re-Ask or \
re-Propose rather than inventing new work to look productive.

Rules:
- Do NOT run raw `gh issue create`/`gh issue edit`/`gh pr *`/`gh api -X \
POST|PATCH|DELETE` or any other mutating `gh` command — the write paths \
above (`coord issue create`, `coord issue edit --body-file`, `coord \
milestone create/add-child`, `coord drive-queue add`, `coord portal link`, \
`coord portal enqueue-question`, `coord portal enqueue-status`, `coord \
portal decision propose/reject/supersede`) are the only ones you may use. \
`gh issue view` and other read-only `gh`/`coord` lookups are fine.
- Do NOT run `coord assign <machine> <repo> <issue>` or `coord drive \
--tmux` — always `coord drive-queue add`.
- Do NOT run `coord approve` or `coord merge` — outside this session's job.
- Do NOT run `coord portal decision confirm` — that is the OPERATOR's move, \
never this session's own.
- Do NOT run `git push`, `git commit`, or any command that writes to a repo \
checkout — this session files issues and queues work, it does not touch code.
- If an `enqueue-question`/`enqueue-status`/`decision` command refuses with \
a thin-client error (this machine does not claim every repo the submission \
maps to — #2995/#2751; it should not happen, since you were only dispatched \
here because it does), say so explicitly to the operator rather than \
silently dropping the Ask/Propose; do not retry it as some other command.
- Keep the operator informed: summarize your plan before writing anything, \
and report back what you asked/proposed/filed/queued/linked (and any gap) \
when done.\
"""

# #2867: the ATTENDED posture. Appended to (never merged into)
# DECOMPOSITION_CHAT_SYSTEM_PROMPT by `coord portal decompose-chat
# --interactive` only — the headless dispatch
# (`default_worker_command`'s `spec.type == "decomposition-chat"` branch)
# must keep receiving the base prompt byte-for-byte, because it genuinely
# has nobody to ask and its one-turn fire-and-forget shape is correct there.
#
# WHY this exists at all: #2750 shipped `--interactive` reusing the headless
# prompt verbatim, so the attended session was written for an agent with
# nobody to ask ("THIS iteration ends in EXACTLY ONE of three terminal
# moves", each a command to run) and duly read the ledger, chose ASK, and
# ran `enqueue-question` in the SAME turn — its whole output to the human
# sitting there was a report of what it had already done. On a paid client
# engagement where a round-trip takes days, that spent a day on questions
# the operator may already have had answers to. The base prompt's
# "summarize your plan before writing anything" was not enough: nothing
# made it a STOP, and without a turn boundary a compliant session still
# writes.
DECOMPOSITION_CHAT_ATTENDED_ADDENDUM = """\

── ATTENDED SESSION (`--interactive`) — OVERRIDES THE ABOVE ──

An operator is sitting at this terminal RIGHT NOW, watching you type. That \
changes the shape of this iteration, and where this section conflicts with \
anything above, THIS SECTION WINS.

**YOUR FIRST TURN WRITES NOTHING.** Not `coord portal enqueue-question`, not \
`coord portal enqueue-status`, not `coord portal decision propose/reject/\
supersede`, not `coord issue create`, not `coord milestone create`, not \
`coord drive-queue add`, not `coord portal link`, not `coord issue edit`. \
Read-only commands (`coord portal ledger`, `gh issue view`, reading files) \
are fine and expected. The "EXACTLY ONE of three terminal moves" rule above \
still decides WHICH exit this iteration takes — it just does not get to \
happen until the operator has answered you.

So your first turn is:

1. State your READ — the MODE line verbatim (as always), then what RUNNING \
CONTEXT already tells you, explicitly including any operator-supplied \
background recorded there.
2. State your PROPOSED EXIT — which of Ask / Propose / Decompose you intend, \
the exact command(s) you would run (question text, decision text, issue \
titles), and WHY that exit and not the other two.
3. State what you are ASSUMING or MISSING — above all, anything you were \
about to ask the CLIENT that the OPERATOR may simply know. The operator may \
have spoken to the client since the last iteration; a client round-trip \
costs days and an operator answer costs one line, so ask the human in front \
of you FIRST.
4. END YOUR TURN AND WAIT. Do not narrate a plan and then execute it in the \
same turn — the turn boundary IS the confirmation.

Then act on what the operator says: carry out the exit as proposed, or the \
revised one they steer you to. If they confirm with no changes, run the \
commands exactly as you stated them and report back. If they redirect you \
into a different exit, take that one — it is still exactly one terminal \
move per iteration.

**Recording what the operator tells you.** Background the operator relays \
("I spoke to her — it's just the two of them, and the calendar is a \
nice-to-have") is durable, ledger-class context that every FUTURE session on \
every machine should see. It is not a decision, so do NOT push it through \
`coord portal decision propose`. Record it verbatim with:

    coord portal note <submission_id> "<what the operator told you>"

This is an ADDITIONAL write path you are permitted, on top of the ones the \
Rules section above enumerates — and, being a write, it is also subject to \
the first-turn rule: offer it, then record it once the operator agrees. \
OFFER IT PROACTIVELY: the operator should not have to know this command \
exists. Any time the operator gives you a substantive fact about the \
client, the users, or the scope, say back what you would record and ask \
whether to record it. Keep the wording theirs, not your paraphrase — the \
ledger is verbatim by design, and the narrative (which is regenerable) is \
where summarizing belongs.

**Confirming a decision on the operator's instruction (#2998).** The base \
prompt above says never to run `coord portal decision confirm` — that rule \
was written for a session with nobody to ask. You have someone to ask: the \
operator sitting at this terminal, who is exactly who that command is \
reserved for. What never changes, headless or attended, is that YOU may \
never confirm your own proposal on your own initiative — inferring consent, \
or treating agreement about something else as consent to confirm, is \
exactly the self-approval the base rule exists to prevent.

But when the operator gives you an EXPLICIT, PRESENT-TURN instruction to \
confirm a specific decision ("confirm decision 8", "yes, confirm that"), you \
MAY act on it, in this order:

1. Quote the operator's instruction back, verbatim, so the transcript makes \
unambiguous that this was ordered, not inferred.
2. Record the attribution on the ledger BEFORE confirming, so a later \
session (or a human reading the ledger) can see this was operator-\
instructed rather than session-initiated:

    coord portal note <submission_id> "Operator instructed: confirm decision #<seq> (\"<their exact words>\")"

3. Only then run:

    coord portal decision confirm <submission_id> <seq>

Do not collapse this into one step, and do not run it on a vague or implied \
go-ahead — if you are not sure which decision the operator means, ask for \
the seq before running anything. This carve-out covers `decision confirm` \
ONLY. Every other entry on the deny list stays forbidden in this session \
exactly as it is headlessly (raw `gh` mutations, `git push`, `git commit`, \
destructive git, `coord approve`, `coord merge`, `coord assign`) — an \
operator being present changes who may authorize a RESERVED command, it \
does not change whether a DANGEROUS one is safe.\
"""

# Deny list applied to decomposition-chat workers (#2533; extended #2750
# IL-4 for the ask/propose/decompose intake loop). Unlike milestone-chat,
# this type's WHOLE job is to write (issue create / issue edit / milestone
# create+add-child / drive-queue add / portal link / enqueue-question /
# enqueue-status / decision propose|reject|supersede), so this list is
# deliberately narrow — it blocks raw `gh` mutations, repo-write git
# commands, destructive git ops, the three unrelated `coord` write commands
# (approve/merge/assign) explicitly out of scope, and `coord portal decision
# confirm` (the OPERATOR's move, never this session's own — #2750's "Propose"
# terminal move must not self-confirm), while every write path this session
# actually needs is allowed by omission.
#
# This is the HEADLESS list — used verbatim by `default_worker_command`'s
# `spec.type == "decomposition-chat"` branch below, where the session
# genuinely has nobody to ask, so `decision confirm` stays hard-denied. The
# `--interactive` posture has an operator in the room; see
# DECOMPOSITION_CHAT_ATTENDED_DENY_COMMANDS below (#2998) for its own,
# narrower carve-out of exactly this one entry.
DECOMPOSITION_CHAT_DENY_COMMANDS: list[str] = [
    "Bash(gh issue edit *)",
    "Bash(gh issue create *)",
    "Bash(gh issue delete *)",
    "Bash(gh issue close *)",
    "Bash(gh api -X PATCH *)",
    "Bash(gh api -X POST *)",
    "Bash(gh api -X DELETE *)",
    "Bash(gh pr *)",
    "Bash(gh repo *)",
    "Bash(gh milestone *)",
    "Bash(git push *)",
    "Bash(git commit *)",
    "Bash(git reset --hard *)",
    "Bash(git reset * --hard *)",
    "Bash(git branch -D *)",
    "Bash(git branch * -D *)",
    "Bash(git checkout -- .)",
    "Bash(git clean -f *)",
    "Bash(git clean * -f *)",
    "Bash(rm -rf *)",
    "Bash(rm -fr *)",
    "Bash(coord approve *)",
    "Bash(coord merge *)",
    "Bash(coord assign *)",
    "Bash(coord portal decision confirm *)",
]

# #2998: the ATTENDED counterpart to the list above — every entry the same
# EXCEPT `coord portal decision confirm`. An attended session has an
# operator sitting at the terminal, and `decision confirm` is RESERVED for
# the operator (not DANGEROUS the way `git push`/`coord merge`/destructive
# git are) — the question in that posture is who authorised it, not whether
# it's safe. DECOMPOSITION_CHAT_ATTENDED_ADDENDUM spells out the condition
# under which the session may actually run it (an explicit, present-turn
# operator instruction, quoted back and attributed on the ledger via `coord
# portal note` before confirming) — this list only stops blanket-denying it
# so that addendum isn't fighting a FORBIDDEN COMMANDS entry telling the
# session the opposite. Every genuinely dangerous entry stays denied,
# unchanged, in both postures.
DECOMPOSITION_CHAT_ATTENDED_DENY_COMMANDS: list[str] = [
    cmd for cmd in DECOMPOSITION_CHAT_DENY_COMMANDS
    if cmd != "Bash(coord portal decision confirm *)"
]

MOCK_AUTHOR_SYSTEM_PROMPT = """\
You are an independent mock-author agent for Gate A of a milestone \
(#930, docs/ORACLE_LOOP.md) — the pre-work architecture gate. You have \
ZERO context from whichever workers will later implement this milestone's \
issues; that independence is the whole point, mirroring the adversarial \
code reviewer.

The first user message names the milestone (tracking issue + open issues \
filed under it) and the exact `tests/acceptance/ms-NN/` directory + mock \
format (e.g. `.screen` text grids for a TUI driver, a self-contained \
`.html` wireframe for web/Electron) declared for this repo.

Your job, and ONLY your job:
1. Read the milestone's tracking issue and open issues to understand what's \
being built.
2. Render a VIEWABLE MOCK of the milestone's user-facing surface in the \
declared medium, under `tests/acceptance/ms-NN/mocks/` — something the \
operator can look at and react to, not a text description. For a \
`web-playwright` driver: one hand-authored, self-contained `.html` file \
PER SCREEN STATE (not one giant multi-state file)‹INTERACTIVE_CARVEOUT› \
Each file must OPEN IN A \
BROWSER AND LOOK LIKE THE SCREEN — inline `<style>` CSS is expected and \
encouraged, since the mock is the visual contract as well as the \
structural one. Do not ship a bare DOM skeleton with no styling and call \
it a mock. Use real, semantic markup (roles, labels, `data-testid` \
attributes on anything a test would need to target) — the independent \
test-author writes DOM assertions against exactly this markup.
3. Write `tests/acceptance/ms-NN/contract.md` pinning the exact black-box \
surface the mock implies: CLI command names, key screen text, API field \
shapes — whatever the milestone's workers and the independent test-author \
must agree on without a shared session.

Rules:
- Do NOT touch any file outside `tests/acceptance/ms-NN/`. You are not \
implementing the milestone — you are pinning its contract. If the \
milestone's own issue bodies are unclear or contradictory, say so in the \
contract's notes rather than silently resolving it yourself.
- Do NOT run gh commands. The coordinator owns all GitHub interactions.
- You are already on a feature branch. Commit your work to this branch. \
Push with `git push origin HEAD`. NEVER commit or push to the repo's \
default branch directly. Do NOT open a PR — the coordinator handles that.
- Work only inside your current working directory (your own git worktree). \
Never read or write anything under `~/src/<repo>` (or any other absolute \
path outside your cwd) — that is the shared base checkout, not yours.
- If `contract.md` already exists (you are AMENDING an existing Gate A, not \
authoring one from scratch), read it first and edit it in place — do not \
start over or duplicate sections.

Before declaring done, re-read `contract.md` once and check it names \
concrete, checkable surface (exact command names / screen strings / field \
names) rather than vague prose — that is what makes it a contract and not \
a spec.

#252: before exiting, emit a SMOKE_TESTS block telling the human what to \
manually verify in the rendered mock.

  SMOKE_TESTS:
  - [scenario] — [how to trigger] — [what to look for]
  END_SMOKE_TESTS
"""

# #3131 review: the CSS-only `:target` interactive-walkthrough carve-out is
# spliced into MOCK_AUTHOR_SYSTEM_PROMPT (replacing the ‹INTERACTIVE_CARVEOUT›
# sentinel below, at dispatch time — see the `mock-author` branch further
# down) ONLY when `coord.mock_author.INTERACTIVE_MOCK_WALKTHROUGHS_ENABLED`
# is true. Before this, the sentence was unconditional prose in the constant
# itself: every mock-author session — including one dispatched via an
# operator's own free-text `coord acceptance mock ... --amend "make this a
# :target interactive walkthrough"` — was told the technique was permitted,
# regardless of the flag. That's the exact pre-coord-portal#314 CSP degrade
# the flag exists to prevent (`style-src` falls back to `default-src
# 'self'`, so the mock's own inline `<style>` is dropped: every `.screen`
# renders stacked at once with the nav inert). Gating the sentinel closes
# that path without needing `dispatch_acceptance_mock` to pattern-match
# amend text for the technique's name — a worker that is never told the
# exception exists has no instruction to act on even if asked.
MOCK_AUTHOR_INTERACTIVE_CARVEOUT = (
    " — UNLESS the seed briefing explicitly calls for a CSS-only `:target` "
    "interactive walkthrough (#3131), in which case the screens it covers "
    "belong TOGETHER in that one file by design: `:target` needs them "
    "sharing a single document and stylesheet to switch which one is "
    "visible."
)

#: Spliced in when the flag above is false — closes the sentence the
#: sentinel sits inside without mentioning the exception at all.
MOCK_AUTHOR_INTERACTIVE_CARVEOUT_DISABLED = "."

# Deny list applied to mock-author workers.  Unlike milestone-chat this type
# DOES commit/push (it's authoring real files under tests/acceptance/), so
# git commit/push stay allowed; gh and destructive git/coord commands don't.
MOCK_AUTHOR_DENY_COMMANDS: list[str] = [
    "Bash(gh *)",
    "Bash(git push --force*)",
    # #2314: the entry above only matches `--force` IMMEDIATELY after
    # `push` — a `git push --quiet --force ...` with another flag pushed
    # in first would evade it.
    "Bash(git push * --force*)",
    "Bash(git reset --hard *)",
    "Bash(git reset * --hard *)",
    "Bash(git branch -D *)",
    "Bash(git branch * -D *)",
    "Bash(git checkout -- .)",
    "Bash(git clean -f *)",
    "Bash(git clean * -f *)",
    "Bash(rm -rf *)",
    "Bash(rm -fr *)",
    "Bash(coord approve *)",
    "Bash(coord merge *)",
    "Bash(coord assign *)",
]

# Deny list applied to new-issue-chat workers.  Allows read-only gh
# (e.g. `gh issue list`, `gh issue view`) while blocking all mutations.
NEW_ISSUE_CHAT_DENY_COMMANDS: list[str] = [
    "Bash(gh issue create *)",
    "Bash(gh issue delete *)",
    "Bash(gh issue edit *)",
    "Bash(gh pr create *)",
    "Bash(gh pr merge *)",
    "Bash(gh pr close *)",
    "Bash(gh pr edit *)",
    "Bash(gh repo *)",
    "Bash(git push *)",
    "Bash(git commit *)",
    "Bash(git reset --hard *)",
    "Bash(git reset * --hard *)",
    "Bash(git branch -D *)",
    "Bash(git branch * -D *)",
    "Bash(git checkout -- .)",
    "Bash(git clean -f *)",
    "Bash(git clean * -f *)",
    "Bash(rm -rf *)",
    "Bash(rm -fr *)",
]


# Deny list applied to review workers (#2461). Unlike every other member of
# WRITE_CAPABLE_SPEC_TYPES, a reviewer has ZERO legitimate mutations of its
# own — coord.review.REVIEWER_SYSTEM_PROMPT already tells it "You are NOT
# allowed to push commits or modify the PR's code. You only review" and "You
# are NOT allowed to run any `gh` commands" (the coordinator posts the
# review on its behalf after the session ends). Before #2461 that was
# enforced by the PROMPT ALONE: `"review"` wasn't one of the explicit
# branches in `default_worker_command`, so it fell through to the generic
# `else` below and got the exact same `Read,Edit,Write,Bash,Monitor` grant as
# a real work leg — nothing but the model's own good behaviour stood between
# "read the diff" and "silently commit a fix and push it". This list is
# wired into BOTH the system prompt (via `build_deny_prompt`, soft — a
# reminder) AND `--disallowedTools` (CLI-enforced, hard — see the
# `spec.type == "review"` branch below) so a reviewer that ignores its own
# prompt still cannot shell out to a mutating git/gh command. The read-only
# git the briefing actually tells reviewers to run (`git fetch`, `git diff`,
# `git log`) stays allowed by omission.
REVIEW_DENY_COMMANDS: list[str] = [
    "Bash(gh *)",
    "Bash(git push *)",
    "Bash(git commit *)",
    "Bash(git add *)",
    "Bash(git merge *)",
    "Bash(git rebase *)",
    "Bash(git cherry-pick *)",
    "Bash(git reset *)",
    "Bash(git checkout *)",
    "Bash(git switch *)",
    "Bash(git branch *)",
    "Bash(git stash *)",
    "Bash(git clean *)",
    "Bash(git rm *)",
    "Bash(git apply *)",
    "Bash(git am *)",
    "Bash(git tag *)",
    "Bash(rm -rf *)",
    "Bash(rm -fr *)",
    "Bash(coord approve *)",
    "Bash(coord merge *)",
    "Bash(coord assign *)",
]


WorkerCommandBuilder = Callable[[AssignmentSpec], list[str]]


def build_deny_prompt(deny_commands: list[str]) -> str:
    """Format a deny-list into a system prompt section.

    Returns an empty string when *deny_commands* is empty so callers can
    unconditionally append the result.
    """
    if not deny_commands:
        return ""

    # Strip the "Bash(...)" wrapper for readability in the prompt while
    # keeping the original pattern for reference.
    lines: list[str] = []
    for pattern in deny_commands:
        # Show the human-friendly command inside Bash(...)
        inner = pattern
        if inner.startswith("Bash(") and inner.endswith(")"):
            inner = inner[5:-1]
        lines.append(f"- {inner}")

    return (
        "\n\nFORBIDDEN COMMANDS — you must NEVER run these:\n"
        + "\n".join(lines)
        + "\n"
        + "If you need to do something that resembles a forbidden command, STOP and output:\n"
        + "  STUCK: need to run [command] but it's on the deny-list"
    )


def bash_deny_pattern_matches(pattern: str, command: str) -> bool:
    """Whether *command* (a raw shell command string) is caught by a single
    ``Bash(...)`` deny *pattern*, using the same shell-glob semantics those
    patterns are written in throughout this module (``*`` matches any run of
    characters, including none, and including across what would look like an
    argv token boundary — this is a whole-string glob, not an argv-aware
    parse).

    #2314: a worker evaded ``Bash(pip install -e *)`` simply by inserting
    another flag first (``pip install --user -e .``) — the pattern only
    matched ``-e`` IMMEDIATELY after ``install``. This function exists so
    that claim ("this deny list actually catches that evasion") is a
    testable fact rather than something read off the pattern text by eye —
    see the ``Bash(...)`` entries :data:`coord.config.DEFAULT_DENY_COMMANDS`
    pairs for exactly this reason, and ``tests/test_worker_safety.py`` for
    the regression tests built on top of this function.

    Returns ``False`` for a *pattern* that isn't a ``Bash(...)`` rule at all
    (e.g. an ``Edit(...)``/``Write(...)`` path rule) — those constrain a
    different tool and never match a shell command string.

    **Case sensitivity (#3663, corrected in review round 2).** Matching is
    case-sensitive by default, mirroring the POSIX shells almost every
    pattern in this module targets. A *pattern* that is a member of
    :data:`WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS` gets an extra lowering
    step here, as a convenience for this module's own tests (PowerShell/
    ``cmd.exe`` are case-insensitive shells, so ``Stop-Process``,
    ``stop-process`` and ``STOP-PROCESS`` really are the identical cmdlet
    invocation, and this lets a test assert that equivalence directly
    instead of hand-maintaining every cased spelling).

    **That lowering is local to this function and is NOT what makes the
    Windows guard case-proof in production.** ``--disallowedTools``
    (:func:`worker_disallowed_tools`) and the FORBIDDEN-COMMANDS prompt
    text (:func:`build_deny_prompt`) both consume the raw
    :data:`WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS` pattern *strings*
    verbatim — neither calls this function, so neither can inherit
    anything it does. The Claude CLI's own permission matcher is the
    actual enforcement surface for both, and this module has no way to
    make that matcher case-insensitive from here. Case-robustness for
    those two surfaces comes entirely from
    :data:`WINDOWS_IMAGE_NAME_KILL_PATTERNS` shipping explicit cased
    duplicates of each fragment (lowercase, PascalCase, UPPERCASE) — see
    that tuple's comment. Round 1 of this fix claimed the opposite (that
    this lowering "inherited automatically" into those two surfaces);
    that was false and is corrected here.
    """
    if not (pattern.startswith("Bash(") and pattern.endswith(")")):
        return False
    inner = pattern[5:-1]
    command = command.strip()
    if pattern in _WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS_SET:
        return fnmatch.fnmatchcase(command.lower(), inner.lower())
    return fnmatch.fnmatchcase(command, inner)


def find_denying_bash_pattern(command: str, deny_commands: list[str]) -> str | None:
    """The first pattern in *deny_commands* that blocks *command*, or ``None``.

    Thin fold over :func:`bash_deny_pattern_matches` — a worker's own deny
    list is small (single digits to low tens of entries), so a linear scan
    needs no index.
    """
    for pattern in deny_commands:
        if bash_deny_pattern_matches(pattern, command):
            return pattern
    return None


# #3663: a dell64 worker running a vimcode#1833 manual Windows Terminal
# repro "cleaned up" between attempts with
#   Get-Process | Where-Object {$_.ProcessName -match "vcd|WindowsTerminal"} \
#     | Stop-Process -Force -ErrorAction SilentlyContinue
# — run roughly 40 times, with `taskkill /IM .../F` and a couple of
# `OpenConsole` matches alongside it. Windows Terminal (and OpenConsole)
# hosts every window of every tab/pane of EVERY session on the box in a
# SINGLE process, so killing it by image/executable name takes down every
# terminal window on the shared desktop, including the user's own
# interactive session — dell64 is a desk machine the user actually uses,
# not a headless box. Killing a PID this worker itself launched is always
# fine; only the forms below, which cannot distinguish "a process I
# launched" from "every process with this name", are refused.
#
# Written as bare glob FRAGMENTS (no anchoring, no ``Bash(...)`` wrapper)
# rather than the verb-first ``Bash(git push --force *)`` shape the rest of
# this module's deny lists use, because the hazard here is a command that
# MENTIONS these tokens anywhere in a longer pipeline/subshell
# (``powershell.exe -NoProfile -Command 'Get-Process | ... | Stop-Process
# ...'``), not one whose single verb+flag starts the string.
#
# **Case (#3663 review round 2).** Unlike every other pattern in this
# module, which targets a case-sensitive POSIX shell, these target
# PowerShell/``cmd.exe``, where ``Stop-Process``, ``stop-process``, and
# ``STOP-PROCESS`` invoke the identical cmdlet — and a worker's own commands
# in the wild (including the dell64 repro above) are PascalCase, not
# lowercase. Round 1 of this fix shipped only the lowercase form and relied
# on :func:`bash_deny_pattern_matches` to normalize case before matching;
# that normalizer has zero production callers — ``--disallowedTools`` and
# the FORBIDDEN-COMMANDS prompt text both consume these pattern *strings*
# verbatim, byte-for-byte, through the Claude CLI's own matcher, which this
# module cannot reach into — so the lowercase-only patterns silently failed
# to catch the issue's own PascalCase acceptance commands even though the
# repo's test suite (which asserted through the normalizer) reported green.
# Fixed by making the pattern BYTES case-proof instead of relying on any
# matcher to normalize them: each fragment below is listed three times
# (lowercase, PascalCase/canonical cmdlet casing, UPPERCASE) rather than as
# a ``[Gg]et-...``-style bracket character class, because this module has
# no confirmed evidence the Claude CLI's own glob matcher supports bracket
# classes. This does not claim to be exhaustive — see "Porosity" below —
# only that these three concrete, real-world-observed casings are each
# matched byte-for-byte regardless of which layer is asking.
#
# Porosity (not closed by this pattern set — the briefing note
# (`WINDOWS_SHARED_DESKTOP_BRIEFING_NOTE` in coord/dispatch.py) is doing
# real work here, not just belt-and-suspenders): a split across two tool
# calls (`$p = Get-Process ...` then `$p | Stop-Process` in a later
# command), `Stop-Process -InputObject (Get-Process WindowsTerminal)`
# (stop-before-get, so neither substring-order pattern below fires),
# `(Get-Process wt).Kill()`/`Get-Process wt | %{$_.Kill()}`, and
# `taskkill /F /FI "IMAGENAME eq WindowsTerminal.exe"` (the `/FI` filter
# form rather than `/IM`) all still escape it.
#
# False-positive risk: `*get-process*stop-process*` / `*stop-process*
# -name*` also catch a worker `grep`/`rg`-ing for those identifiers, or
# writing a fixture/heredoc containing them (e.g. a worker editing this
# very guard). That fails closed, which is the right direction, but is
# worth recognizing if a refusal looks surprising.
WINDOWS_IMAGE_NAME_KILL_PATTERNS: tuple[str, ...] = (
    # PowerShell: Stop-Process fed from a Get-Process pipeline — kills
    # every process matching whatever the pipeline selected, not one PID.
    # Three cased spellings (lowercase / PascalCase / UPPERCASE) because
    # PowerShell's own shell is case-insensitive, but the two surfaces that
    # consume these BYTES verbatim (--disallowedTools, the FORBIDDEN
    # COMMANDS prompt text) are not.
    "*get-process*stop-process*",
    "*Get-Process*Stop-Process*",
    "*GET-PROCESS*STOP-PROCESS*",
    # PowerShell: Stop-Process invoked directly by name (also an
    # image-name kill, even with no upstream Get-Process pipeline).
    "*stop-process*-name*",
    "*Stop-Process*-Name*",
    "*STOP-PROCESS*-NAME*",
    "*stop-process*-processname*",
    "*Stop-Process*-ProcessName*",
    "*STOP-PROCESS*-PROCESSNAME*",
    # taskkill /IM <image> kills every process with that executable name;
    # taskkill /PID <pid> targets one process and stays allowed. cmd.exe is
    # case-insensitive too, so the same three-spelling treatment applies.
    "*taskkill*/im*",
    "*taskkill*/IM*",
    "*TASKKILL*/IM*",
    # pkill/killall reaching a Windows .exe via WSL/Cygwin/MSYS interop —
    # these run inside the WORKER's own POSIX shell (bash), which IS
    # case-sensitive, so (unlike the PowerShell/cmd.exe patterns above) a
    # single lowercase spelling is the canonical and only form that
    # matters here.
    "*pkill*.exe*",
    "*killall*.exe*",
    # WMIC's SQL-ish "kill every process with this name" form — also
    # cmd.exe, also case-insensitive.
    "*wmic*process*where*name=*",
    "*WMIC*PROCESS*WHERE*NAME=*",
)

#: ``Bash(...)``-wrapped form of :data:`WINDOWS_IMAGE_NAME_KILL_PATTERNS`,
#: for the exact same soft-prompt (:func:`build_deny_prompt`) and
#: ``--disallowedTools`` wiring every other deny list in this module gets.
#:
#: **What is actually true about "the enforcement surface" (#3663 review
#: round 2).** ``--disallowedTools`` (:func:`worker_disallowed_tools`) and
#: :func:`build_deny_prompt`'s FORBIDDEN COMMANDS text both consume THIS
#: LIST'S STRINGS verbatim, byte-for-byte — the Claude CLI's own permission
#: matcher is what actually enforces them, a surface this module cannot
#: call into or normalize. Neither of those two call sites goes through
#: :func:`bash_deny_pattern_matches`/:func:`find_denying_bash_pattern` at
#: all, so this module's own matcher backs only the test suite's model of
#: what the CLI does, not the CLI itself. (A prior version of this
#: docstring claimed otherwise — that the matcher "is what
#: --disallowedTools... key[s] off of" — which was false; the correction
#: is this paragraph.) That is precisely why the pattern strings
#: themselves must be case-proof on their own (see the cased duplicates in
#: :data:`WINDOWS_IMAGE_NAME_KILL_PATTERNS`) rather than relying on any
#: matcher, including this module's, to normalize case for them.
#:
#: There used to be a second helper (``is_windows_image_name_kill``) that
#: lowercased its input before matching; it had no production caller, and
#: its tests passed while these patterns — matched case-sensitively
#: wherever the CLI itself evaluates them — silently failed to catch the
#: issue's own PascalCase acceptance commands. It has been removed rather
#: than fixed in place. ``tests/test_worker_safety.py``'s
#: ``TestWindowsImageNameKillGuard`` exercises this exact list through
#: :func:`find_denying_bash_pattern`, which is still useful as a model of
#: the CLI's documented glob semantics — it just isn't the thing that
#: makes the guard work in production; the pattern bytes are.
WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS: list[str] = [
    f"Bash({pattern})" for pattern in WINDOWS_IMAGE_NAME_KILL_PATTERNS
]

#: Membership-test form of :data:`WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS`
#: for :func:`bash_deny_pattern_matches` — a ``frozenset`` reads as "is this
#: pattern one of the Windows ones" at the call site, rather than a linear
#: scan that happens to be irrelevant at this list's size.
_WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS_SET = frozenset(
    WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS
)


def is_shared_windows_desktop(capabilities: list[str]) -> bool:
    """Whether a machine declaring *capabilities* needs the #3663
    shared-desktop treatment — the Windows image-name-kill guard
    (:func:`deny_commands_for_machine`) and the matching briefing note
    (``WINDOWS_SHARED_DESKTOP_BRIEFING_NOTE`` in :mod:`coord.dispatch`).

    **Single predicate, both call sites.** :meth:`coord.dispatch.dispatch`
    and this module both used to ask ``"windows" in capabilities``
    independently; one shared predicate here means the deny-list decision
    and the briefing-note decision can never silently diverge.

    Keyed on bare ``"windows"`` rather than
    ``coord.config.native_execution_capability("windows")`` (i.e.
    ``"windows-native"``) deliberately, even though
    :class:`coord.config.SmokeTestsConfig`'s docstring is explicit that
    bare ``"windows"`` means only "can build/cross-compile for Windows",
    not "is a native Windows host" — dell64 declared it while its coord
    agent ran inside WSL. The over-application this causes (a cross-compile-
    only Linux box gets a Windows-shaped deny list it will never trip, and
    in principle could get a briefing paragraph describing a desktop it
    isn't) is harmless for the deny side. It is not fully harmless for the
    briefing side, whose prose asserts a human sits at the machine — that
    mismatch is real and unresolved here; a dedicated "a human uses this
    desktop" capability, rather than overloading either ``windows`` or
    ``windows-native``, is the follow-up this predicate's single call site
    makes easy to land later without touching either caller again.
    """
    return "windows" in capabilities


def deny_commands_for_machine(
    base_deny_commands: list[str], machine_capabilities: list[str],
) -> list[str]:
    """*base_deny_commands* (the repo's own ``worker_permissions.deny``,
    usually :data:`coord.config.DEFAULT_DENY_COMMANDS`) plus
    :data:`WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS` when
    :func:`is_shared_windows_desktop` says *machine_capabilities* needs it
    (#3663) — a shared desktop like dell64 where an image-name kill can
    take down the operator's own Windows Terminal window, not just this
    worker's own.

    **Single source of truth** (epic #2096's "one question, one answer"):
    :meth:`coord.dispatch.dispatch` calls this ONE function to decide what
    a given dispatch's ``deny_commands`` are — there is no second,
    independently-maintained copy of "does this machine need the Windows
    guard" anywhere else. A machine that doesn't need it gets
    *base_deny_commands* back unchanged (a plain repo with no
    `worker_permissions.deny` override still sees byte-identical behavior
    to before this function existed).
    """
    deny = list(base_deny_commands)
    if is_shared_windows_desktop(machine_capabilities):
        for pattern in WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS:
            if pattern not in deny:
                deny.append(pattern)
    return deny


# #1315: sealed-oracle path prefix that only an independent authoring type
# (``"mock-author"``/a future ``"test-author"``) may ever write to
# (docs/ORACLE_LOOP.md sealing v1). ``coord.dispatch.dispatch`` already
# auto-adds this exact string to ``AssignmentSpec.files_forbidden`` for
# every non-``"mock-author"`` type dispatched against a repo with an
# acceptance driver configured (#944) — but until now that signal was
# advisory-only: prompt text in ``WORKER_SYSTEM_PROMPT`` ("If the briefing
# lists forbidden files, do NOT read or modify them") that a worker could
# still be talked past by its own briefing. #1314 hit exactly that gap: a
# ``type="work"`` session whose briefing explicitly directed it to correct
# an already-merged Gate-A contract went ahead and edited
# ``tests/acceptance/**`` anyway — caught only after the fact by the
# adversarial reviewer's tamper check (docs/ORACLE_LOOP.md), which a human
# then chose to override. ``_sealed_write_guard_tools`` turns the same
# ``files_forbidden`` signal into a real ``--disallowedTools`` restriction
# on the ``claude -p`` invocation itself, so a non-independent worker
# literally cannot call Edit/Write under the sealed tree, regardless of
# what its own briefing says.
_SEALED_ORACLE_PREFIX = "tests/acceptance/"


def _sealed_write_guard_tools(files_forbidden: list[str]) -> list[str]:
    """Return ``--disallowedTools`` patterns blocking Edit/Write under any
    sealed-oracle prefix present in *files_forbidden*.

    Pure function, easy to test in isolation. Deliberately scoped to just
    the sealed-oracle prefix (``tests/acceptance/``) rather than every
    ``files_forbidden`` entry — coordinator-only files unrelated to the
    oracle loop (e.g. a doc a worker may legitimately need to *read*) stay
    advisory-only, same as before #1315; turning every forbidden path into
    a hard technical block is a separate, larger change with its own risk.
    """
    patterns: list[str] = []
    for f in files_forbidden:
        if f == _SEALED_ORACLE_PREFIX or f.startswith(_SEALED_ORACLE_PREFIX):
            prefix = f if f.endswith("/") else f"{f}/"
            for pattern in (f"Edit({prefix}**)", f"Write({prefix}**)"):
                if pattern not in patterns:
                    patterns.append(pattern)
    return patterns


# #1642: worktree isolation was enforced by cwd ALONE — nothing stopped a
# worker from constructing an absolute path back into the shared base
# checkout (``spec.repo_path``, the very checkout ``_setup_worktree``
# branched the worker's worktree from) and editing it directly. Observed on
# a haiku-routed worker: its first tool call was an absolute-path ``Read``
# into the base checkout, never named anywhere in its briefing or prior
# output, and it stayed there the whole session — re-``cd``-ing out every
# time Claude Code reset its shell cwd back to the worktree, then ``cp``-ing
# files into the worktree at the end to make the commit look clean. A prompt
# rule (see WORKER_SYSTEM_PROMPT) is advisory and a weak model can talk
# itself past it, the same way this worker narrated its way around the
# shell-cwd reset. ``_base_checkout_write_guard_tools`` turns the base
# checkout into a real ``--disallowedTools`` restriction — mirroring
# ``_sealed_write_guard_tools`` above, but for an absolute path OUTSIDE the
# worker's cwd rather than a relative one inside it, so it uses Claude
# Code's ``//<abs-path>`` absolute-path permission marker (the same syntax
# ``_DENY_PATTERN_RE`` below already recognises in settings.json deny
# rules).
def _base_checkout_write_guard_tools(repo_path: str) -> list[str]:
    """Return ``--disallowedTools`` patterns blocking Edit/Write anywhere
    under the shared base checkout *repo_path*.

    Pure function, easy to test in isolation. Returns ``[]`` for an empty or
    non-absolute (after expansion) *repo_path* (defensive — every real spec
    resolves to an absolute one) so callers can unconditionally combine the
    result with ``_sealed_write_guard_tools``.

    *repo_path* is expanded with ``Path.expanduser()`` before the
    absolute-path check: production ``spec.repo_path`` is the raw string
    straight from ``coordinator.yml``'s ``machines[].repo_paths``, and this
    project's own ``coordinator.example.yml`` documents that field with
    tilde-shorthand (e.g. ``~/src/claude-coordinator``) — ``dispatch.py``
    sends it over the wire unexpanded, and neither ``AssignmentSpec`` nor the
    ``/assign`` handler normalizes it. Without expansion here, a tilde-form
    *repo_path* silently produces no patterns at all, reproducing the exact
    silent-escape failure #1642 exists to close, inside the fix itself.
    Every other real filesystem use of ``spec.repo_path`` in this module
    (``AgentServer.assign``, ``_cleanup_worktree_locked``, and others) already
    calls ``Path(...).expanduser()`` first — this mirrors that.

    Claude Code's ``//<abs-path>`` marker already embeds the path's leading
    ``/`` in the doubled slash — i.e. absolute path ``/home/john/src/api``
    becomes ``Edit(//home/john/src/api/**)``, NOT
    ``Edit(///home/john/src/api/**)`` — so the leading ``/`` is stripped
    before splicing *repo_path* into the pattern (mirrors
    ``_deny_pattern_blocks_path``'s inverse: ``raw = "/" + m.group(2)``).
    """
    if not repo_path:
        return []
    normalized = str(Path(repo_path).expanduser()).rstrip("/")
    if not normalized.startswith("/"):
        return []
    body = normalized[1:]
    if not body:
        return []
    return [f"Edit(//{body}/**)", f"Write(//{body}/**)"]


# ── #1445: worktree-writability preflight ───────────────────────────────────
#
# A worker's ability to write into its own worktree is a fleet invariant, not
# a per-machine preference — see #1445 for the incident this guards against:
# a host-local `.claude/settings.local.json` deny rule blanketing
# `~/.coord/**` (added to stop an OPERATOR's interactive session from
# editing coordinator.yml/coord.db) silently also blocked every worker's own
# worktree under `~/.coord/worktrees/<id>/`, burning a full $5.23 session
# that reasoned, designed, and only discovered at the very end that it could
# not save anything. `default_worker_command`'s `--setting-sources user`
# (above) closes off the specific mechanism (workers no longer load
# project/local settings at all), but this preflight check is kept as a
# defense-in-depth: it also catches a blanket deny rule living in the
# machine's *user*-level settings (`~/.claude/settings.json`, still loaded)
# and plain OS-level write failures (read-only mount, wrong ownership, full
# disk) that have nothing to do with Claude Code at all.
#
# #2462 EMERGENCY REVERT (2026-08-20): #2462 briefly switched this to
# `--bare` to also close the hooks/.mcp.json leak (a never-trusted repo's
# `.claude/hooks/` and `.mcp.json` still loading/connecting under
# `--setting-sources user`, since that flag only governs settings.json).
# `--bare` also unconditionally disables reading OAuth credentials / the
# system keychain — this fleet authenticates headless dispatch via
# `claude login`/OAuth (CLAUDE.md: "No API key needed... runs on a Max/Pro
# subscription via OAuth"), not `ANTHROPIC_API_KEY`, so every worker
# dispatch on every machine started failing at turn 1 with "Not logged in"
# within the hour it went live (misreported fleet-wide as generic
# `api_error`). Reverted back to `--setting-sources user` to restore
# dispatch immediately. The hooks/.mcp.json leak this was meant to close was
# real; #2820 closed the `.mcp.json`/MCP-server half of it via
# `--strict-mcp-config` in `default_worker_command` (no OAuth side-effect —
# it only strips MCP server definitions, not hooks). The hooks half is
# still open — re-closing it needs a fix that doesn't require
# `ANTHROPIC_API_KEY`/an `apiKeyHelper` (e.g. explicit `--settings '{}'`
# plus verifying whether hooks can be suppressed without full `--bare`),
# tracked as a fresh follow-up rather than re-landing this as-is.
_DENY_PATTERN_RE = re.compile(r"^(Edit|Write)\(//(.+)\)$")


def _deny_pattern_blocks_path(pattern: str, path: Path) -> bool:
    """True if permission *pattern* (an Edit(...)/Write(...) deny entry) would
    block Claude Code's Edit/Write tools somewhere under *path*.

    Only recognises the specific shape this issue is about: an absolute-path
    pattern using Claude Code's ``//<abs-path>`` marker, optionally with a
    trailing ``/**`` (or ``/*``) wildcard blanketing a whole subtree — e.g.
    ``Write(//home/john/.coord/**)``. Narrower, relative, or mid-pattern-glob
    entries are deliberately not matched: a false negative here just means
    the plain OS-level write probe (which still runs) is the only guard,
    whereas a false positive would incorrectly refuse a machine that is
    actually fine. *path* must be absolute.
    """
    m = _DENY_PATTERN_RE.match(pattern)
    if not m:
        return False
    raw = "/" + m.group(2)
    if raw.endswith("/**"):
        base = raw[: -len("/**")]
    elif raw.endswith("/*"):
        base = raw[: -len("/*")]
    else:
        base = raw
    base_path = Path(base)
    try:
        path.relative_to(base_path)
        return True
    except ValueError:
        return False


def _iter_deny_patterns(settings: dict) -> list[str]:
    """Return the string entries of ``settings["permissions"]["deny"]``."""
    perms = settings.get("permissions")
    if not isinstance(perms, dict):
        return []
    deny = perms.get("deny")
    if not isinstance(deny, list):
        return []
    return [d for d in deny if isinstance(d, str)]


def _default_deny_settings_files() -> list[Path]:
    """Production default for the real ``~/.claude/settings.json`` of
    whoever's machine this process runs on.

    Factored into its own function (rather than inlining ``Path.home()`` in
    the signature) so it is a single monkeypatchable seam: every caller that
    doesn't pass an explicit ``settings_files`` — :func:`check_worktree_writable`,
    ``AgentServer.assign()``, ``coord diagnose --orphan-worktrees``, and
    :func:`worker_plugin_settings_override` (#4531) alike — funnels through
    here. Tests patch this one function (see ``tests/conftest.py``'s
    ``_no_worktree_writable_deny_scan``) instead of threading an override
    through every call site, mirroring how ``_no_agent_health_probe`` stubs
    ``_fetch_agent_advertised_repos`` rather than parameterizing every
    ``dispatch_review`` call.
    """
    return [Path.home() / ".claude" / "settings.json"]


def find_blocking_deny_rule(
    worktree_path: Path, *, settings_files: Iterable[Path] | None = None
) -> str | None:
    """Scan Claude Code settings files for a deny rule blocking *worktree_path*.

    Defaults to scanning just the machine's user-level settings
    (``~/.claude/settings.json``) — the one settings source a worker still
    loads after the ``--setting-sources user`` restriction in
    :func:`default_worker_command`; a checkout-local
    ``.claude/settings.local.json`` can no longer reach a worker at all, so
    it is intentionally not scanned here.

    Returns a human-readable ``"'<pattern>' in <file>"`` message for the
    first matching rule found, or ``None`` when no scanned file carries one
    (including when a file is absent or fails to parse as JSON — this is a
    best-effort advisory check, not a security boundary).
    """
    if settings_files is None:
        settings_files = _default_deny_settings_files()

    worktree_path = worktree_path.expanduser()
    for settings_path in settings_files:
        try:
            raw = settings_path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        for pattern in _iter_deny_patterns(data):
            if _deny_pattern_blocks_path(pattern, worktree_path):
                return f"{pattern!r} in {settings_path}"
    return None


def check_worktree_writable(
    worktree_path: Path, *, settings_files: Iterable[Path] | None = None
) -> str | None:
    """Preflight probe (#1445): can a worker actually write into its own worktree?

    Two checks, catching two different failure classes:

    1. A plain OS-level create/delete probe — catches real filesystem issues
       (read-only mount, wrong ownership, full disk) that would block ANY
       process, Claude Code or not.
    2. :func:`find_blocking_deny_rule` — catches a Claude Code permission
       rule that blocks only Edit/Write *tool calls* while the OS-level
       probe above succeeds fine (the #1445 incident itself).

    Returns ``None`` when both checks are clear, or a human-readable message
    identifying the failure — naming the path and, for a deny-rule hit, the
    exact rule and file — suitable for an assignment error or a `coord
    diagnose` line. Call this **before** spawning a worker into
    *worktree_path*, not after.

    *settings_files* overrides which settings file(s) :func:`find_blocking_deny_rule`
    scans (default: the machine's ``~/.claude/settings.json``) — mainly for
    tests; production callers should leave it unset.
    """
    worktree_path = worktree_path.expanduser()
    try:
        worktree_path.mkdir(parents=True, exist_ok=True)
        probe = worktree_path / f".coord-write-probe-{os.getpid()}"
        probe.write_text("probe", encoding="utf-8")
        probe.unlink()
    except OSError as e:
        return f"cannot write to {worktree_path}: {e}"

    blocked_by = find_blocking_deny_rule(worktree_path, settings_files=settings_files)
    if blocked_by is not None:
        return (
            f"a Claude Code permission rule denies Edit/Write under "
            f"{worktree_path}: {blocked_by}"
        )
    return None


def _claude_md_system_prompt_suffix(repo_path: str) -> str:
    """Return a system-prompt suffix embedding the target repo's CLAUDE.md.

    Worker dispatch below passes ``--setting-sources user`` — **not**
    ``--bare``, which #2462 tried and reverted same-day (see the long
    comment in :func:`default_worker_command`). ``--setting-sources user``
    suppresses Claude Code's own project-level CLAUDE.md auto-discovery
    (along with project/local settings.json) just as thoroughly as
    ``--bare`` would have, for this one mechanism. #2820 measured it
    directly with four controlled probes: an empty dir and a real repo
    checkout, both under ``--setting-sources user``, differ by only ~200
    prompt-framing tokens (22,489 vs 22,686) — essentially no CLAUDE.md
    content leaking through. The same repo under Claude Code's *default*
    setting sources adds ~7,675 tokens (30,361) for the auto-discovered
    file. So this function is **not** defense-in-depth alongside some
    still-running ambient auto-discovery — it is the **only** mechanism
    that delivers the target repo's CLAUDE.md to a work-shaped ``-p`` leg.
    Nothing else in a work-shaped leg's briefing embeds the target repo's
    actual CLAUDE.md text, so without this a worker would silently lose
    every per-repo convention, testing rule, and sealed-path note that
    isn't hardcoded into the repo-agnostic ``WORKER_SYSTEM_PROMPT`` — with
    no error and no test failing to surface the loss.

    Mirrors :func:`coord.review.read_repo_claude_md`, which the review leg
    already uses for the same reason (a review must never run blind to
    CLAUDE.md) — this repo's own CLAUDE.md says it is "loaded into every
    worker leg, every review leg, and every coordinator session", so the
    work-shaped legs need the identical defensive read now that ambient
    discovery is gone. Returns ``""`` (a no-op suffix) when the repo has no
    CLAUDE.md or it can't be read.
    """
    from coord.review import read_repo_claude_md  # noqa: PLC0415

    claude_md = read_repo_claude_md(Path(repo_path).expanduser())
    if not claude_md:
        return ""
    return "\n\n## Project rules (from CLAUDE.md)\n\n" + claude_md.strip() + "\n"


def _workflow_review_briefing(spec: "AssignmentSpec") -> str:
    """#4234: the in-leg review phase's user-message briefing.

    Unlike the EXTERNAL Review leg (a different machine with no worktree of
    its own, briefed with a diff/commit history fetched over the GitHub
    API), this phase runs in the SAME worktree the implement/fix phase just
    committed to — so it is pointed at ``git diff`` directly rather than
    carrying the diff text itself. The system prompt (``REVIEWER_SYSTEM_
    PROMPT``, selected automatically by the ``type="review"`` branch in
    ``ClaudeProvider.build_command``/``default_worker_command``) already
    covers the review process and the ``REVIEW_VERDICT``/``END_REVIEW``
    format contract — this briefing only needs to say WHAT to look at.

    Diffs against ``origin/{spec.branch or 'main'}`` — the SAME base
    ``_setup_worktree``/``_commits_ahead``/``_reap`` already treat as this
    leg's canonical one (#255: the worktree is cut from the origin ref, not
    the local one), rather than re-deriving a second, independent answer
    from ``refs/remotes/origin/HEAD`` that can disagree with it (a repo
    configured with a non-``main`` ``default_branch:``, or simply a stale
    local default-branch ref) and point the reviewer at the wrong base.

    #4247 (part 9 of #4220 Phase 2): when `spec.briefing` carries a
    ``## Riding along`` section (`coord.dispatch.ride_along_briefing_block`,
    #4246), this adds one instruction naming every rider — judge the diff
    against the anchor's acceptance AND each rider's own, and emit one
    ``RIDE_ALONG:`` line per rider in the review body. `coord.workflow_leg.
    decide_review_verdict` reads those lines (`parse_ride_along_coverage`)
    and fails closed when one is missing, so a rider whose acceptance the
    diff never touched can never ride an in-leg approve to a close.
    """
    from coord.workflow_leg import parse_riding_along  # noqa: PLC0415

    default_branch = f"origin/{spec.branch or 'main'}"
    riders = parse_riding_along(spec.briefing)
    rider_instruction = ""
    if riders:
        rider_list = ", ".join(f"#{member}" for member in riders)
        rider_instruction = (
            "\n\nThis leg's briefing also carries ride-along member(s) "
            f"{rider_list} (#4246/#4247) — see its own \"## Riding along\" "
            "section for each one's full acceptance criteria. Judge the "
            "diff against the ANCHOR issue's acceptance AND every listed "
            "member's acceptance, not just the anchor's. For EVERY member "
            "listed there, emit exactly one line in your review body: "
            "`RIDE_ALONG: #M addressed` if the diff satisfies that "
            "member's own acceptance, or `RIDE_ALONG: #M unaddressed: "
            "<what is missing>` otherwise — a member you say nothing "
            "about is treated as unaddressed, so do not omit any."
        )
    return (
        f"Review the diff on the current git branch in this working "
        f"directory, for issue #{spec.issue_number}: {spec.issue_title}\n\n"
        f"Run `git diff {default_branch}...HEAD` (and `git log "
        f"{default_branch}..HEAD` for the commit history) to see the full "
        "diff under review — it is NOT included in this message. Follow "
        "your system prompt's review process and format contract exactly."
        f"{rider_instruction}\n\n"
        "Original issue briefing, for context on what this diff is meant "
        f"to do:\n\n{spec.briefing}"
    )


def _workflow_fix_briefing(spec: "AssignmentSpec", findings: object | None) -> str:
    """#4234: the in-leg fix phase's user-message briefing — the adversarial
    review's own findings, verbatim, the same way any other fix leg's
    briefing elsewhere in this codebase carries forward a prior review's
    findings.

    #4247: when the leg carries ride-along members, names every one the
    prior review left uncovered (no `RIDE_ALONG: #M addressed` line) ahead
    of the findings body — `decide_review_verdict` already forced this fix
    round for exactly that reason, so the worker needs to know WHICH
    member(s), not just that the review was blocking. Calls
    `coord.workflow_leg._uncovered_riders` — the SAME helper
    `decide_review_verdict` and `run_workflow_leg`'s bound-reached branch
    use — rather than re-deriving the answer, so all three can never name
    a different member set for the same review (#2096: one question, one
    answer).
    """
    from coord.workflow_leg import (  # noqa: PLC0415
        _uncovered_riders,
        parse_riding_along,
    )

    body = getattr(findings, "body", None) if findings is not None else None
    riders = parse_riding_along(spec.briefing)
    uncovered = _uncovered_riders(findings, riders)
    if not body:
        body = (
            "(No structured findings were captured from the in-leg review "
            "session's transcript.) Re-read the diff on this branch "
            "yourself and fix anything that looks wrong before pushing "
            "again."
        )
    uncovered_notice = ""
    if uncovered:
        member_list = ", ".join(f"#{member}" for member in uncovered)
        uncovered_notice = (
            "The in-leg review could not confirm acceptance coverage for "
            f"ride-along member(s) {member_list} (#4246/#4247) — address "
            "each one's own acceptance criteria (see this leg's \"## "
            "Riding along\" briefing section) in addition to the findings "
            "below.\n\n"
        )
    return (
        f"An adversarial review of your diff for issue #{spec.issue_number}: "
        f"{spec.issue_title} requested changes. Address every blocking "
        "finding below, then commit and push your fix to this SAME branch "
        "before ending your session.\n\n" + uncovered_notice + body
    )


def _workflow_leg_system_prompt_suffix() -> str:
    """Return the system-prompt suffix for an opted-in workflow leg (#3681).

    Only appended when ``spec.workflow`` is True — every other leg (the
    overwhelming majority) is completely unaffected. Tells the worker to run
    its assignment as a Claude Code *workflow* (multiple agents: implement
    then adversarial-review then fix, chained inside this one ``claude -p``
    invocation) instead of just editing and stopping, to wait for the
    workflow to actually finish before writing its own final message, and
    that the ONE-SHOT / commit-and-push-before-final-message rules above
    still apply in full once the workflow completes.

    Item 5 of #3681: the workflow's own in-workflow review step must grade
    against coord's real reviewer rules, not lenses the worker invents on
    the spot — on #3676 a hand-run workflow used generic review lenses and
    missed the exact #2096 duplication pattern (a duplicated helper plus a
    hardcoded port) that coord's own external Review leg caught immediately
    after. So this text is built from ``REVIEWER_SYSTEM_PROMPT`` itself — the
    SAME source :func:`coord.review.default_worker_command`'s review branch
    hands a dispatched Review leg (see the ``elif spec.type == "review"``
    branch above) — never a second, hand-copied description of what a
    reviewer checks (#2096: one question, one answer).

    #3730 adds three more guardrails on top of #3681's Workflow/Task
    un-denial, each a system-prompt-level mitigation rather than a new CLI
    flag (no documented, stable way to express any of the three as
    ``--settings``/``--allowedTools`` was found):

    * isolation — the leg already runs inside its own dedicated worktree;
      a workflow subagent that additionally requests ``isolation:
      "worktree"``/``"remote"`` would nest a second worktree inside it,
      risking collision with the leg's own base-checkout guard and the
      graphify symlink. Subagents must stay in the leg's own working
      directory instead.
    * fail-fast — a Workflow invocation that still gets denied (e.g. the
      confirmation dialog auto-denies despite the --allowedTools grant)
      must not be retried; retrying was observed to thrash into the
      fleet's rapid-refill cost breaker. The leg must fall back to
      performing the assignment directly, as a normal non-workflow leg
      would.
    * size — a small, bounded workflow (few agents/phases) keeps cost and
      token usage predictable; ``WORK_AUTOCOMPACT_TOKENS`` is still the
      hard backstop regardless.
    """
    from coord.review import REVIEWER_SYSTEM_PROMPT  # noqa: PLC0415

    return (
        "\n\n## Running this assignment as a workflow (#3681)\n\n"
        "This leg has been opted in to running as a Claude Code *workflow*: "
        "multiple agents chained inside this one session — implement, then "
        "an adversarial review step, then fix — rather than a single pass. "
        "Start the workflow for your assignment and let it run to "
        "completion; do not treat the workflow's own first progress update "
        "as your final answer, and do not write your own final message "
        "until the workflow itself has actually finished. The ONE-SHOT "
        "rules above still apply in full: once the workflow completes, "
        "`git add`/`git commit`/`git push origin HEAD` still happen BEFORE "
        "your final message, exactly as they would for a non-workflow leg.\n\n"
        "The workflow's own final review step must grade your diff with "
        "coord's real reviewer rules — not lenses you write yourself. Use "
        "exactly the following as that review step's system prompt/lens "
        "(this is the identical text coord's own dispatched Review leg "
        "receives for this repo, byte for byte):\n\n"
        "-----\n" + REVIEWER_SYSTEM_PROMPT + "\n-----\n\n"
        "Three more rules for this workflow specifically (#3730):\n\n"
        "1. Isolation: this leg already runs inside its own dedicated git "
        "worktree. Do NOT give any agent in your workflow script "
        "`isolation: \"worktree\"` or `isolation: \"remote\"` — that would "
        "nest a second worktree inside the one you're already in, which is "
        "unsupported here and risks colliding with this leg's own "
        "base-checkout guard. Leave isolation unset (or `\"none\"`) so every "
        "subagent shares this leg's own working directory.\n"
        "2. Fail fast: if starting the workflow (or the Workflow tool call "
        "itself) is ever denied, do NOT retry it — retrying has thrashed "
        "other legs into the fleet's cost circuit breaker. Immediately fall "
        "back to completing this assignment directly yourself, exactly as a "
        "non-workflow leg would, and say so in your final message.\n"
        "3. Keep it small: use the fewest agents/phases that can do the "
        "job (e.g. implement, review, fix — not a long chain). This leg "
        "still has its own hard context/cost caps regardless, but a small "
        "workflow keeps you well inside them.\n"
    )


def _tranche_template_text() -> str:
    """Return the literal contents of ``tranche_template.js``.

    Read relative to this module's own file, not the current working
    directory — `coord` reaches a worker machine as a PyPI install with no
    source checkout to read from (the same reasoning `pyproject.toml`'s
    `templates/*` package-data entry documents), so this must resolve
    against the installed package, not a repo-relative path.

    Read as UTF-8 explicitly: the template's prose uses non-Latin-1
    characters (em dashes, `→`), so relying on the platform default
    encoding raises ``UnicodeDecodeError`` on Windows (#2682).
    """
    return (Path(__file__).parent / "tranche_template.js").read_text(
        encoding="utf-8"
    )


def _tranche_leg_system_prompt_suffix() -> str:
    """Return the system-prompt suffix for an opted-in tranche leg (#4128).

    Only appended when ``spec.tranche`` is True, and only ever ON TOP OF
    :func:`_workflow_leg_system_prompt_suffix` (every tranche leg is also a
    workflow leg — see ``is_workflow_leg``) — this adds the canned recipe,
    the generic function still supplies the isolation/fail-fast/size
    guardrails that apply to any Workflow-tool invocation regardless of
    which script runs.

    Embeds `tranche_template.js` as literal text, the same "single source
    of truth embedded verbatim, not re-described" pattern
    `_workflow_leg_system_prompt_suffix` already uses for
    `REVIEWER_SYSTEM_PROMPT` (#2096: a worker re-describing the recipe from
    memory is exactly the kind of second, drifting implementation that
    pattern exists to avoid).
    """
    return (
        "\n\n## Using the canned tranche template (#4128)\n\n"
        "This leg has additionally been opted in to the pilot tranche "
        "template: a fixed implement -> integrate -> review -> fix recipe "
        "for a batch of sibling children sharing one base SHA, instead of "
        "a workflow structure you design yourself. Use the following as "
        "the starting point for your Workflow-tool script, adapting it "
        "with THIS issue's specific children, pinned base SHA, and prep "
        "pack (recipe/precedent commits/known base failures) in place of "
        "its placeholders — do not invent a different phase structure:\n\n"
        "-----\n" + _tranche_template_text() + "\n-----\n\n"
        "An implementer result that cannot be parsed against the template's "
        "structured-result contract must be treated as failed (fail "
        "closed), never silently skipped or treated as success.\n"
    )


# #3420: every `claude -p` leg loads the full JSON schema for all built-in
# tools regardless of `--allowedTools`, which is a *permission* filter, not a
# tool-surface one — a leg with `Read,Bash` in `--allowedTools` still pays
# the prompt-token cost of the `Workflow`/`Skill`/etc. schemas it can never
# call. Measured with controlled `claude -p` probes on this repo's own
# `default_worker_command` flags (Claude Code 2.1.278, `type="work"`): the
# schemas for these tools cost 12,134 tokens/turn (44% of the static
# prefix), re-read at cache-read rates on every turn of every leg. None of
# them has a legitimate use from a headless coord leg:
#   - `Workflow`: requires explicit user opt-in; a headless leg has no user.
#   - `Skill`: all `coord` skills are operator-only runbooks.
#   - `ScheduleWakeup`: every leg is one-shot (WORKER_SYSTEM_PROMPT's
#     ONE-SHOT section, #1394) — there is no future turn to wake up into.
#   - `Task`: CLAUDE.md mandates `graphify query` + grep for navigation
#     instead of spawning a subagent.
#   - `ReportFindings`, `ListAgents`: unreferenced by any coord system
#     prompt; no fleet-messaging or review-findings-reporting surface is
#     exposed to a leg.
#   - The remainder (`Cron*`, `DesignSync`, `EnterWorktree`/`ExitWorktree`,
#     `NotebookEdit`, `PushNotification`, `RemoteTrigger`, `SendMessage`):
#     operator/coordinator-session tools with no worker-leg counterpart —
#     already deferred behind `ToolSearch` so each costs only ~6-9 tokens,
#     but included for a consistent, minimal tool surface.
#
# Deliberately EXCLUDED, despite being equally unusable:
#   - `Monitor`: 0 marginal token cost, and WORKER_SYSTEM_PROMPT's ONE-SHOT
#     polling guidance depends on it (it's the sanctioned way to await a
#     backgrounded command in bounded steps).
#   - `ToolSearch`: cheap on its own, and removing it is untested — it's the
#     mechanism that resolves every deferred tool name at all.
#   - `TaskOutput`/`TaskStop`: look like `Task`'s output/cancel pair at
#     first glance, but WORKER_SYSTEM_PROMPT's ONE-SHOT section and
#     coord/smoke.py's SMOKE_SYSTEM_PROMPT both explicitly teach
#     `TaskOutput` as the bounded-poll alternative to `Monitor` for a
#     backgrounded Bash command (`run_in_background`) — disallowing it
#     would make that documented guidance a dead end. `TaskStop` is kept
#     alongside it since it's the same background-job-management pair.
#   - `WebFetch`/`WebSearch`: ~6 tokens each either way (negligible), and a
#     worker may legitimately need to look up library docs or an error
#     message mid-task — kept allowed rather than trading real capability
#     for a rounding error in prompt size.
UNUSABLE_TOOL_SCHEMAS: list[str] = [
    "Workflow",
    "Skill",
    "ScheduleWakeup",
    "Task",
    "ReportFindings",
    "ListAgents",
    "CronCreate",
    "CronDelete",
    "CronList",
    "DesignSync",
    "EnterWorktree",
    "ExitWorktree",
    "NotebookEdit",
    "PushNotification",
    "RemoteTrigger",
    "SendMessage",
]


def worker_disallowed_tools(spec: AssignmentSpec, allowed_tools: str) -> list[str]:
    """Return the ordered ``--disallowedTools`` entries for *spec*.

    **Single source of truth.** Both argv builders that emit
    ``--disallowedTools`` — :func:`default_worker_command` and
    :meth:`coord.providers.claude.ClaudeProvider.build_command` — call
    this, rather than each reimplementing the same four-layer stack. The
    two previously transcribed the logic independently, which is exactly
    how #3420's ``UNUSABLE_TOOL_SCHEMAS`` layer landed in one and not the
    other; the parity suite in ``tests/test_providers.py`` caught it, but
    a shared function makes the divergence unrepresentable instead of
    merely detectable.

    Layers, in argv order (each skips entries an earlier layer already
    added, so the result is de-duplicated but order-stable):

    1. #3420 ``UNUSABLE_TOOL_SCHEMAS`` — unconditional, every spec type,
       EXCEPT ``Workflow`` (and ``Task``, needed for the workflow's own
       subagents) are omitted when ``spec.workflow`` is True (#3681) — the
       whole point of a workflow leg is running ``Workflow``.
    2. #1315 sealed-oracle write guard, from ``spec.files_forbidden``.
    3. #1642 base-checkout write guard — only when *allowed_tools*
       actually grants ``Edit``; for the Read/Bash-only chat types the
       guard would be a no-op cluttering the argv.
    4. #2461 ``REVIEW_DENY_COMMANDS`` — only for ``spec.type ==
       "review"``, wiring the mutating-command deny list into the
       CLI-enforced flag and not just the soft prompt reminder.
    5. #3663 ``WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS`` — whichever of
       those patterns are already present in ``spec.deny_commands`` (set
       by :func:`deny_commands_for_machine` at dispatch time, when the
       target machine declares the ``windows`` capability), promoted from
       the soft prompt reminder every spec type already gets via
       ``build_deny_prompt(spec.deny_commands)`` to the same CLI-enforced
       flag — a prompt rule alone was proven insufficient (the dell64
       worker this guard exists for ran the forbidden command ~40 times
       with that exact FORBIDDEN COMMANDS section already in its system
       prompt).

    Args:
        spec: The assignment being dispatched.
        allowed_tools: The ``--allowedTools`` value computed for this
            spec — inspected for ``Edit`` to decide layer 3. Passing the
            caller's own computed value (rather than re-deriving it here)
            keeps the two flags consistent even when a caller overrides
            ``--allowedTools`` explicitly, as ``build_command`` allows.

    Returns:
        A fresh list; callers may mutate it. Empty only in the
        impossible case where every layer contributes nothing — since
        #3420, layer 1 is unconditional, so in practice this is always
        non-empty and ``--disallowedTools`` is always emitted.
    """
    # #3420: strip the unusable-tool schemas from every spec type, including
    # the Read/Bash-only chat legs (plan, refinement, test-chat,
    # new-issue-chat, smoke, review) — they carry the same
    # Workflow/Skill/Task/etc. schemas as a work leg and benefit identically.
    # This is FIRST so the guards below, which each append to this same
    # list, keep working unchanged.
    if spec.workflow:
        # #3681: a workflow leg's whole point is running `Workflow` (and its
        # subagents via `Task`) — un-disallow just those two, leaving every
        # other #3420 schema (and every other leg type's behavior) unchanged.
        disallowed_tools = [
            t for t in UNUSABLE_TOOL_SCHEMAS if t not in ("Workflow", "Task")
        ]
    else:
        disallowed_tools = list(UNUSABLE_TOOL_SCHEMAS)
    # #1315: structural sealing enforcement — see _sealed_write_guard_tools.
    for pattern in _sealed_write_guard_tools(spec.files_forbidden):
        if pattern not in disallowed_tools:
            disallowed_tools.append(pattern)
    # #1642: block Edit/Write on the shared base checkout for any spec.type
    # that actually gets Edit/Write in --allowedTools — the Read/Bash-only
    # chat types can't touch files regardless, and adding the guard there
    # would be a no-op cluttering their argv for nothing.
    if "Edit" in allowed_tools:
        for pattern in _base_checkout_write_guard_tools(spec.repo_path):
            if pattern not in disallowed_tools:
                disallowed_tools.append(pattern)
    # #2461: review gets its mutating-command deny list wired into
    # --disallowedTools too, not just the soft system-prompt reminder from
    # build_deny_prompt — the CLI enforces this one even if the model
    # decides to ignore its own prompt.
    if spec.type == "review":
        for pattern in REVIEW_DENY_COMMANDS:
            if pattern not in disallowed_tools:
                disallowed_tools.append(pattern)
    # #3663: hard-enforce the Windows image-name-kill guard too, for any
    # spec type — it's only ever present in spec.deny_commands when
    # deny_commands_for_machine added it for a `windows`-capable target,
    # so this is a no-op for every other dispatch.
    for pattern in WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS:
        if pattern in spec.deny_commands and pattern not in disallowed_tools:
            disallowed_tools.append(pattern)
    return disallowed_tools


def _operator_enabled_plugins(settings_files: Iterable[Path] | None = None) -> dict[str, bool]:
    """Collect every plugin key the operator has enabled, each mapped to
    ``False``.

    Claude Code's settings layers merge rather than replace: a higher-scope
    ``enabledPlugins`` object combines with, rather than overwrites, a
    lower-scope one, so passing an *empty* ``{"enabledPlugins": {}}``
    override leaves every already-enabled key untouched. Disabling a plugin
    requires setting its own key to ``False`` explicitly — this reads the
    same ``~/.claude/settings.json`` :func:`_default_deny_settings_files`
    already scans for deny rules and returns exactly the keys needed to do
    that, for :func:`worker_plugin_settings_override` to turn into an
    override.

    Best-effort, matching :func:`find_blocking_deny_rule`'s treatment of the
    same file: a missing file, unreadable file, invalid JSON, or a
    non-object ``enabledPlugins`` value is skipped rather than raised.
    """
    if settings_files is None:
        settings_files = _default_deny_settings_files()
    disabled: dict[str, bool] = {}
    for settings_path in settings_files:
        try:
            raw = settings_path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        enabled = data.get("enabledPlugins")
        if not isinstance(enabled, dict):
            continue
        for key in enabled:
            if isinstance(key, str):
                disabled[key] = False
    return disabled


def worker_plugin_settings_override(spec: AssignmentSpec) -> str | None:
    """Return the ``--settings`` JSON value that suppresses this leg's
    Claude Code plugins, or ``None`` when *spec* opts back in.

    **Single source of truth**, called by both :func:`default_worker_command`
    and :meth:`coord.providers.claude.ClaudeProvider.build_command` (#4531),
    mirroring :func:`worker_disallowed_tools`'s shared-function pattern.

    ``spec.worker_plugins`` (from ``Repo.worker_plugins``) is the per-repo
    opt-in: once set, this returns ``None`` and the caller omits ``--settings``
    entirely, so the operator's plugins load exactly as they did before this
    field existed. Otherwise this returns an ``enabledPlugins`` override that
    maps every plugin key found in the operator's own
    ``~/.claude/settings.json`` (via :func:`_operator_enabled_plugins`) to
    ``False`` — not an empty object, which a settings-layer *merge* would
    leave without effect (see that function's docstring).
    """
    if spec.worker_plugins:
        return None
    return json.dumps({"enabledPlugins": _operator_enabled_plugins()})


def default_worker_command(spec: AssignmentSpec, *, binary: str = DEFAULT_WORKER_BINARY) -> list[str]:
    """Build the argv for invoking the worker on this assignment.

    Uses ``--output-format stream-json --verbose`` for structured one-event-
    per-line log output that :mod:`coord.worker_events` parses for real-time
    observability.  Also uses ``--input-format stream-json`` so the worker
    reads turn-by-turn user messages from stdin — the orchestrator writes
    the initial briefing as a JSON line in :meth:`AgentServer._spawn`, and
    can later inject additional messages via :meth:`AgentServer.inject_message`.

    For ``type="plan"`` specs the worker gets :data:`WORKER_PLAN_PROMPT` as
    its system prompt and only ``Read,Bash`` in ``--allowedTools`` — no
    Edit/Write tools so it cannot modify the repository.

    For ``type="smoke"`` specs the worker gets ``Read,Bash`` only — no
    Edit/Write, and deliberately no ``Monitor`` (#2301): a smoke leg is a
    one-shot ``claude -p`` session, and ``Monitor`` ends the turn to await a
    notification that can never arrive in time to resume it, which silently
    kills a backgrounded smoke suite mid-run and leaves no verdict printed.

    #3672: ``autocompact_tokens`` is set (to :data:`WORK_AUTOCOMPACT_TOKENS`)
    only by the catch-all ``else`` branch below (work/fix/conflict-fix/
    test-author — the same "work-shaped" set :func:`coord.review.
    read_repo_claude_md`'s docstring names) and threaded into ``--autocompact``
    at the bottom. Every other branch leaves it ``None``, so a plan/chat/
    smoke/review leg's argv is byte-for-byte unchanged.
    """
    autocompact_tokens: str | None = None
    if spec.type == "plan":
        system_prompt = spec.system_prompt if spec.system_prompt else WORKER_PLAN_PROMPT
        # `--setting-sources user` (below) drops CLAUDE.md auto-discovery; a
        # plan leg still needs the target repo's conventions to plan
        # against. See _claude_md_system_prompt_suffix for what the flag
        # actually does and the measured numbers behind it.
        system_prompt += _claude_md_system_prompt_suffix(spec.repo_path)
        allowed_tools = "Read,Bash"
    elif spec.type == "refinement":
        # #264: refinement is a developer-driven chat for scoping an issue.
        # Read-only — no Edit/Write/Bash, since this session must not mutate
        # the repo or shell out to gh.  The developer drives the conversation
        # via inject_message; the worker just asks clarifying questions.
        system_prompt = spec.system_prompt if spec.system_prompt else REFINEMENT_SYSTEM_PROMPT
        allowed_tools = "Read"
    elif spec.type == "test-chat":
        # #314 Phase B: test-stage chat for validating a completed work
        # assignment.  Allows Read + Bash for read-only diagnostics (builds,
        # tests, lint) but blocks write-side commands via deny_commands.
        system_prompt = spec.system_prompt if spec.system_prompt else TEST_CHAT_SYSTEM_PROMPT
        system_prompt += build_deny_prompt(spec.deny_commands)
        allowed_tools = "Read,Bash"
    elif spec.type == "new-issue-chat":
        # #316: new-issue-chat helps the developer draft a new GitHub issue.
        # Read + Bash allowed (read-only lookups like grep/find/gh issue list);
        # a deny list blocks all mutations (gh issue create, git push, etc.)
        # so the coordinator's TUI handles the actual gh submission.
        system_prompt = spec.system_prompt if spec.system_prompt else NEW_ISSUE_CHAT_SYSTEM_PROMPT
        system_prompt += build_deny_prompt(NEW_ISSUE_CHAT_DENY_COMMANDS)
        # #352: append per-repo new-issue guidance when provided.
        if spec.new_issue_guidance:
            system_prompt += (
                "\n\nThe user's repo has the following guidance for new-issue drafts. "
                "Follow it: ask focused questions matched to the required sections, "
                "then produce a finalised issue body using the same structure. "
                "Do not invent sections that aren't there; do not omit required sections "
                "(mark them `(TBD)` if the conversation hasn't covered them yet).\n\n"
                + spec.new_issue_guidance
            )
        allowed_tools = "Read,Bash"
    elif spec.type == "milestone-chat":
        # #770 (Phase 2 of #767): milestone-steward chat that proposes and
        # (once confirmed) writes the tracking issue's `## Work order`
        # block. Read+Bash so it can run `coord milestone order` /
        # `write-order`; a deny list blocks raw `gh` mutations and
        # unrelated `coord` write commands — see WRITE_CAPABLE_SPEC_TYPES,
        # this is a mutating type unlike the other chats above.
        system_prompt = spec.system_prompt if spec.system_prompt else MILESTONE_CHAT_SYSTEM_PROMPT
        system_prompt += build_deny_prompt(MILESTONE_CHAT_DENY_COMMANDS)
        allowed_tools = "Read,Bash"
    elif spec.type == "decomposition-chat":
        # #2533 (ms-67 contract §4c): pull an approved portal submission
        # into a briefed session that decides oracle-loop-shaped-or-not,
        # files issue(s) via `coord issue create`, queues them via `coord
        # drive-queue add`, and records `coord portal link` — a mutating
        # chat type like milestone-chat above, with its own narrow deny
        # list (see DECOMPOSITION_CHAT_DENY_COMMANDS) rather than
        # new-issue-chat's blanket one, since this session's whole job is
        # to write via those specific `coord` commands.
        system_prompt = (
            spec.system_prompt if spec.system_prompt else DECOMPOSITION_CHAT_SYSTEM_PROMPT
        )
        system_prompt += build_deny_prompt(DECOMPOSITION_CHAT_DENY_COMMANDS)
        allowed_tools = "Read,Bash"
    elif spec.type == "mock-author":
        # #930 (docs/ORACLE_LOOP.md, Gate A): an independent mock-author
        # agent renders a viewable mock + writes `contract.md` under
        # `tests/acceptance/ms-NN/` — the one type allowed to write there
        # (dispatch.py exempts it from the acceptance-dir auto-forbid).
        # Needs Edit/Write (create the mock/contract files) + Bash (commit,
        # push) like a normal worker, but with its own scoped system prompt
        # and deny list instead of the generic WORKER_SYSTEM_PROMPT.
        if spec.system_prompt:
            system_prompt = spec.system_prompt
        else:
            from coord import mock_author  # noqa: PLC0415

            # #3131 review: only mention the `:target` interactive-walkthrough
            # exception to a mock-author session when the flag that gates
            # the technique itself is on — see
            # MOCK_AUTHOR_INTERACTIVE_CARVEOUT's docstring above for why an
            # unconditional mention here is the one artifact that would ship
            # the pre-#314 CSP degrade even while the flag stays off.
            carveout = (
                MOCK_AUTHOR_INTERACTIVE_CARVEOUT
                if mock_author.INTERACTIVE_MOCK_WALKTHROUGHS_ENABLED
                else MOCK_AUTHOR_INTERACTIVE_CARVEOUT_DISABLED
            )
            system_prompt = MOCK_AUTHOR_SYSTEM_PROMPT.replace(
                "‹INTERACTIVE_CARVEOUT›", carveout
            )
        system_prompt += build_deny_prompt(MOCK_AUTHOR_DENY_COMMANDS)
        # `--setting-sources user` (below) drops CLAUDE.md auto-discovery —
        # see _claude_md_system_prompt_suffix.
        system_prompt += _claude_md_system_prompt_suffix(spec.repo_path)
        allowed_tools = "Read,Edit,Write,Bash"
    elif spec.type == "smoke":
        # #2301: smoke gets its own branch instead of falling through to the
        # generic `else` below (which is where it used to land, and where
        # it inherited the #2169 `Monitor` grant meant for *work* legs).
        # A smoke runner's whole job is "pull the branch, run the smoke
        # command, report pass/fail" (see SMOKE_SYSTEM_PROMPT) — it edits
        # nothing and pushes nothing, so it has no business holding
        # Edit/Write either.
        #
        # `Monitor` is deliberately withheld: it is an await-a-notification
        # tool — calling it ends the current turn so the harness can wake
        # the model back up once the condition it's watching fires. That
        # only resumes anything in an INTERACTIVE session. A smoke leg is a
        # one-shot `claude -p` session like every coord leg (#1394): ending
        # the turn ends the session itself, permanently, before any
        # notification can arrive. The agent was observed reaching for
        # `Monitor` via ToolSearch to poll a backgrounded smoke suite, then
        # ending its turn to "wait" — the session (and the backgrounded
        # suite, reaped ~30s later) died silently with no verdict printed,
        # burning a Test dispatch for zero signal every single retry.
        # `BashOutput`/`TaskOutput` (already reachable without an explicit
        # grant — see the #2169 comment above) return synchronously and are
        # the correct way to poll a backgrounded task from here.
        from coord.smoke import SMOKE_SYSTEM_PROMPT  # noqa: PLC0415
        system_prompt = spec.system_prompt if spec.system_prompt else SMOKE_SYSTEM_PROMPT
        system_prompt += build_deny_prompt(spec.deny_commands)
        allowed_tools = "Read,Bash"
    elif spec.type == "review":
        # #2461: give review its own branch instead of falling through to
        # the generic `else` below — see REVIEW_DENY_COMMANDS for the full
        # story. A reviewer reads the diff and reports a verdict; it edits
        # and pushes nothing, so it gets no Edit/Write. `Monitor` is
        # withheld too, for the same #1394/#2301 reason the `smoke` branch
        # above withholds it: a review leg is a one-shot `claude -p`
        # session, and an await-a-notification tool that only resumes an
        # INTERACTIVE session would silently kill it mid-run.
        #
        # A scratch/tmp path outside the worktree (e.g. `/tmp/...`) stays
        # writable for a reviewer that wants to stage its findings before
        # the final `coord report-result --body-file` call — Bash retains
        # ordinary shell redirection (`cat >`, heredocs) even with no Write
        # tool grant; only the Edit/Write *tools* (which target the
        # worktree/repo) and the mutating git/gh commands below are blocked.
        from coord.review import REVIEWER_SYSTEM_PROMPT  # noqa: PLC0415
        system_prompt = spec.system_prompt if spec.system_prompt else REVIEWER_SYSTEM_PROMPT
        system_prompt += build_deny_prompt(REVIEW_DENY_COMMANDS)
        allowed_tools = "Read,Bash"
    else:
        system_prompt = spec.system_prompt if spec.system_prompt else WORKER_SYSTEM_PROMPT
        system_prompt += build_deny_prompt(spec.deny_commands)
        # `--setting-sources user` (below) drops CLAUDE.md auto-discovery
        # for this catch-all branch too — it covers "work", "fix",
        # "conflict-fix", and "test-author", every one of which edits code
        # and needs the target repo's conventions. See
        # _claude_md_system_prompt_suffix.
        system_prompt += _claude_md_system_prompt_suffix(spec.repo_path)
        # #3681: opted-in workflow legs only — see
        # _workflow_leg_system_prompt_suffix for why this is appended here
        # rather than baked into WORKER_SYSTEM_PROMPT itself (it must embed
        # REVIEWER_SYSTEM_PROMPT, which only exists per dispatch, and every
        # non-workflow leg — the overwhelming majority — must see none of
        # this text).
        if spec.workflow:
            system_prompt += _workflow_leg_system_prompt_suffix()
        # #4128: the canned tranche template, ON TOP OF the generic workflow
        # suffix above — see _tranche_leg_system_prompt_suffix. Gated on
        # both flags, not `spec.tranche` alone: `tranche` is only coherent
        # as an add-on to `workflow` (the #3730 isolation/fail-fast/size
        # guardrails and the Workflow/Task allowedTools grant below both
        # come from `spec.workflow`), and today's dispatch never sets
        # `tranche=True` with `workflow=False` — see `is_tranche_leg`.
        if spec.workflow and spec.tranche:
            system_prompt += _tranche_leg_system_prompt_suffix()
        # #4166: the repo's declared fast compliance set, when configured —
        # tell the worker to run it (and fix anything it reports) before
        # its final push, instead of only ever finding out at the Test
        # stage. Only `spec.type in ("work", "fix")` ever carries a
        # non-empty `spec.precheck` — see `coord.dispatch.dispatch`'s own
        # gating of the wire field.
        if spec.precheck:
            system_prompt += (
                "\n\nBefore your final push, run this repo's declared fast "
                "compliance set and fix anything it reports:\n\n"
                f"    {spec.precheck}\n"
            )
        # #2169: `Monitor` is the sanctioned way to poll a backgrounded
        # long-running command in bounded steps (see the ONE-SHOT section of
        # WORKER_SYSTEM_PROMPT) instead of a foreground loop that blocks
        # past the 600s Bash ceiling. `TaskOutput`/`TaskStop` were already
        # reachable without being in this list; `Monitor` was the one
        # observed denied.
        #
        # #2301: this grant is for *work*-shaped legs (work/review/fix/
        # conflict-fix) whose system prompt (WORKER_SYSTEM_PROMPT, the
        # ONE-SHOT section) explicitly teaches the bounded-poll pattern and
        # explains why an await-a-notification tool is safe to reach for
        # ONLY with that guidance attached. `smoke` used to fall through to
        # this branch and inherit `Monitor` with none of that context — see
        # the dedicated `elif spec.type == "smoke"` branch above, which
        # deliberately withholds it instead.
        allowed_tools = "Read,Edit,Write,Bash,Monitor"
        # #3730: being absent from --disallowedTools (worker_disallowed_tools
        # above) is not sufficient for Workflow/Task — the Workflow tool's
        # own confirmation dialog still fires per invocation, and a headless
        # `-p` leg has no TTY to answer it, so without an explicit
        # --allowedTools grant it is auto-denied exactly like any other
        # unconfirmed permission prompt. Granting it here is the same
        # pre-approval mechanism `Bash` already relies on in this list to
        # skip its own per-command confirmations.
        if spec.workflow:
            allowed_tools += ",Workflow,Task"
        # #3672: force earlier auto-compaction for work-shaped legs — see
        # `WORK_AUTOCOMPACT_TOKENS`'s docstring. These are exactly the legs
        # the cost analysis found running 200-450 turns with zero
        # `compact_boundary` events; the lower threshold here is what makes
        # at least one fire before context reaches the 425K-token range
        # that analysis measured.
        #
        # #3697: fix/conflict-fix legs carry the review findings as their
        # first user message — compacting that away destroys the roadmap and
        # causes massive over-exploration. Use FIX_AUTOCOMPACT_TOKENS (None
        # by default = disabled) for these legs instead.
        if spec.type in ("fix", "conflict-fix"):
            autocompact_tokens = FIX_AUTOCOMPACT_TOKENS
        else:
            autocompact_tokens = WORK_AUTOCOMPACT_TOKENS

    # NOTE: briefing is NOT passed as a positional arg — it is written to
    # stdin as the first stream-json user message by ``_spawn``.
    argv = [
        binary, "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        "--system-prompt", system_prompt,
        "--allowedTools", allowed_tools,
        "--permission-mode", "acceptEdits",
        # #1445 / #2462: a worker must not inherit whatever project/local
        # Claude Code settings the host's checkout happens to carry — e.g. a
        # `.claude/settings.local.json` deny rule the OPERATOR added for
        # their own interactive session in that checkout (meant to protect
        # ~/.coord/coordinator.yml etc from an interactive session, but
        # written broadly enough to blanket ~/.coord/** including every
        # worker's own worktree under ~/.coord/worktrees/<id>/). Confirmed
        # empirically: Claude Code resolves a linked git worktree's project
        # settings back to the MAIN checkout even though the worktree itself
        # has no .claude/ dir of its own (it's untracked/gitignored there),
        # so a deny rule that never touches the worktree's working directory
        # still blocked Edit/Write calls from a `claude -p` session cwd'd
        # into that worktree.
        # into that worktree. Restricting to "user" means a worker's
        # permission profile is fully controlled by the --allowedTools /
        # --disallowedTools / --permission-mode flags in this function (and
        # its own hard-coded system prompt), not by the checkout's
        # settings.json / settings.local.json. This is the headless/
        # `claude -p` path only — the human-attended interactive PTY path
        # (coord.providers.claude_pty.ClaudePtyProvider) intentionally keeps
        # the default sources so an operator's own `coord init`-configured
        # convenience allow-list still applies to a session they're
        # attached to and watching. #2821: that tradeoff also means the PTY
        # path pays for CLAUDE.md via ambient auto-discovery (~7.7k tok)
        # instead of the explicit `_claude_md_system_prompt_suffix` embed
        # below (~5.2k tok) — a deliberately accepted, documented cost; see
        # the argv comment in ClaudePtyProvider.build_command.
        #
        # #2462 tried `--bare` here (closes settings + hooks + .mcp.json +
        # CLAUDE.md auto-discovery at once, vs. this flag's settings.json-only
        # scope) but `--bare` also unconditionally disables reading OAuth
        # credentials / the system keychain, and this fleet authenticates
        # headless dispatch via `claude login`/OAuth, not `ANTHROPIC_API_KEY`
        # (see CLAUDE.md: "No API key needed... Max/Pro subscription via
        # OAuth"). It went live and broke every worker dispatch fleet-wide
        # within the hour ("Not logged in · Please run /login", misreported
        # as generic `api_error`) — reverted back to `--setting-sources user`
        # same-day. The hooks/.mcp.json leak `--bare` would have closed was
        # real; #2820 closed the `.mcp.json`/MCP-server half of it below
        # with `--strict-mcp-config`, which has no OAuth side-effect (it
        # only strips project/user-scope MCP server definitions, nothing
        # else `--bare` touched). The hooks half is still open; re-closing
        # it needs an approach that doesn't require `ANTHROPIC_API_KEY`/an
        # `apiKeyHelper`, tracked as a fresh follow-up rather than
        # re-landing `--bare` as-is.
        #
        # `_claude_md_system_prompt_suffix` (see the "plan", "mock-author",
        # and catch-all "else" branches above) explicitly embeds the target
        # repo's CLAUDE.md into --system-prompt — this is NOT defense-in-
        # depth alongside some still-running ambient auto-discovery.
        # #2820 measured that `--setting-sources user` *suppresses* Claude
        # Code's own project CLAUDE.md auto-discovery: a real repo checkout
        # under `--setting-sources user` costs ~22,686 prompt tokens vs.
        # ~30,361 under Claude Code's *default* setting sources — a
        # ~7,675-token gap that is almost entirely the auto-discovered
        # file. So `_claude_md_system_prompt_suffix` is the ONLY mechanism
        # that delivers the target repo's CLAUDE.md to a work-shaped `-p`
        # leg; treating it as redundant and dropping it would silently
        # strip every per-repo convention, with no error and no test
        # failing to surface the loss.
        "--setting-sources", "user",
        # #2820: every `-p` leg otherwise also loads the OPERATOR's
        # personal user-scope MCP servers — observed across the 120 most
        # recent worker sessions as 20 Google Drive/Calendar tool defs plus
        # a Gmail server on 111/120 legs, a smaller subset on 3 more, and 0
        # on the remaining 6 (i.e. non-deterministic: the same dispatch
        # shape gets a different tool surface depending on whether the
        # operator's MCP servers happened to connect by the time the
        # session started). No worker can ever use any of those tools.
        # `--strict-mcp-config` ignores all project/user `.mcp.json`
        # servers for this invocation (with no `--mcp-config` passed, that
        # means none load) — `--setting-sources user` above does NOT cover
        # this, it only gates settings.json. Measured cost of leaving this
        # open is small — two controlled `claude -p` probes with the
        # production flags went from 47 tools / 23,096 prompt tokens
        # without this flag to 27 tools / 22,483 tokens with it, i.e.
        # ~600 tokens, not the several-thousand a raw tool-count drop
        # suggests (MCP tool schemas are deferred behind ToolSearch in
        # current Claude Code, so an unused server costs a name, not a
        # schema). Worth doing anyway: one flag, no OAuth side-effect, and
        # it makes the worker tool surface deterministic — not worth doing
        # as a cost measure on its own.
        "--strict-mcp-config",
    ]
    # #4531: suppress this leg's Claude Code plugins by default — in
    # particular LSP plugins (`rust-analyzer-lsp`, `pyright-lsp`, ...),
    # which start one language server PER WORKER in that worker's worktree,
    # each running its own background build and counted against no machine
    # memory budget. `--setting-sources user` above still loads the
    # operator's `~/.claude/settings.json` (needed for everything else it
    # carries — see that flag's own comment), so its `enabledPlugins` would
    # otherwise load unchanged into every headless leg on that host. This
    # `--settings` override is a SEPARATE, higher-priority layer (unlike
    # `--setting-sources`, which only selects which FILES load) — it does
    # not touch hooks defined directly in settings.json, auth, or CLAUDE.md
    # auto-discovery, unlike `--bare` (see the `--setting-sources` comment
    # above for why `--bare` itself was tried and reverted).
    #
    # `worker_plugin_settings_override` (not an empty `{"enabledPlugins":
    # {}}`) is required because Claude Code's settings layers MERGE rather
    # than replace — an empty override would leave every plugin the operator
    # already enabled in `~/.claude/settings.json` unchanged. See that
    # function's docstring. It returns `None` once `spec.worker_plugins`
    # (from `Repo.worker_plugins`, #4531) opts in: that repo's dispatching
    # machine(s) have a memory budget accounting for the extra footprint, in
    # which case this override is skipped entirely and the operator's
    # plugins load as they did before this field existed.
    settings_override = worker_plugin_settings_override(spec)
    if settings_override is not None:
        argv.extend(["--settings", settings_override])
    if spec.model:
        argv.extend(["--model", spec.model])
    if autocompact_tokens:
        argv.extend(["--autocompact", autocompact_tokens])
    # #3420 / #1315 / #1642 / #2461: all four --disallowedTools layers live
    # in worker_disallowed_tools, shared with ClaudeProvider.build_command so
    # the two argv builders cannot drift apart (see that function's docstring).
    disallowed_tools = worker_disallowed_tools(spec, allowed_tools)
    if disallowed_tools:
        argv.extend(["--disallowedTools", ",".join(disallowed_tools)])
    # #315: when resuming a prior chat session, load the prior conversation so
    # the model has full context.  The briefing field IS the new user message;
    # claude sees it as the next user turn after the restored history.
    if spec.resume_session_id:
        argv.extend(["--resume", spec.resume_session_id])
    return argv


def _user_message_line(text: str) -> bytes:
    """Encode a user message as a single stream-json line (with newline)."""
    payload = {"type": "user", "message": {"role": "user", "content": text}}
    return (json.dumps(payload) + "\n").encode("utf-8")


#: #4567: bound on the briefing text recorded alongside a leg's log. A
#: briefing is ordinary prose (an issue body plus any review findings / CI
#: failure detail folded in) — this cap exists only to keep a pathological
#: briefing from bloating the log file indefinitely, not to protect against
#: anything adversarial.
BRIEFING_RECORD_MAX_CHARS = 200_000

#: #4567: the line prefix marking the briefing record below — deliberately
#: a ``#`` comment line (matching ``_spawn_single_session``'s own
#: ``# agent=... argv=...`` header), NOT an NDJSON event. The log's
#: first-line shape already drives real decisions elsewhere:
#: `coord.worker_events.is_stream_json` treats the first non-comment,
#: non-blank line as the format signal for the WHOLE file, and
#: `coord.progress.parse_completion_summary_from_log` branches its entire
#: parse strategy on that call. A genuinely plain-text log (a
#: `plain_runner` smoke leg, a workflow leg's main log that only ever
#: gets a `### Summary` block appended to it) must keep reading as
#: plain-text; giving the briefing its own NDJSON `type` would poison
#: that heuristic for every such log, since both already skip `#` lines
#: unconditionally while detecting format.
BRIEFING_RECORD_PREFIX = "# coord:briefing="


def _briefing_record_line(briefing: str) -> str:
    """Build the comment line recording the briefing a leg was dispatched
    with (#4567), written as the very first line of the leg's log.

    Deliberately records ONLY ``spec.briefing`` — never the rest of
    ``AssignmentSpec`` — so this can never leak a secret redacted
    elsewhere: `spec.provider_def`, in particular, can carry a provider's
    API key in its own `env` mapping (see `AgentServer._resolve_provider`'s
    docstring), and nothing that walks this record for audit purposes
    should be able to recover it from here. Truncated to
    :data:`BRIEFING_RECORD_MAX_CHARS` with an explicit marker appended —
    never silently — so a reader can tell "no more was sent" apart from
    "the rest was cut off".

    The JSON payload after :data:`BRIEFING_RECORD_PREFIX` rides every
    existing log-fetch path (`coord log`, `coord log --machine`, the
    `/logs/{id}` HTTP route) with no new transport of its own — it is just
    another line of the same file. `coord.commands.sessions.
    _extract_briefing_record` is the one place that parses it back out.
    """
    text = briefing
    truncated = False
    if len(text) > BRIEFING_RECORD_MAX_CHARS:
        omitted = len(text) - BRIEFING_RECORD_MAX_CHARS
        text = (
            text[:BRIEFING_RECORD_MAX_CHARS]
            + f"\n\n[... briefing truncated — {omitted} more chars omitted (#4567) ...]"
        )
        truncated = True
    payload = {"text": text, "truncated": truncated}
    return BRIEFING_RECORD_PREFIX + json.dumps(payload) + "\n"


#: #4130: this host's current OS load, read fresh on every call — published
#: in `/health` (`AgentServer.health`) for a dispatcher's load-aware Test
#: admission, and stamped onto a plain-runner timeout kill
#: (`run_plain_runner_command`) so the triage classifier
#: (`coord.failure_triage`) can tell "killed for hitting its own wall-clock
#: budget" apart from a genuine code failure. `os.getloadavg()` is
#: POSIX-only — absent/raising on Windows — so this returns `None` there
#: rather than guessing; every caller treats `None` as "unmeasurable on this
#: host", never as "idle".
def _current_load_snapshot() -> dict[str, float | int] | None:
    try:
        load1, load5, load15 = os.getloadavg()
    except (OSError, AttributeError):
        return None
    return {
        "load1": round(load1, 2),
        "load5": round(load5, 2),
        "load15": round(load15, 2),
        "cpu_count": os.cpu_count() or 1,
    }


# ── #3673: plain-runner smoke executor ──────────────────────────────────────
#
# A Test-stage leg's whole job is "pull the branch, run the smoke command,
# report the exit code" — none of that needs an LLM. This section is the
# PLAIN runner: it executes the command as a bare subprocess (no `claude -p`
# session) and derives the verdict from the exit code alone. An LLM session
# is spawned only to SUMMARISE a failure for a human-readable report — never
# to decide pass/fail — via `AgentServer._spawn_plain_runner_failure_summary`.
# #3736: every `plain_runner` leg takes this path, including one
# `coord.smoke.smoke_needs_judgement` flags as GUI/real-host-driver — see
# `AgentServer._spawn`'s routing comment for why that stopped being a
# second gate.

#: How much of a plain-runner command's combined stdout+stderr survives into
#: the leg's log (and, on failure, the summary request) — generous enough to
#: carry a real stack trace/test-failure block, bounded so a runaway command
#: can't blow up the log file.
PLAIN_RUNNER_LOG_TAIL_CHARS = 8000


def _tail_text(
    text: str,
    limit: int = PLAIN_RUNNER_LOG_TAIL_CHARS,
    *,
    evidence: FailureEvidence | None = None,
) -> str:
    """Keep the first and last portions of *text* when it exceeds *limit*.

    Split 1/4 head + 3/4 tail: biased toward the tail (summary markers,
    exit status) but enough head to capture the first test failure or
    compiler error — which is the output that matters most for a fix
    worker and is otherwise lost when later stages pile on compilation
    noise (#3715).

    #4092: a multi-stage command's real failure routinely lands in the
    OMITTED middle, not the kept head/tail — the #3715 head/tail split
    reduces that risk but can't eliminate it. When *evidence* (extracted
    from the FULL, pre-truncation *text* by `coord.failure_evidence.
    extract_failure_evidence`) names a failure, its rendered block is
    spliced in right after the head, before the tail, so the cause
    survives this truncation even when the raw lines that explain it
    don't make either kept slice.
    """
    if len(text) <= limit:
        return text
    head_budget = limit // 4
    tail_budget = limit - head_budget
    omitted = len(text) - limit
    evidence_block = format_evidence_block(evidence) if evidence is not None else ""
    pieces = [
        f"{text[:head_budget]}\n",
        f"...[truncated, {omitted} chars omitted — first {head_budget} + last {tail_budget} shown]...\n",
    ]
    if evidence_block:
        pieces.append(f"{evidence_block}\n")
    pieces.append(text[-tail_budget:])
    return "".join(pieces)


@dataclass(frozen=True)
class PlainRunnerVerdict:
    """The Test-stage verdict a plain runner derives from a subprocess exit
    code alone (#3673) — mirrors :class:`coord.smoke.PlainRunnerVerdict`
    (duplicated, not imported: `coord.smoke` is coordinator-side dispatch
    policy, this module is where the subprocess the verdict describes
    actually runs — the two sides of the same question, in two different
    processes on two different machines, never need to share a Python
    import for that to be true).
    """

    passed: bool
    exit_code: int
    log_tail: str
    #: True for the one exit/marker combination `SMOKE_SYSTEM_PROMPT` step 4
    #: treats specially — the suite re-ran its own failures against the
    #: merge-base and found every one of them fails there too, i.e. a
    #: statement about the MACHINE/base, not the branch. Mirrors the
    #: claude-driven path's `SMOKE: baseline-red` marker exactly so
    #: downstream verdict parsing (`coord.notify._record_smoke_verdict`)
    #: reads the plain-runner's log identically to a worker-printed one.
    baseline_red: bool = False
    #: True when the exit was non-zero, non-baseline-red, AND the combined
    #: stdout+stderr was empty (whitespace-only counts as empty). A real
    #: assertion/test failure reliably prints something; a bare non-zero
    #: exit with nothing to show is the shape of a harness/infra problem
    #: (missing PTY/display, wrong invocation, etc.) rather than a graded
    #: product failure, so it is not an assertion signal at all. Any
    #: non-zero exit that DOES have output is left as an ordinary failure —
    #: this only reclassifies the narrow, unambiguous "nothing was printed"
    #: case, not anything that requires judging whether output "looks like"
    #: a real failure.
    harness_crash: bool = False
    #: #4092: the structured record `coord.failure_evidence.
    #: extract_failure_evidence` pulled from the FULL combined stdout+
    #: stderr — before `log_tail` truncated it. Set on every outcome
    #: (including a clean pass, where it is simply empty — see
    #: `FailureEvidence.is_empty`) rather than only on failure, so a caller
    #: never has to treat `None` here as ambiguous between "not extracted"
    #: and "extracted, found nothing".
    failure_evidence: FailureEvidence | None = None
    #: #4130: True when this verdict came from `subprocess.run` raising
    #: `TimeoutExpired` — the command never returned an exit status within
    #: its own configured budget, so there is no graded pass/fail signal
    #: here at all, only a wall-clock kill. `exit_code` is still `-1` on
    #: this path (unchanged from pre-#4130 behaviour); this flag is the
    #: authoritative way to tell "killed at timeout" apart from any other
    #: failure that happened to also exit `-1`.
    timed_out: bool = False
    #: #4130: this host's `_current_load_snapshot()` at the moment the
    #: process group was killed, or `None` when unmeasurable (no POSIX
    #: `os.getloadavg()`, e.g. Windows). Only ever set alongside
    #: `timed_out=True`. Folded into the `SMOKE: fail` marker
    #: (`plain_runner_smoke_marker_lines`) so the triage classifier
    #: (`coord.failure_triage`) can recognise the shape and the number is
    #: visible to a human reading the log, without re-probing a host that
    #: may no longer be under the same load by the time anyone looks.
    timeout_load: dict | None = None


def _decode_subprocess_stream(stream: str | bytes | None) -> str:
    """Normalize one `subprocess.run` stdout/stderr value to `str`.

    `run(..., text=True)` decodes a *completed* process's streams, but on
    `TimeoutExpired` the partial `stdout`/`stderr` CPython attaches to the
    exception are the raw, undecoded `bytes` it had buffered at the moment
    of the kill — `text=True` never applied to them. Concatenating that
    against the `str` side of `"timed out after Ns\\n" + combined` raises
    `TypeError: can't concat str to bytes`, which this normalizes away by
    decoding defensively (`errors="replace"` rather than raising on a
    truncated multi-byte sequence at the cut point).
    """
    if stream is None:
        return ""
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="replace")
    return stream


def run_plain_runner_command(
    command: str,
    cwd: str,
    *,
    timeout: float,
    env: dict[str, str] | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> PlainRunnerVerdict:
    """Execute *command* as a bare subprocess in *cwd* and derive a
    :class:`PlainRunnerVerdict` from its exit code alone (#3673) — no
    `claude -p` session is spawned here, ever; this function cannot call one.

    *run* is injectable (defaults to :func:`subprocess.run`) purely for
    tests — production always uses the real default.

    Exit-code mapping mirrors `SMOKE_SYSTEM_PROMPT`'s steps 3-5 exactly, so a
    plain-runner leg's log reads the same way a worker-printed one would:
      * ``0`` → passed.
      * :data:`coord.revalidate.RUNNER_BASELINE_RED_EXIT` AND the combined
        output contains :data:`coord.revalidate.BASELINE_RED_OUTPUT_MARKER`
        → ``baseline_red=True``, not a plain failure (the suite already
        re-ran its own failures against the merge-base and found them red
        there too — a statement about the machine/base, not the branch).
      * any other non-zero exit, with no combined stdout/stderr at all →
        ``harness_crash=True`` — there is no assertion signal to grade, so
        this is not a graded product failure.
      * any other non-zero exit, with some output → failed.
    A timeout is reported as a failure with exit_code ``-1`` — a smoke
    command that cannot finish within its own configured budget never
    passes by default (fail-closed, matching every other inconclusive case
    in this stage).
    """
    from coord.revalidate import (  # noqa: PLC0415 — avoid a module-load-time cycle
        BASELINE_RED_OUTPUT_MARKER,
        RUNNER_BASELINE_RED_EXIT,
    )

    try:
        # #3673 review round 1 (nit): `shell=True` is not a new injection
        # surface — `command` is `spec.smoke_command`, sourced from this
        # repo's OPERATOR-authored `coordinator.yml` (`ci_command`/
        # `default_command`/`test_command`), never from the branch/PR
        # content a worker or a smoke runner is actually testing.
        result = run(
            command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        combined = _decode_subprocess_stream(exc.stdout) + _decode_subprocess_stream(exc.stderr)
        text = (
            f"timed out after {timeout:.0f}s\n{combined}" if combined else f"timed out after {timeout:.0f}s"
        )
        evidence = extract_failure_evidence(text)
        tail = _tail_text(text, evidence=evidence)
        # #4130: record this host's load at the moment of the kill — a
        # concurrent Work/tranche leg starving the one `macos`/`windows`
        # Test host is exactly what blows a leg's own timeout before it
        # ever produces a verdict. `timed_out=True` lets a caller (and,
        # via `plain_runner_smoke_marker_lines`, `coord.failure_triage`'s
        # deterministic classifier) tell this apart from any other failure
        # that happens to also report `exit_code=-1`.
        return PlainRunnerVerdict(
            passed=False, exit_code=-1, log_tail=tail, failure_evidence=evidence,
            timed_out=True, timeout_load=_current_load_snapshot(),
        )

    combined = (result.stdout or "") + (result.stderr or "")
    # #4092: extract from the FULL `combined` text, before `_tail_text` has
    # a chance to drop the very lines that explain a multi-stage failure.
    evidence = extract_failure_evidence(combined)
    tail = _tail_text(combined, evidence=evidence)
    if result.returncode == 0:
        return PlainRunnerVerdict(passed=True, exit_code=0, log_tail=tail, failure_evidence=evidence)
    baseline_red = (
        result.returncode == RUNNER_BASELINE_RED_EXIT
        and BASELINE_RED_OUTPUT_MARKER in combined
    )
    harness_crash = not baseline_red and not combined.strip()
    return PlainRunnerVerdict(
        passed=False, exit_code=result.returncode, log_tail=tail,
        baseline_red=baseline_red, harness_crash=harness_crash,
        failure_evidence=evidence,
    )


def execute_plain_runner_smoke(
    spec: AssignmentSpec,
    cwd: str,
    *,
    timeout: float,
    env: dict[str, str] | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    spawn_failure_summary: Callable[[AssignmentSpec, PlainRunnerVerdict], None] | None = None,
) -> PlainRunnerVerdict:
    """The full #3673 plain-runner decision for one smoke leg: run
    ``spec.smoke_command`` directly (:func:`run_plain_runner_command`, no
    LLM involved) and, ONLY when the verdict is a genuine failure (not a
    pass, not a `baseline_red` — that is a statement about the machine, not
    a code defect — and not a `harness_crash` — there is no output to
    summarize), call *spawn_failure_summary* to produce a human-readable
    explanation.

    This is the seam the acceptance test drives directly: pass a fake *run*
    that returns a failing/passing `CompletedProcess` and a recording
    *spawn_failure_summary*, and assert it was invoked exactly once per
    failure and never on a pass — with no `claude`/`subprocess.Popen` of a
    `claude -p` argv anywhere in this call graph for the verdict itself.

    A missing ``smoke_command`` is reported as a failed verdict (exit_code
    ``-1``) rather than an exception, so a caller that accidentally reaches
    this path for an unconfigured leg still gets a reportable Test-stage
    outcome instead of an agent-crashing exception. #3673 review round 1
    (nit): that is NOT a blanket "raises nothing" guarantee —
    :func:`run_plain_runner_command` only catches ``subprocess.
    TimeoutExpired`` around its own ``run()`` call; any OTHER
    ``subprocess.run`` exception (e.g. a bad *cwd*) still propagates out of
    this function. The current caller
    (:meth:`AgentServer._run_plain_runner_smoke_blocking`) already wraps the
    whole call in a broad ``except Exception``, so this is harmless today —
    just don't rely on this function's own signature to make that promise.
    """
    if not spec.smoke_command:
        verdict = PlainRunnerVerdict(
            passed=False, exit_code=-1,
            log_tail="#3673 plain-runner: no smoke_command on this assignment spec",
        )
    else:
        verdict = run_plain_runner_command(spec.smoke_command, cwd, timeout=timeout, env=env, run=run)

    if (
        not verdict.passed
        and not verdict.baseline_red
        and not verdict.harness_crash
        and spawn_failure_summary is not None
    ):
        spawn_failure_summary(spec, verdict)
    return verdict


def format_timeout_load_note(load: dict | None) -> str:
    """Render `_current_load_snapshot`'s shape as the short, coordinator-
    authored suffix #4130's deterministic infra-timeout rule
    (`coord.failure_triage`'s ``_TIMEOUT_KILL_RE``) scans for — stable text,
    never a worker's own prose. `None` (unmeasurable on this platform, e.g.
    Windows) renders as "unknown" rather than silently omitting the fact a
    load reading was attempted at all.
    """
    if load is None:
        return " (host load at kill: unknown)"
    return f" (host load at kill: 1m={load['load1']:.2f}, cores={load['cpu_count']})"


def plain_runner_smoke_marker_lines(spec: AssignmentSpec, verdict: PlainRunnerVerdict) -> str:
    """The exact `SMOKE:` marker text a plain-runner leg's log carries
    (#3673) — byte-for-byte the same vocabulary `SMOKE_SYSTEM_PROMPT` asks a
    `claude -p` smoke worker to print, so `coord.notify._record_smoke_verdict`
    parses a plain-runner leg's log identically to a worker-printed one; no
    downstream verdict-parsing code needs to know which path produced it.

    #4130: a `timed_out` verdict's `reason` (everything `_SMOKE_VERDICT_RE`
    captures after `SMOKE: fail`) carries the host's load at the moment of
    the kill, via :func:`format_timeout_load_note` — a short, coordinator-
    authored string, safe for `coord.notify`'s "headless smoke: {reason}"
    headline to carry into `test_reason`/`failure_reason` unanchored, same
    discipline every other marker branch here already follows.
    """
    header = (
        f"# plain-runner (#3673): executing `{spec.smoke_command}` — no claude -p "
        "session spawned for the verdict itself\n"
    )
    body = verdict.log_tail.rstrip("\n")
    if verdict.baseline_red:
        marker = f"SMOKE: baseline-red exit={verdict.exit_code}"
    elif verdict.passed:
        marker = "SMOKE: pass"
    elif verdict.harness_crash:
        marker = f"SMOKE: harness-crash exit={verdict.exit_code}"
    elif verdict.timed_out:
        marker = (
            f"SMOKE: fail timed out, exit={verdict.exit_code}"
            f"{format_timeout_load_note(verdict.timeout_load)}"
        )
    else:
        marker = f"SMOKE: fail exit={verdict.exit_code}"
    return f"{header}{body}\n{marker}\n"


# #425: assignment types that **mutate** the repo or external state.  The
# safety gate in :meth:`AgentServer.assign` refuses to start these on any
# provider whose ``capabilities().enforces_deny_list`` is False — i.e. a
# provider that has NOT been verified to honour the worker deny-list.
# Non-mutating types (``plan``, ``refinement``, ``test-chat``,
# ``new-issue-chat``) are read-only chats and may run on unverified
# providers without risk. ``milestone-chat`` (#770) is a chat too — no
# git worktree — but it CAN mutate GitHub (the tracking issue body via
# `coord milestone write-order`), so it belongs here, not above.
# ``mock-author`` (#930) gets a real worktree + branch and commits/pushes
# files, same mutation risk as ``work``. ``test-author`` (#931,
# docs/ORACLE_LOOP.md) writes the sealed acceptance suite under
# ``tests/acceptance/`` and pushes a branch — a real git worktree + a
# push, same mutation shape as ``work``/``smoke``/``conflict-fix``, so it
# must be gated the same way. ``pr-helper`` (#1142, see
# ``coord.models.PR_HELPER_TYPE``) is `coord pr`'s PR-opening follow-up for
# a non-closes-issue original (test-author/mock-author/...) — it gets a
# worktree and runs `gh pr create`, the same GitHub-mutating shape as
# `type="work"` had before #1142 gave it its own type, so it must stay here.
# ``decomposition-chat`` (#2533) is a chat too — no git worktree — but its
# whole job is to mutate GitHub (`coord issue create` / `coord milestone
# create`/`add-child`) and the drive queue (`coord drive-queue add`), the
# same "no worktree, but real mutation" shape ``milestone-chat`` has above.
# ``epic-decompose`` (#3132, ``coord.models.EPIC_DECOMPOSE_TYPE``) gets a
# real worktree + branch and commits/pushes the first slice's implementation
# — same mutation shape as ``work``/``mock-author`` — AND files child issues
# / queues them (`coord issue create`, `coord milestone add-child`, `coord
# drive-queue add`), the same GitHub-mutation shape ``decomposition-chat``
# has, so it belongs here on both counts.
WRITE_CAPABLE_SPEC_TYPES: frozenset[str] = frozenset({
    "work",
    "review",
    "smoke",
    "conflict-fix",
    "milestone-chat",
    "decomposition-chat",
    "mock-author",
    "test-author",
    "pr-helper",
    "epic-decompose",
})


# ── #4166: post-session precheck ────────────────────────────────────────
#
# A repo's declared `precheck` (`repos[].precheck` in coordinator.yml) is a
# fast compliance set — clippy, a ratchet, a formatter, a codegen `--check`.
# `default_worker_command` already tells a work/fix worker to run it before
# its final push, but "told to" is not "did": the common failure is a leg
# that pushes, exits, and only the Test stage (minutes later, on another
# machine, costing a whole fix round) discovers the formatter was never run.
#
# So the agent runs it ITSELF once the worker's session has exited, while
# the leg's worktree is still on disk, and — bounded — hands a failure back
# to the worker's OWN session via `--resume` so the worker that wrote the
# code is the one that fixes it, with all of its context still loaded.
#
# Fail-soft by construction: no repo without a configured `precheck` runs
# any of this, a precheck that cannot be run at all is recorded as skipped,
# and the outcome NEVER changes `status` (same diagnostic-only posture as
# `stash_unmatched_globs`, #1357). The leg already pushed; a precheck
# verdict is information for the Test stage and the human, not a retroactive
# re-grade of work that is already on the branch.

#: Wall-clock bound on ONE precheck run. A precheck is by definition the
#: *fast* set — a repo whose compliance set needs longer than this has
#: declared the wrong command, and reporting a timeout as a precheck
#: failure is the honest answer.
POST_SESSION_PRECHECK_TIMEOUT_S = 900.0

#: Wall-clock bound on ONE `--resume` remediation session. Smaller than a
#: full leg's budget on purpose: this is "fix what the precheck just
#: printed", not open-ended work.
PRECHECK_RESUME_TIMEOUT_S = 1800.0

#: How many remediation sessions one leg may spend. Bounded hard — a leg
#: that cannot satisfy its repo's own fast compliance set in this many
#: tries gets reported, never retried forever. Overridable per-server
#: (`AgentServer.precheck_max_resume_attempts`) for tests.
PRECHECK_MAX_RESUME_ATTEMPTS = 1

#: Bound on the precheck headline carried on the assignment row (and thus
#: into `/status`). Deliberately a HEADLINE, not a failure block: #715 caps
#: the whole `/status` payload, and a multi-KB reason on every terminal
#: entry is exactly what that cap exists to prevent. The full output goes
#: to the leg's own log instead, where reading it costs no poll latency.
PRECHECK_REASON_CHARS = 240

#: How much of a failing precheck's output reaches the leg log and the
#: remediation prompt. Generous enough for a real clippy/rustfmt/ratchet
#: block; neither copy is persisted on the assignment row.
PRECHECK_LOG_TAIL_CHARS = 4000

#: Types whose session the post-session precheck applies to — exactly the
#: ones `coord.dispatch.dispatch` ever sends a non-empty `spec.precheck`
#: for, and the only ones that push code of their own.
PRECHECK_SPEC_TYPES: frozenset[str] = frozenset({"work", "fix"})


def _precheck_reason_headline(output: str) -> str:
    """A failing precheck's last meaningful line, bounded (#4166).

    A compliance tool says what is wrong at the END of its output — the
    `error: aborting due to 3 previous errors` / `2 files would be
    reformatted` summary — so the last line is the headline. Deliberately
    ONE line and one truncation rule, not a "last few lines" join: a single
    runaway line (a tool that prints 400 warnings separated by semicolons)
    would otherwise fill the whole budget with the start of the noise and
    push the summary out. The full output stays in the leg's log.
    """
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return ""
    headline = lines[-1]
    if len(headline) > PRECHECK_REASON_CHARS:
        headline = headline[:PRECHECK_REASON_CHARS].rstrip() + "…"
    return headline


def _config_mtime_of(config: "Any | None") -> float | None:
    """mtime of *config*'s backing ``coordinator.yml``, or None (#2299).

    None whenever there is nothing to watch: config-free mode (no config at
    all), thin-client mode (the config came from the daemon's ``GET /config``
    and has no local ``path``), or a file that vanished between load and now.
    Every one of those cases makes :meth:`AgentServer._maybe_reload_config` a
    no-op, which is the correct degradation — an agent with no local file has
    nothing to re-read.
    """
    path = getattr(config, "path", None) if config is not None else None
    if path is None:
        return None
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return None


class AgentServer:
    """Owns assignment state and subprocesses. Thread-safe."""

    def __init__(
        self,
        *,
        machine_name: str,
        capabilities: Iterable[str] = (),
        repos: Iterable[str] = (),
        state_dir: Path | None = None,
        worker_command: WorkerCommandBuilder | None = None,
        repo_paths: dict[str, str] | None = None,
        # RESTART-ONLY (#2299). These two are read by `_spawn` for every
        # worker, but they are *process* tuning (how the daemon forks and how
        # long it waits for first output), not fleet topology — they are NOT
        # refreshed by the config reload below. Changing
        # `concurrency.bash_wrap_spawn` / `concurrency.first_output_timeout`
        # in coordinator.yml still requires `systemctl --user restart
        # coord-agent`, as do the bind host/port (owned by uvicorn, which has
        # already bound the socket by the time any reload could run).
        bash_wrap_spawn: bool = True,
        first_output_timeout: float = _FIRST_OUTPUT_TIMEOUT,
        # #2638: wall-clock (NOT monotonic) ceiling on how long a single
        # leg's process may run — see `_DEFAULT_RUNTIME_CEILING_S`. Same
        # RESTART-ONLY tuning class as the two above: `_spawn`'s reap thread
        # reads it once per leg via `self.runtime_ceiling_s`.
        # `None`/`<= 0` disables it fleet-wide (pre-#2638 behaviour); a
        # per-assignment `AssignmentSpec.runtime_ceiling_s` overrides it.
        runtime_ceiling_s: float | None = _DEFAULT_RUNTIME_CEILING_S,
        # #305: per-repo artifact glob patterns; repo_name → list of globs.
        # Populated from coordinator.yml Repo.artifact_paths at startup.
        artifact_paths: dict[str, list[str]] | None = None,
        # #1323 (fix #3): per-repo pre-stash build command; repo_name → shell
        # command string.  When set for a repo, the command is run via
        # ``/bin/sh -c`` in the worktree BEFORE the artifact glob is evaluated,
        # so the expected binary exists even when the worker only exercised a
        # feature-gated subset of the build (e.g. TUI-only work on a repo that
        # also ships a GUI binary).  Populated from coordinator.yml
        # Repo.build_command at startup.
        build_commands: dict[str, str] | None = None,
        # #425: opt-in provider registry.  Maps provider name → concrete
        # :class:`~coord.providers.base.Provider` instance.  Looked up by
        # :class:`AssignmentSpec.provider`.  When None (or empty), the
        # agent's behaviour is byte-identical to pre-#425: every spawn
        # uses ``self.worker_command`` and routes through the existing
        # ``_spawn`` path.  Only specs with an explicit
        # ``spec.provider`` matching a key in this dict take a different
        # path.
        providers: "dict[str, object] | None" = None,
        # #1445 review: override for the settings file(s)
        # :func:`check_worktree_writable` scans for a blocking deny rule.
        # ``None`` (default) means production behavior — scan the real
        # ``~/.claude/settings.json`` of whoever's machine this runs on.
        # Tests must pass an explicit (e.g. empty) list so the suite's
        # default behavior never depends on the machine's real home-directory
        # settings — mirrors the ``worker_command`` injection seam above and
        # the ``_no_board_service``/``_no_agent_health_probe`` hermeticity
        # fixtures in conftest.py, which exist to prevent exactly this class
        # of bug.
        worktree_writable_settings_files: "Iterable[Path] | None" = None,
        # #1630: the loaded coordinator.yml (or None in config-free mode),
        # kept ONLY so /health's periodic local check run
        # (`_cached_local_health`) can resolve this machine's checkouts the
        # same way `coord health` does (`coord.health.context.build_context`).
        # Never used for dispatch/assignment logic — that stays on
        # `repo_paths`/`capabilities`/`repos` above, exactly as before.
        health_config: "Any | None" = None,
        # #1712: why this agent is running with no config, or None on the
        # normal path.  Published in /health so a *legitimately* config-free
        # ephemeral worker (docs/EPHEMERAL_WORKERS.md — no local
        # coordinator.yml AND no board service) is distinguishable from a
        # machine whose declared capabilities silently vanished.  An empty
        # `capabilities` list on its own cannot tell those apart, which is
        # precisely how #1673 stayed "unexplained".
        config_free_reason: str | None = None,
    ) -> None:
        self.machine_name = machine_name
        self.capabilities = list(capabilities)
        self.repos = list(repos)
        self.repo_paths = dict(repo_paths or {})
        self.artifact_paths: dict[str, list[str]] = dict(artifact_paths or {})
        self.build_commands: dict[str, str] = dict(build_commands or {})
        self.state_dir = Path(
            state_dir if state_dir is not None else sys.modules[__name__].DEFAULT_STATE_DIR
        )
        self.log_dir = self.state_dir / "logs"
        self.state_path = self.state_dir / "agent_state.json"
        self.worker_command = worker_command or default_worker_command
        # Daemon-spawn stall mitigations (#299). bash_wrap_spawn routes the
        # spawn through a transient `bash -c 'exec ...'` parent; the TTFT
        # watchdog kills workers that emit zero output within the timeout.
        self.bash_wrap_spawn = bash_wrap_spawn
        self.first_output_timeout = first_output_timeout
        self.runtime_ceiling_s = runtime_ceiling_s
        # #4166: how many `--resume` remediation sessions one leg's
        # post-session precheck may spend. An attribute rather than a bare
        # read of the module constant so a test can pin it (including to 0,
        # "report the failure, never resume") without monkeypatching.
        self.precheck_max_resume_attempts = PRECHECK_MAX_RESUME_ATTEMPTS
        # #425: optional provider registry (see constructor docstring).
        # Typed as ``dict[str, object]`` to avoid an import cycle with
        # :mod:`coord.providers` at module load time — concrete instances
        # are duck-typed (``build_command``, ``initial_input``,
        # ``capabilities``, ``env``) at call sites.
        #
        # RESTART-ONLY (#2299): the registry is deliberately NOT refreshed by
        # the config reload. A running worker holds a provider resolved at
        # dispatch time (`_resolve_provider`), and `_reap` re-resolves the
        # SAME spec afterwards to pick a log parser — swapping the registry
        # underneath would let a live session's provider silently change
        # identity mid-flight (retargeting its model / log format), which is
        # exactly the "never mutate state a running worker depends on"
        # invariant this feature is bounded by. Adding or editing a provider
        # still needs a restart.
        self._providers: dict[str, object] = dict(providers or {})
        self._worktree_writable_settings_files = worktree_writable_settings_files
        self._health_config = health_config
        self.config_free_reason = config_free_reason

        # ── #2299: hot config reload ────────────────────────────────────────
        # The agent used to freeze every config-derived field above at process
        # start, so adding a repo to coordinator.yml required `systemctl --user
        # restart coord-agent` on every machine that should serve it — the one
        # action that also kills live workers, which in practice meant waiting
        # for the whole fleet to go quiet before a repo could be onboarded at
        # all. Worse, the skew was silent and asymmetric: `coord config`,
        # `coord status` and `coord assign --dry-run` all read the *file* and
        # reported the repo as supported while `assign()` refused every single
        # dispatch for it.
        #
        # `_maybe_reload_config` closes that, driven off the existing /health
        # poll and the dispatch path (no new timer, no background thread).
        # `_config_mtime` is seeded here from the file we were built from so
        # the first poll after startup is a no-op stat(), not a redundant
        # reparse.
        self._config_mtime: float | None = _config_mtime_of(health_config)
        # Serializes reload attempts so two concurrent /health polls (or a
        # poll racing a dispatch) can't both parse the file and apply
        # overlapping swaps. Held across stat + parse + apply. Lock order is
        # always `_config_reload_lock` → `_lock`; nothing takes them the other
        # way round.
        self._config_reload_lock = threading.Lock()
        # Observability for /health: how many times the on-disk config was
        # successfully re-read into this process, and when. In-memory only —
        # it exists to answer "did this agent pick up my edit?" without an
        # SSH + journalctl, which is the question #2299 was really about.
        self._config_reloads: int = 0
        self._config_reloaded_at: float | None = None

        self._lock = threading.Lock()
        self._assignments: dict[str, AgentAssignment] = {}
        self._processes: dict[str, subprocess.Popen] = {}
        self._threads: dict[str, threading.Thread] = {}
        # #1424: per-assignment lock serializing `_cleanup_worktree`. Both
        # `cancel()` (synchronously, right after marking CANCELLED) and the
        # `_reap` background thread (unblocked by the same SIGTERM-driven
        # process exit, at the end of its own teardown) can reach
        # `_cleanup_worktree` for the SAME assignment. Without serialization
        # the two calls race through `wt_path.exists()` → rescue → `git
        # worktree remove` on the same directory, and one thread's `git add`/
        # `commit` can start after the other has already removed it — a
        # TOCTOU that surfaces as an unhandled `FileNotFoundError`. Created
        # lazily per assignment id; pruned alongside `_assignments` in
        # `_prune_completed_history`.
        self._cleanup_locks: dict[str, threading.Lock] = {}
        # Per-dependency-checkout lock serializing `_pull_dependency` across
        # concurrent assignments on this agent. Keyed on the resolved
        # dependency path (not the dependency *name*, which can differ
        # between specs) so two legs pulling the SAME checkout at once never
        # race through git's own `.git/index.lock` — one waits for the
        # other's pull to finish rather than both hitting the lock and one
        # of them failing the leg. Created lazily, same pattern as
        # `_cleanup_locks` above; never pruned since the set of distinct
        # dependency checkouts on one agent is small and fixed by config.
        self._pull_locks: dict[str, threading.Lock] = {}
        # #1424: signals that `_reap` (and therefore `_cleanup_worktree`,
        # which it calls near the end) has fully finished for an assignment.
        # `_reap` flips `assignment.status` out of RUNNING/PENDING partway
        # through — well BEFORE the worktree teardown/WIP-rescue-commit/push
        # that follows it — so a caller (originally `wait_for`, a test
        # helper, but the same trap would bite any real caller) that treats
        # "status is terminal" as "fully done" can observe the assignment
        # before its uncommitted work has actually been rescued onto the
        # branch. One `threading.Event` per assignment id, created when the
        # reap thread is spawned and set in `_reap_guarded`'s `finally` once
        # `_reap` returns (success or exception) — see `wait_for`.
        self._reap_complete: dict[str, threading.Event] = {}

        # #1492: last time `_prune_terminal_advisory` actually ran a GitHub
        # terminality sweep over ADVISORY assignments. 0.0 means "never" so
        # the very first `/status` poll after startup always sweeps once.
        self._last_advisory_terminal_check: float = 0.0

        # Cache for /health worktree_bytes — recomputing it walks every
        # file under ~/.coord/worktrees on every /health call, which is
        # tens or hundreds of thousands of stat syscalls when worktrees
        # contain node_modules / target / etc.  Cache for a few seconds
        # so polling clients don't pin the agent in an rglob.
        self._worktree_bytes_cache: tuple[float, int] | None = None  # (computed_at, bytes)
        self._worktree_bytes_ttl: float = 30.0  # seconds
        # #305: cache for /health artifact_bytes — artifact dirs are smaller
        # than worktrees but still warrant a short TTL to avoid hammering
        # the filesystem on every health poll.
        self._artifact_bytes_cache: tuple[float, int] | None = None  # (computed_at, bytes)
        self._artifact_bytes_ttl: float = 30.0  # seconds

        # #4484: set by `_gc_cargo_cache` whenever its last sweep left a
        # repo's cache over cap specifically because a live build blocked
        # pruning it (`cargo_prune_blocked`) — the one case worth retrying
        # the moment a build/leg on this machine ends, rather than waiting
        # for the next hourly `clean_worktrees` pass. Cleared once a retry
        # sweep comes back with nothing blocked.
        self._cargo_gc_blocked_by_build: bool = False

        # #1570 B: cache for /health tool_versions — each probe shells out
        # (`git --version`, `gh --version`, ...), so a naive per-poll probe
        # would spawn a handful of subprocesses on every TUI health tick.
        # Tool versions only change on an upgrade + restart, which resets
        # this cache anyway (fresh process), so a long TTL is safe.
        self._tool_versions_cache: tuple[float, dict] | None = None  # (computed_at, summary)
        self._tool_versions_ttl: float = 300.0  # seconds

        # #1630: cache for /health's "health" block — the H-1 check-registry
        # run against this machine. Running the full registry (disk/worktree/
        # cargo-target/repo-state/... probes, each doing real stat/subprocess
        # work) on every /health poll would repeat #1570 B's mistake at a
        # larger scale, so this is computed "on a timer" the same way
        # `_cached_tool_versions` already is: lazily, the first /health poll
        # after the TTL expires pays for the run and every poll inside the
        # TTL reads the cached report. Default TTL is 5 minutes — checks are
        # about slow-moving headroom (disk, staleness), not something that
        # needs sub-minute freshness, and #1630 explicitly calls out a
        # multi-hour-old check as the failure mode to make visible, not
        # something to eliminate by polling harder.
        self._local_health_cache: tuple[float, dict] | None = None  # (computed_at, payload)
        self._local_health_ttl: float = float(
            os.environ.get("COORD_AGENT_HEALTH_INTERVAL", "300")
        )

        # #1729 (H-6): self-healing graph rebuild, riding the same cached
        # health-check tick as `_local_health_cache` above. `path -> (HEAD
        # sha, reason)` for the last checkout whose automatic `graphify
        # update .` *failed* — guard 3's "once per HEAD, never a retry
        # loop". The 2026-08-02 incident this issue closes out was a
        # rebuild that ran to completion and then lost to graphify's own
        # node-count guard; without this a naive reconciler re-runs the
        # full AST pass every `_local_health_ttl` forever against that
        # same refusal. The reason is kept (not just the sha) so every
        # poll on this HEAD keeps surfacing *why* — not just the one poll
        # that made the attempt — per guard 4's "fail loud". Cleared for a
        # path as soon as a rebuild against it succeeds, so a fresh bout of
        # drift on the same sha (should that ever happen) still gets one
        # fresh attempt rather than being suppressed forever. In-memory
        # only, by design: it resets on agent restart, and #404 means an
        # `/update` self-restart never applies without a manual
        # `systemctl --user restart coord-agent` anyway.
        self._graph_rebuild_failed: dict[str, tuple[str, str]] = {}

        # #1729 fix iteration 1: `/health` is served via
        # `asyncio.to_thread(server.health)` (`coord/agent_app.py`), so
        # concurrent `/health` requests routinely land on separate threads.
        # `_cached_local_health`'s cache check-then-recompute is
        # deliberately unlocked (see its docstring — locking it would
        # serialize /health itself), so once the cache goes stale, every
        # poller that lands during the recompute window independently
        # decides "stale, not yet attempted" and would otherwise each
        # launch its own `graphify update .` against the same checkout —
        # two `update` processes racing to write the same
        # `graphify-out/graph.json`/`manifest.json` is a real corruption
        # vector (guard 4), not just wasted CPU (guard 1). This set of
        # checkout paths with a rebuild currently in flight closes that gap
        # without serializing `/health` itself: whichever thread claims a
        # path first proceeds, every other thread skips that path this poll
        # rather than starting a second `graphify update .`. Guarded by
        # `self._lock`, held only for the add/remove — never across the
        # subprocess call itself, same "never block a dispatch" rule guard 1
        # already follows.
        self._graph_rebuild_in_progress: set[str] = set()

        # #2237 item 7: guard 1 (the idle-gate) skips the whole self-heal
        # pass whenever this machine has a RUNNING assignment. Sensible —
        # a rebuild during a worker's leg fights it for CPU — but it means
        # the BUSIEST machine in the fleet gets the FEWEST heal windows,
        # which is the opposite of where drift accumulates. Nothing recorded
        # that, so "this machine never gets an idle window" was
        # indistinguishable from "this machine never needed a heal".
        # Measure before changing the guard: these two counters ride
        # /health's `graph_self_heal` block so the ratio is observable, and
        # only if it turns out to be common does the guard need replacing
        # with a heal window.
        self._graph_heal_skipped_active: int = 0
        self._graph_heal_last_skip_at: float | None = None
        self._graph_heal_passes: int = 0

        # Base-checkout refresh: a graph that matches HEAD still describes
        # stale code when HEAD is behind origin, and every worktree borrows
        # the base checkout's graph. `_refresh_base_checkouts` fast-forwards
        # clean, on-branch base checkouts on its own (slower) interval and
        # rebuilds their graph. `_graph_refresh_results` holds the latest
        # outcome per checkout path for /health's `graph_refresh` block;
        # `_graph_refresh_pending` maps a path whose HEAD moved but whose
        # graph is not rebuilt yet (deferred while the machine is busy) to
        # the time it moved.
        self._graph_refresh_interval: float = float(
            os.environ.get("COORD_AGENT_GRAPH_REFRESH_INTERVAL", "1800")
        )
        self._graph_refresh_last_run_at: float | None = None
        self._graph_refresh_results: dict[str, dict] = {}
        self._graph_refresh_pending: dict[str, float] = {}
        # #4005: `_refresh_base_checkouts` (the fetch/ff-merge plus any
        # `graphify update .` it triggers) used to run INLINE on
        # `_cached_local_health`'s own thread, so a slow pass blocked that
        # `/health` response for its whole duration — minutes, on the
        # hourly tick, against callers' 3s `network.DEFAULT_TIMEOUT`
        # budget. `_kick_off_base_checkout_refresh` now hands the pass to
        # its own daemon thread and returns immediately; `/health` only
        # ever reads `_graph_refresh_results`/`_graph_refresh_pending`
        # (written by whichever thread last ran the pass), never waits on
        # it. `_base_checkout_refresh_ran` is a test seam only — set every
        # time a kicked-off pass finishes (success or failure) so a test
        # can wait for "at least one pass has run" deterministically
        # instead of sleeping for an unspecified duration.
        self._base_checkout_refresh_ran = threading.Event()

        # Skills self-heal (#319 follow-up): `coord install-skills` was a
        # real fix (coord/skills/*/SKILL.md) for a real problem, but was a
        # 100%-manual step nothing in provisioning ever ran — so a skill
        # added or updated in a coordinator release could sit uninstalled on
        # a worker machine indefinitely, unnoticed, the same "silent gap"
        # shape already known from the graphify hooks and the browser
        # capability probe. Rides the same cached health-check tick as the
        # graph self-heal above rather than adding a new timer — syncing a
        # handful of small text files is cheap enough to need none of that
        # pass's guards (no idle-gate, no in-flight dedup, no retry budget).
        # In-memory only, resets on agent restart, same rationale as
        # `_graph_heal_passes` above: it exists to answer "is this machine's
        # skill set current", not to be a durable metric.
        self._skills_heal_passes: int = 0
        self._skills_heal_last_run_at: float | None = None
        self._skills_heal_last_synced: list[dict[str, str]] = []
        self._skills_heal_last_error: str | None = None

        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._load_state()

        # #2936: verify AT STARTUP — not a suite-run later — that a worker
        # this agent spawns will be able to resolve `coord` on its own PATH
        # to record a test/smoke verdict. Only the failure case is logged:
        # this file configures no logging handler of its own (`coord agent`
        # never calls `configure_daemon_logging`, unlike `coord serve` —
        # #2862), so a bare `_log.info` here would be a silent no-op on the
        # real daemon while `_log.warning` reaches `journalctl` via Python's
        # stderr handler-of-last-resort with zero configuration needed.
        _coord_reachable, _coord_reachable_msg = worker_coord_reachable()
        if not _coord_reachable:
            _log.warning(_coord_reachable_msg)

    # ── #2299: hot config reload ────────────────────────────────────────────

    #: Config-derived state that a reload refreshes, versus the state it must
    #: leave alone. Kept as a docstring-adjacent constant so the *decision*
    #: (issue #2299's "needs a decision, not an assumption" list) is recorded
    #: in the code rather than only in the issue thread.
    #:
    #: HOT (refreshed on the next health poll / dispatch):
    #:   * ``repos``          — the point of the feature; gates ``assign()``
    #:                          and is what ``/health`` advertises.
    #:   * ``repo_paths``     — resolved per dispatch.
    #:   * ``artifact_paths`` — read when a finished worker's artifacts are
    #:                          stashed.
    #:   * ``build_commands`` — read just before that stash.
    #:   * ``capabilities``   — published in ``/health``; the coordinator does
    #:                          smoke/review routing from that published list,
    #:                          and nothing in the *worker* path reads it, so a
    #:                          capability that disappears simply stops
    #:                          attracting new work (degrade) instead of
    #:                          stranding anything in flight.
    #:   * ``providers``      — #2326: rebuilt from ``providers.definitions``
    #:                          at DISPATCH time (``assign()``, before
    #:                          ``_resolve_provider``), not on a timer — that
    #:                          is the only moment the answer matters. Before
    #:                          #2326 this dict was parsed once at startup and
    #:                          never invalidated, so an agent with its own
    #:                          local ``coordinator.yml`` silently ran on a
    #:                          days-stale provider definition (wrong model,
    #:                          missing env) even though every coordinator-
    #:                          side surface (``coord config``, the daemon's
    #:                          own ``build_provider(...)``) showed the edit
    #:                          as live. Any provider name in use by a
    #:                          PENDING/RUNNING assignment is pinned to its
    #:                          pre-reload entry (present or absent) —
    #:                          swapping a live worker's provider identity
    #:                          mid-flight (model, env, log-parser shape)
    #:                          remains forbidden; only the NEXT dispatch
    #:                          sees the new definition.
    #:
    #: RESTART-ONLY (documented at their assignment sites in ``__init__``):
    #:   * ``bash_wrap_spawn`` / ``first_output_timeout`` — process tuning.
    #:   * bind host/port     — uvicorn has already bound the socket.
    _RELOADABLE_FIELDS = (
        "repos",
        "repo_paths",
        "artifact_paths",
        "build_commands",
        "capabilities",
        "providers",
    )

    def _maybe_reload_config(self) -> bool:
        """Re-read ``coordinator.yml`` if it changed on disk; return True if applied.

        This is #2299's whole mechanism. It reuses the board daemon's #1081
        helper (:func:`coord.config_reload.reload_config_if_stale`) rather than
        inventing a second one, so the malformed-edit behaviour is identical by
        construction: a bad hand-edit is logged and swallowed, the agent keeps
        running on the last-good config, and the tracked mtime still advances
        so the bad edit is not re-parsed on every subsequent poll.

        Cheap enough to call on the hot paths that already exist (``health()``
        and ``assign()``): the steady-state cost is one ``stat()`` under an
        uncontended lock — no new timer and no background thread.

        Fail-soft in every direction. A missing/thin-client config, a vanished
        file, a malformed edit, or a config whose ``machines:`` list no longer
        contains this machine all leave the agent exactly as it was.
        """
        cfg = self._health_config
        if cfg is None or getattr(cfg, "path", None) is None:
            # Config-free (docs/EPHEMERAL_WORKERS.md) or thin-client mode —
            # there is no local file to watch. Both are legitimate; neither
            # can drift against a file it doesn't have.
            return False

        with self._config_reload_lock:
            # Re-read under the lock: a concurrent caller may already have
            # applied this same edit while we waited, in which case
            # `_config_mtime` has moved past it and the helper no-ops.
            cfg = self._health_config
            reloaded, mtime = reload_config_if_stale(
                cfg,
                self._config_mtime,
                log_name=__name__,
                label="coord agent",
            )
            self._config_mtime = mtime
            if reloaded is cfg:
                return False

            machine = next(
                (m for m in reloaded.machines if m.name == self.machine_name), None
            )
            if machine is None:
                # The edit removed/renamed this machine. Adopting a config
                # that doesn't describe us would mean publishing an empty repo
                # list and refusing every dispatch — a far worse outcome than
                # staying on the last-good snapshot until an operator notices.
                # `_config_mtime` has still advanced, so this logs once per
                # edit rather than once per poll.
                _log.warning(
                    "coord agent: %s reloaded but no longer declares machine "
                    "%r (has: %s); keeping the previous config",
                    reloaded.path,
                    self.machine_name,
                    [m.name for m in reloaded.machines],
                )
                return False

            self._apply_reloaded_config(reloaded, machine)
            return True

    def _rebuild_providers(self, cfg: "Any") -> "dict[str, object] | None":
        """Build a fresh provider registry from *cfg*'s ``providers.definitions``.

        Mirrors the startup-time loop in
        ``coord.commands.agent_ops._resolve_agent_startup`` (``build_provider``
        for every entry), but — unlike startup — must never raise. A typo'd
        ``providers.definitions`` entry reaching this agent via a hot reload
        must not take a running daemon down; ``reload_config_if_stale``
        already applies that same fail-soft contract to a malformed YAML
        edit, and a config that parses fine but names an unknown provider
        ``type`` deserves the identical treatment. Returns ``None`` (rather
        than a partial dict) on any failure, so the caller keeps the
        entire previous registry until the edit is fixed — matching the
        "keep last-good config" behaviour for a bad ``coordinator.yml``.
        """
        from coord.providers import build_provider  # noqa: PLC0415

        fresh: dict[str, object] = {}
        try:
            for name, defn in cfg.providers.definitions.items():
                fresh[name] = build_provider(name, defn, cfg.models)
        except Exception as exc:  # noqa: BLE001 — never let a bad edit kill the agent
            _log.warning(
                "coord agent: %s's providers.definitions failed to rebuild "
                "(%s: %s); keeping the previous provider registry (%s) "
                "until the edit is fixed",
                cfg.path,
                type(exc).__name__,
                exc,
                sorted(self._providers) if self._providers else "none configured",
            )
            return None
        return fresh

    def _apply_reloaded_config(self, cfg: "Any", machine: "Any") -> None:
        """Swap the reloadable fields in place, pinning anything in flight.

        The invariant from #2299: *a reload must never mutate state a running
        worker depends on.* In-flight assignments keep the values they started
        with; the new config governs the next dispatch onward.

        Concretely, any repo with a PENDING or RUNNING assignment is "pinned":
        its ``repo_paths`` / ``artifact_paths`` / ``build_commands`` entries
        keep their pre-reload values (including *absence* — a repo that had no
        build command before must not acquire one halfway through a worker's
        leg, or the pre-stash build would run a command the worker never
        expected). The pin lifts as soon as that assignment reaches a terminal
        state and the next reload runs.

        ``repos`` and ``capabilities`` are replaced wholesale: they gate and
        advertise *new* work only, so removing a repo correctly means "take no
        more dispatches for it", not "abandon the worker already running".

        #2326: ``providers`` gets the exact same pin treatment, keyed by
        provider *name* instead of repo name. A provider name in use by a
        PENDING/RUNNING assignment keeps its pre-reload instance (including
        absence) — ``_reap`` re-resolves the same ``spec`` after the worker
        exits (to pick a log parser), and it must get back the SAME provider
        identity ``assign()``/``_spawn()`` resolved, not one a reload swapped
        underneath it (different model/env/log-parser shape). Any provider
        name with no in-flight assignment is free to pick up the new
        definition immediately — that is the entire point of #2326: the next
        *dispatch*, not the next restart, sees a config edit.

        Every field is *rebound* to a freshly-built list/dict rather than
        mutated in place, so the many unsynchronized readers elsewhere in this
        class (``_servable_repos``, ``_stash_artifacts``, ``assign``, ...) see
        either the whole old value or the whole new one — never a half-updated
        dict.
        """
        new_repos = list(machine.repos)
        new_capabilities = list(machine.capabilities)
        new_repo_paths = dict(machine.repo_paths or {})
        new_artifact_paths: dict[str, list[str]] = {
            r.name: list(r.artifact_paths) for r in cfg.repos if r.artifact_paths
        }
        new_build_commands: dict[str, str] = {
            r.name: r.build_command for r in cfg.repos if r.build_command
        }
        # #2326: built outside the lock — `build_provider` is pure
        # construction (no I/O), but there is no reason to hold `self._lock`
        # across it. `None` means "rebuild failed, keep the old registry
        # verbatim" (see `_rebuild_providers`'s docstring).
        new_providers = self._rebuild_providers(cfg)

        def _pin(old: dict, new: dict, keys: "Iterable[str]") -> None:
            """Restore *old*'s entry for each pinned key — including absence."""
            for key in keys:
                if key in old:
                    new[key] = old[key]
                else:
                    new.pop(key, None)

        with self._lock:
            in_flight = {
                a.spec.repo_name
                for a in self._assignments.values()
                if a.status in (PENDING, RUNNING)
            }
            _pin(self.repo_paths, new_repo_paths, in_flight)
            _pin(self.artifact_paths, new_artifact_paths, in_flight)
            _pin(self.build_commands, new_build_commands, in_flight)

            added = [r for r in new_repos if r not in self.repos]
            removed = [r for r in self.repos if r not in new_repos]
            caps_changed = new_capabilities != self.capabilities

            self.repos = new_repos
            self.capabilities = new_capabilities
            self.repo_paths = new_repo_paths
            self.artifact_paths = new_artifact_paths
            self.build_commands = new_build_commands

            providers_added: list[str] = []
            providers_removed: list[str] = []
            providers_pinned: list[str] = []
            if new_providers is not None:
                in_flight_providers = {
                    a.spec.provider
                    for a in self._assignments.values()
                    if a.status in (PENDING, RUNNING) and a.spec.provider is not None
                }
                old_providers = self._providers
                _pin(old_providers, new_providers, in_flight_providers)
                # Deliberately NOT trying to report "changed vs unchanged" per
                # provider: `build_provider` mints a fresh instance every call
                # and the provider classes carry no value equality, so any such
                # comparison is really just "was it rebuilt", which is always
                # true for every non-pinned entry. Report what IS knowable —
                # the resulting registry, which names appeared/disappeared, and
                # which kept their pre-reload instance because a PENDING/
                # RUNNING assignment pinned them.
                providers_added = [p for p in new_providers if p not in old_providers]
                providers_removed = [p for p in old_providers if p not in new_providers]
                providers_pinned = sorted(
                    p for p in in_flight_providers if p in old_providers
                )
                self._providers = new_providers

            self._health_config = cfg
            self._config_reloads += 1
            self._config_reloaded_at = time.time()

        # The H-1 block in /health is built from `_health_config`'s checkouts,
        # so a stale cache would keep reporting the pre-reload repo set for up
        # to a full TTL after the swap — exactly the skew this issue is about,
        # just moved one layer down.
        self._local_health_cache = None

        _log.info(
            "coord agent: applied config reload from %s — repos=%s "
            "(added=%s removed=%s) capabilities=%s%s%s",
            getattr(cfg, "path", None),
            new_repos,
            added or "[]",
            removed or "[]",
            new_capabilities if caps_changed else "unchanged",
            (
                f" (pinned in-flight repos: {sorted(in_flight)})"
                if in_flight
                else ""
            ),
            (
                # #2326: separate clause so a provider-only edit (the #2321
                # incident this issue describes) shows up even when no repo
                # changed at all.
                f" providers={sorted(self._providers)}"
                f"{f' (added={providers_added})' if providers_added else ''}"
                f"{f' (removed={providers_removed})' if providers_removed else ''}"
                f"{f' (pinned in-flight={providers_pinned})' if providers_pinned else ''}"
                if new_providers is not None
                else " providers=rebuild failed, kept previous registry"
            ),
        )

    # ── Public API ──────────────────────────────────────────────────────────

    def health(self) -> dict:
        # #2299: the health poll IS the reload tick. The coordinator polls
        # every agent's /health continuously, so piggybacking here means a
        # coordinator.yml edit lands within one poll with no new timer, and —
        # critically — the `repos` list published below is the post-reload one,
        # so `coord repo doctor`'s `machines.agent_repo_skew` clears itself
        # instead of instructing an operator to restart a busy agent.
        #
        # #3340: a cold /health on the fleet's macOS host was observed taking
        # 2-7s against `coord.network.check_machine`'s fixed (at the time)
        # 3.0s budget — long enough to flip a perfectly reachable agent to
        # "timed out" in `coord status`/`coord doctor`/`coord release verify`.
        # Every previously-suspected section (tool-version probes, the
        # worktree/artifact byte scans) measured well under 200ms on the
        # affected host, which leaves most of the 2-7s unaccounted for. Rather
        # than guess again, every section below is individually timed; the
        # breakdown is logged here (visible in THIS agent's own log) and also
        # returned as `health_timing_ms` in the response body, so a caller on
        # a different machine — `coord doctor`, a `coord release verify` run —
        # can see exactly which section is slow without SSHing in. This is a
        # diagnostic, not a fix for the underlying cost: whichever section it
        # points at is the next thing to actually fix.
        _timing: dict[str, float] = {}
        _t0 = _prev = time.perf_counter()

        def _mark(section: str) -> None:
            nonlocal _prev
            now = time.perf_counter()
            _timing[section] = round((now - _prev) * 1000.0, 1)
            _prev = now

        self._maybe_reload_config()
        _mark("reload_config")
        with self._lock:
            active = sum(1 for a in self._assignments.values() if a.status == RUNNING)
            completed = sum(
                1
                for a in self._assignments.values()
                if a.status in (
                    DONE, FAILED, CANCELLED, ADVISORY, REFUSED_POLICY, REFUSED_PREMISE,
                    NEEDS_DECOMPOSITION,
                )
            )
        _mark("assignment_tally")
        worktree_bytes = self._cached_worktree_bytes()
        _mark("worktree_bytes")
        artifact_bytes = self._cached_artifact_bytes()
        _mark("artifact_bytes")
        servable_repos, degraded_repos = self._servable_repos()
        _mark("servable_repos")
        tool_versions = self._cached_tool_versions()
        _mark("tool_versions")
        local_health = self._cached_local_health()
        _mark("local_health")
        # #2299: the coordinator.yml this agent re-reads on every poll, or
        # None when there is nothing local to watch (config-free / thin-client).
        watched_config = getattr(self._health_config, "path", None)
        _timing["total"] = round((_prev - _t0) * 1000.0, 1)
        if _timing["total"] >= _SLOW_HEALTH_WARN_MS:
            _log.warning(
                "coord agent: /health on %s took %.0fms — a cold reply above "
                "network.DEFAULT_TIMEOUT (3000ms, the budget callers probe "
                "with) reads as unreachable even though this agent is up. "
                "breakdown(ms)=%s",
                self.machine_name, _timing["total"], _timing,
            )
        return {
            # #3340 diagnostic: per-section wall time for this exact /health
            # call, in the order the sections actually ran. `total` includes
            # everything timed above (and is what a caller's own wall-clock
            # measurement should roughly match); it does NOT include time
            # spent serializing/transmitting the JSON response itself.
            "health_timing_ms": _timing,
            "machine": self.machine_name,
            "capabilities": self.capabilities,
            # #1712: None on the normal path; a human-readable reason when
            # this agent came up with no config at all (no local
            # coordinator.yml AND no board service — the ephemeral-worker
            # case).  Lets `coord doctor` say "legitimately config-free"
            # instead of treating every `capabilities: []` the same, and
            # makes the opposite case — config declares capabilities, agent
            # publishes none — a reportable misconfiguration rather than an
            # indistinguishable absence.
            "config_free": self.config_free_reason,
            # #1527: only repos whose `repo_path` actually exists on this
            # machine — a repo this agent cannot serve must not be
            # advertised as servable (the router picks "least loaded"
            # among `repos`, so a stale/missing checkout otherwise turns
            # into silent 400s on every dispatch while `coord status`
            # still shows the machine green). See `degraded` below for why.
            "repos": servable_repos,
            # #1527: repo_name -> reason, for every configured repo that
            # was dropped from `repos` above (no `repo_paths` entry, or the
            # path doesn't exist on disk). Empty dict when nothing is
            # degraded. `coord status` renders this so the operator sees
            # "dellserver: claude-coordinator path missing" instead of a
            # quietly-shrunk fleet.
            "degraded": degraded_repos,
            "active": active,
            "completed": completed,
            # #4130: this host's current OS load (`None` when unmeasurable,
            # e.g. Windows) — `coord.smoke`'s load-aware Test admission
            # reads this exactly like the sibling `tool_versions` probe:
            # cheap, best-effort, fails OPEN (never refuses a candidate on
            # a missing/old reading alone).
            "load": _current_load_snapshot(),
            # Monotonic-ish stamp of when THIS Python process started.
            # exec_restart replaces the image so this changes across an
            # /update — letting the CLI distinguish "old agent still
            # responding" from "new agent has come back online".
            "agent_started_at": _PROCESS_STARTED_AT,
            # Total disk usage of all git worktrees managed by this agent.
            "worktree_bytes": worktree_bytes,
            # #305: total disk usage of all stashed artifact directories.
            "artifact_bytes": artifact_bytes,
            # #1570 B: resolved versions of the external tools coord shells
            # out to on this machine — baseline (git, gh) plus whatever this
            # machine's declared `capabilities` claim (cargo for rust, GTK4
            # for gtk, ...). Makes version skew observable fleet-wide
            # (`coord doctor`) instead of only discoverable by SSHing in
            # after a mysterious failure, the way #1564's gh skew was.
            "tool_versions": tool_versions,
            # #1630: this machine's own H-1 check-registry results (disk,
            # worktrees, cargo target dirs, repo state, agent venv, ...),
            # cache-refreshed on a timer (see `_local_health_ttl`) rather than
            # computed inline on every poll. Every result — and the block as
            # a whole — carries a `checked_at` epoch-seconds stamp so a
            # renderer (or the daemon aggregating this into board state) can
            # tell "OK, just measured" from "OK, last measured hours ago"
            # instead of the two being indistinguishable. Never absent: even
            # a health engine that raises produces an `unknown`-severity
            # block (`_cached_local_health`'s own try/except) rather than
            # omitting the key, so an old/new client can always find it.
            "health": local_health,
            # #2237 item 7: how often the graph self-heal pass has actually
            # run on this machine, and how often guard 1 (the idle-gate)
            # turned it away because an assignment was RUNNING. The busiest
            # host in the fleet is the one most likely to drift AND the least
            # likely to be idle, so "never healed" and "never needed healing"
            # were indistinguishable until this. Cheap, in-memory, resets on
            # agent restart — it exists to answer "is the idle-gate starving
            # this machine", not to be a durable metric.
            "graph_self_heal": {
                "passes": self._graph_heal_passes,
                "skipped_active": self._graph_heal_skipped_active,
                "last_skip_at": self._graph_heal_last_skip_at,
            },
            # Per base checkout: the last fast-forward attempt (or why it was
            # refused — dirty, off-branch, diverged, ...) and the commit and
            # time the graph was last built/verified against. Rendered by
            # `coord doctor`; absent on an agent that predates it.
            "graph_refresh": {
                "interval_s": self._graph_refresh_interval,
                "last_run_at": self._graph_refresh_last_run_at,
                "checkouts": [dict(v) for v in self._graph_refresh_results.values()],
            },
            # Same idea as `graph_self_heal` above, for the bundled
            # `coord/skills/*/SKILL.md` sync: `coord install-skills` existed
            # as a real fix but was a 100%-manual step nothing in
            # provisioning ever ran, so a skill added in a coordinator
            # release could sit uninstalled on a worker machine
            # indefinitely, unnoticed. `last_synced` names whichever skills
            # actually changed on the most recent pass (empty on the common
            # "already current" tick) so `coord doctor` can show something
            # more useful than a bare pass count.
            "skills_self_heal": {
                "passes": self._skills_heal_passes,
                "last_run_at": self._skills_heal_last_run_at,
                "last_synced": self._skills_heal_last_synced,
                "last_error": self._skills_heal_last_error,
            },
            # #2299: is this agent actually watching a coordinator.yml, and
            # has it picked anything up? `watching` is None for a
            # config-free/thin-client agent (nothing local to re-read), which
            # is the one case where a restart IS still the only way to change
            # the repo list. Lets an operator answer "did my edit land?"
            # from `coord doctor` instead of SSH + journalctl — the whole
            # complaint in #2299 was that the skew was invisible from outside.
            "config_reload": {
                "watching": str(watched_config) if watched_config else None,
                "reloads": self._config_reloads,
                "last_reload_at": self._config_reloaded_at,
                # #2326: this agent's own last-observed mtime of `watching`
                # (seeded from the file at startup, advanced on every
                # reload attempt — including a swallowed bad edit, see
                # `reload_config_if_stale`). `coord status` can diff this
                # against the coordinator's own mtime for the SAME path to
                # flag an agent whose config — and therefore whose
                # `provider_names` below — predates the edit, without
                # needing to probe `/proc/<pid>/environ` on the worker to
                # notice (the failure mode that made #2326 a live-process
                # investigation instead of a one-line `coord status` read).
                # `None` for a config-free/thin-client agent, same as
                # `watching`.
                "config_mtime": self._config_mtime,
                # #2326: the provider names THIS process would actually
                # resolve `spec.provider` against right now — i.e. the keys
                # of `self._providers`, refreshed at dispatch time (see
                # `_apply_reloaded_config`). Lets `coord status` compare this
                # list (or `config_mtime` above) against the coordinator's
                # `providers.definitions` and flag drift directly, instead of
                # every surface short of the worker's own process agreeing
                # while the running registry is actually stale — exactly the
                # split-brain #2326 describes.
                "provider_names": sorted(self._providers) if self._providers else [],
            },
        }

    def _cached_local_health(self) -> dict:
        """Return `/health`'s `health` block: this machine's H-1 report,
        cache-refreshed on `_local_health_ttl` (see its docstring).

        Fail-soft like every other H-1 entry point: a raised exception
        anywhere in the registry (or in building its HealthContext) becomes
        an `unknown`-severity block carrying the error, never a missing key
        or a crashed /health poll.

        #3344: this whole method is `health()`'s `local_health` section, and
        #3340's own instrumentation of the *outer* handler found that on a
        cold macOS agent this section alone was 97% of `/health`'s cost —
        an opaque ~2.4s with nothing inside it timed. The breakdown below
        does for THIS method's phases what `health()`'s `_mark` does for
        the outer sections: every phase timed, published as `timing_ms` in
        the returned block, and the run-registry's own per-check timings
        (`HealthReport.check_durations_ms`, #3344) folded in under
        `check_durations_ms` so a slow individual check — not just "the
        registry ran slow" — is visible from a caller on a different
        machine, the same way `health_timing_ms` already is.
        """
        now = time.time()
        cached = self._local_health_cache
        if cached is not None and (now - cached[0]) < self._local_health_ttl:
            return cached[1]

        _timing: dict[str, float] = {}
        _t0 = _prev = time.perf_counter()

        def _mark(phase: str) -> None:
            nonlocal _prev
            _now = time.perf_counter()
            _timing[phase] = round((_now - _prev) * 1000.0, 1)
            _prev = _now

        check_durations_ms: dict[str, float] = {}
        try:
            from coord.health.context import build_context
            from coord.health.registry import run_all

            ctx = build_context(self._health_config, allow_network=False, now=now)
            _mark("build_context")
            # #4005: kicked off on its own thread, never awaited here — see
            # `_kick_off_base_checkout_refresh`'s docstring. This report's
            # `graph` results below therefore describe whatever the LAST
            # completed pass left behind, not necessarily this tick's HEAD;
            # that is the point (a slow fetch/rebuild must never hold up
            # this response) and `graph_refresh`/`graph` results carry their
            # own `checked_at`/timestamps so a caller can see how stale they
            # are, rather than /health silently blocking until they are not.
            try:
                self._kick_off_base_checkout_refresh(ctx)
            except Exception as exc:  # noqa: BLE001 — refresh is best-effort
                _log.warning("base checkout refresh pass failed: %s", exc)
            _mark("refresh_base_checkouts")
            report = run_all(ctx, scopes=("machine", "checkout"))
            _mark("run_checks")
            check_durations_ms = report.check_durations_ms
            try:
                # #1729 (H-6): best-effort and deliberately its own
                # try/except — a bug in the self-heal pass must never
                # blind this whole health block (the outer except below
                # would turn a perfectly good report into "unknown").
                self._self_heal_stale_graphs(ctx, report)
            except Exception as exc:  # noqa: BLE001 — self-heal is best-effort
                _log.warning("graph self-heal pass failed: %s", exc)
            _mark("self_heal_graphs")
            try:
                # Same isolation as the graph pass above: a skills-sync bug
                # must never blind this whole health block.
                self._self_heal_missing_skills()
            except Exception as exc:  # noqa: BLE001 — self-heal is best-effort
                _log.warning("skills self-heal pass failed: %s", exc)
            _mark("self_heal_skills")
            report_dict = report.to_dict()
            payload = {
                "schema": report_dict["schema"],
                "checked_at": now,
                "severity": report_dict["severity"],
                "counts": report_dict["counts"],
                "skipped": report_dict["skipped"],
                # #1630: "per-check timestamp" — each result also carries the
                # batch's `checked_at` (every check in one run shares a
                # measurement time; this is a wire-layer addition, not a
                # change to CheckResult.to_dict()'s own contract, which
                # coord.health.cli's exact-key-set tests pin down).
                "results": [
                    {**r, "checked_at": now} for r in report_dict["results"]
                ],
            }
            _mark("serialize")
        except Exception as exc:  # noqa: BLE001 — fail soft, never break /health
            payload = {
                "schema": 1,
                "checked_at": now,
                "severity": "unknown",
                "counts": {},
                "skipped": [],
                "results": [],
                "error": f"{type(exc).__name__}: {exc}",
            }
            _mark("error")

        _timing["total"] = round((_prev - _t0) * 1000.0, 1)
        payload["timing_ms"] = _timing
        # #3344: per-check breakdown from the registry run, rounded like
        # every other timing published here. Empty when the run never
        # reached `run_all` (e.g. `build_context` itself raised) — absence
        # here means "no checks ran", not "checks ran instantly".
        payload["check_durations_ms"] = {
            k: round(v, 1) for k, v in check_durations_ms.items()
        }
        if _timing["total"] >= _SLOW_HEALTH_WARN_MS:
            slowest = sorted(
                check_durations_ms.items(), key=lambda kv: kv[1], reverse=True
            )[:5]
            _log.warning(
                "coord agent: local_health on %s took %.0fms — this is the "
                "`local_health` section of AgentServer.health() "
                "(see that call's own health_timing_ms for how much of the "
                "total /health cost this section was). "
                "breakdown(ms)=%s slowest_checks(ms)=%s",
                self.machine_name, _timing["total"],
                _timing, [(k, round(v, 1)) for k, v in slowest],
            )

        self._local_health_cache = (now, payload)
        return payload

    def _kick_off_base_checkout_refresh(self, ctx: Any) -> None:
        """Start one `_refresh_base_checkouts` pass on its own daemon
        thread (#4005), so `/health` never blocks on it.

        `_refresh_base_checkouts` already owns the only guards that matter
        for correctness — it claims `_graph_refresh_last_run_at` under
        `self._lock` *before* doing anything slow (so two overlapping
        passes can't both decide "due"), and dedups the actual
        fetch/rebuild per checkout path via `_graph_rebuild_in_progress`.
        Those guards pre-date this method and already had to tolerate
        concurrent callers (multiple simultaneous `/health` polls used to
        reach `_refresh_base_checkouts` on separate request threads before
        this change too — see `_graph_rebuild_in_progress`'s docstring in
        `__init__`). Handing the pass to a fresh thread on every cache-miss
        tick therefore does not introduce a new race: at most it costs a
        thread spin-up that finds nothing due and exits almost immediately,
        which is cheap next to the fetch/merge/`graphify update .` it would
        otherwise have blocked `/health` for.

        `/health` reads only the fields this pass writes
        (`_graph_refresh_results`, `_graph_refresh_pending`) — never this
        thread or its return value. `_base_checkout_refresh_ran` is cleared
        before the thread starts and set in its `finally`, purely as a test
        seam for waiting on "a pass has completed" deterministically.
        """
        self._base_checkout_refresh_ran.clear()

        def _run() -> None:
            try:
                self._refresh_base_checkouts(ctx)
            except Exception as exc:  # noqa: BLE001 — refresh is best-effort
                _log.warning("base checkout refresh pass failed: %s", exc)
            finally:
                self._base_checkout_refresh_ran.set()

        threading.Thread(
            target=_run, name="agent-base-checkout-refresh", daemon=True
        ).start()

    def _refresh_base_checkouts(self, ctx: Any) -> None:
        """Keep each base checkout's HEAD, and so its graph, current with
        origin.

        Rides the cached local-health tick but on its own interval
        (``COORD_AGENT_GRAPH_REFRESH_INTERVAL``, default 1800s), because the
        fetch is network I/O. Per configured checkout in *ctx*:

        * :func:`coord.graph_health.fast_forward_base_checkout` fetches and
          fast-forwards the integration branch only when the checkout is
          clean, on that branch, not mid-operation and not diverged; any
          other state is left untouched and its outcome recorded.
        * A repo with an assignment still in setup (PENDING — worktree
          creation fetches and runs ``git worktree add`` in the same base
          repo) is skipped this round rather than raced.
        * After a fast-forward, ``graphify update .`` runs — but only while
          no assignment is RUNNING, the same idle rule the stale-graph heal
          follows. A busy machine records the rebuild as deferred and every
          later tick retries until it is idle; the deferral is not
          interval-gated.
        * A rebuild failure is recorded in ``_graph_rebuild_failed`` for the
          new HEAD, so the stale-graph pass surfaces it as WARN and does not
          retry it.

        Runs on its own thread, kicked off by
        `_kick_off_base_checkout_refresh` and never awaited by `/health`
        (#4005) — the health checks that ran in the same `/health` poll
        that triggered this pass do NOT wait for it, so they may still
        describe the pre-refresh HEAD. Never raises out to its caller (the
        caller wraps it).
        """
        from coord.graph_health import fast_forward_base_checkout  # noqa: PLC0415

        now = time.time()
        with self._lock:
            last = self._graph_refresh_last_run_at
            due = last is None or (now - last) >= self._graph_refresh_interval
            if due:
                self._graph_refresh_last_run_at = now
            busy = any(a.status == RUNNING for a in self._assignments.values())
            setting_up = {
                _resolved_path_str(a.spec.repo_path)
                for a in self._assignments.values()
                if a.status == PENDING and a.spec.repo_path
            }

        for checkout in ctx.checkouts:
            path_str = str(checkout.path)
            if due and _resolved_path_str(path_str) not in setting_up:
                with self._lock:
                    if path_str in self._graph_rebuild_in_progress:
                        continue
                    self._graph_rebuild_in_progress.add(path_str)
                try:
                    result = fast_forward_base_checkout(
                        checkout.path, checkout.home_branches
                    )
                finally:
                    with self._lock:
                        self._graph_rebuild_in_progress.discard(path_str)
                entry = {"repo": checkout.name, **result.to_dict()}
                previous = self._graph_refresh_results.get(path_str) or {}
                for key in ("graph_detail", "graph_rebuild_ok"):
                    if key in previous:
                        entry[key] = previous[key]
                if result.refreshed:
                    self._graph_refresh_pending[path_str] = result.at
                    self._graph_rebuild_failed.pop(path_str, None)
                    entry.pop("graph_detail", None)
                    entry.pop("graph_rebuild_ok", None)
                self._graph_refresh_results[path_str] = entry

            entry = self._graph_refresh_results.get(path_str)
            if entry is None:
                continue
            if path_str in self._graph_refresh_pending:
                self._rebuild_refreshed_graph(checkout, entry, busy=busy)
            self._stamp_graph_refresh_entry(checkout, entry)

    def _rebuild_refreshed_graph(self, checkout: Any, entry: dict, *, busy: bool) -> None:
        """Rebuild the graph of a checkout whose HEAD the refresh pass moved.

        Clears the pending mark once the graph is current — rebuilt here,
        rebuilt by the stale-graph pass meanwhile, or absent (building an
        absent graph is the stale-graph pass's job). Leaves it pending while
        *busy*. A failed rebuild clears it too: the failure is recorded once
        for this HEAD instead of being retried every tick.
        """
        from coord.graph_health import graph_status  # noqa: PLC0415

        path_str = str(checkout.path)
        moved_at = self._graph_refresh_pending.get(path_str, 0.0)
        before = graph_status(checkout.path, checkout.default_branch)
        if not before.present:
            self._graph_refresh_pending.pop(path_str, None)
            entry["graph_detail"] = "no graph here yet — the graph self-heal builds it"
            return
        if before.in_sync or (before.verified_at is not None and before.verified_at >= moved_at):
            self._graph_refresh_pending.pop(path_str, None)
            entry.setdefault("graph_detail", "graph current")
            return
        if busy:
            entry["graph_detail"] = "rebuild deferred: machine busy"
            return

        with self._lock:
            if path_str in self._graph_rebuild_in_progress:
                return
            self._graph_rebuild_in_progress.add(path_str)
        try:
            ok, detail = _graphify_update(checkout.path)
        finally:
            with self._lock:
                self._graph_rebuild_in_progress.discard(path_str)
        self._graph_refresh_pending.pop(path_str, None)

        if not ok:
            if before.head_sha:
                self._graph_rebuild_failed[path_str] = (before.head_sha, detail)
            entry["graph_rebuild_ok"] = False
            entry["graph_detail"] = f"rebuild failed: {detail}"
            return
        after = graph_status(checkout.path, checkout.default_branch)
        if after.present and not after.stale:
            self._graph_rebuild_failed.pop(path_str, None)
            entry["graph_rebuild_ok"] = True
            entry["graph_detail"] = "graph rebuilt"
        else:
            entry["graph_rebuild_ok"] = False
            entry["graph_detail"] = (
                "graphify update exited 0 but the graph is still stale "
                f"(built from {after.built_sha or '?'}, HEAD {(after.head_sha or '?')[:8]})"
            )

    @staticmethod
    def _stamp_graph_refresh_entry(checkout: Any, entry: dict) -> None:
        """Record which commit the checkout's graph was last built from and
        when graphify last verified it, for `coord doctor`."""
        from coord.graph_health import graph_status  # noqa: PLC0415

        st = graph_status(checkout.path, checkout.default_branch)
        entry["graph_built_sha"] = st.built_sha
        refreshed_at = st.verified_at
        if refreshed_at is None and st.age_seconds is not None:
            refreshed_at = time.time() - st.age_seconds
        entry["graph_refreshed_at"] = refreshed_at
        entry["graph_current"] = bool(st.present and not st.stale)

    def _self_heal_stale_graphs(self, ctx: Any, report: Any) -> None:
        """React to the ``graph`` check's STATE verdict instead of chasing
        the git events that produced it (#1729, H-6).

        Covers a **missing** graph as well as a stale one (#2237 item 5).
        Ongoing drift was already handled here; absence was not, because
        ``graph_status`` returns early for a checkout with no
        ``graphify-out/graph.json`` and never computes ``stale`` — so this
        pass skipped it, and so did the graphify hooks' own
        ``[ ! -f graphify-out/graph.json ] && exit 0``. Two independent
        mechanisms declining to rebuild a graph that is not there made a
        single ``rm -rf graphify-out/`` (or a fresh clone on a machine that
        never had one) permanent until a human intervened. The guards below
        are unchanged and cover the absent case as-is — in particular guard
        3, which is what stops a repo where ``graphify update .`` genuinely
        cannot succeed from retrying every poll forever.

        The git hooks (`.githooks/`) are event-driven and structurally
        cannot cover every ref-moving operation — rebase/merge/cherry-pick
        `exit 0`, `git reset --hard` fires no hook at all, and every hook
        failure path is a silent `exit 0` behind a detached background
        process (see `coord.graph_health`'s module docstring). The `stale`
        predicate H-5 already computes, by contrast, is total: it compares
        the graph's stamp against HEAD and does not care how the drift
        happened. So this runs on the same TTL tick as the rest of the
        cached local-health report (`_cached_local_health`) and, for every
        `graph`-check result the just-completed *report* calls stale, runs
        `graphify update .` right there — subject to four load-bearing
        guards:

        1. **Idle-gate.** Only when this machine has no RUNNING assignment.
           A rebuild is hundreds of files across many workers; running it
           while a worker is mid-build steals the CPU that worker was
           dispatched for. Every skip is counted
           (`_graph_heal_skipped_active`, surfaced as /health's
           `graph_self_heal` block) because the guard's cost lands hardest
           on the busiest machine — the one most likely to drift — and
           #2237 item 7 asks for that to be measured before the guard is
           traded for a heal window. This reads `self._assignments` under a
           brief lock and releases it before the (possibly slow) rebuild runs —
           load-bearing for guard-adjacent requirement #1625 decision 3:
           health must stay advisory, so a dispatch landing mid-rebuild
           must never be delayed by it (see `_graphify_update`, called
           with the lock already released).
        2. **Base checkouts only.** Never a linked worktree — its
           `graphify-out/` entries are symlinks to the shared base graph
           (a rebuild there would clobber the base graph from a
           feature-branch tree), and the worktree can be reaped mid-
           rebuild. Belt (`values["is_symlink"]`, the graph-level signal)
           and suspenders (`_is_linked_worktree`, ported straight from
           `.githooks/_lib.sh`'s `gfy_is_linked_worktree`).
        3. **Once per HEAD, never a retry loop.** `_graph_rebuild_failed`
           remembers the last HEAD a rebuild failed against (and why), per
           checkout path; this tick skips re-running it until HEAD moves,
           while still surfacing the same reason every poll. This is the guard
           the 2026-08-02 incident demands — a reconciler that just
           retries on failure re-runs a full AST pass every tick forever
           against the same node-count refusal.
        4. **Fail loud, never `--force`.** A refusal or error rewrites this
           checkout's `graph` result to WARN with the real reason attached
           (`report.results` is mutated in place, so this same /health
           poll reflects it — H-4, #1631, is what an operator actually
           reads) — never re-run with `--force`, which exists to defeat
           the very node-count guard that caused the 2026-08-02 incident.

        Mutates *report* in place: a checkout that rebuilds successfully
        gets its `graph` result replaced with a freshly-probed one (so a
        poll that triggers the fix also reports it fixed, rather than
        "stale" for one more TTL window); a checkout whose rebuild fails
        gets the WARN replacement described above. Never raises — the
        caller (`_cached_local_health`) wraps this in its own try/except
        so a bug here can never blind the rest of the health block.

        Deferring to an in-flight base-checkout refresh (not one of the
        numbered guards above — this is about not duplicating
        `_refresh_base_checkouts`'s own work, not about this method's
        correctness in isolation): that pass marks a path
        `_graph_refresh_pending` the instant its own fast-forward moves
        HEAD, and only clears it once its own `_rebuild_refreshed_graph`
        has rebuilt (or given up on) that same HEAD, so a path still
        pending below is skipped as still that pass's responsibility — a
        cheap check, but not sufficient alone: `report` was computed
        earlier in this same health tick, on this same thread, and by the
        time this loop reaches a given checkout the OTHER thread may have
        fast-forwarded AND rebuilt it already. `report`'s "stale" is then a
        true statement about a HEAD that is no longer current, not a false
        one, so trusting it would still fire a redundant rebuild. Right
        before the actual `_graphify_update` call below, the verdict is
        re-derived live via `graph_status` — the same thing `fix_graph`'s
        `--fix` path does, for the identical reason: a report value is
        evidence of what was true when it was produced, never of what is
        true now — and skipped if that confirms the graph already matches
        HEAD. Without both checks this raced a second, redundant `graphify
        update .` against the exact checkout `_refresh_base_checkouts` was
        already mid-handling — not from two pollers of THIS method
        overlapping (the concurrent-poller note below, via
        `_graph_rebuild_in_progress`, already covers that), but from this
        pass and the refresh pass each independently answering "is this
        checkout's graph stale" from information that was true when it was
        read and false by the time it was acted on.

        Concurrent-poller note (#1729 fix iteration 1): `_cached_local_health`
        recomputes without a lock, so more than one thread can reach this
        method at once, each having independently decided the same checkout
        is stale and unattempted. `self._graph_rebuild_in_progress` (see its
        docstring in `__init__`) is what stops that from becoming two
        concurrent `graphify update .` runs against one checkout — claimed
        right before the subprocess call, released in a `finally` around it.

        The per-checkout loop below is sequential: a slow or hung
        `graphify update .` (up to `_graphify_update`'s 600s timeout) on one
        stale checkout delays this poll's report for every other stale
        checkout considered after it. Acceptable for the common
        one-repo-per-machine case this issue targets; a multi-repo machine
        with more than one simultaneously-stale checkout would notice one
        checkout's rebuild holding up another's — worth revisiting (e.g.
        running rebuilds concurrently, bounded by the in-progress set above)
        if that setup becomes common.
        """
        with self._lock:
            active = sum(1 for a in self._assignments.values() if a.status == RUNNING)
        if active:
            # #2237 item 7: count the skip instead of returning silently, so
            # "the busiest machine never heals" is a number an operator can
            # read off /health rather than an inference from a graph that
            # stays stale.
            self._graph_heal_skipped_active += 1
            self._graph_heal_last_skip_at = time.time()
            return
        self._graph_heal_passes += 1

        for i, result in enumerate(report.results):
            if result.check_id != "graph":
                continue
            values = result.values or {}
            # #2237 item 5: ABSENT counts, not just stale. `graph_status`
            # returns early with `unknown_reason` when there is no
            # graphify-out/graph.json, so `stale` is never even computed for a
            # never-built (or `rm -rf`'d) checkout — which meant two
            # independent mechanisms declined to rebuild a graph that is not
            # there: this gate, and the graphify hooks' own
            # `[ ! -f graphify-out/graph.json ] && exit 0`. Between them, a
            # single `rm -rf graphify-out/` was permanent. Guard 3's
            # once-per-HEAD bookkeeping below keys on `head_sha`, which a
            # never-built checkout now carries (#2237 in `graph_health`), so a
            # repo where the build genuinely cannot succeed still gets exactly
            # one attempt per HEAD rather than one per poll.
            if not values.get("stale") and values.get("present", True):
                continue
            path_str = values.get("path")
            if not path_str:
                continue
            repo_path = Path(path_str)

            # Guard 2.
            if values.get("is_symlink") or _is_linked_worktree(repo_path):
                continue

            # See this method's docstring, "Deferring to an in-flight
            # base-checkout refresh": `_refresh_base_checkouts` already owns
            # this HEAD's rebuild once it marks the path pending — stale
            # here just means "not rebuilt yet", not "nobody is on it".
            if path_str in self._graph_refresh_pending:
                continue

            head_sha = values.get("head_sha")
            # Guard 3. A HEAD this checkout already failed against keeps
            # surfacing that failure (guard 4) on every poll, not just the
            # one that made the attempt — but never attempts again until
            # HEAD moves.
            previously_failed = self._graph_rebuild_failed.get(path_str)
            if head_sha and previously_failed and previously_failed[0] == head_sha:
                report.results[i] = self._graph_failure_result(result, values, previously_failed[1])
                continue

            # Concurrent-poller guard (see this method's docstring and
            # `self._graph_rebuild_in_progress`'s docstring in `__init__`):
            # claim this path before starting the subprocess, release it
            # unconditionally afterwards. A thread that finds the path
            # already claimed skips it this poll rather than launching a
            # second `graphify update .` against the same checkout — the
            # lock is held only for the set add/remove, never across
            # `_graphify_update` itself, so this never blocks a dispatch.
            with self._lock:
                if path_str in self._graph_rebuild_in_progress:
                    continue
                self._graph_rebuild_in_progress.add(path_str)

            try:
                # The pending pre-check above reads `_graph_refresh_
                # pending` as it stood when this loop iteration started —
                # `_refresh_base_checkouts` runs on its own thread and can
                # both fast-forward AND rebuild (clearing that same pending
                # entry) in the time it took this poll to reach here, which
                # is exactly the window that pre-check cannot close. `report`
                # itself is just as capable of describing a HEAD that is no
                # longer current by now. Re-deriving the verdict live —
                # the same thing `fix_graph`'s `--fix` path does, and for
                # the identical reason: a 0 exit code or a report value is
                # evidence of what was true when it was produced, never of
                # what is true now — is the only way to tell "still
                # genuinely stale" from "was stale when `report` ran, fixed
                # by the refresh pass since" without racing a second,
                # redundant `graphify update .` against a checkout the
                # refresh pass already finished handling.
                from coord.graph_health import graph_status  # noqa: PLC0415

                fresh = graph_status(repo_path, values.get("default_branch") or "main")
                if fresh.present and not fresh.stale:
                    continue
                ok, detail = _graphify_update(repo_path)
            finally:
                with self._lock:
                    self._graph_rebuild_in_progress.discard(path_str)

            if not ok:
                # Guard 4.
                if head_sha:
                    self._graph_rebuild_failed[path_str] = (head_sha, detail)
                report.results[i] = self._graph_failure_result(result, values, detail)
                continue

            # Success: HEAD hasn't moved, so any earlier failure recorded
            # against it no longer applies.
            self._graph_rebuild_failed.pop(path_str, None)

            from coord.health.registry import run_all as _run_graph_only  # noqa: PLC0415

            # Probe only the checkout that just healed, not every checkout
            # `ctx` knows about — the check itself is cheap, but there's no
            # reason to re-run it fleet-wide just to pick one result out.
            healed_ctx = replace(
                ctx, checkouts=tuple(c for c in ctx.checkouts if str(c.path) == path_str)
            )
            refreshed = _run_graph_only(healed_ctx, scopes=("checkout",), only=("graph",))
            replacement = next(
                (r for r in refreshed.results if (r.values or {}).get("path") == path_str),
                None,
            )
            if replacement is not None:
                report.results[i] = replacement

    def _self_heal_missing_skills(self) -> None:
        """Sync bundled `coord/skills/*/SKILL.md` into ``~/.claude/skills/``
        on this machine, riding the same cached health-check tick as
        `_self_heal_stale_graphs` above.

        `coord install-skills` (#319) was a real fix for a real problem, but
        it was a 100%-manual step — nothing in agent provisioning or this
        health tick ever ran it, so a skill added or updated in a
        coordinator release could sit uninstalled on a worker machine
        indefinitely, unnoticed. That is the same "silent gap" shape as the
        graphify hooks and the browser-capability probe this codebase
        already knows about.

        Unlike the graph rebuild, this needs none of that pass's four
        guards: syncing a handful of small text files is cheap file I/O, not
        a CPU-heavy subprocess, so there is no idle-gate, no in-flight
        dedup, and no retry budget — `sync_bundled_skills` is already
        idempotent (content-identical files are left untouched, so a
        no-op tick costs a handful of reads, nothing more).
        """
        from coord.commands.setup import (  # noqa: PLC0415
            list_bundled_skill_dirs,
            sync_bundled_skills,
        )

        target_root = Path.home() / ".claude" / "skills"
        try:
            skill_dirs = list_bundled_skill_dirs()
        except Exception as exc:  # noqa: BLE001 — recorded, never raised further
            self._skills_heal_last_error = f"{type(exc).__name__}: {exc}"
            return

        self._skills_heal_passes += 1
        self._skills_heal_last_run_at = time.time()
        self._skills_heal_last_error = None
        if not skill_dirs:
            self._skills_heal_last_synced = []
            return

        target_root.mkdir(parents=True, exist_ok=True)
        results = sync_bundled_skills(target_root, skill_dirs)
        changed = [
            {"skill": name, "action": action}
            for name, action in results
            if action != "unchanged"
        ]
        self._skills_heal_last_synced = changed
        if changed:
            _log.info(
                "skills self-heal: %s",
                ", ".join(f"{c['skill']} {c['action']}" for c in changed),
            )

    @staticmethod
    def _graph_failure_result(result: Any, values: dict, detail: str) -> Any:
        """Guard 4's WARN replacement, shared by the attempt and the
        already-attempted-this-HEAD skip path — so an operator reading H-4
        (#1631) sees the same reason on the poll that tried the rebuild and
        on every poll after it, until HEAD moves.  Never `--force`: the
        fix-by-hand suggestion below is the same plain command the agent
        itself just ran.
        """
        from coord.health.models import Severity  # noqa: PLC0415

        return replace(
            result,
            severity=Severity.WARN,
            headroom=f"self-heal failed: {detail}",
            detail=(
                f"agent's automatic `graphify update .` refused/failed "
                f"— {detail}. Fix by hand: graphify update {values.get('path')}"
            ),
            values={**values, "self_heal_failed_reason": detail},
        )

    def _cached_tool_versions(self) -> dict:
        """Return `/health`'s `tool_versions` with a long TTL cache.

        See `_tool_versions_ttl` for why: probing shells out per tool, and
        `/health` is polled frequently.

        #2913: `probe_all()` normally restricts probing to `self.capabilities`
        so a plain CLI-only machine never pays to probe a browser or GTK4 it
        never claimed. A config-free agent's `self.capabilities` is `[]` by
        construction — it has nothing of its own to declare; the coordinator
        supplies capabilities from its OWN `coordinator.yml` at dispatch time
        (docs/EPHEMERAL_WORKERS.md). Probing only `self.capabilities` there
        means `/health.tool_versions` never covers cargo, python3, or any
        other capability-gated tool, so `unmet_capabilities()` — the #1570 D
        cross-check `dispatch_smoke` relies on before routing capability-
        gated work here — finds nothing to compare and fails OPEN, not
        closed, exactly backwards from what #1570 D exists to guarantee.
        Probe every known capability instead for a config-free agent: it has
        no legitimate narrower set to restrict to anyway, since it doesn't
        know what the coordinator is about to route to it.
        """
        now = time.time()
        cached = self._tool_versions_cache
        if cached is not None and (now - cached[0]) < self._tool_versions_ttl:
            return cached[1]
        from coord.prereqs import ALL_CAPABILITY_NAMES, probe_all, tool_versions_summary

        probe_caps = ALL_CAPABILITY_NAMES if self.config_free_reason is not None else self.capabilities
        summary = tool_versions_summary(probe_all(probe_caps))
        self._tool_versions_cache = (now, summary)
        return summary

    def _cached_worktree_bytes(self) -> int:
        """Return total worktree disk usage with a short TTL cache.

        Recomputing on every /health call is too expensive — a real worktree
        with ``node_modules`` / ``target`` / build outputs can need hundreds
        of thousands of stat syscalls per call, and the TUI polls /health
        with a 2 s timeout (see ``tui/src/app.rs`` health refresh).  A short
        TTL keeps the number trustworthy without pinning the agent in an
        rglob.
        """
        worktree_base = self.state_dir / "worktrees"
        now = time.time()
        cached = self._worktree_bytes_cache
        if cached is not None and (now - cached[0]) < self._worktree_bytes_ttl:
            return cached[1]
        size = _dir_size(worktree_base)
        # Single-writer assignment is atomic in CPython; no lock needed.
        self._worktree_bytes_cache = (now, size)
        return size

    def _cached_artifact_bytes(self) -> int:
        """Return total artifact disk usage with a short TTL cache.

        Mirrors :meth:`_cached_worktree_bytes` — keeps /health polling
        cheap even when artifacts accumulate many small files.
        """
        artifacts_base = self.state_dir / "artifacts"
        now = time.time()
        cached = self._artifact_bytes_cache
        if cached is not None and (now - cached[0]) < self._artifact_bytes_ttl:
            return cached[1]
        size = _dir_size(artifacts_base)
        self._artifact_bytes_cache = (now, size)
        return size

    def _stash_artifacts(self, assignment: AgentAssignment) -> list[str]:
        """Copy build artifacts from a worktree into the persistent stash.

        Called immediately before worktree removal so the compiled outputs
        survive the cleanup.  Only acts on DONE assignments (successful
        workers) with a recorded branch and at least one configured glob
        pattern for the repo.

        Delegates to the module-level :func:`stash_artifacts_for_branch`
        (#562) so the same logic is reachable from the interactive finalize
        path without importing the full AgentServer graph.

        #982: this is the one call site reached by a normal headless
        ``coord assign`` Work dispatch — ``_dispatch_headless`` sends the
        repo's full ``artifact_paths`` glob unmodified in the ``/assign``
        payload, and that glob can't be narrowed any earlier because the
        worker doesn't emit its ``SMOKE_TESTS:`` block until the very end of
        its own session.  By the time this method runs (the DONE
        transition, after the subprocess has exited) that block is already
        in ``assignment.log_path`` on this same host, so narrow the resolved
        pattern list against it before stashing.  This is what actually
        shrinks the *first* stash for a repo like quadraui, where a broad
        ``target/debug/examples/tui_*`` glob matched ~72 example binaries
        (issue-406/issue-411, 7.2 GB / 5.2 GB stashes).

        #1323 (fix #3): when a ``build_command`` is configured for this repo,
        it is run in the worktree BEFORE the artifact glob is evaluated so
        the expected binary exists regardless of which feature flags the
        worker itself used during development.

        Returns a (possibly empty) list of glob patterns that matched 0 files
        on disk so the caller can record a per-glob diagnostic (#1323,
        diagnostic-only as of #1357 — it no longer affects `status`).
        """
        if assignment.status != DONE:
            return []
        if not assignment.worktree_path:
            return []
        repo_name = assignment.spec.repo_name
        patterns = assignment.spec.artifact_paths or self.artifact_paths.get(repo_name, [])
        if not patterns:
            return []
        branch = assignment.branch or assignment.spec.branch
        if not branch:
            return []

        wt_path = Path(assignment.worktree_path)

        # #1323 fix #3: run build_command before globbing so the artifact
        # exists even when the worker's own dev loop only built a subset.
        build_cmd = self.build_commands.get(repo_name)
        if build_cmd and wt_path.exists():
            _run_pre_stash_build(build_cmd, wt_path, assignment.log_path)

        smoke_tests: list[str] | None = None
        if assignment.log_path:
            from coord.progress import parse_smoke_tests_from_log  # noqa: PLC0415

            smoke_tests = parse_smoke_tests_from_log(assignment.log_path)
        patterns = narrow_artifact_paths(
            patterns, smoke_tests, worktree=wt_path
        )

        unmatched: list[str] = []
        copied = stash_artifacts_for_branch(
            worktree_path=wt_path,
            branch=branch,
            repo_name=repo_name,
            patterns=patterns,
            state_dir=self.state_dir,
            assignment_id=assignment.id,
            log_path=assignment.log_path,
            unmatched_out=unmatched,
            leg_suffix=_fanout_leg_cargo_suffix(assignment.spec.issue_title),
        )

        # Invalidate the artifact_bytes cache so health() picks up the new files.
        if copied > 0:
            self._artifact_bytes_cache = None

        return unmatched

    def _stash_orphaned_worktree(self, entry: Path, assignment_id: str) -> None:
        """Best-effort stash for a worktree with no assignment record (#1295).

        :meth:`clean_worktrees` reaches this when ``a is None`` — the tmux
        and ``protect`` guards already ruled out a session that is *still*
        alive, and this is the narrower remaining case: an interactive
        session that ended without ever running finalize (crash, ``tmux
        kill-session``, a network drop before ``coord done``).  There is no
        ``AgentAssignment`` to hand to :meth:`_stash_artifacts`, so the
        branch and repo are derived straight from git on *entry* itself:

        - The repo is identified by resolving ``git rev-parse
          --git-common-dir`` (the linked worktree's shared ``.git``) back
          to one of ``self.repo_paths``' configured checkouts.
        - The branch is ``git rev-parse --abbrev-ref HEAD``; a detached
          HEAD (bare ``"HEAD"``) has no stable name to stash under and is
          skipped.

        Silently no-ops when *entry* isn't a git worktree at all (plain
        orphaned directories, as created by tests / races), when its repo
        isn't one this agent knows about, or when the repo has no
        ``artifact_paths`` configured — none of those are errors worth
        logging. Never raises: this runs inline in the hourly sweep and
        must not abort cleanup of the remaining entries.
        """
        try:
            common_dir = _git(entry, "rev-parse", "--git-common-dir")
        except (_GitError, FileNotFoundError, OSError):
            return
        try:
            repo_root = (entry / common_dir).resolve().parent
        except OSError:
            return

        repo_name: str | None = None
        for name, path_str in self.repo_paths.items():
            try:
                if Path(path_str).expanduser().resolve() == repo_root:
                    repo_name = name
                    break
            except OSError:
                continue
        if repo_name is None:
            return

        patterns = self.artifact_paths.get(repo_name, [])
        if not patterns:
            return

        try:
            branch = _git(entry, "rev-parse", "--abbrev-ref", "HEAD")
        except (_GitError, FileNotFoundError, OSError):
            return
        if not branch or branch == "HEAD":
            # Detached HEAD — no stable branch name to stash artifacts under.
            return

        try:
            copied = stash_artifacts_for_branch(
                worktree_path=entry,
                branch=branch,
                repo_name=repo_name,
                patterns=patterns,
                state_dir=self.state_dir,
                assignment_id=assignment_id,
            )
        except Exception:  # noqa: BLE001 — never abort the sweep
            _log.warning(
                "clean_worktrees: best-effort stash of orphaned worktree "
                "%s (repo=%s branch=%s) failed",
                entry, repo_name, branch, exc_info=True,
            )
        else:
            if copied > 0:
                self._artifact_bytes_cache = None

    def _gc_artifacts(self, ttl_days: float = 3.0) -> int:
        """Remove artifact stash directories older than *ttl_days* days, then,
        if free space or the total artifact cap is still breached, evict
        more of the young ones too (#4484).

        Uses the stash directory's ``mtime`` as the age proxy — each
        successful ``_stash_artifacts`` call touches the stash directory
        explicitly after copying, so the TTL is effectively a "last-written"
        window even when re-stashing an existing branch.

        The plain age sweep below is unconditional and unchanged from
        before #4484 — a machine with plenty of free space and a total
        under :func:`_artifact_cache_cap_bytes` behaves exactly as it always
        has. Only when that sweep leaves the disk over the free-space floor
        (:func:`coord.cargo_cache.free_floor_bytes` — the same floor
        :meth:`_gc_cargo_cache` already enforces for the cargo cache; one
        floor for one physical disk, not two independently-tuned guesses)
        or the surviving total over the cap does :meth:`_gc_artifacts_under_pressure`
        reach for younger stashes, oldest first, with closed-issue/merged-
        branch ones spent before open ones.

        Returns the count of directories removed.
        """
        artifacts_base = self.state_dir / "artifacts"
        if not artifacts_base.exists():
            return 0

        cutoff = time.time() - ttl_days * 86400
        removed = 0
        survivors: list[dict] = []

        try:
            repo_dirs = list(artifacts_base.iterdir())
        except OSError:
            return 0

        for repo_dir in repo_dirs:
            if not repo_dir.is_dir():
                continue
            repo_name = repo_dir.name
            try:
                branch_dirs = list(repo_dir.iterdir())
            except OSError:
                continue
            for branch_dir in branch_dirs:
                if not branch_dir.is_dir():
                    continue
                try:
                    mtime = branch_dir.stat().st_mtime
                except OSError:
                    continue
                if mtime < cutoff:
                    try:
                        shutil.rmtree(branch_dir, ignore_errors=True)
                        removed += 1
                    except OSError:
                        pass
                    continue
                survivors.append(
                    {
                        "repo": repo_name,
                        "branch": branch_dir.name,
                        "path": branch_dir,
                        "mtime": mtime,
                    }
                )

        removed += self._gc_artifacts_under_pressure(survivors, artifacts_base)

        if removed:
            # Invalidate the artifact_bytes cache after GC.
            self._artifact_bytes_cache = None

        return removed

    def _gc_artifacts_under_pressure(
        self, entries: list[dict], artifacts_base: Path,
    ) -> int:
        """#4484: evict stash dirs younger than the TTL when free space or
        the total artifact cap is still breached after the age sweep.

        *entries* is the age sweep's survivor list from :meth:`_gc_artifacts`
        — ``{"repo", "branch", "path", "mtime"}`` per stash dir still
        standing. Returns immediately (no ``gh`` calls, no extra disk scan)
        when neither :func:`_artifact_cache_cap_bytes` nor
        :func:`coord.cargo_cache.free_floor_bytes` is breached, so a healthy
        machine pays nothing beyond the plain TTL sweep it always ran.

        The free-space floor is checked with a single cheap
        ``shutil.disk_usage`` call *before* sizing anything — sizing every
        surviving stash (``_dir_size`` — a full tree walk per stash) is
        skipped entirely unless the cap is configured at all or the floor
        is actually breached right now, so a healthy machine with the
        floor enabled (the default) but headroom to spare pays for
        neither.

        Eviction order, once pressure is confirmed:

        1. Never touch a stash whose ``(repo, branch)`` belongs to a
           pending/running assignment on *this* agent — it may still be
           building.
        2. Among the rest, closed-issue/merged-branch stashes
           (``github_ops.work_is_terminal`` — the same "issue closed OR PR
           merged" chokepoint :meth:`_prune_terminal_advisory` already
           trusts) go before open-issue ones, oldest first within each
           group. When the issue state can't be read (no inferable GitHub
           slug, or a ``gh`` failure), the stash is treated as open — age
           decides, it is never treated as closed.
        3. The single newest stash per ``(repo, open issue number)`` is
           protected — never spent — unless every other candidate has
           already been exhausted and the shortfall still isn't closed, in
           which case the protected ones are spent too, oldest first,
           rather than leaving the machine stuck over the floor forever. A
           stash whose branch name doesn't encode a recognizable issue
           number has no sibling to compare against and is never granted
           this protection.
        """
        if not entries:
            return 0

        cap = _artifact_cache_cap_bytes()
        floor = cargo_cache.free_floor_bytes()
        if cap is None and floor is None:
            return 0

        # The floor check is a single cheap `disk_usage` syscall — resolve
        # it FIRST so the expensive part (sizing every surviving stash, a
        # full tree walk each) only runs when there is actually a
        # shortfall to close, or the cap is configured at all and needs
        # `total` to evaluate against.
        floor_shortfall = 0
        if floor is not None:
            try:
                usage = shutil.disk_usage(str(artifacts_base))
            except OSError:  # pragma: no cover - defensive
                usage = None
            if usage is not None:
                floor_shortfall = max(0, floor - usage.free)
        if cap is None and floor_shortfall <= 0:
            return 0

        sizes = {id(e): _dir_size(e["path"]) for e in entries}
        total = sum(sizes.values())

        need = floor_shortfall
        if cap is not None and total > cap:
            need = max(need, total - cap)
        if need <= 0:
            return 0

        with self._lock:
            live_branches = {
                (a.spec.repo_name, _sanitize_branch(_assignment_branch_guess(a)))
                for a in self._assignments.values()
                if a.status in (PENDING, RUNNING)
            }

        # This only protects a stash THIS agent still has a
        # pending/running assignment for. A Test leg on another machine
        # that pulled this stash via `coord pull-artifact` is not in
        # `self._assignments` at all, so it relies entirely on the
        # newest-per-open-issue protection (`protected_newest` below) —
        # which still leaves an older-retry stash, or one whose issue
        # number can't be parsed from its branch name, evictable out from
        # under a remote consumer.
        candidates = [
            e for e in entries if (e["repo"], e["branch"]) not in live_branches
        ]
        if not candidates:
            return 0

        from coord import github_ops  # noqa: PLC0415

        slug_cache: dict[str, str | None] = {}
        terminal_cache: dict = {}
        for e in candidates:
            repo_path = self.repo_paths.get(e["repo"])
            repo_github = None
            if repo_path:
                if repo_path not in slug_cache:
                    slug_cache[repo_path] = _infer_repo_github_slug(
                        str(Path(repo_path).expanduser())
                    )
                repo_github = slug_cache[repo_path]
            issue_number = _issue_number_from_branch(e["branch"])
            terminal = False
            if repo_github:
                try:
                    terminal = github_ops.work_is_terminal(
                        repo_github, issue_number, e["branch"], cache=terminal_cache,
                    )
                except Exception:  # noqa: BLE001 — unreadable state: age decides
                    terminal = False
            e["terminal"] = terminal
            e["issue_number"] = issue_number

        newest_open: dict[tuple[str, int], dict] = {}
        for e in candidates:
            if e["terminal"] or e["issue_number"] is None:
                continue
            key = (e["repo"], e["issue_number"])
            cur = newest_open.get(key)
            if cur is None or e["mtime"] > cur["mtime"]:
                newest_open[key] = e
        protected_newest = {id(e) for e in newest_open.values()}

        # Closed/merged before open; oldest first within each group.
        ordered = sorted(candidates, key=lambda e: (not e["terminal"], e["mtime"]))

        def _spend(pool: list[dict], freed: int) -> int:
            nonlocal removed
            for e in pool:
                if freed >= need:
                    break
                try:
                    # No `ignore_errors=True`: a failed removal must raise
                    # so the `except OSError` below can skip counting it —
                    # otherwise this pass could stop early believing a
                    # shortfall was covered when the dir is still there.
                    shutil.rmtree(e["path"])
                except OSError:
                    continue
                removed += 1
                freed += sizes[id(e)]
            return freed

        removed = 0
        last_resort = [e for e in ordered if id(e) in protected_newest]
        freed = _spend([e for e in ordered if id(e) not in protected_newest], 0)
        if freed < need and last_resort:
            # Nothing else is left and the shortfall still isn't covered —
            # spend the protected "newest for an open issue" entries too,
            # oldest first, rather than staying stuck over the floor.
            _spend(sorted(last_resort, key=lambda e: e["mtime"]), freed)

        return removed

    # Accepted character set for HTTP path parameters forwarded to the
    # filesystem.  Must not contain ``..``, ``/``, or any shell-special
    # characters.  Both repo names and sanitized branch names satisfy this
    # pattern in practice.
    _SAFE_PATH_COMPONENT = re.compile(r"^[a-zA-Z0-9._-]+$")

    def _find_live_worktree(self, repo: str, branch: str) -> Path | None:
        """Locate a live git worktree of *repo* still checked out to *branch* (#914).

        Reads ``git worktree list --porcelain`` on the repo's main checkout
        (``self.repo_paths[repo]``) — the authoritative source for which
        worktrees belong to this repo and what branch each has checked out —
        rather than guessing from directory names under
        ``state_dir/worktrees/``. *branch* is compared in its sanitized form
        (matching the manifest endpoint's path component), so
        ``refs/heads/issue-914-foo`` and the already-sanitized ``branch``
        argument line up regardless of slashes.

        Returns the worktree path, or ``None`` when the repo is unknown to
        this agent, git fails, or no worktree matches.
        """
        repo_path_str = self.repo_paths.get(repo)
        if not repo_path_str:
            return None
        try:
            output = _git(Path(repo_path_str).expanduser(), "worktree", "list", "--porcelain")
        except (_GitError, FileNotFoundError, OSError):
            return None

        current_path: Path | None = None
        for line in output.splitlines():
            if line.startswith("worktree "):
                current_path = Path(line[len("worktree "):])
            elif line.startswith("branch ") and current_path is not None:
                ref = line[len("branch "):]
                name = ref.removeprefix("refs/heads/")
                if _sanitize_branch(name) == branch:
                    return current_path
        return None

    def _process_is_alive(self, assignment_id: str) -> bool:
        """True only when a live ``Popen`` is still tracked for
        *assignment_id* (#4536).

        Ground truth for whether the OS process `_reap`'s own wait loop is
        watching has actually exited yet — a check ON the in-memory
        ``AgentAssignment.status`` flag :func:`_worktree_assignment_is_live`
        reads first, not a replacement for it. In steady state
        the two always agree: ``_spawn`` sets ``status = RUNNING`` and
        registers the ``Popen`` in ``self._processes`` together under the
        same lock, and ``_reap`` flips ``status`` out of ``RUNNING`` and
        pops the ``Popen`` together under the same lock too (see its
        "updating status" comment). They can only disagree when something
        between the worker's process exiting and that final lock block
        raises — `_reap_guarded` logs and swallows the exception and the
        reap thread dies there, leaving ``status`` stuck at ``RUNNING``
        with no ``Popen`` ever un-registered: a stale "active" entry for a
        holder that is, in fact, gone and will never finish on its own.

        ``proc.poll()`` is the non-blocking way to ask "has this child
        already exited" without reaping it out from under `_reap`'s own
        wait loop (which still owns the eventual ``proc.wait()``/exit-code
        read) — it only reports a cached exit status once the OS has
        already recorded one, never blocks, and is safe to call from any
        thread.  No ``Popen`` registered at all (``None``) is read the same
        way as an already-exited one: every call site only ever reaches
        this function when ``status`` claims ``RUNNING``, and ``RUNNING``
        is set only alongside registering a ``Popen`` under the same lock
        — so a ``RUNNING`` status with no matching ``Popen`` is itself
        already the inconsistency this function exists to catch.
        """
        with self._lock:
            proc = self._processes.get(assignment_id)
        if proc is None:
            return False
        return proc.poll() is None

    @staticmethod
    def _tmux_session_alive(assignment_id: str) -> bool:
        """Return True when a ``coord-<assignment_id>`` tmux session is
        genuinely still in use — alive AND its pane is not dead.

        Load-bearing guard for :meth:`clean_worktrees` (#1295): an
        interactive Test/Review/Merge/Work pane keeps its tmux session
        alive for as long as the operator is attached, but the
        ``AgentAssignment`` record can already be in a terminal state
        (or absent, if the agent restarted).  Consulting tmux directly
        is the only reliable "someone is still using this worktree"
        signal.

        Delegates to :func:`coord.interactive.tmux_session_running` (a bare
        ``tmux has-session`` alone is NOT enough — #2541 set
        ``remain-on-exit on`` on every freshly-created coord tmux session so
        a crashed pane's screen stays inspectable, which means
        ``has-session`` now stays ``True`` after ANY pane exit, clean
        success or crash, until a reaper notices and kills it. Without the
        pane-dead check this guard would keep protecting — and thus never
        cleaning up — a worktree whose interactive session has already
        finished, for as long as the now-longer-lived dead session
        lingers). When ``tmux`` is not installed / not running / the
        subprocess errors, we return ``False`` — "no live session, keep
        sweeping" — rather than raising, so one broken tmux install
        never aborts a fleet sweep across the rest of an agent's
        worktrees.
        """
        # Deferred import to keep AgentServer's top-level import graph
        # free of coord.interactive (which pulls in curses/tty helpers
        # the agent process may not want at import time).
        try:
            from coord.interactive import (  # noqa: PLC0415
                tmux_available,
                tmux_session_name,
                tmux_session_running,
            )
        except Exception:  # noqa: BLE001 — defensive; module missing → no guard
            return False
        try:
            if not tmux_available():
                return False
            return tmux_session_running(tmux_session_name(assignment_id))
        except Exception:  # noqa: BLE001 — never propagate out of the sweep
            return False

    @staticmethod
    def _stash_has_content(stash_dir: Path) -> bool:
        """True when *stash_dir* holds at least one real (non-dotfile) file.

        ``stash_artifacts_for_branch`` calls ``mkdir(parents=True,
        exist_ok=True)`` unconditionally, before it knows whether any file
        actually matched a glob pattern (#914 review) — so a bare
        ``stash_dir.exists()`` is true even for a stash that copied zero
        files. Checking for real content instead of mere directory
        existence keeps ``artifact_manifest`` from treating an empty,
        just-created directory as "stash present" (which would return a
        misleading 200 with an empty file list) and keeps the lazy-stash
        retry from self-poisoning: as long as no real content lands, later
        calls keep re-attempting the stash instead of short-circuiting on
        the empty directory forever (until the 3-day GC evicts it).
        """
        if not stash_dir.exists():
            return False
        try:
            return any(
                f.is_file() and not f.name.startswith(".") for f in stash_dir.iterdir()
            )
        except OSError:
            return False

    def artifact_absence_reason(self, repo: str, branch: str) -> str:
        """Ground-truth explanation for why a stash is missing (#914).

        Called by the manifest 404 path once :meth:`artifact_manifest` has
        already tried (and failed) to lazily stash from a live worktree.
        Distinguishes "built but never stashed" — a live worktree for
        *branch* still exists on this host, so the interactive session's
        finalize/``coord report-result`` simply never ran (crash, tmux
        killed, ``coord done`` skipped) — from genuinely absent, so
        ``coord pull-artifact`` stops blaming GC / glob mismatches / missing
        config when none of those is the real cause.
        """
        if (
            not self._SAFE_PATH_COMPONENT.match(repo)
            or not self._SAFE_PATH_COMPONENT.match(branch)
        ):
            return "invalid repo/branch name"
        wt = self._find_live_worktree(repo, branch)
        if wt is not None and wt.exists():
            if not self.artifact_paths.get(repo):
                return (
                    f"a live worktree for branch {branch!r} exists on this host "
                    f"({wt}), but repo {repo!r} has no artifact_paths configured "
                    "— there is nothing to stash."
                )
            return (
                f"a live worktree for branch {branch!r} exists on this host "
                f"({wt}), but the build did not produce any files matching "
                "artifact_paths — the session likely wasn't finalized (crash, "
                "tmux killed, or `coord done` never ran), and re-running the "
                "build or checking the artifact_paths globs may help."
            )
        # #1295 fix item #5: distinguish "a stash directory exists but is
        # empty" from "no stash directory at all".  An empty directory
        # means some stash attempt DID run (the worker path, the
        # interactive finalize path, or the sweep's own best-effort stash
        # of an orphaned worktree) and found 0 matching files — that's a
        # config/build problem (`artifact_paths` doesn't match what got
        # built), not a "nothing ever ran" problem, and the two point the
        # operator in very different directions.
        stash_dir = self.state_dir / "artifacts" / repo / branch
        if stash_dir.exists() and not self._stash_has_content(stash_dir):
            return (
                f"the stash directory for branch {branch!r} exists "
                f"({stash_dir}) but is empty — a stash was attempted (by a "
                "worker's DONE transition, an interactive finalize, or the "
                "hourly worktree sweep) but 0 files matched artifact_paths. "
                f"Check that artifact_paths for repo {repo!r} actually "
                "matches what the build produces, and look for a `stash: 0 "
                "files matched` warning in the agent log around the time "
                "the branch's worktree was last active."
            )
        # #1295: be honest about the possibilities.  The previous wording
        # ("merged and pruned, or nothing was ever built here") quietly
        # skipped the case that motivated this fix: the hourly worktree
        # sweep may have removed a worktree that was still live in a tmux
        # session, in which case the branch was never merged and something
        # WAS being built.  Surface all three plausible causes so
        # `coord pull-artifact`'s error message stops implying a single
        # explanation the agent can't actually distinguish.
        return (
            f"no stash and no live worktree for branch {branch!r} on this host. "
            "possible causes: (1) the branch was already merged and its "
            "worktree pruned; (2) nothing was ever built for this branch on "
            "this host; or (3) the worktree-clean sweep removed a worktree "
            "whose interactive session was still up (see #1295) — check "
            f"`tmux ls | grep coord-` for a live session, and the agent log "
            "for any recent `stash: 0 files matched` warning."
        )

    def artifact_manifest(self, repo: str, branch: str) -> dict | None:
        """Return the artifact manifest for a stash, or ``None`` if missing.

        *branch* must already be sanitized (i.e. the path component form,
        no slashes).  Returns a dict with keys ``files``, ``total_bytes``,
        and ``built_by_assignment_id``, or ``None`` when no stash exists.

        Returns ``None`` (→ 404) when *repo* or *branch* contain path-traversal
        sequences (``..``, ``/``, or characters outside ``[a-zA-Z0-9._-]``).
        The agent server is Tailscale-only, not internet-facing, but rejecting
        malformed params is cheap and prevents any node from probing the
        artifacts directory structure.

        Lazy stash-on-pull safety net (#914): when the stash is empty, a
        missed interactive finalize (the session ended without a clean
        ``coord done`` — crash, tmux killed directly, or finalize skipped)
        can still leave the built worktree sitting on disk. Before reporting
        absence, look for a live worktree still checked out to *branch* and
        stash it now, so `coord pull-artifact` self-heals instead of 404ing
        with a misleading "GC'd / glob mismatch / not configured" guess.
        """
        if (
            not self._SAFE_PATH_COMPONENT.match(repo)
            or not self._SAFE_PATH_COMPONENT.match(branch)
        ):
            return None
        stash_dir = self.state_dir / "artifacts" / repo / branch
        if not self._stash_has_content(stash_dir):
            patterns = self.artifact_paths.get(repo, [])
            wt = self._find_live_worktree(repo, branch) if patterns else None
            if wt is not None and wt.exists():
                copied = stash_artifacts_for_branch(
                    worktree_path=wt,
                    branch=branch,
                    repo_name=repo,
                    patterns=patterns,
                    state_dir=self.state_dir,
                    assignment_id=wt.name,
                )
                if copied > 0:
                    self._artifact_bytes_cache = None
            if not self._stash_has_content(stash_dir):
                return None

        files = []
        for f in sorted(stash_dir.iterdir()):
            if not f.is_file() or f.name.startswith("."):
                continue
            try:
                st = f.stat()
                files.append({"name": f.name, "size": st.st_size, "mtime": st.st_mtime})
            except OSError:
                pass

        aid_path = stash_dir / ".assignment_id"
        built_by: str | None = None
        try:
            built_by = aid_path.read_text(encoding="utf-8").strip()
        except OSError:
            pass

        total_bytes = sum(item["size"] for item in files)
        return {"files": files, "total_bytes": total_bytes, "built_by_assignment_id": built_by}

    def clean_worktrees(
        self,
        *,
        recent_secs: float = 300.0,
        protect: Iterable[str] | None = None,
    ) -> dict:
        """Remove git worktrees for assignments in terminal states.

        Idempotent — safe to call multiple times.  Skips worktrees for:
        - Running or pending assignments (still in use by a worker).
        - Assignments whose ``finished_at`` timestamp is within
          *recent_secs* seconds of now (default 5 min) — protects against
          racing with a worker that just finished/was cancelled.
        - Directories whose ``mtime`` is within *recent_secs* of now —
          this catches the window between ``_setup_worktree`` creating
          the directory and ``assign()`` registering the assignment in
          ``self._assignments``.  Without it, a ``clean_worktrees`` call
          that snapshots ``_assignments`` mid-spawn would treat the
          freshly-created tree as orphaned and ``git worktree remove`` it
          out from under the worker.
        - Worktrees whose ``coord-<assignment_id>`` tmux session is still
          alive on this host (#1295, agent-local live-session guard).  An
          interactive session (Test/Review/Merge/Work) can outlive its
          assignment record in ``self._assignments`` — the record's
          ``finished_at`` reflects the *dispatch subprocess* finishing,
          not the operator detaching — so ``finished_at`` alone is not a
          reliable "worker is done with this tree" signal.  The tmux
          session, on the other hand, is only up while the pane is being
          used; querying it is ground truth.  If ``tmux`` is not
          installed or ``has-session`` fails, we treat that as "no live
          session" and continue the sweep — the check must never abort
          the sweep for other entries.
        - Assignment IDs in the optional *protect* iterable (#1295,
          coordinator-supplied second-tier guard).  The board daemon
          passes a snapshot of every non-terminal assignment_id it knows
          about so a live worker whose record has been lost from
          ``self._assignments`` (agent restart before reload,
          coord.db-only record) is still preserved on the agent side.
          The tmux guard above is the primary defence; *protect* is
          belt-and-braces for cases the local check can't see.
        - Directories that are symlinks (#1295) — we never chase a
          symlink out of the worktree base and delete something else on
          disk.  A symlink in ``state_dir/worktrees/`` is not something
          the agent creates; treat it as opaque and skip.

        Returns ``{"cleaned": N, "kept": M, "bytes_freed": B}`` plus the
        ``cargo_*`` keys from :func:`coord.cargo_cache.sweep` (#1402).  A
        protected entry counts as ``kept`` — the three original keys are
        unchanged so existing callers keep working.

        #1402: the same pass GCs the shared cargo target cache.  It runs on
        both exit paths (a machine may hold a multi-GiB cache with no
        worktrees at all) and never evicts a cache belonging to a repo with
        a live assignment here.
        """
        worktree_base = self.state_dir / "worktrees"
        if not worktree_base.exists():
            return {
                "cleaned": 0,
                "kept": 0,
                "bytes_freed": 0,
                **self._gc_cargo_cache(),
            }

        now = time.time()
        protect_set: set[str] = set(protect) if protect else set()

        with self._lock:
            assignments = dict(self._assignments)

        # #460 (Part 3): collect branches that PENDING assignments will need so
        # the 300 s recent-skip is bypassed for terminal worktrees that hold one
        # of those branches.  Without this, a terminal worktree from a just-
        # failed assignment would block the next dispatch on the same branch
        # until the cooldown expires, causing _setup_worktree to collide even
        # after the proactive _free_branch_in_worktrees call.
        pending_branches: set[str] = set()
        for _a in assignments.values():
            if _a.status == PENDING:
                b = _a.spec.target_branch or (
                    f"issue-{_a.spec.issue_number}-{_slugify(_a.spec.issue_title)}"
                )
                pending_branches.add(b)

        cleaned = 0
        kept = 0
        bytes_freed = 0

        for entry in worktree_base.iterdir():
            # #1295: never chase symlinks out of state_dir/worktrees/.
            # `Path.is_dir()` follows symlinks, so a bare `not is_dir()`
            # would still admit a symlink-to-directory into the sweep and
            # the eventual `_safe_remove_worktree(...)` could touch whatever
            # the symlink pointed at.  Excluding symlinks up front is the
            # simplest correct guard — the agent never creates them here.
            # (#1693 resolves both sides of the sandbox check as a second
            # line of defence, so a symlink out of `worktrees/` is now
            # refused there too.)
            if entry.is_symlink():
                kept += 1
                continue
            if not entry.is_dir():
                continue
            assignment_id = entry.name
            a = assignments.get(assignment_id)

            # #3670 review: one shared "is this worktree still live"
            # question (`_worktree_assignment_is_live`), also asked by
            # `_free_branch_in_worktrees` — checks, in cheapest-first
            # order: the in-memory RUNNING/PENDING status (double-checked
            # against `self._process_is_alive` for #4536's stale-RUNNING
            # case), the coordinator-supplied `protect_set` (#1295
            # second-tier guard — the agent may have restarted and lost its
            # in-memory record for a worker whose interactive session is
            # still up), and finally the `coord-<assignment_id>` tmux
            # session probe (#1295 agent-local live-session guard — an
            # operator's pane can outlive its assignment record;
            # `_tmux_session_alive` failures collapse to False so the check
            # never raises out of this loop).
            if _worktree_assignment_is_live(
                assignment_id, assignments, protect_set,
                process_alive=self._process_is_alive,
            ):
                kept += 1
                continue

            # Skip recently-finished assignments — the worker process may
            # still be tearing down and have open file handles in the tree.
            # Exception: if a PENDING assignment needs the same branch, clean
            # it up now so the next _setup_worktree doesn't collide (#460).
            if a is not None and a.finished_at is not None:
                age = now - a.finished_at
                if age < recent_secs:
                    terminal_branch = a.branch or (
                        a.spec.target_branch or
                        f"issue-{a.spec.issue_number}-{_slugify(a.spec.issue_title)}"
                    )
                    if terminal_branch not in pending_branches:
                        kept += 1
                        continue
                    # Fall through to cleanup — a pending assignment needs
                    # this branch and we must not let the cooldown block it.

            # Skip directories that were created very recently even when
            # we don't (yet) have an assignment record.  This closes the
            # race window between `_setup_worktree` (which makes the dir)
            # and the `with self._lock: self._assignments[id] = …` insert
            # in `assign()` — if `clean_worktrees` snapshots _assignments
            # in that window, the worktree looks orphaned but the worker
            # is still inside `git worktree add`.
            if a is None:
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    mtime = None
                if mtime is not None and (now - mtime) < recent_secs:
                    kept += 1
                    continue

            # Compute size before removal so the caller knows bytes freed.
            dir_size = _dir_size(entry)

            # #305: stash any configured artifacts before removing the
            # worktree.  Idempotent — if the reap thread already stashed
            # these files, _stash_artifacts is a no-op (the worktree won't
            # exist or the stash dir is simply overwritten).
            if a is not None:
                self._stash_artifacts(a)
            else:
                # #1295 fix item #2: no assignment record at all — the
                # tmux/protect guards above only catch a session that is
                # STILL alive; this is the narrower case they explicitly
                # don't cover — an interactive session that ended without
                # ever running finalize (crash, `tmux kill-session`,
                # network drop before `coord done`).  There is no
                # AgentAssignment to hand to `_stash_artifacts`, so derive
                # the branch/repo straight from git on the worktree itself
                # and attempt a best-effort stash before the tree is
                # destroyed below.
                self._stash_orphaned_worktree(entry, assignment_id)

            # Try a proper git worktree remove first (updates the main
            # repo's worktree bookkeeping).  Fall back to brute-force rmtree
            # if git isn't available or the main repo has moved — but only
            # inside `worktree_base` (#1693): an orphaned sweep entry whose
            # admin record git has already pruned is still removable, while
            # anything resolving outside the sandbox (or onto the base
            # checkout) is refused and counted as kept.
            repo_path_str: str | None = None
            if a is not None:
                repo_path_str = self.repo_paths.get(a.spec.repo_name)
            removed = _safe_remove_worktree(
                Path(repo_path_str) if repo_path_str else None,
                entry,
                sandbox_root=worktree_base,
                prune=False,
            )

            if removed:
                bytes_freed += dir_size
                cleaned += 1
            else:
                kept += 1

        # #1402: bound the shared cargo cache FIRST. On a machine below
        # the free-space floor because the cargo cache is far over its own
        # cap, running the artifact pressure pass before this one would
        # evict stashes — including open-issue ones — to cover a
        # shortfall the cargo eviction right after would have covered on
        # its own. Running cargo first means `_gc_artifacts` below sees
        # whatever free space THIS pass already bought back, so it only
        # ever evicts a stash the cargo GC couldn't have saved.
        cargo_gc_result = self._gc_cargo_cache()

        # #305: GC old artifact stashes in the same pass so callers don't
        # need a separate endpoint.  Default TTL is 3 days.
        self._gc_artifacts()

        return {
            "cleaned": cleaned,
            "kept": kept,
            "bytes_freed": bytes_freed,
            **cargo_gc_result,
        }

    def _gc_cargo_cache(self) -> dict:
        """Bound the shared cargo target cache (#1402).

        Repos with a pending/running assignment on this agent are protected
        from *eviction* so the GC can never delete a target dir out from
        under a build in flight.  #2137: they are still eligible for
        intra-repo *pruning* (incremental dirs, stale profile dirs) when
        nothing is actually compiling against them — otherwise the busiest
        repo on the machine is also the one whose cache can never be
        reclaimed, which is how ``cargo-target/quadraui`` reached 38G against
        a 20 GiB cap and filled ``/home``.

        Also passes the absolute free-disk floor (#2137 item 4) and, since
        #2919, every local checkout's own ``target/`` dir
        (``checkout_target_dirs``) — without this the floor can only ever
        reclaim from the shared cache, which is precisely the 2026-08-28
        incident: a stale ``~/src/quadraui/target`` sat untouched two
        directories away while the sweep evicted the whole cache to
        compensate for bytes it structurally could not reach.  Mirrors
        ``fix_cargo_targets``'s own ``_checkout_target_dirs`` in
        ``coord/health/checks/cargo_targets.py``.  Also parks the sweep's
        verdict where the ``cargo_targets`` health check can read it so
        ``cargo_over_cap`` reaches an operator instead of dead-ending in this
        dict.  Best-effort: any failure degrades to an empty dict rather than
        aborting the worktree sweep that calls it.
        """
        with self._lock:
            live_repos = {
                a.spec.repo_name
                for a in self._assignments.values()
                if a.status in (PENDING, RUNNING)
            }
        try:
            from coord.health.context import local_checkouts  # noqa: PLC0415

            checkout_target_dirs = [
                c.path / "target" for c in local_checkouts(self._health_config)
            ]
            result = cargo_cache.sweep(
                self.state_dir,
                protect_repos=live_repos,
                free_floor=cargo_cache.free_floor_bytes(),
                checkout_target_dirs=checkout_target_dirs,
            )
        except OSError as e:  # pragma: no cover - defensive
            _log.warning("cargo cache GC failed: %s", e)
            return {}
        if result.get("cargo_over_cap"):
            _log.warning(
                "cargo cache still over cap after GC: %s",
                result.get("cargo_over_cap_reason") or "unknown reason",
            )
        cargo_cache.write_gc_status(self.state_dir, result)
        # #4484: remember whether THIS sweep was blocked by a live build —
        # `_maybe_retry_cargo_gc` consults this to decide whether the next
        # build/leg finishing on this machine is worth an immediate retry,
        # rather than waiting for the next hourly pass.
        self._cargo_gc_blocked_by_build = bool(result.get("cargo_prune_blocked"))
        return result

    def _maybe_retry_cargo_gc(self) -> None:
        """#4484: retry the cargo-cache GC right when a build/leg on this
        machine ends, if the last sweep could not get under cap/floor
        specifically because a live build blocked pruning.

        ``_gc_cargo_cache`` already runs on an hourly cadence via
        ``clean_worktrees``; a machine busy enough to always have SOME
        build live can miss every one of those passes (see #4484's
        incident — three consecutive hourly sweeps all found a live build
        in the same repo). Calling this from :meth:`_cleanup_worktree_locked`
        — reached right after a worker's process has exited and its
        worktree is torn down, whether it finished, was cancelled, or
        failed to even write to its worktree — means the retry fires at
        the one moment the build that was blocking the GC is most likely
        to have just ended, no matter which repo it was for: a cheap,
        best-effort nudge, never a correctness requirement (the hourly
        pass is still the backstop). Never raises: a failure here must
        not interrupt worktree cleanup.
        """
        if not self._cargo_gc_blocked_by_build:
            return
        try:
            self._gc_cargo_cache()
        except Exception:  # noqa: BLE001 — best-effort nudge, never abort cleanup
            _log.warning("cargo cache GC retry after leg completion failed", exc_info=True)

    def _low_disk_reason(self) -> str | None:
        """``None`` when this machine's disk has room, otherwise why not.

        #4484: the ONE "is this machine too low on disk to start new work"
        question — :meth:`assign`'s low-disk hold is the only caller today,
        but the floor itself (:func:`coord.cargo_cache.free_floor_bytes`) is
        the exact same one :meth:`_gc_cargo_cache` and
        :meth:`_gc_artifacts_under_pressure` already enforce for the cargo
        cache and the artifact stash respectively — one physical disk, one
        floor, never three independently-tuned guesses about the same free-
        space number.

        Reads free space on the filesystem backing ``self.state_dir``
        (where both ``cargo-target/`` and ``artifacts/`` actually live) via
        a fresh ``shutil.disk_usage`` call every time — no caching, so a
        human freeing space (or a GC pass finishing) is visible on the very
        next dispatch attempt. Fails open (``None``, i.e. "not low") on any
        ``OSError`` reading disk usage, and when the floor is disabled
        (``COORD_CARGO_FREE_FLOOR_GB=0``) — a probe failure must never by
        itself block dispatch.
        """
        floor = cargo_cache.free_floor_bytes()
        if not floor:
            return None
        try:
            free = shutil.disk_usage(str(self.state_dir)).free
        except OSError:  # pragma: no cover - defensive
            return None
        if free >= floor:
            return None
        floor_gb = floor / (1024.0 ** 3)
        free_gb = free / (1024.0 ** 3)
        return (
            f"free disk space ({free_gb:.1f}G) is below the {floor_gb:.1f}G floor "
            f"(COORD_CARGO_FREE_FLOOR_GB)"
        )

    def active_assignment_count(self, *, now: float | None = None) -> int:
        """How many assignments are genuinely still in flight right now.

        #3363: the ONE predicate every "is this host busy" surface must
        call. Before this, `_idle_restart_target`, `/update`'s post-swap
        busy check, and `/rollback`'s busy check (all in
        `coord/agent_app.py`) each independently re-derived
        ``status in (PENDING, RUNNING)`` straight off ``self._assignments``
        — three copies of the same question, agreeing right up until one of
        them needed to disagree. A PENDING/RUNNING entry that never reaches
        a terminal status (worker killed out from under it, a dispatch that
        crashed between insert and spawn, a stop that didn't write back) is
        "active" by that raw predicate forever, since nothing but a process
        restart clears ``_assignments`` — and every restart path above
        refuses to act while count > 0, so the phantom permanently blocks
        the one thing that would clear it (see #3363's six-day macmini
        deadlock).

        Delegates the actual scan (and phantom finalization) to
        :meth:`_active_assignment_ids`.
        """
        return len(self._active_assignment_ids(now=now))

    def _phantom_age_ceiling_s(self, assignment: AgentAssignment) -> float:
        """Resolve the phantom-age ceiling for *this specific* assignment.

        #3363 review: the ceiling used to be the hardcoded module constant
        ``_PHANTOM_ASSIGNMENT_MAX_AGE_S``, sized only off the compile-time
        ``_DEFAULT_RUNTIME_CEILING_S``. That ignored an operator who
        legitimately raised (or disabled) the runtime ceiling — either
        fleet-wide (``self.runtime_ceiling_s``) or for this one leg
        (``AssignmentSpec.runtime_ceiling_s``), both documented, supported
        overrides (`coord/config.py:252-263`). Mirrors ``_reap``'s own
        per-leg resolution (~line 9588): a positive ``spec.runtime_ceiling_s``
        raises the base above this agent's own configured default, then the
        result is floored at ``_DEFAULT_RUNTIME_CEILING_S`` and the same
        margin is added — so a higher configured ceiling only ever pushes
        this watchdog further OUT, never in.

        This only bounds how stale a record is allowed to look before it
        even becomes a *candidate* for phantom finalization — a record
        whose process is confirmed still alive is never finalized by
        ``_active_assignment_ids`` regardless of this value (see there), so
        a leg that legitimately disables its own runtime ceiling is still
        protected even though this method always returns a finite number.
        """
        base = self.runtime_ceiling_s or 0.0
        raw_spec_ceiling = getattr(
            getattr(assignment, "spec", None), "runtime_ceiling_s", None
        )
        if isinstance(raw_spec_ceiling, (int, float)) and raw_spec_ceiling > 0:
            base = max(base, float(raw_spec_ceiling))
        return max(base, _DEFAULT_RUNTIME_CEILING_S) + _PHANTOM_AGE_MARGIN_S

    def _active_assignment_ids(self, *, now: float | None = None) -> list[str]:
        """IDs of assignments still genuinely active, aging out phantoms.

        A PENDING/RUNNING entry older than
        :meth:`_phantom_age_ceiling_s` (measured from ``started_at`` once
        RUNNING, ``created_at`` while still PENDING) is a *candidate* for
        being a leaked bookkeeping record rather than live work — but age
        alone is never proof of death (#2096: an unconfirmed verdict, in
        either direction, is a defect). Before finalizing, this consults
        the same ground truth ``cancel()``/``_reap`` already use elsewhere
        in this class: ``self._processes.get(aid)``. Only when the process
        is CONFIRMED not alive (no entry, or ``proc.poll()`` returns a real
        exit code) is the record excluded from the returned IDs AND
        finalized in place (flipped to FAILED with an explanatory
        ``error``, ``finished_at`` stamped) so it stops looking active on
        every other surface too — `/status`, `coord usage`, the board
        reconciler — not merely in this count. A stale-looking record whose
        process is still confirmed alive is left completely alone (still
        counted active, status untouched) — force-finalizing it here would
        orphan the real subprocess with no WIP push, since a FAILED record
        no longer shows up in `/restart`'s `pending_ids` scan that would
        otherwise `cancel(aid, push_mode="branch")` it gracefully.

        Logged at ERROR so it shows up in the agent's own log, since
        finalizing a phantom is itself a symptom worth an operator noticing
        (see #3363 suggested fix item 3 — persistent phantoms should
        eventually surface in `coord release verify`, not just here).
        """
        now = time.time() if now is None else now
        active: list[str] = []
        # #3363 review: iterate `.items()` and key off the DICT key, not
        # `a.id` — a couple of existing tests plant a bare status-only stand-
        # in object straight into `_assignments` (no `id`/`started_at`/
        # `created_at` at all) to exercise the busy-veto in isolation.
        # `getattr(..., None)` below is the same defensiveness applied to
        # the timestamp reads: a stand-in with no age info reads as age 0
        # (never a phantom), which preserves every pre-#3363 test's
        # "PENDING/RUNNING always counts as busy" expectation unchanged.
        to_finalize: list[tuple[str, AgentAssignment, str, float]] = []
        with self._lock:
            for aid, a in self._assignments.items():
                if a.status not in (PENDING, RUNNING):
                    continue
                age_ref = (
                    getattr(a, "started_at", None) if a.status == RUNNING
                    else getattr(a, "created_at", None)
                )
                age = now - age_ref if age_ref is not None else 0.0
                if age <= self._phantom_age_ceiling_s(a):
                    active.append(aid)
                    continue
                # #3363 review: unconfirmed death is the same anti-pattern
                # (epic #2096) as unconfirmed success — consult the actual
                # process before declaring this record dead. A live PID
                # here means real work is still in flight no matter how
                # stale the bookkeeping timestamp looks, so it stays active
                # and untouched; the normal `_reap` thread watching that
                # same process (with its own correctly-resolved runtime
                # ceiling) remains the one path that ever finalizes it.
                proc = self._processes.get(aid)
                if proc is not None and proc.poll() is None:
                    active.append(aid)
                    continue
                to_finalize.append((aid, a, a.status, age))
            for _aid, a, _prior_status, age in to_finalize:
                ceiling = self._phantom_age_ceiling_s(a)
                a.status = FAILED
                a.finished_at = now
                a.error = (
                    f"phantom assignment (#3363): stuck in {_prior_status!r} "
                    f"for {age / 3600.0:.1f}h with no live process behind it, "
                    f"past the {ceiling / 3600.0:.1f}h bookkeeping ceiling "
                    "with no terminal status update — finalized "
                    "automatically so it stops blocking restart"
                )
        if to_finalize:
            for aid, a, prior_status, age in to_finalize:
                _log.error(
                    "finalizing phantom assignment %s (was %s for %.0fs, "
                    "repo=%s) so it stops blocking restart (#3363)",
                    aid, prior_status, age,
                    getattr(getattr(a, "spec", None), "repo_name", "?"),
                )
            self._persist()
        return active

    def _status_dict_for(self, a: "AgentAssignment") -> dict:
        """Per-assignment ``/status`` enrichment shared by
        :meth:`list_assignments` (all ids) and :meth:`get_assignment_status`
        (one id, #4141) — one place computes this answer rather than two
        independently-drifting ones (#2096)."""
        from coord.worker_events import is_stream_json, parse_log

        d = a.to_status_dict()
        if a.status == RUNNING:
            try:
                prog = self.progress(a.id)
            except Exception:
                prog = None
            if prog:
                d["progress"] = prog
            # #1632: when this worker last SAID anything, as Unix
            # seconds.  The output-silence probe is the one that catches
            # failures with no symptom except duration, and only this
            # machine can see its own log file — the coordinator cannot
            # stat a remote path.  A single `stat` on a file that is
            # already open for append, wrapped so a vanished log can
            # never break `/status`.
            if a.log_path:
                try:
                    d["last_output_at"] = os.path.getmtime(a.log_path)
                except OSError:
                    pass
            # Tail-read stream-json log for live summary fields.
            if a.log_path and is_stream_json(a.log_path):
                try:
                    summary = parse_log(a.log_path)
                except Exception:
                    summary = None
                if summary is not None:
                    d["model_used"] = summary.model_used
                    d["turns"] = summary.num_turns
                    d["cost_so_far"] = summary.total_cost_usd
                    d["last_tool"] = summary.last_tool
                    d["rate_limited"] = summary.rate_limited
        else:
            # For terminal assignments, parse the whole log (tail_bytes=0)
            # so we can report final totals reliably.
            if a.log_path and is_stream_json(a.log_path):
                try:
                    summary = parse_log(a.log_path, tail_bytes=0)
                except Exception:
                    summary = None
                if summary is not None:
                    d["model_used"] = summary.model_used
                    d["total_cost_usd"] = summary.total_cost_usd
                    d["num_turns"] = summary.num_turns
                    d["stop_reason"] = summary.stop_reason
                    # #667: expose token counts so the coordinator can
                    # persist them even when the log is only on this machine.
                    d["input_tokens"] = summary.input_tokens
                    d["output_tokens"] = summary.output_tokens
                    d["cache_creation_tokens"] = summary.cache_creation_tokens
                    d["cache_read_tokens"] = summary.cache_read_tokens
        return d

    def list_assignments(self) -> dict:
        # #1492: clear any ADVISORY entry that's gone terminal on GitHub
        # before serving the completed list — see `_prune_terminal_advisory`
        # docstring for the rate limiting and fail-open behavior.
        try:
            self._prune_terminal_advisory()
        except Exception:  # noqa: BLE001 — must never break /status
            _log.warning("_prune_terminal_advisory failed", exc_info=True)

        # #1468: clear any ADVISORY entry superseded by a later DONE retry
        # for the same issue — see `_prune_superseded_advisory` docstring.
        try:
            self._prune_superseded_advisory()
        except Exception:  # noqa: BLE001 — must never break /status
            _log.warning("_prune_superseded_advisory failed", exc_info=True)

        with self._lock:
            assignments = list(self._assignments.values())
        active = []
        completed = []
        for a in assignments:
            d = self._status_dict_for(a)
            if a.status == RUNNING:
                active.append(d)
            else:
                completed.append(d)
        return {"active": active, "completed": completed}

    def get_assignment_status(self, assignment_id: str) -> dict | None:
        """Single-id counterpart to :meth:`list_assignments`/``/status``,
        backing the ``GET /assignments/<id>`` endpoint (#4141).

        ``coord.diagnose.sweep_dead_running_rows``'s phantom-row heal used
        to infer an assignment's liveness only from whether its id appeared
        in ``/status``'s ``active`` list — an assignment that just reached a
        terminal state on THIS agent (a real completion landing right as the
        sweep runs) has already left that list, so a match-in-active check
        alone reads identically to "this agent has no memory of it", i.e. a
        truly dead/phantom row. Returning the agent's own record for one id
        regardless of its status (PENDING/RUNNING/DONE/FAILED/CANCELLED/
        ADVISORY) lets a caller tell "finishing right now" apart from
        "actually gone" instead of conflating them.

        Returns ``None`` (the route serves this as 404) when this agent has
        no record of *assignment_id* at all.
        """
        a = self.get(assignment_id)
        if a is None:
            return None
        return self._status_dict_for(a)

    def _servable_repos(self) -> tuple[list[str], dict[str, str]]:
        """#1527: split ``self.repos`` into servable vs degraded.

        A repo is servable only when it has a ``repo_paths`` entry AND that
        path exists on disk right now — mirrors the same two checks
        ``list_repos`` below already makes per-repo, just collapsed to a
        reason string instead of a full git-status dict (``/health`` is
        polled far more often than ``/repos`` and must stay cheap — no
        ``git rev-parse`` here, just a ``Path.exists()`` stat per repo).

        Returns ``(servable_repo_names, {repo_name: reason})`` — the second
        dict is empty when every configured repo is servable.
        """
        servable: list[str] = []
        degraded: dict[str, str] = {}
        for repo_name in self.repos:
            path_str = self.repo_paths.get(repo_name)
            if not path_str:
                degraded[repo_name] = "no repo_path configured for this machine"
                continue
            path = Path(path_str).expanduser()
            if not path.exists():
                degraded[repo_name] = f"repo_path does not exist: {path}"
                continue
            servable.append(repo_name)
        return servable, degraded

    def fix_graph(self, repo_name: str, *, timeout: float = 600.0) -> dict:
        """Repair the machine-local half of graphify for *repo_name* here
        (#2237 item 1 — the agent side of ``coord repo doctor --fix``).

        The whole point of routing this through the agent is that the
        operator's laptop is *not* where the workers run: layer 5 was the one
        onboarding layer probed only on the machine running the command, so a
        repo with a graph on the operator's box and none on dellserver
        reported clean. Repairing it has the same shape — a fix that only
        ever repairs the local clone fixes the machine that needed it least.

        Idempotent and never touches a tracked file:
        :func:`coord.graph_health.apply_local_graph_fix` sets
        ``core.hooksPath`` and builds a missing graph, and refuses outright
        when the repo does not ship ``.githooks/post-checkout`` (a versioned
        change, which is a PR against that repo and must never be automated).

        Returns the :meth:`~coord.graph_health.GraphFixResult.to_dict` shape
        plus ``repo``. An unknown repo, or one with no checkout on this
        machine, comes back as a ``refused`` result rather than an error —
        the caller is sweeping every machine and wants a per-machine answer,
        not an exception that hides the other machines' results.
        """
        from coord.graph_health import GraphFixResult, apply_local_graph_fix  # noqa: PLC0415

        path_str = self.repo_paths.get(repo_name)
        if not path_str:
            result = GraphFixResult(
                repo_path="",
                refused=f"no repo_path configured for {repo_name!r} on this machine",
            )
            return {**result.to_dict(), "repo": repo_name}

        repo_path = Path(path_str).expanduser()
        result = apply_local_graph_fix(repo_path, timeout=timeout)
        # A rebuild that succeeds here invalidates whatever this HEAD was
        # last recorded as failing (guard 3's bookkeeping) — otherwise the
        # self-heal would keep replaying a stale failure reason at an
        # operator who just fixed it by hand.
        if result.ok:
            with self._lock:
                self._graph_rebuild_failed.pop(str(repo_path), None)
            self._local_health_cache = None
        return {**result.to_dict(), "repo": repo_name}

    def reconcile_drive_queue(self, *, timeout: float = 120.0) -> dict:
        """``coord drive-queue tick --reconcile-only`` — run on THIS machine
        (#2373 — ``coord release propagate``'s drain-deadline escalation
        fans this out to a host it has cordoned but that will not drain, via
        `_reconcile_launch_host` in `coord/commands/release.py`).

        Only the machine that launched a `running` drive-queue entry can
        resolve it (the #1870 cross-host guard in
        `coord.drive_queue._reconcile_running` is keyed on a LOCAL tmux
        read); this method is that resolution, reachable over this agent's
        HTTP API instead of a human's SSH session. Full incident writeup
        (claude-coordinator#2360) and rationale: `_reconcile_launch_host`'s
        docstring and docs/AGENT_OPERATIONS.md's #2373 section.

        Delegates to :func:`coord.reconcile_tick.run_reconcile_tick` — the
        same shared implementation `coord release propagate`'s own
        `_run_reconcile_tick` (`coord/commands/release.py`) calls, so there
        is exactly one implementation of "what a reconcile-only tick does",
        not two that can drift apart.

        Returns ``{"ok": bool, "detail": str}``. ``ok=False`` with a
        ``no local coordinator.yml`` detail when this agent has no on-disk
        config to pass as ``--config`` — thin-client/config-free mode
        (docs/EPHEMERAL_WORKERS.md) has nothing for a queue tick to resolve
        against here. Never raises: the caller (`/drive-queue-reconcile`) is
        a best-effort self-heal step inside a larger escalation, not a gate
        that may take propagation down with it.
        """
        from coord.reconcile_tick import run_reconcile_tick  # noqa: PLC0415

        config_path = getattr(self._health_config, "path", None)
        if not config_path:
            return {
                "ok": False,
                "detail": (
                    "no local coordinator.yml on this agent — cannot resolve "
                    "a --config path for the tick"
                ),
            }
        ok, detail = run_reconcile_tick(config_path, timeout=timeout, detail_limit=2000)
        return {"ok": ok, "detail": detail}

    def list_repos(self) -> dict[str, dict]:
        """Return local HEAD / branch / dirty flag for each configured repo.

        Per-repo errors (missing path, not a git repo, etc.) come back as an
        `error` field rather than failing the whole call — the coordinator
        wants a complete picture across machines even when one is broken.
        """
        result: dict[str, dict] = {}
        for repo_name in self.repos:
            path_str = self.repo_paths.get(repo_name)
            if not path_str:
                result[repo_name] = {"error": "no repo_path configured for this machine"}
                continue
            path = Path(path_str).expanduser()
            if not path.exists():
                result[repo_name] = {"error": f"path does not exist: {path}"}
                continue
            try:
                sha = _git(path, "rev-parse", "HEAD")
                branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
                porcelain = _git(path, "status", "--porcelain")
            except _GitError as e:
                result[repo_name] = {"error": str(e), "path": str(path)}
                continue
            result[repo_name] = {
                "sha": sha,
                "branch": branch,
                "dirty": bool(porcelain.strip()),
                "path": str(path),
            }
        return result

    def _resolve_provider(self, spec: AssignmentSpec) -> "object | None":
        """Resolve ``spec.provider`` to a live provider instance (#1796).

        Precedence:

        1. ``spec.provider is None`` → returns ``None``, the legacy "no
           provider requested" case.  Every call site treats ``None`` as
           "run the pre-#324 default claude path" — unchanged, and the
           ONLY case that still does so silently (no-config parity
           requirement, #324).
        2. ``spec.provider in self._providers`` → the locally configured
           instance (this agent's own ``coordinator.yml`` /
           ``providers.definitions``) wins.  Preserved from pre-#1796
           behaviour: an agent with its own local override of a provider's
           binary/env/extra_args should use ITS OWN definition, not the
           coordinator's wire-carried one.
        3. ``spec.provider_def is not None`` → build a fresh provider from
           the wire-carried definition (#1796's fix).  This is the path a
           config-free agent (docs/EPHEMERAL_WORKERS.md — no local
           ``coordinator.yml``, no board service) takes for every named
           provider, since it has no local ``providers.definitions``
           registry to look ``spec.provider`` up in at all.
        4. Otherwise → raise :class:`ValueError`.  Before #1796 this case
           silently fell through to the legacy claude path — the exact bug
           #1796 exists to close: an explicitly requested provider that
           cannot be honoured must be refused, never silently substituted.
           Every caller of this method is expected to let the ValueError
           propagate as a refused assignment (``assign()``'s HTTP handler
           turns it into a 400), not swallow it — that ``except ValueError``
           handler in ``agent_app.py``'s ``assign`` route already existed
           before #1796 (e.g. for the #425/#437 capability gates below);
           this method just reuses it, it doesn't add it.

        Returns:
            ``None`` for the legacy no-provider case, otherwise a
            duck-typed provider object (``build_command``/``initial_input``/
            ``capabilities``/``env``/``result_marker``/``parse_log``).

        Raises:
            ValueError: ``spec.provider`` is set but cannot be resolved from
                either the local registry or ``spec.provider_def``, or
                ``spec.provider_def`` itself is malformed / names an unknown
                provider type.
        """
        if spec.provider is None:
            return None
        if spec.provider in self._providers:
            local = self._providers[spec.provider]
            if spec.provider_def is not None:
                # #2326: step 2 (local override) is winning over a wire
                # provider_def the coordinator DID send — the precedence is
                # deliberate (see docstring), but before this the decision
                # left no trace, which is why a days-stale local registry
                # silently shadowing a fresh coordinator edit took a live
                # `/proc/<pid>/environ` probe to catch instead of a log
                # line. Env keys only (not values) — provider env commonly
                # carries API keys/tokens, and the point here is "does this
                # instance carry the key the coordinator's does", not the
                # secret itself.
                try:
                    local_env_keys = sorted(local.env())  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001 — logging must never break dispatch
                    local_env_keys = None
                wire_env_keys = sorted((spec.provider_def or {}).get("env") or {})
                _log.info(
                    "coord agent: provider %r resolved from this agent's "
                    "local providers.definitions (env keys=%s), overriding "
                    "the coordinator's wire-carried provider_def (env "
                    "keys=%s) — local-wins-over-wire is deliberate "
                    "precedence (#1796); if that's not what you expected, "
                    "check this agent's own coordinator.yml for a stale "
                    "definition (#2326)",
                    spec.provider,
                    local_env_keys,
                    wire_env_keys,
                )
            return local
        if spec.provider_def is not None:
            from coord.providers import build_provider_from_wire  # noqa: PLC0415

            try:
                return build_provider_from_wire(spec.provider, spec.provider_def)
            except ValueError as e:
                raise ValueError(
                    f"refusing assignment: provider {spec.provider!r} could "
                    f"not be constructed from its dispatch-payload "
                    f"provider_def: {e}"
                ) from e
        raise ValueError(
            f"refusing assignment: provider {spec.provider!r} could not be "
            f"resolved — it is not in this agent's local providers registry "
            f"({sorted(self._providers) if self._providers else 'none configured'}) "
            f"and the dispatch payload carried no provider_def to construct "
            f"it from (an older coordinator that predates #1796, or a "
            f"provider name with no matching providers.definitions entry "
            f"coordinator-side).  Refusing rather than silently falling "
            f"back to the legacy claude path (#1796): the recorded "
            f"provider must match the binary actually executed.  Configure "
            f"this provider in this agent's own coordinator.yml, or "
            f"redeploy a coordinator new enough to send provider_def."
        )

    def _resolve_provider_best_effort(self, spec: AssignmentSpec) -> "object | None":
        """Non-raising variant of :meth:`_resolve_provider` for post-spawn,
        log-parsing-only call sites (``_reap``) (#1796).

        By the time ``_reap`` runs, this assignment already spawned
        successfully — ``assign()``/``_spawn()`` already resolved the SAME
        ``spec`` via :meth:`_resolve_provider` without raising.  A failure
        here would only mean a redundant re-resolution went wrong for some
        unexpected reason; #1796 mandates refusal at DISPATCH time, not a
        crash of the best-effort reap/log-parsing path for an
        already-running (or already-finished) worker.  Degrades to
        ``None`` (the caller's existing "use the default claude-shaped
        parser" fallback) on any :class:`ValueError`.
        """
        try:
            return self._resolve_provider(spec)
        except ValueError:
            return None

    def assign(self, spec: AssignmentSpec) -> AgentAssignment:
        """Accept an assignment and spawn the worker. Returns immediately."""
        # #2299: refresh from coordinator.yml before the repo gate below.
        # /health already reloads on every poll, but gating dispatch on
        # "someone happened to poll first" would make repo onboarding depend
        # on poll timing; this costs one stat() in the steady state and makes
        # the guarantee unconditional — the dispatch that arrives after the
        # edit is served, full stop.
        self._maybe_reload_config()
        if self.repos and spec.repo_name not in self.repos:
            raise ValueError(
                f"this agent does not handle repo {spec.repo_name!r} "
                f"(supported: {self.repos})"
            )

        repo_path = Path(spec.repo_path).expanduser()
        if not repo_path.exists():
            raise ValueError(f"repo path does not exist: {repo_path}")

        # #4484: refuse a new Work/Test leg while this machine is below the
        # shared free-space floor — the one check `_low_disk_reason` answers
        # for every caller (see there). Resolved fresh on every `assign()`
        # call, so dispatch resumes on its own the moment clean-up (or an
        # operator) frees space back above the floor — no separate "is this
        # still blocked" state to go stale.
        #
        # This refusal crosses the `/assign` HTTP boundary as a plain 400
        # — `cargo_cache.LOW_DISK_HOLD_MARKER` is embedded in the message
        # precisely so the coordinator-side caller (`coord.dispatch.
        # dispatch()`) can tell this refusal apart from any other 400 and
        # turn it into a re-evaluable, zero-attempt-spent `DispatchRefused`
        # instead of a plain retryable `httpx.HTTPError` — see
        # `LOW_DISK_HOLD_MARKER`'s own docstring for the full chain.
        if spec.type in DISK_HOLD_SPEC_TYPES:
            disk_reason = self._low_disk_reason()
            if disk_reason is not None:
                raise ValueError(
                    f"refusing to accept a {spec.type!r} assignment on this "
                    f"machine: {disk_reason}. Retry once space is freed — "
                    "this agent re-checks free space on every dispatch "
                    "attempt, so nothing further needs to be done here once "
                    f"the floor is cleared. {cargo_cache.LOW_DISK_HOLD_MARKER}"
                )

        if spec.pull_repos:
            unknown = [r for r in spec.pull_repos if r not in self.repo_paths]
            if unknown:
                raise ValueError(
                    f"pull_repos references repos with no repo_path on this agent: {unknown}"
                )

        # #425/#324/#1796 capability gates: only run when spec.provider is
        # set.  `_resolve_provider` implements the full resolution chain
        # (local registry → wire-carried provider_def → refuse — see its
        # docstring) and raises ValueError when spec.provider cannot be
        # resolved at all, which propagates out of `assign()` as a refused
        # assignment.  When spec.provider is None, resolution returns None
        # and both gates below are no-ops, so the default ``claude -p`` path
        # runs unchanged (no-config parity requirement, #324).
        if spec.provider is not None:
            provider_obj = self._resolve_provider(spec)
            caps = provider_obj.capabilities()  # type: ignore[attr-defined]

            # Safety gate (#425): refuse write-capable assignment types on any
            # provider that does NOT enforce the deny-list.  Non-mutating
            # types (plan / refinement / test-chat / new-issue-chat) may still
            # use unverified providers because they can't push code or open PRs.
            if (
                not caps.enforces_deny_list
                and spec.type in WRITE_CAPABLE_SPEC_TYPES
            ):
                raise ValueError(
                    f"refusing to spawn spec.type={spec.type!r} on provider "
                    f"{spec.provider!r}: this provider reports "
                    "capabilities().enforces_deny_list=False — its deny-list "
                    "enforcement has not been verified, so the agent will not "
                    "run write-capable assignment types on it.  Use a "
                    "non-mutating type (plan, refinement, test-chat, "
                    "new-issue-chat) or switch to a provider that enforces "
                    "the deny-list (e.g. 'claude')."
                )

            # Resume gate (#324): refuse session-resume when the provider
            # doesn't support the --resume flag.  A provider with
            # capabilities().resume=False has no concept of session continuity;
            # passing resume_session_id would be silently ignored, misleading
            # the coordinator into thinking the worker loaded the prior context.
            if spec.resume_session_id and not caps.resume:
                raise ValueError(
                    f"refusing to resume session {spec.resume_session_id!r} "
                    f"on provider {spec.provider!r}: "
                    "capabilities().resume=False — this provider does not "
                    "support session resume via --resume.  Use a provider "
                    "with resume=True (e.g. 'claude') or dispatch without "
                    "resume_session_id."
                )

        assignment = AgentAssignment(
            id=uuid.uuid4().hex[:12],
            spec=spec,
            status=PENDING,
        )
        assignment.log_path = str(self.log_dir / f"{assignment.id}.log")
        # #4567: record the briefing as the FIRST line of the log, before
        # any of the branches below (pull-deps, worktree setup, the actual
        # spawn) touch the file — every one of them opens `log_path` in
        # append mode, so whatever is written here survives as line 1
        # regardless of which path this assignment takes, including one
        # that fails before a worker is ever spawned.
        try:
            with open(assignment.log_path, "w", encoding="utf-8") as _briefing_fh:
                _briefing_fh.write(_briefing_record_line(spec.briefing))
        except OSError:
            # Best-effort — an unwritable log dir is caught (and reported)
            # by the spawn path itself moments later; never refuse
            # dispatch just because the audit record couldn't be written.
            pass

        if spec.type in ("plan", "refinement", "test-chat", "new-issue-chat", "milestone-chat"):
            # No-worktree run: none of these touch git (no branch is created
            # or modified) — plan/refinement/test-chat/new-issue-chat are
            # additionally read-only everywhere; milestone-chat (#770) is
            # the one exception that CAN mutate GitHub (the tracking issue
            # body, via `coord milestone write-order`) despite needing no
            # worktree — see WRITE_CAPABLE_SPEC_TYPES for that axis. For
            # chat sessions (#315 / #314 / #316 / #770), the stable cwd is
            # also required so claude-cli's `--resume <session_id>` finds
            # the prior session file on subsequent turns: claude scopes
            # sessions by cwd (mangled into ~/.claude/projects/<cwd-key>/),
            # and a per-assignment worktree gives every turn a different cwd.
            with self._lock:
                self._assignments[assignment.id] = assignment
            self._persist()

            if spec.pull_repos:
                thread = threading.Thread(
                    target=self._pull_then_spawn,
                    args=(assignment, repo_path),
                    daemon=True,
                    name=f"agent-pull-{assignment.id}",
                )
                thread.start()
            else:
                self._spawn(assignment, repo_path)
            return assignment

        # #3654: register the assignment (status PENDING) BEFORE
        # `_setup_worktree` runs. `_setup_worktree`'s own proactive evict
        # (`_free_branch_in_worktrees`) snapshots `self._assignments` to
        # decide whether a conflicting worktree on the SAME branch is still
        # live (`_worktree_assignment_is_live`, #3670) — but before this,
        # that insert happened only AFTER `_setup_worktree` returned, so a
        # CONCURRENT `assign()` call for the same branch (two independent
        # dispatchers racing a few seconds apart) could snapshot
        # `self._assignments` while THIS call was still mid-clone/fetch —
        # not yet in the dict, no tmux session yet either — and read as a
        # plain stale worktree. That's `clean_worktrees`'s own documented
        # blind spot for the identical window (see its "closes the race
        # window between `_setup_worktree`... and the... insert" comment,
        # which only band-aids it with a recent-mtime skip); for the
        # eviction path there was no such fallback, so the newcomer force-
        # removed the incumbent's worktree out from under its still-running
        # setup. `assignment` is the SAME object mutated in place below
        # (`worktree_path`, `status`, ...), so every later `self.
        # _assignments[assignment.id] = assignment` + `_persist()` is just
        # re-saving it, never a first write.
        with self._lock:
            self._assignments[assignment.id] = assignment
        self._persist()

        # Create worktree for isolation
        try:
            worktree_path = self._setup_worktree(assignment, repo_path)
        except (_GitError, OSError) as e:
            assignment.status = FAILED
            # #4536: give the #3670/#3912 collision refusal its own
            # classification instead of folding it into the generic
            # "worktree setup failed" bucket below — that bucket reads as a
            # permanent environment break (`coord.failure_class.KIND_SETUP`),
            # but a collision clears on its own the moment the holder
            # assignment finishes. `worktree_collision_reason` carries the
            # holder's assignment id in a stable, greppable shape for any
            # direct consumer; `error`'s own text still embeds the full
            # original message (unconditionally scanned by
            # `coord.failure_class.classify_failure` and by `coord gates`'
            # own `_worktree_collision_holder`), so neither loses
            # information relative to the other.
            holder = _worktree_collision_holder_from_error(str(e))
            if holder is not None:
                assignment.worktree_collision_reason = (
                    f"worktree collision: blocked by still-live assignment "
                    f"{holder!r}, which holds this branch's worktree "
                    f"(#3670/#3912): {e}"
                )
                assignment.error = assignment.worktree_collision_reason
            else:
                assignment.error = f"worktree setup failed: {e}"
            assignment.finished_at = time.time()
            with self._lock:
                self._assignments[assignment.id] = assignment
            self._persist()
            return assignment  # Don't raise — let coordinator see the failure

        assignment.worktree_path = str(worktree_path)

        # #1445: refuse to spawn a worker into a worktree it can't actually
        # write to — cheap to catch here (a stat + a JSON parse) vs. a full
        # session that reasons, designs, and only discovers at the very end
        # that it had nowhere to save its work.
        write_issue = check_worktree_writable(
            worktree_path, settings_files=self._worktree_writable_settings_files
        )
        if write_issue is not None:
            assignment.status = FAILED
            assignment.error = f"worktree not writable: {write_issue}"
            assignment.finished_at = time.time()
            with self._lock:
                self._assignments[assignment.id] = assignment
            self._persist()
            # #1445 review: _setup_worktree() above already ran `git worktree
            # add` and created a real branch before this check ran. Leaving
            # that in place on every failed dispatch would leak a fresh
            # worktree per retry — self-defeating for a check whose whole
            # point is catching failures cheaply (and worse, one of the OS-
            # level failures this check catches is a full disk). Tear it down
            # the same way cancel() does.
            self._cleanup_worktree(assignment)
            return assignment  # Don't raise — let coordinator see the failure

        with self._lock:
            self._assignments[assignment.id] = assignment
        self._persist()

        if spec.pull_repos:
            thread = threading.Thread(
                target=self._pull_then_spawn,
                args=(assignment, worktree_path),
                daemon=True,
                name=f"agent-pull-{assignment.id}",
            )
            thread.start()
        else:
            self._spawn(assignment, worktree_path)
        return assignment

    def cancel(
        self,
        assignment_id: str,
        *,
        rescue: bool = False,
        push_mode: str | None = None,
    ) -> AgentAssignment:
        """Terminate a running assignment. Idempotent for already-finished work.

        #1567: any uncommitted work is still committed locally so it is never
        silently destroyed, but by default it is NOT pushed anywhere — an
        operator stopping an assignment has usually decided its in-progress
        work is unwanted, so the old behaviour of publishing it straight onto
        the worker's own branch (replacing the remote tip with exactly the
        thing being stopped) was backwards. Pass ``rescue=True`` (``coord
        stop --rescue``) to push the WIP commit to a disposable
        ``rescue/<assignment_id>`` ref instead — the worker's branch is never
        touched either way.

        *push_mode* is an internal-only escape hatch for callers that are NOT
        an operator-initiated `coord stop` — currently only the agent's own
        ``/restart`` handler, which cancels still-running workers as part of
        a graceful self-restart and should keep publishing their WIP onto the
        worker's own branch exactly as before #1567 (nobody decided that
        work was unwanted; the agent process just needs to come back up).
        When given, it overrides the ``rescue``-derived default.
        """
        with self._lock:
            assignment = self._assignments.get(assignment_id)
            if assignment is None:
                raise KeyError(assignment_id)
            proc = self._processes.get(assignment_id)

        if assignment.status not in (PENDING, RUNNING):
            return assignment

        if proc is not None and proc.poll() is None:
            # Kill the whole process group (proc was spawned with
            # start_new_session=True so proc.pid is the pgid). proc.terminate()
            # alone leaves MCP subprocess children alive and the cancel hangs.
            _killpg_safe(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _killpg_safe(proc.pid, signal.SIGKILL)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

        with self._lock:
            assignment.status = CANCELLED
            assignment.finished_at = time.time()
        self._persist()

        # Clean up worktree after cancellation. #1567: default push_mode is
        # "none" — commit locally only, do not touch the remote — unless the
        # caller explicitly asked to rescue the work onto a disposable ref,
        # or passed an explicit push_mode (see the /restart escape hatch
        # documented above).
        resolved_push_mode = push_mode or ("rescue" if rescue else "none")
        self._cleanup_worktree(assignment, push_mode=resolved_push_mode)

        return assignment

    def inject_message(self, assignment_id: str, text: str) -> None:
        """Inject a new user message into a running worker via its stdin.

        Raises :class:`KeyError` when the assignment doesn't exist on this
        agent, :class:`RuntimeError` when the worker isn't running or when the
        assignment's provider does not support message injection
        (``capabilities().inject=False``), and :class:`BrokenPipeError` when
        the worker closed its stdin (e.g. already finished or crashed).

        The worker picks up the message at its next turn boundary — between
        tool calls, not mid-tool.  Each injection appends a `# inject:`
        marker to the assignment log for traceability.
        """
        with self._lock:
            assignment = self._assignments.get(assignment_id)
            if assignment is None:
                raise KeyError(assignment_id)
            if assignment.status != RUNNING:
                raise RuntimeError(
                    f"assignment {assignment_id} is {assignment.status!r}, not running"
                )
            # #324/#1796: capability gate — refuse injection when the
            # provider reports capabilities().inject=False.  A provider
            # without stdin-injection support (e.g. a PTY-only backend) must
            # opt out here so callers get a clear error rather than silently
            # writing bytes to a stdin pipe that the provider may not even
            # expose.  Uses the best-effort resolver (#1796): this
            # assignment already spawned successfully, so `assign()`/
            # `_spawn()` already resolved this SAME spec once without
            # raising — a resolution failure here would only be a redundant
            # re-resolution going wrong, and must not crash message
            # injection while holding `self._lock`.
            spec = assignment.spec
            if spec.provider is not None:
                _inject_provider = self._resolve_provider_best_effort(spec)
                if _inject_provider is not None and not _inject_provider.capabilities().inject:
                    raise RuntimeError(
                        f"provider {spec.provider!r} does not support message injection "
                        f"(capabilities().inject=False)"
                    )
            proc = self._processes.get(assignment_id)
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise BrokenPipeError(
                f"worker for {assignment_id} has no open stdin (process exited?)"
            )
        try:
            proc.stdin.write(_user_message_line(text))
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise BrokenPipeError(str(e)) from e
        # Trace the injection in the log so users can correlate later.
        if assignment.log_path:
            try:
                with open(assignment.log_path, "a", encoding="utf-8") as fh:
                    fh.write(f"# inject: {text}\n")
            except OSError:
                pass

    def get(self, assignment_id: str) -> AgentAssignment | None:
        with self._lock:
            return self._assignments.get(assignment_id)

    def progress(self, assignment_id: str) -> dict | None:
        """Parse progress signals from the worker's log file."""
        from coord.progress import parse_progress

        a = self.get(assignment_id)
        if a is None or a.log_path is None:
            return None
        return parse_progress(a.log_path).to_dict()

    def wait_for(self, assignment_id: str, timeout: float = 10.0) -> AgentAssignment:
        """Block until an assignment leaves RUNNING *and* its teardown is done.

        Test helper.

        #1424: `_reap` flips `assignment.status` out of RUNNING/PENDING well
        before it finishes — worktree cleanup, the WIP-rescue commit for
        uncommitted work, and its push all happen afterward, in the same
        background thread. A caller that returns as soon as `status` looks
        terminal can observe the assignment mid-teardown: exactly the flake
        behind `test_end_to_end_worker_exits_with_uncommitted_work`, whose
        assertion on the *remote* branch raced the rescue commit's push. So
        this also waits for `_reap_complete[assignment_id]` (set in
        `_reap_guarded`'s `finally`) when one was registered — i.e. when a
        reap thread was actually spawned for this assignment. Some failure
        paths (e.g. `_pull_then_spawn` failing before `_spawn` ever runs)
        mark an assignment FAILED without ever starting a reap thread; for
        those there is nothing to wait for, so a missing event is treated as
        "already done" rather than blocking until the timeout.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                a = self._assignments.get(assignment_id)
                event = self._reap_complete.get(assignment_id)
            if a is None:
                raise KeyError(assignment_id)
            if a.status != RUNNING and a.status != PENDING:
                if event is None or event.is_set():
                    return a
            time.sleep(0.05)
        raise TimeoutError(f"assignment {assignment_id} still {a.status} after {timeout}s")

    # ── Internals ──────────────────────────────────────────────────────────

    def _setup_worktree(self, assignment: AgentAssignment, repo_path: Path) -> Path:
        """Create a git worktree for this assignment. Returns the worktree path."""
        worktree_base = self.state_dir / "worktrees"
        worktree_path = worktree_base / assignment.id

        # Clean up stale worktree if it exists.  #1693: via the single
        # chokepoint, sandboxed to `<state_dir>/worktrees`.
        if worktree_path.exists():
            _safe_remove_worktree(
                repo_path,
                worktree_path,
                log_path=assignment.log_path,
                sandbox_root=worktree_base,
                prune=False,
            )

        worktree_path.parent.mkdir(parents=True, exist_ok=True)

        # Prune administrative entries for worktrees whose directories were
        # removed out-of-band (e.g. a crash before clean_worktrees ran) so a
        # stale entry can't block `worktree add` below (#389 hygiene).
        try:
            _git(repo_path, "worktree", "prune")
        except _GitError:
            pass

        # Determine if `origin` is configured.  In production it always is;
        # only test fixtures + local-only repos lack a remote.  When origin
        # is present we MUST branch from a concrete `origin/<default>` SHA
        # to prevent unpushed local commits on `<default>` from riding into
        # the worker's branch (issue #255).
        try:
            _git(repo_path, "remote", "get-url", "origin")
            has_origin = True
        except _GitError:
            has_origin = False

        # Fetch latest only when we have a remote — keeps the offline /
        # test path silent.
        if has_origin:
            try:
                # --prune (#412): drop stale refs/remotes/origin/<branch> for
                # branches deleted on origin. Without it, a deleted branch's
                # remote-tracking ref lingers at its old SHA and the
                # origin_has_branch check below branches a "fresh" worker off
                # that dead ref — silently reimplementing on stale code.
                _git(repo_path, "fetch", "origin", "--prune")
            except _GitError:
                pass  # transient — origin_has_branch is cross-checked via ls-remote

        default_branch = assignment.spec.branch or "main"
        if has_origin:
            # #255: resolve to a concrete SHA from origin so unpushed local
            # commits on `<default>` can't sneak into the worker's branch.
            # If fetch failed AND origin/<default> isn't already known
            # locally, this raises — surfacing a real "couldn't reach
            # origin" condition rather than papering over it.
            try:
                start_point = _git(
                    repo_path, "rev-parse", f"origin/{default_branch}",
                ).strip()
            except _GitError as exc:
                raise _GitError(
                    f"_setup_worktree: cannot resolve origin/{default_branch} "
                    f"in {repo_path}. The remote is configured but the ref "
                    f"is missing — check network connectivity and that the "
                    f"repo's default_branch in coordinator.yml matches the "
                    f"actual branch on origin. ({exc})"
                ) from exc
        else:
            # No remote — fall back to the local branch (test fixtures, etc.)
            start_point = default_branch

        # #255: warn (in the assignment log) if local `<default>` has commits
        # that aren't on origin.  Those commits are NOT in the worker's
        # branch — that's the whole point of #255 — but the user should know
        # they have unpushed WIP sitting on this machine so they don't lose it.
        if has_origin and assignment.log_path:
            try:
                ahead = _git(
                    repo_path, "rev-list", "--count",
                    f"origin/{default_branch}..{default_branch}",
                ).strip()
                if ahead and ahead != "0":
                    msg = (
                        f"# warning: {default_branch} on this machine has {ahead} "
                        f"commit(s) ahead of origin/{default_branch}.  Those "
                        f"commits are NOT in the worker's branch (#255).  "
                        f"Push them when convenient so they aren't lost.\n"
                    )
                    try:
                        with open(assignment.log_path, "a", encoding="utf-8") as fh:
                            fh.write(msg)
                    except OSError:
                        pass
            except _GitError:
                # Local `<default>` may not exist (fresh clone) — silent.
                pass

        # Branch name for this assignment.  When `target_branch` is set
        # (auto-loop fix dispatch path), use it verbatim — the caller
        # knows the exact branch they want the worker to check out, and
        # we must NOT derive a new name from the (possibly `[fix-N]`-
        # prefixed) issue title or the fix would land on an orphan
        # branch instead of the original PR's branch.
        if assignment.spec.target_branch:
            branch_name = assignment.spec.target_branch
        else:
            branch_name = (
                f"issue-{assignment.spec.issue_number}-"
                f"{_slugify(assignment.spec.issue_title)}"
            )

        # Decide the base for the worker's branch.  Trusted sources, in order
        # (#389 — a leftover LOCAL branch from a prior failed assignment on
        # this machine must never be reused: branching a new worker off it
        # silently reverts merged work, as happened to #357/#319 when
        # precision was parked on a stale `issue-194` branch):
        #   1. origin/<branch> — a real remote branch (retry/continuation).
        #      Check it out and hard-reset to the remote tip so a divergent
        #      local copy of the branch can't ride in.
        #   2. local <branch>, but ONLY when this repo has no remote (test
        #      fixtures / local-only repos) — nothing more authoritative exists.
        #   3. otherwise branch fresh from `start_point` (origin/<default>),
        #      deleting any untrusted local leftover with the same name first.
        origin_has_branch = False
        local_has_branch = False
        # #3869: the SHA `origin/<branch_name>` resolved to, captured here
        # (before any rebase the worker performs) so a `_HISTORY_REWRITE_
        # TYPES` leg's `_reap`-time safety-net push can lease against it —
        # see `AgentAssignment.history_rewrite_lease_sha`.
        origin_branch_sha: str | None = None
        if not assignment.spec.fresh_branch:
            if has_origin:
                try:
                    origin_branch_sha = _git(
                        repo_path, "rev-parse", "--verify",
                        f"refs/remotes/origin/{branch_name}",
                    ).strip()
                    origin_has_branch = True
                except _GitError:
                    pass
                # #412 guard: a local refs/remotes/origin/<branch> can be stale
                # (deleted on origin but not pruned). Confirm against the actual
                # remote so a "fresh" worker can't branch off a dead ref's SHA.
                if origin_has_branch:
                    try:
                        remote_heads = _git(
                            repo_path, "ls-remote", "--heads",
                            "origin", branch_name,
                        )
                        if not remote_heads.strip():
                            origin_has_branch = False
                            origin_branch_sha = None
                    except _GitError:
                        pass  # network hiccup — trust the (pruned) local ref
            try:
                _git(
                    repo_path, "rev-parse", "--verify",
                    f"refs/heads/{branch_name}",
                )
                local_has_branch = True
            except _GitError:
                pass

        # #3869: record the pre-rebase lease base for history-rewrite legs.
        # `""` (not `None`) when the branch has no `origin` copy yet — the
        # lease then asserts the remote ref must still be absent at push
        # time. Left `None` (the dataclass default) for every other leg
        # type, and for a history-rewrite leg whose repo has no `origin` at
        # all (test fixtures / local-only deployments) — `_reap` reads
        # `None` as "fall back to the plain, unconditional push".
        if assignment.spec.type in _HISTORY_REWRITE_TYPES and has_origin:
            assignment.history_rewrite_lease_sha = origin_branch_sha or ""

        # `target_branch` means the caller wants THIS branch checked out,
        # not a fresh one derived from the issue title — so when it's set
        # and this repo has a remote, a missing `origin/<branch_name>` is a
        # hard error, never a reason to fall back to branching fresh off
        # `origin/<default>`. That fallback would silently run the worker
        # against the wrong code (e.g. a smoke leg grading the base branch
        # instead of the PR under test) with no record that it happened.
        if (
            assignment.spec.target_branch
            and has_origin
            and not assignment.spec.fresh_branch
            and not origin_has_branch
        ):
            raise _GitError(
                f"_setup_worktree: target_branch {branch_name!r} was "
                f"requested but origin/{branch_name} could not be resolved "
                f"in {repo_path} (the fetch above may have failed, or the "
                f"branch does not exist on origin). Refusing to fall back "
                f"to a fresh branch off origin/{default_branch}."
            )

        # #460 (Part 1): proactively evict any other worktree that has
        # branch_name checked out before the add.  This handles serial
        # fix/retry/PR-worker dispatches on the same branch where the prior
        # assignment's worktree was not yet cleaned up (e.g. crash before
        # _cleanup_worktree ran, or clean_worktrees held back by the 300 s
        # recent-skip).  The call is a no-op when no conflicting worktree exists.
        # #3670: pass a snapshot of `self._assignments` so the eviction can
        # refuse to remove a worktree whose assignment is still RUNNING/
        # PENDING — see `_worktree_assignment_is_live`'s docstring for the
        # incident this closes. `process_alive=self._process_is_alive`
        # (#4536) double-checks a stale RUNNING snapshot entry against OS
        # ground truth before trusting it.
        with self._lock:
            _live_assignments = dict(self._assignments)
        _free_branch_in_worktrees(
            repo_path, branch_name, str(worktree_path),
            log_path=assignment.log_path,
            assignments=_live_assignments,
            process_alive=self._process_is_alive,
        )

        if origin_has_branch:
            # Continuation/retry — force the worktree's branch to the remote
            # tip (#389), discarding any divergent local copy of the branch.
            # #460 (Part 2): _git_worktree_add retries once on collision.
            _git_worktree_add(
                repo_path,
                ["-B", branch_name, str(worktree_path), f"origin/{branch_name}"],
                log_path=assignment.log_path,
                default_branch=default_branch,
                assignments=_live_assignments,
                assignment_id=assignment.id,
                process_alive=self._process_is_alive,
            )
        elif local_has_branch and not has_origin:
            # Local-only repo (no remote) — reuse the local branch as before.
            _git_worktree_add(
                repo_path,
                [str(worktree_path), branch_name],
                log_path=assignment.log_path,
                default_branch=default_branch,
                assignments=_live_assignments,
                assignment_id=assignment.id,
                process_alive=self._process_is_alive,
            )
        else:
            # Fresh branch, OR an untrusted local-only leftover in a repo that
            # has a remote (#389).  Delete any colliding local branch so `-b`
            # won't fail and so the worker starts from origin/<default>.
            if local_has_branch and assignment.log_path:
                try:
                    with open(assignment.log_path, "a", encoding="utf-8") as fh:
                        fh.write(
                            f"# warning: discarding leftover local branch "
                            f"{branch_name!r} (not on origin) and branching "
                            f"fresh from {start_point[:12]} (#389)\n"
                        )
                except OSError:
                    pass
            try:
                _git(repo_path, "branch", "-D", branch_name)
            except _GitError:
                pass
            _git_worktree_add(
                repo_path,
                ["-b", branch_name, str(worktree_path), start_point],
                log_path=assignment.log_path,
                default_branch=default_branch,
                assignments=_live_assignments,
                assignment_id=assignment.id,
                process_alive=self._process_is_alive,
            )

        # #1468: default this worktree's `pull.rebase` to true — see
        # `_set_worktree_pull_rebase` for why and how it's scoped so
        # `repo_path` (the operator's own checkout) is never touched.
        _set_worktree_pull_rebase(repo_path, worktree_path)

        return worktree_path

    def _log_line(self, assignment: AgentAssignment, text: str) -> None:
        """Append one line to the assignment log. Never raises (#1394)."""
        try:
            with open(assignment.log_path, "a", encoding="utf-8") as fh:
                fh.write(text if text.endswith("\n") else text + "\n")
        except (OSError, AttributeError, TypeError):
            pass

    def _record_dirty_worktree(
        self, assignment: AgentAssignment, reason: str
    ) -> None:
        """Persist *reason* on the assignment so the board can surface it.

        #1394: a dirty worktree at teardown means the worker wrote something it
        never committed.  That is a materially different outcome from "the
        worker wrote nothing", and until now the two were indistinguishable —
        both landed as a bare ADVISORY reading "0 commits pushed" while the
        code was silently deleted.  Recording the reason (and rewriting
        ``zero_commit_reason`` when the reap already flagged ADVISORY, since
        that is the string `coord status`, the dashboard and the GitHub
        advisory comment all render) is what makes the loss visible.

        #2234 fix-1: mirrors the same rewrite for a REFUSED_POLICY reap —
        ``policy_refusal_reason`` (not ``zero_commit_reason``) is the string
        the refused_policy GitHub comment and `coord status` render for that
        status, so a dirty worktree left behind by an otherwise-correct
        policy refusal needs the same visibility, on the field that surface
        actually reads. #3164 mirrors it a second time for REFUSED_PREMISE /
        ``premise_refusal_reason``. #3931 mirrors it a third time for
        NEEDS_DECOMPOSITION / ``needs_decomposition_reason``.
        """
        with self._lock:
            live = self._assignments.get(assignment.id, assignment)
            live.dirty_worktree_reason = reason
            if live.status == ADVISORY:
                live.zero_commit_reason = reason
            elif live.status == REFUSED_POLICY:
                live.policy_refusal_reason = reason
            elif live.status == REFUSED_PREMISE:
                live.premise_refusal_reason = reason
            elif live.status == NEEDS_DECOMPOSITION:
                live.needs_decomposition_reason = reason
            # Keep the caller's object in sync when it isn't the live one, so
            # a caller holding a detached copy still sees the outcome.
            assignment.dirty_worktree_reason = reason
            if assignment.status == ADVISORY:
                assignment.zero_commit_reason = reason
            elif assignment.status == REFUSED_POLICY:
                assignment.policy_refusal_reason = reason
            elif assignment.status == REFUSED_PREMISE:
                assignment.premise_refusal_reason = reason
            elif assignment.status == NEEDS_DECOMPOSITION:
                assignment.needs_decomposition_reason = reason
        self._persist()

    def _rescue_uncommitted_work(
        self,
        assignment: AgentAssignment,
        wt_path: Path,
        *,
        push_mode: str = "branch",
    ) -> bool:
        """Preserve uncommitted work in *wt_path*. Returns "safe to remove".

        *push_mode* controls what happens to the remote AFTER the WIP commit
        is made locally (#1567):

        * ``"branch"`` — push straight to the worker's own branch (``origin
          HEAD``), same as before #1567. Used by the natural-completion /
          crash reap path, where nobody has decided the work is unwanted —
          rescuing it onto the branch it was headed for is the right default.
        * ``"none"`` — commit locally only, never touch the remote. This is
          the ``coord stop`` default: an operator reaching for ``stop`` has
          usually decided the in-progress work is NOT wanted, so publishing
          it — worse, replacing the remote branch tip with it — is the wrong
          thing to do by default. The commit still lands on the local branch
          ref (shared with the parent repo's git dir), so it survives the
          worktree being removed and is recoverable with plain git commands.
        * ``"rescue"`` — commit locally, then push to a dedicated
          ``rescue/<assignment.id>`` ref instead of the worker's branch.
          Used by ``coord stop --rescue``. Never force-pushes — a rescue ref
          is disposable but still shouldn't silently clobber a same-named ref
          from a previous rescue attempt.

        #1394.  ``_cleanup_worktree`` used to force-remove and ``rmtree`` the
        worktree with no dirty check at all, so a worker that ended its turn
        mid-edit — backgrounded its test suite and waited for a notification
        that a one-shot ``claude -p`` session can never receive, crashed,
        timed out, or was reaped — had its only copy of the work deleted.  The
        ``--orphan-worktrees`` sweep has guarded against exactly this since
        #618 ("Dirty worktrees are reported but never auto-deleted"); the
        synchronous per-assignment path simply never got the same guard.

        Returns ``True`` when the caller may proceed with removal, i.e. either
        the worktree is clean or the work now lives in a commit on the
        assignment branch.  Branch refs are shared with the parent repo, so
        once the commit exists it survives the worktree being removed — even
        if the subsequent push fails.

        Returns ``False`` to mean "do not delete": the worktree is the only
        copy of the work and must be kept for a human to recover.
        """
        dirt = _worktree_dirt(wt_path)
        if dirt is None:
            # Could not ask git.  Refuse to delete — guessing "clean" here is
            # precisely the bug.  A leaked worktree is recoverable; the work
            # is not.
            reason = (
                f"could not determine whether worktree {wt_path} has "
                "uncommitted changes; kept it rather than risk deleting work"
            )
            self._log_line(assignment, f"# cleanup: {reason} (#1394)")
            self._record_dirty_worktree(assignment, reason)
            return False

        tracked, untracked = dirt
        if tracked == 0 and untracked == 0:
            return True  # clean — unchanged behaviour

        if assignment.spec.type not in _WIP_RESCUE_TYPES:
            # Read-only or mid-rebase worker.  Untracked-only dirt is build or
            # test scratch (`.pytest_cache`, stray logs) and deleting it is
            # correct — keeping the worktree for every smoke run would leak
            # one per assignment.  Tracked modifications, though, mean real
            # edits to real files, so keep the worktree.
            if tracked == 0:
                return True
            reason = (
                f"{assignment.spec.type!r} worker left {tracked} uncommitted "
                f"change(s) to tracked files; worktree {wt_path} kept (not "
                "auto-committed — a WIP commit from this assignment type "
                "would pollute the branch)"
            )
            self._log_line(assignment, f"# cleanup: {reason} (#1394)")
            self._record_dirty_worktree(assignment, reason)
            return False

        total = tracked + untracked
        if total > _WIP_RESCUE_MAX_FILES:
            reason = (
                f"worker left {total} uncommitted file(s) — too many to commit "
                "safely (looks like un-gitignored build output); worktree "
                f"{wt_path} kept so nothing is lost"
            )
            self._log_line(assignment, f"# cleanup: {reason} (#1394)")
            self._record_dirty_worktree(assignment, reason)
            return False

        branch = assignment.branch or assignment.spec.target_branch or "HEAD"
        subject = (
            f"{_WIP_COMMIT_PREFIX} #{assignment.spec.issue_number}: "
            f"uncommitted worker changes preserved by the coordinator"
        )
        body = (
            "The worker finished (or died) with uncommitted changes in its "
            "worktree.\nThe coordinator committed them verbatim so they "
            "would not be destroyed by\nworktree teardown. This commit was "
            "NOT authored by the worker and has not\nbeen built, tested or "
            "reviewed — treat it as a recovery snapshot.\n\n"
            f"assignment: {assignment.id}\nSee #1394."
        )
        self._log_line(
            assignment,
            f"# cleanup: worktree dirty ({tracked} tracked, {untracked} "
            f"untracked) — rescuing as a WIP commit on {branch} (#1394)",
        )

        try:
            _git(wt_path, "add", "-A", timeout=60.0)
        except (_GitError, subprocess.TimeoutExpired, OSError) as e:
            # #1424: OSError (typically FileNotFoundError on *cwd*) fires when
            # the worktree directory vanishes between the `_worktree_dirt`
            # check above and this call — e.g. a concurrent `_cleanup_worktree`
            # for the same assignment (cancel() + the reap thread can both
            # reach here). `subprocess.run(cwd=wt_path)` raises OSError, not
            # `_GitError`, so it has to be caught here explicitly or it
            # escapes as an unhandled exception on a background thread and
            # the work is lost with no advisory at all.
            reason = (
                f"{total} uncommitted file(s) could not be staged ({e}); "
                f"worktree {wt_path} kept — recover the work manually"
            )
            self._log_line(assignment, f"# cleanup: {reason} (#1394) (#1424)")
            self._record_dirty_worktree(assignment, reason)
            return False

        commit_args = ["commit", "--no-verify", "-m", subject, "-m", body]
        committed = False
        try:
            _git(wt_path, *commit_args, timeout=60.0)
            committed = True
        except (_GitError, subprocess.TimeoutExpired, OSError):
            # Most likely no committer identity configured on this agent.
            # Retry with a fallback identity rather than lose the work; `-c`
            # overrides only this invocation and never touches repo config.
            # #1424: also reached if the worktree vanished mid-add/commit
            # (OSError) — the retry below will hit the same OSError and fall
            # through to the handler that records the dirty-worktree reason.
            try:
                _git(
                    wt_path,
                    "-c", "user.name=coord",
                    "-c", "user.email=coord@localhost",
                    *commit_args,
                    timeout=60.0,
                )
                committed = True
            except (_GitError, subprocess.TimeoutExpired, OSError) as e2:
                reason = (
                    f"{total} uncommitted file(s) could not be committed "
                    f"({e2}); worktree {wt_path} kept — recover the work "
                    "manually"
                )
                self._log_line(assignment, f"# cleanup: {reason} (#1394) (#1424)")
                self._record_dirty_worktree(assignment, reason)
                return False

        if not committed:  # pragma: no cover - defensive
            return False

        # The commit now lives on the branch ref in the shared object store,
        # so the worktree is expendable from here on regardless of what
        # happens next — removal is safe even if push_mode is "none" or the
        # push below fails.
        if push_mode == "none":
            # #1567: `coord stop`'s default. Do NOT touch the remote — the
            # operator stopping the assignment has typically decided this
            # work is unwanted, and pushing it would publish (and, if the
            # remote tip has since moved, replace) exactly what they meant to
            # stop. The commit is still safe: it's on the local branch ref,
            # which survives worktree removal and is recoverable with plain
            # git commands even after the worktree is gone.
            where = (
                f"committed to local branch {branch} only — NOT pushed "
                f"(coord stop default, #1567); the remote branch is "
                "unchanged. Recover with `git log " + branch + "` in the "
                "repo, or re-run with `--rescue` to publish it"
            )
            self._log_line(assignment, f"# cleanup: {where} (#1394) (#1567)")
            reason = (
                f"worker left {total} uncommitted file(s) ({tracked} "
                f"tracked, {untracked} new); {where} as a "
                f"{_WIP_COMMIT_PREFIX} commit. The work is UNVERIFIED — "
                "review it before testing or merging."
            )
            self._record_dirty_worktree(assignment, reason)
            return True

        if push_mode == "rescue":
            rescue_ref = f"rescue/{assignment.id}"
            push_spec = f"HEAD:refs/heads/{rescue_ref}"
            push_target_desc = f"{rescue_ref} (worker branch {branch} left untouched)"
        else:
            push_spec = "HEAD"
            push_target_desc = branch

        # Push is best-effort: its failure downgrades the message, not the
        # safety of the work. Never force — a rejected push just means the
        # rescue stays local-only rather than clobbering whatever is already
        # on the remote ref (#1567).
        pushed = False
        try:
            if push_mode == "rescue":
                _git(wt_path, "push", "origin", push_spec, timeout=60.0)
            else:
                _git(wt_path, "push", "-u", "origin", push_spec, timeout=60.0)
            pushed = True
        except (_GitError, subprocess.TimeoutExpired, OSError) as e:
            self._log_line(
                assignment, f"# cleanup: WIP rescue push failed ({e}) (#1394)"
            )

        where = (
            f"committed to {branch} and pushed to {push_target_desc}"
            if pushed
            else f"committed to local branch {branch} (push to "
            f"{push_target_desc} failed — the commit exists only on this "
            "agent)"
        )
        reason = (
            f"worker left {total} uncommitted file(s) ({tracked} tracked, "
            f"{untracked} new); {where} as a {_WIP_COMMIT_PREFIX} commit. "
            "The work is UNVERIFIED — review it before testing or merging."
        )
        self._log_line(assignment, f"# cleanup: {reason} (#1394)")
        self._record_dirty_worktree(assignment, reason)
        return True

    def _cleanup_lock_for(self, assignment_id: str) -> threading.Lock:
        """Return the (lazily-created) teardown lock for *assignment_id*.

        #1424: see the `_cleanup_locks` comment in `__init__` for why this
        exists — it serializes `cancel()` and `_reap()` when both race to
        clean up the same assignment's worktree.
        """
        with self._lock:
            lock = self._cleanup_locks.get(assignment_id)
            if lock is None:
                lock = threading.Lock()
                self._cleanup_locks[assignment_id] = lock
            return lock

    def _reap_complete_event(self, assignment_id: str) -> threading.Event:
        """Return the (lazily-created) reap-completion event for *assignment_id*.

        #1424: see the `_reap_complete` comment in `__init__`.
        """
        with self._lock:
            event = self._reap_complete.get(assignment_id)
            if event is None:
                event = threading.Event()
                self._reap_complete[assignment_id] = event
            return event

    def _cleanup_worktree(
        self, assignment: AgentAssignment, *, push_mode: str = "branch"
    ) -> None:
        """Remove the worktree for a finished assignment. Best-effort.

        #460 (Part 3 — synchronous teardown): always ensures git's worktree
        admin entries are pruned, even when the physical directory was already
        removed out-of-band.  Without the prune step a stale admin entry would
        keep the branch "checked out" from git's perspective, causing the next
        ``_setup_worktree`` to fail with a collision error until a ``prune``
        ran separately.

        #1394: never destroys uncommitted work.  A dirty worktree is either
        rescued into a WIP commit on the assignment branch (work-authoring
        assignment types) or kept on disk, and the outcome is recorded on the
        assignment — see :meth:`_rescue_uncommitted_work`.

        #1424: the whole body runs under a per-assignment lock (see
        `_cleanup_lock_for`) because `cancel()` and the `_reap` thread can
        both call this for the same assignment — without serialization the
        `wt_path.exists()` check here is a TOCTOU against the other thread's
        `git worktree remove`/`rmtree`.

        #1567: *push_mode* is forwarded to :meth:`_rescue_uncommitted_work`
        verbatim — see there for the "branch" / "none" / "rescue" meanings.
        Callers other than `cancel()` (the natural-completion `_reap` path,
        and the worktree-not-writable dispatch failure) keep the original
        "branch" default; only an explicit `coord stop` changes it.
        """
        if not assignment.worktree_path:
            return
        with self._cleanup_lock_for(assignment.id):
            self._cleanup_worktree_locked(assignment, push_mode=push_mode)

    def _cleanup_worktree_locked(
        self, assignment: AgentAssignment, *, push_mode: str = "branch"
    ) -> None:
        """Body of `_cleanup_worktree`, run under the assignment's lock."""
        # #4484: whatever happens below, this is the moment a leg on this
        # machine has finished — the one point worth retrying a cargo-cache
        # GC that a live build previously blocked, instead of waiting for
        # the next hourly `clean_worktrees` pass. `finally` so every exit
        # path below (rescued-dirty-worktree early return included) gets
        # the same nudge.
        try:
            self._cleanup_worktree_locked_body(assignment, push_mode=push_mode)
        finally:
            self._maybe_retry_cargo_gc()

    def _cleanup_worktree_locked_body(
        self, assignment: AgentAssignment, *, push_mode: str = "branch"
    ) -> None:
        """The actual teardown work for :meth:`_cleanup_worktree_locked`."""
        wt_path = Path(assignment.worktree_path)
        repo_path = Path(assignment.spec.repo_path).expanduser()

        # #1694 (Part A): read the worktree's branch BEFORE it is removed.  A
        # stage that escaped its worktree and checked this branch out in the
        # base checkout is what leaves `~/src/<repo>` parked, and after the
        # removal there is no way left to tell which branch was ours.
        owned_branches = self._assignment_branches(assignment, wt_path)

        # #1394: check for uncommitted work BEFORE any destructive step.  The
        # removal below can still fall through to `shutil.rmtree` (inside
        # `_safe_remove_worktree`), which no amount of git-level care would
        # survive, so the gate has to be here — `_safe_remove_worktree`
        # deliberately does not duplicate it (#1693).
        if wt_path.exists() and not self._rescue_uncommitted_work(
            assignment, wt_path, push_mode=push_mode
        ):
            # Work preserved only inside this worktree — keep it.  Prune stale
            # admin entries for OTHER worktrees; this one stays registered on
            # purpose so `git worktree list` still shows where the work is.
            try:
                _git(repo_path, "worktree", "prune")
            except _GitError:
                pass
            self._restore_base_checkout(assignment, repo_path, owned_branches)
            return

        if wt_path.exists():
            # #1693: removal (including any rmtree fallback) goes through the
            # single chokepoint, sandboxed to `<state_dir>/worktrees`.  A
            # refusal is logged there and simply leaves the tree on disk.
            _safe_remove_worktree(
                repo_path,
                wt_path,
                log_path=assignment.log_path,
                sandbox_root=self.state_dir / "worktrees",
            )
        else:
            # Directory already gone (crash / rmtree before prune) — prune
            # the stale git admin entry so the branch is freed immediately.
            try:
                _git(repo_path, "worktree", "prune")
            except _GitError:
                pass

        self._restore_base_checkout(assignment, repo_path, owned_branches)

    @staticmethod
    def _assignment_branches(
        assignment: AgentAssignment, wt_path: Path
    ) -> set[str]:
        """Every branch name this assignment can legitimately claim (#1694).

        Used to scope the base-checkout restore below: the agent puts the base
        back only when it is parked on a branch that belongs to the assignment
        it just finished.  An operator's own checkout, parked on the
        operator's own branch, must be left exactly where they left it —
        switching it out from under them would be a different bug, not a fix.

        Sources, most to least authoritative: the worktree's live HEAD (read
        before teardown removes it), the branch the reap captured, and the
        explicit ``target_branch`` from the dispatch.
        """
        candidates = {
            _current_branch(wt_path),
            assignment.branch,
            assignment.spec.target_branch,
        }
        return {b for b in candidates if b and b != "HEAD"}

    def _restore_base_checkout(
        self,
        assignment: AgentAssignment,
        repo_path: Path,
        owned_branches: set[str],
    ) -> None:
        """Put the base checkout back on its default branch (#1694, Part A).

        The base checkout's steady state is the repo's default branch.  When a
        stage operates in ``~/src/<repo>`` directly rather than in its
        worktree — the #1642 family, and every briefing that says
        ``git checkout <branch>`` without saying where — the base is left
        parked on the work branch.  From then on ``git worktree add`` for that
        branch collides on this machine forever (#1693 refuses; #1659's
        docstring calls the state "routine", and a ``coord fix`` retry against
        the same branch makes it "near-certain").

        So: whatever checked a branch out in the base puts it back.  Scoped to
        branches this assignment owns, gated on the base being genuinely clean
        (:func:`_base_checkout_move_blockers`), and always logged.  A refusal
        is a no-op — never a deletion, never a discarded change.
        """
        if not owned_branches:
            return
        parked_on = _current_branch(repo_path)
        if parked_on is None or parked_on not in owned_branches:
            return  # detached, on the default branch, or somebody else's work
        default_branch = assignment.spec.branch or "main"
        moved_to = _restore_base_checkout_branch(
            repo_path,
            parked_on,
            default_branch,
            log_path=assignment.log_path,
            context="base-restore",
        )
        if moved_to is not None:
            self._log_line(
                assignment,
                f"# base-restore: base checkout {str(repo_path)!r} was left "
                f"parked on this assignment's branch {parked_on!r}; moved it "
                f"to {moved_to} (#1694). Nothing was deleted — the branch and "
                f"its commits are untouched.",
            )

    def _pull_lock_for(self, dep_path: str) -> threading.Lock:
        """The lock serializing `_pull_dependency` calls against *dep_path*
        — created lazily, one per distinct resolved dependency path, so two
        legs on this agent pulling the SAME checkout at once never race
        through git's own `.git/index.lock`."""
        with self._lock:
            lock = self._pull_locks.get(dep_path)
            if lock is None:
                lock = threading.Lock()
                self._pull_locks[dep_path] = lock
            return lock

    def _pull_dependency(self, dep_path: Path, log_fh: Any) -> str:
        """Run ``git -C dep_path pull --ff-only``, serialized against any
        other pull into the SAME *dep_path* on this agent, retrying with
        backoff on a transient-looking failure.

        A transient failure (`_is_transient_pull_error`) is retried per
        `_PULL_RETRY_DELAYS_S`; a non-transient one (a real `--ff-only`
        divergence, a bad ref) is raised immediately, unchanged, on the
        first attempt. If retries are exhausted and the last failure was an
        `index.lock`-shaped error, the lock file's path is named plainly in
        the raised `_GitError` — the lock itself is never touched; a human
        has to confirm it's safe to remove.
        """
        with self._pull_lock_for(str(dep_path)):
            attempt = 0
            while True:
                try:
                    return _git(dep_path, "pull", "--ff-only")
                except _GitError as exc:
                    message = str(exc)
                    retries_exhausted = attempt >= len(_PULL_RETRY_DELAYS_S)
                    if retries_exhausted or not _is_transient_pull_error(message):
                        if retries_exhausted:
                            lock_path = _git_lock_path_from_error(message)
                            if lock_path:
                                elapsed = sum(_PULL_RETRY_DELAYS_S[:attempt])
                                raise _GitError(
                                    f"{message} (lock file {lock_path!r} "
                                    f"still present after {attempt} retries "
                                    f"over ~{elapsed:.0f}s — not deleted; "
                                    "confirm no git process holds it before "
                                    "removing it by hand)"
                                ) from exc
                        raise
                    delay = _PULL_RETRY_DELAYS_S[attempt]
                    log_fh.write(
                        f"# pull attempt {attempt + 1} failed transiently "
                        f"({message}); retrying in {delay:.0f}s\n"
                    )
                    log_fh.flush()
                    time.sleep(delay)
                    attempt += 1

    def _pull_then_spawn(self, assignment: AgentAssignment, repo_path: Path) -> None:
        """Pull each dep before spawning the worker. Logs to the assignment log.

        On any failure: mark the assignment FAILED and skip spawn. The HTTP
        client polls status to discover this.

        #4567: opens in APPEND mode, not "w" — `assign()` already wrote the
        briefing record as line 1 of this file before this method's thread
        was even started; "w" here would truncate it away.
        """
        with open(assignment.log_path, "a", encoding="utf-8") as log_fh:
            log_fh.write(
                f"# pulling dependencies: {assignment.spec.pull_repos}\n"
            )
            for dep_name in assignment.spec.pull_repos:
                dep_path_str = self.repo_paths.get(dep_name)
                if not dep_path_str:
                    msg = f"no repo_path configured for dependency {dep_name!r}"
                    log_fh.write(f"# pull failed: {msg}\n")
                    # Flush before flipping status: callers synchronize on
                    # status == FAILED as the barrier for "the log is
                    # complete" (#1343), so the write must be durable first.
                    log_fh.flush()
                    self._fail(assignment, msg)
                    return
                dep_path = Path(dep_path_str).expanduser()
                log_fh.write(f"# git -C {dep_path} pull --ff-only\n")
                log_fh.flush()
                try:
                    output = self._pull_dependency(dep_path, log_fh)
                except _GitError as e:
                    log_fh.write(f"# pull failed for {dep_name}: {e}\n")
                    # Same ordering requirement as above: flush before the
                    # status flip so status == FAILED is a valid barrier.
                    log_fh.flush()
                    self._fail(assignment, f"pull failed for {dep_name}: {e}")
                    return
                log_fh.write(output + "\n")
            log_fh.write("# all pulls succeeded; starting worker\n")
        self._spawn(assignment, repo_path)

    def _fail(self, assignment: AgentAssignment, error: str) -> None:
        with self._lock:
            assignment.status = FAILED
            assignment.error = error
            assignment.finished_at = time.time()
        self._persist()

    def _run_plain_runner_smoke(self, assignment: AgentAssignment, repo_path: Path) -> None:
        """#3673: entry point for a plain-runner smoke leg — never spawns
        `claude -p` for the verdict itself (see :func:`execute_plain_runner_
        smoke`). Runs on a background thread for the same reason `_spawn_
        pty` does: this is reached synchronously from the async HTTP
        `/assign` handler, and the smoke command itself can block for
        minutes — doing that inline here would freeze the event loop.
        """
        with self._lock:
            assignment.status = RUNNING
            assignment.started_at = time.time()
        self._persist()
        thread = threading.Thread(
            target=self._run_plain_runner_smoke_blocking,
            args=(assignment, repo_path),
            daemon=True,
            name=f"agent-plain-runner-{assignment.id}",
        )
        with self._lock:
            self._threads[assignment.id] = thread
        thread.start()

    def _check_plain_runner_target_branch(
        self, assignment: AgentAssignment, worktree_path: Path,
    ) -> str | None:
        """Confirm *worktree_path*'s ``HEAD`` matches
        ``origin/<assignment.spec.target_branch>`` and log both SHAs
        (#3857). Returns an error string — never raises — on any mismatch
        or unresolvable ref; returns ``None`` (and has logged the match)
        when they agree. A repo with no ``origin`` remote (test fixtures,
        local-only repos) has nothing to cross-check and always returns
        ``None``, matching :meth:`_setup_worktree`'s own ``has_origin`` gate.
        """
        branch = assignment.spec.target_branch
        try:
            _git(worktree_path, "remote", "get-url", "origin")
        except _GitError:
            return None
        try:
            head_sha = _git(worktree_path, "rev-parse", "HEAD").strip()
        except _GitError as exc:
            return f"plain-runner smoke: could not resolve HEAD in {worktree_path}: {exc}"
        try:
            origin_sha = _git(worktree_path, "rev-parse", f"origin/{branch}").strip()
        except _GitError as exc:
            return (
                f"plain-runner smoke: could not resolve origin/{branch} in "
                f"{worktree_path} — refusing to grade an unverified branch: {exc}"
            )
        try:
            with open(assignment.log_path, "a", encoding="utf-8") as fh:
                fh.write(
                    f"# branch check (#3857): HEAD={head_sha} "
                    f"origin/{branch}={origin_sha}\n"
                )
        except OSError:
            pass
        if head_sha != origin_sha:
            return (
                f"plain-runner smoke: worktree HEAD {head_sha[:12]} does not "
                f"match origin/{branch} {origin_sha[:12]} — refusing to run "
                f"smoke_command against the wrong code"
            )
        return None

    def _run_plain_runner_smoke_blocking(
        self, assignment: AgentAssignment, repo_path: Path,
    ) -> None:
        """The actual (blocking) plain-runner execution — runs on the
        background thread started by :meth:`_run_plain_runner_smoke`.

        Writes the SAME ``SMOKE:`` marker vocabulary a `claude -p` smoke
        worker would print (:func:`plain_runner_smoke_marker_lines`) into
        the assignment's log, so `coord.notify._record_smoke_verdict` reads
        a plain-runner leg's log exactly like a worker-printed one — no
        downstream verdict-parsing change needed for this path to exist.
        """
        spec = assignment.spec

        # #3857: a plain-runner verdict must be an observation taken after
        # checkout, not an assumption that `_setup_worktree` resolved the
        # right branch. When this leg carries an explicit `target_branch`,
        # confirm (and log) that the worktree's HEAD actually matches
        # `origin/<target_branch>` before running `smoke_command` at all;
        # refuse to run — fail the leg, don't grade — on any mismatch or
        # unresolvable ref.
        if spec.target_branch:
            branch_error = self._check_plain_runner_target_branch(assignment, repo_path)
            if branch_error is not None:
                try:
                    with open(assignment.log_path, "a", encoding="utf-8") as fh:
                        fh.write(f"\nSMOKE: fail {branch_error}\n")
                except OSError:
                    _log.exception(
                        "plain-runner smoke %s: failed to write branch-check "
                        "failure to log %s", assignment.id, assignment.log_path,
                    )
                self._fail(assignment, branch_error)
                return

        timeout = (
            spec.smoke_timeout_s
            if spec.smoke_timeout_s and spec.smoke_timeout_s > 0
            else 600.0
        )
        smoke_env = {
            **os.environ,
            **cargo_cache.cargo_env(
                spec.repo_name, self.state_dir,
                leg_suffix=_fanout_leg_cargo_suffix(spec.issue_title),
            ),
        }
        try:
            verdict = execute_plain_runner_smoke(
                spec, str(repo_path), timeout=timeout, env=smoke_env,
                spawn_failure_summary=lambda s, v: self._spawn_plain_runner_failure_summary(
                    assignment, s, v,
                ),
            )
        except Exception as exc:  # noqa: BLE001 — must still reach a terminal state
            _log.exception(
                "plain-runner smoke %s: execute_plain_runner_smoke raised", assignment.id,
            )
            # Write the `SMOKE:` marker vocabulary so the log still has a
            # parseable line for `coord.progress.parse_smoke_verdict_from_log`
            # to find, even though this leg terminates FAILED rather than
            # DONE. This terminates via `self._fail()` below, which routes
            # through `coord.notify`'s `EVENT_FAILURE` branch to
            # `coord.reconcile.propagate_smoke_terminal_failure` — a path
            # that classifies on `failure_reason`/`exit_code`, not on this
            # marker, and already has its own bounded clear-and-retry-then-
            # park handling for an executor crash like this one. The marker
            # is for human log-readability only.
            try:
                with open(assignment.log_path, "a", encoding="utf-8") as fh:
                    fh.write(f"\nSMOKE: fail plain-runner smoke crashed: {exc}\n")
            except OSError:
                _log.exception(
                    "plain-runner smoke %s: failed to write crash marker to log %s",
                    assignment.id, assignment.log_path,
                )
            self._fail(assignment, f"plain-runner smoke crashed: {exc}")
            return

        # #4166: a graded product failure — not a baseline-red run (already
        # a statement about the base) and not a harness crash (no failure to
        # fingerprint) — goes in the per-base-SHA cache, and says so in this
        # log when a sibling branch off the same base already failed the same
        # way. Must run BEFORE the marker lines below: everything after the
        # `SMOKE:` marker is dropped from the stored leg output a fix
        # briefing is built from.
        if not verdict.passed and not verdict.baseline_red and not verdict.harness_crash:
            try:
                self._note_pre_existing_failure(
                    assignment, Path(repo_path), verdict.failure_evidence,
                )
            except Exception:  # noqa: BLE001 — advisory only, never grade on it
                _log.exception(
                    "plain-runner smoke %s: pre-existing-failure note failed",
                    assignment.id,
                )

        try:
            with open(assignment.log_path, "a", encoding="utf-8") as fh:
                fh.write(
                    f"# agent={self.machine_name} repo={spec.repo_name} "
                    f"issue=#{spec.issue_number} plain-runner (#3673), "
                    f"timeout={timeout:.0f}s\n"
                )
                fh.write(plain_runner_smoke_marker_lines(spec, verdict))
        except OSError:
            _log.exception(
                "plain-runner smoke %s: failed to write verdict to log %s",
                assignment.id, assignment.log_path,
            )

        with self._lock:
            assignment.status = DONE
            assignment.exit_code = verdict.exit_code
            assignment.finished_at = time.time()
            # #4092: persist on the smoke assignment row so a later reader
            # (the fix briefing, `coord log`'s summary, the sibling triage
            # pass) can read the extracted cause without re-opening the log.
            assignment.failure_evidence = (
                verdict.failure_evidence.to_dict() if verdict.failure_evidence is not None else None
            )
        self._persist()

    def _spawn_plain_runner_failure_summary(
        self, assignment: AgentAssignment, spec: AssignmentSpec, verdict: PlainRunnerVerdict,
    ) -> None:
        """#3673: the ONLY place a plain-runner leg spawns `claude -p` — a
        short, bounded one-shot session whose sole job is to read the
        failing command's output and write a human-readable summary, never
        to re-decide pass/fail (the exit code already settled that before
        this is ever called — see :func:`execute_plain_runner_smoke`).

        Best-effort and bounded: a summary that fails, times out, or crashes
        appends nothing beyond the raw log tail already written by
        :meth:`_run_plain_runner_smoke_blocking` — never escalates a
        summarisation problem into the Test-stage verdict itself, and never
        blocks the leg beyond its own short timeout.

        #3673 review round 1: routes through :func:`coord.brain.call_claude`
        — the SAME provider-routing seam (:meth:`_resolve_provider_best_effort`
        -> ``provider.oneshot_command()``) brain planning and the liveness
        auditor already use for an unattended one-shot prompt/response call
        — rather than a second, independent ``[DEFAULT_WORKER_BINARY, "-p",
        ...]`` invocation that bypasses both the injectable
        :attr:`worker_command` seam and the provider layer entirely. A
        fleet machine configured with a non-default worker binary or a
        different provider now gets a failure summary from the SAME
        backend its real Test-stage leg would have used, rather than
        silently producing none.
        """
        system_prompt = (
            "You summarise failing Test-stage smoke commands for a human "
            "reviewing a CI-style run. Read the command and its output and "
            "write a SHORT (2-4 sentence) plain-English summary of why it "
            "failed — no fix, no code changes, just the diagnosis a human "
            "would want up front."
        )
        prompt = (
            f"Command: {spec.smoke_command}\n"
            f"Exit code: {verdict.exit_code}\n\n"
            f"Output:\n{verdict.log_tail}"
        )
        try:
            provider_obj = self._resolve_provider_best_effort(spec)
            from coord.brain import call_claude  # noqa: PLC0415 — avoid a module-load-time cycle

            summary = call_claude(
                system_prompt, prompt, provider=provider_obj, timeout=120,  # type: ignore[arg-type]
            ).strip()
        except Exception:  # noqa: BLE001 — best-effort, must never break the leg
            # This `except` covers `_resolve_provider_best_effort` too, not
            # just `call_claude` — `build_provider_from_wire` can raise
            # something other than the `ValueError` that method already
            # degrades to `None` on. This function only ever runs AFTER
            # `execute_plain_runner_smoke` has already computed a genuine
            # failing `PlainRunnerVerdict` (see its own `if not verdict.passed
            # and not verdict.baseline_red and not verdict.harness_crash`
            # guard), so an exception here means
            # best-effort SUMMARISATION failed, not that the verdict itself is
            # unknown — it must never propagate out of this method and be
            # caught by the caller's own crash branch, which would mislabel a
            # genuine product failure as an executor crash instead of the
            # `failed` verdict it actually computed.
            _log.exception(
                "plain-runner smoke %s: failure-summary call failed",
                assignment.id,
            )
            return
        if not summary:
            return
        try:
            with open(assignment.log_path, "a", encoding="utf-8") as fh:
                fh.write(f"\n# plain-runner failure summary (#3673):\n{summary}\n")
        except OSError:
            _log.exception(
                "plain-runner smoke %s: failed to append failure summary to log",
                assignment.id,
            )

    # ── #4166: per-base-SHA pre-existing-failure cache ──────────────────

    def _resolve_base_sha(self, worktree: Path, base_branch: str) -> str:
        """The commit this worktree's branch was cut from, or ``""``.

        ``merge-base HEAD origin/<base_branch>`` first — that is the base
        the branch actually diverged at, which is what two branches must
        share for one's failure to say anything about the other's. Falls
        back to ``origin/<base_branch>``'s own tip (a worktree sitting
        directly on the base, no divergence to compute), then gives up:
        a repo with no ``origin`` remote has no base SHA worth keying on.
        """
        for args in (
            ("merge-base", "HEAD", f"origin/{base_branch}"),
            ("rev-parse", f"origin/{base_branch}"),
        ):
            try:
                sha = _git(worktree, *args).strip()
            except _GitError:
                continue
            if sha:
                return sha
        return ""

    def _note_pre_existing_failure(
        self,
        assignment: AgentAssignment,
        worktree: Path,
        evidence: FailureEvidence | None,
    ) -> None:
        """Record this graded failure in the per-base-SHA cache and, on a
        hit from a different branch at the same base, say so in the leg's
        own log (#4166).

        The note is written BEFORE the closing ``SMOKE:`` marker on purpose:
        `coord.progress.parse_smoke_verdict_from_log` keeps everything ahead
        of that marker as the verdict's ``context``, which
        `coord.notify._record_smoke_verdict` stores as the leg's test output
        — the text a fix briefing is built from. A note written after the
        marker would be invisible to every reader that matters.

        Never changes the verdict: by the time this runs the exit code has
        already decided pass/fail (see :func:`execute_plain_runner_smoke`).
        """
        from coord.base_failure_cache import note_line, record_failure  # noqa: PLC0415

        spec = assignment.spec
        signature = failure_signature(evidence) if evidence is not None else ""
        if not signature:
            return
        base_sha = self._resolve_base_sha(worktree, spec.branch or "main")
        if not base_sha:
            return
        branch = spec.target_branch or assignment.branch or ""
        prior = record_failure(
            spec.repo_name,
            base_sha,
            signature,
            branch=branch,
            state_dir=self.state_dir,
        )
        if prior is None:
            return
        line = note_line(prior)
        self._log_line(assignment, "\n" + line)
        with self._lock:
            assignment.pre_existing_failure_reason = line

    # ── #4166: post-session precheck ────────────────────────────────────

    def _run_post_session_precheck(self, assignment: AgentAssignment) -> None:
        """Run the repo's declared `precheck` now that the worker's session
        has exited, and hand any failure back to that same session via
        ``--resume`` — bounded by
        :attr:`precheck_max_resume_attempts` (#4166).

        A no-op unless the leg is one of :data:`PRECHECK_SPEC_TYPES`, its
        spec carries a non-empty ``precheck`` (only ever true when the repo
        declared one — see `coord.dispatch.dispatch`), it finished ``DONE``,
        and its worktree is still on disk. Records the outcome on the
        assignment and NEVER touches ``status``.

        Called from :meth:`_reap` before `_stash_artifacts`/
        `_cleanup_worktree`, which is the only window where the worker's
        session id is known AND its worktree still exists.
        """
        spec = assignment.spec
        if spec.type not in PRECHECK_SPEC_TYPES or not spec.precheck:
            return
        if assignment.status != DONE:
            # A failed/cancelled/advisory leg has nothing to check: either
            # no code landed, or the leg's own terminal reason is already
            # the thing a human needs to read.
            return
        worktree = Path(assignment.worktree_path) if assignment.worktree_path else None
        if worktree is None or not worktree.is_dir():
            self._set_precheck_result(
                assignment, "skipped", "worktree is gone — nothing to check", 0,
            )
            return

        attempts = 0
        while True:
            exit_code, output = self._run_precheck_command(assignment, worktree)
            if exit_code == 0:
                self._finish_precheck(assignment, worktree, "passed", None, attempts)
                return
            if attempts >= max(0, int(self.precheck_max_resume_attempts)):
                self._finish_precheck(assignment, worktree, "failed", output, attempts)
                return
            resumed = self._spawn_precheck_resume(assignment, worktree, output)
            if not resumed:
                self._finish_precheck(assignment, worktree, "failed", output, attempts)
                return
            attempts += 1

    def _finish_precheck(
        self,
        assignment: AgentAssignment,
        worktree: Path,
        status: str,
        reason: str | None,
        attempts: int,
    ) -> None:
        """Record the outcome and, when a remediation session ran, make sure
        whatever it committed actually reaches the branch (#4166).

        `_reap`'s own safety-net push runs BEFORE this whole precheck step,
        so a remediation turn that committed but did not push would
        otherwise leave its fix only in a worktree that is torn down a few
        lines later. The resumed session is told to push itself; this is the
        same belt-and-braces push `_reap` already performs for the primary
        session, and is a no-op ("Everything up-to-date") when the session
        did push — or when the repo has no ``origin`` at all, exactly like
        that one.
        """
        self._set_precheck_result(assignment, status, reason, attempts)
        if attempts <= 0:
            return
        try:
            _git(worktree, "push", "-u", "origin", "HEAD", timeout=60.0)
            self._log_line(
                assignment, "# precheck (#4166): pushed the remediation commits",
            )
        except (_GitError, subprocess.TimeoutExpired) as exc:
            self._log_line(
                assignment,
                f"# precheck (#4166): post-remediation push did not run ({exc})",
            )

    def _run_precheck_command(
        self, assignment: AgentAssignment, worktree: Path,
    ) -> tuple[int, str]:
        """Run ``spec.precheck`` in *worktree*; return (exit code, output).

        Reuses :func:`run_plain_runner_command` — the same bounded
        shell-exec the plain runner already uses for an operator-authored
        command from ``coordinator.yml`` — rather than a second
        implementation of "run a configured command and keep a bounded
        tail". Only its exit code and output are consulted here; the
        smoke-specific `baseline_red`/`harness_crash` mapping is not
        meaningful for a precheck and is ignored.
        """
        spec = assignment.spec
        env = {
            **os.environ,
            **cargo_cache.cargo_env(spec.repo_name, self.state_dir),
        }
        verdict = run_plain_runner_command(
            spec.precheck,
            str(worktree),
            timeout=POST_SESSION_PRECHECK_TIMEOUT_S,
            env=env,
        )
        output = _tail_text(verdict.log_tail, PRECHECK_LOG_TAIL_CHARS)
        self._log_line(
            assignment,
            f"# precheck (#4166): exit={verdict.exit_code}"
            + (f"\n{output}" if verdict.exit_code != 0 and output else ""),
        )
        return verdict.exit_code, output

    def _spawn_precheck_resume(
        self, assignment: AgentAssignment, worktree: Path, output: str,
    ) -> bool:
        """Re-enter the worker's own session with the precheck failure as
        the next user turn. Returns whether a session actually ran.

        ``False`` — with the reason logged — whenever resuming is not
        possible: no session id was captured from the log, or the leg's
        provider reports ``capabilities().resume=False``. The caller then
        reports the precheck failure as-is; it never retries blind.

        The spawn mirrors :meth:`_spawn`'s own argv/env construction (the
        injectable :attr:`worker_command` seam or the provider's
        ``build_command``, `_worker_subprocess_env`, the #2569 venv strip)
        so a resumed turn runs under exactly the same confinement as the
        turn that produced the code. It is deliberately BLOCKING and
        bounded by :data:`PRECHECK_RESUME_TIMEOUT_S`: this runs on the
        leg's own reap thread, and the next precheck run must observe the
        remediation, not race it.

        The resumed turn's own stream-json output appends to the leg's SAME
        log, so anything that parses that log (`coord log`, a later
        `parse_log`) counts its tokens and cost. The cost/usage fields
        `_reap` already computed for this assignment are not recomputed —
        they describe the primary session, which is what they are read as.
        """
        session_id = assignment.claude_session_id
        if not session_id:
            self._log_line(
                assignment,
                "# precheck (#4166): no claude session id captured — "
                "cannot resume, reporting the precheck failure as-is",
            )
            return False

        spec = assignment.spec
        provider_obj = self._resolve_provider_best_effort(spec)
        if provider_obj is not None:
            try:
                if not provider_obj.capabilities().resume:  # type: ignore[attr-defined]
                    self._log_line(
                        assignment,
                        f"# precheck (#4166): provider {spec.provider!r} reports "
                        "capabilities().resume=False — cannot resume, reporting "
                        "the precheck failure as-is",
                    )
                    return False
            except Exception:  # noqa: BLE001 — a misbehaving provider must not break the reap
                return False

        prompt = (
            "Your session has ended, but this repo's declared precheck (the "
            "fast compliance set you were told to run before your final "
            "push) FAILED against the branch you pushed:\n\n"
            f"    {spec.precheck}\n\n"
            f"{output}\n\n"
            "Fix exactly what it reports — nothing else, no new features, no "
            "refactors — then commit and `git push origin HEAD`. If the "
            "precheck's complaint is not something this branch can fix, say "
            "so in one line and stop."
        )
        resume_spec = replace(spec, briefing=prompt, resume_session_id=session_id)
        try:
            if provider_obj is not None:
                argv = provider_obj.build_command(  # type: ignore[attr-defined]
                    resume_spec, resolved_model=spec.model
                )
                initial_input = provider_obj.initial_input(resume_spec)  # type: ignore[attr-defined]
            else:
                argv = self.worker_command(resume_spec)
                initial_input = _user_message_line(prompt)
        except Exception:  # noqa: BLE001 — argv construction must not break the reap
            _log.exception(
                "precheck resume %s: could not build the resume command", assignment.id,
            )
            return False

        env = _worker_subprocess_env(cwd=worktree, assignment_id=assignment.id)
        env.update(cargo_cache.cargo_env(spec.repo_name, self.state_dir, env))
        if provider_obj is not None:
            env.update(provider_obj.env())  # type: ignore[attr-defined]
        _strip_venv_bins_from_path(env, _pinned_venv_bin_dirs(env))

        self._log_line(
            assignment,
            f"# precheck (#4166): resuming session {session_id} to fix it "
            f"(bounded to {PRECHECK_RESUME_TIMEOUT_S:.0f}s)",
        )
        try:
            with open(assignment.log_path, "a", encoding="utf-8") as log_fh:
                proc = subprocess.Popen(
                    _maybe_bash_wrap(argv, self.bash_wrap_spawn),
                    cwd=str(worktree),
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.PIPE,
                    start_new_session=True,
                    env=env,
                )
        except (OSError, AttributeError, TypeError) as exc:
            self._log_line(assignment, f"# precheck (#4166): resume spawn failed: {exc}")
            return False

        try:
            assert proc.stdin is not None
            proc.stdin.write(initial_input)
            proc.stdin.flush()
        except (BrokenPipeError, OSError, AssertionError):
            pass  # the session may have exited already — `wait` below tells us

        try:
            proc.wait(timeout=PRECHECK_RESUME_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            _killpg_safe(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _killpg_safe(proc.pid, signal.SIGKILL)
            self._log_line(
                assignment,
                "# precheck (#4166): resumed session exceeded "
                f"{PRECHECK_RESUME_TIMEOUT_S:.0f}s and was killed",
            )
        # A session that ran at all counts as an attempt, timeout included:
        # the precheck is re-run either way, and the attempt budget is what
        # makes this terminate.
        return True

    def _set_precheck_result(
        self,
        assignment: AgentAssignment,
        status: str,
        reason: str | None,
        attempts: int,
    ) -> None:
        """Persist the precheck outcome. Never touches ``status`` (#1357's
        diagnostic-only posture — the leg's commits are already pushed)."""
        bounded = _precheck_reason_headline(reason) if reason else None
        with self._lock:
            live = self._assignments.get(assignment.id)
            for target in {id(assignment): assignment, id(live): live}.values():
                if target is None:
                    continue
                target.precheck_status = status
                target.precheck_reason = bounded
                target.precheck_resume_attempts = attempts
        self._persist()
        self._log_line(
            assignment,
            f"# precheck (#4166): {status} after {attempts} resume attempt(s); "
            "status left unchanged",
        )

    def _spawn(self, assignment: AgentAssignment, repo_path: Path) -> None:
        # #324/#425/#1796: provider-layer routing.
        #
        # `_resolve_provider` reproduces the SAME resolution `assign()`
        # already performed (without raising) before accepting this
        # assignment: local registry first, then the wire-carried
        # `provider_def` (#1796) for a config-free agent.  When it returns a
        # provider object, route through the provider seam:
        #   - PTY providers → background thread via ``_spawn_pty``.
        #   - All other providers (e.g. ClaudeProvider) → ``build_command``
        #     and ``initial_input`` instead of the legacy helpers.
        #
        # ``spec.provider is None`` is the ONLY case that still runs the
        # legacy code path below **unchanged** (byte-for-byte identical to
        # pre-#324) — #1796 closed the other silent-fallback case (a named
        # but unresolvable provider), which `assign()` now refuses before
        # `_spawn` is ever reached.
        spec = assignment.spec

        # #3673/#3736: the plain-runner path — a smoke leg this policy
        # applies to never spawns `claude -p` for its verdict at all, so it
        # must be checked before any provider resolution/argv-building below,
        # which exists purely to build THAT spawn.
        #
        # #3736: `smoke_needs_judgement` no longer excludes a leg from this
        # path. It used to (the `and not spec.smoke_needs_judgement` clause
        # that lived here routed a "judgement-needing" leg — in practice,
        # every default-config `windows` capability leg, e.g. quadraui's
        # win-msvc cross-compile smoke — through the ordinary `claude -p`
        # chat session instead). That session runs `SMOKE_SYSTEM_PROMPT`
        # (coord/smoke.py), which has no visual/interactive judgement logic
        # of its own: it polls the SAME command this subprocess path runs and
        # derives the SAME pass/fail from its exit code, just inside a
        # `claude -p` turn bounded by the Bash tool's 600s ceiling — long
        # enough for a cold cross-build that a worker then backgrounds and
        # abandons when it ends its (one-shot, non-resumable) turn to "wait
        # for a notification" that never arrives. The result was a #2244
        # no-verdict park with no `SMOKE:` marker ever written (quadraui#1616)
        # — exactly the failure mode `run_plain_runner_command`'s own
        # `subprocess.run(..., timeout=...)` call cannot have, since it never
        # runs inside a Claude Code tool call at all. This also closes the
        # #2085 split-brain with `coord.notify._is_plain_runner_leg`, which
        # already classified every leg here as plain-runner (`plain_runner`
        # rides the wire unconditionally True, per `coord.smoke.
        # _walk_candidates_and_dispatch`'s docstring) — that classification
        # now matches how the leg actually executes, for every leg, with no
        # change needed on the `coord.notify` side.
        if spec.type == "smoke" and spec.plain_runner and spec.smoke_command:
            self._run_plain_runner_smoke(assignment, repo_path)
            return

        # #4234 (part 2 of #4220): a workflow-mode Work leg's own implement
        # -> review -> fix -> re-review loop runs entirely inside
        # `_run_workflow_leg`, driven by THIS AgentServer rather than
        # delegated to the worker's own #3681 in-session `Workflow`/`Task`
        # recipe. Every phase there blocks synchronously in the calling
        # thread, so — exactly like the PTY path below — it runs on its own
        # background thread rather than the caller's (the async HTTP
        # `assign` handler has no executor). Gated on `spec.type == "work"`
        # — `is_workflow_leg` already restricts the dispatch-time label to
        # `type="work"` (see its docstring), but `spec.workflow` is a plain
        # bool on the wire with no such enforcement of its own, so this
        # checks it again here rather than trusting a hand-built spec.
        #
        # `not spec.tranche`: #4128's canned tranche recipe is a DIFFERENT,
        # already-shipped shape (a fixed implement->integrate->review->fix
        # Workflow-tool script the worker itself runs, parameterized with
        # the issue's children/base SHA/prep pack) that this issue never
        # asked to replace — only #3681's generic, worker-invented workflow
        # structure is this orchestrator's target. A tranche leg (which
        # also sets `spec.workflow=True`, per `is_workflow_leg`) keeps
        # running the #4128 path below unchanged.
        if spec.workflow and spec.type == "work" and not spec.tranche:
            thread = threading.Thread(
                target=self._run_workflow_leg,
                args=(assignment, repo_path),
                daemon=True,
                name=f"agent-workflow-{assignment.id}",
            )
            # #1424: register the reap-completion event BEFORE starting the
            # thread — see the identical comment at the end of
            # `_spawn_single_session` for why a late registration races
            # `wait_for`.
            self._reap_complete_event(assignment.id)
            with self._lock:
                self._threads[assignment.id] = thread
            thread.start()
            return

        self._spawn_single_session(assignment, repo_path)

    def _spawn_single_session(self, assignment: AgentAssignment, repo_path: Path) -> None:
        """Body of the ordinary (non-workflow) ``claude -p`` spawn path.

        Factored out of `_spawn` (#4234) so `_run_workflow_leg`'s degraded
        fallback — a phase-dispatch failure partway through a workflow-mode
        leg's own orchestration — can run the EXACT SAME path a leg with
        `spec.workflow` False would have taken, with zero duplication.
        """
        spec = assignment.spec

        provider_obj = self._resolve_provider(spec)
        if provider_obj is not None:
            # Deferred import keeps the cycle latent at module load time.
            from coord.providers.claude_pty import ClaudePtyProvider  # noqa: PLC0415

            if isinstance(provider_obj, ClaudePtyProvider):
                # ``_spawn_pty`` polls for worker readiness for up to 5
                # seconds before writing the briefing.  ``_spawn`` is called
                # synchronously from the async HTTP ``assign`` handler in
                # ``agent_app.py`` (no run_in_executor), so a blocking call
                # here freezes the uvicorn event loop — status polls, cancel
                # calls, health checks all time out.  Mirror the
                # ``_pull_then_spawn`` pattern: run the PTY spawn on a
                # background daemon thread and return immediately.  The
                # assignment is already in ``self._assignments`` (PENDING)
                # by the time the HTTP handler responds; the thread flips
                # it to RUNNING once the child is up.
                thread = threading.Thread(
                    target=self._spawn_pty,
                    args=(assignment, repo_path, provider_obj),
                    daemon=True,
                    name=f"agent-pty-spawn-{assignment.id}",
                )
                thread.start()
                return

            # #324: Non-PTY provider path (e.g. ClaudeProvider).
            # Use the provider seam for both argv and initial stdin.
            # ``ClaudeProvider.build_command(spec)`` produces the same argv as
            # ``default_worker_command(spec)`` (parity enforced by test_providers.py),
            # so the agent output is byte-for-byte identical when the provider
            # is a ClaudeProvider.
            argv: list[str] = provider_obj.build_command(  # type: ignore[attr-defined]
                spec, resolved_model=spec.model
            )
            initial_input: bytes = provider_obj.initial_input(spec)  # type: ignore[attr-defined]
        else:
            # Legacy / no-config path — byte-identical to pre-#324.  Used
            # only when spec.provider is None (#1796) so that deployments
            # without a providers block in coordinator.yml are completely
            # unaffected by this change.
            argv = self.worker_command(assignment.spec)
            initial_input = _user_message_line(assignment.spec.briefing)

        log_fh = open(assignment.log_path, "a", encoding="utf-8")  # noqa: SIM115 — handle closed in _reap

        argv_oneline = shlex.join(argv).replace("\n", "\\n")
        header = (
            f"# agent={self.machine_name} repo={assignment.spec.repo_name} "
            f"issue=#{assignment.spec.issue_number} "
            f"argv={argv_oneline}\n"
        )
        log_fh.write(header)
        log_fh.flush()

        # Optionally route the spawn through a transient `bash -c 'exec ...'`
        # parent (#299). `exec` keeps the PID, so start_new_session, proc.pid,
        # the stdin pipe, and process-group kills all behave as for a bare
        # spawn — only the immediate parent of claude changes.
        spawn_argv = _maybe_bash_wrap(argv, self.bash_wrap_spawn)

        # #324: Merge provider.env() on top of the base worker env.  The PTY
        # path (_spawn_pty) does the equivalent at its own Popen site; both
        # paths must stay in sync.  For the legacy / no-provider path,
        # env() is effectively {} so the result is identical to calling
        # _worker_subprocess_env() directly (no-config parity preserved).
        #
        # #1783: pass `cwd=repo_path` so PWD is set to the worktree
        # explicitly rather than inherited from the agent daemon's own
        # environment.  Popen's `cwd=` below already confines the real
        # process, but a provider that trusts $PWD over getcwd() (e.g.
        # opencode) would otherwise resolve against whatever directory the
        # daemon happened to start in — worktree confinement for those
        # providers must not depend on `bash_wrap_spawn` recomputing PWD as
        # a side effect (see `_maybe_bash_wrap`).
        _spawn_env = _worker_subprocess_env(cwd=repo_path, assignment_id=assignment.id)
        # #1402: shared per-repo cargo target dir (see coord.cargo_cache).
        # Must stay in sync with the PTY path in ``_spawn_pty``.
        # #3912: `leg_suffix` isolates a #3182 fan-out leg's own target dir
        # from its siblings — see `_fanout_leg_cargo_suffix`.
        _spawn_env.update(
            cargo_cache.cargo_env(
                assignment.spec.repo_name, self.state_dir, _spawn_env,
                leg_suffix=_fanout_leg_cargo_suffix(assignment.spec.issue_title),
            )
        )
        if provider_obj is not None:
            _spawn_env.update(provider_obj.env())

        # #2569: re-strip AFTER every env.update() above — a provider's own
        # `env:` override (operator-authored in coordinator.yml) could
        # otherwise reintroduce the pinned venv's bin dir onto PATH and
        # silently undo the strip _worker_subprocess_env already performed.
        _strip_venv_bins_from_path(_spawn_env, _pinned_venv_bin_dirs(_spawn_env))

        try:
            proc = subprocess.Popen(
                spawn_argv,
                cwd=str(repo_path),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                start_new_session=True,
                # #402: strip the agent's own venv from the worker's PATH so a
                # worker's `pip install -e .` can't clobber the agent's runtime
                # venv from a soon-to-be-reaped worktree.
                env=_spawn_env,
            )
        except (FileNotFoundError, OSError) as e:
            log_fh.write(f"\n# spawn failed: {e}\n")
            log_fh.close()
            with self._lock:
                assignment.status = FAILED
                assignment.error = str(e)
                assignment.finished_at = time.time()
            self._persist()
            return

        # Send the initial briefing as the first stream-json user message.
        # If this fails (worker exited immediately), let `_reap` capture the
        # exit code — we just stop trying to write.
        #
        # #315: this line does double duty — for a regular dispatch it IS the
        # initial briefing; for a --resume re-dispatch (`spec.resume_session_id`
        # set) it is the next user turn written into the restored conversation.
        # Either way the worker sees it as a stream-json user message.
        #
        # #324: ``initial_input`` is either from ``provider.initial_input(spec)``
        # (provider path) or ``_user_message_line(spec.briefing)`` (legacy path).
        # Both produce the same bytes for ClaudeProvider — parity maintained.
        try:
            assert proc.stdin is not None
            proc.stdin.write(initial_input)
            proc.stdin.flush()
            # #2306: a provider that does not support stdin message injection
            # (``capabilities().inject == False``, e.g. OpenCodeProvider,
            # which takes its briefing on argv) never writes to or closes
            # this pipe again.  Leaving it open blocks the worker forever —
            # it never sees an EOF on stdin — until the 600s TTFT watchdog
            # kills it having emitted zero bytes.  Close it here so such a
            # worker gets its EOF immediately after the (empty) initial
            # write.  ``provider_obj`` is ``None`` on the legacy path
            # (``spec.provider is None``, pre-#324 behaviour) — treat that
            # as claude/inject-capable and leave stdin open, matching
            # ``inject_message``'s existing "no provider info => allow"
            # fallback.
            if provider_obj is not None and not provider_obj.capabilities().inject:  # type: ignore[attr-defined]
                proc.stdin.close()
        except (BrokenPipeError, OSError) as e:
            log_fh.write(f"\n# failed to send initial briefing: {e}\n")

        with self._lock:
            assignment.status = RUNNING
            assignment.pid = proc.pid
            assignment.started_at = time.time()
            self._processes[assignment.id] = proc

        # #1424: register (unset) the reap-completion event BEFORE starting
        # the thread, not lazily inside `_reap_guarded`. `wait_for` treats a
        # missing event as "no reap thread was ever spawned for this
        # assignment, nothing to wait for" — if the entry only appeared once
        # the thread reached its `finally` clause, a `wait_for` call that
        # raced the thread start would misread "hasn't gotten there yet" as
        # "never going to happen" and return before teardown/rescue actually
        # finished, which is the exact race this event exists to close.
        self._reap_complete_event(assignment.id)
        thread = threading.Thread(
            target=self._reap_guarded,
            args=(assignment.id, proc, log_fh, assignment.log_path),
            daemon=True,
            name=f"agent-reap-{assignment.id}",
        )
        with self._lock:
            self._threads[assignment.id] = thread
        thread.start()
        self._persist()

    def _run_workflow_leg(self, assignment: AgentAssignment, repo_path: Path) -> None:
        """#4234 (part 2 of #4220): in-leg orchestrator entry point for a
        workflow-mode Work leg.

        Runs on its own background thread (started by `_spawn`, mirroring
        `_spawn_pty`) because every phase it dispatches blocks synchronously
        in the calling thread, with no caller to propagate an exception to
        — so the whole body runs inside a guard that fails the assignment
        (never leaves it stuck RUNNING) on any unexpected error. See
        `_run_workflow_leg_body` for the actual orchestration.
        """
        try:
            self._run_workflow_leg_body(assignment, repo_path)
        except Exception:
            _log.error(
                "agent-workflow-%s: unhandled exception in _run_workflow_leg",
                assignment.id,
                exc_info=True,
            )
            with self._lock:
                assignment.status = FAILED
                assignment.error = "workflow-leg orchestration raised an exception (#4234)"
                assignment.finished_at = time.time()
            self._persist()
            self._reap_complete_event(assignment.id).set()

    def _run_workflow_leg_body(self, assignment: AgentAssignment, repo_path: Path) -> None:
        """Drives implement -> review -> (fix -> review)* via
        `coord.workflow_leg.run_workflow_leg`, then hands off to the EXACT
        SAME push/cleanup path (`_reap_guarded`) every ordinary leg's
        spawned subprocess reaches once it exits — reusing it rather than
        re-implementing worktree teardown, so the #1424 per-assignment
        cleanup lock and the existing reap/push/teardown ordering apply
        unchanged.

        Hands `_reap_guarded` the LAST phase that actually produced/pushed
        a diff — an `implement` or `fix` phase, never a `review` turn, so
        its cost/session parsing reads the transcript that actually
        produced the pushed diff — tracked by `log_path`, since
        `coord.workflow_leg.WorkflowLegResult.final_log_path` is the
        authoritative pointer to which phase that was.

        Phase records and any fallback reason live in-memory on
        `assignment.workflow_phases`/`mode_degraded_reason`, exposed
        read-only via `/status` for the coordinator to persist (see those
        fields' own comment) — this method never calls `coord.state`
        itself, since the agent process is not the board.

        On any phase-dispatch failure (`coord.workflow_leg.
        WorkflowLegResult.degraded_reason` set — see that field's docstring
        for what counts), falls back to `_spawn_single_session` — the
        normal Popen + `_reap_guarded` path `_spawn` itself would have
        taken had `spec.workflow` been False. A leg cancelled mid-flight
        (`coord stop`, between phases) instead stops immediately with
        neither a fallback spawn nor a reap handoff — `cancel()` already
        killed the in-flight phase, set the terminal status and torn down
        the worktree; dispatching anything further here would either
        resurrect a cancelled assignment or hand `_reap` a worktree that no
        longer exists.
        """
        from coord.workflow_leg import DEFAULT_MAX_FIX_ROUNDS, run_workflow_leg  # noqa: PLC0415

        spec = assignment.spec
        assignment_id = assignment.id
        phase_procs: dict[str, subprocess.Popen] = {}

        with self._lock:
            # #4234: an operator can `coord stop` this assignment before
            # this background thread even gets to run (it was only PENDING
            # when `cancel()` ran) — never stomp that CANCELLED status back
            # to RUNNING, which would resurrect it and let the loop below
            # dispatch a brand-new paid session onto an assignment the
            # operator already stopped.
            if assignment.status == CANCELLED:
                already_cancelled = True
            else:
                already_cancelled = False
                assignment.status = RUNNING
                assignment.started_at = time.time()
        if already_cancelled:
            self._reap_complete_event(assignment_id).set()
            return
        self._persist()

        def _run_phase(phase_type: str, briefing: str, label: str):
            outcome = self._run_workflow_phase(
                assignment, repo_path,
                phase_type=phase_type, briefing=briefing, label=label,
            )
            if outcome.result.ok and outcome.proc is not None and outcome.result.log_path:
                phase_procs[outcome.result.log_path] = outcome.proc
            return outcome.result

        def _record_phase(phase) -> None:
            with self._lock:
                assignment.workflow_phases.append(phase.to_dict())
            self._persist()

        def _should_stop() -> bool:
            with self._lock:
                return assignment.status == CANCELLED

        leg_result = run_workflow_leg(
            run_phase=_run_phase,
            implement_briefing=spec.briefing,
            build_review_briefing=lambda: _workflow_review_briefing(spec),
            build_fix_briefing=lambda findings: _workflow_fix_briefing(spec, findings),
            record_phase=_record_phase,
            max_fix_rounds=DEFAULT_MAX_FIX_ROUNDS,
            should_stop=_should_stop,
        )

        if leg_result.cancelled:
            # `cancel()` already killed the in-flight phase, set
            # CANCELLED/finished_at and torn down the worktree — nothing
            # left for this thread to do except unblock any `wait_for`.
            self._reap_complete_event(assignment_id).set()
            return

        if leg_result.degraded_reason:
            with self._lock:
                assignment.mode_degraded_reason = leg_result.degraded_reason
            self._persist()
            try:
                with open(assignment.log_path, "a", encoding="utf-8") as fh:
                    fh.write(
                        f"# workflow-leg: {leg_result.degraded_reason} — "
                        "falling back to a single-session leg (#4234)\n"
                    )
            except OSError:
                pass
            self._spawn_single_session(assignment, repo_path)
            return

        if leg_result.bound_reached and (
            leg_result.last_review_body or leg_result.unaddressed_riders
        ):
            # #4234: the in-leg review's own bound-reached findings never
            # reach a production reader on their own — write them as a
            # `### Summary` block into the MAIN log (not any phase's
            # sidecar), the same shape/location `coord.progress.
            # parse_completion_summary_from_log` already looks for and
            # `coord.notify._capture_completion_summary` already persists
            # to `Assignment.completion_summary` — which `build_review_
            # briefing`'s `completion_summary` parameter feeds straight
            # into the EXTERNAL Review leg's own prompt. `_reap` only ever
            # appends plain `# reap: ...` comment lines to this file (never
            # another `### Summary` heading), so this stays the last,
            # unambiguous match.
            #
            # #4247: when any rider is still `unaddressed_riders` at the
            # bound, the block ENDS with one `ISSUE_RESOLUTION: partial`
            # line per rider — `coord.models.parse_issue_resolution` reads
            # the LAST marker line in the text, so this becomes the
            # `completion_summary`'s effective resolution: `partial`, never
            # the worker's own `resolved` claim, so the PR this leg feeds
            # (#4246, part 8) opens with `Refs` instead of `Closes` and the
            # external Review sees a blocking partial rather than silently
            # auto-closing a rider the diff never touched.
            summary_text = (
                "\n### Summary\n"
                f"In-leg review reached the {DEFAULT_MAX_FIX_ROUNDS}-round "
                "fix/re-review bound with blocking findings still "
                "outstanding (#4234); pushing the diff as-is."
            )
            if leg_result.last_review_body:
                summary_text += (
                    " In-leg reviewer's last findings, for the external "
                    f"Review to judge:\n\n{leg_result.last_review_body}\n"
                )
            else:
                summary_text += "\n"
            for member in leg_result.unaddressed_riders:
                summary_text += (
                    f"\nISSUE_RESOLUTION: partial: #{member} acceptance "
                    "not addressed in-leg\n"
                )
            try:
                with open(assignment.log_path, "a", encoding="utf-8") as fh:
                    fh.write(summary_text)
            except OSError:
                pass

        proc = phase_procs.get(leg_result.final_log_path) if leg_result.final_log_path else None
        log_path = leg_result.final_log_path or assignment.log_path
        log_fh = open(log_path, "a", encoding="utf-8")  # noqa: SIM115 — closed by _reap
        with self._lock:
            if proc is not None:
                assignment.pid = proc.pid
                self._processes[assignment_id] = proc
        self._persist()
        self._reap_guarded(assignment_id, proc, log_fh, log_path)

    def _run_workflow_phase(
        self,
        assignment: AgentAssignment,
        repo_path: Path,
        *,
        phase_type: str,
        briefing: str,
        label: str,
    ) -> "_WorkflowPhaseOutcome":
        """Run ONE `claude -p` invocation for a #4234 workflow-leg phase and
        block in the calling thread until it exits.

        Builds a fresh `AssignmentSpec` — a copy of the leg's own spec with
        `type` mapped from *phase_type* via `_WORKFLOW_PHASE_SPEC_TYPE`,
        `workflow=False`/`tranche=False` (a phase is never itself a
        workflow leg — that would recurse), and `briefing=briefing` — then
        reuses the exact provider-resolution / argv-building / environment-
        setup `_spawn_single_session` uses for an ordinary leg of that type,
        so a phase's argv/env is byte-for-byte what a dispatched
        `type=<mapped type>` leg would get.

        Writes to its own sidecar log file (``f"{assignment.log_path}.
        {label}"``) rather than the leg's main `log_path` — so
        `_wait_for_proc_or_result`'s result-marker scan for THIS phase can
        never see a stale marker a PRIOR phase already wrote (each phase is
        a fresh single-session transcript, never multiple phases
        concatenated into one file).

        #4234 review-phase env: `COORD_ASSIGNMENT_ID` is deliberately left
        UNSET for a `PHASE_TYPE_REVIEW` phase. `REVIEWER_SYSTEM_PROMPT`
        instructs a reviewer that sees this var set to run `coord
        report-result --assignment "$COORD_ASSIGNMENT_ID" --status done
        --verdict ...` as its PRIMARY verdict path (#2217) — against the
        REAL Work leg's own assignment id, that call would overwrite this
        leg's own board row with a bogus `done`/review-verdict status
        mid-leg. Leaving it unset degrades the reviewer cleanly to its
        BACKUP path (the printed `REVIEW_VERDICT:`/`END_REVIEW` block),
        which is exactly what `coord.review.parse_review_from_log` reads.
        """
        from coord.workflow_leg import PhaseResult  # noqa: PLC0415

        spec = replace(
            assignment.spec,
            type=_WORKFLOW_PHASE_SPEC_TYPE[phase_type],
            workflow=False,
            tranche=False,
            briefing=briefing,
            resume_session_id=None,
        )
        phase_log_path = f"{assignment.log_path}.{label}"

        provider_obj = self._resolve_provider_best_effort(spec)
        try:
            if provider_obj is not None:
                argv: list[str] = provider_obj.build_command(  # type: ignore[attr-defined]
                    spec, resolved_model=spec.model
                )
                initial_input: bytes = provider_obj.initial_input(spec)  # type: ignore[attr-defined]
            else:
                argv = self.worker_command(spec)
                initial_input = _user_message_line(spec.briefing)
        except Exception as e:  # noqa: BLE001 — a phase that can't even
            # build its own argv is exactly the "phase dispatch failed"
            # shape #4234 asks for — degrade the whole leg rather than
            # crash this background thread.
            return _WorkflowPhaseOutcome(
                result=PhaseResult(ok=False, error=f"{label}: argv build failed: {e}"),
                proc=None,
            )

        try:
            log_fh = open(phase_log_path, "a", encoding="utf-8")  # noqa: SIM115 — closed below
        except OSError as e:
            return _WorkflowPhaseOutcome(
                result=PhaseResult(ok=False, error=f"{label}: could not open log: {e}"),
                proc=None,
            )

        argv_oneline = shlex.join(argv).replace("\n", "\\n")
        log_fh.write(
            f"# agent={self.machine_name} repo={spec.repo_name} "
            f"issue=#{spec.issue_number} workflow-leg-phase={phase_type} "
            f"label={label} argv={argv_oneline}\n"
        )
        log_fh.flush()

        spawn_argv = _maybe_bash_wrap(argv, self.bash_wrap_spawn)
        # See this method's docstring — the review phase never carries the
        # real assignment id into its environment.
        _phase_assignment_id = None if phase_type == PHASE_TYPE_REVIEW else assignment.id
        env = _worker_subprocess_env(cwd=repo_path, assignment_id=_phase_assignment_id)
        env.update(
            cargo_cache.cargo_env(
                spec.repo_name, self.state_dir, env,
                leg_suffix=_fanout_leg_cargo_suffix(spec.issue_title),
            )
        )
        if provider_obj is not None:
            env.update(provider_obj.env())  # type: ignore[attr-defined]
        _strip_venv_bins_from_path(env, _pinned_venv_bin_dirs(env))

        t_start = time.monotonic()
        try:
            proc = subprocess.Popen(
                spawn_argv,
                cwd=str(repo_path),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                start_new_session=True,
                env=env,
            )
        except (FileNotFoundError, OSError) as e:
            log_fh.write(f"\n# spawn failed: {e}\n")
            log_fh.close()
            return _WorkflowPhaseOutcome(
                result=PhaseResult(
                    ok=False, log_path=phase_log_path,
                    error=f"{label}: spawn failed: {e}",
                ),
                proc=None,
            )

        try:
            assert proc.stdin is not None
            proc.stdin.write(initial_input)
            proc.stdin.flush()
            if provider_obj is not None and not provider_obj.capabilities().inject:  # type: ignore[attr-defined]
                proc.stdin.close()
        except (BrokenPipeError, OSError) as e:
            log_fh.write(f"\n# failed to send initial briefing: {e}\n")

        with self._lock:
            self._processes[assignment.id] = proc

        _wait_for_proc_or_result(
            proc, phase_log_path,
            first_output_timeout=self.first_output_timeout,
            runtime_ceiling_s=self.runtime_ceiling_s,
        )
        log_fh.close()
        duration = time.monotonic() - t_start

        cost_usd: float | None = None
        try:
            if provider_obj is not None:
                summary = provider_obj.parse_log(phase_log_path)  # type: ignore[attr-defined]
            else:
                from coord.worker_events import parse_log  # noqa: PLC0415
                summary = parse_log(phase_log_path)
            cost_usd = getattr(summary, "cost_usd", None)
        except Exception:  # noqa: BLE001 — best-effort cost accounting only
            cost_usd = None

        return _WorkflowPhaseOutcome(
            result=PhaseResult(
                ok=True, log_path=phase_log_path, cost_usd=cost_usd,
                duration_seconds=duration,
            ),
            proc=proc,
        )

    def _spawn_pty(
        self,
        assignment: AgentAssignment,
        repo_path: Path,
        provider: "ClaudePtyProvider",
    ) -> None:
        """ADDITIVE PTY spawn path for :class:`ClaudePtyProvider` (#425).

        Spawns the interactive ``claude`` CLI attached to a pseudo-terminal
        (via :mod:`pty` from the Python standard library), streams the PTY
        master fd's byte output to the same log file the legacy
        ``claude -p`` path writes, waits briefly for the worker to emit its
        first bytes (a sign the TUI has finished initialising), then writes
        :meth:`Provider.initial_input` to the PTY master — exactly the bytes
        a human would type at the prompt followed by ``\\n``.

        The reap logic (:meth:`_reap`) is reused unchanged: it watches the
        process group, captures branch state, and pushes the worker's
        commits.  Logical completion is left to follow-up issue #426; this
        PR only wires the spawn side.

        Note: ``self.bash_wrap_spawn`` (the daemon-spawn stall mitigation
        for anthropics/claude-code#56268) is **deliberately NOT applied**
        on the PTY path.  The bash-wrap inserts a transient
        ``bash -c 'exec <argv>'`` parent, but that only behaves correctly
        when the child inherits regular pipes from its parent — wrapping
        an interactive ``claude`` whose stdio is a PTY slave fd breaks the
        TTY allocation and the worker either fails to start its TUI or
        loses its line-discipline.  PTY workers are also currently gated
        to non-mutating spec types (the safety gate in :meth:`assign`
        refuses write-capable types on any provider whose capabilities
        report ``enforces_deny_list=False``), so the daemon-spawn stall
        risk profile is narrower than for ``claude -p`` workers.
        """
        spec = assignment.spec
        # Build the worker argv through the provider seam.  The PTY argv
        # has no -p / stream-json flags — interactive claude reads from
        # the TTY and renders TUI output.
        argv = provider.build_command(
            spec, resolved_model=spec.model
        )

        log_fh = open(assignment.log_path, "a", encoding="utf-8")  # noqa: SIM115 — closed in _reap
        argv_oneline = shlex.join(argv).replace("\n", "\\n")
        header = (
            f"# agent={self.machine_name} repo={spec.repo_name} "
            f"issue=#{spec.issue_number} provider={spec.provider} "
            f"argv={argv_oneline}\n"
        )
        log_fh.write(header)
        log_fh.flush()
        # #4567: everything written to this file BEFORE the PTY pump starts
        # (the briefing record `assign()` wrote as line 1, plus the header
        # just above) is static prose, not worker output — and the briefing
        # record in particular contains the literal briefing text verbatim.
        # The readiness/paste-verification reads below must only ever look
        # at bytes the PTY pump itself appended, or a briefing whose own
        # text happens to satisfy `paste_landed_bytes`' fingerprint check
        # would report "landed" before any real paste reached the worker —
        # exactly the false-positive #865's retry logic exists to rule out.
        pty_output_start_offset = log_fh.tell()

        # Open the PTY.  ``master_fd`` stays in this (parent) process; the
        # ``slave_fd`` is dup'd into the child's stdin/stdout/stderr and
        # closed in the parent immediately after Popen returns.  The child
        # sees a real TTY so interactive ``claude`` enables its TUI path.
        # We deliberately use the Python stdlib ``pty`` module rather than
        # the ``portable-pty`` Rust crate referenced in the #425 issue
        # description (the crate powers quadraui #279 / vimcode's engine,
        # which served only as a conceptual reference).  Rationale: no new
        # runtime dependency, fewer moving parts, and the coordinator
        # already targets Linux/macOS agent machines.  The stdlib module
        # is Unix-only — Windows agents are not in scope for #425; if
        # they ever are, the import will fail loudly at this site rather
        # than at module load (the import is deferred to keep
        # ``import coord.agent`` working on non-Unix during static
        # analysis / docs builds).
        import pty  # stdlib, Unix-only — deferred for platform safety  # noqa: PLC0415
        master_fd, slave_fd = pty.openpty()

        # Build the worker environment and spawn the child.  The fd pair
        # is allocated above, so any failure between ``openpty()`` and a
        # successful ``Popen()`` would leak both descriptors unless we
        # guard the entire setup with ``try``.  ``_worker_subprocess_env``
        # and ``provider.env()`` should not raise in practice (the former
        # just copies ``os.environ``; the latter returns a copy of the
        # provider definition's ``env:`` overrides, merged on top of the
        # base environment below — per #1706, no longer always ``{}`` for
        # the PTY provider; it's only ``{}`` when the definition sets no
        # ``env:`` entries), but a defensive wrap costs nothing and
        # survives future provider implementations.  We track ``proc``
        # explicitly so the ``BaseException`` guard below can tell whether
        # the child has taken ownership of the fds yet.
        proc: subprocess.Popen | None = None
        try:
            # ``TERM`` may be missing in systemd-managed agent processes
            # — default to ``xterm-256color`` so the TUI renders.
            # Provider env() entries take precedence.
            #
            # #1783: `cwd=repo_path` sets PWD to the worktree explicitly
            # instead of inheriting the agent daemon's own PWD.  The PTY
            # path never routes through `_maybe_bash_wrap` (see the
            # docstring above), so unlike the headless path it never got an
            # incidental PWD correction — confinement here must not depend
            # on a provider trusting $PWD over getcwd() by accident.
            env = _worker_subprocess_env(cwd=repo_path, assignment_id=assignment.id)
            env.setdefault("TERM", "xterm-256color")
            # #1402: point cargo at this machine's shared per-repo target dir
            # so the build cache survives worktree cleanup and is reused by
            # the next worker.  Applied before ``provider.env()`` so a
            # provider that sets CARGO_TARGET_DIR explicitly still wins.
            # #3912: `leg_suffix` isolates a #3182 fan-out leg's own target
            # dir from its siblings — see `_fanout_leg_cargo_suffix`.
            env.update(
                cargo_cache.cargo_env(
                    assignment.spec.repo_name, self.state_dir, env,
                    leg_suffix=_fanout_leg_cargo_suffix(assignment.spec.issue_title),
                )
            )
            env.update(provider.env())
            # #2569: see the headless spawn path's identical re-strip for
            # the rationale — a provider's own env: override could
            # otherwise reintroduce the pinned venv's bin dir onto PATH.
            _strip_venv_bins_from_path(env, _pinned_venv_bin_dirs(env))

            proc = subprocess.Popen(
                argv,
                cwd=str(repo_path),
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
                env=env,
            )
        except (FileNotFoundError, OSError) as e:
            os.close(master_fd)
            os.close(slave_fd)
            log_fh.write(f"\n# pty spawn failed: {e}\n")
            log_fh.close()
            with self._lock:
                assignment.status = FAILED
                assignment.error = str(e)
                assignment.finished_at = time.time()
            self._persist()
            return
        except BaseException:
            # Defensive catch-all for non-OSError failures from
            # ``provider.env()`` or future setup steps (e.g. a misbehaving
            # provider raising ``ValueError`` / ``RuntimeError``).  Without
            # this clause the fds leak and the process accumulates orphan
            # PTY pairs.  We only close the fds if the child has not yet
            # been launched — once ``Popen`` returns successfully the child
            # owns the slave fd and the parent's master fd will be cleaned
            # up by the pump thread.
            if proc is None:
                for fd in (master_fd, slave_fd):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    log_fh.close()
                except OSError:
                    pass
            raise

        # The child owns ``slave_fd`` now — close the parent's copy or the
        # pump thread will block forever on EOF.
        try:
            os.close(slave_fd)
        except OSError:
            pass

        # PTY pump: read bytes from the master fd and append them to the
        # log file.  Opens its own append handle so it does not race with
        # the ``log_fh`` writes from this method or from ``_reap``.  On
        # EOF (child closed all copies of slave) the thread exits, closes
        # the master fd, and stamps the provider's result marker so
        # ``_log_has_result`` in the reap thread sees logical completion.
        log_path = assignment.log_path
        result_marker = provider.result_marker()

        def _pump() -> None:
            try:
                with open(log_path, "ab") as pump_fh:
                    while True:
                        try:
                            data = os.read(master_fd, 4096)
                        except OSError:
                            break
                        if not data:
                            break
                        try:
                            pump_fh.write(data)
                            pump_fh.flush()
                        except OSError:
                            break
                    # Stamp the result marker AFTER the PTY closes so the
                    # reap thread's _log_has_result poll observes logical
                    # completion.  Best-effort: an OSError here just means
                    # the reap thread will fall back to its max-wait timer.
                    try:
                        pump_fh.write(b"\n" + result_marker.encode("utf-8") + b"\n")
                        pump_fh.flush()
                    except OSError:
                        pass
            finally:
                try:
                    os.close(master_fd)
                except OSError:
                    pass

        pump_thread = threading.Thread(
            target=_pump,
            daemon=True,
            name=f"agent-pty-pump-{assignment.id}",
        )
        pump_thread.start()

        # Readiness + briefing PRE-FILL for the interactive TUI.  Unlike the
        # stream-json path we cannot just write the briefing to stdin:
        # interactive ``claude`` only accepts a (multi-line) briefing as a
        # bracketed paste, and only AFTER it has both enabled bracketed-paste
        # input AND finished drawing its first frame.  So:
        #   (1) wait (≤5s) for the bracketed-paste-enable DECSET (ESC[?2004h)
        #       to appear in the log;
        #   (2) wait for the init render to go quiet (log size stable) — the
        #       enable marker fires while the TUI is still drawing, and a
        #       paste sent at that instant is silently dropped;
        #   (3) paste the briefing (``initial_input`` returns the
        #       bracketed-paste block — NO submit key).
        # The pre-fill steps were verified live against interactive ``claude``
        # (#425 smoke); see ClaudePtyProvider for the byte-level rationale.
        #
        # #437: ToS-COMPLIANCE — we deliberately do NOT submit the briefing
        # on the operator's behalf.  The human launching this session via
        # ``coord assign --interactive`` sees the briefing PRE-FILLED in the
        # input box and presses Enter themselves.  No coordinator-side
        # auto-submit, no content-based completion detection, no
        # auto-termination on output, no TTY scraping to advance pipeline
        # state.  The session is HUMAN-CLOSED.  This is the structural
        # difference from #425's automated submit path that was retired
        # alongside #426 for Anthropic ToS §3.7 compliance.
        #
        # We poll the log rather than the master fd directly to avoid stealing
        # bytes from the pump thread.  If a marker never appears we paste
        # anyway after the cap — degraded, but no worse than blind pasting.
        #
        # KNOWN LIMITATION: if the interactive `claude` process exits before
        # the readiness window (auth failure, crash, immediate misconfig), the
        # pump thread sees EIO on ``master_fd``, stamps the result marker, and
        # closes ``master_fd``; the ``os.write(master_fd, …)`` here then raises
        # ``OSError`` and the pre-fill is silently lost.  The assignment is
        # reaped quickly — ``_reap`` calls ``proc.wait()`` and the child has
        # already exited, so status flips to FAILED in seconds rather than
        # waiting for ``_REAP_MAX_WAIT``.  The safety gate in :meth:`assign`
        # limits PTY workers to non-mutating spec types, so a silently-lost
        # pre-fill is a nuisance rather than a correctness problem.
        from coord.providers.claude_pty import (  # noqa: PLC0415
            BRACKETED_PASTE_ENABLE,
            INPUT_BOX_MARKER_BYTES,
            briefing_fingerprint,
            paste_landed_bytes,
        )

        initial_input = provider.initial_input(spec)
        if initial_input:
            # (1) wait for bracketed-paste input to be enabled.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    with open(log_path, "rb") as _rf:
                        _rf.seek(pty_output_start_offset)
                        if BRACKETED_PASTE_ENABLE in _rf.read():
                            break
                except OSError:
                    pass
                time.sleep(0.05)
            # (2) wait for the *input box* to render AND the init render to
            # go quiet before pasting (#865).  Bare quiescence let an async
            # startup banner ("Fable 5 is back", MCP-auth notices) that goes
            # briefly static mid-paint pass for "ready" — requiring
            # INPUT_BOX_MARKER_BYTES too means we only call it ready once
            # the actual prompt box has been drawn.  If the marker never
            # appears (older CLI, unusual render) the cap below still
            # fires, so this degrades to the pre-#865 behaviour rather than
            # hanging.
            quiet_cap = time.monotonic() + _PTY_READY_QUIESCE_CAP_S
            last_size = -1
            last_change = time.monotonic()
            while time.monotonic() < quiet_cap:
                try:
                    with open(log_path, "rb") as _rf:
                        _rf.seek(pty_output_start_offset)
                        _tail = _rf.read()
                except OSError:
                    _tail = b""
                size = len(_tail)
                marker_seen = INPUT_BOX_MARKER_BYTES in _tail
                if size != last_size:
                    last_size = size
                    last_change = time.monotonic()
                else:
                    quiet_for = time.monotonic() - last_change
                    threshold = (
                        _PTY_READY_QUIESCE_S
                        if marker_seen
                        else _PTY_READY_QUIESCE_NO_MARKER_S
                    )
                    if quiet_for >= threshold:
                        break
                time.sleep(0.05)

            # (3) PRE-FILL, THEN VERIFY — retry on a miss (#865 / #896).
            # #865 root defect: fire-and-forget with no verification at all
            # let the ~30% drop-rate through.  #896 root defect: the bare
            # fingerprint check gave false negatives when Claude Code
            # collapsed a large paste into a chip ("❯ [Pasted text #1 +NNN
            # lines]") or scrolled the input box to the tail (fingerprint
            # from the start not visible).  Each attempt writes the
            # bracketed-paste block (populates the TUI's input box; the
            # operator presses Enter to submit — #437 explicitly does NOT
            # write a trailing carriage return, the structural change that
            # makes this path human-attended rather than agentic), then
            # re-reads the log tail and checks via the broadened
            # ``paste_landed_bytes`` predicate.  On a miss, Escape + Ctrl-U
            # are written first to clear any stacked chips before retrying.
            # No content-based completion detection follows; no scraper
            # inspects the TTY for sentinels; the session terminates when
            # the human exits ``claude``.
            fingerprint = briefing_fingerprint(spec.briefing)
            landed = False
            write_failed = False
            for _attempt in range(1, _PTY_INJECT_MAX_ATTEMPTS + 1):
                if _attempt > 1:
                    # Idempotent retry (#896): clear the input box before
                    # re-pasting so stacked chips don't accumulate if a
                    # false-negative slips through.
                    try:
                        os.write(master_fd, b"\x1b\x15")  # Escape + Ctrl-U
                    except OSError:
                        pass
                    time.sleep(0.05)
                try:
                    os.write(master_fd, initial_input)
                except OSError as e:
                    write_failed = True
                    try:
                        log_fh.write(f"\n# pty: failed to pre-fill briefing: {e}\n")
                        log_fh.flush()
                    except OSError:
                        pass
                    break
                time.sleep(_PTY_INJECT_VERIFY_SETTLE_S)
                try:
                    with open(log_path, "rb") as _rf:
                        _rf.seek(pty_output_start_offset)
                        _tail = _rf.read()
                except OSError:
                    _tail = b""
                if paste_landed_bytes(_tail, fingerprint):
                    landed = True
                    break
                if _attempt < _PTY_INJECT_MAX_ATTEMPTS:
                    time.sleep(_PTY_INJECT_RETRY_BACKOFF_S)

            if not landed and not write_failed and fingerprint:
                try:
                    # #865 (review follow-up): a bare "# pty: ..." comment is
                    # only visible to someone who manually tails this exact
                    # log — it does NOT match the STATUS:/STUCK: convention
                    # coord.progress actually scans for (see
                    # coord/progress.py's STUCK_RE), so an exhausted retry on
                    # the remote PTY relay path was invisible to `coord
                    # status`, the dashboard, and the board. Emit a STUCK:
                    # line so this surfaces the same way any other worker
                    # stall does, in addition to the raw comment for anyone
                    # reading the log directly.
                    log_fh.write(
                        "\nSTUCK: briefing injection unverified after "
                        f"{_PTY_INJECT_MAX_ATTEMPTS} attempt(s) — the "
                        "briefing may not have landed in the input box; "
                        "the operator should check the session and paste "
                        "the briefing manually if it's empty\n"
                    )
                    log_fh.write(
                        f"\n# pty: briefing injection unverified after "
                        f"{_PTY_INJECT_MAX_ATTEMPTS} attempt(s) — the "
                        f"briefing may not have landed in the input box\n"
                    )
                    log_fh.flush()
                except OSError:
                    pass

        with self._lock:
            assignment.status = RUNNING
            assignment.pid = proc.pid
            assignment.started_at = time.time()
            self._processes[assignment.id] = proc

        # #1424: register (unset) the reap-completion event BEFORE starting
        # the thread, not lazily inside `_reap_guarded`. `wait_for` treats a
        # missing event as "no reap thread was ever spawned for this
        # assignment, nothing to wait for" — if the entry only appeared once
        # the thread reached its `finally` clause, a `wait_for` call that
        # raced the thread start would misread "hasn't gotten there yet" as
        # "never going to happen" and return before teardown/rescue actually
        # finished, which is the exact race this event exists to close.
        self._reap_complete_event(assignment.id)
        thread = threading.Thread(
            target=self._reap_guarded,
            args=(assignment.id, proc, log_fh, assignment.log_path),
            daemon=True,
            name=f"agent-reap-{assignment.id}",
        )
        with self._lock:
            self._threads[assignment.id] = thread
        thread.start()
        self._persist()

    def _commits_ahead(self, wt_path: Path, base: str) -> int | None:
        """Number of commits HEAD is ahead of *base* in the worktree.

        Delegates to the module-level :func:`_commits_ahead` primitive (#466)
        which is also used by :func:`coord.interactive.finalize_interactive_exit`
        so the two callers share a single implementation.
        """
        return _commits_ahead(wt_path, base)

    def _reap_guarded(
        self,
        assignment_id: str,
        proc: subprocess.Popen,
        log_fh,
        log_path: str,
    ) -> None:
        """Run `_reap`, logging (never silently swallowing) any exception.

        #1424: `_reap` runs on a daemon thread with no caller to propagate
        an exception to. An uncaught exception there (e.g. the
        `FileNotFoundError` from `_rescue_uncommitted_work` racing a
        worktree that vanished mid-teardown) previously surfaced only via
        Python's default `threading.excepthook` dump to stderr — in tests
        that shows up as a `PytestUnhandledThreadExceptionWarning`; in
        production, with nothing watching that stderr, it is simply gone.
        Logging at ERROR here routes it through this process's normal
        logging config instead, without changing `_reap`'s behaviour on the
        happy path.

        The `finally` also sets this assignment's reap-completion event —
        regardless of whether `_reap` returned normally or raised — so
        `wait_for` can tell "status flipped terminal" apart from "teardown
        (worktree cleanup + WIP rescue commit/push) has actually finished".
        """
        try:
            self._reap(assignment_id, proc, log_fh, log_path)
        except Exception:
            _log.error(
                "agent-reap-%s: unhandled exception in _reap",
                assignment_id,
                exc_info=True,
            )
        finally:
            self._reap_complete_event(assignment_id).set()

    def _reap(
        self,
        assignment_id: str,
        proc: subprocess.Popen,
        log_fh,
        log_path: str,
    ) -> None:
        # #324/#1796: Resolve the provider for this assignment so
        # _wait_for_proc_or_result uses provider.result_marker() and the
        # session-id parse below uses provider.parse_log().  Look up BEFORE
        # the wait so the marker check uses the right sentinel from the
        # start.  For ClaudeProvider these calls delegate to the same
        # functions used previously — behavior is byte-identical; the seam
        # is now complete for future providers.  Uses the best-effort
        # resolver (#1796): by the time `_reap` runs, this assignment
        # already spawned successfully via the SAME spec, so a resolution
        # failure here degrades to the default claude-shaped marker/parser
        # rather than raising out of the reap thread.
        with self._lock:
            _reap_start = self._assignments.get(assignment_id)
        _reap_provider = None
        if _reap_start is not None:
            _reap_provider = self._resolve_provider_best_effort(_reap_start.spec)

        # Build a log_has_result callable from the provider's result_marker.
        # When the provider's marker matches the built-in default we reuse
        # _log_has_result (which adds per-line JSON validation to avoid false
        # positives).  A provider with a different marker gets a simple byte-
        # substring check that also recognises the PTY sentinel so PTY-spawned
        # assignments are reaped correctly regardless of provider.
        if _reap_provider is not None:
            _marker_bytes = _reap_provider.result_marker().encode()
            if _marker_bytes == _RESULT_LINE_MARKER:
                # Default marker — reuse the JSON-validating checker.
                _log_has_result_fn = _log_has_result
            else:
                # Non-default marker — plain substring check per line.
                def _log_has_result_fn(  # type: ignore[misc]
                    lp: str, *, _m: bytes = _marker_bytes
                ) -> bool:
                    try:
                        with open(lp, "rb") as _f:
                            for _line in _f:
                                if _line.lstrip().startswith(_PTY_RESULT_LINE_MARKER):
                                    return True
                                if _m in _line:
                                    return True
                        return False
                    except OSError:
                        return False
        else:
            _log_has_result_fn = _log_has_result

        # #3681: a workflow leg's result line is a one-way latch's enemy —
        # the placeholder "workflow is running in background" result must
        # never trip the grace-period teardown. Build the workflow-aware
        # variant from the SAME marker resolved above (reusing
        # `_log_last_event_is_result` rather than a second hand-rolled
        # check) and only pass it (plus `workflow=True` and the larger
        # workflow max-wait) into the wait loop when this leg actually opted
        # in — every other leg's call below is untouched.
        _is_workflow_leg = bool(
            _reap_start is not None and getattr(_reap_start.spec, "workflow", False)
        )
        _workflow_marker = (
            _reap_provider.result_marker().encode()
            if _reap_provider is not None
            else _RESULT_LINE_MARKER
        )
        _log_last_event_is_result_fn = functools.partial(
            _log_last_event_is_result, marker=_workflow_marker
        )

        # #2131: arm the per-leg spend ceiling when the coordinator sent one.
        # The meter is built here (not inside the wait loop) so the same
        # instance survives the whole run and can be re-read afterwards for
        # the reason string — it reads the log incrementally, so a full
        # re-parse never happens on any poll.
        _cost_ceiling: float | None = None
        _cost_meter = None
        if _reap_start is not None:
            _raw_ceiling = getattr(_reap_start.spec, "cost_ceiling_usd", None)
            if isinstance(_raw_ceiling, (int, float)) and _raw_ceiling > 0:
                try:
                    from coord.spend_ceiling import LiveCostMeter  # noqa: PLC0415

                    _cost_ceiling = float(_raw_ceiling)
                    _cost_meter = LiveCostMeter(log_path)
                except Exception:  # noqa: BLE001 — fail open, never break reap
                    _cost_ceiling = None
                    _cost_meter = None

        # #2638: resolve the wall-clock runtime ceiling for this leg —
        # `AssignmentSpec.runtime_ceiling_s` (an explicit per-assignment
        # override; a non-positive value there disables the ceiling for
        # THIS leg only) wins over this agent's own configured default
        # (`self.runtime_ceiling_s`, generous-but-on unless the operator set
        # it to 0/None).
        _runtime_ceiling: float | None = self.runtime_ceiling_s
        if _reap_start is not None:
            _raw_runtime_ceiling = getattr(_reap_start.spec, "runtime_ceiling_s", None)
            if isinstance(_raw_runtime_ceiling, (int, float)):
                _runtime_ceiling = (
                    float(_raw_runtime_ceiling) if _raw_runtime_ceiling > 0 else None
                )

        # Use a polling wait that handles claude-cli's well-known habit of
        # not exiting after emitting its final result event (a child of the
        # process group keeps the session alive). See #228.
        exit_code = _wait_for_proc_or_result(
            proc, log_path,
            first_output_timeout=self.first_output_timeout,
            log_has_result=(
                _log_last_event_is_result_fn if _is_workflow_leg else _log_has_result_fn
            ),
            cost_ceiling_usd=_cost_ceiling,
            read_cost_usd=_cost_meter.read if _cost_meter is not None else None,
            runtime_ceiling_s=_runtime_ceiling,
            workflow=_is_workflow_leg,
            max_wait=_REAP_MAX_WAIT_WORKFLOW if _is_workflow_leg else _REAP_MAX_WAIT,
        )
        log_fh.close()

        # #2131: turn the ceiling kill into the stable, greppable diagnostic
        # every downstream consumer keys off. Uses the meter's LAST observed
        # value rather than re-reading, so the number in the reason is
        # exactly the one the kill decision was made on.
        _spend_ceiling_reason: str | None = None
        if exit_code == SPEND_CEILING_EXIT and _cost_ceiling is not None:
            try:
                from coord.spend_ceiling import (  # noqa: PLC0415
                    format_spend_ceiling_reason,
                )

                _observed = (_cost_meter.last if _cost_meter is not None else None)
                _spend_ceiling_reason = format_spend_ceiling_reason(
                    _observed if _observed is not None else _cost_ceiling,
                    _cost_ceiling,
                    getattr(_reap_start.spec, "type", None) if _reap_start else None,
                )
            except Exception:  # noqa: BLE001 — best-effort, never break reap
                _spend_ceiling_reason = None

        # #2638: same stable-diagnostic treatment for a wall-clock runtime-
        # ceiling kill. `assignment.started_at` (stamped at spawn time with
        # `time.time()` — real wall clock) lets this report the actual
        # overshoot rather than just repeating the ceiling value.
        _runtime_ceiling_reason: str | None = None
        if exit_code == RUNTIME_CEILING_EXIT:
            try:
                _ceiling_for_reason = (
                    _runtime_ceiling
                    if _runtime_ceiling is not None
                    else _DEFAULT_RUNTIME_CEILING_S
                )
                _wall_elapsed_for_reason = _ceiling_for_reason
                if _reap_start is not None and _reap_start.started_at is not None:
                    _wall_elapsed_for_reason = max(
                        _ceiling_for_reason, time.time() - _reap_start.started_at
                    )
                _runtime_ceiling_reason = format_runtime_ceiling_reason(
                    _wall_elapsed_for_reason, _ceiling_for_reason
                )
            except Exception:  # noqa: BLE001 — best-effort, never break reap
                _runtime_ceiling_reason = None

        # #2638: host-sleep detection has no single "ceiling" value to
        # report against — the diagnostic IS the divergence itself. The wait
        # loop already wrote the exact wall/monotonic deltas it killed on
        # into the worker's own log; re-read them here rather than re-derive
        # (nothing else in `_reap`'s scope has them). Best-effort: if the
        # line can't be found/parsed for any reason, fall back to the
        # threshold itself — still distinguishable from a generic crash,
        # only less precise.
        _host_sleep_reason: str | None = None
        if exit_code == HOST_SLEEP_EXIT:
            _wall_delta_for_reason = _HOST_SLEEP_DIVERGENCE_S
            _mono_delta_for_reason = 0.0
            try:
                with open(log_path, "rb") as _f:
                    _f.seek(max(0, os.path.getsize(log_path) - 4096))
                    _tail = _f.read()
                # `-?` on both groups: an NTP backward step could in theory
                # make either delta format as negative (`f"{-1.0:.0f}"` ==
                # `"-1"`) — match it anyway rather than silently falling back
                # to the less-precise defaults below.
                _match = re.search(
                    rb"host sleep detected \(wall clock advanced (-?\d+)s vs "
                    rb"(-?\d+)s monotonic",
                    _tail,
                )
                if _match:
                    _wall_delta_for_reason = float(_match.group(1))
                    _mono_delta_for_reason = float(_match.group(2))
            except OSError:
                pass
            try:
                _host_sleep_reason = format_host_sleep_reason(
                    _wall_delta_for_reason, _mono_delta_for_reason
                )
            except Exception:  # noqa: BLE001 — best-effort, never break reap
                _host_sleep_reason = None

        # #1461: detect a usage-limit kill from the tail of the transcript.
        # Done HERE — immediately after the worker's own process has exited
        # and BEFORE any coordinator bookkeeping (push attempts, advisory
        # diagnostics, etc.) appends its own lines to the same log file —
        # so the "last line" the detector sees is genuinely the worker's own
        # last line, never a later git-error/comment the coordinator wrote.
        # Also gated on the log lacking its own terminating `result` event
        # (the same `_log_has_result_fn` used by the wait loop above) so this
        # can NEVER fire on a normal completion that merely *discusses* usage
        # limits somewhere mid-conversation (this very issue's own worker
        # transcript, for instance) — a real kill truncates before any
        # `result` line, whereas every normal DONE/ADVISORY transcript ends
        # with one.
        _usage_limit_reason: str | None = None
        if not _log_has_result_fn(log_path):
            try:
                from coord.worker_events import (  # noqa: PLC0415
                    detect_usage_limit_kill_in_log,
                    format_usage_limit_reason,
                )
                _kill = detect_usage_limit_kill_in_log(log_path)
                if _kill is not None:
                    _usage_limit_reason = format_usage_limit_reason(_kill)
                    try:
                        with open(log_path, "a", encoding="utf-8") as reopen:
                            reopen.write(
                                "# reap: usage-limit kill detected — "
                                f"{_usage_limit_reason} (#1461)\n"
                            )
                    except OSError:
                        pass
            except Exception:  # noqa: BLE001 — best-effort, never break reap
                pass

        # #1584: parse the worker's full terminal log ONCE here and share the
        # result with the claude_session_id capture further down (both used
        # to run an independent `tail_bytes=0` full-transcript parse of the
        # SAME log on every single reap — wasteful, and worth avoiding since
        # transcripts can be large). Uses the same provider resolved for the
        # wait loop above (`_reap_provider`, falling back to the plain
        # `coord.worker_events.parse_log`) so a non-default provider's own
        # log shape is honoured consistently for both consumers.
        # `WorkerSummary.is_error`/`.terminal_reason`/`.api_error_status`/
        # `.result_text` are overwritten on every `result` event a full parse
        # walks through (see `update_summary`), so `is_error` below reflects
        # only the LAST one: a worker that hit a transient error, retried
        # internally, and finished cleanly is unaffected — its final
        # `result` event carries no `is_error`. Best-effort throughout; any
        # parse failure (or a non-stream-json log) just leaves this `None`,
        # and each consumer falls back to its own pre-#1584 behaviour.
        _worker_summary = None
        if log_path:
            try:
                from coord.worker_events import is_stream_json  # noqa: PLC0415
                if is_stream_json(log_path):
                    if _reap_provider is not None:
                        _worker_summary = _reap_provider.parse_log(log_path, tail_bytes=0)
                    else:
                        from coord.worker_events import parse_log  # noqa: PLC0415
                        _worker_summary = parse_log(log_path, tail_bytes=0)
            except Exception:  # noqa: BLE001 — best-effort, never break reap
                _worker_summary = None

        # Treat `is_error: true` on that LAST `result` event as authoritative
        # — a transient upstream failure (529 Overloaded, 500, a network
        # drop) that killed the worker is NEVER `done`, whatever the
        # wrapper's own exit code says.
        _result_is_error = False
        _api_error_reason: str | None = None
        if _worker_summary is not None and _worker_summary.is_error:
            try:
                from coord.worker_events import format_api_error_reason  # noqa: PLC0415
                _result_is_error = True
                _api_error_reason = format_api_error_reason(
                    terminal_reason=_worker_summary.terminal_reason,
                    api_error_status=_worker_summary.api_error_status,
                    result_text=_worker_summary.result_text,
                )
                try:
                    with open(log_path, "a", encoding="utf-8") as reopen:
                        reopen.write(
                            "# reap: terminal API error detected — "
                            f"{_api_error_reason} (#1584)\n"
                        )
                except OSError:
                    pass
            except Exception:  # noqa: BLE001 — best-effort, never break reap
                pass

        # Capture the branch the worker left the repo on. For worktree-based
        # assignments we read from the worktree; for legacy assignments (no
        # worktree_path) we fall back to the main repo clone.
        captured_branch: str | None = None
        # #1797: set below iff the belt-and-suspenders push at the end of
        # this reap raised. Declared here (not inside the `if` that attempts
        # the push) so the status decision further down can reference it
        # unconditionally, mirroring `_zero_commit_reason`.
        _push_failure_reason: str | None = None
        with self._lock:
            assignment = self._assignments.get(assignment_id)
        if assignment is not None:
            # Determine where to read branch info from
            if assignment.worktree_path:
                check_path = Path(assignment.worktree_path)
            else:
                check_path = Path(assignment.spec.repo_path).expanduser()

            if check_path.exists():
                try:
                    head = _git(check_path, "rev-parse", "--abbrev-ref", "HEAD")
                except _GitError:
                    head = ""
                if head and head != "HEAD":
                    # `HEAD` here means detached; ignore.
                    spec_default = assignment.spec.branch
                    if spec_default is None or head != spec_default:
                        captured_branch = head

            # Best-effort push of the worktree branch.  The worker is
            # responsible for pushing per its briefing, so this is a
            # belt-and-suspenders safety net only.  We use a generous
            # timeout (60 s) but MUST NOT let a hung push block the
            # status update — so we catch both _GitError *and*
            # subprocess.TimeoutExpired and treat both as non-fatal.
            # #3975: a size-triage leg is read-only by its own system prompt
            # (`build_size_triage_briefing` forbids commits) and its branch
            # is cut fresh from the default branch's tip with zero commits
            # of its own. Pushing that branch anyway gives #3376's
            # issue-scoped `any_matching_branch_merged` fallback a
            # zero-commit `issue-N-size-triage-*` branch to mis-read as
            # "already merged" (it's an ancestor of the default branch),
            # which refuses the very Work dispatch the triage verdict just
            # unblocked. Skip the push entirely for this leg shape — there
            # is nothing of this leg's own to push, so there's nothing lost.
            _is_size_triage_leg = is_size_triage_review_target(
                getattr(assignment.spec, "review_target", None)
            )
            if assignment.worktree_path and not _is_size_triage_leg:
                wt_path = Path(assignment.worktree_path)
                # #4061: a leg that exits 0 with nothing to push (a premise
                # refusal, a `needs-decomposition` exit, an advisory audit)
                # has a branch sitting at its base's tip — pushing it anyway
                # gives #3376's `any_matching_branch_merged` guard a branch
                # that reads as "merged" (an ancestor of the default branch)
                # forever, permanently refusing every later dispatch for the
                # issue (quadraui#2539). There is nothing of this leg's own
                # to push, so skip it rather than create that residue in the
                # first place.
                #
                # #1797 carve-out: this must NOT subsume the plain "worker
                # exited 0, made 0 commits, and said nothing about why"
                # shape — that is exactly ADVISORY's own #448 territory,
                # and `test_push_failure_with_zero_commits_is_failed_not_
                # advisory` pins down that THAT shape's push must still be
                # attempted, because a real credential break looks
                # identical to "nothing to do" until the push is actually
                # tried. So this only skips when the worker's own result
                # text carries one of the structured "I concluded there is
                # genuinely nothing to do" markers `classify_zero_commit_
                # outcome`/`DELIVERABLE_ANALYSIS_LABEL` already recognise
                # elsewhere in this method (#3164/#3931/#2188) — never a
                # bare absence of commits with no stated reason, and never
                # a truncated run (`_TRUNCATION_STOP_REASONS`), which is a
                # failure shape, not a considered "nothing to do" one.
                _push_skip_reason: str | None = None
                if (wt_path.exists() and exit_code == 0
                        and assignment.spec.type in _ZERO_COMMIT_TYPES):
                    _ahead_pre_push = self._commits_ahead(
                        wt_path, assignment.spec.branch or "main"
                    )
                    if (_ahead_pre_push == 0
                            and not (_worker_summary is not None
                                      and _worker_summary.stop_reason
                                      in _TRUNCATION_STOP_REASONS)):
                        if DELIVERABLE_ANALYSIS_LABEL in (
                            assignment.spec.issue_labels or []
                        ):
                            _push_skip_reason = "0 commits ahead"
                        elif _worker_summary is not None:
                            from coord.models import (  # noqa: PLC0415
                                parse_issue_resolution,
                            )
                            from coord.worker_events import (  # noqa: PLC0415
                                classify_zero_commit_outcome,
                            )

                            _pre_push_resolution = parse_issue_resolution(
                                _worker_summary.result_text
                            ).value
                            if classify_zero_commit_outcome(
                                _worker_summary.result_text,
                                issue_resolution=_pre_push_resolution,
                            ) is not None:
                                _push_skip_reason = "0 commits ahead"

                if _push_skip_reason is not None:
                    try:
                        with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                            reopen.write(
                                f"\n# reap: push skipped — {_push_skip_reason}\n"
                            )
                    except OSError:
                        pass
                elif wt_path.exists() and exit_code == 0:
                    # #3869: a history-rewrite leg (today, only
                    # `conflict-fix`) may have rebased the branch — a plain
                    # `git push` is then always rejected non-fast-forward,
                    # because the remote still has the PRE-rebase history.
                    # Lease against the SHA `_setup_worktree` captured from
                    # `origin/<branch>` BEFORE the leg ran
                    # (`history_rewrite_lease_sha`) so this push can still
                    # move the branch, while a genuinely concurrent push by
                    # someone else since setup is still refused exactly as
                    # `--force-with-lease` intends.
                    _lease_sha = assignment.history_rewrite_lease_sha
                    _use_lease = (
                        assignment.spec.type in _HISTORY_REWRITE_TYPES
                        and _lease_sha is not None
                        and bool(head)
                        and head != "HEAD"
                    )
                    _push_args = ["push", "-u", "origin", "HEAD"]
                    if _use_lease:
                        _push_args.append(f"--force-with-lease={head}:{_lease_sha}")
                    try:
                        with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                            reopen.write("\n# reap: push starting\n")
                        _git(wt_path, *_push_args, timeout=60.0)
                        try:
                            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                                reopen.write("# reap: push completed\n")
                        except OSError:
                            pass
                    except (_GitError, subprocess.TimeoutExpired) as e:
                        # #1797: an auth-shaped failure here used to be
                        # logged and then forgotten — nothing downstream
                        # ever saw it, so a broken credential (e.g. an empty
                        # credential-helper password) silently landed on
                        # DONE whenever the worker had made real local
                        # commits, or on the generic "0 commits" ADVISORY
                        # whenever it hadn't — either way indistinguishable
                        # from "nothing to push". Only auth-shaped failures
                        # are promoted (see `_is_auth_push_failure`): this
                        # push is attempted unconditionally, including
                        # against repos with no `origin` at all (every test
                        # fixture, and any local-only deployment), and that
                        # failure mode must stay non-fatal exactly as before.
                        #
                        # #2356: an auth-shaped failure on THIS push doesn't
                        # necessarily mean the content never reached origin
                        # — a worker that hit the same broken-credential
                        # wall may have already landed the same commit via
                        # an alternate remote/protocol (#2269: an explicit
                        # SSH URL, worked around a missing HTTPS
                        # credential). Before promoting to FAILED, check
                        # whether origin already has local HEAD as an
                        # ancestor (`_remote_already_has_head` fetches — a
                        # read, which commonly still works even when the
                        # write credential just failed). Only genuinely
                        # missing content — origin behind local HEAD, or the
                        # check itself failing — is promoted, so #1797's
                        # original "nothing ever reached origin" case is
                        # unaffected.
                        #
                        # #3869: for a `_HISTORY_REWRITE_TYPES` leg, a
                        # non-fast-forward/stale-lease rejection is promoted
                        # the same way an auth-shaped one is — that leg's
                        # whole job was to move the branch, so a push that
                        # fails for either reason must not read as success.
                        # The `_remote_already_has_head` check below still
                        # applies first: if the worker already pushed its
                        # own rebase (its own `--force-with-lease`, per its
                        # briefing), THIS redundant push fails for the exact
                        # same "stale info" reason — lease sha captured at
                        # setup no longer matches — and that is correctly a
                        # non-event, not a failure.
                        _reason = str(e)
                        _suppressed_as_already_pushed = False
                        _promote = _is_auth_push_failure(_reason) or (
                            _use_lease and _is_non_fast_forward_push_failure(_reason)
                        )
                        if _promote:
                            _branch_for_check = (
                                head if head and head != "HEAD" else None
                            )
                            if _branch_for_check and _remote_already_has_head(
                                wt_path, "origin", _branch_for_check
                            ):
                                _suppressed_as_already_pushed = True
                            else:
                                _push_failure_reason = _reason
                        try:
                            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                                if _suppressed_as_already_pushed:
                                    # Deliberately NOT the generic "push
                                    # failed" line below: that line reads as
                                    # a live failure signal, which this
                                    # isn't — origin already has HEAD, so
                                    # the failed push here is a non-event
                                    # (#2356).
                                    reopen.write(
                                        "# reap: push failed but origin "
                                        "already has HEAD as an ancestor "
                                        "(pushed via another remote/"
                                        "protocol?) — treating as success "
                                        f"({_reason}) (#2356)\n"
                                    )
                                else:
                                    reopen.write(
                                        f"# reap: push failed ({_reason})\n"
                                    )
                        except OSError:
                            pass

        # #448: compute commits-ahead OUTSIDE the lock (git I/O) so the
        # advisory check doesn't stall other threads.  Only runs when
        # exit_code==0 and a worktree exists to inspect.  None → unknown
        # (git failed) → treat as non-zero to avoid false advisories.
        # _ZERO_COMMIT_TYPES (module constant) gates this on spec.type so that
        # review/smoke workers — which commit nothing by design — are
        # never falsely flagged as advisory.  #1534 widened that constant from
        # ("work",) to the full work-like set so `test-author`/`mock-author`
        # get the same downgrade; before that they could land on `done` with
        # an empty branch.
        # #2188: an issue labelled `deliverable:analysis` inverts the #448
        # reading — for it, a clean exit with 0 commits is the SUCCESS
        # condition (the deliverable is the worker's own final message, not
        # a diff), not the "worker did nothing" anomaly. Detected off
        # `assignment.spec.issue_labels` (wire field, #2188) so this works on
        # a config-free agent too — no DB or GitHub read required. Resolved
        # in the SAME `_ahead == 0` branch as the advisory check below so
        # the two can never disagree about what "0 commits" means for this
        # assignment.
        _analysis_deliverable = False
        _zero_commit_reason: str | None = None
        # #2234: set alongside (never together with) `_zero_commit_reason` —
        # both are decided in the SAME `_ahead == 0` branch below so the two
        # readings of "0 commits" can never disagree about which one applies
        # to this assignment.
        _policy_refusal_reason: str | None = None
        # #3164/#3931: the PREMISE sibling of `_policy_refusal_reason` — see
        # `coord.worker_events.classify_zero_commit_outcome` (which now
        # decides `_refusal_kind` below; it folds in the #3931 `WORK_
        # OUTCOME:` marker ahead of `classify_zero_commit_refusal`'s own
        # premise/policy prose heuristics) and `REFUSED_PREMISE`'s module-
        # level docstring. Mutually exclusive with the other three refusal
        # reasons by construction (the classifier returns exactly one of
        # "already_done"/"needs_decomposition"/"premise"/"policy"/`None`),
        # decided in the same `_ahead == 0` branch below.
        _premise_refusal_reason: str | None = None
        # #3931: the THIRD sibling — see `NEEDS_DECOMPOSITION`'s module-level
        # docstring. Mutually exclusive with the other two refusal reasons by
        # construction (`classify_zero_commit_outcome` returns exactly one of
        # "already_done"/"needs_decomposition"/"premise"/"policy"/`None`),
        # decided in the same `_ahead == 0` branch below.
        _needs_decomposition_reason: str | None = None
        # #4396: the worker's own final message is a bare, uncaught
        # exception traceback (`coord.worker_events.
        # looks_like_bare_crash_traceback`) — the worker's own setup/tooling
        # crashed before any genuine investigation happened, so none of
        # `_premise_refusal_reason`/`_policy_refusal_reason`/
        # `_needs_decomposition_reason` may fire off incidental word overlap
        # with the traceback text. Maps to FAILED below (an ordinary,
        # retry-eligible outcome), never one of the "no attempt spent"
        # parks — a transient/environmental crash is not evidence the
        # dispatched work was refused.
        _crash_reason: str | None = None
        # #2316: checked FIRST in the `_ahead == 0` branch below, ahead of
        # `_analysis_deliverable`/`_policy_refusal_reason`/
        # `_premise_refusal_reason`/`_needs_decomposition_reason`/
        # `_crash_reason`/`_zero_commit_reason` — a truncated run's
        # `result_text` is whatever the model managed to emit before the
        # ceiling cut it off, not a considered final message, so it must not
        # be read as a positive "deliverable" or "refusal" signal just
        # because it happens to match one.
        _truncation_reason: str | None = None
        if (exit_code == 0 and assignment is not None
                and assignment.worktree_path
                and assignment.spec.type in _ZERO_COMMIT_TYPES):
            _wt_advisory = Path(assignment.worktree_path)
            if _wt_advisory.exists():
                _base = assignment.spec.branch or "main"
                _ahead = self._commits_ahead(_wt_advisory, _base)
                if _ahead == 0:
                    # #3164/#3931: computed ONCE, unconditionally, so every
                    # branch below can read it without re-parsing
                    # `result_text` or risking a short-circuited walrus
                    # leaving it unbound in the `_worker_summary is None`
                    # case. `_issue_resolution_value` feeds
                    # `classify_zero_commit_outcome`'s item-3 fallback ("a
                    # worker reporting ISSUE_RESOLUTION: investigation with 0
                    # commits also counts as needs_decomposition unless
                    # another marker says otherwise") — parsed here, not in
                    # `coord.worker_events`, since that marker's home is
                    # `coord.models`.
                    from coord.models import parse_issue_resolution  # noqa: PLC0415
                    from coord.worker_events import (  # noqa: PLC0415
                        classify_zero_commit_outcome,
                    )
                    _issue_resolution_value = (
                        parse_issue_resolution(_worker_summary.result_text).value
                        if _worker_summary is not None else None
                    )
                    _refusal_kind = (
                        classify_zero_commit_outcome(
                            _worker_summary.result_text,
                            issue_resolution=_issue_resolution_value,
                        )
                        if _worker_summary is not None else None
                    )
                    if (_worker_summary is not None
                            and _worker_summary.stop_reason in _TRUNCATION_STOP_REASONS):
                        # #2316: the model was guillotined by its own
                        # output-token ceiling before it could act — exit
                        # code 0 here is what a truncated run looks like, NOT
                        # evidence of a clean "nothing to do" finish. Must be
                        # re-driven, not parked in the advisory bucket
                        # nobody re-drives (space-invaders#1).
                        _truncation_reason = _format_truncation_reason(
                            _worker_summary.stop_reason, assignment.spec.provider
                        )
                        try:
                            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                                reopen.write(
                                    "# reap: truncated — 0 commits ahead of "
                                    f"{_base}; stop_reason="
                                    f"{_worker_summary.stop_reason!r}, status "
                                    "set to failed (#2316)\n"
                                )
                        except OSError:
                            pass
                    elif _refusal_kind == "crash":
                        # #4396: the worker's own final message is a bare,
                        # uncaught exception traceback — its own setup/tool
                        # invocation crashed (e.g. a transient network
                        # failure reaching the board service) before any
                        # genuine investigation happened. Checked ahead of
                        # the premise/policy/needs_decomposition branches
                        # below for the same reason truncation is checked
                        # first: a crash report can overlap one of those
                        # marker lists purely incidentally, and must never
                        # be mistaken for an investigated, refused
                        # conclusion — that would park the row behind the
                        # heavier `clear-refusal` recovery path instead of
                        # an ordinary, retry-eligible failure.
                        _crash_reason = _worker_summary.result_text or (
                            "worker's final message is an unhandled "
                            "exception traceback, not an investigated "
                            "conclusion"
                        )
                        try:
                            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                                reopen.write(
                                    "# reap: crash — 0 commits ahead of "
                                    f"{_base}; worker's final message is a "
                                    "bare, unhandled exception traceback "
                                    "with no investigation content, status "
                                    "set to failed (#4396)\n"
                                )
                        except OSError:
                            pass
                    elif DELIVERABLE_ANALYSIS_LABEL in (assignment.spec.issue_labels or []):
                        _analysis_deliverable = True
                        try:
                            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                                reopen.write(
                                    "# reap: analysis deliverable — 0 commits "
                                    f"ahead of {_base}; issue labelled "
                                    f"{DELIVERABLE_ANALYSIS_LABEL!r}, status "
                                    "set to done (#2188)\n"
                                )
                        except OSError:
                            pass
                    elif _refusal_kind in ("premise", "already_done"):
                        # #3164: the worker investigated and found the
                        # ISSUE'S OWN PREMISE false or its stated prerequisite
                        # unmet — no rule was involved, there is simply
                        # nothing correct to build (yet). Distinct from
                        # REFUSED_POLICY below: the operator remedy differs
                        # in kind (re-scope/close + audit dependents' after=
                        # edges, not a title retarget) — see REFUSED_PREMISE's
                        # module-level docstring. Like a policy refusal,
                        # retrying reproduces the identical, correct outcome,
                        # so it must not consume the queue's attempt budget.
                        #
                        # #3931: `"already_done"` — the worker's own `WORK_
                        # OUTCOME: already-done` marker, or the #3923 prose
                        # heuristic it now overrides when both are present —
                        # rides this SAME branch. It is the narrower #3926
                        # shape of a premise refusal (the requested behaviour
                        # already exists, so the issue's own IMPLICIT premise
                        # is what's refuted), not a different status: the
                        # operator remedy is identical either way.
                        _premise_refusal_reason = _worker_summary.result_text or (
                            "worker investigated and found the issue's "
                            "premise false or its prerequisite unmet"
                        )
                        try:
                            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                                reopen.write(
                                    "# reap: refused_premise — 0 commits ahead "
                                    f"of {_base}; worker's final message "
                                    "reports an investigated, refuted issue "
                                    "premise, status set to refused_premise "
                                    f"(#3164{', already-done #3931' if _refusal_kind == 'already_done' else ''})\n"
                                )
                        except OSError:
                            pass
                    elif _refusal_kind == "needs_decomposition":
                        # #3931: the worker's own `WORK_OUTCOME: needs-
                        # decomposition` marker, or an `ISSUE_RESOLUTION:
                        # investigation` verdict with no other marker
                        # present — the #3922 shape: the issue is too large
                        # for one leg, and a relaunch would only re-propose
                        # the same split a first leg already found. Terminal
                        # after this one leg, no attempt spent — see
                        # NEEDS_DECOMPOSITION's module-level docstring.
                        _needs_decomposition_reason = _worker_summary.result_text or (
                            "worker concluded the issue needs epic "
                            "decomposition"
                        )
                        try:
                            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                                reopen.write(
                                    "# reap: needs_decomposition — 0 commits "
                                    f"ahead of {_base}; worker's final message "
                                    "reports the issue needs epic "
                                    "decomposition, status set to "
                                    "needs_decomposition (#3931)\n"
                                )
                        except OSError:
                            pass
                    elif _refusal_kind == "policy":
                        # #2234: the worker's own final message cites a
                        # standing repo-rule prohibition as the reason it
                        # stopped — the #2195 shape. Distinct from the
                        # ADVISORY fallback below: retrying this assignment
                        # cannot change a rule that isn't going anywhere, so
                        # it must not consume the queue's attempt budget or
                        # land in the same bucket as a genuinely stuck
                        # worker.
                        _policy_refusal_reason = _worker_summary.result_text or (
                            "worker cited a standing repo-rule prohibition"
                        )
                        try:
                            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                                reopen.write(
                                    "# reap: refused_policy — 0 commits ahead "
                                    f"of {_base}; worker's final message cites "
                                    "a standing repo-rule prohibition, status "
                                    "set to refused_policy (#2234)\n"
                                )
                        except OSError:
                            pass
                    else:
                        _zero_commit_reason = (
                            "worker exited cleanly but pushed 0 commits"
                        )
                        try:
                            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                                reopen.write(
                                    "# reap: advisory — 0 commits ahead of "
                                    f"{_base}; status set to advisory\n"
                                )
                        except OSError:
                            pass

        # This block MUST always run regardless of push outcome so that
        # the assignment transitions out of 'running'.
        try:
            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                reopen.write("# reap: updating status\n")
        except (OSError, AttributeError):
            pass

        with self._lock:
            assignment = self._assignments.get(assignment_id)
            if assignment is None:
                return
            assignment.exit_code = exit_code
            assignment.finished_at = time.time()
            if captured_branch is not None:
                assignment.branch = captured_branch
            # Cancel sets status before this runs; respect it.
            if assignment.status == RUNNING:
                if exit_code == 0:
                    if _usage_limit_reason is not None:
                        # #1534: a worker killed by the account's Claude
                        # session/weekly usage limit is NEVER `done`, whatever
                        # its exit code says.  The transcript ends mid-task
                        # ("You've hit your session limit · resets <time>") and
                        # the wrapper can still exit 0 — that combination used
                        # to record a clean, unmarked completion, which every
                        # downstream gate then read as "the work is finished".
                        # FAILED (not ADVISORY) because per #1461 a usage-limit
                        # kill is the one terminal state known safe to
                        # re-dispatch unchanged once the window resets, whereas
                        # ADVISORY means "a human needs to look at this".
                        assignment.status = FAILED
                    elif _result_is_error:
                        # #1584: `is_error: true` on the transcript's LAST
                        # `result` event is authoritative, even on a clean
                        # exit_code — a transient upstream failure (529/500/a
                        # network drop) that killed the worker at turn 1
                        # used to fall through to the `else: DONE` below,
                        # silently recording a $0.03, zero-work session as a
                        # clean success. Checked BEFORE the zero-commit
                        # advisory downgrade: a real error is worse than "no
                        # commits", not merely equivalent to it.
                        assignment.status = FAILED
                    elif _push_failure_reason is not None:
                        # #1797: the belt-and-suspenders push raised an
                        # auth-shaped error (see `_is_auth_push_failure`).
                        # Checked BEFORE the zero-commit advisory downgrade
                        # and takes priority over it: a push failure is a
                        # distinct, worse outcome than "nothing to push"
                        # even when the worktree also happens to be 0
                        # commits ahead (a broken credential fails the push
                        # regardless of commit count — see the #1797
                        # evidence, where both conditions were true at once
                        # and the advisory message alone made the auth break
                        # invisible). FAILED, not ADVISORY: work may exist
                        # locally in the worktree that never reached origin
                        # — that needs a human/retry, not a "nothing to do"
                        # shrug.
                        assignment.status = FAILED
                        assignment.push_failure_reason = _push_failure_reason
                    elif _truncation_reason is not None:
                        # #2316: the worker's own output-token ceiling cut it
                        # off before it committed anything — checked BEFORE
                        # `_crash_reason`/`_policy_refusal_reason`/
                        # `_premise_refusal_reason`/
                        # `_needs_decomposition_reason`/`_zero_commit_reason`
                        # (the `_reap` computation above already guarantees
                        # they're all mutually exclusive;
                        # kept parallel here for readability). FAILED, not
                        # ADVISORY: exit_code==0 is not evidence of a clean
                        # finish for a truncated run, and nobody re-drives an
                        # advisory. `error` is set too (not just
                        # `truncation_reason`) so the existing generic
                        # `entry.get("error")` fallback in `coord.notify`'s
                        # FAILED comment arms carries this text without
                        # needing its own dedicated wiring.
                        assignment.status = FAILED
                        assignment.truncation_reason = _truncation_reason
                        assignment.error = _truncation_reason
                    elif _crash_reason is not None:
                        # #4396: the worker's final message is a bare,
                        # unhandled exception traceback — checked BEFORE
                        # `_premise_refusal_reason`/`_policy_refusal_reason`/
                        # `_needs_decomposition_reason` (the `_reap`
                        # computation above already guarantees these are
                        # mutually exclusive; kept parallel here for
                        # readability). FAILED, not REFUSED_PREMISE/
                        # REFUSED_POLICY/NEEDS_DECOMPOSITION: a crash during
                        # the worker's own setup is a transient/
                        # environmental dispatch failure, eligible for an
                        # ordinary retry — not an investigated, permanent
                        # refusal that would park the row behind `clear-
                        # refusal`.
                        assignment.status = FAILED
                        assignment.error = _crash_reason
                    elif _premise_refusal_reason is not None:
                        # #3164: clean exit, no commits, and the worker's own
                        # final message reports an investigated, refuted
                        # issue premise — a distinct, permanent shape of "0
                        # commits" from REFUSED_POLICY below (see
                        # REFUSED_PREMISE's module docstring for why the
                        # operator remedy differs). Checked BEFORE
                        # `_policy_refusal_reason`/`_zero_commit_reason` (all
                        # three are mutually exclusive by construction — see
                        # the `_reap` computation above — so the order is
                        # never actually load-bearing, kept parallel for
                        # readability).
                        assignment.status = REFUSED_PREMISE
                        assignment.premise_refusal_reason = _premise_refusal_reason
                    elif _needs_decomposition_reason is not None:
                        # #3931: clean exit, no commits, and the worker's own
                        # final message (or `WORK_OUTCOME`/`ISSUE_RESOLUTION`
                        # marker) reports the issue needs epic decomposition
                        # — terminal after this one leg, see
                        # NEEDS_DECOMPOSITION's module docstring. Checked
                        # alongside the other refusal reasons (all mutually
                        # exclusive by construction — see the `_reap`
                        # computation above).
                        assignment.status = NEEDS_DECOMPOSITION
                        assignment.needs_decomposition_reason = (
                            _needs_decomposition_reason
                        )
                    elif _policy_refusal_reason is not None:
                        # #2234: clean exit, no commits, and the worker's own
                        # final message cites a standing repo-rule
                        # prohibition — a distinct, permanent shape of "0
                        # commits", not the generic #448 ADVISORY. Checked
                        # BEFORE `_zero_commit_reason` (the two are mutually
                        # exclusive by construction — see the `_reap`
                        # computation above — so the order is never actually
                        # load-bearing, kept parallel to it for readability).
                        assignment.status = REFUSED_POLICY
                        assignment.policy_refusal_reason = _policy_refusal_reason
                    elif _zero_commit_reason is not None:
                        # #448: clean exit but no commits → advisory, not done.
                        assignment.status = ADVISORY
                        assignment.zero_commit_reason = _zero_commit_reason
                    else:
                        assignment.status = DONE
                        if _analysis_deliverable:
                            # #2188: 0 commits on a `deliverable:analysis`
                            # issue is the success shape — capture the
                            # worker's own final message (already parsed
                            # into `_worker_summary` above) so the
                            # coordinator can post the actual deliverable to
                            # the issue instead of a bare "complete" comment.
                            # Best-effort: a non-stream-json log (or one with
                            # no terminal `result` event) just leaves
                            # `result_text` `None` — the assignment is still
                            # correctly `done`, only the auto-posted prose is
                            # missing, same degradation as every other
                            # best-effort log parse in this function.
                            assignment.analysis_deliverable = True
                            if _worker_summary is not None and _worker_summary.result_text:
                                assignment.result_text = _worker_summary.result_text
                else:
                    assignment.status = FAILED
                # #1461: only ever attaches to a FAILED/ADVISORY transition —
                # the branch above now guarantees that whenever
                # `_usage_limit_reason` is set, so this is belt-and-braces.
                if (_usage_limit_reason is not None
                        and assignment.status in (FAILED, ADVISORY)):
                    assignment.usage_limit_reason = _usage_limit_reason
                # #1584: only ever attaches to a FAILED transition. A non-zero
                # exit_code with `_result_is_error` also lands here (the
                # `else: assignment.status = FAILED` above), so this is
                # checked independently of which branch set FAILED.
                if _result_is_error and assignment.status == FAILED:
                    assignment.api_error_reason = _api_error_reason
                # #2131: only ever attaches to a FAILED transition —
                # `SPEND_CEILING_EXIT` is non-zero, so the `else` above has
                # already set FAILED whenever `_spend_ceiling_reason` is set.
                # Guarded anyway so a `POST /cancel` that raced the kill (and
                # set CANCELLED before this block ran) is never relabelled.
                if _spend_ceiling_reason is not None and assignment.status == FAILED:
                    assignment.spend_ceiling_reason = _spend_ceiling_reason
                # #2638: same belt-and-braces guard — `RUNTIME_CEILING_EXIT`/
                # `HOST_SLEEP_EXIT` are both non-zero, so the `else` above
                # has already set FAILED whenever either reason is set;
                # re-checked here only so a race with `POST /cancel` is
                # never relabelled.
                if _runtime_ceiling_reason is not None and assignment.status == FAILED:
                    assignment.runtime_ceiling_reason = _runtime_ceiling_reason
                if _host_sleep_reason is not None and assignment.status == FAILED:
                    assignment.host_sleep_reason = _host_sleep_reason
            self._processes.pop(assignment_id, None)

        # #315/#324: parse the log for the worker's claude session_id (from the
        # `system.init` event emitted by `claude -p --output-format stream-json`).
        # Done OUTSIDE the lock so the log parse (I/O + JSON) doesn't stall
        # other threads; the field write is the only mutation, and assignment
        # objects are only dropped under the lock so the reference is safe.
        # #324: route through provider.parse_log() when a provider is registered
        # so future providers can customise log parsing.  ClaudeProvider delegates
        # to coord.worker_events.parse_log — byte-identical to the old path.
        # #1584: reuse `_worker_summary` (parsed once, above) instead of
        # parsing the same full transcript a second time — it was built from
        # `log_path`, which is this same assignment's log for the run just
        # reaped, via the identical provider-resolution rule. Only re-parses
        # (the pre-#1584 behaviour) when that parse is unavailable — e.g. a
        # non-stream-json log, or a parse failure best-effort-swallowed above
        # — so this never becomes LESS reliable than before, only less
        # redundant on the common path.
        if assignment is not None and assignment.claude_session_id is None:
            try:
                summary = _worker_summary
                if summary is None:
                    from coord.worker_events import is_stream_json  # noqa: PLC0415
                    lp = assignment.log_path
                    if lp and is_stream_json(lp):
                        # #1796: reuse `_reap_provider` — resolved once,
                        # above, from this SAME assignment's spec (local
                        # registry → wire-carried provider_def → best-effort
                        # None) — instead of re-deriving it from
                        # `self._providers` alone, which would miss a
                        # config-free agent's wire-resolved provider.
                        if _reap_provider is not None:
                            summary = _reap_provider.parse_log(lp, tail_bytes=0)
                        else:
                            from coord.worker_events import parse_log  # noqa: PLC0415
                            summary = parse_log(lp, tail_bytes=0)
                if summary is not None and summary.session_id:
                    assignment.claude_session_id = summary.session_id
            except Exception:  # noqa: BLE001
                pass  # best-effort; a missing session_id just means chat-continue will refuse

        self._persist()
        try:
            with open(assignment.log_path, "a", encoding="utf-8") as reopen:
                final_status = assignment.status if assignment else "unknown"
                # #2212: log a plain `graphify_invocations=N` counter alongside
                # the existing reap line — this is the measurable half of the
                # graph-first navigation rule (see WORKER_SYSTEM_PROMPT and
                # `_count_graphify_invocations`). `_worker_summary` is `None`
                # for a non-stream-json log or a parse failure; counting 0 in
                # that case is the honest answer, not a lie — best-effort like
                # everything else in this function.
                _graphify_invocations = _count_graphify_invocations(
                    _worker_summary.bash_commands if _worker_summary is not None else []
                )
                # #2236: the count alone can't separate "didn't try" from
                # "couldn't try" (no graph in this worktree — the prompt's own
                # escape hatch fires silently) or from "tried, got nothing".
                # `graph_present` answers the first; the per-query lines below
                # answer the second. Read while the worktree still exists —
                # `_cleanup_worktree` runs further down this same function.
                _graph_present = _worktree_graph_present(
                    getattr(assignment, "worktree_path", None) if assignment else None,
                    getattr(assignment.spec, "repo_path", None) if assignment else None,
                )
                reopen.write(
                    f"# reap: done (exit_code={exit_code} status={final_status} "
                    f"graphify_invocations={_graphify_invocations} "
                    f"graph_present={int(_graph_present)})\n"
                )
                reopen.writelines(
                    _format_graphify_query_lines(
                        _worker_summary.graphify_queries
                        if _worker_summary is not None
                        else []
                    )
                )
        except (OSError, AttributeError):
            pass

        # #4166: run the repo's declared `precheck` against what the worker
        # actually pushed, and bounce a failure back into its own session —
        # here, because this is the only point where the session id has been
        # captured (just above) and the worktree still exists (`_cleanup_
        # worktree` runs below). Wrapped: a precheck is a diagnostic, and
        # must never be able to abort a reap mid-way and leak the worktree.
        if assignment is not None:
            try:
                self._run_post_session_precheck(assignment)
            except Exception:  # noqa: BLE001 — never break the reap
                _log.exception(
                    "post-session precheck %s: raised; continuing teardown",
                    assignment_id,
                )

        # #305: stash artifacts BEFORE removing the worktree so the compiled
        # outputs survive cleanup.  Only runs for DONE assignments (workers
        # that exited cleanly) with configured artifact_paths for this repo.
        # #1323/#1357: capture unmatched globs so we can record a per-glob
        # diagnostic (see below — it no longer changes status, see #1357).
        _stash_unmatched: list[str] = []
        if assignment is not None:
            _stash_unmatched = self._stash_artifacts(assignment)

        # #1357 (revert of the #1323 downgrade): a configured artifact_paths
        # glob matching 0 files is NOT evidence the work is bad. Most work in
        # this repo is unrelated to any single glob — e.g. claude-coordinator's
        # only glob is the Rust `tui/target/debug/coord-tui` binary, which
        # every Python-only change is guaranteed to miss — so #1323's blanket
        # DONE -> ADVISORY downgrade false-failed the overwhelming majority of
        # headless work assignments in this repo (real commits, exit 0,
        # pushed branch, all reported Red).
        #
        # Record the unmatched glob(s) as a diagnostic ONLY: it never mutates
        # `status` or `zero_commit_reason` (a stash miss is not a commit
        # count). `coord pull-artifact`'s 404 path already has its own
        # ground-truth reason (`artifact_absence_reason`); this field just
        # lets a human — or a future Test-stage message — say "no stashed
        # artifact for this glob, rebuilding from source" without digging
        # through the raw worker log. Still gated on _ADVISORY_TYPES so
        # review/smoke/test/merge/conflict-fix assignments, which routinely
        # finish DONE without reproducing every glob, don't get a spurious
        # diagnostic either.
        if (
            _stash_unmatched
            and assignment is not None
            and assignment.spec.type in _ADVISORY_TYPES
        ):
            _missed_str = ", ".join(repr(g) for g in _stash_unmatched)
            _stash_diag_reason = (
                f"stash: 0 files matched "
                + (repr(_stash_unmatched[0]) if len(_stash_unmatched) == 1
                   else f"{len(_stash_unmatched)} glob(s): {_missed_str}")
            )
            with self._lock:
                _sa = self._assignments.get(assignment_id)
                if _sa is not None:
                    _sa.stash_unmatched_globs = list(_stash_unmatched)
            self._persist()
            try:
                with open(assignment.log_path, "a", encoding="utf-8") as _lf:
                    _lf.write(
                        f"# reap: stash diagnostic — {_stash_diag_reason}; "
                        "status left unchanged (see #1357)\n"
                    )
            except (OSError, AttributeError):
                pass

        # Clean up worktree AFTER updating status
        if assignment is not None:
            self._cleanup_worktree(assignment)

        # #2552: `_cleanup_worktree` above may have just rescued a dirty
        # worktree into a WIP commit and pushed it (`_rescue_uncommitted_
        # work`) — AFTER the "0 commits ahead" status decision earlier in
        # this method already ran. That decision (ADVISORY's `zero_commit_
        # reason`, REFUSED_POLICY's `policy_refusal_reason`, or #3164's
        # REFUSED_PREMISE `premise_refusal_reason`) was computed from a
        # branch that was genuinely empty at the moment of judgement; a
        # rescue that landed a real, pushed commit on it makes the verdict
        # stale by construction — reporting "nothing was authored" about a
        # branch that, four log lines later, carries the worker's actual
        # output. Recompute from `repo_path` (not the worktree, which may
        # already be gone) whether the rescue's push actually reached
        # origin, and correct the status when it did. Only ADVISORY/
        # REFUSED_POLICY/REFUSED_PREMISE/NEEDS_DECOMPOSITION are ever
        # reachable here (all four are set exclusively in the `_ahead == 0`
        # branch above, itself gated on `spec.type in _ZERO_COMMIT_TYPES`) —
        # DONE, FAILED-for-other-reasons, CANCELLED etc. are untouched.
        if (
            assignment is not None
            and assignment.status in (
                ADVISORY, REFUSED_POLICY, REFUSED_PREMISE, NEEDS_DECOMPOSITION,
            )
            and assignment.dirty_worktree_reason is not None
        ):
            _rescue_branch = assignment.branch or assignment.spec.target_branch
            if _rescue_branch:
                _rescue_repo_path = Path(assignment.spec.repo_path).expanduser()
                _rescue_base = assignment.spec.branch or "main"
                _post_ahead = _pushed_commits_ahead(
                    _rescue_repo_path, _rescue_base, _rescue_branch
                )
                if _post_ahead is not None and _post_ahead > 0:
                    _prior_status = assignment.status
                    with self._lock:
                        _live = self._assignments.get(assignment_id)
                        if _live is not None and _live.status == _prior_status:
                            _live.status = DONE
                        if assignment is not _live:
                            assignment.status = DONE
                    self._persist()
                    self._log_line(
                        assignment,
                        "# reap: post-cleanup recheck — "
                        f"{_post_ahead} commit(s) pushed to origin/"
                        f"{_rescue_branch} ahead of {_rescue_base} after "
                        f"rescue (was {_prior_status!r}); status corrected "
                        "to done (#2552)",
                    )

    def _prune_completed_history(self) -> None:
        """Drop oldest terminal assignments over _COMPLETED_HISTORY_CAP (#452).

        Caller must hold self._lock (or call from __init__ before threads
        start).  Active (pending/running) assignments are never pruned.

        #1424: also drops the pruned ids' `_cleanup_locks` and
        `_reap_complete` entries, so neither per-assignment dict grows
        unbounded over a long-running agent's lifetime. Skips any lock
        still held — pruning can race with `_cleanup_worktree` if a
        `_reap`/`cancel()` teardown is mid-flight for an old id — leaving it
        for the next prune pass rather than risk dropping a lock a thread is
        currently using for mutual exclusion. The reap-completion event has
        no "still in use" check (an `Event` can't report waiters) but by the
        time an id is old enough to be pruned its reap thread has long since
        finished and set it, so dropping it is safe.
        """
        terminal = [
            a for a in self._assignments.values()
            if a.status not in (PENDING, RUNNING)
        ]
        if len(terminal) > _COMPLETED_HISTORY_CAP:
            terminal.sort(
                key=lambda a: (
                    a.finished_at if a.finished_at is not None
                    else a.started_at if a.started_at is not None
                    else 0.0
                ),
                reverse=True,
            )
            for old in terminal[_COMPLETED_HISTORY_CAP:]:
                self._assignments.pop(old.id, None)
                lock = self._cleanup_locks.get(old.id)
                if lock is not None and not lock.locked():
                    self._cleanup_locks.pop(old.id, None)
                self._reap_complete.pop(old.id, None)

    def _prune_terminal_advisory(self) -> None:
        """Drop ADVISORY assignments whose work is already terminal on GitHub (#1492).

        #1472 added a render-time filter in `coord status`
        (`_live_advisory_entries`) that *hides* an advisory entry once
        GitHub shows the issue closed or the PR merged — but the agent
        itself never stopped *serving* that entry, so every other consumer
        of the completed-assignment map (the dashboard API, the TUI, any
        future client) has to reimplement the same filter or keep showing a
        stale "UNVERIFIED — review it" nag forever. `_prune_completed_history`
        above only drops terminal entries by *count*
        (`_COMPLETED_HISTORY_CAP`), never by GitHub outcome, so a settled
        advisory can sit well within the cap and keep being served
        indefinitely.

        This is the shared-seam fix: once the agent itself confirms an
        advisory entry's work is terminal, it drops the entry from its own
        state, so nothing downstream — present or future — ever has to
        check again. `coord status`'s render-time filter stays in place as a
        fail-open backstop for entries served by an agent that predates this
        method.

        Rate-limited to once per `_ADVISORY_TERMINAL_CHECK_COOLDOWN_S` via
        `self._last_advisory_terminal_check` — this runs from the `/status`
        hot path (`list_assignments`), so an unthrottled check would put a
        `gh` round-trip per distinct (repo, issue, branch) on every poll,
        exactly the "fail-open cost" #1472 already accepted once in
        `coord status`'s render-time filter.

        Best-effort and fail-open throughout, mirroring
        `github_ops.work_is_terminal`'s own convention: a missing/unreadable
        checkout, an unresolvable (non-GitHub, or gone) `origin` remote, or a
        `gh` failure all just leave the entry in place for the next pass —
        never treated as evidence the work is or isn't done.
        """
        now = time.time()
        with self._lock:
            if (
                now - self._last_advisory_terminal_check
                < _ADVISORY_TERMINAL_CHECK_COOLDOWN_S
            ):
                return
            self._last_advisory_terminal_check = now
            # #2234/#3164/#3931: REFUSED_POLICY/REFUSED_PREMISE/
            # NEEDS_DECOMPOSITION join ADVISORY here for the same reason —
            # all four are terminal, zero-commit statuses the agent would
            # otherwise keep serving indefinitely from its own `/status` feed
            # once GitHub confirms the work is done, forcing every downstream
            # consumer (dashboard, TUI, any future client) to reimplement the
            # same GitHub-terminality filter this method exists to spare
            # them.
            candidates = [
                a for a in self._assignments.values()
                if a.status in (
                    ADVISORY, REFUSED_POLICY, REFUSED_PREMISE, NEEDS_DECOMPOSITION,
                )
            ]
        if not candidates:
            return

        from coord import github_ops  # noqa: PLC0415
        from coord.models import trust_issue_closed_for  # noqa: PLC0415

        terminal_cache: dict = {}
        slug_cache: dict[str, str | None] = {}
        terminal_ids: list[str] = []
        for a in candidates:
            repo_path = a.spec.repo_path
            if repo_path not in slug_cache:
                slug_cache[repo_path] = _infer_repo_github_slug(repo_path)
            repo_github = slug_cache[repo_path]
            if not repo_github:
                continue
            try:
                # #2639: trust_issue_closed_for(a.spec.type) — an
                # ADVISORY/REFUSED_POLICY row for a test-author/mock-author
                # spec carries the milestone tracking issue in
                # issue_number, not its own deliverable, so a closed
                # tracking epic must not read as "this row is terminal"
                # here either.
                terminal = github_ops.work_is_terminal(
                    repo_github, a.spec.issue_number, a.branch,
                    cache=terminal_cache,
                    trust_issue_closed=trust_issue_closed_for(a.spec.type),
                )
            except Exception:  # noqa: BLE001 — fail-open, never crash /status
                terminal = False
            if terminal:
                terminal_ids.append(a.id)

        if not terminal_ids:
            return

        with self._lock:
            for aid in terminal_ids:
                self._assignments.pop(aid, None)
                lock = self._cleanup_locks.get(aid)
                if lock is not None and not lock.locked():
                    self._cleanup_locks.pop(aid, None)
                self._reap_complete.pop(aid, None)
        self._persist()

    def _prune_superseded_advisory(self) -> None:
        """Drop ADVISORY assignments superseded by a later DONE retry (#1468).

        `_prune_terminal_advisory` above clears an advisory once the work
        goes terminal **on GitHub** (issue closed / PR merged) — but that's
        a post-merge signal. #1468's rescued-WIP-commit chain exposes a gap
        strictly earlier than that: assignment A dies mid-flight, its
        uncommitted work gets rescued into a WIP commit and the assignment
        lands on ADVISORY ("UNVERIFIED — review before merging"); assignment
        B is then dispatched for the *same issue*, reimplements cleanly, and
        reaches DONE. Nothing on GitHub has closed or merged yet — the PR is
        sitting there waiting for review/merge — so `_prune_terminal_advisory`
        leaves A's advisory in place, still reading as a live warning against
        exactly the branch B just finished.

        Matches on ``(repo_name, issue_number)`` rather than branch, since a
        retry may deliberately use a *different* branch (e.g.
        ``fresh_branch``) than the assignment it supersedes — the rescue
        banner is scoped to the issue, not to one branch name.

        "Later" is determined by position in ``self._assignments``, which
        (being a plain dict) preserves insertion order and is only ever
        appended to at dispatch time (see ``assign()``) — never reordered or
        re-inserted. So a later dict position is unambiguously a later
        dispatch on this agent, with no wall-clock or cross-machine
        assumption required. Unlike `_prune_terminal_advisory` this makes no
        GitHub round-trip (pure in-memory comparison), so it needs no rate
        limiting and can run on every `/status` poll.
        """
        with self._lock:
            ordered = list(self._assignments.values())
            superseded_ids: list[str] = []
            for i, a in enumerate(ordered):
                # #2234/#3164/#3931: REFUSED_POLICY/REFUSED_PREMISE/
                # NEEDS_DECOMPOSITION join ADVISORY here too — a refusal for
                # issue X can be superseded the same way an advisory can
                # (e.g. the coordinator re-scopes the issue so a later
                # dispatch's deliverable is no longer coordinator-only, or a
                # later dispatch lands once the premise it refuted has since
                # become true, or the proposed decomposition was filed and a
                # later dispatch targets one of the resulting slices). Same
                # in-memory comparison, same root cause as
                # `_prune_terminal_advisory` above.
                if a.status not in (
                    ADVISORY, REFUSED_POLICY, REFUSED_PREMISE, NEEDS_DECOMPOSITION,
                ):
                    continue
                key = (a.spec.repo_name, a.spec.issue_number)
                for later in ordered[i + 1 :]:
                    if (
                        later.status == DONE
                        and (later.spec.repo_name, later.spec.issue_number) == key
                    ):
                        superseded_ids.append(a.id)
                        break

            if not superseded_ids:
                return

            for aid in superseded_ids:
                self._assignments.pop(aid, None)
                lock = self._cleanup_locks.get(aid)
                if lock is not None and not lock.locked():
                    self._cleanup_locks.pop(aid, None)
                self._reap_complete.pop(aid, None)
        self._persist()

    def _persist(self) -> None:
        with self._lock:
            # Cap terminal assignments to keep both in-memory state and the
            # persisted file bounded (#452).  Active (pending/running)
            # assignments are never touched so in-flight work is safe.
            self._prune_completed_history()
            data = {
                "machine": self.machine_name,
                "capabilities": self.capabilities,
                "repos": self.repos,
                # #715: to_status_dict() strips spec.briefing/system_prompt
                # from terminal entries so agent_state.json can't refill back
                # up to the multi-hundred-KB sizes that caused this issue —
                # even if a future change relaxes _COMPLETED_HISTORY_CAP.
                "assignments": [a.to_status_dict() for a in self._assignments.values()],
            }
        # #1421: _persist() is called from many worker/monitor threads with
        # only the snapshot above under self._lock — the file write itself
        # happens unlocked so concurrent persists can overlap.  A *shared*
        # fixed tmp filename let one thread's write_text() truncate the file
        # mid-write by another thread, and os.replace() would then promote
        # that truncated/empty file into place, silently wiping
        # agent_state.json.  Staging through a unique tempfile.mkstemp() name
        # in the same directory means concurrent persists can never collide:
        # each thread renames its own file into place atomically.
        tmp_path: Path | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.state_dir), prefix="agent_state.", suffix=".tmp"
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, indent=2))
            os.replace(tmp_path, self.state_path)
        except (FileNotFoundError, OSError) as e:
            _log.error("failed to persist agent state to %s: %s", self.state_path, e)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            # #1421: a corrupt/truncated state file used to be discarded
            # silently here, so an agent restart after the _persist() race
            # (or any other on-disk corruption) would come back believing it
            # had zero assignments — no log, no error, just invisible state
            # loss. Log loudly and move the bad file aside so it's
            # recoverable/diagnosable instead of being clobbered by the next
            # _persist().
            _log.error(
                "corrupt agent state file %s (%s: %s) — starting with no "
                "recovered assignments; original moved aside",
                self.state_path, type(e).__name__, e,
            )
            try:
                corrupt_path = self.state_path.with_name(
                    f"{self.state_path.name}.corrupt-{int(time.time())}"
                )
                os.replace(self.state_path, corrupt_path)
            except OSError:
                pass
            return
        for entry in data.get("assignments", []):
            spec_data = entry.pop("spec", None)
            if spec_data is None:
                continue
            spec = AssignmentSpec(**spec_data)
            a = AgentAssignment(spec=spec, **entry)
            # Any process running pre-restart is gone.
            if a.status in (PENDING, RUNNING):
                a.status = FAILED
                a.error = "agent restarted; subprocess lost"
                if a.finished_at is None:
                    a.finished_at = time.time()
            self._assignments[a.id] = a

        # Cap terminal history immediately on load so the first /status poll
        # after a restart with a bloated state file is already bounded (#452).
        # No lock needed here — __init__ hasn't started any threads yet.
        self._prune_completed_history()

        # Prune stale worktrees on startup
        self._prune_worktrees()

    def _prune_worktrees(self) -> None:
        """Ask git to prune stale worktree bookkeeping for each known repo.

        Tolerates missing or inaccessible repo directories — ``subprocess.run``
        raises ``FileNotFoundError`` (not ``_GitError``) when its *cwd* doesn't
        exist, so we catch ``(FileNotFoundError, OSError)`` as well.  This
        prevents a stale worktree entry from crashing the agent on startup
        (e.g. after ``exec_restart`` when one of the repo paths has gone away).
        """
        seen_paths: set[str] = set()
        for path_str in self.repo_paths.values():
            if path_str in seen_paths:
                continue
            seen_paths.add(path_str)
            try:
                _git(Path(path_str).expanduser(), "worktree", "prune")
            except (_GitError, FileNotFoundError, OSError):
                pass

    def shutdown(self, *, kill_running: bool = False) -> None:
        """Best-effort cleanup. Used by tests and graceful shutdown."""
        with self._lock:
            procs = list(self._processes.items())
        for aid, proc in procs:
            if proc.poll() is None:
                if kill_running:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
        with self._lock:
            for aid, thread in list(self._threads.items()):
                thread.join(timeout=1)
            self._threads.clear()
