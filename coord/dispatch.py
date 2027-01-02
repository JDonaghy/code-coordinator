"""Dispatch approved assignments to agent servers and post briefings."""

from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Iterable, Sequence

import httpx

if TYPE_CHECKING:
    from datetime import datetime

    from coord.merge_queue import TrancheMergeResult
    from coord.milestone_dispatch import OracleReadiness
    from coord.models import Board, RideAlongMember, TrancheChild, TrancheRow
    from coord.preflight_size import SizeScore
    from coord.smoke import SmokeCommand

from coord import github_ops
from coord.comments import (
    format_advisory,
    format_briefing,
    format_completion,
    format_failure,
    format_needs_decomposition,
    format_refused_policy,
    format_refused_premise,
)
from coord.config import Config, SmokeRule
from coord.dispatch_liveness import check_dispatch_liveness, record_dispatch_refusal
from coord.models import (
    EPIC_DECOMPOSE_TYPE,
    MODE_WORKFLOW,
    Assignment,
    Machine,
    Proposal,
    Repo,
    coordinator_doc_overlap,
    coordinator_owned_docs,
    path_is_sealed_entry,
)

AGENT_PORT = 7433

# #3214: format-converter#6 — a UAT fix-up `coord fix --force` dispatch
# timed out identically twice, 19 minutes apart, against a machine that
# `coord.dispatch.select_fix_machine`'s own LIVE reachability probe (a
# separate, ~3s `/status` GET — see `coord.network.fetch_status`) had
# already confirmed was up. The agent's own `POST /assign` handler
# (`coord/agent_app.py`) runs `server.assign()` INLINE on its event loop and
# does real blocking `git worktree add` work there (documented in that
# handler's own #3145 audit note) — ordinary git/process latency, not the
# 600s-class `build_command` a worker session can take, but routinely more
# than a few seconds on a loaded host or a large repo. The bare `timeout=15`
# a POST to `/assign` used to carry was tuned for a fast confirm-and-202
# response, not for the endpoint it actually calls, so a machine that was
# genuinely reachable and genuinely working still surfaced as a bare
# "dispatch failed: timed out" indistinct from an unreachable one.
#
# This is not unique to `coord fix` — every one of this repo's `POST
# /assign` call sites (`dispatch()` below, plus `auto_loop.py`,
# `conflict_fix.py`, `gate_b.py`, `review.py` x2, `smoke.py`, `reconcile.py`,
# `test_author.py`, and `test_chat.py`) hits the identical blocking handler,
# so all of them share this constant rather than each carrying its own
# hand-tuned `timeout=15` (#2096: one question, one answer). Exported (no
# leading underscore) so those modules can import it instead of re-deriving
# their own value.
#
# Raised well past ordinary worktree-setup latency — this bounds ACTUAL
# unreachability, not a slow-but-working `/assign`. The `coord fix` callers
# already screen out unreachability with a live pre-probe before ever
# reaching this timeout. #3353: `coord approve` (`coord/commands/
# dispatch.py`) and `coord milestone dispatch` (`coord/milestone_dispatch.
# py`) now do too — both wire `dispatch()`'s `status_fetcher` param, which
# turns on `route_work_by_liveness`'s pre-POST reachability check for
# `type="work"` and reroutes around a dead proposed machine instead of ever
# reaching this timeout for it. `coord assign` (`coord/commands/
# dispatch_workers.py`'s `_dispatch_headless`) is wired the same way.
# `coord/commands/plan_followup.py`'s plain follow-up dispatch does NOT opt
# in — its callers that care about reachability already resolve a live
# machine via `select_fix_machine` before ever building the Proposal (see
# `_dispatch_followup`'s `machine_name` param docstring) — so a genuinely
# dead machine reached THAT path still takes up to 60s to fail here instead
# of 15s, an accepted latency trade-off against a worker that legitimately
# just needs more time to set up a worktree.
ASSIGN_POST_TIMEOUT_SECS = 60.0

_log = logging.getLogger(__name__)


class DispatchRefused(ValueError):
    """A pre-dispatch guard's refusal — deterministic, not transient (#1844).

    Raised by :func:`enforce_oracle_readiness`, :func:`enforce_epic_
    dispatch_guard`, and (#3376) the STRUCTURAL DISPATCH-LIVENESS GATE
    (`coord.dispatch_liveness.check_dispatch_liveness`, covering all three
    of its predicates — a closed issue, an already-merged branch, or a
    machine that fails its credential/health probe) instead of a plain
    ``ValueError``: all of these refuse on a condition that CANNOT change
    between attempts on this same target (no acceptance slice exists yet;
    a tracking issue carries the epic label; the issue is already closed;
    the same dead-credential machine is still dead a moment later),
    unlike the other ``ValueError``s ``dispatch()`` can raise (an unresolved
    machine/repo_path, the #437 TOS gate, a provider/machine capability
    mismatch) which this deliberately leaves alone — those are refusals too,
    but reclassifying their retry-worthiness is outside what this issue
    covers, and several of them ARE operator-fixable in ways a running fleet
    can race (e.g. adding a capability to a machine's config while `coord
    drive-queue` is ticking). Reusing this ONE exception (#2096: "one
    question, one answer") rather than adding a second, competing
    "this refusal doesn't count" concept is what makes #3376's charging
    rule ("a dispatch refused by the liveness precondition costs the issue
    nothing") a byte-for-byte reuse of the `EXIT_DISPATCH_REFUSED` handling
    `coord.drive` already built for #1844, instead of a second accounting
    path that could quietly disagree with it.

    A subclass of ``ValueError``, not a new hierarchy: every existing
    ``except ValueError`` catch (CLI error handling, tests asserting the
    message) keeps working completely unchanged — `str(exc)` is still the
    plain refusal text. Only a caller that specifically wants to know "was
    this refusal deterministic" (``coord drive``'s subprocess boundary, via
    ``coord assign``/``coord approve-plan``/``coord fix`` mapping THIS
    exception — and no other — to ``coord.drive.EXIT_DISPATCH_REFUSED``)
    needs to catch it by name.
    """


def enforce_oracle_readiness(
    *, proposal_type: str, repo: Repo | None, config: Config, issue_number: int,
) -> "OracleReadiness | None":
    """#1138: hard-gate a ``type="work"`` dispatch on the issue-level oracle
    gate (:func:`coord.milestone_dispatch.issue_oracle_ready`) — refuses an
    issue that belongs to an oracle-opted-in milestone (Gate A already
    satisfied) but has no JIT-authored acceptance slice yet, or whose repo
    declares a driver ``kind`` this install doesn't implement.

    Raises :class:`DispatchRefused` on refusal — a :class:`ValueError`
    subclass (#1844), so callers get "refuse cleanly" for free via their
    existing ``except ValueError`` handling (``coord approve``, ``coord
    assign``, ``coord milestone dispatch``) with zero CLI-layer changes, same
    as before this was split out from a plain ``ValueError``. Distinct from
    it specifically so `coord drive`'s subprocess boundary can tell THIS
    refusal — deterministic, no acceptance slice will appear on retry —
    apart from a transient one (missing ``repo_path``, the #437 TOS gate).

    Cheap no-op — no network call — for every dispatch outside #1138's
    scope: non-work proposal types (``plan``, ``review``, ``smoke``, ...),
    an unknown repo, or a repo with no ``acceptance.drivers`` entry
    configured (``has_driver`` is a local dict lookup). Shared by the
    headless ``dispatch()`` POST below and the ``--interactive``
    human-attended work launcher (``_dispatch_interactive_work``, which
    never calls ``dispatch()``) so both flavours of Work dispatch are
    covered, not just the unattended one.

    Fails OPEN (proceeds, doesn't gate) if the issue itself can't be
    fetched — mirroring the fail-soft posture the rest of the oracle-loop
    machinery already uses (``oracle_loop_contract_block``, #945: "never let
    a [...] read break dispatch"). By the time ``dispatch()`` runs, the
    caller has already successfully fetched this same issue once (for its
    title/briefing) moments earlier, so a failure here is a genuine
    transient blip, not a sign the issue doesn't exist — treating it as a
    hard stop would turn a GitHub hiccup into a fleet-wide outage for every
    oracle-configured repo, which is a worse failure mode than the gap
    #1138 closes.

    Returns the :class:`coord.milestone_dispatch.OracleReadiness` verdict
    it computed (``None`` for every cheap-no-op / fail-open case above) —
    (#2166) so ``dispatch()`` can build the worker-briefing oracle-loop
    contract block from THIS SAME verdict instead of re-deriving "does a
    slice exist" via a second, independent read. Before this, the gate
    read the default branch over ``gh`` while the briefing separately
    scanned the dispatching host's local base checkout for a manifest —
    two sources that silently disagreed whenever that checkout lagged
    (#2166's split-brain). One call, reused for both the pass/fail
    decision and the text the worker sees, makes that disagreement
    structurally impossible rather than merely rare.
    """
    if proposal_type != "work" or repo is None:
        return None
    if not config.acceptance.has_driver(repo.name):
        return None

    from coord import github_ops  # noqa: PLC0415
    from coord.milestone_dispatch import issue_oracle_ready  # noqa: PLC0415

    try:
        issue_data = github_ops.get_issue(repo.github, issue_number)
    except RuntimeError:
        return None

    milestone_number = (issue_data.get("milestone") or {}).get("number")
    issue_labels = [lbl.get("name", "") for lbl in (issue_data.get("labels") or [])]

    readiness = issue_oracle_ready(
        repo, config, milestone_number, issue_number, issue_labels,
    )
    if readiness.reason is not None:
        raise DispatchRefused(readiness.reason)
    return readiness


def enforce_epic_dispatch_guard(
    *, proposal_type: str, repo: Repo | None, config: Config, issue_number: int,
) -> None:
    """#1314: refuse a dispatch that would auto-close an epic/tracking issue
    on merge (``proposal_type`` in :data:`coord.models.CLOSES_ISSUE_TYPES`,
    e.g. ``"work"``) when *issue_number* itself carries the ``"epic"``
    label (:data:`coord.milestone_order.TRACKING_ISSUE_LABEL`).

    The #1077/#1142 ``CLOSES_ISSUE_TYPES`` split (see ``coord/models.py``)
    already assumes only ``mock-author``/``test-author``/``epic-decompose``
    (#3132) are ever dispatched directly against a tracking issue's own
    number — a small correction to an already-merged Gate-A contract, with
    no properly-typed tool for it yet, falls back to a plain ``coord
    assign`` (``type="work"``) instead. That silently breaks the same
    assumption a ``type="work"`` merge relies on everywhere else: that
    ``issue_number`` is real, resolvable work, not a milestone's tracking
    issue. Hit in practice against epic #1120's Gate A contract (PR #1312)
    — this is the dispatch-time half of the fix; ``coord/commands/
    plan_followup.py``'s ``pr()`` command independently checks the same
    label so the PR body never carries the closing keyword even for an
    already-dispatched assignment.

    This function's own scope is narrow — it only ever raises for
    *proposal_type* in :data:`coord.models.CLOSES_ISSUE_TYPES` (``"work"``).
    A ``type="epic-decompose"`` dispatch against the SAME epic is a no-op
    here (never enters the ``CLOSES_ISSUE_TYPES`` check at all) — that is
    the whole point of #3132: the properly-typed dispatch this docstring
    used to say didn't exist yet. See
    :data:`coord.models.EPIC_DECOMPOSE_TYPE` /
    :func:`epic_decompose_briefing` for what that dispatch actually briefs.

    Override: label the issue ``oracle:exempt`` (the existing "I know what
    I'm doing, let this bypass oracle-loop-specific gating" signal — see
    :func:`enforce_oracle_readiness`) to dispatch anyway — or, preferably
    since #3132, use ``type="epic-decompose"`` instead, which needs no
    override at all. Raises :class:`DispatchRefused` on refusal (#1844) —
    same deterministic-refusal reasoning as :func:`enforce_oracle_readiness`,
    and still a :class:`ValueError` under the hood, so callers get "refuse
    cleanly" for free via their existing ``except ValueError`` handling.

    Fails OPEN (proceeds) if the issue can't be fetched or *repo* is
    ``None`` — mirrors :func:`enforce_oracle_readiness`'s posture; a
    transient GitHub read failure must not turn into a fleet-wide dispatch
    outage.

    Scoped to repos with an ``acceptance.drivers`` entry configured (same
    cheap no-op test :func:`enforce_oracle_readiness` uses) — a local dict
    lookup, no network call, for every dispatch outside this scope. #1314's
    actual failure mode is inherent to the oracle loop's own convention of
    dispatching ``mock-author``/``test-author`` against a tracking issue's
    number in the first place; a repo with no acceptance driver has no such
    convention, so this intentionally does not add a `gh` round-trip to
    every "work" dispatch fleet-wide for a scenario that can't arise there.
    A plain (non-oracle) repo whose operator manually dispatches "work"
    against an epic's own number is a real but separate gap, same as the
    one #1138's oracle-readiness gate already accepts for the same reason.
    """
    from coord.models import CLOSES_ISSUE_TYPES  # noqa: PLC0415

    if proposal_type not in CLOSES_ISSUE_TYPES or repo is None:
        return
    if not config.acceptance.has_driver(repo.name):
        return

    from coord.milestone_order import TRACKING_ISSUE_LABEL  # noqa: PLC0415

    try:
        issue_data = github_ops.get_issue(repo.github, issue_number)
    except RuntimeError:
        return

    issue_labels = {lbl.get("name", "") for lbl in (issue_data.get("labels") or [])}
    if TRACKING_ISSUE_LABEL not in issue_labels or "oracle:exempt" in issue_labels:
        return

    raise DispatchRefused(
        f"refusing type={proposal_type!r} dispatch against #{issue_number}: it "
        f"carries the {TRACKING_ISSUE_LABEL!r} label (a milestone tracking/epic "
        "issue) — merging this would close the epic while its real sub-issues "
        "stay open/untouched (#1314). If this is a deliberate meta-level "
        "dispatch against the tracking issue's own number (e.g. a Gate-A "
        "contract correction), label the issue 'oracle:exempt' to override, "
        "or use a properly-typed dispatch instead — e.g. `coord acceptance "
        "mock <repo> <tracking_issue> --amend '<correction>'` for a "
        "targeted fix to an already-merged Gate-A contract (#1315), or "
        "`coord assign <machine> <repo> <tracking_issue> --type "
        "epic-decompose` to hand the epic to a worker for in-pickup "
        "decomposition (#3132) — that type never trips this guard."
    )


def may_dispatch_conflict_fix(mergeable: bool | None) -> bool:
    """#4563: the one predicate every ``type="conflict-fix"`` dispatcher
    must consult before firing — is there actually a merge conflict for a
    conflict-fix leg to resolve?

    *mergeable* is the caller's own reading of
    :func:`coord.github_ops.check_pr_mergeable` (or the same bool-or-None
    vocabulary read off a cached gate snapshot): ``True`` for GitHub's
    confirmed ``MERGEABLE``, ``False`` for confirmed ``CONFLICTING``,
    ``None`` for ``UNKNOWN``/not yet computed.

    Refuses ONLY the confirmed-clean case (``mergeable is True``) — a PR
    GitHub already reports as cleanly mergeable has no content conflict
    for a conflict-fix leg to do anything about, so dispatching one
    anyway just spends a no-op leg (quadraui#4103: four conflict-fix legs
    in a row against a branch whose real, and only, problem was red CI).
    ``False`` (a real, confirmed conflict) and ``None`` (not yet known —
    failing open, same posture every other live-evidence read in this
    fleet takes on an unconfirmed reading) both still allow dispatch.
    """
    return mergeable is not True


def _sealed_verify_kwargs(config: Config, repo: Repo) -> dict:
    """``sealed_paths=``/``sealed_repo_root=`` kwargs for
    :func:`coord.preflight_size.verify_split_proposal`'s check 7 (#4176),
    resolved from what :func:`enforce_preflight_guard` already has in
    scope — *config* and *repo* — rather than the common case that
    function's own docstring describes ("most callers have neither a
    resolved driver nor a local checkout in hand"), which does not hold
    here.

    ``{}`` (check 7 finds nothing, same fail-open posture as not passing
    these at all) when the repo has no acceptance driver, or this machine
    has no local clone of it (:func:`coord.repo_onboard.local_clone_path`
    — not every machine running this gate has *repo* checked out).
    """
    sealed_paths = config.acceptance.sealed_paths(repo.name)
    if not sealed_paths:
        return {}
    from coord.repo_onboard import local_clone_path  # noqa: PLC0415

    repo_root = local_clone_path(config, repo.name)
    if repo_root is None:
        return {}
    return {"sealed_paths": sealed_paths, "sealed_repo_root": repo_root}


@dataclass(frozen=True)
class PreflightGuardResult:
    """What :func:`enforce_preflight_guard` already computed on its way to
    NOT refusing (#4242) — handed back to the caller instead of silently
    discarded, so :func:`coord.preflight_size.choose_work_mode` doesn't
    need a second `get_issue`/scoring pass for the same issue.

    ``score`` is `None` whenever the gate never reached the heuristic
    scorer at all (non-`"work"` proposal, unresolved repo, the guard off
    for this repo, an unfetchable or closed issue) — every one of those is
    the EARLY-RETURN path, before `score_issue_size` is ever called.

    ``triage_cleared`` is `True` only on the ONE path where a size-triage
    review for this exact issue already reached a terminal status and did
    NOT split it (a PROCEED verdict, an unparseable/unfetchable log, or a
    SPLIT verdict the mechanical gate rejected) — see the "already
    triaged" branch below. `False` everywhere else, including "never
    triaged at all" and "triage is still in flight", which both read
    identically to `choose_work_mode` (score.triage_worthy gates on its
    own un-cleared default).
    """

    score: "SizeScore | None"
    triage_cleared: bool


_PREFLIGHT_GUARD_NOT_SCORED = PreflightGuardResult(score=None, triage_cleared=False)


def enforce_preflight_guard(
    *,
    proposal_type: str,
    repo: Repo | None,
    config: Config,
    issue_number: int,
    machine: Machine | None = None,
    board: "Board | None" = None,
) -> PreflightGuardResult:
    """#3817: pre-dispatch half of the preflight decomposition guard.

    Two checks run in order, both short-circuiting straight to a split
    when they fire:

    1. #3866: a fully mechanical decomposition-rule check — when the repo
       has declared a one-backend-per-issue rule
       (`PreflightGuardRepoConfig.backends`) and the issue's own scope
       names more than one of those backends
       (`coord.preflight_size.detect_cross_backend_scope`), it is split
       immediately into a seam issue plus one child per backend with no
       paid agent involved at all.
    2. Falling through #1, scores the issue with the free heuristic
       scorer (`coord.preflight_size.score_issue_size`, #3815) and, when
       it comes back `triage_worthy`, defers the original dispatch and
       hands the issue to the paid size-triage agent
       (`coord.decomposition_chat.dispatch_size_triage_review`, #3818)
       instead.

    Both paths reuse the same deterministic-refusal shape as
    :func:`enforce_oracle_readiness` / :func:`enforce_epic_dispatch_guard`,
    reusing :class:`DispatchRefused` rather than inventing a second "this
    refusal doesn't count" concept (#2096).

    Cheap no-op — no network call — unless *proposal_type* is ``"work"``,
    *repo* is resolved, and ``config.preflight_guard_enabled(repo.name)``
    is `True` (the fleet kill switch AND the per-repo opt-in, see
    `Config.preflight_guard_enabled`). Fails OPEN (returns, doesn't gate)
    if the issue can't be fetched, same posture as the other two gates —
    a GitHub hiccup must never turn into a fleet-wide dispatch outage.

    *machine*/*board* default `None` for callers that still dispatch
    without a board in scope (e.g. the chat-continuation path) — for
    those this falls through and the original dispatch proceeds
    unchanged, identical to the repo not being opted in, since there
    would be no board to dedup/record the triage dispatch against.
    Production chokepoints (`coord assign`/`coord drive`'s WORK stage,
    the drive-queue auto-drain tick, `coord approve`) all resolve a real
    board and pass it through.

    The triage dispatch itself only fires once per issue *within the
    board's retention window*: a matching `review_target`, scoped to this
    *repo* (issue numbers collide across repos), already present in
    `board.active` *or* `board.completed` (terminal statuses per
    `coord.dao.TERMINAL_STATUSES`, which includes `advisory`/
    `refused_policy`/`refused_premise` — an assignment can go terminal
    without ever being moved out of `active`) means a triage session has
    already run or is running, so this never re-scores and re-dispatches
    a fresh paid session on every retry. A size-triage row can also sit
    non-terminal (e.g. `finalizing`) for the notify-drain window, during
    which this gate correctly keeps refusing. A terminal row ages out of
    the board projection after its retention window (`coord.dao`'s
    `_DEFAULT_BOARD_RETENTION_DAYS`), so re-dispatching the *same* flagged
    issue long after that will spawn one more paid triage session — bounded
    per window, not a one-time guarantee.

    Once a matching triage assignment reaches a terminal status, its
    verdict is consumed rather than ignored: the assignment's raw agent
    log is fetched and parsed with
    `coord.decomposition_chat.parse_size_triage_response`. A PROCEED
    verdict — or anything that fails to fetch or parse — falls through
    to let the original dispatch proceed unchanged (fail-open, same
    posture as the rest of this gate). A SPLIT verdict is mechanically
    re-checked with `coord.preflight_size.verify_split_proposal`; only
    once that passes is the epic + chained children actually filed and
    queued (`coord.decomposition_chat.file_and_queue_split_proposal`),
    superseding the original. A gate-rejected split also falls through
    to the original dispatch — a broken epic is never filed.

    Returns a :class:`PreflightGuardResult` (#4242) on every fall-through
    path instead of ``None`` — the same `SizeScore` this call already
    computed, and whether a terminal non-split triage was found — so
    `coord.preflight_size.choose_work_mode` can read off this ONE call's
    work rather than re-fetching/re-scoring the same issue a second time.
    Every refusal path still raises :class:`DispatchRefused` exactly as
    before; a caller that gets a return value at all is, by construction,
    on a path this gate decided not to block.
    """
    if proposal_type != "work" or repo is None:
        return _PREFLIGHT_GUARD_NOT_SCORED
    if not config.preflight_guard_enabled(repo.name):
        return _PREFLIGHT_GUARD_NOT_SCORED

    try:
        issue_data = github_ops.get_issue(repo.github, issue_number)
    except RuntimeError:
        return _PREFLIGHT_GUARD_NOT_SCORED

    # #3830: a now-closed issue never re-enters the triage/split path. The
    # common way this fires is the *success* case this gate itself just
    # produced — `file_and_queue_split_proposal` already superseded
    # (closed) this exact issue on a previous pass — but it also covers an
    # issue closed for any other reason. Without this, a retry (`coord
    # drive-queue remove && add`, a manual `coord assign`, `coord
    # approve`, ...) re-scores a still-`triage_worthy` body, re-finds the
    # same terminal triage assignment below, and re-files a second epic +
    # a duplicate set of children every time. `state` is already on this
    # same `get_issue` response, so this costs no extra fetch.
    if str(issue_data.get("state") or "").upper() == "CLOSED":
        return _PREFLIGHT_GUARD_NOT_SCORED

    # #3866: the decomposition-rule check — fully mechanical, no paid agent
    # involved — runs before the heuristic scorer below. A repo that has
    # declared a one-backend-per-issue rule (`PreflightGuardRepoConfig.
    # backends`, non-empty) and an issue whose scope names more than one of
    # those backends is split immediately into a seam issue plus one child
    # per backend, reusing the same `verify_split_proposal` /
    # `file_and_queue_split_proposal` path a paid SPLIT verdict uses below
    # — no need to spend a triage session deciding something this
    # deterministic. A repo with no declared backends (the common case,
    # today, for every repo) sees `detect_cross_backend_scope` short-circuit
    # on `len(backends) < 2` and this falls through unchanged.
    backend_names = config.preflight_guard.for_repo(repo.name).backends
    if backend_names:
        from coord.preflight_size import (  # noqa: PLC0415
            build_cross_backend_split_proposal,
            detect_cross_backend_scope,
            verify_split_proposal,
        )

        named = detect_cross_backend_scope(
            title=issue_data.get("title"),
            body=issue_data.get("body"),
            backends=backend_names,
        )
        if named:
            cross_backend_proposal = build_cross_backend_split_proposal(
                repo_name=repo.name,
                issue_number=issue_number,
                issue_title=issue_data.get("title") or f"issue #{issue_number}",
                issue_body=issue_data.get("body"),
                named_backends=named,
            )
            if cross_backend_proposal is not None:
                cross_backend_verification = verify_split_proposal(
                    cross_backend_proposal,
                    **_sealed_verify_kwargs(config, repo),
                )
                if cross_backend_verification.ok:
                    from coord.decomposition_chat import (  # noqa: PLC0415
                        file_and_queue_split_proposal,
                    )

                    epic_number = file_and_queue_split_proposal(
                        proposal=cross_backend_proposal,
                        verification=cross_backend_verification,
                        repo=repo,
                    )
                    if epic_number is None:
                        # #4077: `file_and_queue_split_proposal` itself
                        # refused — its own re-read found issue #{issue_number}
                        # already superseded by an earlier split (closed, or
                        # already carrying the "Superseded by #N — split
                        # into" comment). Nothing was filed on THIS call, so
                        # refusing with that truthful reason, not claiming a
                        # split that never happened.
                        raise DispatchRefused(
                            f"issue #{issue_number} named {len(named)} "
                            f"backends ({', '.join(named)}) in a repo with "
                            "a one-backend-per-issue rule, but an earlier "
                            "split attempt already superseded it — refusing "
                            "to dispatch the original rather than re-filing "
                            "a split for it."
                        )
                    raise DispatchRefused(
                        f"issue #{issue_number} named {len(named)} backends "
                        f"({', '.join(named)}) in a repo with a "
                        "one-backend-per-issue rule — split by the preflight "
                        f"decomposition-rule check into epic #{epic_number}; "
                        "the original is superseded, work continues on the "
                        "seam and per-backend children."
                    )

    from coord.preflight_size import score_issue_size  # noqa: PLC0415

    thresholds = config.preflight_guard.for_repo(repo.name).resolve_thresholds()
    score = score_issue_size(
        body=issue_data.get("body"),
        labels=issue_data.get("labels") or [],
        thresholds=thresholds,
    )
    if not score.triage_worthy:
        return PreflightGuardResult(score=score, triage_cleared=False)

    if machine is None or board is None:
        # No board in scope at this call site — fall through rather than
        # refusing with no way for the refusal to ever clear.
        return PreflightGuardResult(score=score, triage_cleared=False)

    from coord.decomposition_chat import (  # noqa: PLC0415
        SIZE_TRIAGE_PENDING_MARKER,
        SizeTriageError,
        dispatch_size_triage_review,
        size_triage_review_target_for,
    )
    from coord.dao import TERMINAL_STATUSES  # noqa: PLC0415

    review_target = size_triage_review_target_for(issue_number)
    matches = [
        a
        for a in (*board.active, *board.completed)
        if a.review_target == review_target and a.repo_name == repo.name
    ]
    in_flight = next(
        (a for a in matches if a.status not in TERMINAL_STATUSES), None
    )
    if in_flight is None and matches:
        # A triage session already ran this issue's review_target to a
        # terminal status (done/advisory/refused_*/...). Consume its
        # verdict: PROCEED (or anything unparseable) falls through to
        # the original dispatch; a verified SPLIT files the epic +
        # children, queues them, and supersedes the original instead.
        terminal = max(matches, key=lambda a: a.dispatched_at or 0.0)
        triage_machine = next(
            (m for m in config.machines if m.name == terminal.machine_name), None
        )
        if triage_machine is not None and terminal.assignment_id:
            from coord.notify import _fetch_raw_log_text_by_id  # noqa: PLC0415

            raw_log = _fetch_raw_log_text_by_id(
                terminal.assignment_id, None, triage_machine.host
            )
            if raw_log is not None:
                from coord.decomposition_chat import (  # noqa: PLC0415
                    parse_size_triage_response,
                )

                try:
                    proposal = parse_size_triage_response(
                        raw_log,
                        repo_name=repo.name,
                        issue_number=issue_number,
                        issue_title=issue_data.get("title")
                        or f"issue #{issue_number}",
                    )
                except SizeTriageError:
                    proposal = None

                if proposal is not None:
                    from coord.preflight_size import (  # noqa: PLC0415
                        verify_split_proposal,
                    )

                    verification = verify_split_proposal(
                        proposal, **_sealed_verify_kwargs(config, repo),
                    )
                    if verification.ok:
                        from coord.decomposition_chat import (  # noqa: PLC0415
                            file_and_queue_split_proposal,
                        )

                        epic_number = file_and_queue_split_proposal(
                            proposal=proposal,
                            verification=verification,
                            repo=repo,
                        )
                        if epic_number is None:
                            # #4077: same refusal shape as the preflight
                            # decomposition-rule call site above — nothing
                            # was filed on THIS call, so refuse with that
                            # truthful reason instead of claiming a split
                            # that never happened.
                            raise DispatchRefused(
                                f"issue #{issue_number} was proposed for a "
                                "split by the preflight size-triage review, "
                                "but an earlier split attempt already "
                                "superseded it — refusing to dispatch the "
                                "original rather than re-filing a split "
                                "for it."
                            )
                        raise DispatchRefused(
                            f"issue #{issue_number} was split by the preflight "
                            f"size-triage review into epic #{epic_number} — the "
                            "original is superseded; work continues on the "
                            "child issues."
                        )
        # A triage review for this issue already reached a terminal status
        # and did NOT result in a (successful) split above — #4242's
        # `triage_cleared=True`: `choose_work_mode` may treat this issue as
        # cleared for the workflow band even though `score.triage_worthy`
        # is `True`.
        return PreflightGuardResult(score=score, triage_cleared=True)

    if in_flight is None:
        try:
            dispatch_size_triage_review(
                repo_cfg=repo,
                machine=machine,
                issue_number=issue_number,
                issue_title=issue_data.get("title") or f"issue #{issue_number}",
                issue_body=issue_data.get("body") or "",
                board=board,
                size_signals=[
                    signal.detail for signal in score.signals if signal.points > 0
                ],
            )
        except SizeTriageError:
            # Couldn't even get the triage review out the door — let the
            # original dispatch proceed rather than refuse with no
            # follow-up in flight to ever clear the refusal.
            return PreflightGuardResult(score=score, triage_cleared=False)

    # #3971: this refusal is TEMPORARY — the triage leg just dispatched (or
    # already in flight) clears it on its own the moment it posts a
    # verdict, unlike `enforce_oracle_readiness`/`enforce_epic_dispatch_
    # guard`'s refusals above, which nothing but an operator action can
    # clear. `SIZE_TRIAGE_PENDING_MARKER` lets `coord.drive_queue.
    # _reconcile_running` tell this ONE `DispatchRefused` shape apart from
    # every other one sharing the same `EXIT_DISPATCH_REFUSED` exit code
    # (#1844) and park the drive-queue row instead of blocking it forever —
    # see that function's #3971 comment for the quadraui#2304 incident this
    # closes.
    raise DispatchRefused(
        f"issue #{issue_number} flagged by the preflight size scorer "
        f"(score {score.total:g}/{score.threshold:g}): {score.reason}. "
        f"A size-triage review is {'already ' if in_flight is not None else ''}"
        f"running on {machine.name!r} (review_target={review_target!r}) — "
        f"retry once it posts its verdict. {SIZE_TRIAGE_PENDING_MARKER}"
    )


