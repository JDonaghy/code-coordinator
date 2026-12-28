"""Pipeline v2 Phase 4 git model (#934, docs/PIPELINE_V2.md "Git model").

Resolves the *base branch* a milestone issue's work should branch off of,
a PR should diff/merge against, and a review should compare to — instead of
the flat ``repo.default_branch`` every dispatch/review/merge/reconcile call
site assumed before #934.

The model: a repo that opts in (sets ``Repo.develop_branch`` in
``coordinator.yml``) gets a ``develop`` integration branch; each milestone
gets its own ``feature/ms-NN`` branch off ``develop``; issues that belong to
that milestone (its GitHub Milestone, per ``coord.github_ops.get_issue``'s
``milestone`` field) branch off ``feature/ms-NN`` and merge back into it.
``feature/ms-NN`` itself only merges to ``develop`` via ``coord milestone
ship`` (Gate D, ``coord/commands/milestone.py``), gated on Gate B + Gate C.

**Opt-in, not a rewrite.** A repo that never sets ``develop_branch`` — or an
issue with no GitHub Milestone — resolves to exactly today's behavior
(``repo.default_branch or "main"``). This is deliberate: it's the guard
against breaking in-flight work on ``main`` the moment one repo adopts the
new model (#934's own "migration story" requirement). Every call site also
skips the milestone-number lookup entirely (no `gh` call at all) when the
repo hasn't set ``develop_branch`` — a repo that hasn't opted in pays zero
extra cost, network or otherwise.

Wired into the 5 call sites named in #934's scope: ``coord/dispatch.py``
(worker branch-from), ``coord/review.py`` (PR base + diff base),
``coord/merge_queue.py`` (merge target), ``coord/reconcile.py`` (retry /
stale-PR default-branch comparisons). Deliberately NOT wired (yet) into
``coord/commands/dispatch_workers.py``'s interactive dispatch surface
(``--review-of``/``--smoke-of``/``--fix-of``/``--merge-of``/etc.) — same
mechanical swap, much larger surface, left for a follow-up issue per #934's
own "expect to decompose further when picked up" guidance.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Sequence

from coord import github_ops

if TYPE_CHECKING:
    from coord.models import Board, Repo

__all__ = [
    "feature_branch_name",
    "resolve_base_branch",
    "resolve_base_branch_for_issue",
    "resolve_base_branch_for_issue_number",
    "ensure_feature_branch_exists",
    "fetch_issue_milestone_number",
    "StackPrereqFacts",
    "resolve_stacking_base",
    "gather_stack_prereq_facts",
    "resolve_stacking_for_dispatch",
]

# (repo_github, branch) -> exists on remote. Mirrors github_ops.branch_exists_on_remote.
BranchExistsFetch = Callable[[str, str], bool]
# (repo_github, branch) -> tip SHA. Mirrors github_ops.get_default_branch_head.
BranchShaFetch = Callable[[str, str], str]
# (repo_github, branch, sha) -> True on success. Mirrors a new github_ops.create_remote_branch.
BranchCreate = Callable[[str, str, str], bool]


def feature_branch_name(milestone_number: int) -> str:
    """The per-milestone feature branch name: ``feature/ms-NN``."""
    return f"feature/ms-{milestone_number}"


def resolve_base_branch(repo: "Repo", milestone_number: int | None) -> str:
    """The branch a milestone issue's work/review/merge should target.

    Returns ``feature_branch_name(milestone_number)`` only when *repo* has
    opted into the git model (``develop_branch`` set) **and** the issue
    belongs to a known milestone. Otherwise falls back to
    ``repo.default_branch or "main"`` — today's behavior, unchanged.

    Reads both attributes via ``getattr`` (default ``None``) rather than
    direct attribute access — some test doubles construct a minimal
    ``Repo``-shaped stand-in that predates ``develop_branch``, and a
    fail-open default (today's flat ``default_branch`` behavior) is exactly
    what a repo without the field should get anyway.
    """
    develop_branch = getattr(repo, "develop_branch", None)
    if develop_branch and milestone_number is not None:
        return feature_branch_name(milestone_number)
    return getattr(repo, "default_branch", None) or "main"


def fetch_issue_milestone_number(
    repo_github: str, issue_number: int, *, cache: dict | None = None,
) -> int | None:
    """Best-effort fetch of an issue's GitHub Milestone number.

    ``None`` when the issue has no milestone OR the fetch fails — **fail
    open**, mirroring ``coord.github_ops.work_is_terminal``: a transient
    ``gh`` error must never block a legitimate dispatch/review/merge/
    reconcile pass, it just falls back to :func:`resolve_base_branch`'s
    ``default_branch`` behavior for that one call.

    *cache* — optional ``dict`` keyed by ``(repo_github, issue_number)``,
    shared across a batch (e.g. one ``enqueue_approved_work`` pass), so a
    burst of entries for the same repo/issue costs one ``gh`` round-trip.
    Shared-module-level fetchers (``coord.review._fetch_issue_milestone_
    number`` and friends) delegate here rather than duplicating the ``gh``
    call, so every call site fails open the same way.

    Callers should only invoke this when the repo has opted into the git
    model (``repo.develop_branch`` set) — see each call site's own guard —
    so a repo that hasn't opted in never pays for this ``gh`` round-trip at
    all, not even a fail-open one.
    """
    key = (repo_github, issue_number)
    if cache is not None and key in cache:
        return cache[key]
    try:
        issue_data = github_ops.get_issue(repo_github, issue_number)
        milestone = issue_data.get("milestone") or {}
        result = milestone.get("number") if isinstance(milestone, dict) else None
    except Exception:  # noqa: BLE001 — fail-open: a transient gh error (incl.
        # subprocess.TimeoutExpired on a `gh` hang, json.JSONDecodeError on
        # truncated output — neither is a RuntimeError) must never abort a
        # whole dispatch/review/merge/reconcile batch pass over one bad
        # milestone lookup. Mirrors github_ops.get_branch_diff_size's broad
        # "fail open, unknown is not blocking" catch.
        result = None
    if cache is not None:
        cache[key] = result
    return result


def resolve_base_branch_for_issue(repo: "Repo", issue_data: dict) -> str:
    """Like :func:`resolve_base_branch`, deriving the milestone from a
    ``coord.github_ops.get_issue()``-shaped dict (its ``milestone`` field —
    ``None`` or ``{"number": ..., "title": ...}``).

    Callers that already fetched the issue (nearly every call site in
    ``dispatch.py``/``review.py``/``merge_queue.py``/``reconcile.py`` does,
    for the title/body) get milestone-awareness for free — no extra GitHub
    call, no new field threaded through ``Assignment``/DB persistence.
    """
    milestone = issue_data.get("milestone") or {}
    milestone_number = milestone.get("number") if isinstance(milestone, dict) else None
    return resolve_base_branch(repo, milestone_number)


def resolve_base_branch_for_issue_number(
    repo: "Repo", repo_github: str, issue_number: int, *, cache: dict | None = None,
) -> str:
    """Like :func:`resolve_base_branch_for_issue`, but for a call site that
    only has an issue *number* rather than an already-fetched issue dict.

    #1479-review: unifies "does this repo opt into the git model, and if so
    which milestone/base branch does this issue resolve to" for call sites
    that hadn't already fetched the full issue payload —
    ``coord.merge_queue.enqueue_approved_work`` and
    ``coord.state._stamp_test_staleness_anchor`` each reimplemented this
    guard-then-lookup slightly differently before this helper existed
    (one via :func:`fetch_issue_milestone_number` directly, the other via
    :func:`resolve_base_branch_for_issue` plus a raw ``get_issue`` call). A
    single implementation means the two can't silently drift apart.

    Skips the milestone lookup entirely (no ``gh`` call at all) when the repo
    hasn't opted into the git model (``repo.develop_branch`` unset) —
    mirrors :func:`resolve_base_branch`'s own zero-extra-cost guarantee for
    repos that haven't adopted it. *cache* is forwarded unchanged to
    :func:`fetch_issue_milestone_number` for batch call sites that want to
    dedupe repeated lookups across a pass.
    """
    if not getattr(repo, "develop_branch", None):
        return getattr(repo, "default_branch", None) or "main"
    milestone_number = fetch_issue_milestone_number(repo_github, issue_number, cache=cache)
    return resolve_base_branch(repo, milestone_number)


def ensure_feature_branch_exists(
    repo: "Repo",
    milestone_number: int,
    *,
    exists: BranchExistsFetch = github_ops.branch_exists_on_remote,
    get_sha: BranchShaFetch = github_ops.get_default_branch_head,
    create: BranchCreate = github_ops.create_remote_branch,
) -> str:
    """Idempotently create ``feature/ms-NN`` off ``repo.develop_branch`` if
    it doesn't already exist on the remote. Returns the branch name.

    Raises ``ValueError`` if *repo* hasn't opted into the git model
    (``develop_branch`` unset) — callers should only invoke this after
    confirming ``repo.develop_branch`` is set (mirrors the guard in
    :func:`resolve_base_branch`). Raises ``RuntimeError`` if *create* reports
    failure (e.g. ``github_ops.create_remote_branch`` returning ``False`` on
    a permissions error, transient API failure, or branch-protection
    rejecting a direct ref-create) — callers must not treat the returned
    branch name as guaranteed to exist on the remote unless this call
    returns normally.
    """
    if not repo.develop_branch:
        raise ValueError(
            f"repo {repo.name!r} has no develop_branch configured — "
            "cannot create a feature branch for it"
        )
    branch = feature_branch_name(milestone_number)
    if exists(repo.github, branch):
        return branch
    sha = get_sha(repo.github, repo.develop_branch)
    if not create(repo.github, branch, sha):
        # github_ops.create_remote_branch catches its own RuntimeError and
        # returns False on failure rather than raising (permissions,
        # transient API error, a race, branch-protection requiring a PR
        # instead of a direct ref-create) — check the return value and raise
        # here so callers (e.g. milestone_dispatch.dispatch_entry's
        # `except (ValueError, RuntimeError)`) actually catch it, instead of
        # silently returning a branch name that doesn't exist on the remote.
        raise RuntimeError(
            f"failed to create feature branch {branch!r} for repo "
            f"{repo.name!r} off {repo.develop_branch!r}"
        )
    return branch


# ── Branch stacking (#4489/#4497) ───────────────────────────────────────────
#
# When a drive-queue row's only unmet hard `after=` pre-req (or inferred
# overlap edge, #2247) is itself in flight — a pushed branch, an open PR, and
# an approving review covering its CURRENT head — and the repo has opted
# into `pipeline.stacking` (`coord.config.StackingConfig`), the row's Work
# leg branches from that pre-req's branch instead of the repo's own
# base/milestone branch, rather than waiting for it to land. One level only:
# a pre-req that is itself stacked on another parent is never chained.


@dataclass(frozen=True)
class StackPrereqFacts:
    """Live facts about ONE ``after=`` edge, answering #4497's "is this a
    legitimate stacking parent" question for :func:`resolve_stacking_base`.

    :attr:`in_flight_approved` is the parent issue's acceptance criterion
    spelled out verbatim: a pushed branch (``branch``), an open PR
    (``pr_open``), and an approving review that covers the branch's
    CURRENT head (``approved``) — see :func:`gather_stack_prereq_facts`
    for how each is sourced. ``already_stacked`` is #4489's "one level
    only" guard: the dep is itself stacked on ANOTHER parent
    (``coord.drive_queue.QueueEntry.stacked_on`` non-empty), so stacking
    on it would chain two levels — this feature explicitly refuses that
    shape in favor of falling back to today's wait-for-merge behavior.
    """

    repo: str
    issue: int
    branch: str = ""
    head_sha: str = ""
    pr_open: bool = False
    approved: bool = False
    already_stacked: bool = False

    @property
    def in_flight_approved(self) -> bool:
        return bool(self.branch and self.pr_open and self.approved)

    @property
    def label(self) -> str:
        """``<repo>#<issue>@<sha>`` — the #4496 ``stacked_on`` seam value
        for a row/Assignment whose Work leg branches from this candidate."""
        return f"{self.repo}#{self.issue}@{self.head_sha}"


def resolve_stacking_base(
    *,
    unmet_after: Sequence[str],
    facts_for: Callable[[str], "StackPrereqFacts | None"],
) -> "StackPrereqFacts | None":
    """The ONE pre-req a row's Work leg should stack its branch on, or
    ``None`` to keep today's repo-base/milestone-branch behavior
    (#4489/#4497's one-level-only stacking resolution).

    Fires only for the narrow shape #4489 describes: *unmet_after* names
    EXACTLY one still-unsatisfied edge — zero means there's nothing to
    stack on (the row can already launch from the base branch outright,
    through the ordinary pre-req resolution), and more than one means it
    is not obvious which parent to stack on, so this defers to today's
    wait-for-every-prereq behavior rather than guessing — and that edge's
    own :class:`StackPrereqFacts` (*facts_for*) must report
    :attr:`~StackPrereqFacts.in_flight_approved` and must NOT be
    :attr:`~StackPrereqFacts.already_stacked` (one level only).

    A *facts_for* that returns ``None`` for the one candidate (the caller
    found no row/branch/PR for it at all) reads as "does not qualify",
    same as any other failing check — this never raises.
    """
    if len(unmet_after) != 1:
        return None
    facts = facts_for(unmet_after[0])
    if facts is None or facts.already_stacked or not facts.in_flight_approved:
        return None
    return facts


def _parse_dep_key(key: str) -> tuple[str, int] | None:
    """Inverse of ``coord.drive_queue.entry_key``'s ``"repo#N"`` format,
    duplicated here (rather than imported) to keep this module a leaf
    dependency of ``coord.drive_queue`` — the same "deliberately NOT
    wired" posture this module's own docstring already takes toward
    heavier call sites. Splits on the LAST ``#`` so a repo name containing
    one still parses.
    """
    repo, sep, num = str(key).rpartition("#")
    if not sep or not repo or not num.isdigit():
        return None
    return repo, int(num)


def gather_stack_prereq_facts(
    dep_key: str,
    *,
    repo_github_for: Callable[[str], str | None],
    board: "Board | None",
) -> "StackPrereqFacts | None":
    """Live ``<repo>#<issue>`` facts for ONE ``after=`` edge (#4497).

    Best-effort / fail-open, the same posture as this module's own
    :func:`fetch_issue_milestone_number`: any read failure (an unparseable
    *dep_key*, no ``github`` slug on file for the dep's repo, no work
    assignment on *board* yet, a ``gh`` error) reads as "not a stackable
    parent" — which only means the row this feeds falls back to
    dispatching from the repo base/milestone branch, never a false stack.

    The dep's pushed branch is read off the latest
    :data:`~coord.models.WORK_LIKE_TYPES` assignment on *board* for that
    issue (*board* is ``coord.models.Board``-shaped — ``.active``/
    ``.completed`` — the SAME pool :func:`coord.merge_queue.
    scan_approved_reviews` walks), never guessed from a branch-naming
    convention. "Approved" is answered by :func:`coord.merge_queue.
    head_already_approved` — the ONE function a dispatch-side gate and the
    merge gate both already use for "is this exact head approved" (#2096)
    — so this can never disagree with the merge gate about the same
    commit.
    """
    from coord.models import WORK_LIKE_TYPES, effective_issue_number  # noqa: PLC0415
    from coord.state import get_drive_queue_entry  # noqa: PLC0415

    parsed = _parse_dep_key(dep_key)
    if parsed is None:
        return None
    dep_repo, dep_issue = parsed

    try:
        dep_row = get_drive_queue_entry(dep_repo, dep_issue)
    except Exception:  # noqa: BLE001 — best-effort; unreadable row reads as "not stacked"
        dep_row = None
    if dep_row and dep_row.get("stacked_on"):
        return StackPrereqFacts(repo=dep_repo, issue=dep_issue, already_stacked=True)

    if board is None:
        return None
    dep_repo_github = repo_github_for(dep_repo)
    if not dep_repo_github:
        return None

    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    candidates = [
        a
        for a in pool
        if getattr(a, "repo_name", None) == dep_repo
        and getattr(a, "type", None) in WORK_LIKE_TYPES
        and effective_issue_number(a) == dep_issue
        and getattr(a, "branch", None)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda a: getattr(a, "dispatched_at", None) or 0.0)
    assignment = candidates[-1]
    branch = assignment.branch

    try:
        pr = github_ops.find_pr_for_branch(dep_repo_github, branch)
    except Exception:  # noqa: BLE001 — fail open: no confirmed open PR
        pr = None
    if not pr:
        return None

    try:
        head_sha = github_ops.get_branch_sha(dep_repo_github, branch)
    except Exception:  # noqa: BLE001
        head_sha = None
    if not head_sha:
        return None

    from coord.merge_queue import head_already_approved  # noqa: PLC0415 — avoid import cycle

    approved = head_already_approved(
        board,
        assignment_id=assignment.assignment_id or "",
        branch=branch,
        branch_head_sha=head_sha,
    )
    return StackPrereqFacts(
        repo=dep_repo,
        issue=dep_issue,
        branch=branch,
        head_sha=head_sha,
        pr_open=True,
        approved=approved,
        already_stacked=False,
    )


def resolve_stacking_for_dispatch(
    after: Sequence[str],
    *,
    repo_github_for: Callable[[str], str | None],
    board: "Board | None",
    issue_is_landed: Callable[[str, int], bool] | None = None,
) -> "StackPrereqFacts | None":
    """#4497's dispatch-time stacking entry point.

    Re-derives — LIVE, independent of whatever the drive-queue tick
    itself decided several minutes earlier — whether exactly one of
    *after*'s edges (a row's hard pre-reqs plus any #2247 inferred
    overlap edges, unfiltered) is still unmet and qualifies as a stacking
    parent. Mirrors :func:`resolve_base_branch`'s own "re-derive fresh at
    dispatch time, never trust a threaded decision" posture —
    ``coord.dispatch.dispatch`` calls this itself rather than trusting
    whatever the queue tick's own (cache-based) pre-check decided.

    *issue_is_landed* defaults to a live ``gh issue view`` closed check
    (fail OPEN to "not landed" on any error, including no ``github`` slug
    on file for that dep's repo — a transient failure can only push this
    row back to today's ordinary wait-for-merge behavior, never a false
    stack); injectable for tests.
    """
    if not after:
        return None

    def _default_issue_is_landed(repo_name: str, issue_number: int) -> bool:
        repo_github = repo_github_for(repo_name)
        if not repo_github:
            return False
        try:
            issue_data = github_ops.get_issue(repo_github, issue_number)
        except Exception:  # noqa: BLE001 — fail open: unknown reads as "still open/unmet"
            return False
        return str((issue_data or {}).get("state") or "").upper() == "CLOSED"

    check = issue_is_landed or _default_issue_is_landed

    def _dep_unmet(dep_key: str) -> bool:
        parsed = _parse_dep_key(dep_key)
        if parsed is None:
            # Can't resolve this edge at all — count it as unmet so it
            # can never be silently dropped from the total, which could
            # otherwise let a DIFFERENT, resolvable edge look like the
            # row's only holdout.
            return True
        try:
            return not bool(check(*parsed))
        except Exception:  # noqa: BLE001 — fail open: unknown reads as "still unmet"
            return True

    unmet = [dep for dep in after if _dep_unmet(dep)]
    if len(unmet) != 1:
        return None
    return resolve_stacking_base(
        unmet_after=unmet,
        facts_for=lambda dep: gather_stack_prereq_facts(
            dep, repo_github_for=repo_github_for, board=board,
        ),
    )
