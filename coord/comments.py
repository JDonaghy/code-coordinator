"""Format and parse coordinator-authored issue comments.

Comments are the message bus between the coordinator and human reviewers. They
need to be readable in GitHub's UI *and* parseable by future automation, so
each comment carries an HTML-comment marker with key=value metadata.

Marker grammar: `<!-- coord:event=<event> assignment=<id> ... -->`
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from itertools import zip_longest
from typing import Iterable

EVENT_BRIEFING = "briefing"
EVENT_COMPLETION = "completion"
EVENT_FAILURE = "failure"
EVENT_STUCK = "stuck"
EVENT_PLAN = "plan"
EVENT_ADVISORY = "advisory"
# #2234: a worker exited cleanly (exit_code 0), pushed 0 commits, AND its
# own final message cited a standing repo-rule prohibition (the #2195
# shape — a doc-only deliverable CLAUDE.md tells every worker to refuse).
# Modeled directly on EVENT_ADVISORY (same "0-commit clean exit" trigger)
# but deliberately distinct: an advisory needs a human to look and decide;
# a policy refusal already has its answer — retrying cannot change a rule
# that isn't going anywhere. Posting a separate event (rather than folding
# this into EVENT_ADVISORY) keeps the two legible on GitHub the same way
# `coord.agent.REFUSED_POLICY` keeps them distinct on the board.
EVENT_REFUSED_POLICY = "refused_policy"
# #3164: a SIBLING event to EVENT_REFUSED_POLICY above — a worker exited
# cleanly (exit_code 0), pushed 0 commits, AND its own final message showed
# it investigated the issue and found its stated premise false or its
# prerequisite unmet (the quadraui#812 shape), rather than citing a repo-rule
# prohibition. Kept as its own event (not folded into EVENT_REFUSED_POLICY)
# for the same reason that one is kept distinct from EVENT_ADVISORY: the
# operator remedy differs — re-scope/close the issue and audit dependents'
# `after=` edges, never a title retarget — and folding it in would print the
# wrong advice on GitHub, exactly the failure #3164 was filed to fix.
EVENT_REFUSED_PREMISE = "refused_premise"
# #3931: a THIRD sibling to EVENT_REFUSED_POLICY/EVENT_REFUSED_PREMISE above —
# a worker exited cleanly (exit_code 0), pushed 0 commits, and its own final
# message (or `WORK_OUTCOME: needs-decomposition` marker) concluded the issue
# itself needs epic decomposition rather than one leg of work. Kept as its
# own event for the same reason the other two are kept distinct: the operator
# remedy differs again — decompose into the proposed sub-issues and close or
# re-scope this one, never a title retarget or a prerequisite recheck.
EVENT_NEEDS_DECOMPOSITION = "needs_decomposition"
# #846: an assignment running past its wall-clock threshold, or thrashing
# through fix/review rounds without converging. Distinct from EVENT_STUCK
# (a worker self-reported STATUS/STUCK line) — this fires from time/round
# based detection, which also catches the "silently burned budget, looked
# productive the whole time" failure mode STUCK: lines miss (see #448).
EVENT_NEEDS_ATTENTION = "needs_attention"
# #1441: a pipeline row whose auto-loop TRANSITION already fired (a review
# completed, a fix completed) but which is now stuck on a precondition that
# landed too late for that one-shot reaction to see — e.g. a test verdict
# that arrives after the review it should have unblocked was already
# processed. Distinct from EVENT_NEEDS_ATTENTION (which watches *running*
# assignments for a wall-clock/convergence signal) — this watches *done*
# work chains for a downstream step that should have happened by now and
# didn't.
EVENT_STALLED = "stalled_pipeline"
# #2048: N consecutive BLOCKED verdicts from the cheap per-turn liveness
# auditor (coord/liveness_auditor.py). Distinct from EVENT_STUCK (self-
# reported) and EVENT_NEEDS_ATTENTION (wall-clock/round-count, no
# judgment) — this is an independent small-model *opinion* raised on a
# per-turn cadence, cheap enough to run continuously. Detection +
# surfacing only, exactly like EVENT_NEEDS_ATTENTION/EVENT_STALLED: never
# gates status/review_state/test_state.
EVENT_LIVENESS_STALL = "liveness_stall"
# #2536: a `running` row the fleet-wide sweep
# (`coord.diagnose.sweep_dead_running_rows`) confirmed dead via its own
# recorded machine's live status, found aged well past its own
# EVENT_NEEDS_ATTENTION wall-clock threshold, and auto-healed with the same
# non-destructive recovery `coord diagnose --reset` runs by hand — branch
# and commits preserved, stage re-dispatchable, and (as a side effect of the
# row leaving `running`) its repo's drive-queue concurrency slot freed.
# Unlike every other EVENT_* above, this one narrates an action ALREADY
# TAKEN, not only a finding.
EVENT_PHANTOM_HEALED = "phantom_row_healed"
# #2803: a work row wedged at `test_state='running'` well past its
# Test-stage child's own resolution (or well past `dispatch_smoke`'s own
# marker with no child ever found), auto-cleared by the fleet-wide
# `coord.diagnose.sweep_stuck_test_state_rows` watchdog. Distinct from
# EVENT_PHANTOM_HEALED — that sweep keys off the CHILD assignment's own
# liveness (`status='running'` + a confirmed-dead session); this one keys
# off a parent/child MISMATCH (the child already reached a terminal status,
# or was never created, while the parent's verdict marker never cleared) —
# the two are complementary, not overlapping. Like EVENT_PHANTOM_HEALED,
# this narrates an action ALREADY TAKEN, not only a finding.
EVENT_STUCK_TEST_STATE_HEALED = "stuck_test_state_healed"
# #2109: the merge-time verification note — coordinator-assembled facts
# (merge SHA, tests touched, Test/Review verdicts + machines, a harness-
# limits caveat, a manual spot-check pointer) posted on the issue the
# instant a `type="work"`-like entry merges. Distinct from every event
# above: those all narrate a PIPELINE condition (stuck, stalled, healed);
# this one exists so the richest account of a fix — today reachable only
# via `git show` on the worker's own commit message (see #2109's own
# issue body) — lands somewhere a human actually looks. Never worker-
# authored prose: every field is derived from board state or the diff
# (`coord.merge_queue._build_verification_comment`). Kept to exactly one
# comment per issue — a second merge on the same issue (fix-1/retry
# landing a second branch) UPDATES this comment in place
# (`coord.state.upsert_issue_comment`) rather than appending a duplicate.
EVENT_VERIFICATION = "verification"
# #3711: `coord issue close-wrong-repo` closes an issue whose fix belongs in
# a different repo, filing the replacement there and linking the two with
# this marker on the closing comment. Distinct from every event above: those
# all narrate pipeline/worker conditions on a SINGLE issue; this one records
# a cross-repo, cross-issue relationship (closed-here, refiled-there) so a
# future parser can resolve `target=`/`issue=` back to the new issue without
# re-scraping comment text.
EVENT_WRONG_REPO = "wrong_repo"
# #4286: a native-evidence leg's result — routed to a capability-matched
# host, ran the `mac-native` driver (launch + settle + capture, or the
# issue/repo's own spec steps) there, and either carries the resulting
# window capture(s) or names why none exist. Posted on BOTH the issue and
# the PR, on success as well as failure (#4284: the point is a human- and
# reviewer-visible picture, not a pass/fail gate by itself) — distinct from
# EVENT_VERIFICATION (that one narrates a MERGE; this narrates one native
# run, which can happen well before merge, and sometimes with nothing to
# merge at all when it comes back "no capable host").
EVENT_NATIVE_EVIDENCE = "native_evidence"


@dataclass
class CommentMarker:
    event: str
    fields: dict[str, str]


_MARKER_RE = re.compile(r"<!--\s*coord:(?P<body>[^>]*?)\s*-->")
_FIELD_RE = re.compile(r"(\w+)=(\S+)")

# ── Review-findings block ────────────────────────────────────────────────────
# The FULL review body, embedded in a completion comment under a parseable
# marker so a fix worker can recover it from the GitHub message bus on ANY
# machine (no shared DB required) — keyed by the review assignment id.
FINDINGS_BEGIN = "coord:review-findings"
FINDINGS_END = "coord:review-findings-end"


def format_findings_block(assignment_id: str, verdict: str | None, body: str) -> str:
    """Render the full review findings as a marked, GitHub-readable block."""
    v = f" verdict={verdict}" if verdict else ""
    return (
        f"<!-- {FINDINGS_BEGIN} assignment={assignment_id}{v} -->\n"
        f"### Review findings\n\n{body.strip()}\n"
        f"<!-- {FINDINGS_END} -->"
    )


def extract_findings_block(
    comment_body: str, assignment_id: str
) -> tuple[str | None, str] | None:
    """Return ``(verdict, body)`` from a comment carrying the marked findings
    block for ``assignment_id``, or ``None`` when absent.  ``verdict`` is read
    from the marker and may be ``None`` if it wasn't recorded."""
    pat = re.compile(
        r"<!--\s*" + re.escape(FINDINGS_BEGIN) + r"\s+assignment="
        + re.escape(assignment_id) + r"(?P<attrs>[^>]*)-->\s*(?P<body>.*?)\s*<!--\s*"
        + re.escape(FINDINGS_END) + r"\s*-->",
        re.DOTALL,
    )
    m = pat.search(comment_body or "")
    if not m:
        return None
    vm = re.search(r"verdict=(\S+)", m.group("attrs") or "")
    verdict = vm.group(1) if vm else None
    body = re.sub(r"^#+\s*Review findings\s*\n+", "", m.group("body").strip(), count=1)
    body = body.strip()
    if not body:
        return None
    return (verdict, body)


