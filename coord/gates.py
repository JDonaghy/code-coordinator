"""#1657: ``coord gates <repo> <issue>`` — read a work row's gate columns
plus the LIVE gate decision (review / test / uat / merge), without a
hand-extracted bearer token and a raw ``/board`` curl.

Two things were missing before this module existed:

1. A CLI surface for the raw columns every gate reads — ``test_state``,
   ``smoke_test``, ``test_reason``, ``test_toolchain`` (#1629),
   ``test_confirmation`` (#3357), ``review_state``, ``review_verdict``,
   ``review_of_assignment_id`` — none
   of which ``coord status`` or ``coord diagnose --stage test`` prints (see
   #1657's "diagnose --stage test" repro: it reports the *assignment row*'s
   status, never ``test_state`` itself, which was ``"running"`` at the
   moment that mattered).
2. The gate *decision*, not just the columns — in particular whether a
   recorded verdict is #1479-stale (recorded against a base/branch SHA that
   has since moved), which is otherwise unexplainable from any surface the
   operator has: a verdict can read ``passed`` while ``coord merge`` still
   refuses with ``smoke_required``.
3. #3899: whether the tree the Test stage built is the tree GitHub CI
   builds. The Test stage runs the branch as-is; CI runs the PR's merge ref
   (branch + the base's current tip), so a base that moved past the branch
   point makes ``test: passed`` and an all-red PR both correct at once. A
   passing Test decision carries a ``base_moved_note`` naming both SHAs when
   that split exists — informational, never a refusal
   (:func:`_base_moved_note`).

:func:`build_gate_report` is the read-only core (board + config + an
optional ``gh_ops`` duck-typed seam in, a :class:`GateReport` out); it
reuses ``coord.merge_queue``'s own review/smoke gate functions
(:func:`~coord.merge_queue.scan_approved_reviews`,
:func:`~coord.merge_queue.evaluate_smoke_verdict`) rather than
re-implementing the #1479 freshness math a second time, so this can never
drift from what ``coord merge``/``coord merge --plan`` actually decide.
#3273 (S-5 of #3261): any OTHER gate described in
``coord.pipeline.GATE_REGISTRY`` (today just ``"uat"``) is walked generically
rather than hardcoded here — a gate added to that registry in the future
needs no further change to this module, and one that doesn't currently
apply (not configured, an exempt issue, ...) is reported with an explicit
reason rather than silently omitted.

Read-only by construction: nothing in this module calls ``save_board``,
``save_queue``, or any ``gh`` write. The synthetic
:class:`~coord.merge_queue.QueuedMerge` built in :func:`build_gate_report`
is never persisted — it exists only to hand the existing gate functions the
duck-typed shape they expect.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from coord.confirm_test import (
    TEST_CONFIRMATION_NATIVE_UNVERIFIED,
    TEST_CONFIRMATION_UNCONFIRMED,
)
from coord.models import WORK_LIKE_TYPES, effective_issue_number

if TYPE_CHECKING:  # avoid import cycles / heavy imports at module load
    from coord.config import Config
    from coord.merge_queue import GhOps, SmokeVerdictStatus
    from coord.models import Assignment, Board

# Mirrors the MergeEvent.kind tokens merge_queue.process() already emits for
# these two refusals — same vocabulary, so grepping the daemon log for
# "smoke_required" finds both a live merge attempt AND a `coord gates` read.
REVIEW_REQUIRED = "review_required"
SMOKE_REQUIRED = "smoke_required"
# #3445: distinct from the two tokens above — a latched HUMAN_REQUIRED
# merge-queue entry (an automated conflict-fix that already gave up, #1291)
# is not "review/smoke unmet", it is "the merge itself already failed and
# needs a human (or `--override-human-required`)". Clearing review or smoke
# cannot unstick it, so it outranks both as the merge gate's headline reason
# — see `_merge_queue_state_decision` and its call site in
# `build_gate_report`.
HUMAN_REQUIRED_BLOCKED = "human_required"
# #3445 review: SKIPPED is `_merge_queue_state_decision`'s own comment's
# other "parked, needs-attention" state alongside HUMAN_REQUIRED (and
# `coord/drive.py`'s `_RETRYABLE_MERGE_STATUSES` docstring independently
# documents it as equally terminal, unlike CONFLICT, which self-heals via
# `dispatch_conflict_fix` and is deliberately NOT in this override) — so it
# gets the same headline-outranking treatment, not just HUMAN_REQUIRED.
SKIPPED_BLOCKED = "skipped"


@dataclass
class AssignmentGateRow:
    """One board row's gate-relevant columns — the raw-dump half of the report."""

    assignment_id: str | None
    type: str
    status: str | None
    branch: str | None
    machine_name: str | None
    provider_name: str | None
    dispatched_at: float | None
    is_interactive: bool | None
    # #1730: the two-number reality #1553 introduced — `issue_number` is what
    # the row is BOOKED to (the tracking/epic issue for an oracle-loop
    # slice), `for_issue_number` is what it's actually FOR (the child), when
    # set. Surfaced on every row so a query that only matched via
    # `effective_issue_number` (see `assignments_for_issue`) is legible rather
    # than silently showing rows under the "wrong" issue with no explanation.
    issue_number: int
    for_issue_number: int | None
    test_state: str | None
    smoke_test: str | None
    test_reason: str | None
    # #1629 (H-2): the toolchain that produced test_state, when resolvable.
    # None for pre-1629 rows or an unresolvable toolchain — rendered as
    # "unknown", never as a mismatch.
    test_toolchain: str | None
    # #3357: machine-readable provenance for test_state — None | "confirmed"
    # | "unconfirmed" | "refuted" | "baseline_red" (see
    # coord.confirm_test.TEST_CONFIRMATION_VALUES). None means no #2464
    # out-of-band confirmation was ever attempted for this row's current
    # test_state (a headless smoke failure, a mute-leg park, a row predating
    # this column, or a fresh `coord test --passed` not yet reaped by a
    # notify pass) — rendered as no annotation at all, never as either
    # extreme. This is the field grocery-list#36 (#3357's own evidence) was
    # filed over: `test_state="passed"` read identically whether a real run
    # backed it or nobody could even attempt one.
    test_confirmation: str | None
    review_state: str | None
    review_verdict: str | None
    review_of_assignment_id: str | None
    # #1956: WHO recorded review_verdict and HOW — "agent" (the parsed
    # common case, or None for pre-#1956 rows), "recovered", or
    # "overridden". See coord.models.Assignment.verdict_source.
    verdict_source: str | None
    verdict_source_reason: str | None
    # #3686 (remainder of #3681): "single" or "workflow" — see
    # coord.models.Assignment.mode. Normalized here (never left `None`) so
    # every `coord gates` row — including ones predating the `mode` column —
    # reads identically to the "every pre-#3681 leg ran single-agent" rule
    # coord.state.load_assignment_mode's docstring already documents, rather
    # than leaving a third place to apply that same normalization.
    mode: str