# #3663: appended to EVERY assignment's briefing when the target machine
# declares the `windows` capability (dell64 today) — a module-level
# constant for the same testability reason as EPIC_DECOMPOSE_CONTRACT
# below: a test can assert against this exact text without re-deriving it.
# The mechanical guard is `deny_commands_for_machine`
# (`coord.agent.WINDOWS_IMAGE_NAME_KILL_DENY_COMMANDS`); this is its
# prompt-level half, same split every CLI-enforced deny list in this
# fleet has from its own soft reminder.
WINDOWS_SHARED_DESKTOP_BRIEFING_NOTE = """

## This machine is a shared desktop (#3663)

This is a shared desktop, not a headless box — the user sits at it and runs \
their own Windows Terminal / explorer.exe sessions while you work. \
`WindowsTerminal.exe`, `OpenConsole.exe`, and `explorer.exe` each host every \
window of every tab/pane/session on the box in a SINGLE process — killing \
one of those by image/executable name (`Get-Process | Stop-Process`, \
`taskkill /IM`, `pkill`/`killall` against a `.exe`, `wmic process where \
name=... delete`) takes down every window with that name, including the \
user's own, not just something you started.

Never kill by process name. Kill only a PID you yourself launched (`Stop-\
Process -Id <pid>`, `taskkill /PID <pid>`), or close your own window \
(send it WM_CLOSE / close its own tab) instead of terminating the process \
that hosts it.
"""

# #3676: appended to every `type="work"` briefing — the worker half of the
# structured cross-repo gap marker. `coord.upstream_gaps` is the coordinator
# half (parse, file through the issue-tracker seam, link, block the queue row
# `after=` it). The example deliberately uses `<placeholders>`: the parser
# rejects them, so a log that echoes this briefing never files a fake gap.
# #3977: the body MUST name a real inline-code symbol (not `<placeholder>`,
# not a backtick-quoted sentence or shell command — `_named_symbols` only
# recognises a single identifier path) — a marker with none can't be checked
# against the upstream repo before filing (`_verify_gap`), so it goes out
# unverified and unqueued, costing a human a confirmation round-trip that
# naming the symbol up front would have skipped.
UPSTREAM_GAP_BRIEFING_NOTE = """

## Cross-repo gaps — `BLOCKED_ON_UPSTREAM` (#3676)

If this issue can't be fully done because ANOTHER repo (e.g. a library this \
repo consumes) is missing a capability, don't work around it and don't draft \
the upstream issue as prose in a tracking doc (`docs/PENDING_*.md` or \
similar) — that draft is not required and no reviewer should ask for it. Put \
this marker in your FINAL message instead, one per gap, with a short body on \
the lines directly below it (a blank line ends the body):

    BLOCKED_ON_UPSTREAM: <repo>: <one-line upstream issue title>
    <2-6 lines: what is missing upstream, the API/behaviour you need, and \
where this repo would call it>

`<repo>` is the upstream repo's coordinator name or its `owner/name` GitHub \
slug. The body MUST name at least one inline-code symbol for the missing \
API — a bare symbol (`` `Foo::bar` ``) is clearest, and a path-prefixed or \
call-decorated span (`` `a/b.rs::Foo::bar(Baz)` ``) is also recognised — \
the coordinator greps the upstream repo's own default branch for it before \
filing, so a marker with no checkable symbol is filed unverified and held \
unqueued until a human confirms it (#3977). The coordinator files the upstream \
issue for you, links it to this one, and holds this issue's drive-queue \
row until it lands — you never need the issue number. Still commit and \
push whatever is genuinely done; if the gap leaves this issue unresolved, \
also declare `ISSUE_RESOLUTION: partial — blocked on upstream \
(BLOCKED_ON_UPSTREAM above)`.
"""

# #3711: appended to every `type="work"` briefing, alongside
# UPSTREAM_GAP_BRIEFING_NOTE above — the worker-facing half of the
# wrong-repo close+refile capability. `coord issue close-wrong-repo`
# (`coord/commands/issues.py`) is the command half; without this note a
# worker has no way to discover it (`CLAUDE.md` tells every worker the only
# `coord` command it runs is `coord acceptance run`), so it would keep
# reporting a wrong-repo conclusion in its final message and stopping —
# exactly the quadraui#1554 shape (3 legs, 0 commits) this exists to end.
WRONG_REPO_BRIEFING_NOTE = """

## Wrong-repo issues — `coord issue close-wrong-repo` (#3711)

If you conclude mid-investigation that this issue's fix belongs in a
DIFFERENT repo entirely (not just a missing upstream capability — the whole
issue is mis-targeted), don't just say so in your final message and stop:

    coord issue close-wrong-repo <this-repo> <this-issue> \\
        --target <other-repo> --title "<title>" --body "<root-cause analysis>"

This closes the current issue with a `coord:event=wrong_repo` marker comment
and files the replacement in `<other-repo>` in one step, carrying your root-
cause analysis forward so it isn't lost — closing reads as terminal to the
drive queue, so it also stops further dispatch against this issue. Still
commit and push whatever is genuinely done first if you made any progress.
"""

# #4246 (part 8, #4220 Phase 2): a ride-along member's own ``## What``
# heading, same leniency `coord.board_doctor_followthrough`'s own
# ``## Acceptance`` matcher gives its headings (any level, trailing words
# allowed on the heading line itself).
_RIDE_ALONG_WHAT_HEADING_RE = re.compile(
    r"^#{1,6}[ \t]*What\b.*$", re.IGNORECASE | re.MULTILINE
)
_RIDE_ALONG_ACCEPTANCE_HEADING_RE = re.compile(
    r"^#{1,6}[ \t]*Acceptance(?:\s+criteria)?\b.*$", re.IGNORECASE | re.MULTILINE
)
_RIDE_ALONG_ANY_HEADING_RE = re.compile(r"^#{1,6}[ \t]+\S", re.MULTILINE)


def _ride_along_member_section(body: str) -> str:
    """A ride-along member's own ``## What`` and ``## Acceptance``
    sections, each through to the next heading of any level, in that
    order — *body* whole and stripped when NEITHER heading is present
    (#4246's own "included whole" fallback).
    """
    text = body or ""
    sections: list[str] = []
    for heading_re in (
        _RIDE_ALONG_WHAT_HEADING_RE,
        _RIDE_ALONG_ACCEPTANCE_HEADING_RE,
    ):
        match = heading_re.search(text)
        if match is None:
            continue
        start = match.start()
        nxt = _RIDE_ALONG_ANY_HEADING_RE.search(text, match.end())
        end = nxt.start() if nxt else len(text)
        sections.append(text[start:end].strip())
    if not sections:
        return text.strip()
    return "\n\n".join(sections)


#: Appended once, after every member block, by `ride_along_briefing_block`
#: below — a module-level constant (not inlined) so a test can assert
#: against the exact instruction text without re-deriving it, same
#: discipline as `EPIC_DECOMPOSE_CONTRACT` just below.
RIDE_ALONG_BRIEFING_INSTRUCTION = (
    "\nImplement every member above in this leg, in the listed order, and "
    "end with one `ISSUE_RESOLUTION:` line covering the anchor and every "
    "member listed above.\n"
)


def ride_along_briefing_block(members: Sequence[tuple[int, str, str]]) -> str:
    """The ``## Riding along`` briefing section (#4246, part 8 of #4220
    Phase 2) for an anchor whose one Work leg carries *members* — each a
    ``(issue_number, title, body)`` triple, already fetched by the caller
    (`coord.github_ops.get_issue`) in `coord.preflight_size.
    RideAlongProposal.ordered_issue_numbers` order. Returns ``""`` for an
    empty *members* — an anchor with no riders gets exactly today's
    briefing, byte-identical.

    Every member gets a ``### #M: <title>`` heading followed by its own
    ``## What``/``## Acceptance`` sections (see `_ride_along_member_section`
    for the "included whole" fallback), in the given order. One instruction
    (`RIDE_ALONG_BRIEFING_INSTRUCTION`) follows the full list: implement
    every member in this leg, in the listed order, and end with one
    ``ISSUE_RESOLUTION:`` line covering the anchor and every member.
    """
    if not members:
        return ""
    blocks = [
        f"### #{number}: {title}\n\n{_ride_along_member_section(body)}"
        for number, title, body in members
    ]
    return (
        "\n\n## Riding along\n\n"
        + "\n\n".join(blocks)
        + "\n"
        + RIDE_ALONG_BRIEFING_INSTRUCTION
    )


# #3132: the addendum appended to a ``type="epic-decompose"`` dispatch's
# briefing — see ``epic_decompose_briefing`` below. Kept as a module-level
# constant (not inlined in the function) so a test can assert against the
# exact contract text without re-deriving it, the same way
# ``coord.acceptance``'s oracle-loop contract block is a named, testable
# piece of text rather than an inline f-string.
EPIC_DECOMPOSE_CONTRACT = """\
## Epic decomposition contract (#3132)

This issue is an epic/tracking issue, dispatched with `type="epic-decompose"` \
specifically so it does NOT auto-close when your PR merges — the epic is the \
tracker; it closes when its own checklist is complete, not when this PR does. \
Decomposition happens now, with the checkout in hand, so you can re-verify \
any `file:line` citations in the epic body against the current code rather \
than trusting them as written.

Your job, in order:

1. **Decompose fully — except the slice you implement below.** Read the \
epic's own decomposition/handoff instructions (if it carries them, follow \
those verbatim) and file a child issue for every slice EXCEPT the one you \
implement in step 2. Register each one against this epic with `coord \
milestone add-child <repo> <this epic's issue number> <new issue number>` \
(REPO EPIC ISSUE, all positional — no `--child` flag) so the epic's \
checklist and this epic's tracking stay in sync — never hand-edit the \
checklist directly. Do NOT also file the slice from step 2 as a child \
issue: this PR IS that slice's delivery, and a separate issue for it would \
be a duplicate nobody needs to work (#3275).
2. **Implement only the first slice in this pickup.** Do not attempt the \
whole epic in one PR — that defeats the point of decomposing it.
3. **Leave this epic open.** Do not close it yourself and do not word your \
PR body as "Closes #N" — the coordinator already opens this PR with `Refs \
#N`, non-closing, for exactly this reason. The epic closes only when its \
checklist is complete.

Do NOT queue the newly-filed children or touch this epic's own queue row
yourself — `coord drive-queue add` is coordinator-side once this assignment
reports `done` (#3246): it reads the checklist you just wrote back off
GitHub (not your own report of it) and chains the first ready batch,
serially, BEHIND THIS EPIC — never the other way around, since your PR
above already implements the slice the rest of the checklist builds on, so
it must land first (#3275). That step used to be step 2/3 of this same list
and worked only ~half the time when a one-shot worker session did it —
moving it here means it happens from an OBSERVATION of the checklist, not
from trusting this session's own final message.
"""


def epic_decompose_briefing(issue_number: int) -> str:
    """The full ``type="epic-decompose"`` briefing addendum for *issue_number*
    (#3132) — the contract described in :data:`EPIC_DECOMPOSE_CONTRACT`,
    naming the epic's own issue number so the worker doesn't have to infer
    which issue the ``add-child``/``drive-queue add`` commands below refer
    to.

    Appended (not prepended) to the proposal's own briefing by
    :func:`dispatch` — the epic's own issue body already carries whatever
    decomposition instructions its author wrote (per #3132's motivating
    issue, several epics wrote this out by hand); this is the coordinator's
    OWN durable restatement of the same contract, so a worker never has to
    rely solely on prose an operator might have gotten slightly wrong.
    """
    return (
        f"{EPIC_DECOMPOSE_CONTRACT}\n"
        f"(This epic's own issue number, for the commands above: #{issue_number}.)\n"
    )


def enforce_model_provider_compatibility(
    *, wire_model: str | None, effective_provider_name: str, config: Config,
) -> None:
    """#1798: STRUCTURAL MODEL/PROVIDER GATE — refuse to dispatch a *wire_model*
    that cannot plausibly belong to the resolved provider's backend type
    (:func:`coord.config.model_plausible_for_provider_type`), e.g. a Claude
    alias (``"sonnet"``) handed to an ``opencode``-type provider.

    :func:`resolve_dispatch_model_alias`'s precedence fix (provider pin wins
    over label routing) closes the common path into this failure, but
    doesn't close every one — an operator can still pass an explicit
    ``--model`` that mismatches the resolved provider, or configure a
    non-claude provider with no pin at all (so a namespace-mismatched
    *label_model* falls through unchecked). Before this gate, a mismatch
    like that was only discovered when the backend itself rejected the
    argument mid-run, minutes into a worker, after the assignment row
    existed and the worktree was built — see the #1798 issue's #1708 proof
    run, where an explicit ``--model opencode/glm-5.2`` override against a
    silently-``claude``-falling-back agent made a masked bug visible only
    because the mismatch was loud. Placed alongside the other structural
    gates in :func:`dispatch` (oracle readiness, epic-target, TOS,
    provider-availability), before any worktree/HTTP work happens.

    A ``None`` *wire_model* (``--model`` omitted, provider's own default
    applies) is always a no-op — there's nothing to validate.

    Raises:
        ValueError: When *wire_model* is set but implausible for the
            resolved provider's type, naming both.
    """
    if wire_model is None:
        return
    from coord.providers import provider_type_for  # noqa: PLC0415
    from coord.config import model_plausible_for_provider_type  # noqa: PLC0415

    provider_type = provider_type_for(effective_provider_name, config.providers)
    if model_plausible_for_provider_type(wire_model, provider_type):
        return
    raise ValueError(
        f"refusing dispatch: model {wire_model!r} is not valid for provider "
        f"{effective_provider_name!r} (type {provider_type!r}) — the two "
        "belong to different model namespaces (#1798). Pass an explicit "
        "--model in the resolved provider's own namespace, or leave "
        "--model unset and pin providers.definitions"
        f"[{effective_provider_name!r}].model in coordinator.yml instead."
    )


def _reraise_with_body(
    exc: httpx.HTTPStatusError, machine_name: str,
) -> httpx.HTTPStatusError:
    """#1527: fold the agent's rejection reason into the raised exception.

    ``AgentServer.assign`` (coord/agent.py) raises a precise ``ValueError``
    for every dispatch-time rejection — unhandled repo, missing
    ``repo_path``, unknown ``pull_repos``, the #425/#324 provider
    capability gates — and ``agent_app.py``'s ``assign`` route faithfully
    returns each as ``{"error": "<reason>"}`` with a 400. Plain
    ``resp.raise_for_status()`` discards that body: every existing caller
    that catches ``httpx.HTTPError`` and renders ``str(e)`` (``coord/
    commands/dispatch.py``, ``milestone_dispatch.py``, ``plan_followup.py``,
    ``dispatch_workers.py``, ...) only ever saw the generic status line
    ("400 Bad Request"), never the agent's own reason.

    Returns a **new** ``httpx.HTTPStatusError`` — never raises one — so
    ``dispatch()`` can ``raise ... from e`` at the call site. Carries the
    same ``request``/``response`` as *exc* so ``classify_error``/
    ``is_retryable`` (coord/network.py), which inspect
    ``exc.response.status_code``, keep working unchanged; only the message
    gains the detail.

    Degrades gracefully rather than raising a *different* error out of an
    error handler: a non-JSON or JSON-but-not-``{"error": ...}`` body falls
    back to the raw response text (truncated); an empty body falls back to
    the original status-line message.
    """
    detail = ""
    try:
        parsed = exc.response.json()
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        detail = str(parsed.get("error") or "")
    if not detail:
        detail = exc.response.text[:500].strip()
    message = (
        f"{machine_name} rejected the assignment: {detail}" if detail else str(exc)
    )
    return httpx.HTTPStatusError(message, request=exc.request, response=exc.response)


def resolve_dispatch_model_alias(
    *,
    explicit_model: str | None,
    label_model: str | None,
    config: Config,
    effective_provider_name: str,
    assignment_type: str | None = None,
) -> str | None:
    """Resolve the dispatch model *alias* (before ``models.resolve()``).

    Precedence: *explicit_model* → ``models.pinned[assignment_type]``
    (#1650) → the effective provider's own pinned ``ProviderDef.model``
    (for non-claude/claude-pty backends only) → *label_model* →
    ``models.default``. The board/DB stores this alias for legibility; the
    caller is responsible for the final ``config.models.resolve()``
    translation to an exact model id (typically deferred to
    :func:`dispatch`/:func:`resolve_dispatch_model`, which run at
    actual-wire-payload time — see the module docstring of each CLI entry
    point that calls this function for why: re-resolving here would bake
    an exact id into ``Proposal.model``/board bookkeeping instead of the
    human-legible alias).

    #1650: a type pinned via ``models.pinned`` wins over the provider pin
    AND *label_model* — it ignores the escalation ladder, label-derived
    routing, and a usage-gate reroute entirely, by never even reaching the
    code that would compute those (see :meth:`coord.config.ModelsConfig.
    model_for_type`). Only an *explicit_model* (a human being specific
    right now, same precedent as the provider pin below) still overrides
    it.

    #1798: *label_model* comes from ``models.labels``, which maps to
    Anthropic aliases (``tier:small -> haiku``) — a namespace that means
    nothing to a non-claude/claude-pty backend. Letting it win over a
    pinned non-claude provider's own ``ProviderDef.model`` (the OLD
    precedence, `explicit_model or label_model` unconditionally) dispatched
    e.g. ``opencode`` with ``--model sonnet``, a Claude alias the opencode
    binary cannot serve — silently, with no validation at dispatch time.
    Now the provider's own pin wins over label routing whenever it applies
    (*provider_pins_model*); only an *explicit_model* — a human being
    specific — still overrides the pin. Claude/claude-pty backends are
    unaffected: *provider_pins_model* is always ``False`` for them (their
    ``ProviderDef.model``, if any, is folded into ``models.default`` via a
    different path — see :attr:`coord.config.ProviderDef.model`'s
    docstring), so label routing there is unchanged.

    #1430: label routing (*label_model*) is gated to ``type="work"`` by
    every caller — plan workers are read-only/cheap and must not inherit a
    ``tier:large`` -> opus routing meant for the eventual work dispatch.
    Callers for which label routing doesn't apply (plan-only, review,
    smoke, chat, etc.) pass ``label_model=None``.

    #1706 review fix: ``config.models.default`` (e.g. ``"sonnet"``) is a
    Claude model alias and means nothing to a non-Claude backend — passing
    it through as ``--model sonnet`` to ``opencode run`` (or any future
    non-Claude provider) is nonsensical. When *explicit_model* didn't supply
    a model, and the effective provider's backend *type* is NOT
    ``claude``/``claude-pty``, check whether that provider's own
    ``ProviderDef.model`` (coordinator.yml ``providers.
    definitions.<name>.model``) is pinned; if so, return ``None`` instead
    of *label_model*/``models.default`` so the eventual wire payload omits
    ``--model`` entirely and the provider instance's own ``build_command``
    falls back to its ``self._model`` (threaded in from ``ProviderDef.model``
    at construction — see ``coord/providers/opencode.py`` and
    ``coord/providers/claude.py``). This makes ``providers.definitions.
    <name>.model`` actually reachable for a normal ``coord assign``/``coord
    approve``/``coord milestone dispatch`` with no explicit ``--model``,
    instead of being permanently shadowed by ``config.models.default`` OR
    (#1798) by a namespace-mismatched *label_model*.

    Only an explicit override (``--model``) wins over the provider's pin —
    matching the precedence already implemented in each provider's
    ``build_command``: resolved_model > spec.model > definition.model.
    Label routing does NOT win over the pin (#1798 fix): ``models.labels``
    resolves to Claude aliases, which are meaningless to a pinned non-claude
    provider, so the pin — the only value in the correct namespace — wins
    instead.

    This function is called from every site that used to inline the
    ``explicit or label or config.models.default`` rule so the
    provider-aware exception lives in exactly one place:
    ``coord.dispatch.dispatch`` (the fallback, for callers that pass
    ``proposal.model=None``), ``coord.commands.dispatch_workers.
    _dispatch_headless`` (``coord assign``), the ``approve`` command's
    per-proposal loop in ``coord.commands.dispatch``, and
    ``coord.milestone_dispatch.dispatch_entry`` (``coord milestone
    dispatch``).

    Deliberately keyed off ``ProviderDef.type``, not the definition's name:
    an operator can register a ``claude``/``claude-pty`` backend under an
    arbitrary name (e.g. ``fast-claude`` in ``coordinator.example.yml``),
    and that backend's ``--model`` must still flow through
    ``config.models.resolve()``'s alias -> exact-id translation
    (``models.versions``) — bypassing ``models.default`` for it here would
    let an unresolved alias leak through instead (see ``ProviderDef.model``'s
    docstring for the caveat).

    Args:
        explicit_model: The explicit per-dispatch override (``--model``
            flag, or an already-resolved ``proposal.model`` from an earlier
            stage), if any.
        label_model: The issue-label-routed model (``type="work"`` only),
            or ``None`` when label routing doesn't apply.
        config: The coordinator config (``models`` and ``providers``).
        effective_provider_name: The already-resolved effective provider
            name (spec > repo > ``providers.default``), as returned by
            :func:`coord.providers.resolve_provider_name` or
            :func:`coord.providers.guard_unattended_dispatch`.
        assignment_type: The dispatch's assignment ``type`` (e.g.
            ``"work"``, ``"review"``), consulted against ``models.pinned``
            (#1650). ``None`` when the caller has no type to offer —
            behaves exactly like an unpinned type.

    Returns:
        The model alias (NOT yet passed through ``config.models.resolve()``),
        or ``None`` to omit ``--model``.
    """
    models_cfg = config.models_for_provider(effective_provider_name)
    has_provider_models = config.provider_has_models_config(effective_provider_name)

    if explicit_model:
        return explicit_model
    pinned_model = models_cfg.model_for_type(assignment_type)
    if pinned_model:
        return pinned_model
    provider_def = config.providers.definitions.get(effective_provider_name)
    provider_pins_model = (
        not has_provider_models
        and provider_def is not None
        and provider_def.type not in ("claude", "claude-pty")
        and provider_def.model is not None
    )
    if provider_pins_model:
        return None
    if label_model:
        return label_model
    return models_cfg.default or None


def resolve_dispatch_model(
    proposal: Proposal, config: Config, effective_provider_name: str,
) -> str | None:
    """Resolve the wire-payload ``model`` for a :func:`dispatch` call.

    Thin wrapper around :func:`resolve_dispatch_model_alias`: computes
    *label_model* from ``proposal.issue_labels`` (gated to ``type="work"``,
    per #1430 — see that function's docstring), then translates the
    resulting alias to an exact model id via ``config.models.resolve()``
    (``models.versions``, when configured) for the actual wire payload.

    #1430: most callers (``coord approve``, ``coord assign``, ``coord
    milestone dispatch``) already pre-resolve ``proposal.model`` via
    :func:`resolve_dispatch_model_alias` themselves before calling
    :func:`dispatch` — for bookkeeping, so the dispatched record/board
    reflect what actually ran. This function is the fallback for any
    caller that doesn't: it repeats the same rule so :func:`dispatch` is
    correct on its own, not just when every caller remembers to do the
    work upfront.

    Args:
        proposal: The dispatch proposal (``proposal.model`` is the explicit
            per-dispatch override, if any — already resolved by an earlier
            stage for most callers).
        config: The coordinator config (``models`` and ``providers``).
        effective_provider_name: The already-resolved effective provider
            name (spec > repo > ``providers.default``), as returned by
            :func:`coord.providers.guard_unattended_dispatch`.

    Returns:
        The wire-ready model id/alias (already passed through
        ``config.models.resolve()``), or ``None`` to omit ``--model``.
    """
    models_cfg = config.models_for_provider(effective_provider_name)
    label_model = (
        models_cfg.model_for_labels(proposal.issue_labels)
        if proposal.type == "work"
        else None
    )
    alias = resolve_dispatch_model_alias(
        explicit_model=proposal.model,
        label_model=label_model,
        config=config,
        effective_provider_name=effective_provider_name,
        assignment_type=proposal.type,
    )
    return models_cfg.resolve(alias)


