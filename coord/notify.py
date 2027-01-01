"""Poll agent servers and post completion/failure comments to GitHub."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

import httpx

if TYPE_CHECKING:
    from coord.board_doctor import StuckRow
    from coord.diagnose import PhantomRowHeal, StuckTestStateHeal
    from coord.merge_queue import QueuedMerge
    from coord.models import Assignment, Board
    from coord.progress import SmokeVerdict

log = logging.getLogger(__name__)

# #4398: a connect attempt to a worker's coord-agent that never completes the
# TCP handshake (a transient SYN the far side never ACKs — e.g. a machine
# briefly too loaded to accept new connections) must give up quickly. A bare
# float `timeout=` applies the SAME budget to connect AND read/write/pool, so
# giving a slow endpoint (a big `/logs` tail) more time to respond also gives
# a slow-to-respond handshake that much longer before the call gives up.
# Keeping the connect leg fixed and short, independent of the read budget,
# bounds that — see `tests/test_notify.py::TestAgentConnectTimeout4398` for
# the real (non-mocked) connect against an unroutable address this is
# checked against.
AGENT_CONNECT_TIMEOUT_SECS = 5.0


def _agent_timeout(read_seconds: float) -> httpx.Timeout:
    """Per-call timeout for a coord-agent request: a short, fixed connect
    budget (``AGENT_CONNECT_TIMEOUT_SECS``) plus *read_seconds* for
    read/write/pool — so a slow body can be given more time without also
    extending how long a dead TCP handshake is tolerated."""
    return httpx.Timeout(read_seconds, connect=AGENT_CONNECT_TIMEOUT_SECS)


# Cache: machine_name → host. Populated by `run(config)` so post_transition →
# _try_parse_and_post_review can fetch a remote agent's log via /logs/<id>
# without threading the Config through every helper.
_AGENT_HOSTS: dict[str, str] = {}


def _agent_host(machine_name: str) -> str | None:
    return _AGENT_HOSTS.get(machine_name)

from coord import github_ops
from coord.claim import review_covers
from coord.comments import (
    EVENT_ADVISORY,
    EVENT_COMPLETION,
    EVENT_FAILURE,
    EVENT_LIVENESS_STALL,
    EVENT_NEEDS_ATTENTION,
    EVENT_NEEDS_DECOMPOSITION,
    EVENT_PLAN,
    EVENT_REFUSED_POLICY,
    EVENT_REFUSED_PREMISE,
    EVENT_STALLED,
    EVENT_STUCK,
    format_liveness_stall,
    format_needs_attention,
    format_plan,
    format_stalled_pipeline,
    format_stalled_pipeline_dispatch,
    format_stuck,
)
from coord.config import Config
from coord.decomposition_chat import is_size_triage_review_target
from coord.dispatch import (
    AGENT_PORT,
    post_advisory,
    post_completion,
    post_failure,
    post_needs_decomposition,
    post_refused_policy,
    post_refused_premise,
)
from coord.progress import parse_progress

# #2272: the mute-Test-stage retry budget. Canonically in `coord.smoke`
# because `dispatch_smoke` is the writer that has to carry the tally across
# its own `running` stamp — a second definition here is exactly how the
# counter and the thing that clobbers it drift apart again. Safe as a
# module-level import: `coord.smoke` reaches config/dispatch/models/revalidate
# and none of them import this module.
from coord.smoke import MUTE_SMOKE_LEG_BUDGET, TEST_STATE_BLOCKED
from coord.smoke import NO_SMOKE_VERDICT_MARKER as _NO_SMOKE_VERDICT_MARKER
from coord.smoke import (
    ABANDONED_BACKGROUND_SMOKE_BUDGET,
    abandoned_background_smoke_legs,
    abandoned_background_smoke_tally,
    finalize_smoke_fanout,
    mute_smoke_legs,
    mute_smoke_tally,
    smoke_leg_capabilities,
)
from coord.state import (
    claim_review_post,
    is_baseline_red_confirmed_skip,
    load_dispatched,
    load_done_reviews_needing_post,
    load_liveness_audit_state,
    load_notified,
    mark_notified,
    mark_review_posted,
    release_review_post_claim,
    save_liveness_audit_state,
    save_plan,
)

# #1710 inventory: kept as a direct import — `is_usage_limit_reason` is a
# trivial string-prefix predicate over `Assignment.failure_reason` (a
# coordinator-authored value stamped by `format_usage_limit_reason`, itself
# only ever produced by the reap path's claude-specific kill detection), not
# a per-provider log-format parse. Any provider's `failure_reason` would be
# checked the same way.
from coord.worker_events import is_usage_limit_reason


@dataclass
class Transition:
    assignment_id: str
    machine_name: str
    repo_name: str
    issue_number: int
    event: str  # completion | failure
    exit_code: int | None


@dataclass
class StuckDetection:
    assignment_id: str
    machine_name: str
    repo_name: str
    issue_number: int
    stuck_message: str
    log_path: str | None


def _stuck_notified_key(assignment_id: str) -> str:
    """Notified ledger key for stuck events.

    Uses a composite key so that a stuck notification does not block later
    completion/failure notifications (which key on bare assignment_id).
    """
    return f"{assignment_id}:stuck"


@dataclass
class NeedsAttentionDetection:
    assignment_id: str
    machine_name: str
    repo_name: str
    issue_number: int
    reason: str  # "wall_clock" | "non_convergence"
    detail: str


def _needs_attention_notified_key(assignment_id: str) -> str:
    """Notified ledger key for needs-attention events (#846).

    Composite key (mirrors :func:`_stuck_notified_key`) so a one-shot
    needs-attention comment does not block later completion/failure/stuck
    notifications, and vice versa.
    """
    return f"{assignment_id}:needs-attention"


@dataclass
class StalledDetection:
    """#1441: a pipeline row whose auto-loop transition already fired once
    but which is stuck on a precondition that landed too late for that
    one-shot reaction to see. See :func:`detect_stalled_pipeline`."""

    assignment_id: str
    machine_name: str
    repo_name: str
    issue_number: int
    reason: str  # "review_request_changes_no_fix" | "review_done_no_verdict" |
    # "done_no_review" | "approved_not_queued" | "merge_conflict_unresolved"
    # (#1478, #1582) | "review_failed_no_verdict" (#1584) |
    # "merge_gate_checks_stale" (#3349)
    detail: str


def _stalled_notified_key(assignment_id: str) -> str:
    """Notified ledger key for stalled-pipeline events (#1441).

    Composite key (mirrors :func:`_needs_attention_notified_key`) so a
    one-shot stalled-pipeline comment does not block later completion/
    failure/stuck/needs-attention notifications for the same assignment_id,
    and vice versa.
    """
    return f"{assignment_id}:stalled"


@dataclass
class LivenessStallDetection:
    """#2048: N consecutive ``blocked`` verdicts from the cheap per-turn
    liveness auditor. See :func:`detect_liveness_stall`."""

    assignment_id: str
    machine_name: str
    repo_name: str
    issue_number: int
    consecutive_blocked: int
    last_verdict: str | None


def _liveness_notified_key(assignment_id: str) -> str:
    """Notified ledger key for liveness-stall events (#2048).

    Composite key (mirrors :func:`_needs_attention_notified_key` /
    :func:`_stalled_notified_key`) so a one-shot liveness comment does not
    block later completion/failure/stuck/needs-attention/stalled
    notifications for the same assignment_id, and vice versa. This exact
    shape is also what keeps ``mark_notified``'s bare-``else`` branch from
    ever writing ``status='failed'`` onto a real assignment row for this
    event — see the comment in ``coord.state._mark_notified_local``.
    """
    return f"{assignment_id}:liveness"


def _fmt_minutes(seconds: float) -> str:
    minutes = seconds / 60.0
    if minutes < 1:
        return f"{seconds:.0f}s"
    if minutes == int(minutes):
        return f"{int(minutes)}m"
    return f"{minutes:.1f}m"


def attention_signal(
    *,
    assignment_type: str,
    status: str | None,
    dispatched_at: float | None,
    review_iteration: int,
    config: Config,
    now: float | None = None,
    provider_name: str | None = None,
    review_of_assignment_id: str | None = None,
    repo_name: str | None = None,
) -> tuple[str, str] | tuple[None, None]:
    """Pure #846 detection core: the two "needs attention" signals, decoupled
    from where the assignment's fields come from.

    1. **Non-convergence**: ``review_iteration >= config.pipeline.
       convergence_rounds`` fix/review rounds without reaching a terminal
       green test verdict + approved review. Checked first — a thrashing
       assignment is worth flagging even if it hasn't yet cleared the
       wall-clock threshold.
    2. **Wall-clock**: running longer than
       ``config.pipeline.attention_threshold_for(assignment_type,
       provider_name=..., review_of_assignment_id=..., repo_name=...)``,
       computed from *dispatched_at*. ``provider_name``/
       ``review_of_assignment_id`` (#1137) let an interactive ``--fix-of``/
       ``--rework-of`` session be recognized despite sharing ``type="work"``
       with headless coding workers; ``repo_name`` (#4142) lets the fixed
       default be replaced by that repo's own learned p90 once there's
       enough history — see :meth:`Config.pipeline.attention_threshold_for`'s
       docstring for both. All three default to ``None`` (no effect) for
       callers that don't have the full assignment record.

    Deliberately time/round-based rather than self-report-based (#448: the
    failure mode that motivated this was a worker that never emitted a
    ``STUCK:`` line — it just silently burned budget while looking
    "productive").

    Shared by :func:`detect_needs_attention` (the coordinator backstop,
    dispatch-ledger-dict based), ``coord.pipeline.compute_pipeline`` (the
    ``/api/pipeline`` field the web dashboard renders), and the dashboard's
    background poller (``Assignment``-object based) — one signal, several
    call sites, instead of three copies of the same threshold logic.

    Returns ``(reason, detail)`` — ``reason`` is ``"wall_clock"`` or
    ``"non_convergence"`` — or ``(None, None)`` when nothing is flagged.
    """
    if (status or "").lower() != "running":
        return None, None
    if now is None:
        now = time.time()

    if review_iteration >= config.pipeline.convergence_rounds:
        return "non_convergence", (
            f"{review_iteration} fix/review round(s) on this assignment "
            f"without reaching a green test verdict + approved review "
            f"(threshold: {config.pipeline.convergence_rounds})."
        )

    threshold = config.pipeline.attention_threshold_for(
        assignment_type,
        provider_name=provider_name,
        review_of_assignment_id=review_of_assignment_id,
        repo_name=repo_name,
    )
    if dispatched_at is not None:
        running_for = now - dispatched_at
        if running_for > threshold:
            return "wall_clock", (
                f"Running {_fmt_minutes(running_for)}, past the "
                f"{_fmt_minutes(threshold)} threshold for "
                f"type={assignment_type!r}."
            )

    return None, None


def detect_needs_attention(
    config: Config, *, now: float | None = None
) -> list[tuple[NeedsAttentionDetection, dict]]:
    """Scan dispatched assignments for the two #846 "needs attention" signals
    (see :func:`attention_signal`). Detection only — no dispatch/kill/handoff
    behaviour.

    Returns ``(NeedsAttentionDetection, dispatch_record)`` pairs for
    assignments that haven't already been notified as needing attention (or
    reached a terminal notification), mirroring :func:`detect_stuck`'s shape
    so callers can post + mark idempotently the same way.
    """
    dispatched = load_dispatched()
    if not dispatched:
        return []
    notified = load_notified()

    active_records = [
        r for r in dispatched
        if r["assignment_id"] not in notified
        and _needs_attention_notified_key(r["assignment_id"]) not in notified
    ]
    if not active_records:
        return []

    results: list[tuple[NeedsAttentionDetection, dict]] = []
    for record in active_records:
        reason, detail = attention_signal(
            assignment_type=record.get("type") or "work",
            status=record.get("status"),
            dispatched_at=record.get("dispatched_at"),
            review_iteration=record.get("review_iteration") or 0,
            config=config,
            now=now,
            provider_name=record.get("provider_name"),
            review_of_assignment_id=record.get("review_of_assignment_id"),
            repo_name=record.get("repo_name"),
        )
        if reason is None:
            continue
        results.append((
            NeedsAttentionDetection(
                assignment_id=record["assignment_id"],
                machine_name=record["machine_name"],
                repo_name=record["repo_name"],
                issue_number=record["issue_number"],
                reason=reason,
                detail=detail,
            ),
            record,
        ))

    return results


def post_needs_attention(detection: NeedsAttentionDetection, record: dict) -> None:
    """Post a needs-attention comment to GitHub and mark notified (#846)."""
    body = format_needs_attention(
        assignment_id=detection.assignment_id,
        machine_name=detection.machine_name,
        repo_name=detection.repo_name,
        issue_number=detection.issue_number,
        reason=detection.reason,
        detail=detection.detail,
    )
    github_ops.post_issue_comment(
        record["repo_github"], detection.issue_number, body
    )
    mark_notified(_needs_attention_notified_key(detection.assignment_id), EVENT_NEEDS_ATTENTION)


# ── Liveness auditor (#2048) ─────────────────────────────────────────────────
#
# Tier 2.5 in the stall-detection ladder (see coord/liveness_auditor.py's
# module docstring): a cheap, independent, per-turn judgment call, sitting
# between EVENT_NEEDS_ATTENTION (a clock, no judgment) and a metered
# adversarial review (judgment, but only at a stage boundary). Detection +
# a one-shot GitHub comment only, mirroring detect_needs_attention's/
# detect_stalled_pipeline's contract exactly: this function NEVER sets
# Assignment.status/review_state/test_state, never kills/reassigns a
# worker, and never influences a merge decision. It only ever (a) runs a
# `claude -p` subprocess against a fixed-size (objective, latest-turn)
# context and (b) records/reads the resulting strike streak.


def _latest_turn_text_for_liveness(
    machine_name: str, log_path: str | None, assignment_id: str,
) -> str | None:
    """Best-effort latest-assistant-turn text for a RUNNING assignment, for
    the liveness auditor.

    Mirrors :func:`_fetch_raw_log_text`'s local-file-then-agent-fetch
    fallback (that helper takes a completed :class:`Transition`; this one
    is called against a still-running assignment, so it takes the bare
    fields instead) — with one deliberate difference: the local-file
    branch uses :func:`coord.worker_events.latest_assistant_turn_text`'s
    seek-based tail read (``tail_bytes=65536``) instead of reading the
    whole file into memory. This runs once per debounce interval for the
    *entire lifetime* of a running assignment, so a full read here would
    quietly turn "audit cost is flat" into "disk I/O scales with log
    size" — worst in exactly the stuck-worker-with-a-growing-log scenario
    the auditor exists to catch (#2048 review). The remote (agent-fetch)
    branch has no tail-range support server-side, so it still fetches the
    full response and slices in Python.

    Returns ``None`` on any I/O failure or if the tail has no assistant
    turn yet — best-effort, the auditor must never be the reason
    ``coord notify`` raises.

    The ``log_path`` recorded on an :class:`~coord.agent.AgentAssignment` is
    a path on the *worker's own* machine, and ``coord notify`` normally runs
    on the daemon host — so for the multi-machine fleet topology this repo
    is built around, that path usually does NOT exist locally and the HTTP
    fallback is the only branch that can ever return text. The local branch
    is therefore taken only when the file actually exists: because
    :func:`~coord.worker_events.latest_assistant_turn_text` swallows a
    missing/unreadable file and returns ``None`` internally, committing to
    it unconditionally would make the agent-fetch below dead code and the
    auditor would silently never fire for any remote worker (#2048 review).
    """
    if log_path:
        from coord.worker_events import latest_assistant_turn_text  # noqa: PLC0415

        try:
            local_readable = Path(log_path).is_file()
        except OSError:
            local_readable = False
        if local_readable:
            return latest_assistant_turn_text(log_path, tail_bytes=65536)
    host = _agent_host(machine_name)
    if host:
        from coord.worker_events import latest_assistant_turn_text_from_text  # noqa: PLC0415

        try:
            resp = httpx.get(
                f"http://{host}:{AGENT_PORT}/logs/{assignment_id}",
                timeout=_agent_timeout(15.0),
            )
            resp.raise_for_status()
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            log.debug("agent %s unreachable for /logs fetch: %s", host, exc)
            return None
        except (httpx.HTTPError, httpx.TimeoutException):
            return None
        return latest_assistant_turn_text_from_text(resp.text[-65536:])
    return None


def detect_liveness_stall(
    config: Config, *, now: float | None = None
) -> list[tuple[LivenessStallDetection, dict]]:
    """#2048: run the cheap per-turn liveness auditor against running
    assignments and flag the ones whose latest turns earned
    ``config.pipeline.liveness_auditor.strikes`` consecutive ``blocked``
    verdicts in a row.

    Returns ``(LivenessStallDetection, dispatch_record)`` pairs, mirroring
    :func:`detect_needs_attention`'s shape. No-ops entirely (returns ``[]``
    without touching the DB or spawning a subprocess) when
    ``config.pipeline.liveness_auditor.enabled`` is ``False`` — the default.
    """
    cfg = config.pipeline.liveness_auditor
    if not cfg.enabled:
        return []

    from coord.liveness_auditor import (  # noqa: PLC0415
        apply_verdict,
        run_audit,
        should_audit,
        strip_self_report_lines,
    )

    if now is None:
        now = time.time()

    dispatched = load_dispatched()
    if not dispatched:
        return []
    notified = load_notified()

    active_records = [
        r for r in dispatched
        if (r.get("status") or "").lower() == "running"
        and r["assignment_id"] not in notified
        and _liveness_notified_key(r["assignment_id"]) not in notified
    ]
    if not active_records:
        return []

    machines_by_name = {m.name: m for m in config.machines}
    by_machine: dict[str, list[dict]] = {}
    for r in active_records:
        by_machine.setdefault(r["machine_name"], []).append(r)

    # Deliberately serial: each `run_audit` call below is a subprocess
    # spawn with up to a `timeout_seconds` (default 30s) ceiling, and
    # audits for every not-yet-raised running assignment past its
    # debounce window run one at a time in this loop. At today's typical
    # concurrency this is a non-issue; if the audited fleet grows enough
    # for a single `coord notify` pass to stack up meaningful wall-clock
    # time here, parallelize (e.g. a bounded thread pool around
    # `run_audit`) rather than accept unbounded serial latency (#2048
    # review).
    results: list[tuple[LivenessStallDetection, dict]] = []
    for machine_name, records in by_machine.items():
        machine = machines_by_name.get(machine_name)
        if machine is None:
            continue
        status = _agent_status(machine.host)
        if status is None:
            continue
        active_by_id: dict[str, dict] = {}
        for entry in status.get("active", []):
            eid = entry.get("id")
            if eid:
                active_by_id[eid] = entry

        for record in records:
            aid = record["assignment_id"]
            entry = active_by_id.get(aid)
            if entry is None:
                continue

            state = load_liveness_audit_state(aid)
            if state.raised:
                continue
            if not should_audit(
                last_audit_at=state.last_audit_at,
                now=now,
                debounce_seconds=cfg.debounce_seconds,
            ):
                continue

            # Seek-based tail read for a local log (see
            # _latest_turn_text_for_liveness's docstring) — the auditor
            # only ever needs the single most recent turn, never the
            # whole (potentially multi-MB) transcript, and this repeats
            # every debounce interval for the assignment's whole runtime.
            turn_text = _latest_turn_text_for_liveness(
                record["machine_name"], entry.get("log_path"), aid
            )
            if turn_text is None:
                continue  # no assistant turn yet, or fetch failed

            # #2048 context isolation: strip the worker's own STATUS:/
            # STUCK: lines before the auditor ever sees this turn — see
            # coord.liveness_auditor's module docstring.
            turn_text = strip_self_report_lines(turn_text)

            outcome = run_audit(
                record.get("briefing") or "",
                turn_text,
                model=cfg.model,
                claude_bin=cfg.claude_bin,
                timeout=cfg.timeout_seconds,
            )
            new_state, just_raised = apply_verdict(
                state, outcome.verdict, now=now, strikes=cfg.strikes
            )
            save_liveness_audit_state(aid, new_state)

            if just_raised:
                results.append((
                    LivenessStallDetection(
                        assignment_id=aid,
                        machine_name=record["machine_name"],
                        repo_name=record["repo_name"],
                        issue_number=record["issue_number"],
                        consecutive_blocked=new_state.consecutive_blocked,
                        last_verdict=new_state.last_verdict,
                    ),
                    record,
                ))

    return results


def post_liveness_stall(detection: LivenessStallDetection, record: dict) -> None:
    """Post a liveness-stall comment to GitHub and mark notified (#2048)."""
    body = format_liveness_stall(
        assignment_id=detection.assignment_id,
        machine_name=detection.machine_name,
        repo_name=detection.repo_name,
        issue_number=detection.issue_number,
        consecutive_blocked=detection.consecutive_blocked,
    )
    github_ops.post_issue_comment(
        record["repo_github"], detection.issue_number, body
    )
    mark_notified(_liveness_notified_key(detection.assignment_id), EVENT_LIVENESS_STALL)


# ── Stalled-pipeline sweeper (#1441) ────────────────────────────────────────
#
# The auto-loop (coord.auto_loop) only reacts to review/fix TRANSITIONS — the
# instant `coord notify` sees a review or fix flip to `done` during THAT
# pass. Once the transition is consumed nothing ever re-examines the row, so
# a precondition that lands late (a Test verdict backfilled two days after
# the review completed — vimcode #602) leaves it stranded: looks complete on
# the board, isn't. This sweeper re-scans every *done* work chain on the
# board each notify pass and flags the ones stuck on an unmet precondition
# a fresh transition would have already resolved. Detection only — no
# dispatch, mirroring detect_needs_attention's contract.


def _pipeline_heads(board: "Board") -> list["Assignment"]:
    """Return the most-recent WORK_LIKE_TYPES assignment per (repo, issue).

    A row can be bounced through 1+ auto-loop fix iterations, each a
    separate ``Assignment`` sharing the same ``(repo_name, issue_number)``.
    Only the most recent one reflects the pipeline's actual current
    position — earlier rows in the chain are superseded, and evaluating them
    too would re-flag a condition a later fix already addressed.
    """
    from coord.models import WORK_LIKE_TYPES  # noqa: PLC0415

    all_assignments = list(board.active) + list(board.completed)
    heads: dict[tuple[str, int], "Assignment"] = {}
    for a in all_assignments:
        if a.type not in WORK_LIKE_TYPES:
            continue
        key = (a.repo_name, a.issue_number)
        ts = a.dispatched_at or a.finished_at or 0.0
        cur = heads.get(key)
        cur_ts = (cur.dispatched_at or cur.finished_at or 0.0) if cur is not None else -1.0
        if cur is None or ts >= cur_ts:
            heads[key] = a
    return list(heads.values())


def detect_stalled_pipeline(
    config: Config,
    *,
    board: "Board | None" = None,
    merge_queue_items: list | None = None,
    terminal_cache: dict | None = None,
    ignore_notified: bool = False,
) -> list[tuple[StalledDetection, "Assignment"]]:
    """Scan the board for *done* work chains stuck on an unmet precondition
    that a fresh review/fix transition would already have resolved (#1441).

    Seven candidate stall states, checked per pipeline "head" (the most
    recent work-like assignment for a given (repo, issue) — see
    :func:`_pipeline_heads`):

    1. ``review_request_changes_no_fix`` — the head's linked review
       completed with verdict ``request-changes`` and no fix assignment was
       ever dispatched in response (the vimcode #602 reference case: the
       review's transition fired and was consumed while some other
       precondition was outstanding, and nothing has re-examined it since).
    2. ``review_done_no_verdict`` (#1582) — the head's linked review is
       ``status="done"`` but ``review_verdict IS NULL``: the reviewing
       session finalised without ever capturing a verdict (elitebook's
       documented ~14% review-verdict drop rate, #873).

       #2019: the detail text used to blame this on "the session likely
       failed to start or exited before recording one (#812)" for EVERY
       review. That was wrong twice over on the #1956 reference case — the
       session ran 392s, produced a complete 6.5KB review and exited 0, and
       #812 is CLOSED and was about *interactive* reviews, while that one was
       ``interactive=False``. An operator following it looked at a closed
       issue and a false cause. The wording is now provider-aware: a headless
       review that reached ``done`` is reported as the
       END_REVIEW-without-verdict class (#1956), and only a ``claude-pty``
       review still cites #812's never-started shape.

       This matches NONE of the other three arms — it
       isn't ``request-changes`` (no verdict at all), a review WAS
       dispatched (so not ``done_no_review``), and there is no approval (so
       not ``approved_not_queued``) — so before this arm existed it fell
       through every check and parked the drive forever (#1582's own
       observed case, #1563).
    3. ``done_no_review`` — the head carries a terminal Test verdict
       (``passed``/``skipped``) that is not a #2170 baseline-red bypass
       (:func:`coord.state.is_baseline_red_confirmed_skip` — #4532: that
       shape is not "Test cleared"), the "review" gate is required, the
       completion is not an interactive (``provider_name="claude-pty"``)
       session (interactive completions are deliberately excluded from
       automatic review dispatch — #555), and yet no review assignment was
       ever dispatched for it.
    4. ``approved_not_queued`` — the head satisfies every merge gate
       (:func:`coord.merge_queue.passes_merge_gates` — reused rather than
       re-derived, per #1441's own request) but has no merge-queue entry.
    5. ``merge_conflict_unresolved`` (#1478) — the head already HAS a
       merge-queue entry, but that entry is parked ``CONFLICT`` with an
       error :func:`coord.merge_queue.classify_conflict` calls
       ``"rebaseable"`` and no conflict-fix attempt is active or already
       failed (:func:`coord.conflict_fix.has_prior_conflict_fix`). This is
       exactly the gap :mod:`coord.commands.merge`'s
       ``_dispatch_conflict_fixes`` docstring calls out for the ``--only``
       path pre-#1474 — a bare ``CONFLICT`` row that never got a second
       classify-and-dispatch pass, except here for *any* path (not only
       ``--only``): a ``coord merge`` invocation that dispatched a
       conflict-fix which then failed to actually attempt (no idle
       machine) leaves the entry parked with nothing watching it.
    6. ``merge_gate_checks_stale`` (#3349) — the head's merge-queue entry
       is still ``PENDING`` (never flips to ``CONFLICT`` — staleness is a
       gate refusal recorded at CI-check time, not a merge-attempt
       failure) but its stored ``error`` starts with
       :data:`coord.merge_queue.CI_STALE_PREFIX`: every gate ahead of CI
       (review, smoke, uat) already passed and the checks themselves are
       neither failed nor pending, only stale against a base that has
       moved since they ran. Nothing else in the system can clear this —
       ``coord merge --revalidate`` deliberately excludes it (a same-base
       CI re-run can never see a moved base) — so it is the one merge-gate
       refusal kind with no automatic remedy anywhere until this arm:
       reuse the same rebase-and-push worker
       :func:`coord.conflict_fix.dispatch_conflict_fix` already provides
       for ``merge_conflict_unresolved``, gated by the same
       :func:`coord.conflict_fix.has_prior_conflict_fix` retry cap so a
       second staleness block on the same base does not dispatch a second
       worker.
    7. ``review_failed_no_verdict`` (#1584) — the head's linked review
       WORKER died (transient API error, network drop, ...) before ever
       producing a verdict — ``status="failed"`` with no
       ``review_verdict``. Before #1584 this could not happen (a dying
       review was mislabelled ``done``, silently masquerading as a real
       completion); now that it is correctly ``failed``, it needs its own
       arm here so it is not silently skipped (``reason`` staying ``None``)
       the way an unrecognized status would be.

    Every candidate is checked against the shared #522 terminal-state guard
    (:func:`coord.github_ops.work_is_terminal`, via *terminal_cache* — the
    same cache :func:`coord.notify.run` threads through the review/fix
    auto-loop calls) so a closed issue or merged PR never surfaces, and
    (unless *ignore_notified* is set) against the ``notified`` ledger
    (composite key, :func:`_stalled_notified_key`) so a flagged row is not
    re-flagged every pass.

    *ignore_notified* (#2679): the ``notified`` ledger is right for the
    one-shot GitHub comment this function's other callers post — chatty by
    design, so it must stop repeating itself. It is wrong for a *terminal*
    stall, which cannot resolve itself: miss the single comment and the row
    becomes permanently invisible even though the underlying condition is
    still true. ``coord health``'s ``stalled_pipeline`` check passes
    ``ignore_notified=True`` so it re-derives the same rows from live state
    on every run, independent of whatever the GitHub-comment ledger already
    recorded — see ``coord/health/checks/stalled_pipeline.py``.

    Detection only, mirroring :func:`detect_needs_attention`'s contract — no
    dispatch, no kill, no handoff (that lives in
    :func:`dispatch_stalled_pipeline_action`, #1478, gated behind
    ``config.pipeline.auto_dispatch_stalled``). *board* / *merge_queue_items*
    / *terminal_cache* are all optional so callers (tests, or a future
    ``reconcile()`` caller) can supply their own instead of hitting the
    board service / DB / GitHub.
    """
    # `github_ops` is already imported at module level (used by every other
    # post_* helper in this file) — no local re-import here, so a caller
    # that mocks `coord.notify.github_ops.post_issue_comment` for the
    # posting side doesn't also have to reason about a separately-imported
    # local name for the terminal-state check below.
    from coord.auto_loop import FIX_DISPATCH_TYPES  # noqa: PLC0415
    from coord.conflict_fix import has_prior_conflict_fix  # noqa: PLC0415
    from coord.merge_queue import (  # noqa: PLC0415
        CI_STALE_PREFIX,
        CONFLICT,
        PENDING,
        classify_conflict,
        live_gate_entry,
        load_queue,
        passes_merge_gates,
    )
    from coord.models import trust_issue_closed_for  # noqa: PLC0415

    if board is None:
        from coord.board_service import read_board  # noqa: PLC0415
        board = read_board()
    if merge_queue_items is None:
        merge_queue_items = load_queue()
    if terminal_cache is None:
        terminal_cache = {}

    notified = load_notified()
    all_assignments = list(board.active) + list(board.completed)

    results: list[tuple[StalledDetection, "Assignment"]] = []
    for work in _pipeline_heads(board):
        if work.status != "done" or not work.assignment_id:
            continue
        if not ignore_notified and _stalled_notified_key(work.assignment_id) in notified:
            continue

        repo = config.repo(work.repo_name)
        repo_github = repo.github if repo is not None else None
        # #2639: trust_issue_closed_for(work.type) — _pipeline_heads(board)
        # can surface test-author/mock-author heads, whose issue_number is
        # the milestone's tracking issue (closed for most of its life while
        # slices are still authored against it), not this row's own
        # deliverable. Trusting a closed tracking epic here would suppress
        # a legitimate stall notification for a genuinely stuck slice.
        if repo_github and github_ops.work_is_terminal(
            repo_github,
            work.issue_number,
            work.branch,
            cache=terminal_cache,
            trust_issue_closed=trust_issue_closed_for(getattr(work, "type", None)),
        ):
            continue

        required_gates = work.required_gates or list(config.pipeline.default_gates)

        review = next(
            (
                a for a in all_assignments
                if a.review_of_assignment_id == work.assignment_id and a.type == "review"
            ),
            None,
        )

        # #1566: a review that just finished lands on status="finalizing"
        # (not "done") until `coord notify`'s own _try_parse_and_post_review
        # promotes it — i.e. THIS function is what closes that window. None
        # of the `review.status == "done"` checks below match "finalizing",
        # so a still-finalizing review falls through this whole if/elif
        # chain with `reason` left unset (no stall reported), which is
        # correct as long as the finalizing window stays short. That relies
        # on `coord notify` actually running again soon — nothing here
        # guards against `coord notify` itself never running (e.g. daemon
        # down), which would leave the row on "finalizing" forever without
        # ever tripping this stall detector.
        reason: str | None = None
        detail = ""

        if (
            review is not None
            and review.status == "done"
            and review.review_verdict == "request-changes"
        ):
            fix = next(
                (
                    a for a in all_assignments
                    if a.review_of_assignment_id == work.assignment_id
                    and a.type in FIX_DISPATCH_TYPES
                ),
                None,
            )
            if fix is None:
                reason = "review_request_changes_no_fix"
                detail = (
                    f"Review {review.assignment_id} completed with "
                    "request-changes and no fix worker was ever dispatched "
                    "for it."
                )
        elif (
            review is not None
            and review.status == "done"
            and review.review_verdict is None
        ):
            # #1582: a review that finalised `done` with NO verdict ever
            # captured. Checked BEFORE the `review is None or review.status
            # == "done"` catch-all below — that branch's merge-gate check
            # (`passes_merge_gates`) never fires for a `None` verdict (no
            # approval), so this row would otherwise fall all the way
            # through with `reason` left unset.
            reason = "review_done_no_verdict"
            # #2019: provider-aware, because the pre-#2019 single sentence
            # ("the session likely failed to start or exited before recording
            # one (#812)") was demonstrably false for the headless case and
            # pointed at a CLOSED issue about interactive reviews. See this
            # function's docstring, arm 2.
            if review.provider_name == "claude-pty":
                detail = (
                    f"Review {review.assignment_id} finalised as done but no "
                    "verdict was ever captured — an interactive review that "
                    "failed to start, or exited before `coord report-result` "
                    "ran (#812)."
                )
            else:
                detail = (
                    f"Review {review.assignment_id} finalised as done but no "
                    "verdict was ever captured. This is a HEADLESS review "
                    "that ran to completion (a session that died lands "
                    "status='failed', not 'done'), so the reviewer's "
                    "REVIEW_VERDICT header was omitted or unparsed — the "
                    "END_REVIEW-without-verdict class (#1956), not a "
                    "never-started session. The verdict is very likely "
                    "already in the transcript; relay it rather than "
                    "re-dispatching: coord report-result --assignment "
                    f"{review.assignment_id} --status done --verdict "
                    "<approve|request-changes> --verdict-source recovered "
                    "--verdict-reason '...' --body-file <extracted-review.md>"
                )
        elif (
            review is None
            and "review" in required_gates
            and work.provider_name != "claude-pty"
            and work.test_state in ("passed", "skipped")
            # #4532: a baseline-red (#2170) "skipped" verdict is a statement
            # about the TEST MACHINE's own merge-base, not the branch — this
            # recovery calls `dispatch_review` directly with no Test gate of
            # its own, so it must not treat that shape as "Test cleared"
            # either (claude-coordinator#4511/#4523).
            and not is_baseline_red_confirmed_skip(work.test_state, work.test_confirmation)
            # A scoped re-review covering this leg carries it only in
            # `review_scoped_work_id` until its verdict is propagated; it is
            # a review of this leg, and dispatching another would repeat it.
            and not any(
                review_covers(a, work.assignment_id, include_dead=False, board=board)
                for a in all_assignments
            )
        ):
            reason = "done_no_review"
            detail = (
                f"Work is done with test_state={work.test_state!r} but no "
                "review assignment was ever dispatched for it."
            )
        elif review is not None and review.status == "failed":
            # #1584: the review worker died (transient API error, network
            # drop, ...) before producing a verdict. Checked before the
            # `review is None or review.status == "done"` catch-all below so
            # a failed review is never mistaken for "no review dispatched"
            # or "review approved" — neither of which is true here.
            #
            # ...UNLESS it was killed by the account's usage limit. That is
            # an account-wide exhausted budget, not a per-review defect:
            # `AgentServer._reap` lands a usage-limit kill on FAILED exactly
            # like an api_error kill, so without this guard the sweep would
            # spend this work row's ONE auto-recovery action (the
            # `_stalled_notified_key` ledger is one-shot per work row) on a
            # `dispatch_review` that is guaranteed to die the same way until
            # the reset — the precise anti-pattern `reconcile.py`'s
            # `auto_reassign` block was hardened against in #1461, and the
            # one `coord/drive.py`'s `_decide_review` already guards with
            # this same predicate. Skipped at CLASSIFICATION rather than
            # declined at dispatch so the row is never marked notified: a
            # later review attempt that fails for a *different* (genuinely
            # recoverable) reason can still be picked up by a future tick.
            if is_usage_limit_reason(review.failure_reason):
                continue
            reason = "review_failed_no_verdict"
            detail = (
                f"Review {review.assignment_id} failed "
                f"({review.failure_reason or 'no reason recorded'}) before "
                "producing a verdict, and no retry was dispatched."
            )
        elif review is None or review.status == "done":
            # Either the review gate doesn't apply, or a review already
            # completed without leaving a request-changes verdict blocking
            # it (approved, or advanced past advisory-only nits) — the only
            # remaining question is whether it made it into the merge queue,
            # and if it did, whether that entry is stuck.
            # #4382: match the SAME way `enqueue_approved_work` itself
            # resolves "does this assignment's branch already have a queue
            # entry" (`find_live_queue_entry_for_assignment`) — an exact
            # `assignment_id` match alone can miss an entry that genuinely
            # exists, just keyed to a sibling same-branch assignment
            # `group_branch_candidates`'s winner-selection picked instead
            # of `work` (this function's own `_pipeline_heads` pick). Uses
            # the LIVE-only variant, not the raw match: a MERGED/SKIPPED/
            # HUMAN_REQUIRED entry sharing the branch is the terminal record
            # of a DIFFERENT, earlier occupant (e.g. a `--fix-of` leg reusing
            # an already-merged branch) — treating that as "queued" would
            # swallow the stall instead of surfacing it below.
            from coord.merge_queue import (  # noqa: PLC0415
                find_live_queue_entry_for_assignment,
            )

            matching_entry = find_live_queue_entry_for_assignment(
                merge_queue_items, work, repo_github,
            )
            if matching_entry is None:
                # #2085: `work` is a raw board Assignment — no
                # `branch_head_sha`/`repo_github`/`target_branch` attribute,
                # so handing it straight to `passes_merge_gates` made the
                # #821 SHA-freshness check inside `has_approved_review`
                # permanently unconfirmable (fails closed on every review
                # carrying a real `review_head_sha`, i.e. virtually every
                # modern approval). Build the same live-anchored synthetic
                # entry `coord.gates.build_gate_report` uses so a genuinely
                # fresh approval can still be confirmed via `github_ops`
                # (already imported at module level). Falls back to the raw
                # `work` row (still gh_ops-backed, just missing target_branch/
                # repo_github) when the repo isn't configured — the gate
                # then fails closed exactly as before, never open.
                gate_entry = work
                if repo is not None and repo_github:
                    from coord.branch_model import (  # noqa: PLC0415
                        resolve_base_branch_for_issue_number,
                    )
                    target_branch = resolve_base_branch_for_issue_number(
                        repo, repo_github, work.issue_number,
                    )
                    gate_entry = live_gate_entry(
                        work, repo_github, target_branch, github_ops
                    )
                if passes_merge_gates(gate_entry, config, board, gh_ops=github_ops):
                    reason = "approved_not_queued"
                    detail = (
                        "Work passes every merge gate (review + test) but has "
                        "no merge-queue entry."
                    )
            elif (
                matching_entry.state == CONFLICT
                and classify_conflict(matching_entry.error) == "rebaseable"
                and not has_prior_conflict_fix(
                    board,
                    matching_entry.assignment_id,
                    current_error=matching_entry.error,
                )
            ):
                # #1478: a rebaseable CONFLICT with no active/failed
                # conflict-fix attempt — the #1474 classify-and-dispatch step
                # never got (or never got a second) chance at this entry.
                reason = "merge_conflict_unresolved"
                detail = (
                    f"Merge queue entry for branch {matching_entry.branch!r} is "
                    f"stuck in CONFLICT ({matching_entry.error or 'no error recorded'}) "
                    "with no active or previously-failed conflict-fix attempt."
                )
            elif (
                matching_entry.state == PENDING
                and (matching_entry.error or "").startswith(CI_STALE_PREFIX)
                and not has_prior_conflict_fix(
                    board,
                    matching_entry.assignment_id,
                    current_error=matching_entry.error,
                )
            ):
                # #3349: refused SOLELY on stale CI — every gate ahead of CI
                # (review/smoke/uat) already passed, and the checks
                # themselves are neither failed nor pending, only stale
                # against a base that moved since they last ran
                # (`coord.merge_queue.CI_STALE_PREFIX`, set by
                # `_entry_gate_status`/`process()`, never `checks_failed`/
                # `checks_pending` — see `MERGE_GATE_REFUSAL_KINDS`). Unlike
                # a mechanical conflict, staleness never flips `state` away
                # from PENDING, so this checks `error`'s prefix directly
                # rather than `state == CONFLICT`.
                reason = "merge_gate_checks_stale"
                detail = (
                    f"Merge queue entry for branch {matching_entry.branch!r} is "
                    f"blocked solely on stale CI ({matching_entry.error}) with no "
                    "active or previously-failed rebase attempt."
                )

        if reason is None:
            continue

        results.append((
            StalledDetection(
                assignment_id=work.assignment_id,
                machine_name=work.machine_name,
                repo_name=work.repo_name,
                issue_number=work.issue_number,
                reason=reason,
                detail=detail,
            ),
            work,
        ))

    return results


def post_stalled_pipeline(detection: StalledDetection, config: Config) -> None:
    """Post a stalled-pipeline comment to GitHub and mark notified (#1441)."""
    repo = config.repo(detection.repo_name)
    repo_github = repo.github if repo is not None else None
    if not repo_github:
        return
    body = format_stalled_pipeline(
        assignment_id=detection.assignment_id,
        machine_name=detection.machine_name,
        repo_name=detection.repo_name,
        issue_number=detection.issue_number,
        reason=detection.reason,
        detail=detection.detail,
    )
    github_ops.post_issue_comment(repo_github, detection.issue_number, body)
    mark_notified(_stalled_notified_key(detection.assignment_id), EVENT_STALLED)


# ── idle-fleet-root phone alert ─────────────────────────────────────────────


def post_idle_fleet_root_alert(row: "StuckRow") -> bool:
    """One phone alert for a whole repo sitting idle behind *row* — a
    drive-queue root `coord.board_doctor.idle_fleet_root_rows` already
    confirmed is (a) the bottom of every blocked/parked row's own
    ``after=`` chain in a repo with 0 ``running`` rows, and (b) stuck on a
    cause no handler in this epic auto-fixes.

    Routes through `coord.board_doctor_policy.write_drive_escalation` —
    the ONE `drive_escalations` write path every other board-doctor alert
    shares, which is also the ONLY thing that reaches the operator's
    phone: `coord.notifier.collect.halted_drives` reads that table and
    hands every open row to `coord.notifier.transport` (ntfy), the one
    module in this repo that speaks to a push endpoint at all. A GitHub
    issue comment, by contrast, pages nobody — nothing under
    `coord/notifier/` or the phone PWA reads issue comments.

    Keyed under a synthetic repo name, ``(idle-fleet-root:<repo>)``, with
    *row*'s own issue number — not the root's real ``(repo, issue)`` —
    the same pattern `coord.notifier.collect.drain_overdue` already uses
    for a release cordon's escalation key. The root's real issue already
    owns that exact ``(repo, issue)`` slot for its own ordinary
    ``board-doctor:drive-queue`` escalation (same cause); writing a
    second record under the identical key would collide with — and
    silently supersede — that row instead of adding a second,
    independently backed-off alert. The synthetic key gives this alert
    its own `drive_escalations` row, so `coord.state.board_doctor_
    alert_due`/`mark_board_doctor_escalated`'s backoff applies to it
    exactly like every other `sweep` alert.

    Reuses `coord.board_doctor_policy._alert_resolution` for *row*'s own
    cause rather than a second, independently-maintained cause -> command
    table (#2096: one question, one answer) — the exact text/command
    every ordinary board-doctor alert already shows for this cause.

    Returns ``True`` only once the escalation write is confirmed read
    back (`write_drive_escalation`'s own contract) — an unparseable key
    or an unconfirmed write returns ``False`` so the next due sweep gets
    another chance; never raises.
    """
    from coord.drive_queue import parse_key  # noqa: PLC0415

    parsed = parse_key(row.key)
    if parsed is None:
        return False
    repo_name, issue_number = parsed

    from coord.board_doctor_policy import (  # noqa: PLC0415
        _alert_resolution,
        _board_doctor_stage,
        write_drive_escalation,
    )

    resolution_suffix, command = _alert_resolution(row, repo_name, issue_number)
    evidence_text = " | ".join(row.evidence) if row.evidence else "(no evidence recorded)"
    reason = (
        f"{repo_name} has no running drive-queue row, and every "
        f"blocked/parked row traces back to {row.key} — cause={row.cause} "
        f"(confidence={row.confidence}){resolution_suffix}. "
        f"Evidence: {evidence_text}"
    )
    gate_readings = f"queue={row.queue} | cause={row.cause} | evidence={evidence_text}"
    result = write_drive_escalation(
        f"(idle-fleet-root:{repo_name})",
        issue_number,
        stage=_board_doctor_stage(row.queue),
        reason=reason,
        gate_readings=gate_readings,
        proposed_command=command,
        row=row,
    )
    return result is True


def _default_stalled_root_notifier(title: str, body: str) -> bool:
    """Push *title*/*body* straight to the configured ntfy transport
    (#4264), bypassing `coord.notifier`'s own advisory tick entirely.

    That tick's dedupe (`coord.notifier.predicate.select_deliverable`)
    fires a given subject/condition pair **once, ever** — a halted-drive
    event for a root that stays stuck for weeks only ever pages once,
    which is precisely how #4264's incident hid a fresh 8h overnight stall
    behind a covering escalation delivered long before. The guarantee this
    backs (:func:`ensure_stalled_root_push`) needs its OWN re-notify
    schedule, so it cannot route through that dedupe — it talks to the
    transport directly instead.

    Mirrors `coord.notifier.service._tick`'s own ``enabled`` gate: a
    coordinator with no ``notifications:`` block (or an explicit
    ``enabled: false``) must behave exactly as before this guarantee
    existed — reporting "not delivered" here rather than silently paging
    through a channel the operator never opted into. Never raises: an
    exception anywhere in config load or transport construction is "not
    delivered", not a crash.
    """
    try:
        from coord.commands._common import resolve_and_load_config  # noqa: PLC0415
        from coord.notifier.models import Message  # noqa: PLC0415
        from coord.notifier.transport import build_transport, safe_send  # noqa: PLC0415

        config = resolve_and_load_config(None)
        cfg = getattr(config, "notifications", None)
        if cfg is None or not getattr(cfg, "enabled", False):
            return False
        transport = build_transport(cfg)
        result = safe_send(
            transport,
            Message(title=title, body=body, tags=("rotating_light",), priority=4),
        )
        return bool(result.ok)
    except Exception:  # noqa: BLE001 — see docstring; "not delivered", never a crash
        return False


#: The synthetic ``repo_name`` prefix :func:`ensure_stalled_root_push` files
#: its own bookkeeping row under (``(stalled-root:<repo>)``) — never a real
#: repo, so it can never collide with the root's own ``(repo, issue)`` slot
#: or `idle-fleet-root`'s own synthetic key. Exported so
#: `coord.notifier.collect.halted_drives` can recognize and skip it: that
#: row exists purely to remember when THIS function last delivered a push
#: directly to the transport (see its own docstring) — it is not a fresh
#: escalation waiting for the notifier's async tick to page on, and reading
#: it back as one would send a second, redundant push for the same root
#: every tick after the first (#4264).
STALLED_ROOT_GUARD_REPO_PREFIX = "(stalled-root:"


def is_stalled_root_guard_repo(repo_name: str) -> bool:
    """Is *repo_name* :func:`ensure_stalled_root_push`'s own synthetic
    bookkeeping key rather than a real repo? See
    :data:`STALLED_ROOT_GUARD_REPO_PREFIX`."""
    return repo_name.startswith(STALLED_ROOT_GUARD_REPO_PREFIX)


#: The ``gate_readings`` key :func:`ensure_stalled_root_push` stamps its
#: own delivery clock under — see that function's docstring for why this
#: reads back a value it wrote itself rather than `drive_escalations`'
#: own ``created_at``.
_DELIVERED_AT_KEY = "delivered_at"


def _parse_delivered_at(escalation: dict | None) -> float | None:
    """Pull :data:`_DELIVERED_AT_KEY` back out of a
    ``(stalled-root:<repo>)`` escalation's ``gate_readings`` — ``None`` for
    no record, a malformed value, or a record this function never wrote
    (no matching key at all)."""
    if not escalation:
        return None
    for part in str(escalation.get("gate_readings") or "").split(" | "):
        key, _, value = part.partition("=")
        if key.strip() == _DELIVERED_AT_KEY:
            try:
                return float(value.strip())
            except ValueError:
                return None
    return None


def ensure_stalled_root_push(
    row: "StuckRow",
    *,
    blocked_dependents: int,
    proposed_command: str = "",
    other_delivered_at: float | None = None,
    now: float | None = None,
    notifier: "Callable[[str, str], bool] | None" = None,
    redeliver_interval_hours: float | None = None,
) -> bool:
    """#4264: guarantee exactly one DELIVERED phone push per stalled root,
    deduplicated by the root's own ``(repo, issue)`` — never by which
    board-doctor stage happens to own its ordinary escalation slot right
    now — and re-sent after *redeliver_interval_hours* (default
    :data:`coord.board_doctor_policy.STALLED_ROOT_REDELIVER_INTERVAL_HOURS`,
    6h) while the root stays stuck.

    *other_delivered_at*, when given, is the most recent CONFIRMED delivery
    this root got through a DIFFERENT channel — the covering escalation's
    own real ntfy push, per `coord.board_doctor_policy.
    _covering_escalation_delivered_at`. Deduping is by root, never by
    stage (#4264): a root whose covering escalation already reached the
    phone within the interval needs no SECOND push just because this
    function has never fired for it before, so the due-check below
    compares *now* against whichever of this function's own last send or
    *other_delivered_at* is more recent.

    This is the companion to :func:`post_idle_fleet_root_alert` (#4039),
    not a replacement for it: that function writes a `drive_escalations`
    row and trusts the async `coord.notifier` tick to eventually page on
    it — fine for a FRESH escalation, but that tick's own dedupe never
    re-fires the SAME subject/condition twice, so a root already covered
    (even by a stale, long-delivered escalation) stays silent forever
    under that path. This function instead tracks its OWN delivery record
    under the synthetic ``(stalled-root:<repo>)`` key (never colliding
    with the root's real ``(repo, issue)`` slot or `idle-fleet-root`'s own
    synthetic key) and calls the transport directly, so its schedule is
    never at the mercy of a different stage's escalation or that
    pipeline's one-shot-forever rule.

    *notifier*, when given, replaces the real ntfy send — ``(title, body)
    -> delivered?`` — the seam the #4264 acceptance tests drive with a
    fake. Defaults to :func:`_default_stalled_root_notifier`.

    Returns ``True`` only once a push was both sent AND confirmed
    delivered by *notifier*; an unparseable key, a push that is not yet
    due, or a failed send all return ``False``. Never raises.
    """
    from coord import board_doctor_policy, state  # noqa: PLC0415
    from coord.drive_queue import parse_key  # noqa: PLC0415

    parsed = parse_key(row.key)
    if parsed is None:
        return False
    repo_name, issue_number = parsed
    moment = now if now is not None else time.time()
    interval = (
        redeliver_interval_hours
        if redeliver_interval_hours is not None
        else board_doctor_policy.STALLED_ROOT_REDELIVER_INTERVAL_HOURS
    )

    guard_repo = f"{STALLED_ROOT_GUARD_REPO_PREFIX}{repo_name})"
    try:
        existing = state.get_drive_escalation(guard_repo, issue_number)
    except Exception:  # noqa: BLE001 — degrade to "never delivered", never crash
        existing = None
    own_last_delivered_at = _parse_delivered_at(existing)
    candidates = [t for t in (own_last_delivered_at, other_delivered_at) if t is not None]
    last_delivered_at = max(candidates) if candidates else None
    if not board_doctor_policy.root_push_due(
        last_delivered_at=last_delivered_at, now=moment, redeliver_interval_hours=interval,
    ):
        return False

    evidence_text = " | ".join(row.evidence) if row.evidence else "(no evidence recorded)"
    remedy = proposed_command.strip()
    title = f"{repo_name}#{issue_number} — stalled root blocking {blocked_dependents} row(s)"
    body = (
        f"cause={row.cause} (confidence={row.confidence}) has blocked "
        f"{blocked_dependents} other row(s) in this repo's drive queue."
        + (f" Fix: {remedy}" if remedy else "")
    )

    send = notifier if notifier is not None else _default_stalled_root_notifier
    try:
        delivered = bool(send(title, body))
    except Exception:  # noqa: BLE001 — an unconfirmed push, not a sweep crash
        delivered = False
    if not delivered:
        return False

    try:
        # Stamp *moment* (the caller's own clock, not `coord.state`'s
        # internal `time.time()` — `_record_drive_escalation_local` always
        # uses real wall-clock time for `created_at`, which would make
        # `root_push_due` incoherent against a test's injected *now*)
        # explicitly into `gate_readings` as the one thing `root_push_due`
        # reads back next time — never `created_at`, which answers a
        # different question (#3413: "how long has this exact reason held
        # unbroken") and is not under this function's control.
        state.record_drive_escalation(
            guard_repo,
            issue_number,
            stage="board-doctor:stalled-root",
            reason=(
                f"stalled root {row.key} blocks {blocked_dependents} row(s) — "
                f"cause={row.cause} (confidence={row.confidence}). "
                f"Evidence: {evidence_text}"
            ),
            gate_readings=(
                f"queue={row.queue} | cause={row.cause} | "
                f"blocked_dependents={blocked_dependents} | "
                f"{_DELIVERED_AT_KEY}={moment!r}"
            ),
            proposed_command=proposed_command,
        )
    except Exception as exc:  # noqa: BLE001 — the push already landed; see below
        # A failed bookkeeping write must not turn a CONFIRMED delivery
        # into a reported failure — the operator's phone already buzzed.
        # It does mean the next sweep may re-push early (no recorded
        # `delivered_at` to compare against), which is the safe direction
        # to fail in for a "guarantee delivery" feature.
        import click  # noqa: PLC0415

        click.echo(
            f"warning: #4264 stalled-root push for {repo_name}#{issue_number} "
            f"delivered but could not record delivery: {exc}",
            err=True,
        )
    return True


# ── #1478: dispatch arm ──────────────────────────────────────────────────────


@dataclass
class StalledDispatchAction:
    """The outcome of :func:`dispatch_stalled_pipeline_action` for one
    :class:`StalledDetection`."""

    kind: str
    """One of:
    - ``"fix_dispatch_attempted"`` — re-ran the review-completion transition
      (:func:`coord.auto_loop.process_review_completion`) for
      ``review_request_changes_no_fix`` (or, #1582, for a
      ``review_done_no_verdict`` whose verdict was just recovered from the
      transcript) and it dispatched a fix worker; see *detail* for what it
      did.
    - ``"review_transition_applied"`` — re-ran
      :func:`coord.auto_loop.process_review_completion` for
      ``review_request_changes_no_fix`` (or a transcript-recovered
      ``review_done_no_verdict``, #1582) and it resolved as ``approved``,
      ``approved_with_nits`` (the #476 advisory-only gate), or
      ``terminal_skip`` — no fix worker was dispatched, but the call still
      mutated *board* in place (``review.review_verdict``,
      ``work.review_state = "done"``, a merge-queue ``refresh_entry_assignment``)
      per that function's own "the caller is responsible for persisting the
      board after this returns" contract. Must be persisted exactly like a
      real dispatch even though no agent was launched.
    - ``"review_verdict_recovered"`` — ``review_done_no_verdict``: a verdict
      was recovered from the reviewing session's own transcript (#617's
      ``_review_findings_from_transcript``, the same recovery
      ``coord diagnose --stage review`` runs) and durably persisted, but
      ``process_review_completion`` made no further board mutation from it
      (e.g. ``pipeline.auto_loop`` is off). See *detail* for the recovered
      verdict.
    - ``"review_reset_redispatched"`` — ``review_done_no_verdict``: nothing
      was recoverable from the transcript, so the review stage was reset
      (the review rows deleted, ``work.review_state`` cleared — #1180's
      ``_reset_review_stage``, branch/commits always kept) and a fresh
      review dispatched for the same work.
    - ``"review_dispatched"``       — a review was dispatched for
      ``done_no_review``.
    - ``"enqueued"``                — the work was enqueued for merge for
      ``approved_not_queued`` (including when a *different* row's
      ``enqueue_approved_work`` call already enqueued this one earlier in
      the same sweep tick — see the queue-membership check below).
    - ``"conflict_fix_dispatched"`` — a conflict-fix worker was dispatched
      for ``merge_conflict_unresolved``, or (#3349) a stale-rebase-only
      conflict-fix worker was dispatched for ``merge_gate_checks_stale``.
    - ``"mechanical_rebase_updated"`` (#4511) — ``merge_gate_checks_stale``:
      :func:`coord.merge_queue.attempt_mechanical_checks_stale_rebase`
      asked GitHub itself to rebase/merge the branch onto its current base
      and it succeeded (content-identical or not — either way no worker was
      needed); see *detail* for which. No board mutation of its own, but
      listed here (not ``no_action``) so the GitHub comment reports what
      actually happened instead of "nothing was dispatched".
    - ``"no_action"``               — the reused dispatcher declined (no
      capable machine, already in flight, gate not actually satisfied,
      entry vanished from the board/queue between detection and dispatch).
    - ``"skipped_live_session"``    — a running/pending assignment already
      exists for this (repo, issue); never act underneath a live session
      (#602).
    - ``"skipped_human_required"``  — the conflict-fix retry cap was already
      hit; surfacing to a human, not auto-retrying.
    - ``"skipped_debounced"`` (#3536) — ``merge_gate_checks_stale`` on an
      entry whose PRIOR stale-rebase dispatch (any outcome, including a
      successful one — see :func:`stale_rebase_debounced`) finished less
      than :data:`STALE_REBASE_DEBOUNCE_SECONDS` ago. The base is moving
      fast enough that rebasing again immediately would likely just restart
      CI a second time before this one even reports; waiting for the next
      tick lets it settle instead.
    - ``"skipped_fix_round_ceiling_blocked"`` (#3454) — ``merge_conflict_
      unresolved`` or ``merge_gate_checks_stale`` on a (repo, issue) whose
      drive-queue row already gave up on the #2972 fix-round ceiling (see
      :func:`coord.drive_queue.is_fix_round_ceiling_blocked`) — a block
      means stop, so this sweep leaves it parked exactly like ``coord.
      commands.drive_queue``'s stale-rebase auto-revalidation already does,
      rather than handing it a third independent path to a fresh
      conflict-fix leg (quadraui#1077).
    - ``"skipped_sealed_conflict"`` (#2537, narrowed by #2555) —
      ``merge_conflict_unresolved`` on a
      :data:`coord.models.SEALED_PATH_AUTHOR_TYPES` row whose conflict was
      confirmed (:func:`_conflict_confined_to_sealed_paths`) to be confined
      to the repo's sealed acceptance-oracle paths AND (#2555:
      :func:`coord.conflict_fix.sealed_conflict_could_touch_manifest`) NO
      file in that (whole-branch-diff) list is even a milestone
      ``manifest.yml`` — i.e. a manifest.yml conflict is provably
      impossible, so the sealed-aware conflict-fix branch is guaranteed to
      have nothing to resolve. Whenever a manifest.yml DOES appear in that
      list — whether alone or alongside other sealed files the branch also
      authored, the realistic common shape — this no longer skips here: it
      falls through to :func:`coord.conflict_fix.dispatch_conflict_fix`,
      whose sealed-author branch (#2555) attempts it and lets the worker's
      own additive-only restriction do the precise, per-file filtering at
      rebase time.
    - ``"disabled"``                — ``pipeline.auto_dispatch_stalled`` is
      off; detection/narration still happened, dispatch did not.
    """
    detail: str = ""


# Action kinds that represent a REAL dispatch OR a board mutation that must
# be persisted (mutate the board / merge queue / fire an agent request) —
# used to decide (a) whether the board needs writing back, (b) which GitHub
# comment to post, and (c) whether the audit row is business-tier (a real
# transition) or operational-tier (a no-op/skip, informational only).
#
# ``review_transition_applied`` belongs here even though it does not launch
# an agent: an approved/approved-with-nits/terminal-skip resolution from
# ``process_review_completion`` still flips ``work.review_state``/
# ``review.review_verdict`` in place, and losing that mutation while the
# one-shot ledger marks the row notified anyway is exactly the #1478 review
# bug this set exists to prevent.
_STALLED_DISPATCH_KINDS = frozenset({
    "fix_dispatch_attempted", "review_transition_applied", "review_dispatched",
    "enqueued", "conflict_fix_dispatched",
    # #1582
    "review_verdict_recovered", "review_reset_redispatched",
    # #4511
    "mechanical_rebase_updated",
})

# process_review_completion (and the _dispatch_fix_for_review it may call)
# kinds that mutate `board` in place per its own documented contract, even
# when they don't dispatch a fix worker. `disabled`/`no_findings` return
# before any mutation; `no_work_found`/`max_iterations` return without
# touching `board` (only a GitHub notice for the latter). `finisher_dispatched`
# (#3835 Trigger A) propagates the review verdict and starts a new assignment
# exactly like `fix_dispatched` does — must stay in sync with
# `coord.auto_loop.PERSIST_ACTION_KINDS`, which is the analogous registry for
# `coord fix`'s own `write_board` decision. `superseded_by_approval` (#4002)
# mutates the review row's own `review_verdict` (request-changes, recorded
# non-blocking) without dispatching anything — same "mutates but doesn't
# dispatch" shape as `terminal_skip`. `rework_refused` (#4134) is the same
# shape again: `may_dispatch_rework`'s refusal is reached only after
# `propagate_review_verdict` already wrote `review.review_verdict`/
# `work.review_state` onto the board.
_MUTATING_REVIEW_COMPLETION_KINDS = frozenset({
    "fix_dispatched", "approved", "approved_with_nits", "terminal_skip",
    "finisher_dispatched", "superseded_by_approval", "rework_refused",
})


def _stalled_row_has_live_session(board: "Board", work: "Assignment") -> bool:
    """#602 guardrail: true when a running/pending assignment already exists
    for *work*'s (repo, issue) — e.g. an interactive ``--fix-of``/
    ``--review-of``/``--merge-of`` session a human is actively driving.
    :func:`dispatch_stalled_pipeline_action` must never act underneath one:
    racing an auto-dispatch against a live session can duplicate or clobber
    it. Broader than :func:`coord.claim.has_active_work_followup` (which
    only checks ``work``/``conflict-fix``) — any live assignment type
    (review, smoke, chat, ...) for the same issue counts here.
    """
    for a in board.active:
        if a.status not in ("running", "pending"):
            continue
        if a.repo_name == work.repo_name and a.issue_number == work.issue_number:
            return True
    return False


def _fix_round_ceiling_blocked_for_work(work: "Assignment") -> bool:
    """#3454 review: true when *work*'s (repo, issue) has a drive-queue row
    that has already given up on the #2972 fix-round ceiling.

    This module's ``merge_conflict_unresolved`` and ``merge_gate_checks_
    stale`` arms are a THIRD, independent caller of :func:`coord.
    conflict_fix.dispatch_conflict_fix` — the review found them unfiltered
    while ``coord.commands.drive_queue``'s stale-rebase auto-revalidation
    (the second caller) already skipped a ceiling-blocked candidate,
    letting quadraui#1077's "giving up" block get a brand-new conflict-fix
    leg anyway via THIS path 6h07m later. Both callers now ask the exact
    same question — :func:`coord.drive_queue.is_fix_round_ceiling_blocked`
    — rather than each re-deriving it (#2096's "one question, one answer").

    A drive-queue row is optional infrastructure (an issue can be worked
    with no ``coord drive-queue add`` at all), so "no row for this (repo,
    issue)" reads as "nothing to block on" — ``False`` — same as it always
    implicitly has for every OTHER stalled-pipeline reason.

    #3756 widened the lookup itself (not just the predicate) into
    :func:`coord.drive_queue.fix_round_ceiling_blocked_for_issue` so
    ``coord.auto_loop``'s review→fix dispatcher — a FOURTH caller this
    module's two arms didn't cover — asks the exact same question. This
    wrapper stays for its own call sites' docstring context.
    """
    from coord.drive_queue import fix_round_ceiling_blocked_for_issue  # noqa: PLC0415

    return fix_round_ceiling_blocked_for_issue(work.repo_name, work.issue_number)


def _drive_terminally_exited_for_work(work: "Assignment") -> bool:
    """#3308: true when *work*'s (repo, issue) has a drive-queue row that has
    already exited for good — :data:`coord.drive_queue.STUCK_QUEUE_STATES`
    (``blocked``/``failed``), the same "is this row stuck" question
    :func:`coord.drive_queue.add_preflight_notice` and :mod:`coord.reports`
    already ask rather than re-deriving it (#2096's "one question, one
    answer").

    ``blocked`` covers every terminal cause ``_reconcile_running`` can write
    for a drive-queue row: the permanent give-ups already marked with a
    :data:`coord.drive_queue._PERMANENT_BLOCK_MARKERS` token
    (``refused``/``dead_end``/the #2972 fix-round ceiling) AND the plain
    ``N/N attempts — giving up`` ``exhausted`` outcome that carries no
    marker at all — vimcode#883, this issue's own reference case, exhausted
    a ``checks_stale`` merge block that way. All of them share the same
    consequence for THIS caller: nothing is going to relaunch the row on
    its own. #2230's blocked-resume sweep only resumes a `blocked` entry on
    POSITIVE evidence its own merge gate now reads clear, and a
    ``merge_conflict_unresolved`` CONFLICT can never supply that evidence —
    so distinguishing which specific `blocked` reason this is would add
    complexity with no different answer for this call site.

    Same "no row for this (repo, issue) reads as nothing to act on" default
    as :func:`_fix_round_ceiling_blocked_for_work` above — an issue can be
    driven with no ``coord drive-queue add`` at all, and a live/waiting row
    (still owned by a real or soon-to-relaunch drive) correctly reads
    ``False`` here too.
    """
    from coord.drive_queue import QueueEntry, STUCK_QUEUE_STATES  # noqa: PLC0415
    from coord.state import get_drive_queue_entry  # noqa: PLC0415

    row = get_drive_queue_entry(work.repo_name, work.issue_number)
    if row is None:
        return False
    dq_entry = QueueEntry.from_row(row)
    return dq_entry.state in STUCK_QUEUE_STATES


def _conflict_confined_to_sealed_paths(
    entry: "QueuedMerge", config: Config,
) -> list[str] | None:
    """#2537: best-effort check for whether *entry*'s merge conflict can
    ONLY be within the repo's sealed acceptance-oracle paths
    (:meth:`coord.config.AcceptanceConfig.sealed_paths`).

    Returns the entry branch's changed-file list when every file it touches
    (the three-dot compare of *entry.target_branch*...*entry.branch*, via
    :func:`coord.github_ops.get_compare_files` — the SAME GitHub-API-only,
    no-local-checkout seam #1720's dispatch-time overlap fence already uses)
    falls under a sealed path. GitHub's conflicting-file set is necessarily
    a SUBSET of this branch's own changed files — a file can only conflict
    if *this* branch touches it too — so confining the WHOLE branch diff to
    sealed paths is sufficient to guarantee the conflict is, without needing
    a local checkout or a `git merge-tree` call.

    Returns ``None`` — "can't confirm confinement, don't skip the ordinary
    dispatch" — when: the repo has no acceptance driver configured (nothing
    is sealed); the compare API call fails or reports no files; or anything
    is touched outside every sealed path. This is a pure availability
    signal, never a hard "not confined" claim — a caller that gets ``None``
    falls back to :func:`coord.conflict_fix.dispatch_conflict_fix` exactly
    as before, which is always safe: a genuinely sealed-confined conflict
    just makes that dispatch a no-op (the conflict-fix worker self-restricts
    per CLAUDE.md's own sealed-path rule), so the only cost of a missed
    detection here is one wasted worker session, never an incorrect action.
    """
    sealed = config.acceptance.sealed_paths(entry.repo_name)
    if not sealed:
        return None
    from coord import github_ops  # noqa: PLC0415
    from coord.review import _path_is_sealed  # noqa: PLC0415

    files = github_ops.get_compare_files(
        entry.repo_github, entry.target_branch, entry.branch,
    )
    if not files:
        return None
    if all(any(_path_is_sealed(f, s) for s in sealed) for f in files):
        return files
    return None


# #3536: minimum quiet window after a stale-rebase conflict-fix for a given
# merge-queue entry before another one is dispatched for the SAME entry. See
# `stale_rebase_debounced` for why this exists on top of `has_prior_conflict_
# fix`'s own retry cap.
STALE_REBASE_DEBOUNCE_SECONDS = 300.0


def _recent_stale_rebase_dispatch_at(
    board: "Board", merge_entry_id: str | None,
) -> float | None:
    """The most recent ``dispatched_at`` of a stale-rebase conflict-fix
    (title-prefixed :data:`coord.conflict_fix.STALE_REBASE_FIX_TITLE_PREFIX`)
    already attempted against *merge_entry_id*, across EVERY outcome —
    including the ones :func:`coord.conflict_fix.has_prior_conflict_fix`
    itself already lets a fresh dispatch through for (a successful rebase;
    a cancelled no-op). This is not a retry-cap check: it only answers "how
    recently did this entry's base last move enough to trigger one", so it
    has to see every PRIOR attempt `has_prior_conflict_fix` would let a new
    one past, not only the ones that would block it outright.

    Also counts a recorded mechanical branch update for the entry
    (:func:`coord.merge_queue.last_mechanical_rebase_attempt_at`).

    ``None`` when *merge_entry_id* is ``None`` or no such attempt exists.
    """
    from coord.conflict_fix import STALE_REBASE_FIX_TITLE_PREFIX  # noqa: PLC0415

    if merge_entry_id is None:
        return None
    latest: float | None = None
    for a in list(board.active) + list(board.completed):
        if a.type != "conflict-fix":
            continue
        if a.review_of_assignment_id != merge_entry_id:
            continue
        if not (a.issue_title or "").startswith(STALE_REBASE_FIX_TITLE_PREFIX):
            continue
        if a.dispatched_at is None:
            continue
        if latest is None or a.dispatched_at > latest:
            latest = a.dispatched_at
    # A mechanical branch update leaves no board row; its own attempt
    # ledger supplies the timestamp instead, so it starts the same window.
    from coord.merge_queue import last_mechanical_rebase_attempt_at  # noqa: PLC0415

    mechanical = last_mechanical_rebase_attempt_at(merge_entry_id)
    if mechanical is not None and (latest is None or mechanical > latest):
        latest = mechanical
    return latest


def stale_rebase_debounced(
    board: "Board",
    merge_entry_id: str | None,
    *,
    now: float,
    debounce_seconds: float = STALE_REBASE_DEBOUNCE_SECONDS,
) -> str | None:
    """Reason text when a fresh stale-rebase dispatch for *merge_entry_id*
    should be held back (#3536) — ``None`` means go ahead.

    #784/#2475's ``has_prior_conflict_fix`` deliberately lets a FRESH
    stale-rebase dispatch through the instant the previous one finishes
    successfully — a new base move is a genuinely new situation, not a
    retry of the old one. Under RAPID base movement (several approved
    siblings merging into the same target branch in quick succession — the
    2026-10-02 #3532/#3386 incident this issue describes) that carve-out
    becomes exactly the thrash the issue warns about: a worker that was
    about to merge gets rebased again, restarting its CI and spending a
    fresh batch of `gh` calls, every time ANOTHER sibling lands underneath
    it — sometimes several times in the same hour.

    This adds one more gate, checked AFTER ``has_prior_conflict_fix`` has
    already cleared: if a stale-rebase conflict-fix for this SAME entry was
    dispatched within *debounce_seconds*, hold off instead of dispatching a
    second one immediately. The entry's own stale-CI reason stays on the
    board — nothing here resolves it — so a human or the very next tick
    still sees it; this only buys the base time to settle before spending
    another rebase-and-restart-CI cycle on it, which is also kinder to
    whichever sibling is mid-merge: it gets a chance to land before this
    entry's rebase target moves out from under it yet again.
    """
    last = _recent_stale_rebase_dispatch_at(board, merge_entry_id)
    if last is None:
        return None
    elapsed = now - last
    if elapsed >= debounce_seconds:
        return None
    return (
        f"stale-rebase conflict-fix debounced (#3536): the last one for "
        f"this entry was dispatched {elapsed:.0f}s ago, inside the "
        f"{debounce_seconds:.0f}s settle window — the base is moving fast; "
        "waiting for it to settle instead of rebasing again immediately"
    )


def dispatch_stalled_pipeline_action(
    detection: StalledDetection,
    work: "Assignment",
    board: "Board",
    config: Config,
    *,
    terminal_cache: dict | None = None,
    now: float | None = None,
) -> StalledDispatchAction:
    """#1478: act on a #1441 stalled-pipeline detection instead of only
    narrating it.

    Gated by ``config.pipeline.auto_dispatch_stalled`` (default ``False`` —
    detection/narration via :func:`post_stalled_pipeline` is unconditional;
    this is the opt-in action half) — EXCEPT for a ``review_request_changes_
    no_fix`` OR (#2537) ``merge_conflict_unresolved`` stall on a
    :data:`coord.models.SEALED_PATH_AUTHOR_TYPES` row (``test-author``/
    ``mock-author``), which dispatches regardless of the flag: no loop owns
    that row (#2302), so the flag would only leave it stalled forever with
    no alternative dispatcher to race. ``work`` rows under the same reasons
    keep the opt-in gate — ``coord drive`` owns those — UNLESS (#3308) the
    reason is ``merge_conflict_unresolved`` AND the owning drive-queue row
    has already exited for good (:func:`_drive_terminally_exited_for_work`
    — budget-exhausted or dead-end): the "``coord drive`` owns those"
    premise is false the instant the drive itself has terminally stopped,
    and #2230's own blocked-resume sweep cannot recover a genuine conflict
    either, so this is the identical "no loop owns this row, no alternative
    dispatcher to race" shape #2302/#2537 already carved out — just for a
    ``work`` row whose drive has exited rather than a row type ``coord
    drive`` never ran at all.

    Mutates *board* in place exactly like
    the auto-loop / review-dispatch helpers it delegates to — the caller is
    responsible for persisting it.

    Reuses the SAME dispatch machinery the original, on-time transition
    would have used for each reason, rather than re-deriving new logic:

    - ``review_request_changes_no_fix`` → re-locates the ``request-changes``
      review and re-runs :func:`coord.auto_loop.process_review_completion`
      on it — the exact function the auto-loop calls the instant a review
      transitions to done, complete with its iteration cap and terminal
      guard.
    - ``review_done_no_verdict`` (#1582) → :func:`coord.diagnose._recover_review`
      (the exact recovery ``coord diagnose --stage review`` runs: try the
      session transcript first). A recovered verdict is then run through
      :func:`coord.auto_loop.process_review_completion` like a normal
      transition; nothing recoverable falls through to
      :func:`coord.diagnose._reset_review_stage` (the exact reset
      ``coord diagnose --stage review --reset`` runs — keeps the branch,
      wipes the review rows + review_state) followed by a fresh
      :func:`coord.review.dispatch_review` call.
    - ``done_no_review`` → :func:`coord.review.dispatch_review`, the same
      call ``detect_transitions``/``dispatch_pending_reviews`` make on a
      fresh work completion.
    - ``approved_not_queued`` → :func:`coord.merge_queue.enqueue_approved_work`,
      the same bulk gate-checked enqueue the daemon passive tick already
      runs on every interval.
    - ``merge_conflict_unresolved`` → :func:`coord.conflict_fix.dispatch_conflict_fix`,
      the #1474 ``_dispatch_conflict_fixes`` path — UNLESS (#3454) the
      (repo, issue)'s drive-queue row already gave up on the #2972
      fix-round ceiling (:func:`_fix_round_ceiling_blocked_for_work`),
      which returns ``"skipped_fix_round_ceiling_blocked"`` instead, or
      (#2537) *work* is a
      :data:`coord.models.SEALED_PATH_AUTHOR_TYPES` row AND the conflict can
      be confirmed (via :func:`_conflict_confined_to_sealed_paths`, a
      compare-API-only check) to be confined to the repo's sealed
      acceptance-oracle paths AND (#2555:
      :func:`coord.conflict_fix.sealed_conflict_could_touch_manifest`) that
      confined, whole-branch-diff file list contains no manifest.yml at
      all — a manifest.yml conflict is then provably impossible, and a
      conflict-fix worker is REQUIRED by CLAUDE.md's own sealed-path rule to
      self-restrict from editing any OTHER sealed file, so it is guaranteed
      to push nothing; that case returns ``"skipped_sealed_conflict"``
      instead of spending a worker session on a known no-op. When a
      manifest.yml IS present in that list (even alongside other sealed
      files the branch also authored — the realistic common shape), this
      falls through to the ordinary dispatch, whose sealed-author branch
      (#2555) resolves a genuine manifest-only conflict and self-refuses,
      exactly like any other conflict-fix failure, the instant the actual
      conflict reaches beyond that file.
    - ``review_failed_no_verdict`` (#1584) → :func:`coord.review.dispatch_review`
      again, the SAME call as ``done_no_review`` — the failed review left no
      verdict behind, so recovery is identical to "no review was ever
      dispatched": open a fresh one against the still-``done`` work row.
    - ``merge_gate_checks_stale`` (#3349) → :func:`coord.conflict_fix.
      dispatch_conflict_fix` with ``stale_rebase=True`` — the SAME worker
      ``merge_conflict_unresolved`` dispatches, briefed for a PURE,
      content-preserving rebase (no conflict expected) rather than the
      ordinary conflict-resolution briefing. Guarded by the same
      :func:`coord.conflict_fix.has_prior_conflict_fix` retry cap, and
      (#3454) the same fix-round-ceiling park as ``merge_conflict_
      unresolved`` above.

    Never re-entrant across ticks: the caller only reaches this after
    :func:`detect_stalled_pipeline` has already filtered out any row whose
    ``_stalled_notified_key`` is in the ``notified`` ledger, and the caller
    marks that key notified right after this returns (via
    :func:`post_stalled_pipeline` or :func:`post_stalled_pipeline_dispatch`)
    — so a given assignment_id gets exactly one dispatch attempt per stall,
    mirroring the one-shot comment (#1441's own guardrail, reused rather
    than re-derived per #1478's own request).

    *now* (#3536): the shell's ``time.time()``, threaded straight into
    :func:`stale_rebase_debounced` for the ``merge_gate_checks_stale`` arm
    below. ``None`` resolves to a fresh ``time.time()`` read here — the
    production caller never passes it explicitly, same as every other
    ``now``-accepting function in this module; tests pass a fixed value for
    determinism.
    """
    now = now if now is not None else time.time()
    # #2302: `pipeline.auto_dispatch_stalled` exists to bound blast radius on
    # rows another loop already owns (`coord drive`'s request-changes → fix
    # arm for `work` rows, #1692) — a second dispatcher racing that loop
    # would duplicate or clobber its fix. A `request-changes` stall on a
    # SEALED_PATH_AUTHOR_TYPES row (`test-author`/`mock-author`, Gate A/JIT
    # acceptance slices) has no such owner: `coord drive` explicitly `_die()`s
    # on those, and `coord acceptance mock` dispatches Gate A standalone with
    # no drive run over it at all (see #2289). So this one reason+type
    # combination bypasses the flag — every other reason, and `work` rows
    # under this same reason, keep the opt-in gate unchanged.
    #
    # #2537: a `merge_conflict_unresolved` stall on the SAME row types is the
    # identical shape — `coord drive` has no conflict-fix arm for
    # test-author/mock-author rows either (it `_die()`s on them before ever
    # reaching a merge), and the passive tick only re-enqueues, never
    # dispatches a conflict-fix. Without this, the row bounces
    # PENDING → CONFLICT → parked forever with nobody attempting a fix
    # (observed live: coord-portal#132). So this reason joins the bypass for
    # these row types too — every other reason, and `work` rows under either
    # reason, keep the opt-in gate unchanged.
    #
    # #3308: a `merge_conflict_unresolved` stall whose OWNING drive-queue row
    # has already exited for good (vimcode#883: `checks_stale` exhausted its
    # attempt budget, then a #2246 sibling sweep reclassified the parked
    # merge-queue entry as a rebaseable CONFLICT) is the SAME "no loop owns
    # this row" shape as the #2302/#2537 carve-outs above — just reached from
    # a `work` row whose drive genuinely ran, rather than a row type `coord
    # drive` never touches. The "`coord drive` owns those" premise the `work`
    # opt-in gate otherwise relies on is false once that drive has terminally
    # exited: there is no live session left to race, and #2230's own
    # blocked-resume sweep only resumes on evidence the merge gate reads
    # clear, which a genuine conflict can never supply. See
    # `_drive_terminally_exited_for_work`'s docstring for the full case list.
    from coord.models import SEALED_PATH_AUTHOR_TYPES  # noqa: PLC0415

    sealed_author_stall = (
        detection.reason in ("review_request_changes_no_fix", "merge_conflict_unresolved")
        and work.type in SEALED_PATH_AUTHOR_TYPES
    )
    drive_exhausted_conflict = (
        detection.reason == "merge_conflict_unresolved"
        and _drive_terminally_exited_for_work(work)
    )
    if not config.pipeline.auto_dispatch_stalled and not (
        sealed_author_stall or drive_exhausted_conflict
    ):
        return StalledDispatchAction(
            kind="disabled", detail="pipeline.auto_dispatch_stalled is False",
        )

    if _stalled_row_has_live_session(board, work):
        return StalledDispatchAction(
            kind="skipped_live_session",
            detail=(
                f"a running/pending assignment already exists for "
                f"{work.repo_name}#{work.issue_number} — not acting "
                "underneath a live session (#602)"
            ),
        )

    if detection.reason == "review_request_changes_no_fix":
        from coord.auto_loop import process_review_completion  # noqa: PLC0415

        all_assignments = list(board.active) + list(board.completed)
        review = next(
            (
                a for a in all_assignments
                if a.review_of_assignment_id == work.assignment_id and a.type == "review"
            ),
            None,
        )
        if review is None:
            return StalledDispatchAction(
                kind="no_action", detail="review no longer found on board",
            )
        machine_host = next(
            (m.host for m in config.machines if m.name == review.machine_name), None,
        )
        actions = process_review_completion(
            review, board, config,
            machine_host=machine_host, terminal_cache=terminal_cache,
        )
        kind_set = {a.kind for a in actions}
        kinds = ", ".join(a.kind for a in actions) or "no_action"
        details = "; ".join(a.detail for a in actions if a.detail)
        detail_msg = f"process_review_completion → {kinds}" + (f" ({details})" if details else "")
        # #1478 review fix: `process_review_completion` mutates `board` in
        # place for several outcomes besides `fix_dispatched` — an
        # `approved`/`approved_with_nits`/`terminal_skip` resolution still
        # flips `review.review_verdict`/`work.review_state` and refreshes the
        # merge-queue entry (see that function's own "caller is responsible
        # for persisting the board" contract). Classifying those as
        # `no_action` silently dropped the mutation (the sweep's `board_dirty`
        # never got set) while the one-shot ledger still marked the row
        # notified — permanently losing the transition. Any kind in
        # `_MUTATING_REVIEW_COMPLETION_KINDS` must therefore map to a
        # `_STALLED_DISPATCH_KINDS` member so `_sweep_stalled_pipeline`
        # persists it.
        if "fix_dispatched" in kind_set:
            return StalledDispatchAction(kind="fix_dispatch_attempted", detail=detail_msg)
        if kind_set & _MUTATING_REVIEW_COMPLETION_KINDS:
            return StalledDispatchAction(kind="review_transition_applied", detail=detail_msg)
        return StalledDispatchAction(kind="no_action", detail=detail_msg)

    if detection.reason == "review_done_no_verdict":
        # #1582: a review finalised `done` with no verdict ever captured
        # (#812). Reuse the SAME two steps `coord diagnose --stage review
        # [--reset]` runs for this exact shape, rather than re-deriving new
        # recovery/reset logic — `_recover_review`/`_reset_review_stage` are
        # the private functions behind that command for this branch. Called
        # directly (not through the full `diagnose_stage` orchestration),
        # which skips that command's tmux session-state probe and
        # issue-wide phantom-row cleanup — the review here is already
        # terminal, so neither applies, and both would add real
        # subprocess/ssh cost to every notify sweep tick.
        from coord.diagnose import (  # noqa: PLC0415
            DiagnoseResult,
            _recover_review,
            _reset_review_stage,
        )

        all_assignments = list(board.active) + list(board.completed)
        review = next(
            (
                a for a in all_assignments
                if a.review_of_assignment_id == work.assignment_id and a.type == "review"
            ),
            None,
        )
        if review is None:
            return StalledDispatchAction(
                kind="no_action", detail="review no longer found on board",
            )

        diag = DiagnoseResult(
            repo_name=work.repo_name, issue_number=work.issue_number, stage="review",
        )
        # `state="unknown"` is safe: `_recover_review`'s live/dead-session
        # branches are only reached when `latest.status != "done"`, which
        # can't happen here (`detect_stalled_pipeline` only flags this
        # reason for a `status="done"` review).
        _recover_review(board, config, review, "unknown", diag, dry_run=False)

        if diag.recovered:
            # A verdict was recovered from the session transcript and
            # durably persisted (#617's `_review_findings_from_transcript` →
            # `issue_store.post_result`). Run it through the SAME auto-loop
            # chokepoint a live review completion would have used — mirrors
            # `review_request_changes_no_fix` just above — so a recovered
            # `request-changes` still gets its fix worker and a recovered
            # `approve` still advances the pipeline.
            from coord.auto_loop import process_review_completion  # noqa: PLC0415

            machine_host = next(
                (m.host for m in config.machines if m.name == review.machine_name), None,
            )
            actions = process_review_completion(
                review, board, config,
                machine_host=machine_host, terminal_cache=terminal_cache,
            )
            kind_set = {a.kind for a in actions}
            kinds = ", ".join(a.kind for a in actions) or "no_action"
            details = "; ".join(a.detail for a in actions if a.detail)
            detail_msg = (
                "recovered verdict from the session transcript → "
                f"process_review_completion → {kinds}" + (f" ({details})" if details else "")
            )
            if "fix_dispatched" in kind_set:
                return StalledDispatchAction(kind="fix_dispatch_attempted", detail=detail_msg)
            if kind_set & _MUTATING_REVIEW_COMPLETION_KINDS:
                return StalledDispatchAction(kind="review_transition_applied", detail=detail_msg)
            return StalledDispatchAction(kind="review_verdict_recovered", detail=detail_msg)

        if not diag.needs_reset:
            return StalledDispatchAction(
                kind="no_action", detail="; ".join(diag.findings) or "nothing to do",
            )

        # Nothing recoverable — reset the review stage (delete the review
        # rows, clear review_state — #1180's `_reset_review_stage`, KEEPS
        # the branch/commits) and re-dispatch a fresh review.
        reset_res = DiagnoseResult(
            repo_name=work.repo_name, issue_number=work.issue_number, stage="review",
        )
        # #3223: `assignment_id` is the FK target (the WORK row the review
        # points at); `live_assignment` is the row whose SESSION might still
        # be running — here that's always the review leg itself. Passing
        # `review` (not `work`) is what lets `_reset_review_stage` cancel a
        # still-live headless review through the agent BEFORE deleting the
        # only board row `coord stop` could find it by.
        _reset_review_stage(
            config, work.repo_name, work.issue_number, reset_res,
            dry_run=False, assignment_id=work.assignment_id,
            live_assignment=review,
        )
        if not reset_res.reset_performed:
            return StalledDispatchAction(
                kind="no_action",
                detail="reset did not complete: " + "; ".join(reset_res.findings),
            )

        # `_reset_review_stage` writes the canonical DB directly (the same
        # seam `coord diagnose --reset` uses — see commands/status.py's
        # "NOTE: deliberately NO save_board" comment for why) WITHOUT
        # touching `board`. Mirror the same two writes on `board` in place
        # so a later `write_board` upsert of the now-stale `review`/`work`
        # objects doesn't resurrect the just-deleted review row or clobber
        # the just-cleared review_state back to its wedged value.
        board.active[:] = [
            a for a in board.active
            if not (a.type == "review" and a.review_of_assignment_id == work.assignment_id)
        ]
        board.completed[:] = [
            a for a in board.completed
            if not (a.type == "review" and a.review_of_assignment_id == work.assignment_id)
        ]
        work.review_state = "pending"
        work.review_verdict = None
        work.review_posted_at = None

        from coord.review import dispatch_review  # noqa: PLC0415

        new_review = dispatch_review(work, board, config, terminal_cache=terminal_cache)
        if new_review is None:
            return StalledDispatchAction(
                kind="no_action",
                detail=(
                    "review stage reset (no verdict recoverable) but "
                    "re-dispatch declined (no machine / already in flight / gate)"
                ),
            )
        return StalledDispatchAction(
            kind="review_reset_redispatched",
            detail=(
                "no verdict recoverable from transcript — reset the review "
                f"stage and re-dispatched as {new_review.assignment_id} to "
                f"{new_review.machine_name}"
            ),
        )

    if detection.reason == "done_no_review":
        from coord.review import dispatch_review  # noqa: PLC0415

        review = dispatch_review(work, board, config, terminal_cache=terminal_cache)
        if review is None:
            return StalledDispatchAction(
                kind="no_action",
                detail="dispatch_review declined (no machine / already in flight / gate)",
            )
        return StalledDispatchAction(
            kind="review_dispatched",
            detail=f"review {review.assignment_id} dispatched to {review.machine_name}",
        )

    if detection.reason == "review_failed_no_verdict":
        # #1584: the previous review died with no verdict — recovery is
        # identical to `done_no_review` above: `work` itself is still
        # `status="done"` (only the review it spawned failed), so a fresh
        # `dispatch_review` call is a normal, ungated re-dispatch. Reusing
        # the same call (rather than e.g. `coord retry` against the dead
        # review row) also picks up any board state that changed since —
        # same reasoning `done_no_review` already relies on.
        from coord.review import dispatch_review  # noqa: PLC0415

        # Belt-and-braces against the usage-limit kill (#1461/#1584):
        # `detect_stalled_pipeline` already skips those rows at
        # classification, but this function is public and is also reachable
        # with a caller-built detection, or after a race in which the
        # usage-limit `failure_reason` was stamped onto the review row
        # between detection and dispatch. Re-dispatching into an
        # account-wide exhausted budget only produces another corpse, so
        # decline — mirroring `_decide_review`'s WAIT in `coord/drive.py`.
        all_assignments = list(board.active) + list(board.completed)
        dead_review = next(
            (
                a for a in all_assignments
                if a.review_of_assignment_id == work.assignment_id
                and a.type == "review"
                and a.status == "failed"
            ),
            None,
        )
        if dead_review is not None and is_usage_limit_reason(dead_review.failure_reason):
            return StalledDispatchAction(
                kind="no_action",
                detail=(
                    f"review {dead_review.assignment_id} was killed by the "
                    f"usage limit ({dead_review.failure_reason}) — waiting "
                    "for the reset instead of re-dispatching"
                ),
            )

        review = dispatch_review(work, board, config, terminal_cache=terminal_cache)
        if review is None:
            return StalledDispatchAction(
                kind="no_action",
                detail="dispatch_review declined (no machine / already in flight / gate)",
            )
        return StalledDispatchAction(
            kind="review_dispatched",
            detail=f"review {review.assignment_id} dispatched to {review.machine_name}",
        )

    if detection.reason == "approved_not_queued":
        from coord.merge_queue import (  # noqa: PLC0415
            enqueue_approved_work,
            find_live_queue_entry_for_assignment,
            load_queue,
        )

        changed = enqueue_approved_work(config, board)
        if work.assignment_id in changed:
            return StalledDispatchAction(
                kind="enqueued", detail=f"{work.assignment_id} enqueued for merge",
            )
        # #1478 review non-blocking finding: `enqueue_approved_work` bulk-
        # enqueues EVERY eligible row on `board.completed`, not just this one.
        # If an earlier row in the same sweep tick already triggered the
        # enqueue for this assignment, this call's `changed` list comes back
        # without it (nothing new to do) even though it genuinely is queued —
        # checking `changed` alone would misreport a real outcome as
        # `no_action`.
        #
        # #4382: checking queue membership must use the SAME match
        # `enqueue_approved_work` itself keys entries by
        # (`find_live_queue_entry_for_assignment`) — plain `assignment_id`
        # equality misses the branch when `group_branch_candidates`'s own
        # winner-selection (preferring a sibling row that already carries a
        # passed/skipped smoke verdict) picked a DIFFERENT same-branch
        # assignment than `work` (this sweep's own `_pipeline_heads` pick)
        # to key the entry. That is a genuine enqueue, not a decline — a
        # plain id check misreported it as `no_action` (observed live on
        # quadrafiles#83: the "nothing was dispatched... a human should
        # look" comment, even though the branch had just been queued under
        # a sibling's id). Must also be LIVE (PENDING/MERGING/CONFLICT), not
        # merely present: a MERGED/SKIPPED/HUMAN_REQUIRED entry sharing the
        # branch is the terminal record of a DIFFERENT, earlier occupant —
        # `refresh_entry_assignment` deliberately left it untouched, so
        # `enqueue_approved_work` made no change here, and reporting
        # "enqueued" would be the exact unconfirmed-success #2096 forbids.
        repo = config.repo(work.repo_name)
        repo_github = repo.github if repo is not None else None
        if find_live_queue_entry_for_assignment(load_queue(), work, repo_github) is not None:
            return StalledDispatchAction(
                kind="enqueued",
                detail=(
                    f"{work.repo_name}#{work.issue_number} branch {work.branch} "
                    "already enqueued for merge (queued earlier in this sweep "
                    "tick, possibly under a sibling same-branch assignment)"
                ),
            )
        return StalledDispatchAction(
            kind="no_action",
            detail="enqueue_approved_work made no change for this assignment",
        )

    if detection.reason == "merge_conflict_unresolved":
        from coord.conflict_fix import (  # noqa: PLC0415
            describe_conflict_fix_decline,
            dispatch_conflict_fix,
            has_prior_conflict_fix,
            sealed_conflict_could_touch_manifest,
        )
        from coord.merge_queue import load_queue  # noqa: PLC0415
        from coord.network import fetch_status  # noqa: PLC0415

        entry = next(
            (m for m in load_queue() if m.assignment_id == work.assignment_id), None,
        )
        if entry is None:
            return StalledDispatchAction(
                kind="no_action", detail="merge queue entry no longer found",
            )
        # #3454: a #2972 fix-round-ceiling give-up parks the row — no further
        # auto-dispatched conflict-fix for it from ANY caller, this sweep
        # included. See `_fix_round_ceiling_blocked_for_work`'s docstring.
        if _fix_round_ceiling_blocked_for_work(work):
            return StalledDispatchAction(
                kind="skipped_fix_round_ceiling_blocked",
                detail=(
                    "drive-queue row already gave up on the #2972 fix-round "
                    "ceiling (#3454) — parked; needs `coord drive-queue "
                    "remove` + `add`, not another auto-dispatched conflict-fix"
                ),
            )
        if has_prior_conflict_fix(
            board, entry.assignment_id, current_error=entry.error,
        ):
            return StalledDispatchAction(
                kind="skipped_human_required",
                detail="conflict-fix already active or its retry cap was already hit",
            )
        # #2537/#2555: dispatch_conflict_fix used to be guaranteed to no-op on
        # a conflict confined to the repo's sealed acceptance-oracle paths —
        # an ordinary conflict-fix worker is required by CLAUDE.md's own
        # sealed-path rule to self-restrict from editing them (the additive
        # carve-out applied only to test-author/mock-author dispatches, never
        # conflict-fix) — so it pushed nothing and the entry just re-stalled
        # next tick (confirmed live on coord-portal#132/#135). #2555 gave
        # `dispatch_conflict_fix` a sealed-aware branch (keyed off
        # `entry.assignment_type`, the same field checked below) that CAN
        # resolve the one shape that guarantee doesn't hold for: a conflict
        # confined to a milestone's `manifest.yml`. Pre-#2543 that was the
        # file every slice under that milestone additively appended its own
        # block to; #2543 moved that per-issue traffic into
        # `manifest.d/<issue>.yml` fragments instead (a legacy manifest.yml
        # can still carry it too, and always can conflict with itself on a
        # same-issue retry), so `sealed_conflict_could_touch_manifest`
        # (below) checks both shapes via `conflict_fix._is_sealed_manifest_path`.
        #
        # `sealed_files` here is `entry`'s WHOLE branch diff (the three-dot
        # compare), not the actual conflicting subset — GitHub's compare API
        # cannot report "which files conflict", only "which files differ".
        # A real test-author/mock-author slice's own diff almost always ALSO
        # contains the spec/test file(s) it authored alongside its
        # `manifest.yml` edit, so gating on "every file in this superset is
        # a manifest.yml" (`sealed_conflict_is_manifest_only`) rejected the
        # common, textbook-compliant case outright (#2555 review finding).
        # Gate on "a manifest.yml appears somewhere in the superset" instead
        # (`sealed_conflict_could_touch_manifest`) — still a sound negative
        # filter (a file can only conflict if this branch touches it too, so
        # NO manifest.yml anywhere in the diff means a manifest.yml conflict
        # is impossible and dispatch would be a guaranteed no-op) — and let
        # the worker's own additive-only restriction do the PRECISE
        # filtering at rebase time, refusing via `SEALED_SCOPE_STUCK_MARKER`
        # the instant the actual conflict reaches beyond that one file.
        if work.type in SEALED_PATH_AUTHOR_TYPES:
            sealed_files = _conflict_confined_to_sealed_paths(entry, config)
            if sealed_files is not None:
                if not sealed_conflict_could_touch_manifest(sealed_files):
                    return StalledDispatchAction(
                        kind="skipped_sealed_conflict",
                        detail=(
                            "conflict is confined to sealed acceptance paths ("
                            + ", ".join(sealed_files)
                            + ") and none of them is a manifest.yml — the "
                            "sealed conflict-fix branch (#2555) is only "
                            "authorized to resolve a manifest.yml conflict, "
                            "so a worker would push nothing here; needs a "
                            "human"
                        ),
                    )
        # #3353: opt into a live liveness check on machine selection — a
        # machine with no pending/running assignments otherwise reads as
        # idle regardless of whether its agent answers at all.
        # #3353 review (round 3): report the REAL decline reason, read off
        # the pick `dispatch_conflict_fix` already made, instead of the old
        # hardcoded "(no machine / no repo_path)" — the same ambiguity item
        # 4 killed in `coord merge`, still live on this arm. Shared
        # formatter, not a second copy of the branching (#2096).
        pick_out: list = []
        fix = dispatch_conflict_fix(
            entry, board, config, prefer_machine=work.machine_name,
            status_fetcher=fetch_status, machine_pick_out=pick_out,
        )
        if fix is None:
            return StalledDispatchAction(
                kind="no_action",
                detail=(
                    "dispatch_conflict_fix declined: "
                    + describe_conflict_fix_decline(pick_out)
                ),
            )
        return StalledDispatchAction(
            kind="conflict_fix_dispatched",
            detail=f"conflict-fix {fix.assignment_id} dispatched to {fix.machine_name}",
        )

    if detection.reason == "merge_gate_checks_stale":
        from coord.conflict_fix import (  # noqa: PLC0415
            MAX_STALE_REBASE_RACE_ATTEMPTS,
            count_stale_rebase_attempts,
            describe_conflict_fix_decline,
            dispatch_conflict_fix,
            has_prior_conflict_fix,
        )
        from coord.merge_queue import (  # noqa: PLC0415
            MECHANICAL_REBASE_DIVERGED,
            MECHANICAL_REBASE_ERROR,
            MECHANICAL_REBASE_RACE,
            MECHANICAL_REBASE_UPDATED,
            attempt_mechanical_checks_stale_rebase,
            load_queue,
            mechanical_rebase_attempts,
        )
        from coord.network import fetch_status  # noqa: PLC0415

        entry = next(
            (m for m in load_queue() if m.assignment_id == work.assignment_id), None,
        )
        if entry is None:
            return StalledDispatchAction(
                kind="no_action", detail="merge queue entry no longer found",
            )
        # #3454: same park as the `merge_conflict_unresolved` arm above — a
        # #2972 fix-round-ceiling give-up means stop, including the stale-
        # rebase conflict-fix this arm dispatches.
        if _fix_round_ceiling_blocked_for_work(work):
            return StalledDispatchAction(
                kind="skipped_fix_round_ceiling_blocked",
                detail=(
                    "drive-queue row already gave up on the #2972 fix-round "
                    "ceiling (#3454) — parked; needs `coord drive-queue "
                    "remove` + `add`, not another auto-dispatched conflict-fix"
                ),
            )
        if has_prior_conflict_fix(
            board, entry.assignment_id, current_error=entry.error,
        ):
            return StalledDispatchAction(
                kind="skipped_human_required",
                detail="conflict-fix already active or its retry cap was already hit",
            )
        # #3536: a successful rebase does NOT consume `has_prior_conflict_
        # fix`'s cap (#784/#2475 — a fresh base move is a fresh situation),
        # so under rapid base movement that check above clears every single
        # time. Debounce separately: hold off on a SECOND stale-rebase
        # dispatch for this entry while the base is still settling, instead
        # of restarting CI on every move.
        debounce_reason = stale_rebase_debounced(
            board, entry.assignment_id, now=now,
        )
        if debounce_reason is not None:
            return StalledDispatchAction(
                kind="skipped_debounced", detail=debounce_reason,
            )
        # #4511: same cap `coord.commands.drive_queue._run_auto_revalidate_
        # checks_stale` enforces for this identical shape — a mechanical
        # update creates no board assignment, so it is added to
        # `count_stale_rebase_attempts`'s own count via the durable audit
        # trail `mechanical_rebase_attempts` reads instead. Checked here,
        # ahead of BOTH the mechanical attempt below and the worker-dispatch
        # fallback, so this sweep's own cadence cannot keep retrying a row
        # already parked by the dedicated drive-queue tick above.
        total_attempts = count_stale_rebase_attempts(
            board, entry.assignment_id
        ) + mechanical_rebase_attempts(entry.assignment_id)
        if total_attempts >= MAX_STALE_REBASE_RACE_ATTEMPTS:
            return StalledDispatchAction(
                kind="skipped_human_required",
                detail=(
                    f"lost {total_attempts} stale-rebase races (mechanical "
                    "or worker-dispatched) against sibling merges in this "
                    "repo in a row — needs a human to break the cycle"
                ),
            )
        # #4511: try GitHub's own mechanical branch update before falling
        # back to the worker below — see `coord.merge_queue.
        # attempt_mechanical_checks_stale_rebase`'s docstring for why a
        # content-preserving result needs no special handling here to carry
        # the review/Test verdicts forward.
        # #3859: a sibling holding this repo's merge-gate reservation is
        # about to merge and move the base; rebasing under it would only
        # stale this row's fresh CI again. Defer, as the drive-queue tick
        # does.
        from coord.drive_queue import entry_key  # noqa: PLC0415
        from coord.state import get_merge_reservation  # noqa: PLC0415

        try:
            reservation = get_merge_reservation(entry.repo_name)
        except Exception:  # noqa: BLE001 — no local reservation table here
            reservation = None
        if reservation is not None and reservation.get("holder") != entry_key(
            entry.repo_name, entry.issue_number,
        ):
            return StalledDispatchAction(
                kind="no_action",
                detail=(
                    f"deferring to {entry.repo_name}'s merge-gate reservation "
                    f"held by {reservation.get('holder')} (#3859)"
                ),
            )
        mech = attempt_mechanical_checks_stale_rebase(
            entry, github_ops, actor="notify-stalled-pipeline",
        )
        if mech.outcome in (MECHANICAL_REBASE_UPDATED, MECHANICAL_REBASE_DIVERGED):
            return StalledDispatchAction(
                kind="mechanical_rebase_updated",
                detail=(
                    f"GitHub updated the branch mechanically "
                    f"({mech.old_branch_head_sha} -> {mech.new_branch_head_sha}, "
                    f"{mech.outcome}, #4511) — no worker dispatched"
                ),
            )
        if mech.outcome in (MECHANICAL_REBASE_RACE, MECHANICAL_REBASE_ERROR):
            return StalledDispatchAction(
                kind="no_action",
                detail=f"mechanical branch update {mech.outcome} (#4511): {mech.detail}",
            )
        # mech.outcome is MECHANICAL_REBASE_CONFLICT (a real conflict) or
        # MECHANICAL_REBASE_UNAVAILABLE (this `gh_ops`/entry can't attempt
        # it) — fall through to the worker dispatch below, unchanged from
        # before #4511.
        # #3349: `stale_rebase=True` — no content conflict is expected here
        # (unlike `merge_conflict_unresolved`), so the worker gets the
        # narrower briefing that refuses to push anything but a byte-
        # identical (patch-id-verified) rebase, and escalates to a human
        # exactly like any other conflict-fix failure the instant a real
        # conflict or a content change shows up.
        # #3353 review (round 3): same real-reason reporting as the
        # `merge_conflict_unresolved` arm above.
        pick_out: list = []
        fix = dispatch_conflict_fix(
            entry, board, config, prefer_machine=work.machine_name,
            stale_rebase=True, status_fetcher=fetch_status,
            machine_pick_out=pick_out,
        )
        if fix is None:
            return StalledDispatchAction(
                kind="no_action",
                detail=(
                    "dispatch_conflict_fix declined: "
                    + describe_conflict_fix_decline(pick_out)
                ),
            )
        return StalledDispatchAction(
            kind="conflict_fix_dispatched",
            detail=(
                f"stale-rebase conflict-fix {fix.assignment_id} dispatched to "
                f"{fix.machine_name}"
            ),
        )

    return StalledDispatchAction(
        kind="no_action", detail=f"no dispatch arm for reason={detection.reason!r}",
    )


def post_stalled_pipeline_dispatch(
    detection: StalledDetection, action: StalledDispatchAction, config: Config,
) -> None:
    """Post the #1478 auto-dispatch outcome comment and mark notified.

    Posted INSTEAD OF :func:`post_stalled_pipeline` when
    :func:`dispatch_stalled_pipeline_action` actually dispatched something
    for this row (see that function's *kind* values) — the two write to the
    same GitHub thread, so posting both would leave a directly
    contradictory "nothing was dispatched automatically" comment sitting
    right above this one.
    """
    repo = config.repo(detection.repo_name)
    repo_github = repo.github if repo is not None else None
    if not repo_github:
        return
    body = format_stalled_pipeline_dispatch(
        assignment_id=detection.assignment_id,
        repo_name=detection.repo_name,
        issue_number=detection.issue_number,
        reason=detection.reason,
        action_kind=action.kind,
        action_detail=action.detail,
    )
    github_ops.post_issue_comment(repo_github, detection.issue_number, body)
    mark_notified(_stalled_notified_key(detection.assignment_id), EVENT_STALLED)


def _agent_status(host: str, port: int = AGENT_PORT, timeout: float = 5.0) -> dict | None:
    try:
        resp = httpx.get(
            f"http://{host}:{port}/status", timeout=_agent_timeout(timeout)
        )
        resp.raise_for_status()
        return resp.json()
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        log.debug("agent %s:%s unreachable for /status: %s", host, port, exc)
        return None
    except (httpx.HTTPError, httpx.TimeoutException):
        return None


def detect_transitions(config: Config) -> list[tuple[Transition, dict, dict]]:
    """Return (transition, dispatch_record, agent_assignment) for each
    assignment whose terminal state has not yet been notified.

    Splitting detection from posting makes the loop testable without
    mocking GitHub.
    """
    dispatched = load_dispatched()
    if not dispatched:
        return []
    notified = load_notified()
    by_id = {r["assignment_id"]: r for r in dispatched}

    # Collect machine hostnames we care about
    machines_by_name = {m.name: m for m in config.machines}
    needed = {r["machine_name"] for r in dispatched if r["assignment_id"] not in notified}

    transitions: list[tuple[Transition, dict, dict]] = []
    for machine_name in needed:
        machine = machines_by_name.get(machine_name)
        if machine is None:
            continue
        status = _agent_status(machine.host)
        if status is None:
            continue
        for entry in status.get("completed", []):
            aid = entry.get("id")
            record = by_id.get(aid)
            if record is None or aid in notified:
                continue
            entry_status = entry.get("status")
            # Cancelled-on-agent for an assignment the DB already marks done
            # is cleanup noise (e.g. operator ran POST /cancel to unstick a
            # hung reap). Don't post a false failure for it.
            db_status = (record.get("status") or "").lower()
            if entry_status == "cancelled" and db_status == "done":
                continue
            if entry_status == "done":
                event = EVENT_COMPLETION
            elif entry_status in ("failed", "cancelled"):
                event = EVENT_FAILURE
            elif entry_status == "advisory":
                # #448: advisory (0-commit clean exit) — post a distinctive
                # GitHub comment so operators who rely on GitHub (not just
                # coord status) know the worker finished with no code change
                # and that human review is needed.
                event = EVENT_ADVISORY
            elif entry_status == "refused_policy":
                # #2234: the worker exited cleanly, pushed 0 commits, and its
                # own final message cited a standing repo-rule prohibition
                # (`coord.agent.REFUSED_POLICY`). Modeled on the ADVISORY arm
                # above — same "post so GitHub-only readers see it" reasoning
                # — but a distinct event so the comment doesn't ask for human
                # review of an undecided outcome; the worker already found
                # the answer.
                event = EVENT_REFUSED_POLICY
            elif entry_status == "refused_premise":
                # #3164: sibling of the refused_policy arm above — the
                # worker exited cleanly, pushed 0 commits, and its own final
                # message reported an investigated, refuted issue premise
                # (`coord.agent.REFUSED_PREMISE`) rather than a repo-rule
                # citation. Same "post so GitHub-only readers see it"
                # reasoning, distinct event so the comment prints the
                # re-scope/close remedy rather than the title-retarget one.
                event = EVENT_REFUSED_PREMISE
            elif entry_status == "needs_decomposition":
                # #3931: a THIRD sibling of the refused_policy/refused_premise
                # arms above — the worker exited cleanly, pushed 0 commits,
                # and concluded the issue itself needs epic decomposition
                # (`coord.agent.NEEDS_DECOMPOSITION`). Without this arm the
                # event fell into the catch-all `else` below, which drops
                # everything else — exactly the "no comment at all"
                # regression #2234's review caught, replayed for this
                # status: the worker's proposed split never reached the
                # issue, no `mark_notified`, no completion-summary capture.
                event = EVENT_NEEDS_DECOMPOSITION
            else:
                continue
            transitions.append(
                (
                    Transition(
                        assignment_id=aid,
                        machine_name=record["machine_name"],
                        repo_name=record["repo_name"],
                        issue_number=record["issue_number"],
                        event=event,
                        exit_code=entry.get("exit_code"),
                    ),
                    record,
                    entry,
                )
            )
    return transitions


def detect_stuck(config: Config) -> list[tuple[StuckDetection, dict]]:
    """Scan active worker logs for STUCK signals.

    Returns (StuckDetection, dispatch_record) for each stuck worker that
    hasn't already been notified as stuck.
    """
    dispatched = load_dispatched()
    if not dispatched:
        return []
    notified = load_notified()
    by_id = {r["assignment_id"]: r for r in dispatched}

    machines_by_name = {m.name: m for m in config.machines}

    # Only look at assignments that haven't been notified at all (still active)
    # and haven't already been notified as stuck.
    active_records = [
        r for r in dispatched
        if r["assignment_id"] not in notified
        and _stuck_notified_key(r["assignment_id"]) not in notified
    ]
    if not active_records:
        return []

    # Group by machine
    by_machine: dict[str, list[dict]] = {}
    for r in active_records:
        by_machine.setdefault(r["machine_name"], []).append(r)

    results: list[tuple[StuckDetection, dict]] = []
    for machine_name, records in by_machine.items():
        machine = machines_by_name.get(machine_name)
        if machine is None:
            continue
        status = _agent_status(machine.host)
        if status is None:
            continue

        # Build lookup of active entries by id
        active_by_id: dict[str, dict] = {}
        for entry in status.get("active", []):
            eid = entry.get("id")
            if eid:
                active_by_id[eid] = entry

        for record in records:
            aid = record["assignment_id"]
            entry = active_by_id.get(aid)
            if entry is None:
                continue

            stuck_message: str | None = None
            log_path: str | None = None

            # Check progress data from agent status
            progress = entry.get("progress")
            if progress and progress.get("stuck"):
                stuck_message = progress["stuck"]
                log_path = entry.get("log_path")

            # Also try parsing the log file directly
            entry_log = entry.get("log_path")
            if entry_log and not stuck_message:
                try:
                    # #1710: thread the dispatch record's resolved provider
                    # name through so a non-claude worker's log parses via
                    # its own provider rather than always assuming claude.
                    parsed = parse_progress(
                        entry_log, provider_name=record.get("provider_name"),
                    )
                    if parsed.stuck:
                        stuck_message = parsed.stuck
                        log_path = entry_log
                except Exception:  # noqa: BLE001
                    pass

            if stuck_message:
                results.append(
                    (
                        StuckDetection(
                            assignment_id=aid,
                            machine_name=record["machine_name"],
                            repo_name=record["repo_name"],
                            issue_number=record["issue_number"],
                            stuck_message=stuck_message,
                            log_path=log_path,
                        ),
                        record,
                    )
                )

    return results


def post_stuck(detection: StuckDetection, record: dict) -> None:
    """Post a stuck comment to GitHub and mark notified."""
    body = format_stuck(
        assignment_id=detection.assignment_id,
        machine_name=detection.machine_name,
        repo_name=detection.repo_name,
        issue_number=detection.issue_number,
        stuck_message=detection.stuck_message,
    )
    github_ops.post_issue_comment(
        record["repo_github"], detection.issue_number, body
    )
    mark_notified(_stuck_notified_key(detection.assignment_id), EVENT_STUCK)


def _capture_completion_summary(transition: Transition, entry: dict) -> None:
    """#874: parse the worker's ### Summary block and persist it on the row.

    Tries the local log first, then falls back to the agent's /logs/<id>
    endpoint for remote-agent assignments.  Silent on failure — a worker
    that emits no summary leaves the field NULL without error.
    """
    from coord.progress import (  # noqa: PLC0415
        parse_completion_summary_from_agent,
        parse_completion_summary_from_log,
    )
    from coord.state import update_assignment_completion_summary  # noqa: PLC0415

    prose: str | None = None
    log_path = entry.get("log_path")
    if log_path:
        try:
            prose = parse_completion_summary_from_log(Path(log_path))
        except Exception as exc:  # noqa: BLE001
            log.debug(
                "_capture_completion_summary: failed to parse local log for %s: %s",
                transition.assignment_id, exc,
            )

    if prose is None:
        # Local log unavailable (remote-agent assignment) — fetch via the
        # agent's /logs/<id> endpoint.  Same fallback used by smoke tests.
        host = _agent_host(transition.machine_name)
        if host:
            try:
                prose = parse_completion_summary_from_agent(host, transition.assignment_id)
            except Exception as exc:  # noqa: BLE001
                log.debug(
                    "_capture_completion_summary: failed to fetch from agent %s for %s: %s",
                    host, transition.assignment_id, exc,
                )

    if prose is None:
        # No ### Summary block anywhere — leave completion_summary NULL.
        return
    try:
        update_assignment_completion_summary(transition.assignment_id, prose)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "_capture_completion_summary: failed to persist summary for %s: %s",
            transition.assignment_id, exc,
        )


# #3676: the final message sits at the very end of a worker log; this much
# tail always covers a `result` event plus the last assistant turn.
_UPSTREAM_GAP_LOG_TAIL_BYTES = 262_144


def _worker_log_text(transition: Transition, entry: dict) -> str:
    """The tail of a worker's log — local file first, else the agent's
    ``/logs/<id>`` endpoint via the shared :func:`_fetch_raw_log_text_by_id`
    primitive (same fallback order, same ``AGENT_PORT``, as the other
    ``_capture_*`` helpers). "" when neither is reachable.

    The seek-based tail-read below only applies to the local-file branch,
    where it avoids loading a huge log fully into memory; the remote-fetch
    branch is delegated to the shared primitive rather than reimplemented
    here.
    """
    log_path = entry.get("log_path")
    if log_path:
        p = Path(log_path)
        try:
            if p.exists():
                with open(p, encoding="utf-8", errors="replace") as f:
                    size = p.stat().st_size
                    if size > _UPSTREAM_GAP_LOG_TAIL_BYTES:
                        f.seek(size - _UPSTREAM_GAP_LOG_TAIL_BYTES)
                        f.readline()  # skip the partial first line
                    return f.read()
        except OSError as exc:
            log.debug("_worker_log_text: local read failed for %s: %s",
                      transition.assignment_id, exc)
    host = _agent_host(transition.machine_name)
    text = _fetch_raw_log_text_by_id(transition.assignment_id, None, host)
    return text or ""


def _capture_upstream_gaps(transition: Transition, entry: dict, record: dict) -> None:
    """#3676: act on ``BLOCKED_ON_UPSTREAM`` markers in a work-like leg's
    final message — see :mod:`coord.upstream_gaps`. Every terminal event
    counts (a leg blocked upstream often ends with zero commits, i.e. an
    advisory rather than a completion). Silent on failure."""
    from coord.models import WORK_LIKE_TYPES  # noqa: PLC0415
    from coord.upstream_gaps import (  # noqa: PLC0415
        UPSTREAM_GAP_MARKER,
        final_message_from_log_text,
        process_upstream_gaps,
    )

    if (record.get("type") or "work") not in WORK_LIKE_TYPES or not transition.issue_number:
        return
    try:
        text = _worker_log_text(transition, entry)
        if UPSTREAM_GAP_MARKER not in text:
            return
        final_message = final_message_from_log_text(text)
        if UPSTREAM_GAP_MARKER not in final_message:
            return
        from coord.config import load as _load_config  # noqa: PLC0415

        process_upstream_gaps(
            final_message,
            config=_load_config(),
            repo_name=transition.repo_name,
            issue_number=transition.issue_number,
            assignment_id=transition.assignment_id,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "_capture_upstream_gaps: failed for %s: %s", transition.assignment_id, exc,
        )


def _capture_needs_decomposition_split(
    transition: Transition, entry: dict, record: dict
) -> None:
    """File the split a ``needs-decomposition`` work leg proposed in the
    machine-readable size-triage block — see
    :func:`coord.decomposition_chat.auto_split_needs_decomposition`.

    Reads the worker's final message from the row's
    ``needs_decomposition_reason`` first, falling back to the final message
    in the worker log. Best-effort: any failure is logged and the issue
    stays parked for the coordinator, the same as a prose-only proposal.

    **Atomically claimed per assignment (#4077):** a duplicate transition
    for the SAME assignment — observed as the same ``needs_decomposition``
    event comment posted twice a few seconds apart, by two overlapping
    coordinator passes — calls this twice with an identical *text*. Both
    calls can read the original issue as still open (neither attempt has
    closed it yet), so a read-before-write check inside the filer alone
    cannot tell them apart. Before ever calling
    :func:`coord.decomposition_chat.auto_split_needs_decomposition`, this
    takes :func:`coord.state.claim_needs_decomposition_split` — a DB-level
    conditional insert, atomic even across two separate processes/
    machines, exactly like :func:`coord.state.claim_review_post` closes the
    identical shape for posting a review's findings. The loser skips
    filing entirely; the winner records the epic it files
    (:func:`coord.state.record_needs_decomposition_split_epic`) so a later
    loser call can log which epic already exists, or releases the claim
    (:func:`coord.state.release_needs_decomposition_split_claim`) when it
    filed nothing, so a legitimate retry (a transient failure, or a
    message with no split block) is never permanently stranded.

    **A rejected (not merely unparseable) auto-split attempt is surfaced,
    never silent (#4474):** when ``auto_split_needs_decomposition`` raises
    :class:`~coord.decomposition_chat.SplitVerificationRejected` — a
    complete, structured split proposal that
    :func:`coord.preflight_size.verify_split_proposal` mechanically
    rejected — this logs the reason at WARNING (not the module's usual
    INFO) and calls :func:`_note_auto_split_rejection` to append it to the
    row's park reason and post it to the issue, so an operator reading
    either place sees that an automatic split was tried and why it failed,
    instead of the generic needs-decomposition park message with no trace
    an attempt ever happened.
    """
    from coord.decomposition_chat import (  # noqa: PLC0415
        SIZE_TRIAGE_END_MARKER,
        SplitVerificationRejected,
        auto_split_needs_decomposition,
    )
    from coord.state import (  # noqa: PLC0415
        claim_needs_decomposition_split,
        record_needs_decomposition_split_epic,
        release_needs_decomposition_split_claim,
    )

    if (record.get("type") or "work") != "work" or not transition.issue_number:
        return
    try:
        text = entry.get("needs_decomposition_reason") or ""
        if SIZE_TRIAGE_END_MARKER not in text:
            from coord.upstream_gaps import (  # noqa: PLC0415
                final_message_from_log_text,
            )

            text = final_message_from_log_text(_worker_log_text(transition, entry))
        if SIZE_TRIAGE_END_MARKER not in text:
            return

        claimed, existing_epic = claim_needs_decomposition_split(
            transition.assignment_id
        )
        if not claimed:
            log.info(
                "_capture_needs_decomposition_split: %s already claimed by "
                "another delivery of this same transition (epic #%s) — "
                "not filing a second split",
                transition.assignment_id, existing_epic,
            )
            return

        from coord.config import load as _load_config  # noqa: PLC0415

        cfg = _load_config()
        try:
            epic_number = auto_split_needs_decomposition(
                text,
                config=cfg,
                repo_name=transition.repo_name,
                issue_number=transition.issue_number,
            )
        except SplitVerificationRejected as exc:
            release_needs_decomposition_split_claim(transition.assignment_id)
            log.warning(
                "_capture_needs_decomposition_split: %s#%s auto-split "
                "attempted and rejected: %s",
                transition.repo_name, transition.issue_number, exc.reason,
            )
            _note_auto_split_rejection(transition, cfg, exc.reason)
            return
        except Exception:
            release_needs_decomposition_split_claim(transition.assignment_id)
            raise
        if epic_number is not None:
            record_needs_decomposition_split_epic(
                transition.assignment_id, epic_number
            )
            log.info(
                "_capture_needs_decomposition_split: %s#%s split into epic #%s",
                transition.repo_name, transition.issue_number, epic_number,
            )
        else:
            release_needs_decomposition_split_claim(transition.assignment_id)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "_capture_needs_decomposition_split: failed for %s: %s",
            transition.assignment_id, exc,
        )


def _note_auto_split_rejection(
    transition: Transition, config: Config, reason: str
) -> None:
    """Best-effort surfacing of a rejected (not merely unparseable)
    auto-split attempt (#4474, the quadraui#3721 incident: a worker's
    well-formed three-child split died unlogged-to-the-operator because two
    of its `## Files` entries were template placeholders) — two separate,
    independent best-effort writes, each wrapped so a failure in one never
    blocks the other:

    1. Append ``"auto-split attempted and rejected: <reason>"`` to the
       drive-queue row's ``last_reason`` (:func:`coord.state.
       update_drive_queue_entry`), so ``coord drive-queue status`` shows
       the attempt and why it failed instead of only the generic
       needs-decomposition park message. A no-op when the row has already
       been dequeued or never existed (e.g. a replayed transition after the
       original closed) — there is nothing to annotate.
    2. Post the same reason as a GitHub comment on the original issue, so
       the thread an operator reads carries the attempt too, not just
       whatever `coord drive-queue status` happens to show at the moment
       they look.

    Never raises — a failure here must not turn a handled rejection (the
    claim is already released, the row stays parked for the coordinator)
    into an unhandled one.
    """
    from coord.state import (  # noqa: PLC0415
        get_drive_queue_entry,
        update_drive_queue_entry,
    )

    note = f"auto-split attempted and rejected: {reason}"
    try:
        current = get_drive_queue_entry(transition.repo_name, transition.issue_number)
        if current is not None:
            existing = str(current.get("last_reason") or "")
            combined = f"{existing} — {note}" if existing else note
            update_drive_queue_entry(
                transition.repo_name, transition.issue_number,
                last_reason=combined,
            )
    except Exception as exc:  # noqa: BLE001 — best-effort, see docstring
        log.warning(
            "_note_auto_split_rejection: could not append park reason for "
            "%s#%s: %s", transition.repo_name, transition.issue_number, exc,
        )

    try:
        repo = config.repo(transition.repo_name)
        if repo is not None:
            from coord import github_ops  # noqa: PLC0415

            github_ops.post_issue_comment(
                repo.github,
                transition.issue_number,
                "A worker's auto-split proposal for this needs-decomposition "
                f"outcome was attempted and rejected: {reason}",
            )
    except Exception as exc:  # noqa: BLE001 — best-effort, see docstring
        log.warning(
            "_note_auto_split_rejection: could not post rejection comment "
            "for %s#%s: %s", transition.repo_name, transition.issue_number, exc,
        )


def _capture_smoke_tests(transition: Transition, entry: dict) -> None:
    """#252: parse the worker's SMOKE_TESTS block and persist it on the row.

    Tries the local log first, then falls back to the agent's /logs/<id>
    endpoint for remote-agent assignments (mirrors the plan and review
    capture paths).  Silent on failure.
    """
    from coord.progress import (  # noqa: PLC0415
        parse_smoke_tests_from_agent,
        parse_smoke_tests_from_log,
    )
    from coord.state import update_assignment_smoke_tests  # noqa: PLC0415

    parsed: list[str] | None = None
    log_path = entry.get("log_path")
    if log_path:
        try:
            parsed = parse_smoke_tests_from_log(Path(log_path))
        except Exception as exc:  # noqa: BLE001
            log.debug(
                "_capture_smoke_tests: failed to parse local log for %s: %s",
                transition.assignment_id, exc,
            )

    if parsed is None:
        # Local log unavailable (remote-agent assignment) — fetch via the
        # agent's /logs/<id> endpoint.  Same fallback the plan and review
        # paths use.
        host = _agent_host(transition.machine_name)
        if host:
            try:
                parsed = parse_smoke_tests_from_agent(host, transition.assignment_id)
            except Exception as exc:  # noqa: BLE001
                log.debug(
                    "_capture_smoke_tests: failed to fetch from agent %s for %s: %s",
                    host, transition.assignment_id, exc,
                )

    if parsed is None:
        # No SMOKE_TESTS block anywhere — leave smoke_tests NULL so the
        # TUI shows the graceful-degradation placeholder.
        return
    try:
        update_assignment_smoke_tests(transition.assignment_id, parsed)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "_capture_smoke_tests: failed to persist list for %s: %s",
            transition.assignment_id, exc,
        )


def _smoke_worker_verdict(
    transition: Transition, entry: dict,
) -> SmokeVerdict | None:
    """#2244: the smoke worker's own `SMOKE: pass|fail|baseline-red` verdict
    line, or ``None`` if it never printed one.

    Same local-log-first, agent-endpoint-fallback discipline as
    :func:`_capture_smoke_tests` — read-only (nothing persisted here; the
    caller decides what the verdict means), and best-effort: any lookup
    failure is logged and treated as "no verdict line found", which routes the
    caller to its fail-CLOSED default rather than a fabricated pass.

    This is the PRIMARY verdict channel for a headless Test stage. The session
    exit code cannot be one: `claude -p` exits 0 whenever the session ends
    normally, no matter what the suite did (an `exit 1` inside a Bash tool
    call ends that tool call, not the session) — see #2244.
    """
    from coord.progress import (  # noqa: PLC0415
        parse_smoke_verdict_from_agent,
        parse_smoke_verdict_from_log,
    )

    verdict: SmokeVerdict | None = None
    log_path = entry.get("log_path")
    if log_path:
        try:
            verdict = parse_smoke_verdict_from_log(Path(log_path))
        except Exception as exc:  # noqa: BLE001
            log.debug(
                "_smoke_worker_verdict: failed to parse local log for %s: %s",
                transition.assignment_id, exc,
            )

    if verdict is None:
        host = _agent_host(transition.machine_name)
        if host:
            try:
                verdict = parse_smoke_verdict_from_agent(
                    host, transition.assignment_id
                )
            except Exception as exc:  # noqa: BLE001
                log.debug(
                    "_smoke_worker_verdict: failed to fetch from agent "
                    "%s for %s: %s",
                    host, transition.assignment_id, exc,
                )

    return verdict


#: #2244: the marker `_record_smoke_verdict` leaves in the parent's
#: ``test_reason`` when a headless smoke produced no parseable verdict. Read
#: back on the NEXT such reap to decide between "park for one automatic
#: re-dispatch" and "block, an operator has to look" — see below.
#:
#: #2272: canonically defined in :mod:`coord.smoke` (imported at the top of
#: this module), next to `dispatch_smoke` — the function that has to carry the
#: tally across its own ``running`` stamp for this counter to survive at all.
#: Re-bound here because this is the name the reap path has always used.
NO_SMOKE_VERDICT_MARKER = _NO_SMOKE_VERDICT_MARKER


#: #2579: the ``test_state`` written when a #2464 confirmation REFUTES a pass
#: claim on a work row whose review has *already* rendered a terminal
#: ``"approve"`` verdict (the #2528 race — dispatch fast on the self-reported
#: pass, reconcile once the independent re-run lands). Deliberately distinct
#: from ``"failed"``: every automatic fix-dispatch door this repo has
#: (`coord/drive.py`'s ``_decide_test``, `coord/commands/plan_followup.py`'s
#: `fix` gate) keys off the literal string ``"failed"``, so writing anything
#: else there means a genuine post-approval refutation is never mistaken for
#: an ordinary Test-stage failure and silently bounced to a fix worker as if
#: nothing unusual had happened. It still fails the merge gate exactly like
#: ``"failed"`` does — `coord/merge_queue.py` only treats
#: ``test_state in ("passed", "skipped")`` as satisfied — so this can never
#: read as a clean pass either. `test_reason` carries the full story for
#: `coord log`/`coord status`/the GitHub comment; this constant is only the
#: board-column value.
#:
#: Visibility (#2579 review): a `test_state` value that no display site
#: recognizes is worse than "failed", not better — it falls through to
#: whatever default that site uses for "nothing has happened yet". So this
#: value is explicitly threaded through every "is this test verdict bad"
#: rendering site alongside "failed": `coord.stage_projection.
#: test_stage_status_for` (and its Rust mirror, `tui/src/app/pipeline.rs::
#: test_stage_status_for`, shared by the TUI board and the web dashboard)
#: map it to the same red FAILED badge as a plain failure, and `coord status`
#: (`coord/commands/status.py`) gives it its own tag distinct from both
#: "[✗ test FAILED — needs fix]" and the review-state tags it would
#: otherwise fall through to (`"[review done]"` being the actively
#: misleading one for this issue's own scenario).
TEST_STATE_CONTESTED = "contested"


def _run_pass_confirmation(transition: Transition, entry: dict):
    """#2464: independently re-run the repo's real build+test for this branch.

    Returns a :class:`coord.confirm_test.ConfirmationResult`, or ``None`` when
    the confirmation is switched off or could not even be attempted. ``None``
    and an *inconclusive* result mean the same thing to every caller — fall
    back to the worker's own claim — but they are distinguished here so the log
    line can say which happened.

    Every failure path returns ``None`` rather than raising. This runs inside
    the reap loop, and an exception here would abandon the whole transition
    (leaving the row unnotified and the parent's ``test_state`` at
    ``"running"`` forever, which is the #1598 stranding shape). A confirmation
    that cannot run must degrade to pre-#2464 behaviour, never break the reap.
    """
    from coord.confirm_test import (  # noqa: PLC0415
        RECORDABLE_DURATION_KINDS,
        confirm_branch,
        confirmation_enabled,
        confirmation_timeout,
        expected_confirmation_seconds,
        record_confirmation_duration,
        record_inconclusive_confirmation,
        spend_confirmation_budget,
    )

    try:
        from coord.config import load as _load_config  # noqa: PLC0415

        config = _load_config()
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "smoke %s: could not load config to confirm the pass claim (%s) — "
            "falling back to the worker's own claim (#2464).",
            transition.assignment_id, exc,
        )
        return None

    if not confirmation_enabled(config):
        log.info(
            "smoke %s: Test-verdict confirmation is disabled — recording the "
            "worker's own claim unchecked (#2464).",
            transition.assignment_id,
        )
        return None

    # #2464-review: a confirmation runs synchronously in this pass, and this
    # pass holds `~/.coord/notify.lock` for the whole fleet. Draw the run's
    # ceiling from the pass-wide budget rather than the per-run one, so a board
    # with several completed smoke rows cannot make the lock hold — and the
    # `/notify` request the thin client is blocked on — scale with board
    # activity. Exhausted budget means UNCONFIRMED, which is pre-#2464
    # behaviour, and it is said out loud rather than truncating silently.
    #
    # #2975: also hand in whatever this repo's OWN last confirmation measured
    # (`expected_confirmation_seconds`) — a repo whose suite structurally
    # cannot finish inside the budget (quadraui's `cargo test --features
    # tui`) would otherwise spend the full ceiling relearning that identical
    # fact on every single PASS claim, serialising every other repo's Test/
    # Review dispatch behind it each time. Knowing the answer already lets
    # `confirmation_timeout` skip straight to UNCONFIRMED instead.
    expected = expected_confirmation_seconds(transition.repo_name)
    timeout = confirmation_timeout(expected)
    if timeout is None:
        if expected is not None:
            log.warning(
                "smoke %s: %s's last measured confirmation took about %.0fs, "
                "at or beyond what this pass has left to spend — skipping "
                "the run and recording the worker's own claim UNCONFIRMED "
                "rather than repeating a run already known not to finish "
                "(#2975).",
                transition.assignment_id, transition.repo_name, expected,
            )
        else:
            log.warning(
                "smoke %s: this notify pass has spent its confirmation budget "
                "(coord.confirm_test.CONFIRM_PASS_BUDGET_SECONDS) — recording the "
                "worker's own claim for %s UNCONFIRMED rather than holding "
                "notify.lock any longer (#2464).",
                transition.assignment_id, transition.repo_name,
            )
        return None

    branch = entry.get("branch")
    log.info(
        "smoke %s: independently re-running %s's build+test at origin/%s to "
        "confirm the pass claim, within %ss (#2464).",
        transition.assignment_id, transition.repo_name, branch, timeout,
    )
    started = time.monotonic()
    result: ConfirmationResult | None = None
    try:
        result = confirm_branch(
            transition.repo_name, branch, config, timeout=timeout,
        )
        return result
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "smoke %s: confirmation run raised (%s) — falling back to the "
            "worker's own claim (#2464).",
            transition.assignment_id, exc,
        )
        return None
    finally:
        # Charged in `finally` so a raising confirmation still costs its time.
        # It really did hold the drain (and `notify.lock`) for those seconds,
        # and a run that reliably blows up after ten minutes must not be able
        # to repeat that for every row on the board free of charge.
        elapsed = time.monotonic() - started
        spend_confirmation_budget(elapsed)
        # #2975: only remember the duration when the result is actually a
        # trustworthy measurement (see RECORDABLE_DURATION_KINDS) — an
        # exception, a disabled config load, or a KIND_SETUP/INFRA/SIGNAL
        # short-circuit tells us nothing about how long the real suite takes
        # and must never overwrite a previously-learned expectation.
        if result is not None and result.kind in RECORDABLE_DURATION_KINDS:
            record_confirmation_duration(transition.repo_name, elapsed)
        # #3357 item 3: a confirmation that genuinely RAN and came back
        # inconclusive is evidence about THIS repo's machine/toolchain, not
        # about the branch — tally it (repo x kind) so a chronic pattern
        # ("this repo's Test gate has been a rubber stamp for N merges") is
        # discoverable instead of being rediscovered by a client. Never
        # counted for the "confirmation wasn't even attempted" short-circuits
        # above (disabled, budget exhausted, config unloadable) — those say
        # nothing about whether this repo's toolchain actually works here.
        if result is not None and result.inconclusive:
            record_inconclusive_confirmation(transition.repo_name, result.kind)


