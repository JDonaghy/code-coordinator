"""Board-doctor follow-through for ``merged-partial`` drive-queue rows.

A ``merged-partial`` row is an issue whose PR merged while its worker
declared ``ISSUE_RESOLUTION: partial`` — the code landed, but the issue's
own problem is not fully solved, so the issue stays open. Left alone, that
row sits forever with nobody owning the remainder. This module is the
disposition that resolves it:

1. **Plan leg.** :func:`build_plan_leg_prompt` composes a read-only prompt
   (issue body, the merged PR's review findings and ``ISSUE_RESOLUTION``
   text, the merged diff, the parent epic body, the target repo's
   CLAUDE.md). The injected *plan_leg* callable runs it and returns raw
   text; :func:`parse_plan` reads the JSON plan out of it.
2. **Validate.** :func:`validate_plan` rejects a plan that exceeds the
   per-issue cap, names an undeclared ``after`` target, cites an epic or
   milestone that does not exist, proposes a cross-backend issue for a repo
   with a one-backend-per-issue rule, or is internally inconsistent. A
   rejected plan alerts and writes nothing.
3. **Write.** Through the injected :class:`FollowThroughWriter`: create each
   follow-up (carrying :data:`FOLLOWTHROUGH_MARKER`), link it under the epic
   with its ``after`` edges, append it to the epic's ``## Work order``
   (existing rows preserved), then close the original with a comment
   listing what landed and each successor. A plan whose every item is
   ``verified_still_missing: false`` just closes with that evidence.
4. **Record.** Every disposition is appended to the board-doctor decision
   log (:func:`coord.state.record_board_doctor_decision`), which
   ``coord drive-queue sweep`` already reports from.

Depth limit: an issue whose body already carries
:data:`FOLLOWTHROUGH_MARKER` is itself a follow-through product. If it
merges partial again the disposition pages a human instead of recursing,
and never dispatches a plan leg for it.

:func:`run_followthrough` is pure with respect to its seams — the plan leg,
the writer, the alert/page sinks and the recorder are all parameters — so
the whole flow is testable with fakes and no network.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time as _time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Protocol, Sequence

from coord.milestone_order import (
    WorkOrder,
    WorkOrderError,
    WorkOrderNode,
    parse_sub_issues,
    parse_work_order,
    render_work_order,
    replace_work_order_section,
)
from coord.models import coordinator_doc_overlap
from coord.preflight_size import detect_cross_backend_scope
from coord.upstream_gaps import UPSTREAM_GAP_MARKER, parse_upstream_markers

#: Process-wide kill switch: set to any non-empty value to disable the
#: disposition regardless of config.
NO_FOLLOWTHROUGH_ENV_VAR = "COORD_BOARD_DOCTOR_NO_FOLLOWTHROUGH"

#: Per-issue follow-up budget used when no config value is supplied.
DEFAULT_FOLLOWUP_CAP = 5

#: Hidden marker stamped into every follow-up body this disposition files.
#: Its presence on a ``merged-partial`` issue is what trips the depth limit.
FOLLOWTHROUGH_MARKER = "<!-- coord:followthrough-of={issue} -->"
_FOLLOWTHROUGH_MARKER_RE = re.compile(r"<!--\s*coord:followthrough-of=#?(\d+)\s*-->")

ACTION_FILED = "followthrough-filed"
ACTION_ALL_LANDED = "followthrough-all-landed"
ACTION_REJECTED = "followthrough-rejected"
ACTION_DEPTH_PAGED = "followthrough-depth-paged"
ACTION_WRITE_FAILED = "followthrough-write-failed"
ACTION_PLAN_FAILED = "followthrough-plan-failed"
#: Nothing was filed because an already-open PR carries a GitHub closing
#: keyword for the parent — remediation is already in flight.
ACTION_ALREADY_COVERED = "followthrough-already-covered"
#: A dry-run PREVIEW only (#4079c, reworked #4457): *partial*'s resolution
#: text carries a `BLOCKED_ON_UPSTREAM` marker and the gap(s) would be
#: filed/linked, but `dry_run` never calls `process_upstream_gaps` (a
#: write) to get the real upstream issue number(s) to inject, so there is
#: nothing to validate a real plan against either. A real (non-dry-run)
#: run never returns this: once every gap is confirmed filed/linked it
#: falls through into the ordinary plan-leg/validate/write flow and
#: resolves as :data:`ACTION_FILED` (or whatever that flow itself
#: produces) like any other remainder — the parent is no longer left open
#: forever as a tracker. A row whose LATEST decision-log entry already
#: reads this action from before that rework (see :func:`upstream_parked_
#: keys`) is not special-cased either: the next sweep that reaches it
#: just runs the same flow and retires the row.
ACTION_UPSTREAM_PARKED = "followthrough-upstream-parked"
#: At least one `BLOCKED_ON_UPSTREAM` marker in the resolution text was NOT
#: confirmed filed/linked (or confirmed not real, #4367) by
#: `process_upstream_gaps` — a per-gap failure (`status in {"error",
#: "unknown-repo"}`, or any status that did not come back with either a real
#: upstream issue number or a `"not-a-gap"` verification) means there is
#: nothing durable backing a "parked behind it" claim. Alerted, not recorded
#: as :data:`ACTION_UPSTREAM_PARKED` — leaving the row eligible for a fresh
#: attempt on the next sweep rather than silently stuck "already parked"
#: behind a gap that was never actually filed.
ACTION_UPSTREAM_PARK_FAILED = "followthrough-upstream-park-failed"
#: Minted when `run_followthrough`'s own *already_rejected_unchanged*
#: argument is ``True`` (seeded by the caller, `coord.board_doctor.
#: run_followthrough_sweep`, from `_load_rejected_followthrough_signature`'s
#: durable decision-log read-back compared against
#: :func:`followthrough_signature` of the CURRENT row): the previous
#: disposition for this key was :data:`ACTION_REJECTED` and the issue's
#: title/body/resolution text have not changed since (see
#: :func:`followthrough_signature`'s own docstring for what it does and
#: does not cover), so this does not dispatch a fresh plan leg at all
#: (#4215: every hourly sweep re-running a full
#: ~20-minute plan leg for a row nothing about has changed, each producing
#: the identical rejection, is pure waste). Never recorded to the durable
#: decision log — doing so would overwrite the :data:`ACTION_REJECTED`
#: entry this check itself reads back, making the row invisible to it on
#: the next sweep.
ACTION_REJECTED_UNCHANGED = "followthrough-rejected-unchanged"

_ISSUE_REF_RE = re.compile(r"^#?(\d+)$")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL)

#: Marker prefix for the one ``evidence`` string that carries a
#: ``followthrough-write-failed`` disposition's resumable state — the
#: validated plan plus which of its follow-ups already have a confirmed
#: issue number. ``evidence`` is the only free-form, JSON-round-tripping
#: field :func:`coord.state.record_board_doctor_decision` actually persists
#: from the dict :func:`Disposition.as_record` builds (every other key
#: there — ``follow_ups``, ``plan_leg_assignment_id``, ``queued``,
#: ``reasons`` — is read straight back out of the in-memory dict by this
#: module's own tests, but dropped on the floor by the real SQL writer,
#: which only has fixed columns for ``queue``/``key``/``cause``/``tier``/
#: ``action``/``count``/``escalated``/``confidence``/``evidence_json``/
#: ``outcome``/``recorded_at``). Piggybacking on ``evidence`` — rather than
#: adding a new column — keeps this a same-file change: `coord.board_doctor.
#: _load_pending_followthrough` reads it back via the existing
#: :func:`coord.state.board_doctor_decisions`, exactly like the diagnostic
#: evidence strings :func:`coord.board_doctor.merged_partial_rows` already
#: writes into the same field.
PENDING_FOLLOWTHROUGH_EVIDENCE_PREFIX = "pending-followthrough-json="

#: Marker prefix for the one ``evidence`` string that carries a
#: ``followthrough-rejected`` disposition's own :func:`followthrough_
#: signature` (#4215) — piggybacked onto ``evidence`` for the identical
#: reason :data:`PENDING_FOLLOWTHROUGH_EVIDENCE_PREFIX` is: the real SQL
#: writer keeps no dedicated column for it. `coord.board_doctor.
#: _load_rejected_followthrough_signature` reads it back the same way
#: `_load_pending_followthrough` reads the pending-write payload.
REJECTED_SIGNATURE_EVIDENCE_PREFIX = "rejected-signature="

#: Prefix for the one ``reasons``/``evidence`` string a
#: :data:`ACTION_UPSTREAM_PARKED` disposition appends per gap that actually
#: named a real upstream issue (#4450) — a ``not-a-gap`` outcome has none,
#: so no such string is appended for it. :func:`upstream_parked_refs` reads
#: it back the same way :func:`upstream_parked_keys` reads the durable
#: ``action`` column: `coord.drive_queue.merged_partial_remainder_upstream_
#: park_ref` is the one place that needs the REF, not just the boolean
#: `upstream_parked_keys` already answers, so the dispatcher's own hold
#: message can name the remedy instead of just "not yet filed" (#4268
#: review).
UPSTREAM_PARKED_REF_PREFIX = "parked on upstream "


class PlanError(ValueError):
    """The plan leg's output could not be read as a follow-through plan."""


@dataclass(frozen=True)
class PartialMerge:
    """Everything the plan leg and the validator need about one row.

    ``repo_name`` is the LOCAL `coordinator.yml` repo name — the identity
    used for drive-queue/board bookkeeping (disposition keys, auto-queue
    entries, machine routing). ``github_repo`` is the GitHub ``owner/repo``
    slug, which every GitHub-side read/write must use instead
    (:mod:`coord.github_ops` takes the slug, never the local name — the two
    differ for most repos in this fleet). Use :attr:`github_slug`, never
    ``github_repo`` directly, since it falls back to ``repo_name`` when
    unset.
    """

    repo_name: str
    issue_number: int
    title: str
    body: str
    resolution_text: str = ""
    review_findings: str = ""
    merged_diff: str = ""
    pr_number: int | None = None
    epic_number: int | None = None
    epic_body: str = ""
    milestone: str | None = None
    claude_md: str = ""
    github_repo: str = ""
    #: Candidate parent epics to try when the native sub-issue relationship
    #: (:attr:`epic_number`) comes back unset (#4319): a row's parent is
    #: not always linked through that live relation, even when it is
    #: unambiguously a child of one of these on GitHub — declared in the
    #: candidate's own ``## Sub-issues``/``## Work order`` checklist, or
    #: (failing that) the row's milestone's sole tracking (``epic``-labelled)
    #: issue. See :func:`resolve_parent_epic`, which consumes this field;
    #: the real production builder (`coord.board_doctor.build_partial_
    #: merge`) populates it from the row's milestone when the native lookup
    #: finds nothing. Empty for every existing caller/test, which keeps
    #: :attr:`epic_number` the sole source of truth for them, unchanged.
    epic_candidates: tuple["EpicCandidate", ...] = ()

    @property
    def github_slug(self) -> str:
        """The ``owner/repo`` slug every :class:`FollowThroughWriter` call
        for this row must use. Falls back to :attr:`repo_name` when
        ``github_repo`` is unset, which keeps every existing caller/test
        that already treats the local name as the slug unchanged."""
        return self.github_repo or self.repo_name


@dataclass(frozen=True)
class EpicCandidate:
    """One candidate parent epic for :func:`resolve_parent_epic` — a number
    plus enough of its own body text to check ``## Sub-issues``/``##
    Work order`` membership. See :attr:`PartialMerge.epic_candidates`."""

    number: int
    body: str


def resolve_parent_epic(partial: PartialMerge) -> PartialMerge:
    """Fill in *partial*'s :attr:`~PartialMerge.epic_number`/``epic_body``
    from :attr:`~PartialMerge.epic_candidates` when the native sub-issue
    lookup found nothing (#4319).

    Returns *partial* unchanged when :attr:`PartialMerge.epic_number` is
    already set, or when there are no candidates to try — the existing,
    already-covered behaviour for every caller that never populates
    ``epic_candidates``.

    Tries, in order:

    1. A candidate whose own ``## Sub-issues``/``## Work order`` checklist
       already declares *partial*'s issue number — the row IS that
       candidate's child, just not through the live sub-issue relation.
    2. Failing that, and only when there is EXACTLY ONE candidate, that
       sole candidate — in production this is the row's milestone's sole
       ``epic``-labelled tracking issue, the fallback the issue describes
       as "failing that, its milestone's tracking epic". With several
       candidates and no checklist match, which one is actually the
       parent's epic is ambiguous — silently picking
       ``epic_candidates[0]`` (whatever order the caller's own lookup
       returned them in) could file follow-ups under the wrong epic, so
       this falls back to the old no-epic behaviour instead.

    A candidate whose body does not parse as either checklist is skipped
    for step 1 rather than raising — this is advisory best-effort lookup,
    not a hard dependency; :func:`validate_plan` still rejects outright
    when the chosen epic's own ``## Work order`` fails to parse.
    """
    if partial.epic_number is not None or not partial.epic_candidates:
        return partial
    for candidate in partial.epic_candidates:
        for parser in (parse_sub_issues, parse_work_order):
            try:
                order = parser(candidate.body)
            except WorkOrderError:
                continue
            if partial.issue_number in order.issue_numbers:
                return replace(partial, epic_number=candidate.number, epic_body=candidate.body)
    if len(partial.epic_candidates) == 1:
        sole = partial.epic_candidates[0]
        return replace(partial, epic_number=sole.number, epic_body=sole.body)
    return partial