def _wire_payload_needs_provider_field(
    effective_provider_name: str, config: Config,
) -> bool:
    """Whether :func:`dispatch`'s wire payload must include ``"provider"``
    (#1711 review of #324's payload-omission gap).

    The historical rule (send ``provider`` only when the effective name is
    not ``"claude"``) was deliberate old-agent compatibility, but it hid a
    reachable divergence: the ``"claude"`` entry in
    ``providers.definitions`` can be **customized** (a redefined
    ``binary``, ``env``, or ``extra_args`` — legal per ``ProviderDef``'s
    docstring, e.g. to point ``claude`` at a wrapped binary) without ever
    changing its NAME. Omitting the field for name ``"claude"``
    unconditionally sends the agent down its hardcoded legacy spawn path
    (``coord.agent.default_worker_command``, always the bare ``"claude"``
    binary with no env/extra_args) instead of through the provider seam
    that would apply those customizations — so the coordinator's recorded
    ``provider_name="claude"`` would silently stop matching what actually
    ran on the agent, corrupting exactly the kind of comparison this
    provider-plumbing epic (#1709) exists to make trustworthy.

    Fix: still omit the field for the vanilla (uncustomized) ``"claude"``
    definition — preserving byte-identical payloads for every no-
    ``providers:``-block deployment and genuine old-agent compatibility —
    but include it the moment that definition carries ANY customization,
    so the agent is told to route through the provider seam and actually
    apply it. A non-``"claude"`` effective name always needs the field
    regardless (unchanged from #324).
    """
    if effective_provider_name != "claude":
        return True
    definition = config.providers.definitions.get("claude")
    if definition is None:
        return False
    return bool(
        definition.binary or definition.model or definition.env or definition.extra_args
    )