def _native_unverified_capabilities(transition: Transition, entry: dict) -> list[str]:
    """#3455: which of this smoke leg's required capabilities the machine
    that ran it declares only the bare/build side of, not the paired
    native-execution proof — recomputed HERE, independently of whatever the
    worker's own ``SMOKE:`` marker text says, so a claimed pass can be
    downgraded even when the worker never prints the caveat
    `coord.smoke.build_smoke_briefing` asks for (a purely advisory,
    worker-cooperation-dependent fix would leave that gap wide open — see
    the #3455 review).

    Best-effort and fail-open, matching every other diagnostic in this
    module (`_run_pass_confirmation` et al.): a config load failure, an
    unknown repo/machine, or a PR/diff lookup failure returns ``[]`` — this
    must never turn "couldn't tell" into a false downgrade, and must never
    abandon the caller's verdict-recording transition over a network blip.
    """
    from coord.config import load as _load_config  # noqa: PLC0415
    from coord.smoke import (  # noqa: PLC0415
        _fetch_touched_files,
        native_unverified_for_verdict,
    )

    try:
        config = _load_config()
    except Exception as exc:  # noqa: BLE001
        log.debug(
            "smoke %s: could not load config for the #3455 native-"
            "verification check (%s) — skipping it.",
            transition.assignment_id, exc,
        )
        return []

    repo = config.repo(transition.repo_name)
    machine = next(
        (m for m in config.machines if m.name == transition.machine_name), None
    )
    if repo is None or machine is None:
        return []

    branch = entry.get("branch")
    if not branch:
        return []

    try:
        touched_files = _fetch_touched_files(repo.github, branch)
    except Exception as exc:  # noqa: BLE001
        log.debug(
            "smoke %s: could not fetch touched files for the #3455 native-"
            "verification check (%s) — skipping it.",
            transition.assignment_id, exc,
        )
        return []

    return native_unverified_for_verdict(
        repo=repo, machine=machine, smoke_cfg=config.smoke_tests,
        touched_files=touched_files,
    )


