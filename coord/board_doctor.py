"""Board-doctor sweep: the scheduled harness, not the per-cause actions (#3758).

#3745's epic asks for a hourly sweep over the drive-queue and merge-queue
that, for every stuck/blocked/stalled row: (1) classifies its cause+tier via
the existing #2276 Phase 1 classifier (:mod:`coord.queue_diagnose`), (2)
hands auto-actionable causes to a C3 action dispatcher and alert-only causes
to a C4 escalation path, and (3) records every decision with provenance, in
the spirit of #1478's board comments. This module is the harness that does
exactly that loop — and *only* that loop. The permission model (#3745's C2:
which cause gets which tier) and the per-cause action dispatchers (C3) and
escalation surface (C4) live in :mod:`coord.board_doctor_policy`, a sibling
module; this harness does not invent their policy. :func:`default_tier_of`
delegates to that module's :func:`coord.board_doctor_policy.policy_tier_of`
so the two never drift apart, with `tier_of`/`auto_dispatchers`/
`alert_dispatcher` left as the seams the CLI wires in without touching
:func:`sweep`'s control flow.

:func:`sweep` is the pure, fully-testable core: given already-classified
rows and dispatcher callbacks, it decides tier, tracks convergence, dispatches
and logs — no board connection, no `gh`, no network. :func:`collect_rows`
is the impure production walk (drive-queue via
:func:`coord.queue_diagnose.run_pass`, mirroring
``coord drive-queue diagnose``'s own wiring exactly rather than a second
read of the same queue; merge-queue via a local, `gh`-free cause mapping,
since :mod:`coord.queue_diagnose` only understands drive-queue rows).
:func:`run_sweep` is the production entry point the CLI calls, composing
the two.

Convergence (load-bearing)
----------------------------------
A row stuck on the SAME cause across :data:`CONVERGENCE_LIMIT` (default 3)
consecutive sweeps stops being re-acted on and falls back to the alert
tier. Per-(queue, key) sweep counts persist in `board_meta` via
:mod:`coord.state`'s ``record_board_doctor_observation`` /
``mark_board_doctor_escalated`` — the same one-row-of-truth pattern
``baseline_red_streaks`` uses for its own streak counter (one question,
one answer; convergence is decided by reading that ONE counter, never
re-derived from the decision log).

Converging never means going silent: a still-unresolved cause keeps
getting re-alerted on an exponential backoff
(``coord.state.BOARD_DOCTOR_BACKOFF_INITIAL_HOURS`` doubling each firing
up to ``BOARD_DOCTOR_BACKOFF_CAP_HOURS``,
``coord.state.board_doctor_alert_due``) rather than escalating exactly
once and then being ignored forever — a row that never gets better is
exactly the one that must not go quiet.

"CONSECUTIVE" is only honest because :func:`sweep` also clears a
(queue, key)'s counter the moment that row stops appearing in the current
*rows* — ``coord.state.clear_board_doctor_row``, driven by the
*clear_absent_rows* parameter (default on). Without it a resolved-then-recurring
row would resume its stale count instead of starting over, and a row that
escalated once could never restart its backoff clock after it later
resolves and recurs.
"""

from __future__ import annotations

import json
import logging
import re
import time as _time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Collection, Iterable, Mapping, Sequence

from coord import board_doctor_autofile, board_doctor_followthrough, queue_diagnose
from coord.dao import TERMINAL_STATUSES as _ASSIGNMENT_TERMINAL_STATUSES
from coord.models import Assignment, Board, coordinator_owned_docs

if TYPE_CHECKING:
    from coord.drive_queue import QueueEntry
    from coord.entry_truth import EntryTruth
    from coord.failure_class import FailureClassification
    from coord.worker_events import DuplicateCitation

_log = logging.getLogger(__name__)

TIER_AUTO = "auto"
TIER_ALERT = "alert"

#: Third state an ``alert_dispatcher`` may return, alongside truthy
#: (delivered) and falsy (not delivered): the dispatcher deliberately
#: filed nothing for this row — e.g. a more specific alert from another
#: writer already covers the same issue. :func:`sweep` records it as
#: ``action="alert-skipped"`` and leaves the row UN-escalated, so once
#: that cover goes away a later sweep attempts the alert again.
ALERT_SKIPPED = "skipped"

#: Sweeps a row may stay on the same cause before the harness stops
#: re-acting on it and falls back to the (backoff-gated) alert tier.
CONVERGENCE_LIMIT = 3

#: #4561: consecutive sweeps one row may sit ``suppressed=True`` under an
#: UNCHANGED failing-check signature before :func:`sweep` escalates a
#: targeted push naming THIS row, its failing checks and the base run it
#: believes is red — distinct from :func:`baseline_red_rows`'s own
#: generic, repo-wide alert (one `baseline_red_streak={n}` line, no
#: per-row detail) a human could read for 8+ hours without learning which
#: row, or which checks, it actually covers (the quadraui#4103/PR#4161
#: incident this closes). A signature CHANGE (the row's own failing
#: checks moved, or the live base-run evidence `_suppress_if_blocked`
#: stamped onto it changed) resets this the same way any other
#: convergence counter resets on a changed observation — never a stale
#: count carried forward across a genuinely different situation.
BASELINE_RED_SUPPRESSION_ESCALATE_AFTER = 3

#: :func:`sweep`'s *counter_namespace* for a ``mechanical_causes``-filtered
#: :func:`run_sweep` call — keeps that tight-cadence pass's convergence
#: counter separate from the plain hourly call's, so running this pass 60x
#: more often does not burn :data:`CONVERGENCE_LIMIT` 60x faster on the
#: SAME counter the hourly sweep still relies on for these causes.
MECHANICAL_SWEEP_COUNTER_NAMESPACE = "mechanical-only"

#: Merge-queue states this sweep treats as "stuck" UNCONDITIONALLY, with no
#: staleness check at all. A row merely waiting its turn (``pending``) or
#: past (``merged``/``skipped``) is not this doctor's problem on its own —
#: but see :func:`merge_queue_rows`'s own #4332 paragraph: ``pending`` AND
#: ``merging`` both still get a STALENESS-gated fallback candidate below,
#: since either can also mean "stuck", just not unconditionally the way
#: ``conflict``/``human_required`` are.
_MERGE_QUEUE_STUCK_CAUSE: dict[str, str] = {
    "conflict": queue_diagnose.CAUSE_MERGE_CONFLICT,
    "human_required": queue_diagnose.CAUSE_GATE_BLOCKED,
}

#: #4564: a drive-queue row currently occupying a slot while a
#: `coord.drive_queue.RollPending` marker holds every launch — named a
#: "hold-extender" when it ALSO cannot finish on its own: it has already
#: given up on the #2972 fix-round ceiling
#: (`coord.drive_queue.fix_round_ceiling_blocked_for_issue`) or its own
#: merge attempt is failing (a `merge-queue` row this SAME key's PR maps to,
#: classified `conflict`/`human_required` by `merge_queue_rows`). Either
#: condition means waiting it out buys nothing — the row will not settle
#: before the valve's own TTL/deferral ceiling (`RollPending.expired`)
#: gives up anyway. 2026: `v0.5.1011 nightly-window` sat on exactly one of
#: each (vimcode#2366 past its fix-round ceiling; a claude-coordinator row
#: whose merge kept failing) for 3653s/19 ticks before the valve expired
#: with the roll never having happened, and neither row was ever named.
CAUSE_ROLL_PENDING_HOLD_EXTENDER = "roll-pending-hold-extender"


def roll_pending_hold_extenders(
    holders: Sequence[str],
    *,
    over_fix_ceiling: Mapping[str, bool] | None = None,
    merge_attempt_failing: Mapping[str, bool] | None = None,
) -> tuple[str, ...]:
    """#4564: which of *holders* (drive-queue row keys currently occupying a
    slot while a roll-pending hold refuses every launch) are themselves WHY
    the hold keeps extending, rather than an innocent bystander mid-drive
    that will finish — and free its slot — on its own.

    A holder earns :data:`CAUSE_ROLL_PENDING_HOLD_EXTENDER` when it has
    already given up on the #2972 fix-round ceiling (*over_fix_ceiling*) or
    its own merge attempt is failing (*merge_attempt_failing*): neither
    condition resolves itself by waiting, so letting the roll-pending hold
    sit on one of these rows burns the valve's own TTL for nothing — the
    2026 incident this closes (see :data:`CAUSE_ROLL_PENDING_HOLD_EXTENDER`'s
    own docstring).

    Pure and read-only: this only answers WHICH of *holders* qualify, sorted
    for a stable rendering order; it neither fetches the board/merge-queue
    itself nor writes anything. That keeps "does this row qualify" one
    question with one answer regardless of caller (#2085) — `coord
    drive-queue tick`'s own roll-pending branch and any future doctor sweep
    both resolve *over_fix_ceiling*/*merge_attempt_failing* from the SAME
    live reads (`fix_round_ceiling_blocked_for_issue`, `merge_queue_rows`)
    and hand them here rather than re-deriving the classification twice.
    A key present in neither mapping (or either mapping being ``None``) is
    simply not a hold-extender — an ordinary row mid-drive, exactly the
    common case.
    """
    over = over_fix_ceiling or {}
    failing = merge_attempt_failing or {}
    return tuple(sorted(key for key in holders if over.get(key) or failing.get(key)))


#: #3760 Action 1: a drive-queue row whose *live* evidence reads completely
#: clear — review-approved (``gate_ready``), every check green, and PR
#: mergeable — but whose entry is sitting in ``blocked`` only because it
#: already gave up on #2972's fix-round ceiling. Deliberately just
#: ``CAUSE_NOTHING_BLOCKING``, not ``CAUSE_CI_GREEN`` too:
#: ``queue_diagnose._rule_ci_green`` fires on green checks alone, and sits
#: BELOW ``_rule_nothing_blocking`` in rule order, so it is only ever
#: reached when ``gate_ready``/``mergeable`` were NOT both confirmed true —
#: i.e. exactly the rows this set must exclude. ``queue_diagnose.diagnose``
#: itself must never be handed the entry's own stated reason to pick a
#: cause — it reads live evidence only.
_LIVE_CLEAR_CAUSES = frozenset({queue_diagnose.CAUSE_NOTHING_BLOCKING})

#: A narrow cause minted by :func:`_reclassify_ceiling_blocked`, never by
#: `queue_diagnose` itself. Keeping it separate from `_LIVE_CLEAR_CAUSES`
#: is the whole point: promoting either of those two causes to auto-tier
#: directly would hand every "nothing blocking"/"ci green" row — including
#: ones that are not ceiling-blocked at all — to an auto-dispatcher, which
#: would permanently cut them off from C4 escalation. Only a row this
#: reclassifier has independently confirmed IS ceiling-blocked gets
#: relabelled, so the broad causes stay alert-eligible for everything else.
CAUSE_CEILING_BLOCKED_MERGEABLE = "ceiling-blocked-mergeable"

#: #3760 Action 5: a Test-stage smoke leg that ended its `claude -p` session
#: without printing a verdict marker line often enough to exhaust
#: `coord.smoke.MUTE_SMOKE_LEG_BUDGET` — `coord.notify._record_smoke_verdict`
#: parks the assignment at `test_state="blocked"` instead of re-dispatching
#: it forever (#2272), so without this cause the row sits there until a
#: human notices. Registered in `coord.board_doctor_policy.ALLOWLIST`: the
#: safe auto-action (`coord.board_doctor_permissions.sweep_smoke_requeue`,
#: via the `smoke_requeue` sweep action) clears the parked `test_state` so
#: the assignment re-enters the normal Test-stage dispatch scan, bounded by
#: its own `coord.smoke.BOARD_DOCTOR_REQUEUE_BUDGET` (#3810) — a row that
#: keeps muting after each requeue is NOT cleared again once that budget is
#: spent, so it keeps matching this cause's detection predicate every
#: sweep and its convergence counter escalates to a human instead of the
#: requeue repeating forever.
CAUSE_SMOKE_NO_VERDICT = "smoke-no-verdict"

#: #4303: a row whose live Work/Test/Review leg sits ``running`` on a
#: machine that has failed `/status` continuously long enough for
#: :func:`coord.reconcile.reconcile_completed_assignments` to have reaped it
#: to ``lost`` (or is about to, next tick) — see :func:`host_unreachable_rows`.
#: Deliberately NOT registered in `coord.board_doctor_policy.ALLOWLIST`: the
#: actual reap-and-redispatch mechanism already lives in
#: :mod:`coord.reconcile`/:mod:`coord.smoke` and runs on the daemon's own
#: passive tick independent of this sweep (#2096 — "one question, one
#: answer": a SECOND sweep action reaping the same row would be a second,
#: competing answer to "is this assignment still running"). This cause
#: exists purely so a human/dashboard reading `coord doctor`'s report can
#: see WHY a row is stuck without that competing action — never routed into
#: the same same-host restage `CAUSE_TEST_STALE`/`CAUSE_REVIEW_STALE` use.
CAUSE_HOST_UNREACHABLE = "host-unreachable"

#: #4303: the human-facing description of what actually resolves
#: :data:`CAUSE_HOST_UNREACHABLE` — reap the stuck leg to `lost`
#: (:func:`coord.reconcile._reconcile_host_unreachable`) and let the
#: stage's own dispatch pick a different capable machine
#: (:func:`coord.smoke.dispatch_pending_smoke` /
#: :func:`coord.review.dispatch_pending_reviews`), never a restage onto the
#: SAME unreachable host the way the ordinary `test-stale`/`review-stale`
#: causes restage.
HOST_UNREACHABLE_ACTION = "reap + re-dispatch"

#: A repo whose merge base has hit `coord.state.BASELINE_RED_STREAK_LIMIT`
#: consecutive confirmed-red classifications (#3386) poisons every row in
#: both queues for that repo — the rows are not individually stuck, the
#: base is red. Never registered in `coord.board_doctor_policy.ALLOWLIST`:
#: there is no safe auto-action for "the base is broken", only a human
#: decision to go fix it. :func:`baseline_red_rows` collapses every
#: affected repo to exactly ONE such row rather than one per queue entry,
#: so a repo with ten blocked PRs produces one alert, not ten.
CAUSE_BASELINE_RED = "baseline-red"

#: #4312: a sharper variant of :data:`CAUSE_BASELINE_RED` for the streak
#: where every confirmed-red run landed on ONE host while another host ran
#: the SAME base and got a genuine `passed` — macmini running the full
#: suite on macOS while the Linux hosts stayed green on an identical base
#: is the motivating case. That is not "the base is red", it is "this
#: host's environment disagrees with the base" (a missing toolchain, a
#: platform-specific test assumption, …) — a human should go fix the HOST
#: or the test's platform guard, not treat `main` itself as broken.
#: Never registered in `coord.board_doctor_policy.ALLOWLIST`, same as
#: :data:`CAUSE_BASELINE_RED` — there is no safe auto-action for either
#: shape, only a human decision. :func:`host_env_baseline_red_host` is the
#: detector; :func:`baseline_red_rows` mints this cause instead of the
#: plain one whenever that detector names a host.
CAUSE_HOST_ENV_BASELINE_RED = "host-env-baseline-red"

#: A narrow cause minted by :func:`_reclassify_checks_stale_race`, never by
#: `queue_diagnose` itself (#3859) — mirrors :data:`CAUSE_CEILING_BLOCKED_
#: MERGEABLE`'s own "promote only an independently-confirmed subset of
#: :data:`_LIVE_CLEAR_CAUSES`" shape. A drive-queue row whose live evidence
#: reads completely clear (review approved, Test passed, PR mergeable) but
#: whose owning `coord drive` session already gave up because it kept
#: losing a race against sibling PRs merging into the same repo faster than
#: its own re-run CI could finish (quadraui#1961) — never a problem with
#: the branch itself. See `coord.drive_queue.is_checks_stale_race_giveup_
#: reason` for the exact marker this reclassifier keys on.
CAUSE_CHECKS_STALE_RACE = "checks-stale-race"

#: #4269: a narrow cause minted by :func:`_reclassify_merge_gate_disagreement`,
#: never by `queue_diagnose` itself — the same "promote only an
#: independently-confirmed subset of a broader cause" shape as
#: :data:`CAUSE_CEILING_BLOCKED_MERGEABLE`/:data:`CAUSE_CHECKS_STALE_RACE`. A
#: `blocked` drive-queue row whose stored ``last_reason`` is
#: `coord.drive._escalate_merge`'s own #1526 review-gate-divergence text
#: (`coord.drive.is_review_gate_disagreement_reason`) — the drive itself
#: already proved, before writing that text, that its OWN cached
#: ``review_verdict == "approve"`` contradicted `coord merge`'s live
#: refusal. #4269's incident: every OTHER surface (`coord gates`, `coord
#: merge --plan`, `coord review-reaffirm`) read the branch as mergeable
#: while this row sat `blocked` for four hours holding four dependents,
#: classified `queue_diagnose.CAUSE_NOTHING_BLOCKING`/alert — a name that
#: asserts nothing is wrong, for a row that is plainly not progressing.
#: Registered in `coord.board_doctor_policy.ALLOWLIST` against the SAME
#: ``merge`` action/handler `CAUSE_MERGE_PENDING_STUCK` already uses: a
#: plain, live-gate-reconfirming ``coord merge --only``, never a bespoke
#: second implementation of "is this approved" (#2096).
CAUSE_MERGE_GATE_DISAGREEMENT = "merge-gate-disagreement"

#: #4483: a narrow cause minted by :func:`_reclassify_merge_attempts_exhausted`,
#: never by `queue_diagnose` itself — the same "promote only an
#: independently-confirmed subset of :data:`_LIVE_CLEAR_CAUSES`" shape as
#: :data:`CAUSE_CEILING_BLOCKED_MERGEABLE`/:data:`CAUSE_CHECKS_STALE_RACE`. A
#: drive-queue row whose live evidence reads completely clear (review
#: approved, Test passed, PR mergeable) but whose owning `coord drive`
#: session already gave up because it spent its whole ``--max-merge-
#: attempts`` budget against checks that were still genuinely running right
#: after a conflict-fix rebase restarted CI (quadraui#3885) — never a
#: problem with the branch, a sibling-merge race (that is
#: :data:`CAUSE_CHECKS_STALE_RACE`'s own narrower shape), or the SEPARATE
#: ``(#2972)`` lifetime fix-round ceiling (:data:`CAUSE_CEILING_BLOCKED_
#: MERGEABLE`'s). See `coord.drive_queue.is_merge_attempts_exhausted_
#: giveup_reason` for the exact marker this reclassifier keys on, and why
#: it deliberately excludes both of those two siblings' own shapes.
#: Registered in `coord.board_doctor_policy.ALLOWLIST` against the SAME
#: ``merge`` action/handler `CAUSE_MERGE_GATE_DISAGREEMENT` already uses: a
#: plain `coord merge --only` retry followed by removing the row once it
#: confirms landed, never a bespoke second implementation of "is this
#: mergeable" (#2096).
CAUSE_MERGE_ATTEMPTS_EXHAUSTED = "merge-attempts-exhausted"

#: #4269: the catch-all :func:`_reclassify_blocked_never_nothing_blocking`
#: promotes a `blocked` row to when every narrower, independently-confirmed
#: reclassifier above (`CAUSE_CEILING_BLOCKED_MERGEABLE`,
#: `CAUSE_CHECKS_STALE_RACE`, `CAUSE_MERGE_GATE_DISAGREEMENT`,
#: `CAUSE_MERGE_ATTEMPTS_EXHAUSTED`) has already had its turn and none
#: applied. `queue_diagnose._rule_nothing_blocking`
#: reads live evidence alone (gate_ready, checks, mergeable) with no read of
#: the row's own `state` — correct for its own narrow question, but naming
#: the outcome "nothing blocking" is actively misleading paired with a row
#: that IS `blocked`: the row's own state is first-party evidence that
#: SOMETHING stopped it progressing. Never registered on any auto-action
#: allowlist — there is no known-safe mechanical fix for "blocked, reads
#: clear, not one of the three named shapes above" — so this resolves to
#: the same alert tier `CAUSE_NOTHING_BLOCKING` itself would have, just
#: under a name that does not contradict the row's own state.
CAUSE_BLOCKED_GATES_CLEAR = "blocked-gates-clear"

#: #3887 (#3875 ask A): a narrow cause minted by :func:`_reclassify_stale_latch`,
#: never by `queue_diagnose` itself — the same "promote only an
#: independently-confirmed subset of a broader cause" shape as
#: :data:`CAUSE_CEILING_BLOCKED_MERGEABLE`. A merge-queue row latched
#: ``HUMAN_REQUIRED`` (:data:`_MERGE_QUEUE_STUCK_CAUSE`'s
#: ``CAUSE_GATE_BLOCKED`` — never ``CAUSE_MERGE_CONFLICT``: that cause is
#: GitHub's own live ``mergeable is False`` reading, which approval alone
#: cannot override, see :func:`_reclassify_stale_latch`'s docstring)
#: whose approval is ALSO confirmed, live, bound to the branch's current
#: content (`coord.merge_queue.has_approved_review`) — quadraui#2034's
#: shape: the latch is stale archaeology, not a live blocker, but nothing
#: re-tests it until a human runs `coord merge --only
#: --override-human-required` or `--drop` + re-enqueue. Registered in
#: `coord.board_doctor_policy.ALLOWLIST` against the `clear_latch` action
#: (`coord.board_doctor_permissions.sweep_clear_latch`, via #3881's
#: investigator wrapper), whose own three gates (latched, approval bound
#: to current content, live mergeability) are the real precondition —
#: this cause only decides which rows are worth the attempt, same
#: division of labor as every other allowlisted cause.
CAUSE_LATCH_STALE_MERGEABLE = "latch-stale-mergeable"

#: #3887: a `PENDING` merge-queue row `_MERGE_QUEUE_STUCK_CAUSE` otherwise
#: never names (a row merely waiting its turn is not this doctor's
#: problem) — ``entry.last_attempt`` being set AND
#: :data:`MERGE_PENDING_STALE_AFTER_SECONDS` old is only the CHEAP,
#: no-`gh` pre-filter :func:`merge_queue_rows` applies; staleness alone is
#: NOT proof every gate reads clear (a conflict-fix rebase just returning
#: the entry to `PENDING` leaves `last_attempt` at its old, pre-conflict
#: stamp while CI re-runs on the new head; a #3886 per-repo merge-gate
#: reservation leaves `last_attempt` stale for as long as it holds — #3887
#: review, two reachable false positives). :func:`_confirm_merge_pending_
#: stuck` re-confirms, LIVE, via `coord.merge_queue.entry_gate_status`
#: (review/smoke/CI/epic-keyword/reservation, the SAME order `process()`
#: evaluates), and drops the row entirely unless that read is
#: `coord.merge_queue.PLAN_READY` — or (#4120) every OTHER gate reads clear
#: and the only open one is CI, failing in the specific verdictless shape
#: `coord.merge_queue.ci_infra_reason` already classifies — only THEN does
#: this cause survive to the `merge` action (`coord.merge_queue.process()`
#: via #3881's investigator wrapper, `coord.board_doctor_permissions.
#: investigator_merge`), which re-confirms every gate live a second time
#: right before merging (or, for the #4120 shape, auto-rerunning) anything.
CAUSE_MERGE_PENDING_STUCK = "merge-pending-not-progressing"

#: #3887, pairs with #3871: a `HUMAN_REQUIRED` merge-queue row whose
#: `entry.error` carries `coord.merge_queue.CONFLICT_FIX_HEAD_UNMOVED_
#: SIGNAL` — a conflict-fix worker completed cleanly but never actually
#: pushed, and #3871's own completion-time redispatch
#: (`coord.reconcile._try_ordinary_escalation_after_head_unmoved`) could
#: not find a capable machine right then. That redispatch is a one-shot
#: synchronous attempt; this cause is the periodic net that retries it on
#: a later sweep, still within the SAME retry cap #3871 already enforces
#: (`coord.conflict_fix.dispatch_conflict_fix`'s own `after_head_unmoved_
#: fix_assignment_id` carve-out) — never a fresh budget, never the
#: ordinary give-up escalation a real conflict would trigger. Registered
#: against the `conflict_fix_redispatch` action (`coord.board_doctor_
#: permissions.sweep_redispatch_head_unmoved_conflict_fix`).
CAUSE_CONFLICT_FIX_HEAD_UNMOVED = "conflict-fix-head-unmoved"

#: #3887: how long a `PENDING` merge-queue entry must sit past its last
#: merge attempt before :data:`CAUSE_MERGE_PENDING_STUCK` fires — long
#: enough that a row merely waiting a few ordinary ticks for its turn
#: never matches, short enough that a genuinely stuck green/approved PR
#: does not wait indefinitely for a human to notice.
MERGE_PENDING_STALE_AFTER_SECONDS = 1800.0

#: #4027: the staleness floor :func:`run_sweep` uses in place of
#: :data:`MERGE_PENDING_STALE_AFTER_SECONDS` for a ``mechanical_causes``-
#: filtered (tight-cadence) call ONLY — the plain hourly call keeps the
#: 30-minute floor unchanged. 30 minutes exists to keep a row merely
#: waiting its ordinary turn off this sweep's radar; it was never a
#: correctness requirement, since :func:`_confirm_merge_pending_stuck` /
#: :func:`_reclassify_merge_never_attempted`'s own LIVE ``entry_gate_
#: status`` re-check is what actually proves a row safe to act on, not
#: this pre-filter. Left at the hourly value, the motivating "green,
#: approved, mergeable, not merging" shape would still sit for up to 30
#: minutes no matter how often the fast timer fires; this value (2
#: minutes — long enough that a row the ordinary `merge.auto_drain` tick
#: (30s cadence) is still actively retrying does not flap in and out of
#: this sweep) is what actually closes that gap down to the fast timer's
#: own cadence.
MECHANICAL_MERGE_PENDING_STALE_AFTER_SECONDS = 120.0

#: #3901 (#3887 case 4, the remainder #3887 itself claimed but never
#: wired): a `blocked`/`parked` drive-queue row that was DISPATCHED at
#: least once (it has at least one `coord.gates.assignments_for_issue`
#: board assignment behind it, which is NOT necessarily a branch or a PR —
#: not the #3874 never-dispatched shape) whose stored `last_reason` is
#: still `coord.drive_queue._resolve_prereqs`'s own unsatisfiable-`after=`
#: verdict, even though every named pre-req now reads terminal.
#:
#: `coord.drive_queue._reconcile_blocked_after` already resumes a LIVE
#: `blocked` row matching this exact shape on every ordinary drive-queue
#: tick (#2362/#2756) — but only while the periodic tick is still walking
#: that row at all. A row #3888's `no_progress_rows` surfaces here reached
#: this sweep precisely because the episode/no-progress walk, not the
#: ordinary tick, is the thing still looking at it (a budget-exhausted
#: `CAUSE_UNKNOWN` episode `_episode_stuck_row` would otherwise silently
#: drop — see that function's own docstring), so this is the belt the
#: ordinary tick's suspenders do not reach, never a second, competing
#: implementation of the same resume: see
#: :func:`_reclassify_after_prereqs_landed`.
CAUSE_AFTER_PREREQS_LANDED = "after-prereqs-landed"

#: The ONLY incoming `queue_diagnose` causes :func:`_reclassify_after_
#: prereqs_landed` may promote away from (#3901 review) — both mean the
#: live diagnosis found nothing actionable about THIS entry's own
#: PR/branch lifecycle (`CAUSE_UNKNOWN`: no rule matched, or the probe
#: read nothing at all; `CAUSE_NO_PR`: the PR probe ran and confirmed no
#: PR exists). Every other named cause (`CAUSE_PR_MERGED`,
#: `CAUSE_MERGE_CONFLICT`, `CAUSE_CI_RED`, `CAUSE_CI_PENDING`, ...) is live
#: evidence about a DIFFERENT, already-actionable blocker on the entry's
#: own PR — `ALLOWLIST`/`INVESTIGATE_CAUSES` already route some of those
#: to their own real fix (e.g. `CAUSE_PR_MERGED` -> `mark_done`, freeing
#: the stale assignment slot) and this reclassifier must never relabel one
#: of those into a blunt `drive_queue_requeue` remove+re-add instead,
#: losing the dispatch that cause exists to trigger — the same reasoning
#: :func:`_reclassify_stale_latch` spells out for why it excludes
#: `CAUSE_MERGE_CONFLICT`. Same shape as the other three reclassifiers in
#: this module (:data:`_LIVE_CLEAR_CAUSES`, `_reclassify_stale_latch`'s own
#: `CAUSE_GATE_BLOCKED` check): require a specific incoming cause, never
#: "any cause at all".
_AFTER_PREREQS_LANDED_SAFE_CAUSES = frozenset(
    {queue_diagnose.CAUSE_UNKNOWN, queue_diagnose.CAUSE_NO_PR}
)

#: #3944: a `waiting` row's `after=` edge names an issue that is open on
#: the board but has no drive-queue row of its own —
#: `coord.drive_queue._resolve_prereqs`'s own `facts.open` verdict (see
#: :data:`_STRANDED_PREREQ_RE`). Nothing ever enqueues the pre-req, so the
#: row just repeats the same deferral forever — the board-doctor sweep
#: (#3758) never saw this shape before #3944 because it carries neither a
#: `block_log` episode (only `blocked`/`parked` opens one) nor merge-queue
#: evidence, the two things :func:`collect_rows` walked before this.
#: :func:`stranded_prereq_rows` is this sweep's own classifier for it.
CAUSE_STRANDED_PREREQ = "stranded-prereq"

#: Same shape as :data:`CAUSE_STRANDED_PREREQ`, but the pre-req is one
#: :func:`stranded_prereq_guard` says this sweep must NOT enqueue on its
#: own authority — an epic, an operator opt-out label, a repo this sweep
#: cannot resolve, or one an operator deliberately removed from the queue
#: (see the issue's "Must NOT auto-queue" list, #3944). Left off
#: :data:`coord.board_doctor_policy.ALLOWLIST` on purpose, so
#: :func:`coord.board_doctor_policy.policy_tier_of` routes it straight to
#: the alert tier — the same backoff-gated escalation path every other
#: un-registered cause already gets, never a bespoke comment/event of its
#: own.
CAUSE_STRANDED_PREREQ_BLOCKED = "stranded-prereq-blocked"

#: #3944: the one marker `_resolve_prereqs`'s `facts.open` branch writes —
#: see that f-string in ``coord/drive_queue.py`` (``f"waiting on {dep}
#: (open, not queued)"``). No public alias exists in that module for this
#: one shape (unlike `is_unsatisfiable_prereq_reason`'s two), so this
#: regex is the one place outside it that knows the text; keep it in sync
#: with that f-string if it ever changes.
_STRANDED_PREREQ_RE = re.compile(r"^waiting on (?P<dep>\S+) \(open, not queued\)$")

#: The operator opt-out marker for #3944's "satisfied by a human act, not
#: a drive" case (e.g. a release-gate tracking issue like quadraui#2283) —
#: see the module-level "Must NOT auto-queue" list in the issue this
#: closes. Checked by :func:`stranded_prereq_guard` the same way it checks
#: :data:`coord.milestone_order.TRACKING_ISSUE_LABEL`.
STRANDED_PREREQ_OPT_OUT_LABEL = "coord:no-autoqueue"


def stranded_prereq_dep(last_reason: str | None) -> str | None:
    """The pre-req key named by *last_reason*, if it is exactly
    `_resolve_prereqs`'s "open, not queued" verdict text (#3944) — else
    ``None``. The one place both :func:`stranded_prereq_rows`
    (classification) and `coord.board_doctor_policy._queue_stranded_prereq`
    (dispatch, re-reading the row's LIVE reason right before acting) parse
    this shape, so the two can never disagree about what counts (#2096).
    """
    if not last_reason:
        return None
    m = _STRANDED_PREREQ_RE.match(last_reason)
    return m.group("dep") if m else None


@dataclass(frozen=True)
class StrandedPrereqGuard:
    """Whether #3944's sweep may enqueue a stranded pre-req, and why not."""

    may_queue: bool
    reason: str = ""


def _dep_last_operator_removed(dep_repo: str, dep_issue: int) -> bool:
    """True when *dep_repo*/*dep_issue*'s most recent drive-queue removal
    was a human's, not the sweep's own (#3944's "removed on purpose" guard).

    Reads the shared `audit_log` `drive_queue_removed` event
    `coord.state._dequeue_drive_queue_local` writes on every successful
    removal, tagged with the `operator` bit the caller passed in. That
    choke point is reached by EVERY removal path regardless of topology —
    a thin client's `coord drive-queue remove` routes through the daemon's
    own `/drive-queue` handler, which calls the exact same local function —
    so, unlike `block_log` (per-host, one-generation-rotated), a removal
    typed on any machine at any time in the past is visible from here.

    A key currently sitting unqueued (the only state this guard is ever
    asked about — see :func:`stranded_prereq_guard`) can have at most one
    "most recent" removal: re-adding it would put a queue row back and take
    this shape out of :func:`stranded_prereq_rows`'s classification
    entirely, so there is never a later addition to reconcile against.

    A key with no removal record at all (never queued, or the removal
    predates this event existing) reads ``False`` — absence of a record is
    not evidence of a human decision.
    """
    from coord.state import list_audit_log  # noqa: PLC0415

    result = list_audit_log(
        category="drive_queue",
        event_type="drive_queue_removed",
        repo=dep_repo,
        issue=dep_issue,
        limit=1,
    )
    entries = result.get("entries") or []
    if not entries:
        return False
    details = entries[0].get("details") or {}
    return bool(details.get("operator"))


def stranded_prereq_guard(dep: str, config: Any) -> StrandedPrereqGuard:
    """Checks #3944's "Must NOT auto-queue" list for *dep*.

    Fails CLOSED: any check this sweep could not actually run — an
    unresolvable repo, a `gh` read that errors — reads as "do not queue",
    never as "assume it's fine". Dispatching a worker onto an epic, or onto
    a release-gate issue an operator deliberately opted out with
    :data:`STRANDED_PREREQ_OPT_OUT_LABEL`, is the one mistake this guard
    exists to prevent, and a probe failure must never relax it.

    Order matters only in that the cheapest/most structural checks (an
    unparseable key, an unconfigured repo) run before anything that needs a
    `gh` round-trip. Shared verbatim by :func:`stranded_prereq_rows`
    (classification) and `coord.board_doctor_policy._queue_stranded_prereq`
    (the dispatcher's own immediate-before-acting re-check) — #2096 again:
    one question, one answer.
    """
    from coord.drive_queue import parse_key  # noqa: PLC0415

    parsed = parse_key(dep)
    if parsed is None:
        return StrandedPrereqGuard(False, f"{dep!r} is not a parseable repo#issue key")
    dep_repo, dep_issue = parsed

    repo_cfg = next(
        (r for r in (getattr(config, "repos", None) or []) if r.name == dep_repo), None,
    )
    if repo_cfg is None:
        return StrandedPrereqGuard(
            False, f"{dep_repo!r} is not a repo in coordinator.yml"
        )

    if _dep_last_operator_removed(dep_repo, dep_issue):
        return StrandedPrereqGuard(
            False,
            f"{dep}'s last drive-queue history is an operator `drive-queue "
            "remove` — removals can be deliberate, escalating instead of "
            "re-adding it",
        )

    from coord import github_ops  # noqa: PLC0415
    from coord.milestone_order import TRACKING_ISSUE_LABEL  # noqa: PLC0415

    try:
        issue_data = github_ops.get_issue(repo_cfg.github or dep_repo, dep_issue)
    except Exception as exc:  # noqa: BLE001 — fail CLOSED, see docstring
        return StrandedPrereqGuard(
            False, f"could not read {dep}'s labels to check epic/opt-out: {exc}"
        )
    # `github_ops.get_issue` fails OPEN to `{}` on an exit-0 `gh` that
    # emitted empty/malformed stdout (see its own docstring) — so a missing
    # `"labels"` key means "could not actually read the labels", never "read
    # them, there are none". Treat the two differently: refuse instead of
    # falling through to the permissive "no labels" branch, or an unreadable
    # dep would default to auto-queueable.
    if not issue_data or "labels" not in issue_data:
        return StrandedPrereqGuard(
            False, f"could not read {dep}'s labels to check epic/opt-out"
        )
    labels = {lbl.get("name", "") for lbl in (issue_data.get("labels") or [])}
    if TRACKING_ISSUE_LABEL in labels:
        return StrandedPrereqGuard(
            False,
            f"{dep} carries the {TRACKING_ISSUE_LABEL!r} label — an `after=` "
            "on an epic is an operator modelling error, not something to "
            "auto-queue",
        )
    if STRANDED_PREREQ_OPT_OUT_LABEL in labels:
        return StrandedPrereqGuard(
            False,
            f"{dep} carries {STRANDED_PREREQ_OPT_OUT_LABEL!r} — explicitly "
            "opted out of auto-queueing (satisfied by a human act, not a "
            "drive)",
        )
    return StrandedPrereqGuard(True)


def stranded_prereq_rows(entries: Sequence[Any], *, config: Any) -> list[StuckRow]:
    """One :class:`StuckRow` per `waiting` row stranded on an open,
    unqueued pre-req (#3944).

    Walks the FULL current *entries* — same posture as :func:`no_progress_
    rows` — because this shape carries no `block_log` episode (only
    `blocked`/`parked` opens one) and no merge-queue row, the two things
    the rest of :func:`collect_rows` already walks: a plain `waiting` row
    whose `after=` names an open-but-unqueued issue would otherwise never
    reach this sweep at all (the gap quadraui#2174/#2178 hit, 960+
    deferrals, #3944). :func:`no_progress_rows`'s own `waiting` shape is
    the deliberate complement of this one — it requires every `after=` dep
    to already read LANDED; this requires one to read exactly the
    "open, not queued" shape instead — so the two never double-classify the
    same row.

    Every match gets :data:`CAUSE_STRANDED_PREREQ` (auto-queueable) or
    :data:`CAUSE_STRANDED_PREREQ_BLOCKED` (alert-only) per
    :func:`stranded_prereq_guard` — decided HERE, once per sweep, so
    `coord.board_doctor_policy._queue_stranded_prereq` never has to
    re-derive which guard tripped, only re-confirm the shape still holds
    immediately before it acts.
    """
    from coord.drive_queue import STATE_WAITING  # noqa: PLC0415

    rows: list[StuckRow] = []
    for entry in entries:
        if entry.state != STATE_WAITING:
            continue
        dep = stranded_prereq_dep(entry.last_reason)
        if dep is None:
            continue
        guard = stranded_prereq_guard(dep, config)
        if guard.may_queue:
            cause = CAUSE_STRANDED_PREREQ
            evidence = (
                f"drive_queue: after={dep} is open on the board but has no "
                "drive-queue row of its own — nothing ever dispatches it, "
                f"so this row's own deferral count ({entry.deferrals}) just "
                f"keeps climbing; last reason: {entry.last_reason!r}",
            )
        else:
            cause = CAUSE_STRANDED_PREREQ_BLOCKED
            evidence = (
                f"drive_queue: after={dep} is open on the board but has no "
                f"drive-queue row of its own, and {guard.reason} — not "
                "auto-queued",
            )
        rows.append(
            StuckRow(
                queue="drive-queue",
                key=entry.key,
                state=entry.state,
                cause=cause,
                confidence=queue_diagnose.CONFIDENCE_HIGH,
                evidence=evidence,
                fresh=True,
            )
        )
    return rows


# ── Next-action-unperformed (#4045) ──────────────────────────────────────────
#
# A row whose LIVE gates already name a dispatchable `next_action`
# (`coord.entry_truth.reconcile_entry`, via `coord.queue_diagnose.
# live_entry_truth`) and nothing has performed it is a stall this doctor can
# name AND fix mechanically, through the normal gated commands every other
# consumer of `next_action` already uses (`coord.review.dispatch_review`,
# `coord.merge_queue.process`, ...). The motivating incident (quadraui#2744,
# 2026-11-19): a fix leg's smoke passed; its review ran and requested
# changes, but the verdict bound to the chain root rather than the fix leg
# itself (claude-coordinator#4029/#4044) — so the fix leg's OWN gates kept
# reading `next_action=dispatch_review` for ~50 minutes with no leg in
# flight and nothing performing it, while this sweep's existing
# `stranded_prereq_rows` walk reported the unrelated, alert-only
# `CAUSE_STRANDED_PREREQ_BLOCKED` instead — the row's `after=` text was
# stale, not its actual blocker.

#: #4045: the one cause :func:`next_action_unperformed_rows` ever mints.
CAUSE_NEXT_ACTION_UNPERFORMED = "next-action-unperformed"

#: #4210: a row whose failing Test leg's OWN evidence — not the generic
#: live-check/next-action wording every earlier pass in
#: :func:`_collect_rows_with_board` reads instead — names at least one
#: test failure genuinely this branch's own (`coord.drive_queue.
#: branch_specific_test_failures` already subtracted whatever also fails
#: on the base). Minted only by :func:`_reclassify_test_failed`, never by
#: `queue_diagnose` itself, the same "narrow cause minted by a
#: reclassifier" shape :data:`CAUSE_CEILING_BLOCKED_MERGEABLE` documents.
CAUSE_TEST_FAILED = "test-failed"

#: The same evidence, on a row whose drive-queue entry has ALSO already
#: given up on the #2972 fix-round ceiling (`coord.drive_queue.
#: fix_round_ceiling_blocked_for_issue`) — distinguished from
#: :data:`CAUSE_TEST_FAILED` because only this cause ever reaches
#: `coord.board_doctor_policy._investigate`'s ceiling-bypass branch
#: (`_fixit_rebudget_eligible`); a plain :data:`CAUSE_TEST_FAILED` row
#: still has fix-round budget left, so the ordinary investigate dispatch
#: needs no bypass at all.
CAUSE_TEST_FAILED_AT_CEILING = "test-failed-at-ceiling"

#: A fix-round-ceiling row (same `fix_round_ceiling_blocked_for_issue` gate
#: as :data:`CAUSE_CEILING_BLOCKED_MERGEABLE`) whose only red is a #3182
#: fan-out leg that timed out at a low host load — `coord.smoke.
#: finalize_smoke_fanout` already parks that shape at `test_state=
#: "skipped"` (#4301) once it has spent its one low-load-timeout retry,
#: never `"failed"`, so it never actually spends a fix round on a branch
#: with nothing to fix; this cause exists for the row whose ceiling-block
#: predates that `skipped` write reaching it (a sweep that ran between the
#: retry and the second timeout), or whose stored cause this sweep has not
#: yet refreshed from it. It can never match a row from BEFORE #4301
#: shipped — those recorded `test_state="failed"` with no #4301 marker at
#: all, a shape :func:`coord.smoke.smoke_timeout_green_cause` does not
#: recognize. Minted only by :func:`_reclassify_smoke_timeout_green`, mirroring
#: :data:`CAUSE_CEILING_BLOCKED_MERGEABLE`'s own "a narrow reclassifier,
#: never the first pass" shape (see that constant's own docstring just
#: above): seen twice in one night (quadraui#3193/PR#3219,
#: quadraui#3227/PR#3230), each blocking every downstream quadraui row
#: behind an `alert-skipped` the board doctor otherwise never acted on.
CAUSE_SMOKE_TIMEOUT_GREEN = "smoke-timeout-green"

#: How long a row may sit with a live, dispatchable `next_action` and no leg
#: in flight before this sweep acts on it (#4045) — a much tighter floor
#: than :attr:`coord.config.BoardDoctorConfig.no_progress_minutes`'s
#: hour-scale default: `coord.entry_truth.reconcile_entry` is a sharp,
#: direct read of "what should happen next", not the coarser no-progress
#: shapes that threshold also gates.
NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS = 20 * 60.0

#: Live `gh`/gate probes :func:`next_action_unperformed_rows` may spend per
#: sweep — the same cost-containment :data:`_NO_PROGRESS_PROBE_CAP` applies
#: to its own walk, for the identical reason: fanning out one
#: `reconcile_entry` call per aged-out row all at once is the synchronized-
#: poll shape #3536/#3888 already had to guard against elsewhere in this
#: module.
_NEXT_ACTION_UNPERFORMED_PROBE_CAP = 25


def next_action_unperformed_rows(
    entries: Sequence[Any],
    *,
    covered_keys: Collection[str],
    truth_of: Callable[[Any], "EntryTruth | None"],
    board_view: Any = None,
    stale_after_seconds: float = NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS,
    probe_cap: int = _NEXT_ACTION_UNPERFORMED_PROBE_CAP,
    now: float | None = None,
    truth_cache: "dict[str, EntryTruth | None] | None" = None,
) -> list[StuckRow]:
    """One :class:`StuckRow` per row whose live gates already name a
    dispatchable ``next_action`` that nothing has performed (#4045).

    *truth_of* is the ONE live read this classifier trusts — production
    wiring binds it to `coord.queue_diagnose.live_entry_truth` against the
    real board/config/``gh_ops``; a test can inject a canned
    :class:`~coord.entry_truth.EntryTruth` directly, never paying for a real
    `gh` round trip. Its exceptions are caught here (a probe failure must
    never crash the sweep, the same posture :func:`no_progress_rows` takes
    for its own probe) and a ``None`` return (no probe asked, or one that
    failed) reads as "nothing to say", never "nothing to do".

    Eligible rows: every *entries* row not already in *covered_keys*
    (another pass already explained it) and not in a terminal
    (:data:`coord.drive_queue.STATE_DONE_LIKE`) state. A ``waiting`` row is
    additionally required to have EVERY ``after=`` pre-req already landed —
    the same board-level check :func:`_no_progress_shape`'s own ``waiting``
    branch makes, via *board_view*. This is the one case this cause can
    collide with :data:`CAUSE_STRANDED_PREREQ_BLOCKED`'s own classification
    of the SAME row (a stale, textual "waiting on X (open, not queued)"
    reading that live reality has already moved past) and this cause must
    win it — see :func:`_collect_rows_with_board`'s own ordering, which runs
    this pass strictly before :func:`stranded_prereq_rows`. *board_view*
    being unavailable (the caller's own live-board-view read failed, or
    nothing was supplied) fails CLOSED for a ``waiting`` row specifically —
    never promoted without a confirmed "every pre-req landed" reading —
    while every other state is unaffected by it.

    Age uses the SAME :func:`_no_progress_age_seconds` anchor every other
    no-progress shape in this module reads (``launched_at`` for ``running``,
    ``reason_at`` otherwise) — one "how long has this sat here" clock, never
    a second one this cause invents for itself.

    Only :data:`~coord.entry_truth.NEXT_ACTION_DISPATCH_REVIEW`/
    :data:`~coord.entry_truth.NEXT_ACTION_MERGE`/:data:`~coord.entry_truth.
    NEXT_ACTION_MARK_DONE`/:data:`~coord.entry_truth.
    NEXT_ACTION_DISPATCH_CI_FIX` are "dispatchable" here.
    :data:`~coord.entry_truth.NEXT_ACTION_CONFLICT_FIX` is deliberately
    excluded: it already has its own dedicated detection/dispatch path in
    this module (`queue_diagnose.CAUSE_MERGE_CONFLICT`,
    :data:`CAUSE_CONFLICT_FIX_HEAD_UNMOVED`). :data:`~coord.entry_truth.
    NEXT_ACTION_DISPATCH_CI_FIX` (#4290) is covered by
    `coord.board_doctor_policy._perform_next_action_unperformed`'s own
    ``dispatch_ci_fix`` branch — a plain CI rerun for an infra-triaged
    failure, or an ordinary fix-it leg (gated by the #2972/#3454 fix-round
    ceiling) for a substantive one — distinct from `queue_diagnose.
    CAUSE_CI_RED`'s own investigate-tier remedy, which only ever reaches a
    row the merge queue has ALREADY classified `CAUSE_CI_RED` on (and which
    `covered_keys` therefore already excludes from this cause entirely).
    :data:`~coord.entry_truth.NEXT_ACTION_DISPATCH_TEST` is ALSO excluded,
    for a sharper reason than :data:`NEXT_ACTION_CONFLICT_FIX`'s: `reconcile_entry`'s
    ``latest_worker_status`` check (what makes a leg genuinely in flight
    read as :data:`~coord.entry_truth.NEXT_ACTION_WAIT` instead of
    dispatchable) comes from `coord.gates.gate_columns_for_issue`, which
    is scoped to `coord.models.WORK_LIKE_TYPES` — a `smoke` leg in flight
    is invisible to it. The restage this action would otherwise trigger
    (`coord.board_doctor_permissions.sweep_restage` with ``stage="test"``,
    i.e. `sweep_smoke_requeue`) clears a `test_state="running"` marker
    unconditionally, with none of the liveness check
    `coord.merge_queue._abandoned_running_marker`/
    `RUNNING_MARKER_STALE_AFTER` requires before treating that SAME marker
    as abandoned elsewhere in this codebase — so without this exclusion, a
    row whose smoke leg is still genuinely running would read as stale
    here well before an hour, get its in-flight marker wiped, and get a
    SECOND smoke leg dispatched on top of the first. No safe-tier
    mechanical primitive exists yet that reuses that liveness check FROM
    this cause — adding one is follow-up work, not a silent extension of
    this one.
    :data:`~coord.entry_truth.NEXT_ACTION_ESCALATE`/:data:`~coord.
    entry_truth.NEXT_ACTION_WAIT`/:data:`~coord.entry_truth.
    NEXT_ACTION_UNKNOWN` all mean either "a human already owns this" or "a
    WORK_LIKE_TYPES leg is in flight" (`reconcile_entry`'s own worker-status
    check resolves to ``WAIT`` whenever one of THOSE is, so it is never read
    as dispatchable here) — never this cause's concern. A `review` leg in
    flight is likewise invisible to that check, but the surviving
    ``dispatch_review`` action is still safe against it: the primitive it
    reaches (`coord.review.dispatch_review`/
    `dispatch_scoped_reviews_for_queue`, via `sweep_restage`'s own
    ``stage="review"`` branch) refuses outright when a review is already in
    flight for the same work — the #4002 per-item gate every OTHER review
    dispatch path already goes through, not a check this cause invents.

    *truth_cache* (#4351), when supplied, is populated with every
    :class:`~coord.entry_truth.EntryTruth` this call actually reads live
    (keyed by *entry.key*, including a ``None`` result) — regardless of
    whether that truth's ``next_action`` turns out dispatchable. This is
    the ONE live `coord.entry_truth.reconcile_entry` read any row gets per
    sweep tick; :func:`escalate_pr_closed_rows` reuses it rather than
    probing the same row a second time for a different cause.
    """
    from coord.drive_queue import STATE_DONE_LIKE, STATE_WAITING  # noqa: PLC0415
    from coord.entry_truth import (  # noqa: PLC0415
        NEXT_ACTION_DISPATCH_CI_FIX,
        NEXT_ACTION_DISPATCH_REVIEW,
        NEXT_ACTION_MARK_DONE,
        NEXT_ACTION_MERGE,
    )

    dispatchable = frozenset(
        {
            NEXT_ACTION_DISPATCH_REVIEW,
            NEXT_ACTION_MERGE,
            NEXT_ACTION_MARK_DONE,
            NEXT_ACTION_DISPATCH_CI_FIX,
        }
    )
    stamp = _utcnow().timestamp() if now is None else now
    dep_states = {e.key: e.state for e in entries}

    def _after_prereqs_landed(entry: Any) -> bool:
        if board_view is None:
            return False
        facts_of = board_view.facts
        for dep in entry.after:
            facts = facts_of(dep)
            if facts.landed or (facts.already_done and not facts.reopened):
                continue
            if dep_states.get(dep) in STATE_DONE_LIKE:
                continue
            return False
        return True

    rows: list[StuckRow] = []
    probes_spent = 0
    for entry in entries:
        if entry.key in covered_keys:
            continue
        if entry.state in STATE_DONE_LIKE:
            continue
        if entry.state == STATE_WAITING and not _after_prereqs_landed(entry):
            continue
        age = _no_progress_age_seconds(entry, now=stamp)
        if age is None or age < stale_after_seconds:
            continue
        if probes_spent >= probe_cap:
            continue
        probes_spent += 1
        try:
            truth = truth_of(entry)
        except Exception:  # noqa: BLE001 — a probe failure must never crash the sweep
            _log.debug(
                "board-doctor: next-action-unperformed probe failed for %s",
                entry.key, exc_info=True,
            )
            continue
        if truth_cache is not None:
            truth_cache[entry.key] = truth
        if truth is None or truth.next_action not in dispatchable:
            continue
        rows.append(
            StuckRow(
                queue="drive-queue",
                key=entry.key,
                state=entry.state,
                cause=CAUSE_NEXT_ACTION_UNPERFORMED,
                confidence=queue_diagnose.CONFIDENCE_HIGH,
                evidence=(
                    f"coord.entry_truth: live gates read "
                    f"next_action={truth.next_action!r} "
                    f"({truth.next_action_reason}) for over {age / 60.0:g}m "
                    "with no leg in flight — nothing has performed it",
                ),
                fresh=True,
            )
        )
    return rows


# ── Escalate: PR closed without merging (#4351) ─────────────────────────────
#
# `coord.entry_truth.reconcile_entry` already derives this exact shape —
# review, test, and every other registry gate confirmed satisfied, yet the
# branch's own PR was positively confirmed CLOSED without merging — as
# `next_action=escalate` (`EntryTruth.pr_state == "closed"`, reached in
# `_derive_next_action` only once every gate ahead of it already passed).
# Nothing surfaced that proactively before this: finding it required an
# operator to manually cross-reference `coord gates <repo> <issue>` against
# a `gh pr list --head <branch> --state all` round trip. vimcode#1810 sat in
# exactly this state for an unknown period, noticed only because an operator
# happened to run `coord gates` directly.

#: The one cause :func:`escalate_pr_closed_rows` and
#: :func:`_reclassify_pr_closed_rows` ever mint.
CAUSE_PR_CLOSED_WITHOUT_MERGING = "pr-closed-without-merging"


def escalate_pr_closed_rows(
    entries: Sequence[Any],
    *,
    covered_keys: Collection[str],
    truth_cache: Mapping[str, "EntryTruth | None"],
) -> list[StuckRow]:
    """One :class:`StuckRow` per row whose live gates confirm review, test,
    and every other registry gate already satisfied, yet the branch's own
    PR was positively confirmed CLOSED without merging — the "approved +
    tested, no open PR" shape `coord gates` already names as
    `next_action=escalate ("PR closed without merging")` but nothing else
    surfaced on its own.

    Reads only from *truth_cache* — the SAME :class:`~coord.entry_truth.
    EntryTruth` objects :func:`next_action_unperformed_rows` already read
    live THIS tick (via its own *truth_cache* parameter) — never calls
    `coord.queue_diagnose.live_entry_truth` itself, so this adds zero
    additional `gh` probes beyond what that pass already spent (one live
    `reconcile_entry` read per row per tick). A row
    :func:`next_action_unperformed_rows` did not get around to probing this
    tick is simply absent from *truth_cache* and skipped here too — for two
    different reasons that resolve differently. Outside that pass's own
    age-threshold/probe-cap eligibility (it walks `entries` in a fixed
    order with a fixed cap and no rotation) is genuinely "not yet" and
    narrows on a later tick only if this sweep's row count drops enough to
    clear the cap before that row's turn. Already present in that pass's
    `covered_keys` — an earlier pass in `_collect_rows_with_board` claimed
    the row first, typically `no_progress_rows` once the row ages past
    `board_doctor.no_progress_minutes` — is permanent: this classifier
    never sees that key again on any later tick. That second case is what
    :func:`_reclassify_pr_closed_rows` exists to recover, by re-probing a
    row directly off its ALREADY-assigned `queue_diagnose.CAUSE_PR_CLOSED`
    cause instead of *truth_cache*.

    Checks :attr:`~coord.entry_truth.EntryTruth.pr_state` directly
    (``"closed"``) together with ``next_action == NEXT_ACTION_ESCALATE``,
    rather than string-matching :attr:`~coord.entry_truth.EntryTruth.
    next_action_reason` — the live FACTS, not their current wording, so a
    future rewording of that reason text (#4349/#4350) can never silently
    stop this cause from firing.
    """
    from coord.entry_truth import NEXT_ACTION_ESCALATE  # noqa: PLC0415

    rows: list[StuckRow] = []
    for entry in entries:
        if entry.key in covered_keys:
            continue
        truth = truth_cache.get(entry.key)
        if truth is None:
            continue
        if truth.next_action != NEXT_ACTION_ESCALATE or truth.pr_state != "closed":
            continue
        rows.append(
            StuckRow(
                queue="drive-queue",
                key=entry.key,
                state=entry.state,
                cause=CAUSE_PR_CLOSED_WITHOUT_MERGING,
                confidence=queue_diagnose.CONFIDENCE_HIGH,
                evidence=(
                    "coord.entry_truth: live gates read review+test+other "
                    "gates satisfied, but the branch's own PR was "
                    f"confirmed CLOSED without merging ({truth.next_action_reason}) "
                    "— approved + tested work with no open PR, invisible "
                    "until an operator ran `coord gates` directly",
                ),
                fresh=True,
            )
        )
    return rows


#: Live `coord.entry_truth.reconcile_entry` probes :func:`_reclassify_pr_
#: closed_rows` may spend per sweep tick, re-probing only rows ALREADY
#: wearing `queue_diagnose.CAUSE_PR_CLOSED` — the same cost-containment
#: posture :data:`_NEXT_ACTION_UNPERFORMED_PROBE_CAP` applies to its own
#: walk, even though in practice this subset is tiny: a `pr-closed` row is
#: already a rare, single-incident shape.
_PR_CLOSED_REFRESH_PROBE_CAP = 25


def _reclassify_pr_closed_rows(
    rows: list[StuckRow],
    entries_by_key: Mapping[str, Any],
    *,
    truth_of: Callable[[Any], "EntryTruth | None"],
    probe_cap: int = _PR_CLOSED_REFRESH_PROBE_CAP,
) -> list[StuckRow]:
    """Upgrade an already-covered `queue_diagnose.CAUSE_PR_CLOSED` row to
    the sharper :data:`CAUSE_PR_CLOSED_WITHOUT_MERGING` once its live
    `EntryTruth` confirms every other gate already passed.

    :func:`escalate_pr_closed_rows` only ever sees a row
    :func:`next_action_unperformed_rows` probed and cached THIS SAME
    tick — which only happens for a row not already in that pass's own
    `covered_keys`. A `running` row whose leg has already finished, or a
    `blocked` row with an open `block_log` episode, that is sitting past
    :attr:`coord.config.BoardDoctorConfig.no_progress_minutes` has
    typically already been claimed by an EARLIER pass in
    :func:`_collect_rows_with_board` — the episode walk,
    :func:`merge_queue_rows`, or :func:`no_progress_rows` — and labelled
    the coarser `queue_diagnose.CAUSE_PR_CLOSED` by the time
    `next_action_unperformed_rows` would otherwise reach it, so that row
    never enters `truth_cache` and :func:`escalate_pr_closed_rows` never
    sees it either. Without this reclassifier, the sharper cause (and the
    `coord status` block that filters on it) only ever appears in the
    narrow window before `no_progress_minutes` claims the row, then
    silently reverts to the generic `pr-closed` label for as long as the
    row stays stuck.

    Runs over the FULL row list, strictly AFTER every claiming pass above
    it, and re-probes ONLY the narrow subset of rows already wearing
    `queue_diagnose.CAUSE_PR_CLOSED` — never the whole queue, and never a
    row any other cause already explains. *probe_cap* bounds how many of
    those get a fresh live read in one sweep tick, the same
    cost-containment posture every other probe-spending pass in this
    module takes; a row past the cap, or whose probe fails or does not
    confirm every other gate passed, keeps its existing `pr-closed` row
    unchanged (eligible for another look next tick).

    A row this upgrades is marked :attr:`StuckRow.fresh` (this sweep just
    confirmed it live) and keeps its `queue`/`key`/`state` untouched — only
    `cause`/`confidence`/`evidence`/`fresh` change, via
    `dataclasses.replace`.
    """
    from coord.entry_truth import NEXT_ACTION_ESCALATE  # noqa: PLC0415

    out: list[StuckRow] = []
    probes_spent = 0
    for row in rows:
        if row.cause != queue_diagnose.CAUSE_PR_CLOSED:
            out.append(row)
            continue
        entry = entries_by_key.get(row.key)
        if entry is None or probes_spent >= probe_cap:
            out.append(row)
            continue
        probes_spent += 1
        try:
            truth = truth_of(entry)
        except Exception:  # noqa: BLE001 — a refresh must never crash the sweep
            _log.debug(
                "board-doctor: pr-closed-without-merging refresh probe "
                "failed for %s", row.key, exc_info=True,
            )
            out.append(row)
            continue
        if (
            truth is None
            or truth.next_action != NEXT_ACTION_ESCALATE
            or truth.pr_state != "closed"
        ):
            out.append(row)
            continue
        out.append(
            replace(
                row,
                cause=CAUSE_PR_CLOSED_WITHOUT_MERGING,
                confidence=queue_diagnose.CONFIDENCE_HIGH,
                evidence=(
                    "coord.entry_truth: live gates read review+test+other "
                    "gates satisfied, but the branch's own PR was "
                    f"confirmed CLOSED without merging ({truth.next_action_reason}) "
                    "— approved + tested work with no open PR, invisible "
                    "until an operator ran `coord gates` directly",
                ),
                fresh=True,
            )
        )
    return out


# ── Merged-partial follow-through (#3945) ───────────────────────────────────
#
# The disposition itself — plan-leg prompt/parse/validate, write/record
# orchestration — is :mod:`coord.board_doctor_followthrough` (#3879). What
# was missing: nobody called it. This section is the production wiring —
# a THIRD `StuckRow` source alongside :func:`drive_queue_rows`/
# :func:`merge_queue_rows`, and the impure seams (a real plan leg dispatched
# through the agent, a real GitHub-backed writer) that feed
# :func:`coord.board_doctor_followthrough.run_followthrough`.
#
# Deliberately NOT routed through :func:`sweep`'s own tier/auto_dispatchers/
# convergence loop: that machinery exists to retry a cause across sweeps
# with backoff, which is the wrong shape for "file the follow-ups and close
# the issue, once" — :func:`run_followthrough_sweep` is a separate pass
# :func:`run_sweep` runs alongside it, not a cause registered in
# :mod:`coord.board_doctor_policy`'s allowlist.

#: The one cause :func:`merged_partial_rows` ever mints — mirrors
#: :data:`coord.drive_queue.STATE_MERGED_PARTIAL` (the drive-queue STATE,
#: not a `queue_diagnose` cause: no block_log episode or merge-queue entry
#: is involved, so there is nothing for that classifier to diagnose).
CAUSE_MERGED_PARTIAL = "merged-partial"

#: The one cause :func:`branch_merged_guard_rows` ever mints (#4038) — an
#: OPEN drive-queue row the #3376 structural dispatch-liveness gate refused
#: permanently because one of the issue's own ``issue-{N}-*`` branches
#: already merged (`coord.dispatch_liveness.
#: is_branch_merged_guard_refusal_reason`). Distinct from
#: :data:`CAUSE_MERGED_PARTIAL`: that row's worker actually ran and
#: declared ``ISSUE_RESOLUTION: partial``; THIS row's worker never ran at
#: all — the guard refused the dispatch before any assignment existed —
#: so there is no PR, review, or diff to build a plan leg prompt from,
#: only the issue's own body.
CAUSE_BRANCH_MERGED_GUARD = "branch-merged-guard"

#: :func:`run_refile_sweep`'s own action (#4061) for a ``branch-merged-
#: guard`` row whose LIVE recheck (`coord.claim.any_matching_branch_merged`
#: — the same predicate the #3376 guard itself consults, re-asked rather
#: than re-derived, #2096) no longer reports the branch merged. The stored
#: ``last_reason`` that minted :data:`CAUSE_BRANCH_MERGED_GUARD` can be
#: stale: it only proves the guard refused dispatch THEN, off whatever
#: "merged" meant at the time — and before #4061, bare `ahead_by == 0`
#: ancestry (a branch cut from the base's tip and never advanced — a
#: premise refusal, a `needs-decomposition` exit, an advisory audit) read
#: identically to a real landed branch. Nothing had actually landed for
#: this row, so refiling a replacement issue would be wrong (there is
#: nothing left on the original to split off) — this requeues the
#: ORIGINAL issue instead (quadraui#2539).
ACTION_BRANCH_MERGED_GUARD_FALSE_POSITIVE_REQUEUED = (
    "branch-merged-guard-false-positive-requeued"
)

#: Sibling of the above for when the live recheck says "not merged" but the
#: mechanical requeue itself did not land (a transient `gh`/DB failure, a
#: gate mid-flight) — the row is left exactly where it was, for the next
#: sweep or an operator to retry, rather than silently reporting success.
ACTION_BRANCH_MERGED_GUARD_FALSE_POSITIVE_REQUEUE_FAILED = (
    "branch-merged-guard-false-positive-requeue-failed"
)

#: How long :func:`dispatch_plan_leg` waits for the follow-through's
#: read-only plan leg to finish before giving up. A `claude -p` session
#: grepping one repo, not a build — generous but still bounded, so a hung
#: leg frees this sweep instead of blocking it indefinitely.
PLAN_LEG_TIMEOUT_SECONDS = 20 * 60.0
PLAN_LEG_POLL_INTERVAL_SECONDS = 15.0

#: `/status` values :func:`dispatch_plan_leg` treats as "the leg is done
#: trying" — the SAME terminal set as every other assignment
#: (:data:`coord.dao.TERMINAL_STATUSES`), never a second, divergent copy
#: (that contract applies to any status a plan leg can reach too, so
#: minting a plan-leg-only subset risks missing a real one, e.g. an
#: operator `coord stop` landing `"cancelled"` or a `"needs_decomposition"`
#: verdict — both of which this bound polling loop must still recognise
#: as "stop waiting").
_PLAN_LEG_TERMINAL_STATUSES = _ASSIGNMENT_TERMINAL_STATUSES


def _done_rows_live_as_merged_partial(
    entries: Sequence[Any], board_view: Any,
) -> list[Any]:
    """Re-derive every ``done`` drive-queue row's live landed state via
    :func:`coord.drive_queue._merge_landed_state` (#4430) and return a
    corrected (:func:`dataclasses.replace`) copy of each one this finds
    actually ``merged-partial`` — the drive-queue row was written `done`
    before the merge's `ISSUE_RESOLUTION: partial` verdict caught up (the
    `#3863` race), or by any other cause predating that fix.

    `_merge_landed_state` is the SAME function :func:`coord.drive_queue.
    plan_tick`'s own `#3863` self-heal loop calls — until now, that loop
    was the only place a row already written wrong this way ever got
    re-checked, so a row whose `coord drive-queue tick` happened to lag
    (an outage, a disabled timer) stayed invisible to this sweep's
    `merged-partial` followthrough no matter how many times it ran
    (#4430). Routed through `_merge_landed_state` rather than re-deciding
    `merged-partial` vs `done` inline, same discipline the #3863 call
    site's own comment documents: one question, one answer (#2096).

    Never writes the correction back to the stored drive-queue row —
    :func:`collect_rows` is a pure, read-only walk (#3758); only
    `plan_tick`'s own `#3863` pass persists it. Logs a warning for every
    row this finds so the gap is operator-visible even on a sweep that,
    for whatever reason, never gets to dispatch a followthrough leg for
    it.
    """
    from coord.drive_queue import STATE_DONE, _merge_landed_state  # noqa: PLC0415

    healed: list[Any] = []
    for entry in entries:
        if entry.state != STATE_DONE:
            continue
        facts = board_view.facts(entry.key)
        state, witness = _merge_landed_state(facts)
        if state == entry.state:
            continue
        _log.warning(
            "board-doctor: %s is tagged done but its live merge/issue "
            "state reads %s (%s) — self-healing for this sweep's "
            "merged-partial followthrough (#4430); the stored drive-queue "
            "row stays done until `coord drive-queue tick`'s own #3863 "
            "pass corrects it",
            entry.key, state, witness,
        )
        reason = f"done ({witness}) — corrected from a stale `done` row (#3863)"
        healed.append(replace(entry, state=state, last_reason=reason))
    return healed


def merged_partial_rows(entries: Sequence[Any]) -> list[StuckRow]:
    """One :class:`StuckRow` per drive-queue row in
    :data:`coord.drive_queue.STATE_MERGED_PARTIAL` (#3945) — the feed
    :func:`run_followthrough_sweep` resolves.

    Pure, like every other row source in this module: whether the issue is
    STILL open (a human, or an earlier follow-through pass, may already
    have closed it) is checked live, right before a plan leg would be
    dispatched (:func:`run_followthrough_sweep`), not here — mirrors
    :func:`merge_queue_rows`'s own split between "which rows" (cheap,
    already-fetched evidence) and "what to do about them" (impure).
    """
    from coord.drive_queue import STATE_MERGED_PARTIAL  # noqa: PLC0415

    rows: list[StuckRow] = []
    for entry in entries:
        if entry.state != STATE_MERGED_PARTIAL:
            continue
        evidence = (f"drive_queue.state={entry.state}",)
        if entry.last_reason:
            evidence += (f"last_reason={entry.last_reason}",)
        rows.append(
            StuckRow(
                queue="drive-queue",
                key=entry.key,
                state=entry.state,
                cause=CAUSE_MERGED_PARTIAL,
                confidence=queue_diagnose.CONFIDENCE_HIGH,
                evidence=evidence,
                fresh=True,
            )
        )
    return rows


def branch_merged_guard_rows(entries: Sequence[Any]) -> list[StuckRow]:
    """One :class:`StuckRow` per `blocked` drive-queue row the #3376 guard
    refused permanently because its own branch already merged (#4038) —
    the feed :func:`run_refile_sweep` resolves.

    Pure, like :func:`merged_partial_rows`: whether the issue is STILL open
    is checked live, right before anything is dispatched
    (:func:`run_refile_sweep`), not here. Marker-based
    (`coord.dispatch_liveness.is_branch_merged_guard_refusal_reason`), the
    SAME recognition :func:`coord.drive_queue._reconcile_running` already
    uses to route this one `(#1844)`-shaped refusal to `blocked` rather
    than treat it as a transient death — one question ("is this row stuck
    on the #3376 branch-merged guard specifically"), one answer (#2096).
    """
    from coord.dispatch_liveness import (  # noqa: PLC0415
        is_branch_merged_guard_refusal_reason,
    )
    from coord.drive_queue import STATE_BLOCKED  # noqa: PLC0415

    rows: list[StuckRow] = []
    for entry in entries:
        if entry.state != STATE_BLOCKED:
            continue
        if not is_branch_merged_guard_refusal_reason(entry.last_reason):
            continue
        evidence = (f"drive_queue.state={entry.state}",)
        if entry.last_reason:
            evidence += (f"last_reason={entry.last_reason}",)
        rows.append(
            StuckRow(
                queue="drive-queue",
                key=entry.key,
                state=entry.state,
                cause=CAUSE_BRANCH_MERGED_GUARD,
                confidence=queue_diagnose.CONFIDENCE_HIGH,
                evidence=evidence,
                fresh=True,
            )
        )
    return rows


# ── Merged-partial dependent holds (#4177) ──────────────────────────────────
#
# #3945's follow-through files the remainder issue for a `merged-partial`
# row and closes the original. Until that lands, the issue's own `after=`
# edge is a lie: the dependent's declared prerequisite merged, but the work
# the dependent actually needs (the symbol/field the partial merge skipped)
# still does not exist. `coord.drive_queue._resolve_prereqs` is the actual
# dispatch gate and already refuses to treat a still-open `merged-partial`
# dep as satisfying the edge — this module's own pass below is the repair/
# release layer on top of that: it makes an already-waiting hold visible
# as a `blocked` row with a reason an operator can read, and records the
# audit trail `_resolve_prereqs`'s own cheap, no-I/O check has no room to
# write. quadraui#2985 cost $31.66 in fix rounds plus #2991/#2992 to close
# for exactly this gap.
#
# See :mod:`coord.queue_diagnose`'s own "merged-partial dependent holds"
# section for the marker vocabulary this writes/recognises, and
# :data:`coord.drive_queue._PERMANENT_BLOCK_MARKERS`'s `(#4177)` entry for
# why a held row survives the tick's own `blocked`-row reconcilers.

#: Audit-log ``category``/``event_type`` vocabulary for
#: :func:`sweep_merged_partial_dependent_holds` — same shape as
#: :mod:`coord.overlap_predict`'s own ``AUDIT_CATEGORY``/
#: ``EVENT_PREDICTED_DROPPED`` pair, reused by :func:`record_predicted_
#: after_drop` above.
AUDIT_CATEGORY_PARTIAL_REMAINDER_HOLD = "partial_remainder_hold"
EVENT_PARTIAL_REMAINDER_HELD = "partial_remainder_held"
EVENT_PARTIAL_REMAINDER_RELEASED = "partial_remainder_released"


def merged_partial_dependent_holds(
    entries: Sequence[Any],
    *,
    config: Any = None,
    issue_open: Callable[[str, int], bool] | None = None,
    hold: Callable[[Any, str], None] | None = None,
    release: Callable[[Any], None] | None = None,
    record: Callable[[Any, str, tuple[str, ...]], None] | None = None,
    is_ordering_only_after: Callable[[str, int, str], bool] | None = None,
    is_remainder_upstream_parked: Callable[[str, int], bool] | None = None,
    remainder_upstream_park_ref: Callable[[str, int], str | None] | None = None,
) -> list[str]:
    """Hold every ``waiting`` dependent of an unresolved ``merged-partial``
    prerequisite, and release every entry THIS function previously held
    once none of its named prerequisites are unresolved any more (#4177).

    An ``after=`` dep is unresolved when its own queue row still reads
    :data:`~coord.drive_queue.STATE_MERGED_PARTIAL` AND its issue is NOT
    positively confirmed closed (*issue_open*, defaulting to
    :func:`_dep_issue_still_unresolved`). Release is the PERMISSIVE
    direction here — it resumes dispatch into the exact gap this hold
    exists to prevent — so unlike most of this module's own
    fail-closed-on-uncertainty defaults (e.g. :func:`predicted_after_
    target_drop_reason`'s, which keeps a conservative edge on an uncertain
    read), an unreadable ``gh`` response must read as "still unresolved",
    not "resolved": only a positive ``"closed"`` reading releases. A dep
    absent from *entries* entirely (dequeued by an operator, or by some
    other sweep) is treated as resolved rather than held forever on a row
    that no longer exists — the same posture :func:`drop_stale_predicted_
    after_edges` takes for a dequeued target; that is the one place this
    stays permissive, since there the row itself is gone, not merely
    unreadable. Once the dep's issue closes — by the follow-through filing
    the remainder, or by a human resolving it some other way — the hold
    releases regardless of which path closed it; this never re-derives
    *why* it closed, only *whether* it did.

    Only a :data:`~coord.drive_queue.STATE_WAITING` entry is ever newly
    held — an entry already ``running``/``done``-like is left alone, same
    as every other additive pass here never touches a row outside its own
    shape. Only an entry THIS module's own marker put into
    :data:`~coord.drive_queue.STATE_BLOCKED`
    (:func:`coord.queue_diagnose.is_partial_remainder_hold_reason`) is ever
    released — a row `blocked` for an unrelated reason is never touched,
    the same discipline :func:`coord.drive_queue._reconcile_blocked_after`
    applies to its own marker.

    *is_ordering_only_after*/*is_remainder_upstream_parked* (#4268) are the
    identical injectable seams :func:`coord.drive_queue._resolve_prereqs`
    takes, defaulting to the same real implementations
    (:func:`~coord.drive_queue.is_ordering_only_after_edge`/
    :func:`~coord.drive_queue.is_merged_partial_remainder_upstream_parked`)
    — #2096's "one question, one answer". *remainder_upstream_park_ref*
    (#4450) is the matching seam for :func:`~coord.drive_queue.
    merged_partial_remainder_upstream_park_ref`, read for every dep that
    STAYS held (including a hard, non-order-only edge) purely to name the
    parked ref and the ``--order-only`` remedy in the hold reason
    (:func:`coord.queue_diagnose.partial_remainder_hold_reason`'s own
    *parked_refs*) — never consulted for the hold/release decision itself,
    which stays exactly *is_remainder_upstream_parked*'s boolean. A dep
    whose own issue is still
    open normally keeps a dependent held; this is the one exception: an
    edge that is purely ordering (predicted, #2247, or declared
    ``--order-only``, #4263) needs nothing from the dep's remainder beyond
    the code the merge already put on the default branch, so once that
    remainder is durably parked as an upstream tracker it no longer has
    anything left to wait for — this is what lets an ALREADY-held entry
    release on the very next sweep, with no operator remove+add, instead
    of staying held forever behind a remainder that will never close its
    own issue. A plain operator/epic declared edge is unaffected and
    keeps waiting for the dep's issue to actually close.

    Since #4457, a dep only reads parked here during the MIGRATION window
    for a row a sweep recorded before that rework — `run_followthrough`
    no longer leaves a `BLOCKED_ON_UPSTREAM` remainder's own issue open
    forever; it closes it and files the remainder as its own follow-up,
    same as any other remainder, on the very next sweep that reaches the
    row. This order-only exception is not deleted because that migration
    window still needs it, but a dep found parked here is expected to
    resolve on its own shortly, not persist indefinitely.

    *hold* is called once per newly-held entry with the
    :func:`coord.queue_diagnose.partial_remainder_hold_reason` text
    (``coord.state.update_drive_queue_entry(..., state=STATE_BLOCKED,
    last_reason=...)`` in production); *release* is called once per
    released entry with no arguments but the entry itself (resets it to
    ``waiting``); *record* is called for both, with the action
    (``"held"``/``"released"``) and the dep keys involved, so the event
    lands in the durable audit log as well as on the row itself
    (:func:`sweep_merged_partial_dependent_holds`). All three default to
    ``None``, which computes the hold/release set without writing or
    recording anything — a dry run, or a test asserting only on the
    returned notes.

    Returns one note per entry held or released, in entry order, mirroring
    :func:`drop_stale_predicted_after_edges`'s own return shape.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_BLOCKED,
        STATE_MERGED_PARTIAL,
        STATE_WAITING,
        is_merged_partial_remainder_upstream_parked,
        is_ordering_only_after_edge,
        merged_partial_remainder_upstream_park_ref,
    )
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

    entries_by_key = {e.key: e for e in entries}
    opener = issue_open or _dep_issue_still_unresolved
    ordering_checker = is_ordering_only_after or is_ordering_only_after_edge
    parked_checker = (
        is_remainder_upstream_parked or is_merged_partial_remainder_upstream_parked
    )
    ref_getter = (
        remainder_upstream_park_ref or merged_partial_remainder_upstream_park_ref
    )
    notes: list[str] = []

    def _dep_park_ref(dep_key: str) -> str | None:
        """The upstream ref to name in the hold reason for *dep_key* (#4450):
        ``None`` when *dep_key* does not read as upstream-parked, the
        recorded ref when it does, or ``""`` for a park that recorded no
        ref. Read regardless of whether the edge is order-only, since a
        HARD edge that stays held still deserves the parked-upstream text.
        An exception reads as "not parked", the same fail-closed posture
        *ordering_checker*/*parked_checker* take above.
        """
        parsed = _parse_row_key(dep_key)
        if parsed is None:
            return None
        try:
            if not parked_checker(*parsed):
                return None
        except Exception:  # noqa: BLE001 — uncertain reads as not parked
            return None
        try:
            return ref_getter(*parsed) or ""
        except Exception:  # noqa: BLE001 — the ref is cosmetic
            return ""

    def _dep_unresolved(dependent: Any, dep_key: str) -> bool:
        dep_entry = entries_by_key.get(dep_key)
        if dep_entry is None or dep_entry.state != STATE_MERGED_PARTIAL:
            return False
        parsed = _parse_row_key(dep_key)
        if parsed is None:
            return False
        dep_repo, dep_issue = parsed
        try:
            still_open = opener(_github_slug(dep_repo, config), dep_issue)
        except Exception:  # noqa: BLE001 — uncertain reads as unresolved: release
            # is the permissive direction here (it resumes dispatch into the
            # gap this hold exists to prevent), so only a POSITIVE "closed"
            # reading may release — an exception from *opener* itself must
            # hold, the same as `_dep_issue_still_unresolved`'s own default
            # handling of an unreadable `gh` response.
            return True
        if not still_open:
            return False
        # #4268: *dependent*'s own edge to *dep_key* being purely ordering
        # (predicted or declared `--order-only`) AND *dep_key*'s remainder
        # being durably parked on upstream together mean this edge needs
        # nothing further from *dep_key* — see this function's own
        # docstring. An exception from either check is the SAME "uncertain
        # reads as unresolved" posture as *opener*'s own failure above:
        # it must not release on a read it could not actually confirm.
        try:
            if ordering_checker(
                dependent.repo, dependent.issue, dep_key
            ) and parked_checker(dep_repo, dep_issue):
                return False
        except Exception:  # noqa: BLE001 — uncertain reads as unresolved: keep holding
            pass
        return True

    for entry in entries:
        if not entry.after:
            continue
        unresolved = tuple(dep for dep in entry.after if _dep_unresolved(entry, dep))
        if unresolved and entry.state == STATE_WAITING:
            parked_refs = {
                dep: ref for dep in unresolved
                if (ref := _dep_park_ref(dep)) is not None
            }
            reason = queue_diagnose.partial_remainder_hold_reason(
                unresolved, entry_key=entry.key, parked_refs=parked_refs
            )
            if hold is not None:
                hold(entry, reason)
            if record is not None:
                record(entry, "held", unresolved)
            notes.append(f"{entry.key}: held: waiting on {', '.join(unresolved)}")
        elif (
            not unresolved
            and entry.state == STATE_BLOCKED
            and queue_diagnose.is_partial_remainder_hold_reason(entry.last_reason)
        ):
            if release is not None:
                release(entry)
            if record is not None:
                # (#4177 review) symmetric with the "held" record above:
                # name the prerequisite(s) this release concerns, recovered
                # from `entry.after` since nothing tracks which of them was
                # actually named in the original hold reason.
                record(entry, "released", entry.after)
            notes.append(f"{entry.key}: released: merged-partial remainder resolved")
    return notes


def sweep_merged_partial_dependent_holds(
    *, dry_run: bool = False, config: Any = None,
) -> list[str]:
    """Production entry point for :func:`merged_partial_dependent_holds`
    (#4177): read the live drive queue, hold/release every eligible
    dependent, and report what changed.

    *dry_run* computes the hold/release set without writing it back or
    logging an audit event — the same "classify, never mutate" contract
    every other optional pass in :func:`run_sweep` keeps.
    """
    from coord.audit import record_audit  # noqa: PLC0415
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_BLOCKED,
        STATE_WAITING,
        entries_from_rows,
    )
    from coord.state import list_drive_queue, update_drive_queue_entry  # noqa: PLC0415

    entries = entries_from_rows(list_drive_queue())

    def _hold(entry: Any, reason: str) -> None:
        update_drive_queue_entry(
            entry.repo, entry.issue, state=STATE_BLOCKED, last_reason=reason,
        )

    def _release(entry: Any) -> None:
        update_drive_queue_entry(
            entry.repo, entry.issue, state=STATE_WAITING,
            last_reason=(
                "merged-partial prerequisite resolved; resuming dispatch (#4177)"
            ),
        )

    def _record(entry: Any, action: str, dep_keys: tuple[str, ...]) -> None:
        detail = ", ".join(dep_keys)
        try:
            record_audit(
                tier="business",
                category=AUDIT_CATEGORY_PARTIAL_REMAINDER_HOLD,
                event_type=(
                    EVENT_PARTIAL_REMAINDER_HELD if action == "held"
                    else EVENT_PARTIAL_REMAINDER_RELEASED
                ),
                actor="board-doctor",
                summary=(
                    f"{entry.key}: {action}"
                    + (f" ({detail})" if detail else "")
                ),
                repo=entry.repo,
                issue=entry.issue,
                details={"action": action, "after": list(dep_keys)},
            )
        except Exception:  # noqa: BLE001 — recording must never fail the sweep
            # (the row write above already landed) — but a dropped audit
            # record must be OBSERVABLE, not silent: the issue this sweep
            # exists for (#4177) explicitly requires "log an audit event
            # explaining the hold", so losing one with no trace anywhere is
            # itself a defect worth a human's attention, same posture as
            # every other advisory failure path in `run_sweep` below.
            _log.warning(
                "board-doctor: merged-partial dependent hold audit record "
                f"failed for {entry.key} ({action})",
                exc_info=True,
            )

    return merged_partial_dependent_holds(
        entries,
        config=config,
        hold=None if dry_run else _hold,
        release=None if dry_run else _release,
        record=None if dry_run else _record,
    )


def _followthrough_notify(
    repo_name: str, issue_number: int, stage: str, subject: str, body: str,
) -> None:
    """Real alert/page sink for :func:`coord.board_doctor_followthrough.
    run_followthrough` (#3945): routes through
    :func:`coord.board_doctor_policy.write_drive_escalation`, the SAME
    confirmed, skip-aware write every other board-doctor alert/page sink
    uses — one question ("does this issue need a human"), one answer,
    rather than a second notification channel (and a second, divergent
    write path) just for follow-through.
    """
    import click  # noqa: PLC0415

    from coord.board_doctor_policy import write_drive_escalation  # noqa: PLC0415

    outcome = write_drive_escalation(
        repo_name, issue_number, stage=stage, reason=subject,
        gate_readings=body, proposed_command="coord drive-queue sweep",
    )
    if outcome is ALERT_SKIPPED or not outcome:
        click.echo(
            f"warning: board-doctor follow-through alert for "
            f"{repo_name}#{issue_number} was not recorded "
            f"({'a more specific escalation covers this issue' if outcome is ALERT_SKIPPED else 'write unconfirmed'})",
            err=True,
        )


def _github_slug(repo_name: str, config: Any) -> str:
    """The GitHub ``owner/repo`` slug for *repo_name* — never the local
    `coordinator.yml` repo name itself. `coord.github_ops` shells
    `gh ... --repo <slug>` / builds `repos/{slug}/...` REST paths; the two
    names differ for the normal case in this fleet (``claude-coordinator``
    -> ``JDonaghy/code-coordinator``). Mirrors
    :func:`stranded_prereq_guard`'s own ``repo_cfg.github or dep_repo``
    resolution, falling back to *repo_name* only when the repo is not in
    config at all (should not happen in production — ``github:`` is
    required at parse time — but keeps this usable against a minimal test
    double)."""
    repo_cfg = config.repo(repo_name) if hasattr(config, "repo") else None
    return (getattr(repo_cfg, "github", None) or repo_name) if repo_cfg is not None else repo_name


def build_partial_merge(
    repo_name: str, issue_number: int, *, config: Any, board: Board,
) -> board_doctor_followthrough.PartialMerge:
    """Real :class:`~coord.board_doctor_followthrough.PartialMerge` builder
    for a live ``merged-partial`` row (#3945).

    Best-effort on everything the plan leg's prompt treats as optional
    context (epic body, CLAUDE.md) — the plan leg itself has Read/Bash on
    the actual checkout and re-derives the truth from the live code
    regardless; this only has to get it ENOUGH context to know what to
    look for. ``resolution_text`` comes off the board — the originating
    ``work`` assignment's own ``completion_summary`` (the #874 durable
    copy of the worker's final message, the same column
    :mod:`coord.drive_queue`'s own ``merge_resolution`` reads) — never a
    second `gh` round trip for text already on disk. The most recently
    completed matching assignment wins, in case the issue went through
    more than one work leg.

    ``review_findings``/``merged_diff``/``pr_number`` are deliberately
    left unset: resolving the merging PR (and, if approved, its review
    findings) needs the merge-queue's own heavier machinery
    (:func:`coord.merge_queue._issue_resolution_for_entry`'s scan), which
    this production entry point does not have cheaply in hand. The plan
    leg's own Read/Bash access to the live checkout makes this
    non-load-bearing — the prompt already tells it to verify everything
    against the code, not trust supplied context — so the degradation is
    "a slightly thinner prompt", not "an unreliable plan".

    ``epic_candidates`` (#4319) is populated only when the live sub-issue
    relation finds no parent at all: every OPEN, ``epic``-labelled issue
    under the row's own milestone, each with its real body so
    :func:`~coord.board_doctor_followthrough.resolve_parent_epic` can check
    ``## Sub-issues``/``## Work order`` membership before falling back to
    "the milestone's sole tracking epic". Best-effort like the rest of this
    builder — any read failure leaves it empty, same as an unset epic today.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.milestone_order import TRACKING_ISSUE_LABEL  # noqa: PLC0415

    github_repo = _github_slug(repo_name, config)

    issue = github_ops.get_issue(github_repo, issue_number)
    milestone = issue.get("milestone") or {}
    parent = github_ops.get_issue_parent(github_repo, issue_number)
    epic_number = parent.get("number") if parent else None
    epic_body = ""
    if epic_number is not None:
        try:
            epic_body = github_ops.get_issue(github_repo, epic_number).get("body") or ""
        except Exception:  # noqa: BLE001 — epic body is advisory context only
            epic_body = ""

    # #4319: `get_issue_parent` only answers the live GitHub sub-issue
    # relation — a row can be unambiguously a child of an epic (named in
    # that epic's own `## Sub-issues`/`## Work order` checklist, or simply
    # the sole `epic`-labelled tracking issue of the row's own milestone)
    # without that relation ever having been set. `epic_candidates` lets
    # `board_doctor_followthrough.resolve_parent_epic` try both before
    # giving up — best-effort, so any read failure here just leaves the
    # row with no candidates, the existing (pre-#4319) behavior.
    epic_candidates: tuple[board_doctor_followthrough.EpicCandidate, ...] = ()
    if epic_number is None and milestone.get("title"):
        try:
            ms_issues = github_ops.get_milestone_issues(
                github_repo, milestone["title"], state="open",
            )
            tracking_numbers = [
                i["number"] for i in ms_issues
                if i.get("number") != issue_number
                and any(
                    (lbl.get("name") == TRACKING_ISSUE_LABEL)
                    for lbl in (i.get("labels") or [])
                )
            ]
            candidates = []
            for number in tracking_numbers:
                try:
                    body = github_ops.get_issue(github_repo, number).get("body") or ""
                except Exception:  # noqa: BLE001 — one unreadable candidate must not sink the rest
                    continue
                candidates.append(
                    board_doctor_followthrough.EpicCandidate(number=number, body=body)
                )
            epic_candidates = tuple(candidates)
        except Exception:  # noqa: BLE001 — epic_candidates is advisory context only
            epic_candidates = ()

    resolution_text = ""
    for a in reversed(list(board.completed)):
        if (
            a.repo_name == repo_name and a.issue_number == issue_number
            and a.type == "work" and a.completion_summary
        ):
            resolution_text = a.completion_summary
            break

    claude_md = ""
    try:
        claude_md = github_ops.get_repo_file(github_repo, "CLAUDE.md")
    except Exception:  # noqa: BLE001 — advisory context only
        claude_md = ""

    return board_doctor_followthrough.PartialMerge(
        repo_name=repo_name,
        github_repo=github_repo,
        issue_number=issue_number,
        title=issue.get("title") or "",
        body=issue.get("body") or "",
        resolution_text=resolution_text,
        epic_number=epic_number,
        epic_body=epic_body,
        epic_candidates=epic_candidates,
        milestone=milestone.get("title"),
        claude_md=claude_md,
    )


def build_refile_candidate(
    repo_name: str, issue_number: int, *, config: Any, entry: Any,
) -> board_doctor_followthrough.RefileCandidate:
    """Real (best-effort) :class:`~coord.board_doctor_followthrough.
    RefileCandidate` builder for a live `branch-merged-guard` row (#4038).

    *entry* is the row's own :class:`~coord.drive_queue.QueueEntry` — the
    snapshot :func:`~coord.board_doctor_followthrough._requeue_refile`
    needs to move the drive-queue row onto the new issue number unchanged
    (same position, same ``after=`` edges, same machine pin/hold gate).
    Unlike :func:`build_partial_merge`, there is no completed `work`
    assignment to pull an ``ISSUE_RESOLUTION`` from — the #3376 guard
    refused the dispatch before one ever ran — so only the issue's own
    body feeds the plan leg.
    """
    from coord import github_ops  # noqa: PLC0415

    github_repo = _github_slug(repo_name, config)

    issue = github_ops.get_issue(github_repo, issue_number)
    milestone = issue.get("milestone") or {}
    labels = tuple(
        name for label in (issue.get("labels") or [])
        if (name := label.get("name"))
    )
    parent = github_ops.get_issue_parent(github_repo, issue_number)
    epic_number = parent.get("number") if parent else None

    return board_doctor_followthrough.RefileCandidate(
        repo_name=repo_name,
        github_repo=github_repo,
        issue_number=issue_number,
        title=issue.get("title") or "",
        body=issue.get("body") or "",
        labels=labels,
        milestone=milestone.get("title"),
        epic_number=epic_number,
        queue_position=int(getattr(entry, "position", 0) or 0),
        queue_after=tuple(getattr(entry, "after", ()) or ()),
        queue_machine=str(getattr(entry, "machine", "") or ""),
        queue_hold_after=bool(getattr(entry, "hold_after", False)),
        queue_hold_reason=str(getattr(entry, "hold_reason", "") or ""),
        queue_resume_when=str(getattr(entry, "resume_when", "") or ""),
        queue_hold_scope=str(getattr(entry, "hold_scope", "entry") or "entry"),
        queue_max_fix_rounds=getattr(entry, "max_fix_rounds", None),
        queue_no_acceptance=bool(getattr(entry, "no_acceptance", False)),
        queue_plan_destructive=bool(getattr(entry, "plan_destructive", False)),
    )


def build_auto_split_candidate(
    repo_name: str, issue_number: int, *, config: Any, entry: Any,
    findings: Sequence[str],
) -> board_doctor_followthrough.AutoSplitCandidate:
    """Real :class:`~coord.board_doctor_followthrough.AutoSplitCandidate`
    builder for a live ceiling-blocked row (#4034) — mirrors
    :func:`build_refile_candidate` exactly, except *findings* (the latest
    review's already-classified missing-scope blocking findings — see
    :func:`latest_review_blocking_findings`) is supplied by the caller
    rather than read here, since fetching and classifying is a separate,
    independently testable step.
    """
    from coord import github_ops  # noqa: PLC0415

    github_repo = _github_slug(repo_name, config)

    issue = github_ops.get_issue(github_repo, issue_number)
    milestone = issue.get("milestone") or {}
    labels = tuple(
        name for label in (issue.get("labels") or [])
        if (name := label.get("name"))
    )
    parent = github_ops.get_issue_parent(github_repo, issue_number)
    epic_number = parent.get("number") if parent else None

    return board_doctor_followthrough.AutoSplitCandidate(
        repo_name=repo_name,
        github_repo=github_repo,
        issue_number=issue_number,
        title=issue.get("title") or "",
        body=issue.get("body") or "",
        findings=tuple(findings),
        labels=labels,
        milestone=milestone.get("title"),
        epic_number=epic_number,
        queue_position=int(getattr(entry, "position", 0) or 0),
        queue_after=tuple(getattr(entry, "after", ()) or ()),
        queue_machine=str(getattr(entry, "machine", "") or ""),
        queue_hold_after=bool(getattr(entry, "hold_after", False)),
        queue_hold_reason=str(getattr(entry, "hold_reason", "") or ""),
        queue_resume_when=str(getattr(entry, "resume_when", "") or ""),
        queue_hold_scope=str(getattr(entry, "hold_scope", "entry") or "entry"),
        queue_max_fix_rounds=getattr(entry, "max_fix_rounds", None),
        queue_no_acceptance=bool(getattr(entry, "no_acceptance", False)),
        queue_plan_destructive=bool(getattr(entry, "plan_destructive", False)),
    )


def latest_review_blocking_findings(
    repo_name: str, issue_number: int, *, board: Board, config: Any,
) -> list[str]:
    """The live, remaining blocking findings off the ISSUE's most recently
    dispatched review assignment, split one-per-bullet (#4034 point 1's own
    data source).

    Walks :func:`coord.diagnose.stage_assignments` for ``stage="review"``
    (the same newest-first list the TUI's own `assignments_for_stage`
    mirrors) to find the latest review's ``assignment_id``, recovers its
    findings off the GitHub message bus
    (:func:`coord.review.fetch_review_findings_from_github` — interactive
    reviews never land a parseable local log, so GitHub is the one store
    every machine already reaches), extracts the "## Blocking findings"
    section (:func:`coord.review.extract_blocking_section`) and splits it
    (:func:`coord.board_doctor_followthrough.split_blocking_findings`).

    Returns ``[]`` on any failure to resolve a review, an assignment id, or
    a findings body — the fail-safe "nothing to classify" answer
    :func:`coord.board_doctor_followthrough.classify_split_findings` already
    reads as ineligible, never a crash.
    """
    from coord.diagnose import stage_assignments  # noqa: PLC0415
    from coord.review import extract_blocking_section, fetch_review_findings_from_github  # noqa: PLC0415

    reviews = stage_assignments(board, repo_name, issue_number, "review")
    if not reviews:
        return []
    latest = reviews[0]
    if not latest.assignment_id:
        return []
    github_repo = _github_slug(repo_name, config)
    try:
        findings = fetch_review_findings_from_github(
            github_repo, issue_number, latest.assignment_id,
        )
    except Exception:  # noqa: BLE001 — a flaky/unreachable fetch reads as "nothing to classify"
        return []
    if findings is None:
        return []
    blocking = extract_blocking_section(findings.body)
    if not blocking:
        return []
    return board_doctor_followthrough.split_blocking_findings(blocking)


def run_auto_split_for_row(
    repo_name: str, issue_number: int, *, config: Any, board: Board,
    dry_run: bool = False,
    findings_fetcher: Callable[..., list[str]] = latest_review_blocking_findings,
    writer: board_doctor_followthrough.FollowThroughWriter | None = None,
    reset_review: Callable[[str, int], None] | None = None,
) -> board_doctor_followthrough.Disposition | None:
    """Production entry point :func:`coord.board_doctor_policy._investigate`
    calls, instead of its own :func:`_alert_fallback`, for a row that has
    given up on the #2972 fix-round ceiling (#4034).

    Returns ``None`` — never a disposition — for every reason the caller
    must fall back to its own alert path: the repo hasn't opted in
    (:func:`~coord.board_doctor_followthrough.auto_split_enabled`), there is
    no live drive-queue row for ``(repo_name, issue_number)`` any more, or
    the latest review's remaining blocking findings don't classify as
    missing-scope-only (:func:`~coord.board_doctor_followthrough.
    classify_split_findings`). A real :class:`~coord.board_doctor_
    followthrough.Disposition` is returned only once a split has actually
    been attempted — the caller still must check ``disposition.action``
    before treating this as handled (#2096: returning a disposition at all
    is not the same as confirming it filed).
    """
    if not board_doctor_followthrough.auto_split_enabled(repo_name, config):
        return None

    from coord.drive_queue import QueueEntry  # noqa: PLC0415
    from coord.state import get_drive_queue_entry  # noqa: PLC0415

    row = get_drive_queue_entry(repo_name, issue_number)
    if row is None:
        return None
    entry = QueueEntry.from_row(row)

    findings = findings_fetcher(repo_name, issue_number, board=board, config=config)
    classification = board_doctor_followthrough.classify_split_findings(findings)
    if not classification.eligible:
        return None

    candidate = build_auto_split_candidate(
        repo_name, issue_number, config=config, entry=entry,
        findings=classification.findings,
    )
    row_writer = writer or board_doctor_followthrough.GitHubFollowThroughWriter()

    def _default_reset_review(_repo: str, _issue: int) -> None:
        from coord.diagnose import diagnose_stage  # noqa: PLC0415

        res = diagnose_stage(board, config, _repo, _issue, "review", reset=True, dry_run=dry_run)
        # #2096: `diagnose_stage(reset=True)` has non-raising failure paths
        # (`_reset_review_stage` can neither stop the live session nor
        # confirm the row delete persisted) that leave the review stage
        # untouched while returning normally — the mere absence of an
        # exception is not proof the reset happened. Derive the verdict
        # from the result instead of the call succeeding, and raise so
        # `run_auto_split`'s own try/except records
        # `ACTION_AUTO_SPLIT_WRITE_FAILED` rather than requeuing the
        # original with its `request-changes` review still in place.
        if not dry_run and (res.needs_reset or not res.recovered):
            raise RuntimeError(
                f"review-stage reset for {_repo}#{_issue} did not complete: "
                + ("; ".join(res.findings) or "reset reported not recovered")
            )

    return board_doctor_followthrough.run_auto_split(
        candidate,
        writer=row_writer,
        alert=lambda subject, body, _r=repo_name, _n=issue_number: _followthrough_notify(
            _r, _n, "board-doctor:auto-split-alert", subject, body,
        ),
        dry_run=dry_run,
        reset_review=reset_review or _default_reset_review,
    )


def dispatch_plan_leg(
    prompt: str,
    *,
    partial: board_doctor_followthrough.PartialMerge
    | board_doctor_followthrough.RefileCandidate,
    config: Any,
    status_fetcher: Callable[..., Any] | None = None,
    text_fetcher: Callable[[str, str], str | None] | None = None,
    sleep: Callable[[float], None] = _time.sleep,
    now: Callable[[], float] = _time.time,
    timeout_seconds: float = PLAN_LEG_TIMEOUT_SECONDS,
    poll_interval_seconds: float = PLAN_LEG_POLL_INTERVAL_SECONDS,
) -> board_doctor_followthrough.PlanLegResult:
    """Real ``plan_leg`` seam for :func:`coord.board_doctor_followthrough.
    run_followthrough` (#3945) AND :func:`coord.board_doctor_followthrough.
    run_refile` (#4038) — both pass only the four attributes this function
    actually reads (``repo_name``/``issue_number``/``title``/
    ``github_slug``), which :class:`~coord.board_doctor_followthrough.
    PartialMerge` and :class:`~coord.board_doctor_followthrough.
    RefileCandidate` both carry, so one dispatcher serves both rather than
    two near-duplicates that could silently drift (#2096).

    Dispatches an ordinary ``type="plan"`` headless leg through the agent
    (:func:`coord.dispatch.dispatch`, never an in-process call) with a
    custom system prompt carrying the follow-through's own JSON-plan
    contract (``Proposal.system_prompt`` — the worker never sees
    ``type="plan"``'s default ``WORKER_PLAN_PROMPT``/FILES_READ/.../
    ESTIMATE schema once this is set), then blocks polling ``/status``
    until the assignment reaches a terminal state or *timeout_seconds*
    elapses, and returns its raw transcript
    (:func:`coord.plan_parser.fetch_raw_text_from_agent` — the extraction
    half shared with the generic plan-worker parser, regardless of which
    schema the transcript actually follows).

    Routes machine selection through :func:`coord.dispatch.select_fix_machine`
    (the SAME "which machine" answer a same-branch fix dispatch gets,
    #2096) rather than a second, independently-drifting picker — this is a
    fresh dispatch, not a same-branch fix, so there is no "original
    machine" to prefer; the first configured machine is named as that
    (inert) preference and every capable, reachable one is an equally good
    candidate. Dispatches through :func:`coord.dispatch.dispatch_with_retry`
    (``config.concurrency.max_retries``/``backoff_base``) rather than a bare
    ``dispatch()``, same as every other non-CLI dispatcher in this codebase
    — a transient POST failure must not abandon an otherwise-eligible row.
    Records the dispatched assignment (:func:`coord.state.
    record_dispatched_assignment`) immediately after, so this leg is
    visible to `coord status`/cost attribution/"is this host busy" for the
    up-to-20-minutes it occupies a slot, exactly like
    :func:`coord.milestone_chat`'s own ``dispatch* -> record_dispatched_
    assignment`` pattern.

    Raises :class:`RuntimeError` when no machine is reachable/capable, the
    dispatch itself fails, or the leg never reaches a terminal state before
    the timeout — :func:`run_followthrough` has no recovery path for a plan
    leg that produced no output, so surfacing the failure loudly (rather
    than returning an empty result :func:`parse_plan` would merely read as
    "unreadable") is deliberate.
    """
    from coord.dispatch import dispatch_with_retry, select_fix_machine  # noqa: PLC0415
    from coord.models import Assignment, Proposal  # noqa: PLC0415
    from coord.network import fetch_status  # noqa: PLC0415
    from coord.plan_parser import fetch_raw_text_from_agent  # noqa: PLC0415
    from coord.state import record_dispatched_assignment  # noqa: PLC0415

    fetch = status_fetcher or fetch_status
    fetch_text = text_fetcher or fetch_raw_text_from_agent

    preferred = config.machines[0].name if config.machines else ""
    selection = select_fix_machine(
        original_machine_name=preferred,
        repo_name=partial.repo_name,
        machines=list(config.machines),
        status_fetcher=fetch,
    )
    if selection.machine is None:
        raise RuntimeError(
            f"no machine reachable to run the follow-through plan leg for "
            f"{partial.repo_name}#{partial.issue_number}: {selection.tried}"
        )

    proposal = Proposal(
        id=0,
        machine_name=selection.machine.name,
        repo_name=partial.repo_name,
        issue_number=partial.issue_number,
        issue_title=partial.title,
        rationale="board-doctor follow-through/refile plan leg",
        briefing="Begin.",
        type="plan",
        system_prompt=prompt,
    )
    result = dispatch_with_retry(
        proposal, config,
        max_retries=config.concurrency.max_retries,
        backoff_base=config.concurrency.backoff_base,
        status_fetcher=fetch,
    )
    assignment_id = str(result.get("id") or result.get("assignment_id") or "")
    if not assignment_id:
        raise RuntimeError(
            f"follow-through plan leg dispatch for "
            f"{partial.repo_name}#{partial.issue_number} returned no "
            f"assignment id: {result!r}"
        )
    record_dispatched_assignment(
        assignment=Assignment(
            machine_name=selection.machine.name,
            repo_name=partial.repo_name,
            issue_number=partial.issue_number,
            issue_title=partial.title,
            files_allowed=[],
            files_forbidden=[],
            briefing="Begin.",
            assignment_id=assignment_id,
            status="running",
            dispatched_at=now(),
            type="plan",
        ),
        repo_github=partial.github_slug,
    )

    deadline = now() + timeout_seconds
    status: str | None = None
    while now() < deadline:
        probe = fetch(selection.machine)
        if probe.ok:
            data = probe.data or {}
            candidates = list(data.get("active") or []) + list(data.get("completed") or [])
            match = next(
                (d for d in candidates if str(d.get("id")) == assignment_id), None,
            )
            if match is not None:
                status = match.get("status")
                if status in _PLAN_LEG_TERMINAL_STATUSES:
                    break
        sleep(poll_interval_seconds)

    if status not in _PLAN_LEG_TERMINAL_STATUSES:
        raise RuntimeError(
            f"follow-through plan leg {assignment_id} for "
            f"{partial.repo_name}#{partial.issue_number} did not reach a "
            f"terminal state within {timeout_seconds:.0f}s "
            f"(last observed status: {status!r})"
        )

    output = fetch_text(selection.machine.host, assignment_id)
    return board_doctor_followthrough.PlanLegResult(
        assignment_id=assignment_id, output=output or "",
    )


def _issue_exists(repo_name: str, issue_number: int) -> bool:
    from coord import github_ops  # noqa: PLC0415

    try:
        issue = github_ops.get_issue(repo_name, issue_number)
    except Exception:  # noqa: BLE001 — unreachable/unknown reads as "doesn't exist"
        return False
    return bool(issue.get("number"))


def _issue_open(repo_name: str, issue_number: int) -> bool:
    """Whether *issue_number* is readably OPEN right now — fail CLOSED.

    :func:`coord.github_ops.get_issue_state` returns ``None`` for "could
    not tell" rather than folding that into either real state (unlike its
    own ``issue_is_closed`` wrapper, which is deliberately fail-OPEN for
    its dispatch-gating callers). A follow-through row that cannot be
    confirmed open must not proceed to file follow-ups and close an issue
    whose state was never actually observed, so this treats "couldn't
    tell" the same as "not open" — the permissive branch here is exactly
    the one the "a gate must be able to fail" rule forbids.
    """
    from coord import github_ops  # noqa: PLC0415

    return github_ops.get_issue_state(repo_name, issue_number) == "open"


def _dep_issue_still_unresolved(repo_name: str, issue_number: int) -> bool:
    """Default *issue_open* resolver for
    :func:`merged_partial_dependent_holds` (#4177) — fail UNRESOLVED
    (held), the opposite default from :func:`_issue_open` above.

    Unlike :func:`_issue_open`'s callers, where "couldn't tell" safely
    collapses to "not open" (the conservative, fail-closed direction for a
    follow-through that must not act on an unconfirmed read), RELEASING a
    held dependent is the permissive direction here — it resumes dispatch
    into the exact gap this hold exists to prevent. So this only releases
    (returns ``False``) on a POSITIVE ``"closed"`` reading from
    :func:`coord.github_ops.get_issue_state`; an unreadable ``gh`` response
    (``None``, same as a still-``"open"`` one) reads as "still unresolved"
    and keeps holding.
    """
    from coord import github_ops  # noqa: PLC0415

    return github_ops.get_issue_state(repo_name, issue_number) != "closed"


def _milestone_exists(repo_name: str, title: str) -> bool:
    from coord import github_ops  # noqa: PLC0415

    try:
        milestones = github_ops.get_repo_milestones(repo_name, state="all")
    except Exception:  # noqa: BLE001 — unreachable reads as "doesn't exist"
        return False
    return any(m.get("title") == title for m in milestones)


def _covering_prs_by_issue(github_repo: str) -> dict[int, int]:
    """Every issue number ANY open PR in *github_repo* already carries a
    GitHub closing keyword for, mapped to that PR's number — one scan of
    every open PR's body, not one scan per issue:
    `github_ops.list_open_prs` returns only `number`/`title`/`headRefName`,
    so answering even a single issue needs one `get_pr_body` subprocess
    per open PR; without batching this per repo, a sweep with several
    eligible rows in the same repo repeats that whole scan from scratch
    for each one.

    Reuses :func:`coord.pr_body_lint.find_closing_references` — the same
    closing-keyword scan `coord.merge_queue.process` runs pre-merge — so
    "does this PR close that issue" has one answer, not a second regex.
    Fail-open on any `gh` read failure: an unreachable PR body must not
    itself block this sweep from otherwise acting on the row.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.pr_body_lint import find_closing_references  # noqa: PLC0415

    index: dict[int, int] = {}
    try:
        prs = github_ops.list_open_prs(github_repo)
    except Exception:  # noqa: BLE001 — unreachable reads as "no covering PR"
        return index
    for pr in prs:
        number = pr.get("number")
        if number is None:
            continue
        try:
            body = github_ops.get_pr_body(github_repo, int(number))
        except Exception:  # noqa: BLE001 — one bad PR body must not sink the sweep
            continue
        for closed_issue in find_closing_references(body):
            index.setdefault(closed_issue, int(number))
    return index


def _process_upstream_gaps_for_followthrough(
    final_message: str, *, config: Any, repo_name: str, issue_number: int,
) -> list[Any]:
    """`process_upstream_gaps` seam for :func:`run_followthrough_sweep`
    (#4079c): the same filer `coord.notify._capture_upstream_gaps` already
    calls at transition time (:func:`coord.upstream_gaps.process_upstream_gaps`
    — one question, one answer), just reusing the *config* this sweep
    already has in hand rather than reloading it. Safe to call even when
    the transition-time capture already filed the same gap — filing is
    idempotent (see that function's own docstring).
    """
    from coord.upstream_gaps import process_upstream_gaps  # noqa: PLC0415

    return process_upstream_gaps(
        final_message, config=config, repo_name=repo_name,
        issue_number=issue_number,
    )


def _covering_open_pr(github_repo: str, issue_number: int) -> int | None:
    """An open PR in *github_repo* whose body already carries a GitHub
    closing keyword for *issue_number* — remediation for the parent is
    already in flight, so :func:`run_followthrough_sweep` must file
    nothing for it. A single-issue convenience over
    :func:`_covering_prs_by_issue`; :func:`_default_covering_pr_check`
    is what :func:`run_followthrough_sweep` actually uses by default, so
    that one scan is shared across every row in the same sweep that
    shares a `github_repo`, rather than repeated per row the way a direct
    call to this function would.
    """
    return _covering_prs_by_issue(github_repo).get(issue_number)


def _default_covering_pr_check() -> Callable[[str, int], int | None]:
    """Default *covering_pr_check* for :func:`run_followthrough_sweep`: a
    fresh per-sweep-call cache of :func:`_covering_prs_by_issue`, keyed by
    `github_repo`, so a repo with several eligible rows pays for that scan
    once rather than once per row.
    """
    cache: dict[str, dict[int, int]] = {}

    def _check(github_repo: str, issue_number: int) -> int | None:
        if github_repo not in cache:
            cache[github_repo] = _covering_prs_by_issue(github_repo)
        return cache[github_repo].get(issue_number)

    return _check


def _load_pending_followthrough(
    repo_name: str, issue_number: int,
) -> board_doctor_followthrough.PendingFollowThrough | None:
    """The most recent unfinished follow-through attempt recorded for
    *repo_name*#*issue_number*, if any.

    Reads the durable decision log (:func:`coord.state.
    board_doctor_decisions`) for every disposition recorded against this
    key and looks only at the LATEST one overall — not the latest filtered
    to :data:`~coord.board_doctor_followthrough.ACTION_WRITE_FAILED`. A
    resumed attempt that is re-validated and rejected (or any other
    disposition) records a newer, different-action entry for the same
    key; filtering by action first would skip straight past that and keep
    resurfacing the OLD write-failed entry's frozen plan forever, with no
    way for a later sweep to ever notice the resume path gave up on it.
    Only when the latest entry IS itself a write failure is its resumable
    plan/follow-up-number state — :func:`~coord.board_doctor_followthrough.
    Disposition.as_record` folded it into ``evidence`` (see
    :data:`~coord.board_doctor_followthrough.PENDING_FOLLOWTHROUGH_EVIDENCE_PREFIX`'s
    docstring for why there, rather than a new column) — decoded and
    returned. ``None`` otherwise: no recorded decision at all, the latest
    one is not a write failure, or its evidence carries no resumable
    payload (an older write-failed row recorded before this existed).
    """
    from coord.state import board_doctor_decisions  # noqa: PLC0415

    decisions = board_doctor_decisions(repo=repo_name, issue=issue_number)
    if not decisions:
        return None
    latest = decisions[-1]
    if latest.get("action") != board_doctor_followthrough.ACTION_WRITE_FAILED:
        return None
    prefix = board_doctor_followthrough.PENDING_FOLLOWTHROUGH_EVIDENCE_PREFIX
    for item in reversed(latest.get("evidence") or []):
        if not (isinstance(item, str) and item.startswith(prefix)):
            continue
        try:
            payload = json.loads(item[len(prefix):])
            plan = board_doctor_followthrough.plan_from_jsonable(payload["plan"])
            follow_up_keys = {
                str(k): int(v) for k, v in (payload.get("follow_up_keys") or {}).items()
            }
        except Exception:  # noqa: BLE001 — a corrupt payload reads as "nothing to resume"
            return None
        return board_doctor_followthrough.PendingFollowThrough(
            plan=plan, follow_up_keys=follow_up_keys,
        )
    return None


def _load_rejected_followthrough_signature(
    repo_name: str, issue_number: int,
) -> str | None:
    """The :func:`~coord.board_doctor_followthrough.followthrough_signature`
    recorded against the most recent decision for *repo_name*#*issue_number*,
    if that latest decision IS itself a :data:`~coord.board_doctor_
    followthrough.ACTION_REJECTED` (#4215).

    Same "look only at the LATEST decision overall" discipline as
    :func:`_load_pending_followthrough`, for the identical reason: a
    resumed/re-planned attempt that lands on some OTHER outcome records a
    newer entry for the same key, and filtering by action first would skip
    past it and keep resurfacing the stale rejection's signature forever,
    with no way for a later sweep to ever notice the row moved on.
    ``None`` otherwise — no recorded decision, the latest one is not a
    rejection, or its evidence carries no signature (an older rejected row
    recorded before this existed).
    """
    from coord.state import board_doctor_decisions  # noqa: PLC0415

    decisions = board_doctor_decisions(repo=repo_name, issue=issue_number)
    if not decisions:
        return None
    latest = decisions[-1]
    if latest.get("action") != board_doctor_followthrough.ACTION_REJECTED:
        return None
    prefix = board_doctor_followthrough.REJECTED_SIGNATURE_EVIDENCE_PREFIX
    for item in reversed(latest.get("evidence") or []):
        if isinstance(item, str) and item.startswith(prefix):
            return item[len(prefix):]
    return None


#: Default ceiling on how many eligible ``branch-merged-guard`` rows
#: :func:`run_refile_sweep` will actually dispatch a plan leg for in ONE
#: call — same rationale as :data:`DEFAULT_FOLLOWTHROUGH_ROWS_PER_SWEEP`.
DEFAULT_REFILE_ROWS_PER_SWEEP = 3


def run_refile_sweep(
    rows: Sequence[StuckRow],
    *,
    config: Any,
    board: Board | None = None,
    dry_run: bool = False,
    plan_leg_dispatcher: Callable[..., board_doctor_followthrough.PlanLegResult] = (
        dispatch_plan_leg
    ),
    writer: board_doctor_followthrough.FollowThroughWriter | None = None,
    issue_open: Callable[[str, int], bool] | None = None,
    max_rows: int = DEFAULT_REFILE_ROWS_PER_SWEEP,
) -> list[board_doctor_followthrough.Disposition]:
    """Resolve every eligible ``branch-merged-guard`` row in *rows*, up to
    *max_rows* of them (#4038). Mirrors :func:`run_followthrough_sweep`'s
    own shape — see its docstring for the parts duplicated verbatim here
    (*board*'s lazy build, *writer*'s real default, the open-check
    fail-closed-by-skip posture).

    #4061: before filing anything, re-checks LIVE whether the issue's
    branch is still actually merged (`coord.claim.
    any_matching_branch_merged`, not a second derivation of the same
    question). A row's `branch-merged-guard` cause only proves the #3376
    guard refused dispatch for this reason at SOME point — not that the
    branch is still read as merged now, and not that it ever genuinely was
    (a zero-commit leg's own residue branch used to read identically to a
    landed one, #4061). When the live recheck says "not merged", there is
    no remainder to refile — the row is requeued instead
    (:data:`ACTION_BRANCH_MERGED_GUARD_FALSE_POSITIVE_REQUEUED`/
    :data:`ACTION_BRANCH_MERGED_GUARD_FALSE_POSITIVE_REQUEUE_FAILED`),
    never counted toward *already_refiled*, and `run_refile` is never
    called for it.

    A row whose key no longer resolves to a real
    :class:`~coord.drive_queue.QueueEntry` is skipped rather than acted
    on: :func:`~coord.board_doctor_followthrough.run_refile`'s own write
    path dequeues the original row the moment it successfully files a
    replacement, so a row that is STILL in *rows* (collected earlier this
    same sweep) but already gone from a FRESH queue read means a previous
    iteration of this very loop — or a concurrent writer — already
    resolved it; retrying would refile it a second time.

    A row can also reach *rows* more than once in the SAME call (e.g. a
    `block_log` episode's own `premise-refusal` history reclassified to
    `branch-merged-guard` alongside the belt-and-braces orphan scan both
    surfacing the same key) — the `entry is None` guard above does not
    catch that, since *entries_by_key* is one fresh snapshot read ONCE
    before this loop, not re-read per row, so a SECOND row for the same
    key still finds the stale, not-yet-dequeued entry. *already_refiled*
    (seeded from :func:`~coord.board_doctor_followthrough.pending_refiles`,
    the SAME durable "has this key already been refiled" answer
    :func:`run_pending_refile_close_sweep` reads, rather than a second,
    independent one) closes that gap: it is checked before EVERY dispatch
    and updated the moment one lands, so a second row for a key this very
    loop just filed sees it pending too, and a row revisited in a LATER,
    independent sweep call sees the durable record from the one before.
    """
    from coord.claim import any_matching_branch_merged  # noqa: PLC0415
    from coord.drive_queue import entries_from_rows  # noqa: PLC0415
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415
    from coord.state import board_doctor_decisions, list_drive_queue  # noqa: PLC0415

    if board is None:
        from coord.state import build_board  # noqa: PLC0415

        board = build_board()

    is_open = issue_open or _issue_open
    row_writer = writer or board_doctor_followthrough.GitHubFollowThroughWriter()
    entries_by_key = {e.key: e for e in entries_from_rows(list_drive_queue())}
    already_refiled: dict[str, int] = dict(
        board_doctor_followthrough.pending_refiles(board_doctor_decisions())
    )

    dispositions: list[board_doctor_followthrough.Disposition] = []
    #: Keys this call has already dispatched `run_refile` for, regardless
    #: of outcome. A key lands here the moment it is dispatched, not only
    #: when it successfully mints a replacement — that is what keeps a
    #: SECOND occurrence of the same key in this same sweep from running
    #: a second plan leg / alert even when the first attempt didn't file
    #: anything (`ACTION_REFILE_PLAN_FAILED`, `ACTION_REFILE_DEPTH_PAGED`,
    #: or a write failure after the replacement issue was already minted).
    seen_keys: set[str] = set()
    dispatched = 0
    for row in rows:
        if dispatched >= max_rows:
            break
        if row.cause != CAUSE_BRANCH_MERGED_GUARD or row.suppressed:
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None:
            continue
        repo_name, issue_number = parsed
        if not board_doctor_followthrough.auto_refile_enabled(repo_name, config):
            continue
        github_repo = _github_slug(repo_name, config)
        try:
            if not is_open(github_repo, issue_number):
                continue
        except Exception:  # noqa: BLE001 — a flaky open-check must not sink the sweep
            continue

        entry = entries_by_key.get(row.key)
        if entry is None:
            continue

        existing_refile = already_refiled.get(row.key)
        if existing_refile is not None:
            # Reuse, don't file again — and never `record()` this: doing so
            # would overwrite the `ACTION_REFILE_FILED` entry `pending_refiles`
            # itself reads back, making this key invisible to
            # `run_pending_refile_close_sweep` on the next pass.
            dispositions.append(
                board_doctor_followthrough.Disposition(
                    repo_name=repo_name, issue_number=issue_number,
                    action=board_doctor_followthrough.ACTION_REFILE_ALREADY_FILED,
                    dry_run=dry_run, cause=CAUSE_BRANCH_MERGED_GUARD,
                    follow_ups=[existing_refile],
                    reasons=[
                        f"already refiled as #{existing_refile}; not filing again"
                    ],
                )
            )
            continue

        if row.key in seen_keys:
            # Already dispatched for this key earlier in THIS call and it
            # didn't land a replacement issue (the `already_refiled` check
            # above would have caught it if it had) — a second plan leg /
            # alert for the identical key buys nothing and burns a second
            # slot of `max_rows`. Skip quietly, same as the `entry is None`
            # guard above.
            continue

        seen_keys.add(row.key)

        # #4061: re-ask the SAME guard predicate live, right before acting
        # on a stored refusal that can be stale — `is_branch_merged_guard_
        # refusal_reason` only proves the #3376 guard refused dispatch at
        # SOME point in the past, off whatever "merged" meant then. Before
        # #4061, bare `ahead_by == 0` ancestry read a zero-commit leg's own
        # residue branch (never advanced — a premise refusal, a
        # `needs-decomposition` exit, an advisory audit) identically to a
        # branch whose real work had genuinely landed. One question
        # (`coord.claim.any_matching_branch_merged`, #2096), re-asked
        # rather than re-derived: if it no longer reports this issue's
        # branch merged, nothing ever landed here, so there is no
        # remainder to refile — requeue the ORIGINAL issue instead
        # (quadraui#2539). A flaky recheck fails toward the existing
        # refile path (`still_merged = True`) rather than guessing a new
        # action is safe off evidence this call couldn't actually get.
        try:
            still_merged = any_matching_branch_merged(github_repo, issue_number)
        except Exception:  # noqa: BLE001 — see comment above
            still_merged = True
        if not still_merged:
            requeued = dry_run
            detail = ""
            if not dry_run:
                try:
                    from coord.board_doctor_permissions import (  # noqa: PLC0415
                        sweep_drive_queue_requeue,
                    )

                    result = sweep_drive_queue_requeue(repo_name, issue_number)
                    requeued = bool(result["requeued"])
                    detail = str(result["detail"])
                except Exception as exc:  # noqa: BLE001 — a flaky requeue
                    # must not sink the sweep; the row is left exactly
                    # where it was for the next sweep or an operator.
                    detail = str(exc)
            reason = (
                "live recheck: coord.claim.any_matching_branch_merged no "
                "longer reports this issue's branch merged — nothing ever "
                "landed, so this is requeued instead of refiled"
            )
            if not requeued:
                reason += f" — requeue did not land: {detail}" if detail else (
                    " — requeue did not land"
                )
            false_positive = board_doctor_followthrough.Disposition(
                repo_name=repo_name, issue_number=issue_number,
                action=(
                    ACTION_BRANCH_MERGED_GUARD_FALSE_POSITIVE_REQUEUED
                    if requeued else
                    ACTION_BRANCH_MERGED_GUARD_FALSE_POSITIVE_REQUEUE_FAILED
                ),
                dry_run=dry_run, cause=CAUSE_BRANCH_MERGED_GUARD,
                reasons=[reason],
            )
            if not dry_run:
                from coord.state import record_board_doctor_decision  # noqa: PLC0415

                record_board_doctor_decision(false_positive.as_record())
            dispositions.append(false_positive)
            dispatched += 1
            continue

        candidate = build_refile_candidate(
            repo_name, issue_number, config=config, entry=entry,
        )
        disposition = board_doctor_followthrough.run_refile(
            candidate,
            plan_leg=lambda prompt, _c=candidate: plan_leg_dispatcher(
                prompt, partial=_c, config=config,
            ),
            writer=row_writer,
            alert=lambda subject, body, _r=repo_name, _n=issue_number: _followthrough_notify(
                _r, _n, "board-doctor:refile-alert", subject, body,
            ),
            dry_run=dry_run,
        )
        dispositions.append(disposition)
        # Keyed on whether a replacement issue was actually minted — NOT
        # on `disposition.action == ACTION_REFILE_FILED`: `run_refile` sets
        # `follow_up_keys["refile"]` the moment `_file_refile` returns,
        # before `requeue(...)` or `writer.comment_issue(...)` run, so a
        # write failure AFTER a successful file still has a real,
        # already-created issue number here even though the action is
        # `ACTION_REFILE_WRITE_FAILED`. Missing that would let a second
        # occurrence of the same key file a second, identical replacement
        # issue.
        new_number = disposition.follow_up_keys.get("refile")
        if new_number is not None:
            already_refiled[row.key] = new_number
        dispatched += 1
    return dispositions


def _issue_closed_default(repo_name: str, issue_number: int) -> bool:
    from coord import github_ops  # noqa: PLC0415

    return github_ops.issue_is_closed(repo_name, issue_number)


def run_pending_refile_close_sweep(
    *,
    config: Any,
    dry_run: bool = False,
    issue_closed: Callable[[str, int], bool] | None = None,
    writer: board_doctor_followthrough.FollowThroughWriter | None = None,
    decisions: Sequence[Mapping[str, Any]] | None = None,
    record: Callable[[dict], None] | None = None,
) -> list[dict]:
    """Close every original issue a previous #4038 refile pointed away
    from, the first round this sweep observes its own replacement issue
    closed — step 4 of #4038's refile: "comment the pointer on #N. Once
    the refile merges, close #N as superseded. Don't leave that close for
    an operator."

    Independent of :func:`run_refile_sweep` and of *rows*/`collect_rows`
    entirely: the drive-queue row for the ORIGINAL issue is gone the
    moment a refile files successfully (:func:`~coord.board_doctor_
    followthrough._requeue_refile` dequeues it), so nothing about this
    issue is visible to the ordinary row walk any more — the only durable
    trace is the decision log entry :func:`~coord.board_doctor_
    followthrough.run_refile` wrote, which
    :func:`~coord.board_doctor_followthrough.pending_refiles` reads back.

    *decisions*, when given, is the FULL decision log to scan (tests pass
    a fixed list); the default reads it fresh via :func:`coord.state.
    board_doctor_decisions` with no filter, since a pending refile can be
    for ANY repo/issue, not one this call already knows about.
    """
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        board_doctor_decisions,
        record_board_doctor_decision,
    )

    is_closed = issue_closed or _issue_closed_default
    row_writer = writer or board_doctor_followthrough.GitHubFollowThroughWriter()
    do_record = record or record_board_doctor_decision
    all_decisions = decisions if decisions is not None else board_doctor_decisions()

    results: list[dict] = []
    for key, refile_issue in board_doctor_followthrough.pending_refiles(
        all_decisions
    ).items():
        parsed = _parse_row_key(key)
        if parsed is None:
            continue
        repo_name, issue_number = parsed
        github_repo = _github_slug(repo_name, config)
        try:
            closed = is_closed(github_repo, refile_issue)
        except Exception:  # noqa: BLE001 — a flaky read must not sink this pass
            continue
        if not closed:
            continue
        outcome: dict[str, Any] = {"key": key, "refile_issue": refile_issue}
        if dry_run:
            outcome["action"] = "would-close"
            results.append(outcome)
            continue
        try:
            row_writer.close_issue(
                github_repo, issue_number,
                comment=(
                    f"Superseded by #{refile_issue} — refiled for execution "
                    "and the replacement has merged."
                ),
            )
        except Exception as exc:  # noqa: BLE001 — recorded, not raised; a flaky close retries next sweep
            outcome["action"] = "close-failed"
            outcome["error"] = str(exc)
            results.append(outcome)
            continue
        outcome["action"] = board_doctor_followthrough.ACTION_REFILE_SUPERSEDED
        do_record({
            "queue": "drive-queue",
            "key": key,
            "cause": CAUSE_BRANCH_MERGED_GUARD,
            "action": board_doctor_followthrough.ACTION_REFILE_SUPERSEDED,
            "dry_run": False,
            "plan_leg_assignment_id": None,
            "follow_ups": [refile_issue],
            "follow_up_keys": {"refile": refile_issue},
            "deduped": {},
            "queued": {},
            "reasons": [],
            "evidence": [],
        })
        results.append(outcome)
    return results


# ── #4507: clear a premise-refusal park that predates its issue's re-scope ──
#
# A #3164 premise refusal is a worker's correct, investigated finding for
# the ask it was shown at dispatch time — it says nothing about a LATER,
# different ask on the same issue number. When the issue's own title/body is
# edited AFTER the refusal (a coordinator's #3339-shaped re-scope), the
# refusal no longer describes what the row would dispatch against, but
# nothing mechanical ever told `coord drive`'s pre-dispatch check that: the
# row stays parked, `_alert_resolution` pages it every sweep forever, and an
# operator has to notice the re-scope, run `clear-refusal` by hand, then
# `remove`+`add`. This sweep does that itself, for every candidate whose OWN
# refusal timestamp is older than the issue's own last edit — never on a
# refusal that still postdates the issue as it stands.
ACTION_RESCOPE_REQUEUED = "rescope-requeued"

#: `coord.commands.drive_queue._CLEARABLE_REFUSAL_STATUSES` — the two
#: terminal work statuses `clear-refusal` (#3339/#3996) accepts. Duplicated
#: here rather than imported (that name is private to its module) — #2096's
#: "one question, one answer" still holds for the *meaning* of "a cleared
#: refusal", which both modules reach via the identical `coord.state.
#: mark_premise_rechecked` write; only the literal frozenset of status
#: strings is copied.
_RESCOPE_CLEARABLE_STATUSES = frozenset({"refused_premise", "needs_decomposition"})


def _latest_rescope_clearable_assignment(
    board: Board, repo_name: str, issue_number: int,
) -> Assignment | None:
    """*repo_name*#*issue_number*'s newest :data:`coord.models.
    WORK_LIKE_TYPES` assignment on *board*, or ``None`` when it has none.

    Mirrors :func:`coord.commands.drive_queue._latest_work_assignment`'s own
    "latest by ``dispatched_at``, restricted to WORK_LIKE" rule (#2096) —
    over the SAME typed :class:`Board` this sweep already has on hand
    (``board.active``/``board.completed``), rather than a second
    ``BoardFetcher`` round-trip for a value this module already paid to
    read. The caller checks :attr:`Assignment.status` against
    :data:`_RESCOPE_CLEARABLE_STATUSES` itself — same "latest work-like row,
    then inspect its status" shape `clear-refusal` itself uses, so a NEWER
    non-refusal assignment (should not exist for a still-parked row, but
    kept honest) is never shadowed by an older refusal.
    """
    from coord.models import WORK_LIKE_TYPES  # noqa: PLC0415

    candidates = [
        a for a in (*board.active, *board.completed)
        if a.repo_name == repo_name
        and a.issue_number == issue_number
        and a.type in WORK_LIKE_TYPES
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda a: a.dispatched_at or 0.0)


def _issue_edited_at(repo_name: str, issue_number: int, *, config: Any) -> float | None:
    """*repo_name*#*issue_number*'s own latest title/body edit, epoch
    seconds, or ``None`` when unreadable (no `gh` answer, neither
    timestamp present, or an unparseable timestamp) — never raises, same
    "unreachable reads as no evidence" posture :func:`_premise_refusal_
    worker_note` already uses for this same issue.

    Deliberately NOT GitHub's ``updatedAt`` (#4507): that field also bumps
    on a comment or a label, so it reads "edited" on every sweep after the
    coordinator's own `dispatch.post_refused_premise`/
    `post_needs_decomposition` comment lands on a genuine refusal — which
    would requeue it forever. Reads :func:`coord.github_ops.
    get_issue_edit_timestamps`'s GraphQL ``lastEditedAt`` (body edits) and
    ``RenamedTitleEvent`` (title edits) instead, and returns the later of
    the two.
    """
    from coord import github_ops  # noqa: PLC0415

    try:
        timestamps = github_ops.get_issue_edit_timestamps(
            _github_slug(repo_name, config), issue_number)
    except Exception:  # noqa: BLE001 — unreachable reads as "no evidence"
        return None
    if not isinstance(timestamps, dict):
        return None
    resolved: list[float] = []
    for raw in (timestamps.get("bodyEditedAt"), timestamps.get("titleEditedAt")):
        if not raw:
            continue
        try:
            resolved.append(datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp())
        except (TypeError, ValueError):
            continue
    return max(resolved) if resolved else None


def _format_utc_minute(ts: float) -> str:
    """*ts* (epoch seconds) -> ``"2026-07-02T16:11Z"`` — same format
    :func:`coord.board_doctor_policy._format_delivered_at` already uses for
    a human-facing escalation timestamp, reused here for the `clear-refusal`
    reason text this sweep records."""
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    except (OverflowError, OSError, ValueError):
        return "(unknown time)"


@dataclass(frozen=True)
class RescopeClearEvidence:
    """One #4507 timestamp comparison for a #3164 premise-refusal park:
    does the refusal assignment itself predate the issue's own latest edit?

    ``stale=True`` only when BOTH timestamps resolved AND the refusal's own
    :attr:`~coord.models.Assignment.finished_at` reads strictly earlier than
    the issue's own latest title/body edit (:func:`_issue_edited_at`) — an
    unresolved assignment, an unreadable GitHub answer, or a refusal that
    still postdates the issue (never acted on by design: a worker refused
    the issue exactly as it reads today) all read ``stale=False``. This
    must never requeue fresh, paid work off a comparison it could not
    actually make — and, since #4507's review, must never key off GitHub's
    ``updatedAt``: that field also bumps on a comment or label change
    (including the coordinator's own post-refusal comment), which would
    make nearly every refusal read ``stale=True`` on the very next sweep.
    """

    stale: bool
    detail: str
    assignment_id: str | None = None
    reason: str = ""


def rescope_clear_evidence(
    repo_name: str, issue_number: int, *, config: Any, board: Board,
) -> RescopeClearEvidence:
    """#4507: is *repo_name*#*issue_number*'s latest #3164/#3931 refusal
    older than the issue's own latest edit?

    Reads the refusal's own :attr:`~coord.models.Assignment.finished_at`
    (set the instant `coord.drive`'s ``_die()`` flips the row to
    ``refused_premise``/``needs_decomposition`` — see
    :func:`coord.state.mark_refused_premise_settled`'s own sibling write)
    against the issue's own latest title/body edit (:func:`_issue_edited_at`)
    — never the issue's recorded title alone (:func:`coord.drive.
    _refused_policy_staleness` already covers a TITLE rewrite; this is the
    broader "title OR body" signal #4507 asks for, from the issue's own
    metadata rather than a branch-name diff).
    """
    assignment = _latest_rescope_clearable_assignment(board, repo_name, issue_number)
    if assignment is None or assignment.status not in _RESCOPE_CLEARABLE_STATUSES:
        return RescopeClearEvidence(
            False,
            f"{repo_name}#{issue_number}: no refused_premise/needs_decomposition "
            "assignment found on this board",
        )
    refused_at = assignment.finished_at
    if refused_at is None:
        return RescopeClearEvidence(
            False,
            f"{repo_name}#{issue_number}: the refusal assignment carries no "
            "finished_at — cannot compare against the issue's own edit time",
        )
    edited_at = _issue_edited_at(repo_name, issue_number, config=config)
    if edited_at is None:
        return RescopeClearEvidence(
            False,
            f"{repo_name}#{issue_number}: could not read the issue's own "
            "last title/body edit time — cannot confirm a re-scope",
        )
    if edited_at <= refused_at:
        return RescopeClearEvidence(
            False,
            f"{repo_name}#{issue_number}: refusal at {_format_utc_minute(refused_at)} "
            f"still postdates the issue's last edit at {_format_utc_minute(edited_at)} "
            "— not a re-scope",
        )
    reason = (
        f"#4507 auto-clear: refusal recorded {_format_utc_minute(refused_at)} predates "
        f"the issue's own last edit at {_format_utc_minute(edited_at)} — treated as a "
        "#3164 re-scope"
    )
    return RescopeClearEvidence(
        True,
        f"{repo_name}#{issue_number}: {reason}",
        assignment_id=assignment.assignment_id,
        reason=reason,
    )


def _premise_refusal_rescope_candidates(rows: Sequence[StuckRow]) -> list[tuple[str, int]]:
    """``(repo_name, issue_number)`` for every drive-queue row in *rows*
    parked by :data:`queue_diagnose.CAUSE_PREMISE_REFUSAL` (#4507) —
    deduplicated, same shape as :func:`_already_done_premise_candidates`
    but with no per-repo opt-in: unlike that sweep's "was this actually
    already done" judgement call, a timestamp comparison between the
    refusal's own assignment and the issue's own GitHub metadata carries no
    judgement to opt into — it is either true or it is not, and a false
    reading already fails closed (``stale=False``) in
    :func:`rescope_clear_evidence`.
    """
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

    seen: set[tuple[str, int]] = set()
    candidates: list[tuple[str, int]] = []
    for row in rows:
        if row.queue != "drive-queue" or row.cause != queue_diagnose.CAUSE_PREMISE_REFUSAL:
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None or parsed in seen:
            continue
        seen.add(parsed)
        candidates.append(parsed)
    return candidates


def run_rescope_clear_sweep(
    rows: Sequence[StuckRow],
    *,
    config: Any,
    board: Board | None = None,
    dry_run: bool = False,
    exclude: Collection[tuple[str, int]] = (),
    evidence_fetcher: Callable[[str, int], RescopeClearEvidence] | None = None,
    clearer: Callable[[str, str], None] | None = None,
    requeuer: Callable[[str, int], Mapping[str, Any]] | None = None,
    record: Callable[[dict], None] | None = None,
    block_log_record: Callable[[list[dict]], int] | None = None,
) -> list[dict]:
    """#4507: for every :data:`queue_diagnose.CAUSE_PREMISE_REFUSAL`
    candidate (:func:`_premise_refusal_rescope_candidates`) not in
    *exclude*, clear a refusal :func:`rescope_clear_evidence` confirms
    predates the issue's own latest edit — recording the operator-shaped
    assertion `coord drive-queue clear-refusal` would, then requeuing the
    row exactly as the `remove`+`add` it would otherwise take by hand.

    *exclude* is ``(repo_name, issue_number)`` pairs this round's
    already-done/duplicate-citation sweeps (#4261/#4482) already closed —
    computed by the caller BEFORE this sweep runs, so this never spends a
    `clear-refusal`+requeue write on an issue that round just closed out
    from under it.

    *dry_run* is never a hard skip (:func:`rescope_clear_evidence` is
    read-only) — mirrors :func:`run_already_done_verify_sweep`'s own
    posture: a dry-run call still runs the comparison and reports
    ``"would-requeue"`` instead of mutating anything.

    Returns one dict per candidate whose evidence reads stale —
    ``{"repo", "issue", "action", "detail"}``, *action* one of
    ``"requeued"``, ``"would-requeue"``, ``"clear-failed"``,
    ``"requeue-failed"``, ``"requeue-noop"``. Reported onto
    :attr:`SweepReport.rescope_clear` by :func:`run_sweep`, which withdraws
    only the ``"requeued"`` keys from the ordinary tier/alert path — the
    same "withdraw only what this round confirmed" rule every other
    pre-pass in :func:`run_sweep` follows. A candidate whose evidence never
    confirms a re-scope is left in the ordinary row walk so the #3164 alert
    keeps firing exactly as it did before this sweep existed.

    On a CONFIRMED requeue, also appends `coord.block_log.
    rescope_clear_resolution_event` — closing the episode `block_log`
    opened when this row first parked, so a LATER read of that log (``coord
    drive-queue block-log``, #2235's own corpus) sees this stall as
    resolved rather than open forever. Best-effort, same posture as every
    other `block_log` write in this codebase (the module's own docstring:
    "recording must never change a decision") — a failure here is logged,
    never raised, and never undoes the requeue this round already
    confirmed.

    *evidence_fetcher*/*clearer*/*requeuer*/*record*/*block_log_record*
    default to :func:`rescope_clear_evidence`/`coord.state.
    mark_premise_rechecked`/`coord.board_doctor_permissions.
    sweep_drive_queue_requeue`/`coord.state.record_board_doctor_decision`/
    `coord.block_log.record`; all five are injectable so a test never needs
    a live `gh` call, a real board, a real drive-queue write, or a real
    block-log append.
    """
    fetch_evidence = evidence_fetcher or (
        lambda repo_name, issue_number: rescope_clear_evidence(
            repo_name, issue_number, config=config,
            board=board if board is not None else _build_board_once(),
        )
    )

    def _default_clear(assignment_id: str, reason: str) -> None:
        from coord.state import mark_premise_rechecked  # noqa: PLC0415

        mark_premise_rechecked(assignment_id, reason)

    def _default_requeue(repo_name: str, issue_number: int) -> Mapping[str, Any]:
        from coord.board_doctor_permissions import sweep_drive_queue_requeue  # noqa: PLC0415

        return sweep_drive_queue_requeue(repo_name, issue_number)

    clear = clearer or _default_clear
    requeue = requeuer or _default_requeue

    from coord.state import record_board_doctor_decision  # noqa: PLC0415

    do_record = record or record_board_doctor_decision

    def _default_block_log_record(events: list[dict]) -> int:
        from coord import block_log  # noqa: PLC0415

        return block_log.record(events)

    log_block = block_log_record or _default_block_log_record

    results: list[dict] = []
    for repo_name, issue_number in _premise_refusal_rescope_candidates(rows):
        if (repo_name, issue_number) in exclude:
            continue
        evidence = fetch_evidence(repo_name, issue_number)
        if not evidence.stale:
            continue

        key = f"{repo_name}#{issue_number}"
        if dry_run:
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "would-requeue", "detail": evidence.detail,
            })
            continue

        try:
            clear(evidence.assignment_id or "", evidence.reason)
        except Exception as exc:  # noqa: BLE001 — recorded, never raised; the row stays for a human
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "clear-failed", "detail": str(exc),
            })
            continue

        try:
            requeue_result = requeue(repo_name, issue_number)
        except Exception as exc:  # noqa: BLE001 — recorded, never raised; the refusal is
            # already cleared above, so the next sweep's own attempt (or an
            # operator's `remove`+`add`) picks up right where this one left
            # off rather than re-asserting a claim that already landed.
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "requeue-failed", "detail": str(exc),
            })
            continue

        if not requeue_result.get("requeued"):
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "requeue-noop",
                "detail": str(requeue_result.get("detail") or ""),
            })
            continue

        do_record({
            "queue": "drive-queue",
            "key": key,
            "cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
            "tier": TIER_AUTO,
            "action": ACTION_RESCOPE_REQUEUED,
            "count": 0,
            "escalated": False,
            "confidence": queue_diagnose.CONFIDENCE_HIGH,
            "evidence": [evidence.detail],
            "dry_run": False,
        })
        try:
            from coord.block_log import rescope_clear_resolution_event  # noqa: PLC0415
            from coord.commands.drive_queue import _local_host_id  # noqa: PLC0415

            log_block([rescope_clear_resolution_event(key, host=_local_host_id())])
        except Exception:  # noqa: BLE001 — observability only, never undoes the requeue above
            _log.warning(
                "board-doctor: rescope-clear block-log append failed for %s", key,
                exc_info=True,
            )
        results.append({
            "repo": repo_name, "issue": issue_number,
            "action": "requeued", "detail": evidence.detail,
        })
    return results


def _build_board_once() -> Board:
    from coord.state import build_board  # noqa: PLC0415

    return build_board()


# ── #4512: auto-file a code-coordinator issue for a recurring cause ────────
#
# `coord.board_doctor_autofile` owns the generic mechanism (fingerprint,
# dedup, cap, file/comment/queue); this section owns the ONE thing that
# module deliberately knows nothing about — which already-recorded decision
# (cause, action) pairs correspond to one of its allowlisted coordinator-side
# causes. The mapping below is a starting point, not exhaustive: a decision
# shape this build has not yet learned to recognise simply never becomes a
# candidate, the same closed-allowlist posture the sweep itself follows.

#: A short, stable "where to look" location per recognised cause — the
#: issue body's own `## Where to look` section, and the text
#: :func:`board_doctor_autofile.fingerprint` hashes (never the raw decision,
#: which carries a per-row key/timestamp that would fragment one recurring
#: bug into many fingerprints).
_COORD_BUG_LOCATION: dict[str, str] = {
    board_doctor_autofile.CAUSE_STALE_VERDICT: (
        "coord/board_doctor.py: a row reclassified queue_diagnose."
        "CAUSE_TEST_STALE keeps re-alerting — the Test verdict the board "
        "holds disagrees with live state and nothing resolves it"
    ),
    board_doctor_autofile.CAUSE_CEILING_SPENT_BY_INFRA_DEATH: (
        "coord/board_doctor.py: _reclassify_ceiling_blocked's "
        "CAUSE_CEILING_BLOCKED_MERGEABLE — live evidence reads completely "
        "clear but the row already gave up on the #2972 fix-round ceiling"
    ),
    board_doctor_autofile.CAUSE_REFUSAL_PREDATES_RESCOPE: (
        "coord/board_doctor.py: run_rescope_clear_sweep / "
        "rescope_clear_evidence — the same key keeps being cleared and "
        "requeued under ACTION_RESCOPE_REQUEUED"
    ),
    board_doctor_autofile.CAUSE_STUCK_UNCLASSIFIABLE: (
        "coord/queue_diagnose.py: a row keeps landing on CAUSE_UNKNOWN — "
        "the diagnosis rules abstained sweep after sweep, with no rule in "
        "this build able to name what is actually blocking it"
    ),
}


def _coord_bug_cause_for_decision(item: Mapping[str, Any]) -> str | None:
    """The :data:`board_doctor_autofile.AUTO_FILE_ALLOWLIST` member *item*
    (one row from ``coord.state.board_doctor_decisions``) is evidence of,
    or ``None`` when this build recognises no such mapping for it.

    A plain ``(queue_diagnose.CAUSE_PREMISE_REFUSAL, action="converged-noop")``
    decision is deliberately NOT mapped to a coordinator bug:
    :func:`coord.board_doctor_policy.policy_tier_of` always routes this
    cause to :data:`TIER_ALERT` (it is a terminal, human-decided park —
    see that policy's own docstring), so ``sweep``'s `"converged-noop"`
    for it only ever means "already escalated, the exponential backoff
    window has not elapsed yet" — the ordinary quiescent state between
    the alert tier's own re-alerts, not a dispatcher that silently gave
    up. Every row on this terminal cause reaches this state on every
    sweep it stays unresolved, so mapping it here would auto-file a
    "recurring coordinator bug" for the expected, by-design wait on a
    human to rescope/close the issue (see ``_alert_resolution`` above for
    the human-facing remedy, which already fires on its own schedule).
    Only :data:`ACTION_RESCOPE_REQUEUED` — the #4507 rescope-clear sweep
    actually touching the SAME key more than once — is evidence of an
    actual coordinator-side defect (:data:`board_doctor_autofile.
    CAUSE_REFUSAL_PREDATES_RESCOPE` below).

    :data:`queue_diagnose.CAUSE_UNKNOWN` maps unconditionally (#4557), with
    no *action* gate: every decision this build ever records for that cause
    already carries its own consecutive-sweep streak in ``count`` (the same
    per-row counter every other cause's decision carries), so
    :func:`board_doctor_autofile.run_autofile_sweep`'s own streak/fingerprint
    grouping is what decides whether this particular row (or a second,
    distinct row sharing the fingerprint) has been stuck long enough to
    escalate — this function only has to name the mapping, never re-count.
    """
    cause = str(item.get("cause") or "")
    action = str(item.get("action") or "")
    if cause == queue_diagnose.CAUSE_TEST_STALE:
        return board_doctor_autofile.CAUSE_STALE_VERDICT
    if cause == CAUSE_CEILING_BLOCKED_MERGEABLE:
        return board_doctor_autofile.CAUSE_CEILING_SPENT_BY_INFRA_DEATH
    if cause == queue_diagnose.CAUSE_PREMISE_REFUSAL and action == ACTION_RESCOPE_REQUEUED:
        return board_doctor_autofile.CAUSE_REFUSAL_PREDATES_RESCOPE
    if cause == queue_diagnose.CAUSE_UNKNOWN:
        return board_doctor_autofile.CAUSE_STUCK_UNCLASSIFIABLE
    return None


def _continuous_streak_run(
    entries: Sequence[tuple[float, Mapping[str, Any]]],
) -> list[tuple[float, Mapping[str, Any]]]:
    """*entries* — every decision for ONE ``(repo, issue, cause)`` key,
    sorted ascending by ``ts`` — narrowed to the unbroken run ending at the
    LAST entry: walking backward, each earlier entry's own ``count`` must
    be exactly one less than the entry after it to still belong to the
    same streak as the latest decision. A gap (a ``count`` that is not a
    plain continuation — the streak was cleared and restarted at some
    point inside the window) stops the walk there; entries before the gap
    belong to an earlier, distinct streak and are dropped (#4565 review:
    the earliest ``ts`` of the group's LATEST decisions is not the same
    thing as when the current streak actually began).
    """
    if not entries:
        return []
    run = [entries[-1]]
    expected = int(entries[-1][1].get("count") or 0) - 1
    for ts, item in reversed(entries[:-1]):
        count = int(item.get("count") or 0)
        if count != expected:
            break
        run.append((ts, item))
        expected = count - 1
    run.reverse()
    return run


def coord_bug_autofile_candidates(
    decisions: Sequence[Mapping[str, Any]],
) -> list[board_doctor_autofile.CoordBugIncident]:
    """*decisions* (``coord.state.board_doctor_decisions``' own shape),
    filtered down to :class:`~coord.board_doctor_autofile.CoordBugIncident`
    objects for every row :func:`_coord_bug_cause_for_decision` recognises.

    A decision whose ``key`` does not parse as ``repo#issue`` is dropped —
    a merge-queue row keyed some other way is not a shape this sweep's
    detail-location mapping was built against.

    One incident per ``(repo, issue, cause)`` — the LATEST decision for
    that combination wins (#4512 review: a stuck row's own `count=37`
    escalation streak used to add one near-identical incident line per
    decision in the 24h window, not one per genuinely distinct row). The
    incident's own ``ts`` is that latest decision's moment, but its
    *streak_start* and *streak_ts* (#4565) carry the full unbroken run
    leading up to it — :func:`_continuous_streak_run` above — so a later
    "was this already fixed" check can compare a closed fix's own landing
    time against when the CURRENT streak actually began, and count real
    sweeps rather than distinct rows past that fix.
    """
    from coord.state import board_doctor_decision_ts  # noqa: PLC0415

    by_key: dict[tuple[str, int, str], list[tuple[float, Mapping[str, Any]]]] = {}
    for item in decisions:
        bug_cause = _coord_bug_cause_for_decision(item)
        if bug_cause is None:
            continue
        key = str(item.get("key") or "")
        repo_name, sep, issue_str = key.partition("#")
        if not sep:
            continue
        try:
            issue_number = int(issue_str)
        except ValueError:
            continue
        ts = board_doctor_decision_ts(dict(item)) or 0.0
        dedup_key = (repo_name, issue_number, bug_cause)
        by_key.setdefault(dedup_key, []).append((ts, item))

    out: list[board_doctor_autofile.CoordBugIncident] = []
    for (repo_name, issue_number, bug_cause), entries in by_key.items():
        entries.sort(key=lambda pair: pair[0])
        ts, item = entries[-1]
        streak_run = _continuous_streak_run(entries)
        streak_start = streak_run[0][0] if streak_run else ts
        streak_ts = tuple(run_ts for run_ts, _run_item in streak_run)
        out.append(
            board_doctor_autofile.CoordBugIncident(
                repo=repo_name,
                issue=issue_number,
                queue=str(item.get("queue") or "drive-queue"),
                cause=bug_cause,
                detail=_COORD_BUG_LOCATION.get(bug_cause, bug_cause),
                journal_line=(
                    f"cause={item.get('cause')} action={item.get('action')} "
                    f"count={item.get('count')}"
                ),
                ts=ts,
                streak=int(item.get("count") or 0),
                streak_start=streak_start,
                streak_ts=streak_ts,
            )
        )
    return out


def _coordinator_repo_name(config: Any) -> str | None:
    """The local ``coordinator.yml`` repo name whose GitHub slug ends in
    ``code-coordinator`` — i.e. this very codebase, never a downstream repo
    the sweep happens to be investigating. ``None`` when no configured
    repo matches (the auto-file sweep stays disarmed against a config that
    never declares this repo at all, e.g. a minimal test fixture)."""
    for repo_cfg in getattr(config, "repos", None) or ():
        github = str(getattr(repo_cfg, "github", "") or "")
        if github.rsplit("/", 1)[-1] == "code-coordinator":
            return repo_cfg.name
    return None


def run_coord_bug_autofile_sweep(
    *,
    config: Any,
    window_hours: float = 24.0,
    now: datetime | None = None,
    decisions: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Production wiring for :func:`board_doctor_autofile.run_autofile_sweep`
    (#4512): read the recent decision log, map it onto the auto-file
    module's own cause vocabulary, and dispatch.

    *decisions* is injectable for a test; a real call reads
    ``coord.state.board_doctor_decisions(since=...)`` over the last
    *window_hours*. Returns ``[]`` with no read or write at all when this
    config has no :func:`_coordinator_repo_name` match, or when
    ``board_doctor.auto_file.enabled`` is off.

    Wires ``resolve_row_github_repo`` to :func:`_github_slug` against this
    SAME *config* — a triggering incident's own ``repo`` is the local
    ``coordinator.yml`` name (e.g. ``quadraui``), and the "tracked as #N"
    comment :mod:`coord.board_doctor_autofile` posts back on that row's
    issue needs ITS GitHub slug, never the coordinator repo's own.
    """
    board_doctor_cfg = getattr(config, "board_doctor", None)
    auto_file_cfg = getattr(board_doctor_cfg, "auto_file", None)
    if auto_file_cfg is not None and not getattr(auto_file_cfg, "enabled", True):
        return []
    coordinator_repo = _coordinator_repo_name(config)
    if coordinator_repo is None:
        return []

    moment = now or _utcnow()
    if decisions is None:
        from coord.state import board_doctor_decisions  # noqa: PLC0415

        since = moment.timestamp() - window_hours * 3600.0
        decisions = board_doctor_decisions(since=since)

    incidents = coord_bug_autofile_candidates(decisions)
    if not incidents:
        return []

    max_per_day = int(getattr(auto_file_cfg, "max_per_day", 2) if auto_file_cfg else 2)
    return board_doctor_autofile.run_autofile_sweep(
        incidents,
        coordinator_repo=coordinator_repo,
        coordinator_github_repo=_github_slug(coordinator_repo, config),
        max_per_day=max_per_day,
        now=moment.timestamp(),
        resolve_row_github_repo=lambda repo_name: _github_slug(repo_name, config),
    )


# ── #4556: generalize the #2803 stuck-verdict heal to size-triage/review ───
#
# `coord.diagnose.sweep_stuck_test_state_rows` (#2803) only ever heals a
# PARENT work row's `test_state` column from its Test-stage child's
# resolution. `coord.diagnose.sweep_stuck_finalizing_rows` (#4556) is its
# sibling for a size-triage or ordinary review LEG whose own row is wedged
# non-terminal — see that function's module-level comment for the full
# incident this closes (a size-triage leg that finished, but whose
# verdict-capture step never ran because nothing was live to notice the
# completion). This is the thin board-doctor wiring around it, mirroring
# :func:`run_coord_bug_autofile_sweep`'s own "thin production entry point
# over a pure diagnose-layer sweep" shape.


def run_stuck_finalizing_heal_sweep(
    *,
    config: Any,
    board: Board | None = None,
    now: float | None = None,
    dry_run: bool = False,
    sweep_fn: Callable[..., Sequence[Any]] | None = None,
) -> list[dict[str, Any]]:
    """The board-doctor-callable counterpart to
    :func:`coord.diagnose.sweep_stuck_finalizing_rows` — the "runnable
    against the real stuck rows" entry point #4556 asks for, so an operator
    never has to hand-roll a one-off script to reconcile a row this heal
    already knows how to recognize.

    *board* defaults to a fresh :func:`_build_board_once` read — the same
    one-shot builder :func:`run_coord_bug_autofile_sweep` and friends use —
    so this is runnable standalone, with no drive-queue :func:`collect_rows`
    pass required first. *sweep_fn* defaults to
    :func:`coord.diagnose.sweep_stuck_finalizing_rows` itself and is
    injectable so a test never needs a live board, a live agent, or a
    GitHub token.

    Returns one dict per row the sweep healed (or, in a dry run, WOULD
    heal) — ``{"repo", "issue", "assignment_id", "action", "detail"}``,
    mirroring :func:`run_rescope_clear_sweep`'s own plain-dict return shape
    rather than the heavier :class:`StuckRow`/:class:`Decision` machinery
    :func:`sweep` uses — this never touches the drive-queue convergence/
    escalation counters that machinery owns, since the row it heals isn't a
    drive-queue row at all.

    Gated by ``config.pipeline.auto_heal_stuck_finalizing`` (**default
    ``True``**, mirroring ``auto_heal_stuck_test_state`` — see that field's
    docstring): set ``false`` to require a human to run this sweep (or
    ``coord diagnose --reset``) by hand instead. This is the call
    :func:`run_sweep` makes every plain (non-mechanical, non-dry-run) round,
    which is what actually puts this heal on the fleet's clock — see the
    module comment above :func:`run_stuck_finalizing_heal_sweep`'s own
    definition for why nothing else on that clock already covered it.
    """
    if not getattr(config.pipeline, "auto_heal_stuck_finalizing", True):
        return []

    from coord.diagnose import sweep_stuck_finalizing_rows  # noqa: PLC0415

    run_sweep = sweep_fn or sweep_stuck_finalizing_rows
    live_board = board if board is not None else _build_board_once()
    healed = run_sweep(live_board, config, now=now, dry_run=dry_run)
    return [
        {
            "repo": heal.repo_name,
            "issue": heal.issue_number,
            "assignment_id": heal.assignment_id,
            "action": heal.action,
            "detail": heal.detail,
        }
        for heal in healed
    ]


# ── #4261: verify-and-close an already-done premise refusal ────────────────
#
# A #3164 premise refusal is parked terminal — `_alert_resolution` pages it
# every sweep forever, since nothing on the board signals when the named
# prerequisite lands. #3931 folded in a NARROWER shape of the same refusal:
# the worker's own finding that the requested behaviour is already shipped,
# not that a prerequisite is missing. That shape needs no operator judgement
# at all, only verification — so this section independently re-confirms it
# (never trusts the worker's own say-so) and, only on a confirmed pass,
# closes the issue and clears the row — the two-week overnight stall this
# issue is about.

#: :func:`run_already_done_verify_sweep`'s own `board_doctor_log` action for
#: a row it actually closed. Distinct from `ACTION_REFILE_SUPERSEDED` and
#: friends in `coord.board_doctor_followthrough` — this disposition belongs
#: to this module, not that one, since it never reads/writes a followthrough
#: plan.
ACTION_ALREADY_DONE_VERIFIED_CLOSED = "already-done-verified-closed"

#: The heading `coord.comments.format_refused_premise` appends the worker's
#: own final message under, when one was given. Read back here rather than
#: re-deriving a second time how that comment is laid out (#2096: one
#: question, one answer) — `coord.comments` owns the WRITE side, this is the
#: matching READ.
_WORKER_NOTE_HEADING_RE = re.compile(r"^###\s*Worker note\s*$\n(?P<note>.*)", re.MULTILINE | re.DOTALL)

#: An issue's own `## Acceptance` section, up to the next top-level heading
#: (or end of body). Used only to pull out test file paths the issue itself
#: names, so verification can run them in addition to the repo's configured
#: `test_command` — never to re-derive acceptance semantics beyond that.
_ACCEPTANCE_SECTION_RE = re.compile(
    r"^##\s*Acceptance\b(?P<section>.*?)(?=^##\s|\Z)", re.MULTILINE | re.DOTALL,
)
#: A path-shaped token ending in `.py`, optionally with a `::NodeId` pytest
#: selector — e.g. `tests/test_board_doctor.py` or
#: `tests/test_board_doctor.py::TestFoo::test_bar`.
_ACCEPTANCE_TEST_PATH_RE = re.compile(r"[\w./-]+\.py(?:::[\w:\[\]-]+)?")


def _premise_refusal_worker_note(repo_name: str, issue_number: int, *, config: Any) -> str | None:
    """The worker's own final message from the LAST #3164 `refused_premise`
    GitHub comment on *repo_name*#*issue_number*, or ``None`` when no such
    comment exists (or it carries no "### Worker note" section — a refusal
    whose worker gave no reason text at all, which
    :func:`coord.comments.format_refused_premise` never appends a heading
    for).

    Reads the issue's live comments (`coord.github_ops.get_issue_comments`)
    rather than any board/queue column: the worker's own reason text
    (`coord.notify`'s `entry.get("premise_refusal_reason")`) is posted to
    GitHub at refusal time and nowhere else durable survives the reap tick
    that produced it — the drive-queue row's own `last_reason` is only the
    generic `coord.drive.decide` park message, never the worker's prose (see
    this module's own module docstring for the #4261 incident this gap
    caused). Last match wins, same "a restated final message overrides an
    earlier one" precedent as `coord.worker_events.parse_work_outcome`.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.comments import EVENT_REFUSED_PREMISE, parse_marker  # noqa: PLC0415

    github_repo = _github_slug(repo_name, config)
    try:
        comments = github_ops.get_issue_comments(github_repo, issue_number)
    except Exception:  # noqa: BLE001 — unreachable reads as "no evidence"
        return None

    note: str | None = None
    for comment in comments:
        body = comment.get("body") or ""
        marker = parse_marker(body)
        if marker is None or marker.event != EVENT_REFUSED_PREMISE:
            continue
        match = _WORKER_NOTE_HEADING_RE.search(body)
        note = match.group("note").strip() if match else None
    return note or None


def already_done_premise_evidence(
    repo_name: str, issue_number: int, *, config: Any,
) -> tuple[str | None, str]:
    """``(outcome, note)`` for *repo_name*#*issue_number*'s most recent
    #3164 premise refusal (#4261).

    *outcome* is whatever :func:`coord.worker_events.classify_zero_commit_
    outcome` returns for the worker's own note text — re-running the SAME
    classifier the original reap used on the SAME text it used, rather than
    a second, independently-maintained "does this look already-done" guess
    (#2096: one question, one answer). ``"already_done"`` is the only value
    this sweep ever acts on; every other value (``"premise"`` — a named
    missing prerequisite, ``None`` — no comment, no note, or an unreadable
    comment) means "keep today's alert", per #4261's own fix description.

    *note* is the worker's own text (possibly empty), returned alongside so
    a caller can quote it verbatim into the closing comment without a
    second GitHub read.
    """
    from coord.worker_events import classify_zero_commit_outcome  # noqa: PLC0415

    note = _premise_refusal_worker_note(repo_name, issue_number, config=config)
    if not note:
        return None, ""
    return classify_zero_commit_outcome(note), note


def acceptance_test_targets(issue_body: str | None) -> tuple[str, ...]:
    """Test file paths (optionally ``::NodeId``-qualified) named inside
    *issue_body*'s own ``## Acceptance`` section, de-duplicated and in
    first-seen order — ``()`` when there is no such section or it names no
    test file (#4261).
    """
    if not issue_body:
        return ()
    match = _ACCEPTANCE_SECTION_RE.search(issue_body)
    if not match:
        return ()
    seen: list[str] = []
    for found in _ACCEPTANCE_TEST_PATH_RE.finditer(match.group("section")):
        path = found.group(0)
        if path not in seen:
            seen.append(path)
    return tuple(seen)


def _already_done_verify_command(test_command: str, targets: Sequence[str]) -> str:
    """*test_command*, with *targets* appended as extra arguments when both
    are non-empty and *test_command* looks like a ``pytest`` invocation —
    the one test runner in this fleet (and this repo) that accepts specific
    file paths alongside its normal discovery run. A *test_command* that
    does not mention ``pytest`` is returned unchanged: appending unknown
    arguments to an arbitrary shell command (e.g. a ``make``/``cargo``
    target) risks breaking it rather than narrowing it, and this function
    must never turn a real verification into a false refutation.
    """
    if not targets or "pytest" not in test_command:
        return test_command
    import shlex  # noqa: PLC0415

    extra = " ".join(shlex.quote(t) for t in targets)
    return f"{test_command} {extra}"


@dataclass(frozen=True)
class AlreadyDoneVerification:
    """One #4261 independent re-confirmation of an already-done premise
    refusal. ``confirmed`` mirrors
    :attr:`coord.confirm_test.ConfirmationResult.confirmed` exactly — it is
    never set from the worker's own claim, only from a build+test run this
    function itself just took."""

    confirmed: bool
    detail: str
    commit_sha: str = ""


def verify_already_done_premise(
    repo_name: str,
    issue_number: int,
    *,
    config: Any,
    issue_body: str | None = None,
    confirm: Callable[..., Any] | None = None,
) -> AlreadyDoneVerification:
    """Independently re-run *repo_name*'s own build+test at its default
    branch HEAD — plus, when named, the issue's own ``## Acceptance`` test
    files — before #4261 ever lets a sweep close an issue on a worker's
    say-so.

    Delegates the actual checkout/build/test lifecycle to
    :func:`coord.confirm_test.confirm_branch` (default; *confirm* is the
    test seam) — the SAME out-of-band confirmation `coord.notify` already
    uses to check a worker's claimed Test-stage verdict, run here against
    the repo's *default_branch* instead of a feature branch. Never
    re-derives `ci_command`/`test_command` precedence itself: the shell-
    runner seam `confirm_branch` already threads through
    (`coord.revalidate._shell_runner`'s own shape) hands this function the
    command confirm_branch itself resolved, so :func:`_already_done_verify_
    command` only ever augments that SAME string with the acceptance
    targets, never a second, independently-resolved one.

    ``confirmed=False`` for every outcome `confirm_branch` itself would not
    call `confirmed` — a setup failure (no repo config, no local checkout,
    no `test_command`), a timeout, or a genuine build/suite failure — fails
    CLOSED, same posture as every other "may this sweep act" gate in this
    module.
    """
    from coord.confirm_test import confirm_branch  # noqa: PLC0415
    from coord.revalidate import _shell_runner  # noqa: PLC0415

    confirm_fn = confirm or confirm_branch
    repo_cfg = config.repo(repo_name) if config is not None else None
    branch = (getattr(repo_cfg, "default_branch", None) or "main") if repo_cfg is not None else "main"
    targets = acceptance_test_targets(issue_body)

    def _runner(command: str, cwd: Any, timeout: int):
        return _shell_runner(_already_done_verify_command(command, targets), cwd, timeout)

    result = confirm_fn(repo_name, branch, config, runner=_runner)
    if not result.confirmed:
        return AlreadyDoneVerification(
            False,
            result.reason or (
                f"{repo_name}#{issue_number}: verification did not confirm "
                "the suite passing"
            ),
        )

    from coord import github_ops  # noqa: PLC0415

    try:
        sha = github_ops.get_branch_sha(_github_slug(repo_name, config), branch) or ""
    except Exception:  # noqa: BLE001 — a missing sha never invalidates a confirmed pass
        sha = ""
    extra = f" plus named acceptance file(s) {', '.join(targets)}" if targets else ""
    detail = (
        f"independently re-ran `{result.command or 'the suite'}` at "
        f"origin/{branch}{extra} and it passed"
    )
    return AlreadyDoneVerification(True, detail, sha)


def _already_done_premise_candidates(
    rows: Sequence[StuckRow], *, config: Any,
) -> list[tuple[str, int]]:
    """``(repo_name, issue_number)`` for every drive-queue row in *rows*
    parked by :data:`queue_diagnose.CAUSE_PREMISE_REFUSAL` whose repo has
    opted into ``board_doctor.auto_close_already_done`` (#4261) —
    deduplicated, same shape as :func:`_ceiling_blocked_integration_red_
    candidates`. The opt-in is checked HERE, before any `gh` call this
    sweep would otherwise spend confirming already-done evidence — a repo
    that has not opted in gets exactly today's alert-only behaviour with
    zero extra reads.
    """
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

    seen: set[tuple[str, int]] = set()
    candidates: list[tuple[str, int]] = []
    for row in rows:
        if row.queue != "drive-queue" or row.cause != queue_diagnose.CAUSE_PREMISE_REFUSAL:
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None or parsed in seen:
            continue
        repo_name, _issue_number = parsed
        repo_cfg = config.repo(repo_name) if config is not None else None
        if repo_cfg is None or not repo_cfg.board_doctor.auto_close_already_done:
            continue
        seen.add(parsed)
        candidates.append(parsed)
    return candidates


def run_already_done_verify_sweep(
    rows: Sequence[StuckRow],
    *,
    config: Any,
    dry_run: bool = False,
    evidence_fetcher: Callable[[str, int], tuple[str | None, str]] | None = None,
    verifier: Callable[[str, int, str | None], AlreadyDoneVerification] | None = None,
    closer: Callable[[str, int, str], None] | None = None,
    remover: Callable[[str, int], bool] | None = None,
    record: Callable[[dict], None] | None = None,
) -> list[dict]:
    """#4261: for every opted-in, premise-refusal candidate (:func:`_already
    _done_premise_candidates`), read the worker's own evidence and, ONLY
    when it tags the refusal already-done, independently re-verify it —
    closing the issue, clearing the drive-queue row, and recording an audit
    row only on a confirmed pass.

    Never acts on a candidate whose evidence is absent or names a missing
    prerequisite instead (*evidence_fetcher* returns anything other than
    ``"already_done"``) — that row is left exactly where it was for the
    ordinary alert tier, per #4261's own fix description ("a premise
    refusal that says a prerequisite is missing stays alert-only").

    *dry_run* still runs the (read-only) evidence fetch and verification —
    unlike the hard `dry_run` skips elsewhere in this module, there is a
    real dry-run answer to give here — but reports ``"would-close"``
    instead of calling *closer*/*remover*/*record*, mirroring
    :func:`run_pending_refile_close_sweep`'s own ``"would-close"`` posture.

    Returns one dict per candidate whose evidence reads already-done —
    ``{"repo", "issue", "action", "detail"}`` with *action* one of
    ``"closed"``, ``"would-close"``, ``"verify-failed"``, ``"close-
    failed"``. Reported onto :attr:`SweepReport.already_done_verify` by
    :func:`run_sweep`, which withdraws only the ``"closed"`` keys from the
    ordinary tier/alert path — exactly the same "withdraw only what this
    round confirmed" rule :func:`run_base_sync_fix_ceiling_sweep` already
    follows.

    *evidence_fetcher*/*verifier*/*closer*/*remover*/*record* default to
    :func:`already_done_premise_evidence`/:func:`verify_already_done_
    premise`/`coord.github_ops.close_issue`/`coord.state.
    dequeue_drive_queue`/`coord.state.record_board_doctor_decision`; all
    five are injectable so a test never needs a live `gh` call, a real git
    checkout, or a real drive-queue write.
    """
    from coord import github_ops  # noqa: PLC0415

    fetch_evidence = evidence_fetcher or (
        lambda repo_name, issue_number: already_done_premise_evidence(
            repo_name, issue_number, config=config,
        )
    )
    verify = verifier or (
        lambda repo_name, issue_number, issue_body: verify_already_done_premise(
            repo_name, issue_number, config=config, issue_body=issue_body,
        )
    )

    def _default_close(repo_name: str, issue_number: int, comment: str) -> None:
        github_ops.close_issue(_github_slug(repo_name, config), issue_number, comment=comment)

    def _default_remove(repo_name: str, issue_number: int) -> bool:
        from coord.state import dequeue_drive_queue  # noqa: PLC0415

        # operator=False: this is an automated sweep's own self-heal, not a
        # human's decision -- the stranded-prereq guard reads this record to
        # tell the two apart.
        result = dequeue_drive_queue(repo_name, issue_number, operator=False)
        return bool(result.get("removed"))

    close = closer or _default_close
    remove = remover or _default_remove

    from coord.state import record_board_doctor_decision  # noqa: PLC0415

    do_record = record or record_board_doctor_decision

    results: list[dict] = []
    for repo_name, issue_number in _already_done_premise_candidates(rows, config=config):
        outcome, note = fetch_evidence(repo_name, issue_number)
        if outcome != "already_done":
            # #4261 fix: no already-done evidence (no comment, no note, or
            # a named missing prerequisite instead) — keep today's alert.
            continue

        key = f"{repo_name}#{issue_number}"
        try:
            issue = github_ops.get_issue(_github_slug(repo_name, config), issue_number)
        except Exception:  # noqa: BLE001 — best-effort body fetch only
            issue = {}
        issue_body = issue.get("body") if isinstance(issue, dict) else None

        verification = verify(repo_name, issue_number, issue_body)
        if not verification.confirmed:
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "verify-failed", "detail": verification.detail,
            })
            continue

        detail = f"{key}: already-done premise refusal verified — {verification.detail}"
        if dry_run:
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "would-close", "detail": detail,
            })
            continue

        comment = (
            "## Board doctor: verified already-done\n\n"
            "A worker's own `refused_premise` finding on this issue reported "
            "the work is already done. Board-doctor independently "
            f"re-confirmed that at this repo's default branch HEAD"
            f"{f' (`{verification.commit_sha}`)' if verification.commit_sha else ''}: "
            f"{verification.detail}\n\n"
            "### Worker's own evidence\n"
            f"{note}\n"
        )
        try:
            close(repo_name, issue_number, comment)
        except Exception as exc:  # noqa: BLE001 — recorded, never raised; the row stays for a human
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "close-failed", "detail": str(exc),
            })
            continue
        try:
            removed = remove(repo_name, issue_number)
        except Exception:  # noqa: BLE001 — best-effort: the issue is already
            # closed; a stray drive-queue row is a smaller problem than a
            # failed close, and the next sweep's own absence check (the
            # issue reads closed) still clears it without this sweep's help.
            removed = False
        do_record({
            "queue": "drive-queue",
            "key": key,
            "cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
            "tier": TIER_AUTO,
            "action": ACTION_ALREADY_DONE_VERIFIED_CLOSED,
            "count": 0,
            "escalated": False,
            "confidence": queue_diagnose.CONFIDENCE_HIGH,
            "evidence": [verification.detail, note],
            "dry_run": False,
            "removed": removed,
        })
        results.append({
            "repo": repo_name, "issue": issue_number,
            "action": "closed", "detail": detail, "removed": removed,
        })
    return results


# ── #4482: verify-and-close a duplicate-citing premise refusal ─────────────
#
# A sibling narrower shape of the #4261 already-done sweep above: a #3164
# premise refusal that refutes the issue by citing a SPECIFIC other issue or
# commit already merged on the base branch ("duplicate of #3647, already
# merged as `8413a672c`") rather than a bare, unverifiable "already
# implemented" claim. `coord.worker_events.extract_duplicate_citation`
# recognises the wording and pulls out whatever SHA/issue number the note
# names; this section independently re-confirms THAT SPECIFIC citation —
# the SHA is reachable from the base branch, or the cited issue is closed
# by a merged PR — never the worker's say-so, and never by re-running the
# whole suite (#4261's heavier verification answers a different question:
# "does the suite pass at HEAD", not "is the cited receipt real"). Only on
# a confirmed pass does this close the issue as **not planned** (a
# duplicate, not a completed deliverable) and clear the row.

#: :func:`run_duplicate_verify_sweep`'s own `board_doctor_log` action for a
#: row it actually closed — distinct from `ACTION_ALREADY_DONE_VERIFIED_
#: CLOSED` above since the evidence and verification are each a different
#: shape, even though both end in the same close+dequeue+audit disposition.
ACTION_DUPLICATE_VERIFIED_CLOSED = "duplicate-verified-closed"

#: ``gh issue close --reason`` value for a confirmed duplicate (#4482) —
#: the work is real but already landed elsewhere, not "completed" under
#: *this* issue, so GitHub's "not planned" close reason fits better than
#: its "completed" default.
_DUPLICATE_CLOSE_REASON = "not_planned"


def duplicate_citation_evidence(
    repo_name: str, issue_number: int, *, config: Any,
) -> tuple["DuplicateCitation | None", str]:
    """``(citation, note)`` for *repo_name*#*issue_number*'s most recent
    #3164 premise refusal (#4482).

    Reads the SAME worker note :func:`already_done_premise_evidence` reads
    (:func:`_premise_refusal_worker_note` — one GitHub read, re-used by
    both evidence readers rather than two independent fetches) and hands it
    to :func:`coord.worker_events.extract_duplicate_citation`, which is the
    one place that decides whether a note names a checkable SHA/issue at
    all (#2096: one question, one answer). ``citation`` is ``None`` when
    there is no comment, no note, or the note names nothing checkable —
    every one of those keeps today's park.
    """
    from coord.worker_events import extract_duplicate_citation  # noqa: PLC0415

    note = _premise_refusal_worker_note(repo_name, issue_number, config=config)
    if not note:
        return None, ""
    return extract_duplicate_citation(note, own_issue_number=issue_number), note


def verify_duplicate_citation(
    repo_name: str,
    issue_number: int,
    citation: "DuplicateCitation",
    *,
    config: Any,
) -> AlreadyDoneVerification:
    """Independently re-confirm *citation* — never the worker's own claim —
    against *repo_name*'s real history/GitHub state (#4482).

    Tries the cited commit SHA first (:func:`coord.github_ops.
    is_commit_reachable_from_branch` against the repo's own
    *default_branch*) when one was given — the strongest, most direct
    receipt — and only falls back to the cited issue number
    (:func:`coord.github_ops.issue_closed_by_merged_pr`) when the SHA check
    is absent or itself inconclusive. ``confirmed=False`` for every outcome
    neither check positively confirms (no citation at all, a ``gh``
    failure, a SHA that is NOT reachable, an issue that is NOT closed by a
    merged PR) — fails CLOSED, same posture as every other "may this sweep
    act" gate in this module.

    The cited SHA is first compared against the branch's OWN current tip
    (:func:`coord.github_ops.get_branch_sha`) and skipped — falling through
    to the issue-number check instead of confirming — when it IS the tip
    (full match or an abbreviation of it either way): the tip is always
    trivially "reachable from itself", so a note that merely quotes the
    commit a worker happened to run on (e.g. "worker on `b58b11dc73a1`",
    next to unrelated "already on develop" wording) would otherwise verify
    without ever confirming anything about the cited duplicate. A `gh`
    failure here (``get_branch_sha`` returns ``None``) skips this guard
    rather than blocking the ordinary reachability check below.
    """
    from coord import github_ops  # noqa: PLC0415

    repo_cfg = config.repo(repo_name) if config is not None else None
    branch = (getattr(repo_cfg, "default_branch", None) or "main") if repo_cfg is not None else "main"
    github_repo = _github_slug(repo_name, config)

    tip_sha = github_ops.get_branch_sha(github_repo, branch)
    sha_is_branch_tip = bool(
        citation.sha and tip_sha
        and (
            tip_sha.lower().startswith(citation.sha.lower())
            or citation.sha.lower().startswith(tip_sha.lower())
        )
    )

    if citation.sha and not sha_is_branch_tip:
        reachable = github_ops.is_commit_reachable_from_branch(github_repo, branch, citation.sha)
        if reachable:
            return AlreadyDoneVerification(
                True,
                f"commit `{citation.sha}` is reachable from `origin/{branch}`",
                citation.sha,
            )

    if citation.issue_number is not None:
        merge_sha = github_ops.issue_closed_by_merged_pr(github_repo, citation.issue_number)
        if merge_sha:
            return AlreadyDoneVerification(
                True,
                f"#{citation.issue_number} is closed by a merged PR (`{merge_sha}`)",
                merge_sha,
            )

    detail_parts = []
    if citation.sha and sha_is_branch_tip:
        detail_parts.append(
            f"commit `{citation.sha}` is just `origin/{branch}`'s own current "
            "tip, which proves nothing about the cited duplicate"
        )
    elif citation.sha:
        detail_parts.append(f"commit `{citation.sha}` is not confirmed reachable from `origin/{branch}`")
    if citation.issue_number is not None:
        detail_parts.append(f"#{citation.issue_number} is not confirmed closed by a merged PR")
    detail = (
        "; ".join(detail_parts)
        or f"{repo_name}#{issue_number}: citation named nothing to verify"
    )
    return AlreadyDoneVerification(False, detail)


def _duplicate_citation_candidates(
    rows: Sequence[StuckRow], *, config: Any, exclude: frozenset[tuple[str, int]],
) -> list[tuple[str, int]]:
    """Same opt-in candidate filter as :func:`_already_done_premise_
    candidates` (#4482 is a sibling policy of the SAME ``board_doctor.
    auto_close_already_done`` fleet-wide opt-in, not a second knob), minus
    *exclude* — the keys THIS round's already-done sweep already closed, so
    the duplicate sweep never re-reads/re-verifies a row that is already
    gone.
    """
    return [
        key for key in _already_done_premise_candidates(rows, config=config)
        if key not in exclude
    ]


def run_duplicate_verify_sweep(
    rows: Sequence[StuckRow],
    *,
    config: Any,
    dry_run: bool = False,
    exclude: frozenset[tuple[str, int]] = frozenset(),
    evidence_fetcher: Callable[[str, int], tuple[Any, str]] | None = None,
    verifier: Callable[[str, int, Any], AlreadyDoneVerification] | None = None,
    closer: Callable[[str, int, str], None] | None = None,
    remover: Callable[[str, int], bool] | None = None,
    record: Callable[[dict], None] | None = None,
) -> list[dict]:
    """#4482: for every opted-in, premise-refusal candidate not already
    closed this round by :func:`run_already_done_verify_sweep` (*exclude*),
    read the worker's own note for a duplicate citation
    (:func:`duplicate_citation_evidence`) and, ONLY when one names a
    checkable SHA/issue, independently re-verify it
    (:func:`verify_duplicate_citation`) — closing the issue as **not
    planned**, clearing the drive-queue row, and recording an audit row
    only on a confirmed pass.

    Same shape as :func:`run_already_done_verify_sweep` in every other
    respect: a candidate whose note names nothing checkable, or whose
    citation fails verification, is left exactly where it was for the
    ordinary alert tier; *dry_run* still runs the read-only fetch+verify
    and reports ``"would-close"`` instead of mutating anything.

    *evidence_fetcher*/*verifier*/*closer*/*remover*/*record* default to
    :func:`duplicate_citation_evidence`/:func:`verify_duplicate_citation`/
    `coord.github_ops.close_issue`/`coord.state.dequeue_drive_queue`/
    `coord.state.record_board_doctor_decision`; all five are injectable so
    a test never needs a live `gh` call or a real drive-queue write.
    """
    from coord import github_ops  # noqa: PLC0415

    fetch_evidence = evidence_fetcher or (
        lambda repo_name, issue_number: duplicate_citation_evidence(
            repo_name, issue_number, config=config,
        )
    )
    verify = verifier or (
        lambda repo_name, issue_number, citation: verify_duplicate_citation(
            repo_name, issue_number, citation, config=config,
        )
    )

    def _default_close(repo_name: str, issue_number: int, comment: str) -> None:
        github_ops.close_issue(
            _github_slug(repo_name, config), issue_number, comment=comment,
            reason=_DUPLICATE_CLOSE_REASON,
        )

    def _default_remove(repo_name: str, issue_number: int) -> bool:
        from coord.state import dequeue_drive_queue  # noqa: PLC0415

        # operator=False: this is an automated sweep's own self-heal, not a
        # human's decision — see the matching comment on `_default_remove`
        # in `run_already_done_verify_sweep` above.
        result = dequeue_drive_queue(repo_name, issue_number, operator=False)
        return bool(result.get("removed"))

    close = closer or _default_close
    remove = remover or _default_remove

    from coord.state import record_board_doctor_decision  # noqa: PLC0415

    do_record = record or record_board_doctor_decision

    results: list[dict] = []
    for repo_name, issue_number in _duplicate_citation_candidates(rows, config=config, exclude=exclude):
        citation, note = fetch_evidence(repo_name, issue_number)
        if citation is None:
            # #4482 fix: no duplicate citation (no comment, no note, or a
            # note that names no checkable SHA/issue) — keep today's alert.
            continue

        key = f"{repo_name}#{issue_number}"
        verification = verify(repo_name, issue_number, citation)
        if not verification.confirmed:
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "verify-failed", "detail": verification.detail,
            })
            continue

        detail = f"{key}: duplicate premise refusal verified — {verification.detail}"
        if dry_run:
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "would-close", "detail": detail,
            })
            continue

        comment = (
            "## Board doctor: verified duplicate\n\n"
            "A worker's own `refused_premise` finding on this issue reported "
            "it is a duplicate of work already merged on the base branch. "
            "Board-doctor independently re-confirmed that citation: "
            f"{verification.detail}\n\n"
            "### Worker's own evidence\n"
            f"{note}\n"
        )
        try:
            close(repo_name, issue_number, comment)
        except Exception as exc:  # noqa: BLE001 — recorded, never raised; the row stays for a human
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "close-failed", "detail": str(exc),
            })
            continue
        try:
            removed = remove(repo_name, issue_number)
        except Exception:  # noqa: BLE001 — best-effort: the issue is already
            # closed; a stray drive-queue row is a smaller problem than a
            # failed close, and the next sweep's own absence check (the
            # issue reads closed) still clears it without this sweep's help.
            removed = False
        do_record({
            "queue": "drive-queue",
            "key": key,
            "cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
            "tier": TIER_AUTO,
            "action": ACTION_DUPLICATE_VERIFIED_CLOSED,
            "count": 0,
            "escalated": False,
            "confidence": queue_diagnose.CONFIDENCE_HIGH,
            "evidence": [verification.detail, note],
            "dry_run": False,
            "removed": removed,
        })
        results.append({
            "repo": repo_name, "issue": issue_number,
            "action": "closed", "detail": detail, "removed": removed,
        })
    return results


# ── #4562: recheck a refused_premise park against its own cited prerequisite ─
#
# quadraui#4120's incident: a worker's `refused_premise` note cited repo rule
# D-040 ("needs a covering entry in docs/decisions/DECISIONS.md") as the
# missing prerequisite. The covering entry (D-041) landed hours later, naming
# #4120 by number, but nothing mechanical ever compared the two — the doctor
# logged `alert-skipped`/`converged-noop` every sweep for ~7 hours until a
# human ran `clear-refusal` + `remove` + `add` by hand, with six dependents
# chained behind the row the whole time. #4261/#4482 above already verify a
# NARROWER shape of the same refusal (an unqualified "already done" claim, or
# a citation of a specific already-merged commit/issue); this section covers
# the shape those two never recognise — a refusal that names a decision id
# (``D-NNN``), a path under ``docs/decisions/``, or a blocking issue/PR
# number as the thing still missing, and which a THIRD source (the decision
# doc's own text, or that other issue's own closed/open state) can confirm
# or refute independently of the worker's say-so.
#
# Unlike #4261/#4482 there is no per-repo opt-in: extracting a citation and
# mechanically checking it is the same kind of deterministic comparison
# #4507's `rescope_clear_evidence` already runs with no opt-in of its own —
# never a judgement call about whether the work is actually done.

#: :func:`run_prerequisite_recheck_sweep`'s own `board_doctor_log` action for
#: a row it confirmed and requeued.
ACTION_PREREQUISITE_CONFIRMED_REQUEUED = "prerequisite-confirmed-requeued"

#: :func:`run_prerequisite_recheck_sweep`'s own `board_doctor_log` action for
#: a row whose cited prerequisite it evaluated but could NOT confirm this
#: round — recorded (unlike #4261/#4482's silent "keep today's alert") so
#: the decision log, and through it :func:`_alert_resolution`'s escalation
#: suffix (`coord.board_doctor_policy`), can name the SPECIFIC prerequisite
#: still missing rather than leave an operator to re-derive it by hand.
ACTION_PREREQUISITE_UNVERIFIED = "prerequisite-unverified"

#: :func:`run_prerequisite_recheck_sweep`'s own `board_doctor_log` action
#: for a row whose cited prerequisite reads CONFIRMED again, but this same
#: ``queue``/``key`` already has an earlier :data:`ACTION_PREREQUISITE_
#: CONFIRMED_REQUEUED` record against it (#4562 review) — the sweep's own
#: attempt cap. `mark_premise_rechecked` clears a refusal for exactly one
#: assignment id; a redispatch that refuses again gets a NEW assignment id
#: and usually cites the same `D-NNN`/`#N`, and the verification (the doc
#: still names the marker, the cited issue is still merged) has no memory
#: of its own — left unguarded, the sweep would confirm, clear and requeue
#: the same row every round, forever, for as long as the worker's renewed
#: objection has some other real cause. This action is recorded instead of
#: a second clear+requeue, and the row is left exactly where the ordinary
#: alert tier found it, same as :data:`ACTION_PREREQUISITE_UNVERIFIED`.
ACTION_PREREQUISITE_LOOP_GUARDED = "prerequisite-loop-guarded"

#: A decision id like ``D-040`` -- a repo's own numbered rule/decision
#: vocabulary (``docs/decisions/DECISIONS.md``'s own convention), never a
#: bare issue number (which :data:`_PREREQ_ISSUE_PHRASE_RE` below owns).
_PREREQ_DECISION_ID_RE = re.compile(r"\bD-(\d{2,5})\b")

#: A path under ``docs/decisions/`` -- the refusal naming the covering
#: document directly (e.g. "needs a covering entry in
#: `docs/decisions/DECISIONS.md`") rather than (or alongside) a decision id.
_PREREQ_DECISION_PATH_RE = re.compile(r"\bdocs/decisions/[\w./-]+")

#: "blocked on #N" / "depends on #N" / "needs #N" / ... -- bound to a short,
#: specific set of blocking phrasings, same discipline as #4482's
#: `coord.worker_events._DUPLICATE_OF_ISSUE_RE` family: a bare ``#N``
#: floating anywhere in the note (e.g. one naming a RELATED but non-blocking
#: issue) must never count as a cited prerequisite.
_PREREQ_ISSUE_PHRASE_RE = re.compile(
    r"\b(?:blocked\s+on|waiting\s+on|depends\s+on|needs|requires|"
    r"prerequisite(?:\s+is)?|pending|until)\s+#(\d+)",
    re.IGNORECASE,
)

#: ``docs/decisions/DECISIONS.md`` -- the path this sweep reads when a
#: refusal cites a decision id but names no path of its own.
_DEFAULT_DECISION_DOC_PATH = "docs/decisions/DECISIONS.md"


@dataclass(frozen=True)
class CitedPrerequisite:
    """A #4562 checkable prerequisite cited in a #3164 premise refusal's own
    worker note: a blocking issue/PR number, and/or a decision id
    (``D-NNN``), and/or a path under ``docs/decisions/`` naming the covering
    entry the refusal says is still missing. At least one field is always
    set; see :func:`extract_cited_prerequisite`."""

    issue_number: int | None = None
    decision_id: str | None = None
    decision_path: str | None = None


def extract_cited_prerequisite(
    text: str | None, *, own_issue_number: int | None = None,
) -> CitedPrerequisite | None:
    """A verifiable issue-number/decision-id/decision-path citation inside a
    worker's premise-refusal note (#4562), or ``None`` when *text* names
    nothing a sweep could actually go check this way.

    *own_issue_number*, when given, excludes a cited issue number equal to
    the issue the note is ABOUT — citing yourself names nothing blocking.
    All three fields are independently extracted (a note may cite a decision
    id AND a blocking issue at once); the caller decides which to verify
    first (:func:`verify_cited_prerequisite` tries the issue/PR citation
    first, the strongest, most direct receipt, same precedent as
    :func:`coord.worker_events.extract_duplicate_citation`).
    """
    if not text:
        return None

    issue_number: int | None = None
    match = _PREREQ_ISSUE_PHRASE_RE.search(text)
    if match:
        candidate = int(match.group(1))
        if own_issue_number is None or candidate != own_issue_number:
            issue_number = candidate

    decision_match = _PREREQ_DECISION_ID_RE.search(text)
    decision_id = f"D-{decision_match.group(1)}" if decision_match else None

    path_match = _PREREQ_DECISION_PATH_RE.search(text)
    decision_path = path_match.group(0) if path_match else None

    if issue_number is None and decision_id is None and decision_path is None:
        return None
    return CitedPrerequisite(
        issue_number=issue_number, decision_id=decision_id, decision_path=decision_path,
    )


def cited_prerequisite_evidence(
    repo_name: str, issue_number: int, *, config: Any,
) -> tuple[CitedPrerequisite | None, str]:
    """``(prerequisite, note)`` for *repo_name*#*issue_number*'s most recent
    #3164 premise refusal (#4562).

    Reads the SAME worker note :func:`already_done_premise_evidence`/
    :func:`duplicate_citation_evidence` read (:func:`_premise_refusal_worker_
    note` — one GitHub read, re-used by every evidence reader rather than a
    separate fetch each) and hands it to :func:`extract_cited_prerequisite`.
    ``prerequisite`` is ``None`` when there is no comment, no note, or the
    note names nothing checkable — every one of those keeps today's park.
    """
    note = _premise_refusal_worker_note(repo_name, issue_number, config=config)
    if not note:
        return None, ""
    return extract_cited_prerequisite(note, own_issue_number=issue_number), note


def verify_cited_prerequisite(
    repo_name: str,
    issue_number: int,
    prerequisite: CitedPrerequisite,
    *,
    config: Any,
) -> AlreadyDoneVerification:
    """Independently re-confirm *prerequisite* — never the worker's own
    claim — against *repo_name*'s real GitHub/repo state (#4562). Reuses
    :class:`AlreadyDoneVerification` (#4261/#4482's own confirmed/detail
    shape) rather than a fourth near-identical dataclass.

    Tries the cited blocking issue/PR number first when one was given — the
    strongest, most direct receipt (:func:`coord.github_ops.
    issue_closed_by_merged_pr`, same mechanical check #4482's duplicate-
    citation verification already uses) — and only falls back to the cited
    decision id/path when no issue number was cited. ``confirmed=False`` for
    every outcome neither check positively confirms — a `gh` failure, an
    open/not-merged issue, an unreadable decision doc, or a doc that names
    neither the parked issue's own number nor the cited decision id — fails
    CLOSED, same posture as every other "may this sweep act" gate in this
    module.

    The decision-doc check looks ONLY for *issue_number*'s own marker
    (``"#<issue_number>"``) inside the doc text at the repo's own
    *default_branch* HEAD — the covering entry a later decision adds
    restates the issue number it closes (quadraui #4120's own D-041).
    *prerequisite.decision_id* is NEVER, on its own, enough to confirm
    (#4562 review): a refusal cites the decision id of the RULE that
    requires a covering entry (e.g. quadraui#4120 citing "D-040" — the
    rule, not the missing entry), and that id is already written in the
    doc at the moment the worker refuses, because that is where the rule
    text lives. Treating its mere presence as confirmation would auto-clear
    every such refusal on the very first sweep, whether or not a covering
    entry naming the parked issue was ever added. The cited decision id
    still narrows *which* doc path to read (via *prerequisite.decision_path*)
    and is still named in the "not confirmed" detail below, but only the
    parked issue's own ``#N`` marker can flip this to ``confirmed=True``.
    """
    from coord import github_ops  # noqa: PLC0415

    github_repo = _github_slug(repo_name, config)

    if prerequisite.issue_number is not None:
        try:
            merge_sha = github_ops.issue_closed_by_merged_pr(
                github_repo, prerequisite.issue_number,
            )
        except Exception as exc:  # noqa: BLE001 — unreachable reads as "not confirmed"
            return AlreadyDoneVerification(
                False,
                f"{repo_name}#{issue_number}: could not confirm whether the "
                f"cited prerequisite #{prerequisite.issue_number} is merged "
                f"({exc})",
            )
        if merge_sha:
            return AlreadyDoneVerification(
                True,
                f"the cited prerequisite #{prerequisite.issue_number} is "
                f"closed by a merged PR (`{merge_sha}`)",
                merge_sha,
            )
        return AlreadyDoneVerification(
            False,
            f"{repo_name}#{issue_number}: the cited prerequisite "
            f"#{prerequisite.issue_number} is not confirmed closed by a "
            "merged PR yet",
        )

    repo_cfg = config.repo(repo_name) if config is not None else None
    branch = (getattr(repo_cfg, "default_branch", None) or "main") if repo_cfg is not None else "main"
    path = prerequisite.decision_path or _DEFAULT_DECISION_DOC_PATH

    try:
        doc = github_ops.get_repo_file(github_repo, path, branch)
    except Exception as exc:  # noqa: BLE001 — unreadable doc is "not confirmed"
        return AlreadyDoneVerification(
            False,
            f"{repo_name}#{issue_number}: could not read `{path}` at "
            f"`origin/{branch}` ({exc})",
        )

    # #4562 review: a plain substring check would let `#4120` falsely match
    # inside `#41200`/`#4120a` (and `D-040` inside `D-0401`) -- `\b` anchors
    # each match so a LONGER number/id sharing the same prefix never counts.
    own_marker = f"#{issue_number}"
    if re.search(rf"{re.escape(own_marker)}\b", doc):
        return AlreadyDoneVerification(
            True, f"`{path}` at `origin/{branch}` now names {own_marker} directly",
        )
    # #4562 review: the cited decision id alone (e.g. "D-040") is NEVER a
    # confirmation — it is typically the RULE's own id, already written in
    # the doc before the refusal ever happened, not the covering entry the
    # refusal is waiting on. Only the parked issue's own marker counts.
    named = f"`{prerequisite.decision_id}`" if prerequisite.decision_id else "a covering entry"
    return AlreadyDoneVerification(
        False,
        f"{repo_name}#{issue_number}: `{path}` at `origin/{branch}` does not "
        f"yet name {own_marker} directly — citing {named} already existing "
        "in the doc is not enough on its own",
    )


def _premise_refusal_prerequisite_candidates(
    rows: Sequence[StuckRow], *, exclude: Collection[tuple[str, int]] = (),
) -> list[tuple[str, int]]:
    """``(repo_name, issue_number)`` for every drive-queue row in *rows*
    parked by :data:`queue_diagnose.CAUSE_PREMISE_REFUSAL` (#4562), not in
    *exclude* — deduplicated, same shape as :func:`_duplicate_citation_
    candidates` but with no per-repo opt-in (see this section's own module
    comment for why).
    """
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

    seen: set[tuple[str, int]] = set()
    candidates: list[tuple[str, int]] = []
    for row in rows:
        if row.queue != "drive-queue" or row.cause != queue_diagnose.CAUSE_PREMISE_REFUSAL:
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None or parsed in seen or parsed in exclude:
            continue
        seen.add(parsed)
        candidates.append(parsed)
    return candidates


def run_prerequisite_recheck_sweep(
    rows: Sequence[StuckRow],
    *,
    config: Any,
    board: Board | None = None,
    dry_run: bool = False,
    exclude: Collection[tuple[str, int]] = (),
    evidence_fetcher: Callable[[str, int], tuple[CitedPrerequisite | None, str]] | None = None,
    verifier: Callable[[str, int, CitedPrerequisite], AlreadyDoneVerification] | None = None,
    clearer: Callable[[str, str], None] | None = None,
    requeuer: Callable[[str, int], Mapping[str, Any]] | None = None,
    record: Callable[[dict], None] | None = None,
    decisions_reader: Callable[[], list[dict]] | None = None,
) -> list[dict]:
    """#4562: for every :data:`queue_diagnose.CAUSE_PREMISE_REFUSAL`
    candidate not in *exclude*, read the worker's own note for a checkable
    prerequisite (:func:`cited_prerequisite_evidence`) and, ONLY when one
    names something checkable, independently re-verify it
    (:func:`verify_cited_prerequisite`).

    On a CONFIRMED prerequisite that this SAME ``queue``/``key`` has never
    been auto-cleared for before (*decisions_reader*, default
    `coord.state.board_doctor_decisions` — the durable decision log):
    clears the refusal (*clearer*, default `coord.state.
    mark_premise_rechecked` — the daemon-routed write `coord drive-queue
    clear-refusal` itself makes, so the clear persists across a restart the
    same way an operator's own assertion does) and requeues the row
    (*requeuer*, default `coord.board_doctor_permissions.
    sweep_drive_queue_requeue`) — the `clear-refusal`+`remove`+`add` an
    operator would otherwise run by hand, same disposition
    :func:`run_rescope_clear_sweep` already gives a stale refusal.

    On a CONFIRMED prerequisite whose ``queue``/``key`` already carries an
    earlier :data:`ACTION_PREREQUISITE_CONFIRMED_REQUEUED` record (#4562
    review — the refuse → auto-clear → redispatch → refuse-again loop):
    this sweep's own one-shot-per-key attempt cap fires instead. Nothing is
    cleared or requeued a second time; :data:`ACTION_PREREQUISITE_
    LOOP_GUARDED` is recorded and the row is left exactly where the
    ordinary alert tier found it — a worker that refuses the SAME issue
    again, citing the SAME still-true prerequisite, almost always has some
    OTHER real objection, and a sweep with no memory of its own would
    otherwise confirm, clear and requeue it every round, forever.

    On an UNCONFIRMED prerequisite (the cited issue is still open, the
    decision doc names neither the parked issue nor the cited id, or either
    check is unreachable): UNLIKE #4261/#4482's silent "keep today's alert",
    this records one decision (*record*, default `coord.state.
    record_board_doctor_decision`) with :data:`ACTION_PREREQUISITE_
    UNVERIFIED` naming the still-missing prerequisite in its own
    ``evidence`` — read back by `coord.board_doctor_policy`'s own alert-
    resolution text so the escalation a human sees names the SPECIFIC
    prerequisite this sweep could not verify, not a generic "re-scope or
    close once the prerequisite is confirmed". The row itself is left
    exactly where the ordinary alert tier found it — this never mutates the
    drive queue on an unconfirmed read. The record itself is skipped (#4562
    review) when the LATEST prior :data:`ACTION_PREREQUISITE_UNVERIFIED`
    entry for this same key already carries the identical detail — a
    long-lived park is re-evaluated every sweep either way, but the
    decision log only grows when what it observed actually changed.

    A candidate whose note names nothing checkable at all (*evidence_
    fetcher* returns ``prerequisite=None``) is left alone with no record at
    all — identical to #4261/#4482's own "no evidence" posture.

    *dry_run* is never a hard skip for the unverified-record branch either
    (recording what this round observed costs nothing and is never
    destructive) but IS a hard skip for the confirmed clear+requeue branch,
    reporting ``"would-requeue"`` instead — mirrors :func:`run_rescope_
    clear_sweep`'s own dry-run posture.

    Returns one dict per candidate this round actually evaluated —
    ``{"repo", "issue", "action", "detail"}``, *action* one of
    ``"requeued"``, ``"would-requeue"``, ``"unverified"``, ``"loop-
    guarded"``, ``"clear-failed"``, ``"requeue-failed"``, ``"requeue-noop"``.
    Reported onto
    :attr:`SweepReport.prerequisite_recheck` by :func:`run_sweep`, which
    withdraws only the ``"requeued"`` keys from the ordinary tier/alert
    path — same "withdraw only what this round confirmed" rule every other
    pre-pass in :func:`run_sweep` follows.
    """
    fetch_evidence = evidence_fetcher or (
        lambda repo_name, issue_number: cited_prerequisite_evidence(
            repo_name, issue_number, config=config,
        )
    )
    verify = verifier or (
        lambda repo_name, issue_number, prerequisite: verify_cited_prerequisite(
            repo_name, issue_number, prerequisite, config=config,
        )
    )

    def _default_clear(assignment_id: str, reason: str) -> None:
        from coord.state import mark_premise_rechecked  # noqa: PLC0415

        mark_premise_rechecked(assignment_id, reason)

    def _default_requeue(repo_name: str, issue_number: int) -> Mapping[str, Any]:
        from coord.board_doctor_permissions import sweep_drive_queue_requeue  # noqa: PLC0415

        return sweep_drive_queue_requeue(repo_name, issue_number)

    clear = clearer or _default_clear
    requeue = requeuer or _default_requeue

    from coord.state import board_doctor_decisions, record_board_doctor_decision  # noqa: PLC0415

    do_record = record or record_board_doctor_decision
    read_decisions = decisions_reader or board_doctor_decisions

    resolved_board = board if board is not None else _build_board_once()

    results: list[dict] = []
    for repo_name, issue_number in _premise_refusal_prerequisite_candidates(rows, exclude=exclude):
        prerequisite, note = fetch_evidence(repo_name, issue_number)
        if prerequisite is None:
            # #4562 fix: no checkable citation at all — keep today's alert,
            # with no record, same posture as #4261/#4482's own "no
            # evidence" path.
            continue

        key = f"{repo_name}#{issue_number}"
        verification = verify(repo_name, issue_number, prerequisite)

        # One decision-log read per candidate, reused below by whichever
        # branch needs its own history: the unconfirmed branch's "did this
        # round's detail already change" dedup (#4562 review — an unbounded
        # ``ACTION_PREREQUISITE_UNVERIFIED`` record on every sweep for as
        # long as a row stays parked), and the confirmed branch's own
        # attempt cap below.
        try:
            prior_decisions = read_decisions()
        except Exception:  # noqa: BLE001 — unreadable history never blocks a FRESH
            # record/clear; it only means this round cannot tell whether
            # one already happened, so it proceeds as if it had not.
            prior_decisions = []
        prior_for_key = [
            entry for entry in prior_decisions
            if isinstance(entry, Mapping)
            and entry.get("queue") == "drive-queue"
            and entry.get("key") == key
        ]

        if not verification.confirmed:
            # #4562: recorded even on a dry run — unlike the confirmed
            # clear+requeue branch below, this record never claims a
            # mutation that did not happen (it only names what the
            # verification just observed), so there is nothing for
            # `dry_run` to protect against here. #4562 review: only when
            # the detail actually changed since the LAST unverified record
            # for this key — a long-lived park would otherwise grow the
            # decision log by one row every sweep forever, for a fact that
            # never changed.
            last_unverified = next(
                (e for e in reversed(prior_for_key) if e.get("action") == ACTION_PREREQUISITE_UNVERIFIED),
                None,
            )
            last_detail = (
                str(last_unverified["evidence"][0])
                if last_unverified and isinstance(last_unverified.get("evidence"), (list, tuple))
                and last_unverified["evidence"]
                else None
            )
            if last_detail != verification.detail:
                do_record({
                    "queue": "drive-queue",
                    "key": key,
                    "cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
                    "tier": TIER_ALERT,
                    "action": ACTION_PREREQUISITE_UNVERIFIED,
                    "count": 0,
                    "escalated": False,
                    "confidence": queue_diagnose.CONFIDENCE_MEDIUM,
                    "evidence": [verification.detail],
                    "dry_run": dry_run,
                })
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "unverified", "detail": verification.detail,
            })
            continue

        # #4562 review: this key's own attempt cap -- a confirmed citation
        # that already auto-cleared this SAME queue/key once before is
        # never cleared a second time. `mark_premise_rechecked` clears a
        # refusal for exactly one assignment id; a redispatch that refuses
        # again mints a NEW assignment id and usually cites the same
        # `D-NNN`/`#N`, and this verification has no memory of its own —
        # left unguarded, every sweep thereafter would confirm, clear and
        # requeue the row again, forever, for as long as the worker's
        # renewed objection has some other real cause.
        already_auto_cleared = any(
            entry.get("action") == ACTION_PREREQUISITE_CONFIRMED_REQUEUED
            for entry in prior_for_key
        )
        if already_auto_cleared:
            loop_detail = (
                f"{key}: cited prerequisite confirmed again — "
                f"{verification.detail} — but this key already auto-cleared "
                "once before; leaving it parked rather than clearing a "
                "second time (the refusal likely has some other cause)"
            )
            do_record({
                "queue": "drive-queue",
                "key": key,
                "cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
                "tier": TIER_ALERT,
                "action": ACTION_PREREQUISITE_LOOP_GUARDED,
                "count": 0,
                "escalated": False,
                "confidence": queue_diagnose.CONFIDENCE_MEDIUM,
                "evidence": [loop_detail],
                "dry_run": dry_run,
            })
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "loop-guarded", "detail": loop_detail,
            })
            continue

        detail = f"{key}: cited prerequisite confirmed — {verification.detail}"
        if dry_run:
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "would-requeue", "detail": detail,
            })
            continue

        assignment = _latest_rescope_clearable_assignment(resolved_board, repo_name, issue_number)
        if assignment is None or assignment.status not in _RESCOPE_CLEARABLE_STATUSES:
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "clear-failed",
                "detail": (
                    f"{key}: no refused_premise/needs_decomposition "
                    "assignment found on this board"
                ),
            })
            continue

        reason = f"#4562 auto-clear: cited prerequisite confirmed — {verification.detail}"
        try:
            clear(assignment.assignment_id or "", reason)
        except Exception as exc:  # noqa: BLE001 — recorded, never raised; the row stays for a human
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "clear-failed", "detail": str(exc),
            })
            continue

        try:
            requeue_result = requeue(repo_name, issue_number)
        except Exception as exc:  # noqa: BLE001 — recorded, never raised; the refusal is
            # already cleared above, so the next sweep's own attempt (or an
            # operator's `remove`+`add`) picks up right where this one left
            # off rather than re-asserting a claim that already landed.
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "requeue-failed", "detail": str(exc),
            })
            continue

        if not requeue_result.get("requeued"):
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "requeue-noop",
                "detail": str(requeue_result.get("detail") or ""),
            })
            continue

        do_record({
            "queue": "drive-queue",
            "key": key,
            "cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
            "tier": TIER_AUTO,
            "action": ACTION_PREREQUISITE_CONFIRMED_REQUEUED,
            "count": 0,
            "escalated": False,
            "confidence": queue_diagnose.CONFIDENCE_HIGH,
            "evidence": [verification.detail, note],
            "dry_run": False,
        })
        results.append({
            "repo": repo_name, "issue": issue_number,
            "action": "requeued", "detail": detail,
        })
    return results


#: Default ceiling on how many eligible ``merged-partial`` rows
#: :func:`run_followthrough_sweep` will actually dispatch a plan leg for
#: in ONE call, when the caller passes no *max_rows* of its own. Each
#: dispatched row blocks this sweep for up to
#: :data:`PLAN_LEG_TIMEOUT_SECONDS` (20 minutes) — unlike the C1
#: investigate tier (bounded by `capacity_check`/
#: `default_investigate_capacity`), this pass has no per-repo budget to
#: defer to, so without SOME ceiling N eligible rows in one sweep means N
#: serialized 20-minute legs before the sweep (and the scheduler slot
#: running it) is free again. A row past the ceiling is simply left for
#: the next sweep — no disposition, no alert, same as an opted-out repo.
DEFAULT_FOLLOWTHROUGH_ROWS_PER_SWEEP = 3


def run_followthrough_sweep(
    rows: Sequence[StuckRow],
    *,
    config: Any,
    board: Board | None = None,
    dry_run: bool = False,
    plan_leg_dispatcher: Callable[..., board_doctor_followthrough.PlanLegResult] = (
        dispatch_plan_leg
    ),
    writer: board_doctor_followthrough.FollowThroughWriter | None = None,
    issue_open: Callable[[str, int], bool] | None = None,
    issue_closed: Callable[[str, int], bool] | None = None,
    max_rows: int = DEFAULT_FOLLOWTHROUGH_ROWS_PER_SWEEP,
    covering_pr_check: Callable[[str, int], int | None] | None = None,
    pending_loader: Callable[
        [str, int], board_doctor_followthrough.PendingFollowThrough | None
    ] | None = None,
    rejected_signature_loader: Callable[[str, int], str | None] | None = None,
) -> list[board_doctor_followthrough.Disposition]:
    """Resolve every eligible ``merged-partial`` row in *rows*, up to
    *max_rows* of them (#3945).

    Eligible: ``row.cause == CAUSE_MERGED_PARTIAL``, not ``row.suppressed``
    (a #3761-suppressed row defers to its repo's baseline-red row instead),
    the repo has opted in
    (:func:`coord.board_doctor_followthrough.followthrough_enabled`), and
    the issue is STILL open (*issue_open*, defaulting to :func:`_issue_open`
    — the one place this is checked, see :func:`merged_partial_rows`'s
    docstring for why it isn't checked there).

    *issue_closed* (default :func:`_issue_closed_default`) is forwarded to
    :func:`~coord.board_doctor_followthrough.run_followthrough` as its own
    ``issue_closed`` (#4293): a proposed follow-up's ``after`` edge naming
    an issue this confirms CLOSED is dropped rather than rejecting the
    whole plan over it not being declared in the epic's ``## Work order``.
    Injectable the same way *issue_open* is, so a test can fake the read
    without a live ``gh`` call.

    *board*, when ``None`` (the default), is read once here via
    :func:`coord.state.build_board` — a caller that already has one from
    the same sweep (:func:`collect_rows`) should pass it through rather
    than paying for a second read. *writer* defaults to a real
    :class:`~coord.board_doctor_followthrough.GitHubFollowThroughWriter`.

    Every GitHub-side read this function itself performs (*issue_open*'s
    default, ``epic_exists``, ``milestone_exists``, and the
    ``covering_issue_open`` check on a plan's own ``already_covered_by``
    claim) is addressed by the repo's GitHub ``owner/repo`` slug
    (:func:`_github_slug`), never the local `coordinator.yml` name
    *repo_name* — :func:`build_partial_merge` resolves the same slug for
    everything it reads/writes, and the two must agree on which repo they
    are each talking to GitHub about.

    Before dispatching anything, each row's existing coverage is checked:
    *covering_pr_check* (default :func:`_default_covering_pr_check`, a
    per-repo-cached :func:`_covering_prs_by_issue`) for an open PR that
    already carries a GitHub closing keyword for the parent, and — only
    when that finds none — *pending_loader* (default
    :func:`_load_pending_followthrough`) for a previously-recorded,
    unfinished attempt to resume. Both feed
    :func:`~coord.board_doctor_followthrough.run_followthrough` as its
    ``coverage`` argument, which is what makes a write failure after
    `create_issue` idempotent across sweeps rather than re-planned and
    re-filed from scratch. Injectable the same way *issue_open*/*writer*
    already are, so a caller can fake either GitHub-side read without a
    live `gh` call. Both calls are guarded the same way as *issue_open*'s:
    a read that raises (an injected fake, or `_load_pending_followthrough`
    under `COORD_STRICT_LOCAL_BOARD=1`) reads as "no coverage" for this row
    rather than aborting the whole sweep.

    A row resolved as :data:`~coord.board_doctor_followthrough.
    ACTION_ALREADY_COVERED` does not consume one of *max_rows*' slots —
    see the loop's own comment for why. A `BLOCKED_ON_UPSTREAM` row
    (#4457) no longer gets a slot-free pass of its own once its gap is
    filed/linked: it falls through into the ordinary plan-leg flow, same
    as any other remainder, and so counts toward the cap exactly like one.

    *coordinator_owned_docs* (#4079a, :func:`coord.models.coordinator_owned_docs`)
    and *process_upstream_gaps* (#4079c,
    :func:`_process_upstream_gaps_for_followthrough`) are forwarded to
    :func:`~coord.board_doctor_followthrough.run_followthrough` so a plan
    naming a coordinator-owned doc, or a parent whose resolution text
    itself carries a `BLOCKED_ON_UPSTREAM` marker, is handled there rather
    than closing the parent on either.

    *rejected_signature_loader* (default
    :func:`_load_rejected_followthrough_signature`, #4215) seeds
    :func:`~coord.board_doctor_followthrough.run_followthrough`'s own
    ``already_rejected_unchanged`` argument: a row whose latest recorded
    disposition is :data:`~coord.board_doctor_followthrough.ACTION_REJECTED`
    AND whose current :func:`~coord.board_doctor_followthrough.
    followthrough_signature` still matches what was rejected never
    dispatches a fresh plan leg to re-learn the identical verdict. Guarded
    the same way *covering_pr_check*/*pending_loader* are: a read that
    raises reads as "nothing rejected to compare against" rather than
    aborting the whole sweep. A row this check short-circuits does not
    consume one of *max_rows*' slots either, for the same reason the
    already-covered row above does not.
    """
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

    if board is None:
        from coord.state import build_board  # noqa: PLC0415

        board = build_board()

    is_open = issue_open or _issue_open
    is_closed = issue_closed or _issue_closed_default
    check_covering_pr = covering_pr_check or _default_covering_pr_check()
    load_pending = pending_loader or _load_pending_followthrough
    load_rejected_signature = (
        rejected_signature_loader or _load_rejected_followthrough_signature
    )
    row_writer = writer or board_doctor_followthrough.GitHubFollowThroughWriter()
    cap = getattr(
        getattr(config, "board_doctor", None), "followthrough_cap",
        board_doctor_followthrough.DEFAULT_FOLLOWUP_CAP,
    )

    dispositions: list[board_doctor_followthrough.Disposition] = []
    # Counts only rows that actually dispatch a plan leg or resume a
    # pending write — NOT one resolved as `ACTION_ALREADY_COVERED` before
    # any of that: the cap's rationale (see its own docstring) is bounding
    # how many 20-minute plan legs one sweep call blocks on, and a covered
    # row dispatches none. Counting it anyway would let up to `max_rows`
    # already-covered rows — which never resolve until their covering PR
    # merges, so they recur every sweep — starve the follow-through pass
    # of its real budget indefinitely.
    dispatched = 0
    for row in rows:
        if dispatched >= max_rows:
            break
        if row.cause != CAUSE_MERGED_PARTIAL or row.suppressed:
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None:
            continue
        repo_name, issue_number = parsed
        if not board_doctor_followthrough.followthrough_enabled(repo_name, config):
            continue
        github_repo = _github_slug(repo_name, config)
        try:
            if not is_open(github_repo, issue_number):
                continue
        except Exception:  # noqa: BLE001 — a flaky open-check must not sink the sweep
            continue

        try:
            covering_pr = check_covering_pr(github_repo, issue_number)
        except Exception:  # noqa: BLE001 — a flaky coverage read must not sink the sweep
            covering_pr = None
        try:
            pending = (
                None if covering_pr is not None
                else load_pending(repo_name, issue_number)
            )
        except Exception:  # noqa: BLE001 — a flaky resume read must not sink the sweep
            pending = None
        coverage = board_doctor_followthrough.FollowThroughCoverage(
            covering_pr=covering_pr, pending=pending,
        )
        try:
            rejected_signature = load_rejected_signature(repo_name, issue_number)
        except Exception:  # noqa: BLE001 — a flaky decision-log read must not sink the sweep
            rejected_signature = None

        # #4215: one row's own failure here (a plan leg that never reached
        # a terminal state within its timeout, a flaky `gh` call inside
        # `build_partial_merge`/`run_followthrough` that none of the
        # narrower guards above happen to cover, …) must cost only THIS
        # row — the sweep still has `max_rows - dispatched` budget left for
        # the rest of *rows*, and a human only needs to know this row
        # didn't resolve this round, not have the whole sweep raise and
        # leave every other eligible row (in this call, and in `run_sweep`'s
        # OWN remaining passes after this one) untouched.
        try:
            partial = build_partial_merge(
                repo_name, issue_number, config=config, board=board,
            )
            backends = (
                config.preflight_guard.for_repo(repo_name).backends
                if getattr(config, "preflight_guard", None) is not None
                else ()
            )
            auto_queue = board_doctor_followthrough.build_auto_queue_context(
                repo_name, config,
            )
            already_rejected_unchanged = (
                rejected_signature is not None
                and rejected_signature
                == board_doctor_followthrough.followthrough_signature(partial)
            )
            disposition = board_doctor_followthrough.run_followthrough(
                partial,
                plan_leg=lambda prompt, _partial=partial: plan_leg_dispatcher(
                    prompt, partial=_partial, config=config,
                ),
                writer=row_writer,
                alert=lambda subject, body, _r=repo_name, _n=issue_number: (
                    _followthrough_notify(
                        _r, _n, "board-doctor:followthrough-alert", subject, body,
                    )
                ),
                page=lambda subject, body, _r=repo_name, _n=issue_number: _followthrough_notify(
                    _r, _n, "board-doctor:followthrough-page", subject, body,
                ),
                cap=cap,
                backends=backends,
                epic_exists=lambda epic_number, _r=github_repo: _issue_exists(_r, epic_number),
                milestone_exists=lambda title, _r=github_repo: _milestone_exists(_r, title),
                covering_issue_open=lambda number, _r=github_repo: _issue_open(_r, number),
                issue_closed=lambda number, _r=github_repo: is_closed(_r, number),
                coordinator_owned_docs=coordinator_owned_docs(config.repo(repo_name)),
                process_upstream_gaps=(
                    lambda final_message, *, repo_name=repo_name, issue_number=issue_number: (
                        _process_upstream_gaps_for_followthrough(
                            final_message, config=config, repo_name=repo_name,
                            issue_number=issue_number,
                        )
                    )
                ),
                already_rejected_unchanged=already_rejected_unchanged,
                dry_run=dry_run,
                auto_queue=auto_queue,
                coverage=coverage,
            )
        except Exception:  # noqa: BLE001 — see comment above; logged, never raised
            _log.warning(
                "board-doctor: follow-through dispatch failed for %s this "
                "round — leaving it for the next sweep",
                row.key, exc_info=True,
            )
            # This row already spent (up to) a full plan-leg timeout
            # inside the `try` above — it must still count toward
            # `max_rows`, or a whole eligible set that fails the same way
            # blocks the sweep for N plan-leg timeouts instead of
            # `max_rows` of them, defeating the cap's own rationale (see
            # its comment above `dispatched = 0`).
            dispatched += 1
            continue
        dispositions.append(disposition)
        # Neither `ACTION_ALREADY_COVERED` nor a rejected-unchanged
        # disposition dispatches a plan leg, so counting either toward the
        # cap would starve the rest of the sweep's real budget indefinitely
        # (#4079c, see the cap's own comment above). `ACTION_UPSTREAM_
        # PARKED` (#4457) is the same shape, but ONLY as a `dry_run`
        # preview — a real run falls through into the ordinary plan-leg
        # flow once its gap is filed/linked and never returns this action,
        # so it counts toward the cap like any other dispatched row.
        if disposition.action not in (
            board_doctor_followthrough.ACTION_ALREADY_COVERED,
            board_doctor_followthrough.ACTION_UPSTREAM_PARKED,
            board_doctor_followthrough.ACTION_REJECTED_UNCHANGED,
        ):
            dispatched += 1
    return dispositions


# ── #4513: remove a `merged-partial` row whose own issue is ALREADY
# closed and whose remainder(s) are too ───────────────────────────────────
#
# quadraui#3669: resurfaced `merged-partial` — its remainder had been
# refiled as #3720 on an earlier sweep and closed days before, and #3669
# itself was closed too, but board-doctor logged nothing for it.
# :func:`run_followthrough_sweep`'s own `is_open` gate only ever looks at a
# row whose issue is STILL open (see :func:`merged_partial_rows`'s
# docstring) — once the issue closes, by follow-through or by hand, nothing
# upstream of this sweep ever revisits the row again, so the stale
# `merged-partial` drive-queue entry (:data:`coord.drive_queue.
# STATE_MERGED_PARTIAL` never self-clears) just sits there forever.

#: The one action :func:`run_merged_partial_remainder_done_sweep` records
#: when `remove()` actually confirmed the row gone. Nothing is written to
#: GitHub — the issue is already closed — only the stale drive-queue row
#: is cleared, so this is its own action rather than a reuse of
#: :data:`ACTION_ALREADY_DONE_VERIFIED_CLOSED` (which always implies a
#: fresh `close_issue` call) or :data:`board_doctor_followthrough.
#: ACTION_REFILE_SUPERSEDED` (which is the `branch-merged-guard` refile's
#: own, differently-sourced remainder).
ACTION_MERGED_PARTIAL_REMAINDER_DONE = "merged-partial-remainder-done"

#: Recorded instead of :data:`ACTION_MERGED_PARTIAL_REMAINDER_DONE` when
#: `remove()` ran with no exception but reported `removed=False` (#4513
#: review) — the row was already gone by the time this call reached it
#: (e.g. a concurrent `coord drive-queue remove`), so nothing this round
#: actually did should read as a confirmed success, and the row must not
#: be withdrawn from `followthrough_rows` on the strength of it.
ACTION_MERGED_PARTIAL_REMAINDER_NOOP = "merged-partial-remainder-noop"

#: A `## Remainder` heading (any level, case-insensitive) in an issue body
#: — the hand-written convention this sweep reads when no automated
#: follow-through disposition named a successor (the exact #3669 shape:
#: an operator refiled the remainder and closed the original by hand,
#: with nothing in the decision log to show for it). Captures everything
#: up to the next heading of any level, or the end of the body.
_REMAINDER_SECTION_RE = re.compile(
    r"^#{1,6}[ \t]*remainder\b[^\n]*\n(?P<body>.*?)(?=^#{1,6}[ \t]|\Z)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
#: An issue reference inside a `## Remainder` section: bare ``#123``
#: (same repo as the row being swept) or ``repo#123``/``owner/repo#123``
#: (an explicit other repo) — the same ``N`` / ``REPO#N`` shapes
#: :func:`coord.drive_queue.parse_key` already accepts for `--after`.
_REMAINDER_REF_RE = re.compile(r"([A-Za-z][\w./-]*)?#(\d+)\b")


def _merged_partial_remainder_refs(
    key: str,
    issue_body: str | None,
    *,
    decisions: Sequence[Mapping[str, Any]],
) -> list[tuple[str, int]]:
    """Every remainder *key*'s `merged-partial` row names (#4513), as
    ``(repo_name, issue_number)`` pairs, deduplicated and never including
    *key* itself.

    Two independent sources, either of which is enough to name one:

    1. **The decision log's own record of what follow-through filed** —
       *key*'s LATEST :data:`CAUSE_MERGED_PARTIAL` entry in *decisions*
       (oldest-first, same order :func:`coord.state.board_doctor_decisions`
       returns — "latest entry overall for this key", mirroring
       :func:`~coord.board_doctor_followthrough.pending_refiles`'s own
       rule for exactly the same reason: a key can only ever be
       re-recorded forward in time), when its own ``action`` is
       :data:`~coord.board_doctor_followthrough.ACTION_FILED` or
       :data:`~coord.board_doctor_followthrough.ACTION_ALL_LANDED`, read
       off ITS ``follow_ups`` — never an earlier entry's, which could be a
       superseded/rejected attempt.
    2. **A `## Remainder` section an operator wrote by hand** in
       *issue_body* — the shape nothing automated ever touched.
    """
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

    parsed = _parse_row_key(key)
    repo_name = parsed[0] if parsed is not None else ""
    refs: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    def _add(ref_repo: str, ref_issue: int) -> None:
        pair = (ref_repo, ref_issue)
        if pair in seen or pair == parsed:
            return
        seen.add(pair)
        refs.append(pair)

    latest_entry: Mapping[str, Any] | None = None
    for entry in decisions:
        if entry.get("key") == key and entry.get("cause") == CAUSE_MERGED_PARTIAL:
            latest_entry = entry
    if latest_entry is not None and latest_entry.get("action") in (
        board_doctor_followthrough.ACTION_FILED,
        board_doctor_followthrough.ACTION_ALL_LANDED,
    ):
        for number in latest_entry.get("follow_ups") or ():
            if isinstance(number, int):
                _add(repo_name, number)

    if issue_body:
        section = _REMAINDER_SECTION_RE.search(issue_body)
        if section is not None:
            for ref in _REMAINDER_REF_RE.finditer(section.group("body")):
                ref_repo = ref.group(1) or repo_name
                _add(ref_repo, int(ref.group(2)))

    return refs


def run_merged_partial_remainder_done_sweep(
    rows: Sequence[StuckRow],
    *,
    config: Any,
    dry_run: bool = False,
    issue_closed: Callable[[str, int], bool] | None = None,
    issue_body_fetcher: Callable[[str, int], str | None] | None = None,
    decisions: Sequence[Mapping[str, Any]] | None = None,
    remover: Callable[[str, int], bool] | None = None,
    record: Callable[[dict], None] | None = None,
) -> list[dict]:
    """#4513: remove a :data:`CAUSE_MERGED_PARTIAL` drive-queue row whose
    own issue is ALREADY CLOSED and whose remainder(s)
    (:func:`_merged_partial_remainder_refs`) are ALL closed too.

    Never acts on a row whose issue still reads OPEN (that row is
    :func:`run_followthrough_sweep`'s to resolve), or on one that names NO
    remainder at all — a closed `merged-partial` issue with nothing to
    point at is a different, rarer shape this narrow fix does not cover;
    it is left exactly where it is for an operator or the ordinary alert
    tier, same "do not act past what was actually asked" posture
    :func:`run_already_done_verify_sweep` follows for its own evidence
    shape.

    *issue_closed*/*issue_body_fetcher*/*decisions*/*remover*/*record* are
    each injectable so a test never needs a live `gh` call or a real
    drive-queue write; defaults are :func:`_issue_closed_default`, a live
    `github_ops.get_issue` body read, :func:`coord.state.
    board_doctor_decisions`, `coord.state.dequeue_drive_queue`, and
    :func:`coord.state.record_board_doctor_decision`.
    """
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415
    from coord.state import board_doctor_decisions, record_board_doctor_decision  # noqa: PLC0415

    is_closed = issue_closed or _issue_closed_default
    all_decisions = decisions if decisions is not None else board_doctor_decisions()
    do_record = record or record_board_doctor_decision

    def _default_body_fetcher(github_repo: str, issue_number: int) -> str | None:
        from coord import github_ops  # noqa: PLC0415

        issue = github_ops.get_issue(github_repo, issue_number)
        return issue.get("body") if isinstance(issue, dict) else None

    fetch_body = issue_body_fetcher or _default_body_fetcher

    def _default_remove(repo_name: str, issue_number: int) -> bool:
        from coord.state import dequeue_drive_queue  # noqa: PLC0415

        # operator=False: this is an automated sweep's own self-heal, not a
        # human's decision — the stranded-prereq guard reads this record to
        # tell the two apart.
        result = dequeue_drive_queue(repo_name, issue_number, operator=False)
        return bool(result.get("removed"))

    remove = remover or _default_remove

    results: list[dict] = []
    for row in rows:
        if row.cause != CAUSE_MERGED_PARTIAL or row.suppressed:
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None:
            continue
        repo_name, issue_number = parsed
        github_repo = _github_slug(repo_name, config)
        try:
            if not is_closed(github_repo, issue_number):
                continue
        except Exception:  # noqa: BLE001 — a flaky read must not sink this pass
            continue
        try:
            body = fetch_body(github_repo, issue_number)
        except Exception:  # noqa: BLE001 — best-effort body fetch only
            body = None
        remainders = _merged_partial_remainder_refs(
            row.key, body, decisions=all_decisions,
        )
        if not remainders:
            continue
        all_remainders_closed = True
        for ref_repo, ref_issue in remainders:
            ref_github = _github_slug(ref_repo, config)
            try:
                if not is_closed(ref_github, ref_issue):
                    all_remainders_closed = False
                    break
            except Exception:  # noqa: BLE001 — a flaky read must not sink this pass
                all_remainders_closed = False
                break
        if not all_remainders_closed:
            continue

        remainder_text = ", ".join(f"{r}#{n}" for r, n in remainders)
        detail = (
            f"{row.key}: issue closed, remainder(s) {remainder_text} also "
            "closed — removing the stale merged-partial row"
        )
        if dry_run:
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "would-remove", "detail": detail,
            })
            continue
        try:
            removed = remove(repo_name, issue_number)
        except Exception as exc:  # noqa: BLE001 — recorded, never raised; the row stays for a human
            results.append({
                "repo": repo_name, "issue": issue_number,
                "action": "remove-failed", "detail": str(exc),
            })
            continue
        # #4513 review: `remove()` returning without raising is NOT the
        # same as it having actually removed the row — only `removed is
        # True` is a confirmed success; a distinct action records the
        # no-op so the decision log never claims a clearance this call
        # never achieved, and `run_sweep`'s withdrawal (which also gates
        # on this exact action) never drops a row that is still there.
        action = (
            ACTION_MERGED_PARTIAL_REMAINDER_DONE if removed
            else ACTION_MERGED_PARTIAL_REMAINDER_NOOP
        )
        do_record({
            "queue": "drive-queue",
            "key": row.key,
            "cause": CAUSE_MERGED_PARTIAL,
            "tier": TIER_AUTO,
            "action": action,
            "count": 0,
            "escalated": False,
            "confidence": queue_diagnose.CONFIDENCE_HIGH,
            "evidence": [detail],
            "dry_run": False,
            "removed": removed,
        })
        results.append({
            "repo": repo_name, "issue": issue_number,
            "action": action,
            "detail": detail, "removed": removed,
        })
    return results


def default_tier_of(cause: str) -> str:
    """Default `tier_of`: delegates to the real C2 policy.

    This harness owns the loop, not the per-cause tier decision — that
    policy lives in :func:`coord.board_doctor_policy.policy_tier_of`, and
    this function exists only so `sweep`/`run_sweep` have a safe default
    that can never silently diverge from it. Deferred import: by the time
    any caller actually invokes a `tier_of`, this module has finished
    loading, so there is no import cycle to worry about.
    """
    from coord.board_doctor_policy import policy_tier_of  # noqa: PLC0415

    return policy_tier_of(cause)


def default_investigate_capacity(config) -> Callable[[StuckRow], bool]:
    """Default `capacity_check` builder: delegates to the real per-repo cap.

    Mirrors :func:`default_tier_of`'s own rationale exactly: `sweep`/
    `run_sweep` need a safe default that can never silently diverge from
    the real policy, which lives in
    :func:`coord.board_doctor_policy.make_investigate_capacity_check`
    (#3770). Deferred import for the same reason as `default_tier_of` —
    no import cycle once this module has finished loading.
    """
    from coord.board_doctor_policy import make_investigate_capacity_check  # noqa: PLC0415

    return make_investigate_capacity_check(config)


class _CapacityCheckUnset:
    """Sentinel TYPE distinguishing "caller did not pass `capacity_check` at
    all" (the default: `run_sweep` builds the real per-repo cap via
    :func:`default_investigate_capacity`) from "caller explicitly passed
    `capacity_check=None`" (disable capacity-gating entirely — e.g. a test
    that wants `sweep`'s other behaviour with no cap in play). A plain
    ``None`` default could not tell these two cases apart. A dedicated
    class (rather than a bare ``object()``) lets `run_sweep`'s own
    *capacity_check* parameter name this sentinel's type honestly in its
    annotation instead of silently accepting a value outside it.
    """


_CAPACITY_CHECK_UNSET = _CapacityCheckUnset()


@dataclass(frozen=True)
class StuckRow:
    """One drive-queue or merge-queue row this sweep looked at."""

    queue: str  # "drive-queue", "merge-queue", "baseline-red", "smoke-no-verdict", or "idle-fleet-root"
    key: str
    state: str
    cause: str
    confidence: str
    evidence: tuple[str, ...] = ()
    #: #3761: True for a real per-row entry :func:`collect_rows` is folding
    #: into a repo-wide :func:`baseline_red_rows` alert rather than acting
    #: on individually. :func:`sweep` must still count it as present (so
    #: `clear_absent_rows` does not treat the fold as "resolved" and wipe
    #: its convergence counter / dismiss its live escalation — the row's
    #: own cause is untouched, only superseded for THIS sweep) while
    #: skipping its own dispatch/counter update entirely — the collapsed
    #: baseline-red row is what alerts, once per repo, not this one.
    suppressed: bool = False
    #: #3777: True only for a row whose cause/confidence this SWEEP itself
    #: just computed from live evidence (:func:`drive_queue_rows`,
    #: :func:`merge_queue_rows`, :func:`baseline_red_rows`,
    #: :func:`_refresh_ceiling_blocked_settled_rows`) — never for
    #: :func:`_episode_stuck_row`'s reconstruction of a *stored* diagnosis,
    #: which can be arbitrarily old and is never re-confirmed by that path.
    #: `_fixit_rebudget_environmental` (`coord/board_doctor_policy.py`)
    #: requires this before it will let a high-confidence cause read as
    #: environmental and skip the #2972 ceiling: bypassing the ceiling on a
    #: stale stored verdict (e.g. a `merge-conflict`/`high` row whose PR has
    #: since merged) would spend this issue's one lifetime fix-it
    #: auto-rebudget leg (#3847) against evidence that is no longer true,
    #: which is exactly what the ceiling exists to stop.
    fresh: bool = False


@dataclass(frozen=True)
class Decision:
    """One row's outcome from a single sweep — the unit both the test
    suite and the decision log assert on."""

    queue: str
    key: str
    cause: str
    tier: str
    #: "auto-dispatch" | "auto-dispatch-noop" | "alert" | "would-alert" |
    #: "alert-failed" | "alert-skipped" | "no-dispatcher" | "converged-noop" |
    #: "suppressed-baseline-red" | "investigate-deferred" |
    #: "convergence-bypass" | "would-convergence-bypass"
    action: str
    count: int
    escalated: bool
    dry_run: bool


@dataclass
class SweepReport:
    """What one call to :func:`sweep` did, for the CLI and for tests."""

    sweep_id: str
    dry_run: bool = False
    decisions: list[Decision] = field(default_factory=list)
    #: ``len(rows)`` this sweep classified — including rows that needed
    #: no decision (e.g. a cause with no dispatcher wired yet). Distinct
    #: from ``len(decisions)``, which is always equal to this today but
    #: is kept separate so a future CLI reader never has to assume the
    #: two stay in lockstep. Lets the CLI's empty-case message say what
    #: was actually observed ("walked N row(s), 0 needed a decision")
    #: instead of asserting nothing is stuck when rows were simply
    #: filtered out upstream of :func:`sweep` (#3758).
    rows_observed: int = 0
    #: #3945: one :class:`~coord.board_doctor_followthrough.Disposition`
    #: per ``merged-partial`` row :func:`run_followthrough_sweep` acted on
    #: this round — separate from *decisions* because the follow-through
    #: disposition isn't a tier/auto_dispatchers/convergence decision (see
    #: the "Merged-partial follow-through" section's module comment).
    followthrough: list[board_doctor_followthrough.Disposition] = field(
        default_factory=list,
    )
    #: #4037: one note per PREDICTED ``after=`` edge
    #: :func:`drop_stale_predicted_after_edges` dropped this round, via
    #: :func:`sweep_predicted_after_edges`. Separate from *decisions* for
    #: the same reason *followthrough* is: dropping a stale edge is not a
    #: tier/auto_dispatchers/convergence decision over a :class:`StuckRow`
    #: at all — it runs over the raw queue, independent of `collect_rows`'
    #: own classification walk.
    dropped_predicted_after_edges: list[str] = field(default_factory=list)
    #: #4038: one :class:`~coord.board_doctor_followthrough.Disposition`
    #: per ``branch-merged-guard`` row :func:`run_refile_sweep` acted on
    #: this round — same "not a tier/auto_dispatchers/convergence decision"
    #: shape as *followthrough* above, kept in its own list rather than
    #: folded into it since the two causes resolve differently (step 4's
    #: deferred close has no `merged-partial` analogue) and a CLI reader
    #: must be able to label each correctly rather than guess from
    #: `action` strings.
    refile: list[board_doctor_followthrough.Disposition] = field(default_factory=list)
    #: #4038: one dict per previously-filed refile
    #: :func:`run_pending_refile_close_sweep` closed as superseded this
    #: round, because its own replacement issue was observed closed.
    refile_closed: list[dict] = field(default_factory=list)
    #: #4036: one dict per ceiling-blocked, ``CAUSE_CI_PENDING``
    #: drive-queue row :func:`run_conflict_fix_ceiling_pending_sweep`
    #: evaluated this round — ``{"repo", "issue", "requeued", "detail"}``.
    #: Same "not a tier/auto_dispatchers/convergence decision" shape as
    #: *followthrough*/*refile* above: waiting for (or acting on) live CI
    #: is not a cause this sweep converges or alerts on.
    conflict_fix_ceiling_pending: list[dict] = field(default_factory=list)
    #: #4048: one dict per :class:`ConfigDriftCandidate`
    #: :func:`run_config_drift_fix_sweep` attempted this round —
    #: ``{"repo", "issue", "applied", "requeued", "refunded", "detail"}``.
    #: Same "not a tier/auto_dispatchers/convergence decision" shape as
    #: *conflict_fix_ceiling_pending* above.
    config_drift_fix: list[dict] = field(default_factory=list)
    #: #4050: one dict per ceiling-blocked, ``CAUSE_INTEGRATION_RED``
    #: drive-queue row :func:`run_base_sync_fix_ceiling_sweep` evaluated
    #: this round — ``{"repo", "issue", "dispatched", "detail"}``. Same
    #: "not a tier/auto_dispatchers/convergence decision" shape as
    #: *conflict_fix_ceiling_pending*/*config_drift_fix* above: this cause
    #: has a positively-confirmed, budget-free remedy the moment the row
    #: is ceiling-blocked, so it is never handed to the generic
    #: investigate-tier fix-it-leg dispatcher (which WOULD refuse — see
    #: #3454 — since that dispatcher's budget is exactly what this row
    #: already exhausted).
    base_sync_fix_ceiling_dispatch: list[dict] = field(default_factory=list)
    #: #4177: one note per entry :func:`merged_partial_dependent_holds`
    #: held or released this round, via
    #: :func:`sweep_merged_partial_dependent_holds`. Same "not a
    #: tier/auto_dispatchers/convergence decision" shape as
    #: *dropped_predicted_after_edges* above — it runs over the raw queue,
    #: independent of `collect_rows`'s own classification walk.
    held_merged_partial_dependents: list[str] = field(default_factory=list)
    #: #4261: one dict per candidate :func:`run_already_done_verify_sweep`
    #: evaluated this round — ``{"repo", "issue", "action", "detail"}``, plus
    #: ``"removed"`` (whether the drive-queue dequeue actually took, not
    #: just attempted) when *action* is ``"closed"``. Same "not a tier/
    #: auto_dispatchers/convergence decision" shape as
    #: *base_sync_fix_ceiling_dispatch* above.
    already_done_verify: list[dict] = field(default_factory=list)
    #: #4482: one dict per candidate :func:`run_duplicate_verify_sweep`
    #: evaluated this round — same shape as *already_done_verify* above
    #: (``{"repo", "issue", "action", "detail"}`` plus ``"removed"`` on a
    #: ``"closed"`` action), for the sibling "cites a specific already-
    #: merged commit/issue" evidence shape that sweep does not itself
    #: handle.
    duplicate_verify: list[dict] = field(default_factory=list)
    #: #4435: one dict per :class:`~coord.preflight_size.RelatednessCluster`
    #: :func:`run_relatedness_cluster_sweep` found this round —
    #: ``{"repo", "issue_numbers", "confidence", "rationale", "alerted"}``.
    #: Same "not a tier/auto_dispatchers/convergence decision" shape as
    #: *already_done_verify* above, for the same reason: the issues a
    #: cluster groups are never drive-queue rows (the whole point is that
    #: nobody has queued them yet), so there is no `StuckRow`, no cause, no
    #: convergence counter to thread through :func:`sweep` for them.
    relatedness_clusters: list[dict] = field(default_factory=list)
    #: #4481: one dict per :class:`~coord.upstream_gaps.PendingGapVerification`
    #: :func:`run_pending_upstream_gap_verify_sweep` evaluated this round —
    #: ``{"repo", "issue", "downstream_repo", "downstream_issue", "action",
    #: "detail"}``. Same "not a tier/auto_dispatchers/convergence decision"
    #: shape as *relatedness_clusters* above: an auto-filed, unverified
    #: `BLOCKED_ON_UPSTREAM` gap is deliberately left unqueued at filing
    #: time (#3977) for a coordinator to confirm by hand, so there is no
    #: `StuckRow`/cause/convergence counter of its own to thread through
    #: :func:`sweep` — this is the sweep that actually does the confirming.
    pending_upstream_gap_verify: list[dict] = field(default_factory=list)
    #: #4507: one dict per :data:`queue_diagnose.CAUSE_PREMISE_REFUSAL`
    #: candidate :func:`run_rescope_clear_sweep` evaluated this round —
    #: ``{"repo", "issue", "action", "detail"}``. Same "not a tier/
    #: auto_dispatchers/convergence decision" shape as *already_done_verify*
    #: above: a stale refusal is cleared and the row requeued outright,
    #: never handed to the generic tier/alert path.
    rescope_clear: list[dict] = field(default_factory=list)
    #: #4512: one dict per triggering fingerprint group
    #: :func:`run_coord_bug_autofile_sweep` evaluated this round —
    #: ``{"cause", "fingerprint", "issue_numbers", "action", "detail",
    #: "coordinator_issue"}``. Same "not a tier/auto_dispatchers/
    #: convergence decision" shape as *rescope_clear* above: the cause is
    #: filed (or linked) to a code-coordinator issue outright, never
    #: handed to the generic tier/alert path.
    coord_bug_autofile: list[dict] = field(default_factory=list)
    #: #4513: one dict per `merged-partial` row
    #: :func:`run_merged_partial_remainder_done_sweep` removed this round —
    #: ``{"repo", "issue", "action", "detail", "removed"}``. Same "not a
    #: tier/auto_dispatchers/convergence decision" shape as
    #: *already_done_verify* above: the issue is already closed, so there
    #: is nothing left to close here, only a stale drive-queue row the
    #: ordinary `merged-partial` follow-through path never revisits once
    #: its own issue closes.
    merged_partial_remainder_done: list[dict] = field(default_factory=list)
    #: #4562: one dict per :data:`queue_diagnose.CAUSE_PREMISE_REFUSAL`
    #: candidate :func:`run_prerequisite_recheck_sweep` evaluated this
    #: round — ``{"repo", "issue", "action", "detail"}``, *action* one of
    #: ``"requeued"``, ``"would-requeue"``, ``"unverified"``, ``"clear-
    #: failed"``, ``"requeue-failed"``, ``"requeue-noop"``. Same "not a
    #: tier/auto_dispatchers/convergence decision" shape as *rescope_clear*
    #: above — a confirmed citation is cleared and requeued outright; an
    #: unconfirmed one is recorded (``"unverified"``) but leaves the row
    #: exactly where the ordinary alert tier found it.
    prerequisite_recheck: list[dict] = field(default_factory=list)
    #: #4556: one dict per row :func:`run_stuck_finalizing_heal_sweep`
    #: healed this round — ``{"repo", "issue", "assignment_id", "action",
    #: "detail"}``. Same "not a tier/auto_dispatchers/convergence decision"
    #: shape as *rescope_clear* above: a size-triage or ordinary review leg
    #: wedged non-terminal at ``status='finalizing'`` is driven to terminal
    #: outright, through the same `coord.state.mark_notified` seam a live
    #: completion would have used, never handed to the generic tier/alert
    #: path.
    stuck_finalizing_healed: list[dict] = field(default_factory=list)


def merge_queue_rows(
    entries: Sequence[Any],
    *,
    now: float | None = None,
    stale_after_seconds: float | None = None,
) -> list[StuckRow]:
    """Local cause mapping for merge-queue rows (#3758).

    :func:`coord.queue_diagnose.run_pass` only understands drive-queue
    ``QueueEntry`` rows (#2276 Phase 1); the merge-queue's own state
    vocabulary is already thin (``pending``/``merging``/``merged``/
    ``conflict``/``skipped``/``human_required``), so this reuses
    ``queue_diagnose``'s ``CAUSE_*`` vocabulary rather than inventing a
    second one, and needs no `gh` call — the already-refreshed
    ``QueuedMerge.state``/``.error`` is evidence enough for a cause this
    coarse.

    Two #3887 refinements on top of the plain state->cause table
    (:data:`_MERGE_QUEUE_STUCK_CAUSE`):

    * A ``human_required`` entry whose ``error`` carries
      `coord.merge_queue.CONFLICT_FIX_HEAD_UNMOVED_SIGNAL` is relabelled
      :data:`CAUSE_CONFLICT_FIX_HEAD_UNMOVED` instead of the generic
      :data:`coord.queue_diagnose.CAUSE_GATE_BLOCKED` — this is a sharper
      reading of the SAME live evidence `_MERGE_QUEUE_STUCK_CAUSE` already
      has in hand, not a reclassification of a settled verdict, so it
      belongs here rather than in a post-hoc ``_reclassify_*`` pass.
    * A ``pending`` OR ``merging`` entry (otherwise invisible to this
      function entirely — waiting its turn, or mid-attempt, is not stuck)
      whose ``last_attempt`` is set and at least
      :data:`MERGE_PENDING_STALE_AFTER_SECONDS` old is labelled
      :data:`CAUSE_MERGE_PENDING_STUCK` — but only as a cheap candidate
      filter. Staleness alone is not proof the row is actually stuck
      (see :func:`_confirm_merge_pending_stuck`'s docstring), so this
      label never reaches a caller un-confirmed: :func:`collect_rows`
      always runs it through that live re-check before the cause is
      acted on or escalated. #3918 review: an entry whose ``last_attempt``
      is ``None`` (the merge gate has never actually been evaluated at
      all) is deliberately NOT folded into this filter even though it
      looks like the same shape aged off ``enqueued_at`` instead — this
      function's own ``cause`` becomes the caller's ``covered_keys``
      BEFORE :func:`_confirm_merge_pending_stuck` gets a chance to drop an
      unconfirmed candidate, so minting a row here that confirmation then
      silently drops (its own documented, correct behavior for a row that
      is merely waiting on something ordinary — CI still running, a
      #3886 reservation held) would make the row invisible to
      :func:`no_progress_rows` too, for the one state that caller's own
      nudge-based `running` shape (#3918) is positioned to catch instead:
      the owning drive is very likely still alive and polling, so leaving
      this entry OFF this filter is what lets that shape see it.

      #4332 (follow-up on #4120's own "Expected #1"): ``merging`` joins
      ``pending`` in this filter because it is the SAME "stale candidate,
      not yet proof" shape, one state later — :func:`coord.merge_queue.
      process` sets ``entry.state = MERGING`` and ``entry.last_attempt =
      time.time()`` together, immediately before the single `gh_ops.
      merge_pr` call that resolves to ``merged``/``conflict`` within the
      SAME function call; a persisted row still reading ``merging`` after
      the staleness floor means that one call never returned — the
      process crashed or was killed mid-attempt — not that a merge is
      genuinely in flight. Before this, such a row was invisible to this
      ENTIRE sweep: :data:`_MERGE_QUEUE_STUCK_CAUSE` has no entry for
      ``merging`` (it is not a cause `queue_diagnose` recognises as
      "stuck" on its own — a live attempt is normal, not a problem), and
      the ``pending``-only fallback above never matched it either. #4120's
      review=approved/Test=passed + CI-stranded incident shape is not
      specific to the drive-queue row's own last known state; a dead
      process can leave a merge-queue row stuck exactly this way too, and
      :func:`_confirm_merge_pending_stuck`'s live re-check below already
      re-derives the real gate fresh — it is never more trusting of a
      ``merging`` candidate than a ``pending`` one.

    *now* defaults to :func:`time.time` — overridable so a replay test can
    assert on a fixed, reproducible staleness window.

    *stale_after_seconds* (#4027) overrides :data:`MERGE_PENDING_STALE_AFTER_SECONDS`
    for this call only — :func:`run_sweep`'s ``mechanical_causes``-filtered
    (tight-cadence) call threads a much shorter window through here so the
    "green/approved/mergeable but the ordinary merge tick keeps missing it"
    shape does not wait up to 30 minutes just because the general-purpose
    pre-filter does; the live re-check in :func:`_confirm_merge_pending_stuck`
    still has to confirm the row before anything acts on it either way, so
    shortening this cheap candidate window never trades away correctness.
    """
    import time as _time  # noqa: PLC0415

    from coord.merge_queue import (  # noqa: PLC0415
        CONFLICT_FIX_HEAD_UNMOVED_SIGNAL,
        MERGING,
        PENDING,
    )

    moment = _time.time() if now is None else now
    stale_after = (
        MERGE_PENDING_STALE_AFTER_SECONDS if stale_after_seconds is None else stale_after_seconds
    )
    rows: list[StuckRow] = []
    for entry in entries:
        cause = _MERGE_QUEUE_STUCK_CAUSE.get(entry.state)
        if (
            cause == queue_diagnose.CAUSE_GATE_BLOCKED
            and CONFLICT_FIX_HEAD_UNMOVED_SIGNAL in (entry.error or "")
        ):
            cause = CAUSE_CONFLICT_FIX_HEAD_UNMOVED
        if cause is None:
            # #4332: `merging` joins `pending` here — see the docstring's
            # #4332 paragraph for why a persisted `merging` row past the
            # SAME staleness floor is the identical "stale candidate, not
            # yet proof" shape, never a merge genuinely still in flight.
            if (
                entry.state in (PENDING, MERGING)
                and entry.last_attempt is not None
                and moment - entry.last_attempt >= stale_after
            ):
                cause = CAUSE_MERGE_PENDING_STUCK
            else:
                continue
        evidence = (f"merge_queue.state={entry.state}",)
        if entry.error:
            evidence += (f"error={entry.error}",)
        rows.append(
            StuckRow(
                queue="merge-queue",
                key=f"{entry.repo_name}#{entry.issue_number}",
                state=entry.state,
                cause=cause,
                confidence=queue_diagnose.CONFIDENCE_HIGH,
                evidence=evidence,
                fresh=True,
            )
        )
    return rows


def _confirm_merge_pending_stuck(
    rows: list[StuckRow], merge_entries: Sequence[Any], *, board: Board, config
) -> list[StuckRow]:
    """Keep :data:`CAUSE_MERGE_PENDING_STUCK` only for a row this sweep can
    confirm, LIVE, actually reads green/approved/mergeable (#3887).

    :func:`merge_queue_rows` mints this cause off ``entry.last_attempt``
    staleness alone, which is not proof every gate is clear — two
    reachable counterexamples: (a) an entry a conflict-fix rebase just
    returned to `PENDING` (`coord.merge_queue.reconcile_conflict_entries`)
    whose CI is now re-running on the new head, routinely past this
    cause's own staleness window; (b) an entry deferred behind another
    entry's #3886 per-repo merge-gate reservation, whose `last_attempt`
    predates the reservation and never refreshes while it holds. Both are
    healthy rows waiting on something ordinary, not a stuck merge tick.

    `coord.merge_queue.entry_gate_status` already evaluates review, smoke,
    CI, the epic-closing-keyword gate AND the #3886 reservation, in the
    SAME order `process()` would — one re-derivation covers both
    counterexamples above, the same "ask the live gate, don't guess"
    posture `coord.board_doctor_policy._sealed_confined_lines` already
    takes for a different cause. This re-derivation never reads
    *entry*'s own stored ``state`` at all (see its own docstring) — a
    #4332 ``merging``-stale candidate (:func:`merge_queue_rows`'s own
    #4332 paragraph) is re-checked by the identical call, on equal
    footing with a ``pending``-stale one; nothing here needs to special-
    case which state produced the candidate. Fail-closed throughout: no matching
    merge-queue entry, no CI store configured, a `gh` read that raises, or
    a gate that reads anything other than `coord.merge_queue.PLAN_READY`
    all drop the row from this sweep rather than mint a cause this sweep
    cannot actually back up — a missed, truly stuck row simply waits for
    the next sweep, while a false "stuck" label would otherwise burn a
    convergence-ladder slot (and eventually a human page) for a row that
    was never wrong.

    #4120: a SECOND, narrower way to confirm this cause — a row whose live
    gate reads :func:`coord.merge_queue.is_ci_failed_reason` (every OTHER
    gate — review, smoke, UAT, epic-keyword, the #3886 reservation —
    already read clear; CI is the one open question) AND whose failing
    check(s) are ALL classified verdictless by
    :func:`coord.merge_queue.ci_infra_reason` (never assigned a runner, or
    died before checkout — #1892's own GitHub-capacity signature, e.g. a
    macOS runner cancellation). A live drive already auto-reruns exactly
    this shape under `ci_infra_reruns`'s bound before ever spending a
    launch attempt on it; a drive that exited first (its deadline, or the
    #2972 fix-round ceiling) leaves the PR permanently stuck on a failure
    that says nothing about the code, with nothing left to retry it,
    because this sweep used to require the FULL gate read clear before
    acting at all. This still never claims the row is `PLAN_READY` — it
    stays confirmed on this narrower evidence and is handed, unmodified,
    to the SAME `merge` action (`coord.merge_queue.process()`), which
    re-confirms every gate live a second time and only ever reruns/merges
    if ITS OWN read agrees; a genuinely red or still-pending check is
    simply left alone by both classifiers and this row is dropped like any
    other unconfirmed reading.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.ci_store import build_ci_store, failed_checks  # noqa: PLC0415
    from coord.merge_queue import (  # noqa: PLC0415
        PLAN_READY,
        ci_infra_reason,
        entry_gate_status,
        is_ci_failed_reason,
    )

    entries_by_key = {
        f"{entry.repo_name}#{entry.issue_number}": entry for entry in merge_entries
    }
    confirmed: list[StuckRow] = []
    for row in rows:
        if row.queue != "merge-queue" or row.cause != CAUSE_MERGE_PENDING_STUCK:
            confirmed.append(row)
            continue
        entry = entries_by_key.get(row.key)
        live_ready = False
        verdictless_note = ""
        if entry is not None:
            try:
                ci_cfg = config.ci_store
                ci_store = build_ci_store(
                    ci_cfg.type or "github", host=ci_cfg.host, token_env=ci_cfg.token_env,
                )
                status, reason = entry_gate_status(
                    entry, board, config, ci_store, github_ops,
                )
                live_ready = status == PLAN_READY
                if (
                    not live_ready
                    and is_ci_failed_reason(reason)
                    and entry.pr_number
                ):
                    checks = ci_store.list_checks_for_pr(
                        entry.repo_github, entry.pr_number,
                    )
                    infra_reason = ci_infra_reason(
                        ci_store, entry.repo_github, entry.pr_number,
                        failed_checks(checks),
                    )
                    if infra_reason is not None:
                        live_ready = True
                        verdictless_note = (
                            f"merge_queue: {infra_reason} — every other "
                            "gate already reads clear (#4120); handing off "
                            "to `coord merge --only` for the #1892 "
                            "auto-rerun rather than waiting on a dead drive"
                        )
            except Exception:  # noqa: BLE001 — best-effort live confirm; see docstring
                _log.debug(
                    "board-doctor: merge-pending-stuck live confirm failed for %s",
                    row.key, exc_info=True,
                )
                live_ready = False
        if live_ready:
            confirmed.append(
                replace(row, evidence=row.evidence + (verdictless_note,))
                if verdictless_note
                else row
            )
        # else: not confirmed stuck THIS sweep — drop it rather than act
        # (or escalate) on an unconfirmed reading.
    return confirmed


#: Synthetic issue number for the one-row-per-repo :func:`baseline_red_rows`
#: key — never a real GitHub issue number (those start at 1), so it can
#: never collide with a genuine per-issue row for the same repo in
#: `coord.state`'s escalation/convergence tables.
_BASELINE_RED_ROW_ISSUE = 0


def baseline_red_rows(
    blocked_streaks: Mapping[str, int],
    host_env_red_hosts: Mapping[str, str] | None = None,
) -> list[StuckRow]:
    """One :class:`StuckRow` per repo whose base is confirmed red (#3386).

    *blocked_streaks* is ``{repo: streak}`` for every repo already past
    `coord.state.BASELINE_RED_STREAK_LIMIT` consecutive confirmed-red
    classifications (`coord.state.baseline_red_merge_blocked`) — callers
    build it by filtering `coord.state.baseline_red_streaks()` through
    that predicate, never by re-deriving the threshold here (#2096: one
    question, one answer). Collapses to exactly one row per repo — key
    ``f"{repo}#{_BASELINE_RED_ROW_ISSUE}"`` — regardless of how many real
    rows that repo has in either queue, so the escalation ladder files ONE
    alert for the repo, not one per stuck PR: the rows underneath are not
    individually wrong, the base is.

    *host_env_red_hosts* (#4312) is ``{repo: host}`` for every repo in
    *blocked_streaks* whose streak :func:`host_env_baseline_red_host` has
    pinned to a SINGLE host that disagrees with every other host running
    the same base — e.g. a macOS-only Test leg going red while Linux hosts
    stay green on an identical commit. A repo present there gets
    :data:`CAUSE_HOST_ENV_BASELINE_RED` instead of the plain
    :data:`CAUSE_BASELINE_RED`, naming the host in *evidence*, so this
    never reads as "the repo-wide base is broken" when the evidence only
    supports "this one host's environment is". Defaults to ``None`` (every
    existing caller keeps the pre-#4312 plain classification).
    """
    host_env_red_hosts = host_env_red_hosts or {}
    rows = []
    for repo_name, streak in blocked_streaks.items():
        host = host_env_red_hosts.get(repo_name)
        evidence = (f"baseline_red_streak={streak}",)
        if host is not None:
            cause = CAUSE_HOST_ENV_BASELINE_RED
            evidence = evidence + (f"host={host}",)
        else:
            cause = CAUSE_BASELINE_RED
        rows.append(
            StuckRow(
                queue="baseline-red",
                key=f"{repo_name}#{_BASELINE_RED_ROW_ISSUE}",
                state="blocked",
                cause=cause,
                confidence=queue_diagnose.CONFIDENCE_HIGH,
                evidence=evidence,
                fresh=True,
            )
        )
    return rows


def host_env_baseline_red_host(board: Board, repo_name: str) -> str | None:
    """Name the single host behind *repo_name*'s current baseline-red
    streak, when the streak is host-specific rather than repo-wide (#4312).

    Walks *repo_name*'s Test-stage verdicts (both `board.active` and
    `board.completed`) newest-first and reconstructs the SAME consecutive
    window `coord.state._record_test_verdict_local` counts into the
    persisted streak: a `skipped`/`baseline_red`-confirmed verdict extends
    the window, a genuine `passed` verdict (`coord.state.
    is_genuine_test_pass` — the SAME predicate that function uses to clear
    the streak, #2096: one question, one answer) closes it, and anything
    else (`failed`, an unconfirmed `passed`) is skipped over without
    affecting either.

    `record_test_verdict` writes a verdict onto the PARENT `type="work"`
    row (`coord.notify`'s `review_of_assignment_id` fold), whose own
    `machine_name` is the WORK host, not the host that ran the Test leg —
    those are routinely different machines (`coord.smoke.
    rank_smoke_machines` deliberately prefers a host different from the
    worker). Every verdict is therefore attributed to the `type="smoke"`
    child row `review_of_assignment_id` points at — that row's
    `machine_name` IS the Test leg's actual host — falling back to the
    verdict row's own `machine_name` only when no such child is found (the
    row already IS the smoke leg itself, e.g. a fan-out partition that
    self-records its own verdict, #3182).

    A #3182 capability-partition fan-out self-records each leg's own
    verdict directly onto that leg's `type="smoke"` row, THEN folds the
    worst-wins aggregate onto the same parent `record_test_verdict` would
    have written a single-leg verdict to (`coord.smoke.
    finalize_smoke_fanout`). Counting the parent's aggregate as a SECOND
    verdict on top of each leg's own would double up every fanned-out Test
    round, so a parent whose children already carry their own verdicts is
    dropped — each leg is counted once, under its own real host.

    Returns the one machine name behind every verdict in that window when,
    and only when, (a) that window names exactly one machine, and (b) at
    least one OTHER machine has a genuine `passed` verdict for the same
    `test_base_sha` the window's own verdicts carry (falling back to any
    other machine's genuine `passed` at all, for the rare case none of the
    window's own verdicts recorded a `test_base_sha`). Returns ``None``
    otherwise — including when every host agrees, or when nothing else
    contradicts the redness — so callers default to the repo-wide
    :data:`CAUSE_BASELINE_RED` unless this positively identifies a single
    disagreeing host.
    """
    from coord.state import is_genuine_test_pass  # noqa: PLC0415

    assignments = [a for a in (*board.active, *board.completed) if a.repo_name == repo_name]

    def _test_host(a: Assignment) -> str:
        if a.type != "smoke":
            child = next(
                (
                    c for c in assignments
                    if c.type == "smoke" and c.review_of_assignment_id == a.assignment_id
                ),
                None,
            )
            if child is not None:
                return child.machine_name
        return a.machine_name

    # #3182: a fan-out leg self-records its own verdict onto ITS OWN
    # `type="smoke"` row before `finalize_smoke_fanout` folds the
    # worst-wins aggregate onto the parent — excluding any parent that has
    # such a child keeps each leg's verdict counted exactly once, under
    # its own real host, instead of once per leg PLUS once more for the
    # parent's derived fold of the same round.
    fanned_out_parents = {
        a.review_of_assignment_id
        for a in assignments
        if a.type == "smoke" and a.test_state is not None and a.review_of_assignment_id
    }
    verdicts = [
        a for a in assignments
        if a.test_state is not None and a.assignment_id not in fanned_out_parents
    ]
    verdicts.sort(key=lambda a: a.finished_at or a.dispatched_at or 0.0, reverse=True)

    red_hosts: set[str] = set()
    red_base_shas: set[str] = set()
    other_pass_hosts_same_base: set[str] = set()
    other_pass_hosts_any: set[str] = set()
    in_window = True
    for a in verdicts:
        is_red_skip = a.test_state == "skipped" and a.test_confirmation == "baseline_red"
        is_genuine_pass = is_genuine_test_pass(a.test_state, a.test_confirmation)
        host = _test_host(a)
        if in_window:
            if is_red_skip:
                red_hosts.add(host)
                if a.test_base_sha:
                    red_base_shas.add(a.test_base_sha)
                continue
            if is_genuine_pass:
                in_window = False
            else:
                # Neither extends nor closes the window (#3386's own
                # increment/clear branches agree) — skip over it.
                continue
        if is_genuine_pass:
            other_pass_hosts_any.add(host)
            if a.test_base_sha and a.test_base_sha in red_base_shas:
                other_pass_hosts_same_base.add(host)

    if len(red_hosts) != 1:
        return None
    red_host = next(iter(red_hosts))
    other_pass_hosts_same_base.discard(red_host)
    other_pass_hosts_any.discard(red_host)

    if red_base_shas:
        return red_host if other_pass_hosts_same_base else None
    return red_host if other_pass_hosts_any else None


def baseline_red_window_base_shas(board: Board, repo_name: str) -> frozenset[str]:
    """The ``test_base_sha`` values actually behind *repo_name*'s CURRENT
    baseline-red streak (#4510) — the same consecutive window
    :func:`host_env_baseline_red_host` reconstructs (see its own
    docstring for the exact extend/close rules), narrowed to just the
    SHAs the window's own ``skipped``/``baseline_red``-confirmed verdicts
    carry.

    ``coord.state.baseline_red_streaks`` only counts occurrences — it has
    no SHA of its own — so a caller that wants to check LIVE evidence
    (e.g. a GitHub Actions run) against the SAME commit the streak is
    actually about, rather than whatever the base branch's tip happens to
    be right now, needs this reconstruction
    (:func:`coord.board_doctor_policy.base_workflow_cancelled_only_rerun`
    is the one caller). Returns an empty set when nothing in the window
    recorded a ``test_base_sha`` at all — callers must treat that as
    "cannot tie this to a commit", never as "any commit matches".
    """
    from coord.state import is_genuine_test_pass  # noqa: PLC0415

    assignments = [a for a in (*board.active, *board.completed) if a.repo_name == repo_name]
    # #3182: exclude a fan-out parent whose own child `type="smoke"` legs
    # already self-recorded this round's verdict — same exclusion
    # `host_env_baseline_red_host` applies, for the same reason: counting
    # the parent's folded aggregate on top of each leg's own would double
    # up a single round.
    fanned_out_parents = {
        a.review_of_assignment_id
        for a in assignments
        if a.type == "smoke" and a.test_state is not None and a.review_of_assignment_id
    }
    verdicts = [
        a for a in assignments
        if a.test_state is not None and a.assignment_id not in fanned_out_parents
    ]
    verdicts.sort(key=lambda a: a.finished_at or a.dispatched_at or 0.0, reverse=True)

    red_base_shas: set[str] = set()
    for a in verdicts:
        if a.test_state == "skipped" and a.test_confirmation == "baseline_red":
            if a.test_base_sha:
                red_base_shas.add(a.test_base_sha)
            continue
        if is_genuine_test_pass(a.test_state, a.test_confirmation):
            break
        # Neither extends nor closes the window — skip over it, same as
        # `host_env_baseline_red_host`'s identical branch.
    return frozenset(red_base_shas)


#: Synthetic queue for the one-row-per-root alert a repo idling entirely
#: behind one or more blocked/parked roots gets — distinct from the root's
#: own ordinary ``queue="drive-queue"`` row so the two keep separate
#: convergence/backoff counters (`sweep`'s ``touched`` set is keyed on
#: ``(queue, key)``, never ``key`` alone) and so `run_sweep` can route it to
#: its own delivery path (:func:`coord.notify.post_idle_fleet_root_alert`)
#: instead of the ordinary per-row escalation.
IDLE_FLEET_ROOT_QUEUE = "idle-fleet-root"


def _transitive_dependent_count(key: str, dependents_of: Mapping[str, Sequence[str]]) -> int:
    """How many entries, at any chain depth, have *key* somewhere in their
    ``after=`` ancestry — walks *dependents_of* (``dep -> [keys naming it]``)
    rather than counting only direct edges, so a root's evidence line names
    the full chain behind it, not just its immediate dependents.
    """
    seen: set[str] = set()
    stack = list(dependents_of.get(key, ()))
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(dependents_of.get(current, ()))
    return len(seen)


def idle_fleet_root_rows(
    entries: Sequence[Any],
    rows: Sequence[StuckRow] = (),
    *,
    blocked_streaks: Mapping[str, int] | None = None,
) -> list[StuckRow]:
    """One :class:`StuckRow` per root a whole repo sits idle behind.

    A repo is idle when none of its drive-queue entries is ``running`` —
    a ``waiting`` entry counts for nothing here: once its own ``after=``
    chain bottoms out on a terminal park, `_resolve_prereqs` leaves it
    `waiting` forever rather than ever reaching `blocked` (see
    :func:`coord.notifier.collect.halted_drives`'s own docstring for the
    identical shape), so treating `waiting` as "still making progress"
    is exactly how a repo can sit idle behind a parked root with nothing
    ever firing.

    A root is a `blocked`/`parked` entry whose own ``last_reason`` is NOT
    one of `_resolve_prereqs`'s after-chain cascade verdicts
    (:func:`coord.drive_queue.is_unsatisfiable_prereq_reason`) — i.e. it
    is stuck for its OWN reason, not because a pre-req of its own is.
    Every other entry chained behind it inherits that cascade verdict as
    its own ``last_reason`` and is excluded, leaving exactly the root(s) —
    regardless of ``attempts`` or which specific marker its reason
    carries, so a confirmed-shut-gate/exhausted-budget block and a
    #1844/#2019/#2972/#3522 permanent block both qualify as roots just
    like a terminal park does.

    *rows* is this same sweep's already-classified rows
    (:func:`_collect_rows_with_board`'s own accumulator at the point this
    is called) — reused for a root's cause/confidence/evidence rather than
    re-deriving a second, narrower classification here: a root's cause is
    whatever `coord.queue_diagnose.run_pass` (or the stored episode it
    settled from) already concluded for that exact key, which covers the
    full cause vocabulary, not just a handful of labels invented for this
    check. A root with no matching row (no episode ever opened for it)
    falls back to :func:`coord.drive_queue.classify_unreachable_wait_cause`
    — but ONLY once :func:`coord.drive_queue.is_unreachable_wait_shape`
    has first confirmed the entry actually has no branch/PR/merge-queue
    row for any sweep to have formed an opinion about (#4561): that
    function's own docstring is explicit that its fallback label
    (``"never dispatched"``) is meaningful only for a row already past
    that shape gate, and calling it unconditionally here reached exactly
    the quadraui#4103/PR#4161 incident this closes — a row WITH a PR,
    five work legs and four conflict-fix legs got paged as "never
    dispatched" purely because no episode happened to cover it this
    sweep. An entry that fails the shape check falls back to
    :data:`coord.queue_diagnose.CAUSE_UNKNOWN` instead — an honest "this
    sweep could not say why", never a specific, false claim about the
    entry's own dispatch history — and, unlike every other cause here,
    this fallback ALWAYS emits the row (see the alert-tier paragraph
    below): it has real dispatch history (``entry.attempts``,
    ``entry.last_reason``) worth naming, so it alerts rather than
    silently dropping the root.

    *blocked_streaks* (repos already past the baseline-red merge-block
    threshold) are skipped outright — :func:`baseline_red_rows` already
    files the one repo-wide alert those need; a root's own drive-queue row
    is `suppressed` for exactly this reason and must not also page here
    under a fallback classification.

    Only emits a root whose cause :func:`default_tier_of` says is
    alert-tier — a cause this epic already auto-fixes needs no second,
    redundant page; its own handler already acts on the root directly.
    EXCEPT a root whose own ``last_reason`` carries a
    #1844/#2019/#2972/#3522 permanent-block marker
    (:func:`coord.drive_queue.is_permanent_block_reason`): that marker is
    written only once a handler has already tried and given up (e.g. the
    #2972 fix-round ceiling text an exhausted CI-red/gate-blocked
    investigate-tier retry stream stamps into ``last_reason`` once its own
    budget is spent — `coord.drive_queue.is_fix_round_ceiling_reason`),
    so the cause's normally-auto tier no longer describes this instance;
    this always alerts for it, unconditionally. A root with no matching
    row, no unreachable-wait shape, and no permanent-block marker either
    (the "real dispatch history" fallback just above) alerts
    unconditionally too: its bare ``CAUSE_UNKNOWN`` would otherwise read
    `default_tier_of`'s auto tier for an ordinary live drive-queue row
    and go unpaged here, where there is no such row for any per-cause
    handler to actually act on.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_BLOCKED,
        STATE_PARKED,
        STATE_RUNNING,
        classify_unreachable_wait_cause,
        is_permanent_block_reason,
        is_unreachable_wait_shape,
        is_unsatisfiable_prereq_reason,
    )

    rows_by_key: dict[str, StuckRow] = {}
    for row in rows:
        if row.queue == "drive-queue" and not row.suppressed:
            rows_by_key.setdefault(row.key, row)

    by_repo: dict[str, list[Any]] = {}
    for entry in entries:
        by_repo.setdefault(entry.repo, []).append(entry)

    out: list[StuckRow] = []
    for repo_name, repo_entries in by_repo.items():
        if blocked_streaks and repo_name in blocked_streaks:
            continue
        if any(e.state == STATE_RUNNING for e in repo_entries):
            continue
        dependents_of: dict[str, list[str]] = {}
        for e in repo_entries:
            for dep in e.after:
                dependents_of.setdefault(dep, []).append(e.key)
        for entry in repo_entries:
            if entry.state not in (STATE_BLOCKED, STATE_PARKED):
                continue
            if is_unsatisfiable_prereq_reason(entry.last_reason):
                continue
            root_row = rows_by_key.get(entry.key)
            # #4561: both fallback branches below mint a bare
            # `CAUSE_UNKNOWN` with NO real row to route through the
            # ordinary per-cause dispatch — `default_tier_of(CAUSE_UNKNOWN)`
            # reads `TIER_AUTO` (it IS investigate-eligible for a real
            # drive-queue row with a live episode), which would wrongly
            # silence this synthetic root alert the same way the
            # permanent-block override below already guards against for
            # its own case. `force_alert` makes both fallbacks bypass the
            # tier gate unconditionally, the same as the permanent-block
            # case always has.
            force_alert = False
            if root_row is not None:
                cause = root_row.cause
            elif is_unreachable_wait_shape(entry):
                cause = classify_unreachable_wait_cause(entry)
            elif is_permanent_block_reason(entry.last_reason):
                # #4561: no live row and no confirmed unreachable-wait
                # shape, but the entry's OWN `last_reason` already names
                # a definitive #1844/#2019/#2972/#3522 permanent-block
                # marker — honest enough to still alert on, without
                # inventing a specific cause this fallback has no
                # evidence for.
                cause = queue_diagnose.CAUSE_UNKNOWN
                force_alert = True
            else:
                # #4561: a root with real dispatch history (a PR,
                # assignments, a retry stream still under budget) must
                # never be asserted "never dispatched" just because no
                # episode covers it THIS sweep (see the docstring above).
                # With no shape/permanent-block evidence either, this
                # fallback has no SPECIFIC cause to name — but it still
                # has real dispatch history to report (`entry.attempts`,
                # `entry.last_reason`), so it alerts honestly as
                # `CAUSE_UNKNOWN` rather than staying silent: an idle
                # fleet wedged behind this root still needs a page, just
                # not one that invents a cause this sweep never
                # confirmed.
                cause = queue_diagnose.CAUSE_UNKNOWN
                force_alert = True
            if (
                default_tier_of(cause) != TIER_ALERT
                and not is_permanent_block_reason(entry.last_reason)
                and not force_alert
            ):
                continue
            confidence = (
                root_row.confidence if root_row is not None else queue_diagnose.CONFIDENCE_HIGH
            )
            own_evidence = (
                root_row.evidence if root_row is not None
                else (f"attempts={entry.attempts}", f"last_reason: {entry.last_reason}")
            )
            out.append(
                StuckRow(
                    queue=IDLE_FLEET_ROOT_QUEUE,
                    key=entry.key,
                    state=entry.state,
                    cause=cause,
                    confidence=confidence,
                    evidence=(
                        f"{repo_name}: 0 running drive-queue rows",
                        f"{_transitive_dependent_count(entry.key, dependents_of)} "
                        "row(s) queued behind this root",
                        *own_evidence,
                    ),
                    fresh=root_row.fresh if root_row is not None else True,
                )
            )
    return out


#: Assignment types `coord.state.reset_work_test_state`/`test_reset_candidates`
#: can clear with no `assignment_id` (`coord.state._test_reset_where`). A
#: `test-author`/`mock-author` row parked on the same mute-leg tally needs
#: its own `assignment_id` threaded through to be clearable at all — this
#: detector has no row to thread (`StuckRow` carries only `queue`/`key`, not
#: `assignment_id`), so it is restricted to the types the handler can
#: actually reach rather than minting a `StuckRow` `sweep_smoke_requeue`
#: would see as "no live row" every sweep forever (`auto-dispatch-noop`
#: with no path to the alert tier, since the row never stops matching this
#: detector's predicate to let `clear_absent_rows` give up on it).
_SMOKE_REQUEUE_REACHABLE_TYPES = frozenset({"work", "plan", "epic-decompose"})


def smoke_no_verdict_rows(board: Board) -> list[StuckRow]:
    """One :class:`StuckRow` per *issue* with an assignment parked on a
    no-verdict smoke leg.

    #3760 Action 5 / #2244: `coord.notify._record_smoke_verdict` parks an
    assignment at ``test_state=TEST_STATE_BLOCKED`` with a
    `coord.smoke.mute_smoke_tally`-prefixed `test_reason` once
    `coord.smoke.mute_smoke_legs` reaches `coord.smoke.MUTE_SMOKE_LEG_BUDGET`
    consecutive Test-stage legs that ended without printing a verdict marker
    (not a genuine suite result). That predicate is read directly off the
    live `test_state`/`test_reason` the board already carries — never
    re-derived — and is exactly what naturally excludes the two sibling
    retry-budget parks (#3315's environmental-retry, #3737's
    abandoned-background): each writes its own distinct tally marker text
    that `coord.smoke.mute_smoke_legs` does not match, so neither is ever
    picked up here.

    Restricted to :data:`_SMOKE_REQUEUE_REACHABLE_TYPES` — a parked
    ``test-author``/``mock-author`` row is invisible to
    `coord.state.reset_work_test_state` without its own `assignment_id`,
    which this detector has no row to carry, so including it here would
    only mint a `StuckRow` the handler can never actually clear.

    Deduped by issue (``f"{repo_name}#{issue_number}"``): two parked
    assignments on the same issue produce exactly one row, since
    `coord.board_doctor_permissions.sweep_smoke_requeue` clears every
    matching row for the issue in a single call and a second, duplicate
    `StuckRow` for the same ``(queue, key)`` would only double-count the
    sweep's own convergence/decision bookkeeping for one real episode.

    *board* is a single already-built `coord.models.Board` (callers pass
    the one `collect_rows` already builds for `queue_diagnose.GhLiveProbe`,
    rather than this function calling `coord.state.build_board` a second
    time). Walks ``board.active + board.completed`` since a parked
    assignment may have already been marked done in some callers' boards.
    """
    from coord.smoke import (  # noqa: PLC0415
        MUTE_SMOKE_LEG_BUDGET,
        TEST_STATE_BLOCKED,
        mute_smoke_legs,
    )

    seen: dict[str, StuckRow] = {}
    for assignment in (*board.active, *board.completed):
        if assignment.type not in _SMOKE_REQUEUE_REACHABLE_TYPES:
            continue
        if assignment.test_state != TEST_STATE_BLOCKED:
            continue
        legs = mute_smoke_legs(assignment.test_reason)
        if legs < MUTE_SMOKE_LEG_BUDGET:
            continue
        key = f"{assignment.repo_name}#{assignment.issue_number}"
        if key in seen:
            continue
        seen[key] = StuckRow(
            queue="smoke-no-verdict",
            key=key,
            state="blocked",
            cause=CAUSE_SMOKE_NO_VERDICT,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(f"mute_smoke_legs={legs}",),
            fresh=True,
        )
    return list(seen.values())


def host_unreachable_rows(
    board: Board, *, unreachable_minutes_fn=None,
) -> list[StuckRow]:
    """One :class:`StuckRow` per *issue* with a live leg stuck `running` on
    a machine that `coord.reconcile` has been unable to reach continuously
    for at least `coord.reconcile.HOST_UNREACHABLE_LOST_MINUTES` (#4303).

    This is the board-doctor DIAGNOSIS for the exact incident #4303 was
    filed for: quadrafiles#48's Test leg sat `status="running"` for 5.5
    hours on a host Tailscale had already marked offline, and the board
    doctor's own `test-stale` action made it WORSE by restaging the same
    leg back onto the same dead host. This detector exists so `coord
    doctor`/`coord status` can show the real cause — `host-unreachable`,
    :data:`HOST_UNREACHABLE_ACTION` — rather than that misleading restage.

    Deliberately read-only: the actual reap (to `lost`) and re-dispatch
    happen in :mod:`coord.reconcile`/:mod:`coord.smoke` on the daemon's own
    passive tick, independent of whether this sweep ever runs
    (#2096 — "one question, one answer": a second sweep action reaping the
    identical row would be a second, competing answer to "is this
    assignment still running", not a complementary one). This function
    only tells the two apart for a human/dashboard: it reports the cause,
    never clears it.

    *unreachable_minutes_fn* is the injectable seam for
    `coord.reconcile.machine_unreachable_minutes` — defaults to the real
    function; tests substitute a fake that never touches
    `~/.coord/machine_unreachable.json`.

    Deduped by issue, same convention as :func:`smoke_no_verdict_rows`: two
    live legs on the same dead machine for the same issue (a work row and
    its Test-stage child, say) produce exactly one `StuckRow`.

    Called from :func:`collect_rows` ahead of the ordinary `test-stale`/
    `review-stale` classification, so a key this function covers is never
    ALSO reported (and restaged) under either of those causes — see
    :data:`CAUSE_HOST_UNREACHABLE`'s own docstring.
    """
    from coord.reconcile import HOST_UNREACHABLE_LOST_MINUTES

    if unreachable_minutes_fn is None:
        from coord.reconcile import machine_unreachable_minutes as unreachable_minutes_fn  # noqa: PLC0415

    seen: dict[str, StuckRow] = {}
    for assignment in board.active:
        if assignment.status != "running":
            continue
        minutes = unreachable_minutes_fn(assignment.machine_name)
        if minutes is None or minutes < HOST_UNREACHABLE_LOST_MINUTES:
            continue
        key = f"{assignment.repo_name}#{assignment.issue_number}"
        if key in seen:
            continue
        seen[key] = StuckRow(
            queue="host-unreachable",
            key=key,
            state="blocked",
            cause=CAUSE_HOST_UNREACHABLE,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(
                f"machine={assignment.machine_name}",
                f"unreachable_minutes={minutes:.1f}",
                f"leg_type={assignment.type}",
                f"action={HOST_UNREACHABLE_ACTION}",
            ),
            fresh=True,
        )
    return list(seen.values())


@dataclass(frozen=True)
class ConfigDriftCandidate:
    """One #4035/#4048 config-drift classification — everything both the
    Detect-step row (:func:`config_drift_rows`) and the Apply-step sweep
    (:func:`run_config_drift_fix_sweep`) need, built exactly once per
    (repo, issue) so the two never re-derive (and risk disagreeing on) the
    same (kind, name)/token/command/plan from two independent parses
    (#2096, "one question, one answer")."""

    repo_name: str
    issue_number: int
    kind: str
    name: str
    token: str
    command: str
    source: str
    plan: Any  # coord.board_doctor_policy.ConfigDriftFix
    #: #4048: how many WORK-LIKE legs for this issue failed/blocked on this
    #: EXACT (kind, name) signature — "the work legs whose only failure
    #: was the drift signature" the issue's own Refund step gives back via
    #: :func:`coord.board_doctor_permissions.sweep_raise_fixit_budget`'s
    #: *increment*. Counts every matching leg, including the issue's
    #: unconditional initial one — #3998's own documented direction for
    #: this kind of imprecision ("harmless... it can only hand out a few
    #: EXTRA rounds... never fewer") applies here too: refunding one round
    #: more than `coord.drive_queue.remaining_fix_rounds`'s own
    #: ``fix_rounds_spent`` formula would count is the safe side to err on.
    rounds_consumed: int


def config_drift_candidates(
    board: Board,
    config: Any,
    *,
    diff_lookup: Callable[[str, str], list[str]] | None = None,
) -> list[ConfigDriftCandidate]:
    """One :class:`ConfigDriftCandidate` per issue whose Test-stage verdict
    names a cargo target this branch's OWN diff deletes entirely (#4035's
    Detect step) — quadraui#2695's shape: the fleet config still runs a
    command naming a target the branch legitimately removed, so the
    identical failure repeats every round no matter what a worker does to
    the branch's own code.

    *diff_lookup* defaults to :func:`coord.smoke._fetch_deleted_files` —
    injectable so a test never needs a live ``gh`` call. Mirrors
    :func:`smoke_no_verdict_rows`'s own shape: walks ``board.active +
    board.completed`` directly (never a second ``build_board`` call),
    reads ``assignment.test_reason``/``.branch`` straight off the row the
    normal Test-stage write already populated, and dedupes to ONE
    candidate per issue.

    Classification is :func:`coord.queue_diagnose.classify_config_drift` —
    the SAME function :mod:`coord.smoke`'s own pre-smoke gate
    (``_gate_config_drift_target_deleted``) ultimately answers to via the
    shared ``coord.smoke.cargo_target_touches_path`` primitive (#2096,
    "one question, one answer") — never a second, independently-tuned
    copy of "does this look like config drift" living in this module.
    A deleted-paths lookup that comes back empty (no PR found, a transient
    `gh` failure) never manufactures a hit — it just finds nothing, the
    same fail-open posture every other probe in this module takes.

    The row's cause must stay FALSIFIABLE by the thing it accuses
    (#4035 review): ``assignment.test_reason`` is a stored snapshot from
    whatever round wrote it, so confirming only against that snapshot and
    the diff would keep minting the same row every sweep even after an
    operator (or the autofix path) removes the token from
    ``coordinator.yml`` — the exact "a snapshot too stale to contradict
    anything" shape epic #2096 names. So a candidate is minted ONLY when
    the repo's TODAY-resolved command (:func:`coord.smoke.
    resolve_smoke_command`) still carries the matching token; once it
    does, ``plan`` (:func:`coord.board_doctor_policy.
    plan_config_drift_fix`) carries both the alert message a human (or,
    opted in, the doctor itself) would apply AND the opt-in/patch
    decision :func:`run_config_drift_fix_sweep` acts on.
    """
    from coord.board_doctor_policy import plan_config_drift_fix  # noqa: PLC0415
    from coord.models import WORK_LIKE_TYPES  # noqa: PLC0415
    from coord.queue_diagnose import (  # noqa: PLC0415
        classify_config_drift,
        extract_dangling_cargo_target,
    )
    from coord.smoke import (  # noqa: PLC0415
        SmokeTestsConfig,
        TEST_STATE_BLOCKED,
        _fetch_deleted_files,
        cargo_target_flags_in_command,
        resolve_smoke_command,
    )

    lookup = diff_lookup if diff_lookup is not None else _fetch_deleted_files

    seen: dict[str, ConfigDriftCandidate] = {}
    for assignment in (*board.active, *board.completed):
        if assignment.type not in WORK_LIKE_TYPES:
            continue
        if assignment.test_state not in ("failed", TEST_STATE_BLOCKED):
            continue
        if not assignment.test_reason or not assignment.branch:
            continue
        key = f"{assignment.repo_name}#{assignment.issue_number}"
        if key in seen:
            continue
        # Cheap, local filter FIRST (#4035 review): most failures don't
        # even name a dangling cargo target, so rule those out before
        # spending a `gh` round-trip on `lookup` below.
        if extract_dangling_cargo_target(assignment.test_reason) is None:
            continue
        repo = config.repo(assignment.repo_name)
        if repo is None:
            continue
        deleted = lookup(repo.github, assignment.branch)
        if not deleted:
            continue
        found = classify_config_drift(assignment.test_reason, deleted)
        if found is None:
            continue
        kind, name = found

        smoke_cfg = getattr(config, "smoke_tests", SmokeTestsConfig())
        command_obj = resolve_smoke_command(repo, smoke_cfg, deleted)
        if not command_obj.command:
            continue
        token = next(
            (
                tok for k, n, tok in cargo_target_flags_in_command(
                    command_obj.command,
                )
                if k == kind and n == name
            ),
            None,
        )
        if token is None:
            # The command resolved TODAY no longer carries the token the
            # stored `test_reason` complained about — the config may
            # already have moved on since that snapshot was written, so
            # this cause can no longer be confirmed against it.
            continue

        plan = plan_config_drift_fix(
            assignment.repo_name, command=command_obj.command,
            source=command_obj.source, token=token, config=config,
        )
        rounds_consumed = sum(
            1
            for other in (*board.active, *board.completed)
            if other.repo_name == assignment.repo_name
            and other.issue_number == assignment.issue_number
            and other.type in WORK_LIKE_TYPES
            and other.test_state in ("failed", TEST_STATE_BLOCKED)
            and extract_dangling_cargo_target(other.test_reason or "")
            == (kind, name)
        )
        seen[key] = ConfigDriftCandidate(
            repo_name=assignment.repo_name,
            issue_number=assignment.issue_number,
            kind=kind,
            name=name,
            token=token,
            command=command_obj.command,
            source=command_obj.source,
            plan=plan,
            rounds_consumed=rounds_consumed,
        )
    return list(seen.values())


def config_drift_rows(
    board: Board,
    config: Any,
    *,
    diff_lookup: Callable[[str, str], list[str]] | None = None,
) -> list[StuckRow]:
    """One :class:`StuckRow` per :class:`ConfigDriftCandidate`
    (:func:`config_drift_candidates`) — the Detect-step sweep source
    feeding :data:`queue_diagnose.CAUSE_CONFIG_DRIFT` into the board
    doctor. ``evidence`` is always the candidate's own ``plan.
    alert_message`` — the exact one-line coordinator.yml patch — whether
    or not this repo has opted into the #4048 Apply step
    (:func:`run_config_drift_fix_sweep`): an opted-out repo's row rides
    the ordinary alert tier straight to a human with that same message;
    an opted-in repo's row is pulled out of the alert tier entirely once
    (and only once) :func:`run_sweep` confirms the Apply step actually
    landed this round.
    """
    return [
        StuckRow(
            queue="config-drift",
            key=f"{candidate.repo_name}#{candidate.issue_number}",
            state="blocked",
            cause=queue_diagnose.CAUSE_CONFIG_DRIFT,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(candidate.plan.alert_message,),
            fresh=True,
        )
        for candidate in config_drift_candidates(
            board, config, diff_lookup=diff_lookup,
        )
    ]


@dataclass(frozen=True)
class ConfigDriftApplyResult:
    """:func:`apply_config_drift_fix_to_coord_settings`'s return shape."""

    applied: bool
    detail: str


def _config_drift_git(repo_dir: Any, *args: str) -> tuple[bool, str]:
    """One read/write ``git`` invocation against *repo_dir*, never raising.

    Local to this module rather than imported from
    :mod:`coord.health.checks.config_drift` (that module's own ``_git`` is
    private, and deliberately read-only — see its docstring, "Report
    only — never ``git push``" — the opposite contract this function
    exists for), so this module's entire mutating git surface stays
    visible in one place.
    """
    import subprocess  # noqa: PLC0415

    try:
        result = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if result.returncode != 0:
        return False, (result.stderr or result.stdout or "").strip()
    return True, result.stdout


def apply_config_drift_fix_to_coord_settings(
    *,
    config_path: Any,
    command: str,
    token: str,
    patched_command: str,
    repo_name: str,
    issue_number: int,
) -> ConfigDriftApplyResult:
    """#4048: remove *token* from *command* in the live, symlinked
    ``coordinator.yml`` *config_path* resolves to, and commit that one-line
    removal in its ``coord-settings`` checkout.

    *config_path* is resolved the same way :func:`coord.health.checks.
    config_drift.probe_config_drift` resolves it — ``Path.resolve()``,
    never a bare ``Path.exists()`` on the symlink itself, since the
    canonical config path has flipped between a plain file and a symlink
    before (that check's own docstring) and this must survive either
    shape.

    Edits ONLY the matched *token*, and only when both it and the exact
    *command* text that names it appear in the file EXACTLY once —
    mirroring :func:`coord.smoke.remove_dangling_target_token`'s own
    refusal discipline one level up, at the file-text level rather than
    the in-memory command string: a *token* already cleared by an earlier
    round (or a human), or one ambiguous because some OTHER repo's command
    in the same file happens to name it too, is left for a human rather
    than guessed at. Writes nothing at all when either check refuses.

    Two more guards run BEFORE any of that, both refusing rather than
    writing — a write that lands on either is exactly the live-incident
    shape #2096/#2861 already name for this checkout:

    * **Dirty.** ``git status --porcelain -- <real_path>`` must be empty
      first. An operator mid-edit of the live
      ``~/.coord/coordinator.yml`` symlink already has an uncommitted
      change sitting in this exact file; overwriting it with
      ``read_text()``/``write_text()`` would silently fold that
      in-progress (possibly broken) edit into this function's own
      one-token commit. Refuses rather than guessing which lines are
      "theirs".
    * **Stale.** The checkout must not be behind its ``@{upstream}``,
      checked the same way :func:`coord.commands.repo._guard_settings_fresh`
      guards a config WRITE (best-effort ``git fetch`` first, then
      ``git rev-list --left-right --count``) — never trusting the
      existing remote-tracking ref alone, since the whole point is "the
      remote moved and nobody here noticed". Unlike that CLI guard this
      never raises: no upstream configured, or the fetch itself failing,
      is reported as unknown and left to proceed (an offline daemon host
      must not wedge), but a confirmed nonzero `behind` count refuses —
      committing onto a stale base would land a push failure that
      silently refunds a fix round while the fleet's canonical config
      has already diverged.

    The commit itself is pathspec-limited to *real_path* (``git commit
    -- <real_path>``, not a bare ``git commit``), so even if something
    else were staged in the checkout, only this one file's change is
    swept into the commit this function makes.

    Editing and committing directly in the checkout `~/.coord/
    coordinator.yml` resolves into already IS "fast-forwarding the daemon
    host's checkout" (#4048's own wording for this step): there is no
    second, separate checkout to advance — the resolved path already
    belongs to the one checkout this very daemon's ``coord serve`` reads
    on every reload, so the commit this function makes takes effect
    immediately with no further step. ``git push`` is best-effort only:
    :func:`coord.health.checks.config_drift.probe_config_drift` (#3120)
    already monitors "committed but unpushed" as its own standing health
    signal, so a push failure here (no network, no configured upstream)
    never undoes the commit that already cleared the live config this
    host reads, and is reported in ``detail`` rather than flipping
    ``applied`` to ``False``.

    Never raises: every refusal — an unresolvable path, an ambiguous or
    already-cleared token/command, a failed ``git add``/``commit`` — comes
    back as ``applied=False`` with an explanatory ``detail``, the same
    "report, never crash the caller" posture every other sweep write in
    this module takes.
    """
    from pathlib import Path  # noqa: PLC0415

    try:
        real_path = Path(config_path).expanduser().resolve()
    except OSError as exc:
        return ConfigDriftApplyResult(
            applied=False,
            detail=f"could not resolve {config_path!r}: {type(exc).__name__}: {exc}",
        )
    if not real_path.exists():
        return ConfigDriftApplyResult(
            applied=False,
            detail=f"{config_path} does not resolve to an existing file — nothing to patch",
        )

    repo_dir = real_path.parent

    # ── Guard: refuse onto an already-dirty tracked file (#4048 review) ──
    # A human mid-edit of the live symlink has an uncommitted change
    # sitting in exactly this file; `read_text()`/`write_text()` below
    # would silently fold that in-progress edit into this function's own
    # commit. Check BEFORE reading/writing anything.
    dirty_ok, dirty_out = _config_drift_git(
        repo_dir, "status", "--porcelain", "--", str(real_path),
    )
    if not dirty_ok:
        return ConfigDriftApplyResult(
            applied=False,
            detail=(
                f"{repo_name}#{issue_number}: could not check whether "
                f"{real_path} is already dirty: {dirty_out}"
            ),
        )
    if dirty_out.strip():
        return ConfigDriftApplyResult(
            applied=False,
            detail=(
                f"{repo_name}#{issue_number}: refusing — {real_path} "
                f"already has an uncommitted change ({dirty_out.strip()!r}); "
                "a human may be mid-edit and this would overwrite it rather "
                "than commit a clean one-token removal"
            ),
        )

    # ── Guard: refuse onto a checkout behind its upstream (#4048 review) ─
    # Mirrors `coord.commands.repo._guard_settings_fresh`: fetch first
    # (the failure mode is "the remote moved and nobody here noticed"),
    # then compare HEAD to `@{upstream}`. Unknown (no upstream, no
    # network) is never a refusal — only a CONFIRMED nonzero `behind`
    # count is, since committing onto that base makes the later `git
    # push` fail non-fast-forward while this function still reports
    # `applied=True`.
    _config_drift_git(repo_dir, "fetch", "--quiet")
    upstream_ok, upstream_out = _config_drift_git(
        repo_dir, "rev-parse", "--abbrev-ref", "@{upstream}",
    )
    if upstream_ok and upstream_out.strip():
        upstream = upstream_out.strip()
        counts_ok, counts_out = _config_drift_git(
            repo_dir, "rev-list", "--left-right", "--count", f"{upstream}...HEAD",
        )
        if counts_ok:
            parts = counts_out.split()
            if len(parts) == 2:
                try:
                    behind = int(parts[0])
                except ValueError:
                    behind = 0
                if behind:
                    return ConfigDriftApplyResult(
                        applied=False,
                        detail=(
                            f"{repo_name}#{issue_number}: refusing — "
                            f"{repo_dir} is {behind} commit(s) behind "
                            f"{upstream}; committing onto a stale checkout "
                            "would diverge from the fleet's canonical "
                            f"config. Run `git -C {repo_dir} pull --ff-only` "
                            "first."
                        ),
                    )

    text = real_path.read_text()
    token_count = text.count(token)
    if token_count != 1:
        return ConfigDriftApplyResult(
            applied=False,
            detail=(
                f"{repo_name}#{issue_number}: `{token}` appears "
                f"{token_count} time(s) in {real_path} — refusing an "
                "ambiguous or already-cleared edit"
            ),
        )
    command_count = text.count(command)
    if command_count != 1:
        return ConfigDriftApplyResult(
            applied=False,
            detail=(
                f"{repo_name}#{issue_number}: the command naming `{token}` "
                f"does not appear exactly once in {real_path} "
                f"({command_count} match(es)) — refusing to guess which "
                "occurrence to edit"
            ),
        )

    new_text = text.replace(command, patched_command, 1)
    real_path.write_text(new_text)

    ok, detail = _config_drift_git(repo_dir, "add", "--", str(real_path))
    if not ok:
        return ConfigDriftApplyResult(
            applied=False,
            detail=(
                f"{repo_name}#{issue_number}: edited {real_path} but "
                f"`git add` failed: {detail} — the working tree is left "
                "modified for a human to commit or revert by hand"
            ),
        )
    commit_message = (
        f"board-doctor: clear config drift for {repo_name}#{issue_number} "
        f"(remove dangling `{token}`)"
    )
    ok, detail = _config_drift_git(
        repo_dir, "commit", "-m", commit_message, "--", str(real_path),
    )
    if not ok:
        return ConfigDriftApplyResult(
            applied=False,
            detail=(
                f"{repo_name}#{issue_number}: edited {real_path} but "
                f"`git commit` failed: {detail} — the working tree is "
                "left modified for a human to commit or revert by hand"
            ),
        )

    push_ok, push_detail = _config_drift_git(repo_dir, "push")
    result_detail = (
        f"{repo_name}#{issue_number}: committed the removal of `{token}` "
        f"in {real_path} ({commit_message!r})"
    )
    if not push_ok:
        result_detail += (
            f"; push failed, left for a human or the #3120 config_drift "
            f"health check to flag: {push_detail}"
        )
    return ConfigDriftApplyResult(applied=True, detail=result_detail)


def run_config_drift_fix_sweep(
    candidates: Sequence[ConfigDriftCandidate],
    *,
    config: Any,
    config_path: Any = None,
    apply_fn: Callable[..., ConfigDriftApplyResult] | None = None,
) -> list[dict]:
    """#4048: for every *candidates* entry whose repo has opted into
    ``board_doctor.config_drift_autofix`` AND whose command resolved a
    *patched_command* (``candidate.plan.enabled and candidate.plan.
    patched_command is not None`` — :func:`coord.board_doctor_policy.
    plan_config_drift_fix`'s own decision, never re-derived here):

    1. **Apply** (:func:`apply_config_drift_fix_to_coord_settings`, or
       *apply_fn* in a test) — edit the ONE matched *token* out of the
       live, symlinked ``coordinator.yml`` and commit (push best-effort).
    2. **Refund + requeue**, only once the Apply step above actually
       landed: reset the row's Test-stage verdict
       (:func:`coord.state.reset_work_test_state`, confirmed against a
       fresh :func:`coord.state.test_reset_candidates` re-read — #2096,
       never trusting the write call's own row-matched count — the same
       pattern :func:`coord.drive_queue.requeue_after_conflict_fix` uses
       for the identical "the prior verdict no longer covers what's on the
       branch now" reason), then give back *candidate.rounds_consumed*
       fix rounds (:func:`coord.board_doctor_permissions.
       sweep_raise_fixit_budget`), whose own remove-then-re-add puts the
       row back at its ORIGINAL position with its ORIGINAL ``after=``/
       machine/hold edges intact — #4048's "requeue the row at its
       position with its edges".

    A refused/failed Apply (an ambiguous or already-cleared token, a
    failed ``git`` call) or an unconfirmed Test-stage reset stops here
    with NO refund/requeue — :func:`run_sweep` only withdraws a row from
    the ordinary alert path once THIS function reports it fully
    ``requeued``, so a failed attempt leaves the row's convergence
    counter and any live escalation untouched rather than silently
    dismissing them (#4036 review: "pulling these rows out... makes their
    escalation vanish").

    Every candidate *candidates* names whose opt-in/patch precondition
    does not hold (``plan.enabled`` is ``False``, or no *patched_command*
    was computed) is skipped entirely — no dict reported for it, no call
    made — so this function only ever reports on the subset it actually
    attempted.

    Returns one dict per candidate attempted — ``{"repo", "issue",
    "applied", "requeued", "refunded", "detail"}`` — reported onto
    :attr:`SweepReport.config_drift_fix` rather than :attr:`SweepReport.
    decisions`, the same "not a tier/auto_dispatchers/convergence
    decision" shape *followthrough*/*refile*/*conflict_fix_ceiling_pending*
    already use.
    """
    from coord.board_doctor_permissions import (  # noqa: PLC0415
        sweep_raise_fixit_budget,
    )
    from coord.config import resolve_config_path  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        reset_work_test_state,
        test_reset_candidates,
    )

    apply_impl = apply_fn or apply_config_drift_fix_to_coord_settings
    resolved_config_path = (
        config_path if config_path is not None else resolve_config_path()
    )

    results: list[dict] = []
    for candidate in candidates:
        if not (candidate.plan.enabled and candidate.plan.patched_command is not None):
            continue
        repo_name = candidate.repo_name
        issue_number = candidate.issue_number

        outcome = apply_impl(
            config_path=resolved_config_path,
            command=candidate.command,
            token=candidate.token,
            patched_command=candidate.plan.patched_command,
            repo_name=repo_name,
            issue_number=issue_number,
        )
        requeued = False
        refunded = False
        detail = outcome.detail
        if outcome.applied:
            reset_work_test_state(repo_name, issue_number)
            still_set = [
                f"{aid} ({typ})"
                for aid, typ, test_state in test_reset_candidates(
                    repo_name, issue_number,
                )
                if test_state is not None
            ]
            if still_set:
                detail = (
                    f"{outcome.detail}; the pre-fix Test-stage verdict "
                    "could not be confirmed cleared on re-read for "
                    f"{', '.join(still_set)} — leaving the fix-round "
                    "budget and the queue row untouched for a later sweep"
                )
            else:
                budget_outcome = sweep_raise_fixit_budget(
                    repo_name, issue_number, config,
                    increment=max(candidate.rounds_consumed, 1),
                )
                requeued = bool(budget_outcome.get("raised"))
                refunded = requeued
                detail = (
                    f"{outcome.detail}; Test-stage verdict cleared; "
                    f"{budget_outcome.get('detail', '')}"
                )
        results.append({
            "repo": repo_name,
            "issue": issue_number,
            "applied": bool(outcome.applied),
            "requeued": requeued,
            "refunded": refunded,
            "detail": detail,
        })
    return results


def drive_queue_rows(diagnoses: Sequence[queue_diagnose.Diagnosis]) -> list[StuckRow]:
    """Adapt :func:`coord.queue_diagnose.run_pass` output to :class:`StuckRow`.

    ``fresh=True``: every *diagnoses* entry came from `run_pass` probing the
    entry live THIS sweep (#3777) — never a stored verdict from a prior one.
    """
    return [
        StuckRow(
            queue="drive-queue",
            key=d.key,
            state=d.state,
            cause=d.cause,
            confidence=d.confidence,
            evidence=d.evidence,
            fresh=True,
        )
        for d in diagnoses
    ]


def _episode_stuck_row(
    episode: dict, *, entries_by_key: Mapping[str, Any] | None = None,
) -> StuckRow | None:
    """Reconstruct a :class:`StuckRow` from an already-diagnosed episode (#3758).

    :func:`coord.queue_diagnose.run_pass` only re-probes episodes
    :func:`coord.queue_diagnose.needs_diagnosis` says still need it —
    deliberately NOT every open episode, since re-probing a cause Phase 1
    already concluded would waste a `gh` round-trip to re-learn the same
    answer. That filtering is correct for Phase 1's own job (don't
    re-diagnose), but it must not make an already-concluded episode
    invisible to THIS sweep, whose job is exactly the opposite: act on
    concluded causes. So for episodes :func:`collect_rows` does not hand to
    `run_pass`, this rebuilds the same :class:`StuckRow` shape directly
    from the episode's own stored diagnosis fields — no re-probe needed.

    Returns ``None`` for an episode with no concluded, actionable cause
    yet (empty or still :data:`coord.queue_diagnose.CAUSE_UNKNOWN`) — same
    as today's effective behavior for those, just reached without a retry.

    Also returns ``None`` when *entries_by_key* names a LIVE drive-queue
    row for this episode's key whose :attr:`QueueEntry.state` already
    reads :data:`coord.drive_queue.STATE_DONE`,
    :data:`coord.drive_queue.STATE_MERGED_PARTIAL`,
    :data:`coord.drive_queue.STATE_WAITING` or
    :data:`coord.drive_queue.STATE_RUNNING`. `block_log`'s stored
    diagnosis is a point-in-time snapshot from whenever the episode
    settled, which can predate the row finishing — or merging, partially
    — by any amount: rebuilding a stuck row from it after the live row
    has moved on means acting on state that is no longer true. For
    `merged-partial` specifically this also matters one level up — a
    stale cause rebuilt here (e.g. `premise-refusal`, latched before the
    row's PR merged) would permanently shadow `merged_partial_rows`'s own
    row for the same key in :func:`_collect_rows_with_board`'s
    ``covered_keys`` fold, so `run_followthrough_sweep` would never see it
    either. The live row always wins; the stored episode never overrides
    it.

    #4507: `STATE_WAITING`/`STATE_RUNNING` close the same gap for a
    terminal `premise-refusal`/`needs-decomposition` park specifically —
    an operator (or :func:`run_rescope_clear_sweep`) clearing the refusal
    and running `coord drive-queue remove`+`add` puts the row back at
    exactly one of those two states, never `STATE_DONE`/`STATE_MERGED_
    PARTIAL`, so without this the row's stale, settled episode would keep
    rebuilding `CAUSE_PREMISE_REFUSAL` forever even though the queue
    itself is dispatching fresh work again. ``None`` (the default) skips
    this check entirely — a caller with no live rows on hand never
    crashes, it just never gets this protection.

    Leaves :attr:`StuckRow.fresh` at its default ``False`` for every
    other case: the cause/confidence here are whatever `block_log`
    persisted from the diagnosis event that concluded the episode, which
    can be arbitrarily old — this never re-confirms them, so nothing
    downstream may treat this row as this-sweep live evidence.
    """
    cause = episode.get("diagnosed_cause") or ""
    if not cause or cause == queue_diagnose.CAUSE_UNKNOWN:
        return None
    key = episode.get("key")
    if not key:
        return None
    if entries_by_key is not None:
        from coord.drive_queue import (  # noqa: PLC0415
            STATE_DONE,
            STATE_MERGED_PARTIAL,
            STATE_RUNNING,
            STATE_WAITING,
        )

        live_entry = entries_by_key.get(str(key))
        if live_entry is not None and live_entry.state in (
            STATE_DONE, STATE_MERGED_PARTIAL, STATE_WAITING, STATE_RUNNING,
        ):
            return None
    return StuckRow(
        queue="drive-queue",
        key=str(key),
        state=str(episode.get("state") or ""),
        cause=cause,
        confidence=str(episode.get("diagnosis_confidence") or queue_diagnose.CONFIDENCE_LOW),
        evidence=tuple(episode.get("diagnosis_evidence") or ()),
    )


def _refresh_ceiling_blocked_settled_rows(
    settled_episodes: Sequence[dict],
    *,
    entries_by_key: Mapping[str, Any],
    probe: queue_diagnose.LiveProbe,
    trigger: str,
) -> tuple[list[StuckRow], list[dict]]:
    """Give a #2972-ceiling-blocked settled episode one more live look (#3777).

    :func:`_episode_stuck_row` is right that a settled episode's stored
    cause must stay visible to this sweep — but for the subset of settled
    episodes whose drive-queue row has already exhausted the fix-round
    ceiling, that stored cause can also go stale forever: once
    :func:`coord.queue_diagnose.needs_diagnosis` decides an episode is
    concluded, nothing ever re-probes it, even after the underlying PR
    later merges. Widening what :func:`coord.queue_diagnose.run_pass` is
    handed cannot fix that — it re-applies `needs_diagnosis` internally to
    every candidate regardless of which list the caller passes, so a
    settled episode never reaches its probe through that path no matter
    what. This calls the same two primitives `run_pass` calls internally
    (`probe.probe` then :func:`coord.queue_diagnose.diagnose`) directly,
    bypassing `needs_diagnosis` for just this narrow, already-permanently-
    blocked subset. That bypass does spend one of this sweep's live `gh`
    probes outside `needs_diagnosis`'s own call-rate budget for this
    episode — but it cannot corrupt `block_log` itself: neither `run_pass`
    nor this module ever writes a diagnosis back to it (both only read it
    and build ephemeral rows for this sweep).

    Returns the freshly diagnosed rows (:attr:`StuckRow.fresh` set, since
    each reflects a probe this sweep just took), plus whichever episodes
    this left untouched (not ceiling-blocked, unparseable key, no matching
    drive-queue entry, a failed probe, or a refresh that still can't name
    an actionable cause) for :func:`_episode_stuck_row` to keep handling
    exactly as before.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        fix_round_ceiling_blocked_for_issue,
        parse_key as _parse_row_key,
    )

    refreshed: list[StuckRow] = []
    remaining: list[dict] = []
    for episode in settled_episodes:
        key = str(episode.get("key") or "")
        if not key:
            remaining.append(episode)
            continue
        parsed = _parse_row_key(key)
        entry = entries_by_key.get(key)
        if (
            entry is None
            or parsed is None
            or not fix_round_ceiling_blocked_for_issue(*parsed)
        ):
            remaining.append(episode)
            continue
        try:
            live = probe.probe(entry)
        except Exception:  # noqa: BLE001 — a refresh must never crash the sweep
            _log.debug("board-doctor: ceiling-refresh probe failed for %s", key, exc_info=True)
            remaining.append(episode)
            continue
        diagnosis = queue_diagnose.diagnose(entry, live, trigger=trigger)
        if diagnosis.cause == queue_diagnose.CAUSE_UNKNOWN:
            # A partial/inconclusive probe must not downgrade a previously
            # settled, actionable stored cause (e.g. CAUSE_PR_MERGED) to
            # unknown — keep the episode as `_episode_stuck_row` would have
            # reconstructed it from `block_log`.
            remaining.append(episode)
            continue
        refreshed.append(
            StuckRow(
                queue="drive-queue",
                key=diagnosis.key,
                state=diagnosis.state,
                cause=diagnosis.cause,
                confidence=diagnosis.confidence,
                evidence=diagnosis.evidence,
                fresh=True,
            )
        )
    return refreshed, remaining


def _reclassify_ceiling_blocked(rows: list[StuckRow]) -> list[StuckRow]:
    """Relabel #2972-ceiling-blocked-but-live-clear rows (#3760 Action 1).

    Runs strictly AFTER :func:`queue_diagnose.diagnose` has already picked
    a cause from live evidence alone — this never feeds the entry's stated
    reason into that classifier (#2235's invariant); it only reads the
    drive-queue row's OWN stored state/reason afterward, through the one
    existing predicate every other caller already uses
    (:func:`coord.drive_queue.fix_round_ceiling_blocked_for_issue`), to ask
    whether a cause this sweep would otherwise leave at the alert tier is
    actually a ceiling a fresh budget would clear.

    Also requires :data:`coord.queue_diagnose.CONFIDENCE_LOW` be absent —
    a low-confidence verdict means the live probe that produced it was
    itself incomplete (``live.probe_errors`` downgraded it), so "the live
    reads are clear" has not actually been established for that row; this
    reclassification, and the auto-dispatch it feeds, must not fire on an
    unconfirmed reading.

    Also requires :attr:`StuckRow.fresh` (#3806, follow-up to #3760): a row
    :func:`_episode_stuck_row` rebuilt from `block_log`'s *stored*
    ``diagnosed_cause``/``diagnosis_confidence`` can be arbitrarily old —
    ``queue_diagnose.needs_diagnosis`` never re-probes a settled episode, so
    a ``nothing-blocking`` verdict earned once would otherwise replay into
    this reclassifier, and the auto-dispatch it feeds, indefinitely, even
    after the PR has since gone red or conflicted. Only a row THIS sweep
    just computed from a live probe (:func:`drive_queue_rows`,
    :func:`_refresh_ceiling_blocked_settled_rows`) is new-enough evidence to
    grant a fresh #2972 fix-round budget — the same age bound
    `_fixit_rebudget_environmental` (`coord/board_doctor_policy.py`)
    already applies to its own environmental-vs-flailing decision (#3847),
    so the two stay consistent (#2096: one question — "is this evidence
    fresh enough to act on?" — one answer, `StuckRow.fresh`).
    """
    from coord.drive_queue import (  # noqa: PLC0415
        fix_round_ceiling_blocked_for_issue,
        parse_key as _parse_row_key,
    )

    reclassified: list[StuckRow] = []
    for row in rows:
        if (
            row.queue == "drive-queue"
            and row.fresh
            and row.cause in _LIVE_CLEAR_CAUSES
            and row.confidence != queue_diagnose.CONFIDENCE_LOW
        ):
            parsed = _parse_row_key(row.key)
            if parsed is not None and fix_round_ceiling_blocked_for_issue(*parsed):
                row = replace(
                    row,
                    cause=CAUSE_CEILING_BLOCKED_MERGEABLE,
                    evidence=row.evidence
                    + (
                        "drive_queue: blocked on the #2972 fix-round ceiling "
                        "while live reads clear",
                    ),
                )
        reclassified.append(row)
    return reclassified


#: #4210: the evidence-marker prefix used to carry a `coord.failure_triage.
#: TriageVerdict.bucket` through a plain :class:`StuckRow` to
#: `coord.board_doctor_policy._fixit_rebudget_environmental`, the one
#: reader of it — a `StuckRow` has no dedicated field for it, and adding
#: one would mean every OTHER builder in this module has to populate it
#: too, for a value only this one cause ever carries.
TRIAGE_BUCKET_EVIDENCE_PREFIX = "triage_bucket="


def _reclassify_test_failed(
    rows: list[StuckRow],
    *,
    failing_tests_by_key: Mapping[str, tuple[str, ...]] | None = None,
    base_failing_tests_by_repo: Mapping[str, tuple[str, ...]] | None = None,
    triage_bucket_by_key: Mapping[str, str] | None = None,
) -> list[StuckRow]:
    """Classify a row from its failing Test LEG's own evidence (#4210),
    never the generic live-check/next-action wording every earlier pass in
    :func:`_collect_rows_with_board` reads instead — the #4202 incident's
    whole shape: a row whose latest Test verdict is a real, branch-specific
    failure got classified ``next-action-unperformed`` by one sweep and
    ``queue_diagnose.CAUSE_CI_PENDING`` by the next, neither of which is
    what actually happened.

    Only a ``drive-queue`` row is eligible — a merge-queue row can carry
    the identical ``f"{repo}#{issue}"`` key, and this cause means
    specifically "this row's drive-queue entry has a branch-specific Test
    failure", never anything about a merge-queue row sharing that key.

    *failing_tests_by_key* (row key -> the failing leg's own extracted
    failing-test identifiers, e.g. `coord.failure_evidence`'s #4092
    extractor run over that leg's stored log) names every row this
    function may touch; a row absent from it is returned completely
    unchanged — "no Test-failure evidence available for this row" must
    never invent a cause from nothing, the same posture every other
    reclassifier in this module takes toward its own missing evidence.

    For an included row, `coord.drive_queue.branch_specific_test_failures`
    subtracts *base_failing_tests_by_repo* (keyed by repo name — the SAME
    baseline-red env-probe output `coord.board_doctor_policy.
    _baseline_red_env_and_lost_work_options` already derives) from the
    row's own failing set:

    * Nothing left — every one of the row's own failures is ALSO failing
      on the base right now. The row is returned unchanged: #3761's
      baseline-red fold is right to withdraw it, since none of this is
      the branch's own doing (acceptance case 2).
    * Something left — the row has a failure genuinely its own. Its cause
      becomes :data:`CAUSE_TEST_FAILED_AT_CEILING` when `coord.
      drive_queue.fix_round_ceiling_blocked_for_issue` says this row's
      issue already exhausted the #2972 ceiling, or :data:`CAUSE_TEST_FAILED`
      otherwise; ``suppressed`` is force-cleared — a genuinely
      branch-specific failure must never be withdrawn by a LATER
      baseline-red fold in :func:`_collect_rows_with_board` (#4210:
      "subtract, not mask"); ``evidence`` gains the branch-specific
      failing-test names, appended to whatever the row already carried —
      never discarding the live `queue_diagnose` probe output a human or
      a dispatched leg still needs; ``fresh`` is set ``True`` — the
      caller only ever supplies *failing_tests_by_key* from evidence read
      THIS sweep, the same #3777 contract every other fresh-setting
      builder in this module upholds.

    *triage_bucket_by_key*, when given, stashes the caller's own #4093
    triage-verdict bucket (``"mechanical"``/``"substantive"``/...) onto
    the reclassified row's evidence as a :data:`TRIAGE_BUCKET_EVIDENCE_
    PREFIX`-prefixed marker — the only channel `coord.board_doctor_policy.
    _fixit_rebudget_environmental` has to read it back from a plain
    :class:`StuckRow`.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        branch_specific_test_failures,
        fix_round_ceiling_blocked_for_issue,
        parse_key as _parse_row_key,
    )

    failing_by_key = failing_tests_by_key or {}
    base_by_repo = base_failing_tests_by_repo or {}
    bucket_by_key = triage_bucket_by_key or {}

    reclassified: list[StuckRow] = []
    for row in rows:
        if row.queue != "drive-queue":
            reclassified.append(row)
            continue
        own_failing = failing_by_key.get(row.key)
        if not own_failing:
            reclassified.append(row)
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None:
            reclassified.append(row)
            continue
        repo_name, issue_number = parsed
        branch_specific = branch_specific_test_failures(
            own_failing, base_by_repo.get(repo_name, ()),
        )
        if not branch_specific:
            reclassified.append(row)
            continue
        at_ceiling = fix_round_ceiling_blocked_for_issue(repo_name, issue_number)
        cause = CAUSE_TEST_FAILED_AT_CEILING if at_ceiling else CAUSE_TEST_FAILED
        # Appended, not replaced — every sibling reclassifier keeps the
        # row's prior evidence (the live `queue_diagnose` probe output a
        # human or a dispatched investigate leg still needs to read) and
        # adds its own on top, rather than discarding it.
        evidence = row.evidence + tuple(f"failing_test={t}" for t in branch_specific)
        bucket = bucket_by_key.get(row.key)
        if bucket:
            evidence = (*evidence, f"{TRIAGE_BUCKET_EVIDENCE_PREFIX}{bucket}")
        reclassified.append(
            replace(
                row,
                cause=cause,
                evidence=evidence,
                suppressed=False,
                fresh=True,
            )
        )
    return reclassified


def _resolve_test_failure_evidence(
    board: Board, config: Any,
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]], dict[str, str]]:
    """Real production source for :func:`_reclassify_test_failed`'s three
    mappings — the resolver :func:`_collect_rows_with_board` calls against
    its own already-built *board* when a caller asks for it (#4210), so
    `coord.board_doctor.run_sweep`'s existing single call site is enough
    to reach this, with no second :func:`coord.state.build_board` read.

    Mirrors :func:`config_drift_candidates`'s own walk: ``board.active +
    board.completed``, filtered to :data:`coord.models.WORK_LIKE_TYPES`
    with a Test-stage verdict (``failed``/``TEST_STATE_BLOCKED``) and a
    non-empty ``test_reason`` — the stored failure text every genuine
    Test-stage write already populates. The FIRST such assignment found
    per issue key wins, same dedup discipline as that function.

    *Own failing tests* (returned keyed by ``"{repo}#{issue}"``):
    :func:`coord.test_report.pytest_failed_node_ids`/
    :func:`coord.test_report.cargo_failed_test_names` run over that
    assignment's own ``test_reason`` — whichever of the two produces a
    non-empty list (a repo's suite is either cargo-shaped or
    pytest-shaped, never both, so trying both and keeping whichever
    matched is safe).

    *Base failing tests* (keyed by repo name): the SAME extraction, over
    every assignment this walk finds with ``test_state == "skipped"`` AND
    ``test_confirmation == "baseline_red"`` (#2464/#3378's baseline-red
    confirmation — a worker's own ``SMOKE: baseline-red`` marker, or the
    independent re-run confirmation path) — this repo's own board-recorded
    evidence that a specific failure ALSO reproduces on the merge base,
    unioned across every such assignment found for that repo. Best-effort,
    same as *own failing tests* above: the auto-generated revalidation
    wording (`coord.revalidate._baseline_red_reason`) names no individual
    test, so it extracts nothing — a safe no-op, since the repo-wide
    blocked-streaks fold a few lines below still folds that row in exactly
    as before. A worker's own free-text ``SMOKE: baseline-red`` report
    naming the test is the shape this extracts.

    *Triage bucket* (keyed by row key): :func:`coord.failure_triage.
    triage_failure`, gated by :func:`coord.board_doctor_policy.
    _triage_tier_enabled` (deferred import — the `board_doctor_policy` <->
    `board_doctor` cycle every other cross-reference here already defers
    around) and restricted to a row that is BOTH already branch-specific
    (its own failing tests survive the base subtraction above) AND
    ceiling-blocked (:func:`coord.drive_queue.
    fix_round_ceiling_blocked_for_issue`) — the one shape
    :data:`CAUSE_TEST_FAILED_AT_CEILING`'s rebudget bypass ever reads, so
    this is the only case worth the classifier's cost (never zero: the
    deterministic infra/mechanical rules resolve most calls, but an
    ambiguous one falls to one cheap model call) — every other row never
    pays for it, and a ceiling-blocked row is, by #2972/#3454's own
    design, rare. A classifier exception, or a verdict :func:`coord.
    failure_triage.is_degraded_verdict` reports as unusable, degrades to
    no bucket for that row — fail closed, the same posture
    :meth:`coord.drive.MergeVerifier.triage_test_failure` already takes.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        branch_specific_test_failures,
        fix_round_ceiling_blocked_for_issue,
    )
    from coord.models import WORK_LIKE_TYPES  # noqa: PLC0415
    from coord.smoke import TEST_STATE_BLOCKED  # noqa: PLC0415
    from coord.test_report import cargo_failed_test_names, pytest_failed_node_ids  # noqa: PLC0415

    def _extract(reason: str) -> tuple[str, ...]:
        return tuple(pytest_failed_node_ids(reason) or cargo_failed_test_names(reason))

    # repo#issue -> (repo, issue, own failing tests, raw reason text)
    own: dict[str, tuple[str, int, tuple[str, ...], str]] = {}
    base_by_repo: dict[str, set[str]] = {}
    for assignment in (*board.active, *board.completed):
        if assignment.type not in WORK_LIKE_TYPES:
            continue
        # A baseline-red-confirmed write (#2464/#3378) always records
        # `test_state="skipped"` — `TEST_CONFIRMATION_BASELINE_RED` never
        # co-occurs with `"failed"`/`TEST_STATE_BLOCKED` — so it needs its
        # own branch of this filter, not the failed-only one below.
        is_baseline_red = (
            assignment.test_state == "skipped"
            and getattr(assignment, "test_confirmation", None) == "baseline_red"
        )
        if not is_baseline_red and assignment.test_state not in (
            "failed", TEST_STATE_BLOCKED,
        ):
            continue
        reason = assignment.test_reason or ""
        if not reason:
            continue
        names = _extract(reason)
        if not names:
            continue
        if is_baseline_red:
            base_by_repo.setdefault(assignment.repo_name, set()).update(names)
            continue
        key = f"{assignment.repo_name}#{assignment.issue_number}"
        own.setdefault(key, (assignment.repo_name, assignment.issue_number, names, reason))

    base_failing_tests_by_repo = {
        repo_name: tuple(sorted(names)) for repo_name, names in base_by_repo.items()
    }
    test_failure_evidence = {key: names for key, (_, _, names, _reason) in own.items()}

    test_failure_triage_bucket: dict[str, str] = {}
    triage_candidates = {
        key: (repo_name, issue_number, names, reason)
        for key, (repo_name, issue_number, names, reason) in own.items()
        if branch_specific_test_failures(
            names, base_failing_tests_by_repo.get(repo_name, ()),
        )
        and fix_round_ceiling_blocked_for_issue(repo_name, issue_number)
    }
    if triage_candidates:
        from coord.board_doctor_policy import _triage_tier_enabled  # noqa: PLC0415
        from coord.failure_evidence import extract_failure_evidence  # noqa: PLC0415
        from coord.failure_triage import is_degraded_verdict, triage_failure  # noqa: PLC0415

        for key, (repo_name, _issue_number, _names, reason) in triage_candidates.items():
            if not _triage_tier_enabled(repo_name, config):
                continue
            try:
                verdict = triage_failure(
                    evidence=extract_failure_evidence(reason), failure_reason=reason,
                )
            except Exception:  # noqa: BLE001 — classifier trouble must never block a sweep
                continue
            if not is_degraded_verdict(verdict):
                test_failure_triage_bucket[key] = verdict.bucket

    return test_failure_evidence, base_failing_tests_by_repo, test_failure_triage_bucket


#: Evidence-string marker naming the #4301 remediation for this cause, so
#: an operator reading the row sees it (mirrors
#: :data:`TRIAGE_BUCKET_EVIDENCE_PREFIX` above). The action itself is
#: performed by `coord.board_doctor_policy._requeue_smoke_timeout_green`,
#: registered as this cause's ``drive_queue_requeue`` auto-action: "remove
#: and re-add at position 0" — exactly the by-hand recovery the
#: quadraui#3227/PR#3230 incident needed — never the ordinary investigate-
#: tier fix-it leg a plain `CAUSE_TEST_FAILED_AT_CEILING` row would get.
SMOKE_TIMEOUT_GREEN_ACTION_EVIDENCE = "action=requeue-position-0"


def _reclassify_smoke_timeout_green(
    rows: list[StuckRow],
    *,
    work_test_state_by_key: Mapping[str, str | None] | None = None,
    work_test_reason_by_key: Mapping[str, str | None] | None = None,
    pr_ci_green_by_key: Mapping[str, bool] | None = None,
) -> list[StuckRow]:
    """Relabel a #2972 fix-round-ceiling row whose only red is a #4301
    low-load #3182 fan-out smoke timeout (quadraui#3193/PR#3219,
    quadraui#3227/PR#3230).

    Runs strictly AFTER :func:`queue_diagnose.diagnose` has already picked
    a cause from live evidence alone, the same "classify first, reclassify
    a narrow confirmed subset second" shape every other reclassifier in
    this module uses — never fed the entry's own stated reason into that
    first pass (#2235's invariant).

    Only a ``drive-queue`` row is eligible, and only one that is ALREADY
    blocked on the #2972 fix-round ceiling
    (:func:`coord.drive_queue.fix_round_ceiling_blocked_for_issue`) —
    a row with budget left needs no rescue, it will simply dispatch its
    next fix round as usual (which, now that `coord.smoke.
    finalize_smoke_fanout` parks this exact shape at ``skipped`` rather
    than ``failed``, it never will for THIS cause again; this
    reclassifier exists for a row that reached the ceiling before that
    fix landed, or whose stored cause this sweep has not yet refreshed).

    *work_test_state_by_key*/*work_test_reason_by_key* (keyed by
    ``"{repo}#{issue}"``) are the row's own WORK assignment's terminal
    Test-stage fields — fed to :func:`coord.smoke.smoke_timeout_green_cause`,
    the ONE existing answer to "is this row's only red the #4301 shape",
    never re-derived here (#2096). *pr_ci_green_by_key* is whether that
    SAME assignment's own PR read every check green, not stale, per
    :func:`coord.smoke._ci_green_for_sha` — the acceptance criteria's own
    "with PR CI green" condition, required in ADDITION to the board's own
    ``skipped`` verdict (never a substitute for it): a board verdict can
    lag a PR that has since gone red for an unrelated reason, and this
    cause must never recommend a position-0 requeue onto a branch that
    is not actually safe to re-test right now.

    A row absent from any of the three mappings, or not matching the
    #4301 shape, or not PR-CI-green, or not ceiling-blocked, is returned
    completely unchanged — the same "no evidence, no reclassification"
    posture every other reclassifier in this module takes.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        fix_round_ceiling_blocked_for_issue,
        parse_key as _parse_row_key,
    )
    from coord.smoke import smoke_timeout_green_cause  # noqa: PLC0415

    state_by_key = work_test_state_by_key or {}
    reason_by_key = work_test_reason_by_key or {}
    ci_green_by_key = pr_ci_green_by_key or {}

    reclassified: list[StuckRow] = []
    for row in rows:
        if (
            row.queue != "drive-queue"
            or not ci_green_by_key.get(row.key, False)
            or not smoke_timeout_green_cause(
                state_by_key.get(row.key), reason_by_key.get(row.key),
            )
        ):
            reclassified.append(row)
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None or not fix_round_ceiling_blocked_for_issue(*parsed):
            reclassified.append(row)
            continue
        reclassified.append(
            replace(
                row,
                cause=CAUSE_SMOKE_TIMEOUT_GREEN,
                # Appended, not replaced — keeps whatever live
                # `queue_diagnose` evidence a human or dispatched leg
                # still needs, same discipline every sibling
                # reclassifier in this module follows.
                evidence=row.evidence + (
                    "work: Test stage's only red leg timed out at a low "
                    "host load after already spending its one retry, "
                    "while every sibling leg passed and PR CI read green "
                    "(#4301)",
                    SMOKE_TIMEOUT_GREEN_ACTION_EVIDENCE,
                ),
                suppressed=False,
                fresh=True,
            )
        )
    return reclassified


def _resolve_smoke_timeout_green_evidence(
    board: Board, config: Any,
) -> tuple[dict[str, str | None], dict[str, str | None], dict[str, bool]]:
    """Real production source for :func:`_reclassify_smoke_timeout_green`'s
    three mappings — mirrors :func:`_resolve_test_failure_evidence`'s own
    "walk board.active+board.completed once, build the caller's lookups"
    shape, sharing the SAME board :func:`_collect_rows_with_board` already
    built rather than a second :func:`coord.state.build_board` read.

    *work_test_state*/*work_test_reason* (keyed by ``"{repo}#{issue}"``):
    the MOST RECENT :data:`coord.models.WORK_LIKE_TYPES` assignment this
    walk finds per issue key that already matches :func:`coord.smoke.
    smoke_timeout_green_cause` — that filter runs BEFORE anything else,
    mirroring the #4210 walk this docstring says it mirrors (state filter
    before any work): almost no row on the board is ever this exact
    shape, and the *pr_ci_green* read below costs up to three GitHub
    calls per match, so filtering first is what keeps a full
    :func:`run_sweep` from making one such call per work-like row ever
    dispatched (#4301 review). "First match per issue wins" over
    unordered rows picks the issue's OLDEST assignment in practice, which
    a row that went through a bounce or retry has several of — this
    instead keeps whichever matching assignment has the latest
    ``finished_at``/``dispatched_at``, so a stale `test_state` from an
    earlier round can never shadow the real, current ``skipped`` row.

    *pr_ci_green*: :func:`coord.smoke._ci_green_for_sha` — the SAME
    CI-green-and-not-stale read the #3673 Test-stage staleness check
    already trusts (#2096), pinned to that assignment's own
    ``test_head_sha`` so a PR that has since moved on from the exact SHA
    this smoke verdict covers reads correctly as NOT (yet) confirmed
    green for THIS verdict — never a bare "is the PR green right now"
    with no anchor to what was actually tested.
    """
    from coord.models import WORK_LIKE_TYPES  # noqa: PLC0415
    from coord.smoke import _ci_green_for_sha, smoke_timeout_green_cause  # noqa: PLC0415

    # Pass 1: pick the best (most recent #4301-shaped) match per key —
    # no GitHub call anywhere in this pass. Almost every assignment on a
    # real board is filtered out by `smoke_timeout_green_cause` right here,
    # which is the point: the expensive pass 2 below then runs AT MOST once
    # per distinct issue key, never once per assignment.
    best_recency: dict[str, float] = {}
    best: dict[str, Assignment] = {}
    for assignment in (*board.active, *board.completed):
        if assignment.type not in WORK_LIKE_TYPES:
            continue
        if not smoke_timeout_green_cause(assignment.test_state, assignment.test_reason):
            continue
        key = f"{assignment.repo_name}#{assignment.issue_number}"
        recency = assignment.finished_at or assignment.dispatched_at or 0.0
        if key in best_recency and recency <= best_recency[key]:
            continue  # an already-kept match is at least as recent
        best_recency[key] = recency
        best[key] = assignment

    # Pass 2: exactly one `_ci_green_for_sha` read per key, for whichever
    # assignment pass 1 settled on.
    work_test_state: dict[str, str | None] = {}
    work_test_reason: dict[str, str | None] = {}
    pr_ci_green: dict[str, bool] = {}
    for key, assignment in best.items():
        work_test_state[key] = assignment.test_state
        work_test_reason[key] = assignment.test_reason
        repo_cfg = config.repo(assignment.repo_name) if config is not None else None
        repo_github = getattr(repo_cfg, "github", None)
        head_sha = assignment.test_head_sha
        pr_ci_green[key] = bool(
            repo_github
            and assignment.branch
            and head_sha
            and _ci_green_for_sha(repo_github, assignment.branch, head_sha, config)
        )
    return work_test_state, work_test_reason, pr_ci_green


def _reclassify_checks_stale_race(rows: list[StuckRow], *, config) -> list[StuckRow]:
    """Relabel checks-stale-race-but-live-clear rows (#3859).

    Runs strictly AFTER :func:`queue_diagnose.diagnose` has already picked a
    cause from live evidence alone, exactly like :func:`_reclassify_ceiling_
    blocked` — this never feeds the entry's own stated reason into that
    classifier (#2235's invariant); it only reads the drive-queue row's
    OWN stored state/reason afterward, through
    :func:`coord.drive_queue.checks_stale_race_giveup_for_issue`, to ask
    whether a row this sweep would otherwise leave classified
    `CAUSE_NOTHING_BLOCKING` (:data:`_LIVE_CLEAR_CAUSES` — the same set
    :func:`_reclassify_ceiling_blocked` reads, a row whose live gate reads
    clear) actually lost its last life to the quadraui#1961 sibling-merge
    race rather than a real problem.

    Same freshness/confidence bar as :func:`_reclassify_ceiling_blocked`
    (:attr:`StuckRow.fresh`, confidence above
    :data:`coord.queue_diagnose.CONFIDENCE_LOW`) and the same reason: a row
    :func:`_episode_stuck_row` rebuilt from a stale stored verdict, or a
    probe `queue_diagnose` itself flagged as incomplete, is not fresh enough
    evidence to reclassify — the review-approved/Test-passed/mergeable
    reading this reclassifier promotes on must be confirmed THIS sweep, not
    inherited from whenever the episode last concluded.

    Gated per-repo by :func:`coord.board_doctor_policy._stale_race_tier_
    enabled` — the same fleet switch + per-repo switch (default `True`)
    `coord.commands.drive_queue._run_auto_revalidate_checks_stale` checks
    before reserving a merge-gate slot. A repo that has explicitly opted
    out keeps its pre-#3859 label (whatever `queue_diagnose` assigned)
    unchanged; this label is purely informational today (`policy_tier_of`
    has no entry for `CAUSE_CHECKS_STALE_RACE`, so it resolves to the same
    alert tier either way), but it must not claim a race-driven disposition
    is in play on a repo where that disposition cannot actually fire.
    """
    from coord.board_doctor_policy import _stale_race_tier_enabled  # noqa: PLC0415
    from coord.drive_queue import (  # noqa: PLC0415
        checks_stale_race_giveup_for_issue,
        parse_key as _parse_row_key,
    )

    reclassified: list[StuckRow] = []
    for row in rows:
        if (
            row.queue == "drive-queue"
            and row.fresh
            and row.cause in _LIVE_CLEAR_CAUSES
            and row.confidence != queue_diagnose.CONFIDENCE_LOW
        ):
            parsed = _parse_row_key(row.key)
            if (
                parsed is not None
                and _stale_race_tier_enabled(parsed[0], config)
                and checks_stale_race_giveup_for_issue(*parsed)
            ):
                row = replace(
                    row,
                    cause=CAUSE_CHECKS_STALE_RACE,
                    evidence=row.evidence
                    + (
                        "drive_queue: the owning drive session exhausted its "
                        "merge-attempt budget losing a race against sibling "
                        "merges while live reads clear (#3859)",
                    ),
                )
        reclassified.append(row)
    return reclassified


def _reclassify_merge_attempts_exhausted(rows: list[StuckRow], *, config) -> list[StuckRow]:
    """Relabel a plain exhausted-merge-attempts-but-live-clear row (#4483).

    Runs strictly AFTER :func:`queue_diagnose.diagnose` has already picked a
    cause from live evidence alone, the same "classify first, reclassify a
    narrow confirmed subset second" shape every reclassifier in this module
    uses — this never feeds the entry's own stated reason into that
    classifier (#2235's invariant); it only reads the drive-queue row's OWN
    stored ``last_reason`` afterward, through :func:`coord.drive_queue.
    merge_attempts_exhausted_blocked_for_issue`, to ask whether a row this
    sweep would otherwise leave classified `CAUSE_NOTHING_BLOCKING`
    (:data:`_LIVE_CLEAR_CAUSES` — the same set :func:`_reclassify_ceiling_
    blocked`/:func:`_reclassify_checks_stale_race` read) actually died on
    its OWN ``--max-merge-attempts`` budget against CI that was still
    genuinely running (quadraui#3885), rather than a real problem.

    Same freshness/confidence bar as :func:`_reclassify_ceiling_blocked`/
    :func:`_reclassify_checks_stale_race` (:attr:`StuckRow.fresh`,
    confidence above :data:`coord.queue_diagnose.CONFIDENCE_LOW`): a row
    :func:`_episode_stuck_row` rebuilt from a stale stored verdict, or a
    probe `queue_diagnose` itself flagged as incomplete, is not fresh
    enough evidence to reclassify — the review-approved/Test-passed/
    mergeable reading this reclassifier promotes on must be confirmed THIS
    sweep, not inherited from whenever the episode last concluded.

    Checked AFTER :func:`_reclassify_checks_stale_race` in the sweep's own
    call order (#2096: one question, one answer) — :func:`coord.
    drive_queue.is_merge_attempts_exhausted_giveup_reason` already excludes
    that narrower shape's own marker, but ordering the two reclassifiers to
    match keeps the exclusion visible rather than load-bearing on its own.

    Gated per-repo by :func:`coord.board_doctor_policy._stale_race_tier_
    enabled` — the SAME fleet switch + per-repo switch (default `True`)
    :func:`_reclassify_checks_stale_race` already gates its own sibling
    auto-dispatch on. A repo that has explicitly opted out of the
    stale-race auto-tier keeps its pre-#4483 label unchanged; this cause's
    remedy is the identical mechanism (a plain `coord merge --only` retry
    against an already-confirmed-clear gate), so it shares that repo-level
    off switch rather than inventing a second one nothing has reviewed.
    """
    from coord.board_doctor_policy import _stale_race_tier_enabled  # noqa: PLC0415
    from coord.drive_queue import (  # noqa: PLC0415
        merge_attempts_exhausted_blocked_for_issue,
        parse_key as _parse_row_key,
    )

    reclassified: list[StuckRow] = []
    for row in rows:
        if (
            row.queue == "drive-queue"
            and row.fresh
            and row.cause in _LIVE_CLEAR_CAUSES
            and row.confidence != queue_diagnose.CONFIDENCE_LOW
        ):
            parsed = _parse_row_key(row.key)
            if (
                parsed is not None
                and _stale_race_tier_enabled(parsed[0], config)
                and merge_attempts_exhausted_blocked_for_issue(*parsed)
            ):
                row = replace(
                    row,
                    cause=CAUSE_MERGE_ATTEMPTS_EXHAUSTED,
                    evidence=row.evidence
                    + (
                        "drive_queue: the owning drive session exhausted its "
                        "merge-attempt budget against CI that was still "
                        "genuinely running while live reads clear (#4483)",
                    ),
                )
        reclassified.append(row)
    return reclassified


def _reclassify_merge_gate_disagreement(
    rows: list[StuckRow], entries_by_key: Mapping[str, Any],
) -> list[StuckRow]:
    """Relabel a #1526-escalated row the live probe still reads clear (#4269).

    Runs strictly AFTER :func:`queue_diagnose.diagnose` has already picked a
    cause from live evidence alone, the same "classify first, reclassify a
    narrow confirmed subset second" shape every reclassifier in this module
    uses — this never feeds the entry's own stated reason into that
    classifier (#2235's invariant); it only reads the drive-queue row's OWN
    stored ``last_reason`` afterward, through
    :func:`coord.drive.is_review_gate_disagreement_reason`, to ask whether
    THIS row's `blocked` state is specifically the #1526 merge-gate
    divergence `coord.drive._escalate_merge` already diagnosed and recorded
    before the drive exited.

    Unlike :func:`_reclassify_ceiling_blocked`/:func:`_reclassify_checks_
    stale_race`, this does not require the incoming cause to already be in
    :data:`_LIVE_CLEAR_CAUSES` — `is_review_gate_disagreement_reason` is
    itself the independently-confirmed precondition (the drive proved the
    divergence — its own cached ``review_verdict == "approve"`` contradicting
    the merge gate's refusal — before ever writing this exact text), so
    nothing else needs to gate it a second time. In the #4269 incident the
    live probe this sweep ran moments later read every gate clear and
    classified :data:`queue_diagnose.CAUSE_NOTHING_BLOCKING`; this promotes
    that (or whatever else a since-changed live read produced) to the
    sharper, actionable :data:`CAUSE_MERGE_GATE_DISAGREEMENT`.

    Same freshness/confidence bar as :func:`_reclassify_ceiling_blocked`
    (:attr:`StuckRow.fresh`, confidence above
    :data:`queue_diagnose.CONFIDENCE_LOW`): a row :func:`_episode_stuck_row`
    rebuilt from a stale stored verdict is not fresh-enough evidence that
    the live gate still agrees with the drive's cached verdict right now —
    the retry this cause feeds (`coord.board_doctor_policy`'s ``"merge"``
    action) must only ever fire against a confirmed-this-sweep reading.

    Requires the row's own `entries_by_key` lookup to read `STATE_BLOCKED`
    too — `is_review_gate_disagreement_reason` matches on text alone, and a
    row whose last_reason happens to carry stale #1526 prose from a PRIOR
    `blocked` episode but has since moved to `running`/`waiting` must not be
    reclassified off of it.
    """
    from coord.drive import is_review_gate_disagreement_reason  # noqa: PLC0415
    from coord.drive_queue import STATE_BLOCKED  # noqa: PLC0415

    reclassified: list[StuckRow] = []
    for row in rows:
        if (
            row.queue == "drive-queue"
            and row.fresh
            and row.confidence != queue_diagnose.CONFIDENCE_LOW
        ):
            entry = entries_by_key.get(row.key)
            if (
                entry is not None
                and entry.state == STATE_BLOCKED
                and is_review_gate_disagreement_reason(entry.last_reason)
            ):
                row = replace(
                    row,
                    cause=CAUSE_MERGE_GATE_DISAGREEMENT,
                    evidence=row.evidence
                    + (
                        f"drive_queue: {entry.last_reason} (#4269)",
                    ),
                )
        reclassified.append(row)
    return reclassified


def _reclassify_blocked_never_nothing_blocking(rows: list[StuckRow]) -> list[StuckRow]:
    """A `blocked` drive-queue row is never left classified
    `queue_diagnose.CAUSE_NOTHING_BLOCKING` (#4269).

    :func:`queue_diagnose._rule_nothing_blocking` fires off live evidence
    alone (``gate_ready``, every check green, ``mergeable``) with no read of
    the row's own ``state`` — correct for its own narrow question ("do the
    gates this fleet tracks read clear"), but the resulting cause name
    actively contradicts a row that IS `blocked`: the row's own state is
    direct, first-party evidence that something stopped it making progress.
    #4269's incident was exactly this shape: a root blocked 4h, holding 4
    dependents, classified `nothing-blocking`/alert for four consecutive
    sweeps with nothing paging anyone.

    Runs LAST among this module's reclassifiers — after
    :func:`_reclassify_ceiling_blocked`, :func:`_reclassify_checks_stale_race`,
    :func:`_reclassify_merge_attempts_exhausted` and :func:`_reclassify_
    merge_gate_disagreement` have already promoted every independently-
    confirmed narrower subset of this same incoming cause to a sharper,
    actionable one — so this only ever catches whatever is left: a `blocked`
    row reading completely clear live for a reason none of those four
    explains. Deliberately NOT gated on :attr:`StuckRow.fresh` or confidence
    the way its four siblings are: this never treats the live reading as
    proof of anything beyond "not one of the four known-safe shapes above",
    so a stale reconstruction gets the identical treatment as a fresh one —
    there is no mechanical action this promotion unlocks (see
    :data:`CAUSE_BLOCKED_GATES_CLEAR`'s own docstring), only a renamed alert.
    """
    from coord.drive_queue import STATE_BLOCKED  # noqa: PLC0415

    reclassified: list[StuckRow] = []
    for row in rows:
        if (
            row.queue == "drive-queue"
            and row.state == STATE_BLOCKED
            and row.cause == queue_diagnose.CAUSE_NOTHING_BLOCKING
        ):
            row = replace(
                row,
                cause=CAUSE_BLOCKED_GATES_CLEAR,
                evidence=row.evidence
                + (
                    "board-doctor: row state is 'blocked' — a row that has "
                    "stopped making progress is never truthfully 'nothing "
                    "blocking' (#4269)",
                ),
            )
        reclassified.append(row)
    return reclassified


def _reclassify_stale_latch(
    rows: list[StuckRow], merge_entries: Sequence[Any], *, board: Board, config
) -> list[StuckRow]:
    """Relabel a stale `HUMAN_REQUIRED` merge-queue latch whose approval is
    already confirmed bound to the branch's current content (#3887).

    Runs strictly AFTER :func:`merge_queue_rows` has already picked
    ``CAUSE_GATE_BLOCKED`` from the entry's own live ``state``/``error``
    alone, the same "classify first, reclassify a narrow confirmed subset
    second" shape :func:`_reclassify_ceiling_blocked` uses. The extra,
    independent confirmation here is `coord.merge_queue.has_approved_review`
    — quadraui#2034's shape: a latch is only WORTH an auto-``clear_latch``
    attempt once the approval on file is already known to cover the live
    branch content; a latch whose approval is stale for an unrelated
    reason gets no promotion and stays at the alert tier, same as it
    always has.

    Deliberately excludes ``CAUSE_MERGE_CONFLICT`` (#3887): that
    cause means ``QueuedMerge.state == "conflict"`` — GitHub's own
    ``mergeable is False`` reading, live evidence already in hand — and
    `has_approved_review` alone (approval bound to content) says nothing
    about whether that specific conflict has since cleared. Promoting it
    anyway would relabel a genuinely still-conflicting row to this
    mechanical cause, which routes to `clear_latch`'s own live-mergeability
    re-test (a confirmed no-op for a real conflict) instead of the #3769
    investigate lane `queue_diagnose.CAUSE_MERGE_CONFLICT` would otherwise
    reach — losing the conflict-fix dispatch that cause exists to trigger,
    in favor of three silent no-ops and a bare escalation. A genuine
    ``HUMAN_REQUIRED`` latch has no such live counter-evidence to override:
    it is a cached decision from whenever the retry cap or a permission
    gate fired, which `has_approved_review` plus `clear_latch`'s own
    `coord.merge_queue.reconcile_conflict_entries` re-test are exactly
    positioned to re-open.

    This promotion is deliberately NOT "the latch will clear" — the third,
    live-mergeability gate inside `coord.board_doctor_permissions.
    sweep_clear_latch` (via `coord.merge_queue.reconcile_conflict_entries`)
    is what actually decides that, and no-ops harmlessly when it still
    refuses. Promoting on the approval check alone, rather than
    pre-computing full eligibility here too, keeps the live-mergeability
    re-test as the ONE place that question is answered (#2096).
    """
    from coord.merge_queue import has_approved_review  # noqa: PLC0415

    entries_by_key = {
        f"{entry.repo_name}#{entry.issue_number}": entry for entry in merge_entries
    }
    reclassified: list[StuckRow] = []
    for row in rows:
        if (
            row.queue == "merge-queue"
            and row.fresh
            and row.cause == queue_diagnose.CAUSE_GATE_BLOCKED
        ):
            entry = entries_by_key.get(row.key)
            if entry is not None and has_approved_review(entry, board, config=config):
                row = replace(
                    row,
                    cause=CAUSE_LATCH_STALE_MERGEABLE,
                    evidence=row.evidence
                    + (
                        "merge_queue: approval is bound to the current branch "
                        "content — worth re-testing live mergeability (#3887)",
                    ),
                )
        reclassified.append(row)
    return reclassified


def after_prereqs_landed_for_entry(
    entry: Any,
    entries_by_key: Mapping[str, Any],
    board: Board,
    board_view: Any = None,
) -> bool:
    """Does *entry* match #3901's "frozen block cause no longer holds"
    shape — the ONE predicate both :func:`_reclassify_after_prereqs_landed`
    (classification) and `coord.board_doctor_policy`'s pre-dispatch live
    re-check call, rather than two independently-maintained copies of the
    same question (#2096).

    *board* is the `coord.models.Board` `collect_rows` already built this
    sweep (`coord.state.build_board`) — the one thing `coord.gates.
    assignments_for_issue` reads. *board_view* is `coord.drive_queue.
    BoardView` — the SAME typed wrapper `_resolve_prereqs`/`diagnose_
    blocked_after` call `.facts(key)` on — kept a SEPARATE, optional
    parameter rather than derived from *board* here: building one is its
    own `GET /board` round trip this predicate must not silently repeat
    per row, so a caller that could not build one (an advisory failure,
    same posture :func:`collect_rows`'s own no-progress pass already takes)
    passes ``None`` and this predicate degrades to trusting only
    *entries_by_key*'s `coord.drive_queue.STATE_DONE_LIKE` reading for a
    dep still queued — never a dep that left the queue after landing,
    exactly the gap the next bullet's second check exists to close when a
    `board_view` IS on hand.

    True only when ALL of:

    * *entry*'s state is `blocked`/`parked` (`coord.drive_queue.
      STATE_BLOCKED`/`STATE_PARKED`) — a row an operator already resumed
      (back to `waiting`) no longer matches, which is exactly what makes
      this callable safely as the live re-check too;
    * *entry* declares a non-empty `after=` and is NOT a permanent block
      (`coord.drive_queue.is_permanent_block_reason`);
    * `entry.last_reason` is still exactly `coord.drive_queue._resolve_
      prereqs`'s own unsatisfiable-`after=` verdict text
      (`coord.drive_queue.is_unsatisfiable_prereq_reason`) — the recorded
      block cause names ONLY its `after=` graph, never an unrelated reason
      this predicate has no business overriding;
    * every named pre-req now reads terminal — its OWN drive-queue row (if
      still queued, per *entries_by_key*) is in `coord.drive_queue.
      STATE_DONE_LIKE`, or (when *board_view* is given) `board_view.
      facts(dep).landed` is `True` — the SAME two positive-evidence checks
      `_resolve_prereqs` itself treats as "satisfied; continue" (#2096
      again: not a second derivation of what "landed" means);
    * the issue was actually DISPATCHED at least once
      (`coord.gates.assignments_for_issue` — the same existing primitive
      :func:`coord.board_doctor_policy._never_dispatched_still_true`
      already answers this question with) — the #3874
      `CAUSE_NEVER_DISPATCHED` -> `drive_queue_requeue` wiring already
      covers the NEVER-dispatched shape (`coord.drive_queue.
      is_unreachable_wait_shape`, which unconditionally excludes this
      entry's own `after=` reason); this predicate is deliberately the
      complement of that one, not a second path to the same place.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_BLOCKED,
        STATE_DONE_LIKE,
        STATE_PARKED,
        is_permanent_block_reason,
        is_unsatisfiable_prereq_reason,
        parse_key as _parse_row_key,
    )
    from coord.gates import assignments_for_issue  # noqa: PLC0415

    if entry.state not in (STATE_BLOCKED, STATE_PARKED):
        return False
    if not entry.after or is_permanent_block_reason(entry.last_reason):
        return False
    if not is_unsatisfiable_prereq_reason(entry.last_reason):
        return False

    def _dep_landed(dep: str) -> bool:
        dep_entry = entries_by_key.get(dep)
        if dep_entry is not None and dep_entry.state in STATE_DONE_LIKE:
            return True
        if board_view is None:
            return False
        return board_view.facts(dep).landed

    if not all(_dep_landed(dep) for dep in entry.after):
        return False

    parsed = _parse_row_key(entry.key)
    return parsed is not None and bool(assignments_for_issue(board, *parsed))


def _reclassify_after_prereqs_landed(
    rows: list[StuckRow],
    entries_by_key: Mapping[str, Any],
    *,
    board: Board,
    board_view: Any = None,
) -> list[StuckRow]:
    """Relabel a frozen `blocked`/`parked` drive-queue row whose `after=`
    block cause no longer holds (#3901, #3887 case 4).

    Runs strictly AFTER :func:`queue_diagnose.diagnose`/:func:`no_progress_
    rows` have already picked a cause from live evidence alone, same
    "classify first, reclassify a narrow confirmed subset second" shape
    every other reclassifier in this module uses. Promotes a row to
    :data:`CAUSE_AFTER_PREREQS_LANDED` only for a row this sweep classified
    fresh (:attr:`StuckRow.fresh`) — never a stale episode reconstruction
    (:func:`_episode_stuck_row`), whose `entry.last_reason` could be
    arbitrarily old — whose incoming cause is one of
    :data:`_AFTER_PREREQS_LANDED_SAFE_CAUSES` (#3901 review: the three
    sibling reclassifiers in this module all require a specific incoming
    cause — `_reclassify_ceiling_blocked`/`_reclassify_checks_stale_race`
    require `_LIVE_CLEAR_CAUSES` plus confidence above
    :data:`queue_diagnose.CONFIDENCE_LOW`, `_reclassify_stale_latch`
    requires exactly `queue_diagnose.CAUSE_GATE_BLOCKED` — this is the same
    shape, never "promote regardless of what the live diagnosis already
    found"), and whose live drive-queue entry (*entries_by_key*, loaded
    fresh by :func:`collect_rows` this same sweep) satisfies
    :func:`after_prereqs_landed_for_entry`.

    `coord.drive_queue._reconcile_blocked_after` resumes a LIVE `blocked`
    row matching this exact shape to `waiting` in place on every ordinary
    tick, no board-doctor involvement at all — this reclassifier (and the
    `drive_queue_requeue` dispatch it feeds, same mechanical action
    :data:`CAUSE_NEVER_DISPATCHED`/:data:`CAUSE_CEILING_BLOCKED_MERGEABLE`
    already use) only ever matters for a row the ordinary tick's own walk
    is not still reaching — e.g. one #3888's `no_progress_rows` had to
    rescue from a budget-exhausted, silently-dropped episode. Never a
    competing second implementation of `_reconcile_blocked_after`'s own
    resume — this reclassifies, the SAME mechanical `drive_queue_requeue`
    action every other row on this allowlist dispatches, re-confirmed live
    immediately before it fires (see `coord.board_doctor_policy.
    _requeue_after_prereqs_landed`).
    """
    reclassified: list[StuckRow] = []
    for row in rows:
        if (
            row.queue == "drive-queue"
            and row.fresh
            and row.cause in _AFTER_PREREQS_LANDED_SAFE_CAUSES
        ):
            entry = entries_by_key.get(row.key)
            if entry is not None and after_prereqs_landed_for_entry(
                entry, entries_by_key, board, board_view
            ):
                row = replace(
                    row,
                    cause=CAUSE_AFTER_PREREQS_LANDED,
                    evidence=row.evidence
                    + (
                        f"drive_queue: every --after prereq "
                        f"({', '.join(entry.after)}) now reads terminal while "
                        "the stored block reason still names only them "
                        "(#3901)",
                    ),
                )
        reclassified.append(row)
    return reclassified


#: #4003: the complement of :data:`CAUSE_AFTER_PREREQS_LANDED` — a `blocked`/
#: `parked` row whose `after=` pre-req is NOT every-dep-landed but is
#: instead itself stuck (`blocked`/`failed` in the queue right now). Before
#: this cause existed, a row this shape fell straight through to
#: ``queue_diagnose.CAUSE_UNKNOWN`` (nothing else names it) and the
#: investigate tier then tried a fix-it leg against THIS row's own,
#: already-completed work — the claude-coordinator#4002 shape in the #4003
#: incident: "has no originating work assignment on the board" was the
#: wrong diagnosis for a row that was never missing a leg, only waiting on
#: a different one. Never auto-dispatched — see this cause's absence from
#: every :mod:`coord.board_doctor_policy` registration list (ALLOWLIST,
#: AUTO_DISPATCHERS, INVESTIGATE_CAUSES, DECOMPOSITION_CAUSES): fixing THIS
#: row means fixing the NAMED pre-req, not this one, so ``policy_tier_of``
#: falls through to the alert tier by construction, the same as
#: :data:`CAUSE_STRANDED_PREREQ_BLOCKED`.
CAUSE_BLOCKED_ON_PREREQ = "blocked-on-prereq"


def blocked_on_prereq_dep_for_entry(
    entry: Any, entries_by_key: Mapping[str, Any],
) -> str | None:
    """The ``after=`` pre-req responsible for *entry* staying permanently
    blocked, when at least one such pre-req is ITSELF stuck (#4003) — the
    complement of :func:`after_prereqs_landed_for_entry`'s "every pre-req
    now reads terminal" check: this looks for one that is neither terminal
    nor landed, but is sitting `blocked`/`failed` in the queue right now.

    Returns ``None`` when *entry* does not match the shape at all (not
    `blocked`/`parked`, no ``after=``, a permanent block unrelated to its
    `after=` graph, or every named pre-req reads terminal/landed instead —
    see :func:`after_prereqs_landed_for_entry`, the shape this is the
    deliberate complement of), or when it matches but none of the named
    pre-reqs is itself in a locally-queued `blocked`/`failed` state (e.g.
    it is simply still `waiting`/`running`, or it left the queue entirely —
    neither is this shape).
    """
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_BLOCKED,
        STATE_FAILED,
        STATE_PARKED,
        is_permanent_block_reason,
        is_unsatisfiable_prereq_reason,
    )

    if entry.state not in (STATE_BLOCKED, STATE_PARKED):
        return None
    if not entry.after or is_permanent_block_reason(entry.last_reason):
        return None
    if not is_unsatisfiable_prereq_reason(entry.last_reason):
        return None
    for dep in entry.after:
        dep_entry = entries_by_key.get(dep)
        if dep_entry is not None and dep_entry.state in (STATE_BLOCKED, STATE_FAILED):
            return dep
    return None


def _reclassify_blocked_on_prereq(
    rows: list[StuckRow], entries_by_key: Mapping[str, Any],
) -> list[StuckRow]:
    """Relabel a `blocked`/`parked` drive-queue row whose own ``after=``
    pre-req is itself stuck, rather than merely not-yet-landed (#4003).

    Runs strictly AFTER :func:`_reclassify_after_prereqs_landed` (same
    "classify first, reclassify a narrow confirmed subset second" shape
    every reclassifier in this module uses) and over the SAME incoming
    cause set (:data:`_AFTER_PREREQS_LANDED_SAFE_CAUSES`) — the two
    reclassifiers answer mutually exclusive verdicts for the same question
    ("does this row's `after=` graph, which is all `queue_diagnose` could
    ever say about it, still explain the block"), so whichever runs second
    only ever sees rows the first one declined to promote.

    Before this reclassifier existed, a row matching this shape stayed at
    ``queue_diagnose.CAUSE_UNKNOWN`` — registered on the investigate tier
    — and the sweep tried a fix-it leg against THIS row's own (already-
    completed) work, which fixes nothing: the real blocker is the NAMED
    pre-req, not this issue. :data:`CAUSE_BLOCKED_ON_PREREQ` is
    deliberately unregistered in every :mod:`coord.board_doctor_policy`
    tier list, so it falls to the alert tier by construction and names
    the pre-req instead of attempting a fix-it leg against the wrong row
    (claude-coordinator#4002 in the #4003 incident).
    """
    reclassified: list[StuckRow] = []
    for row in rows:
        if (
            row.queue == "drive-queue"
            and row.fresh
            and row.cause in _AFTER_PREREQS_LANDED_SAFE_CAUSES
        ):
            entry = entries_by_key.get(row.key)
            dep = (
                blocked_on_prereq_dep_for_entry(entry, entries_by_key)
                if entry is not None
                else None
            )
            if dep is not None:
                dep_entry = entries_by_key.get(dep)
                dep_state = dep_entry.state if dep_entry is not None else "unknown"
                row = replace(
                    row,
                    cause=CAUSE_BLOCKED_ON_PREREQ,
                    evidence=row.evidence
                    + (
                        f"drive_queue: this row's own --after prereq ({dep}) "
                        f"is itself {dep_state} — fixing this row means "
                        f"fixing {dep}, not dispatching another leg here "
                        "(#4003)",
                    ),
                )
        reclassified.append(row)
    return reclassified


#: #4509: a `parked` drive-queue row still carrying `coord.dispatch.
#: enforce_preflight_guard`'s size-triage-pending refusal
#: (`coord.decomposition_chat.SIZE_TRIAGE_PENDING_MARKER`,
#: `coord.drive_queue.is_size_triage_pending_reason`) whose matching
#: size-triage review leg has since gone TERMINAL — not only a `proceed`
#: verdict; `failed`/`cancelled`/`lost`/a verified `split` all count too,
#: since every one of those lets the next real `enforce_preflight_guard`
#: call consume whatever actually happened and decide for itself. The
#: same "external verdict posted" shape `coord.drive_queue.plan_tick`'s
#: own size-triage branch resumes on every ordinary tick (#3971) — this
#: is the backstop for a row that ordinary tick is not still reaching.
#: Always relabels off *entry*'s own `last_reason`, never off *row*'s
#: already-computed cause (unlike :data:`_AFTER_PREREQS_LANDED_SAFE_
#: CAUSES`'s incoming-cause gate): whichever generic cause this row most
#: recently drifted into must never block the reclassification back to
#: the one cause that is actually true of it.
CAUSE_SIZE_TRIAGE_PROCEEDED = "size-triage-proceeded"


def size_triage_proceeded_for_entry(entry: Any) -> bool:
    """Has *entry*'s size-triage-pending park (#3971) already been posted a
    verdict — "proceeded" here means the matching triage leg went
    TERMINAL, not specifically that it said ``proceed``: `failed`/
    `cancelled`/`lost`/a verified `split` all answer ``True`` too, since
    each lets the next real `enforce_preflight_guard` call consume
    whatever actually happened. The ONE predicate both
    :func:`_reclassify_size_triage_proceeded` (classification) and
    `coord.board_doctor_policy._requeue_size_triage_proceeded`'s
    pre-dispatch live re-check call, rather than two independently-
    maintained copies of the same question (#2096).

    Delegates to :func:`coord.commands.drive_queue._fetch_size_triage_
    pending` — the SAME board read `coord.drive_queue.plan_tick`'s own
    size-triage branch consults every ordinary tick (#3971) — rather than
    a second, independent notion of "has the triage leg finished". That
    function fails CLOSED (an unreadable board, or a matching
    `review_target` row whose status it cannot confirm terminal, both read
    "still pending"), so this does too: ``True`` only on a CONFIRMED
    terminal reading, never on "could not tell".
    """
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_PARKED,
        is_size_triage_pending_reason,
    )

    if entry.state != STATE_PARKED:
        return False
    if not is_size_triage_pending_reason(entry.last_reason):
        return False

    from coord.commands.drive_queue import (  # noqa: PLC0415
        _fetch_size_triage_pending,
    )

    pending = _fetch_size_triage_pending([entry])
    return not pending.get(entry.key, True)


def _reclassify_size_triage_proceeded(
    rows: list[StuckRow], entries_by_key: Mapping[str, Any],
) -> list[StuckRow]:
    """Relabel a `parked` drive-queue row whose size-triage-pending park
    (#3971) has already been posted a verdict (#4509).

    Runs BEFORE :func:`_reclassify_after_prereqs_landed`/:func:`_reclassify_
    blocked_on_prereq` in :func:`collect_rows`'s pipeline, same "classify
    first, reclassify a narrow confirmed subset second" shape every other
    reclassifier in this module uses — but, unlike those two, matches
    EVERY incoming `row.cause` rather than a narrow safe set
    (:data:`_AFTER_PREREQS_LANDED_SAFE_CAUSES`): the quadraui#4026 incident
    this closes saw the row drift through three DIFFERENT generic causes
    across successive sweeps, and gating on any one of them would have
    missed the other two. Relabelling first here also means those two
    reclassifiers, which DO gate on incoming cause, never see a row this
    one has already claimed.
    """
    reclassified: list[StuckRow] = []
    for row in rows:
        if row.queue == "drive-queue" and row.fresh:
            entry = entries_by_key.get(row.key)
            if entry is not None and size_triage_proceeded_for_entry(entry):
                row = replace(
                    row,
                    cause=CAUSE_SIZE_TRIAGE_PROCEEDED,
                    evidence=row.evidence
                    + (
                        "drive_queue: this row's size-triage-pending park's "
                        "matching review leg has gone terminal — resuming, "
                        "not blocked on a prereq (#4509)",
                    ),
                )
        reclassified.append(row)
    return reclassified


#: #4310: a `blocked` row whose `resumes` counter has already reached
#: `coord.drive_queue.MAX_BLOCKED_RESUMES` — but from the row's OWN capped
#: oscillation note (`_reconcile_blocked`/`_reconcile_blocked_test_routing`/
#: `_reconcile_blocked_credential_routing` all write one once they hit that
#: ceiling), not from its `after=` graph — while every named pre-req reads
#: healthy right now: still queued (`waiting`/`running`), or landed; never
#: itself `blocked`/`failed`. The own-failure cap note overwrote
#: `entry.last_reason`, so `coord.drive_queue.is_unsatisfiable_prereq_
#: reason` no longer matches it — the one marker `_reconcile_blocked_after`
#: needs to recognise this row as `after=`-caused at all — so the ordinary
#: tick's self-heal can never see it again, however healthy its `after=`
#: graph now reads. The claude-coordinator#4310 incident: a chain of
#: several DIFFERENT pre-reqs each hitting their own fix-round ceiling in
#: turn burned a dependent's `resumes` counter past the cap purely from
#: healthy pre-req churn (#4310's drive_queue.py fix stops that going
#: forward), leaving rows already in this state with nothing left to
#: re-diagnose them — `blocked-on-prereq` above does not match either,
#: since it requires the OPPOSITE: a named pre-req that is itself still
#: dead. Deliberately unregistered on every `coord.board_doctor_policy`
#: tier list except the one `_register_auto_action` call this cause gets
#: (`drive_queue_requeue`): the row is not actually broken, it is just
#: carrying a stale cap note.
CAUSE_RESUME_CAP_STALE = "resume-cap-stale"


def resume_cap_stale_for_entry(
    entry: Any, entries_by_key: Mapping[str, Any],
) -> bool:
    """Does *entry* match :data:`CAUSE_RESUME_CAP_STALE`'s shape (#4310) —
    the ONE predicate both :func:`_reclassify_resume_cap_stale`
    (classification) and `coord.board_doctor_policy`'s own pre-dispatch
    live re-check call, rather than two independently-maintained copies of
    the same question (#2096).

    True only when ALL of:

    * *entry*'s state is `blocked` (`coord.drive_queue.STATE_BLOCKED`) —
      an operator who already resumed it (or the ordinary tick's own
      self-heal, once it still can) no longer matches, which is exactly
      what makes this callable safely as the live re-check too;
    * `entry.resumes` has reached `coord.drive_queue.MAX_BLOCKED_RESUMES`
      — never a row still short of the ceiling, however healthy its
      `after=` graph reads: that row is still live-resuming on the
      ordinary tick's own schedule, nothing stuck to rescue;
    * *entry* declares a non-empty `after=` and is NOT a permanent block
      (`coord.drive_queue.is_permanent_block_reason`) — a genuine #1844/
      #2019 guard refusal or dead end needs its own real fix, never a
      requeue;
    * `entry.last_reason` is NOT (any longer) `_resolve_prereqs`'s own
      unsatisfiable-`after=` verdict text (`coord.drive_queue.
      is_unsatisfiable_prereq_reason`) — a row that STILL carries that
      marker is still being re-diagnosed by `_reconcile_blocked_after` on
      every ordinary tick (#4310: that path no longer gates on the
      resume ceiling at all), so there is nothing here for board-doctor
      to rescue; this cause exists for exactly the row that marker has
      already been overwritten for;
    * `entry.last_reason` is ALSO NOT one of THIS module's own own-failure
      resume-ceiling "oscillating" notes (`coord.drive_queue.
      is_resume_ceiling_oscillation_reason` — every `_reconcile_blocked`/
      `_reconcile_blocked_test_routing`/`_reconcile_blocked_credential_
      routing`/merge-only-fast-path "staying blocked rather than ..."
      write). A row carrying ONE of those IS the #2230 oscillation ceiling
      this review finding warns against disturbing: its OWN dispatch or
      merge-gate failure is why it is blocked, not its `after=` graph,
      whatever that graph happens to read right now — an unrelated,
      possibly coincidental `--after` edge must never let this cause
      override that ceiling and requeue it anyway;
    * every named pre-req is NOT itself sitting `blocked`/`failed` in the
      queue right now (`coord.drive_queue.STATE_BLOCKED`/`STATE_FAILED`)
      — a dep absent from the queue (landed, or never queued at all) or
      present as `waiting`/`running`/`done` all count as healthy; this is
      the deliberate complement of :func:`blocked_on_prereq_dep_for_entry`,
      which looks for the opposite (a dep still genuinely dead);
    * board-doctor has NOT already spent its one lifetime requeue on this
      exact `(repo, issue)` (`coord.state.board_doctor_resume_cap_stale_
      spent`) — same remove+add-resistant, per-issue (never per-row-key)
      cap :func:`coord.board_doctor_policy._fixit_rebudget_eligible` uses
      for its own lifetime auto-rebudget leg, for the identical reason:
      without it a row that oscillates back up to the ceiling a second
      time — for whatever cause — would get auto-requeued again and
      again, forever, which is exactly the unbounded loop this cause must
      never become.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        MAX_BLOCKED_RESUMES,
        STATE_BLOCKED,
        STATE_FAILED,
        is_permanent_block_reason,
        is_resume_ceiling_oscillation_reason,
        is_unsatisfiable_prereq_reason,
    )
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415
    from coord.state import board_doctor_resume_cap_stale_spent  # noqa: PLC0415

    if entry.state != STATE_BLOCKED:
        return False
    if entry.resumes < MAX_BLOCKED_RESUMES:
        return False
    if not entry.after or is_permanent_block_reason(entry.last_reason):
        return False
    if is_unsatisfiable_prereq_reason(entry.last_reason):
        return False
    if is_resume_ceiling_oscillation_reason(entry.last_reason):
        return False
    for dep in entry.after:
        dep_entry = entries_by_key.get(dep)
        if dep_entry is not None and dep_entry.state in (STATE_BLOCKED, STATE_FAILED):
            return False
    parsed = _parse_row_key(entry.key)
    if parsed is not None and board_doctor_resume_cap_stale_spent(*parsed):
        return False
    return True


def _reclassify_resume_cap_stale(
    rows: list[StuckRow], entries_by_key: Mapping[str, Any],
) -> list[StuckRow]:
    """Relabel a `blocked` drive-queue row stuck behind its OWN stale
    resume-ceiling note while its `after=` graph now reads entirely
    healthy (#4310).

    Applies to any `fresh` drive-queue row regardless of incoming cause —
    unlike :func:`_reclassify_after_prereqs_landed`/:func:`_reclassify_
    blocked_on_prereq`, which both require an incoming cause still naming
    the `after=` graph, this cause exists SPECIFICALLY for a row whose
    `last_reason` no longer does (the own-failure cap note overwrote it),
    so `queue_diagnose.diagnose` could have landed on nearly anything for
    it (same breadth :func:`_reclassify_branch_merged_guard` already uses,
    for the identical reason: a deterministic, text-based marker that
    outranks whatever the live-evidence walk concluded).
    """
    from coord.drive_queue import MAX_BLOCKED_RESUMES  # noqa: PLC0415

    reclassified: list[StuckRow] = []
    for row in rows:
        if row.queue == "drive-queue" and row.fresh and row.cause != CAUSE_RESUME_CAP_STALE:
            entry = entries_by_key.get(row.key)
            if entry is not None and resume_cap_stale_for_entry(entry, entries_by_key):
                row = replace(
                    row,
                    cause=CAUSE_RESUME_CAP_STALE,
                    evidence=row.evidence
                    + (
                        f"drive_queue: resumes={entry.resumes}/"
                        f"{MAX_BLOCKED_RESUMES} already at the oscillation "
                        "ceiling from this row's own cap note, but every "
                        f"--after prereq ({', '.join(entry.after)}) reads "
                        "healthy right now — requeuing in place rather "
                        "than leaving it for the alert tier (#4310)",
                    ),
                )
        reclassified.append(row)
    return reclassified


def _reclassify_branch_merged_guard(
    rows: list[StuckRow], entries_by_key: Mapping[str, Any],
) -> list[StuckRow]:
    """Relabel ANY `blocked` drive-queue row whose entry's own
    `last_reason` names the #3376 branch-merged guard specifically (#4038),
    regardless of what cause the episode walk above already settled on.

    Unlike every other `_reclassify_*` pass in this module, this does not
    restrict itself to a narrow "safe" incoming cause set and does not
    require `row.fresh`: `coord.dispatch_liveness.
    is_branch_merged_guard_refusal_reason`'s marker is a deterministic,
    permanent fact about the row (the guard refuses the exact same
    dispatch again on every retry — see the marker's own docstring), not a
    live probe reading that can go stale between when an episode settled
    and now — `entries_by_key` is this sweep's own fresh
    `list_drive_queue()` read, not the row's possibly-stale stored
    evidence — so there is no narrower cause set to protect and no
    freshness bar to clear: whatever the episode walk concluded, THIS
    marker always wins.
    """
    from coord.dispatch_liveness import (  # noqa: PLC0415
        is_branch_merged_guard_refusal_reason,
    )

    reclassified: list[StuckRow] = []
    for row in rows:
        if row.queue == "drive-queue" and row.cause != CAUSE_BRANCH_MERGED_GUARD:
            entry = entries_by_key.get(row.key)
            if entry is not None and is_branch_merged_guard_refusal_reason(
                entry.last_reason
            ):
                row = replace(
                    row,
                    cause=CAUSE_BRANCH_MERGED_GUARD,
                    evidence=row.evidence + (
                        "drive_queue: last_reason names the #3376 "
                        f"branch-merged guard specifically (#4038) — "
                        f"{entry.last_reason}",
                    ),
                )
        reclassified.append(row)
    return reclassified


# ── #4037: drop stale predicted `after=` edges ──────────────────────────────
#
# #2247's predictor chains a newcomer `--after` any in-flight work it
# collides with on files — correct the moment it is written, but the edge is
# never revisited once the target stops being reachable soon: deferred and
# dequeued (#2537's shape — the target's own row is simply gone), or stuck
# itself behind something else entirely unrelated to the newcomer (#2534's
# shape — a whole CellGrid/MCP chain sitting behind one blocked root). Both
# left the newcomer waiting on `coord drive-queue list`'s "(open, not
# queued)" or `cause=blocked-on-prereq tier=alert` forever, with nothing
# auto-acting on either. This sweep is the fix: drop a PREDICTED edge (never
# an operator's `--after` or an epic's `{after:}` — see
# :func:`coord.overlap_predict.predicted_after_targets`, the provenance
# seam) whose target cannot land soon. Self-correction needs no new code
# here: the moment the dropped target re-enters the queue (or anything else
# does, on top of it), the SAME predictor chains against its then-current
# footprint — a real branch diff once it has launched — exactly as every
# other `add` call already does.


def _after_chain_hits_blocked_or_parked(
    entry: Any, entries_by_key: Mapping[str, Any], *, _seen: set[str] | None = None,
) -> bool:
    """Does *entry*'s OWN ``after=`` graph transitively reach a row sitting
    `blocked`/`parked` right now (#2534's shape) — never *entry* itself,
    only what it is chained behind. ``_seen`` guards a cycle (malformed data;
    `coord.drive_queue.find_cycle` already refuses to write one, but this
    walk must still terminate against a row some other path let through).
    """
    from coord.drive_queue import STATE_BLOCKED, STATE_PARKED  # noqa: PLC0415

    seen = _seen if _seen is not None else set()
    for dep_key in entry.after:
        if dep_key in seen:
            continue
        seen.add(dep_key)
        dep = entries_by_key.get(dep_key)
        if dep is None:
            continue
        if dep.state in (STATE_BLOCKED, STATE_PARKED):
            return True
        if _after_chain_hits_blocked_or_parked(dep, entries_by_key, _seen=seen):
            return True
    return False


def predicted_after_target_drop_reason(
    target_key: str,
    entries_by_key: Mapping[str, Any],
    *,
    config: Any = None,
    issue_open: Callable[[str, int], bool] | None = None,
) -> str:
    """Why a PREDICTED ``after=`` edge pointed at *target_key* should be
    dropped, or ``""`` when the target still looks reachable soon enough
    that the edge is worth keeping (#4037).

    Only ever called for an edge :func:`drop_stale_predicted_after_edges`
    has already confirmed came from the predictor, never an operator's own
    ``--after`` or an epic's ``{after:}`` — this predicate has no opinion on
    provenance, only on the target's own reachability. Four shapes qualify,
    the exact set the issue's own evidence (#2537, #2534) landed in:

    * the target left the queue entirely — ``entries_by_key`` has no row
      for it — while its issue is STILL OPEN on GitHub: dequeued, or never
      queued at all (#2537's "waiting on #N (open, not queued)" shape). A
      target that is instead closed/merged is `_resolve_prereqs`'s own
      satisfied case, not a stale edge — left alone here on purpose, so
      this sweep never races the ordinary tick's own resume of it;
    * the target itself reads ``blocked``;
    * the target itself reads ``parked``;
    * the target is ``waiting``/``running`` right now, but its OWN
      ``after=`` graph transitively reaches a `blocked`/`parked` row
      (#2534's shape — the dependent is fine, everything IT depends on is
      not).

    Deliberately NOT a fifth, standalone shape for "the target has simply
    never launched yet": the predictor's own declared-vs-declared half
    (``coord.overlap_predict.declared_footprints``) exists precisely for
    two rows that both have no branch yet and share declared files —
    dropping on launch status alone would delete that exact edge before
    either row starts, which is the one case the predictor exists to
    serialize. An unlaunched target is only droppable through the
    blocked-chain shape above: an unstarted target chained behind a
    blocked/parked root is genuinely stuck; an unstarted target with
    nothing blocking it may simply be next in line.

    *config*, when given, resolves *target_key*'s repo to the GitHub
    ``owner/repo`` slug (:func:`_github_slug`) before calling *issue_open*
    for the dequeued-and-open check — the local `coordinator.yml` repo
    name is not a slug `gh` accepts. ``None`` (a bare test double, or a
    repo whose local name already IS its slug) leaves the name unresolved.

    *issue_open* defaults to :func:`_issue_open` (a live `gh` read); tests
    inject a stub so this stays a pure-logic call over hand-built entries.
    """
    from coord.drive_queue import STATE_BLOCKED, STATE_PARKED  # noqa: PLC0415
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

    target = entries_by_key.get(target_key)
    if target is None:
        parsed = _parse_row_key(target_key)
        opener = issue_open or _issue_open
        if parsed is not None:
            repo_name, issue_number = parsed
            if opener(_github_slug(repo_name, config), issue_number):
                return "dequeued"
        return ""
    if target.state == STATE_BLOCKED:
        return "blocked"
    if target.state == STATE_PARKED:
        return "parked"
    if _after_chain_hits_blocked_or_parked(target, entries_by_key):
        return "blocked chain"
    return ""


def drop_stale_predicted_after_edges(
    entries: Sequence[Any],
    *,
    predicted_keys_for: Callable[[Any], frozenset[str]],
    order_only_keys_for: Callable[[Any], frozenset[str]] | None = None,
    config: Any = None,
    issue_open: Callable[[str, int], bool] | None = None,
    write_after: Callable[[Any, Sequence[str]], None] | None = None,
    record_drop: Callable[[Any, Sequence[tuple[str, str]]], None] | None = None,
    record_order_only_drop: Callable[[Any, Sequence[tuple[str, str]]], None] | None = None,
) -> list[str]:
    """Drop every PREDICTED or ORDER-ONLY ``after=`` edge pointed at a row
    :func:`predicted_after_target_drop_reason` says cannot land soon (#4037,
    extended by #4263 to cover an operator's own ``--order-only`` edges).

    *predicted_keys_for* is the provenance seam: ``entry ->`` the subset of
    *entry*'s OWN ``after=`` the predictor actually wrote (see
    :func:`coord.overlap_predict.predicted_after_targets`). *order_only_keys_for*
    is the same seam for an edge the OPERATOR explicitly declared
    ``--order-only`` (see :func:`coord.overlap_predict.order_only_after_targets`);
    ``None`` (the default) means this sweep never looks for any — the #4037
    behaviour, unchanged, for a caller that doesn't pass it. An edge in
    NEITHER set is an ordinary operator- or epic-declared dependency and is
    NEVER a candidate here, whatever its target looks like — this sweep
    only ever touches edges whose provenance it was explicitly given.

    *config* is forwarded to :func:`predicted_after_target_drop_reason` to
    resolve the GitHub slug for the dequeued-and-open check.

    *write_after*, when given, is called once per CHANGED entry with its
    surviving ``after=`` tuple (``coord.drive_queue.write_queue_after`` in
    production) — covering both kinds of drop together, since only one
    ``after=`` column exists to write. *record_drop* / *record_order_only_drop*,
    each when given, are called once per CHANGED entry with that KIND's own
    ``(dep_key, reason)`` drops, so each lands somewhere durable on the row
    itself rather than only in this call's own return value
    (``coord.drive_queue.record_predicted_after_drop`` /
    ``.record_order_only_after_drop`` in production). All default to
    ``None``, which computes the drop set without writing or recording
    anything — the shape a dry run, or a test asserting only on the
    returned notes, wants.

    Returns one note per dropped edge — ``"{entry.key}: edge dropped:
    {dep} (predicted, target {reason})"`` or the ``(order-only, ...)``
    twin — in entry/edge order, so a caller can log or alert on them
    directly.
    """
    entries_by_key = {e.key: e for e in entries}
    notes: list[str] = []
    for entry in entries:
        if not entry.after:
            continue
        predicted = predicted_keys_for(entry)
        order_only = order_only_keys_for(entry) if order_only_keys_for else frozenset()
        if not predicted and not order_only:
            continue
        keep: list[str] = []
        predicted_drops: list[tuple[str, str]] = []
        order_only_drops: list[tuple[str, str]] = []
        for dep_key in entry.after:
            if dep_key in predicted:
                kind = "predicted"
            elif dep_key in order_only:
                kind = "order-only"
            else:
                keep.append(dep_key)
                continue
            reason = predicted_after_target_drop_reason(
                dep_key, entries_by_key, config=config, issue_open=issue_open,
            )
            if not reason:
                keep.append(dep_key)
                continue
            if kind == "predicted":
                predicted_drops.append((dep_key, reason))
            else:
                order_only_drops.append((dep_key, reason))
        if not predicted_drops and not order_only_drops:
            continue
        if write_after is not None:
            write_after(entry, keep)
        if record_drop is not None and predicted_drops:
            record_drop(entry, predicted_drops)
        if record_order_only_drop is not None and order_only_drops:
            record_order_only_drop(entry, order_only_drops)
        for dep_key, reason in predicted_drops:
            notes.append(
                f"{entry.key}: edge dropped: {dep_key} (predicted, target {reason})"
            )
        for dep_key, reason in order_only_drops:
            notes.append(
                f"{entry.key}: edge dropped: {dep_key} (order-only, target {reason})"
            )
    return notes


def sweep_predicted_after_edges(
    *, dry_run: bool = False, config: Any = None,
) -> list[str]:
    """Production entry point for :func:`drop_stale_predicted_after_edges`
    (#4037, extended by #4263): read the live drive queue, drop every
    stale predicted OR order-only ``after=`` edge, and report what changed.

    *config* resolves the GitHub slug for each target's dequeued-and-open
    check (see :func:`predicted_after_target_drop_reason`) — forwarded
    from :func:`run_sweep`'s own *config*, never defaulted to a live read
    here, since there is no board-doctor-wide config to fall back to
    outside a caller that already has one.

    *dry_run* computes the drop set without writing it back — the same
    "classify, never mutate" contract :func:`sweep`'s own *dry_run* keeps.
    Advisory the same way every other optional pass in :func:`run_sweep` is:
    a caller that cannot reach the queue or the audit log this round skips
    this sweep, not the rest of the report.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        entries_from_rows,
        record_order_only_after_drop,
        record_predicted_after_drop,
        write_queue_after,
    )
    from coord.overlap_predict import (  # noqa: PLC0415
        order_only_after_targets,
        predicted_after_targets,
    )
    from coord.state import list_drive_queue  # noqa: PLC0415

    entries = entries_from_rows(list_drive_queue())
    return drop_stale_predicted_after_edges(
        entries,
        predicted_keys_for=lambda e: predicted_after_targets(e.repo, e.issue),
        order_only_keys_for=lambda e: order_only_after_targets(e.repo, e.issue),
        config=config,
        write_after=None if dry_run else write_queue_after,
        record_drop=None if dry_run else record_predicted_after_drop,
        record_order_only_drop=None if dry_run else record_order_only_after_drop,
    )


def run_pending_upstream_gap_verify_sweep(
    *, dry_run: bool = False, config: Any = None,
) -> list[dict]:
    """``coord.upstream_gaps.run_pending_gap_verify_sweep`` seam for
    :func:`run_sweep` (#4481) — the same "sweep calls into the module that
    owns the shape it's acting on" wrapper :func:`_process_upstream_gaps_
    for_followthrough` already uses for filing (#2096, one question, one
    answer): :mod:`coord.upstream_gaps` is the sole authority on what an
    auto-filed, unverified ``BLOCKED_ON_UPSTREAM`` gap is and how to
    confirm/refute it, so this stays a thin pass-through rather than a
    second implementation here.
    """
    from coord.upstream_gaps import run_pending_gap_verify_sweep  # noqa: PLC0415

    return run_pending_gap_verify_sweep(config=config, dry_run=dry_run)


#: #3929 (#3918 gap 1, second half): a merge-queue entry that has NEVER been
#: attempted at all (``entry.last_attempt is None``) is invisible to both
#: :func:`merge_queue_rows` (its own #3918-review carve-out: a `pending`
#: entry is only ever labelled stuck there via LAST-ATTEMPT staleness,
#: deliberately never off an unset `last_attempt` — see that function's
#: docstring for why) and :data:`_MERGE_QUEUE_STUCK_CAUSE` (same reason).
#: quadraui#2160: a row whose test and review both read fresh and whose
#: merge-queue row sits `PENDING` with no attempt recorded escalated or
#: idled toward the 240-minute deadline instead of this sweep just running
#: the one merge attempt that unblocks it. Minted ONLY by
#: :func:`_reclassify_merge_never_attempted`, from a row that reclassifier
#: independently re-confirms LIVE via `coord.merge_queue.entry_gate_status`
#: — the SAME re-confirmation :func:`_confirm_merge_pending_stuck` already
#: trusts for the STALE-pending shape — never from the bare PENDING/
#: unset-`last_attempt` shape alone.
CAUSE_MERGE_NEVER_ATTEMPTED = "merge-never-attempted"

#: The incoming `queue_diagnose` causes :func:`_reclassify_merge_never_
#: attempted` may promote away from. Starts from
#: :data:`_AFTER_PREREQS_LANDED_SAFE_CAUSES` (`unknown`/`no-pr`: the live
#: PR/branch-lifecycle diagnosis found nothing actionable of its own) and
#: widens it with `queue_diagnose.CAUSE_NOTHING_BLOCKING` — quadraui#2160's
#: own row has an open PR with every check green, review approved and
#: `mergeable` true, which `queue_diagnose._rule_nothing_blocking` reads as
#: `nothing-blocking`, not `unknown`/`no-pr`. A SEPARATE constant from
#: `_AFTER_PREREQS_LANDED_SAFE_CAUSES` rather than widening that one in
#: place: `_reclassify_after_prereqs_landed` promotes to a `drive_queue_
#: requeue`, a completely different action with its own, already-settled
#: #3901 scope — this cause's own live `entry_gate_status` re-check below
#: is the independent confirmation that makes `CAUSE_NOTHING_BLOCKING`
#: safe to add HERE without touching that one.
_MERGE_NEVER_ATTEMPTED_SAFE_CAUSES = _AFTER_PREREQS_LANDED_SAFE_CAUSES | frozenset(
    {queue_diagnose.CAUSE_NOTHING_BLOCKING}
)


def _reclassify_merge_never_attempted(
    rows: list[StuckRow],
    merge_entries: Sequence[Any],
    *,
    board: Board,
    config,
    now: float | None = None,
    stale_after_seconds: float | None = None,
) -> list[StuckRow]:
    """#3929: promote a no-progress drive-queue row to
    :data:`CAUSE_MERGE_NEVER_ATTEMPTED` when its merge-queue row is
    `PENDING` with ``last_attempt is None`` (never evaluated at all), has
    sat at least :data:`MERGE_PENDING_STALE_AFTER_SECONDS` since
    ``enqueued_at``, AND a live re-check confirms every gate ahead of the
    merge attempt itself already reads clear.

    The ``enqueued_at`` age bound mirrors :func:`merge_queue_rows`'s own
    staleness filter for the STALE-pending shape (same threshold, same
    reasoning): a `PENDING` entry with no attempt recorded yet that was
    JUST enqueued is, per that function's own docstring, "very likely
    still alive and polling" under the ordinary auto-drain tick — minting
    this cause (and the `coord merge --only` it dispatches) off a
    freshly-enqueued entry would race that tick rather than rescue a row
    it has genuinely stopped reaching. An entry with no ``enqueued_at`` at
    all (pre-#274 rows, hand-edited queue state) is treated as already
    past the bound — the same fail-open convention every other optional
    ``QueuedMerge`` anchor in this module uses — rather than permanently
    exempted from this cause.

    Same "promote only an independently-confirmed subset of a broader
    cause" shape as :func:`_reclassify_after_prereqs_landed` — the incoming
    cause must be one of :data:`_MERGE_NEVER_ATTEMPTED_SAFE_CAUSES`
    (`unknown`/`no-pr`: the live PR/branch-lifecycle diagnosis found
    nothing actionable of its own, which is exactly what a row stuck ONLY
    because `coord merge` never got to it looks like; `nothing-blocking`:
    the live diagnosis found an open PR with every check green, review
    approved and `mergeable` true — quadraui#2160's own shape — #2096, the
    same incoming-cause precondition, not a second independently-maintained
    judgment call under a new name), and :func:`coord.merge_queue.entry_gate_status`
    — the SAME function :func:`_confirm_merge_pending_stuck` already trusts
    for the STALE-pending shape — must read `PLAN_READY` right now. A row
    whose review/smoke genuinely is not ready yet reads `PLAN_BLOCKED` here
    and is left exactly as the caller already classified it, so a row that
    is not actually ready for a merge attempt is never mis-labelled as one
    that is.

    Also requires :attr:`StuckRow.fresh` — the SAME guard `_reclassify_
    after_prereqs_landed`/`_reclassify_ceiling_blocked`/`_reclassify_checks_
    stale_race` all apply, and for the same reason: a row rebuilt by
    `_episode_stuck_row` from an arbitrarily old stored `cause=unknown`
    carries no live evidence of its own, so promoting IT off a merge-queue
    row that merely happens to still read `PENDING`/`last_attempt is None`
    right now would be reasoning from a snapshot this sweep never actually
    re-diagnosed.

    *now* defaults to :func:`time.time` — overridable so a replay test can
    assert on a fixed, reproducible staleness window, same convention as
    :func:`merge_queue_rows`.

    *stale_after_seconds* (#4027) overrides :data:`MERGE_PENDING_STALE_AFTER_SECONDS`
    for this call only — same rationale and same caller
    (:func:`run_sweep`'s ``mechanical_causes``-filtered call) as
    :func:`merge_queue_rows`'s own override.
    """
    import time as _time  # noqa: PLC0415

    from coord import github_ops  # noqa: PLC0415
    from coord.ci_store import build_ci_store  # noqa: PLC0415
    from coord.merge_queue import PENDING, PLAN_READY, entry_gate_status  # noqa: PLC0415

    moment = _time.time() if now is None else now
    stale_after = (
        MERGE_PENDING_STALE_AFTER_SECONDS if stale_after_seconds is None else stale_after_seconds
    )
    entries_by_key = {
        f"{entry.repo_name}#{entry.issue_number}": entry for entry in merge_entries
    }
    out: list[StuckRow] = []
    for row in rows:
        if (
            row.queue != "drive-queue"
            or not row.fresh
            or row.cause not in _MERGE_NEVER_ATTEMPTED_SAFE_CAUSES
        ):
            out.append(row)
            continue
        entry = entries_by_key.get(row.key)
        if (
            entry is None
            or entry.state != PENDING
            or entry.last_attempt is not None
            or (
                entry.enqueued_at is not None
                and moment - entry.enqueued_at < stale_after
            )
        ):
            out.append(row)
            continue
        live_ready = False
        try:
            ci_cfg = config.ci_store
            ci_store = build_ci_store(
                ci_cfg.type or "github", host=ci_cfg.host, token_env=ci_cfg.token_env,
            )
            status, _reason = entry_gate_status(entry, board, config, ci_store, github_ops)
            live_ready = status == PLAN_READY
        except Exception:  # noqa: BLE001 — best-effort live confirm; see docstring
            _log.debug(
                "board-doctor: merge-never-attempted live confirm failed for %s",
                row.key, exc_info=True,
            )
            live_ready = False
        if live_ready:
            row = replace(
                row,
                cause=CAUSE_MERGE_NEVER_ATTEMPTED,
                confidence=queue_diagnose.CONFIDENCE_HIGH,
                evidence=row.evidence
                + (
                    f"merge_queue.state={entry.state} last_attempt=None — the "
                    "merge gate has never actually been evaluated at all; a "
                    "live re-check confirms every gate ahead of the merge "
                    "attempt itself reads clear (#3929)",
                ),
            )
        out.append(row)
    return out


def _reclassify_no_pr_in_flight(rows: list[StuckRow], board: Board) -> list[StuckRow]:
    """Suppress a :data:`queue_diagnose.CAUSE_NO_PR` row the moment its
    own issue already has work in flight against it.

    ``queue_diagnose``'s own ``_rule_no_pr`` fires the instant the PR
    probe ran and found nothing — equally true for a row still mid-
    pipeline (Test passed, review pending, no PR opened yet) as for one
    genuinely abandoned. :func:`sweep`'s convergence counter cannot tell
    those two apart on its own: both keep presenting the identical
    ``(queue, key, cause)`` sweep after sweep, so a row actively being
    worked reaches :data:`CONVERGENCE_LIMIT` and gets escalated as stuck
    purely because nothing about its own fix leg's progress ever resets
    the count (the quadraui-files#59 incident).

    :func:`coord.board_doctor_permissions._in_flight_work_detail` is the
    one "is anything live against this row right now" answer
    :func:`coord.board_doctor_permissions.sweep_dispatch_fixit_leg` and
    the #3881 investigator share (#2096, one question one answer) — it
    is used here unchanged rather than re-derived, so this reclassifier
    can never disagree with them about what counts as in flight (a
    work-like assignment still ``running``/``pending``, or a live
    ``coord drive`` tmux session with no board assignment at all).

    A row judged in flight is marked ``suppressed=True`` rather than
    dropped from *rows* — the same #3761 baseline-red discipline applies
    here: :func:`sweep`'s ``clear_absent_rows`` walk treats anything
    missing from *rows* as resolved, which would wipe the row's
    convergence counter and dismiss any live escalation already filed
    against it, only for both to reappear from zero (and re-page) the
    moment the leg finishes without having actually fixed anything. A
    suppressed row stays in ``touched``, is skipped for action/escalation
    this round, and keeps its counter and any existing escalation intact
    for whichever sweep observes it still unresolved once nothing is
    live.
    """
    from coord.board_doctor_permissions import _in_flight_work_detail  # noqa: PLC0415
    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

    out: list[StuckRow] = []
    for row in rows:
        if row.queue != "drive-queue" or row.cause != queue_diagnose.CAUSE_NO_PR:
            out.append(row)
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None:
            out.append(row)
            continue
        repo_name, issue_number = parsed
        in_flight = _in_flight_work_detail(repo_name, issue_number, board) is not None
        out.append(replace(row, suppressed=True) if in_flight else row)
    return out


#: #3888: the three drive-queue shapes that can sit making no progress while
#: carrying neither a `block_log` episode (only `blocked`/`parked`
#: transitions ever open one — :data:`coord.block_log.STALL_STATES`) nor a
#: merge-queue row, so :func:`collect_rows`'s episode/merge-queue walk above
#: never looks at them at all: #3875's "(D) coverage classification for rows
#: with no gate to read". ``_NO_PROGRESS_BLOCKED`` additionally covers the
#: narrower bug in the same ask — a `blocked`/`parked` row DOES open an
#: episode, but :func:`_episode_stuck_row` silently drops one whose stored
#: cause is still :data:`queue_diagnose.CAUSE_UNKNOWN` (budget-exhausted or
#: not yet diagnosed), so it never reaches :func:`sweep` either. These
#: string constants are evidence labels only — never branched on by a
#: caller outside this module.
_NO_PROGRESS_RUNNING_DEAD = "running-no-session-no-activity"
#: #3918: a FOURTH shape — a `running` row whose tmux session is alive (so
#: the dead-leg shape above never matches) but whose own drive loop has
#: published :func:`coord.drive._publish_stall_nudge`'s record of "no state
#: change, nothing active" for longer than this sweep's own
#: ``no_progress_minutes`` threshold (quadraui#2160: the pane printed `!!
#: no state change in 20m … 40m … 161m (nothing active)` for over two
#: hours while the doctor wrote nothing, because a live session alone was
#: treated as proof of progress). Reuses the SAME persisted record
#: `coord.notifier.collect.worker_probes` already reads to answer the
#: identical question for its own `CONDITION_STALL_NUDGED` alert
#: (#2096) — never a second, independently-derived "is this stalled"
#: signal — rather than re-deriving staleness from `coord drive`'s raw
#: pane output here.
_NO_PROGRESS_RUNNING_IDLE = "running-live-no-state-change"
_NO_PROGRESS_BLOCKED = "blocked"
_NO_PROGRESS_WAITING_READY = "waiting-ready-not-launched"


def _resolve_no_progress_concurrency(
    entries: Sequence[Any],
    board_view: Any,
    *,
    config,
    systemd_flags: Mapping[str, int] | None,
    now: float | None,
    local_host: str | None,
):
    """The one capacity verdict the no-progress ``waiting`` shape reads —
    repo-level AND fleet-level ceilings, each with its own current
    occupancy — resolved through :func:`coord.drive_queue.
    resolve_concurrency_report`, the SAME entry point `coord config
    --effective` and the real tick's own ``ConcurrencyReport`` both already
    go through (#3428, #2096 "one question, one answer"), rather than this
    module hand-deriving the resolution order a second time. Replaces the
    former `_repo_running_counts`/`_repo_parallel_ceiling` pair, which only
    ever answered the repo-level half of this question.

    *systemd_flags* is ``{}`` (no override known) when the caller gives
    ``None`` — never this function reading the filesystem itself, so a test
    can call this without touching a real ``~/.config/systemd/user/``.
    :func:`collect_rows` reads :func:`coord.drive_queue.
    read_systemd_max_parallel_flags` (which now also sees any drop-in under
    that unit's own ``.d/`` directory) once per sweep and threads the
    result down, the same posture it already has for *local_host*.
    """
    from coord.drive_queue import resolve_concurrency_report  # noqa: PLC0415

    return resolve_concurrency_report(
        repo_overrides={repo.name: repo.max_parallel for repo in config.repos},
        pipeline_max_parallel=config.pipeline.max_parallel,
        pipeline_max_parallel_per_repo=config.pipeline.max_parallel_per_repo,
        max_workers_cap=config.concurrency.max_workers,
        systemd_flags=systemd_flags or {},
        entries=entries,
        board=board_view,
        now=now,
        local_host=local_host,
    )


def _repo_parallel_ceiling(
    repo_name: str, *, config, systemd_flags: Mapping[str, int]
) -> int:
    """*repo_name*'s effective ``max_parallel_per_repo`` ceiling, with no
    occupancy question attached — a thin single-repo convenience over
    :func:`coord.drive_queue.resolve_concurrency_report` (the same shared
    entry point :func:`_resolve_no_progress_concurrency` uses) for a caller
    that only wants to check one repo's ceiling, e.g. a unit test asserting
    a systemd override wins over `coordinator.yml`. ``0`` means uncapped,
    mirroring that resolution's own meaning. *systemd_flags* is required —
    a caller must say explicitly whether it is asking "with the daemon
    host's real override" or "with none known" rather than the answer
    silently depending on an unstated default.
    """
    from coord.drive_queue import resolve_concurrency_report  # noqa: PLC0415

    report = resolve_concurrency_report(
        repo_overrides={repo.name: repo.max_parallel for repo in config.repos},
        pipeline_max_parallel=config.pipeline.max_parallel,
        pipeline_max_parallel_per_repo=config.pipeline.max_parallel_per_repo,
        max_workers_cap=config.concurrency.max_workers,
        systemd_flags=systemd_flags,
    )
    resolution = report.repo_resolutions.get(repo_name, report.max_parallel_per_repo)
    return resolution.value


def _render_ceiling(resolution: Any) -> str:
    """Render one :class:`coord.drive_queue.CeilingResolution` for a
    no-progress evidence line — the bare number, or ``uncapped`` for the
    ``0`` value both `max_parallel_per_repo` and `max_parallel` document as
    "no limit" (:mod:`coord.config`'s own validation permits ``0`` there).
    Without this, an uncapped repo's evidence read as e.g. "1/0 occupied",
    which looks like a repo already over its limit rather than one with no
    limit at all.
    """
    return "uncapped" if resolution.value == 0 else str(resolution.value)


def _fresh_stall_nudge(
    nudge: Mapping[str, Any] | None,
    *,
    now: float,
    launched_at: float | None,
    ttl_seconds: float,
) -> Mapping[str, Any] | None:
    """*nudge* only if it still plausibly describes the entry's current session.

    A stall-nudge record carries no link back to any particular drive
    session and `load_state` applies no expiry of its own (pruning only
    happens inside `save_state`, which the record's own retraction path
    does not pass through) — so, read in isolation, a record can describe
    a session that already ended. A record is accepted here only if it is
    both recent (within *ttl_seconds*) and dated on or after *launched_at*,
    the start of the session it is being read against; either check
    failing means the record predates (or has outlived) the thing it would
    be used to explain, so it is treated the same as no record at all.
    """
    if not nudge:
        return None
    at = nudge.get("at")
    if at is None:
        return None
    try:
        at = float(at)
    except (TypeError, ValueError):
        return None
    if now - at > ttl_seconds:
        return None
    if launched_at is not None and at < launched_at:
        return None
    return nudge


def _no_progress_shape(
    entry: Any,
    *,
    live_sessions: Collection[str],
    facts_of: Callable[[str], Any],
    repo_ceiling: Callable[[str], int],
    running_counts: Mapping[str, int],
    fleet_ceiling: int,
    fleet_occupied: int,
    dep_states: Mapping[str, str],
    local_host: str | None,
    now: float = 0.0,
    stall_nudge_of: Callable[[str, int], Mapping[str, Any] | None] = lambda repo, issue: None,
    prereq_truth_of: Callable[[str], "EntryTruth | None"] = lambda dep: None,
) -> str | None:
    """Which of the #3888/#3918 no-progress shapes *entry* matches, or
    ``None``.

    ``running``, dead-leg: launched on *this* host — a foreign-launched row
    (:func:`coord.queue_diagnose.is_foreign_launch`) is never judged dead
    from here, same guard :meth:`coord.queue_diagnose.GhLiveProbe._foreign`
    and :func:`coord.drive_queue._reconcile_running`'s own #1870 branch
    already apply, because an absent LOCAL tmux session proves nothing
    about a session another machine launched — AND no live tmux session
    (*live_sessions*, the same local read :func:`collect_rows` already
    takes) AND no non-terminal work-like assignment on the board
    (``facts_of(entry.key).active_work`` — :attr:`coord.drive_queue.
    IssueFacts.active_work`, the one existing "is there live work in
    flight" answer, never re-derived here) — the quadraui#2038 shape: a row
    the queue still calls ``running`` whose real work already finished (by
    hand or otherwise) with nobody telling the queue.

    ``running``, live-but-idle (#3918): gated on the SAME ``no non-terminal
    work-like assignment on the board`` check the dead-leg shape above
    uses — the issue's own condition names a `running` row with "nothing
    active", and an idle nudge alone must never override a live,
    non-terminal assignment the board still has recorded for this row
    (the ordinary "making real progress" case). Past that guard: the
    session IS alive (so the dead-leg check above never matches), but
    *stall_nudge_of* — a thin wrapper over
    :func:`coord.notifier.store.nudge_for`, the SAME persisted record the
    notifier's own stall-survived-its-nudge condition reads, filtered
    through :func:`_fresh_stall_nudge` so a record from an earlier
    session (predating this row's own ``launched_at``) or one that has
    simply outlived :data:`coord.notifier.store.NUDGE_TTL_SECS` is never
    read as describing the CURRENT session — reports a ``stalled_for``
    duration for this row's ``(repo, issue)``. `coord.drive.Driver._loop`
    publishes that record every time its own ``--stall``-driven nudge
    fires (#1593), and clears it the instant the board fingerprint it
    describes moves — so a record present here means the OWNING drive
    session itself has observed no pipeline state change for that long,
    not a guess this function makes from session liveness alone. A
    session being alive proves the TMUX PROCESS is up; it says nothing
    about whether the pipeline inside it is moving (quadraui#2160: test
    passed, then the pane printed `!! no state change in 20m … 40m … 161m
    (nothing active)` for over two hours with the doctor never writing a
    row for it, because the dead-leg check above — the only `running`
    check that existed — stops at "the session is alive").
    *_no_progress_age_seconds* reads the SAME record (passed down by the
    caller) rather than this function's own ``launched_at``-based age for
    this one shape, since "idle since when" is this record's own
    ``stalled_for``, not how long ago the session happened to launch.

    ``blocked``/``parked``: always a candidate — unlike the other shapes
    this one needs no extra evidence to be WORTH a fresh look, since
    sitting blocked already means nothing is progressing; the N-minute
    grace window (applied by the caller) is what keeps a merely-just-blocked
    row out, not this predicate.

    ``waiting``: every ``after=`` pre-req is landed, decided per-dep by
    :func:`_dep_landed` (#3936) with the SAME ordering and the SAME two
    functions :func:`coord.drive_queue._resolve_prereqs` uses for the real
    tick's own ``after=`` resolution (#2096: one question, one answer) —
    every board-level positive signal checked FIRST (:attr:`coord.
    drive_queue.IssueFacts.landed`, OR ``already_done and not reopened``
    (#3931), OR the dep's OWN drive-queue row already reading
    :data:`coord.drive_queue.STATE_DONE_LIKE` in *dep_states* — like
    `_resolve_prereqs` itself (#2715), since the ``issues`` cache backing
    ``landed`` can run minutes behind a merge the queue performed itself),
    and only once none of those fire does a live :class:`~coord.
    entry_truth.EntryTruth` from *prereq_truth_of* get a say, via
    :func:`coord.drive_queue._truth_is_done` — so a pre-req the queue
    itself already confirmed `done` this tick, or whose cached `landed`
    fact already reads `True`, is never shadowed by a live truth read
    whose OWN probe happens to fail against that same pre-req. A dep with
    no live truth supplied, or whose truth has nothing decisive to say
    (:data:`~coord.entry_truth.NEXT_ACTION_UNKNOWN`, or an inconclusive
    probe-failure :data:`~coord.entry_truth.NEXT_ACTION_ESCALATE` — see
    :attr:`~coord.entry_truth.EntryTruth.escalate_probe_failure` and
    :func:`coord.drive_queue._truth_is_done`'s own docstring), simply
    reads as not landed by this check — AND the repo has room under its
    own ceiling right now, per *running_counts* (the scheduler's own
    occupancy verdict) — AND the FLEET has room too, per *fleet_occupied*
    against *fleet_ceiling*. Both capacity answers come from the same
    ``ConcurrencyReport`` :func:`_resolve_no_progress_concurrency` resolves,
    the one the real tick's own ``plan_tick`` enforces at both levels: a
    `waiting` row at `repo` capacity and one at the FLEET's own
    ``--max-parallel`` ceiling are the identical "queue working as
    intended" shape, just at different ceilings — ``plan_tick``'s own
    global-capacity early return only refreshes a `waiting` row's prereq
    text (never writes a capacity reason into it), so a row deferred there
    is just as easy to misread as `cause=unknown` without this check as the
    repo-level one was. A ``waiting`` row failing any of the three checks
    is correctly explained already (still waiting on a dep, or waiting its
    turn for capacity at either level) — this only flags the quadraui#2047
    shape, a row the scheduler should have launched by now and, for
    whatever reason, did not.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_BLOCKED,
        STATE_DONE_LIKE,
        STATE_PARKED,
        STATE_RUNNING,
        STATE_WAITING,
    )

    if entry.state == STATE_RUNNING:
        if queue_diagnose.is_foreign_launch(entry, local_host):
            return None
        if facts_of(entry.key).active_work:
            return None
        if entry.session_name and entry.session_name in live_sessions:
            from coord.notifier.store import NUDGE_TTL_SECS  # noqa: PLC0415

            nudge = _fresh_stall_nudge(
                stall_nudge_of(entry.repo, entry.issue),
                now=now,
                launched_at=entry.launched_at,
                ttl_seconds=NUDGE_TTL_SECS,
            )
            if nudge is not None and nudge.get("stalled_for") is not None:
                return _NO_PROGRESS_RUNNING_IDLE
            return None
        return _NO_PROGRESS_RUNNING_DEAD
    if entry.state in (STATE_BLOCKED, STATE_PARKED):
        return _NO_PROGRESS_BLOCKED
    if entry.state == STATE_WAITING:
        from coord.drive_queue import _truth_is_done  # noqa: PLC0415

        def _dep_landed(dep: str) -> bool:
            facts = facts_of(dep)
            if facts.landed or (facts.already_done and not facts.reopened):
                return True
            if dep_states.get(dep) in STATE_DONE_LIKE:
                return True
            return _truth_is_done(prereq_truth_of(dep))

        if not all(_dep_landed(dep) for dep in entry.after):
            return None
        ceiling = repo_ceiling(entry.repo)
        if ceiling > 0 and running_counts.get(entry.repo, 0) >= ceiling:
            return None
        if fleet_ceiling > 0 and fleet_occupied >= fleet_ceiling:
            return None
        return _NO_PROGRESS_WAITING_READY
    return None


def _no_progress_age_seconds(
    entry: Any, *, now: float, stall_nudge: Mapping[str, Any] | None = None,
) -> float | None:
    """How long *entry* has sat in its current shape, or ``None`` if unknown.

    ``running``/live-but-idle (#3918): when *stall_nudge* is given (the
    SAME record :func:`_no_progress_shape` consulted to mint
    :data:`_NO_PROGRESS_RUNNING_IDLE` for this entry), its own
    ``stalled_for`` IS the age — "idle since when" is a duration the
    drive's own stall nudge already computed, not a timestamp this
    function would have to subtract from *now* itself. ``launched_at``
    (when THIS session started) would silently understate a long-running,
    long-healthy session that only went idle recently, or overstate one
    that went idle almost immediately — neither is "how long has nothing
    changed", which is the only question this shape asks.

    ``running``, otherwise, ages off ``launched_at``; every other state
    ages off ``reason_at`` (#2133's "when was this text last true" stamp).
    ``None`` — a row predating either column, or one whose field was never
    written — is deliberately never treated as "just now" (the same rule
    :class:`coord.drive_queue.QueueEntry` documents for ``reason_at``
    itself): the caller treats an unknown age as past the grace window
    rather than silently exempting it.

    #3888 review: ``reason_at`` is re-stamped on every ``last_reason``
    write, not only on a real state change (:class:`coord.drive_queue.
    QueueEntry`'s own #2273 comment) — a ``blocked`` row whose per-tick
    re-derived reason text wiggles (a gate listing different check names,
    a shifting backoff suffix) keeps resetting this clock and can stay
    under ``no_progress_minutes`` indefinitely, the exact "moving target"
    defect #2273 already named and fixed for the RETRY backoff window by
    switching that ONE caller onto its own dedicated, write-once stamp
    (``QueueEntry.retry_backoff_at`` — never touched again until the next
    death) instead of ``reason_at``. This pass is accepted to carry the
    same risk for now rather than grow a fourth stamp: giving every
    no-progress shape its own write-once anchor the way #2273 did for
    retry backoff is a follow-up, not required for this issue's three
    shapes to stop being silently invisible.
    """
    from coord.drive_queue import STATE_RUNNING  # noqa: PLC0415

    if (
        entry.state == STATE_RUNNING
        and stall_nudge is not None
        and stall_nudge.get("stalled_for") is not None
    ):
        try:
            return max(0.0, float(stall_nudge["stalled_for"]))
        except (TypeError, ValueError):
            pass
    stamp = entry.launched_at if entry.state == STATE_RUNNING else entry.reason_at
    if stamp is None:
        return None
    return max(0.0, now - stamp)


#: #3888 review nit: unlike :func:`coord.queue_diagnose.needs_diagnosis`'s
#: per-episode budget, this pass has no cap of its own — the first sweep
#: after deploy could otherwise fan out one `gh` probe per legacy
#: `blocked`/`parked` row all at once, the exact synchronized-poll shape
#: #3536 already had to guard against elsewhere in this fleet. A row that
#: matches a shape but loses the race for this budget is still returned
#: (never silently dropped, #3888's whole point) — just as `unknown`, with
#: evidence saying so, so the NEXT sweep (which re-derives this budget from
#: scratch) gets first claim on probing it.
_NO_PROGRESS_PROBE_CAP = 25


def no_progress_rows(
    entries: Sequence[Any],
    *,
    covered_keys: Collection[str],
    live_sessions: Collection[str],
    board_view: Any,
    probe: queue_diagnose.LiveProbe,
    config,
    trigger: str = "board-doctor-sweep",
    now: float | None = None,
    local_host: str | None = None,
    systemd_flags: Mapping[str, int] | None = None,
    prereq_truth: Mapping[str, "EntryTruth"] | None = None,
) -> list[StuckRow]:
    """Classify every drive-queue row #3888 says the episode walk misses.

    *prereq_truth* (#3936) is ``{dep_key: EntryTruth}`` for whichever
    ``after=`` pre-reqs the caller already reconciled LIVE this sweep —
    threaded straight to :func:`_no_progress_shape`'s own ``waiting`` dep
    check, exactly as :func:`coord.drive_queue._resolve_prereqs` consults
    the same mapping for the real tick (#2096). ``None`` (the default)
    reproduces today's behaviour exactly: every dep falls through to the
    board/queue-state reasoning `_no_progress_shape` already had.

    :func:`collect_rows`'s episode-based walk only ever looks at keys
    `block_log` opened an episode for — exclusively `blocked`/`parked`
    transitions (:data:`coord.block_log.STALL_STATES`) — plus whatever
    :func:`merge_queue_rows` covers. A `running` row whose work finished out
    of band, one whose drive session is alive but reports no state change
    (#3918), or a `waiting` row the scheduler should have launched, carries
    none of that, so it never reached this sweep's output at all (#3875 ask
    D). This walks the FULL current *entries* instead and, for every one NOT
    already in *covered_keys* (so a row the episode walk already explained
    is never double-classified or double-alerted), asks :func:`_no_progress_
    shape` whether it matches one of the four no-progress shapes and
    :func:`_no_progress_age_seconds` whether it has sat there past
    ``config.board_doctor.no_progress_minutes`` (#2096: one threshold, read
    from one place).

    *board_view* is the same :class:`coord.drive_queue.BoardView`
    :func:`collect_rows` already builds for its own probe — its
    ``.facts(key)`` is this pass's ONLY "is this issue landed / is there
    live work" reading, and it is also handed to
    :func:`_resolve_no_progress_concurrency` to answer "is there a free
    repo slot, and a free fleet slot" with the scheduler's own verdict
    rather than a second count. *local_host* gates the `running` shape the
    same way :func:`coord.queue_diagnose.is_foreign_launch` gates every
    other liveness call in this fleet: a row launched on a different host
    is never judged dead from an absent LOCAL tmux session.

    A matching, aged-out row is diagnosed through the SAME `probe` +
    :func:`queue_diagnose.diagnose` pair every other fresh row in this
    module uses — never a second classifier — so a row that DOES still have
    live PR/CI evidence gets a real cause, and only a genuinely thin picture
    falls through to :data:`queue_diagnose.CAUSE_UNKNOWN`. Bounded by
    :data:`_NO_PROGRESS_PROBE_CAP` probes per call — see its own docstring.

    `unknown` is returned as an ordinary :class:`StuckRow`, never dropped —
    the #3888 fix for :func:`_episode_stuck_row`'s silent abstention-skip:
    `sweep`'s default `tier_of` already routes any cause with no
    :mod:`coord.board_doctor_policy` entry (`unknown` included) to the
    alert tier, so returning the row here is sufficient to make it alert;
    nothing downstream needs to special-case the cause name.

    *systemd_flags* is ``{}`` (no override known) unless the caller
    supplies the real read; :func:`collect_rows` reads the daemon host's
    installed unit (and any drop-in under its own ``.d/`` directory — see
    :func:`coord.drive_queue.read_systemd_max_parallel_flags`) once per
    sweep and passes it down here, so both the repo and the FLEET ceiling
    read the SAME override the real tick would.
    """
    stamp = _utcnow().timestamp() if now is None else now
    threshold_seconds = config.board_doctor.no_progress_minutes * 60
    facts_of = board_view.facts
    dep_states = {entry.key: entry.state for entry in entries}
    # #3918: one notifier-state read for the whole sweep (not one per
    # entry) — `coord.notifier.store.nudge_for` is a pure dict lookup once
    # the state is loaded, same posture `collect_rows`' own single
    # `live_sessions`/`systemd_flags` reads already take. Advisory: a
    # notifier whose state file is unreadable degrades to "no nudges
    # known" (every entry reads as not-idle from this signal) rather than
    # failing the whole no-progress pass — the dead-leg/blocked/waiting
    # shapes above are unaffected either way.
    from coord.notifier.store import NUDGE_TTL_SECS as _NUDGE_TTL_SECS  # noqa: PLC0415

    try:
        from coord.notifier.store import load_state as _load_notifier_state
        from coord.notifier.store import nudge_for as _nudge_for

        _notifier_state = _load_notifier_state()
    except Exception:  # noqa: BLE001 — advisory channel, see comment above
        _log.debug(
            "board-doctor: could not read notifier state for the "
            "running-idle no-progress shape this sweep", exc_info=True,
        )
        _notifier_state = None

    def stall_nudge_of(repo_name: str, issue_number: int) -> Mapping[str, Any] | None:
        if _notifier_state is None:
            return None
        return _nudge_for(_notifier_state, repo_name, issue_number)
    concurrency = _resolve_no_progress_concurrency(
        entries,
        board_view,
        config=config,
        systemd_flags=systemd_flags,
        now=stamp,
        local_host=local_host,
    )
    running_counts = concurrency.repo_occupied
    fleet_ceiling = concurrency.max_parallel.value
    fleet_occupied = concurrency.occupied

    def repo_ceiling(repo_name: str) -> int:
        resolution = concurrency.repo_resolutions.get(
            repo_name, concurrency.max_parallel_per_repo
        )
        return resolution.value

    rows: list[StuckRow] = []
    probes_spent = 0
    for entry in entries:
        if entry.key in covered_keys:
            continue
        shape = _no_progress_shape(
            entry,
            live_sessions=live_sessions,
            facts_of=facts_of,
            repo_ceiling=repo_ceiling,
            running_counts=running_counts,
            fleet_ceiling=fleet_ceiling,
            fleet_occupied=fleet_occupied,
            dep_states=dep_states,
            local_host=local_host,
            now=stamp,
            stall_nudge_of=stall_nudge_of,
            prereq_truth_of=(lambda dep: (prereq_truth or {}).get(dep)),
        )
        if shape is None:
            continue
        nudge = (
            _fresh_stall_nudge(
                stall_nudge_of(entry.repo, entry.issue),
                now=stamp,
                launched_at=entry.launched_at,
                ttl_seconds=_NUDGE_TTL_SECS,
            )
            if shape == _NO_PROGRESS_RUNNING_IDLE
            else None
        )
        age = _no_progress_age_seconds(entry, now=stamp, stall_nudge=nudge)
        if age is not None and age < threshold_seconds:
            continue

        # #3888 review nit: an episode can exist for the `blocked`/`parked`
        # shape and still have been dropped by `_episode_stuck_row` (its
        # stored cause is still `CAUSE_UNKNOWN` — budget-exhausted or never
        # diagnosed); the other shapes genuinely carry no episode at all.
        # Phrasing this one sentence per shape keeps the alert from
        # pointing an operator at "no episode exists" when one does, just
        # an unresolved one.
        if shape == _NO_PROGRESS_BLOCKED:
            coverage_note = (
                "board_doctor: any block_log episode for this entry was "
                "dropped (its stored cause is still unresolved) or none "
                "was ever opened, and no merge-queue row covers it either"
            )
        elif shape == _NO_PROGRESS_RUNNING_IDLE:
            coverage_note = (
                "board_doctor: the drive session is alive but its own "
                f"stall nudge reports no pipeline state change for "
                f"{(nudge or {}).get('stalled_for', None) / 60.0:g}m "
                "(coord.notifier.store nudge record) — a live session "
                "alone is not evidence of progress"
            )
        else:
            coverage_note = (
                "board_doctor: no block_log episode or merge-queue row "
                "covers this entry"
            )

        if probes_spent >= _NO_PROGRESS_PROBE_CAP:
            cause, confidence, extra_evidence = (
                queue_diagnose.CAUSE_UNKNOWN,
                queue_diagnose.CONFIDENCE_NONE,
                (
                    f"board_doctor: this sweep's no-progress probe budget "
                    f"({_NO_PROGRESS_PROBE_CAP}) is spent — unprobed this "
                    "round, re-checked next sweep",
                ),
            )
        else:
            probes_spent += 1
            try:
                live = probe.probe(entry)
            except Exception:  # noqa: BLE001 — a probe failure must never crash the sweep
                _log.debug(
                    "board-doctor: no-progress probe failed for %s", entry.key, exc_info=True
                )
                live = None

            if live is not None:
                diagnosis = queue_diagnose.diagnose(entry, live, trigger=trigger)
                cause, confidence, extra_evidence = (
                    diagnosis.cause,
                    diagnosis.confidence,
                    diagnosis.evidence,
                )
            else:
                cause, confidence, extra_evidence = (
                    queue_diagnose.CAUSE_UNKNOWN,
                    queue_diagnose.CONFIDENCE_NONE,
                    (),
                )

        # For the `waiting-ready` shape specifically, name the exact
        # capacity numbers THIS sweep read — at BOTH levels the scheduler
        # gates on (repo ceiling and fleet-wide ceiling), each paired with
        # its resolved provenance (coordinator.yml vs. a systemd override)
        # — so a human checking an alert against the tick's own
        # `repo ... at its limit (N/M)` deferral text, or its global
        # early-return, can tell at a glance whether the two numbers
        # actually agree or this sweep read stale/incomplete evidence.
        # Every other shape has no capacity question to answer, so this is
        # never added for them.
        capacity_note = ""
        if shape == _NO_PROGRESS_WAITING_READY:
            repo_resolution = concurrency.repo_resolutions.get(
                entry.repo, concurrency.max_parallel_per_repo
            )
            fleet_resolution = concurrency.max_parallel
            capacity_note = (
                f"; repo capacity this sweep read: "
                f"{running_counts.get(entry.repo, 0)}/"
                f"{_render_ceiling(repo_resolution)} occupied "
                f"({repo_resolution.source}); fleet capacity this sweep "
                f"read: {fleet_occupied}/{_render_ceiling(fleet_resolution)} "
                f"occupied ({fleet_resolution.source})"
            )
        evidence = extra_evidence + (
            f"{coverage_note}, and it has made no progress for over "
            f"{config.board_doctor.no_progress_minutes}m ({shape}, "
            f"queue-state={entry.state}); last queue reason: "
            f"{entry.last_reason or '(none)'}{capacity_note}",
        )
        rows.append(
            StuckRow(
                queue="drive-queue",
                key=entry.key,
                state=entry.state,
                cause=cause,
                confidence=confidence,
                evidence=evidence,
                fresh=True,
            )
        )
    return rows


def collect_rows(
    *,
    config,
    trigger: str = "board-doctor-sweep",
    merge_pending_stale_after_seconds: float | None = None,
    test_failure_evidence: Mapping[str, tuple[str, ...]] | None = None,
    baseline_red_failing_tests: Mapping[str, tuple[str, ...]] | None = None,
    test_failure_triage_bucket: Mapping[str, str] | None = None,
    resolve_test_failure_evidence: bool = False,
    work_test_state_for_smoke_timeout: Mapping[str, str | None] | None = None,
    work_test_reason_for_smoke_timeout: Mapping[str, str | None] | None = None,
    pr_ci_green_for_smoke_timeout: Mapping[str, bool] | None = None,
    resolve_smoke_timeout_green_evidence: bool = False,
    dry_run: bool = False,
) -> list[StuckRow]:
    """The impure production walk over both queues (#3758). Thin wrapper
    over :func:`_collect_rows_with_board` for every caller that only wants
    the rows — :func:`run_sweep` wants the :class:`Board` this walk
    already built too, so it unpacks both instead of paying for a second
    :func:`coord.state.build_board` read of its own.

    *test_failure_evidence*/*baseline_red_failing_tests*/
    *test_failure_triage_bucket* (#4210) forward, unchanged, to
    :func:`_reclassify_test_failed` — see its own docstring. A caller that
    does not pass them AND does not pass *resolve_test_failure_evidence*
    gets exactly the pre-#4210 classification, since each defaults to
    ``None``. *resolve_test_failure_evidence*, when ``True`` and all three
    mappings above are still ``None``, has :func:`_collect_rows_with_board`
    resolve them itself from the board this walk already builds — see
    :func:`_resolve_test_failure_evidence`. :func:`run_sweep` is the one
    caller that passes it.

    *work_test_state_for_smoke_timeout*/*work_test_reason_for_smoke_timeout*/
    *pr_ci_green_for_smoke_timeout*/*resolve_smoke_timeout_green_evidence*
    (#4301) are the identical shape for :func:`_reclassify_smoke_timeout_
    green` — see :func:`_resolve_smoke_timeout_green_evidence`.

    *dry_run* (#4510) forwards to :func:`coord.board_doctor_policy.
    base_workflow_cancelled_only_rerun`, the one live-mutating step this
    otherwise read-only walk takes — every other classification here is a
    board/`gh`-read, never a write, so this is the only knob the walk
    itself needs to stay a true no-op under ``--dry-run``.
    """
    rows, _board = _collect_rows_with_board(
        config=config,
        trigger=trigger,
        merge_pending_stale_after_seconds=merge_pending_stale_after_seconds,
        test_failure_evidence=test_failure_evidence,
        baseline_red_failing_tests=baseline_red_failing_tests,
        test_failure_triage_bucket=test_failure_triage_bucket,
        resolve_test_failure_evidence=resolve_test_failure_evidence,
        work_test_state_for_smoke_timeout=work_test_state_for_smoke_timeout,
        work_test_reason_for_smoke_timeout=work_test_reason_for_smoke_timeout,
        pr_ci_green_for_smoke_timeout=pr_ci_green_for_smoke_timeout,
        resolve_smoke_timeout_green_evidence=resolve_smoke_timeout_green_evidence,
        dry_run=dry_run,
    )
    return rows


#: #4561: matches the one evidence shape `coord.queue_diagnose._rule_
#: integration_red`/`_rule_ci_red` ever write — ``"gh pr checks: failing —
#: NAME[, NAME...][ — ...]"`` — so a row's own failing-check text can be
#: compared against a live base-CI read without a second, independently
#: plumbed channel. Capped at 3 names the same way the rule itself caps
#: what it writes (``sorted(...)[:3]``), so this can under-name a row with
#: more than 3 failing checks but never invent one that was never
#: actually failing.
_INTEGRATION_RED_EVIDENCE_RE = re.compile(r"^gh pr checks: failing — ([^—]+)")


def _integration_red_failing_check_text(row: StuckRow) -> str | None:
    """The raw ``NAME[, NAME...]`` text a
    :data:`queue_diagnose.CAUSE_INTEGRATION_RED`/
    :data:`queue_diagnose.CAUSE_CI_RED` row's own evidence names (#4561) —
    ``None`` when no evidence line matches (never raises, never guesses).

    Deliberately NOT split on ``","`` into a set of names: the writer
    (`queue_diagnose._rule_integration_red`/`_rule_ci_red`) joins the
    names with ``", "``, and a real check name can itself contain a
    comma (quadraui's macOS job is literally ``macos (build, test,
    clippy)``) — splitting on the same separator used to join would
    shred that one name into three fragments that then fail to match
    the base's own (unsplit) job name at all, flipping a genuine match
    into a false "not explained by the base". Returning the raw text
    and matching each base job name as a substring of it (see
    `_integration_red_row_explained_by_base`) avoids re-parsing an
    ambiguous join.
    """
    for line in row.evidence:
        match = _INTEGRATION_RED_EVIDENCE_RE.match(line)
        if match is not None:
            return match.group(1)
    return None


def _integration_red_row_explained_by_base(
    row: StuckRow, base_names: frozenset[str],
) -> bool:
    """Is *row*'s own ``gh pr checks: failing`` evidence explained by
    *base_names* — the base's CURRENT live-red job names (#4561) — i.e.
    does at least one of them appear in the row's own failing-check
    text? Matched as a plain substring, never a comma-split set
    intersection (see `_integration_red_failing_check_text`'s
    docstring): a base job name that itself contains a comma (e.g.
    ``macos (build, test, clippy)``) still matches whole, instead of
    being compared against three shredded fragments of the row's own
    text.

    Fails CLOSED (``True`` — "explained", suppression holds) when the
    row has no parseable evidence at all, exactly as before #4561: "no
    evidence" must never be read as "confirmed different job".
    """
    row_text = _integration_red_failing_check_text(row)
    if not row_text:
        return True
    return any(name in row_text for name in base_names)


#: #4561: stamped onto a row's evidence by `_suppress_if_blocked` ONLY when
#: this sweep's OWN live base-CI read (:func:`coord.board_doctor_policy.
#: current_base_ci_verdict`) confirms the repo's baseline-red streak is
#: STILL accurate right now — never onto a row suppressed for an
#: unrelated, transient reason (a ceiling-pending/base-sync-fix dispatch
#: confirmation, an in-flight fold). `sweep`'s own suppressed-row branch
#: reads this prefix back to decide whether THIS row is a #4561
#: escalation candidate at all: its absence means "no fresh live evidence
#: this sweep, fall back to the #3761 pre-#4561 contract" (frozen
#: counter, never escalates) — never a behavior change for a suppression
#: shape #4561 was never about.
_BASE_RED_RUN_EVIDENCE_PREFIX = "base_red_run: "


def _collect_rows_with_board(
    *,
    config,
    trigger: str = "board-doctor-sweep",
    merge_pending_stale_after_seconds: float | None = None,
    test_failure_evidence: Mapping[str, tuple[str, ...]] | None = None,
    baseline_red_failing_tests: Mapping[str, tuple[str, ...]] | None = None,
    test_failure_triage_bucket: Mapping[str, str] | None = None,
    resolve_test_failure_evidence: bool = False,
    work_test_state_for_smoke_timeout: Mapping[str, str | None] | None = None,
    work_test_reason_for_smoke_timeout: Mapping[str, str | None] | None = None,
    pr_ci_green_for_smoke_timeout: Mapping[str, bool] | None = None,
    resolve_smoke_timeout_green_evidence: bool = False,
    dry_run: bool = False,
) -> tuple[list[StuckRow], Board]:
    """The impure production walk over both queues (#3758).

    Drive-queue: mirrors ``coord drive-queue diagnose``'s own wiring
    (:mod:`coord.commands.drive_queue`'s ``drive_queue_diagnose``) exactly —
    same ``block_log`` open-episode read, same ``GhLiveProbe`` construction
    — rather than a second, independently-built read of the same queue
    (#2096). Merge-queue: :func:`merge_queue_rows`, no `gh` needed.

    Every OPEN episode becomes a row, never only the subset
    :func:`coord.queue_diagnose.needs_diagnosis` would still re-probe:
    episodes that need fresh diagnosis go through `run_pass` as before;
    episodes whose cause Phase 1 already concluded are reconstructed
    directly via :func:`_episode_stuck_row`, so a cause this sweep already
    knows never becomes permanently invisible just because it is settled
    (#3758) — that would invert the point of a sweep that is supposed to
    ACT on settled causes. Within that settled set, one whose drive-queue
    row is also blocked on the #2972 fix-round ceiling gets one more live
    probe via :func:`_refresh_ceiling_blocked_settled_rows` first (#3777)
    — the one case a stale settled cause (e.g. a merge-conflict diagnosis
    recorded before the PR actually merged) would otherwise park forever,
    since nothing else ever re-probes a concluded episode.

    #3888 adds a THIRD pass, BEFORE the two reclassifiers below rather than
    after them (review fix): :func:`no_progress_rows` walks every current
    *entries* row, including ones neither the episode walk nor
    :func:`merge_queue_rows` ever looked at (a `running` row with no
    episode at all, a `waiting` row with nothing blocking it), and flags
    any that have sat with no progress past ``no_progress_minutes`` —
    classified through the same probe, or `unknown` when nothing fits, but
    never silently dropped. Running it first means a no-progress row that
    happens to diagnose to `nothing-blocking` or a checks-stale-race shape
    gets exactly the same second look an episode-sourced row does — one row
    shape, one answer, instead of two depending on which pass found it
    first. ``covered_keys`` is taken from the FULL row list built so far
    (both queues, not just drive-queue — :func:`merge_queue_rows` already
    covers a drive-queue dependent's merge the moment it enters that
    queue), so a row already explained by either walk is never
    double-classified or double-alerted.

    Deferred imports, same reason ``drive_queue_diagnose`` defers them: this
    module is imported by the CLI's thin registration layer, and these
    pull in `gh`-touching modules this harness's own tests must not need.

    *merge_pending_stale_after_seconds* (#4027) is forwarded, unchanged, as
    both :func:`merge_queue_rows`'s and :func:`_reclassify_merge_never_
    attempted`'s own *stale_after_seconds* override — ``None`` (every
    caller except :func:`run_sweep`'s ``mechanical_causes``-filtered one)
    keeps today's :data:`MERGE_PENDING_STALE_AFTER_SECONDS` floor.

    *resolve_test_failure_evidence* (#4210): when ``True`` and the caller
    passed none of *test_failure_evidence*/*baseline_red_failing_tests*/
    *test_failure_triage_bucket* explicitly, this function resolves all
    three itself from *board* (built below) via
    :func:`_resolve_test_failure_evidence`, right before the
    :func:`_reclassify_test_failed` call near the bottom — no second
    :func:`coord.state.build_board` read, since *board* already exists by
    then. Defaults ``False`` so every existing caller (including every
    test that calls this function or :func:`collect_rows` directly) keeps
    the exact pre-#4210 no-op.
    """
    from coord import block_log  # noqa: PLC0415
    from coord.commands.drive_queue import (  # noqa: PLC0415
        _fetch_board_view_with_retry,
        _local_host_id,
    )
    from coord.drive import list_drive_sessions  # noqa: PLC0415
    from coord.drive_queue import (  # noqa: PLC0415
        entries_from_rows,
        read_systemd_max_parallel_flags,
    )
    from coord.health.aggregate import local_fleet_health_block  # noqa: PLC0415
    from coord.merge_queue import load_queue as load_merge_queue  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        baseline_red_merge_blocked,
        baseline_red_streaks,
        build_board,
        list_drive_queue,
    )

    episodes = [
        ep for ep in block_log.episodes(block_log.read_events()) if not ep.get("resolved")
    ]
    fresh_episodes = [ep for ep in episodes if queue_diagnose.needs_diagnosis(ep)]
    settled_episodes = [ep for ep in episodes if not queue_diagnose.needs_diagnosis(ep)]

    entries = entries_from_rows(list_drive_queue())
    entries_by_key = {e.key: e for e in entries}
    fleet_health = local_fleet_health_block([m.name for m in config.machines])
    live_sessions = frozenset(
        str(row["session_name"])
        for row in list_drive_sessions()
        if row.get("session_name")
    )
    board = build_board()
    local_host = _local_host_id()
    # Read once per sweep, same posture as `local_host` above — the
    # no-progress pass's repo and fleet ceilings must read the SAME
    # systemd-unit override (main unit or drop-in; if any) the real tick
    # enforces, not a second, independent read that could land on a
    # different mtime mid-sweep.
    systemd_flags = read_systemd_max_parallel_flags()
    probe = queue_diagnose.GhLiveProbe(
        config=config,
        board=board,
        fleet_health=fleet_health,
        live_sessions=live_sessions,
        local_host=local_host,
    )
    triggers = {str(ep["key"]): trigger for ep in fresh_episodes if ep.get("key")}
    diagnoses = queue_diagnose.run_pass(
        entries, fresh_episodes, probe=probe, keys=None, triggers=triggers, limit=None
    )
    refreshed_rows, settled_episodes = _refresh_ceiling_blocked_settled_rows(
        settled_episodes, entries_by_key=entries_by_key, probe=probe, trigger=trigger
    )
    # #4039: `_episode_stuck_row` rebuilds a row from `block_log`'s stored
    # diagnosis alone — it has no way to tell a row still open on the live
    # queue from one an operator (or an auto-dispatcher) has since removed,
    # because nothing here ever writes an `EVENT_RESOLVE` record back to
    # `block_log` when a row leaves the queue by any path other than the
    # queue's own resolution bookkeeping. Gate it on the SAME live
    # `entries_by_key` read `run_pass` already uses to drop a diagnosed-
    # episode-with-no-live-row (`queue_diagnose.run_pass`'s own "left the
    # queue" branch) and `_refresh_ceiling_blocked_settled_rows` above
    # already uses for its own ceiling check — one live-presence check,
    # not three independent ones that could disagree. Without this, a
    # removed row's episode never sees `resolved` and keeps producing the
    # exact same `StuckRow` every sweep, so `sweep`'s `clear_absent_rows`
    # never observes it absent and its convergence counter/alert back-off
    # runs forever against a row that no longer exists.
    live_settled_episodes = [
        ep for ep in settled_episodes if str(ep.get("key") or "") in entries_by_key
    ]
    # #4303: computed BEFORE `drive_queue_rows(diagnoses)` and the episode
    # rebuild below so a key with a live leg stuck on an unreachable host
    # reports its real cause (`CAUSE_HOST_UNREACHABLE`) instead of the
    # ordinary `test-stale`/`review-stale` cause `queue_diagnose.run_pass`
    # (or a `block_log` episode it previously wrote) would otherwise
    # assign it — the restage those two causes drive is exactly the
    # behaviour that made the #4303 incident worse (same dead host, every
    # time).
    host_unreachable = host_unreachable_rows(board)
    host_unreachable_keys = frozenset(row.key for row in host_unreachable)

    def _not_stale_restage_on_unreachable_host(row: StuckRow) -> bool:
        return not (
            row.key in host_unreachable_keys
            and row.cause in (queue_diagnose.CAUSE_TEST_STALE, queue_diagnose.CAUSE_REVIEW_STALE)
        )

    rows = [row for row in drive_queue_rows(diagnoses) if _not_stale_restage_on_unreachable_host(row)]
    rows.extend(host_unreachable)
    rows.extend(refreshed_rows)
    rows.extend(
        row
        for ep in live_settled_episodes
        if (row := _episode_stuck_row(ep, entries_by_key=entries_by_key)) is not None
        and _not_stale_restage_on_unreachable_host(row)
    )
    merge_entries = load_merge_queue()
    rows.extend(
        merge_queue_rows(
            merge_entries, stale_after_seconds=merge_pending_stale_after_seconds,
        )
    )

    # #3888/#4430: build the live board view BEFORE the `merged-partial`
    # pass below (moved up from its pre-#4430 spot just ahead of
    # `no_progress_rows`, which still reuses this same read — never a
    # second `GET /board` round trip for the same sweep) so
    # :func:`_done_rows_live_as_merged_partial` has it on hand too. A read
    # failure here is advisory-only (the same posture
    # `_fetch_board_view_with_retry`'s own docstring documents for its
    # *leg_counts* read): both passes below degrade gracefully when this is
    # `None` rather than take the rest of the sweep down with them.
    board_view: Any = None
    try:
        board_view = _fetch_board_view_with_retry()
    except Exception:  # noqa: BLE001 — see comment above
        _log.warning(
            "board-doctor: could not build a board view this round — "
            "skipping the done-row merged-partial self-heal (#4430) and the "
            "no-progress sweep, episode/merge-queue coverage is unaffected",
            exc_info=True,
        )

    # #3945: a `merged-partial` row carries no open `block_log` episode (it
    # is terminal/done-like, never `blocked`/`parked`) and no merge-queue
    # entry, so neither walk above ever sees it — same "otherwise invisible
    # to this sweep" gap `stranded_prereq_rows` closes for its own shape.
    # `covered_keys` guards the same way every other additive pass here
    # does, though in practice a merged-partial row never collides with an
    # episode/merge-queue cause.
    #
    # #4430: a row the board already knows is really `merged-partial` but
    # whose drive-queue record is still mis-tagged `done` (the #3863 race,
    # or any cause predating that fix) is otherwise invisible to THIS
    # pass too, forever, until an independent `coord drive-queue tick` run
    # happens to self-heal it first — `_done_rows_live_as_merged_partial`
    # re-derives it here, the same way, so the sweep itself never depends
    # on that other process having run.
    healed_done_entries = (
        _done_rows_live_as_merged_partial(entries, board_view)
        if board_view is not None
        else []
    )
    covered_keys = frozenset(row.key for row in rows)
    rows.extend(
        row
        for row in merged_partial_rows([*entries, *healed_done_entries])
        if row.key not in covered_keys
    )

    # #4038: belt-and-braces alongside `_reclassify_branch_merged_guard`
    # above — a row whose `blocked` transition never opened a `block_log`
    # episode at all (or whose episode was marked resolved while the row
    # itself stayed blocked) never reaches the reclassifier, since that
    # pass only relabels a row the episode walk already produced. This
    # catches exactly that orphan, the same way `merged_partial_rows`
    # above catches its own orphan shape.
    covered_keys = frozenset(row.key for row in rows)
    rows.extend(
        row for row in branch_merged_guard_rows(entries) if row.key not in covered_keys
    )

    # #3888: the episode/merge-queue walk above only ever covers a
    # `blocked`/`parked` transition or a merge-queue row — this is the
    # three-shape sweep over the whole queue that catches everything else.
    # This pass is additive on top of an already-complete sweep, so a
    # missing *board_view* (see above) must never take the rest of the
    # sweep down with it. Run BEFORE the reclassifiers below (review fix)
    # so a no-progress row gets the same second look any other fresh row
    # does.
    #
    # #3901: also the ONE `BoardView` :func:`_reclassify_after_prereqs_
    # landed` reuses for its own `.facts(dep).landed` reads below.
    if board_view is not None:
        covered_keys = frozenset(row.key for row in rows)
        rows.extend(
            no_progress_rows(
                entries,
                covered_keys=covered_keys,
                live_sessions=live_sessions,
                board_view=board_view,
                probe=probe,
                config=config,
                trigger=trigger,
                local_host=local_host,
                systemd_flags=systemd_flags,
            )
        )

    rows = _reclassify_ceiling_blocked(rows)
    rows = _reclassify_checks_stale_race(rows, config=config)
    rows = _reclassify_merge_attempts_exhausted(rows, config=config)
    rows = _reclassify_merge_gate_disagreement(rows, entries_by_key)
    rows = _reclassify_stale_latch(rows, merge_entries, board=board, config=config)
    rows = _reclassify_size_triage_proceeded(rows, entries_by_key)
    rows = _reclassify_after_prereqs_landed(
        rows, entries_by_key, board=board, board_view=board_view,
    )
    rows = _reclassify_blocked_on_prereq(rows, entries_by_key)
    rows = _reclassify_resume_cap_stale(rows, entries_by_key)
    rows = _reclassify_branch_merged_guard(rows, entries_by_key)
    rows = _confirm_merge_pending_stuck(rows, merge_entries, board=board, config=config)
    rows = _reclassify_merge_never_attempted(
        rows, merge_entries, board=board, config=config,
        stale_after_seconds=merge_pending_stale_after_seconds,
    )
    rows = _reclassify_no_pr_in_flight(rows, board)
    rows.extend(smoke_no_verdict_rows(board))

    # #4035: a row whose Test-stage verdict names a cargo target this
    # branch's own diff deletes outright — covered_keys guards against
    # double-classifying a key `smoke_no_verdict_rows` just above (or any
    # earlier pass) already explained, same discipline as every other
    # additive pass in this function.
    covered_keys = frozenset(row.key for row in rows)
    rows.extend(
        row for row in config_drift_rows(board, config) if row.key not in covered_keys
    )

    # #4045: a row whose LIVE gates already name a dispatchable
    # `next_action` that nothing has performed — run strictly BEFORE
    # `stranded_prereq_rows` below, so `covered_keys` gives this cause
    # precedence over `CAUSE_STRANDED_PREREQ_BLOCKED` for the one row shape
    # the two can collide on (see `next_action_unperformed_rows`'s own
    # docstring): a `waiting` row whose stored "waiting on X (open, not
    # queued)" text is stale because every named pre-req has since landed,
    # while this row's OWN gates read a live, dispatchable `next_action`.
    covered_keys = frozenset(row.key for row in rows)

    def _next_action_truth_of(entry: Any) -> "EntryTruth | None":
        from coord import github_ops  # noqa: PLC0415

        return queue_diagnose.live_entry_truth(
            entry, board, config, gh_ops=github_ops,
        )

    _escalate_truth_cache: dict[str, "EntryTruth | None"] = {}
    rows.extend(
        next_action_unperformed_rows(
            entries,
            covered_keys=covered_keys,
            truth_of=_next_action_truth_of,
            board_view=board_view,
            truth_cache=_escalate_truth_cache,
        )
    )

    # #4351: a row whose live gates confirm review+test+other-gates already
    # satisfied, yet the branch's own PR was confirmed CLOSED without
    # merging — reuses `_escalate_truth_cache` the pass above just
    # populated, so this spends zero additional `gh` probes of its own.
    covered_keys = frozenset(row.key for row in rows)
    rows.extend(
        escalate_pr_closed_rows(
            entries, covered_keys=covered_keys, truth_cache=_escalate_truth_cache,
        )
    )

    # A row an EARLIER pass (the episode walk, `merge_queue_rows`, or
    # `no_progress_rows`) already claimed and labelled the coarser
    # `queue_diagnose.CAUSE_PR_CLOSED` before `next_action_unperformed_
    # rows`/`escalate_pr_closed_rows` above ever got a look at it still
    # deserves the sharper cause once its live gates confirm it. Runs
    # over the FULL row list built so far (not gated by `covered_keys` —
    # it only ever touches a row already wearing `CAUSE_PR_CLOSED`, so it
    # can never double-classify anything new) and spends its own small,
    # capped set of live probes, since `_escalate_truth_cache` was never
    # populated for this row shape.
    rows = _reclassify_pr_closed_rows(rows, entries_by_key, truth_of=_next_action_truth_of)

    # #3944: a `waiting` row stranded on an open, unqueued `after=` pre-req
    # carries neither a `block_log` episode nor merge-queue evidence, so
    # nothing above this line ever classifies it — see
    # `stranded_prereq_rows`'s own docstring. `covered_keys` guards against
    # double-classifying a key some other pass already explained, same
    # discipline as the no-progress pass above (though in practice no
    # other pass here ever produces this exact shape).
    covered_keys = frozenset(row.key for row in rows)
    rows.extend(
        row for row in stranded_prereq_rows(entries, config=config)
        if row.key not in covered_keys
    )

    # #4210: re-derive cause from the failing Test leg's OWN evidence —
    # run LAST among the reclassifiers (every row this walk could possibly
    # have already produced, by any pass, including `next_action_
    # unperformed_rows`'s generic next-action reading just above, is
    # candidate for this override) and strictly BEFORE the blocked-streaks
    # suppression block below, so a row this call reclassifies to
    # `CAUSE_TEST_FAILED`/`CAUSE_TEST_FAILED_AT_CEILING` is already wearing
    # its real cause by the time that block decides whether to withdraw
    # it. A caller that passes an explicit mapping always wins (tests); a
    # caller that passes neither an explicit mapping nor
    # `resolve_test_failure_evidence=True` gets a strict no-op — see
    # `_reclassify_test_failed`'s own docstring. `run_sweep` is the one
    # caller today that opts into live resolution via `board` (the walk
    # this function already built above), through
    # `_resolve_test_failure_evidence`.
    if (
        resolve_test_failure_evidence
        and test_failure_evidence is None
        and baseline_red_failing_tests is None
        and test_failure_triage_bucket is None
    ):
        (
            test_failure_evidence,
            baseline_red_failing_tests,
            test_failure_triage_bucket,
        ) = _resolve_test_failure_evidence(board, config)
    rows = _reclassify_test_failed(
        rows,
        failing_tests_by_key=test_failure_evidence,
        base_failing_tests_by_repo=baseline_red_failing_tests,
        triage_bucket_by_key=test_failure_triage_bucket,
    )

    # #4301: same "caller's explicit mapping always wins, else resolve
    # live from the board this walk already built" shape as #4210's own
    # `_reclassify_test_failed` wiring just above — run right after it so
    # a row `_reclassify_test_failed` already confirmed branch-specific
    # (`CAUSE_TEST_FAILED`/`CAUSE_TEST_FAILED_AT_CEILING`) is the exact
    # input :func:`_reclassify_smoke_timeout_green` checks against the
    # #4301 shape.
    if (
        resolve_smoke_timeout_green_evidence
        and work_test_state_for_smoke_timeout is None
        and work_test_reason_for_smoke_timeout is None
        and pr_ci_green_for_smoke_timeout is None
    ):
        (
            work_test_state_for_smoke_timeout,
            work_test_reason_for_smoke_timeout,
            pr_ci_green_for_smoke_timeout,
        ) = _resolve_smoke_timeout_green_evidence(board, config)
    rows = _reclassify_smoke_timeout_green(
        rows,
        work_test_state_by_key=work_test_state_for_smoke_timeout,
        work_test_reason_by_key=work_test_reason_for_smoke_timeout,
        pr_ci_green_by_key=pr_ci_green_for_smoke_timeout,
    )

    # #4269: the catch-all — every reclassifier above has already had its
    # turn to promote a `blocked`/`CAUSE_NOTHING_BLOCKING` row to a sharper,
    # independently-confirmed cause; whatever is left in that shape is
    # renamed here so this sweep never asserts "nothing blocking" about a
    # row that is plainly not progressing. Must run AFTER every other
    # reclassifier in this walk (including `_reclassify_test_failed` just
    # above), never before — each of those is itself keyed off the exact
    # `CAUSE_NOTHING_BLOCKING` string this renames.
    rows = _reclassify_blocked_never_nothing_blocking(rows)

    blocked_streaks = {
        repo_name: streak
        for repo_name, streak in baseline_red_streaks().items()
        if baseline_red_merge_blocked(repo_name)
    }
    if blocked_streaks:
        # #4510 (quadraui#4026): a cancelled-only base-branch workflow run
        # is not a red base — see `base_workflow_cancelled_only_rerun`'s
        # own docstring for the full rule (tied to the streak's own
        # evidence, every workflow checked, bounded+escalating rerun
        # budget). `True` drops the repo from `blocked_streaks` for THIS
        # sweep; *dry_run* forwards unchanged, since firing the rerun is
        # this otherwise read-only walk's one live mutation.
        from coord.board_doctor_policy import (  # noqa: PLC0415
            base_workflow_cancelled_only_rerun,
        )

        blocked_streaks = {
            repo_name: streak
            for repo_name, streak in blocked_streaks.items()
            if not base_workflow_cancelled_only_rerun(
                repo_name, config, board, dry_run=dry_run,
            )
        }
    # #4561 (quadraui#4103/PR#4161): the persisted streak only remembers a
    # PAST confirmed-red verdict — a base that recovered hours ago keeps
    # poisoning every row for its repo forever unless this sweep re-checks
    # the base's CURRENT live CI. `current_base_ci_verdict` answers that
    # fresh each sweep (never cached): a repo whose base reads
    # unconditionally green right now is dropped from `blocked_streaks`
    # entirely, the same withdrawal shape `base_workflow_cancelled_only_
    # rerun` already uses just above — a genuinely "unknown" read changes
    # nothing (fails closed, same as every other live probe in this
    # module). `base_red_job_names` carries the still-red repos' own
    # failing job names forward to `_suppress_if_blocked` below, so a row
    # whose OWN failing checks are confirmed NOT among them — a base
    # that's red on a DIFFERENT job than the one this PR is failing — is
    # "subtract, not mask"ed the identical way #4210 already does for a
    # Test-stage-confirmed failure, rather than folded into the repo-wide
    # alert on no evidence at all.
    base_red_job_names: dict[str, frozenset[str]] = {}
    base_red_head_sha: dict[str, str] = {}
    if blocked_streaks:
        from coord.board_doctor_policy import (  # noqa: PLC0415
            BASE_CI_VERDICT_GREEN,
            BASE_CI_VERDICT_RED,
            current_base_ci_verdict,
        )

        stale_green_repos: set[str] = set()
        for repo_name in blocked_streaks:
            verdict, red_names, head_sha = current_base_ci_verdict(repo_name, config)
            if verdict == BASE_CI_VERDICT_GREEN:
                stale_green_repos.add(repo_name)
            elif verdict == BASE_CI_VERDICT_RED:
                base_red_job_names[repo_name] = red_names
                if head_sha:
                    base_red_head_sha[repo_name] = head_sha
        if stale_green_repos:
            blocked_streaks = {
                repo_name: streak
                for repo_name, streak in blocked_streaks.items()
                if repo_name not in stale_green_repos
            }
    if blocked_streaks:
        # A red base poisons every row for that repo in both queues — they
        # are not individually stuck, so this withdraws them from this
        # sweep's OWN tier/dispatch decision (no C3 auto-action, no second
        # C4 alert) in favor of the single synthetic row
        # :func:`baseline_red_rows` builds. #3761 review: marking them
        # ``suppressed=True`` rather than dropping them from *rows*
        # entirely is load-bearing — :func:`sweep`'s ``clear_absent_rows``
        # walk treats anything missing from *rows* as resolved (wrong
        # here: the underlying cause is untouched, just superseded for
        # this sweep) and would wipe their convergence counters and
        # dismiss any live escalation filed against them, only for them
        # to reappear un-escalated — and re-page — the moment the base
        # flaps green. Keeping the row present (just suppressed) keeps it
        # in `sweep`'s ``touched`` set instead.
        #
        # #3761 non-blocking: this also withdraws C3 safe auto-actions
        # (e.g. a stale `CAUSE_PR_MERGED` row's cleanup) while the streak
        # holds — deliberate, since any per-row action here would be
        # against evidence this sweep no longer trusts (the base, not the
        # row, is why the queue diagnosis is unreliable right now).
        from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

        def _suppress_if_blocked(row: StuckRow) -> StuckRow:
            # #4210: "subtract, not mask" — a row `_reclassify_test_failed`
            # already confirmed has a failure genuinely its own (NOT
            # explained by the base) must not be withdrawn here just
            # because its repo also happens to be on a baseline-red
            # streak right now. Only a row this walk has NOT already
            # proven branch-specific may still be folded into the
            # repo-wide baseline-red row below.
            if row.cause in (CAUSE_TEST_FAILED, CAUSE_TEST_FAILED_AT_CEILING):
                return row
            parsed = _parse_row_key(row.key)
            if parsed is None or parsed[0] not in blocked_streaks:
                return row
            repo_name = parsed[0]
            if row.cause in (
                queue_diagnose.CAUSE_INTEGRATION_RED, queue_diagnose.CAUSE_CI_RED,
            ):
                # #4561: the SAME "subtract, not mask" rule #4210 applies
                # to a Test-stage-confirmed failure, applied here to a
                # live-CI-confirmed one — a row whose own failing checks
                # are confirmed NOT among the base's current red jobs is
                # not explained by this repo's baseline-red streak, no
                # matter how stale-persistent that streak is, and must
                # not be folded into the repo-wide alert on no evidence
                # at all. A row with no parseable failing-check names, or
                # a repo this sweep could not confirm red (`unknown`, see
                # `current_base_ci_verdict`), fails CLOSED — suppressed,
                # exactly as before #4561.
                base_names = base_red_job_names.get(repo_name)
                if base_names:
                    if not _integration_red_row_explained_by_base(row, base_names):
                        return row
                    # #4561: confirmed still red on (at least some of) the
                    # SAME job names — stamp the live base-run evidence
                    # onto the row now, while this walk still has it, so
                    # `sweep`'s own per-row suppression-escalation (if this
                    # holds past its sweep budget) can name the exact base
                    # commit it believes is red without a second live
                    # read.
                    base_sha = base_red_head_sha.get(repo_name)
                    if base_sha:
                        row = replace(
                            row,
                            evidence=row.evidence + (
                                f"{_BASE_RED_RUN_EVIDENCE_PREFIX}{repo_name}@"
                                f"{base_sha[:12]} — failing: "
                                f"{', '.join(sorted(base_names))}",
                            ),
                        )
            return replace(row, suppressed=True)

        rows = [_suppress_if_blocked(row) for row in rows]
        host_env_red_hosts = {
            repo_name: host
            for repo_name in blocked_streaks
            if (host := host_env_baseline_red_host(board, repo_name)) is not None
        }
        rows.extend(baseline_red_rows(blocked_streaks, host_env_red_hosts))

    # A live read over *entries*, cross-referenced against every row this
    # walk has classified so far — independent of where in the walk it
    # lands, since it only reads *rows*, never mutates an existing one.
    rows.extend(idle_fleet_root_rows(entries, rows, blocked_streaks=blocked_streaks))
    return rows, board


def _board_doctor_other_resolutions() -> dict[str, list[float]]:
    """``key`` -> every ``resolved_at`` timestamp this host's
    :mod:`coord.block_log` records with evidence SOMETHING OTHER THAN this
    doctor's own confirmed action resolved it (#3889, widened by review).

    Two kinds of evidence qualify, either one on its own:

    * ``human_acted=True`` — an operator ``remove``, an ``add`` that
      requeued a stalled row, or a ``coord merge --override-human-required``
      that cleared a latched entry (all three via :func:`coord.commands.
      drive_queue._record_operator_release_entry`), a logged intervention,
      or a Gate-A sign-off. All of these run through :mod:`coord.block_log`'s
      own command surface and are already flagged there.
    * ``resolution == "landed"`` — :mod:`coord.block_log`'s
      ``_LANDED_CAUSE``, which its own docstring already distinguishes from
      ``_AUTO_MERGED_CAUSE``: "the entry sat here and something ELSE
      finished it while nobody was looking" — a human's hand merge, an
      unrelated branch landing, or ``coord reconcile-merges`` — as opposed
      to the queue's OWN tick landing the merge directly. Deliberately
      excludes ``resolution == "auto_merged"``: that is the queue's own
      tick completing the merge, which is exactly the shape of "the normal
      drive loop was carrying the doctor's own dispatched leg to
      completion" that stays credited to the doctor.

    Read ONCE per sweep (:func:`sweep`'s outcome-backfill section), not
    once per pending decision — the block log can hold weeks of episodes
    and every pending decision would otherwise re-parse it. Deliberately
    reads the WHOLE log rather than filtering by a ``since`` cutoff at the
    :func:`coord.block_log.read_events` layer: an episode's own ``enter``
    record (needed to pair with its ``resolve`` and populate
    ``resolved_at``) is almost always well before any cutoff worth passing
    here, since the row was already stuck when the doctor's decision was
    recorded — filtering it away would silently drop the very resolution
    this exists to find.

    Best-effort: an unreadable block log (missing file, corrupt line) reads
    as "no evidence of human action anywhere" — this must never block a
    sweep's outcome backfill, only decide which string an outcome gets.
    """
    try:
        from coord.block_log import episodes, read_events  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return {}
    try:
        items = episodes(read_events())
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, list[float]] = {}
    for item in items:
        if not item.get("human_acted") and item.get("resolution") != "landed":
            continue
        resolved_at = item.get("resolved_at")
        if resolved_at is None:
            continue
        try:
            out.setdefault(str(item.get("key") or ""), []).append(float(resolved_at))
        except (TypeError, ValueError):
            continue
    return out


def _board_doctor_attributed_to_other(
    other_resolutions: Mapping[str, Sequence[float]],
    key: str,
    since_ts: float | None,
) -> bool:
    """Did an "other"-attributed :mod:`coord.block_log` resolution for
    *key* (see :func:`_board_doctor_other_resolutions`) land at/after
    *since_ts* (#3889)?

    *since_ts* is the PAST decision's own ``recorded_at`` — ``None`` (an
    unparseable timestamp) reads as "no evidence either way" rather than
    matching everything. This answers "did an OPERATOR action resolve the
    row" (``remove``/``add``, ``log-intervention``, a Gate-A sign-off) OR
    "did something else land it while nobody was looking" (a hand merge,
    an unrelated branch, ``coord reconcile-merges``); it cannot distinguish
    either of those from "the ordinary drive loop resolved it with no
    operator action and no landed-elsewhere evidence", so a row that
    simply retried its way out on its own, with no logged human action and
    no ``landed`` resolution, still reads as the doctor's own
    `"progressed"` credit — the one case this signal cannot see is exactly
    the one #3875's wording ("the normal drive loop moved it") also cannot
    be told apart from "the doctor's own dispatched leg is what the normal
    drive loop was carrying to completion," so crediting the doctor there
    is the defensible default rather than a gap.
    """
    if since_ts is None:
        return False
    return any(ts >= since_ts for ts in other_resolutions.get(key, ()))


def _elapsed_hours_since_decision(decision: Mapping[str, Any], moment: datetime) -> float | None:
    """Hours between *decision*'s own ``recorded_at`` and *moment* (#3907).

    ``None`` when ``recorded_at`` is missing or unparseable — the caller
    treats that as "cannot confirm the grace window has elapsed" rather
    than as zero elapsed time, so a decision with a corrupt timestamp is
    held back from grading rather than graded against a fabricated
    instant.
    """
    from coord import state  # noqa: PLC0415

    ts = state.board_doctor_decision_ts(decision)
    if ts is None:
        return None
    return (moment.timestamp() - ts) / 3600.0


def _grade_open_outcomes(
    *,
    open_outcomes: Sequence[dict],
    current_by_row: Mapping[tuple[str, str], dict],
    touched: Collection[tuple[str, str]],
    other_resolutions: Mapping[str, Sequence[float]],
    moment: datetime,
    sweep_id: str,
    grace_hours: float,
    clear_absent_rows: bool = True,
) -> None:
    """Fill in / correct the outcome for every entry in *open_outcomes* —
    #3889's still-``None`` pending decisions and #3907's already-graded-
    but-revisable ``unchanged``/``regressed`` ones — against THIS sweep's
    view of their row.

    *current_by_row* maps a row :func:`sweep` actually classified this
    pass to its live ``{"cause", "escalated"}`` snapshot; a row that was
    itself skipped this pass (``suppressed``/``investigate-deferred``) is
    in *touched* but not *current_by_row*, and gets no verdict here
    either — still present, just not freshly classified, so there is
    nothing new to grade it against yet. A row key absent from *touched*
    entirely has resolved outright: unambiguous progress regardless of
    how little time has passed, which is exactly why this branch is
    never grace-gated below.

    #3907: a decision whose own ``outcome`` is still ``None`` — being
    graded for the FIRST time — is held back until *grace_hours* have
    passed since it was recorded, UNLESS its row has already resolved
    (the ``row_key not in touched`` branch, checked first). A decision
    that already carries a verdict is never grace-gated: it is being
    RE-graded, not graded for the first time, so there is nothing left
    to protect it from — only a chance to correct it.

    *clear_absent_rows* mirrors :func:`sweep`'s own parameter of the same
    name: "absent from *touched*" only means "resolved" when *rows* was
    the FULL stuck set. A caller that passed ``clear_absent_rows=False``
    has already declared *rows* a deliberately partial view — absence
    there is "not walked this pass", not "progressed" — so with it
    ``False`` the resolved branch below is skipped entirely and a row
    absent from *touched* is left untouched, exactly as its counter is
    left untouched by the matching ``clear_absent_rows`` guard around the
    tracked-row clear loop.

    The re-grade branch (``pending.get("outcome")`` already set) only
    writes when the freshly-computed outcome actually differs from the
    stored one — mirroring :func:`backfill_board_doctor_outcomes`'s own
    guard — so a sweep that keeps finding the same verdict for an
    already-graded decision does not re-``UPDATE`` (and re-``commit``)
    every row, every pass.
    """
    from coord import state  # noqa: PLC0415

    for pending in open_outcomes:
        pending_sweep_id = pending.get("sweep_id")
        if pending_sweep_id is None or pending_sweep_id == sweep_id:
            continue
        row_key = (pending.get("queue"), pending.get("key"))

        if row_key not in touched:
            if not clear_absent_rows:
                # Partial walk: absence here says nothing about whether
                # the row actually resolved, so leave the decision open
                # rather than mass-crediting (or mass-blaming) rows this
                # pass never observed.
                continue
            # Resolved: absent from the whole stuck set this pass — "the
            # leg finished" is itself the signal here, so this is never
            # held back by the grace window below.
            attributed_to_other = _board_doctor_attributed_to_other(
                other_resolutions, row_key[1], state.board_doctor_decision_ts(pending),
            )
            state.record_board_doctor_outcome(
                pending_sweep_id, row_key[0], row_key[1],
                "progressed_by_other" if attributed_to_other else "progressed",
            )
            continue

        if pending.get("outcome") is None:
            elapsed = _elapsed_hours_since_decision(pending, moment)
            if elapsed is None or elapsed < grace_hours:
                continue

        current = current_by_row.get(row_key)
        if current is None:
            continue
        attributed_to_other = _board_doctor_attributed_to_other(
            other_resolutions, row_key[1], state.board_doctor_decision_ts(pending),
        )
        outcome = state.evaluate_board_doctor_outcome(
            pending, current, attributed_to_other=attributed_to_other,
        )
        if outcome != pending.get("outcome"):
            state.record_board_doctor_outcome(pending_sweep_id, row_key[0], row_key[1], outcome)


def backfill_board_doctor_outcomes() -> int:
    """One-shot re-grade (#3907) of every PAST ``board_doctor_log``
    decision still open for grading — #3889's ``None``-outcome pending
    ones and #3907's ``unchanged``/``regressed`` ones — against the
    doctor's own CURRENT per-row state, without waiting for a fresh
    sweep to walk past those rows again.

    Reads :func:`coord.state.board_doctor_row_state`/
    ``board_doctor_tracked_rows`` rather than re-running
    :func:`collect_rows` — those are exactly the ``{"cause", "escalated"}``
    (or absence, meaning resolved) snapshot the most recent REAL sweep
    already maintains for every row, the identical shape
    :func:`_grade_open_outcomes`'s own ``current_by_row`` builds live.
    Never grace-gated (unlike a normal sweep's first grading): this is an
    explicit, operator-invoked correction of entries that are typically
    already well past any sensible grace window — see `coord
    drive-queue doctor-log --backfill-outcomes`.

    Returns the number of entries whose outcome this call actually
    changed.
    """
    from coord import state  # noqa: PLC0415

    open_outcomes = state.pending_board_doctor_outcomes() + state.regradable_board_doctor_outcomes()
    if not open_outcomes:
        return 0
    other_resolutions = _board_doctor_other_resolutions()
    tracked = set(state.board_doctor_tracked_rows())
    changed = 0
    for pending in open_outcomes:
        pending_sweep_id = pending.get("sweep_id")
        if pending_sweep_id is None:
            continue
        row_key = (pending.get("queue"), pending.get("key"))
        current: dict | None = None
        if row_key in tracked:
            row_state = state.board_doctor_row_state(row_key[0], row_key[1]) or None
            if row_state is not None:
                current = {
                    "cause": row_state.get("cause"),
                    "escalated": bool(row_state.get("escalated")),
                }
        attributed_to_other = _board_doctor_attributed_to_other(
            other_resolutions, row_key[1], state.board_doctor_decision_ts(pending),
        )
        outcome = state.evaluate_board_doctor_outcome(
            pending, current, attributed_to_other=attributed_to_other,
        )
        if outcome != pending.get("outcome"):
            state.record_board_doctor_outcome(pending_sweep_id, row_key[0], row_key[1], outcome)
            changed += 1
    return changed


def sweep(
    rows: Sequence[StuckRow],
    *,
    tier_of: Callable[[str], str] = default_tier_of,
    auto_dispatchers: Mapping[str, Callable[[StuckRow], bool]] | None = None,
    alert_dispatcher: Callable[[StuckRow], bool | str] | None = None,
    dry_run: bool = False,
    convergence_limit: int = CONVERGENCE_LIMIT,
    sweep_id: str | None = None,
    now: Callable[[], datetime] | None = None,
    clear_absent_rows: bool = True,
    escalation_resolver: Callable[[str, str], None] | None = None,
    capacity_check: Callable[[StuckRow], bool] | None = None,
    convergence_bypass: Mapping[str, Callable[[StuckRow], bool]] | None = None,
    log_retention_days: float | None = None,
    backoff_initial_hours: float | None = None,
    backoff_cap_hours: float | None = None,
    outcome_grace_hours: float | None = None,
    counter_namespace: str | None = None,
) -> SweepReport:
    """The pure harness core: classify-already-done rows in, decisions out.

    Takes no board connection and no `gh` handle — only *rows* (already
    classified by :func:`collect_rows` or hand-built by a test) and
    dispatcher callbacks. Never mutates the board itself; the only state
    this function's non-dry-run calls write is the sweep's OWN convergence
    counters and decision log (:mod:`coord.state`'s
    ``record_board_doctor_observation`` / ``record_board_doctor_decision``),
    never a queue row or a GitHub comment — those are C3/C4's job, reached
    only through *auto_dispatchers*/*alert_dispatcher*.

    For each row:
      1. Record this sweep's observation of (queue, key, cause) — same
         cause as last sweep increments the counter; a new/changed cause
         resets it to 1 and clears any prior escalation and backoff
         clock.
      2. ``tier_of(cause)`` decides auto vs. alert.
      3. Alert tier: dispatch via *alert_dispatcher* when either not yet
         escalated for this cause, OR already escalated but
         ``state.board_doctor_alert_due`` says the exponential backoff
         window has elapsed — never forever-silent once the first alert
         fires. Marks escalated (and bumps the backoff clock) only once
         the dispatch is CONFIRMED (``alert_dispatcher`` returns truthy).
         A dispatcher that raises or returns falsy leaves ``escalated``
         unchanged so the next sweep retries, rather than silently
         treating an unconfirmed write as done; returning
         :data:`ALERT_SKIPPED` does the same while saying the dispatcher
         chose not to file, not that filing failed.
      4. Auto tier: dispatch via ``auto_dispatchers[cause]`` while under
         *convergence_limit*; at/past the limit, falls back to the SAME
         backoff-gated alert path as step 3 instead of re-dispatching the
         same auto action forever. An ``auto_dispatchers`` callable
         returns ``True`` only once its action is CONFIRMED to have done
         something (mirroring *alert_dispatcher*'s own confirmed-truthy
         contract); a falsy return — the underlying C3 handler's
         primitive reported a no-op (row already gone, nothing to
         requeue, …) — is recorded as ``action="auto-dispatch-noop"``
         rather than ``"auto-dispatch"``, so the decision log never
         claims an action happened when the queue was, in fact, left
         untouched.

    *convergence_bypass*, if given, is consulted at/past *convergence_limit*
    — BEFORE the generic alert path step 4 above falls back to — keyed by
    ``row.cause`` the same way *auto_dispatchers* is (#4291). This is for a
    dispatcher that enforces its OWN narrower cap on the SAME cause (e.g.
    a per-head-SHA CI-infra-rerun budget) and wants to deliver its own
    escalation message once that cap is spent, rather than be pre-empted
    by this module's generic ``converged-noop``/alert once the shared
    *convergence_limit* counter runs out first. A registered callable
    returning ``True`` (action becomes ``"convergence-bypass"``) is taken
    to mean the row was fully handled — rerun, or its own escalation
    already delivered — and the generic alert path is skipped entirely;
    ``False`` falls through to the ordinary alert path exactly as if no
    bypass were registered. Never called when *dry_run* (action becomes
    ``"would-convergence-bypass"`` instead, same "classify, don't dispatch"
    posture as every other tier above) or when no callable is registered
    for *row.cause*.

    *dry_run* classifies and logs but dispatches nothing and writes no
    convergence counter — a second sweep immediately after a dry run sees
    the SAME state a first sweep would, by construction.

    A row with ``suppressed=True`` (:func:`collect_rows`'s baseline-red
    fold, #3761) is counted as present — it is added to ``touched`` and
    logged with ``action="suppressed-baseline-red"`` — but skips tier
    decision, convergence counting, and both dispatch paths entirely: it
    is withdrawn from THIS sweep's own decision in favor of the single
    collapsed baseline-red row elsewhere in *rows*, not resolved, so it
    must not be treated as absent by *clear_absent_rows* below.

    "CONSECUTIVE sweeps" (the module docstring's convergence contract) is
    only true if a row that stops appearing also stops counting. *rows* is
    taken to be the FULL current stuck set *collect_rows* walked (both
    queues, every open episode) — not a partial view — so after dispatching
    every row above, any (queue, key) this call's :mod:`coord.state` still
    has a counter for but that did NOT appear in *rows* has, by definition,
    resolved or otherwise stopped being stuck: :func:`clear_absent_rows`
    (default on; *clear_absent_rows=False* opts a caller intentionally
    driving a partial row set out of it) drops its counter entirely via
    ``coord.state.clear_board_doctor_row``, so a later recurrence starts
    fresh at ``count=1, escalated=False`` instead of resuming a stale count
    or staying permanently escalation-blind. "Did not appear in *rows*" is
    decided on the real row behind each stored counter, so counters another
    caller wrote under its own *counter_namespace* are dropped on the same
    evidence as the plain one — the row genuinely left the walk — and kept
    whenever it is still stuck here.

    *escalation_resolver*, if given, is called as ``escalation_resolver
    (queue, key)`` (always the real, un-namespaced row key, once per row)
    for every row :func:`clear_absent_rows` drops — the
    counterpart to the alert path: once a row's cause has resolved (it
    stopped appearing), whatever alert was filed for it is stale and the
    resolver is expected to dismiss it. Called only on real (non-dry-run)
    sweeps, same as the clearing itself; never let a resolver's own
    failure interrupt the clear loop — that is the resolver's own
    responsibility to swallow, exactly like *alert_dispatcher* is expected
    to never raise.

    *capacity_check*, if given, is consulted BEFORE ``tier_of``/dispatch
    runs (#3770): a row for which ``capacity_check(row)`` returns ``True``
    is deferred — never dispatched this sweep, logged with
    ``action="investigate-deferred"`` (or ``"alert"`` once its own count
    reaches *convergence_limit*, see below), added to ``touched`` (so
    *clear_absent_rows* leaves it alone; it is still present, just not
    acted on this sweep). Peeking ``capacity_check(row)`` never itself
    claims a slot — only a row whose dispatch is actually CONFIRMED this
    sweep (``action == "auto-dispatch"``) does, via
    ``capacity_check.confirm_dispatch(row)`` if that method exists (see
    :class:`coord.board_doctor_policy.InvestigateCapacityGate`). That is
    what makes "bounding how many legs one sweep can fan out" true
    without ever starving a row outright: a row that is let through the
    check but turns out to be a converged-noop, an internal alert-tier
    fallback, or an in-flight no-op never holds a slot it never used, so
    the next row in *rows* — not the same row again next sweep — is the
    one that gets the freed capacity.

    #3918: a deferred row's convergence counter is NOT frozen — it bumps
    the exact same per-row counter (:func:`coord.state.
    record_board_doctor_observation`/:func:`coord.state.
    next_board_doctor_counter`) a non-deferred row's cause-observation
    bumps, "this cause observed again" meaning the same thing whether or
    not this sweep's own budget let it act on that observation. Once that
    count reaches *convergence_limit*, a deferred row escalates through
    the SAME :func:`_alert_action` path (subject to the same backoff via
    ``board_doctor_alert_due``) a non-deferred row past the limit already
    takes, instead of deferring indefinitely. Without this, a row the
    investigate tier's own budget keeps deferring sat at a permanently
    frozen ``count=0`` and could never escalate no matter how many sweeps
    it was deferred for (quadraui#2160: six consecutive hourly sweeps, all
    `investigate-deferred, count=0`).

    *log_retention_days*/*backoff_initial_hours*/*backoff_cap_hours*
    (#3889, #3875 asks B/C) default to ``None``, resolved below to
    :mod:`coord.state`'s module constants — the fleet's live
    ``coordinator.yml`` ``board_doctor:`` knobs when a caller threads them
    through (:func:`run_sweep` does, every real sweep), otherwise today's
    hardcoded defaults. *log_retention_days* governs
    :func:`coord.state.prune_board_doctor_log`, run once at the end of this
    sweep (never per-decision); the backoff hours govern
    :func:`coord.state.board_doctor_alert_due`/
    :func:`coord.state.mark_board_doctor_escalated`'s re-alert schedule.

    *counter_namespace*, when given, is folded into the convergence
    counter's storage key (never into *rows*' own ``(queue, key)`` identity
    used for ``touched``/decision-log/outcome-grading) so this call's
    observations land in a counter distinct from a plain (unnamespaced)
    call's. Without this, two callers sweeping the SAME rows at different
    cadences (:func:`run_sweep`'s hourly default call and its
    ``mechanical_causes``-filtered call, run every minute or two
    alongside it) would silently SHARE one counter — the tight-cadence
    caller would then burn *convergence_limit* in minutes instead of
    sweeps, and the slower caller would inherit that exhausted count the
    next time it ran, permanently pre-empting its own dispatch decision
    for a cause the fast pass merely saw a transient no-op on. Each
    distinct namespace gets its own independent budget against the SAME
    *convergence_limit*, so a caller meant to run 60x more often does not
    have to compensate with a 60x larger limit just to behave as if it
    were the only writer.

    ``"::"`` is reserved as that namespace separator and never appears in
    a real ``repo#issue`` row key, so a stored counter key always decodes
    back to the row it belongs to. ``clear_absent_rows`` below relies on
    that: it judges presence on the REAL row identity behind each stored
    key, so a namespaced counter is cleared when (and only when) its row
    has genuinely left this sweep's walk — never merely because a
    different call's namespace wrote it.

    *outcome_grace_hours* (#3907) defaults to ``None``, resolved below to
    :data:`coord.state.BOARD_DOCTOR_OUTCOME_GRACE_HOURS`. Outcome
    backfill (see :func:`_grade_open_outcomes`) grades BOTH #3889's
    still-``None`` pending decisions and #3907's already-graded-but-
    revisable ``unchanged``/``regressed`` ones every sweep — but a
    decision's very FIRST grading is held back until this many hours
    have passed since it was recorded, unless its row has already
    resolved outright. Without this, a row that is still stuck on the
    exact same cause the very next sweep purely because the leg its own
    ``auto-dispatch`` launched has not had time to land yet — a Rust
    work/test/review cycle routinely runs well past an hour — gets
    graded against a doctor-raised escalation that is itself an artifact
    of being graded too soon, not evidence the action failed. A decision
    already carrying a verdict is re-graded on every sweep regardless of
    this window: there is nothing left to protect it from, only a chance
    to correct it once the row finally reaches a done-like state.
    """
    moment = (now or _utcnow)()
    sweep_id = sweep_id or f"sweep-{moment.strftime('%Y%m%dT%H%M%SZ')}"
    auto_dispatchers = auto_dispatchers or {}
    rows = list(rows)
    report = SweepReport(sweep_id=sweep_id, dry_run=dry_run, rows_observed=len(rows))

    from coord import state  # noqa: PLC0415 — deferred so dry-run callers need no DB.

    backoff_initial_hours = (
        backoff_initial_hours
        if backoff_initial_hours is not None
        else state.BOARD_DOCTOR_BACKOFF_INITIAL_HOURS
    )
    backoff_cap_hours = (
        backoff_cap_hours
        if backoff_cap_hours is not None
        else state.BOARD_DOCTOR_BACKOFF_CAP_HOURS
    )
    outcome_grace_hours = (
        outcome_grace_hours
        if outcome_grace_hours is not None
        else state.BOARD_DOCTOR_OUTCOME_GRACE_HOURS
    )

    def _counter_key(key: str) -> str:
        """*key*, namespaced for the convergence counter only (never for
        ``touched``/decision-log/outcome-grading identity) — see
        *counter_namespace* above."""
        return key if counter_namespace is None else f"{key}::{counter_namespace}"

    touched: set[tuple[str, str]] = set()
    # Outcome backfill: decisions from EARLIER sweeps still open for a
    # verdict, read once up front so this sweep's own decisions below
    # never get evaluated against themselves. #3889's still-``None``
    # pending ones, plus #3907's already-graded-but-revisable
    # ``unchanged``/``regressed`` ones — a row that reaches a done-like
    # state (or moves on to a different cause) after being graded
    # negatively still deserves credit for that. Populated below as rows
    # are classified (`current_by_row`) and consumed by
    # `_grade_open_outcomes` after the main loop.
    open_outcomes = (
        state.pending_board_doctor_outcomes() + state.regradable_board_doctor_outcomes()
        if not dry_run
        else []
    )
    # #3889: evidence an operator action, a hand merge/unrelated branch
    # landing (or the ordinary drive loop, which this signal does NOT
    # distinguish from — see `_board_doctor_attributed_to_other`'s
    # docstring) moved a row BEFORE this sweep's own confirmed action could
    # have — read ONCE here rather than once per open decision, same
    # rationale as `open_outcomes` above. Empty (and never read) when
    # there is nothing open.
    other_resolutions = (
        _board_doctor_other_resolutions() if open_outcomes else {}
    )
    current_by_row: dict[tuple[str, str], dict] = {}

    def _alert_action(row: StuckRow) -> tuple[bool, str]:
        """Attempt the alert path for *row*; returns (escalated, action).

        Only a CONFIRMED dispatch (truthy return) marks the row escalated
        and persists that via `state.mark_board_doctor_escalated`. An
        exception, a falsy return or :data:`ALERT_SKIPPED` must not look
        like a successful alert: each leaves the row un-escalated so the
        next sweep gets another chance to actually deliver it.
        """
        if dry_run:
            return False, "would-alert" if alert_dispatcher is not None else "no-dispatcher"
        if alert_dispatcher is None:
            return False, "no-dispatcher"
        try:
            outcome = alert_dispatcher(row)
        except Exception:  # noqa: BLE001 — unconfirmed delivery, not a sweep crash
            return False, "alert-failed"
        if outcome == ALERT_SKIPPED:
            return False, "alert-skipped"
        if not outcome:
            return False, "alert-failed"
        state.mark_board_doctor_escalated(
            row.queue, _counter_key(row.key), now=moment,
            backoff_initial_hours=backoff_initial_hours,
            backoff_cap_hours=backoff_cap_hours,
        )
        return True, "alert"

    for row in rows:
        touched.add((row.queue, row.key))
        if row.suppressed:
            # #3761: present (so `clear_absent_rows` below leaves its
            # counter and any live escalation alone) but deliberately
            # neither tier-decided nor C2/C3-dispatched — the collapsed
            # baseline-red row elsewhere in *rows* is what alerts FOR THE
            # REPO, by default read-only (never writing/advancing this
            # row's own counter) exactly as #3761 originally shipped.
            #
            # #4561 carves out ONE narrower exception: a row
            # `_suppress_if_blocked` stamped with a
            # `_BASE_RED_RUN_EVIDENCE_PREFIX` evidence line — i.e. THIS
            # sweep's own live base-CI read confirmed the repo is still
            # genuinely red on (some of) this row's own failing checks,
            # not merely a stale persisted streak. Only that shape tracks
            # how long suppression has held on an UNCHANGED signature and
            # escalates past `BASELINE_RED_SUPPRESSION_ESCALATE_AFTER`
            # sweeps — a row suppressed for an unrelated, transient
            # reason (a ceiling-pending/base-sync-fix dispatch
            # confirmation, an in-flight fold, or a blocked_streaks fold
            # this sweep could not live-confirm) keeps the original #3761
            # contract: frozen counter, never escalates, so a live
            # escalation already earned under the row's OWN unsuppressed
            # cause stays exactly as a later sweep left it.
            base_red_marker = next(
                (e for e in row.evidence if e.startswith(_BASE_RED_RUN_EVIDENCE_PREFIX)),
                None,
            )
            if base_red_marker is None:
                prior = state.board_doctor_row_state(row.queue, _counter_key(row.key)) or {}
                action = "suppressed-baseline-red"
                count = int(prior.get("count", 0))
                escalated = bool(prior.get("escalated", False))
            else:
                # The signature is *row.cause* plus the marker's own
                # failing-names tail — deliberately NOT the base commit
                # SHA the marker also carries (still kept in the row's
                # *evidence* text, just excluded here): a base that keeps
                # moving commit-to-commit but stays red on the SAME job
                # names must keep accumulating toward the escalation
                # threshold rather than resetting to 1 on every new push.
                # "Unchanged failing-check set" (the acceptance rule)
                # falls straight out of "unchanged failing-names tail"
                # with no second channel to keep in sync, since
                # `_suppress_if_blocked` only changes that tail when the
                # base's own red job names change.
                _, _, failing_names_tail = base_red_marker.rpartition(" — failing: ")
                signature = f"{row.cause}::{failing_names_tail or base_red_marker}"
                if dry_run:
                    prior = state.board_doctor_row_state(row.queue, _counter_key(row.key)) or None
                    counter_state = state.next_board_doctor_counter(
                        prior, signature, backoff_initial_hours=backoff_initial_hours,
                    )
                else:
                    counter_state = state.record_board_doctor_observation(
                        row.queue, _counter_key(row.key), signature,
                        backoff_initial_hours=backoff_initial_hours,
                    )
                count, escalated = counter_state["count"], counter_state["escalated"]
                action = "suppressed-baseline-red"
                if count > BASELINE_RED_SUPPRESSION_ESCALATE_AFTER:
                    alert_due = not escalated or state.board_doctor_alert_due(
                        counter_state, now=moment, backoff_initial_hours=backoff_initial_hours,
                    )
                    if alert_due:
                        confirmed, _alert_action_name = _alert_action(row)
                        if confirmed:
                            escalated = True
                            action = "suppressed-baseline-red-escalated"
            decision = Decision(
                queue=row.queue,
                key=row.key,
                cause=row.cause,
                tier=tier_of(row.cause),
                action=action,
                count=count,
                escalated=escalated,
                dry_run=dry_run,
            )
            report.decisions.append(decision)
            if not dry_run:
                state.record_board_doctor_decision(
                    {
                        "sweep_id": sweep_id,
                        "queue": decision.queue,
                        "key": decision.key,
                        "cause": decision.cause,
                        "tier": decision.tier,
                        "action": decision.action,
                        "count": decision.count,
                        "escalated": decision.escalated,
                        "confidence": row.confidence,
                        "evidence": list(row.evidence),
                        "recorded_at": moment.isoformat(),
                    }
                )
            continue
        if capacity_check is not None and capacity_check(row):
            # #3770/#3918: the row's repo has no free investigate-tier slot
            # this sweep — never dispatched, same as before. But deferred no
            # longer means "frozen forever": this bumps the SAME per-row
            # convergence counter the dispatch path below bumps for a row
            # that IS let through ("this cause observed again", regardless
            # of whether capacity allowed acting on it), so a row the
            # investigate tier's own per-repo budget keeps deferring still
            # advances toward `convergence_limit` sweep over sweep — and
            # once it reaches it, escalates through the SAME `_alert_action`
            # path a non-deferred row takes past the limit, rather than
            # deferring with a permanently frozen `count=0` (quadraui#2160:
            # six consecutive hourly sweeps all logged
            # `investigate-deferred, count=0`, because nothing here ever
            # moved the counter that decides when to stop deferring and
            # page a human instead).
            if dry_run:
                prior = state.board_doctor_row_state(row.queue, _counter_key(row.key)) or None
                counter_state = state.next_board_doctor_counter(
                    prior, row.cause, backoff_initial_hours=backoff_initial_hours,
                )
            else:
                counter_state = state.record_board_doctor_observation(
                    row.queue, _counter_key(row.key), row.cause,
                    backoff_initial_hours=backoff_initial_hours,
                )
            count, escalated = counter_state["count"], counter_state["escalated"]
            action = "investigate-deferred"
            if count >= convergence_limit:
                # Escalation is the only outcome a row can reach from here:
                # unlike the non-deferred branch below (which keeps a row
                # under `convergence_limit` eligible for `auto_dispatchers`
                # on every sweep), a row that has spent its whole counter
                # being deferred for capacity never gets routed back
                # through the dispatch path even once capacity frees up —
                # it alerts instead. A capacity-starved row that would
                # otherwise self-resolve on the next free slot is traded
                # for a human seeing it sooner.
                alert_due = not escalated or state.board_doctor_alert_due(
                    counter_state, now=moment, backoff_initial_hours=backoff_initial_hours,
                )
                if alert_due:
                    escalated, action = _alert_action(row)
            current_by_row[(row.queue, row.key)] = {
                "cause": row.cause, "escalated": escalated,
            }
            decision = Decision(
                queue=row.queue,
                key=row.key,
                cause=row.cause,
                tier=tier_of(row.cause),
                action=action,
                count=count,
                escalated=escalated,
                dry_run=dry_run,
            )
            report.decisions.append(decision)
            if not dry_run:
                state.record_board_doctor_decision(
                    {
                        "sweep_id": sweep_id,
                        "queue": decision.queue,
                        "key": decision.key,
                        "cause": decision.cause,
                        "tier": decision.tier,
                        "action": decision.action,
                        "count": decision.count,
                        "escalated": decision.escalated,
                        "confidence": row.confidence,
                        "evidence": list(row.evidence),
                        "recorded_at": moment.isoformat(),
                    }
                )
            continue
        if dry_run:
            prior = state.board_doctor_row_state(row.queue, _counter_key(row.key)) or None
            counter_state = state.next_board_doctor_counter(
                prior, row.cause, backoff_initial_hours=backoff_initial_hours,
            )
        else:
            counter_state = state.record_board_doctor_observation(
                row.queue, _counter_key(row.key), row.cause,
                backoff_initial_hours=backoff_initial_hours,
            )
        count, escalated = counter_state["count"], counter_state["escalated"]
        # A row already escalated for this SAME cause is not
        # re-acted on forever — `board_doctor_alert_due` re-opens the
        # alert path on an exponential backoff instead, so a still-wrong
        # row keeps getting flagged (just less often over time) rather
        # than converging to permanent silence once its first alert
        # fires.
        alert_due = not escalated or state.board_doctor_alert_due(
            counter_state, now=moment, backoff_initial_hours=backoff_initial_hours,
        )

        tier = tier_of(row.cause)
        action = "converged-noop"

        if tier == TIER_ALERT:
            if alert_due:
                escalated, action = _alert_action(row)
        elif count < convergence_limit:
            dispatcher = auto_dispatchers.get(row.cause)
            if dispatcher is not None:
                if dry_run:
                    action = "auto-dispatch"
                else:
                    performed = dispatcher(row)
                    action = "auto-dispatch" if performed else "auto-dispatch-noop"
            else:
                action = "no-dispatcher"
        else:
            # #4291: a cause with its OWN narrower cap (e.g. the per-head-SHA
            # CI-infra-rerun budget) gets a chance to act — or deliver its
            # own escalation — BEFORE the generic alert path below, so its
            # cap's escalation is never pre-empted by this module's shared
            # `convergence_limit` counter running out first. `bypass_dispatcher`
            # being `None` (no entry registered for this cause) or `dry_run`
            # (classify, never dispatch, same as every tier above) both fall
            # straight through to the unchanged generic alert path.
            bypass_dispatcher = (
                convergence_bypass.get(row.cause) if convergence_bypass else None
            )
            if bypass_dispatcher is not None and dry_run:
                action = "would-convergence-bypass"
            elif bypass_dispatcher is not None and bypass_dispatcher(row):
                action = "convergence-bypass"
            elif alert_due:
                escalated, action = _alert_action(row)

        current_by_row[(row.queue, row.key)] = {"cause": row.cause, "escalated": escalated}

        if action == "auto-dispatch" and capacity_check is not None:
            # #3770: claim this row's capacity slot only now that its
            # dispatch is CONFIRMED (dry-run's own "would dispatch" counts
            # as confirmed too, same as the real-run branch above sets
            # `action="auto-dispatch"` only once `dispatcher(row)` returns
            # truthy) — never merely because `capacity_check` let the row
            # through. `confirm_dispatch` is optional on *capacity_check*
            # (a bare `Callable[[StuckRow], bool]` test double has none) so
            # this is a no-op rather than an error for those callers.
            confirm_dispatch = getattr(capacity_check, "confirm_dispatch", None)
            if confirm_dispatch is not None:
                confirm_dispatch(row)

        decision = Decision(
            queue=row.queue,
            key=row.key,
            cause=row.cause,
            tier=tier,
            action=action,
            count=count,
            escalated=escalated,
            dry_run=dry_run,
        )
        report.decisions.append(decision)
        if not dry_run:
            state.record_board_doctor_decision(
                {
                    "sweep_id": sweep_id,
                    "queue": row.queue,
                    "key": row.key,
                    "cause": row.cause,
                    "tier": tier,
                    "action": action,
                    "count": count,
                    "escalated": escalated,
                    "confidence": row.confidence,
                    "evidence": list(row.evidence),
                    "recorded_at": moment.isoformat(),
                }
            )

    if not dry_run:
        # Fill in / correct the verdict for every decision still open for
        # grading (#3889's pending + #3907's regradable, see
        # `_grade_open_outcomes`) — whether its row was classified again
        # THIS sweep (`current_by_row`, still stuck) or dropped out of
        # *rows* entirely (`touched`, resolved).
        _grade_open_outcomes(
            open_outcomes=open_outcomes,
            current_by_row=current_by_row,
            touched=touched,
            other_resolutions=other_resolutions,
            moment=moment,
            sweep_id=sweep_id,
            grace_hours=outcome_grace_hours,
            clear_absent_rows=clear_absent_rows,
        )

    if not dry_run and clear_absent_rows:
        # A single resolved row can have several stored counters (a plain
        # one plus one per namespace that observed it); its escalation is
        # one object, so dismiss it once rather than per stored key.
        dismissed: set[tuple[str, str]] = set()
        for queue, key in state.board_doctor_tracked_rows():
            # *key* here is the RAW stored key, which carries a
            # ``"::<namespace>"`` suffix whenever the call that wrote it
            # passed a *counter_namespace* — this one's, or any other
            # caller's. Presence is judged on the REAL row identity
            # behind that key, never on the stored key itself: this
            # sweep's own `touched` only ever holds plain row keys, so
            # comparing raw would read EVERY foreign-namespaced counter
            # as absent and wipe it (plus dismiss the row's live
            # escalation) even while the row sits stuck in this very
            # sweep's own walk.
            real_key = key.split("::", 1)[0]
            if (queue, real_key) not in touched:
                state.clear_board_doctor_row(queue, key)
                if escalation_resolver is not None and (queue, real_key) not in dismissed:
                    dismissed.add((queue, real_key))
                    try:
                        escalation_resolver(queue, real_key)
                    except Exception:  # noqa: BLE001, S110 — one row's cleanup
                        # failing must not abort the walk and leave the
                        # remaining tracked rows' counters uncleared.
                        pass

    if not dry_run:
        state.prune_board_doctor_log(retention_days=log_retention_days)

    return report


def _branch_merged_guard_row_opted_in(row: StuckRow, config: Any) -> bool:
    """Whether *row* (cause :data:`CAUSE_BRANCH_MERGED_GUARD`) may be
    pulled out of the ordinary alert/mechanical path for refiling.

    Parses the row's drive-queue key for its repo and defers to
    :func:`coord.board_doctor_followthrough.auto_refile_enabled`. An
    unparseable key reads as "not opted in" — the row then stays in
    :func:`run_sweep`'s *other_rows*, the same fail-safe posture as a repo
    that never set ``board_doctor.auto_refile: true``.
    """
    from coord.drive_queue import parse_key  # noqa: PLC0415

    parsed = parse_key(row.key)
    if parsed is None:
        return False
    repo_name, _issue_number = parsed
    return board_doctor_followthrough.auto_refile_enabled(repo_name, config)


def _ceiling_blocked_ci_pending_candidates(
    rows: Sequence[StuckRow],
) -> list[tuple[str, int]]:
    """``(repo_name, issue_number)`` for every FRESH drive-queue row in
    *rows* that is both ceiling-blocked (#2972) and currently diagnosed
    :data:`queue_diagnose.CAUSE_CI_PENDING` — the one shape neither
    :func:`_reclassify_ceiling_blocked` (which only promotes
    :data:`CAUSE_NOTHING_BLOCKING`) nor the ordinary mechanical
    ``CAUSE_MERGE_CONFLICT`` dispatch covers (#4036): a conflict-fix leg
    already pushed a resolution, GitHub is still running checks on the
    new head, and nothing else in this sweep is watching for them to
    settle.

    ``fresh`` is required for the same reason :func:`_reclassify_ceiling_
    blocked` requires it: a :class:`StuckRow` :func:`_episode_stuck_row`
    rebuilt from a settled ``block_log`` episode can be arbitrarily old,
    and this must act only on a live probe THIS sweep just took.

    Also requires :data:`coord.queue_diagnose.CONFIDENCE_LOW` be absent —
    the same guard :func:`_reclassify_ceiling_blocked` applies to its own
    live-clear reclassification: a low-confidence verdict means the live
    probe that produced it was itself incomplete (``live.probe_errors``
    downgraded it), so "this row is CI-pending" has not actually been
    established. :func:`run_conflict_fix_ceiling_pending_sweep`'s own
    *evidence_fetcher* re-probe softens, but does not replace, this.

    Deduped — a (repo, issue) can legitimately appear more than once if
    an earlier pass in :func:`_collect_rows_with_board` also produced a
    row for it, but this candidate list feeds exactly one requeue attempt
    per issue per sweep.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        fix_round_ceiling_blocked_for_issue,
        parse_key as _parse_row_key,
    )

    seen: set[tuple[str, int]] = set()
    candidates: list[tuple[str, int]] = []
    for row in rows:
        if (
            row.queue != "drive-queue"
            or not row.fresh
            or row.cause != queue_diagnose.CAUSE_CI_PENDING
            or row.confidence == queue_diagnose.CONFIDENCE_LOW
        ):
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None or parsed in seen:
            continue
        if not fix_round_ceiling_blocked_for_issue(*parsed):
            continue
        seen.add(parsed)
        candidates.append(parsed)
    return candidates


def _live_conflict_fix_evidence(
    repo_name: str, issue_number: int, *, config: Any,
) -> tuple[tuple[str, ...] | None, bool]:
    """A fresh, single-entry live read for *repo_name*#*issue_number*, via
    the SAME :class:`coord.queue_diagnose.GhLiveProbe` the main sweep walk
    uses (#2096: one question, one answer — never a second,
    independently-shaped `gh` call).

    Returns ``(checks, branch_moved)``:

    * *checks* — each check's bare ``conclusion`` string, for
      :func:`coord.drive_queue.conflict_fix_push_ci_verdict`'s own
      three-way classification. ``None`` on any read failure, an unqueued
      entry, or a probe that could not confirm the checks at all — the
      fail-closed "we could not tell" reading that function already treats
      as "still pending", never as green.
    * *branch_moved* — #4036 review (blocking finding #5): ``True`` only
      when the SAME probe's :attr:`~coord.queue_diagnose.LiveState.
      review_stale`/:attr:`~coord.queue_diagnose.LiveState.test_stale`
      confirms a recorded review/test verdict no longer covers the
      branch's CURRENT head — live evidence that something has actually
      been pushed since this row's ceiling-blocking verdict was recorded,
      never merely that its checks happen to be in flight for an unrelated
      reason (nobody has pushed anything new at all). ``False`` on a read
      failure or an unqueued entry too — "could not tell" must never read
      as "yes, it moved". The caller (:func:`run_conflict_fix_ceiling_
      pending_sweep`) must not reset the stage or re-stamp a fresh
      #2972 fix-round budget without this confirmed ``True`` — pending
      checks with no confirmed push behind them are exactly the
      CAUSE_NOTHING_BLOCKING/#3760-Action-1 shape, not this one.
    """
    from coord.commands.drive_queue import _local_host_id  # noqa: PLC0415
    from coord.drive import list_drive_sessions  # noqa: PLC0415
    from coord.drive_queue import QueueEntry  # noqa: PLC0415
    from coord.health.aggregate import local_fleet_health_block  # noqa: PLC0415
    from coord.state import build_board, get_drive_queue_entry  # noqa: PLC0415

    row = get_drive_queue_entry(repo_name, issue_number)
    if row is None:
        return None, False
    entry = QueueEntry.from_row(row)

    try:
        board = build_board()
        local_host = _local_host_id()
        live_sessions = frozenset(
            str(r["session_name"]) for r in list_drive_sessions() if r.get("session_name")
        )
        fleet_health = local_fleet_health_block([m.name for m in config.machines])
        probe = queue_diagnose.GhLiveProbe(
            config=config, board=board, fleet_health=fleet_health,
            live_sessions=live_sessions, local_host=local_host,
        )
        live = probe.probe(entry)
    except Exception:  # noqa: BLE001 — a failed re-probe reads as "still pending"
        _log.debug(
            "board-doctor: live-check re-probe failed for %s#%s",
            repo_name, issue_number, exc_info=True,
        )
        return None, False
    checks = None if live.checks is None else tuple(c.conclusion for c in live.checks)
    branch_moved = live.review_stale is True or live.test_stale is True
    return checks, branch_moved


def run_conflict_fix_ceiling_pending_sweep(
    rows: Sequence[StuckRow],
    *,
    config: Any,
    evidence_fetcher: Callable[[str, int], tuple[tuple[str, ...] | None, bool]] | None = None,
    requeuer: Callable[..., Any] | None = None,
) -> list[dict]:
    """#4036: for every ceiling-blocked drive-queue row this sweep just
    diagnosed :data:`queue_diagnose.CAUSE_CI_PENDING` (see
    :func:`_ceiling_blocked_ci_pending_candidates`), re-probe its live
    evidence and hand the verdict to :func:`coord.drive_queue.
    requeue_after_conflict_fix` — the one place that decides whether to
    wait, alert, or actually requeue the row.

    #4036 review (blocking finding #5): a candidate's premise — that a
    conflict-fix leg actually pushed something — is never ASSUMED from
    "ceiling-blocked and CI pending" alone; that shape also matches an
    ordinary row whose checks are simply still running for an unrelated
    reason. Before *requeuer* is ever called, *evidence_fetcher*'s own
    ``branch_moved`` reading (:func:`_live_conflict_fix_evidence`'s
    ``review_stale``/``test_stale``-backed confirmation that the live head
    has actually moved past the recorded verdict) must read ``True`` — a
    candidate whose evidence does not confirm this is reported
    ``requeued=False`` with NO call to *requeuer* at all, so neither the
    stage reset nor a fresh #2972 fix-round budget is ever granted off a
    checks-only reading.

    *evidence_fetcher* defaults to :func:`_live_conflict_fix_evidence`;
    *requeuer* defaults to :func:`coord.drive_queue.requeue_after_conflict_fix`
    — both injectable so a test never needs a live `gh` call or a real
    drive-queue/board DB.

    Returns one dict per candidate — ``{"repo", "issue", "requeued",
    "detail"}`` — mirroring :func:`coord.drive_queue.
    ConflictFixRequeueResult`'s own shape, reported onto :attr:`SweepReport.
    conflict_fix_ceiling_pending` rather than :attr:`SweepReport.decisions`:
    like *followthrough*/*refile*, this is not a tier/auto_dispatchers/
    convergence decision over the row at all.
    """
    from coord.drive_queue import conflict_fix_push_ci_verdict  # noqa: PLC0415
    from coord.drive_queue import requeue_after_conflict_fix as _default_requeuer  # noqa: PLC0415

    fetch_evidence = evidence_fetcher or (
        lambda repo_name, issue_number: _live_conflict_fix_evidence(
            repo_name, issue_number, config=config,
        )
    )
    requeue = requeuer or _default_requeuer

    results: list[dict] = []
    for repo_name, issue_number in _ceiling_blocked_ci_pending_candidates(rows):
        checks, branch_moved = fetch_evidence(repo_name, issue_number)
        if not branch_moved:
            outcome: dict[str, Any] = {
                "requeued": False,
                "detail": (
                    f"{repo_name}#{issue_number}: no live evidence yet that "
                    "a conflict-fix push moved this branch past its "
                    "recorded review/test verdict — waiting for that "
                    "confirmation before resetting the stage or spending a "
                    "fresh fix-round budget"
                ),
            }
        else:
            ci_verdict = conflict_fix_push_ci_verdict(checks or ())
            outcome = requeue(repo_name, issue_number, ci_verdict=ci_verdict)
        results.append({
            "repo": repo_name,
            "issue": issue_number,
            "requeued": bool(outcome.get("requeued")),
            "detail": outcome.get("detail", ""),
        })
    return results


def _ceiling_blocked_integration_red_candidates(
    rows: Sequence[StuckRow],
) -> list[tuple[str, int]]:
    """``(repo_name, issue_number)`` for every FRESH drive-queue row in
    *rows* that is both ceiling-blocked (#2972) and currently diagnosed
    :data:`queue_diagnose.CAUSE_INTEGRATION_RED` (#4050) — the quadraui#2726
    shape: no textual conflict, a branch Test verdict that already read
    green, and a required CI check failing on the PR's merge ref anyway
    because the target branch moved under it. The ordinary investigate-
    tier dispatcher for this cause (``coord.ci_fix.dispatch_ci_fix`` via
    ``coord.board_doctor_policy``'s ``sweep_dispatch_fixit_leg``) is a
    ``type="work"`` leg and so is exactly what #3454 refuses once this
    budget is spent — this is the narrow carve-out :func:`run_base_sync_
    fix_ceiling_sweep` acts on instead, mirroring :func:`_ceiling_blocked_
    ci_pending_candidates`'s own shape (#4036) exactly.

    ``fresh`` is required for the same reason as that sibling filter: a
    :class:`StuckRow` :func:`_episode_stuck_row` rebuilt from a settled
    ``block_log`` episode can be arbitrarily old, and this must act only
    on a live probe THIS sweep just took.

    Also requires :data:`coord.queue_diagnose.CONFIDENCE_LOW` be absent —
    a low-confidence verdict means the live probe that produced it was
    itself incomplete (``live.probe_errors`` downgraded it), so
    "this row is integration-red" has not actually been established.
    :func:`run_base_sync_fix_ceiling_sweep`'s own *evidence_fetcher*
    re-probe softens, but does not replace, this.

    Deduped — a (repo, issue) can legitimately appear more than once if
    an earlier pass in :func:`_collect_rows_with_board` also produced a
    row for it, but this candidate list feeds exactly one dispatch attempt
    per issue per sweep.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        fix_round_ceiling_blocked_for_issue,
        parse_key as _parse_row_key,
    )

    seen: set[tuple[str, int]] = set()
    candidates: list[tuple[str, int]] = []
    for row in rows:
        if (
            row.queue != "drive-queue"
            or not row.fresh
            or row.cause != queue_diagnose.CAUSE_INTEGRATION_RED
            or row.confidence == queue_diagnose.CONFIDENCE_LOW
        ):
            continue
        parsed = _parse_row_key(row.key)
        if parsed is None or parsed in seen:
            continue
        if not fix_round_ceiling_blocked_for_issue(*parsed):
            continue
        seen.add(parsed)
        candidates.append(parsed)
    return candidates


def _live_base_sync_fix_evidence(
    repo_name: str, issue_number: int, *, config: Any,
) -> tuple[bool, str]:
    """A fresh, single-entry live re-probe for *repo_name*#*issue_number*
    (#4050), via the SAME :class:`coord.queue_diagnose.GhLiveProbe` the
    main sweep walk uses (#2096: one question, one answer — never a
    second, independently-shaped `gh` call).

    This spends a fresh probe and runs it back through :func:`coord.
    queue_diagnose.diagnose` (the same pure classifier, on the SAME
    ceiling-blocked rule table :func:`_refresh_ceiling_blocked_settled_
    rows` already re-probes through) rather than reading raw fields the
    way :func:`_live_conflict_fix_evidence` does — unlike that sibling,
    which only needs checks/staleness booleans, #4050's premise is the
    CAUSE itself, not just one field of it, so confirming the cause is
    the question that actually needs asking immediately before a dispatch
    that bypasses #3454's ceiling.

    Returns ``(confirmed, detail)``:

    * ``confirmed=True`` only when the fresh probe's diagnosis STILL
      reads :data:`queue_diagnose.CAUSE_INTEGRATION_RED` at a confidence
      better than :data:`queue_diagnose.CONFIDENCE_LOW` AND the
      SAME probe's :attr:`~coord.queue_diagnose.LiveState.base_moved_note`
      is populated — ``coord gates`` itself positively confirming the
      quadraui#2726 divergence, not merely "a check happens to be red
      while the branch test happens to read green" (the #4036 review's
      "never assume the premise" rule, applied to this cause).
    * ``confirmed=False`` for every other outcome — no drive-queue row,
      a failed probe, a diagnosis that no longer names this cause, or one
      that does but with no confirmed ``base_moved_note`` — with a
      *detail* string explaining which. The caller must never dispatch
      the budget-free base-sync-fix leg on anything less than a fresh
      ``True`` here.
    """
    from coord.commands.drive_queue import _local_host_id  # noqa: PLC0415
    from coord.drive import list_drive_sessions  # noqa: PLC0415
    from coord.drive_queue import QueueEntry  # noqa: PLC0415
    from coord.health.aggregate import local_fleet_health_block  # noqa: PLC0415
    from coord.state import build_board, get_drive_queue_entry  # noqa: PLC0415

    row = get_drive_queue_entry(repo_name, issue_number)
    if row is None:
        return False, f"{repo_name}#{issue_number}: no drive-queue row to confirm against"
    entry = QueueEntry.from_row(row)

    try:
        board = build_board()
        local_host = _local_host_id()
        live_sessions = frozenset(
            str(r["session_name"]) for r in list_drive_sessions() if r.get("session_name")
        )
        fleet_health = local_fleet_health_block([m.name for m in config.machines])
        probe = queue_diagnose.GhLiveProbe(
            config=config, board=board, fleet_health=fleet_health,
            live_sessions=live_sessions, local_host=local_host,
        )
        live = probe.probe(entry)
    except Exception:  # noqa: BLE001 — a failed re-probe reads as "not confirmed"
        _log.debug(
            "board-doctor: live-check re-probe failed for %s#%s",
            repo_name, issue_number, exc_info=True,
        )
        return False, f"{repo_name}#{issue_number}: live re-probe failed"

    diagnosis = queue_diagnose.diagnose(entry, live, trigger="board-doctor-sweep")
    if diagnosis.cause != queue_diagnose.CAUSE_INTEGRATION_RED:
        return False, (
            f"{repo_name}#{issue_number}: live re-probe no longer confirms "
            f"integration-red (now {diagnosis.cause!r}) — not dispatching a "
            "base-sync fix on a stale reading"
        )
    if diagnosis.confidence == queue_diagnose.CONFIDENCE_LOW:
        return False, (
            f"{repo_name}#{issue_number}: live re-probe confidence is too "
            "low to confirm the cause"
        )
    if not live.base_moved_note:
        return False, (
            f"{repo_name}#{issue_number}: coord gates does not confirm a "
            "BASE MOVED divergence on this live read — refusing to spend a "
            "budget-free fix on an unconfirmed premise"
        )
    return True, f"{repo_name}#{issue_number}: confirmed — {live.base_moved_note}"


def _dispatch_base_sync_fix(
    repo_name: str, issue_number: int, *, config: Any,
) -> dict:
    """Dispatch the #4050 base-sync-fix conflict-fix leg for *repo_name*
    #*issue_number*'s live merge-queue entry.

    Mirrors ``coord.board_doctor_permissions.sweep_dispatch_conflict_fix``'s
    own shape (the mechanical, budget-free dispatcher #3918 already
    registered for a standing ``CAUSE_MERGE_CONFLICT`` row) but stays
    inside this module rather than extending that one: this reuses the
    SAME already-allowlisted ``"conflict_fix_dispatch"``
    :func:`coord.board_doctor_permissions.authorize_sweep_action` entry —
    the permission being granted ("this sweep may dispatch a
    ``type="conflict-fix"`` leg") does not change just because the cause
    that qualifies the row for it is different, and :data:`coord.
    board_doctor_permissions.SAFE_TIER_ACTIONS` is a fixed allow-list
    extended by deliberate edit, not by a second name meaning the same
    thing. :func:`coord.conflict_fix.dispatch_conflict_fix` itself already
    enforces the one-mechanical-attempt-then-human retry cap via
    ``has_prior_conflict_fix`` — this function never re-derives that.

    Returns ``{"dispatched": bool, "detail": str}`` for every outcome this
    function itself decides: no merge-queue entry,
    :func:`coord.drive_queue.may_dispatch_rework` refusing against the
    live ``(repo, issue)`` (#4135), no capable machine, an already-active
    conflict-fix, or a spent retry cap are all confirmed no-ops reported
    as ``dispatched=False`` rather than raised. This does
    NOT mean the function can never raise at all — ``authorize_sweep_
    action`` raises :class:`coord.board_doctor_permissions.
    SweepPermissionError` by design, and ``load_queue``/``build_board``/
    ``write_board`` can all raise their own I/O errors; callers already
    expect that (:func:`run_base_sync_fix_ceiling_sweep` has no `try` of
    its own, and :func:`run_sweep` wraps its whole call in one). The
    caller withdraws a row from the tier path only on ``dispatched=True``
    (:func:`run_sweep`'s own ``base_sync_fix_keys``) — every ``False``
    outcome here is left for the row's own convergence counter to
    escalate if it recurs.
    """
    from coord.board_doctor_permissions import authorize_sweep_action  # noqa: PLC0415
    from coord.board_service import write_board  # noqa: PLC0415
    from coord.conflict_fix import dispatch_conflict_fix  # noqa: PLC0415
    from coord.drive_queue import may_dispatch_rework  # noqa: PLC0415
    from coord.merge_queue import load_queue  # noqa: PLC0415
    from coord.network import fetch_status  # noqa: PLC0415
    from coord.state import build_board  # noqa: PLC0415

    authorize_sweep_action("conflict_fix_dispatch")

    entry = next(
        (
            e for e in load_queue()
            if e.repo_name == repo_name and e.issue_number == issue_number
        ),
        None,
    )
    if entry is None:
        return {
            "dispatched": False,
            "detail": f"{repo_name}#{issue_number} has no merge-queue entry",
        }

    board = build_board()

    # #4135: the same live question every rework dispatcher must ask before
    # firing (#2096/#2085) — `coord.conflict_fix.dispatch_conflict_fix` does
    # not yet guard itself (that's #4136's own slice), so this site asks
    # explicitly rather than skip the check because a sibling hasn't landed
    # it yet.
    rework_allowed, rework_reason = may_dispatch_rework(
        repo_name, issue_number, "base_sync_fix", board=board,
    )
    if not rework_allowed:
        return {"dispatched": False, "detail": rework_reason}

    fix = dispatch_conflict_fix(
        entry, board, config, base_sync_fix=True, status_fetcher=fetch_status,
    )
    if fix is None:
        return {
            "dispatched": False,
            "detail": (
                f"{repo_name}#{issue_number}: a base-sync fix could not be "
                "dispatched (no capable machine, one already active, or "
                "the retry cap is already spent)"
            ),
        }
    write_board(board)
    return {
        "dispatched": True,
        "detail": (
            f"{repo_name}#{issue_number}: dispatched base-sync-fix "
            f"{fix.assignment_id} on {fix.machine_name}"
        ),
    }


def run_base_sync_fix_ceiling_sweep(
    rows: Sequence[StuckRow],
    *,
    config: Any,
    evidence_fetcher: Callable[[str, int], tuple[bool, str]] | None = None,
    dispatcher: Callable[[str, int], dict] | None = None,
) -> list[dict]:
    """#4050: for every ceiling-blocked drive-queue row this sweep just
    diagnosed :data:`queue_diagnose.CAUSE_INTEGRATION_RED` (see
    :func:`_ceiling_blocked_integration_red_candidates`), re-confirm the
    cause live and, only on a confirmed premise, dispatch the budget-free
    base-sync-fix conflict-fix leg (:func:`_dispatch_base_sync_fix`) —
    never the generic investigate-tier fix-it leg, which #3454 already
    refuses for a row this ceiling-blocked.

    A candidate's premise is never assumed from the cause label alone:
    before *dispatcher* is ever called, *evidence_fetcher*'s fresh
    re-confirmation (:func:`_live_base_sync_fix_evidence` by default) must
    read ``True`` — a candidate whose evidence does not confirm this is
    reported ``dispatched=False`` with NO call to *dispatcher* at all, the
    same "never act on an unconfirmed premise" posture :func:`run_
    conflict_fix_ceiling_pending_sweep` already applies to its own
    ``branch_moved`` reading.

    *evidence_fetcher*/*dispatcher* default to :func:`_live_base_sync_fix_
    evidence`/:func:`_dispatch_base_sync_fix`; both injectable so a test
    never needs a live `gh` call, a real merge queue, or an HTTP POST.

    Returns one dict per candidate — ``{"repo", "issue", "dispatched",
    "detail"}`` — reported onto :attr:`SweepReport.
    base_sync_fix_ceiling_dispatch` rather than :attr:`SweepReport.
    decisions`: like *conflict_fix_ceiling_pending*, this is not a
    tier/auto_dispatchers/convergence decision over the row at all.
    """
    fetch_evidence = evidence_fetcher or (
        lambda repo_name, issue_number: _live_base_sync_fix_evidence(
            repo_name, issue_number, config=config,
        )
    )
    dispatch = dispatcher or (
        lambda repo_name, issue_number: _dispatch_base_sync_fix(
            repo_name, issue_number, config=config,
        )
    )

    results: list[dict] = []
    for repo_name, issue_number in _ceiling_blocked_integration_red_candidates(rows):
        confirmed, detail = fetch_evidence(repo_name, issue_number)
        if not confirmed:
            results.append({
                "repo": repo_name, "issue": issue_number,
                "dispatched": False, "detail": detail,
            })
            continue
        outcome = dispatch(repo_name, issue_number)
        results.append({
            "repo": repo_name,
            "issue": issue_number,
            "dispatched": bool(outcome.get("dispatched")),
            "detail": outcome.get("detail", ""),
        })
    return results


# ---------------------------------------------------------------------------
# Relatedness-cluster discovery (#4435)
#
# A standalone, read-only sweep — deliberately NOT funneled through the
# StuckRow/queue_diagnose cause-tier pipeline above. Every row that
# pipeline classifies is a drive-queue or merge-queue entry; the issues
# this sweep looks at are the opposite of that by construction (open,
# unqueued, never dispatched), so there is no cause, no tier, no
# convergence counter, no "absent now so presumed resolved" semantics that
# would make sense to thread through `sweep()` for them. It only ever logs
# an advisory alert for a human to act on — it never files anything.
# ---------------------------------------------------------------------------

#: Cluster confidence at/above which :func:`run_relatedness_cluster_sweep`
#: treats a discovered :class:`~coord.preflight_size.RelatednessCluster` as
#: alert-worthy. A SEPARATE, higher gate from `discover_relatedness_
#: clusters`' own per-EDGE `DEFAULT_EDGE_CONFIDENCE_THRESHOLD` (0.3): that
#: one only decides which PAIRS may union into a cluster at all; this one
#: decides which already-formed CLUSTER is confident enough to surface as
#: a human-actionable "file an epic + `## Work order`" proposal rather than
#: silently logged noise — #4421's own "should not auto-file... without a
#: confidence/size gate".
RELATEDNESS_CLUSTER_ALERT_CONFIDENCE = 0.5


def _issue_carries_epic_label(issue: Mapping[str, Any]) -> bool:
    """``True`` when *issue* (one ``gh issue list --json ...,labels`` dict)
    carries the tracking/epic label — delegates to
    :func:`coord.github_ops.labels_include_epic` so "is this issue itself
    an epic" has one answer across this codebase (the same check
    :func:`coord.github_ops.is_epic_issue` makes)."""
    from coord import github_ops  # noqa: PLC0415

    return github_ops.labels_include_epic(issue.get("labels"))


def _epic_member_issue_numbers(issues: Iterable[Mapping[str, Any]]) -> set[int]:
    """Every issue number already claimed by an OPEN epic's own
    ``## Work order``/``## Sub-issues`` block, across every *issues* entry
    that itself carries the epic label (#4435 review).

    "Epic-less" means more than "is not itself labelled epic": a sub-issue
    or ``## Work order`` member of an EXISTING epic already has a home —
    clustering it again here is exactly the false-positive bundling noise
    #4421 says this gate must avoid, since :func:`coord.preflight_size.
    propose_ride_along`'s existing epic-sibling machinery already bundles
    those siblings. *issues* is the SAME raw ``gh issue list`` batch
    :func:`relatedness_candidate_issues_for_repo` is filtering — every
    epic's body is already in that one fetch, so finding its members costs
    no extra `gh` call. A single epic whose body fails to parse (malformed
    ``## Work order``/``## Sub-issues``) is skipped, never sinking the rest
    of the exclusion set."""
    from coord.milestone_order import parse_sub_issues, parse_work_order  # noqa: PLC0415

    members: set[int] = set()
    for issue in issues:
        if not _issue_carries_epic_label(issue):
            continue
        body = issue.get("body") or ""
        for parser in (parse_work_order, parse_sub_issues):
            try:
                work_order = parser(body)
            except Exception:  # noqa: BLE001 — one unparseable epic body must not sink the exclusion set
                continue
            members.update(node.issue_number for node in work_order.nodes)
    return members


def relatedness_candidate_issues_for_repo(
    repo_name: str,
    *,
    github_repo: str,
    queued_issue_numbers: Collection[int],
    list_issues: Callable[[str], list[dict]],
) -> list[Any]:
    """Open, unqueued, epic-less issues in *github_repo* (logged as
    *repo_name*, the board-local name, in any read failure the caller
    surfaces), converted to :class:`~coord.preflight_size.CandidateIssue`
    for :func:`~coord.preflight_size.discover_relatedness_clusters` (#4435).

    *list_issues* is always :func:`coord.github_ops.
    get_relatedness_candidate_issues` in production — injectable so a test
    never needs a live ``gh`` call. *queued_issue_numbers* is this repo's
    slice of the live drive-queue (by `issue_number`) — "unqueued" is
    board-local state `github_ops`'s own read has no way to know, so it is
    always resolved by the caller, never re-derived here from a second
    queue read.

    "Epic-less" excludes both the epic issues themselves AND every issue
    already claimed as a member of an open epic's own ``## Work order``/
    ``## Sub-issues`` block (:func:`_epic_member_issue_numbers`) — those
    siblings already have a home that :func:`coord.preflight_size.
    propose_ride_along` bundles on its own, so re-clustering them here
    would just be false-positive noise.
    """
    from coord.preflight_size import CandidateIssue  # noqa: PLC0415

    all_issues = list_issues(github_repo)
    epic_member_numbers = _epic_member_issue_numbers(all_issues)

    candidates: list[Any] = []
    for issue in all_issues:
        number = issue.get("number")
        if number is None or int(number) in queued_issue_numbers:
            continue
        if _issue_carries_epic_label(issue):
            continue
        if int(number) in epic_member_numbers:
            _log.debug(
                "relatedness-cluster sweep: %s issue #%s already belongs "
                "to an epic's Work order/Sub-issues block — excluded",
                repo_name, number,
            )
            continue
        author_field = issue.get("author")
        login = (
            author_field.get("login", "")
            if isinstance(author_field, Mapping)
            else (author_field or "")
        )
        # GitHub's ISO-8601 `createdAt` (e.g. "2026-07-02T01:27:50Z") ->
        # epoch seconds, same one-liner `coord.state._parse_github_timestamp`
        # and every other `createdAt` reader in this codebase already uses
        # (`coord.ci_github`, `coord.reports`, ...) — blank/unparseable
        # degrades to `CandidateIssue`'s own 0.0 default, which simply
        # never fires the same-author-proximity signal for this candidate.
        created_at = 0.0
        raw_created_at = issue.get("createdAt")
        if raw_created_at:
            try:
                created_at = datetime.fromisoformat(
                    str(raw_created_at).replace("Z", "+00:00")
                ).timestamp()
            except (TypeError, ValueError):
                created_at = 0.0
        candidates.append(
            CandidateIssue(
                issue_number=int(number),
                title=issue.get("title") or "",
                body=issue.get("body"),
                created_at=created_at,
                author=login or "",
            )
        )
    return candidates


def run_relatedness_cluster_sweep(
    *,
    config: Any,
    list_issues: Callable[[str], list[dict]] | None = None,
    queued_issue_numbers_by_repo: Mapping[str, Collection[int]] | None = None,
    alert_dispatcher: Callable[[str, Any], bool | str] | None = None,
    min_confidence: float = RELATEDNESS_CLUSTER_ALERT_CONFIDENCE,
) -> list[dict]:
    """#4435: for every configured repo, cluster its open/unqueued/
    epic-less issues (:func:`relatedness_candidate_issues_for_repo`) via
    :func:`coord.preflight_size.discover_relatedness_clusters`, and alert
    on any cluster whose confidence reaches *min_confidence*.

    *list_issues* defaults to :func:`coord.github_ops.
    get_relatedness_candidate_issues`; *queued_issue_numbers_by_repo*
    defaults to a fresh read of the live drive-queue
    (:func:`coord.state.list_drive_queue`) grouped by repo name. Both are
    injectable so a test never needs a live `gh` call or a real queue.

    *alert_dispatcher* defaults to logging the cluster via
    :func:`coord.preflight_size.render_relatedness_cluster_advisory` at
    ``WARNING`` — this sweep never files an epic, never edits an issue, and
    never auto-dispatches anything; a cluster crossing *min_confidence* is
    purely a proposal for a human (or a later sweep) to act on by filing an
    epic + ``## Work order`` so :func:`coord.preflight_size.
    propose_ride_along`'s existing epic-sibling bundling can then pick the
    cluster's issues up.

    A `gh` read failure for one repo is fail-open (logged, empty result for
    that repo) and never sinks the rest of the sweep across other repos —
    same posture as :func:`_covering_prs_by_issue`.

    Returns one dict per alert-worthy cluster — ``{"repo", "issue_numbers",
    "confidence", "rationale", "alerted"}`` — reported onto
    :attr:`SweepReport.relatedness_clusters` by :func:`run_sweep`, never
    onto :attr:`SweepReport.decisions`: there is no :class:`StuckRow`
    backing any of this.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord import state as _state  # noqa: PLC0415
    from coord.preflight_size import discover_relatedness_clusters  # noqa: PLC0415

    fetch_issues = list_issues or github_ops.get_relatedness_candidate_issues

    if queued_issue_numbers_by_repo is None:
        queued_by_repo: dict[str, set[int]] = {}
        for entry in _state.list_drive_queue():
            repo_name = entry.get("repo_name")
            issue_number = entry.get("issue_number")
            if repo_name is None or issue_number is None:
                continue
            queued_by_repo.setdefault(repo_name, set()).add(int(issue_number))
    else:
        queued_by_repo = {
            repo_name: set(numbers)
            for repo_name, numbers in queued_issue_numbers_by_repo.items()
        }

    dispatch = alert_dispatcher or _log_relatedness_cluster_alert

    results: list[dict] = []
    for repo_cfg in getattr(config, "repos", ()):
        repo_name = repo_cfg.name
        github_repo = getattr(repo_cfg, "github", None) or repo_name
        try:
            candidates = relatedness_candidate_issues_for_repo(
                repo_name,
                github_repo=github_repo,
                queued_issue_numbers=queued_by_repo.get(repo_name, set()),
                list_issues=fetch_issues,
            )
        except Exception:  # noqa: BLE001 — one unreachable repo must not sink the sweep
            _log.warning(
                "relatedness-cluster sweep: failed to list open issues for %s",
                github_repo, exc_info=True,
            )
            continue

        for cluster in discover_relatedness_clusters(candidates):
            if cluster.confidence < min_confidence:
                continue
            alerted = bool(dispatch(repo_name, cluster))
            results.append({
                "repo": repo_name,
                "issue_numbers": list(cluster.issue_numbers),
                "confidence": cluster.confidence,
                "rationale": cluster.rationale,
                "alerted": alerted,
            })
    return results


def _log_relatedness_cluster_alert(repo_name: str, cluster: Any) -> bool:
    """Default *alert_dispatcher* for :func:`run_relatedness_cluster_sweep`:
    log the advisory at ``WARNING`` so it surfaces in `coord doctor`'s own
    log-tailing the same way every other alert-tier board-doctor finding
    does. Always returns ``True`` — logging locally has no failure mode
    this sweep's read-only contract needs to distinguish from success."""
    from coord.preflight_size import render_relatedness_cluster_advisory  # noqa: PLC0415

    _log.warning(
        "relatedness cluster found in %s: %s",
        repo_name, render_relatedness_cluster_advisory(cluster),
    )
    return True


def run_sweep(
    *,
    config,
    tier_of: Callable[[str], str] = default_tier_of,
    auto_dispatchers: Mapping[str, Callable[[StuckRow], bool]] | None = None,
    alert_dispatcher: Callable[[StuckRow], bool | str] | None = None,
    dry_run: bool = False,
    convergence_limit: int = CONVERGENCE_LIMIT,
    escalation_resolver: Callable[[str, str], None] | None = None,
    capacity_check: Callable[[StuckRow], bool] | _CapacityCheckUnset | None = (
        _CAPACITY_CHECK_UNSET
    ),
    convergence_bypass: Mapping[str, Callable[[StuckRow], bool]] | None = None,
    followthrough: bool = True,
    followthrough_sweep: Callable[..., list[board_doctor_followthrough.Disposition]] = (
        run_followthrough_sweep
    ),
    mechanical_causes: frozenset[str] | None = None,
    drop_predicted_after_edges: bool = True,
    predicted_after_edges_sweep: Callable[..., list[str]] = sweep_predicted_after_edges,
    hold_merged_partial_dependents: bool = True,
    merged_partial_dependent_hold_sweep: Callable[..., list[str]] = (
        sweep_merged_partial_dependent_holds
    ),
    auto_refile: bool = True,
    refile_sweep: Callable[..., list[board_doctor_followthrough.Disposition]] = (
        run_refile_sweep
    ),
    refile_close_sweep: Callable[..., list[dict]] = run_pending_refile_close_sweep,
    conflict_fix_ceiling_requeue: bool = True,
    conflict_fix_ceiling_sweep: Callable[..., list[dict]] = (
        run_conflict_fix_ceiling_pending_sweep
    ),
    config_drift_autofix_apply: bool = True,
    config_drift_fix_sweep: Callable[..., list[dict]] = run_config_drift_fix_sweep,
    base_sync_fix_ceiling_dispatch: bool = True,
    base_sync_fix_ceiling_sweep: Callable[..., list[dict]] = (
        run_base_sync_fix_ceiling_sweep
    ),
    auto_close_already_done: bool = True,
    already_done_verify_sweep: Callable[..., list[dict]] = (
        run_already_done_verify_sweep
    ),
    duplicate_verify_sweep: Callable[..., list[dict]] = run_duplicate_verify_sweep,
    rescope_clear_dispatch: bool = True,
    rescope_clear_sweep: Callable[..., list[dict]] = run_rescope_clear_sweep,
    prerequisite_recheck_dispatch: bool = True,
    prerequisite_recheck_sweep: Callable[..., list[dict]] = run_prerequisite_recheck_sweep,
    discover_relatedness_clusters_sweep: bool | None = None,
    relatedness_cluster_sweep: Callable[..., list[dict]] = run_relatedness_cluster_sweep,
    verify_pending_upstream_gaps: bool = True,
    pending_upstream_gap_verify_sweep: Callable[..., list[dict]] = (
        run_pending_upstream_gap_verify_sweep
    ),
    auto_file_coord_bugs: bool = True,
    coord_bug_autofile_sweep: Callable[..., list[dict]] = run_coord_bug_autofile_sweep,
    merged_partial_remainder_done_sweep: Callable[..., list[dict]] = (
        run_merged_partial_remainder_done_sweep
    ),
    stuck_finalizing_heal_sweep: Callable[..., list[dict]] = (
        run_stuck_finalizing_heal_sweep
    ),
) -> SweepReport:
    """Production entry point: :func:`collect_rows` then :func:`sweep` (#3758).

    The only function the CLI subcommand calls — everything it needs
    (`gh`, the board, the merge queue) is read here, so :func:`sweep` itself
    stays importable and runnable with none of that.

    *capacity_check* defaults to the sentinel :data:`_CAPACITY_CHECK_UNSET`
    rather than plain ``None`` (#3770): "caller did not pass it at all"
    resolves to the real per-repo investigate-tier cap via
    :func:`default_investigate_capacity`, while "caller explicitly passed
    ``capacity_check=None``" disables capacity-gating entirely — a plain
    ``None`` default could not tell those two cases apart.

    #3889: *config*'s ``board_doctor.log_retention_days`` /
    ``backoff_initial_hours`` / ``backoff_cap_hours`` (and #3907's
    ``outcome_grace_hours``, read the same defensive ``getattr`` way so a
    config version predating that knob still resolves to `sweep`'s own
    default) are read fresh HERE, every call — this is the per-sweep
    production entry point, so a ``coordinator.yml`` edit takes effect on
    the very next sweep with no daemon restart, same posture as every
    other `coord.board_doctor_policy` knob this module already reads live
    from *config*.

    #3945: ``merged-partial`` rows are pulled OUT of *rows* before they
    ever reach :func:`sweep` — that function's tier/auto_dispatchers/
    convergence loop exists to retry a cause across sweeps with backoff,
    the wrong shape for "file the follow-ups and close the issue, once".
    They're resolved by *followthrough_sweep* (default
    :func:`run_followthrough_sweep`) instead and reported on
    :attr:`SweepReport.followthrough`, while still counting toward
    :attr:`SweepReport.rows_observed` so "nothing stuck" stays honest.
    *followthrough* is the same kind of fleet-wide kill switch
    ``--no-investigate`` is for the C1 tier — ``False`` disarms this pass
    for this invocation regardless of any repo's own opt-in
    (:func:`coord.board_doctor_followthrough.followthrough_enabled` is
    still consulted per-row on top of this).

    *mechanical_causes*, when given, restricts this call to ONLY the
    named causes — every other row :func:`collect_rows` found (including
    every ``merged-partial`` follow-through row) is dropped before
    :func:`sweep` ever sees it, not merely alert-suppressed. This is the
    tight-cadence entry point a scheduler can run every minute or two
    alongside an hourly full sweep: a narrower, more frequent pass that
    only ever touches the deterministic, pre-approved queue repairs
    (``coord.board_doctor_policy.mechanical_causes()``), never the
    investigate or decomposition tiers' convergence counters,
    escalations or `gh`/leg-dispatch load. ``clear_absent_rows=False`` is
    forced alongside the filter for exactly this reason: this call's own
    row set is a deliberate subset, so a row outside it going "absent"
    from THIS sweep's point of view must never be read as "resolved" and
    have its counter wiped — only a full (unfiltered) sweep's own absence
    check may draw that conclusion. This call also threads
    :data:`MECHANICAL_SWEEP_COUNTER_NAMESPACE` through as *sweep*'s
    *counter_namespace* — its own convergence counter, independent of the
    plain (unfiltered) call's, so a tight-cadence scheduler running this
    pass every minute or two does not burn the SAME ``convergence_limit``
    budget the hourly call still relies on for these causes. The budgets
    are independent, not immortal: the plain call's absence check judges
    presence on real row identity, so it retires this call's namespaced
    counter too — once the row it belongs to has genuinely left the full
    walk, and never while it is still stuck.

    It also collects with :data:`MECHANICAL_MERGE_PENDING_STALE_AFTER_SECONDS`
    in place of :data:`MERGE_PENDING_STALE_AFTER_SECONDS` for
    :data:`CAUSE_MERGE_PENDING_STUCK`/:data:`CAUSE_MERGE_NEVER_ATTEMPTED`'s
    own staleness pre-filter — the motivating "green, approved, mergeable,
    but the ordinary merge tick keeps missing it" row would otherwise stay
    invisible to THIS call for up to 30 minutes regardless of how often the
    tight cadence fires, since both causes are minted off that same floor.
    The plain (unfiltered) call keeps the 30-minute floor unchanged.

    #4037: *predicted_after_edges_sweep* (default
    :func:`sweep_predicted_after_edges`) runs once per call and reports onto
    :attr:`SweepReport.dropped_predicted_after_edges` — gated on
    *drop_predicted_after_edges* (the same kind of fleet-wide kill switch
    *followthrough* already is) AND ``mechanical_causes is None``, so the
    tight-cadence call does not pay for an extra queue read plus one audit
    query per `after=`-bearing entry every minute or two; the hourly plain
    call still catches it well inside #2534's "every hour and did nothing"
    window. A failure here is advisory-only, same posture as the
    no-progress pass in :func:`_collect_rows_with_board`: it never takes
    the rest of this report down.

    #4177: *merged_partial_dependent_hold_sweep* (default
    :func:`sweep_merged_partial_dependent_holds`) runs the same way, right
    alongside it, and reports onto :attr:`SweepReport.
    held_merged_partial_dependents` — gated on
    *hold_merged_partial_dependents* AND ``mechanical_causes is None``, same
    posture as *drop_predicted_after_edges* above, including the
    advisory-only failure handling.

    #4038: ``branch-merged-guard`` rows are pulled out of *rows* the same
    way ``merged-partial`` rows are, and resolved by *refile_sweep*
    (default :func:`run_refile_sweep`) onto :attr:`SweepReport.refile`,
    gated by *auto_refile* — the same kind of fleet-wide kill switch
    *followthrough* is (:func:`coord.board_doctor_followthrough.
    auto_refile_enabled` is still consulted per-row on top of this).
    *refile_close_sweep* (default :func:`run_pending_refile_close_sweep`)
    additionally runs every plain (non-mechanical) call regardless of
    whether THIS round observed any ``branch-merged-guard`` row at all —
    step 4 of a refile already filed in some EARLIER round has no row of
    its own left to be driven by (the original's drive-queue row is gone
    the moment the refile files successfully), so it reports onto
    :attr:`SweepReport.refile_closed` independently of *rows*/*refile_rows*.

    #4048: *config_drift_fix_sweep* (default :func:`run_config_drift_fix_sweep`)
    attempts the #4048 Apply+Refund+requeue steps for every
    :data:`queue_diagnose.CAUSE_CONFIG_DRIFT` candidate whose repo has
    opted into ``board_doctor.config_drift_autofix`` — gated by
    *config_drift_autofix_apply*, the same kind of fleet-wide kill switch
    *auto_refile*/*followthrough* are, AND a hard ``dry_run`` skip (never
    ``config_drift_fix_sweep(..., dry_run=...)``, mirroring
    *conflict_fix_ceiling_sweep*'s own posture): unlike every other pass
    here, this one commits to a SEPARATE git checkout
    (``coord-settings``), which has no dry-run mode of its own to thread
    through, so a dry-run caller must see zero mutation there, not a
    best-effort one. Runs BEFORE :func:`sweep` (not after, unlike
    *conflict_fix_ceiling_sweep*): a :class:`StuckRow` this round's own
    attempt just resolved (``requeued=True``) is withdrawn from *rows*
    before it ever reaches the tier/alert path, exactly the way
    ``merged-partial``/``branch-merged-guard`` rows are withdrawn above —
    but, per :func:`run_config_drift_fix_sweep`'s own docstring, ONLY the
    keys this round confirms resolved, never every opted-in candidate
    regardless of outcome: a failed attempt leaves its row's convergence
    counter and any live escalation untouched instead of silently
    dismissing them.

    #4050: *base_sync_fix_ceiling_sweep* (default :func:`run_base_sync_fix_
    ceiling_sweep`) is the twin of *conflict_fix_ceiling_sweep* for a
    DIFFERENT budget-free shape — a ceiling-blocked row diagnosed
    :data:`queue_diagnose.CAUSE_INTEGRATION_RED` (no textual conflict, a
    branch Test verdict that already read green, CI red only because the
    target branch moved under it) gets a fresh, confirmed-live dispatch of
    the base-sync-fix conflict-fix leg instead of the generic investigate-
    tier fix-it leg #3454 already refuses it.

    Unlike *conflict_fix_ceiling_sweep*'s ``CAUSE_CI_PENDING`` rows (which
    self-resolve the moment checks settle, so suppressing every opted-in
    candidate regardless of outcome just costs a sweep or two), a row
    diagnosed ``CAUSE_INTEGRATION_RED`` does not self-clear — it stays red
    until something pushes a new head. So this pass runs BEFORE the row
    loop below (not after :func:`sweep`, hard ``dry_run`` skip, failure is
    advisory-only — otherwise the same posture), and only the keys it
    actually confirmed ``dispatched=True`` (``base_sync_fix_keys``, mirroring
    *config_drift_resolved_keys* a few lines down) are withdrawn from the
    tier/alert path as ``suppressed=True``. A candidate whose premise never
    reconfirms, or whose dispatch finds the retry cap already spent, is
    left in the ordinary row walk so its convergence counter keeps
    advancing and still escalates to a human at *convergence_limit* —
    gated by *base_sync_fix_ceiling_dispatch*, the same kind of fleet-wide
    kill switch *conflict_fix_ceiling_requeue* is.

    #4261: *already_done_verify_sweep* (default :func:`run_already_done_
    verify_sweep`) runs the same way — BEFORE the row loop below, since a
    premise refusal does not self-clear either — for every
    :data:`queue_diagnose.CAUSE_PREMISE_REFUSAL` row whose repo opted into
    ``board_doctor.auto_close_already_done`` AND whose own worker evidence
    tags the refusal #3931 already-done rather than a missing
    prerequisite. Unlike *base_sync_fix_ceiling_sweep*/*config_drift_fix_
    sweep*, *dry_run* is NOT a hard skip here — gated by
    *auto_close_already_done*, the same kind of fleet-wide kill switch
    *base_sync_fix_ceiling_dispatch* is, but the sweep itself still runs on
    a dry-run call and reports ``"would-close"`` instead of mutating
    anything, since the verification it performs is already read-only.
    Only the keys it actually confirmed ``action="closed"`` are withdrawn
    from the tier/alert path — dropped entirely (never ``suppressed=True``:
    the issue is closed and its drive-queue row is gone, so there is
    nothing left for a later sweep to un-suppress). A candidate whose
    evidence never confirms already-done, or whose verification fails,
    is left in the ordinary row walk so the #3164 alert keeps firing
    exactly as it did before this opt-in existed.

    #4482: *duplicate_verify_sweep* (default :func:`run_duplicate_verify_
    sweep`) runs right after *already_done_verify_sweep* above, over the
    SAME opted-in :data:`queue_diagnose.CAUSE_PREMISE_REFUSAL` candidates
    minus whatever the already-done pass just closed this round
    (*exclude=already_done_closed_keys*) — a sibling evidence/verification
    shape (a note citing a SPECIFIC already-merged commit/issue, verified
    mechanically via a compare/GraphQL call rather than a full suite
    re-run) for the SAME ``auto_close_already_done`` opt-in, not a second
    knob. Closed keys from both passes union into
    *premise_refusal_closed_keys*, which the row walk below withdraws
    exactly like *already_done_closed_keys* alone used to.

    #4210: this call always passes ``resolve_test_failure_evidence=
    mechanical_causes is None`` to :func:`_collect_rows_with_board` —
    the plain (unfiltered) call resolves live Test-failure evidence from
    the board it already builds (:func:`_resolve_test_failure_evidence`)
    and reclassifies any row it names before the row loop below ever
    sees it; the tight-cadence, *mechanical_causes*-filtered call never
    pays for that extra walk, the same gating every other advisory pass
    documented above already uses.

    #4435: *relatedness_cluster_sweep* (default :func:`run_relatedness_
    cluster_sweep`) runs once per call, gated by *discover_relatedness_
    clusters_sweep* AND ``mechanical_causes is None``. It reports onto
    :attr:`SweepReport.relatedness_clusters` and a failure is
    advisory-only, never taking the rest of this report down. Unlike every
    other pass here it never touches *rows*/*board* at all: it scans every
    CONFIGURED REPO's own open issues directly — one `gh issue list` call
    per repo, every call — rather than working off *collect_rows*'s
    already-fetched candidates.

    *discover_relatedness_clusters_sweep* defaults to ``None``, NOT a plain
    ``False`` (every other kill switch above defaults ``True``/``False``
    directly): when the caller leaves it unset, this resolves live, every
    call, to ``config``'s own ``board_doctor.discover_relatedness_
    clusters`` (:data:`coord.config.BoardDoctorConfig.
    discover_relatedness_clusters`, itself defaulting ``False``) — the same
    "read fresh from config every sweep, no daemon restart needed" posture
    *log_retention_days*/*backoff_initial_hours*/etc. already get a few
    lines down. A caller that explicitly passes ``True``/``False`` (every
    existing test, and the mechanical-only gate above) always wins over
    config either way. Production's only caller, ``coord drive-queue
    sweep``, leaves this ``None`` unless its own ``--relatedness-clusters``
    flag is given (which forces ``True``) — so it is reachable in
    production either via that one-shot CLI flag or via the
    `coordinator.yml` knob, never a hardcoded default, since the sweep
    pays for N fresh `gh` reads no existing `run_sweep` call should have to
    opt out of by hand. No drive-queue row exists yet for the issues it
    clusters — discovering that is the whole point.

    #4481: *pending_upstream_gap_verify_sweep* (default
    :func:`run_pending_upstream_gap_verify_sweep`) runs once per call,
    gated by *verify_pending_upstream_gaps* AND ``mechanical_causes is
    None`` — same posture as *predicted_after_edges_sweep*/*relatedness_
    cluster_sweep* above, including the advisory-only failure handling. It
    reports onto :attr:`SweepReport.pending_upstream_gap_verify`: for every
    auto-filed, unverified ``BLOCKED_ON_UPSTREAM`` gap still stranding a
    queued dependent, it re-verifies the gap and either drops the opt-out
    label and queues it (confirmed real) or closes it and releases the
    dependent's `after=` edge (refuted) — the confirmation #3977 left for a
    coordinator to do by hand, done here instead.

    #4507: *rescope_clear_sweep* (default :func:`run_rescope_clear_sweep`)
    runs right after *duplicate_verify_sweep* above, over the SAME
    :data:`queue_diagnose.CAUSE_PREMISE_REFUSAL` candidates minus whatever
    those two passes just closed this round (*exclude=premise_refusal_
    closed_keys*) — gated by *rescope_clear_dispatch*, a fleet-wide kill
    switch with no per-repo opt-in (unlike *auto_close_already_done*: this
    is a timestamp comparison, not a judgement call about already-done
    work). For every candidate whose refusal predates the issue's own
    latest edit, it clears the refusal (`coord.state.
    mark_premise_rechecked`) and requeues the row — never a hard `dry_run`
    skip, same read-only-comparison posture as *already_done_verify_sweep*.
    Only the keys it actually confirmed ``action="requeued"`` are withdrawn
    from the tier/alert path below, via *rescope_cleared_keys* — same
    "withdraw only what this round confirmed" rule *already_done_closed_
    keys* above follows.

    #4562: *prerequisite_recheck_sweep* (default :func:`run_prerequisite_
    recheck_sweep`) runs right after *rescope_clear_sweep* above, over the
    SAME candidates minus whatever all three premise-refusal passes just
    resolved this round (*exclude=premise_refusal_closed_keys |
    rescope_cleared_keys*) — gated by *prerequisite_recheck_dispatch*, the
    same kind of fleet-wide kill switch *rescope_clear_dispatch* is (no
    per-repo opt-in: extracting and mechanically checking a cited issue/
    decision-doc citation carries no judgement call either). For every
    candidate whose refusal cites a checkable issue/PR number or decision
    id/path, it independently re-confirms that SPECIFIC citation and, on a
    confirmed pass, clears the refusal and requeues the row exactly like
    *rescope_clear_sweep* does. Only the keys it actually confirmed
    ``action="requeued"`` are withdrawn from the tier/alert path below, via
    *prerequisite_recheck_confirmed_keys*. Never a hard `dry_run` skip for
    the read-only evidence/verification/record steps, same posture as
    *already_done_verify_sweep*.

    #4556: *stuck_finalizing_heal_sweep* (default
    :func:`run_stuck_finalizing_heal_sweep`) runs every plain (non-
    mechanical) round, same gate as *coord_bug_autofile_sweep* minus its
    extra ``not dry_run`` — the heal itself already no-ops its own write
    under `dry_run` (see that function's docstring), so a preview round
    still reports what it WOULD heal onto
    :attr:`SweepReport.stuck_finalizing_healed`. Its own ``config.pipeline.
    auto_heal_stuck_finalizing`` gate (mirroring
    ``auto_heal_stuck_test_state``) is read inside the default
    implementation, not here, so an injected *stuck_finalizing_heal_sweep*
    in a test is never silently skipped by this call's own plumbing.
    """
    board_doctor_cfg = getattr(config, "board_doctor", None)
    if discover_relatedness_clusters_sweep is None:
        discover_relatedness_clusters_sweep = bool(
            getattr(board_doctor_cfg, "discover_relatedness_clusters", False)
        )
    rows, board = _collect_rows_with_board(
        config=config,
        merge_pending_stale_after_seconds=(
            MECHANICAL_MERGE_PENDING_STALE_AFTER_SECONDS
            if mechanical_causes is not None
            else None
        ),
        # #4210: only the plain (unfiltered) call resolves live Test-failure
        # evidence — the same `mechanical_causes is None` gate every other
        # advisory pass below already uses, so the tight-cadence call never
        # pays for the extra board walk (or, on a ceiling-blocked candidate,
        # a triage classification) on top of its narrower per-minute budget.
        resolve_test_failure_evidence=mechanical_causes is None,
        # #4301: same gate, same reused board walk — see
        # `_resolve_smoke_timeout_green_evidence`.
        resolve_smoke_timeout_green_evidence=mechanical_causes is None,
        # #4510: this call's own `dry_run` — the walk's one live mutation
        # (a bounded base-workflow rerun) must never fire under
        # `--dry-run`.
        dry_run=dry_run,
    )
    followthrough_rows = [r for r in rows if r.cause == CAUSE_MERGED_PARTIAL]
    # #4513: a `merged-partial` row whose own issue is ALREADY closed (and
    # whose remainder is too) is removed outright, BEFORE
    # *followthrough_sweep* below ever sees it — that sweep's own `is_open`
    # gate would otherwise just skip it silently every single round
    # (see `run_followthrough_sweep`'s own docstring), exactly what left
    # quadraui#3669 sitting stale with nothing logged for it. Gated the
    # SAME fleet-wide switch as *followthrough_sweep* itself — this is its
    # cleanup companion, not a separate feature to toggle on its own — and
    # by *mechanical_causes is None* like every other pre-`sweep()` pass in
    # this function (the tight-cadence call restricts itself to the named
    # mechanical causes only).
    merged_partial_remainder_done_results: list[dict] = []
    if followthrough and mechanical_causes is None and followthrough_rows:
        try:
            merged_partial_remainder_done_results = merged_partial_remainder_done_sweep(
                followthrough_rows, config=config, dry_run=dry_run,
            )
        except Exception:  # noqa: BLE001 — advisory, same posture as every
            # other best-effort pass in this function: a failed attempt
            # this round never takes the rest of this report down, and the
            # row stays exactly as `collect_rows` found it for the next
            # sweep (or an operator) to act on.
            _log.warning(
                "board-doctor: merged-partial remainder-done sweep failed "
                "this round",
                exc_info=True,
            )
    # Only a key THIS round's attempt actually removed is withdrawn from
    # *followthrough_rows* below — never a merely-attempted or dry-run
    # "would-remove" outcome, same "withdraw only what this round
    # confirmed" rule *already_done_closed_keys* follows further down.
    merged_partial_remainder_done_keys = frozenset(
        f"{outcome['repo']}#{outcome['issue']}"
        for outcome in merged_partial_remainder_done_results
        if outcome.get("action") == ACTION_MERGED_PARTIAL_REMAINDER_DONE
    )
    if merged_partial_remainder_done_keys:
        followthrough_rows = [
            r for r in followthrough_rows
            if r.key not in merged_partial_remainder_done_keys
        ]
    # A `branch-merged-guard` row is pulled out of *other_rows* ONLY when
    # it is actually going to be refiled this call (the fleet-wide
    # *auto_refile* switch AND the row's own repo opted in via
    # `board_doctor.auto_refile: true`) — a repo that has not opted in
    # (the fleet default) keeps seeing this row on the ordinary
    # alert/mechanical path instead, so it neither vanishes from the
    # report nor has `clear_absent_rows` read the vanishing as "resolved"
    # and dismiss its live escalation.
    refile_rows: list[StuckRow] = []
    other_rows: list[StuckRow] = []
    # #4036: a ceiling-blocked drive-queue row diagnosed `CAUSE_CI_PENDING`
    # is resolved by *conflict_fix_ceiling_sweep* onto its own report field
    # below, never by the generic tier/auto_dispatchers path. That path DOES
    # have a dispatcher registered for `CAUSE_CI_PENDING`
    # (`coord.board_doctor_policy`'s investigate tier, `sweep_dispatch_fixit_leg`)
    # — the exclusion is not "there is nothing to call", it is that this row
    # is already KNOWN not to need a worker: a conflict-fix leg already
    # pushed a resolution, so dispatching a fresh investigate-tier fix-it
    # leg here would spend that per-repo budget "fixing" a row that is not
    # broken, just waiting on CI to settle. Unlike `merged-partial`/`branch-merged-guard`,
    # this row is NOT dropped from *other_rows* — it is marked
    # `suppressed=True` instead (the same #3761 baseline-red carve-out
    # `sweep()` already honours): it stays `touched`, its convergence
    # counter is left exactly where it was, and `clear_absent_rows` is NOT
    # told it disappeared, so a live escalation from an EARLIER cause (the
    # row may have escalated before this sweep ever reclassified it
    # CI_PENDING) is never silently dismissed as resolved just because a
    # conflict-fix push happens to be in flight. Requeuing can take more
    # than one sweep (pending checks, a re-probe that fails) and this
    # exclusion must not read as "resolved" on any of those intermediate
    # rounds.
    ceiling_pending_keys = (
        frozenset(_ceiling_blocked_ci_pending_candidates(rows))
        if conflict_fix_ceiling_requeue and mechanical_causes is None
        else frozenset()
    )
    # #4050 review: unlike *ceiling_pending_keys* above, `CAUSE_INTEGRATION_
    # RED` does not self-clear — a required check red only because the base
    # moved stays red until something pushes a new head, so a row withdrawn
    # from the tier/alert path on the cheap candidate filter alone (the
    # pre-review shape of this block) would be suppressed forever on an
    # unconfirmed premise or a spent retry cap, with its convergence counter
    # frozen and no escalation ever reaching a human. `base_sync_fix_keys`
    # is therefore computed from this pass's own `dispatched=True` outcomes
    # ONLY, run here BEFORE the row loop below — the same "withdraw only
    # what this round confirmed" rule `config_drift_resolved_keys` already
    # applies a few lines down. A candidate whose premise never confirms,
    # or whose dispatch finds the retry cap already spent, is left in
    # `other_rows` so its convergence counter keeps advancing and still
    # escalates at `convergence_limit`.
    base_sync_fix_results: list[dict] = []
    if base_sync_fix_ceiling_dispatch and mechanical_causes is None and not dry_run:
        # Hard `dry_run` skip, same posture as *config_drift_fix_sweep* just
        # below: this pass always probes live and, on a confirmed premise,
        # always dispatches a leg, so a dry-run caller must see zero
        # dispatch and zero suppression from this lane, not a best-effort
        # one.
        try:
            base_sync_fix_results = base_sync_fix_ceiling_sweep(rows, config=config)
        except Exception:  # noqa: BLE001 — advisory, same posture as the
            # other best-effort passes in this function: a failed attempt
            # this round never takes the rest of this report down, and
            # every candidate stays exactly where `rows` found it for the
            # next sweep to retry.
            _log.warning(
                "board-doctor: base-sync-fix ceiling-blocked dispatch sweep "
                "failed this round",
                exc_info=True,
            )
    base_sync_fix_keys = frozenset(
        (outcome["repo"], outcome["issue"])
        for outcome in base_sync_fix_results
        if outcome.get("dispatched")
    )
    # #4261: like *base_sync_fix_ceiling_sweep* above, this runs BEFORE
    # `sweep()` sees *rows* — a premise refusal does not self-clear either.
    # Unlike that pass (and *config_drift_fix_sweep* below), *dry_run* is
    # NOT a hard skip here: the verification itself is read-only, and
    # #4261's own fix description requires a dry run to report
    # ``"would-close"`` rather than silently doing nothing.
    already_done_results: list[dict] = []
    if auto_close_already_done and mechanical_causes is None:
        try:
            already_done_results = already_done_verify_sweep(
                rows, config=config, dry_run=dry_run,
            )
        except Exception:  # noqa: BLE001 — advisory, same posture as every
            # other best-effort pass in this function: a failed attempt
            # this round never takes the rest of this report down, and the
            # row stays exactly as `drive_queue_rows` found it for the next
            # sweep (or an operator) to act on.
            _log.warning(
                "board-doctor: already-done verify sweep failed this round",
                exc_info=True,
            )
    # Only a key THIS round's attempt actually confirmed `"closed"` is
    # withdrawn from the ordinary alert path below — never a merely
    # attempted or dry-run ``"would-close"`` outcome, same "withdraw only
    # what this round confirmed" rule *base_sync_fix_keys* above follows.
    already_done_closed_keys = frozenset(
        (outcome["repo"], outcome["issue"])
        for outcome in already_done_results
        if outcome.get("action") == "closed"
    )
    # #4482: the duplicate-citing sibling of *already_done_results* above —
    # same "run before `sweep()` sees *rows*, dry_run is read-only not a
    # hard skip" posture, gated by the SAME *auto_close_already_done*
    # fleet-wide opt-in (a sibling evidence/verification shape for the
    # same policy, not a second knob). *exclude=already_done_closed_keys*
    # so this pass never re-reads/re-verifies a row the pass above already
    # closed this round.
    duplicate_results: list[dict] = []
    if auto_close_already_done and mechanical_causes is None:
        try:
            duplicate_results = duplicate_verify_sweep(
                rows, config=config, dry_run=dry_run, exclude=already_done_closed_keys,
            )
        except Exception:  # noqa: BLE001 — advisory, same posture as every
            # other best-effort pass in this function: a failed attempt
            # this round never takes the rest of this report down, and the
            # row stays exactly as `drive_queue_rows` found it for the next
            # sweep (or an operator) to act on.
            _log.warning(
                "board-doctor: duplicate verify sweep failed this round",
                exc_info=True,
            )
    # Same "withdraw only what this round confirmed" rule as
    # *already_done_closed_keys* above.
    duplicate_closed_keys = frozenset(
        (outcome["repo"], outcome["issue"])
        for outcome in duplicate_results
        if outcome.get("action") == "closed"
    )
    premise_refusal_closed_keys = already_done_closed_keys | duplicate_closed_keys
    # #4507: the timestamp-comparison sibling of *already_done_results*/
    # *duplicate_results* above — same "run before `sweep()` sees *rows*,
    # dry_run is read-only not a hard skip" posture, gated by its OWN
    # fleet-wide switch (*rescope_clear_dispatch*, no per-repo opt-in: see
    # this function's own docstring for why). *exclude=premise_refusal_
    # closed_keys* so this never clears+requeues an issue either pass above
    # just closed this round.
    rescope_clear_results: list[dict] = []
    if rescope_clear_dispatch and mechanical_causes is None:
        try:
            rescope_clear_results = rescope_clear_sweep(
                rows, config=config, board=board, dry_run=dry_run,
                exclude=premise_refusal_closed_keys,
            )
        except Exception:  # noqa: BLE001 — advisory, same posture as every
            # other best-effort pass in this function: a failed attempt
            # this round never takes the rest of this report down, and the
            # row stays exactly as `drive_queue_rows` found it for the next
            # sweep (or an operator) to act on.
            _log.warning(
                "board-doctor: rescope clear sweep failed this round",
                exc_info=True,
            )
    # Same "withdraw only what this round confirmed" rule as
    # *already_done_closed_keys*/*duplicate_closed_keys* above — but this
    # row is not gone (the issue is not closed, it is requeued), so it is
    # tracked SEPARATELY from *premise_refusal_closed_keys* even though the
    # row walk below drops both the same way (see that walk's own comment).
    rescope_cleared_keys = frozenset(
        (outcome["repo"], outcome["issue"])
        for outcome in rescope_clear_results
        if outcome.get("action") == "requeued"
    )
    # #4562: the cited-prerequisite sibling of *rescope_clear_results*
    # above — same "run before `sweep()` sees *rows*, never a hard `dry_run`
    # skip" posture, gated by its OWN fleet-wide switch
    # (*prerequisite_recheck_dispatch*, no per-repo opt-in: see this
    # function's own docstring for why). *exclude=premise_refusal_closed_
    # keys | rescope_cleared_keys* so this never re-acts on a key any of
    # the three earlier premise-refusal passes already resolved this round.
    prerequisite_recheck_results: list[dict] = []
    if prerequisite_recheck_dispatch and mechanical_causes is None:
        try:
            prerequisite_recheck_results = prerequisite_recheck_sweep(
                rows, config=config, board=board, dry_run=dry_run,
                exclude=premise_refusal_closed_keys | rescope_cleared_keys,
            )
        except Exception:  # noqa: BLE001 — advisory, same posture as every
            # other best-effort pass in this function: a failed attempt
            # this round never takes the rest of this report down, and the
            # row stays exactly as `drive_queue_rows` found it for the next
            # sweep (or an operator) to act on.
            _log.warning(
                "board-doctor: prerequisite recheck sweep failed this round",
                exc_info=True,
            )
    # Same "withdraw only what this round confirmed" rule as
    # *rescope_cleared_keys* above.
    prerequisite_recheck_confirmed_keys = frozenset(
        (outcome["repo"], outcome["issue"])
        for outcome in prerequisite_recheck_results
        if outcome.get("action") == "requeued"
    )
    # #4048: run the Apply+Refund+requeue attempt BEFORE `sweep()` sees
    # *rows* at all — never after, unlike *conflict_fix_ceiling_sweep*
    # (which only ever waits on live CI, never mutates a second git
    # checkout) — a hard `dry_run` skip, same reasoning as that pass's own
    # posture but one notch stricter: this one commits outside the board
    # entirely, so a dry-run caller must see zero mutation there.
    config_drift_fix_results: list[dict] = []
    if config_drift_autofix_apply and mechanical_causes is None and not dry_run:
        try:
            config_drift_fix_results = config_drift_fix_sweep(
                config_drift_candidates(board, config), config=config,
            )
        except Exception:  # noqa: BLE001 — advisory, same posture as the
            # other best-effort passes in this function: a failed attempt
            # this round never takes the rest of this report down, and the
            # row stays exactly as `config_drift_rows` found it for the
            # next sweep to retry.
            _log.warning(
                "board-doctor: config-drift autofix sweep failed this round",
                exc_info=True,
            )
    # Only a key THIS round's attempt actually confirmed `requeued=True`
    # is withdrawn from the ordinary alert path below — never every
    # opted-in candidate regardless of outcome (#4036 review: pulling a
    # row out on a merely-attempted, not confirmed-resolved, action makes
    # its escalation vanish and dismisses any live one). A failed/refused
    # attempt leaves its row exactly where `config_drift_rows` put it, so
    # the alert tier's one-line-patch message still reaches a human.
    config_drift_resolved_keys = frozenset(
        f"{outcome['repo']}#{outcome['issue']}"
        for outcome in config_drift_fix_results
        if outcome.get("requeued")
    )
    for r in rows:
        if r.cause == CAUSE_MERGED_PARTIAL:
            continue
        if (
            r.cause == CAUSE_BRANCH_MERGED_GUARD
            and auto_refile
            and _branch_merged_guard_row_opted_in(r, config)
        ):
            refile_rows.append(r)
            continue
        if (
            r.cause == queue_diagnose.CAUSE_CONFIG_DRIFT
            and r.key in config_drift_resolved_keys
        ):
            continue
        if r.cause == queue_diagnose.CAUSE_CI_PENDING and r.queue == "drive-queue":
            from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

            parsed = _parse_row_key(r.key)
            if parsed is not None and parsed in ceiling_pending_keys:
                other_rows.append(replace(r, suppressed=True))
                continue
        if r.cause == queue_diagnose.CAUSE_INTEGRATION_RED and r.queue == "drive-queue":
            from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

            parsed = _parse_row_key(r.key)
            if parsed is not None and parsed in base_sync_fix_keys:
                other_rows.append(replace(r, suppressed=True))
                continue
        if (
            r.cause == queue_diagnose.CAUSE_PREMISE_REFUSAL
            and r.queue == "drive-queue"
        ):
            from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

            parsed = _parse_row_key(r.key)
            if parsed is not None and (
                parsed in premise_refusal_closed_keys
                or parsed in rescope_cleared_keys
                or parsed in prerequisite_recheck_confirmed_keys
            ):
                # #4261/#4482: the issue is closed and the drive-queue row
                # is gone — dropped entirely, same as `CAUSE_MERGED_PARTIAL`/
                # `CAUSE_BRANCH_MERGED_GUARD` above, never `suppressed=True`
                # (there is no row left for a later sweep to un-suppress).
                # `premise_refusal_closed_keys` unions BOTH premise-refusal
                # sweeps' own closed keys (already-done evidence, #4261;
                # duplicate-citation evidence, #4482) — one row can only
                # ever be closed by one of the two, but the row walk here
                # does not need to know which.
                #
                # #4507/#4562: `rescope_cleared_keys`/`prerequisite_recheck_
                # confirmed_keys` drop the SAME way even though the issue is
                # not closed — `run_rescope_clear_sweep`/`run_prerequisite_
                # recheck_sweep` already removed+re-added this exact row
                # this round, so the `StuckRow` *rows* carries for it here
                # is already stale (a brand-new, `waiting` queue entry now
                # sits at this key, with no stuck history of its own yet);
                # nothing is left here for the alert tier to page on, or
                # for a later sweep to un-suppress. An `ACTION_PREREQUISITE_
                # UNVERIFIED` outcome is deliberately NOT in either
                # withdrawal set — that row falls through to the ordinary
                # alert path below exactly as before, per this sweep's own
                # "leave the row exactly where the ordinary alert tier
                # found it" contract.
                continue
        other_rows.append(r)
    if mechanical_causes is not None:
        other_rows = [r for r in other_rows if r.cause in mechanical_causes]
        followthrough_rows = []
        refile_rows = []
    resolved_capacity_check = (
        default_investigate_capacity(config)
        if capacity_check is _CAPACITY_CHECK_UNSET
        else capacity_check
    )

    routed_alert_dispatcher = alert_dispatcher
    if alert_dispatcher is not None:

        def _route_alert(row: StuckRow) -> bool | str:
            """#4039: an :data:`IDLE_FLEET_ROOT_QUEUE` row never goes
            through *alert_dispatcher* (``board_doctor_policy.
            escalation_alert_dispatcher`` in production) — that writer
            keys `drive_escalations` on ``(repo, issue)`` alone, and the
            root's OWN ordinary ``queue="drive-queue"`` row already owns
            that exact slot for the SAME cause, so a second writer there
            would almost always find itself "covered" and skip —
            precisely the quiet window this cause exists to page
            through. :func:`coord.notify.post_idle_fleet_root_alert`
            posts to the root issue directly instead, an independent
            channel with no such collision. Every other queue keeps
            going through *alert_dispatcher* exactly as before — and
            *alert_dispatcher* being ``None`` (the no-op default) is left
            completely untouched above, so `sweep`'s own ``"no-dispatcher"``
            bookkeeping for that case is unaffected by this routing.
            """
            if row.queue == IDLE_FLEET_ROOT_QUEUE:
                from coord import notify  # noqa: PLC0415

                return notify.post_idle_fleet_root_alert(row)
            return alert_dispatcher(row)

        routed_alert_dispatcher = _route_alert

    report = sweep(
        other_rows,
        tier_of=tier_of,
        auto_dispatchers=auto_dispatchers,
        alert_dispatcher=routed_alert_dispatcher,
        dry_run=dry_run,
        convergence_limit=convergence_limit,
        escalation_resolver=escalation_resolver,
        capacity_check=resolved_capacity_check,
        convergence_bypass=convergence_bypass,
        clear_absent_rows=mechanical_causes is None,
        log_retention_days=getattr(board_doctor_cfg, "log_retention_days", None),
        backoff_initial_hours=getattr(board_doctor_cfg, "backoff_initial_hours", None),
        backoff_cap_hours=getattr(board_doctor_cfg, "backoff_cap_hours", None),
        outcome_grace_hours=getattr(board_doctor_cfg, "outcome_grace_hours", None),
        counter_namespace=(
            MECHANICAL_SWEEP_COUNTER_NAMESPACE if mechanical_causes is not None else None
        ),
    )
    # `sweep()` already set `report.rows_observed = len(other_rows)` (the
    # *rows* it was actually handed) — only the unfiltered call needs
    # correcting here, to the FULL walk (`rows`, before the mechanical
    # filter/`merged-partial` split above), so "nothing stuck" keeps
    # meaning the whole board, not just this call's own narrowed subset.
    if mechanical_causes is None:
        report.rows_observed = len(rows)
    report.config_drift_fix = config_drift_fix_results
    report.base_sync_fix_ceiling_dispatch = base_sync_fix_results
    report.already_done_verify = already_done_results
    report.duplicate_verify = duplicate_results
    report.rescope_clear = rescope_clear_results
    report.prerequisite_recheck = prerequisite_recheck_results
    report.merged_partial_remainder_done = merged_partial_remainder_done_results
    if followthrough and followthrough_rows:
        try:
            report.followthrough = followthrough_sweep(
                followthrough_rows, config=config, board=board, dry_run=dry_run,
            )
        except Exception:  # noqa: BLE001 — advisory, same posture as the
            # refile-close/predicted-after-edges passes below (#4215): a
            # per-row failure inside `run_followthrough_sweep` is already
            # contained there and never reaches here, but this is the
            # outer belt for anything upstream of that row loop (reading
            # the decision log for `already_rejected_unchanged`, building
            # the board when none was passed, …) — one bad round must still let
            # every OTHER pass in this function run and the CLI exit 0.
            _log.warning(
                "board-doctor: merged-partial follow-through sweep failed "
                "this round", exc_info=True,
            )
    if auto_refile and refile_rows:
        report.refile = refile_sweep(
            refile_rows, config=config, board=board, dry_run=dry_run,
        )
    if conflict_fix_ceiling_requeue and ceiling_pending_keys and not dry_run:
        # #4036: `dry_run` is a hard skip (never `conflict_fix_ceiling_
        # sweep(..., dry_run=...)`) because, unlike *followthrough_sweep*/
        # *refile_sweep*, this pass has no dry-run mode of its own — it
        # always probes live and, on a confirmed-green verdict, always
        # mutates the drive queue. A dry-run caller (`coord board-doctor
        # sweep --dry-run`) must see zero mutation, not a best-effort one.
        try:
            report.conflict_fix_ceiling_pending = conflict_fix_ceiling_sweep(
                rows, config=config,
            )
        except Exception:  # noqa: BLE001 — advisory, same posture as the
            # refile-close/predicted-after-edges passes just below: a
            # failed requeue attempt this round never takes the rest of
            # this report down, and the row stays ceiling-blocked
            # (unchanged) for the next sweep to retry.
            _log.warning(
                "board-doctor: conflict-fix ceiling-pending requeue sweep "
                "failed this round",
                exc_info=True,
            )
    if auto_refile and mechanical_causes is None:
        try:
            report.refile_closed = refile_close_sweep(config=config, dry_run=dry_run)
        except Exception:  # noqa: BLE001 — advisory only
            # Same posture as *predicted_after_edges_sweep* just below: a
            # failed pending-close check never takes the rest of this
            # report down, and the pending state it reads is durable (the
            # decision log), so a skipped round just means the close
            # happens next sweep.
            _log.warning(
                "board-doctor: pending refile-close sweep failed this round",
                exc_info=True,
            )
    if drop_predicted_after_edges and mechanical_causes is None:
        try:
            report.dropped_predicted_after_edges = predicted_after_edges_sweep(
                dry_run=dry_run, config=config,
            )
        except Exception:  # noqa: BLE001 — advisory, see docstring
            _log.warning(
                "board-doctor: predicted after= edge sweep failed this round",
                exc_info=True,
            )
    if hold_merged_partial_dependents and mechanical_causes is None:
        try:
            report.held_merged_partial_dependents = merged_partial_dependent_hold_sweep(
                dry_run=dry_run, config=config,
            )
        except Exception:  # noqa: BLE001 — advisory, see docstring
            _log.warning(
                "board-doctor: merged-partial dependent hold sweep failed this round",
                exc_info=True,
            )
    if discover_relatedness_clusters_sweep and mechanical_causes is None:
        try:
            report.relatedness_clusters = relatedness_cluster_sweep(config=config)
        except Exception:  # noqa: BLE001 — advisory, see docstring
            _log.warning(
                "board-doctor: relatedness-cluster discovery sweep failed this round",
                exc_info=True,
            )
    if verify_pending_upstream_gaps and mechanical_causes is None:
        try:
            report.pending_upstream_gap_verify = pending_upstream_gap_verify_sweep(
                dry_run=dry_run, config=config,
            )
        except Exception:  # noqa: BLE001 — advisory, see docstring
            _log.warning(
                "board-doctor: pending upstream-gap verification sweep failed this round",
                exc_info=True,
            )
    if auto_file_coord_bugs and mechanical_causes is None and not dry_run:
        try:
            report.coord_bug_autofile = coord_bug_autofile_sweep(config=config)
        except Exception:  # noqa: BLE001 — advisory, see docstring
            _log.warning(
                "board-doctor: coordinator-bug auto-file sweep failed this round",
                exc_info=True,
            )
    if mechanical_causes is None:
        try:
            report.stuck_finalizing_healed = stuck_finalizing_heal_sweep(
                config=config, dry_run=dry_run,
            )
        except Exception:  # noqa: BLE001 — advisory, see docstring
            _log.warning(
                "board-doctor: stuck-finalizing heal sweep failed this round",
                exc_info=True,
            )
    return report


#: :func:`sweep`'s *counter_namespace* for :func:`run_test_failure_edge_sweep`
#: — keeps the failure-edge pass's convergence counter separate from both the
#: plain hourly call's and :data:`MECHANICAL_SWEEP_COUNTER_NAMESPACE`'s, for
#: the same reason that one is separate: the edge pass fires on a drive-queue
#: tick's cadence (minutes), so sharing a counter with the hourly sweep would
#: burn :data:`CONVERGENCE_LIMIT` for these causes far faster than the hourly
#: call expects.
TEST_FAILURE_EDGE_COUNTER_NAMESPACE = "test-failure-edge"

#: The only causes :func:`run_test_failure_edge_sweep` ever acts on — exactly
#: what :func:`_reclassify_test_failed` mints from a failing Test leg's own
#: evidence. A row the failure-edge walk classifies as anything else is
#: dropped: this pass exists to answer the Test-failure/ceiling edge, and
#: every other cause remains the hourly sweep's to decide.
TEST_FAILURE_EDGE_CAUSES = frozenset({CAUSE_TEST_FAILED, CAUSE_TEST_FAILED_AT_CEILING})


def run_test_failure_edge_sweep(
    *,
    config,
    keys: Collection[tuple[str, int]],
    tier_of: Callable[[str], str] = default_tier_of,
    auto_dispatchers: Mapping[str, Callable[[StuckRow], bool]] | None = None,
    alert_dispatcher: Callable[[StuckRow], bool | str] | None = None,
    dry_run: bool = False,
    convergence_limit: int = CONVERGENCE_LIMIT,
    capacity_check: Callable[[StuckRow], bool] | _CapacityCheckUnset | None = (
        _CAPACITY_CHECK_UNSET
    ),
) -> SweepReport:
    """The failure-EDGE entry point: classify and dispatch for the handful of
    ``(repo, issue)`` pairs *keys* names, right now, on the tick that
    produced them — not on the hourly :func:`run_sweep` timer.

    *keys* is the whole scope of this call. A drive-queue tick passes the
    rows it ITSELF just blocked on the #2972 fix-round ceiling
    (:func:`coord.drive_queue.ceiling_block_failure_edges`), so a row's
    branch-specific Test failure reaches the investigate tier minutes after
    the block instead of up to an hour later. An empty *keys* returns an
    empty report without reading the board at all, so a tick that blocked
    nothing pays nothing.

    The walk itself is :func:`_collect_rows_with_board` with
    ``resolve_test_failure_evidence=True`` — the same resolution
    :func:`run_sweep`'s plain call uses, so the edge pass and the hourly
    pass classify a given row identically. Its result is then narrowed
    twice before :func:`sweep` sees it: to *keys*, and to
    :data:`TEST_FAILURE_EDGE_CAUSES`. Both narrowings matter — a row this
    tick did not block is not this call's business, and a row whose cause
    is anything but the two the failing Test leg's own evidence mints is
    the hourly sweep's to decide.

    ``clear_absent_rows=False`` and :data:`
    TEST_FAILURE_EDGE_COUNTER_NAMESPACE` are forced for the same reasons
    :func:`run_sweep`'s *mechanical_causes* call forces its own: this row
    set is a deliberate subset, so a row outside it must never be read as
    "resolved" and have its counter wiped, and this pass's far tighter
    cadence must not burn the convergence budget the hourly call relies on.
    That is also why there is no *escalation_resolver* parameter here, the
    one keyword :func:`run_sweep` takes that this function does not:
    :func:`sweep` only ever consults it from inside the absent-row cleanup
    ``clear_absent_rows=False`` switches off, so accepting one would
    promise a dismissal this call can never make.

    Dispatch policy is entirely *tier_of*/*auto_dispatchers*/
    *alert_dispatcher*'s — in production `coord.board_doctor_policy`'s, the
    same callbacks the hourly sweep passes. :data:`CAUSE_TEST_FAILED` and
    :data:`CAUSE_TEST_FAILED_AT_CEILING` are both registered on the
    investigate tier there, so an eligible row gets ONE fix-it leg
    (`_investigate`'s own in-flight check, ceiling check and per-repo
    opt-in all still apply, unchanged), and a row that is not eligible —
    a ``substantive`` triage verdict at the ceiling, say — falls through to
    that function's single alert instead. This function adds no policy of
    its own.
    """
    scope = {tuple(key) for key in keys}
    if not scope:
        return SweepReport(
            sweep_id=f"test-failure-edge-{_utcnow().strftime('%Y%m%dT%H%M%SZ')}",
            dry_run=dry_run,
        )

    from coord.drive_queue import parse_key as _parse_row_key  # noqa: PLC0415

    rows, _board = _collect_rows_with_board(
        config=config,
        trigger="board-doctor-test-failure-edge",
        resolve_test_failure_evidence=True,
        dry_run=dry_run,
    )
    edge_rows = [
        row
        for row in rows
        if row.queue == "drive-queue"
        and row.cause in TEST_FAILURE_EDGE_CAUSES
        and _parse_row_key(row.key) in scope
    ]
    board_doctor_cfg = getattr(config, "board_doctor", None)
    report = sweep(
        edge_rows,
        tier_of=tier_of,
        auto_dispatchers=auto_dispatchers,
        alert_dispatcher=alert_dispatcher,
        dry_run=dry_run,
        convergence_limit=convergence_limit,
        capacity_check=(
            default_investigate_capacity(config)
            if capacity_check is _CAPACITY_CHECK_UNSET
            else capacity_check
        ),
        clear_absent_rows=False,
        log_retention_days=getattr(board_doctor_cfg, "log_retention_days", None),
        backoff_initial_hours=getattr(board_doctor_cfg, "backoff_initial_hours", None),
        backoff_cap_hours=getattr(board_doctor_cfg, "backoff_cap_hours", None),
        outcome_grace_hours=getattr(board_doctor_cfg, "outcome_grace_hours", None),
        counter_namespace=TEST_FAILURE_EDGE_COUNTER_NAMESPACE,
    )
    return report


#: The cause minted for an open PR whose drive-queue row is terminally
#: ``failed`` with no recorded reason — :func:`run_open_pr_stall_sweep`'s
#: one auto-tier cause. Mapped to :data:`TIER_AUTO` by
#: :func:`_open_pr_stall_tier_of`, so :func:`sweep` hands it to
#: :func:`_default_open_pr_stall_redispatch` while under its
#: convergence limit.
CAUSE_OPEN_PR_STALL_NO_REASON = "open-pr-stall-terminal-no-reason"

#: The cause minted for an open PR whose drive-queue row is terminally
#: ``failed`` WITH a recorded reason — mapped to :data:`TIER_ALERT`, so a
#: human sees the reason instead of an automatic retry.
CAUSE_OPEN_PR_STALL_WITH_REASON = "open-pr-stall-terminal-with-reason"

#: The cause minted for an open PR whose drive-queue row is terminally
#: ``failed``, with NO recorded reason, but
#: :func:`_open_pr_stall_already_redispatched` finds this exact
#: (repo, issue) already spent its one auto re-dispatch — mapped to
#: :data:`TIER_ALERT`, same as :data:`CAUSE_OPEN_PR_STALL_WITH_REASON`:
#: a row reaching this cause has already had its one bounded chance and
#: is paged rather than redispatched a second time.
CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED = "open-pr-stall-redispatch-exhausted"

#: The cause minted when an open PR's drive-queue row is NOT already
#: terminally ``done`` (merged or issue-closed — see
#: :func:`_open_pr_stall_review_infra_row`), the issue's latest ``type=
#: "work"`` assignment finished ``status="done"`` with no verdict ever
#: propagated onto it (see :func:`_open_pr_stall_unresolved_work`), and the
#: MOST RECENT ``type="review"`` assignment for that issue finished
#: ``status="failed"`` with no verdict ever captured, AND its recorded
#: ``failure_reason`` classifies as an infra failure — disk exhaustion, a
#: runner/worker killed before it could report, a rate limit — rather than
#: anything about the diff under review. See
#: :func:`_open_pr_stall_review_infra_failure` for the classification and
#: :func:`_open_pr_stall_dead_review` for "most recent." Mapped to
#: :data:`TIER_AUTO` by :func:`_open_pr_stall_tier_of`, exactly like
#: :data:`CAUSE_OPEN_PR_STALL_NO_REASON`: a review that never reached a
#: human-meaningful verdict has nothing a retry could make worse.
CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR = "open-pr-stall-review-infra-error"

#: The cause minted for :data:`CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR`'s
#: shape once :func:`_default_open_pr_stall_already_redispatched_check`
#: (keyed to :data:`OPEN_PR_STALL_REVIEW_REDISPATCH_EVENT`) reports this
#: exact (repo, issue) already spent its one bounded review
#: re-dispatch (tracked under :data:`OPEN_PR_STALL_REVIEW_REDISPATCH_EVENT`
#: — a SEPARATE audit-log event type from the work/test cause's own, so
#: the two causes' one-bounded-chance budgets for the same issue never
#: share a ledger) — mapped to :data:`TIER_ALERT`, same posture as
#: :data:`CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED`.
CAUSE_OPEN_PR_STALL_REVIEW_REDISPATCH_EXHAUSTED = (
    "open-pr-stall-review-redispatch-exhausted"
)

#: :func:`_default_open_pr_stall_review_redispatch`'s own durable marker —
#: the review-cause sibling of :data:`OPEN_PR_STALL_REDISPATCH_EVENT`. See
#: that constant's docstring for why this bookkeeping has to live in the
#: audit log (immune to the hourly sweep's ``clear_absent_rows`` walk)
#: rather than the generic board-doctor convergence counter; the same
#: reasoning applies here verbatim, just for the review shape instead of
#: the work/test one.
OPEN_PR_STALL_REVIEW_REDISPATCH_EVENT = "open_pr_stall_review_redispatched"

#: The cause minted when an open PR's drive-queue row is terminally
#: :data:`~coord.drive_queue.STATE_FAILED` and its frozen ``last_reason``
#: is a CI-gate reason (:func:`coord.merge_queue.is_ci_infra_reason` — a
#: failing check the merge gate's own #1892 auto-rerun already found
#: verdictless, i.e. unrelated to the diff — or
#: :func:`coord.merge_queue.is_ci_failed_reason` — a plain terminal
#: ``checks failed`` reading) — see :func:`_open_pr_stall_ci_rerun_row`.
#: By the time either reason reaches this row, every in-queue bounded
#: retry :mod:`coord.merge_queue`'s own ``process()`` already runs for it
#: (#1892's infra auto-rerun, #2252's one-shot flake re-check) is spent —
#: the remaining candidates still worth ONE more cheap `gh run rerun
#: --failed` are exactly the two quadraui#1942 named: a job that never
#: said anything about the code, or one that failed for a reason outside
#: the diff entirely (release ordering — a dependency published after
#: this run started). Mapped to :data:`TIER_AUTO` by
#: :func:`_open_pr_stall_tier_of`, exactly like
#: :data:`CAUSE_OPEN_PR_STALL_NO_REASON`.
CAUSE_OPEN_PR_STALL_CI_RERUN = "open-pr-stall-ci-rerun"

#: The cause minted for :data:`CAUSE_OPEN_PR_STALL_CI_RERUN`'s shape once
#: :func:`_default_open_pr_stall_already_redispatched_check` (keyed to
#: :data:`OPEN_PR_STALL_CI_RERUN_EVENT`) reports this exact (repo, issue)
#: already spent its one bounded CI rerun — mapped to :data:`TIER_ALERT`,
#: same posture as :data:`CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED`.
CAUSE_OPEN_PR_STALL_CI_RERUN_EXHAUSTED = "open-pr-stall-ci-rerun-exhausted"

#: :func:`_default_open_pr_stall_ci_rerun`'s own durable marker — the
#: CI-rerun sibling of :data:`OPEN_PR_STALL_REDISPATCH_EVENT`/
#: :data:`OPEN_PR_STALL_REVIEW_REDISPATCH_EVENT`. Lives in the audit log
#: for the identical reason those two do (immune to the hourly sweep's
#: ``clear_absent_rows`` walk — see :data:`OPEN_PR_STALL_REDISPATCH_EVENT`'s
#: docstring) and keeps its own ledger so the three causes' one-bounded-
#: chance budgets for the same issue never share one.
OPEN_PR_STALL_CI_RERUN_EVENT = "open_pr_stall_ci_reran"

#: The cause minted for an open PR on an ``issue-{N}-*`` branch with NO
#: REAL `coord` board assignment tracking it — neither ``board.active`` nor
#: ``board.completed`` has a work-like row (:func:`coord.claim.
#: tracked_work_like_assignment`, #4463) for this exact (repo, issue,
#: branch) (#4455). This is the
#: claude-coordinator #4446/#4448 shape the parent issue names: a PR opened
#: outside `coord` entirely, so nothing ever enqueued it and the merge
#: queue never sees it. Mapped to :data:`TIER_AUTO` by
#: :func:`_open_pr_stall_tier_of` — :func:`_default_open_pr_stall_adopt`
#: adopts the branch as a `done` work assignment (the SAME
#: :func:`coord.claim.adopt_remote_branch_claim` primitive that call site
#: already uses), so the ordinary review/smoke/merge-queue auto-dispatch
#: loop picks it up from there with no new pipeline machinery downstream of
#: that one write. Minted only when :data:`CAUSE_OPEN_PR_STALL_NO_
#: ASSIGNMENT_UNADOPTABLE`'s own precondition does NOT hold — see that
#: constant.
CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT = "open-pr-stall-no-assignment"

#: :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT`'s exact shape, EXCEPT no
#: configured machine declares this repo in its own ``repos``
#: (:meth:`coord.models.Machine.can_work_on`) — adoption needs a real,
#: configured machine name to satisfy the schema
#: :func:`coord.claim.adopt_remote_branch_claim`'s own docstring describes
#: as a fiction (nothing actually dispatches there), and re-sweeping
#: changes nothing about the fleet's own machine roster. Mapped to
#: :data:`TIER_ALERT`: a cause :func:`_default_open_pr_stall_adopt` could
#: never complete is paged immediately rather than spun against
#: *convergence_limit* for no reason.
CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_UNADOPTABLE = "open-pr-stall-no-assignment-unadoptable"

#: :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT`'s exact shape, EXCEPT the PR's
#: head branch does not live on this repo's own remote at all —
#: ``github_ops.list_open_prs``'s ``isCrossRepository`` is ``true`` (a fork
#: PR), so ``headRefName`` matching ``issue-{N}-*`` is coincidence, not
#: evidence of a `coord`-shaped branch on *this* repo. Adoption must NEVER
#: run here: :func:`coord.claim.adopt_remote_branch_claim`'s own contract
#: assumes ``issue-{N}-*`` "already exists on the remote" (this repo's
#: remote), and feeding an outside contributor's diff to fleet review/test
#: legs (`claude -p` with tool access) with no human in the loop is a
#: prompt-injection and code-execution surface, not a mechanical action to
#: ever auto-run (#4455 review). Mapped to :data:`TIER_ALERT`, same as
#: :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_UNADOPTABLE` — this is paged,
#: never auto-actioned, regardless of whether a capable machine exists.
CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_CROSS_REPO = "open-pr-stall-no-assignment-cross-repo"

#: :func:`_default_open_pr_stall_adopt`'s own durable marker, recorded only
#: once the adopted row is CONFIRMED present on a post-write re-read
#: (#2096: a reported success must come from an observation taken after
#: the action, never the mere absence of an exception) — purely for
#: operator visibility in ``coord audit``. Never read back by any
#: ``already_*`` check: unlike the redispatch/CI-rerun causes, a confirmed
#: adopt gives the issue a real, work-like board assignment on this exact
#: branch, so the very next sweep's own :func:`coord.claim.
#: tracked_work_like_assignment` lookup stops minting
#: :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT` for it at all — there is
#: nothing here for the hourly sweep's ``clear_absent_rows`` walk to wipe
#: that this sweep's own correctness depends on.
OPEN_PR_STALL_NO_ASSIGNMENT_ADOPTED_EVENT = "open_pr_stall_adopted"

#: :func:`sweep`'s *counter_namespace* for :func:`run_open_pr_stall_sweep` —
#: its own independent convergence budget, isolated from the hourly
#: :func:`run_sweep` call and every other namespaced caller, so this
#: sweep's cadence never borrows (or exhausts) a counter another pass
#: relies on for the same drive-queue key.
#:
#: This counter is NOT what bounds :data:`CAUSE_OPEN_PR_STALL_NO_REASON`
#: to exactly one auto re-dispatch — see
#: :data:`OPEN_PR_STALL_REDISPATCH_EVENT` for why that bound has to live
#: somewhere the hourly sweep's ``clear_absent_rows`` housekeeping can
#: never touch.
OPEN_PR_STALL_COUNTER_NAMESPACE = "open-pr-stall"

#: The :mod:`coord.audit` ``event_type`` :func:`_default_open_pr_stall_
#: redispatch` records on every CONFIRMED auto re-dispatch — the durable
#: memory :func:`_open_pr_stall_already_redispatched` reads back to decide
#: whether a reason-less terminal failure has already spent its one bounded
#: re-dispatch.
#:
#: Deliberately NOT the generic board-doctor convergence counter every
#: other cause in this module relies on (:data:`OPEN_PR_STALL_COUNTER_
#: NAMESPACE` above). That counter lives in the same ``board_doctor_*``
#: state :func:`sweep`'s ``clear_absent_rows`` walk prunes once a row's
#: real key stops appearing in a sweep's own ``rows`` — which is exactly
#: what happens here: the FIRST re-dispatch puts the row back on the
#: drive queue, where it sits ``waiting``/``running`` (not stuck, so
#: absent from both this sweep's own walk and the hourly
#: :func:`run_sweep` call's) for however long the re-dispatched leg
#: itself takes to run — routinely well over an hour. The next hourly
#: sweep's clear loop (board_doctor.py's ``sweep()``, the loop over
#: ``state.board_doctor_tracked_rows()``) then wipes this sweep's
#: namespaced counter for that key, because nothing currently stuck
#: proves the row is still "present." If the re-dispatched leg then fails
#: again with no reason, the wiped counter reads ``count=1`` again instead
#: of ``2``, and the row is re-dispatched forever instead of paged on its
#: second occurrence. An audit-log row is immune to that walk — it lives
#: in a completely different table that ``clear_absent_rows`` never
#: reads or writes — so it is what actually makes "one bounded
#: re-dispatch, then page" durable.
OPEN_PR_STALL_REDISPATCH_EVENT = "open_pr_stall_redispatched"

#: How far back :func:`_open_pr_stall_already_redispatched` looks for a
#: prior :data:`OPEN_PR_STALL_REDISPATCH_EVENT` on the SAME (repo, issue)
#: before concluding this entry's one bounded re-dispatch is already
#: spent. Bounded, rather than forever, so a genuinely NEW episode for the
#: same issue number — the PR this fired for eventually merged or closed,
#: and a later, unrelated attempt opens a fresh PR for the same issue
#: number — is not permanently locked out of its own chance at the one
#: bounded re-dispatch by an old, unrelated event. 72h comfortably covers
#: the shape this sweep exists for (a re-dispatched work/test leg failing
#: again, which routinely takes hours, never weeks) while being far
#: longer than the hourly cadence that would otherwise wipe a same-table
#: counter.
OPEN_PR_STALL_REDISPATCH_MEMORY_HOURS = 72.0


def _open_pr_stall_already_redispatched(
    repo_name: str, issue_number: int, *, since: float,
    event_type: str = OPEN_PR_STALL_REDISPATCH_EVENT,
) -> bool:
    """Whether :func:`_default_open_pr_stall_redispatch` already recorded a
    CONFIRMED auto re-dispatch for *repo_name*/*issue_number* at or after
    *since* (an epoch-seconds cutoff — see
    :data:`OPEN_PR_STALL_REDISPATCH_MEMORY_HOURS`).

    *event_type* defaults to :data:`OPEN_PR_STALL_REDISPATCH_EVENT` — the
    work/test cause's own marker — but
    :func:`_default_open_pr_stall_review_redispatch` reuses this SAME
    function with :data:`OPEN_PR_STALL_REVIEW_REDISPATCH_EVENT` instead, so
    the two causes' one-bounded-chance bookkeeping shares one
    implementation and never drifts apart while still keeping separate
    ledgers per (repo, issue).

    Reads :func:`coord.audit.query_audit_log` directly — a durable table
    :func:`sweep`'s own ``clear_absent_rows`` housekeeping never reads or
    writes — rather than the generic board-doctor convergence counter
    every other cause in this module relies on, because this specific
    decision must survive the hourly sweep clearing that counter out from
    under a row that spends the whole window between its re-dispatch and
    its next failure sitting in a non-stuck state. See
    :data:`OPEN_PR_STALL_REDISPATCH_EVENT`'s docstring for the full
    repro this closes.
    """
    from coord.audit import query_audit_log  # noqa: PLC0415

    result = query_audit_log(
        event_type=event_type,
        repo=repo_name,
        issue=issue_number,
        since=since,
        limit=1,
    )
    return bool(result.get("entries"))


def _open_pr_stall_branch_issue_number(branch: str) -> int | None:
    """N from an ``issue-{N}-*`` branch name, or ``None`` for anything else.

    Delegates to :func:`coord.reconcile._extract_issue_number` — the same
    regex the stale-PR sweep already uses to answer "is this a coord-
    managed branch" — so the two sweeps that both walk
    ``github_ops.list_open_prs`` never disagree about which PRs are
    theirs to look at.
    """
    from coord.reconcile import _extract_issue_number  # noqa: PLC0415

    return _extract_issue_number(branch)


def _open_pr_stall_merge_checks_pending(
    repo_name: str, issue_number: int, *, queue_items: Sequence[Any],
) -> bool:
    """Whether *repo_name*/*issue_number* already has a LIVE merge-queue
    entry — one in :data:`coord.merge_queue.LIVE_QUEUE_STATES` (``pending``,
    ``merging``, or ``conflict``).

    These are exactly the states the daemon's own ``_auto_drain_tick``
    reads and mutates on every tick (``pending`` is the set it evaluates
    for ``READY``; ``conflict`` is what its own reconcile step re-tests).
    :func:`open_pr_stall_rows` skips any row this is true for, so the two
    sweeps never act on the same row in the same window.
    """
    from coord.merge_queue import LIVE_QUEUE_STATES  # noqa: PLC0415

    return any(
        item.repo_name == repo_name
        and item.issue_number == issue_number
        and item.state in LIVE_QUEUE_STATES
        for item in queue_items
    )


def _open_pr_stall_dead_review(
    repo_name: str, issue_number: int, *, board: Board,
) -> Assignment | None:
    """The MOST RECENTLY dispatched ``type="review"`` assignment for
    (*repo_name*, *issue_number*), when it is the exact dead shape
    :data:`CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR` exists to catch:
    finished ``status="failed"`` with no verdict ever captured.

    Picking the most recent one (by ``dispatched_at``) matters — an issue
    can carry several review assignments across its own fix-round history,
    and only the newest tells us whether the PR is CURRENTLY stalled
    behind a dead review. An older dead review a later one has already
    superseded (that later one approved, requested changes, or is still
    running) must never re-trigger this cause.

    ``None`` for an issue with no review assignment at all, or whose most
    recent one is not this exact dead shape (approved, rejected, still
    running, or already waiting to be picked up).
    """
    candidates = [
        a
        for a in (*board.active, *board.completed)
        if a.repo_name == repo_name
        and a.issue_number == issue_number
        and a.type == "review"
    ]
    if not candidates:
        return None
    latest = max(candidates, key=lambda a: a.dispatched_at or 0.0)
    if latest.status != "failed" or latest.review_verdict is not None:
        return None
    return latest


def _open_pr_stall_unresolved_work(
    repo_name: str, issue_number: int, *, board: Board,
) -> Assignment | None:
    """The MOST RECENTLY dispatched ``type="work"`` assignment for
    (*repo_name*, *issue_number*), when it is still UNRESOLVED: finished
    ``status="done"`` with no verdict ever propagated onto it
    (``review_verdict is None`` — :func:`coord.auto_loop.
    propagate_review_verdict` is what stamps this field onto the work row
    once ANY review for it actually reaches a verdict, approve or
    request-changes).

    :func:`_open_pr_stall_review_infra_row` needs this as a SEPARATE
    precondition from :func:`_open_pr_stall_dead_review` — the dead review
    alone only proves the most recent review attempt died; this proves the
    pipeline's current head is still sitting on that unresolved work leg,
    rather than having already moved on (a later fix round's own work leg
    superseding it, or a verdict landing by some other path while an older
    review assignment's row still reads ``failed``).

    Taking the most recent work assignment (by ``dispatched_at``) matters
    for the same reason :func:`_open_pr_stall_dead_review` takes the most
    recent review — only the newest reflects the pipeline's CURRENT
    position. ``None`` for an issue with no work assignment at all, one
    whose latest is not yet ``done``, or one a review has already resolved.
    """
    candidates = [
        a
        for a in (*board.active, *board.completed)
        if a.repo_name == repo_name
        and a.issue_number == issue_number
        and a.type == "work"
    ]
    if not candidates:
        return None
    latest = max(candidates, key=lambda a: a.dispatched_at or 0.0)
    if latest.status != "done" or latest.review_verdict is not None:
        return None
    return latest


#: The exact literal `AgentServer._load_state` stamps onto `AgentAssignment
#: .error` (and from there, `coord.notify`'s fallback, onto a board
#: assignment's own `failure_reason`) when an agent restart force-fails a
#: `PENDING`/`RUNNING` assignment it finds in its own persisted state on
#: load — the owning subprocess is provably gone, but the ASSIGNMENT itself
#: may have been mid-run with a worker already dispatched. #4508: that is a
#: statement about the agent's own process management, never a verdict
#: about the work — no worker ever reported a result — so a leg that ended
#: this way must not count against the #2972/#3454 fix-round ceiling or the
#: #3847 lifetime fix-it rebudget the same way a plain failed work leg
#: would.
AGENT_RESTARTED_SUBPROCESS_LOST = "agent restarted; subprocess lost"


def leg_died_of_agent_restart(assignment: Assignment | None) -> bool:
    """True iff *assignment* ended because the agent that was running it
    restarted mid-flight and lost the subprocess (#4508) —
    :data:`AGENT_RESTARTED_SUBPROCESS_LOST` appearing in its own
    ``failure_reason``. ``False`` for ``None`` (no assignment at all) and
    for anything that did not finish ``status="failed"`` with that exact
    reason — including an ordinary work failure, which carries a real
    verdict about the code this function must never suppress.
    """
    if assignment is None or assignment.status != "failed":
        return False
    return AGENT_RESTARTED_SUBPROCESS_LOST in (assignment.failure_reason or "")


def latest_work_like_assignment_any_status(
    repo_name: str, issue_number: int, board: Board,
) -> Assignment | None:
    """The MOST RECENTLY dispatched `~coord.models.WORK_LIKE_TYPES`
    assignment for (*repo_name*, *issue_number*), in ANY status (#4508) —
    the row's own current head position, the same most-recent-by-
    ``dispatched_at`` rule :func:`_open_pr_stall_unresolved_work` already
    uses for the narrower ``status == "done"`` question above. ``None``
    for an issue with no work-like assignment at all.
    """
    from coord.models import WORK_LIKE_TYPES  # noqa: PLC0415

    candidates = [
        a
        for a in (*board.active, *board.completed)
        if a.repo_name == repo_name
        and a.issue_number == issue_number
        and (a.type or "work") in WORK_LIKE_TYPES
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda a: a.dispatched_at or 0.0)


def _open_pr_stall_review_infra_failure(reason: str | None) -> FailureClassification | None:
    """Whether *reason* — a dead review assignment's own ``failure_reason``
    — names an infra failure (disk exhaustion, a runner/worker killed
    before it could report, a rate limit, ...) rather than anything about
    the diff under review.

    Delegates to :func:`coord.failure_class.classify_failure` — the SAME
    environmental-vs-work verdict the Test-stage liveness gate already
    relies on — rather than inventing a second, board-doctor-local pattern
    match (#2096: one question, one answer).

    A usage-limit kill classifies ``is_environmental`` too but is
    deliberately excluded: re-dispatching into an account-wide exhausted
    budget only produces another corpse — the exact reasoning
    ``coord.notify``'s own ``review_failed_no_verdict`` stall-dispatch
    guard already applies before it will re-dispatch a dead review. That
    one shape is left to the reset-driven recovery already in place, never
    this sweep's bounded one-shot retry.

    Returns the classification on a match, so the caller's evidence can
    name the matched reason; ``None`` for a blank reason or a plain work
    failure (a real request-changes verdict the reviewer never managed to
    post, or no reason at all).
    """
    from coord.failure_class import KIND_USAGE_LIMIT, classify_failure  # noqa: PLC0415

    if not reason:
        return None
    classification = classify_failure(failure_reason=reason)
    if not classification.is_environmental or classification.kind == KIND_USAGE_LIMIT:
        return None
    return classification


def _open_pr_stall_review_infra_row(
    repo_name: str,
    issue_number: int,
    *,
    pr_number: Any,
    entry: QueueEntry,
    key: str,
    board: Board,
    already_redispatched: Callable[[str, int], bool],
) -> StuckRow | None:
    """The review-infra-error branch of :func:`open_pr_stall_rows`'s
    per-PR walk — see :data:`CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR`.

    Excludes only ``entry.state == STATE_DONE`` — the SAME terminal
    exclusion :func:`coord.drive_queue.may_dispatch_rework` applies before
    any rework dispatch. ``STATE_DONE`` is written exclusively by
    :mod:`coord.drive_queue`'s merge-landed path (a PR actually merged, or
    its issue closed) — never by a work leg merely finishing — so a row
    this sweep enumerates at all (every candidate here already has an
    OPEN PR, from :func:`open_pr_stall_rows`'s own ``list_open_prs`` walk)
    is essentially never ``STATE_DONE`` in practice; excluding it anyway
    keeps this classifier's own notion of "terminal" aligned with the
    dispatch path's, so the two can never disagree about whether a given
    row is reachable. Every OTHER entry state (``waiting``, ``running``,
    ``blocked``, ``failed``, ...) is eligible: the actual signal this
    branch classifies on comes from the board's own assignment history
    (:func:`_open_pr_stall_unresolved_work` and
    :func:`_open_pr_stall_dead_review`), not from this row's own ``state``
    column, which the work/test/review pipeline can leave sitting
    anywhere while the dead review itself is what is actually stuck.
    Returns ``None`` for anything that doesn't match, so the caller falls
    through to its existing checks unchanged.
    """
    from coord.drive_queue import STATE_DONE  # noqa: PLC0415

    if entry.state == STATE_DONE:
        return None
    if _open_pr_stall_unresolved_work(repo_name, issue_number, board=board) is None:
        return None
    dead_review = _open_pr_stall_dead_review(repo_name, issue_number, board=board)
    if dead_review is None:
        return None
    classification = _open_pr_stall_review_infra_failure(dead_review.failure_reason)
    if classification is None:
        return None
    exhausted = already_redispatched(repo_name, issue_number)
    cause = (
        CAUSE_OPEN_PR_STALL_REVIEW_REDISPATCH_EXHAUSTED
        if exhausted
        else CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR
    )
    evidence = (
        f"pr=#{pr_number}",
        f"review {dead_review.assignment_id} failed: {classification.reason}",
    ) + (
        (
            "already auto-redispatched this review once with no verdict "
            "recovered — not redispatching again",
        )
        if exhausted
        else ()
    )
    return StuckRow(
        queue="drive-queue",
        key=key,
        state=entry.state,
        cause=cause,
        confidence=queue_diagnose.CONFIDENCE_HIGH,
        evidence=evidence,
        fresh=True,
    )


def _open_pr_stall_ci_rerun_row(
    repo_name: str,
    issue_number: int,
    *,
    pr_number: Any,
    entry: QueueEntry,
    key: str,
    already_redispatched: Callable[[str, int], bool],
) -> StuckRow | None:
    """The CI-rerun branch of :func:`open_pr_stall_rows`'s per-PR walk —
    see :data:`CAUSE_OPEN_PR_STALL_CI_RERUN`.

    Only ever asked about a row :func:`open_pr_stall_rows` already knows
    is :data:`~coord.drive_queue.STATE_FAILED` (this function does not
    re-check *entry.state* itself — same division of labour as
    :func:`_open_pr_stall_review_infra_row`, whose caller owns that
    precondition). Classifies on *entry.last_reason* alone: ``None`` for
    a blank reason (:data:`CAUSE_OPEN_PR_STALL_NO_REASON`'s own shape) or
    one that names a work/test-leg failure rather than a CI-gate reading
    — the caller falls through to its existing
    :data:`CAUSE_OPEN_PR_STALL_WITH_REASON` handling for both.

    A match on :func:`coord.merge_queue.is_ci_rerun_candidate_reason` — a
    check the merge gate's own #1892 classifier already found verdictless
    (says nothing about the code under review), or a plain terminal
    ``checks failed`` reading — mints
    :data:`CAUSE_OPEN_PR_STALL_CI_RERUN`, UNLESS *already_redispatched*
    reports this exact (repo, issue) already spent its one bounded CI
    rerun, in which case it mints
    :data:`CAUSE_OPEN_PR_STALL_CI_RERUN_EXHAUSTED` instead — the same
    reclassify-to-the-``-exhausted``-sibling posture
    :func:`_open_pr_stall_review_infra_row` already uses.
    """
    from coord.merge_queue import is_ci_rerun_candidate_reason  # noqa: PLC0415

    reason = entry.last_reason
    if not reason or not is_ci_rerun_candidate_reason(reason):
        return None
    exhausted = already_redispatched(repo_name, issue_number)
    cause = (
        CAUSE_OPEN_PR_STALL_CI_RERUN_EXHAUSTED
        if exhausted
        else CAUSE_OPEN_PR_STALL_CI_RERUN
    )
    evidence = (f"pr=#{pr_number}", reason) + (
        (
            "already auto-reran CI once for this exact reason — not "
            "rerunning again",
        )
        if exhausted
        else ()
    )
    return StuckRow(
        queue="drive-queue",
        key=key,
        state=entry.state,
        cause=cause,
        confidence=queue_diagnose.CONFIDENCE_HIGH,
        evidence=evidence,
        fresh=True,
    )


def _open_pr_stall_capable_machine(repo_name: str, config: Any) -> Any | None:
    """The first configured machine whose own ``repos`` names *repo_name*
    (:meth:`coord.models.Machine.can_work_on`), in :attr:`Config.machines`'
    declared order — ``None`` when no machine is capable at all.

    Deliberately the SAME predicate :func:`coord.board_doctor_permissions.
    _select_mechanic_machine`'s own repo-capability fallback already uses,
    rather than inventing a second notion of "which machine can touch this
    repo" (#2085/#2096: one question, one answer). Both
    :func:`_open_pr_stall_no_assignment_row` (classify time) and
    :func:`_default_open_pr_stall_adopt` (dispatch time) share this one
    helper so the two can never disagree about whether a given repo has an
    adoptable machine.
    """
    return next(
        (m for m in getattr(config, "machines", None) or [] if m.can_work_on(repo_name)),
        None,
    )


def _open_pr_stall_no_assignment_row(
    repo_name: str,
    issue_number: int,
    *,
    pr_number: Any,
    branch: str,
    title: str,
    key: str,
    config: Any,
    board: Board,
    is_cross_repo: bool = False,
) -> StuckRow | None:
    """The no-board-assignment branch of :func:`open_pr_stall_rows`'s
    per-PR walk — see :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT`,
    :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_UNADOPTABLE` and
    :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_CROSS_REPO` (#4455).

    Only ever asked about a PR :func:`open_pr_stall_rows` already knows has
    NO drive-queue row (``get_drive_queue_entry`` returned ``None`` for
    it) — this function's own job is deciding whether that also means no
    REAL `coord` board assignment exists for this exact branch
    (:func:`coord.claim.tracked_work_like_assignment` — a work-like row,
    per :data:`coord.models.WORK_LIKE_TYPES`, tracking *this* branch), which
    is a DIFFERENT (and much rarer) fact: a drive-queue row can go missing
    while a real assignment still exists (the row was pruned, or an
    operator removed it by hand) without this being the #4455 "opened
    outside `coord` entirely" shape at all. Returns ``None`` for that case,
    exactly like the pre-#4455 behaviour — a different sweep's job (or none
    at all; the existing pipeline may already be handling it from the
    assignment side).

    #4463: a non-work-like row (e.g. a `size-triage` leg) for this issue,
    or a work-like row tracking a DIFFERENT branch, does NOT count as a
    real assignment here — either would make the issue permanently
    unadoptable even though nothing has actually claimed *this* PR's
    branch.

    *is_cross_repo* is the PR's own ``isCrossRepository`` flag (from
    :func:`coord.github_ops.list_open_prs`) — a fork PR whose head branch
    happens to be named ``issue-{N}-*`` is NOT this repo's own branch, so
    it is always classified :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_
    CROSS_REPO` and paged, REGARDLESS of whether a capable machine exists:
    adoption must never be even mechanically attempted for a PR whose
    branch does not live on this repo's remote.

    Otherwise, when an assignment genuinely does not exist, mints
    :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT` (adoption is mechanically
    possible — :func:`_open_pr_stall_capable_machine` finds a configured
    machine for *repo_name*) or :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_
    UNADOPTABLE` (it doesn't) — the evidence's first non-``pr=`` entry is
    always a human-readable summary of which, so
    :func:`_default_open_pr_stall_pager` surfaces something meaningful for
    the unadoptable/cross-repo, paged shapes; ``branch=``/``title=``
    entries carry what :func:`_default_open_pr_stall_adopt` needs to
    actually adopt, parsed back out via :func:`_open_pr_stall_row_branch`/
    :func:`_open_pr_stall_row_title`.
    """
    from coord.claim import tracked_work_like_assignment  # noqa: PLC0415

    if tracked_work_like_assignment(board, repo_name, issue_number, branch) is not None:
        return None

    if is_cross_repo:
        cause = CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_CROSS_REPO
        reason = (
            "no coord board assignment exists for this PR, and its head "
            "branch is on a fork (isCrossRepository) rather than this "
            "repo's own remote — cannot adopt it automatically"
        )
    else:
        adoptable = _open_pr_stall_capable_machine(repo_name, config) is not None
        cause = (
            CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT
            if adoptable
            else CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_UNADOPTABLE
        )
        reason = (
            "no coord board assignment exists for this PR — adopting it as a "
            "done work assignment so review/smoke/merge-queue can pick it up"
            if adoptable
            else (
                f"no coord board assignment exists for this PR, and no "
                f"configured machine declares {repo_name!r} in its repos — "
                "cannot adopt it automatically"
            )
        )
    evidence = (
        f"pr=#{pr_number}", reason, f"branch={branch}", f"title={title}",
    )
    return StuckRow(
        queue="drive-queue",
        key=key,
        state="unassigned",
        cause=cause,
        confidence=queue_diagnose.CONFIDENCE_HIGH,
        evidence=evidence,
        fresh=True,
    )


def _default_open_pr_stall_already_redispatched_check(
    event_type: str = OPEN_PR_STALL_REDISPATCH_EVENT,
) -> Callable[[str, int], bool]:
    """The production *already_redispatched* for :func:`open_pr_stall_rows`:
    a single cutoff (:data:`OPEN_PR_STALL_REDISPATCH_MEMORY_HOURS` ago,
    computed ONCE up front so every repo's walk is judged against the SAME
    "now" rather than one that drifts mid-walk) bound into
    :func:`_open_pr_stall_already_redispatched`.

    *event_type* is forwarded straight through to
    :func:`_open_pr_stall_already_redispatched` — ``open_pr_stall_rows``
    calls this once for the work/test cause (the default
    :data:`OPEN_PR_STALL_REDISPATCH_EVENT`) and once for the review-infra
    cause (:data:`OPEN_PR_STALL_REVIEW_REDISPATCH_EVENT`), so both share
    this one builder instead of two near-identical copies.
    """
    cutoff = _time.time() - OPEN_PR_STALL_REDISPATCH_MEMORY_HOURS * 3600

    def _check(repo_name: str, issue_number: int) -> bool:
        return _open_pr_stall_already_redispatched(
            repo_name, issue_number, since=cutoff, event_type=event_type,
        )

    return _check


def open_pr_stall_rows(
    config: Any,
    *,
    list_open_prs: Callable[[str], list[dict]] | None = None,
    get_drive_queue_entry: Callable[[str, int], dict | None] | None = None,
    queue_items: Sequence[Any] | None = None,
    already_redispatched: Callable[[str, int], bool] | None = None,
    board: Board | None = None,
    review_already_redispatched: Callable[[str, int], bool] | None = None,
    ci_already_redispatched: Callable[[str, int], bool] | None = None,
) -> list[StuckRow]:
    """The impure collector for :func:`run_open_pr_stall_sweep`: every open
    PR on an ``issue-{N}-*`` branch, across every configured repo, whose
    drive-queue row is both NOT already live in the merge queue (see
    :func:`_open_pr_stall_merge_checks_pending`) and classifies as one of
    this sweep's known shapes:

    * a terminally ``failed`` row whose frozen ``last_reason`` is a
      CI-gate reading — see :data:`CAUSE_OPEN_PR_STALL_CI_RERUN` and
      :func:`_open_pr_stall_ci_rerun_row`;
    * any OTHER terminally ``failed`` row, with or without a recorded
      reason;
    * a row that is NOT already terminally ``done`` (merged/issue-closed),
      whose latest completed ``type="work"`` leg has no verdict ever
      propagated onto it, and whose most recent review died to an infra
      failure rather than a real verdict — see
      :data:`CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR` and
      :func:`_open_pr_stall_review_infra_row`.

    A PR with no drive-queue row at all is checked against the board's own
    assignment history instead (#4455 — see :func:`_open_pr_stall_no_
    assignment_row`, :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT`,
    :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_UNADOPTABLE` and
    :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_CROSS_REPO`): one with a real
    `coord` assignment somewhere (a pruned/hand-removed drive-queue row,
    not this sweep's job) is still left out entirely, but one with NO
    assignment at all — opened outside `coord`, the claude-coordinator
    #4446/#4448 shape — is classified as adoptable, unadoptable, or (a
    fork PR whose branch does not even live on this repo) always paged.
    Likewise a
    drive-queue row in ``STATE_DONE``, or one with neither a terminal
    failure nor a dead review behind it — this sweep adds classifications
    incrementally, one shape at a time.

    A reason-less terminal failure that *already_redispatched* reports as
    already having spent its one bounded re-dispatch (see
    :data:`OPEN_PR_STALL_REDISPATCH_EVENT`) is classified
    :data:`CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED` instead of
    :data:`CAUSE_OPEN_PR_STALL_NO_REASON` — :func:`run_open_pr_stall_sweep`
    pages that cause rather than auto-dispatching it, regardless of what
    its own convergence counter (which the hourly sweep's
    ``clear_absent_rows`` can wipe while this row sits ``running``/
    ``waiting`` between its re-dispatch and its next failure) currently
    reads. *review_already_redispatched* is the SAME bound, independently
    tracked, for the review-infra-error cause — see
    :data:`CAUSE_OPEN_PR_STALL_REVIEW_REDISPATCH_EXHAUSTED`.
    *ci_already_redispatched* is the SAME bound again, independently
    tracked a third time, for the CI-rerun cause — see
    :data:`CAUSE_OPEN_PR_STALL_CI_RERUN_EXHAUSTED`.

    *list_open_prs* defaults to :func:`coord.github_ops.list_open_prs`;
    *get_drive_queue_entry* to :func:`coord.state.get_drive_queue_entry`;
    *queue_items* to a fresh :func:`coord.merge_queue.load_queue` read done
    once up front, so every repo's rows are checked against the SAME
    merge-queue snapshot rather than one that can change mid-walk;
    *already_redispatched* to
    :func:`_default_open_pr_stall_already_redispatched_check`'s
    audit-log-backed check keyed to :data:`OPEN_PR_STALL_REDISPATCH_EVENT`;
    *board* to a fresh :func:`coord.state.build_board` read, done once up
    front for the same "same snapshot for every repo's walk" reason as
    *queue_items*; *review_already_redispatched* to the same builder keyed
    to :data:`OPEN_PR_STALL_REVIEW_REDISPATCH_EVENT` instead;
    *ci_already_redispatched* to the same builder keyed to
    :data:`OPEN_PR_STALL_CI_RERUN_EVENT`. All seven are injectable so a
    test never needs a live `gh` call or a real DB.

    A repo whose PR listing raises (unreachable, renamed, rate-limited) is
    skipped for this call — a transient `gh` failure for one repo must not
    sink every other repo's walk.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.drive_queue import STATE_FAILED, QueueEntry, entry_key  # noqa: PLC0415
    from coord.merge_queue import load_queue  # noqa: PLC0415
    from coord.state import build_board  # noqa: PLC0415
    from coord.state import get_drive_queue_entry as _state_get_entry  # noqa: PLC0415

    _list_open_prs = list_open_prs or github_ops.list_open_prs
    _get_entry = get_drive_queue_entry or _state_get_entry
    _queue_items = load_queue() if queue_items is None else queue_items
    _board = board if board is not None else build_board()
    _already_redispatched = (
        already_redispatched or _default_open_pr_stall_already_redispatched_check()
    )
    _review_already_redispatched = (
        review_already_redispatched
        or _default_open_pr_stall_already_redispatched_check(
            OPEN_PR_STALL_REVIEW_REDISPATCH_EVENT,
        )
    )
    _ci_already_redispatched = (
        ci_already_redispatched
        or _default_open_pr_stall_already_redispatched_check(
            OPEN_PR_STALL_CI_RERUN_EVENT,
        )
    )

    rows: list[StuckRow] = []
    for repo_cfg in getattr(config, "repos", None) or []:
        repo_name = getattr(repo_cfg, "name", None)
        github_repo = getattr(repo_cfg, "github", None)
        if not repo_name or not github_repo:
            continue
        try:
            prs = _list_open_prs(github_repo)
        except Exception:  # noqa: BLE001 — an unreachable repo is skipped, not fatal
            _log.debug(
                "open-pr-stall: could not list open PRs for %s", repo_name,
                exc_info=True,
            )
            continue
        for pr in prs:
            branch = pr.get("headRefName") or ""
            pr_number = pr.get("number")
            issue_number = _open_pr_stall_branch_issue_number(branch)
            if issue_number is None:
                continue
            if _open_pr_stall_merge_checks_pending(
                repo_name, issue_number, queue_items=_queue_items,
            ):
                continue
            raw = _get_entry(repo_name, issue_number)
            if raw is None:
                no_assignment_row = _open_pr_stall_no_assignment_row(
                    repo_name,
                    issue_number,
                    pr_number=pr_number,
                    branch=branch,
                    title=pr.get("title") or "",
                    key=entry_key(repo_name, issue_number),
                    config=config,
                    board=_board,
                    is_cross_repo=bool(pr.get("isCrossRepository")),
                )
                if no_assignment_row is not None:
                    rows.append(no_assignment_row)
                continue
            entry = QueueEntry.from_row(raw)
            key = entry_key(repo_name, issue_number)
            review_row = _open_pr_stall_review_infra_row(
                repo_name,
                issue_number,
                pr_number=pr_number,
                entry=entry,
                key=key,
                board=_board,
                already_redispatched=_review_already_redispatched,
            )
            if review_row is not None:
                rows.append(review_row)
                continue
            if entry.state != STATE_FAILED:
                continue
            ci_row = _open_pr_stall_ci_rerun_row(
                repo_name,
                issue_number,
                pr_number=pr_number,
                entry=entry,
                key=key,
                already_redispatched=_ci_already_redispatched,
            )
            if ci_row is not None:
                rows.append(ci_row)
                continue
            exhausted = (
                not entry.last_reason
                and _already_redispatched(repo_name, issue_number)
            )
            evidence = (f"pr=#{pr_number}",) + (
                (entry.last_reason,) if entry.last_reason
                else (
                    (
                        "already auto-redispatched once with no reason "
                        "recorded — not redispatching again",
                    )
                    if exhausted else ()
                )
            )
            cause = (
                CAUSE_OPEN_PR_STALL_WITH_REASON if entry.last_reason
                else (
                    CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED if exhausted
                    else CAUSE_OPEN_PR_STALL_NO_REASON
                )
            )
            rows.append(
                StuckRow(
                    queue="drive-queue",
                    key=key,
                    state=entry.state,
                    cause=cause,
                    confidence=queue_diagnose.CONFIDENCE_HIGH,
                    evidence=evidence,
                    fresh=True,
                )
            )
    return rows


#: Causes :func:`open_pr_stall_rows` mints that are auto-actionable — i.e.
#: have never yet spent their own one bounded re-dispatch. Every other
#: cause this sweep mints (a recorded reason, or either cause's own
#: ``-exhausted`` reclassification) is a human's to read.
_OPEN_PR_STALL_AUTO_CAUSES = frozenset(
    {
        CAUSE_OPEN_PR_STALL_NO_REASON,
        CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR,
        CAUSE_OPEN_PR_STALL_CI_RERUN,
        CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT,
    }
)


def _open_pr_stall_tier_of(cause: str) -> str:
    """The tier decision :func:`run_open_pr_stall_sweep` needs: a
    reason-less terminal failure, a review-infra-error, a CI-rerun
    candidate, or an adoptable no-board-assignment PR (#4455) is
    auto-actionable, UNLESS :func:`open_pr_stall_rows` already reclassified
    it to its cause's own ``-exhausted``/``-unadoptable`` sibling (its one
    bounded re-dispatch already spent, or adoption was never mechanically
    possible) — that, and any of those causes WITH a recorded/matched
    reason that failed to match instead, are both a human's to read.
    """
    return TIER_AUTO if cause in _OPEN_PR_STALL_AUTO_CAUSES else TIER_ALERT


def _default_open_pr_stall_redispatch(row: StuckRow) -> bool:
    """Bounded re-dispatch for a terminally-failed, reason-less row: put it
    back on the drive queue at its declared position so the ordinary tick
    relaunches its work leg from scratch.

    Delegates to :func:`coord.board_doctor_permissions.sweep_drive_queue_requeue`
    — the same sweep-authorized remove-then-re-add primitive
    :func:`coord.drive_queue.requeue_after_conflict_fix` already uses for
    its own CI-green case — rather than writing the row's columns
    directly. Returns ``False`` (never raises) for a row already gone from
    the queue, a deploy-gate hold that cannot be reset, or any other
    refusal :func:`coord.board_doctor_permissions.sweep_drive_queue_requeue`
    raises for — :func:`sweep` does not wrap this call itself, so this
    function owns catching its own failures and reporting them as a no-op
    rather than a crashed sweep.

    On a CONFIRMED requeue, also records :data:`OPEN_PR_STALL_REDISPATCH_
    EVENT` to the audit log — the durable marker
    :func:`_open_pr_stall_already_redispatched` reads back on a later
    sweep to recognise this row's one bounded re-dispatch as already
    spent, independent of (and immune to the hourly sweep clearing) the
    generic board-doctor convergence counter. A refused/no-op requeue
    records nothing: this row's one chance has not actually been used yet,
    so the next sweep should still see it as eligible.
    """
    from coord.board_doctor_permissions import sweep_drive_queue_requeue  # noqa: PLC0415
    from coord.drive_queue import parse_key  # noqa: PLC0415

    parsed = parse_key(row.key)
    if parsed is None:
        return False
    repo_name, issue_number = parsed
    try:
        result = sweep_drive_queue_requeue(repo_name, issue_number)
    except Exception:  # noqa: BLE001 — unconfirmed write, not a sweep crash
        _log.warning(
            "open-pr-stall: requeue failed for %s#%s", repo_name, issue_number,
            exc_info=True,
        )
        return False
    requeued = bool(result.get("requeued"))
    if requeued:
        from coord.audit import record_audit  # noqa: PLC0415

        record_audit(
            tier="operational",
            category="merge",
            event_type=OPEN_PR_STALL_REDISPATCH_EVENT,
            actor="board-doctor",
            summary=(
                f"open PR stall: auto re-dispatched {row.key} "
                "(terminal failure, no reason recorded)"
            ),
            repo=repo_name,
            issue=issue_number,
            details={"cause": row.cause, "evidence": list(row.evidence)},
        )
    return requeued


def _default_open_pr_stall_review_redispatch(row: StuckRow) -> bool:
    """Bounded re-dispatch for :data:`CAUSE_OPEN_PR_STALL_REVIEW_INFRA_
    ERROR`: re-run the review that died to an infra failure, once.

    Delegates to :func:`coord.board_doctor_permissions.sweep_restage`
    with ``stage="review"`` — the SAME sweep-authorized primitive
    ``coord investigate restage`` already uses to re-dispatch a missing/
    unreadable review (it re-derives the issue's own completed work
    assignment, re-checks the Test-precedes-Review gate, and calls
    :func:`coord.review.dispatch_review` itself) — rather than a bespoke
    review-dispatch call of its own. *config*/*board* are resolved fresh
    here via :func:`coord.board_doctor_policy.
    _resolve_board_and_config_for_mechanical_action` — the SAME
    deferred-import, fail-soft resolution
    :func:`coord.board_doctor_policy._restage_stale_gate_row` already uses
    for the identical reason: :func:`run_open_pr_stall_sweep`'s dispatcher
    signature (``Callable[[StuckRow], bool]``) carries neither.

    Returns ``False`` (never raises) for a row with nothing left to
    restage, a config/board load failure, a refused restage (e.g. Test
    hasn't passed/skipped yet), or any other decline
    :func:`coord.board_doctor_permissions.sweep_restage` reports — this
    function owns catching its own failures and reporting them as a no-op
    rather than a crashed sweep.

    On a CONFIRMED restage, records :data:`OPEN_PR_STALL_REVIEW_
    REDISPATCH_EVENT` to the audit log — the review-cause sibling of
    :data:`OPEN_PR_STALL_REDISPATCH_EVENT`'s own durable marker, read back
    by :func:`_open_pr_stall_dead_review`'s caller
    (:func:`_open_pr_stall_review_infra_row`, via *review_already_
    redispatched*) to recognise this row's one bounded re-dispatch as
    already spent. A refused/no-op restage records nothing: this row's one
    chance has not actually been used yet, so the next sweep should still
    see it as eligible.
    """
    from coord.board_doctor_permissions import sweep_restage  # noqa: PLC0415
    from coord.board_doctor_policy import (  # noqa: PLC0415
        _resolve_board_and_config_for_mechanical_action,
    )
    from coord.drive_queue import parse_key  # noqa: PLC0415

    parsed = parse_key(row.key)
    if parsed is None:
        return False
    repo_name, issue_number = parsed
    resolved = _resolve_board_and_config_for_mechanical_action(
        repo_name, issue_number, action="restage",
    )
    if resolved is None:
        return False
    board, config = resolved
    try:
        result = sweep_restage(repo_name, issue_number, board, config, stage="review")
    except Exception:  # noqa: BLE001 — unconfirmed write, not a sweep crash
        _log.warning(
            "open-pr-stall: review restage failed for %s#%s", repo_name, issue_number,
            exc_info=True,
        )
        return False
    restaged = bool(result.get("restaged"))
    if restaged:
        from coord.audit import record_audit  # noqa: PLC0415

        record_audit(
            tier="operational",
            category="merge",
            event_type=OPEN_PR_STALL_REVIEW_REDISPATCH_EVENT,
            actor="board-doctor",
            summary=(
                f"open PR stall: auto re-dispatched the review for {row.key} "
                "(infra failure, no verdict recorded)"
            ),
            repo=repo_name,
            issue=issue_number,
            details={"cause": row.cause, "evidence": list(row.evidence)},
        )
    return restaged


def _open_pr_stall_row_pr_number(row: StuckRow) -> int | None:
    """The PR number :func:`_open_pr_stall_ci_rerun_row` stamped into
    *row.evidence* as ``"pr=#{pr_number}"`` (every :func:`open_pr_stall_rows`
    branch stamps this same first-evidence-entry convention —
    :func:`_default_open_pr_stall_pager` already relies on it to skip past
    this entry when picking out the human-readable reason). ``None`` when
    no such entry is present or it doesn't parse, so a caller treats that
    as "nothing to act on" rather than guessing a PR number.
    """
    for entry in row.evidence:
        if entry.startswith("pr=#"):
            try:
                return int(entry[len("pr=#"):])
            except ValueError:
                return None
    return None


def _open_pr_stall_row_evidence_field(row: StuckRow, prefix: str) -> str | None:
    """The value :func:`_open_pr_stall_no_assignment_row` stamped into
    *row.evidence* under *prefix* (e.g. ``"branch="``/``"title="``) —
    ``None`` when no such entry is present. Shared by
    :func:`_open_pr_stall_row_branch`/:func:`_open_pr_stall_row_title`
    rather than two near-identical scans, the same reason
    :func:`_open_pr_stall_row_pr_number` is its own single helper.
    """
    for entry in row.evidence:
        if entry.startswith(prefix):
            return entry[len(prefix):]
    return None


def _open_pr_stall_row_branch(row: StuckRow) -> str | None:
    """The branch :func:`_open_pr_stall_no_assignment_row` stamped into
    *row.evidence* as ``"branch={branch}"`` — what
    :func:`_default_open_pr_stall_adopt` needs to build the
    :class:`coord.claim.Claim` it adopts."""
    return _open_pr_stall_row_evidence_field(row, "branch=")


def _open_pr_stall_row_title(row: StuckRow) -> str | None:
    """The PR title :func:`_open_pr_stall_no_assignment_row` stamped into
    *row.evidence* as ``"title={title}"`` — what
    :func:`_default_open_pr_stall_adopt` passes through as the adopted
    assignment's ``issue_title``."""
    return _open_pr_stall_row_evidence_field(row, "title=")


def _default_open_pr_stall_ci_rerun(row: StuckRow) -> bool:
    """Bounded one-shot `rerun --failed`-equivalent for
    :data:`CAUSE_OPEN_PR_STALL_CI_RERUN` (#4454): re-run only the
    currently-failing check(s) on the open PR behind *row*, via
    :meth:`coord.ci_store.CiStore.rerun_failed_for_pr` — the SAME
    narrower-than-``rerun_for_pr`` primitive #2252's one-shot flake
    re-check already uses, so a passing check from the PR's first CI pass
    is never re-triggered for nothing.

    *config*/*ci_store* are resolved fresh here via
    :func:`coord.board_doctor_policy._resolve_board_and_config_for_
    mechanical_action` and :func:`coord.ci_store.build_ci_store` — the
    SAME deferred-import, fail-soft resolution
    :func:`_default_open_pr_stall_review_redispatch` already uses for its
    own config/board, and the same `CiStore` construction
    :func:`_confirm_merge_pending_stuck` already uses for its own live CI
    read — for the identical reason: :func:`run_open_pr_stall_sweep`'s
    dispatcher signature (``Callable[[StuckRow], bool]``) carries none of
    these.

    Returns ``False`` (never raises) for a row with no parseable PR number
    (see :func:`_open_pr_stall_row_pr_number`), an unresolvable repo/config,
    a `CiStore` that declines or has no `rerun_failed_for_pr` to offer (a
    stand-in that predates #2252, or ``ci_store: {type: none}``), or any
    other refusal the backend reports — this function owns catching its
    own failures and reporting them as a no-op rather than a crashed
    sweep.

    On a CONFIRMED rerun, records :data:`OPEN_PR_STALL_CI_RERUN_EVENT` to
    the audit log — the durable marker
    :func:`_open_pr_stall_ci_rerun_row` reads back (via
    *ci_already_redispatched*) to recognise this row's one bounded CI
    rerun as already spent — and best-effort requeues the drive-queue row
    (:func:`coord.board_doctor_permissions.sweep_drive_queue_requeue`, the
    SAME primitive :func:`_default_open_pr_stall_redispatch` uses) so the
    ordinary tick notices the PR already exists and re-evaluates it once
    the re-run checks report back, rather than leaving a GitHub-side rerun
    with nothing in `coord` left to notice it. The requeue is best-effort
    and never gates whether the rerun itself counts as spent — a declined
    requeue (e.g. a deploy gate mid-flight) is a DIFFERENT precondition a
    second CI rerun could never fix either, so retrying only the requeue
    half is left to a later, ordinary sweep rather than spending a second
    `gh run rerun` on it.
    """
    from coord.board_doctor_permissions import sweep_drive_queue_requeue  # noqa: PLC0415
    from coord.board_doctor_policy import (  # noqa: PLC0415
        _resolve_board_and_config_for_mechanical_action,
    )
    from coord.ci_store import build_ci_store  # noqa: PLC0415
    from coord.drive_queue import parse_key  # noqa: PLC0415

    parsed = parse_key(row.key)
    if parsed is None:
        return False
    repo_name, issue_number = parsed
    pr_number = _open_pr_stall_row_pr_number(row)
    if pr_number is None:
        return False
    resolved = _resolve_board_and_config_for_mechanical_action(
        repo_name, issue_number, action="ci-rerun",
    )
    if resolved is None:
        return False
    _board, config = resolved
    repo_cfg = next(
        (
            r for r in getattr(config, "repos", None) or []
            if getattr(r, "name", None) == repo_name
        ),
        None,
    )
    github_repo = getattr(repo_cfg, "github", None)
    if not github_repo:
        return False
    try:
        ci_cfg = config.ci_store
        ci_store = build_ci_store(
            ci_cfg.type or "github", host=ci_cfg.host, token_env=ci_cfg.token_env,
        )
        rerun = getattr(ci_store, "rerun_failed_for_pr", None)
        if rerun is None:
            return False
        reran = bool(rerun(github_repo, pr_number))
    except Exception:  # noqa: BLE001 — unconfirmed write, not a sweep crash
        _log.warning(
            "open-pr-stall: CI rerun failed for %s#%s", repo_name, issue_number,
            exc_info=True,
        )
        return False
    if not reran:
        return False
    from coord.audit import record_audit  # noqa: PLC0415

    record_audit(
        tier="operational",
        category="merge",
        event_type=OPEN_PR_STALL_CI_RERUN_EVENT,
        actor="board-doctor",
        summary=(
            f"open PR stall: auto re-ran failed CI checks for {row.key} "
            "(terminal CI failure, bounded one-shot rerun)"
        ),
        repo=repo_name,
        issue=issue_number,
        details={"cause": row.cause, "evidence": list(row.evidence)},
    )
    try:
        sweep_drive_queue_requeue(repo_name, issue_number)
    except Exception:  # noqa: BLE001 — best-effort; see docstring
        _log.warning(
            "open-pr-stall: requeue after CI rerun failed for %s#%s",
            repo_name, issue_number, exc_info=True,
        )
    return True


def _default_open_pr_stall_adopt(row: StuckRow) -> bool:
    """Mechanical action for :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT`
    (#4455): adopt the open PR's branch as a `done` work assignment via
    :func:`coord.claim.adopt_remote_branch_claim` — the SAME primitive
    ``coord assign``'s own #3347 remote-branch-claim path already uses for
    the identical shape (no *active* board row, but an unmerged
    ``issue-{N}-*`` branch already exists) — rather than a bespoke adopt
    write of its own.

    *config*/*board* are resolved fresh here via
    :func:`coord.board_doctor_policy._resolve_board_and_config_for_
    mechanical_action` — the SAME deferred-import, fail-soft resolution
    every other mechanical action in this module already uses, for the
    identical reason: :func:`run_open_pr_stall_sweep`'s dispatcher
    signature (``Callable[[StuckRow], bool]``) carries neither.

    Re-checks, against that FRESH board, that no work-like assignment has
    appeared for this exact (repo, issue, branch) since
    :func:`_open_pr_stall_no_assignment_row` classified it (the same
    "completed row already exists" race :func:`coord.commands.
    dispatch_workers`'s own adopt call site guards against, via the same
    :func:`coord.claim.tracked_work_like_assignment` check #4463 gave both
    call sites) — adopting on top of one would write a second, phantom row
    — and re-resolves a capable machine (:func:`_open_pr_stall_capable_
    machine`) against the fresh config rather than trusting the
    classify-time snapshot still holds. Either race losing, a row with no
    parseable branch/repo/issue, or an unresolvable config/board is a
    no-op (``False``), never a raised exception propagated into the sweep
    harness.

    On a write, the board is re-read and the adopted assignment is
    confirmed present by id before this returns ``True`` — #2096: a
    reported success must come from an observation taken AFTER the
    action, never the mere absence of an exception from ``write_board``
    itself. An unconfirmed write is reported as a no-op so the next sweep
    retries rather than this call claiming an action that may not have
    landed. On confirmation, records :data:`OPEN_PR_STALL_NO_ASSIGNMENT_
    ADOPTED_EVENT` to the audit log for operator visibility — the adopted
    row itself (not a durable marker here) is what stops this cause from
    being minted again, so unlike the redispatch/CI-rerun causes this
    event is never read back by an ``already_*`` check.
    """
    from coord.board_doctor_policy import (  # noqa: PLC0415
        _resolve_board_and_config_for_mechanical_action,
    )
    from coord.board_service import read_board, write_board  # noqa: PLC0415
    from coord.claim import (  # noqa: PLC0415
        Claim,
        adopt_remote_branch_claim,
        tracked_work_like_assignment,
    )
    from coord.drive_queue import parse_key  # noqa: PLC0415
    from coord.gates import assignments_for_issue  # noqa: PLC0415

    parsed = parse_key(row.key)
    if parsed is None:
        return False
    repo_name, issue_number = parsed
    branch = _open_pr_stall_row_branch(row)
    if not branch:
        return False
    title = _open_pr_stall_row_title(row) or f"issue #{issue_number}"

    resolved = _resolve_board_and_config_for_mechanical_action(
        repo_name, issue_number, action="adopt",
    )
    if resolved is None:
        return False
    board, config = resolved

    if tracked_work_like_assignment(board, repo_name, issue_number, branch) is not None:
        return False
    machine = _open_pr_stall_capable_machine(repo_name, config)
    if machine is None:
        return False

    claim = Claim(
        issue_number=issue_number, repo_name=repo_name,
        source="remote_branch", branch=branch,
    )
    try:
        adopted = adopt_remote_branch_claim(
            claim,
            machine_name=machine.name,
            repo_name=repo_name,
            issue_number=issue_number,
            issue_title=title,
            required_gates=list(config.pipeline.default_gates),
            driven_by="board-doctor",
        )
        board.completed.append(adopted)
        write_board(board)
    except Exception:  # noqa: BLE001 — unconfirmed write, not a sweep crash
        _log.warning(
            "open-pr-stall: adopt failed for %s#%s", repo_name, issue_number,
            exc_info=True,
        )
        return False

    confirmed = any(
        a.assignment_id == adopted.assignment_id
        for a in assignments_for_issue(read_board(), repo_name, issue_number)
    )
    if not confirmed:
        _log.warning(
            "open-pr-stall: adopt for %s#%s did not confirm on a re-read "
            "after the write",
            repo_name, issue_number,
        )
        return False

    from coord.audit import record_audit  # noqa: PLC0415

    record_audit(
        tier="operational",
        category="merge",
        event_type=OPEN_PR_STALL_NO_ASSIGNMENT_ADOPTED_EVENT,
        actor="board-doctor",
        summary=(
            f"open PR stall: adopted {row.key} ({branch}) as a done work "
            f"assignment {adopted.assignment_id} — no coord assignment "
            "existed for it"
        ),
        repo=repo_name,
        issue=issue_number,
        details={"cause": row.cause, "evidence": list(row.evidence)},
    )
    return True


def _default_open_pr_stall_pager(row: StuckRow) -> bool:
    """Default *alert_dispatcher* for :func:`run_open_pr_stall_sweep`:
    one operational audit row per paged stall, naming the recorded reason
    so an operator reading ``coord audit`` sees why the row was left alone
    instead of auto-retried.

    *row.state* (not a hardcoded "terminally failed") names the drive-queue
    state in the summary — :data:`CAUSE_OPEN_PR_STALL_WITH_REASON`/
    :data:`CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED` rows are ``failed``,
    but :data:`CAUSE_OPEN_PR_STALL_REVIEW_REDISPATCH_EXHAUSTED` rows are
    ``done`` — only the review attached to them died, so stamping every
    paged row "failed" would misreport that shape's own underlying state.

    Returns ``True`` unconditionally — the audit write is local and
    best-effort by `coord.audit.record_audit`'s own contract, so there is
    nothing here that can report an unconfirmed delivery as confirmed.
    """
    from coord.audit import record_audit  # noqa: PLC0415
    from coord.drive_queue import parse_key  # noqa: PLC0415

    parsed = parse_key(row.key)
    repo_name, issue_number = parsed if parsed is not None else (None, None)
    reason = next(
        (e for e in row.evidence if not e.startswith("pr=")), "no reason recorded",
    )
    record_audit(
        tier="operational",
        category="merge",
        event_type="open_pr_stall_paged",
        actor="board-doctor",
        summary=(
            f"open PR stall: {row.key} is {row.state} and not "
            f"progressing — {reason}"
        ),
        repo=repo_name,
        issue=issue_number,
        details={"cause": row.cause, "evidence": list(row.evidence)},
    )
    return True


def run_open_pr_stall_sweep(
    rows: Sequence[StuckRow],
    *,
    auto_dispatchers: Mapping[str, Callable[[StuckRow], bool]] | None = None,
    alert_dispatcher: Callable[[StuckRow], bool | str] | None = None,
    dry_run: bool = False,
    convergence_limit: int = 2,
    sweep_id: str | None = None,
) -> SweepReport:
    """The dispatch half of the open-PR stall sweep: hand *rows* (built by
    :func:`open_pr_stall_rows`) to the generic :func:`sweep` harness with
    this sweep's own tier/dispatcher wiring.

    *convergence_limit* defaults to ``2`` — not :data:`CONVERGENCE_LIMIT`
    — as a SECOND, belt-and-suspenders bound on top of the real one: if
    *rows* somehow classifies the SAME cause for the SAME row across two
    CONSECUTIVE calls of this function with no intervening re-dispatch
    (e.g. a test driving it directly, or a dry run), ``count < convergence_
    limit`` still caps the auto path at exactly one. In production the
    actual bound is :func:`open_pr_stall_rows`'s own
    :data:`CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED` reclassification
    (backed by the audit-log marker :data:`OPEN_PR_STALL_REDISPATCH_EVENT`,
    not this convergence counter) — that one survives the hourly sweep's
    ``clear_absent_rows`` wiping this counter while the re-dispatched row
    sits ``running``/``waiting`` (not stuck) for however long its leg
    takes, which this counter alone cannot.

    *auto_dispatchers*/*alert_dispatcher* default to
    :func:`_default_open_pr_stall_redispatch` (keyed to
    :data:`CAUSE_OPEN_PR_STALL_NO_REASON`),
    :func:`_default_open_pr_stall_review_redispatch` (keyed to
    :data:`CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR`),
    :func:`_default_open_pr_stall_ci_rerun` (keyed to
    :data:`CAUSE_OPEN_PR_STALL_CI_RERUN`),
    :func:`_default_open_pr_stall_adopt` (keyed to
    :data:`CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT`), and
    :func:`_default_open_pr_stall_pager`; all five injectable for a test
    that wants to assert on calls rather than real requeue/restage/rerun/
    adopt/audit I/O.

    ``clear_absent_rows=False`` and :data:`OPEN_PR_STALL_COUNTER_NAMESPACE`
    are forced, the same reasons :func:`run_test_failure_edge_sweep` forces
    its own: *rows* is a deliberately narrow walk (open PRs only, a
    handful of cause shapes), so a row outside it must never read as
    "resolved," and this sweep's own cadence must not share a convergence
    counter with the hourly :func:`run_sweep` call.
    """
    return sweep(
        rows,
        tier_of=_open_pr_stall_tier_of,
        auto_dispatchers=(
            auto_dispatchers
            if auto_dispatchers is not None
            else {
                CAUSE_OPEN_PR_STALL_NO_REASON: _default_open_pr_stall_redispatch,
                CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR: (
                    _default_open_pr_stall_review_redispatch
                ),
                CAUSE_OPEN_PR_STALL_CI_RERUN: _default_open_pr_stall_ci_rerun,
                CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT: _default_open_pr_stall_adopt,
            }
        ),
        alert_dispatcher=(
            alert_dispatcher if alert_dispatcher is not None
            else _default_open_pr_stall_pager
        ),
        dry_run=dry_run,
        convergence_limit=convergence_limit,
        sweep_id=sweep_id,
        clear_absent_rows=False,
        counter_namespace=OPEN_PR_STALL_COUNTER_NAMESPACE,
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)