# ── Milestone Outcome Audit scorecard (#886 Phase 2) ────────────────────────
# The structured, versioned verdict from a `--audit-of` run (#885), embedded
# under a parseable marker so ANY machine can recover the full goal-by-goal
# JSON from the GitHub message bus alone — the same "no shared DB required"
# design as the review-findings block above.
AUDIT_BEGIN = "coord:audit-scorecard"
AUDIT_END = "coord:audit-scorecard-end"


def format_audit_scorecard(
    *,
    assignment_id: str,
    run_number: int,
    bottom_line: str,
    goals: list[dict],
    diff: dict[str, list[str]] | None = None,
) -> str:
    """Render a milestone-audit scorecard: a human-readable table + delta vs
    the prior run, with the raw goal JSON tucked in a collapsible section so
    a future agent (or `extract_audit_scorecard`) can recover it exactly."""

    def _cell(v: object) -> str:
        return str(v if v is not None else "").replace("|", "\\|").replace("\n", " ")

    table = ["| Goal | Before | After | Verdict | Evidence |", "|---|---|---|---|---|"]
    for g in goals:
        table.append(
            f"| {_cell(g.get('goal'))} | {_cell(g.get('metric_before'))} | "
            f"{_cell(g.get('metric_after'))} | {_cell(g.get('verdict'))} | "
            f"{_cell(g.get('evidence'))} |"
        )
    lines = [
        f"### Milestone outcome audit — run v{run_number}",
        f"<!-- {AUDIT_BEGIN} assignment={assignment_id} run={run_number} -->",
        "",
        f"**Bottom line:** {bottom_line or '(none provided)'}",
        "",
        *table,
    ]
    if diff and any(diff.get(k) for k in ("closed", "regressed", "still_open", "new")):
        lines.append("")
        lines.append(f"**Delta vs run v{run_number - 1}:**")
        if diff.get("closed"):
            lines.append(f"- ✅ closed: {', '.join(diff['closed'])}")
        if diff.get("regressed"):
            lines.append(f"- ⚠️ regressed: {', '.join(diff['regressed'])}")
        if diff.get("still_open"):
            lines.append(f"- still open: {', '.join(diff['still_open'])}")
        if diff.get("new"):
            lines.append(f"- new goals: {', '.join(diff['new'])}")
    lines.append("")
    lines.append("<details><summary>Structured verdict (JSON)</summary>")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(goals, indent=2))
    lines.append("```")
    lines.append("")
    lines.append("</details>")
    lines.append(f"<!-- {AUDIT_END} -->")
    return "\n".join(lines)