def _downgrade_for_native_unverified(
    state: str,
    reason: str,
    confirmation: str,
    native_unverified: list[str] | None,
) -> tuple[str, str, str]:
    """#3455: a claimed pass on a leg whose machine declares only the bare
    (build/cross-compile) side of a required capability — never the paired
    native-execution proof (`coord.smoke.native_unverified_for_verdict`) —
    must not read as a plain confirmed/unconfirmed pass. This is what
    actually closes the loop the #3455 review found open: it fires
    regardless of what the worker's own ``SMOKE:`` marker text says, so a
    worker that never prints the caveat `coord.smoke.build_smoke_briefing`
    asks for still gets a genuinely distinct, machine-readable
    ``test_confirmation`` on the row.

    Only applies to a ``state == "passed"`` result — a real ``failed``,
    the #2579 ``TEST_STATE_CONTESTED``, or a ``baseline_red`` skip already
    carry more urgent, more specific information and must never be
    overwritten by this.
    """
    if state != "passed" or not native_unverified:
        return state, reason, confirmation
    from coord.confirm_test import (  # noqa: PLC0415
        TEST_CONFIRMATION_NATIVE_UNVERIFIED,
    )

    caps = ", ".join(native_unverified)
    return (
        state,
        f"{reason} — NOT NATIVELY VERIFIED for {caps} (#3455): this leg ran "
        "on a machine that declares the bare capability but not native "
        "execution for it, so a platform-conditional failure specific to "
        f"real {caps} hardware would not have shown up here.",
        TEST_CONFIRMATION_NATIVE_UNVERIFIED,
    )


