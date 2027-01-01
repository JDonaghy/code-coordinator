"""Merge queue: sequence completed assignments into their target branches.

Two-layer design so the logic is testable without hitting `gh`:

- Data + sequencing live here (pure functions over QueuedMerge).
- Wire calls (gh pr create / merge / size) are passed in as `gh_ops` so
  tests can substitute a stub. `coord.cli` wires the real `coord.github_ops`.
"""

from __future__ import annotations

import inspect
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, NamedTuple, Protocol

if TYPE_CHECKING:
    from coord.branch_model import StackedChildPlan
    from coord.config import Config
    from coord.models import Board, IntegrationSurface, TrancheRow

from coord import sql
from coord.audit import query_audit_log, record_audit
# #2704: recognized (not required) — only `coord.github_ops.get_branch_sha`'s
# opt-in `raise_on_transient=True` path raises this. A `gh_ops` stand-in that
# doesn't support the kwarg (e.g. `coord.gate_snapshot.GateSnapshot`, whose
# cache-miss `None` is a deliberate, unrelated fail-open convention — see
# `evaluate_smoke_verdict`) raises a plain `TypeError` instead, caught by the
# generic `except Exception` alongside it and never mistaken for this.
#
# #4330: `GhBranchNotFoundError`/`is_confirmed_branch_gone_error` are the
# CONFIRMED-permanent counterpart — recognized the same opt-in way, via
# `get_branch_sha`'s independent `raise_on_confirmed_absent` kwarg.
#
# #4511: `GhBranchUpdateRaceError`/`GhBranchUpdateConflictError` are
# `attempt_mechanical_checks_stale_rebase`'s own opt-in recognition of
# `update_pr_branch`'s two typed failures — same reasoning, a `gh_ops`
# stand-in that doesn't raise either (a stub predating #4511) just produces
# the generic error outcome below.
from coord.github_ops import (
    GhBranchNotFoundError,
    GhBranchUpdateConflictError,
    GhBranchUpdateRaceError,
    GhTransientError,
    is_confirmed_branch_gone_error,
)
from coord.ci_store import (
    CheckRun,
    CiCheckSummary,
    CiStore,
    CI_STUCK_THRESHOLD_SECONDS,
    JobRun,
    NoOpCi,
    checks_are_stale,
    failed_checks,
    in_flight_checks,
    is_checks_jobs_desync,
    is_unreadable_check,
    is_unreadable_check_name,
    is_verdictless_job,
    shifted_failed_check_names,
    shrunk_check_names,
    summarize,
    summarize_counts,
)
from coord.db import get_connection, retry_on_locked, rollback_after_driver_error
from coord.forge_availability import MERGE_GATE_REFUSAL_KINDS, record_merge_gate_refusal
from coord.models import (
    CLOSES_ISSUE_TYPES,
    WORK_LIKE_TYPES,
    Assignment,
    IssueResolution,
    effective_issue_resolution,
    is_blank_issue_resolution_reason,
    parse_issue_resolution,
    trust_issue_closed_for,
)
from coord.pr_body_lint import downgrade_closing_keywords, find_closing_references
from coord.smoke_tags import _parse_fanout_manifest
from coord.state import (
    COORD_DIR,
    baseline_red_merge_blocked,
    baseline_red_streak,
    comment_on_issue,
    dismiss_drive_escalation,
    get_merge_reservation,
    is_baseline_red_confirmed_skip,
    load_ride_along_for_anchor,
    record_uat_verdict,
    release_merge_reservation,
    upsert_issue_comment,
)
from coord.uat_checks import UatCheckResult, evaluate_uat_checks

_log = logging.getLogger(__name__)

# Legacy path constant — kept for backward compat with monkeypatch calls in tests.
QUEUE_FILE = COORD_DIR / "merge_queue.json"

# States
PENDING = "pending"
MERGING = "merging"
MERGED = "merged"
CONFLICT = "conflict"
SKIPPED = "skipped"
# Set on a merge entry whose conflict-fix attempt also failed — the user must
# resolve the conflict by hand.  See #241.
HUMAN_REQUIRED = "human_required"


# ── Conflict classification ─────────────────────────────────────────────────

# #1467: the specific subset of GitHub wording that means a --rebase merge
# was refused purely because the branch contains a merge commit — a
# *linearity* failure, not a content conflict. This distinction matters for
# reconcile_conflict_entries: GitHub's `mergeable` field (what
# check_pr_mergeable reads) only reflects content conflicts and happily
# reports MERGEABLE for a branch that is clean but not rebase-able, so a
# plain mergeable check is not evidence that a retried --rebase will
# succeed. See is_rebase_refusal(). Defined once here and folded into
# _REBASEABLE_SIGNALS below so the two lists can't drift apart.
_REBASE_REFUSAL_SIGNALS = (
    "can't be rebased",
    "cannot be rebased",
)

_REBASEABLE_SIGNALS = (
    "could not be rebased",
    # #1467: GitHub's actual wording when a branch contains a merge commit
    # — distinct from "could not be rebased" above (which never matched it)
    # and previously fell through to "unknown", so #241's conflict-fix
    # worker was never dispatched and the entry parked forever. A local
    # `git rebase origin/main` linearises the branch, which is exactly what
    # the dispatched conflict-fix worker attempts.
    *_REBASE_REFUSAL_SIGNALS,
    "merge conflict",
    "not up to date",
    "non-fast-forward",
    "behind the base branch",
    # `gh pr merge` returns this when the PR is behind base and a rebase
    # would be needed.  Common on PRs that sat open while main moved.
    "merge commit cannot be cleanly created",
    "not mergeable",
)

_HUMAN_SIGNALS = (
    "required status check",
    "review required",
    "permission",
    "protected branch",
    "branch protection",
    # #2475: GitHub's wording when a required status check can never report
    # — e.g. its source CI job was deleted from the workflow while the
    # check was still required in branch protection. This is a *permanent*
    # block; no rebase or content change fixes it. The full message is
    # something like "Pull request X is not mergeable: the base branch
    # policy prohibits the merge.", which also contains "not mergeable" —
    # a _REBASEABLE_SIGNALS entry — so without this specific phrase here,
    # classify_conflict fell through past _HUMAN_SIGNALS (no match) to
    # _REBASEABLE_SIGNALS's generic "not mergeable" match and misclassified
    # the failure as "rebaseable", dispatching a conflict-fix worker that
    # could never succeed (#2009's 38-turn thrash).
    "policy prohibits the merge",
)


def classify_conflict(error: str | None) -> str:
    """Decide what kind of merge failure ``error`` represents.

    Returns ``"rebaseable"`` (a mechanical rebase conflict an agent can
    attempt), ``"human"`` (permission / branch protection — surface to the
    user), or ``"unknown"`` (don't auto-dispatch; let the user inspect).

    Used by ``coord merge`` (#241) to decide whether to spawn a
    ``type="conflict-fix"`` assignment or surface the failure as-is.
    """
    if not error:
        return "unknown"
    text = error.lower()
    if any(sig in text for sig in _HUMAN_SIGNALS):
        return "human"
    if any(sig in text for sig in _REBASEABLE_SIGNALS):
        return "rebaseable"
    return "unknown"


def is_rebase_refusal(error: str | None) -> bool:
    """True when ``error`` is specifically GitHub's "branch can't be
    rebased" refusal — a merge commit on the branch, not a content
    conflict (#1467).

    Narrower than ``classify_conflict(error) == "rebaseable"``, which also
    matches ordinary content conflicts ("merge conflict", "not mergeable",
    …) that GitHub's own ``mergeable`` field already reports accurately.
    This predicate isolates the one failure mode where ``mergeable:
    MERGEABLE`` is *not* proof a retried ``--rebase`` will succeed, so
    :func:`reconcile_conflict_entries` and the ``coord merge`` CLI can treat
    it differently from a plain conflict.
    """
    if not error:
        return False
    text = error.lower()
    return any(sig in text for sig in _REBASE_REFUSAL_SIGNALS)


# #4476: prefix written onto `entry.error` whenever `has_prior_conflict_fix`
# finds a prior conflict-fix attempt already spent for this entry and the
# caller latches it HUMAN_REQUIRED. Recorded so `reconcile_conflict_entries`
# can recognize this EXACT latch reason by its own marker rather than
# re-classifying whatever text happens to currently sit in `error` — between
# the retry-cap hit and whenever something next reads the row, an unrelated
# event (an ordinary `checks_pending` tick, for one) can overwrite `error`
# with text that carries no conflict wording at all, at which point
# `classify_conflict` returns "unknown" and the row is skipped forever
# (quadraui#3799's 8-hour park).
CONFLICT_RETRY_CAP_PREFIX = "conflict-fix retry cap hit"


def is_conflict_retry_cap_latch(error: str | None) -> bool:
    """True when *error* carries the #4476 conflict-fix retry-cap marker
    :data:`CONFLICT_RETRY_CAP_PREFIX` written by
    :func:`mark_conflict_retry_cap_latch`.

    The one recognizable reason :func:`reconcile_conflict_entries` needs to
    treat a retry-cap latch as eligible for a live-mergeability re-test,
    independent of whatever `classify_conflict` makes of the rest of the
    string.
    """
    if not error:
        return False
    return error.lower().startswith(CONFLICT_RETRY_CAP_PREFIX.lower())


def mark_conflict_retry_cap_latch(entry: "QueuedMerge") -> None:
    """Latch *entry* ``HUMAN_REQUIRED`` for a spent conflict-fix retry cap
    (#4476) — the ONE function both call sites that make this exact
    transition (``coord.commands.merge._dispatch_conflict_fixes``,
    ``coord.board_doctor_permissions.sweep_dispatch_conflict_fix``) use,
    so neither grows its own independently-worded latch (#2096's "one
    question, one answer").

    Prefixes :data:`CONFLICT_RETRY_CAP_PREFIX` onto whatever conflict text
    ``entry.error`` already holds (the "rebaseable" message that triggered
    the retry-cap check in the first place) rather than discarding it, so a
    human reading ``coord gates`` still sees the original conflict wording
    — and stamps ``last_attempt`` so "latched time unknown" never shows for
    this latch.
    """
    original = entry.error
    entry.state = HUMAN_REQUIRED
    entry.error = (
        f"{CONFLICT_RETRY_CAP_PREFIX} — {original}"
        if original else CONFLICT_RETRY_CAP_PREFIX
    )
    entry.last_attempt = time.time()


# #4476 review: the three latch reasons `coord.commands.merge._dispatch_
# ci_fixes` writes verbatim onto `entry.error` when a CI-fix (not
# conflict-fix) worker exhausts `MAX_CI_FIX_DISPATCHES`, hits
# `MAX_CI_FIX_NOOP_STREAK` consecutive no-op pushes, or reports a failure
# confined to a sealed path it isn't authorized to touch. None of these are
# mergeability questions — `GhOps.check_pr_mergeable` reports GitHub's own
# CONTENT-conflict computation, which says nothing about whether CI itself
# would now pass — so unlike a genuine conflict-retry-cap latch
# (:data:`CONFLICT_RETRY_CAP_PREFIX`), none of these may ever be treated as
# eligible for `reconcile_conflict_entries`'s live-mergeability re-test.
# Matched by substring, not `startswith` (unlike the conflict marker),
# because the no-op-streak and sealed-confined reasons are themselves
# prefixed per entry with a varying count or path list.
CI_FIX_RETRY_CAP_PREFIX = "ci-fix retry cap hit"
CI_FIX_NOOP_STREAK_SIGNAL = "consecutive ci-fix workers pushed no commit"
CI_FIX_SEALED_CONFINED_SIGNAL = "CI failure confined to sealed path"

CI_FIX_HUMAN_REQUIRED_SIGNALS = (
    CI_FIX_RETRY_CAP_PREFIX,
    CI_FIX_NOOP_STREAK_SIGNAL,
    CI_FIX_SEALED_CONFINED_SIGNAL,
)


def is_ci_fix_human_latch(error: str | None) -> bool:
    """True when *error* carries one of :data:`CI_FIX_HUMAN_REQUIRED_SIGNALS`
    — a CI-fix worker's own retry-cap, no-op-streak, or sealed-confined
    give-up, written verbatim by ``coord.commands.merge._dispatch_ci_fixes``.

    :func:`reconcile_conflict_entries` must recognize these as a KNOWN latch
    reason that is never eligible for its mergeability re-test: a clean
    :meth:`GhOps.check_pr_mergeable` result says nothing about CI, so
    unparking one of these would either flap straight back to
    ``HUMAN_REQUIRED`` on the next tick (the retry cap is still spent) or —
    worse, for a sealed-confined latch — dispatch another CI-fix worker
    against a reason its own text says retrying can never resolve.
    """
    if not error:
        return False
    text = error.lower()
    return any(sig.lower() in text for sig in CI_FIX_HUMAN_REQUIRED_SIGNALS)


def _try_mechanical_surface_resolution(
    entry: "QueuedMerge", config, error_msg: str | None, gh_ops: "GhOps | None" = None,
) -> "MergeEvent | None":
    """#4152: attempt :func:`coord.conflict_fix.attempt_mechanical_surface_
    resolution` for a ``rebaseable`` conflict :func:`process` just
    confirmed for *entry*, instead of leaving it for the ordinary
    ``CONFLICT`` → ``_dispatch_conflict_fixes`` → conflict-fix-worker path.

    Returns a ``conflict_resolved_mechanically`` event — and leaves *entry*
    ``PENDING`` with ``error`` cleared, so the next pass retries the now-
    clean merge — on confirmed success (the mechanical resolver's own push
    is re-confirmed against the remote, not just its exit code; see that
    function). Also re-anchors *entry* via :func:`live_anchor_entry` on
    success: the resolver force-pushed a brand-new commit onto
    ``entry.branch``, so the cached ``branch_head_sha``/``branch_patch_id``/
    ``target_branch_head_sha`` from before the push would otherwise still
    describe a commit that no longer exists, and the #821/#1475/#1479
    staleness checks (and #3754's CI rerun-budget reset) key on exactly
    those fields to tell "unchanged" from "stale" — this is what makes a
    mechanical resolution void a prior review approval the same way any
    other conflict-fix does.

    Returns ``None`` with *entry* completely untouched the moment *config*
    is unavailable, *error_msg* doesn't classify as ``"rebaseable"``, the
    mechanical resolver declines for any reason (no declared surfaces, no
    local checkout, an uncovered conflicted path, a failing
    ``regen``/``check``, a failed push, …), or — belt and suspenders,
    since :func:`attempt_mechanical_surface_resolution` already guards
    every subprocess call it makes — anything downstream raises: the
    caller's own unchanged ``CONFLICT`` handling must always get a chance
    to run exactly as if this was never attempted, never an exception that
    aborts the whole merge tick before `_save_merge_back` persists it.
    """
    if config is None or classify_conflict(error_msg) != "rebaseable":
        return None
    from coord.conflict_fix import attempt_mechanical_surface_resolution  # noqa: PLC0415

    try:
        result = attempt_mechanical_surface_resolution(entry, config)
    except Exception:  # noqa: BLE001
        _log.exception(
            "#4152 mechanical surface resolution raised for %s#%d (%s) — "
            "falling through to the ordinary conflict-fix path",
            entry.repo_name, entry.issue_number, entry.branch,
        )
        return None
    if not result.ok:
        return None
    entry.state = PENDING
    entry.error = None
    live_anchor_entry(entry, gh_ops)
    return MergeEvent(entry, "conflict_resolved_mechanically", result.detail)


# ── Work-chain resolution (#567) ────────────────────────────────────────────

def _chain_work_ids(entry: "QueuedMerge", pool: list) -> set[str]:
    """Collect every work-assignment id connected to *entry*: by branch
    equality (pre-#567 behaviour) **or** by the ``review_of_assignment_id``
    linkage a bounce-fix worker records back to the assignment it fixes.

    #567: a fix worker dispatched under the #557 remote-interactive-rework
    gap has ``branch=NULL``, so it never matches ``branch == entry.branch``
    and a verdict recorded on it is invisible to ``has_approved_review`` /
    ``has_smoke_verdict``. Every ``WORK_LIKE_TYPES`` assignment dispatched as
    a fix records ``review_of_assignment_id`` pointing at the assignment it
    fixes (``auto_loop.py`` fix dispatch), so the chain is reconstructable
    without a branch match. Expansion runs to a fixed point so multi-hop
    bounce chains (a fix of a fix) are fully covered, not just one hop.

    #1601: the walk used to be forward-only — a known PARENT pulled in its
    CHILD (the fix round), but not the reverse. An entry keyed to the child
    (e.g. the fix round's own approved re-review, per #292 Defect 2's
    re-keying) could not walk *backward* to reach the parent's still-useful
    fields (its ``test_state``/``smoke_test`` verdict, when the fix round
    never re-ran one) whenever branch equality alone didn't already bridge
    the two — the same ``branch=NULL`` gap #567 fixed for the forward
    direction. The expansion is now symmetric: a known row pulls in both its
    recorded children AND its own ``review_of_assignment_id`` parent.
    """
    work_ids: set[str] = set()
    if entry.assignment_id:
        work_ids.add(entry.assignment_id)

    work_assignments = [a for a in pool if getattr(a, "type", None) in WORK_LIKE_TYPES]

    # Branch equality — the original (#292) expansion.
    for a in work_assignments:
        aid = getattr(a, "assignment_id", None)
        branch = getattr(a, "branch", None)
        if aid and branch and branch == entry.branch:
            work_ids.add(aid)

    # review_of_assignment_id chain — covers fix workers with branch=NULL,
    # and multi-iteration bounce chains via a fixed-point expansion. Runs in
    # BOTH directions (#1601) so the chain is the same set regardless of
    # which round in it the entry happens to be keyed to.
    changed = True
    while changed:
        changed = False
        for a in work_assignments:
            aid = getattr(a, "assignment_id", None)
            parent = getattr(a, "review_of_assignment_id", None)
            # Forward: a known parent pulls in its child.
            if aid and parent in work_ids and aid not in work_ids:
                work_ids.add(aid)
                changed = True
            # Backward (#1601): a known child pulls in its own parent.
            if aid and aid in work_ids and parent and parent not in work_ids:
                work_ids.add(parent)
                changed = True

    return work_ids


# ── Branch winner resolution (#1490) ────────────────────────────────────────
#
# A fix/bounce cycle dispatches a fresh WORK_LIKE_TYPES assignment for every
# retry, and every one of them keeps its row in `board.completed` forever —
# all targeting the same branch. `enqueue_approved_work` (the daemon tick)
# and `coord merge`'s own auto-enqueue scan both used to process every such
# row independently and hand each one to `refresh_entry_assignment`, which
# re-keys the ONE queue row that exists for the branch to whichever
# assignment_id it was just called with. Processing three rows on one
# branch in a single pass therefore re-keyed the same entry three times in
# a row and printed three "auto-enqueued" lines for what is — and always
# was — a single queue entry; because the gates
# (`passes_merge_gates`/`has_approved_review`/`has_smoke_verdict`) are
# resolved over the whole branch chain rather than the specific row passed
# in, even the row with a *failed* test_state would pass the gate and win a
# later iteration's re-key, so the "current" key flip-flopped across every
# row on every single tick, forever (#1490's observed bug).
#
# The fix: resolve every branch to a single winner *before* touching the
# queue at all, and never enqueue (or re-announce) the other rows.


def _select_winning_work_assignment(work_assignments: list) -> "Assignment":
    """Pick the one row in *work_assignments* — all sharing one branch —
    that should key the branch's merge-queue entry.

    Prefers the most-recently-dispatched row that already carries a fresh
    terminal smoke verdict (``test_state in ('passed', 'skipped')``) — the
    "approved + test-passed" row the issue asks the queue entry to track.
    Falls back to the most-recently-dispatched row overall when none has
    passed yet (the branch is still mid-cycle; it should still enqueue —
    blocked on the smoke gate — rather than vanish). Ties on
    ``dispatched_at`` (including everything being ``None``, e.g. rows from
    tests or pre-#821 data) resolve to the last one in *work_assignments*
    (typically ``board.completed`` insertion order, i.e. the most recently
    seen row), same tie-break convention as :func:`resolve_entry_key`.
    """
    def _dispatched_at(a) -> float:
        return getattr(a, "dispatched_at", None) or 0

    passed = [
        a for a in work_assignments
        if getattr(a, "test_state", None) in ("passed", "skipped")
    ]
    pool = passed if passed else work_assignments
    winner = pool[0]
    for a in pool[1:]:
        if _dispatched_at(a) >= _dispatched_at(winner):
            winner = a
    return winner


def group_branch_candidates(completed: Iterable) -> list[tuple["Assignment", list]]:
    """Group every done :data:`~coord.models.WORK_LIKE_TYPES` assignment in
    *completed* by ``(repo_name, branch)`` and resolve each group to a
    single winner (#1490).

    Returns one ``(winner, superseded)`` pair per distinct ``(repo_name,
    branch)`` group, in first-seen order (stable — output doesn't jitter
    run to run). ``superseded`` holds the group's other rows (``[]`` when
    there was only one); callers must log them and never enqueue them —
    see :func:`_select_winning_work_assignment` for how the winner is
    chosen.

    Rows missing ``branch``/``assignment_id``, not in ``WORK_LIKE_TYPES``,
    or not ``status == "done"`` are dropped from consideration entirely —
    the same ad-hoc filter both call sites (`enqueue_approved_work`, the
    ``coord merge`` auto-enqueue scan) applied before this was extracted.
    """
    order: list[tuple[str, str]] = []
    groups: dict[tuple[str, str], list] = {}
    for a in completed:
        if getattr(a, "type", None) not in WORK_LIKE_TYPES:
            continue
        if getattr(a, "status", None) != "done":
            continue
        branch = getattr(a, "branch", None)
        aid = getattr(a, "assignment_id", None)
        if not branch or not aid:
            continue
        key = (getattr(a, "repo_name", None), branch)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(a)

    result: list[tuple["Assignment", list]] = []
    for key in order:
        rows = groups[key]
        winner = rows[0] if len(rows) == 1 else _select_winning_work_assignment(rows)
        superseded = [r for r in rows if r is not winner]
        result.append((winner, superseded))
    return result


def _log_superseded(row) -> None:
    """One clear line per row a branch-winner scan skipped (#1490) — so
    "three rows, one queue entry" reads as expected coalescing rather than
    "two got lost"."""
    _log.info(
        "merge-queue: %s#%s assignment %s (branch %s) superseded on this "
        "branch — not enqueued",
        getattr(row, "repo_name", None),
        getattr(row, "issue_number", None),
        getattr(row, "assignment_id", None),
        getattr(row, "branch", None),
    )


# ── Gate registry lookups (#3261 S-3) ───────────────────────────────────────
#
# `coord.pipeline` imports `requires_uat`/`evaluate_uat_verdict` from THIS
# module at module level (#3261 S-2's `GATE_REGISTRY` wraps them) — so a
# module-level `from coord.pipeline import GATE_REGISTRY` here would
# deadlock the cycle (whichever module loads first would hit the other
# still mid-initialization). The import below is deferred into the
# functions that need it instead; both modules are always fully loaded by
# the time a gate check actually runs, so it's a cheap `sys.modules` cache
# hit, not a real re-import.
#
# Only "uat" has a `GateSpec` row today (#3261 S-2) — "review"/"test" don't
# yet (the epic explicitly allows deferring their registry rows to a later
# slice; see the #3261 issue). `_registry_gate_name` is a passthrough for
# any key without a row, so `requires_review`/`requires_smoke` keep their
# exact current behaviour, and picking up a future "review"/"test"
# `GateSpec` needs no further change here — just the registry row.


def _registry_gate_name(key: str) -> str:
    """Resolve *key* to its canonical name via
    :data:`coord.pipeline.GATE_REGISTRY` when *key* has a row there, else
    return *key* unchanged (see the module comment above this function)."""
    from coord.pipeline import GATE_REGISTRY

    spec = GATE_REGISTRY.get(key)
    return spec.name if spec is not None else key


def _gate_in_effective_gates(gate_key: str, entry: "QueuedMerge", config) -> bool:
    """True when *gate_key* (registry-resolved, see :func:`_registry_gate_name`)
    is present in *entry*'s effective gate list.

    Effective gate list: ``entry``'s own ``required_gates`` when set, falling
    back to ``config.pipeline.default_gates`` otherwise (#1213) — the
    resolution rule :func:`requires_review`/:func:`requires_smoke`/
    :func:`requires_uat` all share. Extracted here once (#2096: one question,
    one answer) instead of repeating ``gates = ...; return X in gates`` at
    each call site. Caller is responsible for the ``config.pipeline is None``
    short-circuit — its return value differs per gate (True for review,
    False for smoke/uat), so it can't live in this shared helper.
    """
    pipeline = getattr(config, "pipeline", None)
    if pipeline is None:
        return False
    gates = getattr(entry, "required_gates", None) or (pipeline.default_gates or [])
    return _registry_gate_name(gate_key) in gates


# ── Review gate (#253) ──────────────────────────────────────────────────────

def requires_review(entry: "QueuedMerge", config) -> bool:
    """True when *entry* must have an approved review before merging.

    Honours ``config.reviews.enabled`` (the master switch for the
    adversarial review feature) and the *effective* gate list: ``entry``'s
    own ``required_gates`` when set, falling back to
    ``config.pipeline.default_gates`` otherwise (#1213).  ``entry`` is
    duck-typed — both ``QueuedMerge`` (``required_gates`` snapshotted at
    :func:`enqueue` time, commit-bound) and ``Assignment`` (``required_gates``
    resolved from ``config.pipeline.labels`` at dispatch time, see
    :func:`coord.brain.resolve_required_gates`) carry the attribute, so
    ``coord.merge_queue.plan`` can pass either.  Untagged work — the entry
    has no override — behaves exactly as before this change: the default
    policy applies. Explicit-only overrides (``--skip-review``) remain
    available as a manual escape hatch on top of this.
    """
    if not getattr(config, "reviews", None) or not config.reviews.enabled:
        return False
    pipeline = getattr(config, "pipeline", None)
    if pipeline is None:
        return True
    return _gate_in_effective_gates("review", entry, config)


def _backfill_branch_patch_id(entry: "QueuedMerge", gh_ops: "GhOps | None") -> str | None:
    """Return ``entry.branch_patch_id``, computing and persisting it via
    *gh_ops* when null, or ``None`` when it can't be determined.

    #1506: ``entry.branch_patch_id`` is normally populated by :func:`process`
    before the review/smoke gates run, but any entry that reaches
    :func:`has_approved_review` / :func:`find_scoped_review_candidate`
    without having gone through that backfill first — most notably every
    queue row whose approved review predates #1475, which never got a
    chance to backfill it — has ``branch_patch_id: None`` forever, and a
    null there previously meant "cannot prove identical", voiding an
    approval for a diff that had not changed by one byte.

    The base passed is *entry.target_branch* — a branch **name**, resolved
    by GitHub's three-dot compare API (:func:`coord.github_ops.
    get_branch_patch_id`) to the true merge-base of the two refs — never the
    PR's recorded ``baseRefOid``. Using ``baseRefOid`` produces a false
    mismatch once the base branch has advanced past the PR's original fork
    point (#1506's investigation hit exactly this).

    ``gh_ops=None`` (no client available) or a missing repo/base/branch on
    *entry* returns ``None`` without any I/O — callers fail closed exactly as
    before. A successful computation is written back onto *entry* so the
    ``gh api compare`` round trip happens at most once per entry; the caller
    is responsible for persisting the entry (e.g. ``save_queue``) same as
    the existing ``branch_head_sha``/``branch_patch_id`` backfills in
    :func:`process`.
    """
    if gh_ops is None:
        return None
    repo = getattr(entry, "repo_github", None)
    base = getattr(entry, "target_branch", None)
    branch = getattr(entry, "branch", None)
    if not repo or not base or not branch:
        return None
    try:
        computed = gh_ops.get_branch_patch_id(repo, base, branch)
    except Exception:  # noqa: BLE001 — fail-safe: unknown patch-id is not blocking
        return None
    if computed is not None:
        try:
            entry.branch_patch_id = computed
        except Exception:  # noqa: BLE001 — best effort; a read-only entry just recomputes next time
            pass
    return computed


# #2704: the honest reason for a review/smoke gate refusal when the
# underlying cause is that this caller could not read the branch's live head
# SHA at all — GitHub unreachable, `gh` unauthenticated, or (the incident
# that filed this) a secondary rate limit. Before #2704 the two gates
# inverted in OPPOSITE directions on exactly this condition: the review gate
# folded it into the generic "review required but not approved" (a
# fabricated refusal — see `ApprovalScan.unknown_head`, which already
# distinguished this case but never reached the reason string), while
# `evaluate_smoke_verdict` silently skipped every staleness compare it
# couldn't make and returned SMOKE_OK (a fabricated pass — see
# `SMOKE_UNKNOWN`). Both gates now report THIS string instead, so:
#   - the operator sees the real cause, not a fictitious "not approved"/
#     "passing" verdict;
#   - `coord.drive._merge_gate_kind` recognizes it as its own kind (neither
#     "review" nor "smoke"), so the auto-loop WAITS for the probe to recover
#     instead of escalating a re-review or a Test re-run for a gate that was
#     never actually evaluated.
UNKNOWN_BRANCH_HEAD_REASON = (
    "branch head unknown — cannot evaluate freshness gates (GitHub "
    "unreachable, unauthenticated, or rate-limited; retry once it recovers)"
)

# #4330: the bracketed suffix `unknown_branch_head_reason` appends when
# *probe_error* is a CONFIRMED-permanent `GhBranchNotFoundError` — never
# "retry once it recovers" wording, because nothing ever will. Kept as its
# own substring (rather than reusing the #2809 rate-limit bracket shape) so
# `is_branch_head_confirmed_gone_reason` below can tell the two bracket
# kinds apart without re-deriving the error's own type, and so
# `coord.drive`'s auto-loop can route a confirmed-permanent row to
# reconcile/escalate instead of its #2704/#3479 wait-and-reprobe arm, which
# exists specifically for the OTHER case (a probe that can still recover).
BRANCH_HEAD_CONFIRMED_GONE_MARKER = "confirmed gone:"

# The bracketed suffix `unknown_branch_head_reason_for_entry` appends when a
# live read confirms the branch's only PR is closed without merging —
# distinct from both the bare constant (no probe error to report) and
# `BRANCH_HEAD_CONFIRMED_GONE_MARKER` (the branch ref itself is gone). A
# closed PR with nothing left to merge is its own permanent cause, never the
# "GitHub unreachable ... retry" wording — see that function's docstring.
BRANCH_HEAD_PR_CLOSED_MARKER = "pr closed without merging:"


def is_branch_head_confirmed_gone_reason(reason: str | None) -> bool:
    """True when *reason* (any :func:`unknown_branch_head_reason` result)
    names a CONFIRMED-permanent branch absence rather than a transient probe
    failure — see :data:`BRANCH_HEAD_CONFIRMED_GONE_MARKER`.

    #4330: the ``UNKNOWN_BRANCH_HEAD_REASON`` prefix is unchanged either
    way (see that function's own docstring), so a caller that only
    substring-matches the PREFIX (every existing ``_merge_gate_kind`` call
    site) still recognizes this as the same gate kind; a caller that needs
    to react differently to the permanent case specifically — never wait
    for a probe that cannot recover — calls this too.
    """
    return bool(reason) and BRANCH_HEAD_CONFIRMED_GONE_MARKER in reason.lower()


def is_branch_head_pr_closed_reason(reason: str | None) -> bool:
    """True when *reason* (any :func:`unknown_branch_head_reason_for_entry`
    result) names a CONFIRMED closed-without-merging PR rather than a
    transient probe failure or a confirmed-gone branch — see
    :data:`BRANCH_HEAD_PR_CLOSED_MARKER`.

    Mirrors :func:`is_branch_head_confirmed_gone_reason` exactly — the
    ``UNKNOWN_BRANCH_HEAD_REASON`` prefix is unchanged either way, so a
    caller that only substring-matches the prefix (every existing
    ``_merge_gate_kind`` call site) still recognizes this as the same gate
    kind; a caller that needs to react differently to this specific cause —
    e.g. escalate rather than wait for a probe that cannot recover — calls
    this too.
    """
    return bool(reason) and BRANCH_HEAD_PR_CLOSED_MARKER in reason.lower()


def unknown_branch_head_reason(
    probe_error: "GhTransientError | GhBranchNotFoundError | None" = None,
) -> str:
    """:data:`UNKNOWN_BRANCH_HEAD_REASON`, enriched with *probe_error*'s
    structured detail when there is any to add (#2809, extended by #4330).

    #2809: the generic string collapses three very different causes — GitHub
    unreachable, `gh` unauthenticated, or rate-limited — into one sentence an
    operator cannot act on differently. When *probe_error* is the
    :class:`~coord.github_ops.GhRateLimitError` subclass (raised by a live
    :func:`~coord.github_ops.get_branch_sha` call, threaded through by
    :func:`_gh_get_branch_sha`/:func:`live_gate_entry`), this appends the
    real HTTP status, GitHub request ID, and (when GitHub sent one) the
    ``Retry-After`` wait — exactly the detail the issue's evidence shows was
    being silently discarded.

    #4330: when *probe_error* is a
    :class:`~coord.github_ops.GhBranchNotFoundError` — a CONFIRMED 404, not
    a transient failure — this appends the
    :data:`BRANCH_HEAD_CONFIRMED_GONE_MARKER`-tagged detail instead: a
    permanent fact (the branch does not exist on GitHub), never a "retry
    once it recovers" claim. Checked ahead of the generic
    status/request-id/retry-after read below, which would otherwise find
    none of those attributes on a `GhBranchNotFoundError` and silently
    collapse it to the bare, misleadingly-transient-sounding constant —
    exactly the #4330 incident: two permanently-dead rows read as
    transient and never cleared.

    Returns the UNCHANGED constant — byte for byte — whenever *probe_error*
    is ``None`` or carries no structured detail (e.g. a plain
    :class:`~coord.github_ops.GhTransientError` for an auth/network failure,
    or a caller whose ``gh_ops`` stand-in doesn't support
    ``raise_on_transient`` at all): every existing caller of the bare
    constant, and every :func:`_merge_gate_kind` classifier that substring-
    matches against it, keeps working unchanged — this only ever ADDS a
    suffix, never rewords the prefix `_merge_gate_kind` depends on.
    """
    if probe_error is None:
        return UNKNOWN_BRANCH_HEAD_REASON
    if isinstance(probe_error, GhBranchNotFoundError):
        return (
            f"{UNKNOWN_BRANCH_HEAD_REASON} [{BRANCH_HEAD_CONFIRMED_GONE_MARKER} "
            f"{probe_error} — stale row, branch gone; reconcile or escalate, "
            "do not retry (#4330)]"
        )
    status = getattr(probe_error, "status_code", None)
    request_id = getattr(probe_error, "request_id", None)
    retry_after = getattr(probe_error, "retry_after_s", None)
    if status is None and request_id is None and retry_after is None:
        return UNKNOWN_BRANCH_HEAD_REASON
    secondary = getattr(probe_error, "secondary", False)
    bits = []
    if status is not None:
        kind = "secondary rate limit" if secondary else "rate limit"
        bits.append(f"GitHub {kind}, HTTP {status}")
    if request_id:
        bits.append(f"request {request_id}")
    if retry_after is not None and retry_after > 0:
        bits.append(f"retry after ~{retry_after:.0f}s")
    return f"{UNKNOWN_BRANCH_HEAD_REASON} [{', '.join(bits)}]"


def unknown_branch_head_reason_for_entry(
    entry: Any,
    gh_ops: "GhOps | None" = None,
) -> str:
    """:func:`unknown_branch_head_reason`, refined by a live PR-state read
    for one cause the probe-error-only version can never name: the branch's
    only PR being CLOSED without merging.

    A closed PR leaves no live PR for the freshness/CI gates to read — a
    permanent fact an operator can act on, never a "retry once it recovers"
    situation — so it gets its own distinct reason instead of collapsing
    into the generic "GitHub unreachable, unauthenticated, or rate-limited"
    wording.

    Checked only when *gh_ops* is supplied and *entry*'s own
    ``branch_head_probe_error`` isn't already a CONFIRMED-gone
    :class:`~coord.github_ops.GhBranchNotFoundError` — that cause is more
    specific than "its PR is closed" (the branch ref itself doesn't exist)
    and must keep winning, exactly as :func:`unknown_branch_head_reason`
    already prioritizes it over the generic transient read.

    Reuses :func:`coord.entry_truth._live_pr_facts` — the one function that
    already answers "what is this branch's live PR state", also used to
    derive ``EntryTruth.pr_state`` — rather than re-deriving the OPEN/
    MERGED/CLOSED/NONE priority order a second, independently-maintained
    way. Imported locally to avoid a circular module-level dependency
    between this module and ``coord.entry_truth``.

    Every existing caller of the bare :func:`unknown_branch_head_reason`
    wrapped by this one keeps working unchanged whenever the live PR-state
    read can't confirm CLOSED — an open/merged/not-yet-opened PR, or a
    *gh_ops* that can't answer the question at all (``_live_pr_facts``
    fails closed to ``"unknown"``/``"none"`` for either), falls straight
    through to that function's own probe-error-keyed reason.
    """
    probe_error = getattr(entry, "branch_head_probe_error", None)
    if gh_ops is not None and not isinstance(probe_error, GhBranchNotFoundError):
        from coord.entry_truth import _live_pr_facts  # noqa: PLC0415

        pr_state, _pr_number, _pr_mergeable = _live_pr_facts(
            gh_ops,
            getattr(entry, "repo_github", None),
            getattr(entry, "branch", None),
        )
        if pr_state == "closed":
            return (
                f"{UNKNOWN_BRANCH_HEAD_REASON} [{BRANCH_HEAD_PR_CLOSED_MARKER} "
                "its only PR was closed without merging — no live PR left "
                "for the freshness/CI gates to read; reconcile or escalate, "
                "do not retry (#4349)]"
            )
    return unknown_branch_head_reason(probe_error)


class ApprovalScan(NamedTuple):
    """The result of one walk over *board*'s approving reviews for an entry.

    #2085/#2096: two surfaces ask about the same walk and must not answer it
    with two implementations that merely agree today —

    - ``approved`` — the merge gate's verdict. :func:`has_approved_review`
      is exactly this field, so every gate caller is unchanged.
    - ``unknown_head`` — True when an approving review was refused *only*
      because the entry's branch head SHA was unknown to this caller
      (``branch_head_sha is None``), rather than because it was confirmed
      to differ from ``review_head_sha``. The two are indistinguishable in
      a bool, but they mean opposite things to a read-only display:
      "confirmed superseded" vs "not yet checked". :func:`display_error`
      needs that distinction (see its docstring); the gate deliberately
      does not — both fail closed there.

      #2704 follow-up: "not yet checked" is only honest while nothing else
      settled the question. When the chain's LATEST verdict-bearing review
      is a ``request-changes`` (the #2085/#1966 chain: approve, then a fix
      round, then an explicit refusal), the reviewer refused on the record
      — that verdict needs no head SHA to be true, so ``unknown_head`` is
      False and every surface reads the genuine refusal. See
      :func:`_latest_review_verdict`.

    - ``review_assignment`` — (#3502) the approving review's own
      :class:`~coord.models.Assignment`, when ``approved`` is ``True`` and
      ``None`` otherwise. Added so a caller that needs to read something
      ELSE off the SAME approving review (e.g. its own `ISSUE_RESOLUTION:`
      judgment, via :func:`coord.review.fetch_review_findings_from_github`)
      reuses this one walk instead of re-implementing "which review
      approved this" a second time (#2096: one question, one answer).
    """

    approved: bool
    unknown_head: bool
    review_assignment: Assignment | None = None


def _review_covers_chain(review: Any, branch_work_ids: set | frozenset) -> bool:
    """True when *review* (a ``type == "review"`` :class:`~coord.models.
    Assignment`) covers *branch_work_ids* — the work chain
    :func:`_chain_work_ids` already resolved for the entry being gated.

    Two independent ways a review can cover the chain (#4269, #2096 "one
    question, one answer" — the two call sites below, :func:`scan_approved_
    reviews` and :func:`_latest_review_verdict`, must never answer this
    differently):

    - ``review_of_assignment_id`` names one of *branch_work_ids* directly —
      the ordinary case.
    - ``review_scoped_work_id`` does instead. A scoped re-review
      (:func:`coord.review.dispatch_scoped_review`) is DISPATCHED with
      ``review_of_assignment_id`` still pinned to the #3310 claim key — the
      round the scoped review supersedes, often the chain's root — while
      ``review_scoped_work_id`` names the work leg it actually reviewed.
      `coord.auto_loop`'s own completion processing later repoints
      ``review_of_assignment_id`` onto that same leg durably, but only once
      that tick has run; reading ``review_scoped_work_id`` here too means a
      review counts the moment it is dispatched, not only after that later,
      asynchronous repoint lands. #4269 traced a live incident to exactly
      that gap: the drive's own synchronous merge attempt read a board
      snapshot from the window between a scoped review's completion and the
      repoint tick, read `review_required`, and escalated — while `coord
      gates`/`coord review-reaffirm`, reading moments later (after the
      repoint, or independently via this same scoped field), agreed the
      branch was approved. Consulting ``review_scoped_work_id`` directly
      closes that window instead of narrowing it.
    """
    if getattr(review, "review_of_assignment_id", None) in branch_work_ids:
        return True
    return getattr(review, "review_scoped_work_id", None) in branch_work_ids


def _latest_review_verdict(pool, branch_work_ids: set | frozenset) -> str | None:
    """The verdict of the most-recently-dispatched *verdict-bearing* review
    in *pool* covering any of *branch_work_ids*, or ``None`` when the chain
    has no completed verdict at all.

    Reviews still in flight (``review_verdict is None``) are skipped — an
    unfinished review settles nothing. Ties on ``dispatched_at`` (including
    everything being ``None``, e.g. rows from tests or pre-#821 data)
    resolve to the last matching row in *pool* order, the same tie-break
    convention as :func:`_select_winning_work_assignment`.

    This is the same "latest review wins" reading the board's per-issue
    stage projection uses for its ``review`` badge, which is why the two
    surfaces can no longer disagree about a superseded approval (#2085).
    """
    winner: str | None = None
    winner_at = float("-inf")
    for a in pool:
        if getattr(a, "type", None) != "review":
            continue
        if not _review_covers_chain(a, branch_work_ids):
            continue
        verdict = getattr(a, "review_verdict", None)
        if verdict is None:
            continue
        at = getattr(a, "dispatched_at", None) or 0.0
        if at >= winner_at:
            winner, winner_at = verdict, at
    return winner


def _resolve_ancillary_config(
    entry: "QueuedMerge",
    gh_ops: "GhOps | None",
    config,
    ancillary_files: list[str] | None,
    ancillary_gh_ops: "GhOps | None",
) -> tuple[list[str] | None, "GhOps | None"]:
    """Resolve *ancillary_files*/*ancillary_gh_ops* from *config* (#3707)
    for a caller that passed the live ``Config`` but not the two resolved
    values directly.

    Every one of this module's "is this approved?" surfaces
    (:func:`has_approved_review`, :func:`scan_approved_reviews`,
    :func:`find_scoped_review_candidate`) must answer the #3707
    ancillary-rebase question identically to every other — a caller that
    resolved ``config.repo(entry.repo_name).ancillary_files`` and threaded
    *gh_ops* as *ancillary_gh_ops* itself at only SOME call sites, while
    others kept calling with neither, is exactly the #2096 split-brain this
    helper exists to prevent: one surface (e.g. `coord/review.py`'s dispatch
    gate) treating a rebase as still-approved while another (this module's
    OWN merge gate) still sees it as stale, permanently wedging the queue
    row with no automated recovery.

    *ancillary_files*/*ancillary_gh_ops* passed explicitly always win —
    *config* is purely a convenience for a caller that doesn't already have
    the resolved values on hand, never a second source of truth that could
    disagree with them. ``config is None`` (a caller not yet updated to
    thread it) leaves both arguments exactly as given, i.e. today's
    pre-#3707-split-brain-fix behaviour.
    """
    if config is not None:
        if ancillary_files is None:
            # Fail closed, not loud: *config* here is sometimes a minimal
            # test double or a caller-specific partial stand-in that models
            # only the subset of ``Config`` its own gate check needs (no
            # ``.repo()`` at all) — that is a "no ancillary-exemption data
            # available" situation, identical in effect to ``config is
            # None``, never a crash this question didn't exist to answer
            # before #3707.
            try:
                repo_cfg = config.repo(getattr(entry, "repo_name", None))
            except Exception:  # noqa: BLE001 — see docstring: fail closed
                repo_cfg = None
            if repo_cfg is not None:
                ancillary_files = list(getattr(repo_cfg, "ancillary_files", None) or [])
        if ancillary_gh_ops is None:
            ancillary_gh_ops = gh_ops
    return ancillary_files, ancillary_gh_ops


def has_approved_review(
    entry: "QueuedMerge",
    board,
    gh_ops: "GhOps | None" = None,
    *,
    ancillary_files: list[str] | None = None,
    ancillary_gh_ops: "GhOps | None" = None,
    config=None,
) -> bool:
    """True when a completed review with ``review_verdict='approve'`` exists
    on *board* for the work assignment behind *entry*.

    Thin wrapper over :func:`scan_approved_reviews` — this is the merge
    gate's verdict and nothing else. See that function for the walk itself.

    Scans both active and completed assignments — a review whose findings
    were just posted may still be on ``board.active`` for a tick before
    reconcile moves it to ``completed``.  We accept either, since the
    verdict is what matters.

    #292 (Defect 1): after a review bounce the queue entry may be keyed to
    the *original* work assignment while the approved re-review is linked to
    the *fix* work assignment.  To handle this we collect **all** work
    assignment IDs connected to the entry — by shared branch, or (#567) by
    the ``review_of_assignment_id`` chain, which also catches fix workers
    dispatched with ``branch=NULL`` — and accept any approved review that
    points to any of them.

    #1475: a SHA mismatch alone no longer voids the approval outright. When
    the branch's current content-addressed patch-id (``branch_patch_id``)
    matches the patch-id captured at review time (``review_patch_id``), the
    SHA moved but the diff didn't — e.g. a conflict-fix rebase that resolved
    cleanly — so the approval still covers this content. Missing either
    patch-id fails closed to the pre-#1475 behaviour (stale, re-review) —
    UNLESS *gh_ops* is supplied, in which case a null ``branch_patch_id`` is
    computed on demand (#1506) rather than treated as an unrecoverable
    mismatch; see :func:`_backfill_branch_patch_id`.

    #3707: *ancillary_files* (the repo's configured
    ``Repo.ancillary_files``, e.g. ``["CHANGELOG.md", "README.md"]``) and
    *ancillary_gh_ops* are a second, independent escape hatch — a SHA
    mismatch whose entire delta is confined to those paths also still
    covers the current head, regardless of patch-id. Deliberately a
    separate argument from *gh_ops*: that one also drives
    :func:`_backfill_branch_patch_id`'s on-demand network fetch, and a
    caller must opt into *that* I/O independently of this one.

    #3749: a third, independent escape hatch shares *ancillary_gh_ops*
    with the one above rather than *gh_ops* — see
    :func:`_review_delta_is_context_only`. A SHA mismatch whose base-relative
    diff changed only in context lines (a rebase, a zero-conflict
    base-merge) also still covers the current head, for ANY file, not just
    a configured ancillary set. It activates behind the same opt-in as the
    #3707 check on purpose: a caller must not be able to enable one
    base-relative-diff check without the other.

    *config*, when supplied, resolves *ancillary_files*/*ancillary_gh_ops*
    automatically via :func:`_resolve_ancillary_config` — pass the live
    ``Config`` instead of resolving ``config.repo(entry.repo_name)
    .ancillary_files`` and threading *gh_ops* as *ancillary_gh_ops*
    yourself, so every call site answers the #3707 question the same way
    (#2096). Explicit *ancillary_files*/*ancillary_gh_ops* still win if a
    caller passes both.

    #4269: a review matches the work chain via :func:`_review_covers_chain`
    — ``review_of_assignment_id`` OR ``review_scoped_work_id`` — so a scoped
    re-review covers its chain the instant it is dispatched, not only once
    `coord.auto_loop`'s later, asynchronous repoint of
    ``review_of_assignment_id`` has landed. This is also what lets
    :func:`coord.gates.build_gate_report` (``coord gates``) and this
    function's own callers (`coord merge`'s gate) agree on the same
    approval the moment a scoped review completes, never only after that
    repoint tick happens to have run first on whichever host reads next.
    """
    ancillary_files, ancillary_gh_ops = _resolve_ancillary_config(
        entry, gh_ops, config, ancillary_files, ancillary_gh_ops
    )
    return scan_approved_reviews(
        entry,
        board,
        gh_ops,
        ancillary_files=ancillary_files,
        ancillary_gh_ops=ancillary_gh_ops,
    ).approved


def scan_approved_reviews(
    entry: "QueuedMerge",
    board,
    gh_ops: "GhOps | None" = None,
    *,
    ancillary_files: list[str] | None = None,
    ancillary_gh_ops: "GhOps | None" = None,
    config=None,
) -> ApprovalScan:
    """Walk *board* for an approving review covering *entry*'s work chain.

    The single implementation behind both :func:`has_approved_review` (the
    merge gate) and :func:`display_error`'s read-only recompute — see
    :class:`ApprovalScan` for why the second one needs more than the bool.

    *config*, when supplied, resolves *ancillary_files*/*ancillary_gh_ops*
    via :func:`_resolve_ancillary_config` (#3707) for a caller that has the
    live ``Config`` but not those two values already in hand — every
    caller of this scan must answer the ancillary-rebase question the same
    way (#2096), so prefer passing *config* over leaving a call site on the
    pre-#3707 default of "never exempt".

    #3749: *ancillary_gh_ops* also gates a second, independent
    base-relative-diff check — see :func:`_review_delta_is_context_only` —
    that covers a patch-id mismatch produced by context-line churn alone
    (a rebase, a zero-conflict base-merge), for any file. It deliberately
    shares *ancillary_gh_ops* rather than the raw *gh_ops* parameter so a
    caller can never opt into one base-relative-diff check without the
    other.
    """
    ancillary_files, ancillary_gh_ops = _resolve_ancillary_config(
        entry, gh_ops, config, ancillary_files, ancillary_gh_ops
    )
    # #3749: shared across every _review_delta_is_ancillary_only/
    # _review_delta_is_context_only call this scan makes — both check the
    # exact same (repo, base_branch, sha) compare, and current_sha is the
    # same across every pool entry too, so a single dict spanning the whole
    # scan avoids a repeat `gh api compare` round trip per loop iteration.
    diff_cache: dict[tuple[str, str, str], str | None] = {}
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])

    branch_work_ids = _chain_work_ids(entry, pool)

    if not branch_work_ids:
        return ApprovalScan(approved=False, unknown_head=False)

    # #821: commit-bound check.  If the entry has a branch_head_sha (set at
    # process() time from the live branch tip) and the review has a
    # review_head_sha (set when the review assignment ran), an approval only
    # counts when the two SHAs match — i.e. no new commits were pushed after
    # the review completed.  When the review has no review_head_sha at all
    # (pre-#821 rows, SHA tracking never available for that verdict) the
    # check is skipped — nothing to compare against, unchanged from before
    # #821 existed.
    #
    # #2085: a review WITH a review_head_sha but a caller that cannot supply
    # entry.branch_head_sha (a raw work Assignment — no such attribute; a
    # QueuedMerge whose branch was deleted — attribute present but None) is
    # the opposite case and must fail CLOSED, not skip the check. Before
    # #2085 `current_sha is None` fell through to the same "return True" as
    # "review predates SHA tracking", so any caller that didn't populate
    # branch_head_sha (the board's stage projection, `enqueue_approved_work`,
    # a queue row whose branch had just been deleted) silently accepted a
    # superseded approval — see #2085 for the observed #1966 chain and the
    # deleted-branch READY flip this produced.
    current_sha = getattr(entry, "branch_head_sha", None)
    current_patch_id = getattr(entry, "branch_patch_id", None)
    patch_id_attempted = current_patch_id is not None
    # #2085: set when an approval is refused *purely* because `current_sha`
    # is unknown here — see `ApprovalScan.unknown_head`.
    unknown_head = False

    for a in pool:
        if getattr(a, "type", None) != "review":
            continue
        if not _review_covers_chain(a, branch_work_ids):
            continue
        if getattr(a, "review_verdict", None) != "approve":
            continue
        review_sha = getattr(a, "review_head_sha", None)
        # #2085: `current_sha is None` (branch head unknown to this caller)
        # is folded into the same "not confirmed fresh" branch as an actual
        # mismatch — previously it skipped straight to `return True` below,
        # which is exactly the fail-open gap #2085 documents. A review with
        # no `review_head_sha` at all (the `review_sha is not None` guard)
        # still takes the legacy no-SHA-to-compare path unchanged.
        if review_sha is not None and (current_sha is None or review_sha != current_sha):
            # #1475: the SHA moved (or is unknown) — before declaring the
            # approval stale/unconfirmed, check whether the underlying
            # content is identical via patch-id. A pure rebase (no conflict)
            # replays the identical diff against a new base and produces the
            # same patch-id even though the commit SHA changed; a conflict
            # resolution or a genuine content change produces a different
            # one. Fail closed when either patch-id is unavailable — which
            # it always is when *entry* has no way to supply one (e.g. a raw
            # work Assignment with no `branch_patch_id` attribute and
            # *gh_ops* is ``None``), so a caller with no live SHA/patch-id
            # access correctly can never confirm freshness and falls to
            # `continue` → ``False``.
            review_patch_id = getattr(a, "review_patch_id", None)
            if review_patch_id is not None:
                if current_patch_id is None and not patch_id_attempted:
                    # #1506: compute-once, not fail-closed-forever.
                    current_patch_id = _backfill_branch_patch_id(entry, gh_ops)
                    patch_id_attempted = True
                if current_patch_id is not None and review_patch_id == current_patch_id:
                    # content-identical rebase — approval still covers it
                    return ApprovalScan(approved=True, unknown_head=False, review_assignment=a)
            if current_sha is not None and _review_delta_is_ancillary_only(
                ancillary_gh_ops,
                getattr(entry, "repo_github", None),
                ancillary_files,
                getattr(entry, "target_branch", None),
                review_sha,
                current_sha,
                diff_cache,
            ):
                # #3707: the rebase delta is confined to ancillary paths
                # (CHANGELOG.md/README.md, per repo config) — approval
                # still covers it, same as a content-identical patch-id.
                return ApprovalScan(approved=True, unknown_head=False, review_assignment=a)
            if current_sha is not None and _review_delta_is_context_only(
                ancillary_gh_ops,
                getattr(entry, "repo_github", None),
                getattr(entry, "target_branch", None),
                review_sha,
                current_sha,
                diff_cache,
            ):
                # #3749: the patch-id changed only because upstream churn
                # shifted the diff's context lines (a rebase, a
                # zero-conflict base-merge) — the reviewed hunks' own
                # content is byte-identical, so the approval still covers
                # the current head. No ancillary-files allow-list gates
                # this (unlike the check above, it's sound for any file),
                # but it shares that check's *gh_ops* argument on purpose:
                # both base-relative-diff checks must activate behind the
                # SAME explicit per-call opt-in, so a caller that only
                # intends to opt into one never silently gets the other.
                return ApprovalScan(approved=True, unknown_head=False, review_assignment=a)
            if current_sha is None:
                # Refused because we don't KNOW the head, not because we
                # checked and it moved. Same (closed) gate verdict, but a
                # display surface must not call this "not approved".
                unknown_head = True
            continue  # stale/unconfirmed: cannot prove this approval covers the current head
        return ApprovalScan(approved=True, unknown_head=False, review_assignment=a)
    if unknown_head and _latest_review_verdict(pool, branch_work_ids) != "approve":
        # #2704 follow-up: an unreadable branch head only explains the
        # refusal while the approval is the chain's last word. The #1966
        # chain (approve → fix round → request-changes) ends in an explicit
        # refusal, which is true regardless of what the head SHA is — so
        # reporting "branch head unknown" here would hide a real
        # request-changes behind a transient-looking probe failure, and
        # would tell `coord.drive` to WAIT for a probe that can never
        # unblock it. Fall back to the confirmed refusal.
        unknown_head = False
    return ApprovalScan(approved=False, unknown_head=unknown_head)


@dataclass
class _ApprovalProbe:
    """Minimal :class:`QueuedMerge`-shaped stand-in for :func:`scan_approved_reviews`
    (#4002), for a caller that has only a bare work ``Assignment`` in hand —
    not a real queue entry with ``repo_github``/``target_branch`` populated.

    Deliberately carries no ``branch_patch_id``: see
    :func:`head_already_approved`'s docstring for why that's the correct
    choice for its narrower question, not an oversight.
    """

    assignment_id: str
    branch: str
    branch_head_sha: str | None = None
    branch_patch_id: str | None = None


def head_already_approved(
    board,
    *,
    assignment_id: str,
    branch: str,
    branch_head_sha: str | None,
) -> bool:
    """Is *branch*'s current head (*branch_head_sha*) already covered by an
    approving review somewhere in *assignment_id*'s work chain? (#4002)

    The ONE answer a dispatch-side pre-check
    (:func:`coord.review.claim_review_item_dispatch_gate`) and the fix
    loop's verdict decision (:func:`coord.auto_loop.process_review_completion`)
    both call, so neither can disagree with the merge gate's own
    :func:`has_approved_review` about the same commit (#2096 — "one
    question, one answer"): this is a thin wrapper around the exact same
    :func:`scan_approved_reviews` walk that function uses, built from only
    the bare fields a caller holding a work ``Assignment`` (not a
    ``QueuedMerge`` entry) has on hand.

    Content-identical-rebase / ancillary-files / context-only-diff
    carry-forward (#1475/#3707/#3749) are deliberately NOT consulted here —
    those need a real ``QueuedMerge``'s ``repo_github``/``target_branch``
    plus a live diff fetch, which no caller of this function has cheaply
    available. This answers only the narrower, free question "is this
    EXACT head approved", which is all a dispatch gate or a fix-loop
    decision needs: a content-preserving rebase changes the SHA, so it
    reads as NOT covered here and gets a fresh (scoped) review the same as
    before #4002 — the acceptance criterion that a new commit always gets
    reviewed again stays true either way.

    ``branch_head_sha`` unknown (``None``/empty) fails closed to ``False``
    — same posture as :func:`scan_approved_reviews`'s own ``unknown_head``
    handling: a caller that can't confirm the current head never gets to
    claim it's already approved.

    A matched approval whose own ``review_head_sha`` is ``None`` (a
    pre-#821 row, or any row written without that column — e.g. the
    ``review-reaffirm`` UPDATE path, `coord/state.py`) is deliberately
    rejected here even though :func:`scan_approved_reviews` itself falls
    through its "no SHA to compare against" legacy branch and reports that
    case as approved for ANY current head. That fallback is correct for
    the merge gate, which has no fresher signal to fall back on. It is
    wrong for this function's narrower question: without a real
    ``review_head_sha`` there is nothing confirming the match is *this*
    head rather than some earlier one, and treating it as proof here would
    turn the dispatch gate into a permanent lock-out — every later
    dispatch (including a fresh commit's) would see the same unconditioned
    `True` and refuse forever, with no escape hatch.
    """
    if not branch or not branch_head_sha:
        return False
    probe = _ApprovalProbe(
        assignment_id=assignment_id,
        branch=branch,
        branch_head_sha=branch_head_sha,
    )
    scan = scan_approved_reviews(probe, board)
    if not scan.approved:
        return False
    review = scan.review_assignment
    return bool(
        review is not None
        and getattr(review, "review_head_sha", None) == branch_head_sha
    )


def full_review_already_approves_head(
    board,
    *,
    assignment_id: str,
    branch: str,
    branch_head_sha: str | None,
) -> bool:
    """Narrower sibling of :func:`head_already_approved`: is *branch*'s
    current head already covered by a FULL (non-scoped) approving review,
    specifically?

    :func:`coord.review.dispatch_review`'s
    ``require_full_review_for_out_of_delta_gate`` caller needs exactly this
    question, not :func:`head_already_approved`'s — that caller's whole
    point is to dispatch a full review on top of a head a *scoped* review
    already approved, so the plain "any approving review" answer would
    refuse the very dispatch it exists to make. But once a FULL review has
    itself approved this exact head, re-checking that bare SHA match here
    (rather than skipping the #4002 check outright, which the out-of-delta
    gate's own ``check_already_approved=False`` would otherwise do
    unconditionally) is what stops a later, independent dispatch call from
    re-reviewing a leg a full review has already cleared.

    Deliberately does NOT delegate to :func:`scan_approved_reviews` (unlike
    :func:`head_already_approved`) — that scan returns on the FIRST
    matching approval it finds walking the chain, which in the exact
    scenario this function exists for is the SCOPED approval (it is always
    recorded before the full one this function is looking for), not the
    full one. This walks the same chain (:func:`_chain_work_ids`) but
    checks every review in it rather than stopping at the first hit, so a
    later full approval is never hidden behind an earlier scoped one.

    Same fail-closed-on-unknown-head and same-exact-SHA-only semantics as
    :func:`head_already_approved` — no patch-id/ancillary-diff carry
    forward, see its docstring for why that's correct for this narrow a
    question.
    """
    if not branch or not branch_head_sha:
        return False
    probe = _ApprovalProbe(
        assignment_id=assignment_id,
        branch=branch,
        branch_head_sha=branch_head_sha,
    )
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    branch_work_ids = _chain_work_ids(probe, pool)
    if not branch_work_ids:
        return False
    return any(
        getattr(a, "type", None) == "review"
        and getattr(a, "review_of_assignment_id", None) in branch_work_ids
        and getattr(a, "review_verdict", None) == "approve"
        and not getattr(a, "review_scoped", False)
        and getattr(a, "review_head_sha", None) == branch_head_sha
        for a in pool
    )


def find_scoped_review_candidate(
    entry: "QueuedMerge",
    board,
    gh_ops: "GhOps | None" = None,
    *,
    ancillary_files: list[str] | None = None,
    ancillary_gh_ops: "GhOps | None" = None,
    config=None,
    verdicts: tuple[str, ...] = ("approve",),
) -> Assignment | None:
    """Return the previous review whose approval was voided ONLY by a
    content-changing rebase (#1476), or whose ``request-changes`` verdict
    was answered by a bounded fix round, or ``None``.

    *config*, when supplied, resolves *ancillary_files*/*ancillary_gh_ops*
    via :func:`_resolve_ancillary_config` (#3707) — see
    :func:`scan_approved_reviews` for why every "is this approved?" surface
    should prefer passing *config* over leaving a call site unexempted.

    Mirrors :func:`has_approved_review`'s SHA/patch-id staleness walk but
    returns the review :class:`~coord.models.Assignment` itself (not a
    bool) — a scoped re-review needs the prior review's ``review_head_sha``
    (the base to diff the resolution from) and ``briefing``/findings as
    established context, not just a yes/no.

    *verdicts* controls which prior verdicts are eligible candidates. The
    default, ``("approve",)``, only matches an actual approval — callers
    that merely *reaffirm* an existing verdict (rather than scoping a fresh
    re-review around the delta) must stay on this default, since a
    ``request-changes`` row reaffirmed as covering the current SHA would
    report the branch unblocked while the merge gate (which still requires
    ``review_verdict == "approve"``) keeps refusing it. Callers that
    dispatch a brand-new scoped re-review — where a ``request-changes``
    verdict legitimately means "here's a fix round to scope the diff
    around" rather than "this is still approved" — opt in explicitly with
    ``verdicts=("approve", "request-changes")``; it's
    :func:`only_bounded_fix_since_review` (checked by every such caller)
    that then gates whether the delta since that ``request-changes``
    verdict is actually just the bounded fix round it asked for, as opposed
    to unrelated new work.

    Returns ``None`` — meaning "not this path, fall back to a full review"
    — when:

    - No approved or request-changes review exists for *entry*'s work chain
      at all.
    - The branch's current SHA isn't known (can't confirm anything changed),
      or the current patch-id isn't known and can't be computed (#1506: when
      *gh_ops* is supplied, a null ``branch_patch_id`` is backfilled on
      demand via :func:`_backfill_branch_patch_id` instead of failing
      immediately).
    - The most-recently-matched approved review's SHA still matches the
      current one (nothing changed — not stale at all).
    - Its patch-id still matches the current one (content-identical
      rebase — :func:`has_approved_review` already carries this forward,
      there is no delta to scope a review around).
    - The delta since that review is confined to *ancillary_files* (#3707)
      — :func:`has_approved_review` already carries THAT forward too, via
      the same :func:`_review_delta_is_ancillary_only` check, so there is
      nothing left to scope a review around either.
    - The delta since that review changed only the diff's context lines,
      not the reviewed hunks' own content (#3749: a rebase, a zero-conflict
      base-merge) — :func:`has_approved_review` already carries THAT
      forward too, via the same :func:`_review_delta_is_context_only`
      check, so there is nothing left to scope a review around either.
    - Either patch-id is missing (fail closed, same posture as
      ``has_approved_review``: an unconfirmable diff gets a full review,
      never a guessed-at scoped one) — unless the ancillary-only check
      above already proved there's no real delta to review.
    """
    ancillary_files, ancillary_gh_ops = _resolve_ancillary_config(
        entry, gh_ops, config, ancillary_files, ancillary_gh_ops
    )
    # #3749: see the identical cache in `scan_approved_reviews` — shared
    # across every ancillary-only/context-only compare this walk makes.
    diff_cache: dict[tuple[str, str, str], str | None] = {}
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    branch_work_ids = _chain_work_ids(entry, pool)
    if not branch_work_ids:
        return None

    current_sha = getattr(entry, "branch_head_sha", None)
    current_patch_id = getattr(entry, "branch_patch_id", None)
    if current_patch_id is None:
        current_patch_id = _backfill_branch_patch_id(entry, gh_ops)
    if current_sha is None or current_patch_id is None:
        return None

    # Walk most-recently-dispatched first so a branch that's been through
    # more than one review-then-rebase cycle picks its latest approval as
    # the diff base, not an older one — a stale pick still produces a safe
    # (over-inclusive, never under-inclusive) delta, but a needlessly large
    # one. ``pool`` is otherwise unordered (completed + active concatenated).
    ordered = sorted(pool, key=lambda a: getattr(a, "dispatched_at", None) or 0, reverse=True)

    for a in ordered:
        if getattr(a, "type", None) != "review":
            continue
        if getattr(a, "review_of_assignment_id", None) not in branch_work_ids:
            continue
        if getattr(a, "review_verdict", None) not in verdicts:
            continue
        review_sha = getattr(a, "review_head_sha", None)
        if review_sha is None or review_sha == current_sha:
            continue  # not stale, or SHA tracking unavailable — not this path
        review_patch_id = getattr(a, "review_patch_id", None)
        if review_patch_id is not None and review_patch_id == current_patch_id:
            continue  # content-identical — has_approved_review already covers it
        if _review_delta_is_ancillary_only(
            ancillary_gh_ops,
            getattr(entry, "repo_github", None),
            ancillary_files,
            getattr(entry, "target_branch", None),
            review_sha,
            current_sha,
            diff_cache,
        ):
            continue  # #3707: ancillary-only delta — has_approved_review already covers it
        if _review_delta_is_context_only(
            ancillary_gh_ops,
            getattr(entry, "repo_github", None),
            getattr(entry, "target_branch", None),
            review_sha,
            current_sha,
            diff_cache,
        ):
            continue  # #3749: context-only delta — has_approved_review already covers it
        if review_patch_id is None:
            continue  # fail closed — cannot confirm scope, full review
        return a  # approval voided ONLY by a content-changing rebase
    return None


def intervening_work_since_review(
    entry: "QueuedMerge", board, review: Assignment
) -> list[Assignment]:
    """Return the :data:`~coord.models.WORK_LIKE_TYPES` assignments in
    *entry*'s branch chain that were **dispatched after** *review* was — i.e.
    genuine new commits (a bounce/fix round, a fresh work dispatch), not a
    mechanical rebase.

    Extracted from :func:`only_conflict_fix_since_review` so callers that need
    to distinguish its two distinct "False" reasons can do so: a non-empty
    list means "another commit landed after the approval" (never reaffirmable
    without a re-review), whereas an empty list plus a ``False`` from
    ``only_conflict_fix_since_review`` merely means "no coord-tracked
    conflict-fix explains the delta" (e.g. the operator rebased by hand) —
    unattributable, but not evidence of new logic. ``#1488``'s
    ``coord review-reaffirm`` hard-refuses the former and warns loudly on the
    latter; the automated dispatcher (``#1476``) declines both.

    Dispatch order, not completion order, is compared — see
    :func:`only_conflict_fix_since_review` for why.
    """
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    branch_work_ids = _chain_work_ids(entry, pool)
    review_dispatched_at = getattr(review, "dispatched_at", None)
    if review_dispatched_at is None:
        return []

    out: list[Assignment] = []
    for a in pool:
        if getattr(a, "type", None) not in WORK_LIKE_TYPES:
            continue
        if getattr(a, "assignment_id", None) not in branch_work_ids:
            continue
        a_dispatched_at = getattr(a, "dispatched_at", None)
        if a_dispatched_at is not None and a_dispatched_at > review_dispatched_at:
            out.append(a)
    return out


def only_conflict_fix_since_review(entry: "QueuedMerge", board, review: Assignment) -> bool:
    """True when the sole thing that changed *entry*'s branch since *review*
    approved it was one or more successful conflict-fix rebases (#1476's
    scoping guardrail) — i.e. a scoped review is safe to dispatch.

    False (⇒ the caller must fall back to a full review) when:

    - No successful (``status="done"``) conflict-fix for this merge entry is
      found at all — there is nothing to attribute the content change to,
      and guessing would be unsound.
    - Any other :data:`~coord.models.WORK_LIKE_TYPES` assignment in the
      branch's work chain (a fix/bounce round, a fresh work dispatch — i.e.
      a genuine new commit, not a rebase) was dispatched after *review* ran.

    Dispatch order, not completion order, is what's compared against
    *review*'s own dispatch time — a fix round that was *in flight* when the
    review was dispatched (and so is exactly what the review covered) must
    not itself disqualify the scoped path; only a fix/work round that
    started **after** the approval counts as "another commit".
    """
    if intervening_work_since_review(entry, board, review):
        return False  # a new work/fix round happened — not conflict-fix-only

    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    review_dispatched_at = getattr(review, "dispatched_at", None)

    for a in pool:
        if getattr(a, "type", None) != "conflict-fix":
            continue
        if getattr(a, "review_of_assignment_id", None) != entry.assignment_id:
            continue
        if getattr(a, "status", None) != "done":
            continue
        a_dispatched_at = getattr(a, "dispatched_at", None)
        if (
            review_dispatched_at is not None
            and a_dispatched_at is not None
            and a_dispatched_at < review_dispatched_at
        ):
            continue  # a conflict-fix from BEFORE this review isn't relevant
        return True
    return False


def only_bounded_fix_since_review(entry: "QueuedMerge", board, review: Assignment) -> bool:
    """True when everything that changed *entry*'s branch since *review*
    approved it is accounted for by DONE, chain-linked BOUNDED legs (#3161):
    a conflict-fix rebase (#1476's original scope — see
    :func:`only_conflict_fix_since_review`, kept byte-for-byte for ``coord
    review-reaffirm``'s deliberately stricter human-attended gate, which is
    NOT widened by this function), a CI-triggered fix
    (:mod:`coord.ci_fix`), or an ordinary review-bounce fix round
    (:func:`coord.auto_loop._dispatch_fix`) — the two leg shapes #3161
    measured as actually dominating re-review volume, alongside the
    conflict-fix rebase #1476 already covered.

    This is the trigger :func:`coord.review.dispatch_scoped_reviews_for_queue`
    uses — and, via the same eligibility chain, what
    :func:`coord.review.maybe_scoped_review_for_completed_fix` relies on too
    (the entry point a just-finished ci-fix/fix-round leg hits directly, and
    the one this whole #3161 widening was actually motivated by).
    :func:`only_conflict_fix_since_review` remains untouched and is still
    what ``coord review-reaffirm`` pairs with
    :func:`intervening_work_since_review` for its own, separately-reasoned,
    no-override guardrail.

    False (⇒ caller falls back to a full review) when:

    - No coord-tracked leg explains the delta at all — nothing dispatched
      after *review* on either the conflict-fix or
      :data:`~coord.models.WORK_LIKE_TYPES` side. Unattributable, never
      guessed at (same fail-closed posture as
      :func:`only_conflict_fix_since_review`).
    - Any :data:`~coord.models.WORK_LIKE_TYPES` assignment dispatched after
      *review* in the chain (per :func:`intervening_work_since_review`) is
      NOT a completed (``status="done"``) fix/bounce leg — i.e. it hasn't
      finished yet (still running, or failed), its ``type`` isn't one
      :data:`coord.auto_loop.FIX_DISPATCH_TYPES` can emit, or it carries no
      ``review_of_assignment_id`` linking it back into this chain. Any one
      of those shapes means either the outcome is unknown or the delta is
      genuinely new logic *review* never saw — exactly what this guardrail
      must not wave through.

    A conflict-fix and one or more bounded fix legs may both be present —
    this is a superset of :func:`only_conflict_fix_since_review`, not a
    replacement path alongside it.
    """
    from coord.auto_loop import FIX_DISPATCH_TYPES  # noqa: PLC0415

    intervening = intervening_work_since_review(entry, board, review)
    found_any = False
    for a in intervening:
        found_any = True
        if getattr(a, "status", None) != "done":
            return False
        if getattr(a, "type", None) not in FIX_DISPATCH_TYPES:
            return False
        if getattr(a, "review_of_assignment_id", None) is None:
            return False

    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    review_dispatched_at = getattr(review, "dispatched_at", None)

    for a in pool:
        if getattr(a, "type", None) != "conflict-fix":
            continue
        if getattr(a, "review_of_assignment_id", None) != entry.assignment_id:
            continue
        if getattr(a, "status", None) != "done":
            continue
        a_dispatched_at = getattr(a, "dispatched_at", None)
        if (
            review_dispatched_at is not None
            and a_dispatched_at is not None
            and a_dispatched_at < review_dispatched_at
        ):
            continue  # a conflict-fix from BEFORE this review isn't relevant
        found_any = True

    return found_any


# ── Smoke gate (#465) ──────────────────────────────────────────────────────

def requires_smoke(entry: "QueuedMerge", config) -> bool:
    """True when *entry* must have an interactive smoke verdict before merging.

    Honours the *effective* gate list — ``entry``'s own ``required_gates``
    when set, falling back to ``config.pipeline.default_gates`` otherwise
    (#1213; see :func:`requires_review` for the duck-typing/fallback
    contract shared by both gates).  When ``"test"`` is in the resolved
    gate list the user must record ``coord test --passed`` (or ``--skip``)
    before ``coord merge`` proceeds.  ``"test"`` absent → gate disabled.
    """
    pipeline = getattr(config, "pipeline", None)
    if pipeline is None:
        return False
    return _gate_in_effective_gates("test", entry, config)


# ── UAT gate (#2687) ─────────────────────────────────────────────────────────
#
# A human-attended gate for customer-facing repos: the operator must click
# through the PR's deployed preview and record a verdict before merge — the
# thing that would have caught natal-chart#42 (a shipped visual defect no
# automated gate could see). Two-part opt-in, deliberately AND-ed together
# rather than either one alone being sufficient:
#
#   1. "uat" appears in the entry's effective gate list (required_gates, or
#      config.pipeline.default_gates) — the fleet-wide half, same mechanism
#      requires_review/requires_smoke use.
#   2. The entry's OWN repo has Repo.uat_preview OR Repo.uat_live_preview
#      configured — the per-repo half (#2948: either one alone is a full
#      opt-in; a repo needs neither to leave the gate off). This is what
#      keeps "ship the mechanism with the default off everywhere" true even
#      if an operator adds "uat" to default_gates (fleet-wide) without
#      meaning to turn it on for every repo: a repo with neither set never
#      blocks, no matter what default_gates says.
#
# Unlike requires_review/requires_smoke, there is no SHA/patch-id staleness
# tracking here (see evaluate_uat_verdict's docstring) — a UAT verdict is a
# human's judgment on a rendered preview, not a re-runnable measurement.

def _uat_repo_for(entry, config):
    """Best-effort ``config.repo(entry.repo_name)`` lookup for the UAT gate.

    Mirrors the existing ``try/except`` duck-typing convention this module
    already uses for the identical lookup in ``_staging_smoke_entry`` — a
    *config* that is a real ``coord.config.Config`` (every production
    caller) always has ``.repo()``, but a minimal test double or a future
    duck-typed stand-in might not, and an unknown/malformed repo name is
    "can't confirm this repo opted in", not a crash.
    """
    if config is None:
        return None
    try:
        return config.repo(getattr(entry, "repo_name", None))
    except Exception:  # noqa: BLE001 — unknown repo: no live lookup possible
        return None


def _uat_applicability(entry: "QueuedMerge", config) -> tuple[bool, str | None]:
    """``(applies, reason_if_not)`` — the single source both :func:`requires_uat`
    and :func:`uat_inapplicable_reason` (#3273, S-5 of #3261) read, so a
    caller asking "does UAT gate this entry" and one asking "why not" can
    never disagree about which condition actually decided it (#2096: one
    question, one answer). *reason* is only meaningful when *applies* is
    ``False`` — always ``None`` on the ``True`` branch.

    See the module comment above this function for the two-part opt-in.
    Duck-typed on ``entry.repo_name``/``entry.required_gates``, matching
    :func:`requires_review`/:func:`requires_smoke`.

    #2948: the per-repo half is now ``uat_preview`` (the override template)
    OR ``uat_live_preview`` (opt-in to the live GitHub-Deployment lookup) —
    either one alone is a full opt-in; a repo needs neither to leave the gate
    off, matching the pre-#2948 behaviour of an unset ``uat_preview``.

    #3198: an entry whose issue is listed in the repo's
    ``uat_checks.exempt`` is never gated at all — not "runs a declared check
    and auto-passes", genuinely not required, mirroring
    ``tests/acceptance/ms-NN/manifest.yml``'s ``exempt:`` list for a slice
    with no user-visible surface. Checked before the opt-in test above so an
    exempt issue is exempt regardless of which of ``uat_preview``/
    ``uat_live_preview`` the repo has configured.
    """
    pipeline = getattr(config, "pipeline", None)
    if pipeline is None or config is None:
        return False, "no pipeline configuration available"
    if not _gate_in_effective_gates("uat", entry, config):
        return False, '"uat" is not in this entry\'s effective gate list (required_gates / pipeline.default_gates)'
    repo = _uat_repo_for(entry, config)
    if repo is None:
        return False, f"repo {getattr(entry, 'repo_name', None)!r} not found in configuration"
    uat_checks_cfg = getattr(repo, "uat_checks", None)
    issue_number = getattr(entry, "issue_number", None)
    if uat_checks_cfg is not None and uat_checks_cfg.is_exempt(issue_number):
        return False, f"issue #{issue_number} is exempt via this repo's uat_checks.exempt"
    if not (bool(repo.uat_preview) or bool(getattr(repo, "uat_live_preview", False))):
        return False, "repo has neither uat_preview nor uat_live_preview configured"
    return True, None


def requires_uat(entry: "QueuedMerge", config) -> bool:
    """True when *entry* must have a recorded UAT verdict before merging.

    Delegates entirely to :func:`_uat_applicability` — see that function's
    docstring for the full two-part opt-in this decides.
    """
    return _uat_applicability(entry, config)[0]


def uat_inapplicable_reason(entry: "QueuedMerge", config) -> str | None:
    """Human-readable reason UAT does *not* gate *entry*, or ``None`` when it
    does (i.e. :func:`requires_uat` would return ``True``).

    #3273 (S-5 of #3261): the ``coord gates`` render path used to omit the
    UAT gate entirely rather than say why it isn't running — this is what
    lets it render "uat : not required — <reason>" instead of silently
    dropping the gate, mirroring how ``milestone_gate.plan_sequence`` gives
    every remaining gate an explicit reason rather than skipping the ones
    that won't fire. Shares :func:`_uat_applicability` with
    :func:`requires_uat` so the two can never drift apart on WHY.
    """
    return _uat_applicability(entry, config)[1]


def _uat_branch_work(entry: "QueuedMerge", board) -> list:
    """Work-like assignments in *entry*'s branch chain, most-recently-
    dispatched first — the population :func:`evaluate_uat_verdict` reads
    ``uat_state``/``uat_reason`` from. Mirrors the board walk
    :func:`evaluate_smoke_verdict` opens with."""
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    branch_work_ids = _chain_work_ids(entry, pool)
    branch_work = [
        a for a in pool
        if getattr(a, "assignment_id", None) in branch_work_ids
        and getattr(a, "type", None) in WORK_LIKE_TYPES
    ]
    branch_work.sort(key=lambda a: getattr(a, "dispatched_at", None) or 0, reverse=True)
    return branch_work


@dataclass(frozen=True)
class UatPreviewResolution:
    """Outcome of :func:`_resolve_uat_preview_url` (#3216).

    A bare ``str | None`` can't tell a caller WHY resolution failed — which
    is exactly how #3216 happened: ``evaluate_uat_verdict`` told the operator
    "no matching GitHub Deployment found for this branch" for a *gh_ops*
    stand-in (:class:`coord.gate_snapshot.GateSnapshot`, pre-fix) that was
    never even asked, because the ``AttributeError`` from a missing
    ``get_pr_deployment_url`` was swallowed by the same bare
    ``except Exception`` that legitimately catches a live lookup failure.
    ``reason`` is populated only when ``url`` is ``None`` and names which
    case applied, so a stand-in that cannot answer reads as "not asked",
    never as "asked and there was nothing".
    """

    url: str | None
    reason: str | None = None


def _resolve_uat_preview_url(
    entry: "QueuedMerge", config, gh_ops: "GhOps | None"
) -> UatPreviewResolution:
    """Resolve the preview URL to surface for *entry* (#2948).

    Resolution order:

    1. ``Repo.uat_preview`` (:meth:`coord.models.Repo.resolve_uat_preview_url`)
       — an explicit operator override, for a repo whose preview host has a
       genuinely templatable URL. Wins when set AND every placeholder it
       references has a value for this entry (#3350: `Repo.
       unresolved_uat_preview_placeholder` is the one place that decides
       this — see #2096). Otherwise falls through to step 2, same as if
       ``uat_preview`` were unset.
    2. ``Repo.uat_live_preview`` — the live GitHub-Deployment lookup
       (:func:`coord.github_ops.get_pr_deployment_url`, via *gh_ops*),
       matched on environment name rather than recency. Requires both a
       *gh_ops* that actually offers the method and a known branch; returns
       an unresolved result on any read failure rather than raising.

    Returns a :class:`UatPreviewResolution` with ``url=None`` when neither
    resolves — never a guessed/constructed URL (the #2948 bug: a template
    placeholder that renders a plausible but dead link — and #3350, the
    same bug reached through the override template rendering successfully
    on an EMPTY substitution rather than failing to render at all).

    #3216: *gh_ops* is probed via ``getattr(gh_ops, "get_pr_deployment_url",
    None)`` — the same optional-method convention
    :meth:`GhOps.branch_has_merge_commit`'s docstring already prescribes —
    rather than called unconditionally. A *gh_ops* stand-in missing the
    method (``None``, or a duck-typed object that predates #2948) is
    reported as "no live lookup available", distinct from a lookup that ran
    and genuinely found nothing.
    """
    repo = _uat_repo_for(entry, config)
    if repo is None:
        return UatPreviewResolution(None, "repo not found in configuration")
    override_branch = getattr(entry, "branch", None)
    override_issue = getattr(entry, "issue_number", None)
    override_pr = getattr(entry, "pr_number", None)
    override_unresolved: str | None = None
    if repo.uat_preview:
        url = repo.resolve_uat_preview_url(
            branch=override_branch,
            issue_number=override_issue,
            pr_number=override_pr,
        )
        if url:
            return UatPreviewResolution(url)
        # #3350: `resolve_uat_preview_url` returns `None` both when
        # `uat_preview` is unset (not this branch — we already checked) and
        # when a placeholder it references has no value for this entry.
        # Name the gap so a caller that has nowhere else to fall through
        # (no uat_live_preview) reports "unresolved: missing X", never the
        # #2948-class dead link this whole function exists to prevent.
        override_unresolved = (
            repo.unresolved_uat_preview_placeholder(
                branch=override_branch,
                issue_number=override_issue,
                pr_number=override_pr,
            )
            or "a template placeholder"
        )
    if not getattr(repo, "uat_live_preview", False):
        if override_unresolved:
            return UatPreviewResolution(
                None,
                f"uat_preview template could not resolve ({override_unresolved} "
                "unavailable for this entry) and uat_live_preview is not enabled",
            )
        return UatPreviewResolution(
            None, "no uat_preview override configured and uat_live_preview is not enabled"
        )
    branch = override_branch
    if not branch:
        if override_unresolved:
            return UatPreviewResolution(
                None,
                f"uat_preview template could not resolve ({override_unresolved} "
                "unavailable for this entry) and the branch is unknown",
            )
        return UatPreviewResolution(
            None, "no uat_preview override configured and the branch is unknown"
        )
    lookup = getattr(gh_ops, "get_pr_deployment_url", None)
    if lookup is None:
        if override_unresolved:
            return UatPreviewResolution(
                None,
                f"uat_preview template could not resolve ({override_unresolved} "
                "unavailable for this entry) and no live GitHub-Deployment lookup "
                "is available from this read path",
            )
        return UatPreviewResolution(
            None,
            "no uat_preview override configured and no live GitHub-Deployment "
            "lookup is available from this read path",
        )
    try:
        url = lookup(entry.repo_github, branch)
    except Exception:  # noqa: BLE001 — no URL to report, not a crash
        url = None
    if url:
        return UatPreviewResolution(url)
    if override_unresolved:
        return UatPreviewResolution(
            None,
            f"uat_preview template could not resolve ({override_unresolved} "
            "unavailable for this entry) and no matching GitHub Deployment "
            "found for this branch",
        )
    return UatPreviewResolution(
        None,
        "no uat_preview override configured and no matching GitHub Deployment "
        "found for this branch",
    )


def evaluate_uat_verdict(
    entry: "QueuedMerge", board, config, gh_ops: "GhOps | None" = None
) -> tuple[bool, str]:
    """Return ``(ok, message)`` for *entry*'s UAT-gate state.

    ``ok`` is True only when the most recent verdict on the branch's work
    chain is ``"passed"``. ``message`` (populated only when not ``ok``) is
    the whole point of #2687's "surface the URL where the operator already
    looks": it names the missing/failed verdict, the repo's real preview URL
    (see :func:`_resolve_uat_preview_url` for the #2948 resolution order),
    and the exact ``coord uat`` command to clear it — so a caller can print
    it verbatim instead of sending the operator hunting for the link.

    #2948: when *neither* resolution path produces a URL, the message says
    so explicitly rather than silently omitting the "— preview:" clause (the
    pre-#2948 behaviour when a template placeholder rendered but pointed
    nowhere real) — the whole point being that an unresolvable preview must
    read as unresolved, never as a plausible dead link. *gh_ops* is optional
    (``None`` by default) so callers that are deliberately I/O-free (e.g.
    :func:`display_error`'s read-only recompute) can still call this and get
    the override-template path, just not the live lookup.

    Fails CLOSED when no work assignment can be identified for the branch
    (unlike :func:`evaluate_smoke_verdict`, which fails open there) — same
    posture as the review gate's :func:`has_approved_review`: a verdict
    this gate exists specifically to force a human to record is never
    assumed to exist merely because the board can't prove otherwise.

    #3210: only the SINGLE most-recently-dispatched work row's own verdict
    is ever consulted — never an older sibling's, even when the newest row
    carries no verdict at all. A bounce/fix round rewrites the code, so its
    own ``uat_state`` (typically ``None`` until someone looks again) is the
    only thing that can answer "what does UAT say about the branch as it
    exists RIGHT NOW" — mirrors the same ``branch_work[0]`` read
    :func:`_run_declared_uat_checks` already relies on (#2096: one question,
    one answer). The previous implementation searched BACKWARD past a
    verdict-less newest row for the first older sibling that had one, which
    silently resurrected a stale verdict — a stale FAILED wrongly blocked
    already-fixed code (format-converter#6), and the dangerous mirror image
    is a stale PASSED clearing the gate for a rewrite nobody has reviewed.
    """
    branch_work = _uat_branch_work(entry, board)
    aid = getattr(entry, "assignment_id", None)
    uat_state: str | None = None
    uat_reason: str | None = None
    if branch_work:
        newest = branch_work[0]
        uat_state = getattr(newest, "uat_state", None)
        uat_reason = getattr(newest, "uat_reason", None)
        aid = getattr(newest, "assignment_id", None) or aid
    if uat_state == "passed":
        return True, ""

    resolution = _resolve_uat_preview_url(entry, config, gh_ops)
    if uat_state == "failed":
        reason_part = f": {uat_reason}" if (uat_reason or "").strip() else ""
        message = f"{UAT_GATE_REASON_PREFIX} FAILED{reason_part}"
    else:
        message = f"{UAT_GATE_REASON_PREFIX} missing"
    if resolution.url:
        message += f" — preview: {resolution.url}"
    else:
        message += f" — preview URL could not be resolved ({resolution.reason})"
    message += f" — run: coord uat {aid or '<assignment-id>'} --passed|--failed"
    return False, message


def _run_declared_uat_checks(
    entry: "QueuedMerge", board, config, gh_ops: "GhOps | None"
) -> "UatCheckResult | None":
    """Attempt *entry*'s repo's declared UAT checks (#3198) and, on an
    all-pass verdict, record it exactly as ``coord uat --passed`` would —
    attributed to ``actor="checker"`` rather than a person — so the very
    next :func:`evaluate_uat_verdict` call reads the SAME ``uat_state``/
    ``uat_reason`` fields it always has, no changes needed there.

    Returns ``None`` when there is nothing to attempt — no repo, no
    declared checks (or this issue is exempt, or its resolved assertion set
    is empty), no work assignment to attribute a verdict to, an assignment
    that ALREADY carries a verdict (human or a prior checker pass — this
    never overrides one, matching :func:`evaluate_uat_verdict`'s own
    fail-closed posture), or no preview URL resolves. Returns the
    :class:`~coord.uat_checks.UatCheckResult` otherwise, whether it passed
    or failed, so a caller can name the failing assertion in its own block
    message without :func:`evaluate_uat_verdict` needing to know this third
    path exists.

    Only ever called from the LIVE (non-dry-run) merge path — a
    fetch-and-possibly-write side effect has no business running on a
    read-only plan/status recompute (see :func:`display_error`'s and
    :func:`_entry_gate_status`'s own docstrings on why those stay I/O-light).
    """
    repo = _uat_repo_for(entry, config)
    if repo is None:
        return None
    uat_checks_cfg = getattr(repo, "uat_checks", None)
    if uat_checks_cfg is None:
        return None
    checks = uat_checks_cfg.resolve_for_issue(getattr(entry, "issue_number", None))
    if checks is None:
        return None

    branch_work = _uat_branch_work(entry, board)
    if not branch_work:
        # Same fail-closed posture as evaluate_uat_verdict: no identifiable
        # work assignment means no row to attribute a checker verdict to.
        return None
    target = branch_work[0]
    if getattr(target, "uat_state", None):
        # A verdict already exists — human or an earlier checker pass.
        # Never silently overwrite it with a fresh auto-check.
        return None

    preview_url = _resolve_uat_preview_url(entry, config, gh_ops).url
    if not preview_url:
        return None

    result = evaluate_uat_checks(preview_url, checks)
    if result.ok:
        target.uat_state = "passed"
        target.uat_reason = result.summary
        target.uat_actor = "checker"
        try:
            record_uat_verdict(
                assignment_id=getattr(target, "assignment_id", None),
                uat_state="passed",
                uat_reason=result.summary,
                actor="checker",
            )
        except Exception:  # noqa: BLE001 — the in-memory pass above already
            # lets THIS merge attempt proceed; the DB write is durability
            # for future reads, not the source of truth for this attempt.
            logging.getLogger(__name__).warning(
                "uat_checks: passed but failed to persist verdict for %s",
                getattr(target, "assignment_id", None),
                exc_info=True,
            )
    return result


# ── Gate-bypass auditing (#1213) ────────────────────────────────────────────
#
# #3261 S-3 scope note: this function's literal ``"review"``/``"test"``/
# ``"uat"`` checks are deliberately NOT routed through
# ``_gate_in_effective_gates``/``GATE_REGISTRY``. It asks a different
# question than ``requires_review``/``requires_smoke``/``requires_uat`` —
# "which named gates does the DEFAULT list carry that entry's own resolved
# list dropped" (comparing two lists against each other), not "does entry
# require gate X" (one list against a name) — so it isn't one of the three
# membership tests S-3 targets, and folding it into the shared helper would
# just be a name coincidence, not the same question in #2096's sense.

def _bypassed_gates(entry: "QueuedMerge", config) -> list[str]:
    """Which of the default pipeline's gates *entry*'s resolved gate list
    drops.

    Returns ``[]`` when ``entry`` carries no override (``required_gates``
    empty/absent — falls back to ``config.pipeline.default_gates``, nothing
    to bypass) or when its resolved gates already match the default list.
    Only ``"review"``, ``"test"``, and ``"uat"`` are reported — ``"merge"``
    is the terminal action being gated, not a checkpoint that can be
    "bypassed".

    ``"review"`` is reported only when ``config.reviews.enabled`` is truthy
    — mirroring the guard :func:`requires_review` applies first. When review
    is globally disabled, dropping ``"review"`` from a label's resolved gate
    list changes nothing (the gate was already off), so it isn't a real
    bypass and reporting it would produce a misleading audit row / CLI note
    (#1213 review finding 1). ``"uat"`` (#2687) gets the same treatment,
    mirroring :func:`requires_uat`'s guard instead: reported only when the
    entry's own repo has ``uat_preview`` or ``uat_live_preview`` configured
    (#2948: either is a full per-repo opt-in).
    """
    gates = getattr(entry, "required_gates", None)
    if not gates:
        return []
    pipeline = getattr(config, "pipeline", None) if config is not None else None
    default_gates = list(getattr(pipeline, "default_gates", None) or []) if pipeline else []
    reviews_enabled = bool(getattr(config, "reviews", None)) and bool(
        getattr(config.reviews, "enabled", True)
    )
    # #2687: only look up the repo when "uat" is actually a candidate — same
    # short-circuit requires_uat applies, and it means a config stand-in
    # with no `.repo()` (an older test double, a future duck-typed caller)
    # never has to grow one just because this function now knows about a
    # gate it will filter out on the very next line anyway.
    uat_configured = "uat" in default_gates and "uat" not in gates and bool(
        (repo := _uat_repo_for(entry, config)) is not None
        and (repo.uat_preview or getattr(repo, "uat_live_preview", False))
    )
    candidates = [
        g for g in ("review", "test", "uat") if g in default_gates and g not in gates
    ]
    if not reviews_enabled:
        candidates = [g for g in candidates if g != "review"]
    if not uat_configured:
        candidates = [g for g in candidates if g != "uat"]
    return candidates


def _bypass_label(entry: "QueuedMerge", config) -> str | None:
    """Best-effort reverse lookup of the ``pipeline.labels`` key that
    produced *entry*'s resolved ``required_gates``, for a readable audit
    row / CLI message.

    Returns ``None`` when no exact match is found (the label was renamed or
    removed from config after enqueue time, or ``pipeline.labels`` is
    empty) — the audit event and CLI note still fire without a name in that
    case, since the gate list itself is the durable evidence.  Ambiguous
    when two labels resolve to the same gate list — the first match (dict
    iteration order) wins; this is display-only and never affects gate
    enforcement.
    """
    pipeline = getattr(config, "pipeline", None) if config is not None else None
    labels = getattr(pipeline, "labels", None) if pipeline else None
    gates = getattr(entry, "required_gates", None)
    if not labels or not gates:
        return None
    for label, label_gates in labels.items():
        if list(label_gates) == list(gates):
            return label
    return None


def _bypass_note(entry: "QueuedMerge", config) -> str:
    """Human-readable suffix naming any bypassed gate, or ``""`` when none.

    Appended to the ``coord merge`` "merged" event message (real and
    dry-run) so a bypass is never silent (#1213).  Side-effect free — the
    audit row itself is written separately, only on a real (non-dry-run)
    merge, by the caller in :func:`process`.
    """
    bypassed = _bypassed_gates(entry, config)
    if not bypassed:
        return ""
    label = _bypass_label(entry, config)
    label_desc = f"label {label!r}" if label else "an issue-label override"
    return f" [gate bypass via {label_desc}: {', '.join(bypassed)} skipped]"


def _record_gate_bypass_audit(entry: "QueuedMerge", config) -> list[str]:
    """Emit one ``gate_bypassed`` business-tier audit row per bypassed gate
    set, and return the bypassed gate names (``[]`` if none).

    Called once per real merge success in :func:`process` — never in
    dry-run, so previews never write phantom audit rows.  ``record_audit``
    is itself best-effort (never raises), matching every other write
    choke point in :mod:`coord.state`.
    """
    bypassed = _bypassed_gates(entry, config)
    if not bypassed:
        return []
    label = _bypass_label(entry, config)
    label_desc = f"label {label!r}" if label else "an issue-label override"
    record_audit(
        tier="business",
        category="gate",
        event_type="gate_bypassed",
        actor="user",
        summary=(
            f"Gate bypass via {label_desc}: {', '.join(bypassed)} skipped "
            f"for {entry.repo_name}#{entry.issue_number}"
        ),
        repo=entry.repo_name,
        issue=entry.issue_number,
        assignment_id=entry.assignment_id,
        details={
            "label": label,
            "resolved_gates": list(getattr(entry, "required_gates", None) or []),
            "bypassed_gates": bypassed,
        },
    )
    return bypassed


def _record_ci_flake_audit(entry: "QueuedMerge", pending_json: str) -> None:
    """Emit one ``ci_flake_detected`` operational audit row (#2252): a check
    that failed once, was re-run exactly once, and came back clean.

    *pending_json* is the JSON blob :func:`process` stashed on
    ``entry.ci_flaky_pending`` at the moment it triggered the re-run — the
    failing check names/conclusions and the branch SHA they failed against,
    captured then because ``branch_head_sha`` is transient (recomputed every
    tick, never persisted) and the checks themselves may already read
    differently on ``gh`` by the time the re-run resolves.

    This audit row is the thing #2252 asks for explicitly: without a durable
    record, a check that is flaky 30% of the time gets silently waved
    through every time instead of surfacing as a repeat offender someone
    should fix — ``record_audit`` (queryable via ``coord audit`` /
    ``query_audit_log``) is that durable record. Best-effort like every
    other audit call site in this module: ``record_audit`` never raises,
    and a malformed/missing blob (should not happen — this module is the
    only writer of ``ci_flaky_pending``) degrades to an empty ``checks``
    list rather than raising into the merge loop.
    """
    try:
        payload = json.loads(pending_json) if pending_json else {}
    except (TypeError, ValueError):
        payload = {}
    record_audit(
        tier="operational",
        category="ci",
        event_type="ci_flake_detected",
        actor="system",
        summary=(
            f"CI flake on {entry.repo_name}#{entry.issue_number} "
            f"(PR #{entry.pr_number}): failed once, passed on re-run — "
            "zero drive attempts spent (#2252)"
        ),
        repo=entry.repo_name,
        issue=entry.issue_number,
        assignment_id=entry.assignment_id,
        details={
            "pr_number": entry.pr_number,
            "sha": payload.get("sha"),
            "checks": payload.get("checks", []),
        },
    )


def _record_ci_flake_shift_audit(
    entry: "QueuedMerge",
    prev_names: frozenset[str],
    shifted: frozenset[str],
    shift_reruns: int,
) -> None:
    """Emit one ``ci_flake_shift_detected`` operational audit row (#3809):
    the failing check names differed between two reads of the same commit,
    so :func:`process` reran again instead of falling through to
    ``checks_failed`` — which would otherwise have sent #2510's ci-fix
    dispatch after a test that was never actually broken.

    Sibling to :func:`_record_ci_flake_audit`, same best-effort shape
    (``record_audit`` never raises). Records *prev_names*/*shifted* — the
    previously-failing set and the names that changed — as the cause, and
    *shift_reruns* (the count AFTER this rerun, bounded by
    ``MAX_CI_FLAKY_SHIFT_RERUNS``) as the provenance, so a repeat offender
    is queryable via ``coord audit`` the same way a plain #2252 flake is.
    """
    record_audit(
        tier="operational",
        category="ci",
        event_type="ci_flake_shift_detected",
        actor="system",
        summary=(
            f"Shifting-subset CI flake on {entry.repo_name}#"
            f"{entry.issue_number} (PR #{entry.pr_number}): failing checks "
            "differed across reads — rerun instead of dispatching a fix "
            f"leg ({shift_reruns}/{MAX_CI_FLAKY_SHIFT_RERUNS}, #3809)"
        ),
        repo=entry.repo_name,
        issue=entry.issue_number,
        assignment_id=entry.assignment_id,
        details={
            "pr_number": entry.pr_number,
            "sha": entry.branch_head_sha,
            "previously_failing": sorted(prev_names),
            "shifted_names": sorted(shifted),
            "shift_reruns": shift_reruns,
        },
    )


def _record_ci_stuck_rerun_audit(
    entry: "QueuedMerge", stuck_names: "frozenset[str]", triggered: bool,
) -> None:
    """Emit one ``ci_stuck_rerun`` operational audit row (#4071): the live
    merge path observed every non-green check on this entry as a
    checks/jobs desync (#4070, :data:`CI_STUCK_PREFIX`) and issued its one
    bounded auto-heal rerun via :meth:`coord.ci_store.CiStore.rerun_job`
    (#4069's single-job primitive).

    Durable record of the one automatic rerun :data:`MAX_CI_STUCK_RERUNS`
    allows per stuck streak — without it, a wedged GitHub checks surface
    recurring across many PRs would have no queryable trail (``coord
    audit`` / ``query_audit_log``) distinguishing "auto-healed itself" from
    a streak that went on to the escalation a human later saw. Best-effort
    like every other audit call site in this module — ``record_audit``
    never raises.
    """
    record_audit(
        tier="operational",
        category="ci",
        event_type="ci_stuck_rerun",
        actor="system",
        summary=(
            f"CI stuck on {entry.repo_name}#{entry.issue_number} "
            f"(PR #{entry.pr_number}): {', '.join(sorted(stuck_names))} — "
            f"auto-rerun {'triggered' if triggered else 'failed to trigger'} "
            f"({entry.ci_stuck_reruns}/{MAX_CI_STUCK_RERUNS}, #4071)"
        ),
        repo=entry.repo_name,
        issue=entry.issue_number,
        assignment_id=entry.assignment_id,
        details={
            "pr_number": entry.pr_number,
            "sha": entry.branch_head_sha,
            "stuck_names": sorted(stuck_names),
            "triggered": triggered,
            "ci_stuck_reruns": entry.ci_stuck_reruns,
        },
    )


@dataclass(frozen=True)
class MergeGateFailure:
    """One un-satisfied merge gate for a work row / queue entry (#1695).

    :func:`passes_merge_gates` collapses this to a bool, which is all the
    gate *decision* ever needed. What it never carried was *why* — so the
    ``coord merge`` auto-enqueue scan's ``if not passes_merge_gates(...):
    continue`` printed nothing at all, and an operator staring at a branch
    in ``--dry-run`` that ``--only`` could not address had no statement of
    the cause anywhere (#1695's 40-minute diagnosis).

    ``waiver_flag`` is the ``coord merge`` flag that waives this gate **at
    merge time** — the whole point of #1695 being that the gate and its
    override must live at the same stage. It is a display string; nothing
    here waives anything.

    #2687: ``"uat"`` has no waiver flag at all — recording an actual verdict
    (``coord uat <id> --passed``) is the only way through, by design (an
    unattended bypass would defeat the entire point of the gate). Its
    ``waiver_flag`` carries that command instead of a ``coord merge`` flag —
    the field is repurposed as "the thing that clears this", not narrowed to
    literally "a waiver", so :func:`describe_merge_gate_failures` still
    prints one actionable line per failure without a third field.

    #4489/#4498: ``"stacked_parent"`` has no waiver either, for the same
    reason ``"uat"`` doesn't — the row branched its Work leg off an
    in-flight pre-req instead of the repo's base branch (#4497), so merging
    it before that parent lands would ship the parent's own commits under
    THIS row's PR. Nothing should ever force that; it clears itself the
    moment the parent's own PR merges.
    """

    gate: str          # "review" | "smoke" | "uat" | "stacked_parent"
    reason: str        # short human-readable cause
    waiver_flag: str   # "--skip-review" | "--skip-smoke" | "coord uat <id> --passed"

    def __str__(self) -> str:
        # #4498 review: "stacked_parent" has no waiver at all (see the
        # class docstring) — wrapping its `waiver_flag` in "waive with"
        # reads as an instruction that doesn't exist. Every other gate's
        # `waiver_flag` IS something to act on, so only this one skips the
        # wrapper.
        if self.gate == "stacked_parent":
            return f"{self.gate} gate — {self.reason} ({self.waiver_flag})"
        return f"{self.gate} gate — {self.reason} (waive with {self.waiver_flag})"


def _parse_stacked_on(stacked_on: str) -> tuple[str, int] | None:
    """``(parent_repo, parent_issue)`` out of a ``stacked_on`` value, or
    ``None`` when it doesn't parse.

    ``stacked_on`` is always written in ``coord.branch_model.
    StackPrereqFacts.label``'s ``<repo>#<issue>@<sha>`` form (#4489/#4497).
    Every caller here only needs to know WHICH issue to wait on, never
    which head the row stacked from, so the ``@<sha>`` suffix is discarded.
    """
    repo_issue, sep, _sha = stacked_on.rpartition("@")
    if not sep:
        return None
    from coord.drive_queue import parse_key  # noqa: PLC0415 — avoid import cycle

    return parse_key(repo_issue)


def _stacked_parent_landed_live(
    parent_repo: str, parent_issue: int, board, gh_ops: "GhOps | None",
) -> bool:
    """Live fallback for :func:`stacked_parent_block_reason` when
    :func:`merged_issue_keys` carries no ``MERGED`` row for the parent
    (#4498 review).

    That row only exists when the parent merged THROUGH this queue. A
    parent merged outside it — a human merge on GitHub, or another
    driver — never creates one, and :func:`prune_stale_queue_entries`
    DELETES the stale non-``MERGED`` row once it notices (rather than
    marking it ``MERGED``), so without this fallback a stacked child's
    gate would never clear.

    Checks the board's own merge witness first — any
    :data:`~coord.models.WORK_LIKE_TYPES` assignment for the parent
    already flipped to ``status == "merged"`` by
    :func:`coord.reconcile.reconcile_board_merges`'s out-of-band sweep,
    the same positive read :func:`coord.branch_model._board_work_witness`
    gives dispatch — before paying for a live ``gh`` round trip. Falling
    back further, it resolves the parent's most recently dispatched
    branch off *board* and asks *gh_ops* directly: the issue closed (when
    :func:`trust_issue_closed_for` trusts that for the parent's own
    assignment type) OR that branch's current tip already merged — the
    same two facts :func:`coord.github_ops.work_is_terminal` combines
    everywhere else this module consults it.

    Fails **closed** (``False``) on anything it cannot positively
    confirm — a missing board, an unresolvable repo/branch, a missing or
    erroring *gh_ops* method — the opposite of this module's usual
    fail-open convention, because the cost of a false positive here is
    letting a stacked row merge ahead of a parent that never actually
    landed.
    """
    if board is None:
        return False
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    for cand in pool:
        if (
            getattr(cand, "repo_name", None) == parent_repo
            and getattr(cand, "type", None) in WORK_LIKE_TYPES
            and getattr(cand, "issue_number", None) == parent_issue
            and getattr(cand, "status", None) == "merged"
        ):
            return True

    repo_cfg = board.repo(parent_repo) if hasattr(board, "repo") else None
    repo_github = getattr(repo_cfg, "github", None)
    if not repo_github:
        return False

    candidates = [
        cand
        for cand in pool
        if getattr(cand, "repo_name", None) == parent_repo
        and getattr(cand, "type", None) in WORK_LIKE_TYPES
        and getattr(cand, "issue_number", None) == parent_issue
        and getattr(cand, "branch", None)
    ]
    if not candidates:
        return False
    candidates.sort(key=lambda cand: getattr(cand, "dispatched_at", None) or 0.0)
    latest = candidates[-1]

    if gh_ops is None:
        from coord import github_ops as gh_ops  # noqa: PLC0415

    issue_is_closed = getattr(gh_ops, "issue_is_closed", None)
    if issue_is_closed is not None and trust_issue_closed_for(getattr(latest, "type", None)):
        try:
            if issue_is_closed(repo_github, parent_issue):
                return True
        except Exception:  # noqa: BLE001 — fail closed, not open, for this gate
            pass

    pr_is_merged = getattr(gh_ops, "pr_is_merged", None)
    if pr_is_merged is None:
        return False
    try:
        return bool(pr_is_merged(repo_github, latest.branch))
    except Exception:  # noqa: BLE001 — fail closed, not open, for this gate
        return False


def stacked_parent_block_reason(a, board=None, gh_ops: "GhOps | None" = None) -> str | None:
    """``None`` unless *a* (a work ``Assignment`` or a ``QueuedMerge``
    entry) is stacked on a parent pre-req (#4489/#4497) that has not itself
    merged yet — in which case this names the parent, so *a* can never
    merge ahead of it.

    Merging a stacked row before its parent's own PR lands would ship the
    parent's commits (already part of *a*'s branch history) under *a*'s PR
    instead of the parent's — silently attributing the parent's work and
    skipping whatever gate sequencing the parent's own merge was waiting
    on. #4489's "one level only" stacking rule means a stacked row's own
    parent is never itself stacked, so this never needs more than one hop.

    ``stacked_on`` is read straight off *a* when present — true for a raw
    ``Assignment`` and for a :class:`QueuedMerge` built by
    :func:`live_gate_entry` (which copies it from the ``Assignment`` it was
    built from). A ``QueuedMerge`` loaded from the queue DB via
    :func:`load_queue` never carries it directly (no such column — see
    :class:`QueuedMerge`'s own ``stacked_on`` field comment), so this falls
    back to the live work ``Assignment`` on *board* with the same
    ``assignment_id`` (:func:`_work_assignment_for_entry`) — the same
    source :func:`process` re-derives every other transient per-tick anchor
    (``branch_head_sha``/``branch_patch_id``) from. ``board=None`` degrades
    to "cannot confirm, treat as not stacked" for that fallback path only —
    matching every other call site in this module that fails OPEN on a
    missing board for data it has no other way to source, never fails
    closed on a row that may not even be stacked at all.

    Uses :func:`merged_issue_keys` — the merge queue's own record of what
    has actually merged — rather than the broader "is this dep satisfied"
    reading :func:`coord.drive_queue.dep_landed_for_stacking` answers for
    #4497's OWN stacking-eligibility question: that formula also accepts a
    dep closed without merging, or classified ``already_done`` — the right
    answer for "may a NEW branch stack on this", but the wrong one for "did
    the commits already in *a*'s history land on the target branch", which
    is the question this gate asks. ``merged_issue_keys`` only ever learns
    of a merge that happened THROUGH this queue, so a parent that landed
    out-of-band falls through to :func:`_stacked_parent_landed_live`
    (#4498 review) before this reports the row blocked.
    """
    stacked_on = getattr(a, "stacked_on", None)
    if not stacked_on:
        work = _work_assignment_for_entry(a, board) if hasattr(a, "assignment_id") else None
        stacked_on = getattr(work, "stacked_on", None) if work is not None else None
    if not stacked_on:
        return None
    parsed = _parse_stacked_on(stacked_on)
    if parsed is None:
        return None
    parent_repo, parent_issue = parsed
    if (parent_repo, parent_issue) in merged_issue_keys():
        return None
    if _stacked_parent_landed_live(parent_repo, parent_issue, board, gh_ops):
        return None
    return f"waiting on stacked parent {parent_repo}#{parent_issue}"


def stacked_rebase_pending_reason(
    a, board=None, gh_ops: "GhOps | None" = None,
) -> str | None:
    """``None`` unless *a* is stacked on a parent that has already merged
    but this row's own branch has not yet been rebased past it.

    :func:`stacked_parent_block_reason` only answers "has the recorded
    parent landed" — the instant it has, that gate clears. This is the
    narrower follow-on question: has
    :func:`coord.reconcile.reconcile_stacked_children`'s rebase-onto sweep
    actually caught this row up yet. That sweep clears the row's LIVE
    drive-queue ``stacked_on`` (:func:`coord.state.get_drive_queue_entry`)
    once it has — distinct from *a*'s own ``stacked_on`` attribute, a
    frozen record of the dispatch-time decision that never updates, so a
    merge-gate read keyed only on that attribute could never see the
    rebase land.

    "Has the parent merged" is answered the SAME way
    :func:`stacked_parent_block_reason` answers it —
    :func:`merged_issue_keys` OR the live :func:`_stacked_parent_landed_live`
    fallback for a parent that merged outside the queue — so the two gates
    can never disagree about whether a parent has landed at all; only
    whether THIS row has caught up with it.

    Fails CLOSED whenever the live read cannot confirm the clear — a
    missing *repo_name*/*issue_number*, an unreadable drive-queue row — the
    same posture :func:`_stacked_parent_landed_live` uses for the mirror
    question, since the cost of a false negative here is merging a branch
    that still carries a superseded copy of the parent's own commits.
    """
    stacked_on = getattr(a, "stacked_on", None)
    if not stacked_on:
        work = _work_assignment_for_entry(a, board) if hasattr(a, "assignment_id") else None
        stacked_on = getattr(work, "stacked_on", None) if work is not None else None
    if not stacked_on:
        return None
    parsed = _parse_stacked_on(stacked_on)
    if parsed is None:
        return None
    parent_repo, parent_issue = parsed
    merged = (parent_repo, parent_issue) in merged_issue_keys() or _stacked_parent_landed_live(
        parent_repo, parent_issue, board, gh_ops,
    )
    if not merged:
        return None
    repo_name = getattr(a, "repo_name", None)
    issue_number = getattr(a, "issue_number", None)
    if not repo_name or not issue_number:
        return None
    from coord.state import get_drive_queue_entry  # noqa: PLC0415

    try:
        row = get_drive_queue_entry(repo_name, issue_number)
    except Exception:  # noqa: BLE001 — fail closed: cannot confirm the clear
        row = None
    if row is None:
        return (
            f"stacked parent {parent_repo}#{parent_issue} merged, but this "
            "row's own rebase-onto cleanup could not be confirmed"
        )
    if not str(row.get("stacked_on") or ""):
        return None
    return (
        f"stacked parent {parent_repo}#{parent_issue} merged, but this row "
        "has not yet been rebased past it"
    )


def merge_gate_failures(
    a,
    config,
    board,
    gh_ops: "GhOps | None" = None,
    stop_early: bool = False,
) -> list[MergeGateFailure]:
    """Every merge gate *a* has NOT satisfied, in :func:`process` order.

    The reason-carrying form of :func:`passes_merge_gates` — that function is
    now literally ``not merge_gate_failures(..., stop_early=True)``, so the
    two can never disagree about whether a row is gated (the #946 drift this
    predicate exists to prevent).

    Returns ``[]`` when every configured gate is satisfied (or none is
    configured — each gate no-ops when ``requires_*`` is False).

    *stop_early* returns as soon as the first failure is found, preserving
    :func:`passes_merge_gates`'s original short-circuit so the boolean path
    never pays for a second gate evaluation (and, with *gh_ops* supplied,
    never makes a second round trip) just to answer yes/no.
    """
    failures: list[MergeGateFailure] = []
    # #4489/#4498: checked first — merging a stacked row ahead of its
    # parent is wrong regardless of whether review/smoke/uat have already
    # passed, so there is no point evaluating those before this one.
    _stacked_reason = stacked_parent_block_reason(a, board, gh_ops)
    if _stacked_reason is not None:
        failures.append(MergeGateFailure(
            gate="stacked_parent",
            reason=_stacked_reason,
            waiver_flag="not waivable — clears automatically once the parent merges",
        ))
        if stop_early:
            return failures
    # Checked immediately after: the parent may have ALREADY merged (the
    # check above cleared) while this row's own branch has not yet been
    # rebased past it — see stacked_rebase_pending_reason's own docstring
    # for why that is a separate question from "has the parent landed".
    _stacked_rebase_reason = stacked_rebase_pending_reason(a, board, gh_ops)
    if _stacked_rebase_reason is not None:
        failures.append(MergeGateFailure(
            gate="stacked_parent",
            reason=_stacked_rebase_reason,
            waiver_flag="not waivable — clears automatically once the rebase-onto sweep lands",
        ))
        if stop_early:
            return failures
    if requires_review(a, config):
        review_scan = scan_approved_reviews(a, board, gh_ops, config=config)
        if not review_scan.approved:
            # #2704: `unknown_head` means the branch head could not be
            # confirmed at all — never collapse that into "not approved",
            # which asserts a refusal this scan never actually confirmed.
            failures.append(MergeGateFailure(
                gate="review",
                reason=(
                    # `a` is the live-anchored entry `live_gate_entry` built
                    # — carries the confirmed probe error, when there was
                    # one, so this names the real cause (including a
                    # live-confirmed closed PR) instead of the generic
                    # sentence.
                    unknown_branch_head_reason_for_entry(a, gh_ops)
                    if review_scan.unknown_head
                    else "review required but not approved"
                ),
                waiver_flag="--skip-review",
            ))
            if stop_early:
                return failures
    if requires_smoke(a, config):
        smoke = evaluate_smoke_verdict(a, board, gh_ops)
        if not smoke.ok:
            failures.append(MergeGateFailure(
                gate="smoke",
                reason=smoke.short_reason or "test verdict missing",
                waiver_flag="--skip-smoke",
            ))
            if stop_early:
                return failures
    if requires_uat(a, config):
        uat_ok, uat_message = evaluate_uat_verdict(a, board, config, gh_ops)
        if not uat_ok:
            aid = getattr(a, "assignment_id", None) or "<id>"
            failures.append(MergeGateFailure(
                gate="uat",
                reason=uat_message,
                waiver_flag=f"coord uat {aid} --passed",
            ))
            if stop_early:
                return failures
    return failures


def describe_merge_gate_failures(failures: "list[MergeGateFailure]") -> str:
    """Render *failures* as one operator-readable clause.

    ``""`` when *failures* is empty, so call sites can interpolate it
    unconditionally.
    """
    return "; ".join(str(f) for f in failures)


def passes_merge_gates(a, config, board, gh_ops: "GhOps | None" = None) -> bool:
    """True when *a* (a work ``Assignment`` or ``QueuedMerge`` entry) has
    satisfied every gate required before it may merge.

    Shared predicate (#946) so untested/unreviewed work can never *merge*
    through any path — previously each of the enqueue/merge call sites
    (the daemon's :func:`enqueue_approved_work`, the ``coord merge``
    auto-enqueue loop, the raw :func:`enqueue` helper, :func:`process`)
    re-derived this logic and drifted: only the daemon path actually gated,
    so untested/unreviewed work could sneak into the queue via
    ``coord merge``.

    #1695 narrows *where* a False answer is allowed to act. It still refuses
    the merge (:func:`process` and :func:`_entry_gate_status` are unchanged —
    a row that fails here can never be merged by any automatic path), but the
    ``coord merge`` auto-enqueue scan no longer treats it as "drop this row
    on the floor": the row is enqueued in a visibly BLOCKED state so it is
    addressable by ``--only``, where ``--skip-review``/``--skip-smoke`` can
    waive the gate. Enqueueing changes an entry's *visibility*, never its
    *eligibility*.

    Duck-typed on ``entry.assignment_id`` / ``entry.branch`` (both
    ``Assignment`` and ``QueuedMerge`` have them), matching
    :func:`requires_review` / :func:`has_approved_review` / :func:`requires_smoke`
    / :func:`has_smoke_verdict`, which this composes.

    *gh_ops* (optional, #1601) is forwarded to both gates so a live SHA/
    patch-id lookup can back a fresh ``QueuedMerge`` entry that hasn't been
    through :func:`process` yet — see :func:`has_smoke_verdict`'s docstring.
    """
    return not merge_gate_failures(a, config, board, gh_ops, stop_early=True)


def scoped_review_block_reason_for_entry(
    gate_entry: "QueuedMerge", config, board, gh_ops: "GhOps | None" = None,
) -> str | None:
    """``None`` unless *gate_entry* is blocked on EXACTLY the one shape
    #3993 exists to recover: the review gate is the ONLY failing gate, and
    the reason it fails is a prior ``approve`` (or ``request-changes``)
    review that :func:`find_scoped_review_candidate` confirms was voided
    ONLY by a DONE, chain-linked bounded leg
    (:func:`only_bounded_fix_since_review` — a conflict-fix rebase, a
    ci-fix, or an ordinary fix round).

    Returns the (short, human-readable) block reason string when eligible —
    the same wording :func:`merge_gate_failures` would report — so a caller
    can both decide *whether* to enqueue a review-blocked row and record
    *why* it's blocked on the resulting entry (``entry.error``), matching
    what the ``coord merge`` (no ``--only``) auto-enqueue scan already does
    for a visibly-``BLOCKED`` row (#1695).

    Callers: :func:`enqueue_approved_work` (already has *gate_entry* built
    via :func:`live_gate_entry`) and the ``coord merge --only`` retry path
    in :mod:`coord.commands.merge` (via :func:`scoped_review_block_reason`,
    which builds *gate_entry* from a raw board ``Assignment`` first). Having
    both call through this one predicate keeps "is this row scoped-review
    eligible" a single answer rather than two independently-maintained
    ones (#2096).

    ``None`` — meaning "not this path" — when:

    - Every gate passes (nothing to recover from).
    - More than one gate fails, or the one failing gate isn't ``review``
      (a smoke/uat failure needs its own fix, not a scoped re-review).
    - No prior approval was voided by a bounded fix at all — a fresh
      review, never approved, still needs a FULL review, not a scoped one.
    """
    failures = merge_gate_failures(gate_entry, config, board, gh_ops)
    # #4498 review: a stacked row waiting on its own parent (#4489/#4497)
    # is a hold the scoped-review recovery path has no business widening —
    # discard it before the "exactly one gate failing" check below, so a
    # stacked entry whose review was voided by a bounded fix still gets
    # scoped re-reviewed WHILE its parent is in flight, rather than only
    # after the parent lands.
    failures = [f for f in failures if f.gate != "stacked_parent"]
    if len(failures) != 1 or failures[0].gate != "review":
        return None
    prior_review = find_scoped_review_candidate(
        gate_entry, board, gh_ops,
        config=config,
        verdicts=("approve", "request-changes"),
    )
    if prior_review is None:
        return None
    if not only_bounded_fix_since_review(gate_entry, board, prior_review):
        return None
    return failures[0].reason


def scoped_review_block_reason(
    a, config, board, gh_ops: "GhOps | None" = None,
) -> str | None:
    """Like :func:`scoped_review_block_reason_for_entry`, but for a raw work
    ``Assignment`` *a* rather than an already-built ``QueuedMerge`` — builds
    the live-anchored entry via :func:`live_gate_entry` first (mirroring
    :func:`enqueue_approved_work`'s own construction) so a caller that only
    has the board row, not a pre-built gate entry (``coord merge --only``'s
    retry path), can ask the identical question.

    ``None`` when *a*'s repo isn't configured, in addition to every ``None``
    case :func:`scoped_review_block_reason_for_entry` covers.
    """
    from coord.branch_model import resolve_base_branch_for_issue_number  # noqa: PLC0415

    repo_cfg = config.repo(a.repo_name)
    if repo_cfg is None:
        return None
    target_branch = resolve_base_branch_for_issue_number(
        repo_cfg, repo_cfg.github, getattr(a, "issue_number", 0),
    )
    gate_entry = live_gate_entry(a, repo_cfg.github, target_branch, gh_ops)
    return scoped_review_block_reason_for_entry(gate_entry, config, board, gh_ops)


# ── Smoke-verdict outcome kinds (#1640) ─────────────────────────────────────
# The gate has always been a bool; #1640 splits the *failure* into the two
# cases an operator has to act on differently:
#
#   SMOKE_MISSING — nothing terminal was ever recorded. Run the Test stage.
#   SMOKE_STALE   — a passing verdict EXISTS but was recorded against a
#                   branch/base combination that no longer exists (#1479).
#                   Re-verify against the current base, then re-record.
#                   (#1732: a ``skipped`` verdict is never SMOKE_STALE — it's
#                   a structural claim about the diff, not a measurement at
#                   a SHA, so it can't go stale when the base moves.)
#
# Before #1640 both collapsed to "smoke test required but no verdict
# recorded", which is a false statement in the stale case and is exactly what
# made #1640 get filed as a lost DB write.
#
# #2704 adds a third: SMOKE_UNKNOWN — a recorded verdict exists, but the LIVE
# branch/base SHA needed to check it for staleness could not be read at all
# (GitHub unreachable, `gh` unauthenticated, or a rate limit), as opposed to
# being read and confirmed unchanged. Before #2704 this case fell through
# every staleness compare below (each one requires the current SHA to be
# non-``None`` to run) straight to SMOKE_OK — a verdict this code never
# actually confirmed still covers the current head. See
# `UNKNOWN_BRANCH_HEAD_REASON`.
#
# #3386 adds a fourth: SMOKE_BASELINE_RED_BLOCKED — a `"skipped"` verdict
# confirmed `baseline_red` (#3378 item 2) exists and is otherwise fresh, but
# this repo has racked up `BASELINE_RED_STREAK_LIMIT` (or more) of them in a
# row with no genuine `passed` verdict in between. #1732's "skipped never
# goes stale" exemption is deliberately narrower than it looks: it covers a
# STRUCTURAL skip (nothing to smoke-test) unconditionally, but a
# `baseline_red` skip is a claim that the CURRENT merge base — not the
# branch — is why the suite fails, and #3378 found that claim, satisfied
# every time, merges a repo whose `main` has been red for 33 days without
# anyone noticing. See `coord.state.baseline_red_merge_blocked`.
#
# A fifth: SMOKE_FAILED — the latest work row in the chain carries a
# `test_state="failed"` verdict, i.e. the Test gate WAS asked and DID answer,
# just in the negative. "No verdict recorded" is a false statement about a
# row that reads `failed` right there on it, so a genuine recorded failure
# gets its own kind rather than collapsing into SMOKE_MISSING. Checked ONLY
# against the latest (most-recently-dispatched) row in the chain — an older
# row's own stale/unknown/failed reading never pre-empts it, since that is
# the one a merge attempt is actually asking about. #4467: a FAILED row
# whose own `test_reason` carries a `[[smoke-fanout:...]]` manifest (i.e.
# the verdict is a #3182 fan-out aggregate, the only shape that ever
# legitimately anchors `test_head_sha` on a failure) AND whose `test_head_
# sha` disagrees with the branch's live head reports SMOKE_STALE instead —
# a recorded fan-out failure is not exempt from the same #1479 staleness
# math every OTHER terminal verdict gets, once there is a provably-fresh
# anchor to check it against. A non-fan-out failed row (a single-leg
# dispatch, or an explicit operator `coord test --fail`) never carries that
# manifest, so it always reports SMOKE_FAILED regardless of what `test_head_
# sha` happens to hold from an earlier, unrelated pass.
SMOKE_OK = "ok"
SMOKE_MISSING = "missing"
SMOKE_STALE = "stale"
SMOKE_UNKNOWN = "unknown"
SMOKE_BASELINE_RED_BLOCKED = "baseline_red_blocked"
SMOKE_FAILED = "failed"

# #4532: a new kind alongside SMOKE_OK/SMOKE_MISSING/SMOKE_STALE/
# SMOKE_UNKNOWN/SMOKE_BASELINE_RED_BLOCKED/SMOKE_FAILED above —
# SMOKE_BASELINE_RED_INCONCLUSIVE. A fresh `baseline_red`-confirmed skip
# (#2170) BELOW the #3386 streak limit used to fall straight through to
# SMOKE_OK: "the branch is not at fault" got read as "the branch passed",
# which is not the same claim. A baseline-red classification proves the
# TEST MACHINE's own merge-base is red — it proves nothing about the
# branch, favorable or not, and a branch that genuinely broke something can
# sit behind it unnoticed (claude-coordinator#4511/#4523: two real
# branch-owned failures were followed by a baseline-red leg whose "skipped"
# verdict read as an unqualified pass, and Review dispatched on a branch
# that was still broken). This kind keeps the gate CLOSED (``ok=False``)
# without claiming a failure either — the merge/review gates hold for a
# genuine verdict, and `coord.smoke.dispatch_pending_smoke` treats it as
# re-dispatchable (mirroring :data:`SMOKE_STALE`), preferring a machine
# other than the one that just returned red. Only once the streak exceeds
# `coord.state.BASELINE_RED_STREAK_LIMIT` does this escalate to the harder
# :data:`SMOKE_BASELINE_RED_BLOCKED` refusal, which surfaces the repo-wide
# problem to a human instead of retrying forever.
SMOKE_BASELINE_RED_INCONCLUSIVE = "baseline_red_inconclusive"


def _short_sha(sha: str | None) -> str:
    """7-char display form of *sha*, or ``"unknown"`` when it isn't known."""
    if not sha:
        return "unknown"
    return sha[:7]


@dataclass(frozen=True)
class SmokeVerdictStatus:
    """Structured outcome of the smoke gate for one entry (#1640).

    ``ok`` is what :func:`has_smoke_verdict` returns; the remaining fields
    exist so every surface that renders the refusal (``coord merge``, ``coord
    merge --plan``, the ``/board`` staging section, the TUI) can say *which*
    failure it is and against what, instead of all of them printing the
    "no verdict recorded" wording that only fits :data:`SMOKE_MISSING`.

    ``anchor`` is ``"base"`` when the merge base moved out from under the
    verdict (the #1479-specific condition — the common one on a sequential
    drain, since every merge moves the base for the next entry) and
    ``"branch"`` when the branch's own content changed since the test ran.

    #1819 adds a third anchor, ``"run"``: no terminal verdict exists, but the
    row is pinned at the transient ``test_state="running"`` marker (#1395)
    with no Test worker left alive to resolve it. That is an *abandoned*
    verdict, not an absent one — see :data:`RUNNING_MARKER_STALE_AFTER`.

    #2704: ``anchor`` is also set (to ``"base"`` or ``"branch"``) on a
    :data:`SMOKE_UNKNOWN` result — it names which side's live SHA could not
    be read, mirroring the STALE case, even though (unlike STALE) there is
    no ``current_sha`` to report since that is exactly what is unknown.

    ``spared_reason`` is the mirror image, set only on a passing (``ok``)
    verdict when the merge base *did* move but one of the #1479 escape
    hatches proved the move couldn't have invalidated the verdict — #1738
    (base move inert), #1778 (branch inert), or #1847 (base move and branch
    touch disjoint files). ``None`` whenever the base didn't move at all, so
    the common unremarkable-fresh case stays silent. See
    :func:`_base_move_spared` for the three wordings.
    """

    ok: bool
    kind: str  # SMOKE_OK | SMOKE_MISSING | SMOKE_STALE | SMOKE_UNKNOWN | SMOKE_FAILED
    # | SMOKE_BASELINE_RED_BLOCKED | SMOKE_BASELINE_RED_INCONCLUSIVE
    assignment_id: str | None = None
    anchor: str | None = None  # "base" | "branch" | "run" (SMOKE_STALE/SMOKE_UNKNOWN only)
    recorded_sha: str | None = None
    current_sha: str | None = None
    spared_reason: str | None = None  # set only on `ok=True` after a base move (#1847)
    # #2809: the confirmed transient error behind a SMOKE_UNKNOWN verdict —
    # often `GhRateLimitError` — so `short_reason`/`message` below can report
    # the real status/request-id/retry-after instead of only the generic
    # sentence. `None` for every other kind, and for a SMOKE_UNKNOWN whose
    # `gh_ops` stand-in didn't support `raise_on_transient` at all.
    probe_error: "GhTransientError | None" = None
    # #3386: the repo's consecutive baseline-red streak that produced a
    # SMOKE_BASELINE_RED_BLOCKED verdict — `None` for every other kind.
    baseline_red_streak: int | None = None
    # The latest work row's own ``test_reason`` — set only for a
    # SMOKE_FAILED verdict, `None` for every other kind. Carried through
    # verbatim (a worker's own `SMOKE: fail` explanation, or an operator's
    # `coord test --fail --reason "..."`) so `short_reason`/`message` quote
    # the actual recorded reason instead of a generic "it failed" that
    # throws away the one piece of evidence the row already carries.
    test_reason: str | None = None

    @property
    def short_reason(self) -> str | None:
        """Compact wording for plan / staging rows (``PlannedMerge.reason``).

        ``None`` when the gate passes.
        """
        if self.ok:
            return None
        if self.kind == SMOKE_UNKNOWN:
            return unknown_branch_head_reason(self.probe_error)
        if self.kind == SMOKE_BASELINE_RED_BLOCKED:
            return (
                f"{self.baseline_red_streak} consecutive baseline-red "
                "classifications — merge base needs fixing (#3386)"
            )
        if self.kind == SMOKE_BASELINE_RED_INCONCLUSIVE:
            return "test verdict inconclusive (baseline-red — #4532)"
        if self.kind == SMOKE_STALE:
            if self.anchor == "run":
                return (
                    "test verdict stale (Test stage stuck at 'running' with no "
                    "live worker)"
                )
            noun = "base" if self.anchor == "base" else "branch"
            return (
                f"test verdict stale (recorded against {noun} "
                f"{_short_sha(self.recorded_sha)}, {noun} now "
                f"{_short_sha(self.current_sha)})"
            )
        if self.kind == SMOKE_FAILED:
            # Distinct from "test verdict missing" — a verdict exists and
            # reads failed.
            return (
                f"test failed: {self.test_reason}" if self.test_reason else "test failed"
            )
        return "test verdict missing"

    @property
    def message(self) -> str | None:
        """Full wording for a merge attempt (``QueuedMerge.error`` / the
        ``smoke_required`` event message). ``None`` when the gate passes."""
        if self.ok:
            return None
        if self.kind == SMOKE_UNKNOWN:
            # #2704: never fabricate SMOKE_OK on evidence this call never
            # actually obtained — see `UNKNOWN_BRANCH_HEAD_REASON`. #2809:
            # `unknown_branch_head_reason` appends real status/request-id/
            # retry-after when `probe_error` carries any.
            return unknown_branch_head_reason(self.probe_error)
        if self.kind == SMOKE_BASELINE_RED_BLOCKED:
            # #3386: a bypass that still merges is not a bypass. This repo
            # has recorded `baseline_red_streak` consecutive `baseline-red`
            # (#2170) classifications with no genuine `passed` verdict in
            # between — the merge base itself needs fixing before this or
            # any other branch on this repo merges. Waiving requires
            # `--skip-smoke`, same as any other smoke refusal; there is no
            # per-branch fix, only a repo-level one.
            return (
                f"merge refused: {self.baseline_red_streak} consecutive "
                "baseline-red (#2170) classifications on this repo with no "
                "genuine passed verdict in between — the merge base itself "
                "needs fixing, not another branch (#3386)"
            )
        if self.kind == SMOKE_BASELINE_RED_INCONCLUSIVE:
            # #4532: distinct from SMOKE_BASELINE_RED_BLOCKED's message
            # above — this is NOT yet a repo-wide refusal, just a verdict
            # that proved nothing about the branch. Never rendered as
            # "passed": `coord gates`/`coord merge --plan` only print that
            # word on `ok=True`, which this deliberately is not.
            aid = self.assignment_id or "<assignment>"
            return (
                "smoke test is INCONCLUSIVE: the only verdict recorded is a "
                "baseline-red (#2170) classification — this Test machine's "
                "own merge-base is red, which proves nothing about the "
                "branch (#4532). Re-dispatch Test on a machine with a "
                "healthy baseline, or once a real result lands, `coord "
                f"test {aid} --passed`"
            )
        if self.kind == SMOKE_STALE:
            aid = self.assignment_id or "<assignment>"
            if self.anchor == "run":
                return (
                    "smoke test verdict is stale: the Test stage has been "
                    "marked 'running' since before the last Test worker for "
                    "this branch stopped, so no verdict is coming — re-verify "
                    f"against the current base, then `coord test {aid} "
                    "--passed`"
                )
            noun = "base" if self.anchor == "base" else "branch"
            return (
                f"smoke test verdict is stale: recorded against {noun} "
                f"{_short_sha(self.recorded_sha)}, {noun} is now "
                f"{_short_sha(self.current_sha)} — re-verify against the "
                f"current base, then `coord test {aid} --passed`"
            )
        if self.kind == SMOKE_FAILED:
            # Says what the row it read from already says — a recorded
            # FAILURE, not an absence of one. "no verdict recorded" here
            # would be a false statement.
            aid = self.assignment_id or "<assignment>"
            reason = f": {self.test_reason}" if self.test_reason else ""
            return f"smoke test failed on {aid}{reason}"
        return "smoke test required but no verdict recorded"


# ── Stale-vs-missing: the ONE implementation (#1769) ────────────────────────
#
# Both wordings a stale (as opposed to never-recorded) smoke verdict can be
# reported under are produced *by this module*: `SmokeVerdictStatus.message`
# ("smoke test verdict is stale: …", what `process()` stores on `entry.error`
# and what lands on the board as `merge_reason`) and
# `SmokeVerdictStatus.short_reason` ("test verdict stale (…)", what `plan()` /
# the staging rows render). So the predicate that recognises them belongs
# here, next to the code that emits them, and NOT copied into every consumer.
#
# #1738 put a private copy in `coord/drive.py` to give `coord drive` its
# re-test arm. #1769 adds the second consumer — `coord merge --revalidate` —
# and a *third* string-matching copy in a third module is exactly how #1141
# went stale, so the copy was lifted here instead: `coord.drive` and
# `coord.revalidate` both import THIS function, and `tests/test_merge_queue.py`
# asserts they are the same object.
#
# Deliberately a strict subset of `coord.drive._SMOKE_GATE_MARKERS`, which
# also matches "no verdict at all" ("smoke test required" / "test verdict
# missing"). Only the stale case has a safe, bounded, automatable fix:
# re-verify against the CURRENT base and let a fresh verdict land. A
# missing-verdict block is the #1640 lost-write shape instead — the driver and
# the gate disagree about whether a verdict exists at all — which a re-test
# cannot safely paper over, so it still escalates to a human.
STALE_SMOKE_MARKERS = ("smoke test verdict is stale", "test verdict stale")


def is_stale_smoke_reason(reason: str | None) -> bool:
    """True when *reason* names a STALE (not missing) smoke verdict.

    The single implementation of the stale-vs-missing distinction over merge
    *prose* (#1738/#1769). The structured form of the same question is
    ``evaluate_smoke_verdict(...).kind == SMOKE_STALE``; this string-matching
    variant exists only for the consumers whose input is a persisted
    ``merge_reason``/``entry.error`` rather than a live gate evaluation.
    """
    r = (reason or "").lower()
    return any(marker in r for marker in STALE_SMOKE_MARKERS)


def stale_smoke_anchor(reason: str | None) -> str | None:
    """Which side a stale-smoke *reason* names as having moved —
    ``"base"`` | ``"branch"`` | ``"run"`` | ``None`` (not a stale-smoke
    reason at all).

    Mirrors :class:`SmokeVerdictStatus`'s own ``anchor`` field, but over the
    rendered PROSE instead of the structured object — the same string-vs-
    structured split :func:`is_stale_smoke_reason` already draws, for the
    same reason: a persisted ``merge_reason``/``entry.error`` is all some
    callers (``coord drive``) ever see once the verdict that produced it is
    gone.

    #3861: this is what lets a caller distinguish "the BRANCH moved past
    the SHA this verdict was recorded against" from "the BASE moved" without
    re-deriving the distinction from scratch. Only the branch case has a
    direct, already-on-the-board answer — the work row's own
    ``test_head_sha`` — that can confirm whether the refusal is itself now
    outdated (a fresher verdict already landed on the current head).

    Both wordings :func:`is_stale_smoke_reason` matches name the moved side
    as ``"recorded against {base,branch} ..."`` except the ``anchor="run"``
    case (an abandoned ``test_state="running"`` marker, #1819), which never
    says "recorded against" at all — so its absence is what identifies
    ``"run"`` here, rather than a third substring to keep in sync.
    """
    r = (reason or "").lower()
    if not is_stale_smoke_reason(r):
        return None
    if "recorded against branch" in r:
        return "branch"
    if "recorded against base" in r:
        return "base"
    return "run"


# #1738: paths whose content cannot affect a pytest/cargo test result — the
# allowlist a base-SHA move is checked against before staling an otherwise-
# fresh verdict. Deliberately small and additive (start conservative, widen
# later if a real false-stale shows up outside it). Two shapes:
#   - a directory prefix ("docs/", "scripts/", ...) — everything under it,
#     recursively, is inert;
#   - a bare top-level filename pattern ("*.md") — matches ONLY files with no
#     directory component. This is why `tests/acceptance/foo.md` is NOT
#     inert despite the `.md` extension: extension alone never qualifies, only
#     a top-level `*.md` (README.md, CONTRIBUTING.md, ...) does. Any other
#     path — including any `coord/**`, `tests/**`, `tui/**`, `pyproject.toml`,
#     or `.github/workflows/**` — stales the verdict exactly as before.
_INERT_BASE_DIR_PREFIXES = ("docs/", "scripts/", ".github/ISSUE_TEMPLATE/")

# #1778: explicit deny-list that takes precedence over
# `_INERT_BASE_DIR_PREFIXES` — the executable test surface the Test stage
# actually runs. `scripts/` is otherwise allowlisted wholesale, which made
# `scripts/coord-test-runner.sh` inert by omission: a base move touching
# only the runner didn't stale (wrong — the runner IS what the suite runs),
# and worse, a *branch* that edits the runner could point at this same
# allowlist to declare itself untestable and skip its own gate
# (self-certification). An explicit deny beats trimming the allowlist
# because the next executable script added under `scripts/` inherits the
# safe (non-inert) default instead of silently inheriting the hole.
_INERT_DENY_PATHS = frozenset({
    "scripts/coord-test-runner.sh",
})


def _path_is_inert(path: str) -> bool:
    """True when *path* matches the #1738 inert-base allowlist.

    Checked on both the base-move side (:func:`_base_move_is_inert`) and the
    branch side (:func:`_branch_is_inert`) — the deny-list in
    `_INERT_DENY_PATHS` is consulted first so it wins over the directory
    allowlist on either side (#1778).
    """
    if path in _INERT_DENY_PATHS:
        return False
    if any(path.startswith(prefix) for prefix in _INERT_BASE_DIR_PREFIXES):
        return True
    return "/" not in path and path.endswith(".md")


def _fetch_compare_files(
    gh_ops: "GhOps | None",
    repo_github: str | None,
    base_sha: str | None,
    head_sha: str | None,
) -> list[str] | None:
    """Fetch the file list for one ``get_compare_files(base_sha, head_sha)``
    compare, failing closed to ``None`` (never raising) whenever the answer
    can't be established: no *gh_ops*/*repo_github* to ask, a missing SHA on
    either side, the call raising, or it returning ``None`` (unreadable)
    itself.

    The single I/O seam behind :func:`_base_move_is_inert`,
    :func:`_branch_is_inert`, and (#1847) :func:`_base_move_disjoint_from_branch`
    — all three ultimately ask "what files does this compare touch" of one of
    the same two compares (``test_base_sha..current_base_sha`` or
    ``test_base_sha..test_head_sha``), so :func:`_base_move_spared` fetches
    each side through here at most once and shares the result across every
    predicate that consults it, rather than each predicate fetching its own
    copy.

    Note: :class:`coord.gate_snapshot.GateSnapshot` (the ``/board`` display
    path's ``gh_ops`` stand-in) does not yet cache ``get_compare_files``, so a
    plain ``AttributeError`` lands here and this fails closed exactly as it
    does for a genuine lookup failure — the display can show STALE for a
    base move that a live ``coord merge``/``coord drive`` (real
    ``coord.github_ops``) correctly treats as fresh. That's the safe
    direction of disagreement (pessimistic display, correct live gate) —
    the opposite of the #1640 incident — but wiring this cache through
    :class:`~coord.gate_snapshot.GateSnapshotRefresher` would close it too.
    """
    if gh_ops is None or not repo_github or not base_sha or not head_sha:
        return None
    try:
        return gh_ops.get_compare_files(repo_github, base_sha, head_sha)
    except Exception:  # noqa: BLE001 — fail-safe: unknown diff is not "inert"/disjoint
        return None


def _files_are_inert(files: list[str] | None) -> bool:
    """True when *files* — an already-fetched compare file list — is
    non-``None`` and every entry passes :func:`_path_is_inert`.

    ``None`` (an unreadable compare) fails closed to ``False``. Factored out
    of :func:`_base_move_is_inert`/:func:`_branch_is_inert` (#1847) so the
    same predicate can run against a list :func:`_base_move_spared` fetched
    once, instead of each of the three #1479 escape hatches fetching (and
    re-checking) its own copy.
    """
    if files is None:
        return False
    return all(_path_is_inert(f) for f in files)


def _base_move_is_inert(
    gh_ops: "GhOps | None", repo_github: str | None, old_sha: str, new_sha: str
) -> bool:
    """True when every file the base moved through (*old_sha*..*new_sha*) is
    provably inert (#1738) — content that cannot alter a test result, so a
    fresh verdict recorded against *old_sha* still covers *new_sha*.

    Fails closed (returns ``False``, i.e. "not proven inert, stale as
    before") whenever inertness can't be established: no *gh_ops*/*repo_github*
    to ask, the compare call raises, or it comes back ``None`` (unreadable) or
    empty-but-unconfirmed. The bar set by #1738 is "bias hard toward staling":
    a false "fresh" merges untested code; a false "stale" only costs a re-run.

    Thin composition of :func:`_fetch_compare_files` + :func:`_files_are_inert`
    — kept as its own function (rather than inlined at the one call site) so
    it stays independently testable and so :func:`_base_move_spared`'s
    single-fetch orchestration reads as "the same predicates, sharing one
    fetch" rather than a parallel implementation.
    """
    return _files_are_inert(_fetch_compare_files(gh_ops, repo_github, old_sha, new_sha))


def _branch_is_inert(
    gh_ops: "GhOps | None",
    repo_github: str | None,
    base_sha: str | None,
    branch_sha: str | None,
) -> bool:
    """True when a branch's entire diff against its merge-base is provably
    inert (#1778) — content the suite cannot see, so
    ``suite(base + branch) ≡ suite(base)`` and re-running the suite over a
    moved base tells you nothing about *this branch* that wasn't already
    known.

    This is the mirror of :func:`_base_move_is_inert`: that function asks
    "did the base move through anything that matters"; this one asks "does
    the branch touch anything that matters", independent of whether the base
    moved at all. The three are consulted together at the base-move staling
    check (#1479/#1847) by :func:`_base_move_spared` — any one being true is
    enough to skip staling on a base move alone. None of the three replace
    the separate branch-*content*-changed check (patch-id comparison) that
    follows: a branch that is inert today and later gains a `coord/**`
    commit is caught by that check, not this one.

    Fails closed exactly like :func:`_base_move_is_inert` — returns
    ``False`` ("not proven inert, stale as before") whenever inertness can't
    be established: no *gh_ops*/*repo_github*, a raising compare call, or a
    ``None`` (unreadable) result. A false "fresh" would let an untested
    branch merge; a false "stale" only costs a redundant re-run.

    Reuses :func:`_path_is_inert` for the allowlist, which is why the
    `_INERT_DENY_PATHS` exclusion of `scripts/coord-test-runner.sh` matters
    here specifically: without it, a branch that edits the composed test
    runner could point at the `scripts/` allowlist and declare its own diff
    untestable, skipping the gate it is trying to evade.
    """
    return _files_are_inert(
        _fetch_compare_files(gh_ops, repo_github, base_sha, branch_sha)
    )


def _base_move_disjoint_from_branch(
    base_files: list[str] | None, branch_files: list[str] | None
) -> bool:
    """True when the files the base moved through and the files the branch
    touches share no path (#1847) — the third #1479 base-move escape hatch,
    alongside :func:`_base_move_is_inert` and :func:`_branch_is_inert`.

    Those two are allowlist-based: each asks "is this one diff inert on its
    own". This asks a different, cheaper-to-satisfy question — "do these two
    diffs have anything to do with each other" — which is the shape that
    actually costs a human intervention on a queue drain: a substantive base
    move and a substantive branch that simply never touch the same file.

    Fails closed to ``False`` when either list is ``None`` (an unreadable
    compare on either side), matching the fail-closed posture of the other
    two checks: a false "disjoint" would let an untested base/branch
    combination merge; a false "overlapping" only costs a redundant re-run.

    File-level disjointness is *not* semantic independence — a base change
    to one module can still break a branch that never names it (there is no
    compiler to catch a moved signature at this granularity, and a shared
    `conftest.py` fixture makes it worse). Two things bound that risk enough
    to accept it here rather than requiring semantic analysis:

    * CI already tests the *composite*. `.github/workflows/test.yml` runs
      pytest and `.github/workflows/cargo-test.yml` runs cargo test on every
      `pull_request` push, built against branch-merged-into-base, and
      `coord merge` gates on those checks independently via
      `coord.ci_store.CiStore` — the local Test verdict this function spares
      is substantially re-deriving what CI already proves.
    * GitHub does not re-run PR workflows when only the *base* moves (only
      on head `synchronize`), which is a real gap — but it is the SAME gap
      `_base_move_is_inert`/`_branch_is_inert` already accept for their own
      allowlisted content, not a new one this check introduces. Closing it
      (re-running CI on a base move) is out of scope here.
    """
    if base_files is None or branch_files is None:
        return False
    return set(base_files).isdisjoint(branch_files)


def _base_move_spared(
    gh_ops: "GhOps | None",
    repo_github: str | None,
    test_base_sha: str,
    current_base_sha: str,
    test_head_sha: str | None,
) -> tuple[bool, str | None]:
    """Whether a moved base still spares a `passed` verdict recorded against
    *test_base_sha*, and — when it does — why.

    Tries the three #1479 escape hatches in order, stopping at the first
    that fires: #1738 (:func:`_base_move_is_inert`), #1778
    (:func:`_branch_is_inert`), #1847 (:func:`_base_move_disjoint_from_branch`).
    Ordered cheapest-first and fetch-sharing on purpose: the base-move file
    list is fetched once and checked for #1738 before the branch file list is
    fetched at all; the branch file list, once fetched for #1778, is reused
    for #1847 rather than re-fetched. At most two `get_compare_files` calls
    total per invocation, regardless of which disjunct fires or whether none
    do — same worst case as the pre-#1847 `_base_move_is_inert(...) or
    _branch_is_inert(...)` this replaces at the call site.

    #2705 considered a fourth escape hatch here — "the base move is this
    entry's own already-tested content landing" — but nothing this module
    can ask (only file-*name* compares via `get_compare_files`, no commit
    ancestry, no local git checkout) can tell "the base absorbed exactly
    this branch's diff" apart from "the base absorbed a DIFFERENT change to
    the same file(s)"; the file-set-subset heuristic that was tried here
    collapsed onto exactly the case
    `_base_move_disjoint_from_branch`'s own existing test suite deliberately
    keeps STALE (overlapping-but-not-identical file sets), so it would have
    been an unsound, test-regressing entry in this chain, not a real one.
    See :func:`evaluate_smoke_verdict`'s ``state == MERGED`` short-circuit
    for how #2705's actual reported case (quadraui#595) is handled instead —
    at the "is this entry already merged" layer, not by inferring it from a
    compare diff.
    """
    base_files = _fetch_compare_files(
        gh_ops, repo_github, test_base_sha, current_base_sha
    )
    if _files_are_inert(base_files):
        return True, "base move touches only inert paths (#1738)"
    branch_files = _fetch_compare_files(
        gh_ops, repo_github, test_base_sha, test_head_sha
    )
    if _files_are_inert(branch_files):
        return True, "branch touches only inert paths (#1778)"
    if _base_move_disjoint_from_branch(base_files, branch_files):
        return True, "base move and branch touch disjoint files (#1847)"
    return False, None


def conflict_base_move_is_inert(
    gh_ops: "GhOps | None",
    repo_github: str | None,
    branch: str | None,
    target_branch: str | None,
) -> bool:
    """True when a GitHub-reported merge CONFLICT between *branch* and
    *target_branch* is provably an inert base-move skew rather than a real
    content collision (#3836) — i.e. "the branch touches no file the base
    moved," the acceptance language :func:`_base_move_disjoint_from_branch`
    already encodes.

    `get_compare_files`'s three-dot ``base...head`` semantics (diff against
    the computed merge-base, not the two tips directly) make this
    answerable from the two CURRENT branch names alone, with no recorded
    SHA snapshot needed: ``target_branch...branch`` is exactly the branch's
    own diff (merge-base..branch, stable regardless of how far the base has
    since moved — the same shape #1778's `_branch_is_inert` checks) and
    ``branch...target_branch`` is exactly what the base has picked up since
    diverging from the branch (merge-base..target_branch — the live
    equivalent of #1738's `_base_move_is_inert`'s ``old_sha..new_sha``, with
    the branch's own merge-base standing in for the recorded
    ``test_base_sha``).

    Tries the same three #1479/#1847 escape hatches :func:`_base_move_spared`
    already tries for review/test staleness, just fed these two live
    compares instead of a recorded-SHA pair: the branch's own diff being
    inert-only, the base's moved-through diff being inert-only, or the two
    diffs sharing no file (:func:`_base_move_disjoint_from_branch`). Any one
    firing means the GitHub-level conflict cannot be a real content
    collision between this branch and what the base actually moved through
    — ordered cheapest-first and fetch-sharing exactly like
    :func:`_base_move_spared`: at most two `get_compare_files` calls.

    Fails closed to ``False`` exactly like the predicates it composes — no
    *gh_ops*/*repo_github*/branch name, a raising compare, or an unreadable
    (``None``) result on either side all read as "not proven inert," which
    leaves the existing conflict-fix dispatch unchanged.
    """
    branch_files = _fetch_compare_files(gh_ops, repo_github, target_branch, branch)
    if _files_are_inert(branch_files):
        return True
    base_moved_files = _fetch_compare_files(gh_ops, repo_github, branch, target_branch)
    if _files_are_inert(base_moved_files):
        return True
    return _base_move_disjoint_from_branch(base_moved_files, branch_files)


def attempt_direct_merge_for_inert_base_move(
    entry: QueuedMerge,
    gh_ops: "GhOps | None",
    board,
    config,
    *,
    issue_resolution: IssueResolution,
    issue_close_block_reason: str | None,
) -> "list[MergeEvent] | None":
    """Attempt the finisher merge directly for a conflict already proven an
    inert base-move skew (#3836, :func:`conflict_base_move_is_inert`) —
    *entry*'s own content never collided with anything the base moved
    through, so the merge-commit this performs needs no rebase and voids no
    review approval (approval is bound to patch-id; a rebase would change
    it, which is exactly why a genuine conflict instead goes to
    `dispatch_conflict_fix`).

    Returns a list starting with an ``"inert_base_move_merged"``
    :class:`MergeEvent` on confirmed success — mirroring `process()`'s own
    success contract: the boolean `merge_pr` returns IS the confirmation, so
    nothing here assumes success from the mere absence of an exception
    (epic #2096's "unconfirmed success is a defect"). Returns ``None`` on
    any failure — the merge call declining or raising — leaving *entry*
    completely untouched so the caller's existing `dispatch_conflict_fix`
    fallback runs unchanged, the real, reachable negative branch epic #2096
    also requires ("a gate must be able to fail").

    Always attempts plain ``method="merge"`` (never ``rebase``/``squash``):
    a merge commit is the one method that cannot change *entry*'s own
    patch-id, which is what keeps the existing review approval intact.

    *issue_resolution* / *issue_close_block_reason* must be the SAME verdict
    the caller's gate chain already computed for this entry THIS tick (the
    `MergeEvent.issue_resolution` / `.issue_close_block_reason` carried by
    the in-pass conflict event that triggered this takeover) — never
    recomputed here. Every post-merge responsibility a landed merge owes —
    issue close/comment, drive-escalation dismissal, gate-bypass audit, and
    the design-round/status/verification hooks — runs through the same
    `_finalize_merged_entry` helper `process()`'s own success path uses, so
    this takeover leaves the exact same invariant true: issue #N ends up
    either CLOSED or OPEN with a human-visible comment, never silently
    stuck.
    """
    if gh_ops is None:
        return None
    try:
        ok, msg = gh_ops.merge_pr(entry.repo_github, entry.pr_number, method="merge")
    except Exception:  # noqa: BLE001 — fail closed: an unconfirmed attempt is not a success
        return None
    if not ok:
        return None
    entry.state = MERGED
    entry.error = None
    entry.last_attempt = time.time()
    events = [MergeEvent(entry, "inert_base_move_merged", msg)]
    events.extend(_finalize_merged_entry(
        entry, gh_ops, board, config,
        issue_resolution=issue_resolution,
        issue_close_block_reason=issue_close_block_reason,
    ))
    return events


def _files_are_ancillary(
    files: list[str] | None, ancillary_files: list[str] | None
) -> bool:
    """True when *files* — an already-fetched compare file list — is
    non-empty and every entry is one of the repo's configured
    *ancillary_files* (#3707, e.g. ``CHANGELOG.md``/``README.md``).

    Fails closed to ``False`` when *ancillary_files* is unset/empty (the
    feature is off), *files* is ``None`` (an unreadable compare), or *files*
    is empty — a patch-id mismatch only happens when content changed, so an
    empty touched-file list means the compare itself couldn't be trusted,
    not that nothing changed.
    """
    if not ancillary_files or not files:
        return False
    allowed = set(ancillary_files)
    return all(f in allowed for f in files)


def _fetch_compare_diff(
    gh_ops: "GhOps | None",
    repo_github: str | None,
    base_sha: str | None,
    head_sha: str | None,
    cache: dict[tuple[str, str, str], str | None] | None = None,
) -> str | None:
    """Fetch the unified diff TEXT for one ``get_compare_diff(base_sha,
    head_sha)`` compare, failing closed to ``None`` (never raising) exactly
    like :func:`_fetch_compare_files` — no *gh_ops*/*repo_github* to ask, a
    missing SHA on either side, the call raising, or it returning ``None``
    itself.

    Unlike :func:`_fetch_compare_files`, this fetches diff *text* (per-file
    hunks), not just a file-name list — :func:`_review_delta_is_ancillary_only`
    needs the text to tell "this file's content didn't change between the
    two base-relative compares" apart from "this file isn't touched by
    either compare", which a file-name list alone can't distinguish.

    *cache*, when supplied, is a plain dict keyed by ``(repo_github,
    base_sha, head_sha)`` that the caller owns and reuses across sibling
    calls within one scan — :func:`_review_delta_is_ancillary_only` and
    :func:`_review_delta_is_context_only` fetch the exact same two
    base-relative compares, so a caller that runs both back-to-back (every
    "is this approved?" surface does, per #3749) would otherwise make the
    same ``gh api compare`` round trip twice. ``None`` (the default) keeps
    this an uncached, standalone fetch.
    """
    if gh_ops is None or not repo_github or not base_sha or not head_sha:
        return None
    key = (repo_github, base_sha, head_sha)
    if cache is not None and key in cache:
        return cache[key]
    try:
        result = gh_ops.get_compare_diff(repo_github, base_sha, head_sha)
    except Exception:  # noqa: BLE001 — fail-safe: unknown diff is not "ancillary-only"
        result = None
    if cache is not None:
        cache[key] = result
    return result


_DIFF_GIT_HEADER_RE = re.compile(r"^diff --git a/(.*) b/(.*)$")


def _diff_blocks_by_path(diff_text: str | None) -> dict[str, str]:
    """Split a unified diff *diff_text* into per-file blocks, keyed by the
    file's path (the header's b-side name, which is also the a-side name for
    every #3707 ancillary path — none of them are renames).

    Walks line-by-line tracking the current ``diff --git a/... b/...``
    header, mirroring :func:`coord.review._diff_removed_content_lines`'s
    header-tracking walk — but accumulates each block's FULL text (not just
    ``-`` lines for one target path) so two diffs anchored at the same base
    can be compared block-for-block by :func:`_review_delta_is_ancillary_only`.

    Returns ``{}`` for ``None``/empty input — the empty dict composes safely
    with the caller's "does this path's block match" lookups, which all
    treat a missing key as "this diff doesn't touch that path".
    """
    if not diff_text:
        return {}
    blocks: dict[str, list[str]] = {}
    current_path: str | None = None
    for line in diff_text.splitlines():
        match = _DIFF_GIT_HEADER_RE.match(line)
        if match:
            current_path = match.group(2)
            blocks[current_path] = [line]
            continue
        if current_path is not None:
            blocks[current_path].append(line)
    return {path: "\n".join(lines) for path, lines in blocks.items()}


def _review_delta_is_ancillary_only(
    gh_ops: "GhOps | None",
    repo_github: str | None,
    ancillary_files: list[str] | None,
    base_branch: str | None,
    review_sha: str | None,
    current_sha: str | None,
    diff_cache: dict[tuple[str, str, str], str | None] | None = None,
) -> bool:
    """True when every file that changed between *review_sha* (the SHA an
    existing ``approve``d review covered) and *current_sha* (the branch's
    current head) is in the repo's configured ``ancillary_files`` list
    (#3707) — e.g. a conflict-fix rebase whose only churn is CHANGELOG.md/
    README.md entries, which a scoped re-review always rubber-stamps.

    After a conflict-fix rebase, *review_sha* is no longer an ancestor of
    *current_sha* — the two SHAs belong to different replays of the branch
    onto different base commits. GitHub's compare endpoint is ALWAYS
    three-dot (``diff(merge_base(base, head), head)``), so a direct
    ``review_sha...current_sha`` compare does not answer "what did the
    rebase itself change" — it answers "what changed since wherever these
    two histories last agreed", which can include the branch's entire
    pre-existing diff. Comparing a plain file-NAME list from that compare
    against *ancillary_files* would also be unsound even if the SHAs were
    ancestors: a real PR's `base...review_sha` file list already contains
    every file the WHOLE branch touches, not just what the rebase changed,
    so the check would fail for any branch with real source changes.

    Instead this fetches two *base_branch*-relative diffs — ``base_branch
    ...review_sha`` and ``base_branch...current_sha`` — mirroring how
    :func:`coord.github_ops.get_branch_patch_id` already anchors both of
    its own patch-id measurements at the same base ref rather than diffing
    two branch SHAs against each other. Splitting each into per-file blocks
    (:func:`_diff_blocks_by_path`) and comparing block text path-by-path
    isolates exactly what the rebase itself changed: a path whose block is
    byte-identical in both diffs did not change between *review_sha* and
    *current_sha*; a path whose block differs, or appears in only one diff,
    did. Only that changed-path set is checked against *ancillary_files*.

    Fails closed to ``False`` whenever *ancillary_files*/*base_branch* is
    unset, *gh_ops*/*repo_github*/either SHA is missing, either compare call
    raises or returns ``None``, or the changed-path set can't be shown to be
    ancillary-only. Deliberately takes its own *gh_ops*-shaped argument
    rather than reusing whatever ``gh_ops`` a caller passes to
    :func:`_backfill_branch_patch_id` — callers that want this check active
    must opt in explicitly, so a caller that only wants patch-id backfill
    (or neither) sees no behavior change.

    *diff_cache*, when supplied, is forwarded to :func:`_fetch_compare_diff`
    so a caller that also runs :func:`_review_delta_is_context_only` for the
    same *review_sha*/*current_sha* pair reuses the fetch instead of hitting
    ``gh api compare`` twice (#3749).
    """
    if not ancillary_files or not base_branch:
        return False
    review_diff = _fetch_compare_diff(gh_ops, repo_github, base_branch, review_sha, diff_cache)
    current_diff = _fetch_compare_diff(gh_ops, repo_github, base_branch, current_sha, diff_cache)
    if review_diff is None or current_diff is None:
        return False
    review_blocks = _diff_blocks_by_path(review_diff)
    current_blocks = _diff_blocks_by_path(current_diff)
    changed_paths = {
        path
        for path in set(review_blocks) | set(current_blocks)
        if review_blocks.get(path) != current_blocks.get(path)
    }
    if not changed_paths:
        # No path differs between the two base-relative diffs at all — the
        # rebase changed nothing, which #1475's patch-id check upstream of
        # this call should already have caught. Fail closed rather than
        # treat "nothing changed" as "nothing non-ancillary changed": an
        # empty set here is more likely an unreadable/empty compare than a
        # genuinely no-op rebase that patch-id somehow missed.
        return False
    return _files_are_ancillary(sorted(changed_paths), ancillary_files)


def _content_lines_only(block: str) -> list[str]:
    """Reduce *block* (one file's unified-diff text) to just its added/
    removed content lines, in order — dropping the ``diff --git``/``index``/
    ``---``/``+++``/mode/rename header region, the ``@@`` hunk markers
    themselves, and unchanged context lines.

    Tracks hunk state rather than prefix-matching every line in the block:
    everything before the first ``@@`` is header (``diff --git``, ``index``,
    the ``--- a/X`` / ``+++ b/X`` file markers, ``old mode``/``new mode``,
    ``rename from``/``rename to``), never real content, however it's
    spelled; everything at or after the first ``@@`` is hunk body, where a
    line starting with ``+``/``-`` is real added/removed content REGARDLESS
    of what follows that first character. A naive ``line.startswith("---")``
    skip would also swallow a genuinely removed line whose content happens
    to start with ``--`` (a SQL/Lua/Haskell comment, a YAML/Markdown rule,
    a shell ``--flag \\`` continuation) — this walk never makes that
    mistake, because it only treats ``---``/``+++`` as header while still in
    the header region.

    #3749: a diff's context lines shift whenever the base branch changes
    nearby — a pure rebase, a zero-conflict merge of an advanced base, an
    unrelated commit landing a few lines above the reviewed hunk — even
    though the reviewed hunk's own added/removed content is byte-identical.
    ``git patch-id`` (:func:`coord.github_ops.compute_patch_id`) hashes
    those context lines too, so this kind of mechanical churn can still
    flip the patch-id and void an approval that covers unchanged content.
    Comparing only the ``+``/``-`` lines is intentionally looser than
    patch-id, checking only that no hunk INSERTED, REMOVED, or REORDERED a
    real line — it cannot see hunk *position* (the dropped ``@@`` header
    means two identical lines deleted at different places in the same file
    compare equal), so it is not a full statement of "nothing a reviewer
    cares about changed", only of the narrower thing it actually checks.
    """
    out: list[str] = []
    in_hunk = False
    for line in block.splitlines():
        if line.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk:
            continue  # file-identity header region — never content
        if line.startswith(("+", "-")):
            out.append(line)
    return out


def _review_delta_is_context_only(
    gh_ops: "GhOps | None",
    repo_github: str | None,
    base_branch: str | None,
    review_sha: str | None,
    current_sha: str | None,
    diff_cache: dict[tuple[str, str, str], str | None] | None = None,
) -> bool:
    """True when every file that changed between *review_sha* (what an
    existing ``approve``d review covered) and *current_sha* (the branch's
    current head) changed ONLY in diff context — the reviewed hunks'
    actual added/removed lines are byte-identical, and what moved is purely
    the unchanged lines around them (#3749: a pure rebase, a zero-conflict
    base-merge, upstream churn landing near but not inside the reviewed
    diff). :func:`_review_delta_is_ancillary_only`'s patch-id carry-forward
    (via ``scan_approved_reviews``'s own #1475 comparison) already catches
    the case where context happens to be untouched too — this is the
    fallback for when the base moving shifted it, since ``git patch-id``
    hashes context lines and so cannot tell the two apart.

    Mirrors :func:`_review_delta_is_ancillary_only`'s approach of anchoring
    both compares at *base_branch* (never diffing *review_sha* against
    *current_sha* directly — after a rebase neither is an ancestor of the
    other) and splitting each into per-file blocks via
    :func:`_diff_blocks_by_path`. Unlike that function, no
    *ancillary_files* allow-list gates this — a context-only delta is safe
    to carry forward for ANY file, not just a configured ancillary set.
    *gh_ops* here is deliberately the caller's resolved ``ancillary_gh_ops``
    (never a raw, unconditionally-available ``gh_ops``) so this check is
    gated behind the SAME explicit per-call opt-in as #3707 — every one of
    this module's "is this approved?" surfaces must activate (or not
    activate) both base-relative-diff checks together, never just one: the
    merge gate and `coord/review.py`'s scoped-review dispatch answering
    this question differently permanently wedges the queue row.

    Fails closed to ``False`` when *base_branch*/*gh_ops*/*repo_github*/
    either SHA is missing, either compare call raises or returns ``None``,
    every per-file block compares byte-identical between the two diffs
    (which includes both diffs being completely empty — mirrors
    :func:`_review_delta_is_ancillary_only`'s empty-changed-path case:
    byte-identical base-relative diffs cannot produce two different
    patch-ids, so reaching this function at all with nothing differing
    means a patch-id read upstream was wrong, not that this is a genuine
    no-op the patch-id check somehow missed), a differing block yields no
    ``+``/``-`` content lines on EITHER side (a binary-file change, an
    ``old mode``/``new mode`` permission flip, or an empty-file add/delete
    — the block differs, but there is no positive evidence of what changed,
    only the absence of an observed hunk, which is not the same thing), or
    any changed path's content-only lines differ between the two diffs.

    *diff_cache*, when supplied, is forwarded to :func:`_fetch_compare_diff`
    so a caller that also runs :func:`_review_delta_is_ancillary_only` for
    the same *review_sha*/*current_sha* pair reuses that fetch instead of
    hitting ``gh api compare`` twice for the exact same compare.
    """
    if not base_branch:
        # Short-circuit, not a second safety net: `_fetch_compare_diff`
        # itself fails closed on a missing base, so this only spares the two
        # calls (and keeps the no-base case readable here).
        return False
    review_diff = _fetch_compare_diff(gh_ops, repo_github, base_branch, review_sha, diff_cache)
    current_diff = _fetch_compare_diff(gh_ops, repo_github, base_branch, current_sha, diff_cache)
    if review_diff is None or current_diff is None:
        return False
    review_blocks = _diff_blocks_by_path(review_diff)
    current_blocks = _diff_blocks_by_path(current_diff)
    any_block_differed = False
    for path in set(review_blocks) | set(current_blocks):
        before = review_blocks.get(path, "")
        after = current_blocks.get(path, "")
        if before == after:
            continue  # byte-identical block — not even a context shift
        any_block_differed = True
        before_content = _content_lines_only(before)
        after_content = _content_lines_only(after)
        if not before_content and not after_content:
            # The block differs but neither side has a `+`/`-` hunk line to
            # compare — a binary blob, a mode-only change, or an
            # empty-file add/delete. Absence of an observed content line
            # is not evidence the content is unchanged.
            return False
        if before_content != after_content:
            return False
    # Nothing differed at all: byte-identical base-relative diffs cannot
    # produce two different patch-ids, so a patch-id read upstream of this
    # call was wrong rather than this being a genuine no-op. Fail closed.
    return any_block_differed


# #1851: the reason string prefix `_entry_gate_status` returns for a CI-stale
# entry. Both the wording and the eligibility check in
# :func:`ci_revalidation_candidates` key off this constant so the two can
# never drift apart the way #1141 warns about (see `STALE_SMOKE_MARKERS`'s
# comment above for the same lesson learned the hard way for the smoke gate).
CI_STALE_PREFIX = "CI stale:"


# #4120: the reason string prefix `_entry_gate_status` returns for a PR
# whose CI genuinely reported one or more failing checks — as opposed to
# `CI_ABSENT_PREFIX` (no checks ever reported), `CI_PENDING_PREFIX` (still
# running) or `CI_STALE_PREFIX` (passed, but predates the base's current
# head). Named so a caller outside this module — `coord.board_doctor`'s
# orphan sweep, which needs to tell "every OTHER gate already read clear
# and CI is the one open question" apart from "some earlier gate (review,
# smoke, UAT) is what's blocking" — can match on it without re-deriving
# `_entry_gate_status`'s own gate ORDER itself (#2096: one question, one
# answer). This text predates the constant (`_entry_gate_status` wrote it
# as a bare literal); the constant only names what was already there.
CI_FAILED_PREFIX = "CI failed:"


def is_ci_failed_reason(reason: str | None) -> bool:
    """True when *reason* is :func:`entry_gate_status`'s plain CI-failed
    block (#4120) — a real, reported-red check, as opposed to
    :func:`is_ci_absent_reason`/:func:`is_ci_pending_reason`/the CI-stale
    shape. Every gate `_entry_gate_status` checks before CI (review, smoke,
    UAT, epic-closing-keyword, the #3886 reservation) already read clear by
    the time this text is produced — see that function's own gate order —
    so this is also the signal that CI is the ONLY thing standing between
    *entry* and :data:`PLAN_READY` right now.
    """
    return (reason or "").startswith(CI_FAILED_PREFIX)


# #1891: the reason string prefix `_entry_gate_status` (board-render time)
# and `process()`'s live `checks_pending` event (real merge-attempt time)
# BOTH use for "checks exist on GitHub but have not reported a conclusion
# yet" — as opposed to `checks_failed` (a check that DID report, and
# reported red). This is the one piece of vocabulary #1891's incident was
# missing: a CI verdict that has not arrived was indistinguishable from one
# that arrived and said no, so a drive spent its bounded merge-attempt
# budget (and then a drive-queue launch attempt) retrying a merge that only
# more real time — never another retry — could resolve.
#
# `IssueState.merge_reason` (`drive_state._merge_entry`) already falls back
# from the live plan's freshly-recomputed `reason` to the raw queue row's
# *persisted* `error` whenever the plan's own re-evaluation comes back
# empty — which is exactly what happens when `_gate_refresher`'s
# periodically-refreshed snapshot (`coord/gate_snapshot.py`) lags or gaps a
# live `coord merge` attempt's own fresher read. That makes `merge_reason`
# — not `merge_status`, which has no such fallback — the robust signal to
# key off. `coord.drive._decide_merge` and `coord.drive_queue`'s `parked`
# outcome both import :func:`is_ci_pending_reason` below so the two can
# never drift apart the way #1141 warns about.
CI_PENDING_PREFIX = "CI running:"

# #4070: a NAME-level refinement of the same "has not reported a conclusion
# yet" fact — a pending check whose own job already completed in the jobs
# API well past :data:`coord.ci_store.CI_STUCK_THRESHOLD_SECONDS` is GitHub's
# checks surface wedged, not an honest "still running", but it is STILL,
# from the gate's point of view, a check that has not reported a conclusion
# — the exact condition :func:`is_ci_pending_reason` names. See
# :func:`_ci_stuck_names` for the classification (live-merge-path only, same
# scoping :data:`CI_INFRA_PREFIX` already uses, for the same reason: it
# needs an extra `CiStore.list_jobs_for_run` call `_entry_gate_status`'s
# board-render path must never pay for).
CI_STUCK_PREFIX = "CI stuck:"


def is_ci_pending_reason(reason: str | None) -> bool:
    """True when *reason* names checks that exist but have not reported a
    conclusion yet (#1891) — as opposed to a check that ran and failed.

    The single implementation of the pending-vs-failed distinction over merge
    prose, the same posture :func:`is_stale_smoke_reason` takes for the smoke
    gate: callers whose input is a persisted ``merge_reason``/``entry.error``
    string (not a live ``CheckRun`` list) use this instead of re-deriving it.

    #4070: also matches :data:`CI_STUCK_PREFIX` — a checks/jobs desync is
    still, by definition, a check that hasn't reported a conclusion; callers
    of THIS function (`coord.drive`'s "wait, don't retry" contract,
    `coord.drive_queue`'s `parked` outcome) keep treating it exactly as they
    always treated an ordinary pending check, so distinguishing the two in
    the reason TEXT (see :func:`is_ci_stuck_reason` for a caller that wants
    that distinction) changes nothing about how either consumer behaves.
    """
    return (reason or "").startswith((CI_PENDING_PREFIX, CI_STUCK_PREFIX))


def is_ci_stuck_reason(reason: str | None) -> bool:
    """True when *reason* names a checks/jobs desync specifically (#4070) —
    a NARROWER question than :func:`is_ci_pending_reason` (every stuck
    reason is also a pending one, never the reverse). For a caller that
    wants to tell "GitHub's checks surface is wedged" apart from an honest
    "still running", e.g. to recommend a rerun instead of more waiting.
    """
    return (reason or "").startswith(CI_STUCK_PREFIX)


# #4071: at most one automatic `CiStore.rerun_job` call (#4069's single-job
# primitive) per entry's CURRENT streak of an all-stuck pending reading
# (every non-green check is a checks/jobs desync — see `_ci_stuck_names`)
# before `process()` stops auto-healing and escalates with the exact manual
# command a human should run instead. Deliberately 1, not 2+ like
# `MAX_CI_INFRA_RERUNS`: a desync is GitHub's checks surface wedged, not a
# blip that benefits from repeated retries — the SECOND stuck reading in a
# row (the rerun this budget already spent did not clear it) is itself the
# signal that this needs a human, not a third automatic attempt.
MAX_CI_STUCK_RERUNS = 1


def _ci_stuck_confirmation_token(
    entry: "QueuedMerge", target: "CheckRun"
) -> str:
    """Identifier for the specific all-stuck reading *target* represents on
    *entry*'s current commit (#4254), compared against
    :attr:`QueuedMerge.ci_stuck_pending_token` to decide whether this tick's
    reading CONFIRMS a prior one rather than being the first.

    Keyed on ``(branch_head_sha, run_id, job_id)`` rather than bare
    ``branch_head_sha`` alone: a fixture or a real entry can have an empty
    or unset ``branch_head_sha`` (``None``/``""``), which would otherwise
    collide with the field's own ``""`` "never observed" default and make
    the very first reading look pre-confirmed. ``run_id``/``job_id`` are
    always non-empty here — :func:`_ci_stuck_names` only classifies a check
    as stuck when both are present — so this token is non-empty, and
    therefore distinguishable from the default, even when the sha is not.
    """
    return f"{entry.branch_head_sha or ''}:{target.run_id}:{target.job_id}"


# #3536: floor/cap for `ci_pending_poll_interval_s`'s exponential growth.
# `CI_PENDING_POLL_BASE_S` matches the fastest fixed poll cadence #2809's own
# incident narrative already named (15s); `CI_PENDING_POLL_CAP_S` keeps a
# long-pending entry from ever waiting so long that a genuinely-resolved
# check goes unnoticed for minutes at a stretch.
CI_PENDING_POLL_BASE_S = 15.0
CI_PENDING_POLL_CAP_S = 300.0


def ci_pending_poll_interval_s(
    consecutive_pending_polls: int,
    *,
    base: float = CI_PENDING_POLL_BASE_S,
    cap: float = CI_PENDING_POLL_CAP_S,
) -> float:
    """How long a caller should wait before re-checking CI again, given how
    many CONSECUTIVE times in a row it has already observed this entry as
    ``checks_pending`` (#3536).

    Doubles *base* once per consecutive pending observation, capped at
    *cap*: ``ci_pending_poll_interval_s(0)`` is *base* itself (the very
    first pending read — no reason yet to slow down),
    ``ci_pending_poll_interval_s(1)`` is ``2 * base``, and so on, never
    exceeding *cap* once the doubling would.

    #2814's fix made every poll re-issue a real, attempt-exempt ``coord
    merge --only`` re-check for as long as an entry sits CI-pending — the
    only thing that refreshes a standalone drive's cached ``error`` (see
    :func:`coord.drive._decide_merge`'s module comment on the four
    CI-outcome siblings `is_ci_pending_reason` is one of). That is correct
    for a single entry in isolation, but #3536's incident shows it does not
    scale: several sibling entries on the same host parked on CI-pending at
    once all re-check on the SAME fixed interval, serializing through the
    host-wide merge lock and adding `gh` calls that only grow GitHub's
    secondary-limit exposure the longer CI genuinely stays pending — exactly
    when the fleet can least afford more traffic.

    This is the pure interval policy a caller tracking a per-entry pending
    streak (a persisted counter alongside the existing
    ``ci_infra_reruns``/``ci_flaky_reruns``/``ci_unreadable_reruns``) can use
    to space those re-checks out the longer CI stays pending, instead of
    polling on the same fixed cadence indefinitely. Deliberately pure (no
    clock read, no persistence, no `gh` call) so the growth policy itself is
    cheaply unit-testable independent of wherever a caller decides to track
    the streak and the wall-clock moment it last actually checked.
    """
    consecutive_pending_polls = max(0, int(consecutive_pending_polls))
    interval = base * (2.0 ** consecutive_pending_polls)
    return min(interval, cap)


# #2347: the reason string prefix for a `checks_failed` block whose failing
# check(s) are ALL the #1525 synthetic "could not read CI status"/"gh too
# old" stand-ins (`coord.ci_store.is_unreadable_check`) — the check-list
# FETCH itself failed (a transient `gh pr checks` HTTP 5xx, an auth blip,
# a rate limit), never a real CI verdict of any shape. Before this existed,
# such a failure fell all the way through to the plain "checks failed: ..."
# wording — indistinguishable from a genuine red suite — and, because
# `coord.drive_queue`'s #1891/#2182 park machinery keys off exactly
# `CI_PENDING_PREFIX`/`CI_INFRA_PREFIX` and nothing else, never got their
# "still shut, self-refreshing, no attempt spent" treatment either. The
# observed incident (see the issue): a fully green, already-mergeable PR
# sat `parked` for most of `PARK_STALE_SECONDS` behind a run of transient
# GitHub API 503s, showing a stale "CI running: ..." reason the whole time
# because nothing ever recomputed it.
#
# Distinct from BOTH siblings it could otherwise be confused with:
# `CI_PENDING_PREFIX` ("checks exist on GitHub and are genuinely still
# running") and `CI_INFRA_PREFIX` ("a check DID complete on GitHub, but said
# nothing about the code") — this one means GitHub could not even be asked
# the question. See :func:`_ci_unreadable_reason` for the classification.
CI_UNREADABLE_PREFIX = "CI unreadable:"


def is_ci_unreadable_reason(reason: str | None) -> bool:
    """True when *reason* names a `checks_failed` block whose failing
    check(s) are ALL the #1525 synthetic "could not read CI status"
    stand-in — GitHub could not be reached, not a real CI verdict (#2347).
    See :data:`CI_UNREADABLE_PREFIX`."""
    return (reason or "").startswith(CI_UNREADABLE_PREFIX)


# #1904: every CI gate predicate — `failed_checks`, `in_flight_checks`,
# `_ci_checks_are_stale` — is a filter *over* `checks`, so `checks == []`
# satisfies all three vacuously and the pre-#1904 gate fell all the way
# through to "merge". `checks == []` is genuinely ambiguous (see
# `CiStore.expects_checks`'s docstring): "no CI configured for this repo"
# (correct to merge) and "CI exists but never triggered for this PR" (a
# throttled webhook, a wedged run, a path-filtered-out workflow — wrong to
# merge) both produce it. `CI_ABSENT_PREFIX` names the second reading,
# distinctly from `CI_PENDING_PREFIX` ("checks exist, still running") and
# `CI_STALE_PREFIX` ("checks exist, green, but predate the base") — an
# operator (and `coord drive`) needs to know nothing was ever triggered, not
# that something is still in flight.
#
# #1877: `checks == []` has a THIRD reading — the PR conflicts with its
# base, so GitHub never built a merge ref to run a `pull_request`-triggered
# workflow against at all. Unlike the "never triggered" reading above, this
# one is self-healing: routing it to the #241 conflict-fix path (rather
# than blocking here) is the cure. `process()` and `_entry_gate_status`
# both consult `GhOps.check_pr_mergeable` before committing to the
# `CI_ABSENT_PREFIX` block, specifically to give this reading a chance to
# fall through first — see the `#1877` comments at each call site.
CI_ABSENT_PREFIX = "CI never ran:"


def is_ci_absent_reason(reason: str | None) -> bool:
    """True when *reason* names a PR whose CI was expected to run but never
    reported a single check (#1904) — as opposed to one that ran and failed
    (``checks_failed``), is still running (:func:`is_ci_pending_reason`), or
    ran stale (``CI_STALE_PREFIX``).

    #3254: UNLIKE its four siblings above (`is_ci_pending_reason`,
    `is_ci_infra_reason`, `is_ci_flaky_reason`, `is_ci_unreadable_reason`),
    this condition is NOT self-refreshing — no amount of waiting or
    retrying ever makes GitHub build a check suite retroactively for the
    SAME head; only a new commit re-fires the `pull_request` webhook that
    creates one. `coord.drive_queue` consumes this (via
    `IssueFacts.merge_ci_absent`) to fail fast — block without spending a
    launch attempt — rather than parking on a reading that can never
    resolve itself.
    """
    return (reason or "").startswith(CI_ABSENT_PREFIX)


# #1892: the reason string prefix for a `checks_failed` entry whose failing
# checks carry NO VERDICT ABOUT THE CODE — every one of them either never got
# a runner (cancelled at the queue timeout, zero steps) or died at "Set up
# job" (before checkout, so no repo code ran). Distinctly named from the
# plain "checks failed: ..." wording a genuine red suite produces, so
# `coord.drive`'s retry accounting and `coord.drive_queue`'s `parked` state
# (both already keying off :data:`CI_PENDING_PREFIX`/`is_ci_pending_reason`
# for the #1891 "still running" case) can extend the identical treatment to
# this one: don't spend a merge attempt / launch attempt on a failure that
# says nothing about whether the branch is any good — see
# :func:`_ci_infra_reason` for the classification and `MAX_CI_INFRA_RERUNS`
# for the auto-rerun this reason also triggers.
#
# Deliberately NOT surfaced by `_entry_gate_status` (board-render time,
# consumed by `plan()`/`/board`): classifying this needs one extra
# `gh api .../actions/runs/{id}/jobs` call per distinct failing run
# (`CiStore.list_jobs_for_run`), and `coord.gate_snapshot`'s module
# docstring states Invariant 1 — the board *read* path performs no
# third-party I/O. Only the LIVE merge path (`process()`, which already
# pays for fresh truth — see that module's docstring) computes this and
# persists it onto `QueuedMerge.error`; `coord.drive_state._merge_entry`
# prefers that raw, more-specific reading over the plan's own generic
# re-derivation when the two diverge (mirrors the NEEDS_ATTENTION recovery
# a few lines into that function).
CI_INFRA_PREFIX = "CI infra:"


def is_ci_infra_reason(reason: str | None) -> bool:
    """True when *reason* names a `checks_failed` block whose failures were
    all classified verdictless (#1892) — see :data:`CI_INFRA_PREFIX`."""
    return (reason or "").startswith(CI_INFRA_PREFIX)


def base_branch_run_jobs_are_red(jobs: "Iterable[JobRun]") -> bool:
    """True when at least one of *jobs* carries a genuine failure verdict
    about the code, for a BASE-branch (push-triggered) workflow run that
    has no PR and therefore no `CheckRun` list to match jobs against by
    name the way :func:`_ci_infra_reason` does (#4510).

    GitHub routinely reports a run's own top-level ``conclusion`` as
    ``"failure"`` even when every job it ran only ever got as far as
    ``"cancelled"`` (a runner-capacity blip, a later push superseding the
    run) — neither says anything about whether the code on that branch is
    broken. This reads the JOBS themselves rather than trusting that
    aggregate: a job whose own conclusion is ``None`` (still running),
    ``"success"``, ``"cancelled"``, ``"skipped"`` or ``"neutral"`` is not
    evidence of a real failure; mirrors `coord.ci_store.is_verdictless_job`'s
    "cancelled/no-op carries no verdict" reasoning, just applied directly
    to each job instead of one job matched to one failing `CheckRun`
    (#2096: one question — "does this carry a verdict about the code" —
    one answer, regardless of which caller is asking).

    Empty *jobs* reads as ``False`` — "nothing here says this is a real
    failure" — the same false-negative-safe default `is_verdictless_job`
    takes toward missing job data. A caller that needs "no job data" to
    mean "can't tell, so don't relax an existing red verdict" (the #4510
    baseline-red bypass does) must check for an empty list itself before
    calling this, the same way every other `list_jobs_for_run` consumer in
    this module already does.
    """
    return any(
        j.conclusion not in (None, "success", "cancelled", "skipped", "neutral")
        for j in jobs
    )


def is_ci_rerun_candidate_reason(reason: str | None) -> bool:
    """True when *reason* is a reading this module's OWN bounded in-queue
    retries have already exhausted — a verdictless :func:`is_ci_infra_
    reason` reading stuck past #1892's own rerun bound, or a plain
    terminal :func:`is_ci_failed_reason` reading — rather than anything
    about a work/test leg (#4454).

    The single implementation of "is this a CI-gate reason a fresh `gh run
    rerun --failed` might still be worth spending once more on", for
    :mod:`coord.board_doctor`'s open-PR-stall sweep
    (``_open_pr_stall_ci_rerun_row``) to reuse rather than re-deriving the
    same two-prefix disjunction locally (#2096: one question, one
    answer). Both readings name a check that is either unrelated to the
    diff (verdictless — never said anything about the code) or a plain
    terminal "checks failed" verdict — the two shapes #4454 names as this
    sweep's CI-rerun candidates (one job's failure may be unrelated to the
    diff, e.g. quadraui#1942's release-ordering failure that nothing but a
    later CI attempt could resolve; the other may be a real regression the
    diff caused — see that caller's own one-shot rerun bound).

    Matches as a SUBSTRING, never anchored to position 0. That caller's
    *reason* is never the bare :data:`CI_INFRA_PREFIX`/:data:`CI_FAILED_
    PREFIX` text :func:`is_ci_infra_reason`/:func:`is_ci_failed_reason`
    were built to classify — it is a drive-queue entry's
    ``entry.last_reason``, which `coord.drive.Driver._drive_exit_summary`
    has already wrapped as ``f"drive exited for {ident}
    (exit_code=...): {message}"``, putting the CI prefix mid-string. Same
    convention :func:`coord.drive_queue._is_merge_gate_block_reason`
    already uses for its own `CI_ABSENT_PREFIX` check, for the identical
    reason (see that function's docstring).
    """
    if not reason:
        return False
    lowered = reason.lower()
    return CI_INFRA_PREFIX.lower() in lowered or CI_FAILED_PREFIX.lower() in lowered


# #2252: the reason string prefix for a `checks_failed` entry whose failing
# check(s) carry a REAL verdict about the code — unlike `CI_INFRA_PREFIX`
# above — but have only been observed failing ONCE so far. `process()` has
# triggered exactly one scoped re-run of the failed job(s) (#2252's whole
# ask: "before a failed check consumes a drive attempt, re-run the failed
# job(s) once and re-read" — a 1-in-N flaky test reports the identical
# completed/failure verdict a genuine regression does, so the verdict alone
# can't tell them apart; a second, independent observation can) and is
# waiting on its answer.
#
# Distinctly named from the plain "checks failed: ..." wording a CONFIRMED
# failure produces (this entry's one-shot re-run budget already spent,
# still red on the second read) so `coord.drive`'s retry accounting and
# `coord.drive_queue`'s `parked` state can extend the SAME "self-refreshing,
# no attempt yet" treatment #1891/#1892 already give
# `CI_PENDING_PREFIX`/`CI_INFRA_PREFIX` to this one — see
# :func:`is_ci_flaky_reason` and `MAX_CI_FLAKY_RERUNS`.
CI_FLAKY_PREFIX = "CI re-checking:"


def is_ci_flaky_reason(reason: str | None) -> bool:
    """True when *reason* names a `checks_failed` block currently mid its
    ONE #2252 re-run to rule out a flake — see :data:`CI_FLAKY_PREFIX`."""
    return (reason or "").startswith(CI_FLAKY_PREFIX)


def is_ci_terminal_reason(reason: str | None) -> bool:
    """True when *reason* is a CONCLUDED CI verdict — a plain "checks
    failed: ..." (or similarly final) reading carrying none of the four
    self-refreshing, no-verdict-yet prefixes above (#2556).

    ``not is_ci_terminal_reason(r)`` is exactly "this reading is still
    genuinely in flight, or mid one of its own bounded self-refreshing
    windows, and answers nothing yet about whether the code is any good" —
    :func:`is_ci_pending_reason` (checks exist and are still running),
    :func:`is_ci_infra_reason` (a check completed but said nothing about the
    code, mid its own auto-rerun), :func:`is_ci_flaky_reason` (a real
    verdict, but only observed once, mid its one-shot re-run to rule out a
    flake), or :func:`is_ci_unreadable_reason` (GitHub could not even be
    asked the question). Anything else — most commonly a plain "checks
    failed: ..." with none of those prefixes — is terminal: a concluded
    result the queue can act on now, never indistinguishable from a slow or
    still-resolving one.

    The single implementation of this classification. Two call sites used to
    each spell out the identical four-way disjunction inline — a `parked`
    entry's "is this still self-refreshing?" gate in this module's own
    `process()`, and `coord.drive_queue.plan_tick`'s #2556 resume-on-
    terminal-failure branch — which is exactly the "two independent
    implementations that agree today are a split-brain waiting to happen"
    shape this repo's own review checklist warns against. Call this instead
    of re-deriving the disjunction at a new call site.
    """
    return not (
        is_ci_pending_reason(reason)
        or is_ci_infra_reason(reason)
        or is_ci_flaky_reason(reason)
        or is_ci_unreadable_reason(reason)
    )


# #3886: not a CI reason — the per-repo merge-gate reservation
# (`coord.state.get_merge_reservation`) a DIFFERENT entry in the same repo
# holds. Named the same way as its `CI_*_PREFIX` siblings above so
# `coord.drive._decide_merge` and `_effective_merge_gate_reason` can give it
# the identical attempt-exempt, self-refreshing treatment: nothing about
# retrying resolves it faster, only the holder merging/leaving the queue or
# the reservation's own TTL expiring does, so a live `coord drive` session
# must re-check it every poll without spending `--max-merge-attempts`.
MERGE_GATE_RESERVED_PREFIX = "merge gate reserved for "


def is_merge_gate_reserved_reason(reason: str | None) -> bool:
    """True when *reason* names a merge blocked behind another entry's
    per-repo merge-gate reservation — see :data:`MERGE_GATE_RESERVED_PREFIX`.

    The single implementation of this classification: callers whose input is
    a persisted `merge_reason`/`entry.error` string use this instead of
    re-deriving it, the same posture :func:`is_ci_pending_reason` takes.
    """
    return (reason or "").startswith(MERGE_GATE_RESERVED_PREFIX)


# The out-of-delta merge gate (`_out_of_delta_review_gate`) is the SAME
# self-refreshing shape as `MERGE_GATE_RESERVED_PREFIX` above: nothing about
# retrying resolves it faster than real time — only the auto-dispatched full
# review this gate triggers (`dispatch_full_review_for_out_of_delta_gate`)
# landing a verdict does — so a live `coord drive` session re-checks it every
# poll without spending `--max-merge-attempts`, exactly the treatment
# `coord.drive._decide_merge` already gives the reservation case.
# Deliberately NOT phrased "review required"/"review not approved" — either
# substring would make `coord.drive._merge_gate_kind` misclassify this as
# the ORDINARY review gate, which would then escalate to a human on first
# encounter via `_merge_gate_divergence` (this driver's cached
# `review_verdict` routinely already reads "approve" here, since that is
# exactly what the preceding scoped round recorded) instead of getting the
# self-refreshing retry treatment below.
OUT_OF_DELTA_FULL_REVIEW_PREFIX = "full-review gate: "


def is_out_of_delta_full_review_reason(reason: str | None) -> bool:
    """True when *reason* names the out-of-delta gate's block — see
    :data:`OUT_OF_DELTA_FULL_REVIEW_PREFIX`.

    The single implementation of this classification: callers whose input is
    a persisted `merge_reason`/`entry.error` string use this instead of
    re-deriving it, mirroring :func:`is_merge_gate_reserved_reason`.
    """
    return (reason or "").startswith(OUT_OF_DELTA_FULL_REVIEW_PREFIX)


def ci_rollup_all_clear(summary: Any) -> bool:
    """``True`` when a ``merge_plan`` row's ``ci_summary`` positively shows
    every check on that PR has finished and none of them failed (#2158,
    generalised by #2808).

    *summary* is the wire form of :class:`coord.ci_store.CiCheckSummary` —
    ``asdict``'d into the ``/board`` payload by ``serve_app`` — or ``None``
    (no PR, no ``ci_store``, or a gate snapshot that has not fetched this PR
    yet). Anything that is not a readable rollup, or a rollup with nothing in
    it at all, returns ``False``: callers use this as evidence AGAINST a
    persisted "CI running: ..."/"CI infra: ..."/"CI re-checking: ..."
    reading, and absence of a rollup is not evidence. ``passed > 0`` (rather
    than ``passed + failed > 0``) with ``failed == 0`` is the same "all
    green" reading :func:`_entry_gate_status` arrives at when it returns
    ``PLAN_READY``.

    #2808: originally private to :mod:`coord.drive_queue` (as
    ``_ci_rollup_all_clear``), where it recovers ``coord drive-queue``'s
    `parked` reconciliation from the exact same bug this generalises for
    :func:`coord.drive_state._merge_entry` — a fresh, empty ``reason`` from
    ``_entry_gate_status`` (``PLAN_READY``, nothing blocking) getting
    discarded in favour of a raw queue row's ``error`` string that only a
    LIVE ``coord merge`` attempt ever rewrites, and #1891's "wait, don't
    retry" contract means nothing ever runs one again while the frozen
    reading itself is what keeps the driver waiting. Moved here — the
    ``CiCheckSummary`` wire-form reader belongs beside the other CI-reason
    predicates, not duplicated per caller (the exact "two independent
    implementations that agree today are a split-brain waiting to happen"
    shape :func:`is_ci_terminal_reason` above was already written to avoid).
    """
    if not isinstance(summary, Mapping):
        return False
    try:
        passed = int(summary.get("passed") or 0)
        failed = int(summary.get("failed") or 0)
        running = int(summary.get("running") or 0)
    except (TypeError, ValueError):  # a malformed rollup is not evidence
        return False
    return running == 0 and failed == 0 and passed > 0


# ── Check-set shrinkage guard (#3263) ────────────────────────────────────────
#
# See `coord.ci_store.shrunk_check_names`'s module-level comment for the full
# incident. This is the persistence half: `QueuedMerge.ci_seen_checks_sha`/
# `ci_seen_check_names_json`, scoped to `entry.branch_head_sha`.
def _ci_seen_check_names(entry: "QueuedMerge") -> frozenset[str]:
    """The cumulative check-run name set previously observed for *entry*'s
    CURRENT ``branch_head_sha`` (#3263) — empty when nothing has been
    recorded yet for this commit (a fresh push, or the very first live CI
    read this entry has ever had; see :func:`coord.ci_store.
    shrunk_check_names`'s docstring for why that read can't be caught by
    this guard alone).

    Read-only: never mutates *entry*. Safe to call from every CI-check call
    site — the live merge path, the ``--dry-run`` preview, and
    :func:`_entry_gate_status` — so all three ask the identical question
    over the identical persisted state; only the live path
    (:func:`_ci_record_seen_check_names`) ever writes it, mirroring every
    other CI-tracking mutation in this module.
    """
    sha = entry.branch_head_sha or ""
    if not sha or entry.ci_seen_checks_sha != sha or not entry.ci_seen_check_names_json:
        return frozenset()
    try:
        names = json.loads(entry.ci_seen_check_names_json)
    except (TypeError, ValueError):
        return frozenset()
    if not isinstance(names, list):
        return frozenset()
    # #3438: filter defensively on READ too, not just at the #3438 write-side
    # fix in `_ci_record_seen_check_names` — a row already poisoned in the
    # wild (written before this fix) recovers on its very next read here,
    # rather than being stuck until someone hand-edits the DB.
    return frozenset(str(n) for n in names if not is_unreadable_check_name(str(n)))


def _ci_record_seen_check_names(entry: "QueuedMerge", checks: list[CheckRun]) -> None:
    """Persist *checks*' names onto *entry* for its CURRENT
    ``branch_head_sha`` (#3263) — the write half of the shrinkage guard.

    Only ever called from the LIVE merge path in :func:`process` — mirrors
    every other CI-tracking mutation in this module (``ci_infra_reruns``,
    ``ci_flaky_pending``, ...), which likewise only ever changes on a real
    attempt, never on a ``--dry-run`` preview or a board-render
    ``_entry_gate_status`` call (:mod:`coord.gate_snapshot`'s Invariant 1:
    the read path performs no mutation either).

    Resets to exactly *checks*' own names — discarding any prior commit's
    tracking — when ``branch_head_sha`` has changed since the last recorded
    read; otherwise unions with whatever was already recorded, so a name
    that disappears for more than one consecutive tick keeps being flagged
    rather than being silently dropped from the record the moment it first
    vanishes.

    #3438: the #1525 synthetic "could not read CI status" stand-in
    (:func:`coord.ci_store.is_unreadable_check`) is excluded from
    *current_names* on BOTH branches. That stand-in only ever appears in a
    read where the real checks could not be fetched at all; memoizing its
    name would poison this entry permanently, because the only read that
    could ever re-supply it (another failed fetch) would simultaneously
    fail to report every real check name too, which the #3263 guard would
    also reject as shrinkage — a closed loop with no exit. Filtering here,
    at the point of record, means it never enters
    ``ci_seen_check_names_json`` in the first place, on either branch.

    #4277: filtered by name alone (:func:`coord.ci_store.
    is_unreadable_check_name`), not the stricter conclusion-gated
    :func:`coord.ci_store.is_unreadable_check` — an unexpanded matrix
    placeholder (``"linux smoke (${{ matrix.name }})"``) is a REAL, live
    GitHub check-run while queued, with a real in-progress conclusion, not
    the #1525 stand-in's synthetic ``"unknown"``. It still must never be
    memoized: the placeholder name is permanently replaced by the expanded
    ``matrix.*`` name(s) once the matrix runs, so a literal-string seen-set
    entry for it can never be "re-observed", which would wait forever for
    exactly the reason #1525's stand-in would.
    """
    sha = entry.branch_head_sha or ""
    current_names = {c.name for c in checks if not is_unreadable_check_name(c.name)}
    if entry.ci_seen_checks_sha != sha:
        entry.ci_seen_checks_sha = sha
        entry.ci_seen_check_names_json = json.dumps(sorted(current_names))
        return
    seen = set(_ci_seen_check_names(entry))
    entry.ci_seen_check_names_json = json.dumps(sorted(seen | current_names))


def _ci_check_shrinkage_message(missing: "Iterable[str]") -> str:
    """The shared #3263 message for a read that dropped a previously-observed
    check name.

    Reuses :data:`CI_PENDING_PREFIX` — not a new prefix — so
    :mod:`coord.drive_queue`'s "self-refreshing, no attempt spent" park
    handling (keyed on :func:`is_ci_pending_reason`) extends to this reading
    for free: a read that just lost track of a check it already knew about
    answers exactly as little as one that is genuinely still running, and
    should be waited out the same way, not treated as a resolved verdict of
    any kind.
    """
    names = ", ".join(sorted(missing))
    return (
        f"{CI_PENDING_PREFIX} check(s) {names} were previously observed for "
        "this commit but are missing from the latest read — likely a "
        "partial CI re-run still registering (#3263); treating the read as "
        "incomplete rather than resolved"
    )


# #1892: auto-reruns `process()` will trigger for a single entry's verdictless
# CI failure (via `CiStore.rerun_for_pr`) before giving up and parking it for
# a human instead of the queue's own #1891 machinery. A workflow genuinely
# broken at the "Set up job" level — a bad `uses:` ref, a deleted action —
# would otherwise loop this forever; two tries is enough to ride out a queue-
# timeout blip or a transient "Service Unavailable" without masking a
# standing breakage.
MAX_CI_INFRA_RERUNS = 2

# #2197: originally the same shape as MAX_CI_INFRA_RERUNS above, but for a
# PASSING check recorded against a base that has since moved
# (:data:`CI_STALE_PREFIX`, #1851's staleness signal) rather than a failure.
#
# #3266: `process()` no longer spends this budget — a same-run
# `CiStore.rerun_for_pr` replays the SAME event payload against the SAME
# base the stale checks already used, so it can never answer a "has the base
# moved" question, on a busy tick or a quiet one. Unlike the sibling
# `ci_infra_reruns`/`ci_flaky_reruns` triggers, where "run the identical
# thing again and see" genuinely is the remedy, staleness has no re-run
# remedy at all; `process()` now parks on the FIRST stale reading (see the
# `_ci_checks_are_stale` block in `process()` and `ci_stale_reason`'s
# rebase-and-push wording). `coord.commands.drive_queue
# ._run_auto_revalidate_checks_stale` — the unattended periodic call site
# (#2535) that shared this exact broken primitive from a second, independent
# call site — was fixed identically in the same change (#3266): it no
# longer fires a rerun either, and no longer reads or writes this budget at
# all. Kept defined — rather than deleted — because `QueuedMerge.
# ci_stale_reruns` still exists for rows written before this fix (see its
# own comment) and because `coord.commands.merge._apply_ci_revalidation`
# (the opt-in ``--revalidate`` CLI arm) still references it in its own
# docstring. #3276 closed the gap #3266 left open there: that caller now
# reports the rebase remedy for a staleness-only candidate instead of
# calling `rerun_for_pr` for it either — the third and last of this
# primitive's call sites, so nothing left in this module calls `rerun_for_pr`
# for a condition it can never clear.
MAX_CI_STALE_RERUNS = 2

# #2252: at most one auto-rerun per failure streak before a genuinely-
# verdicted (non-infra) `checks_failed` spends the drive attempt exactly as
# it does today. "One re-run, not a retry loop" is the issue's own bound:
# two independent observations (the original run and this one re-run) is
# enough to tell "broken" from "flaky" without starting to mask code that is
# genuinely, repeatedly broken — a higher cap here would blur back into the
# thing #1892's own cap already guards against for the verdictless case.
MAX_CI_FLAKY_RERUNS = 1

# #3809: once `MAX_CI_FLAKY_RERUNS` is spent, #2252's own fall-through treats
# "still red" as "confirmed real" unconditionally — right for a genuine
# regression (same test fails every run), wrong for an environment-flaky
# suite whose failing subset *shifts* between runs. `checks_failed` from a
# shifted read sends #2510's ci-fix dispatch after a test that was never
# broken (the refund-loop pathology #3745/#3760 describe), so a shifted
# read is granted its own small, SEPARATE rerun allowance — tracked inside
# `ci_flaky_pending`'s own JSON (`"shift_reruns"`), never in
# `ci_flaky_reruns` itself, so the "one rerun per failure streak" bound
# #2252 documents above stays exactly what it always was for the
# deterministic case. Bounded (not unbounded) because a required gate that
# is *itself* chronically flaky must eventually escalate (C4, #3760's
# sibling action) rather than rerun forever; this action only owns "don't
# loop a doomed fix leg", not "never ask a human".
MAX_CI_FLAKY_SHIFT_RERUNS = 2

# #2347: bounded count of consecutive LIVE `process()` attempts that have
# observed a bare check-list FETCH failure for a single entry — mirrors
# `MAX_CI_INFRA_RERUNS`'s shape (same cap: a queue-timeout-shaped GitHub
# blip clears in a couple of ticks, not ten). Unlike `MAX_CI_INFRA_RERUNS`
# there is no remedy action to spend this budget on — `CiStore.rerun_for_pr`
# reruns a CI *workflow*, and nothing about a transport failure reading
# GitHub is fixed by re-running one — so reaching the cap does not fall back
# to the generic "checks failed" wording the way #1892's own cap does (that
# collapse back into a plain CI verdict is exactly what #2347 exists to
# stop). It only escalates the WORDING from "retrying automatically" to
# "this has been failing for a while, worth a human glance" — the entry
# stays a bare, no-attempt-spent wait either side of the cap, because there
# is genuinely nothing else `coord merge`/`coord drive` can do about it but
# wait for GitHub to answer again.
MAX_CI_UNREADABLE_RERUNS = 2


def _ci_unreadable_reason(failed: "list[CheckRun]") -> str | None:
    """The :data:`CI_UNREADABLE_PREFIX` reason when EVERY check in *failed*
    is the #1525 synthetic "could not read CI status" stand-in (#2347),
    else ``None``.

    Unlike :func:`_ci_infra_reason`, this needs no extra `CiStore` call —
    :func:`coord.ci_store.is_unreadable_check` reads straight off the
    `CheckRun` objects `list_checks_for_pr` already returned. That means
    (unlike the #1892 infra classifier, deliberately confined to the live
    merge path — see that function's docstring) BOTH `_entry_gate_status`
    (the board/plan *read* path, `coord.gate_snapshot`'s Invariant 1: no
    third-party I/O) and `process()` (the live merge path) can call this
    directly with identical results, so the board's own fresh reading and a
    live `coord merge` attempt's reading never disagree about whether this
    is "GitHub unreachable" — no raw-row reason recovery needed the way
    #1892/#2252 require for `coord.drive_state`/`coord.drive_queue`.
    """
    if not failed:
        return None
    if not all(is_unreadable_check(c) for c in failed):
        return None
    summary = ", ".join(f"{c.name} ({c.conclusion})" for c in failed)
    return (
        f"{CI_UNREADABLE_PREFIX} {summary} — GitHub could not be reached to "
        "read CI status; this is not a CI result"
    )


# #2380: a bare check-list FETCH failure (`_ci_unreadable_reason`, above) has
# TWO readings, exactly like `checks == []` already does (#1877): "GitHub is
# genuinely unreachable right now" (real, self-healing — keep retrying), and
# "this PR is DIRTY/CONFLICTING against its base, so GitHub can never build a
# merge ref for it and `gh pr checks` has nothing to read" (definitive,
# self-*never*-healing — no amount of retrying a CI read produces CI that
# will never run). The two are indistinguishable from the check list alone;
# GitHub's own `mergeable` field is the one thing that tells them apart, and
# — unlike CI — it is always computable, conflict or not.
def _pr_reports_conflicting(gh_ops, repo: str | None, number: int | None) -> bool:
    """True only when GitHub's live ``mergeable`` field reads ``CONFLICTING``
    for PR *number* — definitive, readable evidence a CI-unreadable park can
    never resolve on its own (#2380).

    Duck-typed the same way the sibling #1877 checks-absent conflict probe
    (a few lines above each of this function's call sites) already is:
    ``gh_ops`` on the board/plan read path may be a :class:`~coord.gate_
    snapshot.GateSnapshot` with no ``check_pr_mergeable`` at all (#1336
    Invariant 1 — no third-party I/O there), and any of "no probe available",
    "the probe raised", or a ``True``/``None`` verdict (cleanly mergeable, or
    GitHub still computing it) must read as "not confirmed conflicting" —
    never as false evidence of one. This is intentionally narrower than the
    design's "``mergeable == CONFLICTING`` or ``mergeStateStatus == DIRTY``"
    framing: :func:`coord.github_ops.check_pr_mergeable` already reads GitHub's
    ``mergeable`` field, which is exactly ``CONFLICTING`` whenever
    ``mergeStateStatus`` would read ``DIRTY`` — one probe call, same
    readable-and-definitive signal either way.

    #3359: "GitHub still computing it" used to mean a single ``UNKNOWN``
    read gave up instantly, every tick, forever — GitHub only computes
    ``mergeable`` when something reads it, and a probe that reads once and
    stops never lets that computation land. :func:`coord.github_ops.
    check_pr_mergeable` now re-polls internally on ``UNKNOWN`` (bounded,
    same shape as :func:`sweep_sibling_conflicts`'s #2246 retry), so this
    function's own single call already carries that chance — a ``None``
    reaching here means the retry budget was genuinely exhausted, not that
    nobody asked twice.
    """
    probe = getattr(gh_ops, "check_pr_mergeable", None)
    if probe is None or not repo or number is None:
        return False
    try:
        return probe(repo, number) is False
    except Exception:  # noqa: BLE001 — inconclusive, not a confirmed conflict
        return False


def _ci_infra_reason(
    ci: "CiStore", repo: str, number: int, failed: "list[CheckRun]"
) -> str | None:
    """The :data:`CI_INFRA_PREFIX` reason when EVERY check in *failed* is
    verdictless (#1892), else ``None``.

    Issues at most one :meth:`CiStore.list_jobs_for_run` call per distinct
    ``run_id`` among *failed* — never when *failed* is empty (the all-green
    or still-pending path), matching the "only on the failure path" scoping
    this feature was built to. ``getattr(ci, "list_jobs_for_run", None)``
    mirrors the same fail-closed-toward-"no answer" pattern
    ``_ci_checks_are_stale``/``_ci_expects_checks`` already use for a
    ``CiStore`` stand-in that predates a capability (a duck-typed test stub,
    or :class:`coord.gate_snapshot.GateSnapshot` — which deliberately does
    NOT implement this, per Invariant 1 above) — such a store just never
    produces this classification, falling back to the plain "checks failed"
    wording exactly like #1892 didn't exist for it.
    """
    if not failed:
        return None
    list_jobs = getattr(ci, "list_jobs_for_run", None)
    if list_jobs is None:
        return None
    run_ids = sorted({c.run_id for c in failed if c.run_id})
    jobs_by_run: dict[str, dict[str, JobRun]] = {}
    for run_id in run_ids:
        try:
            jobs = list_jobs(repo, run_id)
        except Exception:  # noqa: BLE001 — classification-only, never raises upward
            jobs = []
        jobs_by_run[run_id] = {j.name: j for j in (jobs or [])}
    all_verdictless = all(
        is_verdictless_job(c, jobs_by_run.get(c.run_id, {}).get(c.name))
        for c in failed
    )
    if not all_verdictless:
        return None
    summary = ", ".join(f"{c.name} ({c.conclusion})" for c in failed)
    return (
        f"{CI_INFRA_PREFIX} {summary} — no verdict about the code (never "
        "assigned a runner, or died before checkout)"
    )


def ci_infra_reason(
    ci: "CiStore", repo: str, number: int, failed: "list[CheckRun]"
) -> str | None:
    """Public seam onto :func:`_ci_infra_reason` (#4120), for callers outside
    this module that need the SAME verdictless-failure classification
    :func:`process` already pays for on its own live attempt.

    ``coord.board_doctor``'s orphan sweep (:func:`_confirm_merge_pending_stuck`)
    is the one caller: a row stuck on :func:`is_ci_failed_reason` is not
    automatically retried by a live drive the ordinary way (that drive may
    have already exited — #4120's whole premise), so without this the
    #1892 auto-rerun a live `process()` call would have applied never gets
    a chance to run at all. Reusing this classifier rather than a second
    one keeps "is this CI failure verdictless" a single question
    (#2096) — the sweep still only ACTS on the answer by handing the row to
    `process()` itself (via the same `merge` action every other confirmed
    merge-queue cause already uses), never by declaring success here.
    """
    return _ci_infra_reason(ci, repo, number, failed)


def _ci_stuck_names(
    ci: "CiStore", repo: str, number: int, pending: "list[CheckRun]"
) -> frozenset[str]:
    """Names within *pending* (already filtered via :func:`in_flight_checks`)
    whose own job has already completed in the jobs API — a checks/jobs
    desync (#4070), not an honest "still running".

    Mirrors :func:`_ci_infra_reason`'s shape — at most one
    :meth:`CiStore.list_jobs_for_run` call per distinct ``run_id`` among
    *pending*, never when *pending* is empty — but matches check to job by
    JOB ID (``CheckRun.job_id``, parsed from the check's own details URL by
    the backend) rather than by name: an in-flight check's link already
    points at the specific job, unlike a completed check's link (which has
    collapsed back to the bare run URL by the time :func:`_ci_infra_reason`
    looks at it, which is why THAT matcher keys on name instead).

    ``getattr(ci, "list_jobs_for_run", None)`` mirrors ``_ci_infra_reason``'s
    own fail-closed-toward-"no answer" posture: a ``CiStore`` stand-in that
    predates this capability (a duck-typed test stub, or
    :class:`coord.gate_snapshot.GateSnapshot`) simply never produces this
    classification — every pending check keeps reading as ordinary
    :data:`CI_PENDING_PREFIX`, exactly as it did before #4070. Deliberately
    never called from :func:`_entry_gate_status` (the board-render path) for
    the same reason :func:`_ci_infra_reason` isn't either — see that
    function's call sites' comments.
    """
    if not pending:
        return frozenset()
    list_jobs = getattr(ci, "list_jobs_for_run", None)
    if list_jobs is None:
        return frozenset()
    run_ids = sorted({c.run_id for c in pending if c.run_id and c.job_id})
    jobs_by_run: dict[str, dict[str, JobRun]] = {}
    for run_id in run_ids:
        try:
            jobs = list_jobs(repo, run_id)
        except Exception:  # noqa: BLE001 — classification-only, never raises upward
            jobs = []
        jobs_by_run[run_id] = {j.job_id: j for j in (jobs or []) if j.job_id}
    now = time.time()
    return frozenset(
        c.name
        for c in pending
        if c.job_id
        and is_checks_jobs_desync(c, jobs_by_run.get(c.run_id, {}).get(c.job_id), now=now)
    )


def _ci_expects_checks(
    ci_store: "CiStore", repo_github: str | None, pr_number: int | None
) -> bool:
    """True when *ci_store* believes *repo_github*#*pr_number* should have
    reported at least one check (#1904) — i.e. an empty
    ``list_checks_for_pr`` result is suspicious, not a legitimate "no CI
    here" reading. Callers only consult this once ``list_checks_for_pr`` has
    already come back empty.

    ``getattr(..., None)`` mirrors `_ci_checks_are_stale`'s own fail-closed
    posture toward a ``CiStore``/``GhOps`` stand-in that predates a
    capability (see that function's ``get_branch_commit_timestamp`` probe):
    a store that hasn't been taught to answer this question yet reads as
    "checks were expected" rather than silently reopening the #1904 hole for
    any backend or test double this code doesn't already know about.
    :class:`coord.ci_store.NoOpCi` and :class:`coord.ci_github.GitHubCi`
    both implement this explicitly; so does
    :class:`coord.gate_snapshot.GateSnapshot`.
    """
    probe = getattr(ci_store, "expects_checks", None)
    if probe is None:
        return True
    try:
        return bool(probe(repo_github, pr_number))
    except Exception:  # noqa: BLE001 — fail closed: an erroring probe still means "assume expected"
        return True


def _base_commit_time(
    gh_ops: "GhOps | None",
    repo_github: str | None,
    target_branch: str | None,
) -> float | None:
    """*target_branch*'s current tip commit timestamp, or ``None`` when it
    cannot be read (#1826).

    The single place the base anchor is fetched, so :func:`_ci_checks_are_stale`
    (the predicate) and :func:`ci_staleness_note` (the #1479-parity wording)
    can never disagree about what "the current base" means. ``None`` covers
    every unreadable case uniformly — no *gh_ops*, no *target_branch*, a
    *gh_ops* stand-in with no ``get_branch_commit_timestamp`` (e.g.
    :class:`coord.gate_snapshot.GateSnapshot`, which deliberately doesn't
    cache it), or a live lookup that raises or returns ``None`` — and each
    caller decides for itself which way to lean on it.
    """
    if gh_ops is None or not repo_github or not target_branch:
        return None
    getter = getattr(gh_ops, "get_branch_commit_timestamp", None)
    if getter is None:
        return None
    try:
        return getter(repo_github, target_branch)
    except Exception:  # noqa: BLE001 — unreadable, never a raise out of a gate
        return None


def _ci_stale_base_move_spared(
    checks: "list[CheckRun]",
    gh_ops: "GhOps | None",
    repo_github: str | None,
    target_branch: str | None,
    entry: "QueuedMerge | None",
) -> bool:
    """True when a CI result the timestamp check already calls stale is
    nonetheless spared because the base move it predates is provably
    unrelated to the branch (#4518) — judged against CI's OWN anchors,
    never borrowed from the Test verdict's ``spared_reason`` the way
    :func:`_ci_checks_are_stale` tries first.

    A CI check carries no recorded SHA, only its own ``started_at``, so
    there is no ``test_base_sha`` to hand :func:`_base_move_spared`
    directly. This resolves the historical stand-in instead: the oldest
    passing/failing check's ``started_at`` names the moment CI actually ran,
    so :func:`coord.github_ops.get_branch_sha_as_of` (duck-typed, like
    every other optional ``gh_ops`` capability here) resolves what
    *target_branch* looked like at that moment — the SHA that moment's base
    move is measured FROM. The current base tip and the branch's own
    current head (*entry*'s cached ``target_branch_head_sha`` /
    ``branch_head_sha``, falling back to a live ``get_branch_sha`` lookup
    when either is unset) complete the same three-argument shape
    :func:`_base_move_spared` already takes for a recorded test verdict.

    Fails closed to ``False`` (i.e. "not spared, stays stale") whenever any
    anchor is missing: no *entry*, a check missing ``started_at``, no
    ``get_branch_sha_as_of`` capability, an unresolvable historical SHA, or
    an unreadable current SHA. Also ``False`` when the resolved historical
    SHA already equals the current base tip: the timestamp check (run
    first, by the caller) already disagrees with that — it only reaches
    this function when it calls the oldest check stale, i.e. it believes
    the base tip landed after CI started. Taking the historical-SHA
    lookup's equality as "nothing really moved" would pick the permissive
    reading of two conflicting signals, which a gate must not do (#2096);
    this disjoint-files escape hatch only fires on a genuine, confirmed
    base move, never to paper over that disagreement. It is also outside
    this issue's own scope, whose replay lists "base tip unchanged since
    the oldest check" legs separately from the 41 it sets out to spare.
    """
    if entry is None or gh_ops is None or not repo_github or not target_branch:
        return False
    started = [c.started_at for c in checks]
    if not started or any(s is None for s in started):
        return False
    oldest_started = min(started)
    get_sha_as_of = getattr(gh_ops, "get_branch_sha_as_of", None)
    if get_sha_as_of is None:
        return False
    try:
        historical_base_sha = get_sha_as_of(repo_github, target_branch, oldest_started)
    except Exception:  # noqa: BLE001 — fail closed: unresolvable anchor stays stale
        historical_base_sha = None
    if not historical_base_sha:
        return False
    current_base_sha = getattr(entry, "target_branch_head_sha", None)
    if current_base_sha is None:
        get_sha = getattr(gh_ops, "get_branch_sha", None)
        if get_sha is not None:
            try:
                current_base_sha = get_sha(repo_github, target_branch)
            except Exception:  # noqa: BLE001 — fail closed: unreadable tip stays stale
                current_base_sha = None
    if not current_base_sha:
        return False
    if historical_base_sha == current_base_sha:
        # The timestamp check already called this stale, i.e. it believes
        # the base tip moved after CI started; this lookup instead finds
        # the same tip already in place at that moment. Two anchors
        # disagree — fail closed rather than pick the permissive reading.
        return False
    head_sha = getattr(entry, "branch_head_sha", None)
    if head_sha is None:
        get_sha = getattr(gh_ops, "get_branch_sha", None)
        entry_branch = getattr(entry, "branch", None)
        if get_sha is not None and entry_branch:
            try:
                head_sha = get_sha(repo_github, entry_branch)
            except Exception:  # noqa: BLE001 — fail closed: unreadable head stays stale
                head_sha = None
    spared, _reason = _base_move_spared(
        gh_ops, repo_github, historical_base_sha, current_base_sha, head_sha,
    )
    return spared


def _ci_checks_are_stale(
    checks: "list[CheckRun]",
    gh_ops: "GhOps | None",
    repo_github: str | None,
    target_branch: str | None,
    smoke: "SmokeVerdictStatus | None",
    *,
    fail_closed: bool = True,
    entry: "QueuedMerge | None" = None,
) -> bool:
    """True when *checks* are stale relative to *target_branch*'s current
    base (#1851).

    Originally written for the caller's all-PASSING remainder (no
    failed/in-flight entries) — the ``checks_stale`` path below. #1986 reuses
    it unchanged for the FAILED remainder too: the underlying comparison
    (``started_at`` vs. the base's current commit time, via
    :func:`coord.ci_store.checks_are_stale`) never reads ``conclusion``, so
    "did this run see the base's current tip?" has exactly one answer
    regardless of which way the run concluded (#2096: one question, one
    answer). A stale FAILING check still blocks the merge either way — this
    only changes whether the refusal names the staleness, never the
    pass/fail verdict itself.

    GitHub does not re-run ``pull_request`` workflows on a base-only move
    (only on head ``synchronize``), so a green check can silently outlive the
    base commit it actually validated. See ``coord/ci_store.py``'s module
    docstring and :func:`coord.ci_store.checks_are_stale` for the full
    rationale; this function supplies the two pieces that predicate needs and
    can't fetch for itself — the base's current commit timestamp, and (#1847
    reuse) whether the base move can be dismissed without even reading one.

    *smoke*, when given, is the :class:`SmokeVerdictStatus` this same gate
    pass already computed for the entry's local Test verdict (evaluated only
    when the smoke gate applies). Its ``spared_reason`` is set exactly when a
    moved base was proven inert (#1738), the branch's own diff was proven
    inert (#1778), or the two diffs are file-disjoint (#1847) — any one of
    which spares the local verdict for the *same* base move, and the same
    reasoning spares the CI result: "the two checks answer the same question
    about different evidence" (#1851). When *smoke* is ``None`` or carries no
    ``spared_reason`` (smoke gate not required/evaluated for this entry, or
    the base move wasn't spared), this falls back to a pure timestamp
    comparison — the only evidence available without an anchor.

    #4518: that ``spared_reason`` borrow only fires when the Test verdict's
    OWN base move happened to get evaluated (and happened to come back
    spared) — the common sequencing where CI starts, the base moves, and
    Test then passes on the NEW base leaves ``smoke.spared_reason`` unset
    (the base never moved relative to what Test just recorded), even though
    the exact same #1738/#1778/#1847 reasoning, asked directly about CI's
    own anchors, would usually still spare it. Once the timestamp comparison
    below says stale, :func:`_ci_stale_base_move_spared` tries that directly
    — on *entry*'s own cached SHAs where available, one historical-SHA
    resolve plus at most two file compares otherwise — before this accepts
    the timestamp verdict as final. Only reached on the already-stale path,
    never the common fresh case.

    Fails closed (returns ``True``) whenever the base anchor itself can't be
    read — see :func:`_base_commit_time` for the cases. That is the right
    lean for a *gate*: a false "fresh" merges untested code, a false "stale"
    only costs a re-run (:func:`coord.ci_store.checks_are_stale` documents the
    same bias). ``fail_closed=False`` inverts it for the one caller that is
    not a gate — the ``--force-merge`` waiver notice (#1826,
    :func:`ci_stale_waiver_message`), which is pure advisory prose printed
    beside a merge that is happening either way. There, an unreadable anchor
    must not manufacture a "stale CI is being waived" warning about a PR
    whose checks may well be current; only positive evidence of staleness is
    worth saying out loud. The flag governs *only* that unreadable-anchor
    arm — the comparison itself is still
    :func:`coord.ci_store.checks_are_stale`, never a second notion of stale.
    """
    if not checks:
        return False
    if smoke is not None and smoke.spared_reason is not None:
        return False
    base_commit_time = _base_commit_time(gh_ops, repo_github, target_branch)
    if base_commit_time is None:
        return fail_closed
    if not checks_are_stale(checks, base_commit_time):
        return False
    if _ci_stale_base_move_spared(checks, gh_ops, repo_github, target_branch, entry):
        return False
    return True


def _stale_stamp(ts: float | None) -> str:
    """UTC ``YYYY-MM-DDTHH:MM:SSZ`` for *ts*, or ``"unknown"`` (#1826).

    The CI analogue of :func:`_short_sha` — the anchor a CI result carries is
    a run timestamp, not a SHA (GitHub attaches `pull_request` checks to the
    PR's *merge ref*, whose base parent costs another round trip to resolve),
    so the staleness prose names times where the Test verdict's names commits.
    """
    if ts is None:
        return "unknown"
    try:
        return (
            datetime.fromtimestamp(float(ts), tz=timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        )
    except (TypeError, ValueError, OSError, OverflowError):
        return "unknown"


def ci_staleness_note(
    checks: "list[CheckRun]",
    gh_ops: "GhOps | None",
    repo_github: str | None,
    target_branch: str | None,
) -> str:
    """The ``(ran against ... , ... now ...)`` clause for a CI-stale refusal
    (#1826), or ``""`` when the anchors can't be named.

    #1826's acceptance asks that stale CI be reported "in wording that matches
    #1479's Test-verdict staleness". #1479 prints *recorded against base X,
    base is now Y* (see :func:`coord.gates.format_report`); this is the same
    sentence with the anchors CI actually has — the oldest passing check's
    start time, and the base branch's current tip commit time.

    Costs one extra ``get_branch_commit_timestamp`` round trip, and is called
    **only** on the already-blocked stale path — never in the common,
    checks-are-fresh case, which is #1826's explicit "must not add latency to
    the common case" criterion.
    """
    base_commit_time = _base_commit_time(gh_ops, repo_github, target_branch)
    if base_commit_time is None:
        return ""
    started = [c.started_at for c in checks if c.started_at is not None]
    if not started or len(started) != len(checks):
        # A check with no `started_at` is exactly what makes
        # `checks_are_stale` fail closed; there is no honest anchor to print
        # for it, so print none rather than a partial one.
        return ""
    branch = target_branch or "base"
    return (
        f" (ran against {branch} as of {_stale_stamp(min(started))}, "
        f"{branch} now {_stale_stamp(base_commit_time)})"
    )


def ci_stale_reason(
    checks: "list[CheckRun]",
    gh_ops: "GhOps | None",
    repo_github: str | None,
    target_branch: str | None,
) -> str:
    """The single rendering of a CI-stale refusal (#1826).

    ``_entry_gate_status`` (board/plan render), the dry-run preview, and
    ``process()`` (the live merge attempt) all call this, so none of the
    three can ever print different prose for the same condition — the #1141
    lesson :data:`CI_STALE_PREFIX` already encodes for the machine-readable
    half, applied to the human half too.

    #3266: the remedy used to be ``coord merge --revalidate``, whose CI arm
    is :meth:`coord.ci_store.CiStore.rerun_for_pr` — a same-run ``gh run
    rerun`` that replays the SAME event payload against the SAME base the
    stale checks already used. A staleness reading is *defined* by the base
    having moved, so that replay cannot, even in principle, produce a check
    against the new base; recommending it here was pointing an operator at a
    guaranteed no-op. The only thing that actually re-tests against the
    current base is a rebase (``git push --force-with-lease`` after
    rebasing onto *target_branch*) — that's what this now says.
    """
    note = ci_staleness_note(checks, gh_ops, repo_github, target_branch)
    branch = target_branch or "the target branch"
    return (
        f"{CI_STALE_PREFIX} checks predate the current base{note} — rebase "
        f"onto {branch} and push (`git push --force-with-lease`); a CI "
        "re-run against the same base cannot see a moved base"
    )


def checks_failed_stale_suffix(
    failed: "list[CheckRun]",
    gh_ops: "GhOps | None",
    repo_github: str | None,
    target_branch: str | None,
) -> str:
    """Clause appended to a ``checks failed: ...`` refusal when the failing
    run(s) predate *target_branch*'s current base (#1986).

    Hit while merging #1895: a `windows` check was red for `ModuleNotFoundError:
    No module named 'fcntl'` — a bug #1156 had already fixed on `main` 33
    commits before this branch's base. The gate reported it as a bare,
    current-looking failure, inviting either pointless debugging of a defect
    that no longer exists, or a `--force-merge` reasoned on "it's probably
    just flaky" — neither of which an operator should have to guess at when
    the gate already has the evidence.

    #1851/:func:`ci_stale_reason` already answers "did this run see the
    base's current tip?" for a stale PASSING check; this is the exact same
    question for a FAILING one, so it reuses :func:`ci_staleness_note` for
    the anchor wording rather than inventing a second rendering of "predates
    the base" (#2096: one question, one answer). Callers decide staleness
    first via :func:`_ci_checks_are_stale` — this never makes that call
    itself, only renders the clause once asked to.

    Returns ``""`` when the anchors can't be read — the same unreadable case
    :func:`ci_staleness_note` itself falls back on — so the caller's plain
    ``checks failed: ...`` message prints unchanged rather than asserting
    staleness evidence this can't actually produce. Either way the refusal
    still BLOCKS: this only ever adds provenance to an existing block, never
    removes or downgrades it.
    """
    note = ci_staleness_note(failed, gh_ops, repo_github, target_branch)
    if not note:
        return ""
    branch = target_branch or "the target branch"
    return (
        " — but that run predates the current base" + note + " — rebase "
        f"onto {branch} and push (`git push --force-with-lease`) and let CI "
        "re-run before trusting this result; a CI re-run against the same "
        "base cannot see a moved base"
    )


# #1826: `--force-merge` still overrides the CI gate, but the override must
# never be SILENT — the same posture `epic_closing_keyword_in_commit_forced`
# already takes for the #1318 gate. A waived stale-CI merge is precisely the
# 2026-08-04 incident's shape done deliberately, so the audit trail has to
# record that it was waived rather than leaving "merged, no CI event" to be
# misread as "merged, CI was green".
CI_STALE_WAIVED_PREFIX = "CI stale WAIVED:"


def ci_stale_waiver_message(
    entry: "QueuedMerge",
    ci_store: "CiStore | None",
    gh_ops: "GhOps | None",
    smoke: "SmokeVerdictStatus | None" = None,
) -> str | None:
    """Advisory message for a ``--force-merge`` that is waiving STALE CI
    (#1826), or ``None`` when there is nothing to warn about.

    Best-effort by construction: this runs on a merge that is going to happen
    regardless, so every unreadable input (no PR yet, GitHub unreachable, a
    ``CiStore``/``GhOps`` stand-in that can't answer) returns ``None`` rather
    than raising or guessing. Reuses :func:`_ci_checks_are_stale` — with
    ``fail_closed=False``, since a warning invented from an unreadable anchor
    is noise, not safety — so there is exactly one notion of "stale CI" in the
    merge lane, per #1826's own "two independent notions is how these diverge".

    Deliberately silent for failed/in-flight checks: ``--force-merge``
    overriding a RED or still-running suite is the pre-existing #240 override
    and already has its own semantics; this names the one condition that used
    to be invisible.

    Costs one check-list read plus a base-timestamp read — paid *only* under
    ``--force-merge``, a rare, deliberate, human-initiated act, and never on
    the ordinary gated path #1826 requires to stay latency-free.
    """
    if ci_store is None or not getattr(ci_store, "is_available", False):
        return None
    if not entry.pr_number:
        return None
    try:
        checks = ci_store.list_checks_for_pr(entry.repo_github, entry.pr_number)
    except Exception:  # noqa: BLE001 — advisory only, never blocks the merge
        return None
    if not checks or failed_checks(checks) or in_flight_checks(checks):
        return None
    try:
        stale = _ci_checks_are_stale(
            checks, gh_ops, entry.repo_github, entry.target_branch, smoke,
            fail_closed=False, entry=entry,
        )
    except Exception:  # noqa: BLE001 — advisory only, never blocks the merge
        return None
    if not stale:
        return None
    note = ci_staleness_note(checks, gh_ops, entry.repo_github, entry.target_branch)
    return (
        f"{CI_STALE_WAIVED_PREFIX} --force-merge is merging on checks that "
        f"predate the current base{note} — the CI gate was waived, NOT "
        "satisfied; nothing has tested this branch against "
        f"{entry.target_branch or 'the base'} as it stands now"
    )


def has_smoke_verdict(
    entry: "QueuedMerge", board, gh_ops: "GhOps | None" = None
) -> bool:
    """True when the smoke requirement for *entry* is satisfied.

    Thin ``.ok`` projection of :func:`evaluate_smoke_verdict` — kept as the
    boolean seam every existing gate call site already uses. Callers that
    need to *render* a refusal should call :func:`evaluate_smoke_verdict`
    directly so they can distinguish stale from missing (#1640).
    """
    return evaluate_smoke_verdict(entry, board, gh_ops).ok


def has_passed_test(entry: "QueuedMerge", board) -> bool:
    """True when a WORK_LIKE assignment in *entry*'s chain carries a
    recorded ``test_state == "passed"`` verdict.

    Deliberately NOT :func:`has_smoke_verdict` — that is the live SMOKE
    GATE (staleness re-derivation against the current branch/base SHAs, an
    unconditional ``skipped`` short-circuit, an optional *gh_ops* backfill).
    #2350's Merge-only fast path asks a narrower, cheaper question: does the
    board ALREADY show this issue's Test stage passed, as a second,
    independent confirmation layered on top of a live merge-gate-clear
    reading, not "would the smoke gate pass a fresh live check right now".
    Reusing :func:`has_smoke_verdict` here would also accept a fresh
    ``skipped`` verdict — a true smoke-gate pass, but not literally "Test
    passed" — which would auto-merge a case the issue never asked this fast
    path to cover.

    No *gh_ops* parameter: this never needs one, since it does no staleness
    check at all — a plain, cheap, board-only read, same posture as
    ``IssueFacts.merge_gate_status`` (:mod:`coord.drive_queue`).
    """
    pool = list(getattr(board, "completed", []) or []) + list(
        getattr(board, "active", []) or []
    )
    branch_work_ids = _chain_work_ids(entry, pool)
    if not branch_work_ids:
        return False
    for a in pool:
        if getattr(a, "assignment_id", None) not in branch_work_ids:
            continue
        if getattr(a, "type", None) not in WORK_LIKE_TYPES:
            continue
        if getattr(a, "test_state", None) == "passed":
            return True
    return False


#: #1819: how long a transient ``test_state="running"`` marker (#1395) may
#: outlive the last Test worker on its branch before the gate calls it STALE
#: rather than MISSING. The marker is written at dispatch and cleared when a
#: terminal verdict lands; if the worker died, was reaped, or its verdict write
#: was lost, nothing ever clears it and every gate reads "no verdict" forever
#: (#1797). ``--revalidate`` — the one tool built for exactly this cascade —
#: only ever touches STALE entries, so without this classification the
#: operator's escape hatch is unreachable from the state that most needs it
#: (the #1640 shape, in its load-bearing form).
#:
#: Generous on purpose: a real suite run is minutes, so an hour of slack still
#: never races a live worker, and the check ALSO requires that no live Test
#: worker for the branch remains on the board.
RUNNING_MARKER_STALE_AFTER = 60 * 60.0


def _abandoned_running_marker(
    branch_work: list,
    board,
    now: float | None = None,
) -> "Assignment | None":
    """The work row wedged at ``test_state="running"`` with no live Test worker.

    #1819. Returns the row whose Test stage can never resolve itself, or
    ``None`` when the marker is absent or a run is plausibly still going.

    Deliberately conservative in two ways:

    * it only fires when coord itself dispatched a Test-stage assignment for
      the branch. A ``running`` marker with **no** smoke assignment anywhere is
      the #1395 local-driver shape (``scripts/drive-issue.sh`` sets the marker
      and runs the suite in-process), and there is no worker row whose age
      could tell a live run from a dead one — so that case keeps the old
      MISSING classification rather than risk resetting a driver mid-run;
    * the window is measured from the newest Test worker's ``dispatched_at``
      and applies uniformly, whether that worker is still in ``board.active``
      or already reaped. A live-and-young smoke is obviously a run in
      progress; a *just*-reaped one still buys the notify path time to land
      the verdict it produced, so a lost write is never confused with a slow
      one.
    """
    running = [
        a for a in branch_work if getattr(a, "test_state", None) == "running"
    ]
    if not running:
        return None

    now = time.time() if now is None else now
    pool = list(getattr(board, "completed", []) or []) + list(
        getattr(board, "active", []) or []
    )
    active_ids = {
        getattr(a, "assignment_id", None)
        for a in (getattr(board, "active", []) or [])
    } - {None}
    work_ids = {
        getattr(a, "assignment_id", None) for a in branch_work
    } - {None}

    smokes = [
        a for a in pool
        if getattr(a, "type", None) == "smoke"
        and getattr(a, "review_of_assignment_id", None) in work_ids
    ]
    if not smokes:
        return None
    for s in smokes:
        if getattr(s, "assignment_id", None) not in active_ids:
            continue  # already reaped — cannot still be running
        if getattr(s, "status", None) in ("done", "failed", "cancelled"):
            continue
        if now - (getattr(s, "dispatched_at", None) or 0.0) < RUNNING_MARKER_STALE_AFTER:
            return None  # a Test worker is plausibly still going
    newest = max(smokes, key=lambda s: getattr(s, "dispatched_at", None) or 0.0)
    if now - (getattr(newest, "dispatched_at", None) or 0.0) < RUNNING_MARKER_STALE_AFTER:
        return None
    return running[0]


# #2704: True only for a `gh_ops.get_branch_sha` that actually declares the
# `raise_on_transient` kwarg (today: only `coord.github_ops.get_branch_sha`
# itself). Checked once per call via `inspect.signature` rather than just
# always passing the kwarg, because `GhOps` is a duck-typed `Protocol` with
# many concrete stand-ins — `coord.gate_snapshot.GateSnapshot` (whose
# cache-miss `None` is an unrelated, deliberate fail-open convention, #1640)
# and every test's ad hoc stub among them — and blindly passing an unknown
# keyword to a two-positional-argument stub raises `TypeError` before the
# stub's own body ever runs, silently discarding whatever SHA it would have
# returned. This keeps every such stand-in's exact existing behaviour byte
# for byte; only a `get_branch_sha` that opted in ever sees the kwarg.
_RAISE_ON_TRANSIENT_KW = "raise_on_transient"

# #4330: same detect-before-passing convention as `_RAISE_ON_TRANSIENT_KW`
# above, for `get_branch_sha`'s independent `raise_on_confirmed_absent`
# kwarg — a `gh_ops` stand-in may support one, both, or neither.
_RAISE_ON_CONFIRMED_ABSENT_KW = "raise_on_confirmed_absent"


def _gh_get_branch_sha(
    gh_ops: "GhOps", repo: str, branch: str
) -> tuple[str | None, bool, "GhTransientError | GhBranchNotFoundError | None"]:
    """``(sha, probe_failed_transiently, error)`` for one
    ``gh_ops.get_branch_sha`` call (#2704, extended by #2809 and #4330).

    ``probe_failed_transiently`` is ``True`` only when *gh_ops* both
    declares support for ``raise_on_transient`` and raised
    :class:`~coord.github_ops.GhTransientError` for this call — a CONFIRMED
    transient failure (GitHub unreachable, ``gh`` unauthenticated, a rate
    limit), never a merely-empty result. See the module-level comment above
    for why support is detected rather than assumed.

    #2809: ``error`` is the caught exception itself (``None`` unless
    ``probe_failed_transiently`` or the #4330 confirmed-gone case just
    below) — often the :class:`~coord.github_ops.GhRateLimitError`
    subclass, which carries the HTTP status/request-id/retry-after this
    issue asks to preserve rather than fold into a bare bool. Callers that
    only need the #2704 bool keep ignoring the third element;
    :func:`unknown_branch_head_reason` is what turns it into operator-facing
    detail.

    #4330: a :class:`~coord.github_ops.GhBranchNotFoundError` — a CONFIRMED
    404, never transient — also returns on the third element with
    ``probe_failed_transiently=False`` (it is not a transient failure, so
    callers that only read the second element still fail closed exactly as
    before). Before this, the identical #2809 ``except Exception: return
    None, False, None`` fallback silently discarded a 404 this specific —
    callers had no way to tell a genuinely-deleted branch apart from an
    unclassifiable ``gh`` hiccup, both read back as a bare ``None`` error.
    """
    fn = gh_ops.get_branch_sha
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    supports_transient = _RAISE_ON_TRANSIENT_KW in params
    supports_confirmed_absent = _RAISE_ON_CONFIRMED_ABSENT_KW in params
    if not supports_transient and not supports_confirmed_absent:
        try:
            return fn(repo, branch), False, None
        except Exception:  # noqa: BLE001 — fail-safe: unknown SHA is not blocking
            return None, False, None
    kwargs: dict[str, bool] = {}
    if supports_transient:
        kwargs[_RAISE_ON_TRANSIENT_KW] = True
    if supports_confirmed_absent:
        kwargs[_RAISE_ON_CONFIRMED_ABSENT_KW] = True
    try:
        return fn(repo, branch, **kwargs), False, None
    except GhTransientError as exc:
        return None, True, exc
    except GhBranchNotFoundError as exc:
        return None, False, exc
    except Exception:  # noqa: BLE001 — fail-safe: unknown SHA is not blocking
        return None, False, None


def evaluate_smoke_verdict(
    entry: "QueuedMerge", board, gh_ops: "GhOps | None" = None
) -> SmokeVerdictStatus:
    """Evaluate the smoke requirement for *entry*, with the reason it failed.

    The gate **fails open**: if no work assignment can be found on the board
    for the entry's branch (e.g. board was cleared, manual queue entry, or
    the assignment pre-dates board persistence), this returns ``ok=True`` so
    that the merge is not silently blocked without evidence.

    The gate **fails closed** (``ok=False``) only when we can positively
    identify the work assignment(s) on the branch and none of them carries a
    *fresh* ``test_state in ('passed', 'skipped')`` verdict.

    Collects all work assignment IDs connected to the entry — by shared
    branch, or (#567) by the ``review_of_assignment_id`` chain, which also
    catches fix workers dispatched with ``branch=NULL`` (the #557 remote-
    interactive-rework gap) — to handle bounce/fix-work chains.

    #1479: unlike the pre-existing behaviour, a terminal ``passed`` verdict is
    not trusted unconditionally — it is checked against the branch/base state
    it was recorded against (``test_head_sha``/``test_patch_id``/
    ``test_base_sha``, stamped by ``coord.state._record_test_verdict_local``)
    the same way ``has_approved_review`` checks ``review_head_sha``/
    ``review_patch_id``, **plus** one condition the review gate deliberately
    doesn't have: the *merge base itself* moving. A rebase onto a moved base
    can break tests without the branch's own diff changing at all (a
    semantic conflict — upstream renamed something the branch calls), so
    that combination no longer having been tested must re-block the gate
    even when ``branch_patch_id`` is unchanged. Content changing (new
    commits on the branch) also re-blocks, mirroring the review gate. Either
    anchor missing on either side skips that half of the check (fail open —
    #821/#1475's existing convention), so rows/entries predating this
    feature behave exactly as before.

    #3443: "the merge base moved" is not, by itself, "a rebase happened" —
    the smoke runner tests the branch checked out as-is, never a merge with
    the base, so a base that merely advanced underneath an UNREBASED branch
    changed nothing the suite could see. Before consulting the #1738/#1778/
    #1847 file-compare escape hatches below, a confirmed-unchanged branch
    head (``test_head_sha == current_branch_sha``) spares the base move
    outright — cheaper than any file compare, and exactly the signal that a
    rebase (which always changes the branch's head SHA) did *not* happen.
    Without it, `dispatch_pending_smoke` (#3309) re-tested an identical,
    un-rebased branch head on every single commit landing on an active
    target branch, converging on nothing but flakiness (vimcode#523/#526,
    2026-09-24/25: ~20 re-runs of an unchanged branch head in a few hours).

    #1732: ``skipped`` is deliberately excluded from all of the above. It is
    not a measurement of code at a SHA the way ``passed`` is — it is a
    structural claim about the diff itself ("contract/fixture-only, nothing
    to smoke-test", #1076/#1152) that cannot be falsified by the base or
    branch moving. Treating it like ``passed`` meant a Gate-A slice approved
    and merge-ready would get refused as "STALE" with an unperformable
    remedy: there is no suite to re-run, and recording ``passed`` would be a
    lie about a suite that does not apply. A ``skipped`` verdict short-
    circuits straight to :data:`SMOKE_OK` before any SHA comparison runs.

    #1601: *gh_ops* (optional, mirroring :func:`has_approved_review`) fetches
    the branch's/base's *live* SHA (and, via :func:`_backfill_branch_patch_id`,
    the live patch-id) on demand when *entry* doesn't already carry them.
    Without it, an entry that has never been through a live :func:`process`
    pass has ``branch_head_sha``/``target_branch_head_sha``/``branch_patch_id``
    all ``None``, which makes every staleness check above a no-op — so
    ``coord merge --plan`` (which calls this via :func:`_entry_gate_status`
    on a freshly-enqueued entry) could show READY for a verdict that
    ``coord merge --only`` (whose :func:`process` DOES backfill these before
    checking) then correctly refuses as stale. Passing *gh_ops* through
    closes that "plan says ready, only refuses" disagreement — the #1566
    incident's reader 3 vs. reader 4 split.

    #1640: a *gh_ops* that cannot answer ``get_branch_sha`` /
    ``get_branch_patch_id`` (the daemon's :class:`coord.gate_snapshot.
    GateSnapshot` used to be exactly that) reopens the same disagreement
    through a different door — the ``except Exception`` fallbacks below
    swallow the ``AttributeError`` and every staleness check silently
    degrades to a no-op, so ``/board``'s plan shows READY while a live
    ``coord merge --only`` refuses. ``GateSnapshot`` now serves both lookups
    from its tick-refreshed data; keep that in lockstep if a new gh_ops
    stand-in is ever introduced.

    #2704: a *gh_ops* that answers a live SHA lookup with ``None`` — GitHub
    unreachable, ``gh`` unauthenticated, or a rate limit — is not the same
    as never having asked. Before #2704 that ``None`` looked identical to
    "no live lookup was needed/possible", so every staleness check below
    (each requires the live SHA to be non-``None`` to run) silently no-opped
    and this function reached :data:`SMOKE_OK` on a verdict it never
    actually confirmed. Now a genuinely *attempted-and-failed* lookup
    produces :data:`SMOKE_UNKNOWN` instead — fail closed, distinctly from
    both other failure kinds, so the caller (and, since #2704, ``coord
    drive``) can wait for GitHub to answer rather than treat an unreadable
    probe as either a pass or a plain missing/stale verdict.

    Returns a :class:`SmokeVerdictStatus`: ``ok`` plus, when it fails,
    whether the verdict is :data:`SMOKE_MISSING` (never recorded),
    :data:`SMOKE_STALE` (recorded, but against a branch/base combination
    that no longer exists — and the SHAs that disagree), or
    :data:`SMOKE_UNKNOWN` (recorded, but the live SHA needed to check it
    could not be read at all).

    #2705: an *entry* already carrying ``state == MERGED`` short-circuits to
    :data:`SMOKE_OK` before any SHA is looked at. A merge is exactly the
    event that moves ``target_branch``'s head — so re-running this same
    check on the entry that JUST performed that move reads its own merge
    back as "the base moved out from under the verdict" and reports a
    staleness the merge itself created (quadraui#595, 2026-08-24: a
    ``--revalidate`` run recorded a fresh ``passed`` verdict, merged clean,
    then this function — handed the same, now-``MERGED`` row by a later
    reader — refused it as stale against the base its own merge had just
    produced, naming a ``coord test ... --passed`` remedy for work that had
    already landed). There is nothing left to gate: a ``MERGED`` entry's
    code is already in the base, so no SHA comparison below can produce a
    meaningful refusal — the same posture ``coord.drive``'s
    ``_extract_already_merged`` (#2157) takes once a diagnostic confirms the
    merge already happened. ``process()`` itself never reaches this
    function for a non-``PENDING`` entry (it filters before grouping), so
    this guard is for every OTHER reader that hands this function a
    persisted queue row without first checking state — a live re-derivation
    of ``merge_reason``, a direct ``evaluate_smoke_verdict``/
    ``merge_gate_failures`` call, or a future caller that doesn't know to
    filter terminal rows out first.
    """
    if getattr(entry, "state", None) == MERGED:
        return SmokeVerdictStatus(ok=True, kind=SMOKE_OK)

    pool = list(getattr(board, "completed", []) or []) + list(
        getattr(board, "active", []) or []
    )

    branch_work_ids = _chain_work_ids(entry, pool)

    # Collect work assignments that are explicitly present on the board.
    branch_work = [
        a for a in pool
        if getattr(a, "assignment_id", None) in branch_work_ids
        and getattr(a, "type", None) in WORK_LIKE_TYPES
    ]
    # #2705: most-recently-dispatched first, mirroring `_uat_branch_work`.
    # `pool` order is `board.completed + board.active`, which is NOT
    # chronological — a bounce/fix chain leaves several terminal-verdict rows
    # in this list, and the `if stale is None:` latch below keeps only the
    # first one the loop sees. Without this sort that's whichever stale row
    # happens to sit earliest in pool order — frequently the oldest,
    # long-superseded round — so both the reported anchor and the
    # `coord test <aid> --passed` remedy name a row nobody is merging. Sorting
    # here makes "first stale row seen" and "winning (newest) row" the same
    # row, for every reader below: this loop, the SMOKE_MISSING fallback, and
    # `_abandoned_running_marker`.
    branch_work.sort(key=lambda a: getattr(a, "dispatched_at", None) or 0, reverse=True)
    # Fail open: no work assignment found → can't block without evidence.
    if not branch_work:
        return SmokeVerdictStatus(ok=True, kind=SMOKE_OK)

    # The LATEST work row's own recorded `test_state` is checked for a
    # FAILED verdict before the pass/skip loop below even starts. That loop
    # only recognises `"passed"`/`"skipped"` as terminal and otherwise moves
    # on to the next-older row in the chain, which is the right behaviour for
    # "nothing recorded yet" but wrong for "something was recorded, and it
    # says failed" — the latest row's own answer must not be silently
    # shadowed by an older row's unrelated verdict. Checked only against
    # `branch_work[0]` — the most-recently-dispatched row, the same
    # "winning" row every other reader in this function treats as
    # authoritative — so an older row's own passed/failed verdict never
    # pre-empts what the branch is actually asking to merge right now.
    latest_work = branch_work[0]
    current_base_sha = getattr(entry, "target_branch_head_sha", None)
    current_branch_sha = getattr(entry, "branch_head_sha", None)
    current_patch_id = getattr(entry, "branch_patch_id", None)
    repo_github = getattr(entry, "repo_github", None)
    entry_branch = getattr(entry, "branch", None)
    if getattr(latest_work, "test_state", None) == "failed":
        # #4467: a recorded FAILURE is not automatically fresh just because
        # a failure, once recorded, already blocks the merge on its own —
        # `coord.smoke._dispatch_smoke_fanout` anchors `test_head_sha` on a
        # #3182 fan-out's aggregate parent at dispatch time (not only on a
        # passed/skipped fold), so a verdict recorded `failed` against a
        # head the branch has since moved past (a #241 conflict-fix push)
        # is distinguishable from one that genuinely describes the branch's
        # CURRENT head. Without this, such a row reads `SMOKE_FAILED`
        # forever — `--revalidate` (`revalidation_candidates`) only ever
        # re-tests `SMOKE_STALE`, so a stale-but-labelled-failed verdict had
        # no supported remedy at all (operator note: "no entry is blocked
        # solely on a stale test verdict").
        #
        # Gated on the row's own `test_reason` carrying a parseable
        # `[[smoke-fanout:...]]` manifest (`coord.smoke_tags.
        # _parse_fanout_manifest`) — the ONLY shape that ever legitimately
        # anchors `test_head_sha` on a FAILED verdict
        # (`finalize_smoke_fanout` folds the aggregate without touching the
        # anchor `_dispatch_smoke_fanout` stamped at dispatch time, so it
        # stays attached to the head the failure actually describes). A
        # single-leg row's `test_head_sha` is stamped ONLY for a
        # passed/skipped verdict (`coord.state._record_test_verdict_local`)
        # and is never cleared or re-stamped on a later re-dispatch, so a
        # row that passed at an old head, then genuinely failed at a NEWER
        # one, still carries the OLD anchor — without this gate that failure
        # would misread as stale and `dispatch_pending_smoke` would clear
        # and re-dispatch it forever (the exact loop this gate exists to
        # rule out). Same reasoning for an explicit operator `coord test
        # --fail`: its own `test_reason` never carries the manifest prefix,
        # so it is never reclassified out from under the operator by a
        # leftover anchor from an earlier pass.
        #
        # Fails open exactly like every other #1479 staleness check: a row
        # whose `test_head_sha` was never anchored for its failure (every
        # row predating #4467, every non-fan-out row, or a single-leg Test
        # dispatch whose anchor predates this specific failure) falls
        # straight through to the unconditional `SMOKE_FAILED` below,
        # unchanged from before this.
        failed_head_sha = getattr(latest_work, "test_head_sha", None)
        is_fanout_failure = (
            _parse_fanout_manifest(getattr(latest_work, "test_reason", None)) is not None
        )
        if (
            is_fanout_failure
            and failed_head_sha is not None
            and gh_ops is not None
            and repo_github
            and entry_branch
        ):
            live_branch_sha, failed_probe_failed, failed_probe_error = _gh_get_branch_sha(
                gh_ops, repo_github, entry_branch,
            )
            if failed_probe_failed:
                return SmokeVerdictStatus(
                    ok=False,
                    kind=SMOKE_UNKNOWN,
                    assignment_id=getattr(latest_work, "assignment_id", None),
                    anchor="branch",
                    recorded_sha=failed_head_sha,
                    probe_error=failed_probe_error,
                )
            if live_branch_sha is not None and live_branch_sha != failed_head_sha:
                return SmokeVerdictStatus(
                    ok=False,
                    kind=SMOKE_STALE,
                    assignment_id=getattr(latest_work, "assignment_id", None),
                    anchor="branch",
                    recorded_sha=failed_head_sha,
                    current_sha=live_branch_sha,
                )
        return SmokeVerdictStatus(
            ok=False,
            kind=SMOKE_FAILED,
            assignment_id=getattr(latest_work, "assignment_id", None),
            test_reason=getattr(latest_work, "test_reason", None),
        )
    target_branch = getattr(entry, "target_branch", None)
    base_sha_attempted = current_base_sha is not None
    branch_sha_attempted = current_branch_sha is not None
    patch_id_attempted = current_patch_id is not None
    # #2704: True only when a live lookup *positively confirmed* a transient
    # failure (`GhTransientError`, opt-in via `raise_on_transient=True`) —
    # never merely because the lookup returned/left `None`. That keeps
    # `coord.gate_snapshot.GateSnapshot`'s deliberate cache-miss-is-`None`
    # fail-open convention (#1640) intact: it doesn't accept the kwarg, so
    # the call raises a plain `TypeError` there, caught by the generic
    # `except Exception` below and never mistaken for this.
    base_sha_probe_failed = False
    branch_sha_probe_failed = False
    # #2809: the actual exception behind each `*_probe_failed` bool above —
    # `None` until a probe confirms one — so the SMOKE_UNKNOWN verdicts built
    # below can carry the real status/request-id/retry-after through
    # `unknown_branch_head_reason` instead of just the generic sentence.
    base_sha_probe_error: "GhTransientError | None" = None
    branch_sha_probe_error: "GhTransientError | None" = None

    # #1640: the first row rejected purely for staleness, so a refusal can
    # name the case ("recorded at X, base now Y") instead of claiming no
    # verdict exists. Only set when a terminal verdict was actually found —
    # a board with no terminal verdict at all stays SMOKE_MISSING.
    stale: SmokeVerdictStatus | None = None
    # #2704: the first row rejected because a live SHA lookup this call
    # actually attempted came back empty — distinct from `stale` (which
    # means the lookup SUCCEEDED and the SHAs disagree) and reported ahead
    # of it below: "cannot confirm" must never lose to a `stale` verdict
    # found on some other row in the same chain, since neither tells this
    # caller the verdict is actually fresh.
    unknown: SmokeVerdictStatus | None = None

    # Work found — check whether any carries a fresh terminal smoke verdict.
    for a in branch_work:
        test_state = getattr(a, "test_state", None)
        if test_state not in ("passed", "skipped"):
            continue

        # #1732: `skipped` is a structural claim about the *shape of the
        # diff* ("contract/fixture-only, nothing to smoke-test" — #1076/
        # #1152), not a claim about code behaving correctly at a particular
        # SHA. Unlike `passed`, it does not decay when the base or branch
        # moves — a rename upstream, or new commits on the branch, can't
        # turn "there is nothing here a smoke test could exercise" into
        # false. Only `passed` verdicts go through the #1479 base/branch
        # staleness check below; a STRUCTURAL `skipped` is accepted
        # unconditionally, same as always.
        #
        # #3386: a `baseline_red`-confirmed skip (#3378 item 2) is NOT that
        # structural claim — it asserts the merge BASE, not the branch, is
        # why the suite fails, and that assertion is falsifiable two ways:
        #   * item 3 — this repo has racked up too many of these in a row
        #     with no genuine `passed` in between
        #     (`coord.state.baseline_red_streak`), so even a fresh
        #     one must not merge until the base itself is fixed. A bypass
        #     that still merges every time is not a bypass, it is an outage
        #     with a footnote — confirmed live on #3383 against a `main`
        #     that had been red 33 days.
        #   * item 4 — the branch has since moved on (a fix round pushed new
        #     commits), so the classification no longer describes what is
        #     actually on the branch (#3376's live gate defect: a skip cited
        #     from a since-superseded assignment). Falls through to the same
        #     branch-content check `passed` gets below.
        # Deliberately does NOT run the base-move check just below even for
        # a `baseline_red` skip: that check exists to catch a `passed`
        # MEASUREMENT going stale, whereas "the base is red" is exactly what
        # this classification already asserts — item 3's streak bound is
        # what covers a chronically-moving red base instead.
        test_confirmation = getattr(a, "test_confirmation", None)
        # #4532: routed through `coord.state.is_baseline_red_confirmed_skip`
        # — the same predicate `coord.review.bulk_review_eligibility_
        # blockers` and `coord.gates` use — rather than a second inline
        # copy of the same two-field check, so they can never drift apart
        # on what counts as this #2170 bypass shape. `coord.state` is
        # already imported above; no cycle to avoid here (unlike the
        # "ci_and_worker" sibling just below, which mirrors `coord.
        # confirm_test.TEST_CONFIRMATION_CI_AND_WORKER` as a literal
        # specifically to avoid importing `coord.confirm_test`, which
        # imports `coord.revalidate`, which imports THIS module). Pinned
        # against drift by `tests/test_merge_queue.py::
        # TestStaleSmokeVerdictReporting::
        # test_literal_matches_the_canonical_confirm_test_constant`.
        is_baseline_red_skip = is_baseline_red_confirmed_skip(test_state, test_confirmation)
        # #3673 review round 1: a `skipped` verdict recorded by
        # `coord.smoke._gate_covered_by_ci_and_worker_run` is NOT the #1732
        # structural claim either — it is pinned to the exact `test_head_sha`
        # the worker's self-recorded `passed` and GitHub CI both covered, so
        # — exactly like a genuine `passed` verdict — it must decay the
        # moment the branch (or, since the worker's own run never merges
        # with the base, the base underneath it) moves past that SHA.
        # Routed through the IDENTICAL #1479 staleness block `passed` uses
        # just below, rather than a second copy of that logic, so the two
        # can never drift apart on what "stale" means.
        is_ci_worker_skip = (
            test_state == "skipped" and test_confirmation == "ci_and_worker"
        )
        if test_state == "skipped" and not is_baseline_red_skip and not is_ci_worker_skip:
            return SmokeVerdictStatus(
                ok=True, kind=SMOKE_OK, assignment_id=getattr(a, "assignment_id", None)
            )
        if is_baseline_red_skip:
            # #3386 review: the streak store is keyed by the coordinator's
            # internal short `repo_name` (what `record_baseline_red_
            # classification`/`_record_test_verdict_local` write) — NOT by
            # `repo_github` (an "owner/repo" GitHub slug). A prior version
            # of this fell back to `repo_github` when `a.repo_name` was
            # falsy; that fallback would have looked up the wrong key and
            # silently read streak=0 (never block) had it ever actually
            # fired. A board-recorded work assignment's `repo_name` should
            # always be populated, so there is no real fallback value to
            # have here — dropped rather than kept as dead code with wrong
            # semantics.
            repo_for_streak = getattr(a, "repo_name", None)
            if repo_for_streak and baseline_red_merge_blocked(repo_for_streak):
                return SmokeVerdictStatus(
                    ok=False,
                    kind=SMOKE_BASELINE_RED_BLOCKED,
                    assignment_id=getattr(a, "assignment_id", None),
                    baseline_red_streak=baseline_red_streak(repo_for_streak),
                )
            # #4532: NOT past the streak limit, but still not a pass —
            # falling through to the branch-content check below (and, on a
            # byte-identical branch, straight to SMOKE_OK) is the actual
            # defect: a baseline-red classification proves only that THIS
            # machine's own merge-base is red, nothing about the branch.
            # claude-coordinator#4511/#4523: two genuine branch-owned Test
            # failures were followed by a baseline-red leg on the SAME SHA,
            # whose "skipped" verdict then read as an unqualified pass and
            # Review dispatched on a branch that was still broken. Returning
            # here — before the content check — keeps the gate CLOSED
            # without claiming the branch failed either;
            # `coord.smoke.dispatch_pending_smoke`/`_test_verdict_is_stale`
            # treat this kind as re-dispatchable, preferring a different
            # machine (#4532 item 3) over the one that just returned red.
            return SmokeVerdictStatus(
                ok=False,
                kind=SMOKE_BASELINE_RED_INCONCLUSIVE,
                assignment_id=getattr(a, "assignment_id", None),
            )

        base_move_spare_reason: str | None = None
        test_base_sha = getattr(a, "test_base_sha", None)
        test_head_sha = getattr(a, "test_head_sha", None)
        if test_state == "passed" or is_ci_worker_skip:
            # Merge base moved: the tested combination (this branch + that
            # base) no longer exists, even if the branch's own diff is
            # unchanged. #3386: skipped entirely for a `baseline_red` skip —
            # see the comment above. #3673 review round 1: a `ci_and_worker`
            # skip runs through this SAME block as `passed` — it is the
            # identical "tested at this SHA" claim, just recorded via a
            # different code path (see the comment at `is_ci_worker_skip`'s
            # definition above).
            if (
                test_base_sha is not None
                and current_base_sha is None
                and not base_sha_attempted
                and gh_ops is not None
                and repo_github
                and target_branch
            ):
                current_base_sha, base_sha_probe_failed, base_sha_probe_error = (
                    _gh_get_branch_sha(gh_ops, repo_github, target_branch)
                )
                base_sha_attempted = True

            # #2704: the live probe just above positively confirmed it could
            # not read GitHub, while a recorded verdict names a specific
            # base SHA to compare against. Before #2704 a failed (or merely
            # un-attempted) lookup was indistinguishable from a clean
            # `None`, so this fell straight through to the "base moved"
            # check below, which is a silent no-op on `current_base_sha is
            # None` and lets execution reach SMOKE_OK further down: a
            # verdict this call never actually confirmed still covers the
            # current base. Fail closed instead — we do not KNOW whether
            # the base moved, so we cannot vouch for it.
            if test_base_sha is not None and base_sha_probe_failed:
                if unknown is None:
                    unknown = SmokeVerdictStatus(
                        ok=False,
                        kind=SMOKE_UNKNOWN,
                        assignment_id=getattr(a, "assignment_id", None),
                        anchor="base",
                        recorded_sha=test_base_sha,
                        probe_error=base_sha_probe_error,
                    )
                continue

            # #3443: before even asking whether the base move is content-
            # relevant, ask the cheaper, load-bearing question first — did
            # THIS branch actually move? The smoke runner checks the branch
            # out as-is; it does not merge or rebase onto the base before
            # testing (see the module-level #1479 note above), so a moved
            # target tip only invalidates a `passed` verdict when the
            # branch itself picked up new commits since the test ran (a
            # rebase). A branch head confirmed identical to what was tested
            # means its merge-base with the target cannot have changed
            # either — the target only grows forward; it never rewrites the
            # history the branch forked from — so re-dispatching a
            # byte-identical branch head every time the target advances
            # (#3309 looping against develop, vimcode#523/#526) is pure
            # spend, not a re-test of anything new. Probed here, ahead of
            # the base-move check, so a confirmed-unchanged branch spares it
            # before `_base_move_spared`'s file-compare hatches even run;
            # those stay as the fallback for what this can't confirm (probe
            # unavailable) or the case where the branch genuinely moved.
            if (
                test_head_sha is not None
                and current_branch_sha is None
                and not branch_sha_attempted
                and gh_ops is not None
                and repo_github
                and entry_branch
            ):
                current_branch_sha, branch_sha_probe_failed, branch_sha_probe_error = (
                    _gh_get_branch_sha(gh_ops, repo_github, entry_branch)
                )
                branch_sha_attempted = True

            if (
                test_base_sha is not None
                and current_base_sha is not None
                and test_base_sha != current_base_sha
            ):
                if (
                    test_head_sha is not None
                    and current_branch_sha is not None
                    and test_head_sha == current_branch_sha
                ):
                    spared, base_move_spare_reason = (
                        True,
                        "branch head unchanged since test — no rebase, "
                        "base move alone does not stale (#3443)",
                    )
                elif _mechanical_update_carries_verdict(
                    entry, getattr(a, "test_patch_id", None),
                    current_branch_sha, gh_ops,
                ):
                    # #4511: the head moved only through coord's own
                    # mechanical branch update, and the patch-id still
                    # matches what was tested. Not stale — but deliberately
                    # WITHOUT a `spared_reason`: that field also spares CI
                    # staleness (`_ci_checks_are_stale`), and green CI on
                    # this new head is the evidence that stands in for
                    # re-testing against the new base, so it must stay a
                    # live, timestamp-checked gate.
                    spared = True
                else:
                    # #1738/#1778/#1847: the base moved AND the branch head
                    # also moved (or couldn't be confirmed unchanged), but a
                    # moved base SHA still doesn't necessarily mean a content
                    # change that could affect a test result.
                    # `_base_move_spared` tries, in order: is the base move
                    # itself provably inert content (docs/scripts/issue-
                    # template only, #1738); failing that, is *this
                    # branch*'s entire diff (as actually tested,
                    # test_base_sha..test_head_sha) provably inert (#1778);
                    # failing that, do the two diffs simply touch disjoint
                    # files (#1847) — a substantive base move and a
                    # substantive branch that have nothing to do with each
                    # other. Any one being true means the tested combination
                    # is still covered — fall through to the branch-content
                    # check below instead of staling here. If the branch has
                    # since gained real content, that check still catches it
                    # independently via the patch-id compare (#1847 doesn't
                    # short-circuit it).
                    spared, base_move_spare_reason = _base_move_spared(
                        gh_ops,
                        repo_github,
                        test_base_sha,
                        current_base_sha,
                        test_head_sha,
                    )
                if not spared:
                    # stale: re-verify against the new base
                    if stale is None:
                        stale = SmokeVerdictStatus(
                            ok=False,
                            kind=SMOKE_STALE,
                            assignment_id=getattr(a, "assignment_id", None),
                            anchor="base",
                            recorded_sha=test_base_sha,
                            current_sha=current_base_sha,
                        )
                    continue

        # Branch content changed since the test ran. Same SHA-then-patch-id
        # fallback as has_approved_review: a content-identical rebase (SHA
        # moved, patch-id didn't) does not invalidate the verdict.
        # `test_head_sha` was already read above (#3443's branch-probe
        # reordering); the probe below is a no-op here whenever the
        # `passed` branch already ran it (`branch_sha_attempted` guards it),
        # and is the FIRST attempt for a `skipped`/`baseline_red` row, which
        # never enters that block.
        if (
            test_head_sha is not None
            and current_branch_sha is None
            and not branch_sha_attempted
            and gh_ops is not None
            and repo_github
            and entry_branch
        ):
            current_branch_sha, branch_sha_probe_failed, branch_sha_probe_error = (
                _gh_get_branch_sha(gh_ops, repo_github, entry_branch)
            )
            branch_sha_attempted = True

        # #2704: same fail-closed treatment as the base-SHA probe above — the
        # live probe just above positively confirmed it could not read
        # GitHub, with a recorded verdict that names a specific branch head
        # to compare against. Left unchecked this would silently skip the
        # branch-content check below and reach SMOKE_OK.
        if test_head_sha is not None and branch_sha_probe_failed:
            if unknown is None:
                unknown = SmokeVerdictStatus(
                    ok=False,
                    kind=SMOKE_UNKNOWN,
                    assignment_id=getattr(a, "assignment_id", None),
                    anchor="branch",
                    recorded_sha=test_head_sha,
                    probe_error=branch_sha_probe_error,
                )
            continue

        if (
            test_head_sha is not None
            and current_branch_sha is not None
            and test_head_sha != current_branch_sha
        ):
            test_patch_id = getattr(a, "test_patch_id", None)
            if (
                test_patch_id is not None
                and current_patch_id is None
                and not patch_id_attempted
                and gh_ops is not None
            ):
                current_patch_id = _backfill_branch_patch_id(entry, gh_ops)
                patch_id_attempted = True
            if not (
                test_patch_id is not None
                and current_patch_id is not None
                and test_patch_id == current_patch_id
            ):
                # stale: branch content changed since the test ran
                if stale is None:
                    stale = SmokeVerdictStatus(
                        ok=False,
                        kind=SMOKE_STALE,
                        assignment_id=getattr(a, "assignment_id", None),
                        anchor="branch",
                        recorded_sha=test_head_sha,
                        current_sha=current_branch_sha,
                    )
                continue

        return SmokeVerdictStatus(
            ok=True,
            kind=SMOKE_OK,
            assignment_id=getattr(a, "assignment_id", None),
            spared_reason=base_move_spare_reason,
        )

    # #2704: "cannot confirm" outranks "confirmed stale" — both mean the
    # verdict cannot be trusted as-is, but only `stale` names an actual
    # discrepancy this call observed; `unknown` means no comparison was
    # possible at all, which is the more honest thing to report first.
    if unknown is not None:
        return unknown
    if stale is not None:
        return stale

    # #1819: no terminal verdict — but is it MISSING, or abandoned? A row
    # pinned at the transient `running` marker whose Test worker is gone has a
    # verdict that will never arrive, which is a staleness problem with a
    # bounded automatic fix (re-run and re-record), not the #1640 "was a write
    # lost?" question `--revalidate` deliberately refuses to paper over.
    abandoned = _abandoned_running_marker(branch_work, board)
    if abandoned is not None:
        return SmokeVerdictStatus(
            ok=False,
            kind=SMOKE_STALE,
            assignment_id=getattr(abandoned, "assignment_id", None),
            anchor="run",
        )

    return SmokeVerdictStatus(
        ok=False,
        kind=SMOKE_MISSING,
        assignment_id=getattr(branch_work[0], "assignment_id", None),
    )


def stale_smoke_conflict_reason(entry, smoke, gh_ops) -> str | None:
    """#2231: the conflict hiding behind a stale-verdict smoke block, if any.

    Gate evaluation is ordered (review → smoke → CI → …) and every gate
    short-circuits, so an entry whose branch does not merge AT ALL never gets
    that far: it reports "test verdict stale", which invites exactly the one
    remedy that cannot work. Worse, the two mechanisms that could fix it are
    both downstream of a step that never runs — #1738's auto-repair answers a
    stale verdict (there wasn't one) and #241's conflict-fix is dispatched off
    a failed *merge attempt* (the smoke gate returned before one happened).
    quadraui #306/#309 spent 11h there apiece.

    So: when the smoke gate is about to block on a **stale** verdict
    specifically, ask GitHub whether the PR merges at all. A confirmed
    ``mergeable: false`` means the stale verdict is not the blocker, and this
    returns a reason naming the conflict — the caller turns that into a
    ``conflict`` event, which is what arms :func:`classify_conflict` and #241.

    Returns ``None`` — leaving today's stale-verdict block exactly as it was —
    whenever the answer isn't a definite yes:

    * the verdict is MISSING rather than stale (the #1640 lost-write shape,
      deliberately out of scope here as in :func:`revalidation_candidates`);
    * there is no PR yet, so there is nothing to ask about;
    * ``gh_ops`` has no ``check_pr_mergeable`` — the same duck-typed probe the
      #1877 CI-absent branch uses, and for the same reason: this function also
      runs against a :class:`~coord.gate_snapshot.GateSnapshot` on the
      ``/board`` read path (#1336 Invariant 1, no third-party I/O), which
      doesn't implement it;
    * the probe returns ``None`` (GitHub still computing mergeability) or
      raises. An inconclusive read must never be upgraded to "conflict": that
      would replace a recoverable staleness block with one that dispatches a
      rebase worker at a branch which merges fine.

    The wording is load-bearing in both directions — see
    :func:`coord.revalidate.compose_conflict_error`, whose docstring explains
    the same constraint for the local-compose variant of this fact.
    """
    if smoke is None or smoke.ok or smoke.kind != SMOKE_STALE:
        return None
    pr_number = getattr(entry, "pr_number", None)
    if not pr_number:
        return None
    probe = getattr(gh_ops, "check_pr_mergeable", None)
    if probe is None:
        return None
    try:
        conflicted = probe(entry.repo_github, pr_number) is False
    except Exception:  # noqa: BLE001 — inconclusive, never a block upgrade
        return None
    if not conflicted:
        return None
    return (
        f"merge conflict: PR #{pr_number} does not merge into "
        f"{entry.target_branch} — GitHub reports it as not mergeable. Its "
        "test verdict is out of date against the current base too, but that "
        "is downstream: no re-test can clear a branch that will not merge "
        "(#2231)"
    )


@dataclass(frozen=True)
class RevalidationCandidate:
    """One queue entry that ``coord merge --revalidate`` may re-test (#1769).

    Built only for entries blocked **solely** on a stale-but-``passed`` smoke
    verdict — see :func:`revalidation_candidates`, which is the whole of the
    eligibility policy. ``work_assignment_id`` is the row whose verdict has to
    be re-recorded for the entry to clear its gate (the one
    :func:`evaluate_smoke_verdict` named as carrying the stale verdict).
    """

    entry: "QueuedMerge"
    work_assignment_id: str | None
    smoke: SmokeVerdictStatus


def revalidation_candidates(
    items: Iterable["QueuedMerge"],
    board,
    config,
    gh_ops: "GhOps | None" = None,
    *,
    skip_review: bool = False,
) -> list[RevalidationCandidate]:
    """The subset of *items* ``--revalidate`` is allowed to re-test (#1769).

    An entry qualifies **only** when every one of these holds:

    * it is ``PENDING`` (a ``CONFLICT``/``HUMAN_REQUIRED``/``MERGED`` entry is
      never re-tested — a conflict is not a staleness problem);
    * the smoke gate applies to it (:func:`requires_smoke`) and
      :func:`evaluate_smoke_verdict` reports :data:`SMOKE_STALE` — i.e. a
      terminal ``passed`` verdict exists but was recorded against a branch/base
      combination that no longer exists. :data:`SMOKE_MISSING` is deliberately
      excluded: a re-test cannot safely paper over the #1640 "was a verdict
      ever written?" disagreement, and #1769's acceptance criteria name a
      genuinely-missing verdict as out of scope;
    * **no other gate is failing** — evaluated AFTER *skip_review* is applied
      (#3107). Concretely, the smoke failure is the only entry left in
      :func:`merge_gate_failures` once a review failure is discarded for a
      ``--skip-review`` run, so an entry that also needs a review is left
      alone UNLESS that same invocation already waived it. Composing
      ``--skip-review`` with ``--revalidate`` is the one combination an
      operator needs — a branch with an unfixable review finding but a merely
      stale test verdict — and evaluating this predicate against the raw,
      unwaived gate set (as before #3107) made that combination inexpressible:
      the waiver would print, then ``--revalidate`` would refuse anyway because
      it still saw the review block the same run had just bypassed. CI is not
      evaluated here (it needs a PR number and a live ``gh`` round trip);
      :func:`process` still enforces it afterwards, so a red-CI entry that was
      revalidated simply stays blocked on CI — it is never merged.

    This is the *eligibility* half of ``--revalidate``. The re-test itself and
    the verdict write live in :mod:`coord.revalidate`; nothing here mutates
    anything, so it is safe to call from ``--dry-run``.
    """
    out: list[RevalidationCandidate] = []
    for entry in items:
        if getattr(entry, "state", None) != PENDING:
            continue
        if config is None or board is None:
            continue
        if not requires_smoke(entry, config):
            continue
        failures = merge_gate_failures(entry, config, board, gh_ops)
        if skip_review:
            failures = [f for f in failures if f.gate != "review"]
        # #4498 review: same reasoning as `scoped_review_block_reason_for_
        # entry`'s own filter above — a stacked row's hold (#4489/#4497) is
        # not a reason to also withhold a smoke re-test it would otherwise
        # be eligible for while its parent is in flight.
        failures = [f for f in failures if f.gate != "stacked_parent"]
        # Blocked *solely* on smoke — a review/other block means a human (or
        # another stage) still owes this entry something a re-test can't give.
        if len(failures) != 1 or failures[0].gate != "smoke":
            continue
        smoke = evaluate_smoke_verdict(entry, board, gh_ops)
        if smoke.ok or smoke.kind != SMOKE_STALE:
            continue
        out.append(RevalidationCandidate(
            entry=entry,
            work_assignment_id=smoke.assignment_id,
            smoke=smoke,
        ))
    return out


def ci_revalidation_candidates(
    items: Iterable["QueuedMerge"],
    board,
    config,
    ci_store: "CiStore | None",
    gh_ops: "GhOps | None" = None,
) -> list["QueuedMerge"]:
    """The subset of *items* ``--revalidate`` may trigger a CI re-run for
    (#1851) — the CI analogue of :func:`revalidation_candidates`.

    An entry qualifies only when it is ``PENDING`` and
    :func:`_entry_gate_status` blocks it for CI staleness specifically (a
    reason starting with :data:`CI_STALE_PREFIX`) — which only happens after
    every gate ahead of CI in that function's evaluation order (review,
    smoke) has already passed, and the CI checks themselves are neither
    failed nor still running, only stale. This mirrors
    :func:`revalidation_candidates`'s "blocked *solely* on..." policy: an
    entry that also needs a review or a fresh local Test verdict is left
    alone here exactly as it already is there — a re-run is never offered as
    a distraction from a block it can't resolve.

    Returns the raw :class:`QueuedMerge` entries (unlike
    :class:`RevalidationCandidate`, there is no local verdict to re-record —
    the remedy is :meth:`coord.ci_store.CiStore.rerun_for_pr`, keyed off
    ``entry.repo_github``/``entry.pr_number`` alone).

    #3266: that remedy is a known no-op for exactly the condition this
    selects candidates for — a staleness reading means the base moved, and
    `rerun_for_pr` replays the same run against the same base it already
    used, so it can never see the new one. `process()`'s OWN #2197
    auto-rerun for this trigger was dropped for that reason (see
    `MAX_CI_STALE_RERUNS`'s comment). `coord.commands.merge
    ._apply_ci_revalidation` (the opt-in ``--revalidate`` CI arm) was the one
    remaining caller that still called `rerun_for_pr` on what this returns —
    #3276 fixed it too: it now reports the rebase remedy for every entry this
    function returns (all of them are staleness-only, by this function's own
    contract above) instead of spending a guaranteed no-op CI cycle.

    #3396: `coord.commands.drive_queue._run_auto_revalidate_checks_stale`
    (the unattended periodic call site) still calls this function to find
    the candidates, but no longer only to report them — a #3266-through-
    #3396 gap meant a `checks_stale` entry whose owning `coord drive`
    session had already exited was never seen by anything that could
    actually clear it, only re-diagnosed forever. That call site now
    dispatches the SAME bounded, self-refusing stale-rebase worker
    (:func:`coord.conflict_fix.dispatch_conflict_fix` with
    ``stale_rebase=True``) a live drive or `coord notify`'s stalled-pipeline
    sweep would already use for this exact shape — never a `gh run rerun`,
    which stays the known no-op described above.
    """
    if ci_store is None or not ci_store.is_available:
        return []
    out: list["QueuedMerge"] = []
    for entry in items:
        if getattr(entry, "state", None) != PENDING:
            continue
        if not getattr(entry, "pr_number", None):
            continue
        status, reason = _entry_gate_status(entry, board, config, ci_store, gh_ops)
        if status == PLAN_BLOCKED and (reason or "").startswith(CI_STALE_PREFIX):
            out.append(entry)
    return out


# ── #4511: mechanical (no-worker) branch update for a checks_stale row ──────
#
# `coord.github_ops.update_pr_branch` is the API behind the "Update branch"
# button / `gh pr update-branch --rebase` — the exact manual remedy an
# operator ran by hand for quadraui#4046/#3958/#3959/#4002 before this
# existed. Both existing stale-rebase dispatch sites
# (`coord.commands.drive_queue._run_auto_revalidate_checks_stale`,
# `coord.notify`'s `merge_gate_checks_stale` arm) call
# :func:`attempt_mechanical_checks_stale_rebase` FIRST, and only fall back to
# the `claude -p` worker (`coord.conflict_fix.dispatch_conflict_fix(...,
# stale_rebase=True)`) on a confirmed conflict — that worker's own briefing
# only ever pushes a byte-identical, patch-id-verified rebase anyway, so
# there is nothing left for it to do that this couldn't already do for free
# except resolve an actual conflict.
#
# The review verdict carries forward through #1475's patch-id compare alone
# (`has_approved_review`): a content-preserving update leaves the patch-id
# unchanged. The Test verdict needs one more step, because #1479 also stales
# it when the merge base moves and the branch head moved with it — which a
# mechanical update always does. `evaluate_smoke_verdict` therefore looks the
# new head up in this module's own attempt ledger
# (`mechanical_update_record_for_head`): when coord's own update produced it
# and the patch-id still matches what was tested, the base move does not
# stale the verdict, and the merge queue's CI gate — green, fresh CI on the
# new head — is what re-checks the new base. A content-DIFFERENT update gets
# no such carry: the patch-id compare fails and the existing staleness rules
# re-block exactly as for any other content change. `branch_head_sha`/
# `branch_patch_id` are transient fields, recomputed from GitHub on every
# real evaluation, never persisted (see `QueuedMerge.branch_head_sha`'s own
# field comment).

MECHANICAL_REBASE_UPDATED = "updated"
MECHANICAL_REBASE_DIVERGED = "diverged"
MECHANICAL_REBASE_CONFLICT = "conflict"
MECHANICAL_REBASE_RACE = "race"
MECHANICAL_REBASE_ERROR = "error"
MECHANICAL_REBASE_UNAVAILABLE = "unavailable"

# #4511: the durable record `mechanical_rebase_attempts` reads back. Written
# by `attempt_mechanical_checks_stale_rebase` for every outcome EXCEPT
# `MECHANICAL_REBASE_UNAVAILABLE` (never attempted — no GitHub call was
# made, so it must not count against the cap). `tier="business"`
# deliberately, not `"operational"`: unlike this module's other daemon-tick
# housekeeping audit rows, a cap-enforcement ledger must never silently
# vanish when an operator has set `audit.level: business` (`record_audit`
# drops `operational`-tier rows in that mode) or run `coord housekeeping`'s
# operational-retention sweep — either would quietly reopen the very
# unlimited-restart loop this ledger exists to bound.
MECHANICAL_REBASE_EVENT_TYPE = "merge_checks_stale_mechanical_update"

# Seconds to wait before each post-update read-back of the branch head in
# `attempt_mechanical_checks_stale_rebase` (the first read is immediate).
MECHANICAL_REBASE_READBACK_DELAYS: tuple[float, ...] = (0.0, 2.0, 4.0)


@dataclass
class MechanicalRebaseResult:
    """The outcome of one :func:`attempt_mechanical_checks_stale_rebase`
    call (#4511) — one of the ``MECHANICAL_REBASE_*`` constants above, plus
    whatever SHAs/patch-ids were confirmed, for the caller's own logging and
    audit detail. ``detail`` carries the raw `gh` failure text for a
    non-success outcome; ``""`` on success.
    """

    outcome: str
    old_branch_head_sha: str | None = None
    new_branch_head_sha: str | None = None
    old_patch_id: str | None = None
    new_patch_id: str | None = None
    detail: str = ""


def mechanical_rebase_attempts(assignment_id: str | None) -> int:
    """Count of #4511 mechanical update attempts
    :func:`attempt_mechanical_checks_stale_rebase` has made for
    *assignment_id*, regardless of outcome — the mechanical-path analogue of
    :func:`coord.conflict_fix.count_stale_rebase_attempts`.

    A mechanical attempt creates no board assignment, so it cannot be
    counted the way that function counts conflict-fix dispatches; this reads
    the durable :data:`MECHANICAL_REBASE_EVENT_TYPE` audit trail
    :func:`attempt_mechanical_checks_stale_rebase` itself writes instead.
    Both dispatch sites add this to ``count_stale_rebase_attempts``'s own
    count under the SAME ``MAX_STALE_REBASE_RACE_ATTEMPTS`` ceiling (#4511's
    own acceptance: "mechanical updates count toward the stale-rebase
    attempt cap") — a busy base that keeps outrunning one entry's CI must
    not be able to restart it, mechanically, without limit, any more than it
    could via the worker.
    """
    return len(_mechanical_rebase_records(assignment_id))


def _mechanical_rebase_records(assignment_id: str | None) -> list[dict]:
    """Every :data:`MECHANICAL_REBASE_EVENT_TYPE` audit row for
    *assignment_id*, newest first; ``[]`` when there is none or the audit
    log cannot be read."""
    if not assignment_id:
        return []
    try:
        return list(query_audit_log(
            event_type=MECHANICAL_REBASE_EVENT_TYPE, assignment_id=assignment_id,
        )["entries"])
    except Exception:  # noqa: BLE001 — an unreadable ledger is "no record"
        return []


def last_mechanical_rebase_attempt_at(assignment_id: str | None) -> float | None:
    """Timestamp of the most recent recorded mechanical update attempt for
    *assignment_id*, or ``None`` — the mechanical-path input to the
    stale-rebase settle-window debounce (``coord.notify.
    stale_rebase_debounced``)."""
    stamps = [
        float(r["ts"]) for r in _mechanical_rebase_records(assignment_id)
        if r.get("ts") is not None
    ]
    return max(stamps) if stamps else None


def mechanical_update_record_for_head(
    assignment_id: str | None, head_sha: str | None,
) -> dict | None:
    """The ``details`` of the recorded :data:`MECHANICAL_REBASE_UPDATED`
    attempt that produced *head_sha* for *assignment_id*, or ``None`` when
    no such update by coord itself is on record."""
    if not head_sha:
        return None
    for row in _mechanical_rebase_records(assignment_id):
        details = row.get("details") or {}
        if (
            details.get("outcome") == MECHANICAL_REBASE_UPDATED
            and details.get("new_branch_head_sha") == head_sha
        ):
            return details
    return None


def _mechanical_update_carries_verdict(
    entry: "QueuedMerge",
    recorded_patch_id: str | None,
    current_branch_sha: str | None,
    gh_ops: "GhOps | None",
) -> bool:
    """True when *entry*'s branch head is *current_branch_sha* only because
    coord's own content-identical mechanical update put it there, and the
    branch's live patch-id still equals *recorded_patch_id* — the patch-id a
    Test verdict was recorded against.

    That combination means the tested diff is unchanged and only the base
    under it moved; the merge queue's CI gate then requires green, fresh CI
    on the new head before merging, which is what re-checks the new base.
    A ``checks_stale`` row (the only thing the mechanical update runs for)
    always has CI configured, so that gate is never absent here.
    """
    if recorded_patch_id is None or current_branch_sha is None:
        return False
    if mechanical_update_record_for_head(
        getattr(entry, "assignment_id", None), current_branch_sha,
    ) is None:
        return False
    current_patch_id = getattr(entry, "branch_patch_id", None)
    if current_patch_id is None:
        current_patch_id = _backfill_branch_patch_id(entry, gh_ops)
    return current_patch_id is not None and current_patch_id == recorded_patch_id


def _record_mechanical_rebase_attempt(
    entry: "QueuedMerge", result: MechanicalRebaseResult, *, actor: str,
) -> None:
    record_audit(
        tier="business", category="merge",
        event_type=MECHANICAL_REBASE_EVENT_TYPE,
        actor=actor,
        summary=(
            f"mechanical branch update ({result.outcome}): "
            f"{entry.repo_name} #{entry.issue_number} ({entry.branch})"
        ),
        repo=entry.repo_name, issue=entry.issue_number,
        assignment_id=entry.assignment_id,
        details={
            "pr_number": entry.pr_number,
            "outcome": result.outcome,
            "old_branch_head_sha": result.old_branch_head_sha,
            "new_branch_head_sha": result.new_branch_head_sha,
            "old_patch_id": result.old_patch_id,
            "new_patch_id": result.new_patch_id,
        },
    )


def attempt_mechanical_checks_stale_rebase(
    entry: "QueuedMerge", gh_ops: "GhOps | None", *, actor: str = "drive-queue-tick",
) -> MechanicalRebaseResult:
    """Try GitHub's own mechanical branch update for *entry* (#4511) before
    a caller falls back to the stale-rebase conflict-fix worker.

    Reads *entry*'s branch head LIVE (:func:`live_anchor_entry`) immediately
    before issuing the update, so the SHA passed as *expected_head_sha* is
    as fresh as this call can make it — closing the race window as tightly
    as possible, though not eliminating it: GitHub's own check (not a
    second read here) is what actually makes a push landing in that window
    fail the call (:data:`MECHANICAL_REBASE_RACE`) instead of silently
    racing it.

    On a clean update, re-anchors *entry* LIVE again — never trusting the
    mutation's own response for the new head (see :func:`coord.github_ops.
    update_pr_branch`'s docstring: confirmed live to still report the
    PRE-update SHA) — and compares the patch-id before and after to decide
    :data:`MECHANICAL_REBASE_UPDATED` (content-identical: the existing
    review/Test verdicts already cover it) from
    :data:`MECHANICAL_REBASE_DIVERGED` (content changed, or the patch-id
    couldn't be confirmed either way: the existing staleness rules decide,
    unaided). A re-anchor that reports the SAME head as before the update —
    despite no exception — is treated as :data:`MECHANICAL_REBASE_ERROR`:
    a clean response only proves GitHub accepted the request, never that
    anything actually moved (epic #2096).

    Every outcome GitHub actually evaluated is recorded via
    :func:`_record_mechanical_rebase_attempt` before returning, so
    :func:`mechanical_rebase_attempts` sees it regardless of which of this
    function's callers made the attempt. Two outcomes are not recorded:
    :data:`MECHANICAL_REBASE_UNAVAILABLE` (no GitHub call was made) and an
    :data:`MECHANICAL_REBASE_ERROR` caused by a confirmed-transient `gh`
    failure (:class:`~coord.github_ops.GhTransientError`) — the row is left
    for the next tick without spending the attempt cap.
    """
    if (
        gh_ops is None
        or not entry.repo_github
        or not entry.pr_number
        or not entry.branch
        or not entry.target_branch
    ):
        return MechanicalRebaseResult(
            outcome=MECHANICAL_REBASE_UNAVAILABLE,
            detail="entry is missing repo/PR/branch/target_branch",
        )
    update_fn = getattr(gh_ops, "update_pr_branch", None)
    if update_fn is None:
        return MechanicalRebaseResult(
            outcome=MECHANICAL_REBASE_UNAVAILABLE,
            detail="gh_ops has no update_pr_branch support",
        )

    live_anchor_entry(entry, gh_ops)
    old_sha = entry.branch_head_sha
    old_patch_id = entry.branch_patch_id
    if not old_sha:
        return MechanicalRebaseResult(
            outcome=MECHANICAL_REBASE_UNAVAILABLE,
            old_patch_id=old_patch_id,
            detail=str(entry.branch_head_probe_error or "branch head unknown"),
        )

    merge_method = "rebase"
    allows_rebase_fn = getattr(gh_ops, "repo_allows_rebase_merge", None)
    if allows_rebase_fn is not None:
        try:
            if allows_rebase_fn(entry.repo_github) is False:
                merge_method = "merge"
        except Exception:  # noqa: BLE001 — fail toward the common case (rebase)
            pass

    try:
        update_fn(
            entry.repo_github, entry.pr_number,
            expected_head_sha=old_sha, merge_method=merge_method,
        )
    except Exception as exc:  # noqa: BLE001 — classified below, always recorded
        if isinstance(exc, GhBranchUpdateRaceError):
            outcome = MECHANICAL_REBASE_RACE
        elif isinstance(exc, GhBranchUpdateConflictError):
            outcome = MECHANICAL_REBASE_CONFLICT
        else:
            outcome = MECHANICAL_REBASE_ERROR
        result = MechanicalRebaseResult(
            outcome=outcome, old_branch_head_sha=old_sha, old_patch_id=old_patch_id,
            detail=str(exc),
        )
        # A confirmed-transient failure (rate limit, network, auth blip) is
        # not an attempt GitHub ever evaluated — leave it off the ledger so
        # it neither spends the attempt cap nor starts the settle window.
        if not isinstance(exc, GhTransientError):
            _record_mechanical_rebase_attempt(entry, result, actor=actor)
        return result

    # GitHub may apply the accepted update asynchronously, so a read-back
    # taken immediately can still see the old head: re-read a few times
    # before concluding nothing moved.
    for delay in MECHANICAL_REBASE_READBACK_DELAYS:
        if delay:
            time.sleep(delay)
        live_anchor_entry(entry, gh_ops)
        if entry.branch_head_sha and entry.branch_head_sha != old_sha:
            break
    new_sha = entry.branch_head_sha
    new_patch_id = entry.branch_patch_id
    if not new_sha or new_sha == old_sha:
        result = MechanicalRebaseResult(
            outcome=MECHANICAL_REBASE_ERROR,
            old_branch_head_sha=old_sha, new_branch_head_sha=new_sha,
            old_patch_id=old_patch_id, new_patch_id=new_patch_id,
            detail="update reported success but the branch head did not change",
        )
        _record_mechanical_rebase_attempt(entry, result, actor=actor)
        return result

    outcome = (
        MECHANICAL_REBASE_UPDATED
        if (
            old_patch_id is not None
            and new_patch_id is not None
            and old_patch_id == new_patch_id
        )
        else MECHANICAL_REBASE_DIVERGED
    )
    result = MechanicalRebaseResult(
        outcome=outcome,
        old_branch_head_sha=old_sha, new_branch_head_sha=new_sha,
        old_patch_id=old_patch_id, new_patch_id=new_patch_id,
    )
    _record_mechanical_rebase_attempt(entry, result, actor=actor)
    return result


# Stored error strings that only reflect the gate state *at the moment a
# merge attempt ran* (`process()`) — nothing clears them when the approval or
# verdict they're waiting on lands outside of a merge attempt (a normal
# interactive review, no `coord merge`/auto-loop tick in between). See #420.
_STALE_GATE_ERRORS = frozenset({
    "review required but not approved",
    "review required but board unavailable to confirm approval",
    "smoke test required but no verdict recorded",
    "smoke test required but board unavailable to confirm verdict",
})

# #1640: the stale-verdict wording carries live SHAs, so it can't be matched
# by equality against a fixed set. It goes stale for exactly the same reason
# the strings above do (recording a fresh verdict clears the condition
# without any merge attempt running), so it gets the same recomputation.
_STALE_GATE_ERROR_PREFIXES = ("smoke test verdict is stale:",)

# #2687: the UAT gate's messages embed a preview URL/assignment id (see
# evaluate_uat_verdict), so — like the smoke-stale wording above — they
# can't be matched by equality; both variants (missing/failed) share this
# prefix and go stale the same #420 way: `coord uat --passed` outside a
# merge attempt doesn't touch the stored `entry.error` string.
#
# #3272 (S-4 of #3261): this is the ONLY place the UAT gate's identity
# prefix is spelled out. `evaluate_uat_verdict` (and the board-unavailable
# stand-in in `process()`) build their messages off THIS constant rather
# than a second hardcoded literal, and `is_uat_gate_reason` below — the
# function `coord.pipeline`'s "uat" `GateSpec` row exposes as its
# `identifies_reason` field, which `coord.drive._merge_gate_kind` looks up
# through the registry — classifies off it too. Before this, `coord/drive.py`
# kept its OWN independently-hardcoded copy of this same string
# (`_UAT_GATE_MARKERS`); rewording the message here without remembering
# that second copy existed would silently stop `_merge_gate_kind` from
# recognizing a UAT block, and with it the #3214 UAT fix-up dispatch. One
# question ("is this reason the UAT gate's?"), one answer (#2096).
UAT_GATE_REASON_PREFIX = "uat verdict"


def is_uat_gate_reason(reason: str | None) -> bool:
    """True when *reason* names a UAT-gate refusal — built off
    :data:`UAT_GATE_REASON_PREFIX`, the single source both
    :func:`evaluate_uat_verdict` (message construction) and this predicate
    (classification) key off, so the two can never drift apart the way
    #3272 (S-4 of #3261) found `coord.drive._merge_gate_kind`'s private,
    independently-hardcoded copy already had.

    A case-insensitive SUBSTRING match, not an anchored prefix: *reason* is
    sometimes the bare message (`entry.error`/`state.merge_reason`, which
    does start with the prefix) and sometimes a whole diagnostic LINE that
    wraps it — `coord merge --only` echoes ``  gate uat: <reason> — will
    block this merge`` (see `coord.drive._extract_gate_refusal_reason`) —
    so the prefix can legitimately appear mid-string. Mirrors
    `_SMOKE_GATE_MARKERS`/`_REVIEW_GATE_MARKERS` in `coord/drive.py`, which
    are substring markers for exactly the same reason.
    """
    return UAT_GATE_REASON_PREFIX.lower() in (reason or "").lower()


# #2085: the honest third answer for the review gate on a read-only surface —
# neither "not approved" (unconfirmed failure) nor cleared (unconfirmed
# success). See `display_error`.
REVIEW_UNCONFIRMED_ERROR = (
    "review approved but not yet confirmed against the branch head"
)


def _is_recomputable_gate_error(err: str | None) -> bool:
    """True when *err* is a gate refusal :func:`display_error` may recompute."""
    if not err:
        return False
    return (
        err in _STALE_GATE_ERRORS
        or err.startswith(_STALE_GATE_ERROR_PREFIXES)
        or is_uat_gate_reason(err)
    )


def display_error(entry: "QueuedMerge", board, config) -> str | None:
    """Return the error to show for *entry* in a read-only display (``coord
    status``, dashboards) — recomputing the review/smoke gates live instead
    of trusting the stored ``entry.error`` string verbatim.

    #420: ``entry.error`` is only refreshed by :func:`process` (a real merge
    attempt) or ``refresh_entry_assignment``. When a review approves — or a
    smoke verdict is recorded — through the normal path (no ``coord merge``
    run, no auto-loop tick in between), nothing clears the stored string, so
    a mergeable entry can keep showing e.g. "review required but not
    approved" indefinitely. Left unchecked this invites operators to bounce
    already-approved work back for another round (the #410 real-world case).

    Only the gate messages known to go stale this way (review, smoke, and
    — #2687 — uat) are recomputed here, and recomputation is pure
    board/config lookups — no I/O. Every
    other stored error (merge conflicts, CI check results) reflects the
    outcome of the *last actual attempt* and is left untouched; re-checking
    CI on every ``coord status`` would mean a live ``gh`` call per queue
    entry just to render a status line.
    """
    if not _is_recomputable_gate_error(entry.error):
        return entry.error
    if board is None or config is None:
        # Can't recompute without both — fall back to the stored string.
        return entry.error
    if entry.error.startswith("review"):
        if not requires_review(entry, config):
            return None
        # #3707: thread *config* so this agrees with the merge gate about
        # ancillary-only exemptions when it can — but this function takes
        # no *gh_ops* (recomputation here is deliberately I/O-free, see
        # docstring), so `ancillary_gh_ops` still resolves to ``None`` and
        # the exemption still can't fire network-side. Same pre-existing
        # posture as the #1475 patch-id escape hatch, which also never
        # backfills here for the same reason — a display-only staleness,
        # not a gate disagreement, since it only ever makes this message
        # MORE conservative than the real gate, never less.
        scan = scan_approved_reviews(entry, board, config=config)
        if scan.approved:
            return None
        if scan.unknown_head:
            # #2085 review follow-up: an approval exists and carries a
            # `review_head_sha`, but this entry's `branch_head_sha` is still
            # None — it's only populated once a live `process()`/`plan()`
            # tick has touched the row, so a freshly-approved entry hasn't
            # got one yet. This recompute is deliberately I/O-free (see
            # above), so it cannot resolve the freshness question; the
            # stored "review required but not approved" would be an
            # unconfirmed *failure* verdict, and clearing it outright would
            # be an unconfirmed *success* one (the #1640 trap in the smoke
            # branch below). Say what is actually known instead — this
            # self-heals to a definite answer on the next live tick.
            return REVIEW_UNCONFIRMED_ERROR
        return entry.error
    if entry.error.startswith("smoke"):
        if not requires_smoke(entry, config):
            return None
        smoke = evaluate_smoke_verdict(entry, board)
        if not smoke.ok:
            # Prefer the freshly-computed wording — it names stale-vs-missing
            # (#1640) even when the stored string predates that distinction.
            return smoke.message
        # #1640: this recomputation is deliberately I/O-free (no gh_ops), so
        # the #1479 freshness anchors are only populated on an entry that a
        # live `process()` pass already backfilled. Without them "ok" means
        # "found a terminal verdict", NOT "found a fresh one" — so a stored
        # staleness refusal must not be cleared on that evidence, or this
        # read-only surface starts showing green for exactly the entry
        # `coord merge` refuses. The plain "no verdict recorded" string keeps
        # its original #420 clear-on-recompute behaviour.
        if entry.error.startswith(_STALE_GATE_ERROR_PREFIXES):
            return entry.error
        return None
    if is_uat_gate_reason(entry.error):
        # #2687: no staleness nuance to preserve here (unlike the smoke
        # branch above) — a UAT verdict carries no SHA anchor that can go
        # stale, so a fresh recompute is always the right answer: cleared
        # when a "passed" verdict landed since the stored error was set,
        # otherwise the freshly-worded (still-accurate) message.
        #
        # #2948: deliberately called with no `gh_ops` — this function is
        # I/O-free by contract (see its own docstring above). That means the
        # live GitHub-Deployment preview lookup never runs here, so a repo
        # relying solely on `uat_live_preview` shows the "could not be
        # resolved" wording on this read-only surface even when a live
        # `coord merge` tick would have found a real URL. Harmless: this
        # recompute only ever *clears* or re-words an existing block, it
        # never blocks on its own, and the next live gate evaluation
        # resolves the URL properly.
        if not requires_uat(entry, config):
            return None
        uat_ok, uat_message = evaluate_uat_verdict(entry, board, config)
        return None if uat_ok else uat_message
    return entry.error  # pragma: no cover — unreachable, kept for safety


@dataclass
class QueuedMerge:
    assignment_id: str
    repo_name: str
    repo_github: str
    branch: str
    target_branch: str
    issue_number: int
    issue_title: str
    state: str = PENDING
    pr_number: int | None = None
    pr_url: str | None = None
    size: int | None = None
    last_attempt: float | None = None
    error: str | None = None
    enqueued_at: float | None = None
    # #821: current branch HEAD SHA, populated at process() time from GitHub.
    # When set, `has_approved_review` checks it against the review assignment's
    # `review_head_sha` to detect stale approvals (commits pushed after review).
    # None means SHA tracking is not available for this entry.
    branch_head_sha: str | None = None
    # #1475: current content-addressed patch-id for the branch's diff against
    # `target_branch`, populated at process() time alongside branch_head_sha.
    # `has_approved_review` falls back to comparing this against the review's
    # `review_patch_id` when the SHAs differ (e.g. a conflict-fix rebase) —
    # identical patch-id means the rebase changed no content, so the approval
    # still covers it. None means patch-id tracking is not available (fails
    # closed to the pre-#1475 SHA-only staleness check).
    branch_patch_id: str | None = None
    # #1479: current HEAD SHA of `target_branch` itself, populated at
    # process() time alongside branch_head_sha/branch_patch_id.
    # `has_smoke_verdict` compares this against the test verdict's recorded
    # `test_base_sha` to detect a merge base that moved since the test ran —
    # a condition `branch_patch_id` (the branch's own content fingerprint)
    # cannot see, since a rebase replays the identical diff onto a new base
    # without changing it. None means base-SHA tracking is not available for
    # this entry (transient, like branch_head_sha/branch_patch_id — never
    # persisted to the queue DB).
    target_branch_head_sha: str | None = None
    # #2809: the `GhTransientError` (often the `GhRateLimitError` subclass)
    # that made `branch_head_sha` unknown, when the failure was CONFIRMED
    # transient — i.e. `_gh_get_branch_sha` raised rather than merely
    # returning a falsy SHA. `None` covers both "never probed" and "probed
    # fine" as well as "probed and gh_ops doesn't support raise_on_transient
    # at all" — every one of those degrades to the pre-#2809 generic
    # `UNKNOWN_BRANCH_HEAD_REASON` string, never a fabricated cause.
    # #4330: also holds a `GhBranchNotFoundError` — a CONFIRMED-permanent
    # 404, not a transient one — when the probe opted into
    # `raise_on_confirmed_absent` and got one; `unknown_branch_head_reason`
    # tells the two apart via `isinstance`, never by re-deriving the error.
    # Transient like branch_head_sha/branch_patch_id/target_branch_head_sha
    # above — recomputed every tick, never persisted to the queue DB.
    branch_head_probe_error: "GhTransientError | GhBranchNotFoundError | None" = None
    # #1077: the originating assignment's `type` (e.g. "work", "mock-author"),
    # captured at enqueue time. Drives both the PR-body "Closes #N" vs
    # "Refs #N" keyword (`_briefing_body`) and whether `process()` closes
    # `issue_number` deterministically after merge — see
    # `coord.models.CLOSES_ISSUE_TYPES`. Defaults to "work" for entries
    # created before this field existed (preserves prior close-on-merge
    # behavior for old rows).
    assignment_type: str = "work"
    # #1213: snapshot of the originating assignment's resolved
    # required_gates (from config.pipeline.labels via a matching GitHub
    # issue label, or [] for "no override"), captured at enqueue() time.
    # requires_review/requires_smoke read this — falling back to
    # config.pipeline.default_gates when empty — instead of re-resolving
    # from the live board at merge time, so the effective gate policy for
    # an entry is commit-bound to when it was enqueued. [] (the default)
    # means "no override" for both fresh entries and rows predating this
    # column (NULL decodes to []) — both fall back identically.
    required_gates: list[str] = field(default_factory=list)
    # #4489/#4498: the originating work `Assignment`'s own `stacked_on`
    # (`<repo>#<issue>@<sha>`, #4497) when `live_gate_entry` built this
    # entry straight from that `Assignment`. Transient like
    # `branch_head_sha`/`branch_patch_id`/`target_branch_head_sha` above —
    # there is no queue-DB column for it, so a `QueuedMerge` loaded via
    # `load_queue()` always starts back at `None` here; `stacked_parent_
    # block_reason` falls back to re-deriving it from the live board's own
    # work `Assignment` (`_work_assignment_for_entry`) for that case,
    # exactly how `process()` re-derives the other transient anchors every
    # tick instead of persisting them. `None` for every entry whose Work
    # leg dispatched from the repo's base branch as usual — which is every
    # entry in a repo that hasn't opted into `pipeline.stacking`.
    stacked_on: str | None = None
    # #1892: count of automatic `CiStore.rerun_for_pr` calls `process()` has
    # issued for this entry's CURRENT run of verdictless CI failures —
    # capped at `MAX_CI_INFRA_RERUNS`. Persists across ticks (unlike the
    # transient `branch_head_sha`/`branch_patch_id` fields above) because the
    # whole point is a durable ceiling: a workflow broken at "Set up job"
    # must stop auto-rerunning and park for a human, not retry every tick
    # forever. 0 for every entry that has never hit a verdictless failure,
    # and for rows predating this column.
    ci_infra_reruns: int = 0
    # #2197: originally a count of automatic `CiStore.rerun_for_pr` calls
    # `process()` had issued for this entry's CURRENT run of CI staleness
    # (#1851) — a PASSING check recorded against a base that has since
    # moved, capped at `MAX_CI_STALE_RERUNS`.
    #
    # #3266: NEITHER of this module's two call sites increments this any
    # more — see `MAX_CI_STALE_RERUNS`'s comment for why a same-run re-run
    # can never answer a staleness reading. `process()` now parks on the
    # FIRST stale reading instead of spending this budget, and
    # `coord.commands.drive_queue._run_auto_revalidate_checks_stale` (the
    # unattended periodic call site — #2535) was fixed the same way in the
    # same change: it reports a `checks_stale` block for visibility but no
    # longer reads OR writes this field at all. Left in place (rather than
    # dropped from the schema) so a row written before this fix, still
    # carrying a nonzero count from the old behaviour, has somewhere to
    # decode it — `process()`'s "genuinely fresh" reset still zeroes it, so
    # it converges to 0 and stays there for good. 0 for every entry that has
    # never gone CI-stale under the old behaviour, and for rows predating
    # this column.
    #
    # `coord.commands.merge._apply_ci_revalidation` (the opt-in
    # ``--revalidate`` CLI arm) never touched this counter (no budget, no
    # cap; a human invoked it once, on purpose) but, until #3276, was the
    # one remaining caller of `ci_revalidation_candidates` that still called
    # `rerun_for_pr` for this exact unclearable condition. #3276 fixed it:
    # that arm now reports the rebase remedy for a staleness-only candidate
    # instead of re-running, so nothing in the codebase calls `rerun_for_pr`
    # for a block only a rebase can clear.
    ci_stale_reruns: int = 0
    # #2252: count of automatic `CiStore.rerun_failed_for_pr` calls
    # `process()` has issued for this entry's CURRENT streak of genuinely-
    # verdicted (non-infra) CI failures — capped at `MAX_CI_FLAKY_RERUNS`.
    # Kept separate from `ci_infra_reruns`/`ci_stale_reruns` above for the
    # same reason those two are kept apart from each other: independently
    # capped, independently legible in the audit trail. 0 for every entry
    # that has never hit a genuine-verdict failure, and for rows predating
    # this column.
    ci_flaky_reruns: int = 0
    # #2252: JSON blob of the failing check names/conclusions and the
    # branch SHA they failed against, captured at the moment `process()`
    # triggered this entry's one flake-checking re-run. `branch_head_sha`
    # itself is transient (recomputed from GitHub every tick, never
    # persisted) — this is the only durable record of WHAT failed once the
    # re-run's answer arrives on a later tick. `""` (falsy) means no re-run
    # is currently pending an answer; set only while `ci_flaky_reruns`
    # reflects an in-flight re-run, cleared the moment its answer (pass ->
    # flake recorded via `record_audit`, fail -> confirmed real, no flake)
    # is known.
    ci_flaky_pending: str = ""
    # #2347: count of consecutive LIVE `process()` attempts that have
    # observed a bare check-list FETCH failure (GitHub unreachable) for this
    # entry's CURRENT streak — capped at `MAX_CI_UNREADABLE_RERUNS`. Kept
    # separate from `ci_infra_reruns`/`ci_stale_reruns`/`ci_flaky_reruns` for
    # the same reason those are kept apart from each other: independently
    # capped, independently legible in the audit trail — a fetch failure
    # answers a different question ("could GitHub be reached at all?") than
    # any of the other three ("what did CI say?"). 0 for every entry that
    # has never hit a fetch failure, and for rows predating this column.
    ci_unreadable_reruns: int = 0
    # #2510: count of `type="ci-fix"`-shaped fix-worker dispatches the
    # coordinator has issued for this entry's confirmed (non-infra,
    # non-first-flake) `checks_failed` streak — capped at
    # `coord.ci_fix.MAX_CI_FIX_DISPATCHES`. A CONFIRMED failure (see
    # `process()`'s `msg = f"checks failed: {summary}"` block, reached only
    # once the infra/flaky retry budgets above are exhausted or
    # inapplicable) used to just leave the entry `PENDING` forever with no
    # path back to a fix — this is the durable ceiling that lets
    # `coord.commands.merge._dispatch_ci_fixes` dispatch a bounded number of
    # fix attempts before giving up and promoting the entry to
    # `HUMAN_REQUIRED`, mirroring how `ci_infra_reruns`/`ci_flaky_reruns`
    # bound their own auto-remedies. 0 for every entry that has never hit a
    # confirmed CI failure, and for rows predating this column. Unlike the
    # rerun counters above (which reset once CI resolves cleanly — see the
    # "genuinely resolved" reset block later in `process()`), this one is
    # intentionally NOT auto-reset there: a fix dispatch's payoff is a FUTURE
    # green run on a NEW commit, which as a side effect also resets
    # ci_infra_reruns/ci_flaky_reruns/ci_unreadable_reruns — so by the time
    # this entry could reach that reset block again, the fix either worked
    # (merge proceeds, entry leaves the queue) or the retry budget is what
    # stopped the loop; resetting it on an unrelated green tick would just
    # reopen a budget a still-broken PR could re-exhaust forever.
    ci_fix_dispatches: int = 0
    # #3011: `branch_head_sha` (see the field above) captured at the moment
    # `coord.ci_fix.dispatch_ci_fix` last dispatched a fix worker for this
    # entry's confirmed-failure streak. Durable — unlike `branch_head_sha`
    # itself, which is transient/recomputed every tick — so a later tick
    # can compare "what was the branch at when we dispatched" against "what
    # is the branch NOW" and tell a genuine attempt apart from a worker
    # that pushed no commit. '' means no ci-fix dispatch is currently
    # unaccounted-for: either none has ever been dispatched for this
    # streak, or the last one was already resolved (a real attempt spent,
    # or a no-op refunded — see `coord.ci_fix.dispatch_was_noop`/
    # `refund_noop_ci_fix`). 0/'' for every row predating this column.
    ci_fix_head_sha: str = ""
    # #3011: count of CONSECUTIVE ci-fix legs that completed with the
    # branch HEAD unchanged from `ci_fix_head_sha` — i.e. a fresh worker
    # looked at this confirmed failure and correctly concluded it wasn't
    # theirs to fix, pushing no commit. Kept separate from
    # `ci_fix_dispatches`: a no-op leg is refunded there (does NOT count
    # toward `coord.ci_fix.MAX_CI_FIX_DISPATCHES`) precisely so two correct
    # declines don't masquerade as two failed genuine attempts. This
    # counter is what actually bounds the no-op case — capped at
    # `coord.ci_fix.MAX_CI_FIX_NOOP_STREAK`, at which point
    # `coord.commands.merge._dispatch_ci_fixes` escalates to
    # `HUMAN_REQUIRED` with a "not attributable to this branch" reason
    # instead of the generic retry-cap one. Reset to 0 the moment a
    # dispatch's OWN outcome shows the branch actually moved (a real
    # attempt, not a no-op) — see `dispatch_ci_fix`. 0 for every row
    # predating this column.
    ci_fix_noop_streak: int = 0
    # #3114 review fix: the `branch_head_sha` (see the field above) that
    # `coord.ci_github.build_ci_failure_detail` was last invoked for on
    # this entry, together with its JSON-serialized result in
    # `ci_fix_detail_json` (`coord.ci_store.ci_failure_detail_to_json`/
    # `_from_json`). Exists because a dispatch declined for a reason
    # UNRELATED to the CI detail itself (no capable machine, agent
    # unreachable, the #2538 DB-lock-contention case) leaves the entry
    # `PENDING` "for the next tick to retry" — without this cache, every
    # subsequent `coord merge`/`coord merge --only` pass over the SAME
    # still-failing SHA would re-issue the `gh api .../actions/jobs/{id}/
    # logs` fetch behind `build_ci_failure_detail`, exactly the per-tick
    # GitHub probing #2989/#2988 warn against. '' means "no fetch cached
    # for any SHA yet" — matching `ci_fix_head_sha`'s own empty-string
    # sentinel convention above — for every entry that has never had a
    # detail fetch attempted, and for rows predating this column.
    ci_fix_detail_sha: str = ""
    # #3114 review fix: paired with `ci_fix_detail_sha` above. `None` means
    # "no fetch cached for the SHA in `ci_fix_detail_sha`" (including every
    # row predating this column); once a fetch has been attempted for a
    # given SHA this holds `coord.ci_store.ci_failure_detail_to_json`'s
    # output — the JSON literal `"null"` when the fetch ran but genuinely
    # found no detail, or the serialized `CIFailureDetail` otherwise. Only
    # ever trusted by a reader when `ci_fix_detail_sha` matches the
    # CURRENT `branch_head_sha` — a stale cache entry from a since-moved
    # SHA is simply refetched, never served.
    ci_fix_detail_json: str | None = None
    # #3263: `branch_head_sha` (see the field above) that `ci_seen_check_
    # names_json` was last recorded against, together with the JSON-encoded
    # (sorted list) cumulative set of CI check-run NAMES observed for that
    # commit across every live `process()` read so far. Mirrors the
    # `ci_fix_detail_sha`/`ci_fix_detail_json` pairing immediately above:
    # trusted only when this matches the CURRENT `branch_head_sha` — a new
    # push resets tracking to that push's own first read rather than
    # comparing against a since-superseded commit's check set, which a
    # legitimate workflow edit (a split/renamed/added job) would otherwise
    # misread as a vanished check forever.
    #
    # This is the persisted half of the #3263 check-set shrinkage guard: a
    # partial GitHub Actions re-run ("Re-run failed jobs") briefly drops
    # the re-running check's OWN record out of `list_checks_for_pr` while
    # leaving its already-green siblings untouched, so the read stays
    # non-empty and entirely-passing — vacuously satisfying every gate
    # predicate exactly the way #1904's EMPTY list used to. Comparing each
    # read's check names against this cumulative record (never just the
    # immediately-prior read — see `coord.ci_store.shrunk_check_names`'s
    # docstring) catches a name that disappears for one tick or several.
    #
    # '' / `None` for every entry that has never had a live CI read for its
    # current commit, and for rows predating this migration — read
    # identically to "nothing observed yet", which is exactly right: there
    # is nothing to contradict on the very first read of a fresh SHA.
    ci_seen_checks_sha: str = ""
    ci_seen_check_names_json: str | None = None
    # #3754: `branch_head_sha` (see the field above) that `ci_infra_reruns`/
    # `ci_flaky_reruns`/`ci_unreadable_reruns`/`ci_flaky_pending` were last
    # accrued against. Those four durable fields used to be reset ONLY in
    # the "genuinely resolved" block below (reached only once CI reads
    # fully green) — so a NEW commit landing while CI is STILL red (most
    # commonly a ci-fix leg's own push) inherited whatever was left of the
    # PRIOR commit's budget instead of getting its own fair rerun-once
    # chance. That silently turned a single flaky required check into two
    # consecutive `checks_failed` verdicts back to back, burning the
    # #2972 fix-round ceiling on a PR nothing was actually wrong with.
    # Compared against `branch_head_sha` at the top of the `if failed:`
    # block below: a mismatch re-arms all four fields for the new commit
    # before any of #2347/#1892/#2252's own budget checks run, mirroring
    # the `ci_seen_checks_sha` pairing immediately above. '' for every
    # entry that has never had a live CI-failure read, and for rows
    # predating this column.
    ci_rerun_budget_sha: str = ""
    # #4071: count of automatic `CiStore.rerun_job` calls (#4069's
    # single-job primitive) `process()` has issued for this entry's
    # CURRENT streak of an all-stuck pending reading — every non-green
    # check a checks/jobs desync (#4070), none merely still running —
    # capped at `MAX_CI_STUCK_RERUNS`. Kept separate from `ci_infra_reruns`/
    # `ci_flaky_reruns`/`ci_unreadable_reruns` for the same reason those
    # three are kept apart from each other: a stuck reading answers a
    # different question ("is GitHub's checks surface itself wedged?") than
    # any of the other three, and is independently capped/legible in the
    # audit trail. Reset to 0 the moment a later read sees no stuck check at
    # all (recovered on its own, or the streak was never stuck to begin
    # with) — a later, unrelated desync starts its own budget fresh. 0 for
    # every entry that has never hit an all-stuck reading, and for rows
    # predating this column.
    ci_stuck_reruns: int = 0
    # #4254: identifies the specific (branch_head_sha, run_id, job_id) an
    # all-stuck reading was first OBSERVED against for the current streak,
    # distinct from `ci_stuck_reruns` (the SPEND of the rerun budget). A
    # single live read finding "every pending check's job already
    # completed" is not by itself trustworthy evidence of a genuine #4070
    # desync — it is equally consistent with ordinary eventual-consistency
    # lag between GitHub's Jobs API (which updates first) and its Checks
    # API (which a sweep tick landing in that few-second gap can catch
    # still mid-update). Acting on one such read cost a real ~55-minute
    # rerun of an already-green Windows job (the 2026-12-18
    # quadraui#3488/PR#3523 incident this field exists to prevent): that
    # job is one of this fleet's slowest required checks, so a false
    # "stuck" reading is maximally expensive to act on wrongly.
    # `process()` now requires the SAME (sha, run_id, job_id) to read as
    # all-stuck on two separate ticks before spending `ci_stuck_reruns` —
    # the first such read only records itself here and reports as
    # ordinary `CI_STUCK_PREFIX` pending, firing no rerun. Keyed on the
    # run/job, not bare sha alone, so a fixture or a real entry with an
    # empty/unset `branch_head_sha` still gets a non-empty token to compare
    # against the '' default — see `_ci_stuck_confirmation_token`. '' for
    # every entry that has never hit an all-stuck reading, and for rows
    # predating this column.
    ci_stuck_pending_token: str = ""


class GhOps(Protocol):
    """Minimal interface the queue needs from github_ops. Tests pass a stub."""

    def create_pr(
        self, repo: str, *, base: str, head: str, title: str, body: str
    ) -> dict: ...

    def get_pr_size(self, repo: str, number: int) -> int: ...

    def merge_pr(self, repo: str, number: int, method: str = "rebase") -> tuple[bool, str]: ...

    def close_issue(self, repo: str, issue_number: int) -> None: ...

    def get_issue_state(self, repo: str, issue_number: int) -> str | None:
        """Return *issue_number*'s current state, ``"open"`` or ``"closed"``.

        ``None`` means the read itself failed (network/auth/parse error) —
        distinct from either state, never defaulted to "closed" (#3821).
        Used immediately after :meth:`close_issue` reports success to
        confirm the issue actually ended up closed, since a clean
        ``gh issue close`` return is "the request was issued", not proof
        of the resulting state (#2096).
        """
        ...

    def get_pr_body(self, repo: str, number: int) -> str:
        """Return PR *number*'s current body text (#1196, PR-body lint)."""
        ...

    def edit_pr_body(self, repo: str, number: int, body: str) -> None:
        """Overwrite PR *number*'s body text (#1196, PR-body lint)."""
        ...

    def has_open_children(self, repo: str, issue_number: int) -> bool:
        """True when *issue_number* has an open child (#1196)."""
        ...

    def get_open_children(self, repo: str, issue_number: int) -> list[dict]:
        """Open children of *issue_number*, as ``[{"number": int, ...}]``
        (#1196, #3821) — used to name the specific blocking child(ren) in the
        close-block reason/comment rather than just a bare bool."""
        ...

    def is_epic_issue(self, repo: str, issue_number: int) -> bool:
        """True when *issue_number* carries the tracking/epic label (#1318)."""
        ...

    def get_pr_commit_messages(self, repo: str, number: int) -> list[str]:
        """Return every commit message on PR *number* (#1318, epic guard)."""
        ...

    def get_branch_sha(self, repo: str, branch: str) -> str | None:
        """Return the current HEAD SHA for *branch*, or None on failure.

        Used to populate ``QueuedMerge.branch_head_sha`` at process() time so
        ``has_approved_review`` can reject stale approvals (#821).  Returning
        ``None`` (on any network/auth failure) is safe — the staleness check
        is skipped for rows without a SHA, preserving backward compatibility.
        """
        ...

    def get_branch_patch_id(self, repo: str, base: str, branch: str) -> str | None:
        """Return the content-addressed patch-id for *branch*'s diff against
        *base*, or None on failure.

        Used to populate ``QueuedMerge.branch_patch_id`` at process() time so
        ``has_approved_review`` can carry an approval forward across a pure
        rebase (#1475) even though the branch's HEAD SHA changed. Returning
        ``None`` is safe — the gate falls back to the pre-#1475 SHA-only
        staleness check.
        """
        ...

    def get_compare_files(self, repo: str, base: str, head: str) -> list[str] | None:
        """Return the file paths changed in the three-dot *base*...*head*
        compare, or None on failure.

        #1738: used by :func:`_base_move_is_inert` to tell a content-
        irrelevant base move (docs/scripts/issue-template only) from one that
        could actually affect a test result, before staling an otherwise-
        fresh smoke verdict just because the merge base's SHA moved.

        #1778: also used by :func:`_branch_is_inert`, the mirror check — is
        the *branch's* own diff (not the base move) entirely inert, so a
        base move (however substantive) doesn't need to re-verify it either.

        #1847: both file lists (fetched once each, via
        :func:`_fetch_compare_files`) also feed
        :func:`_base_move_disjoint_from_branch` — the third #1479 escape
        hatch, sparing a verdict when the two diffs simply touch no files in
        common, independent of either being inert on its own.
        """
        ...

    def get_compare_diff(self, repo: str, base: str, head: str) -> str | None:
        """Return the unified diff TEXT for the three-dot *base*...*head*
        compare, or None on failure.

        #3707: used by :func:`_review_delta_is_ancillary_only` to fetch the
        two *base*-relative diffs (one against the prior review's SHA, one
        against the branch's current head) it splits into per-file blocks
        and compares, to isolate exactly what a conflict-fix rebase itself
        changed — see that function's docstring for why a file-NAME compare
        (:meth:`get_compare_files`) can't answer the same question.
        """
        ...

    def check_pr_mergeable(self, repo: str, number: int) -> bool | None:
        """Return GitHub's current mergeability verdict for PR *number*.

        ``True`` when cleanly mergeable, ``False`` when conflicting, ``None``
        when unknown (still computing, or the check itself failed). Used by
        :func:`reconcile_conflict_entries` (#1477) to re-test a parked
        ``CONFLICT`` entry rather than trusting the cached verdict from
        whenever the queue last attempted it.
        """
        ...

    def get_pr_deployment_url(self, repo: str, branch: str) -> str | None:
        """Return the live preview-deployment URL for *branch*'s GitHub
        Deployment, or ``None`` when one can't be confirmed (#2948).

        Used by :func:`evaluate_uat_verdict` (via ``_resolve_uat_preview_url``)
        for a repo opted into ``Repo.uat_live_preview`` — the primary UAT-gate
        preview-URL resolution path, replacing the #2687 ``{pr_branch_slug}``
        template placeholder that was confirmed live to never resolve for a
        real Cloudflare Pages project. See
        :func:`coord.github_ops.get_pr_deployment_url` for the actual ``gh
        api`` calls and the environment-name matching rule.

        Optional on stub ``GhOps`` implementations, same contract as
        :meth:`branch_has_merge_commit`: ``_resolve_uat_preview_url`` detects
        support via ``getattr(gh_ops, "get_pr_deployment_url", None)`` and
        treats a missing method as "no live lookup available" rather than
        crashing — but unlike the other optional methods here, a *real*
        stand-in that only serves cached, tick-refreshed data (i.e.
        :class:`coord.gate_snapshot.GateSnapshot`) MUST still implement this
        one: the #3216 bug was exactly a snapshot that duck-typed every
        other seam except this one, silently reporting every
        ``uat_live_preview`` repo's preview link as permanently
        unresolvable on the ``/board`` read path forever.
        """
        ...

    def branch_has_merge_commit(self, repo: str, number: int) -> bool | None:
        """True when any commit on PR *number* has more than one parent.

        ``True``/``False`` when determined, ``None`` when it can't be (any
        ``gh`` error, or a malformed response) — an inconclusive read, same
        fail-closed contract as :meth:`check_pr_mergeable`. Used by
        :func:`process` (#1467) to fall back from ``--rebase`` to
        ``--squash`` before attempting a merge GitHub would otherwise refuse
        with "This branch can't be rebased", and by
        :func:`reconcile_conflict_entries` to avoid unparking an entry whose
        rebase-refusal will deterministically recur.

        Optional on stub ``GhOps`` implementations: callers detect support
        via ``getattr(gh_ops, "branch_has_merge_commit", None)`` and treat a
        missing method the same as an inconclusive (``None``) result, so
        existing test stubs that predate #1467 keep working unmodified.
        """
        ...

    def find_pr_for_branch(self, repo: str, branch: str) -> dict | None:
        """Return the open PR whose head ref is *branch*, or ``None``.

        Used by :func:`process` (#1624) to resolve an entry's real PR in the
        ``dry_run`` path — mirroring what ``create_pr`` already does
        internally on the real path — so a branch with an already-open PR is
        reported as ``PR #N (existed)`` instead of ``would open PR``, and so
        the CI gate below has a real PR number to evaluate against instead of
        silently skipping.

        Optional on stub ``GhOps`` implementations, same contract as
        :meth:`branch_has_merge_commit`: callers detect support via
        ``getattr(gh_ops, "find_pr_for_branch", None)`` and treat a missing
        method (or a lookup failure) the same as "no PR found" — fail closed,
        never assume a PR exists that couldn't be confirmed.
        """
        ...

    def pr_is_merged(self, repo: str, branch: str) -> bool:
        """True when *branch*'s current tip is a commit that already merged.

        Used by :func:`process` (#2143) as the last check before opening a
        PR for an entry with no ``pr_number`` yet — right before the
        mutating ``create_pr`` call, not at snapshot time, so a branch
        another merge driver (the drive-queue timer, a concurrent
        ``coord merge``) merged out from under a long-running ``--revalidate``
        wait is never handed a second, purposeless PR.  Unlike
        :meth:`find_pr_for_branch` (open PRs only — ``gh pr list --state
        open``), this resolves regardless of PR state, so "no open PR" is
        never misread as "no PR at all".

        Optional on stub ``GhOps`` implementations, same contract as
        :meth:`branch_has_merge_commit`: callers detect support via
        ``getattr(gh_ops, "pr_is_merged", None)`` and treat a missing method
        (or a lookup failure) as "not merged" — fail *open* here, since the
        cost of a false negative is the pre-#2143 status quo (an extra PR
        that a human or the next pass closes) while a false positive would
        silently strand real, unmerged work in a MERGED state.
        """
        ...

    def get_default_branch_head(self, repo: str, branch: str) -> str:
        """Return the full commit SHA at the tip of *branch*.

        #2164: used by ``coord.acceptance.clear_expected_red_via_pr`` (the
        post-merge ``expected_red`` clearing sweep, fired from
        :func:`process` right after a `work` entry merges) to anchor the
        throwaway clearing branch at the default branch's current tip.
        Optional on stub ``GhOps`` implementations — same contract as
        :meth:`branch_has_merge_commit`.
        """
        ...

    def create_remote_branch(self, repo: str, branch: str, sha: str) -> bool:
        """Create ``refs/heads/{branch}`` pointing at *sha*. Returns True on
        success, False on failure (including "already exists").

        #2164, same clearing sweep as :meth:`get_default_branch_head`.
        Optional on stub ``GhOps`` implementations.
        """
        ...

    def get_repo_file_with_sha(self, repo: str, path: str, branch: str = "develop") -> tuple[str, str]:
        """Return (*content*, *blob_sha*) for *path* on *branch*.

        #2164, same clearing sweep — also used to enumerate/read
        ``tests/acceptance/ms-*/manifest.*`` without a local checkout, since
        :func:`process` never assumes one exists (this is a pure ``gh``-API
        wire layer, see the module docstring). Optional on stub ``GhOps``
        implementations.
        """
        ...

    def update_repo_file(
        self, repo: str, path: str, branch: str, content: str, message: str, *, sha: str,
    ) -> str:
        """Commit *content* to *path* on *branch* via the Contents API.
        Returns the new commit sha.

        #2164, same clearing sweep. Optional on stub ``GhOps``
        implementations.
        """
        ...

    def list_repo_subdirs(self, repo: str, path: str, branch: str = "develop") -> list[str]:
        """Directory names directly under *path* on *branch*.

        #2164, same clearing sweep — enumerates ``tests/acceptance/ms-*/``
        to find the manifest that maps a given issue. Optional on stub
        ``GhOps`` implementations.
        """
        ...

    def update_pr_branch(
        self, repo: str, pr_number: int, *, expected_head_sha: str, merge_method: str = "rebase",
    ) -> None:
        """Ask GitHub to rebase/merge PR *pr_number*'s branch onto its
        current base, guarded by *expected_head_sha* (#4511).

        Used by :func:`attempt_mechanical_checks_stale_rebase` as the
        no-worker remedy for a ``checks_stale`` entry, tried before falling
        back to the stale-rebase conflict-fix worker. Optional on stub
        ``GhOps`` implementations, same contract as
        :meth:`branch_has_merge_commit`: callers detect support via
        ``getattr(gh_ops, "update_pr_branch", None)`` and treat a missing
        method as :data:`MECHANICAL_REBASE_UNAVAILABLE` — a test stub
        predating #4511 falls straight back to the worker, unchanged from
        before this existed.
        """
        ...

    def repo_allows_rebase_merge(self, repo: str) -> bool | None:
        """True when *repo* permits a rebase-merge, ``False`` when its
        branch protection requires a merge commit instead, ``None`` when
        unknown (#4511).

        Used by :func:`attempt_mechanical_checks_stale_rebase` to pick
        :meth:`update_pr_branch`'s *merge_method*. Optional on stub ``GhOps``
        implementations, same contract as :meth:`update_pr_branch`: a
        missing method is treated as ``None`` (attempt ``"rebase"``, the
        default every repo without an opinion already gets).
        """
        ...


def live_gate_entry(
    a: Assignment,
    repo_github: str,
    target_branch: str,
    gh_ops: "GhOps | None",
) -> QueuedMerge:
    """Build a synthetic, never-persisted :class:`QueuedMerge` from a raw
    work :class:`~coord.models.Assignment` *a*, with the #821/#1475/#1479
    freshness anchors (``branch_head_sha``, ``branch_patch_id``,
    ``target_branch_head_sha``) populated LIVE via *gh_ops* when supplied.

    #2085: :func:`has_approved_review` / :func:`evaluate_smoke_verdict` read
    those anchors straight off whatever *entry* they're handed — a real
    ``QueuedMerge`` only carries them once :func:`process` has run at least
    once. Any caller that needs to gate-check a raw work ``Assignment``
    *before* it has gone through ``process()`` — the daemon's passive-tick
    :func:`enqueue_approved_work`, ``coord.notify``'s stalled-dispatch
    recovery, ``coord.diagnose``'s stage-work recovery, and ``coord.commands.
    merge``'s auto-enqueue scan — used to hand ``has_approved_review`` the
    bare ``Assignment`` directly. It has no ``branch_head_sha`` attribute at
    all, so ``getattr(entry, "branch_head_sha", None)`` always read ``None``;
    since #2085 made an unconfirmed SHA fail CLOSED (previously it fell
    open), that made a review carrying a real ``review_head_sha`` —
    virtually every modern approval — permanently unconfirmable from any of
    those call sites, not just the superseded-approval case #2085 was filed
    about. Routing through this helper first — mirroring the construction
    :func:`coord.gates.build_gate_report` already used inline for the same
    reason — gives those callers the same live SHA a real ``coord merge``
    run would see, so a genuinely fresh approval can still confirm.

    This is now the ONE place that construction happens — ``build_gate_report``
    was refactored to call this too (#2096: two surfaces answering "is this
    entry's approval still fresh" must call one function, not reimplement it
    twice and risk drifting apart).

    *gh_ops* ``None`` skips every live lookup (fails open on the freshness
    anchors themselves, exactly as ``build_gate_report`` does with no live
    client) — the resulting entry still lets a review with no
    ``review_head_sha`` at all take the legacy no-SHA-to-compare path, but
    correctly fails closed for one that has a SHA and can't be confirmed.
    """
    entry = QueuedMerge(
        assignment_id=a.assignment_id or "",
        repo_name=a.repo_name,
        repo_github=repo_github,
        branch=a.branch or "",
        target_branch=target_branch,
        issue_number=getattr(a, "issue_number", 0) or 0,
        issue_title=getattr(a, "issue_title", None) or "",
        assignment_type=getattr(a, "type", None) or "work",
        required_gates=list(getattr(a, "required_gates", None) or []),
        # #4489/#4498: carried straight off the raw Assignment — see
        # `QueuedMerge.stacked_on`'s own field comment for why this is the
        # one construction site that can read it directly rather than
        # falling back to a board lookup.
        stacked_on=getattr(a, "stacked_on", None),
    )
    live_anchor_entry(entry, gh_ops)
    return entry


def live_anchor_entry(entry: "QueuedMerge", gh_ops: "GhOps | None") -> None:
    """Refresh *entry*'s #821/#1475/#1479 freshness anchors (``branch_head_sha``,
    ``branch_patch_id``, ``target_branch_head_sha``, ``branch_head_probe_error``)
    LIVE via *gh_ops*, in place.

    Factored out of :func:`live_gate_entry` (#2809 review) so a caller that
    already has a real, persisted :class:`QueuedMerge` — not a raw work
    :class:`~coord.models.Assignment` — can re-anchor it against the current
    GitHub state without rebuilding it from scratch. ``coord merge --only``
    is exactly this: it resolves ``only_entry`` straight off the queue DB
    (:func:`resolve_entry_key`), which was last live-anchored whenever
    :func:`process` (or this function) previously ran on it — potentially
    stale by the time the operator's ``--only`` invocation reports gate
    status. Without a fresh call here, ``only_entry.branch_head_probe_error``
    stays at whatever it was (often the dataclass default ``None``), so
    :func:`merge_gate_failures`' review-gate line can't tell "GitHub
    confirmed this is unknown" apart from "we never checked" — exactly the
    gap #2809's incident reproduction (``coord merge --only``) hit.

    *gh_ops* ``None`` or *entry* having no ``branch`` is a no-op — same
    fail-open behaviour as :func:`live_gate_entry` with no live client.
    """
    if gh_ops is None or not entry.branch:
        return
    # #2085: NOT "fail-open, unknown SHA isn't blocking" — an unknown
    # branch_head_sha now fails has_approved_review CLOSED (not open)
    # for any review that carries a review_head_sha to compare against.
    # A transient gh error here degrades to the same conservative
    # refusal as gh_ops=None, never a silent pass.
    #
    # #2809: routed through `_gh_get_branch_sha` (not a bare
    # `gh_ops.get_branch_sha(...)` try/except) so a CONFIRMED transient
    # failure — this is THE call the issue's incident traced the swallow
    # to — is captured on `branch_head_probe_error` instead of collapsing
    # to the same bare `None` a genuinely-deleted branch produces. The
    # branch's own probe wins when both fail (its detail is what the
    # review/smoke gate reasons actually name); the target's is used only
    # when the branch fetch itself succeeded.
    entry.branch_head_sha, _, branch_probe_error = _gh_get_branch_sha(
        gh_ops, entry.repo_github, entry.branch
    )
    entry.target_branch_head_sha, _, target_probe_error = _gh_get_branch_sha(
        gh_ops, entry.repo_github, entry.target_branch
    )
    entry.branch_head_probe_error = branch_probe_error or target_probe_error
    try:
        entry.branch_patch_id = gh_ops.get_branch_patch_id(
            entry.repo_github, entry.target_branch, entry.branch
        )
    except Exception:  # noqa: BLE001
        entry.branch_patch_id = None


# ── Persistence ──────────────────────────────────────────────────────────

def load_queue() -> list[QueuedMerge]:
    """Load all merge queue entries from the database."""
    conn = get_connection()
    rows = sql.execute(conn, "SELECT * FROM merge_queue ORDER BY id").fetchall()
    return [
        QueuedMerge(
            assignment_id=row["assignment_id"],
            repo_name=row["repo_name"],
            repo_github=row["repo_github"],
            branch=row["branch"],
            target_branch=row["target_branch"],
            issue_number=row["issue_number"],
            issue_title=row["issue_title"],
            state=row["state"],
            pr_number=row["pr_number"],
            pr_url=row["pr_url"],
            size=row["size"],
            last_attempt=row["last_attempt"],
            error=row["error"],
            enqueued_at=row["enqueued_at"],
            # #1077: column added via migration; rows written before it
            # existed read back as NULL, so fall back to "work" (the
            # pre-existing close-on-merge behavior for those entries).
            assignment_type=row["assignment_type"] or "work",
            # #1213: column added via migration; NULL (pre-migration rows)
            # and '[]' (explicit "no override") both decode to [] — the
            # gate falls back to config.pipeline.default_gates for either.
            required_gates=json.loads(row["required_gates"]) if row["required_gates"] else [],
            # #1892: column added via migration; NULL (pre-migration rows)
            # decodes to 0 — no auto-reruns spent yet, same as a fresh entry.
            ci_infra_reruns=row["ci_infra_reruns"] or 0,
            # #2197: same NULL-to-0 decoding as ci_infra_reruns above, for
            # rows predating this column.
            ci_stale_reruns=row["ci_stale_reruns"] or 0,
            # #2252: same NULL-to-0/'' decoding as the other rerun counters
            # above, for rows predating these columns.
            ci_flaky_reruns=row["ci_flaky_reruns"] or 0,
            ci_flaky_pending=row["ci_flaky_pending"] or "",
            # #2347: same NULL-to-0 decoding as ci_infra_reruns above, for
            # rows predating this column.
            ci_unreadable_reruns=row["ci_unreadable_reruns"] or 0,
            # #2510: column added via migration; NULL (pre-migration rows)
            # decodes to 0 — no CI-fix dispatches spent yet, same as a fresh
            # entry.
            ci_fix_dispatches=row["ci_fix_dispatches"] or 0,
            # #3011: same NULL-to-''/0 decoding as the columns above, for
            # rows predating these migrations.
            ci_fix_head_sha=row["ci_fix_head_sha"] or "",
            ci_fix_noop_streak=row["ci_fix_noop_streak"] or 0,
            # #3114 review fix: column added via migration; NULL/'' (rows
            # predating this migration, or an entry that has never had a
            # detail fetch attempted) decodes to the same "no cache" shape
            # as a fresh entry's own defaults.
            ci_fix_detail_sha=row["ci_fix_detail_sha"] or "",
            ci_fix_detail_json=row["ci_fix_detail_json"],
            # #3263: same NULL-to-''/None decoding as ci_fix_detail_sha/
            # ci_fix_detail_json above, for rows predating this migration.
            ci_seen_checks_sha=row["ci_seen_checks_sha"] or "",
            ci_seen_check_names_json=row["ci_seen_check_names_json"],
            # #3754: same NULL-to-'' decoding as ci_seen_checks_sha above,
            # for rows predating this migration.
            ci_rerun_budget_sha=row["ci_rerun_budget_sha"] or "",
            # #4071: same NULL-to-0 decoding as ci_infra_reruns above, for
            # rows predating this column.
            ci_stuck_reruns=row["ci_stuck_reruns"] or 0,
            # #4254: same NULL-to-'' decoding as ci_rerun_budget_sha above,
            # for rows predating this column.
            ci_stuck_pending_token=row["ci_stuck_pending_token"] or "",
        )
        for row in rows
    ]


_MERGE_QUEUE_UPSERT_COLUMNS = (
    "assignment_id", "repo_name", "repo_github", "branch",
    "target_branch", "issue_number", "issue_title", "state",
    "pr_number", "pr_url", "size", "last_attempt", "error", "enqueued_at",
    "assignment_type", "required_gates", "ci_infra_reruns",
    "ci_stale_reruns", "ci_flaky_reruns", "ci_flaky_pending",
    "ci_unreadable_reruns", "ci_fix_dispatches",
    "ci_fix_head_sha", "ci_fix_noop_streak",
    "ci_fix_detail_sha", "ci_fix_detail_json",
    "ci_seen_checks_sha", "ci_seen_check_names_json",
    "ci_rerun_budget_sha", "ci_stuck_reruns", "ci_stuck_pending_token",
)


def _merge_queue_upsert_params(item: QueuedMerge) -> tuple:
    return (
        item.assignment_id, item.repo_name, item.repo_github,
        item.branch, item.target_branch, item.issue_number,
        item.issue_title, item.state, item.pr_number, item.pr_url,
        item.size, item.last_attempt, item.error, item.enqueued_at,
        item.assignment_type, json.dumps(list(item.required_gates or [])),
        item.ci_infra_reruns, item.ci_stale_reruns,
        item.ci_flaky_reruns, item.ci_flaky_pending,
        item.ci_unreadable_reruns, item.ci_fix_dispatches,
        item.ci_fix_head_sha, item.ci_fix_noop_streak,
        item.ci_fix_detail_sha, item.ci_fix_detail_json,
        item.ci_seen_checks_sha, item.ci_seen_check_names_json,
        item.ci_rerun_budget_sha, item.ci_stuck_reruns,
        item.ci_stuck_pending_token,
    )


def save_queue(items: list[QueuedMerge]) -> None:
    """Upsert every entry in *items* into the merge queue, keyed on
    ``assignment_id`` — insert a row that doesn't exist yet, update one that
    does, never touch any other row.

    The insert-vs-update decision is made by the database itself
    (``INSERT ... ON CONFLICT (assignment_id) DO UPDATE``, via
    :func:`coord.sql.upsert`, backed by the ``idx_merge_queue_assignment_id``
    UNIQUE index) rather than by this call reading ``cursor.rowcount`` off a
    separate UPDATE to decide whether to fall through to an INSERT. On the
    shared, multi-threaded SQLite connection every ``get_connection()``
    caller writes through, ``rowcount`` is ``sqlite3_changes()`` — a
    per-connection value another thread's statement can overwrite in the
    gap between this call's own statement and the read of it (see
    ``coord.state.claim_review_post``'s #3668 comment for the mechanism) —
    which could either skip inserting a genuinely new row or insert a
    second row for one that already exists. A single atomic statement per
    item has no such gap, on SQLite or Postgres.

    Removing a row from the table entirely is not something a save can do
    by omission — passing a shorter *items* list leaves the missing rows
    exactly as they were. See :func:`drop_entry` / :func:`delete_entries`
    for the explicit, audited way to do that.
    """
    if not items:
        return
    conn = get_connection()

    def _write() -> None:
        with conn:
            for item in items:
                sql.upsert(
                    conn, "merge_queue", _MERGE_QUEUE_UPSERT_COLUMNS,
                    _merge_queue_upsert_params(item),
                    conflict_columns=["assignment_id"],
                )

    # #2802: ride out transient `database is locked` contention the same way
    # every other write in the module does — a bare write here left a
    # review-dispatch drain aborting mid-flight on lock contention with no
    # retry, stranding downstream queue rows behind it.
    retry_on_locked(_write)


def rekey_entry(old_assignment_id: str, entry: "QueuedMerge") -> bool:
    """Re-point the merge_queue row currently keyed to *old_assignment_id*
    so it is keyed to ``entry.assignment_id`` instead, writing every other
    field on *entry* too. Returns ``True`` when a row existed under
    *old_assignment_id* at the start of this call (i.e. an actual rename
    happened, as opposed to just upserting *entry* fresh).

    :func:`save_queue` upserts by the item's CURRENT ``assignment_id`` — a
    caller that changes ``assignment_id`` in place (a re-key, not an
    ordinary field update) must say so explicitly by naming the row's OLD
    key, or the upsert can't find the existing row under its old identity
    and inserts a second one instead of renaming the first.
    :func:`refresh_entry_assignment` is the one caller that re-keys (a
    review-bounce fix taking over an entry originally keyed to the
    pre-bounce work assignment).

    Deletes whatever row sits under *old_assignment_id* (if any) and
    upserts *entry* under its own key, in one transaction — rather than an
    UPDATE whose success is read off ``cursor.rowcount``, which is
    unreliable on the shared SQLite connection (see :func:`save_queue`'s
    docstring). Deciding from a read-back instead means the result is
    correct however a concurrent writer's rename or insert lands: if some
    other call already created (or renamed another row into)
    ``entry.assignment_id`` first, this call's delete still clears the
    stale old-keyed row and its upsert still lands *entry*'s current
    fields on the surviving row.
    """
    if old_assignment_id == entry.assignment_id:
        save_queue([entry])
        return True
    conn = get_connection()
    params = _merge_queue_upsert_params(entry)

    def _write() -> bool:
        with conn:
            existed = sql.execute(
                conn,
                "SELECT 1 FROM merge_queue WHERE assignment_id = ?",
                (old_assignment_id,),
            ).fetchone() is not None
            sql.execute(
                conn,
                "DELETE FROM merge_queue WHERE assignment_id = ?",
                (old_assignment_id,),
            )
            sql.upsert(
                conn, "merge_queue", _MERGE_QUEUE_UPSERT_COLUMNS, params,
                conflict_columns=["assignment_id"],
            )
            return existed

    return retry_on_locked(_write)


def delete_entries(
    entries: list["QueuedMerge"], *, reason: str, actor: str = "system"
) -> int:
    """Remove exactly the ``merge_queue`` rows for *entries*, by key, inside
    one transaction — each deleted row gets its own ``queue_entry_removed``
    audit row naming *reason*, best-effort (``record_audit`` swallows its
    own failures, so a commit can land with no matching audit row).

    The explicit, audited counterpart to :func:`save_queue`'s upsert-only
    contract. A caller that genuinely wants rows gone (``coord merge
    --drop``'s single-entry :func:`drop_entry`, :func:`
    prune_stale_queue_entries`'s batch) must say so by key here rather than
    by omitting rows from a ``save_queue`` list — a stale snapshot omits
    rows it simply never saw, which silently drops them rather than
    expressing a real removal intent.

    An entry already gone by the time this runs (e.g. removed by a
    concurrent writer) is not re-added and not double-counted — only rows
    this call itself deletes are audited and counted in the return value.
    Whether a row existed is decided by reading it back before the DELETE,
    not from ``cursor.rowcount`` (unreliable on the shared SQLite
    connection — see :func:`save_queue`'s docstring); a misread there would
    mean a real removal goes unaudited, or a no-op gets logged as one.
    """
    if not entries:
        return 0
    conn = get_connection()
    removed: list[QueuedMerge] = []

    def _write() -> None:
        removed.clear()  # reset so a retried attempt doesn't double-count
        with conn:
            for entry in entries:
                existed = sql.execute(
                    conn,
                    "SELECT 1 FROM merge_queue WHERE assignment_id = ?",
                    (entry.assignment_id,),
                ).fetchone() is not None
                sql.execute(
                    conn,
                    "DELETE FROM merge_queue WHERE assignment_id = ?",
                    (entry.assignment_id,),
                )
                if existed:
                    removed.append(entry)

    retry_on_locked(_write)

    for entry in removed:
        record_audit(
            tier="business",
            category="merge_queue",
            event_type="queue_entry_removed",
            actor=actor,
            summary=(
                f"Removed merge-queue entry for {entry.repo_name}"
                f"#{entry.issue_number} ({entry.branch}): {reason}"
            ),
            repo=entry.repo_name,
            issue=entry.issue_number,
            assignment_id=entry.assignment_id,
            details={"reason": reason, "state": entry.state},
        )
    return len(removed)


# ── Merged-history lookups (#1107 Part 3) ───────────────────────────────────
#
# `housekeeping.sweep()` archives MERGED merge_queue rows older than the
# archive retention window into `merge_queue_archive` (same move-not-delete
# pattern as `assignments`/`notifications`) so the live table stays bounded
# instead of growing forever. `enqueue_approved_work()` and `staging_items()`
# both dedup on "(repo, issue) already merged" to avoid re-surfacing an issue
# whose prior work attempt already shipped — once the winning entry ages out
# of the live table, that check must still see it, so it consults the
# archive too.

def _archived_merged_issue_keys(conn: sqlite3.Connection) -> set[tuple[str, int]]:
    """(repo_name, issue_number) pairs recorded MERGED in the archive.

    `merge_queue_archive` only exists once a housekeeping sweep has archived
    at least one row (or archiving is disabled entirely), so this is
    defensive against the table being absent.
    """
    try:
        rows = sql.execute(
            conn,
            "SELECT repo_name, issue_number FROM merge_queue_archive WHERE state = ?",
            (MERGED,),
        ).fetchall()
    except sql.driver_errors() as exc:  # #2784: not just sqlite3.OperationalError
        # "no such table" surfaces as a *different* driver-named exception
        # per backend (sqlite3.OperationalError vs psycopg.errors.
        # UndefinedTable), so this must go through the dialect seam or the
        # not-yet-archived case becomes an uncaught crash on Postgres.
        #
        # #2983: and catching it is only half the job. `conn` here is the
        # process-lived `get_connection()` singleton, which the caller
        # (`merged_issue_keys`, and in turn `enqueue_approved_work` /
        # `staging_items`) keeps writing and reading through long after this
        # returns — on Postgres the swallowed UndefinedTable aborts that
        # connection's transaction, so the "archive doesn't exist yet"
        # degrade turned every subsequent statement into
        # InFailedSqlTransaction. Nothing uncommitted is at risk: this
        # function only reads, and on Postgres the abort had already
        # discarded anything pending regardless.
        rollback_after_driver_error(conn, exc)
        return set()
    return {(r["repo_name"], r["issue_number"]) for r in rows}


def merged_issue_keys() -> set[tuple[str, int]]:
    """All ``(repo_name, issue_number)`` pairs ever recorded MERGED.

    Unions the live ``merge_queue`` table with ``merge_queue_archive`` so
    callers get a correct answer regardless of whether the winning entry has
    since been archived by ``housekeeping.sweep()``.
    """
    conn = get_connection()
    live = {
        (r["repo_name"], r["issue_number"])
        for r in sql.execute(
            conn,
            "SELECT repo_name, issue_number FROM merge_queue WHERE state = ?",
            (MERGED,),
        ).fetchall()
    }
    return live | _archived_merged_issue_keys(conn)


# ── Enqueue ──────────────────────────────────────────────────────────────

def enqueue(
    assignment: Assignment,
    repo_github: str,
    target_branch: str,
    config=None,
    board=None,
    gh_ops: "GhOps | None" = None,
) -> QueuedMerge | None:
    """Add a completed assignment to the queue if it isn't already there.

    Returns the new entry, or None if it was already queued, has no branch,
    or (#946) *config* was supplied and ``passes_merge_gates`` rejects it —
    i.e. review/smoke are required but not yet satisfied.  ``config`` (and
    ``board``) are optional and default to ``None`` for backward
    compatibility with existing callers (notably tests that seed the queue
    directly); passing ``None`` skips the gate check entirely rather than
    failing closed, since without a config there's no way to know which
    gates apply.

    #2085: when *config* IS supplied, the gate check runs against
    :func:`live_gate_entry` — never against the raw *assignment*. An
    ``Assignment`` has no ``branch_head_sha``/``branch_patch_id`` attribute
    at all, so handing it straight to :func:`passes_merge_gates` made
    :func:`has_approved_review`'s #821 freshness check permanently
    *unconfirmable*: every review carrying a real ``review_head_sha`` (i.e.
    virtually every modern approval) failed closed, turning this gate into
    one that can never pass. ``repo_github`` and ``target_branch`` are
    already parameters here, so the confirmation data is built rather than
    demanded — a caller cannot reintroduce that regression by forgetting to
    thread *gh_ops* through, which is exactly how the dashboard's enqueue
    path was missed when the other four raw-``Assignment`` gate call sites
    were fixed.

    *gh_ops* defaults to the live :mod:`coord.github_ops` module (only
    consulted when *config* is set, so a gate-less enqueue stays as
    I/O-light as before, and only alongside the ``get_branch_diff_size``
    call this function already makes). Pass an explicit stub to inject a
    fake; a lookup failure degrades to the conservative "unconfirmed"
    refusal, never a silent pass.

    Dedup is by ``(repo_github, branch)`` — the queue's natural key is the
    branch we'd merge, not the assignment_id.  Multiple work assignments
    routinely target the same branch (original + fix-1 in the auto-loop,
    original + PR-creator from ``coord pr``); they should not produce
    duplicate rows. (#274)
    """
    if not assignment.branch:
        return None
    if config is not None:
        if gh_ops is None:
            from coord import github_ops as _live_gh  # noqa: PLC0415

            gh_ops = _live_gh
        gate_entry = live_gate_entry(assignment, repo_github, target_branch, gh_ops)
        if not passes_merge_gates(gate_entry, config, board, gh_ops=gh_ops):
            return None
    items = load_queue()
    if any(
        x.assignment_id == assignment.assignment_id
        or (x.repo_github == repo_github and x.branch == assignment.branch)
        for x in items
    ):
        return None
    # #776: populate size eagerly at enqueue time via the compare API so the
    # displayed order matches the merge order without waiting for a PR to be
    # opened.  Fail-open: size=None keeps the entry at the back of the queue.
    from coord import github_ops as _gho  # noqa: PLC0415
    try:
        diff_size: int | None = _gho.get_branch_diff_size(
            repo_github, target_branch, assignment.branch
        ) or None
    except Exception:  # noqa: BLE001
        diff_size = None

    entry = QueuedMerge(
        assignment_id=assignment.assignment_id or "",
        repo_name=assignment.repo_name,
        repo_github=repo_github,
        branch=assignment.branch,
        target_branch=target_branch,
        issue_number=assignment.issue_number,
        issue_title=assignment.issue_title,
        size=diff_size,
        enqueued_at=time.time(),
        assignment_type=assignment.type,
        # #1213: snapshot the resolved gate list at enqueue time (commit-
        # bound) rather than leaving requires_review/requires_smoke to
        # re-resolve it from the live board later.
        required_gates=list(assignment.required_gates or []),
    )
    items.append(entry)
    save_queue(items)
    return entry


def enqueue_approved_work(config, board=None) -> list[str]:
    """Enqueue / re-key merge-queue entries for all approved + tested done work.

    Scans ``board.completed`` for done assignments whose ``type`` is in
    :data:`coord.models.WORK_LIKE_TYPES` (``"work"`` or ``"mock-author"``,
    #930) and, for each that satisfies ALL three conditions:

    1. Review gate OK — ``requires_review(a, config)`` is False, **or** an
       approved review exists on the board (``has_approved_review``) that
       still covers the branch's LIVE current head (#2085: confirmed via
       :func:`live_gate_entry`, not the raw ``Assignment``, which has no SHA
       to compare against).
    2. Smoke gate OK — ``requires_smoke(a, config)`` is False, **or** the
       work assignment carries a ``test_state in ('passed', 'skipped')``
       verdict (``has_smoke_verdict``).
    3. Not terminal on GitHub — ``work_is_terminal`` returns False (issue still
       open, or the PR that merged is not this branch's *current* commit —
       #1150: a historical merge on a reused branch, e.g. from ``--fix-of``
       continuing on the same branch, must not block enqueue of new commits
       pushed on top of it). This is checked directly against GitHub per
       assignment rather than via a queue-derived "already merged" shortcut,
       since a MERGED entry for the same ``(repo, issue)`` pair may belong to
       an entirely different branch/commit than the one being considered here.

    …calls :func:`refresh_entry_assignment` so the entry is **created** (when
    the work was never enqueued) or **re-keyed** to the latest fix assignment
    (the #292 bounce fix).  :func:`enqueue` is *not* used because it cannot
    update an existing entry's ``assignment_id``; ``refresh_entry_assignment``
    handles both cases.

    Idempotent: a second call with the same board produces no further changes
    (``refresh_entry_assignment`` is a no-op when the entry already exists and
    is keyed correctly).

    #1490: a fix/bounce cycle piles up more than one ``WORK_LIKE_TYPES`` row
    on the *same* branch (the original dispatch plus every retry), and each
    stays in ``board.completed`` forever. Processing every such row
    independently — the pre-#1490 behaviour — re-keyed the branch's one
    queue entry once per row, every single tick, because the review/smoke
    gates are resolved over the whole branch chain (so even a *failed*-test
    row passes them) and there was nothing to stop each row's turn from
    winning the re-key. :func:`group_branch_candidates` now resolves every
    branch to a single winner up front (the most-recently-dispatched row
    with a passed/skipped verdict — falling back to the most recent row
    overall when none has passed yet); every other row on that branch is
    logged (:func:`_log_superseded`) and never touches the queue.

    Returns a list of assignment IDs for which an entry was created or updated.
    Call sites use this list for diagnostic logging; callers that don't need it
    can discard the return value.

    Called from the daemon passive tick (:func:`coord.serve_app._passive_tick`)
    on every interval so approved work enters the queue without requiring a
    manual ``coord merge`` run (#736 / #217 invisible limbo).
    """
    from coord import github_ops as _gho  # noqa: PLC0415

    if board is None:
        from coord.state import build_board as _build_board  # noqa: PLC0415
        board = _build_board()

    changed: list[str] = []
    terminal_cache: dict = {}
    milestone_cache: dict = {}

    completed = list(getattr(board, "completed", []) or [])
    existing_queue = load_queue()

    for a, superseded in group_branch_candidates(completed):
        for row in superseded:
            _log_superseded(row)

        branch = a.branch
        aid = a.assignment_id
        repo_name = a.repo_name
        repo_cfg = config.repo(repo_name)
        if repo_cfg is None:
            continue

        # Skip if the assignment is already in the queue under its own ID.
        # refresh_entry_assignment would create a second entry when no entry
        # exists with a matching branch, even if one exists with the same
        # assignment_id (e.g. seeded with a different branch in the queue).
        # This guard prevents double-entries; re-keying is still handled
        # because for fix-work the new aid is NOT yet in the queue.
        if any(x.assignment_id == aid for x in existing_queue):
            continue

        # #934: target the milestone's `feature/ms-NN` branch, not
        # `default_branch`, when this issue belongs to a milestone and the
        # repo opted into the develop + feature-branch-per-milestone git
        # model. The milestone lookup itself is skipped entirely (no `gh`
        # call) when the repo hasn't opted in — fails open to
        # `default_branch`, today's behavior, unchanged.
        # #2085: resolved BEFORE the gate check now (it used to run after) —
        # `live_gate_entry` below needs a target_branch to populate the
        # #821/#1479 freshness anchors live.
        from coord.branch_model import resolve_base_branch_for_issue_number  # noqa: PLC0415

        target_branch = resolve_base_branch_for_issue_number(
            repo_cfg,
            repo_cfg.github,
            getattr(a, "issue_number", 0),
            cache=milestone_cache,
        )

        # Gates 1+2: review + smoke, via the shared predicate (#946) so this
        # path stays in lockstep with the `coord merge` auto-enqueue loop and
        # the raw `enqueue()` helper.  Only blocks when a gate is configured
        # AND not satisfied — passes_merge_gates itself no-ops a disabled gate.
        #
        # #2085: `a` is a raw work Assignment — it has no `branch_head_sha`/
        # `branch_patch_id`/`repo_github`/`target_branch` attribute at all,
        # so handing it straight to `passes_merge_gates` made
        # `has_approved_review`'s #821 SHA-freshness check permanently
        # unconfirmable (fails closed on every review that carries a real
        # `review_head_sha` — i.e. virtually every modern approval, not just
        # the superseded-approval case this gate exists to catch).
        # `live_gate_entry` builds the same live-anchored synthetic entry
        # `coord.gates.build_gate_report` uses, so a genuinely fresh approval
        # can still be confirmed via `_gho` (already available in this
        # function for the terminal-state check below).
        gate_entry = live_gate_entry(a, repo_cfg.github, target_branch, _gho)
        scoped_block_reason: str | None = None
        if not passes_merge_gates(gate_entry, config, board, gh_ops=_gho):
            # #3993: a review-gate failure that is actually a voided
            # approval — a prior `approve`/`request-changes` the branch's
            # patch-id has since moved past, under a DONE bounded fix
            # (conflict-fix rebase, ci-fix, or ordinary fix round) — still
            # needs an entry, in PENDING state with the block reason
            # recorded on `entry.error`, so
            # `coord.review.dispatch_scoped_reviews_for_queue`'s scan (which
            # only ever looks at PENDING merge-queue entries) has a row to
            # find and re-review. Without this, a drive whose only recovery
            # path is `enqueue_approved_work` (the daemon tick, `coord
            # notify`, the drive-queue tick, and the `--only` retry) can
            # never create that entry — it refuses every gate-blocked row —
            # and the voided approval is never re-checked (#1695's scan,
            # which DOES enqueue a gate-blocked row, is a `coord merge`
            # no-`--only` pass the drive never runs).
            #
            # Any other shape (smoke/uat failing, or a review gate with no
            # prior approval to scope around) is still a hard skip here —
            # that row needs a FULL review or a real fix, not an entry this
            # function has no business creating.
            scoped_block_reason = scoped_review_block_reason_for_entry(
                gate_entry, config, board, gh_ops=_gho,
            )
            if scoped_block_reason is None:
                continue

        # Gate 3: not already terminal on GitHub (merged / closed).  Fail OPEN
        # on transient gh errors so a network blip never blocks a real enqueue.
        #
        # #2639: this function processes WORK_LIKE_TYPES rows (not just
        # type='work' — see module docstring), so a test-author/mock-author
        # `a` must not trust its (tracking-issue) `issue_number`'s closed
        # state, or a closed epic silently blocks its enqueue forever.
        if _gho.work_is_terminal(
            repo_cfg.github,
            getattr(a, "issue_number", 0),
            branch,
            cache=terminal_cache,
            trust_issue_closed=trust_issue_closed_for(getattr(a, "type", None)),
        ):
            continue

        if refresh_entry_assignment(
            a,
            repo_github=repo_cfg.github,
            target_branch=target_branch,
            error=scoped_block_reason,
        ):
            changed.append(aid)

    return changed


def find_queue_entry_for_assignment(
    items: Iterable["QueuedMerge"],
    assignment: Assignment,
    repo_github: str | None,
) -> "QueuedMerge | None":
    """Resolve *assignment* to its merge-queue entry, the SAME match
    :func:`refresh_entry_assignment` uses to decide create-vs-re-key:
    ``(repo_github, branch)`` first, falling back to ``assignment_id``
    alone.

    #4382: a branch can be queued under a DIFFERENT ``assignment_id`` than
    the one a caller is holding — :func:`group_branch_candidates`'s own
    winner (the most-recently-dispatched row with a passed/skipped smoke
    verdict) can differ from ``coord.notify``'s ``_pipeline_heads`` (the
    most-recently-dispatched row, full stop, no verdict preference). A
    caller asking "does *this* assignment's branch already have a queue
    entry" by exact ``assignment_id`` alone can answer "no" even though
    :func:`enqueue_approved_work` already created one — just keyed to the
    sibling assignment `group_branch_candidates` picked as that branch's
    winner. Every caller asking that question must use this one match, or
    it can disagree with what ``enqueue_approved_work`` itself just did.
    """
    branch = assignment.branch
    return next(
        (
            x for x in items
            if (repo_github is not None and branch and x.repo_github == repo_github
                and x.branch == branch)
            or x.assignment_id == assignment.assignment_id
        ),
        None,
    )


# States in which a queue entry is still something `enqueue_approved_work`/
# `refresh_entry_assignment` would actually touch. The mirror of
# `_RESOLVE_TERMINAL_STATES` (MERGED, SKIPPED) plus HUMAN_REQUIRED — once an
# entry reaches any of these, `refresh_entry_assignment` deliberately leaves
# it alone ("don't touch terminal entries"), so finding one by
# `find_queue_entry_for_assignment` is never evidence that a DIFFERENT,
# newer assignment sharing its branch was ever enqueued (#4382: e.g. a
# `--fix-of` leg reusing a branch whose previous occupant already merged).
LIVE_QUEUE_STATES = (PENDING, MERGING, CONFLICT)


def find_live_queue_entry_for_assignment(
    items: Iterable["QueuedMerge"],
    assignment: Assignment,
    repo_github: str | None,
) -> "QueuedMerge | None":
    """Like :func:`find_queue_entry_for_assignment`, but only counts an entry
    still in :data:`LIVE_QUEUE_STATES`.

    #4382: a MERGED/SKIPPED/HUMAN_REQUIRED entry can share *assignment*'s
    ``(repo_github, branch)`` while being the terminal record of a wholly
    different, earlier assignment on that same branch — not a queue entry
    `enqueue_approved_work` ever created or touched for *assignment*. A
    caller asking "is this assignment's branch already queued for merge"
    must use this function, not the raw match, or a stale terminal entry
    reads as a live success that never happened.
    """
    entry = find_queue_entry_for_assignment(items, assignment, repo_github)
    if entry is not None and entry.state not in LIVE_QUEUE_STATES:
        return None
    return entry


def refresh_entry_assignment(
    assignment: Assignment,
    repo_github: str,
    target_branch: str,
    *,
    error: str | None = None,
) -> bool:
    """Ensure a PENDING queue entry exists for *assignment*'s branch and
    is keyed to *assignment*.

    #292 (Defect 2): after a review bounce the entry was created during an
    earlier ``coord merge`` run and is keyed to the *original* work
    assignment.  When the fix work gets approved, the entry's
    ``assignment_id`` must be updated so ``has_approved_review`` (and the
    matching TUI check) can find the approval.

    - If no entry exists for the branch, one is created (same as
      ``enqueue``).
    - If an entry already exists keyed to a different assignment on the
      same branch and its state is ``PENDING``, its ``assignment_id`` is
      updated and any stale ``"review required"`` error is cleared.
    - If the entry is in a terminal state (MERGED, CONFLICT, etc.) it is
      left untouched.

    *error* (#3993), when given, is stamped onto ``entry.error`` whether
    the entry is freshly created or re-keyed — the block-reason string a
    caller (:func:`scoped_review_block_reason_for_entry` /
    :func:`scoped_review_block_reason`) already computed, so an entry
    created for a row the review gate still blocks visibly records WHY
    instead of reading as an ordinary clean PENDING row — the same
    visibility #1695's ``coord merge`` auto-enqueue scan gives a
    gate-blocked row. ``None`` (the default) preserves the pre-#3993
    behaviour of an unset error on a fresh entry.

    Returns ``True`` when a change was made (entry created or updated).
    """
    from coord import github_ops as _gho  # noqa: PLC0415

    if not assignment.branch or not assignment.assignment_id:
        return False
    items = load_queue()
    # Match by (repo_github, branch) first; also accept a match by
    # assignment_id alone so that a queue entry with a different branch but
    # the same assignment_id (e.g. a test-seeded entry or a manually-created
    # entry) is treated as "already present" rather than spawning a second
    # row. #4382: the SAME match other callers need to answer "does this
    # assignment's branch already have a queue entry" — see
    # `find_queue_entry_for_assignment`.
    existing = find_queue_entry_for_assignment(items, assignment, repo_github)
    if existing is None:
        # #776: populate size eagerly (same as enqueue()) and record enqueued_at.
        try:
            diff_size: int | None = _gho.get_branch_diff_size(
                repo_github, target_branch, assignment.branch
            ) or None
        except Exception:  # noqa: BLE001
            diff_size = None

        entry = QueuedMerge(
            assignment_id=assignment.assignment_id,
            repo_name=assignment.repo_name,
            repo_github=repo_github,
            branch=assignment.branch,
            target_branch=target_branch,
            issue_number=assignment.issue_number,
            issue_title=assignment.issue_title,
            size=diff_size,
            enqueued_at=time.time(),
            assignment_type=assignment.type,
            # #1213: snapshot the resolved gate list, same as enqueue().
            required_gates=list(assignment.required_gates or []),
            error=error,
        )
        items.append(entry)
        save_queue(items)
        return True
    if existing.assignment_id == assignment.assignment_id:
        return False  # already correct
    if existing.state != PENDING:
        return False  # don't touch terminal entries (MERGED, CONFLICT, etc.)
    old_assignment_id = existing.assignment_id
    existing.assignment_id = assignment.assignment_id
    # #1077 (review round 1): do NOT overwrite existing.assignment_type here.
    # assignment_type is a structural property of the branch/issue pairing,
    # fixed once at enqueue() time -- not something to refresh from whatever
    # assignment last touched the branch. A review-bounce fix worker is
    # unconditionally dispatched with type="work" (auto_loop.py's
    # _dispatch_fix_for_review), regardless of the original assignment's
    # type, so re-keying assignment_type here would clobber a "mock-author"
    # entry back to "work" on every ordinary request-changes round trip --
    # silently re-enabling the close-on-merge behavior this issue fixed.
    # assignment_id legitimately needs to track the latest fix (for
    # approval-lookup purposes via has_approved_review), but assignment_type
    # does not -- a bounce/fix iteration is conceptually still "fixing the
    # same PR", so the type set at enqueue() stays authoritative.
    # Clear a stale "review required" error now that a fresh approval arrived.
    if existing.error == "review required but not approved":
        existing.error = None
    # #3993: record the caller-supplied block reason even on a re-key — a
    # row re-pointed at a new fix assignment can still be blocked (the
    # scoped-review-eligible shape this function exists to make visible).
    if error is not None:
        existing.error = error
    # #3992: this mutation changes the row's own key (assignment_id), not
    # just a field on it — `rekey_entry` updates the row found under its
    # OLD key rather than a plain `save_queue([existing])` upsert, which
    # would match on the NEW key, find nothing, and insert a second row
    # instead of renaming this one.
    rekey_entry(old_assignment_id, existing)
    return True


def clear_stale_smoke_error_for_assignment(assignment_id: str) -> bool:
    """Clear a persisted ``"smoke test verdict is stale: …"`` ``error`` on
    every ``PENDING`` queue entry keyed to *assignment_id* (#3917).

    Mirrors :func:`refresh_entry_assignment`'s "clear a stale 'review
    required' error now that a fresh approval arrived" step just above, for
    the smoke gate's own #420 staleness wording — the one case that step
    never covered. ``entry.error`` is otherwise only refreshed by
    :func:`process` (a real merge attempt) or ``refresh_entry_assignment``
    (a review approval); a *test* verdict re-stamped outside either of
    those (the normal case — a conflict-fix push, then a re-test, with no
    `coord merge` tick in between) left a stale-smoke refusal standing
    indefinitely, naming a branch/base pair the fresh verdict had already
    superseded (quadraui#2173: five re-tests against a correctly-updated
    head, all aimed at a persisted error nothing had cleared).

    Called from :func:`coord.state._stamp_test_staleness_anchor`
    immediately after a terminal (passed/skipped) verdict's own fresh
    anchor SHAs are captured — i.e. only once that caller has a *confirmed*
    live observation that a new verdict landed, never merely because a
    verdict of some kind was recorded. This does not assert the smoke gate
    now passes (only a live :func:`evaluate_smoke_verdict` call, with real
    ``gh_ops``, can confirm that) — it only retires a diagnostic string that
    is provably about the SUPERSEDED verdict, so the next reader (a live
    ``coord merge`` attempt, ``coord drive``, board-doctor) re-derives the
    current gate state instead of parroting stale text forever.

    Best-effort by design (same posture as its caller): returns ``False``
    on any lookup failure rather than raising, since a failed cache-clear
    must never fail the verdict write it rides along with.
    """
    if not assignment_id:
        return False
    try:
        items = load_queue()
    except Exception:  # noqa: BLE001 — best-effort; see docstring.
        return False
    changed = False
    for entry in items:
        if entry.assignment_id != assignment_id:
            continue
        if entry.state != PENDING:
            continue
        if entry.error and entry.error.startswith(_STALE_GATE_ERROR_PREFIXES):
            entry.error = None
            changed = True
    if changed:
        try:
            save_queue(items)
        except Exception:  # noqa: BLE001 — best-effort; see docstring.
            return False
    return changed


# ── Stale-conflict reconciliation (#1477) ───────────────────────────────────

# A HUMAN_REQUIRED entry's `error` is not always the pristine original
# conflict message: `coord.reconcile`'s conflict-fix completion hook builds
# several of its own escalation messages as `f"{existing_error}; ..."`,
# prefixing a fresh explanation onto whatever was already there rather than
# replacing it. `classify_conflict` only pattern-matches wording, so a
# message carrying one of these prefixes can still contain a `_REBASEABLE_
# SIGNALS` phrase from the ORIGINAL conflict text and classify as
# "rebaseable" even though the actual latch reason has nothing to do with
# mergeability (the branch's content already landed elsewhere, a worker was
# killed by a usage-limit reset, a reword was refused as non-content-
# preserving, or an escalation attempt itself could not be dispatched).
# These phrases are the ones `reconcile_conflict_entries` must still
# recognize and refuse to unpark, even when `classify_conflict` disagrees.
_NON_MERGEABILITY_HUMAN_REQUIRED_SIGNALS = (
    "not a real conflict",  # usage-limit kill — never was a conflict
    "nothing to merge",  # already-upstream — content already landed elsewhere
    "manual reword required",  # reword worker declined a non-content-preserving rewrite
    "escalation could not be dispatched",  # ordinary conflict-fix escalation itself declined
)


def _is_non_mergeability_human_latch(error: str | None) -> bool:
    """True when ``error`` carries a known non-mergeability escalation
    phrase, even though it may also contain conflict wording from a
    prefixed original message (see ``_NON_MERGEABILITY_HUMAN_REQUIRED_
    SIGNALS`` above).
    """
    if not error:
        return False
    text = error.lower()
    return any(sig in text for sig in _NON_MERGEABILITY_HUMAN_REQUIRED_SIGNALS)


# #3871: the ONE additional phrase (on top of `_NON_MERGEABILITY_HUMAN_
# REQUIRED_SIGNALS` above) that means a HUMAN_REQUIRED latch was NOT an
# automated conflict-fix giving up on a real conflict — a worker completed
# clean but the branch never actually moved (a missing or rejected push).
# Deliberately kept OUT of `_NON_MERGEABILITY_HUMAN_REQUIRED_SIGNALS`
# itself: unlike every signal in that tuple, THIS one still describes a
# genuine mergeability question (the branch may become mergeable once the
# already-made fix is actually pushed, or settles on retry), so
# `reconcile_conflict_entries` must keep re-testing it against live
# mergeability rather than treating it as permanently parked.
CONFLICT_FIX_HEAD_UNMOVED_SIGNAL = "branch head did not move"

# #3902: prefix embedded in a head-unmoved HUMAN_REQUIRED entry's own
# `error` — immediately after CONFLICT_FIX_HEAD_UNMOVED_SIGNAL, by
# `coord.reconcile.on_conflict_fix_done` — naming the exact just-completed
# leg (its own `fix_assignment_id`) whose clean-but-unmoved exit produced
# this park. A LATER caller re-dispatching this row (`coord.
# board_doctor_permissions.sweep_redispatch_head_unmoved_conflict_fix`)
# reads this back via `head_unmoved_fix_assignment_id` to exclude exactly
# that row from the retry-cap walk, rather than guessing "the latest DONE
# conflict-fix linked to this entry" — a guess a conflict-fix that
# completes for an unrelated reason AFTER the park (a manual retry, or a
# different sweep tick) can silently outrank, loosening the cap #3871
# itself enforces.
HEAD_UNMOVED_FIX_ASSIGNMENT_MARKER_PREFIX = "head-unmoved-fix-assignment="

_HEAD_UNMOVED_FIX_ASSIGNMENT_RE = re.compile(
    re.escape(HEAD_UNMOVED_FIX_ASSIGNMENT_MARKER_PREFIX) + r"(\S+)"
)


def head_unmoved_fix_assignment_id(error: str | None) -> str | None:
    """Parse the #3902 head-unmoved-fix-assignment marker out of *error*.

    ``error`` accumulates a new marker on every head-unmoved park of the
    same row rather than replacing the previous one, so this takes the
    LAST match — the one that produced the row's *current* park — not
    the first. Returns ``None`` when no marker is present at all (a latch
    parked before this marker existed, or one that was never head-unmoved)
    and also when the captured id is empty, so a caller reading this
    always has an honest "not recorded" distinct from a real id, never a
    fabricated one.
    """
    if not error:
        return None
    matches = _HEAD_UNMOVED_FIX_ASSIGNMENT_RE.findall(error)
    if not matches:
        return None
    assignment_id = matches[-1].rstrip("].;,")
    return assignment_id or None


# The ONLY phrases that mean a mechanical or semantic conflict-fix worker
# actually ran and failed to resolve a real conflict. `coord.reconcile`
# writes each of these verbatim into `entry.error` at the one place that
# applies:
#   * "conflict-fix worker did not resolve" — the ordinary/semantic
#     mechanical attempt's own give-up (`on_conflict_fix_done`'s default
#     HUMAN_REQUIRED arm).
#   * "no tier-2 attempt made" — the worker judged the conflict SEMANTIC
#     (a real conflict) but `pipeline.escalate_semantic_conflicts` is off,
#     so the escalated attempt never ran — still a genuine give-up, just
#     without a second tier.
CONFLICT_FIX_GAVE_UP_SIGNALS = (
    "conflict-fix worker did not resolve",
    "no tier-2 attempt made",
)


def conflict_fix_actually_gave_up(error: str | None) -> bool:
    """True when ``error`` reads as an ACTUAL conflict-fix give-up — a
    mechanical or semantic worker ran and failed to resolve a real
    conflict — as opposed to every other cause that can land an entry on
    HUMAN_REQUIRED (a usage-limit kill, content already upstream, a reword
    worker's narrow refusal, a declined escalation dispatch, a worker that
    exited clean without ever pushing (#3871), a permission/branch-
    protection error surfaced verbatim from GitHub, a ci-fix retry-cap or
    no-op-streak latch, or simply no reason recorded at all).

    The ONE function :func:`coord.drive`'s HUMAN_REQUIRED exit text (and
    any other caller describing the latch to a human) must use, so neither
    invents its own copy of "was this a real give-up" (#2096) — the
    coordinator's own exit text previously claimed "an automated
    conflict-fix already gave up" unconditionally, which was simply false
    for every one of the non-give-up causes above.

    Matches POSITIVELY against :data:`CONFLICT_FIX_GAVE_UP_SIGNALS` rather
    than matching the absence of known non-give-up phrases: the latter
    makes "a conflict-fix gave up" the default for ANY unrecognized text —
    including GitHub's own raw permission/branch-protection error, a
    ci-fix cap latch, or an empty ``error`` — none of which a conflict-fix
    worker ever actually produced. Correct by construction instead: this
    is only ``True`` for the exact wording the one function that writes a
    genuine give-up (`coord.reconcile.on_conflict_fix_done`) actually uses.
    """
    if not error:
        return False
    text = error.lower()
    return any(sig in text for sig in CONFLICT_FIX_GAVE_UP_SIGNALS)


def _human_required_reason_known(error: str | None) -> bool:
    """True when *error* matches ANY recognized ``HUMAN_REQUIRED`` latch
    reason — the #4476 conflict-retry-cap marker, a CI-fix latch
    (:func:`is_ci_fix_human_latch`), a conflict-fix give-up, a
    non-mergeability escalation, a permission/branch-protection error, a
    plain rebaseable conflict, or a head-unmoved park.

    ``False`` means the latch reason was never recorded at all (#4476): a
    ``HUMAN_REQUIRED`` setter that transitioned the entry without rewriting
    ``error`` left whatever an EARLIER, unrelated event had written there —
    observed in the wild as a stale ``checks_pending`` ``"CI running: ..."``
    message quoted on a retry-cap latch hours after it stopped being true
    (quadraui#3799). :func:`reconcile_conflict_entries` does NOT treat this
    case as automatically eligible — a legacy ``"CI running: ..."``/``"CI
    failed: ..."`` shape is exactly as plausibly a pre-#4476 CI-fix latch as
    a pre-#4476 conflict-retry-cap latch, and only the latter is actually a
    mergeability question — it instead requires positive evidence
    (:func:`conflict_fix_ever_ran`) that a conflict-fix
    genuinely ran for the entry before treating the text as eligible.
    """
    if not error:
        return False
    return (
        is_conflict_retry_cap_latch(error)
        or is_ci_fix_human_latch(error)
        or conflict_fix_actually_gave_up(error)
        or _is_non_mergeability_human_latch(error)
        or classify_conflict(error) in ("human", "rebaseable")
        or CONFLICT_FIX_HEAD_UNMOVED_SIGNAL in error.lower()
    )


def conflict_fix_ever_ran(board: "Board", merge_entry_id: str | None) -> bool:
    """True when *board* holds ANY ``conflict-fix`` assignment, active or
    completed and in any status, dispatched for the merge entry
    *merge_entry_id*.

    The question here is "did a conflict-fix ever run for this entry?", not
    the cap-consumption question :func:`coord.conflict_fix.
    has_prior_conflict_fix` answers. That one ignores a ``done`` fix whose
    dispatch-time error differs from the current one, and that is exactly
    the shape a legacy retry-cap latch is left in: latched while its fix was
    still running, then the fix finished ``done`` and the row's ``error``
    was overwritten by unrelated text.
    """
    if merge_entry_id is None:
        return False
    return any(
        a.type == "conflict-fix" and a.review_of_assignment_id == merge_entry_id
        for a in list(board.active) + list(board.completed)
    )


def reconcile_conflict_entries(
    gh_ops: "GhOps", *, only: tuple[str, int] | None = None,
) -> list["MergeEvent"]:
    """Re-test stale conflict verdicts (``CONFLICT``, and retry-cap-latched
    ``HUMAN_REQUIRED``) against live mergeability and clear them when stale.

    A ``CONFLICT`` entry caches the ``gh pr merge`` failure message from
    whenever the queue last attempted it, and ``process()`` never looks at it
    again — it only ever iterates ``PENDING`` entries. When a conflict-fix
    worker lands a rebase, or a human pushes a fix by hand, the branch
    becomes clean but the entry sits parked on the old verdict forever,
    requiring a manual ``--drop`` → re-enqueue → ``--only`` incantation to
    notice.

    The same staleness bites a ``HUMAN_REQUIRED`` entry escalated after a
    conflict-fix retry-cap hit: if the branch was rebased or the conflict
    resolved by hand afterwards (e.g. a develop merge that happened to land
    after the latch), the cached error is now pure archaeology and nothing
    else re-checks it — a clean, approved branch stays blocked until a
    manual ``--override-human-required``. A retry-cap latch is recognized
    by its own #4476 marker (:func:`is_conflict_retry_cap_latch`) — never by
    re-classifying whatever text happens to currently sit in ``error``,
    which can have been overwritten by an unrelated later event (quadraui
    #3799: a stale ``"CI running: ..."`` message left the row stuck for 8+
    hours because nothing about it read as a conflict any more). Absent that
    marker, eligibility falls back to requiring BOTH that
    :func:`classify_conflict` reads the message as ``"rebaseable"`` AND that
    it does not carry one of the ``_NON_MERGEABILITY_HUMAN_REQUIRED_
    SIGNALS`` phrases (covers every latch :func:`coord.reconcile.
    on_conflict_fix_done` writes, predating the #4476 marker) — a
    permission/protection latch (``classify_conflict(...) == "human"``),
    and any latch whose actual cause was never a mergeability question in
    the first place (content already upstream, a usage-limit kill, a
    declined reword, a declined escalation), are left untouched.

    A CI-fix latch (:func:`is_ci_fix_human_latch` — a spent ci-fix retry
    cap, a no-op-streak escalation, or a sealed-confined give-up, all
    written by ``coord.commands.merge._dispatch_ci_fixes``) is a KNOWN
    reason but is NEVER eligible here, regardless of what
    :func:`classify_conflict` makes of it: a clean ``check_pr_mergeable``
    reports GitHub's CONTENT-conflict computation, which says nothing about
    whether CI itself would now pass. Unparking one would either flap
    straight back to ``HUMAN_REQUIRED`` next tick (the cap is still spent)
    or, for a sealed-confined latch, dispatch a fresh ci-fix worker against
    a reason its own text says retrying can never resolve.

    A latch whose ``error`` matches NO recognized reason at all
    (:func:`_human_required_reason_known` is ``False`` — a row latched
    before #4476 with no marker and no other recognizable wording, just a
    generic ``"CI running: ..."``/``"CI failed: ..."`` shape a pre-#4476
    conflict-retry-cap latch and a pre-#4476 CI-fix latch could equally have
    left behind) is treated as eligible ONLY when there is positive evidence
    a conflict-fix actually ran for this entry
    (:func:`conflict_fix_ever_ran`, against a board loaded once per call)
    — never on the strength of the stale text alone, which cannot
    distinguish the two. A ``"CI failed: ..."`` leftover on an entry with
    ci-fix dispatches stays parked even with that evidence. Absent that
    evidence (no board, or no conflict-fix history), it stays parked: leaving an ambiguous legacy row parked is
    strictly safer than risking exactly the CI-fix flapping/wasted-worker
    outcome this check exists to prevent.

    This re-tests GitHub's own mergeability computation for every eligible
    entry that has an open PR and, when it now reports clean, returns the
    entry to ``PENDING`` and clears the stored error so it re-enters the
    ordinary merge flow on this tick — no manual archaeology.

    Fail-closed by design: an entry with no PR yet, or whose mergeability
    can't be determined (``gh`` error, or GitHub still computing it — both
    surface as ``None`` from :meth:`GhOps.check_pr_mergeable`), is left
    untouched. Only an explicit ``True`` unparks it — never speculative.

    #1467: a ``MERGEABLE`` verdict only reflects *content* conflicts — it
    says nothing about whether a ``--rebase`` merge specifically will
    succeed, because GitHub reports a branch carrying a merge commit as
    ``MERGEABLE`` even though it flatly refuses to rebase-merge it. An
    entry parked on that particular refusal (:func:`is_rebase_refusal`)
    would otherwise unpark here, hit the exact same wall in :func:`process`,
    and re-park — an infinite loop once auto-drain is on (#1491). For those
    entries specifically, this also confirms via
    :meth:`GhOps.branch_has_merge_commit` that the branch has actually gone
    linear before unparking; an inconclusive read (``None``, or a ``gh_ops``
    that doesn't support the probe) leaves the entry parked rather than
    guessing — the same fail-closed posture as the mergeability check above.
    A plain content conflict (no rebase-refusal wording) is unaffected and
    keeps the original mergeable-only behaviour.

    Loads and saves the queue directly (same shape as
    :func:`enqueue_approved_work`), so this is safe to call unconditionally,
    even under ``--dry-run``: it corrects previously-cached state rather than
    taking a merge action, mirroring the auto-enqueue scan that already runs
    regardless of ``--dry-run`` in ``coord merge``.

    Returns the list of :class:`MergeEvent` for entries that were cleared, so
    callers can echo them the same way they echo ``process()`` events.

    *only* (#3902), when given, is a single ``(repo_name, issue_number)`` —
    every entry NOT matching it is skipped before the live GitHub probe
    (``check_pr_mergeable``/``branch_has_merge_commit``) rather than merely
    excluded from the returned events, so a caller repairing one row (e.g.
    ``coord.board_doctor_permissions.sweep_clear_latch``) pays for exactly
    one probe pass, not one per entry in the whole queue. ``None`` (every
    other caller: the ordinary ``coord merge`` tick, the daemon reconcile
    loop) preserves the pre-#3902 whole-queue sweep untouched — the full
    queue is still loaded and saved either way, since persistence here has
    always meant "write back everything, changed or not".
    """
    items = load_queue()
    events: list[MergeEvent] = []
    changed = False
    evidence_board: "Board | None" = None
    evidence_board_loaded = False
    for entry in items:
        if only is not None and (entry.repo_name, entry.issue_number) != only:
            continue
        if not entry.pr_number:
            continue
        was_human_required = entry.state == HUMAN_REQUIRED
        if was_human_required:
            # #4476: a marker-tagged retry-cap latch is always eligible —
            # recognized by the marker itself, never by re-classifying
            # whatever text is currently in `error`.
            if is_conflict_retry_cap_latch(entry.error):
                pass
            # #4476 review: a CI-fix latch (retry cap, no-op streak,
            # sealed-confined) is a KNOWN reason and is NEVER a mergeability
            # question — checked explicitly, and BEFORE the unknown-reason
            # fallback below, so it can never be unparked no matter what
            # `classify_conflict` makes of any conflict wording left over in
            # an embedded prior error.
            elif is_ci_fix_human_latch(entry.error):
                continue
            elif entry.error and not _human_required_reason_known(entry.error):
                # A pre-#4476 row with no marker and no other recognizable
                # wording — e.g. a generic "CI running: ..."/"CI failed:
                # ..." leftover (quadraui#3799) a legacy conflict-retry-cap
                # latch and a legacy CI-fix latch could equally have left
                # behind. Text alone can't tell them apart, so only treat
                # this as eligible with positive evidence a conflict-fix
                # actually ran for this entry; otherwise stay parked. A
                # "CI failed: ..." leftover on an entry that has also had
                # ci-fix dispatches stays parked even then: a ci-fix latch
                # fires on checks_failed, so that shape is as likely to be a
                # ci-fix latch as a conflict one.
                if (
                    entry.error.startswith("CI failed")
                    and entry.ci_fix_dispatches > 0
                ):
                    continue
                if not evidence_board_loaded:
                    evidence_board_loaded = True
                    try:
                        from coord.state import load_board as _load_board  # noqa: PLC0415

                        evidence_board = _load_board()
                    except Exception:  # noqa: BLE001 — board load is
                        # best-effort; an unreadable board must fail closed
                        # (stay parked), never unpark speculatively.
                        evidence_board = None
                if evidence_board is None:
                    continue
                if not conflict_fix_ever_ran(evidence_board, entry.assignment_id):
                    continue
            elif (
                classify_conflict(entry.error) != "rebaseable"
                or _is_non_mergeability_human_latch(entry.error)
            ):
                continue
        elif entry.state != CONFLICT:
            continue
        try:
            mergeable = gh_ops.check_pr_mergeable(entry.repo_github, entry.pr_number)
        except Exception:  # noqa: BLE001 — never let a gh hiccup wedge the tick
            mergeable = None
        if mergeable is not True:
            continue
        if is_rebase_refusal(entry.error):
            probe = getattr(gh_ops, "branch_has_merge_commit", None)
            if probe is None:
                continue  # can't confirm linearity — stay parked (#1467)
            try:
                has_merge_commit = probe(entry.repo_github, entry.pr_number)
            except Exception:  # noqa: BLE001
                has_merge_commit = None
            if has_merge_commit is not False:
                # Still has a merge commit, or the probe was inconclusive —
                # unparking now would just reproduce the same refusal.
                continue
        entry.state = PENDING
        entry.error = None
        changed = True
        cleared_kind = "human_required latch" if was_human_required else "conflict"
        events.append(MergeEvent(
            entry, "reopened",
            f"{cleared_kind} cleared — PR #{entry.pr_number} ({entry.branch}) is "
            "mergeable again, returned to pending",
        ))
    if changed:
        save_queue(items)
    return events


# ── Post-merge sibling conflict sweep (#2246) ───────────────────────────────

#: Every ``MergeEvent.kind`` that means "the PR actually merged onto the base
#: branch". They differ only in the issue-close bookkeeping outcome (#3821):
#: the issue closed cleanly (``"merged"``), or the merge landed but closing the
#: issue was vetoed/failed/couldn't be confirmed (``"merged_partial"`` /
#: ``"merged_close_unconfirmed"``). The base branch moved — and can therefore
#: invalidate siblings — in every one of these cases, so the sibling-conflict
#: sweep and its helpers must treat them identically; keying on the bare
#: ``"merged"`` string alone skips the sweep whenever an otherwise successful
#: merge can't close its issue.
#:
#: This set and :func:`process`'s post-merge arms answer the same question
#: ("did this land?") and must stay in lockstep —
#: ``tests/test_merge_queue.py::test_merge_landed_kinds_covers_every_merged_event_process_emits``
#: derives the ``merged*`` kinds straight out of :func:`process`'s source and
#: fails if a new one is not listed here.
MERGE_LANDED_KINDS = frozenset(
    {"merged", "merged_partial", "merged_close_unconfirmed"}
)

#: How many times the sweep re-asks GitHub for a sibling's mergeability while
#: it still reads ``UNKNOWN``. GitHub computes ``mergeable`` asynchronously and
#: a merge that JUST landed is precisely the moment it is least likely to have
#: settled — treating the first ``None`` as "clean" is the bug (#2246), so the
#: probe is retried a bounded number of times before giving up.
SIBLING_SWEEP_ATTEMPTS = 3

#: Seconds between sweep probe rounds. Total added wall-clock is at most
#: ``(SIBLING_SWEEP_ATTEMPTS - 1) * SIBLING_SWEEP_INTERVAL`` regardless of how
#: many siblings are in the queue — see :func:`sweep_sibling_conflicts`, which
#: probes in ROUNDS (everyone, then only the still-unresolved) rather than
#: exhausting the retry budget per entry.
SIBLING_SWEEP_INTERVAL = 2.0


def merged_bases(events: Iterable["MergeEvent"]) -> set[tuple[str, str]]:
    """The ``(repo_github, target_branch)`` pairs a batch of events just moved.

    Scoped deliberately to :data:`MERGE_LANDED_KINDS`: a base branch only
    invalidates siblings when something actually landed on it. That includes a
    merge whose issue-close step was vetoed/failed/unconfirmed
    (``merged_partial`` / ``merged_close_unconfirmed``, #3821) — the PR still
    merged. Every other event kind (``opened``, ``sized``, ``conflict``, gate
    blocks) leaves the base exactly where it was and must not trigger a sweep.
    """
    return {
        (ev.entry.repo_github, ev.entry.target_branch)
        for ev in events
        if ev.kind in MERGE_LANDED_KINDS
        and ev.entry.repo_github
        and ev.entry.target_branch
    }


def sibling_sweep_candidates(
    events: Iterable["MergeEvent"], items: Iterable["QueuedMerge"],
) -> list["QueuedMerge"]:
    """The queue entries a just-landed merge could plausibly have broken.

    An entry qualifies when **all** of the following hold:

    * Its ``(repo_github, target_branch)`` is one the batch actually moved
      (:func:`merged_bases`) — #2246's "scope to the merged repo, and only to
      PRs whose base is the branch that just moved".
    * It is not itself one of the entries that merged.
    * It has an open PR (``pr_number``) — GitHub can only compute
      mergeability for a PR, and an entry with no PR has nothing to mark.
    * It is still ``PENDING``. This is the **transition** filter #2246 asks
      for, expressed in the state the queue already keeps: ``CONFLICT`` is the
      durable record of "we already know this one is conflicting", so an entry
      parked there was somebody else's problem before this merge and is left
      alone (it is #1477's :func:`reconcile_conflict_entries` that unparks it).
      ``HUMAN_REQUIRED``/``MERGED``/``SKIPPED`` are equally not ours to touch.
    * Its cached ``error`` does not already read as a conflict. Belt-and-braces
      for the same rule: an entry can be ``PENDING`` while carrying a conflict
      error from a prior attempt (a re-enqueue, a #1477 unpark that raced),
      and re-dispatching a conflict-fix for it on every merge is exactly the
      loop #2246 says not to build.

    Note what is deliberately *not* required: that the sibling be blocked on
    some particular gate. The whole point is that the gate it is blocked on
    (stale smoke verdict, "checks_failed (unknown)") is the WRONG reason — the
    real blocker is the conflict, and it is only visible if we look regardless.
    """
    moved = merged_bases(events)
    if not moved:
        return []
    merged_ids = {
        ev.entry.assignment_id
        for ev in events
        if ev.kind in MERGE_LANDED_KINDS
    }
    out: list[QueuedMerge] = []
    for entry in items:
        if entry.assignment_id in merged_ids:
            continue
        if (entry.repo_github, entry.target_branch) not in moved:
            continue
        if entry.state != PENDING or not entry.pr_number:
            continue
        if classify_conflict(entry.error) == "rebaseable":
            continue
        out.append(entry)
    return out


def sibling_conflict_error(
    entry: "QueuedMerge", events: Iterable["MergeEvent"],
) -> str:
    """The ``entry.error`` text a swept sibling is parked with.

    Two hard requirements, both load-bearing:

    1. It must contain wording :func:`classify_conflict` reads as
       ``"rebaseable"`` (here: ``merge conflict``), because the whole value of
       the sweep is that ``coord merge``'s existing ``_dispatch_conflict_fixes``
       step then routes it to the #241 worker with every guard intact — the
       retry cap, the in-flight check, the HUMAN_REQUIRED escalation.
    2. It must NOT contain any ``_HUMAN_SIGNALS`` wording ("review required",
       "permission", "protected branch", …), which would classify it as a
       branch-protection problem and escalate straight to a human.

    Beyond that it names the merge that caused it, because "which PR broke me"
    was the fact a human had to reconstruct by hand in both 2026-08-14
    collisions.
    """
    culprits = sorted({
        f"{ev.entry.repo_name}#{ev.entry.issue_number}"
        + (f" (PR #{ev.entry.pr_number})" if ev.entry.pr_number else "")
        for ev in events
        if ev.kind in MERGE_LANDED_KINDS
        and ev.entry.repo_github == entry.repo_github
        and ev.entry.target_branch == entry.target_branch
    })
    blame = ", ".join(culprits) if culprits else "a sibling merge"
    return (
        f"merge conflict: GitHub reports PR #{entry.pr_number} ({entry.branch}) "
        f"as CONFLICTING against {entry.target_branch} immediately after "
        f"{blame} landed on it. The blocker is a content conflict — not a "
        "stale test verdict and not a CI failure (a conflicting PR has no "
        f"{entry.target_branch} merge ref, so GitHub queues no pull_request "
        "check-suites for it at all). Rebase the branch onto "
        f"{entry.target_branch} and resolve (#2246)."
    )


def sweep_sibling_conflicts(
    events: list["MergeEvent"],
    items: list["QueuedMerge"],
    gh_ops: "GhOps",
    *,
    attempts: int = SIBLING_SWEEP_ATTEMPTS,
    interval: float = SIBLING_SWEEP_INTERVAL,
    sleep=None,
    persist: bool = True,
) -> list["MergeEvent"]:
    """Ask GitHub which siblings *events*' merges just broke (#2246).

    When a PR merges it can silently invalidate every other open PR against
    the same base. GitHub computes that for us exactly and for free, and
    before this nothing asked at the one moment it matters — ``mergeable`` was
    only consulted at merge time, i.e. after the next drive attempt was
    already spent. On 2026-08-14 that cost four terminal ``blocked`` entries
    across two repos, presented as "smoke gate — test verdict stale" and
    "checks_failed … (unknown)", neither of which said *conflict*.

    Called immediately after :func:`process` with the events it returned and
    the item list the caller is about to persist. For every sibling that now
    reads ``CONFLICTING`` (see :func:`sibling_sweep_candidates` for who
    qualifies), the entry is moved to ``CONFLICT`` with a
    :func:`sibling_conflict_error` explaining what happened, and a
    ``conflict`` :class:`MergeEvent` is returned. The caller echoes those
    events and hands them to its usual conflict-fix dispatch step — the sweep
    itself never dispatches, so #241's retry cap and in-flight guards keep
    living in exactly one place.

    **UNKNOWN is not clean.** GitHub recomputes mergeability asynchronously,
    and the instant after a merge is when it is most likely to still be
    computing — the first read came back ``UNKNOWN`` repeatedly in the
    2026-08-14 session. Probing is therefore retried up to *attempts* times,
    in ROUNDS: every unresolved sibling is probed, then only the ones still
    unresolved are probed again after *interval* seconds. Total added
    wall-clock is bounded by ``(attempts - 1) * interval`` no matter how many
    siblings there are, rather than growing per entry.

    **Fails open, always.** A ``gh`` error, a ``gh_ops`` with no
    ``check_pr_mergeable`` (the duck-typed stubs in older tests), an
    unreadable queue — every one of them yields "no sweep", never an
    exception. The merge that triggered this already succeeded; a read failure
    afterwards must not undo or obscure it.

    Cost is one API call per candidate sibling per merge — single digits on
    this fleet — and zero when nothing merged, which is the overwhelmingly
    common tick.

    Persistence: mutations are written straight back to the queue (``persist``
    is only turned off by tests). Entries the caller already holds in *items*
    are mutated **in place**, so the caller's own subsequent
    ``save_queue(merge_over_disk)`` step re-writes the same values rather than
    clobbering them — the same convention
    ``coord.commands.merge._dispatch_conflict_fixes`` relies on. Siblings the
    caller does *not* hold (the ``--only`` path, where ``items`` is a single
    entry) are persisted by this function's own write, which reloads the
    queue fresh and overrides **only** the entries this call itself moved to
    ``CONFLICT`` (one per event in the return value) — never the full *rows*
    snapshot this function built before its retry-sleep loop, which can be
    stale by the time we get here and would otherwise clobber any concurrent
    writer's changes to unrelated rows.
    """
    if not any(ev.kind in MERGE_LANDED_KINDS for ev in events):
        return []
    probe = getattr(gh_ops, "check_pr_mergeable", None)
    if probe is None:
        return []

    try:
        disk = load_queue()
    except Exception:  # noqa: BLE001 — a queue read error must not undo a merge
        _log.warning("sibling sweep: could not read the merge queue", exc_info=True)
        return []

    # Prefer the caller's live objects for any row it already holds: mutating
    # a second copy loaded here would be silently reverted by the caller's own
    # save-over-disk step a few lines later.
    pool = {x.assignment_id: x for x in items}
    rows = [pool.get(x.assignment_id, x) for x in disk]
    known = {x.assignment_id for x in rows}
    rows.extend(x for x in items if x.assignment_id not in known)

    candidates = sibling_sweep_candidates(events, rows)
    if not candidates:
        return []

    _sleep = sleep if sleep is not None else time.sleep
    verdicts: dict[str, bool] = {}
    unresolved = list(candidates)
    for attempt in range(max(1, attempts)):
        if not unresolved:
            break
        if attempt:
            # Only ever paid when GitHub is genuinely still computing.
            _sleep(interval)
        still: list[QueuedMerge] = []
        for entry in unresolved:
            try:
                verdict = probe(entry.repo_github, entry.pr_number)
            except Exception:  # noqa: BLE001 — fail open, per entry
                verdict = None
            if verdict is None:
                still.append(entry)
            else:
                verdicts[entry.assignment_id] = bool(verdict)
        unresolved = still

    for entry in unresolved:
        # Never resolved inside the budget. Deliberately NOT marked: an
        # inconclusive read is not evidence of a conflict, and #1477's
        # reconcile pass plus the next ordinary merge attempt will both look
        # again. Logged so a systematically-slow repo is attributable.
        _log.info(
            "sibling sweep: %s#%s (PR #%s) still UNKNOWN after %d attempt(s)"
            " — left PENDING",
            entry.repo_name, entry.issue_number, entry.pr_number, max(1, attempts),
        )

    out: list[MergeEvent] = []
    for entry in candidates:
        if verdicts.get(entry.assignment_id) is not False:
            continue
        entry.error = sibling_conflict_error(entry, events)
        entry.state = CONFLICT
        out.append(MergeEvent(
            entry, "conflict",
            f"became CONFLICTING when a sibling merged into "
            f"{entry.target_branch} — parked as a conflict, not a gate "
            "failure (#2246)",
        ))

    if out and persist:
        try:
            fresh = load_queue()
            # Scope the override to the entries THIS call actually mutated
            # (one per `out` event) — never the full `rows` snapshot. `rows`
            # was built before the retry-sleep loop above (up to
            # ``(attempts - 1) * interval``, longer under real GitHub
            # latency), so by the time we get here it can be stale for every
            # entry in the queue, not just the swept candidates. `save_queue`
            # upserts every row it's handed, so saving `rows` (or a `by_id`
            # built from it) rather than a *fresh* read merged with only the
            # entries this call actually changed would overwrite any
            # concurrent writer's changes to unrelated rows with this call's
            # stale values of them — exactly the convention this function's
            # docstring promises to follow (mutate in place, override only
            # what changed, default everything else to the fresh read).
            by_id = {ev.entry.assignment_id: ev.entry for ev in out}
            save_queue([by_id.get(x.assignment_id, x) for x in fresh])
        except Exception:  # noqa: BLE001 — fail open
            _log.warning(
                "sibling sweep: could not persist conflict markers", exc_info=True,
            )
    return out


def resolve_entry_key(items: list["QueuedMerge"], key: str) -> "QueuedMerge | None":
    """Resolve *key* to a queue entry by whatever identifier the read path
    printed — ``assignment_id``, the durable ``repo#issue`` form, a bare
    issue number, or the branch name (#1477, #1490).

    ``assignment_id`` is volatile across a drop + re-enqueue cycle: a fresh
    row mints whatever assignment id the board currently shows for that
    issue, which is not guaranteed to match the id an operator last saw in
    ``coord status`` (#1477). #1490 sharpens this further: even *without* a
    drop, a queue entry can legitimately be re-keyed between the moment the
    board is read and the moment ``--only`` is invoked (a concurrent
    auto-enqueue tick re-keying the branch's one entry to a newer fix
    assignment) — so an id that was 100% correct when printed can already
    be stale by the time it's passed here. Every fallback below resolves by
    something that does *not* change out from under the operator for the
    life of the entry.

    Resolution order (first match wins):

    1. Exact ``assignment_id`` — unchanged, most specific.
    2. ``repo#issue`` (or ``repo_github#issue``) — only tried when *key*
       contains ``#`` (plain ids/branches never do, so this can never
       accidentally shadow one). A parse failure after ``#`` is a hard
       miss — no fallthrough to the forms below.
    3. A bare issue number — *key* parses as an ``int`` with no ``#``.
       Matches ``entry.issue_number`` across every repo in *items*;
       ambiguous only when the same issue number is queued for more than
       one repo, in which case (like form 2) the most recently added match
       wins.
    4. The entry's own ``branch`` name (#1490) — the most stable identifier
       there is: it's set once at enqueue time and never changes for the
       life of the entry, unlike ``assignment_id`` which re-keys on every
       fix/bounce round. This is the fallback the issue calls out
       explicitly: "if an ID is genuinely re-keyed between passes, resolve
       by branch".

    When more than one entry matches forms 2-4, :func:`_pick_ambiguous_match`
    breaks the tie: an entry still in play (not ``MERGED``/``SKIPPED``) is
    preferred over one already at rest, and only among equally-actionable
    (or equally-terminal) candidates does "most recently added" apply
    (``load_queue()`` returns rows in insertion order) — the #1477 tie-break.
    #2080: two sealed slices of the same milestone share one *tracking*
    issue number, so a bare-issue or ``repo#issue`` key is routinely
    ambiguous between them even though each is a distinct, independently
    mergeable entry. Plain "most recent wins" used to resolve that ambiguity
    to whichever slice merged *first* — because merging is what makes an
    entry's ``load_queue()`` position look "most recent" to a re-read of the
    file — permanently orphaning the other slice's ``--only <issue>`` runs
    behind an already-``MERGED`` sibling. Preferring the still-pending entry
    fixes that without changing behaviour for the (still ambiguous, still a
    caller error to rely on) case where two matches are equally actionable —
    use the branch name there.

    Returns ``None`` when nothing matches any form — callers must treat
    that as an explicit error, never a silent no-op (#1477).
    """
    for entry in items:
        if entry.assignment_id == key:
            return entry
    if "#" in key:
        repo_part, _, issue_part = key.rpartition("#")
        try:
            issue_number = int(issue_part)
        except ValueError:
            return None
        matches = [
            e for e in items
            if e.issue_number == issue_number and repo_part in (e.repo_name, e.repo_github)
        ]
        if matches:
            return _pick_ambiguous_match(matches)
        return None
    try:
        bare_issue_number = int(key)
    except ValueError:
        bare_issue_number = None
    if bare_issue_number is not None:
        matches = [e for e in items if e.issue_number == bare_issue_number]
        if matches:
            return _pick_ambiguous_match(matches)
    branch_matches = [e for e in items if e.branch == key]
    if branch_matches:
        return branch_matches[-1]
    return None


# States a queue entry never leaves once reached — resolving a shared key
# (durable repo#issue, or bare issue number) against a mix of these and
# still-actionable states should never silently prefer the entry that's
# already done (#2080).
_RESOLVE_TERMINAL_STATES = (MERGED, SKIPPED)


def _pick_ambiguous_match(matches: list["QueuedMerge"]) -> "QueuedMerge":
    """Break a tie between several :func:`resolve_entry_key` *matches* that
    share one durable key (#2080).

    Two sealed slices of the same milestone share the milestone's tracking
    issue number, so ``repo#issue`` and bare-issue-number resolution
    routinely finds more than one queue entry. Prefer an entry that is still
    actionable (state not in :data:`_RESOLVE_TERMINAL_STATES`) over one
    already at rest — a merged sibling is never the row an operator meant by
    the shared key once anything else with that key is still pending. Among
    equally-actionable (or equally-terminal) candidates, fall back to
    "most recently added" (*matches* is in ``load_queue()`` insertion
    order) — the pre-existing #1477 tie-break, applied only where it can no
    longer pick a done entry over a live one.
    """
    actionable = [e for e in matches if e.state not in _RESOLVE_TERMINAL_STATES]
    pool = actionable if actionable else matches
    return pool[-1]


def resolve_board_work_key(board, key: str) -> "list":
    """Every done work-like board row that *key* addresses (#1695).

    The board-side twin of :func:`resolve_entry_key`, matching the **same
    four key forms** (``assignment_id``, ``repo#issue``, bare issue number,
    branch name) against ``board.completed`` instead of the persisted queue.

    Exists purely so ``coord merge --only`` can tell the two failure modes
    apart when the queue lookup misses:

    * *no board row either* → the identifier genuinely did not resolve, which
      is what the pre-#1695 message ("tried assignment_id, repo#issue, issue
      number, and branch name") always claimed and was usually wrong about;
    * *a board row exists* → the identifier is fine, and the reason there is
      no entry is a gate — which the caller can then name via
      :func:`merge_gate_failures`.

    Returns **all** matches (not just the most recent, unlike
    :func:`resolve_entry_key`'s tie-break) because the caller is producing a
    diagnostic, not choosing a row to act on: it is more useful to report
    every candidate and its gate state than to silently pick one. Ordered as
    they appear in ``board.completed``; ``[]`` when nothing matches or
    *board* is None.
    """
    rows = [
        a for a in (getattr(board, "completed", None) or [])
        if getattr(a, "type", None) in WORK_LIKE_TYPES
    ]
    exact = [a for a in rows if a.assignment_id == key]
    if exact:
        return exact
    if "#" in key:
        repo_part, _, issue_part = key.rpartition("#")
        try:
            issue_number = int(issue_part)
        except ValueError:
            return []
        return [
            a for a in rows
            if a.issue_number == issue_number and a.repo_name == repo_part
        ]
    try:
        bare_issue_number: int | None = int(key)
    except ValueError:
        bare_issue_number = None
    if bare_issue_number is not None:
        matches = [a for a in rows if a.issue_number == bare_issue_number]
        if matches:
            return matches
    return [a for a in rows if a.branch == key]


# ── Plan-status constants (#776) ─────────────────────────────────────────────

# Computed status values for PlannedMerge.status — not stored in the DB.
PLAN_READY = "READY"
PLAN_BLOCKED = "BLOCKED"
PLAN_MERGING = "MERGING"
PLAN_MERGED = "MERGED"
PLAN_NEEDS_ATTENTION = "NEEDS_ATTENTION"


# ── Gate evaluation (#776) ──────────────────────────────────────────────────

def _entry_gate_status(
    entry: "QueuedMerge",
    board,
    config,
    ci_store: "CiStore | None" = None,
    gh_ops: "GhOps | None" = None,
) -> tuple[str, str | None]:
    """Return *(status, reason)* for a single PENDING merge-queue entry.

    Evaluates gates in the same order as :func:`process` — review → smoke →
    CI → epic-closing-keyword-in-commit — so the plan shown to the operator
    is byte-for-byte what merge would do. Both :func:`plan` and :func:`process`
    delegate to this helper so they can never diverge.

    Returns ``(PLAN_READY, None)`` when all gates pass.
    Returns ``(PLAN_BLOCKED, reason)`` when any gate blocks.

    The *ci_store* gate is only evaluated when both *ci_store* is provided
    **and** the entry has a ``pr_number`` (CI is checked per-PR, not per-branch).
    This mirrors the live-merge behaviour: a ``PENDING`` entry with no PR yet
    opened is not blocked on CI — the PR hasn't been created yet.

    The *gh_ops* epic-closing-keyword-in-commit gate (#1318) is likewise only
    evaluated when both *gh_ops* is provided **and** the entry has a
    ``pr_number`` — mirroring the CI gate's guard, since commit messages can
    only be read once a PR exists. This gate is never bypassable via
    ``force_merge`` here (unlike :func:`process`'s live override) — the plan
    view has no such flag; an operator who wants to see the override outcome
    reads the ``coord merge --force-merge`` output itself.

    #1851: a CI gate that reads all-green additionally checks *staleness* —
    whether every passing check predates the target branch's current HEAD
    commit, which GitHub's own re-run-on-``synchronize``-only behaviour never
    catches. Reported with the :data:`CI_STALE_PREFIX` wording, distinct from
    "CI failed"/"CI running" so an operator (and :func:`ci_revalidation_candidates`,
    which keys off the same prefix) can tell the three apart.

    #4489/#4498: checked first, ahead of every other gate — a stacked row
    must never merge ahead of its own parent regardless of what the rest
    of this function would otherwise say, and the plan view has no flag to
    override it (see :class:`MergeGateFailure`'s ``"stacked_parent"`` note).
    """
    stacked_reason = stacked_parent_block_reason(entry, board, gh_ops)
    if stacked_reason is not None:
        return PLAN_BLOCKED, stacked_reason
    smoke: "SmokeVerdictStatus | None" = None
    if config is not None and board is not None:
        # #1506: pass gh_ops through so a null branch_patch_id (e.g. an entry
        # whose approved review predates #1475) is computed on demand rather
        # than displaying a stale "review not approved" the plan can't fix.
        if requires_review(entry, config):
            # #4330: on-demand live probe, same "fetch once, cache on the
            # entry" shape `_backfill_branch_patch_id` already uses a few
            # lines below (and `process()` uses for every PENDING entry) —
            # without this, `entry.branch_head_sha`/`branch_head_probe_error`
            # can sit at whatever a stale persisted row carries (often both
            # `None`, from before this fix existed), and `scan_approved_
            # reviews` below has no way to tell a probe that was never
            # attempted here apart from one that already confirmed the
            # branch gone. In-memory only — `plan()`'s own docstring promises
            # no DB writes, and nothing here calls `save_queue`.
            if (
                gh_ops is not None
                and entry.branch_head_sha is None
                and entry.branch
                and getattr(gh_ops, "get_branch_sha", None) is not None
            ):
                entry.branch_head_sha, _, _probe_error = _gh_get_branch_sha(
                    gh_ops, entry.repo_github, entry.branch
                )
                if _probe_error is not None:
                    entry.branch_head_probe_error = _probe_error
            review_scan = scan_approved_reviews(entry, board, gh_ops, config=config)
            if not review_scan.approved:
                # Don't render "not approved" for a branch head this scan
                # couldn't even read — see `ApprovalScan.unknown_head`.
                # `unknown_branch_head_reason_for_entry` distinguishes a
                # CONFIRMED-permanent absence (`branch_head_probe_error` is
                # a `GhBranchNotFoundError`), a live-confirmed closed PR, and
                # a merely-unreachable probe, instead of the bare constant
                # always implying "retry once it recovers" even when
                # nothing ever will.
                return PLAN_BLOCKED, (
                    unknown_branch_head_reason_for_entry(entry, gh_ops)
                    if review_scan.unknown_head
                    else "review not approved"
                )
        if requires_smoke(entry, config):
            # #1640: render the specific failure. A stale verdict used to be
            # reported with the same "test verdict missing" wording as one
            # that was never recorded, which sent operators hunting a lost
            # write instead of re-verifying against the moved base.
            smoke = evaluate_smoke_verdict(entry, board, gh_ops)
            if not smoke.ok:
                # #2231: name the conflict when there is one — the plan view
                # is where an operator (and `coord drive`, via the board's
                # `merge_reason`) reads WHY an entry is stuck, and "test
                # verdict stale" on a branch that doesn't compose sends both
                # of them at a remedy that cannot work. Costs one `gh` call,
                # only for an entry already blocked on a STALE verdict, and
                # only where a live probe exists (never on the `/board` read
                # path — see `stale_smoke_conflict_reason`).
                conflict_reason = stale_smoke_conflict_reason(
                    entry, smoke, gh_ops,
                )
                if conflict_reason is not None:
                    return PLAN_BLOCKED, conflict_reason
                return PLAN_BLOCKED, smoke.short_reason
        # #2687: UAT gate, ordered between review/smoke and CI/merge —
        # matching the issue's "ordered between review and merge". No
        # staleness recompute needed (unlike the smoke branch above): a UAT
        # verdict carries no SHA anchor to go stale against, so the message
        # `evaluate_uat_verdict` returns here is already exactly what a
        # live merge attempt would report.
        if requires_uat(entry, config):
            uat_ok, uat_message = evaluate_uat_verdict(entry, board, config, gh_ops)
            if not uat_ok:
                return PLAN_BLOCKED, uat_message
    if ci_store is not None and ci_store.is_available and entry.pr_number:
        checks = ci_store.list_checks_for_pr(entry.repo_github, entry.pr_number)
        # #1904: an empty check list satisfies every gate below vacuously —
        # must be handled explicitly, before those gates, or a PR whose CI
        # never ran at all reads as clear to merge.
        if not checks and _ci_expects_checks(
            ci_store, entry.repo_github, entry.pr_number
        ):
            # #1877: an empty check list is ALSO what GitHub reports for a
            # PR that conflicts with its base — it can never build a merge
            # ref, so no `pull_request`-triggered workflow ever runs. That
            # is a different fact from "CI never ran on a mergeable PR" and
            # needs the opposite response: don't block here, mirror what
            # `process()` does — fall through so `coord merge` attempts the
            # merge, discovers the real conflict, and routes to the #241
            # conflict-fix path via the `conflict` event, instead of
            # pre-empting it with a "CI never ran" block only a human can
            # clear. `check_pr_mergeable` is duck-typed/optional here
            # (unlike in `process()`, where `gh_ops` is always a live
            # client): this function also runs against a `GateSnapshot`
            # (the `/board` read path, #1336 Invariant 1 — no third-party
            # I/O), which doesn't implement it — a missing probe reads as
            # inconclusive, same as a `None`/confirmed-mergeable verdict,
            # and today's block is left untouched.
            _mergeable_probe = getattr(gh_ops, "check_pr_mergeable", None)
            conflicted = False
            if _mergeable_probe is not None:
                try:
                    conflicted = (
                        _mergeable_probe(entry.repo_github, entry.pr_number)
                        is False
                    )
                except Exception:  # noqa: BLE001 — inconclusive, not a block override
                    conflicted = False
            if not conflicted:
                return (
                    PLAN_BLOCKED,
                    f"{CI_ABSENT_PREFIX} no checks reported for PR #{entry.pr_number} "
                    "though this repo declares CI — merging would run untested code; "
                    "push a new commit — no amount of retrying clears this (#3254)",
                )
        # #3263: a previously-observed check missing from THIS non-empty
        # read — the partial-re-run window's signature (see
        # `coord.ci_store.shrunk_check_names`'s docstring). Read-only here
        # (never records — see `_ci_seen_check_names`'s docstring); the live
        # merge path below is the only writer.
        if checks:
            missing = shrunk_check_names(_ci_seen_check_names(entry), checks)
            if missing:
                return PLAN_BLOCKED, _ci_check_shrinkage_message(missing)
        failed = failed_checks(checks)
        if failed:
            # #2347: classify a bare check-list FETCH failure (GitHub
            # unreachable) before the generic "CI failed" wording below —
            # see :func:`_ci_unreadable_reason`. No extra I/O needed (unlike
            # the #1892 infra classifier, which is why THAT one is confined
            # to the live merge path only), so the board/plan read path can
            # apply it directly and stay byte-for-byte in sync with
            # `process()`'s own live reading.
            unreadable_reason = _ci_unreadable_reason(failed)
            if unreadable_reason is not None:
                # #2380: a fetch failure this uniform (EVERY failing check is
                # the synthetic unreadable stand-in) is ALSO exactly what a
                # DIRTY/CONFLICTING PR produces — see
                # :func:`_pr_reports_conflicting`'s docstring. Same "don't
                # block, mirror `process()`, let the real conflict surface"
                # response as the #1877 checks-absent case immediately above
                # — deliberately NOT falling into the `pending`/staleness
                # checks below, which assume (per `_ci_checks_are_stale`'s
                # own docstring) a *non-empty, no-failed-entries* check list;
                # this one is neither.
                if not _pr_reports_conflicting(
                    gh_ops, entry.repo_github, entry.pr_number
                ):
                    return PLAN_BLOCKED, unreadable_reason
            else:
                summary = ", ".join(f"{c.name} ({c.conclusion})" for c in failed)
                return PLAN_BLOCKED, f"{CI_FAILED_PREFIX} {summary}"
        else:
            pending = in_flight_checks(checks)
            if pending:
                # #4070: deliberately NOT classified via `_ci_stuck_names`
                # here — same reason `_ci_infra_reason` isn't either (see
                # that function's own call sites): it needs an extra
                # `CiStore.list_jobs_for_run` call this board-render path
                # must never pay for (Invariant 1, `coord.gate_snapshot`).
                # Only the LIVE merge path (`process()`) computes it; a
                # stuck entry still reads as ordinary `CI_PENDING_PREFIX`
                # here until a live attempt refines the wording and
                # persists it onto `QueuedMerge.error`, same recovery path
                # `CI_INFRA_PREFIX` already relies on.
                summary = ", ".join(c.name for c in pending)
                return PLAN_BLOCKED, f"{CI_PENDING_PREFIX} {summary}"
            if checks and _ci_checks_are_stale(
                checks, gh_ops, entry.repo_github, entry.target_branch, smoke,
                entry=entry,
            ):
                # #1826: name the anchors, #1479-style. Costs one extra
                # timestamp read, only for an entry already blocked.
                return (
                    PLAN_BLOCKED,
                    ci_stale_reason(
                        checks, gh_ops, entry.repo_github, entry.target_branch
                    ),
                )
    if gh_ops is not None and entry.pr_number:
        try:
            commit_messages = gh_ops.get_pr_commit_messages(
                entry.repo_github, entry.pr_number
            )
        except Exception:  # noqa: BLE001
            commit_messages = []
        commit_referenced: set[int] = set()
        for message in commit_messages:
            commit_referenced.update(find_closing_references(message))
        commit_epic_hits: list[int] = []
        for n in sorted(commit_referenced):
            try:
                if gh_ops.is_epic_issue(entry.repo_github, n):
                    commit_epic_hits.append(n)
            except Exception:  # noqa: BLE001
                pass
        if commit_epic_hits:
            numbers_str = ", ".join(f"#{n}" for n in commit_epic_hits)
            return (
                PLAN_BLOCKED,
                f"commit message contains closing keyword for epic {numbers_str} (#1318)",
            )
    # #3886: the per-repo merge-gate reservation, checked LAST — same
    # ordering `process()` uses and for the same reason: every gate above
    # has already had its own chance to report a more specific reason, so
    # only an otherwise-PLAN_READY sibling renders as reserved instead of
    # the real block it would have shown without this. Keeps `coord merge
    # --plan`/the TUI panel byte-for-byte what a live `process()` call
    # would decide, the one invariant this function's own docstring states.
    from coord.drive_queue import entry_key  # noqa: PLC0415

    reservation = get_merge_reservation(entry.repo_name)
    if reservation is not None:
        holder = reservation.get("holder")
        if holder is not None and holder != entry_key(
            entry.repo_name, entry.issue_number,
        ):
            expires_at = reservation.get("expires_at")
            expires_str = (
                datetime.fromtimestamp(
                    expires_at, tz=timezone.utc,
                ).isoformat(timespec="seconds")
                if isinstance(expires_at, (int, float))
                else "unknown"
            )
            return PLAN_BLOCKED, f"{MERGE_GATE_RESERVED_PREFIX}{holder} until {expires_str}"
    return PLAN_READY, None


def entry_gate_status(
    entry: "QueuedMerge",
    board,
    config,
    ci_store: "CiStore | None" = None,
    gh_ops: "GhOps | None" = None,
) -> tuple[str, str | None]:
    """Public seam onto :func:`_entry_gate_status`, for callers outside this
    module that need a fresh, SINGLE-entry re-derivation of the gate — not
    the whole-queue :func:`plan`.

    #2182: ``coord.drive_queue``'s park/resume machinery (#1891/#1892) used
    to release a `parked` entry only two ways — the cached board's own
    `merge_plan` reason re-deriving itself (only true off a live daemon
    `/board`, never on the daemon-host tick itself, which reads the local DB
    directly and never computes `merge_plan` at all — see
    ``coord.commands.drive_queue._local_merge_queue_rows``), or
    :data:`coord.drive_queue.PARK_STALE_SECONDS` ageing the frozen reading
    out after 45 minutes. Both leave a genuinely-clear gate undetected for
    up to the ceiling, even though ``coord merge --plan`` can answer correctly on
    demand at any moment — the same disagreement claude-coordinator#2159
    surfaced (the queue read `parked` while `--plan` read READY, at the SAME
    instant, off the SAME board).

    ``coord.commands.drive_queue._fetch_live_ci_gate`` calls this directly,
    once per currently-`parked` entry, with a LIVE ``ci_store``/``gh_ops`` —
    the same live backend ``coord merge --plan``'s local branch builds — so
    the two readings can no longer disagree. Deliberately NOT routed through
    :func:`plan`: that function evaluates *every* PENDING queue entry with a
    PR, so handing it a live backend would pay for a `gh` call per entry in
    the whole merge queue on every 3-minute tick, not just the bounded
    handful currently parked — reintroducing the unbounded-`gh`-polling
    shape #1344 removed from the read path. A single-entry call, made only
    for entries already sitting in `parked`, keeps the cost exactly where
    the issue says it should be: small and predictable.
    """
    return _entry_gate_status(entry, board, config, ci_store, gh_ops)


# ── Merge plan (#776) ────────────────────────────────────────────────────────

@dataclass
class PlannedMerge:
    """One entry in the server-side merge plan.

    The plan is the single source of truth for ordering and gate-status — it
    is what the TUI panel, the CLI ``--plan`` flag, and auto-drain all consume.
    Unlike ``QueuedMerge``, which is the raw DB row, ``PlannedMerge`` carries
    computed fields (``rank``, ``status``, ``reason``, ``milestone``) that are
    always fresh and never stale.
    """

    assignment_id: str
    repo_name: str
    repo_github: str
    branch: str
    target_branch: str
    issue_number: int
    issue_title: str
    rank: int                    # 1-based, ordered by true merge sequence
    size: int | None             # diff lines (populated at enqueue; None = unknown)
    status: str                  # READY | BLOCKED | MERGING | MERGED | NEEDS_ATTENTION
    reason: str | None           # why it is blocked (None when READY / terminal)
    enqueued_at: float | None    # unix timestamp when the entry was created
    last_attempt: float | None   # unix timestamp of the last merge attempt
    milestone: str | None        # issue milestone title, or None
    # #1344: structured CI rollup so the TUI can render "2✓ 1✗" badges straight
    # from `/board` instead of shelling out to `gh pr checks` itself. `None`
    # when no PR is open yet, or `ci_store` has no checks for this PR.
    pr_number: int | None = None
    ci_summary: "CiCheckSummary | None" = None
    # #2446: the unfiltered (required + advisory) counterpart to
    # `ci_summary` above, which is narrowed to what GitHub's branch
    # protection actually requires — the same scope the merge gate itself
    # evaluates (see `_entry_gate_status`/`coord.ci_github.GitHubCi.
    # list_checks_for_pr`'s docstrings). A merely-advisory check regressing
    # (a flaky/hung job the branch's own protection rules don't wait on
    # either) must never gate a merge attempt, but it's still worth an
    # operator seeing — this is what `coord merge --plan` renders that from.
    # `None` under the same conditions as `ci_summary` (no PR yet, or no
    # `ci_store`); a `CiStore` that predates `list_all_checks_for_pr` yields
    # the same value as `ci_summary` rather than `None`, so a plan built
    # against an older store still shows *something* instead of silently
    # losing the badge.
    ci_summary_all: "CiCheckSummary | None" = None
    # #2397: mirrors `config.merge.auto_drain` (default False) at plan-build
    # time — read-only exposure, no gate-logic change. The TUI's per-issue
    # Merge stage box needs this to tell "nothing retries until a human runs
    # `coord merge`" (auto_drain off) apart from "an automatic retry tick is
    # already handling this" (auto_drain on); today it has no way to know
    # and the box renders identically either way (issue #2397's incident:
    # `#2284`'s acceptance-authoring slice sat "pending — waiting 2:22" with
    # no signal that `merge.auto_drain: false` meant nothing was coming on
    # its own). Same value on every entry in one `plan()` call — it's a
    # single process-wide config flag, not per-entry state.
    auto_drain: bool = False


def _load_milestones_for_queue(
    items: "list[QueuedMerge]",
) -> "dict[tuple[str, int], str | None]":
    """Load milestone titles for each (repo_name, issue_number) in *items*.

    Queries the ``issues`` table in bulk and returns a dict keyed by
    ``(repo_name, issue_number)``.  Missing rows (issue not yet synced) map
    to ``None``.  Any DB error returns an empty dict so the plan degrades
    gracefully.
    """
    if not items:
        return {}
    try:
        conn = get_connection()
        rows = sql.execute(
            conn, "SELECT repo_name, number, milestone_title FROM issues"
        ).fetchall()
        return {
            (r["repo_name"], r["number"]): r["milestone_title"]
            for r in rows
        }
    except Exception:  # noqa: BLE001
        return {}


def _state_to_plan_status(state: str) -> str:
    """Map a ``QueuedMerge.state`` to a ``PlannedMerge.status`` constant."""
    if state == PENDING:
        return PLAN_READY      # will be overridden by gate check if blocked
    if state == MERGING:
        return PLAN_MERGING
    if state == MERGED:
        return PLAN_MERGED
    # CONFLICT, HUMAN_REQUIRED, SKIPPED → surface for operator attention.
    return PLAN_NEEDS_ATTENTION


def plan(
    board,
    config,
    ci_store: "CiStore | None" = None,
    gh_ops: "GhOps | None" = None,
) -> "list[PlannedMerge]":
    """Return the **ordered merge plan** — one :class:`PlannedMerge` per queue entry.

    This is the single source of truth for ordering and gate-status consumed by
    the TUI panel (#B), the CLI ``--plan`` flag (#D), and auto-drain (#E).

    Algorithm
    ---------
    1. Load the queue from the DB.
    2. Group entries by ``(repo_github, target_branch)``.
    3. Within each group, order PENDING entries by ``sequence()`` (size-ascending
       with unknown-size last), then append non-PENDING entries in original DB
       order.
    4. Assign a 1-based ``rank`` globally across all groups (i.e. the first
       PENDING entry across all repos is rank=1 regardless of repo).
    5. For each entry:
       - Derive ``status`` from the raw ``state`` value.
       - For PENDING entries, override with :func:`_entry_gate_status` which
         evaluates review / smoke / CI / epic-closing-keyword-in-commit gates
         live against *board* + *config* + *ci_store* + *gh_ops*.
       - Look up the issue's milestone from the ``issues`` table.

    The function is intentionally **read-only** — no side effects, no DB writes.
    Pass ``board=None`` and/or ``config=None`` to skip the review/smoke gates,
    ``ci_store=None`` to skip the CI gate, and ``gh_ops=None`` to skip the
    epic-closing-keyword-in-commit gate (useful in test scenarios that only
    care about ordering).
    """
    items = load_queue()
    milestones = _load_milestones_for_queue(items)
    # #2397: read once, stamped on every entry below — see `PlannedMerge
    # .auto_drain`'s doc comment for why the TUI needs this alongside
    # `reason`.
    auto_drain = bool(getattr(getattr(config, "merge", None), "auto_drain", False))

    # ── Group by (repo_github, target_branch) ──────────────────────────────
    group_order: list[tuple[str, str]] = []
    groups: dict[tuple[str, str], list[QueuedMerge]] = {}
    for entry in items:
        key = (entry.repo_github, entry.target_branch)
        if key not in groups:
            group_order.append(key)
            groups[key] = []
        groups[key].append(entry)

    # ── Build the ranked plan ───────────────────────────────────────────────
    result: list[PlannedMerge] = []
    rank = 0

    for key in group_order:
        group = groups[key]
        # PENDING entries sorted by sequence(); all others in DB insertion order.
        pending = [e for e in group if e.state == PENDING]
        non_pending = [e for e in group if e.state != PENDING]
        ordered = sequence(pending) + non_pending

        for entry in ordered:
            rank += 1
            base_status = _state_to_plan_status(entry.state)
            reason: str | None = None

            ci_summary = None
            ci_summary_all = None
            if entry.state == PENDING:
                base_status, reason = _entry_gate_status(
                    entry, board, config, ci_store, gh_ops
                )

                # #1344: structured CI rollup for the TUI's badges. Deliberately
                # scoped to PENDING entries only — the same scope as the gate
                # check above — because `ci_store` is not always the cheap,
                # tick-refreshed `GateSnapshot` (a dict lookup). Two other
                # callers pass a freshly-built *live* `CiStore`
                # (`ci_github.GitHubCi`) instead: `_auto_drain_tick`
                # (serve_app.py, every ~30s when `merge.auto_drain` is on) and
                # `coord merge --plan` (commands/merge.py). `merge_queue`
                # never prunes MERGED entries (see
                # `prune_stale_queue_entries`), so on a long-lived project the
                # queue table accumulates unbounded merged history — widening
                # this to "any entry with a pr_number" would fire one live
                # `gh pr checks` subprocess per historical merged PR on every
                # auto-drain tick, reintroducing the exact unbounded-`gh`-
                # polling failure class #1344 removed from the TUI, just
                # relocated to the daemon. It also wouldn't gain anything on
                # the safe /board path: `GateSnapshotRefresher.refresh` itself
                # only ever populates checks for entries that are PENDING at
                # refresh time, so a MERGING/MERGED row never had real
                # snapshot data to render in the first place.
                #
                # #2446: `ci_summary` MUST stay derived from the same
                # (already required-narrowed) `list_checks_for_pr` view
                # `_entry_gate_status` just consulted above — do not widen it
                # to the unfiltered check list. :func:`ci_rollup_all_clear`
                # (used by both `coord.drive_queue`'s #2158 park-recovery and
                # `coord.drive_state`'s #2808 recovery) reads this exact
                # field as positive evidence that a frozen "CI running:"
                # raw-row string has gone stale, and that evidence is only
                # valid when it is counting the SAME checks the live gate
                # decision is based on (see that function's docstring);
                # widening it here would make a still-pending ADVISORY check
                # block the #2158 park-recovery self-heal even though the
                # gate itself (and GitHub's own merge button) is already
                # clear. Advisory visibility is a genuinely separate concern
                # — see
                # `ci_summary_all` below.
                if ci_store is not None and ci_store.is_available and entry.pr_number:
                    checks = ci_store.list_checks_for_pr(entry.repo_github, entry.pr_number)
                    if checks:
                        ci_summary = summarize_counts(checks)

                    # #2446: the unfiltered (required + advisory) rollup —
                    # pure visibility, never consulted by any gate decision
                    # or self-heal evidence. Lets `coord merge --plan`/the
                    # TUI still show a regressed advisory check (e.g.
                    # `Acceptance (web)`) even though it can no longer block
                    # `_entry_gate_status` above or the #2158 recovery read
                    # above. Falls back to `ci_summary` for a `CiStore`
                    # stand-in that predates `list_all_checks_for_pr`.
                    list_all = getattr(ci_store, "list_all_checks_for_pr", None)
                    all_checks = (
                        list_all(entry.repo_github, entry.pr_number)
                        if list_all is not None
                        else checks
                    )
                    if all_checks:
                        ci_summary_all = summarize_counts(all_checks)

            result.append(PlannedMerge(
                assignment_id=entry.assignment_id,
                repo_name=entry.repo_name,
                repo_github=entry.repo_github,
                branch=entry.branch,
                target_branch=entry.target_branch,
                issue_number=entry.issue_number,
                issue_title=entry.issue_title,
                rank=rank,
                size=entry.size,
                status=base_status,
                reason=reason,
                pr_number=entry.pr_number,
                ci_summary=ci_summary,
                ci_summary_all=ci_summary_all,
                enqueued_at=entry.enqueued_at,
                last_attempt=entry.last_attempt,
                milestone=milestones.get((entry.repo_name, entry.issue_number)),
                auto_drain=auto_drain,
            ))

    return result


# ── Sequencing ───────────────────────────────────────────────────────────

def sequence(items: Iterable[QueuedMerge]) -> list[QueuedMerge]:
    """Order pending entries. Smaller diffs first; unknown sizes go last."""
    pending = [x for x in items if x.state == PENDING]
    return sorted(
        pending,
        key=lambda x: (x.size if x.size is not None else 10**9, x.assignment_id),
    )


def reorder(items: list[QueuedMerge], order: list[str]) -> list[QueuedMerge]:
    """Return `items` reordered so that assignment_ids in `order` come first
    in the given sequence. Unknown IDs are dropped from the override."""
    by_id = {x.assignment_id: x for x in items}
    head = [by_id[aid] for aid in order if aid in by_id]
    tail = [x for x in items if x.assignment_id not in set(order)]
    return head + tail


# ── Sibling overlap warnings (#920) ─────────────────────────────────────────
#
# The 2026-07-02 mess (docs referenced in #915) was triggered by late
# merging of overlapping sibling branches: #769/#645/#770 (+#768) were a
# milestone chain all editing the same new files, approved but left sitting
# while main moved, so every rebase collided with its siblings' additions.
# Nothing warned that these would conflict if merged out of order or late.
#
# `find_sibling_overlaps` is a pure, read-only heuristic over the merge
# queue: it groups PENDING (i.e. approved — see `enqueue_approved_work`'s
# review+smoke gate) entries by `(repo_github, target_branch)`, clusters
# same-group entries whose originating assignment's `files_allowed`
# (the brain's inferred "files likely touched" — the same signal
# `compute_do_not_touch` uses pre-dispatch, see `coord.dispatch`) overlap,
# and reports a warning once the oldest member of a ≥2-entry cluster has
# been sitting in the queue at least `config.merge.sibling_overlap_aging_hours`.


@dataclass(frozen=True)
class SiblingOverlapWarning:
    """≥2 approved, aging queue entries whose branches touch the same files.

    `issue_numbers` is already in the suggested merge order — oldest
    ``enqueued_at`` first, since that entry has drifted furthest from a
    moving main and merging it first shrinks the others' eventual rebase.
    """

    repo_name: str
    target_branch: str
    issue_numbers: tuple[int, ...] = field(default_factory=tuple)
    overlapping_files: tuple[str, ...] = field(default_factory=tuple)
    oldest_age_hours: float = 0.0


def find_sibling_overlaps(
    board,
    config,
    *,
    now: float | None = None,
) -> list[SiblingOverlapWarning]:
    """Detect approved, aging, file-overlapping sibling branches in the queue.

    Pure/read-only: loads the queue via :func:`load_queue`, reads
    ``files_allowed`` off the matching assignments on *board*
    (``board.completed`` + ``board.active``), does no GitHub/subprocess
    calls. ``config.merge.sibling_overlap_aging_hours`` (default 24h) gates
    how long the oldest entry in an overlapping cluster must have waited
    before it's worth surfacing — a value of ``0`` (or a missing
    ``merge`` config) disables the warning entirely.

    Only ``PENDING`` entries are considered: by the time an assignment has a
    queue entry, :func:`enqueue`/:func:`enqueue_approved_work` have already
    applied the review+smoke gate, so a PENDING entry is "approved" in the
    sense #920 means. Entries without a recorded ``enqueued_at`` (pre-#274
    rows) are skipped — there's no age to measure.
    """
    aging_hours = getattr(getattr(config, "merge", None), "sibling_overlap_aging_hours", 24.0)
    if not aging_hours or aging_hours <= 0:
        return []
    if now is None:
        now = time.time()

    entries = [e for e in load_queue() if e.state == PENDING and e.enqueued_at is not None]
    if len(entries) < 2:
        return []

    pool = (
        list(getattr(board, "completed", []) or [])
        + list(getattr(board, "active", []) or [])
    )
    files_by_aid: dict[str, set[str]] = {}
    for a in pool:
        aid = getattr(a, "assignment_id", None)
        if aid:
            files_by_aid[aid] = set(getattr(a, "files_allowed", None) or [])

    groups: dict[tuple[str, str], list[QueuedMerge]] = {}
    for e in entries:
        groups.setdefault((e.repo_github, e.target_branch), []).append(e)

    warnings: list[SiblingOverlapWarning] = []
    for (repo_github, target_branch), group in groups.items():
        if len(group) < 2:
            continue

        # Union-find: cluster entries transitively sharing >=1 file.
        parent = {e.assignment_id: e.assignment_id for e in group}

        def find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: str, b: str) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        for i in range(len(group)):
            files_i = files_by_aid.get(group[i].assignment_id, set())
            if not files_i:
                continue
            for j in range(i + 1, len(group)):
                files_j = files_by_aid.get(group[j].assignment_id, set())
                if files_i & files_j:
                    union(group[i].assignment_id, group[j].assignment_id)

        clusters: dict[str, list[QueuedMerge]] = {}
        for e in group:
            clusters.setdefault(find(e.assignment_id), []).append(e)

        for members in clusters.values():
            if len(members) < 2:
                continue
            oldest_enqueued = min(m.enqueued_at for m in members)
            age_hours = (now - oldest_enqueued) / 3600.0
            if age_hours < aging_hours:
                continue

            ordered = sorted(members, key=lambda m: (m.enqueued_at, m.assignment_id))
            overlap_files: set[str] = set()
            for i in range(len(ordered)):
                files_i = files_by_aid.get(ordered[i].assignment_id, set())
                for j in range(i + 1, len(ordered)):
                    files_j = files_by_aid.get(ordered[j].assignment_id, set())
                    overlap_files |= files_i & files_j

            warnings.append(SiblingOverlapWarning(
                repo_name=members[0].repo_name,
                target_branch=target_branch,
                issue_numbers=tuple(m.issue_number for m in ordered),
                overlapping_files=tuple(sorted(overlap_files)),
                oldest_age_hours=round(age_hours, 1),
            ))

    warnings.sort(key=lambda w: (-w.oldest_age_hours, w.repo_name, w.target_branch))
    return warnings


# ── Staging section (#778) ────────────────────────────────────────────────────

# Status values for StagingItem.status — never stored in the DB.
STAGING_READY = "ready"      # all gates pass; will be enqueued on the next tick
STAGING_BLOCKED = "blocked"  # at least one non-review gate is failing


@dataclass
class StagingItem:
    """One entry in the 'approved but not yet queued' staging section.

    Populated by :func:`staging_items` which scans the board for completed
    work assignments that have an approved review (or don't need one) but
    have not yet been admitted to the merge queue.  Exposed on ``/board`` so
    thin clients (TUI, phone webapp) can answer "did my PR make it in?" without
    a manual ``coord merge --dry-run``.
    """

    assignment_id: str
    repo_name: str
    issue_number: int
    issue_title: str
    branch: str
    status: str          # STAGING_READY | STAGING_BLOCKED
    reason: str | None   # None when ready; human-readable gate failure when blocked


# #2085: `_work_has_approved_review_a` (a hand-rolled "any approve on any
# connected work id" scan, no SHA/patch-id binding at all) used to live here
# as a second implementation of the same question `has_approved_review`
# answers — "two surfaces that happen to agree" is exactly the shape #2096
# warns about, and this one agreed by being *more* permissive than the real
# gate rather than less: a staging item could read READY off a review that
# `coord merge` would refuse as stale. `has_approved_review` is already
# duck-typed on `.assignment_id`/`.branch` (both present on a raw
# `Assignment`) via `_chain_work_ids`, and getattr-defaults every SHA/
# patch-id field a raw Assignment doesn't carry to `None` — which, since
# #2085, means it fails CLOSED on any review whose approval can't be
# confirmed fresh rather than skipping the check. staging_items now calls
# `has_approved_review(a, board, gh_ops)` directly below.


def _staging_smoke_entry(a, config):
    """Build the minimal duck-typed entry :func:`evaluate_smoke_verdict` needs
    for a staging candidate (#1640).

    A staging item is by definition *not* in the merge queue, so there is no
    :class:`QueuedMerge` row carrying ``branch_head_sha`` /
    ``target_branch_head_sha`` / ``branch_patch_id``. The shim supplies the
    identity fields (``assignment_id``/``branch``/``repo_github``/
    ``target_branch``) the evaluator needs to *look those up* through a
    ``gh_ops``, and leaves the SHA fields ``None`` so a ``gh_ops=None`` call
    stays I/O-free.

    ``target_branch`` is the repo's ``default_branch``, not the #934
    milestone feature branch: resolving the latter costs a ``gh`` call, and
    this function is on the ``/board`` read path. A staging candidate on a
    milestone repo therefore compares against the wrong base and simply fails
    the freshness check open — the same "anchor missing → skip that half"
    convention the evaluator already uses, never a false *block*.
    """
    repo_cfg = None
    if config is not None:
        try:
            repo_cfg = config.repo(getattr(a, "repo_name", None) or "")
        except Exception:  # noqa: BLE001 — unknown repo: no live lookup possible
            repo_cfg = None
    return QueuedMerge(
        assignment_id=getattr(a, "assignment_id", None) or "",
        repo_name=getattr(a, "repo_name", None) or "",
        repo_github=getattr(repo_cfg, "github", None) or "",
        branch=getattr(a, "branch", None) or "",
        target_branch=getattr(repo_cfg, "default_branch", None) or "",
        issue_number=int(getattr(a, "issue_number", 0) or 0),
        issue_title=getattr(a, "issue_title", None) or "",
    )


def staging_items(board, config, gh_ops: "GhOps | None" = None) -> list[StagingItem]:
    """Return work assignments that are done+approved but not yet in the queue.

    Scans ``board.completed`` for ``status=done`` assignments whose ``type``
    is in :data:`coord.models.WORK_LIKE_TYPES` (``"work"`` or
    ``"mock-author"``, #930) and returns one :class:`StagingItem` per
    candidate that has an approved review
    (or doesn't need one) but hasn't yet been admitted to the merge queue.
    Each item is classified:

    * ``STAGING_READY``   — all gates pass; will be enqueued on the next daemon
      tick (typically within 30 s of approval).
    * ``STAGING_BLOCKED`` — the smoke / test gate is failing; the item cannot
      enter the queue until the operator records a verdict (``coord test
      --passed`` / ``--skipped``).

    Items that have NOT received an approved review are silently excluded so
    that the staging section only shows work the pipeline has already green-lit.

    The function is intentionally **read-only**: no DB writes.  Pass
    ``board=None`` or ``config=None`` to skip gate evaluation (useful in
    tests that only care about filtering logic).

    #1640: the smoke gate here used to read the raw ``test_state`` column
    with no freshness check at all, so it printed READY (and ``/board``'s
    staging section showed green) for an assignment whose verdict
    :func:`has_smoke_verdict` — the reader ``coord merge`` actually uses —
    rejects as stale under the #1479 binding. It now routes through the same
    :func:`evaluate_smoke_verdict` helper as every other smoke reader, so the
    two can no longer disagree, and reports *which* failure it is.

    *gh_ops* is optional and, when ``None`` (the default), no GitHub call is
    made: the freshness anchors simply aren't available, and the evaluation
    degrades to the terminal-verdict check it has always performed. Callers
    that can supply a client — or the daemon's tick-refreshed
    :class:`coord.gate_snapshot.GateSnapshot`, which serves the same two
    lookups without live I/O — get the full freshness binding.
    """
    existing_queue = load_queue()

    # Fast-lookup: assignment IDs already in the queue (any state).
    queued_aids: set[str] = {x.assignment_id for x in existing_queue}

    # Fast-lookup: branches already in the queue (any state).  A fix worker
    # dispatched after the original work was enqueued will have a different
    # assignment_id but share the same branch — so dedup by branch too.
    queued_branches: set[str] = {x.branch for x in existing_queue if x.branch}

    # Fast-lookup: (repo_name, issue_number) pairs already MERGED so we skip
    # issues whose prior attempt was already shipped. Consults the archive
    # too (#1107 Part 3) since the winning entry may have aged out of the
    # live table by the time a later duplicate work item shows up here.
    already_merged = merged_issue_keys()

    result: list[StagingItem] = []
    completed = list(getattr(board, "completed", []) or [])

    for a in completed:
        if getattr(a, "type", None) not in WORK_LIKE_TYPES:
            continue
        if getattr(a, "status", None) != "done":
            continue

        aid = getattr(a, "assignment_id", None)
        branch = getattr(a, "branch", None)
        if not aid or not branch:
            continue

        repo_name = getattr(a, "repo_name", None) or ""
        issue_number = int(getattr(a, "issue_number", 0) or 0)
        issue_title = getattr(a, "issue_title", None) or ""

        # Skip items already tracked in the queue (by assignment_id or branch).
        # Branch-level dedup catches fix workers that share a branch with an
        # already-queued original work assignment (#778).
        if aid in queued_aids or branch in queued_branches:
            continue

        # Skip if the issue has already been merged via a prior work attempt.
        if (repo_name, issue_number) in already_merged:
            continue

        # Gate: review.  Skip entirely when review is required but NOT yet
        # approved — the item isn't "approved" yet and should not appear in the
        # staging section (it belongs to the pipeline, not the merge staging).
        if config is not None and board is not None:
            if requires_review(a, config) and not has_approved_review(a, board, gh_ops, config=config):
                continue

        # Gate: smoke.  When the test gate is enabled and no *fresh* verdict
        # exists, the item appears as BLOCKED rather than being silently
        # excluded.  #1640: shared reader — see the docstring.
        status = STAGING_READY
        reason: str | None = None
        if config is not None and board is not None and requires_smoke(a, config):
            smoke = evaluate_smoke_verdict(
                _staging_smoke_entry(a, config), board, gh_ops
            )
            if not smoke.ok:
                status = STAGING_BLOCKED
                reason = smoke.short_reason

        result.append(StagingItem(
            assignment_id=aid,
            repo_name=repo_name,
            issue_number=issue_number,
            issue_title=issue_title,
            branch=branch,
            status=status,
            reason=reason,
        ))

    return result


# ── Processing ───────────────────────────────────────────────────────────

@dataclass
class MergeEvent:
    # kind is one of: "opened", "sized", "merged", "merged_partial",
    # "merged_close_unconfirmed", "conflict", "skipped", "error",
    # "reopened", "inert_base_move_merged", "merge_gate_reserved"
    entry: QueuedMerge
    kind: str
    message: str = ""
    # Populated only for a "conflict" event raised by `process()`'s own
    # merge-attempt failure (never by a dry-run preview or an earlier,
    # pre-gate conflict check) — the same `issue_resolution` /
    # `issue_close_block_reason` that entry's gate chain already computed
    # this tick. #3836's direct-merge takeover for an inert base-move skew
    # reuses these instead of recomputing them, and treats `None` as "this
    # conflict's gates were not fully evaluated this tick" — a signal to
    # fall through to the ordinary conflict-fix dispatch instead.
    issue_resolution: "IssueResolution | None" = None
    issue_close_block_reason: str | None = None


def _briefing_body(
    entry: QueuedMerge, board=None, gh_ops: "GhOps | None" = None, config=None
) -> str:
    # `Closes #N` makes GitHub auto-close the linked issue when the PR
    # merges — without it the issue stays stranded open and the TUI's
    # lifecycle ledger shows the row as In-flight forever (the brain
    # keeps re-synching it as state=open).  Quadraui #239/#240/#242 hit
    # this in 2026-05; closing the issues was a manual cleanup.
    #
    # #1077: only emit the closing keyword when this entry's issue_number is
    # actually resolved by the PR (`CLOSES_ISSUE_TYPES`). A "mock-author"
    # entry's issue_number is the milestone's tracking issue — closing it on
    # merge is wrong (the epic reads "done" while its sub-issues are still
    # open), so it gets the non-closing `Refs #N` instead.
    #
    # #3502: even for a `CLOSES_ISSUE_TYPES` entry, the worker's/reviewer's
    # own `ISSUE_RESOLUTION:` judgment (:func:`_issue_resolution_for_entry`)
    # can veto the closing keyword — this call site is reached when
    # `process()` finds no `pr_number` yet, i.e. right before merging, by
    # which point a review has almost always already run, so both halves of
    # the judgment are usually available. *board*/*gh_ops* default to
    # ``None`` (every pre-#3502 test/call site) which reads as "resolved" —
    # unchanged behaviour.
    resolution = _issue_resolution_for_entry(entry, board, gh_ops, config=config)
    keyword = (
        "Closes"
        if entry.assignment_type in CLOSES_ISSUE_TYPES and resolution.value == "resolved"
        else "Refs"
    )
    return (
        f"{keyword} #{entry.issue_number}\n\n"
        f"Automated merge from the coordinator for assignment "
        f"{entry.assignment_id} on issue #{entry.issue_number}.\n\n"
        f"Worker branch: `{entry.branch}` → `{entry.target_branch}`."
    )


def _work_assignment_for_entry(entry: QueuedMerge, board) -> Assignment | None:
    """The ``type="work"`` :class:`Assignment` behind *entry*, or ``None``.

    Thin lookup used by :func:`_maybe_clear_expected_red` to read the
    acceptance verdict (``acceptance_state``/``acceptance_sha``) recorded
    by ``coord acceptance record`` for this merge's originating work
    assignment. Scans both ``board.active`` and ``board.completed`` — same
    rationale as :func:`scan_approved_reviews`: by the time ``process()``
    reaches the merge-success path the row may still be on ``active`` for a
    tick before reconcile moves it.
    """
    if board is None:
        return None
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    for a in pool:
        if getattr(a, "assignment_id", None) == entry.assignment_id and getattr(a, "type", None) == "work":
            return a
    return None


def _review_chain_for_entry(entry: QueuedMerge, board) -> list[Assignment]:
    """Every ``type="review"`` :class:`Assignment` covering *entry*'s work
    chain (:func:`_chain_work_ids`), oldest first.

    A scoped re-review (#1476/#3161) carries the SAME
    ``review_of_assignment_id`` as the round it supersedes (see
    :func:`coord.review.dispatch_scoped_review`'s docstring) rather than
    chaining to the previous review row, so there is no parent/child link
    between successive review rounds to walk — only ``dispatched_at`` order
    distinguishes "this round" from "the one before it". Used by
    :func:`_issue_resolution_for_entry` (#3966) to fold EVERY round's own
    `ISSUE_RESOLUTION:` judgment forward, not just the one that ended up
    approving.

    Matches via :func:`_review_covers_chain` (#4269), not a bare
    ``review_of_assignment_id`` comparison — otherwise a scoped review
    dispatched against this chain but not yet repointed onto it (the same
    window :func:`scan_approved_reviews` closed) would be invisible here
    while that scan already counts it as the approval, splitting this
    chain's `ISSUE_RESOLUTION:` fold and :func:`_out_of_delta_review_gate`
    (both built on this function) from the gate that decided the entry was
    approved in the first place.
    """
    if board is None:
        return []
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    branch_work_ids = _chain_work_ids(entry, pool)
    if not branch_work_ids:
        return []
    reviews = [
        a for a in pool
        if getattr(a, "type", None) == "review"
        and _review_covers_chain(a, branch_work_ids)
    ]
    reviews.sort(key=lambda a: getattr(a, "dispatched_at", None) or 0.0)
    return reviews


def _issue_resolution_for_entry(
    entry: QueuedMerge, board, gh_ops: "GhOps | None" = None, config=None,
) -> IssueResolution:
    """(#3502, widened by #3966) The EFFECTIVE `ISSUE_RESOLUTION:` verdict
    for *entry*, computed in two stages so the settled #3502 "never the
    reverse" guarantee (a REVIEWER can never silently downgrade the
    WORKER's own `partial`/`investigation` self-report back to "resolved")
    stays intact while also fixing #3966 (a scoped re-review that drops a
    PRIOR REVIEW ROUND's `partial`):

    1. Fold every review round's own judgment together, chronologically,
       among THEMSELVES. Each fold normally wins any disagreement that
       makes it MORE cautious, never less
       (:func:`coord.models.effective_issue_resolution`) — UNLESS a later
       round's judgment is an EXPLICIT `ISSUE_RESOLUTION: resolved` (its
       ``explicit`` bit set, meaning that reviewer actually wrote the
       marker rather than leaving it out), in which case that later,
       independent opinion wins outright and clears whatever an earlier
       round accumulated. A round that states no `ISSUE_RESOLUTION:` line
       of its own parses to the same "resolved" VALUE but with
       ``explicit=False``, indistinguishable from silence, so it can never
       drop a prior round's `partial`/`investigation` — only an explicit
       restatement can.
    2. Combine that folded reviewer verdict with the WORKER's own judgment
       (its `completion_summary`) exactly once, via the same
       :func:`coord.models.effective_issue_resolution` — which is where
       "never the reverse" actually lives: even an explicit, unanimous
       "resolved" from every review round can never undo the worker's own
       `partial`/`investigation` admission.

    Folds the WHOLE review chain, not just the rounds up to the one that
    happened to approve: `scan_approved_reviews` can pick an arbitrary
    approving round among several with no recorded `review_patch_id`
    (pre-#821 rows), and truncating there risked silently dropping a
    LATER round's more-cautious judgment. Since the fold is monotonically
    cautious except for the explicit-"resolved" escape hatch above,
    folding everything is strictly safer than guessing a cutoff.

    Both halves degrade gracefully to "resolved" (today's unconditional
    behaviour) when unavailable:

    * *board* is ``None``, or the originating `work` assignment can't be
      found on it (:func:`_work_assignment_for_entry`) — no worker claim to
      read.
    * No approving review is found (:func:`scan_approved_reviews`) — no
      reviewer claim to read at all. When one is found, every round's
      findings are recovered from the GitHub message bus in a SINGLE fetch
      (:func:`coord.review.fetch_review_findings_from_github_many` — the
      one review-findings source this module can reach without a
      notify.py/state.py DB round trip); a round missing from the result
      (comment never posted, or the fetch failed outright) simply doesn't
      contribute to the fold.

    Deferred-imports `coord.review` to avoid a circular import (`review.py`
    does not import `merge_queue.py` at module level, but keeping the
    import local here mirrors every other cross-module deferred import in
    this file).

    *config*, when supplied, is forwarded to :func:`scan_approved_reviews`
    (#3707) so an ancillary-only rebase still finds its covering approval
    here too — otherwise this would fall back to "no reviewer claim to
    read" for exactly the entries the merge gate now treats as approved.
    """
    work = _work_assignment_for_entry(entry, board)
    worker_resolution = parse_issue_resolution(
        getattr(work, "completion_summary", None) if work is not None else None
    )

    reviewer_resolution: IssueResolution | None = None
    if board is not None:
        scan = scan_approved_reviews(entry, board, gh_ops, config=config)
        if scan.approved and scan.review_assignment is not None:
            from coord.review import fetch_review_findings_from_github_many  # noqa: PLC0415

            # Fold EVERY round in the chain (not just up to the one that
            # approved — see the docstring above on why no cutoff is used).
            chain = _review_chain_for_entry(entry, board)
            try:
                findings_by_id = fetch_review_findings_from_github_many(
                    entry.repo_github,
                    entry.issue_number,
                    (a.assignment_id for a in chain),
                )
            except Exception:  # noqa: BLE001 — best-effort; keeps the running fold
                findings_by_id = {}

            for round_assignment in chain:
                findings = findings_by_id.get(round_assignment.assignment_id)
                if findings is None:
                    continue
                candidate = findings.issue_resolution
                if reviewer_resolution is None:
                    reviewer_resolution = candidate
                elif candidate.explicit and candidate.value == "resolved":
                    # A later, independent review round that DELIBERATELY
                    # restates "resolved" (not a missing line defaulting to
                    # it) may clear what an earlier review round
                    # accumulated — reviewer rounds re-checking each other
                    # is exactly what #3966 asks for.
                    reviewer_resolution = candidate
                else:
                    reviewer_resolution = effective_issue_resolution(
                        reviewer_resolution, candidate
                    )

    return effective_issue_resolution(worker_resolution, reviewer_resolution)


@dataclass(frozen=True)
class OutOfDeltaReviewGate:
    """Result of `_out_of_delta_review_gate` — see that function. `reason`
    is only meaningful when `pending` is ``True``; it is what the merge
    gate's `entry.error`/`MergeEvent` message surfaces to an operator, and
    deliberately distinguishes "a round actually flagged something" from
    "could not confirm nothing was flagged" (#4187 review) — the two have
    different remediations (wait for the flag to clear vs. check why
    GitHub is unreachable).
    """

    pending: bool
    reason: str = ""


def _out_of_delta_review_gate(
    entry: "QueuedMerge", board, gh_ops: "GhOps | None" = None, config=None,
) -> OutOfDeltaReviewGate:
    """True (`pending`) when *entry*'s chain needs one FULL (non-scoped)
    approving review before merge, because a scoped round in it either (a)
    raised a blocking finding OUTSIDE the delta it was scoped to review, or
    (b) `approve`d while leaving a prior blocking finding it was asked to
    classify `unresolved` (#4187).

    `build_scoped_review_briefing`'s fix-round path asks a scoped
    re-reviewer to list an out-of-delta finding under its own
    `## New non-blocking findings (out of delta)` heading rather than
    `request-changes` for it — the round that raised it is recorded as
    non-blocking on ITS own verdict (that scoped round may still `approve`).
    It also asks the re-reviewer to classify every prior id-tagged finding
    `resolved`/`unresolved` in a `## Finding resolution` section
    (`parse_scoped_rereview_classification`); an `approve` verdict that
    still leaves an id `unresolved` is the same kind of self-contradiction
    — the round's own structured response disagrees with its verdict. This
    gate is the other half of both deals: the PR as a whole may not merge
    on the strength of such a scoped approval alone until one full review
    has actually looked at the whole diff and approved it.

    Walks the FULL review chain (`_review_chain_for_entry`), not just the
    round that happens to be the current approval — a later scoped round
    could otherwise bury an earlier one's flag. Fetches every round's
    findings body in a single batched call
    (`coord.review.fetch_review_findings_from_github_many`), mirroring
    `_issue_resolution_for_entry`'s own fold. A round's *prior_ids* (what
    `resolved:`/`unresolved:` must classify) is the set of blocking-finding
    ids on the chain's PREVIOUS review round — ``_review_chain_for_entry``
    already documents that only dispatch order, not an explicit parent
    link, tells "this round" apart from "the one before it".

    Unlike `_issue_resolution_for_entry`'s identical-shaped fetch, a failed
    fetch here does NOT fall back to "nothing found" — #4187 review: that
    would fail OPEN (merge proceeds) on exactly the condition — a `gh`
    outage/rate-limit — that is this module's normal way of losing read
    access, right next to a sibling review gate that fails closed on the
    identical "can't confirm" case (see `process()`'s "#821: fail closed"
    comment). A fetch failure is only reported, distinctly, when there is
    at least one scoped round to be worried about in the first place; a
    chain with none never needed the fetch, so a transient GitHub outage
    elsewhere can't hold it hostage.

    Returns ``pending=False`` when *board* is ``None``, when the chain has
    no scoped rounds at all, or when every flagged round is already
    followed by a qualifying full approval.
    """
    if board is None:
        return OutOfDeltaReviewGate(pending=False)
    chain = _review_chain_for_entry(entry, board)
    scoped_rounds = [a for a in chain if getattr(a, "review_scoped", False)]
    if not scoped_rounds:
        return OutOfDeltaReviewGate(pending=False)
    from coord.review import (  # noqa: PLC0415
        fetch_review_findings_from_github_many,
        parse_blocking_findings,
        parse_scoped_rereview_classification,
    )

    fetch_failed = False
    try:
        findings_by_id = fetch_review_findings_from_github_many(
            entry.repo_github, entry.issue_number, (a.assignment_id for a in chain),
        )
    except Exception:  # noqa: BLE001 — distinguished below, not swallowed
        findings_by_id = {}
        fetch_failed = True

    flagged_at: float | None = None
    for idx, a in enumerate(chain):
        if not getattr(a, "review_scoped", False):
            continue
        findings = findings_by_id.get(a.assignment_id)
        if findings is None:
            continue
        prior_ids: frozenset[str] = frozenset()
        if idx > 0:
            prior_findings = findings_by_id.get(chain[idx - 1].assignment_id)
            if prior_findings is not None:
                prior_ids = frozenset(
                    f.id for f in parse_blocking_findings(prior_findings.body)
                )
        classification = parse_scoped_rereview_classification(
            findings.body, prior_ids=prior_ids,
        )
        flagged = bool(classification.new_blocking_out_of_delta) or (
            bool(classification.unresolved_ids)
            and getattr(a, "review_verdict", None) == "approve"
        )
        if flagged:
            dispatched_at = getattr(a, "dispatched_at", None) or 0.0
            flagged_at = dispatched_at if flagged_at is None else max(flagged_at, dispatched_at)

    if flagged_at is None:
        if fetch_failed:
            # #4187 review: fail CLOSED — a scoped round exists in this
            # chain and its out-of-delta/unresolved-finding state could not
            # be confirmed, not confirmed clean.
            return OutOfDeltaReviewGate(
                pending=True,
                reason=(
                    "cannot confirm out-of-delta review state (GitHub "
                    "unreadable) — a scoped re-review exists in this "
                    "chain and its findings could not be fetched"
                ),
            )
        return OutOfDeltaReviewGate(pending=False)  # confirmed clean

    for a in chain:
        if getattr(a, "review_scoped", False):
            continue  # must be a FULL (non-scoped) review
        if getattr(a, "review_verdict", None) != "approve":
            continue
        dispatched_at = getattr(a, "dispatched_at", None) or 0.0
        if dispatched_at >= flagged_at:
            return OutOfDeltaReviewGate(pending=False)  # a qualifying full review already ran
    return OutOfDeltaReviewGate(
        pending=True,
        reason=(
            "a scoped re-review flagged a blocking finding outside its "
            "delta, or approved without resolving a prior blocking "
            "finding — one full review is required before merge"
        ),
    )


def out_of_delta_full_review_pending(
    entry: "QueuedMerge", board, gh_ops: "GhOps | None" = None, config=None,
) -> bool:
    """Bool convenience wrapper over `_out_of_delta_review_gate` — see that
    function for the full gate (and its fail-closed/fail-open distinction).
    Prefer `_out_of_delta_review_gate` directly when the caller wants to
    surface *why* the gate fired, e.g. in a `MergeEvent`/`entry.error`
    message.
    """
    return _out_of_delta_review_gate(entry, board, gh_ops, config=config).pending


def dispatch_full_review_for_out_of_delta_gate(
    entry: "QueuedMerge", board, config, **dispatch_review_kwargs,
) -> "Assignment | None":
    """Auto-dispatch the one full (non-scoped) review the out-of-delta gate
    (`_out_of_delta_review_gate`) requires before *entry* can merge.

    Resolves the work leg the gate is blocked on (`_work_assignment_for_
    entry`) and dispatches a review for it via
    `coord.review.dispatch_review`, passing
    `require_full_review_for_out_of_delta_gate=True` so that call's
    ordinary "one review per leg" guard does not refuse the very review
    this gate exists to require. Every OTHER guard inside `dispatch_review`
    still applies — in particular its active-dispatch dedupe and atomic
    claim, both keyed on the work leg's own `assignment_id` — so calling
    this again while a review is already pending or in flight for the same
    head is a safe no-op, and a new push (which lands as a new work leg
    with a new `assignment_id`) re-arms it automatically.

    *dispatch_review_kwargs* forwards straight through to
    `coord.review.dispatch_review` (`http_client`, `pr_lookup`,
    `claude_md_reader`, ... — the exact same injection points that
    function's own callers use) rather than duplicating its parameter list
    here; tests inject stubs the same way they do for a direct
    `dispatch_review` call.

    Returns the dispatched review `Assignment`, or `None` when no work leg
    could be resolved on *board*, `dispatch_review` itself declined, or it
    raised — either way check the resolved work leg's own
    `review_dispatch_reason` for why; an unexpected exception is caught
    here and recorded there too (mirroring `dispatch_review`'s own `_deny`
    convention) rather than propagating and aborting the rest of this
    merge-queue pass over an unrelated entry's dispatch failure.
    """
    if board is None:
        return None
    work = _work_assignment_for_entry(entry, board)
    if work is None:
        return None
    from coord.review import dispatch_review  # noqa: PLC0415

    try:
        return dispatch_review(
            work, board, config,
            require_full_review_for_out_of_delta_gate=True,
            **dispatch_review_kwargs,
        )
    except Exception as exc:  # noqa: BLE001 — must not crash the merge pass
        work.review_dispatch_reason = f"full-review auto-dispatch raised: {exc}"
        return None


def _test_author_effective_issue_number(entry: QueuedMerge, board) -> int | None:
    """#2191: the child issue a ``type="test-author"`` merge entry's slice
    is actually FOR — resolved via ``coord.models.effective_issue_number``
    from the originating assignment's ``for_issue_number``, NOT
    ``entry.issue_number``. For a test-author row, ``entry.issue_number``
    (== ``Assignment.issue_number``) is always the milestone's TRACKING
    issue: every JIT slice for one milestone shares a single branch/PR, so
    ``issue_number`` alone can't tell "this is #1039's slice" from "this is
    #1042's slice" apart (see ``Assignment.for_issue_number``'s docstring).
    Mirrors :func:`_work_assignment_for_entry`'s board scan, just keyed on
    ``type == "test-author"``.

    Returns ``None`` when no originating assignment is found on the board
    (best-effort — the PR-open path this feeds never blocks on it) or when
    it's milestone-mode (Gate A) authoring, where ``for_issue_number`` is
    unset and ``effective_issue_number`` falls back to the tracking issue
    itself — deliberately inert downstream, since no manifest ever maps a
    test id to the tracking issue.
    """
    if board is None:
        return None
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    for a in pool:
        if (
            getattr(a, "assignment_id", None) == entry.assignment_id
            and getattr(a, "type", None) == "test-author"
        ):
            from coord.models import effective_issue_number  # noqa: PLC0415

            return effective_issue_number(a)
    return None


def _expected_red_ids_for_entry(
    entry: QueuedMerge, gh_ops: GhOps, config=None,
) -> frozenset[str]:
    """#2199 review (blocking finding 2) / #2266 review (non-blocking
    finding): the ``expected_red`` test ids, if any, recorded against
    *entry*'s issue in some ``ms-*/manifest.yml`` on ``entry.target_branch``.

    Two call sites need this:

    * :func:`_issue_has_expected_red_entries` — the scope check that keeps
      :func:`_maybe_clear_expected_red`'s loud "no passing trust-gate
      verdict" diagnostic from firing on every ordinary
      ``CLOSES_ISSUE_TYPES`` merge fleet-wide (no driver configured, no
      oracle-opted-in milestone, an ``oracle:exempt`` issue — none of which
      ever populate ``expected_red`` for their issue, #2191). Those merges
      have nothing here for ``coord acceptance record`` to ever have
      cleared and never will; before this check, the diagnostic branch
      below could not tell them apart from an issue that genuinely IS in
      scope and genuinely IS stuck red, so it printed the same
      actionable-looking (and, for a driverless repo, un-followable)
      advice on every single one.
    * :func:`_maybe_clear_expected_red`'s clear branch, to put the actual
      test ids (not just a pr/branch pair) into the durable audit row —
      matching ``coord acceptance expected-red --clear``'s
      ``details["test_ids"]`` so a merge-queue-triggered clear is just as
      correlatable back to specific stuck tests as a CLI-triggered one.

    Reuses the exact API-only lookup ``coord.acceptance.
    clear_expected_red_via_pr`` already performs on the success path —
    best-effort/read-only like the rest of this sweep: any lookup failure
    (unreachable API, older ``gh_ops`` stub missing the list/get methods)
    reads as "nothing recorded", matching :func:`coord.acceptance.
    find_ms_manifest_for_issue_via_api`'s own fail-soft posture.

    #2896 review: *config*, when given, supplies the acceptance SEARCH
    ROOTS for the lookup (``coord.acceptance.search_roots_for_repo``). It
    is not optional in spirit — without it the sweep only sees the shared
    repo-root ``tests/acceptance/`` tree, so a relocated
    (entrypoint-linked) milestone's entries read as "nothing recorded" and
    :func:`_maybe_clear_expected_red` silently takes its "not in scope for
    the oracle loop at all" branch: no clear, no ``MergeEvent``, no audit
    row — exactly the #2199 regression its own docstring says was fixed.
    It defaults to ``None`` only so an older/partial caller degrades to the
    legacy single-root behaviour instead of raising.
    """
    from coord.acceptance import (  # noqa: PLC0415
        find_ms_manifest_for_issue_via_api,
        search_roots_for_repo,
    )

    try:
        found = find_ms_manifest_for_issue_via_api(
            entry.repo_github, entry.target_branch, entry.issue_number,
            gh_ops=gh_ops,
            search_roots=search_roots_for_repo(config, entry.repo_name),
        )
    except Exception:  # noqa: BLE001 — best-effort, same posture as callers
        return frozenset()
    if found is None:
        return frozenset()
    _path, _text, _blob_sha, data = found
    return frozenset(data.expected_red.get(entry.issue_number, frozenset()))


def _issue_has_expected_red_entries(
    entry: QueuedMerge, gh_ops: GhOps, config=None,
) -> bool:
    """Whether *entry*'s issue has at least one ``expected_red`` entry
    recorded against it. See :func:`_expected_red_ids_for_entry` for why
    this scope check exists — and why *config* matters."""
    return bool(_expected_red_ids_for_entry(entry, gh_ops, config))


def _record_expected_red_audit(
    entry: QueuedMerge,
    event_type: str,
    message: str,
    *,
    test_ids: frozenset[str] | None = None,
) -> None:
    """#2266: durable half of an `expected_red` clear/skip/failure — a
    `MergeEvent` alone only reaches the operator as a `coord merge` output
    line that scrolls past (issue #2266's framing: "nothing durable,
    nothing re-checked"). ``record_audit`` gives the same outcomes
    (cleared, skipped for one of two distinct reasons, pending retry, or
    attempted-and-failed) a queryable row (`coord audit` / `query_audit_log`)
    so a repo with a stuck registry is discoverable without re-reading
    merge output. Best-effort like every other audit call site in this
    module — ``record_audit`` itself never raises.

    *test_ids*, when given, lands in ``details["test_ids"]`` — matching the
    CLI path's (`coord.commands.acceptance._clear_stuck_expected_red`)
    audit payload, per #2266 review non-blocking finding: without it,
    merge-queue-triggered audit rows were harder to correlate back to the
    specific stuck test ids than CLI-triggered ones.
    """
    details: dict[str, object] = {
        "pr_number": entry.pr_number, "target_branch": entry.target_branch,
    }
    if test_ids:
        details["test_ids"] = sorted(test_ids)
    record_audit(
        tier="business",
        category="acceptance",
        event_type=event_type,
        actor="system",
        summary=f"{entry.repo_name}#{entry.issue_number}: {message}",
        repo=entry.repo_name,
        issue=entry.issue_number,
        assignment_id=entry.assignment_id,
        details=details,
    )


def _acceptance_patch_id_matches(
    entry: "QueuedMerge", acceptance_sha: str, gh_ops: "GhOps",
) -> bool:
    """#2298: True when *acceptance_sha* — the commit the trust-gate verdict
    (``coord acceptance record``) was recorded against — introduced the
    *same content* as the commit that just merged, even though the two
    SHAs differ.

    The merge queue's own ``checks_stale``/``smoke_required`` gates force a
    PR sitting behind a moved base to rebase before it can merge at all (a
    re-run CI needs a fresh SHA to attach to); rebasing rewrites
    ``branch_head_sha`` by construction. :func:`_maybe_clear_expected_red`
    treating that SHA change alone as "the content changed" made the two
    gates mutually unsatisfiable on any PR that had to rebase — every such
    merge skipped its ``expected_red`` clear and manually needed one, #2298.

    This mirrors the exact rebase-survives-content fingerprint
    ``has_approved_review`` already uses for the review gate (#1475): a
    content-addressed patch-id (``git patch-id --stable`` over the unified
    diff, via ``gh_ops.get_branch_patch_id``) is insensitive to which
    commit the diff is replayed onto, so a pure rebase (no conflict, no new
    commits) produces the *same* patch-id from a *different* SHA, while a
    genuine content change (a conflict resolved differently, an extra
    commit) does not.

    Compares ``entry.branch_patch_id`` — the diff the commit that just
    merged actually introduced, backfilled on demand via
    :func:`_backfill_branch_patch_id` when `process()` never needed it
    (e.g. neither review nor smoke was required for this entry, the only
    two gates that consult it pre-merge) — against a patch-id computed
    fresh for *acceptance_sha* against ``entry.target_branch``.
    *acceptance_sha* need not be any branch's current tip: per
    :func:`coord.github_ops.get_compare_diff`'s docstring, GitHub's
    three-dot compare API accepts a raw commit SHA for *head* exactly like
    a branch name, the same trick :func:`has_approved_review`'s #1476
    scoped-re-review path already relies on for an old, superseded review
    SHA.

    Returns ``False`` — fail closed — whenever either side is unavailable
    (no patch-id support, a `gh_ops` failure, or *acceptance_sha* no longer
    resolving, e.g. long since garbage-collected): "cannot confirm
    identical content" must never read as "confirmed identical".
    """
    branch_patch_id = getattr(entry, "branch_patch_id", None)
    if branch_patch_id is None:
        branch_patch_id = _backfill_branch_patch_id(entry, gh_ops)
    if branch_patch_id is None:
        return False
    try:
        acceptance_patch_id = gh_ops.get_branch_patch_id(
            entry.repo_github, entry.target_branch, acceptance_sha,
        )
    except Exception:  # noqa: BLE001 — fail-safe, matches _backfill_branch_patch_id
        acceptance_patch_id = None
    return acceptance_patch_id is not None and acceptance_patch_id == branch_patch_id


def _maybe_clear_expected_red(
    entry: QueuedMerge, board, gh_ops: GhOps, config=None,
) -> MergeEvent | None:
    """#2164: right after *entry*'s PR has actually merged into
    ``entry.target_branch``, clear any of its issue's ``expected_red``
    entries that the trust gate (``coord acceptance record``) already
    observed green — this is the ordering event the first cut of #2164 got
    wrong (clearing at record-time, before the merge that's the whole
    point had actually happened; see ``coord.acceptance.
    clear_expected_red_via_pr``'s docstring). Returns ``None`` when there
    is nothing to do (not a `work` entry, or this issue was never in scope
    for the oracle trust gate at all) — every other skip path names itself
    with its own ``MergeEvent`` (see below), so ``coord merge`` output
    never implies a clear that didn't happen. Never raises — every failure
    mode inside ``clear_expected_red_via_pr`` degrades to a message, and
    this wrapper's own lookups are read-only/best-effort.

    #2199 review: before the trust gate had a call site at all
    (``coord acceptance record`` was never invoked by anything —
    ``getattr(work, "acceptance_state", None) != "passed"`` was the
    UNIVERSAL case), this branch returned bare ``None`` — silently. An
    ``expected_red`` entry could then never clear, indistinguishable from
    #1965's genuine vacuous-assertion alarm (quadraui#542). Now it names
    which condition failed instead — but ONLY for an issue actually in
    scope for the oracle loop (:func:`_issue_has_expected_red_entries`,
    #2199 review finding 2): the first cut of this fix regressed to
    printing that same loud, actionable-looking text on every ordinary
    merge fleet-wide, contradicting the acceptance criterion that exempt
    issues and driverless repos stay unaffected.

    #2298: the SHA-exact guard below is no longer the only path to a
    clear. ``checks_stale``/``smoke_required`` refuse a PR whose CI
    predates the current base, so a PR that sits long enough for the base
    to move must rebase to merge at all — which rewrites
    ``entry.branch_head_sha`` even when nothing about the PR's own diff
    changed. Comparing SHAs alone made that guard and those gates mutually
    unsatisfiable on exactly the PRs this whole trust gate exists to
    protect (every rebased oracle-loop merge). See
    :func:`_acceptance_patch_id_matches` for the content-addressed
    fallback that tells a pure rebase apart from a genuine content change.

    #2896 review: *config* is threaded through so every ``expected_red``
    lookup below searches the repo's real acceptance roots, not just the
    shared repo-root tree. A relocated (entrypoint-linked) milestone's
    manifest lives beside its driver's entrypoint (``tui/tests/
    acceptance/ms-NN/``); without *config* the lookup finds nothing there,
    the ``not ids`` branch below reads that as "never in scope for the
    oracle loop", and the clear silently never happens — the exact #2199
    failure this function's diagnostics exist to make impossible.
    """
    if entry.assignment_type not in CLOSES_ISSUE_TYPES:
        return None
    work = _work_assignment_for_entry(entry, board)
    if work is None:
        return MergeEvent(
            entry, "expected_red_clear_skipped_no_work",
            "no `work` assignment found for this merge entry — cannot read "
            "an acceptance verdict; skipping expected_red clear",
        )
    acceptance_state = getattr(work, "acceptance_state", None)
    if acceptance_state != "passed":
        ids = _expected_red_ids_for_entry(entry, gh_ops, config)
        if not ids:
            # Not in scope for the oracle loop at all — the pre-#2199
            # silent no-op is still correct here, not a regression (see
            # the docstring above and #2199 review finding 2).
            return None
        msg = (
            f"no passing trust-gate verdict recorded on {work.assignment_id} "
            f"(acceptance_state={acceptance_state!r}) — the external `coord "
            "acceptance record` re-run either never happened or did not "
            "pass; skipping expected_red clear. Run `coord acceptance "
            f"record --repo {entry.repo_name} --issue {entry.issue_number} "
            "--sha <merged sha>` by hand, or re-drive the issue, to clear "
            "any listed entries."
        )
        # #2266: distinct from the SHA-mismatch guard below — "acceptance
        # never recorded" and "recorded SHA is stale" are different
        # problems with different fixes, so they get distinct event types
        # rather than reaching the operator as the same silence.
        _record_expected_red_audit(
            entry, "expected_red_clear_skipped_no_acceptance", msg, test_ids=ids,
        )
        return MergeEvent(entry, "expected_red_clear_skipped_no_acceptance", msg)
    acceptance_sha = getattr(work, "acceptance_sha", None)
    sha_matches = acceptance_sha is not None and acceptance_sha == entry.branch_head_sha
    # #2298: a bare SHA mismatch no longer voids the verdict outright.
    # `checks_stale`/`smoke_required` force a rebase before a PR sitting
    # behind a moved base can merge at all — which rewrites
    # `branch_head_sha` on every such PR by construction, making this
    # guard and those gates mutually unsatisfiable pre-#2298 (see the
    # issue). Mirror `has_approved_review`'s #1475 patch-id fallback: a
    # SHA mismatch whose content-addressed patch-id still matches is a
    # pure rebase, not a stale observation.
    patch_id_verified = (
        acceptance_sha is not None
        and not sha_matches
        and _acceptance_patch_id_matches(entry, acceptance_sha, gh_ops)
    )
    if not sha_matches and not patch_id_verified:
        # The recorded trust-gate verdict isn't for the exact commit that
        # just merged, and its diff doesn't match the merged commit's diff
        # either (acceptance never ran, a genuine content change landed
        # after the last `record`, or the patch-id comparison itself
        # couldn't be confirmed) — skip rather than clear on a stale
        # observation. #2298 (also worth fixing here): the issue this
        # entry closed is already closed by the time this runs, so
        # `coord acceptance record --sha` (which targets an *open* issue's
        # work assignment) has nothing left to attach to; point at the
        # remedy that actually works from here instead.
        msg = (
            "acceptance_sha does not match the merged commit, and its "
            "content-addressed patch-id does not confirm a pure rebase "
            "either (#2298) — skipping expected_red clear. If this was "
            "genuinely just a rebase onto a moved base, clear by hand: "
            f"`coord acceptance expected-red {entry.repo_name} --clear "
            f"--issue {entry.issue_number}`. If the content actually "
            "changed, a fresh `coord acceptance record` against the "
            "merged SHA (while the issue was still open) was the correct "
            "fix and did not happen."
        )
        _record_expected_red_audit(
            entry, "expected_red_clear_skipped_sha_mismatch", msg,
            test_ids=_expected_red_ids_for_entry(entry, gh_ops, config),
        )
        return MergeEvent(entry, "expected_red_clear_skipped", msg)

    from coord.acceptance import (  # noqa: PLC0415
        classify_expected_red_clear_result,
        clear_expected_red_via_pr,
        search_roots_for_repo,
    )

    # Captured *before* the clear attempt: a successful clear edits the
    # manifest, so looking this up afterwards would just find the ids the
    # clear itself just removed (#2266 review non-blocking finding).
    ids = _expected_red_ids_for_entry(entry, gh_ops, config)
    if patch_id_verified:
        # #2298: name the arm taken — a durable row independent of whether
        # there ends up being anything to clear (the "no_op" branch below
        # never gets one of those), so this rebase-not-content-change call
        # is queryable on its own, the same way every other skip/clear
        # branch here names itself rather than staying silent (#2199).
        _record_expected_red_audit(
            entry, "expected_red_sha_mismatch_patch_id_verified",
            "acceptance_sha does not match the merged commit, but its "
            "content-addressed patch-id does — a pure rebase, not a "
            "content change (#2298); proceeding with expected_red clear",
            test_ids=ids,
        )
    msg = clear_expected_red_via_pr(
        entry.repo_github, entry.repo_name, entry.target_branch, entry.issue_number,
        gh_ops=gh_ops,
        search_roots=search_roots_for_repo(config, entry.repo_name),
    )
    # #2266 review (blocking finding 1): a binary "did the message start
    # with 'cleared expected_red'" conflated a genuine failure with "there
    # was nothing to clear in the first place" — the *common* case for an
    # ordinary oracle-loop merge whose issue was never part of a
    # deliberately-red slice. `classify_expected_red_clear_result` (shared
    # with the CLI `--clear` path, review blocking finding 2) tells those
    # apart; the "no_op" case is reported back via `MergeEvent` for `coord
    # merge` output but never gets a durable audit row — recording one for
    # every ordinary passing merge would drown the genuinely actionable
    # `expected_red_clear_failed` rows this audit trail exists to surface.
    status = classify_expected_red_clear_result(msg)
    if status == "no_op":
        return MergeEvent(entry, "expected_red_clear_noop", msg)
    event_type = {
        "cleared": "expected_red_clear",
        "pending_retry": "expected_red_clear_pending",
        "failed": "expected_red_clear_failed",
    }[status]
    if patch_id_verified:
        # #2298: keep the arm visible on the terminal `coord merge` line
        # too, not just in the audit row above.
        msg = (
            f"{msg} (acceptance_sha rebased since verdict — content "
            "verified identical via patch-id, #2298)"
        )
    # #2266 review (non-blocking finding): `clear_expected_red_via_pr`
    # never raises — every genuine failure degrades to a "warning: ..."
    # string. Make that durable too, not just a merge-output line: a
    # repeated `expected_red_clear_failed` for the same issue is exactly
    # the signal `coord acceptance expected-red --clear` (the re-fire
    # path) exists for.
    _record_expected_red_audit(entry, event_type, msg, test_ids=ids)
    return MergeEvent(entry, event_type, msg)


def _maybe_push_design_round(
    entry: QueuedMerge, config, gh_ops: GhOps
) -> "MergeEvent | None":
    """PDR-3 (#2508): right after a `type="mock-author"` (Gate A) PR has
    actually merged into ``entry.target_branch``, push its rendered mock
    bundle + contract to the portal as a design round — the epic-#2506
    bridge's third leg, wiring PDR-1's link (``coord portal link``,
    #2507) and PDR-2's upload route (coord-portal#120) into the one signal
    ``coord/merge_queue.py`` already fires for any assignment type: a real
    merge.

    Returns ``None`` for every "nothing to do" reason — not a `mock-author`
    entry, no ``portal:`` block configured, the tracking issue isn't under
    a milestone, or (the common case pre-#2508) the milestone has no portal
    link on file. That last one is the fail-open posture
    ``coord.portal_bridge``'s module docstring already states for the rest
    of this bridge: "a portal outage must never block a merge or a
    dispatch" applies just as much to "there's simply no portal submission
    for this milestone yet" — until an operator runs ``coord portal link``,
    this is silently, correctly, a no-op. Every other failure (can't fetch
    the tracking issue, can't collect the bundle, upload/enqueue rejected)
    degrades to a ``design_round_push_failed`` event rather than raising —
    called from ``process()`` inside its own try/except, same discipline as
    :func:`_maybe_clear_expected_red` right above it, but belt-and-braces
    here too since this reaches out to two different externals (GitHub's
    Contents API and the portal itself).

    #3068: a resolvable driver whose mock glob isn't browser-viewable (or no
    resolvable driver at all) is a VISIBLE ``design_round_push_skipped``
    event, not a silent no-op and never a success — a design round that
    reaches a customer with no viewable mock is exactly the failure this
    issue named.
    """
    if entry.assignment_type != "mock-author":
        return None
    portal_cfg = getattr(config, "portal", None)
    if portal_cfg is None or not portal_cfg.enabled:
        return None

    # #1467-style optional probe: `get_issue` isn't part of the GhOps
    # Protocol proper (most stubs in tests never need it), so a stub that
    # doesn't implement it degrades to "nothing to do" rather than an
    # AttributeError — mirrors `branch_has_merge_commit`'s optional-probe
    # pattern used for the rebase→squash fallback above.
    get_issue = getattr(gh_ops, "get_issue", None)
    if get_issue is None:
        return None
    try:
        issue_data = get_issue(entry.repo_github, entry.issue_number)
    except Exception as e:  # noqa: BLE001 — best-effort, see docstring
        return MergeEvent(
            entry, "design_round_push_failed",
            f"could not fetch tracking issue #{entry.issue_number}: {e}",
        )
    milestone = (issue_data or {}).get("milestone") or {}
    milestone_number = milestone.get("number")
    if milestone_number is None:
        # A "mock-author" entry not scoped to a milestone at all (shouldn't
        # happen via `coord acceptance mock`, which always resolves one —
        # but this hook must survive a hand-dispatched entry that skips it).
        return None

    from coord import portal_store  # noqa: PLC0415

    link = portal_store.get_milestone_link(
        repo_name=entry.repo_name, milestone_number=milestone_number
    )
    if link is None:
        # PDR-1: no `coord portal link` recorded for this milestone yet —
        # the whole point of the fail-open posture (see docstring above).
        return None

    from coord.mock_author import (  # noqa: PLC0415
        collect_mock_bundle_files,
        resolve_viewable_mock_glob,
    )
    from coord.portal_bridge import PortalBridgeError, client_from_config  # noqa: PLC0415
    from coord.portal_sync import PortalSyncError, push_design_round_bundle  # noqa: PLC0415

    client = client_from_config(portal_cfg)
    if client is None:
        return None

    # #3068: consult the repo's OWN acceptance-driver mock glob rather than
    # assuming `*.html`. `resolve_viewable_mock_glob` is the single shared
    # answer to "is this repo's mock browser-viewable, and which glob
    # collects it" — `coord portal publish-mocks` asks the same helper, so
    # the on-demand and merge-triggered paths cannot disagree. A repo whose
    # mocks aren't viewable surfaces as a VISIBLE skip, never as a success:
    # a design round with no viewable mock is not a design round a customer
    # should ever see.
    mock_glob, skip_reason = resolve_viewable_mock_glob(
        getattr(config, "acceptance", None), entry.repo_name
    )
    if mock_glob is None:
        return MergeEvent(
            entry, "design_round_push_skipped",
            f"{skip_reason} — a design round needs a viewable mock, so "
            f"nothing was pushed for ms-{milestone_number}",
        )

    try:
        files = collect_mock_bundle_files(
            entry.repo_github, milestone_number, entry.target_branch, mock_glob
        )
    except Exception as e:  # noqa: BLE001 — best-effort, see docstring
        return MergeEvent(
            entry, "design_round_push_failed",
            f"could not collect mock bundle: {e}",
        )
    if not files:
        return MergeEvent(
            entry, "design_round_push_skipped",
            f"no rendered mock bundle found on {entry.target_branch} for "
            f"ms-{milestone_number} — nothing to push",
        )

    try:
        bundle_key, row = push_design_round_bundle(
            client,
            link.submission_id,
            files,
            milestone_title=milestone.get("title") or f"ms-{milestone_number}",
            tracking_issue_title=issue_data.get("title") or "",
            tracking_issue_body=issue_data.get("body") or "",
            # #2903: the same Config this hook already holds, so the draft
            # gate's policy read does not re-resolve coordinator.yml from
            # disk and cannot disagree with the config this process was
            # started with (e.g. a `--config` override).
            config=config,
        )
    except PortalBridgeError as e:
        return MergeEvent(entry, "design_round_push_failed", f"bundle upload failed: {e}")
    except PortalSyncError as e:
        return MergeEvent(entry, "design_round_push_failed", f"enqueue failed: {e}")

    if row.state == portal_store.STATE_DRAFT:
        # #2903: it is NOT queued — it is waiting for an operator, and an
        # event that says "queued" would have somebody waiting for an email
        # that is sitting behind a gate only they can open.
        return MergeEvent(
            entry, "design_round_drafted",
            f"design round for portal submission {link.submission_id} is "
            f"awaiting operator approval (seq={row.seq}, "
            f"bundle_key={bundle_key}) — `coord portal drafts`",
        )
    return MergeEvent(
        entry, "design_round_queued",
        f"queued design round for portal submission {link.submission_id} "
        f"(seq={row.seq}, bundle_key={bundle_key})",
    )


def _maybe_push_status(
    entry: QueuedMerge, config, gh_ops: GhOps, board,
) -> "MergeEvent | None":
    """#2588: right after a `type="work"` PR closes its issue, fold every
    issue under that issue's milestone into one customer status and push it
    if it changed.

    The pattern this issue names explicitly: `_maybe_push_design_round`
    right above (PDR-3, #2508) is the merge-queue's one existing automatic
    portal caller, and #2588 asks for the same shape applied to status. Same
    optional-probe use of `gh_ops.get_issue` (not part of the `GhOps`
    Protocol proper — most stubs never need it), same fail-open posture: no
    portal config, no milestone on the merged issue, or no `coord portal
    link` on file for it are all silently correct no-ops — an operator
    hasn't linked this milestone yet, which is the common case and stays
    common for a while (:func:`coord.portal_sync.fold_status_for_milestone`'s
    own docstring). Only a genuine read/enqueue failure becomes a
    `status_push_failed` event, and even that never undoes the merge that
    already happened.

    This is the immediate half of the fold — responsive the moment the last
    issue in a submission closes. The daemon's periodic portal-sync tick
    (`coord.portal_sync.sync_submission_statuses`, run from
    `coord.serve_app._portal_sync_tick`) is the self-healing half: it also
    catches "work started" (no merge involved to hook here) and anything
    this hook missed (the daemon was down, the portal was unreachable).

    #3096 — **the two halves must fold the same link universe.** This hook
    used to resolve only the merged issue's MILESTONE, so a milestone-less
    issue with a `coord portal link --issue` on it (#2665) was visible to the
    tick and invisible here; the two callers saw different sets of links and
    could reach different answers for the same submission. It now falls back
    to the issue-scoped fold when the merged issue carries no milestone,
    which is the same either/or `sync_submission_statuses` branches on. The
    "which link wins when several name one submission" half of that
    reconciliation lives one level down, in
    `coord.portal_sync.authoritative_link`, so both callers inherit it rather
    than each implementing it.
    """
    if entry.assignment_type not in CLOSES_ISSUE_TYPES:
        return None
    portal_cfg = getattr(config, "portal", None)
    if portal_cfg is None or not portal_cfg.enabled:
        return None

    get_issue = getattr(gh_ops, "get_issue", None)
    if get_issue is None:
        return None
    try:
        issue_data = get_issue(entry.repo_github, entry.issue_number)
    except Exception as e:  # noqa: BLE001 — best-effort, see docstring
        return MergeEvent(
            entry, "status_push_failed",
            f"could not fetch issue #{entry.issue_number}: {e}",
        )
    milestone = (issue_data or {}).get("milestone") or {}
    milestone_number = milestone.get("number")

    from coord.portal_sync import (  # noqa: PLC0415
        fold_status_for_issue,
        fold_status_for_milestone,
    )

    if milestone_number is not None:
        result = fold_status_for_milestone(
            config, entry.repo_name, milestone_number, board=board,
        )
    else:
        result = fold_status_for_issue(
            config, entry.repo_name, entry.issue_number, board=board,
        )
    if result.row is not None:
        return MergeEvent(
            entry, "status_queued",
            f"queued status {result.status!r} for portal submission "
            f"{result.submission_id} (seq={result.row.seq})",
        )
    if result.failed:
        return MergeEvent(entry, "status_push_failed", result.reason)
    return None


# ── Verification note (#2109) ───────────────────────────────────────────────
#
# Today the richest, only POST-fix account of a merged change lives solely in
# the worker's own commit message — reachable only via `git show`, not from
# the issue, the PR, or the TUI (see #2109's own issue body for the vimcode
# evidence). This posts a `<!-- coord:event=verification -->` comment on the
# issue the instant a merge lands, assembled entirely from facts the
# coordinator already holds (board state, the diff) — never worker-authored
# prose, which would just reintroduce self-reporting.


def _latest_review_assignment_for_entry(
    entry: "QueuedMerge", board,
) -> Assignment | None:
    """The most-recently-dispatched verdict-bearing review :class:`Assignment`
    covering *entry*'s work chain — the same walk :func:`_latest_review_verdict`
    does (via :func:`_review_covers_chain`, #4269), returning the Assignment
    itself (not just its verdict string) so a caller can also read its
    ``machine_name``.
    """
    if board is None:
        return None
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    branch_work_ids = _chain_work_ids(entry, pool)
    if not branch_work_ids:
        return None
    reviews = [
        a for a in pool
        if getattr(a, "type", None) == "review"
        and _review_covers_chain(a, branch_work_ids)
        and getattr(a, "review_verdict", None) is not None
    ]
    if not reviews:
        return None
    return max(reviews, key=lambda a: getattr(a, "dispatched_at", None) or 0.0)


def _latest_smoke_assignment_for_entry(
    entry: "QueuedMerge", board,
) -> Assignment | None:
    """The most-recently-dispatched Test-stage (``type="smoke"``) child
    :class:`Assignment` for the work assignment behind *entry*.

    ``Assignment.test_state`` (the verdict) lives on the WORK row; the
    machine that actually produced it lives on this child row — mirrors
    :func:`_latest_review_assignment_for_entry`'s split for the same reason.
    """
    if board is None:
        return None
    work = _work_assignment_for_entry(entry, board)
    if work is None:
        return None
    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    smokes = [
        a for a in pool
        if getattr(a, "type", None) == "smoke"
        and getattr(a, "review_of_assignment_id", None) == getattr(work, "assignment_id", None)
    ]
    if not smokes:
        return None
    return max(smokes, key=lambda a: getattr(a, "dispatched_at", None) or 0.0)


def _changed_test_files(
    entry: "QueuedMerge", gh_ops: "GhOps", *, touched: list[str] | None = None,
) -> list[str]:
    """Test files touched by the branch that just merged, derived straight
    from the diff (``gh_ops.get_compare_files``) — never from worker prose.

    Heuristic file-PATH match only (no AST / ``#[test]`` parse): any
    touched path under a ``test(s)/`` directory, or matching the common
    ``test_*`` / ``*_test.*`` / ``*.test.*`` / ``*_spec.*`` / ``*.spec.*``
    naming conventions. Best-effort — a lookup failure (or a stub ``GhOps``
    that doesn't support ``get_compare_files`` returning falsy) yields an
    empty list, never raises.

    *touched*, when supplied, is an already-fetched ``get_compare_files``
    result for this exact ``(target_branch, branch)`` pair — passed in by
    ``_build_verification_comment`` so the two callers don't make the same
    ``gh api compare`` round trip twice per merge (#2109 review, #2096: one
    question, one answer). ``None`` (the default) fetches it here, unchanged
    from this function's original standalone behaviour.
    """
    if touched is None:
        try:
            touched = gh_ops.get_compare_files(
                entry.repo_github, entry.target_branch, entry.branch,
            )
        except Exception:  # noqa: BLE001 — best-effort, see docstring
            touched = None
    if not touched:
        return []
    out = []
    for path in touched:
        lower = f"/{path.lower()}"
        base = lower.rsplit("/", 1)[-1]
        if (
            "/test/" in lower or "/tests/" in lower
            or base.startswith("test_") or "_test." in base
            or ".test." in base or "_spec." in base or ".spec." in base
        ):
            out.append(path)
    return out


def _matched_smoke_capabilities(touched_files: list[str], config) -> list[str]:
    """Which ``smoke_tests.capability_rules`` capabilities *touched_files*
    matches — via :func:`coord.smoke.match_rules`, the SAME matcher
    Test-stage routing itself uses, so the #2109 harness-limits caveat below
    can never silently disagree with what actually got routed (#2096, one
    question one answer). Returns ``[]`` when *config* is ``None`` or
    declares no capability rules.
    """
    from coord.smoke import match_rules  # noqa: PLC0415

    smoke_cfg = getattr(config, "smoke_tests", None) if config is not None else None
    rules = getattr(smoke_cfg, "capability_rules", None) or []
    return match_rules(touched_files, rules)


def _build_verification_comment(
    entry: "QueuedMerge", board, gh_ops: "GhOps", config,
) -> str:
    """Assemble the #2109 merge-time verification note for *entry* — every
    field a fact already on the board or in the diff, never worker prose.
    """
    from coord.comments import extract_repro_section, format_verification, harness_limits_caveat  # noqa: PLC0415

    try:
        touched = gh_ops.get_compare_files(
            entry.repo_github, entry.target_branch, entry.branch,
        ) or []
    except Exception:  # noqa: BLE001 — best-effort
        touched = []

    # #2109 review: `entry.target_branch_head_sha` is captured BEFORE the
    # merge (at the gating/staleness check, so `has_smoke_verdict` can tell
    # whether the target moved since the test verdict was recorded) — it is
    # by construction the PARENT commit, never the commit this merge just
    # produced. Reusing it here would silently mislabel the verification
    # note's headline "Merge commit" field with a stale pre-merge SHA (and,
    # in a batch sharing one target branch, the same stale SHA across every
    # entry in the group). This function is only ever called from
    # `_maybe_post_verification`, strictly after `gh_ops.merge_pr(...)` has
    # already succeeded, so a fresh fetch here is a genuinely different
    # question from the pre-merge one above — not a redundant repeat of it —
    # and is the only way to report the SHA the merge actually produced.
    try:
        merge_sha = gh_ops.get_branch_sha(entry.repo_github, entry.target_branch)
    except Exception:  # noqa: BLE001 — best-effort
        merge_sha = None

    test_files = _changed_test_files(entry, gh_ops, touched=touched)

    work = _work_assignment_for_entry(entry, board)
    test_verdict = getattr(work, "test_state", None) if work is not None else None
    smoke = _latest_smoke_assignment_for_entry(entry, board)
    test_machine = getattr(smoke, "machine_name", None) if smoke is not None else None

    review = _latest_review_assignment_for_entry(entry, board)
    review_verdict = getattr(review, "review_verdict", None) if review is not None else None
    review_machine = getattr(review, "machine_name", None) if review is not None else None

    caveat = harness_limits_caveat(_matched_smoke_capabilities(touched, config))

    get_issue = getattr(gh_ops, "get_issue", None)
    repro: str | None = None
    if get_issue is not None:
        try:
            issue_data = get_issue(entry.repo_github, entry.issue_number) or {}
            repro = extract_repro_section(issue_data.get("body"))
        except Exception:  # noqa: BLE001 — best-effort
            repro = None

    return format_verification(
        assignment_id=entry.assignment_id,
        repo_name=entry.repo_name,
        issue_number=entry.issue_number,
        branch=entry.branch,
        merge_sha=merge_sha,
        pr_number=entry.pr_number,
        test_files=test_files,
        test_verdict=test_verdict,
        test_machine=test_machine,
        review_verdict=review_verdict,
        review_machine=review_machine,
        harness_caveat=caveat,
        repro=repro,
    )


def _maybe_post_verification(
    entry: "QueuedMerge", board, gh_ops: "GhOps", config,
) -> "MergeEvent | None":
    """Post (or update in place) the #2109 verification note on *entry*'s
    issue, right after a successful merge.

    Scoped to ``CLOSES_ISSUE_TYPES`` entries — the same scope the close/
    comment decision just above already uses, since a ``mock-author``/
    ``test-author`` row has no single "did this fix the bug" question for a
    verification note to answer. Best-effort, same posture as every other
    post-merge hook in this block (:func:`_maybe_clear_expected_red`,
    :func:`_maybe_push_design_round`, :func:`_maybe_push_status`): a failure
    here is reported as an event and never undoes the merge that already
    happened.
    """
    if entry.assignment_type not in CLOSES_ISSUE_TYPES:
        return None
    try:
        body = _build_verification_comment(entry, board, gh_ops, config)
    except Exception as e:  # noqa: BLE001 — best-effort, see docstring
        return MergeEvent(entry, "verification_note_failed", str(e))
    try:
        upsert_issue_comment(
            entry.repo_name, entry.issue_number, body, repo_github=entry.repo_github,
        )
    except Exception as e:  # noqa: BLE001 — best-effort, see docstring
        return MergeEvent(entry, "verification_note_failed", str(e))
    return MergeEvent(
        entry, "verification_note_posted", f"posted/updated on issue #{entry.issue_number}",
    )


def _issue_resolution_remainder_text(issue_resolution: IssueResolution) -> str:
    """The "What remains:" text for *issue_resolution* (#3502), or "" when
    it's "resolved" (nothing to report).

    Falls back to a generic sentence when `issue_resolution.reason` is
    blank (:func:`coord.models.is_blank_issue_resolution_reason`) rather
    than printing a dangling fragment (#3915). In production every
    `IssueResolution` reaching this function was built by
    :func:`coord.models.parse_issue_resolution`, which already normalises
    a punctuation-only reason down to `""` before this ever runs — so the
    fallback branch is exercised directly in tests via a hand-built
    `IssueResolution` (#3928), not indirectly through a marker string.
    """
    if issue_resolution.value == "resolved":
        return ""
    if not is_blank_issue_resolution_reason(issue_resolution.reason):
        return issue_resolution.reason
    return (
        "the worker/reviewer marked this PR as not fully "
        "resolving the issue — see the PR for details."
    )


def _finalize_merged_entry(
    entry: QueuedMerge,
    gh_ops: "GhOps",
    board,
    config,
    *,
    issue_resolution: IssueResolution,
    issue_close_block_reason: str | None,
) -> list[MergeEvent]:
    """Run every post-merge bookkeeping step a landed merge owes.

    Shared by `process()`'s own merge-success path and #3836's direct-merge
    takeover for an inert base-move skew, so both routes leave the same
    invariant true: issue #N ends up either CLOSED or OPEN with a
    human-visible comment explaining why — never silently stuck with
    nothing but a `MergeEvent` buried in the queue DB. Callers must have
    already set `entry.state = MERGED` / `entry.error = None` and merged
    the PR; this only handles what comes after.

    #3886: also releases *entry*'s own per-repo merge-gate reservation (if
    any) — a cheap, harmless no-op via `release_merge_reservation`'s
    holder-key check for the common case where *entry* was never the
    holder. Living HERE, once, is the whole point of this helper: every
    caller that lands a real merge gets the release for free, with no
    chance of a future call site forgetting it and holding the reservation
    for the rest of its TTL after a real landing.

    *issue_resolution* / *issue_close_block_reason* are the SAME verdict
    the caller's own gate chain already computed for this entry this tick
    (`process()`'s per-entry loop, or the conflict event it raised) — never
    recomputed here, so the close-or-not decision can never disagree with
    what a PR-body closing-keyword lint already decided elsewhere.
    """
    # Deferred: `coord.drive_queue` imports this module at load time, so a
    # module-level import here would be circular.
    from coord.drive_queue import entry_key  # noqa: PLC0415

    events: list[MergeEvent] = []
    # #3886: release the moment the merge is confirmed landed, before any of
    # the best-effort hooks below (which may raise/take a while) — a
    # sibling waiting on this reservation should see it clear as soon as
    # possible, not only once every bookkeeping step below has run.
    # Best-effort, same posture as every other call in this function: the
    # merge already happened, so a reservation-release failure (including a
    # thin-client read guard) must never be mistaken for the merge itself
    # failing.
    try:
        release_merge_reservation(
            entry.repo_name, entry_key(entry.repo_name, entry.issue_number),
        )
    except Exception:  # noqa: BLE001 — never fail a merge on this
        pass
    try:
        dismiss_drive_escalation(entry.repo_name, entry.issue_number)
    except Exception:  # noqa: BLE001 — never fail a merge on this
        pass
    # #1213: audit any gate bypassed by a per-issue label override BEFORE
    # announcing the merge, so the "merged" event message already carries
    # the bypass note — a bypass is never silent.
    _record_gate_bypass_audit(entry, config)
    bypass_note = _bypass_note(entry, config)
    # Deterministically close the linked issue. Even for a CLOSES_ISSUE_TYPES
    # entry the close can be vetoed (#3502) — by the worker's/reviewer's own
    # `ISSUE_RESOLUTION:` judgment, by open sub-issues (#1196), or by the
    # epic/tracking label (#1318).
    if entry.assignment_type in CLOSES_ISSUE_TYPES and issue_close_block_reason is None:
        try:
            gh_ops.close_issue(entry.repo_github, entry.issue_number)
        except Exception as e:  # noqa: BLE001 — never fail a merge on close
            comment_body = (
                f"Merged PR #{entry.pr_number}, but closing issue "
                f"#{entry.issue_number} failed: {e}\n\nThis issue "
                "is left OPEN — close it manually once the "
                "underlying problem is resolved."
            )
            try:
                comment_on_issue(
                    entry.repo_name, entry.issue_number, comment_body,
                    repo_github=entry.repo_github,
                )
                comment_note = ""
            except Exception as ce:  # noqa: BLE001 — never fail a merge on a comment
                comment_note = f" (warning: could not post comment: {ce})"
            events.append(MergeEvent(
                entry, "merged_partial",
                f"merged PR #{entry.pr_number} (warning: could not "
                f"close issue #{entry.issue_number}: {e}){bypass_note}"
                f"{comment_note}",
            ))
        else:
            # `close_issue()` returning without raising only proves the
            # close REQUEST was issued, not that the issue actually ended
            # up closed on GitHub — read it back before claiming "merged"
            # (#2096).
            try:
                _post_close_state = gh_ops.get_issue_state(
                    entry.repo_github, entry.issue_number
                )
            except Exception:  # noqa: BLE001 — see comment above
                _post_close_state = None
            if _post_close_state == "closed":
                events.append(MergeEvent(
                    entry, "merged",
                    f"merged PR #{entry.pr_number}; closed issue "
                    f"#{entry.issue_number}{bypass_note}",
                ))
            elif _post_close_state == "open":
                comment_body = (
                    f"Merged PR #{entry.pr_number}, and "
                    f"requested closing issue "
                    f"#{entry.issue_number}, but it still "
                    "shows OPEN on GitHub.\n\nThis issue is "
                    "left OPEN — close it manually once "
                    "confirmed resolved."
                )
                try:
                    comment_on_issue(
                        entry.repo_name, entry.issue_number,
                        comment_body,
                        repo_github=entry.repo_github,
                    )
                    comment_note = ""
                except Exception as ce:  # noqa: BLE001 — never fail a merge on a comment
                    comment_note = (
                        f" (warning: could not post comment: {ce})"
                    )
                events.append(MergeEvent(
                    entry, "merged_partial",
                    f"merged PR #{entry.pr_number} (warning: "
                    f"requested closing issue "
                    f"#{entry.issue_number} but it still "
                    f"reads OPEN){bypass_note}{comment_note}",
                ))
            else:
                events.append(MergeEvent(
                    entry, "merged_close_unconfirmed",
                    f"merged PR #{entry.pr_number}; requested "
                    f"closing issue #{entry.issue_number}, but "
                    "could not confirm it actually closed"
                    f"{bypass_note}",
                ))
    elif entry.assignment_type in CLOSES_ISSUE_TYPES:
        # Blocked — never close it, and ALWAYS tell anyone watching the
        # issue (not just the queue DB) why, regardless of which of the
        # three reasons fired.
        remainder = _issue_resolution_remainder_text(issue_resolution)
        comment_body = (
            f"Merged PR #{entry.pr_number}, but issue "
            f"#{entry.issue_number} {issue_close_block_reason} "
            "— this issue is intentionally left OPEN."
        )
        if remainder:
            comment_body += f"\n\nWhat remains: {remainder}"
        try:
            comment_on_issue(
                entry.repo_name, entry.issue_number, comment_body,
                repo_github=entry.repo_github,
            )
            comment_note = ""
        except Exception as e:  # noqa: BLE001 — never fail a merge on a comment
            comment_note = f" (warning: could not post remainder comment: {e})"
        events.append(MergeEvent(
            entry, "merged_partial",
            f"merged PR #{entry.pr_number}; issue #{entry.issue_number} "
            f"left open ({issue_close_block_reason}"
            f"{f': {remainder}' if remainder else ''})"
            f"{bypass_note}{comment_note}",
        ))
    else:
        events.append(MergeEvent(
            entry, "merged",
            f"merged PR #{entry.pr_number}; issue #{entry.issue_number} "
            f"left open (assignment type {entry.assignment_type!r} "
            f"does not close its tracking issue, #1077){bypass_note}",
        ))
    # #2164: the fix just landed on the default branch — the ordering event
    # `expected_red` clearing must wait for. Best effort, never blocks or
    # fails the merge itself.
    try:
        clear_event = _maybe_clear_expected_red(entry, board, gh_ops, config)
    except Exception as e:  # noqa: BLE001 — bookkeeping, never undoes a real merge
        clear_event = MergeEvent(entry, "expected_red_clear_failed", str(e))
    if clear_event is not None:
        events.append(clear_event)
    # PDR-3 (#2508): a merged Gate-A (`type="mock-author"`) branch
    # auto-pushes a design round to the portal, if (and only if) its
    # milestone has a portal link on file. Best effort, same as the
    # expected_red clear above.
    try:
        design_round_event = _maybe_push_design_round(entry, config, gh_ops)
    except Exception as e:  # noqa: BLE001 — bookkeeping, never undoes a real merge
        design_round_event = MergeEvent(entry, "design_round_push_failed", str(e))
    if design_round_event is not None:
        events.append(design_round_event)
    # #2588: the same auto-push pattern as the design round just above,
    # applied to status — a merged `type="work"` PR that closed its issue
    # may have just finished (or started) its submission; fold every linked
    # issue and push if changed. Best effort, same posture.
    try:
        status_event = _maybe_push_status(entry, config, gh_ops, board)
    except Exception as e:  # noqa: BLE001 — bookkeeping, never undoes a real merge
        status_event = MergeEvent(entry, "status_push_failed", str(e))
    if status_event is not None:
        events.append(status_event)
    # #2109: the verification note — same best-effort posture as every
    # hook above, posted last so it can read the freshest board/diff state
    # this merge produced.
    try:
        verification_event = _maybe_post_verification(entry, board, gh_ops, config)
    except Exception as e:  # noqa: BLE001 — bookkeeping, never undoes a real merge
        verification_event = MergeEvent(entry, "verification_note_failed", str(e))
    if verification_event is not None:
        events.append(verification_event)
    return events


def process(
    items: list[QueuedMerge],
    gh_ops: GhOps,
    *,
    method: str = "rebase",
    dry_run: bool = False,
    presorted: bool = False,
    ci_store: CiStore | None = None,
    force_merge: bool = False,
    config=None,
    board=None,
    skip_review: bool = False,
    skip_smoke: bool = False,
    skip_uat: bool = False,
) -> list[MergeEvent]:
    """Open PRs, size them, then merge each pending item.

    Items are grouped by (repo_github, target_branch); a **merge conflict**
    parks the conflicting entry (``CONFLICT`` state; the caller in
    ``cli.py`` promotes it to ``HUMAN_REQUIRED``) and **continues** with
    the remaining siblings in that group — each entry's ``gh pr merge`` is
    independent, so a failed merge does not dirty the target branch for
    siblings (#735).  Within a group, items are merged in input order —
    call `sequence(group)` first if you want size-based ordering.
    Set `presorted=True` to make that explicit at call sites.

    When ``ci_store`` is provided and available, each PR is checked against
    its CI status before merge.  A failed check produces a ``checks_failed``
    event; a still-running check produces ``checks_pending``; a PR whose CI
    was expected to run but reported zero checks at all — a distinct case
    from either, see #1904 — produces ``checks_absent``.  In all three cases
    the entry is **skipped** (``continue``) rather than halting the group, so
    a ready sibling can still merge.  ``force_merge=True`` skips this gate.

    #253/#821: When *config* says review is required (``reviews.enabled`` and
    ``"review"`` in ``pipeline.default_gates``) the gate **fails closed**: if
    *board* is ``None`` the approval cannot be confirmed so the entry is
    blocked (``review_required`` event, skip — never merge).  When *config*
    is ``None`` the gate is not applicable (no review policy → no block).
    ``skip_review=True`` bypasses the gate for explicit local-only overrides.
    The daemon ``/merge`` endpoint always passes ``skip_review=False`` and
    ignores any ``skip_review`` flag from the client (#821).

    #465/#821: Same fail-closed semantics for the smoke gate: when *config*
    says ``"test"`` is in ``pipeline.default_gates`` but *board* is ``None``,
    the verdict cannot be confirmed → block (``smoke_required`` event).
    ``skip_smoke=True`` bypasses the gate.

    Dry-run applies the review and smoke gates, and — #1624 — resolves each
    entry's real PR via ``find_pr_for_branch`` (the same lookup ``create_pr``
    does internally) and applies the CI gate against it too, so output
    reflects what a real run would do. CI genuinely cannot be checked for an
    entry with no PR yet (nothing exists to query); that case is reported as
    an explicit ``gate: unknown (no PR yet)`` note rather than silently
    treated as passing.

    #1318: before each merge, both the PR body (#1196) and every commit
    message on the branch are scanned for a GitHub closing keyword
    (``Closes``/``Fixes``/``Resolves #N``) targeting an epic-labelled issue
    — free-text prose in a commit message (even a quote explaining the bug)
    is enough for GitHub's own scanner to auto-close it once the commit
    lands on the base branch, and no PR-body edit can undo that. A body hit
    is downgraded to ``Refs #N`` in place, same as #1196. A commit-message
    hit can't be rewritten here (no local git checkout in this ``gh``-only
    wire layer) so it **blocks** the merge (``epic_closing_keyword_in_commit``
    event) unless ``force_merge=True``, in which case the merge proceeds but
    an ``epic_closing_keyword_in_commit_forced`` warning event is still
    emitted — the override is never silent.

    #3522: the identical commit-message shape for THIS entry's own issue
    (``issue_resolution_closing_keyword_in_commit`` — a `partial`/
    `investigation` ``ISSUE_RESOLUTION:`` verdict contradicted by its own
    commit message) is, unlike the epic case above, actually remedied: the
    moment the refusal fires, *board* and *config* permitting, this
    dispatches a message-only reword-commit worker
    (:func:`coord.conflict_fix.dispatch_conflict_fix` with
    ``reword_commit=True``) so a future `coord merge` attempt can clear the
    refusal without an operator force-push. The merge itself still refuses
    THIS attempt either way — the dispatch is fire-and-forget, never
    awaited inline.

    Mutates `items` in place; the caller saves the queue after.
    """
    # Deferred: `coord.drive_queue` imports this module at load time, so a
    # module-level import here would be circular.
    from coord.drive_queue import entry_key  # noqa: PLC0415

    events: list[MergeEvent] = []
    ci: CiStore = ci_store if ci_store is not None else NoOpCi()

    groups: dict[tuple[str, str], list[QueuedMerge]] = {}
    for entry in items:
        if entry.state != PENDING:
            continue
        groups.setdefault((entry.repo_github, entry.target_branch), []).append(entry)

    _unset = object()
    # #3886: a per-repo snapshot of `get_merge_reservation`, taken the FIRST
    # time this call encounters that repo (tracked via plain `not in`
    # membership below, so a repo with genuinely no reservation caches
    # `None` too, rather than re-querying the DB for every one of its
    # entries in a large group) and reused for every entry after — never
    # re-read live per entry. A live re-read would let the holder's OWN
    # successful merge (which releases its reservation immediately below)
    # un-defer a sibling sequenced right after it in this exact same
    # `ordered` loop, inside this exact same call — exactly the shape the
    # acceptance bar for #3886 rules out ("process() skips a mergeable
    # sibling B … and merges A. After A merges … B merges on the next
    # pass" — next PASS, i.e. the next call to `process()`, not later in
    # this one).
    _reservation_snapshot: dict[str, dict | None] = {}

    for group in groups.values():
        # #1479-review: every entry in a group shares the same target_branch
        # (that's the grouping key), so target_branch_head_sha is the same
        # value for all of them — fetch it once per group instead of once
        # per entry to avoid N redundant `gh api` calls for an N-entry group.
        _group_target_branch_head_sha: str | None | object = _unset

        if dry_run:
            # #1624: resolve each entry's real PR the same way the non-dry
            # path does (`create_pr` internally calls `find_pr_for_branch`
            # before ever calling `gh pr create`) instead of unconditionally
            # announcing "would open PR". A branch can already have an open
            # PR — from an earlier real attempt that opened one and then
            # stalled on a gate, or created out-of-band — and the CI gate
            # below needs a real PR number to evaluate against; without this,
            # the gate was silently skipped and the entry reported mergeable
            # even with failing checks (#1624). `find_pr_for_branch` is
            # optional on GhOps (older test stubs predate #1624): a missing
            # probe or a lookup failure leaves the PR unresolved, same
            # fail-closed contract as `branch_has_merge_commit` (#1467).
            _find_pr = getattr(gh_ops, "find_pr_for_branch", None)
            for entry in group:
                if entry.pr_number is not None:
                    events.append(MergeEvent(
                        entry, "opened",
                        f"PR #{entry.pr_number} (existed) for {entry.branch}",
                    ))
                    continue
                existing = None
                if _find_pr is not None:
                    try:
                        existing = _find_pr(entry.repo_github, entry.branch)
                    except Exception:  # noqa: BLE001
                        existing = None
                if existing is not None:
                    entry.pr_number = existing.get("number")
                    entry.pr_url = existing.get("url")
                    events.append(MergeEvent(
                        entry, "opened",
                        f"PR #{entry.pr_number} (existed) for {entry.branch}",
                    ))
                    continue
                # #2143: mirror the real path's already-merged check so a
                # dry-run preview never claims "would open PR" for a branch
                # another driver already merged — `find_pr_for_branch` above
                # only ever looks at OPEN PRs, so a merged-and-closed PR is
                # otherwise indistinguishable here from "never opened".
                _pr_is_merged = getattr(gh_ops, "pr_is_merged", None)
                already_merged = False
                if _pr_is_merged is not None:
                    try:
                        already_merged = _pr_is_merged(
                            entry.repo_github, entry.branch
                        )
                    except Exception:  # noqa: BLE001 — fail open, same
                        # contract as the real path's check.
                        already_merged = False
                if already_merged:
                    events.append(MergeEvent(
                        entry, "already_merged",
                        f"(dry run) {entry.branch} was already merged by "
                        "another merge driver — would skip PR creation "
                        "(#2143)",
                    ))
                else:
                    events.append(MergeEvent(
                        entry, "opened",
                        f"(dry run) would open PR for {entry.branch}",
                    ))
            ordered = group if presorted else sequence(group)
            for entry in ordered:
                # #821: populate branch_head_sha for the commit-bound approval
                # staleness check in has_approved_review.  Only when the board
                # is live (board=None blocks unconditionally; no SHA needed).
                # #4330: routed through `_gh_get_branch_sha` (not a bare
                # `gh_ops.get_branch_sha(...)`) so a CONFIRMED transient or
                # permanent (branch-gone) probe failure is captured onto
                # `branch_head_probe_error` instead of collapsing to the same
                # bare `None` either way — the swallow `live_anchor_entry`'s
                # own #2809/#4330 docstrings already name for the `--only`
                # path, reproduced here for the ordinary tick that persists
                # this entry's anchors in the first place.
                if board is not None and entry.branch_head_sha is None:
                    entry.branch_head_sha, _, _probe_error = _gh_get_branch_sha(
                        gh_ops, entry.repo_github, entry.branch
                    )
                    if _probe_error is not None:
                        entry.branch_head_probe_error = _probe_error
                # #1475/#1479: populate branch_patch_id alongside
                # branch_head_sha so has_approved_review / has_smoke_verdict
                # can carry a verdict forward across a content-identical
                # rebase instead of re-blocking on SHA alone. Only fetch it
                # when review or smoke is actually required for this entry —
                # neither gate consults branch_patch_id otherwise, so
                # skipping here saves a `gh api compare` round trip per entry
                # per process() tick for the common gate-disabled case.
                if (
                    board is not None
                    and entry.branch_patch_id is None
                    and config is not None
                    and (
                        (not skip_review and requires_review(entry, config))
                        or (not skip_smoke and requires_smoke(entry, config))
                    )
                ):
                    entry.branch_patch_id = gh_ops.get_branch_patch_id(
                        entry.repo_github, entry.target_branch, entry.branch
                    )
                # #1479: populate target_branch_head_sha so has_smoke_verdict
                # can detect a merge base that moved since the test verdict
                # was recorded — a condition branch_patch_id can't see, since
                # a rebase replays the identical diff onto a new base without
                # changing it. Only fetched when smoke is actually required,
                # same cost-avoidance as branch_patch_id above.
                if (
                    board is not None
                    and entry.target_branch_head_sha is None
                    and not skip_smoke
                    and config is not None
                    and requires_smoke(entry, config)
                ):
                    if _group_target_branch_head_sha is _unset:
                        _group_target_branch_head_sha = gh_ops.get_branch_sha(
                            entry.repo_github, entry.target_branch
                        )
                    entry.target_branch_head_sha = _group_target_branch_head_sha
                # #4489/#4498: stacked-parent gate preview, ahead of every
                # other gate — a row that branched its Work leg from an
                # in-flight pre-req instead of the base branch (#4497) must
                # never merge before that parent's own PR lands, regardless
                # of what review/smoke would otherwise say.
                _stacked_reason = stacked_parent_block_reason(entry, board, gh_ops)
                if _stacked_reason is not None:
                    events.append(MergeEvent(
                        entry, "stacked_parent_required",
                        f"(dry run) would be blocked: {_stacked_reason} "
                        f"for {entry.branch}",
                    ))
                    continue
                # #292 (Defect 4): apply the review gate in dry-run so output
                # reflects real behaviour.  CI cannot be checked in dry-run
                # (no PR exists yet), so review and smoke gates are evaluated.
                # #821: fail closed — if review is required but board is None
                # (approval cannot be confirmed) block the entry.
                if (
                    not skip_review
                    and config is not None
                    and requires_review(entry, config)
                ):
                    # #2704: a single scan, reused for both the boolean check
                    # and the `unknown_head` reason below — two separate
                    # calls each walk the full board a second time per
                    # blocked entry per tick, adding gh load precisely during
                    # the rate-limited/unreachable condition this reason
                    # exists to report.
                    _review_scan = (
                        None
                        if board is None
                        else scan_approved_reviews(entry, board, gh_ops, config=config)
                    )
                    if board is None or not _review_scan.approved:
                        # Don't report a confirmed refusal ("not approved")
                        # for a branch head this scan couldn't even read —
                        # see `ApprovalScan.unknown_head`.
                        # `unknown_branch_head_reason_for_entry`
                        # distinguishes a CONFIRMED-permanent branch
                        # absence, a live-confirmed closed PR, and a merely
                        # unreachable probe.
                        _why = (
                            "board unavailable to confirm review approval"
                            if board is None
                            else (
                                unknown_branch_head_reason_for_entry(entry, gh_ops)
                                if _review_scan.unknown_head
                                else "review required but not approved"
                            )
                        )
                        events.append(MergeEvent(
                            entry, "review_required",
                            f"(dry run) would be blocked: {_why} for {entry.branch}",
                        ))
                        continue
                    # #4187: an approved scoped chain alone is not enough
                    # once some round in it flagged a blocking finding
                    # OUTSIDE its own delta (or approved without resolving
                    # one it was asked to classify) — merging waits for one
                    # full (non-scoped) review regardless of what the
                    # scoped chain approved.
                    if board is not None:
                        _ood_gate = _out_of_delta_review_gate(
                            entry, board, gh_ops, config=config,
                        )
                        if _ood_gate.pending:
                            events.append(MergeEvent(
                                entry, "full_review_required",
                                f"(dry run) would be blocked: {_ood_gate.reason} "
                                f"for {entry.branch}",
                            ))
                            continue
                # #465/#821: smoke gate in dry-run — same fail-closed logic.
                # #1640: when a verdict exists but failed the #1479 freshness
                # binding, say so (and against which SHA) rather than
                # reporting it as never recorded.
                _smoke = None  # read below for the "merged" preview note (#1847)
                if (
                    not skip_smoke
                    and config is not None
                    and requires_smoke(entry, config)
                ):
                    _smoke = (
                        None
                        if board is None
                        else evaluate_smoke_verdict(entry, board, gh_ops)
                    )
                    if _smoke is None or not _smoke.ok:
                        # #2231: mirror the live path (line ~4689) — before
                        # previewing a block on a stale verdict, check whether
                        # the branch is actually conflicted. A dry run that
                        # skips this reports the misleading "test verdict
                        # stale" headline for an entry a real run (or
                        # `--plan`) would already report/dispatch as
                        # `conflict`, which is precisely the split-brain this
                        # issue exists to fix.
                        _conflict_msg = stale_smoke_conflict_reason(
                            entry, _smoke, gh_ops,
                        )
                        if _conflict_msg is not None:
                            events.append(MergeEvent(
                                entry, "conflict",
                                f"(dry run) {_conflict_msg}",
                            ))
                            continue
                        _why = (
                            "board unavailable to confirm smoke verdict"
                            if _smoke is None
                            else _smoke.message
                        )
                        events.append(MergeEvent(
                            entry, "smoke_required",
                            f"(dry run) would be blocked: {_why} for {entry.branch}",
                        ))
                        continue
                # #2687: UAT gate preview — same check the live path below
                # runs, ordered between review/smoke and CI/merge.
                if (
                    not skip_uat
                    and config is not None
                    and requires_uat(entry, config)
                ):
                    _uat_ok, _uat_message = (
                        (False, "board unavailable to confirm UAT verdict")
                        if board is None
                        else evaluate_uat_verdict(entry, board, config, gh_ops)
                    )
                    if not _uat_ok:
                        events.append(MergeEvent(
                            entry, "uat_required",
                            f"(dry run) would be blocked: {_uat_message} for {entry.branch}",
                        ))
                        continue
                # CI gate (#240) preview, added by #1624: same check the real
                # path runs, evaluated here so a dry run can't claim
                # "would merge" for a PR whose checks are already failing.
                # Only evaluable when a real PR number is known — either
                # persisted from an earlier attempt or just resolved above
                # via `find_pr_for_branch` — since CI is checked per-PR, not
                # per-branch. A brand-new entry with no PR yet genuinely
                # cannot be checked; say so explicitly in the "merged"
                # preview below rather than silently treating "not
                # evaluated" as "would merge" (#1624). `force_merge` skips
                # the gate here exactly as it does in the real path.
                _ci_note = ""
                if not force_merge and ci.is_available:
                    if entry.pr_number is not None:
                        checks = ci.list_checks_for_pr(entry.repo_github, entry.pr_number)
                        # #1904: same explicit "empty checks" handling the
                        # real path applies below — every gate that follows
                        # is a filter over `checks` and passes vacuously on
                        # `[]`, so a PR whose CI never ran must be caught
                        # here, not silently reported as "would merge".
                        if not checks and _ci_expects_checks(
                            ci, entry.repo_github, entry.pr_number
                        ):
                            # #1877: mirror the real path's fall-through —
                            # an empty check list also means "PR conflicts
                            # with its base, GitHub never built a merge ref
                            # to test" and a real run routes that to the
                            # #241 conflict-fix path rather than blocking
                            # on CI. Preview that accurately instead of
                            # either the misleading "CI never ran" (nothing
                            # here is a CI problem) or letting it fall
                            # through to the "would merge" message below
                            # (the merge attempt itself would fail).
                            conflicted = gh_ops.check_pr_mergeable(
                                entry.repo_github, entry.pr_number
                            ) is False
                            if conflicted:
                                events.append(MergeEvent(
                                    entry, "conflict",
                                    f"(dry run) {entry.branch} conflicts "
                                    f"with {entry.target_branch} and "
                                    "reports no checks — a real run would "
                                    "route to the #241 conflict-fix path "
                                    "rather than block on CI (#1877)",
                                ))
                                continue
                            events.append(MergeEvent(
                                entry, "checks_absent",
                                f"(dry run) would be blocked: {CI_ABSENT_PREFIX} "
                                f"no checks reported for {entry.branch} though "
                                "this repo declares CI",
                            ))
                            continue
                        # #3263: same shrinkage guard the live path applies
                        # below — preview-only, never records (the live path
                        # is the sole writer; see `_ci_seen_check_names`'s
                        # docstring).
                        if checks:
                            missing = shrunk_check_names(
                                _ci_seen_check_names(entry), checks
                            )
                            if missing:
                                events.append(MergeEvent(
                                    entry, "checks_pending",
                                    f"(dry run) would be blocked: "
                                    f"{_ci_check_shrinkage_message(missing)}",
                                ))
                                continue
                        failed = failed_checks(checks)
                        if failed:
                            # #1892/#2347: preview-only — never mutates,
                            # never reruns; just shows the same
                            # classification a live attempt would compute so
                            # `--dry-run` doesn't undersell what's actually
                            # blocking. Unreadable (bare fetch failure) is
                            # checked first, mirroring the live path's
                            # ordering — see `_ci_unreadable_reason`.
                            unreadable_reason = _ci_unreadable_reason(failed)
                            # #2380: mirror the real path's straight-to-
                            # conflict routing — see the identical check a
                            # few lines above (#1877) and the live path's own
                            # `_pr_reports_conflicting` branch. Preview-only:
                            # never mutates `entry.state`, same as every
                            # other branch in this dry-run block.
                            if unreadable_reason is not None and _pr_reports_conflicting(
                                gh_ops, entry.repo_github, entry.pr_number
                            ):
                                events.append(MergeEvent(
                                    entry, "conflict",
                                    f"(dry run) {entry.branch} conflicts "
                                    f"with {entry.target_branch} and its CI "
                                    "check-list fetch fails for the same "
                                    "reason — a real run would route to the "
                                    "#241 conflict-fix path rather than park "
                                    "on an unreadable CI retry (#2380)",
                                ))
                                continue
                            infra_reason = None if unreadable_reason else _ci_infra_reason(
                                ci, entry.repo_github, entry.pr_number, failed
                            )
                            summary = ", ".join(
                                f"{c.name} ({c.conclusion})" for c in failed
                            )
                            if unreadable_reason:
                                msg = unreadable_reason
                            elif infra_reason:
                                msg = infra_reason
                            else:
                                # #1986: preview the same staleness
                                # provenance the live path now adds to a
                                # bare `checks failed: ...` — see
                                # `checks_failed_stale_suffix`'s docstring.
                                # Preview-only: never mutates, just shows
                                # what a real attempt would compute.
                                msg = f"checks failed: {summary}"
                                if _ci_checks_are_stale(
                                    failed, gh_ops, entry.repo_github,
                                    entry.target_branch, _smoke,
                                    entry=entry,
                                ):
                                    msg += checks_failed_stale_suffix(
                                        failed, gh_ops, entry.repo_github,
                                        entry.target_branch,
                                    )
                            events.append(MergeEvent(
                                entry, "checks_failed",
                                f"(dry run) would be blocked: {msg}",
                            ))
                            continue
                        pending = in_flight_checks(checks)
                        if pending:
                            # #4070: preview the same checks/jobs desync
                            # classification a live attempt would compute —
                            # same posture as the `failed`/`unreadable_
                            # reason`/`infra_reason` preview just above.
                            stuck_names = _ci_stuck_names(
                                ci, entry.repo_github, entry.pr_number, pending
                            )
                            running_names = [
                                c.name for c in pending if c.name not in stuck_names
                            ]
                            parts = []
                            if running_names:
                                parts.append(
                                    f"checks still running: {', '.join(running_names)}"
                                )
                            if stuck_names:
                                parts.append(
                                    f"{CI_STUCK_PREFIX} {', '.join(sorted(stuck_names))}"
                                )
                            events.append(MergeEvent(
                                entry, "checks_pending",
                                f"(dry run) would be blocked: {', '.join(parts)}",
                            ))
                            continue
                        # #1851: a green CI result can itself be stale —
                        # GitHub re-runs `pull_request` checks on head
                        # `synchronize`, never on base movement, so a check
                        # that started before the base's newest commit
                        # landed never saw it. Named distinctly from
                        # checks_failed/checks_pending above.
                        if checks and _ci_checks_are_stale(
                            checks, gh_ops, entry.repo_github,
                            entry.target_branch, _smoke,
                            entry=entry,
                        ):
                            # #1826: same renderer the live path uses, so a
                            # preview and the merge it previews can never
                            # describe this condition differently.
                            events.append(MergeEvent(
                                entry, "checks_stale",
                                "(dry run) would be blocked: "
                                + ci_stale_reason(
                                    checks, gh_ops, entry.repo_github,
                                    entry.target_branch,
                                )
                                + f" ({entry.branch})",
                            ))
                            continue
                    else:
                        _ci_note = " [gate: unknown (no PR yet) — CI cannot be evaluated]"
                elif force_merge and ci.is_available:
                    # #1826: preview the waiver too — a `--dry-run
                    # --force-merge` that just says "would merge" hides the
                    # single most consequential fact about the merge it is
                    # previewing. Mirrors the live path's
                    # `checks_stale_forced` event; folded into `_ci_note` so
                    # the preview stays one line per entry.
                    _stale_waiver = ci_stale_waiver_message(
                        entry, ci, gh_ops, _smoke
                    )
                    if _stale_waiver:
                        _ci_note = f" [{_stale_waiver}]"
                # #1467-review: preview the rebase→squash fallback in
                # dry-run too. Only reachable when this entry already has a
                # pr_number — from an earlier (non-dry-run) attempt, or just
                # resolved above via `find_pr_for_branch` (#1624) — since the
                # probe needs one to query. A first-time dry-run preview of a
                # brand-new entry still can't foresee the fallback. Same
                # fail-closed contract as the real merge path: an
                # inconclusive probe leaves the previewed method unchanged.
                _preview_method = method
                if method == "rebase" and entry.pr_number is not None:
                    _probe = getattr(gh_ops, "branch_has_merge_commit", None)
                    if _probe is not None:
                        try:
                            _has_merge_commit = _probe(
                                entry.repo_github, entry.pr_number
                            )
                        except Exception:  # noqa: BLE001
                            _has_merge_commit = None
                        if _has_merge_commit is True:
                            _preview_method = "squash"
                            events.append(MergeEvent(
                                entry, "method_fallback",
                                f"(dry run) PR #{entry.pr_number} ({entry.branch}) "
                                "contains a merge commit and cannot be "
                                "rebase-merged — would fall back to --squash "
                                "(#1467)",
                            ))
                # #1847: name *why* a base move didn't stale the smoke
                # verdict, distinctly for each of the three #1479 escape
                # hatches, so `--dry-run`/the TUI don't just say "fresh" —
                # they say fresh *because the base move was inert*, *because
                # the branch was inert*, or *because the two diffs are
                # disjoint*. Absent whenever the base never moved at all
                # (the common, unremarkable case stays quiet).
                _smoke_note = (
                    f" [test verdict fresh: {_smoke.spared_reason}]"
                    if _smoke is not None and _smoke.ok and _smoke.spared_reason
                    else ""
                )
                events.append(MergeEvent(
                    entry, "merged",
                    f"(dry run) would merge {entry.branch} → {entry.target_branch} "
                    f"via --{_preview_method}"
                    f"{_bypass_note(entry, config)}"
                    f"{_ci_note}"
                    f"{_smoke_note}",
                ))
            continue

        # Open PRs first so every entry has a pr_number when we sort & merge.
        for entry in group:
            if entry.pr_number is None:
                # #2143: re-check right here, immediately before the
                # mutating create_pr call — not against whatever snapshot
                # this entry was resolved from — whether another merge
                # driver already merged this exact branch while this run
                # was doing something else (a `--revalidate` CI-settle
                # wait, a composite suite run, simply queueing behind a
                # concurrent merge). `create_pr` internally only ever looks
                # for an OPEN PR (`find_pr_for_branch`), so a branch that
                # was merged (and its PR closed) in the meantime reads as
                # "no PR" and would otherwise get a second, purposeless PR
                # opened against it — the 2026-08-12 incident this closes.
                _pr_is_merged = getattr(gh_ops, "pr_is_merged", None)
                if _pr_is_merged is not None:
                    try:
                        already_merged = _pr_is_merged(
                            entry.repo_github, entry.branch
                        )
                    except Exception:  # noqa: BLE001 — fail open: never
                        # block a legitimate merge on a transient lookup
                        # failure; worst case is the pre-#2143 status quo.
                        already_merged = False
                    if already_merged:
                        entry.state = MERGED
                        entry.error = None
                        events.append(MergeEvent(
                            entry, "already_merged",
                            f"{entry.branch} was already merged by another "
                            "merge driver while this run was in progress — "
                            "skipping duplicate PR creation (#2143)",
                        ))
                        # #3886: this entry landed via a DIFFERENT merge
                        # driver's `process()` call, which already ran its
                        # own `_finalize_merged_entry` (issue close/comment,
                        # etc.) — never repeat that here. Only release a
                        # reservation this exact entry might still hold;
                        # `release_merge_reservation`'s holder-key check
                        # makes this a no-op for every other entry.
                        try:
                            release_merge_reservation(
                                entry.repo_name,
                                entry_key(entry.repo_name, entry.issue_number),
                            )
                        except Exception:  # noqa: BLE001 — never fail a merge on this
                            pass
                        continue
                try:
                    pr = gh_ops.create_pr(
                        entry.repo_github,
                        base=entry.target_branch,
                        head=entry.branch,
                        title=f"#{entry.issue_number}: {entry.issue_title}",
                        body=_briefing_body(entry, board, gh_ops, config=config),
                    )
                except Exception as e:  # noqa: BLE001 — surface gh failure as event
                    # #4330: GitHub's PR-create mutation reports a branch it
                    # cannot resolve at all with its own validation wording
                    # ("Head sha can't be blank", "No commits between ... and
                    # ...", "Head ref must be a branch" — the #4330 incident's
                    # own reproduction) rather than a plain 404 — the branch
                    # is CONFIRMED gone, not merely unreachable. Left PENDING
                    # (the pre-existing behaviour), this entry would retry
                    # `create_pr` — and hit the identical confirmed failure —
                    # every single tick forever. Escalate once instead, with
                    # a reason that says plainly nothing will ever change.
                    if is_confirmed_branch_gone_error(e):
                        entry.state = HUMAN_REQUIRED
                        entry.error = (
                            "stale row, branch gone or has no commits over "
                            f"{entry.target_branch} — {entry.branch} "
                            f"(confirmed via PR create failure): {e}; this "
                            "will never recover on retry — reconcile or "
                            "drop this queue entry"
                        )
                        # #4476: every HUMAN_REQUIRED transition stamps its
                        # own attempt time, so `coord gates` never has to
                        # report "latched time unknown" for this latch.
                        entry.last_attempt = time.time()
                        events.append(MergeEvent(entry, "branch_gone", entry.error))
                        continue
                    events.append(MergeEvent(entry, "error", f"create_pr failed: {e}"))
                    continue
                entry.pr_number = pr.get("number")
                entry.pr_url = pr.get("url")
                events.append(MergeEvent(
                    entry, "opened",
                    f"PR #{entry.pr_number} ({'existed' if pr.get('existed') else 'created'}) for {entry.branch}",
                ))
                # #2191: at the exact moment a test-author slice's PR opens,
                # check whether its writer (`TEST_AUTHOR_SYSTEM_PROMPT`
                # step 4b) actually recorded `expected_red` — the gate half
                # of #2191, since a prompt instruction is not a guarantee.
                # Advisory only (a MergeEvent, never a `continue`/skip): the
                # slice PR still opens and can still be reviewed/merged, it
                # just carries a visible warning an operator (or a future
                # hard gate) can act on.
                if entry.assignment_type == "test-author":
                    for_issue = _test_author_effective_issue_number(entry, board)
                    if for_issue is not None and for_issue != entry.issue_number:
                        from coord.acceptance import (  # noqa: PLC0415
                            missing_expected_red_warning,
                            search_roots_for_repo,
                        )

                        warning = missing_expected_red_warning(
                            entry.repo_github, entry.branch, for_issue, gh_ops=gh_ops,
                            search_roots=search_roots_for_repo(
                                config, entry.repo_name,
                            ),
                        )
                        if warning:
                            events.append(MergeEvent(
                                entry, "expected_red_missing_warning", warning,
                            ))
            if entry.pr_number and entry.size is None:
                entry.size = gh_ops.get_pr_size(entry.repo_github, entry.pr_number)
                events.append(MergeEvent(entry, "sized", f"size={entry.size}"))

        ordered = group if presorted else sequence(group)
        for entry in ordered:
            if entry.pr_number is None:
                continue
            # #821: populate branch_head_sha for the commit-bound approval
            # staleness check in has_approved_review.  Only when the board
            # is live (board=None blocks unconditionally; no SHA needed).
            # #4330: routed through `_gh_get_branch_sha` (not a bare
            # `gh_ops.get_branch_sha(...)`) so a CONFIRMED transient or
            # permanent (branch-gone) probe failure is captured onto
            # `branch_head_probe_error` — persisted onto this entry below —
            # instead of collapsing to the same bare `None` either way. This
            # is the live path whose `entry.error` is what a persisted board
            # row's `merge_reason` actually reads back (#4330's incident: two
            # dead rows read as transient and never cleared because this
            # exact call discarded the real 404 every tick).
            if board is not None and entry.branch_head_sha is None:
                entry.branch_head_sha, _, _probe_error = _gh_get_branch_sha(
                    gh_ops, entry.repo_github, entry.branch
                )
                if _probe_error is not None:
                    entry.branch_head_probe_error = _probe_error
            # #1475/#1479: populate branch_patch_id alongside branch_head_sha
            # so has_approved_review / has_smoke_verdict can carry a verdict
            # forward across a content-identical rebase instead of
            # re-blocking on SHA alone. Only fetch it when review or smoke is
            # actually required for this entry — neither gate consults
            # branch_patch_id otherwise, so skipping here saves a `gh api
            # compare` round trip per entry per process() tick for the
            # common gate-disabled case.
            if (
                board is not None
                and entry.branch_patch_id is None
                and config is not None
                and (
                    (not skip_review and requires_review(entry, config))
                    or (not skip_smoke and requires_smoke(entry, config))
                )
            ):
                entry.branch_patch_id = gh_ops.get_branch_patch_id(
                    entry.repo_github, entry.target_branch, entry.branch
                )
            # #1479: populate target_branch_head_sha so has_smoke_verdict can
            # detect a merge base that moved since the test verdict was
            # recorded — a condition branch_patch_id can't see, since a
            # rebase replays the identical diff onto a new base without
            # changing it. Only fetched when smoke is actually required,
            # same cost-avoidance as branch_patch_id above.
            if (
                board is not None
                and entry.target_branch_head_sha is None
                and not skip_smoke
                and config is not None
                and requires_smoke(entry, config)
            ):
                if _group_target_branch_head_sha is _unset:
                    _group_target_branch_head_sha = gh_ops.get_branch_sha(
                        entry.repo_github, entry.target_branch
                    )
                entry.target_branch_head_sha = _group_target_branch_head_sha
            # Stacked-parent gate (#4489/#4498): refuse to merge ahead of
            # the in-flight pre-req this entry's Work leg branched from
            # instead of the repo's base branch (#4497). Ordered before
            # every other gate — merging early would ship the parent's own
            # commits under this entry's PR, independent of whether review/
            # smoke/uat already passed. No skip flag: it clears itself the
            # moment the parent's own PR merges.
            _stacked_reason = stacked_parent_block_reason(entry, board, gh_ops)
            if _stacked_reason is not None:
                entry.error = _stacked_reason
                events.append(
                    MergeEvent(entry, "stacked_parent_required", _stacked_reason)
                )
                continue  # skip this entry; try the next in the group
            # Review gate (#253/#821): refuse to merge when a review is required
            # by the pipeline policy but no approved review is on the board.
            # --skip-review bypasses for trivial/docs-only merges where the
            # user has consciously decided review isn't needed.
            # #292 (Defect 3): skip this entry and try the next one in the
            # group rather than halting the whole group.  An un-reviewed entry
            # should not prevent a fully-approved sibling from merging.
            # #821: fail closed — when review is required but board is None
            # the approval cannot be confirmed; block rather than silently merge.
            if (
                not skip_review
                and config is not None
                and requires_review(entry, config)
            ):
                # #2704: a single scan, reused for both the boolean check and
                # the `unknown_head` reason below — see the matching dry-run
                # site above for why a second call here is worth avoiding.
                _review_scan = (
                    None
                    if board is None
                    else scan_approved_reviews(entry, board, gh_ops, config=config)
                )
                if board is None or not _review_scan.approved:
                    # Don't report a confirmed refusal ("not approved") for
                    # a branch head this scan couldn't even read — see
                    # `ApprovalScan.unknown_head`.
                    # `unknown_branch_head_reason_for_entry` distinguishes a
                    # CONFIRMED-permanent branch absence, a live-confirmed
                    # closed PR, and a merely unreachable probe — none of
                    # which is "retry once it recovers".
                    msg = (
                        "review required but board unavailable to confirm approval"
                        if board is None
                        else (
                            unknown_branch_head_reason_for_entry(entry, gh_ops)
                            if _review_scan.unknown_head
                            else "review required but not approved"
                        )
                    )
                    entry.error = msg
                    events.append(MergeEvent(entry, "review_required", msg))
                    continue  # #292: skip this entry; try the next in the group
                # #4187: an approved scoped chain alone is not enough once
                # some round in it flagged a blocking finding OUTSIDE its
                # own delta, or approved without resolving one it was asked
                # to classify — see `_out_of_delta_review_gate`'s docstring.
                # Merging waits for one full (non-scoped) review regardless
                # of what the scoped chain itself approved.
                if board is not None:
                    _ood_gate = _out_of_delta_review_gate(
                        entry, board, gh_ops, config=config,
                    )
                    if _ood_gate.pending:
                        # The gate alone never gets the entry unstuck —
                        # auto-dispatch the full review it requires.
                        # Idempotent: `dispatch_full_review_for_out_of_
                        # delta_gate` routes through `dispatch_review`'s own
                        # active-dispatch dedupe and atomic claim (both keyed
                        # on the work leg's assignment_id), so a review
                        # already pending or in flight for this head makes
                        # this a no-op; a new push lands as a new work leg
                        # and re-arms it. The message carries
                        # `OUT_OF_DELTA_FULL_REVIEW_PREFIX` so
                        # `coord.drive`'s own merge-reason classifier can
                        # give this the same self-refreshing, attempt-exempt
                        # retry treatment it gives a CI-pending/merge-gate-
                        # reserved reason.
                        _full_review = dispatch_full_review_for_out_of_delta_gate(
                            entry, board, config,
                        )
                        if _full_review is not None:
                            msg = (
                                f"{OUT_OF_DELTA_FULL_REVIEW_PREFIX}"
                                f"{_ood_gate.reason} — dispatched full "
                                f"review {_full_review.assignment_id} to "
                                "satisfy it"
                            )
                        else:
                            _ood_work = _work_assignment_for_entry(entry, board)
                            _dispatch_reason = getattr(
                                _ood_work, "review_dispatch_reason", None,
                            )
                            _manual_target = (
                                getattr(_ood_work, "assignment_id", None)
                                or entry.assignment_id
                            )
                            msg = (
                                f"{OUT_OF_DELTA_FULL_REVIEW_PREFIX}{_ood_gate.reason}"
                            ) + (
                                f" (full-review auto-dispatch declined: "
                                f"{_dispatch_reason})"
                                if _dispatch_reason
                                else " (full-review auto-dispatch declined "
                                "— see logs; dispatch one manually for "
                                f"{_manual_target})"
                            )
                        entry.error = msg
                        events.append(MergeEvent(
                            entry, "full_review_required", msg,
                        ))
                        continue  # #292: skip this entry; try the next in the group
            # Smoke gate (#465/#821): refuse to merge when the interactive smoke
            # is required by the pipeline policy but no passing/skipped verdict
            # is recorded on the work assignment.  Same skip-not-halt semantics
            # as the review gate above.
            # #821: fail closed — when smoke is required but board is None
            # the verdict cannot be confirmed; block rather than silently merge.
            # #1640: distinguish "never recorded" from "recorded but stale
            # against the current base" — both used to print the former.
            # #1851: also read below by the CI-staleness check, which reuses
            # `smoke.spared_reason` when the smoke gate evaluated this same
            # base move — `None` when smoke wasn't required for this entry.
            smoke: "SmokeVerdictStatus | None" = None
            if (
                not skip_smoke
                and config is not None
                and requires_smoke(entry, config)
            ):
                smoke = (
                    None if board is None else evaluate_smoke_verdict(entry, board, gh_ops)
                )
                if smoke is None or not smoke.ok:
                    # #2231: before parking this entry behind a gate whose
                    # stated cause invites a re-test, check whether the branch
                    # merges at all. A confirmed conflict is the real blocker
                    # and a re-test can never clear it — emit the `conflict`
                    # event so `_dispatch_conflict_fixes` arms #241's rebase
                    # worker, exactly as a failed merge attempt would have.
                    conflict_msg = stale_smoke_conflict_reason(
                        entry, smoke, gh_ops,
                    )
                    if conflict_msg is not None:
                        # #4152: a mechanical resolution via a declared
                        # integration surface never leaves CONFLICT at all.
                        resolved = _try_mechanical_surface_resolution(
                            entry, config, conflict_msg, gh_ops,
                        )
                        if resolved is not None:
                            events.append(resolved)
                            continue
                        entry.state = CONFLICT
                        entry.error = conflict_msg
                        events.append(
                            MergeEvent(entry, "conflict", conflict_msg)
                        )
                        continue
                    msg = (
                        "smoke test required but board unavailable to confirm verdict"
                        if smoke is None
                        else smoke.message
                    )
                    entry.error = msg
                    events.append(MergeEvent(entry, "smoke_required", msg))
                    continue  # skip this entry; try the next in the group
            # UAT gate (#2687): refuse to merge a customer-facing change until
            # an operator has clicked through the PR's deployed preview and
            # recorded a verdict. Ordered between review/smoke and CI/merge,
            # same skip-not-halt semantics as the gates above. Two-part
            # opt-in (see requires_uat) means this is a no-op for every repo
            # that hasn't set `uat_preview` or `uat_live_preview` (#2948) —
            # the default posture everywhere.
            if (
                not skip_uat
                and config is not None
                and requires_uat(entry, config)
            ):
                # #3198: before asking a human, give the repo's declared
                # checks (if any) a chance to auto-pass against the same
                # preview URL the message below would print. A pass here
                # writes the SAME uat_state/uat_reason `coord uat --passed`
                # would, so the evaluate_uat_verdict call immediately after
                # reads it back like any other recorded verdict.
                uat_check_result = (
                    None
                    if board is None
                    else _run_declared_uat_checks(entry, board, config, gh_ops)
                )
                uat_ok, uat_msg = (
                    (False, f"{UAT_GATE_REASON_PREFIX} required but board unavailable to confirm")
                    if board is None
                    else evaluate_uat_verdict(entry, board, config, gh_ops)
                )
                if not uat_ok:
                    if uat_check_result is not None and not uat_check_result.ok:
                        uat_msg += (
                            f" — declared check failed: {uat_check_result.failing}"
                        )
                    entry.error = uat_msg
                    events.append(MergeEvent(entry, "uat_required", uat_msg))
                    continue  # skip this entry; try the next in the group
            # CI gate (#240): refuse to merge when checks are failed or
            # still running.  --force-merge overrides for the case where the
            # user has seen the failures and wants to merge anyway.
            # #292 (Defect 3): skip-and-proceed for CI gates too, same logic
            # as the review gate — a pending/failing CI entry should not
            # block an approved sibling in the same (repo, target) group.
            if not force_merge and ci.is_available:
                checks = ci.list_checks_for_pr(entry.repo_github, entry.pr_number)
                # #1904: `failed_checks`/`in_flight_checks`/`_ci_checks_are_stale`
                # below are all filters over `checks` — an empty list
                # satisfies every one of them vacuously, which is exactly
                # the mechanism that let a PR whose CI never ran (a
                # throttled webhook, a wedged run, a path-filtered-out
                # workflow) merge as if it were green. Handled explicitly,
                # ahead of those gates, and only when `expects_checks` says
                # this repo actually declares CI — a repo with none
                # configured (`NoOpCi`, or `GitHubCi` against a repo with no
                # workflows) must not deadlock on this.
                if not checks and _ci_expects_checks(
                    ci, entry.repo_github, entry.pr_number
                ):
                    # #1877: an empty check list is ALSO what GitHub reports
                    # for a PR that conflicts with its base — GitHub can
                    # never build a merge ref for a conflicted PR, so no
                    # `pull_request`-triggered workflow ever runs. That is a
                    # different fact from "CI never ran on a mergeable PR"
                    # and needs the opposite response: fall through to the
                    # merge attempt below, which discovers the real conflict
                    # and (via the `conflict` event / `_dispatch_conflict_
                    # fixes`) dispatches #241's conflict-fix rebase, instead
                    # of pre-empting it here with a "CI never ran" block
                    # that only a human can clear. A confirmed-mergeable or
                    # inconclusive (`None` — still computing, or the `gh`
                    # call itself failed) read leaves today's block
                    # untouched; this is not a license to skip the CI gate
                    # for a merely-slow or unreadable mergeability check.
                    conflicted = gh_ops.check_pr_mergeable(
                        entry.repo_github, entry.pr_number
                    ) is False
                    if not conflicted:
                        msg = (
                            f"{CI_ABSENT_PREFIX} no checks reported for PR "
                            f"#{entry.pr_number} though this repo declares CI "
                            "— merging would run untested code; push a new "
                            "commit — no amount of retrying clears this (#3254)"
                        )
                        entry.error = msg
                        events.append(MergeEvent(entry, "checks_absent", msg))
                        continue  # #292: skip, don't halt the group
                # #3263: check-set shrinkage guard. Compute against what was
                # recorded BEFORE this read, then record this read's names —
                # in that order, so `missing` reflects an actual regression
                # (a name seen before, gone now) rather than being emptied by
                # the very update meant to detect it next time. This is the
                # ONLY call site that writes `ci_seen_checks_sha`/
                # `ci_seen_check_names_json` — see `_ci_record_seen_check_
                # names`'s docstring for why the preview/board-render sites
                # only ever read it.
                if checks:
                    missing = shrunk_check_names(_ci_seen_check_names(entry), checks)
                    _ci_record_seen_check_names(entry, checks)
                    if missing:
                        msg = _ci_check_shrinkage_message(missing)
                        entry.error = msg
                        events.append(MergeEvent(entry, "checks_pending", msg))
                        continue  # #292: skip, don't halt the group
                failed = failed_checks(checks)
                if failed:
                    summary = ", ".join(
                        f"{c.name} ({c.conclusion})" for c in failed
                    )
                    # #3754: a NEW commit landing while CI is still red
                    # (most commonly a ci-fix leg's own push) must get its
                    # own fair rerun-once chance, not inherit whatever is
                    # left of a DIFFERENT, prior commit's budget — the
                    # "genuinely resolved" reset later in this function only
                    # fires once CI reads fully green, which a still-broken
                    # (or still-flaky) new commit never reaches. Guarded on
                    # `branch_head_sha` being known at all: an unknown SHA
                    # carries no information either way, so leave the
                    # existing budget alone rather than reset against "".
                    if (
                        entry.branch_head_sha
                        and entry.branch_head_sha != entry.ci_rerun_budget_sha
                    ):
                        entry.ci_infra_reruns = 0
                        entry.ci_flaky_reruns = 0
                        entry.ci_flaky_pending = ""
                        entry.ci_unreadable_reruns = 0
                        entry.ci_rerun_budget_sha = entry.branch_head_sha
                    # #2347: classify a bare check-list FETCH failure
                    # BEFORE #1892's infra classifier gets a chance — a
                    # synthetic unreadable check always carries `run_id ==
                    # ""`, which `_ci_infra_reason` (via `is_verdictless_job`'s
                    # documented false-negative bias for "no job data") would
                    # read as "carries a verdict about the code", so without
                    # this it falls all the way through to the plain "checks
                    # failed: coord: could not read CI status ..." wording —
                    # exactly the collapse #2347 exists to stop. No
                    # `CiStore` call needed (unlike #1892), so this is safe
                    # to evaluate unconditionally, every time.
                    unreadable_reason = _ci_unreadable_reason(failed)
                    if unreadable_reason is not None:
                        # #2380: a check-list fetch failure this uniform
                        # (EVERY failing check is the synthetic unreadable
                        # stand-in) is ALSO exactly what GitHub reports for a
                        # DIRTY/CONFLICTING PR — it can never build a merge
                        # ref, so `gh pr checks` has nothing to read either.
                        # `_pr_reports_conflicting` tells the two apart the
                        # same way the #1877 checks-absent branch above does:
                        # GitHub's own `mergeable` field, definitive and
                        # always computable, conflict or not. When it reads
                        # CONFLICTING, retrying the CI read can never
                        # succeed — route STRAIGHT to the same `conflict`
                        # event / `_dispatch_conflict_fixes` path a readable
                        # CONFLICT merge-queue status already triggers
                        # (#1474/#241), instead of parking behind a read that
                        # will never resolve.
                        if _pr_reports_conflicting(
                            gh_ops, entry.repo_github, entry.pr_number
                        ):
                            msg = (
                                f"merge conflict: GitHub reports PR "
                                f"#{entry.pr_number} ({entry.branch}) as "
                                f"CONFLICTING against {entry.target_branch} "
                                "— no CI ever ran because GitHub cannot "
                                "build a merge ref for a conflicting PR, so "
                                "the check-list fetch failure was never a "
                                "transient GitHub outage (#2380). Rebase "
                                f"the branch onto {entry.target_branch} and "
                                "resolve."
                            )
                            # #4152: same mechanical-first check as the
                            # stale-smoke conflict route above.
                            resolved = _try_mechanical_surface_resolution(
                                entry, config, msg, gh_ops,
                            )
                            if resolved is not None:
                                events.append(resolved)
                                continue
                            entry.state = CONFLICT
                            entry.error = msg
                            events.append(MergeEvent(entry, "conflict", msg))
                            continue  # #292: skip, don't halt the group
                        if entry.ci_unreadable_reruns < MAX_CI_UNREADABLE_RERUNS:
                            entry.ci_unreadable_reruns += 1
                            _log.info(
                                "#2347 GitHub unreachable %d/%d for %s#%d "
                                "(PR #%s): %s",
                                entry.ci_unreadable_reruns,
                                MAX_CI_UNREADABLE_RERUNS,
                                entry.repo_name, entry.issue_number,
                                entry.pr_number, summary,
                            )
                            msg = (
                                f"{unreadable_reason} — retrying "
                                f"automatically "
                                f"({entry.ci_unreadable_reruns}/"
                                f"{MAX_CI_UNREADABLE_RERUNS}), no attempt "
                                "spent (#2347)"
                            )
                        else:
                            # #2347: budget exhausted — unlike #1892's own
                            # exhaustion, this deliberately does NOT fall
                            # back to the generic "checks failed" wording:
                            # a bare fetch failure never becomes a real CI
                            # verdict no matter how many times it repeats,
                            # so collapsing the two here would recreate the
                            # exact confusion this issue is about. Still a
                            # bare, no-attempt-spent wait either side of the
                            # cap — there is nothing else to do but wait for
                            # GitHub to answer again — only the wording
                            # escalates, so a human glancing at the queue
                            # can tell "still retrying" from "this has been
                            # going on a while".
                            msg = (
                                f"{unreadable_reason} — GitHub has failed "
                                f"to answer {MAX_CI_UNREADABLE_RERUNS}+ "
                                "consecutive checks in a row; may be a "
                                "standing problem (auth, `gh` config, a "
                                "GitHub outage), not a blip — still "
                                "waiting, no attempt spent, but worth a "
                                "human glance (#2347)"
                            )
                        entry.error = msg
                        events.append(MergeEvent(entry, "checks_unreadable", msg))
                        continue  # #292: skip, don't halt the group
                    # #1892: classify BEFORE deciding the message/event — a
                    # verdictless failure (every failing check says nothing
                    # about the code: never assigned a runner, or died at
                    # "Set up job") gets auto-rerun instead of the plain
                    # "checks failed" block, up to MAX_CI_INFRA_RERUNS times
                    # per entry. This is the one extra `gh api .../jobs` call
                    # per distinct failing run — never issued above on the
                    # absent/pending paths, only here once something has
                    # actually failed.
                    infra_reason = _ci_infra_reason(
                        ci, entry.repo_github, entry.pr_number, failed
                    )
                    if (
                        infra_reason is not None
                        and entry.ci_infra_reruns < MAX_CI_INFRA_RERUNS
                    ):
                        entry.ci_infra_reruns += 1
                        reran = ci.rerun_for_pr(entry.repo_github, entry.pr_number)
                        _log.info(
                            "#1892 auto-rerun %d/%d for %s#%d (PR #%s): %s "
                            "(rerun_for_pr %s)",
                            entry.ci_infra_reruns, MAX_CI_INFRA_RERUNS,
                            entry.repo_name, entry.issue_number,
                            entry.pr_number, summary,
                            "triggered" if reran else "FAILED",
                        )
                        msg = (
                            f"{infra_reason} — auto-rerun "
                            f"{entry.ci_infra_reruns}/{MAX_CI_INFRA_RERUNS} "
                            f"{'triggered' if reran else 'failed to trigger'}"
                        )
                        entry.error = msg
                        events.append(MergeEvent(entry, "ci_infra_rerun", msg))
                        continue  # #292: skip, don't halt the group
                    if infra_reason is not None:
                        # #1892: budget exhausted — a workflow broken at
                        # "Set up job" itself (a bad `uses:` ref, a deleted
                        # action) must stop auto-rerunning and surface to a
                        # human instead of looping forever. Deliberately
                        # WITHOUT the CI_INFRA_PREFIX from here on: this is
                        # no longer something more real time alone resolves,
                        # so it falls back to being treated exactly like a
                        # genuine `checks_failed` block (drive attempts are
                        # spent on it again, same as today).
                        _log.info(
                            "#1892 auto-rerun budget exhausted for %s#%d "
                            "(PR #%s) after %d/%d tries: %s",
                            entry.repo_name, entry.issue_number,
                            entry.pr_number, entry.ci_infra_reruns,
                            MAX_CI_INFRA_RERUNS, summary,
                        )
                        msg = (
                            f"checks failed: {summary} — auto-rerun budget "
                            f"exhausted ({entry.ci_infra_reruns}/"
                            f"{MAX_CI_INFRA_RERUNS}); needs a human"
                        )
                        entry.error = msg
                        events.append(MergeEvent(entry, "checks_failed", msg))
                        continue  # #292: skip, don't halt the group
                    # #2252: reached only when `infra_reason is None` —
                    # every failing check carries a REAL verdict about the
                    # code (#1892's verdictless case is handled/exhausted
                    # above). A real verdict is still not enough to tell
                    # "broken" from "flaky": a 1-in-N random-tempdir
                    # collision reports exactly the same completed/failure
                    # conclusion a genuine regression does. Re-run the
                    # failed job(s) once — scoped via `rerun_failed_for_pr`
                    # so the green evidence from checks that already passed
                    # is never touched — and re-read before spending the
                    # drive attempt this failure would otherwise cost.
                    if entry.ci_flaky_reruns < MAX_CI_FLAKY_RERUNS:
                        rerun_failed_for_pr = getattr(
                            ci, "rerun_failed_for_pr", None
                        )
                        reran = (
                            rerun_failed_for_pr(entry.repo_github, entry.pr_number)
                            if rerun_failed_for_pr is not None
                            else False
                        )
                        if reran:
                            entry.ci_flaky_reruns += 1
                            entry.ci_flaky_pending = json.dumps({
                                "checks": [
                                    {"name": c.name, "conclusion": c.conclusion}
                                    for c in failed
                                ],
                                "sha": entry.branch_head_sha,
                            })
                            msg = (
                                f"{CI_FLAKY_PREFIX} {summary} — re-running "
                                "once before treating as broken "
                                f"({entry.ci_flaky_reruns}/"
                                f"{MAX_CI_FLAKY_RERUNS}, #2252)"
                            )
                            entry.error = msg
                            _log.info(
                                "#2252 flake re-check %d/%d for %s#%d "
                                "(PR #%s): %s (rerun_failed_for_pr triggered)",
                                entry.ci_flaky_reruns, MAX_CI_FLAKY_RERUNS,
                                entry.repo_name, entry.issue_number,
                                entry.pr_number, summary,
                            )
                            events.append(MergeEvent(entry, "ci_flaky_rerun", msg))
                            continue  # #292: skip, don't halt the group
                        # #2252 fail-safe: the re-run could not be
                        # triggered (no `rerun_failed_for_pr` capability, or
                        # the `gh` call itself failed) — fall straight
                        # through to the plain `checks_failed` block below,
                        # spending the attempt exactly as if this feature
                        # did not exist. Never treat "could not re-run" as
                        # "passed", and never increment `ci_flaky_reruns`
                        # for a re-run that never actually happened.
                    elif entry.ci_flaky_pending:
                        # Budget already spent for this failure streak and
                        # it is STILL red on the second read. #2252 treats
                        # that as "confirmed real" unconditionally; #3809
                        # adds one more question first: is it the SAME
                        # check name(s) failing both times (a genuine
                        # regression — the code is actually broken), or did
                        # the failing SUBSET SHIFT between reads (an
                        # environment-flaky suite — nothing in the diff is
                        # broken, but #2252's own fall-through would still
                        # send #2510's ci-fix dispatch after it)?
                        try:
                            pending_payload = json.loads(entry.ci_flaky_pending)
                        except (TypeError, ValueError):
                            pending_payload = {}
                        prev_names = frozenset(
                            c.get("name")
                            for c in pending_payload.get("checks", [])
                            if c.get("name")
                        )
                        shifted = shifted_failed_check_names(prev_names, checks)
                        shift_reruns = pending_payload.get("shift_reruns", 0)
                        if shifted and shift_reruns < MAX_CI_FLAKY_SHIFT_RERUNS:
                            rerun_failed_for_pr = getattr(
                                ci, "rerun_failed_for_pr", None
                            )
                            reran = (
                                rerun_failed_for_pr(
                                    entry.repo_github, entry.pr_number
                                )
                                if rerun_failed_for_pr is not None
                                else False
                            )
                            if reran:
                                shift_reruns += 1
                                entry.ci_flaky_pending = json.dumps({
                                    "checks": [
                                        {
                                            "name": c.name,
                                            "conclusion": c.conclusion,
                                        }
                                        for c in failed
                                    ],
                                    "sha": entry.branch_head_sha,
                                    "shift_reruns": shift_reruns,
                                })
                                msg = (
                                    f"{CI_FLAKY_PREFIX} {summary} — failing "
                                    "checks shifted across reads, "
                                    "re-running instead of dispatching a "
                                    f"fix leg ({shift_reruns}/"
                                    f"{MAX_CI_FLAKY_SHIFT_RERUNS}, #3809)"
                                )
                                entry.error = msg
                                _log.info(
                                    "#3809 shifting-subset flake re-check "
                                    "%d/%d for %s#%d (PR #%s): %s -> %s "
                                    "(rerun_failed_for_pr triggered)",
                                    shift_reruns, MAX_CI_FLAKY_SHIFT_RERUNS,
                                    entry.repo_name, entry.issue_number,
                                    entry.pr_number, sorted(prev_names),
                                    summary,
                                )
                                _record_ci_flake_shift_audit(
                                    entry, prev_names, shifted, shift_reruns,
                                )
                                events.append(
                                    MergeEvent(entry, "ci_flaky_rerun", msg)
                                )
                                continue  # #292: skip, don't halt the group
                            # Could not trigger a rerun (no capability, or
                            # the `gh` call failed) — fall straight through
                            # below exactly like #2252's own fail-safe:
                            # never mask "could not re-run" as a flake.
                        # Either the same name(s) failed both times
                        # (confirmed real — #2252's other acceptance
                        # criterion: "a check that fails twice: attempt
                        # consumed, entry blocks — identical to today") or
                        # the #3809 shift-rerun budget is exhausted — same
                        # destination either way. Nothing further to
                        # record; clear the pending marker so a later,
                        # unrelated resolution doesn't misattribute this
                        # already-confirmed streak as a flake.
                        entry.ci_flaky_pending = ""
                    msg = f"checks failed: {summary}"
                    # #1986: a RED check can be exactly as stale as a GREEN
                    # one (#1851) — it just looks like a current defect
                    # instead of an obvious re-test candidate, which is what
                    # invites either pointless debugging of a bug already
                    # fixed on the current base, or a wrong `--force-merge`.
                    # Reports provenance only; the entry still blocks either
                    # way (see `checks_failed_stale_suffix`'s docstring).
                    if _ci_checks_are_stale(
                        failed, gh_ops, entry.repo_github, entry.target_branch,
                        smoke, entry=entry,
                    ):
                        msg += checks_failed_stale_suffix(
                            failed, gh_ops, entry.repo_github, entry.target_branch,
                        )
                    entry.error = msg
                    events.append(MergeEvent(entry, "checks_failed", msg))
                    continue  # #292: skip, don't halt the group
                pending = in_flight_checks(checks)
                if pending:
                    # #1891: same `CI_PENDING_PREFIX` wording `_entry_gate_status`
                    # returns for the board render — this is what lets
                    # `IssueState.merge_reason`'s raw-row fallback (see that
                    # constant's docstring) carry the SAME, recognisable marker
                    # even when it falls back to this persisted `entry.error`
                    # instead of a fresh live re-evaluation. #4070: a name
                    # whose own job already completed in the jobs API gets
                    # `CI_STUCK_PREFIX` instead — `is_ci_pending_reason` (and
                    # therefore every consumer of the fallback above) still
                    # recognizes this reason as pending, so nothing about
                    # that recovery path changes.
                    stuck_names = _ci_stuck_names(
                        ci, entry.repo_github, entry.pr_number, pending
                    )
                    running_names = [
                        c.name for c in pending if c.name not in stuck_names
                    ]
                    if not stuck_names:
                        # #4071: nothing stuck on this read — recovered on
                        # its own, or never stuck to begin with. A later,
                        # unrelated desync starts its own bounded-rerun
                        # budget fresh rather than inheriting a stale count.
                        entry.ci_stuck_reruns = 0
                        # #4254: same reset, for the same reason — a fresh
                        # streak must re-confirm from scratch rather than
                        # inherit a stale "already observed once" marker.
                        entry.ci_stuck_pending_token = ""
                    elif not running_names:
                        # #4071: EVERY non-green check is stuck — nothing
                        # left to honestly wait out, only a checks/jobs
                        # desync (#4070) an explicit rerun can clear. Pick
                        # one deterministically (sorted by name) — bounded
                        # auto-heal issues exactly one rerun per streak via
                        # #4069's single-job primitive, not one per stuck
                        # name.
                        stuck_checks = sorted(
                            (c for c in pending if c.name in stuck_names),
                            key=lambda c: c.name,
                        )
                        target = stuck_checks[0]
                        token = _ci_stuck_confirmation_token(entry, target)
                        if entry.ci_stuck_pending_token != token:
                            # #4254: first read of this all-stuck state —
                            # don't spend the rerun budget on a single
                            # snapshot. A completed-job/in_progress check
                            # disagreement is equally consistent with
                            # GitHub's Checks API lagging a few seconds
                            # behind its own already-updated Jobs API (the
                            # 2026-12-18 quadraui#3488 incident: the sweep
                            # tick landed 6 seconds after the Windows job
                            # had already finished green, read the stale
                            # "still in_progress" check, and burned a real
                            # ~55-minute rerun of a job that had nothing
                            # wrong with it) as it is with a genuine,
                            # persistent #4070 desync. Record the token and
                            # report as ordinary pending; the very next
                            # tick re-reads live state and either finds it
                            # recovered (the branch above resets this) or
                            # finds the SAME (sha, run_id, job_id) still
                            # all-stuck, which is what actually confirms a
                            # desync worth a rerun.
                            entry.ci_stuck_pending_token = token
                            _log.info(
                                "#4254 stuck reading for %s#%d (PR #%s) "
                                "not yet confirmed (first read): "
                                "%s — waiting one more tick before "
                                "spending the auto-heal budget",
                                entry.repo_name, entry.issue_number,
                                entry.pr_number, sorted(stuck_names),
                            )
                            msg = (
                                f"{CI_STUCK_PREFIX} {', '.join(sorted(stuck_names))} "
                                "— awaiting confirmation on the next tick "
                                "before an auto-rerun (#4254)"
                            )
                            entry.error = msg
                            events.append(
                                MergeEvent(entry, "checks_pending", msg)
                            )
                            continue  # #292: skip, don't halt the group
                        if entry.ci_stuck_reruns < MAX_CI_STUCK_RERUNS:
                            entry.ci_stuck_reruns += 1
                            # #4254: deliberately NOT cleared here — this
                            # token is what already CONFIRMED the desync,
                            # and the escalation branch below (reached once
                            # `ci_stuck_reruns` is exhausted, as it already
                            # is with `MAX_CI_STUCK_RERUNS == 1`) needs no
                            # confirmation of its own. Clearing it now would
                            # make the very next all-stuck reading against
                            # this SAME token look unconfirmed again,
                            # deferring forever instead of ever reaching
                            # the escalation a genuinely-exhausted budget
                            # is supposed to produce.
                            rerun_job = getattr(ci, "rerun_job", None)
                            triggered = False
                            if (
                                rerun_job is not None
                                and target.run_id
                                and target.job_id
                            ):
                                try:
                                    triggered = bool(
                                        rerun_job(
                                            entry.repo_github,
                                            target.run_id,
                                            target.job_id,
                                        )
                                    )
                                except Exception:  # noqa: BLE001
                                    triggered = False
                            _log.info(
                                "#4071 auto-heal rerun %d/%d for %s#%d "
                                "(PR #%s): %s (rerun_job %s)",
                                entry.ci_stuck_reruns, MAX_CI_STUCK_RERUNS,
                                entry.repo_name, entry.issue_number,
                                entry.pr_number, sorted(stuck_names),
                                "triggered" if triggered else "FAILED",
                            )
                            msg = (
                                f"{CI_STUCK_PREFIX} {', '.join(sorted(stuck_names))} "
                                f"— auto-rerun {entry.ci_stuck_reruns}/"
                                f"{MAX_CI_STUCK_RERUNS} "
                                f"{'triggered' if triggered else 'failed to trigger'} "
                                "(#4071)"
                            )
                            entry.error = msg
                            _record_ci_stuck_rerun_audit(
                                entry, stuck_names, triggered,
                            )
                            events.append(
                                MergeEvent(entry, "ci_stuck_rerun", msg)
                            )
                            continue  # #292: skip, don't halt the group
                        # #4071: budget exhausted — a SECOND consecutive
                        # all-stuck reading means the one rerun this budget
                        # already spent did not clear it. Stop auto-healing
                        # and hand a human the exact, already-scoped manual
                        # command instead of retrying forever.
                        cmd = (
                            f"coord ci rerun {entry.repo_name} "
                            f"{entry.pr_number} --run {target.run_id} "
                            f"--job {target.job_id} --stuck"
                        )
                        _log.info(
                            "#4071 auto-heal budget exhausted for %s#%d "
                            "(PR #%s) after %d/%d tries: %s",
                            entry.repo_name, entry.issue_number,
                            entry.pr_number, entry.ci_stuck_reruns,
                            MAX_CI_STUCK_RERUNS, sorted(stuck_names),
                        )
                        msg = (
                            f"{CI_STUCK_PREFIX} {', '.join(sorted(stuck_names))} "
                            f"— auto-rerun budget exhausted "
                            f"({entry.ci_stuck_reruns}/{MAX_CI_STUCK_RERUNS}); "
                            f"needs a human — `{cmd}`"
                        )
                        entry.error = msg
                        events.append(
                            MergeEvent(entry, "ci_stuck_escalated", msg)
                        )
                        continue  # #292: skip, don't halt the group
                    parts = []
                    if running_names:
                        parts.append(f"{CI_PENDING_PREFIX} {', '.join(running_names)}")
                    if stuck_names:
                        parts.append(
                            f"{CI_STUCK_PREFIX} {', '.join(sorted(stuck_names))}"
                        )
                    msg = ", ".join(parts)
                    entry.error = msg
                    events.append(MergeEvent(entry, "checks_pending", msg))
                    continue  # #292: skip, don't halt the group
                # #1892: this line is only reached once BOTH `if failed:`
                # and `if pending:` above did not fire — a genuine
                # resolution (checks non-empty*, nothing failed, nothing
                # pending), not merely "not currently failed". Resetting on
                # "not failed" alone was a bug: the tick right after this
                # same code triggers an auto-rerun almost always observes
                # the rerun as still pending (a real Actions run takes real
                # wall-clock minutes), which would zero the budget before
                # the rerun itself ever resolves — so a workflow genuinely
                # broken at "Set up job" would fail, rerun, get reset to 0
                # while pending, fail again, rerun again... forever, never
                # reaching MAX_CI_INFRA_RERUNS and never parking for a
                # human. Whatever verdictless run the budget was tracking
                # has now actually resolved one way or another, so a LATER
                # failure (a fresh push, a flaky green-then-red) starts its
                # own budget from zero rather than inheriting an unrelated
                # exhausted count.
                # * `checks` can still be `[]` here for a repo that doesn't
                # declare CI at all (`_ci_expects_checks` false, so the
                # `checks_absent` branch above didn't fire) — resetting in
                # that case is harmless since such an entry can never have
                # accrued a nonzero `ci_infra_reruns` to begin with.
                entry.ci_infra_reruns = 0
                # #2252: this same "genuinely resolved" point is also where
                # a suspected-flaky failure gets its answer: nothing failed
                # and nothing is pending, so the one re-run this entry spent
                # (see the `ci_flaky_reruns`/`CI_FLAKY_PREFIX` branch above)
                # came back clean. Record it — the audit trail is what keeps
                # this from quietly becoming a "just retry until green"
                # button: a check that is flaky 30% of the time should show
                # up as thirty recorded flakes, not thirty invisible free
                # passes.
                if entry.ci_flaky_pending:
                    _record_ci_flake_audit(entry, entry.ci_flaky_pending)
                    entry.ci_flaky_pending = ""
                entry.ci_flaky_reruns = 0
                # #2347: same "genuinely resolved" reset, for the identical
                # reason ci_infra_reruns is reset above — GitHub answered
                # this time (whatever it said), so whatever run of fetch
                # failures the budget was tracking is over. A LATER,
                # unrelated fetch failure starts its own count from zero.
                entry.ci_unreadable_reruns = 0
                # #4071: same "genuinely resolved" reset — `pending` being
                # empty here already covers "no stuck check either", but a
                # row can reach this point without ever passing through the
                # `if pending:` block's own reset (e.g. a straight
                # failed -> resolved transition), so reset explicitly here
                # too rather than rely on that branch alone.
                entry.ci_stuck_reruns = 0
                # #4254: same "genuinely resolved" reset as ci_stuck_reruns
                # immediately above, for the identical reason.
                entry.ci_stuck_pending_token = ""
                # #3754: keep `ci_rerun_budget_sha` in lockstep with the
                # three counters above — harmless if it's already current
                # (the `if failed:` guard above is idempotent), but keeps a
                # later failure on this SAME sha (a flaky green-then-read)
                # from being misread as stale tracking.
                entry.ci_rerun_budget_sha = entry.branch_head_sha or ""
                # #1851: a green CI result can itself be stale relative to the
                # base — see `_ci_checks_are_stale`'s docstring. Named
                # distinctly (`checks_stale`) from checks_failed/
                # checks_pending above so an operator can tell the three
                # apart and reach for `ci_stale_reason`'s actual remedy
                # (#3266: a rebase, not `--revalidate`) rather than one of
                # the other two's.
                #
                # #2197 used to auto-rerun here, mirroring #1892's
                # verdictless-failure arm exactly: `CiStore.rerun_for_pr`, up
                # to `MAX_CI_STALE_RERUNS` tries, before escalating.
                #
                # #3266: that can never work for THIS trigger. A staleness
                # reading is defined by the base having moved (see
                # `_ci_checks_are_stale`'s docstring); `rerun_for_pr` is a
                # `gh run rerun`, which replays the SAME Actions run against
                # the SAME event payload — so the re-run lands against the
                # SAME base the stale checks already used. It cannot, even in
                # principle, produce a check against the new base. Unlike the
                # `ci_infra_reruns`/`ci_flaky_reruns` triggers above — where
                # "run the identical thing again and see" is exactly the
                # right remedy for a verdictless or suspected-flaky failure
                # — this trigger's question ("is this fresh against the NEW
                # base?") is never answered by that primitive. Two guaranteed
                # no-op re-runs just spent a full CI cycle each
                # (claude-coordinator#2972: ~2 hours of runner time) with no
                # chance of ever clearing the block. Park immediately
                # instead — same terminal outcome, cheaper and sooner.
                # `ci_stale_reason`'s remedy names the thing that actually
                # works: rebase onto the current base and push.
                if checks and _ci_checks_are_stale(
                    checks, gh_ops, entry.repo_github, entry.target_branch, smoke,
                    entry=entry,
                ):
                    # #1826: same renderer the plan/dry-run paths use, so all
                    # three surfaces can never describe this condition
                    # differently.
                    msg = ci_stale_reason(
                        checks, gh_ops, entry.repo_github, entry.target_branch,
                    )
                    entry.error = msg
                    events.append(MergeEvent(entry, "checks_stale", msg))
                    continue  # #292: skip, don't halt the group
                # #2197/#3266: reached only once the checks are genuinely
                # fresh (or the smoke-side #1738/#1778/#1847 base-move
                # exemption spared them). `ci_stale_reruns` is no longer
                # incremented anywhere (#3266 dropped the auto-rerun it
                # counted) — this reset now only converges a row that
                # predates the fix, and still carries a nonzero count from
                # the old behaviour, back to 0.
                entry.ci_stale_reruns = 0
            elif force_merge and ci.is_available:
                # #1826: the override still overrides — but it says so. A
                # forced merge over STALE CI is the 2026-08-04 incident's
                # exact shape performed deliberately, and "merged with no CI
                # event at all" reads in the audit trail identically to
                # "merged because CI was green". Advisory only: never blocks,
                # never mutates the entry, and stays silent unless the checks
                # are POSITIVELY known stale (see `ci_stale_waiver_message`).
                # Same "an override must never be silent" posture as the
                # `epic_closing_keyword_in_commit_forced` event below.
                _stale_waiver = ci_stale_waiver_message(entry, ci, gh_ops, smoke)
                if _stale_waiver:
                    events.append(
                        MergeEvent(entry, "checks_stale_forced", _stale_waiver)
                    )
            # #1318: cache is_epic_issue lookups for this entry — the same
            # referenced number can show up in both the PR body and one or
            # more commit messages below, and each lookup is a `gh` round
            # trip. Best-effort like every check in this block: a lookup
            # failure just means "not known to be an epic", never a block.
            _epic_cache: dict[int, bool] = {}

            def _is_epic(n: int) -> bool:
                if n not in _epic_cache:
                    try:
                        _epic_cache[n] = gh_ops.is_epic_issue(entry.repo_github, n)
                    except Exception:  # noqa: BLE001
                        _epic_cache[n] = False
                return _epic_cache[n]

            # Same memoization for `get_open_children`: the
            # `issue_close_block_reason` computation below and the
            # PR-body-lint `blocking` set further down both ask "does `n`
            # have open children", and must get the one same answer — one
            # `gh`/GraphQL round trip per number, with no window for
            # GitHub's answer to change between two reads.
            _open_children_cache: dict[int, list[dict]] = {}

            def _get_open_children(n: int) -> list[dict]:
                if n not in _open_children_cache:
                    try:
                        _open_children_cache[n] = gh_ops.get_open_children(
                            entry.repo_github, n
                        )
                    except Exception:  # noqa: BLE001 — fail open, never block on this alone
                        _open_children_cache[n] = []
                return _open_children_cache[n]

            # #3502: resolve the EFFECTIVE worker+reviewer `ISSUE_RESOLUTION:`
            # verdict for this entry ONCE, up front — before the PR-body lint
            # below (which must downgrade an already-existing `Closes #N` to
            # `Refs #N` whenever the verdict is not "resolved", the headline
            # bug this issue fixes: a PR opened early with the worker's
            # `resolved` claim baked into its body, later overridden by a
            # more-cautious reviewer verdict, never gets its body rewritten
            # today) and the post-merge close/comment decision further below
            # (which reuses this exact same value rather than recomputing it
            # — avoiding a second `gh`/GitHub review-findings round trip for
            # every `CLOSES_ISSUE_TYPES` merge).
            issue_resolution = (
                _issue_resolution_for_entry(entry, board, gh_ops, config=config)
                if entry.assignment_type in CLOSES_ISSUE_TYPES
                else IssueResolution()
            )

            # "Is `entry.issue_number` itself blocked from closing, and
            # why" — computed ONCE, right here, and reused by both the
            # PR-body-lint `blocking` set below (does `entry.issue_number`
            # belong in it) and the post-merge close/comment decision
            # further down (attempt `close_issue` vs. post an explanatory
            # comment). One answer to one question: the keyword in the PR
            # body and `process()`'s own close decision cannot diverge,
            # and every reason a close is withheld — open children (#1196),
            # the epic/tracking label (#1318), a non-`resolved`
            # `ISSUE_RESOLUTION:` (#3502) — reaches the GitHub issue as a
            # human-visible comment rather than only a queue-DB
            # `MergeEvent`.
            issue_close_block_reason: str | None = None
            if entry.assignment_type in CLOSES_ISSUE_TYPES:
                if issue_resolution.value != "resolved":
                    issue_close_block_reason = (
                        f"is marked `ISSUE_RESOLUTION: {issue_resolution.value}`"
                    )
                else:
                    _open_children = _get_open_children(entry.issue_number)
                    # Children with no usable number can't be named; drop
                    # them from the text rather than rendering `#None`.
                    _child_refs = ", ".join(
                        f"#{c['number']}" for c in _open_children
                        if c.get("number") is not None
                    )
                    if _open_children:
                        # Name the specific open child(ren): `close_issue()`
                        # is never attempted on this blocked path, so this
                        # is the only place the detail can come from.
                        issue_close_block_reason = (
                            f"has open sub-issues (#1196): {_child_refs}"
                            if _child_refs
                            else "has open sub-issues (#1196)"
                        )
                    elif _is_epic(entry.issue_number):
                        issue_close_block_reason = (
                            "carries the epic/tracking label (#1318)"
                        )

            # #4246 review: every rider this entry's PR carries a `Closes
            # #M` line for inherits the SAME `issue_resolution` verdict as
            # the anchor — `_find_or_open_pr`/`_ride_along_members_for_pr`
            # never re-derive `ISSUE_RESOLUTION` per member, one worker and
            # one verdict covers the whole leg's PR body. So when the
            # anchor's own verdict isn't "resolved", every rider's line
            # must downgrade too, not just the anchor's — computed here,
            # once, so the `blocking` loop below can treat a rider number
            # exactly like `entry.issue_number` for THIS reason only (a
            # rider's own open-children/epic status is still decided
            # independently, per-number, by that same loop).
            _rider_issue_numbers: set[int] = set()
            if entry.assignment_type in CLOSES_ISSUE_TYPES:
                try:
                    _rider_issue_numbers = {
                        m.member_issue
                        for m in load_ride_along_for_anchor(
                            entry.repo_name, entry.issue_number
                        )
                    }
                except Exception:  # noqa: BLE001 — best-effort, never block a merge on this
                    _rider_issue_numbers = set()

            # #1196 hole 2 / #1318 / #3502: GitHub's own closing-keyword magic
            # reads the PR body directly at merge time and never calls
            # `github_ops.close_issue` — that chokepoint's open-children
            # guard (and the `ISSUE_RESOLUTION:` veto above) can't stop it.
            # Scan the body for `Closes #N`/`Fixes #N`/`Resolves #N` and
            # downgrade to `Refs #N` for any N that either currently has open
            # children (#1196), carries the epic/tracking label (#1318 — an
            # epic can have zero open children today and still be the wrong
            # thing to auto-close), or whose EFFECTIVE `ISSUE_RESOLUTION:` is
            # not "resolved" (#3502 — a reviewer's `partial`/`investigation`
            # verdict, posted after the PR already existed with the worker's
            # `resolved` claim baked into `Closes #N`, must still win), before
            # the merge lands. Best effort throughout: a lint failure must
            # never block a merge.
            try:
                pr_body = gh_ops.get_pr_body(entry.repo_github, entry.pr_number)
            except Exception:  # noqa: BLE001
                pr_body = ""
            if pr_body:
                referenced = find_closing_references(pr_body)
                blocking: set[int] = set()
                for n in referenced:
                    # The memoized `_get_open_children` — the same
                    # `gh`/GraphQL answer `issue_close_block_reason` above
                    # is derived from for `entry.issue_number` itself.
                    if _get_open_children(n):
                        blocking.add(n)
                    if _is_epic(n):
                        blocking.add(n)
                    # The single `issue_close_block_reason` verdict computed
                    # above, not a second `ISSUE_RESOLUTION` check: it is
                    # the exact value the post-merge decision below uses, so
                    # the two cannot disagree on `entry.issue_number`.
                    if n == entry.issue_number and issue_close_block_reason is not None:
                        blocking.add(n)
                    # #4246 review: a rider inherits the anchor's SAME
                    # `issue_resolution` verdict (never re-derived per
                    # member), so a non-"resolved" verdict must downgrade
                    # the rider's `Closes #M` line too — not only the
                    # anchor's `Closes #A` line above.
                    elif (
                        n in _rider_issue_numbers
                        and entry.assignment_type in CLOSES_ISSUE_TYPES
                        and issue_resolution.value != "resolved"
                    ):
                        blocking.add(n)
                if blocking:
                    new_body, downgraded = downgrade_closing_keywords(pr_body, blocking)
                    if downgraded:
                        issue_resolution_hit = (
                            bool(
                                ({entry.issue_number} | _rider_issue_numbers)
                                & set(downgraded)
                            )
                            and entry.assignment_type in CLOSES_ISSUE_TYPES
                            and issue_resolution.value != "resolved"
                        )
                        reason = (
                            f"open children / epic / ISSUE_RESOLUTION:"
                            f" {issue_resolution.value} — #1196/#1318/#3502"
                            if issue_resolution_hit
                            else "open children / epic — #1196/#1318"
                        )
                        try:
                            gh_ops.edit_pr_body(entry.repo_github, entry.pr_number, new_body)
                            events.append(MergeEvent(
                                entry, "pr_body_downgraded",
                                "downgraded closing keyword to Refs for "
                                + ", ".join(f"#{n}" for n in downgraded)
                                + f" ({reason})",
                            ))
                        except Exception as e:  # noqa: BLE001
                            events.append(MergeEvent(
                                entry, "pr_body_downgrade_failed",
                                f"could not downgrade PR #{entry.pr_number} body "
                                f"for {', '.join(f'#{n}' for n in downgraded)}: {e}",
                            ))

            # #1318: the PR-body scan above can't help with commit messages
            # — GitHub's closing-keyword scanner reads those too once they
            # land on the base branch (every original commit, unchanged, for
            # `--rebase`/`--merge`; and depending on repo settings, squash's
            # default commit body can pull the same text). There's no local
            # git checkout in this `gh`-only wire layer to amend and
            # force-push a rewritten message, so a hit here **blocks** the
            # merge rather than silently rewriting history. `force_merge`
            # overrides (same flag `--force-merge` already uses to skip the
            # CI gate) but the override is never silent — a warning event
            # still fires so it shows up in `coord merge` output and the
            # audit trail.
            try:
                commit_messages = gh_ops.get_pr_commit_messages(
                    entry.repo_github, entry.pr_number
                )
            except Exception:  # noqa: BLE001
                commit_messages = []
            commit_referenced: set[int] = set()
            for message in commit_messages:
                commit_referenced.update(find_closing_references(message))
            commit_epic_hits = sorted(n for n in commit_referenced if _is_epic(n))
            if commit_epic_hits:
                numbers_str = ", ".join(f"#{n}" for n in commit_epic_hits)
                msg = (
                    f"a commit message on this branch contains a closing keyword "
                    f"(Closes/Fixes/Resolves) for {numbers_str}, which carries the "
                    f"'epic' label — GitHub auto-closes it on merge regardless of "
                    f"the PR body (#1318). Reword the commit message(s) to "
                    f"'refs #N' / 'epic #N' and push, or pass --force-merge to "
                    f"merge anyway (the epic WILL still auto-close)."
                )
                if force_merge:
                    events.append(MergeEvent(
                        entry, "epic_closing_keyword_in_commit_forced", msg,
                    ))
                else:
                    entry.error = msg
                    events.append(MergeEvent(
                        entry, "epic_closing_keyword_in_commit", msg,
                    ))
                    continue  # #1318: refuse — never merge a branch that will
                    # auto-close an epic via a commit message we can't rewrite.

            # #3502: the identical gap, for THIS entry's own issue. The
            # PR-body lint above can rewrite `Closes #N` -> `Refs #N` in the
            # PR *body* when the effective `ISSUE_RESOLUTION:` verdict is
            # not "resolved" — but a worker's own commit SUBJECT using a
            # closing keyword (this repo's own convention, e.g. `Fix #N: ...`
            # — confirmed to match `_CLOSING_RE` regardless of the trailing
            # colon) auto-closes the issue via GitHub's commit-message scan
            # once it lands on the base branch, independent of the PR body
            # entirely. Same unrewritable-history constraint as the epic
            # case above: block rather than let a `partial`/`investigation`
            # verdict be silently defeated, with the same `--force-merge`
            # escape hatch.
            if (
                entry.assignment_type in CLOSES_ISSUE_TYPES
                and issue_resolution.value != "resolved"
                and entry.issue_number in commit_referenced
            ):
                msg = (
                    f"a commit message on this branch contains a closing keyword "
                    f"(Closes/Fixes/Resolves) for #{entry.issue_number}, but this "
                    f"PR is marked `ISSUE_RESOLUTION: {issue_resolution.value}` — "
                    f"GitHub would auto-close the issue on merge regardless of the "
                    f"PR body (#3502). Reword the commit message(s) to 'refs #N' "
                    f"and push, or pass --force-merge to merge anyway (the issue "
                    f"WILL still auto-close). The coordinator dispatches an "
                    f"automatic reword-commit worker for this (#3522); resuming "
                    f"a drive session cannot fix it on its own."
                )
                if force_merge:
                    events.append(MergeEvent(
                        entry, "issue_resolution_closing_keyword_in_commit_forced", msg,
                    ))
                else:
                    entry.error = msg
                    events.append(MergeEvent(
                        entry, "issue_resolution_closing_keyword_in_commit", msg,
                    ))
                    # #3522: nothing ever remedied this refusal before — a
                    # worker's own commit convention (e.g. `Fix #N: ...`)
                    # deadlocked every retry, and the drive-queue's own
                    # resume sweep (`coord.drive_queue._reconcile_blocked`)
                    # burned its resume budget relaunching into the
                    # identical, unfixable-by-relaunch block
                    # (claude-coordinator#3519). Dispatch the narrow,
                    # message-only remedy the instant the gate fires, right
                    # here — the SAME dispatcher #241/#3349 already use for
                    # the mechanical/stale-CI shapes, so this is one more
                    # caller of an existing worker, not a new mechanism.
                    # Best-effort: *board*/*config* are only ``None`` for a
                    # caller that never wired merge-gate state through in
                    # the first place (dry runs, some unit tests), and a
                    # dispatch failure (no machine, agent unreachable, …)
                    # must never take down the merge refusal it's trying to
                    # remedy.
                    if board is not None and config is not None:
                        # #3522 review (non-blocking): align with every other
                        # `dispatch_conflict_fix` call site
                        # (`commands/merge.py`'s `_machine_for_assignment`,
                        # `notify.py`'s `prefer_machine=work.machine_name`) —
                        # prefer the original worker's machine (it already
                        # has the repo/branch checked out), opt into the
                        # #3353 live-liveness check via `status_fetcher` (so
                        # a machine that merely LOOKS idle because it's
                        # offline isn't picked), and capture a rich decline
                        # reason via `machine_pick_out` instead of the bare
                        # `fix is None` the original code silently swallowed.
                        from coord.conflict_fix import (  # noqa: PLC0415
                            describe_conflict_fix_decline,
                            dispatch_conflict_fix,
                        )
                        from coord.network import fetch_status  # noqa: PLC0415

                        pick_out: list = []
                        fix = None
                        try:
                            prefer = None
                            target = board.find_by_id(entry.assignment_id)
                            if target is not None:
                                prefer = target.machine_name

                            fix = dispatch_conflict_fix(
                                entry, board, config, reword_commit=True,
                                prefer_machine=prefer,
                                status_fetcher=fetch_status,
                                machine_pick_out=pick_out,
                            )
                        except Exception:  # noqa: BLE001
                            fix = None
                        if fix is not None:
                            events.append(MergeEvent(
                                entry, "issue_resolution_reword_dispatched",
                                f"dispatched a reword-commit worker to "
                                f"{fix.machine_name} for #{entry.issue_number} "
                                f"(#3522)",
                            ))
                        else:
                            events.append(MergeEvent(
                                entry, "conflict_fix_dispatch_declined",
                                "reword-commit dispatch declined: "
                                + describe_conflict_fix_decline(pick_out),
                            ))
                    continue  # #3502: refuse — never merge a branch that will
                    # auto-close an issue marked not-yet-resolved via a commit
                    # message we can't rewrite.

            # #3886: the per-repo merge-gate reservation, honored LAST —
            # immediately before the actual `gh_ops.merge_pr` call below,
            # after every other gate (review/smoke/uat/CI/conflict) has had
            # its own chance to report its own block reason and `continue`.
            # That ordering keeps a genuinely different block (a missing
            # review, a real conflict) visible on `entry.error` instead of
            # being hidden behind the reservation text for the length of
            # its TTL, and matches the gate's own wording: only a
            # MERGEABLE sibling defers here, never merely a pending one.
            #
            # The holder itself is unaffected (its own key matches `holder`
            # below, so it falls straight through); only a DIFFERENT entry
            # in the same repo defers until the holder merges, stops being a
            # live candidate, or the reservation's own TTL expires. Never
            # short-circuited by `force_merge`/`skip_review`/`skip_smoke` —
            # not a new bypass surface.
            #
            # `get_merge_reservation` is a local-DB-only read (see its
            # docstring) — same thin-client limitation the #3859 writers of
            # this reservation already carry; not newly introduced here.
            if entry.repo_name not in _reservation_snapshot:
                _reservation_snapshot[entry.repo_name] = get_merge_reservation(
                    entry.repo_name
                )
            reservation = _reservation_snapshot[entry.repo_name]
            if reservation is not None:
                holder = reservation.get("holder")
                if holder is not None and holder != entry_key(
                    entry.repo_name, entry.issue_number,
                ):
                    expires_at = reservation.get("expires_at")
                    expires_str = (
                        datetime.fromtimestamp(
                            expires_at, tz=timezone.utc,
                        ).isoformat(timespec="seconds")
                        if isinstance(expires_at, (int, float))
                        else "unknown"
                    )
                    msg = f"{MERGE_GATE_RESERVED_PREFIX}{holder} until {expires_str}"
                    entry.error = msg
                    events.append(MergeEvent(entry, "merge_gate_reserved", msg))
                    continue  # skip this entry; try the next in the group

            # #1467: pre-flight linearity check. GitHub refuses to
            # rebase-merge any branch containing a merge commit ("This
            # branch can't be rebased") — a distinct failure from a content
            # conflict, and one GitHub's own `mergeable` field can't predict
            # (a branch with a merge commit still reads MERGEABLE). Detect
            # it via the PR's commit list — no local checkout is guaranteed
            # on the daemon host, so `git rev-list --merges` is the wrong
            # instrument here — and fall back to squash, which is always
            # valid and keeps the target branch linear.
            #
            # Fail-closed: `branch_has_merge_commit` is optional on `gh_ops`
            # (older stubs in tests predate #1467) and returns `None` on any
            # `gh` error or ambiguous response; either case leaves `method`
            # unchanged rather than guessing.
            merge_method = method
            if method == "rebase":
                _probe = getattr(gh_ops, "branch_has_merge_commit", None)
                if _probe is not None:
                    try:
                        _has_merge_commit = _probe(entry.repo_github, entry.pr_number)
                    except Exception:  # noqa: BLE001
                        _has_merge_commit = None
                    if _has_merge_commit is True:
                        merge_method = "squash"
                        events.append(MergeEvent(
                            entry, "method_fallback",
                            f"PR #{entry.pr_number} ({entry.branch}) contains a "
                            "merge commit and cannot be rebase-merged — "
                            "falling back to --squash (#1467)",
                        ))

            entry.last_attempt = time.time()
            entry.state = MERGING
            ok, msg = gh_ops.merge_pr(entry.repo_github, entry.pr_number, method=merge_method)
            if ok:
                entry.state = MERGED
                entry.error = None
                # Everything a landed merge owes — issue close/comment,
                # drive-escalation dismissal, gate-bypass audit, and the
                # best-effort portal/status/verification hooks — lives in
                # `_finalize_merged_entry` so #3836's direct-merge takeover
                # for an inert base-move skew can share it exactly rather
                # than reimplement it.
                events.extend(_finalize_merged_entry(
                    entry, gh_ops, board, config,
                    issue_resolution=issue_resolution,
                    issue_close_block_reason=issue_close_block_reason,
                ))
                continue
            # #4152: a mechanical resolution via a declared integration
            # surface runs before this real merge failure is ever recorded
            # as CONFLICT — no conflict-fix worker needed for that shape.
            resolved = _try_mechanical_surface_resolution(entry, config, msg, gh_ops)
            if resolved is not None:
                events.append(resolved)
                continue
            entry.state = CONFLICT
            entry.error = msg
            # #3836: carry the SAME issue_resolution / issue_close_block_reason
            # this entry's gate chain just computed this tick, so a direct-merge
            # takeover for an inert base-move skew (if this conflict qualifies)
            # can reuse them instead of recomputing — see `MergeEvent`'s
            # docstring on these two fields.
            events.append(MergeEvent(
                entry, "conflict", msg,
                issue_resolution=issue_resolution,
                issue_close_block_reason=issue_close_block_reason,
            ))
            continue  # #735: park this entry; siblings in same group still merge

    # #1896 Phase 0: persist merge-gate CI refusal counts by reason — the
    # third of the three seams the forge-availability program asks for.
    # Live attempts only: `dry_run` is a single flag for this whole call (see
    # the one `if dry_run:` branch above), so every event in `events` is a
    # preview when it's set, and a preview isn't a real refusal to count.
    if not dry_run:
        _record_forge_gate_refusals(events)

    return events


def _record_forge_gate_refusals(events: list["MergeEvent"]) -> None:
    """Best-effort: persist one forge-availability row per live merge-gate CI
    refusal in *events* (#1896 Phase 0). Never raises — `record_merge_gate_
    refusal` is itself best-effort, and this loop is a thin filter over
    `events` on top of it, so there is nothing here that needs its own
    try/except beyond what that function already guarantees."""
    for event in events:
        if event.kind not in MERGE_GATE_REFUSAL_KINDS:
            continue
        record_merge_gate_refusal(
            repo=event.entry.repo_name,
            issue=event.entry.issue_number,
            reason=event.kind,
            message=event.message,
        )


# ── Drop / prune (#732) ──────────────────────────────────────────────────

def drop_entry(assignment_id: str) -> bool:
    """Remove exactly the merge_queue row keyed to *assignment_id*.

    Returns ``True`` when a row was deleted, ``False`` when no matching row
    was found.  This is the surgical mutation that ``coord merge --drop`` and
    the TUI "drop" action use; it never touches other rows.

    Because the queue lives on the daemon host, callers on thin clients must
    route through the daemon (``/merge`` endpoint with ``"drop": aid`` in the
    body) rather than calling this directly — the daemon guard pattern is the
    same as ``coord merge`` (#584).

    #1477: *assignment_id* is resolved via :func:`resolve_entry_key`, so the
    durable ``repo#issue`` form works here too — not just a raw assignment
    id, which can go stale across a drop + re-enqueue cycle.

    #3992: routed through :func:`delete_entries` so a manual drop gets the
    same ``queue_entry_removed`` audit row as :func:`prune_stale_queue_
    entries`'s automatic one, instead of a bare, unaudited ``DELETE``.
    """
    entry = resolve_entry_key(load_queue(), assignment_id)
    if entry is None:
        return False
    return delete_entries(
        [entry], reason="manual drop (`coord merge --drop` / TUI drop action)",
        actor="user",
    ) > 0


def prune_stale_queue_entries(dry_run: bool = False) -> list["QueuedMerge"]:
    """Remove merge_queue entries whose issue is closed or PR is already merged.

    Returns the list of pruned entries so callers can surface them in output.

    Only non-``MERGED`` entries are inspected — entries already recorded as
    ``MERGED`` are correct history and are left untouched.

    Uses :func:`coord.github_ops.issue_is_closed` and
    :func:`coord.github_ops.pr_is_merged`, both of which **fail-open**
    (return ``False`` on any ``gh`` error) so a transient GitHub/CLI failure
    never silently prunes a live entry.

    #3063: gated by :func:`coord.models.trust_issue_closed_for` on the
    entry's own ``assignment_type`` (populated at enqueue time, #1077) —
    the same carve-out `enqueue_approved_work` already applies on the way
    in (#2639). A test-author/mock-author entry's `issue_number` is the
    milestone's *tracking* issue, not this row's own deliverable, so a
    closed tracking epic is not evidence THIS row's branch landed. Without
    this gate, this sweep deleted the queue row the instant the epic
    closed — undoing enqueue's carve-out and feeding an infinite
    enqueue -> open PR -> close PR (reconcile.close_stale_prs) -> prune
    loop.
    """
    from coord import github_ops  # noqa: PLC0415

    entries = load_queue()
    stale: list[QueuedMerge] = []
    closed_issue_stale: list[QueuedMerge] = []
    merged_pr_stale: list[QueuedMerge] = []

    for entry in entries:
        if entry.state == MERGED:
            continue

        if trust_issue_closed_for(entry.assignment_type) and github_ops.issue_is_closed(
            entry.repo_github, entry.issue_number
        ):
            stale.append(entry)
            closed_issue_stale.append(entry)
        elif entry.branch and github_ops.pr_is_merged(entry.repo_github, entry.branch):
            stale.append(entry)
            merged_pr_stale.append(entry)

    # #3992: removal is explicit and audited, keyed on exactly these rows —
    # never a `save_queue` of "everything minus the stale ones", which would
    # silently delete any row a concurrent writer inserted after `entries`
    # was loaded above too.
    if not dry_run:
        if closed_issue_stale:
            delete_entries(closed_issue_stale, reason="issue is closed")
        if merged_pr_stale:
            delete_entries(merged_pr_stale, reason="PR is already merged")

    return stale


# ── Convenience ──────────────────────────────────────────────────────────

def pending_summary(items: list[QueuedMerge]) -> dict[str, list[QueuedMerge]]:
    """Group items for display in `coord status`. Returns {repo_name: [entries]}."""
    out: dict[str, list[QueuedMerge]] = {}
    for entry in items:
        if entry.state in (MERGED, SKIPPED):
            continue
        out.setdefault(entry.repo_name, []).append(entry)
    return out


# ── Native tranche rows: coord-side merge + integration-surface regen ──────
# (#4129 Phase 1, this slice #4201)
#
# `coord.dispatch.dispatch_tranche_row_children` (#4200) fans a `TrancheRow`'s
# children out in parallel, each on its own branch off the row's shared
# `base_sha`; `coord.drive.apply_tranche_child_result` folds each one's
# graded completion back into the row. Once every child is terminal
# (`coord.drive.tranche_row_all_children_terminal`), this section does the
# coord-side half #4129 names: merge every `"done"` child's branch onto
# `base_sha` itself (no PR, no per-child review — there is nothing for `gh`
# to merge), run the repo's declared `integration_surfaces` regen ONCE
# across the merged tree, and report whether a genuine conflict (or a
# regen/check that itself fails) remains outside those surfaces — the
# signal `coord.dispatch.dispatch_tranche_integrator` uses to decide whether
# a single LLM integrator leg is needed at all. This module does the git
# work locally (the same local-checkout posture `coord.revalidate.
# local_repo_dir` already uses for `coord test`), not via `gh` — unlike a
# merge-queue `QueuedMerge` entry, a tranche child branch never has a PR to
# ask `gh` to merge.


def tranche_integration_branch_name(row: "TrancheRow") -> str:
    """The deterministic branch `merge_tranche_children` pushes the merged
    tree to, and that `coord.dispatch.dispatch_tranche_integrator` points a
    fallback LLM integrator leg's ``target_branch`` at (#4201).

    Derived from `row.id` alone — never stored on `TrancheRow` itself, for
    the same "recomputable, not a second place to drift" reason
    `coord.dispatch.tranche_child_branch_name` isn't stored on
    `TrancheChild` either (#2096).

    Raises ValueError if `row.id` is None.
    """
    if row.id is None:
        raise ValueError(
            "tranche_integration_branch_name: row.id is None — save the row "
            "(coord.state.save_tranche_row) before integrating its children"
        )
    return f"tranche-{row.id}-integrated"


@dataclass(frozen=True)
class TrancheMergeResult:
    """Outcome of :func:`merge_tranche_children` (#4201).

    ``ok`` is ``True`` only when every `"done"` child merged cleanly (or any
    conflict was confined to a declared `integration_surfaces` path and
    resolved by that surface's own `regen`/`check`), AND the resulting tree
    was pushed to :func:`tranche_integration_branch_name` and re-confirmed
    there afterward (#2096: derived from a post-push observation, never
    from the push subprocess's exit code alone).

    ``needs_integrator`` is ``True`` when a human/LLM-resolvable problem
    remains — a merge conflict touching at least one path NOT covered by a
    declared surface, or a surface's own `regen`/`check` command failing
    after a structurally clean merge — and partial progress (everything
    that *did* merge cleanly) has already been pushed to
    :func:`tranche_integration_branch_name` for
    :func:`coord.dispatch.dispatch_tranche_integrator` to continue from.
    ``False`` with ``ok=False`` means there is nothing sensible to hand an
    integrator at all (e.g. a child never reached `"done"`) — see
    ``detail``.

    ``unresolved_conflicts`` are the conflicted paths NOT covered by a
    declared surface that triggered the decline — empty when the failure
    was a regen/check command failing instead, or when nothing was
    attempted (`ok=False, needs_integrator=False`).

    ``integrated_sha`` is the pushed commit on success, else ``None``.
    ``detail`` is a human-readable reason (decline) or summary (success).
    """

    ok: bool
    needs_integrator: bool
    integrated_sha: str | None
    unresolved_conflicts: tuple[str, ...]
    detail: str


def _tranche_merge_tail(text: str, limit: int = 4000) -> str:
    """Trim *text* to its last *limit* characters — mirrors
    `coord.conflict_fix._surface_tail`'s bound on raw command output landing
    in a `TrancheMergeResult.detail`."""
    text = text.strip()
    return text[-limit:] if len(text) > limit else text


def _tranche_merge_run(
    args: "list[str] | str",
    *,
    cwd: Path,
    timeout: float,
    shell: bool = False,
) -> subprocess.CompletedProcess:
    """`subprocess.run` wrapper for every step of :func:`merge_tranche_children`
    — a `subprocess.TimeoutExpired`/`OSError` (routine for a `regen`/`check`
    command that can legitimately take a while) becomes a synthetic
    non-zero :class:`subprocess.CompletedProcess` instead of propagating,
    the same posture `coord.conflict_fix._surface_run` uses for its own
    mechanical surface resolution."""
    try:
        return subprocess.run(
            args, shell=shell, cwd=str(cwd),  # noqa: S602
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(
            args, 124, stdout="", stderr=f"timed out after {timeout}s: {e}",
        )
    except (subprocess.SubprocessError, OSError) as e:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr=str(e))


def _tranche_rev_parse(cwd: Path, ref: str) -> str | None:
    """Resolve *ref* to a full SHA in *cwd*, or ``None`` on any failure."""
    res = _tranche_merge_run(["git", "rev-parse", ref], cwd=cwd, timeout=60)
    if res.returncode != 0:
        return None
    sha = res.stdout.strip()
    return sha or None


def _tranche_conflicted_paths(worktree: Path) -> list[str] | None:
    """List files *worktree* currently reports as unmerged, or ``None`` on a
    subprocess failure (never on "no conflicts" — that is ``[]``)."""
    res = _tranche_merge_run(
        ["git", "diff", "--name-only", "--diff-filter=U"], cwd=worktree, timeout=60,
    )
    if res.returncode != 0:
        return None
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def _tranche_worktree_path(row: "TrancheRow") -> Path:
    """Throwaway worktree for one :func:`merge_tranche_children` attempt.

    Under ``~/.coord/`` — its own directory, separate from
    `coord.conflict_fix`'s `conflict-fix-surface-worktrees` and
    `coord.revalidate`'s revalidation worktrees, namespaced by repo/row so
    two rows (or a retried attempt on the same row) never collide.

    Imports `COORD_DIR` lazily, mirroring
    `coord.conflict_fix._surface_worktree_path` and
    `coord.revalidate.revalidation_worktree_path` — so a test's
    `monkeypatch.setattr("coord.state.COORD_DIR", ...)` actually takes
    effect here instead of reading this module's own import-time binding.
    """
    from coord.state import COORD_DIR  # noqa: PLC0415

    name = f"{row.repo_name}-{row.id}".replace("/", "-")
    return COORD_DIR / "tranche-integration-worktrees" / name


def _remove_tranche_worktree(repo_dir: Path, wt_path: Path) -> None:
    """Best-effort cleanup of *wt_path* — mirrors
    `coord.conflict_fix._remove_surface_worktree`'s belt-and-suspenders
    shape. Never raises; called from a ``finally`` block."""
    for args in (
        ["git", "worktree", "remove", "--force", str(wt_path)],
        ["git", "worktree", "prune"],
    ):
        _tranche_merge_run(args, cwd=repo_dir, timeout=60)
    shutil.rmtree(wt_path, ignore_errors=True)


def _push_tranche_integration_branch(
    wt_path: Path, branch: str, sha: str,
) -> tuple[bool, str]:
    """Push *sha* to :func:`tranche_integration_branch_name`'s *branch*, and
    re-confirm it landed via a fresh ``git ls-remote`` (#2096: never trust
    the push subprocess's exit code alone). Pushes the literal *sha* —
    not ``HEAD`` — so a caller can push a known-clean prior commit even when
    the worktree's current ``HEAD``/working tree is dirty from an in-progress
    regen attempt that failed partway.

    Returns ``(True, detail)`` once *branch* is CONFIRMED at *sha* on the
    remote, else ``(False, reason)``.
    """
    pushed = _tranche_merge_run(
        ["git", "push", "--force", "origin", f"{sha}:refs/heads/{branch}"],
        cwd=wt_path, timeout=180,
    )
    if pushed.returncode != 0:
        return False, f"push failed: {_tranche_merge_tail(pushed.stderr)}"
    confirm = _tranche_merge_run(
        ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
        cwd=wt_path, timeout=60,
    )
    remote_sha = confirm.stdout.split()[0] if confirm.stdout.strip() else None
    if confirm.returncode != 0 or not remote_sha:
        return False, "push reported success but the remote ref could not be re-confirmed afterward"
    if remote_sha != sha:
        return False, f"push reported success but {branch} now reads {remote_sha}, not the pushed {sha}"
    return True, f"pushed {sha} to {branch}"


def merge_tranche_children(
    row: "TrancheRow",
    config: "Config | None",
    *,
    local_repo_dir=None,
) -> TrancheMergeResult:
    """Merge every `"done"` child of *row* onto `row.base_sha`, run the
    repo's declared `integration_surfaces` regen ONCE across the result, and
    report whether a genuine conflict (or a failing regen/check) remains
    (#4129/#4201).

    Declines immediately (``ok=False, needs_integrator=False``) when: *row*
    has no children, any child is not yet terminal (checked via
    `coord.drive.tranche_row_all_children_terminal`, imported lazily to
    avoid a module cycle — the single implementation of "has every child
    reached a terminal state", not a re-derived copy), any child is
    `"failed"` (nothing sensible to integrate — a tranche's children can
    consume each other's new APIs, so a partial merge of only the survivors
    is not attempted), *config* is ``None``, or no local checkout for the
    repo is configured on this machine. None of these push anything —
    there is no partial progress worth handing an integrator.

    Otherwise, merges each `"done"` child's branch
    (`coord.dispatch.tranche_child_branch_name`) onto `base_sha`, in
    `issue_number` order, inside a throwaway worktree:

    - a clean merge commits automatically and the loop continues;
    - a conflict where every conflicted path is a declared
      `integration_surfaces` path takes the current (`--ours`) side as a
      placeholder, stages it, and commits — the declared surface is
      regenerated afterward, once, not per-child;
    - a conflict touching ANY path NOT covered by a declared surface aborts
      just that child's merge (prior children's commits stand) and stops the
      loop — whatever merged cleanly so far is pushed to
      :func:`tranche_integration_branch_name` so
      `coord.dispatch.dispatch_tranche_integrator` has real progress to
      continue from, and the result reports `needs_integrator=True` with the
      uncovered paths.

    If every child merged (directly or via a surface-covered placeholder),
    every declared `integration_surfaces` regen/check runs ONCE across the
    whole tree — not just the surfaces a conflict touched, since two
    children can each cleanly add to a generated artifact's SOURCE with no
    textual conflict yet still leave it stale. A `regen`/`check` failure at
    this point discards whatever that attempt left in the working tree and
    pushes the pre-regen (but fully child-merged) commit instead, also
    reporting `needs_integrator=True` with no uncovered conflict paths — the
    merge itself was clean, this is a build-time problem only a human/LLM
    leg can reasonably diagnose.

    Only once every step above succeeds does this push the final result to
    :func:`tranche_integration_branch_name` (confirmed, #2096) and report
    ``ok=True``.

    *local_repo_dir* defaults to :func:`coord.revalidate.local_repo_dir`
    (lazily imported to avoid a module-load cycle); injectable for tests.
    """
    if local_repo_dir is None:
        from coord.revalidate import local_repo_dir as _default_local_repo_dir  # noqa: PLC0415

        local_repo_dir = _default_local_repo_dir

    from coord.drive import tranche_row_all_children_terminal  # noqa: PLC0415

    if not row.children:
        return TrancheMergeResult(False, False, None, (), "row has no children")
    if not tranche_row_all_children_terminal(row):
        return TrancheMergeResult(
            False, False, None, (),
            "not every child has reached a terminal state yet",
        )
    failed = sorted(c.issue_number for c in row.children if c.state == "failed")
    if failed:
        return TrancheMergeResult(
            False, False, None, (),
            f"child issue(s) {failed} failed — nothing sensible to merge",
        )
    done_children = sorted(
        (c for c in row.children if c.state == "done"), key=lambda c: c.issue_number,
    )
    if not done_children:
        return TrancheMergeResult(False, False, None, (), "row has no done children")

    if config is None:
        return TrancheMergeResult(False, False, None, (), "no config available")
    repo_fn = getattr(config, "repo", None)
    repo_cfg = repo_fn(row.repo_name) if repo_fn is not None else None
    surfaces: list["IntegrationSurface"] = list(
        getattr(repo_cfg, "integration_surfaces", None) or []
    )
    declared_paths: set[str] = set()
    for surface in surfaces:
        declared_paths.update(surface.paths)

    integration_branch = tranche_integration_branch_name(row)

    repo_dir = local_repo_dir(config, row.repo_name)
    if repo_dir is None or not repo_dir.exists():
        return TrancheMergeResult(
            False, False, None, (), "no local repo checkout available on this machine",
        )

    fetched = _tranche_merge_run(
        ["git", "fetch", "origin", "--prune"], cwd=repo_dir, timeout=120,
    )
    if fetched.returncode != 0:
        return TrancheMergeResult(
            False, False, None, (),
            f"git fetch failed: {_tranche_merge_tail(fetched.stderr)}",
        )

    wt_path = _tranche_worktree_path(row)
    _remove_tranche_worktree(repo_dir, wt_path)
    try:
        wt_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return TrancheMergeResult(
            False, False, None, (), f"could not create worktree parent directory: {e}",
        )

    added = _tranche_merge_run(
        ["git", "worktree", "add", "--force", "--detach", str(wt_path), row.base_sha],
        cwd=repo_dir, timeout=120,
    )
    if added.returncode != 0:
        return TrancheMergeResult(
            False, False, None, (),
            f"could not create worktree at {row.base_sha!r}: "
            f"{_tranche_merge_tail(added.stderr)}",
        )

    def _abort() -> None:
        _tranche_merge_run(["git", "merge", "--abort"], cwd=wt_path, timeout=60)

    try:
        from coord.dispatch import tranche_child_branch_name  # noqa: PLC0415

        for child in done_children:
            child_branch = tranche_child_branch_name(row, child)
            merged = _tranche_merge_run(
                ["git", "merge", "--no-ff", f"origin/{child_branch}"],
                cwd=wt_path, timeout=120,
            )
            if merged.returncode == 0:
                continue

            conflicted = _tranche_conflicted_paths(wt_path)
            if not conflicted:
                _abort()
                return TrancheMergeResult(
                    False, False, None, (),
                    f"merging child #{child.issue_number} failed but reported "
                    "no conflicted paths",
                )
            uncovered = tuple(sorted(p for p in conflicted if p not in declared_paths))
            if uncovered:
                _abort()
                partial_sha = _tranche_rev_parse(wt_path, "HEAD")
                detail = (
                    f"merging child #{child.issue_number} conflicts outside "
                    f"declared integration_surfaces: {', '.join(uncovered)}"
                )
                if partial_sha:
                    ok, push_detail = _push_tranche_integration_branch(
                        wt_path, integration_branch, partial_sha,
                    )
                    detail += f"; {push_detail}" if ok else f"; partial progress not pushed: {push_detail}"
                return TrancheMergeResult(False, True, None, uncovered, detail)

            for path in conflicted:
                took = _tranche_merge_run(
                    ["git", "checkout", "--ours", "--", path], cwd=wt_path, timeout=60,
                )
                if took.returncode != 0:
                    _abort()
                    return TrancheMergeResult(
                        False, True, None, (),
                        f"could not take the base side of {path}: "
                        f"{_tranche_merge_tail(took.stderr)}",
                    )
                staged = _tranche_merge_run(
                    ["git", "add", "--", path], cwd=wt_path, timeout=60,
                )
                if staged.returncode != 0:
                    _abort()
                    return TrancheMergeResult(
                        False, True, None, (),
                        f"could not stage {path}: {_tranche_merge_tail(staged.stderr)}",
                    )

            commit = _tranche_merge_run(
                [
                    "git", "commit", "-m",
                    f"Merge child #{child.issue_number} (surface placeholder, "
                    "regen pending)",
                ],
                cwd=wt_path, timeout=120,
            )
            if commit.returncode != 0:
                _abort()
                return TrancheMergeResult(
                    False, True, None, (),
                    f"commit failed for child #{child.issue_number}: "
                    f"{_tranche_merge_tail(commit.stderr)}",
                )

        # Every child merged (cleanly, or via a surface-covered placeholder).
        # Capture this pre-regen sha so a regen/check failure below can fall
        # back to pushing exactly this known-clean state.
        merged_sha = _tranche_rev_parse(wt_path, "HEAD")
        if not merged_sha:
            return TrancheMergeResult(
                False, True, None, (),
                "every child merged, but could not read the resulting HEAD sha",
            )

        for surface in surfaces:
            regen = _tranche_merge_run(surface.regen, shell=True, cwd=wt_path, timeout=1800)
            if regen.returncode != 0:
                ok, push_detail = _push_tranche_integration_branch(
                    wt_path, integration_branch, merged_sha,
                )
                detail = f"regen command failed for {surface.paths}: {_tranche_merge_tail(regen.stdout + regen.stderr)}"
                detail += f"; {push_detail}" if ok else f"; partial progress not pushed: {push_detail}"
                return TrancheMergeResult(False, True, None, (), detail)
            for path in surface.paths:
                _tranche_merge_run(["git", "add", "--", path], cwd=wt_path, timeout=60)
            check = _tranche_merge_run(surface.check, shell=True, cwd=wt_path, timeout=1800)
            if check.returncode != 0:
                ok, push_detail = _push_tranche_integration_branch(
                    wt_path, integration_branch, merged_sha,
                )
                detail = f"check command failed for {surface.paths}: {_tranche_merge_tail(check.stdout + check.stderr)}"
                detail += f"; {push_detail}" if ok else f"; partial progress not pushed: {push_detail}"
                return TrancheMergeResult(False, True, None, (), detail)

        dirty = _tranche_merge_run(
            ["git", "status", "--porcelain"], cwd=wt_path, timeout=60,
        )
        if dirty.returncode != 0:
            ok, push_detail = _push_tranche_integration_branch(
                wt_path, integration_branch, merged_sha,
            )
            detail = f"could not observe working-tree state after regen: {_tranche_merge_tail(dirty.stderr)}"
            detail += f"; {push_detail}" if ok else f"; partial progress not pushed: {push_detail}"
            return TrancheMergeResult(False, True, None, (), detail)
        if dirty.stdout.strip():
            committed = _tranche_merge_run(
                ["git", "commit", "-am", "Regenerate declared integration_surfaces"],
                cwd=wt_path, timeout=120,
            )
            if committed.returncode != 0:
                ok, push_detail = _push_tranche_integration_branch(
                    wt_path, integration_branch, merged_sha,
                )
                detail = f"could not commit regenerated surfaces: {_tranche_merge_tail(committed.stderr)}"
                detail += f"; {push_detail}" if ok else f"; partial progress not pushed: {push_detail}"
                return TrancheMergeResult(False, True, None, (), detail)

        new_sha = _tranche_rev_parse(wt_path, "HEAD")
        if not new_sha:
            return TrancheMergeResult(
                False, True, None, (),
                "merged and regenerated, but could not read the new HEAD sha",
            )

        ok, push_detail = _push_tranche_integration_branch(wt_path, integration_branch, new_sha)
        if not ok:
            return TrancheMergeResult(False, True, None, (), push_detail)

        return TrancheMergeResult(
            True, False, new_sha, (),
            f"merged {len(done_children)} child(ren) onto {row.base_sha}, "
            f"ran {len(surfaces)} integration surface(s), {push_detail}",
        )
    finally:
        _remove_tranche_worktree(repo_dir, wt_path)


# ── Native tranche rows: the single closing PR (#4129 Phase 1, this slice
# #4202) ─────────────────────────────────────────────────────────────────
#
# The last step of the tranche flow: once `coord.dispatch.
# dispatch_tranche_test`'s Test leg has passed AND
# `coord.review.tranche_review_verdict` reports `approved=True` for all
# three bound review legs, open ONE PR for the integrated tree that
# closes every child issue it merged — #4129's "one PR closes every
# child" requirement, as opposed to today's only decomposition outcome (a
# serial chain, one PR per child). Unlike an ordinary `QueuedMerge` entry,
# a tranche integration branch never had its own PR before this point —
# the Test and review legs above all ran against the bare branch, not a
# PR diff — so this is the FIRST PR this row's branch ever gets.


def tranche_closing_pr_body(row: "TrancheRow") -> str:
    """Body for the single PR that closes every `"done"` child of *row*
    (#4129/#4202) — one `Closes #N` line per child issue, since GitHub
    only auto-closes an issue on merge when ITS OWN `Closes #N` keyword is
    present; a single combined line can't close more than one. Also
    carries a non-closing `Refs #N` back to the parent tranche issue
    itself (`row.issue_number`) — the decomposition tracking issue this
    row came from, not something this diff resolves on its own, so it
    must never pick up a closing keyword (mirrors
    `coord.review._find_or_open_pr`'s "work" vs. "mock-author"/`Refs`
    keyword distinction, for the same reason: only the issues this diff
    actually implements get `Closes`).

    Every child named here is expected to be `"done"` — the caller's job
    to guarantee by only calling this once `merge_tranche_children` has
    already reported `ok=True`, which itself declines outright the
    moment any child is `"failed"` (see that function's own docstring) —
    this reads `row.children` as given rather than re-deriving that
    precondition a second way.
    """
    lines = [
        f"Closes #{c.issue_number}"
        for c in sorted(row.children, key=lambda c: c.issue_number)
        if c.state == "done"
    ]
    lines.append("")
    lines.append(f"Refs #{row.issue_number}")
    lines.append("")
    lines.append(
        f"Automated PR opened by the coordinator for tranche row {row.id} "
        "— the single integration of every child issue above onto "
        f"`{row.base_sha}`. The capability-routed Test leg and all three "
        "bound review legs (recipe/behaviour/gates) already ran against "
        "this exact integrated tree before this PR opened."
    )
    return "\n".join(lines)


def open_tranche_closing_pr(
    row: "TrancheRow",
    config: "Config | None",
    *,
    test_passed: bool,
    review_verdict: "Mapping[str, object] | None",
    gh_ops: "GhOps | None" = None,
) -> dict | None:
    """Open (or find) the single PR for *row*'s integrated tree that
    closes every `"done"` child issue (#4129/#4202) — the LAST step of
    the tranche flow.

    *test_passed* and *review_verdict* (the dict `coord.review.
    tranche_review_verdict` returns) are the gate this function enforces
    itself: it raises `ValueError` unless *test_passed* is `True` AND
    *review_verdict* reports `"approved": True`. Nothing upstream of this
    function refuses on either condition on its own, so this is the one
    place the whole tranche flow actually checks "has the Test leg
    passed, and did all three bound review legs approve" before a PR can
    close every child issue. This is deliberately a raise, not the same
    `None` a missing-repo-config or `gh` failure below returns: those are
    environment problems a retry might clear on its own; an unmet gate is
    a caller bug (the caller must check readiness itself, same as
    `integrate_tranche_row`'s own precondition raises) and must not look
    identical to "retry me".

    Targets `tranche_integration_branch_name(row)` against the repo's
    `default_branch`, mirroring `coord.review._find_or_open_pr`'s
    find-or-create shape but for the multi-`Closes` body
    `tranche_closing_pr_body` builds instead — `_find_or_open_pr` itself
    only ever closes ONE issue, so it doesn't fit a tranche row.

    *gh_ops* defaults to the real `coord.github_ops` module — its
    `create_pr`/`find_pr_for_branch` free functions structurally satisfy
    `GhOps`, the same real implementation every other caller in this
    module defaults to; inject a stub in tests. `create_pr` itself
    already calls `find_pr_for_branch` internally and returns the
    existing PR idempotently when one is already open on this branch, so
    a retried call after a partial prior failure never opens a second PR
    for the same row.

    Returns `{"number": int, "url": str, "existed": bool}` on success, or
    `None` when *config* has no entry for `row.repo_name` (nothing to
    target) or the `create_pr` call itself raises — never propagates a
    `gh` failure to the caller, matching `_find_or_open_pr`'s own
    fail-safe contract.
    """
    if not test_passed or not isinstance(review_verdict, Mapping) or not review_verdict.get("approved"):
        raise ValueError(
            "open_tranche_closing_pr: refusing — test_passed="
            f"{test_passed!r}, review_verdict={review_verdict!r}; both the "
            "Test leg must have passed and tranche_review_verdict must "
            "report approved=True before the closing PR can open"
        )

    if gh_ops is None:
        from coord import github_ops as gh_ops  # noqa: PLC0415

    repo_fn = getattr(config, "repo", None)
    repo_cfg = repo_fn(row.repo_name) if repo_fn is not None else None
    if repo_cfg is None:
        return None

    try:
        return gh_ops.create_pr(
            repo_cfg.github,
            base=repo_cfg.default_branch,
            head=tranche_integration_branch_name(row),
            title=f"Tranche row {row.id}: {row.issue_title}",
            body=tranche_closing_pr_body(row),
        )
    except Exception:  # noqa: BLE001 — fail-safe: a gh failure must not raise
        return None


# ── Stacked-child rebase execution (#4489 tranche 3) ────────────────────────
#
# coord.branch_model.resolve_stacked_child_plan decides WHAT a stacked row's
# branch needs (land its parent's merge, restack onto the parent's new head,
# or unstack from an abandoned one); this section does it. There is no `gh`
# API for "replay this branch's own commits onto a new base, dropping
# everything up to a given sha" — a plain PR merge is not that operation —
# so this uses the same local-worktree-plus-push posture
# merge_tranche_children already established for this module's other
# locally-run git work.


_FULL_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


@dataclass(frozen=True)
class StackRebaseResult:
    """Outcome of :func:`apply_stacked_child_plan`.

    ``ok`` is True only once the rebased branch is pushed and the push is
    reconfirmed against the remote — never from the push subprocess's exit
    code alone. ``conflict`` is True only when the rebase itself produced a
    textual conflict, distinct from every other failure shape (no local
    checkout, a losing force-with-lease race), neither of which warrants
    dispatching a conflict-fix worker.

    ``content_identical`` is True when the row's own commits — the range
    strictly after the OLD parent sha, both before and after the rebase —
    hash to the same patch-id (``coord.github_ops.compute_patch_id``, the
    same #1475 content fingerprint every other rebase carry-forward in this
    module uses), i.e. the rebase replayed them byte-identical.
    ``reaffirmed_review_id`` names the review assignment this result
    re-pointed onto the new head when that held AND an approving review
    covered the pre-rebase head; ``None`` otherwise, including when
    ``content_identical`` is True but no such review existed to reaffirm.
    """

    ok: bool
    conflict: bool
    old_head_sha: str | None
    new_head_sha: str | None
    content_identical: bool
    reaffirmed_review_id: str | None
    detail: str


def _stack_rebase_worktree_path(repo_name: str, branch: str) -> Path:
    """Throwaway worktree for one stacked-child rebase attempt — its own
    directory under ``~/.coord/``, separate from this module's tranche-
    integration worktrees and `coord.conflict_fix`'s own, namespaced by
    repo/branch so two rows never collide."""
    from coord.state import COORD_DIR  # noqa: PLC0415

    name = f"{repo_name}-{branch}".replace("/", "-")
    return COORD_DIR / "stack-rebase-worktrees" / name


def _remove_stack_rebase_worktree(repo_dir: Path, wt_path: Path) -> None:
    """Best-effort cleanup of *wt_path*. Never raises; called from a
    ``finally`` block."""
    for args in (
        ["git", "worktree", "remove", "--force", str(wt_path)],
        ["git", "worktree", "prune"],
    ):
        _tranche_merge_run(args, cwd=repo_dir, timeout=60)
    shutil.rmtree(wt_path, ignore_errors=True)


def _reaffirm_stacked_review(
    *,
    assignment_id: str,
    branch: str,
    repo_github: str | None,
    target_branch: str,
    old_head_sha: str,
    new_head_sha: str,
    board,
    gh_ops: "GhOps | None",
) -> str | None:
    """Re-point the one approving review covering *old_head_sha* onto
    *new_head_sha*, when one exists — the carry-forward
    :func:`apply_stacked_child_plan` applies after a content-identical
    rebase, so a stacked row never needs a fresh review just because its
    parent landed, moved, or closed out from under it.

    ``None`` when no approval currently covers *old_head_sha* (nothing to
    carry forward — the ordinary review/re-review path is untouched) or
    the durable write fails. Fail-safe either way: the rebase itself has
    already succeeded by the time this runs, so this never undoes it — a
    review left un-reaffirmed just goes stale and is picked up by the
    ordinary re-review path instead.
    """
    from coord.state import record_review_reaffirm  # noqa: PLC0415

    probe = _ApprovalProbe(
        assignment_id=assignment_id, branch=branch, branch_head_sha=old_head_sha,
    )
    scan = scan_approved_reviews(probe, board, gh_ops)
    review = scan.review_assignment
    if review is None or getattr(review, "review_head_sha", None) != old_head_sha:
        return None
    new_patch_id = None
    if gh_ops is not None and repo_github:
        try:
            new_patch_id = gh_ops.get_branch_patch_id(repo_github, target_branch, branch)
        except Exception:  # noqa: BLE001 — best-effort; a missing patch-id
            # still lets the SHA-match path cover this on the very next read
            new_patch_id = None
    review_assignment_id = getattr(review, "assignment_id", None)
    if not review_assignment_id:
        return None
    try:
        record_review_reaffirm(
            review_assignment_id=review_assignment_id,
            new_head_sha=new_head_sha,
            new_patch_id=new_patch_id,
            reason=(
                "stacked-child rebase replayed this row's own commits "
                "byte-identical onto its parent's new base — reaffirmed "
                "without a re-review"
            ),
            actor="daemon",
            conflict_fix_only=None,
        )
    except Exception:  # noqa: BLE001 — fail-safe: leave the review to go
        # stale and fall through to the ordinary re-review path instead
        return None
    review.review_head_sha = new_head_sha
    review.review_patch_id = new_patch_id
    return review_assignment_id


def apply_stacked_child_plan(
    plan: "StackedChildPlan",
    *,
    assignment_id: str,
    repo_name: str,
    repo_github: str | None,
    branch: str,
    board,
    config: "Config | None",
    gh_ops: "GhOps | None" = None,
    local_repo_dir=None,
) -> StackRebaseResult:
    """Carry out *plan* (``coord.branch_model.resolve_stacked_child_plan``)
    against *branch*'s actual git history, in a throwaway local worktree.

    Rebases *branch* onto *plan.new_base_ref*, dropping every commit up to
    and including *plan.old_parent_sha* (``git rebase --onto``) — the one
    operation that drops a specific, already-known commit range regardless
    of whether those commits are independently reachable from the new
    base, which is what distinguishes this from an ordinary
    ``git pull --rebase``.

    On a clean rebase: pushes the result with
    ``--force-with-lease=<branch>:<old head>`` and reconfirms it against
    the remote; when the row's own commits — the delta between the OLD
    parent sha and the pre-rebase head, versus the delta between the NEW
    base and the post-rebase head — hash identically (the #1475 content
    fingerprint, scoped to just this row's own patches rather than the
    whole branch), also reaffirms any review that covered the pre-rebase
    head (:func:`_reaffirm_stacked_review`). Declines (``conflict=True``,
    no push attempted) the instant the rebase itself reports a textual
    conflict — the caller is responsible for routing that to a worker,
    never for resolving it here.

    *local_repo_dir* defaults to :func:`coord.revalidate.local_repo_dir`
    (lazily imported, mirrors :func:`merge_tranche_children`); injectable
    for tests. Declines gracefully (``ok=False, conflict=False``) when no
    local checkout for *repo_name* is configured on this machine.
    """
    if local_repo_dir is None:
        from coord.revalidate import local_repo_dir as _default_local_repo_dir  # noqa: PLC0415

        local_repo_dir = _default_local_repo_dir

    if config is None:
        return StackRebaseResult(False, False, None, None, False, None, "no config available")
    repo_dir = local_repo_dir(config, repo_name)
    if repo_dir is None or not repo_dir.exists():
        return StackRebaseResult(
            False, False, None, None, False, None,
            "no local repo checkout available on this machine",
        )

    fetched = _tranche_merge_run(["git", "fetch", "origin", "--prune"], cwd=repo_dir, timeout=120)
    if fetched.returncode != 0:
        return StackRebaseResult(
            False, False, None, None, False, None,
            f"git fetch failed: {_tranche_merge_tail(fetched.stderr)}",
        )

    wt_path = _stack_rebase_worktree_path(repo_name, branch)
    _remove_stack_rebase_worktree(repo_dir, wt_path)
    try:
        wt_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return StackRebaseResult(
            False, False, None, None, False, None,
            f"could not create worktree parent directory: {e}",
        )

    added = _tranche_merge_run(
        ["git", "worktree", "add", "--force", "--detach", str(wt_path), f"origin/{branch}"],
        cwd=repo_dir, timeout=120,
    )
    if added.returncode != 0:
        return StackRebaseResult(
            False, False, None, None, False, None,
            f"could not create worktree at origin/{branch}: "
            f"{_tranche_merge_tail(added.stderr)}",
        )

    try:
        old_head_sha = _tranche_rev_parse(wt_path, "HEAD")
        if not old_head_sha:
            return StackRebaseResult(
                False, False, None, None, False, None,
                "could not resolve the branch's current head sha",
            )

        base_ref = (
            plan.new_base_ref if _FULL_SHA_RE.match(plan.new_base_ref)
            else f"origin/{plan.new_base_ref}"
        )
        new_base_sha = _tranche_rev_parse(wt_path, base_ref)
        if not new_base_sha:
            return StackRebaseResult(
                False, False, old_head_sha, None, False, None,
                f"could not resolve new base ref {base_ref!r}",
            )

        rebased = _tranche_merge_run(
            ["git", "rebase", "--onto", new_base_sha, plan.old_parent_sha],
            cwd=wt_path, timeout=300,
        )
        if rebased.returncode != 0:
            _tranche_merge_run(["git", "rebase", "--abort"], cwd=wt_path, timeout=60)
            return StackRebaseResult(
                False, True, old_head_sha, None, False, None,
                f"git rebase --onto {new_base_sha} {plan.old_parent_sha} "
                f"conflicted: {_tranche_merge_tail(rebased.stdout + rebased.stderr)}",
            )

        new_head_sha = _tranche_rev_parse(wt_path, "HEAD")
        if not new_head_sha:
            return StackRebaseResult(
                False, False, old_head_sha, None, False, None,
                "rebase succeeded but could not read the new HEAD sha",
            )

        content_identical = False
        old_diff = _tranche_merge_run(
            ["git", "diff", plan.old_parent_sha, old_head_sha], cwd=wt_path, timeout=120,
        )
        new_diff = _tranche_merge_run(
            ["git", "diff", new_base_sha, new_head_sha], cwd=wt_path, timeout=120,
        )
        if old_diff.returncode == 0 and new_diff.returncode == 0:
            from coord.github_ops import compute_patch_id  # noqa: PLC0415

            old_patch_id = compute_patch_id(old_diff.stdout)
            new_patch_id = compute_patch_id(new_diff.stdout)
            content_identical = bool(old_patch_id) and old_patch_id == new_patch_id

        pushed = _tranche_merge_run(
            ["git", "push", f"--force-with-lease={branch}:{old_head_sha}",
             "origin", f"HEAD:{branch}"],
            cwd=wt_path, timeout=180,
        )
        if pushed.returncode != 0:
            return StackRebaseResult(
                False, False, old_head_sha, None, content_identical, None,
                f"push failed: {_tranche_merge_tail(pushed.stderr)}",
            )

        confirm = _tranche_merge_run(
            ["git", "ls-remote", "origin", f"refs/heads/{branch}"], cwd=wt_path, timeout=60,
        )
        remote_sha = confirm.stdout.split()[0] if confirm.stdout.strip() else None
        if confirm.returncode != 0 or not remote_sha:
            return StackRebaseResult(
                False, False, old_head_sha, None, content_identical, None,
                "push reported success but the remote ref could not be "
                "re-confirmed afterward",
            )
        if remote_sha != new_head_sha:
            return StackRebaseResult(
                False, False, old_head_sha, None, content_identical, None,
                f"push reported success but {branch} now reads {remote_sha}, "
                f"not the pushed {new_head_sha}",
            )

        reaffirmed_id = None
        if content_identical:
            reaffirmed_id = _reaffirm_stacked_review(
                assignment_id=assignment_id,
                branch=branch,
                repo_github=repo_github,
                target_branch=plan.target_branch,
                old_head_sha=old_head_sha,
                new_head_sha=new_head_sha,
                board=board,
                gh_ops=gh_ops,
            )

        detail = (
            f"rebased {branch} onto {new_base_sha} (dropping commits up to "
            f"{plan.old_parent_sha}), pushed {new_head_sha}"
        )
        if reaffirmed_id:
            detail += f"; reaffirmed review {reaffirmed_id}"
        return StackRebaseResult(
            True, False, old_head_sha, new_head_sha, content_identical, reaffirmed_id, detail,
        )
    finally:
        _remove_stack_rebase_worktree(repo_dir, wt_path)