def extract_audit_scorecard(comment_body: str) -> dict | None:
    """Parse a marked audit scorecard back into
    ``{"assignment_id", "run_number", "bottom_line", "goals"}``, or ``None``
    if the comment carries no scorecard block. Round-trip counterpart to
    :func:`format_audit_scorecard`."""
    pat = re.compile(
        r"<!--\s*" + re.escape(AUDIT_BEGIN)
        + r"\s+assignment=(?P<aid>\S+)\s+run=(?P<run>\d+)\s*-->"
        r"(?P<body>.*?)<!--\s*" + re.escape(AUDIT_END) + r"\s*-->",
        re.DOTALL,
    )
    m = pat.search(comment_body or "")
    if not m:
        return None
    body = m.group("body")
    bl_m = re.search(r"\*\*Bottom line:\*\*\s*(.+)", body)
    bottom_line = bl_m.group(1).strip() if bl_m else ""
    json_m = re.search(r"```json\s*(\[.*?\])\s*```", body, re.DOTALL)
    try:
        goals = json.loads(json_m.group(1)) if json_m else []
    except (TypeError, ValueError):
        goals = []
    return {
        "assignment_id": m.group("aid"),
        "run_number": int(m.group("run")),
        "bottom_line": bottom_line,
        "goals": goals,
    }


def _marker(event: str, **fields: str | int | None) -> str:
    parts = [f"event={event}"]
    for k, v in fields.items():
        if v is None or v == "":
            continue
        parts.append(f"{k}={v}")
    return f"<!-- coord:{' '.join(parts)} -->"


def parse_marker(body: str) -> CommentMarker | None:
    """Return the first coord marker in a comment body, or None."""
    m = _MARKER_RE.search(body)
    if not m:
        return None
    raw = m.group("body")
    fields = dict(_FIELD_RE.findall(raw))
    event = fields.pop("event", "")
    if not event:
        return None
    return CommentMarker(event=event, fields=fields)


# ── Unified parse for durable storage (#873) ─────────────────────────────────
# coord.review posts a differently-shaped header — `<!-- coord:review
# verdict=... -->` (no `event=` token) — which parse_marker() above doesn't
# recognise (it requires `event=`). A self-contained regex is duplicated here
# rather than importing coord.review, to avoid a circular import: github_ops
# (the #873 capture-at-write choke point) needs coord.state, and coord.review
# already imports coord.github_ops.
_REVIEW_MARKER_RE = re.compile(r"<!--\s*coord:review\s+([^>]+?)\s*-->")


def parse_coord_comment_marker(body: str) -> dict[str, str | None] | None:
    """Unified marker parse across all coord comment grammars, for the
    ``issue_comments`` durable mirror (#873).

    Tries the generic ``coord:event=...`` marker first (covers
    briefing/completion/failure/stuck/plan/advisory/needs_attention), then
    falls back to the ``coord:review verdict=...`` header format used by
    posted review bodies. Returns ``{"event", "assignment_id", "machine",
    "verdict"}`` (any value may be ``None``), or ``None`` when *body* carries
    no recognisable coord marker at all.
    """
    marker = parse_marker(body)
    if marker is not None:
        return {
            "event": marker.event,
            "assignment_id": marker.fields.get("assignment"),
            "machine": marker.fields.get("machine"),
            "verdict": marker.fields.get("verdict"),
        }
    m = _REVIEW_MARKER_RE.search(body or "")
    if not m:
        return None
    fields = dict(_FIELD_RE.findall(m.group(1)))
    if "verdict" not in fields:
        return None
    return {
        "event": "review",
        "assignment_id": fields.get("assignment"),
        "machine": fields.get("reviewer"),
        "verdict": fields.get("verdict"),
    }


def _fmt_files(files: Iterable[str]) -> str:
    files = list(files)
    if not files:
        return "(unspecified)"
    return ", ".join(f"`{f}`" for f in files)


def _fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    m, s = divmod(seconds, 60)
    if m < 60:
        return f"{m}m {s}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def format_briefing(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    briefing: str,
    files_likely: Iterable[str] = (),
    do_not_touch: Iterable[tuple[str, str]] = (),
) -> str:
    """Build the issue comment posted when an assignment is dispatched.

    `do_not_touch` is a sequence of (file_path, reason) pairs describing files
    other workers are currently touching.
    """
    marker = _marker(
        EVENT_BRIEFING,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        issue=issue_number,
    )
    lines = [
        "## Coordinator Assignment",
        marker,
        f"**Machine:** {machine_name}",
        f"**Repo:** {repo_name}",
        f"**Files:** {_fmt_files(files_likely)}",
    ]
    dnt = list(do_not_touch)
    if dnt:
        rendered = ", ".join(f"`{path}` ({reason})" for path, reason in dnt)
        lines.append(f"**Do not touch:** {rendered}")
    else:
        lines.append("**Do not touch:** (nothing else in flight)")
    lines.append("")
    lines.append("### Briefing")
    lines.append(briefing.strip() or "(no briefing provided)")
    return "\n".join(lines)