def _is_plain_runner_leg(entry: dict) -> bool:
    """#3693: is this completed Test-stage leg a #3673 plain-runner leg —
    the repo's smoke/test command run directly as a subprocess, verdict
    read straight off the exit code — rather than a `claude -p` session
    that *reports* its own verdict?

    The single question "is this a plain-runner leg" must have exactly one
    answer across this codebase (#2085 split-brain): this reads the same
    ``entry["spec"]["plain_runner"]`` field `coord.brain` already reads
    (`spec = entry.get("spec", {})`), never a second, independently-
    maintained signal such as sniffing the log text for the "plain-runner
    (#3673)" marker string that `coord.agent.plain_runner_smoke_marker_lines`
    also happens to print.

    ``entry["spec"]`` is ``dataclasses.asdict(AssignmentSpec)``
    (`AgentAssignment.to_status_dict`) and so always carries
    ``plain_runner`` as a plain ``bool`` once populated — but defends with
    ``.get(..., {})``/``.get(..., False)`` anyway for entries predating
    #3673 (no ``spec`` at all) or any other shape this never anticipated;
    "can't tell" must read as "not a plain-runner leg" (the pre-#3693
    behaviour), never crash the reap pass over it.
    """
    spec = entry.get("spec") or {}
    return bool(spec.get("plain_runner", False))


def _confirming_host_label() -> str:
    """#3693: the name of *this* host — the one attempting the #2464
    out-of-band re-run right now — for use in a "could not confirm" reason.

    Before this, that reason said "on this machine", which is ambiguous
    between the confirming host (this process, e.g. `dellserver`) and the
    Test-stage machine the leg actually ran on (`transition.machine_name`,
    e.g. `macmini`) — a human reading only the board row has no way to
    tell which is meant, and conflating them caused a real misread
    (quadraui#1494/#1495, 2026-10-11: a healthy `macmini` Test leg read
    `UNCONFIRMED` and was mistaken for a `macmini` failure, when the actual
    story was "dellserver, which can't build quadraui, couldn't re-run
    it"). This always names *this* process's own host, never the leg's.

    Prefers the configured `coordinator.yml` machine name — the same name
    every other machine-name string on the board already uses — via the
    shared :func:`coord.config.resolve_local_machine` (#3440), the one
    "which configured machine is this host" resolver every other locality
    check in this codebase uses (#2085: never a private hostname
    comparison of its own). Falls back to the bare OS hostname when config
    can't be loaded or this host isn't a configured machine — still names
    *something* concrete over the ambiguous "this machine", and this is a
    best-effort label for a log/reason string, never allowed to raise and
    abandon the transition over it.
    """
    try:
        from coord.config import load as _load_config  # noqa: PLC0415
        from coord.config import resolve_local_machine  # noqa: PLC0415

        local_machine = resolve_local_machine(_load_config())
        if local_machine is not None:
            return local_machine.name
    except Exception:  # noqa: BLE001
        pass
    import socket  # noqa: PLC0415

    return socket.gethostname().split(".")[0].lower()


def _confirmed_pass_verdict_core(
    transition: Transition, entry: dict, parent_id: str, *, claim_reason: str,
) -> tuple[str, str, str]:
    """#2464: the ``(test_state, test_reason, test_confirmation)`` to record
    for a *claimed* pass.

    Callers should use the public :func:`_confirmed_pass_verdict` wrapper,
    not this directly — it additionally applies the #3455 native-
    verification downgrade (:func:`_downgrade_for_native_unverified`) this
    core function knows nothing about.

    The Test stage's pass claim — whether it arrived as a ``SMOKE: pass``
    marker or as the worker calling ``coord test --passed`` on itself (#2217) —
    is a self-report by the thing being graded. This turns it into an
    observation by re-running the repo's own build/test command out-of-band and
    reading the real exit code (:mod:`coord.confirm_test`).

    Five outcomes, and note that only ONE of them is a downgrade:

    * **plain-runner (#3693)** — this leg is a #3673 plain-runner leg
      (:func:`_is_plain_runner_leg`): the repo's own command ran as a bare
      subprocess and the verdict IS the exit code the agent observed
      directly, not a `claude -p` session's self-report. The #2464
      confirmation this function otherwise applies exists to turn a
      self-report into an observation — there is no self-report here to
      second-guess, so `_run_pass_confirmation` is skipped entirely and
      this records ``passed``, ``TEST_CONFIRMATION_CONFIRMED`` directly.
      Recording ``TEST_CONFIRMATION_UNCONFIRMED`` here (the pre-#3693
      behaviour) was the defect this outcome fixes: it told the merge gate
      "nobody checked" about a verdict the agent itself just checked.
    * **refuted** — a command ran to completion and returned nonzero. The claim
      was wrong; record ``failed``. This is the arm #2464 exists for.

      #2579: UNLESS the parent work row's own review already rendered a
      terminal ``"approve"`` verdict — `dispatch_pending_reviews` gates
      automatic review dispatch on `test_state`, not on this confirmation
      (#2528: serializing every review behind the out-of-band re-run would
      add its full latency, up to over an hour, to every review, not just
      the refuted ones), so a review can complete and approve before its own
      confirmation lands. Recording a plain ``failed`` in that case is
      indistinguishable from an ordinary Test-stage failure and silently
      chains a `coord fix` bounce onto a branch a human reviewer already
      signed off on. Record :data:`TEST_STATE_CONTESTED` instead — still
      fails the merge gate, but never matches the literal ``"failed"`` every
      automatic fix-dispatch door keys off. A row with no review verdict
      yet, or a non-terminal / ``request-changes`` verdict, is unaffected —
      this must not widen into a general suppression of refutations.
    * **baseline-red** — it failed identically on the merge-base, so the branch
      is not at fault. ``skipped``, matching #2170's existing convention: the
      merge gate treats it as satisfied and no fix round is burned.
    * **confirmed** — record ``passed``, now backed by a real run.
    * **inconclusive / unavailable** — record ``passed`` exactly as before
      #2464, with ``UNCONFIRMED`` in the reason so the row says plainly that
      nobody checked. See :mod:`coord.confirm_test` on why a missing toolchain,
      a missing checkout or a timeout must never read as a failing branch.

    #3357: the THIRD element of the returned tuple is the machine-readable
    counterpart to that same story — one of
    :data:`~coord.confirm_test.TEST_CONFIRMATION_VALUES`
    (``"confirmed"`` / ``"unconfirmed"`` / ``"refuted"`` / ``"baseline_red"``,
    and ``"confirmed"`` again for the plain-runner outcome above — it is a
    real, direct observation, not a distinct shape of truth #3357's
    consumers need to tell apart from an independently re-run confirmation),
    recorded alongside ``test_state`` so a caller (the merge gate, `coord
    gates`, the dashboard) can finally tell "passed, independently confirmed"
    from "passed, because nobody could check" WITHOUT parsing the English
    text of ``test_reason``. This does not change which branch below fires,
    or what ``test_state`` any branch records — #2464's fallback direction is
    unchanged; this only stops flattening the distinction on the way out.

    #2563: whatever output the run captured — failing node ids, the
    assertion, tracebacks — is also persisted to *parent_id*'s
    ``test_output/<id>.txt`` (:func:`coord.confirm_test.write_confirmation_output`)
    before this returns, so the escalated fix worker's briefing
    (`coord/commands/plan_followup.py`, which already reads that file ahead of
    every other evidence source) quotes the real failure instead of the
    one-line *reason* alone. ``test_reason`` on the row stays exactly that
    one-line summary — #1337 deliberately keeps unbounded free text out of the
    board upsert, and this does not undo that; the file is the long form.
    """
    from coord.confirm_test import (  # noqa: PLC0415
        BASELINE_RED_REASON_PREFIX,
        TEST_CONFIRMATION_BASELINE_RED,
        TEST_CONFIRMATION_CONFIRMED,
        TEST_CONFIRMATION_REFUTED,
        TEST_CONFIRMATION_UNCONFIRMED,
        write_confirmation_output,
    )

    # #3693: a plain-runner (#3673) leg's "pass" IS the agent's own direct
    # observation of the exit code — there is no `claude -p` self-report to
    # confirm, so skip `_run_pass_confirmation` (and the #2975 budget/
    # timeout machinery it spends) entirely rather than asking a question
    # that has already been answered.
    if _is_plain_runner_leg(entry):
        return (
            "passed",
            f"{claim_reason} — the plain-runner (#3673) exit code is a "
            "direct observation of the run, not a worker self-report, so "
            "no #2464 confirmation re-run is needed here.",
            TEST_CONFIRMATION_CONFIRMED,
        )

    result = _run_pass_confirmation(transition, entry)

    if result is None:
        host = _confirming_host_label()
        return (
            "passed",
            f"{claim_reason} — UNCONFIRMED: no independent re-run was "
            f"possible on {host}, so this verdict rests on the worker's "
            "own report (#2464).",
            TEST_CONFIRMATION_UNCONFIRMED,
        )

    # Best-effort and unconditional on *kind*: REFUTED/BASELINE-RED/TIMEOUT/
    # INFRA/SIGNAL all carry a captured tail (`ConfirmationResult.output`) worth
    # keeping around; CONFIRMED and setup-stage inconclusives carry none, so
    # this is simply a no-op for them (`write_confirmation_output` checks
    # `.output` itself, and swallows `OSError`). Wrapped again here — this
    # runs inside the reap loop, and this whole module's standing rule is that
    # nothing in it may abandon a transition; a write failure must degrade to
    # "no file", never to a dropped verdict.
    try:
        write_confirmation_output(parent_id, result)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "smoke %s: could not persist confirmation output for parent %s "
            "(%s) — the fix briefing will fall back to the one-line reason "
            "(#2563).",
            transition.assignment_id, parent_id, exc,
        )

    if result.refuted:
        log.warning(
            "smoke %s: REFUTED the pass claim for %s — %s\n%s",
            transition.assignment_id, transition.repo_name, result.reason,
            result.output,
        )

        # #2579: check the PARENT's own review verdict before recording a
        # plain "failed" — a terminal "approve" here means the #2528 race
        # fired: review dispatch (gated on `test_state`, not on this
        # confirmation) already ran, completed, and approved while this
        # out-of-band re-run was still in flight. `record_work_review_verdict`
        # (coord/state.py) is the single place that stamps `review_verdict`
        # onto a work row, and only ever with the pipeline's own winning
        # terminal verdict — so a non-None value here is real, not a race on
        # this same write. A `None` or `"request-changes"` verdict is exactly
        # today's behaviour: keep it, don't widen this into a general
        # suppression of refutations.
        from coord.state import load_assignment_review_verdict  # noqa: PLC0415

        _review_state, _review_verdict = load_assignment_review_verdict(parent_id)
        if _review_verdict == "approve":
            log.warning(
                "smoke %s: parent %s's review already carries a terminal "
                "'approve' verdict — recording %r instead of 'failed' so this "
                "post-approval refutation is never mistaken for an ordinary "
                "Test-stage failure and silently bounced to a fix worker "
                "(#2579).",
                transition.assignment_id, parent_id, TEST_STATE_CONTESTED,
            )
            return (
                TEST_STATE_CONTESTED,
                f"CONTESTED (#2579): an independent re-run (#2464) REFUTED "
                f"this claimed pass ({claim_reason}) AFTER its review had "
                f"already approved it (review_state={_review_state!r}) — "
                f"{result.reason}. This is the #2528 dispatch-fast/reconcile-"
                "after-the-fact race, not an ordinary test failure: the "
                "approved review and the refuting re-run disagree, and that "
                "conflict needs a human, not an automatic fix dispatch. The "
                "merge gate stays shut (this is not 'passed'/'skipped'), but "
                "no fix round is auto-dispatched — after checking `coord log "
                f"{parent_id}` and the confirmation output, recover with "
                f"`coord fix --force --guidance <what's broken> {parent_id}` "
                "or re-dispatch the Test stage by hand.",
                TEST_CONFIRMATION_REFUTED,
            )

        return (
            "failed",
            f"REFUTED by an independent re-run (#2464): {result.reason}. The "
            f"Test-stage worker claimed a pass ({claim_reason}), but re-running "
            "the repo's own command out-of-band disagreed — trust the run, not "
            "the report.",
            TEST_CONFIRMATION_REFUTED,
        )

    if result.baseline_red:
        log.warning(
            "smoke %s: confirmation says the BASELINE is red for %s — %s",
            transition.assignment_id, transition.repo_name, result.reason,
        )
        return (
            "skipped",
            f"{BASELINE_RED_REASON_PREFIX}, found by an independent re-run "
            f"(#2464): {result.reason}",
            TEST_CONFIRMATION_BASELINE_RED,
        )

    if result.confirmed:
        return (
            "passed",
            f"{claim_reason} — independently confirmed (#2464): {result.reason}",
            TEST_CONFIRMATION_CONFIRMED,
        )

    log.warning(
        "smoke %s: confirmation was INCONCLUSIVE for %s (%s) — recording the "
        "worker's own claim (#2464).",
        transition.assignment_id, transition.repo_name, result.reason,
    )
    return (
        "passed",
        f"{claim_reason} — UNCONFIRMED: {result.reason}",
        TEST_CONFIRMATION_UNCONFIRMED,
    )