def dispatch(
    proposal: Proposal,
    config: Config,
    *,
    pull_repos: Iterable[str] = (),
    fresh_branch: bool = False,
    status_fetcher=None,
    credential_fetcher=None,
    credential_timeout_fetcher=None,
    issue_liveness_fetcher=None,
    board: "Board | None" = None,
    pr_liveness_ensurer: "Callable[[str, str], dict | None] | None" = None,
) -> dict:
    """POST an assignment to the agent server on the target machine.

    Returns the response JSON from the agent server (which includes the
    server-assigned `id`).

    *board* (#3817) opts the `type="work"` STRUCTURAL PREFLIGHT-SIZE GATE
    below into actually dispatching a size-triage review when the issue
    scores `triage_worthy` on an opted-in repo — see
    `enforce_preflight_guard`'s docstring. `None` (the default) makes that
    gate a pure read-only no-op, same opt-in shape as *status_fetcher* /
    *credential_fetcher* / *issue_liveness_fetcher*: every caller that
    predates this parameter is unaffected byte-for-byte.

    *status_fetcher* (#3353) opts the `type="work"` liveness-routing gate
    below into a LIVE reachability probe of `proposal.machine_name` before
    ever POSTing to it — see `route_work_by_liveness`'s docstring. `None`
    (the default) performs no probe at all, exactly like every caller that
    predates this parameter.

    *credential_fetcher* (#3371) is `(machine: Machine) -> bool` — `True`
    means "still routable", matching `coord.network.claude_credential_
    reachable`'s contract exactly (that is also its default in
    production; see the STRUCTURAL DISPATCH-LIVENESS GATE below). `None`
    (the default) performs no probe at all and refuses nothing, exactly
    like every caller that predates this parameter — same opt-in shape as
    *status_fetcher*.

    *credential_timeout_fetcher* (#4004) is `(machine: Machine) -> bool`,
    consulted ONLY when *credential_fetcher* above already read `False` for
    the FINAL chosen machine (after the credential-routing reroute search
    below has already exhausted every fallback): `True` means that refusal
    was a probe TIMEOUT rather than a confirmed-dead credential, which
    `coord.dispatch_liveness.check_dispatch_liveness` turns into a
    distinctly-worded, still-refused-but-not-"re-authenticate" message (see
    its *machine_health_timed_out* parameter). `None` (the default)
    performs no check and keeps the original wording, same opt-in shape as
    every other fetcher here — no caller that predates this parameter is
    affected.

    *issue_liveness_fetcher* (#3376) is `(repo_name: str, issue_number: int,
    branch: str | None) -> (issue_closed: bool, branch_merged: bool)` — the
    other two predicates of the same STRUCTURAL DISPATCH-LIVENESS GATE.
    `None` (the default) performs no check at all and refuses nothing, same
    opt-in shape as *credential_fetcher*. `branch` (#3436) is
    `proposal.target_branch` — the exact branch THIS dispatch would land
    on, not merely some `issue-{N}-*` sibling — so a zero-commit review-leg
    branch cut from the default branch never masquerades as "this issue's
    work already merged". See `coord.dispatch_liveness` for the single
    function all three predicates funnel through.

    *pr_liveness_ensurer* (#4350) is `(repo_github: str, branch: str) ->
    dict | None`. When given, and `proposal.target_branch` is set — a
    follow-up/continuation dispatch landing on an EXISTING branch, per
    that field's own docstring, never a brand-new one — it is called
    right after the STRUCTURAL DISPATCH-LIVENESS GATE below to self-heal
    the #4350 gap: an operator who closes a branch's only PR early (a
    dead no-op fix-round, a believed-empty diff, ...) leaves the issue
    open/queued, so the drive queue correctly keeps dispatching real work
    onto that branch, but with no open PR left for `coord merge` to see,
    and nothing reopened or recreated one. `coord.github_ops.
    ensure_live_pr_for_branch` is the real implementation, and can be
    passed straight through as this two-positional-arg callable — its
    `base`/`title`/`body` keyword-only arguments are all optional and
    self-derive (the repo's real default branch, a generic title/body)
    when omitted, so `pr_liveness_ensurer(repo.github, branch)` below is a
    complete, valid call on its own; see its docstring for the reopen-
    first, create-as-fallback resolution and the confirm-before-reporting-
    success check it runs after a reopen. `None` (the default) performs no
    check at all, the SAME opt-in-by-None shape as *status_fetcher* /
    *credential_fetcher* / *issue_liveness_fetcher* above — every existing
    caller of `dispatch()`/`dispatch_with_retry()` is unaffected until a
    caller wires a real one in. A `None` return (every attempt to produce a
    live PR failed) is logged as a warning, never raised. Any exception it
    raises is also caught and logged, never re-raised — this is best-
    effort self-healing, not a precondition a dispatch can fail on.
    """
    machine = next(
        (m for m in config.machines if m.name == proposal.machine_name), None
    )
    if machine is None:
        raise ValueError(f"Unknown machine: {proposal.machine_name!r}")

    # #3241: STRUCTURAL CAPABILITY-ROUTING GATE — a `type="work"` diff whose
    # declared `## Files` (`proposal.files_likely`) match
    # `smoke_tests.capability_rules`, OR whose repo unconditionally
    # `requires` a capability (#3351), gets rerouted to the machine that best
    # satisfies them, using the SAME function (`coord.smoke.
    # required_capabilities`) the Test stage's own routing uses. Without
    # this, work dispatch picked purely by load/name among machines that
    # merely carry the repo, so a platform-specific diff could land on a
    # machine that can never run its own suite — the worker then
    # self-records an UNCONFIRMED `coord test` verdict (#2217/#2464) because
    # no independent re-run was ever possible there. See
    # `route_work_by_capability`'s and `CapabilityRouting`'s docstrings for
    # the multi-capability (never-zero-machines) case.
    capability_routing: CapabilityRouting | None = None
    if proposal.type == "work":
        repo_cfg_for_routing = config.repo(proposal.repo_name)
        capability_routing = route_work_by_capability(
            proposed_machine_name=proposal.machine_name,
            repo_name=proposal.repo_name,
            files_likely=proposal.files_likely,
            machines=config.machines,
            capability_rules=config.smoke_tests.capability_rules,
            repo_requires=repo_cfg_for_routing.requires if repo_cfg_for_routing else (),
            issue_title=proposal.issue_title,
        )
        if capability_routing is not None and capability_routing.rerouted:
            proposal.machine_name = capability_routing.machine_name
            machine = next(
                (m for m in config.machines if m.name == capability_routing.machine_name),
                None,
            )
            if machine is None:  # pragma: no cover — route_work_by_capability
                # only ever names a machine it drew from config.machines.
                raise ValueError(
                    f"Unknown machine: {capability_routing.machine_name!r}"
                )
        if capability_routing is not None and capability_routing.unmet_capabilities:
            # #4147: this diff needs more than any single configured
            # machine declares — `route_work_by_capability` already picked
            # the best-covering one and the briefing note appended below
            # tells the WORKER, but nothing told an operator/dashboard this
            # fleet gap exists at all. Logged here (not inside
            # `route_work_by_capability` itself, which is also called from
            # test contexts that shouldn't need a caplog fixture for every
            # assertion) so "fallback, never silent" holds for the
            # dashboard/#4122-stats reader too, not just the worker.
            _log.warning(
                "dispatch: %s#%s routed to %r but %d required "
                "capability(ies) are unmet by every configured machine: %s "
                "(#4147 — no fleet machine fully covers this diff)",
                proposal.repo_name, proposal.issue_number,
                capability_routing.machine_name,
                len(capability_routing.unmet_capabilities),
                ", ".join(capability_routing.unmet_capabilities),
            )

    # #3241 review: a rerouted machine can never fail this —
    # `route_work_by_capability`'s candidate filter already requires
    # `repo_path(repo_name) is not None` before a machine is eligible to be
    # named, so this only ever fires for the ORIGINALLY proposed machine
    # (no reroute happened, e.g. no capability rule matched at all).
    repo_path = machine.repo_path(proposal.repo_name)
    if repo_path is None:
        raise ValueError(
            f"No repo_path configured for {proposal.repo_name!r} on machine {machine.name!r}. "
            f"Add it to coordinator.yml under machines[].repo_paths."
        )

    # #3353: STRUCTURAL LIVENESS-ROUTING GATE — the router that sent
    # #3349/coord-tui#79 to a dead box: `capability_routing` above only
    # reroutes on a `## Files` capability-rule match, never on whether the
    # winning machine actually answers. Without this, `dispatch()` POSTed
    # straight to a machine with zero `pending`/`running` assignments
    # regardless of whether its agent was reachable at all — the exact
    # busy-vs-alive confusion #3353 fixed for conflict-fix selection, still
    # open here (see this module's own `ASSIGN_POST_TIMEOUT_SECS` #3214
    # comment, which had already documented this gap for `coord approve` /
    # `coord assign`). Opt-in via *status_fetcher*, same contract as
    # `coord.conflict_fix.select_conflict_fix_machine`'s parameter of the
    # same name — every caller that hasn't wired a fetcher in yet is
    # unaffected byte-for-byte.
    liveness_routing: LivenessRouting | None = None
    if proposal.type == "work":
        liveness_routing = route_work_by_liveness(
            proposed_machine_name=proposal.machine_name,
            repo_name=proposal.repo_name,
            machines=config.machines,
            # #3353 review round 3: this gate runs AFTER the capability gate
            # above, so `proposal.machine_name` here is already the
            # capability-chosen machine. Handing the same diff + rules in
            # keeps the fallback search from quietly undoing that routing
            # when the capability-matched machine is the one that's down.
            files_likely=proposal.files_likely,
            capability_rules=config.smoke_tests.capability_rules,
            status_fetcher=status_fetcher,
        )
        if liveness_routing is not None:
            if liveness_routing.machine_name is None:
                detail = "; ".join(f"{name} ({why})" for name, why in liveness_routing.tried)
                raise ValueError(
                    f"no machine can take this {proposal.repo_name!r} dispatch "
                    f"right now — every capable machine is unreachable, or the "
                    f"only reachable ones would drop a capability this diff "
                    f"requires: {detail} — nothing dispatched (#3353)"
                )
            if liveness_routing.rerouted:
                proposal.machine_name = liveness_routing.machine_name
                machine = next(
                    (m for m in config.machines if m.name == liveness_routing.machine_name),
                    None,
                )
                if machine is None:  # pragma: no cover — route_work_by_liveness
                    # only ever names a machine it drew from config.machines.
                    raise ValueError(
                        f"Unknown machine: {liveness_routing.machine_name!r}"
                    )
                repo_path = machine.repo_path(proposal.repo_name)
                if repo_path is None:  # pragma: no cover — route_work_by_liveness's
                    # candidate filter already requires a configured repo_path.
                    raise ValueError(
                        f"No repo_path configured for {proposal.repo_name!r} on "
                        f"machine {machine.name!r}. Add it to coordinator.yml "
                        "under machines[].repo_paths."
                    )

    # #4130: STRUCTURAL TEST-HOST RESERVATION GATE — a sole-capability Test
    # host (the one `macos`/`windows` box in the fleet) must not take on a
    # NEW Work/tranche leg while it is busy running the one Test leg only
    # it can run: a parallel cargo build starving that leg's cold target
    # dir is exactly what blew its own timeout in the 2026-11-25 macmini
    # incident this issue is named for. Runs AFTER the capability/liveness
    # gates above — `proposal.machine_name` here is already whatever they
    # chose — and is opt-in via *board* (`None` performs no check at all,
    # same shape as *status_fetcher*/*credential_fetcher*) and via
    # `smoke_tests.reserve_sole_capability_hosts` (`True` by default).
    if (
        proposal.type == "work"
        and board is not None
        and config.smoke_tests.reserve_sole_capability_hosts
    ):
        reservation_routing = route_work_by_test_reservation(
            proposed_machine_name=proposal.machine_name,
            repo_name=proposal.repo_name,
            machines=config.machines,
            board=board,
            files_likely=proposal.files_likely,
            capability_rules=config.smoke_tests.capability_rules,
        )
        if reservation_routing is not None:
            if reservation_routing.machine_name is None:
                detail = "; ".join(
                    f"{name} ({why})" for name, why in reservation_routing.tried
                )
                raise ValueError(
                    f"no machine can take this {proposal.repo_name!r} dispatch "
                    "right now — every candidate is reserved for a sole-"
                    f"capability Test leg: {detail} — nothing dispatched (#4130)"
                )
            if reservation_routing.rerouted:
                proposal.machine_name = reservation_routing.machine_name
                machine = next(
                    (m for m in config.machines if m.name == reservation_routing.machine_name),
                    None,
                )
                if machine is None:  # pragma: no cover — route_work_by_test_
                    # reservation only ever names a machine it drew from
                    # config.machines.
                    raise ValueError(
                        f"Unknown machine: {reservation_routing.machine_name!r}"
                    )
                repo_path = machine.repo_path(proposal.repo_name)
                if repo_path is None:  # pragma: no cover — route_work_by_test_
                    # reservation's candidate filter already requires a
                    # configured repo_path.
                    raise ValueError(
                        f"No repo_path configured for {proposal.repo_name!r} on "
                        f"machine {machine.name!r}. Add it to coordinator.yml "
                        "under machines[].repo_paths."
                    )

    # #4004: wrap *credential_fetcher* once, before the reroute search just
    # below, so every later probe of the same machine within this ONE
    # dispatch call reuses the first answer instead of asking twice — see
    # `caching_credential_fetcher`'s docstring for the double-probe/
    # flapping-disagreement failure this closes. No-op (`None`) when the
    # caller hasn't wired a fetcher in, same opt-in shape as every other
    # fetcher here.
    if credential_fetcher is not None:
        credential_fetcher = caching_credential_fetcher(credential_fetcher)

    # #4004: STRUCTURAL CREDENTIAL-ROUTING GATE — re-route BEFORE giving
    # up, the same way the liveness gate just above already does for an
    # unreachable machine, and placed here (before the provider-
    # availability, preflight-size and TOS gates below) for the identical
    # reason those gates grade/target `machine`: a credential-probe
    # refusal on the proposed machine must not be terminal while a
    # different capable machine is routable right now, and every gate that
    # reads `machine` after this point must see the machine the dispatch
    # will actually land on, not the one the probe just rejected. Review
    # round 1: this used to run AFTER those gates, so a reroute silently
    # invalidated `guard_provider_machine_capability`'s already-computed
    # verdict and the `enforce_preflight_guard` call below, and the
    # unmet-capabilities briefing note named the pre-reroute machine.
    #
    # `route_work_by_credential` only ever moves `proposal.machine_name`
    # onto a machine that has ALREADY passed the SAME probe the final
    # `machine_healthy` check below would otherwise fail on; when every
    # candidate fails (or no fetcher is wired), nothing changes here and
    # the ordinary gate below still refuses, with the real reason, exactly
    # as before this issue.
    if proposal.type == "work" and credential_fetcher is not None:
        credential_routing = route_work_by_credential(
            proposed_machine_name=proposal.machine_name,
            repo_name=proposal.repo_name,
            machines=config.machines,
            # Same reasoning as `route_work_by_liveness`'s own
            # *files_likely*/*capability_rules* forwarding just above: by
            # this point `proposal.machine_name` may already be the
            # capability- and/or liveness-chosen machine, so the fallback
            # search here must not drop coverage either already secured.
            files_likely=proposal.files_likely,
            capability_rules=config.smoke_tests.capability_rules,
            credential_fetcher=credential_fetcher,
        )
        if credential_routing is not None and credential_routing.rerouted:
            proposal.machine_name = credential_routing.machine_name
            machine = next(
                (m for m in config.machines if m.name == credential_routing.machine_name),
                None,
            )
            if machine is None:  # pragma: no cover — route_work_by_credential
                # only ever names a machine it drew from config.machines.
                raise ValueError(
                    f"Unknown machine: {credential_routing.machine_name!r}"
                )
            repo_path = machine.repo_path(proposal.repo_name)
            if repo_path is None:  # pragma: no cover — route_work_by_credential's
                # candidate filter already requires a configured repo_path.
                raise ValueError(
                    f"No repo_path configured for {proposal.repo_name!r} on "
                    f"machine {machine.name!r}. Add it to coordinator.yml "
                    "under machines[].repo_paths."
                )

    # Resolve deny-list from the repo's worker_permissions config.
    repo = config.repo(proposal.repo_name)

    # #1138: STRUCTURAL ORACLE-LOOP GATE — refuse a `type="work"` dispatch
    # for an issue inside an oracle-opted-in milestone (Gate A satisfied)
    # that has no JIT-authored acceptance slice yet, or whose repo declares
    # a driver kind this install doesn't implement. Placed early / before
    # the TOS gate below so a refusal never depends on provider resolution
    # succeeding first.
    #
    # #2166: the returned verdict is reused below to build the worker-
    # briefing oracle-loop contract block — the SAME read this gate just
    # used, not a second independent one — so the two can never disagree.
    oracle_readiness = enforce_oracle_readiness(
        proposal_type=proposal.type, repo=repo, config=config,
        issue_number=proposal.issue_number,
    )

    # #1314: STRUCTURAL EPIC-TARGET GATE — refuse a dispatch that would
    # auto-close a tracking/epic issue on merge (see
    # `enforce_epic_dispatch_guard`'s docstring). Placed alongside the
    # oracle-readiness gate above, before the TOS gate, for the same reason.
    enforce_epic_dispatch_guard(
        proposal_type=proposal.type, repo=repo, config=config,
        issue_number=proposal.issue_number,
    )

    # #3817: STRUCTURAL PREFLIGHT-SIZE GATE — score a `type="work"` issue
    # on an opted-in repo with the free heuristic scorer and, when flagged,
    # dispatch a size-triage review in place of the original (see
    # `enforce_preflight_guard`'s docstring). Placed alongside the two
    # gates above, before the TOS gate, for the same reason: a refusal
    # should never depend on provider resolution succeeding first.
    #
    # #4242: the result is kept (not discarded) — `choose_work_mode` below
    # reads this SAME `SizeScore`/`triage_cleared` reading rather than
    # re-fetching and re-scoring the issue a second time.
    preflight_guard_result = enforce_preflight_guard(
        proposal_type=proposal.type, repo=repo, config=config,
        issue_number=proposal.issue_number, machine=machine, board=board,
    )

    # #437: STRUCTURAL TOS-COMPLIANCE GATE — refuse to route an
    # unattended dispatch through a provider whose capabilities mark it
    # ``human_attended_only`` (subscription-billed interactive Claude
    # Code).  Precedence: per-proposal override (if the brain ever sets
    # one) → ``providers.labels`` match (#1889) → per-repo
    # ``Repo.provider`` → ``config.providers.default``.  Deferred import so
    # the unattended dispatch surface stays free of a module-level cycle
    # with the provider registry.
    from coord.providers import guard_unattended_dispatch  # noqa: PLC0415
    spec_provider = getattr(proposal, "provider", None)
    # #1889: providers.labels routes work dispatches by the issue's
    # harness-eval label (e.g. `harness:opencode`); plan/review/smoke
    # proposals deliberately stay off it, same as `models.labels` (#1430) —
    # a label meant for the eventual work dispatch must not leak into a
    # cheap/read-only stage.
    provider_issue_labels = proposal.issue_labels if proposal.type == "work" else None
    # #324: resolve the effective provider name (spec > label > repo >
    # default) so the coordinator DB always records the winning provider
    # regardless of which level supplied it, and the wire payload carries
    # the exact name the agent should look up in its registry.
    effective_provider_name: str = guard_unattended_dispatch(
        spec_provider=spec_provider,
        repo_provider=repo.provider if repo is not None else None,
        providers_cfg=config.providers,
        models_cfg=config.models,
        where="coord approve / dispatch",
        issue_labels=provider_issue_labels,
    )

    # #1711: STRUCTURAL PROVIDER-AVAILABILITY GATE — refuse to route a
    # dispatch to a machine that hasn't declared it can run the resolved
    # provider (e.g. an `opencode` assignment landing on a machine with no
    # `provider:opencode` capability). Without this, the failure only
    # surfaced at spawn time inside the agent process as an ENOENT-shaped
    # subprocess error, after the assignment row existed and the worktree
    # was built. Placed right after the TOS gate above, for the same
    # reason: both are structural refusals keyed off the same resolved
    # provider name, before any repo/worktree/HTTP work happens.
    from coord.providers import guard_provider_machine_capability  # noqa: PLC0415

    guard_provider_machine_capability(
        provider_name=effective_provider_name,
        machine=machine,
        all_machines=config.machines,
        providers_cfg=config.providers,
        where="coord approve / dispatch",
    )

    # #3376: STRUCTURAL DISPATCH-LIVENESS GATE — the single precondition
    # (`coord.dispatch_liveness.check_dispatch_liveness`) that refuses a
    # dispatch when the work cannot matter (the issue is already closed, or
    # its branch already merged) or cannot succeed (the target machine
    # fails its own credential/health probe). This absorbs and generalizes
    # what used to be a standalone #3371 CREDENTIAL-HEALTH GATE here — the
    # probe itself (`coord.network.claude_credential_reachable`) and its
    # opt-in *credential_fetcher* contract are unchanged (`None` = no probe
    # = no-op, byte-for-byte identical to every pre-#3371 caller); it is
    # now one of three predicates a single function checks, rather than
    # its own scattered `if`, so a fourth "did anyone check reality first"
    # bug has one obvious place to add a fourth predicate instead of a
    # fourth call site. *issue_liveness_fetcher* is the SAME opt-in shape:
    # `None` for every caller that hasn't wired one in refuses nothing.
    # See `coord.dispatch_liveness`'s module docstring for why a refusal
    # here costs the issue's retry budget nothing (no assignment row is
    # ever created) and how the refusal itself is still made visible
    # (`record_dispatch_refusal`, via `coord.audit.record_audit`) rather
    # than silently vanishing.
    issue_closed: bool | None = None
    branch_merged: bool | None = None
    if issue_liveness_fetcher is not None:
        issue_closed, branch_merged = issue_liveness_fetcher(
            proposal.repo_name, proposal.issue_number, proposal.target_branch
        )

    # #4004 review: `machine` here is already the FINAL machine — the
    # credential reroute above runs before this point precisely so every
    # gate between it and here (provider-availability, preflight-size, TOS)
    # grades the same machine the dispatch will land on. `credential_
    # fetcher` is the cached wrapper installed above, so this reuses the
    # answer `route_work_by_credential` already got for `machine` (the
    # reroute target, or the untouched proposed machine when every
    # candidate failed) instead of probing it again.
    machine_healthy: bool | None = None
    machine_health_timed_out = False
    if credential_fetcher is not None:
        machine_healthy = bool(credential_fetcher(machine))
        if machine_healthy is False and credential_timeout_fetcher is not None:
            machine_health_timed_out = bool(credential_timeout_fetcher(machine))
    refusal = check_dispatch_liveness(
        repo_name=proposal.repo_name,
        issue_number=proposal.issue_number,
        machine_name=machine.name,
        issue_closed=issue_closed,
        branch_merged=branch_merged,
        machine_healthy=machine_healthy,
        machine_health_timed_out=machine_health_timed_out,
    )
    if refusal is not None:
        record_dispatch_refusal(
            refusal,
            repo_name=proposal.repo_name,
            issue_number=proposal.issue_number,
            machine_name=machine.name,
            assignment_type=proposal.type,
        )
        raise DispatchRefused(refusal.reason)

    # #4350: STRUCTURAL PR-LIVENESS GATE — opt-in (see *pr_liveness_ensurer*
    # above). Only meaningful for a dispatch landing on an EXISTING branch
    # (`proposal.target_branch` set) — a brand-new branch has never had a
    # PR, so there is nothing to self-heal yet; that case is left to
    # `coord.review.dispatch_pending_pr_opens` once the branch actually has
    # commits. Best-effort: a failure here must never block an otherwise
    # valid dispatch, so any exception is caught and logged, not re-raised.
    if pr_liveness_ensurer is not None and proposal.target_branch and repo is not None:
        try:
            pr_liveness_result = pr_liveness_ensurer(repo.github, proposal.target_branch)
        except Exception:  # noqa: BLE001 — advisory self-heal, never blocking
            _log.warning(
                "dispatch: pr_liveness_ensurer raised for %s#%s branch %r — "
                "continuing without self-healing a possibly-closed PR",
                proposal.repo_name, proposal.issue_number, proposal.target_branch,
                exc_info=True,
            )
        else:
            if pr_liveness_result is None:
                _log.warning(
                    "dispatch: pr_liveness_ensurer could not produce a live PR "
                    "for %s#%s branch %r — it may still have no open PR for "
                    "coord merge to see",
                    proposal.repo_name, proposal.issue_number, proposal.target_branch,
                )

    deny_commands: list[str] = []
    if repo is not None and repo.worker_permissions is not None:
        deny_commands = repo.worker_permissions.deny
    # #3663: a `windows`-capable machine (dell64) is a shared desktop the
    # user actually sits at — an image-name process kill (`Stop-Process`
    # fed from `Get-Process`, `taskkill /IM`, ...) takes down every window
    # of that name on the box, not just this worker's own. Applied
    # regardless of whether *repo* configured its own `worker_permissions`
    # (even a `deny: []` repo still gets this one) — see
    # `deny_commands_for_machine`'s docstring for the single-source-of-
    # truth rationale.
    from coord.agent import deny_commands_for_machine  # noqa: PLC0415

    deny_commands = deny_commands_for_machine(deny_commands, machine.capabilities)

    # Resolve coordinator-only files (workers must not read or modify these).
    # #2966: coordinator_only_files was set by zero repos fleet-wide, so this
    # started empty for every work dispatch and only ever grew sealed
    # acceptance paths below — never a doc. coordinator_owned_docs() unions
    # in a fleet-wide default (the repo's own CLAUDE.md) regardless of
    # whether coordinator_only_files is configured, so "only the coordinator
    # writes docs" is enforced (advisory, like every non-oracle
    # files_forbidden entry) without depending on 10 repos' worth of config.
    files_forbidden: list[str] = coordinator_owned_docs(repo)

    # #944 sealing v1 (docs/ORACLE_LOOP.md): the acceptance oracle is
    # read-only/run-only for the worker — it's authored by an independent
    # test-author, not the worker under test. Auto-forbid it for any repo
    # with an acceptance driver configured, so sealing doesn't depend on an
    # operator remembering to also list it under coordinator_only_files.
    # #930: exempt `mock-author` — the one type whose entire job IS writing
    # under tests/acceptance/ms-NN/ (Gate A). A future `test-author` (#931)
    # gets the same exemption when it lands.
    # #1552: forbid the driver's declared `entrypoint:` alongside the tree.
    # It is the oracle's crate root — a `type="work"` worker editing
    # `tui/tests/acceptance.rs` can unwire (or re-point) the very slice it is
    # being graded against without ever touching `tests/acceptance/**`.
    if (
        proposal.type != "mock-author"
        and config.acceptance.has_driver(proposal.repo_name)
    ):
        for sealed in config.acceptance.sealed_paths(proposal.repo_name):
            if sealed not in files_forbidden:
                files_forbidden.append(sealed)

    # Resolve model: proposal override → provider-definition pin
    # (non-claude/claude-pty only) → models.labels (type="work" only) →
    # config default. See resolve_dispatch_model()'s docstring for the full
    # precedence rationale (#1430, #1706, #1798).
    wire_model = resolve_dispatch_model(proposal, config, effective_provider_name)

    # #1798: STRUCTURAL MODEL/PROVIDER GATE — refuse a resolved model that
    # cannot plausibly belong to the resolved provider's backend type (e.g.
    # a Claude alias handed to an opencode-type provider) before any
    # worktree/HTTP work happens. See enforce_model_provider_compatibility's
    # docstring for why this is still needed even after the precedence fix
    # above (an explicit --model, or an unpinned non-claude provider, can
    # still produce a mismatch).
    enforce_model_provider_compatibility(
        wire_model=wire_model, effective_provider_name=effective_provider_name,
        config=config,
    )

    # #255: pin the worker's branch base to the repo's configured default
    # branch.  Without this the agent fell back to a hardcoded "main", which
    # silently routed around `default_branch: develop` repos like quadraui
    # and let local-only commits on the default branch slip into worker
    # branches.
    #
    # #934: when the target issue belongs to a milestone (`proposal.
    # milestone_number`, set by callers like `coord.milestone_dispatch.
    # dispatch_entry` that already fetched the issue) and the repo has
    # opted into the develop + feature-branch-per-milestone git model
    # (`repo.develop_branch` set), branch off `feature/ms-NN` instead —
    # `coord.branch_model.resolve_base_branch` falls back to today's flat
    # `default_branch` behavior for every other repo/proposal.
    from coord.branch_model import resolve_base_branch  # noqa: PLC0415

    if repo is not None:
        default_branch = resolve_base_branch(repo, proposal.milestone_number)
    else:
        default_branch = "main"

    # #4489/#4497: a row whose only unmet hard `after=` pre-req (or
    # inferred overlap edge, #2247) is itself in flight and approved
    # stacks its Work leg's branch on that pre-req's own branch instead,
    # when the repo opted into `pipeline.stacking`
    # (`coord.config.StackingConfig`). Re-derived fresh HERE, independent
    # of whatever the drive-queue tick's own (cache-based) pre-check
    # decided several minutes earlier — the same "never trust a threaded
    # decision" posture `resolve_base_branch` above already takes — so a
    # stale tick-time read can never land a worker on a branch that has
    # since stopped qualifying. `stacked_on` (the #4496 seam) is written
    # onto the drive-queue row right here, the moment this dispatch
    # actually commits to it; `None` for every repo that hasn't opted in
    # and for every `type` other than `work`, reproducing today's
    # behavior exactly.
    stacked_on: str | None = None
    if (
        repo is not None
        and proposal.type == "work"
        and config.pipeline.stacking.for_repo(proposal.repo_name)
    ):
        from coord.branch_model import resolve_stacking_for_dispatch  # noqa: PLC0415
        from coord.drive_queue import QueueEntry  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            get_drive_queue_entry,
            update_drive_queue_entry,
        )

        try:
            row = get_drive_queue_entry(proposal.repo_name, proposal.issue_number)
        except Exception:  # noqa: BLE001 — best-effort; unreadable row disables stacking
            row = None
        after = QueueEntry.from_row(row).after if row else ()
        if after:
            decision = resolve_stacking_for_dispatch(
                after,
                repo_github_for=lambda r: (
                    config.repo(r).github if config.repo(r) is not None else None
                ),
                board=board,
                entry_repo=proposal.repo_name,
                entry_issue=proposal.issue_number,
            )
            # #4497 review (blocking finding 1): the drive-queue tick that
            # let this row launch only ever checked a cached, possibly
            # several-minutes-stale snapshot of the SAME edges. If this
            # fresh, dispatch-time re-derivation says the row's unmet
            # edge(s) are NOT actually landed and do NOT qualify as a
            # stacking parent right now, falling back to `default_branch`
            # (the repo base branch) would dispatch the Work leg with no
            # ordering guarantee at all — strictly worse than today's
            # plain wait-for-merge behavior. Refuse instead: nothing has
            # been persisted yet at this point in `dispatch()`, so this is
            # a re-evaluable hold — the row is untouched and the next tick
            # re-derives this fresh — exactly like an ordinary unmet
            # pre-req leaves a row waiting today.
            if decision.blocked:
                raise ValueError(
                    f"{proposal.repo_name}#{proposal.issue_number}: "
                    "cannot dispatch — this row's hard after=/overlap "
                    "pre-req(s) have not landed, and no longer qualify as "
                    "an in-flight, approved stacking parent (#4497). "
                    "Waiting for the pre-req to land or become stackable "
                    "again."
                )
            if decision.stack is not None:
                default_branch = decision.stack.branch
                stacked_on = decision.stack.label
        # #4497 review (non-blocking): keep the row's own persisted
        # `stacked_on` in sync with THIS dispatch's verdict — including
        # clearing it when this dispatch does not stack. Without this, a
        # later re-dispatch of the same row (e.g. once the parent lands
        # and a plain Work retry no longer needs to stack at all) would
        # leave a stale parent on the row, which both reads as
        # `already_stacked` to the row's own children and would feed
        # #4498's merge-gate hold with a parent that is no longer real.
        if row is not None and str(row.get("stacked_on") or "") != (stacked_on or ""):
            try:
                update_drive_queue_entry(
                    proposal.repo_name, proposal.issue_number, stacked_on=stacked_on or "",
                )
            except Exception:  # noqa: BLE001 — best-effort: the dispatch itself must not fail
                pass

    # #305: artifact_paths are only relevant for work assignments.  Skip for
    # review, smoke, refinement, and other non-work types.
    artifact_paths: list[str] = []
    if proposal.type == "work" and repo is not None:
        artifact_paths = list(repo.artifact_paths)

    # #4246 (part 8, #4220 Phase 2): every rider still `state="riding"` on
    # THIS anchor — loaded ONCE here via `coord.state.riding_members_for_anchor`
    # (the SAME helper `coord.review`'s PR-body closing lines use, #4246
    # review) so the `## Riding along` briefing section below and the
    # `payload["workflow"]` override further down both read the identical
    # list, rather than two independent DB reads that could disagree
    # mid-dispatch. Already ordered by `position` — the member's index in
    # `RideAlongProposal.ordered_issue_numbers`, the dependency order the
    # anchor's own leg is meant to work through them in (see
    # `RideAlongMember`'s docstring) — NOT insertion order.
    riding_members: list["RideAlongMember"] = []
    if proposal.type == "work" and proposal.issue_number and repo is not None:
        from coord.state import riding_members_for_anchor  # noqa: PLC0415

        riding_members = riding_members_for_anchor(
            proposal.repo_name, proposal.issue_number
        )

    # #352: resolve new-issue guidance for new-issue-chat assignments.
    # Only resolve when the repo *explicitly configured* new_issue_guidance —
    # the resolver always returns a non-empty _DEFAULT, so checking
    # `if new_issue_guidance:` below would always send the field, causing
    # agents that predate #352 to reject the payload with a 400.  Gating on
    # the raw config field lets repos without guidance dispatch to any agent
    # (the agent's built-in NEW_ISSUE_CHAT_SYSTEM_PROMPT is fine without it).
    new_issue_guidance: str = ""
    if proposal.type == "new-issue-chat" and repo is not None and repo.new_issue_guidance:
        from pathlib import Path
        new_issue_guidance = repo.resolve_new_issue_guidance(Path(repo_path).expanduser())

    # #4166: precheck briefing contract — a work or fix leg's briefing
    # names the repo's declared fast compliance set, so the worker runs it
    # (and fixes anything it reports) before its final push, instead of
    # only ever finding out at the Test stage.
    precheck: str = ""
    if proposal.type in ("work", "fix") and repo is not None and repo.precheck:
        precheck = repo.precheck

    # #603: prepend the per-issue context digest to the TOP of a -p WORK
    # briefing (cross-repo deps / prior-attempt findings) so the worker reads
    # them first.  Only `work` (chat/refinement/conflict-fix carry no issue
    # context); the interactive and auto-loop fix/review paths inject at their
    # own sites, so this is the single -p work chokepoint (no double injection).
    #
    # #945 (docs/ORACLE_LOOP.md "The worker briefing contract"): right after
    # the #603 digest, prepend the oracle-loop contract when this repo has an
    # acceptance driver configured (the oracle-loop proxy — #944 never landed
    # a milestone-level flag, so "driver configured for this repo" is the
    # signal, mirroring the tests/acceptance/ auto-seal above) AND this issue
    # already has an authored slice, OR (#3212) is exempted from one —
    # oracle_loop_contract_block_for_slice covers both and returns "" only
    # when neither applies (e.g. before Gate A/#931 has run for it at all).
    # An exemption waives the automated gate, not the design contract the
    # milestone's mocks define, so the worker still needs the pointer — see
    # oracle_loop_contract_block_for_slice's docstring for the exempted-issue
    # variant.
    #
    # #2166: this used to re-derive "does a slice exist" by scanning the
    # dispatching HOST's local base checkout (`repo_root / search_root`) —
    # a second, independent read from the #1138 gate above, which reads the
    # default branch over `gh`. A stale base checkout (nothing refreshes it
    # automatically — see docs/ORACLE_LOOP.md) made the two disagree: the
    # gate let a dispatch through because the slice existed on the default
    # branch, while this scan came back `""` because the local clone hadn't
    # pulled it yet, silently sending the worker with no oracle contract at
    # all. Now this builds the block from `oracle_readiness` — the EXACT
    # verdict the gate above already computed — so there is only one read
    # and the two can never diverge again.
    briefing_text = proposal.briefing
    if proposal.type == "work" and proposal.issue_number:
        from coord.state import issue_context_block  # noqa: PLC0415

        oracle_contract = ""
        if config.acceptance.has_driver(proposal.repo_name):
            from coord.acceptance import (  # noqa: PLC0415
                oracle_loop_contract_block_for_slice,
            )

            if oracle_readiness is not None and oracle_readiness.applies:
                oracle_contract = oracle_loop_contract_block_for_slice(
                    proposal.repo_name,
                    proposal.issue_number,
                    has_slice=oracle_readiness.has_slice,
                    exempt=oracle_readiness.exempt,
                    ms_dir=oracle_readiness.ms_dir,
                    acceptance_dirname=oracle_readiness.acceptance_dirname,
                )
                # #2166 acceptance criterion: a gate must be able to fail,
                # and unconfirmed success is a defect — if the gate's own
                # verdict says there's a slice (or an exemption) to point
                # at, rendering the block must not silently come back
                # empty. That combination can only mean a bug in the
                # renderer above, not "no slice yet" (which `applies`/
                # `has_slice`/`exempt` already ruled out) — refuse loudly
                # rather than dispatch a worker with a hollow briefing.
                if (
                    oracle_readiness.has_slice or oracle_readiness.exempt
                ) and not oracle_contract:
                    raise DispatchRefused(
                        f"#2166: internal inconsistency building the "
                        f"oracle-loop briefing for {proposal.repo_name}#"
                        f"{proposal.issue_number} — the gate found a "
                        "slice/exemption (ms_dir="
                        f"{oracle_readiness.ms_dir!r}) but rendering the "
                        "contract block came back empty. Refusing rather "
                        "than dispatching a worker with no oracle "
                        "contract."
                    )

        # #1720: dispatch-time file-overlap fence — the union of file
        # footprints of every OTHER currently-running work-like assignment
        # in this repo, derived from live branch diffs (not the brain.py
        # prompt-only heuristic, which only covers `coord plan` and guesses
        # from issue body text). Advisory only; never blocks this dispatch —
        # see coord.overlap_fence.compute_overlap_fence's docstring for the
        # fail-open contract. "" when there's nothing running (or nothing
        # with a pushed branch), same no-op-prefix shape as issue_context_block.
        overlap_fence = ""
        if repo is not None and repo.github:
            from coord.overlap_fence import compute_overlap_fence  # noqa: PLC0415

            overlap_fence = compute_overlap_fence(
                proposal.repo_name,
                repo.github,
                default_branch,
                exclude_issue_number=proposal.issue_number,
            )

        briefing_text = (
            issue_context_block(proposal.repo_name, proposal.issue_number)
            + overlap_fence
            + oracle_contract
            + briefing_text
        )

        # #3112: append the reviewer's own repo-specific grading rules
        # (`reviews.repo_overrides`) so the worker can read the exact
        # criteria it will be reviewed against — before this, the override
        # rules were read in coord/review.py alone, so a worker could be
        # graded on (and request-changes'd for) a rule it was never shown.
        # `repo_focus_lines` is the SAME builder `build_review_briefing`
        # calls for the reviewer's copy, so the two can never drift.
        from coord.review import repo_focus_lines  # noqa: PLC0415

        focus_lines = repo_focus_lines(config.reviews, proposal.repo_name)
        if focus_lines:
            briefing_text = (
                briefing_text
                + "\n\n## What the reviewer will grade you against\n"
                + "\n".join(focus_lines)
                + "\n"
            )

        # #3676: blocking findings a reviewer already raised on SIBLING
        # issues (same epic/milestone) — recorded onto this issue by
        # `coord.briefing_lessons.record_sibling_lessons` when the sibling's
        # request-changes verdict landed, so this worker doesn't pay a fix
        # round to rediscover the same rule. Fail-soft, "" when none.
        from coord.briefing_lessons import sibling_lessons_block  # noqa: PLC0415

        briefing_text = (
            briefing_text
            + sibling_lessons_block(proposal.repo_name, proposal.issue_number)
            + UPSTREAM_GAP_BRIEFING_NOTE
            + WRONG_REPO_BRIEFING_NOTE
        )

        # #4246 (part 8, #4220 Phase 2): an anchor with riders bundled onto
        # it must have its OWN leg implement every member too — the bundle
        # only exists because `coord.preflight_size.propose_ride_along`
        # already decided they belong in the same leg, and the anchor's PR
        # closes every member below (`coord.review.open_pr_for_completed_
        # work`). A failed fetch refuses the WHOLE dispatch rather than
        # send a briefing with a member silently missing — re-dispatch
        # (not a partial briefing) is the recovery path for a transient
        # GitHub hiccup here, unlike the fail-open gates above this
        # function, because unlike those a missing member here is never
        # noticed again once the leg starts.
        if riding_members:
            member_triples: list[tuple[int, str, str]] = []
            for rider in riding_members:
                try:
                    member_issue_data = github_ops.get_issue(
                        repo.github, rider.member_issue
                    )
                except RuntimeError as exc:
                    raise DispatchRefused(
                        f"#4246: could not fetch rider #{rider.member_issue} "
                        f"(riding on anchor {proposal.repo_name}#"
                        f"{proposal.issue_number}) to build its briefing "
                        f"section: {exc}"
                    ) from exc
                if not member_issue_data:
                    raise DispatchRefused(
                        f"#4246: fetching rider #{rider.member_issue} "
                        f"(riding on anchor {proposal.repo_name}#"
                        f"{proposal.issue_number}) came back empty — "
                        "refusing rather than dispatching a briefing with "
                        "that member missing."
                    )
                member_triples.append(
                    (
                        rider.member_issue,
                        member_issue_data.get("title") or rider.title,
                        member_issue_data.get("body") or "",
                    )
                )
            briefing_text = briefing_text + ride_along_briefing_block(
                member_triples
            )
    elif proposal.type == EPIC_DECOMPOSE_TYPE and proposal.issue_number:
        # #3132 review: an epic-decompose worker gets a real worktree + branch
        # and implements the first slice (see WRITE_CAPABLE_SPEC_TYPES'
        # comment in coord/agent.py) — the same file-overlap exposure as a
        # `work` dispatch on this repo, so it gets the same #1720 dispatch-
        # time fence against other in-flight work-like assignments. Advisory
        # only; never blocks this dispatch (see
        # coord.overlap_fence.compute_overlap_fence's fail-open contract).
        overlap_fence = ""
        if repo is not None and repo.github:
            from coord.overlap_fence import compute_overlap_fence  # noqa: PLC0415

            overlap_fence = compute_overlap_fence(
                proposal.repo_name,
                repo.github,
                default_branch,
                exclude_issue_number=proposal.issue_number,
            )

        # #3132: append (not prepend — unlike the #603/#945 work-stage
        # blocks above, there is no per-issue context digest or oracle-loop
        # contract to lead with here) the decompose-and-queue contract so a
        # worker sees it durably from the coordinator itself, not only from
        # whatever the epic's own body happens to say.
        briefing_text = (
            briefing_text
            + overlap_fence
            + "\n\n"
            + epic_decompose_briefing(proposal.issue_number)
        )

    # #3241: name the stages this worker cannot verify locally — the
    # dispatcher already routed to the best-covering machine above
    # (`capability_routing`), so a non-empty `unmet_capabilities` here means
    # a genuine multi-capability diff no single configured machine fully
    # covers, not a routing miss. Appended (not prepended) — this is a
    # constraint on what the worker may CLAIM, read after the task itself.
    if (
        proposal.type == "work"
        and capability_routing is not None
        and capability_routing.unmet_capabilities
    ):
        briefing_text = briefing_text + capability_routing.briefing_note(machine.name)

    # #3663: dell64 (and any other machine `is_shared_windows_desktop` says
    # needs it) is a shared desktop the user actually sits at — appended
    # for every assignment type, not just `work`, since the hazard this
    # guards against (a worker improvising process cleanup with a shell
    # command) isn't confined to one leg shape. The mechanical guard
    # (`deny_commands_for_machine`, above) is the thing that actually
    # stops it; this is the advisory half, same relationship every other
    # `files_forbidden`/`deny_commands` pairing in this module has between
    # its CLI-enforced and prompt-level halves. Routed through the same
    # `coord.agent.is_shared_windows_desktop` predicate `deny_commands_for_
    # machine` uses, rather than a second, independently-maintained
    # `"windows" in machine.capabilities` check — see that predicate's
    # docstring for why bare `"windows"` is still what it checks today.
    from coord.agent import is_shared_windows_desktop  # noqa: PLC0415

    if is_shared_windows_desktop(machine.capabilities):
        briefing_text = briefing_text + WINDOWS_SHARED_DESKTOP_BRIEFING_NOTE

    url = f"http://{machine.host}:{AGENT_PORT}/assign"
    payload: dict = {
        "repo_name": proposal.repo_name,
        "repo_path": repo_path,
        "issue_number": proposal.issue_number,
        "issue_title": proposal.issue_title,
        "briefing": briefing_text,
        "files_allowed": proposal.files_likely,
        "files_forbidden": files_forbidden,
        "pull_repos": list(pull_repos),
        "deny_commands": deny_commands,
        "model": wire_model,
        "type": proposal.type,
        "branch": default_branch,
    }
    # #351: only send artifact_paths when non-empty — older agents reject
    # unknown payload keys with a 400.  When absent the agent falls back to
    # self.artifact_paths (startup config).
    if artifact_paths:
        payload["artifact_paths"] = artifact_paths
    # #352: only send new_issue_guidance when non-empty — older agents don't
    # have this field and will reject the payload with a 400.
    if new_issue_guidance:
        payload["new_issue_guidance"] = new_issue_guidance
    # #4166: only send precheck when non-empty — older agents don't have
    # this field and will reject the payload with a 400.
    if precheck:
        payload["precheck"] = precheck
    # #4531: only send worker_plugins when the repo explicitly opted in
    # (`Repo.worker_plugins: true`) — older agents don't have this field and
    # will reject the payload with a 400. Every other repo relies on
    # `AssignmentSpec.worker_plugins`'s own `False` default, which suppresses
    # this leg's Claude Code plugins (incl. LSP) regardless of dispatch
    # type, so omitting the key here is itself the fix, not a gap.
    if repo is not None and repo.worker_plugins:
        payload["worker_plugins"] = True
    # Only send fresh_branch when True — older agents don't have this field
    # and will reject the payload with a 400.
    if fresh_branch:
        payload["fresh_branch"] = True
    # Only send target_branch when set — agents predating #target_branch
    # (and the AssignmentSpec(**body) kwargs check) reject unknown fields.
    if proposal.target_branch:
        payload["target_branch"] = proposal.target_branch
    # #315: only send resume_session_id when set — older agents without the
    # field reject unknown payload keys with a 400.
    if getattr(proposal, "resume_session_id", None):
        payload["resume_session_id"] = proposal.resume_session_id
    # #2188: the issue's GitHub labels, so the agent's own reap can see
    # `coord.models.DELIVERABLE_ANALYSIS_LABEL` without a DB/GitHub round
    # trip (config-free agent — docs/EPHEMERAL_WORKERS.md). Only sent when
    # non-empty, same discipline as every optional wire field above — an
    # agent predating `AssignmentSpec.issue_labels` 400s on an unrecognized
    # kwarg.
    if proposal.issue_labels:
        payload["issue_labels"] = list(proposal.issue_labels)
    # #3681/#3722/#4242: the `coord:workflow` opt-in label — or `ultracode`,
    # which implies it (operators read "ultracode" as "do the most thorough
    # thing", not just "pick opus") — OR, now, the free size heuristic
    # (`coord.preflight_size.choose_work_mode`, #4220 Phase 2), only for
    # `type="work"` dispatches, mirroring `provider_issue_labels`'s
    # identical `type == "work"` gate above (a label/score meant for the
    # eventual work leg must not leak into a review/smoke/plan proposal).
    # Only sent when True — never False — same "don't 400 an older agent on
    # an unknown kwarg" discipline as every other optional field in this
    # block; an agent predating `AssignmentSpec.workflow` simply runs the
    # leg as a normal (non-workflow) Work leg.
    from coord.agent import is_tranche_leg  # noqa: PLC0415
    from coord.preflight_size import WorkModeDecision, choose_work_mode  # noqa: PLC0415

    if proposal.type == "work":
        workflow_threshold = None
        if repo is not None and config.preflight_guard_enabled(repo.name):
            workflow_threshold = config.preflight_guard.for_repo(
                repo.name
            ).workflow_threshold

        # The `/usage` pace probe only matters once a size-based workflow
        # is even reachable — a repo with the guard off, or with no
        # `workflow_threshold`, never pays for it (same posture
        # `current_pace_decision` itself takes for `pacing.enabled: false`).
        pace_decision = None
        if workflow_threshold is not None:
            from coord.usage_limits import current_pace_decision  # noqa: PLC0415

            pace_decision = current_pace_decision(config.pacing)

        work_mode_decision = choose_work_mode(
            proposal_type=proposal.type,
            issue_labels=proposal.issue_labels,
            score=preflight_guard_result.score,
            triage_cleared=preflight_guard_result.triage_cleared,
            pace=pace_decision,
            workflow_threshold=workflow_threshold,
        )
        # #4246 (part 8, #4220 Phase 2): a rider record already bundled THIS
        # issue's siblings onto its leg (part 7) on the strength of a
        # workflow decision made BEFORE this leg started — pace or today's
        # score reading "single" now must never un-bundle them onto a
        # single leg that can't carry them, so riders hold the mode in
        # place regardless of what `choose_work_mode` just said.
        if riding_members:
            work_mode_decision = WorkModeDecision(
                "workflow", f"ride-along:{len(riding_members)} riders"
            )
        if work_mode_decision.mode == "workflow":
            payload["workflow"] = True

        from coord.audit import record_audit  # noqa: PLC0415

        record_audit(
            tier="business",
            category="dispatch",
            event_type="work_mode_chosen",
            actor="dispatch",
            summary=(
                f"{proposal.repo_name}#{proposal.issue_number}: "
                f"{work_mode_decision.mode} ({work_mode_decision.reason})"
            ),
            repo=proposal.repo_name,
            issue=proposal.issue_number,
            details={
                "mode": work_mode_decision.mode,
                "reason": work_mode_decision.reason,
                "score": (
                    preflight_guard_result.score.total
                    if preflight_guard_result.score is not None
                    else None
                ),
            },
        )
    # #4128: the canned tranche-template opt-in, independent of (but only
    # ever True alongside) `workflow` above — `is_tranche_leg` only matches
    # the explicit `coord:tranche` label, never `ultracode`, so an
    # `ultracode`-only work leg stays a generic #3681 workflow leg without
    # also pulling in the pilot-batch-specific recipe. Same "omit, never
    # send False" discipline as every optional field in this block — an
    # agent predating `AssignmentSpec.tranche` simply runs the leg as an
    # ordinary workflow leg (or single leg) instead.
    if is_tranche_leg(proposal.type, proposal.issue_labels):
        payload["tranche"] = True
    # #2131: per-leg spend ceiling, resolved here (CLI/daemon lane) and
    # carried on the wire so a config-free agent is covered too. Sent ONLY
    # when the operator has actually configured one — with no `budget:` block
    # `ceiling_for` returns None, the key is omitted, and the payload stays
    # byte-identical to pre-#2131 (so an agent predating the field, which
    # 400s on any unrecognized kwarg, is unaffected until someone opts in).
    _budget = getattr(config, "budget", None)
    _cost_ceiling = _budget.ceiling_for(proposal.type) if _budget is not None else None
    if _cost_ceiling:
        payload["cost_ceiling_usd"] = _cost_ceiling
    # #324/#1711: send the resolved provider name unless it's the vanilla
    # (uncustomized) implicit "claude" default — see
    # _wire_payload_needs_provider_field's docstring for why a customized
    # "claude" definition must NOT be silently omitted (#1711 review of the
    # #324 payload-omission gap). Older agents that predate #425's
    # spec.provider field would reject an unknown payload key; omitting the
    # field for the untouched default keeps every no-providers.-block
    # deployment's wire payload byte-identical to pre-#324 (no-config
    # parity requirement).
    if effective_provider_name and _wire_payload_needs_provider_field(
        effective_provider_name, config,
    ):
        payload["provider"] = effective_provider_name
    # #3945: a custom system prompt — only ever set by the board-doctor
    # follow-through's plan leg, whose JSON-plan contract differs from
    # `type="plan"`'s default `WORKER_PLAN_PROMPT` schema (see
    # `Proposal.system_prompt`'s docstring). Same "only send when set"
    # discipline as every other optional field above — an agent predating
    # `AssignmentSpec.system_prompt` 400s on an unrecognized kwarg.
    if proposal.system_prompt:
        payload["system_prompt"] = proposal.system_prompt

    resp = httpx.post(url, json=payload, timeout=ASSIGN_POST_TIMEOUT_SECS)
    if (
        resp.status_code == 400
        and "provider" in payload
        and "provider_def" not in payload
        and config.providers.definitions.get(effective_provider_name) is not None
    ):
        # #1796 fix iteration 1 (review finding, blocking): the first
        # attempt above deliberately never carries "provider_def" — the
        # original #1796 patch attached it unconditionally to every
        # named-provider dispatch whenever the coordinator's own config had
        # a matching definition, which is a strictly wider condition than
        # "the agent actually needs it". "provider_def" is a field ONLY an
        # agent already updated PAST this release understands —
        # AssignmentSpec(**body) 400s on any unrecognized kwarg
        # (coord/agent_app.py) — so an agent that already supports
        # "provider" (#324) but hasn't yet received #1796's release would
        # get a brand-new hard 400 on every named-provider dispatch,
        # including ones that were already working correctly against its
        # own local providers.definitions (coordinator.yml). That's a
        # regression of an already-working path, not just a failure to fix
        # the config-free case #1796 targets — see docs/EPHEMERAL_WORKERS.md
        # and coord.agent.AgentServer._resolve_provider's docstring for what
        # "provider_def" is actually for.
        #
        # So "provider_def" is attached ONLY as a one-shot retry, fired
        # only once the agent has ALREADY refused the bare "provider"
        # payload with a 400. That 400 can only come from one of two agent
        # generations: (a) one old enough to predate #1796's refusal logic
        # never 400s here at all — it either resolves the name from its own
        # local registry (unchanged, no regression) or silently falls back
        # to the legacy claude path (the pre-#1796 bug, unaffected either
        # way by this change and unaffected by whether provider_def would
        # have helped); or (b) one new enough to run #1796's
        # `_resolve_provider` (coord/agent.py) — which means it is ALSO new
        # enough to accept "provider_def" — could not resolve the name from
        # its own local registry (a genuinely config-free agent, or a local
        # registry that's missing/stale relative to the coordinator's own)
        # and explicitly refused rather than guess. Retrying is safe to do
        # unconditionally on any 400 here because every ValueError
        # `AgentServer.assign` can raise is checked before it ever creates
        # an AgentAssignment or touches git/worktree state (coord/agent.py)
        # — so a retry can never double-spawn a worker or leak a worktree.
        # An unrelated 400 (e.g. a bad repo_path) just fails identically on
        # the retry too, and that message is what the caller ultimately
        # sees via _reraise_with_body below.
        from coord.providers import provider_def_to_wire  # noqa: PLC0415

        definition = config.providers.definitions[effective_provider_name]
        retry_payload = dict(payload, provider_def=provider_def_to_wire(definition))
        resp = httpx.post(url, json=retry_payload, timeout=ASSIGN_POST_TIMEOUT_SECS)

    if resp.status_code == 400 and "cost_ceiling_usd" in payload:
        # #2131: the agent lane lags the CLI/daemon lane (a `coord/agent.py`
        # change reaches agents only after a PyPI release plus `coord agent
        # update` — docs/AGENT_OPERATIONS.md). An agent that predates
        # `AssignmentSpec.cost_ceiling_usd` 400s on the unrecognized kwarg,
        # so without this fallback the first operator to enable `budget:`
        # would take the WHOLE FLEET's dispatch down until every agent was
        # updated. Retry once without the ceiling: an uncapped leg is exactly
        # today's behaviour, and is unambiguously better than no leg at all.
        # Safe to retry unconditionally — `AgentServer.assign` validates
        # every ValueError case before creating an assignment or touching
        # git/worktree state, so this can never double-spawn a worker.
        degraded_payload = {
            k: v for k, v in payload.items() if k != "cost_ceiling_usd"
        }
        retried = httpx.post(url, json=degraded_payload, timeout=ASSIGN_POST_TIMEOUT_SECS)
        if retried.status_code != 400:
            _log.warning(
                "agent %s rejected cost_ceiling_usd (#2131) — dispatched "
                "UNCAPPED; run `coord agent update` on that machine",
                machine.name,
            )
            resp = retried

    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        reraised = _reraise_with_body(e, machine.name)
        # The agent's low-disk refusal (`AgentServer.assign`,
        # coord/agent.py) crosses this HTTP boundary as a plain 400 —
        # indistinguishable, to a bare `httpx.HTTPStatusError`, from any
        # other dispatch-time rejection. `classify_error`/`is_retryable`
        # (coord/network.py) map a 400 to the retryable `HTTP_ERROR`
        # state, so recognising `cargo_cache.LOW_DISK_HOLD_MARKER` in the
        # folded-in body here and raising `DispatchRefused` instead gives
        # this the exact same re-evaluable-refusal shape
        # `enforce_preflight_guard`'s `SIZE_TRIAGE_PENDING_MARKER` refusal
        # has: never retried by `dispatch_with_retry` (a `ValueError`
        # subclass), and parked rather than blocked by
        # `coord.drive_queue`'s reconciliation once it recognises the same
        # marker in the row's own exit reason.
        from coord import cargo_cache  # noqa: PLC0415

        if cargo_cache.is_low_disk_hold_reason(str(reraised)):
            raise DispatchRefused(str(reraised)) from e
        raise reraised from e
    result = resp.json()
    # #324: attach the resolved provider name to the response dict so callers
    # that record the dispatched assignment (cli.py, dashboard/server.py) can
    # persist it without re-resolving the config precedence chain.
    result["_provider_name"] = effective_provider_name
    # #4147: same "attach to the response, let the caller persist it"
    # discipline as `_provider_name` above — `capability_routing` is only
    # ever set for `proposal.type == "work"`, so this is `None`/empty for
    # every other dispatch kind.
    if capability_routing is not None and capability_routing.unmet_capabilities:
        result["_unsatisfied_capabilities"] = list(capability_routing.unmet_capabilities)
    # #4497: same "attach to the response, let the caller persist it"
    # discipline as `_provider_name`/`_unsatisfied_capabilities` above —
    # `None`/absent for every dispatch that didn't stack (every repo that
    # hasn't opted into `pipeline.stacking`, and every `type` other than
    # `work`). The drive-queue row's own `stacked_on` is already written
    # above, directly, the moment this dispatch commits to it; this is
    # the parallel seam for whichever caller builds this dispatch's
    # `Assignment` record to persist the SAME value onto it (#4496's
    # `Assignment.stacked_on` field) rather than this function reaching
    # into that record itself.
    if stacked_on:
        result["_stacked_on"] = stacked_on
    return result