@dataclass
class GateDecision:
    """The live decision for one gate (``"review"`` | ``"test"`` | ``"merge"``)."""

    gate: str
    required: bool
    ok: bool
    reason: str | None = None
    # #1479 staleness detail — set only when this gate's refusal is a STALE
    # (not MISSING) verdict.
    anchor: str | None = None  # "base" | "branch"
    recorded_sha: str | None = None
    current_sha: str | None = None
    # #1956: True only for the "review" gate, and only when it's blocked
    # because a linked review row finished (status="done") with NO
    # parseable verdict at all — a defect, not a state. Distinguishing this
    # from an ordinary "review required but not approved" (a review that
    # simply hasn't run, or genuinely requested changes) matters: it needs
    # OPERATOR RECOVERY (see `reason` for the exact command), not another
    # dispatched review — re-dispatching just re-derives a conclusion that
    # already exists in the log, per #1956's "Not the fix" section.
    verdict_unparseable: bool = False
    # #3236: populated ONLY for gate="apply" — the apply-verdict tri-state
    # (plus "pending") `coord.drive_queue.apply_gate_status` returns:
    # "" (no gate) / "pending" / "merged_not_applied" / "applied" /
    # "apply_failed". `None` for every other gate, and for "apply" itself
    # when there is no deploy gate on this (repo, issue) at all.
    state: str | None = None
    # #2024: WHICH assignment supplied this gate's verdict. Populated for the
    # "test" gate, where the merge gate is deliberately branch-scoped (a Test
    # run measures the (branch, base) pair, #1819) and so is routinely
    # satisfied by a row that is NOT the branch's current work row — the
    # parent of a `--fix-of` round, most often. Without naming the row, `coord
    # gates` printing `test : passed` while `coord drive` holds on `test=-`
    # for the fix row reads as two components disagreeing about one fact
    # instead of two components correctly answering two different questions.
    assignment_id: str | None = None
    # #3899: populated ONLY for gate="test", and only when the Test stage
    # provably built a different tree than GitHub CI does — the base branch
    # has gained commits since the tested branch forked from it, so the
    # branch-only tree the Test stage ran is not the merge ref CI builds.
    # Purely INFORMATIONAL: it never touches `required`/`ok` (whether the
    # combined tree is actually broken is CI's question, and #2091's
    # live-CI check is what answers it). `None` means either no divergence
    # or no way to ask — never "the base is where the test left it".
    base_moved_note: str | None = None


@dataclass
class GateReport:
    repo_name: str
    issue_number: int
    branch: str | None = None
    target_branch: str | None = None
    rows: list[AssignmentGateRow] = field(default_factory=list)
    decisions: list[GateDecision] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _row_from_assignment(a: "Assignment") -> AssignmentGateRow:
    from coord.decomposition_chat import is_size_triage_review_target  # noqa: PLC0415

    # #3975: a size-triage leg is dispatched with `type="review"` only to
    # reuse coord.agent's read-only deny-list for that type — it never
    # produces a REVIEW_VERDICT and is not evidence toward the issue's
    # review gate. Label the raw row "size-triage" instead of "review" so
    # `coord gates`' row listing (and its `--json`/`report_to_dict` form)
    # can't be mistaken for the issue's actual review stage — see
    # `build_gate_report`'s `work_like` gate above, which already excludes
    # this row from ever backing a "review" GateDecision.
    row_type = (
        "size-triage"
        if a.type == "review" and is_size_triage_review_target(a.review_target)
        else (a.type or "work")
    )
    return AssignmentGateRow(
        assignment_id=a.assignment_id,
        type=row_type,
        status=a.status,
        branch=a.branch,
        machine_name=a.machine_name,
        provider_name=a.provider_name,
        dispatched_at=a.dispatched_at,
        is_interactive=None,  # backfilled by _backfill_is_interactive, best-effort
        issue_number=a.issue_number,
        for_issue_number=a.for_issue_number,
        test_state=a.test_state,
        smoke_test=a.smoke_test,
        test_reason=a.test_reason,
        test_toolchain=a.test_toolchain,
        test_confirmation=a.test_confirmation,
        review_state=a.review_state,
        review_verdict=a.review_verdict,
        review_of_assignment_id=a.review_of_assignment_id,
        verdict_source=a.verdict_source,
        verdict_source_reason=a.verdict_source_reason,
        mode=a.mode or "single",
    )


def _backfill_is_interactive(rows: list[AssignmentGateRow]) -> None:
    """Populate ``row.is_interactive`` from the ``assignments`` table.

    #748/#632: ``is_interactive`` is a real DB/wire column deliberately kept
    OFF the ``Assignment`` dataclass (see ``coord.usage.fetch_usage_rows``'s
    docstring) — every board row read via ``Board``/``Assignment`` therefore
    has no way to answer "was this the #555 interactive-review exclusion?"
    without a second, scoped, read-only query. Mutates *rows* in place;
    best-effort — any DB error (e.g. no local DB on a pure thin-client
    process, though ``coord gates`` always runs where the canonical DB
    lives) leaves every ``is_interactive`` at ``None`` rather than raising.
    """
    ids = [r.assignment_id for r in rows if r.assignment_id]
    if not ids:
        return
    try:
        from coord import sql  # noqa: PLC0415
        from coord.db import get_connection  # noqa: PLC0415

        conn = get_connection()
        placeholders = ",".join("?" for _ in ids)
        found = sql.execute(
            conn,
            f"SELECT assignment_id, is_interactive FROM assignments "
            f"WHERE assignment_id IN ({placeholders})",
            ids,
        ).fetchall()
        flags = {r["assignment_id"]: bool(r["is_interactive"]) for r in found}
    except Exception:  # noqa: BLE001 — best-effort enrichment only
        return
    for row in rows:
        if row.assignment_id in flags:
            row.is_interactive = flags[row.assignment_id]


def _select_winning_work_assignment(work_like: list["Assignment"]) -> "Assignment":
    """The work-like row whose branch/verdicts the merge gate actually
    tracks — the most-recently-dispatched one, ties won by the last in
    iteration order. Mirrors
    :func:`coord.merge_queue._select_winning_work_assignment`'s tie-break
    without requiring every row to already be ``status == 'done'`` (unlike
    that helper, this one is used for read-only diagnosis of a row that may
    still be in flight)."""
    winner = work_like[0]
    for a in work_like[1:]:
        if (a.dispatched_at or 0.0) >= (winner.dispatched_at or 0.0):
            winner = a
    return winner


def _test_in_flight_note(
    smoke_status: "SmokeVerdictStatus | None",
    matching: list["Assignment"],
) -> str | None:
    """Explain a Test-gate MISSING refusal whose work row is still ``running``.

    ``merge_queue.evaluate_smoke_verdict`` reports a row pinned at the
    transient ``"running"`` marker, with a young Test leg, as ``SMOKE_MISSING``
    ("smoke test required but no verdict recorded"). That wording is shared
    with a verdict that was genuinely never written, and the two need
    opposite responses: a Test leg that has finished on its agent but not yet
    been reaped by a notify tick still has its ``SMOKE:`` verdict on the way
    to the work row. This names the in-flight leg(s), says where the verdict
    will land, and says that the leg's own row is never where it lands, so a
    hand-recorded ``coord test <leg> --passed`` does not satisfy the gate.

    ``None`` when the refusal is not a MISSING one, or the row it names is not
    at ``running``, or no Test leg targets that row.
    """
    from coord.merge_queue import SMOKE_MISSING  # noqa: PLC0415

    if smoke_status is None or smoke_status.ok or smoke_status.kind != SMOKE_MISSING:
        return None
    work_id = smoke_status.assignment_id
    work_row = next((a for a in matching if a.assignment_id == work_id), None)
    if work_row is None or work_row.test_state != "running":
        return None
    legs = [
        a for a in matching
        if a.type == "smoke" and a.review_of_assignment_id == work_id
    ]
    if not legs:
        return None
    leg_desc = ", ".join(
        f"{leg.assignment_id} (status={leg.status or '?'})" for leg in legs
    )
    return (
        f"test verdict not recorded YET, not lost: work row {work_id} is "
        f"test_state='running' with Test leg(s) {leg_desc} reporting onto it. "
        "A finished leg's SMOKE: verdict is written onto "
        f"{work_id} when a notify tick reaps the leg — never onto the leg's "
        "own row, whose test_state/smoke_test columns stay empty by design, "
        f"so `coord test <leg> --passed` does not clear this gate. Wait for "
        f"the next notify tick, or record the verdict on {work_id} itself."
    )