def _confirmed_pass_verdict(
    transition: Transition,
    entry: dict,
    parent_id: str,
    *,
    claim_reason: str,
    native_unverified: list[str] | None = None,
) -> tuple[str, str, str]:
    """#2464/#3455: the ``(test_state, test_reason, test_confirmation)`` to
    record for a *claimed* pass — :func:`_confirmed_pass_verdict_core`'s
    out-of-band confirmation, with the #3455 native-verification downgrade
    (:func:`_downgrade_for_native_unverified`) applied on top.

    *native_unverified* — non-empty means this leg's machine declares only
    the bare/build side of one or more of its required capabilities, not
    the paired native-execution proof (`coord.smoke.native_unverified_for_
    verdict`). This downgrade is unconditional on the worker's own
    ``SMOKE:`` marker text: it fires purely from the machine/capability
    facts, so a claimed pass this leg cannot actually back with native
    hardware never records as a plain ``confirmed``/``unconfirmed`` pass —
    see the #3455 review that made this the mandatory second half of the
    fix (the briefing-text caveat alone changes nothing this repo's own
    gates/merge-queue code ever reads back).
    """
    state, reason, confirmation = _confirmed_pass_verdict_core(
        transition, entry, parent_id, claim_reason=claim_reason,
    )
    return _downgrade_for_native_unverified(
        state, reason, confirmation, native_unverified,
    )


def _mechanical_mute_verdict(
    transition: Transition, entry: dict, parent_id: str,
) -> tuple[str, str, str] | None:
    """#3415: for a MUTE Test-stage leg (no `SMOKE:` marker at all, clean
    session exit), attempt the same out-of-band mechanical re-run #2464 uses
    to double-check a *claimed* pass — except here there is no claim to
    confirm, so a decisive result becomes the verdict directly.

    Why this exists: sampling every #3376 "reached done with no verdict"
    alarm found the identical shape 7 times out of 7 — a headless Test-stage
    worker backgrounds a suite that exceeds the Bash ceiling, correctly
    states the rule ("I'll poll with bounded waits"), and then ends its turn
    anyway. That is not a coord bug to patch around with a sterner prompt;
    ending a one-shot `claude -p` turn ends the session permanently, so no
    notification the backgrounded suite eventually produces can ever reach
    it. The prompt already spends two capitalized bullets on this (#2272,
    #2301) and the observed compliance rate is 0/7 — more emphasis cannot
    raise a structural non-starter to a rate the Test gate can depend on.

    `coord.confirm_test.confirm_branch` needs no LLM and no waiting: it
    re-runs the repo's own build/test command in a throwaway worktree and
    reads the real exit code. Reusing it here — instead of only as the
    pass-claim backstop — deletes the mute leg's reason to exist for every
    repo whose suite this machine can actually run, rather than bounding it
    with a bigger retry budget.

    Returns ``None`` when the run is inconclusive or unavailable (disabled,
    no local checkout, no test_command, a timeout, ...) — the existing
    mute-leg tally (count the leg, clear for one retry, then park at the
    budget) is exactly the right fallback for "still no answer either way",
    and this never invents one it doesn't have.
    """
    from coord.confirm_test import (  # noqa: PLC0415
        BASELINE_RED_REASON_PREFIX,
        TEST_CONFIRMATION_BASELINE_RED,
        TEST_CONFIRMATION_CONFIRMED,
        TEST_CONFIRMATION_REFUTED,
        write_confirmation_output,
    )
    from coord.state import load_assignment_review_verdict  # noqa: PLC0415

    result = _run_pass_confirmation(transition, entry)
    if result is None or result.inconclusive:
        return None  # no decisive answer — fall back to the mute-leg tally

    try:
        write_confirmation_output(parent_id, result)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "smoke %s: could not persist mechanical confirmation output for "
            "parent %s (%s) — a later fix briefing will fall back to the "
            "one-line reason (#2563/#3415).",
            transition.assignment_id, parent_id, exc,
        )

    if result.refuted:
        log.warning(
            "smoke %s: mute Test-stage leg for %s — the mechanical fallback "
            "re-run (#3415) says FAILED: %s\n%s",
            transition.assignment_id, transition.repo_name, result.reason,
            result.output,
        )
        # #2579: same race as `_confirmed_pass_verdict` — a review can
        # approve before this out-of-band run lands (review dispatch gates
        # on `test_state`, not on confirmation). Plain "failed" would then
        # be indistinguishable from an ordinary Test-stage failure and
        # silently bounce an already-approved branch to a fix worker.
        _review_state, _review_verdict = load_assignment_review_verdict(parent_id)
        if _review_verdict == "approve":
            return (
                TEST_STATE_CONTESTED,
                f"CONTESTED (#2579/#3415): the Test-stage worker "
                f"{transition.assignment_id} ended mute (no verdict marker "
                "line), and the mechanical fallback re-run REFUTED the "
                f"branch AFTER its review had already approved it "
                f"(review_state={_review_state!r}) — {result.reason}. The "
                "merge gate stays shut, but no fix round is auto-dispatched "
                f"— recover with `coord fix --force --guidance <what's "
                f"broken> {parent_id}` or re-dispatch the Test stage by "
                "hand.",
                TEST_CONFIRMATION_REFUTED,
            )
        return (
            "failed",
            "headless smoke ended mute (no verdict marker line) — the "
            f"mechanical fallback re-run (#3415) ran the real suite and it "
            f"FAILED: {result.reason}",
            TEST_CONFIRMATION_REFUTED,
        )

    if result.baseline_red:
        return (
            "skipped",
            f"{BASELINE_RED_REASON_PREFIX}, found by the mechanical fallback "
            f"re-run after a mute Test-stage leg (#3415): {result.reason}",
            TEST_CONFIRMATION_BASELINE_RED,
        )

    # result.confirmed
    return (
        "passed",
        "headless smoke ended mute (no verdict marker line), but the "
        f"mechanical fallback re-run (#3415) independently ran the real "
        f"suite and it passed: {result.reason}",
        TEST_CONFIRMATION_CONFIRMED,
    )


#: `test_reason` text for a `SMOKE: harness-crash` verdict (the smoke command
#: ran, exited non-zero, and produced no output at all). Deliberately
#: contains the literal phrase `coord.failure_class`'s `_INFRA_RE` matches
#: ("infra issue, not a test result") so `record_test_verdict`'s
#: `_reclassify_infra_test_failure` choke point treats this the same as any
#: other infra-flavoured Test-stage death — see the call site below.
_HARNESS_CRASH_REASON = (
    "headless smoke harness crashed: the smoke command exited non-zero with "
    "no output at all — an infra issue, not a test result"
)


def _setup_failure_reason(context: str) -> str | None:
    """#3949: whether *context* — the smoke command's captured output
    preceding a ``SMOKE: fail`` marker (`SmokeVerdict.context`) — shows the
    Test-stage command's OWN setup phase failing before a single test ran
    (``scripts/coord-test-runner.sh``'s ``FAIL(python): could not install
    .[dev] into <venv> ...``), and if so, the ``test_reason`` to record for
    it.

    Returns ``None`` when *context* carries no such signal (including the
    ordinary case: a real test actually ran and failed) — that case falls
    through to the generic ``headless smoke: {verdict.reason}`` handling
    unchanged.

    Routes through :func:`coord.failure_class.classify_failure` — the same
    classifier every other environmental-vs-work call in this codebase
    uses (#2096 "one question, one answer") — rather than a second,
    independently-tuned text scan here. The returned reason carries the
    classifier's own matched ``signal`` text verbatim, so
    `coord.state`'s `_reclassify_infra_test_failure` choke point
    re-classifies it as :data:`coord.failure_class.KIND_INFRA` identically
    on its own, separate re-scan of this ``test_reason`` — the SAME
    bounded clear-and-retry-then-park path (`ENVIRONMENTAL_SMOKE_RETRY_
    BUDGET`) every other infra-flavoured Test-stage death already uses, so
    this never lands as a genuine `"failed"` verdict and never spends the
    #3714 one-shot retry or a `coord fix` round on code no suite actually
    ran against.

    ``context`` is raw worker-/runner-authored output, not a coordinator
    summary, so it is passed as ``result_text`` with ``is_error=True`` —
    `classify_failure`'s documented channel for exactly that kind of text
    — never as ``failure_reason``/``terminal_reason`` (those are scanned
    unconditionally and are meant for coordinator-authored strings only).
    """
    if not context:
        return None
    from coord.failure_class import KIND_INFRA, classify_failure  # noqa: PLC0415

    classification = classify_failure(result_text=context, is_error=True)
    if classification.kind != KIND_INFRA or not classification.signal:
        return None
    return f"headless smoke: {classification.signal}"


def _release_smoke_dispatch_claim_for_leg(leg_assignment_id: str) -> None:
    """Release the ``smoke_claims`` row a terminal Test-stage leg took when
    it was dispatched, keyed on the LEG's own assignment id.

    Thin wrapper over :func:`coord.state.release_smoke_claim_if_row_is_smoke_leg`
    — the ONE "is this row a smoke leg, and if so release its dispatch
    claim" answer, shared with ``coord.issue_store._update_local_state`` and
    ``coord.state._mark_notified_local``. It is a no-op for every row that is
    not a ``type="smoke"`` leg, so both call sites in :func:`post_transition`
    can invoke it unconditionally on the arm they already know is a smoke
    terminal event.

    Called from `post_transition` on the smoke COMPLETION and smoke FAILURE
    arms, immediately after that arm's `mark_notified`. `mark_notified` also
    reaches the same release (via `_mark_notified_local`), but only as a side
    effect of writing the notification ledger — a write that routes over HTTP
    to the `coord serve` daemon whenever `board_service` is configured, and
    that some callers stub out entirely. Coupling claim release to it means a
    leg can reach a terminal event with its claim still held and nothing left
    to release it: `_dispatch_smoke_single_leg` claims under one fixed
    partition tag per work row, so a single stranded claim silently blocks
    EVERY future Test dispatch for that row — no leg, no verdict, and a
    `test_state` that no gate ever resolves. Releasing here derives the
    release from the terminal transition itself, which is the observation
    that actually proves the leg is done.

    Idempotent: the underlying delete is a no-op when the claim is already
    gone, which is the normal case once `mark_notified` has run.
    """
    from coord.state import (  # noqa: PLC0415
        release_smoke_claim_if_row_is_smoke_leg,
    )

    release_smoke_claim_if_row_is_smoke_leg(leg_assignment_id)


def smoke_marker_verdict_write(
    verdict: SmokeVerdict,
    transition: Transition,
    entry: dict,
    parent_id: str,
) -> tuple[str, str, str | None]:
    """The marker-to-``(test_state, test_reason, test_confirmation)`` mapping
    for a ``pass``/``fail``/``baseline-red`` ``SMOKE:`` marker — the single
    choke point both :func:`_record_smoke_verdict`'s live reap path and
    :func:`coord.diagnose._recover_smoke_verdict_from_leg_log`'s #2803
    watchdog recovery path call, so the same marker is graded identically
    regardless of which path reads it (#2096: one question, one answer).

    Before this was factored out, the watchdog recovery path reimplemented
    this mapping on its own and disagreed with it in three ways: a
    ``baseline-red`` recovery recorded a bare ``"skipped"`` with no
    ``test_confirmation`` (the exact #3378 defect — `coord gates` then shows
    the bypass as an unqualified pass), a ``pass`` recovery skipped the
    #3455 native-verification downgrade entirely, and a ``fail`` recovery
    skipped :func:`coord.confirm_test.write_test_output_file` and
    :func:`_setup_failure_reason`, losing the failing output a fix round
    needs and misclassifying setup failures as ordinary test failures.

    As a side effect, a ``fail`` verdict's ``context`` (the captured log
    tail preceding the marker) is persisted to *parent_id*'s ``test_output``
    file exactly like the live path — callers must pass the actual PARENT
    work row's assignment id here, not a Test-stage child's own id, so the
    file lands where `plan_followup.fix()` looks for it.

    *harness-crash* is deliberately NOT handled here: the live path routes
    it through ``_HARNESS_CRASH_REASON``'s infra-outage signature
    unconditionally, while the watchdog recovery path treats it as "no
    assertion signal to grade" and defers to its own environmental-clear
    fallback instead — two different, equally correct answers to two
    different questions, not a disagreement over the same one.
    """
    from coord.confirm_test import (  # noqa: PLC0415
        BASELINE_RED_REASON_PREFIX,
        TEST_CONFIRMATION_BASELINE_RED,
        write_test_output_file,
    )

    if verdict.kind == "baseline-red":
        # #2170/#3378 — see `_record_smoke_verdict`'s identical branch for
        # the full rationale.
        return (
            "skipped",
            (
                f"{BASELINE_RED_REASON_PREFIX}: {verdict.reason}"
                if verdict.reason
                else f"{BASELINE_RED_REASON_PREFIX}: every failure reproduces "
                "identically on the merge-base"
            ),
            TEST_CONFIRMATION_BASELINE_RED,
        )

    if verdict.kind == "fail":
        # #3949 — see `_record_smoke_verdict`'s identical branch for the
        # full rationale.
        #
        # #4473: persist the plain-runner's own structured evidence
        # (`entry["failure_evidence"]`, extracted on the WORKER machine from
        # the full pre-truncation log and carried here on the agent's
        # `/status` wire) ahead of `verdict.context` — the log tail this
        # function re-parsed off the log a SECOND time, independently
        # truncated, which can drop the evidence block entirely for a long
        # multi-stage run. Doing this on the daemon side, at verdict-
        # recording time, means the diagnosis is in `test_output` from the
        # moment this verdict is recorded rather than depending on a later
        # reader reaching back into the worker machine's own log.
        from coord.failure_evidence import render_persisted_test_output  # noqa: PLC0415

        persisted_output = render_persisted_test_output(
            entry.get("failure_evidence"), verdict.context,
        )
        write_test_output_file(parent_id, persisted_output)
        setup_reason = _setup_failure_reason(verdict.context)
        headline = setup_reason or (
            f"headless smoke: {verdict.reason}"
            if verdict.reason
            else "headless smoke reported SMOKE: fail"
        )
        return ("failed", headline, None)

    # verdict.kind == "pass" — #2464/#3455, see `_record_smoke_verdict`'s
    # identical branch for the full rationale.
    state, reason, confirmation = _confirmed_pass_verdict(
        transition, entry, parent_id,
        claim_reason="headless smoke reported SMOKE: pass",
        native_unverified=_native_unverified_capabilities(transition, entry),
    )
    return state, reason, confirmation


def _record_smoke_verdict(
    transition: Transition, entry: dict, parent_id: str,
) -> None:
    """#2244: record the parent work row's Test verdict from a completed
    headless smoke run — from the worker's `SMOKE:` marker, failing CLOSED.

    Before this, the verdict was ``"passed"`` whenever the session exit code
    was 0. For a `claude -p` smoke worker that exit code is not a signal at
    all: `exit 1` inside a Bash tool call ends the tool call, the session
    still ends ``end_turn``, and `claude -p` exits 0. Assignment
    ``8de33c80fcd0`` ran the full suite, hit 5 real failures, printed
    ``SMOKE: fail`` — and was recorded ``test_state=passed``. CI then found
    the identical five failures and blocked the merge (#2230, and the same
    shape in #2091/#2182/#2143).

    Precedence, most authoritative first:

    1. **A terminal verdict already on the row.** #2217 made
       ``COORD_ASSIGNMENT_ID`` reachable from headless workers, so the smoke
       worker is now told to call ``coord test --passed|--fail <parent>``
       itself (`coord.smoke.build_smoke_briefing`). That write is
       authoritative and this must never clobber it — `dispatch_smoke` stamps
       ``"running"`` at dispatch, so anything terminal here came from the
       worker.
    2. **The worker's `SMOKE:` marker** — pass / fail / baseline-red (#2170) /
       harness-crash (the smoke command itself ran and exited non-zero but
       produced no output at all, so there is no assertion signal to grade —
       routed through the infra-outage reclassifier below rather than ever
       persisting ``failed``; a non-zero exit WITH output still records
       ``failed``).
    3. **A non-zero session exit with no marker** — still ``failed``. Only
       reachable for a non-`claude -p` smoke lane where the exit code IS the
       signal; it stays fail-closed there.
    4. **Nothing parseable at all** — record NO verdict. Never ``passed``:
       that fallback is the whole defect. The row is cleared to ``NULL`` so
       `dispatch_pending_smoke` re-dispatches a fresh Test stage (the #1605
       environmental-death path does exactly this), and if a SECOND smoke
       also comes back mute the row is parked ``"blocked"`` instead — the
       same value `dispatch_smoke` uses for an unroutable stage, which stops
       the auto-queue and waits for `coord diagnose --stage test --reset`
       rather than re-dispatching forever.
    """
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_reason,
        load_assignment_test_state,
        record_test_verdict,
    )

    current_state = load_assignment_test_state(parent_id)
    if current_state in ("passed", "failed", "skipped"):
        if current_state == "passed":
            # #2464: a self-recorded `passed` is the STRONGEST form of the
            # defect, not an exception to it — the worker graded its own work
            # and wrote the grade straight to the row. #2217 called that write
            # authoritative, and it stays authoritative against everything
            # except an actual contradicting run: the only thing permitted to
            # overturn it here is the repo's own build/test command, executed
            # out-of-band, exiting nonzero. Skipping this branch would leave
            # the common case unguarded, since `build_smoke_briefing` tells
            # every smoke worker to self-record exactly this way.
            # #2464-review: this must record on EVERY outcome, not just a
            # downgrade. `_confirmed_pass_verdict` also distinguishes
            # confirmed-by-a-real-run from merely inconclusive, and that
            # distinction is the audit trail the module docstring promises
            # ("the row must say WHY"). Falling through to the generic
            # "already authoritative — leaving it untouched" log below when
            # `state == "passed"` would silently discard it: `test_reason`
            # would keep whatever text was there before this confirmation
            # ran, so a (potentially 20-minute) run that agreed with the
            # claim would leave no trace it ever happened — including on the
            # next reap of the same already-passed parent.
            state, reason, confirmation = _confirmed_pass_verdict(
                transition, entry, parent_id,
                claim_reason="worker self-recorded via `coord test` (#2217)",
                native_unverified=_native_unverified_capabilities(transition, entry),
            )
            record_test_verdict(
                assignment_id=parent_id,
                test_state=state,
                test_reason=reason,
                test_confirmation=confirmation,
            )
            if state != "passed":
                log.warning(
                    "smoke %s: overturned parent %s's self-recorded "
                    "test_state='passed' to %r on independent evidence "
                    "(#2464).",
                    transition.assignment_id, parent_id, state,
                )
            else:
                log.info(
                    "smoke %s: parent %s's self-recorded test_state='passed' "
                    "— %s",
                    transition.assignment_id, parent_id, reason,
                )
            return
        log.info(
            "smoke %s: parent %s already carries an authoritative test_state="
            "%r (the worker recorded it via `coord test`, #2217) — leaving it "
            "untouched.",
            transition.assignment_id, parent_id, current_state,
        )
        return

    verdict = _smoke_worker_verdict(transition, entry)
    exit_code = transition.exit_code or 0

    if verdict is not None and verdict.kind == "harness-crash":
        # The smoke command itself ran and exited non-zero, but produced no
        # output at all (empty or whitespace-only combined stdout/stderr) —
        # there is no assertion signal to grade, so this is not a graded
        # product result the way an ordinary `fail` (non-zero exit WITH
        # output) is.
        #
        # Writing `test_state="failed"` here — rather than inventing a new
        # `skipped`-plus-confirmation shape — deliberately routes through
        # `coord.state`'s existing infra-outage reclassifier
        # (`_reclassify_infra_test_failure`, the single choke point every
        # `test_state="failed"` write passes through). `_HARNESS_CRASH_REASON`
        # below matches `coord.failure_class`'s infra-outage signature, so
        # that reclassifier transparently converts this into either a
        # cleared verdict (bounded automatic re-dispatch) or
        # `TEST_STATE_BLOCKED` once the shared environmental-retry budget is
        # exhausted — the same bounded mechanism every other infra-flavoured
        # Test-stage death already uses, so a chronically flaky harness
        # cannot merge everything untested forever, and a real fix-off-this
        # leg is never dispatched.
        record_test_verdict(
            assignment_id=parent_id,
            test_state="failed",
            test_reason=(
                f"{_HARNESS_CRASH_REASON}: {verdict.reason}"
                if verdict.reason
                else _HARNESS_CRASH_REASON
            ),
        )
        return

    if verdict is not None and verdict.kind in ("baseline-red", "fail", "pass"):
        # #2170/#3378 (baseline-red), #1384/#3949 (fail), #2464/#3455 (pass):
        # the full per-kind rationale lives on `smoke_marker_verdict_write`
        # now — this is the ONE place that mapping is implemented, shared
        # with `coord.diagnose._recover_smoke_verdict_from_leg_log`'s #2803
        # watchdog recovery path (#2096: one question, one answer).
        state, reason, confirmation = smoke_marker_verdict_write(
            verdict, transition, entry, parent_id,
        )
        record_test_verdict(
            assignment_id=parent_id,
            test_state=state,
            test_reason=reason,
            test_confirmation=confirmation,
        )
        return

    if exit_code != 0:
        record_test_verdict(
            assignment_id=parent_id,
            test_state="failed",
            test_reason="headless smoke",
        )
        return

    # No verdict line, clean session exit. NOT a pass.
    #
    # #3415: before treating this as "no answer, retry", ask the mechanical
    # fallback (`coord.confirm_test.confirm_branch`, no LLM, no waiting) for
    # a real one. 7/7 sampled mute legs backgrounded the suite, correctly
    # stated the polling rule, and ended their turn anyway — that is a
    # structural property of a one-shot session, not something a bigger
    # retry budget fixes. A decisive mechanical result is recorded straight
    # away, with no leg spent and no tally incremented.
    mechanical = _mechanical_mute_verdict(transition, entry, parent_id)
    if mechanical is not None:
        state, reason, confirmation = _downgrade_for_native_unverified(
            *mechanical, _native_unverified_capabilities(transition, entry),
        )
        record_test_verdict(
            assignment_id=parent_id,
            test_state=state,
            test_reason=reason,
            test_confirmation=confirmation,
        )
        log.info(
            "smoke %s: mute Test-stage leg — the #3415 mechanical fallback "
            "reached a decisive verdict %r with no retry needed.",
            transition.assignment_id, state,
        )
        return

    # #3737: a leg that ended its turn with the smoke command still running
    # in the background is an infra abort — the worker backgrounded a build
    # past its own turn and never came back to report it — not a genuinely
    # mute suite, so don't let it eat the #2272 budget meant for the latter.
    # `_is_plain_runner_leg` (#3693) legs have no `claude -p` session
    # narrating a hand-off at all, so they are excluded rather than risk a
    # false match against raw subprocess stdout.
    smoke_log_path = entry.get("log_path")
    if smoke_log_path and not _is_plain_runner_leg(entry):
        from coord.review import detect_abandoned_background_leg  # noqa: PLC0415

        if detect_abandoned_background_leg(smoke_log_path):
            previous_reason = load_assignment_test_reason(parent_id) or ""
            abandoned_legs = abandoned_background_smoke_legs(previous_reason) + 1
            if abandoned_legs >= ABANDONED_BACKGROUND_SMOKE_BUDGET:
                record_test_verdict(
                    assignment_id=parent_id,
                    test_state=TEST_STATE_BLOCKED,
                    test_reason=(
                        f"{abandoned_background_smoke_tally(abandoned_legs)}: "
                        f"{abandoned_legs} Test-stage legs in a row ended "
                        "their turn with the smoke command still running in "
                        "the background instead of to completion — the "
                        f"retry budget ({ABANDONED_BACKGROUND_SMOKE_BUDGET}) "
                        "for that is exhausted, so the row is parked instead "
                        "of re-dispatched (#3737). This is not a suite "
                        "failure: the smoke command itself needs to finish "
                        "inside the worker's one-shot turn (no backgrounding, "
                        "no `run_in_background`). Recover with `coord "
                        "diagnose <repo> <issue> --stage test --reset`, or "
                        "record the verdict by hand with `coord test "
                        f"--passed|--fail {parent_id}`."
                    ),
                )
                log.warning(
                    "smoke %s: #3737 abandoned-background retry budget "
                    "(%d) exhausted for %s — parked %s.",
                    transition.assignment_id, ABANDONED_BACKGROUND_SMOKE_BUDGET,
                    parent_id, TEST_STATE_BLOCKED,
                )
                return
            record_test_verdict(
                assignment_id=parent_id,
                test_state=None,
                test_reason=(
                    f"{abandoned_background_smoke_tally(abandoned_legs)}: the "
                    f"Test-stage worker {transition.assignment_id} ended its "
                    "turn with the smoke command still running in the "
                    "background instead of to completion — an infra abort, "
                    "not a verdict (#3737). Cleared for an automatic "
                    "Test-stage re-dispatch; run the smoke command "
                    "SYNCHRONOUSLY to completion this time rather than "
                    "backgrounding it."
                ),
            )
            log.info(
                "smoke %s: #3737 abandoned-background leg %d/%d — cleared "
                "for re-dispatch, not counted against the #2272 mute budget.",
                transition.assignment_id, abandoned_legs,
                ABANDONED_BACKGROUND_SMOKE_BUDGET,
            )
            return

    # #2272: count the legs, don't just test for the marker's presence. The
    # tally lives at the FRONT of `test_reason` so a bounded `/board` preview
    # still carries it, and `dispatch_smoke` re-states it across the `running`
    # stamp that used to erase it. Together those two make this a real budget
    # rather than the never-firing one #2244 intended.
    previous_reason = load_assignment_test_reason(parent_id) or ""
    legs = mute_smoke_legs(previous_reason) + 1
    reason = (
        f"{mute_smoke_tally(legs)}: the Test-stage worker "
        f"{transition.assignment_id} ended without printing a verdict marker "
        "line, and a `claude -p` exit code says only that the session ended — "
        "it is not a suite result."
    )
    if legs >= MUTE_SMOKE_LEG_BUDGET:
        # The same park value `dispatch_smoke` uses for an unroutable stage
        # (#1672): every gate that wants "passed"/"skipped" keeps the merge
        # shut, `dispatch_pending_smoke` stops re-dispatching, and no fix
        # round is burned on a branch nothing has found fault with.
        #
        # #2272: the terminal reason NAMES the cause and the count. "N smoke
        # legs produced no verdict" is a statement an operator can act on; the
        # five-lap incident presented as "the branch is slow" precisely
        # because nothing on the row ever said how many legs had gone mute.
        record_test_verdict(
            assignment_id=parent_id,
            test_state=TEST_STATE_BLOCKED,
            test_reason=(
                f"{reason} {legs} smoke legs produced no verdict — the "
                f"Test-stage retry budget ({MUTE_SMOKE_LEG_BUDGET}) is "
                "exhausted, so the row is parked instead of re-dispatched "
                "(#2272). A mute leg is not a failing branch: check whether "
                "the smoke command is exceeding the worker's 600s Bash "
                "ceiling before you blame the diff. Recover with `coord "
                "diagnose <repo> <issue> --stage test --reset`, or record the "
                f"verdict by hand with `coord test --passed|--fail "
                f"{parent_id}`."
            ),
        )
        log.warning(
            "smoke %s: no SMOKE: verdict in the transcript — that is %d mute "
            "Test-stage leg(s) on parent %s and the retry budget (%d) is "
            "exhausted, so parking test_state=%r instead of re-dispatching "
            "(#2272). Check the worker's 600s Bash ceiling first.",
            transition.assignment_id, legs, parent_id, MUTE_SMOKE_LEG_BUDGET,
            TEST_STATE_BLOCKED,
        )
        return

    remaining = MUTE_SMOKE_LEG_BUDGET - legs
    record_test_verdict(
        assignment_id=parent_id,
        test_state=None,
        test_reason=(
            f"{reason} Cleared for a Test-stage re-dispatch; {remaining} of "
            f"{MUTE_SMOKE_LEG_BUDGET} legs left in the budget before the row "
            "parks instead (#2272)."
        ),
    )
    log.warning(
        "smoke %s: no SMOKE: verdict in the transcript — recording NO verdict "
        "for parent %s (mute leg %d of %d, cleared for re-dispatch), never "
        "'passed' (#2244).",
        transition.assignment_id, parent_id, legs, MUTE_SMOKE_LEG_BUDGET,
    )


def _record_standalone_smoke_leg_verdict(transition: Transition, entry: dict) -> None:
    """Record a ``coord smoke run-leg`` diagnostic leg's verdict onto its OWN
    row (``transition.assignment_id``).

    ``dispatch_capability_leg`` dispatches this leg directly, bypassing
    ``coord.smoke.dispatch_smoke``'s fan-out machinery entirely: it has no
    GitHub issue (``issue_number=0``, there is nothing to comment on) and no
    ``review_of_assignment_id`` parent to fold a verdict into. Neither this
    module's ``issue_number == 0`` short-circuit nor ``_record_smoke_verdict``
    (which requires a ``parent_id``) ever sees it. ``coord smoke run-leg
    --wait`` polls exactly this row's ``test_state`` via
    ``coord.state.load_assignment_test_state``, so writing it here is the
    only way that poll ever resolves.

    Same marker precedence as ``_record_smoke_verdict`` (the worker's
    ``SMOKE:`` line first, then a non-zero exit with no marker, fail-closed
    throughout) but with no out-of-band re-confirmation of a claimed pass
    (#2464's reason for re-running is "don't trust a worker grading its own
    diff" — this run's only job is to BE that out-of-band confirmation, so
    there is nothing left to re-run) and no retry tally (a one-off leg has
    no further legs to count against a budget).
    """
    from coord.confirm_test import (  # noqa: PLC0415
        BASELINE_RED_REASON_PREFIX,
        TEST_CONFIRMATION_BASELINE_RED,
        write_test_output_file,
    )
    from coord.state import record_test_verdict  # noqa: PLC0415

    assignment_id = transition.assignment_id
    verdict = _smoke_worker_verdict(transition, entry)
    exit_code = transition.exit_code or 0

    if verdict is not None and verdict.kind == "harness-crash":
        record_test_verdict(
            assignment_id=assignment_id,
            test_state="failed",
            test_reason=(
                f"{_HARNESS_CRASH_REASON}: {verdict.reason}"
                if verdict.reason else _HARNESS_CRASH_REASON
            ),
        )
        return

    if verdict is not None and verdict.kind == "baseline-red":
        record_test_verdict(
            assignment_id=assignment_id,
            test_state="skipped",
            test_reason=(
                f"{BASELINE_RED_REASON_PREFIX}: {verdict.reason}"
                if verdict.reason
                else f"{BASELINE_RED_REASON_PREFIX}: every failure reproduces "
                "identically on the merge-base"
            ),
            test_confirmation=TEST_CONFIRMATION_BASELINE_RED,
        )
        return

    if verdict is not None and verdict.kind == "fail":
        # #4473: same daemon-side evidence-first persistence as
        # `smoke_marker_verdict_write`'s identical branch — see its comment
        # for the full rationale.
        from coord.failure_evidence import render_persisted_test_output  # noqa: PLC0415

        persisted_output = render_persisted_test_output(
            entry.get("failure_evidence"), verdict.context,
        )
        write_test_output_file(assignment_id, persisted_output)
        # #3949: see `_setup_failure_reason`'s docstring — same precedence
        # as `_record_smoke_verdict`'s identical branch.
        setup_reason = _setup_failure_reason(verdict.context)
        headline = setup_reason or (
            f"headless smoke: {verdict.reason}"
            if verdict.reason else "headless smoke reported SMOKE: fail"
        )
        record_test_verdict(
            assignment_id=assignment_id, test_state="failed", test_reason=headline,
        )
        return

    if verdict is not None and verdict.kind == "pass":
        record_test_verdict(
            assignment_id=assignment_id,
            test_state="passed",
            test_reason=(
                f"headless smoke: {verdict.reason}"
                if verdict.reason else "headless smoke reported SMOKE: pass"
            ),
        )
        return

    if exit_code != 0:
        record_test_verdict(
            assignment_id=assignment_id, test_state="failed", test_reason="headless smoke",
        )
        return

    # No verdict line, clean session exit — not a pass. Record no verdict at
    # all (leave `test_state` NULL) rather than fabricate one: `wait_for_leg_
    # verdict` then correctly times out instead of reporting a fake terminal
    # state, same "never guess a pass" rule `_record_smoke_verdict` applies.
    log.warning(
        "smoke %s: standalone leg (coord smoke run-leg) ended mute — no "
        "SMOKE: marker and a clean exit. Recording no verdict; `coord smoke "
        "run-leg --wait` will time out rather than report a fabricated pass.",
        assignment_id,
    )


def _capture_cost(transition: Transition, entry: dict, record: dict | None = None) -> None:
    """#208/#546: parse the worker's final cost+tokens and persist them.

    Preferred source is the local stream-json log (cheap, no network).
    Falls back to the agent's status entry, which carries ``cost_so_far``
    / ``total_cost_usd`` reported live by the worker.  Tokens are only
    available from the log (not from the agent status dict), so they are
    captured when the local log exists.  Either path is best-effort —
    failure is silent so it can't block the comment post.

    #1710: *record* (the dispatch record from ``load_dispatched()``) carries
    ``provider_name`` — threaded into :func:`coord.usage.parse_usage_from_log`
    so cost/token parsing uses the assignment's actual provider instead of
    always assuming claude. ``None`` (no record, or predates #324) falls back
    to the claude default, unchanged from before #1710.
    """
    from coord.state import update_assignment_cost, update_assignment_tokens  # noqa: PLC0415
    from coord.usage import parse_usage_from_log  # noqa: PLC0415

    cost: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    num_turns: int = 0
    provider_name = (record or {}).get("provider_name")

    log_path = entry.get("log_path")
    if log_path:
        try:
            parsed = parse_usage_from_log(Path(log_path), provider_name=provider_name)
            if parsed is not None:
                if parsed.total_cost_usd > 0:
                    cost = parsed.total_cost_usd
                # #546: also capture token counts from the same parse.
                input_tokens = parsed.input_tokens
                output_tokens = parsed.output_tokens
                cache_creation_tokens = parsed.cache_creation_tokens
                cache_read_tokens = parsed.cache_read_tokens
                # #2786: and the turn count, off the same `result` event.
                num_turns = parsed.num_turns
        except Exception as exc:  # noqa: BLE001
            log.debug(
                "_capture_cost: failed to parse log for %s: %s",
                transition.assignment_id, exc,
            )

    if cost is None:
        # Fall back to the live value the agent had at reap time.
        remote_cost = entry.get("total_cost_usd") or entry.get("cost_so_far")
        if remote_cost is not None:
            try:
                cost = float(remote_cost)
            except (TypeError, ValueError):
                cost = None

    # #667: token fallback — when the local log was absent/unreadable the
    # token counts are still 0.  The agent now includes them in the /status
    # completed entry, so read them from there.
    if input_tokens + output_tokens + cache_creation_tokens + cache_read_tokens == 0:
        try:
            input_tokens = int(entry.get("input_tokens") or 0)
            output_tokens = int(entry.get("output_tokens") or 0)
            cache_creation_tokens = int(entry.get("cache_creation_tokens") or 0)
            cache_read_tokens = int(entry.get("cache_read_tokens") or 0)
            num_turns = int(entry.get("num_turns") or 0)
        except (TypeError, ValueError):
            pass

    if cost is not None and cost > 0:
        try:
            update_assignment_cost(transition.assignment_id, cost)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "_capture_cost: failed to persist cost for %s: %s",
                transition.assignment_id, exc,
            )

    # #546/#2786: persist token counts + turns (best-effort; silent on
    # missing columns).
    if input_tokens + output_tokens + cache_creation_tokens + cache_read_tokens > 0:
        try:
            update_assignment_tokens(
                transition.assignment_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_creation_tokens=cache_creation_tokens,
                cache_read_tokens=cache_read_tokens,
                num_turns=num_turns,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "_capture_cost: failed to persist tokens for %s: %s",
                transition.assignment_id, exc,
            )


def _persist_review_verdict(assignment_id: str, verdict: str) -> None:
    """Store the parsed reviewer verdict on the review assignment row.

    #253: consumed by ``coord.merge_queue.has_approved_review`` so the merge
    gate can refuse to merge work whose review hasn't approved.  Best-effort;
    a DB error is logged and swallowed (the merge gate falls back to "no
    approval found" which is the safe answer).
    """
    if verdict not in ("approve", "request-changes"):
        return
    try:
        from coord import sql  # noqa: PLC0415
        from coord.db import get_connection  # noqa: PLC0415

        conn = get_connection()
        with conn:
            sql.execute(
                conn,
                "UPDATE assignments SET review_verdict = ? WHERE assignment_id = ?",
                (verdict, assignment_id),
            )
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "Failed to persist review_verdict for %s: %s", assignment_id, exc
        )


def _persist_review_findings(assignment_id: str, verdict: str, body: str) -> None:
    """#bounce: persist both verdict + findings body in one shot.

    Mirrors `_persist_review_verdict` (which we keep for callers that
    only have the verdict) but also caches the body so `coord bounce`
    can skip the slow HTTP log fetch.  Best-effort; a DB error is
    logged and swallowed.
    """
    if verdict not in ("approve", "request-changes"):
        return
    try:
        from coord.state import update_assignment_review_findings  # noqa: PLC0415

        update_assignment_review_findings(
            assignment_id, verdict=verdict, body=body,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "Failed to persist review_findings for %s: %s", assignment_id, exc
        )