def dispatch_with_retry(
    proposal: Proposal,
    config: Config,
    *,
    max_retries: int = 3,
    backoff_base: float = 60.0,
    pull_repos: Iterable[str] = (),
    fresh_branch: bool = False,
    on_retry: callable | None = None,
    status_fetcher=None,
    credential_fetcher=None,
    credential_timeout_fetcher=None,
    issue_liveness_fetcher=None,
    board: "Board | None" = None,
    pr_liveness_ensurer: "Callable[[str, str], dict | None] | None" = None,
) -> dict:
    """Dispatch with exponential backoff on transient failures.

    *status_fetcher* (#3353) is forwarded to `dispatch()` untouched — see
    its docstring for the liveness-routing gate it opts into.

    *credential_fetcher* (#3371), *credential_timeout_fetcher* (#4004), and
    *issue_liveness_fetcher* (#3376) are forwarded to `dispatch()`
    untouched — see its docstring for the STRUCTURAL DISPATCH-LIVENESS GATE
    they opt into. A `DispatchRefused` from that gate is NOT retried (it is
    a `ValueError` subclass, so it hits the same `except ValueError: raise`
    below unchanged) — a closed issue, an already-merged branch, or a dead
    credential is not a transient condition backoff can fix. (A credential
    probe TIMEOUT is still refused the same way here — #4004's re-route and
    re-evaluable-block handling live downstream, in `dispatch()`'s own
    reroute search and in `coord.drive_queue`'s classification of the
    refusal, not in this retry loop.)

    *board* (#3817) is forwarded to `dispatch()` untouched — see
    `enforce_preflight_guard`'s docstring for the STRUCTURAL PREFLIGHT-
    SIZE GATE it opts into. Defaults to `None` for callers that don't
    have a board in scope, same fail-open posture as the gate itself.

    *pr_liveness_ensurer* (#4350) is forwarded to `dispatch()` untouched —
    see its docstring for the STRUCTURAL PR-LIVENESS GATE it opts into.
    """
    from coord.network import classify_error, is_retryable

    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            return dispatch(
                proposal, config,
                pull_repos=pull_repos, fresh_branch=fresh_branch,
                status_fetcher=status_fetcher,
                credential_fetcher=credential_fetcher,
                credential_timeout_fetcher=credential_timeout_fetcher,
                issue_liveness_fetcher=issue_liveness_fetcher,
                board=board,
                pr_liveness_ensurer=pr_liveness_ensurer,
            )
        except httpx.HTTPError as exc:
            state, reason = classify_error(exc)
            if not is_retryable(state) or attempt == max_retries:
                raise
            wait = backoff_base * (2 ** attempt)
            if on_retry:
                on_retry(attempt + 1, max_retries, state, reason, wait)
            time.sleep(wait)
            last_exc = exc
        except ValueError:
            raise
    raise last_exc  # unreachable, but satisfies type checker


@dataclass(frozen=True)
class CapabilityRouting:
    """Outcome of routing a `type="work"` dispatch by
    `smoke_tests.capability_rules` (#3241).

    Before this, work dispatch picked a machine purely by load/name among
    machines that merely carry the repo — nothing routed a `type="work"`
    leg the way `capability_rules` already routes the Test stage. A
    platform-specific diff (e.g. `quadraui/src/macos/backend.rs`) could
    land on a machine that can never build or run its own suite; the
    worker then iterates with no local signal and self-records its own
    `coord test` verdict (#2217), which the board stores as an explicit
    UNCONFIRMED pass (#2464) — the pipeline knows the verdict is unbacked
    and proceeds anyway.

    ``machine_name`` is the chosen machine — always one that
    `Machine.can_work_on(repo_name)`, never left unset: a multi-capability
    diff that no single configured machine fully covers still gets the
    machine covering the MOST of the matched capabilities, deterministically
    (see `route_work_by_capability`), rather than being refused. ANDing the
    requirements and refusing when no machine satisfies all of them would
    route to zero machines the instant two matched rules need capabilities
    no machine ever carries together (gtk+windows vs. macos) — the #1678
    shape, and the exact mistake #3177 documented for the Test stage's own
    routing.

    ``unmet_capabilities`` are the matched capabilities `machine_name` does
    NOT declare — empty when it fully satisfies every matched rule. The
    caller (`dispatch()`) turns a non-empty tuple into a briefing note
    naming the stages the worker cannot verify locally, and telling it not
    to self-record a verdict for one of them — the UNCONFIRMED path must
    never be reachable for a capability the dispatcher itself could have
    satisfied by routing correctly in the first place.

    ``rerouted`` is True when `machine_name` differs from the machine the
    caller originally proposed — i.e. the proposed pick didn't fully cover
    the matched capabilities and a better (or fully satisfying) one existed.
    """

    machine_name: str
    unmet_capabilities: tuple[str, ...]
    rerouted: bool

    def briefing_note(self, machine_name: str) -> str:
        """One appended briefing block naming the stages this dispatch
        cannot verify locally (#3241).

        Only meaningful when `unmet_capabilities` is non-empty — callers
        guard on that before appending this. Directive, not just
        informational: self-recording a `coord test` verdict (#2217) for a
        stage the worker could never actually run is exactly the
        UNCONFIRMED-pass shape #3241 exists to close off.
        """
        caps = ", ".join(self.unmet_capabilities)
        return (
            "\n\n## Capabilities you cannot verify locally (#3241)\n\n"
            f"This machine ({machine_name}) does not declare: {caps}. No "
            "single configured machine covers every capability this diff's "
            "`## Files` touch (see `smoke_tests.capability_rules` in "
            "coordinator.yml), so at least one Test-stage suite cannot be "
            "built or run here. Do NOT self-record a passing `coord test` "
            "verdict for a stage you could not actually run — leave those "
            "to the Test stage's own capability-matched machine. A verdict "
            "recorded without an independent re-run on the right hardware "
            "is an UNCONFIRMED pass (#2464), not a real one."
        )


#: Only the LEADING run of bracket tags counts as backend routing — a title
#: that happens to mention `[gtk]` later, in free text, must not be read as
#: a backend pin.
_LEADING_TAGS_RE = re.compile(r"^(?:\[[^\]]+\]\s*)+")


def backend_capability_from_title(issue_title: str) -> str | None:
    """The backend capability an issue's leading title tag names, or `None`.

    `[win]`/`[macos]`/`[gtk]` are quadraui's per-backend issue-title prefix
    convention (see this module's own #4056 note on `route_work_by_capability`
    below). A retry's title carries extra bookkeeping tags ahead of it
    (`"[retry] [win] Service the control channel..."`), so every leading
    bracket tag is checked, not just the first — reusing
    `coord.board_doctor_followthrough.normalize_capability`'s own
    `"win"->"windows"` alias table rather than a second copy of it (#2096,
    "one question, one answer"). Returns the first leading tag that
    normalizes onto `coord.board_doctor_followthrough.KNOWN_BACKEND_CAPABILITIES`
    — the one shared "is this capability a native backend" set, also
    reused by `coord.config.is_native_visible` (#4285); a bookkeeping tag
    (`[retry]`, `[fix-1]`) normalizes to itself and is simply skipped.
    """
    from coord.board_doctor_followthrough import (  # noqa: PLC0415
        KNOWN_BACKEND_CAPABILITIES,
        normalize_capability,
    )

    match = _LEADING_TAGS_RE.match((issue_title or "").lstrip())
    if not match:
        return None
    for raw in re.findall(r"\[([^\]]+)\]", match.group(0)):
        capability = normalize_capability(raw)
        if capability in KNOWN_BACKEND_CAPABILITIES:
            return capability
    return None


def route_work_by_capability(
    *,
    proposed_machine_name: str,
    repo_name: str,
    files_likely: list[str],
    machines: list[Machine],
    capability_rules: list[SmokeRule],
    repo_requires: Iterable[str] = (),
    issue_title: str = "",
    now: "datetime | None" = None,
) -> CapabilityRouting | None:
    """Pick the machine for a `type="work"` dispatch whose declared `##
    Files` (`files_likely`) match `smoke_tests.capability_rules`, whose
    title carries a `[win]`/`[macos]`/`[gtk]` backend tag (#4056,
    `backend_capability_from_title`), OR whose repo unconditionally
    `requires` a capability (#3241, #3351).

    Reuses `coord.smoke.required_capabilities` — the SAME function the Test
    stage's own routing uses to union `repo_requires` (`Repo.requires`,
    #3351 — e.g. vimcode's repo-wide nvim oracle) with the file-matched
    `capability_rules` result — rather than a second copy of the "what does
    this diff need" logic. #2096 ("one question, one answer"): a second copy
    drifting from the first is how the dead-prefix bugs in #1072 and #2953
    happened. Deferred import (not a module-level one) because `coord.smoke`
    imports `AGENT_PORT`/`ASSIGN_POST_TIMEOUT_SECS` from this module — a
    module-level import here would be circular.

    Returns `None` when neither `repo_requires` nor `files_likely` needs
    anything (the overwhelmingly common case) or when no machine survives
    the candidate filter below — both are the caller's signal to leave
    `proposal.machine_name` exactly as proposed; `dispatch()`'s own
    unresolved-machine/repo_path checks are the right place for THAT
    refusal, not a second one here.

    A candidate must satisfy every one of (#3241 review):

    - `can_work_on(repo_name)` — declares the repo at all;
    - `repo_path(repo_name) is not None` — the SAME check
      `select_fix_machine`'s `_capable()` applies a few hundred lines below.
      Without it, a machine that lists the repo under `repos:` but has no
      `repo_paths` entry configured could be chosen as the reroute target;
      `dispatch()` sets `proposal.machine_name` from this function's result
      BEFORE its own pre-existing `repo_path` check runs, so an unfiltered
      pick here would mutate the proposal to an undispatchable machine
      before the caller ever sees the `ValueError`;
    - not in `paused_set(machines)` — the FULL cordon-inclusive set, the
      same one `coord.brain.propose()` and `coord assign`'s CLI both gate a
      `type="work"` proposal's machine on before it is ever chosen, and
      (#3599) the same set `select_fix_machine`/`rank_smoke_machines` now
      read too — `follow_on_paused_set()` is no longer used for ANY
      dispatch-target decision (see its docstring in
      `coord.machine_pause`). A reroute here must not land a `type="work"`
      leg on a machine the operator explicitly `coord pause`d, that is
      inside its declared `quiet_hours` window, or that a release cordon is
      draining — `dispatch()` itself has no other pause/quiet-hours check
      anywhere in its body, since that filtering has always been done
      upstream, and this new gate runs strictly after `coord plan` already
      did it once.

    *now* is forwarded to `paused_set()` untouched, exactly like
    `rank_smoke_machines`'s own *now* parameter — `None` (the default, and
    every production call site) evaluates quiet hours against the real
    clock; the seam exists purely so a test can pin a specific wall-clock
    moment instead of depending on whatever instant the suite happens to
    run at.

    Otherwise, scores every surviving candidate by how many of the matched
    capabilities it declares. The proposed machine wins ties (no pointless
    reroute — and its build cache is warm, same reasoning as
    `coord.smoke.rank_smoke_machines`'s worker preference); otherwise the
    highest-scoring machine wins, ties broken by `machines` list order
    (`coordinator.yml` declaration order — deterministic, never dict/set
    iteration order). A single-capability-rule diff with any fully-capable
    machine configured always resolves to `unmet_capabilities=()`; see
    `CapabilityRouting`'s docstring for the multi-capability case where no
    one machine fully covers it.

    #4056: *issue_title*'s backend tag is unioned into the required set
    exactly like a matched `capability_rules` entry — so a `[win]`-tagged
    issue whose `## Files` happen not to match any file-keyed rule (a repo
    that hasn't declared one yet, or a diff touching a backend-neutral
    shim) still routes to the windows host, instead of reading as
    "nothing required" and falling through to plain availability routing.
    """
    from coord.machine_pause import paused_set  # noqa: PLC0415
    from coord.smoke import required_capabilities  # noqa: PLC0415

    required = list(required_capabilities(repo_requires, files_likely, capability_rules))
    backend_capability = backend_capability_from_title(issue_title)
    if backend_capability and backend_capability not in required:
        required.append(backend_capability)
    if not required:
        return None

    paused = paused_set(machines, now=now)
    candidates = [
        m for m in machines
        if m.can_work_on(repo_name)
        and m.repo_path(repo_name) is not None
        and m.name not in paused
    ]
    if not candidates:
        return None

    def _coverage(m: Machine) -> int:
        return sum(1 for cap in required if cap in m.capabilities)

    scores = {m.name: _coverage(m) for m in candidates}
    best_score = max(scores.values())

    proposed = next((m for m in candidates if m.name == proposed_machine_name), None)
    if proposed is not None and scores[proposed.name] == best_score:
        best = proposed
    else:
        best = max(candidates, key=lambda m: scores[m.name])

    unmet = tuple(cap for cap in required if cap not in best.capabilities)
    return CapabilityRouting(
        machine_name=best.name,
        unmet_capabilities=unmet,
        rerouted=best.name != proposed_machine_name,
    )


def route_native_evidence_host(
    *,
    capability: str,
    repo_name: str,
    worker_machine_name: str,
    board: "Board",
    config: Config,
    now: "datetime | None" = None,
) -> str | None:
    """Pick the machine to run a #4286 native-evidence leg on: one that
    declares *capability* (e.g. ``"macos"`` for the ``mac-native`` driver)
    and can build *repo_name* — THE SAME ranking
    :func:`coord.smoke.rank_smoke_machines` already uses to route an
    ordinary Test-stage fan-out leg to a capable host (#2096, "one
    question, one answer": whether a machine can run a given capability
    for this repo must never be answered two different ways). Deferred
    import for the same circularity reason :func:`route_work_by_capability`
    already documents above: :mod:`coord.smoke` imports
    ``AGENT_PORT``/``ASSIGN_POST_TIMEOUT_SECS`` from this module.

    Returns the chosen machine's name, preferring *worker_machine_name*
    when it is itself capable and idle (a warm checkout is nice to have
    but not required — unlike an ordinary smoke leg, a native-evidence
    capture is cheap and rare, so this never refuses an otherwise-capable
    busy machine). Returns ``None`` when no configured machine declares
    *capability* at all, or every one that does is paused, cordoned, or in
    its quiet-hours window right now — the caller's signal to park the row
    with a "needs native evidence" reason rather than silently skip the
    check or merge without it (#4284).
    """
    from coord.smoke import rank_smoke_machines  # noqa: PLC0415

    ranked = rank_smoke_machines(
        [capability], repo_name, worker_machine_name, board, config, now=now,
    )
    return ranked[0].machine.name if ranked else None


@dataclass(frozen=True)
class LivenessRouting:
    """Outcome of routing a `type="work"` dispatch around an unreachable
    proposed machine (#3353).

    `route_work_by_capability` above reroutes on a capability-rule match;
    this reroutes on the ONE thing that mattered for #3349 and
    coord-tui#79 (2026-09-15, both "loud, attempts burned" — see the
    issue): whether `proposed_machine_name`'s agent actually answers right
    now. Before this, `dispatch()` POSTed straight to whatever machine the
    brain proposed or an operator named, with no liveness signal at all —
    the exact busy-vs-alive confusion #3353 already fixed for conflict-fix
    machine selection (`coord.conflict_fix.select_conflict_fix_machine`),
    left open here.

    Same opt-in shape as that function's `status_fetcher` parameter (#2096,
    "one question, one answer" — both route through the SAME
    `coord.network.probe_reachable` seam): a caller that hasn't wired a
    fetcher in gets `None` back from `route_work_by_liveness` and
    `proposal.machine_name` is left completely untouched.

    `machine_name` is `None` when the proposed machine AND every other
    eligible candidate all failed a live probe — the caller must not
    silently fall through to POSTing at the proposed machine (a fresh
    dead-box timeout that burns a drive-queue attempt, exactly what
    happened to #3349/#79) — and ALSO (#3353 review round 3) when the only
    reachable candidates would cover FEWER of the diff's required
    `capability_rules` capabilities than the proposed machine does. A
    refusal there is deliberate: silently rerouting a capability-matched
    diff onto a capability-blind box is the very UNCONFIRMED-verdict hole
    `route_work_by_capability` exists to close (#2217/#2464), and it would
    be *worse* than pre-#3353 behaviour, which at least failed loudly with
    an `httpx` timeout instead of succeeding on the wrong hardware.

    `tried` names every machine considered, in order, paired with why it
    was skipped — a live-probe reason for the ones actually probed, and a
    `capability shortfall` note for the ones ruled out before any probe —
    same shape as `FixMachineSelection.tried` below, so both "why didn't a
    fix land" and "why didn't a dispatch land" read the same way to an
    operator.

    `rerouted` is True when `machine_name` differs from what was proposed —
    i.e. the proposed machine failed its probe and a live fallback existed.
    """

    machine_name: str | None
    rerouted: bool
    tried: tuple[tuple[str, str], ...] = ()


def repo_capable_unpaused_candidates(
    repo_name: str,
    machines: list[Machine],
    paused: "set[str]",
    *,
    exclude: str | None = None,
) -> list[Machine]:
    """Every machine in *machines* that `can_work_on(repo_name)`, has a
    configured `repo_path`, and is not in *paused* — the ONE candidate
    filter `route_work_by_liveness` and `route_work_by_credential` both
    apply to their fallback search (#4004 review: previously two
    hand-copied inline list comprehensions, same filter, same bug surface
    if one ever drifted from the other). *exclude*, when given, additionally
    drops that one machine name (the proposed machine itself, which the
    caller already probed separately).

    *paused* is the caller's own `paused_set(machines, now=...)` result —
    this function does not call it itself, so a caller juggling several
    repos in one pass (e.g. `coord.commands.drive_queue`'s credential-
    routing sweep) computes it once and reuses it across repos instead of
    paying `paused_set`'s own machine-scan cost per repo.
    """
    return [
        m for m in machines
        if m.name != exclude
        and m.can_work_on(repo_name)
        and m.repo_path(repo_name) is not None
        and m.name not in paused
    ]


def route_work_by_liveness(
    *,
    proposed_machine_name: str,
    repo_name: str,
    machines: list[Machine],
    files_likely: "list[str] | None" = None,
    capability_rules: "list[SmokeRule] | None" = None,
    status_fetcher=None,
    now: "datetime | None" = None,
) -> LivenessRouting | None:
    """Reroute a `type="work"` dispatch away from `proposed_machine_name`
    when it fails a LIVE reachability probe, onto any other repo-capable,
    unpaused machine that passes one (#3353).

    Returns `None` — meaning "nothing for the caller to do, proceed
    unchanged" — in three cases: *status_fetcher* is `None` (opted out,
    the default); `proposed_machine_name` isn't in `machines` at all
    (`dispatch()`'s own "Unknown machine" check is the right place for
    that refusal, not a second one here); or the proposed machine's probe
    succeeds (nothing to reroute). Returns a `LivenessRouting` with
    `machine_name=None` — which the caller MUST treat as a hard refusal,
    not a "proceed with the original pick" signal — only when the proposed
    machine is down AND every fallback is too.

    Candidate filter for fallbacks mirrors `route_work_by_capability`'s
    (#3241 review): `can_work_on(repo_name)`, a configured `repo_path`, and
    not in the FULL cordon-inclusive `paused_set()` — this is new work
    being routed for the first time, not the tail of a leg already running
    elsewhere. (#3599: `select_fix_machine` below reads the same FULL
    `paused_set()` now too — `follow_on_paused_set()` is no longer used for
    any dispatch-target decision anywhere in this module.)

    *files_likely* / *capability_rules* make that filter CAPABILITY-AWARE
    (#3353 review round 3), closing the gap between this gate and the
    #3241 one it runs after. `dispatch()` runs `route_work_by_capability`
    first, so by the time this sees `proposed_machine_name` it is already
    the capability-CHOSEN machine when any rule matched the diff's `##
    Files`. A capability-blind fallback filter here would therefore undo
    that routing the instant the capability-matched machine was also down:
    a GTK diff routed to the one GTK box would silently land on a box with
    no GTK at all, and the POST would look perfectly successful — the
    UNCONFIRMED-verdict hole (#2217/#2464) reopened by the very gate that
    was supposed to make dispatch safer.

    So fallbacks are scored with the SAME `coord.smoke.match_rules` matcher
    and the same "count the covered capabilities" rule
    `route_work_by_capability` uses (never a second copy of that logic —
    #2096), and a fallback is eligible only if it covers at LEAST as many
    of the matched capabilities as the proposed machine does. Note this is
    a floor, not an AND over the requirements: it preserves
    `CapabilityRouting`'s never-zero-machines property (a gtk+windows diff
    that no single machine fully covers still reroutes, to another machine
    with the same best-available coverage) while refusing the one case that
    is strictly a regression — dropping coverage the dispatcher had already
    secured. Passing neither argument (the default) keeps the old
    capability-blind behaviour for callers that have no diff to match.

    *status_fetcher* and *now* are forwarded to `probe_reachable`/
    `paused_set` untouched — see those functions' docstrings.
    """
    if status_fetcher is None:
        return None

    from coord.machine_pause import paused_set  # noqa: PLC0415
    from coord.network import probe_reachable  # noqa: PLC0415

    proposed = next((m for m in machines if m.name == proposed_machine_name), None)
    if proposed is None:
        return None

    reachable, reason = probe_reachable(proposed, status_fetcher=status_fetcher)
    if reachable:
        return None

    tried: list[tuple[str, str]] = [(proposed_machine_name, reason or "unreachable")]

    required: tuple[str, ...] = ()
    if capability_rules:
        from coord.smoke import match_rules  # noqa: PLC0415

        required = tuple(match_rules(list(files_likely or []), capability_rules))

    def _coverage(m: Machine) -> int:
        return sum(1 for cap in required if cap in m.capabilities)

    paused = paused_set(machines, now=now)
    fallbacks = repo_capable_unpaused_candidates(
        repo_name, machines, paused, exclude=proposed_machine_name,
    )

    skipped: list[tuple[str, str]] = []
    if required:
        floor = _coverage(proposed)
        eligible = [m for m in fallbacks if _coverage(m) >= floor]
        for m in fallbacks:
            if _coverage(m) < floor:
                missing = ", ".join(c for c in required if c not in m.capabilities)
                skipped.append(
                    (m.name, f"capability shortfall (does not cover: {missing})")
                )
        # Stable sort: better coverage first, `machines` declaration order
        # preserved within a tier — same determinism rule as
        # `route_work_by_capability`'s tie-break, never dict/set order.
        eligible.sort(key=_coverage, reverse=True)
    else:
        eligible = fallbacks

    for m in eligible:
        ok, why = probe_reachable(m, status_fetcher=status_fetcher)
        if ok:
            return LivenessRouting(
                machine_name=m.name, rerouted=True, tried=tuple(tried),
            )
        tried.append((m.name, why or "unreachable"))

    tried.extend(skipped)
    return LivenessRouting(machine_name=None, rerouted=False, tried=tuple(tried))


