"""Replay a window of board-doctor sweeps against what actually resolved
each stuck drive-queue row (#4270).

On 2026-11-30/12-01 the operator found four board-doctor gaps by hand
(claude-coordinator#4261/#4262/#4263/#4264/#4268/#4269), each only after the
queue had already stalled — the doctor *saw* the stuck row every sweep and
either misclassified it or only alerted. This script measures that gap
systematically: for every row that was blocked/parked or stalled more than
an hour, it reconstructs what the doctor classified it as, sweep over sweep,
and what actually unstuck it — the doctor's own confirmed action, an
operator command with a durable audit trail, or nothing (still open).

**Read-only.** Writes nothing, dispatches nothing, changes no board-doctor
behavior — this is a reporting tool over data the doctor and the rest of
the fleet already record.

Data sources (all three already exist; this script adds no new table):

- ``board_doctor_log`` (coord/db.py) — one row per (queue, key) the doctor
  classified on a given sweep: cause, tier, action, escalated, evidence,
  and (for the two actions the doctor itself grades —
  ``coord.state.BOARD_DOCTOR_OUTCOME_ACTIONS``, auto-dispatch/alert) an
  ``outcome`` of ``progressed``/``progressed_by_other``/``unchanged``/
  ``regressed``. ``progressed_by_other`` is already the doctor's own flag
  for "something other than my confirmed action moved this row" — this
  script leans on it rather than re-deriving the same signal.
- ``audit_log`` (coord/audit.py) — the durable, append-only trail of real
  board mutations. A handful of operator commands land a row here with a
  recognizable ``(category, event_type)`` (see :data:`REMEDY_EVENTS`) that
  this script uses to name the SPECIFIC remedy when the doctor itself
  didn't grade the resolution (every action other than auto-dispatch/
  alert never gets an ``outcome`` at all).
  - ``drive-queue remove``/``add`` — ``("drive_queue", "drive_queue_removed")``,
    ``actor="operator"`` only (board-doctor removals use the SAME event
    type with ``actor="system"`` — see :data:`REMEDY_EVENTS`'s comment).
  - ``review-reaffirm`` — ``("review", "review_reaffirmed")``,
    ``actor="user"`` only (the finisher-leg self-bless path uses the same
    event type with ``actor="daemon"``).
  - ``merge --override-human-required`` — ``("merge",
    "human_required_override")``, always ``actor="user"``.
  - A plain ``merge`` (incl. ``merge --only``, or the merge queue's own
    routine auto-drain) — ``("merge", "merged")`` — is recorded too, but
    NOT attributed to the operator: see :data:`MERGE_EVENT`'s comment.
- ``issues``/``assignments`` — read directly for the two remedies that, as
  of this writing, leave no ``audit_log`` row at all: an issue close
  (``issues.state``) and ``coord drive-queue clear-refusal``
  (``assignments.premise_rechecked_at``/``premise_rechecked_reason``).

A remedy with none of the above (e.g. a hand push with no ``drive-queue
note``, or ``coord diagnose --reset``) still resolves the row — this script
reports that honestly as ``operator (unattributed)`` rather than guessing,
and as ``unresolved`` only when the row is STILL stuck as of the most recent
sweep in the window.

    scripts/doctor_stall_audit.py --since 7d
    scripts/doctor_stall_audit.py --since 7d --repo claude-coordinator --json
    scripts/doctor_stall_audit.py --since 7d --db /path/to/coord.db
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

# ── Vocabulary mirrored from coord/board_doctor.py & coord/state.py ────────
# (duplicated, not imported — this script reads ONLY durable rows those
# modules already wrote; it does not need to run any doctor code, and
# duplicating a half-dozen small string constants is cheaper than wiring a
# read-only script into coord's full import graph and config loading).

#: Actions a decision can carry that mean "the doctor looked at this row and
#: did not resolve it" — the stuck-classification half of what this script
#: replays. Mirrors `coord.board_doctor`'s own action vocabulary
#: (`_alert_action`, the `tier == TIER_ALERT` / `no-dispatcher` /
#: `auto-dispatch-noop` branches of `sweep`).
STUCK_ACTIONS = frozenset(
    {
        "alert",
        "alert-skipped",
        "alert-failed",
        "converged-noop",
        "investigate-deferred",
        "no-dispatcher",
        "auto-dispatch-noop",
        "suppressed-baseline-red",
    }
)

#: Actions the doctor itself grades an `outcome` for
#: (`coord.state.BOARD_DOCTOR_OUTCOME_ACTIONS`) — duplicated here (not
#: imported) for the same read-only reason as `STUCK_ACTIONS` above.
OUTCOME_GRADED_ACTIONS = frozenset({"auto-dispatch", "alert"})

#: `action`/`cause` combinations the issue calls a misclassification: the
#: doctor read the row as fine (or as merely "waiting its turn" /
#: "converged, nothing more to try") while the row's own evidence said it
#: was actually blocked or parked.
MISCLASSIFYING_CAUSES = frozenset({"nothing-blocking"})
MISCLASSIFYING_ACTIONS = frozenset({"converged-noop", "alert-skipped"})

#: drive_queue states that count as "blocked" for the inclusion filter and
#: for misclassification — see `coord.board_doctor`'s own
#: `evidence=(f"drive_queue.state={entry.state}", ...)` convention.
BLOCKED_STATES = frozenset({"blocked", "parked"})

#: (category, event_type, actor) `audit_log` rows that are written ONLY for
#: a genuine human-typed command -> a human-readable remedy name, in the
#: order they are tried (first match wins for a given key/window). *actor*
#: is load-bearing: each of these (category, event_type) pairs is ALSO
#: written by an automated path, under a DIFFERENT actor value, for its own
#: non-operator action — crediting that as a manual remedy would be the
#: opposite of the truth (#4270 review):
#: - ``drive_queue``/``drive_queue_removed``: `coord.state.
#:   _dequeue_drive_queue_local` writes ``actor="operator" if operator else
#:   "system"`` — every board-doctor removal passes ``operator=False``
#:   (`coord/board_doctor_permissions.py`, `coord/board_doctor_followthrough.py`),
#:   so only ``actor="operator"`` is a human command; ``"system"`` is the
#:   doctor's own marker that a human did NOT make this removal.
#: - ``review``/``review_reaffirmed``: `coord.state.record_review_reaffirm`
#:   defaults to ``actor="user"`` for the CLI (`coord review-reaffirm`), but
#:   the finisher-leg self-bless path (`coord/board_doctor_permissions.py`)
#:   passes ``actor="daemon"`` for its own automated reaffirm — only
#:   ``actor="user"`` is a human command.
#: - ``merge``/``human_required_override``: `coord/commands/merge.py`'s
#:   ``--override-human-required`` always writes ``actor="user"`` — no
#:   automated caller exists for this event type.
REMEDY_EVENTS: tuple[tuple[str, str, str, str], ...] = (
    ("drive_queue", "drive_queue_removed", "operator", "drive-queue remove/add"),
    ("review", "review_reaffirmed", "user", "review-reaffirm"),
    ("merge", "human_required_override", "user", "merge --override-human-required"),
)

#: ``("merge", "merged")`` is deliberately NOT in :data:`REMEDY_EVENTS`:
#: `coord.state.mark_assignment_merged`'s audit row — written from exactly
#: one call site, `coord.reconcile`'s own sweep — always writes
#: ``actor="coordinator"``, whether the underlying merge was a human-typed
#: ``coord merge``/``coord merge --only`` or the merge queue's own routine
#: auto-drain. No actor value distinguishes the two, so there is no way to
#: credit it as an operator remedy without also crediting every ordinary
#: auto-merge as manual intervention (#4270 review). A merge event instead
#: resolves a row to ``resolved_by="merged"`` — informational, and never
#: counted by :meth:`Report.manual_resolutions`.
MERGE_EVENT = ("merge", "merged")
MERGE_REMEDY_LABEL = "merge"

STALL_MINUTES_THRESHOLD = 60.0


def evidence_field(evidence: Sequence[str], prefix: str) -> str | None:
    """The value of the first *evidence* item starting with *prefix*, or
    ``None``. Evidence items are whole-string ``"prefix=value"`` entries
    (see `coord.board_doctor`'s own `evidence=(f"drive_queue.state=...",
    f"last_reason=...")` construction) — never a multi-field line — so a
    plain prefix strip is exact, no parsing needed.
    """
    for item in evidence:
        if isinstance(item, str) and item.startswith(prefix):
            return item[len(prefix) :]
    return None


_WINDOW_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([dhm])\s*$", re.IGNORECASE)
_WINDOW_UNIT_SECONDS = {"d": 86400.0, "h": 3600.0, "m": 60.0}


def parse_window(spec: str) -> float:
    """Parse a ``--since`` window like ``"7d"``/``"36h"``/``"90m"`` into
    seconds. Raises :class:`ValueError` on anything else, rather than
    silently defaulting — a mistyped ``--since`` should fail loudly, not
    scan a window the operator didn't ask for.
    """
    m = _WINDOW_RE.match(spec)
    if not m:
        raise ValueError(
            f"--since {spec!r} is not a window like '7d', '36h' or '90m'"
        )
    amount, unit = m.groups()
    return float(amount) * _WINDOW_UNIT_SECONDS[unit.lower()]


# ── Data shapes ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DoctorDecision:
    """One `board_doctor_log` row — the shape `coord.state.
    board_doctor_decisions()` already returns, read directly here (see the
    module docstring) so this script works against a plain `coord.db`
    sqlite file without needing `coord`'s own config/daemon-routing layer.
    """

    sweep_id: str
    queue: str
    key: str
    cause: str
    tier: str
    action: str
    count: int
    escalated: bool
    confidence: str
    evidence: tuple[str, ...]
    outcome: str | None
    recorded_at_ts: float

    @property
    def state(self) -> str | None:
        return evidence_field(self.evidence, "drive_queue.state=")

    @property
    def last_reason(self) -> str | None:
        return evidence_field(self.evidence, "last_reason=")

    @property
    def is_stuck(self) -> bool:
        return (
            self.escalated
            or self.action in STUCK_ACTIONS
            or (self.state or "") in BLOCKED_STATES
        )

    @property
    def is_misclassified(self) -> bool:
        """The row's evidence says it was actually blocked/parked, but the
        doctor's own verdict this sweep reads as "nothing wrong" or
        "nothing left to try" (the issue's `nothing-blocking` /
        `converged-noop` / `alert-skipped` triad).
        """
        looks_fine = (
            self.cause in MISCLASSIFYING_CAUSES
            or self.action in MISCLASSIFYING_ACTIONS
        )
        return looks_fine and (self.state or "") in BLOCKED_STATES


@dataclass(frozen=True)
class AuditEvent:
    """One `audit_log` row, narrowed to the fields this script reads."""

    ts: float
    category: str
    event_type: str
    actor: str
    repo: str | None
    issue: int | None

    @property
    def key(self) -> str | None:
        if self.repo is None or self.issue is None:
            return None
        return f"{self.repo}#{self.issue}"


@dataclass
class Resolution:
    resolved_by: str  # "doctor" | "operator" | "merged" | "unresolved"
    remedy: str | None  # e.g. "drive-queue remove/add", or None
    resolved_at_ts: float | None
    note: str = ""


@dataclass
class RowReplay:
    key: str
    queue: str
    decisions: list[DoctorDecision]
    dependents: int
    resolution: Resolution

    @property
    def stall_start_ts(self) -> float:
        return self.decisions[0].recorded_at_ts

    @property
    def stall_end_ts(self) -> float:
        end = self.resolution.resolved_at_ts
        if end is not None:
            return end
        return self.decisions[-1].recorded_at_ts

    @property
    def stall_hours(self) -> float:
        return max(0.0, (self.stall_end_ts - self.stall_start_ts) / 3600.0)

    @property
    def blocked_or_parked(self) -> bool:
        return any((d.state or "") in BLOCKED_STATES for d in self.decisions)

    @property
    def misclassified_decisions(self) -> list[DoctorDecision]:
        return [d for d in self.decisions if d.is_misclassified]

    @property
    def alert_actions(self) -> list[DoctorDecision]:
        return [d for d in self.decisions if d.tier == "alert" or d.action.startswith("alert")]

    @property
    def alert_delivered(self) -> bool:
        return any(d.action == "alert" for d in self.decisions)

    @property
    def causes(self) -> list[str]:
        """Distinct causes seen, in first-seen order — the report's
        stall-hours-by-cause grouping key. A row that changed cause
        mid-stall (misdiagnosed, then reclassified) is credited to its
        FIRST cause, which is the one that actually held the queue for the
        bulk of the window in every known case (#4261 et al.)."""
        seen: list[str] = []
        for d in self.decisions:
            if d.cause not in seen:
                seen.append(d.cause)
        return seen


# ── Pure replay logic ───────────────────────────────────────────────────


def transitive_dependent_count(key: str, dependents_of: Mapping[str, Sequence[str]]) -> int:
    """How many rows, at any chain depth, have *key* in their `after=`
    ancestry. Mirrors `coord.board_doctor._transitive_dependent_count`
    (duplicated, not imported — see the module docstring)."""
    seen: set[str] = set()
    stack = list(dependents_of.get(key, ()))
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(dependents_of.get(current, ()))
    return len(seen)


def _find_remedy_event(
    audit_events: Sequence[AuditEvent], key: str, *, after_ts: float
) -> AuditEvent | None:
    """The earliest matching remedy event for *key* strictly after
    *after_ts* — the resolution is credited to whichever operator action
    happened first after the row started stalling, not the last thing that
    happened to touch it. No upper bound: *audit_events* is already
    whatever the caller pulled for its own ``--since`` window, and a remedy
    can land after this row's last doctor sweep but before the NEXT one
    runs — there is no reason to also require it predate some other row's
    most recent sweep.

    Matches on actor too (see :data:`REMEDY_EVENTS`'s own comment): a
    matching ``(category, event_type)`` written by the wrong actor is an
    automated action wearing a human remedy's clothes, not a human remedy.
    """
    best: AuditEvent | None = None
    for category, event_type, expected_actor, _label in REMEDY_EVENTS:
        for ev in audit_events:
            if ev.key != key:
                continue
            if ev.category != category or ev.event_type != event_type:
                continue
            if ev.actor != expected_actor:
                continue
            if ev.ts <= after_ts:
                continue
            if best is None or ev.ts < best.ts:
                best = ev
        if best is not None:
            return best
    return None


def _remedy_label(event: AuditEvent) -> str:
    for category, event_type, _actor, label in REMEDY_EVENTS:
        if event.category == category and event.event_type == event_type:
            return label
    return f"{event.category}:{event.event_type}"


def _find_merge_event(
    audit_events: Sequence[AuditEvent], key: str, *, after_ts: float
) -> AuditEvent | None:
    """The earliest ``("merge", "merged")`` event for *key* strictly after
    *after_ts* — see :data:`MERGE_EVENT`'s comment for why this is kept
    separate from :func:`_find_remedy_event` rather than actor-filtered the
    same way: every merge writes the same actor, automated or not, so there
    is no actor value to filter on here at all.
    """
    best: AuditEvent | None = None
    for ev in audit_events:
        if ev.key != key:
            continue
        if (ev.category, ev.event_type) != MERGE_EVENT:
            continue
        if ev.ts <= after_ts:
            continue
        if best is None or ev.ts < best.ts:
            best = ev
    return best


def classify_resolution(
    decisions: Sequence[DoctorDecision],
    *,
    audit_events: Sequence[AuditEvent],
    issue_closed: bool,
    premise_rechecked_at: float | None,
    latest_sweep_ts: float,
) -> Resolution:
    """What actually resolved this row — see the module docstring's
    "Data sources" section for the precedence this follows.

    Checked in order: (1) the doctor's own confirmed action
    (``outcome == "progressed"``); (2) a specific operator remedy with a
    durable signal — an :data:`REMEDY_EVENTS` audit row, a
    ``clear-refusal`` premise recheck, or an issue close; (3) a
    ``("merge", "merged")`` event — informational ``resolved_by="merged"``,
    never credited to ``"operator"`` (see :data:`MERGE_EVENT`'s comment: the
    audit row is identical whether a human or the merge queue's own
    auto-drain landed it); (4) the doctor's own ``progressed_by_other`` flag
    with no specific remedy identified; (5) still genuinely open — this
    row's last decision IS the most recent sweep anywhere in the loaded
    window (*latest_sweep_ts*), so nothing proves it ever left the stuck
    list; (6) otherwise it must have resolved sometime before a LATER sweep
    (of some other row) ran, but nothing durable says how — reported as
    unattributed rather than guessed.
    """
    last = decisions[-1]
    first_ts = decisions[0].recorded_at_ts

    if last.action in OUTCOME_GRADED_ACTIONS and last.outcome == "progressed":
        return Resolution("doctor", None, last.recorded_at_ts, "doctor's own confirmed action")

    event = _find_remedy_event(audit_events, decisions[0].key, after_ts=first_ts)
    if event is not None:
        return Resolution("operator", _remedy_label(event), event.ts, "")

    merge_event = _find_merge_event(audit_events, decisions[0].key, after_ts=first_ts)
    if merge_event is not None:
        return Resolution(
            "merged",
            MERGE_REMEDY_LABEL,
            merge_event.ts,
            "a merge landed the row — a human-typed `coord merge`/`coord "
            "merge --only` and the merge queue's own routine auto-drain "
            "both write this identical signal, so it is not credited as an "
            "operator remedy",
        )

    if premise_rechecked_at is not None and premise_rechecked_at > first_ts:
        return Resolution(
            "operator", "drive-queue clear-refusal", premise_rechecked_at, ""
        )

    if issue_closed:
        return Resolution(
            "operator", "issue closed", None, "exact close time not recorded"
        )

    if last.outcome == "progressed_by_other":
        return Resolution(
            "operator", None, last.recorded_at_ts,
            "doctor flagged progressed_by_other but no specific remedy event matched",
        )

    if last.is_stuck and last.recorded_at_ts >= latest_sweep_ts:
        return Resolution("unresolved", None, None, "still stuck as of the latest sweep")

    return Resolution(
        "operator", None, last.recorded_at_ts,
        "row left later sweeps with no matching remedy signal (unattributed — "
        "a hand push with no drive-queue note, or a diagnose --reset, leave none)",
    )