def format_completion(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    exit_code: int,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    summary: str = "",
) -> str:
    marker = _marker(
        EVENT_COMPLETION,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        issue=issue_number,
        exit_code=exit_code,
    )
    lines = [
        "## Coordinator: Assignment Complete",
        marker,
        f"**Machine:** {machine_name}",
        f"**Status:** done",
        f"**Exit code:** {exit_code}",
        f"**Duration:** {_fmt_duration(duration_seconds)}",
    ]
    if log_path:
        lines.append(f"**Log:** `{log_path}`")
    if summary.strip():
        lines.append("")
        lines.append("### Summary")
        lines.append(summary.strip())
    return "\n".join(lines)


def format_stuck(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    stuck_message: str,
) -> str:
    marker = _marker(
        EVENT_STUCK,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
    )
    lines = [
        marker,
        f"## ⚠️ Worker STUCK",
        f"**Machine:** {machine_name}",
        f"**Assignment:** {assignment_id}",
        f"**Issue:** #{issue_number}",
        "",
        stuck_message.strip(),
        "",
        "The worker has stopped and is waiting for guidance. Use:",
        f"`coord resume-stuck {assignment_id} --guidance \"your answer here\"`",
    ]
    return "\n".join(lines)


def format_needs_attention(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    reason: str,
    detail: str,
) -> str:
    """Format a "needs attention" comment (#846) — a time/round-based signal
    that an assignment is running long or thrashing, distinct from a
    worker's self-reported ``STUCK:`` line.

    *reason* is ``"wall_clock"`` or ``"non_convergence"``; *detail* is a
    human-readable one-liner (e.g. "running 52m, threshold 45m" or
    "4 fix/review rounds without a green test + approved review").
    """
    marker = _marker(
        EVENT_NEEDS_ATTENTION,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        reason=reason,
    )
    lines = [
        marker,
        "## ⏱ Needs attention",
        f"**Machine:** {machine_name}",
        f"**Assignment:** {assignment_id}",
        f"**Issue:** #{issue_number}",
        f"**Reason:** {'Running too long' if reason == 'wall_clock' else 'Not converging'}",
        "",
        detail.strip(),
        "",
        "Detection + surfacing only — nothing was killed or reassigned. A "
        "human should take a look; use `coord log <id>` to see what it's "
        "doing, or `coord retry`/`coord stop` to intervene.",
    ]
    return "\n".join(lines)


def format_liveness_stall(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    consecutive_blocked: int,
) -> str:
    """Format a "liveness auditor" comment (#2048) — *consecutive_blocked*
    independent per-turn audits in a row judged this worker's latest turn
    as showing no progress toward the objective.

    This is a cheap small-model *opinion*, not a correctness check — it
    complements, and is deliberately weaker than, an adversarial review or
    the sealed oracle suite. See ``coord/liveness_auditor.py``'s module
    docstring.
    """
    marker = _marker(
        EVENT_LIVENESS_STALL,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        strikes=consecutive_blocked,
    )
    lines = [
        marker,
        "## 🐢 Liveness auditor: possible stall",
        f"**Machine:** {machine_name}",
        f"**Assignment:** {assignment_id}",
        f"**Issue:** #{issue_number}",
        f"**Consecutive BLOCKED verdicts:** {consecutive_blocked}",
        "",
        (
            "An independent, cheap small-model auditor judged this "
            "worker's last few turns as showing no progress toward the "
            "objective — repeating itself, confused, or spinning. It saw "
            "only the objective and each turn's own output, never the "
            "transcript or the worker's self-reported status."
        ),
        "",
        "This is a tripwire, not a verdict: nothing was killed, gated, or "
        "reassigned, and no board status changed. It runs continuously "
        "for pennies and is meant to be wrong sometimes — a human should "
        "take a look with `coord log <id>` and decide whether to "
        "intervene.",
    ]
    return "\n".join(lines)


def format_phantom_row_healed(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    stage: str,
    detail: str,
    action: str,
) -> str:
    """Format a "phantom row auto-healed" comment (#2536).

    Mirrors :func:`format_needs_attention`'s shape (same headings, same
    "detection ... human should look" register), with one deliberate
    difference: this one is posted AFTER the automatic, non-destructive
    ``coord diagnose --reset``-equivalent recovery already ran, not before
    it — *detail* explains what was confirmed (dead session, aged past
    threshold), *action* what was actually done.
    """
    marker = _marker(
        EVENT_PHANTOM_HEALED,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        stage=stage,
    )
    lines = [
        marker,
        "## 🩹 Phantom row auto-healed",
        f"**Machine:** {machine_name}",
        f"**Assignment:** {assignment_id}",
        f"**Issue:** #{issue_number}",
        f"**Stage:** {stage}",
        "",
        detail.strip(),
        "",
        f"**Action taken:** {action.strip()}",
        "",
        "This session's own recorded machine reported nothing active for "
        "it, and the row had already sat well past its own needs-attention "
        "threshold — the same phantom-row recovery `coord diagnose "
        "--reset` performs by hand ran automatically. The branch and any "
        "commits are preserved, the stage is re-dispatchable, and this "
        "repo's drive-queue slot is freed. If this looks wrong, `coord log "
        "<id>` / `coord diagnose <repo> <issue>` can confirm what happened.",
    ]
    return "\n".join(lines)