def sole_test_capabilities(machine: Machine, machines: list[Machine]) -> frozenset[str]:
    """Every capability *machine* is the ONLY member of *machines* to
    declare (#4130) — a `macos`/`windows`-shaped single point of
    Test-stage capacity: the 2026-11-25 macmini incident this exists for
    (the issue's own `## Problem`) is exactly "the one `macos` Test host
    also ran a heavy Work tranche".

    Capability membership only — never busy/paused/reachability, which
    stay the caller's own concern, same separation
    :func:`coord.smoke._capability_matched_machines` keeps. A machine with
    no capabilities at all, or every one of whose capabilities some OTHER
    machine also declares, returns an empty set — never reserved by
    :func:`machine_reserved_for_test`.
    """
    elsewhere: set[str] = set()
    for m in machines:
        if m.name != machine.name:
            elsewhere.update(m.capabilities)
    return frozenset(c for c in machine.capabilities if c not in elsewhere)


def machine_reserved_for_test(machine: Machine, machines: list[Machine], board: "Board") -> bool:
    """Is *machine* currently reserved for a Test leg (#4130)?

    True only when BOTH hold: *machine* is the sole holder of some
    capability (:func:`sole_test_capabilities` non-empty) AND *board*
    carries at least one `type="smoke"` assignment that is
    `pending`/`running` there right now. A machine with no sole capability
    is never reserved — ordinary routing (capacity caps, liveness, pause)
    governs it exactly as it did before this field existed, and a
    sole-capability host with no Test leg in flight has nothing to
    protect either.
    """
    if not sole_test_capabilities(machine, machines):
        return False
    return any(
        a.machine_name == machine.name
        and a.type == "smoke"
        and a.status in ("pending", "running")
        for a in board.active
    )


@dataclass(frozen=True)
class TestReservationRouting:
    """Outcome of routing a `type="work"` dispatch around a sole-capability
    Test host while it is busy running the one Test leg only it can run
    (#4130).

    `machine_name` is `None` when the proposed machine is reserved
    (:func:`machine_reserved_for_test`) AND no other repo-capable, unpaused,
    unreserved candidate exists — the caller must refuse the dispatch
    rather than silently starving the Test leg the reservation exists to
    protect. Unlike :class:`LivenessRouting`'s unreachable-machine refusal,
    this condition is TRANSIENT (it clears the moment the Test leg
    finishes), so a caller must raise a plain ``ValueError``, never
    :class:`DispatchRefused` (see that class's own docstring on why it is
    reserved for conditions that cannot change between attempts).

    `tried` mirrors `LivenessRouting.tried`'s shape — every machine
    considered, paired with why it was skipped.
    """

    machine_name: str | None
    rerouted: bool
    tried: tuple[tuple[str, str], ...] = ()


_TEST_RESERVATION_REASON = "reserved for a sole-capability Test leg (#4130)"


def is_test_reservation_refusal_reason(text: str | None) -> bool:
    """Does *text* (a stored `last_reason`/exit message) name THIS gate's
    refusal — every candidate machine reserved for a sole-capability Test
    leg (#4130) — as opposed to any other dispatch failure?

    Marker-based (:data:`_TEST_RESERVATION_REASON`, which the ``ValueError``
    :func:`route_work_by_test_reservation`'s caller raises embeds verbatim
    for every machine it tried), same "recognise this refusal by its own
    text" posture as `coord.dispatch_liveness.is_credential_probe_refusal_
    reason` and `coord.github_ops.is_throttle_skip_reason`.

    This condition is TRANSIENT and entirely self-clearing (the reservation
    lifts the instant the Test leg it protects finishes) — `coord.
    drive_queue` uses this to route a dispatch that failed for exactly this
    reason to a park that spends none of the row's attempt budget, instead
    of the generic "no assignment was ever created for this run" accounting
    every other dispatch-layer failure gets (#4353). A row that retried a
    reservation this narrow with its ordinary 2-attempt budget would
    exhaust it inside the few minutes any one Test leg takes to finish and
    land in `NEEDS OPERATOR` for a condition no human action can speed up.
    """
    if not text:
        return False
    return _TEST_RESERVATION_REASON in text


def route_work_by_test_reservation(
    *,
    proposed_machine_name: str,
    repo_name: str,
    machines: list[Machine],
    board: "Board | None",
    files_likely: "list[str] | None" = None,
    capability_rules: "list[SmokeRule] | None" = None,
    now: "datetime | None" = None,
) -> TestReservationRouting | None:
    """Reroute a `type="work"` dispatch away from a sole-capability Test
    host while it is reserved (#4130), onto any other repo-capable,
    unpaused, unreserved machine.

    Returns `None` — "nothing for the caller to do, proceed unchanged" —
    when *board* is `None` (opt-in, same shape as *status_fetcher* on
    :func:`route_work_by_liveness`), `proposed_machine_name` isn't in
    *machines*, or it is not currently reserved
    (:func:`machine_reserved_for_test`). Returns a routing with
    `machine_name=None` — a hard refusal, never "proceed with the original
    pick" — only when the proposed machine is reserved AND every fallback
    is too (or none exists at all).

    Candidate filter mirrors `route_work_by_liveness`'s own fallback search
    (:func:`repo_capable_unpaused_candidates`) plus this gate's own
    reservation check — a fallback that is ITSELF reserved protects
    nothing.

    *files_likely* / *capability_rules* apply the SAME coverage floor
    `route_work_by_liveness`/`route_work_by_credential` apply (review round
    1): this gate runs AFTER `route_work_by_capability` has already picked
    `proposed_machine_name` for the capabilities the diff actually needs —
    on a fleet where macmini is the sole `macos` holder, a capability-blind
    fallback search here would reroute a `macos`-requiring Work diff onto
    a `linux`-only box the moment macmini is reserved for its own Test leg,
    reopening the UNCONFIRMED-verdict hole (#2217/#2464) the two sibling
    gates' own floors exist to prevent. A fallback is eligible only if it
    covers at least as many of the matched capabilities as the proposed
    machine does; passing neither argument (the default) keeps the floor
    off for callers with no diff to match.

    *now* is forwarded to `paused_set` untouched, same contract as every
    other routing function in this module.
    """
    if board is None:
        return None

    proposed = next((m for m in machines if m.name == proposed_machine_name), None)
    if proposed is None:
        return None
    if not machine_reserved_for_test(proposed, machines, board):
        return None

    from coord.machine_pause import paused_set  # noqa: PLC0415

    tried: list[tuple[str, str]] = [(proposed_machine_name, _TEST_RESERVATION_REASON)]

    required: tuple[str, ...] = ()
    if capability_rules:
        from coord.smoke import match_rules  # noqa: PLC0415

        required = tuple(match_rules(list(files_likely or []), capability_rules))

    def _coverage(m: Machine) -> int:
        return sum(1 for cap in required if cap in m.capabilities)

    paused = paused_set(machines, now=now)
    fallbacks = repo_capable_unpaused_candidates(
        repo_name, machines, paused, exclude=proposed_machine_name,
    )

    if required:
        floor = _coverage(proposed)
        eligible = [m for m in fallbacks if _coverage(m) >= floor]
        # Stable sort: better coverage first, `machines` declaration order
        # preserved within a tier — same determinism rule as
        # `route_work_by_capability`'s tie-break, never dict/set order.
        eligible.sort(key=_coverage, reverse=True)
    else:
        eligible = fallbacks

    skipped: list[tuple[str, str]] = []
    for m in eligible:
        if machine_reserved_for_test(m, machines, board):
            tried.append((m.name, _TEST_RESERVATION_REASON))
            continue
        return TestReservationRouting(machine_name=m.name, rerouted=True, tried=tuple(tried))

    if required:
        for m in fallbacks:
            if _coverage(m) < floor:
                missing = ", ".join(c for c in required if c not in m.capabilities)
                skipped.append(
                    (m.name, f"capability shortfall (does not cover: {missing})")
                )
    tried.extend(skipped)
    return TestReservationRouting(machine_name=None, rerouted=False, tried=tuple(tried))


@dataclass(frozen=True)
class CredentialRouting:
    """Outcome of routing a `type="work"` dispatch around a machine whose
    live credential/health probe refuses it (#4004).

    `route_work_by_liveness` above reroutes around an unreachable machine;
    this is its sibling for the OTHER live probe `dispatch()`'s STRUCTURAL
    DISPATCH-LIVENESS GATE already runs on the final, single chosen
    machine — `coord.network.claude_credential_reachable` via
    *credential_fetcher*. Before this, a probe refusal on the proposed
    machine was terminal: `check_dispatch_liveness` raised `DispatchRefused`
    with no attempt to try a DIFFERENT machine first, even when one was
    sitting idle and routable (quadraui#2361, 2026-11-14 — precision's
    `/health` was intermittently slow enough to read as a dead credential,
    and nothing downstream of that single probe ever tried a fallback).

    Same opt-in shape as `LivenessRouting`: a caller that hasn't wired a
    *credential_fetcher* in gets `None` back and `proposal.machine_name` is
    left untouched. `machine_name` is `None` when the proposed machine AND
    every eligible fallback fail the probe — the caller must NOT treat that
    as "proceed with the original pick"; it falls through to the ordinary
    `check_dispatch_liveness` gate below, which refuses with the real
    predicate and reason (and whose reason `coord.drive_queue` now reads as
    a RE-EVALUABLE block, not a permanent #1844 one — see
    `coord.dispatch_liveness.CREDENTIAL_PROBE_REFUSAL_MARKER`).

    `rerouted` is True when `machine_name` differs from what was proposed.
    `tried` names every machine considered, in order, paired with why it
    was skipped — same shape as `LivenessRouting.tried`.
    """

    machine_name: str | None
    rerouted: bool
    tried: tuple[tuple[str, str], ...] = ()


def route_work_by_credential(
    *,
    proposed_machine_name: str,
    repo_name: str,
    machines: list[Machine],
    files_likely: "list[str] | None" = None,
    capability_rules: "list[SmokeRule] | None" = None,
    credential_fetcher=None,
    now: "datetime | None" = None,
) -> CredentialRouting | None:
    """Reroute a `type="work"` dispatch away from `proposed_machine_name`
    when it fails a LIVE credential/health probe, onto any other
    repo-capable, unpaused machine that passes one (#4004).

    Mirrors `route_work_by_liveness` exactly, with *credential_fetcher*
    (`(machine: Machine) -> bool`, same contract as
    `coord.network.claude_credential_reachable`) standing in for
    *status_fetcher*/`probe_reachable`. Returns `None` — "nothing for the
    caller to do" — when *credential_fetcher* is `None` (opted out), when
    `proposed_machine_name` isn't in *machines* at all (`dispatch()`'s own
    "Unknown machine" check is the right place for that), or when the
    proposed machine's probe already passes (nothing to reroute).

    Returns a `CredentialRouting` with `machine_name=None` only when the
    proposed machine AND every fallback all fail the probe — the caller
    must fall through to the ordinary liveness gate in that case, not treat
    it as "proceed unchanged".

    Candidate filter mirrors `route_work_by_liveness`'s own (#3241/#3353
    review): `can_work_on(repo_name)`, a configured `repo_path`, and not in
    the FULL cordon-inclusive `paused_set()`.

    *files_likely* / *capability_rules* apply the SAME coverage floor
    `route_work_by_liveness` applies (review round 1): the credential probe
    itself has nothing to do with `## Files` capabilities, but this
    function is called BEFORE `dispatch()`'s capability/liveness-chosen
    `proposal.machine_name` is handed to the provider-availability and
    preflight gates — a capability-blind fallback here would silently undo
    the capability routing the instant the capability-matched machine also
    failed its credential probe, the same regression
    `route_work_by_liveness`'s own floor exists to prevent. A fallback is
    eligible only if it covers at least as many of the matched capabilities
    as the proposed machine does; passing neither argument (the default)
    keeps the floor off for callers with no diff to match.
    """
    if credential_fetcher is None:
        return None

    from coord.machine_pause import paused_set  # noqa: PLC0415

    proposed = next((m for m in machines if m.name == proposed_machine_name), None)
    if proposed is None:
        return None

    if bool(credential_fetcher(proposed)):
        return None

    tried: list[tuple[str, str]] = [
        (proposed_machine_name, "failed live credential/health probe")
    ]

    required: tuple[str, ...] = ()
    if capability_rules:
        from coord.smoke import match_rules  # noqa: PLC0415

        required = tuple(match_rules(list(files_likely or []), capability_rules))

    def _coverage(m: Machine) -> int:
        return sum(1 for cap in required if cap in m.capabilities)

    paused = paused_set(machines, now=now)
    fallbacks = repo_capable_unpaused_candidates(
        repo_name, machines, paused, exclude=proposed_machine_name,
    )

    skipped: list[tuple[str, str]] = []
    if required:
        floor = _coverage(proposed)
        eligible = [m for m in fallbacks if _coverage(m) >= floor]
        for m in fallbacks:
            if _coverage(m) < floor:
                missing = ", ".join(c for c in required if c not in m.capabilities)
                skipped.append(
                    (m.name, f"capability shortfall (does not cover: {missing})")
                )
        # Stable sort: better coverage first, `machines` declaration order
        # preserved within a tier — same determinism rule as
        # `route_work_by_capability`'s tie-break, never dict/set order.
        eligible.sort(key=_coverage, reverse=True)
    else:
        eligible = fallbacks

    for m in eligible:
        if bool(credential_fetcher(m)):
            return CredentialRouting(
                machine_name=m.name, rerouted=True, tried=tuple(tried),
            )
        tried.append((m.name, "failed live credential/health probe"))

    tried.extend(skipped)
    return CredentialRouting(machine_name=None, rerouted=False, tried=tuple(tried))


def caching_credential_fetcher(fetcher):
    """Wrap a credential/health fetcher so each machine is probed at most
    ONCE per returned callable (#4004 review).

    `dispatch()` asks "is this machine still routable" twice for the same
    machine: once inside `route_work_by_credential`'s own candidate search
    and again for whichever machine the search settles on (the final
    `machine_healthy` check feeding `check_dispatch_liveness`). Probing
    twice is a real second `/health` GET per dispatch, and in the FLAPPING
    case this issue is about — a probe that passes, then fails, within the
    same dispatch — the two calls can disagree: the routing search sees a
    pass and declines to reroute, then the second call sees a fail and
    refuses outright, skipping the fallback search entirely even though a
    healthy candidate was available.

    Mirrors `caching_status_fetcher` exactly (same per-call, per-machine
    cache; same "construct a fresh one per dispatch, never module-global"
    rule — liveness is the thing being measured). `dispatch()` wraps
    *credential_fetcher* in one of these once, before calling
    `route_work_by_credential`, so every later read of the same machine
    within that one dispatch reuses the first answer instead of probing
    again.
    """
    cache: dict[str, bool] = {}

    def _cached(machine):
        key = machine.name
        if key not in cache:
            cache[key] = bool(fetcher(machine))
        return cache[key]

    return _cached


@dataclass(frozen=True)
class LivenessReroute:
    """One proposal moved off an unreachable machine by
    :func:`apply_liveness_reroute` — `proposal_id` is the
    `Proposal.id` that moved, `from_machine` the machine originally
    proposed, `to_machine` where it will actually be dispatched.

    Exists so the shared batch helper can stay output-agnostic: `coord
    approve` renders these as `click.echo` lines on stderr, the dashboard's
    `POST /api/approve` folds them into its JSON results array, and neither
    has to re-derive "did this move, and from where".
    """

    proposal_id: int
    from_machine: str
    to_machine: str


def caching_status_fetcher(fetcher=None):
    """Wrap a status fetcher so each machine is probed at most ONCE for the
    lifetime of the returned callable (#3353 review).

    A single `coord approve` / `POST /api/approve` batch asks "is this
    machine up" twice for every `type="work"` proposal — once in the
    caller's own preview reroute (:func:`apply_liveness_reroute`, which has
    to run early so the freshness pre-check and the operator-facing echo
    are keyed to the machine the work actually lands on) and again inside
    :func:`dispatch` a moment later. That is a real second `GET /status`
    per dispatch, and with N proposals aimed at the same machine it is
    2N probes for one answer.

    Wrapping the fetcher here collapses them to one probe per machine per
    batch. It also closes the small TOCTOU window between the two: the
    preview reroute and `dispatch()`'s own gate now see the SAME verdict,
    so they cannot disagree about where the work should go and silently
    re-route it a second time.

    Deliberately scoped to one batch, not module-global: liveness is the
    thing being measured, and a process-lifetime cache would make a
    long-running daemon act on a stale up/down reading. Callers construct a
    fresh one per invocation.

    *fetcher* defaults to :func:`coord.network.fetch_status`. Results are
    cached by `machine.name`; the wrapper accepts and forwards the same
    optional `timeout` keyword :func:`coord.network.probe_reachable` may
    pass, but a differing `timeout` does NOT bust the cache (within one
    batch every caller uses the default).
    """
    from coord.network import fetch_status as _fs  # noqa: PLC0415

    fetch = fetcher or _fs
    cache: dict[str, object] = {}

    def _cached(machine, **kwargs):
        key = machine.name
        if key not in cache:
            cache[key] = fetch(machine, **kwargs)
        return cache[key]

    return _cached


def apply_liveness_reroute(
    proposals: "list[Proposal]",
    *,
    machines: list[Machine],
    capability_rules: "list[SmokeRule] | None" = None,
    status_fetcher=None,
) -> list[LivenessReroute]:
    """Move every `type="work"` proposal in *proposals* off an unreachable
    machine, in place, and report what moved (#3353).

    This is the ONE answer to "before dispatching an approved batch, is each
    proposal's machine actually alive?" (#2096, "one question, one answer").
    It exists because that question had grown TWO independent askers:
    `coord.commands.dispatch.approve` (`coord approve`) and
    `coord.dashboard.server`'s `POST /api/approve` — the `coord web` phone
    dashboard, which dispatches the SAME `load_proposals()` set through the
    SAME :func:`dispatch` chokepoint. When only the first learned to check
    liveness, the phone dashboard kept POSTing straight at dead boxes, the
    exact failure (#3349, coord-tui#79 on 2026-09-15) #3353 exists to fix.

    Must be called BEFORE any per-proposal state keyed on
    `proposal.machine_name` is computed (the freshness pre-check, `coord
    approve`'s `dispatched_this_batch` #2804 collision guard, the
    operator-facing echo), for the same reason the #3241 capability reroute
    runs there: otherwise all of it describes a machine the work never
    reaches. :func:`dispatch` re-runs :func:`route_work_by_liveness`
    internally — that call stays, since `dispatch()` has callers that never
    come through here — and becomes a same-machine no-op once this has run.

    Proposals whose every capable machine is unreachable are left
    **untouched**: `dispatch()` raises the descriptive
    "every candidate unreachable" `ValueError` for those, and both callers
    already have an error path that reports and skips a failed dispatch.
    Duplicating that refusal here would give two different messages for one
    condition.

    *status_fetcher* is the opt-in, forwarded verbatim to
    :func:`route_work_by_liveness`: `None` (the default) means every
    proposal is left exactly as proposed and this returns `[]`. Pass it
    through :func:`caching_status_fetcher` and hand the SAME wrapper to
    `dispatch()` to avoid probing each machine twice per batch.

    *capability_rules* (`config.smoke_tests.capability_rules`) is forwarded
    alongside each proposal's own `files_likely` so the reroute stays
    capability-aware (#3353 review round 3) — BOTH callers run their #3241
    capability reroute immediately before this one, so without it this loop
    would undo that decision for exactly the diffs that most need it. See
    :func:`route_work_by_liveness`'s docstring.
    """
    if status_fetcher is None:
        return []

    moved: list[LivenessReroute] = []
    for p in proposals:
        if p.type != "work":
            continue
        routing = route_work_by_liveness(
            proposed_machine_name=p.machine_name,
            repo_name=p.repo_name,
            machines=machines,
            files_likely=p.files_likely,
            capability_rules=capability_rules,
            status_fetcher=status_fetcher,
        )
        if routing is None or routing.machine_name is None or not routing.rerouted:
            continue
        moved.append(
            LivenessReroute(
                proposal_id=p.id,
                from_machine=p.machine_name,
                to_machine=routing.machine_name,
            )
        )
        p.machine_name = routing.machine_name
    return moved


@dataclass
class FixMachineSelection:
    """Outcome of picking a machine for a same-branch fix dispatch (#3208).

    Same-branch fix dispatch (``coord fix``) used to aim unconditionally at
    the ORIGINAL worker's machine and, when that machine was merely asleep
    or powered off, surface nothing but a bare ``dispatch failed: timed
    out`` — no machine name, no hint that reachability was even the
    problem, no way to redirect. This is the ONE place that answers "which
    machine should a same-branch fix run on" for both doors onto ``coord
    fix`` — the failed-test/CI/acceptance/UAT door
    (``coord.commands.plan_followup._dispatch_followup``) and the
    request-changes-review door (``coord.auto_loop._dispatch_fix``) — so
    the two can never again drift into disagreeing answers for the same
    question (#2096, "one question, one answer").

    ``machine`` is the chosen target, or ``None`` if nothing capable is
    reachable right now. ``tried`` lists every candidate actually
    considered, in the order tried, paired with why it was skipped
    (unreachable — with the classified network reason — not capable, or
    paused) so a refusal can name names instead of leaving the operator to
    guess which piece of infrastructure is at fault.

    ``uncovered_failing_capabilities`` (#4147) names every capability from
    *failing_capability_sets* that ``machine`` still does NOT declare — e.g.
    ``("macos",)`` when the fleet simply has no other macOS-capable box to
    route to and the chosen machine is dell64 (Linux/WSL) by elimination.
    Empty whenever no *failing_capability_sets* were passed (every caller
    that predates #4147) or ``machine`` happens to cover every one of them.
    A non-empty tuple is the caller's signal to tell the fix worker, in its
    briefing, which of the ORIGINAL Test-stage failures it is dispatched on
    this host cannot even be reproduced here — see
    ``fix_machine_capability_note``.
    """

    machine: Machine | None
    tried: list[tuple[str, str]]
    uncovered_failing_capabilities: tuple[str, ...] = ()


def fix_machine_capability_note(machine_name: str, uncovered: "tuple[str, ...]") -> str:
    """One appended same-branch-fix-briefing block (#4147) naming the
    capabilities *machine_name* cannot verify, mirroring
    ``CapabilityRouting.briefing_note`` above but for the FIX-dispatch door
    rather than the original work dispatch — same directive shape: a
    worker must not self-record a verdict for a stage it could never
    actually run here, and must instead re-run it on capable hardware
    (``coord smoke run-leg``) before reporting it as done.
    """
    caps = ", ".join(uncovered)
    return (
        "\n\n## Capabilities this host cannot verify (#4147)\n\n"
        f"This machine ({machine_name}) does not declare: {caps}. The Test "
        "stage's failure(s) for that capability set were observed on "
        "whatever machine actually ran it — this host cannot reproduce or "
        "re-verify them locally. Before finishing: re-run that capability "
        "set remotely and wait for its verdict — "
        f"`coord smoke run-leg --repo <repo> --branch <branch> --capability "
        f"{uncovered[0] if uncovered else '<capability>'} --wait` (see "
        "`coord smoke run-leg --help`). Report `UNVERIFIED: "
        f"{caps}` in your final message instead of treating those stages "
        "as done — a verdict you could not personally reproduce is not a "
        "confirmed one."
    )


def fix_leg_should_run_as_workflow(work_mode: str | None) -> bool:
    """Whether a review-triggered fix round for *work* should run through
    the #4234 in-leg implement/review/fix orchestrator instead of a plain
    single ``claude -p`` session (#4220 part 3).

    *work_mode* is the ORIGINAL work leg's own recorded ``Assignment.mode``
    (``coord.models.derive_leg_mode``, #4233) — i.e. what that leg actually
    ran, not whatever opt-in label the issue carries. This is deliberately
    NOT re-derived from ``coord.agent.is_workflow_leg``/the issue's labels:
    a fix round has no proposal of its own to carry a label on, and #3681's
    whole label-opt-in gap (dispatched intending to run as a workflow,
    then silently falling back) is exactly why #4233 replaced it with the
    observed-phases signal in the first place — reopening that gap here by
    reading the label again would just move the bug, not fix it.

    True only for :data:`coord.models.MODE_WORKFLOW` — the leg recorded at
    least one actual review turn. :data:`coord.models.MODE_WORKFLOW_
    DEGRADED` (the leg was dispatched intending to run as a workflow but a
    phase dispatch fell back before ever reaching a review turn) and
    :data:`coord.models.MODE_SINGLE`/``None`` (every ordinary leg, and
    every row predating the ``mode`` column) all keep today's plain
    single-session fix — a leg that itself never completed one workflow
    turn has nothing to show the orchestrator would behave differently for
    its own fix round.

    #4174: a workflow-mode issue's fix round ran as a plain single session
    because nothing asked this question at all — this is that question.
    Lives in ``coord.dispatch`` (rather than, say, ``coord.auto_loop``
    itself) because this module already owns same-branch-fix dispatch
    policy shared by both doors onto it (see ``FixMachineSelection``'s
    docstring) — only the request-changes-review door
    (``coord.auto_loop._dispatch_fix``) calls it today; the failed-test/
    CI/acceptance door (``coord.commands.plan_followup._dispatch_
    followup``) is a separate call site this issue does not wire.
    """
    return work_mode == MODE_WORKFLOW