def followthrough_signature(partial: PartialMerge) -> str:
    """A content hash of *partial*'s title, body and resolution text —
    the fields a ``merged-partial`` row's remainder is judged against.

    Two calls, same issue, return the same signature iff none of those
    fields changed — the "has the issue changed" question
    :func:`run_followthrough`'s own *already_rejected_unchanged* answers
    before ever re-dispatching a plan leg a previous sweep already got
    :data:`ACTION_REJECTED` for. Deliberately excludes ``epic_body``/
    ``milestone``/``claude_md``/``pr_number``: none of those describe the
    REMAINDER itself, so none of them re-opening the question is correct —
    only the issue's own content should.

    Does NOT cover ``merged_diff``/``review_findings``: the only
    production builder, :func:`coord.board_doctor.build_partial_merge`,
    leaves both unset (resolving the merging PR needs the merge-queue's
    heavier machinery, which that entry point does not have cheaply in
    hand — see its own docstring), so in production both are always the
    empty string and hashing them would add nothing. A caller that DOES
    populate either must re-dispatch itself when they change; this
    function has no way to observe that for them.
    """
    payload = "\x00".join((partial.title, partial.body, partial.resolution_text))
    return hashlib.sha256(payload.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(frozen=True)
class RemainingItem:
    item: str
    verified_still_missing: bool
    evidence: str = ""


@dataclass(frozen=True)
class FollowUp:
    """One proposed successor issue.

    ``after`` entries are ``"#N"`` (an issue already declared in the epic's
    ``## Work order``), the ``key`` of an EARLIER follow-up in the same
    plan — the ordering requirement keeps the new edges acyclic — or a
    cross-repo ``"repo#N"`` ref (never plan-leg authored; `run_followthrough`
    injects one per confirmed `BLOCKED_ON_UPSTREAM` gap after parsing the
    plan, see its own `process_upstream_gaps` paragraph) naming an upstream
    issue this follow-up must wait on. The three are told apart by shape —
    see `_cross_repo_after_ref`.
    """

    key: str
    title: str
    body: str
    epic: int | None = None
    milestone: str | None = None
    after: tuple[str, ...] = ()
    capability: str | None = None
    machine: str | None = None
    files: tuple[str, ...] = ()
    #: An existing open issue/PR (``"#N"``) that already covers this
    #: slice, per the plan leg's own verification. When set, the write step
    #: links/orders *that* issue instead of filing a duplicate — the
    #: structured counterpart to a plan leg merely SAYING so in a
    #: follow-up's prose `body`, which the writer does not read.
    already_covered_by: str | None = None


@dataclass(frozen=True)
class FollowThroughPlan:
    items: tuple[RemainingItem, ...] = ()
    follow_ups: tuple[FollowUp, ...] = ()

    @property
    def all_landed(self) -> bool:
        return not any(i.verified_still_missing for i in self.items)


@dataclass(frozen=True)
class PendingFollowThrough:
    """Resumable state for a parent row whose previous disposition
    created some follow-ups durably but did not finish (#4007): the plan
    that was already read, validated and rendered, plus which of its
    `key`s already have a confirmed issue number. A later run reuses this
    instead of dispatching a fresh plan leg and re-creating what already
    exists — see :func:`run_followthrough`'s `coverage` parameter."""

    plan: FollowThroughPlan
    follow_up_keys: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class FollowThroughCoverage:
    """Pre-existing coverage for a parent row, checked BEFORE planning
    (#4007).

    ``covering_pr`` is an open PR number whose body already carries a
    GitHub closing keyword for the parent issue — remediation is already
    in flight, so :func:`run_followthrough` files nothing and does not
    even dispatch a plan leg. ``pending`` is this parent's own unfinished
    attempt (see :class:`PendingFollowThrough`) — resuming it skips the
    plan leg and every already-filed `create_issue`, retrying only the
    link/epic-splice/close steps that did not confirm last time.
    """

    covering_pr: int | None = None
    pending: PendingFollowThrough | None = None


@dataclass(frozen=True)
class PlanLegResult:
    """What the injected plan leg returns: its assignment id and raw output."""

    assignment_id: str
    output: str


@dataclass
class Disposition:
    repo_name: str
    issue_number: int
    action: str
    dry_run: bool = False
    plan_leg_assignment_id: str | None = None
    follow_ups: list[int] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    rendered_plan: str = ""
    #: Plan key → filed issue number, for every follow-up created so far
    #: (including one reused from a resumed, previously-recorded attempt).
    follow_up_keys: dict[str, int] = field(default_factory=dict)
    #: Plan key → existing issue number, for every follow-up the plan
    #: itself named `already_covered_by` rather than asking to file (#4007).
    deduped: dict[str, int] = field(default_factory=dict)
    #: Filed issue number → pinned machine ("" = left to `coord drive`) for
    #: every follow-up the auto-queue step enqueued.
    queued: dict[int, str] = field(default_factory=dict)
    #: The plan this disposition acted on (``None`` before one is read or
    #: resumed) — serialized into `as_record`'s `evidence` so a write
    #: failure's resumable state survives into the durable log (#4007).
    plan: FollowThroughPlan | None = None
    #: The decision log's `cause` column (#4038). Defaults to
    #: ``"merged-partial"`` — every caller before #4038 built this
    #: dataclass for exactly one cause (`coord.board_doctor.
    #: CAUSE_MERGED_PARTIAL`'s own string value, duplicated here as a raw
    #: literal rather than imported since `coord.board_doctor` imports
    #: THIS module, not the other way round) — so an existing caller that
    #: never sets this field records byte-for-byte what it always did.
    #: :func:`run_refile` is the one other caller, and passes
    #: ``"branch-merged-guard"`` (`coord.board_doctor.
    #: CAUSE_BRANCH_MERGED_GUARD`'s own string value, same reason).
    cause: str = "merged-partial"
    #: :func:`followthrough_signature` of the row this disposition
    #: rejected (``None`` for every other action) — serialized into
    #: `as_record`'s `evidence` so a later sweep can tell "nothing about
    #: this row has changed since the rejection" without re-reading
    #: *partial* itself (#4215).
    rejected_signature: str | None = None

    def as_record(self) -> dict[str, Any]:
        evidence = list(self.reasons)
        if self.action == ACTION_WRITE_FAILED and self.plan is not None:
            evidence.append(
                PENDING_FOLLOWTHROUGH_EVIDENCE_PREFIX
                + json.dumps({
                    "plan": _plan_to_jsonable(self.plan),
                    "follow_up_keys": {str(k): v for k, v in self.follow_up_keys.items()},
                })
            )
        if self.action == ACTION_REJECTED and self.rejected_signature is not None:
            evidence.append(REJECTED_SIGNATURE_EVIDENCE_PREFIX + self.rejected_signature)
        return {
            "queue": "drive-queue",
            "key": f"{self.repo_name}#{self.issue_number}",
            "cause": self.cause,
            "action": self.action,
            "dry_run": self.dry_run,
            "plan_leg_assignment_id": self.plan_leg_assignment_id,
            "follow_ups": list(self.follow_ups),
            "follow_up_keys": {str(k): v for k, v in self.follow_up_keys.items()},
            "deduped": {str(k): v for k, v in self.deduped.items()},
            "queued": {str(k): v for k, v in self.queued.items()},
            "reasons": list(self.reasons),
            "evidence": evidence,
        }


class FollowThroughWriter(Protocol):
    """The GitHub-side writes this disposition performs."""

    def create_issue(
        self, repo_name: str, *, title: str, body: str, milestone: str | None,
        labels: Sequence[str] = (),
    ) -> int: ...

    def add_child(
        self, repo_name: str, *, epic: int, child: int, after: Sequence[int],
    ) -> None: ...

    def get_issue_body(self, repo_name: str, number: int) -> str: ...

    def set_issue_body(self, repo_name: str, number: int, body: str) -> None: ...

    def close_issue(self, repo_name: str, number: int, *, comment: str) -> None: ...

    #: #4038: a pointer comment that does NOT close anything — `run_refile`
    #: posts the refile's `#N` onto the original issue, which stays open
    #: until the refile itself is observed closed (see
    #: :func:`coord.board_doctor.run_pending_refile_close_sweep`).
    def comment_issue(self, repo_name: str, number: int, *, body: str) -> None: ...


@dataclass
class GitHubFollowThroughWriter:
    """Real :class:`FollowThroughWriter` over the GitHub-backed
    issue-tracker seam (:mod:`coord.github_ops`) — never `gh` directly
    (#3945). ``add_child`` links the live GitHub sub-issues relationship
    (:func:`coord.github_ops.add_sub_issue`); the ``after`` ordering itself
    is recorded separately, in the epic body's own checklist
    (:func:`_write_follow_ups`/:func:`_splice_epic_checklists`), since the
    sub-issues API has no concept of inter-child ordering.

    Every write here reads its own result back and raises when the read
    disagrees with what was requested — a clean `gh`/REST return only
    proves the request was issued, not that it landed (the same rule
    `coord.merge_queue.process` applies to its own post-`close_issue`
    check). The caller (:func:`run_followthrough`) already treats any
    exception from a write as a failure to alert on, so an unconfirmed
    write surfaces exactly the same way a `gh` error would.

    ``add_child``'s read-back retries with a backoff — a clean
    ``add_sub_issue`` return whose immediate read-back still sees the
    child's parent unset is more likely read-after-write lag on GitHub's
    own API than a real failure — before concluding the link truly did
    not take. #4215: 5 attempts (was 3) — the live incident this guards
    against still read unlinked after 3 (~3s of backoff) before GitHub's
    own read-after-write finally caught up.

    #4368: that fast loop still isn't enough — two live incidents now
    (#4215's and a later one) both show the write landing well outside
    its ~10s total window, one of them confirmed correct minutes later
    via a direct API check after the sweep had already given up. Once
    the fast loop exhausts, ``add_child`` takes one more, fully
    independent fresh read after a much longer pause
    (*final_confirm_delay_seconds*) before concluding the link truly
    never landed — a single long-shot check, not another bounded retry
    loop, so a write that is simply slow still reads as success instead
    of paging a human over nothing. Set *final_confirm_delay_seconds* to
    0 to disable it and fail as soon as the fast loop exhausts.
    *sleep*/*readback_attempts*/*final_confirm_delay_seconds* are
    injectable for tests.

    #4378: every parent read here, including the duplicate-link ("already
    a sub-issue of this parent") recovery below ``add_sub_issue``'s 422,
    goes through :func:`coord.github_ops.get_issue_parent`, which reads
    GitHub's GraphQL ``parent`` field rather than REST (REST's
    ``GET /issues/{n}`` never actually carries a ``parent`` field, so an
    earlier version of this check read ``None`` for every issue,
    including ones linked well before the attempt that hit the 422).
    """

    sleep: Callable[[float], None] = _time.sleep
    readback_attempts: int = 5
    readback_backoff_seconds: float = 1.0
    final_confirm_delay_seconds: float = 120.0

    def create_issue(
        self, repo_name: str, *, title: str, body: str, milestone: str | None,
        labels: Sequence[str] = (),
    ) -> int:
        from coord import github_ops  # noqa: PLC0415

        result = github_ops.create_issue(
            repo_name, title, body, labels=list(labels) or None, milestone=milestone,
        )
        return int(result["number"])

    def add_child(
        self, repo_name: str, *, epic: int, child: int, after: Sequence[int],
    ) -> None:
        from coord import github_ops  # noqa: PLC0415

        try:
            github_ops.add_sub_issue(repo_name, parent_number=epic, child_number=child)
        except Exception:  # noqa: BLE001 — see the read-back check just below
            # #4215 incident: a RESUMED write (#4007) can retry `add_child`
            # for a follow-up whose link already landed on an earlier
            # attempt whose own read-back merely lagged — GitHub then
            # rejects the repeat POST ("Issue may not contain duplicate
            # sub-issues and Sub issue may only have one parent"). Read the
            # link back directly before treating that as a real failure: if
            # it already names the right epic, the API's complaint
            # describes a done link, not a broken one.
            parent = github_ops.get_issue_parent(repo_name, child)
            if parent and parent.get("number") == epic:
                return
            raise
        attempts = max(1, self.readback_attempts)
        linked: int | None = None
        for attempt in range(attempts):
            parent = github_ops.get_issue_parent(repo_name, child)
            linked = parent.get("number") if parent else None
            if linked == epic:
                return
            if attempt < attempts - 1:
                self.sleep(self.readback_backoff_seconds * (attempt + 1))
        # #4368: the fast loop above gives up after ~10s — too short for
        # the propagation lag seen live (confirmed correct minutes later
        # via a direct API check, well after a sweep had already paged
        # over it). One more independent, fresh read after a much longer
        # pause, before concluding the link truly never landed.
        if self.final_confirm_delay_seconds > 0:
            self.sleep(self.final_confirm_delay_seconds)
            parent = github_ops.get_issue_parent(repo_name, child)
            linked = parent.get("number") if parent else None
            if linked == epic:
                return
        final_check = (
            f" plus one final check after a {self.final_confirm_delay_seconds:g}s pause"
            if self.final_confirm_delay_seconds > 0
            else ""
        )
        raise RuntimeError(
            f"add_sub_issue({repo_name}, parent={epic}, child={child}) "
            f"returned without error but {repo_name}#{child}'s parent "
            f"still reads {linked!r}, not {epic}, after "
            f"{attempts} read-back attempt{'s' if attempts != 1 else ''}"
            f"{final_check}"
        )

    def get_issue_body(self, repo_name: str, number: int) -> str:
        from coord import github_ops  # noqa: PLC0415

        return github_ops.get_issue(repo_name, number).get("body") or ""

    def set_issue_body(self, repo_name: str, number: int, body: str) -> None:
        from coord import github_ops  # noqa: PLC0415

        github_ops.update_issue_body(repo_name, number, body)
        actual = github_ops.get_issue(repo_name, number).get("body") or ""
        if actual != body:
            raise RuntimeError(
                f"update_issue_body({repo_name}#{number}) returned without "
                "error but the issue body read back afterward does not "
                "match what was written"
            )

    def close_issue(self, repo_name: str, number: int, *, comment: str) -> None:
        from coord import github_ops  # noqa: PLC0415

        github_ops.close_issue(repo_name, number, comment=comment)
        state = github_ops.get_issue_state(repo_name, number)
        if state != "closed":
            raise RuntimeError(
                f"close_issue({repo_name}#{number}) returned without error "
                f"but the issue reads {state!r}, not confirmed closed"
            )

    def comment_issue(self, repo_name: str, number: int, *, body: str) -> None:
        from coord import github_ops  # noqa: PLC0415

        github_ops.post_issue_comment(repo_name, number, body)


# ── Gating ───────────────────────────────────────────────────────────────────


def followthrough_enabled(repo_name: str, config: Any) -> bool:
    """Whether the disposition may act for *repo_name*.

    Three independent gates, mirroring the other board-doctor tiers:
    :data:`NO_FOLLOWTHROUGH_ENV_VAR`, the fleet-wide
    ``board_doctor.followthrough`` switch, and the per-repo
    ``repos[].board_doctor.followthrough`` switch (default on; a repo
    opts out by setting it to ``false``).
    """
    if os.environ.get(NO_FOLLOWTHROUGH_ENV_VAR):
        return False
    if not config.board_doctor.followthrough:
        return False
    repo = config.repo(repo_name)
    return bool(repo is not None and repo.board_doctor.followthrough)


def followthrough_auto_queue_enabled(repo_name: str, config: Any) -> bool:
    """Whether filed follow-ups for *repo_name* are also drive-queued.

    Requires :func:`followthrough_enabled` plus the per-repo
    ``repos[].board_doctor.followthrough_auto_queue`` opt-in (default off).
    """
    if not followthrough_enabled(repo_name, config):
        return False
    repo = config.repo(repo_name)
    return bool(getattr(repo.board_doctor, "followthrough_auto_queue", False))


def is_followthrough_product(body: str | None) -> bool:
    """True when *body* carries :data:`FOLLOWTHROUGH_MARKER`."""
    return bool(body and _FOLLOWTHROUGH_MARKER_RE.search(body))


# ── Plan leg I/O ─────────────────────────────────────────────────────────────

_PLAN_SCHEMA = """\
{
  "items": [
    {"item": "<one remaining deliverable>", "verified_still_missing": true,
     "evidence": "<file:line / grep result / test showing it is (or is not) missing>"}
  ],
  "follow_ups": [
    {"key": "a", "title": "...", "body": "...", "epic": <int or null>,
     "milestone": "<title or null>", "after": ["#123", "<earlier key>"],
     "capability": "<or null>", "machine": "<or null>", "files": ["path", ...],
     "already_covered_by": "<#N of an existing open issue/PR that already covers this slice, or null>"}
  ]
}"""


def build_plan_leg_prompt(
    partial: PartialMerge, *, upstream_after_refs: Sequence[str] = (),
) -> str:
    """The read-only plan leg's prompt for *partial*.

    *upstream_after_refs* (#4457) names every ``"repo#N"`` upstream issue
    :func:`run_followthrough` already confirmed filed/linked for a
    `BLOCKED_ON_UPSTREAM` marker in *partial*'s resolution text, before
    this prompt is even built. When non-empty, the plan leg is told the
    remainder is NOT landed and must propose a real follow-up for it —
    `run_followthrough` injects these refs into every follow-up's own
    `after` regardless of what the plan leg writes there itself, but a
    plan that claims `all_landed` files no follow-ups at all, so the
    upstream wait would have nothing left to attach to.
    """
    sections = [
        "You are a READ-ONLY follow-through planner. Do not edit, commit or push "
        "anything. You are checked out at the base branch HEAD, after the PR "
        f"for {partial.repo_name}#{partial.issue_number} merged with "
        "ISSUE_RESOLUTION: partial.",
        "For EVERY deliverable the resolution text names as remaining — "
        "address each one, not just the ones that are easy to check — "
        "verify against the code whether it is still missing and cite "
        "evidence. A symbol or test name existing is not evidence: quote "
        "the line that actually does the thing (the real keypress/call and "
        "its assertion), not just the name of a function or test that "
        "claims to. Then propose one follow-up issue per coherent "
        "remaining slice. `after` may name issues already in the epic's "
        "`## Work order` (as \"#N\") or the key of an EARLIER follow-up in "
        "your list — NEVER the issue number of the partial itself, which "
        "this disposition is about to close. Check whether an existing "
        "OPEN issue or PR already covers a slice before proposing a new "
        "follow-up for it — if one does, set that follow-up's "
        "`already_covered_by` to its `#N` instead of writing it into the "
        "prose `body`; the writer only reads the structured field. Never "
        "set `already_covered_by` to the partial's own issue number.",
        "Reply with exactly one JSON object in this shape and nothing else:\n"
        + _PLAN_SCHEMA,
        f"## Issue #{partial.issue_number}: {partial.title}\n\n{partial.body}",
        f"## ISSUE_RESOLUTION text\n\n{partial.resolution_text or '(none recorded)'}",
        f"## Review findings\n\n{partial.review_findings or '(none recorded)'}",
        f"## Merged diff\n\n```diff\n{partial.merged_diff}\n```",
    ]
    if partial.epic_number is not None:
        sections.append(f"## Parent epic #{partial.epic_number}\n\n{partial.epic_body}")
    if partial.claude_md:
        sections.append(f"## Target repo CLAUDE.md\n\n{partial.claude_md}")
    if upstream_after_refs:
        sections.append(
            "## Confirmed upstream blocker\n\n"
            f"{', '.join(upstream_after_refs)} — already filed/linked as the "
            "cause of this remainder. The remainder is NOT fully landed: do "
            "not report `all_landed` for it, and propose a real follow-up "
            "issue for it (it will automatically wait on the upstream "
            "issue(s) above regardless of what you put in its `after`)."
        )
    return "\n\n".join(sections)


def _extract_json(text: str) -> Any:
    candidates = [m.group(1) for m in _JSON_FENCE_RE.finditer(text)]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    raise PlanError("plan leg output contains no parseable JSON object")


def _opt_str(raw: Mapping[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise PlanError(f"follow-up field {key!r} must be a string")
    return value


def _opt_issue_ref(raw: Mapping[str, Any], key: str) -> str | None:
    """Like :func:`_opt_str`, but also accepts a bare int issue number —
    `epic` three lines below already does, so a plan leg spelling this
    field the same way must not hard-fail the whole plan."""
    value = raw.get(key)
    if value is None or value == "":
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return f"#{value}"
    if not isinstance(value, str):
        raise PlanError(f"follow-up field {key!r} must be a string or integer")
    return value


def parse_plan(text: str) -> FollowThroughPlan:
    """Parse the plan leg's output into a :class:`FollowThroughPlan`.

    Accepts a bare JSON object or one inside a fenced code block. Raises
    :class:`PlanError` for anything that does not match the schema.
    """
    data = _extract_json(text)
    if not isinstance(data, dict):
        raise PlanError("plan must be a JSON object")
    raw_items = data.get("items", [])
    raw_follow_ups = data.get("follow_ups", [])
    if not isinstance(raw_items, list) or not isinstance(raw_follow_ups, list):
        raise PlanError("`items` and `follow_ups` must be lists")

    items: list[RemainingItem] = []
    for raw in raw_items:
        if not isinstance(raw, dict) or not isinstance(raw.get("item"), str):
            raise PlanError("each item needs a string `item`")
        missing = raw.get("verified_still_missing")
        if not isinstance(missing, bool):
            raise PlanError(f"item {raw['item']!r}: `verified_still_missing` must be a boolean")
        items.append(RemainingItem(
            item=raw["item"], verified_still_missing=missing,
            evidence=str(raw.get("evidence") or ""),
        ))

    follow_ups: list[FollowUp] = []
    for index, raw in enumerate(raw_follow_ups):
        if not isinstance(raw, dict):
            raise PlanError("each follow-up must be an object")
        title, body = raw.get("title"), raw.get("body")
        if not isinstance(title, str) or not title.strip():
            raise PlanError(f"follow-up {index}: `title` must be a non-empty string")
        if not isinstance(body, str):
            raise PlanError(f"follow-up {index}: `body` must be a string")
        epic = raw.get("epic")
        if epic is not None and (isinstance(epic, bool) or not isinstance(epic, int)):
            raise PlanError(f"follow-up {index}: `epic` must be an integer or null")
        after = raw.get("after") or []
        files = raw.get("files") or []
        if not isinstance(after, list) or not all(isinstance(a, str) for a in after):
            raise PlanError(f"follow-up {index}: `after` must be a list of strings")
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            raise PlanError(f"follow-up {index}: `files` must be a list of strings")
        key = raw.get("key")
        follow_ups.append(FollowUp(
            key=str(key) if key not in (None, "") else str(index),
            title=title.strip(), body=body, epic=epic,
            milestone=_opt_str(raw, "milestone"),
            after=tuple(a.strip() for a in after),
            capability=_opt_str(raw, "capability"),
            machine=_opt_str(raw, "machine"),
            files=tuple(files),
            already_covered_by=_opt_issue_ref(raw, "already_covered_by"),
        ))
    return FollowThroughPlan(items=tuple(items), follow_ups=tuple(follow_ups))


def _plan_to_jsonable(plan: FollowThroughPlan) -> dict[str, Any]:
    """*plan* in the same shape :func:`parse_plan` reads — the inverse is
    :func:`plan_from_jsonable`, which reuses :func:`parse_plan` itself
    rather than a second hand-rolled reader, so a resumed plan is read back
    through the exact same validation a fresh plan leg's output goes
    through (#4007)."""
    return {
        "items": [
            {"item": i.item, "verified_still_missing": i.verified_still_missing,
             "evidence": i.evidence}
            for i in plan.items
        ],
        "follow_ups": [
            {"key": f.key, "title": f.title, "body": f.body, "epic": f.epic,
             "milestone": f.milestone, "after": list(f.after),
             "capability": f.capability, "machine": f.machine,
             "files": list(f.files), "already_covered_by": f.already_covered_by}
            for f in plan.follow_ups
        ],
    }


def plan_from_jsonable(data: Mapping[str, Any]) -> FollowThroughPlan:
    """Inverse of :func:`_plan_to_jsonable` — the one parser
    (:func:`parse_plan`) handles both a fresh plan leg's raw text and a
    resumed disposition's persisted JSON, rather than two independently
    drifting readers for the same schema (#4007)."""
    return parse_plan(json.dumps(data))


def _issue_ref_to_int(ref: str) -> int | None:
    """``"#123"``/``"123"`` → ``123``; anything else → ``None``."""
    match = _ISSUE_REF_RE.match(ref.strip())
    return int(match.group(1)) if match else None


def _cross_repo_after_ref(target: str, own_repo: str) -> tuple[str, int] | None:
    """*target*'s ``(repo, number)`` when it names an issue in a repo OTHER
    than *own_repo* — ``None`` for a same-repo ``"#N"`` ref or the bare
    ``key`` of an earlier follow-up, which resolve through
    :func:`validate_plan`'s/:func:`_write_follow_ups`'s own paths instead.

    Reuses :func:`coord.drive_queue.parse_key` — the one parser for the
    ``"repo#N"`` on-disk key shape (#2096: one question, one answer) —
    rather than a second regex that could drift from it. :data:`
    _ISSUE_REF_RE` never matches this shape (it requires an optional
    leading ``#`` then ONLY digits), so the two are already mutually
    exclusive; this still re-checks ``target.startswith("#")`` first as a
    cheap short-circuit before the deferred import.
    """
    if target.startswith("#"):
        return None
    from coord.drive_queue import parse_key  # noqa: PLC0415

    parsed = parse_key(target)
    if parsed is None or parsed[0] == own_repo:
        return None
    return parsed


# ── Validation ───────────────────────────────────────────────────────────────

#: Dropped when matching a leftover phrase against a plan item's own text —
#: common words that carry no topic signal, so two unrelated sentences that
#: both happen to use "the"/"and" don't register as a false-positive match.
_LEFTOVER_STOPWORDS = frozenset({
    "the", "a", "an", "of", "and", "or", "to", "is", "are", "in", "on",
    "not", "actually", "for", "its", "it", "this", "that", "leg", "still",
    "with", "was", "but", "via", "by", "as", "be", "has", "have", "at",
})

#: A leftover description's leading conjunction, stripped before matching —
#: splitting on `;` leaves a later clause starting "and ...""/"also ...".
_LEFTOVER_LEAD_RE = re.compile(r"^(?:and|also)\s+", re.IGNORECASE)

#: The next machine-read marker/section after a short remainder description
#: (mirrors `coord.upstream_gaps._STOP_PREFIXES`'s own ALL-CAPS-marker set) —
#: an ordinary sentence never has a bare `WORD_WORD:` of its own.
_LEFTOVER_STOP_RE = re.compile(r"\n\s*\n|\n[A-Z][A-Z_ ]*:\s")

#: A clause that CLAIMS the remainder is already resolved — "everything else
#: in the blocking findings is fixed and tested", "the rest is done" — rather
#: than naming something still missing (#4293). `extract_resolution_
#: leftovers` must not hand this back as a leftover for `validate_plan` to
#: require a plan item address: the clause itself says there is nothing
#: left, so there is nothing for a plan item to silently drop. Requires the
#: completion word sit directly after "is"/"are"/.../"already"/"fully"/
#: "now" — "is NOT fixed" has "not" in between and so does not match,
#: leaving a genuine, still-missing leftover unaffected.
_LEFTOVER_RESOLVED_RE = re.compile(
    r"\b(?:is|are|was|were|has been|have been)\s+"
    r"(?:already\s+|fully\s+|now\s+)*"
    r"(?:fixed|done|resolved|complete|completed|tested|addressed|covered|"
    r"handled|finished)\b",
    re.IGNORECASE,
)

#: A clause/bullet that reports PROGRESS toward a fix rather than naming
#: something still outstanding — "worked down 51→12 real failures", "fixed
#: 4 of the 6", "reduced to one failure" (#4319). Like
#: :data:`_LEFTOVER_RESOLVED_RE` this is an EXCLUSION, not an allow-list: a
#: bullet/clause matching it is dropped because it reports effort already
#: spent, not a remaining item — it is NOT required for the rest of
#: `extract_resolution_leftovers` to treat a bullet/clause as a leftover.
#: The default stays #4079b's original rule: every bullet/clause is a
#: leftover unless it claims completion (:data:`_LEFTOVER_RESOLVED_RE`) or
#: is itself only a progress report (this). A plain remainder description
#: ("the Windows port", "X is missing", "X deferred to a follow-up") that
#: uses neither shape is still a leftover.
_LEFTOVER_PROGRESS_RE = re.compile(
    r"\bworked\s+down\b"
    r"|\breduced\s+(?:to|from)\b"
    r"|\bfixed\s+\d"
    r"|\d+\s*(?:→|->)\s*\d+",
    re.IGNORECASE,
)


def _leftover_looks_resolved(clause: str) -> bool:
    return bool(_LEFTOVER_RESOLVED_RE.search(clause))


def _leftover_is_progress_report(clause: str) -> bool:
    return bool(_LEFTOVER_PROGRESS_RE.search(clause))


def extract_resolution_leftovers(text: str) -> list[str]:
    """The distinct leftover items named in a partial's resolution text
    (#4079b).

    *text* is normally the whole worker completion summary; this pulls the
    remainder description that follows an `ISSUE_RESOLUTION: partial —`
    prefix (or the whole string, lacking that prefix) and splits it:

    - a bulleted list (two or more `-`/`*` lines) → one leftover per bullet;
    - otherwise → one leftover per `;`-separated clause, with a leading
      "and"/"also" conjunction dropped.

    A description with neither shape returns as a single item — coarser
    than it might be, but never silently dropped: :func:`validate_plan`
    only needs "named but unaddressed", not a perfect split.

    Any bullet/clause matching :data:`_LEFTOVER_RESOLVED_RE` (#4293) is
    dropped rather than returned — it names nothing missing, so there is
    nothing for a plan item to address. So is one matching
    :data:`_LEFTOVER_PROGRESS_RE` (#4319) — a sentence that only reports
    progress ("audit re-derived and worked down 51→12 real failures")
    names nothing outstanding either, even though it is not a completion
    claim. Everything else — the default — counts as a leftover; there is
    no allow-list of "work words" a plain remainder must match. When
    excluding the above leaves nothing at all (a single-clause description
    that is itself one of these), the result is `[]`, not the "no shape
    matched" `[body]` fallback.
    """
    if not text:
        return []
    marker = re.search(r"ISSUE_RESOLUTION:\s*partial\b\s*[-—:]*\s*", text, re.IGNORECASE)
    body = text[marker.end():] if marker else text
    stop = _LEFTOVER_STOP_RE.search(body)
    if stop:
        body = body[:stop.start()]
    body = body.strip()
    if not body:
        return []
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    bullets = [ln.lstrip("-*").strip() for ln in lines if ln.lstrip().startswith(("-", "*"))]
    if len(bullets) >= 2:
        return [
            b for b in bullets
            if b and not _leftover_looks_resolved(b) and not _leftover_is_progress_report(b)
        ]
    clauses = [c.strip() for c in re.split(r";\s*", " ".join(lines))]
    cleaned = [
        _LEFTOVER_LEAD_RE.sub("", c).strip().rstrip(".").strip()
        for c in clauses if c.strip()
    ]
    cleaned = [
        c for c in cleaned
        if c and not _leftover_looks_resolved(c) and not _leftover_is_progress_report(c)
    ]
    if cleaned:
        return cleaned
    return (
        []
        if (_leftover_looks_resolved(body) or _leftover_is_progress_report(body))
        else [body]
    )


def _significant_words(text: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-z0-9]+", text.lower())
        if w not in _LEFTOVER_STOPWORDS and len(w) > 2
    }


def _leftover_addressed(leftover: str, items: Sequence["RemainingItem"]) -> bool:
    """Whether some plan item's own text/evidence shares enough topic
    vocabulary with *leftover* to count as addressing it (#4079b) — a
    cheap, deterministic stand-in for "the plan leg actually looked at
    this", not a semantic match. Requires at least 2 shared significant
    words (1 for a leftover phrase short enough not to have 2)."""
    leftover_words = _significant_words(leftover)
    if not leftover_words:
        return True
    threshold = min(2, len(leftover_words))
    for item in items:
        item_words = _significant_words(f"{item.item} {item.evidence}")
        if len(leftover_words & item_words) >= threshold:
            return True
    return False


#: A single bare identifier (optionally dotted/namespaced, optionally
#: called) — `copy_cut_paste`, `test_copy_cut_paste`, `Foo::bar()` — naming
#: a symbol/test/scenario with NOTHING else: no path (a `/`), no line
#: pointer (a `:` followed by a digit), no surrounding prose. This repo's
#: own `_PLAN_SCHEMA` explicitly blesses `file:line` / `grep result` as
#: real evidence (`coord/a.py:10`), so this must not flag those — only the
#: narrower case the name alone, existing, is offered as if it were proof
#: of the behaviour it's attached to.
_BARE_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*(?:\(\s*\))?$")


def looks_like_bare_symbol_evidence(evidence: str) -> bool:
    """True when *evidence* is just a symbol/test name rather than a
    quoted line doing the thing it claims (#4079b: "a symbol or test name
    existing is not evidence; quote the line that does the thing").

    A `file:line`/`grep result`/path reference is NOT flagged — the plan
    schema's own `_PLAN_SCHEMA` blesses that shape explicitly; this only
    catches a bare name with no path, no line pointer and no prose at all.
    """
    cleaned = evidence.strip().strip("`").strip()
    if not cleaned:
        return False
    return bool(_BARE_SYMBOL_RE.match(cleaned))


def drop_satisfied_after_edges(
    plan: FollowThroughPlan,
    *,
    parent_issue_number: int | None = None,
    issue_closed: Callable[[int], bool] = lambda _n: False,
) -> tuple[FollowThroughPlan, list[str]]:
    """Strip every follow-up ``after`` edge that names an issue already
    CLOSED, or that names *parent_issue_number* itself (#4319), returning
    the adjusted plan plus a log line per edge dropped.

    :func:`validate_plan` otherwise rejects the WHOLE plan over an ``after``
    target that is not declared in the epic's ``## Work order`` — right,
    for an edge to an OPEN issue (ordering still matters), but wrong for one
    to a CLOSED issue: a closed dependency is already satisfied, so there is
    nothing left to order against and nothing to splice into the epic's own
    checklist. Dropping it here, before :func:`validate_plan` ever sees it,
    means a plan naming a stale/closed prerequisite files instead of being
    rejected outright over an edge that was never going to matter (#4293).

    *parent_issue_number* (normally the row's own ``partial.issue_number``)
    is the SAME shape of hazard: this disposition is about to close that
    very issue, so an edge naming it is satisfied the instant it closes —
    there is nothing left to order against either. The plan leg's own
    prompt (:func:`build_plan_leg_prompt`) already tells it never to use
    the parent's own number here, but a plan leg does not always follow
    that instruction, and the follow-ups it proposes ARE the parent's own
    remainder — rejecting the whole plan over its own closing issue would
    throw away a correct plan for a hazard that the rest of this
    disposition already handles (closing the parent once the follow-ups
    are filed). ``None`` (the default) drops nothing on this basis, which
    keeps every existing caller/test that does not pass it unchanged.

    Only ``"#N"``-shaped targets are checked — a bare key (an earlier
    follow-up in the SAME plan) never names an already-existing issue, so
    neither check is ever asked about one.

    *issue_closed* defaults to always-``False`` (never drop) — the safe
    direction when a caller doesn't wire a live read: an edge this cannot
    confirm closed is treated exactly as before, left for
    :func:`validate_plan` to require declared.
    """
    dropped: list[str] = []
    new_follow_ups: list[FollowUp] = []
    changed = False
    for fu in plan.follow_ups:
        kept: list[str] = []
        for target in fu.after:
            ref = _ISSUE_REF_RE.match(target) if target.startswith("#") else None
            if ref and parent_issue_number is not None and int(ref.group(1)) == parent_issue_number:
                dropped.append(
                    f"follow-up {fu.key!r}: dropped `after` target {target} — "
                    f"it points at the parent issue #{parent_issue_number} itself, "
                    "which this disposition is about to close, so the edge is "
                    "already satisfied"
                )
                continue
            if ref and issue_closed(int(ref.group(1))):
                dropped.append(
                    f"follow-up {fu.key!r}: dropped `after` target {target} — "
                    "it is already closed, so the edge is satisfied without "
                    "being declared in the epic's ## Work order"
                )
                continue
            kept.append(target)
        if len(kept) != len(fu.after):
            changed = True
            fu = replace(fu, after=tuple(kept))
        new_follow_ups.append(fu)
    if not changed:
        return plan, dropped
    return replace(plan, follow_ups=tuple(new_follow_ups)), dropped


def validate_plan(
    plan: FollowThroughPlan,
    *,
    partial: PartialMerge,
    cap: int = DEFAULT_FOLLOWUP_CAP,
    backends: Sequence[str] = (),
    epic_exists: Callable[[int], bool] = lambda _n: True,
    milestone_exists: Callable[[str], bool] = lambda _m: True,
    covering_issue_open: Callable[[int], bool] = lambda _n: True,
    coordinator_owned_docs: Sequence[str] = (),
    upstream_after_refs: Sequence[str] = (),
) -> list[str]:
    """Every reason *plan* must not be written; empty means it is valid.

    *covering_issue_open* answers whether a follow-up's `already_covered_by`
    reference names an issue that is readably OPEN right now — the plan
    leg's word that a reference parses as `#N` is not, by itself, proof the
    issue exists, is still open, or has anything to do with this parent.
    Defaulting to "always open" keeps every caller that does not pass a
    live check (most tests) exercising the same parse-only validation as
    before; `coord.board_doctor` wires its own `_issue_open`.

    *coordinator_owned_docs* (#4079a, e.g. `coord.models.coordinator_owned_docs`'s
    return value) names every path — `CLAUDE.md` plus any repo-specific
    addition — an ordinary worker dispatch may never touch. A follow-up
    whose own `files` names one of them can never actually be finished by
    a worker leg, so writing it and closing the parent on the strength of
    it would silently lose the remainder exactly the way a self-pointing
    `already_covered_by` does (below) — reject instead, so the row stays
    open for an operator to resolve by hand.

    *upstream_after_refs* (#4457) names every ``"repo#N"`` upstream issue
    :func:`run_followthrough` just confirmed filed/linked for a
    `BLOCKED_ON_UPSTREAM` marker. A confirmed upstream gap means the
    remainder is NOT fully landed — if the plan still claims
    `all_landed`, nothing in it would carry the upstream ref forward (an
    `all_landed` plan files no follow-ups, see below), so the gap would
    have nothing waiting on it the moment this disposition closes the
    parent. That is rejected here rather than silently closing — and so is
    a plan whose every follow-up is `already_covered_by` an existing
    issue, since such a follow-up is neither filed nor queued and the
    injected upstream refs would be recorded nowhere either.
    """
    reasons: list[str] = []
    if not plan.items:
        reasons.append("plan verifies no remaining items")

    # #4079b: these two run regardless of `plan.all_landed` — "every item
    # verified landed" is exactly the shape a plan takes when a leftover
    # was verified by name only (quadracalc#27), so gating either check on
    # NOT all_landed would skip them for the one case they exist to catch.
    for item in plan.items:
        if (
            not item.verified_still_missing and item.evidence
            and looks_like_bare_symbol_evidence(item.evidence)
        ):
            reasons.append(
                f"item {item.item!r}: evidence {item.evidence!r} is just a "
                "symbol or test name, not a quoted line showing the "
                "behaviour — a name existing is not evidence it runs"
            )
    # Only when the resolution text names 2+ DISTINCT leftovers: a single
    # short/free-text resolution (most of them — "partial — B remains")
    # has nothing for the plan to silently drop, and the word-overlap match
    # below is too coarse to trust on just one, weakly-worded phrase.
    resolution_leftovers = (
        extract_resolution_leftovers(partial.resolution_text)
        if partial.resolution_text else []
    )
    if len(resolution_leftovers) >= 2:
        for leftover in resolution_leftovers:
            if not _leftover_addressed(leftover, plan.items):
                reasons.append(
                    "resolution text names a leftover no plan item "
                    f"addresses: {leftover!r}"
                )

    if plan.all_landed:
        if plan.follow_ups:
            reasons.append(
                "plan proposes follow-ups but verifies every item already landed"
            )
        if upstream_after_refs:
            reasons.append(
                "a BLOCKED_ON_UPSTREAM gap was just confirmed filed/linked "
                f"({', '.join(upstream_after_refs)}) but the plan verifies every "
                "item already landed and files no follow-up to carry the wait — "
                "closing the parent now would drop the upstream dependency"
            )
        return reasons
    if not plan.follow_ups:
        reasons.append("plan verifies items still missing but proposes no follow-up")
    elif upstream_after_refs and all(fu.already_covered_by for fu in plan.follow_ups):
        # An `already_covered_by` follow-up files nothing and is never
        # queued, so the upstream refs injected into its `after` would be
        # recorded nowhere once the parent closes.
        reasons.append(
            "a BLOCKED_ON_UPSTREAM gap was just confirmed filed/linked "
            f"({', '.join(upstream_after_refs)}) but every follow-up is "
            "`already_covered_by` an existing issue, so none would carry the "
            "upstream wait — closing the parent now would drop the upstream "
            "dependency"
        )
    if len(plan.follow_ups) > cap:
        reasons.append(
            f"plan proposes {len(plan.follow_ups)} follow-ups, over the per-issue cap of {cap}"
        )

    try:
        declared = set(parse_work_order(partial.epic_body or "").issue_numbers)
    except WorkOrderError as exc:
        declared = set()
        reasons.append(f"epic's ## Work order does not parse: {exc}")

    # #3945 review: `_splice_epic_checklists` splices the SAME `after`
    # edges into `## Sub-issues` too, whenever that section also exists —
    # `parse_sub_issues` then requires every edge to be declared WITHIN
    # that section (it does not fall back to `## Work order`'s). Checking
    # that here, before anything is written, turns a plan this validator
    # would otherwise accept but the write would hard-fail on (after the
    # follow-up issues already exist — orphaning them) into an ordinary
    # rejection: alert, write nothing.
    sub_issues_bounds = _find_checklist_bounds(
        (partial.epic_body or "").splitlines(), _SUB_ISSUES_HEADING_RE,
    )
    declared_sub_issues: set[int] | None = None
    if sub_issues_bounds is not None:
        try:
            declared_sub_issues = set(parse_sub_issues(partial.epic_body or "").issue_numbers)
        except WorkOrderError as exc:
            declared_sub_issues = set()
            reasons.append(f"epic's ## Sub-issues does not parse: {exc}")

    seen_keys: set[str] = set()
    for fu in plan.follow_ups:
        label = f"follow-up {fu.key!r} ({fu.title})"
        if fu.key in seen_keys:
            reasons.append(f"{label}: duplicate key")
        same_repo_after_count = 0
        for target in fu.after:
            # A cross-repo `"repo#N"` ref — `run_followthrough` injects one
            # per confirmed `BLOCKED_ON_UPSTREAM` gap (#4457) — names an
            # already-confirmed-real external issue, not a same-repo epic
            # Work order entry, so it needs no declaration check here; it
            # also never gets spliced into the epic's checklists (see
            # `_write_follow_ups`), so it does not count toward the
            # "needs an epic to record `after` in" check below either.
            if _cross_repo_after_ref(target, partial.repo_name) is not None:
                continue
            same_repo_after_count += 1
            ref = _ISSUE_REF_RE.match(target)
            # An edge naming the parent issue itself is dropped before this
            # validator ever runs — see `run_followthrough`'s own
            # `drop_satisfied_after_edges` call (#4319) — so the only `"#N"`
            # targets reaching here are ones that still need to be declared.
            if target.startswith("#") and ref:
                if int(ref.group(1)) not in declared:
                    reasons.append(
                        f"{label}: `after` target {target} is not declared in the "
                        "epic's ## Work order"
                    )
                elif (
                    declared_sub_issues is not None
                    and int(ref.group(1)) not in declared_sub_issues
                ):
                    reasons.append(
                        f"{label}: `after` target {target} is declared in the "
                        "epic's ## Work order but not its ## Sub-issues section "
                        "— splicing the same edge into both would fail"
                    )
            elif target not in seen_keys:
                reasons.append(
                    f"{label}: `after` target {target!r} is not an earlier follow-up key"
                )
        seen_keys.add(fu.key)
        epic = fu.epic if fu.epic is not None else partial.epic_number
        if same_repo_after_count and epic is None:
            reasons.append(f"{label}: declares `after` edges but has no epic to record them in")
        if fu.epic is not None and not epic_exists(fu.epic):
            reasons.append(f"{label}: epic #{fu.epic} does not exist")
        if fu.milestone is not None and not milestone_exists(fu.milestone):
            reasons.append(f"{label}: milestone {fu.milestone!r} does not exist")
        if fu.already_covered_by is not None:
            covering_number = _issue_ref_to_int(fu.already_covered_by)
            if covering_number is None:
                reasons.append(
                    f"{label}: `already_covered_by` {fu.already_covered_by!r} is "
                    "not a valid issue reference"
                )
            elif covering_number == partial.issue_number:
                # #4079a (quadraui#2806): `covering_issue_open` alone can't
                # catch this — the parent is BY DEFINITION still open at
                # validation time, so a follow-up "already covered by" the
                # very issue about to close would pass that check and then
                # vanish the remainder the moment the parent closes.
                reasons.append(
                    f"{label}: `already_covered_by` {fu.already_covered_by!r} "
                    f"points at the parent issue #{partial.issue_number} "
                    "itself — closing it would lose the remainder this "
                    "follow-up names; this needs an operator, not an "
                    "auto-filed follow-up"
                )
            elif not covering_issue_open(covering_number):
                reasons.append(
                    f"{label}: `already_covered_by` {fu.already_covered_by!r} does "
                    "not reference a currently open issue"
                )
        touched = coordinator_doc_overlap(fu.files, coordinator_owned_docs)
        if touched:
            reasons.append(
                f"{label}: names {', '.join(touched)} in `files` — a "
                "coordinator-owned doc an ordinary worker dispatch may "
                "never edit, so this follow-up can never actually be "
                "finished; this needs an operator, not an auto-filed "
                "follow-up that closes the parent"
            )
        named = detect_cross_backend_scope(title=fu.title, body=fu.body, backends=backends)
        if named:
            reasons.append(
                f"{label}: crosses backends ({', '.join(named)}) in a repo with a "
                "one-backend-per-issue rule"
            )
    return reasons


# ── Rendering ────────────────────────────────────────────────────────────────


def render_plan(plan: FollowThroughPlan) -> str:
    """Human-readable plan, used by dry-run output and alert bodies."""
    lines = ["Remaining items:"]
    for item in plan.items:
        status = "still missing" if item.verified_still_missing else "landed"
        lines.append(f"  - [{status}] {item.item}")
        if item.evidence:
            lines.append(f"      evidence: {item.evidence}")
    if plan.follow_ups:
        lines.append("Proposed follow-ups:")
        for fu in plan.follow_ups:
            extras = []
            if fu.epic is not None:
                extras.append(f"epic #{fu.epic}")
            if fu.milestone:
                extras.append(f"milestone {fu.milestone!r}")
            if fu.after:
                extras.append("after " + ",".join(fu.after))
            if fu.capability:
                extras.append(f"capability {fu.capability}")
            if fu.machine:
                extras.append(f"machine {fu.machine}")
            if fu.already_covered_by:
                extras.append(f"already covered by {fu.already_covered_by}")
            suffix = f" ({'; '.join(extras)})" if extras else ""
            lines.append(f"  - [{fu.key}] {fu.title}{suffix}")
            if fu.files:
                lines.append(f"      files: {', '.join(fu.files)}")
    return "\n".join(lines)


def _follow_up_body(fu: FollowUp, original: int, *, own_repo: str = "") -> str:
    """*own_repo* (#4457) is only needed to tell a cross-repo ``after``
    target (one naming an upstream issue :func:`run_followthrough` just
    injected) apart from a same-repo one — the latter is already spliced
    into the epic's own checklist, visible there, so it is not repeated
    here. A cross-repo ref carries no such checklist entry, so it is named
    in the body directly: with `followthrough_auto_queue` off, nothing
    else records it anywhere this follow-up's own issue page shows.
    """
    parts = [fu.body.rstrip()]
    if fu.files and "## Files" not in fu.body:
        parts.append("## Files\n" + "\n".join(f"- `{f}`" for f in fu.files))
    if fu.capability or fu.machine:
        routing = []
        if fu.capability:
            routing.append(f"capability: {fu.capability}")
        if fu.machine:
            routing.append(f"machine: {fu.machine}")
        parts.append("## Routing\n" + "\n".join(f"- {r}" for r in routing))
    cross_repo_after = [t for t in fu.after if _cross_repo_after_ref(t, own_repo) is not None]
    if cross_repo_after:
        parts.append("Waits on: " + ", ".join(cross_repo_after))
    parts.append(f"Follow-through of #{original}.")
    parts.append(FOLLOWTHROUGH_MARKER.format(issue=original))
    return "\n\n".join(p for p in parts if p)


def _close_comment(
    plan: FollowThroughPlan,
    successors: Sequence[tuple[int, str]],
    *,
    upstream_gap_outcomes: Sequence[Any] = (),
) -> str:
    landed = [i for i in plan.items if not i.verified_still_missing]
    lines = ["Board-doctor follow-through: closing this merged-partial issue."]
    if landed:
        lines.append("\n**Verified landed:**")
        lines.extend(f"- {i.item} — {i.evidence}" if i.evidence else f"- {i.item}"
                     for i in landed)
    if successors:
        lines.append("\n**Remaining work moved to:**")
        lines.extend(f"- #{n} — {title}" for n, title in successors)
    if upstream_gap_outcomes:
        # Folded in here (#4457), not posted as its own comment the moment
        # the gap is filed/linked — this only renders once the parent
        # actually closes, so it never re-posts on a sweep that leaves the
        # row open, and never claims the follow-up/close happened before
        # they are observed to.
        lines.append("\n**Blocked on an upstream gap:**")
        lines.append(_upstream_gap_comment(upstream_gap_outcomes))
    return "\n".join(lines)


# ── Auto-queue ───────────────────────────────────────────────────────────────

#: Short capability spellings a plan leg may use for the configured names.
_CAPABILITY_ALIASES = {"win": "windows", "mac": "macos"}


def normalize_capability(raw: str) -> str:
    """``"[win]"`` / ``"Win"`` → ``"windows"``; unknown names pass through."""
    name = raw.strip().strip("[]").strip().lower()
    return _CAPABILITY_ALIASES.get(name, name)


#: The three quadraui backends that denote a genuinely native UI surface,
#: post-:func:`normalize_capability`. Single shared set (#4285) for every
#: caller that needs to answer "is this capability a native backend" —
#: `coord.dispatch.backend_capability_from_title` (a title's leading
#: `[win]`/`[macos]`/`[gtk]` tag) and `coord.config.is_native_visible`
#: (a `capability_rules` match) both import it rather than keeping their
#: own copy, so the two can't silently drift apart (#2096, "one question,
#: one answer"). Lives alongside `normalize_capability` because every
#: caller normalizes a raw capability string before comparing it against
#: this set.
KNOWN_BACKEND_CAPABILITIES: frozenset[str] = frozenset({"windows", "macos", "gtk"})


def capable_machines(
    capability: str, repo_name: str, machines: Sequence[Any],
) -> list[str]:
    """Machines that declare *capability* and have *repo_name* checked out.

    Same candidate filter as :func:`coord.dispatch.route_work_by_capability`
    (``can_work_on`` plus a configured ``repo_path``), in ``coordinator.yml``
    declaration order. Pause/quiet-hours state is not consulted: a queue pin
    outlives a pause, and the tick already waits for a paused pinned machine.
    """
    return [
        m.name for m in machines
        if capability in m.capabilities
        and m.can_work_on(repo_name)
        and m.repo_path(repo_name) is not None
    ]


def _default_enqueue(repo_name: str, issue_number: int, **kwargs: Any) -> Any:
    from coord.state import enqueue_drive_queue  # noqa: PLC0415

    return enqueue_drive_queue(repo_name, issue_number, **kwargs)


@dataclass
class AutoQueueContext:
    """What the auto-queue step needs beyond the plan.

    *entries* is the drive queue as it stands (``QueueEntry`` rows);
    *draining_epic* is the epic whose rows the queue is currently working
    through, or ``None``. *enqueue* has the signature of
    :func:`coord.state.enqueue_drive_queue`.
    """

    machines: Sequence[Any]
    entries: Sequence[Any] = ()
    draining_epic: int | None = None
    enqueue: Callable[..., Any] = _default_enqueue


def build_auto_queue_context(
    repo_name: str,
    config: Any,
    *,
    entries: Sequence[Any] = (),
    draining_epic: int | None = None,
    enqueue: Callable[..., Any] = _default_enqueue,
) -> AutoQueueContext | None:
    """An :class:`AutoQueueContext`, or ``None`` when *repo_name* has not
    opted in — ``None`` makes :func:`run_followthrough` file but never queue."""
    if not followthrough_auto_queue_enabled(repo_name, config):
        return None
    return AutoQueueContext(
        machines=list(config.machines), entries=entries,
        draining_epic=draining_epic, enqueue=enqueue,
    )


def _queue_position(partial: PartialMerge, ctx: AutoQueueContext) -> int | None:
    """The original row's slot when its epic is draining, else ``None`` (tail)."""
    if partial.epic_number is None or partial.epic_number != ctx.draining_epic:
        return None
    for entry in ctx.entries:
        if entry.repo == partial.repo_name and entry.issue == partial.issue_number:
            return int(entry.position)
    return None


def auto_queue_follow_ups(
    partial: PartialMerge,
    plan: FollowThroughPlan,
    disposition: Disposition,
    ctx: AutoQueueContext,
    *,
    alert: Callable[[str, str], None],
) -> None:
    """Drive-queue every filed follow-up in plan order.

    ``after`` edges are the plan's own, resolved to ``repo#N`` keys. A
    follow-up declaring a capability is pinned to the first capable machine
    (or its own declared ``machine`` when that one is capable); one whose
    capability no machine covers is not queued and alerts instead. Without a
    capability the follow-up's declared ``machine`` is used if configured,
    else routing is left to ``coord drive``.

    A follow-up resolved via `already_covered_by` (#4007) is never
    (re-)queued here — it points at an existing issue this disposition did
    not file, and that issue's own queue state (if any) is not this
    disposition's to change.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        QueueEntry,
        QueueError,
        entry_key,
        validate_enqueue,
    )

    repo = partial.repo_name
    known_machines = {m.name for m in ctx.machines}
    entries: list[Any] = list(ctx.entries)
    position = _queue_position(partial, ctx)
    for fu in plan.follow_ups:
        if fu.key in disposition.deduped:
            continue
        number = disposition.follow_up_keys.get(fu.key)
        if number is None:
            continue
        key = entry_key(repo, number)
        machine: str | None
        if fu.capability:
            capability = normalize_capability(fu.capability)
            capable = capable_machines(capability, repo, ctx.machines)
            if not capable:
                reason = (
                    f"#{number} not queued: no machine declares capability "
                    f"{capability!r} for {repo}"
                )
                disposition.reasons.append(reason)
                alert(f"{key}: follow-up capability unroutable", reason)
                continue
            machine = fu.machine if fu.machine in capable else capable[0]
        else:
            machine = fu.machine if fu.machine in known_machines else None
        after = [
            # A cross-repo ref (#4457) is already a fully-qualified
            # `entry_key` string (`run_followthrough` injects it in that
            # exact shape) — kept as-is rather than resolved against this
            # repo's own `follow_up_keys`, which only ever holds THIS
            # plan's same-repo follow-ups.
            t if _cross_repo_after_ref(t, repo) is not None
            else entry_key(repo, int(t[1:]) if t.startswith("#")
                           else disposition.follow_up_keys[t])
            for t in fu.after
        ]
        try:
            validate_enqueue(entries, repo, number, after)
        except QueueError as exc:
            reason = f"#{number} not queued: {exc}"
            disposition.reasons.append(reason)
            alert(f"{key}: follow-up not queued", reason)
            continue
        ctx.enqueue(repo, number, machine=machine, after=after, position=position)
        entries.append(QueueEntry(
            repo=repo, issue=number, machine=machine or "", after=tuple(after),
        ))
        disposition.queued[number] = machine or ""
        if position is not None:
            position += 1


# ── Orchestration ────────────────────────────────────────────────────────────


def _default_record(entry: dict) -> None:
    from coord.state import record_board_doctor_decision  # noqa: PLC0415

    record_board_doctor_decision(entry)


def _default_process_upstream_gaps(
    final_message: str, *, repo_name: str, issue_number: int,
) -> list[Any]:
    """Real seam for `run_followthrough`'s *process_upstream_gaps* (#4079c):
    the SAME filer every work-like leg's own transition already uses
    (:func:`coord.notify._capture_upstream_gaps`) — one question ("has this
    gap been filed/linked yet"), one answer, not a second implementation
    that could drift from it. Idempotent (see
    :func:`coord.upstream_gaps.process_upstream_gaps`'s own docstring), so
    calling it again here even when the transition-time capture already
    ran is a no-op, not a duplicate filing."""
    from coord.config import load as _load_config  # noqa: PLC0415
    from coord.upstream_gaps import process_upstream_gaps  # noqa: PLC0415

    return process_upstream_gaps(
        final_message, config=_load_config(), repo_name=repo_name,
        issue_number=issue_number,
    )


def _upstream_gap_comment(outcomes: Sequence[Any]) -> str:
    """Rendered as part of :func:`_close_comment` (#4457) — this is the
    remainder's own wait, carried forward by the follow-up this closing
    comment already names above, not the parent being closed right now."""
    lines = [
        "This remainder was blocked on an upstream gap. The follow-up "
        "above waits `after=` the upstream issue(s) below — and, where "
        "the upstream repo is only consumed as a package, on a release "
        "of it too.",
    ]
    for outcome in outcomes:
        gap = outcome.gap
        if outcome.number is not None:
            lines.append(f"- {gap.repo}#{outcome.number} ({outcome.status}): {gap.title}")
        else:
            detail = f" — {outcome.detail}" if outcome.detail else ""
            lines.append(f"- {gap.repo}: {gap.title} ({outcome.status}{detail})")
    return "\n".join(lines)


def _upstream_gap_resolved(outcome: Any) -> bool:
    """Did :func:`~coord.upstream_gaps.process_upstream_gaps` actually
    confirm *outcome*'s gap filed/linked — or verified not real at all —
    rather than merely not raising (#4079c)?

    ``process_upstream_gaps`` catches per-gap failures internally and
    RETURNS them rather than raising, so ``status`` can come back
    ``"error"`` or ``"unknown-repo"`` (the gap's named repo is not in
    `coordinator.yml`) with no exception ever thrown. A resolved outcome is
    either a real, linked upstream issue (``"filed"``/``"already-filed"``/
    ``"deduped"`` with ``number`` set) or a confirmed-not-real gap
    (``"not-a-gap"``, #3930/#3977) that needed no upstream issue at all —
    anything else did not actually land.

    ``"not-a-gap"`` is resolved regardless of ``outcome.parked`` (#4367):
    that flag only reports whether :func:`~coord.upstream_gaps._park_queue_
    row`'s SEPARATE drive-queue hold also landed, and it correctly comes
    back ``False`` for THIS call site every time — a `merged-partial` row
    (the only shape :func:`run_followthrough` ever calls this for) has
    already landed as far as the queue is concerned, so that function
    deliberately leaves it alone (see its own docstring: "A `done`/
    `merged-partial` row is left alone"). Requiring ``parked`` here treated
    that correct no-op as a failure and reported
    :data:`ACTION_UPSTREAM_PARK_FAILED` forever for a gap that was, in
    fact, verified not real and had nothing left to file or link —
    quadrafiles#73 cascaded that stuck row into 17 unrelated held
    dependents (#4177) before this was caught. The mechanical #3930
    verification that actually confirms "not real" already happened
    before ``status`` could come back ``"not-a-gap"`` at all — the queue
    hold is a best-effort side effect on top of that, not part of the
    confirmation itself.
    """
    if outcome.status in ("filed", "already-filed", "deduped"):
        return outcome.number is not None
    if outcome.status == "not-a-gap":
        return True
    return False


def _latest_decisions_by_key(
    decisions: Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    """*decisions* (the FULL decision log, oldest first — same order
    :func:`coord.state.board_doctor_decisions` returns) collapsed to one
    entry per ``key``: the LAST one seen, i.e. the most recently recorded.

    Shared by :func:`upstream_parked_keys` and :func:`upstream_parked_refs`
    (#4450) so the two can never disagree about which entry is "latest" for
    a key — #2096's "one question, one answer" — mirroring
    :func:`pending_refiles`'s own identical "latest entry overall, not
    latest filtered by action" rule.
    """
    latest: dict[str, Mapping[str, Any]] = {}
    for entry in decisions:
        key = entry.get("key")
        if key:
            latest[str(key)] = entry
    return latest


def upstream_parked_keys(decisions: Sequence[Mapping[str, Any]]) -> set[str]:
    """``key`` for every row whose LATEST decision-log entry recorded
    :data:`ACTION_UPSTREAM_PARKED` (#4079c).

    *decisions* is the FULL decision log (oldest first, same order
    :func:`coord.state.board_doctor_decisions` returns), not pre-filtered
    by action — mirrors :func:`pending_refiles`'s own "latest entry
    overall, not latest filtered by action" rule: the only way to tell a
    key's park is no longer current is to see that a LATER entry for the
    same key recorded something else instead (an operator reopening it
    with a fresh resolution, for instance).

    Also the one disposition :func:`coord.drive_queue.
    is_merged_partial_remainder_upstream_parked` (#4268) reads. Before
    #4457's rework this was the ONE merged-partial shape that left its own
    issue open FOREVER, which is exactly why a predicted/order-only
    ``after=`` edge to it needed this specific read instead of a bare
    ``facts.open`` to ever release. `run_followthrough` no longer produces
    :data:`ACTION_UPSTREAM_PARKED` as a terminal (non-dry-run) outcome —
    a key can only appear here now during the migration window for a row
    recorded by a sweep that ran before that rework, until the next sweep
    reaches it, resolves it through the ordinary flow, and records
    something else instead.
    """
    latest = _latest_decisions_by_key(decisions)
    return {
        key for key, entry in latest.items()
        if entry.get("action") == ACTION_UPSTREAM_PARKED
    }


def upstream_parked_refs(decisions: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """``key`` -> the upstream issue ref (``"repo#N"``) it was parked on
    (#4450), for every key in :func:`upstream_parked_keys` whose parking
    actually named a real upstream issue.

    A strict subset of :func:`upstream_parked_keys`'s own result: a
    ``"not-a-gap"`` park (#3930/#3977 — the gap was verified not real, so
    there is nothing filed to name) sets no :data:`UPSTREAM_PARKED_REF_
    PREFIX` string, and a key absent here but present in
    :func:`upstream_parked_keys` is exactly that shape. The one consumer,
    `coord.drive_queue.merged_partial_remainder_upstream_park_ref`, treats
    that absence as "parked, but nothing nameable" rather than "not
    parked" — it never re-derives :func:`upstream_parked_keys`'s own
    boolean from this.
    """
    latest = _latest_decisions_by_key(decisions)
    refs: dict[str, str] = {}
    for key, entry in latest.items():
        if entry.get("action") != ACTION_UPSTREAM_PARKED:
            continue
        named = [
            reason[len(UPSTREAM_PARKED_REF_PREFIX):]
            for reason in entry.get("evidence") or ()
            if isinstance(reason, str) and reason.startswith(UPSTREAM_PARKED_REF_PREFIX)
        ]
        if named:
            refs[key] = ", ".join(named)
    return refs


def run_followthrough(
    partial: PartialMerge,
    *,
    plan_leg: Callable[[str], PlanLegResult],
    writer: FollowThroughWriter,
    alert: Callable[[str, str], None],
    page: Callable[[str, str], None],
    record: Callable[[dict], None] = _default_record,
    cap: int = DEFAULT_FOLLOWUP_CAP,
    backends: Sequence[str] = (),
    epic_exists: Callable[[int], bool] = lambda _n: True,
    milestone_exists: Callable[[str], bool] = lambda _m: True,
    covering_issue_open: Callable[[int], bool] = lambda _n: True,
    coordinator_owned_docs: Sequence[str] = (),
    process_upstream_gaps: Callable[..., Sequence[Any]] = _default_process_upstream_gaps,
    issue_closed: Callable[[int], bool] = lambda _n: False,
    already_rejected_unchanged: bool = False,
    dry_run: bool = False,
    auto_queue: AutoQueueContext | None = None,
    coverage: FollowThroughCoverage | None = None,
) -> Disposition:
    """Resolve one ``merged-partial`` row end to end.

    *alert* and *page* take ``(subject, body)``. With *dry_run* the plan leg
    still runs (it is read-only) and the plan is validated and rendered,
    but nothing is written, alerted, paged or recorded.

    *auto_queue* (see :func:`build_auto_queue_context`) additionally
    drive-queues each filed follow-up once the original is closed; ``None``
    files without queueing.

    *coverage* (:class:`FollowThroughCoverage`, #4007) is checked BEFORE the
    plan leg runs at all: an open PR already carrying a closing keyword for
    the parent short-circuits straight to :data:`ACTION_ALREADY_COVERED`
    (nothing is planned, filed or paged); a recorded, unfinished attempt
    (``coverage.pending``) is resumed instead of dispatching a fresh plan
    leg — its already-validated plan is reused and
    :func:`_write_follow_ups` skips `create_issue` for every follow-up that
    already has a confirmed number, retrying only the link/close steps that
    did not confirm last time.

    *covering_issue_open* is forwarded to :func:`validate_plan` to confirm
    a plan's own `already_covered_by` claim names a real, currently open
    issue before the dedupe is honoured. *coordinator_owned_docs* is
    forwarded the same way, to reject a follow-up naming one of them in
    its own `files`.

    *issue_closed* is applied via :func:`drop_satisfied_after_edges` BEFORE
    :func:`validate_plan` ever runs (#4293): an ``after`` edge naming an
    issue that is already closed is dropped from the plan rather than
    rejecting the whole plan over it being undeclared in the epic's
    ``## Work order`` — a closed dependency is already satisfied. The same
    call also drops any edge naming *partial*'s own issue number (#4319) —
    this disposition is about to close it, so an edge to it is satisfied
    the same way. Every dropped edge is logged on the disposition's own
    `reasons`, win or lose.

    *process_upstream_gaps* (#4079c, reworked #4457) is checked right
    after the depth limit, before any plan leg runs: when
    `partial.resolution_text` itself carries a `BLOCKED_ON_UPSTREAM`
    marker, this disposition files/links the upstream gap (the same way a
    work leg's own transition does, idempotently) — `process_upstream_gaps`
    catches per-gap failures and returns them rather than raising, so the
    absence of an exception is not proof of success (see
    :data:`ACTION_UPSTREAM_PARK_FAILED`). Once every named gap comes back
    confirmed filed/linked, this does NOT park the parent open forever and
    does NOT comment on it yet either: it falls through into the same
    plan-leg/validate/write flow as any other remainder, with each
    follow-up's own `after` list additionally carrying a cross-repo
    ``"repo#N"`` ref per gap actually filed — so the follow-up (and,
    transitively through `coord.drive_queue.is_release_gated_upstream_gap`
    for a configured `release_dependencies` repo, a real release of it)
    gates the follow-up, not the now-closed parent. The plan leg is told
    about the confirmed ref(s) too (:func:`build_plan_leg_prompt`), and
    :func:`validate_plan` REJECTS a plan that claims every item already
    landed while a confirmed upstream ref exists — that shape would close
    the parent with nothing left to carry the wait, and is cached by
    *already_rejected_unchanged* the same as any other rejection (the
    upstream gap itself is still filed/linked and not re-filed — it is
    idempotent either way). Only once a plan that actually carries the
    ref(s) forward is written does the upstream-gap note get folded into
    the SAME close comment :func:`_close_comment` renders — so it is
    posted exactly once, when the parent actually closes, never on a
    sweep that leaves the row open for some other reason (an open PR
    already covering it, a plan the leg failed to produce, a write that
    failed partway). This is also the safety net for the gap where the
    transition-time capture never ran (or the parent otherwise sat
    merged-partial with its blocker never acted on), and — since nothing
    here special-cases a row whose LATEST decision-log entry already reads
    :data:`ACTION_UPSTREAM_PARKED` from before this rework — the migration
    path for one: the very next sweep that reaches it runs this same flow
    and retires the row.

    *already_rejected_unchanged* (seeded by the caller from
    `coord.board_doctor._load_rejected_followthrough_signature` compared
    against :func:`followthrough_signature` of *partial*, #4215) is
    checked before even that: a previous sweep's plan for this exact
    issue was already rejected, and the issue's own content has not
    changed since, so this never dispatches a fresh plan leg to re-learn
    the identical verdict — see :data:`ACTION_REJECTED_UNCHANGED`.
    """
    partial = resolve_parent_epic(partial)
    key = f"{partial.repo_name}#{partial.issue_number}"
    disposition = Disposition(
        repo_name=partial.repo_name, issue_number=partial.issue_number,
        action="", dry_run=dry_run,
    )

    def _finish(action: str) -> Disposition:
        disposition.action = action
        if not dry_run:
            record(disposition.as_record())
        return disposition

    if already_rejected_unchanged:
        disposition.reasons.append(
            "a previous sweep's follow-through plan for this issue was "
            "rejected and the issue's content has not changed since; "
            "not re-planning"
        )
        disposition.action = ACTION_REJECTED_UNCHANGED
        return disposition

    if is_followthrough_product(partial.body):
        disposition.reasons.append(
            "issue is itself a follow-through product and merged partial again"
        )
        if not dry_run:
            page(
                f"{key}: follow-through product merged partial again",
                f"{key} was filed by the board-doctor follow-through and its PR "
                "merged with ISSUE_RESOLUTION: partial again. Not recursing — a "
                "human needs to decide how to finish it.",
            )
        return _finish(ACTION_DEPTH_PAGED)

    upstream_gaps = (
        parse_upstream_markers(partial.resolution_text)
        if partial.resolution_text and UPSTREAM_GAP_MARKER in partial.resolution_text
        else []
    )
    # Fully-qualified (`coord.drive_queue.entry_key` shape) refs to every
    # upstream issue a `BLOCKED_ON_UPSTREAM` marker below actually names a
    # real filed/linked issue for — injected into every follow-up's own
    # `after` list further down (#4457), so each follow-up (not the parent,
    # which this still closes) is what waits on the upstream remedy.
    upstream_after_refs: list[str] = []
    # Carried to the eventual close comment (`_close_comment`) rather than
    # posted to the issue right away — this disposition does not yet know
    # whether the parent will actually close this run (the plan leg,
    # validation and the write can each still fail below), so posting here
    # would both re-post on every sweep that leaves the row open AND claim
    # "then closing this one" before anything downstream is observed.
    upstream_gap_outcomes: Sequence[Any] = ()
    if upstream_gaps:
        if dry_run:
            disposition.reasons.append(
                f"{len(upstream_gaps)} BLOCKED_ON_UPSTREAM marker(s) in the "
                "resolution text — would file/link upstream, then plan and "
                "file a follow-up after= it and close"
            )
            disposition.action = ACTION_UPSTREAM_PARKED
            return disposition
        try:
            outcomes = process_upstream_gaps(
                partial.resolution_text, repo_name=partial.repo_name,
                issue_number=partial.issue_number,
            )
        except Exception as exc:  # noqa: BLE001 — every write failure must alert
            disposition.reasons.append(f"upstream gap filing failed: {exc}")
            alert(f"{key}: follow-through upstream filing failed", str(exc))
            return _finish(ACTION_WRITE_FAILED)
        unresolved = [o for o in outcomes if not _upstream_gap_resolved(o)]
        if unresolved:
            # `process_upstream_gaps` catches per-gap failures and returns
            # them rather than raising — the absence of an exception above
            # is not proof every gap was actually filed/linked. Alert and
            # leave the row unrecorded as parked, so the next sweep tries
            # again rather than silently treating a never-filed gap as done.
            detail = "\n".join(
                f"- {o.gap.repo}: {o.gap.title} ({o.status}"
                + (f" — {o.detail}" if o.detail else "") + ")"
                for o in unresolved
            )
            disposition.reasons.append(
                f"{len(unresolved)} of {len(upstream_gaps)} BLOCKED_ON_UPSTREAM "
                "marker(s) could not be confirmed filed/linked; not claiming parked"
            )
            alert(
                f"{key}: follow-through upstream filing incomplete",
                f"process_upstream_gaps did not confirm every gap filed/linked "
                f"for {key}:\n{detail}",
            )
            return _finish(ACTION_UPSTREAM_PARK_FAILED)
        upstream_gap_outcomes = outcomes
        disposition.reasons.append(
            f"{len(upstream_gaps)} BLOCKED_ON_UPSTREAM marker(s) filed/linked; "
            "planning a follow-up after= them rather than parking the parent"
        )
        # `outcome.upstream_repo` (not `outcome.gap.repo`, which is merely
        # "as written by the worker" — a slug or a coord name either way)
        # is `process_upstream_gaps`'s own RESOLVED coord repo name — the
        # one `coord.drive_queue.entry_key`/`parse_key` and
        # `_release_dependencies` all key on. A `"not-a-gap"` outcome names
        # no real issue, so it contributes no ref — nothing to wait on.
        for outcome in outcomes:
            if outcome.number is not None and outcome.upstream_repo is not None:
                upstream_after_refs.append(f"{outcome.upstream_repo}#{outcome.number}")
                disposition.reasons.append(
                    f"{UPSTREAM_PARKED_REF_PREFIX}{outcome.upstream_repo}#{outcome.number}"
                )
        # Falls through to the ordinary plan-leg/validate/write flow below
        # — this is also what migrates a row whose LATEST decision-log
        # entry already reads `ACTION_UPSTREAM_PARKED` from before this
        # rework: there is no "already parked, skip" check left to trip.

    if coverage is not None and coverage.covering_pr is not None:
        disposition.reasons.append(
            f"open PR #{coverage.covering_pr} already carries a GitHub closing "
            f"keyword for {key} — remediation is already in flight, not filing"
        )
        return _finish(ACTION_ALREADY_COVERED)

    pending = coverage.pending if coverage is not None else None
    already_created: dict[str, int] = dict(pending.follow_up_keys) if pending else {}
    if pending is not None:
        plan = pending.plan
    else:
        result = plan_leg(
            build_plan_leg_prompt(partial, upstream_after_refs=upstream_after_refs),
        )
        disposition.plan_leg_assignment_id = result.assignment_id
        try:
            plan = parse_plan(result.output)
        except PlanError as exc:
            disposition.reasons.append(str(exc))
            if not dry_run:
                alert(f"{key}: follow-through plan unreadable", str(exc))
            return _finish(ACTION_PLAN_FAILED)

    if upstream_after_refs:
        # Every follow-up waits on every upstream ref actually filed/linked
        # above (#4457) — `dict.fromkeys` dedupes while keeping the plan
        # leg's own `after` entries first, in case a resumed `pending.plan`
        # (whose JSON already carries a previous pass's injected refs) is
        # being re-validated rather than a fresh one.
        plan = replace(plan, follow_ups=tuple(
            replace(fu, after=tuple(dict.fromkeys((*fu.after, *upstream_after_refs))))
            for fu in plan.follow_ups
        ))

    plan, dropped_after_edges = drop_satisfied_after_edges(
        plan, parent_issue_number=partial.issue_number, issue_closed=issue_closed,
    )
    disposition.reasons.extend(dropped_after_edges)
    disposition.plan = plan
    disposition.rendered_plan = render_plan(plan)
    reasons = validate_plan(
        plan, partial=partial, cap=cap, backends=backends,
        epic_exists=epic_exists, milestone_exists=milestone_exists,
        covering_issue_open=covering_issue_open,
        coordinator_owned_docs=coordinator_owned_docs,
        upstream_after_refs=upstream_after_refs,
    )
    if reasons:
        disposition.reasons.extend(reasons)
        disposition.rejected_signature = followthrough_signature(partial)
        if not dry_run:
            alert(
                f"{key}: follow-through plan rejected",
                "\n".join(f"- {r}" for r in reasons) + "\n\n" + disposition.rendered_plan,
            )
        return _finish(ACTION_REJECTED)

    if dry_run:
        disposition.action = ACTION_ALL_LANDED if plan.all_landed else ACTION_FILED
        return disposition

    try:
        successors = _write_follow_ups(
            partial, plan, writer, disposition, already_created=already_created,
        )
        writer.close_issue(
            partial.github_slug, partial.issue_number,
            comment=_close_comment(
                plan, successors, upstream_gap_outcomes=upstream_gap_outcomes,
            ),
        )
    except Exception as exc:  # noqa: BLE001 — every write failure must alert
        disposition.reasons.append(f"write failed: {exc}")
        alert(
            f"{key}: follow-through write failed",
            f"Writing stopped at: {exc}\nFollow-ups already filed: "
            # `follow_up_keys` (not `follow_ups`): a resumed attempt's
            # reused child issues confirm here too, not just one THIS run
            # freshly created — "Filed so far: none" would otherwise be
            # false the moment a resumed write fails again.
            + (", ".join(f"#{n}" for n in disposition.follow_up_keys.values()) or "none"),
        )
        return _finish(ACTION_WRITE_FAILED)
    if auto_queue is not None and disposition.follow_up_keys:
        try:
            auto_queue_follow_ups(partial, plan, disposition, auto_queue, alert=alert)
        except Exception as exc:  # noqa: BLE001 — the follow-ups are filed; alert, don't fail
            disposition.reasons.append(f"auto-queue failed: {exc}")
            alert(f"{key}: follow-up auto-queue failed", str(exc))
    if not plan.all_landed and not disposition.follow_ups and disposition.deduped:
        # Every follow-up resolved via `already_covered_by` — nothing was
        # actually filed this run. `ACTION_FILED` still closes the parent
        # correctly (the remainder has somewhere to live), but a bare
        # action name reads as a claim that something new was filed, so
        # the decision log carries an explicit reason instead.
        disposition.reasons.append(
            "every follow-up was already covered by an existing issue; "
            "nothing new was filed"
        )
    return _finish(ACTION_ALL_LANDED if plan.all_landed else ACTION_FILED)


def _write_follow_ups(
    partial: PartialMerge,
    plan: FollowThroughPlan,
    writer: FollowThroughWriter,
    disposition: Disposition,
    *,
    already_created: Mapping[str, int] | None = None,
) -> list[tuple[int, str]]:
    """Create, link and order every follow-up; returns ``(number, title)``s.

    *already_created* (#4007) is a plan ``key`` → issue-number map for a
    follow-up a PREVIOUS, unfinished attempt already confirmed
    `create_issue` for — skipped here rather than re-created; only the
    link/epic-splice steps run for it, since those are what did not confirm
    last time.

    A follow-up whose plan names `already_covered_by` is never created at
    all, this run or any other — the existing issue it points at is linked
    and ordered in its place (#4007).
    """
    if plan.all_landed:
        return []
    by_key: dict[str, int] = dict(already_created or {})
    successors: list[tuple[int, str]] = []
    new_nodes: dict[int, list[WorkOrderNode]] = {}
    repo = partial.github_slug
    for fu in plan.follow_ups:
        covering = _issue_ref_to_int(fu.already_covered_by) if fu.already_covered_by else None
        if covering is not None:
            disposition.deduped[fu.key] = covering
            number = covering
        elif fu.key in by_key:
            number = by_key[fu.key]
        else:
            number = writer.create_issue(
                repo, title=fu.title,
                body=_follow_up_body(fu, partial.issue_number, own_repo=partial.repo_name),
                milestone=fu.milestone or partial.milestone,
            )
            disposition.follow_ups.append(number)
        disposition.follow_up_keys[fu.key] = number
        by_key[fu.key] = number
        successors.append((number, fu.title))
        # A cross-repo `after` ref (#4457) names an external issue, never
        # one of *this* epic's own Work order/Sub-issues rows — it is
        # excluded here and carried only into the drive-queue `after=` list
        # `auto_queue_follow_ups` builds, never into `add_child`/the
        # `WorkOrderNode` this epic-checklist splice below records.
        after = tuple(
            int(t[1:]) if t.startswith("#") else by_key[t]
            for t in fu.after
            if _cross_repo_after_ref(t, partial.repo_name) is None
        )
        epic = fu.epic if fu.epic is not None else partial.epic_number
        if epic is not None:
            writer.add_child(repo, epic=epic, child=number, after=after)
            new_nodes.setdefault(epic, []).append(
                WorkOrderNode(issue_number=number, after=after)
            )
    for epic, nodes in new_nodes.items():
        body = writer.get_issue_body(repo, epic)
        updated = _splice_epic_checklists(body or "", nodes)
        writer.set_issue_body(repo, epic, updated)
    return successors


def _find_checklist_bounds(
    lines: Sequence[str], heading_re: re.Pattern[str],
) -> tuple[int, int] | None:
    """``(start, end)`` line-index bounds of the checklist section
    *heading_re* matches in *lines* — the line right after the heading
    through the line right before the next markdown heading (or EOF).
    ``None`` when *heading_re* matches no line. Mirrors
    ``coord.milestone_order``'s own (private) section-boundary rule
    exactly, duplicated here rather than imported since that module
    exposes the splice only as "replace the whole section"
    (:func:`~coord.milestone_order.replace_work_order_section`), which is
    lossy for a hand-written row's prose suffix — see
    :func:`_splice_epic_checklists`.
    """
    start = None
    for i, line in enumerate(lines):
        if heading_re.match(line.strip()):
            start = i + 1
            break
    if start is None:
        return None
    end = len(lines)
    for i in range(start, len(lines)):
        if lines[i].strip().startswith("#"):
            end = i
            break
    return start, end


_WORK_ORDER_HEADING_RE = re.compile(r"^#{1,6}\s*Work order\s*$", re.IGNORECASE)
_SUB_ISSUES_HEADING_RE = re.compile(r"^#{1,6}\s*Sub-issues\s*$", re.IGNORECASE)


def _splice_epic_checklists(body: str, nodes: Sequence[WorkOrderNode]) -> str:
    """Append *nodes* to the epic's ``## Work order`` and/or
    ``## Sub-issues`` checklist(s), preserving every existing line
    byte-for-byte (#3945).

    ``coord milestone add-child`` rewrites the WHOLE checklist from its
    parsed :class:`WorkOrder` — and :class:`WorkOrderNode` carries no
    free-text field, so a hand-written `` - [ ] #N — tranche 2 of #101``
    row comes back as bare `` - [ ] #N``, silently dropping the prose.
    This splices the NEW rows in at the end of each section that already
    exists in *body* instead, leaving every byte of the existing section
    untouched, and appends a fresh ``## Work order`` section (the
    pre-#3945 fallback, lossless since there was nothing to preserve) only
    when *body* has neither section at all.

    Skips a node already declared in a given section (idempotent re-run).
    Validates each spliced section with the matching parser before
    returning — a cycle, a duplicate, or an ``after`` edge to something
    undeclared raises :class:`WorkOrderError` rather than landing a
    corrupted checklist.
    """
    lines = body.splitlines()
    # `splitlines()` drops whether *body* ended in a trailing newline;
    # restore it on the way out so a splice is a true byte-for-byte
    # preservation of the rest of the body, not just its lines (#3945
    # review).
    trailing_newline = body.endswith("\n")
    spliced_any = False
    for heading_re, parser in (
        (_WORK_ORDER_HEADING_RE, parse_work_order),
        (_SUB_ISSUES_HEADING_RE, parse_sub_issues),
    ):
        bounds = _find_checklist_bounds(lines, heading_re)
        if bounds is None:
            continue
        spliced_any = True
        start, end = bounds
        existing = parser("\n".join(lines))
        known = set(existing.issue_numbers)
        to_add = [n for n in nodes if n.issue_number not in known]
        if not to_add:
            continue
        # `checkbox=False`: matches the "neither section exists" fallback
        # below and `coord.milestone_order`'s own migration away from the
        # checkbox grammar (#1061) — a splice must not introduce a new
        # `- [ ] #N` row into a section the rest of this body already
        # writes checkbox-free.
        new_lines = render_work_order(
            WorkOrder(nodes=tuple(to_add)), checkbox=False,
        ).splitlines()
        section_end = end
        while section_end > start and not lines[section_end - 1].strip():
            section_end -= 1
        lines = lines[:section_end] + new_lines + lines[section_end:]
        parser("\n".join(lines))  # raises WorkOrderError on a corrupted splice
    if spliced_any:
        result = "\n".join(lines)
        return result + "\n" if trailing_newline else result
    existing = parse_work_order(body)
    merged = WorkOrder(nodes=existing.nodes + tuple(
        n for n in nodes if n.issue_number not in set(existing.issue_numbers)
    ))
    result = replace_work_order_section(body, render_work_order(merged, checkbox=False))
    parse_work_order(result)  # raises WorkOrderError on an undeclared `after` target
    return result


# ── #4038: auto-refile a #3376 branch-merged-guard refusal ──────────────────
#
# A `branch-merged-guard` drive-queue row is an OPEN issue the #3376
# structural dispatch-liveness gate refuses permanently because one of its
# own `issue-{N}-*` branches already merged — the row can never be
# relaunched, since the guard refuses the SAME dispatch again on every
# retry, yet the issue's own remaining work (if any) is not on the default
# branch. This disposition resolves it:
#
# 1. **Plan leg.** :func:`build_refile_plan_leg_prompt` composes a
#    read-only prompt (issue body only — unlike `merged-partial`, no PR
#    ever merged for THIS issue, so there is no review/diff/resolution
#    text to inject); the injected *plan_leg* callable runs it and
#    :func:`parse_refile_plan` reads the JSON verdict out of it.
# 2. **Remainder present** (``remainder_on_default_branch=True``): nothing
#    to refile — close the issue as done.
# 3. **Remainder absent**: file one new issue (same title plus "(refile of
#    #N)", same labels/milestone, body carrying the refile note required
#    by #4038), swap it into the epic's `## Sub-issues`/`## Work order`
#    slot the original occupied (if any), move the ORIGINAL drive-queue
#    row onto the new issue number (same position, same `after=` edges),
#    re-point every queued dependent's `after=` the same way #3984's split
#    repoint does, then comment the pointer on the original — WITHOUT
#    closing it yet.
# 4. **Deferred close.** :func:`coord.board_doctor.
#    run_pending_refile_close_sweep` runs on every sweep independent of
#    this row's own cause (the drive-queue row is gone the moment step 3
#    moves it) and closes the original as superseded the first tick it
#    observes the refile issue itself closed — never left for an operator.
#
# Depth limit: an issue whose body already carries :data:`REFILE_MARKER` is
# itself a refile product. If its own branch later merges into another
# #3376 refusal, this pages a human instead of recursing.

#: Process-wide kill switch, mirroring :data:`NO_FOLLOWTHROUGH_ENV_VAR`.
NO_AUTO_REFILE_ENV_VAR = "COORD_BOARD_DOCTOR_NO_AUTO_REFILE"

#: Hidden marker stamped into every issue this disposition files. Its
#: presence is what trips the depth limit.
REFILE_MARKER = "<!-- coord:refile-of={issue} -->"
_REFILE_MARKER_RE = re.compile(r"<!--\s*coord:refile-of=#?(\d+)\s*-->")

ACTION_REFILE_FILED = "refile-filed"
ACTION_REFILE_ALL_LANDED = "refile-all-landed"
ACTION_REFILE_PLAN_FAILED = "refile-plan-failed"
ACTION_REFILE_WRITE_FAILED = "refile-write-failed"
ACTION_REFILE_DEPTH_PAGED = "refile-depth-paged"
#: Minted only by :func:`coord.board_doctor.run_pending_refile_close_sweep`
#: — the deferred step-4 close, never by :func:`run_refile` itself.
ACTION_REFILE_SUPERSEDED = "refile-superseded-closed"
#: Minted only by :func:`coord.board_doctor.run_refile_sweep`, BEFORE
#: :func:`run_refile` is ever called: a row whose key :func:`pending_refiles`
#: already reports pending is reusing a previous dispatch's own refile, not
#: filing a fresh one. Never recorded to the durable decision log (would
#: overwrite the :data:`ACTION_REFILE_FILED` entry :func:`pending_refiles`
#: itself reads back, making that key invisible to it on the next pass) —
#: this action exists purely for the returned disposition list's own
#: visibility.
ACTION_REFILE_ALREADY_FILED = "refile-already-filed"

#: Marker prefix for the one ``evidence`` string an :data:`ACTION_REFILE_FILED`
#: disposition carries — which real issue number the original was refiled
#: as, so a later, independent sweep pass can find it again without a
#: second, divergent "what did we file" record. Same piggyback-on-``evidence``
#: rationale as :data:`PENDING_FOLLOWTHROUGH_EVIDENCE_PREFIX`'s own docstring.
PENDING_REFILE_CLOSE_EVIDENCE_PREFIX = "pending-refile-close-json="


def auto_refile_enabled(repo_name: str, config: Any) -> bool:
    """Whether the auto-refile disposition may act for *repo_name* (#4038).

    Three independent gates, same shape as :func:`followthrough_enabled`:
    :data:`NO_AUTO_REFILE_ENV_VAR`, the fleet-wide ``board_doctor.
    auto_refile`` switch, and the per-repo ``repos[].board_doctor.
    auto_refile`` switch (default on; a repo opts out by setting it to
    ``false``).
    """
    if os.environ.get(NO_AUTO_REFILE_ENV_VAR):
        return False
    if not config.board_doctor.auto_refile:
        return False
    repo = config.repo(repo_name)
    return bool(repo is not None and repo.board_doctor.auto_refile)


def is_refile_product(body: str | None) -> bool:
    """True when *body* carries :data:`REFILE_MARKER`."""
    return bool(body and _REFILE_MARKER_RE.search(body))


@dataclass(frozen=True)
class RefileCandidate:
    """Everything :func:`run_refile` needs about one `branch-merged-guard`
    row — both the GitHub-side context for filing the replacement and the
    drive-queue row's own snapshot (``queue_*``) for moving it onto the new
    issue number unchanged (#4038's "same position, same edges").
    """

    repo_name: str
    issue_number: int
    title: str
    body: str
    merged_branch: str = ""
    labels: tuple[str, ...] = ()
    milestone: str | None = None
    epic_number: int | None = None
    github_repo: str = ""
    queue_position: int | None = None
    queue_after: tuple[str, ...] = ()
    queue_machine: str = ""
    queue_hold_after: bool = False
    queue_hold_reason: str = ""
    queue_resume_when: str = ""
    queue_hold_scope: str = "entry"
    queue_max_fix_rounds: int | None = None
    queue_no_acceptance: bool = False
    queue_plan_destructive: bool = False

    @property
    def github_slug(self) -> str:
        """Mirrors :attr:`PartialMerge.github_slug` exactly."""
        return self.github_repo or self.repo_name


class RefilePlanError(ValueError):
    """The refile plan leg's output could not be read as a refile verdict."""


@dataclass(frozen=True)
class RefilePlan:
    """The refile plan leg's verdict: is the remainder this issue describes
    already on the default branch (nothing to refile), or still missing
    (needs a fresh issue)?
    """

    remainder_on_default_branch: bool
    evidence: str = ""


_REFILE_PLAN_SCHEMA = (
    '{"remainder_on_default_branch": true, "evidence": '
    '"<file:line / grep result / test showing the remainder is (or is not) '
    'already on the default branch>"}'
)


def build_refile_plan_leg_prompt(candidate: RefileCandidate) -> str:
    """The read-only plan leg's prompt for *candidate*.

    Unlike :func:`build_plan_leg_prompt` (`merged-partial`), no PR ever
    merged for THIS issue — the #3376 guard refused dispatch before any
    worker ever ran — so there is no review/diff/``ISSUE_RESOLUTION`` text
    to inject; only the issue's own body, which is also where #4038's
    acceptance step ("where the issue lists acceptance tests or files,
    check them") lives.
    """
    branch = candidate.merged_branch or f"issue-{candidate.issue_number}-*"
    sections = [
        "You are a READ-ONLY planner. Do not edit, commit or push anything. "
        f"You are checked out at the default branch HEAD. "
        f"{candidate.repo_name}#{candidate.issue_number}'s own branch "
        f"({branch}) already merged, but a structural dispatch-liveness "
        "guard (#3376) refuses to dispatch this issue again regardless of "
        "what remains — so if any of its described work is still missing, "
        "it needs a FRESH issue number to be driven under.",
        "Check the issue body below against the live code — its own "
        "acceptance criteria and/or `## Files` list, if it names any — and "
        "decide whether the remainder it describes is ALREADY on the "
        "default branch (nothing left to do) or still missing (needs a "
        "fresh issue).",
        "Reply with exactly one JSON object in this shape and nothing "
        "else:\n" + _REFILE_PLAN_SCHEMA,
        f"## Issue #{candidate.issue_number}: {candidate.title}\n\n{candidate.body}",
    ]
    return "\n\n".join(sections)


def parse_refile_plan(text: str) -> RefilePlan:
    """Parse the plan leg's output into a :class:`RefilePlan`.

    Shares :func:`_extract_json`'s fenced-or-bare JSON extraction with
    :func:`parse_plan` — same tolerance for a plan leg that wraps its
    answer in prose or a code fence.
    """
    data = _extract_json(text)
    if not isinstance(data, dict):
        raise RefilePlanError("refile plan must be a JSON object")
    remainder_on_default_branch = data.get("remainder_on_default_branch")
    if not isinstance(remainder_on_default_branch, bool):
        raise RefilePlanError(
            "`remainder_on_default_branch` must be a boolean"
        )
    return RefilePlan(
        remainder_on_default_branch=remainder_on_default_branch,
        evidence=str(data.get("evidence") or ""),
    )


def _refile_note(original_issue: int) -> str:
    """The note #4038 requires at the top of every refiled body."""
    return (
        f"Refiled from #{original_issue} for execution: #{original_issue} "
        f"has a merged `issue-{original_issue}-*` branch, so the #3376 "
        "guard can't dispatch it again."
    )


def _file_refile(candidate: RefileCandidate, writer: FollowThroughWriter) -> int:
    """File the replacement issue and, if the original had an epic, swap it
    into that epic's sub-issue slot. Returns the new issue number.

    The epic swap is a plain text substitution of ``#{old}`` for ``#{new}``
    across the WHOLE epic body (confirmed by :meth:`FollowThroughWriter.
    set_issue_body`'s own read-back) — simpler and safer than re-rendering
    the ``## Work order``/``## Sub-issues`` checklist from a parsed
    :class:`WorkOrder` (:func:`_splice_epic_checklists`'s own rationale for
    why that loses a hand-written row's prose), and sufficient for "add the
    new issue in its place": the old reference is gone, the new one is
    exactly where it was.
    """
    title = f"{candidate.title} (refile of #{candidate.issue_number})"
    body = (
        f"{_refile_note(candidate.issue_number)}\n\n{candidate.body}\n\n"
        + REFILE_MARKER.format(issue=candidate.issue_number)
    )
    new_number = writer.create_issue(
        candidate.github_slug, title=title, body=body,
        milestone=candidate.milestone, labels=candidate.labels,
    )
    if candidate.epic_number is not None:
        writer.add_child(
            candidate.github_slug, epic=candidate.epic_number,
            child=new_number, after=(),
        )
        epic_body = writer.get_issue_body(candidate.github_slug, candidate.epic_number)
        updated = epic_body.replace(
            f"#{candidate.issue_number}", f"#{new_number}",
        )
        if updated != epic_body:
            writer.set_issue_body(candidate.github_slug, candidate.epic_number, updated)
    return new_number


def _requeue_refile(candidate: RefileCandidate, new_number: int) -> None:
    """Move the drive-queue row from *candidate*'s old key onto
    *new_number*, inheriting its exact position and edges, then re-point
    every queued dependent's ``after=`` the same way #3984's split repoint
    does (:func:`coord.decomposition_chat._repoint_queued_dependents_at_split`)
    — without this, a dependent chained on the original would read its
    disappearance from the queue as "pre-req satisfied" and launch before
    the refile has landed.

    Confirms every write with a read-back, same discipline
    :func:`coord.decomposition_chat._repoint_queued_dependents_at_split`
    applies — an unconfirmed rewrite is not a rewrite (#2096). Raises
    (never swallows) on the first row that doesn't read back; the caller
    (:func:`run_refile`) treats that as a write failure to alert on, same
    as every other step in this disposition.
    """
    from coord.drive_queue import entry_key, rewrite_after_for_split  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        dequeue_drive_queue,
        enqueue_drive_queue,
        get_drive_queue_entry,
        list_drive_queue,
    )

    old_key = entry_key(candidate.repo_name, candidate.issue_number)
    new_key = entry_key(candidate.repo_name, new_number)

    dequeue_drive_queue(candidate.repo_name, candidate.issue_number, operator=False)
    enqueue_drive_queue(
        candidate.repo_name, new_number,
        machine=candidate.queue_machine or None,
        after=list(candidate.queue_after),
        position=candidate.queue_position,
        hold_after=candidate.queue_hold_after,
        hold_reason=candidate.queue_hold_reason,
        resume_when=candidate.queue_resume_when,
        hold_scope=candidate.queue_hold_scope,
        max_fix_rounds=candidate.queue_max_fix_rounds,
        no_acceptance=candidate.queue_no_acceptance,
        plan_destructive=candidate.queue_plan_destructive,
    )
    if get_drive_queue_entry(candidate.repo_name, new_number) is None:
        raise RuntimeError(
            f"refiled {old_key} as #{new_number} but the new row did not "
            "read back from the drive queue"
        )

    for row in list_drive_queue():
        current_after = [str(a) for a in (row.get("after_json") or [])]
        if old_key not in current_after:
            continue
        dep_repo = str(row.get("repo_name") or "")
        dep_issue = int(row.get("issue_number") or 0)
        new_after = rewrite_after_for_split(current_after, old_key, [new_key])
        enqueue_drive_queue(
            dep_repo, dep_issue,
            machine=row.get("machine") or None,
            after=new_after,
            hold_after=bool(row.get("hold_after")),
            hold_reason=str(row.get("hold_reason") or ""),
            resume_when=str(row.get("resume_when") or ""),
            hold_scope=str(row.get("hold_scope") or "entry"),
            max_fix_rounds=row.get("max_fix_rounds"),
            no_acceptance=bool(row.get("no_acceptance")),
            plan_destructive=bool(row.get("plan_destructive")),
        )
        confirmed = get_drive_queue_entry(dep_repo, dep_issue)
        confirmed_after = (
            [str(a) for a in (confirmed.get("after_json") or [])]
            if confirmed is not None else None
        )
        if confirmed is None or sorted(confirmed_after) != sorted(new_after):
            raise RuntimeError(
                f"refiled {old_key} as #{new_number} but re-pointing queued "
                f"dependent {dep_repo}#{dep_issue} did not read back the "
                "new after= list"
            )


def run_refile(
    candidate: RefileCandidate,
    *,
    plan_leg: Callable[[str], PlanLegResult],
    writer: FollowThroughWriter,
    alert: Callable[[str, str], None],
    record: Callable[[dict], None] = _default_record,
    dry_run: bool = False,
    requeue: Callable[[RefileCandidate, int], None] = _requeue_refile,
) -> Disposition:
    """Resolve one `branch-merged-guard` row end to end (#4038).

    With *dry_run* the plan leg still runs (it is read-only) and its
    verdict is rendered, but nothing is written, alerted or recorded —
    same contract :func:`run_followthrough`'s own *dry_run* gives.
    """
    key = f"{candidate.repo_name}#{candidate.issue_number}"
    disposition = Disposition(
        repo_name=candidate.repo_name, issue_number=candidate.issue_number,
        action="", dry_run=dry_run, cause="branch-merged-guard",
    )

    def _finish(action: str) -> Disposition:
        disposition.action = action
        if not dry_run:
            record(disposition.as_record())
        return disposition

    if is_refile_product(candidate.body):
        disposition.reasons.append(
            "issue is itself a refile product whose own branch merged "
            "into a #3376 guard refusal again"
        )
        if not dry_run:
            alert(
                f"{key}: refile product's branch guard-refused again",
                f"{key} was filed by the board-doctor auto-refile and its "
                "own branch already merged into another #3376 guard "
                "refusal. Not recursing — a human needs to look.",
            )
        return _finish(ACTION_REFILE_DEPTH_PAGED)

    result = plan_leg(build_refile_plan_leg_prompt(candidate))
    disposition.plan_leg_assignment_id = result.assignment_id
    try:
        plan = parse_refile_plan(result.output)
    except RefilePlanError as exc:
        disposition.reasons.append(str(exc))
        if not dry_run:
            alert(f"{key}: refile plan unreadable", str(exc))
        return _finish(ACTION_REFILE_PLAN_FAILED)

    disposition.rendered_plan = (
        f"remainder_on_default_branch={plan.remainder_on_default_branch}\n"
        f"evidence: {plan.evidence}"
    )

    if dry_run:
        disposition.action = (
            ACTION_REFILE_ALL_LANDED if plan.remainder_on_default_branch
            else ACTION_REFILE_FILED
        )
        return disposition

    if plan.remainder_on_default_branch:
        try:
            writer.close_issue(
                candidate.github_slug, candidate.issue_number,
                comment=(
                    "Board-doctor auto-refile: the remainder this issue "
                    "described is already on the default branch — "
                    f"closing as done. {plan.evidence}"
                ).rstrip(),
            )
        except Exception as exc:  # noqa: BLE001 — every write failure must alert
            disposition.reasons.append(f"close failed: {exc}")
            alert(f"{key}: refile close failed", str(exc))
            return _finish(ACTION_REFILE_WRITE_FAILED)
        return _finish(ACTION_REFILE_ALL_LANDED)

    try:
        new_number = _file_refile(candidate, writer)
        disposition.follow_ups.append(new_number)
        disposition.follow_up_keys["refile"] = new_number
        requeue(candidate, new_number)
        writer.comment_issue(
            candidate.github_slug, candidate.issue_number,
            body=(
                f"Refiled as #{new_number} for execution: the #3376 guard "
                "can't dispatch this issue again now that its "
                f"`issue-{candidate.issue_number}-*` branch has already "
                f"merged. This issue will close once #{new_number} merges."
            ),
        )
    except Exception as exc:  # noqa: BLE001 — every write failure must alert
        disposition.reasons.append(f"write failed: {exc}")
        alert(
            f"{key}: refile write failed",
            f"Writing stopped at: {exc}\nFiled so far: "
            + (", ".join(f"#{n}" for n in disposition.follow_ups) or "none"),
        )
        return _finish(ACTION_REFILE_WRITE_FAILED)

    disposition.reasons.append(
        PENDING_REFILE_CLOSE_EVIDENCE_PREFIX
        + json.dumps({"refile_issue": new_number})
    )
    return _finish(ACTION_REFILE_FILED)


def pending_refiles(decisions: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """``key -> refile_issue`` for every :data:`ACTION_REFILE_FILED` row in
    *decisions* not yet superseded (#4038).

    *decisions* is the FULL decision log (oldest first, same order
    :func:`coord.state.board_doctor_decisions` returns), not pre-filtered
    by action — the only way to tell a key's refile is ALREADY superseded
    is to see that a later entry for the same key recorded
    :data:`ACTION_REFILE_SUPERSEDED` (or anything else) instead. Mirrors
    :func:`coord.board_doctor._load_pending_followthrough`'s own
    "latest entry overall, not latest filtered by action" rule exactly,
    for the same reason.
    """
    latest: dict[str, Mapping[str, Any]] = {}
    for entry in decisions:
        key = entry.get("key")
        if key:
            latest[str(key)] = entry
    pending: dict[str, int] = {}
    for key, entry in latest.items():
        if entry.get("action") != ACTION_REFILE_FILED:
            continue
        prefix = PENDING_REFILE_CLOSE_EVIDENCE_PREFIX
        for item in reversed(entry.get("evidence") or []):
            if not (isinstance(item, str) and item.startswith(prefix)):
                continue
            try:
                payload = json.loads(item[len(prefix):])
                pending[key] = int(payload["refile_issue"])
            except Exception:  # noqa: BLE001 — a corrupt payload reads as "nothing pending"
                pass
            break
    return pending


# ── Auto-split (#4034) ───────────────────────────────────────────────────────
#
# A row that has given up on the #2972 fix-round ceiling (#3454/#3756) would
# otherwise just page a human (`_alert_fallback`, `coord.board_doctor_policy.
# _investigate`). When its LATEST review's remaining blocking finding(s) all
# describe work that was never built — "not addressed", "no consumer", "not
# implemented", or an `ISSUE_RESOLUTION: partial` naming the gap — rather than
# a defect in what landed, no further fix round can ever close it: the worker
# would just relearn the same missing-scope finding. This disposition is the
# quadraui#2531/#2599 remedy an operator used to perform by hand:
#
# 1. **Classify** (:func:`classify_split_findings`) the remaining blocking
#    findings. Eligible only when EVERY one reads as missing scope; any
#    finding that reads as a defect in delivered code refuses the split
#    outright, and an empty set (nothing blocking) has nothing to classify.
# 2. **File** (:func:`run_auto_split`) a follow-up issue whose body quotes
#    the missing-scope findings verbatim, with a `## Files` section drawn
#    from the paths those findings cite, and swap it into the original's
#    epic's `## Sub-issues` checklist (if any) with `{after: #orig}`.
# 3. **Rescope** the original with a dated note and drop the moved part from
#    its own `## Acceptance`.
# 4. **Reset** the original's review stage and **requeue** it unchanged
#    (same position, same `after=`), with the follow-up queued right behind
#    it — never left for an operator to notice.
#
# Depth limit: an issue whose body already carries :data:`AUTO_SPLIT_MARKER`
# is itself a split product. A missing-scope finding against ONE of those
# pages a human instead of recursing.

#: Process-wide kill switch, mirroring :data:`NO_AUTO_REFILE_ENV_VAR`.
NO_AUTO_SPLIT_ENV_VAR = "COORD_BOARD_DOCTOR_NO_AUTO_SPLIT"

#: Hidden marker stamped into every follow-up this disposition files. Its
#: presence is what trips the depth limit.
AUTO_SPLIT_MARKER = "<!-- coord:auto-split-of={issue} -->"
_AUTO_SPLIT_MARKER_RE = re.compile(r"<!--\s*coord:auto-split-of=#?(\d+)\s*-->")

ACTION_AUTO_SPLIT_FILED = "auto-split-filed"
ACTION_AUTO_SPLIT_WRITE_FAILED = "auto-split-write-failed"
ACTION_AUTO_SPLIT_DEPTH_PAGED = "auto-split-depth-paged"

#: #4034's own `StuckRow`/decision-log `cause` string (`coord.board_doctor`
#: has no `CAUSE_*` constant for this — the row's REAL cause is whatever
#: `queue_diagnose` already diagnosed it as; this is a disposition name,
#: not a classification, the same relationship `cause="branch-merged-guard"`
#: has to :func:`run_refile`'s own candidates).
AUTO_SPLIT_CAUSE = "ceiling-missing-scope"


def auto_split_enabled(repo_name: str, config: Any) -> bool:
    """Whether the auto-split disposition may act for *repo_name* (#4034).

    Three independent gates, same shape as :func:`auto_refile_enabled`:
    :data:`NO_AUTO_SPLIT_ENV_VAR`, the fleet-wide ``board_doctor.auto_split``
    switch, and the per-repo ``repos[].board_doctor.auto_split`` switch
    (default on; a repo opts out by setting it to ``false``).
    """
    if os.environ.get(NO_AUTO_SPLIT_ENV_VAR):
        return False
    if not config.board_doctor.auto_split:
        return False
    repo = config.repo(repo_name)
    return bool(repo is not None and repo.board_doctor.auto_split)


def is_auto_split_product(body: str | None) -> bool:
    """True when *body* carries :data:`AUTO_SPLIT_MARKER`."""
    return bool(body and _AUTO_SPLIT_MARKER_RE.search(body))


#: Phrases a remaining blocking finding uses when it is pointing at scope
#: that was never built, never at a defect in what landed (#4034's own
#: vocabulary, drawn from the quadraui#2531/#2599 findings this disposition
#: was written to resolve without an operator).
_MISSING_SCOPE_RE = re.compile(
    r"not addressed|no consumer|not implemented|nothing\b[^.\n]*\bconsumes\b",
    re.IGNORECASE,
)
#: A reviewer's own `ISSUE_RESOLUTION: partial` naming the remaining gap
#: (#3502's marker) is the same shape as the phrases above — the finding is
#: reporting unbuilt scope, not a defect.
_ISSUE_RESOLUTION_PARTIAL_RE = re.compile(r"ISSUE_RESOLUTION:\s*partial\b", re.IGNORECASE)

#: A top-level markdown bullet starts a new finding — mirrors the rendering
#: every review this disposition classifies already uses (one finding per
#: ``-``/``*`` bullet, optionally continuing onto indented lines).
_TOP_BULLET_RE = re.compile(r"^[-*]\s+", re.MULTILINE)


def is_missing_scope_finding(text: str) -> bool:
    """Whether *text* (one blocking finding, verbatim) reads as unbuilt
    scope rather than a defect in delivered code (#4034 point 1).
    """
    return bool(_MISSING_SCOPE_RE.search(text) or _ISSUE_RESOLUTION_PARTIAL_RE.search(text))


def split_blocking_findings(text: str) -> list[str]:
    """Split a review's "## Blocking findings" text
    (:func:`coord.review.extract_blocking_section`'s own return value) into
    individual findings, one per top-level bullet.

    A body with no top-level bullet at all (free prose, no markdown list)
    is returned as a single finding — the whole text, since there is no
    reliable boundary to split on. Returns ``[]`` for blank/whitespace-only
    input.
    """
    cleaned = text.strip()
    if not cleaned:
        return []
    starts = [m.start() for m in _TOP_BULLET_RE.finditer(cleaned)]
    if not starts:
        return [cleaned]
    starts.append(len(cleaned))
    return [
        cleaned[a:b].strip()
        for a, b in zip(starts, starts[1:])
        if cleaned[a:b].strip()
    ]


@dataclass(frozen=True)
class SplitClassification:
    """:func:`classify_split_findings`'s verdict: may this ceiling row be
    auto-split, and why (or why not)."""

    eligible: bool
    reason: str
    findings: tuple[str, ...] = ()


def classify_split_findings(findings: Sequence[str]) -> SplitClassification:
    """Classify a ceiling-blocked row's remaining blocking findings (#4034
    point 1).

    Eligible only when EVERY finding reads as missing scope
    (:func:`is_missing_scope_finding`) — a single finding that reads as a
    defect in delivered code refuses the split outright (that shape
    belongs to the investigator tier, never a split), and an empty
    *findings* has nothing to classify (a nit-only review belongs to the
    #3835 Finisher tier, not here, and never reaches this far in the first
    place since it never generates further fix rounds).
    """
    cleaned = tuple(f.strip() for f in findings if f and f.strip())
    if not cleaned:
        return SplitClassification(
            eligible=False,
            reason="no blocking findings to classify — nothing to split",
        )
    missing = tuple(f for f in cleaned if is_missing_scope_finding(f))
    if len(missing) != len(cleaned):
        wrong = next(f for f in cleaned if not is_missing_scope_finding(f))
        return SplitClassification(
            eligible=False,
            reason=(
                "at least one remaining blocking finding describes "
                "delivered code rather than missing scope, so this "
                f"belongs to the investigator tier, not a split: {wrong[:200]!r}"
            ),
        )
    return SplitClassification(
        eligible=True,
        reason="every remaining blocking finding describes missing scope",
        findings=missing,
    )


#: A backtick-quoted path (optionally with a trailing `:line` or `:a-b`
#: range, which is dropped) — the shape every lesson/finding in this fleet
#: already cites a file in (see this issue's own "Lessons from siblings").
_FILE_REF_RE = re.compile(r"`([A-Za-z0-9_./-]+\.[A-Za-z0-9_]+)(?::\d+(?:-\d+)?)?`")


def extract_file_refs(findings: Sequence[str]) -> list[str]:
    """Every distinct backtick-quoted file path cited across *findings*, in
    first-seen order — the follow-up's own ``## Files`` declaration
    (#4034 point 2)."""
    seen: list[str] = []
    for finding in findings:
        for m in _FILE_REF_RE.finditer(finding):
            path = m.group(1)
            if path not in seen:
                seen.append(path)
    return seen


@dataclass(frozen=True)
class AutoSplitCandidate:
    """Everything :func:`run_auto_split` needs about one ceiling-blocked row
    (#4034) — both the GitHub-side context for filing the follow-up and the
    drive-queue row's own snapshot for re-adding the ORIGINAL unchanged
    (same position, same ``after=`` edges — unlike a refile, the original's
    own issue number never moves)."""

    repo_name: str
    issue_number: int
    title: str
    body: str
    findings: tuple[str, ...]
    labels: tuple[str, ...] = ()
    milestone: str | None = None
    epic_number: int | None = None
    github_repo: str = ""
    queue_position: int | None = None
    queue_after: tuple[str, ...] = ()
    queue_machine: str = ""
    queue_hold_after: bool = False
    queue_hold_reason: str = ""
    queue_resume_when: str = ""
    queue_hold_scope: str = "entry"
    queue_max_fix_rounds: int | None = None
    queue_no_acceptance: bool = False
    queue_plan_destructive: bool = False

    @property
    def github_slug(self) -> str:
        """Mirrors :attr:`RefileCandidate.github_slug` exactly."""
        return self.github_repo or self.repo_name


def _auto_split_follow_up_body(candidate: AutoSplitCandidate) -> tuple[str, list[str]]:
    """Render the follow-up's body: its "What" and "Acceptance" are the
    quoted missing-scope findings (#4034 point 2 — "its 'What' comes from
    the blocking findings, quoted" / "its acceptance is the original
    acceptance items those findings say are unmet"). Lacking a reliable way
    to tell WHICH of the original's own acceptance bullets each finding
    means, the findings themselves stand in as the acceptance text too —
    never less coverage than the findings already describe. Returns the
    rendered body and the file paths extracted from the findings, which the
    caller also needs to rescope the original's own ``## Acceptance``.
    """
    files = extract_file_refs(candidate.findings)
    findings_block = "\n\n".join(candidate.findings)
    parts = [
        f"Split from #{candidate.issue_number} by the board doctor (#4034): "
        "its last review's remaining blocking finding(s), quoted below, "
        "name scope that was never built — not a defect in the delivered "
        "code.",
        "## What\n\n" + findings_block,
        "## Acceptance\n\n" + findings_block,
    ]
    if files:
        parts.append("## Files\n\n" + "\n".join(f"- {f}" for f in files))
    parts.append(AUTO_SPLIT_MARKER.format(issue=candidate.issue_number))
    return "\n\n".join(parts), files


def _file_auto_split_follow_up(
    candidate: AutoSplitCandidate, writer: FollowThroughWriter,
) -> tuple[int, list[str]]:
    """File the follow-up and, if the original had an epic, add it to that
    epic's ``## Sub-issues`` checklist as ``{after: #orig}``. Returns the
    new issue number and the file paths its body cites.
    """
    title = f"{candidate.title} (split from #{candidate.issue_number})"
    body, files = _auto_split_follow_up_body(candidate)
    new_number = writer.create_issue(
        candidate.github_slug, title=title, body=body,
        milestone=candidate.milestone, labels=candidate.labels,
    )
    if candidate.epic_number is not None:
        writer.add_child(
            candidate.github_slug, epic=candidate.epic_number,
            child=new_number, after=(candidate.issue_number,),
        )
        epic_body = writer.get_issue_body(candidate.github_slug, candidate.epic_number)
        updated = _splice_epic_checklists(
            epic_body or "",
            (WorkOrderNode(issue_number=new_number, after=(candidate.issue_number,)),),
        )
        if updated != epic_body:
            writer.set_issue_body(candidate.github_slug, candidate.epic_number, updated)
    return new_number, files


#: A `## Acceptance` (or `## Acceptance criteria`) heading, same leniency a
#: review's own section parser gives its headings.
_ACCEPTANCE_HEADING_RE = re.compile(
    r"^#{1,6}[ \t]*Acceptance(?:\s+criteria)?\b.*$", re.IGNORECASE | re.MULTILINE,
)
_ANY_HEADING_RE = re.compile(r"^#{1,6}[ \t]+\S", re.MULTILINE)


def _rescope_original_body(
    body: str, *, new_number: int, findings: Sequence[str], moved_files: Sequence[str],
) -> str:
    """Rescope the original's body for #4034 point 3: a dated note at the
    top naming where the gap moved, and the moved part dropped from its own
    ``## Acceptance`` (a bullet line is dropped only when it names one of
    *moved_files* — the same mechanical, never-guessed matching #2247's own
    declared-file overlap uses, so a bullet this can't confidently tie to
    the moved part is left in place rather than risking a silent loss of
    coverage).
    """
    today = datetime.now(timezone.utc).date().isoformat()
    gap = findings[0].strip() if findings else "scope named by the last review"
    gap = gap[:160] + ("…" if len(gap) > 160 else "")
    note = f"**Rescoped {today}:** {gap} — moved to #{new_number}.\n\n"

    m = _ACCEPTANCE_HEADING_RE.search(body)
    if m is None or not moved_files:
        return note + body
    start = m.end()
    nxt = _ANY_HEADING_RE.search(body, start)
    end = nxt.start() if nxt else len(body)
    section = body[start:end]
    lines = section.splitlines(keepends=True)
    kept = [line for line in lines if not any(f in line for f in moved_files)]
    if len(kept) == len(lines):
        return note + body
    return note + body[:start] + "".join(kept) + body[end:]


def _requeue_auto_split(candidate: AutoSplitCandidate, new_number: int) -> None:
    """Re-add the ORIGINAL row unchanged (same position, same ``after=``,
    no overlap re-prediction — its own declared footprint has not
    changed), then queue the follow-up right behind it (#4034 points 5-6).

    Confirms every write with a read-back, same discipline
    :func:`_requeue_refile` applies — an unconfirmed rewrite is not a
    rewrite (#2096).
    """
    from coord.drive_queue import entry_key  # noqa: PLC0415
    from coord.state import dequeue_drive_queue, enqueue_drive_queue, get_drive_queue_entry  # noqa: PLC0415

    orig_key = entry_key(candidate.repo_name, candidate.issue_number)

    dequeue_drive_queue(candidate.repo_name, candidate.issue_number, operator=False)
    enqueue_drive_queue(
        candidate.repo_name, candidate.issue_number,
        machine=candidate.queue_machine or None,
        after=list(candidate.queue_after),
        position=candidate.queue_position,
        hold_after=candidate.queue_hold_after,
        hold_reason=candidate.queue_hold_reason,
        resume_when=candidate.queue_resume_when,
        hold_scope=candidate.queue_hold_scope,
        max_fix_rounds=candidate.queue_max_fix_rounds,
        no_acceptance=candidate.queue_no_acceptance,
        plan_destructive=candidate.queue_plan_destructive,
    )
    if get_drive_queue_entry(candidate.repo_name, candidate.issue_number) is None:
        raise RuntimeError(
            f"auto-split re-queued {orig_key} but the row did not read "
            "back from the drive queue"
        )

    enqueue_drive_queue(candidate.repo_name, new_number, after=[orig_key])
    if get_drive_queue_entry(candidate.repo_name, new_number) is None:
        raise RuntimeError(
            f"auto-split filed #{new_number} but it did not read back "
            "from the drive queue"
        )


def _default_reset_review(repo_name: str, issue_number: int) -> None:
    """No-op placeholder — a production caller (`coord.board_doctor`) always
    passes its own *reset_review*, threaded with the live `board`/`config`
    :func:`coord.diagnose.diagnose_stage` needs, which this module does not
    carry. Kept so :func:`run_auto_split` has a harmless default for a
    caller (mostly tests) that doesn't care about the review stage reset.
    """


def run_auto_split(
    candidate: AutoSplitCandidate,
    *,
    writer: FollowThroughWriter,
    alert: Callable[[str, str], None],
    record: Callable[[dict], None] = _default_record,
    dry_run: bool = False,
    requeue: Callable[[AutoSplitCandidate, int], None] = _requeue_auto_split,
    reset_review: Callable[[str, int], None] = _default_reset_review,
) -> Disposition:
    """Resolve one ceiling-blocked, missing-scope-only row end to end
    (#4034). *candidate* is assumed already classified eligible
    (:func:`classify_split_findings`) — this function only guards the depth
    limit, files, rescopes, resets and requeues.

    With *dry_run*, nothing is written, alerted or recorded, mirroring
    :func:`run_refile`'s own contract.
    """
    key = f"{candidate.repo_name}#{candidate.issue_number}"
    disposition = Disposition(
        repo_name=candidate.repo_name, issue_number=candidate.issue_number,
        action="", dry_run=dry_run, cause=AUTO_SPLIT_CAUSE,
    )

    def _finish(action: str) -> Disposition:
        disposition.action = action
        if not dry_run:
            record(disposition.as_record())
        return disposition

    if is_auto_split_product(candidate.body):
        disposition.reasons.append(
            "issue is itself an auto-split product whose own split-off part "
            "hit a missing-scope finding again"
        )
        if not dry_run:
            alert(
                f"{key}: auto-split product hit a missing-scope finding again",
                f"{key} was filed by the board-doctor auto-split and its "
                "own remaining blocking finding(s) still read as missing "
                "scope. Not recursing — a human needs to look.",
            )
        return _finish(ACTION_AUTO_SPLIT_DEPTH_PAGED)

    if dry_run:
        disposition.action = ACTION_AUTO_SPLIT_FILED
        return disposition

    new_number: int | None = None
    try:
        new_number, moved_files = _file_auto_split_follow_up(candidate, writer)
        disposition.follow_ups.append(new_number)
        disposition.follow_up_keys["auto_split"] = new_number
        rescoped = _rescope_original_body(
            candidate.body, new_number=new_number,
            findings=candidate.findings, moved_files=moved_files,
        )
        writer.set_issue_body(candidate.github_slug, candidate.issue_number, rescoped)
        reset_review(candidate.repo_name, candidate.issue_number)
        requeue(candidate, new_number)
        writer.comment_issue(
            candidate.github_slug, candidate.issue_number,
            body=(
                f"Board-doctor auto-split (#4034): the remaining blocking "
                "review finding(s) named scope that was never built, not "
                f"a defect in what landed. Split out as #{new_number} and "
                "requeued right behind it."
            ),
        )
    except Exception as exc:  # noqa: BLE001 — every write failure must alert
        disposition.reasons.append(f"write failed: {exc}")
        alert(
            f"{key}: auto-split write failed",
            f"Writing stopped at: {exc}\nFiled so far: "
            + (f"#{new_number}" if new_number is not None else "none"),
        )
        return _finish(ACTION_AUTO_SPLIT_WRITE_FAILED)

    return _finish(ACTION_AUTO_SPLIT_FILED)
