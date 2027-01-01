"""`coord gates` — read a work row's gate columns and the live gate decision
(review / test / merge, including #1479 staleness) for one issue.

#1657: previously the only way to see ``test_state``/``smoke_test``/
``review_verdict``/etc. was a hand-extracted bearer token plus a raw
``/board`` curl, and even that didn't show *why* a gate would refuse (the
#1479 freshness computation). This command surfaces both from a single,
read-only, thin-client-reachable call.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import click

from coord.commands._common import _CONFIG_OPTION, _load_config

if TYPE_CHECKING:
    from coord.gates import GateReport

# `coord.agent`'s worktree-add/worktree-free refusal raises (or logs) a
# message naming the still-live assignment that holds the conflicting
# worktree, quoted and paired with either "(#3670)" or "(#3912)" — e.g.
# "...the conflicting worktree '<path>' belongs to assignment '<aid>',
# which is still live (RUNNING/PENDING or an active tmux session).
# Refusing to remove it (#3912) — re-dispatch once that assignment
# finishes." A classifier that folds this text (verbatim, or preserving
# these tokens) into a row's `test_reason` gives this pattern something to
# recognise; until one does, it simply never matches and rendering is
# unchanged.
_WORKTREE_COLLISION_RE = re.compile(
    r"assignment ['\"](?P<holder>[^'\"]+)['\"][^.]*?\bstill live\b.*?\((#3670|#3912)\)",
    re.IGNORECASE | re.DOTALL,
)


def _worktree_collision_holder(reason: str | None) -> str | None:
    """The still-live holder assignment id named in *reason*, or ``None``
    when *reason* does not carry the worktree-collision refusal text —
    including an otherwise-unexplained reason like a silent-death
    classification, which names no holder at all."""
    if not reason:
        return None
    match = _WORKTREE_COLLISION_RE.search(reason)
    return match.group("holder") if match else None


def _annotate_worktree_collision(report: "GateReport") -> None:
    """Rewrite the "test" gate decision's reason, in place on *report*, to
    name the collision and its holder distinctly when one of the rows
    backing it carries that signature in its own ``test_reason`` — rather
    than leaving it to read as an ordinary "smoke test failed" or
    unexplained silent-death message.

    Mutating *report* (rather than computing a second, parallel message) is
    what keeps the human-readable render, the ``--json`` payload, and
    ``next_action_reason`` in agreement — all three read this same
    ``GateDecision.reason`` downstream of this call.
    """
    rows_by_id = {row.assignment_id: row for row in report.rows if row.assignment_id}
    for decision in report.decisions:
        if decision.gate != "test" or not decision.required or decision.ok:
            continue
        if decision.assignment_id is None:
            continue
        candidates = []
        work_row = rows_by_id.get(decision.assignment_id)
        if work_row is not None:
            candidates.append(work_row)
        # A Test-stage leg's own row can be the only place the refusal text
        # ever landed, even though the gate itself reads the work row.
        candidates.extend(
            row for row in report.rows
            if row.type == "smoke" and row.review_of_assignment_id == decision.assignment_id
        )
        for row in candidates:
            holder = _worktree_collision_holder(row.test_reason)
            if holder is not None:
                decision.reason = (
                    f"worktree collision: blocked by still-live assignment "
                    f"{holder!r}, which holds this branch's worktree — wait "
                    f"for it to finish, then re-dispatch (seen on "
                    f"{row.assignment_id!r})"
                )
                return


def _gates_via_daemon(svc, params: dict) -> None:
    """Relay ``coord gates`` to the daemon host (where the canonical board +
    gh live), mirroring ``coord diagnose``/``coord reconcile-merges``. The
    #1479 freshness computation needs live ``gh`` lookups that only work
    where ``gh`` is authenticated — routing the whole read there keeps a
    thin client's answer identical to running it on the daemon directly."""
    from coord.client import post_record  # noqa: PLC0415

    try:
        resp = post_record(svc, "/gates", params, timeout=60.0)
    except Exception as exc:  # noqa: BLE001
        click.echo(f"error: gates via daemon failed: {exc}", err=True)
        sys.exit(1)
    output = resp.get("output") or ""
    if output:
        click.echo(output, nl=False)
    if resp.get("error"):
        click.echo(f"error: {resp['error']}", err=True)
    code = resp.get("exit_code") or 0
    if code:
        sys.exit(int(code))


