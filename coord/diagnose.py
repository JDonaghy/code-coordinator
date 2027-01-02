"""Per-stage "doctor": diagnose a pipeline stage, best-effort recover, and —
when recovery isn't possible — offer a non-destructive reset.

Pipeline stages routinely get into bad DB states with no clean UI recovery:
phantom ``running`` rows (board says running, no live session — #366), reviews
whose findings were silently dropped (#607), stale-but-live detached sessions
days old (#494/#370/#546), merged-but-grey boxes, orphaned worktrees.  This
module is the orchestration the TUI's "Diagnose & fix stage" action and the
``coord diagnose`` command call; it *composes* existing primitives rather than
reinventing them:

* :func:`coord.interactive.finalize_interactive_exit` — record a terminal state
  for a dead/phantom session (pushes commits, releases claim, prunes worktree).
* :func:`coord.interactive._review_findings_from_transcript` — the #617
  remote-aware transcript-floor that recovers a review's verdict + findings from
  the session's own host.
* :func:`coord.reconcile.reconcile_board_merges` — flip merged-but-grey work and
  backfill missing branches.

Design decisions (locked with the operator):

* **Reset is non-destructive**: it clears the stage's board rows, releases the
  claim, removes the orphaned worktree, and stops a live session — but NEVER
  deletes the feature branch.  ``origin/issue-<N>-*`` and its commits are
  preserved, so the stage re-dispatches fresh with the work intact.  (There is
  deliberately no branch-deletion code path in this module.)
* **Cleanup is scoped to the one issue**, not a fleet-wide sweep.
* **The issue-wide phantom-row scan never writes without ``--reset``** (#1658):
  ``diagnose_stage``'s targeted best-effort recovery of the STAGE the operator
  asked about may still write without ``--reset`` (that's the whole point of
  "best-effort recover"), but :func:`_cleanup_issue`'s sweep over the issue's
  OTHER rows only ever reports a finding + ``needs_reset=True`` unless
  ``--reset`` was passed. That sweep touches rows the operator did not ask
  about and did not get a tailored diagnosis for, so a wrong liveness read on
  it is pure collateral damage — see :func:`_session_state`'s note on why
  tmux-only liveness was itself wrong for headless workers.

The side-effecting steps are factored into small module-level helpers so the
orchestration in :func:`diagnose_stage` is unit-testable by monkeypatching them.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from coord.models import WORK_LIKE_TYPES

if TYPE_CHECKING:  # avoid import cycles / heavy imports at module load
    from coord.acceptance import ManifestData
    from coord.config import Config
    from coord.models import Assignment, Board, Machine

log = logging.getLogger(__name__)

# Stages the doctor understands.  Each maps to the assignment ``type`` that
# carries its state; ``test`` and ``merge`` are tracked on the *work* row
# (``test_state`` / ``status='merged'`` + the merge queue) rather than a
# dedicated assignment type.
STAGE_ASSIGNMENT_TYPES: dict[str, tuple[str, ...]] = {
    "plan": ("plan",),
    "work": ("work", "plan"),
    # #1180: a `type="test-author"`/`"mock-author"` completion carries its own
    # `review_state`/`review_verdict` (they're in WORK_LIKE_TYPES and go
    # through the same review chokepoint as `work`) but never spawns a
    # dedicated `type="review"` row when it's wedged — before this fix,
    # `coord diagnose --stage review` looked at `type="review"` rows only, so
    # a test-author row stuck at `review_state="done"` with no verdict and no
    # review assignment was invisible: the tool would report on whatever
    # unrelated `type="review"` row happened to share the tracking issue
    # number (false "stage looks healthy"/wrong-row confidence) instead of
    # flagging the real wedge.
    "review": ("review", "test-author", "mock-author"),
    # #3305: the Test-gate's own `test_state`/`test_reason` is written onto
    # whichever `WORK_LIKE_TYPES` row was actually dispatched to Test —
    # `dispatch_smoke`'s #3305 zero-commit gate blocks `mock-author`/
    # `test-author`/`epic-decompose` rows exactly like `work` rows (it's
    # scoped to all of `WORK_LIKE_TYPES`, not just `work`). Before this, an
    # operator running the gate's own recommended `coord diagnose --stage
    # test --reset` against one of those three types found no `("work",
    # "plan")` row for the issue, took the `latest is None` early return, and
    # reported `recovered=True` ("nothing wedged") without ever finding, let
    # alone clearing, the blocked row — a false "healthy" that left the row
    # stuck at `TEST_STATE_BLOCKED` forever. Widened to match the dispatch
    # side's own definition of "carries a test_state" instead of a narrower,
    # silently-inconsistent set.
    "test": ("plan", *sorted(WORK_LIKE_TYPES)),
    "merge": ("work", "plan"),
    # #2087: previously absent entirely — `--stage smoke` (or an implicit
    # `current_stage()` pick landing on a `type="smoke"` row, e.g. a Test
    # stage dispatched more recently than its parent `work` row) fell
    # straight into the "no diagnosis available" dead end below with no
    # recovery and no `--reset` path. Routed through the same work-like
    # recovery as `work`/`plan` (`diagnose_stage`'s per-stage dispatch and
    # `_do_reset` both fall back to that branch for any type not `review` or
    # `test`) — a smoke row is a one-shot session exactly like a work row.
    "smoke": ("smoke",),
}


@dataclass
class DiagnoseResult:
    """Outcome of a diagnose/recover/reset run for one stage of one issue."""

    repo_name: str
    issue_number: int
    stage: str
    findings: list[str] = field(default_factory=list)
    actions_taken: list[str] = field(default_factory=list)
    # True when the stage is healthy after this run (nothing was wrong, or the
    # problem was recovered).  False + needs_reset=True means "still wedged".
    recovered: bool = False
    # True when best-effort recovery could not clear the problem and the only
    # remaining option is a reset.
    needs_reset: bool = False
    # Always True for this module — reset keeps the branch.  Surfaced so the TUI
    # can promise "keeps branch + commits" in the confirm dialog.
    branch_preserved: bool = True
    # Whether a reset was actually performed this run.
    reset_performed: bool = False

    def to_json_dict(self) -> dict:
        """Return a JSON-serialisable dict of all DiagnoseResult fields.
        Used by ``coord diagnose --json`` and the daemon ``post_diagnose``
        handler (#935 Part C) so the TUI can parse findings/actions without
        scraping the human-readable output lines."""
        import dataclasses  # noqa: PLC0415 — lazy to avoid circular import risk
        return dataclasses.asdict(self)

    def summary_line(self) -> str:
        """The machine-readable trailer the TUI greps for (mirrors the
        ``coord:`` marker convention)."""
        return (
            f"DIAGNOSE_RESULT: stage={self.stage} "
            f"recovered={str(self.recovered).lower()} "
            f"needs_reset={str(self.needs_reset).lower()} "
            f"reset_performed={str(self.reset_performed).lower()} "
            f"actions={len(self.actions_taken)}"
        )


# ── #3202: Gate-A exempt-exposure surfacing ─────────────────────────────────


def gate_a_exempt_exposure_lines(
    milestone_number: int,
    manifest: "ManifestData",
    contract_text: str | None,
) -> list[str]:
    """Surfacing (#3202) of a milestone already carrying a Gate-A contract
    AND exempting one or more issues from the acceptance-slice gate — the
    state that let the format-converter ms-1 incident ship a
    contract-violating UI through Review, CI and unit tests, caught only by
    a human at the UAT gate.

    For a caller that has ALREADY fetched *manifest*/*contract_text* by some
    other means and just wants the lines to print (a future ``coord
    doctor`` per-milestone pass, once one exists — no fleet-wide milestone
    iteration exists to hang it off of today, so nothing calls this yet).
    ``coord gates`` (:func:`coord.gates.build_gate_report`) and the
    reviewer's briefing (``coord.review.build_review_briefing``) instead go
    through :func:`coord.acceptance.fetch_gate_a_exempt_warning`, which owns
    the manifest/contract FETCH those two need and isn't a fit for this
    function's "data already in hand" shape — but both paths bottom out in
    the exact same :func:`coord.acceptance.gate_a_exempt_exposure` /
    :func:`coord.acceptance.gate_a_exempt_warning` pair, so the wording can
    never drift between them.

    Returns ``[]`` when there's nothing to report (no manifest exemptions).
    Delegates the actual detection AND the wording to
    :func:`coord.acceptance.gate_a_exempt_exposure` /
    :func:`coord.acceptance.gate_a_exempt_warning` rather than re-deriving
    either here.
    """
    from coord.acceptance import gate_a_exempt_exposure, gate_a_exempt_warning  # noqa: PLC0415

    exposure = gate_a_exempt_exposure(milestone_number, manifest, contract_text)
    if exposure is None:
        return []
    return [gate_a_exempt_warning(exposure)]


# ── #3212: exempt-dependency surfacing ──────────────────────────────────────


def exempt_dependency_lines(
    manifest: "ManifestData",
    repo_github: str,
    *,
    issue_is_closed=None,
    artifact_root: "Path | None" = None,
) -> list[str]:
    """Surfacing (#3212) of every ``exempt:`` entry in *manifest* whose
    justification names another issue as covering it (``covered_by:``, or a
    plain entry's inline ``# ... #M`` comment) and that promise is unmet —
    sibling to :func:`gate_a_exempt_exposure_lines` above, same "caller
    already has the manifest in hand" shape (a future ``coord doctor``
    per-milestone pass; ``coord gates``/the reviewer's briefing instead go
    through :func:`coord.acceptance.fetch_exempt_dependency_warnings`, which
    owns the fetch this function doesn't need).

    Returns ``[]`` when *manifest* declares no dependencies at all. Delegates
    detection AND wording to :func:`coord.acceptance.verify_exempt_dependency`
    / :func:`coord.acceptance.unmet_exempt_dependency_warnings` rather than
    re-deriving either here — the same "never a second copy" discipline
    :func:`gate_a_exempt_exposure_lines` already documents for its own pair.
    """
    from coord.acceptance import (  # noqa: PLC0415
        unmet_exempt_dependency_warnings,
        verify_exempt_dependency,
    )

    if not manifest.exempt_deps:
        return []
    statuses = [
        verify_exempt_dependency(
            dep, repo_github, issue_is_closed=issue_is_closed, artifact_root=artifact_root,
        )
        for dep in manifest.exempt_deps.values()
    ]
    return unmet_exempt_dependency_warnings(statuses)


# ── stage / assignment resolution ───────────────────────────────────────────


def stage_assignments(
    board: "Board", repo_name: str, issue_number: int, stage: str
) -> list["Assignment"]:
    """All assignments for *issue_number* in *repo_name* matching *stage*,
    newest-dispatched first.  Mirrors the TUI's ``assignments_for_stage``."""
    types = STAGE_ASSIGNMENT_TYPES.get(stage, (stage,))
    rows = [
        a
        for a in (board.active + board.completed)
        if a.issue_number == issue_number
        and a.repo_name == repo_name
        and (a.type or "work") in types
    ]
    rows.sort(key=lambda a: (a.dispatched_at or 0.0), reverse=True)
    return rows


def _latest(assignments: list["Assignment"]) -> "Assignment | None":
    return assignments[0] if assignments else None


def _is_size_triage_row(assignment: "Assignment") -> bool:
    """#4427: whether *assignment* is a size-triage leg
    (:func:`coord.decomposition_chat.dispatch_size_triage_review`) rather
    than an ordinary code review. Both are dispatched with
    ``type="review"`` (#3975 — purely to reuse the agent's CLI-enforced
    read-only deny-list for that type), distinguished only by the
    ``"size-triage-"``-prefixed ``review_target`` sentinel
    (:func:`coord.decomposition_chat.is_size_triage_review_target`). A
    size-triage row never reviewed another assignment, so it carries no
    ``review_of_assignment_id`` FK and has no corresponding ``work``/
    ``plan`` row — the shape both :func:`_recover_review` and
    :func:`_do_reset` need to tell apart from a real review before
    reasoning about FKs or verdicts that don't apply to it."""
    from coord.decomposition_chat import is_size_triage_review_target  # noqa: PLC0415

    return assignment.type == "review" and is_size_triage_review_target(
        assignment.review_target
    )


def _size_triage_has_parseable_verdict(assignment: "Assignment", config: "Config") -> bool:
    """#4427: whether a terminal size-triage row (:func:`_is_size_triage_row`)
    produced a parseable verdict — the SAME observation
    ``enforce_preflight_guard``'s terminal-match branch (``dispatch.py``)
    makes before deciding ``triage_cleared``, so diagnose can never answer
    "is this leg dead?" differently than the guard that actually gates
    dispatch. Fetches the raw transcript and runs it through
    :func:`coord.decomposition_chat.parse_size_triage_response`; ``True``
    for any parseable verdict (PROCEED or SPLIT — both clear the guard),
    ``False`` when the log is unreachable or the response had no parseable
    ``SIZE_TRIAGE_VERDICT`` block. Read-only; safe during ``--dry-run``."""
    from coord.decomposition_chat import (  # noqa: PLC0415
        SizeTriageError,
        parse_size_triage_response,
    )
    from coord.notify import _fetch_raw_log_text_by_id  # noqa: PLC0415

    if not assignment.assignment_id:
        return False
    machine = _resolve_machine(config, assignment.machine_name)
    if machine is None:
        return False
    raw_log = _fetch_raw_log_text_by_id(assignment.assignment_id, None, machine.host)
    if raw_log is None:
        return False
    try:
        parse_size_triage_response(
            raw_log,
            repo_name=assignment.repo_name,
            issue_number=assignment.issue_number,
            issue_title=f"issue #{assignment.issue_number}",
        )
    except SizeTriageError:
        return False
    return True


def _flag_contradictory_failed(latest: "Assignment", res: DiagnoseResult) -> None:
    """#1451: flag a ``status='failed'`` work row whose own fields already
    prove it isn't — a passing test verdict and/or an approved review on a
    row that pushed a real branch is self-evidently not a failure.

    This is deliberately NOT based on ``exit_code``/``failure_reason`` being
    empty — those are empty on the overwhelming majority of legitimate
    ``failed`` rows too (a launch-failure ``failure_reason`` is the rare
    exception, and no current write path persists ``exit_code`` to the DB at
    all), so that pair is not a usable signal on its own. The reliable
    signal is a genuine contradiction: evidence of *success* recorded on a
    row the board calls failed.

    Best-effort and read-only — appends a finding only, no write. Detection,
    not correction: the fix is either ``coord report-result --assignment
    <id> --status done`` (interactive) or re-running the completing worker.
    """
    if latest.status != "failed":
        return
    contradictions: list[str] = []
    if latest.test_state == "passed":
        contradictions.append("test_state=passed")
    if latest.review_verdict == "approve":
        contradictions.append("review_verdict=approve")
    if not contradictions:
        return
    if not latest.branch:
        # No pushed branch to review/test at all — the "passed"/"approve"
        # values must be stale carry-over from a prior assignment row, not
        # evidence about *this* failed row. Don't flag without a branch.
        return
    res.findings.append(
        f"⚠ status='failed' contradicts its own fields ({', '.join(contradictions)}, "
        f"branch={latest.branch}) — looks like a phantom failure (#1451), not a "
        "real one. If the work is actually done, recover it with "
        f"`coord report-result --assignment {latest.assignment_id} --status done "
        '--summary "..."` (or re-run the completing worker if unsure).'
    )


def current_stage(board: "Board", repo_name: str, issue_number: int) -> str:
    """The stage of the most-recently-dispatched assignment for the issue
    (what ``coord diagnose <repo> <issue>`` targets when ``--stage`` is
    omitted).  Falls back to ``work`` when the issue has no assignments.

    #1083: previously coerced any assignment ``type`` this module doesn't
    recognize (e.g. ``test-author``, ``mock-author``, ``smoke``) to
    ``"work"`` — which then had ``diagnose_stage`` recover/report on
    whatever unrelated ``work``/``plan`` row happened to exist for the issue,
    *silently* presenting it as if it were a diagnosis of the real (ignored)
    assignment. Now the actual type is returned verbatim; ``diagnose_stage``
    explicitly reports "no diagnosis available" for types outside
    :data:`STAGE_ASSIGNMENT_TYPES` instead of guessing.
    """
    rows = [
        a
        for a in (board.active + board.completed)
        if a.issue_number == issue_number and a.repo_name == repo_name
    ]
    if not rows:
        return "work"
    newest = max(rows, key=lambda a: (a.dispatched_at or 0.0))
    return newest.type or "work"


# ── monkeypatchable side-effecting wrappers ─────────────────────────────────
#
# Each wraps an existing primitive and is replaced in unit tests so the
# orchestration can be exercised without touching git/tmux/the network.


def _resolve_machine(config: "Config", machine_name: str | None):
    if not machine_name:
        return None
    return next((m for m in config.machines if m.name == machine_name), None)


def _session_state(assignment: "Assignment", config: "Config") -> str:
    """``"live"`` | ``"dead"`` | ``"unknown"`` for *assignment*.

    Probes the assignment's machine (local tmux, or the remote host's tmux over
    ssh — same mechanism as ``coord reattach`` / the stale-session reaper).
    ``"unknown"`` when the machine can't be resolved or the probe errors, so the
    caller never finalizes on a false negative.

    #1658: tmux liveness alone is blind to HEADLESS workers. A headless
    assignment (the normal shape for a daemon-dispatched review/work — see
    ``AgentServer.assign``) runs as a plain subprocess tracked by the agent's
    own ``_assignments`` dict; it never has a tmux session at all, so
    ``tmux_session_alive`` reads "dead" for it unconditionally, regardless of
    whether the worker is still running. Before this fix, that false "dead"
    made every live headless assignment look like a phantom the instant
    ``coord diagnose`` looked at it — the incident this closes: a live review
    worker's row was finalized to ``failed`` mid-review. Now, when tmux says
    dead, the assignment's own agent ``/status`` is consulted before trusting
    that — the same seam :func:`coord.reconcile.reconcile_completed_assignments`
    uses to tell "still running" from "actually finished" — and a match in its
    ``active`` list is authoritative: the agent is the ground truth for its
    own subprocesses. An unreachable agent still returns "unknown" rather than
    "dead", preserving the never-finalize-on-a-probe-failure guarantee.
    """
    from coord.config import resolve_local_machine  # noqa: PLC0415
    from coord.interactive import (  # noqa: PLC0415
        TmuxHost,
        tmux_session_name,
        tmux_session_running,
    )

    if not assignment.assignment_id:
        return "unknown"
    machine = _resolve_machine(config, assignment.machine_name)
    ssh_target = None
    if machine is not None:
        resolved_local = resolve_local_machine(config)
        is_local = resolved_local is not None and resolved_local.name == machine.name
        if not is_local:
            ssh_target = machine.host
    elif assignment.machine_name:
        # machine_name set but unknown in config — can't probe safely.
        return "unknown"
    host = TmuxHost(ssh_target=ssh_target)
    sname = tmux_session_name(assignment.assignment_id)
    try:
        # #2541: tmux_session_running (alive AND pane not dead), not the
        # bare has-session check this used to make — remain-on-exit keeps
        # has-session True after ANY pane exit (clean success or crash)
        # until a reaper notices, so a bare check here would report a
        # crashed/finished --merge-of session as "live" and never fall
        # through to the agent cross-check below, undermining exactly the
        # diagnosability this probe exists for (#1658).
        if tmux_session_running(sname, host=host):
            return "live"
    except Exception:  # noqa: BLE001 — never let a probe error finalize a session
        return "unknown"

    # tmux says dead (or the assignment never had a tmux session at all — the
    # headless case). Consult the agent before trusting that.
    return _agent_liveness(assignment, machine)


def _agent_liveness(assignment: "Assignment", machine: "Machine | None") -> str:
    """``"dead"`` | ``"live"`` | ``"unknown"`` per the assignment's own agent
    ``/status`` — see :func:`_session_state`'s #1658 note for why this exists.
    ``machine`` is ``None`` when the assignment has no ``machine_name`` at all
    (rare) — treated as genuinely dead since there's nothing to probe."""
    if machine is None:
        return "dead"
    from coord.network import fetch_status  # noqa: PLC0415

    result = fetch_status(machine)
    if not result.ok or result.data is None:
        # Agent unreachable — don't trust tmux-dead alone, but don't claim
        # "live" either. Matches the "never finalize on a probe failure"
        # contract the rest of this module relies on.
        return "unknown"
    active = result.data.get("active") or []
    if any(isinstance(e, dict) and e.get("id") == assignment.assignment_id for e in active):
        return "live"
    return "dead"


def _confirm_dead_via_assignment_endpoint(
    assignment: "Assignment", machine: "Machine | None",
) -> str:
    """``"dead"`` | ``"live"`` | ``"unknown"`` — the ``sweep_dead_running_rows``
    heal's own cross-check against the owning agent's ``GET
    /assignments/<id>`` (#4141), asked right before a heal rather than
    trusted from :func:`_session_state`'s own ``/status``-based read alone.

    ``_agent_liveness`` above only ever consults ``/status``'s ``active``
    list — a snapshot of RUNNING/PENDING entries. An assignment that
    reaches a terminal state on the agent RIGHT AS this sweep runs (a real
    completion racing the heal — the #2870/#2985/#2986/#2991/#3007
    incidents) has already left that list by the time ``/status`` answers,
    so a bare match-in-active check reads it exactly like a row the agent
    has no memory of at all: "dead". ``/assignments/<id>`` answers the
    narrower question directly — this agent's own record for ONE id,
    whatever its status — so a completion the board hasn't reconciled yet
    shows up here as a live record (never "dead"), and only an id this
    agent genuinely has no memory of reads "dead".

    ``machine`` is ``None`` when the assignment has no ``machine_name`` at
    all — treated as dead, same as ``_agent_liveness``, since there is
    nothing to ask. Any network failure, non-200/404 response, or
    unparsable body reads "unknown" — never "dead" on a probe that didn't
    actually answer, matching this module's never-finalize-on-a-probe-
    failure contract.

    A bare ``404`` is not on its own proof of death: an agent that
    predates this route answers every unmatched path with Starlette's
    default plain-text ``404 Not Found`` (``agent_app.py`` installs no
    custom 404 handler), which is indistinguishable at the status-code
    level from this endpoint's own ``{"error": ...}`` "no such id" body.
    So a 404 only reads "dead" when the body actually parses as this
    endpoint's JSON error shape; a plain-text or unparsable 404 reads
    "unknown", same as any other probe that didn't really answer.
    """
    if machine is None:
        return "dead"
    import httpx  # noqa: PLC0415

    from coord.network import AGENT_PORT, DEFAULT_TIMEOUT  # noqa: PLC0415

    try:
        resp = httpx.get(
            f"http://{machine.host}:{AGENT_PORT}/assignments/{assignment.assignment_id}",
            timeout=DEFAULT_TIMEOUT,
        )
    except Exception:  # noqa: BLE001 — unreachable/timeout: unknown, never dead
        return "unknown"
    if resp.status_code == 404:
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001 — plain-text/unparsable: unknown, never dead
            return "unknown"
        if isinstance(data, dict) and "error" in data:
            return "dead"
        return "unknown"
    if resp.status_code != 200:
        return "unknown"
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001 — unparsable body: unknown, never dead
        return "unknown"
    if not isinstance(data, dict):
        return "unknown"
    return "live"


def _ssh_target_for(assignment: "Assignment", config: "Config") -> str | None:
    """The ssh host for *assignment*'s machine, or ``None`` when it's local."""
    from coord.config import resolve_local_machine  # noqa: PLC0415

    machine = _resolve_machine(config, assignment.machine_name)
    if machine is None:
        return None
    resolved_local = resolve_local_machine(config)
    if resolved_local is not None and resolved_local.name == machine.name:
        return None
    return machine.host


def _recover_review_findings(assignment: "Assignment", config: "Config") -> str | None:
    """Recover a review's verdict + findings from its session transcript and
    persist them through the durable seam (#617).  Returns the verdict on
    success, ``None`` when nothing was recoverable.  Read-only w.r.t. the
    session (safe to run even while it's live)."""
    from coord import issue_store  # noqa: PLC0415
    from coord.interactive import _review_findings_from_transcript  # noqa: PLC0415

    if not assignment.assignment_id:
        return None
    assignment_id: str = assignment.assignment_id
    ssh_target = _ssh_target_for(assignment, config)
    started_at = assignment.dispatched_at
    findings = _review_findings_from_transcript(
        assignment.issue_number,
        started_at,
        assignment_id=assignment_id,
        ssh_target=ssh_target,
    )
    if findings is None:
        return None
    repo_cfg = next((r for r in config.repos if r.name == assignment.repo_name), None)
    try:
        issue_store.post_result(
            issue_store.ResultRecord(
                assignment_id=assignment_id,
                machine_name=assignment.machine_name or "unknown",
                repo_name=assignment.repo_name,
                repo_github=(repo_cfg.github if repo_cfg else assignment.repo_name),
                issue_number=assignment.issue_number,
                status="done",
                verdict=findings.verdict,  # type: ignore[arg-type]
                summary="Findings recovered from the session transcript by coord diagnose.",
                findings_body=findings.body,
                branch=None,
            )
        )
    except RuntimeError as exc:
        # #990: the verdict was recovered from the transcript but couldn't be
        # durably persisted (retries exhausted / readback mismatch). Surface
        # this instead of letting it crash `coord diagnose` — the caller
        # treats a ``None`` return as "not recoverable" and reports
        # "re-review needed", which is the safe outcome here too since the
        # write did not actually land.
        import click  # noqa: PLC0415

        click.echo(
            f"  ⚠ recovered verdict {findings.verdict!r} from transcript for "
            f"{assignment.assignment_id} but failed to persist it: {exc}",
            err=True,
        )
        return None
    return findings.verdict


def _finalize_dead(assignment: "Assignment", config: "Config") -> str:
    """Finalize a dead/phantom session: record a terminal state, push any
    commits, release the claim, prune the worktree.  Returns a short status."""
    from coord.interactive import finalize_interactive_exit  # noqa: PLC0415
    from coord.state import COORD_DIR  # noqa: PLC0415

    machine = _resolve_machine(config, assignment.machine_name)
    repo_cfg = next((r for r in config.repos if r.name == assignment.repo_name), None)
    base = (repo_cfg.default_branch if repo_cfg else None) or "main"
    repo_github = repo_cfg.github if repo_cfg else assignment.repo_name
    repo_path = None
    if machine is not None and assignment.repo_name:
        from pathlib import Path  # noqa: PLC0415

        rp = machine.repo_path(assignment.repo_name)
        if rp:
            repo_path = str(Path(rp).expanduser())
    worktree = str(COORD_DIR / "worktrees" / (assignment.assignment_id or ""))
    fr = finalize_interactive_exit(
        assignment_id=assignment.assignment_id or "",
        repo_name=assignment.repo_name,
        repo_github=repo_github,
        issue_number=assignment.issue_number,
        machine_name=assignment.machine_name or "unknown",
        worktree_path=worktree if assignment.type in ("work", "plan") else None,
        base_branch=base,
        exit_code=0,
        started_at=assignment.dispatched_at,
        repo_path=repo_path,
        ssh_target=_ssh_target_for(assignment, config),
        # #1256: unconditional — restore_live_checkout_from_smoke_snapshot()
        # is a documented no-op unless a snapshot marker for this
        # assignment_id exists in repo_path's .git/ dir, so this is safe for
        # every assignment type, not just "smoke". `coord diagnose`'s
        # unfiltered dead-session sweep (_cleanup_issue) is one of the two
        # automated/operator-recovery paths (the other is
        # reap_stale_interactive_sessions) that exist specifically to handle
        # a session that died without a clean exit — exactly when a
        # --smoke-of session's live-checkout mutation needs reverting.
        smoke_repo_path=repo_path,
    )
    return fr.terminal_status or "finalized"


def _capture_cost_before_heal(assignment: "Assignment", config: "Config") -> None:
    """Best-effort cost/token capture for a row :func:`sweep_dead_running_rows`
    is about to finalize (#4140).

    A phantom row's session died without ever reaching a terminal
    ``claude -p`` ``result`` event — that silence is exactly why the row
    looked phantom in the first place — so the ordinary completion-time
    capture (``coord.notify.post_transition``'s ``_capture_cost``, reachable
    only from the live ``detect_transitions`` poll) never ran for it either.
    Left alone, :func:`_finalize_dead` would still mark the row terminal,
    and that terminal status is exactly what excludes it from every future
    ``coord backfill-cost`` candidate query too (``cost_capture_state``
    stays NULL, but nothing ever looks again) — so this is the one chance
    to recover whatever partial signal the log holds.

    Routes through :func:`coord.notify.capture_cost_and_tokens_for_assignment`
    — the same engine ``coord backfill-cost`` already uses, reached one call
    earlier — so a log killed before any `result` event still has its
    running per-turn token total (``coord.worker_events``' accumulation)
    persisted, which is enough for the reporting layer to estimate a cost
    instead of silently recording $0.

    Called BEFORE the finalize write, not after: best-effort and silent on
    any failure — a capture problem must never block the heal itself.
    """
    if not assignment.assignment_id:
        return
    from coord.notify import capture_cost_and_tokens_for_assignment  # noqa: PLC0415
    from coord.usage import LOGS_DIR  # noqa: PLC0415

    machine = _resolve_machine(config, assignment.machine_name)
    host = machine.host if machine is not None else None
    log_path = str(LOGS_DIR / f"{assignment.assignment_id}.log")
    try:
        capture_cost_and_tokens_for_assignment(
            assignment.assignment_id, log_path=log_path, host=host,
            provider_name=assignment.provider_name,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort; must not block the heal
        log.debug(
            "sweep_dead_running_rows: cost capture failed for %s: %s",
            assignment.assignment_id, exc,
        )


def _kill_session(assignment: "Assignment", config: "Config") -> bool:
    """Stop *assignment*'s live session, whichever shape it is, and confirm it
    actually stopped.  Used by reset to stop a live session before
    finalizing/deleting its row.

    #3223: a tmux ``kill-session`` alone is blind to HEADLESS workers. A
    headless assignment (``interactive=False`` — the ordinary shape of an
    auto-loop review/work leg) is a plain ``claude -p`` subprocess spawned
    directly by ``AgentServer.assign``; it never has a tmux session, so
    ``tmux kill-session`` targets a session that never existed, silently
    does nothing, and (pre-fix) still reported success. This now branches:
    an interactive tmux pane is killed via tmux as before; anything else is
    treated as headless and stopped through the agent's own
    ``POST /cancel/{id}`` — the same seam ``coord stop`` uses (there is
    exactly one way to ask "did this assignment get cancelled", not two
    implementations that could disagree).

    Returns True only when a fresh liveness re-probe, taken AFTER the stop
    attempt, confirms the session is actually gone (#2096) — never from the
    mere absence of an exception. Callers gating a destructive action (e.g.
    deleting the only board row `coord stop` can find the assignment by)
    must treat False as "did not stop, do not proceed."
    """
    import subprocess  # noqa: PLC0415

    from coord.interactive import (  # noqa: PLC0415
        TmuxHost,
        tmux_session_name,
        tmux_session_running,
    )

    if not assignment.assignment_id:
        return False
    host = TmuxHost(ssh_target=_ssh_target_for(assignment, config))
    sname = tmux_session_name(assignment.assignment_id)

    try:
        was_tmux_live = tmux_session_running(sname, host=host)
    except Exception:  # noqa: BLE001 — probe error; fall through to the
        # headless branch rather than claim a tmux session that may or may
        # not exist — the agent cross-check below is the authoritative one
        # for anything tmux can't positively confirm.
        was_tmux_live = False

    if was_tmux_live:
        try:
            subprocess.run(
                host.cmd(["kill-session", "-t", sname]),
                capture_output=True,
                timeout=20,
            )
        except Exception as exc:  # noqa: BLE001 — best-effort; the re-probe below is the real verdict
            log.warning("tmux kill-session failed for %s: %s", assignment.assignment_id, exc)
        try:
            return not tmux_session_running(sname, host=host)
        except Exception as exc:  # noqa: BLE001 — can't confirm; don't claim success
            log.warning(
                "could not re-probe tmux session %s after kill: %s", sname, exc
            )
            return False

    # No tmux session at all — the headless shape (#3223). The only seam
    # that can reach it is the agent's own POST /cancel/{id}.
    machine = _resolve_machine(config, assignment.machine_name)
    if machine is None:
        log.warning(
            "cannot stop headless assignment %s: machine %r not in config",
            assignment.assignment_id, assignment.machine_name,
        )
        return False
    from coord.network import cancel_assignment  # noqa: PLC0415

    result = cancel_assignment(machine, assignment.assignment_id)
    if not result.ok:
        log.warning(
            "agent cancel failed for headless assignment %s on %s: %s",
            assignment.assignment_id, machine.name, result.error,
        )
    return result.ok


def _reconcile_issue_merges(
    board: "Board", config: "Config", repo_name: str, issue_number: int, *, dry_run: bool
) -> list[str]:
    """Run the merge reconcile sweep scoped to one issue (branch backfill +
    out-of-band-merge detection)."""
    from coord.reconcile import reconcile_board_merges  # noqa: PLC0415

    return reconcile_board_merges(
        board, config, repo=repo_name, issue=issue_number, dry_run=dry_run
    )


def _mark_terminal(assignment: "Assignment", config: "Config") -> None:
    """Best-effort terminal write via the issue_store seam — the fallback used
    only when :func:`_finalize_dead` itself raised.  Records a failed completion
    so the phantom row leaves ``running`` and persists to the canonical DB
    WITHOUT relying on ``save_board`` (which the diagnose path deliberately does
    not call — it would clobber the seam writes with a stale snapshot)."""
    from coord import issue_store  # noqa: PLC0415

    if not assignment.assignment_id:
        return
    repo_cfg = next((r for r in config.repos if r.name == assignment.repo_name), None)
    try:
        issue_store.post_completion(
            issue_store.CompletionRecord(
                assignment_id=assignment.assignment_id,
                machine_name=assignment.machine_name or "unknown",
                repo_name=assignment.repo_name,
                repo_github=(repo_cfg.github if repo_cfg else assignment.repo_name),
                issue_number=assignment.issue_number,
                exit_code=1,  # → failed terminal state (out of 'running')
                commits_ahead=0,
                branch=assignment.branch,
            )
        )
    except Exception:  # noqa: BLE001 — fallback of a fallback; leave the phantom
        pass


def _downgrade_empty_branch_done(assignment: "Assignment", config: "Config") -> str:
    """#1155: flip a wedged ``done``-with-empty-branch work row to ``advisory``
    via the issue_store seam (same seam :func:`_mark_terminal` uses for its
    own fallback write).  A ``done`` row with no branch has nothing to review
    — it must not sit in the Pipeline masquerading as reviewable work.
    Best-effort: on failure the row is left as-is and the caller's finding
    still surfaces the problem to the operator."""
    from coord import issue_store  # noqa: PLC0415

    if not assignment.assignment_id:
        return "skipped (no assignment_id)"
    repo_cfg = next((r for r in config.repos if r.name == assignment.repo_name), None)
    try:
        outcome = issue_store.post_completion(
            issue_store.CompletionRecord(
                assignment_id=assignment.assignment_id,
                machine_name=assignment.machine_name or "unknown",
                repo_name=assignment.repo_name,
                repo_github=(repo_cfg.github if repo_cfg else assignment.repo_name),
                issue_number=assignment.issue_number,
                exit_code=0,
                commits_ahead=0,  # → advisory terminal state (the #448 shape)
                branch=assignment.branch,
            )
        )
        return outcome.status
    except Exception as exc:  # noqa: BLE001 — best-effort recovery
        return f"failed ({exc})"


# ── orchestration ───────────────────────────────────────────────────────────


def diagnose_stage(
    board: "Board",
    config: "Config",
    repo_name: str,
    issue_number: int,
    stage: str,
    *,
    reset: bool = False,
    dry_run: bool = False,
) -> DiagnoseResult:
    """Diagnose *stage* of *repo_name* #*issue_number*; best-effort recover;
    always reconcile this issue's DB; optionally reset (non-destructive).

    Returns a :class:`DiagnoseResult`.  Board mutations happen on the board
    passed in; the caller is responsible for persisting it (the CLI/daemon do
    so after this returns) — consistent with ``reconcile_board_merges``.
    """
    res = DiagnoseResult(repo_name=repo_name, issue_number=issue_number, stage=stage)

    # #1083: `stage` came either from an explicit `--stage` or from
    # `current_stage()`'s newest-assignment lookup. `current_stage()` now
    # surfaces a non-standard assignment type (e.g. "test-author",
    # "mock-author", "smoke") verbatim instead of silently mapping it to
    # "work" — so a type this module has no recovery logic for lands here as
    # `stage` rather than being guessed at. Report that plainly instead of
    # running `_recover_work_like` against it (which was never validated for
    # these types) or, worse, silently returning an unrelated `work`/`plan`
    # row's status as if it were this stage's diagnosis (the bug reported in
    # #1083: `coord diagnose` picked an unrelated, already-merged assignment
    # instead of flagging the real problem).
    if stage not in STAGE_ASSIGNMENT_TYPES:
        assignments = stage_assignments(board, repo_name, issue_number, stage)
        latest = _latest(assignments)
        known = ", ".join(sorted(STAGE_ASSIGNMENT_TYPES))
        if latest is None:
            res.findings.append(
                f"no diagnosis available for assignment type {stage!r} — "
                f"coord diagnose only understands: {known} (and no {stage!r} "
                f"assignment exists for #{issue_number} either)"
            )
        else:
            res.findings.append(
                f"no diagnosis available for assignment type {stage!r} — "
                f"coord diagnose only understands: {known}. Latest {stage!r} "
                f"assignment: {latest.assignment_id} status={latest.status} "
                f"branch={latest.branch or '(none)'} machine={latest.machine_name}"
            )
        res.recovered = False
        res.needs_reset = False
        return res

    assignments = stage_assignments(board, repo_name, issue_number, stage)
    latest = _latest(assignments)

    if latest is None:
        # #3383: a `review_claims` row held for a work assignment with ZERO
        # review/test-author/mock-author rows (never dispatched, or all
        # deleted) is unreachable from `_recover_review` below — that
        # function only ever runs once `latest` above is non-None. Before
        # this, `--stage review` hit this exact branch and reported the
        # stage healthy while `dispatch_review` was permanently wedged
        # behind the leaked claim (#3206's failure one state earlier — see
        # `_leaked_review_claim_without_row`'s docstring). Checked BEFORE
        # the "no review assignment" finding below, on claim state rather
        # than on row existence, exactly as #3206 already does once a row
        # exists.
        if stage == "review" and _leaked_review_claim_without_row(
            board, repo_name, issue_number, res, reset=reset, dry_run=dry_run,
        ):
            _cleanup_issue(board, config, repo_name, issue_number, res, dry_run=dry_run, reset=reset)
            return res
        res.findings.append(f"no {stage} assignment on the board for #{issue_number}")
        res.recovered = True  # nothing wedged
        # Still run the issue-wide cleanup below.
        _cleanup_issue(board, config, repo_name, issue_number, res, dry_run=dry_run, reset=reset)
        return res

    # The stage step owns *latest*; record it so the issue-wide cleanup pass
    # doesn't re-finalize the same row (finalize writes the DB, not this
    # in-memory board row, so its status would still read "running" here).
    handled = {latest.assignment_id} if latest.assignment_id else set()

    state = _session_state(latest, config)
    res.findings.append(
        f"{stage}: latest={latest.assignment_id} status={latest.status} "
        f"session={state} machine={latest.machine_name}"
    )
    if stage in ("work", "test", "merge"):
        _flag_contradictory_failed(latest, res)

    # #2087: a `running`/`pending` row naming a machine that isn't a
    # configured machine can never be probed — `_session_state` above
    # already returns "unknown" for exactly that reason ("machine_name set
    # but unknown in config — can't probe safely"). Before this,
    # every stage's best-effort recovery below had no branch for
    # state=="unknown", so it fell through to that recovery function's own
    # "stage looks healthy" catch-all — the textbook phantom `coord
    # diagnose` exists to find, reported as fine (the exact `work-repro`
    # shape: `machine=laptop`, `status=running` for 9h, "stage looks
    # healthy"). Flag it here, uniformly across every stage, BEFORE any
    # stage-specific recovery gets a chance to fall through to its healthy
    # catch-all — and reuse the existing non-destructive `--reset` path
    # (branch/commits always preserved) as the supported way to clear it.
    machine_unconfigured = (
        bool(latest.machine_name) and _resolve_machine(config, latest.machine_name) is None
    )
    if latest.status in ("running", "pending") and machine_unconfigured:
        res.findings.append(
            f"{stage}: machine {latest.machine_name!r} is not a configured "
            "machine (not in coordinator.yml) — a 'running' row with no "
            "host to poll is a phantom, not healthy; re-run with --reset to "
            "clear it (the branch and any commits are preserved)"
        )
        res.recovered = False
        res.needs_reset = True

    if reset:
        _do_reset(
            board, config, assignments, res, stage=stage,
            repo_name=repo_name, issue_number=issue_number, dry_run=dry_run,
        )
        _cleanup_issue(
            board, config, repo_name, issue_number, res,
            dry_run=dry_run, reset=reset, skip_ids=handled,
        )
        return res

    if latest.status in ("running", "pending") and machine_unconfigured:
        # Reported above; nothing safe to attempt without --reset (no host
        # to probe/finalize against) and no stage-specific recovery below
        # would do better than mis-file it as healthy.
        _cleanup_issue(
            board, config, repo_name, issue_number, res,
            dry_run=dry_run, reset=reset, skip_ids=handled,
        )
        return res

    # ── Best-effort recovery, per stage ─────────────────────────────────────
    if stage in ("review",):
        _recover_review(board, config, latest, state, res, dry_run=dry_run)
    elif stage in ("merge",):
        _recover_merge(board, config, repo_name, issue_number, latest, res, dry_run=dry_run)
    elif stage == "test":
        _recover_test(board, latest, state, res, config=config, dry_run=dry_run)
    else:  # work / plan
        _recover_work_like(board, config, latest, state, res, dry_run=dry_run)

    _cleanup_issue(
        board, config, repo_name, issue_number, res,
        dry_run=dry_run, reset=reset, skip_ids=handled,
    )
    return res


# #3383: a claim taken by `claim_review_dispatch` shortly before its caller
# inserts the review row it's claiming for looks, from a single read,
# identical to a genuinely leaked claim — the same false-positive window
# `_recover_review` below already documents for the terminal-row case
# (#3206). Below this age the claim is reported but NOT offered for release;
# above it, treated as leaked.
#
# NOT short on purpose — `dispatch_review` (coord/review.py) claims at
# `claim_review_dispatch` (~line 3070) and does NOT insert the review's
# `assignments` row until `record_dispatched_assignment` (~line 3763); its
# own `except Exception` handler at ~line 3815 calls the ~500 lines between
# those two points "pr_lookup, briefing assembly, JSON handling of
# agent_response, ...". That gap includes several sequential GitHub API
# calls (`work_is_terminal`, `branch_commits_ahead`, `pr_lookup`,
# `branch_exists_on_remote`, `pr_diff`, `get_compare_files`,
# `get_compare_diff`, `get_pr_commit_messages`, an issue-body fetch) and then
# a candidate loop that POSTs to each reviewer machine's `/assign` with
# `timeout=ASSIGN_POST_TIMEOUT_SECS` (`coord/dispatch.py` — 60.0s),
# falling through to the next candidate on rejection/timeout/unreachability.
# A single slow/unreachable first-choice reviewer machine alone can burn the
# full 60s before a second candidate is even tried, and there is no hard cap
# on candidate count — so this has to clear that whole chain, not one
# network round trip. Picked as a small multiple of minutes so it
# comfortably outlasts a worst-case multi-candidate dispatch plus GitHub API
# latency, while still being short enough that a *genuinely* leaked claim
# doesn't sit unrecoverable for long once someone runs `--reset`.
#
# Not a second number: `coord.state.review_claim_is_leaked`'s own
# self-heal answers this SAME question ("how old before a claim with no
# review row behind it stops being a plausible in-flight dispatch") with
# `coord.state.REVIEW_CLAIM_LEAK_GRACE_SECS` — this module imports that
# one directly (`_leaked_review_claim_without_row`, below) rather than
# naming its own literal, so the two sides can never drift apart.


def _leaked_review_claim_without_row(
    board: "Board",
    repo_name: str,
    issue_number: int,
    res: DiagnoseResult,
    *,
    reset: bool,
    dry_run: bool,
) -> bool:
    """#3383: detect (and, under ``--reset``, release) a leaked
    ``review_claims`` row for a work assignment that has NO review /
    test-author / mock-author row at all — the one shape `_recover_review`
    can never see, because `diagnose_stage` only calls it once
    `stage_assignments(..., "review")` finds a row. A claim can be (and, per
    the issue that reported this, was) taken and never released when the
    work assignment it's keyed on was dispatched to review, that review
    never got as far as inserting its own `assignments` row (or its row was
    later deleted, e.g. by an earlier `--reset`), and the claim outlived it.
    Every future `dispatch_review` for that work assignment then denies
    forever with the misleading #3113 "lost the atomic dispatch-claim race"
    reason — while `coord diagnose --stage review` (which hit the
    `latest is None` "no review assignment" branch before this function
    existed) reported the stage healthy.

    Checked against the WORK assignment's id — `claim_review_dispatch` is
    keyed on the id of the assignment BEING reviewed, never on a review
    row's own id (see `_recover_review`'s `work_assignment_id` resolution).

    Returns ``True`` when a claim was found (whether or not it could be
    released yet — see the grace-period case) and this function has already
    appended the appropriate finding(s); ``False`` when there is nothing to
    report, in which case the caller's own "no review assignment" message
    is the correct (healthy) diagnosis.
    """
    from coord.state import (  # noqa: PLC0415
        REVIEW_CLAIM_LEAK_GRACE_SECS,
        has_review_claim,
        release_review_dispatch_claim,
        review_claim_age_secs,
    )

    # Narrowing, acknowledged: this only checks the NEWEST `work`-type row
    # for the issue, whereas `claim_review_dispatch` is keyed on whatever
    # work-assignment id `dispatch_review` was actually called with. If the
    # issue ever accumulates more than one `work` row (e.g. a rework/retry
    # dispatched after the original work assignment that leaked the claim),
    # a claim held on the *older* id is invisible here because this checks
    # only the *newest* one. `_recover_review` avoids this by reading the
    # exact id off the review row's own `review_of_assignment_id` FK — there
    # is no review row here to read that FK from, so this has to guess.
    # Probably rare, and the issue's own "worth also considering" `coord
    # doctor` suggestion is the more complete fix; left as a known gap
    # rather than iterating over every `work` row here.
    work_rows = stage_assignments(board, repo_name, issue_number, "work")
    work_latest = _latest(work_rows)
    if work_latest is None or not work_latest.assignment_id:
        return False
    work_assignment_id = work_latest.assignment_id
    if not has_review_claim(work_assignment_id):
        return False

    age = review_claim_age_secs(work_assignment_id)
    if age is not None and age < REVIEW_CLAIM_LEAK_GRACE_SECS:
        # Too fresh to distinguish from an in-flight `dispatch_review` call
        # that has taken the claim but not yet inserted its review row —
        # report it, but don't offer to release something that might still
        # be a live, wanted dispatch.
        res.findings.append(
            f"work assignment {work_assignment_id} holds a review-dispatch "
            f"claim taken {age:.1f}s ago with no review row yet — likely an "
            "in-flight dispatch_review, not a leak; re-run diagnose again "
            "shortly if this persists"
        )
        res.recovered = True
        return True

    res.findings.append(
        f"no review assignment exists for #{issue_number}, but work "
        f"assignment {work_assignment_id} still holds a review-dispatch "
        "claim (leaked review_claims row, #3383 — the #3206 class one state "
        "earlier) — every future dispatch_review for this work assignment "
        "will deny with the misleading #3113 'lost the atomic dispatch-claim "
        "race' reason until it is released. Re-run with --reset to release it."
    )
    res.recovered = False
    res.needs_reset = True

    if reset:
        if dry_run:
            res.findings.append(
                "(dry-run) would release the leaked review-dispatch claim"
            )
            return True
        release_review_dispatch_claim(work_assignment_id)
        if has_review_claim(work_assignment_id):
            res.findings.append(
                f"release requested for {work_assignment_id}'s "
                "review-dispatch claim, but it is still present on re-read "
                "— the release did NOT persist"
            )
        else:
            res.actions_taken.append(
                "released leaked review-dispatch claim for work assignment "
                f"{work_assignment_id} — dispatch_review is now re-dispatchable"
            )
            res.reset_performed = True
            res.recovered = True
            res.branch_preserved = True
            # Matches `_do_reset`'s (#3206) convention: a successful release
            # must clear the `needs_reset=True` set a few lines above, or
            # `to_json_dict()` — documented as read by the TUI without
            # scraping human-readable lines — carries the internally
            # contradictory `recovered=true needs_reset=true
            # reset_performed=true` even though the plain-text CLI's "still
            # wedged" warning happens to be gated on `not reset` and so never
            # shows it.
            res.needs_reset = False
    return True


def _superseded_review_target(board, latest) -> "Assignment | None":
    """The newest done work leg when *latest* (the review stage's newest
    row) is a terminal review of an OLDER leg and that newest leg has no
    review of its own (#3668) — else ``None``. See
    :func:`coord.review.superseded_review_gap`."""
    from coord.review import superseded_review_gap  # noqa: PLC0415

    if latest is None or latest.type != "review":
        return None
    if latest.status in ("running", "pending"):
        return None
    gap = superseded_review_gap(board, latest.repo_name, latest.issue_number)
    if gap is None:
        return None
    newest, _latest_review = gap
    return newest


def _flag_superseded_review(board, config, latest, res: DiagnoseResult) -> bool:
    """#3668: report "latest review is for a superseded work leg". Returns
    ``True`` when the finding applies (the caller stops — none of the
    per-shape "healthy" outcomes below are true of the newest head)."""
    newest = _superseded_review_target(board, latest)
    if newest is None:
        return False
    test_state = newest.test_state or "none"
    gate_test = (
        getattr(config, "pipeline", None) is not None
        and config.pipeline.test_precedes_review()
    )
    res.findings.append(
        f"latest review {latest.assignment_id} is for a superseded work leg "
        f"{latest.review_of_assignment_id} — the newest done work leg "
        f"{newest.assignment_id} (test_state={test_state}, "
        f"review_state={newest.review_state or 'none'}) has no review of its "
        "own, and a review of an older leg does not satisfy the review gate "
        "(#3668)"
    )
    if gate_test and newest.test_state not in ("passed", "skipped"):
        res.findings.append(
            f"review of {newest.assignment_id} is correctly held until its "
            "Test verdict lands (Test precedes Review) — not wedged yet"
        )
        res.recovered = True
        return True
    # #3668 review round 1: name the guard actually holding the newest head
    # back — the bulk pass's own eligibility predicate, not a re-derivation.
    # vimcode#1877 sat at "[awaiting review]" with nothing saying which one.
    from coord.review import newest_head_review_dispatch_blockers  # noqa: PLC0415

    blockers = newest_head_review_dispatch_blockers(board, config, newest)
    if blockers:
        res.findings.append(
            f"the automatic review pass is not dispatching {newest.assignment_id}: "
            + "; ".join(blockers)
        )
    else:
        res.findings.append(
            f"{newest.assignment_id} passes every automatic review-dispatch "
            "gate, yet no review exists — if this persists across passes, look "
            "for 'bulk review dispatch (#3668)' / dispatch_review errors in the "
            "coord-serve journal (the daemon's own drain claims in its local "
            "DB, so it never shows up as POST /review-claim)"
        )
    res.findings.append(
        f"nothing has dispatched a review for {newest.assignment_id} — re-run "
        "with --reset to make it re-dispatchable (releases any review-dispatch "
        "claim it holds and resets its review_state → pending; the older "
        f"leg's review is kept), or dispatch one now: coord review "
        f"{newest.assignment_id}"
    )
    res.recovered = False
    res.needs_reset = True
    return True


def _reset_superseded_review(
    board, newest, res: DiagnoseResult, *, dry_run: bool
) -> None:
    """#3668 ``--reset`` for the superseded-leg shape: make the NEWEST leg
    re-dispatchable without touching the older leg's review (its verdict and
    findings are the history the fix round answered). Releases any
    review-dispatch claim the newest leg holds and resets its
    ``review_state`` → ``"pending"`` in the DB (and on *board*)."""
    from coord import state  # noqa: PLC0415

    if dry_run:
        res.findings.append(
            f"(dry-run) would release {newest.assignment_id}'s review-dispatch "
            "claim (if any) and reset its review_state → pending — the older "
            "leg's review is kept"
        )
        res.needs_reset = True
        return
    state.release_review_dispatch_claim(newest.assignment_id)
    updated = state.mark_work_leg_review_pending(newest.assignment_id)
    newest.review_state = "pending"
    newest.review_dispatch_reason = None
    # Confirm the release with a re-read rather than trusting the absence of
    # an exception: `release_review_dispatch_claim` is best-effort and never
    # raises, so a `database is locked` collision it swallowed would
    # otherwise read here as a clean release.
    if state.has_review_claim(newest.assignment_id):
        res.actions_taken.append(
            f"release requested for {newest.assignment_id}'s review-dispatch "
            "claim, but it is still present on re-read — the release did NOT "
            "persist; dispatch_review may still deny with the misleading "
            "'lost the atomic dispatch-claim race' reason until it clears "
            f"(reset its review_state → pending ({updated} row) regardless)"
        )
    else:
        res.actions_taken.append(
            f"released any review-dispatch claim for {newest.assignment_id} and "
            f"reset its review_state → pending ({updated} row) — the next review "
            "pass dispatches a review of the newest head"
        )
    res.reset_performed = True
    res.recovered = True
    res.branch_preserved = True
    res.needs_reset = False


def _recover_review(
    board, config, latest, state, res: DiagnoseResult, *, dry_run: bool
) -> None:
    from coord.state import has_review_claim, load_assignment_review_findings  # noqa: PLC0415

    # #3206: a review row that has no live session left (status is already
    # terminal — the `running`/`pending` + machine-unconfigured phantom case
    # above already returned before reaching here, and #1180's "resolve the
    # reviewed id" comment on `_do_reset` explains why `review_of_assignment_
    # id` is the FK to check) but whose work assignment's `review_claims` row
    # is STILL held is permanently wedged: every future `dispatch_review` for
    # that work assignment loses `claim_review_dispatch` forever and denies
    # with the misleading #3113 "lost the atomic dispatch-claim race" reason
    # — even though nothing is racing. `latest.status not in ("running",
    # "pending")` is a positive disproof that anything is still in flight to
    # release it itself, so this is checked FIRST, before any of the
    # per-shape branches below: none of the "healthy"/"recovered" outcomes
    # they report are actually dispatchable while the claim is held (this is
    # exactly the coord-tui#49 repro — a SIGKILLed review that reached
    # `status=failed` and then reported "review stage looks healthy").
    # #3206 fix-review note: there is a narrow, real false-positive window
    # here on a legitimate re-review. `dispatch_review` (review.py) takes
    # `claim_review_dispatch` BEFORE it ever inserts the new review's
    # `assignments` row. If this function runs in that gap, `latest` above
    # still resolves to the *previous* terminal review row, `has_review_claim`
    # is now True (it's the new, in-flight dispatch's claim, not a leak), and
    # this would misreport a leaked claim — with `--reset` then releasing a
    # claim a live dispatch still needs. No known way to distinguish the two
    # cases from this read alone (both look like "terminal review row +
    # live claim"); flagged here rather than fixed, since fixing it would
    # need `dispatch_review` to expose in-flight state this function can
    # check first.
    work_assignment_id = (
        latest.review_of_assignment_id
        if latest.type == "review" and latest.review_of_assignment_id
        else latest.assignment_id
    )
    if (
        latest.status not in ("running", "pending")
        and work_assignment_id
        and has_review_claim(work_assignment_id)
    ):
        res.findings.append(
            f"review stage is terminal (status={latest.status!r}) but its "
            f"review-dispatch claim for work assignment {work_assignment_id} "
            "is still held (leaked review_claims row, #3206) — every future "
            "dispatch_review for this work assignment will deny with the "
            "misleading #3113 'lost the atomic dispatch-claim race' reason "
            "until it is released. Re-run with --reset to release it."
        )
        res.recovered = False
        res.needs_reset = True
        return

    # #3668: the latest review may be perfectly healthy and STILL say
    # nothing about the code that would merge — it judged an older work leg
    # that a fix round has since superseded. vimcode#1877 sat 2h12m at
    # "[awaiting review]" while this function reported "review stage looks
    # healthy" off a terminal request-changes review of the PREVIOUS leg.
    if _flag_superseded_review(board, config, latest, res):
        return

    has_findings = False
    if latest.assignment_id:
        cached = load_assignment_review_findings(latest.assignment_id)
        has_findings = bool(cached and (cached[1] or "").strip())

    verdict = latest.review_verdict
    if verdict == "request-changes" and not has_findings:
        res.findings.append("review verdict is request-changes but findings are EMPTY (#607 class)")
        if dry_run:
            res.findings.append("(dry-run) would recover findings from the session transcript")
            res.needs_reset = True
            return
        recovered_verdict = _recover_review_findings(latest, config)
        if recovered_verdict:
            res.actions_taken.append("recovered review findings from the session transcript → #603 store")
            res.recovered = True
        else:
            res.findings.append("findings NOT recoverable from transcript — re-review needed")
            res.needs_reset = True
    elif _is_size_triage_row(latest) and latest.status == "done":
        # #4427: a size-triage row never carries a `review_verdict` at all
        # — `dispatch_size_triage_review`'s own comment: its result is
        # consumed straight out of the raw transcript by
        # `enforce_preflight_guard` (`parse_size_triage_response`), not
        # through this row's `review_verdict` field — so this branch is
        # the row's ONLY terminal "done" shape, not a special case of the
        # generic #812 "no verdict" one just below.
        #
        # `latest.status == "done"` alone does NOT mean the leg is dead:
        # the guard's own terminal-row branch (`dispatch.py`,
        # `enforce_preflight_guard`) answers "is this done?" by fetching
        # the raw transcript and running `parse_size_triage_response` —
        # ANY parseable verdict (PROCEED or SPLIT) makes it
        # `triage_cleared=True`, i.e. healthy, not stuck. Asking a
        # different question here (just `status == "done"`) made diagnose
        # flag every finished triage leg, including ones that posted a
        # valid verdict, so `_size_triage_has_parseable_verdict` below
        # replicates the guard's exact check instead of inventing a
        # second one.
        if _size_triage_has_parseable_verdict(latest, config):
            res.findings.append(
                "size-triage leg finalised as done with a parseable "
                "verdict — the preflight guard already treats this as "
                "cleared; nothing to recover"
            )
            res.recovered = True
        else:
            res.findings.append(
                "size-triage leg finalised as done but never posted a "
                "parseable SIZE_TRIAGE_VERDICT — re-run with --reset to "
                "clear it so the next drive-queue tick dispatches a fresh "
                "triage review (#4427)"
            )
            res.needs_reset = True
    elif latest.status == "done" and verdict is None:
        # #812: review finalised as done but no verdict was ever captured.
        # The session likely failed to start (no session_id, no exit_code) or
        # exited before the reviewer ran coord report-result / the transcript-floor.
        # This is a permanent stuck state: nothing is running, TUI rendered it
        # blue/Active (now Fixed → red/Failed), Diagnose & Reset must handle it.
        res.findings.append(
            "review finalised as done but has no verdict — "
            "session likely failed to start or exited before verdict capture (#812)"
        )
        if dry_run:
            res.findings.append(
                "(dry-run) would try transcript recovery; if verdict not found, reset"
            )
            res.needs_reset = True
            return
        recovered_verdict = _recover_review_findings(latest, config)
        if recovered_verdict:
            res.actions_taken.append(
                "recovered review verdict/findings from session transcript"
            )
            res.recovered = True
        else:
            res.findings.append(
                "no verdict recoverable from transcript — "
                "reset to re-dispatch a fresh review"
            )
            res.needs_reset = True
    elif state == "dead" and latest.status == "running":
        res.findings.append("review session is dead but board still says running (phantom)")
        if not dry_run:
            # Try a transcript recovery first (captures the verdict if present),
            # then finalize to clear the phantom.
            if _recover_review_findings(latest, config):
                res.actions_taken.append("recovered review verdict/findings from transcript")
            res.actions_taken.append(f"finalized phantom review session ({_finalize_dead(latest, config)})")
            res.recovered = True
    elif state == "live" and _is_stale(latest, config):
        res.findings.append("review session is LIVE but stale (silent past threshold) — capturing read-only, reset to clear")
        if not dry_run and _recover_review_findings(latest, config):
            res.actions_taken.append("captured current review findings from transcript (session left running)")
        res.needs_reset = True
    else:
        res.findings.append("review stage looks healthy")
        res.recovered = True


def _recover_merge(
    board, config, repo_name, issue_number, latest, res: DiagnoseResult, *, dry_run: bool
) -> None:
    actions = _reconcile_issue_merges(board, config, repo_name, issue_number, dry_run=dry_run)
    if actions:
        res.actions_taken.extend(actions)
        res.recovered = True
        return

    # #1601: reconcile_board_merges (above) only ever does two things —
    # backfill a missing `branch` and detect an out-of-band GitHub merge. It
    # has never asked the one question this issue is about: "is this done,
    # approved work even IN the merge queue at all?" A fix round's terminal
    # review verdict routinely lands on a *different* board row than
    # `latest`/the parent work row's own `review_state` (which can be stuck
    # at "dispatched" forever once a later round supersedes it — see the
    # #1566 incident this fixed), and when the periodic enqueue sweep
    # (`merge_queue.enqueue_approved_work`, run from the daemon passive tick)
    # misses its window, the branch is left approved-and-done with an EMPTY
    # merge_queue. Before this, that state was indistinguishable here from
    # actually healthy ("nothing to reconcile"). Ask the same question the
    # merge gate itself asks (`passes_merge_gates`) so this can never
    # disagree with what `coord merge --plan`/`--only` decide.
    _diagnose_unqueued_merge(
        board, config, repo_name, issue_number, latest, res, dry_run=dry_run
    )


def _diagnose_unqueued_merge(
    board, config, repo_name, issue_number, latest, res: DiagnoseResult, *, dry_run: bool
) -> None:
    """#1601: detect (and, when possible, fix) a done+approved branch with
    no merge_queue entry — the "nothing ever enqueued the merge" failure
    mode. Reuses `merge_queue`'s own winner-resolution
    (`group_branch_candidates`) and gate predicate (`passes_merge_gates`) so
    this reports the exact same verdict `coord merge --plan`/`--only` would,
    never a re-derived one."""
    from coord import merge_queue as mq  # noqa: PLC0415

    branch = getattr(latest, "branch", None)
    if not branch:
        res.findings.append("merge stage: nothing to reconcile")
        res.recovered = True
        return

    existing_queue = mq.load_queue()
    if any(getattr(e, "branch", None) == branch for e in existing_queue):
        res.findings.append("merge stage: nothing to reconcile")
        res.recovered = True
        return

    scoped_completed = [
        a for a in board.completed
        if a.repo_name == repo_name and getattr(a, "branch", None) == branch
    ]
    winners = mq.group_branch_candidates(scoped_completed)
    if not winners:
        res.findings.append("merge stage: nothing to reconcile")
        res.recovered = True
        return
    winner, _superseded = winners[0]

    # #2085: `winner` is a raw board Assignment — no `branch_head_sha`/
    # `repo_github`/`target_branch` attribute, so handing it straight to
    # `passes_merge_gates` made the #821 SHA-freshness check inside
    # `has_approved_review` permanently unconfirmable (fails closed on every
    # review carrying a real `review_head_sha`, i.e. virtually every modern
    # approval — this diagnostic would report "waiting on the pipeline" for
    # branches that actually pass every real gate). Build the same
    # live-anchored synthetic entry `coord.gates.build_gate_report` uses so
    # a genuinely fresh approval can still be confirmed. Falls back to the
    # raw `winner` row (gate then fails closed, never open) when the repo
    # isn't configured.
    from coord import github_ops  # noqa: PLC0415

    gate_entry = winner
    repo_cfg = config.repo(repo_name)
    if repo_cfg is not None:
        from coord.branch_model import resolve_base_branch_for_issue_number  # noqa: PLC0415

        target_branch = resolve_base_branch_for_issue_number(
            repo_cfg, repo_cfg.github, issue_number,
        )
        gate_entry = mq.live_gate_entry(winner, repo_cfg.github, target_branch, github_ops)

    if not mq.passes_merge_gates(gate_entry, config, board, gh_ops=github_ops):
        res.findings.append(
            f"merge stage: {branch} is done but not queued for merge, and does "
            f"not (yet) pass the review/smoke gates — winning row "
            f"{winner.assignment_id}: review_state={getattr(winner, 'review_state', None)!r} "
            f"review_verdict={getattr(winner, 'review_verdict', None)!r} "
            f"test_state={getattr(winner, 'test_state', None)!r}. Waiting on the "
            "pipeline, not wedged."
        )
        res.recovered = True
        return

    if dry_run:
        res.findings.append(
            f"merge stage: {branch} passes every merge gate but has NO "
            f"merge_queue entry — (dry-run) would enqueue {winner.assignment_id} now"
        )
        res.recovered = True
        return

    changed = mq.enqueue_approved_work(config, board)
    if changed:
        res.actions_taken.append(
            f"merge stage: {branch} passed every merge gate but had no "
            f"merge_queue entry (#1601) — enqueued {', '.join(changed)}"
        )
        res.recovered = True
    else:
        res.findings.append(
            f"merge stage: {branch} appears to pass every merge gate but "
            "enqueue_approved_work made no change for it — inspect by hand "
            "(e.g. already merged/closed on GitHub, or repo not in config)"
        )
        res.recovered = False


def _recover_test(
    board, latest, state, res: DiagnoseResult, *, config, dry_run: bool
) -> None:
    """#1605: the Test-gate check.

    ``latest`` here is the WORK row (``STAGE_ASSIGNMENT_TYPES["test"] ==
    ("work", "plan")`` — ``test_state`` lives on it, not on the
    ``type="smoke"`` child that actually ran the suite). Before this,
    nothing here ever looked past the work row itself: a work row wedged at
    ``test_state="running"`` with its smoke child already dead/failed fell
    straight through to :func:`_recover_work_like`'s catch-all
    ("stage looks healthy", since ``latest.status`` is already ``"done"``)
    — exactly the #1598 incident's "nothing to reconcile" symptom, and
    exactly why the daemon restart mentioned in that report didn't clear it
    either: nothing was ever looking at the CHILD row.

    #3332: the same catch-all mis-files ``test_state="blocked"`` too — the
    dead-end marker ``coord.dead_end`` (shape 2) and ``coord.smoke`` both
    already know is terminal-and-unactionable (``dispatch_smoke`` gives up
    and never re-probes it; ``dispatch_pending_smoke`` skips the row on
    every tick). ``latest.status`` is ``"done"`` for that row too, so
    without an explicit check it falls through exactly like the ``running``
    case did before #1605. Checked here, not just left to ``coord.dead_end``,
    because that module only runs from the ``drive``/auto-loop path —
    ``coord diagnose --stage test`` is a separate entry point an operator
    runs by hand, and it must not disagree with the driver about whether the
    same row is wedged.

    #3737: ``coord.dead_end`` shape 2 has a THIRD cause for the same
    ``blocked`` value — N Test-stage legs in a row ended their one-shot turn
    with the smoke command still running in the background, never printing a
    verdict marker — checked here too, in the same order, so this entry
    point never disagrees with the driver about why a row is wedged (#2096
    "one question, one answer").
    """
    from coord.smoke import TEST_STATE_BLOCKED  # noqa: PLC0415

    if latest.test_state == TEST_STATE_BLOCKED:
        from coord.smoke import (  # noqa: PLC0415
            abandoned_background_smoke_legs,
            mute_smoke_legs,
        )

        # Same predicates `coord.dead_end`'s shape 2 uses to tell #1672
        # (unroutable fleet) apart from #2272 (mute Test-stage legs) and
        # #3737 (abandoned-background legs) — #2235 exists to keep those
        # REASONS from blurring together, so this reuses the identical
        # functions, in the identical order, rather than re-deriving the
        # split (#2096 "one question, one answer").
        abandoned_legs = abandoned_background_smoke_legs(latest.test_reason)
        mute_legs = mute_smoke_legs(latest.test_reason)
        if abandoned_legs:
            cause = (
                f"{abandoned_legs} Test-stage leg(s) in a row ended their "
                "turn with the smoke command still running in the "
                "background instead of to completion, exhausting the "
                "#3737 retry budget (a separate budget from #2272's mute-"
                "leg one, so this is not a report of a mute suite). Nothing "
                "is known to be wrong with the BRANCH or the suite's "
                "result — the worker backgrounded the smoke command past "
                "its own turn and never reported an outcome. Re-dispatch "
                "with an instruction to run the smoke command SYNCHRONOUSLY "
                "to completion rather than backgrounding it."
            )
        elif mute_legs:
            cause = (
                f"{mute_legs} Test-stage leg(s) in a row finished without "
                "printing a `SMOKE:` verdict marker, exhausting the retry "
                "budget (#2272) — nothing is known to be wrong with the "
                "branch; the commonest cause is the smoke command exceeding "
                "the worker's 600s Bash ceiling. Check the last Test-stage "
                "transcript for a backgrounded command before blaming the diff."
            )
        else:
            cause = (
                "coord.smoke.dispatch_smoke found no capability-matched "
                "machine and recorded 'blocked' rather than re-probing a "
                "broken fleet on every tick (#1672) — it will not try again "
                "on its own. Fix the fleet (or the capability rules), then "
                "clear the marker."
            )
        res.findings.append(
            f"⚠ test_state='blocked': "
            f"{latest.test_reason or 'no reason recorded'} — {cause} This "
            "is a permanent dead end (coord.dead_end shape 2) — no amount "
            "of waiting produces a verdict. `--reset` clears the marker so "
            "the row re-enters the Test-stage scan."
        )
        res.recovered = False
        res.needs_reset = True
        return
    if latest.test_state == "running":
        smoke = next(
            (
                a
                for a in (board.active + board.completed)
                if a.type == "smoke"
                and a.review_of_assignment_id == latest.assignment_id
            ),
            None,
        )
        if smoke is None:
            res.findings.append(
                "⚠ test_state='running' but no Test-stage (smoke) assignment "
                "exists for this work row at all — the 'running' marker is "
                "set at dispatch (#1426) so the child row should exist "
                "(#1605 class)."
            )
            res.needs_reset = True
            return
        if (smoke.status or "") in ("failed", "cancelled"):
            res.findings.append(
                f"⚠ test_state='running' but the Test-stage worker "
                f"{smoke.assignment_id} already finished "
                f"(status={smoke.status!r}, failure_reason="
                f"{smoke.failure_reason or 'none recorded'!r}) — the parent "
                "verdict was never resolved (#1605)."
            )
            if dry_run:
                res.findings.append(
                    "(dry-run) would resolve test_state from the smoke "
                    "child's terminal status — passed, failed, or cleared "
                    "for re-dispatch depending on the #1590 environmental "
                    "classification"
                )
                res.needs_reset = True
                return
            from coord.reconcile import (  # noqa: PLC0415
                propagate_smoke_terminal_failure,
            )
            from coord.state import load_assignment_exit_code  # noqa: PLC0415

            # #3705: the board projection carries no `exit_code`, so read the
            # smoke child's recorded exit status directly — without it every
            # reason-less failure would reclassify as a silent #1605 death and
            # earn a bounded retry instead of a work failure.  A `cancelled`
            # row is the operator's own `coord stop`, whose exit status is the
            # kill signal rather than a verdict on the code under test.
            propagate_smoke_terminal_failure(
                parent_assignment_id=latest.assignment_id,
                failure_reason=smoke.failure_reason,
                operator_cancelled=(smoke.status or "") == "cancelled",
                exit_code=load_assignment_exit_code(smoke.assignment_id),
            )
            res.actions_taken.append(
                f"resolved stuck test_state='running' from smoke child "
                f"{smoke.assignment_id}'s terminal status={smoke.status!r} "
                "(#1605)"
            )
            res.recovered = True
            return
    _recover_work_like(board, config, latest, state, res, dry_run=dry_run)


def _recover_work_like(
    board, config, latest, state, res: DiagnoseResult, *, dry_run: bool
) -> None:
    if state == "dead" and latest.status in ("running", "pending"):
        res.findings.append("session is dead but board still says running (phantom)")
        if not dry_run:
            res.actions_taken.append(f"finalized phantom session ({_finalize_dead(latest, config)})")
            res.recovered = True
    elif latest.status == "failed" and latest.failure_reason:
        # #618: assignment failed at launch (worktree-add or similar).  The
        # failure_reason tells us what happened; if it's a "branch already checked
        # out" error we can detect and prune the blocking orphaned worktree.
        res.findings.append(
            f"launch-failed: {latest.failure_reason}"
        )
        if latest.branch:
            _prune_orphan_for_failed(board, config, latest, res, dry_run=dry_run)
        # Only mark recovered when _prune_orphan_for_failed did NOT set needs_reset
        # (dirty worktrees that couldn't be pruned mean the block is still present).
        if not res.needs_reset:
            res.recovered = True  # stage row is already terminal — nothing more needed
    elif latest.status == "failed":
        # #814: remote interactive sessions finalize as "failed" without setting
        # failure_reason (the local-launch code path sets it; the remote backstop
        # in finalize_remote_interactive_exit does not).  The stage row is already
        # terminal, but there may be a blocking branch lock on the remote machine
        # that will cause the next retry to fail identically — detect and fix it.
        res.findings.append("work stage failed (no captured failure reason)")
        if latest.branch:
            _prune_orphan_for_failed(board, config, latest, res, dry_run=dry_run)
        if not res.needs_reset:
            res.recovered = True
    elif state == "live" and _is_stale(latest, config):
        res.findings.append("session is LIVE but stale (silent past threshold) — reset to clear it")
        res.needs_reset = True
    elif state == "live":
        res.findings.append("session is live and recent — left running")
        res.recovered = True
    elif (
        latest.type == "work"
        and latest.status == "done"
        and not (latest.branch or "").strip()
    ):
        # #1155: a `done` work row with no branch is never legitimately
        # reviewable — there is no branch to open a PR against. This is
        # exactly the shape the #448 zero-commit / unresolved-worktree guard
        # is supposed to catch before it ever reaches `done`; if one slipped
        # through anyway, downgrade it here rather than leaving it sitting in
        # the Pipeline indistinguishable from real reviewable work.
        res.findings.append(
            "work stage is 'done' but has no branch — not reviewable (#1155)"
        )
        if not dry_run:
            res.actions_taken.append(
                f"downgraded empty-branch done row to advisory "
                f"({_downgrade_empty_branch_done(latest, config)})"
            )
        res.recovered = True
    elif latest.type in ("work", "plan") and latest.status == "advisory":
        # #1606: an ADVISORY row is TERMINAL — no session is running and
        # nothing else on the board will ever move it forward, so this must
        # NOT fall through to "stage looks healthy" (that false-healthy read
        # is exactly what made the state invisible: `coord retry` refused it,
        # `--accept-advisory` adopted it, and this diagnose call said
        # everything was fine). Ask GitHub the same zero-commit question
        # #1534's review gate asks, so a genuine zero-commit exit (nothing
        # pushed — `coord retry` now handles this) is reported distinctly
        # from the #1357 false-positive shape (real commits present — that
        # one needs `coord drive --accept-advisory`, not a diagnose fix).
        #
        # Deliberately `latest.type in ("work", "plan")`, not just "work":
        # `_recover_work_like` also runs for `stage in ("plan", "test",
        # "merge")` (STAGE_ASSIGNMENT_TYPES["work"] itself is `("work",
        # "plan")` — a plan row can be `latest` for `--stage work` too), and
        # `reconcile.py`'s advisory transition sets `done.status =
        # "advisory"` unconditionally before its type-specific branches, so
        # a zero-commit `type="plan"` row CAN land here. Without this it
        # would silently fall through to the "stage looks healthy" catch-all
        # below — the exact false-healthy read this fix exists to close.
        stage_label = "work" if latest.type == "work" else "plan"
        ahead = _work_advisory_commits_ahead(latest, config)
        if ahead == 0:
            res.findings.append(
                f"{stage_label} stage is 'advisory' with 0 commits on its "
                "branch — nothing was pushed, so there is nothing to test, "
                f"review, or merge; re-dispatch with `coord retry "
                f"{latest.assignment_id}`"
            )
            res.recovered = False
        elif ahead is None:
            res.findings.append(
                f"{stage_label} stage is 'advisory' but its commit count "
                "against the base branch could not be confirmed (gh lookup "
                f"failed) — not reporting healthy; inspect by hand: coord "
                f"log {latest.assignment_id}"
            )
            res.recovered = False
        else:
            res.findings.append(
                f"{stage_label} stage is 'advisory' with {ahead} commit(s) "
                "on its branch — the #1357 false-positive signature, not a "
                "genuine zero-commit exit; `coord retry` refuses to touch "
                "it on purpose, use `coord drive --accept-advisory` to "
                "proceed"
            )
            res.recovered = True
    elif latest.type in ("work", "plan") and latest.status == "refused_policy":
        # #2234: a REFUSED_POLICY row is TERMINAL exactly like ADVISORY
        # above — no session is running and nothing else on the board will
        # move it forward — so this must NOT fall through to "stage looks
        # healthy" either; that's the same false-healthy read the ADVISORY
        # branch exists to close, and `coord diagnose` is called out in
        # CLAUDE.md as a first-line triage tool.
        #
        # Unlike ADVISORY, `refused_policy` is only ever set when the
        # worker's own zero-commit exit cited a standing repo-rule
        # prohibition (`coord.agent.REFUSED_POLICY`, set from the same
        # `_ZERO_COMMIT_TYPES` gate as advisory in `_reap`) — there is no
        # #1357 false-positive shape to disambiguate here (a refused_policy
        # row is ALWAYS 0 commits by construction, see `coord.agent.
        # AgentServer._reap`), so this doesn't need the ahead-count probe
        # the ADVISORY branch above does.
        stage_label = "work" if latest.type == "work" else "plan"
        res.findings.append(
            f"{stage_label} stage is 'refused_policy' — the worker correctly "
            "refused the dispatched work on a standing repo-rule "
            "prohibition; `coord retry` refuses to touch it on purpose "
            "(retrying reproduces the identical refusal, since the rule "
            "isn't going anywhere) — needs the coordinator: do the work "
            "directly, or re-scope the issue so its deliverable isn't "
            "coordinator-only"
        )
        res.recovered = False
    elif latest.type in ("work", "plan") and latest.status == "refused_premise":
        # #3164: a REFUSED_PREMISE row is TERMINAL exactly like
        # refused_policy above — same false-healthy read this diagnose call
        # exists to close, just for a different underlying cause: the
        # worker investigated and found the issue's premise false or its
        # prerequisite unmet, not a repo-rule prohibition. The remedy is
        # correspondingly different — no title rewrite fixes a missing
        # prerequisite, so this must NOT repeat refused_policy's "re-scope
        # the issue so its deliverable isn't coordinator-only" wording,
        # which doesn't apply here.
        stage_label = "work" if latest.type == "work" else "plan"
        res.findings.append(
            f"{stage_label} stage is 'refused_premise' — the worker "
            "investigated and found the issue's premise false or its "
            "prerequisite unmet; `coord retry` refuses to touch it on "
            "purpose (retrying reproduces the identical refusal, since "
            "nothing about the premise has changed) — needs the "
            "coordinator: re-scope or close the issue and audit the "
            "`after=` edges of anything queued behind it (#3164). If the "
            "prerequisite has since landed, `coord drive-queue "
            "clear-refusal <repo> <issue> --reason \"...\"` then "
            "`drive-queue remove` + `add` dispatches fresh work (#3339)"
        )
        res.recovered = False
    else:
        res.findings.append("stage looks healthy")
        res.recovered = True


def _work_advisory_commits_ahead(assignment: "Assignment", config: "Config") -> int | None:
    """#1606: commits *assignment*'s branch carries over the repo's base
    branch, or ``None`` when it cannot be confirmed.

    Thin wrapper (kept as its own name so tests can monkeypatch it without
    reaching into ``github_ops``) around
    :func:`coord.github_ops.branch_commits_ahead_for_assignment` — the one
    shared implementation `coord retry`'s advisory gate
    (``coord/commands/dispatch.py``) also calls, rather than each keeping
    its own copy of "branch empty -> 0, repo missing -> None, else ask
    GitHub". Reuses the ``gh api compare`` call (the same one #1534's review
    zero-commit gate uses) rather than a local git checkout — `coord
    diagnose` runs on the daemon host, which has no guarantee of a local
    clone of every worker's branch.

    #2324: ``None`` here means the lookup genuinely couldn't be confirmed
    (network/auth/rate-limit/repo-missing) — a head branch GitHub positively
    404s, with the base branch still resolving, comes back as ``0`` instead
    (see :func:`coord.github_ops.branch_commits_ahead`), since a deleted
    branch is proof nothing was pushed, not an unknown.
    """
    from coord import github_ops  # noqa: PLC0415

    return github_ops.branch_commits_ahead_for_assignment(assignment, config)


def _prune_orphan_for_failed(
    board, config, latest: "Assignment", res: DiagnoseResult, *, dry_run: bool
) -> None:
    """#618/#814: if *latest* is a failed launch, detect and prune the orphaned
    worktree that caused the "branch already checked out" collision.

    Also checks (#814) whether the blocking holder is the repo BASE checkout
    (~/src/<repo>) on the assignment's machine.  Coord-managed worktrees are
    under ``~/.coord/worktrees/`` and can be force-removed; the base checkout
    must NEVER be removed — instead, ``git checkout <default_branch>`` frees the
    branch.  This second check is performed remotely via SSH when the assignment
    ran on a different machine.
    """
    branch = latest.branch
    if not branch:
        return
    repo_name = latest.repo_name
    repo_cfg = next((r for r in config.repos if r.name == repo_name), None)
    if repo_cfg is None:
        return

    # Find the repo path on the local machine.
    repo_path: Path | None = None
    for machine in config.machines:
        rp = machine.repo_path(repo_name)
        if rp:
            candidate = Path(rp).expanduser()
            if candidate.exists():
                repo_path = candidate
                break
    if repo_path is None:
        # #814: even without a local path, attempt the remote base-checkout check.
        _maybe_fix_base_checkout_lock(latest, config, branch, res, dry_run=dry_run)
        return

    active_ids = _active_assignment_ids_for_repo(board, repo_name)
    orphans = _find_orphaned_worktrees(repo_path, branch, active_assignment_ids=active_ids)
    if not orphans:
        # #814: no local coord worktree holding the branch — check whether the
        # BASE checkout on the assignment's machine is the blocker.
        _maybe_fix_base_checkout_lock(latest, config, branch, res, dry_run=dry_run)
        return

    res.findings.append(
        f"found {len(orphans)} orphaned worktree(s) holding branch {branch!r}: "
        + ", ".join(str(p) for p in orphans)
    )
    if dry_run:
        res.findings.append(
            f"(dry-run) would prune {len(orphans)} orphaned worktree(s) "
            "(re-run without --dry-run to remove)"
        )
        return

    removed, skipped = _prune_orphaned_worktrees(repo_path, orphans)
    if removed:
        res.actions_taken.append(
            f"pruned {len(removed)} orphaned worktree(s): "
            + ", ".join(str(p) for p in removed)
        )
    if skipped:
        res.findings.append(
            f"{len(skipped)} worktree(s) skipped (uncommitted work — inspect manually): "
            + ", ".join(str(p) for p in skipped)
        )
        res.needs_reset = True


def _maybe_fix_base_checkout_lock(
    latest: "Assignment",
    config: "Config",
    branch: str,
    res: DiagnoseResult,
    *,
    dry_run: bool,
) -> None:
    """#814: detect and optionally fix a base-checkout branch lock on the
    assignment's machine (local or remote).

    When ``~/src/<repo>`` on the target machine is checked out on *branch*,
    ``git worktree add`` refuses to create a worktree for that branch, causing
    launch failures that loop uselessly.  The fix is ``git checkout
    <default_branch>`` in the base checkout — NEVER pruning or deleting it
    (invariant #561).

    Works for both local assignments (SSH to ``localhost``) and remote ones.
    SSH failures are silently ignored — conservative: if we can't check we
    don't report a false "healthy".
    """
    machine = next(
        (m for m in config.machines if m.name == latest.machine_name), None
    )
    if machine is None:
        return
    repo_name = latest.repo_name
    repo_cfg = next((r for r in config.repos if r.name == repo_name), None)
    if repo_cfg is None:
        return

    rp_str = machine.repo_path(repo_name)
    if not rp_str:
        return
    # Build the $HOME-form path for the remote shell.
    if rp_str.startswith("~/"):
        remote_repo_sh = "$HOME/" + rp_str[2:]
    elif rp_str == "~":
        remote_repo_sh = "$HOME"
    else:
        remote_repo_sh = rp_str

    default_branch = repo_cfg.default_branch or "main"

    try:
        from coord.interactive import (  # noqa: PLC0415
            _holder_is_base_checkout,
            _remote_base_checkout_free_branch,
            find_remote_branch_holder,
        )
    except ImportError:
        return  # interactive module unavailable — skip gracefully

    holder = find_remote_branch_holder(machine.host, remote_repo_sh, branch)
    if holder is None or not _holder_is_base_checkout(holder):
        return  # not the base-checkout case

    res.findings.append(
        f"base checkout {holder!r} on {machine.host} is on branch {branch!r}"
        f" — this blocks worktree creation for {branch!r}"
    )
    if dry_run:
        res.findings.append(
            f"(dry-run) would checkout {default_branch!r} in {holder!r}"
            f" on {machine.host} to free the branch"
        )
        return

    freed = _remote_base_checkout_free_branch(
        machine.host, remote_repo_sh, default_branch,
    )
    if freed:
        res.actions_taken.append(
            f"freed base checkout {holder!r} on {machine.host}:"
            f" checked out {default_branch!r} (was on {branch!r})"
        )
    else:
        res.findings.append(
            f"could not auto-free base checkout on {machine.host} —"
            f" run manually: ssh {machine.host}"
            f" 'git -C {remote_repo_sh} checkout {default_branch}'"
        )
        res.needs_reset = True


def _do_reset(
    board, config, assignments, res: DiagnoseResult, *, stage: str,
    repo_name: str, issue_number: int, dry_run: bool,
) -> None:
    """Stage-aware, non-destructive reset (KEEP the branch + commits always).

    The shape of "reset" depends on the stage's state, not just on a live
    session: a completed REVIEW has no session to kill — its data lives in the
    board rows + #603 store — so resetting it means wiping that data so the
    stage goes back to grey/unrun and re-reviewable.
    """
    latest = _latest(assignments)
    if latest is None:
        res.findings.append(f"no {stage} stage to reset")
        res.recovered = True
        return

    if stage == "review":
        # #4427: a size-triage row needs its own reset shape — see
        # `_reset_size_triage_stage`'s docstring for why (no FK, no
        # `work`/`plan` row to key the generic review reset on).
        if _is_size_triage_row(latest):
            _reset_size_triage_stage(
                config, repo_name, issue_number, res,
                dry_run=dry_run, assignment=latest,
            )
            return
        # #3668: the latest review judged a superseded leg — the reset
        # target is the NEWEST leg (make it re-dispatchable), not the older
        # leg's review history.
        superseded_newest = _superseded_review_target(board, latest)
        if superseded_newest is not None:
            _reset_superseded_review(
                board, superseded_newest, res, dry_run=dry_run,
            )
            return
        # #1180: `_reset_review_stage`'s `assignment_id` means "the id of the
        # assignment BEING reviewed" — that's the FK the review rows carry and
        # the id the test-author/mock-author review_state reset keys on. But
        # STAGE_ASSIGNMENT_TYPES["review"] matches ('review','test-author',
        # 'mock-author'), so `latest` is EITHER:
        #   - the reviewed row itself (test-author/mock-author wedged before a
        #     review was ever dispatched — the JIT-slice case), or
        #   - a type='review' row, whose OWN id is meaningless here; the
        #     reviewed assignment is its `review_of_assignment_id` FK
        #     (set at review.py: review_of_assignment_id=completed.assignment_id).
        # Passing the review row's own id would match no FK, silently resetting
        # nothing — resolve the reviewed id explicitly.
        target_id = (
            latest.review_of_assignment_id
            if latest.type == "review" and latest.review_of_assignment_id
            else latest.assignment_id
        )
        # #3223: `latest` — NOT `target_id` — is the row whose SESSION might
        # still be live. When `latest.type == "review"`, `target_id` is the FK
        # to the (already-done) work row being reviewed; the live/wedged
        # process, if any, is the review leg itself (`latest`). Threaded
        # through separately so `_reset_review_stage` can stop the right
        # session before touching any row.
        _reset_review_stage(
            config, repo_name, issue_number, res,
            dry_run=dry_run, assignment_id=target_id, live_assignment=latest,
        )
        return
    if stage == "test":
        # #3305: thread `latest.assignment_id` through so a `test-author`/
        # `mock-author` reset — like the `review` reset above — only clears
        # the ONE JIT-slice row being diagnosed, not every sibling slice that
        # happens to share `issue_number` (the milestone tracking issue).
        _reset_test_stage(
            repo_name, issue_number, res,
            dry_run=dry_run, assignment_id=latest.assignment_id,
        )
        return

    # work / plan / merge — clear a live/phantom session, KEEP the branch.
    # (Merge reset deliberately does NOT un-merge; it only clears a stuck
    # session/row, so a clean re-attempt is possible without rewriting history.)
    if dry_run:
        res.findings.append("(dry-run) would reset: stop session, finalize, clear row — branch kept")
        res.needs_reset = True
        return
    if _session_state(latest, config) == "live" and _kill_session(latest, config):
        # #3223: `_kill_session` now covers both shapes — tmux for an
        # interactive pane, agent `POST /cancel/{id}` for a headless leg —
        # so the message no longer names a single mechanism.
        res.actions_taken.append("stopped the live session")
    try:
        res.actions_taken.append(f"finalized session ({_finalize_dead(latest, config)})")
    except Exception as exc:  # noqa: BLE001 — fall back to a direct terminal mark
        res.findings.append(f"finalize failed ({exc}); marking row terminal directly")
        _mark_terminal(latest, config)
        res.actions_taken.append("marked stage row terminal")
    res.reset_performed = True
    res.recovered = True
    res.branch_preserved = True
    res.actions_taken.append("branch preserved — stage is re-dispatchable")


def _session_may_be_live(assignment: "Assignment", config: "Config") -> bool:
    """Whether *assignment* might still have a running session, asked the way
    a DESTRUCTIVE reset needs it asked (#3223).

    Deliberately the single implementation both the dry-run preview and the
    real reset call, so the preview can never describe a different decision
    than the one that actually runs (#2085: one question, one answer).

    Two-step, in this order:

    1. A row whose ``status`` is already terminal (``dao.TERMINAL_STATUSES``
       — the canonical set, not a local re-list) has **no session to
       strand**: its finish was recorded by the agent, or by a reaper that
       had already confirmed the process was gone. Answer ``False`` without
       probing. This matters beyond tidiness — ``notify``'s
       ``review_done_no_verdict`` sweep resets a ``status="done"`` review on
       a schedule, and calls ``_reset_review_stage`` directly precisely to
       avoid paying an ssh/HTTP liveness probe per tick. Probing there would
       also *wedge that recovery*: an unreachable agent probes ``"unknown"``,
       and step 2 treats ``"unknown"`` as "might be live", so an
       already-finished review would refuse to reset for as long as its
       machine stayed down.
    2. Otherwise probe (:func:`_session_state`, which already covers the
       headless shape via the agent's own ``/status`` — #1658) and treat
       anything that is not a confirmed ``"dead"`` as possibly live.
       ``"unknown"`` counts as possibly-live on purpose: the caller is about
       to delete the only row ``coord stop`` could find this assignment by,
       and an unconfirmed guess is not grounds for that (#2096).
    """
    from coord.dao import TERMINAL_STATUSES  # noqa: PLC0415

    if assignment.status in TERMINAL_STATUSES:
        return False
    return _session_state(assignment, config) != "dead"


def _reset_review_stage(
    config, repo_name: str, issue_number: int, res: DiagnoseResult, *,
    dry_run: bool, assignment_id: str, live_assignment: "Assignment",
) -> None:
    """Wipe a completed review so the stage returns to grey + re-reviewable:
    delete the ``type='review'`` rows, reset the work's ``review_state``, and
    purge the #603 ``source='review'`` context entries (the operator's
    'completely cleared out' choice).  No branch/commits touched.

    #1180: ``assignment_id`` is **the id of the assignment being reviewed** —
    NOT the id of a ``type='review'`` row. It is threaded through to both the
    delete and the reset so a milestone tracking issue with multiple
    ``test-author``/``mock-author`` slices only has the *targeted* slice's
    review data touched — see ``state.delete_assignments_for_issue`` and
    ``state.reset_work_review_state`` docstrings for the aliasing hazard this
    guards against. ``work``/``plan`` behavior is unchanged (still issue-wide,
    which is safe for those types).

    ``live_assignment`` is a DIFFERENT id: it's the actual row whose SESSION
    might still be running — the review leg itself when one was dispatched
    (``latest.type == "review"``), or the same row as ``assignment_id`` for
    the JIT test-author/mock-author case. See ``_do_reset``'s #3223 note.

    Callers must resolve ``assignment_id`` themselves: the review stage's
    ``latest`` row can be either the reviewed assignment (test-author/
    mock-author, no review dispatched yet) or a ``type='review'`` row
    pointing at it via ``review_of_assignment_id`` — the two cases need
    different resolution. See ``_do_reset``.

    #3223: before touching any row, stop ``live_assignment``'s session if it
    might still be running — a headless review leg (``interactive=False``,
    the ordinary auto-loop shape) is a plain agent subprocess with no tmux
    session; the only way to reach it is the agent's own
    ``POST /cancel/{id}`` (``_kill_session`` now covers this). Order matters:
    cancel on the agent FIRST, then clear the board — reversing it destroys
    the only handle ``coord stop`` has to find the assignment by, converting
    a visible stall into an invisible orphan holding a worker slot forever.
    When the stop can't be confirmed, this reports why and returns WITHOUT
    deleting anything, leaving the row as the recovery handle it has to be.
    An ALREADY-TERMINAL ``live_assignment`` skips the stop (and its probe)
    entirely — see :func:`_session_may_be_live` for why that short-circuit
    is load-bearing for ``notify``'s ``review_done_no_verdict`` sweep, not
    merely an optimization.
    """
    from coord import state  # noqa: PLC0415

    if dry_run:
        tail = (
            "DELETE the review rows, reset work review_state → pending, "
            "and purge #603 review notes (box → grey, re-reviewable)"
        )
        if _session_may_be_live(live_assignment, config):
            msg = (
                f"(dry-run) would first stop {live_assignment.assignment_id}'s "
                f"live session, then {tail}"
            )
        else:
            msg = f"(dry-run) would {tail}"
        res.findings.append(msg)
        res.needs_reset = True
        return

    if _session_may_be_live(live_assignment, config):
        if _kill_session(live_assignment, config):
            res.actions_taken.append(
                f"stopped the live review session ({live_assignment.assignment_id})"
            )
        else:
            res.findings.append(
                f"could not stop {live_assignment.assignment_id}'s session — "
                "leaving the review row in place (it's the only handle "
                "`coord stop` has); resolve manually, e.g. `coord stop "
                f"{live_assignment.assignment_id}`, then re-run --reset"
            )
            res.needs_reset = True
            return

    deleted = state.delete_assignments_for_issue(
        repo_name, issue_number, types=("review",),
        review_of_assignment_id=assignment_id,
    )
    # #3206: VERIFY the delete actually persisted before reporting it as an
    # action taken — `delete_assignments_for_issue`'s own `cur.rowcount`
    # only proves the DELETE statement was issued and committed on ITS
    # connection; it is not proof the row is gone from the canonical board
    # (the coord-tui#49 `--reset` run reported "deleted 1 review row(s)"
    # while `f00d5e20670c` was still present, unchanged, on the daemon's
    # board immediately afterward). A re-read against the same predicate,
    # taken AFTER the write, is the observation #2096 requires before a
    # success line is trustworthy — the claim-release and review_state
    # writes below already get exactly this scrutiny implicitly, since
    # their own callers read the board fresh next; the delete's rowcount
    # was the one unverified "success" in this function.
    #
    # Scope note: this re-read uses the same `get_connection()` singleton,
    # in the same process, immediately after `conn.commit()` — within a
    # single connection it cannot observe a delete that "didn't stick" the
    # way the original coord-tui#49 evidence looked (the daemon's board
    # still showing the row afterward implies a *different* connection/
    # process saw stale state, not this one). What this DOES still catch:
    # a genuine concurrent insert/delete race from another connection or
    # process, and any future predicate mismatch between the delete and
    # this re-read. It is narrower than "verify the delete actually
    # persisted" sounds, but it's a real gate, not a tautology — see
    # `tests/test_diagnose.py`'s coverage that mocks
    # `delete_assignments_for_issue`'s rowcount to exercise the failure path.
    still_present = state.count_review_rows_for_reset(
        repo_name, issue_number, review_of_assignment_id=assignment_id
    )
    if still_present:
        res.actions_taken.append(
            f"delete requested for {deleted} review row(s), but "
            f"{still_present} still present on re-read — the row delete did "
            "NOT persist (#3206); stage grey/re-reviewable status below "
            "does not depend on this delete having landed"
        )
    else:
        res.actions_taken.append(f"deleted {deleted} review row(s) → stage grey")
    # #3113: the raw DELETE above never goes through
    # ``coord.issue_store._update_local_state`` — the ONLY other seam that
    # releases a ``review_claims`` row (on a review assignment's own
    # terminal-status write). A review still ``status="running"`` (a live or
    # wedged session — precisely what ``--reset`` exists to unstick) has its
    # row deleted here without ever releasing its claim, so every future
    # ``dispatch_review`` for this work assignment would lose
    # ``claim_review_dispatch`` forever and deny with the misleading "lost
    # the atomic dispatch-claim race" reason — even though nothing is
    # racing. Release explicitly; idempotent when no claim is held (a
    # completed/terminal review already released it via the hook above).
    state.release_review_dispatch_claim(assignment_id)
    # Confirm with a re-read rather than trusting the absence of an
    # exception — `release_review_dispatch_claim` is best-effort and never
    # raises, so a swallowed `database is locked` collision would otherwise
    # read as a clean release here.
    if state.has_review_claim(assignment_id):
        res.actions_taken.append(
            f"release requested for {assignment_id}'s review-dispatch claim, "
            "but it is still present on re-read — the release did NOT "
            "persist; dispatch_review may still deny with the misleading "
            "'lost the atomic dispatch-claim race' reason until it clears"
        )
    else:
        res.actions_taken.append(
            f"released any review-dispatch claim for {assignment_id}"
        )
    updated = state.reset_work_review_state(
        repo_name, issue_number, assignment_id=assignment_id
    )
    res.actions_taken.append(f"reset review_state→pending on {updated} work row(s) (re-reviewable)")
    purged = state.clear_issue_context_by_source(repo_name, issue_number, "review")
    res.actions_taken.append(f"purged {purged} #603 review note(s)")
    res.reset_performed = True
    res.recovered = True
    res.branch_preserved = True


def _reset_size_triage_stage(
    config, repo_name: str, issue_number: int, res: DiagnoseResult, *,
    dry_run: bool, assignment: "Assignment",
) -> None:
    """``--reset`` for a dead/stuck size-triage leg (#4427).

    Unlike an ordinary ``type='review'`` row, a size-triage dispatch
    (:func:`coord.decomposition_chat.dispatch_size_triage_review`) never
    reviewed another assignment — it has no ``review_of_assignment_id`` FK
    and there is no corresponding ``work``/``plan`` row for the issue
    either, since the preflight guard dispatches it BEFORE the issue's own
    work ever starts. ``_reset_review_stage``'s delete (keyed on that FK)
    and its ``reset_work_review_state`` call (keyed on a ``work``/``plan``
    row) both silently match zero rows against it — the incident this
    closes: a dead size-triage leg's row survived ``coord diagnose
    --reset`` untouched (``actions=4`` with every individual count at 0),
    repeating the same ``DispatchRefused`` every tick with nothing to ever
    clear it.

    Deleting the row by its OWN ``assignment_id`` is the whole fix: once
    it's gone, ``enforce_preflight_guard``'s ``matches``/``in_flight``
    lookup (keyed on ``review_target``) finds nothing for this issue and
    dispatches a fresh ``dispatch_size_triage_review`` on the very next
    drive-queue tick. No review-dispatch claim exists to release either —
    ``dispatch_size_triage_review`` never calls ``claim_review_dispatch``
    — and there is no #603 review-context to purge (a size-triage session
    posts no findings through that store).
    """
    from coord import state  # noqa: PLC0415

    assignment_id = assignment.assignment_id or ""
    if dry_run:
        tail = "DELETE the size-triage row (box → grey, re-triageable on the next tick)"
        if _session_may_be_live(assignment, config):
            msg = (
                f"(dry-run) would first stop {assignment_id}'s live session, "
                f"then {tail}"
            )
        else:
            msg = f"(dry-run) would {tail}"
        res.findings.append(msg)
        res.needs_reset = True
        return

    if _session_may_be_live(assignment, config):
        if _kill_session(assignment, config):
            res.actions_taken.append(
                f"stopped the live size-triage session ({assignment_id})"
            )
        else:
            res.findings.append(
                f"could not stop {assignment_id}'s session — leaving the "
                "size-triage row in place (it's the only handle `coord "
                f"stop` has); resolve manually, e.g. `coord stop "
                f"{assignment_id}`, then re-run --reset"
            )
            res.needs_reset = True
            return

    deleted = state.delete_assignments_for_issue(
        repo_name, issue_number, types=("review",), assignment_id=assignment_id,
    )
    # #3206-class re-read: verify the delete actually persisted rather than
    # trusting the DELETE statement's own rowcount (see
    # `_reset_review_stage`'s matching note for why that distinction
    # matters).
    still_present = state.count_review_rows_for_reset(
        repo_name, issue_number, assignment_id=assignment_id,
    )
    if still_present:
        res.findings.append(
            f"delete requested for {deleted} size-triage row(s), but "
            f"{still_present} still present on re-read — the row delete did "
            "NOT persist; --reset did not recover this issue"
        )
        res.needs_reset = True
        return
    res.actions_taken.append(
        f"deleted {deleted} size-triage row(s) → stage grey, "
        "re-triageable on the next drive-queue tick"
    )
    res.reset_performed = True
    res.recovered = True
    res.branch_preserved = True


def _reset_test_stage(
    repo_name: str, issue_number: int, res: DiagnoseResult, *,
    dry_run: bool, assignment_id: str | None = None,
) -> None:
    """Clear the Test-gate verdict so the issue is re-testable.  No code touched.

    #3305: *assignment_id* is the row being diagnosed (``latest.assignment_id``).
    ``state.reset_work_test_state`` blasts by ``issue_number`` alone for
    ``work``/``plan``/``epic-decompose`` (safe — issue_number uniquely
    identifies one work chain for those types) but requires *assignment_id*
    to touch a ``test-author``/``mock-author`` row, since those share
    ``issue_number`` across sibling JIT-slice assignments for the same
    milestone tracking issue.

    #3332: itemizes which rows were actually cleared, using
    ``state.test_reset_candidates`` — the same predicate
    ``reset_work_test_state`` writes against (#2096 "one question, one
    answer") — read BEFORE the write to see what carries a ``test_state``,
    then again AFTER to verify the clear persisted rather than trusting the
    UPDATE's bare ``rowcount``. A report of "cleared 3 work row(s)" with no
    way to tell which 3 (of however many share the issue) is exactly the gap
    #3332 flagged.
    """
    from coord import state  # noqa: PLC0415

    before = state.test_reset_candidates(
        repo_name, issue_number, assignment_id=assignment_id
    )
    had_state = [(aid, typ) for aid, typ, ts in before if ts]

    if dry_run:
        if had_state:
            listed = ", ".join(f"{aid} ({typ})" for aid, typ in had_state)
            res.findings.append(
                f"(dry-run) would clear test_state → re-testable on "
                f"{len(had_state)} row(s): {listed}"
            )
        else:
            res.findings.append(
                "(dry-run) would clear test_state → re-testable (no matching "
                "row currently carries one — this would be a no-op)"
            )
        res.needs_reset = True
        return

    updated = state.reset_work_test_state(
        repo_name, issue_number, assignment_id=assignment_id
    )
    after = state.test_reset_candidates(
        repo_name, issue_number, assignment_id=assignment_id
    )
    still_set = [(aid, typ) for aid, typ, ts in after if ts]
    cleared = [pair for pair in had_state if pair not in still_set]
    if still_set:
        listed = ", ".join(f"{aid} ({typ})" for aid, typ in still_set)
        res.actions_taken.append(
            f"reset requested for {updated} row(s), but test_state is still "
            f"set on re-read for: {listed} — the clear did NOT persist for "
            "these (#2096)"
        )
    if cleared:
        listed = ", ".join(f"{aid} ({typ})" for aid, typ in cleared)
        res.actions_taken.append(
            f"cleared Test verdict on {len(cleared)} work row(s) "
            f"(re-testable): {listed}"
        )
    elif not still_set:
        res.actions_taken.append(f"cleared Test verdict on {updated} work row(s) (re-testable)")
    res.reset_performed = True
    res.recovered = True
    res.branch_preserved = True


def _cleanup_issue(
    board,
    config,
    repo_name,
    issue_number,
    res: DiagnoseResult,
    *,
    dry_run: bool,
    reset: bool,
    skip_ids: set | None = None,
) -> None:
    """Always-on, issue-scoped DB *scan*: any OTHER phantom ``running`` rows for
    this issue whose session is dead are reported. They are only FINALIZED
    (a write) when *reset* is set.

    #1658: this sweep looks past the one row the operator explicitly asked to
    diagnose — at every other row for the issue — so a false "dead" verdict
    here (or a genuinely-live row this scan wasn't asked about) has no
    operator-reviewed finding backing it the way the targeted stage's own
    best-effort recovery does. That over-reach is exactly what turned a
    plain, no-flags ``coord diagnose --stage test`` into a write against a
    live headless review worker's row (finalized to ``failed`` mid-review):
    ``reset`` was ``False`` and it wrote anyway. Now a phantom found here is
    only a *recommendation* — ``needs_reset=True`` plus a finding telling the
    operator to re-run with ``--reset`` — unless ``--reset`` was already
    passed, in which case the existing finalize behaviour is unchanged.

    #2087 (fix-review nit): a sibling row on an unconfigured machine is a
    phantom too, by the same reasoning ``diagnose_stage`` already applies to
    the row it was explicitly asked about — but ``_session_state`` reports
    "unknown" (not "dead") for it, since a machine that isn't in
    ``coordinator.yml`` can't be probed at all. Before this, that "unknown"
    made this sweep silently skip it: a milestone tracking issue with a
    ``work`` row *and* a sibling ``smoke`` row, both on the same
    unconfigured machine, diagnosed with ``--stage work``, reported the
    ``work`` row correctly but said nothing about the ``smoke`` sibling.
    Flag it the same way regardless of session probe result — reuses
    ``_finalize_dead``, already safe for an unconfigured machine (no host to
    probe/ssh into; see ``_do_reset``'s identical use for the targeted row).
    """
    skip = skip_ids or set()
    for a in (board.active + board.completed):
        if a.issue_number != issue_number or a.repo_name != repo_name:
            continue
        if a.assignment_id in skip:
            continue
        if a.status not in ("running", "pending"):
            continue
        machine_unconfigured = (
            bool(a.machine_name) and _resolve_machine(config, a.machine_name) is None
        )
        if not machine_unconfigured and _session_state(a, config) != "dead":
            continue
        if machine_unconfigured:
            res.findings.append(
                f"cleanup: phantom {a.type} row {a.assignment_id} — machine "
                f"{a.machine_name!r} is not a configured machine (not in "
                "coordinator.yml)"
            )
        else:
            res.findings.append(f"cleanup: phantom {a.type} row {a.assignment_id} (session dead)")
        if not reset:
            res.findings.append(
                f"cleanup: would finalize phantom {a.type} row {a.assignment_id} "
                "— re-run with --reset to clear it"
            )
            res.needs_reset = True
            continue
        if dry_run:
            res.findings.append(f"(dry-run) would finalize phantom {a.type} row {a.assignment_id}")
            res.needs_reset = True
            continue
        try:
            _finalize_dead(a, config)
            res.actions_taken.append(f"cleanup: finalized phantom {a.type} row {a.assignment_id}")
        except Exception as exc:  # noqa: BLE001
            _mark_terminal(a, config)
            res.actions_taken.append(f"cleanup: marked phantom row {a.assignment_id} terminal ({exc})")


@dataclass(frozen=True)
class _OutputSignal:
    """What :func:`_last_output_at` was able to learn, and — crucially — WHY
    it came back empty when it did. A bare ``float | None`` can't carry that
    distinction, and #3222 review iteration 1 found that collapsing it lets a
    tight, review-oriented silence threshold misfire on a case it was never
    meant to judge (see :func:`_is_stale`)."""

    last_output_at: float | None
    # True  = the assignment's own agent answered `/status` and we could read
    #         its `active` list (whether or not this id was in it).
    # False = we affirmatively know the agent could NOT be asked (unreachable,
    #         no machine to resolve, or no assignment id at all).
    agent_reachable: bool


def _last_output_at(assignment: "Assignment", config: "Config") -> _OutputSignal:
    """The Unix timestamp of *assignment*'s most recent output, per its own
    agent's ``/status`` (``last_output_at`` — the agent stats its own log
    file's mtime, #1632; the same field :mod:`coord.notifier` reads for its
    output-silence probe), plus whether the agent could be reached at all.

    ``last_output_at`` is ``None`` when the machine can't be resolved, the
    agent is unreachable, or the agent's ``active`` list doesn't carry this
    id (already finished, never produced a byte of output yet, or — commonly
    — an interactive ``--review-of``/``--fix-of``/``--rework-of`` tmux pane
    that never went through ``AgentServer.assign()`` at all and so can
    NEVER appear there, see :mod:`coord.interactive`). The caller must not
    read a bare ``None`` as "silent" — :func:`_is_stale` uses
    ``agent_reachable`` to tell a confirmed-unreachable agent (where "unknown"
    is the only signal available) from a healthy, reachable one that simply
    never registered this id (where "unknown" means nothing at all) — the
    same distinction :mod:`coord.notifier.predicate` already draws for this
    exact question (``agent_reachable`` there, ``quiet_for is None``)."""
    if not assignment.assignment_id:
        return _OutputSignal(None, agent_reachable=False)
    machine = _resolve_machine(config, assignment.machine_name)
    if machine is None:
        return _OutputSignal(None, agent_reachable=False)
    from coord.network import fetch_status  # noqa: PLC0415

    result = fetch_status(machine)
    if not result.ok or result.data is None:
        return _OutputSignal(None, agent_reachable=False)
    active = result.data.get("active") or []
    for entry in active:
        if isinstance(entry, dict) and entry.get("id") == assignment.assignment_id:
            value = entry.get("last_output_at")
            try:
                last_output_at = None if value is None else float(value)
            except (TypeError, ValueError):
                last_output_at = None
            return _OutputSignal(last_output_at, agent_reachable=True)
    return _OutputSignal(None, agent_reachable=True)


def _is_stale(
    assignment: "Assignment",
    config: "Config",
    *,
    max_silence_secs: float | None = None,
    max_dispatch_age_hours: float = 12.0,
) -> bool:
    """A still-``live`` session that has gone SILENT for *max_silence_secs* is
    stale (wedged) — recovery can't safely finalize a live session, so these
    escalate to a reset offer.

    #3222: this used to measure ``time.time() - assignment.dispatched_at`` —
    how long ago the session *started* — against a 12h default. That is the
    wrong clock in both directions: a review wedged 51 minutes into a
    4-second-old dispatch read as fresh (51min < 12h) and was reported
    "healthy" (the coord-tui#81 incident this closes), while a
    long-but-healthy session past 12h and still emitting output every few
    seconds would have been flagged stale for no reason. ``dispatched_at``
    answers "how long has this run" — a question the docstring never asked;
    "is it doing anything" is answered by the agent's own output-silence
    gap, ``last_output_at`` (#1632), which is exactly the signal the
    original incident was diagnosed with by hand.

    ``max_silence_secs`` defaults to :data:`coord.notifier.baseline.
    SILENCE_CAP_SECS` (45 minutes) — the same ceiling the notifier's own
    output-silence probe uses for every assignment type, cold or warmed up
    (`silence_threshold` is clamped into ``[SILENCE_FLOOR_SECS,
    SILENCE_CAP_SECS]`` regardless of stratum). Reusing it rather than
    inventing a second constant means "how long is too long to be silent"
    has one answer in this codebase, not two that can drift apart — but that
    is ONLY the threshold for a session whose output gap is actually known.

    #3222 review iteration 1: when the output gap is unknown
    (``last_output_at is None``), that tight 45-minute threshold must NOT be
    reused for the ``dispatched_at`` fallback below, because ``None`` covers
    two very different cases and only one of them is evidence of anything:

    * The agent is confirmed unreachable (probe error, no machine, no id) —
      genuinely no signal, same as a fresh dispatch that hasn't posted status
      yet.
    * The agent is reachable and answered fine, but its ``active`` list
      simply doesn't list this id — which is the everyday shape of an
      interactive ``--review-of``/``--fix-of``/``--rework-of`` tmux pane
      (:mod:`coord.interactive`): those sessions never go through
      ``AgentServer.assign()``, so they can never appear in any agent's
      ``/status`` output, permanently, not transiently. Per the same
      distinction :mod:`coord.notifier.predicate` (#2609/#2657) already
      draws for this exact question, this is "unknown == fine", not
      "unknown == silent" — a healthy, reachable agent has told us nothing
      bad, it just isn't the one tracking this session.

    Both fall back to comparing ``dispatched_at`` against
    *max_dispatch_age_hours* (12h, the old default) rather than
    *max_silence_secs* — a human actively working a ``--review-of``/
    ``--fix-of`` pane for an hour must not be told it is "stale" just
    because the review-oriented silence threshold is short.
    """
    if max_silence_secs is None:
        from coord.notifier.baseline import SILENCE_CAP_SECS  # noqa: PLC0415

        max_silence_secs = SILENCE_CAP_SECS

    signal = _last_output_at(assignment, config)
    if signal.last_output_at is not None:
        return (time.time() - signal.last_output_at) > max_silence_secs
    if not assignment.dispatched_at:
        return False
    return (time.time() - assignment.dispatched_at) > max_dispatch_age_hours * 3600.0


# ── #2536: fleet-wide phantom-row self-heal sweep ───────────────────────────
#
# `_cleanup_issue` above already recovers phantom `running` rows — but only
# ONE issue at a time, and only when a human happens to run `coord diagnose
# <repo> <issue> --reset`. Nothing runs that recovery on its own, so a
# phantom row can sit indefinitely holding its repo's entire drive-queue
# concurrency slot (`coord/drive_queue.py`'s own capacity comment: "a drive
# whose observer died still holds its repo's slot until something reconciles
# it"). :func:`sweep_dead_running_rows` is that "something" — a fleet-wide,
# board-scanning counterpart callable periodically (see
# `coord.notify._sweep_phantom_rows`, which piggybacks it on
# `coord-notify.timer`'s existing 5-minute cadence) rather than only on
# operator demand.

# How far past a row's own needs-attention wall-clock threshold it must sit
# before this sweep will treat a CONFIRMED-dead session as safe to
# auto-heal. Two full `coord-notify.timer` cycles (5min cadence) of margin:
# large enough that `coord.notify.detect_needs_attention` has already had a
# full extra tick to flag (and a human a full extra tick to notice) the same
# row via the existing `needs_attention` comment before this sweep ever
# touches it, small enough that a genuinely dead row doesn't sit much longer
# than it already would have. Never a substitute for the liveness check
# below — a row can be arbitrarily old and still left alone if its session
# reads "live" or "unknown".
PHANTOM_HEAL_BUFFER_SECONDS = 600.0

# #4141: how many CONSECUTIVE sweep passes must agree a row is dead
# (`_session_state` AND `_confirm_dead_via_assignment_endpoint` both reading
# "dead") before it is safe to heal. One confirmed-dead read is never
# enough on its own — the exact window `PHANTOM_HEAL_BUFFER_SECONDS` can't
# close is a real completion landing in the few seconds between this
# sweep's liveness probe and its own heal write, which reads identically to
# "dead" on a single pass (#2870/#2985/#2986/#2991/#3007, all around
# 56-69m). A row that reads anything other than dead on any pass — "live",
# "unknown", or not swept at all that cycle — resets its streak to zero
# (the pruning pass at the end of `sweep_dead_running_rows`), so this is
# never "two dead reads ever", only two IN A ROW.
PHANTOM_DEAD_CONFIRM_PASSES = 2


def _phantom_miss_state_path() -> Path:
    from coord.state import COORD_DIR  # noqa: PLC0415

    return COORD_DIR / "phantom_dead_misses.json"


def _load_phantom_miss_counts() -> dict[str, int]:
    """Durable cross-process, cross-call miss counter for #4141's
    two-consecutive-passes gate.

    `sweep_dead_running_rows` deliberately never mutates `board`/the
    `assignments` table on anything short of an actual heal (see that
    function's own docstring) — writing a per-row counter through the same
    seam would reintroduce exactly the "is this a reconcile-safe mutation"
    question that design avoids. A small JSON file under `~/.coord/` is its
    own narrow, self-contained store instead — the same shape
    `coord.agent_app._write_last_update`/`_read_last_update` already use for
    comparable small operational state — and both of this sweep's callers
    (`coord notify`'s periodic one-shot CLI invocation and
    `coord.serve_app`'s long-lived daemon tick) run on the one machine that
    hosts the canonical board, so a local file is visible to both.
    """
    try:
        data = json.loads(_phantom_miss_state_path().read_text())
    except Exception:  # noqa: BLE001 — missing/corrupt file: start from empty
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, (int, float)):
            out[k] = int(v)
    return out


def _save_phantom_miss_counts(counts: dict[str, int]) -> None:
    path = _phantom_miss_state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(counts))
        tmp.replace(path)
    except Exception:  # noqa: BLE001 — best-effort; losing this just re-arms the gate
        pass


@dataclass
class PhantomRowHeal:
    """One board row this sweep confirmed dead, aged out past its own
    needs-attention threshold, and healed automatically (or, in a dry run,
    WOULD heal) — see :func:`sweep_dead_running_rows`."""

    assignment_id: str
    machine_name: str
    repo_name: str
    issue_number: int
    stage: str
    detail: str
    action: str = ""


def sweep_dead_running_rows(
    board: "Board",
    config: "Config",
    *,
    now: float | None = None,
    dry_run: bool = False,
) -> list[PhantomRowHeal]:
    """The automatic counterpart to a human running ``coord diagnose <repo>
    <issue> --reset`` on a phantom ``running`` row (#2536).

    Scans every ``running``/``pending`` row on *board* (fleet-wide, not
    scoped to one issue — unlike :func:`_cleanup_issue`) and, for each,
    applies the same guards a careful human would before touching a row
    that merely *looks* wedged:

    1. **Confirmed dead, never ambiguous** — liveness is read via
       :func:`_session_state` (tmux first, local or remote, falling back to
       the assignment's own recorded machine's ``/status``), and only a
       ``"dead"`` verdict is actionable. ``"unknown"`` (an unresolvable or
       unconfigured machine, an unreachable agent, a probe error) is always
       left alone, exactly like ``"live"`` — the same #1870 caution
       ``coord/drive_queue.py`` documents ("liveness cannot be verified from
       here, so this is UNKNOWN, not dead") applies here too: only the
       assignment's own recorded machine can make this call.
    2. **Cross-checked against the agent's own per-id record** (#4141) —
       :func:`_confirm_dead_via_assignment_endpoint` asks ``GET
       /assignments/<id>`` directly, which (unlike ``/status``'s ``active``
       snapshot) still answers for an assignment that reached a terminal
       state on the agent moments ago. Only a ``"dead"`` read here too is
       actionable.
    3. **Two consecutive sweep passes must agree** (#4141) — a single
       confirmed-dead pair of reads is never enough on its own; see
       :data:`PHANTOM_DEAD_CONFIRM_PASSES`'s docstring for why. The streak
       is a small JSON file (:func:`_load_phantom_miss_counts`), not a board
       mutation, so a row that reads anything else on an intervening pass
       resets to zero.
    4. **Aged out, not merely between turns** — the row must be running
       longer than its own ``config.pipeline.attention_threshold_for(...)``
       (the same wall-clock threshold
       :func:`coord.notify.detect_needs_attention` uses) PLUS
       :data:`PHANTOM_HEAL_BUFFER_SECONDS` of margin, so a session that is
       merely idle between turns or briefly disconnected is never raced.

    Recovery, once every guard passes, is byte-for-byte
    :func:`_finalize_dead` — the exact non-destructive action ``coord
    diagnose --reset`` runs for a phantom row: branch and commits are always
    preserved, and the stage becomes re-dispatchable. Writes go through the
    same seam (``issue_store``, not ``save_board``) :func:`_cleanup_issue`
    already uses, so this function never mutates *board* and the caller
    does not need to persist it. Freeing the row's repo's drive-queue slot
    is then a side effect of the write, not something this function or its
    caller has to do explicitly — the next board read simply no longer
    counts the row as ``running``.

    *dry_run* previews against the miss-counter file exactly as read (so a
    row already one pass into its streak from real sweeps shows accurately
    as "would heal"), but never writes it back — a preview must not itself
    arm or disarm the real gate.

    Returns one :class:`PhantomRowHeal` per row healed (or, when *dry_run*,
    per row that WOULD be healed), so the caller can post a GitHub comment
    recording it — mirroring the existing ``needs_attention`` comment's
    posture, but reporting an action already taken rather than only a
    finding.
    """
    if now is None:
        now = time.time()

    miss_counts = _load_phantom_miss_counts()
    dead_candidate_ids: set[str] = set()

    healed: list[PhantomRowHeal] = []
    seen_ids: set[str] = set()
    for a in (board.active + board.completed):
        if a.status not in ("running", "pending"):
            continue
        if not a.assignment_id or a.assignment_id in seen_ids:
            continue
        seen_ids.add(a.assignment_id)
        if not a.dispatched_at:
            continue  # nothing to compute an age from — never guess

        threshold = config.pipeline.attention_threshold_for(
            a.type or "work",
            provider_name=a.provider_name,
            review_of_assignment_id=a.review_of_assignment_id,
        )
        if threshold == float("inf"):
            continue  # interactive session type — no wall-clock concept
        running_for = now - a.dispatched_at
        if running_for <= threshold + PHANTOM_HEAL_BUFFER_SECONDS:
            continue  # not aged out yet — don't race a session between turns

        if _session_state(a, config) != "dead":
            # "unknown" or "live" — only ever act on a CONFIRMED-dead read,
            # never an ambiguous one (#1870/#2536).
            continue

        machine = _resolve_machine(config, a.machine_name)
        if _confirm_dead_via_assignment_endpoint(a, machine) != "dead":
            # The owning agent still has SOME record of this id (active, or
            # a completion that hasn't reconciled yet) — never heal on this
            # pass; let the ordinary completion path land it instead (#4141).
            continue

        dead_candidate_ids.add(a.assignment_id)
        miss_count = miss_counts.get(a.assignment_id, 0) + 1
        if miss_count < PHANTOM_DEAD_CONFIRM_PASSES:
            # First confirmed-dead pass — record the streak and wait for a
            # second CONSECUTIVE pass to agree before touching anything.
            if not dry_run:
                miss_counts[a.assignment_id] = miss_count
            continue

        detail = (
            f"{a.type or 'work'} row running {running_for / 60.0:.0f}m "
            f"(past its {threshold / 60.0:.0f}m needs-attention threshold + "
            f"{PHANTOM_HEAL_BUFFER_SECONDS / 60.0:.0f}m buffer) — session "
            f"confirmed dead on machine {a.machine_name!r} and by its own "
            f"agent across {miss_count} consecutive sweep passes"
        )
        if dry_run:
            healed.append(PhantomRowHeal(
                assignment_id=a.assignment_id,
                machine_name=a.machine_name or "unknown",
                repo_name=a.repo_name,
                issue_number=a.issue_number,
                stage=a.type or "work",
                detail=detail,
                action="(dry-run) would finalize the phantom session",
            ))
            continue

        miss_counts.pop(a.assignment_id, None)

        # #4140: capture whatever cost/token signal the log still carries
        # BEFORE finalizing — once the row goes terminal nothing else ever
        # revisits it for cost (see _capture_cost_before_heal's docstring).
        _capture_cost_before_heal(a, config)

        try:
            action = f"finalized phantom session ({_finalize_dead(a, config)})"
        except Exception as exc:  # noqa: BLE001 — fall back to a direct terminal mark
            _mark_terminal(a, config)
            action = f"finalize failed ({exc}); marked row terminal directly"

        healed.append(PhantomRowHeal(
            assignment_id=a.assignment_id,
            machine_name=a.machine_name or "unknown",
            repo_name=a.repo_name,
            issue_number=a.issue_number,
            stage=a.type or "work",
            detail=detail,
            action=action,
        ))

    if not dry_run:
        # Reset the streak for any id this pass no longer confirms dead
        # (healed-and-popped above, or simply not a dead candidate this
        # time) — the gate is "two IN A ROW", never "two ever".
        for aid in list(miss_counts):
            if aid not in dead_candidate_ids:
                del miss_counts[aid]
        _save_phantom_miss_counts(miss_counts)

    return healed


# ── #2803: fleet-wide stuck test_state='running' watchdog ───────────────────
#
# `test_state='running'` is the marker `dispatch_smoke` stamps on the PARENT
# work row the instant it dispatches a Test-stage (`type="smoke"`) child
# (`coord/smoke.py`, #1426) — transient by design, meant to be cleared only
# by an inbound verdict. `_recover_test` above already resolves the
# contradiction when the child died `failed`/`cancelled` without ever
# reporting pass/fail, but only when a HUMAN happens to run `coord diagnose
# <repo> <issue> --stage test`, and only for that one narrow terminal shape.
# Nothing ran it on its own, and nothing at all covered a child that reached
# `status="done"` (the child believes it succeeded, but the write that
# should have carried its verdict onto the parent never landed — the DB-lock
# class of loss #2802 hardened the write path against, going forward) or a
# parent with no Test-stage child at all.
#
# Before this, the only thing that ever noticed a row stuck this way was
# #2273's 240-minute drive-session deadline — by which point the owning
# drive had burned its whole attempt budget, gone `blocked`, and blocked
# every `after=`-chained row behind it too (vimcode#555, 2026-08-26: five
# rows, ~4h). Worse, the deadline's own message ("no assignment was ever
# created for this run") and `coord drive-queue diagnose`'s independent
# re-derivation ("gate-blocked") both misdirect — a Test-stage assignment
# plainly WAS created, and neither name the stuck row at all.
# :func:`sweep_stuck_test_state_rows` is the automatic, fleet-wide
# counterpart — a bounded grace window measured from the actual cause, not a
# fixed 240-minute wait, and a message that names the stuck row and its
# child's real status.

# How long to wait, after the Test-stage child itself went terminal (or —
# for the "no child was ever created" case — after the parent work row
# itself went terminal), before treating a still-`running` parent
# `test_state` as a lost verdict rather than the ordinary, bounded
# propagation lag every terminal Test-stage completion has (see
# `coord.drive._decide_test`'s own comment: "a fresh `done` smoke completion
# has an expected, bounded propagation lag ... that is NOT this bug").
# Deliberately smaller than `PHANTOM_HEAL_BUFFER_SECONDS` above: that buffer
# guards against racing a session that might still be ALIVE; this one only
# ever looks at a child that has ALREADY reached a terminal status, so the
# only thing being waited out here is a slow write, never a slow worker.
#
# The sweep only ever touches a parent still pinned at `"running"` (its entry
# guard skips every other `test_state`, `None` included). A Test leg's own
# row carrying `test_state=None` is normal — its verdict lands on the parent,
# not on itself (`coord gates` labels those rows to say so).
STUCK_TEST_STATE_GRACE_SECONDS = 600.0  # 10 minutes


@dataclass
class StuckTestStateHeal:
    """One work row this sweep found wedged at ``test_state='running'`` well
    past its Test-stage child's own resolution, and cleared (or, in a dry
    run, WOULD clear) for a fresh Test-stage dispatch (#2803).

    Mirrors :class:`PhantomRowHeal`'s shape so ``coord notify`` can post one
    comment per row the same way.
    """

    assignment_id: str
    machine_name: str
    repo_name: str
    issue_number: int
    detail: str
    action: str = ""


#: Sentinel anchor id for :func:`_stuck_test_state_heal_marker` /
#: :func:`_already_healed_against` when there is no Test-stage child at all
#: (:func:`_latest_smoke_child` returned ``None``) — the "no child found"
#: classification in :func:`sweep_stuck_test_state_rows` has no real
#: assignment id to key the re-heal guard on, so it uses this fixed string
#: instead. Never collides with a real assignment id (those are
#: ``uuid.uuid4().hex``-derived, never this literal).
_NO_SMOKE_CHILD_MARKER_ID = "no-smoke-child"


def _stuck_test_state_heal_marker(child_assignment_id: str) -> str:
    """The marker embedded in a parent row's ``test_reason`` recording that
    *this exact* Test-stage child (or, for
    :data:`_NO_SMOKE_CHILD_MARKER_ID`, the "no child at all" case) was
    already resolved by this sweep (#3453).

    Before this, a parent whose ``test_state`` reads ``"running"`` again
    (whatever re-stamps it without ever dispatching a fresh Test-stage
    child — #3453 does not chase that separate bug, only guards against its
    consequence here) with the SAME latest child still on file (or still no
    child at all) would be "healed" all over again on the very next tick:
    :func:`_latest_smoke_child` has nothing new to return, so the anchor is
    still hours past :data:`STUCK_TEST_STATE_GRACE_SECONDS` and the row
    re-heals immediately — quadraui#1077 posted ``stuck_test_state_healed``
    five times in five minutes naming the identical child, each firing
    spending one more tick of the #3315 environmental-retry budget until it
    parked a branch whose Test stage had, in fact, already passed.

    Checked via :func:`_already_healed_against` before any write for this
    child is attempted — a parent whose current ``test_reason`` already
    carries this marker for the CURRENT latest child (or the "no child"
    sentinel) is left alone: no write, no tally, no duplicate heal.

    Every classification branch in :func:`sweep_stuck_test_state_rows` embeds
    this marker and checks the guard — not just the ``status=="done"`` one.
    The #3182 fan-out sub-case cannot build its own ``test_reason`` (that text
    belongs to :func:`coord.smoke.finalize_smoke_fanout`), so it stamps the
    marker on in a second, verdict-preserving write via
    :func:`_stamp_fanout_heal_marker`. The ``failed``/``cancelled`` branch's
    recovery text is folded
    through :func:`coord.reconcile.propagate_smoke_terminal_failure`, which
    classifies environmental-vs-work itself (#1590): when that classifies as
    WORK, the marker (embedded in the ``failure_reason`` passed through)
    lands verbatim in the row's final ``test_reason`` and the guard is fully
    effective on the next tick; when it classifies as ENVIRONMENTAL instead,
    that function's own environmental-branch text is built from its
    *classification*, not the raw ``failure_reason`` string handed to it, so
    the marker does not survive into the written ``test_reason`` for that
    sub-case. That narrower gap is a `coord.reconcile` seam limitation, not
    something this module can close without changing a function shared by
    `_recover_test`/`_reconcile_no_agent_record` — tracked, not silently
    dropped.
    """
    return f"[[stuck-test-state-healed:{child_assignment_id}]]"


def _already_healed_against(test_reason: str | None, child_assignment_id: str) -> bool:
    """``True`` when *test_reason* already carries the #3453 marker for
    *child_assignment_id* — i.e. this sweep already resolved the parent
    against this exact Test-stage child (or, for
    :data:`_NO_SMOKE_CHILD_MARKER_ID`, the "no child at all" case) once and
    must not do it again."""
    return bool(test_reason) and _stuck_test_state_heal_marker(child_assignment_id) in test_reason


def _latest_smoke_child(board: "Board", parent_id: str) -> "Assignment | None":
    """The most recently dispatched ``type="smoke"`` row for *parent_id*, or
    ``None``.

    Picks the newest by ``dispatched_at`` rather than the first match — a
    work row can carry more than one Test-stage leg over its lifetime
    (#2272's mute-leg retries), and resolving against a stale earlier leg
    would misreport (or, worse, mis-clear) the CURRENT leg's outcome.

    Ties on ``dispatched_at`` (including the ``or 0.0`` fallback for legs
    with no timestamp at all) break first-max-wins, per Python's ``max()``
    semantics — harmless in practice (two legs would need the same
    wall-clock second, or both be missing a timestamp), not a claim that a
    tie is meaningfully ordered.
    """
    candidates = [
        a for a in (board.active + board.completed)
        if a.type == "smoke" and a.review_of_assignment_id == parent_id
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda a: a.dispatched_at or 0.0)


def _stamp_fanout_heal_marker(
    parent_id: str, observed_state: str, child_assignment_id: str,
) -> None:
    """Append this sweep's #3453 re-heal marker for *child_assignment_id* to a
    fan-out parent's ``test_reason``, leaving *observed_state* and the rest of
    the text (crucially the leading ``[[smoke-fanout:...]]`` manifest) intact.

    :func:`coord.smoke.finalize_smoke_fanout` owns the fan-out parent's
    ``test_reason`` and writes its own text (manifest line, headline, per-leg
    summary) with no knowledge of this module's marker — so the
    ``fanout_finalize`` branch of :func:`sweep_stuck_test_state_rows` cannot
    embed the marker the way the other three classification branches do
    (they build the ``failure_reason``/``test_reason`` string themselves).
    This stamps it on in a second, verdict-preserving write instead, so the
    :func:`_already_healed_against` guard is as effective for fan-out parents
    as it is everywhere else.

    Purely a duplicate-heal suppressor: best-effort, never raises, and never
    changes the verdict. The marker is APPENDED so the manifest stays at
    position 0 where :func:`coord.smoke._parse_fanout_manifest` (an anchored
    ``match``) still finds it. A ``test_reason`` that reads back as ``None``
    (absent row, NULL column, or a degraded remote read — indistinguishable
    through this seam) is left completely alone rather than overwritten with a
    bare marker: dropping a real aggregate's headline and manifest to win a
    duplicate-comment guard would be a far worse trade.
    """
    from coord.state import (  # noqa: PLC0415
        load_assignment_test_reason,
        record_test_verdict,
    )

    marker = _stuck_test_state_heal_marker(child_assignment_id)
    try:
        reason = load_assignment_test_reason(parent_id)
        if reason is None:
            log.warning(
                "sweep_stuck_test_state_rows: finalized the fan-out verdict "
                "for %s but could not read its test_reason back to stamp the "
                "#3453 re-heal marker — leaving the reason untouched",
                parent_id,
            )
            return
        if marker in reason:
            return
        record_test_verdict(
            assignment_id=parent_id,
            test_state=observed_state,
            test_reason=f"{reason}\n{marker}",
        )
    except Exception as exc:  # noqa: BLE001 — never sink the sweep
        # The fold itself already landed and was confirmed; failing to stamp
        # the marker only risks ONE duplicate heal report on a later tick if
        # something re-stamps `test_state` back to `running`. Never worth
        # losing the heal we did achieve.
        log.warning(
            "sweep_stuck_test_state_rows: could not stamp the #3453 re-heal "
            "marker on %s (%s) — the fan-out verdict itself stands",
            parent_id, exc,
        )


def _heal_stuck_xcheck_row(
    w: "Assignment", board: "Board", *, dry_run: bool,
) -> "StuckTestStateHeal | None":
    """Resolve a work row wedged at ``test_state='running'`` with an
    in-flight #4098 pre-Test cross-platform precheck manifest
    (``[[xcheck:...]]``), by deferring entirely to
    :func:`coord.smoke._resolve_cross_platform_precheck` — see
    :func:`sweep_stuck_test_state_rows`'s call site for why the generic
    fan-out/single-leg classification there must never run against this
    manifest shape.

    Unlike every other branch of :func:`sweep_stuck_test_state_rows`, this
    has no :data:`STUCK_TEST_STATE_GRACE_SECONDS` gate: the resolver is
    already idempotent and side-effect-free while genuinely waiting (it
    returns ``"pending"`` without writing anything — see
    :func:`coord.smoke._classify_xcheck_legs`), so calling it on every
    sweep tick can never misclassify early the way the other branches'
    elapsed-time gate exists to guard against.

    Returns ``None`` when there is nothing to report: the round is still
    genuinely pending, or (live only) the resolver's write could not be
    confirmed by a re-read (#2096 — a heal is reported only once the
    verdict is actually observable on the row).
    """
    from coord.smoke import _classify_xcheck_legs, _parse_xcheck_manifest  # noqa: PLC0415

    legs = _parse_xcheck_manifest(w.test_reason)
    if not legs:
        return None  # malformed/empty manifest — nothing to resolve

    if dry_run:
        outcome, _failed, _dead = _classify_xcheck_legs(legs, board)
        if outcome == "pending":
            return None
        return StuckTestStateHeal(
            assignment_id=w.assignment_id,
            machine_name=w.machine_name or "unknown",
            repo_name=w.repo_name,
            issue_number=w.issue_number,
            detail=(
                "test_state='running' with an in-flight #4098 pre-Test "
                f"cross-platform precheck round that resolves {outcome!r} "
                "on a live re-check"
            ),
            action=(
                f"(dry-run) would resolve the #4098 precheck round "
                f"({outcome!r}) via coord.smoke._resolve_cross_platform_precheck"
            ),
        )

    from coord.smoke import _resolve_cross_platform_precheck  # noqa: PLC0415
    from coord.state import load_assignment_test_state  # noqa: PLC0415

    outcome = _resolve_cross_platform_precheck(w, board)
    if outcome not in ("failed", "passed"):
        return None  # still pending, or a live re-read found no manifest
        # after all — nothing healed this tick.

    # #2096: confirm the write actually landed before crediting a heal —
    # the same discipline every other branch of this sweep follows.
    try:
        observed = load_assignment_test_state(w.assignment_id)
    except Exception as exc:  # noqa: BLE001 — never sink the sweep
        log.warning(
            "sweep_stuck_test_state_rows: could not confirm the resolved "
            "#4098 precheck verdict for %s (%s) — not reporting a heal",
            w.assignment_id, exc,
        )
        return None
    if outcome == "failed" and observed != "failed":
        return None
    if outcome == "passed" and observed is not None:
        # The resolver clears a pass (or a dead-leg fail-open) back to
        # `None` — if it's anything else the clear never landed.
        return None

    return StuckTestStateHeal(
        assignment_id=w.assignment_id,
        machine_name=w.machine_name or "unknown",
        repo_name=w.repo_name,
        issue_number=w.issue_number,
        detail=(
            "test_state='running' with an in-flight #4098 pre-Test "
            f"cross-platform precheck round — resolved {outcome!r}"
        ),
        action=(
            f"resolved the #4098 pre-Test cross-platform precheck round "
            f"({outcome!r}) via coord.smoke._resolve_cross_platform_precheck"
        ),
    )


def _recover_smoke_verdict_from_leg_log(
    work: "Assignment", smoke: "Assignment", config: "Config",
) -> tuple[str, str, str | None] | None:
    """Best-effort recovery of a Test-stage child's own ``SMOKE:`` marker
    straight from its log, for a child that reached ``status == "done"``
    with no structured verdict on its own row (``smoke.test_state`` is
    ``None``).

    That is the ordinary, by-design state for a single (non-fan-out) leg:
    ``coord.notify._record_smoke_verdict`` always writes an ordinary leg's
    verdict straight onto the PARENT row, never onto the leg's own row. When
    that parent write is the one that gets lost, the caller's "propagate the
    child's own recorded verdict" path has nothing to propagate — the
    child's own row was never going to carry one — and would otherwise
    read an unambiguous, already-completed ``SMOKE: pass``/``SMOKE: fail``
    as "no verdict ever recorded anywhere" and discard it for an
    environmental clear.

    The marker-to-verdict mapping itself is
    ``coord.notify.smoke_marker_verdict_write`` — the same function
    ``_record_smoke_verdict``'s live reap path calls — so a ``baseline-red``
    recovery carries the same ``test_confirmation`` the merge gate's
    bypass annotation depends on (#3378), a ``pass`` recovery goes through
    the same #3455 native-verification downgrade a live pass would, and a
    ``fail`` recovery persists the same ``test_output`` file and setup-
    failure reclassification (#3949) a live failure would. *work* is the
    PARENT work row (never *smoke*'s own id) — that is where the recovered
    ``test_output`` file for a ``fail`` verdict must land, matching where
    the caller's own ``record_test_verdict`` write below lands.

    Returns ``(test_state, reason, test_confirmation)`` — *test_state* one
    of ``"passed"``/``"failed"``/``"skipped"``, with a short human-readable
    *reason* quoting the recovered marker, and *test_confirmation* one of
    ``coord.confirm_test.TEST_CONFIRMATION_VALUES`` or ``None`` — or
    ``None`` entirely when no marker could be recovered (the machine is
    unknown/unreachable, the agent has already pruned this leg from its own
    history, or the leg genuinely never printed one, or it printed a
    ``harness-crash`` marker with no assertion signal to grade). ``None``
    here means "cannot tell", and the caller's existing environmental-clear
    fallback applies exactly as it did before this recovery attempt existed
    — this never fabricates a pass.

    Deliberately not a live out-of-band re-confirmation
    (``coord.notify._run_pass_confirmation``): every Test-stage dispatch
    this codebase makes sets ``plain_runner=True`` unconditionally, so the
    leg's own exit code is already a direct observation, not a worker's
    self-report — there is nothing to re-confirm, and spending this
    fleet-wide watchdog's own tick on a real rebuild per stuck row would be
    a severe, unintended cost regression. ``smoke_marker_verdict_write``'s
    own ``pass`` branch reaches the identical conclusion internally (its
    plain-runner short-circuit inside ``_confirmed_pass_verdict_core``), so
    this is not a second, diverging judgment call — just the one
    ``smoke_marker_verdict_write`` already makes, stated here for why no
    extra live round-trip precedes the call.
    """
    from coord.progress import parse_smoke_verdict_from_agent  # noqa: PLC0415

    if not smoke.assignment_id or not smoke.machine_name:
        return None
    machine = next(
        (m for m in config.machines if m.name == smoke.machine_name), None
    )
    if machine is None:
        return None
    try:
        verdict = parse_smoke_verdict_from_agent(machine.host, smoke.assignment_id)
    except Exception:  # noqa: BLE001 — best-effort; any failure means "cannot tell"
        return None
    if verdict is None:
        return None
    if verdict.kind not in ("pass", "fail", "baseline-red"):
        # harness-crash: no assertion signal to grade — leave this to the
        # caller's existing environmental-clear fallback rather than invent
        # a third interpretation here.
        return None

    from coord.notify import Transition, smoke_marker_verdict_write  # noqa: PLC0415

    transition = Transition(
        assignment_id=smoke.assignment_id,
        machine_name=smoke.machine_name,
        repo_name=smoke.repo_name,
        issue_number=smoke.issue_number,
        event="completion",
        exit_code=None,
    )
    entry = {"branch": smoke.branch, "spec": {"plain_runner": True}}
    try:
        state, reason, confirmation = smoke_marker_verdict_write(
            verdict, transition, entry, work.assignment_id,
        )
    except Exception:  # noqa: BLE001 — best-effort; any failure means "cannot tell"
        return None
    return (
        state,
        f"recovered this leg's own SMOKE: {verdict.kind} marker from its "
        f"log: {reason}",
        confirmation,
    )


def sweep_stuck_test_state_rows(
    board: "Board",
    config: "Config",
    *,
    now: float | None = None,
    dry_run: bool = False,
) -> list[StuckTestStateHeal]:
    """The automatic counterpart to a human running ``coord diagnose <repo>
    <issue> --stage test`` on a work row wedged at ``test_state='running'``
    (#2803) — see the module-level comment above for the full incident this
    closes.

    Scans every ``status="done"`` work-like row on *board* whose
    ``test_state == "running"`` (fleet-wide, not scoped to one issue — like
    :func:`sweep_dead_running_rows`). For each, classifies via its latest
    Test-stage (``type="smoke"``) child:

    * **No child found at all** — the ``dispatch_smoke``-stamped marker
      exists with nothing behind it (a lost row). Always resolved
      environmentally (never a work failure — there is no worker output to
      even blame).
    * **Child reached ``status in ("failed", "cancelled")``** — mirrors
      ``_recover_test``'s existing classification exactly (environmental vs.
      work, decided by :func:`coord.failure_class.classify_failure` from the
      child's own ``failure_reason``), just fleet-wide and automatic instead
      of issue-scoped and manual.
    * **Child reached ``status == "done"`` with its own recorded verdict**
      (``test_state`` already ``"passed"``/``"failed"``/``"skipped"``/
      :data:`coord.smoke.TEST_STATE_BLOCKED` on the CHILD's own row — all four
      of the terminal verdicts ``finalize_smoke_fanout``'s own severity fold
      recognizes, ``"blocked"`` very much included: #2272's mute-leg path
      terminates a leg with exactly ``status="done"``,
      ``test_state="blocked"``) — the write that was lost is the FOLD onto the
      parent, not the verdict itself (#3453). For a single-leg row, propagate
      that recorded verdict onto the parent verbatim; never re-classify it as
      environmental and never spend a #3315 retry-budget tally on it —
      nothing died, a verdict just never reached the row that gates the
      merge. **For a #3182 fan-out parent** (its ``test_reason`` carries a
      ``[[smoke-fanout:...]]`` manifest, :func:`coord.smoke._parse_fanout_manifest`)
      the latest child found here is only ONE capability-partition leg —
      :func:`_latest_smoke_child` picks it purely by ``dispatched_at``, which
      says nothing about whether every OTHER leg in the manifest has
      reported, let alone what any of them said. Propagating that one leg's
      verdict verbatim would let whichever leg happens to have been
      dispatched last silently decide the whole row's aggregate, masking a
      still-running or already-FAILED sibling. This sweep never does that:
      for a fan-out parent it instead defers to
      :func:`coord.smoke.finalize_smoke_fanout` — the one place that already
      folds every named leg with worst-wins severity
      (``failed`` > ``blocked`` > ``skipped`` > ``passed``) — and only
      reports (or, live, writes) a heal once every leg in the manifest is
      itself terminal; while any sibling is still outstanding this is a
      silent no-op each tick, spending no write and no #3315 tally. It is
      also a silent no-op when a live re-read shows the parent already
      carries a terminal verdict (a human's ``coord test`` override, or
      another process's fold): ``finalize_smoke_fanout`` protects that value,
      so reporting a heal for it would credit this sweep with a verdict it
      did not produce.
    * **Child reached ``status == "done"`` with no verdict of its own
      either** — the ordinary state for a single (non-fan-out) leg, whose
      verdict (when the live reap succeeds) is written straight onto the
      PARENT and never onto the leg's own row. Before concluding the
      verdict is genuinely lost, :func:`_recover_smoke_verdict_from_leg_log`
      re-derives it straight from the leg's own ``SMOKE:`` marker (the same
      marker the live reap path reads) and, if found, propagates it exactly
      like the "child's own recorded verdict" case above. Only when that
      recovery also comes back empty (the machine is unreachable, the
      agent has already pruned the leg's history, or it genuinely never
      printed a marker) is this resolved environmentally: a lost write with
      nothing left to recover is a coordinator/infra fault, never a code
      defect. A capability-partition fan-out parent is excluded from this
      recovery attempt entirely — only :func:`coord.smoke.
      finalize_smoke_fanout`'s manifest-aware fold may decide a fan-out
      row's aggregate verdict.
    * **Child still ``running``/``pending`` itself, or nothing to anchor an
      age from** — left alone. A child that is still genuinely executing
      (or phantom-dead) is :func:`sweep_dead_running_rows`'s /
      ``coord.notify.detect_needs_attention``'s job — both key off the
      CHILD's own liveness/wall-clock, not the parent/child mismatch this
      sweep targets.

    Every actionable case above is gated on :data:`STUCK_TEST_STATE_GRACE_SECONDS`
    having elapsed since the anchor (the child's own ``finished_at``,
    falling back to ``dispatched_at``; the parent's own ``finished_at``/
    ``dispatched_at`` when there is no child at all) — an ordinary terminal
    Test-stage completion has an expected, bounded propagation lag before
    its verdict lands on the parent, and that lag is not this bug.

    #3453: a ``status == "done"`` child is additionally checked against
    :func:`_already_healed_against` before anything else — a parent whose
    current ``test_reason`` already carries the #3453 marker naming THIS
    exact child is left alone entirely (no write, no tally, not even a
    dry-run finding), because the row was already resolved once and
    something (out of this sweep's control) re-stamped ``test_state`` back
    to ``"running"`` without ever dispatching a fresh child for
    :func:`_latest_smoke_child` to find instead.

    Recovery for the environmental/work classifications is
    :func:`coord.reconcile.propagate_smoke_terminal_failure` — the same,
    already-reviewed seam ``_recover_test`` and ``_reconcile_no_agent_record``
    both use. It never fabricates a pass/fail verdict: an environmental clear
    resets ``test_state`` back to ``NULL`` so ``dispatch_pending_smoke``'s
    ordinary bookkeeping (already run every daemon tick) re-dispatches a
    fresh Test stage on its own next pass; a work classification records
    ``test_state="failed"`` exactly like a normal non-zero-exit smoke
    completion would have, spending a bounded ``coord fix`` round exactly as
    it should have if the write had landed on time. The recorded-verdict case
    above instead writes straight through ``coord.state.record_test_verdict``
    with the child's own ``test_state`` — the propagation the lost write
    should have performed, nothing more. Every write here goes through
    ``coord.state.record_test_verdict`` (directly, or via
    ``propagate_smoke_terminal_failure``'s own use of it) rather than
    ``save_board``, so this function never mutates *board* and the caller
    does not need to persist it. That propagation is then **confirmed by a
    re-read** (``coord.state.load_assignment_test_state``) before it is
    reported as healed (#2096) — a write that raised nothing but left no
    observable verdict on the parent yields no
    :class:`StuckTestStateHeal`, because the lost-write class this watchdog
    exists for (#2802) is exactly the one that raises nothing.

    Returns one :class:`StuckTestStateHeal` per row actually healed (or, when
    *dry_run*, per row that WOULD be healed). A row whose recovery write
    itself raises (e.g. sustained DB-lock contention, #2802) is deliberately
    left OUT of the returned list — it was not healed, `test_state` is still
    ``"running"``, and the caller (`coord.notify._sweep_stuck_test_state`)
    must not report it as a heal. It is logged and left for the next sweep
    tick (or a human via ``coord diagnose --stage test``) to retry.
    """
    from coord.models import WORK_LIKE_TYPES  # noqa: PLC0415
    from coord.smoke import (  # noqa: PLC0415
        TEST_STATE_BLOCKED,
        _parse_fanout_manifest,
        _parse_xcheck_manifest,
    )

    if now is None:
        now = time.time()

    healed: list[StuckTestStateHeal] = []
    seen_ids: set[str] = set()
    for w in board.completed:
        if w.type not in WORK_LIKE_TYPES:
            continue
        if w.status != "done" or w.test_state != "running":
            continue
        if not w.assignment_id or w.assignment_id in seen_ids:
            continue
        seen_ids.add(w.assignment_id)

        if _parse_xcheck_manifest(w.test_reason) is not None:
            # #4098 review: an in-flight pre-Test cross-platform precheck
            # round carries a DIFFERENT manifest tag (`[[xcheck:...]]`) than
            # a #3182 fan-out, deliberately invisible to
            # `_parse_fanout_manifest` (see `coord.smoke`'s module comment
            # on `_XCHECK_MANIFEST_RE`) — so without this branch it falls
            # through the fan-out/single-leg classification below as an
            # ORDINARY single-leg row, and the latest smoke CHILD this
            # sweep would find is only the cheap compile-only leg, never a
            # real Test-stage verdict. Propagating that leg's own verdict
            # verbatim (as the genuine single-leg case below correctly
            # does for an ordinary Test leg) would launder a compile-only
            # pass straight onto the parent's Test-stage `test_state`,
            # satisfying the merge gate with the real suite never having
            # run (#2096). Defer entirely to this row's own
            # `coord.smoke._resolve_cross_platform_precheck` instead.
            heal = _heal_stuck_xcheck_row(w, board, dry_run=dry_run)
            if heal is not None:
                healed.append(heal)
            continue

        smoke = _latest_smoke_child(board, w.assignment_id)

        recorded_verdict: str | None = None  # #3453: set only when the child's
        # OWN row already carries a real "passed"/"failed"/"skipped" verdict —
        # the correct recovery is then to PROPAGATE it, never to discard it.

        recorded_confirmation: str | None = None  # the `test_confirmation` to
        # propagate alongside `recorded_verdict`, when one applies (the
        # child's own row's, or one `_recover_smoke_verdict_from_leg_log`
        # derived) — `None` is itself a valid, common value here (most
        # verdicts carry no confirmation), not "not yet decided".

        fanout_finalize = False  # #3453 review: set only when the parent is a
        # #3182 fan-out round and the latest child's own verdict must defer
        # to `finalize_smoke_fanout`'s manifest-aware fold instead of being
        # propagated verbatim (a single leg is never the whole row's answer).

        if smoke is None:
            # #3453: mirror the `status=="done"` branch's re-heal guard — a
            # parent that already carries this marker was resolved once with
            # no Test-stage child present at all and must not be re-healed
            # every tick just because something re-stamped `test_state` back
            # to "running" without ever dispatching a fresh child (the same
            # quadraui#1077 failure mode is reachable here too).
            if _already_healed_against(w.test_reason, _NO_SMOKE_CHILD_MARKER_ID):
                continue
            anchor = w.finished_at or w.dispatched_at
            cause = "no Test-stage (smoke) assignment exists for this work row at all"
            environmental: bool | None = True
            failure_reason = (
                "watchdog (#2803): test_state='running' with no Test-stage "
                "assignment found at all. "
                f"{_stuck_test_state_heal_marker(_NO_SMOKE_CHILD_MARKER_ID)}"
            )
        elif (smoke.status or "") in ("failed", "cancelled"):
            # #3453: same re-heal guard, keyed on this child. See
            # `_stuck_test_state_heal_marker`'s docstring for why the marker
            # is not guaranteed to survive into the written `test_reason`
            # for the ENVIRONMENTAL sub-classification of this branch (a
            # `coord.reconcile` seam limitation, not skipped here).
            if _already_healed_against(w.test_reason, smoke.assignment_id):
                continue
            anchor = smoke.finished_at or smoke.dispatched_at
            cause = (
                f"Test-stage worker {smoke.assignment_id} already finished "
                f"(status={smoke.status!r}, failure_reason="
                f"{smoke.failure_reason or 'none recorded'!r}) but its "
                "verdict was never propagated to the parent"
            )
            environmental = None  # classify from failure_reason, like `_recover_test`
            failure_reason = (
                f"{smoke.failure_reason or cause}. "
                f"{_stuck_test_state_heal_marker(smoke.assignment_id)}"
            )
        elif smoke.status == "done":
            # #3453: never re-heal against the SAME child this sweep already
            # resolved — see `_stuck_test_state_heal_marker`'s docstring for
            # the quadraui#1077 incident this guards.
            if _already_healed_against(w.test_reason, smoke.assignment_id):
                continue
            anchor = smoke.finished_at or smoke.dispatched_at
            # Check the grace window BEFORE anything below that might fetch
            # this leg's log over the network (the `_recover_smoke_verdict_
            # from_leg_log` branch further down) — this child's status/
            # test_state alone are free (already in *board*), but the common
            # "ordinary propagation lag, not lost yet" case below is by far
            # the most frequent outcome of this whole sweep, and every done
            # leg still inside the window would otherwise cost one 15s-
            # timeout-bounded agent round-trip per tick for no purpose: the
            # same `running_for <= STUCK_TEST_STATE_GRACE_SECONDS` check the
            # end of this loop applies to every branch uniformly, just run
            # early here to skip the fetch, not just the write.
            if anchor is not None and (now - anchor) <= STUCK_TEST_STATE_GRACE_SECONDS:
                continue
            # #3453 review: `TEST_STATE_BLOCKED` ("blocked") belongs in this
            # set too — it is a first-class RECORDED terminal verdict, not an
            # absent one. `coord.smoke.finalize_smoke_fanout` already treats
            # it as one in both its severity fold
            # (`{"failed": 3, TEST_STATE_BLOCKED: 2, "skipped": 1,
            # "passed": 0}`) and its manifest-merge guard, and
            # `coord.notify._record_smoke_verdict`'s #2272 mute-leg path
            # terminates a leg's OWN row with exactly
            # `status="done", test_state=TEST_STATE_BLOCKED` — a deliberate
            # "park until a human runs `coord diagnose --stage test --reset`,
            # never re-dispatch" verdict. Omitting it here sent that row down
            # the `else` below: classified environmental, cleared back to
            # NULL, one #3315 tally spent, the specific diagnostic reason
            # discarded, and a fresh Test dispatch triggered — i.e. the exact
            # silent-discard defect #3453 exists to fix, reintroduced for one
            # verdict, plus the precise re-dispatch loop `TEST_STATE_BLOCKED`
            # was designed to stop. Kept as one set rather than a narrower,
            # silently-inconsistent copy — the same shape `STAGE_ASSIGNMENT_TYPES["test"]`
            # above was already bitten by once (#3305).
            if smoke.test_state in ("passed", "failed", "skipped", TEST_STATE_BLOCKED):
                fanout_legs = _parse_fanout_manifest(w.test_reason)
                if fanout_legs:
                    # #3453 review: this parent is a #3182 fan-out round —
                    # the latest smoke CHILD is only ONE partition leg, and
                    # `_latest_smoke_child` picks it purely by
                    # `dispatched_at`, independent of how long any leg's own
                    # suite actually runs. Propagating ITS verdict verbatim
                    # (as the single-leg case below correctly does) would
                    # let whichever leg happens to have the greatest
                    # `dispatched_at` silently decide the whole row's
                    # aggregate — masking a still-running or already-FAILED
                    # sibling partition. Defer entirely to
                    # `coord.smoke.finalize_smoke_fanout`, the one place
                    # that already folds every leg with worst-wins severity
                    # (`failed` > `blocked` > `skipped` > `passed`), and only
                    # once every leg named in the manifest is terminal.
                    fanout_finalize = True
                    environmental = None
                    failure_reason = None
                    cause = (
                        f"Test-stage worker {smoke.assignment_id} (a #3182 "
                        "fan-out leg) finished (status='done') with its own "
                        f"recorded verdict test_state={smoke.test_state!r}, "
                        "but this parent is a fan-out round — deferring to "
                        "finalize_smoke_fanout's manifest-aware aggregation "
                        "across every leg instead of propagating one leg's "
                        "verdict"
                    )
                else:
                    # Single-leg row — the child's own row already carries a
                    # real verdict — the write that was lost is the FOLD
                    # onto the parent, not the verdict itself. Propagate it
                    # verbatim; this is never an environmental death
                    # (nothing died) and must never spend a #3315
                    # retry-budget tally.
                    recorded_verdict = smoke.test_state
                    recorded_confirmation = smoke.test_confirmation
                    environmental = None
                    failure_reason = None
                    cause = (
                        f"Test-stage worker {smoke.assignment_id} finished "
                        f"(status='done') with its own recorded verdict "
                        f"test_state={smoke.test_state!r}, but that verdict "
                        "never landed on the parent row (the #2802 "
                        "lost-write class) — propagating it now instead of "
                        "discarding it for a fresh dispatch"
                    )
            else:
                # A capability-partition fan-out parent's own `test_reason`
                # manifest can only be resolved by `finalize_smoke_fanout`'s
                # manifest-aware, worst-wins fold across every named leg —
                # recovering just THIS leg's own log here and propagating it
                # verbatim (as the single-leg "if" branch above does) would
                # let whichever leg happens to be found here silently decide
                # the whole row's aggregate, the same risk the `fanout_legs`
                # branch further above guards against. Leave a fan-out
                # parent to the existing environmental-clear fallback
                # untouched.
                recovered = (
                    None
                    if _parse_fanout_manifest(w.test_reason)
                    else _recover_smoke_verdict_from_leg_log(w, smoke, config)
                )
                if recovered is not None:
                    recorded_verdict, recovered_reason, recorded_confirmation = recovered
                    environmental = None
                    failure_reason = None
                    cause = (
                        f"Test-stage worker {smoke.assignment_id} finished "
                        "(status='done') with no structured verdict on its "
                        "own row — the normal state for an ordinary leg — "
                        f"but {recovered_reason}"
                    )
                else:
                    cause = (
                        f"Test-stage worker {smoke.assignment_id} finished "
                        "(status='done') but no verdict was ever recorded on "
                        "the parent row, and none could be recovered from "
                        "its own log"
                    )
                    environmental = True
                    failure_reason = (
                        f"watchdog (#2803): Test-stage worker {smoke.assignment_id} "
                        "finished but the parent verdict write never landed (the "
                        "DB-lock class of loss, #2802), and no SMOKE: marker "
                        "could be recovered from its own log either — cleared "
                        "for a fresh Test-stage dispatch. "
                        f"{_stuck_test_state_heal_marker(smoke.assignment_id)}"
                    )
        else:
            continue  # still running/pending — not this sweep's job

        if anchor is None:
            continue  # nothing to compute an age from — never guess
        running_for = now - anchor
        if running_for <= STUCK_TEST_STATE_GRACE_SECONDS:
            continue  # ordinary propagation lag — not lost yet

        detail = (
            f"test_state='running' for {running_for / 60.0:.0f}m — {cause} "
            f"(past the {STUCK_TEST_STATE_GRACE_SECONDS / 60.0:.0f}m grace "
            "window)"
        )

        if fanout_finalize:
            # #3453 review: never write a single leg's verdict onto a
            # fan-out parent. Peek at every leg named in the manifest
            # read-only first — this is the only way to know whether
            # `finalize_smoke_fanout` would actually fold anything right
            # now (it silently no-ops until every leg is terminal), so a
            # dry-run can report accurately and a live run spends no tally
            # and no write while siblings are still outstanding.
            from coord.state import load_assignment_test_state  # noqa: PLC0415

            manifest_legs = _parse_fanout_manifest(w.test_reason) or []
            try:
                # #3453 review: read the parent's LIVE `test_state` too, not
                # just the legs'. *board* is a snapshot; between it being
                # loaded and this sweep running, the parent may already have
                # been resolved out of band (a human's `coord test` override,
                # or a `finalize_smoke_fanout` fold from another process).
                # `finalize_smoke_fanout` is documented to NO-OP against an
                # already-terminal parent precisely to protect that override —
                # so without this pre-read, the post-call re-read below would
                # see that pre-existing verdict, conclude "terminal, therefore
                # I finalized it", and post an "auto-healed ... finalized the
                # fan-out aggregate verdict (X)" comment for a verdict this
                # sweep did not produce. The value itself is never clobbered
                # (the no-op protects it), so this is misattribution rather
                # than corruption — but a gate that cannot tell its own write
                # from someone else's is not a gate (#2096).
                parent_live = load_assignment_test_state(w.assignment_id)
                leg_states = [
                    load_assignment_test_state(leg_id) for leg_id, _caps, _cmd in manifest_legs
                ]
            except Exception as exc:  # noqa: BLE001 — never sink the sweep
                log.warning(
                    "sweep_stuck_test_state_rows: could not read the fan-out "
                    "leg/parent verdicts for %s (%s) — leaving it for the "
                    "next tick",
                    w.assignment_id, exc,
                )
                continue

            if parent_live not in (None, "running"):
                # Already resolved out of band — nothing wedged any more.
                # Not a heal (this sweep did nothing), so no write, no tally
                # and no comment, in dry-run and live alike.
                continue

            ready = bool(manifest_legs) and all(
                s not in (None, "running") for s in leg_states
            )
            if not ready:
                # A sibling leg hasn't reported in yet — nothing to fold.
                # No write, no tally; try again next tick once it lands.
                continue

            if dry_run:
                healed.append(StuckTestStateHeal(
                    assignment_id=w.assignment_id,
                    machine_name=w.machine_name or "unknown",
                    repo_name=w.repo_name,
                    issue_number=w.issue_number,
                    detail=detail,
                    action=(
                        "(dry-run) would defer to finalize_smoke_fanout to "
                        "fold every leg's own verdict into the parent's "
                        "aggregate (#3453)"
                    ),
                ))
                continue

            from coord.smoke import finalize_smoke_fanout  # noqa: PLC0415

            # `finalize_smoke_fanout` never raises (documented, catches and
            # logs internally) — no try/except needed around the call
            # itself, unlike `record_test_verdict` below.
            finalize_smoke_fanout(w.assignment_id)

            # #2096: same confirm-by-re-read discipline as the single-leg
            # path — a lost write here is exactly the #2802 class this
            # whole sweep exists to catch, so report a heal only once the
            # aggregate is actually observable as terminal on the parent.
            try:
                observed = load_assignment_test_state(w.assignment_id)
            except Exception as exc:  # noqa: BLE001 — never sink the sweep
                log.warning(
                    "sweep_stuck_test_state_rows: could not confirm the "
                    "finalized fan-out verdict for %s (%s) — not reporting "
                    "a heal",
                    w.assignment_id, exc,
                )
                continue
            if observed in (None, "running"):
                # `finalize_smoke_fanout` no-op'd — e.g. a sibling leg's own
                # verdict changed between our readiness peek above and the
                # call (or the manifest was consumed/rewritten concurrently).
                # Not healed yet; the next tick will re-check readiness.
                continue

            # #3453 review: `finalize_smoke_fanout` writes its own
            # `test_reason` (manifest line + headline + per-leg summary) and
            # knows nothing about this sweep's re-heal marker, so stamp it on
            # afterwards — otherwise this branch alone lacks the guard the
            # other three classifications now share, and a parent re-stamped
            # to `running` without a fresh leg would re-enter here and
            # re-report a duplicate heal (hence a duplicate "auto-healed"
            # GitHub comment) every tick, the quadraui#1077 shape.
            _stamp_fanout_heal_marker(w.assignment_id, observed, smoke.assignment_id)

            healed.append(StuckTestStateHeal(
                assignment_id=w.assignment_id,
                machine_name=w.machine_name or "unknown",
                repo_name=w.repo_name,
                issue_number=w.issue_number,
                detail=detail,
                action=(
                    f"finalized the fan-out aggregate verdict "
                    f"({observed!r}) for the parent from every leg's own "
                    "recorded verdict (#3453)"
                ),
            ))
            continue

        if recorded_verdict is not None:
            # #3453: propagate the child's own already-recorded verdict —
            # never `propagate_smoke_terminal_failure` (that always
            # classifies environmental-vs-work and, for the environmental
            # branch, always spends a #3315 tally; neither applies here,
            # since nothing died and this is not a fresh Test-stage death).
            if dry_run:
                healed.append(StuckTestStateHeal(
                    assignment_id=w.assignment_id,
                    machine_name=w.machine_name or "unknown",
                    repo_name=w.repo_name,
                    issue_number=w.issue_number,
                    detail=detail,
                    action=(
                        "(dry-run) would propagate the Test-stage child's "
                        "recorded verdict to the parent (#3453)"
                    ),
                ))
                continue

            from coord.state import (  # noqa: PLC0415
                load_assignment_test_state,
                record_test_verdict,
            )

            propagated_reason = (
                f"{cause}. {_stuck_test_state_heal_marker(smoke.assignment_id)}"
            )
            try:
                record_test_verdict(
                    assignment_id=w.assignment_id,
                    test_state=recorded_verdict,
                    test_reason=propagated_reason,
                    test_confirmation=recorded_confirmation,
                )
            except Exception as exc:  # noqa: BLE001 — never sink the sweep
                log.warning(
                    "sweep_stuck_test_state_rows: recovery write failed for "
                    "%s (%s) — leaving test_state='running' for the next "
                    "tick",
                    w.assignment_id, exc,
                )
                continue

            # #2096: a returning `record_test_verdict` proves the write was
            # ISSUED, not that it LANDED — and the whole reason this row is
            # here is that a Test verdict write silently vanished once
            # already (#2802: DB-lock contention, a daemon that accepted the
            # POST and died before committing, a degraded remote write that
            # fell back to a local DB nothing else reads). Re-read the parent
            # row and only report a heal when the propagated verdict is
            # actually observable on it. `load_assignment_test_state` is the
            # same single-row reader `coord notify`'s smoke reap uses to ask
            # this exact question (#2244) — one question, one answer — and it
            # returns `None` for "absent row / NULL / degraded read", all of
            # which mean "I cannot see the verdict", so this confirmation
            # fails CLOSED: no `StuckTestStateHeal`, hence no "auto-healed"
            # GitHub comment claiming a propagation nobody can observe. The
            # repair itself still stands if it did land, and the #3453 marker
            # in `test_reason` still suppresses a duplicate attempt next tick.
            #
            # The environmental branch below deliberately has no equivalent
            # check: its recovery writes `test_state=NULL`, which this reader
            # cannot distinguish from "row absent" or "read failed", so a
            # re-read there could only produce a verdict that is always
            # ambiguous — never a gate that can genuinely fail.
            try:
                observed = load_assignment_test_state(w.assignment_id)
            except Exception as exc:  # noqa: BLE001 — never sink the sweep
                log.warning(
                    "sweep_stuck_test_state_rows: could not confirm the "
                    "propagated verdict for %s (%s) — not reporting a heal",
                    w.assignment_id, exc,
                )
                continue
            if observed != recorded_verdict:
                log.warning(
                    "sweep_stuck_test_state_rows: propagated "
                    "test_state=%r to %s but a re-read shows %r — the write "
                    "did not land; not reporting a heal",
                    recorded_verdict, w.assignment_id, observed,
                )
                continue

            healed.append(StuckTestStateHeal(
                assignment_id=w.assignment_id,
                machine_name=w.machine_name or "unknown",
                repo_name=w.repo_name,
                issue_number=w.issue_number,
                detail=detail,
                action=(
                    "propagated the Test-stage child's recorded verdict to "
                    "the parent (#3453)"
                ),
            ))
            continue

        if dry_run:
            healed.append(StuckTestStateHeal(
                assignment_id=w.assignment_id,
                machine_name=w.machine_name or "unknown",
                repo_name=w.repo_name,
                issue_number=w.issue_number,
                detail=detail,
                action="(dry-run) would clear test_state for a fresh Test-stage dispatch",
            ))
            continue

        from coord.reconcile import propagate_smoke_terminal_failure  # noqa: PLC0415

        try:
            propagate_smoke_terminal_failure(
                parent_assignment_id=w.assignment_id,
                failure_reason=failure_reason,
                environmental=environmental,
            )
        except Exception as exc:  # noqa: BLE001 — never sink the sweep
            # The recovery WRITE itself raised (e.g. sustained DB-lock
            # contention — the exact #2802 failure class this watchdog
            # exists to route around). `test_state` is untouched, so this
            # row is NOT healed — do not report it as one. Appending a
            # `StuckTestStateHeal` here would make
            # `coord.notify._sweep_stuck_test_state` post a misleading
            # "auto-healed" GitHub comment for a row nothing happened to,
            # and since the row is still `test_state='running'` it would be
            # re-found (and re-commented) on every subsequent ~60s drain
            # tick for as long as the contention lasts — an unbounded loop
            # of duplicate, mislabeled comments on the same issue. Log and
            # leave it at `running`: the next tick retries silently, and a
            # human can still reach it via `coord diagnose --stage test`.
            log.warning(
                "sweep_stuck_test_state_rows: recovery write failed for %s "
                "(%s) — leaving test_state='running' for the next tick",
                w.assignment_id, exc,
            )
            continue

        healed.append(StuckTestStateHeal(
            assignment_id=w.assignment_id,
            machine_name=w.machine_name or "unknown",
            repo_name=w.repo_name,
            issue_number=w.issue_number,
            detail=detail,
            action="cleared test_state for a fresh Test-stage dispatch (#2803)",
        ))

    return healed


# ── #4556: generalize the #2803 stuck-verdict heal beyond the Test stage ────
#
# `sweep_stuck_test_state_rows` above only ever looks at the PARENT work
# row's `test_state` column. It has nothing to say about a size-triage or
# ordinary review LEG whose own board row is wedged non-terminal — the
# `status='finalizing'` shape `coord.reconcile`'s passive tick writes (#1566)
# the instant an agent reports a review-type assignment done, pending the
# SEPARATE, slower verdict-capture step (`coord.notify._try_parse_and_post_
# review` / its size-triage sibling).
#
# `coord.notify.run_drain` DOES run that verdict-capture step on the daemon
# clock now (its own docstring lists `finalizing` → verdict capture as one
# of its five side effects) — this is not a dead path. The gap is upstream
# of it: that step only fires off `coord.notify.detect_transitions`, which
# derives "this assignment just completed" from the machine's OWN live,
# transient `/status` "completed" list, not from anything durable on the
# board. A row this sweep ever needs to heal is, definitionally, one where
# that derivation already failed once — the agent process restarted and
# lost its in-memory `_assignments`, `AgentServer._prune_completed_history`
# aged the entry out past `_COMPLETED_HISTORY_CAP` before a drain pass ever
# reached it, or the machine was simply unreachable at the one moment the
# transition was live — and `detect_transitions` has no second path to
# re-derive a transition it already missed. `enforce_preflight_guard`
# (`dispatch.py`) only calls `parse_size_triage_response` on a TERMINAL row,
# so a park never clears and the drive-queue row it gated stays `parked`
# too.
#
# This sweep is this bug's #2803-shaped watchdog: scan every `type="review"`
# row (size-triage legs included — both are dispatched `type="review"`,
# #3975) sitting at `status='finalizing'` well past a grace window, and —
# ONLY when independent evidence says the underlying work already finished
# — drive it to a real terminal status through the SAME seam a live
# completion would (`coord.state.mark_notified`), so whichever gate is
# waiting on this row's verdict (the size-triage guard, a merge-queue read,
# `coord drive`) consumes it exactly as it would have the day it actually
# completed. Never fabricates a verdict of its own: a size-triage leg's
# "verdict" is read fresh from its own transcript by `enforce_preflight_
# guard` every time, never stored on this row at all, and an ordinary
# review's verdict is the one already sitting in `REVIEW_VERDICT:`/
# `END_REVIEW` in the transcript — this only unsticks the STATUS so that
# read can happen.

#: How long a `type="review"` row may sit non-terminal before this sweep
#: will even consider it — mirrors :data:`STUCK_TEST_STATE_GRACE_SECONDS`'s
#: rationale exactly: long enough that this can never race an assignment
#: that might still be genuinely live, short enough that a real lost write
#: doesn't sit for the 240-minute drive-session deadline that #2803's own
#: incident narrative describes.
STUCK_FINALIZING_GRACE_SECONDS = 600.0  # 10 minutes


@dataclass
class StuckFinalizingHeal:
    """One size-triage or review row this sweep found wedged non-terminal
    well past its own agent session's already-observed completion, and
    drove (or, in a dry run, WOULD drive) to a real terminal status (#4556).

    Deliberately its own dataclass rather than a reuse of
    :class:`StuckTestStateHeal` — that one heals a PARENT work row's
    `test_state` column from a CHILD's resolution; this heals the row's OWN
    `status` column directly. Same shape (assignment/machine/repo/issue +
    detail/action) so any future caller can post/audit the two identically.
    """

    assignment_id: str
    machine_name: str
    repo_name: str
    issue_number: int
    detail: str
    action: str = ""


def _review_row_has_parseable_verdict(assignment: "Assignment", config: "Config") -> bool:
    """Whether an ORDINARY (non-size-triage) review row's log already ends
    in a parseable ``REVIEW_VERDICT:``/``END_REVIEW`` block — the review-leg
    counterpart to :func:`_size_triage_has_parseable_verdict`, used by
    :func:`sweep_stuck_finalizing_rows` to confirm a row wedged non-terminal
    already has its verdict sitting in the transcript, unconsumed only
    because nothing was listening live when it landed. Read-only; ``False``
    (never raises) when the machine can't be resolved, the log can't be
    fetched, or it simply has no parseable verdict yet."""
    from coord.review import parse_review_from_agent  # noqa: PLC0415

    if not assignment.assignment_id:
        return False
    machine = _resolve_machine(config, assignment.machine_name)
    if machine is None or not machine.host:
        return False
    try:
        return parse_review_from_agent(machine.host, assignment.assignment_id) is not None
    except Exception:  # noqa: BLE001 — best-effort; any failure means "cannot tell"
        return False


def _finalizing_row_confirmed_done(
    assignment: "Assignment", config: "Config",
) -> tuple[bool, str]:
    """The three OR'd signals #4556 names as proof a non-terminal
    ``type="review"`` row's underlying agent work has already finished,
    for :func:`sweep_stuck_finalizing_rows`:

    1. A completion notification is already recorded for this exact
       assignment (:func:`coord.state.load_notified`) — the GitHub comment
       already went out; only the board's own `status` write was lost, the
       same lost-write class :data:`STUCK_TEST_STATE_GRACE_SECONDS`'s own
       module comment describes for the Test stage.
    2. The assignment's live session is already confirmed dead
       (:func:`_session_state`) — see the paragraph below for what this
       signal actually proves on a row already restricted to
       ``status == "finalizing"``.
    3. Its log already ends in a parseable terminal verdict — the size-
       triage shape the issue names explicitly
       (:func:`_size_triage_has_parseable_verdict`) or the ordinary-review
       equivalent (:func:`_review_row_has_parseable_verdict`).

    Returns ``(confirmed, reason)`` — *reason* is a short human-readable
    clause for the heal's ``detail`` text, empty when ``confirmed`` is
    ``False``. Checked cheapest-first: a local DB read, then a live probe,
    then a network log fetch.

    Signal 2 is only ever reached for a row :func:`sweep_stuck_finalizing_
    rows` has already restricted to ``status == "finalizing"`` — a status
    `coord.reconcile`'s passive tick writes ONLY after the agent's own
    ``completed`` entry already read terminal (#1566). That means signal 2
    is true for almost every row this function ever sees once
    :data:`STUCK_FINALIZING_GRACE_SECONDS` has elapsed: `finalizing` is
    only written after the session has already finished, so in practice
    signal 3 is rarely what actually confirms a row — this gate amounts to
    "finalizing for 10 minutes ⇒ done" for most callers. That is an
    accepted trade-off for a size-triage row, whose real verdict
    `enforce_preflight_guard` re-parses fresh from the transcript every
    time and fails closed on anything unparseable; an ordinary review row
    then depends on `coord.notify.post_orphaned_review_findings` to notice
    the resulting `done` / `review_posted_at IS NULL` row later and parse
    its verdict out of the log. "session no longer live" can never be
    misread here as "crashed before finishing" the way it could for a row
    still genuinely ``running``/``pending``; that ambiguous shape is
    deliberately out of this function's scope (see the caller's own
    docstring).
    """
    from coord.comments import EVENT_COMPLETION  # noqa: PLC0415
    from coord.state import load_notified  # noqa: PLC0415

    aid = assignment.assignment_id or ""
    notified = load_notified().get(aid) if aid else None
    if notified is not None and notified.get("event") == EVENT_COMPLETION:
        return True, "a completion notification is already recorded for it"

    if _session_state(assignment, config) == "dead":
        return True, "its agent session is already confirmed dead"

    if _is_size_triage_row(assignment):
        if _size_triage_has_parseable_verdict(assignment, config):
            return True, "its log already ends in a parseable SIZE_TRIAGE_VERDICT"
    elif _review_row_has_parseable_verdict(assignment, config):
        return True, "its log already ends in a parseable REVIEW_VERDICT"

    return False, ""


def sweep_stuck_finalizing_rows(
    board: "Board",
    config: "Config",
    *,
    now: float | None = None,
    dry_run: bool = False,
) -> list[StuckFinalizingHeal]:
    """The #4556 generalization of :func:`sweep_stuck_test_state_rows` to
    size-triage and ordinary review legs — see the module comment above
    this section for the full rationale.

    Scans every ``type="review"`` row on *board* (fleet-wide, not scoped to
    one issue — like :func:`sweep_stuck_test_state_rows`) whose own
    ``status == "finalizing"`` — the non-terminal shape `coord.reconcile`'s
    passive tick writes (#1566) the instant it observes the agent's own
    ``completed`` entry already read terminal for this assignment, pending
    the separate verdict-capture step that may never run. Deliberately
    narrower than "any non-terminal status": a row still genuinely
    ``running``/``pending`` is a DIFFERENT, ambiguous shape (the session
    could be live, or could have died before ever finishing) with its own
    existing diagnosis (:func:`_recover_review`, `coord diagnose --stage
    review`) — conflating the two here would risk this sweep writing a
    fabricated "done" over a row that actually crashed mid-review.

    For each row past :data:`STUCK_FINALIZING_GRACE_SECONDS`,
    :func:`_finalizing_row_confirmed_done` must independently confirm the
    underlying work already finished before anything is written — this
    never fabricates a verdict, only unsticks a status so the real verdict
    (already sitting in the transcript, or already posted) can be consumed.
    The write itself is :func:`coord.state.mark_notified` with
    ``EVENT_COMPLETION`` — the SAME seam a live completion reaches, so the
    size-triage guard / merge-queue / `coord drive` see exactly the same
    shape of row they would have on the day it actually completed, never a
    second, diverging write path (#2096 "one question, one answer").

    Returns one :class:`StuckFinalizingHeal` per row actually healed (or,
    when *dry_run* is ``True``, per row that WOULD be healed) — never a
    dict a caller has to know to skip, mirroring
    :func:`sweep_stuck_test_state_rows`'s own contract.
    """
    if now is None:
        now = time.time()

    healed: list[StuckFinalizingHeal] = []
    for a in (*board.active, *board.completed):
        if a.type != "review" or not a.assignment_id:
            continue
        if a.status != "finalizing":
            continue
        anchor = a.finished_at or a.dispatched_at
        if anchor is None or (now - anchor) < STUCK_FINALIZING_GRACE_SECONDS:
            continue

        confirmed, reason = _finalizing_row_confirmed_done(a, config)
        if not confirmed:
            continue

        kind = "size-triage" if _is_size_triage_row(a) else "review"
        detail = (
            f"{kind} leg wedged at status={a.status!r} for "
            f"{now - anchor:.0f}s past the #4556 grace window — {reason}"
        )

        if dry_run:
            healed.append(StuckFinalizingHeal(
                assignment_id=a.assignment_id,
                machine_name=a.machine_name or "unknown",
                repo_name=a.repo_name,
                issue_number=a.issue_number,
                detail=detail,
                action=(
                    "(dry-run) would drive to terminal via "
                    "coord.state.mark_notified(EVENT_COMPLETION)"
                ),
            ))
            continue

        from coord.comments import EVENT_COMPLETION  # noqa: PLC0415
        from coord.state import mark_notified  # noqa: PLC0415

        try:
            mark_notified(a.assignment_id, EVENT_COMPLETION, branch=a.branch)
        except Exception as exc:  # noqa: BLE001 — never sink the sweep
            log.warning(
                "sweep_stuck_finalizing_rows: recovery write failed for %s "
                "(%s) — leaving status=%r for the next tick",
                a.assignment_id, exc, a.status,
            )
            continue

        # #2096: confirm the write actually landed — a fresh read, not the
        # mere absence of an exception — before crediting a heal.
        # `mark_notified(..., EVENT_COMPLETION)` writes `status="done"`
        # unconditionally (`coord.state._mark_notified_local`) — "done" is
        # therefore the one observation that confirms this exact write
        # landed, not just "became terminal somehow".
        from coord.board_service import read_board  # noqa: PLC0415

        fresh = read_board()
        observed = next(
            (
                row.status
                for row in (*fresh.active, *fresh.completed)
                if row.assignment_id == a.assignment_id
            ),
            None,
        )
        if observed != "done":
            log.warning(
                "sweep_stuck_finalizing_rows: mark_notified for %s did not "
                "raise but the re-read shows status=%r, not 'done' — not "
                "reporting a heal",
                a.assignment_id, observed,
            )
            continue

        healed.append(StuckFinalizingHeal(
            assignment_id=a.assignment_id,
            machine_name=a.machine_name or "unknown",
            repo_name=a.repo_name,
            issue_number=a.issue_number,
            detail=detail,
            action=(
                "drove status to terminal via coord.state.mark_notified"
                "(EVENT_COMPLETION) (#4556)"
            ),
        ))

    return healed


# ── #618: orphaned worktree detection + pruning ──────────────────────────────


def _find_orphaned_worktrees(
    repo_path: Path,
    branch: str | None,
    *,
    active_assignment_ids: set[str],
    worktrees_dir: Path | None = None,
) -> list[Path]:
    """Return worktree paths under *worktrees_dir* that hold *branch* but belong
    to no active (live-tmux OR running-DB) assignment.

    A worktree is "orphaned" when ALL of:
    * Its directory is under ``~/.coord/worktrees/`` (coordinator-managed).
    * Its git checkout has *branch* checked out (or *branch* is ``None``,
      meaning any branch — used for fleet sweeps).
    * Its assignment_id (derived from the directory name) is NOT in
      *active_assignment_ids* — i.e. no live tmux session and no running DB row.

    Dirty worktrees (uncommitted changes) are listed but callers must skip
    force-remove — they'd lose uncommitted work.  Use ``_prune_orphaned_worktrees``
    to prune them with an uncommitted-work guard.
    """
    if worktrees_dir is None:
        from coord.state import COORD_DIR  # noqa: PLC0415
        worktrees_dir = COORD_DIR / "worktrees"

    orphans: list[Path] = []
    try:
        result = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=10.0,
        )
    except (subprocess.SubprocessError, OSError):
        return []
    if result.returncode != 0:
        return []

    # Parse the porcelain output into blocks.
    current: dict[str, str] = {}
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                _maybe_orphan(current, branch, worktrees_dir, active_assignment_ids, orphans)
                current = {}
        elif line.startswith("worktree "):
            current["worktree"] = line[len("worktree "):]
        elif line.startswith("branch "):
            raw_branch = line[len("branch "):]
            current["branch"] = (
                raw_branch[len("refs/heads/"):] if raw_branch.startswith("refs/heads/") else raw_branch
            )
    if current:
        _maybe_orphan(current, branch, worktrees_dir, active_assignment_ids, orphans)

    return orphans


def _maybe_orphan(
    entry: dict[str, str],
    branch: str | None,
    worktrees_dir: Path,
    active_assignment_ids: set[str],
    out: list[Path],
) -> None:
    """Append to *out* if *entry* is an orphaned worktree for *branch*.

    When *branch* is ``None`` any branch matches (fleet sweep).
    """
    wt_str = entry.get("worktree", "")
    if not wt_str:
        return
    if branch is not None and entry.get("branch", "") != branch:
        return
    wt_path = Path(wt_str)
    # Only consider coordinator-managed worktrees (under ~/.coord/worktrees/).
    try:
        wt_path.relative_to(worktrees_dir)
    except ValueError:
        return
    # The assignment_id is the directory name component immediately under worktrees_dir.
    aid = wt_path.relative_to(worktrees_dir).parts[0]
    if aid in active_assignment_ids:
        return
    out.append(wt_path)


def _prune_orphaned_worktrees(
    repo_path: Path,
    orphans: list[Path],
    *,
    force: bool = False,
) -> tuple[list[Path], list[Path]]:
    """Remove *orphans* from *repo_path* via ``git worktree remove``.

    Returns ``(removed, skipped)``.  Worktrees with uncommitted changes are
    skipped when *force* is ``False`` (default) so no uncommitted work is lost.
    After removal, runs ``git worktree prune`` to clean admin entries.
    """
    removed: list[Path] = []
    skipped: list[Path] = []
    for wt in orphans:
        if not wt.exists():
            # #4334: the directory is already gone, but git's admin registry
            # can still hold a LOCKED entry for it (a dead leg that died
            # before it ever unlocked its own worktree). The unconditional
            # `git worktree prune` below skips locked entries BY DESIGN —
            # git protecting a genuinely in-progress worktree from a
            # concurrent prune — so a stale locked entry would otherwise
            # survive this sweep and collide identically on the next
            # `git worktree add` for this exact path. Clear it now with
            # git's own documented lock override (`-f -f`); nothing is at
            # risk since there is no directory left to lose. Best-effort —
            # *wt* is reported "removed" either way since the directory
            # itself was already gone regardless of this call's outcome.
            try:
                subprocess.run(
                    ["git", "worktree", "remove", str(wt), "--force", "--force"],
                    cwd=str(repo_path),
                    capture_output=True,
                    timeout=15.0,
                )
            except (subprocess.SubprocessError, OSError):
                pass
            removed.append(wt)
            continue
        if not force:
            # Check for uncommitted changes — skip dirty worktrees.
            try:
                dirty = subprocess.run(
                    ["git", "status", "--porcelain"],
                    cwd=str(wt),
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                )
                if dirty.returncode == 0 and dirty.stdout.strip():
                    skipped.append(wt)
                    continue
            except (subprocess.SubprocessError, OSError):
                skipped.append(wt)
                continue
        try:
            r = subprocess.run(
                ["git", "worktree", "remove", str(wt), "--force"],
                cwd=str(repo_path),
                capture_output=True,
                timeout=15.0,
            )
            if r.returncode == 0:
                removed.append(wt)
            else:
                skipped.append(wt)
        except (subprocess.SubprocessError, OSError):
            skipped.append(wt)
    # Prune stale git admin entries regardless of what was removed.
    try:
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=str(repo_path),
            capture_output=True,
            timeout=10.0,
        )
    except (subprocess.SubprocessError, OSError):
        pass
    return removed, skipped


def _active_assignment_ids_for_repo(
    board: "Board", repo_name: str
) -> set[str]:
    """Return assignment IDs for *repo_name* that are still running/pending."""
    return {
        a.assignment_id
        for a in board.active
        if a.repo_name == repo_name and a.assignment_id
    }


def find_and_prune_orphaned_worktrees(
    board: "Board",
    config: "Config",
    repo_name: str,
    branch: str,
) -> tuple[list[Path], list[Path]]:
    """Detect and prune orphaned coordinator worktrees holding *branch*.

    Public entry point used by :func:`diagnose_stage` (Gap 2 of #618) and
    by the ``coord diagnose --orphan-worktrees`` fleet sweep.

    Returns ``(removed, skipped)`` path lists.  The *skipped* list contains
    worktrees that have uncommitted changes — the operator must inspect and
    clean them manually.
    """
    repo_cfg = next((r for r in config.repos if r.name == repo_name), None)
    if repo_cfg is None:
        return [], []

    # Find the local checkout path for this repo.  We need it to run git commands.
    # On a thin client the local checkout may not exist; fall back gracefully.
    repo_path: Path | None = None
    for machine in config.machines:
        rp = machine.repo_path(repo_name)
        if rp:
            candidate = Path(rp).expanduser()
            if candidate.exists():
                repo_path = candidate
                break
    if repo_path is None:
        return [], []

    active_ids = _active_assignment_ids_for_repo(board, repo_name)
    orphans = _find_orphaned_worktrees(repo_path, branch, active_assignment_ids=active_ids)
    if not orphans:
        return [], []
    return _prune_orphaned_worktrees(repo_path, orphans)
