"""In-leg Work/Review/Fix orchestrator (#4234, part 2 of #4220).

For a workflow-mode ``type="work"`` assignment, ``coord.agent.AgentServer``
drives the leg's own multi-agent shape itself — implement, then an
adversarial review turn, then (on request-changes) a fix turn and a
re-review, bounded — rather than delegating that structure to the worker's
own session (the #3681 in-session ``Workflow``/``Task`` tool recipe). Each
phase is its own, separately-spawned ``claude -p`` invocation with a fresh
context; the review phase grades the diff with the exact same
``coord.review.REVIEWER_SYSTEM_PROMPT`` / ``parse_review_from_log`` /
``classify_blocking_evidence`` contract the EXTERNAL Review leg uses — #3730's
whole point was that a worker-invented review lens misses things coord's own
reviewer catches, so this module runs coord's actual reviewer contract
in-leg instead of asking the worker to improvise one.

``run_workflow_leg`` is deliberately provider-agnostic: it drives phases
through an injected ``run_phase`` callable rather than spawning subprocesses
itself (``coord.agent.AgentServer._run_workflow_phase`` is the production
implementation; tests inject a fake). This keeps the control flow — the
bound, the verdict decision, which phase runs next — in one place, testable
without a real ``claude -p`` binary.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Protocol, Sequence

from coord.models import (
    PHASE_TYPE_FIX,
    PHASE_TYPE_IMPLEMENT,
    PHASE_TYPE_REVIEW,
    PhaseRecord,
)

if TYPE_CHECKING:
    from coord.review import ReviewFindings

# #4234: default bound on in-leg fix+re-review rounds. Each round is one
# fix phase followed by one re-review. After this many rounds still end in
# "request-changes", the orchestrator gives up, pushes the diff as it
# stands, and leaves the verdict for the external Review leg to re-judge.
DEFAULT_MAX_FIX_ROUNDS = 2


# #4247 (part 9 of #4220 Phase 2): matches the `## Riding along` heading
# `coord.dispatch.ride_along_briefing_block` (#4246) writes into a Work
# leg's own briefing, and each rider's `### #M: <title>` member heading
# underneath it.
_RIDING_ALONG_SECTION_RE = re.compile(r"^##[ \t]+Riding along[ \t]*$", re.MULTILINE)
_RIDING_ALONG_MEMBER_HEADING_RE = re.compile(r"^###[ \t]+#(?P<number>\d+):", re.MULTILINE)


def parse_riding_along(briefing: str) -> tuple[int, ...]:
    """Return every rider issue number named in *briefing*'s own
    ``## Riding along`` section, in the order they appear there.

    `briefing` is `AssignmentSpec.briefing` itself — the ONLY input this
    needs, since `coord.dispatch.ride_along_briefing_block` (#4246, part 8
    of #4220) already bakes the whole rider list into it as a
    ``### #M: <title>`` heading per member, right before dispatch; there is
    no separate wire field to read instead. Returns ``()`` when the
    section is absent — an anchor with no riders, or an ordinary
    (non-workflow) leg's briefing — so every existing caller of a
    workflow leg's briefing is completely unaffected.

    Deliberately does NOT look for a heading that ends the section:
    `ride_along_briefing_block` appends ``## Riding along`` as the LAST
    thing in the briefing, and each member's OWN embedded ``## What``/
    ``## Acceptance`` sections (`coord.dispatch._ride_along_member_section`)
    are themselves ``##``-level headings nested inside it — so "stop at
    the next ``## `` heading" would truncate the section after the FIRST
    member's own body instead of reaching a second member's ``### #M:``
    heading. Scanning to the end of *briefing* for ``### #M:`` headings
    only, rather than any ``##`` heading, avoids that trap.
    """
    if not briefing:
        return ()
    section_match = _RIDING_ALONG_SECTION_RE.search(briefing)
    if section_match is None:
        return ()
    section = briefing[section_match.end():]
    return tuple(
        int(m.group("number"))
        for m in _RIDING_ALONG_MEMBER_HEADING_RE.finditer(section)
    )


# #4247: tolerates the same markdown decoration (bold/backtick/heading
# prefixes, optional trailing colon before the reason text)
# `coord.models._ISSUE_RESOLUTION_RE` already tolerates around its own
# marker — reviewers wrap both markers in prose the same way. `prefix` and
# `rest` are captured separately (mirroring `_ISSUE_RESOLUTION_RE`'s
# `prefix`/`mid`+`reason` split) so a quoted mention — a backtick on each
# side of the marker — can be told apart from a real claim below.
_RIDE_ALONG_LINE_RE = re.compile(
    r"^(?P<prefix>[ \t>*_#+`-]*)RIDE_ALONG:(?P<mid>[ \t*_`]*)#(?P<number>\d+)"
    r"(?P<sep>[ \t*_`:]*)(?P<status>addressed|unaddressed)\b(?P<rest>.*)$",
    re.IGNORECASE | re.MULTILINE,
)


def parse_ride_along_coverage(body: str) -> dict[int, bool]:
    """Extract every ``RIDE_ALONG: #M addressed``/``RIDE_ALONG: #M
    unaddressed: <...>`` line an in-leg review's own findings *body* is
    instructed to emit (``_workflow_review_briefing``, #4247) into
    ``{member_issue_number: addressed}``.

    Walks matches from the last line backwards and skips any whose marker
    sits inside a backtick-quoted code span on its own line — the exact
    precedent `coord.models.parse_issue_resolution` applies to its own
    marker (#3928): a reviewer explaining the contract, or quoting the
    marker text while describing what is missing, is not thereby claiming
    coverage. Among the remaining, real occurrences, the last one per
    member wins — the same "last match wins" precedent, now applied only
    to unquoted claims. Returns ``{}`` for an empty/unparseable *body*;
    never raises.
    """
    coverage: dict[int, bool] = {}
    if not body:
        return coverage
    for match in reversed(list(_RIDE_ALONG_LINE_RE.finditer(body))):
        prefix = match.group("prefix")
        rest_of_line = match.group("mid") + match.group("sep") + match.group("rest")
        if "`" in prefix and "`" in rest_of_line:
            continue  # quoted mention, not a claim — keep looking.
        number = int(match.group("number"))
        if number in coverage:
            continue  # a later (more recent) real occurrence already won.
        coverage[number] = match.group("status").lower() == "addressed"
    return coverage


def _uncovered_riders(
    findings: "ReviewFindings | object | None", riders: "Sequence[int]"
) -> tuple[int, ...]:
    """Every member of *riders* NOT marked ``addressed`` in *findings.body*
    (#4247) — fail closed: a rider with no ``RIDE_ALONG`` line at all, or
    no *findings* at all (an unparseable review), counts as uncovered,
    same as a line that explicitly says ``unaddressed``. Shared by
    `decide_review_verdict` (did this review clear every rider?),
    `run_workflow_leg`'s bound-reached branch (which riders does the
    external Review still need to know are unaddressed?), and
    `coord.agent._workflow_fix_briefing` (which rider(s) should the fix
    worker be told about?) so all three can never disagree about which
    members that is (#2096: one question, one answer).

    *findings* is typed loosely (not pinned to :class:`ReviewFindings`)
    because `_workflow_fix_briefing` calls this with whatever its own
    caller handed it, typed as plain ``object | None`` there to avoid an
    import; ``getattr`` below tolerates any object that merely happens to
    carry a ``.body`` attribute, same as a real ``ReviewFindings`` would.
    """
    if not riders:
        return ()
    body = getattr(findings, "body", None) if findings is not None else None
    coverage = parse_ride_along_coverage(body) if body else {}
    return tuple(member for member in riders if not coverage.get(member, False))


@dataclass
class PhaseResult:
    """Outcome of ONE ``claude -p`` invocation for one phase (#4234).

    ``ok=False`` means the phase could not even be DISPATCHED — the
    subprocess never ran (argv build raised, the binary could not be
    spawned, the log file could not be opened, ...) — as opposed to a
    worker that ran to completion and produced an unparseable or
    disappointing result, which is NOT a dispatch failure and is handled by
    the ordinary fail-closed review rules in :func:`decide_review_verdict`
    instead. Only ``ok=False`` triggers the orchestrator's single-session
    fallback (``degraded_reason`` on :class:`WorkflowLegResult`).
    """

    ok: bool
    log_path: str | None = None
    cost_usd: float | None = None
    duration_seconds: float | None = None
    error: str | None = None


class PhaseRunner(Protocol):
    """Runs one phase's ``claude -p`` invocation and blocks until it has
    completed. ``phase_type`` is one of ``coord.models.PHASE_TYPES``;
    *label* is a short, unique-per-call string the runner may use to name a
    sidecar log file (e.g. ``"review2"``)."""

    def __call__(self, phase_type: str, briefing: str, label: str) -> PhaseResult: ...


@dataclass
class WorkflowLegResult:
    """#4234: what one workflow-mode leg's in-leg orchestration produced.

    ``phases`` is every :class:`~coord.models.PhaseRecord` the
    orchestration actually ran, in order. The caller still owns persisting
    each one (via ``coord.state.record_workflow_phase``) as it happens —
    see ``run_workflow_leg``'s ``record_phase`` parameter — this list is
    for callers (and tests) that only care about the end state.
    """

    phases: list[PhaseRecord] = field(default_factory=list)
    degraded_reason: str | None = None
    final_log_path: str | None = None
    approved: bool = False
    bound_reached: bool = False
    last_review_body: str | None = None
    # #4234 fix round: True when *should_stop* reported the assignment was
    # cancelled before the next phase would have dispatched. The caller must
    # treat this as a THIRD terminal shape, distinct from `degraded_reason`
    # (which triggers the single-session fallback) — a cancelled leg must
    # never spawn a replacement session or push/reap a torn-down worktree.
    cancelled: bool = False
    # #4247: every rider (`parse_riding_along(implement_briefing)`) still
    # missing or `unaddressed` in the LAST review's `RIDE_ALONG:` coverage
    # when the loop stopped. Non-empty only alongside `bound_reached=True`
    # — an approved leg has, by construction, zero uncovered riders left
    # (see `decide_review_verdict`'s own fail-closed rule).
    unaddressed_riders: tuple[int, ...] = ()


def decide_review_verdict(
    findings: "ReviewFindings | None", riders: "Sequence[int]" = ()
) -> tuple[str, bool]:
    """Return ``(effective_verdict, is_blocking)`` for one parsed review.

    The SAME decision ``coord.auto_loop``'s #476/#1456 gate applies to an
    external Review leg's verdict, reused here rather than re-derived so an
    in-leg review and the external reviewer can never disagree about what
    counts as blocking (#2096: one question, one answer):
    ``findings.verdict == "approve"`` is approved outright; a
    ``"request-changes"`` verdict ``coord.review.classify_blocking_evidence``
    confirms carries zero blocking findings is treated as approve-with-nits
    (no further fix round); anything else — including a verdict this
    fail-closed check cannot confirm as nits-only, or no parseable findings
    at all — is blocking.

    *riders* (#4247, part 9 of #4220 Phase 2) — the issue numbers a
    ride-along (#4245/#4246) Work leg's briefing names under its own
    ``## Riding along`` section (`parse_riding_along`) — are each required
    to have their own ``RIDE_ALONG: #M addressed`` line in *findings.body*
    (`parse_ride_along_coverage`). A rider marked ``unaddressed``, or with
    no ``RIDE_ALONG`` line at all (fail closed: a missing line never reads
    as covered), forces ``("request-changes", True)`` even when
    ``findings.verdict == "approve"`` or `classify_blocking_evidence`
    confirms zero blocking findings — a diff that never touched a rider's
    own acceptance must not get a free pass to close it. With
    ``riders=()`` (no rider on this leg) this check never fires, and the
    result is byte-identical to before #4247.
    """
    from coord.review import classify_blocking_evidence  # noqa: PLC0415

    if findings is None:
        return "request-changes", True
    if _uncovered_riders(findings, riders):
        return "request-changes", True
    if findings.verdict == "approve":
        return "approve", False
    evidence = classify_blocking_evidence(findings.body)
    if evidence.confirmed_absent:
        return "approve", False
    return "request-changes", True


def run_workflow_leg(
    *,
    run_phase: PhaseRunner,
    implement_briefing: str,
    build_review_briefing: Callable[[], str],
    build_fix_briefing: "Callable[[ReviewFindings | None], str]",
    record_phase: Callable[[PhaseRecord], None] | None = None,
    max_fix_rounds: int = DEFAULT_MAX_FIX_ROUNDS,
    parse_review_from_log: "Callable[[str], ReviewFindings | None] | None" = None,
    should_stop: Callable[[], bool] | None = None,
) -> WorkflowLegResult:
    """Run one workflow-mode leg's implement -> review -> fix -> re-review
    loop (#4234).

    *run_phase* is called once per phase and must block until that phase's
    ``claude -p`` invocation has completed (see :class:`PhaseRunner`).
    *build_review_briefing* / *build_fix_briefing* are called lazily, right
    before the phase they brief, so a caller can compute them off whatever
    the PRIOR phase just produced (e.g. a fresh ``git diff``) rather than up
    front. *record_phase*, when given, is invoked with each
    :class:`~coord.models.PhaseRecord` immediately as that phase completes
    — before the next phase runs — so a crash partway through the loop still
    leaves every phase that DID complete recorded.

    Stops and returns with ``degraded_reason`` set the moment any phase's
    *run_phase* call reports ``ok=False`` — no further phases run, and the
    caller is expected to fall back to an ordinary single-session leg.

    *max_fix_rounds* bounds how many fix+re-review cycles run after the
    first review: once that many rounds have STILL ended in a blocking
    verdict, the loop stops with ``bound_reached=True`` rather than
    dispatching another fix — the diff as it stands (already pushed by the
    last fix/implement phase's own session) is left for the external Review
    leg to judge.

    *should_stop*, when given, is checked immediately before EVERY phase
    dispatch (implement, each review, each fix) — never mid-phase, since
    *run_phase* already blocks until that phase's own subprocess exits. A
    True result stops the loop at once with ``cancelled=True`` and dispatches
    nothing further: an operator-cancelled assignment must never have a
    replacement session spawned on top of it, nor its (already torn-down)
    worktree handed to a push/reap step — both of which a phase dispatched
    one beat later, into a cancelled leg, would otherwise risk.
    """
    _parse = parse_review_from_log
    if _parse is None:
        from coord.review import parse_review_from_log as _parse  # noqa: PLC0415

    # #4247: every rider this leg's own briefing names, so each review in
    # the loop below judges the diff against the anchor's acceptance AND
    # every rider's, never just the anchor's.
    riders = parse_riding_along(implement_briefing)

    result = WorkflowLegResult()

    def _record(phase: PhaseRecord) -> None:
        result.phases.append(phase)
        if record_phase is not None:
            record_phase(phase)

    def _cancelled() -> bool:
        if should_stop is not None and should_stop():
            result.cancelled = True
            return True
        return False

    # ---- implement ----
    if _cancelled():
        return result
    t0 = time.monotonic()
    res = run_phase(PHASE_TYPE_IMPLEMENT, implement_briefing, "implement")
    if not res.ok:
        result.degraded_reason = (
            f"implement phase dispatch failed: {res.error or 'unknown error'}"
        )
        return result
    _record(
        PhaseRecord(
            type=PHASE_TYPE_IMPLEMENT,
            cost_usd=res.cost_usd,
            duration_seconds=(
                res.duration_seconds
                if res.duration_seconds is not None
                else time.monotonic() - t0
            ),
        )
    )
    result.final_log_path = res.log_path

    round_num = 0
    while True:
        if _cancelled():
            return result
        label = "review" if round_num == 0 else f"review{round_num + 1}"
        t0 = time.monotonic()
        res = run_phase(PHASE_TYPE_REVIEW, build_review_briefing(), label)
        if not res.ok:
            result.degraded_reason = (
                f"review phase dispatch failed: {res.error or 'unknown error'}"
            )
            return result
        findings = _parse(res.log_path) if res.log_path else None
        verdict, blocking = decide_review_verdict(findings, riders)
        _record(
            PhaseRecord(
                type=PHASE_TYPE_REVIEW,
                cost_usd=res.cost_usd,
                duration_seconds=(
                    res.duration_seconds
                    if res.duration_seconds is not None
                    else time.monotonic() - t0
                ),
                verdict=verdict,
            )
        )

        if not blocking:
            result.approved = True
            return result

        if round_num >= max_fix_rounds:
            result.bound_reached = True
            result.last_review_body = (
                findings.body if findings is not None else None
            )
            result.unaddressed_riders = _uncovered_riders(findings, riders)
            return result

        if _cancelled():
            return result
        round_num += 1
        label = f"fix{round_num}"
        t0 = time.monotonic()
        res = run_phase(PHASE_TYPE_FIX, build_fix_briefing(findings), label)
        if not res.ok:
            result.degraded_reason = (
                f"fix phase dispatch failed: {res.error or 'unknown error'}"
            )
            return result
        _record(
            PhaseRecord(
                type=PHASE_TYPE_FIX,
                cost_usd=res.cost_usd,
                duration_seconds=(
                    res.duration_seconds
                    if res.duration_seconds is not None
                    else time.monotonic() - t0
                ),
            )
        )
        result.final_log_path = res.log_path