def format_stuck_test_state_healed(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    detail: str,
    action: str,
) -> str:
    """Format a "stuck test_state='running' auto-healed" comment (#2803).

    Mirrors :func:`format_phantom_row_healed`'s shape — this one is also
    posted AFTER the automatic, verdict-preserving recovery already ran
    (never *before*, and never a guess): *detail* names the actual Test-stage
    child and its terminal status (or its absence), *action* what was
    actually cleared. Deliberately narrates the row this closes the loop
    on — #2273's 240-minute deadline and `coord drive-queue diagnose`'s
    independent re-derivation both point away from the real cause, which is
    exactly the gap this comment exists to close.
    """
    marker = _marker(
        EVENT_STUCK_TEST_STATE_HEALED,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
    )
    lines = [
        marker,
        "## 🩺 Stuck Test-stage verdict auto-healed",
        f"**Machine:** {machine_name}",
        f"**Assignment:** {assignment_id}",
        f"**Issue:** #{issue_number}",
        "",
        detail.strip(),
        "",
        f"**Action taken:** {action.strip()}",
        "",
        "`test_state='running'` is meant to be transient, cleared by an "
        "inbound Test verdict. This row sat well past the ordinary "
        "propagation lag with its Test-stage child already resolved (or "
        "missing entirely) — a lost verdict write, not a lost worker. "
        "Nothing was fabricated: this only clears the stuck marker so the "
        "Test stage re-dispatches fresh (or, for a real Test-stage failure, "
        "records it exactly as a normal failed run would have). If this "
        "looks wrong, `coord log <id>` / `coord diagnose <repo> <issue> "
        "--stage test` can confirm what happened.",
    ]
    return "\n".join(lines)


_STALLED_REASON_LABELS = {
    "review_request_changes_no_fix": "Review requested changes, no fix dispatched",
    "review_done_no_verdict": "Review finished with no verdict ever captured (#812)",
    "done_no_review": "Work done, no review ever dispatched",
    "approved_not_queued": "Approved + tested, but not queued for merge",
    "merge_conflict_unresolved": "Merge entry stuck in CONFLICT, no fix attempted",
    "review_failed_no_verdict": "Review worker failed before producing a verdict",
    "merge_gate_checks_stale": (
        "Merge entry blocked solely on stale CI, no rebase attempted (#3349)"
    ),
}


def format_stalled_pipeline(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    reason: str,
    detail: str,
) -> str:
    """Format a "stalled pipeline row" comment (#1441).

    *reason* is one of ``"review_request_changes_no_fix"``,
    ``"done_no_review"``, ``"approved_not_queued"``,
    ``"merge_conflict_unresolved"``, ``"review_failed_no_verdict"``
    (#1584), or ``"merge_gate_checks_stale"`` (#3349); *detail* is a
    human-readable one-liner naming the unmet precondition.
    """
    marker = _marker(
        EVENT_STALLED,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        reason=reason,
    )
    label = _STALLED_REASON_LABELS.get(reason, reason)
    lines = [
        marker,
        "## 🧊 Pipeline row stalled",
        f"**Machine:** {machine_name}",
        f"**Assignment:** {assignment_id}",
        f"**Issue:** #{issue_number}",
        f"**Reason:** {label}",
        "",
        detail.strip(),
        "",
        "Detection + surfacing only — nothing was dispatched automatically. "
        "This row's auto-loop transition already fired once and won't fire "
        "again on its own; a human should look at `coord status` and "
        "decide whether to dispatch a fix/review manually or drop it with "
        "`coord backlog`.",
    ]
    return "\n".join(lines)


def format_stalled_pipeline_dispatch(
    *,
    assignment_id: str,
    repo_name: str,
    issue_number: int,
    reason: str,
    action_kind: str,
    action_detail: str,
) -> str:
    """Format the #1478 auto-dispatch outcome comment for a stalled row.

    Posted INSTEAD OF :func:`format_stalled_pipeline`'s diagnostic-only
    comment when ``pipeline.auto_dispatch_stalled`` is on and
    ``coord.notify.dispatch_stalled_pipeline_action`` actually dispatched
    something for this row — posting both would leave a directly
    contradictory "nothing was dispatched automatically" comment sitting
    right above this one on the same issue thread.
    """
    marker = _marker(
        EVENT_STALLED,
        assignment=assignment_id,
        repo=repo_name,
        reason=reason,
        auto_dispatch=action_kind,
    )
    label = _STALLED_REASON_LABELS.get(reason, reason)
    lines = [
        marker,
        "## ⚙️ Stalled pipeline row auto-dispatched",
        f"**Assignment:** {assignment_id}",
        f"**Issue:** #{issue_number}",
        f"**Stall reason:** {label}",
        f"**Action taken:** `{action_kind}`",
        "",
        action_detail.strip(),
        "",
        "The coordinator's stalled-pipeline sweep (#1478, "
        "`pipeline.auto_dispatch_stalled`) dispatched the action the "
        "original auto-loop transition would have taken. This is "
        "best-effort automation — check `coord status` if the outcome "
        "looks wrong.",
    ]
    return "\n".join(lines)


def format_failure(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    exit_code: int | None,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    error: str = "",
) -> str:
    marker = _marker(
        EVENT_FAILURE,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        issue=issue_number,
        exit_code=exit_code if exit_code is not None else "",
    )
    lines = [
        "## Coordinator: Assignment Failed",
        marker,
        f"**Machine:** {machine_name}",
        f"**Status:** failed",
        f"**Exit code:** {exit_code if exit_code is not None else '—'}",
        f"**Duration:** {_fmt_duration(duration_seconds)}",
    ]
    if log_path:
        lines.append(f"**Log:** `{log_path}`")
    if error.strip():
        lines.append("")
        lines.append("### Error")
        lines.append(error.strip())
    return "\n".join(lines)