def assignments_for_issue(
    board: "Board", repo_name: str, issue_number: int
) -> list["Assignment"]:
    """Every board row (active + completed) belonging to
    ``(repo_name, issue_number)``, oldest dispatch first.

    #1730: matches on the raw ``issue_number`` (a tracking issue keeps
    finding its own rows) OR the #1553 *effective* issue — a
    ``for_issue_number`` resolving to *issue_number* means the row's work is
    FOR the issue being asked about even though it is booked to a different
    (tracking) issue.

    Extracted from :func:`build_gate_report` (#3072) so the dashboard's
    milestone roster selects rows by exactly the same predicate ``coord
    gates`` does, rather than growing a second, subtly-different "find this
    issue's assignments" scan that would drift the moment the effective-issue
    rule changes again.
    """
    matching = [
        a
        for a in (list(board.active) + list(board.completed))
        if a.repo_name == repo_name
        and (a.issue_number == issue_number or effective_issue_number(a) == issue_number)
    ]
    matching.sort(key=lambda a: a.dispatched_at or 0.0)
    return matching


def gate_columns_for_issue(
    board: "Board", repo_name: str, issue_number: int
) -> AssignmentGateRow | None:
    """The gate columns of the work-like row that ``coord gates`` treats as
    winning for ``(repo_name, issue_number)`` — or ``None`` when the board
    has no work-like row for it at all (#3072).

    The cheap, **board-only** half of :func:`build_gate_report`: same row
    selection (:func:`assignments_for_issue` +
    :func:`_select_winning_work_assignment`), same
    :class:`AssignmentGateRow` projection, but none of the live gate
    *decision* — no ``gh`` branch/base SHA lookups, no merge-queue load, no
    ``is_interactive`` DB backfill. That matters for the caller this exists
    for: the dashboard's milestone roster renders gate columns for every
    entry in a work order at once, and paying ``build_gate_report``'s live
    lookups N times per page load would be a per-request fan-out for a
    decision it does not display. Callers that need "*why* would this
    refuse" still want :func:`build_gate_report`.
    """
    work_like = [
        a
        for a in assignments_for_issue(board, repo_name, issue_number)
        if a.type in WORK_LIKE_TYPES
    ]
    if not work_like:
        return None
    return _row_from_assignment(_select_winning_work_assignment(work_like))


def _find_verdict_unparseable_review(
    entry: "mq.QueuedMerge", board: "Board",
) -> "Assignment | None":
    """Return a review row linked to *entry*'s work chain that finished
    (``status == "done"``) with NO parseable ``review_verdict`` at all, or
    ``None`` (#1956).

    This is the exact defect #1956 reports: a review session completes —
    sometimes with a full, well-reasoned body ending in ``END_REVIEW`` — but
    the reviewer never emitted the machine-readable ``REVIEW_VERDICT:``
    header, so ``review_verdict`` stays ``NULL`` forever.  Before this,
    ``has_approved_review`` reports exactly the same "not approved" for this
    row as it would for a review that simply hasn't run yet, or one that
    genuinely requested changes — three very different situations rendered
    identically. Surfacing this distinctly here lets :func:`build_gate_report`
    give the operator the actual recovery command instead of a generic
    "review required but not approved" that suggests re-dispatching (which
    #1956 explicitly calls out as "Not the fix" — it just re-derives a
    conclusion already sitting in the log, and is a coin flip whether the
    next attempt drops the header too).

    Reuses :func:`coord.merge_queue._chain_work_ids` and
    :func:`coord.merge_queue._review_covers_chain` (#4269) — the same
    chain-membership test :func:`~coord.merge_queue.has_approved_review`
    walks, including a scoped review not yet repointed onto this chain
    (``review_scoped_work_id``) — so this never drifts from what that
    function actually considers "linked to this entry".  When more than one
    such row exists, the most recently dispatched one is returned.
    """
    from coord import merge_queue as mq  # noqa: PLC0415

    pool = list(getattr(board, "completed", []) or []) + list(getattr(board, "active", []) or [])
    branch_work_ids = mq._chain_work_ids(entry, pool)  # noqa: SLF001
    if not branch_work_ids:
        return None
    candidates = [
        a for a in pool
        if getattr(a, "type", None) == "review"
        and mq._review_covers_chain(a, branch_work_ids)  # noqa: SLF001
        and getattr(a, "status", None) == "done"
        and getattr(a, "review_verdict", None) is None
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda a: getattr(a, "dispatched_at", None) or 0.0)
    return candidates[-1]


def _gate_a_exempt_note_for_winner(
    issue_number: int, repo_cfg, config: "Config | None", gh_ops: "GhOps | None",
) -> str | None:
    """(#3202) ``coord gates``-facing surfacing of a milestone that carries
    a Gate-A contract AND exempts one or more issues from the acceptance-
    slice gate — one of the two surfaces (alongside the pre-dispatch guard,
    :func:`coord.milestone_dispatch.issue_oracle_ready`) the issue names as
    "where a milestone [is] already in that state", so an operator reading
    ``coord gates`` output sees the exposure without having to already know
    to go look at the manifest by hand.

    ``Assignment`` carries no ``milestone_number`` column of its own (that
    field lives on the pre-dispatch ``Proposal`` only, spent the moment a
    dispatch is recorded) — so this resolves it the same way
    :func:`coord.branch_model.resolve_base_branch_for_issue_number` resolves
    a milestone issue's base branch just above this call site: a live
    ``get_issue`` lookup, gated behind *gh_ops* actually implementing it.
    Looked up against *issue_number* — the issue the caller actually asked
    ``coord gates`` about, i.e. ``report.issue_number`` — rather than the
    winning row's own (possibly-tracking-issue) ``issue_number``/
    ``for_issue_number``, since that's the milestone membership an operator
    reading this report means.

    ``None`` (nothing to append) when: *config*/*repo_cfg* aren't in hand,
    the repo has no acceptance driver configured at all (cheapest possible
    short-circuit — never spends an issue fetch a milestone-unaware repo has
    no use for), or *gh_ops* doesn't implement the (optional, like
    :meth:`GhOps.branch_has_merge_commit` and friends) ``get_issue``/
    ``get_repo_file`` reads — including the common ``gh_ops=None`` case,
    i.e. a caller that didn't ask for live lookups at all (every existing
    ``FakeGh`` test stub predates both methods, so this is a true no-op
    against the whole existing test suite until a stub opts in). Delegates
    the actual manifest/contract fetch, detection and wording entirely to
    :func:`coord.acceptance.fetch_gate_a_exempt_warning` — the SAME function
    :func:`coord.review._fetch_gate_a_exempt_warning` delegates to (and, one
    level down, the same ``gate_a_exempt_exposure``/``gate_a_exempt_warning``
    primitives :func:`coord.diagnose.gate_a_exempt_exposure_lines` renders
    for a caller with a manifest/contract already in hand) — so this can
    never drift from what those other surfaces say about the same state.
    Fail-open on any error: advisory only, never worth failing ``coord
    gates`` over.
    """
    if config is None or repo_cfg is None or not config.acceptance.has_driver(repo_cfg.name):
        return None
    get_issue = getattr(gh_ops, "get_issue", None)
    file_fetcher = getattr(gh_ops, "get_repo_file", None)
    if get_issue is None or file_fetcher is None:
        return None
    try:
        issue_data = get_issue(repo_cfg.github, issue_number) or {}
        milestone = issue_data.get("milestone") or {}
        milestone_number = milestone.get("number") if isinstance(milestone, dict) else None
        if milestone_number is None:
            return None

        from coord.acceptance import fetch_gate_a_exempt_warning  # noqa: PLC0415

        return fetch_gate_a_exempt_warning(
            config, repo_cfg, milestone_number, file_fetcher=file_fetcher,
        )
    except Exception:  # noqa: BLE001 — advisory only, never break `coord gates`
        return None