def _fetch_raw_log_text_by_id(
    assignment_id: str, log_path: str | None, host: str | None,
) -> str | None:
    """Shared local-file-then-agent-fetch raw-text primitive.

    Tries *log_path* on the local filesystem first (cheap, no network); when
    that's absent or unreadable (the worker ran on a remote agent whose log
    isn't on this filesystem), falls back to fetching it via the agent's
    ``/logs/<id>`` endpoint at *host*. Returns ``None`` when neither source
    yields text — every caller here is best-effort by design.
    """
    if log_path:
        try:
            return Path(log_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    if host:
        try:
            resp = httpx.get(
                f"http://{host}:{AGENT_PORT}/logs/{assignment_id}",
                timeout=_agent_timeout(15.0),
            )
            resp.raise_for_status()
            return resp.text
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            log.debug("agent %s unreachable for /logs fetch: %s", host, exc)
            return None
        except (httpx.HTTPError, httpx.TimeoutException):
            return None
    return None


def _fetch_raw_log_text(transition: Transition, entry: dict) -> str | None:
    """Best-effort raw log text for #1956/#1348 diagnostics.

    Mirrors the local-file-then-agent-fetch fallback :func:`_try_parse_and_post_review`
    itself uses to PARSE the log, but returns the raw text instead — the
    diagnostic detectors (:func:`coord.review.detect_end_review_without_verdict`,
    :func:`coord.review.detect_unparsed_review_marker`) need the text the
    strict parser already rejected, not another parse attempt. Returns
    ``None`` on any I/O failure — diagnostics are best-effort by design and
    must never be the reason ``coord notify`` raises.
    """
    log_path = entry.get("log_path")
    host = _agent_host(transition.machine_name)
    return _fetch_raw_log_text_by_id(transition.assignment_id, log_path, host)


def capture_cost_and_tokens_for_assignment(
    assignment_id: str,
    *,
    log_path: str | None,
    host: str | None,
    provider_name: str | None = None,
) -> bool:
    """#2476/#3158: best-effort cost/token capture for ANY terminal
    assignment, local-log-first with a remote-agent-fetch fallback.

    Originally #2476's review-only repair (``_capture_cost_and_tokens_for_
    review``): ``post_transition``'s ``_capture_cost`` is the ONLY place
    cost/tokens get captured for a review that completes through the direct
    ``detect_transitions`` path, but the majority of review completions
    actually get their GitHub comment posted later, by
    :func:`post_orphaned_review_findings` (run_drain's step 5, which runs on
    every ~60s drain tick, not just as manual cleanup) — that function
    recovers the VERDICT but, until #2476, never captured cost/tokens, and
    once a row is marked ``notified``/``review_posted_at`` nothing ever
    revisits it.

    #3158 generalized it: the SAME gap — the daemon's passive reconcile tick
    capturing cost only opportunistically, from an agent-side entry that can
    evaporate before the tick observes it (``coord.reconcile._capture_cost_
    from_entry_best_effort``) — hits every assignment type, not just
    reviews; nothing here was actually review-specific. This is now also the
    engine behind ``coord backfill-cost`` (coord/commands/merge.py), the
    fleet-wide repair for that population.

    Mirrors :func:`_capture_cost`'s log-parse-then-persist logic (same
    :func:`coord.usage.parse_usage_from_log`, same
    ``update_assignment_cost``/``update_assignment_tokens`` writers) so this
    is not a new capture mechanism — just the existing one, reachable from
    more call sites. When a log is fully parsed (locally or via the agent's
    ``/logs/<id>``) and genuinely carries no cost, stamps
    ``cost_capture_state='unmeasured'`` via
    :func:`coord.state.mark_cost_unmeasured` (#3158's #1763-shaped tri-state:
    "un-measured" must stay distinguishable from "uncaptured", i.e. not yet
    even looked at) rather than leaving the row silently indistinguishable
    from one nobody has ever examined. Never raises; returns True iff
    something was persisted (a positive cost or tokens — NOT the unmeasured
    stamp alone, which callers don't need to react to).
    """
    from coord.state import (  # noqa: PLC0415
        mark_cost_unmeasured,
        update_assignment_cost,
        update_assignment_tokens,
    )
    from coord.usage import parse_usage_from_log  # noqa: PLC0415

    parsed = None
    if log_path:
        try:
            parsed = parse_usage_from_log(Path(log_path), provider_name=provider_name)
        except Exception as exc:  # noqa: BLE001
            log.debug(
                "capture_cost_and_tokens_for_assignment: local parse failed for %s: %s",
                assignment_id, exc,
            )
            parsed = None

    if parsed is None and host:
        text = _fetch_raw_log_text_by_id(assignment_id, None, host)
        if text:
            import tempfile  # noqa: PLC0415

            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".log", delete=True
                ) as tf:
                    tf.write(text)
                    tf.flush()
                    parsed = parse_usage_from_log(
                        Path(tf.name), provider_name=provider_name
                    )
            except Exception as exc:  # noqa: BLE001
                log.debug(
                    "capture_cost_and_tokens_for_assignment: remote parse failed "
                    "for %s: %s", assignment_id, exc,
                )
                parsed = None

    if parsed is None:
        return False

    wrote = False
    if parsed.total_cost_usd and parsed.total_cost_usd > 0:
        try:
            update_assignment_cost(assignment_id, parsed.total_cost_usd)
            wrote = True
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "capture_cost_and_tokens_for_assignment: failed to persist cost "
                "for %s: %s", assignment_id, exc,
            )
    else:
        # #3158: `parsed` is non-None only when a FULL log parse actually
        # completed (parse_usage_from_log returns None on a missing file,
        # a non-stream-json log, or an OSError) — so a zero cost here is a
        # genuine "nothing to capture", not "didn't look". Best-effort: a
        # failure here must not affect the token capture below.
        try:
            mark_cost_unmeasured(assignment_id)
        except Exception as exc:  # noqa: BLE001
            log.debug(
                "capture_cost_and_tokens_for_assignment: failed to mark "
                "unmeasured for %s: %s", assignment_id, exc,
            )

    token_total = (
        parsed.input_tokens + parsed.output_tokens
        + parsed.cache_creation_tokens + parsed.cache_read_tokens
    )
    if token_total > 0:
        try:
            update_assignment_tokens(
                assignment_id,
                input_tokens=parsed.input_tokens,
                output_tokens=parsed.output_tokens,
                cache_creation_tokens=parsed.cache_creation_tokens,
                cache_read_tokens=parsed.cache_read_tokens,
                num_turns=parsed.num_turns,
            )
            wrote = True
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "capture_cost_and_tokens_for_assignment: failed to persist "
                "tokens for %s: %s", assignment_id, exc,
            )

    return wrote


def _warn_missing_review_verdict(
    transition: Transition, entry: dict, diagnostic: list,
) -> None:
    """#1956: when a review's structured verdict could not be parsed, make it
    LOUD instead of silent — run the #1348/#1956 diagnostics against the raw
    log text and ``log.warning`` a recovery command.

    Before this, a review that reached ``END_REVIEW`` with a full body but
    no ``REVIEW_VERDICT:`` header (quadraui#533's live incident — grepping
    the raw log found the string exactly once, inside the briefing's own
    instructions, never in an assistant message) landed ``status="done"``
    with ``review_verdict IS NULL`` and nothing anywhere said so; the merge
    gate just read ``review_required`` forever. Appends whichever
    diagnostic fired (if any) to *diagnostic* so :func:`post_transition` can
    tailor the GitHub-visible completion comment too — the operator should
    not have to go spelunking in ``coord notify``'s own log to learn this.
    Best-effort throughout: a failure to even fetch the raw text is
    swallowed, matching this module's "never crash notify" contract.
    """
    from coord.review import (  # noqa: PLC0415
        detect_end_review_without_verdict,
        detect_unparsed_review_marker,
    )

    text = _fetch_raw_log_text(transition, entry)
    if not text:
        return
    aid = transition.assignment_id
    log_path = entry.get("log_path")
    recover_hint = (
        f"coord report-result --assignment {aid} "
        "--verdict <approve|request-changes> --verdict-source recovered "
        '--verdict-reason "<why>" --body-file <extracted-review.md>'
    )

    end_marker = detect_end_review_without_verdict(text, transcript_path=log_path)
    if end_marker is not None:
        log.warning(
            "review %s: reviewer wrote END_REVIEW but never emitted "
            "REVIEW_VERDICT: anywhere (#1956) — this is NOT a crashed/"
            "truncated session, the verdict is very likely recoverable "
            "from the transcript. Recover with:\n  %s\nExcerpt before "
            "END_REVIEW:\n%s",
            aid, recover_hint, end_marker.excerpt,
        )
        diagnostic.append(end_marker)
        return

    marker = detect_unparsed_review_marker(text, transcript_path=log_path)
    if marker is not None:
        log.warning(
            "review %s: a REVIEW_VERDICT: marker is present but malformed "
            "(#1348, detected word=%r) — the strict parser rejected it. "
            "Recover with:\n  %s",
            aid, marker.verdict_word, recover_hint,
        )
        diagnostic.append(marker)
        return

    log.debug(
        "review %s: no REVIEW_VERDICT:/END_REVIEW markers found at all — "
        "likely a crashed or truncated session, not a #1956/#1348 "
        "recoverable case",
        aid,
    )


def _try_parse_and_post_review(
    transition: Transition,
    record: dict,
    entry: dict,
    duration: float | None,
    *,
    _diagnostic: list | None = None,
) -> bool:
    """Parse reviewer findings from the log and post as a PR review or issue comment.

    Returns True if a review was successfully posted (either as a ``gh pr review``
    or as an issue comment when no PR number is available), False on any failure.
    Silently swallows all errors so callers can fall back gracefully.

    *_diagnostic* (#1956): optional out-parameter, mirroring
    ``coord.interactive``'s identically-shaped convention for #1348. When a
    list is supplied and the structured verdict cannot be parsed, whichever
    of :func:`coord.review.detect_end_review_without_verdict` /
    :func:`coord.review.detect_unparsed_review_marker` fires is appended to
    it, so the caller can tailor the fallback GitHub comment instead of a
    generic "could not be extracted" message every single time.
    """
    from coord.review import parse_review_from_log, parse_review_from_agent  # noqa: PLC0415

    log_path = entry.get("log_path")
    findings = None
    if log_path:
        try:
            findings = parse_review_from_log(log_path)
        except Exception as exc:  # noqa: BLE001
            log.warning("Failed to parse review log for %s: %s", transition.assignment_id, exc)

    # Local file unavailable (worker ran on a remote agent whose log isn't on
    # this filesystem) — fetch via the agent's /logs endpoint and parse the
    # same way. Agents never use gh; the coordinator pulls + posts.
    if findings is None:
        host = _agent_host(transition.machine_name)
        if host:
            try:
                findings = parse_review_from_agent(host, transition.assignment_id)
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "Failed to fetch review log from agent %s for %s: %s",
                    host, transition.assignment_id, exc,
                )

    if findings is None:
        if _diagnostic is not None:
            try:
                _warn_missing_review_verdict(transition, entry, _diagnostic)
            except Exception as exc:  # noqa: BLE001 — diagnostics must never crash notify
                log.debug(
                    "review %s: #1956 diagnostic itself failed: %s",
                    transition.assignment_id, exc,
                )
        return False

    # #253: persist the parsed verdict on the review assignment so the merge
    # gate can refuse to merge work whose review hasn't approved.  Independent
    # of auto_loop (which may be disabled in config).
    # #bounce: also persist the findings.body so `coord bounce` (and the
    # future per-stage display) can read it from the DB without re-fetching
    # the worker's full log.
    _persist_review_findings(
        transition.assignment_id, findings.verdict, findings.body
    )

    # #2468: claim the right to POST this review's findings before actually
    # posting them. `post_orphaned_review_findings` (the orphan sweep) reads
    # the identical "done review, review_posted_at IS NULL" candidate set
    # this function is reacting to, and used to race it: both callers could
    # see NULL and both post the byte-identical comment (the #2288 round-4
    # incident this closes). Losing the claim means another caller is
    # posting — or has already posted — these exact findings, so this call
    # must NOT fall through to the "could not post" fallback comment below;
    # return True (handled) rather than False (which the caller would read
    # as a parse failure and post yet another, differently-worded, comment).
    if not claim_review_post(transition.assignment_id):
        log.info(
            "#2468: lost the review-post claim for %s — another caller is "
            "posting (or already posted) these findings; skipping to avoid "
            "a duplicate GitHub comment",
            transition.assignment_id,
        )
        return True

    review_target = record.get("review_target")
    repo_github = record["repo_github"]

    # Determine whether review_target is a PR number (integer string) or a branch.
    pr_number: int | None = None
    if review_target:
        try:
            pr_number = int(review_target)
        except (ValueError, TypeError):
            pr_number = None

    # #248: prepend a machine-readable header so the TUI / coordinator can
    # surface the verdict + counts without re-ingesting the prose body.
    body_with_header = _attach_review_header(
        findings.body,
        verdict=findings.verdict,
        reviewer_machine=transition.machine_name,
        assignment_id=transition.assignment_id,
    )

    if pr_number is not None:
        try:
            github_ops.post_pr_review(repo_github, pr_number, findings.verdict, body_with_header)
            mark_review_posted(transition.assignment_id)
            return True
        except Exception as exc:  # noqa: BLE001
            # GitHub rejects self-reviews (same user who opened the PR can't
            # review it via the API). Log the actual error and fall through to
            # post the findings as an issue comment instead of silently failing.
            log.warning(
                "Failed to post PR review for %s PR#%s via gh: %s — "
                "falling back to issue comment",
                transition.assignment_id, pr_number, exc,
            )
            # Fall through to the issue-comment path below.

    # No PR number available, or gh pr review was rejected — post findings as
    # an issue comment so they are never silently lost.
    verdict_label = "✅ Approved" if findings.verdict == "approve" else "⚠️ Changes Requested"
    if pr_number is not None:
        preamble = (
            f"*Reviewer findings could not be posted directly to PR #{pr_number} "
            f"(gh pr review was rejected — likely a self-review restriction). "
            f"Findings are reproduced here.*"
        )
    else:
        preamble = (
            "*Reviewer could not post directly to a PR (no PR number available). "
            "Findings are reproduced here.*"
        )
    body = (
        f"## Review Complete — {verdict_label}\n\n"
        f"{preamble}\n\n"
        f"{body_with_header}"
    )
    try:
        github_ops.post_issue_comment(repo_github, transition.issue_number, body)
        mark_review_posted(transition.assignment_id)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "Failed to post review comment for %s: %s", transition.assignment_id, exc
        )
        # #2468: both post attempts (gh pr review, then this issue-comment
        # fallback) failed — release the claim so a later retry (another
        # `coord notify` pass, or `post_orphaned_review_findings`) isn't
        # permanently blocked from posting these findings at all.
        release_review_post_claim(transition.assignment_id)
        return False


def _attach_review_header(
    body: str,
    *,
    verdict: str,
    reviewer_machine: str | None = None,
    assignment_id: str | None = None,
) -> str:
    """#248: prepend the machine-readable header line to a review *body*.

    Counts come from `authoritative_review_counts` — the same
    marker-first-then-prose read `classify_blocking_evidence` uses
    internally for the #476 override gate (#3833 "one question, one
    answer"). Reading counts any other way here would let this header,
    which the TUI badge and coordinator sessions treat as the audit trail
    for what the gate decided, disagree with the gate itself. The header
    always carries the verdict; counts/identity fields are omitted when
    unavailable.

    `reuse` (#4174) comes from `count_reuse_findings` instead, not from
    `authoritative_review_counts` — it is an independent prose scan for
    "duplicates X at file:line" findings, not part of the blocking/
    nonblocking/nits attestation that function's "one question, one
    answer" contract covers, so adding it here does not touch that read.
    """
    from coord.review import (  # noqa: PLC0415 — local import keeps import graph clean
        authoritative_review_counts, count_reuse_findings, format_review_header,
    )
    blocking, nonblocking, nits = authoritative_review_counts(
        body, assignment_id=assignment_id,
    )
    header = format_review_header(
        verdict=verdict,
        reviewer_machine=reviewer_machine,
        assignment_id=assignment_id,
        blocking=blocking,
        nonblocking=nonblocking,
        nits=nits,
        reuse=count_reuse_findings(body),
    )
    return f"{header}\n\n{body}"


def _try_parse_and_post_plan(
    transition: Transition,
    record: dict,
    entry: dict,
    duration: float | None,
) -> bool:
    """Try to parse a WorkerPlan from the worker log and post it to GitHub.

    Returns True if a plan comment was successfully posted, False otherwise.
    Silently swallows all errors so callers can fall back gracefully.
    """
    from coord.plan_parser import parse_plan_from_log, parse_plan_from_agent  # noqa: PLC0415

    log_path = entry.get("log_path")
    worker_plan = None
    if log_path:
        try:
            worker_plan = parse_plan_from_log(log_path)
        except Exception as exc:  # noqa: BLE001
            log.warning("Failed to parse plan log for %s: %s", transition.assignment_id, exc)

    # Local log unavailable (worker ran on a remote agent — entry.log_path
    # is the agent's filesystem path, not the coordinator's).  Mirror the
    # review path: fall back to the agent's /logs/<id> endpoint.  Without
    # this, every remote-agent plan got posted as a generic "completion"
    # comment and the structured plan was lost (we hit this on quadraui#264).
    if worker_plan is None or worker_plan.is_empty():
        host = _agent_host(transition.machine_name)
        if host:
            try:
                worker_plan = parse_plan_from_agent(host, transition.assignment_id)
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "Failed to fetch plan log from agent %s for %s: %s",
                    host, transition.assignment_id, exc,
                )

    if worker_plan is None or worker_plan.is_empty():
        return False

    try:
        body = format_plan(
            assignment_id=transition.assignment_id,
            machine_name=transition.machine_name,
            repo_name=transition.repo_name,
            issue_number=transition.issue_number,
            plan=worker_plan,
            duration_seconds=duration,
        )
        github_ops.post_issue_comment(
            record["repo_github"], transition.issue_number, body
        )
        # Cache the parsed plan in the state directory.
        save_plan(transition.assignment_id, worker_plan.to_dict())
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to post plan comment for %s: %s", transition.assignment_id, exc)
        return False

    return True


def _capture_claude_session_id(transition: Transition, entry: dict) -> None:
    """#315: persist the worker's claude session ID to the coordinator DB.

    The agent captures this from the ``system.init`` event in the worker log
    and includes it in the ``/status`` response.  Once stored in the DB,
    ``coord chat-continue`` can read it and pass ``--resume <id>`` to the
    next worker so it loads the prior conversation.  Best-effort; a missing
    ID just means chat-continue will refuse with a clear error.
    """
    session_id = entry.get("claude_session_id")
    if not isinstance(session_id, str) or not session_id:
        return
    try:
        from coord.state import update_assignment_claude_session_id  # noqa: PLC0415
        update_assignment_claude_session_id(transition.assignment_id, session_id)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "_capture_claude_session_id: failed for %s: %s",
            transition.assignment_id, exc,
        )


def _capture_workflow_phases(transition: Transition, entry: dict) -> None:
    """#4234: persist a workflow-mode leg's phase records / fallback reason
    to the coordinator's own board DB.

    ``coord.agent.AgentServer`` tracks ``workflow_phases``/
    ``mode_degraded_reason`` on the ``AgentAssignment`` itself and exposes
    them read-only via ``/status`` (``entry`` here) — mirroring
    ``claude_session_id`` above — rather than calling
    ``coord.state.record_workflow_phase``/``record_mode_degraded`` from
    inside the agent process. Those writers resolve ``assignment_id``
    against the LOCAL board DB; the agent is not the board (only the
    coordinator, running this function, is), so this runs here, at the
    same completion-transition moment ``_capture_claude_session_id`` does.
    Best-effort throughout; one bad phase/entry never blocks the rest.
    """
    from coord.models import PhaseRecord  # noqa: PLC0415
    from coord.state import record_mode_degraded, record_workflow_phase  # noqa: PLC0415

    phases = entry.get("workflow_phases")
    if isinstance(phases, list):
        for raw in phases:
            if not isinstance(raw, dict):
                continue
            try:
                record_workflow_phase(transition.assignment_id, PhaseRecord.from_dict(raw))
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "_capture_workflow_phases: failed to record a phase for %s: %s",
                    transition.assignment_id, exc,
                )

    degraded_reason = entry.get("mode_degraded_reason")
    if isinstance(degraded_reason, str) and degraded_reason:
        try:
            record_mode_degraded(transition.assignment_id, degraded_reason)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "_capture_workflow_phases: failed to record the degraded reason for %s: %s",
                transition.assignment_id, exc,
            )


# #3314: how long a still-missing claude_session_id stays worth retrying.
# The agent's own live /status response only reports a session id for an
# assignment it still remembers — bounded so `retry_pending_claude_session_id_
# captures` doesn't keep spending an HTTP round-trip per candidate machine on
# a row whose window of recoverability (see that function's docstring) has
# long since closed.
CLAUDE_SESSION_ID_RETRY_WINDOW_SECONDS = 30 * 60


def retry_pending_claude_session_id_captures(config: Config) -> list[str]:
    """#3314: re-poll agents for a ``claude_session_id`` that
    :func:`_capture_claude_session_id` missed at completion-transition time.

    That function gets exactly ONE look at an assignment's agent-status
    entry — the single poll that ``detect_transitions`` first observes it
    transitioning to a terminal state. ``post_transition`` then marks the
    assignment notified, which removes it from every future poll's
    candidate set — so a session id the agent hadn't finished capturing
    *yet* at that exact instant (a timing/ordering race between the
    worker's process reap and the agent's own log-tail parse, landing on
    some machines far more often than others — see #3314's own repro) was
    silently dropped and never retried, even though the agent's live
    ``/status`` would go on to report it correctly a poll or two later.

    This mirrors the identical fallback ``coord chat-continue`` already
    falls back to when its DB read comes back NULL
    (``coord/commands/dispatch.py``): re-query the agent's live ``/status``
    for the specific assignment IDs still missing one, and persist whatever
    it reports now. Grouped by machine so a fleet with many candidates on
    one host still costs one ``/status`` call per host, not one per row.

    Best-effort and silent on any single-machine failure — this is pure
    local bookkeeping (no GitHub post, no new dispatch), safe to call every
    pass. Returns the list of assignment IDs captured this pass, for tests.
    """
    from coord.state import (  # noqa: PLC0415
        list_assignments_missing_claude_session_id,
        update_assignment_claude_session_id,
    )

    pending = list_assignments_missing_claude_session_id(
        max_age_seconds=CLAUDE_SESSION_ID_RETRY_WINDOW_SECONDS,
    )
    if not pending:
        return []

    by_machine: dict[str, set[str]] = {}
    for row in pending:
        by_machine.setdefault(row["machine_name"], set()).add(row["assignment_id"])

    machines_by_name = {m.name: m for m in config.machines}
    captured: list[str] = []
    for machine_name, wanted in by_machine.items():
        machine = machines_by_name.get(machine_name)
        if machine is None:
            continue
        try:
            status = _agent_status(machine.host)
            if status is None:
                continue
            for bucket in ("completed", "active"):
                for entry in status.get(bucket, []):
                    aid = entry.get("id")
                    if aid not in wanted:
                        continue
                    session_id = entry.get("claude_session_id")
                    if not isinstance(session_id, str) or not session_id:
                        continue
                    update_assignment_claude_session_id(aid, session_id)
                    captured.append(aid)
                    wanted.discard(aid)
        except Exception as exc:  # noqa: BLE001 — one bad machine must not sink the rest
            log.warning(
                "retry_pending_claude_session_id_captures: failed for machine %s: %s",
                machine_name, exc,
            )
            continue
    return captured