def select_fix_machine(
    *,
    original_machine_name: str,
    repo_name: str,
    machines: list[Machine],
    override_machine_name: str | None = None,
    status_fetcher=None,
    failing_capability_sets: "Iterable[Iterable[str]]" = (),
) -> FixMachineSelection:
    """Pick a machine for a same-branch fix dispatch (#3208).

    Prefers *original_machine_name* — the branch is already checked out
    there — but skips it, and falls through to any other machine configured
    for *repo_name* (in ``machines`` order), the moment it fails a LIVE
    reachability probe, not just a config-capability check. Before this, an
    original machine that was merely asleep/offline stalled the whole
    dispatch instead of routing around it, even though the branch lives on
    the remote and a fresh worktree can be built anywhere (#3208).

    *failing_capability_sets* (#4147) is one tuple of capability names per
    FAILING Test leg this fix is responding to — e.g. ``[("macos",)]`` for
    a fan-out where only the macOS partition is red, or ``[("gtk",
    "windows")]`` for a combined leg. Empty (the default — every caller
    that predates #4147) preserves the exact pre-#4147 ordering: original
    machine first, then every other configured machine, with no capability
    scoring at all. When non-empty, candidates are scored by how many of
    these leg capability sets they FULLY cover (`Machine.
    covers_capabilities`) — a machine covering MORE failing legs is tried
    before one covering fewer, so a cross-backend fix (#2876: macos failing
    alongside a passing gtk+windows leg) routes to the macOS-capable
    machine instead of staying wherever the original work leg happened to
    land. *original_machine_name* is still tried FIRST among the
    best-covering tier (its build cache is warm, and nothing is gained by
    moving it when it already covers the failing legs just as well as any
    other candidate) — "prefer the original machine only when it already
    has the failing capability" (#4147's own wording). When no candidate
    covers every failing leg, the one covering the MOST is tried first; the
    returned ``uncovered_failing_capabilities`` names what it still can't
    verify, for the caller's briefing.

    *override_machine_name* — from ``coord fix --machine`` — restricts the
    candidate list to exactly that machine: the caller is asserting where
    to send it, so no further fallback (and no capability reordering) is
    attempted. An unreachable or incapable override still comes back
    through ``.tried``, named, rather than silently falling through to
    somewhere the caller didn't ask for.

    *status_fetcher* defaults to :func:`coord.network.fetch_status` — the
    same liveness probe ``coord status`` already uses — and is injectable
    so tests never make a real network call.

    #3599: this used to resolve cordons via `follow_on_paused_set()` — the
    #2240 theory that "a fix leg is the tail of already-running work, not
    new work, so a release cordon must not filter its host out." Observed
    2026-10-04: a `request-changes` round can itself spawn another fix leg
    after another review, with no bound on how many times that repeats —
    so "tail of already-running work" is not actually a terminal fact about
    a fix leg, and the bypass kept re-busying a cordoned host every time the
    drive produced another leg, which is precisely what stops it from ever
    draining to the quiescent state `coord release propagate` is waiting
    for. The FULL `paused_set()` (cordon-inclusive) is used here now, same
    as new-work routing: a cordoned original machine is skipped like any
    other paused one, falling through to another configured machine (the
    branch lives on the remote, so any capable machine can take over) or
    reporting none reachable — the drive-queue entry waits rather than
    perpetually feeding the host the cordon is trying to drain. The
    #2741/#3336 deferral-pressure stall floor is what now bounds how long a
    wholly-cordoned fleet can hold a fix leg waiting, not a per-dispatch
    bypass.
    """
    from coord.machine_pause import cordons, describe_pause_state, paused_set
    from coord.network import fetch_status as _fetch_status
    from coord.network import probe_reachable

    fetch = status_fetcher or _fetch_status
    paused = paused_set(machines)
    # #4414: `paused` merges explicit `coord pause` state, quiet hours and
    # active release cordons into one set (see `paused_set()`'s own
    # docstring) — fine for the ROUTING decision, but reporting every member
    # as "paused via `coord pause`" misdirects an operator debugging a
    # refusal straight at `coord unpause`, which does nothing for a cordon
    # or a quiet-hours window. `describe_pause_state()` is the same
    # daemon-aware lookup `coord status`, `coord release` and the `coord
    # dispatch` CLI refusal already use to answer "why is this one actually
    # blocked" — called here rather than re-deriving any of its branches.
    active_cordons = cordons()
    failing_sets = [tuple(caps) for caps in failing_capability_sets if tuple(caps)]

    def _capable(m: Machine) -> bool:
        return m.can_work_on(repo_name) and m.repo_path(repo_name) is not None

    def _coverage(m: Machine) -> int:
        return sum(1 for caps in failing_sets if m.covers_capabilities(caps))

    tried: list[tuple[str, str]] = []

    if override_machine_name is not None:
        m = next((mm for mm in machines if mm.name == override_machine_name), None)
        if m is None:
            tried.append((override_machine_name, "not configured in coordinator.yml"))
            return FixMachineSelection(None, tried)
        candidates = [m]
    else:
        original = next(
            (m for m in machines if m.name == original_machine_name), None
        )
        if original is None:
            tried.append((original_machine_name, "not configured in coordinator.yml"))

        if failing_sets:
            # #4147: order by capability coverage first, reachability
            # second — the reachability probe loop below is unchanged,
            # this only decides WHICH ORDER it tries candidates in. Compared
            # by NAME throughout (never object identity/equality) so two
            # machines with coincidentally identical config fields are
            # never conflated.
            best_score = max((_coverage(m) for m in machines), default=0)
            best_tier_names = {m.name for m in machines if _coverage(m) == best_score}
            original_covers_best = (
                original is not None and original.name in best_tier_names
            )
            if original_covers_best:
                # Original already covers the failing legs as well as any
                # other candidate — keep it first (same as the capability-
                # blind branch below), then the rest of the best-covering
                # tier, then everyone else.
                head = [original] + [
                    m for m in machines
                    if m.name in best_tier_names and m.name != original.name
                ]
            else:
                head = [m for m in machines if m.name in best_tier_names]
                if original is not None:
                    head = head + [original]
            head_names = {m.name for m in head}
            candidates = head + [m for m in machines if m.name not in head_names]
        else:
            candidates = ([original] if original is not None else []) + [
                m for m in machines if m.name != original_machine_name
            ]

    for m in candidates:
        if m.name in paused:
            state = describe_pause_state(m, paused, cordons=active_cordons)
            if state is not None and state.kind == "cordon":
                reason = state.detail
            elif state is not None and state.kind == "quiet":
                reason = f"in quiet hours {state.detail}"
            else:
                reason = "paused via `coord pause`"
            tried.append((m.name, reason))
            continue
        if not _capable(m):
            tried.append((m.name, f"cannot work on repo {repo_name!r}"))
            continue
        # #3353: routed through the shared `coord.network.probe_reachable`
        # seam (rather than calling `fetch` directly) so this and
        # `coord.conflict_fix.select_conflict_fix_machine` answer "is this
        # machine up" identically — see that function's docstring.
        reachable, reason = probe_reachable(m, status_fetcher=fetch)
        if reachable:
            uncovered = tuple(sorted({
                cap for caps in failing_sets for cap in caps
                if cap not in m.capabilities
            }))
            if uncovered:
                _log.warning(
                    "select_fix_machine: chose %r for repo %r but it does "
                    "not cover every failing capability set %r — uncovered: "
                    "%s (#4147, no fully-covering reachable machine was "
                    "available; recorded on FixMachineSelection.uncovered_"
                    "failing_capabilities rather than silently dropped)",
                    m.name, repo_name, failing_sets, ", ".join(uncovered),
                )
            return FixMachineSelection(m, tried, uncovered_failing_capabilities=uncovered)
        tried.append((m.name, reason or "unreachable"))

    return FixMachineSelection(None, tried)


def describe_fix_machine_failure(
    original_machine_name: str,
    selection: FixMachineSelection,
    *,
    override_machine_name: str | None = None,
) -> str:
    """Render :class:`FixMachineSelection`'s ``tried`` list into one
    actionable line (#3208) — names every machine actually considered and
    why, instead of a bare ``dispatch failed: timed out``.
    """
    if not selection.tried:
        return (
            "no machine is configured to work on this repo (original "
            f"worker machine was {original_machine_name!r})"
        )
    detail = "; ".join(f"{name} ({why})" for name, why in selection.tried)
    if override_machine_name is not None:
        return f"--machine {override_machine_name!r} refused: {detail}"
    return (
        f"original machine {original_machine_name!r} and every capable "
        f"fallback are unusable right now: {detail}. Redirect with `coord "
        "fix ... --machine <name>` once `coord status` shows one up."
    )


def compute_do_not_touch(
    proposal: Proposal,
    peers: Iterable[Proposal],
    in_flight: Iterable[dict] = (),
) -> list[tuple[str, str]]:
    """Compute (file, reason) pairs for other work touching `proposal.repo_name`.

    `peers` are other proposals being dispatched in the same batch.
    `in_flight` are records loaded from ~/.coord/dispatched.json (each with
    keys: machine_name, repo_name, files_likely).
    """
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(machine_name: str, files: Iterable[str]) -> None:
        for f in files:
            key = (machine_name, f)
            if key in seen:
                continue
            seen.add(key)
            pairs.append((f, f"{machine_name} is working there"))

    for peer in peers:
        if peer is proposal:
            continue
        if peer.repo_name != proposal.repo_name:
            continue
        _add(peer.machine_name, peer.files_likely)

    for record in in_flight:
        if record.get("repo_name") != proposal.repo_name:
            continue
        if record.get("machine_name") == proposal.machine_name:
            continue
        _add(record.get("machine_name", "?"), record.get("files_likely", []))

    return pairs


def post_briefing(
    proposal: Proposal,
    config: Config,
    *,
    assignment_id: str = "pending",
    do_not_touch: Iterable[tuple[str, str]] = (),
) -> None:
    """Post the assignment briefing as a GitHub issue comment."""
    repo = config.repo(proposal.repo_name)
    if repo is None:
        raise ValueError(f"Unknown repo: {proposal.repo_name!r}")

    # #4008: an issue's own `## Files` can name a coordinator-owned doc
    # (CLAUDE.md, or anything `coordinator_only_files` adds) — editing it is
    # ALWAYS a mandatory request-changes at review (coord.review's
    # COORDINATOR-OWNED DOC EDITED gate), regardless of anything else in the
    # diff. Listing it under "files to edit" here would hand the worker a
    # briefing that is guaranteed to merge partial after a wasted fix round.
    #
    # `proposal.files_likely` is only ever populated by the `brain.py`
    # planner route (`coord plan`/`approve`/`coord dispatch`) — a
    # drive-queue dispatch (`coord assign`, `coord milestone dispatch`, the
    # board daemon's drive tick) builds its `Proposal` with no
    # `files_likely` at all, so stripping a match out of that empty list
    # would never surface anything. Rather than depend on `files_likely`
    # being populated, always surface every coordinator-owned doc path
    # under "do not touch", unconditionally — this mirrors `dispatch` itself,
    # which already puts the exact same `coordinator_owned_docs(repo)` list
    # into the wire payload's `files_forbidden` unconditionally (not gated
    # on `proposal.type`, since `coord.review`'s gate never inverts by
    # assignment type either), so the briefing is never less informative
    # than what the worker's sandbox already enforces. `coordinator_doc_
    # overlap` (the same predicate coord.review's gate uses) still strips a
    # match out of `files_likely` when that list happens to be populated,
    # so the doc never appears under both headings at once.
    files_likely = list(proposal.files_likely)
    coordinator_doc_paths = coordinator_owned_docs(repo)
    touched_docs = coordinator_doc_overlap(files_likely, coordinator_doc_paths)
    if touched_docs:
        files_likely = [
            f for f in files_likely
            if not any(path_is_sealed_entry(f, doc) for doc in touched_docs)
        ]
    do_not_touch = [
        *do_not_touch,
        *(
            (doc, "coordinator-owned doc — only the coordinator writes docs (#2966)")
            for doc in coordinator_doc_paths
        ),
    ]

    body = format_briefing(
        assignment_id=assignment_id,
        machine_name=proposal.machine_name,
        repo_name=proposal.repo_name,
        issue_number=proposal.issue_number,
        briefing=proposal.briefing,
        files_likely=files_likely,
        do_not_touch=do_not_touch,
    )
    github_ops.post_issue_comment(repo.github, proposal.issue_number, body)

    # Auto-tag the issue with pipeline_tracked_labels so the TUI's Pipeline
    # panel picks it up on the next `gh search issues` poll.  Without this,
    # manually filed issues stay invisible until the user remembers to
    # label them (we hit this filing quadraui#263).  Best-effort — never
    # fail the briefing post on a labeling error.
    tracked = config.pipeline.tracked_labels()
    if tracked:
        try:
            github_ops.add_issue_labels(repo.github, proposal.issue_number, tracked)
        except (RuntimeError, OSError):
            pass


def post_completion(
    *,
    assignment_id: str,
    machine_name: str,
    repo_github: str,
    repo_name: str,
    issue_number: int,
    exit_code: int,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    summary: str = "",
) -> None:
    body = format_completion(
        assignment_id=assignment_id,
        machine_name=machine_name,
        repo_name=repo_name,
        issue_number=issue_number,
        exit_code=exit_code,
        duration_seconds=duration_seconds,
        log_path=log_path,
        summary=summary,
    )
    github_ops.post_issue_comment(repo_github, issue_number, body)


def post_failure(
    *,
    assignment_id: str,
    machine_name: str,
    repo_github: str,
    repo_name: str,
    issue_number: int,
    exit_code: int | None,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    error: str = "",
) -> None:
    body = format_failure(
        assignment_id=assignment_id,
        machine_name=machine_name,
        repo_name=repo_name,
        issue_number=issue_number,
        exit_code=exit_code,
        duration_seconds=duration_seconds,
        log_path=log_path,
        error=error,
    )
    github_ops.post_issue_comment(repo_github, issue_number, body)


def post_advisory(
    *,
    assignment_id: str,
    machine_name: str,
    repo_github: str,
    repo_name: str,
    issue_number: int,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    reason: str = "",
) -> None:
    body = format_advisory(
        assignment_id=assignment_id,
        machine_name=machine_name,
        repo_name=repo_name,
        issue_number=issue_number,
        duration_seconds=duration_seconds,
        log_path=log_path,
        reason=reason,
    )
    github_ops.post_issue_comment(repo_github, issue_number, body)


def post_refused_policy(
    *,
    assignment_id: str,
    machine_name: str,
    repo_github: str,
    repo_name: str,
    issue_number: int,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    reason: str = "",
) -> None:
    body = format_refused_policy(
        assignment_id=assignment_id,
        machine_name=machine_name,
        repo_name=repo_name,
        issue_number=issue_number,
        duration_seconds=duration_seconds,
        log_path=log_path,
        reason=reason,
    )
    github_ops.post_issue_comment(repo_github, issue_number, body)


def post_refused_premise(
    *,
    assignment_id: str,
    machine_name: str,
    repo_github: str,
    repo_name: str,
    issue_number: int,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    reason: str = "",
) -> None:
    """#3164: sibling of `post_refused_policy` for a premise refusal."""
    body = format_refused_premise(
        assignment_id=assignment_id,
        machine_name=machine_name,
        repo_name=repo_name,
        issue_number=issue_number,
        duration_seconds=duration_seconds,
        log_path=log_path,
        reason=reason,
    )
    github_ops.post_issue_comment(repo_github, issue_number, body)


def post_needs_decomposition(
    *,
    assignment_id: str,
    machine_name: str,
    repo_github: str,
    repo_name: str,
    issue_number: int,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    reason: str = "",
) -> None:
    """#3931: sibling of `post_refused_premise` for a needs-decomposition
    outcome — posts the worker's proposed split to the issue.
    """
    body = format_needs_decomposition(
        assignment_id=assignment_id,
        machine_name=machine_name,
        repo_name=repo_name,
        issue_number=issue_number,
        duration_seconds=duration_seconds,
        log_path=log_path,
        reason=reason,
    )
    github_ops.post_issue_comment(repo_github, issue_number, body)


# ── Native tranche rows: parallel child dispatch + result contract ─────────
# (#4129 Phase 1, this slice #4200)
#
# `coord.models.TrancheRow`/`TrancheChild` (#4199) only persist the row
# shape — nothing reads one yet. This section is the first reader: given a
# saved row, fan its pending children out in parallel, each branched off
# the row's single shared `base_sha` rather than whatever the repo's
# default branch happens to be at dispatch time, with NO per-child PR or
# review. A child is dispatched via the same `dispatch()`/`/assign` POST
# every other `type="work"` leg uses, but its response is never passed to
# `coord.state.record_dispatched` — it never becomes a board `Assignment`,
# which is what keeps it invisible to auto_loop/review/merge_queue (no
# per-child PR or review "by construction": nothing board-driven ever
# looks at it). Collecting each child's completion and deciding what the
# ROW does next (merge, integrate, re-dispatch) is the sibling slices'
# job (#4201/#4202) — this module only defines the wire contract and does
# the fan-out.


def tranche_child_branch_name(row: "TrancheRow", child: "TrancheChild") -> str:
    """The deterministic per-child branch name a tranche child's worker
    checks out (#4200).

    Derived from `row.id` (stable once the row is saved) and the child's
    own issue number — never stored on `TrancheChild` itself, since it is
    always recomputable from the two and storing it would just be a second
    place the two could drift (#2096: one question, one answer).

    Raises ValueError if `row.id` is None — a row must be saved (and so
    carry a stable id) before anything branches off it.
    """
    if row.id is None:
        raise ValueError(
            "tranche_child_branch_name: row.id is None — save the row "
            "(coord.state.save_tranche_row) before dispatching its children"
        )
    return f"tranche-{row.id}-child-{child.issue_number}"


#: Injected into `coord.github_ops.branch_exists_on_remote`/
#: `create_remote_branch`/`get_branch_sha`'s call signatures so tests can
#: substitute fakes — the exact same dependency-injection shape
#: `coord.branch_model.ensure_feature_branch_exists` already uses for its
#: own idempotent remote-branch creation.
TrancheBranchExistsFetch = Callable[[str, str], bool]
TrancheBranchCreate = Callable[[str, str, str], bool]
TrancheBranchShaFetch = Callable[[str, str], "str | None"]


def ensure_tranche_child_branch(
    repo_github: str,
    branch: str,
    base_sha: str,
    *,
    exists: TrancheBranchExistsFetch = github_ops.branch_exists_on_remote,
    create: TrancheBranchCreate = github_ops.create_remote_branch,
    get_sha: TrancheBranchShaFetch = github_ops.get_branch_sha,
) -> None:
    """Idempotently create *branch* at *base_sha* on *repo_github* (#4200).

    A no-op when *branch* already exists — safe to call on every dispatch
    attempt (retries, re-ticks) without re-creating the ref.

    *exists* (`branch_exists_on_remote` by default) fails OPEN on any
    infrastructure problem — an unresponsive `gh`, a network glitch, an
    auth hiccup all read back as "already exists". That is fine for the
    idempotent-retry case this guards against, but it means *exists*
    alone cannot prove the branch is actually at *base_sha*: a worker
    that already pushed commits onto a re-dispatched branch, or a reused
    row id after a DB restore colliding with a different base, would
    both read as "exists" with no further check. So after either branch
    of the create-or-skip above, this reads the ref back with *get_sha*
    and REQUIRES it equal *base_sha* byte-for-byte — the one check that
    cannot fail open, since a `None`/mismatched read raises exactly like
    a confirmed wrong sha.

    Raises RuntimeError if *create* reports failure (permissions, a
    transient API error, branch protection), or if the post-create/post-
    exists read of *branch*'s sha is not exactly *base_sha*. A tranche
    child must never be dispatched against an unconfirmed base — fail
    closed rather than trust a probe that cannot itself report failure.
    """
    if not exists(repo_github, branch):
        if not create(repo_github, branch, base_sha):
            raise RuntimeError(
                f"ensure_tranche_child_branch: failed to create {branch!r} at "
                f"{base_sha!r} on {repo_github!r}"
            )
    actual_sha = get_sha(repo_github, branch)
    if actual_sha != base_sha:
        raise RuntimeError(
            f"ensure_tranche_child_branch: {branch!r} on {repo_github!r} is "
            f"at {actual_sha!r}, not the expected base {base_sha!r} — "
            "refusing to dispatch a child against an unconfirmed base"
        )


#: The structured result marker every tranche child's final message must
#: carry (#4200) — the one-line, line-anchored contract
#: `parse_tranche_child_result` validates against, mirroring the
#: `WORK_OUTCOME:`/`SMOKE_TESTS:` marker convention this repo's own worker
#: briefing (see this session's own system prompt) already uses elsewhere.
TRANCHE_CHILD_RESULT_MARKER = "TRANCHE_CHILD_RESULT:"

#: Cap on how much of a dispatch failure's `str(exc)` lands in
#: `child.result["summary"]` — an `httpx` error can carry a full HTTP
#: response body, and this is persisted as JSON on every failed dispatch.
_TRANCHE_DISPATCH_ERROR_MAX_CHARS = 500

#: Appended to a tranche child's briefing (#4200) — tells the worker there
#: is no PR/review for this leg and exactly what to report instead.
TRANCHE_CHILD_RESULT_CONTRACT = f"""

## Tranche child — no PR, no review (#4129/#4200)

This is one of several children dispatched in parallel off the same base
commit, as part of a native tranche row. Do NOT open a pull request and do
NOT wait for a review for this leg — the coordinator merges every child's
branch itself once all of them finish, then runs one Test and one review
set against the merged whole.

Push your branch when you are done (`git push origin HEAD`). Before your
final message, report your result with exactly one line, with a JSON
object after the marker:

{TRANCHE_CHILD_RESULT_MARKER} {{"outcome": "done", "summary": "<one sentence>", "files": ["path/a.py"]}}

Use `"outcome": "failed"` instead if you could not complete the work. A
missing or unparseable marker is treated as failed, never as done.
"""

#: The only values `parse_tranche_child_result` accepts for `"outcome"`.
TRANCHE_CHILD_OUTCOMES = ("done", "failed")

_TRANCHE_CHILD_RESULT_RE = re.compile(
    r"^[ \t>*_`]*TRANCHE_CHILD_RESULT:[ \t]*(\{.*\})[ \t]*$",
    re.MULTILINE,
)


def _unparseable_tranche_child_result(reason: str) -> dict:
    """The one shape every fail-closed exit of
    :func:`parse_tranche_child_result` returns — see that function's
    docstring for why `fail_closed_unparseable` exists as its own field
    rather than overloading `outcome`.
    """
    return {
        "outcome": "failed",
        "summary": f"unparseable {TRANCHE_CHILD_RESULT_MARKER} marker: {reason}",
        "files": [],
        "fail_closed_unparseable": True,
    }


def parse_tranche_child_result(text: str | None) -> dict:
    """Extract and validate a tranche child's self-reported result (#4200).

    Returns a dict shaped ``{"outcome": "done"|"failed", "summary": str,
    "files": list[str], "fail_closed_unparseable": bool}`` — this is
    exactly what :class:`coord.models.TrancheChild`'s ``result`` field
    stores (its own round-trip is already covered by
    ``tests/test_tranche_row_4199.py``). Never raises.

    When *text* carries more than one `TRANCHE_CHILD_RESULT:` marker, the
    LAST one wins — the same "last marker, not first" rule
    `coord.worker_events.parse_work_outcome` uses, so a worker's own
    earlier draft embedded in a thinking block or a quoted example can't
    masquerade as the final word.

    Fails closed (#2096 "a gate must be able to fail", #3931-style
    unparseable handling): a missing marker, invalid JSON, a non-object
    payload, a missing/invalid ``outcome``, a non-string ``summary``, or a
    ``files`` that isn't a list of strings are ALL reported as
    ``outcome="failed"`` with ``fail_closed_unparseable=True`` — an
    unparseable result is never silently treated as success.
    """
    if not text:
        return _unparseable_tranche_child_result("no completion text")

    matches = list(_TRANCHE_CHILD_RESULT_RE.finditer(text))
    if not matches:
        return _unparseable_tranche_child_result(
            f"no {TRANCHE_CHILD_RESULT_MARKER} marker found"
        )

    raw_json = matches[-1].group(1)
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        return _unparseable_tranche_child_result(f"invalid JSON ({exc})")

    if not isinstance(payload, dict):
        return _unparseable_tranche_child_result("marker payload is not a JSON object")

    outcome = payload.get("outcome")
    if outcome not in TRANCHE_CHILD_OUTCOMES:
        return _unparseable_tranche_child_result(
            f"outcome {outcome!r} is not one of {TRANCHE_CHILD_OUTCOMES}"
        )

    summary = payload.get("summary", "")
    if not isinstance(summary, str):
        return _unparseable_tranche_child_result("summary is not a string")

    files = payload.get("files", [])
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        return _unparseable_tranche_child_result("files is not a list of strings")

    return {
        "outcome": outcome,
        "summary": summary,
        "files": files,
        "fail_closed_unparseable": False,
    }


def build_tranche_child_proposal(
    row: "TrancheRow",
    child: "TrancheChild",
    machine_name: str,
) -> Proposal:
    """Build the :class:`Proposal` for one tranche child (#4200).

    `target_branch` pins the worker to :func:`tranche_child_branch_name`
    (which `ensure_tranche_child_branch` must already have created at
    `row.base_sha` — this function does not create it). `type="work"`
    reuses every bit of the existing worktree/routing plumbing
    `dispatch()` already has for a normal work leg; what keeps this child
    OUT of the normal Work → Test → Review → Merge pipeline is that the
    caller never records the resulting agent assignment on the board (see
    this section's module-level comment) — nothing about the `Proposal`
    itself needs to differ for that.
    """
    briefing = (
        child.title or f"Tranche child of {row.repo_name}#{row.issue_number}"
    ) + TRANCHE_CHILD_RESULT_CONTRACT
    return Proposal(
        id=row.id or 0,
        machine_name=machine_name,
        repo_name=child.repo_name,
        issue_number=child.issue_number,
        issue_title=child.title,
        rationale=f"tranche row {row.id} child",
        briefing=briefing,
        type="work",
        target_branch=tranche_child_branch_name(row, child),
    )