def format_advisory(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    reason: str = "",
) -> str:
    """Format an advisory comment for a 0-commit clean exit.

    Distinct from both completion (no code was produced) and failure (the
    worker exited cleanly — exit_code 0 — so no error occurred).  Human
    review is needed to decide next steps.
    """
    marker = _marker(
        EVENT_ADVISORY,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        issue=issue_number,
    )
    lines = [
        "## Coordinator: Advisory — Worker Exited With 0 Commits",
        marker,
        f"**Machine:** {machine_name}",
        f"**Status:** advisory",
        f"**Duration:** {_fmt_duration(duration_seconds)}",
    ]
    if log_path:
        lines.append(f"**Log:** `{log_path}`")
    lines.append("")
    lines.append(
        "The worker exited cleanly (exit code 0) but pushed **no commits**. "
        "This typically means the feature was already implemented or no change "
        "was needed. Human review is required to decide the next step."
    )
    if reason.strip():
        lines.append("")
        lines.append("### Worker note")
        lines.append(reason.strip())
    return "\n".join(lines)


def format_refused_policy(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    reason: str = "",
) -> str:
    """Format a comment for a #2234 policy refusal — a 0-commit clean exit
    whose worker cited a standing repo-rule prohibition (e.g. "only the
    coordinator writes docs").

    Distinct from `format_advisory`: an advisory means "a human needs to
    look and decide"; this means "the worker already found the answer —
    retrying will reproduce the identical refusal, because the rule isn't
    going anywhere." No re-dispatch suggestion, and no ADVISORY framing —
    this names the routing decision (needs the coordinator) rather than
    presenting as an unresolved outcome.
    """
    marker = _marker(
        EVENT_REFUSED_POLICY,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        issue=issue_number,
    )
    lines = [
        "## Coordinator: Refused — Standing Repo-Rule Prohibition",
        marker,
        f"**Machine:** {machine_name}",
        "**Status:** refused_policy",
        f"**Duration:** {_fmt_duration(duration_seconds)}",
    ]
    if log_path:
        lines.append(f"**Log:** `{log_path}`")
    lines.append("")
    lines.append(
        "The worker exited cleanly (exit code 0) and pushed **no commits** "
        "because it correctly refused work that a standing repo rule (e.g. "
        "CLAUDE.md's \"only the coordinator writes docs\") prohibits it from "
        "doing. This is not a failure — retrying will reproduce the same "
        "refusal, since the rule it cited isn't going anywhere. Needs the "
        "coordinator: do the work directly, or re-scope the issue so its "
        "deliverable isn't coordinator-only."
    )
    if reason.strip():
        lines.append("")
        lines.append("### Worker note")
        lines.append(reason.strip())
    return "\n".join(lines)


def format_refused_premise(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    reason: str = "",
) -> str:
    """Format a comment for a #3164 premise refusal — a 0-commit clean exit
    whose worker investigated the issue and found its stated premise false
    or its prerequisite unmet.

    Mirrors `format_refused_policy` exactly except for the remedy: no title
    rewrite fixes a missing prerequisite, so this names re-scoping/closing
    the issue and auditing its dependents' `after=` edges instead.
    """
    marker = _marker(
        EVENT_REFUSED_PREMISE,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        issue=issue_number,
    )
    lines = [
        "## Coordinator: Refused — Issue Premise False Or Unmet",
        marker,
        f"**Machine:** {machine_name}",
        "**Status:** refused_premise",
        f"**Duration:** {_fmt_duration(duration_seconds)}",
    ]
    if log_path:
        lines.append(f"**Log:** `{log_path}`")
    lines.append("")
    lines.append(
        "The worker exited cleanly (exit code 0) and pushed **no commits** "
        "because it investigated the issue and found its stated premise "
        "false or its prerequisite unmet — no repo rule was involved, there "
        "is simply nothing correct to build yet. This is not a failure — "
        "retrying will reproduce the same refusal, since nothing about the "
        "premise has changed. Needs the coordinator: re-scope or close the "
        "issue (no title rewrite fixes this), and audit the `after=` edges "
        "of anything queued behind it."
    )
    if reason.strip():
        lines.append("")
        lines.append("### Worker note")
        lines.append(reason.strip())
    return "\n".join(lines)


def format_needs_decomposition(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    duration_seconds: float | None = None,
    log_path: str | None = None,
    reason: str = "",
) -> str:
    """Format a comment for a #3931 needs-decomposition outcome — a 0-commit
    clean exit whose worker concluded the issue itself needs epic
    decomposition rather than one leg of work.

    Mirrors `format_refused_premise`/`format_refused_policy` except for the
    remedy: this names decomposing the issue into the proposed sub-issues
    (carried in *reason*, the worker's own proposal) and closing or
    re-scoping this one — no title rewrite and no prerequisite recheck apply
    here.
    """
    marker = _marker(
        EVENT_NEEDS_DECOMPOSITION,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        issue=issue_number,
    )
    lines = [
        "## Coordinator: Needs Epic Decomposition",
        marker,
        f"**Machine:** {machine_name}",
        "**Status:** needs_decomposition",
        f"**Duration:** {_fmt_duration(duration_seconds)}",
    ]
    if log_path:
        lines.append(f"**Log:** `{log_path}`")
    lines.append("")
    lines.append(
        "The worker exited cleanly (exit code 0) and pushed **no commits** "
        "because it concluded this issue is too large for one leg and needs "
        "epic decomposition. This is not a failure — retrying will reproduce "
        "the same proposal, since the issue's scope hasn't changed. Needs "
        "the coordinator: decompose into the sub-issues proposed below (or "
        "re-scope this one), then dispatch the replacements normally."
    )
    if reason.strip():
        lines.append("")
        lines.append("### Proposed split")
        lines.append(reason.strip())
    return "\n".join(lines)