def post_transition(transition: Transition, record: dict, entry: dict) -> None:
    """Post the GitHub comment for one transition and mark it notified."""
    started = entry.get("started_at")
    finished = entry.get("finished_at")
    duration = (finished - started) if (started and finished) else None
    # #208: capture worker cost as soon as the assignment completes — the
    # value is in the worker's final stream-json result event and would
    # otherwise be lost when the agent prunes the log.  Best-effort:
    # local log → remote agent entry → skip.
    _capture_cost(transition, entry, record)
    # #252: capture the worker-emitted SMOKE_TESTS block at the same
    # moment so the TUI can render it under the Test stage.  Same
    # best-effort discipline — failure is silent.
    _capture_smoke_tests(transition, entry)
    # #874: capture the worker's ### Summary prose block at the same moment
    # so the board has a durable, queryable summary field.  Best-effort.
    _capture_completion_summary(transition, entry)
    # #3676: file any `BLOCKED_ON_UPSTREAM` cross-repo gap the worker named
    # in its final message, link it, and block the queue row on it.
    # Idempotent (a replayed transition files nothing new) and best-effort.
    _capture_upstream_gaps(transition, entry, record)
    # #315: persist the worker's claude session ID so chat-continue can
    # pass --resume to the next worker.  Best-effort; silent on failure.
    _capture_claude_session_id(transition, entry)
    # #4234: persist a workflow-mode leg's own phase records / fallback
    # reason — the agent only ever holds these in-memory, exposed via
    # `/status` like `claude_session_id` above.  Best-effort; silent on
    # failure.
    _capture_workflow_phases(transition, entry)
    common = dict(
        assignment_id=transition.assignment_id,
        machine_name=transition.machine_name,
        repo_github=record["repo_github"],
        repo_name=transition.repo_name,
        issue_number=transition.issue_number,
        duration_seconds=duration,
        log_path=entry.get("log_path"),
    )
    assignment_type = record.get("type", "work")
    if assignment_type == "smoke" and not record.get("review_of_assignment_id"):
        # `coord smoke run-leg` (#4147): a standalone diagnostic Test-stage
        # leg with no GitHub issue and no parent work row — every normal
        # `type="smoke"` row carries a `review_of_assignment_id` (it is a
        # fan-out child of `dispatch_smoke`); this is the one case that
        # doesn't, so it must be recognized and recorded here, before the
        # `issue_number == 0` branch below sends it down the generic
        # "no real issue" path with no verdict ever written, and before the
        # ordinary `assignment_type == "smoke"` branches further down (both
        # gated on a `review_of_assignment_id` parent this leg doesn't have).
        if transition.event in (EVENT_COMPLETION, EVENT_FAILURE):
            _record_standalone_smoke_leg_verdict(transition, entry)
        from coord.failure_class import (  # noqa: PLC0415
            resolve_terminal_failure_reason,
        )

        _failure_reason = resolve_terminal_failure_reason(entry)
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
            failure_reason=_failure_reason,
            exit_code=transition.exit_code,
        )
        return
    if transition.issue_number == 0:
        # #3039: issue_number=0 is the established "no GitHub issue" sentinel
        # (see coord/milestone_chat.py:524, coord/refine_chat.py:439,
        # coord/new_issue_chat.py) — a board-level chat (decomposition-chat
        # against a portal submission, a brand-new milestone/issue draft,
        # board-level refinement) has no real issue to comment on, and the
        # TUI routes these rows to a Board Chat tab rather than an issue
        # thread. `gh issue comment 0` always fails (GraphQL "Could not
        # resolve to an issue or pull request with the number of 0"), so
        # posting must be skipped entirely rather than retried — record the
        # notification locally only, same as the milestone-chat/refinement
        # no-post branch below (which happens to also apply here, but not
        # every type=="refinement" row is issue_number==0, so this check
        # must stand on its own rather than folding into that allowlist).
        #
        # Non-blocking #3039 follow-up: thread the same failure-reason/
        # exit-code pair every other EVENT_FAILURE branch in this function
        # carries (see the identical helper call a few branches down) so an
        # EVENT_FAILURE sentinel row doesn't land as `status='failed'` with
        # both columns null — `mark_notified` only applies them on an
        # EVENT_FAILURE-flavoured write, so passing them unconditionally is
        # a no-op for every other event.
        from coord.failure_class import (  # noqa: PLC0415
            resolve_terminal_failure_reason,
        )

        _failure_reason = resolve_terminal_failure_reason(entry)
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
            failure_reason=_failure_reason,
            exit_code=transition.exit_code,
        )
        return
    if transition.event == EVENT_COMPLETION and assignment_type in (
        "refinement",
        "milestone-chat",
    ):
        # #315: refinement chat turns are developer-side conversation — do NOT
        # post completion comments to GitHub.  Each turn would spam the issue
        # with identical "assignment completed" noise.  We still capture cost,
        # smoke tests, and session ID above; just skip the GitHub post.
        # #770: milestone-chat is dispatched AGAINST the tracking issue
        # itself (unlike refinement's target issue, this one is the live
        # planning document a human reads) — a generic completion comment on
        # every conversational turn would be even noisier here. The
        # meaningful GitHub-visible effect is the tracking issue's body
        # update via `coord milestone write-order`, not a completion comment.
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
        )
    elif transition.event == EVENT_COMPLETION and assignment_type == "plan":
        # For plan assignments, post the structured plan comment.  Fall back
        # to a standard completion comment if the log can't be parsed.
        posted = _try_parse_and_post_plan(transition, record, entry, duration)
        if not posted:
            post_completion(exit_code=transition.exit_code or 0, **common)
        mark_notified(
            transition.assignment_id,
            EVENT_PLAN if posted else EVENT_COMPLETION,
            branch=entry.get("branch"),
        )
    elif (
        transition.event == EVENT_COMPLETION
        and assignment_type == "review"
        and is_size_triage_review_target(record.get("review_target"))
    ):
        # #3971: a size-triage leg (`coord.decomposition_chat.
        # dispatch_size_triage_review`) is dispatched as `type="review"`
        # ONLY to reuse `coord.agent`'s CLI-enforced read-only deny-list for
        # that type (see that function's own comment) — it is never a real
        # code review, has no PR to review, and (per its own briefing) never
        # emits REVIEW_VERDICT/END_REVIEW. Before this branch existed, the
        # generic `assignment_type == "review"` arm below tried to extract
        # findings from a `SIZE_TRIAGE_VERDICT`-shaped log, failed, and
        # posted "Review assignment completed but findings could not be
        # extracted" to the issue (quadraui#2304, 2026-11-10 UTC) — a
        # confusing, actionable-looking comment about a leg that already
        # posts no comment at all by design (`dispatch_size_triage_review`'s
        # own docstring). `coord.dispatch.enforce_preflight_guard` is what
        # actually consumes this leg's verdict (fetching and parsing the
        # raw log itself the next time it runs) — nothing here needs to.
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
        )
    elif transition.event == EVENT_COMPLETION and assignment_type == "review":
        # For review assignments, parse the structured findings and post as a
        # PR review (or issue comment when no PR number is available).  Fall
        # back to a plain completion comment noting the parse failure — #1956:
        # tailored per-diagnostic instead of one generic message, so an
        # operator reading GitHub (not `coord notify`'s own log) can ALSO see
        # that a verdict is recoverable, not just that parsing failed.
        _diag: list = []
        posted = _try_parse_and_post_review(
            transition, record, entry, duration, _diagnostic=_diag,
        )
        if not posted:
            from coord.review import EndReviewWithoutVerdict  # noqa: PLC0415

            if _diag and isinstance(_diag[0], EndReviewWithoutVerdict):
                fallback_summary = (
                    "Review assignment completed and the reviewer wrote END_REVIEW, "
                    "but never emitted the machine-readable REVIEW_VERDICT: header "
                    "(#1956) — this is NOT a crashed/truncated session, the verdict "
                    "is very likely recoverable from the transcript. Recover with: "
                    f"`coord report-result --assignment {transition.assignment_id} "
                    "--verdict <approve|request-changes> --verdict-source recovered "
                    '--verdict-reason "<why>" --body-file <extracted-review.md>`.'
                )
            elif _diag:
                fallback_summary = (
                    "Review assignment completed but a REVIEW_VERDICT: marker in "
                    "the worker log was malformed and could not be parsed (#1348) "
                    "— the verdict is likely still recoverable from the transcript. "
                    "Recover with: "
                    f"`coord report-result --assignment {transition.assignment_id} "
                    "--verdict <approve|request-changes> --verdict-source recovered "
                    '--verdict-reason "<why>" --body-file <extracted-review.md>`.'
                )
            else:
                fallback_summary = (
                    "Review assignment completed but findings could not be extracted "
                    "from the worker log. The reviewer may not have produced the "
                    "expected structured output (REVIEW_VERDICT / REVIEW_BODY / END_REVIEW)."
                )
            post_completion(
                exit_code=transition.exit_code or 0,
                summary=fallback_summary,
                **common,
            )
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
        )
    elif transition.event == EVENT_COMPLETION and assignment_type == "conflict-fix":
        post_completion(exit_code=transition.exit_code or 0, **common)
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
        )
        # Re-enqueue the parent merge entry so the next `coord merge` retries.
        # This mirrors the reconcile() path — whichever runs first wins.
        #
        # #2565: a `claude -p` conflict-fix worker ends its turn the same
        # way (exit 0 / EVENT_COMPLETION here) whether it actually resolved
        # the conflict or judged it SEMANTIC and gave up with a STUCK line —
        # it has no way to set its own exit code, so this branch previously
        # treated every clean completion as a resolved conflict and reset
        # the entry to PENDING regardless. `coord notify` is the routinely-
        # scheduled path (unlike the full `reconcile()`, which only
        # `coord resume` calls), so this was the operationally dominant
        # place the bug bit. Read the worker's own `coord:conflict=semantic`
        # marker from its transcript first — mirrors
        # `coord.reconcile._on_conflict_fix_done` — and downgrade to
        # `succeeded=False` when it's present, so the entry lands on the
        # same HUMAN_REQUIRED/escalation outcome a reported failure would,
        # instead of silently retrying the identical, already-diagnosed
        # conflict.
        # #3349 review: the same clean-exit ambiguity applies to a
        # stale-rebase dispatch (`dispatch_conflict_fix(..., stale_rebase=
        # True)`, used for `merge_gate_checks_stale`) — its briefing tells
        # the worker to stop and NOT push when the rebase isn't content-
        # preserving, which ends the turn just as cleanly as a resolved
        # rebase does. Check for `STALE_REBASE_MISMATCH_MARKER` alongside
        # the SEMANTIC marker (mutually exclusive per dispatch, so only
        # checked when semantic is False) and downgrade `succeeded` the
        # same way, without routing it through the SEMANTIC tier-2
        # escalation path — see `coord.reconcile.on_conflict_fix_done`'s
        # `stale_rebase_mismatch` docstring for why that's a separate arm.
        # #3462: a patch-id mismatch alone doesn't distinguish a real
        # overlap from a branch whose content already landed on the target
        # through another change — check `ALREADY_UPSTREAM_MARKER` first
        # (mutually exclusive with the plain mismatch marker, so only
        # checked when semantic is False too) and route it to its own
        # `already_upstream` arm, which never escalates to the ordinary
        # conflict-fix path and never says "genuine content conflict".
        # #3522: the same clean-exit ambiguity applies to a reword-commit
        # dispatch (`dispatch_conflict_fix(..., reword_commit=True)`, used
        # for `issue_resolution_closing_keyword_in_commit`) — its briefing
        # tells the worker to stop and NOT push when the rewrite isn't
        # content-preserving. Check `REWORD_MISMATCH_MARKER` last (mutually
        # exclusive with the other three, so only checked when none of them
        # fired) and route it to its own `reword_mismatch` arm, which — like
        # `already_upstream` — never escalates to the ordinary conflict-fix
        # path (that worker's broader content-touching authorization is
        # exactly what this narrow dispatch was scoped to avoid).
        parent_id = record.get("review_of_assignment_id")
        if parent_id:
            from coord.conflict_fix import (  # noqa: PLC0415
                detect_already_upstream,
                detect_reword_mismatch,
                detect_semantic_conflict,
                detect_stale_rebase_mismatch,
            )
            from coord.reconcile import on_conflict_fix_done  # noqa: PLC0415

            log_path = entry.get("log_path")
            host = _agent_host(transition.machine_name)
            try:
                semantic = detect_semantic_conflict(
                    log_path=log_path,
                    host=host,
                    assignment_id=transition.assignment_id,
                )
            except Exception:  # noqa: BLE001 — best-effort, never break notify
                semantic = False

            # #3462: check the already-upstream marker BEFORE the plain
            # mismatch marker — they're mutually exclusive per dispatch, but
            # an already-upstream verdict must win the framing (superseded,
            # not "genuine conflict") whenever both would otherwise apply.
            already_upstream = False
            stale_rebase_mismatch = False
            reword_mismatch = False
            if not semantic:
                try:
                    already_upstream = detect_already_upstream(
                        log_path=log_path,
                        host=host,
                        assignment_id=transition.assignment_id,
                    )
                except Exception:  # noqa: BLE001
                    already_upstream = False
                if not already_upstream:
                    try:
                        stale_rebase_mismatch = detect_stale_rebase_mismatch(
                            log_path=log_path,
                            host=host,
                            assignment_id=transition.assignment_id,
                        )
                    except Exception:  # noqa: BLE001
                        stale_rebase_mismatch = False
                    if not stale_rebase_mismatch:
                        try:
                            reword_mismatch = detect_reword_mismatch(
                                log_path=log_path,
                                host=host,
                                assignment_id=transition.assignment_id,
                            )
                        except Exception:  # noqa: BLE001
                            reword_mismatch = False

            stuck_summary: str | None = None
            board = None
            config = None
            if semantic:
                progress = entry.get("progress") or {}
                stuck_summary = progress.get("stuck")
                if not stuck_summary and log_path:
                    try:
                        from coord.progress import parse_progress  # noqa: PLC0415
                        stuck_summary = parse_progress(log_path).stuck
                    except Exception:  # noqa: BLE001
                        stuck_summary = None
                # Board/config are only needed to attempt the #1291
                # escalated retry — load them lazily, and only for this rare
                # give-up path, so the overwhelming common case (no marker,
                # a real fix) pays no extra cost.
                try:
                    from coord.board_service import read_board  # noqa: PLC0415
                    from coord.config import load as _load_config  # noqa: PLC0415
                    board = read_board()
                    config = _load_config()
                except Exception:  # noqa: BLE001
                    board, config = None, None
            elif already_upstream:
                # #3462: no escalation dispatch happens for this verdict
                # (it's not a conflict), so board/config aren't strictly
                # needed — but grab the stuck summary the same way so
                # `on_conflict_fix_done`'s HUMAN_REQUIRED text is specific.
                progress = entry.get("progress") or {}
                stuck_summary = progress.get("stuck")
                if not stuck_summary and log_path:
                    try:
                        from coord.progress import parse_progress  # noqa: PLC0415
                        stuck_summary = parse_progress(log_path).stuck
                    except Exception:  # noqa: BLE001
                        stuck_summary = None
            elif stale_rebase_mismatch:
                # #3444: board/config ARE needed here now — a stale-rebase
                # mismatch escalates to the ORDINARY conflict-fix path
                # (`_try_ordinary_escalation_after_stale_mismatch`) inside
                # `on_conflict_fix_done`, not straight to HUMAN_REQUIRED.
                # Without them that escalation call returns `None`
                # immediately and this — the operationally dominant path,
                # per the comment above — would reproduce #3444's exact bug
                # on every stale-rebase-mismatch it sees.
                progress = entry.get("progress") or {}
                stuck_summary = progress.get("stuck")
                if not stuck_summary and log_path:
                    try:
                        from coord.progress import parse_progress  # noqa: PLC0415
                        stuck_summary = parse_progress(log_path).stuck
                    except Exception:  # noqa: BLE001
                        stuck_summary = None
                try:
                    from coord.board_service import read_board  # noqa: PLC0415
                    from coord.config import load as _load_config  # noqa: PLC0415
                    board = read_board()
                    config = _load_config()
                except Exception:  # noqa: BLE001
                    board, config = None, None
            elif reword_mismatch:
                # #3522: no escalation dispatch happens for this verdict
                # either (see the module-level comment above), so board/
                # config aren't strictly needed — but grab the stuck summary
                # the same way so `on_conflict_fix_done`'s HUMAN_REQUIRED
                # text is specific.
                progress = entry.get("progress") or {}
                stuck_summary = progress.get("stuck")
                if not stuck_summary and log_path:
                    try:
                        from coord.progress import parse_progress  # noqa: PLC0415
                        stuck_summary = parse_progress(log_path).stuck
                    except Exception:  # noqa: BLE001
                        stuck_summary = None
            # The plain "no marker" case (board/config still None here)
            # gets no eager load, unlike the three arms above — it's the
            # overwhelming common case, and a head-unmoved redispatch (the
            # one thing that would need a board) loads it lazily itself;
            # see `coord.reconcile._try_ordinary_escalation_after_head_
            # unmoved`'s docstring.

            on_conflict_fix_done(
                parent_assignment_id=parent_id,
                fix_assignment_id=transition.assignment_id,
                machine_name=transition.machine_name,
                succeeded=not semantic
                and not already_upstream
                and not stale_rebase_mismatch
                and not reword_mismatch,
                semantic=semantic,
                already_upstream=already_upstream,
                stale_rebase_mismatch=stale_rebase_mismatch,
                reword_mismatch=reword_mismatch,
                board=board,
                config=config,
                stuck_summary=stuck_summary,
                fix_log_path=log_path,
                fix_agent_host=host,
            )
            if semantic and board is not None:
                try:
                    from coord.board_service import write_board  # noqa: PLC0415
                    write_board(board)
                except Exception:  # noqa: BLE001
                    log.exception(
                        "notify: failed to persist board after semantic "
                        "conflict-fix escalation for %s",
                        transition.assignment_id,
                    )
    elif transition.event == EVENT_COMPLETION and assignment_type == "smoke":
        # #1021: propagate the headless smoke result to the parent work row's
        # Test verdict so the merge gate is satisfied automatically. #2244:
        # the RESULT is the worker's `SMOKE:` marker, not its exit code.
        post_completion(exit_code=transition.exit_code or 0, **common)
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
        )
        _release_smoke_dispatch_claim_for_leg(transition.assignment_id)
        parent_id = record.get("review_of_assignment_id")
        if parent_id:
            # Guard: only auto-certify when the issue's test-mode is "auto"
            # or unset (no label).  A "smoke" label means the TUI offers an
            # interactive smoke agent — do NOT auto-certify here.
            from coord.state import get_issue_test_mode  # noqa: PLC0415
            test_mode = get_issue_test_mode(
                transition.repo_name, transition.issue_number
            )
            if test_mode != "smoke":
                # #3182: a capability-partition fan-out leg is identified by
                # its own `issue_title` tag (`coord.smoke.smoke_leg_issue_
                # title`) — it self-records onto ITS OWN row, never straight
                # onto the shared parent (two concurrent legs racing to
                # overwrite the same row is exactly the #1797 shape), then
                # every leg's verdict is folded into the parent's aggregate.
                leg_caps = smoke_leg_capabilities(record.get("issue_title"))
                if leg_caps is not None:
                    _record_smoke_verdict(
                        transition, entry, transition.assignment_id,
                    )
                    finalize_smoke_fanout(parent_id)
                else:
                    _record_smoke_verdict(transition, entry, parent_id)
    elif transition.event == EVENT_FAILURE and assignment_type == "smoke":
        # #1605: the Test-stage WORKER itself died (a dead agent, a killed
        # process group, a terminal API error — anything short of the
        # worker actually printing `SMOKE: pass`/`SMOKE: fail`) without ever
        # producing a verdict. Mirrors the EVENT_COMPLETION branch above
        # (#1021) but for the terminal-FAILED case that branch never
        # covered: before this, a failed smoke row left the parent's
        # `test_state` at whatever `dispatch_smoke` set it to (almost always
        # `"running"`, #1426) — forever, since no gate ever resolves
        # `"running"` on its own. That is the #1598 incident: a smoke worker
        # died on a terminal API error and the issue was permanently
        # stranded with the board reporting a plausible in-progress state.
        # #1797: `push_failure_reason` is the same column too — see the
        # identical `or` chain in `coord.reconcile.reconcile_completed_assignments`.
        # #2131: `spend_ceiling_reason` is the same column again — the
        # per-leg spend ceiling killed the worker. It must reach `error=`
        # below as well as `mark_notified`, so the GitHub failure comment
        # says "spend ceiling" instead of leaving an operator to guess why a
        # leg died mid-task. Mutually exclusive with the other three (see
        # `coord.reconcile.reconcile_completed_assignments`).
        # #2316: `truncation_reason` is the same column again — the worker's
        # output-token ceiling cut it off before it committed anything. It
        # must reach `error=` below too, so the GitHub failure comment reads
        # "the model was cut off at its output limit before writing
        # anything" instead of the misleading "exited cleanly but pushed 0
        # commits" the #448 ADVISORY default would otherwise have produced.
        # Mutually exclusive with the other four (see
        # `coord.reconcile.reconcile_completed_assignments`).
        # #2638: `runtime_ceiling_reason`/`host_sleep_reason` are the same
        # column again — a suspended/asleep host killed the leg. Must reach
        # `error=` below too, so the GitHub failure comment says "runtime
        # ceiling" / "host sleep detected" instead of leaving the operator to
        # `journalctl | grep suspend`. Mutually exclusive with the other five
        # (see `coord.reconcile.reconcile_completed_assignments`).
        # #4537 review: falls back to `entry.get("error")` (via
        # `resolve_terminal_failure_reason`) when none of the seven
        # `_reap`-stamped columns fired — the shape of a leg that never
        # spawned a worker at all, including #4536's worktree-collision
        # refusal (`AgentServer.assign`'s except-clause sets `error` to the
        # same collision text it sets `worktree_collision_reason` to).
        # Without this fallback, `_failure_reason` below is `None` for a
        # collision-refused leg, `propagate_smoke_terminal_failure`'s
        # `classify_failure` call never sees the collision text, and the
        # #3705 silent-death branch misreads the refusal as an environmental
        # death — exactly incident 1 (claude-coordinator#4513): three
        # collision refusals burned the whole `ENVIRONMENTAL_SMOKE_RETRY_
        # BUDGET` and parked the row. `coord.reconcile.
        # reconcile_completed_assignments` resolves the same way — this
        # shares that helper so whichever surface observes the terminal
        # failure first answers the same question the same way.
        from coord.failure_class import (  # noqa: PLC0415
            resolve_terminal_failure_reason,
        )

        _failure_reason = resolve_terminal_failure_reason(entry)
        post_failure(
            exit_code=transition.exit_code,
            error=entry.get("error") or _failure_reason or "",
            **common,
        )
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
            failure_reason=_failure_reason,
            exit_code=transition.exit_code,
        )
        _release_smoke_dispatch_claim_for_leg(transition.assignment_id)
        parent_id = record.get("review_of_assignment_id")
        if parent_id:
            from coord.reconcile import (  # noqa: PLC0415
                propagate_smoke_terminal_failure,
            )
            # #3182: same self-record-then-fold split as the EVENT_COMPLETION
            # branch above — a crashed fan-out leg resolves onto ITS OWN row,
            # never straight onto the shared parent. #3315 review: `parent_id`
            # is passed too, as `fanout_parent_id`, so the environmental
            # retry budget is tracked on the PERSISTENT parent row rather
            # than this leg's own fresh one — see `propagate_smoke_terminal_
            # failure`'s `fanout_parent_id` docstring for why a leg-scoped
            # tally could never reach the budget (a fresh leg id is minted
            # every fan-out round, so it would always read as zero).
            leg_caps = smoke_leg_capabilities(record.get("issue_title"))
            if leg_caps is not None:
                # #3333: `entry["status"] == "cancelled"` is the agent's own
                # marker for an operator `coord stop` (coord.agent.CANCELLED)
                # — distinguishes "this leg should not exist" from a genuine
                # crash/test failure, so `propagate_smoke_terminal_failure`
                # can protect a still-live/already-passed sibling partition
                # from a false aggregate failure instead of folding this
                # leg's cancellation straight into the parent's verdict.
                # #3705: `exit_code` is the deciding evidence for the
                # silent-death branch — a leg that actually ran and exited
                # non-zero is a genuine work failure even with no classified
                # reason text, while a leg whose process left no exit status
                # at all is the #1605 class that gets a bounded retry. Same
                # forwarding as `coord.reconcile`'s own call site, so both
                # surfaces answer "silent or genuine?" identically.
                propagate_smoke_terminal_failure(
                    parent_assignment_id=transition.assignment_id,
                    failure_reason=_failure_reason,
                    fanout_parent_id=parent_id,
                    operator_cancelled=entry.get("status") == "cancelled",
                    exit_code=transition.exit_code,
                )
                finalize_smoke_fanout(parent_id)
            else:
                propagate_smoke_terminal_failure(
                    parent_assignment_id=parent_id,
                    failure_reason=_failure_reason,
                    exit_code=transition.exit_code,
                )
    elif transition.event == EVENT_COMPLETION:
        # #2188: a `deliverable:analysis` issue that legitimately ended with
        # 0 commits has no diff to point at — the deliverable IS the
        # worker's own final message (`AgentAssignment.result_text`, see
        # `coord.agent.AgentServer._reap`). Post it as the completion
        # comment's summary so it reaches the issue automatically; the
        # worker itself has no `gh` access to post it. Every other
        # completion (the overwhelming majority) is unaffected — `entry.get
        # ("analysis_deliverable")` is only ever truthy for this one shape.
        _analysis_summary = (
            entry.get("result_text") or ""
            if entry.get("analysis_deliverable")
            else ""
        )
        post_completion(
            exit_code=transition.exit_code or 0,
            summary=_analysis_summary,
            **common,
        )
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
        )
    elif transition.event == EVENT_ADVISORY:
        # #448: 0-commit clean exit — post a distinctive advisory comment.
        # No ❌ emoji, no re-dispatch suggestion; just surfaces the advisory
        # state on GitHub so operators not watching coord status are informed.
        post_advisory(
            reason=entry.get("zero_commit_reason") or "",
            **common,
        )
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
        )
    elif transition.event == EVENT_REFUSED_POLICY:
        # #2234: 0-commit clean exit whose worker cited a standing repo-rule
        # prohibition — post a distinctive comment naming the routing
        # decision (needs the coordinator), not an advisory "human review
        # needed" framing. Without this arm the event fell into the
        # catch-all `else` below, which requires a failure_reason-shaped
        # signal to post anything and silently drops everything else —
        # exactly the "no comment at all" regression #2234's review caught.
        post_refused_policy(
            reason=entry.get("policy_refusal_reason") or "",
            **common,
        )
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
        )
    elif transition.event == EVENT_REFUSED_PREMISE:
        # #3164: sibling of the refused_policy arm above — 0-commit clean
        # exit whose worker investigated the issue and found its premise
        # false or its prerequisite unmet, rather than citing a repo-rule
        # prohibition. Same reasoning for why this needs its own arm (the
        # catch-all `else` below would silently drop it).
        post_refused_premise(
            reason=entry.get("premise_refusal_reason") or "",
            **common,
        )
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
        )
    elif transition.event == EVENT_NEEDS_DECOMPOSITION:
        # #3931: a THIRD sibling of the refused_policy/refused_premise arms
        # above — 0-commit clean exit whose worker concluded the issue
        # itself needs epic decomposition. Same reasoning for why this
        # needs its own arm (the catch-all `else` below would silently
        # drop it, and Expected item 3 requires the proposed split actually
        # reach the issue).
        post_needs_decomposition(
            reason=entry.get("needs_decomposition_reason") or "",
            **common,
        )
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
        )
        # Runs after `mark_notified` so a split that files issues and then
        # fails partway can never be replayed into a duplicate epic.
        _capture_needs_decomposition_split(transition, entry, record)
    else:
        # #1605/#1797: carry the agent's own diagnostic (a usage-limit kill,
        # a terminal API-error classification, or an auth-shaped push
        # failure — all stamped by `AgentServer._reap` onto this same
        # `/status` completed entry — see
        # `coord.reconcile.reconcile_completed_assignments`'s identical
        # `or`) through to `mark_notified` so a `status='failed'` row is
        # never left with both `failure_reason` and `exit_code` null. This
        # is the branch a `type="work"` push-auth failure actually hits
        # (none of the type-specific `elif`s above match "work"), so
        # `_failure_reason` also feeds `error=` below — otherwise the
        # posted GitHub failure comment's `error` field is blank for
        # exactly the failure #1797 exists to surface.
        # #2131: `spend_ceiling_reason` is the same column again — the
        # per-leg spend ceiling killed the worker. It must reach `error=`
        # below as well as `mark_notified`, so the GitHub failure comment
        # says "spend ceiling" instead of leaving an operator to guess why a
        # leg died mid-task. Mutually exclusive with the other three (see
        # `coord.reconcile.reconcile_completed_assignments`).
        # #2316: `truncation_reason` is the same column again — the worker's
        # output-token ceiling cut it off before it committed anything. It
        # must reach `error=` below too, so the GitHub failure comment reads
        # "the model was cut off at its output limit before writing
        # anything" instead of the misleading "exited cleanly but pushed 0
        # commits" the #448 ADVISORY default would otherwise have produced.
        # Mutually exclusive with the other four (see
        # `coord.reconcile.reconcile_completed_assignments`).
        # #2638: `runtime_ceiling_reason`/`host_sleep_reason` are the same
        # column again — a suspended/asleep host killed the leg. Must reach
        # `error=` below too, so the GitHub failure comment says "runtime
        # ceiling" / "host sleep detected" instead of leaving the operator to
        # `journalctl | grep suspend`. Mutually exclusive with the other five
        # (see `coord.reconcile.reconcile_completed_assignments`).
        # #4537 review: falls back to `entry.get("error")` (via
        # `resolve_terminal_failure_reason`) for the same pre-spawn-failure
        # shape `coord.reconcile.reconcile_completed_assignments` already
        # falls back for — a worktree-collision refusal (#4536) among them.
        from coord.failure_class import (  # noqa: PLC0415
            resolve_terminal_failure_reason,
        )

        _failure_reason = resolve_terminal_failure_reason(entry)
        post_failure(
            exit_code=transition.exit_code,
            error=entry.get("error") or _failure_reason or "",
            **common,
        )
        mark_notified(
            transition.assignment_id,
            transition.event,
            branch=entry.get("branch"),
            failure_reason=_failure_reason,
            exit_code=transition.exit_code,
        )


def post_orphaned_review_findings(
    config: Config,
    repo_name: str | None = None,
) -> list[str]:
    """Walk done-review assignments with unposted findings and attempt to post.

    Handles two scenarios that cause findings to be lost:

    1. The agent reported the assignment as 'done' but notify never ran (or
       ran at the wrong time) — no notification record in the DB at all.
    2. Notify ran and posted a fallback completion comment (because the log
       couldn't be parsed at that time), but findings were never extracted.

    In both cases ``review_posted_at`` is NULL on the assignment row.

    The function queries each relevant agent server to discover the log path,
    then re-parses and re-posts.  If the agent is offline or its completed
    list no longer contains the assignment, the entry is silently skipped
    so ``coord notify`` stays non-fatal.

    Returns a list of assignment_ids for which findings were successfully posted.
    Optionally filter to a single *repo_name*.
    """
    from coord.review import parse_review_from_log  # noqa: PLC0415

    candidates = load_done_reviews_needing_post(repo_name=repo_name)
    if not candidates:
        return []

    notified = load_notified()
    machines_by_name = {m.name: m for m in config.machines}

    # Group by machine so we query each agent server once.
    by_machine: dict[str, list[dict]] = {}
    for row in candidates:
        by_machine.setdefault(row["machine_name"], []).append(row)

    posted_ids: list[str] = []
    for machine_name, rows in by_machine.items():
        machine = machines_by_name.get(machine_name)
        if machine is None:
            log.debug("post_orphaned: unknown machine %r — skipping %d assignment(s)", machine_name, len(rows))
            continue

        status = _agent_status(machine.host)
        log_by_id: dict[str, str] = {}
        if status:
            for entry in status.get("completed", []):
                eid = entry.get("id")
                lp = entry.get("log_path")
                if eid and lp:
                    log_by_id[eid] = lp

        for row in rows:
            aid = row["assignment_id"]
            log_path = log_by_id.get(aid)

            # #2476: capture cost/tokens for this row too. This is the ONLY
            # place a review whose verdict is being recovered here (rather
            # than through the direct detect_transitions → post_transition
            # path, which already calls `_capture_cost`) ever gets a chance
            # at cost/token capture — once `posted`/`mark_notified` below
            # lands, nothing ever revisits this row. Independent of whether
            # findings parsing succeeds: a row whose body can't be recovered
            # can still have its cost recovered from the same log.
            capture_cost_and_tokens_for_assignment(
                aid, log_path=log_path, host=machine.host,
                provider_name=row.get("provider_name"),
            )

            findings = None
            # Try local file first (cheap) — works when notify runs on the
            # same host as the agent. Falls back to fetching via HTTP so the
            # coordinator can post reviews from any machine.
            if log_path:
                try:
                    findings = parse_review_from_log(log_path)
                except Exception as exc:  # noqa: BLE001
                    log.warning("post_orphaned: failed to parse local log for %s: %s", aid, exc)
            if findings is None and machine.host:
                from coord.review import parse_review_from_agent  # noqa: PLC0415
                try:
                    findings = parse_review_from_agent(machine.host, aid)
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "post_orphaned: failed to fetch log from agent %s for %s: %s",
                        machine.host, aid, exc,
                    )
            if findings is None:
                log.debug("post_orphaned: no findings (local + agent both missed) for %s", aid)
                continue

            # #bounce: cache the parsed findings so coord bounce + the
            # per-stage display can skip the HTTP fetch on later runs.
            _persist_review_findings(aid, findings.verdict, findings.body)

            # #2468: claim the right to POST before actually posting —
            # `_try_parse_and_post_review` (the live completion path, run
            # from `detect_transitions` earlier in the same drain, or from a
            # concurrent `coord notify` process) reads the identical
            # "review_posted_at IS NULL" candidate set this sweep queried via
            # `load_done_reviews_needing_post`. Losing the claim means that
            # other caller is posting — or has already posted — these exact
            # findings; skip entirely rather than writing a second,
            # byte-identical GitHub comment (the #2288 round-4 incident).
            if not claim_review_post(aid):
                log.info(
                    "post_orphaned: lost the review-post claim for %s — "
                    "another caller is posting (or already posted) these "
                    "findings; skipping",
                    aid,
                )
                continue

            review_target = row.get("review_target")
            repo_github = row.get("repo_github") or ""
            issue_number = row.get("issue_number", 0)

            # The stored `repo_github` column can be blank on an
            # older/migrated row even though `repo_name` is always present
            # (it's the dispatch-target validation key — see
            # `_validate_dispatch_target`). Re-derive it from
            # `coordinator.yml` the same way the original dispatch did
            # (`repo.github`, e.g. `coord.review.dispatch_review`), rather
            # than falling through to `gh` with an empty `--repo`: `gh`
            # then tries to resolve the repo from the *ambient* git
            # checkout, which fails outright in a cwd that isn't one (the
            # coordinator process's own working directory, not a repo
            # worktree).
            if not repo_github:
                repo_cfg = config.repo(row.get("repo_name") or "")
                repo_github = getattr(repo_cfg, "github", None) or ""
                if repo_github:
                    log.info(
                        "post_orphaned: %s had a blank repo_github column — "
                        "re-resolved %r from coordinator.yml",
                        aid, repo_github,
                    )
                else:
                    log.warning(
                        "post_orphaned: %s has no repo_github and repo_name "
                        "%r is not in coordinator.yml — cannot post, "
                        "releasing claim",
                        aid, row.get("repo_name"),
                    )
                    release_review_post_claim(aid)
                    continue

            pr_number: int | None = None
            if review_target:
                try:
                    pr_number = int(review_target)
                except (ValueError, TypeError):
                    pr_number = None

            # Build a preamble that distinguishes retroactive posts from fresh ones.
            already_notified = aid in notified
            if already_notified:
                retro_note = (
                    "\n\n*Note: a completion comment was posted earlier but findings "
                    "could not be extracted at that time. These are the retroactive findings.*"
                )
            else:
                retro_note = ""

            # #248: same header injection as the live path.
            body_with_header = _attach_review_header(
                findings.body,
                verdict=findings.verdict,
                reviewer_machine=machine.name,
                assignment_id=aid,
            )

            posted = False
            if pr_number is not None:
                try:
                    github_ops.post_pr_review(repo_github, pr_number, findings.verdict, body_with_header + retro_note)
                    posted = True
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "post_orphaned: failed gh pr review for %s PR#%s: %s — "
                        "falling back to issue comment",
                        aid, pr_number, exc,
                    )

            if not posted:
                verdict_label = "✅ Approved" if findings.verdict == "approve" else "⚠️ Changes Requested"
                if pr_number is not None:
                    preamble = (
                        f"*Reviewer findings could not be posted directly to PR #{pr_number} "
                        f"(gh pr review was rejected — likely a self-review restriction). "
                        f"Findings are reproduced here.*"
                    )
                else:
                    preamble = (
                        "*Reviewer could not post directly to a PR (no PR number available). "
                        "Findings are reproduced here.*"
                    )
                body = (
                    f"## Review Complete — {verdict_label}\n\n"
                    f"{preamble}{retro_note}\n\n"
                    f"{body_with_header}"
                )
                try:
                    github_ops.post_issue_comment(repo_github, issue_number, body)
                    posted = True
                except Exception as exc:  # noqa: BLE001
                    log.warning("post_orphaned: failed to post comment for %s: %s", aid, exc)

            if posted:
                mark_review_posted(aid)
                if not already_notified:
                    mark_notified(aid, EVENT_COMPLETION)
                posted_ids.append(aid)
                log.info("post_orphaned: posted findings for review %s", aid)
            else:
                # #2468: both post attempts failed — release the claim so a
                # later retry (the next drain's orphan sweep, or the live
                # path) isn't permanently blocked from posting these
                # findings at all.
                release_review_post_claim(aid)

    return posted_ids


def sweep_missing_review_cost(config: Config) -> list[str]:
    """Automatic counterpart to ``coord backfill-review-cost`` (#4140).

    A review leg can reach a terminal status with ``cost_usd`` still NULL/0
    through paths neither :func:`post_transition`'s ``_capture_cost`` nor
    :func:`post_orphaned_review_findings` ever revisit: the leg never
    reached ``status='done'`` at all (it failed/was cancelled, so
    ``post_orphaned_review_findings``'s ``status='done'`` filter never
    picks it up), or it did post findings successfully but the log had no
    cost to capture AT THAT MOMENT (a transient parse failure, or a log
    killed before claude's terminal ``result`` event) and, once
    ``review_posted_at`` is set, nothing else ever looks at the row again.
    Before this, the only recovery was an operator running ``coord
    backfill-review-cost`` by hand.

    Walks :func:`coord.state.load_review_assignments_missing_cost` — the
    exact same candidate population that command already uses — and routes
    each through :func:`capture_cost_and_tokens_for_assignment`, the same
    engine, so this is not a new capture mechanism, just the existing one
    reached automatically on `coord notify`'s own cadence instead of only on
    operator demand. A log with no terminal ``result`` event can still
    carry a partial per-turn token signal (``coord.worker_events``'
    running-total accumulation keeps that regardless of whether a
    ``result`` event ever arrived); capturing those tokens is enough for
    the reporting layer (``coord.usage_rollup.leg_cost``) to turn them into
    a priced estimate instead of a silent, indistinguishable "zero cost"
    once this sweep stamps ``cost_capture_state`` either way.

    Best-effort per row: one row's capture failing must not block the rest.
    Returns the list of assignment ids this pass actually wrote cost and/or
    tokens for, for tests/logging — a row left in ``still_missing`` by
    :func:`capture_cost_and_tokens_for_assignment` (log truly gone, agent
    unreachable) simply stays a candidate for the next pass.
    """
    from coord.state import load_review_assignments_missing_cost  # noqa: PLC0415
    from coord.usage import LOGS_DIR  # noqa: PLC0415

    candidates = load_review_assignments_missing_cost()
    if not candidates:
        return []

    machines_by_name = {m.name: m for m in config.machines}
    captured: list[str] = []
    for row in candidates:
        aid = row.get("assignment_id")
        if not aid:
            continue
        machine = machines_by_name.get(row.get("machine_name") or "")
        host = machine.host if machine is not None else None
        log_path = str(LOGS_DIR / f"{aid}.log")
        try:
            wrote = capture_cost_and_tokens_for_assignment(
                aid, log_path=log_path, host=host,
                provider_name=row.get("provider_name"),
            )
        except Exception as exc:  # noqa: BLE001 — one bad row must not sink the rest
            log.warning("sweep_missing_review_cost: failed for %s: %s", aid, exc)
            continue
        if wrote:
            captured.append(aid)
    return captured


def _dispatch_board_pending_pr_opens(config: Config) -> None:
    """Load the board, open PRs for any work-leg completions still missing
    one, and save (#2844).

    Runs BEFORE smoke/review dispatch so the ``pull_request`` CI run starts
    the instant a work leg pushes its branch, overlapping the ~20-minute
    smoke leg and the review leg instead of being serialised after both.
    `dispatch_pending_pr_opens` (:mod:`coord.review`) is itself idempotent —
    it always finds-or-creates via GitHub — so calling it every pass, even
    after `dispatch_review` already opened the PR, only ever finds the
    existing one. Mirrors :func:`_dispatch_board_pending_smoke` exactly, and
    is safe to call even when the board file doesn't exist.
    """
    from coord.board_service import read_board, write_board
    from coord.review import dispatch_pending_pr_opens

    board = read_board()
    opened = dispatch_pending_pr_opens(board, config)
    if opened:
        write_board(board)


def _dispatch_board_pending_smoke(config: Config) -> None:
    """Load the board, dispatch any pending Test-stage smoke, and save.

    #1426: `dispatch_pending_smoke` (:mod:`coord.smoke`) was previously only
    ever called from `reconcile()`'s per-item loop, and the ONLY sanctioned
    caller of the full `reconcile()` is `coord resume`, a human-invoked
    command. A thin-client setup driven purely by `coord-notify.timer` (which
    calls `notify.run()`, not `reconcile()`) never dispatched the Test stage
    at all — the exact gap `scripts/drive-issue.sh` had to paper over with a
    local `scripts/coord-test-runner.sh` subprocess (#1395). Mirrors
    :func:`_dispatch_board_pending_reviews` exactly, and is safe to call even
    when the board file doesn't exist.

    #3309: passes the real `github_ops` (already imported at module level)
    as *gh_ops* so `dispatch_pending_smoke` can detect a #1479-stale
    passed/failed/skipped verdict and re-dispatch instead of skipping it
    forever — without it, the staleness check fails open and this call would
    be no more capable than before that fix.

    #3375: also passes a real *issue_liveness_fetcher*
    (`coord.dispatch_liveness.github_issue_liveness_fetcher`) so the Test
    stage — which dispatches over `httpx` directly rather than through
    `coord.dispatch.dispatch()` — gets the SAME "is this issue closed / has
    this branch already merged" precondition #3376 wired into every other
    dispatch chokepoint. Without it, this stage stays the one path #3376
    missed, and the five-smoke-agents-after-merge incident can still recur.
    """
    from coord.board_service import read_board, write_board
    from coord.dispatch_liveness import github_issue_liveness_fetcher
    from coord.smoke import dispatch_pending_smoke

    board = read_board()
    dispatched = dispatch_pending_smoke(
        board,
        config,
        gh_ops=github_ops,
        issue_liveness_fetcher=github_issue_liveness_fetcher(config),
    )
    if dispatched:
        write_board(board)


def _dispatch_board_pending_reviews(config: Config) -> None:
    """Load the board, dispatch any pending reviews, and save.

    Mirrors the review-dispatch loop in reconcile() so that ``coord notify``
    also triggers review dispatch — not just ``coord status --reconcile``.
    Safe to call even when the board file doesn't exist.
    """
    from coord.board_service import read_board, write_board
    from coord.review import dispatch_pending_reviews, dispatch_scoped_reviews_for_queue

    # #749: read_board()/write_board() route through the daemon when
    # board_service is configured, so this no longer silently no-ops on a
    # thin client's empty local DB — read_board() falls back to an
    # effectively-empty board when nothing has been saved yet, which is
    # exactly as harmless as the old "return early" guard.
    board = read_board()

    # #465: review fires immediately on work completion — no manual smoke
    # prerequisite.  Mirrors reconcile().  dispatch_pending_reviews() enforces
    # the bulk-dispatch flood guard (per-pass cap + surge gate, incident
    # 2026-06-08) and the #459 active-fix dedupe, so notify can't flood either.
    dispatched = dispatch_pending_reviews(board, config)

    # #1476: same scoped-re-review dispatch reconcile() runs, so a conflict-fix
    # that voids an approval by changing content gets a delta-scoped re-review
    # from `coord notify` too, not just `coord status --reconcile`.
    dispatched = dispatched + dispatch_scoped_reviews_for_queue(board, config)

    if dispatched:
        write_board(board)


def _sweep_stalled_pipeline(
    config: Config, *, terminal_cache: dict | None = None,
) -> list[StalledDetection]:
    """Detect #1441 stalled-pipeline rows, post one comment per row, and —
    when ``config.pipeline.auto_dispatch_stalled`` is on — dispatch the
    action the original transition would have taken (#1478).

    Loads its own board (rather than accepting one) so mutations from a
    dispatched action (a freshly-enqueued merge entry, a newly dispatched
    review/fix/conflict-fix, ``board.review_state`` flips) can be persisted
    back via ``write_board`` — mirrors ``_dispatch_board_pending_reviews``/
    ``_dispatch_board_pending_smoke`` above. A comment-posting failure for
    one row must not stop the sweep from reaching the rest (matches every
    other best-effort loop in this module) — the ``continue`` on failure
    means that row's ``notified`` key is never set, so it is picked back up
    on the next tick rather than silently dropped.

    An unexpected exception *from* ``dispatch_stalled_pipeline_action``
    itself (e.g. a momentarily-unreachable agent during ``dispatch_review``/
    ``dispatch_conflict_fix``) gets the same treatment, not the "declined"
    treatment: no comment is posted and the row is NOT marked notified, so
    it is retried on the next tick rather than permanently foreclosed. A
    considered decline (``no_action`` returned normally — no capable
    machine, gate not satisfied, entry vanished) still posts the diagnostic
    comment and marks notified per the one-shot "act once" guardrail; only a
    genuine raised exception gets the retry treatment.
    """
    from coord.board_service import read_board, write_board

    board = read_board()
    detections = detect_stalled_pipeline(config, board=board, terminal_cache=terminal_cache)

    posted: list[StalledDetection] = []
    board_dirty = False
    for detection, work in detections:
        try:
            action = dispatch_stalled_pipeline_action(
                detection, work, board, config, terminal_cache=terminal_cache,
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "dispatch_stalled_pipeline_action: unexpected error for %s — "
                "not marking notified so this row is retried next tick",
                detection.assignment_id,
            )
            continue

        dispatched = action.kind in _STALLED_DISPATCH_KINDS
        try:
            if dispatched:
                post_stalled_pipeline_dispatch(detection, action, config)
            else:
                post_stalled_pipeline(detection, config)
        except Exception:  # noqa: BLE001
            continue
        posted.append(detection)
        if dispatched:
            board_dirty = True

        # #1478 guardrail: "log every auto-dispatch to the audit trail with
        # the detection that triggered it" — business-tier (never dropped
        # by the operational/business audit-level gate) for an actual
        # dispatch; operational-tier for a no-op/skip, so the "nothing
        # happened" rows don't inflate the business audit stream but are
        # still reconstructable when `audit.level` includes operational.
        try:
            from coord.audit import record_audit  # noqa: PLC0415

            record_audit(
                tier="business" if dispatched else "operational",
                category="pipeline",
                event_type="stalled_pipeline_auto_dispatch",
                actor="coordinator",
                summary=(
                    f"stalled-pipeline sweep ({detection.reason}) -> {action.kind} "
                    f"for {detection.repo_name}#{detection.issue_number}"
                ),
                repo=detection.repo_name,
                issue=detection.issue_number,
                assignment_id=detection.assignment_id,
                machine=detection.machine_name,
                details={
                    "stalled_reason": detection.reason,
                    "stalled_detail": detection.detail,
                    "action_kind": action.kind,
                    "action_detail": action.detail,
                },
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "record_audit failed for stalled dispatch %s", detection.assignment_id,
            )

    if board_dirty:
        try:
            write_board(board)
        except Exception:  # noqa: BLE001
            log.exception("write_board failed after stalled-pipeline dispatch")

    return posted


# ── #2536: fleet-wide phantom-row self-heal sweep ───────────────────────────
#
# See `coord.diagnose.sweep_dead_running_rows`'s docstring for the full
# rationale. This is the thin `coord notify` glue around it: read the board,
# run the sweep (which does the actual recovery write per row), post one
# comment per row it healed, and audit-log it. No board write-back is needed
# here — the sweep writes through `issue_store` directly (the same seam
# `_cleanup_issue` uses), never mutating the in-memory `board` object.


def post_phantom_row_healed(heal: "PhantomRowHeal", config: Config) -> None:
    """Post the #2536 auto-heal comment for one board row
    :func:`_sweep_phantom_rows` just recovered."""
    from coord.comments import (  # noqa: PLC0415
        format_phantom_row_healed,
    )

    repo = config.repo(heal.repo_name)
    repo_github = repo.github if repo is not None else None
    if not repo_github:
        return
    body = format_phantom_row_healed(
        assignment_id=heal.assignment_id,
        machine_name=heal.machine_name,
        repo_name=heal.repo_name,
        issue_number=heal.issue_number,
        stage=heal.stage,
        detail=heal.detail,
        action=heal.action,
    )
    github_ops.post_issue_comment(repo_github, heal.issue_number, body)


def _sweep_phantom_rows(config: Config) -> list["PhantomRowHeal"]:
    """Scan the board for ``running``/``pending`` rows whose session is
    CONFIRMED dead and aged well past their own needs-attention threshold,
    auto-heal them with the same non-destructive recovery ``coord diagnose
    --reset`` performs by hand, and post one comment per row recovered
    (#2536).

    Gated by ``config.pipeline.auto_heal_phantom_rows`` (**default
    ``True``** — see that field's docstring for why this ships lit unlike
    ``auto_dispatch_stalled``/``escalate_semantic_conflicts``: every action
    here is gated behind a confirmed-dead liveness read plus an aged-out
    wall-clock buffer, and the recovery itself never dispatches work or
    touches a branch).

    Best-effort per row, mirroring :func:`_sweep_stalled_pipeline`'s
    contract: a comment-posting failure for one row must not stop the sweep
    from reaching the rest, and does not block the row's own recovery
    (already durably written by the time this posts) — it just means the
    GitHub comment is missing, which a future manual `coord diagnose` can
    still explain.

    **#2570: not this function's only caller anymore.** ``coord notify``
    (via :func:`run`) is one caller; ``coord.serve_app._phantom_heal_tick``
    is the other, invoked from that daemon's own long-lived tick loop
    (``_phantom_heal_loop``) so the sweep survives a ``~/.coord-venv``
    corruption that also takes out the ``coord notify``/``coord
    drive-queue tick`` subprocesses that share that venv — see
    ``coord/serve_app.py``'s ``_phantom_heal_tick`` docstring and
    ``docs/AGENT_OPERATIONS.md``'s "Periodic coord notify" section for the
    full incident. This function itself needed no change for that: it was
    already a pure, idempotent, board-scanning sweep with no dependency on
    which process calls it.
    """
    if not config.pipeline.auto_heal_phantom_rows:
        return []

    from coord.board_service import read_board  # noqa: PLC0415
    from coord.diagnose import sweep_dead_running_rows  # noqa: PLC0415

    board = read_board()
    healed = sweep_dead_running_rows(board, config)

    posted: list["PhantomRowHeal"] = []
    for heal in healed:
        try:
            post_phantom_row_healed(heal, config)
        except Exception:  # noqa: BLE001
            log.exception(
                "post_phantom_row_healed failed for %s", heal.assignment_id,
            )
            continue
        posted.append(heal)

        try:
            from coord.audit import record_audit  # noqa: PLC0415

            record_audit(
                tier="business",
                category="pipeline",
                event_type="phantom_row_auto_healed",
                actor="coordinator",
                summary=(
                    f"phantom-row sweep healed {heal.stage} row "
                    f"{heal.assignment_id} for {heal.repo_name}#{heal.issue_number}"
                ),
                repo=heal.repo_name,
                issue=heal.issue_number,
                assignment_id=heal.assignment_id,
                machine=heal.machine_name,
                details={"detail": heal.detail, "action": heal.action},
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "record_audit failed for phantom-row heal %s", heal.assignment_id,
            )

    return posted