def replay_rows(
    doctor_rows: Sequence[DoctorDecision],
    *,
    audit_events: Sequence[AuditEvent],
    issue_states: Mapping[str, str],
    premise_rechecks: Mapping[str, float],
    dependents_of: Mapping[str, Sequence[str]],
    since_ts: float,
) -> list[RowReplay]:
    """Group *doctor_rows* by key, filter to the issue's inclusion rule —
    blocked/parked at any point, OR stuck for more than
    :data:`STALL_MINUTES_THRESHOLD` minutes — and classify each
    survivor's resolution.
    """
    by_key: dict[str, list[DoctorDecision]] = {}
    for d in doctor_rows:
        if d.recorded_at_ts < since_ts:
            continue
        by_key.setdefault(d.key, []).append(d)

    latest_sweep_ts = max((d.recorded_at_ts for d in doctor_rows), default=since_ts)

    out: list[RowReplay] = []
    for key, decisions in by_key.items():
        decisions = sorted(decisions, key=lambda d: d.recorded_at_ts)
        stuck = [d for d in decisions if d.is_stuck]
        if not stuck:
            continue
        blocked_or_parked = any((d.state or "") in BLOCKED_STATES for d in stuck)
        span_minutes = (stuck[-1].recorded_at_ts - stuck[0].recorded_at_ts) / 60.0
        if not blocked_or_parked and span_minutes < STALL_MINUTES_THRESHOLD:
            continue
        resolution = classify_resolution(
            decisions,
            audit_events=[e for e in audit_events if e.key == key],
            issue_closed=issue_states.get(key) == "closed",
            premise_rechecked_at=premise_rechecks.get(key),
            latest_sweep_ts=latest_sweep_ts,
        )
        out.append(
            RowReplay(
                key=key,
                queue=decisions[-1].queue,
                decisions=decisions,
                dependents=transitive_dependent_count(key, dependents_of),
                resolution=resolution,
            )
        )
    out.sort(key=lambda r: r.key)
    return out