def format_plan(
    *,
    assignment_id: str,
    machine_name: str,
    repo_name: str,
    issue_number: int,
    plan: object,  # coord.plan_parser.WorkerPlan (untyped to avoid circular import)
    duration_seconds: float | None = None,
) -> str:
    """Build the issue comment posted when a plan-only assignment completes.

    *plan* should be a :class:`coord.plan_parser.WorkerPlan` instance, but the
    parameter is typed as ``object`` to avoid a circular import — callers that
    already have the dataclass can pass it directly.
    """
    marker = _marker(
        EVENT_PLAN,
        assignment=assignment_id,
        machine=machine_name,
        repo=repo_name,
        issue=issue_number,
    )
    lines = [
        "## Coordinator: Implementation Plan",
        marker,
        f"**Machine:** {machine_name}",
        f"**Duration:** {_fmt_duration(duration_seconds)}",
        "",
    ]

    plan_text: str = getattr(plan, "plan", "") or ""
    files_read: list[str] = getattr(plan, "files_read", []) or []
    files_modify: list[str] = getattr(plan, "files_modify", []) or []
    approach: str = getattr(plan, "approach", "") or ""
    risks: str = getattr(plan, "risks", "") or ""
    estimate: str = getattr(plan, "estimate", "") or ""

    if plan_text.strip():
        lines.append("### Summary")
        lines.append(plan_text.strip())
        lines.append("")

    if files_read:
        lines.append("### Files Read")
        lines.append(", ".join(f"`{f}`" for f in files_read))
        lines.append("")

    if files_modify:
        lines.append("### Files to Modify")
        lines.append(", ".join(f"`{f}`" for f in files_modify))
        lines.append("")

    if approach.strip():
        lines.append("### Approach")
        lines.append(approach.strip())
        lines.append("")

    if risks.strip():
        lines.append("### Risks")
        lines.append(risks.strip())
        lines.append("")

    if estimate.strip():
        lines.append("### Estimate")
        lines.append(estimate.strip())

    return "\n".join(lines)


# ── Verification note (#2109) ────────────────────────────────────────────────

_REPRO_HEADING_RE = re.compile(
    r"^#{1,6}\s*(?:Repro(?:duce|duction)?(?:\s+steps)?|Steps\s+to\s+reproduce)\b"
    r".*?\n(?P<body>.*?)(?=\n#{1,6}\s|\Z)",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)


def extract_repro_section(issue_body: str | None) -> str | None:
    """Pull the repro/reproduction section out of an issue body, or
    ``None`` when absent/blank.

    Recognises ``## Repro``, ``## Reproduction``, ``## Repro steps``,
    ``## Reproduce``, and ``## Steps to reproduce`` headings (#2109 review
    nit — real issue bodies vary more than the original fixtures assumed).

    Used by the #2109 verification note's manual spot-check section — the
    one piece of the note that is quoted, not derived, and quoted from the
    issue's OWN pre-fix text (never worker prose) so a human has concrete
    steps to re-check against, not a restatement of the fix.
    """
    if not issue_body:
        return None
    m = _REPRO_HEADING_RE.search(issue_body)
    if not m:
        return None
    body = m.group("body").strip()
    return body or None


_HARNESS_LIMIT_CAVEATS: dict[str, str] = {
    "gtk": (
        "This diff matched this repo's `gtk` capability rule. `GtkDriver` "
        "synthesises `UiEvent`s directly, so a passing GTK Test/Review leg "
        "does **not** exercise real GDK signal delivery, `EventController` "
        "wiring, IME/dead keys, or painted geometry at real DPI."
    ),
    "tui": (
        "This diff matched this repo's `tui` capability rule. `TestBackend` "
        "does not parse real ANSI/SGR sequences, so a passing TUI Test/"
        "Review leg does **not** confirm raw-mode input, real terminal "
        "rendering, or mouse-event delivery."
    ),
    "browser": (
        "This diff matched this repo's `browser` capability rule. A "
        "headless-browser Test leg exercises the DOM but not every real "
        "input path (native OS file pickers, drag-and-drop from outside "
        "the browser, platform IME) — treat it as a strong but incomplete "
        "proxy for a human driving the real UI."
    ),
}

DEFAULT_HARNESS_LIMIT_CAVEAT = (
    "No repo-specific harness-limits caveat is on file for the capability "
    "(if any) this diff's `smoke_tests.capability_rules` matched — a green "
    "Test/Review gate does not by itself prove every layer the change "
    "touches was actually exercised."
)


def harness_limits_caveat(matched_capabilities: Iterable[str]) -> str:
    """The standing #2109 caveat for the first of *matched_capabilities*
    (in order) this module has a caveat on file for, or
    :data:`DEFAULT_HARNESS_LIMIT_CAVEAT` when none match.

    *matched_capabilities* is expected to come straight out of
    ``coord.smoke.match_rules`` — the SAME `smoke_tests.capability_rules`
    matcher Test-stage routing already uses, never a second,
    independently-maintained file-pattern list (#2096, one question one
    answer).
    """
    for cap in matched_capabilities:
        caveat = _HARNESS_LIMIT_CAVEATS.get(cap)
        if caveat:
            return caveat
    return DEFAULT_HARNESS_LIMIT_CAVEAT


