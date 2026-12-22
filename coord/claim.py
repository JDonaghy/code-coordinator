"""Issue claim detection — prevent two agents picking up the same issue.

Without this, two coordinator runs (e.g. two operators, or a manual dispatch
racing an auto-dispatch) can both kick off work on the same issue because
neither side notices the other. The fix is a simple pre-dispatch check:

1. Is there an active board assignment for `(issue_number, repo_name)`?
2. Does the remote already have a branch matching `issue-{N}-*` for this
   repo? (Workers create branches in that shape — its existence is treated
   as a claim signal even if our board doesn't know about it yet.)

If either is true, the dispatch site refuses with a clear message. Reviews
and smoke tests run *after* a worker has pushed a branch, so they don't
participate in this check — they have their own dedupe (no two reviews of
the same completed assignment).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Callable

from coord.models import Assignment, Board


# A branch_lookup takes (repo_github, issue_number) and returns the matching
# branch names. Injected so tests don't hit GitHub.
BranchLookup = Callable[[str, int], list[str]]


@dataclass
class Claim:
    """Evidence that an issue is already being worked on."""

    issue_number: int
    repo_name: str
    source: str  # "board" or "remote_branch"
    machine_name: str | None = None
    branch: str | None = None
    assignment_id: str | None = None


def find_work_claim(
    issue_number: int,
    repo_name: str,
    repo_github: str,
    board: Board,
    *,
    branch_lookup: BranchLookup | None = None,
) -> Claim | None:
    """Return a `Claim` if dispatching new work for this issue would conflict.

    Checks the board first (cheap, local) then the remote (one `gh` call).
    Returns the first hit — callers only need to know *that* it's claimed,
    not enumerate every claim source.
    """
    for a in board.active:
        if a.issue_number == issue_number and a.repo_name == repo_name:
            if a.status == "failed":
                continue
            # #1059 fix: "chat"/"troubleshoot" are human-attended, read-only
            # diagnostic sessions (#628/#676, coord/issue_store.py's
            # `("chat", "troubleshoot")` advisory-only special case) — they
            # never commit code and are always finalized as "advisory"
            # regardless of how they end. A stale one (session died without
            # the TUI ever finalizing it, e.g. a "Chat about issue" left
            # open on an epic) must not permanently block a real dispatch
            # for the same issue, the way a genuine work/review/smoke claim
            # should. Without this, a leftover chat row on a tracking issue
            # wedged every future "Dispatch Gate A mock" attempt with
            # "already in flight" against a claim with no backing worker and
            # no way to clear it short of `coord diagnose`.
            if a.type in ("plan", "review", "smoke", "chat", "troubleshoot"):
                continue
            return Claim(
                issue_number=issue_number,
                repo_name=repo_name,
                source="board",
                machine_name=a.machine_name,
                branch=a.branch,
                assignment_id=a.assignment_id,
            )

    lookup = branch_lookup or _default_branch_lookup
    branches = lookup(repo_github, issue_number)
    if branches:
        return Claim(
            issue_number=issue_number,
            repo_name=repo_name,
            source="remote_branch",
            branch=branches[0],
        )
    return None


def claim_message(claim: Claim) -> str:
    """Human-readable error for a refused dispatch."""
    if claim.source == "board":
        parts = [
            f"issue #{claim.issue_number} ({claim.repo_name}) already claimed",
        ]
        if claim.machine_name:
            parts.append(f"by {claim.machine_name}")
        if claim.assignment_id:
            parts.append(f"(assignment {claim.assignment_id})")
        if claim.branch:
            parts.append(f"on branch {claim.branch}")
        return " ".join(parts)
    return (
        f"issue #{claim.issue_number} ({claim.repo_name}) already claimed: "
        f"remote branch {claim.branch} exists"
    )


def claim_remedy_hint(claim: Claim, repo_name: str, issue_number: int) -> str:
    """The escape hatch to name in a refusal message, matched to *claim.source*.

    #3103: naming the wrong remedy is worse than naming none — an operator who
    follows it burns a full round trip before learning it was never going to
    help. The two claim sources need genuinely different remedies because
    they're different kinds of state:

    - ``"board"``: a board row (dead session, wedged assignment). This is
      exactly what `coord diagnose <repo> <issue>` inspects and can clear.
    - ``"remote_branch"``: a leftover branch with no board row at all — most
      often the source branch of a **squash-merged** PR that GitHub never
      deleted (the repo's content landed on the default branch as a new
      commit; the branch itself is just residue). `coord diagnose` inspects
      board *stages*; it has no branch-deletion path, so it cannot clear this
      even in principle — it will report a clean bill of health and change
      nothing (the exact false lead #3103 reported). The real fix is to check
      whether the branch's PR merged and, if so, delete the stale branch.
    """
    if claim.source == "board":
        return (
            f"if that session is dead, clear it with `coord diagnose "
            f"{repo_name} {issue_number}`, then dispatch again"
        )
    branch = claim.branch or "<branch>"
    return (
        f"if its PR already merged, delete the stale branch with `git push "
        f"origin --delete {branch}`, then dispatch again; if the PR is still "
        f"open, wait for it to land (or close it) first"
    )


def adopt_remote_branch_claim(
    claim: Claim,
    *,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    issue_title: str,
    required_gates: list[str] | None = None,
    driven_by: str | None = None,
    assignment_type: str = "work",
) -> Assignment:
    """Build a `done` work assignment for a `source="remote_branch"` claim (#3347).

    A ``remote_branch`` claim means the board had NO *active* row for this
    issue, yet ``issue-{N}-*`` already exists on the remote and is genuinely
    unmerged (``find_work_claim`` already dropped every merged/squash-merged
    candidate via ``_drop_merged_branches`` before returning this). Most of
    the time that also means no row *at all* — real, finished Work-stage
    output with nowhere on the board to attach to — `coord reconcile-merges`'s
    #611 branch-backfill sweep only fills in a *missing branch* on an
    *existing* assignment row; it is a no-op here because no row exists at
    all. (Callers MUST confirm that with `coord.gates.assignments_for_issue`,
    which unions ``board.active`` *and* ``board.completed``, before calling
    this — a `completed` row for the same issue is the normal state between
    "Work done" and "Test/Review dispatched" and is invisible to
    ``find_work_claim``'s active-only scan; adopting on top of it would write
    a second, phantom row. See #3347's review.)

    Without this, `coord assign` used to just refuse (correctly refusing to
    double-dispatch) and exit non-zero, which `coord drive` read as a
    dispatch failure: the queue entry burned its retry budget and went
    `blocked`, taking every `after=` dependent down with it — even though
    the work this issue needed was already done and pushed.

    This is the alternative: adopt the branch as though a work session had
    just finished normally — `status="done"`, `review_state="pending"` (the
    same value `coord.reconcile`'s Pass 1 stamps on every finished work row)
    so the existing review/smoke auto-dispatch loop picks it up on its own,
    with no new pipeline machinery needed downstream of this row's write.

    *machine_name* names the machine this exact `coord assign` invocation
    was about to dispatch to — a real, configured machine, so the row passes
    `coord.state._validate_dispatch_target` the same as any other write
    through `coord.board_service.write_board`. Nothing actually ran there;
    the field is purely to satisfy the schema, the same fiction the #611
    backfill sweep already relies on for a branch pushed by a session whose
    own board row this repo may since have pruned.

    *assignment_type* defaults to ``"work"`` but should be passed as
    whatever this exact dispatch attempt would actually have used —
    ``"plan"`` for a plan-only dispatch, or a labelled epic's
    `dispatch_type` (e.g. ``"epic-decompose"``) — rather than always
    hardcoding `"work"`. Downstream `type`-keyed guards (e.g. #1314's
    epic auto-close guard) read this field, and a mismatched type on the
    adopted row would fool them about what kind of work actually produced
    the branch.

    The caller is responsible for appending the returned :class:`Assignment`
    to a :class:`Board` and calling `coord.board_service.write_board` — this
    function only builds the row; it never touches storage itself, so it
    stays a pure, easily-tested constructor like the rest of this module.
    """
    if claim.source != "remote_branch":
        raise ValueError(
            f"adopt_remote_branch_claim requires a remote_branch claim, got "
            f"{claim.source!r}"
        )
    now = time.time()
    return Assignment(
        # A deterministic, legible id rather than leaving it None: #2087's
        # `write_board` can route to a REMOTE daemon (`coord.board_service`),
        # which only mutates the daemon's own copy of a fallback-generated
        # id — never this in-memory object — so a caller printing the id
        # right after `write_board` must not depend on `coord.state.
        # save_board`'s local-only "mutates in place" fallback (it would
        # print `None` on a thin client). Also idempotent: re-adopting the
        # same (repo, issue) after a board rebuild lands on the same row via
        # `ON CONFLICT DO UPDATE` instead of piling up duplicates.
        assignment_id=f"adopted-{repo_name}-{issue_number}",
        machine_name=machine_name,
        repo_name=repo_name,
        issue_number=issue_number,
        issue_title=issue_title,
        status="done",
        type=assignment_type,
        branch=claim.branch,
        dispatched_at=now,
        finished_at=now,
        review_state="pending",
        required_gates=list(required_gates or []),
        driven_by=driven_by,
    )


def tracked_work_like_assignment(
    board: Board,
    repo_name: str,
    issue_number: int,
    branch: str | None,
) -> Assignment | None:
    """The work-like row already tracking *branch* for `(repo_name,
    issue_number)`, or ``None`` (#4463).

    `coord.gates.assignments_for_issue`'s active+completed union returns
    EVERY board row for the issue — including a `size-triage` leg (a
    read-only decomposition pass that never pushes code) or a `chat`/
    `troubleshoot` session. A caller asking "is this issue already claimed
    by real work?" must not treat one of those as a claim: it leaves an
    issue whose only board row is non-work-like permanently unadoptable,
    since every such row survives forever ("done", never retried) while
    still reading as "already tracked". `coord.gates.build_gate_report`
    already answers the analogous "does this issue have real work?"
    question with :data:`coord.models.WORK_LIKE_TYPES` (work /
    test-author / mock-author / epic-decompose); this reuses the same set
    rather than growing a second, independent notion of "real assignment".

    *branch* must also match the candidate row's own recorded branch: a
    work-like row tracking a DIFFERENT branch for this issue is genuine
    work, but it is not a claim on the specific branch the caller is
    asking about (e.g. a PR on a branch the board has no row for at all,
    while an older, unrelated branch for the same issue is already
    tracked). Pass the exact branch being checked — never ``None`` unless
    the caller genuinely has no branch to compare against.

    A work-like row can finish ``status=done`` with ``branch=None`` even
    though it already pushed ``issue-{N}-*``: the #611/#1083 backfill
    sweep is the only thing that later fills the field in
    (`coord.reconcile`). A row in that window must still count as a claim
    on ANY branch for this issue — treating ``branch=None`` as "doesn't
    match" would let the same work get adopted a second time while the
    backfill hasn't run yet.
    """
    from coord.gates import assignments_for_issue  # noqa: PLC0415
    from coord.models import WORK_LIKE_TYPES  # noqa: PLC0415

    for a in assignments_for_issue(board, repo_name, issue_number):
        if a.type in WORK_LIKE_TYPES and (a.branch is None or a.branch == branch):
            return a
    return None


# ── Dedupe for downstream auto-dispatch (review / smoke) ────────────────────


_DEAD_REVIEW_STATUSES = frozenset({"failed", "cancelled", "stopped"})


def review_covers(
    a,
    work_id: str | None,
    *,
    include_dead: bool = True,
    board: Board | None = None,
) -> bool:
    """True when *a* is a review of work leg *work_id*.

    A full review names the leg in ``review_of_assignment_id``. A scoped
    re-review keeps ``review_of_assignment_id`` on an older round until its
    verdict is propagated, and names the leg it actually covers in
    ``review_scoped_work_id``, so both fields count.

    With ``include_dead=False`` a review that died (``failed``/
    ``cancelled``/``stopped``) covers nothing, which is what a dedupe check
    wants: the leg may be reviewed again.

    #4111 belt-and-braces guard: a review can never cover a leg dispatched
    *after* the review itself finished — no matter what either id field
    claims. ``review_scoped_work_id`` is meant to be stamped once, at the
    dispatch time of the scoped review that actually covers that leg, but a
    mis-attributed write (a stale board snapshot's whole-board upsert
    COALESCE-filling a NULL on an older, already-terminal review row) can
    leave a finished review naming a leg that didn't exist yet when it
    finished. Passing *board* lets this be caught here, in the one function
    every caller agrees on, rather than re-derived ad hoc at each call site.
    Omit *board* (or leave the leg/timestamps unresolvable) to fall back to
    the plain id match — every existing caller that doesn't have a board
    handy keeps its old behaviour.
    """
    if not work_id or getattr(a, "type", None) != "review":
        return False
    if not include_dead and getattr(a, "status", None) in _DEAD_REVIEW_STATUSES:
        return False
    if work_id not in (
        a.review_of_assignment_id, getattr(a, "review_scoped_work_id", None),
    ):
        return False
    if board is not None:
        leg = board.find_by_id(work_id)
        finished_at = getattr(a, "finished_at", None)
        if (
            leg is not None
            and leg.dispatched_at is not None
            and finished_at is not None
            and leg.dispatched_at > finished_at
        ):
            return False
    return True


def review_covers_head(
    a,
    leg: Assignment | None,
    *,
    include_dead: bool = True,
    board: Board | None = None,
) -> bool:
    """True when *a* covers *leg* — either by identity (:func:`review_covers`)
    or because *a*'s own ``review_head_sha`` exactly matches *leg*'s own
    recorded head (*leg.test_head_sha*, captured when *leg*'s Test verdict
    landed) (#4328).

    A leg dispatched to address a Test failure that turns out not to need
    any code change at all (a flaky/infra failure, confirmed by a retry) is
    a DIFFERENT assignment id than the leg a prior review named, but it is
    the SAME commit — the branch head never moved. `review_covers`'s plain
    identity match cannot see that; this is the belt-and-braces widening
    that lets every caller which previously asked "does a review cover this
    leg?" (:func:`coord.review.superseded_review_gap`'s #3668 diagnostic,
    `coord.review.dispatch_pending_reviews`'s #1565 self-heal backstop) agree
    with :func:`coord.merge_queue.head_already_approved`'s #4002 content-based
    verdict about the exact same commit, instead of two implementations that
    only happen to agree when nothing has actually changed since the review.

    Mirrors `head_already_approved`'s own final equality check
    (``review.review_head_sha == branch_head_sha``) — a review with no
    recorded ``review_head_sha`` at all never satisfies this half of the
    check, so a pre-#821 row can't be mistaken for "same commit" just
    because both sides are unknown.
    """
    if leg is None:
        return False
    if review_covers(a, leg.assignment_id, include_dead=include_dead, board=board):
        return True
    if not include_dead and getattr(a, "status", None) in _DEAD_REVIEW_STATUSES:
        return False
    review_sha = getattr(a, "review_head_sha", None)
    leg_sha = getattr(leg, "test_head_sha", None)
    return bool(review_sha and leg_sha and review_sha == leg_sha)


def has_active_followup(
    board: Board,
    *,
    of_assignment_id: str | None,
    assignment_type: str,
) -> bool:
    """True if `board.active` already has a review/smoke of the given work.

    Used by `dispatch_review`/`dispatch_smoke` to skip when one is already in
    flight. The check is by `review_of_assignment_id` rather than `(issue,
    repo)` so that re-dispatching after a worker re-runs the same issue
    isn't accidentally blocked. A review also counts when it is a scoped
    re-review covering the work (see :func:`review_covers`).
    """
    if of_assignment_id is None:
        return False
    for a in board.active:
        if a.type != assignment_type:
            continue
        if a.review_of_assignment_id == of_assignment_id:
            return True
        if assignment_type == "review" and review_covers(
            a, of_assignment_id, include_dead=False, board=board,
        ):
            return True
    return False


def has_active_branch_followup(
    board: Board,
    *,
    repo_name: str,
    branch: str | None,
    assignment_type: str,
) -> bool:
    """True if `board.active` already has a follow-up for this ``(repo, branch)``.

    #1819: the branch-scoped peer of :func:`has_active_followup`. The unit a
    Test-stage run actually measures is the **branch**, not the work row that
    happened to push it — and after a fix round (``coord fix`` / ``--fix-of``
    reuses the branch **by design**) one branch carries *two* ``work`` rows.
    The ``of_assignment_id``-keyed dedupe asks "does *this row* already have a
    smoke in flight?" and answers "no" for the sibling row, so both rows
    dispatched their own Test worker: two machines running the identical suite
    on the identical branch, racing to write a verdict (observed live on
    #1797, 2026-08-04).

    Deliberately NOT applied to reviews. A review is a judgement *of a work
    row's contribution* — the fix round genuinely needs its own review even
    though it shares a branch with the round it fixes — whereas a smoke run
    on branch B is the same measurement no matter which row asked for it.
    """
    if not branch:
        return False
    for a in board.active:
        if a.type != assignment_type:
            continue
        if a.repo_name == repo_name and a.branch == branch:
            return True
    return False


def superseding_work_row(board: Board, assignment) -> "Assignment | None":
    """The later work-like row on the same ``(repo, branch)``, if any (#1819).

    A ``work`` row that another work-like row was dispatched *after*, on the
    same branch, is **superseded**: the branch's current content is the later
    row's output, so the earlier row is not a meaningful dispatch target for
    the Test stage. Dispatching against it burns a machine re-testing a branch
    it did not produce and lands the verdict on a row nothing gates on.

    Ordering is by ``dispatched_at``, with the assignment id as a deterministic
    tie-break so two rows stamped in the same second still order stably. A
    ``failed``, ``advisory``, ``refused_policy``, or ``refused_premise`` later
    row does not supersede — all four are terminal no-op outcomes
    (``_ZERO_COMMIT_TYPES`` in ``coord/agent.py``: zero commits pushed, e.g.
    "already fixed", a graceful usage-limit exit, a #2234 policy refusal, or
    a #3164 premise refusal) that leave the branch exactly as the earlier row
    left it, so the earlier row is still the branch's author. Without
    excluding these here, a `--fix-of` round that lands zero commits would
    falsely mark the row it was fixing as superseded — and since none of
    ``advisory``/``refused_policy``/``refused_premise``/
    ``needs_decomposition`` is itself a valid dispatch target
    (``dispatch_smoke`` requires ``status == "done"``), the branch would
    then never get *any* Test dispatch. (#2234 added ``refused_policy`` to
    this exclusion, #3164 added ``refused_premise``, #3931 added
    ``needs_decomposition`` — all three are drawn from the same
    ``_ZERO_COMMIT_TYPES`` gate as ``advisory`` in ``coord/agent.py``'s
    ``_reap`` and reproduce the identical failure mode if left out.)

    Returns the (newest) superseding row so callers can name it in a log line,
    or ``None`` when *assignment* is the branch's current work row. Related but
    distinct from #1277, which is the *display* side of the same idea.
    """
    from coord.models import WORK_LIKE_TYPES  # noqa: PLC0415

    branch = getattr(assignment, "branch", None)
    if not branch:
        return None
    aid = getattr(assignment, "assignment_id", None)
    key = (getattr(assignment, "dispatched_at", None) or 0.0, aid or "")

    best = None
    best_key: tuple[float, str] | None = None
    for a in list(board.active) + list(board.completed):
        if a is assignment:
            continue
        if a.type not in WORK_LIKE_TYPES:
            continue
        if a.status in (
            "failed", "advisory", "refused_policy", "refused_premise",
            "needs_decomposition",
        ):
            continue
        if a.repo_name != assignment.repo_name or a.branch != branch:
            continue
        other_aid = getattr(a, "assignment_id", None)
        if other_aid is not None and other_aid == aid:
            continue
        other_key = (getattr(a, "dispatched_at", None) or 0.0, other_aid or "")
        if other_key <= key:
            continue
        if best_key is None or other_key > best_key:
            best, best_key = a, other_key
    return best


def has_active_work_followup(
    board: Board,
    *,
    repo_name: str,
    issue_number: int,
) -> bool:
    """True if a work or conflict-fix assignment is actively running for (repo, issue).

    Used before dispatching a review to skip when a coord-bounce fix is
    actively rewriting the branch — dispatching a review against stale code
    produces a verdict on code that's about to change and causes unnecessary
    churn.  The existing ``has_active_followup`` covers duplicate-review
    dedupe; this covers the orthogonal case where a *work* re-run (not a
    review) is live for the same issue.

    Called from both the reconcile review-dispatch loop and ``dispatch_review``
    for defence in depth.

    #1553: keyed on the *effective* issue
    (:func:`coord.models.effective_issue_number`), not the raw
    ``issue_number``. Every oracle-loop acceptance slice under one milestone
    shares the tracking issue's number, so keying on the raw field made an
    in-flight fix for child A block review dispatch for child B — and for the
    epic itself — even though they are unrelated pieces of work. With the
    effective issue, a slice's follow-up only guards its own child.
    """
    from coord.models import effective_issue_number  # noqa: PLC0415

    _WORK_TYPES = frozenset({"work", "conflict-fix"})
    for a in board.active:
        if a.type not in _WORK_TYPES:
            continue
        if a.status == "failed":
            continue
        if a.repo_name == repo_name and effective_issue_number(a) == issue_number:
            return True
    return False


# ── Default branch lookup (uses gh) ─────────────────────────────────────────


def list_matching_remote_branches(repo_github: str, issue_number: int) -> list[str]:
    """Every remote branch whose name starts with `issue-{N}-`, merged or not.

    Uses `gh api repos/.../git/matching-refs/heads/issue-{N}-`. Empty result
    on any lookup failure — we'd rather wave through a dispatch than block
    on a transient GH error. Public (#3376): `_default_branch_lookup` below
    is the claim-detection caller that then drops the merged ones; the
    dispatch-liveness `branch_merged` predicate
    (`coord.dispatch_liveness.github_issue_liveness_fetcher`, via
    `any_matching_branch_merged`) needs the UNFILTERED list instead — one
    raw lookup, two different filters, rather than two independently
    drifting `gh api matching-refs` call sites (#2096).
    """
    from coord import github_ops

    try:
        raw = github_ops._gh(
            "api",
            f"repos/{repo_github}/git/matching-refs/heads/issue-{issue_number}-",
        )
    except RuntimeError:
        return []
    try:
        refs = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(refs, list):
        return []
    branches: list[str] = []
    for r in refs:
        if not isinstance(r, dict):
            continue
        ref = r.get("ref", "")
        if isinstance(ref, str) and ref.startswith("refs/heads/"):
            branches.append(ref[len("refs/heads/"):])
    return branches


def _default_branch_lookup(repo_github: str, issue_number: int) -> list[str]:
    """Return remote branches whose name starts with `issue-{N}-`, with any
    already fully-merged into the default branch dropped.

    A merged branch is finished work, not an active claim. A stale merged
    branch (e.g. a PR head that wasn't auto-deleted on merge) must not
    block new work on the issue forever (the chat→work block on a
    long-merged issue-N-* branch).
    """
    branches = list_matching_remote_branches(repo_github, issue_number)
    return _drop_merged_branches(repo_github, branches)


# #3442: bracket-tag issue_title prefixes (`f"[{tag}] {title}"`, see
# `coord.review.dispatch_review` / `coord.review._dispatch_scoped_review` /
# `coord.smoke.dispatch_pending_smoke` / `coord.gate_b`'s tracking-issue
# dispatch) that a review/smoke/gate-b leg dispatch uses when it does NOT
# pin `target_branch` to the real work branch — the agent then derives its
# own throwaway branch name by slugifying that bracketed title
# (`coord.agent._slugify`), landing on `issue-{N}-{tag}-...`. These legs
# are read-only observers: a review posts a verdict comment, a smoke run
# executes a command, gate-b posts a milestone verdict — none of them ever
# commits to its own checkout, so that branch sits at `ahead_by == 0`
# against the default branch from the moment it's created, forever,
# regardless of whether the issue's REAL work has landed. It is not
# evidence of anything. Every OTHER dispatcher that continues real work on
# an issue (conflict-fix, retry, fix-N) pins `target_branch` to the actual
# work branch instead of letting one of these get minted, so this list is
# deliberately just the observer legs, not every bracket tag in the
# codebase — though as #3442's own review round found for gate-b, that
# distinction has to be verified per-dispatcher, not assumed; see the
# issue's suggested structural alternative (branch never had commits, ever)
# for a fix that wouldn't require keeping this list exhaustive by hand.
_OBSERVER_LEG_TAGS = ("review", "scoped-review", "smoke", "gate-b", "size-triage")


def _is_observer_leg_branch(branch: str, issue_number: int) -> bool:
    """True when *branch* is a review/smoke leg's own throwaway checkout,
    not a branch that could ever carry real work (see `_OBSERVER_LEG_TAGS`).
    """
    for tag in _OBSERVER_LEG_TAGS:
        prefix = f"issue-{issue_number}-{tag}"
        if branch == prefix or branch.startswith(prefix + "-"):
            return True
    return False


def any_matching_branch_merged(
    repo_github: str, issue_number: int, *, branch: str | None = None
) -> bool:
    """#3376: True when the branch a dispatch is about to act on has already
    merged into the repo's default branch — the `branch_merged` predicate
    `coord.dispatch_liveness.check_dispatch_liveness` needs, backed by a
    live GitHub check.

    #3436: when *branch* is given — the exact branch the dispatch targets,
    e.g. an `Assignment.branch` or `Proposal.target_branch` — this checks
    ONLY that branch and ignores every other `issue-{N}-*` sibling. Without
    this, the issue-scoped fallback below answers "has ANY branch for this
    issue merged", which a single zero-commit review-leg branch (cut from
    the then-current default-branch tip and never diverged — routine
    residue of a review/scoped-review leg, not evidence the real work
    landed) trips forever, permanently refusing dispatch for an issue whose
    actual work branch sits unmerged with real commits on it.

    Falls back to the original issue-scoped "has ANY matching branch
    merged" behaviour only when *branch* is `None` — a caller with nothing
    assigned yet (a pre-dispatch check before any branch exists) has no
    single branch to ask about, so the issue-scoped signal is the best one
    available. #3442: that fallback first drops every known
    `_is_observer_leg_branch` candidate — #3436 only fixed the case where
    the dispatch's OWN branch was already known; a plain `coord assign`
    (or any other caller with no branch recorded yet, which is exactly when
    this fallback runs) has no branch of its own to scope to, so without
    this filter a single zero-commit `issue-{N}-review-*`/`issue-{N}-smoke-
    *` leg branch still reads the WHOLE issue as merged and permanently
    refuses dispatch — the same bug #3436 fixed for the branch-known case,
    reopened for the branch-unknown one.

    #4061: unlike `_drop_merged_branches` (claim detection, semantics
    unchanged by this), "merged" here means a **confirmed merged PR**
    (`github_ops.pr_is_merged` — survives squash merges, #3103) — never
    bare `ahead_by == 0` ancestry. That ancestry signal is right for claim
    detection, where keeping a branch around a little too long just delays
    a duplicate dispatch. For this REFUSAL predicate the cost of a false
    positive is unbounded: #3376 then refuses every future dispatch for the
    issue, permanently, because `ahead_by == 0` cannot tell "this branch's
    own commits already landed in the base" apart from "this branch was cut
    from the base's tip and never advanced" (a premise refusal, a
    `needs-decomposition` exit, an advisory audit) — both are, from
    GitHub's compare API, simply "branch tip is an ancestor of the base",
    indistinguishable after the fact (quadraui#2539: a work leg's own
    zero-commit residue branch read as "merged" and blocked every later
    dispatch for the issue). Requiring a merged PR gives up the one rare
    case of a branch landed by a direct push with no PR at all, in exchange
    for never again confusing zero-commit residue with real, landed work.
    No matching branch at all, or any lookup failure, returns `False` ("not
    merged, don't refuse dispatch on this"), never `True`.
    """
    from coord import github_ops  # noqa: PLC0415

    if branch is not None:
        return github_ops.pr_is_merged(repo_github, branch)
    branches = [
        b
        for b in list_matching_remote_branches(repo_github, issue_number)
        if not _is_observer_leg_branch(b, issue_number)
    ]
    if not branches:
        return False
    return any(github_ops.pr_is_merged(repo_github, b) for b in branches)


def _repo_default_branch(repo_github: str) -> str | None:
    """The repo's default branch via the GH API, or None on any error."""
    from coord import github_ops

    try:
        data = json.loads(github_ops._gh("api", f"repos/{repo_github}"))
    except (RuntimeError, ValueError):
        return None
    val = data.get("default_branch") if isinstance(data, dict) else None
    return val if isinstance(val, str) and val else None


def _drop_merged_branches(repo_github: str, branches: list[str]) -> list[str]:
    """Filter out branches that are finished work, not an active claim.

    Two independent merge signals; either is sufficient to drop a branch:

    1. **`github_ops.pr_is_merged`** (#1150) — asks GitHub directly whether the
       branch's PR merged, keyed on the branch's *current* tip commit. This is
       the signal that matters when the repo **squash-merges** (#3103): a
       squash merge lands the PR's content as a brand-new commit on the
       default branch and never puts the branch's own commits on it, so
       ancestry (below) reads "not merged" *forever* even though the work
       landed hours or days ago — the exact bug that let a squash-merged
       Gate-A branch permanently block every later amendment on its epic.
    2. **`ahead_by == 0`** on `compare/{default}...{branch}` — the pre-#3103
       ancestry check. Still needed for a branch that merged without ever
       going through a PR (a direct fast-forward/merge push): `pr_is_merged`
       finds no PR at all in that case and fails open.

    Conservative on every uncertainty — unknown default branch, compare-API
    error, no merged PR found — keeps the branch as a claim (fail toward
    blocking duplicate work, never toward allowing it).
    """
    if not branches:
        return branches
    from coord import github_ops

    default_branch = _repo_default_branch(repo_github)
    kept: list[str] = []
    for b in branches:
        if default_branch and b == default_branch:
            continue
        if github_ops.pr_is_merged(repo_github, b):
            continue  # PR confirmed merged (survives squash merges, #3103)
        if default_branch:
            try:
                cmp = json.loads(
                    github_ops._gh(
                        "api", f"repos/{repo_github}/compare/{default_branch}...{b}"
                    )
                )
                ahead = cmp.get("ahead_by") if isinstance(cmp, dict) else None
            except (RuntimeError, ValueError):
                ahead = None
            if ahead == 0:
                continue  # fully merged by ancestry → not an active claim
        kept.append(b)  # still ahead, or merged-ness undetermined → keep
    return kept