def _exempt_dependency_notes_for_winner(
    issue_number: int, repo_cfg, config: "Config | None", gh_ops: "GhOps | None",
) -> list[str]:
    """(#3212) ``coord gates``-facing surfacing of an exemption whose
    justification names another issue as covering it, when that promise is
    unmet — a milestone's manifest saying "#6 needs no acceptance slice,
    covered by #2" is only true once #2 has actually landed (and produced
    its declared artifact, if any); nothing previously re-checked that.

    Sibling to :func:`_gate_a_exempt_note_for_winner` immediately above: same
    "resolve the milestone via a live ``get_issue`` lookup against
    *issue_number*" approach, delegating detection entirely to
    :func:`coord.acceptance.fetch_exempt_dependency_warnings` so this never
    re-derives the manifest fetch or the unmet-dependency check
    independently (the same one-fetch-and-detect-seam discipline #3202's
    module note in ``coord/acceptance.py`` already established).

    ``[]`` (nothing to append) under the same conditions
    :func:`_gate_a_exempt_note_for_winner` bails on, plus: *gh_ops* doesn't
    implement ``issue_is_closed`` — the dependency check itself has nothing
    to run against, so this must not silently fall back to a live ``gh``
    call a test double never opted into (every existing ``FakeGh`` predates
    this method, same as ``get_issue``/``get_repo_file`` above). Fail-open on
    any error: advisory only, never worth failing ``coord gates`` over.
    """
    if config is None or repo_cfg is None or not config.acceptance.has_driver(repo_cfg.name):
        return []
    get_issue = getattr(gh_ops, "get_issue", None)
    file_fetcher = getattr(gh_ops, "get_repo_file", None)
    issue_is_closed = getattr(gh_ops, "issue_is_closed", None)
    if get_issue is None or file_fetcher is None or issue_is_closed is None:
        return []
    try:
        issue_data = get_issue(repo_cfg.github, issue_number) or {}
        milestone = issue_data.get("milestone") or {}
        milestone_number = milestone.get("number") if isinstance(milestone, dict) else None
        if milestone_number is None:
            return []

        from coord.acceptance import fetch_exempt_dependency_warnings  # noqa: PLC0415

        return fetch_exempt_dependency_warnings(
            config, repo_cfg, milestone_number,
            file_fetcher=file_fetcher, issue_is_closed=issue_is_closed,
        )
    except Exception:  # noqa: BLE001 — advisory only, never break `coord gates`
        return []