# ── Report ───────────────────────────────────────────────────────────────


@dataclass
class Report:
    rows: list[RowReplay]
    window_days: float

    def stall_hours_by_cause(self) -> list[dict[str, Any]]:
        agg: dict[str, dict[str, Any]] = {}
        for row in self.rows:
            cause = row.causes[0]
            bucket = agg.setdefault(
                cause, {"cause": cause, "hours": 0.0, "rows": 0, "dependents": 0}
            )
            bucket["hours"] += row.stall_hours
            bucket["rows"] += 1
            bucket["dependents"] += row.dependents
        return sorted(agg.values(), key=lambda b: b["hours"], reverse=True)

    def misclassifications(self) -> list[dict[str, Any]]:
        out = []
        for row in self.rows:
            bad = row.misclassified_decisions
            if not bad:
                continue
            out.append(
                {
                    "key": row.key,
                    "count": len(bad),
                    "causes": sorted({d.cause for d in bad}),
                    "actions": sorted({d.action for d in bad}),
                    "dependents": row.dependents,
                    "stall_hours": row.stall_hours,
                    "resolved_by": row.resolution.resolved_by,
                    "remedy": row.resolution.remedy,
                }
            )
        out.sort(key=lambda m: m["stall_hours"], reverse=True)
        return out

    def manual_resolutions(self) -> list[dict[str, Any]]:
        agg: dict[str, int] = {}
        for row in self.rows:
            if row.resolution.resolved_by == "operator" and row.resolution.remedy:
                agg[row.resolution.remedy] = agg.get(row.resolution.remedy, 0) + 1
        return [
            {"remedy": remedy, "count": count}
            for remedy, count in sorted(agg.items(), key=lambda kv: kv[1], reverse=True)
        ]

    def alert_delivery(self) -> list[dict[str, Any]]:
        out = []
        for row in self.rows:
            alerts = row.alert_actions
            if not alerts:
                continue
            out.append(
                {
                    "key": row.key,
                    "delivered": row.alert_delivered,
                    "skipped": sum(1 for d in alerts if d.action in ("alert-skipped", "alert-failed")),
                    "delivered_count": sum(1 for d in alerts if d.action == "alert"),
                }
            )
        out.sort(key=lambda a: a["key"])
        return out

    def as_dict(self) -> dict[str, Any]:
        return {
            "window_days": self.window_days,
            "rows": len(self.rows),
            "unresolved": sum(1 for r in self.rows if r.resolution.resolved_by == "unresolved"),
            "stall_hours_by_cause": self.stall_hours_by_cause(),
            "misclassifications": self.misclassifications(),
            "manual_resolutions": self.manual_resolutions(),
            "alert_delivery": self.alert_delivery(),
        }