# ── #2803: fleet-wide stuck test_state='running' watchdog ───────────────────
#
# See `coord.diagnose.sweep_stuck_test_state_rows`'s docstring for the full
# rationale. This is the thin `coord notify` glue around it — read the
# board, run the sweep (which does the actual recovery write per row via
# `coord.reconcile.propagate_smoke_terminal_failure`), post one comment per
# row it healed, and audit-log it. No board write-back is needed here — the
# sweep writes through `coord.state.record_test_verdict` directly, never
# mutating the in-memory `board` object, mirroring `_sweep_phantom_rows`
# above exactly.


def post_stuck_test_state_healed(heal: "StuckTestStateHeal", config: Config) -> None:
    """Post the #2803 auto-heal comment for one board row
    :func:`_sweep_stuck_test_state` just recovered."""
    from coord.comments import (  # noqa: PLC0415
        format_stuck_test_state_healed,
    )

    repo = config.repo(heal.repo_name)
    repo_github = repo.github if repo is not None else None
    if not repo_github:
        return
    body = format_stuck_test_state_healed(
        assignment_id=heal.assignment_id,
        machine_name=heal.machine_name,
        repo_name=heal.repo_name,
        issue_number=heal.issue_number,
        detail=heal.detail,
        action=heal.action,
    )
    github_ops.post_issue_comment(repo_github, heal.issue_number, body)


def _sweep_stuck_test_state(config: Config) -> list["StuckTestStateHeal"]:
    """Scan the board for work rows wedged at ``test_state='running'`` well
    past their Test-stage child's own terminal resolution (or absence),
    auto-clear them for a fresh Test-stage dispatch via
    :func:`coord.reconcile.propagate_smoke_terminal_failure`, and post one
    comment per row recovered (#2803).

    Gated by ``config.pipeline.auto_heal_stuck_test_state`` (**default
    ``True``** — see that field's docstring: every action here is gated on
    the Test-stage child already being TERMINAL or missing entirely, plus a
    fixed grace window, and recovery never fabricates a pass/fail verdict).

    Best-effort per row, mirroring :func:`_sweep_phantom_rows`'s contract: a
    comment-posting failure for one row must not stop the sweep from
    reaching the rest, and does not undo the row's own recovery (already
    durably written by the time this posts).
    """
    if not config.pipeline.auto_heal_stuck_test_state:
        return []

    from coord.board_service import read_board  # noqa: PLC0415
    from coord.diagnose import sweep_stuck_test_state_rows  # noqa: PLC0415

    board = read_board()
    healed = sweep_stuck_test_state_rows(board, config)

    posted: list["StuckTestStateHeal"] = []
    for heal in healed:
        try:
            post_stuck_test_state_healed(heal, config)
        except Exception:  # noqa: BLE001
            log.exception(
                "post_stuck_test_state_healed failed for %s", heal.assignment_id,
            )
            continue
        posted.append(heal)

        try:
            from coord.audit import record_audit  # noqa: PLC0415

            record_audit(
                tier="business",
                category="pipeline",
                event_type="stuck_test_state_auto_healed",
                actor="coordinator",
                summary=(
                    f"stuck test_state sweep healed work row "
                    f"{heal.assignment_id} for {heal.repo_name}#{heal.issue_number}"
                ),
                repo=heal.repo_name,
                issue=heal.issue_number,
                assignment_id=heal.assignment_id,
                machine=heal.machine_name,
                details={"detail": heal.detail, "action": heal.action},
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "record_audit failed for stuck test_state heal %s", heal.assignment_id,
            )

    return posted


@dataclass(frozen=True)
class DrainResult:
    """What one :func:`run_drain` pass actually did.

    ``skipped_locked`` is the "someone else is draining" outcome, which is a
    success, not an error — the next tick picks the work up.

    ``propagated_verdicts`` (#1663) lists the review assignment IDs whose
    verdict this pass wrote through onto the parent **work** row.  Never
    implies a fix worker was dispatched — the drain cannot dispatch one.
    """

    transitions: list[Transition] = field(default_factory=list)
    orphaned_findings: list[str] = field(default_factory=list)
    propagated_verdicts: list[str] = field(default_factory=list)
    skipped_locked: bool = False

    def __bool__(self) -> bool:
        """Truthy when this pass advanced something (for terse log guards)."""
        return bool(
            self.transitions or self.orphaned_findings or self.propagated_verdicts
        )


def run_drain(
    config: Config,
    *,
    lock_path: "Path | None" = None,
    lock_timeout: float = 0.0,
) -> DrainResult:
    """The pipeline's **clock** (#1616) — advance terminal rows' side effects.

    ``reconcile_completed_assignments`` (the daemon's passive tick) writes
    ``status='done'`` and stops there, by contract.  Everything downstream —
    ``finished_at``, the completion comment, the #1076/#1152 test-gate
    backfill, the Test-stage smoke dispatch, the review dispatch, the #1610
    ``finalizing`` → verdict capture — is a side effect of ``coord notify``.
    On this fleet ``coord-notify.timer`` is deliberately disabled and the only
    caller of ``coord notify`` is a live ``coord drive``'s **stall nudge**, so
    a completed stage sat until the stall detector gave up (9 min on #1123,
    47 min on #1122) — and rows with no drive at all (vimcode#611/#613) sat
    until a human poked the daemon.  This function is what the daemon tick
    calls so the pipeline advances on a clock instead of on an accident.

    **Scope is the whole point — this is deliberately NOT ``run()``.**
    ``coord notify`` triggers five side effects; four are bookkeeping with no
    race and no cost if repeated, and one spawns a metered worker.  The line
    sits at exactly one place:

    ==========================================  =======  ===================================
    side effect                                 here?    why
    ==========================================  =======  ===================================
    ``finished_at`` stamped                     yes      no race, no cost
    completion comment posted                   yes      ``coord:`` markers make it idempotent
    test-gate backfill (#1076/#1152)            yes      no race, no cost
    claude_session_id retry sweep (#3314)       yes      no race, no cost; idempotent re-poll
    Test-stage smoke dispatch (#1426)           yes      the gate review waits on; see below
    orphaned review findings posted             yes      comment + verdict capture only
    review dispatch                             yes      guarded; see below
    verdict → parent work row (#1663)           yes      no race, no cost; see below
    stuck test_state='running' watchdog (#2803) yes      bookkeeping: clears a lost-verdict
                                                         marker so smoke dispatch (above) can
                                                         redispatch; never fabricates a verdict
    merge enqueue                               n/a      the daemon tick already runs
                                                         ``enqueue_approved_work`` right after
    **work dispatch**                           **no**   stays with a drive or a human
    **fix-round dispatch** (``auto_loop``)      **no**   this is where #476/#477 lives
    **stalled-pipeline sweep/dispatch**         **no**   can dispatch work (#1478)
    ==========================================  =======  ===================================

    #1663 is what the "verdict → parent work row" row costs to learn.  That
    write — ``work.review_state='done'``, ``work.review_verdict=<verdict>``,
    ``record_work_review_verdict``, the merge-queue refresh — is bookkeeping by
    every criterion in this table, but it lived *inside*
    ``auto_loop.process_review_completion`` alongside the fix dispatch, and
    excluding the function excluded both.  So every verdict the daemon consumed
    instead of a human's ``coord notify`` was captured on the review row and
    dropped on the way to the work row, for **both** verdicts — the approve
    case stayed invisible only because ``merge_queue.has_approved_review``
    reads the *review* row.  ``coord drive``, the TUI's Review stage and the
    auto-loop all read the *work* row, so an approved issue simply stopped:
    2026-08-01's overnight batch reviewed five issues clean and merged none of
    them in 4h02m.  The propagation half is now separately callable
    (``auto_loop.propagate_review_verdict_for_transition``) and step 6 calls
    only that; fix dispatch is as unreachable from here as it ever was.

    Why review dispatch is in and fix dispatch is out — the asymmetry is the
    whole argument.  #476/#477, the incident that got ``coord-notify.timer``
    disabled, was duplicate **fix-workers**: they create conflicting branches
    on the same issue and cost real recovery work.  A duplicate *review* costs
    a few dollars and a redundant comment.  Withholding reviews inherits a
    mitigation for a risk that does not apply to them.  And bookkeeping-only
    is not sufficient: work→review is the most frequent boundary in the
    pipeline and the one that stalled #1122, so a drain that stamps state but
    will not dispatch reviews fixes the *watched* half and leaves the
    unwatched half exactly as broken as before.

    Smoke dispatch rides along because ``dispatch_pending_reviews`` holds
    review dispatch until ``test_state`` is passed/skipped when
    ``pipeline.test_precedes_review()`` (#1612).  Draining reviews without
    ever dispatching the Test stage would just move the stall one box left —
    that is #1605.  It is a Test-stage worker on the work's own branch, not a
    second author on a fresh branch, so it carries none of the #476/#477
    shape.

    Stuck / needs-attention detection is deliberately absent: those are
    *notifications*, not pipeline advancement, and giving the daemon a
    periodic detector is #1632's job (which is blocked on this).

    **Dispatch order (#2975).** Smoke/review/PR-open dispatch also runs as a
    HEAD START right at the top of the pass, before this pass's own
    transition detection (which is where a #2464 out-of-band confirmation
    runs — see :mod:`coord.confirm_test`). A confirmation re-runs a repo's
    real build+test synchronously and can hold this very lock for the whole
    confirmation-pass budget, several timer fires' worth for a repo whose
    suite is structurally too slow. Every row already eligible for dispatch
    as of the top of the pass must not queue behind that — a slow suite on
    one repo must delay only its own confirmation, never another repo's
    Test/Review dispatch. The three dispatch functions run a second time
    afterward too, in their historical place, to pick up anything the
    transition-detection step below made newly eligible; all three are
    idempotent, so the repeat costs only a second, mostly-empty scan.

    **Concurrency.**  The whole pass runs under ``~/.coord/notify.lock`` —
    literally :class:`coord.filelock.FileLock`, the same class on the same
    path ``coord drive``'s ``run_notify()`` takes — so a drive's nudge and the
    daemon's clock can never both be inside ``dispatch_pending_reviews``,
    which reads ``review_state == 'pending'`` and writes ``'dispatched'``
    non-atomically (two concurrent passes would both see ``pending`` and
    dispatch two reviews).  ``lock_timeout`` defaults to **0.0**
    (non-blocking): if another drain holds it, return ``skipped_locked`` and
    let the next tick retry rather than pinning a threadpool worker.

    Every step is independently try/except'd — one failing side effect must
    never sink the rest of the pass, and a drain must never crash the daemon.
    """
    from coord.filelock import FileLock, LockBusy, notify_lock_path  # noqa: PLC0415

    lock = FileLock(lock_path if lock_path is not None else notify_lock_path())
    try:
        lock.acquire(timeout=lock_timeout)
    except LockBusy:
        log.debug("notify drain: %s held elsewhere — skipping this pass", lock.path)
        return DrainResult(skipped_locked=True)
    try:
        return _run_drain_locked(config)
    finally:
        lock.release()


def _run_drain_locked(config: Config) -> DrainResult:
    """:func:`run_drain`'s body, with the lock already held.

    Split out so tests can exercise the side effects without the lock and the
    lock without the side effects.
    """
    # Refresh the agent-host cache so _try_parse_and_post_review (and any other
    # helper using _agent_host) can resolve hostnames without threading config
    # through every call.  Mirrors run().
    global _AGENT_HOSTS
    _AGENT_HOSTS = {m.name: m.host for m in config.machines}

    # #2464-review: open this pass's Test-verdict confirmation budget.  We are
    # inside `notify.lock` for the whole pass, so the drain's wall clock is the
    # fleet's; the budget is what keeps it bounded no matter how many smoke
    # rows completed, and is what `notify_client_timeout_seconds()` sizes the
    # thin client's `/notify` timeout off.
    from coord.confirm_test import begin_confirmation_pass  # noqa: PLC0415

    begin_confirmation_pass()

    # Step 0a (#2803, moved up by #2975): clear any work row wedged at
    # test_state='running' well past its Test-stage child's own terminal
    # resolution (or absence) — a lost verdict write, never a fabricated one
    # (see `sweep_stuck_test_state_rows`'s docstring). It still runs BEFORE
    # every smoke dispatch in this pass, which is #2803's invariant: a row
    # this clears is picked up and redispatched in THIS SAME pass, not the
    # next one. It now runs before step 0b's head start as well, so a row it
    # clears gets that head start too rather than waiting behind step 1's
    # confirmations. Nothing is lost by sweeping before transition detection:
    # every case the sweep acts on is gated on
    # `STUCK_TEST_STATE_GRACE_SECONDS` (10 minutes) having elapsed since the
    # child's own resolution, so a child that only just went terminal in
    # THIS pass is out of scope either way.
    try:
        _sweep_stuck_test_state(config)
    except Exception:  # noqa: BLE001
        log.exception("notify drain: stuck test_state sweep failed")

    # Step 0b (#2975): dispatch pending Test-stage smoke / PR-opens / reviews
    # from the board exactly as it reads RIGHT NOW — before step 1 below gets
    # anywhere near a `confirm_branch` call. A confirmation re-runs one
    # repo's real build+test synchronously inside THIS pass and can
    # legitimately hold `notify.lock` for the whole `CONFIRM_PASS_BUDGET_
    # SECONDS` ceiling — several `coord-notify.timer` fires' worth (#2975).
    # Every row already eligible for dispatch as of the top of this pass
    # must not queue behind that: a slow suite on one repo should delay only
    # its own confirmation, never another repo's Test/Review dispatch.
    #
    # Steps 2-3 below repeat these same three calls after the transition
    # detection has had a chance to add anything newly eligible (a work leg
    # that just finished, a PR that just opened) — this head start is
    # additive, not a replacement.
    # All three are idempotent (`_dispatch_board_pending_pr_opens`'s and
    # `_dispatch_board_pending_smoke`'s own docstrings: "safe to call even
    # when the board file doesn't exist", find-or-create PRs, dedupe via
    # `has_active_followup`), so calling each twice in one pass costs
    # nothing beyond a second, mostly-empty scan.
    try:
        _dispatch_board_pending_pr_opens(config)
    except Exception:  # noqa: BLE001
        log.exception("notify drain: head-start PR-open dispatch failed")
    try:
        _dispatch_board_pending_smoke(config)
    except Exception:  # noqa: BLE001
        log.exception("notify drain: head-start smoke dispatch failed")
    try:
        _dispatch_board_pending_reviews(config)
    except Exception:  # noqa: BLE001
        log.exception("notify drain: head-start review dispatch failed")

    # Step 1: post completion/failure/advisory/plan/review comments for rows
    # the agent reports terminal.  This is what stamps `finished_at` (via
    # mark_notified) and captures cost / SMOKE_TESTS / summary / session id /
    # the review verdict + findings.  Idempotent: detect_transitions skips any
    # assignment already in the `notifications` table, so a second drain over
    # the same board posts nothing.
    posted: list[Transition] = []
    # #1663: (transition, record, entry) for every review that completed in
    # THIS pass, so step 6 can propagate its verdict onto the parent work row.
    review_completions: list[tuple[Transition, dict, dict]] = []
    try:
        from coord.comments import EVENT_COMPLETION  # noqa: PLC0415

        for transition, record, entry in detect_transitions(config):
            try:
                post_transition(transition, record, entry)
            except Exception:  # noqa: BLE001 — one bad row must not sink the pass
                log.exception(
                    "notify drain: post_transition failed for %s",
                    transition.assignment_id,
                )
                continue
            posted.append(transition)
            if (
                record.get("type") == "review"
                and transition.event == EVENT_COMPLETION
            ):
                review_completions.append((transition, record, entry))
    except Exception:  # noqa: BLE001
        log.exception("notify drain: detect_transitions failed")

    # Step 1b (#3314): re-poll agents for any claude_session_id step 1's
    # transition loop missed — see retry_pending_claude_session_id_captures'
    # docstring for the timing race this recovers from (the agent's own
    # log-tail parse racing its process reap, on some machines far more
    # often than others). No race, no cost if repeated — pure local
    # bookkeeping, same as `finished_at`/test-gate backfill above.
    try:
        retry_pending_claude_session_id_captures(config)
    except Exception:  # noqa: BLE001
        log.exception("notify drain: retry_pending_claude_session_id_captures failed")

    # Step 2 (#2844): open PRs for work-leg completions still missing one —
    # BEFORE the Test-stage dispatch below, so the pull_request CI run starts
    # overlapping smoke instead of waiting for review dispatch to open the
    # PR ~20 minutes later.
    try:
        _dispatch_board_pending_pr_opens(config)
    except Exception:  # noqa: BLE001
        log.exception("notify drain: PR-open dispatch failed")

    # Step 3: dispatch pending Test-stage smoke (#1426).  Runs BEFORE review
    # dispatch to mirror the pipeline's Work -> Test -> Review order.
    try:
        _dispatch_board_pending_smoke(config)
    except Exception:  # noqa: BLE001
        log.exception("notify drain: smoke dispatch failed")

    # Step 4: dispatch pending reviews.  Carries the #1612 test-precedes-review
    # gate, the #1076/#1152 test-gate backfill, the #946 enqueue gate, the
    # 2026-06-08 flood guard (per-pass cap + surge gate) and the #459 active-fix
    # dedupe — this is calling existing machinery from a clock, not new
    # machinery.
    try:
        _dispatch_board_pending_reviews(config)
    except Exception:  # noqa: BLE001
        log.exception("notify drain: review dispatch failed")

    # Step 5: post findings for done-review assignments that were never
    # processed (agent reported 'cancelled', a human marked the row done, or
    # notify ran at the wrong time).  Comment + verdict capture only.
    orphaned: list[str] = []
    try:
        orphaned = post_orphaned_review_findings(config) or []
    except Exception:  # noqa: BLE001
        log.exception("notify drain: post_orphaned_review_findings failed")

    # Step 6 (#1663): propagate each captured verdict onto its parent WORK row.
    #
    # Steps 1 and 5 both stamp the verdict on the *review* row and stop there.
    # Everything that reads the *work* row — `coord drive`, the TUI's Review
    # stage, `_stalled_pipeline`, any state-derived recovery — therefore saw
    # `review_state='dispatched'` / `review_verdict=NULL` for every verdict the
    # daemon consumed instead of a human's `coord notify`.  The 2026-08-01
    # overnight batch is the receipt: five issues reviewed, four clean approves,
    # not one reached its work row, 4h02m of wall clock and zero merges.
    #
    # This is the bookkeeping half ONLY — `propagate_review_verdict_for_
    # transition` cannot reach `_dispatch_fix_for_review`, so the #476/#477
    # line (no metered fix worker from a clock) is exactly where it was.  The
    # exclusion used to sit at function granularity and took the parent-row
    # write down with the dispatch; it now sits at side-effect granularity,
    # which is where the table above always said it belonged.
    _propagated: list[str] = []
    if review_completions or orphaned:
        try:
            from coord.auto_loop import (  # noqa: PLC0415
                propagate_review_verdict_for_transition,
            )

            seen: set[str] = set()
            # Orphaned rows have no transition tuple (their comment was posted
            # on an earlier pass, or never).  `_load_review_findings` reads the
            # DB findings cache first — which step 5 just populated — so an
            # empty record/entry still resolves the verdict without any I/O.
            pending: list[tuple[str, dict, dict]] = [
                (t.assignment_id, record, entry)
                for t, record, entry in review_completions
            ] + [(aid, {"type": "review"}, {}) for aid in orphaned]

            for aid, record, entry in pending:
                if not aid or aid in seen:
                    continue
                seen.add(aid)
                try:
                    actions = propagate_review_verdict_for_transition(
                        aid, record, entry, config,
                    )
                except Exception:  # noqa: BLE001 — never sink the pass
                    log.exception(
                        "notify drain: verdict propagation failed for %s", aid,
                    )
                    continue
                for action in actions:
                    log.info(
                        "notify drain: verdict propagation %s: %s (assignment=%s)",
                        action.kind, action.detail, action.assignment_id,
                    )
                    if action.kind in (
                        "approved", "approved_with_nits", "verdict_propagated",
                        "terminal_skip",
                    ):
                        _propagated.append(aid)
        except Exception:  # noqa: BLE001
            log.exception("notify drain: verdict propagation loop failed")

    return DrainResult(
        transitions=posted,
        orphaned_findings=orphaned,
        propagated_verdicts=_propagated,
    )


def _roll_pending_blocks_new_dispatch(*, now: float | None = None) -> bool:
    """#2587: is a fleet roll pending right now, in a way that should stop
    `run()` from dispatching any NEW leg this pass?

    Reads the SAME marker `coord.commands.drive_queue.drive_queue_tick`
    watches (`coord.commands.drive_queue.read_roll_pending`) — one marker,
    one meaning, read by both callers, per this codebase's "quiescence is
    the drive queue's, not a second opinion" rule
    (`coord/release_propagate.py`'s module docstring states the same
    principle for `assess_quiescence`).

    Deliberately READ-ONLY: an EXPIRED marker (`RollPending.expired`) still
    reads as blocking here rather than being cleared on the spot. Only the
    drive-queue tick clears a marker (loudly, via its own escalation) —
    letting `coord notify` also mutate it would be two independent processes
    racing to own the same piece of state, exactly the #1440 "two
    overseers" hazard this codebase's design notes warn against elsewhere.
    The tick's own cadence (`coord-drive-queue.timer`, ~3 minutes in
    production) bounds how long a truly-expired marker can keep blocking
    dispatch here before the tick catches up and clears it — nowhere near
    the unbounded 2026-08-22 incident this issue exists to end.

    Fail-soft on a read that cannot make sense of the marker file — see
    `coord.commands.drive_queue.read_roll_pending`'s own docstring; the same
    "an unreadable/corrupt marker reads as no marker" posture applies here,
    so `coord notify` degrades to ITS pre-#2587 behaviour rather than a
    corrupt file silently blocking every future notify pass.
    """
    import time as _time  # noqa: PLC0415

    from coord.commands.drive_queue import read_roll_pending  # noqa: PLC0415

    pending = read_roll_pending()
    if pending is None:
        return False
    return not pending.expired(_time.time() if now is None else now)


def run(
    config: Config,
) -> tuple[
    list[Transition],
    list[StuckDetection],
    list[NeedsAttentionDetection],
    list[StalledDetection],
    list[LivenessStallDetection],
    list["PhantomRowHeal"],
    list["StuckTestStateHeal"],
]:
    """Detect and post all pending transitions, stuck signals, #846
    needs-attention detections, #1441 stalled-pipeline detections, #2048
    liveness-auditor stalls, #2536 phantom-row auto-heals, and #2803 stuck
    test_state='running' auto-heals.

    Also dispatches any pending reviews found on the saved board so that
    ``coord notify`` acts as a reliable review-dispatch trigger in addition
    to ``coord status --reconcile``.

    Returns (posted_transitions, posted_stuck, posted_needs_attention,
    posted_stalled, posted_liveness, posted_phantom_healed,
    posted_stuck_test_state_healed). Each of the liveness, phantom-healed
    and stuck-test-state-healed entries was appended rather than inserted,
    following #1441's own precedent: any existing caller unpacking a
    shorter tuple positionally breaks loudly, which is a good thing (it
    means the CLI/board/TUI surfacing was actually wired up, not silently
    skipped). ``posted_liveness`` is always ``[]`` when
    ``config.pipeline.liveness_auditor.enabled`` is ``False`` (the
    default); ``posted_phantom_healed`` is always ``[]`` when
    ``config.pipeline.auto_heal_phantom_rows`` is ``False`` (not the
    default — see that field's docstring); ``posted_stuck_test_state_healed``
    is always ``[]`` when ``config.pipeline.auto_heal_stuck_test_state`` is
    ``False`` (not the default — see that field's docstring).
    """
    # Refresh the agent-host cache so _try_parse_and_post_review (and any
    # other helper using _agent_host) can resolve hostnames without
    # threading config through every call.
    global _AGENT_HOSTS
    _AGENT_HOSTS = {m.name: m.host for m in config.machines}

    # #2464-review: open this pass's Test-verdict confirmation budget.  Same
    # reason as `_run_drain_locked` — this is the other entrypoint a pass can
    # come in through (the CLI, and the daemon's `/notify` handler, which
    # invokes the `coord notify` callback rather than `run_drain`).
    from coord.confirm_test import begin_confirmation_pass  # noqa: PLC0415

    begin_confirmation_pass()

    # #2587: while a fleet roll is pending (`coord release propagate`/
    # `nightly-window` armed the marker, waiting for the drive-queue tick's
    # next inter-drive gap), this pass must dispatch no NEW legs — smoke,
    # review, an auto-loop fix/re-review, or a stalled-pipeline action. This
    # is the exact gap the 2026-08-22 incident hit: a review for #2540 and a
    # work dispatch for #2541 both landed within the drain's first minute,
    # because nothing had ever told `coord notify` a drain was in progress.
    # Detecting/posting completion, stuck, needs-attention, and liveness
    # signals below is UNAFFECTED — those advance legs already in flight and
    # are exactly what lets the queue keep draining toward the gap the tick
    # is waiting for; see `_roll_pending_blocks_new_dispatch`'s docstring for
    # why this reads the marker but never writes it.
    _roll_pending = _roll_pending_blocks_new_dispatch()

    # Step 0 (#2975): same head start `_run_drain_locked` takes, and for the
    # identical reason — dispatch pending Test-stage smoke / PR-opens /
    # reviews from the board exactly as it reads RIGHT NOW, before the
    # transition-detection loop below gets anywhere near a `confirm_branch`
    # call that can hold `notify.lock` for up to `CONFIRM_PASS_BUDGET_
    # SECONDS`. Gated on `_roll_pending` like every other NEW-leg dispatch in
    # this function (#2587) — the later calls to the same three functions,
    # a few dozen lines down, repeat this after the loop below has had a
    # chance to add anything newly eligible; this is a head start, not a
    # replacement, and all three are idempotent so calling each twice costs
    # only a second, mostly-empty scan.
    if not _roll_pending:
        try:
            _dispatch_board_pending_pr_opens(config)
        except Exception:  # noqa: BLE001
            pass
        try:
            _dispatch_board_pending_smoke(config)
        except Exception:  # noqa: BLE001
            pass
        try:
            _dispatch_board_pending_reviews(config)
        except Exception:  # noqa: BLE001
            pass

    # #522: one terminal-state cache shared across every gh-hitting check in
    # this notify run (the auto-loop review/fix dispatches below, and the
    # #1441 stalled-pipeline sweep at the end), so a burst of activity for
    # the same merged/closed issue (the #349 ×4 case) costs a single `gh`
    # round-trip, not one per caller.
    terminal_cache: dict = {}

    # Collect (transition, record, entry) tuples for review completions so we
    # can feed them to the auto-loop after all notifications are posted.
    review_completions: list[tuple[Transition, dict, dict]] = []
    # Collect (transition, record) tuples for completed fix workers so we can
    # dispatch a fresh review against each one after notifications are posted.
    fix_completions: list[tuple[Transition, dict]] = []

    posted: list[Transition] = []
    for transition, record, entry in detect_transitions(config):
        try:
            post_transition(transition, record, entry)
        except Exception:  # noqa: BLE001 — surface to caller; continue with rest
            continue
        posted.append(transition)
        # Track completed reviews for auto-loop processing below.
        from coord.comments import EVENT_COMPLETION  # noqa: PLC0415
        from coord.auto_loop import FIX_DISPATCH_TYPES  # noqa: PLC0415
        if (
            record.get("type") == "review"
            and transition.event == EVENT_COMPLETION
        ):
            review_completions.append((transition, record, entry))
        # Track completed fix workers (type in FIX_DISPATCH_TYPES,
        # review_of_assignment_id set, title starts with "[fix-") for
        # auto-loop re-review dispatch. #1176 review: this used to hardcode
        # type == "work", which meant a completed type="test-author" fix
        # (added by #1176 itself) never reached run_for_fix_transition —
        # the same class of bug as #1141 ("test-author was never added to
        # WORK_LIKE_TYPES"). FIX_DISPATCH_TYPES is the single source of
        # truth for what _dispatch_fix can emit, so a future fix-dispatch
        # type can't reintroduce this gap silently.
        elif (
            record.get("type") in FIX_DISPATCH_TYPES
            and transition.event == EVENT_COMPLETION
            and record.get("review_of_assignment_id")
            and (record.get("issue_title") or "").startswith("[fix-")
        ):
            fix_completions.append((transition, record))

    # #3314: re-poll agents for any claude_session_id the transition loop
    # above missed — see retry_pending_claude_session_id_captures' docstring
    # for the timing race this recovers from. Pure local bookkeeping (no
    # GitHub post, no new dispatch), so it isn't gated on `_roll_pending` and
    # doesn't get its own bucket in this function's return tuple, matching
    # _capture_cost/_capture_smoke_tests/_capture_completion_summary above.
    try:
        retry_pending_claude_session_id_captures(config)
    except Exception:  # noqa: BLE001
        log.exception("retry_pending_claude_session_id_captures: unexpected error")

    # Also detect and post stuck signals
    stuck_posted: list[StuckDetection] = []
    for detection, record in detect_stuck(config):
        try:
            post_stuck(detection, record)
        except Exception:  # noqa: BLE001
            continue
        stuck_posted.append(detection)

    # #846: coordinator backstop for long-running / non-converging
    # assignments. Best-effort, non-fatal — one bad record must not sink the
    # rest of the notify run.
    needs_attention_posted: list[NeedsAttentionDetection] = []
    try:
        for detection, record in detect_needs_attention(config):
            try:
                post_needs_attention(detection, record)
            except Exception:  # noqa: BLE001
                continue
            needs_attention_posted.append(detection)
    except Exception:  # noqa: BLE001
        log.exception("detect_needs_attention: unexpected error")

    # #2536: fleet-wide phantom-row self-heal — a `running` row whose
    # session its own recorded machine confirms is dead, aged well past its
    # own needs-attention threshold, gets the same non-destructive recovery
    # `coord diagnose --reset` performs by hand, automatically. Runs right
    # after the needs-attention scan above (same "long-running row" concern,
    # acted on rather than only narrated) and before the dispatch steps
    # below, so a slot this sweep frees is visible to them in the same pass.
    # Best-effort, non-fatal — mirrors every other sweep in this function.
    phantom_healed_posted: list["PhantomRowHeal"] = []
    try:
        phantom_healed_posted = _sweep_phantom_rows(config)
    except Exception:  # noqa: BLE001
        log.exception("_sweep_phantom_rows: unexpected error")

    # #2803: fleet-wide stuck test_state='running' watchdog — a work row
    # whose Test-stage child already reached a terminal status (or was never
    # created at all) but whose verdict never propagated to the parent, well
    # past the ordinary write-propagation lag. Runs right after the phantom-
    # row sweep above (same "long-running row this daemon can act on itself"
    # concern) and before the smoke dispatch below, so a row this sweep
    # clears is redispatched in this same pass. Best-effort, non-fatal —
    # mirrors every other sweep in this function.
    stuck_test_state_healed_posted: list["StuckTestStateHeal"] = []
    try:
        stuck_test_state_healed_posted = _sweep_stuck_test_state(config)
    except Exception:  # noqa: BLE001
        log.exception("_sweep_stuck_test_state: unexpected error")

    # Dispatch pending Test-stage smoke from the saved board (#1426;
    # best-effort, non-fatal). Runs BEFORE review dispatch to mirror the
    # pipeline's Work -> Test -> Review order, though ordering isn't load-
    # bearing here: dispatch_pending_reviews already holds review dispatch
    # until test_state is passed/skipped regardless of which runs first in
    # a given pass.
    #
    # #2587: both this and the review dispatch just below are NEW-leg
    # dispatch — skipped while `_roll_pending` is true, same posture the
    # drive-queue tick takes under a pending roll.
    if not _roll_pending:
        # #2844: open PRs for work-leg completions still missing one, before
        # smoke/review dispatch — see _dispatch_board_pending_pr_opens.
        try:
            _dispatch_board_pending_pr_opens(config)
        except Exception:  # noqa: BLE001
            pass

        try:
            _dispatch_board_pending_smoke(config)
        except Exception:  # noqa: BLE001
            pass

        # Dispatch pending reviews from the saved board (best-effort, non-fatal).
        try:
            _dispatch_board_pending_reviews(config)
        except Exception:  # noqa: BLE001
            pass

    # Post findings for done-review assignments that were never processed
    # (e.g. agent reported 'cancelled', user manually marked done, or notify
    # ran at the wrong time).  Best-effort, non-fatal.
    try:
        post_orphaned_review_findings(config)
    except Exception:  # noqa: BLE001
        log.exception("post_orphaned_review_findings: unexpected error")

    # #4140: automatic counterpart to `coord backfill-review-cost` — a
    # review leg can go terminal with no cost ever captured through paths
    # the sweep above doesn't revisit (never reached status='done', or did
    # but the log had nothing to capture at that moment). Runs right after
    # the orphaned-findings sweep since both walk terminal review rows;
    # best-effort, non-fatal, like every other sweep in this function.
    try:
        sweep_missing_review_cost(config)
    except Exception:  # noqa: BLE001
        log.exception("sweep_missing_review_cost: unexpected error")

    # Auto-loop: for each completed review, optionally dispatch a fix worker.
    # Runs after notify posts the completion comment so GitHub has the full
    # review body before any fix briefing references "previous findings".
    # #2587: a fix worker is a NEW leg — skipped while `_roll_pending` is
    # true. The review completion itself was still posted above (unaffected
    # — that's advancing an existing leg, not starting one).
    if review_completions and not _roll_pending:
        try:
            from coord.auto_loop import run_for_review_transition  # noqa: PLC0415
            for transition, record, entry in review_completions:
                try:
                    actions = run_for_review_transition(
                        transition.assignment_id, record, entry, config,
                        terminal_cache=terminal_cache,
                    )
                    for action in actions:
                        log.info(
                            "auto_loop %s: %s (assignment=%s)",
                            action.kind, action.detail, action.assignment_id,
                        )
                except Exception:  # noqa: BLE001
                    log.exception(
                        "auto_loop: error processing review %s",
                        transition.assignment_id,
                    )
        except Exception:  # noqa: BLE001
            log.exception("auto_loop: unexpected error in review completion loop")

    # Auto-loop: for each completed fix worker, dispatch a fresh review so
    # the review → fix → re-review cycle closes without manual coord pr invocations.
    # Runs after review_completions so a simultaneous review + fix completion
    # in the same notify run is handled review-first.
    # #2587: a fresh review is a NEW leg — skipped while `_roll_pending` is
    # true, same reasoning as the review-completion block above.
    if fix_completions and not _roll_pending:
        try:
            from coord.auto_loop import run_for_fix_transition  # noqa: PLC0415
            for transition, _record in fix_completions:
                try:
                    actions = run_for_fix_transition(
                        transition.assignment_id, config,
                        terminal_cache=terminal_cache,
                    )
                    for action in actions:
                        log.info(
                            "auto_loop fix_transition %s: %s (assignment=%s)",
                            action.kind, action.detail, action.assignment_id,
                        )
                except Exception:  # noqa: BLE001
                    log.exception(
                        "auto_loop: error processing fix completion %s",
                        transition.assignment_id,
                    )
        except Exception:  # noqa: BLE001
            log.exception("auto_loop: unexpected error in fix completion loop")

    # #1441/#1478: sweep for pipeline rows whose auto-loop transition
    # already fired once but which are now stuck on a precondition that
    # landed too late (the vimcode #602 reference case), post a diagnostic
    # (or, when `pipeline.auto_dispatch_stalled` is on, act). Runs last,
    # after the review/fix auto-loop above has had a chance to act on THIS
    # pass's transitions, so a row that just got a fresh fix/review
    # dispatched above is not also flagged as stalled in the same pass.
    # Best-effort, non-fatal — mirrors the #846 needs-attention block above;
    # the crucial difference from `reconcile()`-only sweepers (see
    # docs/OPERATING_GOTCHAS.md §7) is that this runs from `coord notify`.
    # #2587: `_sweep_stalled_pipeline` can itself dispatch (a fresh
    # review/fix/conflict-fix — `config.pipeline.auto_dispatch_stalled`),
    # not just report, so the whole sweep is skipped while `_roll_pending`
    # is true rather than threading the flag through its own dispatch
    # decision. The cost is one pass of stalled-pipeline diagnostics not
    # posted; bounded by the marker's own TTL (`RollPending.expired`), same
    # as every other #2587 deferral.
    stalled_posted: list[StalledDetection] = []
    if not _roll_pending:
        try:
            stalled_posted = _sweep_stalled_pipeline(config, terminal_cache=terminal_cache)
        except Exception:  # noqa: BLE001
            log.exception("detect_stalled_pipeline: unexpected error")

    # #2048: cheap per-turn liveness auditor. Best-effort, non-fatal —
    # mirrors the #846 needs-attention block above. Entirely a no-op
    # (returns [] immediately, no subprocess, no DB write) unless
    # config.pipeline.liveness_auditor.enabled is set.
    liveness_posted: list[LivenessStallDetection] = []
    try:
        for detection, record in detect_liveness_stall(config):
            try:
                post_liveness_stall(detection, record)
            except Exception:  # noqa: BLE001
                continue
            liveness_posted.append(detection)
    except Exception:  # noqa: BLE001
        log.exception("detect_liveness_stall: unexpected error")

    return (
        posted,
        stuck_posted,
        needs_attention_posted,
        stalled_posted,
        liveness_posted,
        phantom_healed_posted,
        stuck_test_state_healed_posted,
    )
