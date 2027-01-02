"""Pure decision half of the ``coord drive`` queue (#1754, DQ-2).

Phase B of #1750.  DQ-1 gave the queue a home (``drive_queue``, one row per
``(repo, issue)``, dense 0-based ``position``, an ``after_json`` pre-req list
nothing interpreted yet).  This module is what interprets it: given the queue
rows, a typed projection of the board, and a concurrency ceiling, it returns a
:class:`TickPlan` — what to reconcile, the ONE entry to launch, what to block,
what merely deferred and why, and the single queue-level alert.

STRUCTURE — the split is copied verbatim from ``coord/drive.py``, for the
reason that module's docstring gives: *"every bug the bash version shipped was
in the decision half, which is why that half is where the tests are."*  Nothing
in this file runs a subprocess, opens a socket, touches the DB, or reads the
clock.  ``coord/commands/drive_queue.py`` is the thin I/O shell that fetches,
calls :func:`plan_tick`, and executes what comes back.  #1794 needs wall-clock
age, so the clock is *passed in* (``plan_tick(..., now=time.time())``) rather
than read here — the rule is "no ambient state", not "no time".

TWO RULES THIS FILE EXISTS TO ENFORCE, both learned the hard way:

1. **Capacity comes from BOARD STATE, not from a session count.**  ``coord
   drive`` returns ``EXIT_DEADLINE`` (3) when the *observer* gives up; the
   worker, test and review keep running on the fleet (#1660).  Such a drive is
   invisible to ``coord drive-sessions`` but is still occupying a machine.  So
   an entry occupies capacity when its tmux session is alive **or** it still
   has a live work-like assignment on the board — see
   :func:`_reconcile_running`.  Getting this wrong reproduces the 2026-08-01
   incident where a sequential batch became concurrent on the fleet.

2. **Typed state, never CLI prose** (#1523 §2).  Everything here reads dicts
   that came off ``GET /board`` and ``coord drive-sessions --json``.  Both bugs
   in the ad-hoc overnight sequencer were prose-parsing and both failed
   *silently*.

DELIBERATELY NOT HERE: auto-demotion.  A deferral increments a counter and
records a reason; it never reorders the queue (see #1750's design note).  The
head of the queue stays the head until an operator moves it.

#1757 (DEPLOY GATES) adds a third rule: **merged is not live.**  An entry may
be marked ``--hold-after``, and when the tick transitions THAT entry to
``done`` the gate fires and holds its DEPENDENTS — until a human deploys and
releases it — even though the board now shows the gated entry itself as
landed. That is not a niche case; it is the shape of every change here that
crosses a deploy lane (``docs/OPERATING_GOTCHAS.md`` opens with the matrix).
A queue that models merge but not deploy would confidently sequence work into
that trap overnight. The gate's decision half is :func:`plan_tick`'s hold
resolution below; running the optional ``resume_when`` probe is the shell's
job, and its result comes back in as data (:class:`ProbeResult`) so this file
stays pure.

#2186 (GATE SCOPE) narrows the blast radius of a fired gate to **its own
entry's dependents by default.**  Before this, ANY fired gate stopped the
ENTIRE tick — nothing else in the queue was even evaluated, whatever repo it
was in or however unrelated it was to the gated entry.  On 2026-08-13 that
turned one issue's deploy dependency into an 8-hour fleet-wide idle: three
machines, zero attempts on four unrelated entries, while the actual
successor of the gate (the one entry that legitimately had to wait) was the
only thing that needed to.  A gate now defaults to :data:`HOLD_SCOPE_ENTRY`:
it keeps holding any entry whose own ``after=`` names the gated key (via
:func:`_resolve_prereqs`), and every other entry in the queue is walked and
launched normally in the SAME tick.  The old whole-queue stop is still
expressible — :data:`HOLD_SCOPE_FLEET`, ``--scope=fleet`` at ``add`` time —
for the genuine case (a rename, a schema migration) where nothing anywhere
should launch until a human clears it, but it is opt-in, not the default.

#2273 (RETRY SPACING) is the DISPATCH-site sibling of #1891/#1892/#2252:
those taught the queue that a missing MERGE verdict is not a failed one; this
teaches it that two attempts fired minutes apart is not a retry policy
against a transient DISPATCH failure, it is two samples of the same short
window. On 2026-08-15 quadraui#508 and coord-portal#83 each burned their
entire attempt budget inside ~6 minutes, and a hand re-run of the identical
``coord assign`` command 18 minutes later succeeded first try. Before this, a
died launch's next attempt was paced ONLY by tick cadence — see
:func:`_retry_backoff_reason`, which now enforces real wall-clock spacing
(:data:`RETRY_BACKOFF_SECONDS`) before a `retry`-reconciled entry is eligible
to launch again, widened further (:data:`DISPATCH_FAILURE_MIN_BACKOFF_SECONDS`)
when the died launch never produced a board-visible assignment at all
(:func:`_dispatch_produced_nothing`) — the cheap, already-recorded
approximation of "this was infrastructure, not code" the full classification
(blocked on a stderr-capture prerequisite this queue does not have yet)
cannot give directly. See ``RETRY_BACKOFF_SECONDS``'s own comment for the
full incident writeup and why this is additive to #1794's grace window, not
a replacement for it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence, TypedDict

from coord import cargo_cache
from coord.decomposition_chat import is_size_triage_pending_reason
from coord.dispatch import is_test_reservation_refusal_reason
from coord.dispatch_liveness import is_credential_probe_refusal_reason
from coord.drive_state import TERMINAL_STATUSES, WORK_LIKE
from coord.entry_truth import (
    EntryTruth,
    NEXT_ACTION_ESCALATE,
    NEXT_ACTION_MARK_DONE,
    NEXT_ACTION_UNKNOWN,
)
from coord.gate_a import is_gate_a_refusal_reason
from coord.github_ops import is_throttle_skip_reason, parse_throttle_skip_until
from coord.issues_sync_status import STALENESS_WARN_SECONDS as ISSUE_CACHE_STALE_CEILING_S
from coord.merge_queue import (
    CI_ABSENT_PREFIX,
    CI_STALE_PREFIX,
    PLAN_READY,
    ci_rollup_all_clear,
    is_ci_absent_reason,
    is_ci_flaky_reason,
    is_ci_infra_reason,
    is_ci_pending_reason,
    is_ci_stuck_reason,
    is_ci_terminal_reason,
    is_ci_unreadable_reason,
    is_stale_smoke_reason,
)
from coord.milestone_order import TRACKING_ISSUE_LABEL, WorkOrderNode
from coord.models import (
    Board,
    CLOSES_ISSUE_TYPES,
    EPIC_DECOMPOSE_TYPE,
    DEFAULT_ISSUE_RESOLUTION,
    SEALED_PATH_AUTHOR_TYPES,
    WORK_LIKE_TYPES,
    RideAlongMember,
    TrancheChild,
    TrancheRow,
    is_merge_landed_reason,
    is_native_evidence_park_reason,
    is_needs_decomposition_reason,
    is_policy_refusal_reason,
    is_premise_refusal_reason,
    is_transient_dispatch_retry_exhausted_reason,
    is_upstream_gap_park_reason,
    parse_issue_resolution,
)
from coord.worker_events import classify_zero_commit_outcome

if TYPE_CHECKING:
    # Annotation-only (`pace_adjusted_max_parallel`'s `decision` parameter)
    # — `from __future__ import annotations` makes this safe to defer, and
    # deferring it keeps `coord.usage_limits` (which pulls in
    # `coord.test_orchestrator`) out of this hot module's real import graph.
    from coord.usage_limits import PaceDecision
    # #4497: annotation-only (`_resolve_prereqs`'s `stack_candidates`
    # parameter) — deferred for the same "keep this hot module's own
    # import graph unaffected by a type-only reference" reason as the
    # import just above.
    from coord.branch_model import StackPrereqFacts

# ── dispatch type selection (#3132) ─────────────────────────────────────────
#
# An epic/tracking issue (``TRACKING_ISSUE_LABEL``) dispatched as ordinary
# ``type="work"`` auto-closes on merge — the exact #1314 shape
# (``coord.dispatch.enforce_epic_dispatch_guard``) that left every one of
# quadraui#783-788's epics permanently ``blocked`` in this very queue: the
# guard correctly refuses the dispatch, and nothing upstream of it ever
# picked a different type to retry with. This is that "something": given the
# issue's own labels (already on hand — see ``coord.drive_state.IssueState.
# issue_labels``, itself read straight off the cached `/board` payload, no
# extra I/O), decide the type the WORK stage should dispatch with, so an
# operator queuing an epic never has to remember a flag `coord drive-queue
# add` doesn't even expose.


def dispatch_type_for_labels(issue_labels: Iterable[str] | None) -> str:
    """The WORK-stage dispatch ``type`` for an issue carrying *issue_labels*.

    :data:`coord.models.EPIC_DECOMPOSE_TYPE` when the issue carries
    ``TRACKING_ISSUE_LABEL`` (an epic) — that type is WORK_LIKE but
    deliberately NOT in ``CLOSES_ISSUE_TYPES`` (see ``coord/models.py``), so
    dispatching it never trips the #1314 guard and never auto-closes the
    epic on merge. Plain ``"work"`` for everything else — the overwhelming
    majority of issues, and the pre-#3132 behaviour, unchanged.

    Pure and total: never raises, never does I/O.  ``None``/empty
    *issue_labels* reads the same as "no epic label" — a fail-soft default,
    not a special case, since that's already what "issue has no labels at
    all" means for every other label-driven decision in this codebase (see
    ``coord.models.test_mode_from_labels``, the same posture).
    """
    if issue_labels and TRACKING_ISSUE_LABEL in issue_labels:
        return EPIC_DECOMPOSE_TYPE
    return "work"


# ── queue states ─────────────────────────────────────────────────────────────
#
# `waiting` and `running` are the live states; `done`/`blocked`/`failed` are
# terminal and stay in the table until an operator removes them, so
# `coord drive-queue list` doubles as a short run history (coord/db.py's
# drive_queue comment states that contract).
#
# #2230 qualifies "terminal" for `blocked` specifically: it still means "no
# `coord drive` launches from this row again on its own" and "stays in the
# table for history" for a PERMANENT cause (#1844/#2019/#2972 — see
# `_PERMANENT_BLOCK_MARKERS`) or one the sweep has no evidence about. It no
# longer means "nothing ever writes to this row again" — a `blocked` entry
# whose cause was a re-evaluable gate reading may
# be moved straight back to `waiting` by `plan_tick`'s own reconcile pass,
# with no operator action, the moment that reading clears. See
# `is_permanent_block_reason` and `_reconcile_blocked` below for exactly
# which `blocked` rows still get the old, fully-terminal treatment.

STATE_WAITING = "waiting"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_BLOCKED = "blocked"
STATE_FAILED = "failed"
# #3502: the merge witness fired (`facts.merged`, never an `issue_state`
# close — see `_merge_landed_state`), but the worker's/reviewer's own
# `ISSUE_RESOLUTION:` marker said this PR does NOT fully resolve the
# issue. Distinct from `STATE_DONE` so `coord drive-queue list`/the TUI
# don't render a row that still needs real work as plain "done" — the
# #3502 incident (vimcode#1559/#1562/#1582/#1634) this closes is exactly
# that: the queue (and everything reading it) read "finished" while the
# worker's own final message said otherwise. Still terminal
# (`TERMINAL_QUEUE_STATES` below) — THIS entry has nothing left to
# dispatch (the branch is merged); the remaining work belongs to whatever
# follow-up issue the worker/reviewer named, not to a relaunch of this one.
STATE_MERGED_PARTIAL = "merged-partial"

# #3502: every scheduling/prereq-satisfaction check in this module that asks
# "is this row's own work finished" (as opposed to "does `coord drive-queue
# list` need to call out this row specially") must treat `done` and
# `merged-partial` identically — the CODE landed either way, which is what
# stops charging this row an attempt. Kept as one frozenset (not a
# per-call-site `in (...)`) so a future terminal-but-not-fully-done state
# only needs to be added here.
#
# `_resolve_prereqs` (#4177) is the one exception to "unblocks a dependent
# chained `--after` this entry": a `merged-partial` dep's issue still being
# OPEN means the remainder #3945's follow-through would file has not landed
# yet, so the dependent's actual prerequisite — whatever the partial merge
# skipped — does not exist, whatever this frozenset says about the dep's
# own row. See `_resolve_prereqs`'s own handling of `facts.merged_partial`.
STATE_DONE_LIKE: frozenset[str] = frozenset({STATE_DONE, STATE_MERGED_PARTIAL})
# #1891: a drive that died while ITS OWN issue's merge was refused for
# nothing stronger than "CI checks have not reported yet" (see
# `coord.merge_queue.is_ci_pending_reason`) — as opposed to genuinely dead,
# genuinely refused, or genuinely out of attempts. Deliberately NOT in
# `TERMINAL_QUEUE_STATES`: unlike `blocked`, this is not a state an operator
# must release — `plan_tick` re-checks it every tick (see the pre-pass in
# `plan_tick`) and flips it straight back to `waiting` — without spending an
# attempt — the moment the board shows the gate has cleared. The whole
# feature this state exists for is "one GitHub Actions outage costs zero
# interventions", so a queue read (`coord drive-queue list`/`status`) must
# render it distinctly from both `waiting` (nothing wrong) and `blocked`
# (needs a human) — see `_STATE_ORDER` in `coord/commands/drive_queue.py`.
#
# #1892 extends the SAME state to a second trigger:
# `coord.merge_queue.is_ci_infra_reason` — a CI verdict that DID arrive but
# said nothing about the code (never assigned a runner, or died before
# checkout). There the "more real time" that un-parks the entry is the
# in-flight auto-rerun (`MAX_CI_INFRA_RERUNS`) landing, not a verdict that
# simply hasn't shown up yet — but the queue-level treatment is identical:
# relaunching a fresh `coord drive` right now would just observe the same
# rerun-in-progress and wait again, so this parks instead of spending an
# attempt. See `build_board_view`'s population of `merge_ci_pending` below.
#
# #2252 extends the SAME state to a THIRD trigger:
# `coord.merge_queue.is_ci_flaky_reason` — a CI verdict that DID arrive AND
# said something real about the code, but has only been observed failing
# ONCE so far. The "more real time" that un-parks the entry is the one
# scoped re-run (`MAX_CI_FLAKY_RERUNS`) landing — a coin-flip flake clears
# and the entry resumes having spent zero attempts, a confirmed-real failure
# reverts to a plain `checks_failed` block (spends the attempt exactly like
# today) on the very next tick. Same reasoning as #1892 for why this parks
# rather than spends: relaunching right now would just observe the same
# re-run-in-progress and wait again.
#
# #2347 extends the SAME state to a FOURTH trigger:
# `coord.merge_queue.is_ci_unreadable_reason` — the check-list FETCH itself
# failed (GitHub unreachable: a transient `gh pr checks` HTTP 5xx, an auth
# blip), not a CI verdict of any shape. The "more real time" that un-parks
# the entry is simply GitHub answering again on a later read — there is no
# in-flight rerun to wait on, unlike #1892/#2252, only another attempt to
# read. Same queue-level treatment as the other three: relaunching right now
# would just observe the identical transport failure and wait again.
STATE_PARKED = "parked"

TERMINAL_QUEUE_STATES: frozenset[str] = frozenset(
    {STATE_DONE, STATE_MERGED_PARTIAL, STATE_BLOCKED, STATE_FAILED}
)

# #2158: how long a `parked` entry may hold a CI reading that CANNOT refresh
# itself before the tick stops believing it and resumes the entry to
# `waiting`.
#
# Only unrefreshable readings age out — `IssueFacts.merge_ci_pending_live`
# is the discriminator. A park founded on the live `merge_plan` row's own
# reason is re-derived on every board build and goes false by itself the
# moment CI reports; that one is held for as long as it keeps saying so, with
# no ceiling. A park founded ONLY on the raw `merge_queue` row's persisted
# `error` has no read-path writer at all: that string is written by a live
# `coord merge` attempt and by nothing else, and a parked entry by definition
# runs none. Left alone it is a permanent verdict — claude-coordinator#2138
# sat parked 7h25m on CI that had been green since 41 seconds BEFORE the park
# was written, and only moved when an unrelated merge happened to rewrite the
# board.
#
# Failing OPEN after the ceiling is the safe direction. Resuming spends no
# attempt (that is #1891's whole design point) and asserts nothing about CI —
# it just returns the entry to the walk, which re-checks every gate it owns.
# If CI really is still running, the relaunched drive observes that and waits
# on it exactly as the original one did, and the worst case is one relaunch
# per ceiling-length. The opposite failure — trusting a frozen string forever
# — costs an entry that is mergeable NOW and has no other actor: `coord merge`
# does not run itself (`merge.auto_drain` is off by design since the
# 2026-06-07 token-burn incident) and the drive that could have merged it has
# already exited.
#
# 45 minutes is several times the ~10-minute CI runtime on this fleet, so a
# genuinely-pending park is never cut short in practice; it is a backstop for
# the unrefreshable case, not a second CI timeout.
PARK_STALE_SECONDS = 45 * 60.0

# ── `blocked` reconciliation (#2230) ─────────────────────────────────────────
#
# `blocked` used to be genuinely terminal: nothing ever asked again whether
# the condition that blocked an entry had since cleared, even when it plainly
# had. quadraui#309 sat `blocked attempts=2` for ~11h while `coord gates
# quadraui 309` read `merge: READY` for most of that window — the driver had
# exhausted its attempts against a gate reading that was, by the time anyone
# looked, no longer true. #1616 names the general shape: a stage that stops on
# a transient condition and is never re-examined stays stopped forever.
#
# NOT EVERY `blocked` REASON IS RE-EVALUABLE, and a sweep that cannot tell the
# two apart is worse than the terminal state it replaces — it re-burns
# attempts on an entry that provably cannot change and buries the real,
# recoverable entries in churn. #1844 already drew this exact line for a
# DIFFERENT queue transition (a permanent pre-dispatch guard refusal skips
# straight to `blocked` WITHOUT spending an attempt, because nothing about
# waiting and relaunching can change a deterministic refusal); #2019 rides the
# same branch for a dead-end row. Both stamp a recognisable marker into their
# own `last_reason` — see `_reconcile_running`'s `refused`/`dead_end`
# branches — which is what :func:`is_permanent_block_reason` below reuses
# rather than inventing a second classification.
#
# Everything else that reaches `blocked` — overwhelmingly `exhausted`, a drive
# that died `max_attempts` times in a row for whatever reason, #309's shape
# exactly — is a CANDIDATE for re-checking, never a guarantee: the sweep only
# ever acts on POSITIVE evidence that the entry's own merge gate now reads
# clear (see `_reconcile_blocked` and the `live_blocked_gate` parameter of
# `plan_tick`). No evidence either way leaves the entry exactly as untouched
# as it was before this feature existed.
#
# #3454: `(#2972)` joined this tuple after quadraui#1077 (2026-09-27) showed
# the gap a THIRD marker was needed for — a #2972 fix-round-ceiling give-up
# is not like #309's ordinary `exhausted`: relaunching cannot produce more
# budget no matter how the merge gate reads, so treating it as merely
# "unlucky, re-check later" let #2230's own sweep silently resume it back to
# `waiting` (attempts reset to 0!) the moment the gate cleared — handing the
# exact fresh budget the ceiling exists to deny, from inside the mechanism
# built to respect it. Marking it permanent here closes that specific hole:
# `_reconcile_blocked` returns `None` for it unconditionally, same as
# #1844/#2019, and only an operator's `coord drive-queue remove` + `add`
# (a fresh row) ever gives this entry another attempt. This
# does NOT stop the row from being noticed if the issue lands anyway
# out-of-band — `plan_tick`'s own step-1b `facts.landed` check (#2055/#3368)
# runs unconditionally for every `blocked` entry regardless of this marker,
# exactly as it always has; what stops is only the AUTOMATIC relaunch/
# merge-only paths #2230 gates. See :func:`is_fix_round_ceiling_reason` for
# the narrower predicate `coord.commands.drive_queue` uses to also stop its
# OWN independent auto-dispatch (the stale-rebase conflict-fix revalidation)
# from re-firing against a row that has already given up this way.
#
# #3522: `(#3522)` joined this tuple for a FOURTH shape, distinct from the
# three above in one way — it IS actively remedied, just never by relaunching
# a whole drive session. `coord.merge_queue.process()`'s own
# `issue_resolution_closing_keyword_in_commit` gate refuses to merge a branch
# whose PR is marked `ISSUE_RESOLUTION: partial`/`investigation` but whose
# commit message(s) still carry a GitHub closing keyword for that same issue
# — and, since #3522, dispatches a message-only reword-commit worker
# (`coord.conflict_fix.dispatch_conflict_fix(..., reword_commit=True)`) the
# moment it fires. Before that worker existed, a drive that exhausted its
# merge-attempt budget against this refusal (`_die`'s "merge attempted N
# times without landing", embedding this module's own diagnostic text
# verbatim) died into `blocked`, and this sweep's live-gate re-check — which
# has no way to observe "a commit got reworded on another machine", only
# whether the merge gate currently reads clear — kept reading the SAME
# refusal as "unlucky, re-check later" and burned its resume budget
# relaunching into it (claude-coordinator#3519's exact deadlock: three
# identical refusals, `resumes=1/3`, `2/3`, `3/3`, then stuck). The actual
# remedy runs entirely OUTSIDE this relaunch loop — a dedicated worker,
# dispatched from the merge gate itself, that force-pushes once it has
# verified the reword changed nothing but wording — so there is nothing for
# a drive-session relaunch to contribute here either; it can only duplicate
# spend while the real remedy is already in flight. See
# `coord.merge_queue.process`'s `issue_resolution_closing_keyword_in_commit`
# handling for where the marker's text originates.
#: #4133's own entry: `may_dispatch_rework`'s non-convergence latch —
#: embedded verbatim in the reason it returns (see
#: `NON_CONVERGENCE_LATCH_MARKER`) so this sweep never auto-resumes it,
#: exactly like its three siblings above.
#:
#: #4177's own entry, same shape as #3522's: the real remedy — releasing a
#: dependent held on a merged-partial prerequisite whose remainder has not
#: been filed yet — runs entirely OUTSIDE this relaunch loop, in
#: `coord.board_doctor.merged_partial_dependent_holds`'s own sweep, which
#: re-checks the live prerequisite issue. Without this marker a held entry
#: (`attempts == 0`, no branch/PR/merge-queue row) would match
#: `is_unreachable_wait_shape`'s bare "never dispatched" shape, and its
#: prerequisite's PR has, by construction, already `facts.landed` — so a
#: fresh `after=` re-derivation would call the edge satisfied too — either
#: of which would silently resume the entry out from under the hold on the
#: very next tick. See `coord.queue_diagnose.PARTIAL_REMAINDER_HOLD_MARKER`,
#: the literal text this entry mirrors.
_PERMANENT_BLOCK_MARKERS: tuple[str, ...] = (
    "(#1844)", "(#2019)", "(#2972)", "(#3522)", "(#4133)", "(#4177)",
)


def is_fix_round_ceiling_reason(reason: str | None) -> bool:
    """#3454: does *reason* name the #2972 fix-round-ceiling give-up — the
    ``_reconcile_running`` "giving up rather than relaunching with a fresh
    budget" branch, below?

    Marker-based, same convention as :func:`is_permanent_block_reason` (whose
    ``_PERMANENT_BLOCK_MARKERS`` this reuses the same ``(#2972)`` text for):
    the branch that writes this reason stamps the marker unconditionally, so
    a substring check is exact, not a heuristic guess. A dedicated predicate
    rather than reusing ``is_permanent_block_reason`` directly because a
    caller outside this module (``coord.commands.drive_queue``'s stale-rebase
    auto-revalidation, #3454) wants to ask SPECIFICALLY "did this entry give
    up on the fix-round ceiling", not the broader "is this blocked for any
    permanent reason" — conflating the two would silently widen that other
    caller's behaviour to #1844/#2019 rows too, which nothing in #3454 asked
    for and nothing has verified is safe.
    """
    if not reason:
        return False
    return "(#2972)" in reason


def _is_deadline_merge_only_exit_reason(reason: str | None) -> bool:
    """#4120: does *reason* carry `coord.drive`'s own "deadline exceeded,
    but review approved and Test passed" annotation (the `Driver.run` poll
    loop's deadline branch) — i.e. the drive died on ITS OWN wall-clock
    budget (#1660: the worker/test/review it was watching keep running on
    the fleet after this exit), not because any work/fix leg failed, with
    the board already showing nothing left to spend a fresh budget on but
    merge/CI.

    Matches as a SUBSTRING, same convention as
    :func:`_is_merge_gate_block_reason`/
    :func:`coord.drive.is_review_gate_disagreement_reason` — the stored
    drive-queue ``own_reason`` wraps this driver's own exit message, so the
    literal text sits mid-string, never at position 0.

    Not wired into :data:`_PERMANENT_BLOCK_MARKERS` — matching this alone
    never stamps a permanent block. It IS one of the two shapes
    `ceiling_exempt_merge_stage_exit` recognises (the other being
    :func:`_is_merge_gate_block_reason`), but recognising the shape is not
    enough on its own: this text is only the drive's own last-read,
    possibly a poll-interval stale, board state — exactly what
    `_running_merge_gate_reading`'s docstring warns an exemption must never
    rest on alone. `_reconcile_running` therefore ALSO requires a FRESH
    live re-derivation (`live_running_merge_gate`, this tick's
    `coord.merge_queue.entry_gate_status` re-check — never this stale text)
    to confirm the gate still reads `PLAN_READY` before exempting anything.
    #4332 (claude-coordinator, following up on #4120's own "Expected #1"
    left unticked by PR#4329): without this wiring, a drive
    that dies on ITS OWN deadline with nothing left to fix still burned its
    #2972 lifetime budget and landed `blocked` — this predicate's accurate
    WORDING papered over that, but the row stayed stuck exactly like the
    quadraui#3009 incident until an operator merged by hand. With the live
    confirmation in place, that dead-end case now falls through to the
    SAME `merge_only` fast path a merge-gate-shaped death already gets.
    """
    if not reason:
        return False
    return "(#4120)" in reason and "merge-only wait" in reason


def is_review_fix_budget_stop_reason(reason: str | None) -> bool:
    """#4117: does *reason* name ``coord.drive``'s "review requested
    changes after N fix round(s) this drive — stopping" give-up — the
    ``_decide_review`` branch that dies once ``counters.fix_rounds``
    (THIS drive session's own, narrower budget) reaches
    ``opts.max_fix_rounds``, while the message's own "(review iteration
    X/Y is NOT exhausted; this drive's own --max-fix-rounds is.)" line
    says plainly that the *issue's* lifetime review-iteration budget
    (``pipeline.max_review_iterations``) still has room?

    Marker-based, the same convention :func:`is_fix_round_ceiling_reason`
    uses: ``coord.drive``'s exact wording is stamped verbatim by the one
    branch that produces it, so a substring check is exact, not a guess.

    Matched on the message's FIRST LINE alone, and deliberately not on the
    "is NOT exhausted" clause that follows it. The clause would be a
    tighter match, but it is on line two — and a reason this predicate has
    to recognise does not always still have a line two. A relaunch is
    paced by #2273's post-death backoff, so it usually happens on a LATER
    tick than the death, where the only text on hand is the row's
    persisted ``last_reason`` — which :func:`_augment_backoff_reason` has
    by then rewritten down to "first line of the original cause + the
    fresh backoff sentence". Requiring both halves made this predicate
    blind on exactly the tick that launches the relaunch. The first-line
    sentence is unique to the one ``_decide_review`` branch that emits it,
    so it is no weaker as a marker: the #2972 fix-round-ceiling give-up
    below shares none of it, and ``coord.drive``'s neighbouring
    review-stage give-ups ("review requested changes and the fix loop is
    exhausted", "...but pipeline.auto_loop is OFF") are worded differently
    throughout.

    :func:`_reconcile_running` consults this to EXEMPT the #2972 lifetime
    ceiling check for exactly this shape (#4117's own "Expected" rule):
    the review's own budget, not this one drive session's narrower
    ``--max-fix-rounds``, is the bound that should actually govern whether
    a fix can still be dispatched, so a relaunch here must get a fresh
    per-drive budget rather than being told it has none left. That ceiling
    check is only half of what decides the relaunch's ACTUAL budget, though
    — ``coord.commands.drive_queue._launch_argv`` is the function that
    resolves the real ``--max-fix-rounds`` the subprocess gets, and it
    narrows that figure via :func:`remaining_fix_rounds` independently of
    this ceiling exemption. Its caller threads this same *own_reason*
    through to it for exactly that reason: without it, the ceiling check
    above would wave the relaunch through while `_launch_argv` still handed
    it the narrowed (here, zero) figure — a relaunch that dispatches,
    spends an attempt, and dies immediately with nothing fixed.
    """
    if not reason:
        return False
    return "fix round(s) this drive — stopping" in reason


def is_fix_round_ceiling_blocked(state: str | None, last_reason: str | None) -> bool:
    """#3454 review: the ONE predicate every auto-dispatcher must consult
    before firing against a (repo, issue) — "has this row's drive-queue
    entry already given up on the #2972 fix-round ceiling".

    The review that opened this function found TWO independent
    ``dispatch_conflict_fix`` callers deciding this question with different
    logic: ``coord.commands.drive_queue``'s stale-rebase auto-revalidation
    checked it, ``coord.notify``'s stalled-pipeline sweep (a third,
    pre-existing caller of the same worker) did not — so a
    ``(#2972)``-blocked entry could still receive a brand-new conflict-fix
    leg via the second path, entirely unaffected by the first fix. Both now
    call this one function instead of each re-deriving "blocked AND
    :func:`is_fix_round_ceiling_reason`" — the "one question, one answer"
    rule this module already applies elsewhere (#2096/#2085).

    ``state`` must be the LIVE state (:data:`STATE_BLOCKED`, not merely "the
    reason string looks like a ceiling give-up") — a row that has since been
    removed/re-added by an operator (the documented remedy) has a fresh
    ``last_reason`` from a NEW life, but a stale caller that only checked the
    reason string could still misfire against the archived one.
    """
    return state == STATE_BLOCKED and is_fix_round_ceiling_reason(last_reason)


def fix_round_ceiling_blocked_for_issue(repo_name: str, issue_number: int) -> bool:
    """#3756: the ONE lookup every dispatcher must use to ask "has THIS
    (repo, issue)'s drive-queue row already given up on the #2972 fix-round
    ceiling" — wraps the read (:func:`coord.state.get_drive_queue_entry`) and
    the predicate (:func:`is_fix_round_ceiling_blocked`) together so no
    caller re-derives either half.

    #3454 consolidated the two ``dispatch_conflict_fix`` callers onto
    :func:`is_fix_round_ceiling_blocked`, but that review's "no further
    relaunch ... from any of this fleet's independent dispatchers" promise
    did not actually hold fleet-wide: ``coord.auto_loop``'s
    ``_dispatch_fix_for_review`` — the review-completion path that fires a
    fix worker on every ``request-changes`` verdict — paces itself purely
    off ``pipeline.max_review_iterations`` (a SEPARATE counter from this
    row's own ``pipeline.max_fix_rounds`` budget) and never consulted the
    drive-queue row at all, so a row that had already gone ``blocked``
    could still receive an unbounded run of review→fix→review legs,
    independent of this module's own ceiling (vimcode#2018: ~14 legs/$31
    overnight). Callers now ask this one function instead of each re-reading
    the row and re-deriving the predicate — the "one question, one answer"
    rule this module already applies elsewhere (#2096/#2085).

    A drive-queue row is optional infrastructure (an issue can be worked
    with no ``coord drive-queue add`` at all), so "no row for this (repo,
    issue)" reads as "nothing to block on" — ``False``.
    """
    from coord.state import get_drive_queue_entry  # noqa: PLC0415

    row = get_drive_queue_entry(repo_name, issue_number)
    if row is None:
        return False
    entry = QueueEntry.from_row(row)
    return is_fix_round_ceiling_blocked(entry.state, entry.last_reason)


def branch_specific_test_failures(
    own_failing_tests: Sequence[str], base_failing_tests: Sequence[str],
) -> tuple[str, ...]:
    """Which of *own_failing_tests* are NOT also failing on the base (#4210).

    A baseline-red streak poisons every row for its repo (`coord.
    board_doctor._collect_rows_with_board`'s blocked-streaks fold) on the
    premise that nothing in the queue is individually at fault — the base
    itself is red. That premise is only true for a failure the branch
    SHARES with the base; a failure the branch's own diff introduced, on
    top of an unrelated already-red base, is still this row's own fault
    and must not be withdrawn from the sweep along with it. This is the
    one, pure, reusable answer to "which of these are genuinely the
    branch's own" (#2096) — `coord.board_doctor._reclassify_test_failed`
    is its only caller today, but any future caller asks the SAME
    question through this function rather than re-deriving the
    subtraction independently.

    Order-preserving (the order *own_failing_tests* names them in),
    de-duplicated; ``()`` when *own_failing_tests* is empty or every one
    of its entries also appears in *base_failing_tests* — the signal for
    "fully explained by the base, a baseline-red fold may suppress this
    row exactly as before."
    """
    base = set(base_failing_tests)
    return tuple(t for t in dict.fromkeys(own_failing_tests) if t not in base)


def ceiling_block_failure_edges(plan: TickPlan) -> tuple[tuple[str, int], ...]:
    """The ``(repo, issue)`` pairs *plan* blocks on the #2972 fix-round
    ceiling — the failure EDGE a same-tick board-doctor pass acts on
    (`coord.board_doctor.run_test_failure_edge_sweep`), rather than waiting
    up to an hour for the next scheduled sweep to notice the same row.

    Read off :attr:`TickPlan.blocked` alone, which is the set of entries
    this tick ITSELF moves into ``blocked`` — never the whole queue — so a
    row that was already blocked on a previous tick is not re-offered here
    every tick. :func:`is_fix_round_ceiling_reason` is the same marker-based
    predicate every other ceiling-aware caller uses; a block for any other
    reason (a #1844 guard refusal, a dead end, an attempts exhaustion) is
    not a Test-failure edge and is excluded.

    Pure: takes an already-decided :class:`TickPlan` and returns pairs,
    reading no state and dispatching nothing — deciding whether any of
    these rows actually warrants a leg is the board doctor's own
    classification/tier work, not this function's.

    Order-preserving (``plan.blocked``'s own order) and de-duplicated; a
    key :func:`parse_key` cannot parse is skipped.
    """
    candidates: dict[tuple[str, int], None] = {}
    for item in plan.blocked:
        if not is_fix_round_ceiling_reason(item.reason):
            continue
        parsed = parse_key(item.key)
        if parsed is None:
            continue
        candidates.setdefault(parsed, None)
    return tuple(candidates)


#: #4133: the wall-clock-free ceiling on work legs dispatched since a
#: drive-queue row's own baseline (:attr:`QueueEntry.legs_at_enqueue`) that
#: :func:`may_dispatch_rework`'s own latch trips on. Fixed fleet-wide,
#: deliberately NOT ``pipeline.convergence_rounds`` — several repos tune
#: that much lower as a "flag this for a human" NOTIFICATION threshold
#: (:func:`coord.notify.attention_signal`); this one's consequence is a
#: dispatch REFUSAL, so it needs its own, higher, un-configurable bar.
NON_CONVERGENCE_LATCH_THRESHOLD = 6

#: #4133: embedded verbatim in the latch's refusal reason so
#: :func:`is_permanent_block_reason` — already consulted by this module's
#: own ``blocked``-reconciliation sweep — recognises it as a human-only
#: clear, the same convention every other :data:`_PERMANENT_BLOCK_MARKERS`
#: entry already uses.
NON_CONVERGENCE_LATCH_MARKER = "(#4133)"

#: #4399: the subset of :data:`coord.dao.TERMINAL_STATUSES` that
#: ``coord.agent.AgentServer._reap`` can ONLY ever reach by construction
#: through a clean, zero-commit exit — ``ADVISORY`` (#448: exit 0, nothing
#: pushed), ``REFUSED_PREMISE``/``REFUSED_POLICY``/``NEEDS_DECOMPOSITION``
#: (#3164/#2234/#3931: same zero-commit shape, distinguished only by what
#: the worker's own final message says about *why* it pushed nothing).
#: Deliberately excludes ``"done"``: a `deliverable:analysis` issue (#2188)
#: can also land there with 0 commits, but that is this ONE status's own
#: documented exception, not a status that is zero-commit *by construction*
#: the way the four below are — see ``may_dispatch_rework``'s
#: ``same_branch_terminal`` check, the one place this is consulted.
_ZERO_COMMIT_TERMINAL_STATUSES = frozenset(
    {"advisory", "refused_premise", "refused_policy", "needs_decomposition"}
)


def _issue_reopened_live(repo_github: str, issue_number: int) -> bool:
    """Best-effort live read of GitHub's own "a human explicitly reopened
    this issue" witness (``stateReason == "reopened"`` — the same field
    :func:`coord.github_ops.get_open_issues` requests for
    :attr:`IssueFacts.reopened`, #3384). A single-issue ``gh issue view``
    rather than a second open-issues-list round trip, since only one issue
    number is ever in question here.

    Fails closed to ``False`` (not reopened) on any lookup trouble — the
    caller already has a positive refusal reason in hand at the point this
    is consulted, and a transient GitHub error must not silently waive it.
    """
    from coord import github_ops  # noqa: PLC0415

    try:
        info = github_ops._gh_json(  # noqa: SLF001 — same cross-module private read `coord.claim` already does via `github_ops._gh`
            "issue", "view", str(issue_number), "--repo", repo_github,
            "--json", "stateReason", default={},
            caller="drive_queue.may_dispatch_rework",
        )
    except Exception:  # noqa: BLE001 — fail closed: never waive a refusal on a transient GH error
        return False
    return isinstance(info, dict) and info.get("stateReason") == "reopened"


def may_dispatch_rework(
    repo_name: str, issue_number: int, kind: str, *, board: Board | None = None,
) -> tuple[bool, str]:
    """#4133: the guard every REWORK dispatcher — a fix leg, a
    conflict-fix, a CI-fix, or a fresh review — must consult before firing
    against a live ``(repo, issue)``, so a dispatch can never again land on
    state that is already settled. Does NOT also fold in
    :func:`fix_round_ceiling_blocked_for_issue` — a caller still needs both
    (#2096/#2085: "one question, one answer" means this function owns
    exactly the questions documented below, not every reason a rework
    dispatch could be refused).

    *board* lets a caller that already holds one (most of the seven
    dispatch sites this guards do) pass it in rather than pay a second
    :func:`coord.state.build_board` round trip — which also runs
    :func:`coord.state._thin_client_local_board_guard` and can RAISE under
    ``COORD_STRICT_LOCAL_BOARD=1``, so a caller already past that gate once
    should not risk tripping it again here. ``None`` (the default) builds
    one locally, unchanged from every call site that has no board of its
    own on hand yet.

    quadraui#2825 (2026-11-24..25) is the incident this closes: a PR merged
    at 19:23Z (6a68f370); the board-doctor sweep re-classified the row
    ``integration-red`` every hour regardless and dispatched a fix leg
    about 22 times over the following day (fix-4..fix-24), every one of
    them reporting refused_premise/already-merged, while
    ``needs_attention`` climbed from 4 to 24 with nothing ever stopping it.
    No single check in the fleet answered "should ANYTHING dispatch here
    at all" — every dispatcher asked its own narrower question (is CI red,
    is the fix-round ceiling blocked, ...) and answered correctly for ITS
    question while the PR sat merged underneath every one of them.

    *kind* is the caller's own name for what it is about to dispatch
    (``"fix"``, ``"conflict_fix"``, ``"ci_fix"``, ``"review"``, ...) —
    carried into the refusal reason purely for an operator reading
    ``last_reason``/logs, never branched on: every refusal below means
    "there is nothing left to rework", not "this particular kind of
    dispatch is wrong", so it applies identically whatever *kind* names.

    Refuses — returns ``(False, reason)`` — on these LIVE facts, checked in
    this order (cheapest/most authoritative first):

    1. The drive-queue row for this ``(repo, issue)`` already reads
       :data:`STATE_DONE` — the #2825 case hit exactly this: a
       ``done (merged)`` row that nothing had checked before dispatching
       anyway.
    2. The issue is closed, or the PR for a candidate branch is merged or
       closed (:func:`coord.github_ops.work_is_terminal`). The candidate
       branch comes from the most recently dispatched work-like
       assignment ON THE LIVE BOARD when one exists, but — #4133 review —
       ``build_board()`` reads the ``assignments`` table alone, never
       ``assignments_archive`` (which ``coord housekeeping`` MOVES terminal
       legs into), so a board row surviving for this issue is not
       guaranteed even for work genuinely still in flight. When no board
       row names a branch, candidates come instead from
       :func:`coord.claim.list_matching_remote_branches` — the same
       ``issue-{N}-*`` live lookup ``coord.claim`` itself uses to detect a
       claim with no board row to show for it — so this check is reachable
       even for an issue whose every leg has aged out of the live board,
       or that was never dispatched through a board row this host has
       ever synced.
    3. That branch's head is an ancestor of its base (``ahead_by == 0`` on
       the live compare API) — the direct-push-merge / squash-merge-missed
       shape ``work_is_terminal`` alone cannot see. Only checked for a
       candidate branch resolved off a LIVE board row, and only once that
       branch already has REAL prior history: at least one *terminal*
       work-like assignment recorded on it whose status is NOT one of
       :data:`_ZERO_COMMIT_TERMINAL_STATUSES` (#4399: ``advisory`` /
       ``refused_premise`` / ``refused_policy`` / ``needs_decomposition``
       are each reachable ONLY through a clean, zero-commit exit, so a
       branch whose only recorded leg landed one of those is itself the
       "freshly-cut, never-advanced branch" case, not evidence against
       it). Bare ancestry alone is indistinguishable from a freshly-cut,
       never-advanced branch (the ``coord.claim`` false-positive-forever
       shape this module's own #3376/quadraui#2539 precedent warns about —
       quadrafiles#191/#4399 is the same shape recurring one layer deeper:
       a branch WITH terminal history, but that history itself never made
       a commit), so this can never fire against a branch that simply
       hasn't started yet. A branch resolved only from the live
       ``issue-{N}-*`` lookup (no board row) never has that per-branch
       terminal-history evidence available, so this check does not run for
       it — #2's merged/closed read above still covers that branch.
    4. The most recent work-like assignment already reported
       refused_premise/already-done
       (:func:`coord.worker_events.classify_zero_commit_outcome`) and is
       STILL the latest state for this issue — i.e. nothing has dispatched
       since, so the branch's content is provably identical to what that
       refusal already judged. A later dispatch — even one that itself
       refuses again — moves "latest" forward and clears this on its own;
       no stored SHA pair is needed to tell the two apart. Waived — #4133
       review — when GitHub's own ``stateReason`` says a human has since
       reopened the issue (:func:`_issue_reopened_live`): reopening a
       "the underlying work was already done" verdict IS the human
       statement that the verdict no longer holds, and it is the only
       lever left once every rework dispatch for the issue refuses.

    Also latches — refuses with :data:`NON_CONVERGENCE_LATCH_MARKER`
    embedded in the reason — once this issue's drive-queue row has seen
    :data:`NON_CONVERGENCE_LATCH_THRESHOLD` or more work-like legs dispatch
    since that row was last (re-)declared (:attr:`QueueEntry.
    legs_at_enqueue` against :func:`coord.state.leg_counts`'s all-time,
    archive-spanning count — the identical baseline
    :func:`remaining_fix_rounds` already measures a row's OWN fix-round
    spend against, reused here rather than re-derived). Unlike
    :func:`coord.notify.attention_signal`'s own ``"non_convergence"``
    reading — a one-shot NOTIFICATION, re-armed per ``assignment_id`` — this
    is a standing REFUSAL: the marker makes :func:`is_permanent_block_reason`
    recognise it, so this module's own ``blocked``-reconciliation sweep
    never auto-clears it.

    #4133 review: this is keyed to the drive-queue ROW's own baseline, not
    to a per-branch ``review_iteration`` scan off board history, for two
    reasons the review found the old shape failed on. First, "only an
    operator's ``remove && add`` lifts this" has to actually be true:
    ``drive_queue_remove`` deletes the row outright and ``add`` inserts a
    fresh one with ``legs_at_enqueue`` restamped at that moment (same as
    every OTHER ``_PERMANENT_BLOCK_MARKERS`` entry's documented clear
    path), whereas a per-branch ``review_iteration`` figure lives entirely
    on ``assignments`` rows the remove/add cycle never touches — the
    remedy the old reason named could not actually lift the old latch.
    Second, "on-merge reset" has to survive a REUSED branch name: work
    branches are deterministic (``coord.agent``'s
    ``existing_branch or f"issue-{N}-{slug}"``), so a post-merge rework
    dispatch for the same issue+title lands on the exact same branch and
    would inherit an exhausted per-branch ladder forever. A row's own
    ``legs_at_enqueue`` baseline is restamped by ANY ``enqueue_drive_queue``
    call — insert or update-in-place — so simply re-adding the row (the
    documented remedy, and also what a reopened-issue rework dispatch does
    before this predicate would ever see it) gives a fresh budget
    regardless of which branch the new work lands on. Only checked when a
    drive-queue row exists: with no row, there is also no row for
    :func:`is_permanent_block_reason`'s sweep to immunize and nothing a
    ``remove && add`` could clear, so there is nothing for this latch to
    attach to — see ``fix_round_ceiling_blocked_for_issue``'s identical
    "no row — nothing to block on" precedent.

    Returns ``(True, reason)`` — never raises — for "nothing to refuse"
    (including "never dispatched", "no drive-queue row", and any
    config/GitHub/state lookup failure: every live check below is
    best-effort and fails OPEN, the same polarity as
    :func:`coord.github_ops.work_is_terminal`, because the cost of a false
    REFUSAL here is an issue stuck forever, not a wasted dispatch).
    """
    from coord.claim import list_matching_remote_branches  # noqa: PLC0415
    from coord.dao import TERMINAL_STATUSES  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        build_board as _build_board,
        get_drive_queue_entry,
        leg_counts as _leg_counts,
    )

    key = entry_key(repo_name, issue_number)

    row = get_drive_queue_entry(repo_name, issue_number)
    entry: QueueEntry | None = None
    if row is not None:
        entry = QueueEntry.from_row(row)
        if entry.state == STATE_DONE:
            return False, (
                f"{repo_name}#{issue_number}: drive-queue row is already "
                f"'{STATE_DONE}' — refusing {kind} dispatch"
            )

    if board is None:
        board = _build_board()
    work_rows = [
        a
        for a in (*board.active, *board.completed)
        if a.repo_name == repo_name
        and a.issue_number == issue_number
        and a.type in WORK_LIKE_TYPES
    ]
    latest = max(work_rows, key=lambda a: a.dispatched_at or 0.0) if work_rows else None
    branch = (latest.branch or "").strip() if latest is not None else ""
    branch_has_board_history = bool(branch)

    from coord import github_ops  # noqa: PLC0415
    from coord.config import load as _load_config  # noqa: PLC0415

    try:
        config = _load_config()
    except Exception:  # noqa: BLE001 — fail open, never block on a config error
        config = None
    repo_cfg = config.repo(repo_name) if config is not None else None
    repo_github = repo_cfg.github if repo_cfg is not None else None

    if repo_github:
        # #2639: a sealed-path-author row's `issue_number` is the
        # milestone's TRACKING issue, never its own deliverable — trusting
        # `issue_is_closed` for one of those would read every such row
        # terminal the moment the epic closes, regardless of whether THIS
        # row's own branch ever landed.
        trust_issue_closed = not (
            latest is not None and latest.type in SEALED_PATH_AUTHOR_TYPES
        )

        candidate_branches = (
            [branch]
            if branch
            else list_matching_remote_branches(repo_github, issue_number)
        )

        if not candidate_branches:
            # No branch on the board AND nothing live matching
            # `issue-{N}-*` — still worth asking whether the ISSUE itself
            # is closed, the one half of `work_is_terminal` that needs no
            # branch at all.
            if github_ops.work_is_terminal(
                repo_github, issue_number, None,
                trust_issue_closed=trust_issue_closed,
            ):
                return False, (
                    f"{repo_name}#{issue_number}: issue is already closed "
                    f"— refusing {kind} dispatch"
                )
        for candidate in candidate_branches:
            if github_ops.work_is_terminal(
                repo_github, issue_number, candidate,
                trust_issue_closed=trust_issue_closed,
            ):
                return False, (
                    f"{repo_name}#{issue_number}: PR for branch "
                    f"{candidate!r} is already merged or closed — refusing "
                    f"{kind} dispatch"
                )

        # #3376/quadraui#2539: bare ancestry alone cannot tell "this
        # branch's own commits already landed" apart from "this branch was
        # cut from the base's tip and never advanced" — require at least
        # one TERMINAL work-like row already recorded on this exact branch
        # before trusting `ahead_by == 0` as evidence of the former. That
        # evidence only exists for a branch the board itself named.
        #
        # #4399: a terminal row is not enough on its own — ADVISORY/
        # REFUSED_PREMISE/REFUSED_POLICY/NEEDS_DECOMPOSITION are each
        # reachable ONLY via a clean, zero-commit exit (see
        # `_ZERO_COMMIT_TERMINAL_STATUSES`'s own comment), so a branch
        # whose only recorded leg landed one of those never actually
        # advanced past its base either — the quadrafiles#191 incident:
        # board-doctor read a never-implemented branch's "nothing to do"
        # terminal row as proof the work was already done, deleted the
        # branch, and stranded the issue. Excluding them here means this
        # check only fires once a row shows the branch had real commits
        # that are now ancestors of base (landed elsewhere, superseded, or
        # squash-merged) — never for a branch that simply never started.
        if branch_has_board_history:
            same_branch_terminal = any(
                a.branch == branch
                and a.status in TERMINAL_STATUSES
                and a.status not in _ZERO_COMMIT_TERMINAL_STATUSES
                for a in work_rows
            )
            if same_branch_terminal:
                from coord.branch_model import (  # noqa: PLC0415
                    resolve_base_branch_for_issue_number,
                )

                base = resolve_base_branch_for_issue_number(
                    repo_cfg, repo_github, issue_number,
                )
                if base:
                    ahead = github_ops.branch_commits_ahead(
                        repo_github, base, branch,
                    )
                    if ahead == 0:
                        return False, (
                            f"{repo_name}#{issue_number}: branch {branch!r}'s "
                            f"head is an ancestor of {base!r} — nothing left "
                            f"to {kind}"
                        )

    if (
        latest is not None
        and latest.status == "refused_premise"
        and latest.type in CLOSES_ISSUE_TYPES
        and latest.completion_summary
        and classify_zero_commit_outcome(latest.completion_summary)
        == "already_done"
    ):
        reopened = bool(repo_github) and _issue_reopened_live(
            repo_github, issue_number
        )
        if not reopened:
            return False, (
                f"{repo_name}#{issue_number}: the latest attempt already "
                "reported already-done for this exact state — refusing "
                f"{kind} dispatch until something changes"
            )

    if entry is not None:
        try:
            counts_for_key = _leg_counts().get(key, {})
        except Exception:  # noqa: BLE001 — fail open, never block on a state-service error
            counts_for_key = {}
        work_leg_count = sum(
            count for leg_type, count in counts_for_key.items()
            if leg_type in WORK_LIKE_TYPES
        )
        legs_since_enqueue = max(work_leg_count - entry.legs_at_enqueue, 0)
        if legs_since_enqueue >= NON_CONVERGENCE_LATCH_THRESHOLD:
            return False, (
                f"{repo_name}#{issue_number}: {legs_since_enqueue} work "
                "leg(s) dispatched since this drive-queue row was last "
                f"declared without converging (>= "
                f"{NON_CONVERGENCE_LATCH_THRESHOLD}) "
                f"{NON_CONVERGENCE_LATCH_MARKER} — latched; only an operator "
                "clearing the drive-queue row (remove && add) lifts this"
            )

    if not work_rows:
        return True, (
            f"{repo_name}#{issue_number}: no work-like assignment on record "
            f"— nothing for {kind} to rework"
        )

    return True, f"{repo_name}#{issue_number}: no refusal condition matched"


#: #4036: the three verdicts :func:`conflict_fix_push_ci_verdict` can reach
#: for a PR's live checks right after a conflict-fix leg pushed a rebase —
#: see that function's own docstring for what distinguishes them.
CONFLICT_FIX_PUSH_CI_RED = "red"
CONFLICT_FIX_PUSH_CI_PENDING = "pending"
CONFLICT_FIX_PUSH_CI_GREEN = "green"


def conflict_fix_push_ci_verdict(check_conclusions: Sequence[str]) -> str:
    """Classify a just-pushed conflict-fix branch's live checks for
    :func:`requeue_after_conflict_fix`'s own gate (#4036): is it SAFE to
    remove-then-re-add the drive-queue row right now, or must the whole
    requeue wait for CI to settle first?

    *check_conclusions* is each check's bare ``conclusion`` string — the
    same vocabulary :class:`coord.queue_diagnose.CheckReading.conclusion`
    already uses (``"success"`` | ``"failure"`` | ``"pending"`` |
    ``"unknown"``), passed as plain strings rather than that dataclass so
    this module needs no import from :mod:`coord.queue_diagnose` — which
    already imports FROM this module (:func:`is_fix_round_ceiling_blocked`),
    and a cycle neither side needs. Empty (no checks reported yet, right
    after a push) reads the same as any check still ``"pending"`` — safe to
    wait on, never upgraded to green on an absent reading.

    Three verdicts:

    * :data:`CONFLICT_FIX_PUSH_CI_RED` — at least one check has FAILED.
      Requeuing a pushed "fix" whose own CI is red would just restart the
      row on a commit that has not actually fixed anything; the caller
      must leave it for the alert tier instead of requeuing a broken head.
    * :data:`CONFLICT_FIX_PUSH_CI_PENDING` — nothing failed, but at least
      one check is still running, none have reported in yet, or an
      ``"unknown"`` reading leaves the picture incomplete (never upgraded
      to green on an unconfirmed reading — the same fail-closed rule every
      other live-evidence read in this fleet follows). The caller must
      defer the whole remove-then-re-add to a LATER sweep rather than
      drop the row now and risk the #2377/#3539 refusal a mid-flight
      ``coord drive-queue add`` would otherwise hit.
    * :data:`CONFLICT_FIX_PUSH_CI_GREEN` — every check completed and none
      failed: safe to requeue right now.
    """
    conclusions = list(check_conclusions)
    if any(c == "failure" for c in conclusions):
        return CONFLICT_FIX_PUSH_CI_RED
    if not conclusions or any(c != "success" for c in conclusions):
        return CONFLICT_FIX_PUSH_CI_PENDING
    return CONFLICT_FIX_PUSH_CI_GREEN


class ConflictFixRequeueResult(TypedDict):
    """:func:`requeue_after_conflict_fix`'s return shape."""

    requeued: bool
    detail: str


def requeue_after_conflict_fix(
    repo_name: str,
    issue_number: int,
    *,
    ci_verdict: str,
) -> ConflictFixRequeueResult:
    """#4036: put a ceiling-blocked drive-queue row that a conflict-fix
    leg just pushed a resolution for BACK at its original position, with
    its original ``after=``/machine/hold/fix-round-override edges intact,
    once (and only once) its new head's checks have actually settled.

    *ci_verdict* is the caller's ALREADY-COMPUTED
    :func:`conflict_fix_push_ci_verdict` reading for this row's live PR —
    this function never probes GitHub itself (that stays the caller's
    job, same impure/pure split :mod:`coord.board_doctor` uses throughout):

    * :data:`CONFLICT_FIX_PUSH_CI_PENDING` — refuses outright, with NO
      board mutation at all: the row is left exactly where it was (still
      ``blocked``, still queued, nothing removed), so the caller's next
      sweep simply tries again — "retried later", never "dropped". This
      is the one case the #2377/#3539 ``coord drive-queue add`` CLI
      refusal (``"its checks are not all green"``) could otherwise strand
      an operator's manual remove+re-add on; going through this function
      instead of that CLI path means pending checks are never confused
      with a genuinely dead PR in the first place.
    * :data:`CONFLICT_FIX_PUSH_CI_RED` — also refuses with no mutation:
      the conflict-fix's own push did not actually produce a green head,
      so requeuing it would just restart Test/Review on a commit that is
      already known broken. Left for the alert tier instead.
    * :data:`CONFLICT_FIX_PUSH_CI_GREEN` — resets the issue's smoke AND
      review stage (`coord.state.reset_work_test_state`/
      `reset_work_review_state` — the verdict either one recorded was for
      the PRE-fix head, which no longer exists), confirms that reset
      against a fresh board read, then delegates the actual remove+re-add
      to `coord.board_doctor_permissions.sweep_drive_queue_requeue` — the
      ONE sweep-authorized way to express "take this row down and put it
      back exactly as declared" (#2096: this function used to hand-roll a
      second, field-for-field copy of that same declaration snapshot;
      going through the shared primitive instead means every #1757
      deploy-gate / `authorize_sweep_action` / post-write-confirmation
      guard that primitive already enforces applies here too, with no
      second implementation to drift out of sync with it).

    Returns ``requeued=False`` (never raises) for every refusal shape
    above, for "not in the drive queue" (nothing to requeue — a row an
    operator already removed by hand), for a reset that could not be
    confirmed, and for any `SweepPermissionError`/`SweepWriteNotConfirmedError`
    the delegated requeue raises (a gate mid-flight, a validation refusal, an
    unconfirmed write) — the caller's convergence counter is the thing that
    escalates a row stuck in any of these states, not an exception from here.
    """
    if ci_verdict == CONFLICT_FIX_PUSH_CI_PENDING:
        return ConflictFixRequeueResult(
            requeued=False,
            detail=(
                f"{repo_name}#{issue_number}: checks on the conflict-fix's "
                "push are still running — waiting for them to settle "
                "before requeuing; this will be retried on a later sweep"
            ),
        )
    if ci_verdict == CONFLICT_FIX_PUSH_CI_RED:
        return ConflictFixRequeueResult(
            requeued=False,
            detail=(
                f"{repo_name}#{issue_number}: checks on the conflict-fix's "
                "push came back red — leaving the row for the alert tier "
                "instead of requeuing a still-broken head"
            ),
        )

    from coord.board_doctor_permissions import (  # noqa: PLC0415
        SweepPermissionError,
        SweepWriteNotConfirmedError,
        sweep_drive_queue_requeue,
    )
    from coord.state import (  # noqa: PLC0415
        build_board,
        get_drive_queue_entry,
        reset_work_review_state,
        reset_work_test_state,
    )

    if get_drive_queue_entry(repo_name, issue_number) is None:
        return ConflictFixRequeueResult(
            requeued=False,
            detail=(
                f"{repo_name}#{issue_number} is not in the drive queue — "
                "nothing to requeue"
            ),
        )

    # #4036: the conflict-fix's push moved the branch's head — any
    # smoke/review verdict recorded against the PRE-fix head no longer
    # covers the code actually sitting on the branch now. Reset BEFORE
    # the requeue, and CONFIRM it against a fresh board read (#2096: a
    # reported outcome must come from an observation taken after the
    # write, never from `reset_work_test_state`/`reset_work_review_state`'s
    # own row-matched rowcount, which proves only that the WHERE clause
    # matched something, not that the value actually changed) — a row
    # re-added with a stale verdict still attached would requeue it
    # straight into the merge gate's own approval.
    reset_work_test_state(repo_name, issue_number)
    reset_work_review_state(repo_name, issue_number)
    board = build_board()
    still_stale = sorted(
        a.assignment_id or ""
        for a in list(board.active) + list(board.completed)
        if a.repo_name == repo_name
        and a.issue_number == issue_number
        and a.type in ("work", "plan")
        and (
            a.review_state not in (None, "pending")
            or a.review_verdict is not None
            or a.test_state is not None
        )
    )
    if still_stale:
        return ConflictFixRequeueResult(
            requeued=False,
            detail=(
                f"{repo_name}#{issue_number}: the pre-fix smoke/review "
                "verdict could not be confirmed cleared on re-read for "
                f"{', '.join(still_stale)} — leaving the row queued for a "
                "later sweep rather than requeue it with a stale verdict "
                "still attached"
            ),
        )

    try:
        outcome = sweep_drive_queue_requeue(repo_name, issue_number)
    except (SweepPermissionError, SweepWriteNotConfirmedError) as exc:
        return ConflictFixRequeueResult(
            requeued=False,
            detail=f"{repo_name}#{issue_number}: {exc}",
        )
    if not outcome.get("requeued"):
        return ConflictFixRequeueResult(
            requeued=False,
            detail=outcome.get(
                "detail", f"{repo_name}#{issue_number}: requeue did not land",
            ),
        )
    return ConflictFixRequeueResult(
        requeued=True,
        detail=(
            f"{outcome.get('detail', '')}, smoke/review stage reset for "
            "the new head"
        ),
    )


#: #4563 (quadraui#4103): how many CONSECUTIVE no-op conflict-fix legs a
#: branch tolerates before the drive stops relaunching that leg type and
#: routes to a ci-fix (red CI) or an escalation (anything else) instead.
#: Two, not one — a single no-op can be a live race (the leg ran while CI
#: was still settling, or another actor pushed a fix between the probe and
#: the dispatch), so one no-op alone is not yet evidence of a stuck loop;
#: two in a row against an UNCHANGED head is.
CONFLICT_FIX_NOOP_STREAK_CEILING = 2

#: #4563: the three things a drive can do once a branch's conflict-fix
#: no-op streak reaches :data:`CONFLICT_FIX_NOOP_STREAK_CEILING` — see
#: :func:`next_action_for_conflict_fix_noop_streak`.
CONFLICT_FIX_ACTION_CONFLICT_FIX = "conflict-fix"
CONFLICT_FIX_ACTION_CI_FIX = "ci-fix"
CONFLICT_FIX_ACTION_ESCALATE = "escalate"
#: Nothing further to do THIS tick — the streak is over ceiling, CI is not
#: red, and this branch has already been escalated once (see
#: :func:`is_conflict_fix_noop_escalated_reason`) — never re-escalated on
#: every subsequent tick just because the same stuck state persists.
CONFLICT_FIX_ACTION_NONE = "none"

#: Marker :func:`conflict_fix_noop_escalation_reason` stamps into the
#: escalation text, and :func:`is_conflict_fix_noop_escalated_reason` reads
#: back — same "write a recognisable marker, read it back with a substring
#: check" convention as :data:`_PERMANENT_BLOCK_MARKERS`/
#: `is_fix_round_ceiling_reason`, so a caller can tell "already escalated
#: this streak, don't do it again" from the reason text alone, with no new
#: persisted column.
CONFLICT_FIX_NOOP_ESCALATE_MARKER = "(#4563)"


def conflict_fix_leg_was_noop(
    *, head_unmoved: bool, mergeable: bool | None,
) -> bool:
    """#4563: did a just-finished ``type="conflict-fix"`` leg accomplish
    nothing?

    Two conditions, BOTH required:

    * *head_unmoved* — the branch's head never moved, so no commit/rebase
      was ever pushed. This is the SAME verdict
      :func:`coord.reconcile._head_unmoved_verdict` already computes (a
      fresh GitHub read compared against the SHA recorded at dispatch) —
      deliberately taken as a plain ``bool`` rather than re-derived from a
      pair of SHAs here, so there is exactly one function in this codebase
      that answers "did this leg's branch move?" Two answers to that
      question is how the #3871/#3887 head-unmoved park/redispatch path
      and this streak logic could disagree about the very same leg.
    * *mergeable* reads ``True`` — GitHub's OWN confirmed verdict
      (:func:`coord.github_ops.check_pr_mergeable`'s vocabulary) that there
      is no content conflict for a conflict-fix leg to resolve in the
      first place.

    Both are checked because a head that moved IS real progress regardless
    of the mergeable reading (a rebase that landed but whose push raced a
    fresh GitHub mergeability recompute), and an unmoved head is not
    automatically a no-op either — ``mergeable=False``/``None`` both leave
    open the possibility the leg correctly found a conflict it could not
    yet resolve (a merge race, a capability gap), which is a REAL failure
    to surface on its own terms, not silently folded into "no-op".

    quadraui#4103: four conflict-fix legs in a row against a branch whose
    head never moved, dispatched onto a PR that was mergeable the entire
    time — the real problem (red CI) was never a conflict at all, but
    every one of those legs still counted as a completed relaunch.
    """
    if not head_unmoved:
        return False
    return mergeable is True


def update_conflict_fix_noop_streak(streak: int, leg_was_noop: bool) -> int:
    """#4563: the branch's new consecutive-no-op count after one more
    conflict-fix leg finishes, given *streak* (the count BEFORE this leg)
    and *leg_was_noop* (:func:`conflict_fix_leg_was_noop`'s verdict for it).

    A leg that moved the head or resolved a real conflict is progress —
    resets the streak to ``0``, exactly like any other retry counter in
    this module (:data:`QueueEntry.resumes`, ``attempts``) resets once the
    condition it is counting actually changes. A no-op extends it by one.
    """
    return streak + 1 if leg_was_noop else 0


def next_action_for_conflict_fix_noop_streak(
    streak: int, *, ci_red: bool, already_escalated: bool = False,
) -> str:
    """#4563: what the drive should do next for a branch carrying
    *streak* consecutive no-op conflict-fix legs (:func:`
    update_conflict_fix_noop_streak`).

    * Below :data:`CONFLICT_FIX_NOOP_STREAK_CEILING`:
      :data:`CONFLICT_FIX_ACTION_CONFLICT_FIX` — still worth one more try;
      a single no-op is not yet distinguishable from a live race (see
      that constant's own comment).
    * At or past the ceiling, with *ci_red* ``True``:
      :data:`CONFLICT_FIX_ACTION_CI_FIX` — the conflict-fix legs found
      nothing to do because there was never a conflict; red CI on the
      branch's own tests is the actual, fixable problem.
    * At or past the ceiling, CI not red, and not yet escalated:
      :data:`CONFLICT_FIX_ACTION_ESCALATE` — no conflict, no red CI, and
      relaunching the same leg type has already proven twice it does
      nothing; this needs a human decision, not a third identical leg.
    * At or past the ceiling, CI not red, and *already_escalated* is
      ``True``: :data:`CONFLICT_FIX_ACTION_NONE` — already escalated once
      for this streak; escalating again on every subsequent tick just
      because the same stuck state persists would only page the same
      operator repeatedly for the same, already-reported fact.
    """
    if streak < CONFLICT_FIX_NOOP_STREAK_CEILING:
        return CONFLICT_FIX_ACTION_CONFLICT_FIX
    if ci_red:
        return CONFLICT_FIX_ACTION_CI_FIX
    if already_escalated:
        return CONFLICT_FIX_ACTION_NONE
    return CONFLICT_FIX_ACTION_ESCALATE


def conflict_fix_noop_escalation_reason(leg_identifiers: Sequence[str]) -> str:
    """#4563: the escalation text for
    :data:`CONFLICT_FIX_ACTION_ESCALATE`, naming *leg_identifiers* — the
    session names/assignment ids of the no-op legs themselves — so an
    operator reading the alert sees exactly which legs ran for nothing,
    not just a bare count. Carries :data:`CONFLICT_FIX_NOOP_ESCALATE_MARKER`
    so :func:`is_conflict_fix_noop_escalated_reason` can recognise this
    exact escalation on a later tick and refuse to repeat it.
    """
    names = (
        ", ".join(leg_identifiers) if leg_identifiers else "its recent conflict-fix legs"
    )
    # #4563 review (nit): an empty *leg_identifiers* has no observed count
    # to report — say "unknown" rather than fabricating one from the
    # ceiling constant, which a caller passing no identifiers never
    # actually confirmed.
    count = str(len(leg_identifiers)) if leg_identifiers else "unknown"
    return (
        f"{count} consecutive conflict-fix leg(s) ({names}) finished with "
        "the branch head unchanged and no conflict for them to resolve, "
        "and CI is not red — this needs a human decision, not another "
        f"conflict-fix relaunch {CONFLICT_FIX_NOOP_ESCALATE_MARKER}"
    )


def is_conflict_fix_noop_escalated_reason(reason: str | None) -> bool:
    """#4563: does *reason* already carry
    :func:`conflict_fix_noop_escalation_reason`'s own marker — i.e. has
    this branch's no-op streak already been escalated once?

    Marker-based, same convention as :func:`is_fix_round_ceiling_reason`:
    the one function that writes the marker is the one this reads it back
    from, so a substring check is exact, never a heuristic guess.
    """
    if not reason:
        return False
    return CONFLICT_FIX_NOOP_ESCALATE_MARKER in reason


def is_checks_stale_race_giveup_reason(reason: str | None) -> bool:
    """#3859: does *reason* name a drive-session give-up whose LAST diagnostic
    was CI staleness — the exhausted-merge-attempts shape (:data:`_die`'s
    ``"merge attempted N times without landing"`` wording, embedded verbatim
    in this module's own ``is_fix_round_ceiling_reason``/#2972 sibling), but
    with the quoted diagnostic itself naming
    :data:`coord.merge_queue.CI_STALE_PREFIX` rather than a real conflict or
    a red check.

    This is the quadraui#1961 shape: the drive burned its entire
    ``max_merge_attempts`` budget losing a race against sibling merges
    landing on the SAME repo faster than this PR's re-run CI could finish —
    never a problem WITH the branch. Marker-based, same convention as
    :func:`is_fix_round_ceiling_reason`: both substrings are stamped
    verbatim by the code paths that produce them (``_die`` and
    :func:`coord.merge_queue.ci_stale_reason` respectively), so a substring
    check is exact, not a heuristic guess.
    """
    if not reason:
        return False
    from coord.merge_queue import CI_STALE_PREFIX  # noqa: PLC0415

    return "merge attempted" in reason and CI_STALE_PREFIX in reason


def checks_stale_race_giveup_for_issue(repo_name: str, issue_number: int) -> bool:
    """#3859: has THIS ``(repo, issue)``'s drive-queue row already given up
    with the quadraui#1961 checks-stale-race shape (:func:`
    is_checks_stale_race_giveup_reason`)?

    Mirrors :func:`fix_round_ceiling_blocked_for_issue` exactly — same
    live-state read, same "no row at all reads as nothing to act on" rule —
    so a caller asking this question never re-derives the row lookup.
    """
    from coord.state import get_drive_queue_entry  # noqa: PLC0415

    row = get_drive_queue_entry(repo_name, issue_number)
    if row is None:
        return False
    entry = QueueEntry.from_row(row)
    return entry.state == STATE_BLOCKED and is_checks_stale_race_giveup_reason(
        entry.last_reason
    )


def is_merge_attempts_exhausted_giveup_reason(reason: str | None) -> bool:
    """#4483: does *reason* name the PLAIN exhausted-merge-attempts give-up
    — ``_reconcile_running``'s ordinary ``retry``/``exhausted`` ceiling
    (``attempts >= effective_max_attempts``, below) landing on a death whose
    own last diagnostic was :data:`_die`'s ``"merge attempted N times
    without landing"`` wording — as opposed to either of this exact wording's
    two ALREADY-handled narrower siblings:

    * :func:`is_fix_round_ceiling_reason` — the SEPARATE ``(#2972)`` lifetime
      fix-round budget, which can give up on a merge-stage death WITHOUT
      ever reaching the plain retry/exhausted ceiling this predicate matches
      (see ``_reconcile_running``'s own ordering: the ``(#2972)`` check runs
      first).
    * :func:`is_checks_stale_race_giveup_reason` — the narrower quadraui#1961
      shape, where the quoted diagnostic ALSO names
      :data:`coord.merge_queue.CI_STALE_PREFIX`.

    This is the quadraui#3885 shape: a drive right after a conflict-fix
    rebase restarted CI spent its whole ``--max-merge-attempts`` budget
    against checks that were still genuinely running (never a problem with
    the branch, never a sibling-merge race, never a lifetime fix-round
    ceiling) — and nothing before this predicate recognised that row as
    worth a fresh look once CI actually finished. Marker-based, same
    convention as its two siblings: ``_die``'s exact wording is stamped
    verbatim by the one branch that produces it, so a substring check is
    exact, not a heuristic guess. Deliberately excludes a reason ALSO
    matching either sibling predicate, so a row stays classified by the
    MORE SPECIFIC shape wherever one applies (:func:`coord.board_doctor.
    _reclassify_ceiling_blocked`/:func:`coord.board_doctor.
    _reclassify_checks_stale_race` already get first look at those).
    """
    if not reason:
        return False
    if "(#2972)" in reason:
        return False
    if is_checks_stale_race_giveup_reason(reason):
        return False
    return "merge attempted" in reason


def merge_attempts_exhausted_blocked_for_issue(repo_name: str, issue_number: int) -> bool:
    """#4483: has THIS ``(repo, issue)``'s drive-queue row already given up
    with the plain exhausted-merge-attempts shape (:func:`
    is_merge_attempts_exhausted_giveup_reason`)?

    Mirrors :func:`checks_stale_race_giveup_for_issue`/
    :func:`fix_round_ceiling_blocked_for_issue` exactly — same live-state
    read, same "no row at all reads as nothing to act on" rule — so a
    caller asking this question never re-derives the row lookup.
    """
    from coord.state import get_drive_queue_entry  # noqa: PLC0415

    row = get_drive_queue_entry(repo_name, issue_number)
    if row is None:
        return False
    entry = QueueEntry.from_row(row)
    return entry.state == STATE_BLOCKED and is_merge_attempts_exhausted_giveup_reason(
        entry.last_reason
    )


def is_permanent_block_reason(text: str | None) -> bool:
    """Whether *text* names a cause of `blocked` that #2230's sweep must
    never re-check — **relaunching the drive session cannot change the
    outcome**, whether that is because the block is truly permanent
    (#1844/#2019/#2972) or because, #3522, the real remedy already runs
    entirely outside this sweep's relaunch loop (a dedicated reword-commit
    worker dispatched straight from the merge gate) and a resume here could
    only duplicate that spend, never substitute for it.

    Marker-based, the same convention `coord.gate_a.is_gate_a_refusal_reason`
    uses for the analogous Gate-A classification: cheap, and correct even
    though neither `_reconcile_running` branch persists a typed "why" column
    of its own — the prose those two branches write into `last_reason` is the
    only durable record a later tick has to go on.
    """
    if not text:
        return False
    return any(marker in text for marker in _PERMANENT_BLOCK_MARKERS)


def _blocked_resume_ceiling_remedy_command(entry: QueueEntry) -> str:
    """The exact `remove`+`add` command for *entry*, once a `blocked` row's
    OWN dispatch failure has hit :data:`MAX_BLOCKED_RESUMES` and the
    oscillation ceiling stops offering it a further auto-resume (#4310).

    Every `oscillating` reconcile in this module ("staying blocked rather
    than oscillating") is this exact shape: the cause is NOT the row's
    `after=` graph (:func:`_reconcile_blocked_after` — which, since #4310,
    never spends a resume for a purely pre-req-driven cycle and so never
    reaches this ceiling at all) — it is a real dispatch failure of this
    row's own that keeps recurring. Naming the literal command here, the
    same shape :func:`unreachable_wait_remedy_command` already uses for
    its own ceiling, means an operator reading `last_reason` never has to
    go translate "look at what keeps reblocking it" into the actual
    command themselves.
    """
    return (
        f"coord drive-queue remove {entry.repo} {entry.issue} && "
        f"coord drive-queue add {entry.repo} {entry.issue}"
    )


def is_test_stage_routing_dead_end_reason(reason: str | None) -> bool:
    """#3695: does *reason* name the ONE `(#2019)` dead-end shape this
    module's blocked-sweep is allowed to re-check — a Test-stage dispatch
    that found no routable machine (``coord.smoke.dispatch_smoke``'s
    ``(#1672)`` "blocked" verdict, `coord.dead_end`'s ``test_stage_blocked``
    shape) — as opposed to every other `(#2019)` dead-end shape, all of
    which stay genuinely permanent.

    `coord.dead_end.detect_dead_end`'s ``test_stage_blocked`` branch writes
    ONE of two mutually exclusive cause sentences into the final `last_reason`
    it hands back: the #1672 "found no capability-matched machine" sentence
    (which always carries BOTH the `(#1672)` and `(#2019)` markers together),
    or the #2272 "N legs in a row never printed a SMOKE: verdict" mute-legs
    sentence (which carries only `(#2272)`, neither of the other two). Only
    the first is a *fleet-state* cause — a machine that was busy, briefly
    failed a health probe, or was paused/cordoned, all of which can self-
    clear within minutes — so this predicate requires both `(#1672)` and
    `(#2019)` AND excludes `(#2272)`, rather than keying on `(#1672)` alone:
    a bare substring match on `(#1672)` would also fire on #3695's OWN
    auto-clear reason text below (which quotes the original #1672 cause
    for the operator's benefit) on a later tick, which is exactly the kind
    of self-referential false-positive a marker predicate must not have.

    `test_stage_human_attended` (`coord.dead_end`'s other #1672-adjacent
    shape) and every non-Test-stage `(#2019)` dead end (`(#1844)` guard
    refusals, `(#2972)` fix-round ceilings, `after=` prerequisite blocks)
    carry neither `(#1672)` nor this combination, so they fall through
    untouched — unaffected by this predicate, exactly as the issue requires.
    """
    if not reason:
        return False
    return "(#1672)" in reason and "(#2019)" in reason and "(#2272)" not in reason


# How many times #2230's sweep may resume the SAME blocked entry back to
# `waiting` before it stops trying and leaves the entry blocked for an
# operator. Without a ceiling, an entry whose gate reading itself flaps (CI
# genuinely green, then genuinely red, then green again; a live re-check
# racing an in-flight `coord merge` attempt) would oscillate blocked/waiting
# forever — spending a fresh `coord drive` launch each cycle and burying any
# real signal in churn, exactly the failure mode the issue warns a naive
# "retry everything" sweep would create. 3 is deliberately small: a gate that
# clears and then reblocks three separate times is itself the interesting
# fact, not something more retries will resolve — see `QueueEntry.resumes`
# and the `oscillating` reconcile outcome `_reconcile_blocked` produces once
# the ceiling is reached.
MAX_BLOCKED_RESUMES = 3

# #3536: default cap on how many CONFIRMED-CLEAR `blocked`-entry resumes/
# merge-only releases one `plan_tick` call grants per repo, from EITHER
# `_reconcile_blocked`'s gate-clear check (#2230) or `_reconcile_blocked_
# after`'s `after=` prereq-chain resume (#2362/#2756) -- a latch clearing
# for a whole repo's worth of `blocked` rows at once (#3386's baseline-red
# gate, cleared by #3532) and a single landed prereq clearing every row
# chained `--after` it are the SAME synchronized-poll shape, so both count
# against one cap. Either one otherwise releases every row on the SAME
# tick -- each then driving its own live `gh` re-checks on the very next
# poll, which is exactly the pattern that trips GitHub's secondary rate
# limit fleet-wide (the 2026-10-02 incident). 2 is deliberately small:
# large enough that a single or double blocked entry (the overwhelming
# common case, and every pre-#3536 test fixture) still resumes in the same
# tick it clears, small enough that a dozen-row mass clear spreads over
# several ticks instead of one. `None`/`0` disables the cap entirely
# (unstaggered, pre-#3536 behaviour) — see `plan_tick`'s
# `max_resumes_per_tick_per_repo` parameter.
DEFAULT_MAX_RESUMES_PER_TICK_PER_REPO = 2

# ── deploy-gate states (#1757) ───────────────────────────────────────────────
#
# `hold_state` is the gate's LIFECYCLE, orthogonal to the entry's queue
# `state`.  A gate is `armed` from the moment the operator declares it
# (`coord drive-queue add --hold-after`, written by `enqueue_drive_queue`),
# `fired` the tick the entry reaches `done`, and `released` once a human ran
# `coord drive-queue resume` or the entry's `resume_when` probe exited 0.
# `''` means the entry carries no gate at all.
#
# The queue is held for exactly as long as SOME entry sits at `fired` — the
# release, not the entry leaving the queue, is what unblocks the successors.
HOLD_NONE = ""
HOLD_ARMED = "armed"
HOLD_FIRED = "fired"
HOLD_RELEASED = "released"

# ── deploy-gate scope (#2186) ────────────────────────────────────────────────
#
# ORTHOGONAL to `hold_state` above: `hold_state` is WHETHER the gate is
# currently closed, `hold_scope` is WHAT it closes when it is.
#
# `entry` (the default) is the narrow, correct-by-default reading: the gate
# holds only entries that name the gated key in their OWN `after=` — the
# actual dependents, resolved by `_resolve_prereqs` below. Everything else in
# the queue is evaluated and can launch in the same tick.
#
# `fleet` is the pre-#2186 behaviour, kept available for the genuine
# whole-fleet case (a rename, a schema migration) where nothing anywhere may
# launch until a human clears it — declared explicitly (`--scope=fleet` at
# `add` time), never the default, because the default silently costing four
# unrelated repos a day of idle is exactly the incident #2186 closes.
HOLD_SCOPE_ENTRY = "entry"
HOLD_SCOPE_FLEET = "fleet"

# ── apply-verdict (#3236) ────────────────────────────────────────────────────
#
# `hold_state` says WHETHER a gate is closed; `apply_verdict` says WHAT
# happened the ONE time it was fired for a terraform-flavored entry —
# specifically, whether `terraform apply` actually ran. Before this, the only
# signal a fired gate carried was `hold_state`, and `hold_state == "released"`
# meant nothing more than "something told the queue to keep going" — a bare
# `coord drive-queue resume` releases the SAME gate a confirmed, successful
# apply does, so "merged" and "applied" were indistinguishable from the board
# alone (the exact #2096 "unconfirmed success" shape: a release inferred from
# an operator's say-so, never from an observation taken AFTER the apply
# actually ran). `apply_verdict` is that missing observation, recorded
# explicitly by `coord drive-queue apply-verdict --applied|--apply-failed`
# (see `coord.commands.drive_queue.drive_queue_apply_verdict`) — never
# inferred from `hold_state` alone. `''` (unset) is the default for every row
# predating this column and for a gate nobody has recorded a verdict against
# yet; see :func:`apply_gate_status` for the tri-state (plus "not yet merged")
# reading every surface renders through.
APPLY_NONE = ""
APPLY_APPLIED = "applied"
APPLY_FAILED = "apply_failed"

# Apply-gate tri-state codes `apply_gate_status` returns — distinct from
# `APPLY_*` above (which are the STORED verdict values): these also cover
# "no gate at all" and "armed but not fired yet", neither of which is a real
# verdict.
APPLY_STATUS_NONE = ""
APPLY_STATUS_PENDING = "pending"
APPLY_STATUS_MERGED_NOT_APPLIED = "merged_not_applied"

# Wall-clock ceiling for one `resume_when` run.  The shell enforces it; it
# lives here so the CLI's help text, the alert prose and the test all quote one
# number.  A wedged probe must never wedge the tick (a tick that stops running
# is indistinguishable from a queue with nothing to do — #1616's lesson).
RESUME_PROBE_TIMEOUT_SECONDS = 5.0

# Launch attempts a single entry gets before it is blocked and escalated.  An
# attempt is only consumed when a launched drive DIED without landing the work
# — a deferral (pre-req not satisfied yet) never touches it, and neither does
# an unsatisfiable pre-req.
DEFAULT_MAX_ATTEMPTS = 2

# #2604: the `--max-fix-rounds` a TICK-LAUNCHED drive gets when neither the
# entry (`QueueEntry.max_fix_rounds`) nor `pipeline.max_fix_rounds` names one
# — deliberately LOWER than `coord drive`'s own interactive default of 3
# (`coord.commands.drive.drive`'s `--max-fix-rounds` Click option). The
# economics genuinely differ: an attended third round costs a human a few
# minutes of noticing nothing changed; an unattended one costs a queue slot
# for however long that round runs, with the model already escalated to opus
# by round two. The #2604 incident this closes was exactly a false-red
# confirmation-suite kill burning a 20-minute opus round on an already-green
# branch, unwatched, before a human happened to look. See
# :func:`effective_max_fix_rounds` for the full resolution order and
# `docs/DRIVE_QUEUE.md` for the operator-facing note on the divergence.
DEFAULT_TICK_MAX_FIX_ROUNDS = 2

# #2363: the WIDER ceiling for one specific drive-death signature — an
# acceptance-author or plain work session that exited DONE/ADVISORY claiming
# success while its branch carried zero commits (see
# `_is_empty_branch_death_reason`). Every recorded instance of this shape in
# `~/.coord/queue-block-log.jsonl` self-healed 0% of the time inside
# `DEFAULT_MAX_ATTEMPTS` (2) — `claude-coordinator#2283`, `#2348`;
# `coord-portal#74` (×2); `space-invaders#1`, `#3` — every one needed a
# by-hand `operator_removed` after exactly 2 attempts, and the by-hand
# recovery is `coord acceptance author <repo> <tracking> --issue <n>` (or a
# bare `coord drive`) — the exact command the queue already tried and could
# just try again itself. Unlike a CI signal (`is_ci_infra_reason` et al in
# `coord.merge_queue`), there is no free, passive re-check here — the only
# way to learn whether a retry would succeed is to actually spend one — so
# the fix is a WIDER attempt budget for this signature alone, not a global
# increase: every other death reason keeps `DEFAULT_MAX_ATTEMPTS` unchanged.
# Still finite: once THIS budget is also exhausted, the entry blocks with
# the same diagnosis-and-recovery instructions it has today (#1526/#2273
# discipline — no silent infinite retry).
EMPTY_BRANCH_MAX_ATTEMPTS = 6

# ── retry spacing (#2273) ────────────────────────────────────────────────────
#
# 2026-08-15: quadraui#508 and coord-portal#83 each spent their ENTIRE
# two-attempt budget inside a ~6-minute window (`launched_at` 16:19:21Z,
# gave-up 16:25:28Z) — a hand re-run of the identical `coord assign` command
# 18 minutes later succeeded first try. Nothing about the transient was
# unusually long; what failed was the queue's own pacing. Before this, the
# ONLY thing standing between a `retry` reconcile and the very next tick
# relaunching the SAME entry was #1794's startup grace window — and that
# guard exists to let a CONFIDENTLY-dead drive relaunch fast (see this
# module's docstring and `DRIVE_STARTUP_GRACE_SECONDS`'s comment), not to
# pace a plain `exit_code=1` with no distinguishing evidence at all. Two
# attempts fired minutes apart is not a retry policy against a transient —
# it is two samples of the same short window. #1894's asymmetry applies
# unchanged: a wasted retry costs latency, a prematurely parked entry costs a
# human.
#
# So a died entry's NEXT launch is now paced by wall-clock spacing, not just
# by tick cadence — see `_retry_backoff_reason`. Indexed by how many attempts
# have already died (1-based: the backoff BEFORE attempt N+1, spent after N
# attempts), clamped to the last entry for any `--max-attempts` larger than
# this table. 1 minute is comfortably longer than a single poll/tick cycle,
# so the same blip cannot be sampled twice in a row; 20 minutes is the same
# order of magnitude `PARK_STALE_SECONDS` uses for "give a transient more
# real time before trusting a frozen reading" — a related judgment call about
# how long is long enough to stop blaming the clock.
RETRY_BACKOFF_SECONDS: tuple[float, ...] = (60.0, 300.0, 1200.0)

# #2273 direction 2: a died launch that never produced a board-visible
# assignment for this issue at all gets AT LEAST this much backoff, whatever
# `RETRY_BACKOFF_SECONDS` alone would have said — see
# `_dispatch_produced_nothing`. This is the "assignment_id IS NULL" signal
# the issue names: a launch that never got as far as creating an assignment
# has no code-derived evidence behind its failure whatsoever (the
# transient-vs-real classification the issue also asks for needs stderr
# capture this queue does not have yet — a separate, harder prerequisite);
# widening the spacing is the cheap, available approximation of "treat this
# as infrastructure, not a work failure" that does not require it.
#
# Why widen the spacing instead of exempting this class from spending an
# attempt at all (which would let a pure dispatch failure retry forever,
# never reaching `blocked`/escalation)? Because the same "no code-derived
# evidence" fact that makes a dispatch failure LOOK transient also makes it
# indistinguishable from a persistently-broken entry — bad machine config, an
# unreachable host, a `coord assign` invocation that will fail identically
# every time — and exempting it outright would spin such an entry forever
# with no operator ever notified, which is exactly the "worse than nothing"
# failure mode #2230's own docstring warns a naive always-forgive rule
# produces. Widening the spacing buys a transient condition real time to
# clear while still letting the existing `max_attempts` ceiling catch a
# genuinely-broken entry and escalate it, same as any other death.
#
# #3145 raised this from 300.0: `DEFAULT_MAX_ATTEMPTS` is 2, so this single
# gap is the ENTIRE budget between a died launch's first and last chance —
# and on 2026-09-05 both of vimcode#821's fix-dispatch attempts (a bare
# `httpx` timeout, `assign()` never reached, so `_dispatch_produced_nothing`
# is true) landed inside ONE dellserver agent stall and burned the whole
# budget, landing the row in `blocked` with no code-side evidence at all —
# recoverable only by a manual `drive-queue remove` + `add`. 300s was
# narrower than `coord.agent.PRE_STASH_BUILD_TIMEOUT_SECONDS` (600s), the
# ceiling on the single best-documented cause of a same-agent stall, so a
# same-spacing retry could (and did) land inside the very stall it was
# retrying. 660.0 clears that 600s worst case with a 60s margin: a
# dispatch-only death's next attempt is now guaranteed to fire only after
# any single such stall has already ended, so it either succeeds or fails
# for a genuinely different reason — never "recurs within one agent-stall
# window" (this constant cannot see OTHER stall causes — e.g. the shared
# `asyncio.to_thread` pool saturating, or a wedged agent — so it bounds the
# known worst case, not every possible one).
#
# That ordering is the whole point of the number, so it is CHECKED, not just
# documented: `tests/test_drive_queue.py::test_the_dispatch_failure_backoff_
# outlasts_a_pre_stash_build_stall` imports both constants and drives a real
# `plan_tick` at the stall's own ceiling. `coord.agent` is deliberately NOT
# imported here (it is a heavy module on the CLI tick path, and the
# dependency runs agent -> drive_queue, not back); the test carries the
# cross-module link instead, and fails if either side moves alone.
DISPATCH_FAILURE_MIN_BACKOFF_SECONDS = 660.0

# ── the per-repo ceiling (#1972) ─────────────────────────────────────────────
#
# `--max-parallel` is one GLOBAL counter, which makes the queue answer the
# wrong question.  The hazard that forced serialisation in the first place is
# strictly INTRA-repo: a merge stales the Test verdict of every other queued
# branch in that repo, because #1479's freshness keys on the base of the
# branch's own repo.  A vimcode merge cannot stale a quadraui branch.  So repo
# is precisely the boundary along which parallelism is safe — within a repo is
# the risky case, across repos is nearly free.
#
# Counting one global slot conflates the two.  With `--max-parallel 3` and a
# queue of 39 claude-coordinator entries followed by one quadraui entry, the
# tick launches claude-coordinator #2 and #3 — the two launches most likely to
# stale each other — and never reaches the quadraui entry that could have run
# alongside them for free.  Getting the wanted behaviour meant hand-chaining
# `--after` across 38 entries: tedious, fragile, and wrong the moment the queue
# is reordered.
#
# So occupancy is counted per repo as well as globally, and an entry whose repo
# is already at this ceiling DEFERS (position unchanged, no attempt consumed,
# no escalation — a "not yet", exactly like an unsatisfied `after`).  The walk
# then lands naturally on the first entry from a repo that still has headroom.
#
# The default is 1 — today's effective behaviour for the single-repo queues
# that are the common case, since `--max-parallel` itself defaults to 1.  It is
# configurable rather than hardcoded because #1715 (batch revalidation) closed,
# which makes intra-repo parallelism materially less punishing than it was; 0
# disables the per-repo ceiling entirely and restores the pre-#1972 behaviour.
#
# CAVEAT worth stating where the constant lives: per-repo occupancy inherits
# rule 1 above — it is counted from BOARD state, not live sessions (#1660).  A
# drive whose observer died still holds its repo's slot until something
# reconciles it.  That is strictly better than before (a wedged drive now
# blocks one repo instead of the whole queue) but it is also quieter, which is
# why `render_plan` prints the per-repo breakdown and says where it came from.
DEFAULT_MAX_PARALLEL_PER_REPO = 1

# ── the global ceiling's own fleet-shape default (#3388) ────────────────────
#
# `--max-parallel` (the OTHER ceiling, applied before the per-repo one above)
# used to be a constant an operator hand-set in `coord-drive-queue.service` —
# #2012 set it to 3 (the repo count at the time), #2057 raised it to 4 when a
# fourth repo joined and was never touched again. That was tolerable only
# because `--max-parallel-per-repo` defaulted to 1: with one slot per repo,
# `global == repo_count` was the whole invariant, and it was self-evidently
# wrong the moment a repo count changed (a quick `git log` question).
#
# #2573 gave the per-repo ceiling its own `coordinator.yml` knob, which can
# now be raised past 1 — and the invariant silently became
# `global >= repo_count * max_parallel_per_repo` without any constant
# anywhere saying so. At 14 repos and `max_parallel_per_repo=2` against a
# `--max-parallel` still stuck at 4, two repos alone reach the global
# ceiling and every other repo in the fleet is starved, permanently,
# regardless of what is queued (the exact fleet state observed 2026-09-18).
#
# `default_max_parallel` below is that invariant computed fresh every tick
# instead of remembered by a human: enough global room for every repo to
# reach its OWN per-repo ceiling at once. See
# `coord.commands.drive_queue.drive_queue_tick` for where this feeds into
# the flag's actual resolution order (explicit flag > `coordinator.yml`
# `pipeline.max_parallel` > this derivation > `DEFAULT_MAX_PARALLEL` as a
# last-resort fallback when the config itself can't be read).
DEFAULT_MAX_PARALLEL = 1


def default_max_parallel(
    *,
    repo_count: int,
    max_parallel_per_repo: int,
    max_workers_cap: int,
    repo_overrides: Mapping[str, int] | None = None,
) -> int:
    """Derive the drive-queue tick's global ceiling from the fleet's shape.

    The smallest global ceiling that lets every repo reach its OWN per-repo
    ceiling at the same time — the invariant #2012/#2057 tried to maintain
    by hand and lost each time either the fleet or the per-repo ceiling
    changed (see the module-level comment above this function for the
    incident, #3388). With no per-repo overrides that is simply
    ``repo_count * max_parallel_per_repo``.

    *repo_overrides* (#3423) maps a repo name to its OWN ceiling
    (``repos[].max_parallel``), which outranks *max_parallel_per_repo* for
    that repo. The sum is then per repo rather than a single multiplication:
    each overridden repo contributes its own figure and every other repo
    contributes *max_parallel_per_repo*. Getting this wrong is not cosmetic
    — the whole point of #3388's derivation is that the global ceiling must
    be at least the sum of the per-repo ones, or the repos that reach it
    first starve the rest (the 2026-09-18 fleet state), and raising ONE
    repo's ceiling to 2 is exactly the kind of change that would otherwise
    re-introduce that gap.

    A ceiling of ``0`` — whether *max_parallel_per_repo* itself or any one
    repo's override — means that ceiling is disabled (one global counter,
    pre-#1972 behaviour). There is then no finite per-repo figure to sum, so
    this falls back to *max_workers_cap* alone. Either way the result is
    clamped to *max_workers_cap* (``concurrency.max_workers``, the fleet's
    actual worker capacity across every stage, not just drive-queue
    launches) so a large fleet gets a saner DEFAULT, not a promise the
    machines behind it can't keep — a ``max_workers_cap`` of 0 or less is
    "no cap known" and is not applied. Always at least 1: a derivation must
    never produce a ceiling that admits nothing.
    """
    # An override for a repo outside the fleet count (a stale `repos[]`
    # entry the caller filtered out, say) cannot contribute a slot — at most
    # `repo_count` of them are summed, so the total can never exceed what the
    # fleet could actually run.
    overrides = [v for v in (repo_overrides or {}).values() if v is not None][:repo_count]
    disabled = max_parallel_per_repo <= 0 or any(v <= 0 for v in overrides)
    if disabled or repo_count <= 0:
        derived = max_workers_cap
    else:
        derived = sum(overrides) + (repo_count - len(overrides)) * max_parallel_per_repo
    if max_workers_cap > 0:
        derived = min(derived, max_workers_cap)
    return max(1, derived)


# ── #3408: EFFECTIVE ceilings, with provenance ───────────────────────────────
#
# `default_max_parallel` above computes a NUMBER. It does not say which of
# the three possible sources produced it, or what the losing sources said —
# and that second question is the one #3408 exists to answer. The reported
# incident: an operator pushed `pipeline.max_parallel` to `coord-settings`,
# watched it land in `coord config`, and watched the fleet's behaviour not
# change — because a hardcoded `--max-parallel 4` on the systemd unit that
# actually invokes `coord drive-queue tick` outranks it, and nothing said so.
#
# `CeilingResolution` and the two `resolve_*` functions below are the SAME
# resolution order `coord.commands.drive_queue.drive_queue_tick` applies to
# decide what it actually launches — that command calls these directly
# rather than re-deriving the order inline, so `coord config --effective`
# (`coord.commands.setup.config_cmd`) can never show a different answer than
# the tick that enforces it (#2085's "one question, one answer"). The only
# difference between the two call sites is WHERE `override_value` comes
# from: an explicit CLI flag on `drive_queue_tick`'s own invocation, or a
# systemd unit's hardcoded flag for the report (`read_systemd_max_parallel_flags`
# below) — both are "a value that wins over `coordinator.yml` outright",
# which is exactly what `override_source` exists to label.
@dataclass(frozen=True)
class CeilingResolution:
    """One concurrency ceiling's effective value, and where it came from.

    *losing* lists every OTHER source that had an opinion but did not win —
    e.g. ``(("coordinator.yml pipeline.max_parallel", 8),)`` when a flag or
    systemd override beat a `coordinator.yml` value of 8. Empty when nothing
    else was configured at all. This is deliberately not just "the winning
    value" — a bare number would not have told #3408's operator that pushing
    to `coord-settings` was futile; the losing value is the whole point.
    """

    name: str
    value: int
    source: str
    losing: tuple[tuple[str, int], ...] = ()


def resolve_max_parallel_per_repo(
    *,
    override_value: int | None,
    override_source: str,
    config_value: int | None,
) -> CeilingResolution:
    """Resolve `--max-parallel-per-repo` (#2573): *override_value* (an
    explicit CLI flag, or a systemd unit's hardcoded flag — see the module
    note above) wins outright when given; else *config_value*
    (`coordinator.yml` `pipeline.max_parallel_per_repo`); else
    :data:`DEFAULT_MAX_PARALLEL_PER_REPO`. Mirrors
    `coord.commands.drive_queue.drive_queue_tick`'s own resolution exactly.
    """
    if override_value is not None:
        losing = (
            (("coordinator.yml pipeline.max_parallel_per_repo", config_value),)
            if config_value is not None
            else ()
        )
        return CeilingResolution(
            "max_parallel_per_repo", override_value, override_source, losing
        )
    if config_value is not None:
        return CeilingResolution(
            "max_parallel_per_repo",
            config_value,
            "coordinator.yml pipeline.max_parallel_per_repo",
        )
    return CeilingResolution(
        "max_parallel_per_repo",
        DEFAULT_MAX_PARALLEL_PER_REPO,
        "default (DEFAULT_MAX_PARALLEL_PER_REPO)",
    )


def resolve_repo_max_parallel(
    repo_name: str,
    *,
    repo_override: int | None,
    fleet: CeilingResolution,
) -> CeilingResolution:
    """Resolve ONE repo's effective drive-queue ceiling (#3423).

    *repo_override* is that repo's own ``repos[].max_parallel`` from
    coordinator.yml (``None`` when it has no opinion); *fleet* is the
    already-resolved fleet-wide answer from
    :func:`resolve_max_parallel_per_repo` — flag, then
    ``pipeline.max_parallel_per_repo``, then the hardcoded default.

    The repo's own value wins whenever it is set, **including over an
    explicit ``--max-parallel-per-repo`` flag** — the one place in #3408's
    table where a flag does not win outright, because a flag (or worse, one
    machine's systemd drop-in, #3408's actual incident) silently nullifying
    every deliberate per-repo setting is the same failure mode #3408 exists
    to stop, with a wider blast radius. The flag still supplies the default
    for every repo that has NOT declared one, so ``tick
    --max-parallel-per-repo 3`` still throttles (or raises) the rest of the
    fleet. Whatever loses is carried in ``losing`` and printed by
    ``coord config --effective``, so the inversion is never silent.
    """
    if repo_override is None:
        return CeilingResolution(repo_name, fleet.value, fleet.source, fleet.losing)
    return CeilingResolution(
        repo_name,
        repo_override,
        f"coordinator.yml repos[{repo_name}].max_parallel",
        ((fleet.source, fleet.value), *fleet.losing),
    )


def resolve_repo_ceilings(
    repo_overrides: Mapping[str, int | None],
    *,
    fleet: CeilingResolution,
) -> dict[str, CeilingResolution]:
    """:func:`resolve_repo_max_parallel` across the whole fleet (#3423), in
    ``repo_overrides`` iteration order (coordinator.yml's ``repos[]`` order).

    The caller passes EVERY repo, not just the overridden ones — a repo
    mapped to ``None`` resolves to the fleet answer, which is what makes
    this dict usable directly as ``coord config --effective``'s per-repo
    table and as the source of :func:`effective_repo_capacities`.
    """
    return {
        name: resolve_repo_max_parallel(name, repo_override=override, fleet=fleet)
        for name, override in repo_overrides.items()
    }


def effective_repo_capacities(
    resolutions: Mapping[str, CeilingResolution],
    *,
    fleet_value: int,
) -> dict[str, int]:
    """The subset of *resolutions* that actually DIFFERS from the fleet-wide
    ceiling, as plain ints — the shape :func:`plan_tick` wants (#3423).

    Trimmed to the differing repos on purpose: `plan_tick` already treats an
    absent repo as "use the fleet ceiling", so passing the full table would
    make an all-default fleet produce a `TickPlan` that renders every repo's
    ceiling individually and reads as though something were overridden.
    """
    return {
        name: resolution.value
        for name, resolution in resolutions.items()
        if resolution.value != fleet_value
    }


def resolve_max_parallel(
    *,
    override_value: int | None,
    override_source: str,
    config_value: int | None,
    repo_count: int,
    max_parallel_per_repo: int,
    max_workers_cap: int,
    config_readable: bool = True,
    repo_overrides: Mapping[str, int] | None = None,
) -> CeilingResolution:
    """Resolve `--max-parallel` (#3388), one level above
    :func:`resolve_max_parallel_per_repo` in the SAME order: *override_value*
    wins outright when given; else *config_value* (`coordinator.yml`
    `pipeline.max_parallel`); else :func:`default_max_parallel`'s derivation
    from the fleet's own shape (*repo_count* times the ALREADY-RESOLVED
    *max_parallel_per_repo*, with any #3423 *repo_overrides* counted at
    their own figure instead, clamped to *max_workers_cap*); else, only when
    *config_readable* is ``False`` (the config itself could not be loaded at
    all), :data:`DEFAULT_MAX_PARALLEL`. Mirrors
    `coord.commands.drive_queue.drive_queue_tick`'s own resolution exactly.
    """
    if override_value is not None:
        losing = (
            (("coordinator.yml pipeline.max_parallel", config_value),)
            if config_value is not None
            else ()
        )
        return CeilingResolution("max_parallel", override_value, override_source, losing)
    if config_value is not None:
        return CeilingResolution(
            "max_parallel", config_value, "coordinator.yml pipeline.max_parallel"
        )
    if config_readable:
        derived = default_max_parallel(
            repo_count=repo_count,
            max_parallel_per_repo=max_parallel_per_repo,
            max_workers_cap=max_workers_cap,
            repo_overrides=repo_overrides,
        )
        source = (
            "derived (sum of per-repo ceilings, clamped to "
            "concurrency.max_workers)"
            if repo_overrides
            else "derived (repo_count × max_parallel_per_repo, clamped to "
            "concurrency.max_workers)"
        )
        return CeilingResolution("max_parallel", derived, source)
    return CeilingResolution(
        "max_parallel",
        DEFAULT_MAX_PARALLEL,
        "default (DEFAULT_MAX_PARALLEL, config unreadable)",
    )


def flag_shadows_config_warning(
    *,
    flag_name: str,
    override_value: int | None,
    config_key: str,
    config_value: int | None,
    overridden_repos: Sequence[str] = (),
) -> str | None:
    """#3408 item 2: a latent-surprise combination — an explicit override
    (a CLI flag on `coord drive-queue tick`'s own invocation, or a systemd
    unit's hardcoded flag reported by `coord config --effective`) is set
    WHILE the corresponding `pipeline.*` key is ALSO set in
    `coordinator.yml`. Both flag-only and config-only are ordinary,
    unremarkable configurations and return ``None`` — only the combination,
    where the config value is silently dead weight, is worth a warning.

    *overridden_repos* (#3423) names the repos whose own
    ``repos[].max_parallel`` beats the flag anyway, so "always wins" is not
    left standing as a claim this warning's own report contradicts two lines
    below it.
    """
    if override_value is None or config_value is None:
        return None
    scope = "always wins"
    if overridden_repos:
        scope = "wins for every repo except " + ", ".join(sorted(overridden_repos))
    return (
        f"warning: --{flag_name} {override_value} {scope}, but "
        f"{config_key} is also set to {config_value} in coordinator.yml — "
        "that value has no effect while the flag is given."
    )


# The unit whose ExecStart= is the one documented case (#3388) of a
# machine-local override that outranks `coordinator.yml` outright — see
# deploy/coord-drive-queue.service's own header for the full incident.
DRIVE_QUEUE_UNIT_NAME = "coord-drive-queue.service"


def default_systemd_user_unit_path(unit_name: str = DRIVE_QUEUE_UNIT_NAME) -> Path:
    """Where a systemd *user* unit would be installed on THIS machine, if
    it exists — ``~/.config/systemd/user/<unit_name>``. A bare path
    computation; never asserts the file exists (see
    :func:`read_systemd_max_parallel_flags`, the only caller that reads it).
    """
    return Path.home() / ".config" / "systemd" / "user" / unit_name


def parse_max_parallel_flags_from_execstart(unit_text: str) -> dict[str, int]:
    """Extract a hardcoded ``--max-parallel``/``--max-parallel-per-repo``
    integer from a systemd unit's ``ExecStart=`` line — and ONLY that line
    (#3429). Pure and independently testable — the sole reason this is split
    out from :func:`read_systemd_max_parallel_flags`, which does the actual
    (unstubbable) file read.

    #3429: this used to regex the WHOLE unit file's text, which its own
    docstring called "harmless". It was not — a #2573 explanatory comment in
    the packaged unit (`coord/deploy/coord-drive-queue.service`) mentions
    "--max-parallel-per-repo 2" in prose, describing a drop-in that USED to
    exist and should be deleted, and that comment's `2` was being read back
    as a live systemd override, inventing a flag nobody set, outranking a
    real `coordinator.yml` value, suppressing the real per-repo override
    line, and firing a false "your config has no effect" warning — on the
    one host (the daemon host) where this function's output is trusted.
    Scoping the scan to the `ExecStart=` line only is the fix: systemd
    itself only ever reads flags from there, and comments (whether inline
    `#...` above/around it or, in principle, a stray `#` mid-line) cannot
    masquerade as part of it because they live on other lines entirely.

    ``--max-parallel-per-repo`` is checked before ``--max-parallel``: both
    regexes require the character right after the flag name to be a space
    or ``=``, so ``--max-parallel-per-repo 2`` is never misread as
    ``--max-parallel`` with a stray ``-per-repo`` suffix — but per-repo is
    still matched first here for readability, not correctness.

    Returns ``{}`` when there is no ``ExecStart=`` line, or it carries
    neither flag — indistinguishable, on purpose, from "this text was not a
    real unit at all"; the caller (:func:`read_systemd_max_parallel_flags`)
    folds an unreadable/missing file into the same empty result, since both
    mean "no override known" to every consumer of this function.
    """
    execstart_line = None
    for line in unit_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("ExecStart="):
            execstart_line = stripped
            break
    if execstart_line is None:
        return {}
    return _extract_max_parallel_flags(execstart_line)


def _extract_max_parallel_flags(execstart_line: str) -> dict[str, int]:
    """The regex half of :func:`parse_max_parallel_flags_from_execstart`,
    split out so :func:`_merged_execstart_line` (the drop-in-aware reader)
    can apply the SAME extraction to the line it resolves across multiple
    files, instead of a second copy of these two regexes.
    """
    result: dict[str, int] = {}
    per_repo_match = re.search(r"--max-parallel-per-repo[ =](\d+)", execstart_line)
    if per_repo_match:
        result["max_parallel_per_repo"] = int(per_repo_match.group(1))
    # `--max-parallel` must not also match the `--max-parallel-per-repo`
    # occurrence above — requiring a space/`=` right after `max-parallel`
    # means the character there is `-` for the per-repo flag, never a match.
    max_parallel_match = re.search(r"--max-parallel[ =](\d+)", execstart_line)
    if max_parallel_match:
        result["max_parallel"] = int(max_parallel_match.group(1))
    return result


def _dropin_conf_paths(unit_path: Path) -> list[Path]:
    """Every ``*.conf`` under *unit_path*'s drop-in directory
    (``<unit_path>.d/``), in the same lexicographic order systemd itself
    applies them — ``systemctl --user edit`` writes ``override.conf``, but
    operators can and do add more, and systemd merges all of them in
    filename order. Returns ``[]`` for "no drop-in directory" exactly like
    "unit file absent": both mean this host carries no override via this
    path.
    """
    dropin_dir = unit_path.parent / f"{unit_path.name}.d"
    try:
        return sorted(dropin_dir.glob("*.conf"))
    except OSError:
        return []


def _merged_execstart_line(texts: Sequence[str]) -> str | None:
    """systemd's own ``ExecStart=`` merge rule across a main unit file plus
    its drop-ins: a bare ``ExecStart=`` line (no value) clears every entry
    accumulated so far — INCLUDING the main unit's own line — and any other
    ``ExecStart=`` line appends one. *texts* is the main unit's text
    followed by each drop-in's text in application order
    (:func:`_dropin_conf_paths`'s own order); this applies that rule across
    ALL of them as a single stream, then returns the LAST entry left
    standing, or ``None`` if nothing ever set one.

    This is what makes a drop-in built "solely to carry
    ``--max-parallel-per-repo 2``" — `coord/deploy/coord-drive-queue.
    service`'s own header names this exact pattern as something seen on a
    real daemon host — visible at all: the packaged unit's own
    ``ExecStart=`` deliberately omits that flag, so reading the main unit
    alone can never see an override that lives only in a drop-in.
    """
    lines: list[str] = []
    for text in texts:
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped.startswith("ExecStart="):
                continue
            if stripped == "ExecStart=":
                lines = []
            else:
                lines.append(stripped)
    return lines[-1] if lines else None


def read_systemd_max_parallel_flags(unit_path: Path | None = None) -> dict[str, int]:
    """Best-effort read of a locally-INSTALLED systemd user unit's hardcoded
    ``--max-parallel``/``--max-parallel-per-repo`` (#3408) — the one source
    that outranks `coordinator.yml` outright (#3388) and, before this, was
    visible only via an SSH in and `systemctl --user cat`.

    Reads the main unit file AND every drop-in under its ``<unit>.d/``
    directory (:func:`_dropin_conf_paths`), merged with systemd's own
    last-wins ``ExecStart=`` rule (:func:`_merged_execstart_line`) — a value
    set only in a drop-in, never the main unit's own ``ExecStart=`` line, is
    a form this override can take on a real daemon host (see
    `coord/deploy/coord-drive-queue.service`'s own header), and a reader
    that only ever opened the main unit file could never see it.

    *unit_path* defaults to :func:`default_systemd_user_unit_path` (this
    machine's own `~/.config/systemd/user/coord-drive-queue.service`);
    passing an explicit path is how a test stubs this without touching a
    real home directory or a real systemd install. Returns ``{}`` for
    "absent", "unreadable" and "present but carries neither flag" alike —
    every caller already treats an empty result as "no override known",
    which is correct for a machine that simply is not the daemon host. A
    drop-in directory is only consulted when the main unit file itself is
    readable — a drop-in with no unit to override means nothing to systemd
    either.
    """
    path = unit_path if unit_path is not None else default_systemd_user_unit_path()
    try:
        main_text = path.read_text()
    except OSError:
        return {}
    texts = [main_text]
    for conf_path in _dropin_conf_paths(path):
        try:
            texts.append(conf_path.read_text())
        except OSError:
            continue
    execstart_line = _merged_execstart_line(texts)
    if execstart_line is None:
        return {}
    return _extract_max_parallel_flags(execstart_line)


def compute_running_occupancy(
    entries: Sequence["QueueEntry"],
    board: "BoardView",
    max_attempts: int,
    *,
    now: float | None = None,
    local_host: str | None = None,
) -> tuple[int, dict[str, int]]:
    """Global and per-repo slot occupancy for the drive-queue's `running`
    entries — the exact same "is this entry still occupying a slot?"
    verdict :func:`plan_tick` itself uses (via :func:`_reconcile_running`),
    factored out so a REPORT (`coord config --effective`'s "in flight"
    line, #3408) can ask the identical question a launch decision asks,
    rather than a second, independently-maintained count that could drift
    from it (#2085's "one question, one answer").

    Returns ``(global_occupied, {repo: occupied})``, matching
    :attr:`TickPlan.occupied`/:attr:`TickPlan.repo_occupied`'s shape exactly
    (this does not build a full :class:`TickPlan` — no reconciliation
    writes, no launch walk — it only asks the occupancy question for each
    currently-`running` entry).
    """
    occupied = 0
    repo_occupied: dict[str, int] = {}
    for entry in entries:
        if entry.state != STATE_RUNNING:
            continue
        reconcile, _block = _reconcile_running(
            entry,
            board,
            max_attempts,
            now=now,
            local_host=local_host,
        )
        if reconcile.occupies:
            occupied += 1
            repo_occupied[entry.repo] = repo_occupied.get(entry.repo, 0) + 1
    return occupied, repo_occupied


@dataclass(frozen=True)
class ConcurrencyReport:
    """Every concurrency ceiling `coord drive-queue tick` enforces, resolved
    together in the SAME order + SAME primitives ``coord config --effective``
    (`coord.commands.setup._print_effective_concurrency`) already applies
    (#3408), plus current occupancy against each — the one call a daemon-host
    caller should make rather than re-deriving the wiring itself (#3428,
    #2085 "one question, one answer").

    ``repo_resolutions`` is EVERY repo's own :class:`CeilingResolution`
    (#3423), keyed by name — :func:`resolve_repo_ceilings`'s full table.
    ``repo_overrides`` is the trimmed subset that actually differs from
    ``max_parallel_per_repo``'s fleet-wide value —
    :func:`effective_repo_capacities`'s own shape, and also what
    ``max_parallel``'s own resolution is computed against (a repo with no
    override contributes the fleet figure to that sum, not its own name).
    """

    max_parallel: CeilingResolution
    max_parallel_per_repo: CeilingResolution
    max_workers: CeilingResolution
    repo_resolutions: dict[str, CeilingResolution]
    repo_overrides: dict[str, int]
    occupied: int
    repo_occupied: dict[str, int]


def resolve_concurrency_report(
    *,
    repo_overrides: Mapping[str, int | None],
    pipeline_max_parallel: int | None,
    pipeline_max_parallel_per_repo: int | None,
    max_workers_cap: int,
    systemd_flags: Mapping[str, int] | None = None,
    entries: Sequence["QueueEntry"] = (),
    board: "BoardView | None" = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    now: float | None = None,
    local_host: str | None = None,
) -> ConcurrencyReport:
    """Resolve every concurrency ceiling in one call (#3428).

    *repo_overrides* is ``{repo_name: repos[].max_parallel or None}`` for
    EVERY repo in the fleet (not just the overridden ones — see
    :func:`resolve_repo_ceilings`). *systemd_flags* defaults to a fresh
    :func:`read_systemd_max_parallel_flags` read of THIS machine's own
    installed unit when not given (a caller with an already-read dict, e.g.
    a test, passes it explicitly rather than touching the filesystem).

    *board*/*entries* are `compute_running_occupancy`'s own arguments;
    *board* left ``None`` (the default) skips occupancy entirely
    (``occupied=0``, ``repo_occupied={}``) rather than raising — a caller
    that only wants the ceilings (no live queue state) does not need to
    fabricate an empty :class:`BoardView`.
    """
    flags = systemd_flags if systemd_flags is not None else read_systemd_max_parallel_flags()

    per_repo_resolution = resolve_max_parallel_per_repo(
        override_value=flags.get("max_parallel_per_repo"),
        override_source="systemd ExecStart --max-parallel-per-repo",
        config_value=pipeline_max_parallel_per_repo,
    )
    repo_resolutions = resolve_repo_ceilings(repo_overrides, fleet=per_repo_resolution)
    effective_repo_overrides = effective_repo_capacities(
        repo_resolutions, fleet_value=per_repo_resolution.value
    )

    global_resolution = resolve_max_parallel(
        override_value=flags.get("max_parallel"),
        override_source="systemd ExecStart --max-parallel",
        config_value=pipeline_max_parallel,
        repo_count=len(repo_overrides),
        max_parallel_per_repo=per_repo_resolution.value,
        max_workers_cap=max_workers_cap,
        repo_overrides=effective_repo_overrides,
    )
    # `concurrency.max_workers` has exactly one source today — nothing can
    # beat `coordinator.yml`'s own value — but the wire/report shape stays
    # uniform across all three ceilings (#3428's own contract), so it is
    # wrapped in the same `CeilingResolution` shape the other two use, with
    # an always-empty `losing`.
    max_workers_resolution = CeilingResolution(
        "max_workers", max_workers_cap, "coordinator.yml concurrency.max_workers"
    )

    if board is not None:
        occupied, repo_occupied = compute_running_occupancy(
            entries, board, max_attempts, now=now, local_host=local_host
        )
    else:
        occupied, repo_occupied = 0, {}

    return ConcurrencyReport(
        max_parallel=global_resolution,
        max_parallel_per_repo=per_repo_resolution,
        max_workers=max_workers_resolution,
        repo_resolutions=repo_resolutions,
        repo_overrides=effective_repo_overrides,
        occupied=occupied,
        repo_occupied=repo_occupied,
    )


# ── budget-paced concurrency (#4228) ─────────────────────────────────────────
#
# `coord.usage_limits.evaluate_pace` decides how far the account sits from
# its own target spend curve and what that implies; this is the one place
# that reading turns into an actual NUMBER the tick dispatches against —
# scaling an already-fully-resolved ceiling (`--max-parallel`/
# `pipeline.max_parallel`/the derived default), never re-deriving
# concurrency a second way (#2096 "one question, one answer" — the ceiling
# resolution chain above is untouched; this only scales its OUTPUT). Only
# `resolve_max_parallel`'s DERIVED branch is itself already clamped to
# `concurrency.max_workers` — an explicit `--max-parallel`/
# `pipeline.max_parallel` is not, so `behind_concurrency_multiplier` (default
# 1.5) can still raise the scaled result above the fleet's real worker
# capacity; *max_workers_cap* below bounds that RAISE regardless of which
# branch produced *base_max_parallel*. It bounds the raise only: an
# explicit `--max-parallel N` outranks `concurrency.max_workers` by design
# (#3388's resolution order — `--max-parallel 7` on a `max_workers: 2`
# fleet dispatches against 7), and pacing is a modifier on that chain, not
# a new place to overrule it.


def pace_adjusted_max_parallel(
    base_max_parallel: int, decision: PaceDecision, *, max_workers_cap: int = 0
) -> int:
    """Scale *base_max_parallel* — an already-resolved concurrency ceiling
    (:func:`resolve_max_parallel` / :func:`resolve_concurrency_report`'s own
    output) — by *decision*'s :attr:`~coord.usage_limits.PaceDecision.
    concurrency_multiplier` (#4228): behind the target spend curve raises
    it (buy wall-clock time while there's budget to spare); ahead of it
    lowers it; ``"disabled"``/``"unknown"``/``"on_pace"`` all carry
    ``concurrency_multiplier == 1.0``, so this is a no-op whenever there is
    no pacing signal or the account is already on pace.

    ``base_max_parallel <= 0`` (``--max-parallel 0``/``--reconcile-only``,
    the operator's own explicit "launch nothing" request) passes through
    UNCHANGED: scaling "launch nothing" by any factor must never turn it
    into a different number. Otherwise the scaled result is rounded
    (Python's banker's rounding — a `0.5x` multiplier can round a `base=3`
    and a `base=5` to the same `2`) and floored at 1 — pacing changes how
    FAST the queue drains, never whether it drains at all.

    *max_workers_cap* (``concurrency.max_workers``, the fleet's actual
    worker capacity — same meaning and same "0 or less means no cap known"
    convention :func:`default_max_parallel` uses) bounds how far a
    ``> 1.0`` multiplier may RAISE the ceiling:
    :func:`resolve_max_parallel`'s derived-default branch is clamped to it
    before this function ever sees the value, but an explicit
    ``--max-parallel``/``pipeline.max_parallel`` is not, so
    ``behind_concurrency_multiplier`` could otherwise scale either one
    above what the fleet can actually run.

    It can only ever give back a ceiling BETWEEN the scaled figure and
    *base_max_parallel* — never less than *base_max_parallel* itself. An
    explicit ``--max-parallel N`` deliberately outranks
    ``concurrency.max_workers`` in the resolution order (``--max-parallel
    7`` on a ``max_workers: 2`` fleet dispatches against 7), and pacing
    scales that chain's answer rather than becoming a second, lower
    ceiling of its own: on such a fleet a ``behind`` reading leaves the 7
    alone instead of silently cutting it to 2, which is what a
    multiplier-of-1.0 no-op requires too.
    """
    if base_max_parallel <= 0:
        return base_max_parallel
    scaled = round(base_max_parallel * decision.concurrency_multiplier)
    scaled = max(1, scaled)
    if max_workers_cap > 0:
        scaled = min(scaled, max(max_workers_cap, base_max_parallel))
    return scaled


# ── the startup grace window (#1794) ─────────────────────────────────────────
#
# A drive is NOT established the instant `coord drive --tmux` exits 0.  #1606's
# verification proves a tmux session exists and its run log has been written
# to; it does NOT prove the drive has registered anywhere the tick can see it.
# Between the launch and the first dispatch there is a window in which the
# entry has:
#
#   * no live session in `board.live_sessions` — that snapshot is a
#     `tmux list-sessions` reading, and `list_drive_sessions()` returns `[]`
#     for "tmux unavailable" / "no server running" / "the call timed out"
#     exactly as it does for "no sessions", so one bad reading makes EVERY
#     running entry look dead at once;
#   * no `active_work` on the board — the drive has not dispatched yet.
#
# Before #1794 that fell straight through all three non-death branches of
# `_reconcile_running` into `retry`.  On 2026-08-03 a tick 40s after a launch
# declared a healthy drive dead, spent an attempt, and launched a SECOND
# `coord drive` for the same issue.  Left alone that walks the entry to
# `attempts=2/2` and `blocked`, i.e. an unattended queue parks healthy work and
# reports it as failed.  The two ticks were 40s apart because DRIVE_QUEUE.md §2's
# install sequence is `systemctl --user enable --now …timer` immediately
# followed by a verification `systemctl --user start …service` — i.e. the
# documented install reliably produces the back-to-back ticks that trigger it.
#
# So an entry launched within this window is `starting`, not dead: it OCCUPIES
# capacity and is never a retry candidate.  The measured startup on a loaded
# dellserver was ~2 minutes (19:13:09 launch → 19:15:22 `drive loop started`),
# and this is 5 — deliberately >2x that, and still well under the timer's
# 15-minute cadence so a genuinely dead drive is only ever delayed by ONE
# interval before the retry path sees it.
#
# The window is also applied to the LAUNCH decision (see `_startup_cooldown`),
# so no code path in the tick — not a retry, not a hand-edited row — can start
# a second `coord drive` for an issue whose last launch is this recent.
# `coord drive`'s per-issue flock stays the last line of defence; the queue no
# longer relies on it.
DRIVE_STARTUP_GRACE_SECONDS = 300.0

# ── #3695: Test-stage routing-dead-end recheck grace ─────────────────────────
#
# A `blocked` row whose ONLY cause is `is_test_stage_routing_dead_end_reason`
# (a fleet-state dead end: no routable machine at dispatch time) is eligible
# for the shell's live re-check every tick, but writing a brand-new "still
# blocked, rechecked, still nothing" `last_reason` on EVERY tick — even when
# nothing has changed — would bounce a row's `reason_at` stamp constantly and
# bury the one SMOKE:/operator-visible marker that actually matters (the
# original #1672 cause) under a wall of identical re-confirmations. This
# mirrors `DRIVE_STARTUP_GRACE_SECONDS`'s own reasoning: hold the quiet
# "nothing new" case silent for a window a few ticks wide
# (`PRODUCTION_TICK_INTERVAL_HINT_SECONDS` is 180s in production, so this is
# >3x that) before writing anything at all, UNLESS the fleet reading has
# actually flipped to routable — that branch writes immediately, every time,
# because a cleared row waiting even one extra tick is exactly the human-in-
# the-loop delay #3695 exists to remove.
TEST_STAGE_ROUTING_RECHECK_GRACE_SECONDS = 600.0

# ── #4004: Work-dispatch credential-probe recheck grace ──────────────────────
#
# Same reasoning, same value, as `TEST_STAGE_ROUTING_RECHECK_GRACE_SECONDS`
# immediately above — a `blocked` row whose cause is `is_credential_probe_
# refusal_reason` (a live `/health`/credential probe reading, not a config
# fact) must not bounce `reason_at` on every tick's quiet "still blocked,
# rechecked, still nothing" case, only when the fleet reading actually flips
# to routable.
CREDENTIAL_ROUTING_RECHECK_GRACE_SECONDS = 600.0

# ── #2587: roll-pending bounds ────────────────────────────────────────────────
#
# A "roll at the next inter-drive gap" marker (see `RollPending` below) must
# never hold the queue down indefinitely — the whole point of #2587 is to
# replace a drain that waited an unbounded 60 minutes for a window that never
# came. Two independent bounds, mirroring #2240's cordon-deferral ceiling
# (`coord/release_cordon.py`'s `max_deferrals`/`release_cooldown`) rather than
# inventing a third shape for "give up eventually":
#
# * `ROLL_PENDING_DEFAULT_TTL_SECONDS` — wall-clock. Same default as
#   `coord/release_window.py`'s (pre-#2587) `DEFAULT_DRAIN_WAIT_SECONDS`: an
#   hour leaves ample room inside a quiet-hours window even set as late as
#   03:00, and keeps the bound recognisable to an operator who already knows
#   that number from the old drain.
# * `ROLL_PENDING_DEFAULT_MAX_DEFERRALS` — a tick-count ceiling, independent of
#   the clock. `coord-drive-queue.timer` fires roughly every 3 minutes in
#   production, so 20 deferrals is ~an hour of ticks that each found the fleet
#   still busy — the same order of magnitude as the TTL, reached the other
#   way. Two independent measures catch different failure shapes: a wedged
#   clock defeats a TTL-only bound; a tick loop firing far faster than
#   expected defeats a deferral-only one.
#
# Whichever bound is hit first clears the marker and resumes normal launching
# — see `RollPending.expired` — and the shell (`coord.commands.drive_queue`)
# is responsible for reporting that loudly (#2587's "never silently held"
# requirement), the same posture #2240 forced onto an expired cordon.
ROLL_PENDING_DEFAULT_TTL_SECONDS = 3600.0
ROLL_PENDING_DEFAULT_MAX_DEFERRALS = 20

# ── the queue-level alert's synthetic escalation key ─────────────────────────
#
# #1754 asks for "one queue-level record per tick, written through the DQ-1
# seam OR `record_drive_escalation` with a synthetic issue key — pick one and
# state it in the code comment, don't leave both live".
#
# CHOSEN: `record_drive_escalation` under the synthetic key below.  Reasons:
# the alert is exactly the shape `drive_escalations` already stores (stage +
# reason + gate readings + a proposed command), that table's UNIQUE(repo_name,
# issue_number) + ON CONFLICT DO UPDATE gives "exactly one record, replaced
# each tick" for free, and `coord escalate list` / the TUI's escalation
# plumbing pick it up with no new wire type.  The alternative — a synthetic
# `drive_queue` row — would have to be filtered out of `list`, `move`,
# `plan_tick`, and the dense-position renumbering, i.e. a special case in
# every function in this file.  The DQ-1 seam stays strictly "real entries".
#
# The repo name is deliberately not a valid coordinator.yml repo, so this row
# can never collide with a real issue's escalation or match a Pipeline row.
QUEUE_ALERT_REPO = "(drive-queue)"
QUEUE_ALERT_ISSUE = 0
QUEUE_ALERT_STAGE = "drive-queue"

#: #3720: the sentinel ``QueueAlert.command`` value meaning "no one-key
#: remedy exists — there is nothing for a human to run." The step-4 "nothing
#: eligible to launch" alert below is the only `QueueAlert` that omits
#: ``command``, so it is the only one that carries this value; the notifier
#: (`coord/notifier/collect.py`'s `halted_drives`) matches on it to tell that
#: routine, self-healing condition apart from a genuine hold/cordon/drift
#: escalation (each of which names its own real fix) without a DB schema
#: change — `coord drive-queue status` still reads the record unchanged.
QUEUE_ALERT_NO_REMEDY_COMMAND = "coord drive-queue list"


def is_benign_queue_alert_command(command: object) -> bool:
    """Is *command* the :data:`QUEUE_ALERT_NO_REMEDY_COMMAND` sentinel?

    One normalization (`str(...).strip()`), shared by `coord drive-queue
    status` (`coord.commands.drive_queue._queue_alert`'s caller) and the
    notifier (`coord.notifier.collect.halted_drives`) — before #3983 each
    wrote its own comparison (one on the raw dict value, the other via
    `str(...).strip()` plus its own repo/issue check), which happened to
    agree only because neither had yet drifted; this is the one answer both
    now ask the identical question of (#2096).
    """
    return str(command or "").strip() == QUEUE_ALERT_NO_REMEDY_COMMAND

#: #3413: a DISPLAY hint only — production's `coord-drive-queue.timer` fires
#: every 3 minutes (`OnUnitActiveSec=3min`, `deploy/coord-drive-queue.timer`),
#: not a value this module reads from the deployed unit (there is no seam to
#: read it through: the timer is systemd config on the daemon host, not
#: `coordinator.yml`). `coord drive-queue status`'s stale-alert caveat quotes
#: this so "longer than the tick interval" names a concrete number instead of
#: sending the operator to go look one up — see the caveat's own call site.
PRODUCTION_TICK_INTERVAL_HINT_SECONDS = 180.0


class QueueError(ValueError):
    """A queue mutation was refused before it was written.

    Carries a message naming the offending issue and the violated constraint,
    the same posture ``coord milestone write-order`` takes for ``## Work
    order`` (``coord.milestone_order.WorkOrderError``): validate, then write —
    never write and then discover.
    """


# ── keys ─────────────────────────────────────────────────────────────────────


def entry_key(repo: str, issue: int) -> str:
    """The fully-qualified queue/pre-req key for an issue: ``"repo#N"``.

    This is the on-disk form DQ-1 stores in ``after_json`` — one column
    carries a cross-repo queue with no second column.
    """
    return f"{repo}#{int(issue)}"


def parse_key(key: str) -> tuple[str, int] | None:
    """Inverse of :func:`entry_key`; ``None`` when *key* isn't ``repo#N``.

    Splits on the LAST ``#`` so a repo name containing one still parses, and
    requires the tail to be a bare number.
    """
    repo, sep, num = str(key).rpartition("#")
    if not sep or not repo or not num.isdigit():
        return None
    return repo, int(num)


def parse_after_spec(raw: str | Iterable[str], default_repo: str) -> list[str]:
    """Normalise a ``--after`` spec into fully-qualified ``repo#N`` keys.

    Accepts ``N`` or ``REPO#N``, comma-separated, and (for repeatable Click
    options) an iterable of either.  Bare numbers resolve against
    *default_repo* — the queue is usually single-repo, and typing the repo
    name twice is the kind of friction that gets a flag skipped.

    Raises :class:`QueueError` on anything that isn't one of those two forms,
    rather than silently dropping it (a dropped pre-req launches work early,
    which is the whole failure this feature exists to prevent).
    """
    chunks: list[str] = []
    items: Iterable[str] = [raw] if isinstance(raw, str) else raw
    for item in items:
        chunks.extend(str(item).split(","))

    keys: list[str] = []
    for chunk in chunks:
        text = chunk.strip()
        if not text:
            continue
        if text.isdigit():
            keys.append(entry_key(default_repo, int(text)))
            continue
        parsed = parse_key(text.lstrip("#"))
        if parsed is None:
            raise QueueError(
                f"malformed --after entry {text!r} (expected 'N' or 'REPO#N')"
            )
        keys.append(entry_key(*parsed))
    # De-duplicate, preserving declaration order.
    seen: set[str] = set()
    out: list[str] = []
    for key in keys:
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def sink_children(nodes: Iterable[WorkOrderNode]) -> list[int]:
    """The subset of a split's children nothing else in *nodes* depends on.

    A split's own ``after=`` graph can fan out into more than one
    independent chain (e.g. ``C1 -> C2`` alongside a parallel ``C3``) — this
    is every chain's own tail, i.e. the split's full "everything landed"
    frontier. :func:`coord.decomposition_chat.file_and_queue_split_proposal`
    re-points a dependent chained on the SUPERSEDED original onto exactly
    this set: a dependent re-pointed at only the last-filed child would
    launch the moment that ONE chain lands, while a sibling chain is still
    mid-flight (#3984).

    Order follows *nodes*' own order, not issue-number order — filed issue
    numbers need not increase in work-order position order.
    """
    nodes = list(nodes)
    depended_on = {dep for node in nodes for dep in node.after}
    return [node.issue_number for node in nodes if node.issue_number not in depended_on]


def rewrite_after_for_split(
    after: Sequence[str], original_key: str, sink_keys: Sequence[str]
) -> list[str]:
    """Drop *original_key* from *after* and append *sink_keys* in its place.

    Every OTHER pre-req *after* already names (the ``X`` in ``after=O,X``)
    is kept, untouched — a dependent chained on more than the superseded
    original still waits on those too. De-duplicates, preserving
    first-seen order, so a dependent that already names one of the sink
    children (unusual, but not impossible) doesn't end up listing it
    twice. Returns a list with the same keys and order as *after* — never
    raises — when *original_key* isn't present; callers are expected to
    check that themselves before deciding whether a rewrite happened.
    """
    kept = [key for key in after if key != original_key]
    if len(kept) == len(after):
        return kept
    seen = set(kept)
    for key in sink_keys:
        if key not in seen:
            seen.add(key)
            kept.append(key)
    return kept


def record_predicted_after_split_rewrite(
    dep_repo: str, dep_issue: int, original_key: str, sink_keys: Sequence[str],
) -> None:
    """Carry PREDICTED or ``--order-only`` provenance across a split
    re-point (#4263).

    quadraui#3089's split into #3200 → #3201 → #3202 re-pointed every
    dependent chained on #3089 straight onto #3202 via
    :func:`rewrite_after_for_split` — a pure list edit with no opinion on
    provenance. For a dependent whose edge onto #3089 was #2247's own
    PREDICTED edge (a pure ordering hint, not a real dependency), the
    rewrite silently turned it into an untouchable operator-looking edge:
    :func:`coord.overlap_predict.predicted_after_targets` for that
    dependent still only ever named ``#3089``, never ``#3202``, so #4037's
    stale-edge sweep stopped recognising it — the exact "queued but
    blocked — it will never satisfy" shape the issue's seven unrelated
    rows sat in for hours. The same gap exists for an operator's own
    ``--order-only`` edge (an explicit ordering-only statement, not a real
    dependency): :func:`coord.overlap_predict.order_only_after_targets`
    for that dependent still only ever names the original key too, so
    :func:`coord.board_doctor.sweep_predicted_after_edges`'s order-only
    pass can never recognise the rewritten edge either.

    Call this AFTER the rewrite (and its own write-back) for *dep_repo*#
    *dep_issue*, passing the edge that was superseded (*original_key*) and
    what it was replaced with (*sink_keys* — :func:`sink_children`'s own
    frontier). Checks whether *original_key* was itself one of this
    dependent's predicted edges OR one of its order-only edges; if neither
    — an operator's own plain ``--after`` or an epic's ``{after:}``
    survived the split exactly as rewritten — this is a deliberate no-op,
    never a new provenance record for an edge that was never provenanced.
    When it WAS predicted, writes one new ``EVENT_PREDICTED`` audit row
    naming *sink_keys* as ``applied_after``. When it WAS order-only (and
    not also predicted — the two are mutually exclusive at `add` time),
    writes one new ``EVENT_ORDER_ONLY`` audit row naming *sink_keys* as
    ``after``. Either way the row lands under the SAME *dep_repo*/
    *dep_issue* the original record already used, with a ``carried_from``
    pointing at *original_key* — a split never changes the dependent's own
    identity, only what it waits on.

    Best-effort start to finish: an unreadable audit trail, or a failed
    write, must never abort a split that is already underway — the same
    posture ``coord.commands.drive_queue._record_overlap_prediction``
    itself takes for its own write.
    """
    try:
        from coord.overlap_predict import (  # noqa: PLC0415
            order_only_after_targets,
            predicted_after_targets,
        )

        predicted = predicted_after_targets(dep_repo, dep_issue)
        order_only = order_only_after_targets(dep_repo, dep_issue)
    except Exception:  # noqa: BLE001 — advisory read
        return
    if original_key in predicted:
        try:
            from coord.audit import record_audit  # noqa: PLC0415
            from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED  # noqa: PLC0415

            record_audit(
                tier="business",
                category=AUDIT_CATEGORY,
                event_type=EVENT_PREDICTED,
                actor="drive-queue",
                summary=(
                    f"predicted edge carried through split: {original_key} -> "
                    + ", ".join(sink_keys)
                ),
                repo=dep_repo,
                issue=dep_issue,
                details={
                    "applied_after": list(sink_keys),
                    "carried_from": original_key,
                },
            )
        except Exception:  # noqa: BLE001 — recording must never fail the split
            pass
    elif original_key in order_only:
        try:
            from coord.audit import record_audit  # noqa: PLC0415
            from coord.overlap_predict import AUDIT_CATEGORY, EVENT_ORDER_ONLY  # noqa: PLC0415

            record_audit(
                tier="business",
                category=AUDIT_CATEGORY,
                event_type=EVENT_ORDER_ONLY,
                actor="drive-queue",
                summary=(
                    f"order-only edge carried through split: {original_key} -> "
                    + ", ".join(sink_keys)
                ),
                repo=dep_repo,
                issue=dep_issue,
                details={
                    "after": list(sink_keys),
                    "carried_from": original_key,
                },
            )
        except Exception:  # noqa: BLE001 — recording must never fail the split
            pass


# ── the queue row ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class QueueEntry:
    """One ``drive_queue`` row, typed.

    Built from the dicts DQ-1's ``list_drive_queue()`` returns — identical
    whether they came off the local DB or the daemon's ``/drive-queue``, which
    is what lets the whole tick run unchanged on a thin client.
    """

    repo: str
    issue: int
    position: int = 0
    machine: str = ""
    after: tuple[str, ...] = ()
    state: str = STATE_WAITING
    attempts: int = 0
    deferrals: int = 0
    last_reason: str = ""
    # #2133: wall-clock capture time of `last_reason`, stamped by
    # `coord.state._update_drive_queue_entry_local` every time `last_reason`
    # is written. `None` for a row predating the migration or whose
    # `last_reason` is still the '' default — never treated as "just now".
    # A rendering that shows `last_reason` without also showing (or at least
    # consulting) this is exactly the bug #2133 closes: a point-in-time
    # observation displayed as if it were current state.
    reason_at: float | None = None
    session_name: str = ""
    launched_at: float | None = None
    # #1870: the short hostname of the machine whose tick launched THIS
    # session — stamped alongside `session_name`/`launched_at` when the
    # launch succeeds.  '' for a row predating this column or hand-flipped to
    # `running`, which degrades to the pre-#1870 behaviour exactly (see
    # `_reconcile_running`).  Liveness (`list_drive_sessions`) is always a
    # LOCAL tmux read; this is what lets a tick tell "no session because it's
    # dead" apart from "no session because it's not MY session to see".
    launch_host: str = ""
    # #1757 deploy gate.  `hold_after`/`hold_reason`/`resume_when` are
    # operator-declared (written by `enqueue`); `hold_state`/`hold_probes` are
    # the tick's run state.
    hold_after: bool = False
    hold_reason: str = ""
    resume_when: str = ""
    hold_state: str = HOLD_NONE
    hold_probes: int = 0
    # #2186: WHAT a fired gate holds — see the constants' own comment above.
    # Operator-declared at enqueue time, same as `hold_after`/`hold_reason`.
    # Normalised to exactly `HOLD_SCOPE_ENTRY` or `HOLD_SCOPE_FLEET` by
    # `_normalize_hold_scope`; a row predating this column (or any other
    # unrecognised value) reads as `HOLD_SCOPE_ENTRY` — the narrower, safer
    # default — never as a silent fleet-wide stop.
    hold_scope: str = HOLD_SCOPE_ENTRY
    # #2230: count of times the `blocked`-reconciliation sweep has resumed
    # THIS entry from `blocked` back to `waiting` — see `MAX_BLOCKED_RESUMES`
    # and `_reconcile_blocked`. 0 for every row predating this column and for
    # any entry that has never been auto-resumed, which is the common case;
    # it is never reset by a normal launch/retry cycle, only by an operator's
    # `remove && add` (a fresh row), so a gate that keeps flapping across
    # several give-ups is still visible as a rising number rather than
    # restarting its count each time.
    resumes: int = 0
    # #2273 (post-review): wall-clock moment a `retry` reconcile recorded a
    # death — the anchor `_retry_backoff_reason` measures its window from.
    # Deliberately NOT `reason_at`: that field is re-stamped by every
    # `last_reason` write, including the backoff-deferral's own per-tick
    # status refresh, which made the backoff window's own clock reset on
    # every tick it was checked (the "moving target" bug — an entry whose
    # backoff exceeded the tick interval could never finish waiting). Written
    # ONLY by `_reconcile_running`'s `retry` branch and never touched again
    # until the next death, the same way `launched_at` stays fixed for
    # #1794's grace window. `None` for every row predating this column and
    # for an entry that has never died — treated identically to
    # `attempts <= 0` by `_retry_backoff_reason` (no backoff yet).
    retry_backoff_at: float | None = None
    # #2604: operator override of the `--max-fix-rounds` THIS entry's
    # tick-launched drive gets — see `effective_max_fix_rounds` for the full
    # resolution order (this field, then `pipeline.max_fix_rounds`, then
    # `DEFAULT_TICK_MAX_FIX_ROUNDS`). `None` for every row predating this
    # column and for any entry enqueued without `--max-fix-rounds` — reads
    # identically to "no override", never as "zero fix rounds".
    max_fix_rounds: int | None = None
    # #2589: operator opt-out of #1453's oracle-loop JIT slice authoring for
    # THIS entry's tick-launched drive — a per-entry `coord drive
    # --no-acceptance` passthrough, same shape as `max_fix_rounds` above.
    # Exists because a `blocked` row's own recorded reason can recommend
    # exactly this flag (the #2531 incident: "re-run coord drive with
    # --no-acceptance to skip JIT authoring") with no way to act on it
    # through the queue — the operator was left to bypass the queue (and its
    # `--max-parallel-per-repo` ceiling) entirely to follow the queue's own
    # advice. `False` for every row predating this column and for any entry
    # enqueued without `--no-acceptance` — reads identically to "no
    # override", the tick's pre-#2589 behaviour exactly.
    no_acceptance: bool = False
    # #3236: operator-declared at `add` time (or derived from a
    # `--terraform-plan-json` capture — see `plan_is_destructive`), same
    # provenance as `hold_after`/`hold_reason`/`resume_when`. `True` means
    # THIS entry's terraform plan carries a destroy or replace action, which
    # makes `resume_when` unconditionally ineligible to auto-release the
    # gate — see `_resolve_holds` and `pending_probe_targets`, the two
    # enforcement points (belt-and-suspenders: `add`-time validation already
    # refuses to store `resume_when` alongside this, but a row that reaches
    # this state some other way — a hand-edited DB row, a daemon `update`
    # call — must still never auto-release). `False` for every row predating
    # this column and for any entry not declared as carrying a destructive
    # plan — unchanged, pre-#3236 behaviour for every non-terraform
    # `--hold-after` use of this queue.
    plan_destructive: bool = False
    # #3236: the observed outcome of a `terraform apply` against THIS
    # entry's fired gate — `""` (unset) / `"applied"` / `"apply_failed"`, see
    # the `APPLY_*` constants above. Written ONLY by `coord drive-queue
    # apply-verdict`, never inferred from `hold_state` — see that constant
    # block's comment for why. `""` for every row predating this column and
    # for a fired gate nobody has recorded a verdict against yet.
    apply_verdict: str = APPLY_NONE
    apply_verdict_reason: str = ""
    # Wall-clock capture time of `apply_verdict`, same "point-in-time
    # observation, stamp it" discipline #2133's `reason_at` established for
    # `last_reason`. `None` for a row predating this column or one whose
    # `apply_verdict` is still unset.
    apply_verdict_at: float | None = None
    # #3463: the all-time WORK_LIKE leg count (the SAME per-issue figure
    # `IssueFacts.work_leg_count` carries) this row saw at the moment
    # `enqueue_drive_queue` last declared it — see
    # `coord.state._enqueue_drive_queue_local` for where it is stamped, on
    # every `add` (insert OR update-in-place), never carried forward.
    # `remaining_fix_rounds` subtracts this off `facts.work_leg_count`
    # before comparing spend against `max_fix_rounds`, so a row's own
    # budget is measured from ITS OWN baseline — "legs since THIS row was
    # last (re-)declared" — rather than the lifetime total every
    # predecessor row for this issue ever spent. `0` for every row
    # predating this column, which reproduces the pre-#3463
    # `work_leg_count - 1` formula exactly for that row.
    legs_at_enqueue: int = 0
    # #4216: an operator/agent's own record of an out-of-band rescue (a hand
    # push, a fix to a red base, a CI rerun) — `None` when nothing is
    # recorded, otherwise ``{"by", "did", "next", "sha", "at",
    # "stale_after"}`` (see `coord/db.py`'s CREATE TABLE comment for the
    # exact shape). Written by `coord drive-queue note`
    # (`coord.state.set_drive_queue_intervention`) for an operator/agent's
    # own record, and by `coord.reconcile.reconcile_rescued_blocked_rows`'s
    # #4217 tick for a record it auto-detects (`RESCUE_INTERVENTION_BY`) —
    # see `format_intervention_reason` for how it overrides this row's
    # displayed reason while active.
    intervention: dict | None = None
    # #4496: `<repo>#<issue>@<sha>` naming the in-flight hard pre-req (or
    # inferred overlap edge, #2247) THIS row's Work leg actually dispatched
    # from, instead of the repo's base branch. `""` (unset) for every row
    # predating this column and for every row that still dispatches from
    # the base branch as usual — which is every row today, since nothing
    # resolves or writes a real value here yet (that is the dispatch-side
    # follow-up tranche's job); this column and field exist now purely so
    # that tranche has somewhere to write to and `coord drive-queue list`/
    # `coord gates` have somewhere to read from.
    stacked_on: str = ""

    @property
    def key(self) -> str:
        return entry_key(self.repo, self.issue)

    @property
    def gate_reason(self) -> str:
        """What to tell the operator when this entry's gate fires.

        Never empty: an operator who used ``--hold-after`` without a reason
        still gets a sentence naming the entry, because an alert that says
        only "HELD" is one the operator has to go and reconstruct.
        """
        return self.hold_reason or f"deploy gate declared on {self.key}"

    @staticmethod
    def _normalize_hold_scope(value: Any) -> str:
        """Fail closed to the NARROWER scope, never the wider one (#2186).

        Only the literal string ``"fleet"`` opts into the whole-queue stop.
        Anything else — a row from before this column existed (``None`` /
        ``''``), a hand-edited typo, a value a future version doesn't know —
        reads as ``HOLD_SCOPE_ENTRY``, so a malformed value can never
        silently escalate one entry's gate into a fleet-wide one.
        """
        return HOLD_SCOPE_FLEET if str(value or "") == HOLD_SCOPE_FLEET else HOLD_SCOPE_ENTRY

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "QueueEntry":
        """Type one raw queue row.

        ``after_json`` arrives as a real list over the wire (it is typed
        ``list[str]`` on ``coord.board_schema.BoardDriveQueueEntry``) but as
        a JSON *string* when a caller
        reads the table directly, so both are accepted; anything unparseable
        degrades to ``()`` rather than blowing up the whole tick.
        """
        raw_after: Any = row.get("after_json")
        if isinstance(raw_after, str):
            try:
                raw_after = json.loads(raw_after)
            except (TypeError, ValueError):
                raw_after = []
        if not isinstance(raw_after, list):
            raw_after = []
        launched_at = row.get("launched_at")
        return cls(
            repo=str(row.get("repo_name") or ""),
            issue=int(row.get("issue_number") or 0),
            position=int(row.get("position") or 0),
            machine=str(row.get("machine") or ""),
            after=tuple(str(a) for a in raw_after),
            state=str(row.get("state") or STATE_WAITING),
            attempts=int(row.get("attempts") or 0),
            deferrals=int(row.get("deferrals") or 0),
            last_reason=str(row.get("last_reason") or ""),
            reason_at=(
                None
                if row.get("reason_at") is None
                else float(row.get("reason_at"))
            ),
            session_name=str(row.get("session_name") or ""),
            launched_at=None if launched_at is None else float(launched_at),
            launch_host=str(row.get("launch_host") or ""),
            # SQLite hands `hold_after` back as 0/1; a JSON client may send a
            # real bool.  `bool(...)` accepts both and, for a row written
            # before #1757's migration ran, an absent key reads as False —
            # i.e. no gate, which is the pre-#1757 behaviour exactly.
            hold_after=bool(row.get("hold_after") or 0),
            hold_reason=str(row.get("hold_reason") or ""),
            resume_when=str(row.get("resume_when") or ""),
            hold_state=str(row.get("hold_state") or HOLD_NONE),
            hold_probes=int(row.get("hold_probes") or 0),
            hold_scope=cls._normalize_hold_scope(row.get("hold_scope")),
            resumes=int(row.get("resumes") or 0),
            retry_backoff_at=(
                None
                if row.get("retry_backoff_at") is None
                else float(row.get("retry_backoff_at"))
            ),
            max_fix_rounds=(
                None
                if row.get("max_fix_rounds") is None
                else int(row.get("max_fix_rounds"))
            ),
            # #2589: same 0/1-from-SQLite-or-real-bool-from-JSON acceptance
            # as `hold_after` above; absent (a row predating this column)
            # reads `False` — no passthrough, the pre-#2589 behaviour.
            no_acceptance=bool(row.get("no_acceptance") or 0),
            # #3236: same 0/1-or-real-bool acceptance as `hold_after`/
            # `no_acceptance` above; absent (a row predating this column)
            # reads `False` — never a silent destructive gate.
            plan_destructive=bool(row.get("plan_destructive") or 0),
            apply_verdict=str(row.get("apply_verdict") or APPLY_NONE),
            apply_verdict_reason=str(row.get("apply_verdict_reason") or ""),
            apply_verdict_at=(
                None
                if row.get("apply_verdict_at") is None
                else float(row.get("apply_verdict_at"))
            ),
            legs_at_enqueue=int(row.get("legs_at_enqueue") or 0),
            intervention=cls._parse_intervention(row.get("intervention_json")),
            # #4496: absent (a row predating this column) reads identically
            # to "" — "not stacked", the pre-#4496 behaviour exactly.
            stacked_on=str(row.get("stacked_on") or ""),
        )

    @staticmethod
    def _parse_intervention(raw: Any) -> dict | None:
        """``row["intervention_json"]`` -> a `dict`, or `None`.

        Accepts a real `dict` (the `/board`/`/drive-queue` wire shape,
        already JSON-decoded) or a JSON string (reading the table
        directly) — same dual acceptance `from_row`'s `after_json` handling
        gives above. An empty string, `None`, or unparseable/non-object
        JSON all degrade to `None` ("nothing recorded") rather than raising.
        """
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw:
            try:
                decoded = json.loads(raw)
            except (TypeError, ValueError):
                return None
            return decoded if isinstance(decoded, dict) else None
        return None


def entries_from_rows(rows: Iterable[Mapping[str, Any]]) -> list[QueueEntry]:
    """Type a whole queue read, in ``position`` order."""
    return sorted(
        (QueueEntry.from_row(r) for r in rows), key=lambda e: (e.position, e.key)
    )


def write_queue_after(entry: QueueEntry, after: Sequence[str]) -> None:
    """Replace *entry*'s own ``after=`` edges, leaving every other column
    on the row — including the deploy gate's ``hold_state``/``hold_probes``
    and the fix-round baseline ``legs_at_enqueue`` — untouched.

    Deliberately NOT ``enqueue_drive_queue``'s full-row upsert: that path
    treats every field it accepts as freshly operator-declared, so it
    re-arms a fired gate back to ``armed`` (resetting ``hold_probes``) and
    stamps a brand-new ``legs_at_enqueue`` baseline on every call — correct
    for an explicit operator `add`, wrong for an autonomous sweep that only
    wants to drop a stale edge. Goes through
    ``coord.state.update_drive_queue_entry`` instead, which only ever
    writes the columns its own whitelist names — ``after_json`` is in that
    whitelist as the one field an automated caller may replace without
    touching anything else on the row.
    """
    from coord.state import update_drive_queue_entry  # noqa: PLC0415

    update_drive_queue_entry(
        entry.repo,
        entry.issue,
        after_json=json.dumps([str(a) for a in after]),
    )


def record_predicted_after_drop(
    entry: QueueEntry, drops: Sequence[tuple[str, str]],
) -> None:
    """Record, durably, that a stale PREDICTED ``after=`` edge was dropped
    from *entry* — so the drop is recorded on the row itself, not only in
    the sweep's own return value.

    Two sinks, the same split ``coord.commands.drive_queue.
    _record_overlap_prediction``/``._record_reverse_overlap_prediction``
    already use for the opposite event (an edge being ADDED rather than
    dropped): a durable audit row so the drop can be scored or audited
    later, and ``last_reason`` so an operator reading ``coord drive-queue
    list`` right now sees it immediately — even though the entry's own
    next tick attempt will overwrite that column.

    Does nothing when *drops* is empty. Both writes are best-effort: a
    failure here must never surface as the sweep failing to apply the drop
    it already computed and wrote via :func:`write_queue_after`.
    """
    if not drops:
        return
    note = "; ".join(
        f"edge dropped: {dep_key} (predicted, target {reason})"
        for dep_key, reason in drops
    )
    try:
        from coord.audit import record_audit  # noqa: PLC0415
        from coord.overlap_predict import (  # noqa: PLC0415
            AUDIT_CATEGORY,
            EVENT_PREDICTED_DROPPED,
        )

        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_PREDICTED_DROPPED,
            actor="board-doctor",
            summary=note,
            repo=entry.repo,
            issue=entry.issue,
            details={
                "dropped": [
                    {"after": dep_key, "reason": reason} for dep_key, reason in drops
                ],
            },
        )
    except Exception:  # noqa: BLE001 — recording must never fail the sweep
        pass
    try:
        from coord.state import update_drive_queue_entry  # noqa: PLC0415

        update_drive_queue_entry(entry.repo, entry.issue, last_reason=note)
    except Exception:  # noqa: BLE001 — same
        pass


def record_order_only_after_drop(
    entry: QueueEntry, drops: Sequence[tuple[str, str]],
) -> None:
    """Record, durably, that a stale ORDER-ONLY ``after=`` edge was
    dropped from *entry* (#4263) — the ``--order-only`` twin of
    :func:`record_predicted_after_drop`, same two sinks, same best-effort
    posture, differing only in the audit event type and the note's own
    ``(order-only, ...)`` provenance tag so a later reader can tell which
    kind of edge this was without re-deriving it from the drop reason
    alone.

    Does nothing when *drops* is empty.
    """
    if not drops:
        return
    note = "; ".join(
        f"edge dropped: {dep_key} (order-only, target {reason})"
        for dep_key, reason in drops
    )
    try:
        from coord.audit import record_audit  # noqa: PLC0415
        from coord.overlap_predict import (  # noqa: PLC0415
            AUDIT_CATEGORY,
            EVENT_ORDER_ONLY_DROPPED,
        )

        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_ORDER_ONLY_DROPPED,
            actor="board-doctor",
            summary=note,
            repo=entry.repo,
            issue=entry.issue,
            details={
                "dropped": [
                    {"after": dep_key, "reason": reason} for dep_key, reason in drops
                ],
            },
        )
    except Exception:  # noqa: BLE001 — recording must never fail the sweep
        pass
    try:
        from coord.state import update_drive_queue_entry  # noqa: PLC0415

        update_drive_queue_entry(entry.repo, entry.issue, last_reason=note)
    except Exception:  # noqa: BLE001 — same
        pass


def effective_max_fix_rounds(
    entry: QueueEntry, config_default: int | None
) -> int:
    """The ``--max-fix-rounds`` value the tick launches *entry* with (#2604).

    Resolution order, most specific wins:

    1. ``entry.max_fix_rounds`` — this entry's own ``coord drive-queue add
       --max-fix-rounds`` override.
    2. ``config_default`` — the fleet's ``pipeline.max_fix_rounds``, when set.
    3. :data:`DEFAULT_TICK_MAX_FIX_ROUNDS` — deliberately lower than
       ``coord drive``'s own interactive default (3): see that constant's
       docstring for why an unattended round costs more than an attended one.

    Never returns a value below 1 — a non-positive ``config_default`` (which
    :func:`coord.config._parse_pipeline` already rejects at load time, but a
    hand-built ``PipelineConfig`` in a test is not obligated to) falls back to
    :data:`DEFAULT_TICK_MAX_FIX_ROUNDS` rather than producing a drive that
    cannot spend even one fix round.
    """
    if entry.max_fix_rounds is not None and entry.max_fix_rounds >= 1:
        return entry.max_fix_rounds
    if config_default is not None and config_default >= 1:
        return config_default
    return DEFAULT_TICK_MAX_FIX_ROUNDS


def total_fix_round_budget(entry: QueueEntry, config_default: int | None) -> int:
    """#2972: the TOTAL work legs *entry* is allowed across its whole life —
    one unconditional initial work leg plus :func:`effective_max_fix_rounds`
    fix rounds — regardless of how many times its drive session has died and
    been relaunched.

    This is the number the bug report's evidence table is measured against:
    "one drive should yield at most work + 2 fixes = 3 legs". Kept as its own
    tiny function (rather than inlining ``+ 1`` at each call site) so
    :func:`remaining_fix_rounds` and :func:`_reconcile_running`'s ceiling
    check are provably reading the SAME number — see this module's "one
    question, one answer" posture elsewhere (`effective_max_fix_rounds`
    itself is the sole resolver of the per-drive figure this builds on).
    """
    return effective_max_fix_rounds(entry, config_default) + 1


def remaining_fix_rounds(
    entry: QueueEntry, facts: IssueFacts, config_default: int | None
) -> int:
    """#2972: fix rounds still available to *entry* — the budget a relaunch
    resumes rather than restarts.

    ``facts.work_leg_count`` is every work-like assignment `build_board_view`
    has EVER seen for this issue, across every drive session this entry (and
    every predecessor row for the same issue) has ever had. #3463: what this
    row has itself SPENT is that lifetime total minus
    ``entry.legs_at_enqueue`` — the lifetime count as of the moment THIS row
    was last (re-)declared by `enqueue_drive_queue` — not the raw lifetime
    total. Subtracting the one unconditional initial work leg turns that
    into "fix rounds already spent"; subtracting THAT from
    :func:`effective_max_fix_rounds`'s plain per-drive allowance (NOT
    :func:`total_fix_round_budget` — that figure already has the initial
    work leg folded in, and folding it in a second time here would hand a
    brand-new entry, with zero legs spent, a budget one round wider than
    `coord drive`'s own interactive default ever allows) is what makes a
    second (or third, or fourth) relaunch get a SMALLER budget than the
    first, instead of the same fresh one every time — the exact defect
    quadraui#625 reported: four work legs dispatched against a
    ``pipeline.max_fix_rounds`` of 2 (budget 3), because each relaunch's
    ``coord drive --max-fix-rounds`` was computed from `entry` alone, blind
    to what prior sessions had already spent. A fresh entry (``work_leg_count
    == legs_at_enqueue``) reads back exactly :func:`effective_max_fix_rounds`
    — unchanged from every pre-#2972 launch, and unchanged by #3463 for a row
    predating the ``legs_at_enqueue`` column (``0``, reproducing the old
    ``work_leg_count - 1`` formula exactly).

    #3463: this is also what makes an explicit ``coord drive-queue remove``
    + ``add`` actually hand out a fresh budget, as the #3454 ceiling message
    promises — the re-added row's own ``legs_at_enqueue`` is stamped at
    THAT ``add``, not inherited from a predecessor row. It does NOT change
    the #2972 guarantee that a bare relaunch (no `add` in between) gets no
    fresh budget: a relaunch never calls `enqueue_drive_queue` at all, only
    `update_drive_queue_entry`, so `legs_at_enqueue` never moves between
    relaunches of the SAME row.

    Never negative — an entry that has already met or exceeded
    :func:`total_fix_round_budget` reads ``0`` (no more fix rounds), the
    signal `_reconcile_running` uses to stop relaunching altogether rather
    than pass a session a budget it cannot spend down further.

    #3998 deploy skew: a row's ``legs_at_enqueue`` baseline was stamped at
    `add`/relaunch time under WHATEVER definition of "work leg" was live
    then. A row added before this change landed has infra-failed launches
    baked into that baseline; ``facts.work_leg_count`` now excludes them
    going forward, so ``fix_rounds_spent`` under-counts by up to that many
    legs until the row is next re-added (`remove` + `add` re-stamps the
    baseline fresh). Harmless in the direction that matters — it can only
    hand out a few EXTRA rounds to a pre-existing row, never fewer — and
    `entry.attempts` / `max_attempts` remains an independent bound on that
    same row regardless.
    """
    fix_rounds_spent = max(
        facts.work_leg_count - entry.legs_at_enqueue - 1, 0
    )
    return max(effective_max_fix_rounds(entry, config_default) - fix_rounds_spent, 0)


# ── aggregate summary (#2428 DQW-1) ───────────────────────────────────────────
#
# Ported field-for-field from `tui/src/app/drive_queue.rs`'s
# `summarize_drive_queue`/`DriveQueueSummary` — see that module's own comments
# for the #2186 incident behind "blocked outranks a fleet-held gate, which
# outranks a stall" and for why `fleet_held` (not `held`) is what actually
# stops the queue. Kept here, next to `entries_from_rows`, rather than in
# `coord/dashboard/server.py`, so any future consumer (a CLI summary, another
# server) gets the exact same counts without re-deriving them.


def _entry_is_pending(entry: QueueEntry) -> bool:
    """Rows that still have work ahead — `done` entries are history."""
    return entry.state not in STATE_DONE_LIKE


def _entry_is_holding(entry: QueueEntry) -> bool:
    """Is this row's OWN deploy gate currently fired? Scope-agnostic."""
    return entry.hold_state == HOLD_FIRED


def _entry_stops_fleet(entry: QueueEntry) -> bool:
    """Does this row's fired gate stop the WHOLE queue (#2186)?"""
    return _entry_is_holding(entry) and entry.hold_scope == HOLD_SCOPE_FLEET


def _after_satisfied(
    entry: QueueEntry,
    all_entries: Sequence[QueueEntry],
    prereq_truth: Mapping[str, "EntryTruth"] | None = None,
    tranche_members: Mapping[str, str] | None = None,
    ride_along_members: Mapping[str, str] | None = None,
) -> bool:
    """Is *entry*'s `after=` list satisfied by the queue it sits in?

    Same conservative, local read as the Rust original: a pre-req not
    present in *all_entries* at all is treated as satisfied (it may have
    landed long ago); a pre-req whose OWN gate has fired is unsatisfied even
    though its row has by then reconciled to `done`.

    *prereq_truth* (#3934) maps a pre-req key to its LIVE, just-reconciled
    :class:`~coord.entry_truth.EntryTruth`, when the caller has one. Once
    present for a key WITH something decisive to say, it decides that edge
    outright — the pre-req's own queue-row `state` (a latched conclusion
    that can go stale the moment a different actor changes the pre-req's
    reality without rewriting that row, e.g. vimcode#2140: pre-req
    quadraui#2256 sat `blocked` while the feature it named had already
    shipped upstream) is never consulted for a key a live truth already
    answers — `other.state` only decides a key `prereq_truth` has nothing
    decisive to say about: absent entirely, :data:`~coord.entry_truth.
    NEXT_ACTION_UNKNOWN` (no live access was even gathered this tick), or
    an ESCALATE whose `escalate_probe_failure` is set (a live read FAILED
    rather than confirming an operator is actually needed — inconclusive,
    same as UNKNOWN).

    Checked BEFORE the `_entry_is_holding` scan just above: a pre-req
    whose own deploy gate is CURRENTLY FIRED is unsatisfied regardless of
    what a live truth says about it — `mark_done` on a `done` row whose
    gate has since fired is a real, later fact a `reconcile_entry` call
    taken before the gate fired cannot see, so the gate always wins.

    *tranche_members* (#4227) maps a pre-req key to the master key of the
    in-flight tranche row that will close it (:func:`tranche_prereq_
    members`). It is the one exception to the "absent from *all_entries*
    means satisfied" rule above, and it has to be: a pre-req a tranche
    row has claimed is absent from the queue BECAUSE it is mid-flight, so
    the "it may have landed long ago" reading is exactly inverted for it.
    Checked first, before the gate and live-truth readings, since neither
    has a row to read for a key with no `QueueEntry` at all. A key absent
    here (or the mapping being ``None``) is the pre-#4227 behaviour.

    *ride_along_members* (#4245 part 7) is the identical exception, for a
    pre-req riding (or anchoring) a ride-along bundle
    (:func:`ride_along_prereq_members`) — same reasoning, same priority,
    EXCEPT when the mapped anchor's own row already reads
    :data:`STATE_DONE_LIKE`: a `"done"` member's anchor has landed, so the
    edge is satisfied rather than deferred (see that function's own
    docstring).

    #4346: every path below that would otherwise call *key* satisfied — a
    `MARK_DONE` *prereq_truth*, a row reaching `STATE_DONE_LIKE`, or *key*
    being absent from *all_entries* altogether (the "may have landed long
    ago" reading above) — first checks :func:`is_release_gated_upstream_gap`
    and reads as unsatisfied instead when it says so. Without this,
    `DriveQueueSummary.eligible` (built from this function) and
    `_resolve_prereqs`'s own verdict could disagree on the identical
    release-gated row (#2096) — the summary would count it eligible while
    the next tick still blocks it.
    """
    for key in entry.after:
        if (tranche_members or {}).get(key) is not None:
            return False
        ride_along_anchor = (ride_along_members or {}).get(key)
        if ride_along_anchor is not None:
            anchor_state = next(
                (other.state for other in all_entries if other.key == ride_along_anchor), None
            )
            if anchor_state not in STATE_DONE_LIKE:
                return False
        if any(other.key == key and _entry_is_holding(other) for other in all_entries):
            return False
        truth = (prereq_truth or {}).get(key)
        if truth is not None and truth.next_action != NEXT_ACTION_UNKNOWN:
            if truth.next_action == NEXT_ACTION_MARK_DONE:
                if is_release_gated_upstream_gap(entry.repo, entry.issue, key):
                    return False
                continue
            if not (
                truth.next_action == NEXT_ACTION_ESCALATE
                and truth.escalate_probe_failure
            ):
                return False
            # else: an inconclusive probe failure — fall through to the
            # dep's own queue-row `state` below, same as UNKNOWN/absent.
        unsatisfied = any(
            other.key == key and other.state not in STATE_DONE_LIKE
            for other in all_entries
        )
        if unsatisfied:
            return False
        if is_release_gated_upstream_gap(entry.repo, entry.issue, key):
            return False
    return True


@dataclass(frozen=True)
class DriveQueueSummary:
    """Aggregate reading over a whole (or `?repo=`-filtered) queue read.

    ``level`` is the same ascending-severity rank
    `tui/src/app/drive_queue.rs::DriveQueueLevel` computes — `"empty"` <
    `"normal"` < `"stalled"` < `"held"` < `"blocked"` — so a client can badge
    the panel sidebar without re-deriving the ranking rule.
    """

    level: str = "empty"
    # #2428: total non-`done` rows — the Rust original never materializes
    # this as a struct field (it's implicit in the loop's filter), but a web
    # sidebar wants a single "N pending" headline as much as it wants the
    # breakdown, so it is added here rather than left for the client to sum.
    pending: int = 0
    running: int = 0
    waiting: int = 0
    blocked: int = 0
    # Waiting rows whose in-queue pre-reqs are all satisfied — rows a tick
    # could plausibly pick up next. Zero-with-waiting-rows is the stall.
    eligible: int = 0
    # Rows whose OWN deploy gate has fired, any scope — purely informational.
    held: int = 0
    # Rows whose FLEET-scoped deploy gate has fired — non-zero means the tick
    # will launch nothing at all, whatever `eligible` says.
    fleet_held: int = 0


def summarize_drive_queue(
    entries: Sequence[QueueEntry],
    prereq_truth: Mapping[str, "EntryTruth"] | None = None,
    tranche_members: Mapping[str, str] | None = None,
    ride_along_members: Mapping[str, str] | None = None,
) -> DriveQueueSummary:
    """Summarise *entries* — pure, no clock, no DB. See :class:`DriveQueueSummary`.

    *prereq_truth* (#3934) is passed straight through to :func:`_after_satisfied`
    — see its own docstring.

    *tranche_members* (#4227) is passed straight through to
    :func:`_after_satisfied` too — a `waiting` row whose pre-req is riding
    an in-flight tranche is NOT `eligible`, since a tick would refuse to
    launch it (:func:`_resolve_prereqs`' matching check). Such a row does
    NOT make the queue read `"stalled"` either: see `tranche_deferred`
    below for why a tranche in flight is work moving, not a stall.

    *ride_along_members* (#4243 part 7) is the identical exception for a
    pre-req riding (or anchoring) an in-flight ride-along bundle — same
    reasoning, counted into the same `tranche_deferred` bucket below (both
    answer "is this waiting row held back by work that is moving, just not
    as a `QueueEntry`").
    """
    pending = sum(1 for e in entries if _entry_is_pending(e))
    held = sum(1 for e in entries if _entry_is_holding(e))
    fleet_held = sum(1 for e in entries if _entry_stops_fleet(e))
    running = waiting = blocked = eligible = 0
    # #4227/#4243: `waiting` rows held back ONLY because a pre-req is riding
    # an in-flight tranche or ride-along bundle. Not `eligible` (a tick
    # would refuse to launch them), but not a stall either — the bundle IS
    # the work they are waiting on, and it is moving, it just isn't a
    # `QueueEntry` this summary can count under `running`.
    tranche_deferred = 0
    for e in entries:
        if not _entry_is_pending(e):
            continue
        if e.state == STATE_RUNNING:
            running += 1
        elif e.state == STATE_BLOCKED:
            blocked += 1
        elif e.state == STATE_WAITING:
            waiting += 1
            if _after_satisfied(e, entries, prereq_truth, tranche_members, ride_along_members):
                eligible += 1
            elif any(
                (tranche_members or {}).get(dep) or (ride_along_members or {}).get(dep)
                for dep in e.after
            ):
                tranche_deferred += 1
        # An unrecognised state from a newer daemon: counted in `pending`
        # above (it is not `done`) but never as waiting/eligible/running/
        # blocked, so it can neither trigger nor mask a stall.

    if blocked > 0:
        # Blocked outranks stalled — a hard stop is worse news than a queue
        # that is merely waiting for capacity.
        level = "blocked"
    elif fleet_held > 0:
        # #1757/#2186: a FLEET-scoped fired gate outranks a stall, even a
        # real one — "3 waiting, none eligible" is a symptom here, and "you
        # have a deploy to do" is the cause.
        level = "held"
    elif waiting > 0 and eligible == 0 and running == 0 and tranche_deferred == 0:
        # Nothing running AND nothing that could start. #4227: a row
        # deferred behind an in-flight tranche counts as something moving
        # — see `tranche_deferred` above.
        level = "stalled"
    elif running > 0 or waiting > 0:
        level = "normal"
    else:
        level = "empty"

    return DriveQueueSummary(
        level=level,
        pending=pending,
        running=running,
        waiting=waiting,
        blocked=blocked,
        eligible=eligible,
        held=held,
        fleet_held=fleet_held,
    )


# ── per-issue assignment leg counts (#3060) ────────────────────────────────
#
# `drive_queue.attempts` is a relaunch counter on the QUEUE ROW: a relaunch
# resets it while the fix budget it's meant to track keeps burning (#2972),
# so it is the wrong number for "how much work has actually happened on this
# issue". This is the right one — a per-`AssignmentType` count of every
# dispatched leg, all-time, keyed the same way the queue itself keys a row
# (:func:`entry_key`, ``"repo#N"``) so a client can look a queue entry's
# counts up directly. Pure aggregation, same posture as
# :func:`summarize_drive_queue` above: the caller fetches the rows (from
# `assignments` + `assignments_archive` on the daemon, or from a fixture's
# seeded board), this just counts them.

#: #3998: reserved pseudo-type key `coord.state._leg_counts_local` folds a
#: WORK_LIKE issue's infra-failed-launch count under, in the SAME per-issue
#: ``by_type`` map every real :data:`~coord.models.AssignmentType` string is
#: counted under. Deliberately never a real assignment type (``in WORK_LIKE``
#: is always ``False`` for it), so every existing ``kind in WORK_LIKE``
#: filter — this module's own `build_board_view` fold into `work_leg_count`,
#: `coord.commands.drive_queue`'s `lifetime_legs` display — excludes it
#: automatically, with no change needed at either call site.
INFRA_FAILED_LAUNCH_KEY = "infra_failed_launch"


def compute_leg_counts(
    rows: Iterable[tuple[str, int, str]],
) -> dict[str, dict[str, int]]:
    """Build the ``"repo#N" -> {assignment_type: count}`` map from raw
    ``(repo_name, issue_number, type)`` triples.

    Returns only the types actually present in *rows* — never a fixed
    three-column ``{work, review, smoke}`` shape — so a thirteenth
    ``AssignmentType`` value shows up automatically with no code change here,
    the same "nothing can silently vanish" posture ``coord/reports.py``'s
    ``_ordered()`` takes for drive-queue states. The caller decides how many
    of the returned types to render.
    """
    counts: dict[str, dict[str, int]] = {}
    for repo, issue, assignment_type in rows:
        by_type = counts.setdefault(entry_key(repo, issue), {})
        t = assignment_type or "work"
        by_type[t] = by_type.get(t, 0) + 1
    return counts


# ── the board projection ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class IssueFacts:
    """Everything the tick needs to know about one issue, and nothing else.

    All four fields come off ``GET /board`` — no ``gh`` call, no CLI prose.
    ``known=False`` means the board has never heard of this issue at all
    (unsynced, or a typo'd number), which is deliberately NOT the same as
    "open": an unknown pre-req is unsatisfiable, an open one merely defers.
    """

    known: bool = False
    issue_state: str = ""  # "open" / "closed" / "" when the board has no row
    # #2858: how long ago the `issues` cache row behind `issue_state` was
    # last refreshed by `coord.serve_app._sync_issues_tick` — `None` when
    # the board carried no `synced_at` for this issue at all (no issues row,
    # or a payload built before #2858). Populated by `build_board_view`;
    # see `issue_cache_stale` for the ONE thing this changes.
    issue_synced_at: float | None = None
    merged: bool = False  # a work-like assignment with status == 'merged'
    # #3384: GitHub's own witness that a human explicitly reopened this
    # issue (`stateReason == "reopened"` off `gh issue list`/`get_open_
    # issues`) — `False` for an issue that has simply never been closed.
    # `merged` above is a permanent historical record: once any work-like
    # assignment for this issue reaches `status == "merged"` it never
    # un-merges, even after the issue is reopened for incomplete work
    # (claude-coordinator#3384 — a PR merged with its goal unmet, reopened,
    # and a freshly re-queued entry still short-circuited straight to
    # `done` on the strength of that stale record). `reopened` is what lets
    # `landed` below tell that apart from quadraui-style repos whose merged
    # PRs never auto-close the linked issue at all — both otherwise read
    # identically as `merged=True, issue_state="open"`.
    reopened: bool = False
    active_work: bool = False  # a NON-terminal work-like assignment
    # #3239: a work-like assignment with status == 'done' — completed
    # successfully but not yet merged (still owed Test/Review/Merge). Unlike
    # `merged`/`landed`, `True` here does NOT mean the issue is finished; it
    # means a PRIOR attempt's dispatch definitely reached `coord assign` and
    # ran the work to completion. See `_dispatch_produced_nothing`'s
    # docstring for why that is exactly the fact its own timestamp
    # comparison cannot see: a relaunch after a `done` leg dispatches no NEW
    # assignment by design (there is nothing left to dispatch), which reads
    # identically to a genuine pre-`coord assign` crash unless this is
    # checked separately.
    work_done: bool = False
    # #3931: a work-like assignment reaped `coord.agent.REFUSED_PREMISE`
    # whose own 0-commit refusal was specifically the "already implemented"
    # shape (`coord.worker_events.classify_zero_commit_outcome` ==
    # ``"already_done"``). That only ever happens from an EXPLICIT
    # `WORK_OUTCOME: already-done` marker — the #3923 prose heuristic
    # (`looks_like_premise_refusal`'s six-phrase list) classifies the exact
    # same "already implemented" finding as plain ``"premise"``, never
    # ``"already_done"``, so a pre-#3931 worker whose message matches only
    # that prose still parks `refused_premise` but leaves this flag `False`
    # — its dependent still waits on an operator's `clear-refusal`, same as
    # before this issue. See `build_board_view`'s population of this field
    # for exactly which text it reads this off.
    #
    # Distinct from the generic `refused_premise` shape (a worker finding the
    # issue's stated PREREQUISITE unmet, not already satisfied): that shape
    # genuinely has nothing to satisfy a dependent with, so it must NOT
    # release anything `--after` it — only "already done" means the
    # prerequisite the dependent names actually exists, just without a
    # commit/merge `facts.landed` can see. `_resolve_prereqs` treats this
    # exactly like `landed` for THAT purpose, releasing any entry chained
    # `--after` this issue (#3931 item 4) without waiting for an operator to
    # notice the park and run `clear-refusal` — the queue's own evidence
    # already answers the question `landed` alone could not.
    #
    # Best-effort, same caveat as `merge_resolution` below: the worker's
    # final message is only visible here when it was captured into
    # `completion_summary` (a "### Summary" heading in the transcript,
    # `coord.notify._capture_completion_summary`) — a refusal whose message
    # never used that heading leaves this `False`, same as #3923 left the
    # bare ADVISORY default for a worker whose prose matched none of its
    # markers.
    already_done: bool = False
    # #1891: this issue's CURRENT merge-queue entry is refused for nothing
    # stronger than "CI checks have not reported yet" — see
    # `build_board_view`'s population of this field for exactly which board
    # sections it reads (and why it reads BOTH of them) and
    # `_reconcile_running`'s `parked` outcome for the one place it changes a
    # decision.
    merge_ci_pending: bool = False
    # The actual board/queue reason text `merge_ci_pending` was derived from
    # (e.g. ``"CI running: build, lint"``) — carried alongside the bool
    # purely for diagnostics, so a `parked` reconcile's `reason` can quote
    # the SAME text an operator would see on `IssueState.merge_reason`
    # instead of a generic synthesised sentence.
    merge_ci_pending_reason: str = ""
    # #2158: PROVENANCE of `merge_ci_pending` — `True` when it came from the
    # live `merge_plan` row's own reason (a fresh re-derivation performed at
    # board-render time, every board build), `False` when the ONLY witness
    # was the raw `merge_queue` row's persisted `error`.
    #
    # That distinction is the whole of #2158. The raw `error` is written by a
    # live `coord merge` attempt and by nothing else — so for a `parked`
    # entry, which by construction runs no merge, it is frozen at the very
    # attempt that parked it. The predicate that releases the park was
    # refreshed only by the action the park withholds, and an entry could sit
    # parked for hours (7h25m on claude-coordinator#2138, 2026-08-12) citing
    # CI that finished 41 seconds before the park was even written.
    #
    # A `True` reading is self-refreshing and can be trusted indefinitely: the
    # next board build re-derives it and it goes false the moment CI reports.
    # A `False` reading cannot refresh itself at all, so `plan_tick` ages it
    # out (:data:`PARK_STALE_SECONDS`) rather than trusting it forever.
    merge_ci_pending_live: bool = False
    # #3254: this issue's CURRENT merge-queue entry is refused for nothing
    # stronger than #1904's `checks_absent` (`coord.merge_queue.
    # is_ci_absent_reason`) — a repo that declares CI reported ZERO checks
    # for the PR, most commonly because the `pull_request` webhook that would
    # have created a check suite never fired. Computed the SAME way as
    # `merge_ci_pending` (the board's own current read of this entry's merge
    # gate) but deliberately kept SEPARATE from it: `merge_ci_pending`'s four
    # siblings are self-refreshing (more real time resolves them), so they
    # park; `checks_absent` cannot self-refresh at all — a merge retry never
    # re-fires the `pull_request` webhook, only a new commit does — so
    # `_reconcile_running` gives this fact the OPPOSITE queue-level
    # treatment (block, not park). See that function's own comment for the
    # full reasoning.
    merge_ci_absent: bool = False
    # The actual board/queue reason text `merge_ci_absent` was derived from —
    # same purpose as `merge_ci_pending_reason` above.
    merge_ci_absent_reason: str = ""
    # #2230: this issue's merge-plan STATUS — `coord.merge_queue.PLAN_READY`/
    # `PLAN_BLOCKED`/`PLAN_MERGING`/`PLAN_MERGED`/`PLAN_NEEDS_ATTENTION` — as
    # of the LIVE `merge_plan` section of a `/board` fetch, i.e. served off
    # the tick-refreshed gate snapshot (#1336 Invariant 1: no `gh` call on
    # this read path). `''` when the entry has no merge-queue row at all
    # right now (never enqueued, already drained out of PENDING, or this
    # board fetch has no `merge_plan` section — see
    # `_local_merge_queue_rows`'s docstring for the one lane that doesn't:
    # the daemon-host tick, which reads the local DB directly). Unlike
    # `merge_ci_pending`, which only ever says "still shut", this is the
    # general READY/BLOCKED reading `_reconcile_blocked` needs to release a
    # `blocked` entry whose gate cleared for a reason OTHER than CI — a
    # review approval, a smoke verdict, a staleness re-run — not just CI.
    merge_gate_status: str = ""
    # The plan's own `reason` alongside `merge_gate_status`, carried purely
    # for diagnostics — same posture as `merge_ci_pending_reason` above.
    merge_gate_reason: str = ""
    # #2273: the newest `dispatched_at` across EVERY work-like assignment
    # `build_board_view` has ever seen for this issue, whatever its current
    # `status` — unlike `merged`/`active_work` this is a HIGH-WATER MARK, not
    # a "right now" reading, because `_dispatch_produced_nothing` needs to
    # tell "nothing was ever dispatched during THIS launch" apart from "the
    # assignment this launch dispatched already went terminal" — the latter
    # still proves dispatch itself succeeded. `None` when this issue has no
    # assignment carrying a `dispatched_at` at all (never dispatched, or
    # every row predates that column).
    last_dispatched_at: float | None = None
    # #2972: total WORK_LIKE assignment count for this issue, ALL TIME —
    # across EVERY drive session a relaunched entry has had, not just the one
    # that just died. Sourced from #3060's `coord.state.leg_counts()` (see
    # `build_board_view`'s *leg_counts* parameter), the SAME all-time,
    # archive-spanning count `compute_leg_counts` already builds — not a
    # fresh count of this function's own kept so there is exactly one
    # implementation of "how many legs has this issue had" for a caller to
    # get wrong twice. This is what lets `remaining_fix_rounds` cap an
    # entry's TOTAL work legs: the bug this closes is that a relaunch after
    # "session gone, work still active on the board" used to get a FRESH
    # `--max-fix-rounds` budget every time, so `pipeline.max_fix_rounds`
    # capped a single drive's fix rounds but never the entry's total —
    # quadraui#625 ran 4 work legs against a budget of 3. `0` when
    # *leg_counts* is omitted (every pre-#2972 caller) or names nothing for
    # this issue (never dispatched) — reads as "budget untouched", never as a
    # false ceiling trip.
    work_leg_count: int = 0
    # #3998: ALL-TIME count, same scope as `work_leg_count` above, of
    # WORK_LIKE assignments for this issue that ended WITHOUT a worker
    # session ever starting — a worktree-setup failure, a pre-session
    # API/HTTP error, or a launch refused for a live conflicting worktree
    # (#3912). `work_leg_count` above EXCLUDES these by construction (see
    # `coord.state._leg_counts_local`'s split of real vs infra-failed rows
    # before folding into `leg_counts`'s per-type map) — this field is pure
    # diagnostics, carried so a ceiling block's reason can report "N work
    # legs + M infra-failed launches" instead of silently losing the infra
    # count, never consulted by `remaining_fix_rounds` itself. `0` when
    # *leg_counts* is omitted or names nothing for this issue, same as
    # `work_leg_count`.
    infra_failed_leg_count: int = 0
    # #3502: the worker's (and reviewer's, when it overrode) own
    # self-reported `ISSUE_RESOLUTION:` judgment for the merged work-like
    # assignment behind `merged` — one of
    # `coord.models.ISSUE_RESOLUTION_VALUES`. Sourced the same way every
    # other field on this dataclass is (straight off `GET /board`'s own
    # `completion_summary` column via `coord.models.parse_issue_resolution`
    # — no extra `gh` call, no second review-findings fetch; the merge
    # gate's own fuller derivation, which also folds in the reviewer's
    # judgment via the GitHub message bus, lives in
    # `coord.merge_queue._issue_resolution_for_entry` and is NOT
    # re-implemented here). Defaults to
    # `coord.models.DEFAULT_ISSUE_RESOLUTION` ("resolved") — the pre-#3502
    # behaviour — for every row with no marker, no `completion_summary` at
    # all, or predating this field.
    merge_resolution: str = DEFAULT_ISSUE_RESOLUTION

    @property
    def open(self) -> bool:
        return self.issue_state == "open"

    @property
    def closed(self) -> bool:
        return self.issue_state == "closed"

    @property
    def landed(self) -> bool:
        """The work is done, by either witness.

        Both are checked because #611 leaves merged work with ``branch=None``
        rows the merge projection can miss, and quadraui-style repos can merge
        a PR into ``develop`` while the linked issue stays open — so neither
        signal alone is reliable.

        #3384: `reopened` is the one override neither of those signals sees.
        `closed` wins outright whenever it is true — a merge that legitimately
        re-closed a reopened issue is done, full stop. But when the issue is
        currently OPEN and carries GitHub's own "a human explicitly reopened
        this" witness, a bare `merged` reading must NOT count: it is provably
        stale — the very act of reopening is an operator's statement that an
        earlier merge did not finish the work, and trusting the merge record
        over it is claude-coordinator#3380's incident replayed (a PR merged
        with its goal unmet, reopened, and every entry gated `--after` it
        released anyway). An issue that has simply never closed (the
        quadraui case above) never sets `reopened`, so this changes nothing
        for it.
        """
        if self.closed:
            return True
        if self.reopened:
            return False
        return self.merged

    @property
    def merged_partial(self) -> bool:
        """(#3502) True when `merged` is the LANDING witness (never a
        closed-issue witness — see `landed`'s docstring) AND the worker/
        reviewer marked this PR as not fully resolving the issue.

        `landed` is unaffected by this (still True — the queue entry has
        nothing left to dispatch) but a caller recording the terminal
        queue state should write `STATE_MERGED_PARTIAL`, not `STATE_DONE`,
        when this is True — see `_merge_landed_state`.

        Deliberately excludes the `closed` case: a human closing the issue
        (even one carrying a non-default `merge_resolution` from an
        earlier merge) is its own, stronger "done" signal and should read
        as plain `done`, not `merged-partial`.
        """
        return (
            self.merged
            and not self.closed
            and self.merge_resolution != DEFAULT_ISSUE_RESOLUTION
        )


def _merge_landed_state(
    facts: "IssueFacts", *, confirmed_merged: bool = False
) -> tuple[str, str]:
    """(state, witness) for a `facts.landed` issue (#3502).

    `STATE_DONE`/`"merged"`|`"issue closed"` is the pre-#3502 pair, used for
    every landed issue EXCEPT the one new case: `facts.merged_partial` —
    the merge witness fired but the worker/reviewer said this PR does not
    fully resolve the issue — which gets `STATE_MERGED_PARTIAL` instead, so
    a `coord drive-queue list`/TUI read never shows a row that still needs
    real work as indistinguishable from a clean `done`.

    Centralised so every call site below that folds `facts.landed` (or an
    equivalent live-confirmed-merge reading) into a terminal write can't
    drift from each other (#2096: one question, one answer) — two in
    `_reconcile_running`, plus the `_capacity_for` STATE_PARKED/BLOCKED/
    FAILED/MERGED_PARTIAL sweep, `_cordon_reason`, and the retroactive
    `done` -> `merged-partial` self-heal pass (#3863), six in total.

    *confirmed_merged* (#3863): set by a caller that already has evidence
    of the MERGE itself STRONGER than the cached board — specifically the
    drive's own live `verify_merged` call behind a confirmed `own_reason`.
    `live_prereq_terminal`'s live re-check does NOT pass this: its one live
    call, `work_is_terminal(..., branch="")`, always checks with an empty
    branch, so it can only ever confirm the issue is CLOSED, never that a
    PR merged (`work_is_terminal`'s `elif branch and pr_is_merged(...)`
    cannot fire with `branch=""`) — that caller resolves straight to
    `STATE_DONE`/`"issue closed"` itself rather than asking this function at
    all, because a close is `facts.landed`'s "closed wins outright" case
    regardless of any stale `merge_resolution`. `facts.merged_partial`
    additionally requires `facts.merged`, which is
    sourced from the SAME cached `/board` snapshot `facts.merge_resolution`
    is — and that snapshot's `assignments` row can still read `status=
    'done'` for a while after the merge actually landed: the flip to
    `'merged'` is a SEPARATE, later write (`coord.reconcile.py`'s own sweep
    calling `state.mark_assignment_merged`), with no ordering guarantee
    against the live merge confirmation a caller here already has in hand.
    Without this, a drive that exits confirming a partial-resolution merge
    during exactly that lag window reads `facts.merged_partial` as `False`
    — the cache simply has not caught up — and lands `STATE_DONE` instead
    of `STATE_MERGED_PARTIAL`. Passing `True` answers the "did it merge"
    half from the caller's own stronger evidence instead of `facts.merged`;
    it does NOT also assume "resolved" — `facts.merge_resolution` (and
    `facts.closed`, a human's own stronger override) still decide partial
    vs. plain done, because a live merge confirmation says nothing about
    the worker's/reviewer's `ISSUE_RESOLUTION:` verdict.
    """
    merged_partial = (
        facts.merged_partial
        if not confirmed_merged
        else (
            not facts.closed
            and facts.merge_resolution != DEFAULT_ISSUE_RESOLUTION
        )
    )
    if merged_partial:
        return (
            STATE_MERGED_PARTIAL,
            f"merged, issue intentionally left open ({facts.merge_resolution})",
        )
    if confirmed_merged:
        # Accurate witness, not just a convenient default: `confirmed_merged`
        # is reserved for a caller with actual merge evidence (see this
        # function's own docstring) — a caller with only a closed-or-merged
        # reading (`live_prereq_terminal`) does not set it.
        return STATE_DONE, "merged"
    witness = "merged" if facts.merged else "issue closed"
    return STATE_DONE, witness


def _issue_cache_stale(facts: IssueFacts, now: float | None) -> bool:
    """True when *facts*' ``issue_synced_at`` is old enough (#2858) that a
    NEGATIVE ``landed`` reading — the board's ``issues`` cache still says
    "open" — should not be trusted as current, because the cache that fact
    came from may simply not have caught up with a merge/close yet (a
    starved :func:`coord.serve_app._sync_issues_tick`).

    ``now=None`` — the same "no clock, no age" convention every other
    staleness check in this module uses (see :func:`_park_reading_age`) —
    and a ``facts.issue_synced_at`` of ``None`` (no ``issues`` row at all, or
    a board payload built before #2858) both read as "not stale": the safe
    default is trusting the cache exactly as every caller did before this
    field existed, so every pre-#2858 board fixture / pure-logic call site is
    unaffected.

    Deliberately has NO bearing on a POSITIVE ``landed`` reading — once
    ``landed`` is ``True`` it is always trustworthy (see its own docstring:
    nothing ever un-lands an issue). This is only ever consulted where a
    negative reading is about to be treated as definitive enough to spend a
    retry/exhausted attempt on — see ``_reconcile_running``'s one call site.
    """
    if now is None or facts.issue_synced_at is None:
        return False
    return (now - facts.issue_synced_at) >= ISSUE_CACHE_STALE_CEILING_S


@dataclass(frozen=True)
class BoardView:
    """The whole board reduced to per-issue facts plus live drive sessions."""

    issues: Mapping[str, IssueFacts] = field(default_factory=dict)
    live_sessions: frozenset[str] = frozenset()

    def facts(self, key: str) -> IssueFacts:
        return self.issues.get(key, IssueFacts())


def build_board_view(
    payload: Mapping[str, Any],
    live_sessions: Iterable[Mapping[str, Any] | str] = (),
    leg_counts: Mapping[str, Mapping[str, int]] | None = None,
) -> BoardView:
    """Reduce a ``/board`` payload + ``drive-sessions --json`` to a :class:`BoardView`.

    Pure: *payload* is whatever ``coord.drive_state.BoardFetcher.fetch()``
    returned and *live_sessions* is whatever ``coord.drive.list_drive_sessions()``
    returned (dicts with ``repo``/``issue``), or a plain iterable of
    ``"repo#N"`` keys for tests.

    *leg_counts* (#3060/#2972) is whatever ``coord.state.leg_counts()``
    returned — the ALL-TIME, ``assignments`` + ``assignments_archive``-
    spanning ``"repo#N" -> {assignment_type: count}`` map :func:`compute_leg_counts`
    builds. Deliberately a SEPARATE parameter rather than folded out of
    *payload*'s own ``assignments`` list: that list is whatever ``/board``'s
    live query currently returns, which for a long-lived entry can already
    have lost its early legs to ``coord housekeeping``'s archive move — see
    ``coord.state.leg_counts``'s own docstring. ``None`` (the default, and
    every pre-#2972 caller) leaves every :attr:`IssueFacts.work_leg_count` at
    its ``0`` default, which reads as "budget untouched" — the exact
    pre-#2972 behaviour for a caller that never learned about this field.

    #3998: *leg_counts* may also carry each key's count under
    :data:`INFRA_FAILED_LAUNCH_KEY` — a WORK_LIKE leg that never started a
    worker session. That count is folded into
    :attr:`IssueFacts.infra_failed_leg_count` instead of
    ``work_leg_count``: it is never a member of ``WORK_LIKE``, so it was
    already excluded from the sum above before this field existed.
    """
    facts: dict[str, dict[str, Any]] = {}

    def slot(key: str) -> dict[str, Any]:
        return facts.setdefault(
            key,
            {"known": True, "issue_state": "", "merged": False, "active_work": False},
        )

    # #3863 (review): `/board`'s `assignments` list has no defined row
    # order (`SELECT * FROM assignments`, no `ORDER BY` — `coord.state`),
    # and a landed issue can have MANY work-like rows for the same key: the
    # one `merged` row `coord.reconcile`'s sweep flipped, plus every OTHER
    # leg for that issue, which stays `status='done'` forever (multiple
    # work legs per issue is normal — see `work_leg_count`'s docstring).
    # Without a precedence rule, whichever row this loop happens to visit
    # LAST decides `merge_resolution`, so a stale/abandoned `done` leg can
    # silently overwrite the authoritative `merged` row's reading in either
    # direction. This set makes the `merged` row's reading WIN outright: once
    # a key's `merge_resolution` has been set from its `merged` row, no
    # `done` row for that same key is allowed to touch it again, regardless
    # of visitation order.
    resolution_from_merged: set[str] = set()

    for row in payload.get("assignments") or []:
        if (row.get("type") or "") not in WORK_LIKE:
            continue
        repo = row.get("repo_name") or ""
        number = row.get("issue_number")
        if not repo or number is None:
            continue
        key = entry_key(repo, int(number))
        entry = slot(key)
        status = row.get("status") or ""
        if status == "merged":
            entry["merged"] = True
            # #3502: the worker's own `ISSUE_RESOLUTION:` claim, read off
            # the SAME `completion_summary` column every other
            # `GET /board` field on this dataclass reads — no extra `gh`
            # call or review-findings fetch here (that fuller, reviewer-
            # aware derivation is `coord.merge_queue._issue_resolution_for_
            # entry`, used at the actual merge decision; this is a
            # best-effort display-only echo of it).
            #
            # Scoped to `CLOSES_ISSUE_TYPES` (today, exactly `{"work"}`),
            # NOT the broader `WORK_LIKE` this loop otherwise reads rows
            # for. A `mock-author`/`test-author`/`epic-decompose` row's
            # `issue_number` was never going to be closed on merge in the
            # first place (#1077) — plausible as it is for one of those
            # dispatch types' final message to ALSO carry an
            # `ISSUE_RESOLUTION:` marker (the instruction text doesn't
            # exclude them), echoing it here would read as `merged-partial`
            # for a row `merge_queue.py`'s actual close/comment decision
            # never treats as partial, a meaningless, confusing state.
            if (row.get("type") or "") in CLOSES_ISSUE_TYPES:
                entry["merge_resolution"] = parse_issue_resolution(
                    row.get("completion_summary")
                ).value
                resolution_from_merged.add(key)
        if status == "done":
            # #3239: at least one dispatch for this issue definitely reached
            # `coord assign` and ran the work to completion — see
            # `IssueFacts.work_done`'s docstring.
            entry["work_done"] = True
            # #3863: the SAME `completion_summary` read as above, but taken
            # a tick EARLY — while this row still reads `done`, not yet
            # `merged`. `completion_summary` is captured the moment a work
            # assignment leaves `running` (`notify.py`'s `_capture_
            # completion_summary`), which is well before the SEPARATE,
            # later flip from `done` to `merged` (`coord.reconcile.py`'s own
            # sweep calling `state.mark_assignment_merged`) — two
            # independent async writers racing each other, with no ordering
            # guarantee between them. Gating the read above solely on
            # `status == "merged"` left a window where a caller with
            # independent LIVE evidence the merge already landed (the
            # drive's own `own_reason`, or a live re-check —
            # `_merge_landed_state`'s `confirmed_merged` override) had
            # nothing but the DEFAULT "resolved" value to read here, because
            # THIS row's own snapshot hadn't caught up to `merged` yet.
            # `if summary:` guards against ever overwriting a real reading
            # with the default from THIS same row. It does NOT guard across
            # rows — the payload's `assignments` list has no defined order
            # (see `resolution_from_merged`'s own comment above), so this
            # `done` row could be visited before OR after this key's
            # authoritative `merged` row. `key not in resolution_from_merged`
            # is the cross-row guard: once ANY row for this key has supplied
            # a `merged`-sourced reading, no `done` row — whether it is the
            # SAME leg still lagging the board's `merged` flip, or an
            # entirely different, possibly stale/abandoned leg for the same
            # issue — may overwrite it, in either direction.
            if key not in resolution_from_merged and (
                row.get("type") or ""
            ) in CLOSES_ISSUE_TYPES:
                summary = row.get("completion_summary")
                if summary:
                    entry["merge_resolution"] = parse_issue_resolution(summary).value
        if status == "refused_premise" and (row.get("type") or "") in CLOSES_ISSUE_TYPES:
            # #3931: the SAME `completion_summary` column every other field
            # on this loop reads, checked for the "already implemented"
            # shape specifically — see `IssueFacts.already_done`'s
            # docstring. `or` rather than overwrite: once any row for this
            # key has set it True, a later row with no (or a plain, non-
            # already-done) refusal must never flip it back to False —
            # `entry.setdefault`'s own `False` default already covers "no
            # row said already_done yet", so only the positive case needs
            # writing here.
            #
            # Scoped to `CLOSES_ISSUE_TYPES`, mirroring the `merge_resolution`
            # read immediately above (#3502's precedent in this same loop):
            # a `mock-author`/`test-author`/`epic-decompose` row's merge does
            # not close the issue, so its own "already implemented" finding
            # must not flip the issue-level `already_done` flag or release
            # every `--after` dependent on its say alone.
            summary = row.get("completion_summary")
            if summary and classify_zero_commit_outcome(summary) == "already_done":
                entry["already_done"] = True
        if status not in TERMINAL_STATUSES:
            entry["active_work"] = True
        # #2273: high-water mark of `dispatched_at`, regardless of `status` —
        # see `IssueFacts.last_dispatched_at`'s docstring for why this is
        # deliberately not scoped to non-terminal rows the way `active_work`
        # is.
        dispatched_at = row.get("dispatched_at")
        if dispatched_at is not None:
            try:
                dispatched_at = float(dispatched_at)
            except (TypeError, ValueError):
                dispatched_at = None
        if dispatched_at is not None:
            prior = entry.get("last_dispatched_at")
            if prior is None or dispatched_at > prior:
                entry["last_dispatched_at"] = dispatched_at

    for row in payload.get("issues") or []:
        repo = row.get("repo_name") or ""
        number = row.get("number")
        if not repo or number is None:
            continue
        entry = slot(entry_key(repo, int(number)))
        entry["issue_state"] = str(row.get("state") or "").lower()
        # #2858: carried alongside `issue_state` so a stale cache read can be
        # told apart from a fresh one — see `_issue_cache_stale`. `BoardIssue.
        # synced_at` is already on the wire (coord/board_schema.py); this is
        # the first consumer that reads it off a `/board` `issues` row.
        synced_at = row.get("synced_at")
        if isinstance(synced_at, (int, float)):
            entry["issue_synced_at"] = float(synced_at)
        # #3384: GitHub's own witness that this issue was explicitly
        # reopened — see `IssueFacts.reopened`'s docstring for why `merged`
        # alone cannot be trusted once this is set.
        entry["reopened"] = str(row.get("state_reason") or "").lower() == "reopened"

    # #1891: `merge_ci_pending` — mirrors `drive_state._merge_entry`'s OWN
    # reason resolution exactly (live `merge_plan` reason, falling back to
    # the raw `merge_queue` row's persisted `error` when the plan's
    # re-evaluation comes back empty) rather than importing that per-issue
    # function and calling it once per queue entry: this is a single O(N)
    # pass over the SAME two board sections `_merge_entry` scans, building a
    # dict up front the way every other fact in this function already does.
    # See `coord.merge_queue.CI_PENDING_PREFIX`'s docstring for why the raw
    # row is a required second read, not a belt-and-braces extra one.
    plan_rows: dict[str, Mapping[str, Any]] = {}
    for row in payload.get("merge_plan") or []:
        repo = row.get("repo_name") or ""
        number = row.get("issue_number")
        if not repo or number is None:
            continue
        key = entry_key(repo, int(number))
        plan_rows[key] = row
        # #2230: the plan's own STATUS, stashed for EVERY entry with a
        # merge-plan row — not just a CI-pending one, unlike the
        # `merge_ci_pending` loop below. This is what lets `_reconcile_blocked`
        # tell "cleared" from "still shut" for a `blocked` entry on the cheap
        # lane (a live `/board` fetch): a plan reading `PLAN_READY` is
        # positive evidence the gate cleared for ANY reason (review, smoke,
        # CI, staleness), where `merge_ci_pending` can only ever confirm
        # "still shut on CI specifically".
        got = slot(key)
        got["merge_gate_status"] = str(row.get("status") or "")
        got["merge_gate_reason"] = str(row.get("reason") or "")

    for row in payload.get("merge_queue") or []:
        repo = row.get("repo_name") or ""
        number = row.get("issue_number")
        if not repo or number is None:
            continue
        key = entry_key(repo, int(number))
        plan_row = plan_rows.get(key)
        plan_reason = str((plan_row or {}).get("reason") or "")
        raw_reason = str(row.get("error") or "")
        reason = plan_reason or raw_reason
        # #2158: provenance of `reason`, tracked AT the point it is decided
        # rather than re-derived afterward as `bool(plan_reason)`. The two
        # are NOT equivalent once the #1892 override just below can replace
        # a non-empty `plan_reason` with the raw reading — `reason_is_live`
        # must follow `reason` itself, not the variable that lost the fight.
        reason_is_live = bool(plan_reason)
        # #1892: same recovery `drive_state._merge_entry` applies — the
        # plan's own reason is `_entry_gate_status`'s fresh re-derivation at
        # board-build time, which never computes the CI_INFRA_PREFIX
        # classification (it needs an extra `gh api .../jobs` call the
        # board *read* path must never make — see `coord.gate_snapshot`'s
        # Invariant 1). Only a LIVE `coord merge` attempt computes it and
        # persists it onto the raw row. Prefer the raw reading whenever it
        # carries the classification and the plan's fresher one doesn't —
        # otherwise a verdictless failure would never park here at all.
        #
        # This can fire even when `plan_reason` is non-empty (e.g. a live,
        # non-infra "CI failed: ..." reading that isn't itself the infra
        # classification) — the raw CI-infra string still wins. When it
        # does, `reason` ends up being the frozen raw string, not the live
        # plan one, so `reason_is_live` must flip to `False` too: otherwise
        # `merge_ci_pending_live` would be reporting on a `plan_reason` that
        # isn't what `reason` actually is, and `_park_reading_expired`
        # (which trusts `merge_ci_pending_live` to mean "self-refreshing, no
        # ceiling needed") would never age this park out.
        if is_ci_infra_reason(raw_reason) and not is_ci_infra_reason(plan_reason):
            reason = raw_reason
            reason_is_live = False
        # #2252: same recovery, for the sibling CI_FLAKY_PREFIX
        # classification — a `checks_failed` streak currently mid its one
        # #2252 re-run to rule out a flake. `_entry_gate_status` re-derives
        # this identically to a plain "checks failed: ..." block (it has no
        # notion of the raw row's `ci_flaky_reruns`/`ci_flaky_pending`
        # state), so the raw reading must win here too or this entry would
        # never park — it would instead sit `checks_failed` and burn a
        # drive-queue launch attempt for the exact transient #2252 exists
        # to catch. `elif`: the two classifications are mutually exclusive
        # per entry (see the identical `elif` in `drive_state._merge_entry`).
        elif is_ci_flaky_reason(raw_reason) and not is_ci_flaky_reason(plan_reason):
            reason = raw_reason
            reason_is_live = False
        # #2347: NO raw-row recovery needed here, unlike #1892/#2252 above —
        # `coord.merge_queue._ci_unreadable_reason` needs no extra `CiStore`
        # call (see that function's docstring), so `_entry_gate_status`
        # computes the CI_UNREADABLE_PREFIX classification directly at
        # board-build time. `plan_reason` already carries it whenever it
        # applies; the live plan reading and a live `coord merge` attempt's
        # raw reading can never disagree about this one.
        #
        # #3254: `checks_absent` (`is_ci_absent_reason`), checked here,
        # BEFORE the generic `is_ci_terminal_reason` fall-through just below.
        # `_entry_gate_status` computes this directly too (no extra `gh api
        # .../jobs` call needed — see that function's own #1904 comment), so
        # `plan_reason` already carries it whenever it applies; no raw-row
        # recovery needed, same as the #2347 unreadable case above.
        # `is_ci_terminal_reason` correctly classifies this as terminal (it
        # is none of the four self-refreshing siblings), which is exactly
        # why it must be caught HERE rather than being allowed to fall into
        # `merge_ci_pending` below: that fact's whole contract is "more real
        # time resolves this on its own", and nothing about waiting can ever
        # make a `pull_request` webhook that never fired create a check
        # suite retroactively. Recorded as its own fact instead, so
        # `_reconcile_running` can give it the opposite treatment (fail
        # fast, block, never park) — see `IssueFacts.merge_ci_absent`.
        if is_ci_absent_reason(reason):
            got = slot(key)
            got["merge_ci_absent"] = True
            got["merge_ci_absent_reason"] = reason
            continue
        if is_ci_terminal_reason(reason):
            continue
        # #2158: the same plan row that came back with NO reason of its own
        # also carries `ci_summary` — `summarize_counts` over the very checks
        # `_entry_gate_status` just consulted, on the same board build. When
        # that rollup positively shows every check finished and none failed,
        # it is direct evidence AGAINST the raw row's frozen "CI running:" /
        # "CI infra:" / "CI re-checking:" string, which no read path ever
        # rewrites. Believing the write-path string over it is what wedged
        # claude-coordinator#2138 parked for 7h25m on CI that had gone green
        # 41s before the park was written.
        #
        # The override is deliberately POSITIVE-evidence-only, and only where
        # the plan itself is silent:
        #
        # * a non-empty `plan_reason` means the live gate still objects — it
        #   wins outright, untouched (this branch never runs);
        # * absence of a rollup (no `merge_plan` section at all — the
        #   daemon-host tick, see `_local_merge_queue_rows`; no `ci_store`;
        #   no PR; a gate snapshot that has not yet fetched this PR) is NOT
        #   evidence of anything, so the #1891 fallback stands unchanged and
        #   the entry still parks. That fail-closed half is what
        #   `PARK_STALE_SECONDS` ages out instead — see `plan_tick`.
        #
        # `failed == 0` is required as well as `running == 0`: a still-failing
        # check means the CI_INFRA_PREFIX classification the raw row carries
        # may well still be the true reading of that failure (the plan can
        # never re-derive it — #1892), so a rollup showing red is not evidence
        # the infra park has cleared.
        if not plan_reason and ci_rollup_all_clear((plan_row or {}).get("ci_summary")):
            continue
        got = slot(key)
        got["merge_ci_pending"] = True
        got["merge_ci_pending_reason"] = reason
        got["merge_ci_pending_live"] = reason_is_live

    sessions: set[str] = set()
    for item in live_sessions:
        if isinstance(item, str):
            sessions.add(item)
            continue
        repo = item.get("repo") or ""
        number = item.get("issue")
        if repo and number is not None:
            sessions.add(entry_key(repo, int(number)))

    # #2972: fold *leg_counts* into `work_leg_count` — WORK_LIKE types only
    # (a "work" leg is the unconditional initial dispatch or a fix round;
    # "review"/"smoke"/every other dispatched type is not one, the same
    # scoping `active_work`/`merged` above already apply). A key present
    # ONLY in `leg_counts` (every assignment for the issue has aged into
    # `assignments_archive` and dropped off the live board's own `issues`/
    # `merge_plan` sections) still gets a slot — an entry whose whole history
    # is archived is the LONGEST-lived case this ceiling exists to catch,
    # not one it can afford to lose sight of.
    for key, by_type in (leg_counts or {}).items():
        got = slot(key)
        got["work_leg_count"] = sum(
            count for kind, count in by_type.items() if kind in WORK_LIKE
        )
        # #3998: the sibling diagnostic count, folded separately from
        # `work_leg_count` above — `INFRA_FAILED_LAUNCH_KEY` is never a
        # member of `WORK_LIKE`, so the sum above already excludes it; this
        # just surfaces the number it excluded rather than discarding it.
        got["infra_failed_leg_count"] = int(by_type.get(INFRA_FAILED_LAUNCH_KEY, 0))

    return BoardView(
        issues={key: IssueFacts(**value) for key, value in facts.items()},
        live_sessions=frozenset(sessions),
    )


# ── the plan ─────────────────────────────────────────────────────────────────
#
# Every item carries an explicit `updates` mapping of DQ-1-whitelisted columns
# (see `_DRIVE_QUEUE_UPDATABLE` in coord/state.py).  The shell's apply loop is
# therefore a single uniform `update_drive_queue_entry(repo, issue, **updates)`
# per item — it never re-derives a decision, and a plan with no updates is
# provably a no-op, which is what makes `--dry-run` trustworthy.


@dataclass(frozen=True)
class Reconcile:
    """The resolved outcome for one ``running`` entry.

    ``outcome`` is one of:

    * ``alive``     — a live ``coord-drive-*`` tmux session.  Occupies.
    * ``starting``  — launched inside :data:`DRIVE_STARTUP_GRACE_SECONDS` and
      not yet visible anywhere else (#1794).  Occupies; never a death.
    * ``held``      — session gone but work still ACTIVE on the board (the
      #1660 observer-deadline case).  Occupies; never a death.
    * ``unknown``   — this entry's ``launch_host`` names a DIFFERENT machine
      than the one running this tick (#1870).  Liveness is always a LOCAL
      tmux read, so a foreign host's session is invisible here — that is not
      evidence of anything.  Occupies; never a death, never a retry.
    * ``done``      — merged, or the issue closed.
    * ``refused``   — #1844: the drive's own exit was a PERMANENT pre-dispatch
      guard refusal (``coord.drive.EXIT_DISPATCH_REFUSED``).  Goes straight to
      ``blocked``; costs NO attempt — pairs with a :class:`Blocked`.
    * ``dead_end``  — #2019: the drive's own exit was ``coord.drive.
      EXIT_DEAD_END`` — its dead-end predicate found the row terminal and
      unactionable (nothing active, every stage terminal, no gate transition
      available).  Same disposition as ``refused`` (straight to ``blocked``,
      NO attempt spent, pairs with a :class:`Blocked`); a distinct outcome
      only so the journal line names the right cause.
    * ``parked``    — #1891: no session, no active work, nothing landed — same
      evidence as ``retry`` — but the board's OWN current read of this
      entry's merge gate names nothing stronger than "CI checks have not
      reported yet" (``IssueFacts.merge_ci_pending``, sourced independently
      of whatever killed the drive). Goes straight to :data:`STATE_PARKED`;
      costs NO attempt — a missing verdict is not a failed one, and no
      number of relaunches changes it, only more real time. Re-checked
      every tick by the pre-pass in :func:`plan_tick`, which flips it back
      to ``waiting`` — no human, no escalation — the moment the board shows
      the gate has cleared.
    * ``ci_absent`` — #3254: no session, no active work, nothing landed —
      same evidence as ``retry``/``parked`` — but the board's OWN current
      read of this entry's merge gate names #1904's `checks_absent`
      (``IssueFacts.merge_ci_absent``). Unlike ``parked``, this is NOT
      self-refreshing (no amount of waiting re-fires the ``pull_request``
      webhook that creates a check suite), so it goes straight to
      ``blocked`` instead — costs NO attempt, pairs with a :class:`Blocked`
      — but, unlike ``refused``/``dead_end``, is not marked PERMANENT:
      ``_reconcile_blocked``'s ordinary live-gate recheck still resumes it
      automatically once a new commit clears the gate.
    * ``reparked``  — #2347: an ALREADY-``parked`` entry, still CONFIRMED
      blocked by this tick's own fresh re-check — but that fresh check found
      the real cause has become "GitHub could not be reached", distinct from
      whatever reason the entry originally parked on. State does not change
      (stays :data:`STATE_PARKED`), no attempt spent — only ``last_reason``
      is rewritten, so an operator reading ``coord drive-queue list``/
      ``status`` sees the true cause instead of a frozen, misleading one.
    * ``retry``     — genuinely dead: no session, no active work, and past the
      startup grace window.  Costs one attempt.
    * ``exhausted`` — as ``retry``, but out of attempts; pairs with a
      :class:`Blocked`.
    * ``merge_only`` — #2350: a ``parked``/``blocked`` entry whose live gate
      re-check reads clear AND whose board-recorded Test/Review verdicts
      already show Merge is the only remaining gate (*merge_only_ready*).
      Writes NO state here — unlike ``resumed``, this does not fall through
      to step 4's launch walk at all. The key is instead carried on
      :attr:`TickPlan.merge_only` for the shell to attempt a direct
      ``coord merge --only`` from THIS tick, no relaunch, no capacity slot
      spent. The shell decides the entry's real next state from the live
      outcome of that attempt (straight to ``done`` on success; falls back
      to exactly today's ``resumed``-shaped ``STATE_WAITING`` on failure —
      see :func:`coord.commands.drive_queue._run_merge_only_candidates`),
      which is why this Reconcile's own ``updates`` stays empty: neither
      outcome is knowable at the moment :func:`plan_tick` returns.
    * ``resume_staggered`` — #3536: either `_reconcile_blocked`'s gate-clear
      check or `_reconcile_blocked_after`'s `after=` prereq-chain resume
      read CONFIRMED CLEAR (same evidence ``resumed``/``merge_only`` act
      on), but this tick's *max_resumes_per_tick_per_repo* cap for this
      entry's repo was already spent by an earlier entry THIS SAME tick —
      a mass latch clear, or a single landed prereq clearing many rows
      chained `--after` it, releasing a dozen rows at once, the exact
      synchronized-poll shape that trips GitHub's secondary rate limiter.
      Writes NO state: the entry stays `blocked` and gets first refusal at
      the same check next tick, so a repo's worth of newly-clear rows
      releases gradually over several ticks instead of one.
    """

    key: str
    outcome: str  # alive | starting | held | unknown | done | refused | dead_end | parked | ci_absent | reparked | retry | exhausted | merge_only | resumed | oscillating | gate_unreadable | unreachable_reset
    reason: str
    occupies: bool = False
    updates: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Blocked:
    """An entry to mark ``blocked`` and escalate."""

    key: str
    reason: str
    updates: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Deferral:
    """An entry whose pre-reqs aren't satisfied YET.  Position unchanged.

    ``counted=False`` marks a REPORT-ONLY deferral: an entry the walk reached
    only after a launch had already been chosen, so it never actually
    competed for a free slot.  Its ``updates`` are empty, so it mutates
    nothing — it exists purely so ``--dry-run`` can answer "and why isn't the
    rest of the queue going?" in the same breath.  Counting it would ruin the
    signal ``deferrals`` carries: *how many times this entry was passed over
    while a slot was actually available*.

    ``repo_limited=True`` marks the #1972 deferral — the entry was otherwise
    fully eligible and lost its turn only because its REPO was already at
    ``max_parallel_per_repo``.  It is flagged rather than string-matched
    because the tick has to tell that case apart from a genuine stall: a queue
    whose remaining entries are all waiting on their own repo's in-flight work
    is the queue working exactly as designed, so it raises no queue-level
    alert — the same posture the global at-capacity return takes.

    ``cordoned=True`` is #2101's twin of that flag: the entry is pinned to a
    machine that is draining for a release right now.  Same posture and same
    reason — a drain is the fleet working, lasts minutes, and ends by itself,
    so escalating it every tick is how an alert channel gets muted.  A
    separate flag rather than reusing ``repo_limited`` because the two produce
    different prose and different remedies, and a render that blames the
    repo limit for a cordon is a render that sends the operator to the wrong
    knob.

    ``backing_off=True`` is #2273's twin: the entry died at least once and is
    inside the post-death spacing :func:`_retry_backoff_reason` enforces
    before its next attempt.  Same posture again — nothing is wrong with the
    entry, no human can do anything about it faster than the clock can, and
    it ends by itself the moment the backoff elapses.  quadraui#508 spent its
    entire two-attempt budget six minutes apart, well inside a single tick
    cadence, because nothing paced the SECOND attempt; alerting on every tick
    of the pacing that now exists would just be a slower version of the same
    noise the repo-limit/cordon flags above already learned to suppress.

    ``no_eligible_host=True`` is #3600's sibling of ``cordoned``: the entry
    is UNPINNED and every machine that could auto-pick its repo is paused or
    cordoned right now (see :func:`_no_eligible_host_reason`).  Before #3600
    this case had no deferral at all — the tick launched anyway, `coord
    drive --tmux` resolved zero candidates, and the drive loop died inside
    its startup grace window having burned an attempt for a condition
    retrying could never fix (quadraui#1102/#1103, both went `blocked` on
    attempts=2 during a fleet-wide release cordon). A separate flag rather
    than reusing ``cordoned`` because that flag's own prose says "pinned to a
    machine" — true only for `_cordon_reason`'s case — and a render that
    tells an operator to look at a `--machine` pin that doesn't exist sends
    them to the wrong knob, same reasoning as ``repo_limited`` vs
    ``cordoned`` above.
    """

    key: str
    reason: str
    updates: Mapping[str, Any] = field(default_factory=dict)
    counted: bool = True
    repo_limited: bool = False
    cordoned: bool = False
    backing_off: bool = False
    no_eligible_host: bool = False

    @property
    def benign(self) -> bool:
        """Is this a "the fleet is working" deferral rather than a stall?

        The single predicate both the queue-level alert and `render_plan`
        consult, so a future third benign cause cannot be added to one and
        forgotten in the other.
        """
        return (
            self.repo_limited
            or self.cordoned
            or self.backing_off
            or self.no_eligible_host
        )


@dataclass(frozen=True)
class ProbeResult:
    """The outcome of ONE ``resume_when`` run, handed back in by the shell.

    Exit 0 (``ok=True``) releases the gate; anything else — non-zero, a
    timeout, or a command that could not be spawned at all — keeps it held.
    Fail-CLOSED is the only safe default here: a gate that releases because
    its probe blew up is a gate that did not exist.
    """

    key: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class Hold:
    """One entry's deploy gate, as resolved by this tick (#1757).

    ``outcome``:

    * ``fired``    — the entry reached ``done`` on THIS tick and the gate has
      just closed the queue.  ``updates`` arms the run state.
    * ``held``     — the gate was already ``fired`` and is still closed
      (either no probe is declared, or the probe ran and failed).
    * ``released`` — the probe exited 0; the walk continues in this same tick.

    ``blocking`` is the single thing that says the gate is currently closed
    at all, so a future outcome can be added without every caller
    re-deriving the rule. ``scope`` (#2186) says how FAR a closed gate
    reaches: ``HOLD_SCOPE_ENTRY`` (the default) holds only entries whose own
    ``after=`` names this gate's key; ``HOLD_SCOPE_FLEET`` holds the entire
    tick, the pre-#2186 behaviour, kept for an explicitly-declared
    whole-fleet stop. ``stops_fleet`` is what :func:`plan_tick` actually acts
    on for the early-return branch — ``blocking`` alone is deliberately not
    enough, or an entry-scoped gate would still halt the whole queue.
    """

    key: str
    outcome: str
    reason: str
    resume_when: str = ""
    probes: int = 0
    probe_detail: str = ""
    updates: Mapping[str, Any] = field(default_factory=dict)
    scope: str = HOLD_SCOPE_ENTRY

    @property
    def blocking(self) -> bool:
        return self.outcome in ("fired", "held")

    @property
    def stops_fleet(self) -> bool:
        """Whether THIS hold, if closed, must stop the entire tick (#2186)."""
        return self.blocking and self.scope == HOLD_SCOPE_FLEET


@dataclass(frozen=True)
class QueueAlert:
    """The one queue-level record a tick may raise (see QUEUE_ALERT_REPO).

    ``command`` is the proposed fix written into the escalation record. It is
    carried here rather than derived in the shell so the alert's prose and its
    one-key remedy are decided together — a "HELD" alert whose command says
    ``coord drive-queue list`` teaches the operator to ignore the field. Left
    at its ``QUEUE_ALERT_NO_REMEDY_COMMAND`` default, it also doubles as the
    signal the notifier uses to tell a routine, self-healing alert (nothing
    names a real fix) apart from one that does.
    """

    reason: str
    details: tuple[str, ...] = ()
    command: str = QUEUE_ALERT_NO_REMEDY_COMMAND


@dataclass(frozen=True)
class RollPending:
    """#2587: a fleet roll is queued for the next INTER-DRIVE GAP, not a drain.

    Set by `coord release propagate` / `coord release nightly-window` when the
    daemon host is behind and busy, instead of stopping
    `coord-drive-queue.timer` and polling a bounded drain for up to an hour
    (2026-08-22: that drain ran 60 minutes, drained nothing, rolled nothing —
    #2569's exact shape, and #2569 is *why* a timer must never be stopped to
    reach quiescence again). While this marker is live, `plan_tick` refuses to
    launch — see its ``roll_pending_reason`` parameter — but reconciliation
    (steps 1/1b) runs completely unaffected, exactly the posture
    `--reconcile-only` already gives a #2101 release cordon. The tick launches
    at most one drive per run, so the moment reconciliation leaves the queue
    with nothing occupying a slot (:attr:`TickPlan.occupied` ``== 0``) IS an
    inter-drive gap — which happens several times an hour on a busy queue, not
    never. The shell (`coord.commands.drive_queue`) is what notices that and
    fires the actual roll (``systemctl --user start --no-block
    coord-release-window.service``) — this dataclass only carries the
    decision-relevant facts, no I/O.

    Persisted as JSON by the shell (`coord.commands.drive_queue.
    write_roll_pending`) — never read or written from this module, which
    stays pure; see the module docstring.

    #2587 review: the tick that FIRES the roll (``systemctl --user start
    --no-block coord-release-window.service``) never clears this marker
    itself — a ``--no-block`` accept is proof the start request was queued,
    not that anything rolled. Only the spawned process
    (`coord.commands.release.release_nightly_window`, that unit's
    ``ExecStart=``) clears it, and only once it has actually confirmed the
    roll via `coord release propagate`. Clearing it from the tick's own
    process, in the same statement that fired the unit, raced the freshly
    spawned process out from under it on every real invocation: that process
    re-resolves its target from scratch (a PyPI lookup plus a fleet health
    gather) before it ever reads this marker, by which point the tick had
    already deleted it — so the spawned process always found nothing
    pending and just re-armed a fresh marker instead of ever propagating.
    """

    #: The version this roll is for — carried through to the alert/status
    #: prose and to the eventual `coord release propagate --target` call, so
    #: a marker set at 22:00 rolls the version resolved THEN even if a newer
    #: release lands on PyPI before the gap arrives.
    target_version: str
    #: `time.time()` when this marker was set — the TTL's epoch.
    set_at: float
    #: Free text naming who/why set it ("nightly-window" / "propagate"),
    #: threaded into the status line so an operator sees provenance, not just
    #: a bare version.
    reason: str = ""
    ttl_seconds: float = ROLL_PENDING_DEFAULT_TTL_SECONDS
    max_deferrals: int = ROLL_PENDING_DEFAULT_MAX_DEFERRALS
    #: Consecutive ticks that observed this marker still pending and the
    #: fleet still busy — bumped by the shell each tick it does NOT fire the
    #: roll. Never bumped by `plan_tick` itself (pure; no counting state).
    deferrals: int = 0
    #: #2870: the ``propagation.min_releases_behind``/``--min-behind``
    #: threshold this marker was ARMED at — `coord release nightly-window`/
    #: `coord.commands.release._ensure_roll_pending_marker` stamp the
    #: effective threshold THEIR OWN run resolved (override, else
    #: `coordinator.yml`, else 1) at the moment they write this marker.
    #: Before #2870, discharge (`_run_propagate`'s `coord release propagate`
    #: subprocess) always re-resolved its OWN threshold from scratch — the
    #: fleet default, never whatever `--min-behind` armed this marker at —
    #: so a marker armed below the fleet default (e.g. a
    #: `coord-release-window.service` ExecStart carrying `--min-behind 1`
    #: against a fleet configured `min_releases_behind: 5`) could never
    #: reach the threshold its own discharge path required and froze the
    #: queue forever. Carried through to `_run_propagate` as `--min-behind`
    #: so discharge is gated at the SAME threshold arm used. `None` for a
    #: marker written before this field existed (`from_dict`'s tolerant
    #: parse) or one whose arming run never evaluated the gate at all
    #: (`effective_min_behind <= 1`) — the discharge call then falls back to
    #: ITS OWN effective threshold, matching the pre-#2870 behaviour rather
    #: than guessing.
    min_releases_behind: int | None = None

    def expired(self, now: float) -> bool:
        """Has this marker outlived ITS OWN bound — TTL or deferral ceiling?

        Either bound alone can fail (a wedged clock defeats the TTL; a tick
        loop firing far faster than the production 3-minute cadence defeats
        the deferral count) — see the constants' own comment for why both are
        checked. `ttl_seconds <= 0` / `max_deferrals <= 0` disables that half
        of the check (unbounded), matching `--max-parallel-per-repo 0`'s
        "0 disables this ceiling" convention elsewhere in this module.
        """
        if self.ttl_seconds > 0 and (now - self.set_at) >= self.ttl_seconds:
            return True
        return self.max_deferrals > 0 and self.deferrals >= self.max_deferrals

    def describe(self) -> str:
        return f"roll pending: v{self.target_version}" + (
            f" ({self.reason})" if self.reason else ""
        )

    def to_dict(self) -> dict:
        return {
            "target_version": self.target_version,
            "set_at": self.set_at,
            "reason": self.reason,
            "ttl_seconds": self.ttl_seconds,
            "max_deferrals": self.max_deferrals,
            "deferrals": self.deferrals,
            "min_releases_behind": self.min_releases_behind,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RollPending":
        """Tolerant parse of :meth:`to_dict`'s shape — see `expired`'s note on
        why a malformed/missing bound reads as *unbounded* rather than
        raising: a marker this module cannot parse must still eventually
        clear via the shell's own fallback, never wedge the queue forever
        because a JSON file on disk got hand-edited.
        """
        target_version = str(data.get("target_version") or "").strip()
        if not target_version:
            raise ValueError("roll_pending record has no target_version")
        try:
            set_at = float(data["set_at"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("roll_pending record has no usable set_at") from None
        return cls(
            target_version=target_version,
            set_at=set_at,
            reason=str(data.get("reason") or ""),
            ttl_seconds=_as_float(data.get("ttl_seconds"), ROLL_PENDING_DEFAULT_TTL_SECONDS),
            max_deferrals=_as_int_default(
                data.get("max_deferrals"), ROLL_PENDING_DEFAULT_MAX_DEFERRALS
            ),
            deferrals=_as_int_default(data.get("deferrals"), 0),
            min_releases_behind=_as_optional_int(data.get("min_releases_behind")),
        )


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int_default(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_optional_int(value: Any) -> int | None:
    """Tolerant parse for a field that is legitimately absent (``None``),
    unlike :func:`_as_int_default`'s fields which always have a real
    fallback — see `RollPending.min_releases_behind`'s own docstring for why
    "not recorded" must stay `None` rather than silently becoming some
    default int a caller could mistake for a real threshold.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ── #4564: name the hold, not just its duration ─────────────────────────────
#
# #2587 gave a pending roll a self-bounding TTL/deferral ceiling
# (`RollPending.expired`) and #2607/#2889 made that ceiling actually
# reachable — but neither one ever told an operator the hold was even
# happening until it was already over. 2026: `v0.5.1011 nightly-window` held
# every launch for 3653s across 19 ticks with `coord drive-queue status`
# reporting nothing but the routine, un-alarming #2587 line, no alert fired,
# and the two rows actually responsible (one past its own #2972 fix-round
# ceiling, one with a failing merge attempt in the merge queue — see
# `coord.board_doctor.roll_pending_hold_extenders`) were never named. The
# valve eventually expired with the roll never having happened at all.
#
# `ROLL_PENDING_HOLD_ALERT_AFTER_SECONDS` is the line between "routine,
# self-clearing #2587 hold" and "this has gone on long enough that it is
# worth saying so loudly" — 15 minutes, five times `coord-drive-queue.
# timer`'s own 3-minute production cadence, so an ordinary inter-drive gap
# (which clears within one or two ticks on a busy queue) never trips it,
# but an hour-long silent hold like the one above trips it with most of its
# own TTL still to run.
ROLL_PENDING_HOLD_ALERT_AFTER_SECONDS = 900.0


def running_entry_keys(entries: Sequence["QueueEntry"]) -> tuple[str, ...]:
    """Every *entries* row currently in :data:`STATE_RUNNING`, by key —
    sorted, so two callers over the same input always render the same list.

    #4564: the "who is holding a slot open" answer for a caller with no live
    board to reconcile against — `coord drive-queue status` (which never
    fetches one at all) and the #2587 valve's own expiry escalation (which
    already has a board fetched for reconciliation, but naming a holder is a
    DISPLAY read, not a fresh capacity decision worth re-deriving). A
    `running` row that has in fact already finished, just not yet
    reconciled, is named here for a tick or two longer than a
    reconciliation-aware count (:func:`compute_running_occupancy`,
    :attr:`TickPlan.roll_pending_holders`) would hold it — acceptable for a
    display/escalation line, which is why this is a separate, simpler
    function rather than a reason to thread a board through either call
    site.
    """
    return tuple(sorted(e.key for e in entries if e.state == STATE_RUNNING))


def describe_roll_pending_hold(
    pending_reason: str,
    *,
    age_seconds: float,
    holders: Sequence[str],
    threshold_seconds: float = ROLL_PENDING_HOLD_ALERT_AFTER_SECONDS,
) -> str | None:
    """#4564: once a #2587 roll-pending hold has lasted past
    *threshold_seconds* (default :data:`ROLL_PENDING_HOLD_ALERT_AFTER_SECONDS`,
    15 minutes), name it outright — holder rows included — rather than let
    an operator read silence for up to the full #2587 TTL (an hour, by
    default) before anything says the launch is actually stuck on this.

    Returns ``None`` below the threshold: a hold that clears inside one busy
    inter-drive gap is #2587's whole point and must never read as an
    incident merely for crossing a tick or two — see `RollPending`'s own
    "must never read as broken" framing. This is the ONE function both
    `coord drive-queue status` (reading a freshly-parsed marker file) and
    `plan_tick` (already mid-construction of a `TickPlan`) call to decide
    that line, so the two surfaces can never quietly disagree about when a
    hold has gone on long enough to say so (#2085's "one question, one
    answer") — not even whether they're using the SAME threshold.

    *pending_reason* is `RollPending.describe()`'s already-rendered text
    ("roll pending: v0.5.230 (nightly-window)"), the same shape
    `TickPlan.roll_pending_reason` already carries — passed as text rather
    than the dataclass itself so neither caller has to fabricate the other's
    exact shape just to ask this one question.

    *holders* are the occupying row keys (`running_entry_keys`,
    `TickPlan.roll_pending_holders`) — named outright so "waiting on
    <row list>" answers the operator's very next question without a second
    command. An empty sequence renders as "(nothing currently occupying a
    slot)" rather than a blank, confusing list — the roll should be firing
    on the very next tick in that case, not still reading as held.
    """
    if age_seconds < threshold_seconds:
        return None
    holder_list = ", ".join(holders) if holders else "(nothing currently occupying a slot)"
    return (
        f"launch held: {pending_reason}, waiting on {holder_list}, "
        f"held for {format_coarse_duration(age_seconds)}"
    )


def describe_roll_pending_expiry(
    pending: "RollPending",
    *,
    now: float,
    holders: Sequence[str],
    version_skew: str = "",
) -> str:
    """#4564: the #2587 valve's own "gave up waiting" decision, with the
    holders it was waiting on named — never just a bare "expired" line.

    2026: the valve above expired exactly as designed (`RollPending.
    expired`) after `v0.5.1011 nightly-window` sat 3653s across 19 ticks, but
    the escalation it wrote named neither row that was actually holding the
    queue down, and the fleet stayed on mixed versions with nothing saying
    so. This is the one place that reason text is built, called by
    `coord.commands.drive_queue._escalate_roll_pending_expired` right before
    it writes the escalation — so `status`'s `alert:` line and the
    `drive_escalations` row it is built from (the "decision log" an operator
    reaches for after the fact) say the same thing a live `describe_
    roll_pending_hold` line would have said while the hold was still open,
    one question answered the same way twice (#2085).

    *holders* are the row keys still occupying a slot at the moment the
    valve gave up (`running_entry_keys`) — may be empty if reconciliation
    had already cleared them by the time this ran, in which case the text
    says so rather than naming nobody. *version_skew* is an already-rendered
    phrase (`coord.release_window.describe_stale_version_skew`) naming which
    version(s) the fleet was last observed on relative to this marker's own
    target — empty when that could not be determined, in which case it is
    simply omitted rather than rendered as a confusing blank clause.
    """
    age_seconds = max(0.0, now - pending.set_at)
    holder_list = ", ".join(holders) if holders else "(nothing currently occupying a slot)"
    skew_clause = f"; {version_skew}" if version_skew else ""
    return (
        f"roll-pending for v{pending.target_version} expired without reaching "
        f"a quiescent window ({format_coarse_duration(age_seconds)} elapsed / "
        f"{pending.deferrals} tick(s) deferred), waiting on {holder_list}{skew_clause} "
        "— resuming normal launching (#2587: a pending roll must never hold "
        "the queue down indefinitely)"
    )


# ── #2889: bound the RATE of fresh roll-pending markers ─────────────────────
#
# `RollPending.expired` bounds one marker's own lifetime, and #2607 made a
# RE-ARM of that SAME live marker preserve `set_at`/`deferrals` — so re-arming
# it for a moved target cannot dodge that bound. Neither one bounds what
# happens AFTER a marker actually reaches its bound and gets cleared (the
# tick's own expiry branch in `coord.commands.drive_queue`): the very next
# arm attempt (`coord.commands.release._ensure_roll_pending_marker` /
# `release nightly-window`'s own arm site) starts a BRAND NEW marker — a
# fresh `set_at`, `deferrals` back to 0 — with no memory of the last one.
# 2026-08-28: ten of those in ~15 hours, 49 ticks refused to launch, each
# individual marker perfectly well-behaved by its own TTL/deferral bound.
#
# `RollLedger` is the memory that survives a marker's own clear. Mirrors
# `RollPending`'s own split: this dataclass stays pure (no clock read, no
# I/O) — `coord.commands.drive_queue.read_roll_ledger`/`write_roll_ledger`/
# `reset_roll_ledger` own persistence, same as `roll_pending.json` one level
# up.
#: Past this much CUMULATIVE frozen time — summed across every marker
#: generation that expired unconfirmed since the ledger was last reset — stop
#: arming fresh markers outright and escalate loudly instead. 4x the single
#: marker TTL default: roughly "this has now failed to roll on its own four
#: separate times", clearly past "one unlucky busy night" and into "something
#: about this target cannot roll itself; an operator must look."
ROLL_LEDGER_CUMULATIVE_BOUND_SECONDS = 4 * ROLL_PENDING_DEFAULT_TTL_SECONDS
#: Minimum spacing between two FRESH markers (never between re-arms of an
#: already-live one — see `RollPending`'s own set_at-preservation, which
#: already covers that case). 15 minutes turns the observed "10 fresh arms
#: in 15h" pathology into at most one every 15 minutes even in the
#: worst case where every other guard (the cumulative bound, #2889 item 2's
#: queue-provably-busy refusal) somehow keeps missing.
ROLL_LEDGER_MIN_ARM_INTERVAL_SECONDS = 900.0


@dataclass(frozen=True)
class RollLedger:
    """#2889: cumulative bookkeeping for fresh `RollPending` markers, keyed
    to nothing but "the current roll campaign" — it persists across a
    marker's own clear (expiry) and is reset only on a CONFIRMED roll or
    explicit operator intervention (`coord drive-queue cancel-roll`). See
    the module comment just above for why this exists alongside
    `RollPending.expired`, not instead of it.
    """

    #: Sum of ``now - set_at`` for every marker generation that reached its
    #: OWN bound (TTL or deferral ceiling) without ever confirming a roll,
    #: accumulated since this ledger was last reset. A marker that WAS
    #: confirmed rolled never contributes here — see `reset_roll_ledger`.
    cumulative_frozen_seconds: float = 0.0
    #: How many DISTINCT fresh markers (never a re-arm of a still-live one)
    #: have expired unconfirmed since the ledger was last reset.
    marker_count: int = 0
    #: `time.time()` when the MOST RECENT marker generation reached its own
    #: bound and was cleared unconfirmed (`record_expiry`) — what
    #: `seconds_until_next_arm` measures against. Deliberately the CLEAR
    #: time, not the ARM time a first draft of this ledger used: a marker
    #: that lives out its own full TTL (3600s default) before expiring has,
    #: by the time it clears, already outlasted any reasonable rate-limit
    #: window measured from when it was ARMED — measuring from set_at would
    #: let the very re-arm this bound exists to catch (one right after
    #: natural TTL expiry) sail through every time. Never touched by an arm
    #: (successful or refused) — only an expiry moves this clock.
    last_expired_at: float = 0.0

    @property
    def escalated(self) -> bool:
        """Past the cumulative bound — refuse every further fresh arm until
        an operator clears this ledger (`coord drive-queue cancel-roll`)."""
        return self.cumulative_frozen_seconds >= ROLL_LEDGER_CUMULATIVE_BOUND_SECONDS

    def seconds_until_next_arm(self, now: float) -> float:
        """How much longer the rate limit holds, or ``0.0`` once it has
        cleared — never negative, so a caller can test ``<= 0`` with no
        separate "already elapsed" branch. ``last_expired_at <= 0`` (no
        marker has ever expired unconfirmed yet, or a ledger from before
        this field existed) reads as "no wait" — a ledger with no expiry
        history has nothing to be too close to."""
        if self.last_expired_at <= 0:
            return 0.0
        remaining = ROLL_LEDGER_MIN_ARM_INTERVAL_SECONDS - (now - self.last_expired_at)
        return max(0.0, remaining)

    def record_expiry(self, pending: "RollPending", *, now: float) -> "RollLedger":
        """New ledger folding in *pending*'s lived duration and bumping the
        rate-limit clock — called once, right before a marker that reached
        its own bound unconfirmed is cleared (never for one that rolled —
        that path resets instead, via `coord.commands.drive_queue.
        reset_roll_ledger`)."""
        return replace(
            self,
            cumulative_frozen_seconds=(
                self.cumulative_frozen_seconds + max(0.0, now - pending.set_at)
            ),
            marker_count=self.marker_count + 1,
            last_expired_at=now,
        )

    def to_dict(self) -> dict:
        return {
            "cumulative_frozen_seconds": self.cumulative_frozen_seconds,
            "marker_count": self.marker_count,
            "last_expired_at": self.last_expired_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RollLedger":
        """Tolerant parse, same posture as `RollPending.from_dict`: a ledger
        this cannot make sense of must read as "no history yet", never as a
        reason to wedge future arms forever over a hand-edited/corrupt file."""
        return cls(
            cumulative_frozen_seconds=_as_float(data.get("cumulative_frozen_seconds"), 0.0),
            marker_count=_as_int_default(data.get("marker_count"), 0),
            last_expired_at=_as_float(data.get("last_expired_at"), 0.0),
        )


@dataclass(frozen=True)
class TickPlan:
    """Everything one tick decided, and nothing it has done yet."""

    reconciles: tuple[Reconcile, ...] = ()
    launch: QueueEntry | None = None
    # #2350: entries the walk above marked ``merge_only`` — the shell attempts
    # `coord merge --only` for each directly, no relaunch, no capacity spent.
    # Unlike `launch` (one slot, one entry), every eligible entry gets one:
    # nothing here competes for capacity, so there is nothing to ration.
    merge_only: tuple[QueueEntry, ...] = ()
    blocked: tuple[Blocked, ...] = ()
    deferrals: tuple[Deferral, ...] = ()
    holds: tuple[Hold, ...] = ()
    alert: QueueAlert | None = None
    occupied: int = 0
    capacity: int = 0
    # #1972: the same occupancy, broken down by repo, plus the per-repo ceiling
    # it is measured against.  `repo_occupied` holds only repos that actually
    # occupy something (a repo with no live drive is simply absent, not 0), and
    # it is the PRE-launch reading — the same instant `occupied` is taken — so
    # the two never disagree.  `repo_capacity == 0` means no per-repo ceiling
    # was applied at all, which is what a `TickPlan` built by hand (or by a
    # pre-#1972 caller) gets, and what makes `render_plan` fall back to the
    # original single-line capacity render.
    repo_occupied: Mapping[str, int] = field(default_factory=dict)
    repo_capacity: int = 0
    # #3423: per-repo ceilings that DIFFER from `repo_capacity` above
    # (`repos[].max_parallel`).  Absent repo ⇒ `repo_capacity` applies, which
    # is why a fleet with no overrides leaves this empty and renders exactly
    # as it did before #3423.  Carried on the plan rather than recomputed by
    # `render_plan` so the line an operator reads names the SAME ceiling the
    # walk enforced (#2085), including when the two ceilings disagree about
    # why nothing launched.
    repo_capacities: Mapping[str, int] = field(default_factory=dict)
    # #2101: non-empty when THIS host is under a release cordon, in which case
    # nothing launched this tick and `launch` is guaranteed None.  Carried as
    # the cordon's own sentence ("cordoned: draining for v0.5.31") rather than
    # a bool, because a queue that stops with no stated reason is the failure
    # the cordon mechanism exists to stop repeating.
    cordon_reason: str = ""
    # #2314: non-empty when THIS host's own `coord` is an editable checkout
    # that has drifted off its default branch (see `editable_drift` on
    # `plan_tick` and `coord.cli._editable_checkout_drift`), in which case
    # nothing launched this tick and `launch` is guaranteed None — same
    # shape as `cordon_reason` and for the same reason: a queue that stops
    # must say why in a field the shell can render, not just a log line
    # nobody is watching an unattended tick for.
    drift_reason: str = ""
    # #2587: non-empty when a fleet roll is queued for the next inter-drive
    # gap (see `RollPending`), in which case nothing launched this tick and
    # `launch` is guaranteed None — same shape as `cordon_reason`/
    # `drift_reason` and for the same reason. Carries `RollPending.describe()`
    # ("roll pending: v0.5.230 (nightly-window)") rather than a bool so the
    # render names WHICH version, the same "say why or it reads as a mystery"
    # rule the other two follow. Reconciliation is unaffected by this field —
    # see `RollPending`'s own docstring for why that is the whole mechanism.
    roll_pending_reason: str = ""
    # #4564: the row keys (`QueueEntry.key`) this SAME tick's own
    # reconciliation found still occupying a slot while a roll is pending —
    # populated alongside `roll_pending_reason`, never on its own. Named
    # outright so an operator reading `status`/the alert this carries (once
    # `describe_roll_pending_hold` crosses its threshold) sees WHO the hold
    # is waiting on, not just a bare count — the 2026 incident this closes
    # held the queue for 3653s/19 ticks naming nobody.
    roll_pending_holders: tuple[str, ...] = ()
    # #3413: did this tick reach step 4 — the `waiting` walk — at all?
    #
    # This is the ONE quantity the incident was defined by. Step 4 is the
    # only step that re-stamps a `waiting` entry's `reason_at`/`last_reason`
    # (see `_update_drive_queue_entry_local`), and the incident's headline
    # evidence was exactly those ages: 1401s/3609s/3609s while a 3-minute
    # timer kept reporting `Result=success`. EVERY early return above step 4
    # — a fleet-scoped HELD gate (step 2), a local cordon (2b), editable
    # drift (2c), a pending roll (2d), and `free <= 0` (step 3, which is
    # also where `--reconcile-only`/`--max-parallel 0` lands, since both
    # force capacity to 0) — leaves this False, because none of them walk a
    # single row.
    #
    # Carried as a field rather than re-derived by the shell from
    # `reconcile_only` because the shell cannot see all five paths: it knows
    # about its own `--reconcile-only` and the roll marker, but a fleet gate
    # and an at-capacity queue are decided in here. Deriving it in one place
    # — the function that actually does or does not walk — is what keeps the
    # shell's staleness clock honest as new early returns are added.
    walked_queue: bool = False

    @property
    def free_slots(self) -> int:
        return max(0, self.capacity - self.occupied)

    @property
    def held(self) -> Hold | None:
        """The first currently-closed gate, if any (lowest position wins).

        Scope-agnostic (#2186) — this is "is SOME gate closed", not "is the
        queue stopped"; for the latter check ``.stops_fleet`` on the result,
        which is what :func:`render_plan` does before printing the whole-queue
        "no launch — HELD" line. An entry-scoped gate still shows up here even
        though it only holds its own dependents.
        """
        for item in self.holds:
            if item.blocking:
                return item
        return None

    def writes(self) -> list[tuple[str, Mapping[str, Any]]]:
        """``(key, updates)`` for every row this plan mutates, in apply order.

        The launch is NOT here: its row is written by the shell only after
        ``coord drive --tmux`` has confirmed a live session, so a launch that
        dies immediately is recorded as a failed attempt rather than as a
        running entry (#1606 makes that exit code trustworthy).

        Holds come straight after reconciles: the reconcile that moved an
        entry to ``done`` and the hold that fires off it touch the same row,
        and the gate's run state must land after the state that triggered it.
        """
        out: list[tuple[str, Mapping[str, Any]]] = []
        for item in (*self.reconciles, *self.holds, *self.blocked, *self.deferrals):
            if item.updates:
                out.append((item.key, dict(item.updates)))
        return out


# ── cycle detection ──────────────────────────────────────────────────────────


def find_cycle(edges: Mapping[str, Sequence[str]]) -> list[str] | None:
    """Return one cycle in *edges* (``key -> pre-req keys``), or ``None``.

    Same three-colour DFS as ``coord.milestone_order._check_cycles`` — the
    validation posture ``coord milestone write-order`` applies to ``## Work
    order``, applied to the same shape of graph.  Edges pointing outside
    *edges* (a pre-req that isn't itself queued) are ignored: they cannot
    close a loop.
    """
    white, gray, black = 0, 1, 2
    color = {key: white for key in edges}

    def visit(node: str, path: list[str]) -> list[str] | None:
        color[node] = gray
        path.append(node)
        for dep in edges.get(node, ()):  # noqa: SIM118 — Mapping, not dict
            if dep not in color:
                continue
            if color[dep] == gray:
                return path[path.index(dep):] + [dep]
            if color[dep] == white:
                found = visit(dep, path)
                if found is not None:
                    return found
        path.pop()
        color[node] = black
        return None

    for key in edges:
        if color[key] == white:
            found = visit(key, [])
            if found is not None:
                return found
    return None


def validate_enqueue(
    entries: Sequence[QueueEntry],
    repo: str,
    issue: int,
    after: Sequence[str],
) -> None:
    """Refuse an ``add`` that would be malformed, BEFORE anything is written.

    Checks, in the order an operator is most likely to hit them: a self-edge,
    then a cycle across the queue as it would look *after* this write (the
    entry being added replaces its own current edges, because ``enqueue``
    upserts).  Raises :class:`QueueError`; the caller writes nothing.

    A pre-req that isn't queued is NOT an error here — the point of `--after`
    is often "run this after that other thing merges", and that thing may
    never be queued at all.  Whether such an edge is satisfiable is a *tick*
    question (:func:`plan_tick`), answered against the board.
    """
    key = entry_key(repo, issue)
    normalised = [str(a) for a in after]
    if key in normalised:
        raise QueueError(f"{key} cannot depend on itself")

    edges: dict[str, list[str]] = {
        e.key: list(e.after) for e in entries if e.key != key
    }
    edges[key] = normalised
    cycle = find_cycle(edges)
    if cycle is not None:
        raise QueueError("dependency cycle: " + " -> ".join(cycle))


# ── pre-req resolution ───────────────────────────────────────────────────────


def _gate_defer_reason(dep: str, hold: Hold) -> str:
    """The per-tick reason a dependent defers on an entry-scoped gate (#2186).

    Mirrors ``_hold_alert``'s probe detail (attempt count, last failure) so
    an operator reading ``coord drive-queue list`` gets the SAME picture for
    an entry-scoped hold that the old fleet-wide alert gave for everything —
    just attributed to the one entry actually waiting on it. Built fresh
    every call, from THIS tick's ``Hold``, which is what keeps it live rather
    than a frozen snapshot (see the #2186 incident's stale ``last:`` text).
    """
    reason = f"waiting on {dep}'s deploy gate — {hold.reason}"
    if hold.resume_when:
        if hold.probes:
            reason += f" (resume-when attempt {hold.probes} failed"
            if hold.probe_detail:
                reason += f": {hold.probe_detail}"
            reason += ")"
        else:
            reason += " (resume-when not probed yet)"
    else:
        reason += " (no --resume-when probe: release manually)"
    return f"{reason} (#2186)"


@dataclass(frozen=True)
class _Verdict:
    satisfied: bool
    unsatisfiable: bool = False
    reason: str = ""


def _truth_is_done(truth: "EntryTruth | None") -> bool:
    """Whether *truth* is :data:`~coord.entry_truth.NEXT_ACTION_MARK_DONE` —
    the single predicate for "a live EntryTruth says this pre-req already
    landed", shared by :func:`_prereq_truth_verdict` and
    :func:`diagnose_blocked_after`'s own check so the two answers to the
    same question can never silently drift apart (#2096).
    """
    return truth is not None and truth.next_action == NEXT_ACTION_MARK_DONE


def _prereq_truth_verdict(dep: str, truth: "EntryTruth") -> "_Verdict | None":
    """The after= verdict *dep*'s live :class:`~coord.entry_truth.EntryTruth`
    decides, in place of *dep*'s own queue-row ``state`` — a latched
    conclusion that can go stale the moment a different actor changes
    *dep*'s reality without rewriting that row.

    Returns ``None`` when *truth* has nothing decisive to say (no live
    access was gathered for *dep* this tick, or its probe only failed —
    see below), so the caller falls through to the board/queue-row
    reasoning exactly as if *dep* had no truth supplied at all.

    * :data:`~coord.entry_truth.NEXT_ACTION_MARK_DONE` satisfies the edge.
    * :data:`~coord.entry_truth.NEXT_ACTION_ESCALATE` with
      ``truth.escalate_probe_failure`` set means a live read FAILED (e.g.
      the branch head or PR state could not be confirmed) — inconclusive,
      not a confirmed block, so this returns ``None`` the same as
      ``NEXT_ACTION_UNKNOWN`` and lets the caller retry next tick.
    * ``NEXT_ACTION_ESCALATE`` WITHOUT ``escalate_probe_failure`` means a
      fact WAS read and it confirms *dep* needs an operator (refused
      premise/needs-decomposition, a PR closed without merging, a latched
      merge-gate) — unsatisfiable, the same disposition this function's
      pre-EntryTruth `blocked`/`failed`-row branch already gave.
    * anything else (`wait`, `dispatch_review`, `dispatch_test`,
      `dispatch_ci_fix`, `conflict_fix`, `merge`) means *dep* is
      demonstrably still in flight — an ordinary, plausibly-temporary
      deferral, never a permanent block.
    """
    if truth.next_action == NEXT_ACTION_UNKNOWN:
        return None
    if _truth_is_done(truth):
        return _Verdict(True)
    if truth.next_action == NEXT_ACTION_ESCALATE:
        if truth.escalate_probe_failure:
            return None
        return _Verdict(
            False,
            True,
            f"pre-req {dep}'s live status is escalate "
            f"({truth.next_action_reason}) — it will never satisfy without "
            "operator action",
        )
    return _Verdict(
        False,
        False,
        f"waiting on {dep} (live status: {truth.next_action} — "
        f"{truth.next_action_reason})",
    )


def is_ordering_only_after_edge(entry_repo: str, entry_issue: int, dep: str) -> bool:
    """Real seam for #4268: whether *dep* is one of *entry_repo*#
    *entry_issue*'s own ``after=`` edges that exists purely for file
    ordering — predicted by the overlap predictor
    (:func:`coord.overlap_predict.predicted_after_targets`, #2247) or
    declared ``add --order-only`` (:func:`~coord.overlap_predict.
    order_only_after_targets`, #4263) — never a plain operator ``--after``
    or epic ``{after:}`` edge, which #4268's own rule keeps waiting for
    *dep*'s issue to close.

    Public (not ``_``-prefixed) because :func:`_resolve_prereqs` and
    :func:`coord.board_doctor.merged_partial_dependent_holds` both need
    the identical answer to this question — #2096's "one question, one
    answer" — rather than each recomputing it their own way.
    """
    from coord.overlap_predict import (  # noqa: PLC0415
        order_only_after_targets,
        predicted_after_targets,
    )

    return bool(
        dep in predicted_after_targets(entry_repo, entry_issue)
        or dep in order_only_after_targets(entry_repo, entry_issue)
    )


def is_merged_partial_remainder_upstream_parked(dep_repo: str, dep_issue: int) -> bool:
    """Real seam for #4268: whether *dep*'s merged-partial remainder is
    durably parked as an upstream tracker
    (:func:`coord.board_doctor_followthrough.upstream_parked_keys`,
    #4079c).

    Before #4457's rework this was the one follow-through disposition
    that left *dep*'s own issue open FOREVER, so a predicted/order-only
    edge to it would otherwise never release without an operator's manual
    remove+add. `run_followthrough` no longer produces that disposition as
    a terminal (non-dry-run) outcome — a `BLOCKED_ON_UPSTREAM` remainder
    now gets filed as its own follow-up issue, with its own `after=` edge
    onto the upstream ref, same as any other remainder — so *dep* stays
    parked only for the MIGRATION window: a row a sweep recorded before
    that rework, until the next sweep that reaches it resolves it through
    the ordinary flow and records something else instead. Kept rather than
    deleted so a predicted/order-only edge into that window still defers
    instead of reading the still-open parent as unsatisfiable.

    A remainder that instead gets filed as its own follow-up issue
    (:data:`~coord.board_doctor_followthrough.ACTION_FILED`) closes *dep*
    itself as part of that same disposition, so that case already falls
    through to `facts.landed`/`STATE_DONE_LIKE` above once the `issues`
    cache catches up — it needs no check here.

    Public for the same #2096 reason as :func:`is_ordering_only_after_edge`
    — :func:`coord.board_doctor.merged_partial_dependent_holds` reads the
    identical fact to decide whether an ALREADY-``blocked`` row may
    release.
    """
    from coord.board_doctor_followthrough import upstream_parked_keys  # noqa: PLC0415
    from coord.state import board_doctor_decisions  # noqa: PLC0415

    # Scoped to this ONE key — `upstream_parked_keys`'s "latest entry
    # overall" rule still holds (every decision for this key, not just
    # `ACTION_UPSTREAM_PARKED` ones, so a later override is still seen) —
    # but this stays a single bounded SQL read, not the full durable log,
    # since this runs inside a rare but still per-dep, per-tick check.
    decisions = board_doctor_decisions(repo=dep_repo, issue=dep_issue)
    return entry_key(dep_repo, dep_issue) in upstream_parked_keys(decisions)


def merged_partial_remainder_upstream_park_ref(dep_repo: str, dep_issue: int) -> str | None:
    """The upstream issue ref (``"repo#N"``, #4450) *dep*'s merged-partial
    remainder was parked on, if :func:`is_merged_partial_remainder_
    upstream_parked` is ``True`` for it AND the park actually named a real
    upstream issue (:func:`coord.board_doctor_followthrough.
    upstream_parked_refs`) — ``None`` for a ``not-a-gap`` park (nothing
    filed to name) or a *dep* that is not parked at all.

    Purely cosmetic: read only by `_resolve_prereqs`'s deferral message and
    :func:`coord.board_doctor.merged_partial_dependent_holds`'s hold reason,
    to name the remedy instead of the bare "remainder not yet filed" text —
    never consulted for the release decision itself, which stays exactly
    `is_merged_partial_remainder_upstream_parked`'s own boolean (#2096: one
    question, one answer — this is not a second one).
    """
    from coord.board_doctor_followthrough import upstream_parked_refs  # noqa: PLC0415
    from coord.state import board_doctor_decisions  # noqa: PLC0415

    decisions = board_doctor_decisions(repo=dep_repo, issue=dep_issue)
    return upstream_parked_refs(decisions).get(entry_key(dep_repo, dep_issue))


_RELEASE_DEPS_CACHE: dict[tuple[str, int], dict[str, frozenset[str]]] = {}


def _release_dependencies(repo_name: str) -> frozenset[str]:
    """The repo names *repo_name* declares in ``coordinator.yml`` as
    ``release_dependencies`` — repos it consumes only as a published
    package release (:attr:`coord.models.Repo.release_dependencies`).

    Cached on the resolved config file's path and mtime, so the per-tick,
    per-dep callers in `_resolve_prereqs` re-parse the YAML only when the
    file actually changes. An unloadable config reads as "nothing
    declared": every other drive-queue config read fails the same way, and
    the per-issue ledger check in :func:`is_release_gated_upstream_gap`
    still applies regardless.
    """
    from coord.config import load as _load_config  # noqa: PLC0415
    from coord.config import resolve_config_path  # noqa: PLC0415

    try:
        path = resolve_config_path().expanduser()
        cache_key = (str(path), path.stat().st_mtime_ns)
    except Exception:  # noqa: BLE001 — no readable config: nothing declared
        return frozenset()
    by_repo = _RELEASE_DEPS_CACHE.get(cache_key)
    if by_repo is None:
        try:
            config = _load_config(path)
        except Exception:  # noqa: BLE001 — invalid config: nothing declared
            return frozenset()
        by_repo = {r.name: frozenset(r.release_dependencies) for r in config.repos}
        _RELEASE_DEPS_CACHE.clear()
        _RELEASE_DEPS_CACHE[cache_key] = by_repo
    return by_repo.get(repo_name, frozenset())


def is_release_gated_upstream_gap(entry_repo: str, entry_issue: int, dep: str) -> bool:
    """Real seam for #4346: does *dep* closing/merging fail to satisfy
    *entry_repo*#*entry_issue*'s ``after=`` edge to it, because what the
    dependent actually needs is a published release of *dep*'s repo?

    True when EITHER:

    * *dep*'s repo is one of *entry_repo*'s configured
      ``release_dependencies`` (:func:`_release_dependencies`) — the
      dependency relationship itself, so this holds for ANY edge into that
      repo however it was added: chained by hand with
      ``coord drive-queue add --after``, by an epic, or copied from another
      downstream's auto-filed gap; or
    * *dep* is the upstream issue *entry_repo*#*entry_issue*'s own
      ``BLOCKED_ON_UPSTREAM`` marker auto-filed
      (:func:`coord.upstream_gaps.is_upstream_gap_prereq`) — that marker's
      premise (#3676) is already "this repo consumes *dep*'s repo as a
      package", so it needs no config declaration.

    Either way *dep*'s own issue closing is GitHub's witness that a PR
    merged, never that anything was released: quadraui-style repos close
    the linked issue the moment a PR merges to ``develop`` while
    PyPI/crates.io/npm stays on whatever was last tagged, and resuming the
    dependent then only burns a leg re-confirming the still-missing
    release.

    `_resolve_prereqs` below uses this to keep a landed-but-unreleased dep
    from satisfying the edge it names. It deliberately does NOT attempt the
    harder half — auto-detecting that a release actually shipped (a PyPI/
    crates.io/npm poll) is coord#3927, still unbuilt — so a dep this
    returns `True` for blocks the dependent until a human confirms the
    release and clears it by hand, `coord drive-queue remove` + `add`
    without the stale edge, same as any other terminal `after=` cause.

    Public (not ``_``-prefixed) for the same #2096 reason as
    :func:`is_ordering_only_after_edge`: a caller computing this fact
    outside `_resolve_prereqs` — `coord.upstream_gaps` itself, or a future
    `coord drive-queue list`/`status` rendering — must get the identical
    answer, not re-derive its own.
    """
    parsed = parse_key(dep)
    if (
        parsed is not None
        and parsed[0] != entry_repo
        and parsed[0] in _release_dependencies(entry_repo)
    ):
        return True

    from coord.upstream_gaps import is_upstream_gap_prereq  # noqa: PLC0415

    return is_upstream_gap_prereq(entry_repo, entry_issue, dep)


def _release_gate_verdict_for(entry_repo: str, entry_issue: int, dep: str) -> "_Verdict | None":
    """``None`` unless *dep* is release-gated (see
    :func:`is_release_gated_upstream_gap`) — the shared check every
    `_resolve_prereqs` branch that would otherwise treat *dep* as landed
    consults before treating that landing as satisfying the edge (#4346):
    `facts.landed`/`already_done`, `dep_state in STATE_DONE_LIKE`, a
    `MARK_DONE` *prereq_truth*, and both `live_prereq_terminal` branches
    (#2850 in-queue, #2602 not-queued). Keyed on the bare *entry_repo*/
    *entry_issue* strings (not a full :class:`QueueEntry`) so
    :func:`dep_landed_for_stacking` can call it from dispatch time, where
    only ``proposal.repo_name``/``proposal.issue_number`` exist — see
    :func:`_release_gate_verdict`, the ``QueueEntry``-based wrapper every
    `_resolve_prereqs` branch still calls."""
    if not is_release_gated_upstream_gap(entry_repo, entry_issue, dep):
        return None
    return _Verdict(
        False,
        True,
        f"{dep} is closed/merged, but this after= edge is release-gated "
        "(#4346: a configured release_dependencies repo, or an auto-filed "
        "BLOCKED_ON_UPSTREAM gap) — a closed upstream issue "
        "only proves a PR merged, not that a release was published. "
        f"Confirm {dep}'s repo actually shipped a new release (not just "
        "source landing on its default branch) before clearing this — "
        "`coord drive-queue remove` + `add` without the stale edge; "
        "nothing here auto-resumes on the issue close alone.",
    )


def _release_gate_verdict(entry: "QueueEntry", dep: str) -> "_Verdict | None":
    """``QueueEntry``-based wrapper around :func:`_release_gate_verdict_for`
    — see that function's docstring for the actual check."""
    return _release_gate_verdict_for(entry.repo, entry.issue, dep)


def dep_landed_for_stacking(
    entry_repo: str, entry_issue: int, dep: str, *, closed_or_merged: bool,
) -> bool:
    """The ONE formula answering "does *dep*'s edge into *entry_repo*#
    *entry_issue* read as landed, for #4497 stacking purposes" (#2096
    review of #4497) — true iff *closed_or_merged* (the caller's own
    closed/merged witness) is true AND the edge is not release-gated
    (:func:`is_release_gated_upstream_gap`, #4346).

    Both callers compute *closed_or_merged* with the same
    :func:`stacking_closed_or_merged_witness`: :func:`unmet_hard_after_
    for_stacking` (tick time) over a cached :class:`BoardView` and the
    tick's ``states`` mapping, ``coord.branch_model.resolve_stacking_for_
    dispatch`` (dispatch time) over an :class:`IssueFacts` built from a
    live ``gh issue view``, the dispatch board's assignments and the dep's
    persisted drive-queue row. The two can disagree only about data
    freshness, never about what "landed" means.
    """
    if not closed_or_merged:
        return False
    return _release_gate_verdict_for(entry_repo, entry_issue, dep) is None


def stacking_closed_or_merged_witness(facts: "IssueFacts", dep_state: str | None) -> bool:
    """The closed/merged witness both stacking call sites feed into
    :func:`dep_landed_for_stacking` — tick time
    (:func:`unmet_hard_after_for_stacking`, from a cached
    :class:`BoardView`) and dispatch time (``coord.branch_model.
    resolve_stacking_for_dispatch``, from an :class:`IssueFacts` it builds
    off live reads). Only the data source differs between them; the
    predicate is this one.

    It is exactly the first two positive checks :func:`_resolve_prereqs`'s
    own walk applies — ``facts.landed`` (closed, or merged and not
    reopened), ``already_done`` (not reopened), and the dep's queue row in
    :data:`STATE_DONE_LIKE`. A dep closed without a merge therefore reads
    as landed here, because the walk releases it too; a stricter witness
    on either side would disagree with the walk about the same edge, and a
    stricter dispatch side would refuse a launch the walk keeps
    re-granting on every tick.
    """
    return bool(
        facts.landed
        or (facts.already_done and not facts.reopened)
        or dep_state in STATE_DONE_LIKE
    )


def unmet_hard_after_for_stacking(
    entry: "QueueEntry", board: "BoardView", states: Mapping[str, str],
) -> list[str]:
    """Every edge in ``entry.after`` not yet landed, by a CONSERVATIVE
    subset of :func:`_resolve_prereqs`'s own positive "dep already
    satisfies this edge" checks (#4497) — ``facts.landed``/
    ``already_done`` and ``dep_state in STATE_DONE_LIKE`` — fed into the
    ONE shared :func:`dep_landed_for_stacking` formula (#2096 review) that
    also gates on :func:`is_release_gated_upstream_gap`, exactly like
    :func:`_release_gate_verdict` gates the main walk below.

    Deliberately does NOT attempt the walk's other, more nuanced release
    paths (merged-partial order-only, tranche/ride-along membership,
    live-truth overrides, the #2602/#2850 live-terminal re-checks) — a
    dep genuinely satisfied only through one of those reads as "unmet"
    here, which only means #4497's stacking search skips it (falls back
    to today's wait-for-merge behavior). It can never disagree with the
    walk in the OTHER direction: every dep this treats as landed, the
    walk's own identical first two checks already treat as landed too
    (#2096 — a deliberately narrower question, not a second, independently
    maintained answer to the SAME one).

    Used for exactly one purpose: deciding how many of ``entry.after`` are
    candidates for #4497's one-level-only stacking search. Both the
    live-fact gatherer (``coord.commands.drive_queue._fetch_stack_
    candidates``) and :func:`_resolve_prereqs`'s own stacking pre-check
    call this, so the two can never disagree about which dep is "the one
    holdout" to investigate.
    """
    unmet: list[str] = []
    for dep in entry.after:
        closed_or_merged = stacking_closed_or_merged_witness(
            board.facts(dep), states.get(dep),
        )
        if dep_landed_for_stacking(
            entry.repo, entry.issue, dep, closed_or_merged=closed_or_merged,
        ):
            continue
        unmet.append(dep)
    return unmet


def _resolve_prereqs(
    entry: QueueEntry,
    board: BoardView,
    states: Mapping[str, str],
    cycle_keys: Mapping[str, str],
    held_gates: Mapping[str, Hold] | None = None,
    live_prereq_terminal: Mapping[str, bool] | None = None,
    dep_reasons: Mapping[str, str] | None = None,
    prereq_truth: Mapping[str, "EntryTruth"] | None = None,
    dep_interventions: Mapping[str, Mapping[str, Any]] | None = None,
    tranche_members: Mapping[str, str] | None = None,
    ride_along_members: Mapping[str, str] | None = None,
    is_ordering_only_after: Callable[[str, int, str], bool] | None = None,
    is_remainder_upstream_parked: Callable[[str, int], bool] | None = None,
    stack_candidates: Mapping[str, "StackPrereqFacts"] | None = None,
) -> _Verdict:
    """Decide whether *entry* may launch now.

    Three outcomes, and the difference between the last two is the whole
    point: an *unsatisfied* pre-req will plausibly clear on a later tick, so
    the entry defers and keeps its position; an *unsatisfiable* one never
    will, so waiting forever is the silent-stall failure mode this feature
    exists to remove — it blocks and escalates instead.

    *held_gates* (#2186) maps a key to its currently-closed :class:`Hold`,
    for every gate blocking this tick regardless of scope — an ENTRY-scoped
    gate never reaches this function's caller through `plan_tick`'s early
    return (only a FLEET-scoped one does), so by the time a caller is asking
    this question the only gates left standing are the entry-scoped ones this
    check exists for. Checked BEFORE `facts.landed`, deliberately: the whole
    point of a deploy gate is that its own entry reconciling to `done`
    (merged) is NOT the same fact as "safe to launch a dependent" (live) — an
    unconditional `facts.landed` short-circuit here would silently defeat the
    gate the instant its entry finished, independent of hold_state entirely.

    *live_prereq_terminal* (#2602) maps a dep key to ``True`` when a LIVE
    re-check taken THIS tick (``coord.commands.drive_queue.
    _fetch_live_prereq_terminal``, the same positive-liveness test
    ``coord.overlap_predict``'s ``terminal_checker`` uses for the sibling
    ``[branch]`` half of #2602) confirms the issue is closed or its PR
    merged. This is the recovery half: the cached ``board.facts(dep)`` this
    function checks first is a periodic ``/board`` build, not a live read,
    and a pre-req that has JUST left the queue (merged, issue closed) can
    outrun that cache — reading as "not queued, not merged, not open" even
    though the dep is, in fact, already done. Before this existed that
    verdict was unconditionally unsatisfiable and permanent
    (coord-portal#145/#149/#150, 2026-08-22): a dep absent here (no live
    check ran, or it ran and came back inconclusive) falls through to
    exactly that pre-#2602 behaviour — never a false "satisfied".

    #2850 widens WHERE this is consulted: originally only the final branch
    below (*dep* absent from the queue entirely) checked it. But a dep can
    just as easily be PRESENT in the queue under a stale or outright bogus
    row — the #2850 incident: a drive that exited 0 having merged got
    requeued into a `running` row that never dies again on its own — and
    that shape used to return "waiting"/"will never satisfy" straight out
    of the ``dep_state is not None`` branch, never reaching this check at
    all. So it is now ALSO consulted there, for every ``dep_state`` other
    than ``STATE_DONE``: a pre-req that demonstrably landed must satisfy
    the dependent whatever its own queue row happens to claim.

    *dep_reasons* (#3368) maps a dep key to its OWN current ``last_reason`` —
    the same "prefer this tick's fresh write over the frozen snapshot" map
    ``plan_tick`` already threads to the backoff check
    (``effective_last_reason``). Consulted only in the ``dep_state in
    (STATE_BLOCKED, STATE_FAILED)`` branch below: a dep sitting `blocked` on
    :func:`is_unconfirmed_block_reason` — #2806's "gate could not be read
    this tick, not a confirmed-still-shut gate" verdict — is, by that
    verdict's OWN text, retryable, not terminal. Rendering the dependent's
    verdict as "it will never satisfy" (unsatisfiable, blocks and escalates)
    for that shape contradicts the very reason it is quoting; this instead
    returns an ordinary unsatisfied deferral ("waiting on ... retrying"),
    which keeps the dependent's position and re-derives a fresh verdict next
    tick — exactly like waiting on any other still-in-flight dep.

    #4310 widens the SAME *dep_reasons* check with a second retryable
    shape: a dep sitting `blocked` on :func:`is_resume_ceiling_oscillation_
    reason` — one of this module's own "staying blocked rather than ..."
    notes — is, by that note's own text, dead-ended on *dep*'s OWN
    dispatch/merge-gate failure, never a permanent #1844/#2019 refusal, so
    it is recoverable (an operator `remove`+`add`, or board-doctor's own
    `resume-cap-stale` auto-tier) the same way an unconfirmed probe failure
    is — treating it as permanent here is exactly backwards, and is what
    let a chain of several such deps in turn (claude-coordinator#4310's
    incident) make every dependent's verdict read permanently unsatisfiable.

    A dep ABSENT here, or `blocked`/`failed` for any OTHER reason, keeps
    the pre-#3368/#4310 "it will never satisfy" verdict unchanged.

    *prereq_truth* (#3934) maps a dep key to its LIVE, just-reconciled
    :class:`~coord.entry_truth.EntryTruth`, when the caller has one — see
    :func:`_prereq_truth_verdict` for exactly what it decides. Checked
    AFTER every board-level positive signal this module already trusts —
    *held_gates* (a fired deploy gate always wins), `facts.landed`/
    `facts.already_done` (EntryTruth does not yet have its own equivalent
    of the #3931 "already implemented" reading), and `dep_state in
    STATE_DONE_LIKE` (the queue's own row is at least as trustworthy a
    positive signal as `facts.landed`) — so a confirmed-done dep is never
    shadowed by a live truth whose own probe happens to fail against it.
    Checked BEFORE the REST of `dep_state`'s reasoning (`live_prereq_
    terminal`/`dep_reasons`/anything else below): once present for a key
    and none of those positive signals fired, it is what decides this
    edge instead — that reasoning is never reached for that key. A key
    ABSENT from *prereq_truth* (no caller-side live truth for that dep
    this tick), or present with :data:`~coord.entry_truth.
    NEXT_ACTION_UNKNOWN` or an inconclusive probe-failure ESCALATE (see
    `EntryTruth.escalate_probe_failure`), falls straight through to that
    unchanged pre-#3934 reasoning — the production default today, since
    nothing yet wires a live `reconcile_entry` call into the shell that
    builds this mapping.

    *dep_interventions* (#4216) maps a dep key to its own active `coord
    drive-queue note` record, when one exists — the same "prefer this
    tick's fresh write" map `plan_tick` builds alongside `dep_reasons`.
    Consulted in the SAME `dep_state in (STATE_BLOCKED, STATE_FAILED)`
    branch *dep_reasons* is: a dep a human/agent has already recorded a
    rescue against is, by that record's own claim, being worked outside the
    queue — rendering the dependent's verdict as "it will never satisfy"
    would contradict the operator's own note. This instead returns an
    ordinary deferral naming who holds it, so the dependent keeps its
    position and re-derives a fresh verdict next tick, same as the
    *dep_reasons* #3368 case. A key ABSENT here (no active record, or one
    that was never recorded) keeps the pre-#4216 "it will never satisfy"
    verdict unchanged.

    *tranche_members* (#4227) maps a dep key to the master key of the
    in-flight tranche row whose single closing PR will close it — exactly
    :func:`tranche_prereq_members`, built by the shell from this tick's
    `tranche_rows`. A dep in that mapping is neither queued nor landed: it
    is riding a tranche (or is the tranche's own master issue), so every
    reading below would get it wrong — "open, not queued" at best, and
    "it will never satisfy"/"not queued, not merged and not open" for a
    dep with a stale `blocked`/`failed` row or one the `issues` cache has
    not synced. That is why this is checked BEFORE all of them, and
    returns an ordinary deferral naming the tranche instead.

    It is checked AFTER every positive, confirmed-landed signal above
    (*held_gates*, `facts.landed`/`already_done`, `dep_state in
    STATE_DONE_LIKE`) and is itself overridden by *live_prereq_terminal*,
    for one reason: the closing PR merging is precisely what those signals
    report, and a row still listing the dep is the staler witness of the
    two. So this holds a dependent for exactly as long as the tranche has
    a closing PR outstanding, and not one tick longer. A key ABSENT here
    (or the mapping being ``None`` — the shape every caller that has no
    tranche rows to read passes) is the pre-#4227 behaviour exactly.

    *ride_along_members* (#4243 part 7) is the identical exception for a
    dep riding (or anchoring) an in-flight ride-along bundle instead of a
    tranche row — :func:`ride_along_prereq_members`, checked right after
    *tranche_members* for the same reasons, with its own reason text
    (:func:`ride_along_prereq_reason`).

    *is_ordering_only_after*/*is_remainder_upstream_parked* (#4268) are
    injectable seams — defaulting to :func:`is_ordering_only_after_edge`/
    :func:`is_merged_partial_remainder_upstream_parked`, the REAL
    implementations — consulted only inside the two ``merged_partial``-
    and-``open`` checks below: a predicted (#2247) or declared
    ``--order-only`` (#4263) edge to a dep whose remainder is durably
    parked as an upstream tracker needs nothing from that remainder
    beyond the code already on the default branch, which the merge
    already put there — so THAT edge satisfies, even though *dep*'s own
    issue stays open for now. A plain operator ``--after``/epic
    ``{after:}`` edge is unaffected: it keeps the pre-#4268 deferral,
    waiting for *dep*'s issue to actually close. Both default to real
    reads (an audit-log query and a decision-log query) rather than a
    pre-threaded mapping like every other live fact above, because the
    branch they guard is rare (only a dep that is BOTH merged-partial AND
    still open) — unlike the common-case checks this function runs for
    every ``waiting`` entry on every tick.

    #4457 narrowed how long "still open" can last: `dep`'s own follow-
    through no longer parks it open forever once its `BLOCKED_ON_UPSTREAM`
    gap is filed/linked — it closes `dep` and moves the remainder to its
    own follow-up issue instead, same as any other merged-partial row. A
    `dep` this branch actually finds parked is therefore only ever one a
    sweep recorded before that rework, waiting for the next sweep to reach
    and migrate it — this order-only short-circuit still matters for that
    window, just not permanently.

    #4346: EVERY place below that would otherwise treat *dep* as landed
    purely off a close/merge witness — never an actual-release one — first
    consults :func:`_release_gate_verdict`: the `facts.landed`/
    `already_done` branch, the `dep_state in STATE_DONE_LIKE` branch, the
    `dep_truth.satisfied` (`NEXT_ACTION_MARK_DONE`) branch, and BOTH
    `live_prereq_terminal` branches (the #2850 in-queue recheck and the
    #2602 not-queued recovery recheck) — deliberately, since
    *live_prereq_terminal* exists to fire in exactly the window a release
    gate must survive: the dep has just closed/merged and the board cache
    has not caught up, which is precisely when an un-gated recheck would
    otherwise race the gate and win. A *dep* :func:`is_release_gated_
    upstream_gap` returns `True` for is an auto-filed `BLOCKED_ON_UPSTREAM`
    package dependency, for which a closed/merged issue is not the same
    fact as a published release; such a dep blocks the dependent instead of
    satisfying it, however it reads as landed, through whichever of these
    signals. Every OTHER dep — the overwhelming majority, any plain
    operator/epic `after=` edge — is unaffected: :func:`is_release_gated_
    upstream_gap` returns `False` for it and every one of these checks is a
    no-op.

    *stack_candidates* (#4497) maps a dep key to a LIVE
    `coord.branch_model.StackPrereqFacts` for the one-level-only stacking
    pre-check — see the comment right above the top of this function's
    body for the full reasoning and :func:`unmet_hard_after_for_stacking`
    for the conservative "is every OTHER edge already landed" read it
    relies on. `None`/empty (every caller that predates #4497, and every
    repo that hasn't opted into `pipeline.stacking`) is the pre-#4497
    behavior exactly.
    """
    if entry.key in cycle_keys:
        return _Verdict(False, True, cycle_keys[entry.key])

    # #4497: the one-level-only stacking pre-check. *stack_candidates* maps
    # a dep key to a LIVE `coord.branch_model.StackPrereqFacts` the shell
    # gathered THIS tick for exactly the deps worth checking (bounded, like
    # every other `_fetch_live_*` mapping this function consults) — absent
    # or empty for every repo that hasn't opted into `pipeline.stacking`
    # (`coord.config.StackingConfig`), which reproduces the pre-#4497
    # behavior for them unconditionally. Checked BEFORE the main per-dep
    # walk below: `unmet_hard_after_for_stacking` only ever finds a single
    # candidate when every OTHER edge already satisfies that walk's own
    # first two positive checks (facts.landed/already_done,
    # `dep_state in STATE_DONE_LIKE`, both still gated by
    # `_release_gate_verdict`) — so this can never let the entry launch
    # past an edge the walk below would otherwise still defer on, it only
    # ever shortcuts to the SAME "satisfied" outcome the walk would reach
    # once that one remaining edge lands too, just one tick (or more) early
    # for the narrow in-flight-and-approved shape #4489 describes. The
    # actual branch to dispatch from is re-derived independently, fresh, at
    # `coord.dispatch.dispatch()` time — this function only decides whether
    # the row may launch at all, never which branch it launches onto.
    if stack_candidates and entry.after:
        unmet_for_stacking = unmet_hard_after_for_stacking(entry, board, states)
        if len(unmet_for_stacking) == 1:
            from coord.branch_model import resolve_stacking_base  # noqa: PLC0415

            if (
                resolve_stacking_base(
                    unmet_after=unmet_for_stacking,
                    facts_for=stack_candidates.get,
                )
                is not None
            ):
                return _Verdict(True, False, "")

    def _ordering_only_facts(dep: str) -> tuple[bool, bool]:
        """``(order_only, parked)`` for this entry's edge to *dep*: whether
        the edge is predicted/order-only, and whether *dep*'s remainder is
        upstream-parked — see this function's own docstring. Each read
        fails closed on its own (an exception reads as ``False``), the same
        posture :func:`merged_partial_dependent_holds` takes for its own
        uncertain live reads, so the deferral text can report which of the
        two facts actually blocked the release.
        """
        parsed = parse_key(dep)
        if parsed is None:
            return False, False
        ordering_check = is_ordering_only_after or is_ordering_only_after_edge
        parked_check = (
            is_remainder_upstream_parked or is_merged_partial_remainder_upstream_parked
        )
        try:
            order_only = bool(ordering_check(entry.repo, entry.issue, dep))
        except Exception:  # noqa: BLE001 — uncertain reads as unresolved
            order_only = False
        try:
            parked = bool(parked_check(*parsed))
        except Exception:  # noqa: BLE001 — uncertain reads as unresolved
            parked = False
        return order_only, parked

    def _merged_partial_wait_reason(
        dep: str, merged_phrase: str, *, order_only: bool, parked: bool,
    ) -> str:
        """The deferral text for an ``after=`` edge to a still-open
        merged-partial *dep* that `_ordering_only_facts` did not release.

        A parked *dep* names its upstream issue
        (:func:`merged_partial_remainder_upstream_park_ref`, or a generic
        "an upstream issue" when the park recorded no ref) and the
        ``--order-only`` remedy. An order-only edge to a *dep* that does
        not read as parked says so, so an operator can tell a missing park
        record from a missing order-only record. Anything else keeps the
        plain #4177 text.
        """
        if parked:
            ref = None
            parsed = parse_key(dep)
            if parsed is not None:
                try:
                    ref = merged_partial_remainder_upstream_park_ref(*parsed)
                except Exception:  # noqa: BLE001 — the ref is cosmetic
                    ref = None
            return (
                f"waiting on {dep} ({merged_phrase} — remainder parked on "
                f"upstream {ref or 'an upstream issue'} rather than filed as "
                f"its own follow-up; add --order-only to {entry.key}'s edge "
                "if it doesn't need the remainder itself, #4268)"
            )
        if order_only:
            return (
                f"waiting on {dep} ({merged_phrase} — remainder not yet "
                f"filed, #4177; {entry.key}'s edge is order-only but {dep} "
                "has no upstream-park record, so #4268 cannot release it)"
            )
        return f"waiting on {dep} ({merged_phrase} — remainder not yet filed, #4177)"

    for dep in entry.after:
        hold = (held_gates or {}).get(dep)
        if hold is not None:
            return _Verdict(False, False, _gate_defer_reason(dep, hold))
        facts = board.facts(dep)
        # #4177: a `merged`, still-OPEN, `ISSUE_RESOLUTION: partial` dep is
        # the one shape neither `landed` nor `STATE_DONE_LIKE` below may
        # treat as satisfying this edge — #3945's follow-through is what
        # eventually files the remainder and closes the original issue, and
        # until that happens the dependent's actual prerequisite (whatever
        # the partial merge skipped) does not exist yet. This is the
        # `facts`-cache half of that check; the `dep_state == STATE_
        # MERGED_PARTIAL` branch below is the SAME check against the
        # queue's own row, for the tick where that row is ahead of this
        # cache. This is the live-tick half of the hold `coord.board_doctor.
        # sweep_merged_partial_dependent_holds` repairs/releases on an
        # hourly cadence — by the time that sweep looks, a dependent this
        # check did not stop here would normally already be dispatched.
        #
        # #4268: UNLESS this entry's own edge to *dep* is predicted/
        # order-only AND *dep*'s remainder is durably parked on upstream —
        # see `_ordering_only_facts`'s docstring just above this loop.
        if facts.merged_partial and facts.open:
            order_only, parked = _ordering_only_facts(dep)
            if order_only and parked:
                continue
            return _Verdict(
                False,
                False,
                _merged_partial_wait_reason(
                    dep,
                    "merged, but ISSUE_RESOLUTION: partial and its own "
                    "issue is still open",
                    order_only=order_only,
                    parked=parked,
                ),
            )
        if facts.landed or (facts.already_done and not facts.reopened):
            # #3931: `already_done` — *dep* parked `refused_premise` on the
            # specific "already implemented" finding (`IssueFacts.
            # already_done`'s docstring) — satisfies this `--after` edge
            # exactly like `landed`: the prerequisite the dependent names
            # genuinely exists, it just has no commit/merge `landed` alone
            # can see. Before this, a dependent chained behind such a park
            # read "waiting on {dep} (queued, parked)" forever — correct
            # that nothing was dispatching, wrong that anything needed to:
            # the whole reason for the park IS that the work is already
            # there.
            #
            # `not facts.reopened` mirrors `IssueFacts.landed`'s own
            # `reopened` override (#3384): `already_done` is read off a
            # historical `refused_premise` row's `completion_summary` and is
            # never invalidated on its own, so an operator reopening the
            # issue afterward — GitHub's own witness that the earlier
            # finding did not actually finish the work — must stop this
            # edge from releasing, the same claude-coordinator#3380 shape
            # `landed` already guards against.
            #
            # #4346: UNLESS *dep* is release-gated — an auto-filed
            # `BLOCKED_ON_UPSTREAM` dependency, where `landed`/`already_done`
            # read a closed/merged issue, never a published release. See
            # `_release_gate_verdict`'s own docstring.
            gate = _release_gate_verdict(entry, dep)
            if gate is not None:
                return gate
            continue
        dep_state = states.get(dep)
        if dep_state == STATE_MERGED_PARTIAL and facts.open:
            # #4177: the queue's OWN row already reconciled *dep* to
            # `merged-partial` — more trustworthy than `facts.merged_partial`
            # above whenever the `issues` cache's merge witness has not
            # caught up yet (the exact lag #2715 below documents for plain
            # `STATE_DONE`) — but `facts.open` is a SEPARATE cache column,
            # populated independently of the merge witness, so it still
            # tells the truth about whether the remainder has closed this
            # issue even while that lag is in effect. Same deferral as the
            # `facts.merged_partial` check above, just reached by the OTHER
            # signal — and the identical #4268 ordering-only exception.
            order_only, parked = _ordering_only_facts(dep)
            if order_only and parked:
                continue
            return _Verdict(
                False,
                False,
                _merged_partial_wait_reason(
                    dep, "merged-partial", order_only=order_only, parked=parked,
                ),
            )
        if dep_state in STATE_DONE_LIKE:
            # #2715: the queue's OWN row for *dep* already knows it
            # landed — every `STATE_DONE` write in this module
            # (`_reconcile_running`'s `facts.landed` branch, the
            # `parked`/`blocked`/`failed` #2055 re-check, and step 4's
            # own `facts.landed` short-circuit just below) is gated on a
            # landed fact from `board.facts`, and the one write outside
            # this module — `_run_merge_only_candidates` in
            # `coord.commands.drive_queue` — only fires after its own
            # `coord merge --only` attempt lands, confirmed by reading
            # the merge queue's row back as `MERGED`
            # (`_merge_only_landed`). `done` is therefore never written
            # speculatively, so it is as trustworthy as `facts.landed`
            # itself — and unlike `facts.landed`, it does not depend on
            # the `issues` cache's own refresh cadence (observed ~10m
            # behind) to reflect a merge the queue performed itself this
            # same tick. Treating it as satisfied here is what lets a
            # dependent resume on the tick right after its pre-req's row
            # flips to `done`, instead of the tick after the cache
            # independently rediscovers the same fact. Checked BEFORE
            # *prereq_truth* below: this row is at least as trustworthy a
            # positive signal as `facts.landed`/`already_done` above, so a
            # pre-req the queue itself confirmed `done` this tick must not
            # be shadowed by a live truth read whose OWN probe happens to
            # fail against that same pre-req. (The `STATE_MERGED_PARTIAL`
            # check just above already returned for the still-open case, so
            # a `STATE_MERGED_PARTIAL` dep that reaches here is one whose
            # issue is already closed.)
            #
            # #4346: the SAME release gate as the `facts.landed` branch
            # above — the queue's own row reaching `done` is still only a
            # merge/close witness, not a release one, for a dep this is
            # release-gated on.
            gate = _release_gate_verdict(entry, dep)
            if gate is not None:
                return gate
            continue
        tranche_master = (tranche_members or {}).get(dep)
        if tranche_master is not None and not (live_prereq_terminal or {}).get(dep):
            # #4227: *dep* is riding an in-flight tranche row (or is one's
            # own master issue), so it has no queue row and no landed fact
            # of its own yet — see this function's docstring for why this
            # outranks every remaining reading below, and why a live
            # terminal re-check still wins over it.
            return _Verdict(False, False, tranche_prereq_reason(dep, tranche_master))
        ride_along_anchor = (ride_along_members or {}).get(dep)
        if ride_along_anchor is not None and not (live_prereq_terminal or {}).get(dep):
            # #4245 part 7: the identical exception, for *dep* riding (or
            # anchoring) a ride-along bundle instead of a tranche row — see
            # :func:`ride_along_prereq_members`. Unlike the tranche case,
            # presence here does not automatically mean "defer": a `"done"`
            # member's anchor has already landed (`states.get`, the SAME
            # live snapshot `dep_state` above was read from), so the edge
            # reads as satisfied, same as `dep_state in STATE_DONE_LIKE`.
            if states.get(ride_along_anchor) in STATE_DONE_LIKE:
                continue
            return _Verdict(False, False, ride_along_prereq_reason(dep, ride_along_anchor))
        dep_truth = (prereq_truth or {}).get(dep)
        if dep_truth is not None:
            truth_verdict = _prereq_truth_verdict(dep, dep_truth)
            if truth_verdict is not None:
                if truth_verdict.satisfied:
                    # #4346: a live EntryTruth MARK_DONE is still only a
                    # close/merge witness for a release-gated dep — the
                    # SAME gate as every other "treat *dep* as landed"
                    # branch in this function.
                    gate = _release_gate_verdict(entry, dep)
                    if gate is not None:
                        return gate
                    continue
                return truth_verdict
        if dep_state is not None:
            if (live_prereq_terminal or {}).get(dep):
                # #2850: *dep*'s OWN queue row says it is still in play
                # (``running``, ``waiting``, ``blocked``, ...) — but a live
                # re-check taken THIS tick confirms it is, in fact, already
                # closed or merged. Before this, only a dep ABSENT from the
                # queue entirely ever reached the #2602 recovery check below;
                # a dep still SITTING in the queue under a stale/bogus row
                # (the #2850 incident: a drive that exited 0 having merged,
                # requeued into a bogus `running` row) short-circuited to
                # "waiting"/"will never satisfy" here and shadowed the very
                # recovery check meant to catch exactly this. A dependent
                # must never be blocked by a pre-req that demonstrably
                # landed, whatever its queue row claims.
                #
                # #4346: UNLESS *dep* is release-gated — a live terminal
                # re-check is still only a close/merge witness, the exact
                # window this gate exists to catch (the board cache has
                # not caught up to the close yet, but the release gate
                # still applies once it does).
                gate = _release_gate_verdict(entry, dep)
                if gate is not None:
                    return gate
                continue
            if dep_state in (STATE_BLOCKED, STATE_FAILED):
                dep_reason = (dep_reasons or {}).get(dep)
                if dep_state == STATE_BLOCKED and _is_unconfirmed_block_reason(
                    dep_reason
                ):
                    # #3368: *dep*'s own text already says its block is an
                    # unconfirmed probe failure, not a confirmed-still-shut
                    # gate (#2806) — rendering this dependent's verdict as
                    # permanent would contradict the very reason it quotes.
                    # An ordinary deferral, not a block: this entry keeps its
                    # position and re-derives fresh next tick, same as
                    # waiting on any other still-in-flight dep.
                    return _Verdict(
                        False,
                        False,
                        f"waiting on {dep} (queued, blocked, but its own gate "
                        "reading is an unconfirmed probe failure, not a "
                        "confirmed-still-shut gate — retrying, not blocked "
                        "permanently, #3368)",
                    )
                if dep_state == STATE_BLOCKED and _is_resume_ceiling_oscillation_reason(
                    dep_reason
                ):
                    # #4310: *dep*'s own text already says it is dead-ended
                    # on ITS OWN dispatch/merge-gate oscillation ceiling
                    # (`_is_resume_ceiling_oscillation_reason` — every
                    # "staying blocked rather than ..." note this module
                    # writes), never a permanent #1844/#2019 refusal.
                    # Rendering this dependent's verdict as permanent would
                    # be exactly backwards: *dep* is recoverable — an
                    # operator `remove`+`add`, or board-doctor's own
                    # `resume-cap-stale` auto-tier, same as any other
                    # ordinary own-failure ceiling — so this is an ordinary
                    # deferral, not a block, the same treatment #3368's
                    # unconfirmed-probe-failure branch above already gives
                    # a different retryable dep-block shape.
                    return _Verdict(
                        False,
                        False,
                        f"waiting on {dep} (queued, blocked on its own "
                        "resume-ceiling oscillation, not a permanent "
                        "refusal — retrying once it is requeued, #4310)",
                    )
                dep_intervention = (dep_interventions or {}).get(dep)
                if dep_intervention:
                    # #4216: an operator/agent has already recorded a
                    # rescue against *dep* — see this function's own
                    # docstring. Naming who holds it (never the raw record)
                    # keeps this a single sentence, consistent with every
                    # other deferral reason this branch returns.
                    held_by = str(dep_intervention.get("by") or "operator")
                    return _Verdict(
                        False,
                        False,
                        f"waiting on {dep} (held by {held_by} — #4216)",
                    )
                return _Verdict(
                    False,
                    True,
                    f"pre-req {dep} is queued but {dep_state} — it will never satisfy",
                )
            return _Verdict(
                False, False, f"waiting on {dep} (queued, {dep_state})"
            )
        if facts.open:
            # #4480: a predicted/declared ``--order-only`` edge to *dep*
            # has nothing left to order behind once *dep* is open but not
            # queued — the ordering constraint is vacuous (the queue row
            # it was meant to sequence behind does not exist, and may
            # never), so this releases outright instead of deferring
            # forever. `coord.board_doctor.sweep_predicted_after_edges`
            # already drops exactly this edge (and records why on the
            # row) on its own periodic cadence — this is the SAME release,
            # taken inline so the dependent launches on THIS tick rather
            # than needing an operator `remove`+`add` or waiting on that
            # sweep to next run. A plain operator/epic `--after` edge is
            # unaffected: `_ordering_only_facts` reads `False` for it and
            # this is a no-op.
            order_only, _parked = _ordering_only_facts(dep)
            if order_only:
                continue
            # #4480: *dep*'s own issue can stay open forever on a
            # fork/non-default-branch merge — `Closes #N` never fires
            # against a PR that targets a non-default branch. `facts.
            # landed` already reads a hand-merged PR as done when the
            # `issues` cache's own `merged` witness catches it; this is
            # the SAME fact for the window that cache hasn't caught up
            # (or never will, for an assignment-less hand merge):
            # `live_prereq_terminal` is widened (`_fetch_live_prereq_
            # terminal`) to probe *dep*'s own branch for a merged PR even
            # while its issue reads open, not just the issue-closed check
            # the #2602 recovery half below already does for an unknown
            # dep. Same #4346 release gate as every other "treat *dep* as
            # landed" branch in this function.
            if (live_prereq_terminal or {}).get(dep):
                gate = _release_gate_verdict(entry, dep)
                if gate is not None:
                    return gate
                continue
            return _Verdict(
                False, False, f"waiting on {dep} (open, not queued)"
            )
        if facts.active_work:
            # No `issues` row (the standalone `serialize_board` payload ships
            # assignments only) but live work-like assignment rows — the issue
            # is demonstrably in flight, so this defers rather than blocking.
            return _Verdict(
                False, False, f"waiting on {dep} (work in flight, not queued)"
            )
        if (live_prereq_terminal or {}).get(dep):
            # #2602 recovery half: the cached board doesn't (yet) show *dep*
            # landed, but a live re-check just taken this tick confirms it
            # already is (issue closed or PR merged) — read as satisfied,
            # not blocked. An `--after` naming a pre-req that has already
            # left the queue must never wait on `/board`'s own refresh
            # cadence to catch up; see the docstring above.
            #
            # #4346: UNLESS *dep* is release-gated — same gate, same reason
            # as the #2850 in-queue branch above: a live terminal re-check
            # only proves close/merge, never a published release.
            gate = _release_gate_verdict(entry, dep)
            if gate is not None:
                return gate
            continue
        return _Verdict(
            False,
            True,
            f"pre-req {dep} is not queued, not merged and not open on the board "
            f"(unknown issue, or the board has not synced it — try `coord sync`)",
        )
    return _Verdict(True)


@dataclass(frozen=True)
class BlockedAfterDiagnosis:
    """How #2183's rendering should treat a terminal row's `after=` graph.

    ``unsatisfied`` is *entry*'s declared ``after=`` list with every
    now-landed pre-req dropped. ``dependency_reason`` is the CURRENT
    ``_resolve_prereqs`` verdict against that same graph — ``''`` when the
    graph is not (or no longer) why the entry is stuck.

    ``unsatisfiable`` (#2756) carries ``_Verdict.unsatisfiable`` through
    instead of collapsing it: ``dependency_reason`` alone cannot tell "a
    named pre-req is itself dead, or a cycle exists — this will never
    clear on its own" apart from "merely waiting on a pre-req that is
    still in flight — an ordinary, plausibly-temporary deferral". Both
    produce a non-empty ``dependency_reason``; only the former should keep
    a row `blocked`. ``False`` whenever ``dependency_reason`` is empty
    (nothing to be unsatisfiable about).
    """

    unsatisfied: tuple[str, ...] = ()
    dependency_reason: str = ""
    unsatisfiable: bool = False


def diagnose_blocked_after(
    entry: QueueEntry,
    board: BoardView,
    states: Mapping[str, str],
    cycle_keys: Mapping[str, str],
    live_prereq_terminal: Mapping[str, bool] | None = None,
    dep_reasons: Mapping[str, str] | None = None,
    prereq_truth: Mapping[str, "EntryTruth"] | None = None,
    dep_interventions: Mapping[str, Mapping[str, Any]] | None = None,
    tranche_members: Mapping[str, str] | None = None,
    ride_along_members: Mapping[str, str] | None = None,
) -> BlockedAfterDiagnosis:
    """Re-check a `blocked`/`failed` row's `after=` graph against the CURRENT
    board, fresh on every render (#2183).

    ``entry.after`` is what ``add`` declared, frozen at enqueue time — and a
    `blocked`/`failed` entry's own state never re-evaluates it again
    (:data:`TERMINAL_QUEUE_STATES` is exactly "the tick will not look at this
    row again"). By the time an operator reads the row, a pre-req that has
    since merged is stale information still rendered as if current — the
    quadraui#542 incident this closes: the row's `after=` named a pre-req
    that had merged an hour earlier, reading as "blocked on a dependency
    that is already satisfied" when the real cause was an unrelated red
    slice PR.

    Two things are recomputed, never read off the entry's own frozen
    ``last_reason``:

    * which of ``entry.after`` are still NOT landed — the merged ones drop
      out entirely; a satisfied ``after=`` entry displayed on a terminal row
      is not a dependency, it is a caption for a fact that no longer holds.
      #2715: a dep whose OWN queue row already reads :data:`STATE_DONE`
      counts as landed here too, same as ``board.facts(dep).landed`` — see
      :func:`_resolve_prereqs`'s matching case for why that row is trustworthy
      without waiting on the ``issues`` cache to independently confirm it;
    * whether the CURRENT pre-req graph is even a plausible cause —
      delegated to :func:`_resolve_prereqs`, the exact function a live tick
      uses to decide this, so a render can never disagree with what the tick
      itself would conclude. An empty ``dependency_reason`` means the
      answer is no: every named pre-req is now satisfied (or the entry
      declared none), so whatever originally blocked this row — a red build,
      an exhausted retry budget, a refused pre-dispatch guard — was NOT its
      ``after=`` list, and the row's own ``last_reason`` is the real story.
      A non-empty ``dependency_reason`` splits further via ``unsatisfiable``
      (#2756): a dep that is itself dead (`blocked`/`failed`), unknown to
      the board, or part of a cycle keeps the graph a genuine, permanent
      cause; a dep that is merely still queued/open/in-flight is an
      ordinary deferral that happens to be phrased the same way a terminal
      row's caption is — see :func:`_reconcile_blocked_after`, which acts
      on this distinction.

    *live_prereq_terminal* (#2602) is the same live-recheck mapping
    :func:`_resolve_prereqs` takes — a dep it confirms landed drops out of
    ``unsatisfied`` here too, for the identical reason: a pre-req that a live
    read just confirmed closed/merged is not a caption worth showing as
    still-pending just because the cached board hasn't caught up yet.

    *dep_reasons* (#3368) is passed straight through to
    :func:`_resolve_prereqs` — see its own docstring. Threading it through
    here (not just the launch walk) is what lets :func:`_reconcile_blocked_
    after` resume a dependent off an "it will never satisfy" verdict the
    moment the named pre-req's own block turns out to be an unconfirmed
    probe failure rather than a confirmed-still-shut gate, and what lets
    `coord drive-queue list`/`status` (#2183's rendering) compute the exact
    same verdict a live tick would.

    *prereq_truth* (#3934) is passed straight through to
    :func:`_resolve_prereqs` — see its own docstring. A dep whose live truth
    reads :data:`~coord.entry_truth.NEXT_ACTION_MARK_DONE` also drops out of
    ``unsatisfied`` below, the same way *live_prereq_terminal* already does
    for its own narrower "closed or merged" reading — this render must never
    show a dep as still-pending once a live truth says otherwise, the exact
    #2096 "one question, one answer" this issue exists to enforce against
    the dep's own possibly-stale queue-row ``state``.

    *dep_interventions* (#4216) is passed straight through to
    :func:`_resolve_prereqs` — see its own docstring. Threading it through
    here is what lets `coord drive-queue list`/`status` show a dependent as
    "waiting on ... (held by ...)" instead of "it will never satisfy" the
    moment an operator/agent records a rescue against the named pre-req,
    without waiting on a real tick to re-derive the same verdict.

    *tranche_members* (#4227) is passed straight through to
    :func:`_resolve_prereqs` — see its own docstring. Threading it through
    here is what lets :func:`_reconcile_blocked_after` resume a dependent
    that was blocked "not queued, not merged and not open" because its
    named pre-req had just been claimed by a tranche row: that verdict
    becomes an ordinary tranche deferral, which is not unsatisfiable, so
    the row returns to `waiting` instead of needing an operator
    remove+add.

    *ride_along_members* (#4243 part 7) is the identical pass-through for a
    named pre-req riding (or anchoring) an in-flight ride-along bundle
    instead of a tranche row.

    #4346: a dep that reads landed via ANY of these signals — `facts.landed`/
    `already_done`, its own queue row reaching `STATE_DONE_LIKE`,
    *live_prereq_terminal*, or a `MARK_DONE` *prereq_truth* — stays in
    ``unsatisfied`` when :func:`is_release_gated_upstream_gap` says so: a
    release-gated dep that merely closed/merged is not actually satisfied,
    whichever of these signals is the one that fired, and showing it as
    dropped out of the caption while ``dependency_reason`` below (via
    `_resolve_prereqs`, which applies the identical gate to every one of
    its own matching branches) still names it as the block would disagree
    with itself.
    """
    live_terminal = live_prereq_terminal or {}
    truth_map = prereq_truth or {}

    def _dep_landed(dep: str) -> bool:
        facts = board.facts(dep)
        landed_witness = facts.landed or (facts.already_done and not facts.reopened)
        state_done = states.get(dep) in STATE_DONE_LIKE
        satisfying = (
            landed_witness
            or state_done
            or bool(live_terminal.get(dep))
            or _truth_is_done(truth_map.get(dep))
        )
        if satisfying and is_release_gated_upstream_gap(
            entry.repo, entry.issue, dep
        ):
            return False
        return satisfying

    unsatisfied = tuple(dep for dep in entry.after if not _dep_landed(dep))
    if not entry.after:
        return BlockedAfterDiagnosis(unsatisfied)
    verdict = _resolve_prereqs(
        entry, board, states, cycle_keys, held_gates={},
        live_prereq_terminal=live_prereq_terminal,
        dep_reasons=dep_reasons,
        prereq_truth=prereq_truth,
        dep_interventions=dep_interventions,
        tranche_members=tranche_members,
        ride_along_members=ride_along_members,
    )
    return BlockedAfterDiagnosis(
        unsatisfied,
        "" if verdict.satisfied else verdict.reason,
        unsatisfiable=verdict.unsatisfiable,
    )


# Substrings unique to `_resolve_prereqs`'s two UNSATISFIABLE verdict shapes
# (the two f-strings a few lines up) — both are shapes #2362's blocked-sweep
# resume check (`_reconcile_blocked_after` below) may act on:
#
# * "it will never satisfy" — dep itself is queued and `blocked`/`failed`.
#   Undone by that dep later reaching `facts.landed` (a retry that lands).
# * "not queued, not merged and not open on the board" — dep is unknown to
#   the cached board RIGHT NOW. #2602: this used to be permanent — a cached
#   `/board` build lags a merge/close by however long its refresh cadence is,
#   and board facts alone cannot tell "genuinely bogus issue number" apart
#   from "just merged, cache hasn't caught up". Undone by a LIVE re-check
#   (`live_prereq_terminal`, threaded through `_reconcile_blocked_after` →
#   `diagnose_blocked_after` → `_resolve_prereqs`) confirming the dep closed
#   or merged — the same positive liveness test `coord.overlap_predict` uses
#   for the sibling `[branch]` half of #2602.
#
# Deliberately does NOT match the cycle verdict ("dependency cycle: ..."): a
# cycle is a structural fact about the queue's edges that no amount of
# re-checking — live or cached — can ever undo. Matching it would be exactly
# the "no evidence, guessing" mistake `_blocked_gate_reading` refuses to make.
_UNSATISFIABLE_PREREQ_MARKER = "it will never satisfy"
_UNKNOWN_PREREQ_MARKER = "not queued, not merged and not open on the board"


def _is_unsatisfiable_prereq_reason(text: str | None) -> bool:
    """Whether *text* is one of `_resolve_prereqs`'s two unsatisfiable
    verdict shapes — see :data:`_UNSATISFIABLE_PREREQ_MARKER` and
    :data:`_UNKNOWN_PREREQ_MARKER`.
    """
    if not text:
        return False
    return _UNSATISFIABLE_PREREQ_MARKER in text or _UNKNOWN_PREREQ_MARKER in text


def is_unsatisfiable_prereq_reason(text: str | None) -> bool:
    """Public alias for :func:`_is_unsatisfiable_prereq_reason`.

    `coord drive-queue list`'s rendering (#2404) needs to tell whether a
    `blocked` row's frozen ``last_reason`` is one of the shapes
    :func:`_reconcile_blocked_after` (#2362, widened #2602) auto-resumes —
    once every named pre-req lands, or a live re-check confirms it already
    has — so it can stop telling the operator the ``after=`` graph "is never
    re-checked on its own" for a row where that has stopped being true — see
    ``coord.commands.drive_queue._BLOCKED_AFTER_NOTE``.
    """
    return _is_unsatisfiable_prereq_reason(text)


# #4480: the substring unique to `_resolve_prereqs`'s plain "open, not
# queued" deferral — a HARD `--after` edge (an order-only one releases
# before this text is ever written, see the `facts.open` branch above) to a
# dep that is open on GitHub but has no queue row. Unlike
# `_UNSATISFIABLE_PREREQ_MARKER`/`_UNKNOWN_PREREQ_MARKER` this is NOT an
# unsatisfiable verdict — the entry stays `waiting`, not `blocked`, so it
# never reaches `is_unreachable_wait_shape`'s existing blocked/parked-only
# check. Defined once here so `is_unreachable_wait_shape`'s own widening for
# this shape and the text `_resolve_prereqs` writes can never drift apart.
_OPEN_UNQUEUED_PREREQ_MARKER = "(open, not queued)"


def is_open_unqueued_prereq_reason(text: str | None) -> bool:
    """Whether *text* is `_resolve_prereqs`'s plain "open, not queued"
    deferral — see :data:`_OPEN_UNQUEUED_PREREQ_MARKER`.
    """
    if not text:
        return False
    return _OPEN_UNQUEUED_PREREQ_MARKER in text


# #3368: the substring unique to `_reconcile_blocked_unreadable`'s #2806
# verdict — "I probed this entry's merge gate this tick and the probe itself
# failed" as opposed to "I probed it and it is still shut". A `blocked` dep
# resting on THIS text is explicitly retryable, not terminal: #2230's sweep
# tries again next tick rather than having confirmed anything is actually
# still closed. `_resolve_prereqs` needs to tell the two apart for a
# DEPENDENT's own verdict — see its `dep_state in (STATE_BLOCKED,
# STATE_FAILED)` branch — so a chain stuck behind an unconfirmed probe
# failure reads as "waiting, retrying" rather than "it will never satisfy".
# Defined once here, and consumed by `_reconcile_blocked_unreadable`'s own
# f-string below, so the marker text and the check for it can never drift
# apart (one question, one answer).
_UNCONFIRMED_BLOCK_MARKER = "NOT a confirmed-still-shut gate, only a failed probe"


def _is_unconfirmed_block_reason(text: str | None) -> bool:
    """Whether *text* is `_reconcile_blocked_unreadable`'s #2806
    "gate could not be read this tick" verdict — see
    :data:`_UNCONFIRMED_BLOCK_MARKER`.
    """
    if not text:
        return False
    return _UNCONFIRMED_BLOCK_MARKER in text


def is_unconfirmed_block_reason(text: str | None) -> bool:
    """Public alias for :func:`_is_unconfirmed_block_reason`.

    #3368: a pre-req's own `blocked` row can be resting on #2806's
    "gate_unreadable" verdict — an explicitly RETRYABLE probe failure, not a
    confirmed-still-shut gate. `coord.commands.drive_queue` and tests use
    this alias the same way they already use
    :func:`is_unsatisfiable_prereq_reason`.
    """
    return _is_unconfirmed_block_reason(text)


# #4310: the substring every "oscillating" reconcile in this module writes —
# `_reconcile_blocked`'s merge-gate ceiling, `_reconcile_blocked_test_
# routing`'s and `_reconcile_blocked_credential_routing`'s routing ceilings,
# and the merge-only fast path's own ceiling (`"...rather than relaunching
# unbounded..."`) all share it. A dep resting on ONE of these notes is, by
# that note's own text, dead-ended on THAT row's OWN dispatch/merge-gate
# failure, never on a permanent #1844/#2019 refusal — recoverable the exact
# way `_blocked_resume_ceiling_remedy_command` already names (an operator
# `remove`+`add`, or board-doctor's own `resume-cap-stale` auto-tier) —
# so a DEPENDENT chained after it must read this the same retryable way
# :data:`_UNCONFIRMED_BLOCK_MARKER` already is, not as "it will never
# satisfy". Before this, `_resolve_prereqs` treated any `blocked`/`failed`
# dep without that OTHER marker as permanently dead — which is exactly
# backwards for a dep merely sitting at its OWN resume ceiling: the
# claude-coordinator#4310 incident's chain of pre-reqs (#3193, #3227, #3228,
# #3229), several of which were themselves capped on this note in turn,
# each in turn made EVERY dependent's `after=` verdict read permanently
# unsatisfiable instead of "still waiting on a recoverable dep".
_RESUME_CEILING_OSCILLATION_MARKER = "staying blocked rather than"


def _is_resume_ceiling_oscillation_reason(text: str | None) -> bool:
    """Whether *text* is one of this module's own-failure resume-ceiling
    "oscillating" verdicts — see :data:`_RESUME_CEILING_OSCILLATION_MARKER`.
    """
    if not text:
        return False
    return _RESUME_CEILING_OSCILLATION_MARKER in text


def is_resume_ceiling_oscillation_reason(text: str | None) -> bool:
    """Public alias for :func:`_is_resume_ceiling_oscillation_reason`.

    #4310: `coord.board_doctor.resume_cap_stale_for_entry` needs to tell a
    row that is ITSELF capped on its own dispatch/merge-gate oscillation
    ceiling apart from one whose `after=`-unsatisfiable marker was merely
    overwritten by something else — the former must never be auto-requeued
    by that cause; see its own docstring.
    """
    return _is_resume_ceiling_oscillation_reason(text)


# ── #2944: the guaranteed-false wait ─────────────────────────────────────────
#
# An entry with `attempts == 0` has never been dispatched: no `coord drive`
# ever ran for it, so it has no branch, no PR, and no merge-queue row — and
# never can have one, because nothing was ever built. A `blocked` or `parked`
# entry in that state is not waiting on a gate that MIGHT clear; it is
# waiting on a gate that structurally cannot exist. Whatever swept this row
# last (#2230's merge-gate probe, #2935's after= graph, anything future)
# cannot ever answer "yes" for it — the only exit is an operator's `remove` +
# `add`.
#
# Deliberately independent of #2935/#2230: those fix (or will fix) individual
# sweeps so they stop MISTAKING this shape for a real probe target. This
# predicate does not care which sweep produced the block, or whether one
# exists at all — it is the backstop that makes the NEXT undiscovered
# instance of "a sweep declines to guess and therefore never terminates"
# visible, instead of silent for another 32 hours (claude-coordinator#2900/
# #2907: 207 and 186 deferrals, 0 attempts, ~10h and 22.7h blocked
# respectively, `alert: (none)` the entire time — see #2944).
#
# `min_deferrals` is grace, not evidence: `deferrals` on a `blocked`/`parked`
# row is whatever it had accumulated before the transition (subsequent ticks
# do not bump it further — neither `_reconcile_blocked` nor
# `_reconcile_blocked_unreadable` touches `deferrals`), so a fresh entry that
# races straight from `waiting` to `blocked` on its very first tick reads
# `deferrals=0` here regardless of how long it then sits. ~5 ticks (~15
# minutes at the fleet's ~3-minute cadence) is enough that a row flagged here
# has genuinely been sitting, not merely landed there this instant.
#
# Because of that freeze the window is a one-way filter — it can only ever
# withhold a flag, never eventually grant one — which is why it is scoped to
# `is_unreachable_wait` (the read-only diagnostics, where a withheld flag
# just means "no alert yet") and NOT to #2920's auto-heal, whose whole job is
# to terminate the wedge in a bounded number of ticks. That reconcile grounds
# "not merely slow" on live per-tick evidence instead — a gate probe that came
# back with nothing to read, plus a board that shows nothing for the issue;
# see `_reconcile_blocked_unreachable`.
UNREACHABLE_WAIT_MIN_DEFERRALS = 5


@dataclass(frozen=True)
class UnreachableWait:
    """One queue entry stuck in the #2944 guaranteed-false wait.

    See :func:`detect_unreachable_waits` for the predicate. Carries just
    enough for a caller to build an operator-facing message without
    re-deriving anything: the key names the entry, `deferrals` is the
    evidence a genuine transient wouldn't have, and `last_reason` is
    whatever the last sweep to touch this row recorded — useful context,
    never re-interpreted here.

    `dependents` (#2978) is the count of OTHER queue entries whose `after=`
    names this one — computed against the full entry set the caller passed
    to :func:`detect_unreachable_waits`, not just the flagged subset, so it
    is accurate even though those dependents themselves never appear in the
    result (see the predicate's own docstring for why). `0` for an entry
    nothing is chained behind.

    `cause` (#3983) is :func:`classify_unreachable_wait_cause`'s verdict —
    one of :data:`UNREACHABLE_WAIT_CAUSE_NEEDS_DECOMPOSITION`/
    `_PREMISE_REFUSAL`/`_UPSTREAM_GAP_PARK` for a terminal park, or
    `_DISPATCH_FAILURE`/`_NEVER_DISPATCHED` for the two shapes
    :func:`is_unreachable_wait_shape` itself distinguishes. `reason_at` is
    `entry.reason_at` carried straight through — the wall-clock stamp of
    when `last_reason` (hence this wait) was written, so a renderer can
    show how long the row has sat this way instead of a bare, undated
    reason (#2133's rule, applied here).
    """

    key: str
    state: str
    deferrals: int
    last_reason: str
    dependents: int = 0
    cause: str = ""
    reason_at: float | None = None


def is_unreachable_wait_shape(entry: QueueEntry) -> bool:
    """Does *entry* sit in the #2944 guaranteed-false-wait LEDGER shape?

    The ONE definition of "this is wedged in a way no sweep's re-probe can
    ever resolve", shared by every caller rather than re-implemented per
    call site: :func:`is_unreachable_wait` (and through it the `coord
    drive-queue status` `alert:` line and the `coord doctor` WARN) and
    #2920's :func:`_reconcile_blocked_unreachable`.

    This is the SHAPE only — no grace window. The two callers need the same
    answer to "is this row wedged?" but ground "and it is not merely slow"
    on different evidence, so that part is deliberately not folded in here:
    :func:`is_unreachable_wait` applies the `UNREACHABLE_WAIT_MIN_DEFERRALS`
    window (a read-only diagnostic has no evidence beyond the ledger), while
    :func:`_reconcile_blocked_unreachable` substitutes this tick's own gate
    probe coming back with nothing to read plus a live `GET /board`
    observation that nothing exists for the issue at all — strictly stronger
    evidence than any tick count, and the only kind that bounds the heal for
    a row that raced straight from `waiting` to `blocked` and therefore sits
    at `deferrals=0` forever.

    Two independent shapes, either of which qualifies a `blocked`/`parked`
    entry — both provably have no branch/PR/merge-queue row for any sweep to
    ever form an opinion about, which is the actual invariant this predicate
    is checking, not "attempts == 0" as a proxy for it (#2978 found the proxy
    wrong for the second shape):

    * ``attempts == 0`` — never dispatched at all. The original #2944 shape.
    * ``attempts > 0``, ``state == blocked``, and the entry's own
      `last_reason` carries #2273's "no assignment was ever created for this
      run" marker (:func:`_is_dispatch_failure_reason`) — every dispatch
      attempt died before `coord assign` produced a board-visible row, and
      the entry has now exhausted its retry budget (the only way to reach
      `blocked` with that reason: see `_reconcile_running`'s `exhausted`
      branch).

    A `blocked`/`parked` entry whose `last_reason` is instead one of
    `_resolve_prereqs`'s unsatisfiable-`after=` verdict shapes
    (:func:`_is_unsatisfiable_prereq_reason`) is excluded UNCONDITIONALLY,
    regardless of attempts/deferrals — #2978: that shape is
    :func:`_reconcile_blocked_after`'s to resolve (#2362, widened #2756),
    not an operator's, and flagging it here directly contradicts that
    function's own documented behaviour. This is what keeps a chain's
    dependents (each blocked with "pre-req X is queued but blocked — it will
    never satisfy") out of the result entirely, leaving only the root that
    actually needs a human.

    A `(#1844)`/`(#2019)`/`(#2972)`/`(#3522)` permanent block
    (:func:`is_permanent_block_reason`) is excluded too — that shape's
    remedy is fixing whatever the guard refused or the dead end named, never
    `remove`+`add` (or #2920's equivalent auto-reset): re-queuing it would
    only run straight back into the same refusal.

    A row parked on a `CI running:`/`CI stuck:` reason
    (:func:`~coord.merge_queue.is_ci_pending_reason`) is excluded too —
    that text is written only by `_reconcile_running`'s CI-pending park,
    which by construction never fires without a real branch/PR/merge-queue
    row to park ON. That is direct, current proof a dispatch happened, so
    the row fails this predicate's own stated invariant ("both provably
    have no branch/PR/merge-queue row for any sweep to ever form an
    opinion about") rather than merely being slow to satisfy it.

    Pure and cheap (a predicate over one already-loaded row, no clock, no
    I/O) so callers in both tick-time reconcile and read-only status/doctor
    paths can share it without either paying for or needing live evidence.

    #4480 adds a THIRD, independent shape, for `STATE_WAITING` rather than
    `blocked`/`parked`: an entry whose `last_reason` is `_resolve_prereqs`'s
    plain "open, not queued" deferral (:func:`is_open_unqueued_prereq_reason`)
    — a HARD `--after` edge to a dep that is open on GitHub but has no queue
    row, and may never get one (the dep's PR was hand-merged into a
    non-default branch, so `Closes #N` never closed it; or it was simply
    never queued at all). This is deliberately NOT the same as the
    unsatisfiable shapes excluded above: the entry stays `waiting` and
    re-derives a fresh verdict every tick, so nothing here ever blocks it —
    it only makes a row sitting this way past the grace window visible to
    an operator instead of `alert: (none)` forever (the actual incident
    evidence, beekeeper-quadraui#20/21/22/23/19 in 2026-12-26/27, each
    needing a manual `remove`+`add` to notice).
    """
    if entry.state == STATE_WAITING:
        return is_open_unqueued_prereq_reason(entry.last_reason)
    if entry.state not in (STATE_BLOCKED, STATE_PARKED):
        return False
    if _is_unsatisfiable_prereq_reason(entry.last_reason):
        return False
    if is_permanent_block_reason(entry.last_reason):
        return False
    if is_ci_pending_reason(entry.last_reason):
        return False
    if entry.attempts == 0:
        return True
    return entry.state == STATE_BLOCKED and _is_dispatch_failure_reason(entry.last_reason)


# #3983: the cause label `classify_unreachable_wait_cause` assigns a row
# matching `is_unreachable_wait_shape`. The three terminal-park values are
# the SAME strings `coord.queue_diagnose` names
# `CAUSE_NEEDS_DECOMPOSITION`/`CAUSE_PREMISE_REFUSAL`/`CAUSE_UPSTREAM_GAP_PARK`
# — deliberately not imported from there: `coord.queue_diagnose` imports
# `QueueEntry`/`is_unreachable_wait_shape` FROM this module, so importing its
# constants back here would cycle. Keeping the literal text identical is
# what lets a reader compare `coord drive-queue status`'s alert and `coord
# drive-queue diagnose`'s verdict for the same row without translating
# between two vocabularies for the same finding (#2096).
UNREACHABLE_WAIT_CAUSE_NEEDS_DECOMPOSITION = "needs-decomposition"
UNREACHABLE_WAIT_CAUSE_PREMISE_REFUSAL = "premise-refusal"
UNREACHABLE_WAIT_CAUSE_UPSTREAM_GAP_PARK = "upstream-gap-park"
#: `attempts > 0`, exhausted the retry budget with no #2273 dispatch-layer
#: assignment ever created — the second `is_unreachable_wait_shape` branch.
UNREACHABLE_WAIT_CAUSE_DISPATCH_FAILURE = "dispatch-failure"
#: `attempts == 0`, no terminal-park marker — the original #2944 shape:
#: nothing has ever tried to dispatch this row at all.
UNREACHABLE_WAIT_CAUSE_NEVER_DISPATCHED = "never-dispatched"
#: `state == waiting`, last_reason is `_resolve_prereqs`'s plain "open, not
#: queued" deferral — #4480's third, independent `is_unreachable_wait_shape`
#: branch: a HARD `--after` edge to a dep that is open but has no queue row.
UNREACHABLE_WAIT_CAUSE_OPEN_UNQUEUED_PREREQ = "open-unqueued-prereq"

#: The three causes a worker/park-writer already asserted are terminal —
#: "no fix-it leg or relaunch can resolve this" is the row's OWN last_reason
#: text, not a guess this module is making. See
#: :func:`unreachable_wait_remedy_command` for why that rules out the
#: blanket `remove && add` requeue for exactly these three.
_UNREACHABLE_WAIT_TERMINAL_PARK_CAUSES = frozenset(
    {
        UNREACHABLE_WAIT_CAUSE_NEEDS_DECOMPOSITION,
        UNREACHABLE_WAIT_CAUSE_PREMISE_REFUSAL,
        UNREACHABLE_WAIT_CAUSE_UPSTREAM_GAP_PARK,
    }
)

_UNREACHABLE_WAIT_CAUSE_LABEL: dict[str, str] = {
    UNREACHABLE_WAIT_CAUSE_NEEDS_DECOMPOSITION: "needs-decomposition park (#3931)",
    UNREACHABLE_WAIT_CAUSE_PREMISE_REFUSAL: "premise-refusal park (#3164)",
    UNREACHABLE_WAIT_CAUSE_UPSTREAM_GAP_PARK: "upstream-gap park (#3977)",
    UNREACHABLE_WAIT_CAUSE_DISPATCH_FAILURE: "exhausted dispatch-layer death (#2273)",
    UNREACHABLE_WAIT_CAUSE_NEVER_DISPATCHED: "never dispatched",
    UNREACHABLE_WAIT_CAUSE_OPEN_UNQUEUED_PREREQ: "hard after= edge to an open, unqueued pre-req (#4480)",
}

#: The manual next-step for a cause no blind command can fix — embedded
#: straight into :func:`describe_unreachable_wait` so the reason text stays
#: self-contained even where :func:`unreachable_wait_remedy_command` can only
#: offer a read-only fallback (#3983).
_UNREACHABLE_WAIT_CAUSE_MANUAL_NOTE: dict[str, str] = {
    UNREACHABLE_WAIT_CAUSE_NEEDS_DECOMPOSITION: (
        "not fixable by any fix-it leg or relaunch — decompose the issue "
        "into the proposed sub-issues and clear the row by hand"
    ),
    UNREACHABLE_WAIT_CAUSE_PREMISE_REFUSAL: (
        "not fixable by a requeue alone — run `coord drive-queue "
        "clear-refusal` once the missing prerequisite is confirmed, THEN "
        "`coord drive-queue remove` + `add`"
    ),
    UNREACHABLE_WAIT_CAUSE_UPSTREAM_GAP_PARK: (
        "not fixable by any fix-it leg or relaunch — clear the row by hand "
        "once the release lands or the gap is confirmed"
    ),
    UNREACHABLE_WAIT_CAUSE_OPEN_UNQUEUED_PREREQ: (
        "not fixable by a requeue of this row alone — queue the named "
        "pre-req (`coord drive-queue add`), confirm it actually landed "
        "(a hand-merged PR into a non-default branch never closes its "
        "issue), or drop/relax the edge if it is vacuous"
    ),
}


def classify_unreachable_wait_cause(entry: QueueEntry) -> str:
    """Which `is_unreachable_wait_shape` branch explains *entry*'s wedge.

    Read straight off `entry.last_reason` via the same marker predicates
    `coord.drive_queue`'s own parked pre-pass and
    `coord.queue_diagnose._rule_terminal_park` already trust for this text
    — never a live probe, so this is exactly as cheap as the shape check
    itself (#2096: one question, one answer, asked the same way everywhere).
    Callers are expected to gate on :func:`is_unreachable_wait_shape` first;
    called on a row that fails that shape, this still returns a value
    rather than raising (the two dispatch-shaped labels degrade safely for
    an unmatched row — see :func:`unreachable_wait_remedy_command`, which
    treats an unrecognised cause the same as "never dispatched").
    """
    reason = entry.last_reason
    if entry.state == STATE_WAITING and is_open_unqueued_prereq_reason(reason):
        return UNREACHABLE_WAIT_CAUSE_OPEN_UNQUEUED_PREREQ
    if is_premise_refusal_reason(reason):
        return UNREACHABLE_WAIT_CAUSE_PREMISE_REFUSAL
    if is_needs_decomposition_reason(reason):
        return UNREACHABLE_WAIT_CAUSE_NEEDS_DECOMPOSITION
    if is_upstream_gap_park_reason(reason):
        return UNREACHABLE_WAIT_CAUSE_UPSTREAM_GAP_PARK
    if entry.attempts and _is_dispatch_failure_reason(reason):
        return UNREACHABLE_WAIT_CAUSE_DISPATCH_FAILURE
    return UNREACHABLE_WAIT_CAUSE_NEVER_DISPATCHED


def unreachable_wait_remedy_command(w: UnreachableWait) -> str:
    """The one-line fix for *w*, picked by `.cause` (#3983) — never the
    blanket `coord drive-queue remove && add` requeue for a cause the row's
    OWN last_reason already asserts no relaunch can resolve.

    Mirrors :func:`merge_gate_remedy_command`'s #3016 rule for the same
    reason: a wrong "run this" is worse than no recommendation, so a cause
    with no blind-safe command falls back to the identical read-only
    inspect pattern (`coord drive-queue list`, scoped to the entry's repo)
    rather than ever proposing `remove`+`add` for a needs-decomposition,
    premise-refusal or upstream-gap park — relaunching one of those just
    re-runs the drive straight back into the identical park (the #3922
    needs-decomposition incident this guards against).
    """
    parsed = parse_key(w.key)
    repo, issue = parsed if parsed is not None else ("", 0)
    # #4480: `remove`+`add` on THIS row re-declares the identical edge to
    # the identical not-yet-queued dep — it would only reset `deferrals` to
    # 0 and hide the alert, never actually fix anything. The real remedy
    # names the DEP, already quoted in `w.last_reason` by
    # `describe_unreachable_wait`, so this falls back to the same read-only
    # inspect command the terminal-park causes use.
    if w.cause == UNREACHABLE_WAIT_CAUSE_OPEN_UNQUEUED_PREREQ:
        return f"coord drive-queue list --repo {repo}"
    if w.cause in _UNREACHABLE_WAIT_TERMINAL_PARK_CAUSES:
        return f"coord drive-queue list --repo {repo}"
    return (
        f"coord drive-queue remove {repo} {issue} && "
        f"coord drive-queue add {repo} {issue}"
    )


def format_coarse_duration(delta_seconds: float) -> str:
    """``42s`` / ``3h`` / ``5d`` — coarse, single-unit (#2133's ask).

    Shared by :func:`describe_unreachable_wait` and
    `coord.commands.drive_queue`'s own age renderings (imported from here
    rather than re-implemented) so "how long has this held" always reads
    the same shape everywhere it is shown.
    """
    if delta_seconds < 60:
        return f"{int(delta_seconds)}s"
    if delta_seconds < 3600:
        return f"{int(delta_seconds // 60)}m"
    if delta_seconds < 86400:
        return f"{int(delta_seconds // 3600)}h"
    return f"{int(delta_seconds // 86400)}d"


# #4216: the default window after which a `coord drive-queue note` record
# reads as stale (:func:`intervention_is_stale`) — six hours, this issue's
# own acceptance bar. A record overrides it per-call via `--stale-after`
# (`coord.state.set_drive_queue_intervention`'s `stale_after_seconds`),
# stored on the record itself rather than in `coordinator.yml`: this is a
# per-rescue judgment call ("how long should THIS fix be trusted without a
# follow-up"), not fleet topology.
INTERVENTION_DEFAULT_STALE_SECONDS = 6 * 3600


def intervention_is_stale(intervention: Mapping[str, Any] | None, now: float) -> bool:
    """True once *intervention*'s own ``at`` timestamp is older than its
    ``stale_after`` window (:data:`INTERVENTION_DEFAULT_STALE_SECONDS` when
    the record didn't override it).

    ``False`` for ``None`` (no record at all) or a record whose ``at`` is
    missing/unparseable — nothing to measure staleness against, so this
    reads as fresh rather than guessing stale.
    """
    if not intervention:
        return False
    at = intervention.get("at")
    if not isinstance(at, (int, float)):
        return False
    stale_after = intervention.get("stale_after")
    if not isinstance(stale_after, (int, float)) or stale_after <= 0:
        stale_after = INTERVENTION_DEFAULT_STALE_SECONDS
    return (now - at) > stale_after


def format_intervention_reason(
    intervention: Mapping[str, Any] | None, now: float,
) -> str | None:
    """The row's displayed reason while a `coord drive-queue note` record is
    active, or ``None`` when there is none to show (#4216).

    `coord drive-queue list`'s CLI rendering and `coord/serve_app.py`'s
    `/board`/`/drive-queue` projections (which is how coord-tui and the
    dashboard see it) both call this SAME function rather than each
    composing their own sentence from the raw record — #2096/#2085's "one
    question, one answer": the question here is "what should this held row
    say right now".

    ``held: <by> — <did>; next: <next>``, plus the SHA when one was given,
    ordinarily. Once the record is older than its own staleness window
    (:func:`intervention_is_stale`) the sentence is prefixed ``STALE`` and
    says how long ago it was recorded — the same #2133 rationale
    (`reason_at`) applied to a tick's own `last_reason`: a stale
    observation must say so rather than silently keep reading as current.
    """
    if not intervention:
        return None
    by = str(intervention.get("by") or "operator")
    did = str(intervention.get("did") or "")
    next_step = str(intervention.get("next") or "")
    sha = intervention.get("sha")
    text = f"held: {by} — {did}; next: {next_step}"
    if sha:
        text = f"{text} (sha {sha})"
    if intervention_is_stale(intervention, now):
        age = format_coarse_duration(max(0.0, now - float(intervention["at"])))
        text = f"STALE {text} (recorded {age} ago — may no longer hold)"
    return text


def fresh_interventions(
    interventions: Mapping[str, Mapping[str, Any]], now: float | None,
) -> Mapping[str, Mapping[str, Any]]:
    """*interventions* with every entry :func:`intervention_is_stale` of
    *now* dropped.

    Both callers that build a dep-keyed intervention map for
    `_resolve_prereqs`/`diagnose_blocked_after` — `plan_tick`'s
    `effective_interventions` and `coord.commands.drive_queue`'s
    `dep_interventions` — run this before handing the map through, so a
    dependent's "held by ..." verdict (and the `unsatisfiable=False` it
    drives in `diagnose_blocked_after`/`_reconcile_blocked_after`) can never
    outlive the SAME record `format_intervention_reason` already renders
    ``STALE`` on the held row itself. Without this a month-old record kept
    both deferring the dependent forever and disagreeing with the row it
    names, the opposite of what the staleness window exists to do.

    ``now is None`` (a pure-logic caller with no clock) returns
    *interventions* unfiltered — nothing to measure staleness against, same
    posture :func:`intervention_is_stale` itself takes for an unparseable
    record.
    """
    if now is None:
        return interventions
    return {
        key: rec
        for key, rec in interventions.items()
        if not intervention_is_stale(rec, now)
    }


# ── #4217 out-of-band rescue detection + auto-resume (board truth 2/3) ──────
#
# Builds directly on #4216's `intervention_json` storage/rendering above: a
# `blocked` row whose branch moves to a commit no coord leg pushed gets the
# SAME record a human's `coord drive-queue note` would write, just authored
# by the sweep itself rather than an operator — see `RESCUE_INTERVENTION_BY`/
# `describe_out_of_band_push` below. A row that is *already* `blocked` on the
# #2972 fix-round ceiling, or carries a non-stale intervention of either
# kind, and whose rescued head's PR checks read CI-green, gets its Test/
# Review verdicts reset instead of needing an operator's `remove && add` —
# see :func:`is_rescue_resume_eligible` and
# `coord.reconcile.reconcile_rescued_blocked_rows` (the live-I/O side; this
# module stays pure).

#: The `by` this sweep stamps on an auto-detected rescue record — distinct
#: from any human `--by` an operator's own `coord drive-queue note` would
#: supply, so `coord drive-queue list`'s "held by ..." text stays honest
#: about who actually recorded it.
RESCUE_INTERVENTION_BY = "coord (auto-detected)"

#: The `next` text stamped alongside an auto-detected rescue — the sweep's
#: own plan (wait for CI, then dispatch Test/Review itself), not an
#: operator's.
RESCUE_INTERVENTION_NEXT = (
    "auto-resume once CI is green on the new head — Test, then review; "
    "no operator action needed unless it reblocks"
)


def describe_out_of_band_push(sha: str) -> str:
    """The `did` text for an auto-detected rescue at *sha* (#4217).

    One function so `coord.reconcile.reconcile_rescued_blocked_rows`'s
    detection and any future reader of the record agree on the exact
    wording — #2096, "one question, one answer".
    """
    return f"out-of-band push {sha}"


def is_rescue_resume_eligible(
    state: str | None,
    last_reason: str | None,
    intervention: Mapping[str, Any] | None,
    *,
    now: float,
) -> bool:
    """Is this `blocked` row a candidate for #4217's auto-resume sweep?

    `True` only for `state == STATE_BLOCKED` AND (the #2972 fix-round
    ceiling — :func:`is_fix_round_ceiling_reason` — OR a non-stale #4216
    intervention record — :func:`intervention_is_stale` — whether that
    record is human-authored or this same sweep's own). A `blocked` cause
    with neither a ceiling reason nor ANY intervention record (#1844/#2019/
    #3522/#4133/#4177, or a plain unconfirmed gate block) is left alone —
    #2230's own gate-based resume already owns those, and widening this
    sweep to them would relaunch a row for a reason the ceiling/held shape
    was never meant to cover. This does NOT, by itself, guarantee one of
    those other causes stays ineligible forever: `coord.reconcile.
    reconcile_rescued_blocked_rows`'s own detection writes a fresh #4216
    record for ANY blocked row whose branch moves (not only a ceiling/held
    one), and that record alone makes this predicate return `True` on the
    very next check — i.e. a plain-blocked row (e.g. "no capable machine")
    whose branch gets pushed to and reads CI-green WILL get auto-resumed
    too, via the record the detection half of that same sweep just wrote.
    """
    if state != STATE_BLOCKED:
        return False
    if is_fix_round_ceiling_reason(last_reason):
        return True
    return intervention is not None and not intervention_is_stale(intervention, now)


def is_unreachable_wait(
    entry: QueueEntry,
    *,
    min_deferrals: int = UNREACHABLE_WAIT_MIN_DEFERRALS,
) -> bool:
    """Is *entry* wedged AND past the ledger-only grace window?

    :func:`is_unreachable_wait_shape` plus the `min_deferrals` grace window
    described on :data:`UNREACHABLE_WAIT_MIN_DEFERRALS` — what the read-only
    diagnostics flag, where the ledger is the only evidence available.

    The window applies to the never-dispatched shape, and (#4480) to the
    `waiting`-state open-unqueued-prereq shape, regardless of `attempts` for
    the latter: a dependent can easily have prior work legs on its OWN
    issue (from before it ever chained `--after` this dep) and still have
    just started deferring on this particular edge, so `attempts > 0` is no
    signal at all for how long THIS wait has been going on. For the
    dispatch-failure shape, exhausting the retry budget IS the grace period
    — there is no next attempt left to wait out.
    """
    if not is_unreachable_wait_shape(entry):
        return False
    if entry.state == STATE_WAITING:
        return entry.deferrals > min_deferrals
    if entry.attempts == 0:
        return entry.deferrals > min_deferrals
    return True


def detect_unreachable_waits(
    entries: Iterable[QueueEntry],
    *,
    min_deferrals: int = UNREACHABLE_WAIT_MIN_DEFERRALS,
) -> list[UnreachableWait]:
    """Entries sitting in the #2944 guaranteed-false wait.

    See :func:`is_unreachable_wait` for the predicate.

    Pure and cheap (a predicate over already-loaded rows, no clock, no I/O),
    so the same function backs both `coord drive-queue status`'s `alert:`
    line (`coord.commands.drive_queue._queue_alert`) and the `coord doctor`
    WARN (`coord.health.checks.wedged_drive_queue`) — one definition of
    "wedged", not two that could drift apart.
    """
    entries = list(entries)
    dependents_of: dict[str, int] = {}
    for e in entries:
        for dep in e.after:
            dependents_of[dep] = dependents_of.get(dep, 0) + 1

    waits: list[UnreachableWait] = []
    for e in entries:
        if not is_unreachable_wait(e, min_deferrals=min_deferrals):
            continue
        waits.append(
            UnreachableWait(
                key=e.key,
                state=e.state,
                deferrals=e.deferrals,
                last_reason=e.last_reason,
                dependents=dependents_of.get(e.key, 0),
                cause=classify_unreachable_wait_cause(e),
                reason_at=e.reason_at,
            )
        )
    return waits


def describe_unreachable_wait(w: UnreachableWait, *, now: float | None = None) -> str:
    """Render one :class:`UnreachableWait` — the entry, its cause (#3983),
    how long it has sat this way, and (#2978) its dependent count when
    non-zero, naming WHY those dependents need no remedy of their own (they
    self-heal on #2756 the moment the root clears, so a reader must not
    read this as "fix these too").

    *now* is the caller's wall clock: omitted (the default), the age clause
    is left out rather than guessed — the same degrade `_reason_age_suffix`
    uses for a row with no `reason_at` at all. Every live caller has a
    clock available (`time.time()` for the CLI/notifier, `ctx.now` for the
    health probe) and is expected to pass it; only a clockless test exercises
    the bare form.

    One rendering, shared by :func:`unreachable_wait_alert` (the `coord
    drive-queue status` `alert:` line), `coord doctor`'s WARN sample
    (:mod:`coord.health.checks.wedged_drive_queue`) and (#3983)
    :mod:`coord.notifier.collect`'s own per-root ``HaltedDrive`` reason —
    so the CLI, the health probe and the pager phrase the identical finding
    identically rather than drifting apart (#2096).
    """
    age = ""
    if now is not None and w.reason_at is not None:
        age = f", stuck {format_coarse_duration(max(0.0, now - w.reason_at))}"
    cause_label = _UNREACHABLE_WAIT_CAUSE_LABEL.get(w.cause, w.cause or "unknown cause")
    base = f"{w.key} ({w.state}, {cause_label}, {w.deferrals} deferrals{age})"
    notes: list[str] = []
    # #4480: name BOTH issues — `w.key` above is the dependent, and
    # `w.last_reason` is `_resolve_prereqs`'s own text ("waiting on {dep}
    # (open, not queued)"), which already names the pre-req. Quoted
    # verbatim rather than re-parsed out of it, so this can never disagree
    # with the row's own recorded reason.
    if w.cause == UNREACHABLE_WAIT_CAUSE_OPEN_UNQUEUED_PREREQ and w.last_reason:
        notes.append(w.last_reason)
    manual_note = _UNREACHABLE_WAIT_CAUSE_MANUAL_NOTE.get(w.cause)
    if manual_note:
        notes.append(manual_note)
    if w.dependents:
        plural = "y" if w.dependents == 1 else "ies"
        notes.append(
            f"{w.dependents} dependent entr{plural} chained behind it will "
            "self-heal automatically once this clears (#2756), no remedy "
            "needed on them"
        )
    if notes:
        base += " — " + "; ".join(notes)
    return base


def unreachable_wait_alert(
    waits: Sequence[UnreachableWait], *, now: float | None = None
) -> QueueAlert:
    """The queue-level record #2944's predicate raises, in :func:`_hold_alert`'s
    shape — a message naming the entry (or entries), the evidence that
    qualified it, and the remedy that actually clears it.

    #3983: the remedy is picked PER ENTRY by :func:`unreachable_wait_remedy_command`
    — never the blanket ``remove`` + ``add`` for a needs-decomposition/
    premise-refusal/upstream-gap park, each of which the row's own
    last_reason already asserts no relaunch can resolve (see that
    function's docstring). The top-level ``command`` field mirrors the
    single entry's remedy when there is exactly one; with several entries
    of possibly different causes there is no one command that is safe for
    all of them, so it falls back to the same read-only ``coord
    drive-queue list`` #3016's ``merge_gate_remedy_command`` falls back to
    — the per-entry remedy is still named in ``details`` and inline in
    ``reason`` via :func:`describe_unreachable_wait`.

    Named INLINE in ``reason`` (not only in ``command``, which
    ``drive-queue status``'s plain-text rendering never echoes — only its
    ``gate_readings``/``details`` lines are printed) so the remedy is visible
    wherever this alert's ``reason`` is, not just to a caller that also reads
    the structured field.

    #2978: each name also carries its `dependents` count when non-zero — the
    entries chained behind a flagged root never appear in `waits` (see
    `detect_unreachable_waits`), so without this an operator has no way to
    know a fix to the one row named here will also resolve N others they
    never see mentioned. Explicitly says those dependents need no remedy of
    their own, since #2944's original wording ("for each entry named above")
    read, on a real incident, as an instruction to `remove`+`add` entries
    that were never named — but easy to mis-generalize to "the dependents
    too" by an operator who does not already know #2756 self-heals them.
    """
    names = ", ".join(describe_unreachable_wait(w, now=now) for w in waits[:5])
    more = ", ..." if len(waits) > 5 else ""
    plural = len(waits) != 1
    if len(waits) == 1:
        command = unreachable_wait_remedy_command(waits[0])
    elif waits and all(
        w.cause not in _UNREACHABLE_WAIT_TERMINAL_PARK_CAUSES for w in waits
    ):
        command = (
            "coord drive-queue remove <repo> <issue> && "
            "coord drive-queue add <repo> <issue> — for each ROOT entry "
            "named above; any dependents chained behind it self-heal on "
            "their own (#2756)"
        )
    else:
        command = "coord drive-queue list  # remedy differs per entry — see above"
    return QueueAlert(
        reason=(
            f"{len(waits)} queue entr{'ies' if plural else 'y'} stuck in a "
            "guaranteed-false wait — blocked/parked with no branch/PR/"
            "merge-queue row any sweep could ever act on (never dispatched, "
            "or every dispatch attempt died before creating an assignment); "
            f"no sweep can ever clear this on its own: {names}{more}. Fix "
            "is named per entry above — a needs-decomposition/"
            "premise-refusal/upstream-gap park is NEVER cleared by `remove`"
            "+`add`, only an ordinary never-dispatched/dispatch-failure root is."
        ),
        details=tuple(
            f"{w.key}: {w.state}, cause={w.cause}, {w.deferrals} deferrals, "
            f"dependents={w.dependents}, last_reason={w.last_reason!r}, "
            f"fix={unreachable_wait_remedy_command(w)}"
            for w in waits
        ),
        command=command,
    )


def _reconcile_blocked_after(
    entry: QueueEntry,
    board: BoardView,
    states: Mapping[str, str],
    cycle_keys: Mapping[str, str],
    live_prereq_terminal: Mapping[str, bool] | None = None,
    dep_reasons: Mapping[str, str] | None = None,
    prereq_truth: Mapping[str, "EntryTruth"] | None = None,
    dep_interventions: Mapping[str, Mapping[str, Any]] | None = None,
    tranche_members: Mapping[str, str] | None = None,
    ride_along_members: Mapping[str, str] | None = None,
) -> Reconcile | None:
    """#2362: resume a `blocked` entry whose ONLY cause was an unsatisfiable
    `after=` pre-req, once every named pre-req has since landed. Gated on
    `entry.last_reason` naming EXACTLY that unsatisfiable verdict
    (:func:`_is_unsatisfiable_prereq_reason`) — the one and only shape the
    waiting walk's own `verdict.unsatisfiable` branch writes `STATE_BLOCKED`
    for, so that text is always trustworthy evidence for `blocked`. A
    `parked` row has no equivalent guarantee (nothing ever writes
    `STATE_PARKED` for an `after=` cause — see :func:`_reconcile_parked_
    after` for the `parked` sibling this module's `plan_tick` calls
    instead, from the `STATE_PARKED` branch, which cannot reuse this text
    gate and checks the live board directly). #2756: ALSO resume
    it the moment the specific unsatisfiable condition clears
    even while OTHER named pre-reqs remain merely in flight — the entry
    returns to `waiting`, where step 4's ordinary deferral machinery takes
    over and produces a live, accurate reason instead of the frozen,
    now-false one this row was blocked with.

    `_resolve_prereqs` (called from step 4's launch walk) blocks a `waiting`
    entry the instant one of its pre-reqs is itself `blocked`/`failed`, OR
    (#2602) unknown to the cached board — correctly, since waiting forever
    on a dead or stale-cached pre-req is the silent-stall failure mode that
    check exists to prevent. But once blocked, the entry is terminal for
    dispatch (:data:`TERMINAL_QUEUE_STATES`) and drops out of step 4
    entirely — nothing calls `_resolve_prereqs` for it again, so even after
    the pre-req itself reaches `done` the entry stays `blocked` forever with
    a now-stale reason. This closes that gap by giving `blocked` entries the
    SAME re-check `_reconcile_blocked` gives a merge-gate block, scoped to
    the `after=` cause specifically.

    Returns ``None`` — nothing to report, nothing to write — unless ALL of:

    * *entry* declared a non-empty ``after=`` (nothing to re-derive
      otherwise);
    * *entry*'s own ``last_reason`` IS one of `_resolve_prereqs`'s two
      unsatisfiable verdict shapes (:func:`_is_unsatisfiable_prereq_reason`:
      "it will never satisfy", or #2602's "not queued, not merged and not
      open on the board") — never a permanent block
      (:func:`is_permanent_block_reason`: #1844's guard refusal or #2019's
      dead end), a dispatch-time failure, or any other cause. This is the
      guard against the false-resume the issue explicitly warns against: an
      entry that merely HAS an `after=` list but was blocked for an unrelated
      reason must be left exactly as `_reconcile_blocked` would leave it;
    * re-deriving the verdict fresh against the CURRENT board — via
      :func:`diagnose_blocked_after`, the SAME function #2183's `coord
      drive-queue list`/`status` rendering already uses, so this can never
      disagree with what an operator is shown — is NOT unsatisfiable
      (:attr:`BlockedAfterDiagnosis.unsatisfiable`). That covers two cases,
      both a legitimate resume back to `waiting`: every named pre-req now
      reads `facts.landed` (OR *live_prereq_terminal* confirms it live, OR
      the dep's own queue row already reads `STATE_DONE`, #2715) — the
      original #2362 case — AND #2756's partial case, where the SPECIFIC
      dep that made the verdict unsatisfiable has cleared while other named
      pre-reqs are still merely queued/open/in-flight. A verdict that is
      STILL unsatisfiable — a (possibly different) dep still `blocked`/
      `failed`, still unknown to the board, or a genuine dependency cycle
      (:data:`_UNSATISFIABLE_PREREQ_MARKER` never matches a cycle verdict,
      and `_resolve_prereqs` marks cycles unsatisfiable too, so this check
      naturally declines to resume one — no re-check can ever undo a cycle)
      — leaves the entry blocked.

    *live_prereq_terminal* (#2602) is threaded straight through to
    :func:`diagnose_blocked_after` / :func:`_resolve_prereqs` — see their
    docstrings. This is what actually closes the "not queued, not merged and
    not open" shape: without it, that verdict has no way to distinguish a
    genuinely bogus pre-req from one that merely left the queue faster than
    the cached board could record it, so a fresh `diagnose_blocked_after`
    call with no live evidence reaches the identical stale verdict and this
    function correctly declines to resume. Absent (no live check ran this
    tick) is exactly the pre-#2602 behaviour for this shape — a blocked entry
    that never CACHE-resolves needs an operator `remove` + `add`, same as
    always.

    *prereq_truth* (#3934) is threaded straight through to
    :func:`diagnose_blocked_after` / :func:`_resolve_prereqs` the same way —
    a dep's live `mark_done` truth resumes this row exactly like
    *live_prereq_terminal* already does, without waiting on the dep's own
    queue row to repaint itself.

    *tranche_members* (#4227) is threaded through the same way, and
    resumes this row for a different reason: a dep a tranche row has
    claimed is still in flight, so an "it will never satisfy"/"not queued,
    not merged and not open" block naming it was never true. The resume
    lands the row back in `waiting` with #2756's live reason — the tranche
    deferral itself — rather than leaving it terminal behind a tranche
    that is going to close that dep.

    *ride_along_members* (#4243 part 7) is threaded through the same way,
    for the identical reason when the dep is riding (or anchoring) an
    in-flight ride-along bundle instead of a tranche row.

    On resume: `state` flips to `waiting`, `attempts` resets to 0 (a fresh
    start, exactly like #2230's gate-cleared resume — nothing about being
    blocked on a now-landed pre-req should cost this entry its launch
    budget), and `resumes` increments for the SAME `coord drive-queue
    list`/`status` "resumes=N/MAX" display #2230 already renders — though,
    unlike a merge-gate reading, "landed" cannot un-land, so this path does
    not gate on :data:`MAX_BLOCKED_RESUMES`: there is no oscillation risk to
    cap.

    #4310: the `diagnosis.dependency_reason` branch below — a *different*
    named pre-req merely still queued/running, never itself `blocked`/
    `failed` — does NOT spend a resume at all, unlike the `facts.landed`
    branch above it. `resumes`/:data:`MAX_BLOCKED_RESUMES` exists to bound
    an entry that keeps RE-BLOCKING, i.e. a real oscillation risk; a row
    whose current pre-req graph is simply healthy and in flight was never
    at risk of oscillating — it will resume again next tick on the same
    live reading, and the tick after that, for as long as it takes the
    graph to actually clear, however many times that takes. Spending a
    resume here only pollutes the SAME counter `_reconcile_blocked`/
    `_reconcile_blocked_test_routing`/`_reconcile_blocked_credential_
    routing` check against their OWN, unrelated dispatch-failure causes —
    the claude-coordinator#4310 incident: a chain of several DIFFERENT
    pre-reqs each hitting their own fix-round ceiling in turn burned this
    row's resume budget past :data:`MAX_BLOCKED_RESUMES` purely from
    healthy pre-req churn, none of it this row's own failure, with nothing
    left once an unrelated cause of its own needed the budget. The
    `facts.landed` branch still spends one: a fully-satisfied `after=`
    graph hands the row straight back into real dispatch eligibility, the
    same "give it another real shot" event #2230's own gate-clear resume
    already counts.
    """
    if not entry.after:
        return None
    if is_permanent_block_reason(entry.last_reason):
        return None
    if not _is_unsatisfiable_prereq_reason(entry.last_reason):
        return None
    diagnosis = diagnose_blocked_after(
        entry, board, states, cycle_keys, live_prereq_terminal, dep_reasons,
        prereq_truth, dep_interventions, tranche_members, ride_along_members,
    )
    if diagnosis.unsatisfiable:
        return None
    updates: dict[str, Any] = {"state": STATE_WAITING, "attempts": 0}
    if diagnosis.dependency_reason:
        # #2756/#4310: the verdict is no longer unsatisfiable, but not
        # every named pre-req has landed either — the specific dep that
        # made this row unsatisfiable has cleared while others are merely
        # still in flight. Resume to `waiting` with a live reason
        # describing what it is actually waiting on now, rather than the
        # frozen "will never satisfy" claim this row was blocked with —
        # and without spending a resume (see this function's #4310
        # docstring note above).
        reason = (
            f"{entry.key}'s unsatisfiable pre-req condition cleared — "
            f"resuming from {entry.state} to waiting on: "
            f"{diagnosis.dependency_reason} "
            "(#2756, #4310: no resume spent — every named pre-req is "
            "healthy, never this row's own failure)"
        )
    else:
        reason = (
            f"{entry.key}'s pre-req(s) ({', '.join(entry.after)}) now show "
            f"facts.landed — resuming from {entry.state} without an "
            "operator remove+add, attempt budget reset (#2362)"
        )
        updates["resumes"] = entry.resumes + 1
    updates["last_reason"] = reason
    return Reconcile(
        entry.key,
        "resumed",
        reason,
        occupies=False,
        updates=updates,
    )


def _reconcile_parked_after(
    entry: QueueEntry,
    facts: "IssueFacts",
    now: float | None,
    board: BoardView,
    states: Mapping[str, str],
    cycle_keys: Mapping[str, str],
    live_prereq_terminal: Mapping[str, bool] | None = None,
    dep_reasons: Mapping[str, str] | None = None,
    prereq_truth: Mapping[str, "EntryTruth"] | None = None,
    dep_interventions: Mapping[str, Mapping[str, Any]] | None = None,
    tranche_members: Mapping[str, str] | None = None,
    ride_along_members: Mapping[str, str] | None = None,
) -> Reconcile | None:
    """#4380: the `parked` sibling of :func:`_reconcile_blocked_after`, for
    the one causal class #2230's `blocked` resume and board-doctor's #3901
    sweep both miss — a `parked` row whose named `after=` pre-req(s) have
    ALL since landed, with no code path to notice on its own, so a human has
    to catch it (`coord drive-queue remove` + `add`, re-declaring the same
    edges) by hand.

    This CANNOT reuse `_reconcile_blocked_after`'s own text-matching guard
    (:func:`_is_unsatisfiable_prereq_reason`): that guard only recognises
    the ONE verdict shape the waiting walk's `verdict.unsatisfiable` branch
    writes, and that branch only ever writes `STATE_BLOCKED` — nothing in
    this module writes `STATE_PARKED` for an `after=` cause. Every real
    `STATE_PARKED` write comes from `_reconcile_running` (a Gate-A/size-
    triage-pending dispatch refusal, a standing policy/premise/needs-
    decomposition refusal, a pending/absent merge-gate CI reading, or a
    stale issue cache) or `coord.upstream_gaps._park_queue_row`, and EVERY
    one of those overwrites `last_reason` with its OWN park cause — so a
    text-match guard keyed to the unsatisfiable-`after=` marker can never
    fire for a real row. This checks the live board directly instead.

    Returns ``None`` unless ALL of:

    * *entry* declared a non-empty ``after=`` (nothing to re-derive
      otherwise);
    * *entry*'s `last_reason` is not one of the FIVE "no external verdict
      to poll for" park markers (:func:`is_policy_refusal_reason`/
      :func:`is_premise_refusal_reason`/:func:`is_needs_decomposition_
      reason`/:func:`is_upstream_gap_park_reason`/:func:`is_native_
      evidence_park_reason`) — those are standing refusals an operator must
      clear by hand regardless of what the `after=` graph now shows, the
      SAME posture `plan_tick`'s own parked pre-pass already gives them;
    * nor one of the two "pending external verdict" park markers
      (:func:`is_gate_a_refusal_reason`/:func:`is_size_triage_pending_
      reason`) — those rows resume only when the human Gate-A sign-off or
      the size-triage verdict lands, which `plan_tick`'s parked pre-pass
      polls for itself; a satisfied `after=` graph says nothing about
      either, and resuming on it would re-dispatch straight into the same
      pre-dispatch refusal every tick;
    * *facts* shows no live evidence of in-flight work for *entry*'s OWN
      issue that resuming to `waiting` (and re-dispatching a fresh `coord
      drive`) could clobber or duplicate: no active work-like assignment
      (`facts.active_work`), no completed-but-unmerged PR still owed Test/
      Review/Merge (`facts.work_done`), no pending or absent merge-gate CI
      reading (`facts.merge_ci_pending`/`merge_ci_absent`), and the cached
      board is not stale enough (:func:`_issue_cache_stale`) to trust a
      negative reading on any of those. Unlike the `blocked` shape (which
      `_resolve_prereqs` only ever marks PRE-dispatch — `verdict.
      unsatisfiable` is only ever reached before a launch), `STATE_PARKED`
      is reachable only AFTER at least one real `coord drive` launch
      (every write site above is inside `_reconcile_running`, or parks a
      row that was `running`), so a `parked` entry can legitimately have
      real, in-flight merge-queue progress that this check must never
      discard;
    * a fresh :func:`_resolve_prereqs` call against the CURRENT board reads
      ``satisfied`` — every named pre-req now ``facts.landed`` (or a live
      terminal/queue-row/truth signal says so, #4346's release-gating
      respected). Deliberately NOT merely "not unsatisfiable" the way
      `_reconcile_blocked_after`'s #2756 partial resume is: a `parked` row
      was never actually blocked on its `after=` graph to begin with, so
      there is no "cleared, but still unsatisfied" intermediate case to
      resume into here — only a FULLY satisfied graph is the equivalent of
      an operator's `remove` + `add` the issue's own fix asks for.

    On resume: `state` flips to `waiting`, `attempts` resets to 0, and
    `resumes` increments — the exact same reset `_reconcile_blocked_after`'s
    `facts.landed` branch gives `blocked` (#2230's "give it another real
    shot" accounting), since this is the identical positive event for a
    `parked` row instead.
    """
    if not entry.after:
        return None
    if (
        is_policy_refusal_reason(entry.last_reason)
        or is_premise_refusal_reason(entry.last_reason)
        or is_needs_decomposition_reason(entry.last_reason)
        or is_upstream_gap_park_reason(entry.last_reason)
        or is_native_evidence_park_reason(entry.last_reason)
        or is_gate_a_refusal_reason(entry.last_reason)
        or is_size_triage_pending_reason(entry.last_reason)
    ):
        return None
    if (
        facts.active_work
        or facts.work_done
        or facts.merge_ci_pending
        or facts.merge_ci_absent
        or _issue_cache_stale(facts, now)
    ):
        return None
    verdict = _resolve_prereqs(
        entry,
        board,
        states,
        cycle_keys,
        None,
        live_prereq_terminal,
        dep_reasons,
        prereq_truth,
        dep_interventions,
        tranche_members,
        ride_along_members,
    )
    if not verdict.satisfied:
        return None
    reason = (
        f"{entry.key}'s pre-req(s) ({', '.join(entry.after)}) now show "
        "facts.landed — resuming from parked without an operator "
        "remove+add, attempt budget reset (#4380)"
    )
    return Reconcile(
        entry.key,
        "resumed",
        reason,
        occupies=False,
        updates={
            "state": STATE_WAITING,
            "attempts": 0,
            "resumes": entry.resumes + 1,
            "last_reason": reason,
        },
    )


# ── reconciliation ───────────────────────────────────────────────────────────


def _startup_age(entry: QueueEntry, now: float | None) -> float | None:
    """Seconds since *entry*'s drive was launched, or ``None`` when unknowable.

    ``None`` — meaning "no startup grace applies" — for three distinct cases,
    all of which must degrade to the pre-#1794 behaviour rather than to an
    entry that can never be retried:

    * the caller passed no clock (``now is None``): a pure-logic caller that
      does not care about the window, e.g. a test pinning pre-req resolution;
    * the row has no ``launched_at``: a row written before DQ-1 shipped the
      column, or one a human flipped to ``running`` by hand;
    * the stamp is in the FUTURE (negative age): a clock that jumped backwards
      must not be able to pin an entry inside the grace window indefinitely.
    """
    if now is None or entry.launched_at is None:
        return None
    age = now - entry.launched_at
    return age if age >= 0.0 else None


def _park_reading_age(entry: QueueEntry, now: float | None) -> float | None:
    """Seconds since *entry*'s park reason was written, or ``None`` when
    unknowable (#2158).

    ``reason_at`` is #2133's capture stamp, written by
    ``coord.state._update_drive_queue_entry_local`` on every ``last_reason``
    write — so for a ``parked`` entry, which by construction gets no further
    writes while the gate stays shut, it is exactly the moment the park was
    recorded.

    ``None`` for the same three cases :func:`_startup_age` returns ``None``
    for, and for the same reason — an unmeasurable age must degrade to
    today's behaviour (hold the park), never to a park that expires by
    accident: no clock was passed, the row predates the ``reason_at``
    migration (or its ``last_reason`` is still ``''``), or the stamp is in the
    future because a clock jumped backwards.
    """
    if now is None or entry.reason_at is None:
        return None
    age = now - entry.reason_at
    return age if age >= 0.0 else None


def _park_reading_expired(
    entry: QueueEntry, facts: IssueFacts, now: float | None
) -> float | None:
    """The park's age when its CI reading has BOTH gone stale and no way to
    refresh itself, else ``None`` (#2158).

    Two conditions, both required:

    * ``not facts.merge_ci_pending_live`` — the reading came only from the raw
      ``merge_queue`` row's persisted ``error``, which no read path rewrites.
      A live ``merge_plan`` reason re-derives itself on every board build and
      is therefore never stale; it is held with no ceiling.
    * the reading is older than :data:`PARK_STALE_SECONDS`.

    Returns the age (not a bare bool) so the caller can put the real number in
    the resume reason — same convention as :func:`_startup_cooldown`.
    """
    if not facts.merge_ci_pending or facts.merge_ci_pending_live:
        return None
    age = _park_reading_age(entry, now)
    if age is None or age < PARK_STALE_SECONDS:
        return None
    return age


def _startup_cooldown(
    entry: QueueEntry, now: float | None, grace_seconds: float
) -> float | None:
    """The entry's age when it is still inside the startup window, else ``None``.

    The age is returned (rather than a bare bool) so every caller can put the
    real number in its reason string — a journal line that says "launched 41s
    ago" is diagnosable; one that says "still starting" is not.
    """
    age = _startup_age(entry, now)
    if age is None or age >= grace_seconds:
        return None
    return age


def _dispatch_produced_nothing(entry: QueueEntry, facts: IssueFacts) -> bool:
    """#2273: did *entry*'s most recent launch ever get as far as creating a
    board-visible assignment?

    Compares ``facts.last_dispatched_at`` — the newest ``dispatched_at``
    across every assignment ``build_board_view`` has ever seen for this
    issue, whatever a PRIOR launch dispatched — against ``entry.launched_at``,
    which a `retry` reconcile does NOT clear (see `_reconcile_running`'s
    `retry`/`exhausted` branches), so it still names the launch that just
    died. ``True`` only when nothing was dispatched on or after that moment:
    the drive died somewhere before or during `coord assign` itself, never
    creating the row the rest of the fleet's machinery (merge, review, CI)
    would otherwise have consumed — the "assignment_id IS NULL" signal the
    issue names, read off data `build_board_view` already collects.

    ``False`` — never treated as evidence of a pure dispatch-layer failure —
    for a row with no `launched_at` at all (nothing to scope the comparison
    against), for `facts.known is False` (the board has never heard of this
    issue at all — absence of evidence about the ISSUE is not evidence about
    the DISPATCH, and guessing would be exactly the "worse than nothing"
    sweep #2230's own docstring warns a naive re-check would be), and for the
    common case, a launch that dispatched fine and died at a LATER stage
    (test, review, merge): that failure has real board state behind it,
    which is exactly what `RETRY_BACKOFF_SECONDS` alone already paces.
    """
    if entry.launched_at is None:
        return False
    if not facts.known:
        return False
    if facts.last_dispatched_at is None:
        return True
    return facts.last_dispatched_at < entry.launched_at


def _is_merge_gate_block_reason(reason: str | None) -> bool:
    """#2424: does *reason* already name a merge-gate block — a death whose
    real cause is a LATER stage (merge), not a dispatch-layer failure?

    `_dispatch_produced_nothing`'s own comparison (``facts.last_dispatched_at
    < entry.launched_at``) goes stale specifically for a relaunch whose only
    job is retrying the Merge stage: by design, that relaunch dispatches no
    new assignment (there is nothing left to dispatch — Work/Test/Review
    already completed), so the comparison reads exactly like a genuine
    dispatch failure even though three real assignments did real work. This
    is the textual escape hatch for that case: when *reason* itself already
    names a merge-gate block, the generic "#2273 no assignment was ever
    created" note must not be layered on top of it — see
    claude-coordinator#2405 (stale smoke verdict) and coord-web#2 (red CI),
    both live escalations where the dispatch-note actively misdirected an
    operator toward `drive-queue remove && add` (a wasted Work/Test/Review
    cycle) instead of the real one-line fix (`coord merge --revalidate`, or
    fixing the failing CI check).

    Five shapes, all written by `coord/drive.py`'s own merge-stage decision
    functions — none of them a "no assignment created" signal:

    * `_die`'s exhausted-merge-attempts wording ("merge attempted N times
      without landing") — `coord assign` succeeded and Work/Test/Review all
      completed; the LOOP inside a single drive session that kept retrying
      `coord merge --only` simply ran out of its own attempt budget
      (#1505/#2078).
    * `is_stale_smoke_reason` — the #1479 staleness race: the merge base
      moved out from under a still-valid smoke verdict.
    * "checks failed" — `coord.merge_queue`'s own `checks_failed` prose
      (``f"checks failed: {summary}"``): red CI on a PR that was dispatched,
      built, and reviewed fine.
    * `_escalate_merge`'s own gate-divergence/terminal-status wording
      ("smoke_required —" / "review_required —" / "merge_status=...") — the
      #1505/#1526 immediate-escalation path, which already recorded its own
      accurate `coord escalate record` before this drive exited.
    * `is_ci_absent_reason` — #3254's `checks_absent` immediate-die wording
      (``f"{state.merge_reason} — push a new commit; this gate cannot clear
      on retry (#3254)..."``, `coord/drive.py`'s `_decide_merge`). Like the
      four siblings above it is a clean, evidenced merge-gate refusal, not a
      dispatch failure — and unlike them it is *provably unretryable* rather
      than merely still-in-flight, which is exactly why `_decide_merge` dies
      immediately instead of looping. `is_ci_absent_reason` itself is a
      strict ``str.startswith`` check against `coord.merge_queue`'s
      ``CI_ABSENT_PREFIX`` (``"CI never ran:"``) — true of the bare
      `state.merge_reason`, but *this* function is handed the fully wrapped
      `own_reason` (``f"drive exited for {ident} (exit_code=...): {message}"``
      — see `_drive_exit_summary`), where that prefix sits mid-string, not
      at position 0. So this checks for `CI_ABSENT_PREFIX` as a *substring*
      instead, the same way every other shape above is matched (``"merge
      attempted"``, ``"checks failed"``, ...) rather than re-using
      `is_ci_absent_reason` directly against text it was never built to
      classify.
    """
    if not reason:
        return False
    lowered = reason.lower()
    if "merge attempted" in lowered:
        return True
    if is_stale_smoke_reason(reason):
        return True
    if "checks failed" in lowered:
        return True
    if "smoke_required —" in lowered or "review_required —" in lowered:
        return True
    if "merge_status=" in lowered:
        return True
    return CI_ABSENT_PREFIX.lower() in lowered


def merge_plan_inspect_command(repo: str) -> str:
    """The read-only ``coord merge --plan`` fallback (#3016) — safe to
    propose whenever no specific, blind-runnable remedy is known, because it
    never mutates anything. Used both as :func:`merge_gate_remedy_command`'s
    own fallback and directly by callers escalating a #2806 ``gate_unreadable``
    outcome, whose reason text already says "the next tick re-probes" — the
    destructive `remove && add` requeue would directly contradict that.
    """
    return f"coord merge --plan --repo {repo}"


def merge_gate_remedy_command(reason: str | None, repo: str, issue: int) -> str:
    """The gate-specific one-line fix for a `_is_merge_gate_block_reason`
    block (#3016) — never the blanket ``drive-queue remove && add`` requeue
    a synthetic escalation writer would otherwise reach for by default.

    A requeue is not merely useless for a merge-gate block, it is actively
    destructive: it discards a completed Work/Test/Review cycle to re-run it
    from scratch, when the real fix is a single, targeted merge-lane command
    — exactly the misdirection `_is_merge_gate_block_reason`'s own docstring
    already names two live escalations (claude-coordinator#2405, coord-web#2)
    as having produced, and #2424 only fixed on the prose (``reason``) side,
    leaving this — the field a one-click "Run proposed fix" menu actually
    executes — untouched.

    Only the CI-stale / stale-but-passed-smoke shape has a remedy that is
    both KNOWN and SAFE to run blind: ``coord merge --revalidate --only
    <repo>#<issue>``, the exact command :func:`coord.merge_queue.
    ci_stale_reason`'s own prose already tells the operator to run (matched
    textually here — via :data:`coord.merge_queue.CI_STALE_PREFIX` and
    :func:`is_stale_smoke_reason` — rather than re-derived, so the two can
    never diverge on what "CI stale" means).

    Every other shape this matches — red CI (``checks failed``), a
    review/smoke gate divergence (``review_required —``/``smoke_required
    —``), an opaque terminal ``merge_status=``, or #3254's ``checks_absent``
    (no checks ever reported for the PR) — has no single command that is
    always both correct and safe to run without a human first reading the
    actual gate state (fixing a named CI check, recovering or re-running a
    review, deciding a UAT verdict, or — for ``checks_absent`` — pushing a
    fresh commit or confirming it is genuinely safe to force-merge). Guessing
    wrong there is worse than not guessing: the menu this feeds runs the
    command on one click. So every one of those falls back to the read-only
    inspect command instead — see #3016's design note ("a wrong
    'Recommended' is worse than no recommendation").

    Callers are expected to gate on :func:`_is_merge_gate_block_reason`
    first; called on a reason that ISN'T a merge-gate block at all, this
    still returns the safe inspect fallback rather than raising — there is
    no reason this text-matching helper needs to enforce that precondition
    itself when a wrong answer here is never destructive.
    """
    if reason and (
        CI_STALE_PREFIX.lower() in reason.lower() or is_stale_smoke_reason(reason)
    ):
        return f"coord merge --revalidate --only {entry_key(repo, issue)}"
    return merge_plan_inspect_command(repo)


def is_merge_gate_block_reason(reason: str | None) -> bool:
    """Public alias for :func:`_is_merge_gate_block_reason` (#3016).

    Same convention as ``is_empty_branch_death_reason``/
    ``is_unsatisfiable_prereq_reason``: the classifier is shared with the
    synthetic escalation writers in ``coord.commands.drive_queue``, so it
    gets a non-underscored name rather than a second copy of the text match.
    """
    return _is_merge_gate_block_reason(reason)


def is_merge_stage_death_reason(reason: str | None) -> bool:
    """#4332: does *reason* name EITHER of the two shapes
    `_reconcile_running`'s #2972 ceiling exemption treats as "nothing left
    to fix, the only open gate is merge/CI" — :func:`is_merge_gate_block_reason`
    (#3577's merge-attempted-N-times/stale-CI/gate-divergence shapes) OR
    :func:`_is_deadline_merge_only_exit_reason` (#4120's own-deadline exit
    with review approved and Test passed).

    ONE predicate for both callers that need this exact question answered
    — `_reconcile_running` here, and `coord.commands.drive_queue.
    _fetch_live_running_merge_gate`'s target filter — so they classify the
    same death the same way by construction, never by two text matches
    kept in sync by hand. Before this, the shell-level fetch filtered on
    `is_merge_gate_block_reason` alone, so a deadline-exit death (named
    only by the second shape) never got a live probe at all: the dying
    drive's own stale reading made the case for exemption, but nothing
    fresh ever confirmed it in production — the exact gap #4332 closes.
    """
    return is_merge_gate_block_reason(reason) or _is_deadline_merge_only_exit_reason(reason)


def _is_empty_branch_death_reason(reason: str | None) -> bool:
    """#2363: does *reason* name the "claimed success, wrote nothing"
    signature — an acceptance-author or plain work session that exited
    DONE/ADVISORY while its branch carried zero commits?

    Text-matched against the drive's own `drive_exited` reason, the same
    convention `is_ci_infra_reason`/`is_ci_flaky_reason`/
    `is_ci_unreadable_reason` in `coord.merge_queue` use to classify a CI
    status string — not marker-based like `is_permanent_block_reason`,
    because neither `_die` call site this recognizes embeds a dedicated
    marker; today nothing reads their reason text for anything but display.

    Two independent shapes, both required to include "no commits" so a
    death that merely MENTIONS one of the other words in passing does not
    false-positive:

    * the acceptance-author JIT-slice death (`coord/drive.py`'s
      `_decide_acceptance_author`, the ADVISORY and DONE zero-commit
      branches — both bounded-retry via #2334 before reaching this) —
      "acceptance author ... exited (ADVISORY|DONE) ... no commits".
    * the plain work-row death (`coord/drive.py`'s `_decide_advisory`) —
      "work ... exited ADVISORY ... no commits ... nothing was pushed".

    Deliberately does NOT match the sibling "work ... finished with no
    branch — nothing was pushed" reason (`coord/drive.py`'s `_decide`, the
    'done'-status-with-no-branch arm): that shape never reaches
    `branch_has_commits` at all, is not one of the two shapes the issue's
    acceptance criteria name, and has no recorded evidence of its own in
    `queue-block-log.jsonl` — folding it in unasked would be exactly the
    un-scoped widening #2230's own docstring warns a naive rule invites.

    #2334: also read by `_reconcile_running` to SUPPRESS the "no assignment
    was ever created for this run (#2273): likely an infrastructure/
    dispatch-layer failure" note — the same additive-note contradiction
    `_is_merge_gate_block_reason` already guards against for a merge-gate
    death. A `coord drive` that dies on exactly this reason DECLINED to
    dispatch anything further for a terminal, already-observed board row
    (#2334's own bounded in-session retry already spent its dispatch
    attempts before reaching it); it did not fail to dispatch.

    #2635: audited for the SAME per-run/per-entry confusion #2273's sibling
    classifier (`is_dispatch_failure_reason`) turned out to have, and found
    NOT vulnerable — deliberately, so `is_pre_dispatch_block_reason`'s
    caller does not also need a live re-check for this shape. The "no
    commits" verdict this matches comes from `Driver.branch_has_commits`, a
    LIVE `git fetch` + `rev-list` against the branch's actual current state
    at the moment the drive exited — not a cached timestamp comparison. A
    retry reuses the SAME deterministic branch name and checks it out at
    the remote tip (`agent.py`'s `setup_interactive_worktree`), so if an
    earlier attempt had pushed real commits, THIS check would have seen
    them and never produced this reason at all. There is no run/entry gap
    to close here the way there was for `is_dispatch_failure_reason`.
    """
    if not reason:
        return False
    lowered = reason.lower()
    if "no commits" not in lowered:
        return False
    if "acceptance author" in lowered and (
        "exited advisory" in lowered or "exited done" in lowered
    ):
        return True
    return "exited advisory" in lowered and "nothing was pushed" in lowered


def is_empty_branch_death_reason(reason: str | None) -> bool:
    """Public alias for :func:`_is_empty_branch_death_reason` (#2339).

    Same convention as ``is_permanent_block_reason`` /
    ``is_unsatisfiable_prereq_reason``: the classifier is shared with the
    ``add``-side preflight in ``coord.commands.drive_queue``, so it gets a
    non-underscored name rather than a second copy of the text match.
    """
    return _is_empty_branch_death_reason(reason)


def _is_dispatch_failure_reason(reason: str | None) -> bool:
    """#2273: does *reason* carry the "no assignment was ever created for
    this run" marker `_reconcile_running` stamps onto a `retry`/`exhausted`
    reason when :func:`_dispatch_produced_nothing` fires?

    Text-matched, same convention as :func:`_is_empty_branch_death_reason`
    just above — neither call site embeds a dedicated typed column, only
    prose in `last_reason`.
    """
    if not reason:
        return False
    return "no assignment was ever created for this run" in reason.lower()


def is_pre_dispatch_block_reason(reason: str | None) -> bool:
    """#2589: does *reason* name a `blocked` cause with NOTHING for #2230's
    merge-gate sweep to re-check?

    Two shapes, both pre-dispatch by construction:

    * :func:`is_empty_branch_death_reason` — a work row or JIT
      acceptance-author session that exited DONE/ADVISORY with zero commits
      on its branch. `coord drive` never dispatched anything further; there
      is no branch, no PR, no merge-queue row for `_blocked_gate_reading` to
      have ANY opinion about.
    * :func:`is_dispatch_failure_reason` — the drive died before `coord
      assign` ever created a board-visible assignment. Same story: nothing
      downstream of dispatch ever existed.

    This is the exact gap claude-coordinator#2589 reports: `_BLOCKED_GATE_NOTE`
    (in `coord.commands.drive_queue`) fires for ANY non-permanent, non-
    unsatisfiable-`after=` `blocked` cause — including these two, where
    `_reconcile_blocked`'s own `_blocked_gate_reading` returns `None` ("no
    evidence either way", per its docstring) EVERY tick, forever. The note
    then tells the operator #2230 "IS re-checked against the merge gate
    automatically" for a row that has no merge gate to check — the reverse
    of the truth. `coord.commands.drive_queue`'s `list` rendering uses this
    predicate to swap that note for a plain "needs a human" one instead.

    Not itself a check of *whether* the gate sweep has evidence right now
    (that is `_blocked_gate_reading`'s job, and it needs a live board this
    module's pure text classifiers deliberately do not require) — this is
    the cheaper, always-available approximation: a `last_reason` naming
    either shape could ever ONLY have reached `blocked` via dispatch-time
    failure, so there is nothing for a later tick to have learned since.

    #2635: that approximation is scoped to the RUN this `last_reason` was
    stamped for, never widen it to the ENTRY. `is_dispatch_failure_reason`
    in particular can be true on a retry whose OWN launch dispatched
    nothing purely because an earlier attempt's work was still in flight
    (claim detection doing its job) — a board assignment or a pushed branch
    from that earlier attempt is real, positive evidence #2230's sweep has
    something to act on, even though this text match alone cannot see it. A
    caller with a live board MUST check for that evidence before treating a
    `True` here as "terminal, no operator escape" — see
    `coord.commands.drive_queue._fetch_live_dispatch_evidence`, the only
    caller today. `is_empty_branch_death_reason` does not carry the same
    risk (see its own docstring) so this note is deliberately not repeated
    there.
    """
    return is_empty_branch_death_reason(reason) or is_dispatch_failure_reason(reason)


def is_dispatch_failure_reason(reason: str | None) -> bool:
    """Public alias for :func:`_is_dispatch_failure_reason` (#2589).

    Same convention as ``is_empty_branch_death_reason``: the classifier is
    shared with `coord.commands.drive_queue`'s `list` rendering, so it gets a
    non-underscored name rather than a second copy of the text match.

    #2635: text-matched against ONE run's exit reason, so a `True` here
    means "this launch dispatched nothing" — never "nothing was ever
    dispatched for this issue, across every attempt this entry has made".
    The two coincide for a genuinely-never-dispatched entry (the case this
    was built for) and diverge the moment a retry follows a real, earlier
    dispatch — see `is_pre_dispatch_block_reason`'s docstring and
    `coord.commands.drive_queue._fetch_live_dispatch_evidence` for the
    caller-side check that tells them apart.
    """
    return _is_dispatch_failure_reason(reason)


# ── don't relaunch over an already-fixed PR (#2377) ─────────────────────────
#
# The live incident: claude-coordinator#2283's drive-queue entry was `blocked`
# on exactly the #2363 empty-branch-death signature, and the decisions
# report's recommended remedy was a blind `coord drive-queue remove 2283 &&
# coord drive-queue add 2283` — blind to the fact that PR #2353 already
# carried the correctly re-authored work, merged into no branch yet but every
# CI check green. Relaunching would have, at best, wasted work re-authoring
# what already existed, at worst clobbered it mid-flight. See the two
# chokepoints the tick's escalation writer
# (`coord.commands.drive_queue._blocked_escalation_command`) funnels
# through via `existing_pr_relaunch_remedy`, and `coord drive-queue add`
# itself funnels through via `existing_pr_add_resume_note` (#4554) — `add`
# stopped refusing on this account; only the escalation message still
# recommends a human inspect or merge by hand instead of relaunching.


def conventional_branch_patterns(issue: int) -> list[str]:
    """The ``fnmatch`` glob(s) for *issue*'s conventional branch name(s)
    (#2377) — the two shapes this repo's own dispatch convention and
    `docs/ORACLE_LOOP.md` name, and deliberately ONLY these two (#2377 scopes
    a third naming scheme to "add one when one is actually observed to need
    it", not guessed ahead of time):

    * ``issue-<n>-*`` — a plain ``type=work`` dispatch's branch. Globbed
      because the suffix is a free-text, worker/dispatch-chosen slug (e.g.
      this very issue's own branch, ``issue-2377-drive-queue-reliability-
      a-blocked-entry``) that a caller checking a drive-queue row has no way
      to predict ahead of time.
    * ``test-author-ms-*-slice-<n>`` — an oracle-loop JIT acceptance-author
      slice (`coord/test_author.py`'s ``target_branch``). Globbed on the
      milestone number for the same reason: a blocked/failed QUEUE entry
      does not reliably carry which epic/milestone its issue belongs to
      without a live GitHub read of its own.
    """
    return [f"issue-{issue}-*", f"test-author-ms-*-slice-{issue}"]


@dataclass(frozen=True)
class ExistingPrMatch:
    """An OPEN PR found on one of *issue*'s conventional branch names
    (#2377), already resolved to a go/no-go CI verdict by the caller that
    built it — :func:`coord.commands.drive_queue._existing_pr_match`, the
    one place that owns the `gh pr list` + checks read this module stays
    pure of.

    *missing_gates* (#3539) is the subset of ``("review", "test")`` that
    `coord.gates.build_gate_report` — the SAME read `coord gates`/`coord
    merge` themselves use, never a second guess (#2096: one question, one
    answer) — reports as still required-but-not-ok for this PR's work
    chain. Empty by default so every pre-#3539 construction of this
    dataclass (every existing test that only ever set *all_green*) keeps
    reading as "fully gated" — i.e. byte-identical old behaviour — without
    being touched.
    """

    number: int
    branch: str
    url: str
    all_green: bool
    missing_gates: tuple[str, ...] = ()


def existing_pr_relaunch_remedy(
    repo: str, issue: int, match: "ExistingPrMatch | None"
) -> dict[str, str] | None:
    """#2377/#3539: the option a HUMAN reading an escalation message
    should take INSTEAD OF a blind ``remove && add`` relaunch — or ``None``
    when *match* is ``None`` (no PR on the conventional branch name(s),
    start fresh) OR when *match* is green but still carries unrecorded
    gates (#3539 — see below).

    #4554: `coord drive-queue add` itself no longer consults this function
    for whether to refuse — it never refuses on an existing PR's account
    any more (see :func:`existing_pr_add_resume_note`, its replacement for
    that call site). This function's OWN remaining caller is
    `coord.commands.drive_queue._blocked_escalation_command`, which still
    wants exactly this "what should a human do instead" framing for a
    `blocked`/`oscillating` row's escalation text, where refusing (or
    recommending a merge) IS the right advice to print. Kept and tested
    unchanged for that caller; do not widen it back into `add`'s own path.

    Three shapes:

    * **red / stale checks** — refuse; something else may already be
      mid-fixing that branch, and a fresh drive launched on top of it is
      exactly the "at best wasted work, at worst clobbering it mid-flight"
      risk #2377 opens with.
    * **green, but Test and/or Review never recorded** (#3539 — the
      quadraui#1109/PR#1253 incident: CI all green, yet `coord gates`
      showed both `review` and `test` BLOCKED, and the ``merge it instead``
      advice below was impossible — `coord merge --only` itself refused
      with ``enqueue blocked by review gate``). Refusing here would strand
      the entry with no way to ever collect the missing verdicts. Returning
      ``None`` lets the `add` proceed and the queue's own drive resume on
      the EXISTING branch — `decide()` only ever dispatches a fresh Work
      leg when ``state.work_aid`` is unset (see `coord/drive.py`), which it
      is not here, so this can only ever run the missing stage(s) (Test
      dispatch, Review dispatch) forward to merge, never restart Work.
    * **green and every gate already satisfied** — truly done: refuse and
      point at ``coord merge --only`` instead of relaunching a fresh drive
      over it. Merging is deliberately NOT done here — surfacing it (or
      refusing the relaunch) is enough; merging stays a `coord merge`
      decision.
    """
    if match is None:
        return None
    key = entry_key(repo, issue)
    if not match.all_green:
        return {
            "label": "Inspect existing PR",
            "command_or_action": merge_plan_inspect_command(repo),
            "what_happens": (
                f"PR #{match.number} ({match.branch}) already exists for "
                "this entry, but its checks are not all green — fix it "
                "forward (or confirm by hand it is truly dead) before "
                "relaunching a fresh drive over it."
            ),
        }
    if match.missing_gates:
        # #3539: deliberately no refusal dict — see the docstring's second
        # shape. Returning `None` here is the whole fix: it lets `add`
        # proceed instead of stranding the entry on an impossible "merge
        # it" when `coord merge --only` would itself refuse.
        return None
    return {
        "label": "Merge existing PR",
        "command_or_action": f"coord merge --only {key}",
        "what_happens": (
            f"PR #{match.number} ({match.branch}) already carries this "
            "work with every check green — merge it instead of "
            "relaunching a fresh drive over it."
        ),
    }


def existing_pr_add_resume_note(
    repo: str, issue: int, match: "ExistingPrMatch | None"
) -> str:
    """#4554: the INFORMATIONAL note ``coord drive-queue add`` echoes for
    *match* — never a refusal, unlike :func:`existing_pr_relaunch_remedy`
    right above, which stays exactly as it was for its one remaining
    caller, `coord.commands.drive_queue._blocked_escalation_command` (an
    escalation message read by a HUMAN, who is free to just inspect or
    merge by hand instead of re-adding).

    `add` itself must never refuse and leave the issue unowned: the
    quadraui#4102 and quadraui#4139 incidents were exactly `add` refusing a
    re-add — once on a red PR ("fix it forward"), once on a fully green one
    ("merge it instead") — which dropped the row entirely and left every
    dependent chained via `--after` waiting on a prerequisite nothing owned
    any more. `add` now always queues the row; this only describes what the
    NEXT dispatch will do with it, for the same reason #3539's resume note
    exists — so an operator watching the CLI output is not left guessing
    whether this just launched a brand-new Work leg over the existing PR.

    Only reached once the CALLER (`coord.commands.drive_queue.
    drive_queue_add`) has already confirmed the board carries a WORK_LIKE
    row for *repo*/*issue* — see :func:`existing_pr_add_refusal_without_board_work`
    right below, raised instead of this note when that confirmation fails.
    With that confirmed, `decide()` (`coord/drive.py`) only ever dispatches
    a fresh Work leg when ``state.work_aid`` is unset, which it is not here,
    so the next dispatch resumes on the SAME branch every time; only where
    it ends up differs, by shape:

    * ``None`` — no PR found; ordinary fresh add, nothing to say.
    * not `all_green` — CI is red (or still running). Depending on the
      latest work/test/review state, the next dispatch may be Test, a
      `coord fix`, or `coord merge`'s own `_dispatch_ci_fixes` — the red
      check is fixed forward via the normal Test/Review/Merge path, never
      through a new Work leg, never through a blind relaunch.
    * `all_green`, `missing_gates` non-empty — #3539's own shape, unchanged:
      CI is green but Test and/or Review were never recorded; the next
      dispatch runs only the missing stage(s).
    * `all_green`, no missing gates — every gate already satisfied;
      `decide()` walks straight to the Merge stage and dispatches `coord
      merge --only` itself, with no separate operator step required.
    """
    if match is None:
        return ""
    if not match.all_green:
        return (
            f"\nresuming on existing PR #{match.number} ({match.branch}) — "
            "CI is not all green; this add will resume on that branch and "
            "fix forward via the normal Test/Review/Merge path (never a "
            "new Work leg) instead of refusing the add and leaving the "
            "issue unowned (#4554)."
        )
    if match.missing_gates:
        gates_list = " and ".join(match.missing_gates)
        return (
            f"\nresuming on existing PR #{match.number} ({match.branch}) — "
            f"CI is green but {gates_list} "
            f"{'gate is' if len(match.missing_gates) == 1 else 'gates are'} "
            "not yet recorded; this add will dispatch only the missing "
            f"stage(s) on that branch, never a new Work leg (coord "
            f"gates {repo} {issue} shows the live detail)."
        )
    return (
        f"\nresuming on existing PR #{match.number} ({match.branch}) — "
        "every check is green and every gate is already clear; this add "
        "queues the row straight onto the Merge stage — the next dispatch "
        f"runs `coord merge --only {entry_key(repo, issue)}` itself — "
        "instead of refusing the add and leaving the issue unowned (#4554)."
    )


def existing_pr_add_refusal_without_board_work(
    repo: str, issue: int, match: "ExistingPrMatch"
) -> str:
    """#4554 review: the refusal ``coord drive-queue add`` raises when
    *match* names a real open PR but the board carries no WORK_LIKE
    (``coord.models.WORK_LIKE_TYPES``) row for *repo*/*issue* — the one
    case :func:`existing_pr_add_resume_note`'s "safe to resume" claim does
    NOT hold.

    `project()` (`coord/drive_state.py`) takes ``work_aid`` from the
    board's OWN assignment rows matched on ``repo_name``/``issue_number``,
    never from the PR itself — a PR can sit on an ``issue-{N}-*`` branch
    with no matching board row at all: one a human authored by hand, one
    filed under a different issue key, or one created outside the
    coordinator entirely. For any of those, `decide()` (`coord/drive.py`)
    falls into `_dispatch_work_stage` and starts a FRESH Work leg over the
    existing branch the moment this add queues it — exactly the clobber
    #2377 guarded against before #4554 removed its blanket refusal. Refuse
    instead, the same shape #2377 originally refused, until an operator has
    looked at the PR and decided by hand whether it is safe to resume on.
    """
    return (
        f"refusing to queue {entry_key(repo, issue)} — PR #{match.number} "
        f"({match.branch}) already exists on that branch, but the board "
        f"has no work/fix leg on record for {entry_key(repo, issue)}; "
        "queuing here would start a brand-new Work leg over it instead of "
        "safely resuming. Inspect the PR by hand, then either queue once a "
        "work/fix leg for it is on the board, or close/replace the PR first."
    )


@dataclass(frozen=True)
class MergedPrMatch:
    """A PR already **merged** on one of *issue*'s conventional branch
    name(s) (#4513) — purely NAMED in the message
    :func:`closed_or_merged_add_refusal` returns for a CLOSED issue; it
    never triggers that refusal on its own (an open issue with a merged
    PR on an old branch is the ordinary shape of a reopen-and-requeue, or
    of re-driving a still-open `merged-partial` issue's remainder — both
    legitimate). Resolved by
    :func:`coord.commands.drive_queue._merged_pr_match`, the one place
    that owns the `gh pr list` read this module stays pure of — mirrors
    :class:`ExistingPrMatch`'s own open-PR split exactly.
    """

    number: int
    branch: str
    url: str


def closed_or_merged_add_refusal(
    repo: str,
    issue: int,
    *,
    issue_closed: bool,
    merged_pr: "MergedPrMatch | None",
) -> str | None:
    """#4513: the refusal ``coord drive-queue add`` raises for an issue
    that is CLOSED — a re-add minutes after the real PR landed and the
    issue closed (the quadraui#4023 incident: ``add`` accepted it, leaving
    a fresh ``waiting`` row with nothing left to drive) would otherwise
    leave exactly that stray row behind.

    Pure, mirroring :func:`existing_pr_relaunch_remedy`'s own split: the
    live `gh` reads happen in `coord.commands.drive_queue`; this only
    turns the two already-resolved facts into refusal text, or ``None``
    to let the `add` proceed. Sits beside the #2377 "PR exists but checks
    are not green" refusal (:func:`existing_pr_relaunch_remedy`) — that
    one guards an OPEN PR a relaunch would clobber; this one guards the
    issue having nothing left to queue at all.

    *merged_pr* alone, with *issue_closed* ``False``, never refuses
    (#4513 review): ``coord drive-queue remove`` + ``add`` is the
    documented remedy for a reopened issue, and right after `remove` the
    old work branch's PR still reads MERGED even though the issue is open
    again — refusing there would permanently block the documented
    remedy. The same shape covers an operator re-adding a still-open
    `merged-partial` issue to drive its own remainder on the SAME issue.
    *merged_pr* is only ever used to NAME the PR in the closed-issue
    message (the ordinary shape: the ``type='work'`` merge itself closed
    the issue), never as an independent reason.
    """
    key = entry_key(repo, issue)
    if issue_closed:
        detail = (
            f" (PR #{merged_pr.number} already merged this work)"
            if merged_pr is not None else ""
        )
        return f"refusing to queue {key} — issue is closed{detail}"
    return None


# ── `add`-time preflight (#2339) ─────────────────────────────────────────────

#: Board statuses a queue attempt can never move on its own — every launch
#: re-reads the identical terminal row.  Only ``advisory`` today (#1606); a
#: ``failed`` work row IS re-dispatched automatically by ``coord drive``'s own
#: ``work_retries`` budget, so it is deliberately not in here.
TERMINAL_WORK_STATUSES: frozenset[str] = frozenset({"advisory"})

#: Queue states in which an ``add`` upsert changes NOTHING about whether the
#: entry will ever launch — ``enqueue`` writes the operator-declared columns
#: (machine / after / gate) and deliberately leaves run state (``state`` /
#: ``attempts`` / ``last_reason``) to the tick.
STUCK_QUEUE_STATES: frozenset[str] = frozenset({STATE_BLOCKED, STATE_FAILED})


def add_preflight_notice(
    repo: str,
    issue: int,
    previous: "QueueEntry | None",
    *,
    work_aid: str = "",
    work_status: str = "",
    work_machine: str = "",
) -> str:
    """#2339: what ``coord drive-queue add`` must SAY, or ``''`` for nothing.

    The incident this closes (space-invaders#3): an issue whose latest work
    assignment is a genuine zero-commit ADVISORY (#1606 — the worker exited
    0, its branch carries no commits) is sitting on a **terminal** board row.
    ``coord retry <aid>`` is the one command that clears it — it re-verifies
    the commit count against GitHub, refuses the #1357 false-positive shape
    where the branch does carry commits, and dispatches a fresh worker.
    ``coord drive-queue add`` knew none of that: it echoed ``queued repo#N``
    and stopped, so the entry drained its attempts against the identical
    unchanged row (five launches over ~8 hours, only the first of which ever
    created an assignment), and nothing anywhere named ``coord retry``. An
    operator found the cause only by reading the drive's run log by hand.

    Two independent notes, either of which can fire alone:

    * **the terminal work row** — *work_status* is one of
      :data:`TERMINAL_WORK_STATUSES`, or the entry's own recorded death is
      the zero-commit shape (:func:`is_empty_branch_death_reason`, the text
      ``coord drive``'s ``_decide_advisory`` writes). Names the assignment
      id and ``coord retry``.
    * **the no-op upsert** — *previous* is in a :data:`STUCK_QUEUE_STATES`
      state, where ``add`` updates order/flags only and therefore did NOT
      requeue anything. Names ``remove && add``, the documented reset.

    Deliberately advisory-only and never a refusal, the same posture #2247's
    overlap prediction takes: a false positive here costs an operator one
    paragraph of reading, a refusal costs them the queue. Every input is
    optional and unknown values simply produce fewer lines — the caller
    resolves the board fail-open, so an unreachable board degrades to exactly
    the pre-#2339 output rather than an error.
    """
    key = entry_key(repo, issue)
    lines: list[str] = []

    status = str(work_status or "").strip().lower()
    terminal_row = bool(work_aid) and status in TERMINAL_WORK_STATUSES
    empty_branch = previous is not None and _is_empty_branch_death_reason(
        previous.last_reason
    )

    if terminal_row:
        lines.append(
            f"warning: {key}'s latest work assignment ({work_aid}) is "
            f"{status.upper()} — a TERMINAL board row (#1606). Queuing does not "
            "clear it: every launch re-reads the same row, so the attempts drain "
            "with no new board state."
        )
        if empty_branch:
            lines.append(
                "  this entry's last drive died on exactly that shape "
                "(zero commits on the branch — nothing was pushed)."
            )
        lines.append(f"  clear it first:  coord retry {work_aid}")
        lines.append(
            "  `coord retry` re-verifies the branch's commit count against "
            "GitHub before dispatching a fresh worker, and refuses the #1357 "
            "false-positive shape where the branch DOES carry commits — use "
            "`coord drive --accept-advisory` for that one."
        )
        if work_machine:
            lines.append(
                f"  inspect first:   coord log {work_aid} --machine {work_machine}"
            )
    elif empty_branch:
        # No live terminal row to name — it was already cleared, or the board
        # could not be read — but the queue's OWN recorded death is the
        # zero-commit shape, which is still worth surfacing before the entry
        # spends another attempt reproducing it.
        lines.append(
            f"warning: {key}'s last drive died on the zero-commit "
            "DONE/ADVISORY shape (#1606) — the worker claimed success but "
            "pushed nothing."
        )
        lines.append(
            "  if its work row is still ADVISORY, `coord retry <assignment_id>` "
            "is what clears it; `coord drive-queue list` shows the recorded "
            "reason in full."
        )

    if previous is not None and previous.state in STUCK_QUEUE_STATES:
        lines.append(
            f"warning: {key} was already queued in state {previous.state!r} "
            f"({previous.attempts} attempt(s) spent). `add` updates order and "
            "flags only — never run state — so this add did NOT requeue it."
        )
        lines.append(
            f"  requeue it:      coord drive-queue remove {repo} {issue} && "
            f"coord drive-queue add {repo} {issue}"
        )

    return "\n".join(lines)


def _is_dispatch_only_failure(
    entry: QueueEntry, facts: IssueFacts, own_reason: str | None
) -> bool:
    """The full "was this actually a dispatch failure" verdict (#3239) used
    by `_reconcile_running`'s give-up/retry wording: did THIS relaunch's own
    dispatch fail — as opposed to a later stage (merge) blocking, a
    deliberate zero-commit decline (#2334), or a relaunch that correctly
    dispatched nothing because a PRIOR attempt already ran the work to
    completion (#3239)?

    Deliberately NOT reused by `_retry_backoff_reason`'s narrower backoff-
    widening check below — that check excludes only the #2424 merge-gate
    and #3239 `work_done` shapes, not the #2334 empty-branch one. An
    empty-branch death gets its own WIDENED retry-*count* budget
    (`EMPTY_BRANCH_MAX_ATTEMPTS`) specifically because the failure mode can
    need several attempts to clear, and (see
    `test_the_real_death_cause_survives_multiple_backoff_ticks_2411`) that
    same shape has always also gotten the widened *backoff* floor between
    those attempts — a deliberate, tested pairing, not an oversight, so
    folding this classifier's empty-branch exclusion into the backoff check
    would change already-relied-upon spacing behaviour that no part of
    #3239 asks to touch.

    See `_dispatch_produced_nothing` for the base timestamp comparison this
    starts from, and `_is_merge_gate_block_reason` /
    `_is_empty_branch_death_reason` / `IssueFacts.work_done` for the three
    positive-evidence exclusions layered on top of it — each names a shape
    where the comparison reads exactly like a dispatch failure even though
    real, evidenced work happened.
    """
    return (
        _dispatch_produced_nothing(entry, facts)
        and not _is_merge_gate_block_reason(own_reason)
        and not _is_empty_branch_death_reason(own_reason)
        and not facts.work_done
    )


def _retry_backoff_reason(
    entry: QueueEntry,
    facts: IssueFacts,
    now: float | None,
    attempts: int,
    retry_backoff_at: float | None,
    own_reason: str | None = None,
) -> str:
    """#2273's launch-side guard: ``''`` unless *entry* is still inside its
    post-death backoff window.

    *attempts* and *retry_backoff_at* are passed in explicitly rather than
    read off *entry* because both can be STALE by the time the walk reaches
    this entry: `plan_tick`'s `by_key`/`ordered` are the pre-tick snapshot,
    so an entry reconciled `running` → `retry` earlier in this SAME tick
    still shows its pre-tick `attempts`/`retry_backoff_at` on `entry` itself,
    and an entry #2230 just resumed from `blocked` had its `attempts` reset
    to 0 by a write this function must not miss either. The caller
    (`plan_tick`'s `_backoff_reason` closure) resolves both against THIS
    tick's own reconciles before calling in — see its comment for exactly
    which two maps it consults.

    Deliberately keyed on ``retry_backoff_at`` — the wall-clock moment the
    death was RECORDED — not on ``launched_at``, the moment the drive that
    died was STARTED: the backoff paces the gap between attempts, not the
    drive's own runtime, and a long-running drive that eventually dies should
    not get LESS backoff before its retry just because it ran for longer
    first.

    ``retry_backoff_at`` is a SEPARATE field from ``entry.reason_at``
    (#2133) on purpose (post-review fix): ``reason_at`` is re-stamped by
    every ``last_reason`` write, including the backoff-deferral's own
    per-tick status refresh (``plan_tick`` writes a fresh ``last_reason``
    every tick an entry is still backing off, to keep the "next attempt
    permitted in Ns" text live) — keying the backoff window off a field the
    backoff mechanism itself rewrites made the window's own clock reset
    every tick it was checked, so an entry whose backoff exceeded the tick
    interval could never finish waiting (age computed at any later tick was
    always ~one tick interval, never the true elapsed time). Written ONLY by
    `_reconcile_running`'s `retry` branch, `retry_backoff_at` cannot be
    moved by the deferral that reads it.

    ``''`` for ``attempts <= 0`` (nothing has died yet — the very first
    launch is never paced, same as today) and for ``now is None`` or
    ``retry_backoff_at is None`` (a pure-logic caller with no clock, or a row
    predating this column — both degrade to the pre-#2273 behaviour exactly,
    the same posture every other clock-gated check in this module takes).

    *own_reason* (#2424 follow-up): the same text the launch-side dispatch
    note is gated on (see the comment above `dispatch_only` in
    `_reconcile_running`'s retry/exhausted branches, and
    `_is_dispatch_only_failure`'s docstring for exactly how this check's own
    exclusions differ from that one). Passed through so the widened
    `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS` spacing below answers the same
    "was this actually a dispatch failure" question, for the same two
    reasons `_reconcile_running`'s wording does: once `own_reason` already
    names a merge-gate block (`_is_merge_gate_block_reason`), OR *facts*
    shows a prior attempt's work already reached `status == "done"`
    (`IssueFacts.work_done`, #3239), the widened floor would be pure
    mispacing — the rationale for widening it ("a transient dispatch
    failure cannot spend the whole retry budget inside one tick cadence")
    does not apply once the cause is known to be something other than a
    dispatch failure. Deliberately does NOT also exclude the #2334
    empty-branch shape here — see `_is_dispatch_only_failure`'s docstring
    for why that shape keeps the widened floor on purpose. ``None`` (the
    default) degrades to the pre-#2424-follow-up behaviour exactly, for
    callers that have not been updated to pass it.

    #4533: bypasses the window ENTIRELY (returns ``''`` with no spacing at
    all, not merely the un-widened floor the merge-gate/work-done exclusions
    above fall back to) when *own_reason* carries `coord.models.
    TRANSIENT_DISPATCH_RETRY_EXHAUSTED_MARKER` — `coord/drive.py`'s
    `Driver._run_fix_dispatch` already spent a bounded in-process retry
    budget (3 attempts over ~5 minutes) against the transient failure, and
    confirmed after every attempt — including the last — via a live board
    read AND a live target-agent `/status` read, that the dispatch never
    actually landed, before giving up. More wall-clock spacing on top of
    that would buy nothing; instead the repo's freed slot should go back to
    THIS row on the very next tick, ahead of any other row merely waiting
    its turn — exactly the "keep the slot" acceptance criterion the marker
    exists for.

    This bypass has no widening of its own across repeated relaunches: it
    is bounded only by the row's overall attempt ceiling (`max_attempts`,
    the same one `plan_tick`'s retry/exhausted reconcile already enforces)
    — a daemon that stays down for longer than that still gets evicted
    rather than relaunched forever, just without the extra backoff spacing
    a transient-looking failure would otherwise accrue.
    """
    if is_transient_dispatch_retry_exhausted_reason(own_reason):
        return ""
    if now is None or attempts <= 0 or retry_backoff_at is None:
        return ""
    age = now - retry_backoff_at
    if age < 0.0:
        return ""
    idx = min(attempts - 1, len(RETRY_BACKOFF_SECONDS) - 1)
    backoff = RETRY_BACKOFF_SECONDS[idx]
    if (
        _dispatch_produced_nothing(entry, facts)
        and not _is_merge_gate_block_reason(own_reason)
        and not facts.work_done
    ):
        backoff = max(backoff, DISPATCH_FAILURE_MIN_BACKOFF_SECONDS)
    if age >= backoff:
        return ""
    remaining = backoff - age
    return (
        f"retry backoff: the previous attempt failed {age:.0f}s ago, next "
        f"attempt permitted in {remaining:.0f}s ({backoff:.0f}s spacing "
        f"after {attempts} attempt(s) — #2273, so a transient dispatch "
        "failure cannot spend the whole retry budget inside one tick "
        "cadence)"
    )


def _augment_backoff_reason(previous_reason: str, backoff_text: str) -> str:
    """#2411: fold the real death cause into the mechanical backoff text.

    Before this, `plan_tick`'s waiting walk persisted `_retry_backoff_reason`'s
    return value as the entry's WHOLE `last_reason` on every tick it spent
    backing off — the purely mechanical "next attempt permitted in Ns"
    sentence, deliberately recomputed fresh each tick (see that function's
    docstring). That overwrote the rich `own_reason` (plus the #2273
    dispatch note and #2363 empty-branch note) `_reconcile_running`'s
    `retry` branch had just recorded at the moment of death — visible for
    exactly one tick, then gone. An operator reading `coord drive-queue
    list` — or anything else that reads `last_reason`, like `coord
    drive-queue diagnose` — saw only the spacing text and had no live way to
    tell WHY the entry kept dying, only that it would try again later.

    Fix: keep the FIRST LINE of whatever reason is already on record — the
    real cause, written once at death — and put the fresh backoff sentence
    on a second line under it. `last_reason` was already documented as
    "possibly multi-line" (see `_ROW_CAUSE_MAX_CHARS`'s comment in
    `coord.commands.drive_queue`) precisely so a summary render can show
    line one on the row and the full text on the `last:` continuation line
    — this reuses that convention rather than inventing a new field or
    column.

    Using only the first line (not the full previous text) keeps this
    idempotent across ticks: called again next tick against ITS OWN
    two-line output, the first line is still the original cause, never
    last tick's backoff sentence, so the stored text never grows past two
    lines no matter how many ticks the entry spends backing off.

    Falls back to *backoff_text* alone when there is nothing to keep — a
    row with no prior `last_reason` (a fresh entry, or one hand-built in a
    test) — which is exactly today's pre-#2411 text for that case.
    """
    stripped = previous_reason.strip()
    if not stripped:
        return backoff_text
    base = stripped.splitlines()[0]
    # 3-space continuation indent — the same convention `coord/drive.py`'s
    # own multi-line exit reasons already use for their "inspect: coord log
    # ..." follow-up lines, so a combined reason reads as one paragraph
    # rather than a mismatched second line flush against the left margin.
    return f"{base}\n   {backoff_text}"


def _running_merge_gate_reading(
    entry: QueueEntry,
    facts: IssueFacts,
    live_running_merge_gate: Mapping[str, bool] | None,
) -> bool | None:
    """Whether #3577's fix-round-ceiling exemption currently has evidence
    that *entry*'s merge gate is :data:`coord.merge_queue.PLAN_READY` —
    the ``running`` counterpart of :func:`_blocked_gate_reading`, same
    contract:

    ``True``  — confirmed still shut (not ``PLAN_READY``); the ceiling
                 applies normally.
    ``False`` — confirmed :data:`coord.merge_queue.PLAN_READY`; the ceiling
                 is exempt.
    ``None``  — no evidence either way; the ceiling applies normally (never
                 guess an exemption into existence).

    Two sources, checked in order, the first one PRESENT wins:

    * *live_running_merge_gate* — a FRESH, single-entry re-derivation the
      shell took THIS tick, via the same ``coord.merge_queue.
      entry_gate_status`` call ``coord merge --plan``/``--only`` itself
      uses (see ``coord.commands.drive_queue.
      _fetch_live_running_merge_gate``'s docstring). This is what actually
      fires in production: the daemon-host tick never computes a
      ``merge_plan`` section at all, so without this override the
      exemption below would have no evidence whatsoever.
    * ``facts.merge_gate_status`` — the passive board reading, free on any
      lane that DOES serve a ``merge_plan`` section (a thin client's live
      ``/board``, or a test that builds ``IssueFacts`` directly).
      ``PLAN_READY`` reads as cleared; any other non-empty status reads as
      still shut; ``''`` (no merge-queue row at all right now) is no
      evidence.
    """
    live = (live_running_merge_gate or {}).get(entry.key)
    if live is not None:
        return live
    if facts.merge_gate_status:
        return facts.merge_gate_status != PLAN_READY
    return None


def _reconcile_running(
    entry: QueueEntry,
    board: BoardView,
    max_attempts: int,
    *,
    now: float | None = None,
    grace_seconds: float = DRIVE_STARTUP_GRACE_SECONDS,
    local_host: str | None = None,
    exit_reasons: Mapping[str, str] | None = None,
    exit_refused: Mapping[str, bool] | None = None,
    exit_dead_end: Mapping[str, bool] | None = None,
    live_prereq_terminal: Mapping[str, bool] | None = None,
    fix_round_config_default: int | None = None,
    live_running_merge_gate: Mapping[str, bool] | None = None,
    live_running_merge_gate_reason: Mapping[str, str] | None = None,
) -> tuple[Reconcile, Blocked | None]:
    """Resolve one ``running`` entry against the board.

    The branch ORDER is the contract; each non-death branch exists because a
    real incident proved the fall-through to ``retry`` was wrong:

    * ``held`` is rule 1 from this module's docstring and the reason capacity
      is not a session count: ``coord drive`` exits ``EXIT_DEADLINE`` (3) when
      the observer's budget runs out, but the worker/test/review it was
      watching keep running on the fleet (#1660).  Such an entry has no tmux
      session and no merge yet — counting it as free is exactly the 2026-08-01
      incident, where five expired drives were each stacked on top of.
    * ``refused``/``dead_end`` are #1844/#2019: a drive that exited on a
      PERMANENT pre-dispatch guard refusal — or, since #2019, on a
      terminal-and-unactionable board row — is definitively finished for this
      launch.  Both share one branch below; only the wording differs.
      Checked right after ``held``,
      BEFORE the #1870 cross-host guard and the #1794 startup grace window,
      because this evidence (the drive's own audit trail, scoped to this
      exact launch) is stronger than anything a local tmux read or the
      startup clock can offer; neither of those exists to protect a
      conclusion this certain. See the extended note below.
    * ``unknown`` is #1870: ``board.live_sessions`` is always a LOCAL tmux
      read, but the queue is fleet-global.  When *entry* was launched on a
      DIFFERENT host than *local_host*, an absent local session proves
      nothing — the drive may be 47 minutes into Test on the machine that
      actually launched it.  Checked AFTER ``held``/``refused`` (real
      evidence always wins) and BEFORE the grace window / death (neither of
      which may run on evidence this tick cannot see).
    * ``starting`` is #1794: a drive that has been launched but has not yet
      registered a session reading OR put work on the board is not dead, it is
      young.  See :data:`DRIVE_STARTUP_GRACE_SECONDS`.

    ``retry`` is therefore reachable only when the session is absent, no work
    is active, nothing landed, the drive's own exit was not a permanent
    refusal, the launch host is this host (or unrecorded), AND the launch is
    older than the grace window — i.e. when death is the only remaining
    explanation.

    *local_host* is the shell's identity for the machine THIS tick is running
    on (``None`` disables the check entirely — the pre-#1870 behaviour, same
    posture as ``now=None`` disabling the grace window).  An entry with no
    recorded ``launch_host`` (predates #1870, or a hand-edited row) is always
    treated as launched here, so it degrades to today's behaviour exactly.

    #1845/#1844: "no session, no active work, nothing landed" is also exactly
    what a drive that exited *deliberately* — a clean, non-crash exit after it
    diagnosed its own blocker and gave up — looks like from here. The drive
    already wrote the true reason to the audit trail (``drive_exited``,
    ``coord.drive.Driver._drive_exit_summary``); nothing downstream of that
    write used to read it, so every one of those orderly exits was reported
    as "drive session died" — a crash where there was none. *exit_reasons*
    (keyed by :attr:`QueueEntry.key`, fetched by the shell from
    :func:`coord.audit.query_audit_log` for the current run only — never a
    stale reason from a prior attempt on the same entry) is that write,
    threaded through as data so this function stays pure.

    *exit_refused* (same keying, same "this run only" scoping) is #1844's
    addition: ``True`` when that exit carried ``coord.drive.
    EXIT_DISPATCH_REFUSED`` rather than a generic non-zero code — i.e. a
    PERMANENT pre-dispatch guard refusal, not a transient death. That one
    boolean is the only thing that changes the state transition: an entry
    with ``exit_refused=True`` goes straight to ``blocked`` (the ``refused``
    branch above), attempts untouched, on the FIRST tick that observes it —
    never ``retry``, because nothing about waiting and relaunching can change
    a condition a retry cannot affect.

    *exit_dead_end* (#2019) is the SAME contract for a second permanent cause:
    ``True`` when the exit carried ``coord.drive.EXIT_DEAD_END`` — the drive's
    own dead-end predicate (``coord.dead_end.detect_dead_end``) found the row
    terminal and unactionable, with nothing active on the fleet and no gate
    transition available. Relaunching a drive against an unchanged dead-end
    row reproduces the dead end exactly, so it too blocks without spending an
    attempt; only the reason wording differs from ``exit_refused``'s. Before
    #2019 this shape did not even reach here — the drive never exited, it
    counted ``no state change`` against a held tmux session, a held queue slot
    and (since #1972) a whole repo's capacity lane for 140 minutes.

    Every other exit reason — present or
    absent, refused or not — only ever changes the WORDING below; whether the
    entry gets another attempt is otherwise unaffected by #1845/#1844 (still
    ``retry`` until ``max_attempts``, still ``exhausted`` → ``blocked`` after).
    The ONE exception is #2363: when ``own_reason`` matches
    :func:`_is_empty_branch_death_reason` — an acceptance-author or work
    session that exited DONE/ADVISORY claiming success with a zero-commit
    branch — the ceiling widens to :data:`EMPTY_BRANCH_MAX_ATTEMPTS` instead
    of the passed-in ``max_attempts``, because that signature's own recorded
    history (see the constant's comment) shows a 0% self-heal rate inside
    the default budget. Still finite, still ``exhausted`` → ``blocked`` with
    the same diagnosis-and-recovery instructions once ITS wider ceiling is
    also hit.

    #2850 adds TWO more "already landed" signals, both checked with the SAME
    priority as ``facts.landed`` above — right after it, before
    ``facts.active_work`` — because both are confirmations of terminal
    completion at least as strong as a cached board read, and a drive that
    has genuinely landed must never be requeued regardless of what
    ``active_work``/cross-host/grace-window evidence says next:

    * ``own_reason`` matching :func:`coord.models.is_merge_landed_reason` —
      the drive's OWN exit narrated a confirmed merge (``coord.drive.
      decide``'s "terminal: merged" branch, gated on a LIVE
      ``verifier.verify_merged`` call, not merely the board's cached
      ``merge_status``). Before this, ``exit_code=0`` plus a "✓ MERGED —
      … has landed" summary still fell all the way through to the generic
      "no session, no active work, nothing landed" retry logic below — the
      drive's own strongest evidence, sitting unread in ``own_reason``,
      never consulted — and got requeued and relaunched into dead air.
    * *live_prereq_terminal* (#2602's mechanism, reused): when the shell's
      bounded live re-check (:func:`coord.commands.drive_queue.
      _fetch_live_prereq_terminal`, widened by #2850 to also probe a
      ``running`` entry's OWN key, not just other entries' ``after=``
      pre-reqs) confirms THIS key is closed or merged, that outranks
      ``own_reason`` even existing — it catches every OTHER shape of "this
      entry's issue is actually done, but this run's own exit reason
      either says nothing about it or predates it" (a crash, a reap, a
      dead-end exit for an issue that merged out of band between the crash
      and this tick). Re-checking before ANY requeue — not only the
      literal MERGED-exit-text case — is what makes the class safe rather
      than patching just the one reported instance.

    #2972: right before the ``retry``/``exhausted`` attempts decision below,
    a SEPARATE ceiling is checked first — :func:`remaining_fix_rounds`
    against ``facts.work_leg_count``, the entry's TOTAL work legs across
    every past drive session, not just this one. A relaunch that would push
    the entry past its fix-round budget goes straight to ``exhausted`` /
    ``blocked``, ``attempts`` untouched (the same posture ``refused``/
    ``dead_end`` above take: nothing about spending another attempt can make
    more budget appear). *fix_round_config_default* is ``pipeline.
    max_fix_rounds`` — the same value :func:`effective_max_fix_rounds`
    resolves against for the entry actually being launched, so this check
    and the launch it gates read the identical number. #3998:
    ``facts.work_leg_count`` itself excludes a leg that never started a
    worker session (a worktree-setup failure, a pre-session API/HTTP
    error) — those are bounded instead by the ordinary
    ``attempts``/``max_attempts`` relaunch ceiling this same function
    enforces, never by this fix-round budget.

    #3577: the ceiling above is a WORK budget — it must never fire for a
    death whose own evidence shows no further work/fix leg would even be
    attempted. When *own_reason* already names a merge-gate block
    (:func:`_is_merge_gate_block_reason` — "merge attempted N times without
    landing", a stale smoke verdict, red CI, ...) AND the merge-plan reading
    for this entry is :data:`coord.merge_queue.PLAN_READY` (#776 — review
    approved, test passed/skipped, CI green, nothing left but the merge
    mechanics themselves), the ceiling is skipped outright and the entry
    falls through to the ordinary ``attempts``-based retry/exhausted logic
    below instead. The incident this closes (vimcode#1703/PR#1714,
    2026-10-04 UTC): a drive died with "merge attempted 3 times without
    landing" while Review/Test were already green on its SHA; the #2972
    ceiling (4 work legs against a budget of 3) permanently blocked it with
    #3454's "Stopped — remove+add is the only way" wording, and the
    daemon's own auto-drain merged the PR four minutes later anyway — both
    halves of that verdict were wrong. A merge-stage death has nothing to
    do with the WORK budget at all; the row's real remaining problem is
    merge mechanics (behind, not mergeable, needs a rebase/conflict-fix),
    which is exactly what falling through here keeps reachable: no
    `(#2972)` marker means `is_permanent_block_reason` reads it as an
    ordinary, re-evaluable block, so `_reconcile_blocked`'s gate sweep
    (including the merge-only fast path and auto-dispatched stale-rebase
    conflict-fix) can still act on it.

    #4332: the SAME exemption now ALSO fires for a death whose *own_reason*
    instead matches :func:`_is_deadline_merge_only_exit_reason` — this
    drive's OWN wall-clock deadline, not a merge attempt, with review
    already approved and Test already passed at the moment it died. That
    shape has no FRESH evidence behind the text itself (it is only the
    dying drive's last board read), so it is never exempted on the text
    alone — the SAME live *PLAN_READY* re-derivation required below for the
    merge-gate shapes is required here too. Closes #4120's own "Expected
    #1", left unticked by PR#4329 (which fixed only the WORDING of this
    shape's block reason, not the block itself): a drive that dies on
    deadline with nothing left to fix no longer burns the row's lifetime
    #2972 budget just because nobody happened to merge it by hand before
    the next relaunch.

    When the gate reading above is confirmed `PLAN_READY` right now —
    approved, green, nothing left but the merge itself — this function
    returns a `merge_only` outcome directly instead of falling through to
    the `attempts` check below, the same outcome shape `_reconcile_blocked`
    already returns for a cleared gate: attempted this tick rather than
    waiting for `attempts` to exhaust and the row to become `blocked` first
    (a plain `waiting` entry gets no `merge_only` check at all). That fast
    path is itself bounded by `entry.resumes` against `MAX_BLOCKED_RESUMES`
    — a gate that reads clear but repeatedly fails to land (base drift, a
    conflict) goes `oscillating`/`blocked` once the budget is spent, the
    same ceiling `_reconcile_blocked` enforces for the identical failure
    mode.

    THAT READING COMES FROM TWO SOURCES, not one, checked by
    :func:`_running_merge_gate_reading` in the same order
    :func:`_blocked_gate_reading` already checks them for ``blocked``:
    *live_running_merge_gate* — a FRESH, single-entry re-derivation the
    shell took THIS tick (:func:`coord.commands.drive_queue.
    _fetch_live_running_merge_gate`, mirroring ``_fetch_live_ci_gate``/
    ``_fetch_live_blocked_gate``) — wins when present; ``facts.
    merge_gate_status`` (the board's cached ``merge_plan`` reading) is only
    the FALLBACK for a caller with no live reading to offer. This matters
    because on the daemon host — the only host ``coord drive-queue tick``
    ever runs on — the board's own ``merge_plan`` section is never
    populated at all (``BoardFetcher._fetch_local()``'s own docstring), so
    without the live override ``facts.merge_gate_status`` is unconditionally
    ``""`` there and this exemption could never fire in the deployed daemon
    loop — exactly the gap #2182/#2230 already closed for ``parked``/
    ``blocked`` the same way. ``facts.merge_gate_status`` is still the SAME
    field :func:`_reconcile_blocked`'s own gate read trusts (#2096: one
    question, one answer) for whichever caller — a thin client, a test — DOES
    serve a populated ``merge_plan`` section; it is simply no longer trusted
    ALONE here, the gap the original #3577 patch left open.
    """
    facts = board.facts(entry.key)

    if entry.key in board.live_sessions:
        return (
            Reconcile(entry.key, "alive", "drive session is live", occupies=True),
            None,
        )

    if facts.landed:
        state, witness = _merge_landed_state(facts)
        return (
            Reconcile(
                entry.key,
                "done",
                f"drive finished ({witness})",
                occupies=False,
                updates={
                    "state": state,
                    "last_reason": f"done ({witness})",
                    "session_name": None,
                },
            ),
            None,
        )

    # Resolved here — before `facts.active_work` and everything after it —
    # so the #2850 merged-exit check just below can use it; every later
    # branch that reads `own_reason` (gate_a/policy park, refused/dead_end,
    # the retry/exhausted wording) is unaffected by hoisting this, since
    # none of them run before this point.
    own_reason = (exit_reasons or {}).get(entry.key)
    if own_reason and is_merge_landed_reason(own_reason):
        # #2850: the drive's own exit already confirmed — via a LIVE
        # `verify_merged` check, not the board's cached `merge_status` —
        # that this landed. Mark it done here, before anything below gets a
        # chance to read the absent session / absent active-work as a death
        # and requeue a launch that has nothing left to do.
        #
        # #3502: `state` still folds in `facts.merged_partial` — the live
        # exit-reason check confirms THAT the branch merged, not whether
        # the worker/reviewer said the issue itself is resolved, so the
        # cached board's own resolution marker is still the right (and
        # only available) signal for that half of the question.
        #
        # #3863: `confirmed_merged=True` — this branch's own live
        # `verify_merged` evidence IS the "did it merge" answer; it must
        # not also require `facts.merged` (the cached board's `/board`
        # snapshot), which a separate, later write can still lag behind
        # this exact tick. See `_merge_landed_state`'s docstring for the
        # race this closes.
        state, _witness = _merge_landed_state(facts, confirmed_merged=True)
        reason = f"{own_reason} — confirmed merged (#2850), not a death"
        return (
            Reconcile(
                entry.key,
                "done",
                reason,
                occupies=False,
                updates={
                    "state": state,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    if (live_prereq_terminal or {}).get(entry.key):
        # #2850 defence in depth: whatever THIS run's own exit reason says
        # (or doesn't — a crash leaves none at all), a live re-check taken
        # THIS tick confirms the issue is already closed or its PR merged.
        # That is stronger evidence than an absent tmux session and absent
        # board `active_work` could ever be on their own — mark done rather
        # than let the death-diagnosis logic below spend an attempt
        # relaunching a drive with nothing left to do.
        #
        # #3863 (review): unlike the `own_reason` branch above, this one is
        # NOT `confirmed_merged=True` territory. `_fetch_live_prereq_
        # terminal` (`coord.commands.drive_queue`) feeds this map from
        # exactly one live call, `work_is_terminal(repo_github,
        # issue_number, "")` — branch is ALWAYS the empty string (its own
        # #2639 audit comment explains why: a `--after` pre-req / this
        # entry's own key has no branch to check a merge against). With
        # `branch=""`, `work_is_terminal`'s `elif branch and pr_is_merged
        # (...)` can never fire, so a `True` here is PROVABLY a closed-
        # issue confirmation — never a merged-PR one — whatever this
        # docstring's "closed or merged" phrasing (describing
        # `work_is_terminal`'s general contract) suggests. Passing
        # `confirmed_merged=True` would hand `_merge_landed_state` the
        # stronger "did it merge" claim its `merged_partial` override
        # needs, which this call site has no basis for — and could then
        # read a stale, unrelated `facts.merge_resolution` as
        # `merged-partial` for an issue a human simply closed, the exact
        # case `IssueFacts.merged_partial`'s own docstring says must read
        # plain `done`. A close is `landed`'s "closed wins outright" case
        # regardless, so the state here is always `STATE_DONE`.
        state = STATE_DONE
        reason = (
            "drive finished — a live re-check this tick confirms the issue "
            "is already closed (#2850), independent of this run's own exit "
            "reason and the cached board"
        )
        return (
            Reconcile(
                entry.key,
                "done",
                reason,
                occupies=False,
                updates={
                    "state": state,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    if facts.active_work:
        return (
            Reconcile(
                entry.key,
                "held",
                "drive session is gone but work is still ACTIVE on the board "
                "(observer deadline, #1660) — still occupying a machine",
                occupies=True,
                updates={
                    "last_reason": "session gone, work still active on the board",
                },
            ),
            None,
        )

    # #1844: a drive that exited on a PERMANENT pre-dispatch guard refusal
    # (`coord.dispatch.enforce_oracle_readiness`, `enforce_epic_dispatch_
    # guard`, or any other check `coord assign`/`coord approve-plan`/`coord
    # fix` raises a plain `ValueError` for — see `coord.drive.
    # EXIT_DISPATCH_REFUSED`'s docstring) is definitively FINISHED for this
    # launch, not merely absent from this tick's evidence. Checked before the
    # #1870 cross-host guard and the #1794 startup grace window below — both
    # of which exist only to withhold judgement on WEAK evidence (an absent
    # local tmux session proves nothing about a foreign host, or about a
    # drive that has not had time to start yet). This is the strongest
    # evidence available: the drive's own audit trail, scoped to THIS launch
    # by the shell (`since=entry.launched_at`), naming its own exit code.
    # Retrying a deterministic refusal costs a full tick cycle and changes
    # nothing — the #1817 overnight incident this issue is named for spent
    # both of its attempts on an identical, guaranteed-to-fail dispatch
    # before exhausting to `blocked` anyway. So this goes straight to
    # `blocked`, WITHOUT incrementing `attempts` — there was never anything
    # to retry.
    #
    # #2019 rides the SAME branch with a second cause: `exit_dead_end`. The
    # evidence is identically strong (the drive's own audit trail, this launch,
    # naming its own exit code) and the conclusion is identical (relaunching
    # against an unchanged row reproduces the outcome exactly), so only the
    # wording and the reported outcome differ. `exit_refused` is checked FIRST
    # purely for stability — the two codes are mutually exclusive by
    # construction (`_drive_exit_summary` records exactly one), so the order
    # is never actually load-bearing.
    #
    # `own_reason` itself was already resolved above (#2850, before the
    # `facts.active_work` check) so the merged-exit short-circuit could use
    # it — reused here unchanged.

    # #2063 rides the SAME evidence as `refused` below but reaches the
    # OPPOSITE conclusion, so it is checked first. A Gate-A "no recorded
    # human sign-off" refusal is not permanent: it is an explicitly
    # operator-fixable condition with a one-command remedy (`coord gate-a
    # --approved`), and it self-clears the moment that verdict is recorded.
    # Landing it in terminal `blocked` — which nothing re-evaluates and
    # `coord drive-queue add` will not clear (#2040) — would leave the entry
    # dead AFTER the human approved, requiring an undocumented remove+add.
    # So it parks (#1891 semantics: re-checked every tick, no attempt spent),
    # and `plan_tick`'s pre-pass below un-parks it once the verdict exists.
    if own_reason and is_gate_a_refusal_reason(own_reason):
        reason = (
            f"{own_reason} — parking without spending an attempt; the queue "
            "resumes it automatically once a human records the verdict, no "
            "queue surgery needed (#2063)"
        )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # #3971 rides the SAME "pending verdict, not a standing refusal" shape
    # as #2063's Gate-A park immediately above: `coord.dispatch.
    # enforce_preflight_guard`'s "a size-triage review is running — retry
    # once it posts its verdict" refusal is TEMPORARY — the condition that
    # refused it (a non-terminal triage leg) clears on its own the moment
    # that leg finishes, no operator action needed — yet it reached here as
    # a PLAIN `EXIT_DISPATCH_REFUSED` (#1844's exit code for every
    # `DispatchRefused`, permanent or not) and would otherwise fall straight
    # into the `exit_refused` → `blocked` branch below and stay blocked
    # forever even after the verdict posts PROCEED (quadraui#2304, 2026-11-10
    # UTC: every dependent behind the row cascaded to `blocked` three minutes
    # before the triage leg itself returned `proceed`). Checked purely off
    # `own_reason`'s marker — independent of `exit_refused` — the same
    # "recognise this refusal by its own text, not by the exit code every
    # `DispatchRefused` shares" posture #2063/#2234 already established.
    # Parks rather than blocks; `plan_tick`'s pre-pass below un-parks it the
    # tick after the matching `review_target` assignment goes terminal, same
    # "no queue surgery needed" contract Gate-A's park gives.
    if own_reason and is_size_triage_pending_reason(own_reason):
        reason = (
            f"{own_reason} — parking without spending an attempt; the queue "
            "resumes it automatically once the size-triage review posts its "
            "verdict, no queue surgery needed (#3971)"
        )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # #2234 rides the SAME evidence as `refused` below (the drive's own
    # `drive_exited` reason) but, like #2063 above, reaches the OPPOSITE
    # conclusion from a PLAIN `EXIT_TERMINAL_FAILURE` — `coord.drive.
    # _decide` marks a `refused_policy` work row with `POLICY_REFUSAL_
    # MARKER` (coord.models) rather than `EXIT_DISPATCH_REFUSED`, so this is
    # checked purely off `own_reason` text, independent of `exit_refused`.
    # Unlike #2063 this does not self-clear on its own timer — a policy
    # refusal names a STANDING rule, not a pending verdict — so it
    # deliberately does not get the "queue resumes it automatically" wording
    # Gate-A's park does; see `plan_tick`'s pre-pass below, which recognises
    # this same marker and leaves the entry parked rather than falling
    # through to the CI-park auto-resume.
    #
    # #2871: the precondition IS an operator action, but it is a RETARGET
    # (rewrite the issue so its deliverable isn't the coordinator-only thing
    # that got refused), not queue surgery. Before #2871, `coord.drive.
    # decide()` re-read the SAME stale `refused_policy` row on every relaunch
    # regardless of what the issue said by then, so `remove`+`add` looked
    # like the fix but did nothing — a fresh queue row, same blocking
    # assignment. `decide()` now compares that row's branch against the
    # issue's CURRENT title-derived slug (`_refused_policy_is_stale`) and
    # bypasses a stale refusal instead of dying on it again, so `remove`+
    # `add` (or any later relaunch) genuinely works — but only once the
    # retarget has actually happened.
    if own_reason and is_policy_refusal_reason(own_reason):
        reason = (
            f"{own_reason} — parking without spending an attempt (#2234); "
            "needs the coordinator, not a relaunch — retarget the issue "
            "(rewrite its title so the deliverable isn't coordinator-only), "
            "then `coord drive-queue remove`+`add` (or just relaunch "
            "`coord drive`) — it now detects the retarget and dispatches "
            "fresh work automatically (#2871)"
        )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # #3164 rides the SAME evidence as `refused_policy` immediately above —
    # the drive's own `drive_exited` reason — but names a DIFFERENT permanent
    # shape: `coord.drive.decide` marks a `refused_premise` work row with
    # `PREMISE_REFUSAL_MARKER` (coord.models) when the worker's own final
    # message shows it investigated the issue and found its stated premise
    # false or its prerequisite unmet, rather than citing a repo-rule
    # prohibition. Parks (#2234's same "no attempt spent" semantics) — but,
    # unlike the `refused_policy` branch above, the remediation text does
    # NOT suggest a title retarget: a retarget lets a fresh `coord drive`
    # dispatch a DIFFERENT deliverable past a coordinator-only restriction,
    # but rewriting a title cannot make a missing prerequisite exist. #3164
    # was filed precisely because that retarget advice, printed for THIS
    # shape (the quadraui#812 case), sent an operator down the wrong path —
    # so the fix here is a distinct remedy, not a reworded one.
    if own_reason and is_premise_refusal_reason(own_reason):
        reason = (
            f"{own_reason} — parking without spending an attempt (#3164); "
            "needs the coordinator, not a relaunch — the worker's own "
            "investigation found the issue's premise false or its "
            "prerequisite unmet, and no title rewrite changes that. "
            "Re-scope or close the issue, and audit the `after=` edges of "
            "anything queued behind it (`coord drive-queue list`) — "
            "whatever they were waiting on is not landing on the timescale "
            "they assumed. If the prerequisite has since landed, `coord "
            "drive-queue clear-refusal <repo> <issue> --reason \"...\"` "
            "then `remove` + `add` dispatches fresh work (#3339)."
        )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # #3931 rides the SAME evidence as `refused_policy`/`refused_premise`
    # above — the drive's own `drive_exited` reason — for the THIRD
    # permanent shape: `coord.drive.decide` marks a `needs_decomposition`
    # work row with `NEEDS_DECOMPOSITION_MARKER` (coord.models) when the
    # worker concluded the issue itself needs epic decomposition rather than
    # one leg of work. Parks with no attempt spent, same as the other two —
    # relaunching reproduces the identical split proposal (#3922's
    # incident) UNLESS the row has gone stale since.
    #
    # #3996: this park is no longer a dead end — `coord.drive.decide`'s own
    # `needs_decomposition` branch now carries the SAME two escape hatches
    # `refused_policy`/`refused_premise` already have (an automatic
    # retarget-staleness check, or `clear-refusal`'s manual recheck), so a
    # relaunch after the coordinator actually decomposes/re-scopes the
    # issue dispatches fresh work instead of re-parking on this fossil row.
    # The remediation text here names both.
    if own_reason and is_needs_decomposition_reason(own_reason):
        reason = (
            f"{own_reason} — parking without spending an attempt (#3931); "
            "needs the coordinator, not a relaunch — decompose the issue "
            "into the proposed sub-issues (posted to the issue) and close "
            "or re-scope this one. Retargeting (rewriting the issue's "
            "title) makes the next relaunch detect the re-scope and "
            "dispatch fresh work automatically (#3996); otherwise `coord "
            "drive-queue clear-refusal` (#3339) records the recheck "
            "explicitly, then `remove` + `add` dispatches fresh work."
        )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # #4284/#4288 rides the SAME evidence as `refused_policy`/`refused_
    # premise`/`needs_decomposition` above — the drive's own `drive_exited`
    # reason — for a FOURTH permanent shape: `coord.drive.decide`'s
    # `_decide_review` marks the queue entry with `NATIVE_EVIDENCE_PARK_
    # MARKER` (coord.models) when a native-visible drive's only open review
    # finding is #4287's mechanical "native evidence missing" verdict and
    # no capability-matched machine is available for any native backend
    # right now. Parks with no attempt spent, same as the other three — a
    # worker fix round can only reproduce the identical mechanical verdict,
    # never resolve it, so relaunching one burns budget for nothing. Unlike
    # `refused_policy`/`refused_premise`/`needs_decomposition`, the
    # remediation is fleet capacity, not a retarget or a recheck assertion.
    if own_reason and is_native_evidence_park_reason(own_reason):
        reason = (
            f"{own_reason} — parking without spending an attempt (#4284); "
            "needs the coordinator, not a relaunch — add or un-pause a "
            "capability-matched machine (macos/windows/gtk) for this repo, "
            "or dispatch the native-evidence capture by hand and post the "
            "coord:event=native_evidence comment yourself, then `coord "
            "drive-queue remove` + `add` for a fresh queue row once done."
        )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # #2977: `coord assign` exited because `_gh`'s pre-call guard found a
    # shared GitHub rate-limit backoff already active and skipped the call
    # entirely (`GhRateLimitError(from_cache=True)`) — no `gh` call was ever
    # attempted for this launch. That is neither a permanent refusal (the
    # `is_policy_refusal_reason`/`is_gate_a_refusal_reason` shapes above —
    # nothing about the ISSUE was rejected) nor a genuine dispatch failure
    # (the generic `_dispatch_produced_nothing` note below, which would
    # spend an attempt): it is a fleet-wide, known-duration condition this
    # entry had nothing to do with. Parks WITHOUT spending an attempt
    # (`Reconcile.updates` carries no `attempts` key, same as every other
    # park above) — the wall-clock `until=` timestamp
    # `github_ops.format_throttle_skip_reason` embedded in `own_reason` is
    # what lets `plan_tick`'s parked-entry sweep resume it the moment the
    # backoff clears, with no live re-check and no operator action, unlike
    # the gate_a/policy parks just above which need one.
    if own_reason and is_throttle_skip_reason(own_reason):
        reason = (
            f"{own_reason} — parking without spending an attempt; the queue "
            "resumes it automatically once the backoff clears, no operator "
            "needed (#2977)"
        )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # #4353: the SAME "fleet-wide, self-clearing, this entry had nothing to
    # do with it" shape as the #2977 throttle-skip park just above, for
    # `coord.dispatch.route_work_by_test_reservation`'s refusal (#4130):
    # every candidate machine was reserved for the ONE sole-capability Test
    # leg it exists to protect, which clears the instant that leg finishes —
    # typically minutes, not an operator-fixable condition at all. Before
    # this, the refusal reached here as a bare non-zero exit indistinguishable
    # from a genuine dispatch-layer crash, so it fell through to the generic
    # `_dispatch_produced_nothing` accounting below and spent an attempt —
    # two independent rows (quadraui#1943, quadraui#3253) each burned their
    # whole 2-attempt budget on it within minutes and parked `NEEDS OPERATOR`
    # for a condition that had already cleared by the time anyone looked.
    # Parks WITHOUT spending an attempt; `plan_tick`'s parked-entry sweep
    # resumes it on its own once `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS` has
    # passed (see that check, just below the #2977 one it sits next to) —
    # no live re-check needed, unlike #4004's `credential_blocked`, because
    # the reservation is re-evaluated for free the next time `coord drive`
    # actually tries to dispatch.
    if own_reason and is_test_reservation_refusal_reason(own_reason):
        reason = (
            f"{own_reason} — parking without spending an attempt; the "
            "reservation is expected to clear on its own once the Test leg "
            "it protects finishes, so the queue retries after a backoff "
            "with no operator needed (#4353)"
        )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # Rides the SAME "fleet-wide, self-clearing, this entry had nothing to
    # do with it" shape as the Test-reservation park just above, for
    # `AgentServer.assign`'s low-disk refusal (coord/agent.py): the
    # free-space floor it checks is this MACHINE's, not this row's, and
    # clears the moment clean-up (or an operator) frees space, never
    # something a fix to this row's own issue could change. `coord.
    # dispatch.dispatch()` recognises `cargo_cache.LOW_DISK_HOLD_MARKER` in
    # the agent's 400 body and raises `DispatchRefused`, so it reaches here
    # as `own_reason` with the marker intact. Parks WITHOUT spending an
    # attempt; `plan_tick`'s parked-entry sweep resumes it on its own once
    # `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS` has passed (see the matching
    # check next to the Test-reservation one it sits beside) — no live
    # re-check needed, the free-space floor is re-evaluated for free the
    # next time `coord drive` actually tries to dispatch.
    if own_reason and cargo_cache.is_low_disk_hold_reason(own_reason):
        reason = (
            f"{own_reason} — parking without spending an attempt; the free "
            "disk floor is expected to clear on its own once clean-up (or "
            "an operator) frees space, so the queue retries after a "
            "backoff with no operator needed (#4484)"
        )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # #4004 rides the SAME `exit_refused` evidence as the generic `permanent`
    # branch immediately below, but reaches the OPPOSITE conclusion for ONE
    # specific `(#1844)`-shaped refusal: `check_dispatch_liveness`'s
    # `PREDICATE_MACHINE_UNHEALTHY` — a LIVE probe reading, not a config/
    # policy fact. The quadraui#2361 incident (2026-11-14): precision's
    # `/health` was intermittently slow enough to read as a dead credential,
    # `claude -p` worked fine minutes later, and nothing ever looked again —
    # the row (and #2362's `pre-req … it will never satisfy` dependents
    # behind it) sat `blocked` until an operator ran `doctor-act requeue` by
    # hand. Checked purely off `own_reason`'s own marker
    # (`coord.dispatch_liveness.is_credential_probe_refusal_reason`),
    # independent of `exit_refused` — same posture #2063/#2234/#3971 already
    # established for their own distinct-conclusion carve-outs above. Blocks
    # WITHOUT spending an attempt, same as the generic permanent branch, but
    # as a distinct `credential_blocked` outcome (never `refused`) and with
    # NONE of `_PERMANENT_BLOCK_MARKERS`' own text — so `is_permanent_block_
    # reason` reads `False` for it and `_reconcile_blocked_credential_
    # routing` (run on every later tick, mirroring #3695's Test-stage
    # routing recheck) gets a turn to self-clear it the moment any capable
    # machine probes routable again, no operator action needed.
    if own_reason and is_credential_probe_refusal_reason(own_reason):
        reason = (
            f"{own_reason} — blocking as RE-EVALUABLE, not permanent (#4004): "
            "the live probe that refused this dispatch can read differently "
            "on a later tick — the queue re-checks every tick whether any "
            "capable machine is routable and returns this row to waiting "
            "the moment one is, no attempt spent and no operator needed"
        )
        return (
            Reconcile(entry.key, "credential_blocked", reason, occupies=False),
            Blocked(
                entry.key,
                reason,
                updates={
                    "state": STATE_BLOCKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
        )

    permanent: tuple[str, str] | None = None
    if own_reason and (exit_refused or {}).get(entry.key):
        permanent = (
            "refused",
            "refused by a pre-dispatch guard, which cannot change on retry "
            "(#1844); blocking without spending an attempt",
        )
    elif own_reason and (exit_dead_end or {}).get(entry.key):
        permanent = (
            "dead_end",
            "the board row is terminal and unactionable (nothing active, no "
            "gate transition available), which cannot change on retry "
            "(#2019); blocking without spending an attempt",
        )
    if permanent is not None:
        outcome, explanation = permanent
        reason = f"{own_reason} — {explanation}"
        # `Reconcile.updates` is deliberately EMPTY, same as `exhausted`
        # below — the paired `Blocked` carries every write, applied once by
        # `TickPlan.writes()`. `attempts` is absent from BOTH: there is
        # nothing to spend, unlike `exhausted`'s Blocked which stamps the
        # final attempt count.
        return (
            Reconcile(entry.key, outcome, reason, occupies=False),
            Blocked(
                entry.key,
                reason,
                updates={
                    "state": STATE_BLOCKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
        )

    if (
        local_host is not None
        and entry.launch_host
        and entry.launch_host.lower() != local_host.lower()
    ):
        # #1870.  This tick's tmux read is LOCAL; it cannot see a session on
        # the host that actually launched this entry, so its absence here is
        # not evidence of anything.  Fail-soft exactly like an unreachable
        # probe would: occupy the slot, touch neither `state` nor `attempts`,
        # and never relaunch — the same posture #1794 established for "tmux
        # unavailable" / "no server running" / "timed out".
        reason = (
            f"drive was launched on {entry.launch_host!r}, not this host "
            f"({local_host!r}) — liveness cannot be verified from here, so "
            f"this is UNKNOWN, not dead (#1870); still occupying a slot, no "
            f"attempt spent"
        )
        return (
            Reconcile(
                entry.key,
                "unknown",
                reason,
                occupies=True,
                updates={"last_reason": reason},
            ),
            None,
        )

    age = _startup_cooldown(entry, now, grace_seconds)
    if age is not None:
        # #1794.  Launched, but not yet visible as a session and not yet
        # visible as work.  A tick that fires inside this window sees exactly
        # what a dead drive looks like, so it must not be allowed to conclude
        # anything: the entry keeps its state, keeps its attempts, and keeps
        # its slot.
        reason = (
            f"drive is still starting — launched {age:.0f}s ago, inside the "
            f"{grace_seconds:.0f}s startup grace window (#1794); "
            f"not a death, still occupying a machine"
        )
        return (
            Reconcile(
                entry.key,
                "starting",
                reason,
                occupies=True,
                updates={"last_reason": reason},
            ),
            None,
        )

    # Past the grace window (or with no launch stamp to measure), with no
    # session, no active work and nothing landed: this entry did not land the
    # work by any board-visible path. #1845/#1844: that no longer means
    # "died" — the drive may have exited deliberately, with its own reason
    # already on the audit trail. Prefer that reason when one was recorded
    # for this run; fall back to the synthesised wording (with the launch age
    # quoted, so a journal reader can tell a genuine death from a grace
    # window that was set too short) when it wasn't — e.g. no audit row at
    # all, a crash that never reached the `drive_exited` write, or a shell
    # that failed to fetch it.
    since = _startup_age(entry, now)
    launched = f", launched {since:.0f}s ago" if since is not None else ""
    # `own_reason` was already resolved above (before the cross-host/startup
    # checks) so the `refused` branch could use it; reused here unchanged —
    # a non-refusal exit reason (a genuine death that still narrated why)
    # still wins over the synthesised wording, same as #1845.

    # #1891: checked BEFORE the retry/exhausted computation below, and
    # deliberately independent of `own_reason`/`exit_refused` — it does not
    # matter WHY this drive is no longer visible (a deadline, a crash, a
    # machine reboot mid-wait); what matters is whether the board's OWN
    # current read of this entry's issue still shows nothing stronger than
    # "CI checks have not reported yet". Relaunching a fresh `coord drive`
    # right now would just observe the identical silence and wait again — so
    # this parks instead, without spending an attempt (mirrors `refused`
    # just above: `Reconcile.updates` carries the whole transition, no paired
    # `Blocked`, because unlike `refused` this is not a terminal condition —
    # see `plan_tick`'s pre-pass, which is what un-parks it).
    if facts.merge_ci_pending:
        # `merge_ci_pending_reason` also matches `CI_STUCK_PREFIX` — a
        # checks/jobs desync, a DIFFERENT shape from an honest still-running
        # check, even though `is_ci_pending_reason` folds both into the same
        # "has not reported a conclusion" park so the self-refreshing
        # disposition below (no attempt spent) stays correct either way.
        # The WORDING must not: GitHub's checks surface being wedged is not
        # something more real time resolves on its own the way a slow CI
        # run is, and the merge-queue sweep's own bounded auto-heal
        # (`coord.merge_queue.MAX_CI_STUCK_RERUNS`) hands a human the exact
        # `coord ci rerun ... --stuck` command the moment its budget is
        # exhausted — this row genuinely may still need an operator, so the
        # wording below must never claim otherwise.
        if is_ci_stuck_reason(facts.merge_ci_pending_reason):
            reason = (
                f"{facts.merge_ci_pending_reason}{launched} — parking without "
                "spending an attempt; a checks/jobs desync does not clear on "
                "its own the way a pending check does, so this may still need "
                "an operator — see the reason above, and once the "
                "merge-queue sweep's own bounded auto-heal "
                "(`coord.merge_queue.MAX_CI_STUCK_RERUNS`) is exhausted it "
                "names the exact `coord ci rerun` command for this PR's "
                "actual run/job IDs — run that, not a guessed one"
            )
        else:
            reason = (
                f"{facts.merge_ci_pending_reason or 'CI checks have not reported yet'}"
                f"{launched} — parking without spending an attempt; the queue "
                "resumes it automatically once they do, no operator needed (#1891)"
            )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # #3254: the `checks_absent` counterpart to the `merge_ci_pending` park
    # just above — same evidence source (the board's OWN current read of
    # this entry's merge gate, independent of `own_reason`/`exit_refused`),
    # OPPOSITE disposition. The four `merge_ci_pending` siblings are
    # self-refreshing: relaunching right now would just observe the
    # identical silence and wait again, so those park — no attempt spent,
    # and the queue resumes them automatically once CI reports.
    # `checks_absent` cannot self-refresh at all — a merge retry (or a fresh
    # `coord drive` launch) never re-fires the `pull_request` webhook that
    # creates a check suite for a feature branch; only a NEW COMMIT does
    # (see the issue for the proof: a rebase + force-push produced a check
    # suite within seconds, on the same branch, same workflow, same
    # machine). Parking on it would be an indefinite livelock — waiting
    # forever for an event nothing here can trigger — so this blocks
    # instead, exactly like `refused`/`dead_end` above: no attempt spent,
    # `Reconcile.updates` stays empty (the paired `Blocked` carries the
    # write), and the message names the actual remedy instead of the
    # generic "merge attempted N times without landing" wording a fall-
    # through to `retry`/`exhausted` would have produced.
    #
    # Unlike `refused`/`dead_end`, this is deliberately NOT tagged with a
    # `_PERMANENT_BLOCK_MARKERS` marker: those two causes can NEVER change
    # on retry, full stop, so `_reconcile_blocked`'s sweep must never waste
    # a live gate probe on them. `checks_absent` genuinely can change — the
    # moment a human (or anything else) pushes a new commit, the board's own
    # `merge_gate_status` reads differently on the very next build — so the
    # entry should still get `_reconcile_blocked`'s ordinary, generic
    # live-gate recheck every tick, the SAME mechanism that already resumes
    # any other re-evaluable `blocked` entry. No bespoke resume path needed.
    if facts.merge_ci_absent:
        reason = (
            f"{facts.merge_ci_absent_reason or 'CI never ran for this PR'}"
            f"{launched} — push a new commit; this gate cannot clear on "
            "retry (#3254); blocking without spending an attempt"
        )
        return (
            Reconcile(entry.key, "ci_absent", reason, occupies=False),
            Blocked(
                entry.key,
                reason,
                updates={
                    "state": STATE_BLOCKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
        )

    # #2858: the board's `issues` cache row behind `facts.landed`'s negative
    # half (`facts.closed`) can itself be stale — `coord.serve_app.
    # _sync_issues_tick` runs on a slow (300s default) cadence and can be
    # starved for tens of minutes by a shared `gh` rate-limit backoff
    # (:mod:`coord.github_throttle`) that faster pollers keep re-arming. Every
    # POSITIVE witness this function has (`facts.landed`, `own_reason`,
    # `live_prereq_terminal`) was already checked above and would have
    # returned `done` — reaching here means none of them confirmed a landing,
    # which is NOT the same as a fresh, trustworthy "still open". Spending a
    # retry/exhausted attempt on a false negative reproduces #2850's own
    # shape (a landed issue's queue entry gets churned instead of settling)
    # through a different door — the stale cache, not the requeue logic
    # #2850 fixed. Park instead: no attempt spent, re-checked every tick
    # exactly like the `merge_ci_pending` park just above, and it resolves
    # itself the moment the cache catches up (or a later tick's live re-check
    # succeeds).
    if _issue_cache_stale(facts, now):
        # `_issue_cache_stale` only returns True when both are set — see its
        # docstring — so this subtraction is safe without another None guard.
        age = now - facts.issue_synced_at
        reason = (
            f"issue cache is stale ({age / 60:.0f}m old) — cannot confirm "
            f"this issue is still open, so not spending an attempt on it "
            f"(#2858); parking until the next tick sees a fresher read"
        )
        return (
            Reconcile(
                entry.key,
                "parked",
                reason,
                occupies=False,
                updates={
                    "state": STATE_PARKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
            None,
        )

    # #2273: was there ever a board-visible assignment for THIS launch? A
    # `True` here does not change whether an attempt is spent (see
    # DISPATCH_FAILURE_MIN_BACKOFF_SECONDS's comment for why exempting this
    # class outright was considered and deferred) — it widens the SPACING
    # before the next attempt (`_retry_backoff_reason`, applied by
    # `plan_tick`'s waiting walk) and names the fact plainly in both the
    # `retry` and `exhausted` wording, so an operator reading `last_reason`
    # — or the escalation this produces once the budget IS exhausted — sees
    # "no assignment was ever created" instead of a bare exit code that
    # could mean anything.
    #
    # #2424: EXCEPT when `own_reason` already names a merge-gate block
    # ("merge attempted N times without landing", a stale smoke verdict, red
    # CI, ...) — a relaunch whose only job is retrying the Merge stage
    # dispatches no new assignment BY DESIGN (Work/Test/Review already
    # completed; there is nothing left to dispatch), so the comparison above
    # reads exactly like a dispatch failure even though it plainly is not.
    # The generic note is additive evidence for when nothing more specific is
    # known; it must never be layered on top of a reason that already
    # contradicts it — see `_is_merge_gate_block_reason` for the two live
    # escalations (claude-coordinator#2405, coord-web#2) this false-positive
    # actually produced.
    #
    # #2334: the SAME false-positive, a third shape — `own_reason` names an
    # empty-branch DONE/ADVISORY death (`_is_empty_branch_death_reason`: a
    # work row or a JIT acceptance-author row that exited with zero commits
    # on its branch). That is `coord drive` DECLINING to dispatch anything
    # further for a terminal board row it already read — a deliberate
    # choice, not an infrastructure/dispatch-layer failure — and #2334's own
    # bounded in-session retry (`DriveCounters.advisory_retries` /
    # `.acceptance_author_retries`) already spends its own dispatch attempts
    # before this reason is ever reached, so treating THIS exit as more
    # evidence of a broken dispatch layer is exactly backwards. The observed
    # incident (space-invaders#3, claude-coordinator#2531) is `own_reason`
    # itself pointing an operator at `coord retry`/`coord acceptance
    # author`, immediately followed by this note contradicting it with
    # "likely an infrastructure/dispatch-layer failure, not a code defect".
    #
    # #3239: a FOURTH shape, the same class again — `facts.work_done` is
    # `True` (some past dispatch for this issue reached `coord assign` and
    # ran a work-like assignment to `status == "done"`). Unlike the three
    # guards above, this one is NOT keyed off `own_reason` text at all: the
    # live incident this closes (claude-coordinator#3226) died on
    # `own_reason="deadline of 240m exceeded"` — a bare timeout with no
    # reason text any of #2424/#2334/#2442's classifiers could ever match —
    # while a `done`, pushed, unreviewed work row plainly sat on the board
    # the entire time. `_dispatch_produced_nothing`'s
    # `facts.last_dispatched_at < entry.launched_at` comparison cannot tell
    # "this relaunch's own dispatch crashed" apart from "an EARLIER attempt
    # already finished the work, so this relaunch correctly dispatched
    # nothing more" — only a positive, independent witness (a `done` row
    # existing at all) resolves that ambiguity, the same way `facts.merged`/
    # `facts.landed` already resolve the analogous "already fully finished"
    # case elsewhere in this function. Net effect: the note this produces
    # must never send an operator toward `drive-queue remove && add` (which
    # would discard a complete, reviewable implementation to re-run it from
    # scratch) when the real, cheaper fix is running the Test/Review/Merge
    # gates against the work that already exists — see
    # `coord/drive.py`'s Work→Test advance for why that work can stall
    # rather than reaching those gates on its own.
    #
    # All four guards now live in one place — `_is_dispatch_only_failure`
    # (#3239) — so this wording can never drift from itself across future
    # edits. `_retry_backoff_reason`'s narrower widened-backoff check
    # answers a related but not identical question; see its own docstring
    # for exactly how (and why) it diverges.
    dispatch_only = _is_dispatch_only_failure(entry, facts, own_reason)
    if not dispatch_only:
        dispatch_note = ""
    elif own_reason:
        # A clean exit that still names no assignment — `own_reason` is
        # present and already ruled out as a merge-gate block above, so the
        # confident diagnosis is warranted: the drive itself narrated a
        # death, and that death happened before `coord assign` ever ran.
        dispatch_note = (
            " — no assignment was ever created for this run (#2273): likely "
            "an infrastructure/dispatch-layer failure, not a code defect"
        )
    else:
        # #2442: a REAP, not a clean exit — the session was killed/crashed
        # and left no `own_reason` text at all, so there is nothing for
        # `_is_merge_gate_block_reason` to match against. That is not
        # evidence the cause WAS a dispatch failure; it just means this
        # branch has no way to rule one in or out. #2286 is the live
        # escalation this produced: a session parked 2.3h inside a
        # legitimate, already-diagnosed JIT-slice wait loop (#2426/#2437)
        # looked, to `_dispatch_produced_nothing` alone, identical to one
        # that never got dispatched — and got the same confident-but-wrong
        # "infrastructure/dispatch-layer failure" wording #2424 already
        # established was unreliable for the merge-gate case. Name the
        # effect (no assignment) without asserting the unknowable cause.
        dispatch_note = (
            " — no assignment was ever created for this run (#2273), and "
            "the session left no exit reason to diagnose why"
        )

    # #2363: the "claimed success, wrote nothing" signature gets a WIDER
    # ceiling than every other death reason — see `EMPTY_BRANCH_MAX_ATTEMPTS`
    # and `_is_empty_branch_death_reason`. `max()` against the passed-in
    # `max_attempts` rather than an outright override so a caller-supplied
    # `--max-attempts` larger than the #2363 default is never narrowed.
    # Additive only: any other reason (including `dispatch_only` above) still
    # uses the plain `max_attempts` ceiling, unchanged.
    empty_branch = _is_empty_branch_death_reason(own_reason)
    effective_max_attempts = (
        max(max_attempts, EMPTY_BRANCH_MAX_ATTEMPTS) if empty_branch else max_attempts
    )
    empty_branch_note = (
        f" — empty-branch DONE/ADVISORY exit (#2363): widened retry budget, "
        f"{effective_max_attempts} attempts before blocking instead of the "
        f"usual {max_attempts}"
        if empty_branch
        else ""
    )

    # #2972: the fix-round ceiling is a SEPARATE budget from `max_attempts`
    # above, checked first — see the docstring's #2972 paragraph. A relaunch
    # this entry has already earned on the `attempts` count (it may be well
    # under `effective_max_attempts`) still must not fire once its work legs,
    # summed across every past drive session, have already spent the whole
    # `pipeline.max_fix_rounds` budget: giving it another fresh
    # `--max-fix-rounds` allowance is exactly the silent-reset bug quadraui#625
    # reported. `attempts` is left UNCHANGED, same posture as `refused`/
    # `dead_end` above — nothing about spending another attempt can make more
    # budget appear, so counting one here would only make `blocked
    # attempts=N` under-report how many drive sessions this entry actually
    # ran.
    budget = total_fix_round_budget(entry, fix_round_config_default)
    # #3577: a merge-stage death with the board already showing Review
    # approved + Test passed/skipped (and CI green — `PLAN_READY` is ALL of
    # `_entry_gate_status`'s gates, not just these two) has no new work/fix
    # leg to spend in the first place — see the docstring's #3577 paragraph
    # for the incident this closes. Checked here, not folded into the
    # ceiling condition below, so the exemption is visible on its own line
    # rather than buried in a compound boolean. The reading itself prefers
    # *live_running_merge_gate* (this tick's live re-derivation) over
    # ``facts.merge_gate_status`` (the board's cached — on the daemon host,
    # ALWAYS EMPTY — reading); see `_running_merge_gate_reading`'s
    # docstring for why that order is the whole fix.
    #
    # This is a DIFFERENT predicate than the `parked`/`blocked` path's own
    # `coord.commands.drive_queue._fetch_merge_only_ready` on purpose, not
    # by oversight: `_running_merge_gate_reading` is the single authoritative
    # `coord.merge_queue.entry_gate_status`/`PLAN_READY` call `coord merge
    # --plan`/`--only` itself trusts, which already folds in Test+Review+CI.
    # `_fetch_merge_only_ready` instead layers two extra board-only reads
    # (`has_approved_review`/`has_passed_test`) on top of a narrower
    # CI-only/blocked-only live re-check, because THAT caller's live re-check
    # never asked about Test/Review in the first place. Unifying the two
    # would mean teaching one of them to re-derive evidence it doesn't need.
    #
    # #4332: `is_merge_stage_death_reason` covers both shapes (merge-gate-
    # blocked AND #4120's deadline-exit) with ONE predicate — see its own
    # docstring. The live-confirmation requirement right below is
    # unconditional either way: `own_reason`'s text is only ever the
    # trigger to go look for fresh evidence, never the evidence itself.
    own_reason_is_merge_stage_death = is_merge_stage_death_reason(own_reason)
    ceiling_exempt_merge_stage_exit = (
        own_reason_is_merge_stage_death
        and _running_merge_gate_reading(entry, facts, live_running_merge_gate)
        is False
    )
    # #4117: a SECOND, unrelated exemption — `coord.drive`'s own "review
    # requested changes after N fix round(s) this drive — stopping" give-up
    # (:func:`is_review_fix_budget_stop_reason`) is THIS drive session's
    # narrower ``--max-fix-rounds`` running out, not the issue's own
    # ``pipeline.max_review_iterations`` budget — the death message says so
    # itself ("is NOT exhausted"). Without this, the very session that
    # legitimately spent its per-drive allowance fixing an EARLIER Test
    # failure then reads here as having ALSO spent the row's lifetime #2972
    # ceiling (both are resolved from the same `effective_max_fix_rounds`
    # figure), so a relaunch that would otherwise get a fresh per-drive
    # budget and dispatch the still-unanswered review fix immediately
    # instead goes straight to a PERMANENT `(#2972)` block — exactly the
    # claude-coordinator#4117 incident (quadraui#2870): 5h13m idle with the
    # review's own budget nowhere near exhausted. Exempting it here means
    # this death falls through to the ordinary `retry` logic below. The
    # fresh `--max-fix-rounds` itself is resolved elsewhere — this check
    # only decides `retry` vs `exhausted`, not the number — by
    # `coord.commands.drive_queue._launch_argv`, which its caller hands the
    # SAME *own_reason* this function received so it can widen back to
    # `effective_max_fix_rounds` for this one shape too, instead of
    # narrowing via `remaining_fix_rounds` the way every other relaunch
    # does. Still bounded, in total, by `max_review_iterations`
    # (`_decide_review`'s own unconditional check, never bypassed by this
    # exemption).
    ceiling_exempt_review_budget_stop = is_review_fix_budget_stop_reason(own_reason)
    if (
        not ceiling_exempt_merge_stage_exit
        and not ceiling_exempt_review_budget_stop
        and remaining_fix_rounds(entry, facts, fix_round_config_default) <= 0
    ):
        # #3454: this block now DOES mean "stop" — see
        # `_PERMANENT_BLOCK_MARKERS`'s `(#2972)` entry and
        # `is_fix_round_ceiling_reason` above for the mechanics. Say so
        # explicitly rather than leaving an operator to infer it: quadraui#1077
        # showed a bare "giving up" read as "nothing more will happen or be
        # spent" while the fleet kept dispatching paid legs against the same
        # branch for hours.
        # #3463: legs run against THIS row's own baseline, not the raw
        # lifetime count — see `remaining_fix_rounds`'s docstring. Reporting
        # the raw `facts.work_leg_count` here would misstate a re-added
        # row's spend as its predecessors' lifetime total.
        row_legs = max(facts.work_leg_count - entry.legs_at_enqueue, 0)
        # #3577/#4332: when own_reason is merge-stage-shaped (either the
        # `_is_merge_gate_block_reason` shapes, or #4332's deadline-exit
        # shape) but the ceiling still fired (the live/board reading
        # confirmed the gate is NOT PLAN_READY after all), say why — the
        # same live reason `_fetch_live_running_merge_gate` already
        # carries — rather than leaving an operator to wonder why a death
        # that looked merge-stage-only didn't get the exemption.
        live_merge_reason = (
            (live_running_merge_gate_reason or {}).get(entry.key)
            if own_reason_is_merge_stage_death
            else None
        )
        gate_note = f" (merge gate: {live_merge_reason})" if live_merge_reason else ""
        # #3998: `facts.infra_failed_leg_count` is a LIFETIME figure (like
        # `facts.work_leg_count` itself — unlike `row_legs` above, there is
        # no per-row baseline to subtract it against — see `IssueFacts.
        # infra_failed_leg_count`'s docstring), so this is reported as its
        # own, separately-labelled count rather than folded into `row_legs`:
        # an operator reading "N work legs" must never have to wonder
        # whether a never-started launch is hiding inside that number.
        infra_legs = facts.infra_failed_leg_count
        infra_note = (
            f", plus {infra_legs} lifetime infra-failed launch(es) that "
            f"never started a worker session (not counted against this "
            f"row's budget)"
            if infra_legs
            else ""
        )
        # #4120/#4332: `own_reason` names this exact death as a deadline
        # timeout with review approved and Test passed already on the
        # board — i.e. the LAST drive session spent zero work/fix legs
        # discovering anything wrong; it simply ran out of its own
        # wall-clock budget watching a merge gate it cannot itself resolve.
        # Reaching THIS branch at all for that shape now means the live
        # re-derivation above did NOT confirm `PLAN_READY` (otherwise
        # `ceiling_exempt_merge_stage_exit` would already have exempted it
        # into `merge_only`, below) — e.g. the gate moved between the
        # drive's last read and this tick's live probe, or there is no live
        # probe available at all. The "#2972" ceiling marker and
        # disposition (`blocked`, no further relaunch) still apply in that
        # case, but an operator (and `coord board-doctor`) reading
        # "fix-round ceiling reached" for a row the drive's OWN last read
        # saw as nothing-left-to-fix is exactly the quadraui#3009 incident
        # this note exists to head off.
        deadline_merge_only_note = (
            " — NOTE (#4120): the triggering exit was a deadline timeout, "
            "not a failed work/fix leg; review was approved and Test had "
            "passed at that point, so this row has nothing left to fix — "
            "the open gate is merge/CI, not this ceiling; see `coord merge "
            f"--plan --repo {entry.repo}`"
            if _is_deadline_merge_only_exit_reason(own_reason)
            else ""
        )
        reason = (
            f"fix-round ceiling reached across relaunches (#2972): "
            f"{row_legs} work leg(s) already run against this row's own "
            f"budget of {budget} (1 work dispatch + "
            f"{effective_max_fix_rounds(entry, fix_round_config_default)} fix "
            f"round(s)){infra_note} — giving up rather than relaunching with "
            f"a fresh budget{dispatch_note}{gate_note}{deadline_merge_only_note}. "
            f"Stopped (#3454): no further "
            f"relaunch, gate-clear resume, or auto-dispatched stale-rebase "
            f"conflict-fix "
            f"(from any of this fleet's independent dispatchers) will fire "
            f"for this entry — `coord drive-queue remove {entry.repo} "
            f"{entry.issue}` + `add` (a fresh row, #3463: with its own fresh "
            f"budget) is the only way to give it another attempt."
        )
        return (
            Reconcile(entry.key, "exhausted", reason, occupies=False),
            Blocked(
                entry.key,
                reason,
                updates={
                    "state": STATE_BLOCKED,
                    "last_reason": reason,
                    "session_name": None,
                },
            ),
        )

    # A `waiting` entry gets no `merge_only` check at all (only `parked`/
    # `blocked` do, both frozen in `plan_tick` before the launch walk runs),
    # so an approved+green entry stuck on `attempts`-based retry would
    # compete on equal footing with brand-new Work/fix dispatch instead of
    # landing straight away. `ceiling_exempt_merge_stage_exit` has already
    # confirmed the gate reads `PLAN_READY` this tick, so attempt
    # `coord merge --only` directly, mirroring the `parked`/`blocked`
    # fast path instead of relaunching or requeuing behind anything else.
    # `attempts` stays untouched: this isn't a work/fix leg, so it cannot
    # spend one. `resumes` is the ceiling that bounds this path instead —
    # `_run_merge_only_candidates`'s fallback bumps it on every failed
    # landing attempt, the same counter and the same `MAX_BLOCKED_RESUMES`
    # cap `_reconcile_blocked`'s own oscillation check below uses, so a gate
    # that reads clear but never actually lands (base drift, a conflict)
    # cannot relaunch unbounded — it stops here once the budget is spent.
    if ceiling_exempt_merge_stage_exit:
        if entry.resumes >= MAX_BLOCKED_RESUMES:
            reason = (
                f"{own_reason} — merge gate still reads clear, but this row "
                f"has already been auto-resumed {entry.resumes} time(s) via "
                "the merge-only fast path without landing — staying blocked "
                "rather than relaunching unbounded; look at what keeps this "
                f"from actually merging (base drift, a conflict), not just "
                f"the gate reading{dispatch_note} — once fixed: "
                f"`{_blocked_resume_ceiling_remedy_command(entry)}` (#4310)"
            )
            return (
                Reconcile(entry.key, "oscillating", reason, occupies=False),
                Blocked(
                    entry.key,
                    reason,
                    updates={
                        "state": STATE_BLOCKED,
                        "last_reason": reason,
                        "session_name": None,
                    },
                ),
            )
        reason = (
            f"{own_reason} — merge gate reads clear right now (Test/Review/CI "
            "already satisfied), so attempting `coord merge --only` directly "
            "from this tick instead of relaunching or requeuing behind new "
            f"work (#3786){dispatch_note}"
        )
        return Reconcile(entry.key, "merge_only", reason, occupies=False), None

    review_budget_note = (
        " — review-fix-budget stop (#4117): this drive's own "
        "--max-fix-rounds ran out, not the issue's max_review_iterations "
        "budget, so the #2972 lifetime ceiling is exempted here and the "
        "relaunch is budgeted from this row's own per-drive allowance "
        "rather than the lifetime remainder"
        if ceiling_exempt_review_budget_stop
        else ""
    )

    attempts = entry.attempts + 1
    if attempts < effective_max_attempts:
        if own_reason:
            reason = (
                f"{own_reason} (attempt {attempts}/{effective_max_attempts}) — "
                f"requeued at position {entry.position}"
                f"{dispatch_note}{empty_branch_note}{review_budget_note}"
            )
        else:
            reason = (
                f"drive session died without landing the work"
                f"{launched} (attempt {attempts}/{effective_max_attempts}) — "
                f"requeued at position {entry.position}"
                f"{dispatch_note}{empty_branch_note}"
            )
        return (
            Reconcile(
                entry.key,
                "retry",
                reason,
                occupies=False,
                updates={
                    "state": STATE_WAITING,
                    "attempts": attempts,
                    "last_reason": reason,
                    "session_name": None,
                    # #2273 (post-review): the fixed backoff-window anchor —
                    # written HERE, at the moment the death is recorded, and
                    # nowhere else, so the deferral that paces the NEXT
                    # launch (`plan_tick`'s `_backoff_reason`) cannot move
                    # its own clock by re-persisting `last_reason` on a later
                    # tick. `None` when `now` is unavailable (a pure-logic
                    # caller with no clock) — `_retry_backoff_reason`
                    # degrades that identically to "no backoff" already.
                    "retry_backoff_at": now,
                },
            ),
            None,
        )

    if own_reason:
        reason = (
            f"{own_reason} ({attempts}/{effective_max_attempts} attempts) — "
            f"giving up{dispatch_note}{empty_branch_note}"
        )
    else:
        reason = (
            f"drive session died without landing the work"
            f"{launched} {attempts}/{effective_max_attempts} times — giving up"
            f"{dispatch_note}{empty_branch_note}"
        )
    return (
        Reconcile(entry.key, "exhausted", reason, occupies=False),
        Blocked(
            entry.key,
            reason,
            updates={
                "state": STATE_BLOCKED,
                "attempts": attempts,
                "last_reason": reason,
                "session_name": None,
            },
        ),
    )


# ── `blocked` reconciliation (#2230) ─────────────────────────────────────────


def _blocked_gate_reading(
    entry: QueueEntry,
    facts: IssueFacts,
    live_blocked_gate: Mapping[str, bool] | None,
) -> bool | None:
    """Whether #2230's sweep currently has evidence about *entry*'s gate.

    ``True``  — confirmed still shut, leave it alone.
    ``False`` — confirmed clear now, resume it.
    ``None``  — no evidence either way; leave it alone (never guess).

    Two sources, checked in order, the first one present wins:

    * *live_blocked_gate* — a FRESH, single-entry re-derivation the shell
      took THIS tick, via the same ``coord.merge_queue.entry_gate_status``
      ``coord merge --plan``/``--only`` call, against the SAME live backend
      (see ``coord.commands.drive_queue._fetch_live_blocked_gate``). This is
      what actually fires in production: the daemon-host tick — the only
      host `coord drive-queue tick` ever runs on — reads the local DB
      directly and never computes a ``merge_plan`` section at all (mirrors
      exactly the gap #2182 closed for ``parked``; see
      ``_fetch_live_ci_gate``'s docstring), so without this override the
      sweep would have no evidence whatsoever on the one lane that matters.
    * ``facts.merge_gate_status`` — the passive board reading, free on any
      lane that DOES serve a ``merge_plan`` section (a thin client's live
      ``/board``). ``PLAN_READY`` reads as cleared; any other non-empty
      status (``BLOCKED``/``MERGING``/``MERGED``/``NEEDS_ATTENTION``) reads
      as still shut; ``''`` (no merge-queue row at all right now) is no
      evidence.
    * ``facts.merge_ci_pending`` — #1891's narrower CI-only signal, consulted
      last as a final "still shut" fallback for a board that populated that
      field but not (yet) `merge_gate_status` (e.g. an older payload shape in
      a test, or a partial section). It can only ever confirm "still shut",
      never "cleared" — it was never designed to answer the general question.
    """
    live = (live_blocked_gate or {}).get(entry.key)
    if live is not None:
        return live
    if facts.merge_gate_status:
        return facts.merge_gate_status != PLAN_READY
    if facts.merge_ci_pending:
        return True
    return None


# #3460: the separator this module uses whenever it needs to layer a
# fresh, THIS-TICK-ONLY note (the #2806 "could not be read" verdict below,
# or :func:`_reconcile_blocked`'s own "confirmed still shut" gate detail) on
# top of a `blocked` entry's ORIGINAL block cause, without ever destroying
# that cause the way a bare ``last_reason: reason`` overwrite used to
# (claude-coordinator#3460, quadraui#1081: the #2806 write below replaced a
# #2972 fix-round-ceiling give-up's own text outright, and every later
# tick's `is_permanent_block_reason`/`is_fix_round_ceiling_reason`/
# `is_pre_dispatch_block_reason` classification — which reads ONLY
# `last_reason` — could then never recognise the row again).
# :func:`_strip_blocked_gate_probe_note` removes any note a PREVIOUS tick
# appended this same way before a new one is computed, so an unchanged
# verdict across many ticks rewrites the identical string rather than
# growing it forever.
_BLOCKED_GATE_PROBE_NOTE_SEP = " — this tick's merge-gate probe: "

# #3695: the Test-stage routing sibling of `_BLOCKED_GATE_PROBE_NOTE_SEP`,
# used by `_reconcile_blocked_test_routing`'s oscillating branch for the
# identical reason `_with_blocked_gate_probe_note` exists: a review of this
# issue's first cut found that branch's `reason` text replaced
# `entry.last_reason` wholesale, stripping the `(#1672)`/`(#2019)` markers
# `is_test_stage_routing_dead_end_reason`/`is_permanent_block_reason` need to
# keep recognising the row — so the VERY NEXT tick, this module no longer
# saw it as a Test-routing dead end OR as permanent at all, and handed it to
# `_reconcile_blocked`'s unrelated merge-gate path instead. A dedicated
# separator (rather than reusing `_BLOCKED_GATE_PROBE_NOTE_SEP`) keeps the
# two probe notes from ever colliding if a row somehow carried both.
_TEST_ROUTING_PROBE_NOTE_SEP = " — this tick's Test-stage routing recheck: "


def _strip_test_routing_probe_note(text: str | None) -> str:
    """*text* with any :data:`_TEST_ROUTING_PROBE_NOTE_SEP`-delimited note a
    previous tick appended (via :func:`_with_test_routing_probe_note`)
    removed, leaving only the entry's original `(#1672)`/`(#2019)` dead-end
    cause intact."""
    base, _sep, _note = (text or "").partition(_TEST_ROUTING_PROBE_NOTE_SEP)
    return base.rstrip()


def _with_test_routing_probe_note(original: str | None, note: str) -> str:
    """*original* (an entry's ``last_reason``) with *note* — this tick's
    Test-stage routing recheck finding — appended, after first stripping any
    note an earlier tick appended the same way. The original `(#1672)`/
    `(#2019)` markers are NEVER discarded, mirroring
    :func:`_with_blocked_gate_probe_note` — see :data:`_TEST_ROUTING_PROBE_NOTE_SEP`
    for the incident this avoids.
    """
    base = _strip_test_routing_probe_note(original)
    return f"{base}{_TEST_ROUTING_PROBE_NOTE_SEP}{note}" if base else note


def test_routing_recovery_unconfirmed_reason(
    previous_reason: str | None, detail: str
) -> str:
    """The ``last_reason`` to put back on a row whose Test-stage routing
    recheck read clear but whose follow-up ``test_state`` reset could NOT be
    confirmed — *detail* says what was observed instead (the reset raised,
    matched no assignment row, or the re-read still found a `test_state`
    set).

    A `test_routing_recovered` reconcile is only half the self-clear: the
    queue row goes back to `waiting`, but the parent work assignment's own
    `test_state`/`test_reason` have to be cleared too (that write lives in
    the shell, outside the plan, because `update_drive_queue_entry` can
    reach no table but the queue's own). When that second half is not
    observed to have landed, the row must go back to `blocked` carrying
    THIS text rather than keep the recovered wording — reporting a recovery
    nobody observed is the #2096 defect, and a row left `waiting` on a
    still-poisoned Test gate just dead-ends again with its audit trail
    claiming it healed.

    *previous_reason* is the row's PRE-tick cause, so the `(#1672)`/
    `(#2019)` markers `is_test_stage_routing_dead_end_reason` and
    `is_permanent_block_reason` classify on survive: the finding is layered
    via :func:`_with_test_routing_probe_note`, never written in place of the
    cause.
    """
    note = (
        "read CLEAR, but clearing this issue's own Test-stage state was "
        f"NOT confirmed ({detail}) — staying "
        "blocked rather than reporting a self-clear that did not happen "
        "(#2096). Run `coord diagnose <repo> <issue> --stage test --reset` "
        "to clear it by hand, or look at why that write is failing"
    )
    return _with_test_routing_probe_note(previous_reason, note)


def _strip_blocked_gate_probe_note(text: str | None) -> str:
    """*text* with any :data:`_BLOCKED_GATE_PROBE_NOTE_SEP`-delimited note a
    previous tick appended (via :func:`_with_blocked_gate_probe_note`)
    removed, leaving only the entry's original block cause."""
    base, _sep, _note = (text or "").partition(_BLOCKED_GATE_PROBE_NOTE_SEP)
    return base.rstrip()


def _with_blocked_gate_probe_note(original: str | None, note: str) -> str:
    """*original* (an entry's ``last_reason``) with *note* — this tick's
    gate-probe finding — appended, after first stripping any note an
    earlier tick appended the same way (see :data:`_BLOCKED_GATE_PROBE_NOTE_SEP`).

    The entry's own original cause is NEVER discarded: when there is one,
    *note* is layered on top of it, never in place of it; when there is
    none (``original`` empty), *note* stands alone.
    """
    base = _strip_blocked_gate_probe_note(original)
    return f"{base}{_BLOCKED_GATE_PROBE_NOTE_SEP}{note}" if base else note


def _reconcile_blocked_unreadable(
    entry: QueueEntry, live_blocked_unreadable: Mapping[str, str] | None
) -> Reconcile | None:
    """#2806: the other half of a ``None`` :func:`_blocked_gate_reading` —
    "I could not read this entry's gate" as opposed to "I read it and it is
    still shut". Before this, both collapsed into the SAME silent ``None``
    from :func:`_reconcile_blocked`, indistinguishable to an operator: a
    `blocked` entry with a real branch/PR whose live probe simply failed
    this tick (an exception, a merge-queue row not enqueued yet — see
    :func:`coord.commands.drive_queue._fetch_live_blocked_gate`'s docstring
    for the mechanics) rendered EXACTLY like one the probe genuinely
    re-confirmed still shut, and — because neither case ever wrote anything
    — a run of bad luck across every tick looked identical to a gate that
    truly never cleared. vimcode#555 sat `blocked` across four ticks this
    way with its merge gate fully clear the whole time.

    Returns ``None`` (render exactly as before #2806) when
    *live_blocked_unreadable* carries no note for this key — the shell's
    probe was never even attempted for this entry this tick (not a
    re-evaluable target at all, or the WHOLE sweep failed closed before
    reaching any entry), OR the entry's OWN cause is #2589's pre-dispatch
    shape (:func:`is_pre_dispatch_block_reason` — no branch/PR was ever
    created, so there will never be anything for the live probe to read; a
    "could not read" note there would be actively misleading, implying a
    retry might help) AND the shell found no actual merge-queue evidence
    contradicting that text — the pre-#2806 shape, still silent exactly as
    before. That suppression is applied by the shell
    (:func:`coord.commands.drive_queue._fetch_live_blocked_gate`), not here:
    #2635 already established that this text classification is per-RUN, not
    per-ENTRY, and can be wrong (a retry's own launch dispatched nothing
    purely because an earlier attempt's work was still in flight, leaving a
    real branch/PR behind) — this function only ever sees whatever key the
    shell decided to hand it, so a `live_blocked_unreadable` entry present
    here has ALREADY survived that check.

    Otherwise the shell's probe WAS attempted, targeted this exact entry,
    and still came back with no key — carried here as a short human-readable
    reason (`"no merge-queue row yet"`, `"no PR number yet"`, an exception
    summary, …). That is new, actionable information: unlike a confirmed
    still-shut gate, a failed probe says nothing about whether the entry is
    actually landable — the very case #2350's `merge_only` fast path exists
    for might be sitting one probe retry away. So this writes `last_reason`
    (visible on `coord drive-queue list`/`status`) and escalates
    (:func:`coord.commands.drive_queue._escalate`, mirroring the
    `oscillating` outcome's own channel — #2230's "no second alert channel"
    posture) every tick the condition holds, the same posture `oscillating`
    already takes for its own distinct-from-silence signal.

    #3460: this write no longer REPLACES `last_reason` wholesale — it
    layers the probe note on top of whatever cause was already recorded
    (:func:`_with_blocked_gate_probe_note`), so a #2972 fix-round-ceiling
    give-up (or any other marker/classifier text a later tick needs to
    recognise this row by) survives an unreadable probe intact. Before this,
    the incident's own root cause — the #2806 self-heal above can never
    enqueue a row whose Work fails the review/smoke gates, so exactly the
    entries most worth confirming "still shut" were the ones perpetually
    reported "unreadable" — compounded with a SECOND bug: every such tick
    also erased the real cause it was reporting on.
    """
    note = (live_blocked_unreadable or {}).get(entry.key)
    if not note:
        return None
    probe_note = (
        f"{entry.key}'s merge gate could not be read this tick ({note}) — "
        f"this is {_UNCONFIRMED_BLOCK_MARKER}; "
        "#2230's sweep will try again next tick rather than guessing (#2806)"
    )
    reason = _with_blocked_gate_probe_note(entry.last_reason, probe_note)
    return Reconcile(
        entry.key,
        "gate_unreadable",
        reason,
        occupies=False,
        updates={"last_reason": reason},
    )


def _reconcile_blocked_test_routing(
    entry: QueueEntry,
    now: float | None,
    live_test_routing_clear: Mapping[str, bool] | None,
    live_test_routing_reason: Mapping[str, str] | None,
) -> Reconcile | None:
    """#3695: re-check a Test-stage routing dead end — fleet state, not a
    permanent cause — on every tick, and self-clear it the moment a
    capability-matched machine is both routable and healthy again.

    `is_permanent_block_reason` classifies EVERY `(#2019)` dead end as
    permanent, including `test_stage_blocked` (`coord.dead_end`'s shape 2):
    correct for the common case (no machine ever *declares* the needed
    capability — a config problem no amount of re-checking fixes), wrong for
    the fleet-state case this issue is about — a machine that was merely
    busy, briefly failed a `/health` probe, or was paused/cordoned at
    dispatch time, all of which can self-clear within minutes. Before this,
    BOTH shapes stayed `blocked` forever, requiring an operator to run
    `coord diagnose <repo> <issue> --stage test --reset` by hand — 27 such
    resets since August, per the issue.

    Called BEFORE `_reconcile_blocked` in `plan_tick`'s `STATE_BLOCKED`
    chain, deliberately: `_reconcile_blocked` bails out immediately on
    `is_permanent_block_reason`, which a `(#1672)+(#2019)` routing dead end
    always satisfies, so it would never see this row at all otherwise.

    Returns ``None`` — nothing to report, nothing to write — for every entry
    except a genuine routing dead end that the shell's live re-check
    (`coord.commands.drive_queue`'s `_fetch_live_test_routing_clear`,
    composing `coord.smoke.required_caps_from_test_reason` +
    `coord.smoke.test_stage_routable_now` — the SAME capability/pause/
    cordon/cap-check logic dispatch-time `rank_smoke_machines` already uses,
    per #2096/#2085's "one question, one answer") has CONFIRMED is now
    routable again:

    * `is_test_stage_routing_dead_end_reason(entry.last_reason)` is
      ``False`` — not this cause at all (a guard refusal, a fix-round
      ceiling, an `after=` block, `test_stage_human_attended`, or the
      #2272 mute-smoke-legs sibling) — permanently out of scope, exactly as
      the issue requires;
    * the shell has no opinion for this key at all (`live_test_routing_clear`
      carries no entry) — the thin-client board-daemon case, or a sweep that
      failed closed before reaching this row (same fail-open-per-entry/
      fail-closed-overall contract as `_fetch_live_blocked_gate`);
    * the shell's live re-check says still NOT routable — still no
      capability-matched machine under cap, or one exists but its probed
      health disagrees with its declared capabilities;
    * the recheck IS confirmed clear, but this row's own `reason_at` is
      younger than :data:`TEST_STAGE_ROUTING_RECHECK_GRACE_SECONDS` — #2133's
      capture stamp, reused here (no new column) exactly as
      `_park_reading_age` reuses it — so a single flapping machine cannot
      bounce the SAME row open and shut inside one grace window; the next
      tick after the window re-confirms the clear and then writes.

    Only the fourth, fully-confirmed-and-settled case does anything else: it
    clears the block (same effect as the operator's `--reset`) and returns
    the row to `waiting` with a fresh attempt budget, mirroring
    `_reconcile_blocked`'s own `resumed` outcome shape. The caller
    (`plan_tick`) folds this outcome into the same #3536 anti-storm stagger
    `_reconcile_blocked`'s `resumed`/`merge_only` outcomes already get — a
    fleet-wide health recovery can clear many routing-blocked rows on the
    same tick, which is exactly the synchronized-poll shape #3536 exists to
    throttle.
    """
    if not is_test_stage_routing_dead_end_reason(entry.last_reason):
        return None
    clear = (live_test_routing_clear or {}).get(entry.key)
    if not clear:
        return None
    age = _park_reading_age(entry, now)
    if age is not None and age < TEST_STAGE_ROUTING_RECHECK_GRACE_SECONDS:
        return None
    live_reason = (live_test_routing_reason or {}).get(entry.key) or (
        "a capability-matched machine is now free and healthy"
    )
    if entry.resumes >= MAX_BLOCKED_RESUMES:
        # #3695 review: this write must NEVER replace `entry.last_reason`
        # wholesale — doing so strips the `(#1672)`/`(#2019)` markers
        # `is_test_stage_routing_dead_end_reason`/`is_permanent_block_reason`
        # both need to keep classifying this row correctly on every LATER
        # tick. `_with_test_routing_probe_note` layers this tick's finding on
        # top of the original cause instead (same convention as
        # `_with_blocked_gate_probe_note`) — see
        # :data:`_TEST_ROUTING_PROBE_NOTE_SEP` for the incident this avoids.
        probe_note = (
            f"{entry.key}'s Test-stage routing reads clear again "
            f"({live_reason}), but this entry has already been auto-resumed "
            f"{entry.resumes} time(s) and dead-ended on the routing block "
            "every time — staying blocked rather than oscillating (#2230, "
            "#3695); look at what keeps re-blocking it, not just this tick's "
            "fleet reading — once fixed: "
            f"`{_blocked_resume_ceiling_remedy_command(entry)}` (#4310)"
        )
        reason = _with_test_routing_probe_note(entry.last_reason, probe_note)
        if reason == entry.last_reason:
            # Nothing new to report — same finding as an earlier tick
            # already recorded; skip the write rather than re-stamping an
            # identical string forever.
            return None
        return Reconcile(
            entry.key,
            "oscillating",
            reason,
            occupies=False,
            updates={"last_reason": reason},
        )
    reason = (
        f"{entry.key}'s Test-stage routing dead end has self-cleared: "
        f"{live_reason} — resuming from blocked without an operator "
        f"`coord diagnose --stage test --reset`, attempt budget reset "
        f"(resume {entry.resumes + 1}/{MAX_BLOCKED_RESUMES}) (#3695)"
    )
    return Reconcile(
        entry.key,
        "test_routing_recovered",
        reason,
        occupies=False,
        updates={
            "state": STATE_WAITING,
            "attempts": 0,
            "resumes": entry.resumes + 1,
            "last_reason": reason,
        },
    )


# #4004: the credential-probe-refusal sibling of `_TEST_ROUTING_PROBE_NOTE_SEP`
# above — a separate separator so the two probe notes can never collide if a
# row somehow carried both markers.
_CREDENTIAL_ROUTING_PROBE_NOTE_SEP = " — this tick's credential-routing recheck: "


def _strip_credential_routing_probe_note(text: str | None) -> str:
    """*text* with any :data:`_CREDENTIAL_ROUTING_PROBE_NOTE_SEP`-delimited
    note a previous tick appended (via
    :func:`_with_credential_routing_probe_note`) removed, leaving only the
    entry's original `is_credential_probe_refusal_reason` cause intact."""
    base, _sep, _note = (text or "").partition(_CREDENTIAL_ROUTING_PROBE_NOTE_SEP)
    return base.rstrip()


def _with_credential_routing_probe_note(original: str | None, note: str) -> str:
    """*original* (an entry's ``last_reason``) with *note* — this tick's
    credential-routing recheck finding — appended, after first stripping any
    note an earlier tick appended the same way. The original cause (and its
    :data:`coord.dispatch_liveness.CREDENTIAL_PROBE_REFUSAL_MARKER`) is
    NEVER discarded, mirroring :func:`_with_test_routing_probe_note`.
    """
    base = _strip_credential_routing_probe_note(original)
    return f"{base}{_CREDENTIAL_ROUTING_PROBE_NOTE_SEP}{note}" if base else note


def _reconcile_blocked_credential_routing(
    entry: QueueEntry,
    now: float | None,
    live_credential_routing_clear: Mapping[str, bool] | None,
    live_credential_routing_reason: Mapping[str, str] | None,
) -> Reconcile | None:
    """#4004: re-check a Work-dispatch credential-probe refusal — fleet
    state (a live `/health`/credential probe reading), not a permanent
    cause — on every tick, and self-clear it the moment a capable machine
    probes routable again.

    The Work-stage sibling of :func:`_reconcile_blocked_test_routing`
    (#3695), same shape throughout: `coord.dispatch_liveness.check_dispatch_
    liveness`'s `PREDICATE_MACHINE_UNHEALTHY` refusal is a LIVE probe
    reading that routinely clears within minutes (quadraui#2361,
    2026-11-14: precision's `/health` was intermittently slow, `claude -p`
    worked fine minutes later) — yet reached here as an ordinary
    `(#1844)`-shaped `EXIT_DISPATCH_REFUSED`, which `_reconcile_running`'s
    own early branch now (#4004) recognises by `own_reason`'s marker and
    routes to THIS re-evaluable `blocked` shape instead of the generic
    permanent one. Nothing re-examined it before this existed — the row,
    and every `after=` dependent behind it (#2362's own re-check), stayed
    blocked until an operator ran `coord drive-queue doctor-act requeue`
    by hand.

    Returns ``None`` — nothing to report, nothing to write — for every
    entry except a genuine credential-probe refusal
    (`is_credential_probe_refusal_reason(entry.last_reason)`) the shell's
    live re-check (`live_credential_routing_clear`) has CONFIRMED is now
    routable again, past its own recheck grace window
    (:data:`CREDENTIAL_ROUTING_RECHECK_GRACE_SECONDS`) — identical
    structure to `_reconcile_blocked_test_routing`; see its docstring for
    the full case breakdown (no evidence, still refused, inside grace,
    past `MAX_BLOCKED_RESUMES`).
    """
    if not is_credential_probe_refusal_reason(entry.last_reason):
        return None
    clear = (live_credential_routing_clear or {}).get(entry.key)
    if not clear:
        return None
    age = _park_reading_age(entry, now)
    if age is not None and age < CREDENTIAL_ROUTING_RECHECK_GRACE_SECONDS:
        return None
    live_reason = (live_credential_routing_reason or {}).get(entry.key) or (
        "a capable machine now probes routable again"
    )
    if entry.resumes >= MAX_BLOCKED_RESUMES:
        # #3695 review's same ceiling, same layering convention — see
        # `_reconcile_blocked_test_routing`'s identical branch for why a
        # wholesale `last_reason` replacement would be wrong here too.
        probe_note = (
            f"{entry.key}'s credential-probe refusal reads clear again "
            f"({live_reason}), but this entry has already been auto-resumed "
            f"{entry.resumes} time(s) and dead-ended on this same refusal "
            "every time — staying blocked rather than oscillating (#2230, "
            "#4004); look at what keeps re-refusing it, not just this "
            "tick's fleet reading — once fixed: "
            f"`{_blocked_resume_ceiling_remedy_command(entry)}` (#4310)"
        )
        reason = _with_credential_routing_probe_note(entry.last_reason, probe_note)
        if reason == entry.last_reason:
            return None
        return Reconcile(
            entry.key,
            "oscillating",
            reason,
            occupies=False,
            updates={"last_reason": reason},
        )
    reason = (
        f"{entry.key}'s credential-probe refusal has self-cleared: "
        f"{live_reason} — resuming from blocked without an operator "
        f"action, attempt budget reset (resume {entry.resumes + 1}/"
        f"{MAX_BLOCKED_RESUMES}) (#4004)"
    )
    return Reconcile(
        entry.key,
        "credential_routing_recovered",
        reason,
        occupies=False,
        updates={
            "state": STATE_WAITING,
            "attempts": 0,
            "resumes": entry.resumes + 1,
            "last_reason": reason,
        },
    )


def _reconcile_blocked_unreachable(
    entry: QueueEntry,
    facts: IssueFacts,
    live_blocked_gate: Mapping[str, bool] | None = None,
    live_blocked_unreadable: Mapping[str, str] | None = None,
) -> Reconcile | None:
    """Auto-heal a `blocked` entry wedged in the #2944 guaranteed-false wait.

    `_reconcile_blocked_after` (#2935) owns every row whose `last_reason`
    still carries an unsatisfiable-`after=` marker. This function owns the
    rows that reach `blocked` on a merge-gate probe with no such marker,
    whose `last_reason` is instead the probe's own "no merge-queue row for
    this entry... #2806" sentence. Nothing else ever re-probes that shape
    when it is genuinely ledger-wedged: `_reconcile_blocked`'s merge gate
    has no branch to read, so #2230's sweep re-stamps the same unreadable
    verdict every tick, forever, and the only exit is an operator's `coord
    drive-queue remove` + `add`. This function is that same remove+add,
    firing automatically — but ONLY once the board itself, not just the
    attempts ledger, confirms there is nothing for a reset to clobber.

    Gated on :func:`is_unreachable_wait_shape` — the same ledger-shape
    predicate behind `detect_unreachable_waits`' `alert:`/WARN line, so this
    function and that one agree on what "wedged" means instead of each
    keeping a copy that can drift. What this function does NOT share with it
    is :func:`is_unreachable_wait`'s `UNREACHABLE_WAIT_MIN_DEFERRALS` grace
    window: `deferrals` is frozen once a row leaves `waiting`, so a row that
    raced straight from `waiting` to `blocked` sits at `deferrals=0` for as
    long as it stays wedged, and gating the heal on that counter would leave
    exactly that population wedged forever. What replaces it is live
    evidence, which matures immediately instead of accumulating: a reset
    requires *this* tick's gate probe to have been attempted and come back
    with nothing to read (a *live_blocked_unreadable* note for this key —
    the same input `_reconcile_blocked_unreadable` keys off, and the wedge's
    defining symptom: a probe with no branch to read, re-stamping the same
    verdict every tick), AND :func:`_blocked_gate_reading` to have no
    verdict at all (``None``). A ``True`` reading means the merge queue
    really does hold a row for this entry, so the gate is a genuine wait
    rather than a wedge; a ``False`` reading means `_reconcile_blocked` is
    about to resume the entry on its own, which is strictly better than a
    reset. Both of those mature on the tick they are observed, so the
    recovery bound is one tick for every sub-population — including the
    `deferrals == 0` rows a counting window could never reach.

    `is_unreachable_wait_shape` covers two distinct shapes, though, and this
    function only ever acts on one of them: it additionally requires
    ``entry.attempts == 0`` — the never-dispatched shape — and leaves the
    `attempts > 0` dispatch-failure shape alone entirely, because
    `_reconcile_blocked` below already owns that one (its
    `_blocked_gate_reading` resume re-launches the entry the moment the
    gate reads clear, and its `_reconcile_blocked_unreadable` call reports a
    failed probe distinctly); a reset here would preempt both with a bare
    `waiting` that triggers no immediate relaunch, which is strictly worse
    for a row that NO LONGER needs remove+add — it already has a working
    resume path.

    Even restricted to `attempts == 0`, the ledger shape alone is NOT
    sufficient to reset: a successful launch never increments `attempts` —
    only a death/failed-launch path does — so an `attempts == 0` entry can
    still have a real, in-flight PR on the board if it landed on a
    merge-gate block that itself never touches `attempts` either. Resetting
    that row to `waiting` would silently orphan a real PR and fire a
    duplicate Work dispatch. So this function additionally requires
    ``facts`` — the board-derived observation threaded through `plan_tick`,
    never the `attempts` counter — to show no work-like row of any kind for
    this issue (`active_work`, `work_done`, `merged` all false) before it
    will touch the entry.

    Returns ``None`` for every entry that fails any gate — in particular,
    for `is_permanent_block_reason`/`_is_unsatisfiable_prereq_reason`
    matches (excluded inside `is_unreachable_wait_shape`), which stay
    exactly where #1844/#2019/#2935 already put them: the permanent-block
    guard refusal, and the `after=` graph, respectively. Also bounded by
    :data:`MAX_BLOCKED_RESUMES`, the same oscillation ceiling every other
    auto-resume path in this chain respects.

    Deliberately NOT folded into the #3536 per-tick-per-repo resume stagger:
    that stagger throttles resumes that immediately drive a live `gh`
    re-check (branch head, CI status) on the very next poll — the
    synchronized-poll pattern #3536 exists to avoid. A reset performed here
    produces no branch and triggers no such re-check; the entry only becomes
    eligible for a fresh Work dispatch, which the ordinary per-tick capacity
    limit already throttles.
    """
    if not is_unreachable_wait_shape(entry):
        return None
    if entry.attempts != 0:
        return None
    if not (live_blocked_unreadable or {}).get(entry.key):
        return None
    if _blocked_gate_reading(entry, facts, live_blocked_gate) is not None:
        return None
    if facts.active_work or facts.work_done or facts.merged:
        return None
    if entry.resumes >= MAX_BLOCKED_RESUMES:
        return None
    reason = (
        f"{entry.key} is blocked on a merge-gate probe that has nothing to "
        "read, has never been dispatched, and the board shows no active "
        "work, completed work, or merge for it — resetting to `waiting` for "
        "a fresh Work dispatch instead of re-probing a gate with nothing to "
        "read"
    )
    return Reconcile(
        entry.key,
        "unreachable_reset",
        reason,
        occupies=False,
        updates={
            "state": STATE_WAITING,
            "attempts": 0,
            "resumes": entry.resumes + 1,
            "last_reason": reason,
        },
    )


def _reconcile_blocked(
    entry: QueueEntry,
    facts: IssueFacts,
    live_blocked_gate: Mapping[str, bool] | None,
    merge_only_ready: Mapping[str, bool] | None = None,
    live_blocked_unreadable: Mapping[str, str] | None = None,
    live_blocked_gate_reason: Mapping[str, str] | None = None,
) -> Reconcile | None:
    """Re-examine ONE `blocked` entry against the current gate reading.

    Returns ``None`` — nothing to report, nothing to write — in every case
    except a CONFIRMED-clear reading, a probe that came back unreadable
    (#2806), or a CONFIRMED-still-shut reading that ALSO carries a fresh
    *live_blocked_gate_reason* (#3460), which is deliberate: a `blocked`
    entry this sweep cannot say anything NEW about must render EXACTLY as it
    did before #2230 existed. Four ways to land on plain ``None``:

    * the block is PERMANENT (:func:`is_permanent_block_reason`) — #1844's
      guard refusal or #2019's dead end — neither of which any amount of
      re-checking can ever change;
    * the block is `_resolve_prereqs`'s own unsatisfiable ``after=`` verdict
      (:func:`_is_unsatisfiable_prereq_reason`, #2935) — a `waiting` entry
      that never reached `running` has no assignment and no branch, so
      there is categorically no merge-queue row for THIS sweep to have any
      opinion about; the entry's fate is `_reconcile_blocked_after`'s alone
      to decide, from the ``after=`` graph, on this or a later tick. Checked
      — and returned from — before :func:`_blocked_gate_reading` even runs,
      specifically so :func:`_reconcile_blocked_unreadable` never gets the
      chance to overwrite `last_reason` with a merge-gate "could not read"
      sentence and clobber the one marker `_reconcile_blocked_after` needs
      to recognise this row again next tick — see #2935 for the incident a
      missing version of this branch caused;
    * there is no evidence either way (:func:`_blocked_gate_reading` returns
      ``None``) AND :func:`_reconcile_blocked_unreadable` also has nothing
      to add — a dispatch-time failure (#2589's two per-run shapes) has
      nothing this sweep can cheaply re-check, and guessing would be
      exactly the "worse than nothing" sweep the issue warns a naive
      "retry everything" pass would be;
    * the gate is CONFIRMED still shut, but *live_blocked_gate_reason*
      carries no fresh reason for it (either the reading came off the
      cached board's own `facts.merge_gate_status`/`merge_ci_pending`, or
      the shell's live re-check simply had nothing new to say) — the
      common, honest outcome for a `blocked` entry that has not in fact
      recovered yet, with nothing new worth writing.

    #2806: when there is no evidence either way BUT the shell's live probe
    was actually attempted against this entry and came back empty (as
    opposed to never having been asked at all), :func:`_reconcile_blocked_
    unreadable` reports THAT distinctly — "could not read", never silently
    folded into "still shut". See its own docstring for why the two must
    not render identically to an operator.

    #3460: when the gate IS confirmed still shut AND *live_blocked_gate_
    reason* carries a fresh reason for this key — the shell's live
    ``entry_gate_status``/direct-evaluation read named WHICH gate(s) are
    still failing and why — this writes `last_reason` too, layering that
    reason on top of the entry's existing cause
    (:func:`_with_blocked_gate_probe_note`, never replacing it). Before
    this, a confirmed-still-shut reading was reported identically to "no
    evidence at all" (plain silence), which is how the #3460 incident's
    root cause hid: the SHELL was misclassifying a genuinely
    confirmed-still-shut gate as an unconfirmed probe failure, and once
    fixed there, this half makes the correct classification visible on
    `coord drive-queue list`/`status` too, instead of leaving the entry's
    possibly-stale original `last_reason` as the only thing shown.

    Only a confirmed-clear reading does anything else, and even then only up
    to :data:`MAX_BLOCKED_RESUMES` — past that ceiling the entry stays
    `blocked`, but its `last_reason` is rewritten to say so out loud (the
    issue's explicit ask), which is also what feeds the oscillation signal
    into `coord drive-queue list`/`status` without inventing a second alert
    channel for it.

    *merge_only_ready* (#2350) is consulted only once a confirmed-clear
    reading has already survived the oscillation-ceiling check above — the
    ceiling's "stop giving this entry more chances" verdict applies whether
    the next chance would have been a relaunch or a direct merge attempt.
    A ``True`` entry there means Merge is the ONLY gate left (the board's
    own recorded Test/Review verdicts already show `passed`/`approve` — see
    :func:`coord.commands.drive_queue._fetch_merge_only_ready`), so this
    returns a ``merge_only`` :class:`Reconcile` instead of the ordinary
    ``resumed`` one below — see that outcome's docstring on :class:`Reconcile`
    for why it writes no state here.
    """
    if is_permanent_block_reason(entry.last_reason):
        return None
    if _is_unsatisfiable_prereq_reason(entry.last_reason):
        # #2935: this entry's ONLY `blocked` cause is `_resolve_prereqs`'s
        # own after= verdict (step 4's launch walk, or its #2362/#2756
        # sibling `_reconcile_blocked_after`, called immediately before this
        # function in the same per-tick loop) — a `waiting` entry that never
        # reached `running` at all (see `_resolve_prereqs`'s own comment:
        # "attempts is deliberately NOT incremented: nothing was ever
        # launched for this entry"). A never-dispatched entry has no
        # assignment and no branch, so there is no merge-queue row for
        # #2230's gate sweep to have ANY opinion about — a merge gate cannot
        # exist for something that was never built, and probing for one
        # anyway is a category error, not a failed probe.
        #
        # This must be checked BEFORE `_blocked_gate_reading`/
        # `_reconcile_blocked_unreadable` below, not folded into their "no
        # evidence" handling: `_reconcile_blocked_unreadable` WRITES
        # `last_reason` the instant the shell's live probe was attempted and
        # came back with no key (`live_blocked_unreadable`) — and doing that
        # here would CLOBBER this exact marker text, which is the ONLY
        # signal `_reconcile_blocked_after` uses (both here and on every
        # future tick) to recognise this row as an after=-caused block worth
        # re-diagnosing at all. The claude-coordinator#2935 incident: five
        # dependents whose prerequisite had already landed stayed `blocked`
        # for 178-207 consecutive ticks apiece, because the FIRST tick after
        # they became re-evaluable this way overwrote their own "will never
        # satisfy"/"not queued, not merged and not open" text with this
        # sweep's "no merge-queue row ... could not be read" sentence —
        # after which `_reconcile_blocked_after`'s guard could never
        # recognise the row again, even once the prerequisite genuinely
        # landed. Bailing out here, before any write, keeps the marker
        # intact for as many ticks as it takes the after= graph to actually
        # clear — the entry's fate stays entirely `_reconcile_blocked_
        # after`'s to decide, exactly as the issue's "Expected behaviour"
        # asks: answered from the after= graph, never from a merge-gate
        # probe.
        #
        # Deliberately a text match on the SAME two verdict shapes
        # `_reconcile_blocked_after` itself already trusts to gate its own
        # resume — not the #2589/#2635 per-run dispatch markers
        # (`is_dispatch_failure_reason`/`is_empty_branch_death_reason`),
        # which stay OUT of this function on purpose (see
        # `test_a_pre_dispatch_reason_text_does_not_suppress_a_real_
        # unreadable_note`): those two describe what ONE launch attempt
        # dispatched, which can go stale the moment an earlier attempt on
        # the SAME entry left real evidence behind, so only the shell's live
        # re-check (`live_blocked_unreadable`) is trusted to suppress them.
        # `_resolve_prereqs`'s unsatisfiable verdict carries no such
        # per-run ambiguity: it is only ever written for a `waiting` entry
        # that has NEVER reached `running`, so the "nothing was ever
        # dispatched" reading it encodes cannot be contradicted by an
        # earlier attempt the way a per-run marker can.
        return None
    reading = _blocked_gate_reading(entry, facts, live_blocked_gate)
    if reading is None:
        return _reconcile_blocked_unreadable(entry, live_blocked_unreadable)
    if reading:
        # #3460: confirmed still shut. Silent (render exactly as before
        # #2230/#2806) unless the shell's live re-check also named WHY —
        # see the docstring above and `_with_blocked_gate_probe_note` for
        # why this layers the reason on top of `last_reason` rather than
        # replacing it.
        live_reason = (live_blocked_gate_reason or {}).get(entry.key)
        if not live_reason:
            return None
        probe_note = (
            f"{entry.key}'s merge gate is confirmed still shut this tick: "
            f"{live_reason} (#3460)"
        )
        reason = _with_blocked_gate_probe_note(entry.last_reason, probe_note)
        if reason == entry.last_reason:
            return None
        return Reconcile(
            entry.key,
            "gate_confirmed_shut",
            reason,
            occupies=False,
            updates={"last_reason": reason},
        )

    if entry.resumes >= MAX_BLOCKED_RESUMES:
        reason = (
            f"{entry.key}'s merge gate reads clear again "
            f"({facts.merge_gate_reason or facts.merge_ci_pending_reason or 'no gate objection'}), "
            f"but this entry has already been auto-resumed {entry.resumes} "
            "time(s) and reblocked every time — staying blocked rather than "
            "oscillating (#2230); look at what keeps reblocking it, not just "
            "the gate reading — once fixed: "
            f"`{_blocked_resume_ceiling_remedy_command(entry)}` (#4310)"
        )
        return Reconcile(
            entry.key,
            "oscillating",
            reason,
            occupies=False,
            updates={"last_reason": reason},
        )

    if (merge_only_ready or {}).get(entry.key):
        reason = (
            f"{entry.key}'s merge gate reads clear now "
            f"({facts.merge_gate_reason or facts.merge_ci_pending_reason or 'no gate objection'}) "
            "and the board already shows Test passed and Review approved — "
            "attempting `coord merge --only` directly from this tick instead "
            "of relaunching a fresh drive session (#2350)"
        )
        return Reconcile(entry.key, "merge_only", reason, occupies=False)

    reason = (
        f"{entry.key}'s merge gate reads clear now "
        f"({facts.merge_gate_reason or facts.merge_ci_pending_reason or 'no gate objection'}) "
        f"— resuming from blocked without an operator remove+add, attempt "
        f"budget reset (resume {entry.resumes + 1}/{MAX_BLOCKED_RESUMES}) (#2230)"
    )
    return Reconcile(
        entry.key,
        "resumed",
        reason,
        occupies=False,
        updates={
            "state": STATE_WAITING,
            "attempts": 0,
            "resumes": entry.resumes + 1,
            "last_reason": reason,
        },
    )


# ── deploy gates (#1757, apply-verdict #3236) ────────────────────────────────


def plan_is_destructive(plan: Mapping[str, Any]) -> bool:
    """``True`` if a ``terraform show -json <planfile>`` document contains any
    destroy or replace resource change (#3236).

    Terraform's own structured-plan vocabulary (``resource_changes[].
    change.actions``) is a list drawn from ``"no-op"``, ``"create"``,
    ``"read"``, ``"update"``, ``"delete"``, or the two-element replace forms
    ``["delete", "create"]`` / ``["create", "delete"]``. Every one of those
    replace forms contains ``"delete"`` — so checking for that single token
    covers both a pure destroy AND a replace without needing to special-case
    the two orderings terraform emits depending on ``create_before_destroy``.

    Fails CLOSED, not open: any shape this cannot positively parse as
    containing zero destroy/replace actions — a missing/malformed
    ``resource_changes`` list, a change with no ``actions`` — is treated as
    "cannot confirm this is safe" and returns ``True``. A plan JSON is the
    ONLY mechanical evidence this module ever sees for "is a human required"
    (#3236's hard rule); trusting an unparseable shape as safe would be
    exactly the "gate that releases because its probe blew up" failure
    :class:`ProbeResult`'s own docstring already rejects for the ordinary
    resume-when probe.
    """
    changes = plan.get("resource_changes")
    if not isinstance(changes, list):
        return True
    for rc in changes:
        if not isinstance(rc, Mapping):
            return True
        change = rc.get("change")
        if not isinstance(change, Mapping):
            return True
        actions = change.get("actions")
        if not isinstance(actions, list):
            return True
        if "delete" in actions:
            return True
    return False


def validate_apply_gate(resume_when: str, plan_destructive: bool) -> None:
    """#3236 hard rule: a destroy/replace terraform plan is NEVER auto-
    resumed via ``--resume-when`` — refuse to even PERSIST that combination,
    rather than silently storing a probe that :func:`pending_probe_targets`/
    :func:`_resolve_holds` will simply never honor.

    This is the fail-FAST half, called from ``coord drive-queue add`` before
    the write; the "no exceptions" half lives in those two functions, which
    re-check ``plan_destructive`` independently at resolution time so a row
    that reaches this combination some other way (a hand-edited DB row, a
    daemon ``/drive-queue`` ``update`` call that bypasses this CLI-level
    check) still can never auto-release. Two enforcement points answering
    the SAME question, never one that could silently drift from the other
    (#2096).
    """
    if resume_when and plan_destructive:
        raise QueueError(
            "--resume-when is refused together with a destructive "
            "(destroy/replace) terraform plan (#3236): that gate must always "
            "be released by a human — `coord drive-queue apply-verdict "
            "--applied` (after confirming the apply) or `coord drive-queue "
            "resume` — never an automated probe."
        )


def apply_gate_status(entry: QueueEntry) -> tuple[str, str]:
    """The apply-verdict tri-state (plus "not yet merged") for *entry*'s
    deploy gate (#3236) — ``(state, detail)``.

    ``state`` is one of:

    * ``""``                    — no deploy gate declared on this entry at all
    * ``"pending"``              — gate armed, not yet fired (not merged yet)
    * ``"merged_not_applied"``   — fired; no apply verdict recorded yet
    * ``"applied"``              — a ``--applied`` verdict is on record
    * ``"apply_failed"``         — an ``--apply-failed`` verdict is on record

    The ONE function every apply-verdict-reading surface calls —
    ``coord drive-queue list``/``status`` (:func:`_hold_lines` in
    ``coord.commands.drive_queue``) and ``coord gates``
    (``coord.gates.build_gate_report``) both render through this, so the two
    can never disagree about whether a terraform change is merged-not-
    applied, applied, or apply-failed (#2096: one question, one answer).

    Deliberately does NOT treat ``hold_state == "released"`` as "applied" —
    a bare ``coord drive-queue resume`` releases the gate with no apply
    verdict at all, and collapsing that into "applied" would be exactly the
    unconfirmed-success shape #3236 exists to close. A gate released without
    a recorded verdict still reads ``merged_not_applied``, with a detail
    string that says so.
    """
    if not entry.hold_after:
        return APPLY_STATUS_NONE, ""
    if entry.apply_verdict == APPLY_APPLIED:
        detail = "applied"
        if entry.apply_verdict_reason:
            detail += f" — {entry.apply_verdict_reason}"
        return APPLY_APPLIED, detail
    if entry.apply_verdict == APPLY_FAILED:
        detail = "apply failed"
        if entry.apply_verdict_reason:
            detail += f": {entry.apply_verdict_reason}"
        return APPLY_FAILED, detail
    if entry.hold_state in (HOLD_FIRED, HOLD_RELEASED):
        detail = "merged, not yet applied"
        if entry.hold_state == HOLD_RELEASED:
            detail += (
                " (gate released without a recorded apply verdict — confirm "
                "with `coord drive-queue apply-verdict`)"
            )
        return APPLY_STATUS_MERGED_NOT_APPLIED, detail
    return APPLY_STATUS_PENDING, "not yet merged — gate armed"


def pending_probe_targets(entries: Sequence[QueueEntry]) -> list[QueueEntry]:
    """Entries whose ``resume_when`` the shell should run BEFORE this tick.

    Only an ALREADY-``fired`` gate is probed: a gate that fires during this
    tick's own reconcile holds unconditionally for one interval, which is the
    issue's rule ("a ``fired`` hold makes each SUBSEQUENT tick run the
    command") and also the honest one — the deploy cannot have happened in the
    microseconds since the merge was observed.

    #3236: a ``plan_destructive`` entry is excluded even when it somehow
    carries a ``resume_when`` (``add``-time validation refuses to store that
    combination, but this is the belt to that braces — see
    :func:`validate_apply_gate`) — the shell must not even SPAWN the probe
    command for a destroy/replace gate, let alone honor its result.

    Pure and position-ordered, so the shell has no decision left to make: it
    runs exactly this list, in this order, and hands the results back to
    :func:`plan_tick`.
    """
    return [
        e
        for e in sorted(entries, key=lambda e: (e.position, e.key))
        if e.hold_state == HOLD_FIRED and e.resume_when and not e.plan_destructive
    ]


def fired_holds(entries: Sequence[QueueEntry]) -> list[QueueEntry]:
    """Entries whose gate has fired and is still holding the queue shut.

    What ``coord drive-queue resume`` releases and what ``status`` reports.
    Position-ordered so "the hold" is always the same entry in both.
    """
    return [
        e
        for e in sorted(entries, key=lambda e: (e.position, e.key))
        if e.hold_state == HOLD_FIRED
    ]


def _resolve_holds(
    ordered: Sequence[QueueEntry],
    reconciled_states: Mapping[str, str],
    probes: Mapping[str, ProbeResult],
) -> list[Hold]:
    """Fire / probe / release every gate, in position order.

    *reconciled_states* is each entry's queue state AFTER step 1 of the tick,
    which is what makes "fires on ``done`` only" checkable here: a
    ``--hold-after`` entry that reconciled to ``blocked`` never reaches this
    branch, so it produces the existing escalation and NOT a second alert (the
    issue's explicit rule — two alerts for one condition is how an alert
    channel gets muted).
    """
    holds: list[Hold] = []
    for entry in ordered:
        if not entry.hold_after:
            continue

        # ARMED → FIRED, the tick the entry lands.  Nothing else fires a gate:
        # `blocked`/`failed` already stop the queue through the escalation
        # path, and `waiting`/`running` have not finished anything yet.
        if (
            entry.hold_state == HOLD_ARMED
            and reconciled_states.get(entry.key) in STATE_DONE_LIKE
        ):
            holds.append(
                Hold(
                    key=entry.key,
                    outcome="fired",
                    reason=entry.gate_reason,
                    resume_when=entry.resume_when,
                    probes=0,
                    updates={"hold_state": HOLD_FIRED, "hold_probes": 0},
                    scope=entry.hold_scope,
                )
            )
            continue

        if entry.hold_state != HOLD_FIRED:
            # `''` (no gate yet armed), `armed` on an entry that has not
            # landed, or `released` — none of which hold anything.
            continue

        probe = probes.get(entry.key)
        # #3236 hard rule, enforced here independently of `add`-time
        # validation and `pending_probe_targets` excluding this entry from
        # ever being probed in the first place: a destroy/replace plan is
        # NEVER released by ANYTHING a probe reports. If a `ProbeResult` for
        # this key somehow arrived anyway (a hand-built caller, a future
        # code path that stops routing through `pending_probe_targets`),
        # discard it — this entry is treated exactly as "no probe declared",
        # i.e. manual-only, no exceptions.
        if entry.plan_destructive:
            probe = None
        if probe is None:
            # No probe declared, or the shell did not run one — OR (#3236)
            # this entry carries a destroy/replace plan, so the probe (if
            # any) was discarded above. Manual resume only; the count does
            # not move, so a hold that nobody probes never grows a fake
            # attempt number.
            reason = entry.gate_reason
            if entry.plan_destructive:
                reason += (
                    " (destroy/replace plan — #3236 requires a human release: "
                    "`coord drive-queue apply-verdict --applied` or `coord "
                    "drive-queue resume`, resume-when is never honored here)"
                )
            holds.append(
                Hold(
                    key=entry.key,
                    outcome="held",
                    reason=reason,
                    resume_when=entry.resume_when,
                    probes=entry.hold_probes,
                    scope=entry.hold_scope,
                )
            )
            continue

        if probe.ok:
            holds.append(
                Hold(
                    key=entry.key,
                    outcome="released",
                    reason=entry.gate_reason,
                    resume_when=entry.resume_when,
                    probes=entry.hold_probes,
                    probe_detail=probe.detail,
                    updates={"hold_state": HOLD_RELEASED, "hold_probes": 0},
                    scope=entry.hold_scope,
                )
            )
            continue

        attempts = entry.hold_probes + 1
        holds.append(
            Hold(
                key=entry.key,
                outcome="held",
                reason=entry.gate_reason,
                resume_when=entry.resume_when,
                probes=attempts,
                probe_detail=probe.detail,
                updates={"hold_probes": attempts},
                scope=entry.hold_scope,
            )
        )
    return holds


def _norm_host(name: str | None) -> str:
    """#2101: the one host-identity normalisation this module compares by.

    Machine names come from ``coordinator.yml`` (``dellserver``) and host
    identities from ``socket.gethostname()`` (``dellserver.local``), and a
    cordon that fails to match because of a domain suffix is a cordon that
    silently does nothing — the exact class of failure #1563 closed for
    pause. Same normalisation `coord/commands/drive_queue.py`'s
    ``_local_host_id`` already applies: short hostname, lowercased.
    """
    return str(name or "").split(".")[0].strip().lower()


def _normalized_cordons(cordons: Mapping[str, str] | None) -> dict[str, str]:
    return {
        _norm_host(name): str(reason)
        for name, reason in (cordons or {}).items()
        if _norm_host(name) and reason
    }


def _editable_drift_alert(repo_root: str, shown: str) -> QueueAlert:
    """The queue-level record for "this host's own coord has drifted" (#2314).

    Mirrors :func:`_cordon_alert`: a queue that stops must say why, in the
    same channel and with the same one-key remedy field. Unlike a cordon
    (an operator-declared, self-expiring pause) this is an *accident* —
    something (a Build, a `coord test`/smoke run, an interactive agent
    poking at the live checkout) git-checked-out this host's editable
    ``coord`` install onto a non-default branch, and every tick since has
    been reconciling and launching under whatever code that branch happens
    to carry. #2314: this used to be advisory-only (a warning at CLI
    startup nobody unattended is watching for); now it is a hard refusal —
    a worker branch that silently swaps out the tool driving it is exactly
    the #561/#601 failure class this whole module exists to avoid adding
    to.
    """
    return QueueAlert(
        reason=(
            f"no launch — this host's coord ({repo_root}) is an editable "
            f"checkout on {shown}, not its default branch — the tick would "
            "be reconciling and launching under whatever code that branch "
            "carries. Restore it before anything launches here again."
        ),
        details=(
            "reconciliation (steps 1/1b) still runs — this only refuses to "
            "launch NEW work, the same posture a release cordon takes",
        ),
        command=f"git -C {repo_root} checkout main",
    )


def _cordon_alert(host: str, reason: str) -> QueueAlert:
    """The queue-level record for "this host is cordoned" (#2101 trap E).

    Mirrors :func:`_hold_alert`: a queue that stops must say why, in the same
    channel and with the same one-key remedy field, or "stopped" and "wedged"
    look identical from the outside — which is how a fleet sits eleven
    releases behind for a day with every readout silent.
    """
    return QueueAlert(
        reason=(
            f"no launch — {host} is {reason}. In-flight drives are draining; "
            "the queue resumes on the NEXT TICK THAT ACTUALLY RUNS after this "
            "host is uncordoned (#2101)."
        ),
        details=(
            "release cordons expire on their own if the propagate run that "
            "set one dies, so this can never wedge the queue permanently",
            # #3413: the original text said the queue "resumes automatically
            # the moment this host is rolled and uncordoned", which is what
            # made the incident so expensive to read: the host WAS uncordoned,
            # the alert's own stated precondition was satisfied, and the queue
            # still did not resume — so the sentence told the operator to keep
            # waiting for something that had already happened. Resumption is
            # not an event that fires on uncordon; it is whatever the next
            # tick decides. Naming the tick as the actor points at the thing
            # that can actually be checked (and run by hand), which is how
            # this incident was in fact recovered.
            "resumption is not triggered by the uncordon itself — a tick has "
            "to run and walk the queue; if this alert outlives the tick "
            "interval, check `systemctl --user status coord-drive-queue."
            "service` and run `coord drive-queue tick` by hand",
        ),
        command=f"coord release cordon --clear {host}",
    )


def _hold_alert(hold: Hold) -> QueueAlert:
    """The one queue-level record a FLEET-scoped closed gate raises (#2186).

    Only ever built for ``hold.stops_fleet`` — an entry-scoped gate holds its
    dependents through ordinary deferrals instead (see
    :func:`_resolve_prereqs`), which already report per-entry, so this text
    is specifically "the WHOLE queue is stopped", not "one entry is".

    Carries the operator's own ``hold_reason`` verbatim in ``reason`` — that
    string is the entire point of the feature (it is the runbook line for the
    deploy the queue is waiting on), so it must survive into the alert without
    being summarised.
    """
    details = [
        f"held after {hold.key} (--scope=fleet) — nothing in ANY repo will "
        "launch until this is released"
    ]
    if hold.resume_when:
        outcome = (
            f"attempt {hold.probes} failed"
            if hold.probes
            else "not probed yet (fires on the next tick)"
        )
        if hold.probe_detail:
            outcome += f": {hold.probe_detail}"
        details.append(f"resume-when: {hold.resume_when} ({outcome})")
    else:
        details.append("no --resume-when probe: release manually")
    return QueueAlert(
        reason=f"QUEUE HELD — {hold.reason}",
        details=tuple(details),
        command="coord drive-queue resume",
    )


# ── native tranche rows: which ones a tick should dispatch (#4129/#4200) ────
#
# `TrancheRow` (#4199) isn't a `QueueEntry` — a tranche row fans out to N
# children instead of driving one issue, so it doesn't go through
# `plan_tick`'s one-launch-per-tick walk above. This is the equivalent
# PURE decision for a tranche row: which of a tick's known rows are ready
# for `coord.dispatch.dispatch_tranche_row_children` to fan out. The I/O
# (loading rows, calling the dispatcher, persisting the result) stays with
# the shell, same separation `plan_tick` itself keeps.


def tranche_rows_ready_to_dispatch(rows: Sequence[TrancheRow]) -> list[TrancheRow]:
    """Filter *rows* down to the ones a tick should dispatch now (#4200).

    Ready means `state == "pending"` AND at least one child: a freshly
    decomposed row with no children yet has nothing to fan out, and
    `coord.dispatch.dispatch_tranche_row_children` already refuses
    (`ValueError`) rather than silently no-op on that case — this filter
    keeps the shell from ever reaching that refusal for a row that was
    simply never finished being built, instead of treating it as ready.
    """
    return [row for row in rows if row.state == "pending" and row.children]


# The states a row still has somewhere left to go: its children are out,
# so every remaining step (integrate, Test, review, PR) is
# `coord.drive.advance_tranche_row`'s to take. `"pending"` is excluded
# because it belongs to `tranche_rows_ready_to_dispatch` above, and
# `"failed"` because nothing advances a failed row.
TRANCHE_ADVANCEABLE_STATES: tuple[str, ...] = ("dispatched", "integrating", "done")


def tranche_rows_ready_to_advance(rows: Sequence[TrancheRow]) -> list[TrancheRow]:
    """Filter *rows* down to the ones a tick should advance now (#4202) —
    the Test/review/PR sibling of :func:`tranche_rows_ready_to_dispatch`.

    Ready means `state` is one of :data:`TRANCHE_ADVANCEABLE_STATES` AND
    the row has an id (an unsaved row has no integration branch name or
    review sentinel to key its legs on, and `coord.drive.
    advance_tranche_row` already refuses rather than silently no-op on
    that case — same reason the dispatch filter above screens out a row
    with no children).

    Order is preserved, so the shell walks rows oldest-id first exactly as
    `coord.state` handed them over.
    """
    return [
        row for row in rows
        if row.id is not None and row.state in TRANCHE_ADVANCEABLE_STATES
    ]


# ── native tranche rows: pipeline presentation (#4227) ──────────────────────
#
# A `TrancheRow` (#4199) is not a `QueueEntry`, so it never appears in
# `coord drive-queue list`/`status`'s ordinary per-entry walk at all — an
# operator watching a tranche in flight sees nothing for it, and nothing
# for the children it claimed either. This section is the pure
# presentation layer #4227 adds on top of the frozen `TrancheRow`/
# `TrancheChild` shape (#4199) and the dispatch/merge/review machinery
# #4200-#4202 already built against it: one MASTER row per tranche,
# carrying the row's own coarse Work -> Test -> Review -> Merge progress,
# with every child rendered as "riding" that master instead of a stage
# row of its own — it never gets one, since `coord.dispatch.
# dispatch_tranche_row_children` deliberately never records a child's
# agent assignment on the board (see that function's own module comment),
# and no `QueueEntry` is ever enqueued for it either (#4226's
# `propose_tranche` only ever reads a candidate off the epic's `## Work
# order`, never off the drive queue).


def tranche_master_key(row: TrancheRow) -> str:
    """The `entry_key`-shaped identity of *row*'s own tranche issue —
    `row.repo_name`#`row.issue_number`, the tracking issue it decomposed
    (#4199's `issue_number`/`issue_title` pair), not `row.id` (this row's
    own DB primary key, meaningless to an operator reading the queue).
    Every rendering in this module keys a tranche row on this, the same
    `repo#N` shape every ordinary `QueueEntry.key` already uses.
    """
    return entry_key(row.repo_name, row.issue_number)


def tranche_child_key(child: TrancheChild) -> str:
    """The `entry_key`-shaped identity of one `TrancheChild` — its own
    `repo_name`#`issue_number`, independent of whichever row it rides in.
    """
    return entry_key(child.repo_name, child.issue_number)


def tranche_riding_members(rows: Sequence[TrancheRow]) -> dict[str, str]:
    """Map every child's own key (:func:`tranche_child_key`) to the master
    key (:func:`tranche_master_key`) of the tranche row it rides in, across
    every row in *rows* that still has a closing PR ahead of it.

    The one place "is this issue actually riding inside a tranche right
    now" is answered (#2096) — any renderer or caller that needs that
    membership reads it from here rather than re-deriving it from
    `row.state`/`row.children` a second way.

    A `"failed"` row's children are deliberately EXCLUDED: #4227's own
    `tranche_requeue_plan` is what gives them a disposition once a row
    reaches that state (an ordinary queue row, not a rider), so by the
    time a row is `"failed"` nothing is riding it anymore. Every other
    state still has an open closing PR ahead of it, so every child is
    still riding.
    """
    riding: dict[str, str] = {}
    for row in rows:
        if row.state == "failed":
            continue
        master_key = tranche_master_key(row)
        for child in row.children:
            riding[tranche_child_key(child)] = master_key
    return riding


# ── native tranche rows: `after=` edges that name a rider (#4227) ───────────
#
# A tranche lands as ONE closing PR, and that PR is what closes every child
# it claimed — so until it merges, nothing a child did exists on the base
# branch an `after=` dependent would build on. But a riding child is not a
# `QueueEntry` (see the presentation section's module comment), so a
# dependent declaring `after=<child>` reaches the "pre-req absent from the
# queue" tail of `_after_satisfied`/`_resolve_prereqs`, whose rule is that
# an absent pre-req "may have landed long ago" — satisfied. That reads a
# tranche's claim on a child as the child's own completion, which is the
# opposite of true: the claim is what guarantees it has NOT landed yet.
#
# :func:`tranche_prereq_members` is the membership answer both checks
# consult so such an edge defers instead, and releases on the dep's own
# confirmed landing (`facts.landed`, a `done` queue row, or a live terminal
# re-check) — which is exactly when the closing PR has merged.


def tranche_prereq_members(rows: Sequence[TrancheRow]) -> dict[str, str]:
    """Map every issue key an in-flight tranche row's closing PR will
    close to the :func:`tranche_master_key` of the row that will close it:
    :func:`tranche_riding_members`' children, PLUS each of those rows' own
    master issue (the tracking issue the same PR closes alongside them).

    Keyed the same `repo#N` way `QueueEntry.key`/`entry.after` already
    are, so a caller holding an `after=` list looks a dep up directly.

    A `"failed"` row contributes nothing, exactly as in
    :func:`tranche_riding_members` — its children are heading back to the
    ordinary queue (:func:`tranche_requeue_plan`), where they answer for
    themselves as rows again. Neither does a row with no children: it has
    claimed nothing, so it is not standing between a dependent and
    anything.
    """
    members = tranche_riding_members(rows)
    for row in rows:
        if row.state == "failed" or not row.children:
            continue
        master_key = tranche_master_key(row)
        members.setdefault(master_key, master_key)
    return members


def tranche_prereq_reason(dep: str, master_key: str) -> str:
    """The deferral text for an `after=` edge naming *dep* while *dep* is
    still part of the tranche whose master is *master_key* (#4227).

    Two shapes, because a dependent's operator needs to know which one
    they are reading: *dep* IS the master (its own closing PR is the one
    outstanding), or *dep* is one of the children riding it (the thing
    being waited on will be closed by a PR opened against a different
    issue entirely — unguessable from the dependent's own row).

    Deliberately phrased as an ordinary deferral, with none of
    :func:`_is_unsatisfiable_prereq_reason`'s marker text: a tranche in
    flight is the most plausibly-clearing pre-req there is, so a
    dependent on one keeps its queue position rather than blocking.
    """
    if dep == master_key:
        return (
            f"waiting on {dep} (tranche master — its closing PR has not "
            "merged yet)"
        )
    return (
        f"waiting on {dep} (riding in tranche {master_key} — resolved when "
        "that tranche's closing PR merges)"
    )


# `TrancheRow.state` (#4199) is the only field the frozen row shape carries
# for its ENTIRE remaining tail once children are dispatched — nothing
# here distinguishes "the Test leg is running" from "all three review legs
# already approved the integrated tree", because that distinction lives in
# assignments `coord.dispatch`/`coord.review` track on the board (type=
# "smoke"/"review"), never on this dataclass (#4199 froze its shape). This
# module reports exactly the granularity the row itself can confirm — never
# a specific Test/Review/Merge reading it has no way to back up (#2096: an
# unconfirmed stage is not a stage).
_TRANCHE_ROW_WORK_STATES: frozenset[str] = frozenset(
    {"pending", "dispatched", "integrating"}
)


def tranche_row_pipeline_label(row: TrancheRow) -> str:
    """Render *row*'s own coarse position in Work -> Test -> Review ->
    Merge (#4227), bracketing whichever segment(s) `row.state` can
    actually confirm it is in:

    - `"pending"`/`"dispatched"`/`"integrating"` — still turning the
      children's own work into one integrated tree:
      ``"[Work] -> Test -> Review -> Merge"``.
    - `"done"` — the mechanical merge succeeded; everything from here is
      `coord.drive.advance_tranche_row`'s Test/review/PR tail, which this
      row's own state cannot further distinguish:
      ``"Work -> [Test -> Review -> Merge]"``.
    - `"failed"` — ``"[Work: FAILED]"``; there is no tail to show.
    """
    if row.state == "failed":
        return "[Work: FAILED]"
    if row.state in _TRANCHE_ROW_WORK_STATES:
        return "[Work] -> Test -> Review -> Merge"
    return "Work -> [Test -> Review -> Merge]"


def render_tranche_row(row: TrancheRow) -> list[str]:
    """The `coord drive-queue list`/`status` rendering for one tranche row
    (#4227): one MASTER line carrying :func:`tranche_row_pipeline_label`,
    followed by one "riding" line per child instead of a stage row each —
    a child never gets one of its own (see this section's module
    comment), so this is the only place its progress is visible at all.

    `[]` for a row with no children — nothing to show (mirrors
    `tranche_rows_ready_to_dispatch`'s own "nothing to fan out" screen).
    """
    if not row.children:
        return []
    master_key = tranche_master_key(row)
    label = tranche_row_pipeline_label(row)
    title_suffix = f"  ({row.issue_title})" if row.issue_title else ""
    lines = [f"{master_key}  TRANCHE {label}{title_suffix}"]
    for child in sorted(row.children, key=lambda c: c.issue_number):
        child_title = f"  ({child.title})" if child.title else ""
        lines.append(
            f"  {tranche_child_key(child)}  riding in tranche {master_key}"
            f"{child_title}"
        )
    return lines


def render_tranche_rows(rows: Sequence[TrancheRow]) -> list[str]:
    """:func:`render_tranche_row` across every row in *rows*, in the order
    given — the whole tranche block `coord drive-queue list`/`status`
    prints alongside its ordinary per-`QueueEntry` lines (#4227).
    """
    lines: list[str] = []
    for row in rows:
        lines.extend(render_tranche_row(row))
    return lines


# ── native tranche rows: dropping unfinished children back to the queue
# (#4227) ─────────────────────────────────────────────────────────────────
#
# `coord.merge_queue.merge_tranche_children` declines the WHOLE merge the
# moment any one child is `"failed"` (that function's own docstring: "a
# tranche's children can consume each other's new APIs, so a partial merge
# of only the survivors is not attempted"), and `coord.drive.
# integrate_tranche_row` then sets `row.state = "failed"` with nothing left
# to advance (`advance_tranche_row`'s own `state == "failed"` branch: "has
# failed; nothing to advance"). Nothing upstream of this gives those
# children anywhere else to go — this is that disposition: every child of
# a failed row becomes an ordinary queue row again, with the drop-back
# itself recorded in plain text for whoever reads it.


@dataclass(frozen=True)
class TrancheRequeuePlan:
    """What a `"failed"` tranche row (#4227) hands back to the ordinary
    queue, and the human-readable record of what didn't make it into a
    closing PR.

    `requeue` is EVERY child of the row, not just the failed one(s): per
    this section's module comment, a `"failed"` row never opened a closing
    PR for any child, including ones that themselves reported `"done"` —
    none of them rode a PR to closure, so none of them are riding anything
    anymore either.
    """

    row_id: int | None
    master_key: str
    requeue: tuple[TrancheChild, ...]
    remainder_note: str


def tranche_rows_ready_to_requeue(rows: Sequence[TrancheRow]) -> list[TrancheRow]:
    """Filter *rows* down to the ones a tick should hand back to the
    ordinary queue now (#4227) — the "it didn't make it" sibling of
    :func:`tranche_rows_ready_to_dispatch`/:func:`tranche_rows_ready_to_advance`.

    Ready means `state == "failed"` AND at least one child AND the row has
    an id — a row that failed with no children ever assigned has nothing
    to hand back (mirroring the "nothing to act on" screen both sibling
    filters already apply), and an unsaved row has nothing for
    :func:`coord.state.delete_tranche_row` to delete once its children are
    handed back, the same "no id, no action" screen
    :func:`tranche_rows_ready_to_advance` already applies.

    `"failed"` never clears on its own — nothing transitions a row out of
    it — so the bound that keeps this from re-selecting the SAME row every
    tick forever is not in this predicate at all: it is the shell's job
    (mirroring `tranche_rows_ready_to_dispatch`/`tranche_rows_ready_to_advance`,
    whose own bound is the state write their shells make after acting) to
    delete the row via `coord.state.delete_tranche_row` once it has handed
    the children back, so the row itself stops existing rather than
    lingering in `"failed"` for this filter to pick up a second time.
    """
    return [
        row for row in rows
        if row.id is not None and row.state == "failed" and row.children
    ]


def tranche_requeue_plan(row: TrancheRow) -> TrancheRequeuePlan:
    """Decide what *row* hands back to the ordinary queue (#4227).

    Every child in `row.children` is handed back, sorted by issue number —
    see :class:`TrancheRequeuePlan`'s docstring for why this is never a
    subset. `remainder_note` is the operator-facing record of the drop-
    back: which children, off which failed tranche row, naming the master
    key the operator would otherwise have to cross-reference by hand.

    Raises `ValueError` if `row.state != "failed"` or `row.children` is
    empty — the caller's job is to select only ready rows first
    (:func:`tranche_rows_ready_to_requeue`, which already screens both),
    the same precondition-on-the-caller contract `coord.drive.
    integrate_tranche_row`/`advance_tranche_row` already use for their own
    state checks. A childless row has nothing to hand back, so there is no
    note worth writing about it either — refusing it here keeps
    `remainder_note` from ever reading as a note about nothing.
    """
    if row.state != "failed":
        raise ValueError(
            f"tranche_requeue_plan: row {row.id} is {row.state!r}, not "
            "'failed' — nothing to hand back to the ordinary queue"
        )
    if not row.children:
        raise ValueError(
            f"tranche_requeue_plan: row {row.id} has no children — "
            "nothing to hand back to the ordinary queue"
        )
    master_key = tranche_master_key(row)
    requeue = tuple(sorted(row.children, key=lambda c: c.issue_number))
    names = ", ".join(f"#{c.issue_number}" for c in requeue)
    remainder_note = (
        f"tranche row {row.id} ({master_key}) failed before its closing "
        f"PR — {names} dropped back to the queue as ordinary row(s)"
    )
    return TrancheRequeuePlan(
        row_id=row.id,
        master_key=master_key,
        requeue=requeue,
        remainder_note=remainder_note,
    )


# ── ride-along members: presentation + `after=` edges (#4243 part 7) ───────
#
# A `RideAlongMember` (#4243 part 6) has no queue row of its own while it
# rides — same reason as a `TrancheChild` riding an in-flight `TrancheRow`
# (see the module comment above this one): `coord.preflight_size.
# propose_ride_along` only ever reads a candidate off the epic's own `##
# Work order`, never off the drive queue, and the pre-start hook (part 7,
# `coord.commands.drive_queue`) removes a never-launched `waiting` row for
# exactly that reason before saving the bundle. So, same as tranche
# members, both an operator reading `status` and a dependent's `after=`
# edge need an answer this module computes rather than re-derives twice.


def ride_along_anchor_key(member: RideAlongMember) -> str:
    """The `entry_key`-shaped identity of *member*'s own anchor — its
    `anchor_repo`/`anchor_issue` pair, mirroring :func:`tranche_master_key`.
    """
    return entry_key(member.anchor_repo, member.anchor_issue)


def ride_along_member_key(member: RideAlongMember) -> str:
    """The `entry_key`-shaped identity of *member* itself — same repo as
    its anchor (a ride-along only ever bundles same-epic siblings), its own
    `member_issue`.
    """
    return entry_key(member.anchor_repo, member.member_issue)


def ride_along_riding_members(records: Sequence[RideAlongMember]) -> dict[str, str]:
    """Map every currently-``"riding"`` member's own key
    (:func:`ride_along_member_key`) to its anchor's key
    (:func:`ride_along_anchor_key`), across every record in *records* —
    the ride-along counterpart to :func:`tranche_riding_members`.

    The one place "is this issue actually riding a ride-along bundle right
    now" is answered (#2096) — any renderer or caller that needs that
    membership reads it from here rather than re-deriving it from
    `member.state` a second way. A ``"done"``/``"released"`` record is
    deliberately EXCLUDED: by the time a member reaches either of those
    states it has already settled (nothing left to wait on) or been handed
    back to the ordinary queue as a plain row (something to wait on again,
    but not this).
    """
    riding: dict[str, str] = {}
    for member in records:
        if member.state != "riding":
            continue
        riding[ride_along_member_key(member)] = ride_along_anchor_key(member)
    return riding


def ride_along_prereq_members(records: Sequence[RideAlongMember]) -> dict[str, str]:
    """Map every issue key a ride-along bundle still has a say over —
    ``"riding"`` OR ``"done"``, never ``"released"`` (which has an
    ordinary queue row of its own again, and answers for itself) — to its
    anchor's key, PLUS each such anchor's own key — the ride-along
    counterpart to :func:`tranche_prereq_members`.

    Unlike that function, presence in this map does NOT by itself mean
    "defer": a ``"done"`` member's anchor has already landed, so the
    `after=` edge naming it must read as SATISFIED, not merely in flight.
    :func:`_after_satisfied`/:func:`_resolve_prereqs` make that call by
    cross-referencing the mapped anchor's own CURRENT row state
    (:data:`STATE_DONE_LIKE`) — this map only answers "is *dep* still
    something a ride-along bundle claims", the one place that question is
    answered (#2096).

    Keyed the same `repo#N` way `QueueEntry.key`/`entry.after` already are,
    so a caller holding an `after=` list looks a dep up directly.
    """
    members: dict[str, str] = {}
    for member in records:
        if member.state not in ("riding", "done"):
            continue
        anchor = ride_along_anchor_key(member)
        members[ride_along_member_key(member)] = anchor
        members.setdefault(anchor, anchor)
    return members


def ride_along_prereq_reason(dep: str, anchor_key: str) -> str:
    """The deferral text for an `after=` edge naming *dep* while *dep* is
    still part of the ride-along bundle anchored by *anchor_key* (#4243
    part 7) — the ride-along counterpart to :func:`tranche_prereq_reason`.

    Two shapes, for the same reason that function has two: *dep* IS the
    anchor (its own row has not reached `done` yet), or *dep* is one of the
    members riding it (resolved by the anchor's row, not its own).

    Deliberately phrased as an ordinary deferral, with none of
    :func:`_is_unsatisfiable_prereq_reason`'s marker text: a ride-along
    bundle in flight is the most plausibly-clearing pre-req there is, so a
    dependent on one keeps its queue position rather than blocking.
    """
    if dep == anchor_key:
        return f"waiting on {dep} (ride-along anchor — its row has not reached done yet)"
    return (
        f"waiting on {dep} (riding with anchor {anchor_key} — resolved when "
        "that anchor's row reaches done)"
    )


def ride_along_settlement(anchor_state: str | None) -> str | None:
    """What becomes of a ride-along bundle's members (#4243 part 7), given
    the anchor's OWN current drive-queue row state — ``None`` when the
    anchor's row no longer exists (removed).

    ``"done"`` once the anchor reaches :data:`STATE_DONE_LIKE` — the
    members' own work landed WITH it, so there is nothing left to hand
    back to the ordinary queue. ``"released"`` once the anchor reaches
    :data:`STATE_FAILED`, or has no row at all (removed) — the bundle
    never landed, so every member goes back to the ordinary queue as a
    plain `waiting` row. ``None`` (do nothing yet) for every other state —
    the anchor's leg is still in flight.
    """
    if anchor_state is None or anchor_state == STATE_FAILED:
        return "released"
    if anchor_state in STATE_DONE_LIKE:
        return "done"
    return None


# ── the tick ─────────────────────────────────────────────────────────────────


def plan_tick(
    entries: Sequence[QueueEntry],
    board: BoardView,
    capacity: int,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    max_parallel_per_repo: int = DEFAULT_MAX_PARALLEL_PER_REPO,
    repo_max_parallel: Mapping[str, int] | None = None,
    probes: Mapping[str, ProbeResult] | None = None,
    now: float | None = None,
    grace_seconds: float = DRIVE_STARTUP_GRACE_SECONDS,
    local_host: str | None = None,
    exit_reasons: Mapping[str, str] | None = None,
    exit_refused: Mapping[str, bool] | None = None,
    exit_dead_end: Mapping[str, bool] | None = None,
    gate_a_pending: Mapping[str, bool] | None = None,
    size_triage_pending: Mapping[str, bool] | None = None,
    cordons: Mapping[str, str] | None = None,
    no_eligible_host: Mapping[str, str] | None = None,
    live_ci_gate: Mapping[str, bool] | None = None,
    live_ci_gate_reason: Mapping[str, str] | None = None,
    live_blocked_gate: Mapping[str, bool] | None = None,
    live_blocked_gate_reason: Mapping[str, str] | None = None,
    live_blocked_unreadable: Mapping[str, str] | None = None,
    editable_drift: tuple[str, str] | None = None,
    merge_only_ready: Mapping[str, bool] | None = None,
    roll_pending_reason: str = "",
    roll_pending_set_at: float | None = None,
    live_prereq_terminal: Mapping[str, bool] | None = None,
    fix_round_config_default: int | None = None,
    max_resumes_per_tick_per_repo: int | None = DEFAULT_MAX_RESUMES_PER_TICK_PER_REPO,
    live_running_merge_gate: Mapping[str, bool] | None = None,
    live_running_merge_gate_reason: Mapping[str, str] | None = None,
    live_test_routing_clear: Mapping[str, bool] | None = None,
    live_test_routing_reason: Mapping[str, str] | None = None,
    live_credential_routing_clear: Mapping[str, bool] | None = None,
    live_credential_routing_reason: Mapping[str, str] | None = None,
    prereq_truth: Mapping[str, "EntryTruth"] | None = None,
    tranche_members: Mapping[str, str] | None = None,
    ride_along_members: Mapping[str, str] | None = None,
    stack_candidates: Mapping[str, "StackPrereqFacts"] | None = None,
) -> TickPlan:
    """Decide one tick.  Pure; the caller executes the returned plan.

    *capacity* is the CEILING (``--max-parallel``), not the number of free
    slots — how many slots are already occupied is a decision (rule 1 above),
    and decisions live in here, not in the shell.

    *max_parallel_per_repo* is the SECOND ceiling (#1972), applied per repo
    after the global one: an entry whose repo already occupies this many slots
    defers, so the walk lands on the first entry from a repo with headroom.
    Both ceilings apply, global first.  ``0`` disables it (pre-#1972
    behaviour); the default of 1 is per-repo serialisation, which for a
    single-repo queue at ``--max-parallel 1`` is exactly what the queue did
    before.  See :data:`DEFAULT_MAX_PARALLEL_PER_REPO` for why repo is the
    right axis and what the board-derived counting means for a wedged drive.

    *repo_max_parallel* (#3423) overrides that ceiling for the named repos
    only — ``{"vimcode": 2}`` lets vimcode hold two slots while every other
    repo stays at *max_parallel_per_repo*.  A repo absent from the mapping
    (or the mapping being ``None``) is the pre-#3423 behaviour exactly.
    ``0`` for a repo disables the ceiling for THAT repo, the same meaning
    ``0`` has for *max_parallel_per_repo*; the global *capacity* still
    bounds it.  The values are already-resolved ints, not config: the
    resolution order (repo override > flag > ``coordinator.yml`` > default)
    lives in :func:`resolve_repo_max_parallel`, so this function stays a
    pure decision over numbers it is handed.

    *probes* maps an entry key to the :class:`ProbeResult` the shell got from
    running that entry's ``resume_when`` (see :func:`pending_probe_targets`);
    an absent key simply means no probe ran.

    *exit_reasons* maps a ``running`` entry's key to the drive's own
    ``drive_exited`` audit summary for THIS launch (#1845/#1844) — see
    :func:`_reconcile_running` for what it changes (wording, and — when
    *exit_refused* also marks the entry — the ``retry``/``exhausted``
    decision itself) and why "for this launch" matters (a stale reason from a
    prior attempt on the same entry must never be replayed as if it explained
    the current one).

    *exit_refused* maps the same keys to ``True`` when that exit was a
    PERMANENT pre-dispatch guard refusal (``coord.drive.
    EXIT_DISPATCH_REFUSED``) rather than a transient death (#1844). Unlike
    *exit_reasons*, this DOES change the decision: such an entry reconciles
    straight to ``blocked`` with ``attempts`` unchanged, never ``retry`` —
    see :func:`_reconcile_running`'s ``refused`` branch.

    *exit_dead_end* is the #2019 twin: ``True`` when the exit was
    ``coord.drive.EXIT_DEAD_END`` (the row was terminal and unactionable).
    Same disposition, same branch, different wording — a relaunch against an
    unchanged dead-end row reproduces the dead end exactly, so it too costs no
    attempt.

    *now* is the shell's ``time.time()``, passed in rather than read here (see
    the module docstring).  It powers #1794's startup grace window on both
    sides of the tick: a recently-launched entry never reconciles to ``retry``
    (:func:`_reconcile_running`), and no entry is relaunched while its last
    launch is still that recent (step 4 below).  ``None`` disables the window
    entirely, which is the pre-#1794 behaviour — the production shell always
    passes a real clock.

    *local_host* is the shell's identity for the machine THIS tick is running
    on (#1870).  It powers the cross-host guard in :func:`_reconcile_running`:
    an entry whose ``launch_host`` names a DIFFERENT machine reconciles to
    ``unknown`` rather than ``retry``, because this tick's tmux read cannot
    see that host at all.  ``None`` disables the check entirely, the
    pre-#1870 behaviour — the production shell always passes its own
    hostname.

    *cordons* maps a machine name to the reason it is under a #2101 release
    cordon ("cordoned: draining for v0.5.31").  Two distinct effects, because
    a drive occupies two machines:

    * this tick's own host (*local_host*) cordoned ⇒ launch NOTHING at all,
      because ``coord drive --tmux`` starts its session HERE.  This is the
      hole #2101 names outright: `coord/drive.py` checks pause only when
      routing a *worker*, so before this the main launcher walked straight
      through the cordon and the fleet could never drain.
    * an entry pinned (``--machine``) to a cordoned host ⇒ that ENTRY defers,
      position unchanged, no attempt spent; the walk moves on to the next
      entry, which may well be launchable on an uncordoned machine.

    Reconciliation (steps 1/1b) still runs under a cordon, and that is the
    whole point: a cordon that also froze the queue's view of reality would
    leave a finished drive's `running` row pinning propagation forever — the
    #2110 deadlock, re-created by the very mechanism meant to end it.  A
    cordoned tick is exactly `--reconcile-only`.

    *no_eligible_host* (#3600) maps a REPO name to the reason every machine
    that could run it is currently paused or cordoned — ``{"quadraui":
    "every host that can run quadraui is paused or cordoned right now ..."}``
    — precomputed by the shell from the SAME full, cordon-inclusive
    ``coord.machine_pause.paused_set()`` that ``coord.drive_state.
    pick_machine_choice`` filters its candidates against at actual-launch
    time (one question, one answer — #2096/#2085), restricted to repos that
    actually have an UNPINNED waiting entry so a fleet with none costs
    nothing to compute. ``cordons`` above answers "is a PINNED entry's named
    destination cordoned"; this answers the equivalent question for an
    unpinned entry, whose destination is never named until launch — see
    :func:`_no_eligible_host_reason`. A repo absent from the mapping (or the
    mapping being ``None``) behaves exactly like pre-#3600: nothing deferred
    on this account.

    *editable_drift* is ``(repo_root, shown)`` (a rendered branch label —
    see :func:`coord.cli._editable_checkout_drift`) when THIS host's own
    ``coord`` is an editable checkout that has drifted off its default
    branch, or ``None`` when it hasn't (the overwhelming common case — a
    release install, or an editable one still cleanly on `main`). #2314:
    this used to be advisory-only — a warning printed at CLI startup
    (`coord.cli._warn_if_editable_checkout_moved`) that nothing unattended
    ever reads. Non-``None`` here launches NOTHING this tick, same posture
    and same position as a local cordon (checked immediately after it,
    before capacity) — reconciliation still runs, for the identical #2110
    reason a cordon doesn't freeze it either. Deliberately host-scoped, not
    fleet-scoped: a drifted checkout only makes THIS host's tick
    untrustworthy, not every host's.

    *live_ci_gate* maps a `parked` entry's key to whether a FRESH,
    single-entry re-derivation of its gate — computed by the shell THIS
    tick, via :func:`coord.merge_queue.entry_gate_status` with a live
    ``ci_store``/``gh_ops``, the same backend ``coord merge --plan`` builds
    — still finds it blocked (#2182). A key present here is authoritative
    over both the cached board's `merge_ci_pending` and the #2158 staleness
    ceiling below: there is no ceiling to apply to a reading taken just now.
    A key ABSENT (the entry isn't CI-parked, or the shell's live check
    itself couldn't be made — no PR yet, an unreadable config, a `ci_store`
    that failed to build) falls through unchanged to the pre-#2182 path,
    the #2158 ceiling included — see
    :func:`coord.commands.drive_queue._fetch_live_ci_gate` for the shell
    side, which computes this ONLY for the bounded set of entries currently
    `parked` on a CI reason, never the whole queue. `True` is NOT simply
    "stay parked" any more (#2556): it means the fresh read isn't
    ``PLAN_READY``, which is true both while checks are still genuinely in
    flight (or mid one of their own bounded self-refreshing windows —
    :func:`~coord.merge_queue.is_ci_pending_reason`/`is_ci_infra_reason`/
    `is_ci_flaky_reason`/`is_ci_unreadable_reason`, stay parked) AND once
    they have reported a TERMINAL verdict against the code (a plain "CI
    failed: ..." reading with none of those prefixes — resume instead, so a
    completed, failing run can never be indistinguishable from a slow one).
    See *live_ci_gate_reason* just below, which is what makes that
    distinction possible.

    *live_ci_gate_reason* (#2347, extended by #2556) is *live_ci_gate*'s
    companion: the reason text the SAME fresh `entry_gate_status` call
    returned, for entries whose reading is STILL not `PLAN_READY`. #2556
    gives it a first, decisive job: when this text carries none of the
    self-refreshing prefixes (`is_ci_pending_reason`/`is_ci_infra_reason`/
    `is_ci_flaky_reason`/`is_ci_unreadable_reason`), `live_ci_gate`'s `True`
    is overridden into a resume — see `plan_tick`'s body. When it DOES carry
    one of those prefixes, this reason is used the pre-#2556 way: only to
    rewrite a still-parked entry's `last_reason` when the fresh reading is
    `CI_UNREADABLE_PREFIX`-shaped and differs from what is currently stored,
    so `coord drive-queue list`/`status` shows "GitHub could not be reached"
    the moment that becomes the real cause, instead of silently keeping
    whatever reason the entry happened to park on originally (which
    #1891/#1892/#2252's "still shut ⇒ no reconcile, no write" rule would
    otherwise leave frozen indefinitely —
    see the issue for the observed incident: a stale "CI running: ..."
    reason surviving a run of transient GitHub API 503s for most of
    `PARK_STALE_SECONDS` with no operator-visible signal of the real cause).
    A key ABSENT here changes nothing — same as an absent `live_ci_gate` key.

    *live_blocked_gate* is #2230's counterpart, for `blocked` instead of
    `parked`: maps a RE-EVALUABLE `blocked` entry's key (never one
    :func:`is_permanent_block_reason` recognises — the shell never even
    computes a reading for those, see
    :func:`coord.commands.drive_queue._fetch_live_blocked_gate`) to whether a
    fresh single-entry `entry_gate_status` re-derivation, taken THIS tick,
    still finds it blocked. Same authority rule as *live_ci_gate*: present
    beats the cached board's `IssueFacts.merge_gate_status`; absent falls
    through to it. See :func:`_blocked_gate_reading`.

    *live_blocked_gate_reason* (#3460) is *live_blocked_gate*'s own
    `live_ci_gate_reason` counterpart: the reason text behind whichever way
    the SAME fresh read came back, for a key also present in
    *live_blocked_gate*. Used only when that reading is CONFIRMED still
    shut (`True`) — :func:`_reconcile_blocked` surfaces it so a `blocked`
    entry whose gate the #3460 incident's sweep bug used to misreport as an
    "unconfirmed probe failure" now shows the real cause (which gate, and
    why) instead, without discarding the entry's own original block reason.
    A key ABSENT here changes nothing: exactly the pre-#3460 silent
    "confirmed shut, nothing new to say" rendering.

    *live_blocked_unreadable* (#2806) maps a `blocked` entry's key to a
    short human-readable reason the shell's live probe for THAT entry was
    attempted this tick but came back with no evidence at all — a key
    ABSENT from *live_blocked_gate* is ambiguous on its own (never asked, or
    asked and failed?); this dict disambiguates it. Only consulted once
    *live_blocked_gate* and the cached board both have nothing for this
    entry (:func:`_blocked_gate_reading` returns ``None``) — see
    :func:`_reconcile_blocked_unreadable` for the full decision and why "I
    could not read this gate" must render differently from "I read it and
    it is still shut".

    *merge_only_ready* (#2350) maps a key to whether — GIVEN this SAME tick
    already found its live gate clear (*live_ci_gate* reading `False` for a
    `parked` entry, *live_blocked_gate* reading `False` for a `blocked` one)
    — the board's own recorded pipeline state ALSO shows Test `passed` and
    Review `approve` already, i.e. Merge is the only gate that was ever
    still shut. `True` there swaps what would have been today's `resumed`
    reconcile (write `STATE_WAITING`, compete for next tick's launch slot)
    for a `merge_only` one instead (write nothing; the shell attempts
    `coord merge --only` directly, this tick, no relaunch, no capacity
    spent) — see :class:`Reconcile`'s `merge_only` outcome and
    :func:`coord.commands.drive_queue._fetch_merge_only_ready` for how the
    shell computes it. A key ABSENT or `False` changes nothing: the entry
    takes exactly the pre-#2350 `resumed` path, so an unreadable board, a
    missing PR, or Test/Review genuinely not both satisfied yet all degrade
    to today's behaviour, never to a wrongly-skipped relaunch.

    The algorithm, from #1754, plus #1757's step 2, #1891's step 1b, #2055's
    extension of it, #2230's further extension for `blocked`, #2362's
    narrower extension of THAT, and #4218's extension to `merged-partial`:

    1. Reconcile every ``running`` entry (:func:`_reconcile_running`).
    1b. Re-check every ``parked``/``blocked``/``failed``/``merged-partial``
        entry against the CURRENT board: landed ⇒ ``done`` (#1891 for
        ``parked``, #2055 for ``blocked``/``failed``). A ``merged-partial``
        entry is ALWAYS already landed (its own PR merged) so it gets a
        narrower question instead (#4218): its issue closing specifically
        ⇒ ``done``; still open ⇒ untouched, same "no write, nothing to
        report" posture as the others below. Not-yet-landed then also
        checks the gate,
        for ``parked`` and (#2230) for RE-EVALUABLE ``blocked`` entries
        alike: cleared ⇒ ``waiting`` (falls into step 4 on this SAME tick,
        `blocked`'s `attempts` reset to 0 — see :func:`_reconcile_blocked`);
        still shut, or no evidence either way ⇒ untouched, no write, nothing
        to report. A PERMANENTLY-blocked entry (#1844/#2019) and a `blocked`
        entry re-cleared and re-blocked :data:`MAX_BLOCKED_RESUMES` times
        already are never resumed — the former can never change, the latter
        is oscillation, a signal in its own right (see the `oscillating`
        reconcile outcome). ``failed`` gets the landed check only, same as
        before #2230 — this never resurrects an entry for dispatch on its
        own, only lets a finished one stop claiming to be unfinished. Never
        spends an attempt either way (beyond the reset above) — a missing
        verdict is not a failed one. Before #2230's gate re-check even runs,
        a `blocked` entry whose OWN `last_reason` is `_resolve_prereqs`'s
        "queued but blocked/failed — it will never satisfy" verdict gets ITS
        `after=` graph re-derived fresh instead (:func:`_reconcile_blocked_
        after`) — #2230's `_blocked_gate_reading` has no evidence at all for
        an entry that never reached the merge queue, so without this an
        entry blocked purely on a dead pre-req would never notice that
        pre-req later landing. Every named pre-req now `facts.landed` ⇒
        ``waiting``, attempts reset, same shape as #2230's resume; anything
        else (a different cause, a still-unsatisfied/unsatisfiable graph)
        falls straight through to #2230's check unchanged.
    2. Resolve deploy gates (:func:`_resolve_holds`).  A gate left closed with
       ``scope=fleet`` returns immediately with no launch and a HELD alert —
       before the capacity check, and regardless of how eligible the rest of
       the queue is.  The DEFAULT scope, ``entry`` (#2186), does not: it holds
       only entries whose own ``after=`` names the gated key, resolved inside
       step 4's ``_resolve_prereqs`` call, and the walk continues past it —
       an unrelated waiting entry launches in this same tick even while the
       gate stays shut. That "even with free capacity and an eligible
       successor" clause is the entire feature either way: the DEPENDENT is
       exactly the thing that must not run until the deploy lands, whether or
       not anything else in the queue also has to wait for it.
    3. ``free = capacity - occupied``; ``<= 0`` returns with no launch and no
       alert — being at capacity is the queue working, not a problem to
       report.
    4. Walk ``waiting`` by ``position``, FIRST ELIGIBLE WINS: an entry still
       inside its startup grace window defers (#1794); an entry whose own
       issue is already landed (merged or closed) reconciles straight to
       ``done`` without ever launching (#1873) — checked before its `after=`
       graph, so a landed entry is never blocked or deferred on account of its
       own now-irrelevant pre-reqs; unsatisfiable blocks and escalates,
       unsatisfied defers (position unchanged); an entry whose REPO is already
       at *max_parallel_per_repo* defers too (#1972, checked LAST — a broken
       pre-req is a permanent fact and must still escalate, whatever the
       repo's occupancy is doing this tick); the first eligible entry is the
       launch.  Everything after the launch is walked in REPORT-ONLY mode
       (``Deferral.counted=False``, no updates) so ``--dry-run`` can explain
       the rest of the queue — including against the launch's own repo, which
       the report-only pass counts as occupied.
    5. No launch with at least one entry STILL genuinely waiting (deferred or
       blocked — #1873 reconciliations do not count, see below) ⇒ exactly ONE
       queue-level alert.  #1972's repo-limit deferrals do not count either:
       a queue whose every remaining entry is waiting on its own repo's
       in-flight work is saturated, not stalled, and alerting on it every tick
       is how an alert channel gets muted (same reasoning as step 3).

    An entry reconciled from ``running`` back to ``waiting`` in step 1 IS
    walked in step 4 — its attempt was already consumed — but #2273 puts a
    SECOND bound on that same-tick relaunch, distinct from #1794's below: a
    ``retry`` this tick (or one still inside its window from a prior tick) is
    also checked against :func:`_retry_backoff_reason`, which now usually
    defers it rather than launching it immediately. Before #2273 that
    relaunch happened unconditionally the instant a death was confident
    enough to call ``retry`` at all — the entire point being "don't idle a
    whole interval" — which is exactly how quadraui#508 fit both of its
    attempts into six minutes on 2026-08-15 and gave up before a genuinely
    transient condition had time to clear. A gate RELEASED in step 2, or a
    ``parked``/``blocked`` entry step 1b resumes on POSITIVE evidence the
    gate cleared, still falls straight through into step 4 with NO backoff —
    :func:`_retry_backoff_reason` only fires for ``attempts > 0``, and #2230
    resets those to 0 on resume — because that class already has real
    evidence the condition is gone; only a plain ``retry``, which has none,
    needs pacing at all.

    #1794 puts a further bound on same-tick relaunch, and it is the reason
    the grace window is checked TWICE.  Step 1 can only produce a ``retry``
    for an entry whose launch is older than *grace_seconds*, so the relaunch
    is only ever of a drive the tick is confident is gone; and step 4 refuses
    the launch outright for anything launched more recently, whatever put it
    back in ``waiting``.  Between them, no single tick can start a second
    ``coord drive`` for an issue whose first one may still be coming up.

    *roll_pending_reason* (#2587) is non-empty when a fleet roll is queued for
    the next inter-drive gap (see :class:`RollPending`) — the shell's rendered
    ``RollPending.describe()``, e.g. ``"roll pending: v0.5.230
    (nightly-window)"``. Checked immediately after the drift check (step 2c)
    and, like both it and the cordon, BEFORE capacity: this tick launches
    NOTHING however many slots are free, however many entries are eligible.
    Reconciliation (steps 1/1b) still runs — same reasoning as the cordon and
    drift checks: the whole point of #2587 is that the tick keeps noticing
    reality even while it refuses to act on it, so :attr:`TickPlan.occupied`
    stays truthful and the shell can tell the moment it drops to ``0`` — the
    inter-drive gap this marker is waiting for. This function does not decide
    WHEN to fire the roll or how long the marker may stay pending; it merely
    plays the same "launch nothing, but say why" role the cordon and drift
    checks do. The shell owns the TTL/deferral-ceiling bound (:meth:`RollPending
    .expired`) and the actual ``systemctl`` call once ``occupied`` reaches 0.

    *roll_pending_set_at* (#4564) is the SAME marker's ``set_at`` — passed
    separately from *roll_pending_reason* (its already-rendered text) because
    this is the one raw number :func:`describe_roll_pending_hold` needs to
    decide whether the hold has gone on long enough to stop being routine.
    ``None`` (the default, and what every caller that predates #4564 gets)
    disables that escalation entirely — this tick still refuses to launch
    exactly as before, it just never raises :attr:`TickPlan.alert` for it,
    matching the pre-#4564 "#2587 is explicit that a held-for-a-roll queue
    must never read as broken" posture outright rather than only below a
    threshold it does not know.

    *live_prereq_terminal* (#2602) maps a dep key to ``True`` when
    ``coord.commands.drive_queue._fetch_live_prereq_terminal`` took a live
    ``github_ops.work_is_terminal`` read THIS tick and confirmed the issue is
    closed or its PR merged — passed straight through to every
    :func:`_resolve_prereqs` call (the launch walk's `waiting`-entry checks)
    and to :func:`_reconcile_blocked_after` (the `blocked`-entry self-heal).
    This is the recovery half of #2602: `board.facts(dep).landed`, which
    both of those already consult first, is a periodic `/board` build, not a
    live read, and a pre-req that has JUST left the queue (merged, issue
    closed) can outrun that cache — reading as unsatisfiable
    ("not queued, not merged and not open on the board") and permanently
    blocking every dependent chained `--after` it, recoverable before this
    only by an operator `remove` + `add` (coord-portal#145/#149/#150,
    2026-08-22). A dep ABSENT here (the shell's bounded live check never ran
    for it, or ran and came back inconclusive) leaves both call sites to
    their pre-#2602 behaviour — never a false "satisfied".

    *prereq_truth* (#3934) maps a dep key to its LIVE, just-reconciled
    :class:`~coord.entry_truth.EntryTruth` — passed straight through to the
    same two call sites *live_prereq_terminal* is, where it is what
    actually decides (:func:`_prereq_truth_verdict`) rather than the dep's
    own queue-row ``state``. A key ABSENT here (no caller-side wiring has
    computed a live truth for that dep this tick — true of every production
    caller today) leaves both call sites to their pre-#3934 behaviour.

    *tranche_members* (#4227) maps an issue key to the master key of the
    in-flight tranche row whose single closing PR will close it
    (:func:`tranche_prereq_members`, built by the shell from this tick's
    `tranche_rows`). Threaded to the same `after=` checks
    *live_prereq_terminal* reaches — the launch walk's
    :func:`_resolve_prereqs` calls and the `blocked`-row sweep's
    :func:`_reconcile_blocked_after` — so an `after=` edge naming a
    riding child defers on the tranche instead of reading as satisfied
    (or dead) for want of a `QueueEntry` of its own. ``None``/empty is
    the pre-#4227 behaviour, and is what a tick with no tranche rows
    passes.

    *ride_along_members* (#4243 part 7) is the identical mapping for an
    in-flight ride-along bundle (:func:`ride_along_prereq_members`, built
    by the shell from this tick's riding `ride_along_members` rows) —
    threaded to the same `after=` checks, for the same reason.
    ``None``/empty is what a tick with no riding members passes.

    *stack_candidates* (#4497) maps a dep key to a LIVE
    `coord.branch_model.StackPrereqFacts` the shell gathered THIS tick
    (`coord.commands.drive_queue._fetch_stack_candidates`), threaded
    straight through to :func:`_resolve_prereqs`'s own one-level-only
    stacking pre-check — see that function's docstring. ``None``/empty
    (every caller that predates #4497, and every repo that hasn't opted
    into ``pipeline.stacking``) is the pre-#4497 behaviour exactly: a row
    with an unmet `after=` edge still waits for it to land, whatever its
    own in-flight/approval state.

    *fix_round_config_default* (#2972) is ``pipeline.max_fix_rounds`` — the
    SAME value the shell also hands ``_launch_argv`` to compute the actual
    ``coord drive --max-fix-rounds`` this tick launches. Threaded straight
    through to :func:`_reconcile_running`'s fix-round ceiling check, so a
    relaunch decision and the launch it gates always agree on the budget.
    ``None`` (the default) falls back to :data:`DEFAULT_TICK_MAX_FIX_ROUNDS`,
    same as every other caller of :func:`effective_max_fix_rounds`.

    *live_running_merge_gate* (#3577) maps a ``running`` entry's key to
    whether a FRESH, single-entry re-derivation of its merge gate — taken
    live THIS tick by :func:`coord.commands.drive_queue.
    _fetch_live_running_merge_gate`, the same mechanism *live_ci_gate*/
    *live_blocked_gate* already use for ``parked``/``blocked`` — still
    finds it shut. Threaded straight through to :func:`_reconcile_running`'s
    #2972 ceiling exemption check (:func:`_running_merge_gate_reading`),
    where it is preferred OVER ``facts.merge_gate_status`` — the board's
    cached ``merge_plan`` reading, which the daemon-host tick never
    populates at all, so without this override the exemption could never
    fire there. A key ABSENT here falls back to ``facts.merge_gate_status``,
    unchanged from the original #3577 behaviour — the live override, not
    the cached fallback, is what actually fires in production.

    *live_running_merge_gate_reason* (#3577) is *live_running_merge_gate*'s
    own reason-text sibling, surfaced in the #2972 ceiling's own ``exhausted``
    message when the gate is confirmed still shut despite *own_reason*
    naming a merge-gate block — so an operator reading the block sees WHY
    the exemption did not apply, not just that it didn't.

    *max_resumes_per_tick_per_repo* (#3536) caps how many CONFIRMED-CLEAR
    `blocked`-entry resumes/merge-only releases THIS tick grants per repo,
    from EITHER `_reconcile_blocked`'s gate-clear check or
    `_reconcile_blocked_after`'s `after=` prereq-chain resume (#2362/#2756)
    — see :data:`DEFAULT_MAX_RESUMES_PER_TICK_PER_REPO` for why both count
    against the same cap. The ``resumed``/``merge_only`` reconciles beyond
    the cap are replaced with a ``resume_staggered`` one: no state write,
    so the entry stays `blocked` and re-enters this same check next tick,
    where it either wins a slot then or is staggered again. Every state
    other than `blocked` is unaffected. ``None`` or ``0`` disables the cap
    entirely (unstaggered — the only behaviour this repo's test suite
    exercised before #3536).

    *live_test_routing_clear* (#3695) maps a `blocked` entry's key to
    whether a FRESH re-check taken live THIS tick by
    :func:`coord.commands.drive_queue._fetch_live_test_routing_clear`
    (composing :func:`coord.smoke.required_caps_from_test_reason` and
    :func:`coord.smoke.test_stage_routable_now` — the SAME capability/
    pause/cordon/cap-check logic dispatch-time ``rank_smoke_machines``
    already uses) found at least one capability-matched, unpaused,
    uncordoned machine under its cap whose cached health agrees with its
    declared capabilities. Threaded straight through to
    :func:`_reconcile_blocked_test_routing`, called BEFORE
    :func:`_reconcile_blocked` in the `STATE_BLOCKED` branch below — the
    ONLY re-check this issue authorises for a `test_stage_blocked` routing
    dead end, which :func:`is_permanent_block_reason` otherwise treats as
    permanent, same as every other `(#2019)` shape. A key ABSENT here (no
    live opinion this tick) leaves the row `blocked`, unchanged.

    *live_test_routing_reason* (#3695) is *live_test_routing_clear*'s own
    human-readable sibling, folded into the self-clear's `last_reason` so
    `coord drive-queue list`/`status` shows WHAT became routable, not just
    that something did.

    *live_credential_routing_clear* (#4004) is the Work-dispatch sibling of
    *live_test_routing_clear*: maps a `blocked` entry's key to whether a
    FRESH re-check taken live THIS tick found at least one capable,
    unpaused machine whose live credential/health probe now passes.
    Threaded straight through to
    :func:`_reconcile_blocked_credential_routing`, called right after
    :func:`_reconcile_blocked_test_routing` in the `STATE_BLOCKED` branch
    below — the re-check this issue authorises for a `coord.dispatch_
    liveness.PREDICATE_MACHINE_UNHEALTHY` refusal
    (`coord.dispatch_liveness.is_credential_probe_refusal_reason`), which
    carries none of `_PERMANENT_BLOCK_MARKERS`' text and so was never
    treated as permanent in the first place — but which also had NOTHING
    re-examining it before this existed. A key ABSENT here (no live
    opinion this tick) leaves the row `blocked`, unchanged.

    *live_credential_routing_reason* (#4004) is *live_credential_routing_
    clear*'s own human-readable sibling, folded into the self-clear's
    `last_reason` the same way *live_test_routing_reason* is.
    """
    ordered = sorted(entries, key=lambda e: (e.position, e.key))
    states: dict[str, str] = {e.key: e.state for e in ordered}
    by_key = {e.key: e for e in ordered}
    # #2273: `states` above already follows "prefer this tick's fresh write
    # over the frozen `ordered` snapshot" for `state`; the backoff check
    # needs the SAME rule for `attempts` (a #2230 resume this tick resets it
    # to 0, and `entry.attempts` on the frozen snapshot would still show the
    # pre-reset value) and for the wall-clock moment the most recent death
    # was recorded (only known fresh for an entry THIS tick reconciled
    # `running` → `retry` — everything else falls back to the entry's own,
    # already-persisted `retry_backoff_at`). See `_retry_backoff_reason`'s
    # docstring for why both are passed in rather than read off `entry`, and
    # for why `retry_backoff_at` — not `reason_at` — is the persisted field
    # this falls back to (the post-review #2273 "moving target" fix).
    effective_attempts: dict[str, int] = {e.key: e.attempts for e in ordered}
    retry_backoff_at_map: dict[str, float] = {}
    # #2411: same "prefer this tick's fresh write" rule, this time for the
    # real death cause `_backoff_reason` below folds into its combined
    # `last_reason` — see `_augment_backoff_reason`. Without this, an entry
    # that dies and hits the backoff check in the SAME tick (step 1 above,
    # then step 4 below) would combine against its STALE pre-tick
    # `entry.last_reason` — one tick behind the death this walk just
    # recorded — instead of the `own_reason`-based text `reconcile.reason`
    # carries fresh, right below.
    effective_last_reason: dict[str, str] = {e.key: e.last_reason for e in ordered}
    # #4216: a dep key's own active `coord drive-queue note` record, when
    # one exists — threaded to `_resolve_prereqs`/`diagnose_blocked_after`/
    # `_reconcile_blocked_after` the same way `effective_last_reason` above
    # is, so the launch walk's "it will never satisfy" verdict for a
    # dependent can read "held by ..." instead the SAME tick a rescue is
    # recorded, without waiting on a stale snapshot. Run through
    # `fresh_interventions` so a record old enough to render `STALE` on its
    # own held row drops out here too, instead of deferring the dependent
    # forever on a claim the row itself no longer stands behind.
    effective_interventions: Mapping[str, Mapping[str, Any]] = fresh_interventions(
        {e.key: e.intervention for e in ordered if e.intervention}, now,
    )

    def _refresh_only(reason: str, current: str) -> dict[str, Any]:
        """``{}`` unless *reason* is non-empty and differs from *current*.

        #3461: a `counted=False` deferral must never bump `deferrals` or feed
        the queue-level alert (see `Deferral`'s own docstring on that flag) —
        but the descriptive TEXT still has to keep up with reality when the
        walk re-derives it for an entry that isn't actually competing for a
        slot this tick (the queue is at capacity, or this entry sits behind
        an already-chosen launch in the report-only tail). Writing ONLY on a
        real change means `reason_at` — stamped by
        `coord.state._update_drive_queue_entry_local` whenever `last_reason`
        is present in the same update, #2133 — only moves when the text
        actually does, so the `(Nm ago)` age it powers keeps meaning "how
        long this has been true" rather than "how long since some tick
        happened to re-walk this row". An empty *reason* (the fully-eligible,
        nothing-to-report shape `_Verdict(True)` returns) writes nothing —
        overwriting a real reason with blank text would be a regression, not
        a refresh.
        """
        if not reason or reason == current:
            return {}
        return {"last_reason": reason}

    reconciles: list[Reconcile] = []
    blocked: list[Blocked] = []
    deferrals: list[Deferral] = []
    # #2350: entries this tick decided to attempt `coord merge --only` on
    # directly rather than relaunch — see `Reconcile`'s `merge_only` outcome.
    merge_only_candidates: list[QueueEntry] = []
    # #3536: how many `_reconcile_blocked` CONFIRMED-CLEAR resumes/merge-only
    # releases this tick has already granted, per repo — see the stagger
    # check inside the `STATE_BLOCKED` branch below.
    resume_quota_used: dict[str, int] = {}
    occupied = 0
    # #1972: the same count, keyed by repo.  Populated from the SAME
    # `reconcile.occupies` verdict as `occupied` above — one source of truth, so
    # the per-repo view can never claim a slot the global view does not.
    repo_occupied: dict[str, int] = {}
    # #4564: the KEYS behind `occupied` — who, by name, this tick's own
    # reconciliation found still holding a slot open. Populated from the
    # identical `reconcile.occupies` verdict, so a row named here is always
    # one the global/per-repo counts above also charge — never a second,
    # independently-derived list that could drift from them (#2085).
    roll_pending_holder_keys: list[str] = []
    repo_capacity = max(0, int(max_parallel_per_repo))
    # #3423: per-repo overrides, normalised the same way as the fleet
    # default above, and trimmed to the ones that actually differ from it so
    # `TickPlan.repo_capacities` keeps its "an entry here means an override
    # applied" meaning.
    repo_capacities: dict[str, int] = {
        repo: max(0, int(limit))
        for repo, limit in (repo_max_parallel or {}).items()
        if max(0, int(limit)) != repo_capacity
    }

    def _capacity_for(repo: str) -> int:
        """This repo's effective ceiling: its own override, else the
        fleet-wide one.  `0` (either source) means no ceiling at all."""
        return repo_capacities.get(repo, repo_capacity)

    # Cycles are re-checked here, not just at `add` time: `remove` can leave
    # the surviving edges in a shape `add` never validated, and a hand-edited
    # DB row is always possible.  A cycle makes every member unsatisfiable.
    # Computed up front (not just before step 4's launch walk, which used to
    # be the only consumer) because #2362's `blocked`-entry re-check below
    # also needs it — both call sites want the SAME cycle read for THIS tick.
    cycle_keys: dict[str, str] = {}
    cycle = find_cycle({e.key: list(e.after) for e in ordered})
    if cycle is not None:
        message = "dependency cycle: " + " -> ".join(cycle)
        for key in cycle:
            cycle_keys[key] = message

    for entry in ordered:
        if entry.state != STATE_RUNNING:
            continue
        reconcile, block = _reconcile_running(
            entry,
            board,
            max_attempts,
            now=now,
            grace_seconds=grace_seconds,
            local_host=local_host,
            exit_reasons=exit_reasons,
            exit_refused=exit_refused,
            exit_dead_end=exit_dead_end,
            live_prereq_terminal=live_prereq_terminal,
            fix_round_config_default=fix_round_config_default,
            live_running_merge_gate=live_running_merge_gate,
            live_running_merge_gate_reason=live_running_merge_gate_reason,
        )
        if (
            reconcile.outcome == "merge_only"
            and max_resumes_per_tick_per_repo is not None
            and max_resumes_per_tick_per_repo > 0
        ):
            # #3536's stagger applies here too: a latch clearing for many
            # `running` entries on the same tick is the identical
            # synchronized-poll shape the `blocked`-loop cap below exists
            # for — see its comment for the incident. Shares
            # `resume_quota_used` with that loop so the two paths draw from
            # one per-repo budget, not two independent ones.
            used = resume_quota_used.get(entry.repo, 0)
            if used >= max_resumes_per_tick_per_repo:
                reason = (
                    f"{entry.key}'s merge gate reads clear, but this tick "
                    f"already released {max_resumes_per_tick_per_repo}/"
                    f"{max_resumes_per_tick_per_repo} {entry.repo} resume "
                    "slot(s) — staggering to avoid a mass clear tripping "
                    "GitHub's secondary rate limit fleet-wide; attempting "
                    "the merge-only landing on a later tick instead"
                )
                reconcile = Reconcile(
                    entry.key,
                    "resume_staggered",
                    reason,
                    occupies=False,
                    updates=_refresh_only(reason, entry.last_reason),
                )
                block = None
            else:
                resume_quota_used[entry.repo] = used + 1
        reconciles.append(reconcile)
        if reconcile.outcome == "merge_only":
            # `_reconcile_running` hands back the exact same `merge_only`
            # outcome shape `_reconcile_blocked` returns for a cleared gate
            # — no state write, so the shell decides the entry's real next
            # state from the live `coord merge --only` attempt's outcome
            # (`_run_merge_only_candidates`). Route it the same way: skip
            # the ordinary occupancy/state/attempts bookkeeping below
            # entirely and let it ride this tick's merge-only pass instead
            # of sitting in `waiting` behind brand-new Work/fix dispatch.
            merge_only_candidates.append(entry)
            continue
        if reconcile.occupies:
            occupied += 1
            repo_occupied[entry.repo] = repo_occupied.get(entry.repo, 0) + 1
            roll_pending_holder_keys.append(entry.key)
        new_state = reconcile.updates.get("state")
        if new_state:
            states[entry.key] = str(new_state)
        new_attempts = reconcile.updates.get("attempts")
        if new_attempts is not None:
            effective_attempts[entry.key] = int(new_attempts)
        if reconcile.outcome == "retry" and now is not None:
            # #2273: this IS the moment the death got recorded — `reconcile
            # .updates` (below, via `_apply_writes`) persists `now` to the
            # new `retry_backoff_at` column, so `now` is the truthful value
            # for a backoff check reached later in this SAME tick, not the
            # entry's stale pre-tick `retry_backoff_at`.
            retry_backoff_at_map[entry.key] = now
        if reconcile.outcome == "retry":
            # #2411: `reconcile.reason` IS `reconcile.updates["last_reason"]`
            # (the retry branch of `_reconcile_running` builds both from the
            # same local `reason`) — the real death cause, `own_reason` plus
            # its #2273 dispatch-note/#2363 empty-branch-note. Recorded here
            # so a backoff check reached later in THIS tick combines against
            # it instead of the pre-tick `entry.last_reason`.
            effective_last_reason[entry.key] = reconcile.reason
        if block is not None:
            blocked.append(block)
            states[entry.key] = STATE_BLOCKED

    # #1891 step 1b: re-check every `parked` entry against the CURRENT board,
    # independent of capacity/holds below — mirrors step 1's own `done` check
    # (an entry can land while parked exactly as it can while running) and,
    # like step 1, never spends an attempt either way. `entry.landed` wins
    # unconditionally over "still gated", same ordering `_reconcile_running`
    # uses for a `running` entry. A gate that CLEARED flips `states` straight
    # to `waiting` here — not `by_key`, which stays whatever DQ-1 loaded — so
    # it falls into the SAME step-4 walk below, on the SAME tick, exactly
    # like a deploy gate released in step 2 (see this function's docstring
    # for why that same-tick fall-through matters). A gate that is STILL
    # shut is left alone entirely: no reconcile, no write, nothing to
    # report — the parked row itself, rendered by `coord drive-queue list`/
    # `status`, already answers "why isn't this launching".
    #
    # #2055 extends the SAME `landed` check to `blocked` and `failed`
    # entries. `blocked`/`failed` are terminal for dispatch — the queue gave
    # up on them, and this loop must NOT resurrect them for a relaunch, the
    # way the `parked` branch below resumes to `waiting` on cleared CI. But
    # "the queue gave up" and "the work is done" are independent facts: a
    # human fixes a blocked/failed issue by hand and merges it out of band
    # exactly as often as a parked one lands while its gate is still shut.
    # Without this, that merge is invisible forever — `blocked`/`failed`
    # have no other re-check, so the board keeps reporting finished work as
    # outstanding until someone notices and runs
    # `coord drive-queue remove`. See #1956 for a live instance.
    #
    # #3368: `facts.landed` ALONE is the same periodic `/board` cache
    # `_resolve_prereqs`'s dependent-side check learned, via #2602/#2850, NOT
    # to trust unconditionally — a `parked`/`blocked`/`failed` row's OWN
    # issue can merge out of band (an operator's `coord drive` to
    # completion, same as the vimcode#1059 incident) and outrun that cache
    # exactly as easily as a dependent's pre-req can. Before this, the
    # dependent side had a live recovery path (`live_prereq_terminal`) and
    # THIS self-check did not — so a leaf `blocked` row with no dependent
    # naming it in `after=` had no live check racing for it at all, and even
    # a row WITH a dependent only got saved indirectly, by that dependent's
    # OWN `after=` re-derivation (`_reconcile_blocked_after`) rather than
    # this row's own state ever correcting. `live_prereq_terminal` is the
    # SAME per-tick live re-check both call sites already share — one
    # question ("has this key's issue actually landed?"), one answer,
    # whether asked on behalf of the row itself or a dependent chained
    # `--after` it.
    #
    # #4218 widens this to `merged-partial`: that row's own issue stays OPEN
    # until board-doctor follow-through (or an operator by hand) files the
    # remainder and closes it, and nothing before this re-checked that row
    # once it went `merged-partial` — it sat stale forever, even after its
    # issue closed. The check CANNOT simply join the `facts.landed`
    # condition the loop below uses for `parked`/`blocked`/`failed`: a
    # `merged-partial` row is `facts.landed` ALREADY (its own PR merged —
    # that is how it got this state in the first place), so that condition
    # is true on every tick whether or not the issue has since closed, and
    # writing its generic "done — issue already merged ..." text over a row
    # that is NOT actually settling to `done` would be exactly the stale,
    # misleading line this issue exists to stop showing. The question this
    # branch asks is narrower and different: not "has it landed" (already
    # true) but "has its issue since CLOSED" — so it checks `facts.closed`
    # directly, and only ever writes when that is true. Deliberately NOT
    # widened with a `live_prereq_terminal` fast path the way the
    # `parked`/`blocked`/`failed` sweep below is: a live confirmation can
    # land ahead of the cache that the `#3863` pass right below reads from,
    # which would write this row `done` on one tick and have `#3863` read
    # the still-stale cache back to `merged-partial` on the very next one —
    # two passes answering the same "done or merged-partial?" question
    # from two different readings of the facts. Resting on `facts.closed`
    # alone means both passes always agree, at the cost of settling on the
    # board's own refresh cadence rather than this exact tick — still
    # within the one-tick bar once the board itself shows the close. A
    # `merged-partial` row whose issue is still open (an operator declined
    # the follow-through plan, or it simply has not run yet) is left
    # untouched here, same as every other branch below leaves a
    # not-yet-resolved row alone — whatever reason is already on it (the
    # decline, or the original merge note) keeps showing instead of being
    # overwritten.
    for entry in ordered:
        if entry.state == STATE_MERGED_PARTIAL:
            facts = board.facts(entry.key)
            if not facts.closed:
                continue
            # `_merge_landed_state` already encodes "closed wins outright,
            # regardless of `merge_resolution`" (`IssueFacts.merged_partial`'s
            # own docstring) — the cached board itself shows this, so asking
            # it is both correct and the one answer every other call site
            # shares, and the same reading the `#3863` pass below re-derives
            # on every later tick, so the two can never disagree.
            state, _witness = _merge_landed_state(facts)
            reason = f"done — issue closed while {entry.state} (#4218)"
            reconciles.append(
                Reconcile(
                    entry.key,
                    "done",
                    reason,
                    occupies=False,
                    updates={
                        "state": state,
                        "last_reason": reason,
                        "session_name": None,
                    },
                )
            )
            states[entry.key] = state
            continue
        if entry.state not in (STATE_PARKED, STATE_BLOCKED, STATE_FAILED):
            continue
        facts = board.facts(entry.key)
        live_landed = (live_prereq_terminal or {}).get(entry.key, False)
        if facts.landed or live_landed:
            # #3502: the live-probe branch below only confirms the branch
            # MERGED — it cannot see the resolution marker a cache miss
            # would also be missing — so `state`/witness still come from
            # `facts.merge_resolution` either way (empty default when
            # `facts` itself has nothing cached yet).
            state, _witness = _merge_landed_state(facts)
            if facts.landed:
                witness = "merged" if facts.merged else "closed"
                reason = f"done — issue already {witness} while {entry.state} (#2055)"
            else:
                # #3368: the cached board does not (yet) show this landed,
                # but a live re-check taken THIS tick confirms the issue is
                # closed or its PR merged — `github_ops.work_is_terminal`
                # (see `_fetch_live_prereq_terminal`) does not distinguish
                # which, so neither does this text; the honest claim is "the
                # live probe confirmed terminal", not a specific witness the
                # probe never actually observed.
                reason = (
                    f"done — a live re-check this tick confirms the issue is "
                    f"already closed or its PR merged while {entry.state} "
                    "(#3368), independent of the cached board"
                )
            reconciles.append(
                Reconcile(
                    entry.key,
                    "done",
                    reason,
                    occupies=False,
                    updates={
                        "state": state,
                        "last_reason": reason,
                        "session_name": None,
                    },
                )
            )
            states[entry.key] = state
            continue
        if entry.state == STATE_FAILED:
            # `failed` is terminal for dispatch: the landed check above is
            # the only re-check it gets (#2055). #2230's sweep is scoped to
            # `blocked` only — `failed` is not a state anything in this
            # module writes any more; nothing here is entitled to invent a
            # gate re-check for it without a reason to believe it needs one.
            continue
        if entry.state == STATE_BLOCKED:
            # #2362: re-derive an unsatisfiable `after=` verdict against the
            # CURRENT board FIRST — before #2230's merge-gate re-check, which
            # has nothing to say about an entry that was blocked before ever
            # reaching the merge queue (`_blocked_gate_reading` returns
            # `None`, "no evidence", for exactly that entry, so
            # `_reconcile_blocked` alone would leave it blocked forever even
            # after its named pre-req lands). Scoped tightly enough that it
            # only ever fires for `_resolve_prereqs`'s two unsatisfiable
            # shapes ("it will never satisfy", and #2602's "not queued, not
            # merged and not open") — see :func:`_reconcile_blocked_after`.
            blocked_reconcile = _reconcile_blocked_after(
                entry,
                board,
                states,
                cycle_keys,
                live_prereq_terminal,
                effective_last_reason,
                prereq_truth,
                effective_interventions,
                tranche_members,
                ride_along_members,
            )
            if blocked_reconcile is None:
                # #3695: re-check a Test-stage routing dead end (no
                # capability-matched machine was routable/healthy at
                # dispatch time — fleet state, not a permanent cause)
                # BEFORE `_reconcile_blocked` below, which bails out
                # immediately via `is_permanent_block_reason` for every
                # `(#2019)` dead end, including this one — it would never
                # see this row otherwise. See
                # :func:`_reconcile_blocked_test_routing` for the full
                # decision.
                blocked_reconcile = _reconcile_blocked_test_routing(
                    entry,
                    now,
                    live_test_routing_clear,
                    live_test_routing_reason,
                )
            if blocked_reconcile is None:
                # #4004: the Work-dispatch sibling of the #3695 recheck just
                # above — a credential-probe refusal reading is also fleet
                # state, not a permanent cause, and also carries no
                # `_PERMANENT_BLOCK_MARKERS` text, so `_reconcile_blocked`
                # below would never bail out on it anyway; this still runs
                # first so a confirmed-clear reading resumes the row the
                # SAME tick it clears rather than waiting for
                # `_reconcile_blocked`'s unrelated merge-gate path to also
                # return `None` first. See
                # :func:`_reconcile_blocked_credential_routing` for the full
                # decision.
                blocked_reconcile = _reconcile_blocked_credential_routing(
                    entry,
                    now,
                    live_credential_routing_clear,
                    live_credential_routing_reason,
                )
            if blocked_reconcile is None:
                # Auto-heal a `blocked` entry wedged in the #2944
                # guaranteed-false wait, BEFORE `_reconcile_blocked` below
                # gets a turn and re-stamps its "could not be read" sentence
                # yet again. See :func:`_reconcile_blocked_unreachable` for
                # the full decision, including the `facts` board check and
                # why a reset defers to any live gate verdict at all.
                blocked_reconcile = _reconcile_blocked_unreachable(
                    entry,
                    facts,
                    live_blocked_gate,
                    live_blocked_unreadable,
                )
            if blocked_reconcile is None:
                # #2230: re-examine a `blocked` entry against the CURRENT gate
                # reading before falling through to the `parked`-only
                # machinery below, which must never run for `blocked` —
                # resurrecting a gave-up entry via the CI-pending resume was
                # explicitly not the #2055 fix and is not this one either;
                # see :func:`_reconcile_blocked` for the full decision.
                blocked_reconcile = _reconcile_blocked(
                    entry,
                    facts,
                    live_blocked_gate,
                    merge_only_ready,
                    live_blocked_unreadable,
                    live_blocked_gate_reason,
                )
            # #3536: a latch that was gating many entries at once (#3386's
            # baseline-red gate, cleared by one merge) reads CONFIRMED CLEAR
            # for every one of them on the SAME tick — without a cap, EITHER
            # `_reconcile_blocked`'s gate-clear check above OR
            # `_reconcile_blocked_after`'s prereq-chain resume (#2362/#2756:
            # one landed dep clearing the SAME unsatisfiable verdict for
            # every row chained `--after` it) hands back `resumed`/
            # `merge_only` for all of them here, and every one of those rows
            # then drives its OWN live `gh` re-checks (branch head, CI
            # status) on this same tick's very next poll. A dozen rows doing
            # that together is exactly the synchronized-poll pattern
            # `coord.github_throttle`'s module docstring identifies as what
            # trips GitHub's secondary rate limiter — the 2026-10-02 incident
            # this issue describes, and issue #3536 itself names BOTH the
            # #2230 and #2362 paths as in scope for the stagger (a review
            # round of this same fix caught that an earlier version capped
            # only `_reconcile_blocked`'s gate-clear path, leaving the
            # `after=` cascade above unstaggered even though a many-rows-
            # chained-on-one-prereq clear is the identical synchronized-poll
            # shape). `credential_routing_recovered` (#4004) is the SAME
            # shape again: one host's credential/health probe coming back
            # clears every row that was blocked on it, each driving its own
            # live `gh` re-checks on this tick's next poll — so it staggers
            # through the same cap, not a fourth unthrottled path. Stagger
            # it: only the first `max_resumes_per_tick_per_repo` CONFIRMED-
            # CLEAR resumes per repo actually release this tick, from ANY
            # of these paths; the rest stay `blocked` (no state write, so
            # they re-enter this exact branch next tick and get first
            # refusal then) with a reason explaining why, instead of all
            # firing at once.
            if (
                blocked_reconcile is not None
                and blocked_reconcile.outcome
                in (
                    "resumed", "merge_only", "test_routing_recovered",
                    "credential_routing_recovered",
                )
                and max_resumes_per_tick_per_repo is not None
                and max_resumes_per_tick_per_repo > 0
            ):
                used = resume_quota_used.get(entry.repo, 0)
                if used >= max_resumes_per_tick_per_repo:
                    reason = (
                        f"{entry.key}'s block cleared (merge gate reads "
                        "clear, or a chained `after=` prereq landed), but "
                        f"this tick already released "
                        f"{max_resumes_per_tick_per_repo}/"
                        f"{max_resumes_per_tick_per_repo} {entry.repo} "
                        "resume slot(s) — staggering the rest to avoid "
                        "a mass clear tripping GitHub's secondary "
                        "rate limit fleet-wide (#3536); resuming on a "
                        "later tick"
                    )
                    # #3874: when the resume this tick staggered came from
                    # `_reconcile_blocked_after`'s own `after=` resume (the
                    # ONLY path that can hand back `resumed` while
                    # `entry.last_reason` still carries
                    # `_is_unsatisfiable_prereq_reason`'s marker —
                    # `_reconcile_blocked` refuses to touch a row in that
                    # shape at all, see its own top-of-function guard),
                    # writing the stagger note over `last_reason` would
                    # destroy the ONLY signal a LATER tick's
                    # `_reconcile_blocked_after` uses to recognise this row
                    # and try the `after=` resume again. A never-dispatched
                    # row (no branch, no PR, no merge-queue row — see
                    # `is_pre_dispatch_block_reason`) has nothing else to
                    # fall back on once that marker is gone: it drops
                    # straight into `_reconcile_blocked`'s merge-gate probe,
                    # which can only ever report "could not be read" for it,
                    # forever. Leave `last_reason` untouched here so the
                    # marker survives into the next tick instead.
                    stagger_updates: dict[str, Any] = (
                        {}
                        if _is_unsatisfiable_prereq_reason(entry.last_reason)
                        else _refresh_only(reason, entry.last_reason)
                    )
                    blocked_reconcile = Reconcile(
                        entry.key,
                        "resume_staggered",
                        reason,
                        occupies=False,
                        updates=stagger_updates,
                    )
                else:
                    resume_quota_used[entry.repo] = used + 1
            if blocked_reconcile is not None:
                reconciles.append(blocked_reconcile)
                if blocked_reconcile.outcome == "merge_only":
                    # #2350: no state write — the shell decides the entry's
                    # real next state from the live merge attempt's outcome.
                    merge_only_candidates.append(entry)
                    continue
                new_state = blocked_reconcile.updates.get("state")
                if new_state:
                    states[entry.key] = str(new_state)
                # #2273: a `resumed` reconcile resets `attempts` to 0 (the
                # whole point of #2230's budget reset) — `effective_attempts`
                # must see that reset THIS tick, same reasoning as step 1's
                # own bookkeeping above, or a freshly-reset entry would be
                # backed off using the budget it no longer has.
                new_attempts = blocked_reconcile.updates.get("attempts")
                if new_attempts is not None:
                    effective_attempts[entry.key] = int(new_attempts)
            continue
        if entry.state == STATE_PARKED:
            # #4380: `parked`'s own `after=` self-heal — the sibling of
            # `blocked`'s immediately above, but a SEPARATE function
            # (:func:`_reconcile_parked_after`), not the same call: nothing
            # ever writes `STATE_PARKED` for an `after=` cause (only the
            # waiting walk's `verdict.unsatisfiable` branch does, and that
            # always writes `STATE_BLOCKED`), so `_reconcile_blocked_
            # after`'s own last_reason-text guard can never match a real
            # `parked` row — every actual park write overwrites
            # `last_reason` with its OWN park cause. This checks the live
            # board directly instead (see that function's own docstring for
            # the full guard against clobbering real in-flight merge-queue
            # progress). Before this, a `parked` row whose named pre-req(s)
            # had all since landed had no re-check at all — a human had to
            # notice and `coord drive-queue remove` + `add`.
            parked_after_reconcile = _reconcile_parked_after(
                entry,
                facts,
                now,
                board,
                states,
                cycle_keys,
                live_prereq_terminal,
                effective_last_reason,
                prereq_truth,
                effective_interventions,
                tranche_members,
                ride_along_members,
            )
            if parked_after_reconcile is not None:
                # #3536: share the SAME per-repo stagger budget `blocked`'s
                # identical resume draws from immediately above — a pre-req
                # landing clears the identical graph for every row chained
                # `--after` it on the same tick, `blocked` or `parked`
                # alike, so both must draw from one quota rather than risk
                # doubling the synchronized-poll burst #3536 exists to
                # bound.
                if (
                    max_resumes_per_tick_per_repo is not None
                    and max_resumes_per_tick_per_repo > 0
                ):
                    used = resume_quota_used.get(entry.repo, 0)
                    if used >= max_resumes_per_tick_per_repo:
                        reason = (
                            f"{entry.key}'s block cleared (a chained "
                            "`after=` prereq landed), but this tick already "
                            f"released {max_resumes_per_tick_per_repo}/"
                            f"{max_resumes_per_tick_per_repo} {entry.repo} "
                            "resume slot(s) — staggering the rest to avoid "
                            "a mass clear tripping GitHub's secondary "
                            "rate limit fleet-wide (#3536); resuming on a "
                            "later tick"
                        )
                        reconciles.append(
                            Reconcile(
                                entry.key,
                                "resume_staggered",
                                reason,
                                occupies=False,
                                # Unlike the `blocked` stagger branch above,
                                # `_reconcile_parked_after` never keys its
                                # OWN re-check on `last_reason` text (it
                                # reads the live board fresh every time), so
                                # there is no marker to preserve here —
                                # safe to refresh the displayed text like
                                # any other report-only tick.
                                updates=_refresh_only(
                                    reason, entry.last_reason
                                ),
                            )
                        )
                        continue
                    resume_quota_used[entry.repo] = used + 1
                reconciles.append(parked_after_reconcile)
                new_state = parked_after_reconcile.updates.get("state")
                if new_state:
                    states[entry.key] = str(new_state)
                new_attempts = parked_after_reconcile.updates.get("attempts")
                if new_attempts is not None:
                    effective_attempts[entry.key] = int(new_attempts)
                continue
        # entry.state == STATE_PARKED, once #4380's `after=` check just
        # above declines to resume it (no `after=` graph, a standing
        # refusal marker, live in-flight evidence, or a still-unsatisfied
        # graph), falls through to the #1891/#2182/#2158/#2063 machinery
        # below.
        # #2182: a FRESH, single-entry re-derivation of this exact entry's
        # gate, taken by the shell THIS tick (see the `live_ci_gate`
        # parameter doc above) — authoritative over both the cached board
        # reading below and the #2158 staleness ceiling, because there is no
        # staleness to a reading computed just now. Bypasses that whole
        # apparatus entirely rather than layering on top of it: a `True`
        # here means the SAME check `coord merge --plan` would run still
        # finds this entry blocked (stay parked, no ceiling needed — held
        # for as long as the live check keeps saying so, exactly like a
        # live `merge_plan` reason always was); a `False` means the plan
        # reads READY right now (resume immediately). A MISSING key — the
        # entry isn't CI-parked, or the shell's live check itself could not
        # be made — falls through unchanged to the pre-#2182 path.
        live_override = (live_ci_gate or {}).get(entry.key)
        if live_override is not None:
            if live_override:
                live_reason = (live_ci_gate_reason or {}).get(entry.key)
                # #2556: `live_override=True` only means the FRESH read
                # taken THIS tick isn't PLAN_READY — but "not ready" folds
                # together two very different facts. One is "checks are
                # genuinely still in flight" (`is_ci_pending_reason`), or one
                # of the other self-refreshing, no-verdict-yet classes
                # (`is_ci_infra_reason`'s verdictless failure mid its own
                # bounded auto-rerun, `is_ci_flaky_reason`'s one-shot re-run
                # to rule out a flake, `is_ci_unreadable_reason`'s bare
                # GitHub-unreachable read, handled specially just below) —
                # for all of these, "still shut ⇒ stay parked" (#1891/#2182)
                # is exactly right, because there is no fresh verdict to act
                # on yet. The other is "checks already reported a TERMINAL
                # verdict against the code" — a plain "CI failed: ..."
                # reading carrying none of those prefixes. This entry's own
                # park message promises "the queue resumes it automatically
                # once they do [report]" — a completed, failing run
                # satisfies that in every ordinary reading, so staying
                # parked on it forever (as every prior tick did — the #2158
                # staleness ceiling never even runs, because it only applies
                # when `live_override` is absent) is the bug: a red CI on a
                # parked row was indistinguishable from a slow CI on one,
                # unboundedly. Resume here exactly like the "reads READY"
                # branch below (no attempt spent — a fresh GitHub read is
                # not a failed launch attempt) so this falls straight into
                # the SAME `waiting` walk, on the SAME tick; whatever
                # relaunches `coord drive` finds the terminal CI reading and
                # routes it through `_decide_merge`'s existing checks_failed
                # handling (dispatch a fix, or block with a real reason) —
                # exactly the path any other red-CI entry already takes.
                if live_reason and is_ci_terminal_reason(live_reason):
                    reason = (
                        f"live re-check of {entry.key}'s gate this tick "
                        f"reads a terminal, non-pending result ({live_reason}) "
                        "— resuming from parked without spending an attempt "
                        "so the normal checks_failed handling can take over "
                        "(#2556)"
                    )
                    reconciles.append(
                        Reconcile(
                            entry.key,
                            "resumed",
                            reason,
                            occupies=False,
                            updates={
                                "state": STATE_WAITING,
                                "attempts": 0,
                                "last_reason": reason,
                            },
                        )
                    )
                    states[entry.key] = STATE_WAITING
                    effective_attempts[entry.key] = 0
                    continue
                # #2347: CONFIRMED still blocked — but if the FRESH reading
                # taken THIS tick says the real cause is "GitHub could not
                # be reached" (not a real CI verdict) and that differs from
                # whatever reason is currently stored, rewrite `last_reason`
                # so `coord drive-queue list`/`status` says so — rather than
                # silently re-confirming whatever reason this entry
                # happened to park on originally, unboundedly, the way
                # #1891/#1892/#2252's "still shut ⇒ no reconcile, no write"
                # rule does for every other still-blocked reading. State
                # stays `parked`, no attempt spent — this changes only what
                # the operator is told, never the decision.
                if (
                    live_reason
                    and is_ci_unreadable_reason(live_reason)
                    and live_reason != entry.last_reason
                ):
                    reason = (
                        f"{live_reason} — still parked; the live re-check "
                        "this tick could not reach GitHub either (#2347)"
                    )
                    reconciles.append(
                        Reconcile(
                            entry.key,
                            "reparked",
                            reason,
                            occupies=False,
                            updates={"last_reason": reason},
                        )
                    )
                continue
            if (merge_only_ready or {}).get(entry.key):
                # #2350: Merge is the only gate left — the board already
                # shows Test passed and Review approved. Attempt the merge
                # directly this tick instead of paying for a relaunch; see
                # `Reconcile`'s `merge_only` outcome for why no state is
                # written here.
                reason = (
                    f"live re-check of {entry.key}'s gate this tick reads "
                    "READY (coord merge --plan agrees) and the board already "
                    "shows Test passed and Review approved — attempting "
                    "`coord merge --only` directly from this tick instead of "
                    "relaunching a fresh drive session (#2350)"
                )
                reconciles.append(
                    Reconcile(entry.key, "merge_only", reason, occupies=False)
                )
                merge_only_candidates.append(entry)
                continue
            reason = (
                f"live re-check of {entry.key}'s gate this tick reads READY "
                "(coord merge --plan agrees) — resuming from parked without "
                "spending an attempt (#1891, #2182)"
            )
            reconciles.append(
                Reconcile(
                    entry.key,
                    "resumed",
                    reason,
                    occupies=False,
                    # #2273 (post-review): resets `attempts` to 0, mirroring
                    # #2230's blocked-resume — this is genuinely POSITIVE
                    # evidence the gate cleared, the same class `plan_tick`'s
                    # docstring says must fall through with NO backoff. A
                    # parked entry can carry `attempts` from an earlier
                    # death-retry cycle before it ever reached the merge
                    # queue; without this reset a fresh resume could still be
                    # paced against that stale attempt count.
                    updates={
                        "state": STATE_WAITING,
                        "attempts": 0,
                        "last_reason": reason,
                    },
                )
            )
            states[entry.key] = STATE_WAITING
            # #2273 (post-review): same-tick freshness — this entry falls
            # straight into step 4's `waiting` walk below; without this the
            # backoff check there would still see the STALE pre-tick
            # `attempts`, same reasoning as #2230's blocked-resume just
            # below.
            effective_attempts[entry.key] = 0
            continue
        # #2158: a park whose CI reading can still refresh itself is held for
        # as long as it keeps saying so. One that CANNOT — the reading came
        # only from the raw `merge_queue` row's frozen `error`, which is
        # written by a live `coord merge` attempt and by nothing else, and a
        # parked entry runs none — expires, because otherwise the predicate
        # that releases the park is refreshed only by the action the park
        # withholds. See `PARK_STALE_SECONDS`.
        park_expired = _park_reading_expired(entry, facts, now)
        if facts.merge_ci_pending and park_expired is None:
            continue
        # #2063: a Gate-A park is gated on a HUMAN, not on the board, so the
        # `merge_ci_pending` predicate above says nothing about it. Without
        # this branch such an entry would resume on the very next tick and
        # relaunch straight back into the identical refusal, forever — the
        # hot loop that "park, don't block" is supposed to avoid. The
        # shell resolves `gate_a_pending` by re-reading the recorded verdict
        # for the (repo, milestone) embedded in the park reason's marker (a
        # local board read, no `gh` call per entry); an entry it can't
        # resolve stays parked, which fails closed exactly like the guard.
        if is_gate_a_refusal_reason(entry.last_reason):
            if (gate_a_pending or {}).get(entry.key, True):
                continue
            reason = (
                f"Gate A sign-off recorded for {entry.key} — resuming from "
                "parked without spending an attempt (#2063)"
            )
            reconciles.append(
                Reconcile(
                    entry.key,
                    "resumed",
                    reason,
                    occupies=False,
                    # #2273 (post-review): see the #2182 branch's comment
                    # above — same positive-evidence resume, same reset.
                    updates={
                        "state": STATE_WAITING,
                        "attempts": 0,
                        "last_reason": reason,
                    },
                )
            )
            states[entry.key] = STATE_WAITING
            effective_attempts[entry.key] = 0  # #2273: see #2182 branch above
            continue
        # #3971: the SAME "external verdict, re-check every tick" shape as
        # the Gate-A branch just above, for `enforce_preflight_guard`'s
        # size-triage-pending park. The shell resolves `size_triage_pending`
        # by re-reading the matching `review_target` assignment's own
        # `status` column — a local board read, no `gh` call per entry; an
        # entry it can't resolve stays parked, same fail-closed posture as
        # Gate-A's. Resuming does NOT itself decide proceed/split — it only
        # lets the next real `enforce_preflight_guard` call run again, which
        # is what actually consumes the verdict (falls through for PROCEED/
        # unparseable, raises a fresh — unmarked, permanent — refusal that
        # supersedes the original for SPLIT).
        if is_size_triage_pending_reason(entry.last_reason):
            if (size_triage_pending or {}).get(entry.key, True):
                continue
            reason = (
                f"the size-triage review for {entry.key} has posted its "
                "verdict — resuming from parked without spending an "
                "attempt (#3971)"
            )
            reconciles.append(
                Reconcile(
                    entry.key,
                    "resumed",
                    reason,
                    occupies=False,
                    updates={
                        "state": STATE_WAITING,
                        "attempts": 0,
                        "last_reason": reason,
                    },
                )
            )
            states[entry.key] = STATE_WAITING
            effective_attempts[entry.key] = 0
            continue
        # #2234: a policy-refusal park has NO external verdict to poll for —
        # the rule it names is standing, not pending — so unlike the Gate-A
        # branch just above, this one never resumes itself. Without this
        # check the entry would fall straight through to the CI-park
        # "resume" default below (`facts.merge_ci_pending` reads False for
        # it, exactly like a genuinely-cleared CI gate), flipping it back to
        # `waiting` on the very next tick and relaunching `coord drive`
        # straight into the identical refusal — the infinite park/relaunch
        # bounce this check exists to prevent. Stays parked until a human
        # clears it (`coord drive-queue remove`, same as `blocked`).
        if is_policy_refusal_reason(entry.last_reason):
            continue
        # #3164: a premise-refusal park has the SAME "no external verdict to
        # poll for" shape as the policy-refusal check just above — the
        # prerequisite the worker found missing does not start existing on a
        # timer, so this never resumes itself either. Stays parked until a
        # human re-scopes/closes the issue and clears it by hand (`coord
        # drive-queue remove`).
        if is_premise_refusal_reason(entry.last_reason):
            continue
        # #3931: a needs-decomposition park has the SAME "no external
        # verdict to poll for" shape as the two checks just above — the
        # issue needs decomposing, and nothing on the board signals when
        # that has happened, so this never resumes itself either. Stays
        # parked until a human decomposes the issue and clears it by hand
        # (`coord drive-queue remove`).
        if is_needs_decomposition_reason(entry.last_reason):
            continue
        # #3977: an upstream-gap park (`coord.upstream_gaps._park_queue_row`)
        # has the SAME "no external verdict to poll for" shape as the three
        # checks just above — a release landing or a coordinator confirming
        # a dedup/unverified gap leaves no trace this tick can read, so this
        # never resumes itself either. Without this check the row would read
        # exactly like a cleared CI gate (`facts.merge_ci_pending` is False —
        # this row was never in the merge queue) and fall straight into the
        # #1891 default below, flipping back to `waiting`, resetting
        # `attempts`, and relaunching a worker straight into re-emitting the
        # identical marker — the park/relaunch bounce #2234's comment above
        # exists to prevent, replayed here for a park written outside this
        # module. Stays parked until a human clears it by hand (`coord
        # drive-queue remove`).
        if is_upstream_gap_park_reason(entry.last_reason):
            continue
        # #4284/#4288: a needs-native-evidence park (`coord.drive.
        # _decide_review`'s native-evidence routing branch) has the SAME
        # "no external verdict to poll for" shape as the four checks just
        # above — no capability-matched machine existing right now does not
        # start existing on a timer, so this never resumes itself either.
        # Without this check the row would read exactly like a cleared CI
        # gate and fall straight into the #1891 default below, flipping
        # back to `waiting` and relaunching a worker straight into a fix
        # round that sandbox can never satisfy — re-reproducing the
        # IDENTICAL mechanical "native evidence missing" verdict on the
        # very next poll. Stays parked until a human adds/un-pauses a
        # capable machine (or dispatches the capture by hand) and clears it
        # by hand (`coord drive-queue remove`).
        if is_native_evidence_park_reason(entry.last_reason):
            continue
        # #2977: a throttle-skip park (`github_ops.is_throttle_skip_reason`)
        # carries its OWN known wall-clock expiry (`until=<epoch>`, embedded
        # by `github_ops.format_throttle_skip_reason` at park time) — unlike
        # the CI-park default below, which needs a live re-check because it
        # has no way to know in advance when checks will report, this park
        # can resume on a plain clock comparison, no I/O at all. `now is
        # None` (a pure-logic caller with no clock) degrades to "never
        # resume this tick", same posture #1794's grace window uses for the
        # same input. An unparseable `until` (should not happen for text
        # this module itself wrote) or a wait that has run well past
        # `PARK_STALE_SECONDS` — far longer than any real backoff
        # (`coord.github_throttle.MAX_BACKOFF_S` is 900s) — resumes anyway
        # rather than parking indefinitely on a reading nothing can refresh,
        # the same finite-wait guarantee #2158 already gives the CI park.
        if is_throttle_skip_reason(entry.last_reason):
            if now is None:
                continue
            until = parse_throttle_skip_until(entry.last_reason)
            age = now - entry.reason_at if entry.reason_at is not None else None
            cleared = until is not None and now >= until
            stale = until is None or (age is not None and age > PARK_STALE_SECONDS)
            if not cleared and not stale:
                continue
            reason = (
                (
                    f"the GitHub rate-limit backoff that parked {entry.key} "
                    "has cleared — resuming without spending an attempt "
                    "(#2977)"
                )
                if cleared
                else (
                    f"{entry.last_reason} — this throttle-skip park has run "
                    f"{PARK_STALE_SECONDS / 60:.0f}m+ with no refreshable "
                    "expiry left to trust — resuming rather than parking "
                    "indefinitely (#2977)"
                )
            )
            reconciles.append(
                Reconcile(
                    entry.key,
                    "resumed",
                    reason,
                    occupies=False,
                    updates={
                        "state": STATE_WAITING,
                        "attempts": 0,
                        "last_reason": reason,
                    },
                )
            )
            states[entry.key] = STATE_WAITING
            effective_attempts[entry.key] = 0
            continue
        # #4353: the test-reservation park (`coord.dispatch.
        # is_test_reservation_refusal_reason`) has NO wall-clock expiry to
        # read the way the throttle-skip park just above does — the
        # reservation lifts whenever the Test leg it protects happens to
        # finish, which nothing here can predict in advance. Unlike the
        # CI-pending default below (which needs a live gate re-check because
        # it cannot know when checks will report either), relaunching
        # `coord drive` IS itself the re-check here: `route_work_by_test_
        # reservation` re-reads the board fresh on every dispatch attempt,
        # so simply waiting out a fixed backoff and resuming is sufficient —
        # a still-reserved host just re-parks here again next tick, still
        # without spending an attempt. `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS`
        # is reused rather than a new constant: it already encodes "give a
        # transient, code-independent dispatch condition real time to clear
        # before trying again" for the generic dispatch-failure path, and
        # the reservation (minutes, bounded by one Test leg's run time) is
        # comfortably inside the window that constant already waits out.
        # `now is None` degrades to "never resume this tick", same posture
        # the throttle-skip check just above uses for the same input.
        if is_test_reservation_refusal_reason(entry.last_reason):
            if now is None:
                continue
            age = now - entry.reason_at if entry.reason_at is not None else None
            if age is None or age < DISPATCH_FAILURE_MIN_BACKOFF_SECONDS:
                continue
            reason = (
                f"the sole-capability Test-host reservation that parked "
                f"{entry.key} has had {DISPATCH_FAILURE_MIN_BACKOFF_SECONDS / 60:.0f}m+ "
                "to clear on its own — resuming without spending an attempt "
                "(#4353)"
            )
            reconciles.append(
                Reconcile(
                    entry.key,
                    "resumed",
                    reason,
                    occupies=False,
                    updates={
                        "state": STATE_WAITING,
                        "attempts": 0,
                        "last_reason": reason,
                    },
                )
            )
            states[entry.key] = STATE_WAITING
            effective_attempts[entry.key] = 0
            continue
        # Rides the SAME "relaunching IS the re-check, no live probe
        # needed" shape as the Test-reservation park just above, for
        # `AgentServer.assign`'s low-disk refusal: the free-space floor is
        # re-evaluated fresh on every `/assign` attempt (`AgentServer.
        # _low_disk_reason`), so waiting out a fixed backoff and resuming
        # is sufficient — a machine still below the floor just re-parks
        # here again next tick, still without spending an attempt. Reuses
        # `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS` rather than a new
        # tunable: a generic "give a transient, code-independent dispatch
        # condition real time to clear" window.
        if cargo_cache.is_low_disk_hold_reason(entry.last_reason):
            if now is None:
                continue
            age = now - entry.reason_at if entry.reason_at is not None else None
            if age is None or age < DISPATCH_FAILURE_MIN_BACKOFF_SECONDS:
                continue
            reason = (
                f"the low-disk hold that parked {entry.key} has had "
                f"{DISPATCH_FAILURE_MIN_BACKOFF_SECONDS / 60:.0f}m+ to clear "
                "on its own — resuming without spending an attempt (#4484)"
            )
            reconciles.append(
                Reconcile(
                    entry.key,
                    "resumed",
                    reason,
                    occupies=False,
                    updates={
                        "state": STATE_WAITING,
                        "attempts": 0,
                        "last_reason": reason,
                    },
                )
            )
            states[entry.key] = STATE_WAITING
            effective_attempts[entry.key] = 0
            continue
        if park_expired is not None:
            # Deliberately does NOT claim CI has reported — nothing here knows
            # that. It says only that the reading this park rests on has no
            # writer left and has aged past the point of being worth
            # believing, which is a different (and honest) fact (#2158).
            reason = (
                f"park reason for {entry.key} has not been refreshable for "
                f"{park_expired / 60:.0f}m ({facts.merge_ci_pending_reason or 'CI'} "
                "— written by a merge attempt, and a parked entry runs none) "
                "— re-evaluating from waiting without spending an attempt "
                "(#2158)"
            )
        else:
            reason = (
                f"CI checks for {entry.key} have reported — resuming from "
                "parked without spending an attempt (#1891)"
            )
        reconciles.append(
            Reconcile(
                entry.key,
                "resumed",
                reason,
                occupies=False,
                # #2273 (post-review): see the #2182 branch's comment above —
                # both the #2158 stale-park-expiry and #1891 CI-cleared
                # resumes are the same positive-evidence class, same reset.
                updates={
                    "state": STATE_WAITING,
                    "attempts": 0,
                    "last_reason": reason,
                },
            )
        )
        states[entry.key] = STATE_WAITING
        effective_attempts[entry.key] = 0  # #2273: see #2182 branch above

    # #3863: self-heal a `done` row misclassified before the board caught
    # up with its merge-time `ISSUE_RESOLUTION:` — going forward,
    # `_merge_landed_state`'s `confirmed_merged` override above closes the
    # race that wrote it this way in the first place, but a row ALREADY
    # written `done` by that race (or by any other cause predating this
    # fix) gets no further re-check anywhere else in this module: `done`
    # is terminal, and nothing above touches a row outside {`parked`,
    # `blocked`, `failed`}. One extra `board.facts()` read per `done` row,
    # every tick — cheap, and the only path that ever corrects a row
    # already written wrong.
    #
    # Deliberately routed through `_merge_landed_state` rather than
    # re-deciding `merged-partial` vs `done` inline (review on #3863):
    # that function's own docstring says it exists so this exact question
    # has one answer across every call site, and counts five; this would
    # otherwise be a silent sixth. Comparing its returned `state` against
    # `entry.state` also means this pass only ever WRITES on an actual
    # change — a `done` row `_merge_landed_state` would also call `done`
    # (not partial) is left untouched, same as before.
    for entry in ordered:
        if entry.state != STATE_DONE:
            continue
        facts = board.facts(entry.key)
        state, witness = _merge_landed_state(facts)
        if state == entry.state:
            continue
        # Same `done ({witness})` shape the live #1891/#2850 paths already
        # write (see e.g. the `facts.landed` branch above) — a
        # `coord drive-queue list` read sees one shape for this terminal
        # state regardless of whether it was caught live or corrected
        # retroactively here, with only the trailing clause distinguishing
        # the two.
        reason = f"done ({witness}) — corrected from a stale `done` row (#3863)"
        reconciles.append(
            Reconcile(
                entry.key,
                "done",
                reason,
                occupies=False,
                updates={
                    "state": state,
                    "last_reason": reason,
                },
            )
        )
        states[entry.key] = state

    # #1757 step 2: deploy gates.  Resolved from the POST-reconcile states, so
    # a `--hold-after` entry that reconciled to `blocked` cannot also fire a
    # gate, and `released` falls through to the walk below in this same tick.
    holds = _resolve_holds(ordered, states, probes or {})

    # NOTE: "reconciles" is deliberately NOT in plan_base.  The waiting-entry
    # walk below (#1873) can append to `reconciles` too — a `waiting` entry
    # whose own issue already landed reconciles to `done` there — so every
    # return site passes `reconciles=tuple(reconciles)` explicitly, taken at
    # the point of that return rather than frozen here before the walk runs.
    plan_base = {
        "holds": tuple(holds),
        "occupied": occupied,
        "capacity": capacity,
        # A copy, not the live dict: the walk below mutates its own projection
        # of these counts (it charges the launch to its repo) and the plan must
        # report the reading that `occupied` was taken from.
        "repo_occupied": dict(repo_occupied),
        "repo_capacity": repo_capacity,
        "repo_capacities": dict(repo_capacities),
        # #2350: fixed by the time reconciliation (steps 1/1b) finishes —
        # nothing below this point (holds, capacity, the launch walk) ever
        # adds to it — so, unlike `reconciles`, every return site can share
        # this one tuple via `**plan_base` instead of re-taking it fresh.
        "merge_only": tuple(merge_only_candidates),
    }

    # #2186: every currently-closed gate, keyed by the entry it was declared
    # on — regardless of scope. `_resolve_prereqs` below consults this to
    # hold a dependent even though its `after=` pre-req has already reconciled
    # to `done` (merged is not live); an ENTRY-scoped gate stops there and
    # nowhere else. A FLEET-scoped one is handled separately, immediately
    # below, exactly as every gate was before #2186.
    held_gates: dict[str, Hold] = {h.key: h for h in holds if h.blocking}

    gate = next((h for h in holds if h.stops_fleet), None)
    if gate is not None:
        # Launch NOTHING — the pre-#2186 behaviour, still available but only
        # for a gate explicitly declared `--scope=fleet`. Not "launch if
        # there is spare capacity", not "launch anything whose pre-reqs don't
        # mention the held entry" — a fleet-scoped gate is a deliberate
        # whole-queue stop, invisible to the dependency graph by design.
        return TickPlan(
            **plan_base,
            reconciles=tuple(reconciles),
            blocked=tuple(blocked),
            deferrals=(),
            alert=_hold_alert(gate),
            launch=None,
        )

    # #2101 step 2b: is THIS host cordoned?  Checked after reconciliation (so
    # a cordoned host still drains its view of reality — see the docstring)
    # and after the deploy gate (which is the older, narrower stop and keeps
    # its own alert), but BEFORE capacity: a cordoned host launches nothing
    # however many slots are free, which is the entire mechanism.
    cordon_map = _normalized_cordons(cordons)
    local_cordon = cordon_map.get(_norm_host(local_host)) if local_host else None
    if local_cordon:
        return TickPlan(
            **plan_base,
            reconciles=tuple(reconciles),
            blocked=tuple(blocked),
            deferrals=(),
            alert=_cordon_alert(local_host or "this host", local_cordon),
            launch=None,
            cordon_reason=local_cordon,
        )

    # #2314 step 2c: is THIS host's own `coord` a drifted editable checkout?
    # Checked right after the cordon (same reasoning: reconciliation must
    # still run — see the docstring) and, like the cordon, before capacity —
    # a drifted checkout launches nothing however many slots are free. This
    # is the escalation of `coord.cli._warn_if_editable_checkout_moved` from
    # advisory-only to an actual refusal.
    if editable_drift is not None:
        drift_repo_root, drift_shown = editable_drift
        drift_text = f"drifted onto {drift_shown} ({drift_repo_root})"
        return TickPlan(
            **plan_base,
            reconciles=tuple(reconciles),
            blocked=tuple(blocked),
            deferrals=(),
            alert=_editable_drift_alert(drift_repo_root, drift_shown),
            launch=None,
            drift_reason=drift_text,
        )

    # #2587 step 2d: is a fleet roll queued for the next inter-drive gap?
    # Checked right after the drift check (same reasoning again: reconciliation
    # above already ran and must stay unaffected) and, like the cordon and
    # drift checks, before capacity — a pending roll launches nothing however
    # many slots are free. No alert here BELOW #4564's own threshold (unlike
    # the cordon/drift branches): #2587 is explicit that a held-for-a-roll
    # queue must never read as broken while the hold is still routine, and
    # `coord.commands.drive_queue`'s `status` rendering of the marker itself
    # is the (non-alarming) visibility that state gets instead. PAST the
    # threshold (`describe_roll_pending_hold` returns non-``None``), this
    # stops being routine and raises the identical alert a HELD/cordoned
    # tick would — see that function's own docstring for why "the queue
    # held for 3653s with nobody told" is the incident this closes.
    if roll_pending_reason:
        roll_pending_holders = tuple(roll_pending_holder_keys)
        hold_age = (
            max(0.0, now - roll_pending_set_at)
            if now is not None and roll_pending_set_at is not None
            else None
        )
        hold_line = (
            describe_roll_pending_hold(
                roll_pending_reason,
                age_seconds=hold_age,
                holders=roll_pending_holders,
            )
            if hold_age is not None
            else None
        )
        return TickPlan(
            **plan_base,
            reconciles=tuple(reconciles),
            blocked=tuple(blocked),
            deferrals=(),
            alert=(
                QueueAlert(
                    reason=hold_line,
                    # #4564: a REAL remedy, never `QUEUE_ALERT_NO_REMEDY_COMMAND`
                    # — that sentinel is what `is_benign_queue_alert_command`
                    # uses to mask an alert out of `status`/the notifier as
                    # "nothing actually broken", and this alert, once raised,
                    # means exactly the opposite: the fleet has been waiting on
                    # a roll long enough that continuing to wait is itself the
                    # wrong call. `cancel-roll` is the one command that actually
                    # frees the queue immediately; the holder(s) themselves are
                    # the doctor's job (`coord.board_doctor.
                    # roll_pending_hold_extenders`), not a single CLI fix.
                    command="coord drive-queue cancel-roll",
                )
                if hold_line
                else None
            ),
            launch=None,
            roll_pending_reason=roll_pending_reason,
            roll_pending_holders=roll_pending_holders,
        )

    if capacity - occupied <= 0:
        # #3461: at capacity is the NORMAL steady state of a deep queue, so
        # this early return can fire for many ticks in a row. Before this, it
        # produced no deferral at all, which meant a `waiting` entry's
        # `last_reason` — e.g. "waiting on X (queued, blocked, ...)" — never
        # got a chance to notice X had since flipped back to `waiting`, or
        # landed. `_resolve_prereqs` is cheap (no I/O, just the cached board
        # + this tick's `states`), so it still runs for every `waiting` entry
        # here; only the TEXT is refreshed (`_refresh_only` below is a no-op
        # unless it actually changed) and only via `counted=False` — no
        # attempt is spent, `deferrals` does not move, and the queue-level
        # alert (computed only in the launch walk below) is untouched, same
        # as every other early return in this function.
        for entry in ordered:
            if states.get(entry.key) != STATE_WAITING:
                continue
            verdict = _resolve_prereqs(
                entry,
                board,
                states,
                cycle_keys,
                held_gates,
                live_prereq_terminal,
                effective_last_reason,
                prereq_truth,
                effective_interventions,
                tranche_members,
                ride_along_members,
            )
            updates = _refresh_only(verdict.reason, entry.last_reason)
            if not updates:
                continue
            deferrals.append(
                Deferral(entry.key, verdict.reason, counted=False, updates=updates)
            )
        return TickPlan(
            **plan_base,
            reconciles=tuple(reconciles),
            blocked=tuple(blocked),
            deferrals=tuple(deferrals),
            alert=None,
            launch=None,
        )

    # `cycle_keys` is computed once, near the top of this function (see the
    # comment there) — #2362's `blocked`-entry re-check needs it before this
    # point, so it is no longer (re-)derived here.

    def _cooldown_reason(candidate: QueueEntry) -> str:
        """#1794's launch-side guard: '' unless this entry was just launched.

        A `waiting` row carrying a recent `launched_at` means SOMETHING put a
        drive up for this issue moments ago — a retry decided on stale
        evidence, a launch subprocess whose exit code lied, an operator's hand
        edit.  Whatever it was, starting a second `coord drive` now is the
        failure #1794 exists to prevent, so the entry defers and tries again
        on the next tick, by which point the reconcile branches above have
        real evidence to work with.
        """
        age = _startup_cooldown(candidate, now, grace_seconds)
        if age is None:
            return ""
        return (
            f"launched {age:.0f}s ago — inside the {grace_seconds:.0f}s startup "
            f"grace window, so a second `coord drive` is refused (#1794)"
        )

    def _backoff_reason(candidate: QueueEntry) -> str:
        """#2273's launch-side guard: '' unless *candidate* is still inside
        its post-death backoff window.

        Resolves the two "prefer this tick's fresh write" maps
        (`effective_attempts`/`retry_backoff_at_map`) against the entry's own
        persisted fields before delegating to :func:`_retry_backoff_reason` —
        see that function's docstring for why neither can be read straight
        off `candidate`, and why the fallback is `candidate.retry_backoff_at`
        rather than `candidate.reason_at`.

        #2411: the mechanical spacing text that comes back is never returned
        bare — :func:`_augment_backoff_reason` folds in the real death cause
        (resolved the same "prefer this tick's fresh write" way, off
        `effective_last_reason`) so both call sites below — the report-only
        dry-run pass and the persisted `last_reason` write — get the combined
        text for free, with no change needed at either site.

        #2424 follow-up: that same `effective_last_reason` resolution is also
        what `_retry_backoff_reason` needs to answer its own "was this
        actually a dispatch failure" question — see its `own_reason`
        parameter's docstring — so it is resolved once, here, and passed to
        both.
        """
        previous = effective_last_reason.get(candidate.key, candidate.last_reason)
        backoff = _retry_backoff_reason(
            candidate,
            board.facts(candidate.key),
            now,
            effective_attempts.get(candidate.key, candidate.attempts),
            retry_backoff_at_map.get(candidate.key, candidate.retry_backoff_at),
            own_reason=previous,
        )
        if not backoff:
            return ""
        return _augment_backoff_reason(previous, backoff)

    # #1972's projection of per-repo occupancy AS THE WALK SEES IT: the board
    # reading above, plus this tick's own launch once one is chosen.  Kept
    # separate from `repo_occupied` (reported in the plan) so the launch's own
    # slot is charged to the report-only pass — otherwise `--dry-run` would
    # cheerfully explain that the next same-repo entry is eligible, one line
    # under the launch that just took its repo's last slot.
    repo_slots: dict[str, int] = dict(repo_occupied)

    def _repo_limit_reason(candidate: QueueEntry) -> str:
        """#1972's per-repo ceiling: '' unless this entry's repo is full.

        A DEFER, never a block: nothing is wrong with the entry, its position
        does not move, no attempt is spent and nothing escalates.  It is the
        same "not yet" an unsatisfied `after` produces — the difference is only
        that what it is waiting on is its own repo's in-flight drive rather
        than a named pre-req.
        """
        limit = _capacity_for(candidate.repo)
        if not limit:
            return ""
        used = repo_slots.get(candidate.repo, 0)
        if used < limit:
            return ""
        return (
            f"repo {candidate.repo} at its limit ({used}/{limit}) — "
            "deferring so a different repo can launch"
        )

    def _cordon_reason(candidate: QueueEntry) -> str:
        """#2101: '' unless this entry is PINNED to a cordoned machine.

        A DEFER, never a block: nothing is wrong with the entry, its position
        does not move and no attempt is spent — its destination is simply
        draining for a release right now and will take work again in minutes.
        Only an explicit ``--machine`` pin is checked here; an unpinned entry
        auto-picks its host at dispatch time, where `coord.drive_state`'s
        machine picker already skips paused machines (a cordon IS a routing
        pause — see `coord.machine_pause`), so guessing which ONE destination
        it will land on here would be a second, weaker copy of that decision.

        That does not mean an unpinned entry goes unchecked, though (#3600):
        :func:`_no_eligible_host_reason` below answers the DIFFERENT question
        this function deliberately leaves alone — not "which one host will it
        land on", but "are ALL of them unavailable right now" — from a
        precomputed per-repo map rather than guessing a single destination.
        """
        if not candidate.machine:
            return ""
        reason = cordon_map.get(_norm_host(candidate.machine))
        if not reason:
            return ""
        return (
            f"{candidate.machine} is {reason} — deferring rather than "
            "dispatching into a host that is draining for a release (#2101)"
        )

    no_eligible_host_map: dict[str, str] = {
        repo: str(reason)
        for repo, reason in (no_eligible_host or {}).items()
        if reason
    }

    def _no_eligible_host_reason(candidate: QueueEntry) -> str:
        """#3600: '' unless this entry is UNPINNED and every machine that
        could auto-pick for its repo is paused or cordoned right now.

        A DEFER, never a block: nothing is wrong with the entry, its
        position does not move and no attempt is spent — same posture as
        `_cordon_reason` above, whose job this function deliberately does
        NOT duplicate: a PINNED entry is that function's to judge (an
        explicit `--machine` already names a single destination, so "is the
        WHOLE FLEET unavailable" is the wrong question to ask it); this one
        only fires for an entry that would otherwise auto-pick.

        Before #3600 an unpinned entry was launched unconditionally and left
        to discover at ACTUAL launch time (`coord.drive_state.
        pick_machine_choice`, inside `coord drive --tmux`) that its
        candidate list was empty — by then the entry had already spent an
        attempt on a drive loop that died within its startup grace window
        having written nothing past its "drive loop started" marker
        (quadraui#1102/#1103, both `blocked` at attempts=2 during a
        fleet-wide release cordon that a `--dry-run` run moments later, once
        the cordon lifted, resolved cleanly). `no_eligible_host_map` is
        built by the shell from the exact same full, cordon-inclusive
        `coord.machine_pause.paused_set()` that pick does — this is that
        same verdict, read early enough to defer instead of burn.
        """
        if candidate.machine:
            return ""
        return no_eligible_host_map.get(candidate.repo, "")

    launch: QueueEntry | None = None
    # #1873: keys that reconciled straight to `done` in the walk below —
    # landed under someone else's branch/PR, closed by hand as obsolete, or
    # picked up by `coord reconcile-merges` — WITHOUT this queue ever
    # launching them.  These must not count toward the queue-level alert
    # below: they were neither deferred nor blocked, so they have nothing to
    # show up in `details`, and counting them in "considered N" without a
    # matching detail line is exactly the "considered N, N-1 explained"
    # contradiction the "considered N" comment below warns about — see the
    # #1864 incident this branch exists to fix, where the ENTIRE queue was
    # this case and the tick has nothing to be stalled about.
    landed_keys: set[str] = set()
    waiting = [e for e in ordered if states.get(e.key) == STATE_WAITING]
    for entry in waiting:
        if launch is not None:
            # Report-only pass over the tail of the queue.  The launch above
            # already won this tick, so `counted` stays `False` and neither
            # `deferrals` nor the queue-level alert moves for anything found
            # here — that part is unchanged. #3461: the descriptive TEXT is
            # no longer left frozen just because this entry never got to
            # compete for a slot — `_refresh_only` (defined near the top of
            # this function) still folds a changed reading into `updates` so
            # `--dry-run` AND a real tick both keep `last_reason` current for
            # every entry the walk reaches, not only the one that launched.
            cooldown = _cooldown_reason(entry)
            if cooldown:
                deferrals.append(
                    Deferral(
                        entry.key,
                        cooldown,
                        counted=False,
                        updates=_refresh_only(cooldown, entry.last_reason),
                    )
                )
                continue
            backoff = _backoff_reason(entry)
            if backoff:
                deferrals.append(
                    Deferral(
                        entry.key,
                        backoff,
                        counted=False,
                        backing_off=True,
                        updates=_refresh_only(backoff, entry.last_reason),
                    )
                )
                continue
            verdict = _resolve_prereqs(
                entry,
                board,
                states,
                cycle_keys,
                held_gates,
                live_prereq_terminal,
                effective_last_reason,
                prereq_truth,
                effective_interventions,
                tranche_members,
                ride_along_members,
            )
            if not verdict.satisfied:
                deferrals.append(
                    Deferral(
                        entry.key,
                        verdict.reason,
                        counted=False,
                        updates=_refresh_only(verdict.reason, entry.last_reason),
                    )
                )
                continue
            cordoned = _cordon_reason(entry)
            if cordoned:
                deferrals.append(
                    Deferral(
                        entry.key,
                        cordoned,
                        counted=False,
                        cordoned=True,
                        updates=_refresh_only(cordoned, entry.last_reason),
                    )
                )
                continue
            no_host = _no_eligible_host_reason(entry)
            if no_host:
                deferrals.append(
                    Deferral(
                        entry.key,
                        no_host,
                        counted=False,
                        no_eligible_host=True,
                        updates=_refresh_only(no_host, entry.last_reason),
                    )
                )
                continue
            repo_limit = _repo_limit_reason(entry)
            if repo_limit:
                deferrals.append(
                    Deferral(
                        entry.key,
                        repo_limit,
                        counted=False,
                        repo_limited=True,
                        updates=_refresh_only(repo_limit, entry.last_reason),
                    )
                )
            continue
        cooldown = _cooldown_reason(entry)
        if cooldown:
            deferrals.append(
                Deferral(
                    entry.key,
                    cooldown,
                    updates={
                        "deferrals": entry.deferrals + 1,
                        "last_reason": cooldown,
                    },
                )
            )
            continue
        backoff = _backoff_reason(entry)
        if backoff:
            deferrals.append(
                Deferral(
                    entry.key,
                    backoff,
                    updates={
                        "deferrals": entry.deferrals + 1,
                        "last_reason": backoff,
                    },
                    backing_off=True,
                )
            )
            continue
        # #1873: checked BEFORE `_resolve_prereqs`, not after.  The entry's
        # own board state is unconditional — if this issue is already landed,
        # its `after=` graph is irrelevant, including when that graph is
        # itself unsatisfiable (unknown pre-req, cycle, a pre-req that is
        # `blocked`/`failed`).  Checking prereqs first would route a landed
        # entry with a broken pre-req into the BLOCKED branch below, which
        # escalates and demands a manual `remove && add` for an entry that
        # needs neither — it is already done.  `_reconcile_running` catches
        # this same fact for entries that WERE launched (:813); a `waiting`
        # entry never enters that function at all, so nothing had checked the
        # board against the entry's own issue until now.
        facts = board.facts(entry.key)
        if facts.landed:
            state, witness = _merge_landed_state(facts)
            reason = (
                f"done — issue already {witness}, never launched by this queue"
            )
            reconciles.append(
                Reconcile(
                    entry.key,
                    "done",
                    reason,
                    occupies=False,
                    # attempts is deliberately NOT incremented: nothing was
                    # ever launched for this entry, so charging it a retry
                    # would be charging it for work that landed elsewhere
                    # (same reasoning as the BLOCKED branch's "operator's
                    # typo" comment just below).
                    updates={
                        "state": state,
                        "last_reason": reason,
                    },
                )
            )
            states[entry.key] = state
            landed_keys.add(entry.key)
            continue
        verdict = _resolve_prereqs(
            entry,
            board,
            states,
            cycle_keys,
            held_gates,
            live_prereq_terminal,
            effective_last_reason,
            prereq_truth,
            effective_interventions,
            tranche_members,
            ride_along_members,
            # #4497: the ONLY one of this function's `_resolve_prereqs`
            # calls that feeds a real launch decision below (the other two
            # — the at-capacity early return and the report-only tail —
            # never grant a slot off `verdict.satisfied` alone) — see
            # `stack_candidates`'s own docstring just above this function's
            # signature for why that's the right (and only necessary)
            # place to wire the one-level-only stacking pre-check in.
            stack_candidates=stack_candidates,
        )
        if verdict.unsatisfiable:
            blocked.append(
                Blocked(
                    entry.key,
                    verdict.reason,
                    # attempts is deliberately NOT incremented: nothing was
                    # ever launched for this entry, so charging it a retry
                    # would be charging it for the operator's typo.
                    updates={
                        "state": STATE_BLOCKED,
                        "last_reason": verdict.reason,
                    },
                )
            )
            states[entry.key] = STATE_BLOCKED
            continue
        if not verdict.satisfied:
            deferrals.append(
                Deferral(
                    entry.key,
                    verdict.reason,
                    updates={
                        "deferrals": entry.deferrals + 1,
                        "last_reason": verdict.reason,
                    },
                )
            )
            continue
        # #2101, checked with the same "facts about the ENTRY come first"
        # rule #1972 states below: a landed entry still reconciles to `done`
        # and a broken pre-req still blocks and escalates, whatever its
        # pinned machine's cordon is doing this tick.  Only the LAUNCH is
        # withheld.
        cordoned = _cordon_reason(entry)
        if cordoned:
            deferrals.append(
                Deferral(
                    entry.key,
                    cordoned,
                    updates={
                        "deferrals": entry.deferrals + 1,
                        "last_reason": cordoned,
                    },
                    # Same posture as #1972's repo limit: this is the fleet
                    # working as designed (a host draining so it can be
                    # rolled), not a stalled queue, so it must not raise the
                    # queue-level alert every tick for the duration of a
                    # drain.  The cordon has its OWN alert when it is THIS
                    # host that is stopped — see `_cordon_alert`.
                    cordoned=True,
                )
            )
            continue
        # #3600, same position and same reasoning as the cordon check just
        # above: an unpinned entry whose repo has no eligible host right now
        # must defer, not launch into a `coord drive --tmux` that would
        # resolve zero candidates and burn an attempt for nothing it could
        # have controlled.
        no_host = _no_eligible_host_reason(entry)
        if no_host:
            deferrals.append(
                Deferral(
                    entry.key,
                    no_host,
                    updates={
                        "deferrals": entry.deferrals + 1,
                        "last_reason": no_host,
                    },
                    # Same posture as the cordon/repo-limit deferrals above:
                    # the fleet working as designed (a release draining every
                    # capable host), not a stalled queue — no queue-level
                    # alert for the duration.
                    no_eligible_host=True,
                )
            )
            continue
        # #1972, checked LAST: everything above is a fact about the ENTRY (is
        # it still starting, has it already landed, are its pre-reqs sound),
        # and those verdicts must not change because some unrelated drive in
        # the same repo happens to be up.  In particular an unsatisfiable
        # pre-req still blocks and escalates here rather than hiding behind a
        # repo-limit deferral that would silently postpone it forever.
        repo_limit = _repo_limit_reason(entry)
        if repo_limit:
            deferrals.append(
                Deferral(
                    entry.key,
                    repo_limit,
                    updates={
                        "deferrals": entry.deferrals + 1,
                        "last_reason": repo_limit,
                    },
                    repo_limited=True,
                )
            )
            continue
        launch = by_key[entry.key]
        # The launch takes its repo's slot for the rest of THIS walk, so the
        # report-only tail explains the remaining same-repo entries correctly.
        repo_slots[launch.repo] = repo_slots.get(launch.repo, 0) + 1

    alert: QueueAlert | None = None
    # `waiting`, minus anything the walk above reconciled straight to `done`
    # (#1873) — those were never deferred or blocked, so they have no line in
    # `details` and must not be counted as "considered" either.  What is left
    # is exactly the set of entries that are genuinely still waiting: deferred
    # or blocked, each with a matching `details` entry.
    still_waiting = [e for e in waiting if e.key not in landed_keys]
    # #1972: minus anything whose ONLY reason for standing still is that its
    # own repo is busy.  That is the queue doing its job — the same condition
    # the global at-capacity return above answers with `alert=None` — and a
    # 39-entry single-repo queue would otherwise escalate on every tick for the
    # duration of the batch.  A MIXED tick still alerts: if even one entry is
    # deferred on a pre-req or blocked outright, something really is stuck and
    # the alert names all of it, repo-limit lines included.
    # #2101 adds the release cordon to that same set: an entry pinned to a
    # host that is draining for a release is waiting on the fleet working, not
    # on something wedged. See `Deferral.benign`.
    benign_keys = {item.key for item in deferrals if item.benign}
    stalled = [e for e in still_waiting if e.key not in benign_keys]
    if launch is None and stalled:
        details = [f"{item.key}: {item.reason}" for item in deferrals]
        details += [f"{item.key}: BLOCKED — {item.reason}" for item in blocked]
        # A tick where every stalled entry is a benign deferral has no
        # one-key remedy — nothing is wedged, the fleet is just busy, and the
        # next tick that finds capacity self-heals it — so `command` stays at
        # `QueueAlert`'s `QUEUE_ALERT_NO_REMEDY_COMMAND` default, which is
        # also the signal the notifier reads to treat the alert as routine.
        # The moment even one entry is genuinely `blocked`, though, there IS
        # a remedy (the same remove+add this module already surfaces for
        # #2944's guaranteed-false waits), so the alert must carry it
        # explicitly rather than let it fall through to the "nothing to do
        # here" sentinel — a gate's failure must still be able to page.
        command = QUEUE_ALERT_NO_REMEDY_COMMAND
        if blocked:
            command = (
                "coord drive-queue remove <repo> <issue> && "
                "coord drive-queue add <repo> <issue> — for each BLOCKED "
                "entry named above"
            )
        alert = QueueAlert(
            # "considered N" rather than "N waiting": some of those entries are
            # blocked by the time this line is written, and an alert that
            # contradicts `coord drive-queue status` two lines below it is an
            # alert operators learn to distrust.
            reason=(
                f"nothing eligible to launch: considered {len(still_waiting)} "
                f"waiting entr{'y' if len(still_waiting) == 1 else 'ies'}, "
                f"{capacity - occupied} free slot(s)"
            ),
            details=tuple(details),
            command=command,
        )

    return TickPlan(
        **plan_base,
        reconciles=tuple(reconciles),
        blocked=tuple(blocked),
        deferrals=tuple(deferrals),
        alert=alert,
        launch=launch,
        # #3413: the ONLY return that sets this. Everything above returned
        # before step 4's walk; reaching here means every `waiting` entry was
        # visited and its `reason_at` re-stamped, which is the claim the
        # shell's evaluation clock is allowed to make.
        walked_queue=True,
    )


# ── rendering (pure, so `--dry-run` is testable without a CLI) ───────────────


def _repo_limit_summary(plan: TickPlan) -> str:
    """How `render_plan`'s "no launch, everything is repo-limited" lines name
    the ceiling that held (#1972, per-repo overrides since #3423).

    With no overrides this is the original ``"N/repo"``.  With them, a bare
    number would be a lie for at least one of the deferred entries, so the
    differing repos are named individually after it.
    """
    if not plan.repo_capacities:
        return f"{plan.repo_capacity}/repo"
    overrides = ", ".join(
        f"{repo} {value}" for repo, value in sorted(plan.repo_capacities.items())
    )
    return f"{plan.repo_capacity}/repo; overridden: {overrides}"


def render_plan(plan: TickPlan, *, dry_run: bool = False) -> list[str]:
    """The human-readable form of a :class:`TickPlan`, one line per element."""
    prefix = "would " if dry_run else ""
    lines = [
        f"capacity: {plan.occupied}/{plan.capacity} occupied, "
        f"{plan.free_slots} free"
    ]
    if plan.repo_capacity or plan.repo_capacities:
        # #1972: "1/3 occupied" alone cannot answer "so why didn't item 2 go?"
        # — the answer is per-repo, so print the breakdown rather than making
        # the operator read the code.  The provenance is spelled out because
        # this counter inherits rule 1 (board state, not live sessions): a
        # drive whose observer died still holds its repo's slot, and after
        # #1972 that wedges ONE repo instead of the whole queue, which is
        # better but also much quieter.
        #
        # #3423: each repo is counted against ITS OWN ceiling, which is the
        # only way "vimcode 2/2" and "code-coordinator 1/1" can both be true
        # in one line.  The trailing "(limit N/repo)" names the FLEET
        # default and then the overrides, because an operator reading
        # "vimcode 1/2" needs to know whether the 2 came from the fleet knob
        # they just changed or from that repo's own entry.
        detail = ", ".join(
            f"{repo} {count}/{plan.repo_capacities.get(repo, plan.repo_capacity)}"
            for repo, count in sorted(plan.repo_occupied.items())
        )
        limit = f"{plan.repo_capacity}/repo"
        if plan.repo_capacities:
            overrides = ", ".join(
                f"{repo} {value}" for repo, value in sorted(plan.repo_capacities.items())
            )
            limit += f"; overridden: {overrides}"
        lines.append(
            f"  per-repo: {detail or 'no repo occupied'} (limit "
            f"{limit}, counted from board state — a drive "
            "whose observer died still holds its repo's slot)"
        )
    for item in plan.reconciles:
        lines.append(f"  reconcile {item.key}: {item.outcome} — {item.reason}")
    # #2350: printed right after the reconciles, same reasoning as the hold
    # line below — "merge_only" and "attempting the merge directly" are one
    # thought, not two lines an operator has to correlate by key.
    for item in plan.merge_only:
        lines.append(f"  {prefix}merge --only {item.key}")
    # #1757: the gate line goes directly under its reconcile, because "1753
    # done" immediately followed by "and therefore nothing launches" is the
    # sentence an operator reading a timer log needs to read as one thought.
    for item in plan.holds:
        probe = ""
        if item.resume_when:
            probe = f" [resume-when: {item.resume_when}"
            if item.probes:
                probe += f", {item.probes} failed attempt(s)"
            if item.probe_detail:
                probe += f" — {item.probe_detail}"
            probe += "]"
        # #2186: only the non-default scope is worth a word — an unlabeled
        # hold line is, as always, entry-scoped.
        scope_tag = " [scope=fleet]" if item.stops_fleet else ""
        lines.append(
            f"  hold {item.key}: {item.outcome} — {item.reason}{probe}{scope_tag}"
        )
    for item in plan.blocked:
        lines.append(f"  {prefix}block {item.key}: {item.reason}")
    # Counted deferrals come BEFORE the launch line and report-only ones after,
    # so the output reads in the order the walk actually happened: these lost
    # their turn while a slot was free; that one took it; the rest were never
    # reached.
    for item in plan.deferrals:
        if item.counted:
            lines.append(f"  defer {item.key}: {item.reason}")
    if plan.launch is not None:
        target = plan.launch
        pinned = f" on {target.machine}" if target.machine else ""
        lines.append(f"  {prefix}launch {target.key}{pinned}")
    elif plan.held is not None and plan.held.stops_fleet:
        # #2186: only a FLEET-scoped hold explains "no launch" on its own —
        # an entry-scoped one may have let something else launch, or may have
        # left its dependent explained by an ordinary `defer` line above (and
        # the "nothing eligible" alert below), so it falls through to the
        # generic branches instead of this one.
        lines.append(
            f"  no launch — HELD by the fleet-wide deploy gate on "
            f"{plan.held.key} (release with `coord drive-queue resume`)"
        )
    elif plan.cordon_reason:
        # #2101 trap E: naming the cordon here is the difference between a
        # journal that reads "the fleet is upgrading itself" and one that
        # reads "the queue mysteriously stopped".
        lines.append(
            f"  no launch — this host is {plan.cordon_reason}; in-flight "
            "drives are draining and the queue resumes once it is rolled"
        )
    elif plan.drift_reason:
        # #2314: same "name it or it reads as a mystery" reasoning as the
        # cordon branch above — this host's own `coord` is untrustworthy
        # right now, not the queue.
        lines.append(f"  no launch — this host's coord is {plan.drift_reason}")
    elif plan.roll_pending_reason:
        # #2587: same "name it or it reads as a mystery" reasoning again —
        # this is the fleet deliberately holding for its own upcoming roll,
        # not a stall. Fires the instant `occupied` (just above, unaffected
        # by this branch) reads 0 — see `coord.commands.drive_queue`'s tick
        # shell for the actual trigger.
        lines.append(
            f"  no launch — {plan.roll_pending_reason} "
            f"({plan.occupied} entries still occupying a slot)"
        )
    elif plan.capacity and plan.free_slots == 0:
        # Naming the reason matters more here than anywhere else in this
        # render: #1794 was diagnosed entirely from a journal, and "no launch"
        # on its own is indistinguishable from a stalled queue.
        lines.append(
            f"  no launch — at capacity ({plan.occupied}/{plan.capacity} occupied)"
        )
    elif plan.deferrals and all(item.benign for item in plan.deferrals):
        # Same reasoning as the at-capacity line above: with free GLOBAL slots
        # and no launch, a bare "no launch" reads as a stalled queue in a
        # journal.  This one is saturated per repo (or draining for a release
        # — #2101, or pacing a retry — #2273), not stalled, and unlike the
        # global case it raises no alert, so this line is the only place it
        # is ever said.
        cordoned = any(item.cordoned for item in plan.deferrals)
        repo_limited = any(item.repo_limited for item in plan.deferrals)
        backing_off = any(item.backing_off for item in plan.deferrals)
        no_eligible_host = any(item.no_eligible_host for item in plan.deferrals)
        active = [
            c for c in (cordoned, repo_limited, backing_off, no_eligible_host) if c
        ]
        if len(active) > 1:
            # Post-review fix: a MIXED benign set (e.g. one cordoned entry,
            # one backing off) used to have the cordon branch's message
            # stand in for the WHOLE line below, silently dropping the other
            # cause(s) even though the per-entry `defer` lines above still
            # named them individually — this summary line is the one place
            # an operator scanning a journal for "why no launch" would
            # otherwise miss it. Named separately from the single-cause
            # branches below so their common case keeps its exact wording.
            parts = []
            if cordoned:
                parts.append(
                    "pinned to a machine under a release cordon "
                    "(draining to be rolled)"
                )
            if no_eligible_host:
                parts.append(
                    "unpinned with every capable host paused or cordoned (#3600)"
                )
            if repo_limited:
                parts.append(f"repo-limited ({_repo_limit_summary(plan)})")
            if backing_off:
                parts.append("pacing a retry after a recent failure (#2273)")
            lines.append(
                "  no launch — every waiting entry is deferred for a benign "
                "reason (mixed causes): " + "; ".join(parts)
            )
        elif cordoned:
            lines.append(
                "  no launch — every waiting entry is pinned to a machine "
                "under a release cordon (draining to be rolled)"
            )
        elif no_eligible_host:
            lines.append(
                "  no launch — every waiting entry is unpinned and every "
                "host capable of its repo is paused or cordoned right now "
                "(#3600); it resumes once a host is uncordoned"
            )
        elif repo_limited:
            lines.append(
                f"  no launch — every waiting entry's repo is at its per-repo "
                f"limit ({_repo_limit_summary(plan)})"
            )
        else:
            lines.append(
                "  no launch — every waiting entry is pacing a retry after a "
                "recent failure (#2273); it resumes once the backoff elapses"
            )
    else:
        lines.append("  no launch")
    for item in plan.deferrals:
        if not item.counted:
            lines.append(
                f"  defer {item.key}: {item.reason} (not reached this tick)"
            )
    if plan.alert is not None:
        lines.append(f"  {prefix}alert: {plan.alert.reason}")
        lines.extend(f"    {detail}" for detail in plan.alert.details)
    return lines
