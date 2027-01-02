"""File (or comment on) a code-coordinator issue for a recurring
coordinator-side board-doctor cause, and queue it.

This module owns the generic *mechanism* only: fingerprinting a cause plus
a normalised detail string, searching for an issue that already carries a
matching fingerprint marker, building the incident-table issue body, and
applying the daily filing cap. It never decides WHICH causes are eligible
beyond the closed :data:`AUTO_FILE_ALLOWLIST`, and it never decides WHERE a
candidate :class:`CoordBugIncident` comes from — that is
:mod:`coord.board_doctor`'s job, the same "pure core, impure caller"
division every other sweep in this package already follows
(:func:`coord.board_doctor.run_rescope_clear_sweep` is the closest sibling
in shape).

:func:`run_autofile_sweep` is the pure-ish entry point: it takes already-
collected incidents and a set of injectable callables for every GitHub
read/write and every local-state read/write, so a test never needs a live
`gh` call or a real board. Every real write — creating the coordinator
issue, commenting on it, commenting on a triggering row's own issue,
queuing the new issue — is gated by
:func:`coord.board_doctor_permissions.authorize_sweep_action` under the
``"file_coord_bug"`` name before it runs, the same enforcement boundary
every other daemon-internal sweep action passes through.

**Grouping.** Incidents are grouped by :func:`fingerprint` (the cause,
canonicalised, plus a normalised detail string). A group triggers a
disposition only when it spans two or more distinct rows, or carries a
single row whose own escalation streak has passed the ladder's top
(*escalation_streak_threshold*) — a lone, fresh occurrence is left for the
ordinary per-row alert/investigate tiers to handle; this module exists for
the SECOND (or later) occurrence of the same symptom. One cause —
:data:`CAUSE_STUCK_UNCLASSIFIABLE` — opts out of the "two distinct rows"
free pass entirely (see `_STREAK_GATED_REGARDLESS_OF_ROW_COUNT`): because it
names no specific defect signature, two rows hitting it once each is not
yet evidence of a recurring bug, so it always needs the streak past the
threshold, however many rows the group spans.

**Dedup.** Before filing, every triggering group is checked against the
coordinator repo's own open, ``auto-filed``-labelled issues for a body
carrying the SAME fingerprint marker (:func:`fingerprint_marker`). A match
means a human (or an earlier sweep) already has this cause tracked, so the
new incidents are appended as a comment instead of a second issue — but
only the incidents NOT already reported on that issue (every past
filing/comment decision's own ``evidence`` list of :func:`_incident_key`
values, read back through *reported_keys*): a row stuck for days gets
exactly one comment per NEW incident, never one per sweep.

**Cap.** Filing a brand-new issue (no existing marker match) is never
capped — the daily cap governs only whether a freshly filed issue is also
queued (``coord drive-queue add``). Once *max_per_day* new issues have been
queued, a later filing in the same day still creates the issue but skips
the queue step, and a single alert is pushed through the existing phone-
alert transport for the day (*send_cap_alert*) rather than one per
over-cap filing.

**Already-fixed dedup (#4565).** Before filing a brand-new issue (i.e. only
once the OPEN-issue dedup above found no match), the same fingerprint is
also checked against this fleet's own CLOSED, ``auto-filed``-labelled
issues (*find_closed_match*). Three outcomes:

- No closed match at all: file as before.
- A closed match whose fix landed (*fixed_at*) at or before the current
  streak's own START — each incident's own *streak_start*, the earliest
  sweep of the row's unbroken run, never the ``ts`` of its latest decision
  (the two differ for any row still being observed sweep after sweep) —
  the cause was already fixed before this streak began, so the group is
  almost certainly a false match against stale evidence, not a live
  regression — nothing is filed or commented, and exactly one decision
  naming the closed issue is logged (:data:`ACTION_SKIPPED_ALREADY_FIXED`),
  so a later sweep does not re-derive the same "already fixed" answer from
  scratch every time.
- A closed match whose fix landed AFTER the streak began: the fix may be
  incomplete rather than the group being stale evidence, but one more
  sweep's worth of recurrence is not yet proof either way — a comment is
  posted on the closed issue (exactly like the open-issue dedup path
  above) until some row in the group has been observed for
  *post_fix_escalation_sweeps* SWEEPS (not merely incidents — a single row
  stuck across many sweeps counts every one of them, via *streak_ts*)
  strictly after *fixed_at*, at which point a fresh issue is filed.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Mapping, Sequence

log = logging.getLogger(__name__)

__all__ = [
    "AUTO_FILE_ALLOWLIST",
    "AUTO_FILED_LABELS",
    "ACTION_CAP_ALERT_SENT",
    "ACTION_COMMENTED",
    "ACTION_FILED_AND_QUEUED",
    "ACTION_FILED_NOT_QUEUED",
    "ACTION_FILE_FAILED",
    "ACTION_QUEUE_FAILED",
    "ACTION_SKIPPED_ALREADY_FIXED",
    "ACTION_SKIPPED_INELIGIBLE",
    "ACTION_WOULD_COMMENT",
    "ACTION_WOULD_FILE",
    "CAUSE_CEILING_SPENT_BY_INFRA_DEATH",
    "CAUSE_REFUSAL_PREDATES_RESCOPE",
    "CAUSE_STALE_VERDICT",
    "CAUSE_STUCK_UNCLASSIFIABLE",
    "CoordBugIncident",
    "DEFAULT_ESCALATION_STREAK_THRESHOLD",
    "DEFAULT_MAX_PER_DAY",
    "DEFAULT_POST_FIX_ESCALATION_SWEEPS",
    "build_issue_body",
    "build_issue_title",
    "canonical_cause",
    "fingerprint",
    "fingerprint_marker",
    "is_eligible_cause",
    "normalize_detail",
    "parse_fingerprint_marker",
    "run_autofile_sweep",
]

# ── the closed allowlist (#2268 Phase 3) ────────────────────────────────────
#
# A cause absent from this set, even after alias resolution, is dropped
# before it is ever grouped, searched for, or filed — a non-allowlisted
# symptom is either a plain repo test failure or a genuine prerequisite,
# neither of which is a coordinator-side bug report.

CAUSE_STALE_VERDICT = "stale-verdict"
CAUSE_BRIEFING_EVIDENCE_MISSING = "briefing-evidence-missing"
CAUSE_REFUSAL_PREDATES_RESCOPE = "refusal-predates-rescope"
CAUSE_CEILING_SPENT_BY_INFRA_DEATH = "ceiling-spent-by-infra-death"

#: #4557: a row whose diagnosis keeps landing on
#: :data:`coord.queue_diagnose.CAUSE_UNKNOWN` sweep after sweep — the
#: evidence stayed too thin to name a cause for long enough that "abstain,
#: don't guess" has stopped being the right answer on its own. Unlike the
#: other allowlisted causes above, this one names no specific board-doctor
#: code path; it is the escalation for "this build's own diagnosis rules
#: never learned to classify what's happening to this row", which is itself
#: the coordinator-side gap worth a human's attention.
CAUSE_STUCK_UNCLASSIFIABLE = "stuck-unclassifiable-cause"

AUTO_FILE_ALLOWLIST: frozenset[str] = frozenset(
    {
        CAUSE_STALE_VERDICT,
        CAUSE_BRIEFING_EVIDENCE_MISSING,
        CAUSE_REFUSAL_PREDATES_RESCOPE,
        CAUSE_CEILING_SPENT_BY_INFRA_DEATH,
        CAUSE_STUCK_UNCLASSIFIABLE,
    }
)

#: A second spelling for the same underlying cause as :data:`CAUSE_STALE_
#: VERDICT` — some call sites recognise it as a Test/board state
#: disagreement rather than a merge-queue verdict going stale. Both read as
#: the identical allowlist entry once resolved through
#: :func:`canonical_cause`.
_CAUSE_ALIASES: dict[str, str] = {
    "test-state-desync": CAUSE_STALE_VERDICT,
}


def canonical_cause(cause: str) -> str:
    """*cause*, resolved through :data:`_CAUSE_ALIASES` to its one
    allowlist spelling. A cause with no alias resolves to itself."""
    return _CAUSE_ALIASES.get(cause, cause)


def is_eligible_cause(cause: str) -> bool:
    """Whether *cause* (after alias resolution) is on the closed allowlist
    this module ever files or comments for."""
    return canonical_cause(cause) in AUTO_FILE_ALLOWLIST


#: GitHub labels every issue this module files carries — ``"coord"`` marks
#: it as coordinator-tooling work, ``"auto-filed"`` is both a human-facing
#: signal and the label :func:`_default_search_issues` filters the dedup
#: search on.
AUTO_FILED_LABELS: tuple[str, ...] = ("coord", "auto-filed")

DEFAULT_MAX_PER_DAY = 2
DEFAULT_ESCALATION_STREAK_THRESHOLD = 10

#: #4565: once a same-fingerprint CLOSED issue's fix landed after the
#: current streak began, this many incidents must be observed with a
#: ``ts`` strictly past the fix's own landing time before a SECOND issue
#: is filed for the same cause — one more comment-worthy recurrence is not
#: yet proof the fix was insufficient; this many is.
DEFAULT_POST_FIX_ESCALATION_SWEEPS = 3


@dataclass(frozen=True)
class CoordBugIncident:
    """One observed occurrence of an allowlisted coordinator-side cause.

    *cause* and *detail* together make the fingerprint — *detail* is a
    short, stable symptom location (a module/function name, not a raw log
    line carrying a SHA or a timestamp that would otherwise fragment one
    recurring bug into many distinct fingerprints). *journal_line* is kept
    verbatim, purely for the incident table; it plays no part in grouping.
    *streak* is the row's own escalation count for this cause, read off
    whatever counter the caller already maintains — this module only
    compares it against *escalation_streak_threshold*, it never derives it.

    *ts* is this row's LATEST decision for this cause — the moment this
    particular incident was collected, never when the row's own streak
    first started. *streak_start* (#4565) is that earlier moment: the
    earliest sweep of the row's current unbroken run, carried by the
    caller (:func:`coord.board_doctor.coord_bug_autofile_candidates`) from
    its own decision history rather than re-derived here. Defaults to
    ``0.0`` for a caller that never populates it (every hand-built test in
    this module among them), in which case :func:`run_autofile_sweep`
    falls back to *ts* itself — preserving this module's own pure-logic
    tests, which model one incident as one sweep.

    *streak_ts* is every sweep's own ``ts`` across that same unbroken run,
    earliest first — the data #4565's "N sweeps past the fix" check needs
    to count SWEEPS rather than distinct rows. Empty by default for the
    same reason *streak_start* defaults to ``0.0``; :func:`run_autofile_
    sweep` falls back to the single-element ``(ts,)`` when empty.
    """

    repo: str
    issue: int
    cause: str
    detail: str
    queue: str = "drive-queue"
    assignment_id: str = ""
    leg_id: str = ""
    head_sha: str = ""
    journal_line: str = ""
    ts: float = 0.0
    streak: int = 0
    streak_start: float = 0.0
    streak_ts: tuple[float, ...] = ()


# ── fingerprinting ──────────────────────────────────────────────────────────

#: Strips the per-incident noise a detail string may carry (a SHA, an issue
#: number, a timestamp, a bare number) so two incidents of the SAME
#: recurring bug — seen at different times, on different rows, against
#: different commits — still normalise to the same text.
_FINGERPRINT_NOISE_RE = re.compile(
    r"\b[0-9a-f]{7,40}\b"  # a git SHA, short or long
    r"|#\d+"  # an issue/PR number
    r"|\b\d{4}-\d{2}-\d{2}[T ][\d:.+Zz-]+"  # an ISO timestamp
    r"|\b\d+\b"  # any other bare integer
)


def normalize_detail(detail: str) -> str:
    """*detail*, collapsed to whitespace-normalised lowercase with every
    SHA/issue-number/timestamp/integer token removed — the text
    :func:`fingerprint` actually hashes."""
    text = " ".join(str(detail or "").split())
    text = _FINGERPRINT_NOISE_RE.sub("", text)
    return " ".join(text.split()).strip().lower()


def fingerprint(cause: str, detail: str) -> str:
    """A stable, short hex identity for *cause* + *detail*.

    Two incidents with the same canonical cause and the same normalised
    detail always hash to the same fingerprint, regardless of which row
    they were observed on or when.
    """
    canonical = canonical_cause(cause)
    normalized = normalize_detail(detail)
    digest = hashlib.sha256(f"{canonical}|{normalized}".encode()).hexdigest()
    return digest[:12]


_FINGERPRINT_MARKER_RE = re.compile(r"<!--\s*coord:auto-bug\s+fp=([0-9a-f]{12})\s*-->")


def fingerprint_marker(fp: str) -> str:
    """The HTML-comment marker embedded in a filed issue's body, the same
    convention this codebase's own ``coord:event=`` comment markers use."""
    return f"<!-- coord:auto-bug fp={fp} -->"


def parse_fingerprint_marker(body: str) -> str | None:
    """The fingerprint a body's :func:`fingerprint_marker` carries, or
    ``None`` when it carries none."""
    match = _FINGERPRINT_MARKER_RE.search(body or "")
    return match.group(1) if match else None


def _incident_key(inc: CoordBugIncident) -> str:
    """A stable identity for ONE observed occurrence — *repo*, *issue* and
    *ts* together — distinct from :func:`fingerprint`, which identifies the
    recurring BUG rather than a single sighting of it.

    Stored in a filed/commented decision's own ``evidence`` list so a LATER
    sweep can tell which incidents already made it into an issue body or a
    comment, and skip them (#4512 review) rather than repeating the same
    rows on every sweep for as long as a row stays stuck.
    """
    return f"{inc.repo}#{inc.issue}@{inc.ts!r}"


def _already_reported_keys(records: Sequence[Mapping[str, Any]]) -> set[str]:
    """Every :func:`_incident_key` already written into *records*'
    ``evidence`` lists — the union across every past filing/comment
    decision this fingerprint's coordinator issue has on file."""
    keys: set[str] = set()
    for item in records:
        for key in item.get("evidence") or ():
            if isinstance(key, str):
                keys.add(key)
    return keys


# ── grouping ─────────────────────────────────────────────────────────────


def _distinct_rows(incidents: Sequence[CoordBugIncident]) -> set[tuple[str, int]]:
    return {(inc.repo, inc.issue) for inc in incidents}


def _group_by_fingerprint(
    incidents: Sequence[CoordBugIncident],
) -> dict[str, list[CoordBugIncident]]:
    groups: dict[str, list[CoordBugIncident]] = {}
    for inc in incidents:
        if not is_eligible_cause(inc.cause):
            continue
        fp = fingerprint(inc.cause, inc.detail)
        groups.setdefault(fp, []).append(inc)
    return groups


#: Causes for which the ordinary "two-or-more distinct rows" free pass
#: (below) never applies — every incident counted toward a disposition,
#: however many distinct rows it spans, must have its OWN streak past
#: *escalation_streak_threshold*. :data:`CAUSE_STUCK_UNCLASSIFIABLE` is the
#: only member: unlike the other allowlisted causes, which each name one
#: specific defect signature, it is `queue_diagnose`'s generic "no rule
#: matched" abstention — two rows can each land on it once (count=1) in
#: the same sweep window for entirely unrelated reasons, so seeing it twice
#: is not yet evidence the SAME recurring bug is at work the way it is for
#: every other cause here. The issue text's own "N consecutive sweeps"
#: gate therefore still applies even once a second row joins the group.
_STREAK_GATED_REGARDLESS_OF_ROW_COUNT: frozenset[str] = frozenset(
    {CAUSE_STUCK_UNCLASSIFIABLE}
)


def _group_triggers(
    group: Sequence[CoordBugIncident], *, escalation_streak_threshold: int
) -> bool:
    """Whether *group* (all incidents sharing one fingerprint) has earned a
    disposition this round: two or more distinct rows, or a lone row whose
    own ladder has already topped out — except for
    :data:`_STREAK_GATED_REGARDLESS_OF_ROW_COUNT` causes, which always
    require at least one incident's own streak past the threshold, even
    when the group already spans two or more distinct rows."""
    streak_gated = canonical_cause(group[0].cause) in _STREAK_GATED_REGARDLESS_OF_ROW_COUNT
    if not streak_gated and len(_distinct_rows(group)) >= 2:
        return True
    return any(inc.streak > escalation_streak_threshold for inc in group)


# ── issue content ────────────────────────────────────────────────────────


def build_issue_title(cause: str, fp: str) -> str:
    canonical = canonical_cause(cause)
    return f"board-doctor: recurring coordinator-side cause {canonical!r} ({fp})"


def _fmt_ts(ts: float) -> str:
    if not ts:
        return "-"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return "-"


def _escape_cell(text: str) -> str:
    return " ".join(str(text or "-").split()).replace("|", "\\|") or "-"


def build_issue_body(
    *,
    cause: str,
    fp: str,
    incidents: Sequence[CoordBugIncident],
    where_to_look: str = "",
) -> str:
    """The incident-table body for a fresh filing of *fp* — a worker
    reading only this body (no other context) can locate every incident
    and where to start looking."""
    canonical = canonical_cause(cause)
    header = (
        "| Row | Assignment | Leg | Head SHA | Observed | Journal line |\n"
        "|---|---|---|---|---|---|\n"
    )
    rows = "\n".join(
        f"| {inc.repo}#{inc.issue} | {_escape_cell(inc.assignment_id)} | "
        f"{_escape_cell(inc.leg_id)} | {_escape_cell(inc.head_sha)} | "
        f"{_fmt_ts(inc.ts)} | {_escape_cell(inc.journal_line)} |"
        for inc in incidents
    )
    location = where_to_look or (incidents[0].detail if incidents else "")
    lines = [
        fingerprint_marker(fp),
        "",
        f"Recurring coordinator-side cause: **{canonical}**",
        "",
        "Filed by the board-doctor sweep's auto-file disposition: this "
        "exact cause recurred across two or more rows (or escalated past "
        "the ladder's top on one row) within the sweep's own window.",
        "",
        "## Incidents",
        "",
        header + rows,
        "",
        "## Where to look",
        "",
        location or "(no location recorded)",
        "",
        "## Acceptance",
        "",
        f"- The `{canonical}` cause above no longer recurs for the rows "
        "listed, under the same conditions.",
        "- A regression test covers the failure mode the incidents show.",
    ]
    return "\n".join(lines)


def build_comment_body(*, fp: str, new_incidents: Sequence[CoordBugIncident]) -> str:
    """The comment body appended to an ALREADY-filed issue for *fp* when a
    further incident of the same fingerprint is observed."""
    rows = "\n".join(
        f"| {inc.repo}#{inc.issue} | {_escape_cell(inc.assignment_id)} | "
        f"{_escape_cell(inc.leg_id)} | {_escape_cell(inc.head_sha)} | "
        f"{_fmt_ts(inc.ts)} | {_escape_cell(inc.journal_line)} |"
        for inc in new_incidents
    )
    return (
        f"{fingerprint_marker(fp)}\n\n"
        "Another incident of this same tracked cause:\n\n"
        "| Row | Assignment | Leg | Head SHA | Observed | Journal line |\n"
        "|---|---|---|---|---|---|\n" + rows
    )


# ── dispositions this module reports ────────────────────────────────────

ACTION_FILED_AND_QUEUED = "file-coord-bug-filed-and-queued"
ACTION_FILED_NOT_QUEUED = "file-coord-bug-filed-not-queued"
ACTION_COMMENTED = "file-coord-bug-commented"
ACTION_WOULD_FILE = "would-file-coord-bug"
ACTION_WOULD_COMMENT = "would-comment-coord-bug"
ACTION_SKIPPED_INELIGIBLE = "skipped-ineligible-cause"
ACTION_FILE_FAILED = "file-coord-bug-failed"
ACTION_QUEUE_FAILED = "file-coord-bug-queue-failed"
ACTION_CAP_ALERT_SENT = "file-coord-bug-cap-alert-sent"
#: #4565: a same-fingerprint issue already closed, its fix landed at or
#: before this group's own streak started — the group is left alone
#: entirely (no file, no comment), with exactly one decision logged
#: naming the closed issue so a later sweep does not re-derive the same
#: answer from scratch.
ACTION_SKIPPED_ALREADY_FIXED = "file-coord-bug-skipped-already-fixed"


# ── the sweep ────────────────────────────────────────────────────────────


def _default_decisions_since(_since: float) -> list[dict]:
    from coord import state  # noqa: PLC0415

    return state.board_doctor_decisions(
        since=_since,
        actions=(ACTION_FILED_AND_QUEUED, ACTION_FILED_NOT_QUEUED, ACTION_CAP_ALERT_SENT),
    )


def _default_search_candidates(coordinator_github_repo: str) -> list[dict]:
    from coord import github_ops  # noqa: PLC0415

    return github_ops.search_issues(
        coordinator_github_repo, state="open", label="auto-filed", limit=200,
    )


def _parse_iso8601(value: Any) -> float | None:
    """*value* (a GitHub ``...Z`` ISO-8601 timestamp string) as epoch
    seconds, or ``None`` when it is missing or unparsable — the same
    "unreachable reads as no evidence" posture every other best-effort
    GitHub read in this module takes."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _default_find_closed_match(coordinator_github_repo: str, fp: str) -> dict | None:
    """The #4565 "was this already fixed" check: the first CLOSED,
    ``auto-filed``-labelled issue in *coordinator_github_repo* whose body
    carries *fp*'s own :func:`fingerprint_marker`, mirroring
    :func:`_default_search_candidates`/:func:`_default_get_issue`'s own
    open-issue dedup search against closed issues instead.

    Returns ``{"number": int, "fixed_at": float}`` — ``fixed_at`` is the
    issue's own ``closedAt`` (epoch seconds), this fleet's own "when did
    the fix land" proxy since an issue here only ever closes automatically
    on the fix's own merge. ``None`` when no closed issue carries a
    matching marker, or the one that does has no parsable ``closedAt``.
    """
    from coord import github_ops  # noqa: PLC0415

    try:
        candidates = github_ops.search_issues(
            coordinator_github_repo, state="closed", label="auto-filed", limit=200,
        )
    except Exception:  # noqa: BLE001 — same "never fatal" posture as the open search
        log.warning(
            "board-doctor auto-file: closed-issue dedup search failed for %s",
            coordinator_github_repo, exc_info=True,
        )
        return None
    for candidate in candidates:
        number = candidate.get("number")
        if not isinstance(number, int):
            continue
        try:
            issue = github_ops.get_issue(coordinator_github_repo, number)
        except Exception:  # noqa: BLE001 — skip, never abort the whole search
            continue
        if parse_fingerprint_marker(issue.get("body") or "") != fp:
            continue
        fixed_at = _parse_iso8601(issue.get("closedAt"))
        if fixed_at is None:
            return None
        return {"number": number, "fixed_at": fixed_at}
    return None


def _default_get_issue(coordinator_github_repo: str, issue_number: int) -> dict:
    from coord import github_ops  # noqa: PLC0415

    return github_ops.get_issue(coordinator_github_repo, issue_number)


def _default_create_issue(
    coordinator_github_repo: str, title: str, body: str,
) -> dict:
    from coord import github_ops  # noqa: PLC0415

    return github_ops.create_issue(
        coordinator_github_repo, title, body, labels=list(AUTO_FILED_LABELS),
    )


def _default_post_comment(github_repo: str, issue_number: int, body: str) -> None:
    from coord import github_ops  # noqa: PLC0415

    github_ops.post_issue_comment(github_repo, issue_number, body)


def _default_drive_queue_add(coordinator_repo: str, issue_number: int) -> Any:
    from coord.board_doctor_permissions import sweep_drive_queue_add  # noqa: PLC0415

    return sweep_drive_queue_add(coordinator_repo, issue_number)


def _default_record(entry: dict) -> None:
    from coord.state import record_board_doctor_decision  # noqa: PLC0415

    record_board_doctor_decision(entry)


def _default_resolve_row_github_repo(repo_name: str) -> str:
    """Fallback used only when no real resolver is injected: *repo_name*
    unchanged. A real caller (:func:`coord.board_doctor.run_coord_bug_
    autofile_sweep`) always injects the live config-backed resolver instead
    (the row's OWN GitHub slug, not the coordinator repo's), so this is only
    ever reached from a minimal test double with no config in hand."""
    return repo_name


def _default_reported_keys(coordinator_repo: str, coordinator_issue: int) -> set[str]:
    from coord import state  # noqa: PLC0415

    records = state.board_doctor_decisions(
        repo=coordinator_repo,
        issue=coordinator_issue,
        actions=(ACTION_FILED_AND_QUEUED, ACTION_FILED_NOT_QUEUED, ACTION_COMMENTED),
    )
    return _already_reported_keys(records)


def _default_send_cap_alert(title: str, body: str) -> bool:
    """Push *title*/*body* straight through the existing phone-alert
    transport (:func:`coord.notify._default_stalled_root_notifier`) — the
    same direct-to-transport path `coord.notify.ensure_stalled_root_push`
    already uses for an alert that needs its own delivery, outside the
    once-ever notifier dedupe. Never raises: "not delivered" reads the same
    as "notifications disabled" (see that function's own docstring)."""
    from coord.notify import _default_stalled_root_notifier  # noqa: PLC0415

    return _default_stalled_root_notifier(title, body)


def _default_link_incident(
    incident: CoordBugIncident, *, github_repo: str, coordinator_issue: int,
) -> None:
    """Best-effort: tell the triggering row's own issue it is tracked, and
    quiet its own escalation ladder so the ordinary alert path stops
    re-firing for the SAME cause on the SAME row.

    Never raises — this is observability/quieting riding alongside an
    already-confirmed filing, never a precondition for it.
    """
    try:
        from coord import github_ops  # noqa: PLC0415

        github_ops.post_issue_comment(
            github_repo,
            incident.issue,
            f"<!-- coord:event=coord_bug_tracked issue={coordinator_issue} -->\n"
            f"Tracked as #{coordinator_issue} (board-doctor auto-file).",
        )
    except Exception:  # noqa: BLE001 — best-effort link, never blocks the filing
        log.warning(
            "board-doctor auto-file: could not link %s#%s to #%s",
            incident.repo, incident.issue, coordinator_issue, exc_info=True,
        )
    key = f"{incident.repo}#{incident.issue}"
    try:
        from coord import state  # noqa: PLC0415

        state.mark_board_doctor_escalated(incident.queue, key, now=None)
    except Exception:  # noqa: BLE001 — same best-effort posture
        log.warning(
            "board-doctor auto-file: could not quiet escalation for %s",
            key, exc_info=True,
        )
    try:
        from coord import block_log  # noqa: PLC0415

        block_log.record(
            [block_log.coord_bug_tracked_resolution_event(
                key, coordinator_issue=coordinator_issue,
            )]
        )
    except Exception:  # noqa: BLE001 — observability only, see block_log's own contract
        log.warning(
            "board-doctor auto-file: block-log append failed for %s", key, exc_info=True,
        )


def run_autofile_sweep(
    incidents: Sequence[CoordBugIncident],
    *,
    coordinator_repo: str,
    coordinator_github_repo: str,
    max_per_day: int = DEFAULT_MAX_PER_DAY,
    escalation_streak_threshold: int = DEFAULT_ESCALATION_STREAK_THRESHOLD,
    post_fix_escalation_sweeps: int = DEFAULT_POST_FIX_ESCALATION_SWEEPS,
    dry_run: bool = False,
    now: float | None = None,
    search_candidates: Callable[[str], list[dict]] | None = None,
    get_issue: Callable[[str, int], dict] | None = None,
    create_issue: Callable[[str, str, str], dict] | None = None,
    post_comment: Callable[[str, int, str], None] | None = None,
    drive_queue_add: Callable[[str, int], Any] | None = None,
    link_incident: Callable[..., None] | None = None,
    record: Callable[[dict], None] | None = None,
    decisions_since: Callable[[float], list[dict]] | None = None,
    resolve_row_github_repo: Callable[[str], str] | None = None,
    reported_keys: Callable[[str, int], set[str]] | None = None,
    send_cap_alert: Callable[[str, str], bool] | None = None,
    find_closed_match: Callable[[str, str], dict | None] | None = None,
) -> list[dict[str, Any]]:
    """File or comment on a code-coordinator issue for every eligible,
    triggering fingerprint group in *incidents*, under the daily cap.

    *incidents* is the caller's already-collected candidate list — this
    function groups, dedups, caps and dispatches; it never decides what
    counts as an incident. Returns one result dict per triggering group:
    ``{"cause", "fingerprint", "issue_numbers", "action", "detail",
    "coordinator_issue"}``. A group that never triggers (one row, no
    escalation streak past the threshold) or whose cause is not on
    :data:`AUTO_FILE_ALLOWLIST` produces no result at all — it is simply
    left for the ordinary per-row tiers. A group that DOES trigger but
    whose every incident was already reported on a prior sweep (every
    :func:`_incident_key` already present in *reported_keys*' answer)
    also produces no result — nothing new to say, so nothing is said. Nor
    does a group whose fingerprint matches an already-CLOSED issue fixed
    before the group's own streak began (see *find_closed_match* below) —
    that one still logs a decision via *record*, it just reports nothing.

    *find_closed_match* (#4565) is consulted only when *no OPEN issue*
    already carries this fingerprint (the open-issue dedup above always
    wins — a live tracked issue outranks a past, closed one). It returns
    ``{"number": int, "fixed_at": float}`` for the first CLOSED, auto-filed
    issue whose body carries this fingerprint's own marker, or ``None``.
    *fixed_at* is compared against this group's OWN streak start — the
    earliest of each incident's own *streak_start* (falling back to its
    ``ts`` when *streak_start* is unset):

    - *fixed_at* at or before the streak start: the fix predates the
      streak itself, so the group is stale evidence rather than a live
      regression — nothing is filed or commented, and exactly one
      :data:`ACTION_SKIPPED_ALREADY_FIXED` decision naming the closed issue
      is recorded.
    - *fixed_at* after the streak start, but no row in the group has been
      observed for *post_fix_escalation_sweeps* SWEEPS (counted off each
      incident's own *streak_ts*, falling back to its single ``ts`` when
      *streak_ts* is unset) strictly past *fixed_at*: a comment is posted
      on the closed issue — exactly the same :data:`ACTION_COMMENTED` path
      the open-issue dedup above takes — rather than filing a second issue
      for a fix that may simply not have had time to take effect yet. This
      is a SWEEP count, not a row count — one row stuck for many sweeps
      past the fix reaches the threshold on its own, the same as several
      distinct rows would.
    - Otherwise (some row's own streak has persisted *post_fix_
      escalation_sweeps* sweeps past *fixed_at*): treated as no closed
      match at all, and a fresh issue is filed.

    *resolve_row_github_repo* maps a triggering incident's OWN local
    ``coordinator.yml`` repo name to ITS GitHub slug, for the "tracked as
    #N" comment :func:`_default_link_incident` posts back on the row's own
    issue — that comment belongs on the row's repo, never on
    *coordinator_github_repo* (#4512 review: posting it on the
    coordinator repo put the comment on an unrelated issue number there).
    Defaults to the identity function, which is only ever reached from a
    minimal test double with no config in hand; a real caller always
    injects the config-backed resolver.

    Every write below — creating the coordinator issue, commenting on it,
    linking a triggering row's own issue back to it, and queuing the new
    issue — is authorized under the ``"file_coord_bug"`` safe-tier action
    first; an unauthorized sweep context raises
    :class:`~coord.board_doctor_permissions.SweepPermissionError` before
    any of them run. *dry_run* skips authorization along with every write,
    the same "classify, never dispatch" posture every other sweep pass in
    this package follows — results report ``"would-file"``/``"would-
    comment"`` instead.
    """
    moment = time.time() if now is None else now
    start_of_day = moment - (moment % 86400)

    _search = search_candidates or _default_search_candidates
    _get_issue = get_issue or _default_get_issue
    _create_issue = create_issue or _default_create_issue
    _post_comment = post_comment or _default_post_comment
    _drive_queue_add = drive_queue_add or _default_drive_queue_add
    _link_incident = link_incident or _default_link_incident
    _record = record or _default_record
    _decisions_since = decisions_since or _default_decisions_since
    _resolve_row_github_repo = resolve_row_github_repo or _default_resolve_row_github_repo
    _reported_keys = reported_keys or _default_reported_keys
    _send_cap_alert = send_cap_alert or _default_send_cap_alert
    _find_closed_match = find_closed_match or _default_find_closed_match

    def _authorize() -> None:
        from coord.board_doctor_permissions import authorize_sweep_action  # noqa: PLC0415

        authorize_sweep_action("file_coord_bug")

    def _find_existing(fp: str) -> int | None:
        try:
            candidates = _search(coordinator_github_repo)
        except Exception:  # noqa: BLE001 — a dedup-search failure is never fatal;
            # it just means this round may (rarely) double-file rather than
            # silently skip a real recurrence.
            log.warning(
                "board-doctor auto-file: dedup search failed for %s",
                coordinator_github_repo, exc_info=True,
            )
            return None
        for candidate in candidates:
            number = candidate.get("number")
            if not isinstance(number, int):
                continue
            try:
                issue = _get_issue(coordinator_github_repo, number)
            except Exception:  # noqa: BLE001 — skip, never abort the whole search
                continue
            if parse_fingerprint_marker(issue.get("body") or "") == fp:
                return number
        return None

    def _streak_start(group: Sequence[CoordBugIncident]) -> float:
        """The earliest of *group*'s incidents' own *streak_start* — each
        incident's own unbroken-run start, falling back to its ``ts`` when
        *streak_start* is unset (``0.0``, the dataclass default for a
        caller — every hand-built test incident in this module among them
        — that never populates it). A group with nothing timestamped at
        all starts at ``0.0``, which reads as "unknown, earlier than
        anything real" — the safer direction, since it makes a past fix
        look like it landed AFTER the streak began rather than silently
        suppressing a possibly-live regression on missing data.
        """
        timestamps = [
            (inc.streak_start or inc.ts) for inc in group if (inc.streak_start or inc.ts)
        ]
        return min(timestamps) if timestamps else 0.0

    def _post_fix_sweep_count(group: Sequence[CoordBugIncident], fixed_at: float) -> int:
        """The most SWEEPS any single row in *group* has been observed
        strictly past *fixed_at* — each incident's own *streak_ts* (every
        sweep of its unbroken run), falling back to its single ``ts`` when
        *streak_ts* is unset. A MAX across rows, never a sum: this counts
        how long the longest-persisting row's own recurrence has outlived
        the fix, not how many distinct rows happen to share the
        fingerprint (#4565 review — the prior cut used one incident per
        row as a proxy for "one sweep", which meant a single row stuck for
        any number of sweeps past the fix never reached the threshold).
        """
        best = 0
        for inc in group:
            sweeps = inc.streak_ts if inc.streak_ts else ((inc.ts,) if inc.ts else ())
            count = sum(1 for sweep_ts in sweeps if sweep_ts > fixed_at)
            best = max(best, count)
        return best

    today = _decisions_since(start_of_day)
    filed_today = sum(
        1 for item in today if item.get("action") == ACTION_FILED_AND_QUEUED
    )
    cap_alert_sent_today = any(
        item.get("action") == ACTION_CAP_ALERT_SENT for item in today
    )

    results: list[dict[str, Any]] = []
    for fp, group in sorted(_group_by_fingerprint(incidents).items()):
        if not _group_triggers(group, escalation_streak_threshold=escalation_streak_threshold):
            continue
        cause = canonical_cause(group[0].cause)
        issue_numbers = sorted(_distinct_rows(group))
        detail = group[0].detail

        existing = _find_existing(fp)
        if existing is None:
            # #4565: no OPEN tracking issue yet — but maybe this exact
            # cause was already fixed and closed out, and this group is
            # either stale evidence of the old bug or a sign the fix
            # didn't fully take.
            try:
                closed_match = _find_closed_match(coordinator_github_repo, fp)
            except Exception:  # noqa: BLE001 — never fatal, same posture as _find_existing
                log.warning(
                    "board-doctor auto-file: closed-match lookup failed for %s",
                    fp, exc_info=True,
                )
                closed_match = None
            if closed_match is not None:
                try:
                    closed_number = int(closed_match["number"])
                    fixed_at = float(closed_match["fixed_at"])
                except (KeyError, TypeError, ValueError):
                    closed_match = None
            if closed_match is not None:
                streak_start = _streak_start(group)
                if fixed_at <= streak_start:
                    # Fixed before this streak's own first incident — stale
                    # evidence, not a live regression. Nothing filed or
                    # commented; one decision logged naming the fix so a
                    # later sweep does not re-derive this from scratch.
                    if not dry_run:
                        _record({
                            "queue": "drive-queue",
                            "key": f"{coordinator_repo}#{closed_number}",
                            "cause": cause, "tier": "alert",
                            "action": ACTION_SKIPPED_ALREADY_FIXED,
                            "count": len(group), "escalated": False,
                            "dry_run": False,
                            "evidence": [_incident_key(inc) for inc in group],
                        })
                    continue
                if _post_fix_sweep_count(group, fixed_at) < post_fix_escalation_sweeps:
                    # The fix may simply not have had time to take effect —
                    # comment on the closed issue rather than filing a
                    # second one for the same cause.
                    existing = closed_number

        if existing is not None:
            already_reported = _reported_keys(coordinator_repo, existing)
            new_incidents = [
                inc for inc in group if _incident_key(inc) not in already_reported
            ]
            if not new_incidents:
                # Every incident in this fingerprint's group was already
                # reported on #existing by a prior sweep — nothing new to
                # say, so nothing is said (#4512 review: a stuck row was
                # otherwise re-commented on every sweep for as long as it
                # stayed stuck).
                continue
            new_issue_numbers = sorted(_distinct_rows(new_incidents))
            if dry_run:
                results.append({
                    "cause": cause, "fingerprint": fp,
                    "issue_numbers": new_issue_numbers, "action": ACTION_WOULD_COMMENT,
                    "detail": detail, "coordinator_issue": existing,
                })
                continue
            try:
                _authorize()
                _post_comment(
                    coordinator_github_repo, existing,
                    build_comment_body(fp=fp, new_incidents=new_incidents),
                )
            except Exception as exc:  # noqa: BLE001 — recorded, never raised
                results.append({
                    "cause": cause, "fingerprint": fp,
                    "issue_numbers": new_issue_numbers, "action": ACTION_FILE_FAILED,
                    "detail": str(exc), "coordinator_issue": existing,
                })
                continue
            for inc in new_incidents:
                _link_incident(
                    inc,
                    github_repo=_resolve_row_github_repo(inc.repo),
                    coordinator_issue=existing,
                )
            _record({
                "queue": "drive-queue",
                "key": f"{coordinator_repo}#{existing}",
                "cause": cause, "tier": "alert", "action": ACTION_COMMENTED,
                "count": len(new_incidents), "escalated": True, "dry_run": False,
                "evidence": [_incident_key(inc) for inc in new_incidents],
            })
            results.append({
                "cause": cause, "fingerprint": fp, "issue_numbers": new_issue_numbers,
                "action": ACTION_COMMENTED, "detail": detail, "coordinator_issue": existing,
            })
            continue

        if dry_run:
            results.append({
                "cause": cause, "fingerprint": fp, "issue_numbers": issue_numbers,
                "action": ACTION_WOULD_FILE, "detail": detail, "coordinator_issue": None,
            })
            continue

        try:
            _authorize()
            created = _create_issue(
                coordinator_github_repo,
                build_issue_title(cause, fp),
                build_issue_body(cause=cause, fp=fp, incidents=group),
            )
            new_issue = int(created["number"])
        except Exception as exc:  # noqa: BLE001 — recorded, never raised
            results.append({
                "cause": cause, "fingerprint": fp, "issue_numbers": issue_numbers,
                "action": ACTION_FILE_FAILED, "detail": str(exc), "coordinator_issue": None,
            })
            continue

        action = ACTION_FILED_NOT_QUEUED
        if filed_today < max_per_day:
            try:
                _drive_queue_add(coordinator_repo, new_issue)
                action = ACTION_FILED_AND_QUEUED
                filed_today += 1
            except Exception as exc:  # noqa: BLE001 — the issue is filed regardless
                log.warning(
                    "board-doctor auto-file: could not queue #%s: %s",
                    new_issue, exc, exc_info=True,
                )
        elif not cap_alert_sent_today:
            try:
                _send_cap_alert(
                    "board-doctor: coord-bug cap reached",
                    f"#{new_issue} ({cause!r}) was filed but not queued — "
                    f"{max_per_day}/{max_per_day} auto-filed issues already "
                    f"queued today. Run `coord drive-queue add "
                    f"{coordinator_repo} {new_issue}` by hand.",
                )
            except Exception:  # noqa: BLE001 — the issue is filed regardless
                log.warning(
                    "board-doctor auto-file: cap alert delivery failed for #%s",
                    new_issue, exc_info=True,
                )
            _record({
                "queue": "drive-queue",
                "key": f"{coordinator_repo}#{new_issue}",
                "cause": cause, "tier": "alert", "action": ACTION_CAP_ALERT_SENT,
                "count": filed_today, "escalated": True, "dry_run": False,
            })
            cap_alert_sent_today = True

        for inc in group:
            _link_incident(
                inc,
                github_repo=_resolve_row_github_repo(inc.repo),
                coordinator_issue=new_issue,
            )
        _record({
            "queue": "drive-queue",
            "key": f"{coordinator_repo}#{new_issue}",
            "cause": cause, "tier": "alert", "action": action,
            "count": len(group), "escalated": True, "dry_run": False,
            "evidence": [_incident_key(inc) for inc in group],
        })
        results.append({
            "cause": cause, "fingerprint": fp, "issue_numbers": issue_numbers,
            "action": action, "detail": detail, "coordinator_issue": new_issue,
        })

    return results