def dispatch_tranche_row_children(
    row: "TrancheRow",
    config: Config,
    machine_names: Sequence[str],
    *,
    dispatcher: Callable[..., dict] = dispatch,
    branch_exists: TrancheBranchExistsFetch = github_ops.branch_exists_on_remote,
    create_branch: TrancheBranchCreate = github_ops.create_remote_branch,
    branch_sha: TrancheBranchShaFetch = github_ops.get_branch_sha,
    status_fetcher=None,
    credential_fetcher=None,
    board: "Board | None" = None,
    max_workers: int = 8,
) -> "TrancheRow":
    """Dispatch every `"pending"` child of *row* IN PARALLEL (#4129/#4200),
    each branched off the row's single shared ``base_sha``, with no
    per-child PR or review.

    *machine_names* assigns one machine per child, round-robin if there
    are fewer machines than children — placement itself is a caller
    decision (a sibling queue-tick integration); this function only fans
    the dispatch out once it is told where.

    *status_fetcher* / *credential_fetcher* / *board* are forwarded
    verbatim to the underlying `dispatcher` (`dispatch()` by default) so
    this fan-out keeps the SAME structural liveness-routing, credential-
    health and Test-host reservation gates every other `type="work"`
    dispatch site wires — `None` (the default) performs no probe at all,
    same opt-in shape as `dispatch()` itself. Without these a child can
    land on an unreachable machine or pile onto the sole `macos`/
    `windows` Test host alongside every other child in the same row.

    The fan-out itself runs on a thread pool (true wall-clock parallelism,
    not just "queued one after another") because each `dispatch()` call
    blocks on the agent's synchronous worktree setup
    (`ASSIGN_POST_TIMEOUT_SECS`) — serial dispatch would make N children
    take N times as long to even START.

    Mutates *row* in place and returns it:
    - a child whose branch-create/confirm, dispatch POST, or whose agent
      response itself reports failure (no `id`, or `status` already
      `"failed"` — `/assign` returns HTTP 202 even when the agent's own
      worktree setup failed, so a 2xx alone proves nothing) becomes
      `"failed"` (fail closed — never left `"pending"` with no record of
      why), with `child.result` set to a `parse_tranche_child_result`-
      shaped dict describing the dispatch failure
      (`fail_closed_unparseable=False`, since this is a known dispatch
      error, not an unparseable worker report);
    - every other pending child becomes `"dispatched"`, with
      `child.result` set to `{"assignment_id": ..., "machine_name": ...}`
      — the only surviving handle on the agent-assigned id and the
      POST-REROUTE machine (routing above may move `proposal.machine_name`
      away from what was requested), which is what a later poll needs to
      go collect this child's completion text. `apply_tranche_child_result`
      overwrites this dict wholesale once that completion lands.
    `row.state` becomes `"dispatched"` once the fan-out completes,
    regardless of whether every child's own POST succeeded — a partially
    failed fan-out still needs the integration slice (#4201) to see which
    children actually started. Persisting the mutated row is the caller's
    job (`coord.state.save_tranche_row`); this function does no I/O against
    `coord.state` itself.

    Raises ValueError if `row.id` is None, if *row* has no `"pending"`
    children, if *machine_names* is empty, or if the row's repo has no
    `github` slug configured — there is nothing sensible to fan out, or no
    way to confirm a child's base, in any of those cases, so this refuses
    rather than silently no-oping.
    """
    if row.id is None:
        raise ValueError(
            "dispatch_tranche_row_children: row.id is None — save the row "
            "first (coord.state.save_tranche_row)"
        )
    pending = [c for c in row.children if c.state == "pending"]
    if not pending:
        raise ValueError(
            "dispatch_tranche_row_children: row has no pending children to dispatch"
        )
    if not machine_names:
        raise ValueError("dispatch_tranche_row_children: machine_names is empty")

    repo_cfg = config.repo(row.repo_name)
    repo_github = repo_cfg.github if repo_cfg is not None else None
    if not repo_github:
        raise ValueError(
            f"dispatch_tranche_row_children: repo {row.repo_name!r} has no "
            "`github` slug configured — cannot confirm a child's base_sha "
            "pin, so refusing to dispatch against an unverified branch"
        )

    def _dispatch_one(
        indexed_child: tuple[int, "TrancheChild"],
    ) -> tuple["TrancheChild", str, str, dict]:
        from coord.agent import FAILED as AGENT_ASSIGNMENT_FAILED  # noqa: PLC0415

        index, child = indexed_child
        machine_name = machine_names[index % len(machine_names)]
        try:
            branch = tranche_child_branch_name(row, child)
            ensure_tranche_child_branch(
                repo_github, branch, row.base_sha,
                exists=branch_exists, create=create_branch, get_sha=branch_sha,
            )
            proposal = build_tranche_child_proposal(row, child, machine_name)
            response = dispatcher(
                proposal, config,
                status_fetcher=status_fetcher,
                credential_fetcher=credential_fetcher,
                board=board,
            )
            if not isinstance(response, dict) or not response.get("id"):
                raise RuntimeError(
                    f"dispatch response carried no assignment id: {response!r}"
                )
            if response.get("status") == AGENT_ASSIGNMENT_FAILED:
                raise RuntimeError(
                    "agent reported dispatch failure: "
                    f"{response.get('error') or 'unknown error'}"
                )
        except Exception as exc:  # noqa: BLE001 — fail closed, never stuck "pending"
            return child, "failed", str(exc), {}
        return (
            child, "dispatched", "",
            {"assignment_id": response["id"], "machine_name": proposal.machine_name},
        )

    with ThreadPoolExecutor(max_workers=min(max_workers, len(pending))) as pool:
        results = list(pool.map(_dispatch_one, enumerate(pending)))

    for child, state, error, handle in results:
        child.state = state
        if state == "failed":
            child.result = {
                "outcome": "failed",
                "summary": f"dispatch failed: {error[:_TRANCHE_DISPATCH_ERROR_MAX_CHARS]}",
                "files": [],
                "fail_closed_unparseable": False,
            }
        else:
            child.result = handle

    row.state = "dispatched"
    return row


# ── Native tranche rows: LLM integrator fallback (#4129 Phase 1, this slice
# #4201) ─────────────────────────────────────────────────────────────────────
#
# `coord.merge_queue.merge_tranche_children` does the coord-side merge and
# the declared `integration_surfaces` regen itself, with no `claude -p`
# worker, exactly like `coord.conflict_fix.attempt_mechanical_surface_
# resolution` does for an ordinary merge-queue conflict. It only reports
# `needs_integrator=True` (see `TrancheMergeResult`'s docstring) when a real
# conflict touches a path outside every declared surface, or a surface's own
# `regen`/`check` fails — the two shapes no mechanical step can resolve.
# This section is the fallback for exactly that case: dispatch ONE ordinary
# `type="work"` leg (same `/assign` POST every other leg in this module
# uses), briefed with the row's children and the merge's own failure detail,
# to finish the merge by hand and push the result to
# `coord.merge_queue.tranche_integration_branch_name`. Collecting that leg's
# completion is a later slice's job, mirroring `dispatch_tranche_row_children`
# vs. `coord.drive.apply_tranche_child_result` — this only defines the wire
# contract and does the dispatch.


#: The structured result marker a tranche integrator leg's final message
#: must carry (#4201) — mirrors `TRANCHE_CHILD_RESULT_MARKER`'s shape and
#: fail-closed contract, but named distinctly since it answers a different
#: question (did the WHOLE integration finish, not one child).
TRANCHE_INTEGRATOR_RESULT_MARKER = "TRANCHE_INTEGRATOR_RESULT:"

_TRANCHE_INTEGRATOR_RESULT_RE = re.compile(
    r"^[ \t>*_`]*TRANCHE_INTEGRATOR_RESULT:[ \t]*(\{.*\})[ \t]*$",
    re.MULTILINE,
)

#: Appended to a tranche integrator leg's briefing (#4201) — tells the
#: worker there is no PR/review for this leg either, and exactly what to
#: report instead.
TRANCHE_INTEGRATOR_RESULT_CONTRACT = f"""

## Tranche integrator — no PR, no review (#4129/#4201)

This leg exists because the coordinator's own mechanical merge of this
tranche's children could not finish on its own (see the conflict detail
above). Finish merging every child branch listed above onto the target
branch you were assigned, resolving the conflict(s) by hand. Do NOT open a
pull request and do NOT wait for a review — the coordinator runs one Test
and one review set against the branch you push.

Push your branch when you are done (`git push origin HEAD`). Before your
final message, report your result with exactly one line, with a JSON
object after the marker:

{TRANCHE_INTEGRATOR_RESULT_MARKER} {{"outcome": "done", "summary": "<one sentence>", "files": ["path/a.py"]}}

Use `"outcome": "failed"` instead if you could not finish. A missing or
unparseable marker is treated as failed, never as done.
"""


def _unparseable_tranche_integrator_result(reason: str) -> dict:
    """The one shape every fail-closed exit of
    :func:`parse_tranche_integrator_result` returns — mirrors
    `_unparseable_tranche_child_result`'s shape for the child contract.
    """
    return {
        "outcome": "failed",
        "summary": f"unparseable {TRANCHE_INTEGRATOR_RESULT_MARKER} marker: {reason}",
        "files": [],
        "fail_closed_unparseable": True,
    }


def parse_tranche_integrator_result(text: str | None) -> dict:
    """Extract and validate a tranche integrator leg's self-reported result
    (#4201).

    Identical validation/shape/fail-closed contract to
    :func:`parse_tranche_child_result` — the two are kept as separate
    functions (rather than one parameterized by marker) only because they
    grade two DIFFERENT questions ("is this one child done" vs. "is the
    whole integration done") and must be able to evolve independently
    without a shared signature coupling them (#2096 is about one function
    per QUESTION, not merging every structurally-similar parser into one).
    """
    if not text:
        return _unparseable_tranche_integrator_result("no completion text")

    matches = list(_TRANCHE_INTEGRATOR_RESULT_RE.finditer(text))
    if not matches:
        return _unparseable_tranche_integrator_result(
            f"no {TRANCHE_INTEGRATOR_RESULT_MARKER} marker found"
        )

    raw_json = matches[-1].group(1)
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        return _unparseable_tranche_integrator_result(f"invalid JSON ({exc})")

    if not isinstance(payload, dict):
        return _unparseable_tranche_integrator_result("marker payload is not a JSON object")

    outcome = payload.get("outcome")
    if outcome not in TRANCHE_CHILD_OUTCOMES:
        return _unparseable_tranche_integrator_result(
            f"outcome {outcome!r} is not one of {TRANCHE_CHILD_OUTCOMES}"
        )

    summary = payload.get("summary", "")
    if not isinstance(summary, str):
        return _unparseable_tranche_integrator_result("summary is not a string")

    files = payload.get("files", [])
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        return _unparseable_tranche_integrator_result("files is not a list of strings")

    return {
        "outcome": outcome,
        "summary": summary,
        "files": files,
        "fail_closed_unparseable": False,
    }


def build_tranche_integrator_briefing(
    row: "TrancheRow", merge_result: "TrancheMergeResult",
) -> str:
    """The briefing text for one tranche integrator leg (#4201).

    Lists every `"done"` child's branch (so the integrator knows exactly
    what to merge — it never has to rediscover the row), the target
    integration branch it must push to, and *merge_result.detail* verbatim
    (the coordinator's own mechanical attempt's failure reason — the
    conflicted paths or the failing regen/check command) so the integrator
    starts with the SAME information the coordinator had, not a rediscovery
    of the same conflict from scratch.
    """
    from coord.merge_queue import tranche_integration_branch_name  # noqa: PLC0415

    done_children = sorted(
        (c for c in row.children if c.state == "done"), key=lambda c: c.issue_number,
    )
    children_lines = "\n".join(
        f"- #{c.issue_number} ({c.title or 'untitled'}): branch "
        f"`{tranche_child_branch_name(row, c)}`"
        for c in done_children
    )
    target_branch = tranche_integration_branch_name(row)
    return (
        f"Integrate tranche row {row.id} for {row.repo_name}#{row.issue_number} "
        f"({row.issue_title}).\n\n"
        f"Base commit: `{row.base_sha}`\n"
        f"Target branch (already checked out, may carry partial progress): "
        f"`{target_branch}`\n\n"
        f"Children to merge onto the target branch:\n{children_lines}\n\n"
        f"The coordinator's own mechanical merge attempt reported:\n"
        f"{merge_result.detail}\n"
        + TRANCHE_INTEGRATOR_RESULT_CONTRACT
    )


def build_tranche_integrator_proposal(
    row: "TrancheRow", merge_result: "TrancheMergeResult", machine_name: str,
) -> Proposal:
    """Build the :class:`Proposal` for one tranche integrator leg (#4201).

    `target_branch` pins the worker to `coord.merge_queue.
    tranche_integration_branch_name` — `merge_tranche_children` has already
    pushed whatever progress it made there (see that function's docstring)
    before this is ever called, so checking it out resumes from exactly
    where the mechanical attempt stopped rather than starting over at
    `row.base_sha`. `type="work"` reuses the same worktree/routing plumbing
    every other work leg already has, same as
    :func:`build_tranche_child_proposal`.
    """
    from coord.merge_queue import tranche_integration_branch_name  # noqa: PLC0415

    return Proposal(
        id=row.id or 0,
        machine_name=machine_name,
        repo_name=row.repo_name,
        issue_number=row.issue_number,
        issue_title=row.issue_title,
        rationale=f"tranche row {row.id} integrator",
        briefing=build_tranche_integrator_briefing(row, merge_result),
        type="work",
        target_branch=tranche_integration_branch_name(row),
    )


def dispatch_tranche_integrator(
    row: "TrancheRow",
    merge_result: "TrancheMergeResult",
    config: Config,
    machine_name: str,
    *,
    dispatcher: Callable[..., dict] = dispatch,
    status_fetcher=None,
    credential_fetcher=None,
    board: "Board | None" = None,
) -> dict:
    """Dispatch ONE LLM integrator leg for *row* (#4129/#4201) — only ever
    called when *merge_result.needs_integrator* is ``True``
    (`coord.merge_queue.merge_tranche_children` is the one place that
    decides that; this function trusts the caller already checked it rather
    than re-deriving the same verdict a second way, #2096).

    *status_fetcher*/*credential_fetcher*/*board* are forwarded verbatim to
    *dispatcher* — the same liveness/credential/Test-host-reservation gates
    `dispatch_tranche_row_children` wires for the child fan-out, so this
    single leg is not the one dispatch site in the whole tranche flow that
    skips them.

    Returns ``{"ok": True, "assignment_id": ..., "machine_name": ...}`` on a
    confirmed dispatch (an `id` present, and the agent's own ``status`` not
    `coord.agent.FAILED` — a 2xx `/assign` response alone proves nothing,
    same fail-closed read `dispatch_tranche_row_children` already applies).
    Returns ``{"ok": False, "error": ...}`` on any dispatch failure — never
    raises, so a caller can fold this straight into `row.state` without its
    own try/except.
    """
    from coord.agent import FAILED as AGENT_ASSIGNMENT_FAILED  # noqa: PLC0415

    try:
        proposal = build_tranche_integrator_proposal(row, merge_result, machine_name)
        response = dispatcher(
            proposal, config,
            status_fetcher=status_fetcher,
            credential_fetcher=credential_fetcher,
            board=board,
        )
        if not isinstance(response, dict) or not response.get("id"):
            raise RuntimeError(
                f"dispatch response carried no assignment id: {response!r}"
            )
        if response.get("status") == AGENT_ASSIGNMENT_FAILED:
            raise RuntimeError(
                "agent reported dispatch failure: "
                f"{response.get('error') or 'unknown error'}"
            )
    except Exception as exc:  # noqa: BLE001 — fail closed, caller never left guessing
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "assignment_id": response["id"],
        "machine_name": proposal.machine_name,
    }


# ── Native tranche rows: capability-routed Test leg (#4129 Phase 1, this
# slice #4202) ───────────────────────────────────────────────────────────
#
# Once `coord.merge_queue.merge_tranche_children` has pushed a clean
# integrated tree (`row.state == "done"` — see `coord.drive.
# integrate_tranche_row`'s own docstring: "Nothing more to do; the Test/
# review/PR slice (#4202) picks up from here"), #4129 names ONE Test leg
# against that tree — never one per child. Capability matching reuses the
# SAME `coord.smoke.required_capabilities` the Test stage's own routing
# uses — #2096, one question one answer — from the union of every done
# child's own self-reported touched files (`TrancheChild.result["files"]`,
# #4200's contract) rather than a fresh diff this module would otherwise
# have to compute a second way. Unlike `route_work_by_capability` (a
# `type="work"` primitive that always returns a best-covering machine),
# this NEVER relaxes: no capable machine in the given pool means refusal,
# mirroring `coord.smoke`'s own Test-stage posture.
#
# Dispatched as a standalone `type="smoke"` leg via a raw `/assign` POST,
# mirroring `coord.gate_b.dispatch_gate_b_review`'s posture for the same
# reason that function states: this is not keyed off one completed
# `type="work"` assignment the way `coord.smoke.dispatch_smoke` is, so that
# machinery's own PR-diff/candidate-ranking plumbing doesn't apply here.
# Collecting this leg's own pass/fail verdict reuses the existing generic
# Test-stage verdict machinery already wired through `coord.notify` for
# every `type="smoke"` row — nothing new to parse.


def tranche_test_files_likely(row: "TrancheRow") -> list[str]:
    """Union of every `"done"` child's self-reported touched files (#4202)
    — the `files_likely` capability routing needs to pick the right
    machine for the ONE Test leg run against the integrated tree, mirroring
    how a `type="work"` diff's own declared `## Files` drives
    `route_work_by_capability`. Reuses each child's own `result["files"]`
    (the structured contract `parse_tranche_child_result` already
    validated, #4200) instead of re-deriving the touched-file set from a
    fresh diff a second way (#2096).

    `row.children` order, de-duplicated; empty when no child carries a
    `result` yet — the caller's own capability routing then falls through
    to plain, uncapped availability, same as a `type="work"` diff whose
    `## Files` matches nothing.
    """
    files: list[str] = []
    seen: set[str] = set()
    for child in row.children:
        if child.state != "done":
            continue
        for f in (child.result or {}).get("files") or []:
            if f not in seen:
                seen.add(f)
                files.append(f)
    return files


def tranche_test_machine_name(
    row: "TrancheRow",
    config: Config,
    machine_names: Sequence[str],
) -> str | None:
    """Pick the machine for the tranche's ONE capability-routed Test leg
    (#4129/#4202).

    Capability matching here is never relaxed — the Test stage's own
    posture (`coord.smoke.rank_smoke_machines`'s docstring: "a fallback
    that dispatched to a machine lacking the capability would produce a
    green verdict from a machine that cannot run the suite, which is worse
    than refusing"), not `route_work_by_capability`'s `type="work"`
    posture of always returning a best-covering machine. Computes the same
    `coord.smoke.required_capabilities(repo_requires,
    tranche_test_files_likely(row), capability_rules)` union
    `route_work_by_capability` itself calls, plus any
    `backend_capability_from_title` tag (#2096, one question one answer),
    then walks *machine_names* IN ORDER — respecting the caller's own
    pool/exclusions rather than falling through to `config.machines` at
    large — for the first machine that declares every required
    capability.

    Returns `None` when nothing in *machine_names* does; the caller must
    refuse the dispatch rather than land the Test leg on a machine that
    cannot verify it. Returns `machine_names[0]` unconditionally when no
    capability is required at all.

    Raises ValueError if *machine_names* is empty.
    """
    if not machine_names:
        raise ValueError("tranche_test_machine_name: machine_names is empty")
    from coord.smoke import required_capabilities  # noqa: PLC0415

    repo_cfg = config.repo(row.repo_name)
    required = list(
        required_capabilities(
            repo_cfg.requires if repo_cfg is not None else (),
            tranche_test_files_likely(row),
            config.smoke_tests.capability_rules,
        )
    )
    backend_capability = backend_capability_from_title(row.issue_title)
    if backend_capability and backend_capability not in required:
        required.append(backend_capability)
    if not required:
        return machine_names[0]

    by_name = {m.name: m for m in config.machines}
    for name in machine_names:
        machine = by_name.get(name)
        if (
            machine is not None
            and machine.can_work_on(row.repo_name)
            and machine.covers_capabilities(required)
        ):
            return name
    return None


def build_tranche_test_briefing(
    row: "TrancheRow", integrated_sha: str, smoke_command: "SmokeCommand | None" = None,
) -> str:
    """Briefing text for the tranche's ONE Test leg (#4129/#4202) — tells
    the worker exactly what tree it's testing and why there's no PR to
    check out from, mirroring `build_tranche_integrator_briefing`'s own
    "start with the same information the coordinator had" posture.

    *smoke_command* (`coord.smoke.resolve_smoke_command`'s result, the
    SAME resolution every other Test-stage leg's briefing embeds) names
    the actual command to run; `None` (no command configured for this
    repo at all) tells the worker to fall back to the repo's own suite.
    The verdict instructions name the real marker `coord.notify` parses
    for a `type="smoke"` row (`SMOKE: pass`/`SMOKE: fail <reason>`,
    `coord.smoke`'s own contract) rather than a `coord report-result`
    flag that does not exist for this leg type.
    """
    done_children = sorted(
        (c for c in row.children if c.state == "done"), key=lambda c: c.issue_number,
    )
    children_lines = "\n".join(
        f"- #{c.issue_number} ({c.title or 'untitled'})" for c in done_children
    ) or "(none)"
    if smoke_command is not None and smoke_command.command:
        command_block = (
            f"{smoke_command.briefing_note()}\n\n"
            f"```bash\n{smoke_command.command}\n```\n"
        )
    else:
        command_block = (
            "No Test-stage command is configured for this repo "
            "(`repos[].ci_command` / `smoke_tests.default_command` / "
            "`repos[].test_command`) — run whatever this repo's own test "
            "suite is.\n"
        )
    return (
        f"Run this repo's Test-stage suite against the INTEGRATED tree for "
        f"tranche row {row.id}, {row.repo_name}#{row.issue_number} "
        f"({row.issue_title}) — #4129's ONE-Test-per-row requirement, not "
        f"a per-child rerun.\n\n"
        f"This tree merges the following child issue(s) onto `{row.base_sha}` "
        f"(no PR exists for this branch yet — the coordinator merged these "
        f"itself):\n{children_lines}\n\n"
        f"Current tree sha: `{integrated_sha}`.\n\n"
        f"{command_block}\n"
        f"Report your result with exactly one final line, at the start of "
        f"the line — this is the SAME marker contract any other Test leg "
        f"uses, and the only thing `coord.notify` parses for a "
        f'`type="smoke"` row:\n\n'
        f"- `SMOKE: pass` — the command above exited 0\n"
        f"- `SMOKE: fail <one-line reason>` — it failed\n\n"
        f"A run that ends with no such line records NO verdict (never a "
        f"pass) and this Test leg is simply re-dispatched."
    )


def dispatch_tranche_test(
    row: "TrancheRow",
    integrated_sha: str,
    config: Config,
    machine_names: Sequence[str],
    board: "Board",
    *,
    http_client: httpx.Client | None = None,
    now: float | None = None,
) -> dict:
    """Dispatch the ONE capability-routed Test leg for *row*'s integrated
    tree (#4129/#4202) — only ever called once `row.state == "done"` (see
    `coord.drive.integrate_tranche_row`).

    Standalone raw `/assign` POST (mirrors `coord.gate_b.
    dispatch_gate_b_review`'s posture, not `coord.smoke.dispatch_smoke`'s —
    see this section's own module comment for why). Appends the new
    `type="smoke"` `Assignment` to `board.active` and records it via
    `coord.state.record_dispatched_assignment` on success. Never raises on
    a dispatch failure — returns ``{"ok": True, "assignment_id": ...,
    "machine_name": ...}`` on a confirmed dispatch, else ``{"ok": False,
    "error": ...}`` (an unroutable machine, no configured `repo_path`, or
    the agent itself rejecting/being unreachable for the POST).

    Raises ValueError if *machine_names* is empty — there is nowhere to
    route the single Test leg to. Returns ``{"ok": False, "error": ...}``
    (never raises) when *machine_names* contains no machine that declares
    every capability `tranche_test_files_likely(row)` needs — capability
    matching for this leg is never relaxed, mirroring `coord.smoke`'s own
    Test-stage posture rather than silently landing on an incapable
    machine.
    """
    if not machine_names:
        raise ValueError("dispatch_tranche_test: machine_names is empty")

    machine_name = tranche_test_machine_name(row, config, machine_names)
    if machine_name is None:
        return {
            "ok": False,
            "error": (
                f"no machine in {list(machine_names)!r} declares every "
                "capability this tranche's Test leg needs — refusing "
                "rather than running an unverified suite"
            ),
        }
    machine = next((m for m in config.machines if m.name == machine_name), None)
    if machine is None:
        return {"ok": False, "error": f"unknown machine {machine_name!r}"}
    repo_path = machine.repo_path(row.repo_name)
    if repo_path is None:
        return {
            "ok": False,
            "error": f"machine {machine_name!r} has no repo_path for {row.repo_name!r}",
        }

    from coord.merge_queue import tranche_integration_branch_name  # noqa: PLC0415
    from coord.smoke import resolve_smoke_command  # noqa: PLC0415

    target_branch = tranche_integration_branch_name(row)
    repo_cfg = config.repo(row.repo_name)
    smoke_command = (
        resolve_smoke_command(repo_cfg, config.smoke_tests, tranche_test_files_likely(row))
        if repo_cfg is not None else None
    )
    briefing = build_tranche_test_briefing(row, integrated_sha, smoke_command)
    payload = {
        "repo_name": row.repo_name,
        "repo_path": repo_path,
        "issue_number": row.issue_number,
        "issue_title": f"[test] {row.issue_title}",
        "briefing": briefing,
        "files_allowed": [],
        "files_forbidden": [],
        "pull_repos": [],
        "type": "smoke",
        "model": config.models.default,
        "review_target": target_branch,
        "branch": target_branch,
    }

    client = http_client or httpx
    url = f"http://{machine.host}:{AGENT_PORT}/assign"
    try:
        resp = client.post(url, json=payload, timeout=ASSIGN_POST_TIMEOUT_SECS)
        resp.raise_for_status()
        agent_response = resp.json()
    except (httpx.HTTPError, httpx.TimeoutException) as exc:
        return {"ok": False, "error": f"agent {machine_name!r} rejected dispatch: {exc}"}

    from coord.agent import FAILED as AGENT_ASSIGNMENT_FAILED  # noqa: PLC0415

    if not isinstance(agent_response, dict) or not agent_response.get("id"):
        return {
            "ok": False,
            "error": f"dispatch response carried no assignment id: {agent_response!r}",
        }
    if agent_response.get("status") == AGENT_ASSIGNMENT_FAILED:
        return {
            "ok": False,
            "error": (
                "agent reported dispatch failure: "
                f"{agent_response.get('error') or 'unknown error'}"
            ),
        }

    assignment_id = agent_response["id"]
    assignment = Assignment(
        machine_name=machine_name,
        repo_name=row.repo_name,
        issue_number=row.issue_number,
        issue_title=f"[test] {row.issue_title}",
        files_allowed=[],
        files_forbidden=[],
        briefing=briefing,
        assignment_id=assignment_id,
        status="running",
        branch=target_branch,
        dispatched_at=now if now is not None else time.time(),
        type="smoke",
        review_target=target_branch,
    )
    board.active.append(assignment)

    from coord.state import record_dispatched_assignment  # noqa: PLC0415

    record_dispatched_assignment(
        assignment=assignment, repo_github=repo_cfg.github if repo_cfg else "",
    )

    return {"ok": True, "assignment_id": assignment_id, "machine_name": machine_name}


def tranche_test_leg_assignment(
    board: "Board", row: "TrancheRow",
) -> "Assignment | None":
    """The most recently dispatched Test leg for *row*'s integrated tree,
    scanned off *board* (#4202), or `None` when no Test leg has ever been
    dispatched for this row.

    Keyed on `coord.merge_queue.tranche_integration_branch_name(row)` —
    derived from `row.id`, so unique per row — rather than a column stored
    anywhere new, the same re-derive-don't-store shape
    `coord.review.tranche_review_leg_assignments` uses for the review
    legs. Scans completed and active together and returns the newest by
    `dispatched_at`, so a re-dispatch after a mute or failed leg always
    wins over the stale one it replaced.

    Returns `None` when `row.id` is None (no branch name to key on, so no
    leg can have been dispatched yet) rather than raising — the caller is
    asking "has a Test leg run", and an unsaved row's answer is plainly
    no.
    """
    if row.id is None:
        return None
    from coord.merge_queue import tranche_integration_branch_name  # noqa: PLC0415

    branch = tranche_integration_branch_name(row)
    matches = [
        a for a in list(board.completed) + list(board.active)
        if a.type == "smoke" and a.repo_name == row.repo_name and a.branch == branch
    ]
    matches.sort(key=lambda a: a.dispatched_at or 0.0)
    return matches[-1] if matches else None
