"""Reconcile the coordinator's board with live agent server state."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid

from pathlib import Path

import httpx

from typing import TYPE_CHECKING

from coord.config import INTERACTIVE_SESSION_TYPES, Config
from coord.dispatch import AGENT_PORT, ASSIGN_POST_TIMEOUT_SECS
from coord.dispatch_liveness import check_dispatch_liveness, record_dispatch_refusal
from coord.models import (
    WORK_LIKE_TYPES,
    Assignment,
    Board,
    Machine,
    trust_issue_closed_for,
)
from coord.platform_paths import default_coord_dir

if TYPE_CHECKING:
    from coord.failure_class import FailureClassification
    from coord.merge_queue import QueuedMerge

# #2639: bounds the per-row file-content fetch count in sweep (h)'s
# falsely-merged audit (reconcile_board_merges) — a branch with a huge diff
# (e.g. a generated-file sweep) must not turn one row's audit into hundreds
# of `gh api contents` round-trips. The first differing file is enough to
# flag the row; this only limits how many files are checked before giving up
# and treating a huge, all-matching-so-far diff as inconclusive (fail open).
_FALSE_MERGE_AUDIT_MAX_FILES = 20

# #2989: bounds the OUTER candidate set of that same sweep — the loop #2639
# left unbounded. Without it the set is proportional to project history
# (1,302 rows on the drive host, +1 per merge, never shrinking), re-probed
# every 30s. This is a per-pass ceiling applied newest-first as a backstop
# behind the persistent terminal marker (`state.mark_false_merge_audit_
# clean`); the older tail drains over subsequent passes as newer rows are
# confirmed and drop out permanently. Not applied to a targeted
# `--issue N` audit.
_FALSE_MERGE_AUDIT_MAX_ROWS = 50

# #2989: how often the sweep may run when the caller opts into throttling
# (the daemon's reconcile tick does; a manual `coord reconcile-merges` does
# not). It detects a rare, non-urgent condition — a merged-marked row whose
# branch still differs from base — which is an hourly sweep, not a
# twice-a-minute one.
_FALSE_MERGE_AUDIT_MIN_INTERVAL_SECONDS = 3600.0


def _query_agent(host: str, port: int = AGENT_PORT, timeout: float = 5.0) -> dict | None:
    try:
        resp = httpx.get(f"http://{host}:{port}/status", timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, httpx.TimeoutException):
        return None


# Terminal statuses an agent reports in its /status `completed` history,
# mapped to the board terminal status we persist. (#625)
#
# #2234/#3164/#3931: "refused_policy" (coord.agent.REFUSED_POLICY),
# "refused_premise" (coord.agent.REFUSED_PREMISE) and "needs_decomposition"
# (coord.agent.NEEDS_DECOMPOSITION) join "advisory" as their own pass-through
# entries — WITHOUT this, `reconcile_completed_assignments` below (the
# daemon's passive tick, the primary production path a completion is first
# observed on) reads `terminal = _AGENT_TERMINAL_STATUS.get(...)` as `None`
# for an unrecognised status and just `continue`s, leaving the board row on
# `status="running"` FOREVER — the opposite of #2234's goal (the row would
# look perpetually in-flight, `active_count` would never clear, and `coord
# drive` would wait forever instead of ever reaching the terminal-status
# branch that avoids spending an attempt).
_AGENT_TERMINAL_STATUS = {
    "done": "done",
    "advisory": "advisory",
    "refused_policy": "refused_policy",
    "refused_premise": "refused_premise",
    "needs_decomposition": "needs_decomposition",
    "failed": "failed",
    "cancelled": "failed",
}


# ── #2275: the agent has no record of this assignment ──────────────────────
#
# Pinned reason string, written verbatim to `assignments.failure_reason` when
# the no-record arm below reconciles a row.  Asserted on by
# `tests/test_reconcile_no_agent_record.py` and (deliberately) the only thing
# a human or a downstream reader has to grep for to understand why a row went
# terminal without a worker verdict.
NO_AGENT_RECORD_REASON = (
    "agent has no record of this assignment (present in neither its /status "
    "`active` nor `completed` list) — the worker process is gone: the agent "
    "restarted with its state lost, the machine rebooted, or the completion "
    "rolled off the capped history before anything observed it (#2275)"
)

# Minimum age (seconds since `dispatched_at`) before the no-record arm will
# reconcile a row.
#
# The positive disproof — "in neither list" — is what makes this arm safe;
# this window is the belt to its braces, and exists for exactly one shape:
# `AgentServer.assign()` builds the worktree BEFORE taking `self._lock` to
# insert into `self._assignments` (see the identical race window called out in
# `clean_worktrees`).  Any dispatch path that learns an assignment id and
# writes a `running` board row without waiting for that insert would otherwise
# hand this arm a row the agent genuinely will know about a moment later.  Two
# minutes is orders of magnitude longer than that window and orders of
# magnitude shorter than the 11 hours #2208 burned, so it costs nothing real.
#
# It is NOT a restart grace window — see `reconcile_completed_assignments`'
# docstring for why an agent restart does not produce a mass reap.
_NO_RECORD_GRACE_SECONDS = 120.0

# #2547: substring common to both `NO_AGENT_RECORD_REASON` and
# `_no_agent_record_branch_reason`'s output — the only thing distinguishing a
# `_reconcile_no_agent_record` GUESS from any other way a row goes terminal
# (a real agent-reported completion, a `coord diagnose --reset`, ...). Used by
# `reconcile_late_agent_reports` below to find rows this arm guessed at,
# without a schema migration. If either reason string above changes, this
# must change with it.
_NO_AGENT_RECORD_GUESS_MARKER = (
    "agent has no record of this assignment (present in neither its"
)

# #2547: how long after a `_reconcile_no_agent_record` GUESS a late,
# authoritative agent completion report is still allowed to correct it.
# `_reap` itself can run for minutes after the worker subprocess exits (git
# push, cleanup, its own status classification) — long enough for the
# no-record arm's positive disproof ("in neither `active` nor `completed`")
# to catch the assignment mid-reap and guess wrong, exactly like
# coord-portal#129 / claude-coordinator#2547's assignment `c2120f7206ec`.
# Six hours is generous margin over any real reap duration while still being
# bounded — this correction pass must never become an unbounded full-history
# rescan.
_LATE_REPORT_CORRECTION_WINDOW_SECONDS = 6 * 3600.0

# The only statuses `reconcile_late_agent_reports` will ever correct a guess
# INTO. `done` is deliberately excluded — exactly like
# `_reconcile_no_agent_record` itself never writes `done` (see its
# docstring): promoting an already-terminal row straight to `done` here would
# skip every side effect a real completion normally goes through (the #1616
# notify drain, review-verdict capture, Test-stage propagation), which this
# passive correction pass has no business doing. A row whose real status
# turns out to be `done` is left on its (safe, conservative) `failed`/
# `advisory` guess — a human or `coord notify` can still promote it.
_LATE_REPORT_SAFE_TARGETS = frozenset(
    {
        "failed", "advisory", "refused_policy", "refused_premise",
        "needs_decomposition",
    }
)

# #4303: the CURRENT-status set `reconcile_late_agent_reports` will revisit —
# everything in `_LATE_REPORT_SAFE_TARGETS` (a `_reconcile_no_agent_record`
# guess) PLUS `lost` (a `_reconcile_host_unreachable` guess). Deliberately a
# separate constant from `_LATE_REPORT_SAFE_TARGETS` rather than adding
# `"lost"` to it directly: that frozenset ALSO bounds the CORRECTION TARGET
# (line below, "terminal not in _LATE_REPORT_SAFE_TARGETS"), and a late report
# must never correct one guess straight into another guessed state — only
# into a real agent-reported verdict.
_LATE_REPORT_RECOGNIZED_GUESS_STATUSES = _LATE_REPORT_SAFE_TARGETS | {"lost"}


def is_attended_session(a: object) -> bool:
    """True when *a* is a human-attended session, not an agent subprocess (#2275).

    The exclusion that keeps the no-record arm in
    :func:`reconcile_completed_assignments` from reaping live work.  An
    attended session is launched into tmux/a PTY by ``coord assign
    --interactive`` — it is not an agent subprocess, so it appears in NEITHER
    the agent's ``active`` list NOR its ``completed`` list, for its whole
    life.  Without this check the no-record arm would reap every attended
    session the moment it started, which is the #1658 failure mode (reaping
    live headless workers) pointed at a human's own terminal.

    Two independent discriminators, either of which is sufficient — this is a
    reaping path, so it is deliberately over-inclusive:

    * ``provider_name == "claude-pty"`` — stamped by every ``--interactive``
      dispatch (the same discriminator :func:`is_interactive_merge_session`
      and :meth:`coord.config.PipelineConfig.attention_threshold_for` use).
      This is the load-bearing one: an interactive ``--fix-of``/
      ``--review-of``/``--smoke-of`` session shares its ``type`` with a
      headless counterpart, so only ``provider_name`` tells them apart.
    * ``type in`` :data:`coord.config.INTERACTIVE_SESSION_TYPES` — the
      chat/troubleshoot/audit/refinement family, which has no headless
      counterpart at all and never goes near an agent.

    Dead attended sessions are reaped by their own path
    (:func:`coord.interactive.reap_stale_interactive_sessions`, called from
    :func:`reconcile`), which probes the actual tmux server rather than
    inferring death from an agent's silence.  That is the correct instrument
    for them; this one must stay out of the way.
    """
    if getattr(a, "provider_name", None) == "claude-pty":
        return True
    return getattr(a, "type", None) in INTERACTIVE_SESSION_TYPES


def agent_has_no_record(status: dict, assignment_id: str) -> bool:
    """True when *status* positively shows the agent knows nothing of *assignment_id*.

    #2275's whole point: ``/status`` carries ``active`` (everything the agent
    has a live subprocess for) and ``completed`` (its capped terminal
    history).  An id in NEITHER is a **positive statement** about the agent's
    state — "no record" — not an inference from silence, which is what the
    old ``entry is None → continue`` conflated with "still running".

    Fail-open on a payload that doesn't carry both keys.  A response missing
    ``active`` cannot support the disproof (we would be inferring from
    absence again, exactly the bug), so it is treated as "cannot tell" and
    the caller leaves the row alone.  This also means an older agent build,
    or any future ``/status`` variant, degrades to today's behaviour rather
    than to a reap.
    """
    if not isinstance(status, dict):
        return False
    active = status.get("active")
    completed = status.get("completed")
    if not isinstance(active, list) or not isinstance(completed, list):
        return False
    for entries in (active, completed):
        for e in entries:
            if isinstance(e, dict) and e.get("id") == assignment_id:
                return False
    return True


def _no_record_grace_elapsed(a: Assignment, *, now: float | None = None) -> bool:
    """True when *a* is old enough for the no-record arm (:data:`_NO_RECORD_GRACE_SECONDS`).

    A row with no ``dispatched_at`` at all is eligible: the grace window
    guards a dispatch-time race, and a row that never recorded a dispatch
    time is not in one.
    """
    dispatched_at = getattr(a, "dispatched_at", None)
    if not dispatched_at:
        return True
    try:
        dispatched = float(dispatched_at)
    except (TypeError, ValueError):
        return True
    return (time.time() if now is None else now) - dispatched >= _NO_RECORD_GRACE_SECONDS


# ── #4303: a `running` assignment stuck on a continuously-unreachable host ──
#
# Before this, an unreachable agent hit a bare `continue` in
# `reconcile_completed_assignments` — "leave the row, retry next tick" — with
# no bound at all. A host that goes offline (Tailscale drops it, sshd times
# out at the banner) left its `running` row exactly there until the host
# physically came back, however long that took (quadrafiles#48's Test leg:
# 5.5 hours). `coord drive-queue remove`/`add` didn't help (the new drive saw
# the still-"running" smoke and waited on it), and the only way out was a
# manual `coord stop <id>`.
#
# The fix tracks how long EACH MACHINE's `/status` has been continuously
# failing — never how long any one assignment has been running, since a
# genuinely long leg on a healthy host must not trip this — and reaps every
# `running` row on it to `lost` once that streak crosses
# :data:`HOST_UNREACHABLE_LOST_MINUTES`. `lost` is deliberately its own
# terminal state, not `failed`: the machine disappeared, which is evidence
# about the HOST, not a verdict on the work (the same #2553/#1605 reasoning
# `_reconcile_no_agent_record` already applies to "the agent forgot").
#
# Tracked in a tiny local JSON sidecar file, the same pattern
# `coord.machine_fault`/`coord.machine_pause` already use for per-machine
# state that does not belong in the SQLite board (it answers "how long has
# THIS clock's view of the machine been bad", not anything the board itself
# needs to persist across a schema migration). Keyed by `machine_name` (not
# the raw host string) so it lines up with every other per-machine
# identifier this module already uses (`Assignment.machine_name`,
# `coord.smoke.SmokeAttempt.machine_name`) — `coord.board_doctor`'s own
# host-unreachable classifier (#4303) reads the exact same function rather
# than re-deriving the streak a second way (#2096: "one question, one
# answer").
HOST_UNREACHABLE_LOST_MINUTES = float(
    os.environ.get("COORD_HOST_UNREACHABLE_LOST_MINUTES", "20")
)

#: #4303: the only writer of a machine's unreachable streak
#: (:func:`record_machine_unreachable`) fires from
#: :func:`reconcile_completed_assignments`'s own poll of a `running` row —
#: once that row is reaped, nothing polls the machine again until something
#: new dispatches there, so the streak's ``since`` can sit frozen at the
#: original outage time long after the host has genuinely recovered. A
#: dispatch-time poll (a transient `/assign` failure unrelated to this
#: machine's own health — a one-off network blip) must not be read against
#: that frozen, hours-old ``since``. :func:`machine_unreachable_minutes`
#: treats the streak as broken (returns ``None``) once this many seconds
#: have passed with NO recorded failure — "a tick or two" past the ~30s
#: tick cadence — rather than only ever clearing on an explicit successful
#: contact (late-report poll, successful `/assign`), which a single
#: transient blip with no other traffic to that host would never reach.
HOST_UNREACHABLE_STREAK_IDLE_SECONDS = float(
    os.environ.get("COORD_HOST_UNREACHABLE_STREAK_IDLE_SECONDS", "300")
)

#: Substring embedded in every reason this module writes for a #4303 reap —
#: the one thing distinguishing this module's own host-unreachable diagnosis
#: from an ordinary worker-authored failure. Parsed back out by
#: :func:`reconcile_late_agent_reports` (so a late, authoritative report from
#: the recovered host can correct a `lost` guess) and by
#: :mod:`coord.board_doctor`'s host-unreachable cause classifier.
HOST_UNREACHABLE_REASON_MARKER = "host-unreachable: "

_MACHINE_UNREACHABLE_FILENAME = "machine_unreachable.json"


def _machine_unreachable_state_path() -> Path:
    """Resolve the #4303 unreachable-streak state file path.

    ``$COORD_MACHINE_UNREACHABLE_STATE`` overrides first — the same seam
    ``coord.machine_fault``'s own ``_state_path`` uses, so a test can
    redirect this with a one-line ``monkeypatch.setenv`` instead of writing
    to the operator's real ``~/.coord``.
    """
    override = os.environ.get("COORD_MACHINE_UNREACHABLE_STATE")
    if override:
        return Path(override).expanduser()
    return default_coord_dir() / _MACHINE_UNREACHABLE_FILENAME


def _load_machine_unreachable_raw() -> dict:
    path = _machine_unreachable_state_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _save_machine_unreachable_raw(data: dict) -> None:
    path = _machine_unreachable_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write: tempfile in the same dir then rename — same pattern
    # `coord.machine_fault._save_raw` uses for its sibling file, so a
    # crashed writer can never leave a partially-written file in place.
    fd, tmp = tempfile.mkstemp(
        prefix=".machine_unreachable.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def record_machine_unreachable(machine_name: str, *, now: float | None = None) -> float:
    """Record *machine_name* as unreachable right now.

    Idempotent for an already-in-progress streak: returns the time the
    CURRENT continuous streak started, never resetting ``since`` on a
    repeat call — otherwise every poll would restart the clock and the
    streak could never cross the threshold.

    ``last_failed_at`` IS updated on every call, repeat or not (#4303) —
    it is what :func:`machine_unreachable_minutes` uses to tell an
    ongoing outage (failures keep arriving, every tick) from a stale
    record nothing has refreshed since the host recovered.
    """
    moment = now if now is not None else time.time()
    data = _load_machine_unreachable_raw()
    existing = data.get(machine_name)
    if isinstance(existing, dict) and isinstance(existing.get("since"), (int, float)):
        since = float(existing["since"])
        data[machine_name] = {"since": since, "last_failed_at": moment}
        _save_machine_unreachable_raw(data)
        return since
    data[machine_name] = {"since": moment, "last_failed_at": moment}
    _save_machine_unreachable_raw(data)
    return moment


def clear_machine_unreachable(machine_name: str) -> None:
    """Reset *machine_name*'s unreachable streak — call this the moment its
    agent answers ``/status`` again, so a later outage starts a fresh clock
    rather than inheriting one that already elapsed."""
    data = _load_machine_unreachable_raw()
    if machine_name in data:
        del data[machine_name]
        _save_machine_unreachable_raw(data)


def machine_unreachable_minutes(
    machine_name: str, *, now: float | None = None
) -> float | None:
    """Minutes *machine_name* has been CONTINUOUSLY unreachable right now,
    or ``None`` when it has no unreachable streak recorded (the
    overwhelmingly common case: the machine answered the last time anything
    polled it, or nothing ever has) — OR when a streak IS recorded but has
    gone idle longer than :data:`HOST_UNREACHABLE_STREAK_IDLE_SECONDS`
    (#4303).

    That idle check matters because a poll of a `running` row is not the
    ONLY thing that can refresh this streak: :func:`reconcile_late_agent_reports`
    (#4555) also re-polls a machine whose only rows are `lost`
    host-unreachable guesses, for as long as one of them is still inside
    its own correction window, specifically so an ONGOING outage keeps
    this streak alive past the reap. Once that window lapses too (or for
    a transient `/assign`-time failure unrelated to this machine's own
    health), nothing refreshes it further, and this idle check is what
    stops a stale streak's ``since`` from being read as if the outage were
    still happening long after the host has genuinely recovered.
    """
    entry = _load_machine_unreachable_raw().get(machine_name)
    if not isinstance(entry, dict):
        return None
    since = entry.get("since")
    if not isinstance(since, (int, float)):
        return None
    moment = now if now is not None else time.time()
    # `last_failed_at` defaults to `since` for a record predating this
    # field — the pre-#4303-fix on-disk shape some operators' hosts still
    # carry, which must read exactly as it always has rather than as an
    # already-idle streak the instant this code ships.
    last_failed_at = entry.get("last_failed_at", since)
    if not isinstance(last_failed_at, (int, float)):
        last_failed_at = since
    if (moment - last_failed_at) > HOST_UNREACHABLE_STREAK_IDLE_SECONDS:
        return None
    return (moment - since) / 60.0


def _reconcile_host_unreachable(
    a: Assignment,
    aid: str,
    machine_name: str,
    host: str,
    unreachable_minutes: float,
    update_state_fn,
    reconciled: list[dict],
) -> None:
    """#4303: flip a ``running`` row to ``lost`` once its machine's
    ``/status`` has failed continuously for
    :data:`HOST_UNREACHABLE_LOST_MINUTES`.

    ``lost`` — never ``done`` (no verdict was ever produced; recording one
    would manufacture a pass, the same #1534/#2275 reasoning every other arm
    in this module applies) and never ``failed`` on its own account either,
    so a human or ``coord diagnose`` reading the row can tell "the code
    failed" apart from "the box vanished" at a glance, and so a terminal
    ``lost`` is never mistaken for a test/review verdict by anything that
    gates on one.

    Mirrors :func:`_reconcile_no_agent_record`'s #1605 Test-stage
    propagation exactly: a ``type="smoke"`` row's PARENT work row would
    otherwise sit at ``test_state="running"`` forever, so this clears it the
    same ``environmental=True`` way — which is what lets
    :func:`coord.smoke.dispatch_pending_smoke` pick the Test stage back up
    on its own next tick. That re-dispatch already routes around the dead
    machine for free: a ``POST /assign`` to an unreachable agent fails and
    :func:`coord.smoke._walk_candidates_and_dispatch` tries the next
    capability-matched candidate (#1672); :func:`coord.smoke.
    _report_unroutable_smoke` additionally parks the row (rather than
    retrying forever) once EVERY remaining candidate is itself
    host-unreachable for the same threshold.

    A ``type="review"`` row's PARENT work row would otherwise sit at
    ``review_state="dispatched"`` forever (:func:`coord.review.
    dispatch_pending_reviews` only ever picks up ``None``/``"pending"``), so
    this calls :func:`coord.state.mark_work_leg_review_pending` — the same
    narrow, verdict-guarded primitive ``coord diagnose --stage review
    --reset`` already uses — which clears it for a fresh re-dispatch
    (excluding the dead machine the same way the Test-stage case does).
    """
    reason = (
        f"{HOST_UNREACHABLE_REASON_MARKER}{host} — machine {machine_name!r} "
        f"has failed `/status` continuously for {unreachable_minutes:.1f} "
        f"minutes (threshold {HOST_UNREACHABLE_LOST_MINUTES:.0f}, #4303). "
        "The worker process is unreachable, not evidence it failed or "
        "succeeded — recorded `lost`, never a test/review verdict, and "
        "re-dispatchable once a capable machine answers."
    )
    update_state_fn(
        assignment_id=aid,
        terminal_status="lost",
        branch=a.branch,
        review_state=None,
        failure_reason=reason,
        exit_code=None,
    )
    if a.type == "smoke":
        from coord.smoke import (  # noqa: PLC0415
            finalize_smoke_fanout,
            smoke_leg_capabilities,
        )

        # #4143-style split: a #3182 fan-out leg self-records onto its OWN
        # row and folds the aggregate immediately, exactly like
        # `_reconcile_no_agent_record`'s identical branch above.
        leg_caps = smoke_leg_capabilities(a.issue_title)
        if leg_caps is not None:
            propagate_smoke_terminal_failure(
                parent_assignment_id=aid,
                failure_reason=reason,
                fanout_parent_id=a.review_of_assignment_id,
                environmental=True,
            )
            if a.review_of_assignment_id:
                finalize_smoke_fanout(a.review_of_assignment_id)
        else:
            propagate_smoke_terminal_failure(
                parent_assignment_id=a.review_of_assignment_id,
                failure_reason=reason,
                environmental=True,
            )
    elif a.type == "review" and a.review_of_assignment_id:
        # #4303: the Review-stage sibling of the smoke clear above — a dead
        # review leg must not leave the parent work row's `review_state`
        # stuck at `"dispatched"` forever (`dispatch_pending_reviews` only
        # ever picks up a row whose `review_state` is `None`/`"pending"`).
        # `mark_work_leg_review_pending` is the existing, narrowly-scoped
        # primitive `coord diagnose --stage review --reset` already uses for
        # exactly this (guarded on `review_verdict IS NULL`, so a work leg
        # that already carries a real verdict is never reopened) — reused
        # here rather than a second hand-rolled write (#2096).
        from coord.state import mark_work_leg_review_pending  # noqa: PLC0415

        mark_work_leg_review_pending(a.review_of_assignment_id)

    reconciled.append(
        {
            "assignment_id": aid,
            "issue_number": a.issue_number,
            "repo": a.repo_name,
            "type": a.type,
            "to_status": "lost",
            "plan_captured": False,
            "reason": reason,
        }
    )


def effective_agent_status(entry: dict) -> str:
    """The agent-reported status for *entry*, with #1534's ``done`` refusal.

    An agent ``completed`` entry that reports ``status="done"`` while ALSO
    carrying a ``usage_limit_reason`` is self-contradictory: the worker was
    killed mid-task by the account's Claude session/weekly usage limit (its
    transcript ends on "You've hit your session limit · resets <time>"), so
    whatever it did or didn't push, it did not *finish*.  Recording that as
    ``done`` is the silent corruption #1534 was filed for — it burns money and
    reports success, and every downstream gate (review dispatch, the
    acceptance gate, the Pipeline view) then behaves as if the slice exists.

    The agent-side reap (``AgentServer._reap``) already refuses this at the
    source as of #1534, but that fix only reaches the fleet after a PyPI
    release and ``coord agent update``.  This is the coordinator-side backstop
    for the interim — and permanently, for agents pinned to an older build.

    Downgraded to ``failed`` rather than ``advisory`` for the same reason
    ``_record_usage_limit_reason`` normalises to ``failed``: a usage-limit kill
    is the one terminal state known safe to re-dispatch unchanged once the
    window resets, whereas ``advisory`` means "a human needs to look".

    Any truthy ``usage_limit_reason`` counts — not just one matching
    :func:`coord.worker_events.is_usage_limit_reason`'s prefix — because
    refusing a ``done`` is the fail-safe direction and the field is only ever
    written by the kill detector.
    """
    raw = (entry.get("status") or "").lower()
    if raw == "done" and entry.get("usage_limit_reason"):
        return "failed"
    return raw


def reconcile_completed_assignments(
    config: Config,
    *,
    board: Board | None = None,
    agent_status_fn=_query_agent,
    update_state_fn=None,
    capture_plan: bool = True,
    commits_ahead_fn=None,
) -> list[dict]:
    """Dispatch-free passive completion reconcile (#625).

    Poll the agent of every RUNNING board assignment; for any the agent
    reports terminal in its ``/status`` ``completed`` history, write the
    terminal status + ``finished_at`` to the board via the issue_store seam
    and (best-effort) capture a plan's structured output.  This reflects a
    headless worker's already-finished state so the board — and the TUI box
    colour — stops lying when the auto-loop (the only other thing that polled
    agents) is turned off.

    Deliberately minimal — it is the WHOLE point of #625 that reflecting a
    termination is *passive* state, decoupled from auto-dispatch so it can
    never re-introduce the dispatch flood:

    * NEVER dispatches work/review.
    * NEVER posts a GitHub comment.
    * Only acts on ``status == "running"`` rows, so it is idempotent — once a
      row is flipped terminal a later tick skips it.

    **#1616 — what runs the side effects this function refuses to (CONTRACT
    CHANGE, read this before adding anything here).**  This function's scope is
    unchanged and must stay unchanged; what changed is *who runs the rest*.
    Until #1616 the parenthetical here read "the single completion/plan comment
    is left to an explicit ``coord notify``" — and on a fleet where
    ``coord-notify.timer`` is deliberately disabled, "an explicit ``coord
    notify``" meant *a live* ``coord drive``'s **stall nudge**, and nothing
    else.  So this function advancing a row to ``done`` was the LAST thing that
    happened to it for as long as 47 minutes (#1122), or forever when no drive
    was running at all (vimcode#611/#613).  ``status`` said done; ``finished_at``
    was NULL, no comment was posted, no review was dispatched, and every surface
    rendered the stage as complete.

    The fix was **not** to widen this function.  The daemon ``_tick_loop`` now
    calls :func:`coord.serve_app._notify_drain_tick` →
    :func:`coord.notify.run_drain` as a SIBLING step immediately after this one,
    which posts the comment, stamps ``finished_at``, backfills the #1076/#1152
    test gate, and dispatches Test + Review under ``~/.coord/notify.lock``.
    That is where pipeline-advancing behaviour belongs; this stays passive.

    This is the failure shape ``docs/OPERATING_GOTCHAS.md`` §7 already names —
    "``reconcile()`` accretes behaviour the automatic drivers never invoke".
    If you are about to add a side effect here because "nothing else runs it",
    that is the bug, not the fix: add it to ``run_drain`` instead, and decide
    deliberately whether it belongs on the daemon's clock at all (work dispatch
    and fix-round dispatch explicitly do NOT — see that docstring).

    One consequence worth knowing when reading a board: a ``type="review"``
    ``done`` is downgraded to ``"finalizing"`` below and only leaves that state
    when the drain captures the verdict.  Pre-#1616 that window was unbounded
    (#1610); it is now bounded by ``COORD_NOTIFY_DRAIN_INTERVAL`` (default 60s).

    Interactive sessions are tmux launches, not agent subprocesses, so they
    never appear in the agent's ``completed`` list — a live attended session
    can't be reaped by this path.  #2275 made that a CHECKED property rather
    than an emergent one: see :func:`is_attended_session`.

    **#2275 — the second reconcile arm: "the agent has no record of it".**
    Until #2275 this function only ever acted on a row it found in the agent's
    ``completed`` history.  Anything else hit a bare ``continue`` whose comment
    read *"still active on the agent (or rolled off history) → leave it"* —
    two cases with opposite correct handling, conflated, both left.  That is
    not a race: ``_COMPLETED_HISTORY_CAP`` is 25, so a leg that dies needs only
    25 further completions on its machine before its id is gone from
    ``/status``, after which nothing on the daemon's 30s clock would ever look
    at that row again.  It cost claude-coordinator#2208 8 hours and both drive
    attempts on an already-green branch; a human running ``coord status``
    cleared it, and the branch was merge-READY 14 minutes later.

    The fix is a positive disproof: ``/status`` carries both ``active`` and
    ``completed``, and an id in NEITHER is a statement about the agent's state,
    not an inference from its silence.  Those — and only those — are
    reconciled, never to ``done``, with :data:`NO_AGENT_RECORD_REASON`.  See
    :func:`agent_has_no_record` and :func:`_reconcile_no_agent_record`.

    **#2553 — "the agent forgot" is not "the work is gone".** The arm above
    used to record ``failed`` unconditionally, but "the agent has no record"
    is evidence about the agent's memory, not about the work: a
    :data:`~coord.models.WORK_LIKE_TYPES` row's own ``branch`` is the one
    artifact in this path that survives an agent restart, a machine reboot,
    and the 25-entry completion-history cap, and the board row already has
    its name. :func:`_reconcile_no_agent_record` now consults it
    (``commits_ahead_fn``, defaulting to :func:`coord.github_ops.
    branch_commits_ahead_for_assignment`) before choosing ``failed`` — a
    branch with real commits ahead of its base lands on ``advisory`` instead
    (work exists, provenance unverified, needs a human or a verify pass),
    naming the branch in the reason so an operator doesn't have to go
    spelunking for it.

    Three guards, because **this arm reaps** and #1658 is what getting that
    wrong looks like in production:

    1. :func:`is_attended_session` — attended sessions appear in neither list
       for their whole life.  Reaping them is the regression that costs real
       work; :func:`coord.interactive.reap_stale_interactive_sessions` owns
       them, and it probes tmux rather than guessing.
    2. An unreachable agent still short-circuits at ``if not status`` above,
       unweakened.  **No record and no answer are different things.**
    3. :data:`_NO_RECORD_GRACE_SECONDS` since ``dispatched_at``.

    On **agent restart** (the ``coord agent update`` roll) this is deliberately
    NOT a mass reap, and not because of the grace window: ``AgentServer.
    _load_state`` restores the persisted assignments and rewrites every
    ``pending``/``running`` one to ``failed`` with *"agent restarted;
    subprocess lost"* before the first ``/status`` is served.  Those rows are
    therefore IN ``completed``, and the ordinary path above handles them with a
    real reason.  Genuinely-empty ``active`` + ``completed`` means the agent
    lost its state file too (fresh install, corrupt state moved aside by
    #1421's handler) — and there the workers really are gone, so reconciling
    every row on that machine is the correct answer rather than an accident.

    ``commits_ahead_fn`` (#2553) is the injectable seam for the branch check
    above — ``fn(assignment, config) -> int | None`` — defaulting to
    :func:`coord.github_ops.branch_commits_ahead_for_assignment`.  Tests stub
    it to avoid a real ``gh`` call, exactly like ``agent_status_fn`` stubs the
    real agent poll.

    Returns one dict per reconciled assignment (empty when nothing changed).
    """
    if update_state_fn is None:
        from coord.issue_store import _update_local_state  # noqa: PLC0415

        update_state_fn = _update_local_state

    if commits_ahead_fn is None:
        from coord import github_ops  # noqa: PLC0415

        commits_ahead_fn = github_ops.branch_commits_ahead_for_assignment

    if board is None:
        from coord.state import build_board  # noqa: PLC0415

        board = build_board()

    running = [a for a in board.active if a.status == "running"]
    if not running:
        return []

    hosts = {m.name: m.host for m in config.machines}
    status_by_host: dict[str, dict | None] = {}  # poll each agent at most once
    reconciled: list[dict] = []

    for a in running:
        aid = a.assignment_id
        if not aid:
            continue
        host = hosts.get(a.machine_name)
        if not host:
            continue
        if host not in status_by_host:
            status_by_host[host] = agent_status_fn(host)
        status = status_by_host[host]
        if not status:
            # #4303: track how long THIS MACHINE's `/status` has been
            # continuously failing, and reap every row on it to `lost` once
            # that streak crosses `HOST_UNREACHABLE_LOST_MINUTES` — never
            # how long THIS assignment has been running, so a genuinely
            # long leg on a healthy host is never mistaken for one stuck on
            # a dead one. `is_attended_session` excludes an interactive
            # tmux/PTY session for the same #2275 reason the no-record arm
            # excludes it: it is never an agent subprocess, so its host
            # being briefly unreachable says nothing about it being dead.
            since = record_machine_unreachable(a.machine_name)
            unreachable_minutes = (time.time() - since) / 60.0
            if (
                unreachable_minutes >= HOST_UNREACHABLE_LOST_MINUTES
                and not is_attended_session(a)
            ):
                _reconcile_host_unreachable(
                    a, aid, a.machine_name, host, unreachable_minutes,
                    update_state_fn, reconciled,
                )
            continue  # leave the row (now possibly `lost`), retry next tick
        clear_machine_unreachable(a.machine_name)
        entry = next(
            (e for e in status.get("completed", []) if e.get("id") == aid),
            None,
        )
        if entry is None:
            # #2275: NOT in `completed` has two causes with OPPOSITE correct
            # handling — "still running on the agent" (leave it) and "the
            # agent has no record of it at all" (reconcile it).  This used to
            # be a bare `continue` that named both cases in a comment and
            # then left both, so a row in the second case was re-skipped every
            # 30s forever while `status` read `running` (#2208: 8 hours and
            # both drive attempts burned on an already-green branch).
            # `agent_has_no_record` tells them apart from the `active` list —
            # a positive disproof, not an inference from silence.
            if (
                agent_has_no_record(status, aid)
                and not is_attended_session(a)
                and _no_record_grace_elapsed(a)
            ):
                _reconcile_no_agent_record(
                    a, aid, update_state_fn, reconciled,
                    config=config, commits_ahead_fn=commits_ahead_fn,
                )
            continue
        # #1534: `effective_agent_status` refuses an agent-reported `done`
        # that also carries a usage-limit-kill reason — the daemon's passive
        # tick is the FIRST place most completions are observed, so without
        # this the corrupt `done` is persisted here before any other path
        # gets a chance to look at it.
        terminal = _AGENT_TERMINAL_STATUS.get(effective_agent_status(entry))
        if terminal is None:
            continue
        # #1566: a review agent reporting `done` has only finished the LLM
        # session — the verdict itself is parsed + persisted by `coord
        # notify` (`_try_parse_and_post_review`), a separate, slower step
        # that can run minutes after this tick observes the completion (this
        # passive tick runs on a short ~30s cadence; `coord notify` runs on
        # whatever cadence its caller configures). Writing `status="done"`
        # straight away leaves a window where the board shows a finished
        # review with `review_verdict IS NULL` — indistinguishable from the
        # verdict having been dropped (the #1346/#1348/#1563 failure mode).
        # `finalizing` closes that window: it reads as "still wrapping up"
        # (not in `drive_state.TERMINAL_STATUSES`, so `coord drive` correctly
        # waits rather than declaring a dead end) until `coord notify`'s own
        # `mark_notified` advances it to the real `done` alongside the
        # verdict. Other terminal outcomes (`failed`, `advisory`) never go
        # through that verdict-capture step, so they are unaffected.
        if terminal == "done" and a.type == "review":
            terminal = "finalizing"

        # #1083: prefer the board's already-known branch, but fall back to
        # the agent's live ``completed`` entry (populated by AgentServer._reap
        # from the worktree's checked-out HEAD — see agent.py) when the board
        # doesn't have one yet. This is almost always the FIRST place a
        # freshly-completed assignment is observed (the daemon runs this tick
        # on a short interval, well ahead of any human-triggered `coord
        # notify`), so passing the board's stale (usually still-None) branch
        # here — as this used to do unconditionally — let status flip to
        # "done" with branch left NULL. For `type="work"` that NULL branch is
        # later patched by the #611 remote-branch-listing backfill sweep in
        # `reconcile()`, but that sweep is scoped to `type="work"` only, so
        # every other write-capable type (mock-author, test-author, ...) had
        # no path back to a correct branch once this tick got there first.
        # #1461: stamp a usage-limit-kill diagnostic onto the board row when
        # the agent's own reap flagged one (AgentServer._reap, agent.py) —
        # regardless of whether the agent landed on FAILED or ADVISORY, both
        # observed for a real kill. This is the primary production path
        # (the daemon's passive tick) for getting the reason out of the
        # ephemeral agent-side JSON and into the persisted, drive.py-visible
        # `failure_reason` column.
        # #1584: `api_error_reason` (a terminal `is_error: true` result event
        # — e.g. "529 Overloaded") is the SAME `failure_reason` column,
        # stamped by `AgentServer._reap` exactly like `usage_limit_reason`
        # (see `coord.agent.AgentAssignment`, both surfaced on the same
        # `/status` `completed` entry via `to_status_dict`'s `asdict`). The
        # two are mutually exclusive by construction — a usage-limit kill is
        # detected from a TRUNCATED log with no terminal `result` event,
        # while an API-error is read OFF that terminal `result` event — so
        # this `or` never picks the wrong one.
        # #1797: `push_failure_reason` is the SAME column too — stamped by
        # `AgentServer._reap` when the reap-time safety-net push hits an
        # auth-shaped rejection (see `_is_auth_push_failure`). It never
        # coexists with the other two either: it is only ever set on a
        # clean `exit_code == 0` reap, which both `usage_limit_reason` and
        # `api_error_reason` preempt before the push-failure branch even
        # runs (see the `elif` chain in `AgentServer._reap`). Without this,
        # a `type="work"` auth-push failure lands FAILED with no
        # `failure_reason` at all — invisible to `coord status`, the TUI,
        # and drive.py, which is the exact visibility gap #1797 exists to
        # close.
        # #2131: `spend_ceiling_reason` is the SAME column again — stamped by
        # `AgentServer._reap` when the per-leg spend ceiling killed the leg.
        # It cannot coexist with the other three: the ceiling kill returns a
        # non-zero `SPEND_CEILING_EXIT`, which rules out the `exit_code == 0`
        # push-failure branch, and it fires only while the transcript has NO
        # terminal `result` event (so no `api_error_reason`) on a leg that
        # was killed for spending, not for hitting a usage limit. Stamping it
        # here is what makes the kill distinguishable from a crash for
        # `coord retry`, the auto-reassign skip below, and the escalation.
        # #2316: `truncation_reason` is the SAME column again — stamped by
        # `AgentServer._reap` when a 0-commit clean exit's `stop_reason`
        # shows the worker was cut off by its output-token ceiling
        # (`coord.agent._TRUNCATION_STOP_REASONS`) rather than genuinely
        # finding nothing to do. Never coexists with the other three: it is
        # only ever set on the SAME `_ahead == 0` branch as the #448 ADVISORY
        # default (see `AgentServer._reap`'s `elif` chain), which the other
        # three all preempt before that branch even runs. Without this, a
        # truncated run lands FAILED with no `failure_reason` recorded —
        # exactly the "advisory looks the same as this" gap #2316 exists to
        # close.
        # #2638: `runtime_ceiling_reason`/`host_sleep_reason` are the SAME
        # column again — stamped by `AgentServer._reap` when the wall-clock
        # runtime ceiling or host-sleep detector killed the leg (see
        # `coord.agent.RUNTIME_CEILING_EXIT`/`HOST_SLEEP_EXIT`). Never
        # coexist with each other (mutually exclusive exit codes) or with the
        # other five: both are non-zero exits that preempt the push-failure
        # and truncation branches, and neither is a terminal `result` event
        # so `api_error_reason`/`usage_limit_reason` never fire alongside
        # them either. Without this, a suspended-host kill lands FAILED with
        # no `failure_reason` — invisible to `coord status`/`coord health`,
        # `coord retry`, and the GitHub failure comment, which is the exact
        # "nothing said the word asleep" gap #2638 exists to close.
        # #4018: `entry.get("error")` is a DIFFERENT column — `AgentAssignment
        # .error`, set by `AgentServer.assign`/`_fail` when the agent fails
        # BEFORE a worker ever spawns (worktree setup, a `pull_repos` pull,
        # a bare process-spawn `OSError`), or loses track of one entirely
        # (an agent restart, the #3363 phantom-assignment sweep). None of
        # the seven reasons above can ever be set on such an entry — they
        # are all stamped by `_reap`, which only runs after a worker process
        # has started and exited — so this is a pure fallback, tried last.
        # Without it, a pre-spawn failure landed FAILED with
        # `failure_reason` left `None`: invisible to `coord status`/the
        # drive's die message, and `coord log <aid>` 404s because no log
        # file was ever created to begin with, so this was the ONLY
        # surviving copy of the diagnostic.
        from coord.failure_class import (  # noqa: PLC0415
            reap_stamped_failure_reason,
        )

        _agent_error = entry.get("error")
        _reap_stamped_reason = reap_stamped_failure_reason(entry)
        _failure_reason = _reap_stamped_reason or _agent_error
        # #4018 review: every `AgentAssignment.error` string (see the block
        # above) is written by the agent's own code describing the agent's
        # or the worker's bookkeeping, never a worker's terminal output —
        # the worker in question either never spawned at all or the agent
        # lost track of it (a restart, the phantom-assignment sweep). None
        # of those is evidence the WORK is broken. `classify_failure`'s own
        # vocabulary only recognizes three such strings (the `_SETUP_RE`
        # prefixes) and defaults everything else to `WORK` by design (#1590
        # — unrecognized text IS evidence, for ordinary worker prose). That
        # default is wrong here because this text was never worker prose in
        # the first place, so a `type="smoke"` leg whose `_failure_reason`
        # resolved from this fallback — i.e. none of the seven more
        # specific, `_reap`-stamped reasons fired — is passed straight
        # through as `environmental=True`, the same override
        # `_reconcile_no_agent_record` already uses for its own
        # coordinator-authored "the agent forgot" text: it skips
        # `classify_failure` entirely rather than risk it landing on `WORK`
        # for a signature the regex doesn't happen to know yet. Without
        # this, a smoke leg's agent restarting mid-run (an ordinary `coord
        # agent update`) would record `test_state="failed"` and spend a
        # `coord fix` round on code that was never tested (#3705's own
        # silent-death guard is bypassed by this field being non-empty).
        _smoke_environmental_override = bool(_agent_error) and not _reap_stamped_reason
        _escalate_spend_ceiling_best_effort(a, entry)
        update_state_fn(
            assignment_id=aid,
            terminal_status=terminal,
            branch=a.branch or entry.get("branch"),
            review_state=None,
            failure_reason=_failure_reason,
            # #1605: the reap already computed the exit code (AgentServer._reap,
            # agent.py) and it rides on this same `/status` `completed` entry —
            # nothing downstream of THIS write path ever persisted it, so a
            # failed Test-stage row was undiagnosable from the board (both
            # `failure_reason` AND `exit_code` null) even when the reap knew
            # exactly why it died.
            exit_code=entry.get("exit_code"),
        )

        # #1605: a `type="smoke"` (Test-stage) assignment reaching a terminal
        # FAILED status must resolve the PARENT work row's `test_state` —
        # never leave it `running` forever. `running` is a documented
        # transient non-verdict marker (#1395) that every gate treats as "no
        # verdict yet", so a stranded child leaves the issue permanently
        # unresolvable and invisible to every instrument except a worker
        # transcript. See `propagate_smoke_terminal_failure` for the
        # environmental-vs-work classification (#1590) that decides whether
        # this clears the verdict for a fresh auto-dispatch or records a real
        # test failure.
        if a.type == "smoke" and terminal == "failed":
            from coord.smoke import (  # noqa: PLC0415
                finalize_smoke_fanout,
                smoke_leg_capabilities,
            )

            # #4143: a #3182 capability-partition fan-out leg must self-record
            # onto ITS OWN row (never straight onto the shared parent — two
            # concurrent sibling legs racing to overwrite the same row is the
            # #1797 shape) and then fold every leg's own verdict into the
            # parent's aggregate immediately — the same split `coord.notify`'s
            # EVENT_FAILURE handler already uses, applied here too so this
            # passive daemon tick (often the first place an operator `coord
            # stop` or a crashed worker is observed) doesn't leave the
            # aggregate stuck at `test_state="running"` until the slower
            # stuck-test-state sweep eventually folds it.
            leg_caps = smoke_leg_capabilities(a.issue_title)
            # #3333: the agent's own `status == "cancelled"` marker on the
            # raw `/status` entry — never evidence the code under test is
            # broken, so `propagate_smoke_terminal_failure` can protect a
            # still-live/already-passed sibling partition instead of folding
            # this leg's cancellation straight into the aggregate.
            operator_cancelled = entry.get("status") == "cancelled"
            if leg_caps is not None:
                propagate_smoke_terminal_failure(
                    parent_assignment_id=aid,
                    failure_reason=_failure_reason,
                    fanout_parent_id=a.review_of_assignment_id,
                    operator_cancelled=operator_cancelled,
                    # #4018 review: see `_smoke_environmental_override`
                    # above — `True` only when `_failure_reason` resolved
                    # from the agent-authored `error` fallback (no worker
                    # ever ran, or the agent lost track of one), `None`
                    # otherwise so every pre-#4018 call keeps classifying
                    # from the text as before.
                    environmental=True if _smoke_environmental_override else None,
                    exit_code=entry.get("exit_code"),
                )
                finalize_smoke_fanout(a.review_of_assignment_id)
            else:
                propagate_smoke_terminal_failure(
                    parent_assignment_id=a.review_of_assignment_id,
                    failure_reason=_failure_reason,
                    operator_cancelled=operator_cancelled,
                    # #4018 review: see `_smoke_environmental_override` above —
                    # `True` only when `_failure_reason` resolved from the
                    # agent-authored `error` fallback (no worker ever ran, or
                    # the agent lost track of one), `None` otherwise so every
                    # pre-#4018 call keeps classifying from the text as before.
                    environmental=True if _smoke_environmental_override else None,
                    exit_code=entry.get("exit_code"),
                )

        # #666 Gap A: best-effort cost/token capture from the agent completed
        # entry.  Must never raise — a tick crash breaks the daemon.
        _capture_cost_from_entry_best_effort(aid, entry)

        plan_captured = (
            _capture_plan_best_effort(host, aid)
            if capture_plan and a.type == "plan"
            else False
        )

        # #667: capture token counts from the /status entry (the agent now
        # includes them there after parsing its own log).  Best-effort — any
        # failure is swallowed so it can't break the reconcile.
        _capture_tokens_best_effort(aid, entry)

        # #2316: capture the raw stop_reason from the /status entry for
        # EVERY terminal assignment (not just failed ones) — the enabling
        # persistence step; `_failure_reason` above already carries the
        # human-readable classification for a truncated run specifically.
        # Best-effort — any failure is swallowed so it can't break the
        # reconcile.
        _capture_stop_reason_best_effort(aid, entry)

        reconciled.append(
            {
                "assignment_id": aid,
                "issue_number": a.issue_number,
                "repo": a.repo_name,
                "type": a.type,
                "to_status": terminal,
                "plan_captured": plan_captured,
            }
        )

    return reconciled


def _no_agent_record_branch_reason(branch: str, ahead: int) -> str:
    """#2553's operator-facing reason for the "work is on the branch" half.

    Distinct from :data:`NO_AGENT_RECORD_REASON` (the "nothing was pushed"
    half) precisely so the two are told apart at a glance — the acceptance
    bar for #2553 is that the reason NAMES the branch rather than making an
    operator go looking for it, since that branch is the whole point: it is
    the one artifact of this leg that survived the agent's amnesia.
    """
    return (
        "agent has no record of this assignment (present in neither its "
        "/status `active` nor `completed` list), but its branch "
        f"`{branch}` has {ahead} commit(s) ahead of its base — the worker "
        "pushed real work before the agent's record of it was lost. "
        "Provenance is unverified (no worker ever reported a verdict), so "
        "this is recorded as advisory rather than failed: it needs a human "
        "or a verify pass, not to be discarded (#2553)"
    )


def _reconcile_no_agent_record(
    a: Assignment,
    aid: str,
    update_state_fn,
    reconciled: list[dict],
    *,
    config: Config,
    commits_ahead_fn,
) -> None:
    """#2275: flip a ``running`` row the agent has no record of to a terminal
    status — ``failed`` by default, or ``advisory`` when #2553's branch check
    below finds the row's own branch outlived the agent's amnesia.

    Called from :func:`reconcile_completed_assignments` only, and only once
    all three guards there have passed (positive disproof, not attended, past
    the grace window).

    **Never ``done``.** This leg never reported a verdict, so the one thing
    that must not happen — regardless of which terminal status below fires —
    is a silent flip to ``done``: that manufactures a pass and every
    downstream gate (review dispatch, the acceptance gate, the merge queue)
    then behaves as if a slice exists that nobody ever produced.  A stall is
    bad; a manufactured pass is worse.

    **#2553 — "the agent forgot" is evidence about the agent, not the work.**
    Before this, every row reaching here was unconditionally recorded
    ``failed`` with :data:`NO_AGENT_RECORD_REASON`, even when the row's own
    ``branch`` carried real, pushed commits — stranding that work with no
    second chance (most visible on ``test-author``, whose sealed-path rule
    means nothing else will ever pick the branch back up; see
    claude-coordinator#2553, ``coord-portal``#129 assignment
    ``c2120f7206ec``). The branch is the one artifact in this whole path
    that survives an agent restart, a machine reboot, and the 25-entry
    completion-history cap, and the board row already names it — so this now
    asks it directly via ``commits_ahead_fn(a, config)`` before choosing:

    * Only for :data:`~coord.models.WORK_LIKE_TYPES` (``work``,
      ``mock-author``, ``test-author``) — the types whose ``a.branch`` holds
      commits THIS row itself produced.  A ``smoke``/``review`` row's
      ``branch`` is inherited verbatim from the work it rides on (e.g.
      ``coord.smoke.dispatch_pending_smoke`` stamps
      ``branch=completed.branch``), so "commits ahead of base" there would
      just be re-discovering the PARENT's diff, not anything this leg
      produced — checking it would misfire the #2208 smoke path (a dead Test
      leg on an already-green branch) into ``advisory`` instead of the
      environmental clear it needs.
    * A positive, known commit count (``ahead`` a plain ``int > 0``) is the
      only thing that moves the needle, to ``advisory`` with
      :func:`_no_agent_record_branch_reason` (which names the branch).
      Anything else — no branch, a non-``WORK_LIKE_TYPES`` row, ``ahead ==
      0``, or ``ahead is None`` (unknown: the repo isn't in ``config``, the
      remote call failed, ...) — keeps the pre-#2553 behaviour: ``failed``
      with :data:`NO_AGENT_RECORD_REASON`.  Unknown fails CLOSED toward
      ``failed`` rather than guessing ``advisory``, matching this arm's
      existing polarity: a stall is recoverable, a manufactured verdict of
      either kind is not the thing to guess at.
    * ``commits_ahead_fn`` is called defensively — a network hiccup querying
      the remote must not crash the passive daemon tick any more than an
      unreachable agent does elsewhere in this module.

    ``exit_code`` is deliberately left ``None`` in both cases: there is no
    reap, so there is no exit code, and writing a fake one would be the same
    class of lie as writing ``done``.

    Kept passive, per this module's #1616 contract — it writes state through
    the same ``update_state_fn`` seam and dispatches nothing.  The commits-
    ahead check is a read, not a mutation, and it decides between two
    non-dispatching terminal states — it does not advance the pipeline any
    more than the write itself does.  The #1605 Test-stage propagation below
    is not a new side effect either: it is the same call the ordinary
    ``terminal == "failed"`` path already makes, and skipping it would leave
    the parent work row's ``test_state="running"`` forever — i.e. it would
    fix half of #2208 and leave the other half stranded.
    """
    terminal_status = "failed"
    reason = NO_AGENT_RECORD_REASON
    branch = (a.branch or "").strip()

    if branch and a.type in WORK_LIKE_TYPES:
        try:
            ahead = commits_ahead_fn(a, config)
        except Exception:  # noqa: BLE001 — best-effort; unknown → failed below
            ahead = None
        if isinstance(ahead, int) and not isinstance(ahead, bool) and ahead > 0:
            terminal_status = "advisory"
            reason = _no_agent_record_branch_reason(branch, ahead)

    update_state_fn(
        assignment_id=aid,
        terminal_status=terminal_status,
        branch=a.branch,
        review_state=None,
        failure_reason=reason,
        exit_code=None,
    )

    if a.type == "smoke" and terminal_status == "failed":
        # #2275: environmental by construction, so state it rather than
        # letting `classify_failure` guess.  `NO_AGENT_RECORD_REASON` is
        # coordinator-authored prose with no wire token in it, so the
        # classifier would (correctly, by its own "default to work" rule)
        # call it a WORK failure and record `test_state="failed"` — which
        # spends a bounded `coord fix` round chasing a code defect that never
        # existed, on a branch that in #2208's case was already green.  A
        # vanished worker is the machine's fault, not the work's; clearing
        # the verdict lets `dispatch_pending_smoke` re-run the Test stage on
        # its next tick, which is exactly what a human did in 14 minutes.
        # (`terminal_status` is always "failed" for `smoke` in practice — the
        # branch check above only ever fires for WORK_LIKE_TYPES — but the
        # guard keeps this correct even if that scoping ever changes.)
        from coord.smoke import (  # noqa: PLC0415
            finalize_smoke_fanout,
            smoke_leg_capabilities,
        )

        # #4143: same self-record-then-fold split as the ordinary
        # `terminal == "failed"` path above — a #3182 fan-out leg must
        # resolve onto ITS OWN row and have the aggregate folded
        # immediately, not left for the slower stuck-test-state sweep.
        leg_caps = smoke_leg_capabilities(a.issue_title)
        if leg_caps is not None:
            propagate_smoke_terminal_failure(
                parent_assignment_id=aid,
                failure_reason=reason,
                fanout_parent_id=a.review_of_assignment_id,
                environmental=True,
            )
            finalize_smoke_fanout(a.review_of_assignment_id)
        else:
            propagate_smoke_terminal_failure(
                parent_assignment_id=a.review_of_assignment_id,
                failure_reason=reason,
                environmental=True,
            )

    reconciled.append(
        {
            "assignment_id": aid,
            "issue_number": a.issue_number,
            "repo": a.repo_name,
            "type": a.type,
            "to_status": terminal_status,
            "plan_captured": False,
            "reason": reason,
        }
    )


def _agent_reports_active(status: dict, assignment_id: str) -> bool:
    """True when *status*'s ``active`` list still names *assignment_id* (#4555).

    Fails closed on a malformed payload (``active`` missing or not a list):
    returns ``False`` rather than guessing, the same posture
    :func:`agent_has_no_record` takes for the opposite question.
    """
    active = status.get("active") if isinstance(status, dict) else None
    if not isinstance(active, list):
        return False
    return any(isinstance(e, dict) and e.get("id") == assignment_id for e in active)


def _resume_blocked_row_for_assignment(a: Assignment, aid: str) -> bool:
    """#4555: resume a ``blocked`` drive-queue row whose own ``last_reason``
    cites *aid* by name — the row gave up specifically because this
    assignment looked terminal, and :func:`_restore_lost_row_to_running`
    has just proven that reading false.

    Text-keyed on *aid* deliberately, not on any broader "was this row
    blocked by a host-unreachable guess" inference: this never
    second-guesses a block for any OTHER cause (a permanent refusal, a
    genuine fix-round ceiling earned by a DIFFERENT leg), only the one
    whose own recorded evidence was just corrected.
    ``coord.drive_queue._reconcile_blocked`` already owns re-examining a
    ``blocked`` row's merge-gate cause on every tick; it deliberately never
    revisits a *permanent* block (#3454) because such a block is never
    wrong about the WORK. This is narrower and additive: the one case a
    permanent block CAN be wrong about is the WORKER it was told died.

    Returns whether a row was actually resumed (``False`` when there is no
    queue entry for this issue, it isn't ``blocked``, or its reason never
    named this assignment).
    """
    if a.type not in WORK_LIKE_TYPES or not a.repo_name or not a.issue_number:
        return False
    from coord.state import (  # noqa: PLC0415
        get_drive_queue_entry,
        update_drive_queue_entry,
    )

    entry = get_drive_queue_entry(a.repo_name, a.issue_number)
    if not entry or entry.get("state") != "blocked":
        return False
    if aid not in str(entry.get("last_reason") or ""):
        return False
    update_drive_queue_entry(
        a.repo_name,
        a.issue_number,
        state="waiting",
        # Attempt budget reset, same as every other standing resume
        # (`coord.drive_queue`'s own `facts.landed` resume included) —
        # this block was never this row's own failure to begin with, so
        # it must not sit one failure away from re-blocking the moment it
        # resumes.
        attempts=0,
        last_reason=(
            f"resumed (#4555) — {aid} was corrected back to `running`; the "
            "prior block's own cited evidence (that assignment going "
            "terminal) no longer holds"
        ),
    )
    return True


def _restore_lost_row_to_running(a: Assignment, aid: str, restore_running_fn) -> dict:
    """#4555: flip a ``lost`` host-unreachable GUESS back to ``running`` —
    the agent's own ``/status`` still lists *aid* as active, so the worker
    never died; only the board's earlier reap of it did.

    Also resumes any ``blocked`` drive-queue row this specific guess
    blocked (:func:`_resume_blocked_row_for_assignment`) — see this
    module's #4555 docstring section for why that is safe.
    """
    restore_running_fn(assignment_id=aid, branch=a.branch)
    resumed = _resume_blocked_row_for_assignment(a, aid)
    return {
        "assignment_id": aid,
        "issue_number": a.issue_number,
        "repo": a.repo_name,
        "type": a.type,
        "from_status": a.status,
        "to_status": "running",
        "reason": (
            "corrected a stale host-unreachable `lost` guess (#4555) — the "
            "agent's own /status still lists this assignment as active; "
            "the worker never died, only the board's reap of it was wrong"
        ),
        "resumed_drive_queue_row": resumed,
    }


def reconcile_late_agent_reports(
    config: Config,
    *,
    board: Board | None = None,
    agent_status_fn=_query_agent,
    update_state_fn=None,
    restore_running_fn=None,
    now: float | None = None,
) -> list[dict]:
    """#2547: let a late-arriving, authoritative agent completion correct a
    stale :func:`_reconcile_no_agent_record` GUESS.

    ``_reconcile_no_agent_record`` fires on a positive disproof — the
    assignment id is in NEITHER the agent's ``active`` nor its ``completed``
    list — but that disproof has a real gap: ``AgentServer._reap`` runs as a
    background thread AFTER the worker subprocess exits (push, cleanup,
    classifying the terminal status) and only appends to ``completed`` once
    it finishes. An assignment mid-reap is, for that window, in neither
    list — exactly the shape the no-record arm's grace period is meant to
    absorb, except the grace period is sized for a *dispatch-time* race
    (:data:`_NO_RECORD_GRACE_SECONDS`, 2 minutes), not a reap that can run for
    several minutes doing real network I/O.

    When that race is lost, the no-record arm guesses a terminal status from
    weaker evidence (a branch's commit count) than the reap's own, complete
    verdict — and because :func:`reconcile_completed_assignments` only ever
    looks at rows still ``status == "running"``, once the guess lands the row
    is terminal and NOTHING ever revisits it. The correct verdict can sit in
    the agent's own ``/status`` ``completed`` history — reachable, complete,
    machine-readable — for as long as it stays in the 25-entry cap, and
    coord's board would never look again. This is the "two subsystems reached
    two different terminal states and the wrong one won" gap
    claude-coordinator#2547 was filed for (coord-portal#129, assignment
    ``c2120f7206ec``: the agent's own reap correctly logged ``status set to
    advisory``, but the board was left on a guessed ``failed``).

    This is a SEPARATE, later pass rather than folded into the no-record arm
    above, because its input set is the opposite: rows already terminal
    (``failed``/``advisory``) whose ``failure_reason`` carries
    :data:`_NO_AGENT_RECORD_GUESS_MARKER` — the only rows this pass has any
    business touching, found without a schema migration.

    **#4303 — the identical race, for a ``lost`` host-unreachable guess.**
    :func:`_reconcile_host_unreachable` makes the SAME kind of guess from
    weaker evidence (a sustained ``/status`` failure) than an authoritative
    agent report would — if the host comes back and its reap for THIS
    assignment eventually lands in ``completed``, that is strictly better
    evidence than the guess. This pass recognises a ``lost`` row the same
    way (:data:`HOST_UNREACHABLE_REASON_MARKER` in its ``failure_reason``)
    and corrects it exactly like a no-record guess — same age window, same
    :data:`_LATE_REPORT_SAFE_TARGETS` bound, same ``update_state_fn``-only
    write. It never re-runs the #1605 Test-stage propagation
    (:func:`propagate_smoke_terminal_failure`): that already ran once, when
    the row went ``lost``, against whatever leg was the parent's newest at
    the time. A re-dispatched leg since then has its OWN fresh
    ``assignment_id`` and writes the parent's ``test_state`` on its own
    terminal transition — this pass only ever touches the OLD, now-stale
    row by its own id, so it can never clobber a newer leg's verdict.

    Bounded three ways, deliberately narrower than the sibling arm:

    1. **Age** — only rows still inside
       :data:`_LATE_REPORT_CORRECTION_WINDOW_SECONDS` of their own
       ``finished_at``. This is a correction window for a specific race, not
       a standing full-history rescan.
    2. **Target status** — only ever corrects INTO
       :data:`_LATE_REPORT_SAFE_TARGETS` (never ``done``), for the same
       reason the sibling arm never writes ``done``: promoting straight to
       ``done`` here would skip the #1616 notify drain and every side effect
       a real completion goes through. A row whose real status is ``done``
       stays on its safer guess; a human or ``coord notify`` can still
       promote it.
    3. **No-op guard** — skipped when the recomputed status agrees with the
       existing guess (the common case once #2553 made the guess itself
       branch-aware) or the row's current status isn't one this arm could
       have produced (:data:`_LATE_REPORT_SAFE_TARGETS` again — never touches
       a row a human already reset).

    Kept passive per this module's #1616 contract, same as its sibling: it
    writes state through ``update_state_fn`` and dispatches nothing — except
    for the #4555 ``active`` case immediately below, which is a correction,
    not a dispatch.

    **#4555 — the worker never died; only the board's ``lost`` guess did.**
    The #4303 correction above only fires once the agent's *completed*
    history carries a real verdict for the assignment, which requires the
    worker to have actually exited. The macmini incident
    (quadraui#4130) was the other shape: the host went unreachable, its
    `running` row was guessed `lost`, and when the agent answered again its
    `/status` still listed the assignment **active** — the worker had never
    stopped. There is no weaker-evidence guess to out-rank here; an agent
    reporting a live subprocess for this id is the strongest evidence this
    module ever sees, stronger even than a `completed` entry (which only
    proves the worker finished at SOME point, not that it is still going).
    So this corrects straight back to ``running`` (via *restore_running_fn*,
    never ``update_state_fn`` — the row is not going terminal, it is
    un-terminalling) and also resumes any ``blocked`` drive-queue row whose
    own recorded ``last_reason`` cites this exact assignment id (see
    :func:`_resume_blocked_row_for_assignment`) — the row gave up BECAUSE
    this assignment looked dead, and that evidence just collapsed.

    **#4555 — the OTHER shape: the host is still down, not yet recovered.**
    A failed poll of a machine whose only rows here are ``lost``
    host-unreachable guesses now also calls :func:`record_machine_unreachable`
    for that machine (once per tick, deduped like the successful-poll
    ``cleared_machines`` case above) — the board's own ``lost`` reap is
    exactly what stops the ONLY other caller of that function
    (:func:`reconcile_completed_assignments`, which only ever polls a
    `running` row) from ever touching this machine again. Without this,
    :func:`machine_unreachable_minutes` goes idle
    (:data:`HOST_UNREACHABLE_STREAK_IDLE_SECONDS` after the reap poll
    itself) and `_unreachable_machine_busy`
    (:mod:`coord.commands.release`) silently reads a still-dead host as
    idle for the rest of the very outage it exists to catch — the exact
    macmini/quadraui#4130 incident shape. Bounded the same way the
    correction above is: only while a ``lost`` row for that machine is
    still inside :data:`_LATE_REPORT_CORRECTION_WINDOW_SECONDS` of its own
    ``finished_at``.

    Deliberately scoped to the #4303 ``lost`` guess only, never the
    no-record guess above: `_reconcile_no_agent_record` already performed
    its OWN positive disproof against the ``active`` list at guess time, so
    finding the id active again here would describe a different, far
    stranger race (the agent's state file reappearing with old data) this
    pass has no evidence to resolve safely.

    Returns one dict per corrected assignment (empty when nothing changed).
    """
    if update_state_fn is None:
        from coord.issue_store import _update_local_state  # noqa: PLC0415

        update_state_fn = _update_local_state

    if restore_running_fn is None:
        from coord.issue_store import _restore_running_local_state  # noqa: PLC0415

        restore_running_fn = _restore_running_local_state

    if board is None:
        from coord.state import build_board  # noqa: PLC0415

        board = build_board()

    if now is None:
        now = time.time()

    hosts = {m.name: m.host for m in config.machines}
    status_by_host: dict[str, dict | None] = {}  # poll each agent at most once
    corrected: list[dict] = []
    # #4303: the only standing caller that actively polls a machine that
    # could be mid-outage (every other `/status` poll in this module only
    # ever touches a `running` row, which a reaped machine has none of) —
    # so a successful poll here is the one regular opportunity to notice a
    # host has recovered and clear its unreachable streak. Deduped per
    # machine, same cache discipline as `status_by_host` keyed by host.
    cleared_machines: set[str] = set()
    # #4555: the complementary dedup for a FAILED poll — see the
    # `record_machine_unreachable` call below.
    confirmed_unreachable_machines: set[str] = set()

    for a in board.completed:
        aid = a.assignment_id
        if not aid:
            continue
        if a.status not in _LATE_REPORT_RECOGNIZED_GUESS_STATUSES:
            continue  # not a status this arm could have guessed — never touch it
        reason = a.failure_reason or ""
        if (
            _NO_AGENT_RECORD_GUESS_MARKER not in reason
            and HOST_UNREACHABLE_REASON_MARKER not in reason
        ):
            continue  # terminal for a real reason — nothing to correct
        finished_at = a.finished_at
        if not finished_at or (now - finished_at) > _LATE_REPORT_CORRECTION_WINDOW_SECONDS:
            continue  # past the correction window — never revisit forever

        host = hosts.get(a.machine_name)
        if not host:
            continue
        if host not in status_by_host:
            status_by_host[host] = agent_status_fn(host)
        status = status_by_host[host]
        if not status:
            # #4555: refresh the #4303 unreachable streak even once a row
            # has already been reaped to `lost` — without this,
            # `machine_unreachable_minutes` goes idle
            # (`HOST_UNREACHABLE_STREAK_IDLE_SECONDS` after the LAST poll
            # that fed it, which is the reap poll itself) the instant the
            # reap happens, and `_unreachable_machine_busy`
            # (`coord.commands.release`) silently starts reading a still
            # -dead host as idle for the remainder of the same outage —
            # the exact macmini/quadraui#4130 incident shape: the board
            # said `lost` and a dry-run plan said "would roll". Scoped to
            # a HOST_UNREACHABLE guess only, same as the restore arm
            # below: a `_NO_AGENT_RECORD_GUESS_MARKER` row was never fed
            # by a `/status` poll failure in the first place, so there is
            # no streak of its kind to keep alive here.
            if (
                HOST_UNREACHABLE_REASON_MARKER in reason
                and a.machine_name not in confirmed_unreachable_machines
            ):
                record_machine_unreachable(a.machine_name, now=now)
                confirmed_unreachable_machines.add(a.machine_name)
            continue  # agent unreachable → leave the guess, retry next tick

        if a.machine_name not in cleared_machines:
            clear_machine_unreachable(a.machine_name)
            cleared_machines.add(a.machine_name)

        entry = next(
            (e for e in status.get("completed", []) if e.get("id") == aid),
            None,
        )
        if entry is None:
            # #4555: a `lost` guess is weaker evidence than the agent's own
            # `active` list (see this function's #4555 docstring section) —
            # scoped to that ONE guess, never `_NO_AGENT_RECORD_GUESS_MARKER`
            # rows, which already disproved `active` at guess time.
            if HOST_UNREACHABLE_REASON_MARKER in reason and _agent_reports_active(
                status, aid
            ):
                corrected.append(
                    _restore_lost_row_to_running(a, aid, restore_running_fn)
                )
            continue  # still no record — nothing to correct with yet

        terminal = _AGENT_TERMINAL_STATUS.get(effective_agent_status(entry))
        if terminal not in _LATE_REPORT_SAFE_TARGETS or terminal == a.status:
            continue  # agrees with the guess, or would need the `done` path

        corrected_reason = (
            f"corrected a stale no-agent-record guess ({a.status!r}) — the "
            f"agent's own completed record for this assignment has since "
            f"arrived and reports {entry.get('status')!r} (#2547)"
        )
        update_state_fn(
            assignment_id=aid,
            terminal_status=terminal,
            branch=a.branch or entry.get("branch"),
            review_state=None,
            failure_reason=corrected_reason,
            exit_code=entry.get("exit_code"),
        )

        corrected.append(
            {
                "assignment_id": aid,
                "issue_number": a.issue_number,
                "repo": a.repo_name,
                "type": a.type,
                "from_status": a.status,
                "to_status": terminal,
                "reason": corrected_reason,
            }
        )

    return corrected


def _latest_work_completion_for_issue(
    board: Board, repo_name: str, issue_number: int
) -> Assignment | None:
    """The most-recently-dispatched `WORK_LIKE_TYPES` completed assignment
    for *repo_name*#*issue_number* that carries a branch, or ``None``.

    #4217's rescue sweep needs to know WHICH branch to probe for a given
    drive-queue row — the row itself carries no branch column at all
    (`coord.drive_queue.QueueEntry` is keyed on repo+issue alone) — so this
    scans the same ``board.completed`` list every other reconcile pass in
    this module already reads, picking the newest by ``dispatched_at``
    (falling back to ``finished_at`` for a row predating that column).
    """
    candidates = [
        a
        for a in board.completed
        if a.repo_name == repo_name
        and a.issue_number == issue_number
        and a.type in WORK_LIKE_TYPES
        and a.branch
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda a: (a.dispatched_at or 0.0, a.finished_at or 0.0),
    )


def _reconcile_one_rescued_row(
    row: dict, board: Board, config: Config, *, now: float
) -> str | None:
    """#4217: detect/record an out-of-band push, and auto-resume a
    rescued, CI-green row — see
    :func:`reconcile_rescued_blocked_rows` for the full contract.

    Returns the ``repo#issue`` key this row's processing changed something
    for (a fresh intervention recorded, or Test/Review reset), or ``None``
    when this tick had nothing new to say about it.
    """
    from coord import drive_queue as dq  # noqa: PLC0415
    from coord import github_ops  # noqa: PLC0415
    from coord import state  # noqa: PLC0415

    if row.get("state") != dq.STATE_BLOCKED:
        return None
    repo_name = row.get("repo_name")
    issue_number = row.get("issue_number")
    if not repo_name or not issue_number:
        return None
    issue_number = int(issue_number)
    repo_cfg = config.repo(repo_name)
    if repo_cfg is None or not repo_cfg.github:
        return None

    completed = _latest_work_completion_for_issue(board, repo_name, issue_number)
    if completed is None or not completed.branch:
        return None

    live_sha = github_ops.get_branch_sha(repo_cfg.github, completed.branch)
    if not live_sha:
        return None

    watch = state.get_rescue_watch(repo_name, issue_number) or {}
    baseline = watch.get("baseline")
    resumed_sha = watch.get("resumed_sha")
    entry = dq.QueueEntry.from_row(row)
    changed_key: str | None = None

    if baseline is None:
        # First tick this sweep has ever seen this row blocked — establish
        # the watermark. Nothing to compare against yet, so this never
        # flags a row "rescued" on the strength of its own first
        # observation (#4217).
        state.set_rescue_watch(
            repo_name, issue_number, baseline=live_sha, resumed_sha=None
        )
        return None

    if live_sha != baseline:
        # The branch moved since the sweep last looked. By construction
        # this sweep is the only thing that moves the watermark, so any
        # difference here was NOT this sweep's own doing — i.e. an
        # out-of-band push, whoever made it.
        state.set_rescue_watch(
            repo_name, issue_number, baseline=live_sha, resumed_sha=None
        )
        resumed_sha = None
        if entry.intervention is None or entry.intervention.get("sha") != live_sha:
            wrote = state.set_drive_queue_intervention(
                repo_name,
                issue_number,
                by=dq.RESCUE_INTERVENTION_BY,
                did=dq.describe_out_of_band_push(live_sha),
                next_step=dq.RESCUE_INTERVENTION_NEXT,
                sha=live_sha,
                now=now,
            )
            # #2096: a reported outcome must come from an observation taken
            # after the write, never from the write primitive's own bool —
            # re-read the row and only count this as "changed" once the
            # record is confirmed actually sitting there.
            fresh_row = state.get_drive_queue_entry(repo_name, issue_number)
            if fresh_row is not None:
                entry = dq.QueueEntry.from_row(fresh_row)
            if (
                wrote
                and entry.intervention is not None
                and entry.intervention.get("sha") == live_sha
            ):
                changed_key = dq.entry_key(repo_name, issue_number)
            else:
                import logging  # noqa: PLC0415

                logging.warning(
                    "reconcile_rescued_blocked_rows: %s#%s intervention "
                    "write for sha %s could not be confirmed on re-read",
                    repo_name, issue_number, live_sha,
                )

    if not dq.is_rescue_resume_eligible(
        entry.state, entry.last_reason, entry.intervention, now=now
    ):
        return changed_key
    if entry.intervention is None or entry.intervention.get("sha") != live_sha:
        # Held/ceiling-blocked, but not sitting on a head this sweep itself
        # has confirmed rescued — nothing to auto-resume yet.
        return changed_key
    if resumed_sha == live_sha:
        # Already reset Test/Review for THIS exact rescued head — never
        # repeat it on the same SHA (that would clobber an in-flight leg's
        # own `running` stamp, or re-fire forever after a genuine red
        # verdict already came back; see this function's docstring).
        return changed_key
    if dq.is_fix_round_ceiling_reason(entry.last_reason) and any(
        a.repo_name == repo_name
        and a.issue_number == issue_number
        and a.type == "conflict-fix"
        and (a.dispatched_at or 0.0) > (completed.finished_at or completed.dispatched_at or 0.0)
        for a in list(board.active) + list(board.completed)
    ):
        # #2085/#4036: a ceiling-blocked row with a `type="conflict-fix"`
        # leg dispatched AFTER the blocking work leg finished is exactly
        # the shape `coord.board_doctor.run_conflict_fix_ceiling_pending_
        # sweep`/`coord.drive_queue.requeue_after_conflict_fix` already
        # owns — that owner resets the SAME Test/Review stage AND grants a
        # fresh #2972 fix-round budget via a full remove+re-add, which this
        # sweep must never race: defer to it rather than resetting the
        # stage here under a stale budget. This sweep stays the sole owner
        # of every OTHER ceiling-blocked rescue (a hand push with no
        # conflict-fix leg involved) and of every `held` row (that owner
        # never looks at those at all).
        return changed_key

    pr = github_ops.find_pr_for_branch(repo_cfg.github, completed.branch)
    if pr is None or not pr.get("number"):
        return changed_key
    try:
        from coord.ci_github import GitHubCi  # noqa: PLC0415

        checks = GitHubCi().list_checks_for_pr(repo_cfg.github, int(pr["number"]))
    except Exception:  # noqa: BLE001 — best-effort live CI read
        return changed_key
    conclusions = [c.conclusion or "pending" for c in checks]
    if dq.conflict_fix_push_ci_verdict(conclusions) != dq.CONFLICT_FIX_PUSH_CI_GREEN:
        return changed_key

    # Rescue confirmed green: reset the issue's Test/Review verdicts — the
    # SAME primitives `coord diagnose --stage test/review --reset` already
    # use — so the Test/Review bulk dispatchers already running every
    # daemon tick (`coord.smoke.dispatch_pending_smoke`/`coord.review.
    # dispatch_pending_reviews`, via `coord.notify.run_drain`) pick this row
    # back up on their own next pass. No new Work leg, no fix-round spend,
    # no `remove && add` — and the drive-queue row itself is left exactly
    # `blocked`: it never needed a `work` relaunch for this, and
    # `coord.drive_queue.plan_tick`'s own unconditional `facts.landed`
    # re-check (#2055/#3368) is what eventually flips it to `done` once the
    # issue actually merges.
    #
    # `reset_work_test_state`/`reset_work_review_state` leave `test-author`/
    # `mock-author` rows untouched unless told exactly which assignment —
    # pass the one this sweep resolved `completed` to be for those two
    # types (see each function's own #3305/#1180 docstring).
    reset_assignment_id = (
        completed.assignment_id
        if completed.type in ("test-author", "mock-author")
        else None
    )
    reset_kwargs = (
        {"assignment_id": reset_assignment_id}
        if reset_assignment_id is not None
        else {}
    )
    state.reset_work_test_state(repo_name, issue_number, **reset_kwargs)
    state.reset_work_review_state(repo_name, issue_number, **reset_kwargs)

    # #2096: a reported outcome must come from an observation taken after
    # the write, never from `reset_work_test_state`/`reset_work_review_
    # state`'s own row-matched rowcount (which proves only that the WHERE
    # clause matched something, not that the value actually changed) — the
    # same confirmation `coord.drive_queue.requeue_after_conflict_fix`
    # already does for its own GREEN arm. Leave `resumed_sha` unset when the
    # confirmation fails, so a later tick retries rather than latching a
    # "resumed" watermark on a reset that never actually landed.
    fresh_board = state.build_board()
    still_stale = sorted(
        a.assignment_id or ""
        for a in list(fresh_board.active) + list(fresh_board.completed)
        if a.repo_name == repo_name
        and a.issue_number == issue_number
        and a.type in WORK_LIKE_TYPES
        and (
            a.type not in ("test-author", "mock-author")
            or a.assignment_id == completed.assignment_id
        )
        and (
            a.review_state not in (None, "pending")
            or a.review_verdict is not None
            or a.test_state is not None
        )
    )
    if still_stale:
        import logging  # noqa: PLC0415

        logging.warning(
            "reconcile_rescued_blocked_rows: %s#%s Test/Review reset for "
            "sha %s could not be confirmed on re-read for %s — leaving "
            "resumed_sha unset so a later tick retries",
            repo_name, issue_number, live_sha, ", ".join(still_stale),
        )
        return changed_key

    state.set_rescue_watch(repo_name, issue_number, baseline=live_sha, resumed_sha=live_sha)
    return dq.entry_key(repo_name, issue_number)


def reconcile_rescued_blocked_rows(
    config: Config, *, board: Board | None = None, now: float | None = None
) -> list[str]:
    """#4217: detect an out-of-band push to a `blocked` drive-queue row's
    branch, record it (#4216's storage), and once a rescued row's PR checks
    read CI-green, dispatch only the missing gates — no new Work leg, no
    fix-round spend, no `remove && add`.

    Two independent things, run together per row because both need the
    same live branch SHA (:func:`_reconcile_one_rescued_row`):

    1. **Detection**, for ANY `blocked` row: the branch's live HEAD differs
       from the watermark this sweep last confirmed it sitting on
       (``coord.state.get_rescue_watch``/``set_rescue_watch``) — nobody but
       this sweep moves that watermark, so any difference is, by
       construction, a push this sweep did not itself cause. Recorded via
       ``coord.state.set_drive_queue_intervention`` with
       ``coord.drive_queue.RESCUE_INTERVENTION_BY``/``describe_out_of_
       band_push`` — the SAME storage/rendering #4216 built, just authored
       by the sweep instead of an operator, so `coord drive-queue list`/the
       board API/the dashboard show it identically either way. A row's
       FIRST tick under this sweep only establishes the watermark (nothing
       to compare against yet) — it never fires a "rescued" record for a
       row that was never actually pushed to.

    2. **Auto-resume**, for :func:`coord.drive_queue.is_rescue_resume_
       eligible` rows only: once this sweep's OWN watermark shows the row
       sitting on a rescued head it has not already resumed, and that
       head's PR checks read CI-green
       (:func:`coord.drive_queue.conflict_fix_push_ci_verdict` — the SAME
       verdict ``requeue_after_conflict_fix`` trusts), this clears the
       issue's Test/Review verdicts so the bulk dispatchers ALREADY running
       every daemon tick (``coord.notify.run_drain`` → ``dispatch_pending_
       smoke``/``dispatch_pending_reviews``) pick the row back up on their
       own — Test before Review, via that pipeline's own existing
       ``test_precedes_review`` gate, unchanged by this function. A red
       verdict from that fresh Test/Review run needs no handling here
       either: the `blocked` drive-queue row was never moved out of
       `blocked`, and the intervention record stays in place either way —
       "a red result after the rescue returns the row to blocked, keeping
       the record" is simply what never changing it in the first place
       already gives.

    #1616: deliberately NOT a dispatcher itself — this only corrects a
    stale reading (an out-of-band push nothing else observed) and clears a
    now-stale verdict, the same "sibling pass that corrects a guess, never
    dispatches" shape :func:`reconcile_late_agent_reports` already follows
    for its own #2547 correction. The actual Test/Review dispatch is left
    to ``run_drain``, which already runs immediately after this on the
    daemon's own tick (see ``coord.serve_app``'s ``_tick_loop``) — adding a
    second, duplicate dispatch call here would be exactly the "two
    surfaces answering the same question" split this codebase's own review
    bar rejects.

    #2085/#4036: ``coord.board_doctor.run_conflict_fix_ceiling_pending_
    sweep`` already owns "a ceiling-blocked row whose branch moved and
    reads CI-green" for the specific case where a `type="conflict-fix"`
    leg is what pushed the fix — it resets the SAME Test/Review stage
    this function does, but ALSO grants a fresh #2972 fix-round budget via
    a full remove+re-add (``sweep_drive_queue_requeue``), because
    dispatching that leg is what spent the old one. This sweep's own
    auto-resume (bullet 2) explicitly defers — a ceiling-blocked row with a
    conflict-fix leg dispatched after its blocking work leg finished is
    left untouched here (see :func:`_reconcile_one_rescued_row`'s own
    guard) — so the two can never answer "reset this row's stage" for the
    same event: that sweep owns every conflict-fix-leg rescue, this one
    owns every OTHER ceiling-blocked rescue (a hand push, with no
    conflict-fix leg involved) plus every `held` row (which that sweep's
    own candidate list — ceiling-blocked only — never looks at). Unlike
    that sweep, this one's resume is deliberately budget-preserving: no
    fresh fix-round grant, because nothing here dispatched a leg that
    would have spent one.

    A third existing answer to "has the head moved past the recorded
    verdict", ``coord.smoke._test_verdict_is_stale``, is not reused here
    because it never fires for a `failed` verdict — the exact shape this
    sweep exists to unstick (a row ceiling-blocked specifically because
    its LAST Test/Review run already came back red or was never retried)
    needs a watermark that notices a push regardless of what the stale
    verdict says, not an extension of a check that stays silent for it.

    Best-effort throughout: any one row's live GitHub read failing, or a
    repo/PR this sweep cannot resolve, skips that row and moves on to the
    next rather than aborting the sweep. Returns the ``repo#issue`` keys
    this pass changed something for, mirroring
    :func:`reconcile_completed_assignments`'s own return shape.
    """
    import logging  # noqa: PLC0415

    from coord import state  # noqa: PLC0415

    if board is None:
        board = state.build_board()
    if now is None:
        now = time.time()

    changed: list[str] = []
    try:
        rows = state.list_drive_queue()
    except Exception:  # noqa: BLE001 — a tick must never crash the daemon
        logging.warning(
            "reconcile_rescued_blocked_rows: list_drive_queue failed", exc_info=True
        )
        return changed

    for row in rows:
        try:
            key = _reconcile_one_rescued_row(row, board, config, now=now)
        except Exception:  # noqa: BLE001 — one poisoned row must not abort the sweep
            logging.warning(
                "reconcile_rescued_blocked_rows: %s#%s failed",
                row.get("repo_name"), row.get("issue_number"), exc_info=True,
            )
            continue
        if key is not None:
            changed.append(key)

    return changed


def _environmental_cause_phrase(classification: "FailureClassification") -> str:
    """A human phrase naming *classification*'s actual cause for the #3315
    park message — never the fixed "rate limit" string the message used to
    print unconditionally (#3315 review).

    ``classify_failure`` already tells a usage-limit kill apart from a bare
    API error and, within an API error, carries the HTTP status when the
    worker's own output named one — but the park message ignored all of that
    and always said "an exhausted account usage limit (HTTP 429/5xx rate
    limit)", even for a genuine ``overloaded_error``/``internal_server_error``
    5xx that has nothing to do with rate limiting. An operator diagnosing a
    real provider outage from that wording goes looking for a rate limit that
    was never there.
    """
    from coord.failure_class import (  # noqa: PLC0415
        KIND_API_ERROR,
        KIND_INFRA,
        KIND_NETWORK,
        KIND_SETUP,
        KIND_SILENT,
        KIND_USAGE_LIMIT,
    )

    if classification.kind == KIND_SILENT:
        # #3705: a Test-stage worker that died reporting nothing at all —
        # not a provider signal, just no diagnostic to hand anyone.
        return "a Test-stage worker repeatedly dying with no reason recorded (#1605)"
    if classification.kind == KIND_USAGE_LIMIT:
        return "an exhausted account usage limit"
    if classification.kind == KIND_API_ERROR:
        status = classification.api_status
        if status == 429:
            return "a sustained provider rate limit (HTTP 429)"
        if status is not None and 500 <= status < 600:
            return f"a sustained provider server error (HTTP {status})"
        return "a sustained provider API error"
    if classification.kind == KIND_NETWORK:
        return "a sustained network/transport failure"
    if classification.kind == KIND_INFRA:
        # #3670: the Test-stage runner/worktree infrastructure itself kept
        # failing — a worktree repeatedly vanishing mid-run, a runner
        # repeatedly killed before it could report — never the code.
        return "a sustained Test-stage infrastructure failure"
    if classification.kind == KIND_SETUP:
        # #4018: the agent itself kept failing BEFORE a worker ever spawned
        # — a worktree checkout or dependency pull, never the code (no
        # worker ran to have a code defect in the first place).
        return "a sustained agent pre-spawn setup failure (worktree/pull)"
    return "a sustained environmental failure"  # pragma: no cover — defensive


def propagate_smoke_terminal_failure(
    *,
    parent_assignment_id: str | None,
    failure_reason: str | None,
    environmental: bool | None = None,
    fanout_parent_id: str | None = None,
    operator_cancelled: bool = False,
    exit_code: int | None = None,
) -> None:
    """#1605: resolve a work row's ``test_state`` when its Test-stage
    (``type="smoke"``) child dies without ever reporting pass/fail.

    *operator_cancelled* (#3333): set ``True`` when *parent_assignment_id*'s
    own terminal status came from an operator ``coord stop`` (agent
    ``/status`` entry ``status == "cancelled"``), never a genuine crash or
    test failure. For a #3182 fan-out leg (*fanout_parent_id* given) whose
    OTHER sibling legs are still running or already carry a `"passed"`
    verdict, this skips the ordinary WORK/environmental classification below
    entirely and instead clears *this leg's own* ``test_state`` back to
    ``None`` — never ``"failed"`` — so the leg reads exactly like an
    unresolved #1605 environmental death: `coord.smoke.finalize_smoke_fanout`
    treats an unset/`"running"` leg as "not everyone has reported in yet"
    (never folds it into the aggregate) and
    `coord.smoke._find_leg_for_partition`'s existing retry criterion (a
    terminal row with no real verdict) redispatches a fresh leg for the same
    partition on the next `dispatch_pending_smoke` tick. Without this, a
    single cancelled leg's terminal write would let `finalize_smoke_fanout`
    fold `"failed"` into the parent's AND-across-legs aggregate even while a
    sibling partition is still green or still running — the same
    parent-keyed over-reach `release_review_claim_if_row_is_review` (#3206)
    fixed for review claims, here in the Test stage: `coord stop` on a leg is
    an operator saying "this leg should not exist", never evidence the code
    under test is broken (the quadraui#952 incident: a still-running
    `[macos]` leg and an already-PASSED `[gtk+windows]` leg sat next to a
    `coord stop`-cancelled duplicate `[macos]` leg, and the cancellation
    alone flipped the parent's verdict to `"failed"`).

    A no leg-manifest sibling (a genuinely solo cancellation, or every
    sibling already terminal-without-a-real-verdict itself) falls through to
    the ordinary classification below unchanged — there is nothing live or
    green left to protect, so recording the classified verdict is correct.

    Before this, a smoke assignment landing on ``status="failed"`` (a dead
    agent, a killed process group, a terminal API error — anything short of
    the worker itself printing ``SMOKE: pass``/``SMOKE: fail``) left the
    parent's ``test_state`` at whatever it was — almost always ``"running"``,
    the marker `dispatch_smoke` stamps the instant it dispatches (#1426).
    Every downstream gate treats ``"running"`` as "no verdict yet" (#1395),
    so the work sits in a state nothing will ever resolve: `coord drive`
    polls it forever, the merge gate never sees a verdict, and `coord
    diagnose --stage test` had nothing to say because it never looked past
    the (terminal, `status="done"`) work row itself.

    Classified through :func:`coord.failure_class.classify_failure` — the
    same #1590 environmental-vs-work split already used for the work/review
    stages, applied here for the first time to the Test stage:

    * **worktree collision** (#4536/#4537: `classify_failure` reports
      `KIND_WORKTREE_COLLISION` — a SIBLING assignment still holds this
      branch's worktree, per the agent's own #3670/#3912 refusal) — checked
      BEFORE every other classification below, including a caller-supplied
      *environmental* override: a scheduling fault, not a provider outage
      or a work defect, so it is cleared unconditionally and does not
      spend `ENVIRONMENTAL_SMOKE_RETRY_BUDGET` (or any other budget) at
      all. The holder's assignment id and the moment the wait started ride
      along in `test_reason`
      (:func:`coord.smoke.worktree_collision_smoke_reason`) so
      :func:`coord.smoke.dispatch_pending_smoke`'s own
      `_worktree_collision_holder_outstanding` gate defers re-dispatch
      until the board shows that holder terminal, or a bounded wait
      expires — never indefinitely, and never requiring an operator.
    * **environmental** (usage limit, an API 5xx, a network drop) — the
      provider's fault, not the work's. Clears ``test_state`` back to
      ``NULL`` (not ``"failed"``) so the daemon's normal
      :func:`coord.smoke.dispatch_pending_smoke` auto-queue picks the work
      row back up on its next tick and re-dispatches a fresh Test stage —
      never spending the bounded ``coord fix`` retry budget on a code defect
      that never existed. #3315: that clear is bounded, not infinite — after
      :data:`coord.smoke.ENVIRONMENTAL_SMOKE_RETRY_BUDGET` CONSECUTIVE
      environmental deaths on the same row (tracked the same way #2272's
      mute-leg budget is, a tally embedded in ``test_reason``) this instead
      parks the row at :data:`coord.smoke.TEST_STATE_BLOCKED` naming the
      cause, so a sustained provider outage (an exhausted weekly usage
      limit, 542 zero-token legs observed on one issue over 12h18m) goes
      quiet instead of re-dispatching against the wall forever.
    * **work** (an unclassifiable crash, a real defect) — records
      ``test_state="failed"`` exactly like a normal non-zero-exit smoke
      completion already does (`coord/notify.py`'s completion handler), so
      the existing bounded `coord fix` loop picks it up from there.
    * **silent** (#3705: *failure_reason* itself is empty — no usage-limit,
      API, network, or infra token to classify, because there is no text at
      all) — this is the #1605 class the module docstring above describes,
      and it is treated like **environmental**, not **work**: there is
      nothing for a `coord fix` worker to act on, so dispatching one only
      adds a full Work→Test→Review cycle onto a row whose original Work may
      already be approved, for zero actionable content. Reclassified via
      :func:`coord.failure_class.silent_test_death` and folded into the same
      bounded clear-and-retry-then-park machinery as a genuine environmental
      death, sharing its budget and tally. Deliberately distinct from
      **work**'s "no RECOGNIZED signal" case, which still has real
      diagnostic text worth a fix worker's time and keeps its current
      ``test_state="failed"`` handling unchanged.

    *exit_code* (#3705) is the deciding evidence for that **silent** branch,
    and every automatic caller must forward it: the dying worker's own
    process exit status, when the agent recorded one. A non-zero exit means
    the worker ran and returned an error — real evidence of a work failure,
    even with no reason text — so only ``exit_code in {0, None}`` reclassifies
    as silent. *operator_cancelled* overrides this, since a `coord stop`
    kills the process group and its exit status reflects the operator's
    signal rather than the code under test. Leaving *exit_code* unset means
    "no exit status is known", which is itself the #1605 shape, so a caller
    that CAN see one and omits it would reclassify genuine failures as silent.

    *environmental* (#2275) overrides that classification when the CALLER
    already knows the answer.  Default ``None`` means "classify from
    *failure_reason*", i.e. every pre-#2275 caller is unchanged.  Pass
    ``True`` only when the reason is coordinator-authored prose describing a
    lost worker rather than a worker's own terminal output — the classifier's
    vocabulary is deliberately restricted to named API/network wire tokens
    (see :mod:`coord.failure_class`) and correctly defaults everything else to
    WORK, so a call site that *knows* the machine ate the worker has to say
    so rather than smuggle a token into its prose.  The only such caller today
    is :func:`_reconcile_no_agent_record`.

    A no-op when *parent_assignment_id* is falsy (a smoke row somehow
    missing its ``review_of_assignment_id`` — should not happen in practice,
    but this must never raise on it).

    *fanout_parent_id* (#3315 review): set this when *parent_assignment_id*
    is a #3182 capability-partition FAN-OUT LEG's own row rather than the
    persistent work parent — i.e. exactly the shape `coord.notify` uses for a
    dead fan-out leg, which self-records onto the leg's own row (never
    straight onto the shared parent — see the module note above
    ``smoke_leg_issue_title`` for why concurrent sibling legs must not race
    on one field) and folds the aggregate separately via
    :func:`coord.smoke.finalize_smoke_fanout`.

    A fan-out leg's own row is fresh every round (a brand-new
    ``uuid.uuid4().hex[:12]`` id minted by `_dispatch_smoke_fanout` each
    time a partition is re-dispatched), so reading the #3315 tally off
    *parent_assignment_id* in that shape always finds an empty, history-less
    row and the budget below could never fire — precisely the gap this
    parameter closes. When given, the ENVIRONMENTAL branch tracks and
    enforces the retry budget against *fanout_parent_id* (the one row that
    persists for the row's whole Test-stage lifetime) instead, and parks
    *that* row — never the leg — once it is exhausted, which is what stops
    `dispatch_pending_smoke` from ever re-entering `_dispatch_smoke_fanout`
    for this work item again (its own-row guard, `coord/smoke.py`'s
    ``test_state in (TEST_STATE_BLOCKED, "running")`` skip). The leg's own
    row is still cleared to ``None``/parked exactly as before so
    `coord.smoke.finalize_smoke_fanout`'s per-leg fold keeps seeing a
    coherent state for it.
    """
    if not parent_assignment_id:
        return
    from coord.failure_class import classify_failure  # noqa: PLC0415
    from coord.smoke import (  # noqa: PLC0415
        ENVIRONMENTAL_SMOKE_RETRY_BUDGET,
        TEST_STATE_BLOCKED,
        _parse_fanout_manifest,
        environmental_smoke_legs,
        environmental_smoke_tally,
        environmental_smoke_tally_reset,
        mute_smoke_legs,
        mute_smoke_tally,
        worktree_collision_smoke_reason,
    )
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_reason,
        load_assignment_test_state,
        record_test_verdict,
    )

    if (
        operator_cancelled
        and fanout_parent_id
        and fanout_parent_id != parent_assignment_id
    ):
        manifest = _parse_fanout_manifest(load_assignment_test_reason(fanout_parent_id)) or []
        siblings_alive_or_passed = any(
            leg_id != parent_assignment_id
            and load_assignment_test_state(leg_id) in (None, "running", "passed")
            for leg_id, _caps, _cmd in manifest
        )
        if siblings_alive_or_passed:
            # #3333: this leg's own status is only "failed" because an
            # operator cancelled it — not because it (or anything else)
            # actually failed — and a sibling partition is still live or
            # already green. Clear this leg's own verdict instead of
            # recording a failure: `finalize_smoke_fanout` then holds the
            # aggregate at "running" (an unset leg is "not everyone has
            # reported in yet", never folded in as "worst") and
            # `_find_leg_for_partition`'s existing retry criterion picks this
            # partition back up for a fresh leg on the next dispatch tick.
            record_test_verdict(
                assignment_id=parent_assignment_id,
                test_state=None,
                test_reason=(
                    "Test-stage fan-out leg cancelled by an operator "
                    "(`coord stop`) while a sibling leg was still running "
                    "or already passed — cleared for a fresh re-dispatch of "
                    "this partition rather than recorded as a work failure "
                    "(#3333); the parent's own verdict is unaffected."
                ),
            )
            return

    classification = classify_failure(failure_reason=failure_reason)

    # #4537: a worktree-collision refusal (#4536's `KIND_WORKTREE_
    # COLLISION` — the agent's own #3670/#3912 "a sibling assignment still
    # holds this branch's worktree" refusal) is checked FIRST, before any
    # caller-supplied *environmental* override below, for the same reason
    # `coord.drive`'s `_decide_worktree_collision` (#4538) checks it before
    # its own `classify_failure` call: this is a scheduling fault, not a
    # provider outage or a work defect, and it must spend NEITHER the
    # `KIND_WORK` "failed" bucket NOR the generic environmental-retry
    # budget a few lines down — `ENVIRONMENTAL_SMOKE_RETRY_BUDGET` is
    # shared across every other environmental cause (a usage limit, an API
    # 5xx), and incident 1 (claude-coordinator#4513) is exactly what
    # spending it here looks like: three collision refusals misread as
    # silent #1605 deaths burned the whole budget and parked the row.
    # Cleared unconditionally instead, every time, carrying the holder's id
    # and the moment the wait started so `coord.smoke.dispatch_pending_
    # smoke`'s own `_worktree_collision_holder_outstanding` gate can defer
    # re-dispatch until that holder goes terminal (or the bounded wait
    # expires) — no operator action, no budget spent.
    if classification.is_worktree_collision:
        holder = classification.holder or "<unknown>"
        record_test_verdict(
            assignment_id=parent_assignment_id,
            test_state=None,
            test_reason=worktree_collision_smoke_reason(holder, now=time.time()),
        )
        return

    if environmental is None:
        is_environmental = classification.is_environmental
        cause = classification.reason
        if (
            not is_environmental
            and not (failure_reason or "").strip()
            and (operator_cancelled or exit_code in (0, None))
        ):
            # #3705: `classify_failure` correctly calls this WORK — its own
            # "no evidence at all defaults to WORK" rule — but that rule is
            # about an UNRECOGNIZED signal, not an ABSENT one. There is a
            # real difference between "the worker's own terminal text didn't
            # match any environmental pattern" (real diagnostic content, a
            # genuine work failure worth a fix worker's time) and "there is
            # no `failure_reason` text at all" (a dead agent, a killed
            # process group — the #1605 class this function exists for,
            # with nothing for a fix worker to act on). Only this caller can
            # tell the two apart, since only it sees whether
            # *failure_reason* itself was ever populated.
            #
            # The additional *exit_code* guard keeps a non-zero exit code
            # (e.g. exit_code=1: the `claude -p` process actually ran and
            # returned an error) as a genuine WORK failure even when the
            # agent captured no classified reason text — a non-zero exit IS
            # a signal, just one without a human-readable reason string.
            # Only `exit_code in {0, None}` qualifies as truly silent.
            #
            # *operator_cancelled* overrides that guard: a `coord stop` kills
            # the worker's process group, so its exit status reports the
            # OPERATOR'S signal, not a verdict on the code under test. Every
            # cancellation is therefore silent by construction, whatever exit
            # code the kill happened to leave behind — the same reasoning as
            # the sibling-protection branch above, applied to a solo leg that
            # has no live sibling left to protect.
            # Treat all of the above like an environmental death: bounded
            # clear-and-retry of the Test stage, parking (never a blind
            # `coord fix`) once the shared #3315 budget is exhausted —
            # instead of ever recording a `test_state="failed"` work verdict
            # with a synthetic placeholder reason and no actual failure
            # behind it.
            from coord.failure_class import silent_test_death  # noqa: PLC0415

            classification = silent_test_death()
            is_environmental = True
            cause = classification.reason
    else:
        is_environmental = bool(environmental)
        cause = failure_reason or classification.reason
    if is_environmental:
        if fanout_parent_id and fanout_parent_id != parent_assignment_id:
            # #3315 review: track + enforce the shared retry budget on the
            # PERSISTENT fan-out parent row, never on this leg's own
            # transient one (see the docstring's `fanout_parent_id` section
            # for why a leg-scoped tally can never reach the budget). The
            # budget is shared across every partition of the fan-out, not
            # tracked per-partition — a 429 window hits every in-flight leg
            # alike, so consecutive deaths of ANY sibling leg are the same
            # evidence of the same outage.
            previous_parent_reason = load_assignment_test_reason(fanout_parent_id)
            env_legs = environmental_smoke_legs(previous_parent_reason) + 1
            if env_legs >= ENVIRONMENTAL_SMOKE_RETRY_BUDGET:
                record_test_verdict(
                    assignment_id=fanout_parent_id,
                    test_state=TEST_STATE_BLOCKED,
                    test_reason=(
                        f"{environmental_smoke_tally(env_legs)}: the "
                        f"Test-stage environmental retry budget "
                        f"({ENVIRONMENTAL_SMOKE_RETRY_BUDGET}) is exhausted "
                        f"after {env_legs} consecutive environmental deaths "
                        f"across this fan-out's capability-partition legs "
                        f"(#3182/#3315) — {cause}. This looks like "
                        f"{_environmental_cause_phrase(classification)}, not "
                        "a code defect, so the row is parked instead of "
                        "re-dispatched — the fleet should go quiet, not "
                        "keep spinning against the wall. Recover with "
                        "`coord diagnose <repo> <issue> --stage test "
                        "--reset` once the provider is healthy again, or "
                        "record the verdict by hand with `coord test "
                        f"--passed|--fail {fanout_parent_id}`."
                    ),
                )
                # The dying leg's own row is parked too (rather than left at
                # a plain "cleared for retry" `None`) so it reads
                # consistently with the parent it just caused to park —
                # `finalize_smoke_fanout` never revisits a row it finds
                # already terminal either way.
                record_test_verdict(
                    assignment_id=parent_assignment_id,
                    test_state=TEST_STATE_BLOCKED,
                    test_reason=(
                        f"Test-stage fan-out leg died environmentally "
                        f"({cause}) — the fan-out's shared #3315 retry "
                        f"budget (tracked on parent {fanout_parent_id}) is "
                        "now exhausted; see the parent row for the full "
                        "reason."
                    ),
                )
                return
            # Preserve — never replace — the parent's existing `test_reason`:
            # it opens with the `[[smoke-fanout:...]]` manifest
            # `finalize_smoke_fanout`/`_find_leg_for_partition` need to find
            # every sibling leg again. `environmental_smoke_tally_reset`
            # strips only a PRIOR tally marker (so repeated deaths update one
            # running count instead of piling up duplicates); the manifest
            # and running-summary text in front of it survive untouched.
            record_test_verdict(
                assignment_id=fanout_parent_id,
                test_state="running",
                test_reason=(
                    f"{environmental_smoke_tally_reset(previous_parent_reason)}"
                    f"\n{environmental_smoke_tally(env_legs)}: {env_legs} of "
                    f"{ENVIRONMENTAL_SMOKE_RETRY_BUDGET} consecutive "
                    "environmental fan-out-leg death(s) so far (#3315) — "
                    f"{cause}."
                ).strip(),
            )
            record_test_verdict(
                assignment_id=parent_assignment_id,
                test_state=None,
                test_reason=(
                    f"Test-stage fan-out leg died environmentally ({cause}) "
                    "— cleared for automatic re-dispatch, not recorded as a "
                    f"work failure (#1605); {env_legs} of "
                    f"{ENVIRONMENTAL_SMOKE_RETRY_BUDGET} of the fan-out's "
                    "shared #3315 retry budget spent so far."
                ),
            )
            return
        # #2272: this clear must CARRY the mute-leg tally, for exactly the
        # reason `dispatch_smoke`'s `running` stamp must. `test_reason` is the
        # only field that survives between Test-stage legs, so any writer that
        # replaces it wholesale silently hands the row a fresh retry budget —
        # and a row that alternates "mute leg" / "worker died environmentally"
        # would then never reach the bound from either side. The tally is not
        # incremented here (an environmental death is a different, genuinely
        # self-healing cause and #1605's unbounded re-dispatch of it is
        # deliberate) — it is only preserved, so mute legs keep counting
        # across it.
        previous_reason = load_assignment_test_reason(parent_assignment_id)
        carried = mute_smoke_legs(previous_reason)
        prefix = f"{mute_smoke_tally(carried)} — " if carried else ""

        # #3315: unlike the mute-leg tally, THIS one IS incremented here — a
        # sustained environmental outage (an exhausted usage limit, a 429/5xx
        # window) is exactly the case #1605's "unbounded re-dispatch is
        # deliberate" reasoning above does not cover: 542 zero-token legs on
        # one issue over 12h18m, stopped only when the provider's own window
        # reset. Bounded at `ENVIRONMENTAL_SMOKE_RETRY_BUDGET` CONSECUTIVE
        # environmental deaths (mirrors `coord/drive.py`'s WORK-stage
        # `_ENVIRONMENTAL_WORK_RETRY_BUDGET`, #2360) — a genuine blip clears
        # in one or two legs, well under budget; a sustained outage parks
        # instead of spinning against the wall.
        env_legs = environmental_smoke_legs(previous_reason) + 1
        if env_legs >= ENVIRONMENTAL_SMOKE_RETRY_BUDGET:
            record_test_verdict(
                assignment_id=parent_assignment_id,
                test_state=TEST_STATE_BLOCKED,
                test_reason=(
                    f"{prefix}{environmental_smoke_tally(env_legs)}: the "
                    f"Test-stage environmental retry budget "
                    f"({ENVIRONMENTAL_SMOKE_RETRY_BUDGET}) is exhausted "
                    f"after {env_legs} consecutive environmental deaths — "
                    f"{cause}. This looks like "
                    f"{_environmental_cause_phrase(classification)}, not a "
                    "code defect, so the row is parked instead of "
                    "re-dispatched (#3315) — the fleet should go quiet, not "
                    "keep spinning against the wall. Recover with `coord "
                    "diagnose <repo> <issue> --stage test --reset` once the "
                    "provider is healthy again, or record the verdict by "
                    f"hand with `coord test --passed|--fail "
                    f"{parent_assignment_id}`."
                ),
            )
            return
        record_test_verdict(
            assignment_id=parent_assignment_id,
            test_state=None,
            test_reason=(
                f"{prefix}{environmental_smoke_tally(env_legs)}: Test stage "
                f"worker died environmentally ({cause}) — cleared for "
                "automatic re-dispatch, not recorded as a work failure "
                f"(#1605); {ENVIRONMENTAL_SMOKE_RETRY_BUDGET - env_legs} of "
                f"the {ENVIRONMENTAL_SMOKE_RETRY_BUDGET}-leg retry budget "
                "left before the row parks instead (#3315)."
            ),
        )
    else:
        record_test_verdict(
            assignment_id=parent_assignment_id,
            test_state="failed",
            test_reason=(
                failure_reason
                or "Test stage worker failed with no reason recorded (#1605)"
            ),
        )


def _capture_plan_best_effort(host: str, assignment_id: str) -> bool:
    """Fetch + persist a plan's structured output from the agent log so the
    TUI's plan detail panel isn't empty after a passive reconcile.  Best
    effort: any failure is swallowed — the terminal-status write already
    landed and is what fixes the stuck box."""
    try:
        from coord.plan_parser import parse_plan_from_agent  # noqa: PLC0415
        from coord.state import save_plan  # noqa: PLC0415

        plan = parse_plan_from_agent(host, assignment_id)
        if plan is None or plan.is_empty():
            return False
        save_plan(assignment_id, plan.to_dict())
        return True
    except Exception:  # noqa: BLE001 — never let plan capture break the reconcile
        return False


def _capture_cost_from_entry_best_effort(assignment_id: str, entry: dict) -> None:
    """#666 Gap A: capture cost from an agent ``completed`` entry when flipping
    a row terminal.

    Best-effort and silent — any exception is swallowed so a cost-capture
    failure never crashes the daemon's reconcile tick.

    Cost source: ``total_cost_usd`` (full-log parse, available when the agent
    serves terminal entries) with ``cost_so_far`` as a fallback.  Either is
    used only when present and > 0 so an un-measured session isn't written as 0.

    #3158: this is only ONE of the two places a terminal row's cost can be
    captured — the daemon's passive reconcile tick, and only for a row it
    catches transitioning to terminal *while the agent still serves the
    ``completed`` entry this function is handed*. A missed tick (agent
    restart, retention, a slow tick) means this function is never even
    called for that row, and ``cost_usd`` stays NULL forever — the #3158
    root cause. ``coord backfill-cost`` (coord/commands/merge.py) is the
    fleet-wide repair for that population, going through each agent's
    ``/logs/<id>`` directly instead of depending on this opportunistic path.
    When THIS function IS reached and finds no cost, it still records that
    fact (see below) so a later backfill run doesn't have to re-parse a log
    that already told us there's nothing in it.

    Token counts are captured separately by ``_capture_tokens_best_effort``
    (#667 Gap B), which is called at the same call site.
    """
    try:
        from coord.state import mark_cost_unmeasured, update_assignment_cost  # noqa: PLC0415

        raw_cost = entry.get("total_cost_usd")
        if raw_cost is None:
            raw_cost = entry.get("cost_so_far")
        if raw_cost is not None:
            try:
                cost = float(raw_cost)
            except (TypeError, ValueError):
                cost = None
            else:
                if cost > 0:
                    update_assignment_cost(assignment_id, cost)
                elif "total_cost_usd" in entry:
                    # #3158: `"total_cost_usd" in entry` (as opposed to just
                    # `raw_cost is not None`) is the signal that
                    # `coord.agent.AgentServer.list_assignments` actually
                    # ran a FULL re-parse of this assignment's log and
                    # found nothing — as opposed to the key being absent
                    # because the log wasn't stream-json or the parse
                    # itself raised. Only that positive case is safe to
                    # record as "un-measured" rather than silently leaving
                    # both columns NULL (indistinguishable from "never
                    # examined") per #1763's "never silently priced at $0".
                    mark_cost_unmeasured(assignment_id)
    except Exception:  # noqa: BLE001 — never let cost capture break the reconcile
        pass


def _capture_tokens_best_effort(assignment_id: str, entry: dict) -> None:
    """#667/#2786: persist token counts (+ turns) from a /status completed entry.

    The agent now parses its own log and includes
    ``input_tokens`` / ``output_tokens`` / ``cache_creation_tokens`` /
    ``cache_read_tokens`` / ``num_turns`` in the completed entry.  We write
    them to the DB here so a passive reconcile also captures tokens (not
    just cost).  Best-effort — any failure is swallowed.
    """
    try:
        input_tokens = int(entry.get("input_tokens") or 0)
        output_tokens = int(entry.get("output_tokens") or 0)
        cache_creation_tokens = int(entry.get("cache_creation_tokens") or 0)
        cache_read_tokens = int(entry.get("cache_read_tokens") or 0)
        num_turns = int(entry.get("num_turns") or 0)
        if input_tokens + output_tokens + cache_creation_tokens + cache_read_tokens == 0:
            return
        from coord.state import update_assignment_tokens  # noqa: PLC0415

        update_assignment_tokens(
            assignment_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_tokens=cache_creation_tokens,
            cache_read_tokens=cache_read_tokens,
            num_turns=num_turns,
        )
    except Exception:  # noqa: BLE001 — never let token capture break the reconcile
        pass


def _capture_stop_reason_best_effort(assignment_id: str, entry: dict) -> None:
    """#2316: persist the raw ``stop_reason`` from a /status completed entry.

    The agent parses its own log and includes ``stop_reason`` on every
    terminal ``completed`` entry (``coord.agent.AgentServer.list_assignments``
    — this predates #2316, only the write path is new). Captured for EVERY
    terminal assignment, not gated on status, so the column reflects the
    worker's own last word (``"end_turn"``, ``"length"``, ``"max_tokens"``,
    ...) regardless of how ``_failure_reason``/the board's ``status``
    classified the run. Best-effort — any failure is swallowed so it can't
    break the reconcile.
    """
    try:
        stop_reason = entry.get("stop_reason")
        if not stop_reason:
            return
        from coord.state import update_assignment_stop_reason  # noqa: PLC0415

        update_assignment_stop_reason(assignment_id, stop_reason)
    except Exception:  # noqa: BLE001 — never let this capture break the reconcile
        pass


def _build_fix_round_retry_briefing(
    failed: Assignment, board: Board, repo_cfg, max_review_iterations: int,
) -> str | None:
    """#1411: rebuild the FIX briefing (reviewer findings included) for a
    retried fix-round assignment.

    ``failed`` is itself a fix worker (``review_iteration > 0``) dispatched
    by the auto-loop — its branch already carries the code the reviewer
    rejected. The generic retry briefing built by :func:`_build_retry_briefing`
    has no notion of *why*, so a plain continuation retry reliably repeats
    the same request-changes verdict (a wasted work+review round) and, worse,
    used to reset ``review_iteration`` to 0 — silently disabling the
    ``max_review_iterations`` flood guard.

    Reuses ``auto_loop._build_fix_briefing`` — the exact function the
    original fix dispatch used — fed with the reviewer's findings recovered
    via ``auto_loop._load_review_findings`` (DB cache → local log → agent
    HTTP → GitHub message bus), the same resolution chain the auto-loop
    itself relies on. This is deliberately a reuse, not a new capability.

    Returns ``None`` when the review chain can't be reconstructed (the
    reviewed work assignment or its review is missing from the board, or the
    findings can't be recovered from any source) — the caller falls back to
    the generic continuation briefing rather than blocking the retry.
    """
    work = board.find_by_id(failed.review_of_assignment_id)
    if work is None:
        return None

    review = next(
        (
            a for a in (*board.active, *board.completed)
            if a.type == "review"
            and a.review_of_assignment_id == failed.review_of_assignment_id
        ),
        None,
    )
    if review is None:
        return None

    from coord.auto_loop import _build_fix_briefing, _load_review_findings  # noqa: PLC0415

    findings = _load_review_findings(
        review, None, None,
        repo_github=repo_cfg.github if repo_cfg is not None else None,
    )
    if findings is None:
        return None

    return _build_fix_briefing(
        work, findings, failed.review_iteration, max_review_iterations,
    )


def _build_retry_briefing(
    failed: Assignment, repo_cfg, *, default_branch: str | None = None,
    board: Board | None = None, max_review_iterations: int = 3,
) -> str:
    """#1101: reconstruct a real briefing for a retried assignment.

    ``failed.briefing`` is frequently empty or unhelpful by the time a
    failed assignment is retried — a `work` assignment's fully-assembled
    briefing (issue body + board context) is built at initial-dispatch
    time and not always persisted back onto the stored ``Assignment``.
    Replaying it verbatim can hand the retried worker nothing at all,
    which reproduced as the worker exiting in one turn with 0 commits
    (silently reclassified as "advisory" instead of a broken dispatch).

    This rebuilds something the worker can act on:
    - the original briefing text when present, else a fresh fetch of the
      issue body from GitHub (mirrors ``coord assign``'s own
      auto-generate-from-issue-body fallback) so the briefing is never
      blank;
    - continuation instructions when the failed assignment already has a
      branch (mirrors the equivalent ``coord fix`` briefing in
      ``plan_followup.py``): don't start over, inspect what's already
      committed;
    - the recorded failure reason, so the worker knows why the previous
      attempt stopped instead of re-discovering it from scratch.

    #1411: when *failed* is itself a fix round (``review_iteration > 0``),
    the ``## Task`` section is instead the rebuilt FIX briefing — reviewer
    findings included — via :func:`_build_fix_round_retry_briefing`, so the
    retry knows what the reviewer objected to instead of blindly redoing
    work the branch already contains.
    """
    fix_task: str | None = None
    if failed.review_iteration and failed.review_iteration > 0 and board is not None:
        fix_task = _build_fix_round_retry_briefing(
            failed, board, repo_cfg, max_review_iterations,
        )

    base = (failed.briefing or "").strip()
    if not base and fix_task is None and repo_cfg is not None:
        try:
            from coord import github_ops  # noqa: PLC0415

            issue_data = github_ops.get_issue(repo_cfg.github, failed.issue_number)
            issue_body = issue_data.get("body", "")
            if issue_body:
                base = f"Issue #{failed.issue_number}: {failed.issue_title}\n\n{issue_body}"
        except RuntimeError:
            pass  # best-effort — fall through with whatever we have

    sections: list[str] = []
    if failed.branch:
        # #934: point the retry's diff/log instructions at `feature/ms-NN`
        # when this issue belongs to a milestone and the repo opted into the
        # git model — falls back to `default_branch` (today's behavior)
        # otherwise. Callers that already resolved this (``_reassign``) pass
        # it in via *default_branch*; otherwise resolve it here, but only
        # perform the milestone lookup (a `gh` call) when the repo opted in.
        if default_branch is None:
            default_branch = (repo_cfg.default_branch if repo_cfg is not None else None) or "main"
            if repo_cfg is not None and getattr(repo_cfg, "develop_branch", None):
                from coord.branch_model import (  # noqa: PLC0415
                    fetch_issue_milestone_number,
                    resolve_base_branch,
                )

                milestone_number = fetch_issue_milestone_number(
                    repo_cfg.github, failed.issue_number,
                )
                default_branch = resolve_base_branch(repo_cfg, milestone_number)
        sections.append(
            "## Retry — continuing existing work\n"
            f"This is a retry of a previously failed assignment "
            f"({failed.assignment_id}). The previous worker's branch "
            f"`{failed.branch}` already exists and may carry real, "
            f"committed work — you are continuing it, NOT starting over.\n"
            f"Run `git fetch origin && git log --oneline "
            f"origin/{default_branch}..HEAD` to see what's already done, "
            f"and `git diff origin/{default_branch}...HEAD` for the full "
            f"diff, before writing any new code."
        )
    if failed.failure_reason:
        sections.append(f"## Why the previous attempt failed\n{failed.failure_reason}")
    if fix_task is not None:
        sections.append(
            f"## Task — fix round {failed.review_iteration} "
            f"(reviewer findings included)\n{fix_task}"
        )
    elif base:
        sections.append(f"## Task\n{base}")
    if not sections:
        # Nothing stored, nothing fetched, no branch context either — this
        # is exactly the silent-empty-briefing failure mode from #1101.
        sections.append(
            f"Issue #{failed.issue_number}: {failed.issue_title}\n\n"
            f"(No stored briefing or issue body was available to "
            f"reconstruct this retry — investigate issue "
            f"#{failed.issue_number} directly.)"
        )
    return "\n\n".join(sections)


def _running_by_machine(board: Board) -> dict[str, list[Assignment]]:
    """Group ``board.active`` running assignments by machine name (#1417).

    Shared by :func:`_reassign` and :func:`describe_no_candidate_machines` so
    the two paths can never drift on what counts as "running".
    """
    running: dict[str, list[Assignment]] = {}
    for a in board.active:
        if a.status == "running":
            running.setdefault(a.machine_name, []).append(a)
    return running


def _machine_capacity(machine: Machine, config: Config) -> int:
    """Effective concurrent-assignment cap for *machine* (#1417).

    ``machines[].max_workers`` in coordinator.yml overrides the fleet-wide
    ``concurrency.max_workers`` default — set it lower on hardware that
    can't keep up with the fleet norm (e.g. a 4-core box among 20-core
    desktops). Unset (``None``) means "use the fleet-wide default", so a
    single running assignment no longer reads as "full" the way a bare
    ``machine in busy`` membership check used to (#1417).
    """
    return machine.max_workers if machine.max_workers is not None else config.concurrency.max_workers


class UnsupportedRetryType(ValueError):
    """Raised by :func:`_reassign` when *failed.type* cannot be safely
    re-dispatched through the work-retry path (#1636).

    ``_reassign`` used to hardcode ``type="work"`` on every retry regardless
    of the failed assignment's actual type — a retried ``smoke``/``review``
    row silently came back as a fresh WORK worker (model escalated) pointed
    at the already-complete branch, instead of re-running the Test/Review
    stage. Raising here — instead of silently downgrading to work — lets
    every caller (``coord retry``, ``auto_reassign``) surface the command
    that actually re-runs the right stage rather than quietly doing the
    wrong thing.
    """

    def __init__(self, assignment_type: str, work_assignment_id: str | None):
        self.assignment_type = assignment_type
        self.work_assignment_id = work_assignment_id
        super().__init__(
            f"assignment type {assignment_type!r} cannot be retried "
            "through the work-retry path"
        )


# #1636: types whose failed row can be re-dispatched with the exact command
# that re-runs their stage — `review_of_assignment_id` on a smoke/review
# assignment is the work assignment it targets, so the hint is always
# actionable when set. Extend this map, not the work-retry path, when a new
# non-WORK_LIKE type grows its own retry story.
_RETRY_REDIRECT_FLAGS: dict[str, str] = {
    "smoke": "--smoke-of",
    "review": "--review-of",
}


def describe_unsupported_retry_type(exc: UnsupportedRetryType) -> str:
    """Human-readable refusal message for :class:`UnsupportedRetryType` (#1636).

    Mirrors :func:`describe_no_candidate_machines` — a caller shouldn't have
    to hand-craft the "this can't be retried" message.
    """
    flag = _RETRY_REDIRECT_FLAGS.get(exc.assignment_type)
    if flag is not None and exc.work_assignment_id:
        return (
            f"assignment type {exc.assignment_type!r} cannot be retried "
            "with `coord retry` — that would silently re-dispatch it as a "
            "fresh work worker on the already-complete branch. Re-run its "
            f"stage instead: `coord assign --interactive {flag} "
            f"{exc.work_assignment_id}`."
        )
    return (
        f"assignment type {exc.assignment_type!r} cannot be retried with "
        "`coord retry` — that would silently re-dispatch it as a fresh "
        "work worker. Re-dispatch it through its own path instead."
    )


class RetryProviderMismatch(ValueError):
    """Raised by :func:`_reassign` when a retry would resolve to a
    different provider than the failed run it is replacing (#2323).

    A retry that consults ``providers.labels`` can legitimately land on a
    different provider than *this exact assignment row* if the issue's
    labels or ``coordinator.yml`` changed between the original dispatch and
    the retry — but silently substituting the provider is exactly the #1796
    failure mode one level up: an operator (or an unattended `coord drive`)
    asking to retry a `harness:opencode` leg is not asking to move it to
    `claude`, even if that is where today's precedence chain would land.
    Refuse instead, the same way the #437 TOS gate refuses rather than
    substitutes a human-attended provider.
    """

    def __init__(self, failed_provider: str, resolved_provider: str):
        self.failed_provider = failed_provider
        self.resolved_provider = resolved_provider
        super().__init__(
            f"retry would move this assignment from provider "
            f"{failed_provider!r} to {resolved_provider!r}"
        )


def describe_retry_provider_mismatch(exc: RetryProviderMismatch) -> str:
    """Human-readable refusal message for :class:`RetryProviderMismatch`
    (#2323).

    Mirrors :func:`describe_unsupported_retry_type`'s shape — names both
    providers and points at the deliberate override an operator who
    actually wants the move can use.
    """
    return (
        f"refusing retry: the failed run dispatched through provider "
        f"{exc.failed_provider!r}, but this retry resolves to "
        f"{exc.resolved_provider!r} — retrying would silently move the "
        "work onto a different provider (and, for a claude provider, walk "
        "a model-escalation ladder that has no meaning for the other one). "
        "If the issue's labels or `providers.labels` changed since the "
        "original dispatch and the move is intentional, dispatch by hand "
        "instead: `coord assign --interactive`."
    )


def _resolve_retry_provider(
    failed: Assignment, config: Config, issue_labels: list[str] | None,
) -> str:
    """Resolve (and #437 TOS-guard) the provider a retry of *failed* would
    dispatch through, refusing if it differs from the provider the failed
    run itself used (#2323).

    Mirrors a first work dispatch's resolution precedence exactly
    (``coord.dispatch.dispatch``, ``coord/dispatch.py:548``): spec (always
    ``None`` here — a retry never carries a fresh per-spec override) ->
    ``providers.labels`` (gated to ``failed.type == "work"``, the same
    restriction the first dispatch applies) -> repo default ->
    ``providers.default``.

    Args:
        failed: The failed/advisory assignment being retried.
        config: The coordinator config.
        issue_labels: The target issue's current GitHub label names, or
            ``None``/empty when unavailable — falls back to no label match,
            reproducing pre-#2323 (label-blind) resolution for that one
            issue rather than raising.

    Returns:
        The resolved (and TOS-cleared) provider name.

    Raises:
        ValueError: the #437 TOS gate refuses (the resolved provider is
            ``human_attended_only``) — same contract
            :func:`coord.providers.guard_unattended_dispatch` uses.
        RetryProviderMismatch: the resolved provider differs from
            ``failed.provider_name`` (falling back to ``"claude"`` for a
            row dispatched before #324 started recording it).
    """
    from coord.providers import guard_unattended_dispatch  # noqa: PLC0415

    repo_for_provider = config.repo(failed.repo_name)
    # #1889/#2323: providers.labels routes work dispatches by the issue's
    # harness-eval label — gated to type="work" exactly as the first
    # dispatch gates it (coord/dispatch.py:548) so a label meant for the
    # eventual work dispatch never leaks into mock-author/test-author
    # retries that never saw it on their original dispatch either.
    provider_issue_labels = issue_labels if failed.type == "work" else None
    resolved = guard_unattended_dispatch(
        spec_provider=None,
        repo_provider=(
            repo_for_provider.provider if repo_for_provider is not None else None
        ),
        providers_cfg=config.providers,
        models_cfg=config.models,
        where="auto-reassign (reconcile)",
        issue_labels=provider_issue_labels,
    )
    # #324: None means "dispatched before #324 landed or via a path that
    # doesn't set this field" — the documented implicit default is "claude".
    failed_provider = failed.provider_name or "claude"
    if resolved != failed_provider:
        raise RetryProviderMismatch(failed_provider, resolved)
    return resolved


def _issue_liveness_from_cache(
    board: Board,
    repo_name: str,
    issue_number: int,
    branch: str | None = None,
) -> tuple[bool, bool]:
    """#3376: local-only ``issue_liveness_fetcher`` for `_reassign` —
    "issue closed" from the local `issues` cache table (`coord.state.
    get_cached_issue_state`, `None` reads as "unknown", never as closed),
    "branch merged" from this already-fetched *board*'s own completed
    assignments (mirrors `coord.drive_queue.IssueFacts.merged`'s
    derivation: a work-like assignment for this issue whose status is
    ``"merged"``). Neither call touches GitHub — same "no live probe from
    a passive tick" posture as the ``cached_labels`` lookup beside this
    function's one caller.

    #3436: when *branch* is given (the failed row's own `Assignment.
    branch` — the branch a retry would actually land on), the "merged"
    scan is additionally scoped to rows on THAT branch, not merely any
    completed row for the issue — a merged review-leg row for the same
    issue on a *different*, zero-commit branch must not read as "this
    issue's work already merged" and block a retry of the real, unmerged
    work branch. `branch=None` keeps the original issue-scoped behaviour.
    """
    from coord.state import get_cached_issue_state  # noqa: PLC0415

    issue_closed = get_cached_issue_state(repo_name, issue_number) == "closed"
    branch_merged = any(
        a.repo_name == repo_name
        and a.issue_number == issue_number
        and a.status == "merged"
        and (branch is None or a.branch == branch)
        for a in board.completed
    )
    return issue_closed, branch_merged


def drive_queue_pinned_machine(repo_name: str, issue_number: int) -> str:
    """The drive-queue row's `machine=` pin for *(repo_name, issue_number)*,
    or `""` when unpinned or no row exists (#4056).

    The ONE place both `_reassign` call sites — `coord retry`'s CLI and
    `reconcile()`'s own passive auto-reassign tick — ask "is this retry
    pinned to a machine": reads `coord.state.get_drive_queue_entry`, the
    same row `coord drive-queue show` renders, rather than keeping a second
    notion of "the pin" beside it (#2096, "one question, one answer").
    """
    from coord.state import get_drive_queue_entry  # noqa: PLC0415

    entry = get_drive_queue_entry(repo_name, issue_number)
    return (entry or {}).get("machine") or ""


def _reassign(
    failed: Assignment, board: Board, config: Config,
    *,
    model: str | None = None,
    issue_labels: list[str] | None = None,
    credential_fetcher=None,
    issue_liveness_fetcher=None,
    branch_exists_fetcher=None,
    pinned_machine_fetcher=None,
) -> Assignment | None:
    """Re-dispatch a failed assignment to a machine with spare capacity.

    *model* overrides the model tier on the retry. When None, the
    original assignment's model is reused (escalation happens at the call
    site — and must only be requested when the retry resolves to the same
    claude-family provider the failed run used, #2323: the claude
    escalation ladder means nothing to another provider).

    *issue_labels* (#2323) is the target issue's current GitHub label
    names, threaded into provider resolution via
    :func:`_resolve_retry_provider` so ``providers.labels`` is honoured on
    a retry the same way it is on a first dispatch — without this, every
    retry fell through to the repo/global default regardless of which
    label originally routed the issue.

    *credential_fetcher* (#3371) is an optional ``(machine: Machine) ->
    bool`` callable — ``True`` means "still routable", matching
    ``coord.network.claude_credential_reachable``'s contract (that is also
    the default `reconcile()` wires in at this function's one call site
    below). `None` (the default here) performs no probe at all and
    excludes nothing — same opt-in shape as `coord.dispatch.dispatch`'s
    *status_fetcher*/*credential_fetcher*, kept opt-in on this LOWER-level
    function specifically so every existing direct caller/test of
    `_reassign` stays byte-for-byte unaffected; the real wiring happens
    one level up, at `reconcile()`'s own call site, which IS a production
    entry point.

    *issue_liveness_fetcher* (#3376) is an optional ``(repo_name: str,
    issue_number: int, branch: str | None) -> (issue_closed: bool,
    branch_merged: bool)`` callable — the other two predicates of the same
    STRUCTURAL DISPATCH-LIVENESS GATE `coord.dispatch.dispatch()` itself
    checks (see `coord.dispatch_liveness`). `None` (the default here)
    performs no check and skips nothing — same opt-in shape as
    *credential_fetcher* above, for the same reason: the real wiring
    happens at `reconcile()`'s own call site. Unlike *credential_fetcher*
    (a machine FILTER — an unhealthy machine is simply excluded from
    *candidates*), a positive hit here means the auto-reassign attempt
    itself is pointless — #3367's own incident was exactly this shape one
    layer up (four auto-retried review dispatches against a dead host);
    #3376 generalizes it to "is the thing being retried still real at
    all", so this returns ``None`` (skip, exactly like "no candidate
    machines") rather than trying another machine. #3436: *branch* is
    ``failed.branch`` — the exact branch a retry would land on — so a
    merged sibling branch for the same issue no longer masquerades as
    "this issue's work already merged".

    *branch_exists_fetcher* (#4017) is an optional ``(repo_github: str,
    branch: str) -> bool`` callable, same opt-in shape as the two fetchers
    above — ``None`` (the default here) performs no check, preserving this
    function's old unconditional behavior for every direct caller/test that
    doesn't pass it. The real wiring (`coord.github_ops.
    branch_exists_on_remote`) happens at `reconcile()`'s and `coord
    retry`'s own call sites. A leg that dies before its first push (e.g. a
    dependency-pull failure) never puts ``failed.branch`` on origin, so a
    plain ``target_branch`` continuation of it is exactly the payload
    `_setup_worktree` (#3857) permanently refuses — wedging every later
    retry. When the fetcher confirms the branch is absent, this also sets
    ``payload["fresh_branch"] = True`` so the agent starts a fresh branch
    under the SAME name instead of refusing.

    *pinned_machine_fetcher* (#4056) is an optional ``(repo_name: str,
    issue_number: int) -> str`` callable — a non-empty return is the
    drive-queue row's explicit ``machine=`` pin, same opt-in shape as the
    other fetchers above. ``None`` (the default here) performs no lookup
    and pins nothing, preserving this function's old behavior for every
    direct caller/test that doesn't pass it. The real wiring
    (:func:`drive_queue_pinned_machine`) happens at `reconcile()`'s and
    `coord retry`'s own call sites. When set, the pin wins outright: the
    retry lands on that machine or not at all (`None`, same as "no
    candidate machines") — it never falls back to a different host, even
    the one `route_work_by_capability` below would otherwise pick. With no
    pin, a `type="work"` retry is routed the SAME way a first dispatch is
    (`coord.dispatch.dispatch`'s own STRUCTURAL CAPABILITY-ROUTING GATE) —
    reusing `coord.dispatch.route_work_by_capability` rather than a second
    copy of "what capability does this diff need" (#2096). A capability
    match is equally unconditional: the matched machine or nothing, never
    an arbitrary fallback that can't actually run the backend this issue
    is about.

    Raises :class:`UnsupportedRetryType` when ``failed.type`` is not in
    :data:`coord.models.WORK_LIKE_TYPES` — a ``smoke``/``review``/other
    non-work row must not be silently re-dispatched as a fresh
    ``type="work"`` worker (#1636).

    Raises :class:`RetryProviderMismatch` (#2323) when the resolved
    provider differs from the one the failed run actually used — refuses
    rather than silently moving the work onto a different provider, the
    #1796 rule applied at dispatch.
    """
    if failed.type not in WORK_LIKE_TYPES:
        raise UnsupportedRetryType(failed.type, failed.review_of_assignment_id)

    if issue_liveness_fetcher is not None:
        issue_closed, branch_merged = issue_liveness_fetcher(
            failed.repo_name, failed.issue_number, failed.branch
        )
        refusal = check_dispatch_liveness(
            repo_name=failed.repo_name,
            issue_number=failed.issue_number,
            machine_name=failed.machine_name or "",
            issue_closed=issue_closed,
            branch_merged=branch_merged,
        )
        if refusal is not None:
            record_dispatch_refusal(
                refusal,
                repo_name=failed.repo_name,
                issue_number=failed.issue_number,
                machine_name=failed.machine_name or "",
                assignment_type=failed.type,
            )
            return None

    from coord.machine_pause import paused_set
    paused = paused_set(config.machines)
    running = _running_by_machine(board)

    # #1417: fleet-wide cap first — respected regardless of per-machine
    # headroom, mirroring `concurrency.max_workers`'s documented meaning as
    # the total concurrent-worker budget across the whole fleet.
    fleet_running = sum(len(v) for v in running.values())
    if fleet_running >= config.concurrency.max_workers:
        return None

    def has_room(m: Machine) -> bool:
        return len(running.get(m.name, [])) < _machine_capacity(m, config)

    # #437: STRUCTURAL TOS-COMPLIANCE GATE — auto-reassign is an
    # unattended dispatch path; refuse to retry through a provider that
    # opts out of unattended use.  #2323: also resolves through
    # `providers.labels` (gated to type="work", exactly as a first
    # dispatch gates it) instead of skipping straight to the repo/global
    # default, and refuses outright — RetryProviderMismatch, NOT a silent
    # `return None` — when the resolution disagrees with the provider the
    # failed run actually used.  A plain TOS ValueError still resolves to
    # `return None`: skip the reassignment, leaving the failed assignment
    # for human attention rather than getting silently re-tried on the
    # wrong provider.  Resolved BEFORE machine selection so the #1711
    # capability filter below can key off it.
    try:
        resolved_provider_name = _resolve_retry_provider(failed, config, issue_labels)
    except RetryProviderMismatch:
        raise
    except ValueError:
        return None

    # #1711: STRUCTURAL PROVIDER-AVAILABILITY GATE, applied as a candidate
    # filter — a retry must never route to a machine that hasn't declared
    # it can run the resolved provider (e.g. an `opencode` retry landing on
    # a machine with no `provider:opencode` capability), exactly as a first
    # dispatch refuses that combination (`coord.dispatch.dispatch` →
    # `guard_provider_machine_capability`). Filtering (rather than raising
    # on `candidates[0]`) means a fleet where SOME machine declares the
    # capability still retries there; a fleet where none does falls through
    # to the "no candidates" `return None`, leaving the row for human
    # attention — `describe_no_candidate_machines` names the reason.
    from coord.providers import machine_supports_provider  # noqa: PLC0415

    def can_run_provider(m: Machine) -> bool:
        return machine_supports_provider(m, resolved_provider_name, config.providers)

    # #3371: STRUCTURAL CREDENTIAL-HEALTH FILTER, same opt-in shape as the
    # #1711 capability filter just above — a retry must never route BACK
    # onto a machine a live probe just confirmed can't authenticate. `None`
    # (the default) excludes nothing, so every existing caller/test of
    # `_reassign` is unaffected; `reconcile()`'s own call site below wires
    # `coord.network.claude_credential_reachable`.
    def credential_ok(m: Machine) -> bool:
        return credential_fetcher is None or credential_fetcher(m)

    # Every candidate must clear this regardless of pin/capability routing —
    # it is the base "can this machine even take the dispatch at all"
    # question (repo checked out, provider capability, not paused,
    # credential-reachable). `has_room` is checked separately below so the
    # pin/capability branches can distinguish "the right host, but it's
    # full right now" (wait) from "not even eligible" (also wait — #4056,
    # neither case falls back to an arbitrary host).
    def eligible(m: Machine) -> bool:
        return (
            m.can_work_on(failed.repo_name)
            and m.repo_path(failed.repo_name) is not None
            and can_run_provider(m)
            and m.name not in paused
            and credential_ok(m)
        )

    # #4056: STRUCTURAL RETRY-PLACEMENT GATE — a retry/relaunch must honor
    # the same placement a first dispatch would: the drive-queue row's
    # explicit `machine=` pin (operator intent, wins over everything else),
    # else `coord.dispatch.route_work_by_capability` over the issue's `##
    # Files` and backend tag (the SAME function/question a first dispatch
    # uses — #2096). Either way, when the pinned/capable host isn't
    # actually usable right now (full, paused, unreachable), this returns
    # `None` — the caller's existing "no candidate machines" signal — so
    # the retry WAITS for that host instead of silently moving the work
    # onto one that may not be able to run it at all (`route_work_by_
    # capability`'s own candidate filter already excludes paused machines,
    # but not a full one — `has_room` below covers that).
    pinned_machine_name = (
        pinned_machine_fetcher(failed.repo_name, failed.issue_number)
        if pinned_machine_fetcher is not None
        else ""
    )
    if pinned_machine_name:
        pinned = next((m for m in config.machines if m.name == pinned_machine_name), None)
        if pinned is None or not eligible(pinned) or not has_room(pinned):
            return None
        machine = pinned
    else:
        from coord.dispatch import route_work_by_capability  # noqa: PLC0415

        repo_cfg_for_routing = config.repo(failed.repo_name)
        capability_routing = route_work_by_capability(
            proposed_machine_name=failed.machine_name,
            repo_name=failed.repo_name,
            files_likely=failed.files_allowed,
            machines=config.machines,
            capability_rules=config.smoke_tests.capability_rules,
            repo_requires=(
                repo_cfg_for_routing.requires if repo_cfg_for_routing is not None else ()
            ),
            issue_title=failed.issue_title,
        )
        if capability_routing is not None:
            if capability_routing.unmet_capabilities:
                # `route_work_by_capability`'s own "never zero machines"
                # fallback (#3241/#1678) picks the best-covering machine
                # even when NONE fully satisfies the requirement — correct
                # for a first dispatch (the worker gets an explicit
                # briefing warning and a human reviews it) but wrong for
                # an unattended retry: dispatching it anyway would just
                # reproduce an UNCONFIRMED verdict on a host that can't
                # actually run this backend. Wait for the real target
                # instead.
                return None
            capable = next(
                (m for m in config.machines if m.name == capability_routing.machine_name),
                None,
            )
            if capable is None or not eligible(capable) or not has_room(capable):
                return None
            machine = capable
        else:
            # Backend-neutral issue, no pin — today's plain availability
            # routing: prefer a DIFFERENT machine than the one that just
            # failed, falling back to including it when nothing else is
            # eligible (paused and capability-lacking machines stay
            # excluded even from the fallback).
            candidates = [
                m for m in config.machines
                if eligible(m) and has_room(m) and m.name != failed.machine_name
            ]
            if not candidates:
                candidates = [m for m in config.machines if eligible(m) and has_room(m)]
            if not candidates:
                return None
            machine = candidates[0]

    repo_path = machine.repo_path(failed.repo_name)

    retry_model = model if model is not None else failed.model
    # #2383: `failed.model` can name a model an operator has since REMOVED
    # from `models.escalation` (e.g. a run auto-escalated onto it before the
    # ladder was edited) — inheriting it here forever, on every subsequent
    # auto-reassign of the same lineage, would silently keep dispatching a
    # model the current config no longer sanctions. Only the inherited
    # (`model is None`) path needs this: an explicit caller-supplied `model`
    # is a deliberate choice and passes through unclamped. And only a
    # CLAUDE-family retry needs it — `models.escalation` is a claude-only
    # concept (#2323's "the claude escalation ladder means nothing to
    # another provider"), so an opencode/other-provider model like
    # `opencode/glm-5.2` must never be walked onto the claude ladder just
    # because it doesn't happen to appear on it.
    retry_models = config.models_for_provider(resolved_provider_name)
    if (
        model is None
        and (
            resolved_provider_name == "claude"
            or config.provider_has_models_config(resolved_provider_name)
        )
        and retry_model not in (*retry_models.escalation, retry_models.default)
    ):
        retry_model = (
            retry_models.escalation[-1]
            if retry_models.escalation
            else retry_models.default
        )
    retry_model_wire = retry_models.resolve(retry_model)

    repo_cfg = config.repo(failed.repo_name)
    # #934: retry inherits `feature/ms-NN` as its integration base when this
    # issue belongs to a milestone and the repo opted into the git model —
    # falls back to `default_branch` (today's behavior) otherwise. Resolved
    # once and reused for both the briefing's diff instructions and the
    # `branch` payload field below, so they never disagree. The milestone
    # lookup itself is skipped (no `gh` call) when the repo hasn't opted in.
    retry_default_branch = (repo_cfg.default_branch if repo_cfg is not None else None) or "main"
    if repo_cfg is not None and getattr(repo_cfg, "develop_branch", None):
        from coord.branch_model import (  # noqa: PLC0415
            fetch_issue_milestone_number,
            resolve_base_branch,
        )

        milestone_number = fetch_issue_milestone_number(
            repo_cfg.github, failed.issue_number,
        )
        retry_default_branch = resolve_base_branch(repo_cfg, milestone_number)
    retry_briefing = _build_retry_briefing(
        failed, repo_cfg, default_branch=retry_default_branch,
        board=board, max_review_iterations=config.pipeline.max_review_iterations,
    )
    payload = {
        "repo_name": failed.repo_name,
        "repo_path": repo_path,
        "issue_number": failed.issue_number,
        "issue_title": f"[retry] {failed.issue_title}",
        "briefing": retry_briefing,
        "files_allowed": failed.files_allowed,
        "files_forbidden": failed.files_forbidden,
        "pull_repos": [],
        # #1636: carries the failed assignment's own type (guaranteed to be
        # in WORK_LIKE_TYPES by the guard above) instead of hardcoding
        # "work" — a "mock-author"/"test-author" retry must not silently
        # relabel itself as plain work.
        "type": failed.type,
        "model": retry_model_wire,
        # #255: retry inherits the repo's configured default branch as the
        # worker's integration base (the start point / rebase target).
        "branch": retry_default_branch,
    }
    # #2323: name the resolved provider on the wire the same way a first
    # dispatch does (`coord.dispatch._wire_payload_needs_provider_field`) —
    # omitted only for the vanilla, uncustomized "claude" definition so
    # byte-identical payloads survive for every deployment that never
    # touches `providers:`. Without this, `resolved_provider_name` above
    # was resolved (and TOS-guarded, and matched against the failed run)
    # purely for bookkeeping, and the wire payload silently fell back to
    # the agent's hardcoded legacy claude spawn path regardless — the exact
    # bug #2323 reported.
    from coord.dispatch import _wire_payload_needs_provider_field  # noqa: PLC0415
    if _wire_payload_needs_provider_field(resolved_provider_name, config):
        payload["provider"] = resolved_provider_name
    # #1101: continue the failed assignment's actual branch instead of
    # silently forking a fresh one off the repo default — any real work it
    # already committed and pushed must not be orphaned by a retry. Mirrors
    # the `target_branch` wire field `--fix-of`/`--rework-of`/
    # `_dispatch_followup` already use; the agent checks out this exact
    # branch (hard-reset to the remote tip) when it exists on origin. #4017:
    # it does NOT fall back to a fresh branch on its own when the branch is
    # missing — `_setup_worktree` (#3857) hard-refuses an unresolvable
    # `target_branch` instead, since for most callers (a `review`/`smoke`
    # leg grading a specific PR) a missing branch means something is
    # already wrong. A retry's failed leg may simply have died before its
    # first push, so when *branch_exists_fetcher* (opt-in — see this
    # function's own docstring) confirms the branch never reached origin,
    # tell the agent explicitly to start fresh under the same name rather
    # than assume it can resolve `target_branch` itself.
    if failed.branch:
        payload["target_branch"] = failed.branch
        if branch_exists_fetcher is not None:
            repo_github = repo_cfg.github if repo_cfg is not None else None
            if repo_github and not branch_exists_fetcher(repo_github, failed.branch):
                payload["fresh_branch"] = True

    url = f"http://{machine.host}:{AGENT_PORT}/assign"
    try:
        resp = httpx.post(url, json=payload, timeout=ASSIGN_POST_TIMEOUT_SECS)
        resp.raise_for_status()
        agent_response = resp.json()
    except (httpx.HTTPError, httpx.TimeoutException):
        return None

    retry_assignment = Assignment(
        machine_name=machine.name,
        repo_name=failed.repo_name,
        issue_number=failed.issue_number,
        issue_title=f"[retry] {failed.issue_title}",
        files_allowed=failed.files_allowed,
        files_forbidden=failed.files_forbidden,
        briefing=retry_briefing,
        assignment_id=agent_response.get("id") or uuid.uuid4().hex[:12],
        status="running",
        dispatched_at=time.time(),
        type=failed.type,
        model=retry_model,
        # #2323: record the resolved provider the same way a first dispatch
        # does (`response.get("_provider_name")` in coord/commands/
        # dispatch.py) — so the board/TUI and the next retry's own
        # `_resolve_retry_provider` mismatch check see the provider this
        # retry actually ran under, not the one the failed row ran under.
        provider_name=resolved_provider_name,
        # #1101: record the continued branch on the board immediately
        # instead of waiting for a later reconcile backfill from agent
        # /status — the retry payload above already told the agent to
        # check out `failed.branch` via target_branch.
        branch=failed.branch,
        # #1411: carry the fix-loop bookkeeping across the retry. Without
        # this the retry's review_iteration silently resets to 0, so
        # `pipeline.max_review_iterations` loses its accounting — a story
        # that already burned fix rounds looks fresh again. Preserving
        # review_of_assignment_id too keeps the work/review chain intact
        # for `_build_fix_round_retry_briefing` if THIS retry also fails
        # and gets retried again.
        review_iteration=failed.review_iteration,
        review_of_assignment_id=failed.review_of_assignment_id,
        # #1553: carry the oracle-loop slice attribution across the retry
        # too — otherwise a retried acceptance slice silently falls back to
        # being booked against the milestone's tracking issue and the
        # child's row goes quiet again mid-run. None for ordinary work.
        for_issue_number=failed.for_issue_number,
    )
    board.active.append(retry_assignment)

    from coord.state import record_dispatched_assignment
    repo = config.repo(failed.repo_name)
    if repo is not None:
        record_dispatched_assignment(
            assignment=retry_assignment,
            repo_github=repo.github,
        )

    return retry_assignment


def describe_no_candidate_machines(
    failed: Assignment, board: Board, config: Config,
    issue_labels: list[str] | None = None,
    pinned_machine_fetcher=None,
) -> str:
    """Explain why :func:`_reassign` found no candidate machine (#1396).

    ``_reassign`` silently returns ``None`` on any of: no machine with spare
    capacity can work on the repo, a TOS-gate refusal, or a dispatch POST
    failure — so a caller (``coord retry``) can only ever say "no available
    machine to retry on", which is true from the code's point of view and
    useless to an operator when ``coord status`` shows every machine well
    under capacity. The real cause is almost always a phantom ``running``
    board row: a dead interactive (``claude-pty``) session that nothing
    reaped, still counted against the machine's capacity.

    Mirrors ``_reassign``'s exact candidate filter (repo capability, repo
    path, pause set, capacity check, #1711 provider-capability check,
    same-machine exclusion — #1417 replaced the old binary "any running
    assignment = busy" rule with a per-machine capacity count against
    ``machines[].max_workers``/``concurrency.max_workers``) but keeps a
    reason per excluded machine instead of discarding it, so the message
    names the blocking machines and what they're apparently running —
    including the age, which makes a 400-hour-old phantom obvious at a
    glance.

    *issue_labels* (#2323) threads the same label list the caller handed
    ``_reassign``, so the provider this diagnostic resolves (for the #1711
    capability lines) matches the one the retry actually resolved.

    *pinned_machine_fetcher* (#4056) is the same optional
    ``(repo_name, issue_number) -> str`` callable as ``_reassign``'s own
    parameter of that name. When it names a pin, or when no pin exists but
    ``route_work_by_capability`` names a capability-routed target, this
    names THAT one host's specific blocking reason instead of the
    fleet-wide table below — the retry is waiting on exactly one machine,
    not choosing among many, so listing every machine as if any of them
    were a fallback would mislead.
    """
    from coord.machine_pause import paused_set  # noqa: PLC0415
    from coord.providers import (  # noqa: PLC0415
        machine_supports_provider,
        resolve_provider_name,
    )

    # #1711: resolve the provider the retry would use, so machines that
    # can't run it are named as such instead of reading as "free". A
    # resolution failure (unknown provider name in config) degrades to
    # skipping the capability lines — this is a diagnostic, not a gate.
    repo_for_capability = config.repo(failed.repo_name)
    try:
        provider_for_capability: str | None = resolve_provider_name(
            None,
            repo_for_capability.provider if repo_for_capability is not None else None,
            config.providers,
            issue_labels=issue_labels if failed.type == "work" else None,
        )
    except ValueError:
        provider_for_capability = None

    paused = paused_set(config.machines)
    now = time.time()

    running_by_machine = _running_by_machine(board)

    # #1417: the fleet-wide cap blocks every machine regardless of
    # individual headroom — computed once (before the pin/capability branch
    # below, which also needs it) so a machine that's personally under its
    # own cap can still be correctly labeled as blocked by the fleet-wide
    # budget instead of silently reading as "free".
    fleet_running = sum(len(v) for v in running_by_machine.values())
    fleet_cap = config.concurrency.max_workers
    fleet_full = fleet_running >= fleet_cap

    relevant_machines = [
        m for m in config.machines
        if m.can_work_on(failed.repo_name) and m.repo_path(failed.repo_name) is not None
    ]
    if not relevant_machines:
        return f"no machine in coordinator.yml can work on repo {failed.repo_name!r}"

    # #4056: a pin or capability-routing narrows the retry to exactly ONE
    # eligible host — mirrors `_reassign`'s own pin-first/capability-second
    # placement (same `route_work_by_capability` call) so this diagnostic
    # names THAT host's specific blocking reason, not a fleet-wide table
    # that would wrongly read as "any of these is a fallback".
    pinned_machine_name = (
        pinned_machine_fetcher(failed.repo_name, failed.issue_number)
        if pinned_machine_fetcher is not None
        else ""
    )
    target_name = pinned_machine_name
    target_label = "pinned"
    if not target_name:
        from coord.dispatch import (  # noqa: PLC0415
            backend_capability_from_title,
            route_work_by_capability,
        )

        repo_cfg_for_routing = config.repo(failed.repo_name)
        repo_requires_for_routing = (
            repo_cfg_for_routing.requires if repo_cfg_for_routing is not None else ()
        )
        capability_routing = route_work_by_capability(
            proposed_machine_name=failed.machine_name,
            repo_name=failed.repo_name,
            files_likely=failed.files_allowed,
            machines=config.machines,
            capability_rules=config.smoke_tests.capability_rules,
            repo_requires=repo_requires_for_routing,
            issue_title=failed.issue_title,
        )
        if capability_routing is not None:
            if capability_routing.unmet_capabilities:
                # `route_work_by_capability` only excludes PAUSED machines
                # before scoring — so a non-empty `unmet_capabilities` does
                # NOT mean no configured machine declares the capability;
                # it may mean the one that does is paused (that candidate
                # never reached scoring at all). Recompute the same
                # required-capability set independently so a paused but
                # otherwise-eligible host is named as paused, not folded
                # into the generic "no machine declares this" message.
                from coord.smoke import required_capabilities  # noqa: PLC0415

                required = list(
                    required_capabilities(
                        repo_requires_for_routing,
                        failed.files_allowed,
                        config.smoke_tests.capability_rules,
                    )
                )
                backend_capability = backend_capability_from_title(failed.issue_title)
                if backend_capability and backend_capability not in required:
                    required.append(backend_capability)
                fully_capable = [
                    m for m in config.machines
                    if m.can_work_on(failed.repo_name)
                    and m.repo_path(failed.repo_name) is not None
                    and all(cap in m.capabilities for cap in required)
                ]
                paused_capable = next(
                    (m for m in fully_capable if m.name in paused), None
                )
                if paused_capable is not None:
                    target_name = paused_capable.name
                    target_label = "capability-routed"
                else:
                    # Mirrors `_reassign`'s own refusal: no configured
                    # machine fully declares the capability this diff
                    # needs, so `route_work_by_capability`'s "never zero
                    # machines" fallback named one anyway (fine for a
                    # first dispatch's explicit warning, not for an
                    # unattended retry) — name the real blocker instead of
                    # a specific machine.
                    return (
                        "no machine declares the capability this issue needs "
                        f"({', '.join(capability_routing.unmet_capabilities)}) — "
                        "the retry is waiting for one, not falling back to a "
                        "host that cannot verify it"
                    )
            else:
                target_name = capability_routing.machine_name
                target_label = "capability-routed"

    if target_name:
        target = next((m for m in config.machines if m.name == target_name), None)
        waiting = "the retry is waiting for it, not falling back to another host"
        if target is None:
            return f"{target_label} machine {target_name!r} is not configured in coordinator.yml — {waiting}"
        if not target.can_work_on(failed.repo_name):
            return (
                f"{target_label} machine {target.name!r} is not configured to work "
                f"on repo {failed.repo_name!r} in coordinator.yml — {waiting}"
            )
        if target.repo_path(failed.repo_name) is None:
            return (
                f"{target_label} machine {target.name!r} has no repo_paths entry "
                f"for {failed.repo_name!r} in coordinator.yml — {waiting}"
            )
        if target.name in paused:
            return f"{target_label} machine {target.name!r} is paused — {waiting}"
        if provider_for_capability is not None and not machine_supports_provider(
            target, provider_for_capability, config.providers,
        ):
            return (
                f"{target_label} machine {target.name!r} cannot run provider "
                f"{provider_for_capability!r} (no matching capability in "
                f"coordinator.yml machines[].capabilities) — {waiting}"
            )
        target_running = running_by_machine.get(target.name, [])
        target_cap = _machine_capacity(target, config)
        if len(target_running) >= target_cap:
            return (
                f"{target_label} machine {target.name!r} is at capacity "
                f"({len(target_running)}/{target_cap} running) — {waiting}"
            )
        if fleet_full:
            # #1417: this machine has its own headroom, but the fleet-wide
            # budget is exhausted — that is a real, reportable reason
            # `_reassign` would have refused, not a loose end that should
            # fall through to "looks free".
            return (
                f"fleet at capacity ({fleet_running}/{fleet_cap} running "
                f"fleet-wide) — {waiting}"
            )
        return (
            f"{target_label} machine {target.name!r} looks free — "
            "_reassign must have refused for a different reason (a TOS-"
            "gate refusal, a dispatch-liveness refusal, or a dispatch POST "
            "failure); re-run `coord retry` to try again"
        )

    lines: list[str] = []
    has_free_candidate = False
    for m in relevant_machines:
        if m.name in paused:
            lines.append(f"  {m.name}: paused")
            continue
        if provider_for_capability is not None and not machine_supports_provider(
            m, provider_for_capability, config.providers,
        ):
            # #1711: mirrors `_reassign`'s capability filter — this machine
            # never declared it can run the resolved provider, so it was
            # excluded regardless of load.
            lines.append(
                f"  {m.name}: cannot run provider {provider_for_capability!r} "
                "(no matching capability in coordinator.yml "
                "machines[].capabilities)"
            )
            continue
        running = running_by_machine.get(m.name, [])
        cap = _machine_capacity(m, config)
        own_full = len(running) >= cap
        if own_full or fleet_full:
            if running:
                parts = []
                for a in running:
                    age_h = (now - a.dispatched_at) / 3600 if a.dispatched_at else None
                    age_str = f"{age_h:.1f}h" if age_h is not None else "?h"
                    parts.append(
                        f"{a.repo_name}#{a.issue_number} type={a.type} age={age_str}"
                    )
                load_desc = f"{len(running)}/{cap} running: {'; '.join(parts)}"
            else:
                load_desc = f"0/{cap} running"
            if own_full:
                reason = f"busy — at capacity ({load_desc})"
            else:
                # This machine has its own headroom, but the fleet-wide
                # budget (concurrency.max_workers) is exhausted — name the
                # actual binding constraint rather than implying the
                # machine itself is the problem.
                reason = (
                    f"fleet at capacity ({fleet_running}/{fleet_cap} running "
                    f"fleet-wide; this machine {load_desc})"
                )
            lines.append(f"  {m.name}: {reason}")
            continue
        if m.name == failed.machine_name:
            # `_reassign`'s fallback pass drops only the "different machine"
            # constraint — it still honors capacity/paused — so a
            # under-capacity machine that just failed IS a real fallback
            # candidate (#1396 review finding 1). Categorize it as such; the
            # "(fallback-only)" label stays in `lines` for readers of the
            # capacity/paused branch below, but this path never reaches that
            # branch once a candidate is found.
            lines.append(f"  {m.name}: same machine that just failed (fallback-only)")
            has_free_candidate = True
            continue
        has_free_candidate = True

    if has_free_candidate:
        # A machine WAS free per this filter — _reassign must have failed for
        # a different reason: a TOS-gate refusal or a dispatch POST error.
        # Re-run the same config-only gate check (no network call) so the
        # message states the *actual* reason instead of a guess that may be
        # a dead end (#1396 review finding 2 — "check daemon logs" pointed
        # nowhere, since neither failure path logs anything today).
        from coord.providers import guard_unattended_dispatch  # noqa: PLC0415

        repo_for_provider = config.repo(failed.repo_name)
        try:
            guard_unattended_dispatch(
                spec_provider=None,
                repo_provider=(
                    repo_for_provider.provider
                    if repo_for_provider is not None
                    else None
                ),
                providers_cfg=config.providers,
                models_cfg=config.models,
                where="describe_no_candidate_machines (diagnostic re-check)",
            )
        except ValueError as exc:
            return (
                "a candidate machine was available, but the retry was "
                f"refused by the provider TOS gate: {exc}"
            )
        return (
            "a candidate machine was available but the retry dispatch "
            "request failed (network error or the agent was unreachable) "
            "— re-run `coord retry` to try again"
        )

    return "no available machine to retry on:\n" + "\n".join(lines)


def _escalate_spend_ceiling_best_effort(assignment: Assignment, entry: dict) -> None:
    """#2131: surface a spend-ceiling kill where a human will actually see it.

    A ceiling kill is the one terminal state that must NOT be quietly retried
    — the whole point is that the money is gone and somebody should decide
    whether to spend more. So it goes onto the **drive-escalation** board
    (``coord escalate list`` / the TUI), the same channel a merge entry's
    ``HUMAN_REQUIRED`` surfaces through, alongside the GitHub failure comment
    ``coord notify`` already posts from the stamped ``failure_reason``.

    ``proposed_command`` deliberately names the acknowledged retry rather than
    a bare ``coord retry``: the operator's next step is a decision ("is this
    worth another $8?"), and the command should say so.

    Best-effort and silent — an escalation write must never break a real
    status transition. The record is keyed by (repo, issue) and *replaces*
    any prior one, so a repeat can't flood the channel.
    """
    from coord.spend_ceiling import is_spend_ceiling_reason  # noqa: PLC0415

    reason = entry.get("spend_ceiling_reason")
    if not is_spend_ceiling_reason(reason):
        return
    repo_name = getattr(assignment, "repo_name", None)
    issue_number = getattr(assignment, "issue_number", None)
    if not repo_name or not issue_number:
        return
    assignment_id = getattr(assignment, "assignment_id", None)
    try:
        from coord.state import record_drive_escalation  # noqa: PLC0415

        record_drive_escalation(
            repo_name,
            int(issue_number),
            stage=str(getattr(assignment, "type", "work") or "work"),
            reason=(
                f"per-leg spend ceiling breached and the worker was killed: "
                f"{reason}. Nothing will re-dispatch this automatically — "
                f"decide whether the work is worth more spend before retrying."
            ),
            gate_readings=f"spend_ceiling=breached | exit_code={entry.get('exit_code')}",
            proposed_command=(
                f"coord retry {assignment_id} --acknowledge-cost"
                if assignment_id
                else "coord retry <assignment-id> --acknowledge-cost"
            ),
            assignment_id=assignment_id,
        )
    except Exception:  # noqa: BLE001 — never let escalation break a transition
        pass


def _record_usage_limit_reason(assignment_id: str | None, entry: dict) -> None:
    """#1461/#1584/#1797: stamp a usage-limit-kill, terminal-API-error, or
    auth-shaped-push-failure diagnostic (whichever the agent flagged on
    *entry*) onto *assignment_id*'s persisted ``failure_reason``.

    Used by :func:`reconcile`'s (``coord resume``) FAILED/ADVISORY branches.
    ``reconcile_completed_assignments`` — the daemon's own passive tick and
    the primary production path — does the equivalent inline via
    ``update_state_fn`` (a raw local write is safe there: that function is
    daemon-tick-only, never thin-client-reachable). ``reconcile()`` is
    different — it is called from ``coord resume``, which IS reachable from a
    thin client (same #906 audit gap `get_issue_test_mode` was fixed for) —
    so this goes through :func:`coord.state.set_assignment_failure_reason`,
    which is already daemon-aware (routes to ``POST
    /assignment-failure-reason`` when a board service is configured), rather
    than a raw ``get_connection()`` write that would silently land on a thin
    client's empty local DB instead.

    ``usage_limit_reason`` is tried first, then ``api_error_reason`` (#1584 —
    a terminal `is_error: true` result event, e.g. "529 Overloaded"; see
    `coord.agent.AgentAssignment.api_error_reason`), then
    ``push_failure_reason`` (#1797 — an auth-shaped rejection from the
    reap-time safety-net push; see `coord.agent._is_auth_push_failure`). The
    three never coexist on the same entry — a usage-limit kill is detected
    from a truncated log with no terminal `result` event, an API error is
    read OFF that terminal `result` event, and a push failure only ever
    surfaces on an otherwise-clean `exit_code == 0` reap that neither of the
    other two preempted (see the `elif` chain in `AgentServer._reap`) — so
    trying them in order never picks the wrong reason.

    This also normalises the row's status to ``'failed'`` (that helper's own
    behaviour) even when the agent's reap landed on ADVISORY — a usage-limit
    kill is, per #1461, the ONE terminal state known safe to re-dispatch
    unchanged, which is what `coord/drive.py`'s FAILED bucket already means;
    ADVISORY otherwise implies "needs a human look", which a kill does not.
    (An `api_error_reason` or `push_failure_reason` entry is never ADVISORY —
    `AgentServer._reap` always lands both directly on FAILED — so this
    normalisation is a no-op for those cases, not a behaviour change.)

    Best-effort: never raises — a diagnostic write must not break a real
    status transition.
    """
    reason = (
        entry.get("usage_limit_reason")
        or entry.get("api_error_reason")
        or entry.get("push_failure_reason")
        # #2131: the per-leg spend ceiling killed this leg. Same column, same
        # mutual exclusivity as the three above (see the identical chain in
        # `reconcile_completed_assignments`).
        or entry.get("spend_ceiling_reason")
        # #2316: a truncated (output-token-ceiling) 0-commit run. Same
        # column, same mutual exclusivity — see the identical chain in
        # `reconcile_completed_assignments`.
        or entry.get("truncation_reason")
        # #2638: a wall-clock runtime-ceiling or host-sleep kill. Same
        # column, same mutual exclusivity — see the identical chain in
        # `reconcile_completed_assignments`.
        or entry.get("runtime_ceiling_reason")
        or entry.get("host_sleep_reason")
        # #4018: `AgentAssignment.error` — a pre-spawn failure (worktree
        # setup, a `pull_repos` pull) that never reaches `_reap` at all, so
        # none of the reasons above are ever set on it. Same fallback-last
        # placement as the identical chain in
        # `reconcile_completed_assignments`.
        or entry.get("error")
    )
    if not reason or not assignment_id:
        return
    try:
        from coord.state import set_assignment_failure_reason  # noqa: PLC0415

        set_assignment_failure_reason(assignment_id, reason)
    except Exception:  # noqa: BLE001
        pass


def reconcile(board: Board, config: Config) -> list[str]:
    """Poll agent servers and update board assignments that have finished.

    Returns assignment_ids whose status changed or were backfilled.
    """
    machines_by_name = {m.name: m for m in config.machines}

    # Collect all machines we need to query: those with active assignments
    # OR completed assignments missing branch info.
    machines_to_query: set[str] = set()
    for a in board.active:
        machines_to_query.add(a.machine_name)
    for a in board.completed:
        if a.branch is None and a.assignment_id is not None:
            machines_to_query.add(a.machine_name)

    # Query each machine once and cache the result.
    agent_completed: dict[str, dict] = {}
    reachable_machines: set[str] = set()
    for machine_name in machines_to_query:
        machine = machines_by_name.get(machine_name)
        if machine is None:
            continue
        status = _query_agent(machine.host)
        if status is None:
            continue
        reachable_machines.add(machine_name)
        for e in status.get("completed", []):
            agent_completed[e["id"]] = e

    changed: list[str] = []
    newly_failed: list = []  # assignments that just transitioned to failed

    # Sweep for dead interactive (--interactive / claude-pty) sessions before
    # processing agent-based assignments.  A killed tmux session leaves a
    # stale "running" board row + orphaned worktree that blocks relaunch.
    # Reaping here ensures ``coord resume`` / ``coord notify`` clean up
    # without requiring the user to first run ``coord reattach``.
    from coord.interactive import (  # noqa: PLC0415
        reap_stale_interactive_sessions,
        reap_stale_remote_interactive_sessions,
    )

    reaped = reap_stale_interactive_sessions(board, config)
    changed.extend(reaped)

    # #588: probe remote claude-pty sessions older than the configured timeout
    # threshold.  The local reaper above skips these; this sweep SSHes to the
    # remote host and finalizes sessions whose tmux has exited.
    remote_reaped = reap_stale_remote_interactive_sessions(board, config)
    changed.extend(remote_reaped)

    # Pass 1: transition active assignments that have finished.
    for a in board.active[:]:
        if a.assignment_id is None:
            continue

        # Track unreachable agents for stale detection
        if a.machine_name in machines_to_query and a.machine_name not in reachable_machines:
            a.unreachable_count = getattr(a, "unreachable_count", 0) + 1
            stale_threshold = getattr(config.concurrency, "stale_threshold", 3)
            if a.unreachable_count >= stale_threshold:
                board.mark_failed_by_id(a.assignment_id)
                newly_failed.append(a)
                changed.append(a.assignment_id)
            continue
        elif a.machine_name in reachable_machines:
            a.unreachable_count = 0

        entry = agent_completed.get(a.assignment_id)
        if entry is None:
            continue
        branch = entry.get("branch")
        # #1534: read the status through the `done`-refusal helper so a
        # usage-limit kill the agent mislabelled `done` lands in the `failed`
        # branch below (which stamps `failure_reason` via
        # `_record_usage_limit_reason`) instead of being recorded as a clean,
        # unmarked completion that auto-dispatches a review.
        agent_status = effective_agent_status(entry)
        if agent_status == "done":
            done = board.mark_done_by_id(
                a.assignment_id,
                finished_at=entry.get("finished_at"),
                branch=branch,
            )
            if done is not None:
                if done.type in WORK_LIKE_TYPES:
                    # Always mark work(-like) completions as pending review so
                    # the dispatch loop below (and future reconcile passes)
                    # can pick them up reliably. #930: "mock-author" is
                    # work-like too — see WORK_LIKE_TYPES. (#1426: Test-stage
                    # dispatch no longer needs its own "just transitioned"
                    # list — dispatch_pending_smoke scans the full completed
                    # backlog, the same shape as dispatch_pending_reviews.)
                    done.review_state = "pending"
                elif done.type == "review":
                    # #1566: `mark_done_by_id` just stamped `done.status =
                    # "done"` — correct it to "finalizing". The review
                    # AGENT finished, but the verdict is parsed + persisted
                    # by `coord notify` (a separate, slower step — see the
                    # matching comment in `reconcile_completed_assignments`
                    # above), so calling this row "done" before that lands
                    # would show a finished review with no verdict, which is
                    # indistinguishable from a dropped one. `orig.review_state`
                    # below is intentionally left "done" immediately (that
                    # field means "the review PROCESS is over", not "verdict
                    # known" — see #1584 — and `drive_state.TERMINAL_STATUSES`
                    # not listing "finalizing" is what keeps `coord drive`
                    # from misreading this row as a dead end in the meantime).
                    done.status = "finalizing"
                    # A review finished — update the original work assignment.
                    orig_id = done.review_of_assignment_id
                    if orig_id:
                        orig = board.find_by_id(orig_id)
                        if orig is not None:
                            orig.review_state = "done"
                elif done.type == "conflict-fix":
                    # #241: re-enqueue the parent merge entry for retry —
                    # UNLESS #2565's semantic-marker check (run inside
                    # `_on_conflict_fix_done` regardless of `succeeded`)
                    # finds the worker actually gave up. Pass `agent_entry`/
                    # `board`/`config` (mirroring the advisory/failed call
                    # sites below) so that check can run; a clean exit alone
                    # is not proof of a real resolution.
                    _on_conflict_fix_done(
                        done, succeeded=True,
                        agent_entry=entry, board=board, config=config,
                    )
        elif agent_status == "advisory":
            # #448: worker exited cleanly but pushed 0 commits. Move to
            # completed with status "advisory" — NOT "failed" — so that
            # auto_reassign does not loop on it. Review is also skipped
            # because there is no code to review on the branch.
            done = board.mark_done_by_id(
                a.assignment_id,
                finished_at=entry.get("finished_at"),
                branch=branch,
            )
            if done is not None:
                # mark_done_by_id sets status="done"; correct it to "advisory".
                done.status = "advisory"
                if done.type in WORK_LIKE_TYPES:
                    # No code pushed → nothing to review. Set review_state to
                    # "advisory" so the review-dispatch loop skips this entry.
                    done.review_state = "advisory"
                elif done.type == "review":
                    # Defensive (should not occur after Bug 2 fix): review
                    # workers that somehow hit advisory still advance the
                    # original work assignment's review_state.
                    orig_id = done.review_of_assignment_id
                    if orig_id:
                        orig = board.find_by_id(orig_id)
                        if orig is not None:
                            orig.review_state = "done"
                elif done.type == "conflict-fix":
                    # A conflict-fix with 0 commits didn't resolve anything.
                    _on_conflict_fix_done(
                        done, succeeded=False,
                        agent_entry=entry, board=board, config=config,
                    )
                _record_usage_limit_reason(a.assignment_id, entry)
            # NOTE: do NOT add to newly_failed — prevents auto_reassign loop.
        elif agent_status == "refused_policy":
            # #2234: worker exited cleanly, pushed 0 commits, and its own
            # final message cited a standing repo-rule prohibition — the
            # #2195 shape. Mirrors the "advisory" branch immediately above
            # (move to completed, skip review — there is no code to review),
            # EXCEPT the status is preserved distinctly rather than folded
            # into "advisory": the whole point is that this reads as a
            # routing decision ("needs the coordinator"), not as "the worker
            # got stuck or found nothing to do".
            done = board.mark_done_by_id(
                a.assignment_id,
                finished_at=entry.get("finished_at"),
                branch=branch,
            )
            if done is not None:
                # mark_done_by_id sets status="done"; correct it.
                done.status = "refused_policy"
                if done.type in WORK_LIKE_TYPES:
                    # No code pushed → nothing to review.
                    done.review_state = "advisory"
                _record_usage_limit_reason(a.assignment_id, entry)
            # NOTE: do NOT add to newly_failed — a policy refusal is never a
            # candidate for auto_reassign; retrying it reproduces the
            # identical, correct refusal every time.
        elif agent_status == "refused_premise":
            # #3164: worker exited cleanly, pushed 0 commits, and its own
            # final message reported an investigated, refuted issue premise
            # — no repo rule involved. Mirrors the "refused_policy" branch
            # immediately above exactly (move to completed, skip review,
            # never a candidate for auto_reassign) — the two differ only in
            # the OPERATOR remedy (`coord/drive.py` / `coord/drive_queue.py`
            # print a re-scope/close-and-audit-dependents note here instead
            # of a title-retarget one), never in this control flow.
            done = board.mark_done_by_id(
                a.assignment_id,
                finished_at=entry.get("finished_at"),
                branch=branch,
            )
            if done is not None:
                # mark_done_by_id sets status="done"; correct it.
                done.status = "refused_premise"
                if done.type in WORK_LIKE_TYPES:
                    # No code pushed → nothing to review.
                    done.review_state = "advisory"
                _record_usage_limit_reason(a.assignment_id, entry)
            # NOTE: do NOT add to newly_failed — a premise refusal is never a
            # candidate for auto_reassign; retrying it reproduces the
            # identical, correct refusal every time.
        elif agent_status == "needs_decomposition":
            # #3931: worker exited cleanly, pushed 0 commits, and its own
            # final message (or `WORK_OUTCOME: needs-decomposition` marker)
            # concluded the issue needs epic decomposition — the #3922 shape.
            # Mirrors the "refused_premise" branch immediately above exactly
            # (move to completed, skip review, never a candidate for
            # auto_reassign): a relaunch cannot produce a different split,
            # only a second opinion on the one this leg already proposed.
            done = board.mark_done_by_id(
                a.assignment_id,
                finished_at=entry.get("finished_at"),
                branch=branch,
            )
            if done is not None:
                # mark_done_by_id sets status="done"; correct it.
                done.status = "needs_decomposition"
                if done.type in WORK_LIKE_TYPES:
                    # No code pushed → nothing to review.
                    done.review_state = "advisory"
                _record_usage_limit_reason(a.assignment_id, entry)
            # NOTE: do NOT add to newly_failed — a relaunch would only
            # re-propose the same split this leg already found.
        else:
            # Defensive: don't downgrade a DB-done assignment to failed when
            # the agent reports cancelled (e.g. after POST /cancel cleanup
            # of a hung reap). The work succeeded; cancellation here is
            # bookkeeping noise.
            if (agent_status == "cancelled"
                    and (a.status or "").lower() == "done"):
                continue
            failed = board.mark_failed_by_id(
                a.assignment_id,
                finished_at=entry.get("finished_at"),
            )
            if failed is not None:
                newly_failed.append(failed)
                if failed.type == "conflict-fix":
                    # #241: the auto-fix didn't work — escalate.  #1291: a
                    # SEMANTIC give-up buys one stronger attempt first.
                    _on_conflict_fix_done(
                        failed, succeeded=False,
                        agent_entry=entry, board=board, config=config,
                    )
                elif failed.type == "review":
                    # #1584: a review worker that died (transient API error,
                    # network drop, ...) before producing a verdict is now
                    # correctly recorded FAILED (not the pre-#1584 silent
                    # `done`) — but without this, the ORIGINAL work row's
                    # `review_state` is left at "dispatched" forever, exactly
                    # like the `done` (above) and `advisory` branches this
                    # mirrors would leave it if THEY skipped this update.
                    # "done" (not "failed") to match the existing
                    # `coord._board_mapping.infer_review_state` convention,
                    # which already treats a review row's `status in ("done",
                    # "failed")` identically when inferring this same field —
                    # the review PROCESS is over either way; `review_verdict`
                    # (left empty here) is what actually distinguishes "no
                    # verdict" from an approval, and `coord/drive.py`'s
                    # `_decide_review` reads `review_status`/`review_verdict`
                    # directly rather than this field for that distinction.
                    orig_id = failed.review_of_assignment_id
                    if orig_id:
                        orig = board.find_by_id(orig_id)
                        if orig is not None:
                            orig.review_state = "done"
                _record_usage_limit_reason(a.assignment_id, entry)
                # #2131: same escalation as the daemon's passive tick — this
                # is `coord resume`'s path into the identical transition.
                _escalate_spend_ceiling_best_effort(a, entry)
        changed.append(a.assignment_id)

    # Open PRs for completed work-like assignments still missing one (#2844).
    # Runs BEFORE smoke/review dispatch below so the pull_request CI run
    # starts overlapping the smoke leg instead of waiting for review dispatch
    # to open the PR itself once smoke finishes. Idempotent — see
    # dispatch_pending_pr_opens's docstring.
    from coord.review import dispatch_pending_pr_opens

    for opened in dispatch_pending_pr_opens(board, config):
        if opened.assignment_id is not None:
            changed.append(opened.assignment_id)

    # Dispatch pending reviews for all completed work assignments.
    # We iterate board.completed (not just newly-done) so that a failed
    # dispatch on a previous reconcile pass is retried here automatically.
    #
    # #465: review fires immediately on work completion — no manual smoke
    # prerequisite (the interactive smoke gate now lives on merge).
    # dispatch_pending_reviews() bounds this with a per-pass cap + surge gate
    # (flood guard, incident 2026-06-08) and applies the #459 active-fix
    # dedupe, so a backlog unmasking can't flood metered reviews.
    from coord.review import dispatch_pending_reviews, dispatch_scoped_reviews_for_queue

    for review in dispatch_pending_reviews(board, config):
        if review.assignment_id is not None:
            changed.append(review.assignment_id)

    # #1476: a conflict-fix rebase can void an already-approved review by
    # changing content (patch-id mismatch) without any other new commit —
    # dispatch a re-review SCOPED to just the resolution delta instead of
    # leaving the merge entry blocked until a human notices and forces a
    # full re-review. Independent of dispatch_pending_reviews above (that
    # one looks at completed WORK rows; this one looks at PENDING merge
    # queue entries whose approval a rebase just voided).
    for review in dispatch_scoped_reviews_for_queue(board, config):
        if review.assignment_id is not None:
            changed.append(review.assignment_id)

    # Auto-queue smoke tests for any completed work-like assignment still
    # missing a test verdict. Independent of review dispatch — both can fire
    # for the same completion.
    #
    # #1426: routed through `dispatch_pending_smoke`, the single choke point
    # `reconcile()` and `coord notify` both call (mirroring
    # `dispatch_pending_reviews` for the Review stage) — it scans the FULL
    # completed backlog, not just this pass's `newly_done_work`, so a row
    # that was missed on an earlier pass (e.g. no capable machine existed
    # yet) is retried here automatically instead of staying stuck forever.
    # `dispatch_pending_smoke` itself enforces `smoke_tests.auto_queue`, the
    # #685 per-issue test-mode gate (test-mode:smoke skips auto-dispatch —
    # the TUI offers the interactive smoke agent instead), and the
    # has_active_followup dedupe.
    #
    # #3309: passes the real `github_ops` as *gh_ops* so a #1479-stale
    # passed/failed/skipped verdict (a rebase moved the base or branch out
    # from under it) is re-dispatched instead of skipped forever — without
    # it, the staleness check inside `dispatch_pending_smoke` fails open.
    #
    # #3375: also passes a real *issue_liveness_fetcher* so `coord resume`
    # gets the same "issue closed / branch already merged" precondition
    # #3376 wired into every other dispatch chokepoint — the Test stage
    # bypasses `coord.dispatch.dispatch()` entirely (a direct `httpx` POST
    # to `/assign`), so it was the one path #3376 didn't reach.
    from coord import github_ops  # noqa: PLC0415
    from coord.dispatch_liveness import github_issue_liveness_fetcher  # noqa: PLC0415
    from coord.smoke import dispatch_pending_smoke

    for smoke in dispatch_pending_smoke(
        board,
        config,
        gh_ops=github_ops,
        issue_liveness_fetcher=github_issue_liveness_fetcher(config),
    ):
        if smoke.assignment_id is not None:
            changed.append(smoke.assignment_id)

    # Auto-reassign failed work assignments to a different machine.
    if newly_failed and getattr(config.concurrency, "auto_reassign", False):
        # #1590: one decision point for "was this the weather or the work".
        from coord.failure_class import classify_failure  # noqa: PLC0415

        for failed_a in newly_failed:
            if getattr(failed_a, "type", "work") != "work":
                continue
            # #1461 review finding 1: a usage-limit kill is an account-wide
            # exhausted budget, not a per-machine defect — re-dispatching it
            # onto a *different* machine still burns the same subscription
            # limit and is guaranteed to die the same way until the reset.
            # Check the just-seen agent entry (this pass; `_record_usage_
            # limit_reason` below only writes through to the DB / board
            # service, it does not mutate this in-memory `failed_a`) AND the
            # already-persisted `failure_reason` (a prior pass already
            # stamped it, e.g. after a race with `reconcile_completed_
            # assignments`'s own tick).
            #
            # #1590 deliberately does NOT widen this skip to every
            # `environmental` class: an API 5xx/network failure genuinely can
            # be machine-local (one agent host's DNS, one flaky link), so
            # moving it to another machine is a reasonable first move and the
            # bounded `auto_reassign` retry still terminates. Only the
            # usage limit is provably account-wide, and only it is skipped.
            entry = agent_completed.get(failed_a.assignment_id)
            classification = classify_failure(
                usage_limit_reason=(entry or {}).get("usage_limit_reason"),
                failure_reason=getattr(failed_a, "failure_reason", None),
            )
            if classification.is_usage_limit:
                continue
            # #2131: a spend-ceiling kill must NEVER auto-reassign. The leg
            # was killed precisely because it was burning money, and nothing
            # about moving it to another machine makes it cheaper — an
            # auto-retry here re-spends the whole ceiling, unattended, which
            # is the exact failure this issue exists to prevent. It requires
            # a human decision (`coord retry --acknowledge-cost`), and the
            # escalation record written above is how they hear about it.
            # Checked against both the just-seen agent entry (this pass) and
            # the already-persisted `failure_reason` (a prior pass stamped
            # it), mirroring the usage-limit skip above.
            from coord.spend_ceiling import is_spend_ceiling_reason  # noqa: PLC0415

            if is_spend_ceiling_reason(
                (entry or {}).get("spend_ceiling_reason")
            ) or is_spend_ceiling_reason(
                getattr(failed_a, "failure_reason", None)
            ):
                continue
            # #2323: thread the issue's cached labels through so
            # auto-reassign resolves `providers.labels` the same way a
            # first dispatch (and `coord retry`) does — best-effort local
            # cache read (never a GitHub call from this passive tick); an
            # uncached issue falls back to label-blind resolution, same as
            # passing `None`.
            from coord.state import get_cached_issue_labels  # noqa: PLC0415

            cached_labels = get_cached_issue_labels(
                failed_a.repo_name, failed_a.issue_number,
            )
            try:
                # #3371: wire the STRUCTURAL CREDENTIAL-HEALTH FILTER to a
                # real live probe — `reconcile()` is the production
                # auto-reassign path (daemon tick loop / `coord reconcile`
                # / `coord notify`), not a test, so a dead-credential host
                # must actually be excluded, not just excludable.
                from coord.network import claude_credential_reachable  # noqa: PLC0415

                # #3376: wire the other two DISPATCH-LIVENESS predicates —
                # #3367's own incident was this exact auto-reassign path
                # burning a retry budget on a dispatch that could never
                # matter. `_issue_liveness_from_cache` reads only local,
                # already-fetched state (the local `issues` cache table,
                # this same in-memory `board`) — no GitHub call from this
                # passive tick, matching `cached_labels` just above.
                #
                # #4017: also wire a real *branch_exists_fetcher* — a leg
                # that died before its first push recorded a branch that
                # was never pushed, and every auto-retry of it would
                # otherwise carry a `target_branch` `_setup_worktree`
                # (#3857) permanently refuses, wedging the issue forever.
                from coord import github_ops  # noqa: PLC0415

                reassigned = _reassign(
                    failed_a, board, config, issue_labels=cached_labels,
                    credential_fetcher=claude_credential_reachable,
                    issue_liveness_fetcher=lambda repo, num, branch=None: (
                        _issue_liveness_from_cache(board, repo, num, branch)
                    ),
                    branch_exists_fetcher=github_ops.branch_exists_on_remote,
                    # #4056: the passive tick must honor the SAME placement
                    # a manual `coord retry` does — the drive-queue row's
                    # pin, else capability routing — rather than falling
                    # back to whatever machine merely had spare capacity.
                    pinned_machine_fetcher=drive_queue_pinned_machine,
                )
            except RetryProviderMismatch:
                # Refuse rather than substitute (#2323) — leave the failed
                # assignment for human attention (`coord retry`) instead of
                # silently auto-moving it to a different provider.
                continue
            if reassigned is not None and reassigned.assignment_id is not None:
                changed.append(reassigned.assignment_id)

    # Pass 2: backfill branch on completed assignments that are missing it.
    for a in board.completed:
        if a.branch is not None or a.assignment_id is None:
            continue
        entry = agent_completed.get(a.assignment_id)
        if entry is None:
            continue
        branch = entry.get("branch")
        if branch:
            a.branch = branch
            changed.append(a.assignment_id)

    return changed


def _post_human_required_comment_raw(
    entry: QueuedMerge,
    fix_assignment_id: str,
    machine_name: str,
    *,
    semantic_escalation_note: str | None = None,
    closing_note: str | None = None,
    headline: str | None = None,
    exit_description: str | None = None,
) -> None:
    """Notify the user on GitHub that a conflict-fix worker gave up.

    *semantic_escalation_note* (#2566): when the conflict-fix worker judged
    the conflict SEMANTIC but ``pipeline.escalate_semantic_conflicts`` is
    off, callers pass a short explanation so the comment says *why* there
    was no tier-2 attempt instead of reading as though escalation ran and
    failed.

    *closing_note* (#3462): the default closing sentence below tells the
    operator to rebase and re-run ``coord merge`` — correct for an actual
    conflict, but flatly wrong (self-contradicting, in fact) for the
    already-upstream verdict, where there is nothing to rebase or merge.
    Callers whose verdict doesn't call for "manual resolution" in that
    sense pass their own closing sentence instead of the default.

    *headline*/*exit_description*: the defaults below (and their framing —
    "could not auto-resolve", "exited non-zero") assume the worker actually
    attempted a rebase and failed at it. That is false for a leg that
    exited clean but never moved the branch (a missing or rejected push) —
    callers describing THAT verdict pass both, so the comment an operator
    reads first says what actually happened instead of asserting a failed
    rebase attempt that never happened.
    """
    from coord import github_ops  # noqa: PLC0415

    default_closing_note = (
        "Manual resolution required: rebase the branch locally and "
        "`git push --force-with-lease`, then re-run `coord merge`. The "
        "coordinator will not re-dispatch a conflict-fix for this entry "
        "in the current session."
    )
    default_exit_description = (
        f"attempted to rebase `{entry.branch}` onto `{entry.target_branch}` "
        "and exited non-zero"
    )
    body = (
        f"## {headline or 'Conflict-fix worker could not auto-resolve'}\n\n"
        f"Worker `{fix_assignment_id}` on `{machine_name}` "
        f"{exit_description or default_exit_description}. The merge queue "
        "entry is now `HUMAN_REQUIRED`.\n\n"
        f"**Last error:** `{entry.error or 'unknown'}`\n\n"
        + (f"{semantic_escalation_note}\n\n" if semantic_escalation_note else "")
        + (closing_note if closing_note is not None else default_closing_note)
    )
    try:
        github_ops.post_issue_comment(entry.repo_github, entry.issue_number, body)
    except Exception as exc:  # noqa: BLE001 — best-effort notification
        import logging  # noqa: PLC0415
        logging.warning(
            "could not post HUMAN_REQUIRED comment on %s#%d: %s",
            entry.repo_github, entry.issue_number, exc,
        )


def _post_semantic_escalation_comment(
    entry: QueuedMerge,
    *,
    model: str,
    escalated_assignment_id: str,
    machine_name: str,
) -> None:
    """#1291: tell the operator a SEMANTIC merge is being attempted.

    A semantic auto-resolution is higher-trust than a mechanical rebase, so
    it is announced up front — the point is that the human reviews the diff
    rather than discovering it after the merge.
    """
    from coord import github_ops  # noqa: PLC0415

    body = (
        "## Semantic conflict — escalated for one stronger attempt\n\n"
        f"The conflict-fix worker judged the conflict on `{entry.branch}` → "
        f"`{entry.target_branch}` **semantic** and stopped rather than "
        f"guess.  The coordinator has dispatched ONE escalated attempt with "
        f"model `{model}` (assignment `{escalated_assignment_id}` on "
        f"`{machine_name}`).\n\n"
        f"**Last error:** `{entry.error or 'unknown'}`\n\n"
        "⚠️ **Review this diff before it merges.** A semantic resolution "
        "reconciles two different intents — it is a judgement call, not a "
        "mechanical rebase.  Every gate still applies (tests, CI, "
        "`verify-merge`, review); nothing is force-merged.  If this attempt "
        "fails, the merge entry goes to `HUMAN_REQUIRED` — there is no "
        "second escalation."
    )
    try:
        github_ops.post_issue_comment(entry.repo_github, entry.issue_number, body)
    except Exception as exc:  # noqa: BLE001 — best-effort notification
        import logging  # noqa: PLC0415
        logging.warning(
            "could not post semantic-escalation comment on %s#%d: %s",
            entry.repo_github, entry.issue_number, exc,
        )


def _try_semantic_escalation(
    entry: QueuedMerge,
    *,
    board: Board | None,
    config: Config | None,
    machine_name: str,
    stuck_summary: str | None,
) -> "Assignment | None":
    """Dispatch the one escalated (semantic) conflict-fix attempt, if allowed.

    Returns the escalated assignment, or ``None`` when the feature is off,
    the plumbing isn't available, this entry already had its one escalation,
    or dispatch failed — in every ``None`` case the caller falls through to
    today's HUMAN_REQUIRED behaviour.

    The "is the feature off" question is delegated to
    :func:`coord.conflict_fix.semantic_escalation_disabled` rather than
    re-derived here, so this function and the HUMAN_REQUIRED message built
    in :func:`on_conflict_fix_done` can never disagree about *why* no
    escalation was attempted (#2566 review).
    """
    if board is None or config is None:
        return None

    from coord.conflict_fix import (  # noqa: PLC0415
        dispatch_conflict_fix,
        semantic_escalation_disabled,
    )
    from coord.network import fetch_status  # noqa: PLC0415

    if semantic_escalation_disabled(config):
        return None

    pipeline = getattr(config, "pipeline", None)
    model = getattr(pipeline, "semantic_conflict_model", None) or "fable"
    try:
        return dispatch_conflict_fix(
            entry,
            board,
            config,
            prefer_machine=machine_name or None,
            semantic=True,
            model=model,
            stuck_summary=stuck_summary,
            # #3353 review: this was the one remaining `dispatch_conflict_fix`
            # call site with no liveness check — a dead machine with zero
            # active assignments would still be picked first here too, the
            # same pre-#3353 bug via a fourth call site. Low real-world
            # impact only because `pipeline.escalate_semantic_conflicts`
            # defaults off; wired now so turning it on doesn't reopen the
            # bug this issue exists to close.
            status_fetcher=fetch_status,
        )
    except Exception as exc:  # noqa: BLE001 — never break reconcile on this
        import logging  # noqa: PLC0415
        logging.warning("semantic escalation dispatch failed: %s", exc)
        return None


def _try_ordinary_escalation_after_stale_mismatch(
    entry: mq.QueuedMerge,
    *,
    board: Board | None,
    config: Config | None,
    machine_name: str,
    stuck_summary: str | None,
) -> "Assignment | None":
    """Dispatch the ordinary conflict-fix path after a stale-rebase
    worker's ``stale-rebase-mismatch`` refusal (#3444). Only called when
    the verdict is ``stale-rebase-mismatch``, NOT ``already-upstream``
    (#3462) — the caller (:func:`on_conflict_fix_done`) filters that case
    out before reaching here, since an already-upstream branch has nothing
    to escalate a conflict-fix attempt against.

    A ``stale-rebase-mismatch`` verdict means the ``checks_stale`` premise
    that triggered the stale-rebase dispatch was wrong — the rebase was not
    content-preserving, which may (not necessarily) mean a genuine
    overlapping edit against the moved base. This MAY be an ORDINARY
    conflict, so it deserves the ordinary #241 conflict-fix worker's
    mechanical/additive attempt (and its own
    ``SEMANTIC_STUCK_MARKER`` → escalation-or-HUMAN_REQUIRED handling on a
    second failure) before anything goes to a human — not an immediate
    HUMAN_REQUIRED, which is what happened before this fix.

    Returns the dispatched Assignment, or ``None`` when the plumbing isn't
    available or dispatch declined for any of the ordinary reasons (no
    capable machine, already active, retry cap already consumed by a prior
    *ordinary* attempt, …) — every ``None`` case falls through to the
    caller's pre-#3444 HUMAN_REQUIRED behaviour.

    Deliberately does NOT gate on a config flag the way
    :func:`_try_semantic_escalation` gates on
    ``pipeline.escalate_semantic_conflicts`` — unlike a semantic escalation
    to a stronger model, this is just the ordinary conflict-fix path that
    every other conflict already gets; there is no reason to withhold it
    here specifically.
    """
    if board is None or config is None:
        return None

    from coord.conflict_fix import dispatch_conflict_fix  # noqa: PLC0415
    from coord.network import fetch_status  # noqa: PLC0415

    try:
        return dispatch_conflict_fix(
            entry,
            board,
            config,
            prefer_machine=machine_name or None,
            after_stale_rebase_mismatch=True,
            stuck_summary=stuck_summary,
            # #3353: same liveness-aware selection every other call site
            # here uses — a dead machine with zero active assignments must
            # not be picked first just because it looks idle on the board.
            status_fetcher=fetch_status,
        )
    except Exception as exc:  # noqa: BLE001 — never break reconcile on this
        import logging  # noqa: PLC0415
        logging.warning(
            "stale-rebase-mismatch → ordinary conflict-fix escalation "
            "dispatch failed: %s", exc,
        )
        return None


def _head_unmoved_verdict(
    entry: "mq.QueuedMerge", fix_assignment_id: str,
) -> tuple[bool, str | None]:
    """(head_unmoved, live_sha) for a conflict-fix that reported no give-up
    marker (#3871).

    "Unmoved" means the branch's CURRENT HEAD SHA — read fresh from
    GitHub, never cached — is IDENTICAL to the HEAD SHA it carried at the
    moment this conflict-fix was dispatched (recorded on the dispatched
    Assignment's own stored briefing, see
    :func:`coord.conflict_fix.dispatched_branch_head_sha`): the worker
    exited clean but never actually pushed anything (a missing push, or
    one GitHub rejected), so the merge is still blocked on the exact
    commit it was blocked on before this attempt ran — not because a real
    conflict defeated the worker.

    Best-effort and fails toward trusting the worker's own exit, exactly
    like the pre-#3871 behaviour: any failure to find the dispatch record,
    read its anchor, or reach GitHub for the live SHA returns
    ``(False, None)`` rather than guessing.
    """
    if not entry.repo_github or not entry.branch or not fix_assignment_id:
        return False, None

    try:
        from coord.state import load_dispatched  # noqa: PLC0415

        dispatched_record = next(
            (
                r for r in load_dispatched()
                if r.get("assignment_id") == fix_assignment_id
            ),
            None,
        )
    except Exception:  # noqa: BLE001 — best-effort, never block on this
        dispatched_record = None
    if dispatched_record is None:
        return False, None

    from coord.conflict_fix import dispatched_branch_head_sha  # noqa: PLC0415

    dispatched_sha = dispatched_branch_head_sha(
        dispatched_record.get("briefing"),
    )
    if dispatched_sha is None:
        return False, None

    try:
        from coord import github_ops  # noqa: PLC0415

        live_sha = github_ops.get_branch_sha(entry.repo_github, entry.branch)
    except Exception:  # noqa: BLE001
        live_sha = None
    if live_sha is None:
        return False, None

    return (live_sha == dispatched_sha), live_sha


def _live_mergeable_for_entry(entry: "mq.QueuedMerge") -> bool | None:
    """GitHub's current mergeability verdict for *entry*'s PR (#4563), in
    the same ``bool | None`` vocabulary
    :func:`coord.github_ops.check_pr_mergeable` returns. Best-effort: no
    PR known, or the live read itself failing, both return ``None`` —
    "unknown" is never manufactured into a confirmed reading.
    """
    if not entry.repo_github or not entry.pr_number:
        return None
    try:
        from coord import github_ops  # noqa: PLC0415

        return github_ops.check_pr_mergeable(entry.repo_github, entry.pr_number)
    except Exception:  # noqa: BLE001 — best-effort, never block on this
        return None


def _conflict_fix_noop_streak(
    board: Board | None,
    entry: "mq.QueuedMerge",
    parent_assignment_id: str,
    fix_assignment_id: str,
    *,
    head_unmoved: bool,
    mergeable: bool | None,
) -> int:
    """#4563: how many CONSECUTIVE conflict-fix legs — counting the
    just-finished one named by *fix_assignment_id* first — have been a
    no-op (:func:`coord.drive_queue.conflict_fix_leg_was_noop`) for this
    entry.

    Derived fresh every call from *board*'s own completed-assignment
    history, re-checking each PRIOR leg's own head-unmoved verdict via
    :func:`_head_unmoved_verdict` (the SAME function the just-finished
    leg was itself checked with) — never a separately persisted counter.
    One question, one answer: a persisted column would be a second place
    this fact could drift from what a fresh GitHub read says. Walking
    stops the moment either the ceiling is confirmed reached (no need to
    keep counting past the point every caller treats identically) or a
    leg that actually moved the branch (or met a real conflict) is found
    — that leg was progress, so nothing before it is part of THIS streak.
    """
    from coord.drive_queue import (
        CONFLICT_FIX_NOOP_STREAK_CEILING,
        conflict_fix_leg_was_noop,
    )

    if not conflict_fix_leg_was_noop(head_unmoved=head_unmoved, mergeable=mergeable):
        return 0
    streak = 1
    if board is None:
        return streak

    priors = sorted(
        (
            a for a in board.completed
            if a.type == "conflict-fix"
            and a.review_of_assignment_id == parent_assignment_id
            and a.assignment_id != fix_assignment_id
            and a.assignment_id is not None
        ),
        key=lambda a: a.finished_at or 0,
        reverse=True,
    )
    for prior in priors:
        if streak >= CONFLICT_FIX_NOOP_STREAK_CEILING:
            break
        prior_unmoved, _ = _head_unmoved_verdict(entry, prior.assignment_id or "")
        if not conflict_fix_leg_was_noop(
            head_unmoved=prior_unmoved, mergeable=mergeable,
        ):
            break
        streak += 1
    return streak


def _ci_red_for_entry(entry: "mq.QueuedMerge", config: Config | None) -> bool:
    """Best-effort live CI-red read for *entry*'s PR (#4563) — used only
    to choose between a ci-fix dispatch and an escalation once the
    conflict-fix no-op streak reaches the ceiling. Any failure to build a
    CI backend or read checks (no *config*, no PR known, the read itself
    raising) reads as "not red" — the same fail-toward-"nothing to act on
    yet" posture the rest of this no-op streak machinery takes, since the
    caller's fallback (escalate) still surfaces the stuck entry to a
    human either way.
    """
    if config is None or not entry.repo_github or not entry.pr_number:
        return False
    try:
        from coord.ci_store import build_ci_store  # noqa: PLC0415
        from coord.entry_truth import _live_ci_state  # noqa: PLC0415

        ci_store = build_ci_store(
            config.ci_store.type,
            host=config.ci_store.host,
            token_env=config.ci_store.token_env,
        )
        state, probed = _live_ci_state(ci_store, entry.repo_github, entry.pr_number)
    except Exception:  # noqa: BLE001 — best-effort, never block on this
        return False
    return probed and state == "red"


def _ended_waiting_on_a_backgrounded_step(
    *,
    log_path: str | None,
    host: str | None,
    assignment_id: str | None,
) -> bool:
    """True when a finished conflict-fix leg's FINAL turn reads as "I
    backgrounded the gate and am waiting for it" (#3870).

    Explanatory only, and reached only for a leg :func:`_head_unmoved_
    verdict` already confirmed did not move the branch: it sharpens the
    parked entry's text, never the success/failure verdict. Best-effort —
    an unreadable or unreachable transcript returns ``False``, which just
    leaves the generic "the push appears to be missing or was rejected"
    wording in place.
    """
    if not log_path and not (host and assignment_id):
        return False
    from coord.conflict_fix import detect_premature_wait  # noqa: PLC0415

    try:
        return detect_premature_wait(
            log_path=log_path,
            host=host,
            assignment_id=assignment_id,
        )
    except Exception:  # noqa: BLE001 — never break reconcile on a log read
        return False


def _try_ordinary_escalation_after_head_unmoved(
    entry: "mq.QueuedMerge",
    *,
    board: Board | None,
    config: Config | None,
    machine_name: str | None,
    fix_assignment_id: str | None = None,
    head_unmoved_sha: str | None = None,
) -> Assignment | None:
    """Dispatch a fresh ordinary conflict-fix after a prior attempt
    completed clean without actually moving the branch (#3871).

    Same shape as :func:`_try_ordinary_escalation_after_stale_mismatch` —
    an ordinary (non-``semantic``, non-``stale_rebase``) dispatch — with
    one difference: that sibling excludes a whole CLASS of prior rows by
    title prefix (``ignore_stale_rebase_attempts``); this one excludes
    exactly ONE row, the just-completed leg named by *fix_assignment_id*,
    via :func:`coord.conflict_fix.dispatch_conflict_fix`'s
    ``after_head_unmoved_fix_assignment_id``. Without that exclusion, the
    just-completed leg's own ``done`` status would itself be read as "the
    same blocker recurring unchanged" by the cap's identical-error rule —
    its dispatch-time briefing embeds the SAME ``entry.error`` text — even
    though a clean exit with an unmoved branch never demonstrated a
    genuine failure, only a missing or rejected push. Every OTHER prior
    attempt still counts normally, so this redispatches WITHIN the
    existing per-entry budget rather than granting a fresh one. Returns
    the dispatched ``Assignment``, or ``None`` when dispatch declined for
    any of the ordinary reasons (no capable machine, already active, retry
    cap already consumed by a genuinely different prior failure) — every
    ``None`` case falls through to the caller's HUMAN_REQUIRED park.

    *head_unmoved_sha* (the live SHA the caller already confirmed the
    branch is still sitting on) is stamped onto ``entry.branch_head_sha``
    before dispatching, so THIS redispatch gets a real pre-dispatch anchor
    of its own rather than the ``unknown`` placeholder — a reconcile-
    dispatched conflict-fix never otherwise has one, since
    ``entry.branch_head_sha`` is transient and only backfilled inside
    ``coord.merge_queue.process()``.

    #3871: when *board*/*config* are both ``None`` — ``coord notify``'s
    "no marker" call site, deliberately left without the eager
    ``read_board``/config-load every OTHER marker arm there gets, since
    that case is the overwhelming common one (a real fix, no marker) and
    the extra cost must not land on it — this loads them itself, lazily,
    paying that cost only on this rare "head unmoved" path rather than on
    every ordinary conflict-fix completion. A load failure here still
    degrades to the pre-#3871 HUMAN_REQUIRED park, same as a genuinely
    unavailable board/config would.
    """
    if board is None or config is None:
        try:
            from coord.board_service import read_board  # noqa: PLC0415
            from coord.config import load as _load_config  # noqa: PLC0415

            board = read_board()
            config = _load_config()
        except Exception:  # noqa: BLE001
            return None

    from coord.conflict_fix import dispatch_conflict_fix  # noqa: PLC0415
    from coord.network import fetch_status  # noqa: PLC0415

    if head_unmoved_sha is not None:
        entry.branch_head_sha = head_unmoved_sha

    try:
        return dispatch_conflict_fix(
            entry,
            board,
            config,
            prefer_machine=machine_name or None,
            after_head_unmoved_fix_assignment_id=fix_assignment_id,
            status_fetcher=fetch_status,
        )
    except Exception as exc:  # noqa: BLE001 — never break reconcile on this
        import logging  # noqa: PLC0415
        logging.warning(
            "head-unmoved → ordinary conflict-fix redispatch failed: %s", exc,
        )
        return None


def on_conflict_fix_done(
    *,
    parent_assignment_id: str,
    fix_assignment_id: str,
    machine_name: str,
    succeeded: bool,
    semantic: bool = False,
    already_upstream: bool = False,
    stale_rebase_mismatch: bool = False,
    reword_mismatch: bool = False,
    board: Board | None = None,
    config: Config | None = None,
    stuck_summary: str | None = None,
    usage_limit_reason: str | None = None,
    fix_log_path: str | None = None,
    fix_agent_host: str | None = None,
) -> None:
    """Update the parent merge entry after a conflict-fix worker finishes.

    On *succeeded*: the merge entry is reset to PENDING so the next
    ``coord merge`` retries.  On failure: marked HUMAN_REQUIRED so the TUI
    can surface "manual resolution required", and a comment is posted on
    the underlying issue so the user is notified outside the TUI too.

    *already_upstream* (#3462): when ``True``, a stale-rebase worker found
    the branch's content already fully present on the target — the same
    change landed via another issue, possibly with extra tests — and
    correctly refused to push per its own briefing's "When the branch is
    already upstream" section. This is checked and handled BEFORE
    *stale_rebase_mismatch* (the two are mutually exclusive per dispatch):
    it is NOT a conflict of any kind, so it never escalates to the ordinary
    conflict-fix path — it goes straight to HUMAN_REQUIRED with text that
    says there is nothing left to merge, not that a conflict exists.

    *stale_rebase_mismatch* (#3349 review, escalation added #3444): when
    ``True`` (and *already_upstream* is ``False``), a stale-rebase worker
    (dispatched for ``merge_gate_checks_stale``, not an ordinary conflict)
    correctly refused to push per its own briefing's "When NOT to guess"
    section — its rebase either hit a real conflict marker or produced a
    different patch-id than the pre-rebase branch, and the branch is NOT
    already upstream, so this is not a pure content-preserving rebase. That
    means the *just-stale* premise behind the stale-rebase dispatch was
    wrong — this MAY be an ORDINARY conflict, so it gets the ordinary #241
    conflict-fix worker's mechanical/additive attempt
    (:func:`_try_ordinary_escalation_after_stale_mismatch`) before anything
    reaches a human, exactly like any other conflict. Only when THAT
    dispatch itself declines (no capable machine, already active, retry cap
    consumed, …) does the entry land on HUMAN_REQUIRED — #3349's safety
    property (the stale-rebase worker itself never resolves anything) is
    unaffected either way. Note the framing here is deliberately hedged
    ("not content-preserving", not "a genuine content conflict") — a
    patch-id mismatch alone cannot distinguish a real overlap from a
    superseded branch; that's exactly what *already_upstream* is for.

    #2566: when *semantic* is ``True`` and the tier-2 escalation didn't
    fire specifically because ``pipeline.escalate_semantic_conflicts`` is
    off (as opposed to it already having had its one escalation this
    entry, or dispatch itself failing), both the parked entry's ``error``
    and the GitHub comment say so explicitly — see
    :func:`coord.conflict_fix.semantic_escalation_disabled`. Otherwise the
    dark default is indistinguishable from "escalation ran and failed",
    and an operator reading ``conflict_fix.py`` has no way to tell the
    tier is switched off short of grepping ``coordinator.yml``.

    *usage_limit_reason* (#1461 review finding 2): when the conflict-fix
    worker was killed by the account's usage limit mid-fix, it did not
    actually fail to resolve anything — frame the parked entry as "wait for
    the reset", not "manual rebase required", so the operator isn't sent
    chasing a defect that doesn't exist. Still lands in HUMAN_REQUIRED
    (rather than auto-retrying, which would just burn more of the same
    exhausted budget — the #1461 "do not auto-retry immediately" rule
    applies here too), just with an accurate message.

    *reword_mismatch* (#3522): when ``True``, a ``reword_commit=True``
    conflict-fix worker (dispatched for
    ``issue_resolution_closing_keyword_in_commit``) correctly refused to
    push a message-only rewrite because it was not content-preserving —
    either a conflict marker appeared mid-rebase, or the patch-id/tree
    fingerprint differed afterward, per its own briefing's "When NOT to
    guess" section. Unlike *stale_rebase_mismatch*, this does NOT get the
    ordinary #241 conflict-fix escalation first: that worker is authorized
    for a general mechanical rebase, which is a strictly broader (and
    riskier) action than this dispatch's narrow "reword only" mandate ever
    asked for, and a genuine content mismatch here means the branch needs
    human eyes on what changed, not another automated rewrite attempt. Goes
    straight to HUMAN_REQUIRED, same as *already_upstream*.

    Called from both ``reconcile()`` (via mark_done/failed) and
    ``coord notify`` (via post_transition) — both paths must trigger this
    so the re-enqueue fires regardless of which polling command runs first.

    #3871: BEFORE any of the marker verdicts above get a say, a *succeeded*
    completion is independently re-checked against GitHub's LIVE branch
    head — see :func:`_head_unmoved_verdict`. A clean exit with no marker
    is not proof the branch moved: a missing push, or one GitHub rejected,
    looks identical. When the live head is confirmed unchanged from the
    HEAD this attempt was dispatched against, *succeeded* is treated as
    ``False`` for a dedicated ``head_unmoved`` branch that tries an
    ordinary redispatch (:func:`_try_ordinary_escalation_after_head_
    unmoved`) WITHIN the existing retry cap, falling back to HUMAN_REQUIRED
    with text that says what actually happened — never the "a real
    conflict defeated an automated conflict-fix" framing the other
    branches above use, and never one of
    :data:`coord.merge_queue._NON_MERGEABILITY_HUMAN_REQUIRED_SIGNALS`'s
    phrases, so the latch stays eligible for
    :func:`coord.merge_queue.reconcile_conflict_entries`'s live-
    mergeability re-test instead of parking forever on a stale verdict.

    *fix_log_path* / *fix_agent_host* locate the finished leg's transcript
    (a coordinator-local log file, and the agent that ran it). They are
    read ONLY on that ``head_unmoved`` branch, to say WHY a leg that
    provably didn't push ended anyway — a final turn announcing it was
    waiting on a step it had backgrounded (#3870) names the single-shot-
    session mistake in the parked entry's text instead of leaving "the push
    appears to be missing" unexplained. The verdict itself never depends on
    them: whether the branch moved is answered only by
    :func:`_head_unmoved_verdict`, and omitting both simply loses the
    explanation.

    #4563: a ``head_unmoved`` completion is also checked against
    :func:`coord.drive_queue.conflict_fix_leg_was_noop` — head unmoved AND
    GitHub's live mergeable reading confirms no content conflict — and,
    via :func:`_conflict_fix_noop_streak` (re-derived fresh from *board*'s
    own completed-assignment history every call, never a persisted
    counter), fed to :func:`coord.drive_queue.
    next_action_for_conflict_fix_noop_streak`. Below
    :data:`~coord.drive_queue.CONFLICT_FIX_NOOP_STREAK_CEILING` this is
    exactly the pre-#4563 ordinary redispatch above. At or past it, a red
    CI reading (:func:`_ci_red_for_entry`) dispatches a ci-fix worker
    instead of relaunching a conflict-fix that has already proven twice it
    finds nothing to resolve; otherwise the entry escalates once (naming
    the leg, never re-escalating the identical streak on a later tick —
    see :func:`coord.drive_queue.is_conflict_fix_noop_escalated_reason`).
    """
    from coord import merge_queue as mq  # noqa: PLC0415

    items = mq.load_queue()
    changed = False
    failed_entry: mq.QueuedMerge | None = None
    failed_entry_note: str | None = None
    failed_entry_closing_note: str | None = None
    failed_entry_headline: str | None = None
    failed_entry_exit_description: str | None = None
    escalated: tuple[mq.QueuedMerge, str, str, str] | None = None
    for entry in items:
        if entry.assignment_id != parent_assignment_id:
            continue
        # #3871: a clean worker exit (no STUCK marker — `succeeded` still
        # True here) is not proof the branch actually moved. Re-read the
        # branch's LIVE head from GitHub and compare it against the HEAD it
        # carried when THIS attempt was dispatched — only when both
        # resolve and match is the push confirmed missing/rejected; any
        # failure to read either side reads as "moved" (False), preserving
        # the pre-#3871 behaviour of trusting the worker's own exit.
        head_unmoved = False
        head_unmoved_sha: str | None = None
        if succeeded:
            head_unmoved, head_unmoved_sha = _head_unmoved_verdict(
                entry, fix_assignment_id,
            )
        if succeeded and not head_unmoved:
            entry.state = mq.PENDING
            entry.error = None
            entry.last_attempt = None
        else:
            existing_error = entry.error or "conflict-fix failed"
            if head_unmoved:
                # The leg exited clean and diagnosed nothing (no SEMANTIC/
                # already-upstream/stale-rebase/reword marker), yet the
                # branch is still sitting on the exact commit it was on
                # before this attempt ran — the rebase, if any, was never
                # pushed, or GitHub rejected the push. This is NOT a real
                # conflict defeating a conflict-fix worker, so it must not
                # read like one (see `coord.merge_queue.
                # conflict_fix_actually_gave_up`, which `coord.drive`'s
                # HUMAN_REQUIRED exit text keys off of) and it must not
                # consume the entry's only shot at automated resolution:
                # redispatch the ordinary mechanical attempt WITHIN the
                # existing retry cap. The just-completed leg's own `done`
                # status WOULD otherwise consume that cap on its own — its
                # dispatch-time briefing embeds the same `entry.error` text,
                # so the cap's identical-error rule would read it as a
                # genuine recurring failure — so this passes the leg's own
                # `fix_assignment_id` through to `dispatch_conflict_fix`'s
                # `after_head_unmoved_fix_assignment_id`, which excludes
                # exactly that one row from the cap walk. Only an earlier,
                # different, genuinely-failed attempt still escalates
                # straight to HUMAN_REQUIRED as if a worker had given up on
                # a genuine conflict.
                detail = (
                    "the conflict-fix worker completed but the "
                    f"{mq.CONFLICT_FIX_HEAD_UNMOVED_SIGNAL} (still "
                    f"{head_unmoved_sha}) — the push appears to be missing "
                    "or was rejected"
                )
                # Name the single-shot-session mistake when the leg's own
                # final turn shows it: a `-p` session ends with the turn, so
                # a worker that backgrounded its gate and signed off with
                # "Waiting for the gate." never reached its push. Purely
                # explanatory — the verdict above already stands on the live
                # branch head.
                if _ended_waiting_on_a_backgrounded_step(
                    log_path=fix_log_path,
                    host=fix_agent_host,
                    assignment_id=fix_assignment_id,
                ):
                    detail += (
                        "; its final message announced it was waiting for a "
                        "step it had backgrounded, which a headless session "
                        "never returns from"
                    )
                # #4563: a head-unmoved leg is ALSO the no-op shape this
                # issue exists for — but only when GitHub's mergeable
                # reading confirms there was never a content conflict in
                # the first place (see `conflict_fix_leg_was_noop`). Once
                # that's confirmed across `CONFLICT_FIX_NOOP_STREAK_CEILING`
                # consecutive legs, relaunching the identical leg type a
                # third time is exactly the quadraui#4103 loop — route to a
                # ci-fix (if CI is actually red) or an escalation instead.
                # Below the ceiling — or when `mergeable` isn't confirmed
                # `True` — this degrades to the pre-#4563 ordinary
                # redispatch exactly.
                from coord.drive_queue import (  # noqa: PLC0415
                    CONFLICT_FIX_ACTION_CI_FIX,
                    CONFLICT_FIX_ACTION_ESCALATE,
                    CONFLICT_FIX_ACTION_NONE,
                    CONFLICT_FIX_NOOP_STREAK_CEILING,
                    conflict_fix_noop_escalation_reason,
                    is_conflict_fix_noop_escalated_reason,
                    next_action_for_conflict_fix_noop_streak,
                )

                noop_mergeable = _live_mergeable_for_entry(entry)
                noop_streak = _conflict_fix_noop_streak(
                    board, entry, parent_assignment_id, fix_assignment_id,
                    head_unmoved=head_unmoved, mergeable=noop_mergeable,
                )
                # Only worth a live CI read once the streak actually
                # reaches the ceiling — below it the action is always
                # CONFLICT_FIX regardless of `ci_red`.
                noop_ci_red = (
                    _ci_red_for_entry(entry, config)
                    if noop_streak >= CONFLICT_FIX_NOOP_STREAK_CEILING
                    else False
                )
                noop_action = next_action_for_conflict_fix_noop_streak(
                    noop_streak,
                    ci_red=noop_ci_red,
                    already_escalated=is_conflict_fix_noop_escalated_reason(
                        entry.error,
                    ),
                )

                if noop_action == CONFLICT_FIX_ACTION_CI_FIX:
                    from coord.ci_fix import dispatch_ci_fix  # noqa: PLC0415

                    ci_fix = (
                        dispatch_ci_fix(entry, board, config)
                        if board is not None and config is not None
                        else None
                    )
                    if ci_fix is not None:
                        # Stay in CONFLICT — a ci-fix worker is now in
                        # flight to fix the REAL problem (red CI), not
                        # another conflict-fix that already proved twice
                        # there is nothing for it to resolve.
                        entry.state = mq.CONFLICT
                        entry.error = (
                            f"{existing_error}; {detail}; {noop_streak} "
                            "consecutive conflict-fix legs found nothing "
                            "to resolve and CI is red — dispatched a "
                            f"ci-fix worker (assignment "
                            f"{ci_fix.assignment_id}) on "
                            f"{ci_fix.machine_name} instead."
                        )
                    else:
                        entry.state = mq.HUMAN_REQUIRED
                        entry.last_attempt = time.time()
                        entry.error = (
                            f"{existing_error}; {detail}; {noop_streak} "
                            "consecutive conflict-fix legs found nothing "
                            "to resolve and CI is red, but a ci-fix worker "
                            "could not be dispatched (no capable machine, "
                            "or the fix-round ceiling is already spent) — "
                            "manual resolution required."
                        )
                        failed_entry = entry
                elif noop_action == CONFLICT_FIX_ACTION_ESCALATE:
                    entry.state = mq.HUMAN_REQUIRED
                    entry.last_attempt = time.time()
                    entry.error = (
                        f"{existing_error}; {detail}; "
                        + conflict_fix_noop_escalation_reason([fix_assignment_id])
                    )
                    failed_entry = entry
                    failed_entry_headline = (
                        "Repeated no-op conflict-fix legs — needs a human "
                        "decision"
                    )
                    failed_entry_exit_description = detail
                elif noop_action == CONFLICT_FIX_ACTION_NONE:
                    # Already escalated once for this same streak — park
                    # without re-posting the same alert every tick.
                    entry.state = mq.HUMAN_REQUIRED
                    entry.last_attempt = time.time()
                    entry.error = f"{existing_error}; {detail}."
                else:
                    fix = _try_ordinary_escalation_after_head_unmoved(
                        entry,
                        board=board,
                        config=config,
                        machine_name=machine_name,
                        fix_assignment_id=fix_assignment_id,
                        head_unmoved_sha=head_unmoved_sha,
                    )
                    if fix is not None:
                        # Stay in CONFLICT, not HUMAN_REQUIRED — the redispatched
                        # worker is now in flight.
                        entry.state = mq.CONFLICT
                        entry.error = (
                            f"{existing_error}; {detail}; redispatched an "
                            f"ordinary conflict-fix (assignment "
                            f"{fix.assignment_id}) on {fix.machine_name}."
                        )
                    else:
                        # No capable machine, already active, or the retry cap
                        # was already consumed by a genuinely different failed
                        # prior attempt — fall through to HUMAN_REQUIRED, but
                        # with text that says what actually happened (a missing
                        # push), not "a conflict-fix worker gave up on a real
                        # conflict". Deliberately avoids every phrase in
                        # `_NON_MERGEABILITY_HUMAN_REQUIRED_SIGNALS` so
                        # `reconcile_conflict_entries` keeps re-testing this
                        # latch against live mergeability instead of treating
                        # it as permanently non-mergeable.
                        entry.state = mq.HUMAN_REQUIRED
                        # #4476: stamp every HUMAN_REQUIRED transition's attempt
                        # time so `coord gates` never reports "latched time
                        # unknown" for it.
                        entry.last_attempt = time.time()
                        entry.error = (
                            f"{existing_error}; {detail}, and a fresh "
                            "automated conflict-fix could not be dispatched "
                            "(no capable machine, or one already active) — "
                            "push the fix by hand, or re-run `coord merge` "
                            "once a machine is free. "
                            # #3902: record exactly WHICH leg produced this park
                            # so a later periodic redispatch
                            # (`coord.board_doctor_permissions.
                            # sweep_redispatch_head_unmoved_conflict_fix`) can
                            # exclude this one row from the retry-cap walk by id
                            # rather than guessing "the latest done conflict-fix
                            # for this entry" — see
                            # `mq.head_unmoved_fix_assignment_id`.
                            f"[{mq.HEAD_UNMOVED_FIX_ASSIGNMENT_MARKER_PREFIX}"
                            f"{fix_assignment_id}]"
                        )
                        failed_entry = entry
                        # The leg that produced this latch exited ZERO, not
                        # non-zero — the default comment headline/body
                        # (`_post_human_required_comment_raw`) claims "attempted
                        # to rebase ... and exited non-zero", which would be
                        # false here. Override both with text that matches
                        # what actually happened.
                        failed_entry_headline = (
                            "Conflict-fix worker completed, but nothing was "
                            "pushed"
                        )
                        failed_entry_exit_description = (
                            f"completed `{entry.branch}` → `{entry.target_branch}` "
                            "cleanly (exit status 0), but the branch head never "
                            f"moved (still `{head_unmoved_sha}`) — the push "
                            "appears to be missing, or GitHub rejected it"
                        )
            elif usage_limit_reason:
                entry.state = mq.HUMAN_REQUIRED
                # #4476: stamp every HUMAN_REQUIRED transition's attempt
                # time so `coord gates` never reports "latched time
                # unknown" for it.
                entry.last_attempt = time.time()
                entry.error = (
                    f"{existing_error}; conflict-fix worker was killed by "
                    f"the account's {usage_limit_reason} — not a real "
                    "conflict. Wait for the reset, then re-run `coord "
                    "merge` to retry unchanged."
                )
                failed_entry = entry
            elif already_upstream:
                # #3462: the branch's content is already fully present on
                # the target — landed via another change, possibly with
                # extra tests. This is NOT a conflict of any kind, so it
                # must never escalate to the ordinary conflict-fix path
                # (that would waste a paid leg "resolving" a conflict that
                # doesn't exist, exactly the quadraui#1174 bug this issue
                # is built from). Straight to HUMAN_REQUIRED with accurate
                # "nothing to merge" text.
                detail = stuck_summary or (
                    "the branch's content is already present on the "
                    "target branch"
                )
                entry.state = mq.HUMAN_REQUIRED
                # #4476: stamp every HUMAN_REQUIRED transition's attempt
                # time so `coord gates` never reports "latched time
                # unknown" for it.
                entry.last_attempt = time.time()
                entry.error = (
                    f"{existing_error}; stale-rebase worker found: {detail}. "
                    f"Branch content is already present on "
                    f"{entry.target_branch} (landed via another change) — "
                    "nothing to merge; close the issue or `coord "
                    "drive-queue remove`."
                )
                failed_entry = entry
                # #3462 review: the default closing sentence ("rebase the
                # branch locally... then re-run `coord merge`") directly
                # contradicts the "nothing to merge" verdict above — don't
                # send the operator to resolve a conflict that isn't there.
                failed_entry_closing_note = (
                    "No action needed beyond closing the issue or running "
                    "`coord drive-queue remove` — there is nothing to "
                    "rebase or merge. The coordinator will not re-dispatch "
                    "a conflict-fix for this entry in the current session."
                )
            elif reword_mismatch:
                # #3522: the reword-commit worker found that rewording the
                # offending commit's wording would NOT be content-preserving
                # (a rebase conflict, or a patch-id/tree mismatch) and
                # correctly refused to push rather than silently widening
                # its narrow "message-only" mandate. Straight to
                # HUMAN_REQUIRED — no ordinary-conflict-fix escalation; that
                # worker's authorization to touch content is exactly the
                # thing this dispatch was deliberately scoped to avoid, so
                # handing it the problem would defeat the point.
                detail = stuck_summary or (
                    "the commit-message rewrite was not content-preserving "
                    "(a conflict marker appeared, or the resulting patch-id "
                    "or tree differed from before the reword)"
                )
                entry.state = mq.HUMAN_REQUIRED
                # #4476: stamp every HUMAN_REQUIRED transition's attempt
                # time so `coord gates` never reports "latched time
                # unknown" for it.
                entry.last_attempt = time.time()
                entry.error = (
                    f"{existing_error}; reword-commit worker refused to "
                    f"push: {detail}. Manual reword required."
                )
                failed_entry = entry
                failed_entry_closing_note = (
                    "Manual reword required: edit the offending commit "
                    "message(s) locally (e.g. `git rebase -i "
                    f"{entry.target_branch}` with `reword`, or `git commit "
                    "--amend` on the tip commit) so they use `Refs "
                    f"#{entry.issue_number}` instead of a closing keyword, "
                    "verify the diff is unchanged, then `git push "
                    "--force-with-lease` and re-run `coord merge`. The "
                    "coordinator will not re-dispatch a conflict-fix for "
                    "this entry in the current session."
                )
            elif stale_rebase_mismatch:
                # #3444: a stale-rebase worker's refusal means the
                # "just-stale" premise was wrong — the rebase was not
                # content-preserving, so it MAY be a genuine content
                # conflict (the already-upstream case is ruled out above),
                # i.e. an ORDINARY conflict, so it gets the ordinary #241
                # conflict-fix worker's mechanical attempt before anything
                # reaches a human (previously this skipped straight to
                # HUMAN_REQUIRED — #3444's bug).
                detail = stuck_summary or (
                    "rebase was not content-preserving (a conflict marker "
                    "appeared, or the resulting patch-id differed from the "
                    "pre-rebase branch's)"
                )
                fix = _try_ordinary_escalation_after_stale_mismatch(
                    entry,
                    board=board,
                    config=config,
                    machine_name=machine_name,
                    stuck_summary=stuck_summary,
                )
                if fix is not None:
                    # Stay in CONFLICT, not HUMAN_REQUIRED — the ordinary
                    # conflict-fix worker is now in flight. If it also
                    # fails (or itself judges the conflict SEMANTIC), this
                    # hook runs again with `stale_rebase_mismatch=False`
                    # and the ordinary/semantic-escalation-or-HUMAN_REQUIRED
                    # logic below applies exactly as it does for any other
                    # conflict.
                    entry.state = mq.CONFLICT
                    entry.error = (
                        f"{existing_error}; stale-rebase worker refused to "
                        f"push: {detail}. Not a stale-base mismatch after "
                        "all — the rebase was not content-preserving, "
                        f"escalated to an ordinary conflict-fix (assignment "
                        f"{fix.assignment_id}) on {fix.machine_name}."
                    )
                else:
                    # The ordinary escalation itself declined (no capable
                    # machine, already active, retry cap already consumed
                    # by a prior ordinary attempt, …) — fall through to
                    # HUMAN_REQUIRED exactly like the pre-#3444 behaviour.
                    entry.state = mq.HUMAN_REQUIRED
                    # #4476: stamp every HUMAN_REQUIRED transition's attempt
                    # time so `coord gates` never reports "latched time
                    # unknown" for it.
                    entry.last_attempt = time.time()
                    entry.error = (
                        f"{existing_error}; stale-rebase worker refused to "
                        f"push: {detail}. The rebase was not "
                        "content-preserving against the new base, and the "
                        "ordinary conflict-fix escalation could not be "
                        "dispatched either — manual resolution required."
                    )
                    failed_entry = entry
            else:
                # #1291: a SEMANTIC give-up gets ONE escalated attempt from a
                # stronger model before the entry is parked.  Everything
                # else — and a second semantic failure (the escalated
                # attempt is itself a conflict-fix row, so
                # `has_prior_semantic_escalation` blocks it) — behaves
                # exactly as before.
                fix = (
                    _try_semantic_escalation(
                        entry,
                        board=board,
                        config=config,
                        machine_name=machine_name,
                        stuck_summary=stuck_summary,
                    )
                    if semantic
                    else None
                )
                if fix is not None:
                    # Stay in CONFLICT, not HUMAN_REQUIRED — the escalated
                    # worker is in flight.  If it fails, this hook runs
                    # again and the escalation guard sends the entry to
                    # HUMAN_REQUIRED.
                    entry.state = mq.CONFLICT
                    model = fix.model or "escalated model"
                    entry.error = (
                        f"{existing_error}; semantic conflict escalated to "
                        f"{model} (assignment {fix.assignment_id}) — review "
                        "the resolution diff before merge."
                    )
                    escalated = (
                        entry, model, fix.assignment_id or "",
                        fix.machine_name or "",
                    )
                else:
                    from coord.conflict_fix import (  # noqa: PLC0415
                        semantic_escalation_disabled,
                    )

                    entry.state = mq.HUMAN_REQUIRED
                    # #4476: stamp every HUMAN_REQUIRED transition's attempt
                    # time so `coord gates` never reports "latched time
                    # unknown" for it.
                    entry.last_attempt = time.time()
                    if semantic and semantic_escalation_disabled(config):
                        # #2566: the worker judged this SEMANTIC and there
                        # is a whole second tier built for exactly this
                        # (#1291) — but `pipeline.escalate_semantic_
                        # conflicts` ships dark, so it never ran. Say so,
                        # instead of reading as "escalation tried and
                        # failed" indistinguishably from every other
                        # conflict-fix give-up.
                        failed_entry_note = (
                            "No tier-2 attempt was made: this conflict-fix "
                            "worker judged the conflict **semantic**, but "
                            "`pipeline.escalate_semantic_conflicts` is "
                            "disabled (the default) — set it to `true` in "
                            "`coordinator.yml` to allow one escalated "
                            "attempt from a stronger model on future "
                            "semantic conflicts."
                        )
                        entry.error = (
                            f"{existing_error}; semantic conflict, but "
                            "pipeline.escalate_semantic_conflicts is "
                            "disabled — no tier-2 attempt made. Manual "
                            "rebase required."
                        )
                    else:
                        entry.error = (
                            f"{existing_error}; conflict-fix worker did not "
                            "resolve. Manual rebase required."
                        )
                    failed_entry = entry
        changed = True
    if changed:
        mq.save_queue(items)

    if escalated is not None:
        esc_entry, esc_model, esc_id, esc_machine = escalated
        _post_semantic_escalation_comment(
            esc_entry,
            model=esc_model,
            escalated_assignment_id=esc_id,
            machine_name=esc_machine,
        )

    if failed_entry is not None:
        _post_human_required_comment_raw(
            entry=failed_entry,
            fix_assignment_id=fix_assignment_id,
            machine_name=machine_name,
            semantic_escalation_note=failed_entry_note,
            closing_note=failed_entry_closing_note,
            headline=failed_entry_headline,
            exit_description=failed_entry_exit_description,
        )


def _on_conflict_fix_done(
    fix_assignment: Assignment,
    *,
    succeeded: bool,
    agent_entry: dict | None = None,
    board: Board | None = None,
    config: Config | None = None,
) -> None:
    """Thin wrapper used by the reconcile() loop.

    It also asks the worker's log whether it gave up on a SEMANTIC conflict
    (the ``coord:conflict=semantic`` marker), which — with
    ``pipeline.escalate_semantic_conflicts`` on — buys one escalated attempt
    instead of an immediate HUMAN_REQUIRED (#1291).

    #2565: this check runs regardless of *succeeded*, not just on failure. A
    ``claude -p`` worker ends its turn (and the harness reports ``exit_code
    0``/``status done``) the same way whether it resolved the conflict or
    gave up with a STUCK line — the briefing's "exit non-zero" instruction
    asks for something outside the worker's control, so a clean exit can
    NOT be trusted as "succeeded" on its own. The marker in the transcript
    is the only reliable signal; when it's present the give-up is real even
    though the agent-reported status is ``done``, so *succeeded* is
    downgraded to ``False`` before calling :func:`on_conflict_fix_done` —
    otherwise the entry would be reset to PENDING and silently retried
    against the identical, already-diagnosed conflict.

    #1461 review finding 2: when the conflict-fix worker was itself killed
    by the account's usage limit (flagged on *agent_entry* by
    ``AgentServer._reap`` — the same signal ``_record_usage_limit_reason``
    stamps onto ordinary work assignments), it didn't actually fail to
    resolve anything. Skip the SEMANTIC-conflict check (there is nothing to
    diagnose in the transcript — it was cut off, not concluded) and pass the
    reason through so the parked entry gets an accurate message instead of
    "manual rebase required".

    #3349 review: the same "clean exit is not proof of success" problem
    applies to a stale-rebase dispatch (``dispatch_conflict_fix(...,
    stale_rebase=True)``, used for ``merge_gate_checks_stale``) — its
    briefing's own "When NOT to guess" section tells the worker to stop and
    NOT push when the rebase turns out not to be content-preserving, ending
    with a clean-looking turn just like a SEMANTIC give-up does. Check for
    :data:`coord.conflict_fix.STALE_REBASE_MISMATCH_MARKER` alongside the
    SEMANTIC marker and downgrade *succeeded* the same way — the two
    markers are mutually exclusive per dispatch, but checking both here
    means this wrapper doesn't need to know which kind of conflict-fix
    dispatch it's looking at.

    #3462: a stale-rebase worker's patch-id mismatch has TWO distinct
    causes — a genuine overlapping edit, or the branch being SUPERSEDED
    (its content already landed on the target through another change).
    Check :data:`coord.conflict_fix.ALREADY_UPSTREAM_MARKER` BEFORE the
    plain mismatch marker (they're mutually exclusive per dispatch, but the
    already-upstream verdict must win the framing when present) so an
    already-superseded branch is never told it has "a genuine content
    conflict" it doesn't have.

    #3522: the same "clean exit is not proof of success" problem applies to
    a reword-commit dispatch (``dispatch_conflict_fix(..., reword_commit=
    True)``, used for ``issue_resolution_closing_keyword_in_commit``) — its
    briefing's own "When NOT to guess" section tells the worker to stop and
    NOT push when the reword turns out not to be content-preserving. Check
    for :data:`coord.conflict_fix.REWORD_MISMATCH_MARKER` alongside the
    other markers and downgrade *succeeded* the same way — all four markers
    are mutually exclusive per dispatch, but checking all of them here means
    this wrapper doesn't need to know which kind of conflict-fix dispatch it
    is looking at.
    """
    parent_id = fix_assignment.review_of_assignment_id
    if not parent_id:
        return

    usage_limit_reason = (agent_entry or {}).get("usage_limit_reason")
    log_path = (agent_entry or {}).get("log_path")
    fix_machine = next(
        (
            m for m in (config.machines if config is not None else [])
            if m.name == fix_assignment.machine_name
        ),
        None,
    )

    semantic = False
    already_upstream = False
    stale_rebase_mismatch = False
    reword_mismatch = False
    stuck_summary: str | None = None
    if (
        not usage_limit_reason
        and board is not None
        and config is not None
    ):
        semantic, stuck_summary = _semantic_verdict(
            fix_assignment, agent_entry, config,
        )
        if semantic:
            succeeded = False
        else:
            already_upstream, stuck_summary = _already_upstream_verdict(
                fix_assignment, agent_entry, config,
            )
            if already_upstream:
                succeeded = False
            else:
                stale_rebase_mismatch, stuck_summary = (
                    _stale_rebase_mismatch_verdict(
                        fix_assignment, agent_entry, config,
                    )
                )
                if stale_rebase_mismatch:
                    succeeded = False
                else:
                    reword_mismatch, stuck_summary = (
                        _reword_mismatch_verdict(
                            fix_assignment, agent_entry, config,
                        )
                    )
                    if reword_mismatch:
                        succeeded = False

    on_conflict_fix_done(
        parent_assignment_id=parent_id,
        fix_assignment_id=fix_assignment.assignment_id or "",
        machine_name=fix_assignment.machine_name or "",
        succeeded=succeeded,
        semantic=semantic,
        already_upstream=already_upstream,
        stale_rebase_mismatch=stale_rebase_mismatch,
        reword_mismatch=reword_mismatch,
        board=board,
        config=config,
        stuck_summary=stuck_summary,
        usage_limit_reason=usage_limit_reason,
        fix_log_path=log_path,
        fix_agent_host=fix_machine.host if fix_machine is not None else None,
    )


def _semantic_verdict(
    fix_assignment: Assignment,
    agent_entry: dict | None,
    config: Config,
) -> tuple[bool, str | None]:
    """(is_semantic, stuck line) for a finished conflict-fix worker.

    Best-effort — any failure to read the log means "not semantic", which
    preserves the pre-#1291 HUMAN_REQUIRED path.
    """
    from coord.conflict_fix import detect_semantic_conflict  # noqa: PLC0415

    log_path = (agent_entry or {}).get("log_path")
    machine = next(
        (m for m in config.machines if m.name == fix_assignment.machine_name), None,
    )
    try:
        semantic = detect_semantic_conflict(
            log_path=log_path,
            host=machine.host if machine is not None else None,
            assignment_id=fix_assignment.assignment_id,
        )
    except Exception:  # noqa: BLE001 — never break reconcile on a log read
        return False, None

    stuck_summary: str | None = None
    if semantic:
        progress = (agent_entry or {}).get("progress") or {}
        stuck_summary = progress.get("stuck")
        if not stuck_summary and log_path:
            try:
                from coord.progress import parse_progress  # noqa: PLC0415
                stuck_summary = parse_progress(log_path).stuck
            except Exception:  # noqa: BLE001
                stuck_summary = None
    return semantic, stuck_summary


def _stale_rebase_mismatch_verdict(
    fix_assignment: Assignment,
    agent_entry: dict | None,
    config: Config,
) -> tuple[bool, str | None]:
    """(is_stale_rebase_mismatch, stuck line) for a finished conflict-fix
    worker. Mirrors :func:`_semantic_verdict` exactly, but reads for
    :data:`coord.conflict_fix.STALE_REBASE_MISMATCH_MARKER` (#3349) — a
    stale-rebase worker that hit a real conflict or a patch-id mismatch
    during its rebase and correctly refused to push, per its own briefing's
    "When NOT to guess" section.

    Best-effort — any failure to read the log means "not a mismatch", which
    preserves the pre-#3349 behaviour (reset to PENDING on a clean exit).
    """
    from coord.conflict_fix import detect_stale_rebase_mismatch  # noqa: PLC0415

    log_path = (agent_entry or {}).get("log_path")
    machine = next(
        (m for m in config.machines if m.name == fix_assignment.machine_name), None,
    )
    try:
        mismatch = detect_stale_rebase_mismatch(
            log_path=log_path,
            host=machine.host if machine is not None else None,
            assignment_id=fix_assignment.assignment_id,
        )
    except Exception:  # noqa: BLE001 — never break reconcile on a log read
        return False, None

    stuck_summary: str | None = None
    if mismatch:
        progress = (agent_entry or {}).get("progress") or {}
        stuck_summary = progress.get("stuck")
        if not stuck_summary and log_path:
            try:
                from coord.progress import parse_progress  # noqa: PLC0415
                stuck_summary = parse_progress(log_path).stuck
            except Exception:  # noqa: BLE001
                stuck_summary = None
    return mismatch, stuck_summary


def _reword_mismatch_verdict(
    fix_assignment: Assignment,
    agent_entry: dict | None,
    config: Config,
) -> tuple[bool, str | None]:
    """(is_reword_mismatch, stuck line) for a finished conflict-fix worker.
    Mirrors :func:`_stale_rebase_mismatch_verdict` exactly, but reads for
    :data:`coord.conflict_fix.REWORD_MISMATCH_MARKER` (#3522) — a
    reword-commit worker that found its message-only rewrite would NOT be
    content-preserving and correctly refused to push, per its own
    briefing's "When NOT to guess" section.

    Best-effort — any failure to read the log means "not a mismatch", which
    means a clean exit resets the parent entry to PENDING (same fallback as
    the sibling verdict functions).
    """
    from coord.conflict_fix import detect_reword_mismatch  # noqa: PLC0415

    log_path = (agent_entry or {}).get("log_path")
    machine = next(
        (m for m in config.machines if m.name == fix_assignment.machine_name), None,
    )
    try:
        mismatch = detect_reword_mismatch(
            log_path=log_path,
            host=machine.host if machine is not None else None,
            assignment_id=fix_assignment.assignment_id,
        )
    except Exception:  # noqa: BLE001 — never break reconcile on a log read
        return False, None

    stuck_summary: str | None = None
    if mismatch:
        progress = (agent_entry or {}).get("progress") or {}
        stuck_summary = progress.get("stuck")
        if not stuck_summary and log_path:
            try:
                from coord.progress import parse_progress  # noqa: PLC0415
                stuck_summary = parse_progress(log_path).stuck
            except Exception:  # noqa: BLE001
                stuck_summary = None
    return mismatch, stuck_summary


def _already_upstream_verdict(
    fix_assignment: Assignment,
    agent_entry: dict | None,
    config: Config,
) -> tuple[bool, str | None]:
    """(is_already_upstream, stuck line) for a finished conflict-fix worker.
    Mirrors :func:`_stale_rebase_mismatch_verdict` exactly, but reads for
    :data:`coord.conflict_fix.ALREADY_UPSTREAM_MARKER` (#3462) — a
    stale-rebase worker that found the branch's content already fully
    present on the target (landed via another change) and correctly
    refused to push, per its own briefing's "When the branch is already
    upstream" section. This is NOT a conflict of any kind.

    Best-effort — any failure to read the log means "not already upstream",
    which preserves the pre-#3462 (mismatch) behaviour.
    """
    from coord.conflict_fix import detect_already_upstream  # noqa: PLC0415

    log_path = (agent_entry or {}).get("log_path")
    machine = next(
        (m for m in config.machines if m.name == fix_assignment.machine_name), None,
    )
    try:
        already_upstream = detect_already_upstream(
            log_path=log_path,
            host=machine.host if machine is not None else None,
            assignment_id=fix_assignment.assignment_id,
        )
    except Exception:  # noqa: BLE001 — never break reconcile on a log read
        return False, None

    stuck_summary: str | None = None
    if already_upstream:
        progress = (agent_entry or {}).get("progress") or {}
        stuck_summary = progress.get("stuck")
        if not stuck_summary and log_path:
            try:
                from coord.progress import parse_progress  # noqa: PLC0415
                stuck_summary = parse_progress(log_path).stuck
            except Exception:  # noqa: BLE001
                stuck_summary = None
    return already_upstream, stuck_summary


def _extract_issue_number(branch: str) -> int | None:
    """Extract N from ``issue-{N}-*`` branch names; returns None if no match."""
    m = re.match(r"issue-(\d+)-", branch)
    return int(m.group(1)) if m else None


def close_stale_prs(
    config: Config,
    *,
    board: Board | None = None,
    repo: str | None = None,
    issue: int | None = None,
    dry_run: bool = False,
    skip_dormant_repos: bool = False,
) -> list[str]:
    """Close open PRs whose work is already on main or whose issue is closed.

    Sweeps every coord-tracked repo (filtered by *repo* / *issue* when given)
    for OPEN PRs with ``issue-{N}-*`` head branches.  Each PR is classified as
    stale when either condition holds:

      1. The linked issue N is CLOSED on GitHub.
      2. The branch has 0 commits ahead of the repo's default branch (catches
         fast-forward merges; squash/rebase cases are caught by condition 1
         because coord closes the issue when squash-merging).

    Stale PRs are closed with an explanatory comment.  Non-stale PRs are left
    untouched.  *dry_run* lists what would change without writing.  Idempotent.

    #2994: when *skip_dormant_repos* is set (the daemon tick's opt-in — see
    ``coord.serve_app._reconcile_merges_tick``; a manual ``coord
    reconcile-merges`` leaves this False), a repo with no open assignment, no
    drive-queue entry, and no coord-authored open PR (``coord.repo_dormancy.
    should_skip_sweep``) is skipped this call rather than costing a
    ``list_open_prs`` call — bounded by ``coord.repo_dormancy.
    DORMANT_SWEEP_FLOOR_S`` so it's still swept eventually. Requires *board*
    to evaluate; with *board* left ``None`` this is a no-op regardless of
    *skip_dormant_repos* (no activity signal to check against, so never
    skip).

    Note: the floor is recorded as soon as a repo is deemed due, before
    ``list_open_prs`` is even attempted, and it stays recorded if that call
    then raises (deliberate — see ``coord.repo_dormancy.record_swept``'s
    docstring: it tracks "a real gh call was spent", not "and it worked").
    One operator-facing consequence: a repo that is persistently failing
    (renamed, deleted, secondary-rate-limited) goes quiet for up to
    ``DORMANT_SWEEP_FLOOR_S`` between retries rather than being retried
    sooner, same as a genuinely idle repo would be.
    """
    from coord import github_ops  # noqa: PLC0415

    actions: list[str] = []
    dormant_skipped = 0

    # #3063: a (repo_name, issue_number) -> work-like `type` lookup, same
    # shape and same WORK_LIKE_TYPES scope as reconcile_board_merges sweep
    # (e)'s `work_type_for` below. A test-author/mock-author row's PR head
    # branch is named `issue-{N}-*` where N is the milestone's *tracking*
    # issue, not this row's own deliverable (SEALED_PATH_AUTHOR_TYPES,
    # coord/models.py) — a tracking epic is closed for most of a milestone's
    # life while slices are still being authored against it, so trusting
    # `issue_is_closed` below for one of these PRs closes it the instant the
    # epic closes regardless of whether THIS PR's own branch ever landed.
    # `merge_queue.enqueue_approved_work` already applies
    # `trust_issue_closed_for` on the way in (#2639); without this lookup,
    # this sweep undid that on the way back out — closing the PR the very
    # next tick, `prune_stale_queue_entries` deleting the queue row, and
    # auto-drain re-opening a new PR next tick: an infinite open/close loop
    # (#3063). Built once per call from *board* when given; ``None`` when
    # *board* is omitted (e.g. a direct/test call) degrades to today's
    # behaviour (unconditionally trusting `issue_is_closed`) via
    # `trust_issue_closed_for(None) == True`.
    assignment_type_by_issue: dict[tuple[str, int], str] = {}
    if board is not None:
        for _a in board.active + board.completed:
            if _a.type in WORK_LIKE_TYPES and _a.issue_number is not None:
                key = (_a.repo_name, _a.issue_number)
                if key not in assignment_type_by_issue:
                    assignment_type_by_issue[key] = _a.type

    for repo_cfg in config.repos:
        if repo is not None and repo_cfg.name != repo:
            continue

        if skip_dormant_repos and board is not None:
            from coord import repo_dormancy  # noqa: PLC0415

            if repo_dormancy.should_skip_sweep(
                repo_cfg.name, board, repo_dormancy.KIND_PRS
            ):
                dormant_skipped += 1
                continue
            repo_dormancy.record_swept(repo_cfg.name, repo_dormancy.KIND_PRS)

        try:
            open_prs = github_ops.list_open_prs(repo_cfg.github)
        except Exception as exc:  # noqa: BLE001
            actions.append(
                f"skip stale-PR sweep for {repo_cfg.name}: could not list PRs ({exc})"
            )
            continue

        default_branch = repo_cfg.default_branch or "main"
        # #934: per-run cache for the issue -> milestone-number lookup, since
        # this loop re-derives the base branch per-PR below (a milestone
        # issue's stale-PR base is `feature/ms-NN`, not the repo's flat
        # `default_branch`). Only populated when the repo opted in.
        milestone_cache: dict = {}

        for pr in open_prs:
            branch = pr.get("headRefName") or ""
            pr_number = pr.get("number")
            if not branch or pr_number is None:
                continue

            issue_number = _extract_issue_number(branch)
            if issue_number is None:
                continue  # not a coord-managed branch — skip
            if issue is not None and issue_number != issue:
                continue

            # Fail-safe classification: when uncertain, leave the PR open.
            stale_reason: str | None = None

            # #934: this issue's actual base — `feature/ms-NN` when it
            # belongs to a milestone and the repo opted into the git model,
            # `repo_cfg.default_branch` (today's behavior) otherwise. The
            # milestone lookup itself is skipped (no `gh` call) when the
            # repo hasn't opted in.
            pr_base = default_branch
            if getattr(repo_cfg, "develop_branch", None):
                from coord.branch_model import (  # noqa: PLC0415
                    fetch_issue_milestone_number,
                    resolve_base_branch,
                )

                milestone_number = fetch_issue_milestone_number(
                    repo_cfg.github, issue_number, cache=milestone_cache,
                )
                pr_base = resolve_base_branch(repo_cfg, milestone_number)

            trust_issue_closed = trust_issue_closed_for(
                assignment_type_by_issue.get((repo_cfg.name, issue_number))
            )
            if trust_issue_closed and github_ops.issue_is_closed(
                repo_cfg.github, issue_number
            ):
                stale_reason = f"issue #{issue_number} is closed"
            elif github_ops.branch_is_fully_merged(
                repo_cfg.github, branch, pr_base
            ):
                stale_reason = f"all commits already on {pr_base}"

            if stale_reason is None:
                continue  # live PR — leave it alone

            actions.append(
                f"close PR #{pr_number} "
                f"({repo_cfg.name} #{issue_number}, {branch}): {stale_reason}"
                + (" [dry-run]" if dry_run else "")
            )

            if not dry_run:
                comment = (
                    f"Closing stale PR — {stale_reason}. "
                    f"The work for issue #{issue_number} has already landed.\n\n"
                    f"<!-- coord:stale-close issue={issue_number} -->"
                )
                try:
                    github_ops.close_pr(repo_cfg.github, pr_number, comment=comment)
                except Exception as exc:  # noqa: BLE001
                    actions.append(f"  ↳ error closing PR #{pr_number}: {exc}")

    if dormant_skipped:
        # #2994: one aggregate line rather than one per repo — visible
        # without being noisy on a fleet with many idle repos.
        actions.append(
            f"stale-PR sweep: skipped {dormant_skipped} dormant repo(s) "
            "(no open assignment, drive-queue entry, or open PR)"
        )

    return actions


def is_interactive_merge_session(a: object) -> bool:
    """True when *a* is an interactive ``--merge-of`` session (#1110).

    Interactive merge-prep sessions are dispatched with ``type="conflict-fix"``
    — the same type the automated #241 conflict-fix worker uses — so a bare
    ``type`` check can't tell them apart.  What distinguishes them:

    * ``provider_name == "claude-pty"`` — the automated #241 worker runs
      headless ``claude -p`` and never sets this.
    * ``review_of_assignment_id`` is set — both share this, but combined with
      the provider check above it's unambiguous.

    Used by :func:`reconcile_board_merges` (sweep b) and
    :func:`coord.serve_app._reap_merged_sessions_tick` to scope terminal-state
    detection / reaping to interactive merge sessions only, without touching
    automated conflict-fix workers or ordinary work/review/smoke rows.
    """
    return (
        getattr(a, "type", None) == "conflict-fix"
        and getattr(a, "provider_name", None) == "claude-pty"
        and getattr(a, "review_of_assignment_id", None) is not None
    )


def reconcile_stacked_children(
    board: Board,
    config: Config,
    *,
    gh_ops=None,
    local_repo_dir=None,
    dry_run: bool = False,
) -> list[str]:
    """Keep every stacked row's branch tracking its recorded parent as the
    parent moves, land it once the parent merges, and drop its commits
    once the parent closes/is rejected without merging (#4489 tranche 3).

    Candidates are every :data:`~coord.models.WORK_LIKE_TYPES` assignment
    on *board* (active + completed) with a non-empty ``stacked_on`` and a
    pushed branch, deduped to the latest assignment per issue the same way
    :func:`coord.branch_model.gather_stack_prereq_facts` dedupes its own
    candidate pool. A candidate whose own issue is already in
    :func:`coord.merge_queue.merged_issue_keys` is dropped before any plan
    is derived — its PR has already landed, so re-rebasing or re-unstacking
    it would replay already-merged commits onto a base that has moved on.

    The LIVE drive-queue row's own ``stacked_on``
    (:func:`coord.state.get_drive_queue_entry`) is read as the authoritative
    current value whenever the row EXISTS — including an empty string,
    which is how a prior successful land/unstack records "no longer
    stacked" (see the ``update_drive_queue_entry`` call below). The
    Assignment's own ``stacked_on`` attribute is a frozen record of the
    dispatch-time decision and never updates, so it is used only when the
    row cannot be read at all (missing or unreadable), never to override an
    existing row's empty value.

    For each candidate, gathers the parent's live status: merged
    (:func:`coord.merge_queue.merged_issue_keys` /
    :func:`coord.merge_queue._stacked_parent_landed_live` — the SAME
    witness the merge gate itself uses, so the two can never disagree
    about whether a parent has landed), closed/rejected without merging
    (``github_ops.get_issue_state``), or still open with a possibly-moved
    head (the latest work assignment for the parent issue on *board*), and
    hands it to :func:`coord.branch_model.resolve_stacked_child_plan`.

    A plan is carried out via :func:`coord.merge_queue.
    apply_stacked_child_plan`. On success, the row's drive-queue
    ``stacked_on`` is written to the plan's own ``new_stacked_on``
    (cleared for land/unstack, updated for restack). On a rebase conflict,
    hands the row to the EXISTING conflict-fix dispatch path
    (:func:`coord.conflict_fix.dispatch_conflict_fix`) rather than
    resolving it here — the dispatched worker's own briefing error text
    names the exact ``git rebase --onto`` command the mechanical attempt
    ran, since the ordinary conflict-fix briefing's default
    ``git pull --rebase`` would replay the parent's own (possibly
    abandoned) commits instead of dropping them. Any other failure (no
    local checkout on this machine, a losing force-with-lease race) is
    reported and left for the next tick to retry — nothing is written.

    *dry_run* reports every action it WOULD take without running any git
    or issuing any dispatch. *gh_ops*/*local_repo_dir* are forwarded to
    :func:`~coord.merge_queue.apply_stacked_child_plan` — both exist for
    tests to inject fakes.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.branch_model import (  # noqa: PLC0415
        StackedParentStatus,
        parse_stacked_on,
        resolve_base_branch_for_issue_number,
        resolve_stacked_child_plan,
    )
    from coord.merge_queue import (  # noqa: PLC0415
        QueuedMerge,
        _stacked_parent_landed_live,
        apply_stacked_child_plan,
        merged_issue_keys,
    )
    from coord.models import effective_issue_number
    from coord.state import get_drive_queue_entry, update_drive_queue_entry

    _gh = gh_ops if gh_ops is not None else github_ops
    actions: list[str] = []
    pool = list(board.active) + list(board.completed)

    candidates: dict[tuple[str, int], Assignment] = {}
    for a in pool:
        if a.type not in WORK_LIKE_TYPES or not getattr(a, "stacked_on", None) or not a.branch:
            continue
        key = (a.repo_name, effective_issue_number(a))
        existing = candidates.get(key)
        if existing is None or (a.dispatched_at or 0.0) > (existing.dispatched_at or 0.0):
            candidates[key] = a

    own_merged = merged_issue_keys()

    for (repo_name, issue_number), work in candidates.items():
        if (repo_name, issue_number) in own_merged:
            # This row's own PR already merged (a previous tick's "land" or a
            # merge from outside this sweep) — nothing left to restack, land,
            # or unstack. Skip it rather than re-deriving a plan against a
            # branch that's already gone or ahead of its recorded parent sha.
            continue

        repo_cfg = config.repo(repo_name)
        if repo_cfg is None:
            continue

        try:
            row = get_drive_queue_entry(repo_name, issue_number)
        except Exception:  # noqa: BLE001 — best-effort read
            row = None
        # A drive-queue row that EXISTS is the authoritative current value,
        # even when its own `stacked_on` is empty — that's how a prior
        # successful land/unstack records "no longer stacked" (see the
        # `update_drive_queue_entry(..., stacked_on="")` call below). Falling
        # back to the Assignment's frozen dispatch-time value in that case
        # would re-derive the SAME land/unstack plan forever. Only fall back
        # to the Assignment when the row itself is missing.
        if row is not None:
            live_stacked_on = str(row.get("stacked_on") or "")
        else:
            live_stacked_on = work.stacked_on or ""
        parsed = parse_stacked_on(live_stacked_on)
        if parsed is None:
            continue

        merged = (parsed.repo, parsed.issue) in merged_issue_keys() or _stacked_parent_landed_live(
            parsed.repo, parsed.issue, board, gh_ops,
        )
        terminal_unmerged = False
        current_head_sha: str | None = None
        if not merged:
            parent_repo_cfg = config.repo(parsed.repo)
            parent_github = getattr(parent_repo_cfg, "github", None)
            if parent_github:
                try:
                    issue_state = _gh.get_issue_state(parent_github, parsed.issue)
                except Exception:  # noqa: BLE001 — fail open: unknown is "still open"
                    issue_state = None
                if issue_state == "closed":
                    terminal_unmerged = True
            if not terminal_unmerged and parent_github:
                parent_candidates = sorted(
                    (
                        a for a in pool
                        if a.repo_name == parsed.repo
                        and a.type in WORK_LIKE_TYPES
                        and effective_issue_number(a) == parsed.issue
                        and a.branch
                    ),
                    key=lambda a: a.dispatched_at or 0.0,
                )
                if parent_candidates:
                    latest_parent = parent_candidates[-1]
                    try:
                        current_head_sha = _gh.get_branch_sha(
                            parent_github, latest_parent.branch,
                        )
                    except Exception:  # noqa: BLE001
                        current_head_sha = None

        status = StackedParentStatus(
            merged=merged,
            terminal_unmerged=terminal_unmerged,
            current_head_sha=current_head_sha,
        )
        target_branch = resolve_base_branch_for_issue_number(
            repo_cfg, repo_cfg.github, issue_number,
        )
        plan = resolve_stacked_child_plan(
            stacked_on=live_stacked_on,
            repo_name=repo_name,
            target_branch=target_branch,
            status=status,
        )
        if plan is None:
            continue

        label = f"{repo_name}#{issue_number}"
        if dry_run:
            actions.append(f"{plan.action} {label} ({plan.reason}) [dry-run]")
            continue

        result = apply_stacked_child_plan(
            plan,
            assignment_id=work.assignment_id or "",
            repo_name=repo_name,
            repo_github=repo_cfg.github,
            branch=work.branch or "",
            board=board,
            config=config,
            gh_ops=gh_ops,
            local_repo_dir=local_repo_dir,
        )
        if result.ok:
            try:
                update_drive_queue_entry(
                    repo_name, issue_number, stacked_on=plan.new_stacked_on or "",
                )
            except Exception:  # noqa: BLE001 — best-effort: the rebase itself
                # already landed; a failed bookkeeping write only means the
                # next tick re-derives the SAME plan and re-applies it —
                # idempotent (the branch is already caught up), never wrong.
                pass
            actions.append(f"{plan.action} {label}: {result.detail}")
        elif result.conflict:
            entry = QueuedMerge(
                assignment_id=work.assignment_id or "",
                repo_name=repo_name,
                repo_github=repo_cfg.github,
                branch=work.branch or "",
                # The row's own base/milestone branch (always a real,
                # resolvable ref) — NOT `plan.new_base_ref`, which for a
                # "restack" plan is the parent's head SHA, not a branch.
                # `coord.conflict_fix`'s briefing interpolates this into
                # `git pull --rebase origin {target_branch}` and
                # `origin/{target_branch}...HEAD`, neither of which
                # resolves against a bare sha.
                target_branch=plan.target_branch,
                issue_number=issue_number,
                issue_title=getattr(work, "issue_title", "") or "",
                error=(
                    f"stacked-child rebase conflict ({plan.reason}): "
                    f"{result.detail}. This branch is STACKED on "
                    f"{plan.parent_repo}#{plan.parent_issue} — the required "
                    f"remedy is `git rebase --onto {plan.new_base_ref} "
                    f"{plan.old_parent_sha}`, dropping that parent's own "
                    "commits entirely rather than replaying them, NOT a "
                    "plain `git pull --rebase`. Resolve any conflict that "
                    "command itself produces, then continue with the "
                    "ordinary conflict-fix steps below (test, push)."
                ),
            )
            from coord.conflict_fix import dispatch_conflict_fix  # noqa: PLC0415

            dispatched = dispatch_conflict_fix(entry, board, config)
            if dispatched is not None:
                actions.append(
                    f"dispatched conflict-fix for {label}: stacked-child "
                    f"rebase conflicted ({plan.reason})"
                )
            else:
                actions.append(
                    f"could not dispatch conflict-fix for {label}: "
                    f"stacked-child rebase conflicted ({plan.reason}) and no "
                    "capable machine/agent was available"
                )
        else:
            actions.append(f"skip {label}: {result.detail}")

    return actions


def reconcile_board_merges(
    board: Board,
    config: Config,
    *,
    repo: str | None = None,
    issue: int | None = None,
    dry_run: bool = False,
    throttle_false_merge_audit: bool = False,
    skip_dormant_repos: bool = False,
    stacked_gh_ops=None,
    stacked_local_repo_dir=None,
) -> list[str]:
    """Reconcile done work assignments against git/GitHub reality.

    Two conservative sweeps, returning a list of human-readable action (and
    skip) strings:

    (a) #611/#1083 branch backfill — runs over ``status='done'`` rows whose
        ``type`` is in :data:`coord.models.WORK_LIKE_TYPES` (``work``,
        ``mock-author``, ``test-author``).  A remote interactive work session
        (or a headless ``test-author``/``mock-author`` session finalized by
        the #625 passive reconcile tick before its branch was known — #1083)
        can finish ``status=done`` with ``branch=None`` even though it pushed
        ``issue-{N}-*`` to origin, which greys the TUI Start review/test/merge
        buttons (they require a done work assignment WITH a branch) and makes
        ``coord pr <aid>`` refuse outright.  When exactly one remote branch
        matches ``issue-{N}-*`` for the issue, the branch is backfilled via
        :func:`state.update_assignment_branch`.  More than one candidate (or
        none) is left untouched and logged.  #1574: sweep (b) below now shares
        this same ``WORK_LIKE_TYPES`` scope (plus interactive merge sessions,
        #1110) — a landed branch is a landed branch regardless of which
        work-like type authored it; only ``type='review'`` (and other
        non-work-like types) stay out of scope for the terminal-merge check.

    (b) #609/#951 record out-of-band merges — work merged directly on GitHub,
        or a ``merge_queue`` row that drained without flipping the board, is
        never recorded as ``status='merged'`` so the TUI shows a grey merge
        box forever.  When :func:`github_ops.work_is_terminal` reports the
        issue closed OR the PR merged (fail-open), the row is flipped via
        :func:`state.mark_assignment_merged`.  ``work_is_terminal``'s
        issue-closed check needs **no branch**, so this still fires even when
        sweep (a)'s backfill couldn't resolve one (#951) — an unresolved
        branch must not block the issue-closed fast path.  Because every
        finished work assignment defaults to ``review_state='pending'``
        (reconcile's own Pass 1 sets it unconditionally so the review-dispatch
        loop can pick it up), flipping ``status`` alone leaves that ghost
        behind — the row keeps surfacing as "[awaiting review]" forever even
        though it's merged.  So this sweep also clears a lingering
        ``review_state='pending'`` via :func:`state.mark_work_review_settled`
        (#951), mirroring how sweep (e) below settles the sibling
        review/smoke/conflict-fix rows. This only reaches rows still carrying
        ``status='done'`` — a row whose ``status`` already flipped to
        ``'merged'`` in a *prior* reconcile run permanently drops out of this
        sweep's candidate list, so sweep (e) below also matches
        ``type='work' status='merged' review_state='pending'`` to catch those
        (#951 round 2).

    Both sweeps are **conservative**: they never act when uncertain and append a
    skip reason instead.  *repo* filters to a single local repo name.  When
    *dry_run* is True no writes happen (no ``state.update_*`` calls) — the
    actions list still describes what *would* change.  The board objects are
    mutated in place on a real run so a subsequent ``save_board`` agrees with
    the targeted DB writes.

    (This docstring predates sweeps (c)-(g), which grew this function well
    past "two" — see their own inline comments below for what each does.
    Sweep (h), #2639, is DETECTION-ONLY and never mutates the board: it flags
    a ``status='merged'`` row whose branch is still ahead of its base with no
    merged PR at its tip and content that genuinely differs from the base —
    the "already-corrupted rows are undetectable" gap the #2639 review named,
    catching a historical false ``status='merged'`` flip that predates this
    fix (or any future bug shaped like it) rather than leaving it invisible
    to every other diagnostic forever. See its own inline comment for the
    full methodology and false-positive guards.

    #2989 bounds sweep (h)'s candidate set — it used to select every
    ``merged`` work-like row in project history and re-probe all of them on
    the daemon's 30s tick (97% of a pass's ``gh`` calls). Set
    *throttle_false_merge_audit* to run that sweep at most hourly; the
    daemon tick does, a manual ``coord reconcile-merges`` deliberately does
    not. See the inline block above ``_false_merge_candidates``.

    #2994: *skip_dormant_repos* (also daemon-tick-only, also off for a
    manual ``coord reconcile-merges``) is threaded through to sweep (c),
    :func:`close_stale_prs` — see its own docstring — so a repo with no open
    assignment, no drive-queue entry, and no coord-authored open PR doesn't
    cost a ``list_open_prs`` call on every tick either.

    Sweep (b2), :func:`reconcile_stacked_children`, runs right after sweep
    (b) above — *stacked_gh_ops*/*stacked_local_repo_dir* are forwarded to
    it unchanged, for tests that need to inject fakes for that sweep's own
    live reads without touching every other sweep's defaults.)
    """
    from coord import github_ops, state  # noqa: PLC0415

    actions: list[str] = []
    terminal_cache: dict = {}
    # One remote-branch listing per repo, fetched lazily and reused.
    branches_by_repo: dict[str, set[str]] = {}

    candidates = [
        a
        for a in board.active + board.completed
        if (a.type in WORK_LIKE_TYPES or is_interactive_merge_session(a))
        and a.status == "done"
        and (repo is None or a.repo_name == repo)
        and (issue is None or a.issue_number == issue)
    ]

    for a in candidates:
        repo_cfg = config.repo(a.repo_name)
        if repo_cfg is None:
            actions.append(
                f"skip {a.assignment_id} ({a.repo_name} #{a.issue_number}): "
                "repo not in config"
            )
            continue

        # (a) #611/#1083 — backfill a missing branch from origin.
        if not a.branch:
            if repo_cfg.github not in branches_by_repo:
                branches_by_repo[repo_cfg.github] = (
                    github_ops.list_remote_branch_names(repo_cfg.github)
                )
            prefix = f"issue-{a.issue_number}-"
            matches = sorted(
                name
                for name in branches_by_repo[repo_cfg.github]
                if name.startswith(prefix)
            )
            if len(matches) == 1:
                branch = matches[0]
                actions.append(
                    f"backfill branch {a.assignment_id} "
                    f"({a.repo_name} #{a.issue_number}) -> {branch}"
                    + (" [dry-run]" if dry_run else "")
                )
                if not dry_run:
                    a.branch = branch
                    state.update_assignment_branch(a.assignment_id or "", branch)
            elif len(matches) > 1:
                actions.append(
                    f"skip backfill {a.assignment_id} "
                    f"({a.repo_name} #{a.issue_number}): "
                    f"{len(matches)} ambiguous branch candidates {matches}"
                )
                # #951: do NOT bail out here — a.branch is still None, but the
                # issue-closed fast path below needs no branch, so give it a
                # chance instead of stranding the row forever.
            else:
                actions.append(
                    f"skip backfill {a.assignment_id} "
                    f"({a.repo_name} #{a.issue_number}): "
                    f"no remote branch matching {prefix}*"
                )
                # #951: same — fall through rather than `continue`.

        # (b) #609/#951 — flip done work whose branch is merged on GitHub, OR
        # whose issue is closed even when no branch could be resolved above
        # (work_is_terminal's issue-closed check needs no branch).  #1083
        # originally scoped this to type='work' only — test-author rows were
        # added to `candidates` above for sweep (a)'s branch backfill alone,
        # with the merged/review-settled semantics here deliberately left
        # out of scope.  #1574: that scope limit meant a `type='test-author'`
        # row (every oracle-loop acceptance slice, and by the same token
        # `type='mock-author'`, #930 Gate A) could never reach `status=
        # 'merged'` no matter how completely its branch landed, since
        # `work_is_terminal` — branch/commit-scoped since #1150 — already
        # answers correctly for these rows too.  There's nothing pipeline-
        # specific about "this branch merged"; widened to the same
        # :data:`coord.models.WORK_LIKE_TYPES` set sweep (a) uses.  #1110:
        # interactive merge sessions (type='conflict-fix',
        # provider_name='claude-pty', review_of_assignment_id set — see
        # :func:`is_interactive_merge_session`) reach 'done' the same way work
        # sessions do, so they get the same terminal-detection sweep so the
        # auto-reaper can pick them up.  Automated #241 conflict-fix workers
        # are deliberately excluded (they never set provider_name='claude-pty').
        # `type='review'` rows never reach this point at all — they aren't in
        # `candidates` (sweep (a) above is also WORK_LIKE_TYPES-scoped).
        # #2639: a `test-author`/`mock-author` row's `issue_number` is always
        # the milestone's *tracking* issue (per-slice issue lives in
        # `for_issue_number`), never something this row's own branch
        # resolves — SEALED_PATH_AUTHOR_TYPES is the exact set for which
        # that's true (see CLOSES_ISSUE_TYPES/SEALED_PATH_AUTHOR_TYPES in
        # coord/models.py). Trusting `issue_is_closed` for those rows means
        # a tracking epic that's closed for most of its life (while slices
        # are still being authored against it) reports EVERY such row
        # terminal the instant the epic closes — regardless of whether this
        # row's own branch ever landed — silently evaporating the pushed
        # slice into `status='merged'` with nothing on GitHub to show for
        # it. Only `pr_is_merged` (branch/commit-scoped, #1150) may decide
        # for these rows; every other work-like type (chiefly `type='work'`,
        # where `issue_number` genuinely is the row's own deliverable) keeps
        # the #522 issue-closed fast path so a manually-closed issue still
        # retires it here. `trust_issue_closed_for` (coord/models.py) is the
        # single shared derivation of this — every other `work_is_terminal`
        # call site that can see a WORK_LIKE_TYPES row should use it too,
        # rather than re-deriving `type not in SEALED_PATH_AUTHOR_TYPES`.
        if (
            a.type in WORK_LIKE_TYPES or is_interactive_merge_session(a)
        ) and github_ops.work_is_terminal(
            repo_cfg.github,
            a.issue_number,
            a.branch,
            cache=terminal_cache,
            trust_issue_closed=trust_issue_closed_for(a.type),
        ):
            actions.append(
                f"mark merged {a.assignment_id} "
                f"({a.repo_name} #{a.issue_number}, {a.branch or 'no branch'})"
                + (" [dry-run]" if dry_run else "")
            )
            if not dry_run:
                a.status = "merged"
                state.mark_assignment_merged(a.assignment_id or "")
                # #951: mark_assignment_merged only flips status — clear a
                # lingering review_state='pending' ghost too, or the row keeps
                # showing "[awaiting review]" forever despite being merged.
                # #1574: kept ``type == "work"``-only (not widened to
                # WORK_LIKE_TYPES like the status flip above) — a
                # test-author/mock-author row's review_state is exactly what
                # sweep (f)'s #1180 wedged-review repair polices (a stray
                # review_state='done' with no real review behind it), and
                # settling it to 'done' here would immediately be flagged as
                # wedged and reset back to 'pending' by that sweep, an
                # unhelpful churn this fix doesn't need to introduce. Only
                # `is_interactive_merge_session` rows share sweep (b)'s
                # type='work' review-settle path, same as before #1574.
                if a.review_state == "pending" and (
                    a.type == "work" or is_interactive_merge_session(a)
                ):
                    a.review_state = "done"
                    state.mark_work_review_settled(a.assignment_id or "")

    # (b2) #4489 tranche 3 — keep every stacked row's branch tracking its
    # recorded parent: rebase it past the parent once the parent merges
    # (sweep (b) just above may have flipped that status=="merged" THIS
    # same pass), restack it onto a moved-but-still-open parent, or drop
    # its commits once the parent closes/is rejected without merging.
    # Runs for every repo (not filtered by *repo*/*issue* — a stacked
    # child can live in either), right after sweep (b) so a parent marked
    # merged this pass is already visible to it.
    actions.extend(
        reconcile_stacked_children(
            board, config,
            gh_ops=stacked_gh_ops,
            local_repo_dir=stacked_local_repo_dir,
            dry_run=dry_run,
        )
    )

    # (c) #721 — close open PRs whose work has already landed.
    actions.extend(
        close_stale_prs(
            config,
            board=board,
            repo=repo,
            issue=issue,
            dry_run=dry_run,
            skip_dormant_repos=skip_dormant_repos,
        )
    )

    # (d) #732 — prune stale merge_queue entries for closed issues / merged PRs.
    # Runs after the board sweeps so a just-marked-merged assignment doesn't
    # also appear as a pruned queue entry in the same reconcile run.
    # repo/issue filters don't apply here — we always scan the full queue, since
    # a stale entry affects every `coord merge` run regardless of --repo.
    from coord import merge_queue as mq  # noqa: PLC0415

    pruned = mq.prune_stale_queue_entries(dry_run=dry_run)
    for entry in pruned:
        actions.append(
            f"prune queue entry {entry.assignment_id} "
            f"({entry.repo_name} #{entry.issue_number}, state={entry.state})"
            + (" [dry-run]" if dry_run else "")
        )

    # (e) #894/#951 — settle sibling ghost rows for terminal issues.
    #
    # The #609 sweep (b) only processes type='work' status='done' rows, so it
    # misses three classes of lingering ghost rows for already-merged/closed issues:
    #
    #   * type=review/smoke/conflict-fix rows whose status='done' but
    #     review_state='pending' — the interactive-completion path
    #     (issue_store._update_local_state) sets review_state='pending' on ALL
    #     completed assignments so reconcile picks them up like claude -p workers.
    #     When the parent issue closes before that handoff fires, these rows
    #     surface as "awaiting review" in coord status / the TUI forever.
    #
    #   * status='advisory' rows (any type) — the #609 candidates filter requires
    #     status='done', so advisory rows are never reached.  They linger in the
    #     TUI's advisory view after the issue is terminal.
    #
    #   * type='work' rows whose status is ALREADY 'merged' but review_state is
    #     still 'pending' (#951) — once `mark_assignment_merged` (#609) flips a
    #     row's status to 'merged' (in this run's sweep (b) above, or in a prior
    #     reconcile run), it permanently drops out of sweep (b)'s
    #     status=='done' candidates list on every future pass, so a
    #     review_state='pending' ghost left on it (from #609 predating the
    #     review_state clear added above, or any other stale write) is never
    #     revisited. `state.mark_work_review_settled` already handles
    #     status='merged' rows fine (no status gate) — the gap was purely that
    #     reconcile() never called it for a row outside sweep (b)'s candidate
    #     set. This class fixes that: it directly matches the bug report's
    #     scenario of already-merged+closed issues stuck "awaiting review".
    #
    # This sweep is conservative and fail-open:
    #   - Only acts when work_is_terminal(...) is confirmed true.
    #   - Uses the terminal_cache populated by sweep (b) to avoid extra GH calls;
    #     falls back to a fresh check (still fail-open) for ghost rows whose issue
    #     wasn't processed in sweep (b) (e.g. work already merged in a prior run).
    #   - Respects the repo/issue filter so --repo/--issue scopes apply.
    #   - Terminality is keyed on issue_is_closed OR pr_is_merged — NOT branch
    #     ancestry, so rebase/squash merges with new SHAs are correctly handled.

    # Build a (repo_name, issue_number) → branch lookup from all work rows so
    # that sibling rows lacking a branch can still pass a branch to work_is_terminal
    # (enabling the pr_is_merged fast-path in addition to issue_is_closed).
    work_branch_for: dict[tuple[str, int], str | None] = {}
    for _a in board.active + board.completed:
        if _a.type == "work" and _a.issue_number is not None:
            key = (_a.repo_name, _a.issue_number)
            # Prefer a non-None branch; first seen wins (done rows come before
            # merged rows in board.completed, but any non-None branch is fine).
            if key not in work_branch_for or work_branch_for[key] is None:
                work_branch_for[key] = _a.branch

    # #2639: a parallel (repo_name, issue_number) → work-like `type` lookup,
    # scoped to WORK_LIKE_TYPES (unlike work_branch_for above, which is
    # deliberately "work"-only for its branch-fallback purpose). A
    # review/smoke/conflict-fix ghost sibling below inherits its
    # `issue_number` from the work row it was dispatched for — if THAT row
    # is test-author/mock-author, `issue_number` is the milestone's tracking
    # issue, not the sibling's own deliverable, even though the sibling's
    # own `a.type` is "review"/"smoke"/"conflict-fix" (not itself in
    # SEALED_PATH_AUTHOR_TYPES). Trusting a closed tracking epic for such a
    # sibling would settle it before the underlying slice ever really
    # landed.
    work_type_for: dict[tuple[str, int], str] = {}
    for _a in board.active + board.completed:
        if _a.type in WORK_LIKE_TYPES and _a.issue_number is not None:
            key = (_a.repo_name, _a.issue_number)
            if key not in work_type_for:
                work_type_for[key] = _a.type

    # Identify ghost sibling rows subject to this sweep.
    ghost_candidates = [
        a
        for a in board.active + board.completed
        if (
            (
                a.type in ("review", "smoke", "conflict-fix")
                and a.status == "done"
                and a.review_state == "pending"
            )
            or a.status == "advisory"
            # #2234/#3164: a refused_policy/refused_premise row is the same
            # "ghost sibling" shape as advisory above — a terminal,
            # zero-commit no-op that should auto-settle to `merged` once
            # GitHub confirms the issue went terminal, rather than sitting on
            # `refused_policy`/`refused_premise` forever.
            or a.status == "refused_policy"
            or a.status == "refused_premise"
            # #3931: same "ghost sibling" shape as refused_policy/
            # refused_premise above — a needs_decomposition row should
            # auto-settle to `merged` once GitHub confirms the issue went
            # terminal, rather than sitting on the board forever.
            or a.status == "needs_decomposition"
            or (
                a.type == "work"
                and a.status == "merged"
                and a.review_state == "pending"
            )
        )
        and (repo is None or a.repo_name == repo)
        and (issue is None or a.issue_number == issue)
    ]

    for a in ghost_candidates:
        repo_cfg = config.repo(a.repo_name)
        if repo_cfg is None:
            actions.append(
                f"skip settle {a.assignment_id} "
                f"({a.repo_name} #{a.issue_number}): repo not in config"
            )
            continue

        # Resolve the best available branch for the terminality probe.  The
        # sibling row itself may carry a branch; fall back to the work row's
        # branch so the pr_is_merged check fires even when the sibling has none.
        branch = a.branch or work_branch_for.get((a.repo_name, a.issue_number))

        # #2639: trust_issue_closed_for the underlying work-like row's type
        # (falling back to this sibling's own type when no work-like row is
        # on the board for the same issue) — see work_type_for above.
        _terminal_type = work_type_for.get((a.repo_name, a.issue_number), a.type)
        if not github_ops.work_is_terminal(
            repo_cfg.github,
            a.issue_number,
            branch,
            cache=terminal_cache,
            trust_issue_closed=trust_issue_closed_for(_terminal_type),
        ):
            continue  # Issue still live — leave this row alone.

        if a.status == "advisory":
            actions.append(
                f"settle advisory {a.assignment_id} "
                f"({a.repo_name} #{a.issue_number})"
                + (" [dry-run]" if dry_run else "")
            )
            if not dry_run:
                a.status = "merged"
                state.mark_advisory_settled(a.assignment_id or "")
        elif a.status == "refused_policy":
            # #2234: same settling as advisory above — once GitHub confirms
            # the issue went terminal, a refused_policy row auto-settles to
            # 'merged' rather than sitting on the board forever.
            actions.append(
                f"settle refused_policy {a.assignment_id} "
                f"({a.repo_name} #{a.issue_number})"
                + (" [dry-run]" if dry_run else "")
            )
            if not dry_run:
                a.status = "merged"
                state.mark_refused_policy_settled(a.assignment_id or "")
        elif a.status == "refused_premise":
            # #3164: same settling as refused_policy above — once GitHub
            # confirms the issue went terminal, a refused_premise row
            # auto-settles to 'merged' rather than sitting on the board
            # forever.
            actions.append(
                f"settle refused_premise {a.assignment_id} "
                f"({a.repo_name} #{a.issue_number})"
                + (" [dry-run]" if dry_run else "")
            )
            if not dry_run:
                a.status = "merged"
                state.mark_refused_premise_settled(a.assignment_id or "")
        elif a.status == "needs_decomposition":
            # #3931: same settling as refused_premise above — once GitHub
            # confirms the issue went terminal, a needs_decomposition row
            # auto-settles to 'merged' rather than sitting on the board
            # forever.
            actions.append(
                f"settle needs_decomposition {a.assignment_id} "
                f"({a.repo_name} #{a.issue_number})"
                + (" [dry-run]" if dry_run else "")
            )
            if not dry_run:
                a.status = "merged"
                state.mark_needs_decomposition_settled(a.assignment_id or "")
        elif a.type == "work":
            # #951: type=work, status=merged, review_state=pending — a row
            # that already fell out of sweep (b)'s status=='done' candidates
            # in a prior run (or earlier in this run) but still carries a
            # review_state ghost. status is already 'merged', so only the
            # review_state needs settling.
            actions.append(
                f"settle work review_state {a.assignment_id} "
                f"({a.repo_name} #{a.issue_number})"
                + (" [dry-run]" if dry_run else "")
            )
            if not dry_run:
                a.review_state = "done"
                state.mark_work_review_settled(a.assignment_id or "")
        else:
            # type=review/smoke/conflict-fix, status=done, review_state=pending
            actions.append(
                f"settle sibling {a.assignment_id} "
                f"({a.repo_name} #{a.issue_number}, type={a.type})"
                + (" [dry-run]" if dry_run else "")
            )
            if not dry_run:
                a.review_state = "done"
                state.mark_sibling_review_done(a.assignment_id or "")

    # (f) #1180 — un-wedge a test-author/mock-author row whose review_state
    # was stamped 'done' by a `work_is_terminal` false positive (pre-#1150:
    # test-author assignments carry issue_number = the milestone's *tracking*
    # issue — the JIT-slice aliasing convention, #1142/#1150 — so a tracking
    # issue with ANY historical merged PR could satisfy the then-issue-only
    # terminal check for an unrelated, still-open slice sharing that number).
    # #1150 fixed the check going forward (branch/commit-scoped) but did not
    # repair rows it had already corrupted: a row stuck at
    # review_state='done' with no verdict and no type='review' assignment
    # ever dispatched against its branch is invisible to
    # dispatch_pending_reviews (only review_state in (None, 'pending') is
    # eligible) AND to the merge gate (requires a real approved type='review'
    # row) — a permanent deadlock between the two subsystems. Reset
    # review_state -> 'pending' so the (now-fixed) auto-loop retries a real
    # review. This is safe even if the branch genuinely IS terminal by now:
    # the very next dispatch_pending_reviews pass re-checks
    # work_is_terminal (correctly branch-scoped post-#1150) and re-settles
    # the row.
    wedged_review_candidates = [
        a
        for a in board.active + board.completed
        if a.type in ("test-author", "mock-author")
        and a.review_state == "done"
        and a.review_verdict is None
        and a.branch
        and (repo is None or a.repo_name == repo)
        and (issue is None or a.issue_number == issue)
    ]
    for a in wedged_review_candidates:
        has_review = any(
            r.type == "review"
            and r.repo_name == a.repo_name
            and r.branch == a.branch
            # #1566: "finalizing" is a review row whose agent already
            # finished but whose verdict hasn't been parsed/posted by
            # `coord notify` yet — it must count as "has a review" here too,
            # or a review that lands on 'finalizing' the instant its
            # candidate check above resolves triggers a spurious "repair
            # wedged review_state ... done -> pending" and a duplicate
            # dispatch_pending_reviews pass while the first review is still
            # wrapping up.
            and r.status in ("done", "finalizing")
            for r in board.active + board.completed
        )
        if has_review:
            continue
        actions.append(
            f"repair wedged review_state {a.assignment_id} "
            f"({a.repo_name} #{a.issue_number}, branch={a.branch}): "
            "done -> pending (#1180)"
            + (" [dry-run]" if dry_run else "")
        )
        if not dry_run:
            a.review_state = "pending"
            state.reset_wedged_test_author_review(a.assignment_id or "")

    # (g) #1767 — drop drive escalations whose issue resolved out of band.
    #
    # `coord merge`'s success path (merge_queue.process()) dismisses the
    # escalation for the issue it just merged, but that only covers work
    # that landed *through* `coord merge`. Work merged directly on GitHub,
    # or closed without merging, never goes through that path — its
    # escalation (if any) would otherwise linger forever, since nothing
    # else ever clears one short of `coord escalate dismiss`. Measured on
    # the live board (#1767): four open escalations, three already stale —
    # PRs merged and issues closed days earlier, with the escalation the
    # only record that hadn't caught up.
    #
    # Conservative like every sweep above: only acts when `work_is_terminal`
    # confirms the issue closed or its PR merged, reusing `terminal_cache`
    # and the `work_branch_for` lookup built for sweep (e) so this costs no
    # extra `gh` calls for issues already resolved elsewhere in this run.
    # An escalation on a still-open, still-blocked issue is never touched,
    # no matter how old — age is not the signal, resolved state is.
    for _entry in state.list_drive_escalations(repo):
        _esc_repo = _entry.get("repo_name")
        _esc_issue = _entry.get("issue_number")
        if _esc_repo is None or _esc_issue is None:
            continue
        if issue is not None and _esc_issue != issue:
            continue
        _repo_cfg = config.repo(_esc_repo)
        if _repo_cfg is None:
            # Also filters out the drive-queue's own synthetic alert entry
            # (repo_name="(drive-queue)"), which isn't a real GitHub issue.
            continue
        _branch = work_branch_for.get((_esc_repo, _esc_issue))
        # #2639: an escalation can be raised against a test-author/
        # mock-author dispatch too (drive-queue milestone automation) —
        # reuse work_type_for so a closed tracking epic doesn't dismiss a
        # still-unresolved escalation.
        _esc_type = work_type_for.get((_esc_repo, _esc_issue), "work")
        if not github_ops.work_is_terminal(
            _repo_cfg.github,
            _esc_issue,
            _branch,
            cache=terminal_cache,
            trust_issue_closed=trust_issue_closed_for(_esc_type),
        ):
            continue
        actions.append(
            f"dismiss escalation {_esc_repo} #{_esc_issue}: "
            "issue resolved out of band (#1767)"
            + (" [dry-run]" if dry_run else "")
        )
        if not dry_run:
            state.dismiss_drive_escalation(_esc_repo, _esc_issue)

    # (h) #2639 second half — flag a `status='merged'` row that may never
    # actually have landed.
    #
    # THE GAP: before this fix, `work_is_terminal`'s issue-closed check could
    # flip a `status='merged'` row whose branch was NEVER actually merged
    # anywhere (a test-author/mock-author row booked against a closed
    # tracking epic — see sweep (b) above and #2639). Once flipped, the row
    # is invisible to every other diagnostic: `coord diagnose --stage review`
    # reads "review stage looks healthy", `coord diagnose --stage work` reads
    # "no work assignment", and `coord merge --dry-run` proposes nothing —
    # because all three trust `status='merged'` at face value. This sweep is
    # the one place that DOESN'T: it re-derives "did this actually land" from
    # git/GitHub reality for every already-`merged` row, the same way sweep
    # (b) does for `done` rows, so a historical mis-flip (from before this
    # fix existed, or from any other future bug shaped like it) doesn't stay
    # permanently invisible.
    #
    # DETECTION ONLY — this sweep NEVER mutates board state. Recovering a
    # falsely-merged row needs a human call (re-dispatch? was it actually
    # superseded? is the branch salvageable?) that this sweep cannot safely
    # make on its own; it only surfaces the row so an operator can decide.
    #
    # METHODOLOGY (from the live #2639 blast-radius sweep, 2026-08-23 — 67
    # branches checked, 3 flagged, 1 genuine casualty):
    #   1. Skip if the branch was deleted from origin — the dominant, benign
    #      case (merged + cleaned up the normal way).
    #   2. Skip if `pr_is_merged` confirms a merged PR at the branch's
    #      CURRENT tip (#1150, SHA-exact) — correctly tracked, nothing to see.
    #   3. Skip if the branch is 0 commits ahead of its resolved base branch
    #      — its content is already an ancestor of the base, just never had
    #      (or needed) its own PR. This is the sweep's own first false
    #      positive: `issue-2531-config-portal-project-repo-mapping`.
    #   4. Otherwise the branch carries commits neither `pr_is_merged` nor
    #      "already an ancestor" accounts for — but SHA identity alone is
    #      NOT proof of loss: a rebase, squash, different PR, or direct push
    #      can all land the exact same CONTENT under a different SHA (the
    #      sweep's second false positive: coord-portal's
    #      `issue-16-gate-a-...` — rebased to a new SHA, content identical).
    #      So compare CONTENT: fetch every file the branch's diff touches
    #      (bounded — `_FALSE_MERGE_AUDIT_MAX_FILES`) at both the branch's
    #      tip and the base branch's tip; if every one is byte-identical, the
    #      content already landed — not lost, skip. Only when at least one
    #      changed file's content actually differs is this flagged.
    #
    # Still imperfect (a legitimate LATER edit to the same file on the base
    # branch, unrelated to this branch's change, would also show up as
    # "differs" and get flagged) — deliberately conservative on outcome:
    # this is a FLAG for a human to check, exactly like the manual sweep this
    # automates, not a verdict. Fail-open at every layer: any fetch failure
    # skips that row/file rather than either flagging or clearing it.
    #
    # BOUNDING (#2989) — three mechanisms, applied in this order.  Before
    # them this sweep selected EVERY `merged` work-like row in the board:
    # 1,302 rows on the drive host, proportional to project history rather
    # than to work in flight, re-probed on the daemon's 30s tick.  Measured,
    # that was 1,304 of one pass's 1,346 `gh` invocations (97%), and the
    # generator behind the fleet-wide secondary rate limiting #2809/#2858/
    # #2934/#2977 all treated symptomatically.  (#2639 had already capped
    # the inner per-file loop — the wrong loop; the outer candidate set was
    # left unbounded.)
    #
    #   (1) CADENCE.  This detects a rare, non-urgent condition — a
    #       merged-marked row whose branch still differs from base, which is
    #       recovered by a human days later regardless.  Twice a minute is
    #       absurd for that.  The daemon tick passes
    #       `throttle_false_merge_audit=True` and the sweep then runs at most
    #       once an hour (~120x fewer passes on its own).  A manual `coord
    #       reconcile-merges` / `coord diagnose` never throttles: an operator
    #       who asked for a sweep gets one, deterministically.
    #   (2) TERMINAL MARKER.  A clean verdict is clean forever (branch
    #       deleted, merged PR at the tip, already an ancestor of base, or
    #       content byte-identical on base — none of those un-happen for a
    #       terminal row).  Persisting it (`state.mark_false_merge_audit_
    #       clean`) drops the row from the candidate list permanently, which
    #       makes the set proportional to *unaudited* merges — bounded by
    #       recent throughput, not project age.  This is the real fix, and
    #       the same discipline `coord.gate_snapshot`'s refresh already
    #       states ("merged history is never refreshed").
    #   (3) RECENCY CAP.  A backstop for the first pass after this ships (and
    #       for any board whose marker was lost): audit at most
    #       `_FALSE_MERGE_AUDIT_MAX_ROWS` rows per pass, newest first.  A
    #       false merge that has gone unnoticed for two months is not being
    #       caught by a 30-second sweep anyway; the older tail is simply
    #       drained over the following passes as newer rows get marked.
    #
    # An explicit `--issue N` bypasses (2) and (3) entirely: a targeted
    # re-audit must always re-probe, so a previously-cleared row stays
    # re-checkable by hand.  Nothing here changes what the sweep CONCLUDES,
    # only how many probes it takes to conclude it.
    _false_merge_targeted = issue is not None
    _run_false_merge_audit = True
    if throttle_false_merge_audit and not _false_merge_targeted:
        _last_run = state.get_false_merge_audit_last_run()
        if (time.time() - _last_run) < _FALSE_MERGE_AUDIT_MIN_INTERVAL_SECONDS:
            _run_false_merge_audit = False

    _false_merge_candidates: list[Assignment] = []
    if _run_false_merge_audit:
        _false_merge_candidates = [
            a
            for a in board.active + board.completed
            if a.status == "merged"
            and a.branch
            and (a.type in WORK_LIKE_TYPES or is_interactive_merge_session(a))
            and (repo is None or a.repo_name == repo)
            and (issue is None or a.issue_number == issue)
            # #2989: a row whose repo has no GitHub mapping is unprobeable —
            # drop it HERE rather than after the recency cap, so a pile of
            # orphaned rows (a repo since removed from coordinator.yml) can't
            # eat the cap's slots and starve the rows we can actually audit.
            and getattr(config.repo(a.repo_name), "github", None)
        ]
        if not _false_merge_targeted:
            _already_clean = state.load_false_merge_audit_clean()
            if _already_clean:
                _false_merge_candidates = [
                    a
                    for a in _false_merge_candidates
                    if a.assignment_id not in _already_clean
                ]
            if len(_false_merge_candidates) > _FALSE_MERGE_AUDIT_MAX_ROWS:
                _false_merge_candidates.sort(
                    key=lambda a: (a.finished_at or a.dispatched_at or 0.0),
                    reverse=True,
                )
                _false_merge_candidates = _false_merge_candidates[
                    :_FALSE_MERGE_AUDIT_MAX_ROWS
                ]

    if (
        _run_false_merge_audit
        and throttle_false_merge_audit
        and not _false_merge_targeted
        and not dry_run  # a dry-run must not consume the real run's turn
    ):
        # Stamp even when there was nothing to do — the point of the stamp is
        # "this sweep had its turn this hour", not "this sweep found work".
        state.set_false_merge_audit_last_run(time.time())

    if _false_merge_candidates:
        from coord.branch_model import resolve_base_branch_for_issue_number  # noqa: PLC0415

        _false_merge_milestone_cache: dict = {}
        # #2989 mechanism (3'): one ref lookup per DISTINCT (repo, branch)
        # per pass, not one per row.  Sibling rows legitimately share a
        # branch (a work row and its conflict-fix, a re-dispatch), which
        # measured 1.53x redundancy — ~453 wasted calls in a single pass.
        _false_merge_branch_cache: dict = {}
        _false_merge_confirmed_clean: list[str] = []
        for a in _false_merge_candidates:
            repo_cfg = config.repo(a.repo_name)
            if repo_cfg is None or not repo_cfg.github:
                continue
            try:
                if not github_ops.branch_exists_on_remote(
                    repo_cfg.github, a.branch, cache=_false_merge_branch_cache
                ):
                    # branch gone — presumed genuinely merged + cleaned up,
                    # and permanently so (#2989).
                    _false_merge_confirmed_clean.append(a.assignment_id)
                    continue
                if github_ops.pr_is_merged(repo_cfg.github, a.branch):
                    # correctly tracked: a merged PR sits at this exact tip
                    _false_merge_confirmed_clean.append(a.assignment_id)
                    continue
                base_branch = resolve_base_branch_for_issue_number(
                    repo_cfg,
                    repo_cfg.github,
                    a.issue_number,
                    cache=_false_merge_milestone_cache,
                )
                ahead = github_ops.branch_commits_ahead(
                    repo_cfg.github, base_branch, a.branch
                )
                if ahead is None:
                    # fail-open: the probe itself failed, so this row is NOT
                    # confirmed clean — re-probe it next pass (#2989).
                    continue
                if ahead == 0:
                    # already an ancestor of base: its content landed, and
                    # that is permanent (#2989).
                    _false_merge_confirmed_clean.append(a.assignment_id)
                    continue
                changed_files = github_ops.get_compare_files(
                    repo_cfg.github, base_branch, a.branch
                )
                if not changed_files:
                    continue  # can't confirm anything — fail open, re-probe
                content_differs = False
                differing_path = None
                for _path in changed_files[:_FALSE_MERGE_AUDIT_MAX_FILES]:
                    try:
                        branch_content = github_ops.get_repo_file(
                            repo_cfg.github, _path, a.branch
                        )
                    except RuntimeError:
                        continue  # file gone from the branch tip too — no signal
                    try:
                        base_content = github_ops.get_repo_file(
                            repo_cfg.github, _path, base_branch
                        )
                    except RuntimeError:
                        base_content = None  # never landed on base at all
                    if branch_content != base_content:
                        content_differs = True
                        differing_path = _path
                        break
                if not content_differs:
                    # verbatim on base already — rebase/squash, not lost, and
                    # a terminal row's content cannot un-land (#2989).
                    _false_merge_confirmed_clean.append(a.assignment_id)
                    continue
                actions.append(
                    f"POSSIBLY LOST (#2639): {a.assignment_id} "
                    f"({a.repo_name} #{a.issue_number}, branch={a.branch}) is "
                    f"status='merged' but is {ahead} commit(s) ahead of "
                    f"{base_branch} with no merged PR at its current tip, and "
                    f"{differing_path!r} differs from {base_branch}'s copy — "
                    "this sweep never auto-fixes; an operator should confirm "
                    "the branch's content genuinely never landed (check "
                    f"{differing_path!r}'s history on {base_branch}) before "
                    "deciding how to recover it (re-dispatch, manual PR, or "
                    "confirm it's a false positive and leave the row alone)"
                )
            except Exception as exc:  # noqa: BLE001 — detection-only, never
                # let one bad row's `gh` failure sink the whole sweep or
                # (worse) get treated as evidence either way.
                actions.append(
                    f"skip false-merge audit for {a.assignment_id} "
                    f"({a.repo_name} #{a.issue_number}): {exc}"
                )

        # #2989: persist the terminal marker once, at the end of the sweep —
        # one board_meta write per pass, not one per row.  Never on a
        # dry-run: `--dry-run` must not change what the next real pass does.
        if _false_merge_confirmed_clean and not dry_run:
            state.mark_false_merge_audit_clean(_false_merge_confirmed_clean)

    return actions
