"""Auto-loop: drive the review → fix → re-review cycle until clean.

When a **review** assignment completes with a verdict of ``request-changes``,
this module dispatches a fix worker on the same branch with the reviewer's
findings as the briefing.  When the fix worker finishes, the normal review
dispatch machinery (reconcile / notify) fires another review automatically —
creating a closed loop.

The loop terminates when:
  - A review approves the changes (verdict = ``approve``)
  - The iteration count hits ``pipeline.max_review_iterations``
  - A fix worker fails to dispatch — no configured machine is both capable
    of the repo and actually reachable right now (#3208: an unreachable
    ORIGINAL worker machine alone no longer stops this — see
    ``coord.dispatch.select_fix_machine``, which falls back to another
    capable, reachable machine first and names every machine it tried when
    none is usable)

Config (coordinator.yml)::

    pipeline:
      auto_loop: true            # default true
      max_review_iterations: 3   # default 3

Integration:
  Called from ``coord.notify.run()`` after review completion transitions are
  posted.  ``run_for_review_transition`` loads the board, processes the review,
  saves if a fix was dispatched, and returns a list of :class:`LoopAction`
  for logging.

Data model:
  ``Assignment.review_iteration`` tracks the fix-round number.  The original
  work assignment has ``review_iteration=0``.  Each fix worker gets the
  previous worker's iteration + 1.  When the auto-loop sees a review that
  requests changes and the reviewed work's ``review_iteration >=
  max_review_iterations``, it posts a notice to GitHub and stops.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import dataclass

import httpx

from coord import sql
from coord.config import Config
from coord.db import is_lock_contention_error
from coord.dispatch import (
    AGENT_PORT,
    ASSIGN_POST_TIMEOUT_SECS,
    fix_leg_should_run_as_workflow,
)
from coord.failure_classifier import classify_failure
from coord import github_ops
from coord.models import (
    SEALED_PATH_AUTHOR_TYPES,
    WORK_LIKE_TYPES,
    Assignment,
    Board,
    effective_issue_number,
)
from coord.review import (
    CeilingModelDecision,
    ReviewFindings,
    authoritative_review_counts,
    ceiling_continue_override_pending,
    ceiling_model_decision_enabled,
    classify_blocking_evidence,
    decide_ceiling_action,
    dispatch_review,
    extract_nits_section,
    maybe_scoped_review_for_completed_fix,
    mechanical_gate_kind,
    needs_redesign_escalation,
    newest_done_work_leg,
    parse_review_from_agent,
    parse_review_from_log,
    record_ceiling_continue_override_consumed,
    record_unparseable_treated_as_blocking,
    review_could_have_seen_head,
    superseding_work_leg,
)
from coord.board_service import read_board, write_board
from coord.state import record_dispatched_assignment
from coord.test_author import TEST_AUTHOR_SYSTEM_PROMPT, test_author_deny_commands

log = logging.getLogger(__name__)


# #1176 review: every assignment ``type`` value ``_dispatch_fix`` can emit,
# kept in sync with the ``fix_type`` mapping in that function. Exposed so
# ``coord.notify``'s fix-completion detector doesn't hardcode ``"work"`` and
# silently miss a newer fix-dispatch type — the same class of bug as #1141
# ("test-author was never added to WORK_LIKE_TYPES").
#
# #2302: "mock-author" (Gate A) is the same class of bug repeating — a
# request-changes fix for a mock-author row dispatched as plain "work",
# which trips coord/review.py's sealed-path tamper rule on every round
# (the fix worker isn't authorized to write tests/acceptance/ms-NN/, but
# that's exactly where the diff has to land) until max_review_iterations
# burns out. `_dispatch_fix` derives `fix_type` from
# ``coord.models.SEALED_PATH_AUTHOR_TYPES`` rather than a hardcoded string
# so this set — and this one — never drift from it again.
FIX_DISPATCH_TYPES: frozenset[str] = frozenset({"work"}) | SEALED_PATH_AUTHOR_TYPES


# Every :class:`LoopAction` kind whose production means the in-memory board was
# mutated and must be written back.  A fix was dispatched (new assignment row),
# an approve was parsed (so ``review_verdict`` is persisted for the merge gate,
# #253), an advisory-only review advanced the pipeline (#476 — ``review_verdict``
# flips to approve + ``review_state="done"`` so the merge gate unblocks; without
# this the gate suppresses the fix but the advance is never persisted and the PR
# silently can't merge), the work was found terminal (#522), (#1663) a
# request-changes verdict was propagated onto the parent row without a fix
# dispatch, or (#4002) a request-changes verdict against an already-approved
# head was recorded on the review row (non-blocking, no fix round) rather
# than discarded. ``rework_refused`` (#4134) belongs here too: by the time
# ``may_dispatch_rework`` refuses, ``propagate_review_verdict`` has already
# written ``review.review_verdict``/``work.review_state`` onto the board —
# same "mutates, no dispatch" shape as ``terminal_skip``.
#
# #1622: module-level rather than a local in ``_run_for_review_transition``
# because ``coord fix`` is now a second caller of
# :func:`process_review_completion` and has the same persist obligation.  Two
# copies of this tuple is exactly the drift shape #1601/#1624 keep hitting.
PERSIST_ACTION_KINDS: tuple[str, ...] = (
    "fix_dispatched", "approved", "approved_with_nits", "terminal_skip",
    "verdict_propagated", "finisher_dispatched", "superseded_by_approval",
    "rework_refused",
)


# ── Action reporting ──────────────────────────────────────────────────────────

@dataclass
class LoopAction:
    """One step taken by the auto-loop, for logging and test assertions."""

    kind: str
    """One of:
    - ``"fix_dispatched"``     — a fix worker was dispatched
    - ``"approved"``           — review approved; no further action needed
    - ``"approved_with_nits"`` — review said request-changes but flagged no
                                 blocking findings (#476); pipeline advanced and
                                 no fix dispatched
    - ``"max_iterations"``     — loop stopped; user intervention required
    - ``"no_findings"``        — log had no structured REVIEW_VERDICT block
    - ``"no_work_found"``      — could not locate the work assignment on the board
    - ``"disabled"``           — auto_loop is disabled in config
    - ``"review_dispatched"``  — a re-review was dispatched after a fix worker completed
    - ``"iteration_cap_hit"``  — fix.review_iteration >= max_review_iterations;
                                 not dispatching another review
    - ``"terminal_skip"``      — the work's issue is already closed or its PR is
                                 already merged; no fix/review dispatched (#522)
    - ``"interactive_skip"``   — the fix was an interactive (claude-pty) session;
                                 its re-review is human-attended, so no headless
                                 review was dispatched (#555)
    - ``"test_gate_held"``     — pipeline.default_gates orders test before review
                                 and the fix's test verdict isn't in yet
                                 (``running``/``None``/``failed``); review_state
                                 was set to ``"pending"`` so
                                 ``dispatch_pending_reviews`` picks it up once a
                                 ``passed``/``skipped`` verdict lands (#1612)
    - ``"verdict_propagated"`` — #1663: the ``request-changes`` verdict was
                                 written onto the parent work row but NO fix
                                 worker was dispatched, because the caller asked
                                 for bookkeeping only (``dispatch_fixes=False``
                                 — the daemon drain, which must never spawn a
                                 fix worker; #476/#477)
    - ``"needs_redesign"``     — #3721: the SAME structurally-unfixable
                                 mechanical gate (sealed-path, breaking public
                                 API) fired twice in a row for this issue; the
                                 issue was parked with a durable escalation
                                 instead of dispatching another fix round
    - ``"fix_round_ceiling_blocked"`` — #3756: this (repo, issue)'s drive-queue
                                 row already gave up on the #2972 fix-round
                                 ceiling (``STATE_BLOCKED`` with a permanent
                                 reason); no fix worker was dispatched even
                                 though ``max_review_iterations`` had budget
                                 left, because that counter is a SEPARATE
                                 budget from the drive-queue's
    - ``"finisher_dispatched"`` — #3835 Trigger A: request-changes with an
                                 explicitly empty blocking section (the same
                                 condition `"approved_with_nits"` handles)
                                 was routed to a bounded finisher leg instead,
                                 because this repo opted in; the nits get
                                 applied directly rather than discarded as an
                                 advisory comment. This is still an ordinary
                                 fix round (same `_work_is_terminal`/fix-round-
                                 ceiling guards as any other fix dispatch) —
                                 it completes into the normal re-review cycle
                                 like any other fix leg, since
                                 `coord.board_doctor_permissions.
                                 finisher_self_bless` has no caller yet
                                 (#3834)
    - ``"rework_refused"``     — #4134: ``coord.drive_queue.
                                 may_dispatch_rework`` refused — the live
                                 PR/row state already answers "nothing left
                                 to rework" (merged/closed, a `done` row,
                                 ancestor branch, a repeated already-done
                                 verdict, or the non-convergence latch); no
                                 fix worker was dispatched
    """
    assignment_id: str | None
    detail: str = ""


# ── Terminal-state guard (#522) ───────────────────────────────────────────────

def _work_is_terminal(
    work: Assignment,
    config: Config,
    *,
    cache: dict | None = None,
) -> bool:
    """True when *work* is already done on GitHub and must not be re-dispatched.

    Thin Assignment/Config-shaped wrapper over
    :func:`coord.github_ops.work_is_terminal` (the shared chokepoint guard,
    #522) — resolves the repo's GitHub slug and delegates.  Fail-open.

    #2639: derives ``trust_issue_closed`` from *work*'s own ``type`` via
    :func:`coord.models.trust_issue_closed_for` rather than trusting
    ``work_is_terminal``'s ``True`` default — this wrapper is reached by the
    #522 fix-dispatch and re-review-dispatch guards for reviews of ANY
    :data:`coord.models.WORK_LIKE_TYPES` row (#1574), including
    test-author/mock-author, whose ``issue_number`` is a milestone tracking
    issue rather than their own deliverable.
    """
    repo = config.repo(work.repo_name)
    if repo is None or not repo.github:
        return False

    from coord import github_ops  # noqa: PLC0415
    from coord.models import trust_issue_closed_for  # noqa: PLC0415

    return github_ops.work_is_terminal(
        repo.github,
        work.issue_number,
        work.branch,
        cache=cache,
        trust_issue_closed=trust_issue_closed_for(work.type),
    )


# ── Core logic ────────────────────────────────────────────────────────────────

def _load_review_findings(
    review: Assignment,
    log_path: str | None,
    machine_host: str | None,
    repo_github: str | None = None,
) -> ReviewFindings | None:
    """Resolve a reviewer's structured findings.

    Resolution order, cheapest first:
    1. **DB cache** — `notify` (or `report-result --body-file`) populates
       `review_findings` on the row.  Hit means zero I/O.
    2. **Local log file** — works when the review ran on this machine.
    3. **Agent HTTP `/logs/<id>`** — fetches the worker's full log
       from the remote agent (claude -p reviews on another machine).
    4. **GitHub message bus** — when `repo_github` is supplied, recover the
       findings posted to the issue under a `coord:review-findings` marker.
       This is the cross-machine path for INTERACTIVE (claude-pty) reviews,
       which have no parseable log and may not be in this machine's DB.

    Returns `None` only when ALL sources fail.
    """
    # 1. DB cache — fastest.
    if review.assignment_id:
        try:
            from coord.state import load_assignment_review_findings  # noqa: PLC0415
            cached = load_assignment_review_findings(review.assignment_id)
        except Exception as exc:  # noqa: BLE001
            log.debug(
                "auto_loop: DB cache lookup failed for %s: %s",
                review.assignment_id, exc,
            )
            cached = None
        if cached is not None:
            verdict, body = cached
            return ReviewFindings(verdict=verdict, body=body)

    # 2. Local log file.
    findings = parse_review_from_log(log_path) if log_path else None
    if findings is not None:
        return findings

    # 3. Agent HTTP fallback.
    if machine_host:
        try:
            findings = parse_review_from_agent(machine_host, review.assignment_id or "")
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "auto_loop: failed to fetch review log from agent %s for %s: %s",
                machine_host, review.assignment_id, exc,
            )
            findings = None
        if findings is not None:
            return findings

    # 4. GitHub message bus — works on ANY machine (no shared DB / local log
    #    needed).  Interactive (claude-pty) reviews post their full body to the
    #    issue under a `coord:review-findings` marker via `--body-file`; recover
    #    it here when the review ran elsewhere.  This is the cross-machine path.
    issue_number = getattr(review, "issue_number", None)
    if repo_github and issue_number and review.assignment_id:
        try:
            from coord.review import fetch_review_findings_from_github  # noqa: PLC0415
            gh_findings = fetch_review_findings_from_github(
                repo_github, int(issue_number), review.assignment_id,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug(
                "auto_loop: GitHub findings fetch failed for %s: %s",
                review.assignment_id, exc,
            )
            gh_findings = None
        if gh_findings is not None:
            return gh_findings

    return findings


def process_review_completion(
    review: Assignment,
    board: Board,
    config: Config,
    *,
    log_path: str | None = None,
    machine_host: str | None = None,
    http_client: httpx.Client | None = None,
    terminal_cache: dict | None = None,
    dispatch_fixes: bool = True,
    override_machine: str | None = None,
) -> list[LoopAction]:
    """Process a completed review assignment through the auto-loop.

    *override_machine* (#3208, from ``coord fix --machine``) is forwarded to
    :func:`_dispatch_fix_for_review` when a fix is dispatched; it has no
    effect on any other outcome (approve, max-iterations, terminal-skip,
    ...).

    Parses the reviewer's verdict (local log or agent HTTP fallback when
    *machine_host* is supplied), then either:

    - Returns an ``approved`` action (no side effects) if verdict is
      ``approve``.
    - Dispatches a fix worker (mutates *board*) if verdict is
      ``request-changes`` and the iteration limit has not been reached.
    - Posts a GitHub notice and returns a ``max_iterations`` action when the
      loop has run too many times.

    The caller is responsible for persisting the board after this returns.

    **#1663 —** *dispatch_fixes* is the bookkeeping/dispatch seam.  With
    ``dispatch_fixes=False`` every verdict-determination step still runs (the
    #476 approve-with-nits gate, the #1456 fail-closed rule, the
    ``review_verdict`` capture) and the verdict is still propagated onto the
    parent work row via :func:`propagate_review_verdict` — but a genuine
    ``request-changes`` returns ``verdict_propagated`` instead of entering
    :func:`_dispatch_fix_for_review`.  No metered worker is ever spawned.  This
    is what the daemon drain calls: the drain's responsibility table puts the
    parent-row write squarely in the "bookkeeping, no race, no cost if
    repeated" class and fix dispatch squarely outside it, and before #1663 the
    only way to get the former was to accept the latter.
    """
    if not config.pipeline.auto_loop:
        return [LoopAction(kind="disabled", assignment_id=review.assignment_id)]

    _rg = None
    try:
        _rc = config.repo(review.repo_name)
        _rg = _rc.github if _rc is not None else None
    except Exception:  # noqa: BLE001
        _rg = None
    findings = _load_review_findings(review, log_path, machine_host, repo_github=_rg)
    if findings is None:
        log.debug(
            "auto_loop: no structured REVIEW_VERDICT for %s (log=%r, host=%r) — skipping",
            review.assignment_id, log_path, machine_host,
        )
        return [LoopAction(
            kind="no_findings",
            assignment_id=review.assignment_id,
            detail=(
                f"No structured review output (log={log_path!r}, host={machine_host!r})"
            ),
        )]

    # #253: persist the parsed verdict on the review assignment so the merge
    # gate can refuse to merge work whose review hasn't approved.
    review.review_verdict = findings.verdict

    if findings.verdict == "request-changes":
        # #4002: an approve on the current head is final. If some OTHER
        # review already approved the EXACT commit `review` reviewed
        # (`review.review_head_sha`), this request-changes must not reopen
        # the item — no fix round, no `fix_rounds` increment. The merge
        # gate's own `scan_approved_reviews` already reports this head
        # approved regardless of what happens below (it only ever hunts
        # for A matching approve in the chain, never the chain's "latest"
        # verdict) — this is the OTHER half: making the fix loop ask the
        # SAME question (`coord.merge_queue.head_already_approved`, #2096)
        # instead of reaching the opposite conclusion from identical data,
        # which is exactly how quadraui#2356's fix round 2 got dispatched
        # against an already-approved commit.
        work_for_gate = (
            board.find_by_id(review.review_of_assignment_id)
            if review.review_of_assignment_id
            else None
        )
        if (
            work_for_gate is not None
            and review.review_head_sha
            and _head_already_approved_elsewhere(review, work_for_gate, board)
        ):
            _post_superseded_by_approval_notice(review, work_for_gate, config)
            return [LoopAction(
                kind="superseded_by_approval",
                assignment_id=review.assignment_id,
                detail=(
                    f"Review verdict: request-changes on commit "
                    f"{review.review_head_sha[:12]} — but that exact commit "
                    "already has an approving review elsewhere in this "
                    "item's work chain (#4002: an approve on the current "
                    "head is final). Findings recorded as non-blocking; no "
                    "fix round dispatched, work row left approved."
                ),
            )]

    if findings.verdict == "approve":
        return _advance_pipeline(
            review, board, config,
            kind="approved",
            detail="Review verdict: approve — pipeline advancing",
        )

    # verdict == "request-changes". #476 decision gate: a request-changes
    # verdict that flags NO blocking findings — only non-blocking observations
    # or nits — must NOT trigger another fix+review cycle. Doing so churns an
    # already-correct PR over cosmetic suggestions and burns the session budget
    # (the 2026-06-11 #532 incident: 3 real fix rounds, then a 4th round
    # dispatched over a single cosmetic one-liner the reviewer itself counted
    # as non-blocking). Treat advisory-only request-changes as approve-with-
    # nits: advance the pipeline, surface the nits, and do not dispatch a fix.
    #
    # #1456 (CRITICAL, fails open): this gate used to fire on
    # `parsed_any and not bool(blocking)`, which treated `blocking=None`
    # ("could not determine") identically to `blocking=0` ("reviewer raised
    # nothing blocking") — opposite meanings needing opposite defaults. On
    # #1445 a reviewer's well-formed prose `request-changes` was rewritten to
    # `approve` and marked merge-ready because the *nits* bucket happened to
    # parse as 0 (satisfying `parsed_any`) while *blocking* parsed as None.
    # The evidence standard now lives in `classify_blocking_evidence`
    # and is fail-closed: no positive evidence ⇒ the reviewer's verdict stands.
    # `authoritative_review_counts` is the same marker-first source
    # `classify_blocking_evidence` reads internally (#3833) — using it here
    # too keeps these logged/recorded numbers from ever disagreeing with the
    # gate decision they are explaining.
    blocking, nonblocking, nits = authoritative_review_counts(
        findings.body, assignment_id=review.assignment_id,
    )
    evidence = classify_blocking_evidence(
        findings.body, assignment_id=review.assignment_id,
    )
    if evidence.confirmed_absent:
        # Trigger A (#3835): before falling through to the #476 override
        # below (which silently discards the nits as an advisory comment,
        # applying nothing), give an opted-in repo a chance to actually
        # apply them via a bounded, self-blessing finisher leg instead.
        # `dispatch_nit_only_finisher` is a plain, synchronously-called
        # function — not the `StuckRow` sweep's `ALLOWLIST`/
        # `AUTO_DISPATCHERS` machinery, which fires on a different
        # schedule off different data. It returns `False` with zero side
        # effects for every reason the tier may not apply here (off
        # fleet-wide, not opted in for this repo, a finisher/fix-it/drive
        # session already in flight, no capable machine) — on `False` this
        # falls through to the existing override logic completely
        # unchanged, so tier-off behavior stays byte-for-byte identical to
        # before #3835. Gated on `dispatch_fixes` for the same reason
        # `_dispatch_fix_for_review` below is: the daemon drain (#1663) is
        # not allowed to spawn any worker, finisher legs included.
        #
        # A finisher leg is still an ordinary fix round against the
        # reviewed work row, so it owes that row the exact same #522/#3756
        # guards `_dispatch_fix_for_review` applies below — skipping them
        # here would let a finisher leg re-dispatch onto already-merged
        # work, or blow straight through a drive-queue row that already
        # gave up on the #2972 fix-round ceiling.
        #
        # `dispatch_nit_only_finisher` additionally enforces a per-repo
        # capacity cap (#3837) that `_dispatch_fix_for_review`'s own
        # ordinary fix dispatch below does not — an opted-in repo already
        # at capacity falls through to the #476 approve-with-nits gate
        # instead of a finisher leg, while an ordinary ``request-changes``
        # with real blocking findings always gets its fix-it leg
        # regardless of how many other legs the repo already has running.
        # This asymmetry is intentional, not an oversight: a finisher leg
        # is optional convenience work the fleet chose to opt into, so it
        # is the one capped when the repo is busy; a genuine fix for real
        # blocking findings is not optional in the same way.
        work: Assignment | None = None
        if review.review_of_assignment_id:
            work = board.find_by_id(review.review_of_assignment_id)

        if work is not None and dispatch_fixes and not _work_is_terminal(
            work, config, cache=terminal_cache,
        ):
            from coord.board_doctor_policy import dispatch_nit_only_finisher  # noqa: PLC0415
            from coord.drive_queue import fix_round_ceiling_blocked_for_issue  # noqa: PLC0415

            ceiling_blocked = fix_round_ceiling_blocked_for_issue(
                work.repo_name, work.issue_number,
            )
            if ceiling_blocked:
                log.warning(
                    "auto_loop: Trigger A (#3835) skipped for review %s — "
                    "%s#%s's drive-queue row already gave up on the #2972 "
                    "fix-round ceiling; falling through to the #476 "
                    "approve-with-nits gate instead of dispatching a "
                    "finisher leg",
                    review.assignment_id, work.repo_name, work.issue_number,
                )
            else:
                nit_text = extract_nits_section(findings.body)
                if dispatch_nit_only_finisher(
                    review.repo_name, review.issue_number, board, config,
                    evidence=(
                        f"request-changes with blocking={blocking} "
                        f"nonblocking={nonblocking} nits={nits}",
                    ),
                    nits=(nit_text,) if nit_text else (),
                    http_client=http_client,
                ):
                    log.info(
                        "auto_loop: Trigger A (#3835) routed review %s to a "
                        "finisher leg instead of the #476 approve-with-nits "
                        "gate — blocking=%r nonblocking=%r nits=%r",
                        review.assignment_id, blocking, nonblocking, nits,
                    )
                    # Mirrors `_dispatch_fix_for_review`'s own bookkeeping:
                    # the parent work row must read `request-changes`, not
                    # the #476 override's `approve` — a finisher leg is
                    # still an active fix round, not a merge-ready approval.
                    # No merge-queue refresh: request-changes can never
                    # satisfy `has_approved_review`.
                    propagate_review_verdict(
                        review, board, config, refresh_merge_queue=False,
                    )
                    return [LoopAction(
                        kind="finisher_dispatched",
                        assignment_id=review.assignment_id,
                        detail=(
                            "Review requested changes but its blocking "
                            f"section was explicitly empty (nonblocking="
                            f"{nonblocking}, nits={nits}) — routed to a "
                            "finisher leg (#3835 Trigger A) to apply the "
                            "nits directly instead of discarding them via "
                            "the #476 approve-with-nits gate"
                        ),
                    )]

        # log.warning, not info: this is the coordinator overriding a human-
        # readable rejection. It must be conspicuous in the log, and it is
        # additionally recorded on the assignment (below) and posted to GitHub.
        log.warning(
            "auto_loop: OVERRIDING reviewer verdict for review %s — "
            "request-changes with an explicitly empty blocking section "
            "(blocking=%r nonblocking=%r nits=%r); advancing as approve-with-"
            "nits per the #476 gate, not dispatching a fix",
            review.assignment_id, blocking, nonblocking, nits,
        )
        # The merge gate keys off review_verdict; record approve so the nits
        # don't block the merge. The nits remain visible in the review comment
        # already posted to the PR, plus the advisory notice below.
        #
        # #1456: never *silently* rewrite a verdict — preserve the reviewer's
        # own verdict alongside the override plus the counts that justified it,
        # so an audit can always tell a reviewer approval from a coordinator
        # one.
        override_reason = (
            f"#476 approve-with-nits gate: blocking={blocking} "
            f"nonblocking={nonblocking} nits={nits}"
        )
        review.review_verdict_original = findings.verdict
        review.review_verdict_override_reason = override_reason
        review.review_verdict = "approve"
        # #1956: this IS a coordinator override of the reviewer's own
        # verdict — stamp the same provenance a human relaying an override
        # via `coord report-result --verdict-source overridden` would carry,
        # so this automatic path and a manual one read identically at every
        # surface that shows verdict_source, instead of only the manual path
        # being auditable.
        review.verdict_source = "overridden"
        review.verdict_source_reason = override_reason
        _record_verdict_override(
            review, board,
            original_verdict=findings.verdict,
            blocking=blocking, nonblocking=nonblocking, nits=nits,
        )
        _post_advisory_nits_notice(
            review, board, config, nonblocking, nits,
            original_verdict=findings.verdict,
        )
        return _advance_pipeline(
            review, board, config,
            kind="approved_with_nits",
            detail=(
                "Review requested changes but its blocking section was "
                f"explicitly empty (nonblocking={nonblocking}, nits={nits}) — "
                "advancing as approve-with-nits (reviewer verdict preserved in "
                "review_verdict_original); no fix dispatched"
            ),
        )

    if blocking is None:
        # The common case now: the reviewer wrote prose with no recognisable
        # blocking section. Fail closed and say so, so the operator can see
        # *why* a fix round was dispatched rather than the gate firing.
        log.info(
            "auto_loop: could not determine a blocking-finding count for review "
            "%s (blocking=None nonblocking=%r nits=%r) — honouring the "
            "reviewer's request-changes verdict (#1456 fail-closed)",
            review.assignment_id, nonblocking, nits,
        )
        if evidence.fail_closed_unparseable:
            # One increment == one review that genuinely burned a fix+review
            # round because neither the prose nor a trustworthy self-reported
            # marker confirmed the blocking section empty (#3838). Recorded
            # here, at the decision site, not inside the pure
            # `classify_blocking_evidence` predicate — an audit script replays
            # that predicate over historical rows and must not inflate this
            # count on every scan.
            record_unparseable_treated_as_blocking(
                assignment_id=review.assignment_id,
                excerpt=findings.body[:200],
            )

    # Genuine blocking findings (or counts unparseable) → dispatch a fix worker.
    if not dispatch_fixes:
        # #1663: the caller (the daemon drain) is explicitly not allowed to
        # spawn a fix worker — that is the #476/#477 blast radius. Do the
        # bookkeeping half anyway so the work row says `request-changes`
        # instead of lying about being `dispatched` with no verdict: a drive,
        # a human, or the #1441 stalled sweep can then act on a legible row.
        # No merge-queue refresh — a request-changes row can never satisfy
        # `has_approved_review`.
        work = propagate_review_verdict(
            review, board, config, refresh_merge_queue=False,
        )
        return [LoopAction(
            kind="verdict_propagated",
            assignment_id=review.assignment_id,
            detail=(
                "Review verdict: request-changes — propagated to work "
                f"{work.assignment_id if work is not None else '<not on board>'}; "
                "fix dispatch withheld (caller is bookkeeping-only)"
            ),
        )]

    return _dispatch_fix_for_review(
        review, findings, board, config,
        http_client=http_client, terminal_cache=terminal_cache,
        override_machine=override_machine,
    )


def propagate_review_verdict(
    review: Assignment,
    board: Board,
    config: Config,
    *,
    refresh_merge_queue: bool = True,
) -> "Assignment | None":
    """Write *review*'s verdict onto the parent **work** row. Bookkeeping only.

    This is the half of :func:`process_review_completion` that is pure
    bookkeeping — no metered worker, no race, no cost if repeated:

    - ``work.review_state = "done"``
    - ``work.review_verdict = review.review_verdict``
    - :func:`coord.state.record_work_review_verdict` (durable single-row write)
    - the merge-queue entry refresh (*refresh_merge_queue*, approve only)

    **#1663** is why this is a separate function.  The exclusion that keeps
    fix-worker dispatch out of the daemon drain (#476/#477) used to sit at
    *function* granularity — the drain refused to enter
    ``process_review_completion`` at all, which silently took the parent-row
    write with it.  Every verdict consumed by the drain instead of by a human's
    ``coord notify`` left its work row at ``review_state='dispatched'`` /
    ``review_verdict=NULL`` forever (the 2026-08-01 overnight batch: five
    issues, four clean approves, 4h02m of wall clock, zero merges).  Splitting
    the bookkeeping out lets the drain call *this* without ever reaching
    ``_dispatch_fix_for_review``.

    Returns the work assignment the verdict was actually written onto when
    one was found, else ``None`` (no ``review_of_assignment_id``, or it
    isn't on *board*).

    *refresh_merge_queue* is ``True`` on the approve paths — #292 (Defect 2)
    wants the entry created/re-keyed so the TUI shows Merge as ready without a
    manual ``coord merge`` — and ``False`` on the request-changes paths, where
    creating a PENDING queue entry would only add a row that
    ``has_approved_review`` is guaranteed to reject.

    ``review.review_of_assignment_id`` is not always the round this review
    actually reviewed — a SCOPED re-review (see
    :func:`coord.review.dispatch_scoped_review`'s docstring) keeps it
    anchored to an OLDER round on the same issue.

    #4029: when *review* carries ``review_scoped_work_id`` (stamped at
    dispatch time — see :func:`coord.review.dispatch_scoped_review`), that
    id is the work leg *review* was dispatched to cover — but it is a merge
    -queue entry's ``assignment_id``, which ``refresh_entry_assignment``
    only re-keys to a newer round *on approval*; a request-changes bounce
    with a live queue entry leaves it keyed to an EARLIER round than the one
    that actually got re-reviewed. So it is composed with, not substituted
    for, the #3891 heuristic: resolve the issue's newest done work leg via
    :func:`coord.review.newest_done_work_leg` (the same answer the Review
    gate itself uses) first, and accept the recorded leg only when — after
    validating it is itself a done work-like leg on the same repo/issue as
    *anchor*, the same invariants ``newest_done_work_leg`` enforces for free
    — it is not older than that newest leg (the same ``(dispatched_at,
    assignment_id)`` ordering ``newest_done_work_leg`` uses). Otherwise fall
    through to the newest leg itself, accepted only when *review* was
    dispatched late enough to have read that leg's head
    (:func:`coord.review.review_could_have_seen_head`, the exact
    discriminator :func:`coord.review.superseded_review_gap` uses, so the
    two can never disagree). Either way, re-parent *review* onto the
    resolved round: both in memory and durably via
    :func:`coord.state.repoint_review_of_assignment_id`, before writing the
    verdict. Every reader keyed on ``review_of_assignment_id``
    (``drive_state.project``'s review match chief among them) then agrees
    on which round was actually reviewed.
    """
    if not review.review_of_assignment_id:
        return None
    anchor = board.find_by_id(review.review_of_assignment_id)
    if anchor is None:
        return None
    work = anchor
    anchor_issue = effective_issue_number(anchor)
    newest = newest_done_work_leg(board, anchor.repo_name, anchor_issue)

    # #4029: validate the dispatch-time-recorded leg before trusting it —
    # a raw board.find_by_id gives no guarantee it is still a live done
    # work leg on this repo/issue.
    scoped_id = review.review_scoped_work_id
    scoped_work = board.find_by_id(scoped_id) if scoped_id else None
    if scoped_id and scoped_work is None:
        log.warning(
            "auto_loop: review %s carries review_scoped_work_id=%s that "
            "doesn't resolve on the board — falling back to the #3891 "
            "timestamp heuristic",
            review.assignment_id, scoped_id,
        )
    elif scoped_work is not None and not (
        scoped_work.type in WORK_LIKE_TYPES
        and scoped_work.status == "done"
        and scoped_work.repo_name == anchor.repo_name
        and effective_issue_number(scoped_work) == anchor_issue
    ):
        log.warning(
            "auto_loop: review %s carries review_scoped_work_id=%s that "
            "no longer resolves to a done work leg on %s#%s — falling "
            "back to the #3891 timestamp heuristic",
            review.assignment_id, scoped_id, anchor.repo_name, anchor_issue,
        )
        scoped_work = None

    if scoped_work is not None and (
        newest is None
        or (scoped_work.dispatched_at or 0.0, scoped_work.assignment_id or "")
        >= (newest.dispatched_at or 0.0, newest.assignment_id or "")
    ):
        work = scoped_work
    elif (
        newest is not None
        and newest.assignment_id != anchor.assignment_id
        and review_could_have_seen_head(review, newest)
    ):
        work = newest

    if work.assignment_id != anchor.assignment_id:
        log.info(
            "auto_loop: re-parenting review %s from stale round %s to "
            "round %s on the same issue (%s)",
            review.assignment_id, anchor.assignment_id, work.assignment_id,
            "#4029: dispatch-time recorded" if work is scoped_work else "#3891",
        )
        review.review_of_assignment_id = work.assignment_id
        from coord.state import repoint_review_of_assignment_id  # noqa: PLC0415

        repoint_review_of_assignment_id(review.assignment_id, work.assignment_id)

    work.review_state = "done"
    # #1565: propagate the verdict onto the parent work row itself —
    # it used to live only on the review assignment, which left the
    # work row's own review_verdict NULL forever. Persist it as an
    # immediate, scoped single-row write (not deferred to whichever
    # caller happens to save the whole board afterward) so a crash,
    # a skipped persist step, or a stale concurrent save_board()
    # elsewhere can't leave the parent stuck at review_state=
    # 'pending' with a real approval sitting unreferenced on the
    # review row — the #1565 incident (4 redundant metered reviews
    # re-deriving the same approval).
    work.review_verdict = review.review_verdict
    if work.assignment_id and review.review_verdict:
        from coord.state import record_work_review_verdict  # noqa: PLC0415

        record_work_review_verdict(work.assignment_id, review.review_verdict)

    if not refresh_merge_queue:
        return work

    # #292 (Defect 2): proactively enqueue/refresh the merge queue
    # entry so the TUI shows the Merge stage as ready without requiring
    # a manual `coord merge` run first. If the entry was keyed to an
    # earlier work assignment (the original pre-bounce assignment),
    # refresh_entry_assignment updates its assignment_id so
    # has_approved_review can find this approval.
    try:
        from coord import merge_queue as mq  # noqa: PLC0415
        repo_cfg = config.repo(work.repo_name)
        if repo_cfg is not None and work.branch:
            # #934: target `feature/ms-NN` when this issue belongs
            # to a milestone and the repo opted into the git model —
            # the milestone lookup itself is skipped (no `gh` call)
            # when it hasn't, falling back to `default_branch`.
            target_branch = repo_cfg.default_branch
            if getattr(repo_cfg, "develop_branch", None):
                from coord.branch_model import (  # noqa: PLC0415
                    fetch_issue_milestone_number,
                    resolve_base_branch,
                )

                milestone_number = fetch_issue_milestone_number(
                    repo_cfg.github, work.issue_number,
                )
                target_branch = resolve_base_branch(repo_cfg, milestone_number)
            mq.refresh_entry_assignment(
                work,
                repo_github=repo_cfg.github,
                target_branch=target_branch,
            )
    except Exception as exc:  # noqa: BLE001 — best-effort; merge gate still works
        log.warning(
            "auto_loop: refresh_entry_assignment failed for %s: %s",
            work.assignment_id, exc,
        )
    return work


def _advance_pipeline(
    review: Assignment,
    board: Board,
    config: Config,
    *,
    kind: str,
    detail: str,
) -> list[LoopAction]:
    """Mark the reviewed work approved and refresh its merge-queue entry.

    Shared by the plain ``approve`` path and the #476 approve-with-nits path so
    both advance the pipeline identically (the only difference is the action
    ``kind``/``detail`` reported back to the caller).
    """
    propagate_review_verdict(review, board, config)
    return [LoopAction(kind=kind, assignment_id=review.assignment_id, detail=detail)]


def _record_verdict_override(
    review: Assignment,
    board: Board,
    *,
    original_verdict: str,
    blocking: int | None,
    nonblocking: int | None,
    nits: int | None,
) -> None:
    """#1456: write a durable audit row when the coordinator downgrades a
    reviewer's ``request-changes`` to ``approve``.

    The third leg of the audit trail, after the board row (which carries both
    verdicts) and the GitHub notice: a timestamped business-tier event, so an
    operator can answer "which merges rode an overridden verdict?" after the
    fact — including for work whose issue has since been closed.  Best-effort;
    an audit failure must never block the pipeline.
    """
    work = (
        board.find_by_id(review.review_of_assignment_id)
        if review.review_of_assignment_id
        else None
    )
    try:
        from coord.audit import record_audit  # noqa: PLC0415

        record_audit(
            tier="business",
            category="review",
            event_type="review_verdict_overridden",
            actor="coordinator",
            summary=(
                f"Coordinator overrode review verdict {original_verdict} → "
                f"approve for {review.repo_name}#{review.issue_number} "
                f"(#476 advisory-only gate: blocking={blocking}, "
                f"nonblocking={nonblocking}, nits={nits})"
            ),
            repo=review.repo_name,
            issue=review.issue_number,
            assignment_id=review.assignment_id,
            machine=review.machine_name,
            details={
                "original_verdict": original_verdict,
                "effective_verdict": "approve",
                "blocking": blocking,
                "nonblocking": nonblocking,
                "nits": nits,
                "work_assignment_id": work.assignment_id if work else None,
            },
        )
    except Exception as exc:  # noqa: BLE001 — audit is best-effort
        log.warning(
            "auto_loop: failed to record verdict-override audit for %s: %s",
            review.assignment_id, exc,
        )


def _post_advisory_nits_notice(
    review: Assignment,
    board: Board,
    config: Config,
    nonblocking: int | None,
    nits: int | None,
    original_verdict: str = "request-changes",
) -> None:
    """Post a short audit-trail comment when the loop auto-advances past an
    advisory-only request-changes verdict (#476).

    Keeps the auto-advance *visible* — the user was previously burned by silent
    auto-loop behaviour. Best-effort: a gh failure must never block the
    pipeline. The full findings are already on the PR via the review comment;
    this just records the decision not to dispatch another fix round.

    #1456: the comment now names both verdicts — the reviewer's
    (*original_verdict*) and the coordinator's override — so the GitHub thread
    reads as an override, not as an approval the reviewer never gave.
    """
    work = (
        board.find_by_id(review.review_of_assignment_id)
        if review.review_of_assignment_id
        else None
    )
    if work is None:
        return
    repo = config.repo(work.repo_name)
    if repo is None:
        return
    from coord import github_ops  # noqa: PLC0415

    body = (
        f"<!-- coord:event=auto_loop_advisory_advance assignment={work.assignment_id} "
        f"original_verdict={original_verdict} override_verdict=approve -->\n"
        f"## ⚠️ Coordinator overrode the review verdict (no blocking findings)\n\n"
        f"- **Reviewer's verdict:** `{original_verdict}`\n"
        f"- **Coordinator's override:** `approve` (approve-with-nits)\n"
        f"- **Evidence:** the review's blocking section was **explicitly empty** "
        f"(non-blocking={nonblocking}, nits={nits})\n\n"
        f"The latest review of issue **#{work.issue_number}** returned "
        f"`{original_verdict}` while flagging no blocking findings. Per the #476 "
        f"decision gate, the coordinator is **not** dispatching another fix "
        f"round over non-blocking suggestions — the PR advances to the merge "
        f"gate. The reviewer's own verdict is preserved on the assignment "
        f"(`review_verdict_original`); it has not been erased.\n\n"
        f"The reviewer's notes remain in the review comment above. If any nit "
        f"is in fact a must-fix, dispatch a fix manually with `coord assign` "
        f"or bounce it before merging.\n"
    )
    try:
        github_ops.post_issue_comment(repo.github, work.issue_number, body)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "auto_loop: failed to post advisory-advance notice for %s: %s",
            work.assignment_id, exc,
        )


def _head_already_approved_elsewhere(
    review: Assignment, work: Assignment, board: Board,
) -> bool:
    """#4002: is *review*'s own reviewed commit (``review.review_head_sha``)
    already covered by an approving review somewhere else in *work*'s work
    chain?

    Thin wrapper over :func:`coord.merge_queue.head_already_approved` —
    the SAME check the dispatch-side gate
    (:func:`coord.review.claim_review_item_dispatch_gate`) and the merge
    gate's own :func:`coord.merge_queue.has_approved_review` ultimately
    answer from, so this function's verdict can never disagree with
    either (#2096).

    Deliberately checks ``review.review_head_sha`` — the exact commit
    *review* was dispatched against (#821) — rather than refetching the
    branch's live head: a request-changes verdict always refers to the
    commit it actually reviewed. A later, genuinely new commit gets a
    different ``review_head_sha`` and so is correctly treated as
    unapproved here — the acceptance criterion that a fresh commit still
    gets reviewed normally.

    Residual ordering gap: this asks "does an approve already exist", not
    "which of the two verdicts was dispatched first". The per-item lease
    (:func:`coord.review.claim_review_item_dispatch_gate`) normally
    prevents two reviews of the same commit from co-existing at all, but if
    one somehow did and its request-changes leg *completes* before the
    approve leg does, this function sees no approve yet and a fix round is
    still dispatched — the dispatch-side lease is what is meant to make
    that scenario unreachable, not this read.
    """
    from coord import merge_queue as mq  # noqa: PLC0415

    return mq.head_already_approved(
        board,
        assignment_id=work.assignment_id,
        branch=work.branch,
        branch_head_sha=review.review_head_sha,
    )


def _post_superseded_by_approval_notice(
    review: Assignment, work: Assignment, config: Config,
) -> None:
    """Post a short audit-trail comment when a request-changes verdict is
    superseded by an earlier approval of the exact same commit (#4002).

    Mirrors :func:`_post_advisory_nits_notice`'s shape and posture
    (best-effort; a ``gh`` failure must never block the pipeline) — this is
    the sibling notice for the #4002 "approve on the current head is
    final" gate rather than the #476 "no blocking findings" one. The
    findings are not discarded: the full review comment the reviewer's own
    session already posted remains on the PR, and this comment records,
    for the audit trail, that the coordinator read them as non-blocking
    because a prior review already approved this exact commit.

    Posted via :func:`coord.state.upsert_issue_comment` rather than a bare
    ``post_issue_comment`` (#2109's marker-keyed edit-in-place) — this
    outcome can legitimately be recomputed more than once for the SAME
    review row (the #1582 ``review_done_no_verdict``/stalled-pipeline sweep
    re-runs :func:`process_review_completion` whenever it still finds this
    row's fix-less ``request-changes`` outstanding), and without upsert
    each re-run would append another identical comment to the issue rather
    than being a no-op.
    """
    repo = config.repo(work.repo_name)
    if repo is None:
        return
    body = (
        f"<!-- coord:event=auto_loop_superseded_by_approval "
        f"assignment={work.assignment_id} review={review.assignment_id} -->\n"
        f"## ⚠️ Review verdict superseded by an earlier approval\n\n"
        f"- **This review's verdict:** `request-changes` "
        f"(commit `{(review.review_head_sha or '?')[:12]}`)\n"
        f"- **Effective state:** `approve` — a prior review already approved "
        f"this EXACT commit elsewhere in this item's work chain\n\n"
        f"Per #4002 (\"an approve on the current head is final\"), the "
        f"coordinator is **not** dispatching another fix round: once a "
        f"commit is approved, a later review of that SAME commit cannot "
        f"reopen it. This review's findings are recorded here as "
        f"non-blocking rather than discarded — the reviewer's own comment "
        f"above still carries the full detail. If a finding here is in "
        f"fact a must-fix, dispatch a fix manually with `coord assign` or "
        f"`coord fix` before merging.\n"
    )
    try:
        from coord.state import upsert_issue_comment  # noqa: PLC0415

        upsert_issue_comment(
            work.repo_name, work.issue_number, body, repo_github=repo.github,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "auto_loop: failed to post superseded-by-approval notice for "
            "%s: %s",
            work.assignment_id, exc,
        )


def next_fix_iteration(board: Board, work: Assignment) -> int:
    """The fix-round number the NEXT fix worker on *work*'s branch must carry.

    #3322: the ONE answer to "given (repo, issue, branch), what is the next
    fix iteration?".  Every fix-dispatch door calls this instead of computing
    ``(work.review_iteration or 0) + 1`` for itself:

    * :func:`_dispatch_fix_for_review` (the headless auto-loop bounce, which
      the #1478 stalled-pipeline sweep also reaches via
      :func:`process_review_completion`),
    * ``coord.commands.dispatch_workers._dispatch_fix_of`` (``coord fix``,
      human-attended),
    * ``coord.commands.review.fix`` (the interactive ``coord fix`` twin),
    * :func:`coord.review.dispatch_headless_fix` (the dashboard/phone
      "unstick this row" button).

    The old per-call-site expression was only correct when *work* happened to
    be the NEWEST work-like row on the branch.  It frequently wasn't: the
    stalled sweep resolves *work* from the stalled detection (typically the
    ORIGINAL iteration-0 row, not the latest fix), so a third round recomputed
    ``1`` — a number already spent.  Both consequences were silent:
    ``_fix_model_for_iteration`` re-resolved iteration 1 to
    ``models.default`` forever (escalation never reached opus), and
    ``pipeline.max_review_iterations`` compared against a counter that had
    stopped climbing, so the "stop and ask a human" guard was unreachable on
    exactly the stories that needed it.  Observed live on vimcode#940
    (0 → 1 → 0 → 1) against quadraui#951's correct 0 → 1 → 2 the same day.

    Reads the max ``review_iteration`` across every :data:`~coord.models.
    WORK_LIKE_TYPES` row for that (repo, issue, branch) — ``active`` and
    ``completed`` alike, since a fix dispatched moments ago is still active —
    and returns one more.  Review rows are excluded: they mirror the work
    row's counter rather than owning one.  Branch matching is exact so a
    genuinely fresh branch for the same issue starts its own chain; when
    *work* itself has no branch yet, only equally branchless rows count
    (nothing else can be proven to be on the same chain).

    Monotonic by construction: the result is always strictly greater than
    every ``review_iteration`` already present on that chain, so the counter
    can neither repeat nor go backwards no matter which door dispatched.
    """
    return next_fix_iteration_for_branch(
        board,
        repo_name=work.repo_name,
        issue_number=work.issue_number,
        branch=work.branch,
        floor=work.review_iteration or 0,
    )


def next_fix_iteration_for_branch(
    board: Board,
    *,
    repo_name: str,
    issue_number: int,
    branch: str | None,
    floor: int = 0,
) -> int:
    """:func:`next_fix_iteration` keyed on the (repo, issue, branch) triple
    directly, for the one caller (``coord rework <branch-name>``) that has a
    branch but no ``Assignment`` row to hang it on.

    *floor* is a lower bound folded into the max — used to keep a caller's own
    row counted even in the (impossible-in-practice) case where it isn't on
    the board it passed in.

    Returns ``floor + 1`` when nothing matches, so a chain with no recorded
    history still starts at 1.
    """
    highest = floor
    for a in (*board.active, *board.completed):
        if a.type not in WORK_LIKE_TYPES:
            continue
        if a.repo_name != repo_name or a.issue_number != issue_number:
            continue
        if a.branch != branch:
            continue
        highest = max(highest, a.review_iteration or 0)
    return highest + 1


def last_fix_model_for_branch(
    board: Board,
    *,
    repo_name: str,
    issue_number: int,
    branch: str | None,
    before_iteration: int,
) -> str | None:
    """The model alias the most recent fix round on this chain ACTUALLY ran at.

    #3360 (round-2 review): :func:`_fix_model_for_iteration` used to derive
    the "rung already reached" baseline by replaying the ladder from the
    iteration counter — i.e. by ASSUMING every earlier bounce escalated. The
    moment one of them was gated as a compliance nit (the whole point of
    #3360) that assumption is wrong, and the gate silently evaporated from
    round 3 onwards: the same ratchet failure repeated at iterations 1..5
    still reached the top of the ladder by iteration 3, because only the
    final marginal step was ever classified.

    This is the board-backed answer instead: scan the same (repo, issue,
    branch) chain :func:`next_fix_iteration_for_branch` scans and report the
    ``model`` recorded on the highest fix round STRICTLY BELOW
    *before_iteration* — the rung the previous round really dispatched at,
    whatever the classifier decided back then.

    Iteration-0 rows (the original work dispatch) are excluded: their model
    comes from the issue's labels / operator choice, not from the fix ladder,
    and iteration 1 deliberately restarts at ``models.default`` regardless.

    Returns ``None`` when nothing on the chain carries a usable model — a
    fresh chain, a board that predates model recording, or a caller with no
    board at all. Callers then fall back to the old pure-iteration recompute
    rather than refusing to escalate.
    """
    best_key: tuple[int, float] = (0, 0.0)
    best_model: str | None = None
    for a in (*board.active, *board.completed):
        if a.type not in WORK_LIKE_TYPES:
            continue
        if a.repo_name != repo_name or a.issue_number != issue_number:
            continue
        if a.branch != branch:
            continue
        iteration = a.review_iteration or 0
        if iteration < 1 or iteration >= before_iteration:
            continue
        model = (getattr(a, "model", None) or "").strip()
        if not model:
            continue
        # Tie-break equal iterations (a re-dispatch of the same round) on
        # dispatch time so the answer is deterministic and reflects the row
        # that actually ran most recently.
        key = (iteration, float(getattr(a, "dispatched_at", 0.0) or 0.0))
        if key >= best_key:
            best_key = key
            best_model = model
    return best_model


# #3323: matches a leading run of one or more `[fix-N] ` / `[conflict-fix] `
# markers — the two title tags a fix round can inherit from its parent row.
_FIX_TITLE_MARKER_RE = re.compile(r"^(?:\[(?:fix-\d+|conflict-fix)\]\s*)+")


def fix_round_title(base_title: str, iteration: int) -> str:
    """The ``issue_title`` a fix round *iteration* worker carries.

    #3323: every fix-dispatch door used to format
    ``f"[fix-{iteration}] {base_title}"`` straight off the PARENT row's
    already-prefixed title (the fix or review row this round follows), so
    each round's marker stacked in front of the previous one instead of
    replacing it — a round-3 fix row read
    ``[fix-3] [fix-2] [fix-1] <real title>``, pushing the real issue title
    off a TUI board column's visible width. This is the ONE place that
    formats a fix-round title; every call site below routes through it
    instead of building the f-string itself, so a future dispatch door
    can't reintroduce the stack:

    * :func:`_dispatch_fix` (headless ``auto_loop`` bounce, two title
      assignments — the outbound wire payload and the board record),
    * ``coord.commands.dispatch_workers._dispatch_fix_of`` (``coord fix``,
      human-attended — spec + board record).

    Stripping any leading run of ``[fix-N] `` / ``[conflict-fix] `` markers
    before prepending the new one makes the transform idempotent:
    ``fix_round_title(fix_round_title(t, 1), 2) == fix_round_title(t, 2)``,
    and applying it to an already-normalised round-N title is a no-op.

    Leg-type prefixes (``[review]``, ``[smoke]``, ``[smoke:macos]``, …) are
    applied by a different layer, on top of THIS function's output — they
    are untouched here and remain correct as-is; only the ``[fix-N]`` /
    ``[conflict-fix]`` run collapses.
    """
    stripped = _FIX_TITLE_MARKER_RE.sub("", base_title)
    return f"[fix-{iteration}] {stripped}"


def _fix_model_for_iteration(
    config: Config,
    iteration: int,
    failure_text: str | None = None,
    previous_model: str | None = None,
    issue_labels: list[str] | None = None,
) -> str | None:
    """Choose the model alias for a fix worker on a given bounce *iteration*.

    Pure function so the iteration → model mapping is unit-testable.

    Returns ``None`` when ``pipeline.escalate_fix_model`` is disabled — the
    fix dispatch then sets no model and the agent falls back to ``claude -p``'s
    default (today's behaviour).

    When escalation is enabled:
      - iteration 1 → ``config.models.default`` (first fix stays cheap/fast).
      - iteration 2+ → climb ONE rung up ``config.models.escalation`` from
        the rung the previous round dispatched at, capped at the top of the
        ladder — UNLESS *failure_text* (#3360, the review/test-failure text
        that triggered THIS iteration) classifies as a compliance nit (see
        ``coord/failure_classifier.py``), in which case this iteration stays
        on the previous round's rung instead of climbing. Escalating a
        review's compliance nit — a ratchet, a lint/formatter check, a
        ``files_forbidden`` violation — mis-prices it exactly like #3357: no
        model capability difference lets a worker guess a repo-specific fact
        it was never told. ``failure_text=None`` (the default) preserves the
        old pure-iteration ladder for callers that have no failure text to
        offer.

    *previous_model* is the rung the PREVIOUS round actually dispatched at,
    read off the board by :func:`last_fix_model_for_branch` (#3360 round-2
    review). It matters because the classifier gate is only sound if the
    baseline it gates is real: deriving the baseline by replaying the ladder
    from the iteration counter assumes every earlier bounce escalated, so a
    compliance failure repeated across three rounds still bought the top of
    the ladder by round 3 — the gate applied to the last marginal step only
    and every step before it climbed unconditionally. When *previous_model*
    is absent (a caller with no board) or off-ladder (an explicit
    ``--model`` the escalation list does not contain, so there is no rung to
    step from), the function falls back to that old pure-iteration recompute
    rather than refusing to escalate.

    Example with escalation ``[haiku, sonnet, opus]`` and default ``sonnet``:
    iter 1 → sonnet, iter 2 → opus, iter 3 → opus (capped). With a
    compliance-classified *failure_text* at every round and the board-backed
    *previous_model* threaded through: iter 1 → sonnet, iter 2 → sonnet,
    iter 3 → sonnet, … (never climbs, which is the #3360 acceptance bar).

    #3322: with escalation ENABLED this never returns ``None`` — a fix that
    dispatches with no model at all leaves no record of what actually ran
    (observed on quadraui#962). An empty ``models.default`` falls back to the
    bottom rung of ``models.escalation`` rather than silently disabling the
    ladder the operator asked for; only a config with BOTH unset can still
    yield ``None``, and that config has no model to name in the first place.

    *issue_labels* set a floor on every rung: an issue that ``models.labels``
    routes to a model above ``models.default`` (``tier:large`` → ``opus``)
    starts its first fix there instead of at ``models.default``, and no
    later round drops below it. Without the floor the Work leg runs on the
    label's model and every fix of its branch silently runs on a smaller
    one.
    """
    if not config.pipeline.escalate_fix_model:
        return None

    floor = config.models.model_for_labels(issue_labels or [])
    model = config.models.at_least(
        config.models.default
        or (config.models.escalation[0] if config.models.escalation else ""),
        floor,
    )
    if not model:
        return None
    steps = max(iteration, 1) - 1
    if steps <= 0:
        return model

    # The rung this bounce starts from.  Prefer the board's record of what the
    # previous round REALLY ran at (#3360 round-2 review) — replaying the
    # ladder from the iteration counter assumes every earlier bounce
    # escalated, which is exactly the assumption the compliance gate breaks.
    if previous_model and previous_model in config.models.escalation:
        baseline = previous_model
    else:
        # No usable record — an off-ladder explicit --model, a chain with no
        # model recorded, or a caller with no board.  Fall back to the old
        # pure-iteration recompute: climb every step EXCEPT the last one
        # unconditionally, since the last step is the rung THIS iteration's
        # failure would buy and #3360 gates it below.
        baseline = model
        for _ in range(steps - 1):
            baseline = config.models.next_model(baseline)
    baseline = config.models.at_least(baseline, floor)

    if failure_text is not None and not classify_failure(failure_text).should_escalate:
        # Compliance nit (or no evidence) — stay on the rung already reached.
        return baseline
    return config.models.next_model(baseline)


def cached_issue_labels(repo_name: str, issue_number: int) -> list[str] | None:
    """The issue's labels from the local ``issues`` cache, or ``None``.

    Best-effort and never a GitHub call: the fix and review dispatch paths
    use it to apply the ``models.labels`` floor, and an uncached issue (or
    an unreadable cache) just means no floor.
    """
    from coord.state import get_cached_issue_labels  # noqa: PLC0415

    try:
        return get_cached_issue_labels(repo_name, issue_number)
    except Exception:  # noqa: BLE001 — a missing floor must never block a dispatch
        return None


def _merge_blocking_review_findings(
    work: Assignment,
    primary_review: Assignment,
    primary_findings: ReviewFindings,
    board: Board,
    config: Config,
) -> ReviewFindings:
    """Fold every OTHER completed review's blocking findings for *work* into
    *primary_findings* (#3113).

    Two reviews can complete for the same work assignment — a dispatch race
    (the vimcode#804 incident: two reviews 3 seconds apart, both to the same
    machine) or a legacy duplicate that predates the #3113 atomic claim.
    `_dispatch_fix_for_review` used to build the fix briefing from whichever
    review's completion happened to trigger this call, silently discarding
    the other review's findings forever — the loser's real perf-bug finding
    in vimcode#804 survived only in the issue-context digest, which then
    truncated it mid-word (the ``ISSUE_CONTEXT_MAX_CHARS`` gap this same
    issue also closes in ``render_issue_context_entries``).

    Returns *primary_findings* unchanged when there is nothing else to add
    (the overwhelmingly common single-review case — zero extra DB reads
    beyond the board scan below). Otherwise returns a NEW ``ReviewFindings``
    whose ``.body`` concatenates every DISTINCT blocking section, so
    ``_build_fix_briefing`` (unchanged: it just embeds ``findings.body``
    under one ``## Reviewer findings to address`` heading) tells the fix
    worker to address every reviewer's findings, not just one.

    Only ``request-changes`` reviews contribute (an ``approve`` review has
    nothing to fix). Exact-duplicate bodies — a re-capture of the SAME
    review, or two reviews that happen to agree word-for-word — are folded
    into a single entry rather than listed twice.
    """
    repo_github = None
    try:
        repo_cfg = config.repo(work.repo_name)
        repo_github = repo_cfg.github if repo_cfg is not None else None
    except Exception:  # noqa: BLE001
        repo_github = None

    seen: set[str] = set()
    sections: list[str] = []

    def _add(body: str | None) -> None:
        norm = (body or "").strip()
        if not norm or norm in seen:
            return
        seen.add(norm)
        sections.append(norm)

    _add(primary_findings.body)

    # Deliberately not filtered to status=="done" here: a sibling review
    # that hasn't completed yet has no cached findings, so `_load_review_findings`
    # below returns None for it and it's skipped by the `continue` — harmless
    # today. But `_load_review_findings` has a fallback chain (cache miss ->
    # log parse -> GitHub fetch) that could someday read a still-running
    # review's partial output; if it ever does, this loop would need an
    # explicit terminal-status filter to keep from folding in a partial verdict.
    others = [
        a
        for a in list(board.completed) + list(board.active)
        if a.type == "review"
        and a.review_of_assignment_id == work.assignment_id
        and a.assignment_id != primary_review.assignment_id
    ]
    for other in others:
        try:
            other_findings = _load_review_findings(
                other, None, None, repo_github=repo_github
            )
        except Exception as exc:  # noqa: BLE001 — best-effort; never block the fix dispatch
            log.debug(
                "auto_loop: failed to load findings for sibling review %s: %s",
                other.assignment_id, exc,
            )
            other_findings = None
        if other_findings is None or other_findings.verdict != "request-changes":
            continue
        _add(other_findings.body)

    if len(sections) <= 1:
        return primary_findings

    merged_body = sections[0]
    for extra in sections[1:]:
        merged_body += (
            "\n\n---\n\n**Additional blocking findings from another review of "
            "the same patch (#3113 — do not skip these):**\n\n" + extra
        )
    return ReviewFindings(verdict="request-changes", body=merged_body)


def _latest_blocking_findings_body(
    work_assignment_id: str, board: Board, config: Config, *, repo_name: str,
) -> str:
    """Best-effort blocking-findings body for the #4190 ceiling model's
    evidence, for the call sites (``run_for_fix_transition``,
    ``coord.review.dispatch_pending_reviews``) that reach the ceiling
    without already holding the triggering review's own ``ReviewFindings``
    (unlike ``_dispatch_fix_for_review``, which does and merges it via
    :func:`_merge_blocking_review_findings` instead of this).

    Scans every completed/active review of *work_assignment_id* for the
    MOST RECENT (by ``finished_at``) whose loaded findings read
    ``verdict == "request-changes"``, and returns its body — empty string
    when there is no such review or none of its findings can be loaded,
    which `coord.review._render_ceiling_evidence` renders explicitly as
    "(none recorded for this evidence bundle)" rather than omitting the
    line.
    """
    repo_github = None
    try:
        repo_cfg = config.repo(repo_name)
        repo_github = repo_cfg.github if repo_cfg is not None else None
    except Exception:  # noqa: BLE001
        repo_github = None

    candidates = sorted(
        (
            a
            for a in list(board.completed) + list(board.active)
            if a.type == "review" and a.review_of_assignment_id == work_assignment_id
        ),
        key=lambda a: a.finished_at or 0,
        reverse=True,
    )
    for candidate in candidates:
        try:
            findings = _load_review_findings(candidate, None, None, repo_github=repo_github)
        except Exception as exc:  # noqa: BLE001 — best-effort evidence only
            log.debug(
                "auto_loop: failed to load findings for %s while building "
                "#4190 ceiling evidence: %s", candidate.assignment_id, exc,
            )
            continue
        if findings is not None and findings.verdict == "request-changes":
            return findings.body
    return ""


def _dispatch_fix_for_review(
    review: Assignment,
    findings,
    board: Board,
    config: Config,
    *,
    http_client: httpx.Client | None = None,
    terminal_cache: dict | None = None,
    override_machine: str | None = None,
) -> list[LoopAction]:
    """Find the reviewed work assignment and dispatch a fix worker for it.

    *override_machine* (#3208, from ``coord fix --machine``) is forwarded
    straight to :func:`_dispatch_fix` — see its docstring.
    """
    # Writes `review_state`/`review_verdict` onto the parent work row for the
    # request-changes path, same as the approve path does — a row that still
    # reads `dispatched`/NULL after a real rejection is invisible to `coord
    # drive`, the TUI's Review stage, and any state-derived recovery sweep.
    # Done BEFORE the terminal/iteration-cap branches so every outcome of
    # this function leaves an honest parent row, not just the happy one. No
    # merge-queue refresh: request-changes can never satisfy
    # `has_approved_review`.
    #
    # Also resolves *review*'s reviewed work assignment — reading it back
    # off the return value rather than a separate
    # ``board.find_by_id(review.review_of_assignment_id)`` here, so a SCOPED
    # re-review's ``review_of_assignment_id`` (which can anchor to an OLDER,
    # superseded round) is resolved exactly once, and the fix this
    # request-changes verdict dispatches lands on the round that was
    # actually reviewed, not the stale anchor.
    work = propagate_review_verdict(review, board, config, refresh_merge_queue=False)

    if work is None:
        log.warning(
            "auto_loop: cannot find work assignment for review %s "
            "(review_of_assignment_id=%r)",
            review.assignment_id,
            review.review_of_assignment_id,
        )
        return [LoopAction(
            kind="no_work_found",
            assignment_id=review.assignment_id,
            detail=(
                f"work assignment {review.review_of_assignment_id!r} not on board"
            ),
        )]

    # #4134: the first real gate, right after `work` resolves — the one
    # question every rework dispatcher must ask before firing
    # (#2096/#2085). Checked ahead of the narrower #522 terminal-skip and
    # #3756 fix-round-ceiling guards below: those answer "is THIS issue's
    # own budget/terminal state fine", while this answers "is there
    # anything left to rework at all" against the live PR/branch/row.
    from coord.drive_queue import may_dispatch_rework  # noqa: PLC0415

    rework_allowed, rework_reason = may_dispatch_rework(
        work.repo_name, work.issue_number, "fix", board=board,
    )
    if not rework_allowed:
        log.warning(
            "auto_loop: NOT dispatching fix for %s — %s",
            work.assignment_id, rework_reason,
        )
        return [LoopAction(
            kind="rework_refused",
            assignment_id=review.assignment_id,
            detail=rework_reason,
        )]

    # #522: never dispatch a fix for work that is already done on GitHub.
    # A merged PR / closed issue must not re-enter the review→fix loop — this
    # is the root cause of the 2026-06-09 launch flood (#349 ×4, #194).
    if _work_is_terminal(work, config, cache=terminal_cache):
        log.info(
            "auto_loop: NOT dispatching fix for %s — issue #%s is terminal "
            "(merged/closed)",
            work.assignment_id, work.issue_number,
        )
        # The review of merged work is moot; mark it resolved so the board /
        # merge gate stop treating it as needing another round.
        work.review_state = "done"
        return [LoopAction(
            kind="terminal_skip",
            assignment_id=review.assignment_id,
            detail=(
                f"issue #{work.issue_number} already merged/closed — "
                "no fix dispatched"
            ),
        )]

    # #3756: the drive-queue's #2972 fix-round ceiling and this function's own
    # `max_review_iterations` are two INDEPENDENT budgets answering the same
    # question ("has this issue had enough fix rounds?"). Once a drive-queue
    # row gives up (`STATE_BLOCKED`, #3454's "no further relaunch... from any
    # of this fleet's independent dispatchers" promise), this dispatcher must
    # honor that promise too — otherwise a review that completes after the
    # row blocked keeps feeding fresh fix legs off the separate iteration
    # counter, which is exactly how vimcode#2018 churned 14 legs / ~$31
    # overnight despite the ceiling firing. Checked AFTER the terminal-skip
    # guard (a merged/closed issue is already handled) and BEFORE the
    # mechanical-verdict escalation below, so neither branch's own dispatch
    # path can race past this.
    from coord.drive_queue import fix_round_ceiling_blocked_for_issue  # noqa: PLC0415

    if fix_round_ceiling_blocked_for_issue(work.repo_name, work.issue_number):
        log.warning(
            "auto_loop: NOT dispatching fix for %s — issue #%s's drive-queue "
            "row already gave up on the fix-round ceiling (#2972/#3454); "
            "max_review_iterations has separate budget left but this "
            "dispatcher honors the drive-queue's block too (#3756)",
            work.assignment_id, work.issue_number,
        )
        _post_fix_round_ceiling_blocked_notice(work, config)
        return [LoopAction(
            kind="fix_round_ceiling_blocked",
            assignment_id=review.assignment_id,
            detail=(
                f"issue #{work.issue_number}'s drive-queue row is already "
                "blocked on the fix-round ceiling — no fix dispatched"
            ),
        )]

    # #3721: a mechanical request-changes verdict (sealed-path tamper,
    # breaking-public-API semver check — the only two gate kinds a diff to
    # THIS work leg can never satisfy without also breaking another
    # unconditional rule) that fires for the SECOND time in a row on this
    # issue means another fix round is pure churn, not a chance to improve.
    # Park it with a durable escalation instead of re-dispatching. Checked
    # only for mechanical verdicts — a real reviewer's request-changes
    # always gets its normal fix round, however many times it repeats.
    if review.verdict_source == "mechanical":
        gate_kind = mechanical_gate_kind(review.verdict_source_reason)
        escalation_reason = needs_redesign_escalation(
            work, review, board, gate_kind=gate_kind,
        )
        if escalation_reason is not None:
            log.warning(
                "auto_loop: NOT dispatching fix for %s — %s",
                work.assignment_id, escalation_reason,
            )
            return [LoopAction(
                kind="needs_redesign",
                assignment_id=review.assignment_id,
                detail=escalation_reason,
            )]

    # #3113: gather every OTHER completed review of THIS work assignment with
    # its own blocking findings before building the briefing — a dispatch
    # race (or a legacy duplicate) can leave two reviews on the same work
    # row, and the fix worker must see every reviewer's findings, not just
    # whichever review's completion happened to trigger this call. Computed
    # BEFORE the iteration-ceiling check below, since #4190's bounded model
    # decision needs the same merged findings as its evidence.
    merged_findings = _merge_blocking_review_findings(work, review, findings, board, config)

    # Compute the next iteration number and check the limit.  #3322: read it
    # off the WHOLE branch chain, not off `work` alone — the stalled-pipeline
    # sweep reaches this function with `work` bound to the ORIGINAL
    # iteration-0 row, so `work.review_iteration + 1` re-issued a number the
    # chain had already spent (vimcode#940: 0 → 1 → 0 → 1).
    next_iteration = next_fix_iteration(board, work)
    max_iter = config.pipeline.max_review_iterations

    # Set when this fix round's dispatch, if it succeeds below, is spending
    # a #4190 continue override — the per-issue grant is only actually
    # "spent" once the dispatch it bought succeeds (see
    # `coord.review.record_ceiling_continue_override_consumed`'s docstring
    # for why counting any earlier than that discarded the grant for free).
    override_pending_for = None

    if next_iteration > max_iter:
        completed_rounds = next_iteration - 1
        if not ceiling_model_decision_enabled():
            log.warning(
                "auto_loop: max_review_iterations (%d) reached for "
                "assignment %s — stopping loop and notifying user",
                max_iter, work.assignment_id,
            )
            _post_max_iterations_notice(
                work, config, completed_rounds=completed_rounds,
            )
            return [LoopAction(
                kind="max_iterations",
                assignment_id=review.assignment_id,
                detail=(
                    f"max_review_iterations={max_iter} reached for "
                    f"work assignment {work.assignment_id}"
                ),
            )]
        # A "continue" grant for this issue may already be outstanding —
        # granted by an earlier call to one of #4190's three ceiling-hit
        # call sites but not yet used to dispatch anything (this function
        # re-entering for the same issue, or a sibling site's own grant).
        # Reuse it instead of consulting the model again: a second
        # "continue" vote would be denied outright by the cap gate inside
        # `decide_ceiling_action`, discarding the still-unused first grant
        # for nothing — see `coord.review.ceiling_continue_override_pending`.
        if ceiling_continue_override_pending(work.repo_name, work.issue_number):
            log.info(
                "auto_loop: max_review_iterations (%d) reached for "
                "assignment %s, but issue #%s already has an outstanding "
                "#4190 continue grant — reusing it rather than consulting "
                "the model again",
                max_iter, work.assignment_id, work.issue_number,
            )
        else:
            decision = decide_ceiling_action(
                repo_name=work.repo_name, issue_number=work.issue_number,
                assignment_id=work.assignment_id, branch=work.branch,
                completed_rounds=completed_rounds, max_iter=max_iter,
                findings_body=merged_findings.body, config=config,
            )
            log.warning(
                "auto_loop: max_review_iterations (%d) reached for assignment %s "
                "— #4190 bounded model decided action=%s (confidence=%.2f, "
                "model=%s, fell_back=%s): %s",
                max_iter, work.assignment_id, decision.action, decision.confidence,
                decision.model_used, decision.fell_back, decision.reasoning,
            )
            if decision.action != "continue":
                _post_ceiling_decision_notice(
                    work, config, decision, completed_rounds=completed_rounds,
                )
                return [LoopAction(
                    kind=f"max_iterations_{decision.action}",
                    assignment_id=review.assignment_id,
                    detail=(
                        f"max_review_iterations={max_iter} reached for work "
                        f"assignment {work.assignment_id} — #4190 bounded model "
                        f"decided {decision.action}: {decision.reasoning}"
                    ),
                )]
        # action == "continue" (fresh or reused): the model granted a
        # one-time override of this issue's own ceiling (capped — see
        # `coord.review.CEILING_MODEL_MAX_CONTINUE_OVERRIDES`); fall through
        # and dispatch the next fix round exactly as if under budget. Mark
        # it for consumption once the dispatch below actually succeeds.
        override_pending_for = (work.repo_name, work.issue_number)

    # Build briefing and dispatch.  The fix worker escalates the model per
    # iteration (when pipeline.escalate_fix_model is enabled); compute it here
    # where the iteration is known and thread it into the dispatch.
    # #603: prepend the per-issue context digest (prior-attempt findings,
    # cross-repo deps) to the TOP of the -p fix briefing.  The interactive fix
    # path prefixes it at its own call site, so the shared _build_fix_briefing
    # stays pure (no double injection).
    from coord.state import issue_context_block  # noqa: PLC0415

    briefing = issue_context_block(work.repo_name, work.issue_number) + _build_fix_briefing(
        work, merged_findings, next_iteration, max_iter
    )
    # #3360: classify the review findings driving THIS bounce before letting
    # the iteration counter buy a bigger model — a request-changes review
    # that flags a compliance nit (ratchet, lint, files_forbidden) must not
    # climb the ladder just because it landed on a later iteration.  The
    # baseline rung comes off the board (what round N-1 really dispatched at)
    # rather than being replayed from the counter, so a compliance nit that
    # survives three rounds still never climbs.
    model = _fix_model_for_iteration(
        config, next_iteration,
        failure_text=merged_findings.body,
        issue_labels=cached_issue_labels(work.repo_name, work.issue_number),
        previous_model=last_fix_model_for_branch(
            board,
            repo_name=work.repo_name,
            issue_number=work.issue_number,
            branch=work.branch,
            before_iteration=next_iteration,
        ),
    )
    fix_failure: list[str] = []
    fix = _dispatch_fix(
        work, briefing, board, config, next_iteration,
        model=model, http_client=http_client,
        override_machine=override_machine, failure_detail=fix_failure,
        # The guard above already asked `may_dispatch_rework` about this
        # exact (repo, issue) and got an allow; every question it asks is a
        # live GitHub read, so one fix round asks once.
        rework_guard_checked=True,
    )

    if fix is None:
        # #3208: name the machine(s) actually tried and why, when
        # `_dispatch_fix` could produce one — falls back to the old generic
        # line only for a failure mode it can't attribute to a machine (e.g.
        # persistent DB contention recording the dispatched assignment).
        detail = (
            fix_failure[0] if fix_failure
            else "fix worker dispatch failed (agent unreachable or no capable machine)"
        )
        return [LoopAction(
            kind="no_work_found",
            assignment_id=review.assignment_id,
            detail=detail,
        )]

    if override_pending_for is not None:
        # The fix round the grant was for just dispatched successfully —
        # spend the override now, not back when the model granted it.
        record_ceiling_continue_override_consumed(
            *override_pending_for, assignment_id=fix.assignment_id,
        )

    # #3210: a request-changes review is itself evidence the branch is about
    # to be rewritten — same reasoning as the WORK-id door onto `coord fix`
    # (`coord.commands.plan_followup.fix`). If `work` already carries a UAT
    # verdict, it describes code that this fix round is about to supersede;
    # leaving it in place would let a stale PASSED clear the merge gate for
    # code no human has looked at (the dangerous direction #3210 reports).
    # Reset in-memory too, not just the DB write, so anything reading `work`
    # off THIS in-process `board` for the rest of this tick sees it cleared
    # immediately rather than on the next board reload.
    if work.uat_state is not None:
        from coord.state import record_uat_verdict  # noqa: PLC0415

        prior_uat_state = work.uat_state
        record_uat_verdict(assignment_id=work.assignment_id, uat_state=None)
        work.uat_state = None
        work.uat_reason = None
        work.uat_actor = None
        log.info(
            "auto_loop: cleared stale uat_state=%r on %s (#3210) — review "
            "%s's fix round is about to rewrite the code it described",
            prior_uat_state, work.assignment_id, review.assignment_id,
        )

    log.info(
        "auto_loop: dispatched fix worker %s for review %s (iteration %d/%d)",
        fix.assignment_id, review.assignment_id, next_iteration, max_iter,
    )
    return [LoopAction(
        kind="fix_dispatched",
        assignment_id=review.assignment_id,
        detail=(
            f"fix worker {fix.assignment_id} dispatched to {fix.machine_name} "
            f"(iteration {next_iteration}/{max_iter})"
        ),
    )]


def _build_fix_briefing(
    work: Assignment,
    findings,
    iteration: int,
    max_iter: int,
) -> str:
    """Assemble the briefing for the fix worker.  Pure function — easy to test.

    #1176: a ``type="test-author"`` source row gets test-authoring-flavored
    instructions instead — "make the acceptance suite pass" is actively
    wrong guidance for an oracle that must stay RED until the real
    implementation lands.

    #2302: a ``type="mock-author"`` source row (Gate A) gets its own
    variant for the same reason one level up the pipeline — the diff is a
    specification (``contract.md`` + rendered mocks), not an
    implementation, so "run tests, make them pass" is equally wrong there.

    For a plain work row, only the reviewer's blocking findings are required.
    Non-blocking concerns and nits are optional and limited to small edits in
    files the branch already changes, so a fix round stays close to the size
    of what actually blocked the merge.
    """
    if work.type == "test-author":
        return _build_test_author_fix_briefing(work, findings, iteration, max_iter)
    if work.type == "mock-author":
        return _build_mock_author_fix_briefing(work, findings, iteration, max_iter)

    lines: list[str] = [
        f"# Fix assignment (iteration {iteration}/{max_iter}): {work.issue_title}",
        "",
        f"You are fixing review findings for issue #{work.issue_number}.",
        (
            f"Work on branch `{work.branch or '(check your git branches)'}` — "
            "**do not change the branch name**."
        ),
        "",
        "## Reviewer findings to address",
        "",
        findings.body.strip(),
        "",
        "## Instructions",
        "",
        "1. Read the review findings above carefully.",
        (
            "2. Fix **every** item under the reviewer's *Blocking findings*. "
            "If the findings have no separate *Blocking findings* section, "
            "treat every finding as blocking."
        ),
        (
            "3. *Non-blocking concerns* and *Nits* are optional. Fix one only "
            "when it is a small edit inside a file this branch already "
            "changes. For a non-blocking item, do **not** add a new file, add "
            "or change public API, or edit a crate, package or language this "
            "branch does not already touch — leave it unfixed instead."
        ),
        (
            "4. In your final message, list each non-blocking concern or nit "
            "you did not fix, with one line on why."
        ),
        "5. Stay on the **same branch** — push your fixes to the existing branch.",
        "6. Run the project test suite and ensure all tests pass before pushing.",
        (
            f"7. This is fix iteration {iteration} of {max_iter} allowed. "
            "Fix every blocking finding completely so the next review can approve."
        ),
        "",
        "STATUS: reading review findings → implementing fixes → confidence: high",
        "",
    ]
    if work.briefing and work.briefing.strip():
        lines += [
            "## Original work briefing",
            "",
            work.briefing.strip(),
            "",
        ]
    return "\n".join(lines)


def _build_test_author_fix_briefing(
    work: Assignment,
    findings,
    iteration: int,
    max_iter: int,
) -> str:
    """Fix briefing for a ``type="test-author"`` slice (#1176).

    Findings here are almost always test-quality issues (a dead
    ``monkeypatch.setattr``, a fragile assertion that would false-fail a
    correct implementation) — not a request to implement anything. The
    acceptance suite must stay RED until the real implementation lands, so
    "run tests, make them pass" (the generic fix instruction) is actively
    wrong guidance and is deliberately NOT used here. The dispatcher pairs
    this briefing with ``TEST_AUTHOR_SYSTEM_PROMPT`` (independence rules,
    RED verification) — see ``_dispatch_fix``.
    """
    lines: list[str] = [
        f"# Test-author fix (iteration {iteration}/{max_iter}): {work.issue_title}",
        "",
        f"You are the independent acceptance-test author fixing review findings "
        f"against the acceptance suite for issue #{work.issue_number}.",
        (
            f"Work on branch `{work.branch or '(check your git branches)'}` — "
            "**do not change the branch name**."
        ),
        "",
        "## Reviewer findings to address",
        "",
        findings.body.strip(),
        "",
        "## Instructions",
        "",
        (
            "1. Read the reviewer findings above carefully — they are almost "
            "always test-quality issues (fragile assertions, stale/dead mocks, "
            "tests that would false-fail a correct implementation), not a "
            "request to implement anything."
        ),
        (
            "2. Fix **every** issue identified by the reviewer, in the "
            "acceptance suite under `tests/acceptance/` only."
        ),
        "3. Stay on the **same branch** — push your fixes to the existing branch.",
        (
            "4. Your tests MUST remain RED. Do NOT touch any implementation to "
            "make them pass. Run the driver's run command yourself and confirm "
            "the fixed tests still fail cleanly (not error out from a broken "
            "framework hookup)."
        ),
        (
            "5. Update the manifest if you added, removed, or renamed any test "
            "ids — merge with the existing manifest, don't clobber it."
        ),
        (
            f"6. This is fix iteration {iteration} of {max_iter} allowed. "
            "Address all findings completely so the next review can approve."
        ),
        "",
        "STATUS: reading review findings → fixing acceptance suite → confidence: high",
        "",
    ]
    if work.briefing and work.briefing.strip():
        lines += [
            "## Original test-author briefing",
            "",
            work.briefing.strip(),
            "",
        ]
    return "\n".join(lines)


def _build_mock_author_fix_briefing(
    work: Assignment,
    findings,
    iteration: int,
    max_iter: int,
) -> str:
    """Fix briefing for a ``type="mock-author"`` slice (#2302, Gate A).

    The diff here is a SPECIFICATION — ``contract.md`` plus rendered
    ``tests/acceptance/ms-NN/mocks/*`` — not an implementation. There is no
    suite to run, so "run the tests and make them pass" (the generic fix
    instruction) is actively wrong guidance, the same shape #1176 already
    fixed for ``test-author``. Findings on a Gate A review are almost
    always an internal-consistency defect: a mock depicting an end state
    that the contract's own stated rules cannot produce from the narrated
    input sequence — so the contract and the mocks must be reconciled to
    agree with each other in BOTH directions, not just patched locally.
    The dispatcher pairs this briefing with a bare ``type="mock-author"``
    dispatch (see ``_dispatch_fix``) — ``agent.py``'s own
    ``elif spec.type == "mock-author"`` branch supplies
    ``MOCK_AUTHOR_SYSTEM_PROMPT`` and its deny-list on its own, so no
    explicit ``system_prompt``/``deny_commands`` injection is needed here
    the way ``test-author`` (which has no such branch) requires.
    """
    lines: list[str] = [
        f"# Gate A fix (iteration {iteration}/{max_iter}): {work.issue_title}",
        "",
        (
            f"You are the independent mock-author fixing review findings "
            f"against the Gate A contract and mocks for issue "
            f"#{work.issue_number}."
        ),
        (
            f"Work on branch `{work.branch or '(check your git branches)'}` — "
            "**do not change the branch name**."
        ),
        "",
        "## Reviewer findings to address",
        "",
        findings.body.strip(),
        "",
        "## Instructions",
        "",
        (
            "1. Read the reviewer findings above carefully. Your diff is a "
            "SPECIFICATION (`contract.md` + rendered `mocks/*`), not an "
            "implementation — there is no suite to run and nothing to make "
            "pass. Findings on a Gate A review are almost always an "
            "internal-consistency defect: a mock depicting an end state "
            "that the contract's own stated rules cannot produce from the "
            "narrated input sequence."
        ),
        (
            "2. Fix **every** issue identified by the reviewer so the "
            "contract and the mocks agree with each other in BOTH "
            "directions — every rule the contract states must be reachable "
            "from the mocks' narrated sequence, and every state the mocks "
            "depict must be producible by the contract's stated rules."
        ),
        "3. Stay on the **same branch** — push your fixes to the existing branch.",
        (
            "4. Do NOT touch any file outside `tests/acceptance/ms-NN/`. "
            "Touching anything outside that directory is a mandatory "
            "`request-changes` for this assignment type — you are pinning "
            "the milestone's contract, not implementing it."
        ),
        (
            f"5. This is fix iteration {iteration} of {max_iter} allowed. "
            "Address all findings completely so the next review can approve."
        ),
        "",
        (
            "STATUS: reading review findings → reconciling contract and mocks "
            "→ confidence: high"
        ),
        "",
    ]
    if work.briefing and work.briefing.strip():
        lines += [
            "## Original mock-author briefing",
            "",
            work.briefing.strip(),
            "",
        ]
    return "\n".join(lines)


def _dispatch_fix(
    work: Assignment,
    briefing: str,
    board: Board,
    config: Config,
    iteration: int,
    *,
    model: str | None = None,
    http_client: httpx.Client | None = None,
    remote_branch_checker=None,
    override_machine: str | None = None,
    status_fetcher=None,
    failure_detail: list[str] | None = None,
    rework_guard_checked: bool = False,
) -> Assignment | None:
    """POST a fix assignment to the agent server.

    Prefers the same machine as the original worker (the branch is already
    checked out there). Falls back to any OTHER capable machine that is
    actually reachable right now (#3208) — see
    :func:`coord.dispatch.select_fix_machine`, the one function both doors
    onto ``coord fix`` use to answer "which machine" (#2096).

    *override_machine* — from ``coord fix --machine`` — pins the dispatch to
    exactly that machine (no fallback). *status_fetcher* is forwarded to
    :func:`coord.dispatch.select_fix_machine` for test injection. When the
    caller passes a *failure_detail* list, a human-readable reason is
    appended to it whenever this returns ``None`` — either naming the
    machine(s) tried and why (the #3208 fix for a bare "dispatch failed:
    timed out" with no named cause), or, when ``may_dispatch_rework``
    refuses before machine selection is ever attempted, that refusal's own
    reason.

    *rework_guard_checked* is for a caller that just asked
    :func:`coord.drive_queue.may_dispatch_rework` about this same
    ``(repo, issue)`` and got an allow — :func:`_dispatch_fix_for_review`
    is that caller. Every refusal the guard can reach is a LIVE GitHub read
    (a PR state per candidate branch, a base/head compare, a remote branch
    listing), so asking twice inside one fix round doubles that cost for an
    answer that cannot have changed in between. Default ``False`` keeps the
    guard mandatory for every other caller.

    #1176/#2302: the dispatched type mirrors ``work.type`` for any
    :data:`coord.models.SEALED_PATH_AUTHOR_TYPES` member (``"test-author"``,
    ``"mock-author"``) — those types are the ones ``coord/review.py``
    inverts its sealed-path tamper rule for, so a fix that needs to write
    back into ``tests/acceptance/ms-NN/`` must carry the same type as the
    row it's fixing or every round trips "TAMPER DETECTED" until the
    iteration cap burns out. ``test-author`` additionally needs
    ``TEST_AUTHOR_SYSTEM_PROMPT`` + its deny-list injected explicitly since
    ``agent.py`` has no dispatch-table branch for it; ``mock-author``
    doesn't — ``agent.py``'s own ``elif spec.type == "mock-author"`` branch
    supplies its system prompt and deny-list unconditionally. Every other
    source type still gets the long-standing plain ``"work"`` fix.

    Returns the new Assignment (already added to ``board.active``), or None
    on failure.
    """
    # #4134: the first gate, ahead of machine selection — #4133's incident
    # (quadraui#2825) was a fix leg re-dispatched ~22 times against a PR
    # that was already merged, because no dispatcher asked the live
    # question before firing. `may_dispatch_rework` is that one question;
    # every rework dispatch site answers it the same way (#2096/#2085).
    from coord.drive_queue import may_dispatch_rework  # noqa: PLC0415

    if not rework_guard_checked:
        allowed, reason = may_dispatch_rework(
            work.repo_name, work.issue_number, "fix", board=board,
        )
        if not allowed:
            log.warning(
                "auto_loop: NOT dispatching fix for %s — %s",
                work.assignment_id, reason,
            )
            if failure_detail is not None:
                failure_detail.append(reason)
            return None

    from coord.dispatch import (  # noqa: PLC0415
        backend_capability_from_title,
        describe_fix_machine_failure,
        fix_machine_capability_note,
        select_fix_machine,
    )

    # #4147: a request-changes fix must still land on a machine that can
    # verify the WHOLE diff, not just whichever machine the original
    # worker happened to be dispatched to — `select_fix_machine` used to
    # be entirely capability-blind, so a cross-backend diff's fix round
    # could silently stay on a machine that could never run part of its
    # own Test stage. Reuses `coord.smoke.required_capabilities` — the
    # SAME function `route_work_by_capability`'s original-dispatch routing
    # calls — rather than a second "what does this diff need" computation
    # (#2096, "one question, one answer").
    from coord.smoke import required_capabilities  # noqa: PLC0415

    repo_for_routing = config.repo(work.repo_name)
    required = list(required_capabilities(
        repo_for_routing.requires if repo_for_routing else (),
        work.files_allowed,
        config.smoke_tests.capability_rules,
    ))
    backend_cap = backend_capability_from_title(work.issue_title)
    if backend_cap and backend_cap not in required:
        required.append(backend_cap)
    failing_capability_sets = [tuple(required)] if required else []

    selection = select_fix_machine(
        original_machine_name=work.machine_name,
        repo_name=work.repo_name,
        machines=config.machines,
        override_machine_name=override_machine,
        status_fetcher=status_fetcher,
        failing_capability_sets=failing_capability_sets,
    )
    machine = selection.machine
    if machine is None:
        reason = describe_fix_machine_failure(
            work.machine_name, selection, override_machine_name=override_machine,
        )
        log.warning(
            "auto_loop: fix dispatch for %s declined: %s",
            work.assignment_id, reason,
        )
        if failure_detail is not None:
            failure_detail.append(reason)
        return None
    if selection.uncovered_failing_capabilities:
        briefing = briefing + fix_machine_capability_note(
            machine.name, selection.uncovered_failing_capabilities,
        )

    # #586: if we ended up routing to a different machine than the original
    # worker, the branch must exist on the remote so the fix worker can fetch
    # it.  If the worker never pushed, this assignment would crash in 2–3
    # seconds with no commits and no exit code — the classic branch-absent
    # silent failure.  Block early and surface a clear log message instead.
    if machine.name != work.machine_name and work.branch:
        repo_obj = config.repo(work.repo_name)
        if repo_obj is not None:
            _check_remote = remote_branch_checker or github_ops.branch_exists_on_remote
            if not _check_remote(repo_obj.github, work.branch):
                log.error(
                    "auto_loop: branch %r not on remote — cannot dispatch fix "
                    "to different machine %s; original worker %s must push "
                    "the branch to origin first",
                    work.branch, machine.name, work.machine_name,
                )
                return None

    repo_path = machine.repo_path(work.repo_name)
    if repo_path is None:
        return None

    repo = config.repo(work.repo_name)
    if repo is None:
        return None

    # #1176/#2302: preserve the source row's type for a sealed-path-author
    # slice fix (test-author, mock-author) — dispatching `type="work"`
    # sends a plain worker that is forbidden from (and never given the
    # system prompt authorizing) exactly the `tests/acceptance/**` path it
    # needs to fix. Derived from SEALED_PATH_AUTHOR_TYPES rather than a
    # hardcoded string so this stays in sync with that set — see the
    # FIX_DISPATCH_TYPES comment above for the class of bug that guards
    # against. Every other source type (including today's "work") keeps
    # the long-standing "work" fix.
    fix_type = work.type if work.type in SEALED_PATH_AUTHOR_TYPES else "work"

    payload = {
        "repo_name": work.repo_name,
        "repo_path": repo_path,
        "issue_number": work.issue_number,
        "issue_title": fix_round_title(work.issue_title, iteration),
        "briefing": briefing,
        "files_allowed": work.files_allowed,
        "files_forbidden": work.files_forbidden,
        "pull_repos": [],
        "type": fix_type,
        # #255: fix-loop dispatches inherit the repo's configured default
        # branch so the agent branches from origin/<default> rather than
        # any local-only ref.
        "branch": repo.default_branch or "main",
        # #target_branch: tell the agent to check out the ORIGINAL work's
        # branch rather than deriving a new one from the `[fix-N] …`
        # issue title.  Without this the fix worker pushed to a
        # new orphan branch and the existing PR never received the fix
        # commits (quadraui#166 hit this hard).
        "target_branch": work.branch,
    }
    # #4235 (part 3 of #4220): a workflow-mode issue's fix round must run
    # through the #4234 in-leg orchestrator too, not a plain single
    # session (#4174) — gated to `fix_type == "work"` the same way
    # `coord.agent.is_workflow_leg` gates every OTHER workflow opt-in to
    # `type == "work"`, and the same way `_run_workflow_leg`'s own dispatch
    # gate (`coord/agent.py`) requires `spec.type == "work"` before it ever
    # reads this flag — a sealed-path-author fix (test-author/mock-author)
    # keeps running single regardless of the original leg's mode. Only
    # sent when True — never False — same "don't 400 an older agent on an
    # unknown kwarg" discipline the `workflow` field already carries on
    # every other dispatch door onto it (`coord.dispatch.dispatch`).
    if fix_type == "work" and fix_leg_should_run_as_workflow(work.mode):
        payload["workflow"] = True
    if fix_type == "test-author":
        # `agent.py`'s dispatch table has no `elif spec.type == "test-author"`
        # branch — it relies on the caller supplying `system_prompt`
        # explicitly (mirrors `test_author.dispatch_test_author`). Without
        # this the fix worker gets the generic WORKER_SYSTEM_PROMPT, which
        # is what #1176 is about: it never authorizes editing
        # `tests/acceptance/**` and doesn't carry the independence /
        # stay-RED rules a test-author session needs.
        payload["system_prompt"] = TEST_AUTHOR_SYSTEM_PROMPT
        payload["deny_commands"] = test_author_deny_commands(config, work.repo_name)
    # #2302: no analogous branch for `fix_type == "mock-author"` — unlike
    # test-author, `agent.py`'s `elif spec.type == "mock-author"` branch
    # already supplies `MOCK_AUTHOR_SYSTEM_PROMPT` and unconditionally
    # appends `MOCK_AUTHOR_DENY_COMMANDS` regardless of `spec.deny_commands`,
    # so injecting either here would be redundant with what the agent-side
    # dispatch table already does purely from `type="mock-author"`.
    # Escalated model per bounce iteration (None when pipeline
    # .escalate_fix_model is disabled — preserves today's no-model behaviour).
    # The board record keeps the alias for legibility; the wire payload is
    # resolved through models.versions so claude -p gets an exact id when
    # one is pinned.
    if model is not None:
        payload["model"] = config.models.resolve(model)

    url = f"http://{machine.host}:{AGENT_PORT}/assign"
    client = http_client or httpx
    try:
        resp = client.post(url, json=payload, timeout=ASSIGN_POST_TIMEOUT_SECS)
        resp.raise_for_status()
        agent_response = resp.json()
    except (httpx.HTTPError, httpx.TimeoutException) as exc:
        log.warning("auto_loop: agent request failed for fix dispatch: %s", exc)
        return None

    fix_assignment = Assignment(
        machine_name=machine.name,
        repo_name=work.repo_name,
        issue_number=work.issue_number,
        issue_title=fix_round_title(work.issue_title, iteration),
        files_allowed=list(work.files_allowed),
        files_forbidden=list(work.files_forbidden),
        briefing=briefing,
        assignment_id=agent_response.get("id") or uuid.uuid4().hex[:12],
        status="running",
        branch=work.branch,
        pr_url=work.pr_url,
        dispatched_at=time.time(),
        type=fix_type,
        # Link back so the next review can find the work chain.
        review_of_assignment_id=work.assignment_id,
        # Iteration counter so the loop knows when to stop.
        review_iteration=iteration,
        # Escalated model for this bounce iteration (None preserves the
        # legacy behaviour where the agent picks claude -p's default).
        model=model,
        # #1176: carry over the JIT-slice correlation so the TUI's
        # per-issue Acceptance-Authoring mini-pipeline still recognizes
        # this fix as the same member issue's slice (None for every other
        # type, matching `test_author.dispatch_test_author`).
        for_issue_number=work.for_issue_number,
    )
    board.active.append(fix_assignment)

    try:
        record_dispatched_assignment(
            assignment=fix_assignment,
            repo_github=repo.github,
        )
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        if not is_lock_contention_error(exc):
            # Not the transient contention this guard exists for (#2538) —
            # a schema mismatch or malformed statement is a real bug and
            # must not be swallowed as an ordinary declined dispatch.
            raise
        # `record_dispatched_assignment` already retries transient
        # "database is locked" contention itself (coord.db.retry_on_locked,
        # via coord._record_dispatched_assignment_local) — this is only
        # reached once that bounded retry budget is exhausted. The fix
        # worker has already been POSTed to the agent above and is really
        # running; only the durable board-DB row failed to write. Treat it
        # the same as any other declined dispatch (no machine, agent
        # unreachable, …) rather than letting a transient lock crash the
        # whole caller (`coord merge`'s CI-fix queue, the review auto-loop,
        # …) — undo the in-memory append so a saved board never carries a
        # row this call never durably recorded, and let the caller's
        # existing "dispatch declined" handling take it from here.
        board.active.remove(fix_assignment)
        log.warning(
            "auto_loop: fix dispatch for %s hit persistent DB contention "
            "recording assignment %s (%s) — treating as not dispatched; "
            "will retry next run",
            work.assignment_id, fix_assignment.assignment_id, exc,
        )
        return None

    # #3696: this fix round is about to push fresh commits onto
    # `work.branch` — any Test-stage leg still running/queued against the
    # head it replaces is testing a commit that's about to stop existing.
    # Cancel it rather than let it finish and either waste a machine-hour
    # or (worse) fold a stale PASS into the new head's verdict.
    if work.branch:
        from coord.smoke import cancel_stale_smoke_legs  # noqa: PLC0415

        cancel_stale_smoke_legs(board, config, repo_name=work.repo_name, branch=work.branch)

    return fix_assignment


def _post_max_iterations_notice(
    work: Assignment, config: Config, *, completed_rounds: int | None = None,
) -> None:
    """Post a GitHub issue comment when the loop hits the iteration limit.

    #3322: *completed_rounds* overrides ``work.review_iteration`` for the
    "completed N fix round(s)" line. The auto-loop's cap check now reads the
    round count off the whole branch chain (:func:`next_fix_iteration`), and
    the ``work`` row it hands us may be the ORIGINAL iteration-0 row rather
    than the newest fix — reporting *its* counter would tell the human "0 fix
    rounds, which equals the maximum of 3".
    """
    from coord import github_ops  # noqa: PLC0415

    repo = config.repo(work.repo_name)
    if repo is None:
        return

    # rounds completed so far
    completed_rounds = (
        work.review_iteration if completed_rounds is None else completed_rounds
    )
    max_iter = config.pipeline.max_review_iterations
    body = (
        f"<!-- coord:event=auto_loop_stopped assignment={work.assignment_id} -->\n"
        f"## ⚠️ Auto-loop stopped — max review iterations reached\n\n"
        f"The review → fix cycle for issue **#{work.issue_number}** has "
        f"completed **{completed_rounds}** fix round(s) without receiving an "
        f"approval, which equals the configured maximum of "
        f"**{max_iter}** `pipeline.max_review_iterations`.\n\n"
        f"**Manual intervention required.** Options:\n"
        f"- Review the diff and the reviewer's latest findings, then dispatch "
        f"a fix manually with `coord assign`.\n"
        f"- Run `coord merge --force-merge` to merge the branch as-is "
        f"(if the review findings are acceptable).\n"
        f"- Bump `pipeline.max_review_iterations` in `coordinator.yml` "
        f"(currently `{max_iter}`) to allow more automated fix rounds.\n"
        f"- Adjust the issue scope and open a fresh issue.\n\n"
        f"Details:\n"
        f"- Assignment: `{work.assignment_id}`\n"
        f"- Branch: `{work.branch or '(unknown)'}`\n"
        f"- Completed fix rounds: {completed_rounds}/{max_iter}\n"
    )
    try:
        github_ops.post_issue_comment(repo.github, work.issue_number, body)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "auto_loop: failed to post max-iterations notice for %s: %s",
            work.assignment_id, exc,
        )


def _post_ceiling_decision_notice(
    work: Assignment,
    config: Config,
    decision: CeilingModelDecision,
    *,
    completed_rounds: int,
) -> None:
    """Act on a #4190 :func:`coord.review.decide_ceiling_action` decision
    whose ``action`` is NOT ``"continue"`` — the three call sites
    (`_dispatch_fix_for_review`, `run_for_fix_transition`, and
    `coord.review.dispatch_pending_reviews`'s own #1612 duplicate guard)
    all route here once they decide to stop rather than dispatch again.

    ``"escalate"`` (including every fallback case
    :func:`coord.review.decide_ceiling_action` itself resolves to on a
    model/parse failure or a spent continue-override cap) reuses
    :func:`_post_max_iterations_notice` verbatim — the ORIGINAL blind-stop
    notice, unchanged, so a model outage degrades to exactly today's
    behavior. ``"rescope"``/``"split"`` post a variant notice naming the
    model's own reasoning and (for ``rescope``) file the remainder it named
    as a follow-up issue in the SAME call — the issue's own "filing the
    remainder in the same action" ask. A failed follow-up filing still
    posts the notice (with a note to file it manually) rather than losing
    the stop notification entirely.
    """
    if decision.action == "escalate":
        _post_max_iterations_notice(work, config, completed_rounds=completed_rounds)
        return

    repo = config.repo(work.repo_name)
    if repo is None:
        return

    max_iter = config.pipeline.max_review_iterations
    followup_lines: list[str] = []
    if decision.action == "rescope":
        try:
            followup_number = github_ops.create_issue(
                repo.github,
                f"Remainder of #{work.issue_number} (filed by the #4190 "
                "ceiling model decision)",
                "Filed automatically by the bounded ceiling-model decision "
                f"(#4190) against #{work.issue_number}'s review → fix loop, "
                f"after it hit `pipeline.max_review_iterations` ({max_iter}) "
                "without an approval.\n\n## What\n\n" + decision.remainder,
            )["number"]
            followup_lines.append(f"- Remainder filed as #{followup_number}.\n")
        except Exception as exc:  # noqa: BLE001 — still post the stop notice below
            log.warning(
                "auto_loop: ceiling 'rescope' decision for %s could not "
                "file the remainder issue: %s", work.assignment_id, exc,
            )
            followup_lines.append(
                "- Could not automatically file the remainder as a new "
                f"issue ({exc}) — file it manually using the remainder "
                "text below.\n"
            )

    heading = (
        "ceiling model chose to rescope"
        if decision.action == "rescope"
        else "ceiling model recommends a split"
    )
    body_lines = [
        f"<!-- coord:event=auto_loop_stopped assignment={work.assignment_id} -->",
        f"## ⚠️ Auto-loop stopped — {heading}",
        "",
        f"The review → fix cycle for issue **#{work.issue_number}** has "
        f"completed **{completed_rounds}** fix round(s) without receiving an "
        f"approval, which equals the configured maximum of **{max_iter}** "
        "`pipeline.max_review_iterations`. Rather than stop blind, a "
        f"bounded `{decision.model_used}` call (#4190) reviewed the "
        f"remaining blocking finding(s) and chose **{decision.action}** "
        f"(confidence={decision.confidence:.2f}): {decision.reasoning}",
        "",
        f"Remainder scope named by the model:\n\n> {decision.remainder}",
        "",
        *followup_lines,
        "**Manual intervention still required.** Options:",
        "- Review the diff and the reviewer's latest findings, then "
        "dispatch a fix manually with `coord assign`.",
        "- Run `coord merge --force-merge` to merge the branch as-is "
        "(if the delivered part is acceptable on its own).",
        "- Adjust the issue scope and open a fresh issue.",
        "",
        "Details:",
        f"- Assignment: `{work.assignment_id}`",
        f"- Branch: `{work.branch or '(unknown)'}`",
        f"- Completed fix rounds: {completed_rounds}/{max_iter}",
    ]
    try:
        github_ops.post_issue_comment(repo.github, work.issue_number, "\n".join(body_lines))
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "auto_loop: failed to post ceiling %s notice for %s: %s",
            decision.action, work.assignment_id, exc,
        )


def _post_fix_round_ceiling_blocked_notice(work: Assignment, config: Config) -> None:
    """Post a GitHub issue comment when the review→fix dispatcher declines to
    fire because the drive-queue row for this (repo, issue) already gave up
    on the #2972 fix-round ceiling (#3756).

    Mirrors :func:`_post_max_iterations_notice`'s shape so operators see a
    consistent "auto-loop stopped, here's how to intervene" comment whichever
    of the two independent budgets actually stopped it.
    """
    from coord import github_ops  # noqa: PLC0415

    repo = config.repo(work.repo_name)
    if repo is None:
        return

    body = (
        f"<!-- coord:event=auto_loop_stopped assignment={work.assignment_id} -->\n"
        f"## ⚠️ Auto-loop stopped — fix-round ceiling already blocked (#3756)\n\n"
        f"A review on issue **#{work.issue_number}** requested changes, but "
        f"this issue's drive-queue row had already given up on the #2972 "
        f"fix-round ceiling and gone `blocked` — so no further fix worker "
        f"was dispatched, even though `pipeline.max_review_iterations` still "
        f"had budget left. The two counters are separate; this notice fires "
        f"when the drive-queue's gives up first.\n\n"
        f"**Manual intervention required.** Options:\n"
        f"- Review the diff and the reviewer's latest findings, then dispatch "
        f"a fix manually with `coord assign`.\n"
        f"- Run `coord merge --force-merge` to merge the branch as-is "
        f"(if the review findings are acceptable).\n"
        f"- `coord drive-queue` the issue again to give it a fresh fix-round "
        f"budget.\n\n"
        f"Details:\n"
        f"- Assignment: `{work.assignment_id}`\n"
        f"- Branch: `{work.branch or '(unknown)'}`\n"
    )
    try:
        github_ops.post_issue_comment(repo.github, work.issue_number, body)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "auto_loop: failed to post fix-round-ceiling-blocked notice for %s: %s",
            work.assignment_id, exc,
        )


# ── notify.py integration ─────────────────────────────────────────────────────

def run_for_fix_transition(
    assignment_id: str,
    config: Config,
    *,
    terminal_cache: dict | None = None,
) -> list[LoopAction]:
    """Entry point called from ``notify.run()`` for each completed fix worker.

    When a bounce-fix worker (``type="work"``, ``review_of_assignment_id``
    IS NOT NULL, title starting with ``"[fix-"``) completes, dispatch a fresh
    review against it so the review → fix → re-review cycle closes
    automatically without manual ``coord pr`` invocations.

    Caps re-review iterations at ``config.pipeline.max_review_iterations``
    using the fix worker's ``review_iteration`` field.  When
    ``fix.review_iteration >= max_review_iterations`` the loop has already
    used all its fix rounds, so no further review is dispatched and an
    ``iteration_cap_hit`` action is returned instead.

    Parameters
    ----------
    assignment_id:
        The completed fix worker's assignment ID.
    config:
        Parsed coordinator config.

    Returns
    -------
    list[LoopAction]
        ``[LoopAction(kind="review_dispatched", ...)]`` on success,
        ``[LoopAction(kind="iteration_cap_hit", ...)]`` when the cap is hit,
        ``[LoopAction(kind="disabled", ...)]`` when auto_loop is off,
        ``[LoopAction(kind="already_dispatched", ...)]`` when ``fix.
        review_state`` already reflects a prior dispatch/outcome (#3161
        review follow-up — closes the same-pass double-dispatch race with
        ``dispatch_pending_reviews``), or ``[]`` when the assignment is not
        found on the board or ``dispatch_review`` cannot find a capable
        machine.
    """
    if not config.pipeline.auto_loop:
        return [LoopAction(kind="disabled", assignment_id=assignment_id)]

    # #749: read_board()/write_board() route through the daemon when
    # board_service is configured — previously this always hit the local DB
    # directly regardless of thin-client status.
    board = read_board()

    fix = board.find_by_id(assignment_id)
    if fix is None:
        log.debug(
            "auto_loop: fix assignment %s not found on board — skipping",
            assignment_id,
        )
        return []

    # #3161 review follow-up: `dispatch_pending_reviews`'s bulk loop filters
    # its `eligible` list on `c.review_state in (None, "pending")` before it
    # ever calls `maybe_scoped_review_for_completed_fix`/`dispatch_review` —
    # so a row it already dispatched a review for (scoped or full;
    # `review_state` is set to `"dispatched"` by BOTH paths) is invisible to
    # a second pass. This function had no equivalent gate: within one
    # `coord notify` pass, `_dispatch_board_pending_reviews()` runs (and can
    # dispatch a review for `fix`, persisting `review_state="dispatched"`)
    # BEFORE the `fix_completions` loop reaches this function with a freshly
    # `read_board()`-loaded `fix` — but without this check the freshly-read
    # `review_state` was never consulted, so this function dispatched a
    # SECOND, fully independent review for the exact same delta every time.
    # `maybe_scoped_review_for_completed_fix`'s own in-flight check (below)
    # only catches a duplicate SCOPED dispatch; it can't stop the fallback
    # to `dispatch_review` from firing a redundant FULL review, because that
    # fallback's own dedup keys on `fix.assignment_id`, not the scoped
    # review's `review_of_assignment_id` chain — this gate is what actually
    # closes the race, by never letting either dispatch attempt happen a
    # second time for the same completed fix leg.
    if fix.review_state not in (None, "pending"):
        log.info(
            "auto_loop: NOT dispatching re-review for %s — review_state=%r "
            "already reflects a prior dispatch/outcome this pass (or an "
            "earlier one) handled",
            assignment_id, fix.review_state,
        )
        return [LoopAction(
            kind="already_dispatched",
            assignment_id=assignment_id,
            detail=(
                f"review_state={fix.review_state!r} — a review for this fix "
                "was already dispatched or resolved; not dispatching another"
            ),
        )]

    # #555: an *interactive* fix (provider_name="claude-pty") gets its re-review
    # from the human-attended TUI flow (leg 3 #517), never a headless metered
    # `claude -p` review. Skip the automatic re-review dispatch — mirrors the
    # dispatch_pending_reviews guard for the same interactive-blindness gap.
    if fix.provider_name == "claude-pty":
        log.info(
            "auto_loop: NOT dispatching headless re-review for %s — interactive "
            "fix (provider_name=claude-pty); re-review is human-attended",
            assignment_id,
        )
        return [LoopAction(
            kind="interactive_skip",
            assignment_id=assignment_id,
            detail=(
                "interactive fix — re-review is human-attended; "
                "no headless review dispatched"
            ),
        )]

    # #522: a fix worker that finished against already-merged/closed work must
    # not trigger another review. Guards the second flood vector (re-review
    # dispatch) the same way the fix-dispatch path is guarded above.
    if _work_is_terminal(fix, config, cache=terminal_cache):
        log.info(
            "auto_loop: NOT dispatching re-review for %s — issue #%s is "
            "terminal (merged/closed)",
            assignment_id, fix.issue_number,
        )
        fix.review_state = "done"
        write_board(board)
        return [LoopAction(
            kind="terminal_skip",
            assignment_id=assignment_id,
            detail=(
                f"issue #{fix.issue_number} already merged/closed — "
                "no re-review dispatched"
            ),
        )]

    max_iter = config.pipeline.max_review_iterations
    # Set when dispatching this fix's re-review, if it succeeds below, is
    # spending a #4190 continue override — only actually spent once that
    # dispatch succeeds (see `coord.review.record_ceiling_continue_override_
    # consumed`'s docstring).
    override_pending_for = None
    if fix.review_iteration >= max_iter:
        if not ceiling_model_decision_enabled():
            log.warning(
                "auto_loop: fix %s has review_iteration=%d >= "
                "max_review_iterations=%d — not dispatching another review",
                assignment_id, fix.review_iteration, max_iter,
            )
            # Surface the cap-hit as a persisted blocker: post a GitHub
            # comment so the operator sees it outside the TUI, mark the
            # board entry with a distinct review_state so `coord status`
            # shows an explicit blocker line, and save the board so the
            # state survives a coordinator restart.
            _post_max_iterations_notice(fix, config)
            fix.review_state = "cap_hit"
            write_board(board)
            return [LoopAction(
                kind="iteration_cap_hit",
                assignment_id=assignment_id,
                detail=(
                    f"fix iteration {fix.review_iteration} >= "
                    f"max_review_iterations {max_iter}; "
                    "not dispatching another review"
                ),
            )]
        # A "continue" grant for this issue may already be outstanding from
        # an earlier call to one of #4190's three ceiling-hit call sites but
        # not yet used — reuse it rather than re-consulting the model, which
        # would either answer differently or (more likely) have the cap gate
        # inside `decide_ceiling_action` deny a second "continue" outright,
        # discarding the still-unused first grant for nothing. See
        # `coord.review.ceiling_continue_override_pending`.
        if ceiling_continue_override_pending(fix.repo_name, fix.issue_number):
            log.info(
                "auto_loop: fix %s has review_iteration=%d >= "
                "max_review_iterations=%d, but issue #%s already has an "
                "outstanding #4190 continue grant — reusing it rather than "
                "consulting the model again",
                assignment_id, fix.review_iteration, max_iter, fix.issue_number,
            )
        else:
            decision = decide_ceiling_action(
                repo_name=fix.repo_name, issue_number=fix.issue_number,
                assignment_id=fix.assignment_id, branch=fix.branch,
                completed_rounds=fix.review_iteration, max_iter=max_iter,
                findings_body=_latest_blocking_findings_body(
                    fix.review_of_assignment_id or fix.assignment_id, board, config,
                    repo_name=fix.repo_name,
                ),
                config=config,
            )
            log.warning(
                "auto_loop: fix %s has review_iteration=%d >= max_review_iterations=%d "
                "— #4190 bounded model decided action=%s (confidence=%.2f, "
                "model=%s, fell_back=%s): %s",
                assignment_id, fix.review_iteration, max_iter, decision.action,
                decision.confidence, decision.model_used, decision.fell_back,
                decision.reasoning,
            )
            if decision.action != "continue":
                # Surface the cap-hit as a persisted blocker: post a GitHub
                # notice so the operator sees it outside the TUI, mark the
                # board entry with a distinct review_state so `coord status`
                # shows an explicit blocker line, and save the board so the
                # state survives a coordinator restart.
                _post_ceiling_decision_notice(
                    fix, config, decision, completed_rounds=fix.review_iteration,
                )
                fix.review_state = "cap_hit"
                write_board(board)
                return [LoopAction(
                    kind=f"iteration_cap_hit_{decision.action}",
                    assignment_id=assignment_id,
                    detail=(
                        f"fix iteration {fix.review_iteration} >= "
                        f"max_review_iterations {max_iter}; #4190 bounded model "
                        f"decided {decision.action}: {decision.reasoning}"
                    ),
                )]
        # action == "continue" (fresh or reused): fall through and dispatch
        # the re-review exactly as if under budget. Mark it for consumption
        # once the dispatch below actually succeeds — NOT here, since this
        # function may still defer to `dispatch_pending_reviews` (the #1612
        # test-gate check immediately below) without dispatching anything.
        override_pending_for = (fix.repo_name, fix.issue_number)

    # #1612: this is the *other* auto-dispatch path — `dispatch_pending_reviews`
    # (reached from reconcile()/`coord notify`) holds review dispatch until the
    # work carries a passed/skipped test verdict whenever
    # `pipeline.default_gates` orders Test before Review, but this fix-transition
    # path called `dispatch_review` directly, bypassing that gate entirely. A
    # fix round's review was therefore dispatched while its smoke test was
    # still `running` (or before it had even started), burning a metered
    # review on code of unknown quality. Mirror the gate here — but holding
    # cannot just `return []`: this function fires once, on the fix worker's
    # completion transition (`notify.py`'s `fix_completions`), and is never
    # re-entered, so a bare return would strand the row with no review ever
    # dispatched. Instead, set `review_state="pending"` so the row becomes
    # eligible for `dispatch_pending_reviews`, which runs every pass and
    # already carries the correct gate — this is a deferral to that path, not
    # a drop.
    # #4532: a baseline-red (#2170) classification must hold this gate the
    # SAME way a missing/failed verdict does — it is a statement about the
    # Test machine's own merge-base, not about the fix round, so it must
    # never independently satisfy "Test precedes Review" here any more than
    # it does in `coord.review.bulk_review_eligibility_blockers` (#2096: one
    # question, one answer — this call site is the OTHER auto-dispatch path
    # the comment above already names, and before this fix it alone could
    # still bypass the review.py gate by reaching `dispatch_review` directly
    # below on a bare "skipped" reading).
    from coord.state import is_baseline_red_confirmed_skip  # noqa: PLC0415

    test_gate_unmet = fix.test_state not in (
        "passed", "skipped",
    ) or is_baseline_red_confirmed_skip(fix.test_state, fix.test_confirmation)
    if config.pipeline.test_precedes_review() and test_gate_unmet:
        log.info(
            "auto_loop: NOT dispatching re-review for %s yet — test gate is "
            "active and fix.test_state=%r/test_confirmation=%r is not a "
            "genuine passed/skipped verdict; deferring to "
            "dispatch_pending_reviews",
            assignment_id, fix.test_state, fix.test_confirmation,
        )
        fix.review_state = "pending"
        write_board(board)
        return [LoopAction(
            kind="test_gate_held",
            assignment_id=assignment_id,
            detail=(
                f"test gate active — fix.test_state={fix.test_state!r} "
                f"(test_confirmation={fix.test_confirmation!r}) is not a "
                "genuine passed/skipped verdict; review_state set to "
                "'pending' for dispatch_pending_reviews to pick up once a "
                "real verdict lands"
            ),
        )]

    # `fix` must still be the newest done work-like leg on this issue — the
    # SAME question `bulk_review_eligibility_blockers` asks (via the SAME
    # `superseding_work_leg` helper) before `dispatch_pending_reviews`
    # dispatches anything, so this call site and the bulk pass can never
    # disagree about which leg a review belongs to. Between `fix` finishing
    # and this transition firing, a LATER leg on the same issue may already
    # have completed and superseded it (e.g. a second bounce-fix round
    # dispatched while this one's own re-review was still pending) —
    # without this check, `dispatch_review` below would still fire for
    # `fix`, anchoring `review_of_assignment_id` to the WRONG (superseded)
    # leg. Defer the same way the test-gate arm above does: hand it back to
    # 'pending' so `dispatch_pending_reviews` — whose own eligibility filter
    # already excludes a superseded leg — picks up the actual newest leg
    # instead.
    _newest = superseding_work_leg(fix, board)
    if _newest is not None:
        log.info(
            "auto_loop: NOT dispatching re-review for %s — superseded by "
            "newer work leg %s on the same issue; deferring to "
            "dispatch_pending_reviews",
            assignment_id, _newest.assignment_id,
        )
        fix.review_state = "pending"
        write_board(board)
        return [LoopAction(
            kind="superseded_skip",
            assignment_id=assignment_id,
            detail=(
                f"superseded by newer work leg {_newest.assignment_id} on "
                "the same issue — review_state set to 'pending' for "
                "dispatch_pending_reviews to target the real newest leg"
            ),
        )]

    # #3161: `fix` just completed with `review_of_assignment_id` set (this
    # function's own docstring contract) — try the SCOPED re-review path
    # first, exactly like `dispatch_pending_reviews`'s bulk loop, so this
    # unconditional-full-review call site doesn't win the race against
    # `dispatch_scoped_reviews_for_queue`'s merge-queue sweep. See
    # `coord.review.maybe_scoped_review_for_completed_fix`'s docstring for
    # why the race exists (both callers dispatch the moment `fix`
    # completes) and its own fail-closed fallback conditions.
    review = maybe_scoped_review_for_completed_fix(fix, board, config)
    if review is None:
        review = dispatch_review(fix, board, config)

    if review is None:
        log.warning(
            "auto_loop: dispatch_review returned None for fix %s "
            "(no capable machine or dedup check rejected the dispatch)",
            assignment_id,
        )
        return []

    # #3180: `dispatch_review` may have short-circuited mechanically
    # (coordinator-doc/sealed-path violation on the fix's own diff) and
    # already finalized `review` + propagated `fix.review_state="done"`
    # before returning — see `dispatch_pending_reviews`'s matching guard for
    # why stomping "dispatched" over that must be skipped here too.
    if review.status != "done":
        fix.review_state = "dispatched"
    if override_pending_for is not None:
        # The re-review the grant was for just dispatched successfully —
        # spend the override now, not back when the model granted it.
        record_ceiling_continue_override_consumed(
            *override_pending_for, assignment_id=fix.assignment_id,
        )
    write_board(board)

    log.info(
        "auto_loop: dispatched re-review %s for fix worker %s (iteration %d/%d)",
        review.assignment_id, assignment_id, fix.review_iteration, max_iter,
    )
    return [LoopAction(
        kind="review_dispatched",
        assignment_id=assignment_id,
        detail=(
            f"re-review {review.assignment_id} dispatched to "
            f"{review.machine_name} (fix iteration {fix.review_iteration}/"
            f"{max_iter})"
        ),
    )]


def run_for_review_transition(
    assignment_id: str,
    record: dict,
    entry: dict,
    config: Config,
    *,
    terminal_cache: dict | None = None,
) -> list[LoopAction]:
    """Entry point called from ``notify.run()`` for each completed review.

    Loads the board from the database, processes the review completion, saves
    the board if a fix worker was dispatched, and returns the list of actions
    taken.

    **May dispatch a metered fix worker** — this is the ``coord notify`` /
    drive-nudge entry point.  Callers that must not spawn one (the daemon
    drain) want :func:`propagate_review_verdict_for_transition` instead;
    ``tests/test_notify_drain.py::test_does_not_run_the_review_auto_loop``
    patches *this* name and asserts it is never called from a drain pass.

    Parameters
    ----------
    assignment_id:
        The completed review's assignment ID.
    record:
        The dispatched-assignment record dict (from ``load_dispatched()``).
    entry:
        The agent /status entry for this assignment (contains ``log_path``).
    config:
        Parsed coordinator config.
    """
    return _run_for_review_transition(
        assignment_id, record, entry, config,
        terminal_cache=terminal_cache, dispatch_fixes=True,
    )


def propagate_review_verdict_for_transition(
    assignment_id: str,
    record: dict,
    entry: dict,
    config: Config,
) -> list[LoopAction]:
    """#1663: the drain-safe half of :func:`run_for_review_transition`.

    Same board load / verdict resolution / parent-row write / persist, with
    :func:`_dispatch_fix_for_review` unreachable — a genuine ``request-changes``
    comes back as ``verdict_propagated`` rather than ``fix_dispatched``.

    A deliberately *separate public name*, not a keyword argument on
    ``run_for_review_transition``: the #476/#477 guard tests patch that symbol
    and assert it is never called from ``notify.run_drain``, and a flag would
    have made "the drain called the auto-loop entry point" indistinguishable
    from "the drain dispatched a fix worker" at the seam the guard watches.

    No ``terminal_cache``: nothing on this path calls ``_work_is_terminal``, so
    a drain pass makes no ``gh`` round-trips on behalf of this function.
    """
    return _run_for_review_transition(
        assignment_id, record, entry, config,
        terminal_cache=None, dispatch_fixes=False,
    )


def _run_for_review_transition(
    assignment_id: str,
    record: dict,
    entry: dict,
    config: Config,
    *,
    terminal_cache: dict | None = None,
    dispatch_fixes: bool = True,
) -> list[LoopAction]:
    """Shared body of the two review-transition entry points above."""
    if not config.pipeline.auto_loop:
        return [LoopAction(kind="disabled", assignment_id=assignment_id)]

    if record.get("type") != "review":
        return []

    # #749: read_board() routes through the daemon when board_service is
    # configured, instead of always hitting the local DB directly.
    board = read_board()

    review = board.find_by_id(assignment_id)
    if review is None:
        # Review not on board yet — it was recorded by notify but the board
        # might not be persisted.  Try looking it up by review_of_assignment_id
        # from the record dict and create a minimal proxy.
        log.debug(
            "auto_loop: review %s not found on board — cannot process", assignment_id
        )
        return []

    log_path: str | None = entry.get("log_path")
    # #fix-cli: include the agent's host so the auto-loop can fall back
    # to HTTP /logs/<id> when the local log isn't on this filesystem
    # (the gap that left quadraui#166 without a fix dispatch).
    machine_host: str | None = None
    machine_name = record.get("machine_name")
    if machine_name:
        machine = next((m for m in config.machines if m.name == machine_name), None)
        if machine is not None and machine.host:
            machine_host = machine.host
    actions = process_review_completion(
        review,
        board,
        config,
        log_path=log_path,
        machine_host=machine_host,
        terminal_cache=terminal_cache,
        dispatch_fixes=dispatch_fixes,
    )

    # See PERSIST_ACTION_KINDS for why each kind implies a board write.
    if any(a.kind in PERSIST_ACTION_KINDS for a in actions):
        write_board(board)

    return actions