@click.command(
    help=(
        "Print a work row's gate columns (test_state, smoke_test, test_reason, "
        "test_toolchain, test_confirmation, review_state, review_verdict, "
        "review_of_assignment_id), "
        "plus the LIVE review/test/uat/merge gate decision — including whether a recorded "
        "verdict is #1479-stale (recorded against a base/branch SHA that has since "
        "moved) and the SHAs compared. A gate that does not apply (e.g. uat, when "
        "not configured for this repo) is still shown, with an explicit reason. "
        "Read-only: never mutates board state."
    )
)
@click.argument("repo")
@click.argument("issue", type=int)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Emit the report as a JSON object on stdout instead of the human-readable form.",
)
@_CONFIG_OPTION
def gates(repo: str, issue: int, as_json: bool, config_path: Path) -> None:
    # The #1479 freshness comparison needs live `gh` lookups (branch/base
    # SHAs, patch-id, milestone resolution) — only reliably available where
    # `gh` is authenticated. Route the whole read to the daemon host, same
    # whole-command reroute pattern as `coord diagnose`/`coord
    # reconcile-merges`. COORD_GATES_ON_DAEMON guards the daemon against
    # re-routing to itself.
    from coord.board_service import daemon_reroute_target  # noqa: PLC0415

    _svc = daemon_reroute_target("COORD_GATES_ON_DAEMON")
    if _svc is not None:
        _gates_via_daemon(_svc, {"repo": repo, "issue": issue, "as_json": as_json})
        return

    import json as _json  # noqa: PLC0415

    from coord import github_ops as gh_ops  # noqa: PLC0415
    from coord.ci_github import GitHubCi  # noqa: PLC0415
    from coord.entry_truth import reconcile_entry  # noqa: PLC0415
    from coord.gates import build_gate_report, format_gate_report, report_to_dict  # noqa: PLC0415
    from coord.state import build_board  # noqa: PLC0415

    cfg = _load_config(config_path)
    board = build_board()
    report = build_gate_report(board, cfg, repo, issue, gh_ops=gh_ops)
    # Name a worktree-collision refusal and its holder distinctly, before
    # anything downstream renders or derives from `report.decisions` —
    # see `_annotate_worktree_collision`'s own docstring for why that
    # must happen here, once, ahead of both branches below.
    _annotate_worktree_collision(report)
    # #3922: the SAME `report` snapshot this command already built, plus the
    # merge-side (PR lifecycle/CI) and issue-state facts that report doesn't
    # itself compute, reconciled into one next_action — so what this prints
    # is what the merge gate actually enforces, not a narrower "review/test/
    # registry gates only" reading that can say READY while `coord merge`
    # still refuses (see `coord.gates.build_gate_report`'s own "merge READY
    # reflects ... only" note on its `merge` GateDecision). Passing `report`
    # through (rather than letting `reconcile_entry` build its own) means
    # the printed report and the printed `next_action` can never describe
    # two different live snapshots.
    truth = reconcile_entry(
        board, cfg, repo, issue, gh_ops=gh_ops, ci_store=GitHubCi(), report=report,
    )

    if as_json:
        payload = report_to_dict(report)
        payload["next_action"] = truth.next_action
        payload["next_action_reason"] = truth.next_action_reason
        click.echo(_json.dumps(payload, indent=2))
    else:
        click.echo(format_gate_report(report))
        click.echo(f"next_action: {truth.next_action}  ({truth.next_action_reason})")