def render_text(report: Report) -> str:
    lines: list[str] = []
    d = report.as_dict()
    lines.append(
        f"doctor stall audit — last {report.window_days:g}d — "
        f"{d['rows']} stalled row(s), {d['unresolved']} still unresolved"
    )
    lines.append("")
    lines.append("stall-hours by cause:")
    if not d["stall_hours_by_cause"]:
        lines.append("  (none)")
    for b in d["stall_hours_by_cause"]:
        lines.append(
            f"  {b['cause']:<28} {b['hours']:8.1f}h  "
            f"{b['rows']} row(s)  {b['dependents']} dependent(s)"
        )
    lines.append("")
    lines.append("misclassifications (doctor read 'fine'/'converged' while actually blocked):")
    if not d["misclassifications"]:
        lines.append("  (none)")
    for m in d["misclassifications"]:
        lines.append(
            f"  {m['key']:<32} x{m['count']} ({', '.join(m['causes'])}/"
            f"{', '.join(m['actions'])}) {m['dependents']} dependent(s), "
            f"{m['stall_hours']:.1f}h, resolved_by={m['resolved_by']}"
            + (f" ({m['remedy']})" if m["remedy"] else "")
        )
    lines.append("")
    lines.append("manual-only resolutions (operator remedy, by kind):")
    if not d["manual_resolutions"]:
        lines.append("  (none)")
    for r in d["manual_resolutions"]:
        lines.append(f"  {r['remedy']:<32} x{r['count']}")
    lines.append("")
    lines.append("alert delivery (stalled rows that reached the alert tier):")
    if not d["alert_delivery"]:
        lines.append("  (none)")
    for a in d["alert_delivery"]:
        status = "delivered" if a["delivered"] else "NEVER DELIVERED"
        lines.append(
            f"  {a['key']:<32} {status} (skipped={a['skipped']}, delivered={a['delivered_count']})"
        )
    return "\n".join(lines) + "\n"