def _iso(ts: float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _merge_queue_state_decision(
    repo_name: str, issue_number: int, fallback_assignment_id: str | None,
) -> GateDecision | None:
    """The REAL, persisted ``merge_queue`` row's state for
    ``(repo_name, issue_number)``, or ``None`` when no such row exists
    (#3445).

    This is deliberately a *second* read, distinct from the synthetic
    ``QueuedMerge`` :func:`build_gate_report` builds via
    ``mq.live_gate_entry`` to feed the review/test/registry gate checks:
    that object is constructed fresh on every call and never persisted, so
    it always carries the dataclass default ``state=PENDING`` — it was
    never going to surface a *latched* CONFLICT/HUMAN_REQUIRED/SKIPPED.
    Before this, ``coord gates`` had no read of the real merge-queue table
    at all, so an issue whose entry had already given up (an automated
    conflict-fix exhausting its one retry, #1291, or a stale-rebase worker
    refusing to push a non-content-preserving rebase) reported
    ``merge : BLOCKED — smoke_required`` — true in isolation, but not the
    reason nothing is moving: clearing the smoke gate cannot unstick a
    HUMAN_REQUIRED entry, only a human (or ``coord merge --only <aid>
    --override-human-required``) can.

    Matched on ``(repo_name, issue_number)`` — the same two facts
    :func:`coord.drive_state._merge_entry` matches the raw ``merge_queue``
    row against for exactly the same reason (a fix-chain may have re-keyed
    the entry's ``assignment_id`` to a newer work row) — with
    *fallback_assignment_id* (the winning work row `build_gate_report`
    already selected) preferred when more than one row matches.

    Fail-open like every other best-effort DB read in this module
    (``_backfill_is_interactive``, ``_apply_gate_decision``): an
    unreachable DB degrades to "no merge-queue line" rather than failing
    the whole ``coord gates`` read.
    """
    try:
        from coord import merge_queue as mq  # noqa: PLC0415

        entries = mq.load_queue()
    except Exception:  # noqa: BLE001 — advisory only, see docstring
        return None

    matches = [
        e for e in entries
        if e.repo_name == repo_name and e.issue_number == issue_number
    ]
    if not matches:
        return None
    if fallback_assignment_id:
        by_aid = [e for e in matches if e.assignment_id == fallback_assignment_id]
        if by_aid:
            matches = by_aid
    # First match in list order — not the most recent — mirroring
    # `coord.drive_state._merge_entry` (the docstring's own cited
    # precedent for matching on this same `(repo_name, issue_number)` pair):
    # when more than one row matches and none matches *fallback_assignment_id*
    # (e.g. a retarget/new branch for the same issue left an old row behind),
    # `coord gates` must agree with the other `merge_queue` consumers
    # (`coord drive-queue block-log`, `coord status`, `_decide_merge`) on
    # which row is "the" entry, or the same issue reads differently on
    # different surfaces (#3445 review).
    entry = matches[0]

    state = (entry.state or "").upper()
    # PENDING/MERGING/MERGED (and any future non-terminal state) read as
    # "nothing to escalate here" — the raw state name is still shown, but
    # unadorned. CONFLICT/HUMAN_REQUIRED/SKIPPED are the parked, needs-
    # attention states. Delegated to `mq._state_to_plan_status` — the
    # CANONICAL classifier for this exact question (`PENDING`->READY,
    # `MERGING`->MERGING, `MERGED`->MERGED, anything else, including any
    # future/unknown state -> NEEDS_ATTENTION) — rather than a second,
    # hand-maintained tuple of "which states need attention" that could
    # silently drift from it (#2096, #3445 review). That classifier fails
    # CLOSED on an unrecognized state; re-deriving the tri-state locally
    # would fail open instead, exactly the "gate must be able to fail"
    # pattern this repo's review checklist calls out.
    ok = mq._state_to_plan_status(entry.state or "") != mq.PLAN_NEEDS_ATTENTION

    reason: str | None = None
    if state == "HUMAN_REQUIRED":
        aid = entry.assignment_id or fallback_assignment_id or "<assignment-id>"
        if not entry.error:
            detail_lines = ["no reason recorded"]
        elif mq._human_required_reason_known(entry.error):
            detail_lines = [entry.error]
        else:
            # The text on the row matches no HUMAN_REQUIRED reason this
            # codebase writes, so it is a leftover from an earlier, unrelated
            # event, not the reason the entry latched.
            detail_lines = [
                f"latch reason unrecorded (last error: {entry.error})"
            ]
        latched = _iso(entry.last_attempt)
        if latched:
            detail_lines.append(
                f"as of last merge-queue write {latched} — this timestamp "
                "does not advance while the entry is parked, so treat it as "
                "a LOWER BOUND on when it latched, not necessarily still "
                "current (#3445)"
            )
        else:
            detail_lines.append(
                "latched time unknown — no merge-queue attempt timestamp "
                "recorded on this entry"
            )
        detail_lines.append(
            f"override: coord merge --only {aid} --override-human-required "
            "'<reason>'"
        )
        reason = "\n".join(detail_lines)
    elif not ok:
        reason = entry.error or None

    return GateDecision(
        gate="merge_queue",
        required=False,
        ok=ok,
        reason=reason,
        state=state or None,
        assignment_id=entry.assignment_id or None,
    )


def _apply_gate_decision(repo_name: str, issue_number: int) -> GateDecision | None:
    """The ``"apply"`` :class:`GateDecision` for *(repo_name, issue_number)*,
    or ``None`` when there is no ``--hold-after`` deploy-gate entry for it in
    the drive queue at all (#3236).

    Reads the drive_queue row the same way ``coord drive-queue list``/
    ``status`` do (:func:`coord.state.list_drive_queue` +
    :func:`coord.drive_queue.entries_from_rows`) and renders its tri-state
    through the exact same :func:`coord.drive_queue.apply_gate_status`
    ``coord drive-queue``'s own ``_hold_lines`` calls — one function
    answering "what is this gate's apply status", never two that could
    silently drift apart (#2096).

    Fail-open, mirroring :func:`_backfill_is_interactive` immediately above:
    an unreachable board/DB (or a thin client with no local drive_queue
    table) degrades to "no apply gate reported" rather than failing the
    whole ``coord gates`` read — advisory only, exactly like every other
    best-effort enrichment in this module.
    """
    try:
        from coord.drive_queue import apply_gate_status, entries_from_rows, entry_key  # noqa: PLC0415
        from coord.state import list_drive_queue  # noqa: PLC0415

        entries = entries_from_rows(list_drive_queue(repo_name))
        wanted = entry_key(repo_name, issue_number)
        entry = next((e for e in entries if e.key == wanted), None)
    except Exception:  # noqa: BLE001 — see docstring
        return None
    if entry is None or not entry.hold_after:
        return None

    state, detail = apply_gate_status(entry)
    if state in ("", "pending"):
        # "pending" (armed, not yet fired — nothing has merged yet) has
        # nothing new to say beyond the review/test/merge decisions already
        # printed: the apply question only becomes meaningful once the gate
        # has actually fired. Staying silent here keeps every ORDINARY
        # `--hold-after` deploy gate (a release/restart note with no
        # apply-verdict use at all — the overwhelming common case, see the
        # existing hold-after tests) rendering exactly as it did before
        # #3236, instead of growing a "not yet merged" line that only
        # restates what "hold-after" already said.
        return None
    ok = state == "applied"
    return GateDecision(gate="apply", required=True, ok=ok, reason=detail or None, state=state)


def build_gate_report(
    board: "Board",
    config: "Config",
    repo_name: str,
    issue_number: int,
    gh_ops: "GhOps | None" = None,
) -> GateReport:
    """Read-only: board rows + the live review/test/merge gate decision for
    one ``(repo_name, issue_number)``.

    *gh_ops* (optional, duck-typed like ``coord.merge_queue.GhOps`` —
    normally ``coord.github_ops`` itself) backs the #1479 freshness
    comparison with LIVE branch/base SHAs and the branch's patch-id, mirroring
    exactly what ``coord.merge_queue.process()`` populates on a
    :class:`~coord.merge_queue.QueuedMerge` entry before evaluating its
    gates (see that function's #821/#1475/#1479 comments). Passing ``None``
    skips every live lookup — the decision section then reports only what
    the recorded verdict's own stored anchors already imply (the same
    fail-open convention #821/#1475 established), and the target branch
    resolution falls back to ``repo.default_branch`` without a milestone
    lookup.
    """
    from coord import merge_queue as mq  # noqa: PLC0415

    # #1730's raw-or-effective issue matching, and the oldest-first ordering,
    # now live in `assignments_for_issue` — shared with #3072's
    # `gate_columns_for_issue` so the dashboard cannot select a different row
    # than this command reports on.
    matching = assignments_for_issue(board, repo_name, issue_number)
    report = GateReport(repo_name=repo_name, issue_number=issue_number)
    if not matching:
        report.notes.append(
            f"no assignments found on the board for {repo_name}#{issue_number}"
        )
        return report

    report.rows = [_row_from_assignment(a) for a in matching]
    _backfill_is_interactive(report.rows)

    repo_cfg = config.repo(repo_name) if config is not None else None
    if repo_cfg is None:
        report.notes.append(
            f"repo {repo_name!r} not in coordinator.yml — gate decision unavailable "
            "(the raw columns above are still authoritative)"
        )
        return report

    work_like = [a for a in matching if a.type in WORK_LIKE_TYPES]
    if not work_like:
        report.notes.append(
            "no work-like assignment (work/test-author/mock-author) for this "
            "issue — gate decision unavailable"
        )
        return report

    winner = _select_winning_work_assignment(work_like)
    report.branch = winner.branch

    gate_a_exempt_note = _gate_a_exempt_note_for_winner(issue_number, repo_cfg, config, gh_ops)
    if gate_a_exempt_note:
        report.notes.append(gate_a_exempt_note)
    report.notes.extend(
        _exempt_dependency_notes_for_winner(issue_number, repo_cfg, config, gh_ops)
    )

    if not winner.branch:
        report.notes.append(
            f"winning work assignment {winner.assignment_id!r} has no branch — "
            "gate decision unavailable"
        )
        return report

    if gh_ops is not None:
        from coord.branch_model import resolve_base_branch_for_issue_number  # noqa: PLC0415

        target_branch = resolve_base_branch_for_issue_number(
            repo_cfg, repo_cfg.github, issue_number,
        )
    else:
        target_branch = repo_cfg.default_branch
    report.target_branch = target_branch

    # A synthetic QueuedMerge — never persisted (this module never calls
    # save_queue) — duck-typed identically to a real queue entry so it can be
    # handed straight to merge_queue's own gate functions instead of a
    # second, driftable reimplementation of the #1479 freshness math.
    #
    # #821/#1479: `mq.live_gate_entry` also populates the freshness anchors
    # LIVE (when *gh_ops* is supplied) — mirrors exactly what
    # merge_queue.process() does before evaluating the review/smoke gates.
    # This matters because has_approved_review does NOT itself backfill
    # branch_head_sha (only evaluate_smoke_verdict opportunistically
    # backfills base/branch SHAs and patch-id on demand) — without doing it
    # here, a row that never went through a live `coord merge`/auto-drain
    # tick would show every staleness check as a silent no-op.
    # #2085: this construction used to live inline here; it is now shared
    # with every other caller that gate-checks a raw work Assignment
    # (`merge_queue.enqueue_approved_work`, `coord.notify`'s stalled-dispatch
    # recovery, `coord.diagnose`'s stage-work recovery, `coord.commands.
    # merge`'s auto-enqueue scan) via `mq.live_gate_entry`, so this report
    # can never drift from what those call sites decide (#2096: one function
    # answering one question, not several that happen to agree today).
    # When *gh_ops* is None the anchors stay unpopulated — and, since #2085,
    # `has_approved_review` treats an unset branch head as UNCONFIRMED
    # rather than "nothing to compare, trust the verdict": a review carrying
    # a `review_head_sha` reports the review gate BLOCKED, not READY, when
    # this diagnostic has no live GitHub access. That is intentional — a
    # `coord gates` run with no `gh_ops` must not report "merge READY" for
    # something a real `coord merge --dry-run` (which always has `gh_ops`)
    # would refuse; see `tests/test_gates.py::
    # test_gh_ops_none_skips_live_lookups_fail_open`.
    entry = mq.live_gate_entry(winner, repo_cfg.github, target_branch, gh_ops)

    review_required = mq.requires_review(entry, config)
    review_ok = True
    review_reason: str | None = None
    review_verdict_unparseable = False
    if review_required:
        review_scan = mq.scan_approved_reviews(
            entry,
            board,
            gh_ops,
            ancillary_files=repo_cfg.ancillary_files,
            ancillary_gh_ops=gh_ops,
        )
        review_ok = review_scan.approved
        if not review_ok:
            # #2704: `unknown_head` means the branch head could not be
            # confirmed at all — never collapse that into "not approved",
            # which asserts a refusal this scan never actually confirmed.
            # Mirrors `merge_queue.merge_gate_failures`/`_entry_gate_status`
            # exactly, so this report can never drift from what a live
            # `coord merge`/`coord drive-queue diagnose` decides (#2096).
            if review_scan.unknown_head:
                review_reason = mq.UNKNOWN_BRANCH_HEAD_REASON
            else:
                # #1956: don't lump "verdict capture failed" in with the
                # generic "not approved" — a review row that finished with no
                # parseable verdict needs OPERATOR RECOVERY, not another
                # dispatched review (see _find_verdict_unparseable_review's
                # docstring). Checked only on the refusal path — a review
                # that actually approved never reaches here.
                unparseable = _find_verdict_unparseable_review(entry, board)
                if unparseable is not None:
                    review_verdict_unparseable = True
                    review_reason = (
                        f"review {unparseable.assignment_id!r} finished with "
                        "NO parseable verdict (#1956) — needs operator "
                        "recovery, not a pending/failed review: `coord "
                        f"report-result --assignment "
                        f"{unparseable.assignment_id} --verdict "
                        "<approve|request-changes> --verdict-source "
                        'recovered --verdict-reason "<why>" --body-file '
                        "<extracted-review.md>`"
                    )
                else:
                    review_reason = "review required but not approved"
    report.decisions.append(
        GateDecision(
            gate="review", required=review_required, ok=review_ok, reason=review_reason,
            verdict_unparseable=review_verdict_unparseable,
        )
    )

    smoke_required = mq.requires_smoke(entry, config)
    smoke_status = mq.evaluate_smoke_verdict(entry, board, gh_ops) if smoke_required else None
    test_ok = (not smoke_required) or bool(smoke_status and smoke_status.ok)
    test_decision = GateDecision(gate="test", required=smoke_required, ok=test_ok)
    if smoke_status is not None:
        # #2024: recorded on BOTH paths, not just the refusal — "which row is
        # this verdict actually about" is the question a green summary hides.
        test_decision.assignment_id = smoke_status.assignment_id
    if smoke_status is not None and not smoke_status.ok:
        test_decision.reason = smoke_status.message
        test_decision.anchor = smoke_status.anchor
        test_decision.recorded_sha = smoke_status.recorded_sha
        test_decision.current_sha = smoke_status.current_sha
    if test_ok and smoke_required:
        # #3899: only on the GREEN path — a Test gate that is already
        # refusing says plenty on its own, and a #1479 STALE refusal is
        # frequently this very base move seen through a gate that DOES act
        # on it. The silent case is the one worth a note: `test: passed`
        # for a tree GitHub CI never built.
        verdict_row = next(
            (
                a for a in matching
                if a.assignment_id == (test_decision.assignment_id or winner.assignment_id)
            ),
            None,
        )
        test_decision.base_moved_note = _base_moved_note(
            repo_cfg, target_branch, verdict_row, gh_ops,
        )
    report.decisions.append(test_decision)

    # #2024: the two readings, reconciled by SAYING WHICH ROW EACH IS ABOUT.
    # The merge gate is branch-scoped by design (#1819: a Test run measures the
    # (branch, base) pair), so on a `--fix-of` chain — where every round is a
    # new work row on the SAME branch — it is routinely satisfied by the
    # PARENT's verdict. The per-iteration readers (`coord drive`'s
    # `work_test_state`, `dispatch_pending_reviews`, `auto_loop`'s #1612 gate)
    # key on the CURRENT row's own verdict and correctly hold when it is
    # empty. Both are right; only the summary was silent about the difference,
    # which is what turned a blocked pipeline into an invisible one (25 min,
    # then 160 min, on vimcode#635).
    if (
        test_ok
        and smoke_required
        and test_decision.assignment_id
        and winner.assignment_id
        and test_decision.assignment_id != winner.assignment_id
        and winner.test_state not in ("passed", "skipped")
    ):
        report.notes.append(
            f"test PASSED is the branch-scoped merge reading: the verdict was "
            f"recorded on {test_decision.assignment_id}, not on this branch's "
            f"current work row {winner.assignment_id} "
            f"(review_iteration={winner.review_iteration or 0}, "
            f"test_state={winner.test_state or 'none'}). Per-iteration readers "
            "— `coord drive`'s Test stage and review auto-dispatch "
            "(pipeline.test_precedes_review) — gate on the CURRENT row's own "
            "verdict, so review dispatch can still be held while this line "
            "reads passed. Record one with `coord test "
            f"{winner.assignment_id} --passed` (or --skipped) once the fix "
            "round has actually been tested (#2024)."
        )

    in_flight_note = _test_in_flight_note(smoke_status, matching)
    if in_flight_note:
        report.notes.append(in_flight_note)

    # #3273 (S-5 of #3261): walk every OTHER registry-backed gate (today just
    # "uat" — "review"/"test" stay the bespoke blocks above, since they carry
    # richer per-gate detail — #1479 SHA staleness anchors, #1956 verdict-
    # unparseable detection — that doesn't fit GateSpec's generic
    # ``(ok, message)`` evaluator shape; see #3273's epic-closing comment on
    # #3261 for why that's a real seam, not an oversight). This is what lets
    # a gate added to `coord.pipeline.GATE_REGISTRY` in the future show up
    # here with zero further changes to this module, and it's what fixes the
    # actual #3273 gap: before this, `coord gates` never even asked about
    # UAT, so it could print "merge READY" for an entry `coord merge` would
    # refuse outright on `uat_required`.
    from coord.pipeline import GATE_REGISTRY  # noqa: PLC0415

    registry_decisions: dict[str, GateDecision] = {}
    for gate_name, spec in GATE_REGISTRY.items():
        if gate_name in ("review", "test"):
            continue  # already covered by the bespoke blocks above
        gate_required = spec.applies(entry, config)
        if not gate_required:
            decision = GateDecision(
                gate=gate_name,
                required=False,
                ok=True,
                reason=spec.explain_inapplicable(entry, config)
                if spec.explain_inapplicable is not None
                else None,
            )
        else:
            gate_ok, gate_message = spec.evaluate(entry, board, config, gh_ops)
            decision = GateDecision(
                gate=gate_name,
                required=True,
                ok=gate_ok,
                reason=(gate_message or None) if not gate_ok else None,
            )
        registry_decisions[gate_name] = decision
        report.decisions.append(decision)

    # #3445: the REAL, persisted merge-queue row — distinct from the
    # synthetic `entry` above, which always reads state=PENDING (see
    # `_merge_queue_state_decision`'s docstring). Read AFTER the registry
    # gates so it can be reported alongside them, but consulted FIRST below
    # when deciding the merge gate's headline reason: a latched
    # HUMAN_REQUIRED (or SKIPPED, #3445 review) entry is the actual reason
    # nothing is moving, and no amount of review/smoke/registry-gate
    # clearing can unstick it. CONFLICT is deliberately NOT in this set — it
    # self-heals via `dispatch_conflict_fix` (#1474), so it does not outrank
    # the normal review/smoke headline.
    mq_state_decision = _merge_queue_state_decision(
        repo_name, issue_number, winner.assignment_id,
    )
    if mq_state_decision is not None:
        report.decisions.append(mq_state_decision)

    merge_blocked_gate: str | None = None
    if mq_state_decision is not None and mq_state_decision.state in (
        "HUMAN_REQUIRED", "SKIPPED",
    ):
        # #3445 review: the full detail (reason, latched-time caveat,
        # override command) is already rendered on the "merge-queue" line
        # `format_gate_report` prints alongside this one — keep the
        # presentation cross-reference ("see the merge-queue line above...")
        # OUT of this data field, since `merge.reason` is also consumed
        # verbatim by non-CLI-rendering readers with no such line above it
        # (`coord.queue_diagnose`'s `_gates()` probe). This field stays a
        # short, state-only headline; `format_gate_report` adds the
        # cross-reference itself, only where the referent actually exists.
        token = (
            HUMAN_REQUIRED_BLOCKED
            if mq_state_decision.state == "HUMAN_REQUIRED"
            else SKIPPED_BLOCKED
        )
        merge_blocked_gate = f"{token} — {mq_state_decision.state}"
    elif review_required and not review_ok:
        merge_blocked_gate = REVIEW_REQUIRED
    elif smoke_required and not test_ok:
        merge_blocked_gate = SMOKE_REQUIRED
    else:
        for gate_name, decision in registry_decisions.items():
            if decision.required and not decision.ok:
                merge_blocked_gate = f"{gate_name}_required"
                break
    merge_decision = GateDecision(
        gate="merge", required=True, ok=merge_blocked_gate is None, reason=merge_blocked_gate,
    )
    report.decisions.append(merge_decision)
    if merge_decision.ok:
        gate_names_summary = "/".join(["review", "test", *registry_decisions.keys()])
        report.notes.append(
            f"merge READY reflects the {gate_names_summary} gates only — CI checks "
            "and the #1318 epic-closing-keyword guard are evaluated live by "
            "`coord merge`/`coord merge --plan`, not by `coord gates`."
        )

    # #3236: the apply-verdict gate, appended ONLY when a --hold-after entry
    # actually exists for this (repo, issue) in the drive queue — the
    # overwhelming common case has no deploy gate at all, and the review/
    # test/merge decisions above are unconditional per-repo concerns while
    # this one is opt-in per-entry, so it stays silent rather than printing
    # a "not required" line on every issue that never used it.
    apply_decision = _apply_gate_decision(repo_name, issue_number)
    if apply_decision is not None:
        report.decisions.append(apply_decision)

    return report


def _short_sha(sha: str | None) -> str:
    return sha[:7] if sha else "unknown"


def _base_moved_note(
    repo_cfg,
    target_branch: str | None,
    verdict_row: "Assignment | None",
    gh_ops: "GhOps | None",
) -> str | None:
    """(#3899) The note for a Test verdict whose tree GitHub CI never built.

    The Test stage checks the branch out as-is and runs the suite on it; it
    does not merge or rebase the base in first (the invariant
    ``coord.merge_queue.has_smoke_verdict``'s #3443 block already relies
    on). GitHub, meanwhile, runs every PR check against the **merge ref** —
    the branch combined with the base's current tip. The two trees are the
    same only while the base has gained nothing since the branch forked
    from it, so a base that moved past the branch point is exactly the
    shape that shows ``test: passed`` next to an all-red PR
    (quadraui#2028's whole fix budget went green on the branch while CI
    stayed red for a failure that only existed once a sibling PR's change
    to the base combined with this branch's diff).

    Anchored on the verdict row's recorded ``test_head_sha`` (#1479's
    Test-gate anchor — the branch tip as it was when the suite ran), not on
    the branch's current head, so the note describes the tree that was
    actually **tested** even after a later rebase. Asking GitHub for the
    merge-base of that recorded tip is equivalent to having recorded the
    merge-base at test time: the target branch only ever grows forward, so
    it can never rewrite the history the tested tip forked from.

    ``None`` — say nothing — whenever the question cannot be answered
    rather than when it is answered "no": no verdict row, no recorded
    branch anchor, no live GitHub access, a *gh_ops* that doesn't implement
    the reads (every pre-#3899 test double, so this is a true no-op against
    them), or any error. The one case that returns a note is a positively
    confirmed divergence.
    """
    if verdict_row is None or gh_ops is None or repo_cfg is None or not target_branch:
        return None
    get_base_divergence = getattr(gh_ops, "get_base_divergence", None)
    get_branch_sha = getattr(gh_ops, "get_branch_sha", None)
    if get_base_divergence is None or get_branch_sha is None:
        return None
    tested_head = getattr(verdict_row, "test_head_sha", None)
    if not tested_head:
        return None
    try:
        divergence = get_base_divergence(repo_cfg.github, tested_head, target_branch)
        if not divergence:
            return None
        tested_base_sha, moved_by = divergence
        current_base_sha = get_branch_sha(repo_cfg.github, target_branch)
    except Exception:  # noqa: BLE001 — informational only, never break `coord gates`
        return None
    if not current_base_sha or not tested_base_sha or tested_base_sha == current_base_sha:
        return None
    commits = "1 commit" if moved_by == 1 else f"{moved_by} commits"
    return (
        f"base moved: the Test stage built this branch on top of {target_branch} at "
        f"{_short_sha(tested_base_sha)}, but {target_branch} is now at "
        f"{_short_sha(current_base_sha)} ({commits} ahead of the branch point). "
        f"GitHub CI builds the PR's merge ref — branch + {target_branch}@"
        f"{_short_sha(current_base_sha)} — so a green Test verdict here can sit "
        "next to red checks without either being wrong (#3899). Informational: "
        "the live CI state is the gate on that combined tree, not this verdict."
    )


def _row_test_confirmation(report: "GateReport", assignment_id: str | None) -> str | None:
    """The ``test_confirmation`` provenance carried by the row *assignment_id*
    names, or ``None`` when unknown/unset (#3357).

    ``test.assignment_id`` (#2024) already names WHICH row supplied the live
    test-gate verdict — routinely not ``winner`` on a ``--fix-of`` chain, see
    the module docstring's #2024 section — so this looks that exact row up in
    ``report.rows`` rather than re-deriving "the winning row" a second way.
    ``None`` when *assignment_id* is unset (a gate report built without a
    live smoke-status lookup) or names a row this report didn't collect —
    both fail open to "say nothing", never to a wrong confirmation state.
    """
    if not assignment_id:
        return None
    row = next((r for r in report.rows if r.assignment_id == assignment_id), None)
    return row.test_confirmation if row is not None else None


def format_gate_report(report: GateReport) -> str:
    """Human-readable rendering of *report* for the CLI's default (non-JSON) output."""
    lines: list[str] = [f"gates {report.repo_name}#{report.issue_number}"]

    for row in report.rows:
        lines.append(
            f"  [{row.type}] {row.assignment_id or '?'}  status={row.status}  "
            f"branch={row.branch or '-'}  machine={row.machine_name or '-'}"
            + (f"  provider={row.provider_name}" if row.provider_name else "")
            + (f"  interactive={row.is_interactive}" if row.is_interactive is not None else "")
            # #3686 (remainder of #3681): only printed for a Work leg — every
            # other type ("review"/"test"/"fix"/...) always records "single"
            # trivially (mode is gated on `type == "work"` at dispatch time,
            # see coord.state._record_dispatched_local), so showing it there
            # would just be noise.
            + (f"  mode={row.mode}" if row.type == "work" else "")
            # #1730: legible two-number reality — only printed when the row's
            # attribution differs from the issue it's booked to, so an
            # ordinary row (no `for_issue_number`, or one equal to
            # `issue_number`) renders exactly as it did before this field
            # existed.
            + (
                f"  booked_to=#{row.issue_number} for=#{row.for_issue_number}"
                if row.for_issue_number is not None and row.for_issue_number != row.issue_number
                else ""
            )
        )
        lines.append(
            f"      test_state={row.test_state}  smoke_test={row.smoke_test}  "
            f"test_reason={row.test_reason!r}"
            # A Test-stage leg's verdict reaches the gate through the work
            # row it tests; the leg's own columns are not what the gate reads.
            + (
                f"  (Test leg — the gate reads {row.review_of_assignment_id})"
                if row.type == "smoke" and row.review_of_assignment_id
                else ""
            )
        )
        lines.append(
            f"      test_toolchain={row.test_toolchain or 'unknown'}"
        )
        lines.append(
            f"      review_state={row.review_state}  review_verdict={row.review_verdict}  "
            f"review_of_assignment_id={row.review_of_assignment_id or '-'}"
        )
        # #1956: only printed when this row actually carries a verdict AND a
        # provenance value that is NOT the default "agent" — a plain
        # "verdict_source=agent" on every ordinary row (the overwhelming
        # majority, including every row `coord report-result --verdict`
        # persists going forward — see `issue_store._persist_verdict_source`,
        # which always stamps a source, never leaves the column NULL) would
        # be exactly the noise this line was written to avoid. `None` and
        # the literal `"agent"` both mean "an agent produced this verdict"
        # (see coord.models.Assignment.verdict_source) — only surface the
        # cases that need a human's attention: recovered/overridden.
        if row.review_verdict is not None and row.verdict_source not in (None, "agent"):
            lines.append(
                f"      verdict_source={row.verdict_source}"
                + (
                    f"  reason={row.verdict_source_reason!r}"
                    if row.verdict_source_reason
                    else ""
                )
            )

    if report.decisions:
        by_gate = {d.gate: d for d in report.decisions}
        lines.append("")
        lines.append(
            f"Gate decision (branch {report.branch or '?'} -> {report.target_branch or '?'}):"
        )
        review = by_gate.get("review")
        if review is not None:
            if not review.required:
                lines.append("  review : not required")
            elif review.ok:
                lines.append("  review : approve")
            elif review.verdict_unparseable:
                # #1956: deliberately NOT "BLOCKED" — that word reads
                # identically to "not yet reviewed" / "requested changes",
                # exactly the ambiguity #1956 reports. This needs operator
                # recovery, not a wait.
                lines.append(f"  review : ERROR — {review.reason}")
            else:
                lines.append(f"  review : BLOCKED — {review.reason}")
        test = by_gate.get("test")
        if test is not None:
            if not test.required:
                lines.append("  test   : not required")
            elif test.ok:
                # #2024: name the row the verdict sits on. `coord gates` and
                # `coord drive` are allowed to answer differently (branch gate
                # vs per-iteration gate) — they are not allowed to do it
                # silently.
                #
                # #3357: and now say whether that "passed" was ever actually
                # OBSERVED. A bare "test : passed" reads identically whether
                # a #2464 out-of-band re-run backed it or nobody could even
                # attempt one (grocery-list#36: the row's own `test_reason`
                # said "NOTHING was learned about the branch" underneath an
                # unqualified "passed" summary line). `confirmed` and `None`
                # (no confirmation question was ever asked — a self-recorded
                # verdict this notify pass hasn't reaped yet, a row predating
                # this column, ...) both stay silent, matching today's output
                # exactly; only the two cases worth an operator's attention
                # get an annotation.
                # #4532: a `TEST_CONFIRMATION_BASELINE_RED` row can no
                # longer reach this `test.ok` branch at all —
                # `coord.merge_queue.evaluate_smoke_verdict` now reports
                # `SMOKE_BASELINE_RED_INCONCLUSIVE` (`ok=False`) for exactly
                # that confirmation, below the streak limit, and
                # `SMOKE_BASELINE_RED_BLOCKED` (also `ok=False`) above it —
                # so there is no longer a baseline-red suffix to print here;
                # the BLOCKED rendering further down carries the real
                # explanation instead. A bare "test : passed" must never
                # again be the only thing printed for a verdict whose only
                # support is a baseline-red leg.
                confirmation = _row_test_confirmation(report, test.assignment_id)
                suffix = ""
                if confirmation == TEST_CONFIRMATION_UNCONFIRMED:
                    suffix = " (UNCONFIRMED — suite never ran)"
                elif confirmation == TEST_CONFIRMATION_NATIVE_UNVERIFIED:
                    # #3455: this leg ran on a machine that declares only the
                    # bare/build side of a required capability (e.g. a
                    # WSL-hosted `windows` machine) — a plain "passed" here
                    # would read exactly like a genuinely native-hardware
                    # green, which this is not.
                    suffix = " (NOT NATIVELY VERIFIED — #3455)"
                lines.append(
                    "  test   : passed"
                    + (f" (recorded on {test.assignment_id})" if test.assignment_id else "")
                    + suffix
                )
                if test.base_moved_note:
                    # #3899: printed under the passing line, not as a
                    # refusal — the verdict stands, it just does not
                    # describe the tree GitHub CI is building.
                    lines.append(f"           BASE MOVED — {test.base_moved_note}")
            elif test.anchor:
                noun = "base" if test.anchor == "base" else "branch"
                lines.append(
                    f"  test   : STALE — recorded against {noun} "
                    f"{_short_sha(test.recorded_sha)}, {noun} now "
                    f"{_short_sha(test.current_sha)} (#1479)"
                )
                lines.append(f"           {test.reason}")
            else:
                lines.append(f"  test   : BLOCKED — {test.reason}")
        # #3445: the REAL, persisted merge-queue row's state — distinct from
        # the review/test/merge decisions above, which are all evaluated
        # against a synthetic, never-persisted entry (see
        # `_merge_queue_state_decision`'s docstring). Only printed when a
        # row actually exists for this (repo, issue) — the common case for
        # an issue that never reached the merge queue at all is silence,
        # same convention as the "apply" line below. A HUMAN_REQUIRED row
        # gets its full multi-line detail (reason, latched-time caveat,
        # override command); every other state is a single unadorned line.
        merge_queue_decision = by_gate.get("merge_queue")
        if merge_queue_decision is not None:
            state_label = merge_queue_decision.state or "UNKNOWN"
            detail_lines = (
                merge_queue_decision.reason.split("\n")
                if merge_queue_decision.reason
                else []
            )
            if not detail_lines:
                lines.append(f"  merge-queue : {state_label}")
            else:
                lines.append(f"  merge-queue : {state_label} — {detail_lines[0]}")
                for extra in detail_lines[1:]:
                    lines.append(f"                {extra}")
        # #3273 (S-5 of #3261): any other registry-backed gate (today just
        # "uat") renders generically here, in `report.decisions`' own
        # insertion order — a gate GATE_REGISTRY grows in the future needs no
        # new branch here, and — the actual fix this slice makes — a
        # skipped/inapplicable one (UAT not configured, or an exempt issue)
        # gets an explicit reason instead of being silently omitted like it
        # was before #3273.
        _KNOWN_GATE_LINES = ("review", "test", "merge_queue", "merge", "apply")
        for decision in report.decisions:
            if decision.gate in _KNOWN_GATE_LINES:
                continue
            label = f"{decision.gate:<6}"
            if not decision.required:
                lines.append(
                    f"  {label} : not required"
                    + (f" — {decision.reason}" if decision.reason else "")
                )
            elif decision.ok:
                lines.append(
                    f"  {label} : passed"
                    + (f" (recorded on {decision.assignment_id})" if decision.assignment_id else "")
                )
            else:
                lines.append(f"  {label} : BLOCKED — {decision.reason}")
        merge = by_gate.get("merge")
        if merge is not None:
            if merge.ok:
                lines.append("  merge  : READY")
            else:
                lines.append(f"  merge  : BLOCKED — {merge.reason}")
                # #3445 review: the cross-reference belongs only in THIS
                # rendering, right after the "merge-queue" line it actually
                # points at — not baked into `merge.reason` itself, which
                # `coord.queue_diagnose`'s `_gates()` probe also surfaces
                # verbatim with no such line above it.
                if (
                    merge_queue_decision is not None
                    and merge_queue_decision.state in ("HUMAN_REQUIRED", "SKIPPED")
                ):
                    lines.append(
                        "           (see the merge-queue line above for detail"
                        + (
                            " — the latched time and the override command)"
                            if merge_queue_decision.state == "HUMAN_REQUIRED"
                            else ")"
                        )
                    )
        # #3236: only printed when a --hold-after deploy gate actually
        # exists for this (repo, issue) — see `_apply_gate_decision`.
        apply_ = by_gate.get("apply")
        if apply_ is not None:
            # `apply_.reason` is `apply_gate_status`'s own detail string
            # ("applied", "applied — <note>", "apply failed[: <note>]",
            # "merged, not yet applied[...]", "not yet merged — gate
            # armed") — already legible on its own, so these labels only
            # add the at-a-glance severity, never repeat its content.
            if apply_.ok:
                lines.append(f"  apply  : {apply_.reason}")
            elif apply_.state == "apply_failed":
                lines.append(f"  apply  : FAILED — {apply_.reason}")
            elif apply_.state == "merged_not_applied":
                lines.append(f"  apply  : MERGED, NOT APPLIED — {apply_.reason}")
            else:
                lines.append(f"  apply  : PENDING — {apply_.reason}")

    for note in report.notes:
        lines.append(f"  note: {note}")

    return "\n".join(lines)


def report_to_dict(report: GateReport) -> dict:
    """JSON-safe ``dict`` for the CLI's ``--json`` flag / the ``/gates``
    daemon response — plain nested dicts/lists, no dataclass instances."""
    return asdict(report)