def format_verification(
    *,
    assignment_id: str,
    repo_name: str,
    issue_number: int,
    branch: str,
    merge_sha: str | None = None,
    pr_number: int | None = None,
    test_files: Iterable[str] = (),
    test_verdict: str | None = None,
    test_machine: str | None = None,
    review_verdict: str | None = None,
    review_machine: str | None = None,
    harness_caveat: str = DEFAULT_HARNESS_LIMIT_CAVEAT,
    repro: str | None = None,
) -> str:
    """Build the #2109 coordinator-assembled verification note.

    Every field here is a fact the coordinator already holds — a merge SHA,
    a diff-derived file list, a recorded gate verdict + the machine that
    produced it, a repo-config-derived caveat, a quote from the issue's own
    pre-fix ``## Repro`` section — never worker-authored prose. Posted (or
    updated in place, see ``coord.state.upsert_issue_comment``) by
    ``coord.merge_queue._maybe_post_verification`` the instant a merge
    lands.
    """
    marker = _marker(
        EVENT_VERIFICATION,
        assignment=assignment_id,
        repo=repo_name,
        issue=issue_number,
    )
    branch_line = f"**Branch:** `{branch}`"
    if pr_number is not None:
        branch_line += f" (PR #{pr_number})"
    test_files = list(test_files)
    lines = [
        "## 🔍 Coordinator: Verification note",
        marker,
        branch_line,
        f"**Merge commit:** `{merge_sha}`" if merge_sha else "**Merge commit:** (not recorded)",
        "",
        "### Tests added/changed",
        _fmt_files(test_files) if test_files else "(none detected in the diff)",
        "",
        "### Gate verdicts",
        (
            f"- **Test:** {test_verdict or '(no verdict recorded)'}"
            + (f" — ran on `{test_machine}`" if test_machine else "")
        ),
        (
            f"- **Review:** {review_verdict or '(no verdict recorded)'}"
            + (f" — ran on `{review_machine}`" if review_machine else "")
        ),
        "",
        "### Harness-limits caveat",
        harness_caveat,
        "",
        "### Manual spot-check",
        (
            repro.strip()
            if repro and repro.strip()
            else (
                f"No `## Repro` section found on issue #{issue_number} — "
                "check the issue body directly."
            )
        ),
        "",
        "_Assembled automatically by the coordinator from board state and "
        "the merged diff — not worker-authored._",
    ]
    return "\n".join(lines)


def format_native_evidence(
    *,
    assignment_id: str,
    capability: str,
    machine_name: str | None,
    tests: Iterable[dict] = (),
    capture_paths: Iterable[str] = (),
    capture_urls: Iterable[str | None] = (),
    unavailable_reason: str | None = None,
    routing_note: str | None = None,
) -> str:
    """Build the #4286 native-evidence comment.

    *tests* is the normalized ``{"id", "status", "message", ...}`` list
    :func:`coord.mac_native_driver.run_evidence_capture` (or the GTK/
    Windows equivalents) already produce — this never re-derives pass/fail
    from raw driver output, only formats what the driver itself verdicted.
    *capture_paths* are the on-disk PNG(s) a caller wrote from any
    ``capture_b64`` entries (mirrors :class:`coord.bugbash.BugFinding`'s
    own ``captures`` field — a path/description, never an inline upload;
    #3487 deliberately doesn't specify an artifact store, and this reuses
    that same convention rather than inventing a second one). *capture_urls*
    are linkable (``raw.githubusercontent.com``) URLs for the same captures,
    paired with *capture_paths* by position: an entry with a URL renders as
    an inline Markdown image so the PNG itself is visible on the PR/issue,
    and an entry whose URL is ``None`` (or missing, when *capture_urls* is
    shorter) falls back to its own bare path — one failed upload never
    hides that capture, nor any other. Pass *machine_name* and
    leave *tests*/*capture_paths*/*capture_urls* empty with
    *unavailable_reason* set when :func:`coord.dispatch.
    route_native_evidence_host` found no capable host at all (#4284's
    "park, don't merge, when the only thing missing is the native check"
    case) — the comment then names why, instead of silently omitting
    evidence a reviewer would otherwise expect to find here. *routing_note*
    is an optional one-line caveat — e.g. the host this leg was routed to
    versus the host that actually ran it — surfaced right under "Ran on"
    rather than silently reconciled.

    Posted on success as well as failure (#4284) — there is no verdict
    computed here at all, deliberately: this is evidence for a human (and
    the #4287 review gate) to look at, not a second pass/fail gate of its
    own.
    """
    tests = list(tests)
    capture_paths = list(capture_paths)
    capture_urls = list(capture_urls)
    marker = _marker(
        EVENT_NATIVE_EVIDENCE,
        assignment=assignment_id,
        capability=capability,
        machine=machine_name or "",
    )
    lines = [
        f"## 📸 Coordinator: Native evidence ({capability})",
        marker,
    ]
    if unavailable_reason:
        lines += [
            "**No capable host was available.**",
            "",
            unavailable_reason,
            "",
            "Parked — needs native evidence.",
        ]
        return "\n".join(lines)

    lines.append(f"**Ran on:** `{machine_name}`")
    if routing_note:
        lines.append(f"_{routing_note}_")
    lines.append("")
    if not tests:
        lines += [
            "**No structured result at all** — the native driver produced "
            "zero steps. A run with zero observed steps can never certify "
            "this artifact (#2096: unconfirmed success is a defect).",
        ]
    else:
        status_icon = {"pass": "✅", "fail": "❌", "unavailable": "⚠️"}
        lines.append("### Steps")
        for t in tests:
            status = str(t.get("status", "?"))
            icon = status_icon.get(status, "•")
            line = f"- {icon} `{t.get('id', '')}` — {status}"
            message = str(t.get("message", "") or "")
            if message:
                line += f": {message}"
            lines.append(line)

    captures = list(zip_longest(capture_paths, capture_urls))
    if captures:
        lines.append("")
        lines.append("### Window capture(s)")
        for path, url in captures:
            if url:
                lines.append(f"![native capture]({url})")
            elif path:
                lines.append(f"- `{path}` (not uploaded — on the capture host's disk only)")

    return "\n".join(lines)