# ── DB loading (live path) ─────────────────────────────────────────────


def _rows_to_decisions(rows: Sequence[sqlite3.Row]) -> list[DoctorDecision]:
    out = []
    for r in rows:
        try:
            evidence = tuple(json.loads(r["evidence_json"] or "[]"))
        except (json.JSONDecodeError, TypeError):
            evidence = ()
        out.append(
            DoctorDecision(
                sweep_id=r["sweep_id"],
                queue=r["queue"],
                key=r["key"],
                cause=r["cause"],
                tier=r["tier"],
                action=r["action"],
                count=r["count"],
                escalated=bool(r["escalated"]),
                confidence=r["confidence"],
                evidence=evidence,
                outcome=r["outcome"],
                recorded_at_ts=r["recorded_at_ts"],
            )
        )
    return out


def _rows_to_audit_events(rows: Sequence[sqlite3.Row]) -> list[AuditEvent]:
    return [
        AuditEvent(
            ts=r["ts"],
            category=r["category"],
            event_type=r["event_type"],
            actor=r["actor"],
            repo=r["repo"],
            issue=r["issue"],
        )
        for r in rows
    ]


def load_from_db(
    db_path: Path, *, since_ts: float, repo: str | None
) -> tuple[
    list[DoctorDecision], list[AuditEvent], dict[str, str], dict[str, float], dict[str, list[str]]
]:
    """Read-only load of every input :func:`replay_rows` needs, straight
    from `coord.db`'s sqlite file — no `coord` import, no daemon routing
    (see the module docstring for why).
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        doctor_rows = conn.execute(
            "SELECT * FROM board_doctor_log WHERE recorded_at_ts >= ?", (since_ts,)
        ).fetchall()
        decisions = _rows_to_decisions(doctor_rows)
        if repo is not None:
            decisions = [d for d in decisions if d.key.rpartition("#")[0] == repo]

        audit_rows = conn.execute(
            "SELECT * FROM audit_log WHERE ts >= ?", (since_ts,)
        ).fetchall()
        audit_events = _rows_to_audit_events(audit_rows)

        keys = {d.key for d in decisions}
        issue_states: dict[str, str] = {}
        premise_rechecks: dict[str, float] = {}
        for key in keys:
            repo_name, _, issue_s = key.rpartition("#")
            if not issue_s.isdigit():
                continue
            issue_number = int(issue_s)
            row = conn.execute(
                "SELECT state FROM issues WHERE repo_name = ? AND number = ?",
                (repo_name, issue_number),
            ).fetchone()
            if row is not None:
                issue_states[key] = row["state"]
            try:
                arow = conn.execute(
                    "SELECT MAX(premise_rechecked_at) AS at FROM assignments "
                    "WHERE repo_name = ? AND issue_number = ? "
                    "AND premise_rechecked_at IS NOT NULL",
                    (repo_name, issue_number),
                ).fetchone()
            except sqlite3.OperationalError:
                arow = None
            if arow is not None and arow["at"] is not None:
                premise_rechecks[key] = float(arow["at"])

        dependents_of: dict[str, list[str]] = {}
        try:
            dq_rows = conn.execute(
                "SELECT repo_name, issue_number, after_json FROM drive_queue"
            ).fetchall()
        except sqlite3.OperationalError:
            dq_rows = []
        for r in dq_rows:
            entry_key = f"{r['repo_name']}#{r['issue_number']}"
            try:
                after = json.loads(r["after_json"] or "[]")
            except (json.JSONDecodeError, TypeError):
                after = []
            for dep in after:
                dependents_of.setdefault(dep, []).append(entry_key)

        return decisions, audit_events, issue_states, premise_rechecks, dependents_of
    finally:
        conn.close()


# ── CLI ──────────────────────────────────────────────────────────────────


def build_report(
    db_path: Path, *, since_ts: float, window_days: float, repo: str | None
) -> Report:
    decisions, audit_events, issue_states, premise_rechecks, dependents_of = load_from_db(
        db_path, since_ts=since_ts, repo=repo
    )
    rows = replay_rows(
        decisions,
        audit_events=audit_events,
        issue_states=issue_states,
        premise_rechecks=premise_rechecks,
        dependents_of=dependents_of,
        since_ts=since_ts,
    )
    return Report(rows=rows, window_days=window_days)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--since", default="7d", help="window to replay, e.g. '7d', '36h' (default: 7d)"
    )
    parser.add_argument("--repo", default=None, help="limit to one coordinator.yml repo key")
    parser.add_argument("--json", action="store_true", help="machine-readable JSON output")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path.home() / ".coord" / "coord.db",
        help="path to coord.db (default: ~/.coord/coord.db)",
    )
    args = parser.parse_args(argv)

    if not args.db.exists():
        print(f"no such database: {args.db}", file=sys.stderr)
        return 2

    try:
        window_seconds = parse_window(args.since)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    since_ts = time.time() - window_seconds
    report = build_report(
        args.db, since_ts=since_ts, window_days=window_seconds / 86400.0, repo=args.repo
    )

    if args.json:
        print(json.dumps(report.as_dict(), indent=2, sort_keys=True))
    else:
        print(render_text(report), end="")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
