"""``coord drive-queue`` — the queue CLI and the tick processor (#1754, DQ-2).

The thin I/O shell around :mod:`coord.drive_queue`.  Everything that *decides*
lives there (``plan_tick``); everything that *touches the world* lives here:
the flock, the board fetch, the DQ-1 state accessors, the ``coord drive
--tmux`` subprocess, the escalation write.  Same split, for the same reason, as
``coord/drive.py`` (pure ``decide``) and ``coord/commands/drive.py`` (thin
Click wrapper).

WHY A SEPARATE COMMAND GROUP.  ``drive`` itself spends its argument positions
on ``REPO ISSUE``, which is why its ``--tmux`` companions are flat
(``drive-sessions``/``drive-attach``/``drive-stop``).  The queue has a real
verb set of its own (add/list/remove/move/status/tick), so it gets a group —
``coord drive-queue <verb>`` — rather than six more hyphenated top-level
commands.

TWO POSTURES WORTH KEEPING WHEN EDITING THIS FILE:

* **Fail closed.**  An unreadable board aborts the tick without launching
  anything.  A transient GitHub/daemon error must never read as "nothing is
  running" — that reads as free capacity and stacks drives on live work.
* **Launch out of process.**  ``coord drive --tmux`` is a subprocess, never an
  inline ``Driver.run()``.  A drive runs 60–90 minutes; an inline one under a
  ``Type=oneshot`` timer would hold the unit for hours, and the tick would
  stop being a tick.  ``--tmux`` already waits for a live session writing its
  run log before exiting 0 (#1606), so a non-zero exit here is a genuinely
  failed attempt, not an unknown.
"""

from __future__ import annotations

import json as _json
import logging
import os
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

import click

from coord.block_log import INTERVENTION_CATEGORIES, STALL_STATES
from coord.commands._common import _CONFIG_OPTION, apply_pipeline_track_labels_best_effort
from coord.dispatch_liveness import is_credential_probe_refusal_reason
from coord.drive_state import WORK_LIKE
from coord.drive_queue import (
    APPLY_APPLIED,
    APPLY_FAILED,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_PARALLEL,
    DEFAULT_MAX_PARALLEL_PER_REPO,
    HOLD_FIRED,
    HOLD_RELEASED,
    HOLD_SCOPE_ENTRY,
    HOLD_SCOPE_FLEET,
    MAX_BLOCKED_RESUMES,
    PRODUCTION_TICK_INTERVAL_HINT_SECONDS,
    QUEUE_ALERT_ISSUE,
    QUEUE_ALERT_REPO,
    QUEUE_ALERT_STAGE,
    RESUME_PROBE_TIMEOUT_SECONDS,
    ROLL_LEDGER_CUMULATIVE_BOUND_SECONDS,
    ROLL_PENDING_DEFAULT_MAX_DEFERRALS,
    ROLL_PENDING_DEFAULT_TTL_SECONDS,
    STATE_BLOCKED,
    STATE_DONE,
    STATE_FAILED,
    STATE_PARKED,
    STATE_RUNNING,
    STATE_WAITING,
    STUCK_QUEUE_STATES,
    TERMINAL_QUEUE_STATES,
    BoardView,
    ExistingPrMatch,
    IssueFacts,
    MergedPrMatch,
    ProbeResult,
    QueueEntry,
    QueueError,
    RollLedger,
    RollPending,
    TickPlan,
    add_preflight_notice,
    apply_gate_status,
    build_board_view,
    closed_or_merged_add_refusal,
    conventional_branch_patterns,
    describe_roll_pending_expiry,
    describe_roll_pending_hold,
    detect_unreachable_waits,
    diagnose_blocked_after,
    effective_max_fix_rounds,
    entries_from_rows,
    entry_key,
    existing_pr_add_refusal_without_board_work,
    existing_pr_add_resume_note,
    existing_pr_relaunch_remedy,
    find_cycle,
    fired_holds,
    flag_shadows_config_warning,
    format_coarse_duration,
    format_intervention_reason,
    fresh_interventions,
    INTERVENTION_DEFAULT_STALE_SECONDS,
    is_benign_queue_alert_command,
    is_dispatch_failure_reason,
    is_fix_round_ceiling_blocked,
    is_merge_gate_block_reason,
    is_merge_stage_death_reason,
    is_permanent_block_reason,
    is_policy_refusal_reason,
    is_pre_dispatch_block_reason,
    is_premise_refusal_reason,
    is_review_fix_budget_stop_reason,
    is_test_stage_routing_dead_end_reason,
    is_unsatisfiable_prereq_reason,
    merge_gate_remedy_command,
    merge_plan_inspect_command,
    pace_adjusted_max_parallel,
    parse_after_spec,
    parse_key,
    pending_probe_targets,
    plan_is_destructive,
    plan_tick,
    remaining_fix_rounds,
    render_plan,
    effective_repo_capacities,
    resolve_max_parallel,
    resolve_max_parallel_per_repo,
    resolve_repo_ceilings,
    running_entry_keys,
    test_routing_recovery_unconfirmed_reason,
    unmet_hard_after_for_stacking,
    unreachable_wait_alert,
    validate_apply_gate,
    validate_enqueue,
)
from coord.models import (
    coordinator_doc_overlap,
    coordinator_owned_docs,
    trust_issue_closed_for,
)
from coord.overlap_predict import (
    AUDIT_CATEGORY,
    EVENT_PREDICTED,
    EVENT_SCORED,
    OUTCOME_UNKNOWN,
    SOURCE_DECLARED,
    Overlap,
    Prediction,
    classify_outcome,
    collect_candidate_files,
    declared_footprints,
    fanout_warnings,
    fragment_directories,
    fragment_directory_notes,
    inflight_footprints,
    malformed_files_warning,
    overlap_would_run_before,
    parse_declared_files,
    predict_overlap,
    predictions_from_audit,
    tally,
)

if TYPE_CHECKING:  # pragma: no cover — typing only
    from coord.branch_model import StackPrereqFacts
    from coord.client import DriveQueueRead
    from coord.config import Config
    from coord.merge_queue import QueuedMerge
    from coord.models import RideAlongMember
    from coord.usage_limits import PaceDecision

log = logging.getLogger(__name__)

# Wall-clock ceiling for the `coord drive --tmux` launch subprocess.  The
# launch itself only blocks for #1606's liveness verification (16 × 0.5s) plus
# interpreter startup; this is a backstop against a wedged tmux server, not a
# budget.
_LAUNCH_TIMEOUT_SECONDS = 120.0

# #3600 review round 1: a ceiling on `target.deferrals` past which the
# launch-time free pass below (a race between the tick's own
# `no_eligible_host` precheck and the actual `coord drive --tmux`
# resolution a few hundred ms later) stops excusing a failed launch, even
# when the post-launch re-observation confirms the fleet is still
# genuinely ineligible. Without this, a condition that happens to stay
# true for a long time (an extended release cordon left in place for
# hours, a fleet-health flap that never recovers) would free-pass
# FOREVER: the entry never leaves `waiting`, so `attempts` never reaches
# `DEFAULT_MAX_ATTEMPTS`, it never reaches `blocked`, and nothing
# escalates — the exact "a gate must be able to fail" shape #2096 warns
# about, just moved one layer down instead of removed. `deferrals` is the
# SAME counter every other benign-deferral path in this module bumps (see
# `coord.drive_queue.plan_tick`'s `Deferral`-driven writes) — reusing it
# here rather than inventing a parallel per-reason streak means a row
# that has genuinely been passed over a lot, for whatever mix of benign
# reasons, eventually gets charged regardless of which reason fired most
# recently. 20 mirrors `coord.drive_queue.ROLL_PENDING_DEFAULT_MAX_DEFERRALS`'s
# own reasoning: `coord-drive-queue.timer` fires roughly every 3 minutes in
# production, so 20 deferrals is ~an hour of ticks — generous enough to ride
# out an ordinary release roll, but not unbounded. Once crossed, the entry
# falls through to the normal attempt-charging path below, same as any
# other launch failure.
_NO_ELIGIBLE_HOST_FREE_PASS_MAX_DEFERRALS = 20

# Wall-clock ceiling for the tick's own `coord merge --only` attempt
# (#2350's fast path, `_run_merge_only_candidates`).  Deliberately its OWN
# constant, not a reuse of `_LAUNCH_TIMEOUT_SECONDS` above: that one is
# scoped to a `coord drive --tmux` launch, which only ever blocks on #1606's
# bounded liveness check, so 120s is already generous there.  `coord merge
# --only` is a different animal — elsewhere in the codebase
# (`Driver._spawn` in `coord/drive.py`) the SAME subcommand runs under NO
# subprocess timeout at all, nested inside up to a 1800s merge-lock
# acquisition, i.e. the existing precedent treats its runtime as
# unbounded/long, not launch-fast.  This call site does still want a
# backstop — unlike `_spawn`'s fire-and-forget, this one runs synchronously
# inside `drive_queue_tick`, in a loop over every `merge_only` candidate
# this tick found (typically 0-2, see `_fetch_merge_only_ready`, but not
# hard-capped), and a wedge here stalls the whole tick — so it gets a wider
# ceiling than the launch check instead of no ceiling at all, without going
# fully unbounded: `coord-drive-queue.service` (the deployed timer unit)
# gives the ENTIRE `coord drive-queue tick` invocation only 300s
# (`TimeoutStartSec`) before systemd kills it outright, which is a harder
# and less graceful stop than this subprocess's own SIGKILL. 240s leaves
# room for one slow `gh pr merge`/git round trip on a bad network day
# without letting a single candidate alone consume the whole tick's outer
# budget (this PR's invocation never passes `--revalidate`, so
# `wait_for_ci_settle`'s up to 360s doesn't even apply today, but the argv
# could grow that flag later — revisit this ceiling together with
# `coord-drive-queue.service`'s `TimeoutStartSec` if it does).
_MERGE_ONLY_TIMEOUT_SECONDS = 240.0

# Counts are rendered in pipeline order, not alphabetically, so
# `coord drive-queue status` reads as "1 running · 1 waiting". `parked`
# (#1891) sits between `waiting` and `blocked` — closer to "nothing wrong"
# than to "needs a human", but distinct from both, which is the entire point
# of the state: a held queue must not look like an idle one, see
# `coord.drive_queue.STATE_PARKED`'s docstring.
_STATE_ORDER = (
    STATE_RUNNING, STATE_WAITING, STATE_PARKED, STATE_BLOCKED, "done", "failed",
)


_GROUP_HELP = """The operator-declared `coord drive` work queue (#1750).

`coord drive` drives ONE issue; nothing decided what to drive next, so an
overnight batch was a bash loop that (twice) launched on top of live work.
This is the durable, board-backed replacement: declare the order once, then
let `tick` launch at most one drive per run, first-eligible-wins, never past
the concurrency ceiling.

Run `tick` from a systemd timer (DQ-4) or by hand, on any machine that can
reach the board daemon — the board itself is fleet-global. Liveness of a
RUNNING entry is not: it is always a local `tmux` read, so a tick only ever
confirms a session it launched itself. A tick run on a different machine than
the one that launched an entry reads that entry as UNKNOWN, not dead, and
leaves it alone rather than reaping a healthy drive out from under another
host (#1870).
"""


@click.group("drive-queue", help=_GROUP_HELP)
def drive_queue_group() -> None:
    pass


# ── add ──────────────────────────────────────────────────────────────────────


@drive_queue_group.command("add")
@click.argument("repo")
@click.argument("issue", type=int)
@click.option("--machine", default="", help="Pin the drive to one machine (default: let `coord drive` route it).")
@click.option(
    "--after",
    "after_specs",
    multiple=True,
    default=(),
    help=(
        "Pre-req issues that must land first. `N` or `REPO#N`, comma-separated, "
        "repeatable. Bare numbers resolve against REPO. When the real reason "
        "is shared files rather than a functional dependency, prefer letting "
        "#2247's predictor chain the edge automatically, or pass "
        "--order-only — both get #4037's stale-edge sweep for free, which a "
        "plain --after never does."
    ),
)
@click.option(
    "--order-only",
    "--after-order",
    "order_only",
    is_flag=True,
    default=False,
    help=(
        "Mark every --after edge on THIS add as ORDERING ONLY, not a real "
        "dependency — the #2247 predictor's own posture for an edge whose "
        "only reason is shared files (#4263). Same drop rules as a "
        "predicted edge: #4037's sweep removes it the moment its target is "
        "blocked, parked, dequeued, or stuck behind one of those, instead "
        "of leaving this entry queued-but-blocked behind it forever. "
        "Requires --after; never applies to #2247's own auto-chained edges, "
        "which already carry predicted provenance on their own."
    ),
)
@click.option(
    "--position",
    type=int,
    default=None,
    help="Insert at this 0-based slot instead of appending at the tail.",
)
@click.option(
    "--hold-after",
    is_flag=True,
    default=False,
    help=(
        "Deploy gate: when this entry completes, hold the queue — launch "
        "NOTHING until a human deploys and runs `drive-queue resume` (or "
        "`--resume-when` starts passing). `merged` is not `live`."
    ),
)
@click.option(
    "--hold-reason",
    default="",
    help="What the operator must do while the gate is held. Shown in the alert.",
)
@click.option(
    "--resume-when",
    default="",
    help=(
        "Optional shell probe re-run each tick while the gate is held; exit 0 "
        f"auto-releases it. Killed at {RESUME_PROBE_TIMEOUT_SECONDS:.0f}s and "
        "treated as a failure. Requires --hold-after."
    ),
)
@click.option(
    "--no-predict-overlap",
    is_flag=True,
    default=False,
    help=(
        "Skip #2247's predicted file-overlap ordering for this add — queue it "
        "exactly where the flags say, even if its declared files collide with "
        "work already in flight."
    ),
)
@click.option(
    "--reject-after",
    "reject_after_specs",
    multiple=True,
    default=(),
    help=(
        "#2603: predicted #2247 edges to NOT auto-apply, even though this "
        "add's own output says they were found. `N` or `REPO#N`, "
        "comma-separated, repeatable. Narrower than --no-predict-overlap, "
        "which drops EVERY prediction for this add — this drops only the "
        "edge(s) named, e.g. one an operator has independently confirmed is "
        "stale (a squash-merged branch, a since-edited declaration), while "
        "still applying anything else #2247 found."
    ),
)
@click.option(
    "--scope",
    "hold_scope",
    type=click.Choice([HOLD_SCOPE_ENTRY, HOLD_SCOPE_FLEET]),
    default=HOLD_SCOPE_ENTRY,
    show_default=True,
    help=(
        "How far a fired gate reaches (#2186). `entry` holds only entries "
        "whose own --after names THIS one. `fleet` is the whole-queue stop — "
        "launch NOTHING anywhere, for the rare case (a rename, a schema "
        "migration) where that is really what's needed. Requires --hold-after."
    ),
)
@click.option(
    "--max-fix-rounds",
    "max_fix_rounds",
    type=int,
    default=None,
    help=(
        "#2604: override the `coord drive --tmux --max-fix-rounds` THIS "
        "entry's tick-launched drive gets. Omit to use "
        "pipeline.max_fix_rounds (or, absent that, "
        "coord.drive_queue.DEFAULT_TICK_MAX_FIX_ROUNDS — deliberately lower "
        "than interactive `coord drive`'s own default of 3, since an "
        "unattended fix round that goes nowhere costs a queue slot for "
        "hours, not a human a few minutes of noticing). Re-adding an "
        "already-queued entry WITHOUT this flag reverts it to the fleet "
        "default — it does not leave a previous override in place. NOTE "
        "(#2972): the ceiling this budgets against is scoped to the ISSUE, "
        "all-time across every past drive session for it — `remove` + `add` "
        "resets the queue ROW (attempts=0) but NOT that history, so a "
        "remove+add on an entry that already burned its budget can still "
        "land back at the ceiling on its very next relaunch. Pass a larger "
        "--max-fix-rounds here to actually give it a clean slate."
    ),
)
@click.option(
    "--no-acceptance",
    "no_acceptance",
    is_flag=True,
    default=False,
    help=(
        "#2589: per-entry passthrough of `coord drive --no-acceptance` — "
        "skip #1453's oracle-loop JIT slice authoring for THIS entry's "
        "tick-launched drive (use when the issue's own deliverable has no "
        "user-visible behaviour for a slice to exercise, e.g. a config "
        "schema change — see the #2531 incident). Following that advice by "
        "running `coord drive` directly instead bypasses the queue's own "
        "--max-parallel-per-repo ceiling; this flag is how to follow it "
        "THROUGH the queue instead. Re-adding an already-queued entry "
        "WITHOUT this flag reverts it to the ordinary oracle-loop path — it "
        "does not leave a previous passthrough in place."
    ),
)
@click.option(
    "--terraform-plan-json",
    "plan_json_path",
    type=click.Path(exists=True, dir_okay=False, path_type=str),
    default=None,
    help=(
        "#3236: path to a `terraform show -json <planfile>` capture for "
        "this entry's deploy gate. Parsed for destroy/replace "
        "resource_changes — a plan containing either makes this gate "
        "destructive (same effect as --terraform-destructive) and refuses "
        "--resume-when outright; a plan containing neither is stored as "
        "non-destructive."
    ),
)
@click.option(
    "--terraform-destructive",
    "force_destructive",
    is_flag=True,
    default=False,
    help=(
        "#3236: manually declare this deploy gate as carrying a "
        "destroy/replace terraform plan (e.g. reviewed by hand, no JSON "
        "capture available). Refuses --resume-when the same way a parsed "
        "destructive --terraform-plan-json does — releasing this gate then "
        "requires a human, via `coord drive-queue apply-verdict --applied` "
        "or `coord drive-queue resume`, never an automated probe."
    ),
)
@_CONFIG_OPTION
def drive_queue_add(
    repo: str,
    issue: int,
    machine: str,
    after_specs: tuple[str, ...],
    order_only: bool,
    position: int | None,
    hold_after: bool,
    hold_reason: str,
    resume_when: str,
    no_predict_overlap: bool,
    reject_after_specs: tuple[str, ...],
    hold_scope: str,
    max_fix_rounds: int | None,
    no_acceptance: bool,
    plan_json_path: str | None,
    force_destructive: bool,
    config_path: Path,
) -> None:
    """Queue REPO ISSUE for `coord drive`, or update it if already queued.

    Validation happens BEFORE the write, the same posture `coord milestone
    write-order` takes for `## Work order`: a self-edge or a dependency cycle
    exits non-zero and leaves the queue exactly as it was.

    #2247: when this issue's DECLARED files (a `## Files` block in its body)
    collide with work already in flight in the same repo, the entry is chained
    `--after` that work automatically and the reason is recorded. That is an
    ORDER change, never a refusal — see `coord.overlap_predict`.

    #2603: the printed reason names each edge's PROVENANCE, not just its
    conclusion — the compared branch and head sha, whether #2602's liveness
    check actually confirmed the branch was still open, and how old a
    `[declared]` edge's cached body was — because a stale prediction and a
    correct one render identically without it. `--reject-after` drops one
    named edge without disabling the whole feature (`--no-predict-overlap`
    still does that, for everything at once).

    #4263: `--order-only` marks every edge THIS add's own `--after` named
    (never #2247's auto-chained ones, which are already provenanced) as
    ordering-only — recorded the same way a predicted edge is, so
    `coord.board_doctor.sweep_predicted_after_edges` drops it the moment
    its target is blocked/parked/dequeued, instead of the entry waiting on
    it forever. Use it (or just let the predictor find the edge itself)
    whenever the real reason for an `--after` is shared files, not a
    genuine dependency.
    """
    from coord.state import enqueue_drive_queue, list_drive_queue  # noqa: PLC0415

    existing_entries = entries_from_rows(list_drive_queue())
    if max_fix_rounds is not None and max_fix_rounds < 1:
        raise click.ClickException("--max-fix-rounds must be a positive integer")
    # #2839: reused below for the Pipeline label write's slug resolution, so
    # that best-effort projection costs no SECOND config load (a `GET /config`
    # round trip to the board daemon on a thin client). `None` on the
    # documented fail-open path — an unloadable config never blocks an
    # enqueue, and never blocks the label write either.
    cfg: Config | None = None
    try:
        after = parse_after_spec(after_specs, repo)
        # #2603: reuses `--after`'s own `N` / `REPO#N` parsing — a rejected
        # edge is named the same way an operator would name a real one.
        reject_after = set(parse_after_spec(reject_after_specs, repo))
        cfg = validate_config_repo(config_path, repo)
        validate_hold_flags(hold_after, hold_reason, resume_when, hold_scope)
        validate_enqueue(existing_entries, repo, issue, after)
    except QueueError as exc:
        raise click.ClickException(str(exc)) from None
    # #4365: force a live re-read of THIS issue's own state/stateReason
    # before the row below is written, but ONLY when the board's CURRENT
    # cache already has something stale to correct — a merged work-like row
    # or a cached `issues` row reading closed for this exact key. An issue
    # that has never merged/closed has nothing #4365's gap can bite, so
    # gating on this keeps the overwhelmingly common "fresh issue" `add`
    # exactly as cheap as before (no GitHub round trip) — the same trade
    # `_issue_body`'s own docstring makes for the unrelated #2601 body-
    # staleness case. `enqueue_drive_queue`'s write below is a pure
    # metadata upsert — it does not touch the SEPARATE `issues` cache row
    # `IssueFacts.landed`/`.reopened` reads off, which otherwise only
    # refreshes on `coord.serve_app`'s own periodic issues-sync cadence.
    # `coord drive-queue remove` + `add` on a reopened issue (the documented
    # requeue remedy) was confirmed live still reading a `merged` cache row
    # from before the reopen for ~50 minutes, because nothing had told that
    # cache a reopen happened (coord-tui#134) — this closes that gap at the
    # one place it matters: the add that is about to make the tick trust
    # this issue's facts again. #4513's own closed-issue refusal reads its
    # verdict off this SAME call's return value (when it ran at all) —
    # see the comment at that refusal for why that keeps it exactly as
    # cheap as this sync already is, rather than forcing a second
    # redundant live read for the identical question.
    live_issue_sync: dict | None = None
    if _cached_facts_may_be_stale_merged_or_closed(repo, issue):
        live_issue_sync = _force_live_issue_sync(cfg, repo, issue)
    # #4263: `--order-only` names a PROPERTY of this add's own `--after`
    # edges, not a standalone action — with nothing to mark, it is a
    # usage error, the same posture `validate_hold_flags` takes for
    # `--resume-when`/`--hold-reason` without `--hold-after`.
    if order_only and not after:
        raise click.ClickException(
            "--order-only requires --after (nothing to mark ordering-only)"
        )
    # #4263: captured BEFORE #2247's own `auto_after` is appended below —
    # order-only provenance is only ever recorded for edges THIS add's own
    # `--after` named; the predictor's edges already carry predicted
    # provenance on their own and must never be double-marked.
    order_only_keys = list(after) if order_only else []

    # #4245 part 7: refuse outright for an issue currently riding a
    # ride-along bundle — it has no queue row of its own ON PURPOSE
    # (`coord.models.RideAlongMember`'s docstring), and adding one here
    # would give it a second, independently-launchable identity while the
    # anchor's own leg is already working through it. Fails OPEN on a read
    # failure (never blocks an ordinary `add` on a transient DB hiccup),
    # same posture every other advisory read in this module takes.
    try:
        from coord.state import load_riding_members as _load_ride_along_riding  # noqa: PLC0415

        riding_member = next(
            (
                m
                for m in _load_ride_along_riding(["riding"])
                if m.anchor_repo == repo and m.member_issue == issue
            ),
            None,
        )
    except Exception:  # noqa: BLE001 — advisory read; see comment above
        riding_member = None
    if riding_member is not None:
        raise click.ClickException(
            f"{entry_key(repo, issue)} is {_ride_along_reason_text(riding_member)} "
            "— it has no queue row of its own while it rides"
        )

    # #3236: resolve destructiveness BEFORE the write — a parsed plan wins
    # over (i.e. ORs with) --terraform-destructive, never overrides it, so a
    # human's manual declaration can never be silently relaxed by a plan
    # JSON that happens to parse as additive-only.
    plan_destructive = bool(force_destructive)
    if plan_json_path:
        try:
            plan_data = _json.loads(Path(plan_json_path).read_text())
        except (OSError, ValueError) as exc:
            raise click.ClickException(
                f"could not parse --terraform-plan-json {plan_json_path}: {exc}"
            ) from None
        if not isinstance(plan_data, dict):
            raise click.ClickException(
                f"--terraform-plan-json {plan_json_path} is not a JSON object "
                "(expected `terraform show -json <planfile>` output)"
            )
        if plan_is_destructive(plan_data):
            plan_destructive = True
    try:
        validate_apply_gate(resume_when, plan_destructive)
    except QueueError as exc:
        raise click.ClickException(str(exc)) from None

    # #2186: the UPDATE path in `_enqueue_drive_queue_local` always writes
    # whatever `hold_scope` THIS call passed (default `entry`) — so re-adding
    # an already fleet-scoped gate without repeating `--scope fleet` silently
    # narrows it. That fails toward the safer/narrower scope, not a
    # correctness bug, but it is a real behaviour change an operator who only
    # meant to touch `--machine`/`--after` would not expect, so it is echoed
    # rather than left silent.
    previous = next((e for e in existing_entries if e.key == entry_key(repo, issue)), None)
    scope_downgrade_warning = ""
    if (
        previous is not None
        and previous.hold_scope == HOLD_SCOPE_FLEET
        and hold_after
        and hold_scope != HOLD_SCOPE_FLEET
    ):
        scope_downgrade_warning = (
            f"\nwarning: {entry_key(repo, issue)} was scope=fleet — this add did not "
            f"repeat --scope {HOLD_SCOPE_FLEET}, so its gate is now scope={hold_scope} "
            "(entries-only). Pass --scope fleet again if the fleet-wide stop was still needed."
        )

    # #4513: refuse OUTRIGHT when an issue is already CLOSED — a re-add
    # minutes after the real PR landed and the issue closed (quadraui#4023:
    # `coord drive-queue add quadraui 4023` ran minutes after PR #4042
    # merged and the issue closed) must not leave a fresh `waiting` row
    # behind with nothing left to drive. Gated the SAME two shapes as the
    # #2377 open-PR guard right below (a true fresh insert, or a requeue
    # over an already-stuck row) — every OTHER `add` is a routine metadata
    # edit to a row already healthy on the expected Work -> Test -> Review
    # -> Merge path, where the signal can't fire. `issue_closed` costs
    # nothing extra: it reads `live_issue_sync` above rather than spending
    # a second live `get_issue` round trip for the identical question — so
    # it is only ever confirmed when the #4365 staleness gate already
    # forced that read, same "never force a live call the cache gives no
    # reason to" discipline.
    #
    # #4513 review: this clause must NEVER fire off a merged PR alone when
    # the issue itself reads OPEN. `coord drive-queue remove` + `add` is
    # the documented remedy for a reopened issue (the comment above
    # `live_issue_sync`'s own assignment) — right after `remove`, `previous`
    # is `None`, so this guard runs, and the OLD work branch's PR still
    # reads MERGED even though the issue is now open again. The same shape
    # covers an operator re-adding a still-open `merged-partial` issue to
    # drive its own documented remainder on the SAME issue (a merged PR on
    # an open issue is exactly what both legitimate cases look like). Only
    # `issue_closed` can trigger a refusal; `merged_pr` is resolved — and
    # the one genuinely NEW live read this adds, fail-open on any error,
    # same posture as `_existing_pr_match` below — purely to NAME the PR
    # in that message, never to refuse on its own.
    if previous is None or previous.state in STUCK_QUEUE_STATES:
        issue_closed = bool(
            live_issue_sync
            and str(live_issue_sync.get("state") or "").lower() == "closed"
        )
        merged_match = _merged_pr_match(config_path, repo, issue) if issue_closed else None
        closed_or_merged_refusal = closed_or_merged_add_refusal(
            repo, issue, issue_closed=issue_closed, merged_pr=merged_match,
        )
        if closed_or_merged_refusal is not None:
            raise click.ClickException(closed_or_merged_refusal)

    # #4554: an OPEN PR already on this entry's conventional branch name(s)
    # used to refuse this `add` outright for two shapes — red/stale CI
    # ("fix it forward yourself") and fully green with every gate clear
    # ("merge it instead") — for the same two cases #2377 ever reaches this
    # check at all: a true fresh insert (`previous is None` — including the
    # `coord drive-queue remove <k> && coord drive-queue add <k>` remedy,
    # which drops the row entirely before this `add` runs, so by then there
    # is no `previous` left either) and a requeue-style `add` over an
    # already-stuck row (`previous.state` in `STUCK_QUEUE_STATES` — the
    # #2972 "bump --max-fix-rounds and re-add" pattern `_requeue_command`
    # documents). Both refusals left the issue unowned — no queue row, no
    # sweep able to act on it, every `--after` dependent waiting on a
    # prerequisite nothing queues any more (the quadraui#4102/#4139
    # incidents). `add` now queues the row instead whenever it can confirm
    # that is safe: `decide()` (`coord/drive.py`) only ever dispatches a
    # fresh Work leg when ``state.work_aid`` is unset, and `project()`
    # (`coord/drive_state.py`) takes that straight off the board's own
    # WORK_LIKE assignment rows for this (repo, issue) — NOT off the PR
    # itself. A PR can exist with no such row (human-authored, filed under
    # a different issue key, or created outside the coordinator entirely);
    # queuing over one of those would start a brand-new Work leg and
    # clobber it, exactly what #2377 guarded against. So this confirms the
    # board row is actually there (#4554 review) before trusting the
    # resume note below — and keeps the old outright refusal for the one
    # case it is not. `_enqueue_drive_queue_local` is a pure metadata
    # upsert for every OTHER case too — `waiting`/`running` entries that
    # pushed their own (healthy, simply not-yet-green) PR on the expected
    # path through Work -> Test -> Review -> Merge, and routine
    # `--hold-after`/`--machine`/`--after` edits to those already kept
    # working even though a matching PR existed.
    existing_pr_resume_note = ""
    if previous is None or previous.state in STUCK_QUEUE_STATES:
        existing_match = _existing_pr_match(config_path, repo, issue)
        if existing_match is not None:
            work_aid, _work_status, _work_machine = _latest_work_assignment(repo, issue)
            if not work_aid:
                raise click.ClickException(
                    existing_pr_add_refusal_without_board_work(repo, issue, existing_match)
                )
        # #3539/#4554: `existing_pr_add_resume_note` tells all of its
        # remaining shapes apart on its own (no match at all / red /
        # green-but-missing-gates / fully green) — see its own docstring.
        # Silently queuing a resume with no echo at all would read
        # identically to a fresh `add` and hide the exact trap #3539 first
        # reported (an operator with no way to tell this add is about to
        # drive the SAME branch, not a new one).
        existing_pr_resume_note = existing_pr_add_resume_note(
            repo, issue, existing_match
        )

    # #2247: predicted file overlap ORDERS, never refuses. Anything that goes
    # wrong in here (unreadable body, unreachable board, a failed compare)
    # yields an empty prediction and this add behaves exactly as it did before
    # the feature existed.
    prediction = Prediction()
    staleness_note = ""
    malformed_note = ""
    coordinator_doc_note = ""
    auto_after: list[str] = []
    rejected_after: list[str] = []
    # #3395 rule 2: overlaps against an already-queued, not-yet-dispatched
    # entry that THIS add is positioning ahead of — the edge for those goes
    # on the INCUMBENT (`entry --after this add`), applied further down once
    # this add's own row exists, never on `after` above (that would chain
    # this add behind an entry it is about to run in front of).
    reverse_candidates: list[tuple[QueueEntry, Overlap]] = []
    reverse_rejected: list[str] = []
    if not no_predict_overlap:
        prediction, staleness_note, malformed_note, candidate_body = _predict_overlap(
            config_path, repo, issue, existing_entries
        )
        effective_position = _resolve_effective_new_position(position, previous)
        forward_keys, all_reverse = _partition_overlap_after(
            existing_entries,
            effective_position,
            prediction,
            previous_position=previous.position if previous is not None else None,
        )
        # #2603's --reject-after is the same narrower escape hatch for a
        # REVERSED edge too — it names the OTHER entry's key either way, so
        # an operator does not need to know which direction rule 2 picked to
        # veto it.
        reverse_candidates = [
            (entry, overlap) for entry, overlap in all_reverse
            if entry.key not in reject_after
        ]
        reverse_rejected = [
            entry.key for entry, _overlap in all_reverse if entry.key in reject_after
        ]
        candidate_after = _applicable_auto_after(
            existing_entries, repo, issue, after, prediction,
            candidate_keys=forward_keys,
        )
        # #2603: --reject-after is the narrower escape hatch — it drops only
        # the named edge(s) from what actually gets applied, never the whole
        # prediction (that's what --no-predict-overlap is for).
        auto_after = [k for k in candidate_after if k not in reject_after]
        rejected_after = [k for k in candidate_after if k in reject_after]
        after = [*after, *auto_after]
    else:
        candidate_body = _candidate_body_only(config_path, repo, issue)

    # #4008: this candidate's OWN `## Files` naming a coordinator-owned doc
    # is guaranteed to merge partial — the mechanical review gate
    # (coord.review's COORDINATOR-OWNED DOC EDITED check) will reject any
    # diff that edits it, no matter how correct the rest looks. Flagging it
    # here, at enqueue, is what lets the Work briefing
    # (`coord.dispatch.post_briefing`) strip it into do-not-touch BEFORE the
    # worker ever sees it as something to edit. Deliberately OUTSIDE the
    # `no_predict_overlap` branch above: `--no-predict-overlap`'s own help
    # text promises only to skip #2247's file-overlap ORDERING, nothing
    # about this unrelated doc-ownership signal, so passing it must not also
    # silence this warning.
    coordinator_doc_note = _coordinator_doc_declared_warning(cfg, repo, candidate_body)
    if coordinator_doc_note:
        _record_coordinator_doc_declared(repo, issue, coordinator_doc_note)

    enqueue_drive_queue(
        repo,
        issue,
        machine=machine or None,
        after=after,
        position=position,
        hold_after=hold_after,
        hold_reason=hold_reason,
        resume_when=resume_when,
        hold_scope=hold_scope,
        max_fix_rounds=max_fix_rounds,
        no_acceptance=no_acceptance,
        plan_destructive=plan_destructive,
    )
    # #2235 Phase 0 / #3889 review: re-queuing a `blocked`/`parked` row IS
    # the same operator intervention `remove` already logs — the #2972
    # "bump --max-fix-rounds and re-add" remedy, and the `remove && add`
    # requeue both land here. `previous` is the PRE-mutation entry (read
    # above, before `enqueue_drive_queue` overwrote its row), the same
    # "read first or the state is gone" posture `remove` takes. Logs
    # nothing for a fresh insert (`previous is None`) or a routine metadata
    # edit on a `waiting`/`running` entry — see
    # `_record_operator_release_entry`'s own guard.
    _record_operator_release_entry(previous, resolution="operator_requeued")
    # #3395: apply the REVERSED edges rule 2 selected — writing to the
    # INCUMBENT entry's own row, now that this add's row exists to name as
    # its `--after`. Must run after the write above: it names `entry_key
    # (repo, issue)` as a pre-req, and while nothing here checks the row for
    # existence, doing this first keeps the audit trail (both events land in
    # enqueue order, not out of order relative to `queued ...`) intuitive to
    # read back.
    reverse_applied: list[tuple[QueueEntry, Overlap]] = []
    if reverse_candidates:
        reverse_applied = _apply_reversed_overlap_after(
            existing_entries, entry_key(repo, issue), after, reverse_candidates,
        )
    # #2839: queueing a drive is a strictly STRONGER statement than "send to
    # Pipeline" (`coord track`), so it must never leave the issue in a
    # weaker label state — apply the same `coord` + `status:ready` labels
    # `track` does, resolved through the SAME `cfg` already loaded above
    # (coordinator.yml's `name:` is routinely not the GitHub slug, so the
    # forge needs the resolved `github:` value, not `repo`). Best-effort/
    # non-blocking (a GitHub outage warns and carries on; the board row above
    # is already written and is the
    # source of truth for queue membership) and skipped for an entry that is
    # already `running` — #2821 was mid-drive with `coord` but no
    # `status:*`, and re-adding `status:ready` to a running card would
    # misrepresent it as not-yet-started. This is enqueue-time ONLY: never
    # mirrored onto `coord drive-queue remove`, which must not untrack.
    if previous is None or previous.state != STATE_RUNNING:
        apply_pipeline_track_labels_best_effort(repo, issue, config=cfg)
    if auto_after:
        _record_overlap_prediction(repo, issue, prediction, auto_after)
    if order_only_keys:
        _record_order_only_after(repo, issue, order_only_keys)
    suffix = f" after {', '.join(after)}" if after else ""
    order_only_note = (
        f" · order-only: {', '.join(order_only_keys)}" if order_only_keys else ""
    )
    pinned = f" on {machine}" if machine else ""
    fix_rounds_note = f" · max-fix-rounds={max_fix_rounds}" if max_fix_rounds else ""
    no_acceptance_note = " · --no-acceptance" if no_acceptance else ""
    gate = ""
    if hold_after:
        gate = " · holds the queue when done"
        if hold_scope == HOLD_SCOPE_FLEET:
            gate += " (fleet-wide — nothing anywhere launches)"
        if plan_destructive:
            gate += (
                " · DESTRUCTIVE (destroy/replace) — human release only, via "
                "`coord drive-queue apply-verdict --applied` or `coord "
                "drive-queue resume` (#3236)"
            )
        elif resume_when:
            gate += f" (auto-resume when `{resume_when}` passes)"
    # #2601: the reason (if an edge was actually applied), any high-fanout
    # directory-token warning (independent of whether the edge stuck — a
    # cycle-dropped edge's token is just as worth narrowing), and a staleness
    # note when the candidate's own body could only be read from cache.
    # #2603: plus, when known, how old each APPLIED `[declared]` edge's OTHER
    # side is, and confirmation of anything --reject-after dropped — shown
    # even if that leaves nothing else to report, since a rejection an
    # operator asked for and got no acknowledgement of looks identical to one
    # that silently didn't take.
    # #3258: plus a warning when THIS candidate's own `## Files` heading
    # parsed to zero paths — the silent-miss this issue is about. Shown
    # regardless of whether anything else fired, for the same reason as the
    # --reject-after confirmation above: an author who wrote a declaration
    # that never took must not see output byte-identical to "declared
    # nothing".
    # #3395: plus, for every REVERSED edge rule 2 applied, a line naming the
    # INCUMBENT entry and why the direction is flipped from #2247's usual
    # "ordered --after" reading — an unexplained edge on a row OTHER than
    # the one this `add` named is exactly the kind of surprise an operator
    # needs the reason for immediately, not by going and reading that row's
    # own `last_reason` separately.
    overlap_notes: list[str] = []
    if auto_after:
        overlap_notes.append(prediction.reason)
        overlap_notes.extend(_declared_overlap_age_notes(prediction, auto_after))
    for entry, overlap in reverse_applied:
        overlap_notes.append(_reverse_overlap_reason(entry_key(repo, issue), overlap))
    all_rejected = [*rejected_after, *reverse_rejected]
    if all_rejected:
        overlap_notes.append(
            "rejected via --reject-after (not applied): " + ", ".join(all_rejected)
        )
    overlap_notes.extend(fanout_warnings(prediction))
    # #4304: a dropped fragment-directory / added-file match, independent
    # of whether an edge was actually applied this time around (the same
    # posture as the fanout warning right above) — so the drop stays
    # explainable instead of reading like the two sides never overlapped.
    overlap_notes.extend(fragment_directory_notes(prediction))
    if malformed_note:
        overlap_notes.append(malformed_note)
    if coordinator_doc_note:
        overlap_notes.append(coordinator_doc_note)
    if staleness_note:
        overlap_notes.append(staleness_note)
    overlap_note = ("\n" + "\n".join(overlap_notes)) if overlap_notes else ""
    click.echo(
        f"queued {entry_key(repo, issue)}{pinned}{suffix}{gate}{fix_rounds_note}"
        f"{no_acceptance_note}{order_only_note}{scope_downgrade_warning}{overlap_note}"
        f"{existing_pr_resume_note}"
    )

    # #2339: say out loud when this add cannot possibly accomplish anything —
    # a terminal ADVISORY work row that only `coord retry` clears, and/or an
    # upsert onto a `blocked`/`failed` entry whose run state `enqueue`
    # deliberately leaves alone. Emitted AFTER the `queued ...` line and never
    # fatal: the write already happened, and #2247's posture (order/advise,
    # never refuse) applies here for the same reason.
    aid, status, work_machine = _latest_work_assignment(repo, issue)
    notice = add_preflight_notice(
        repo,
        issue,
        previous,
        work_aid=aid,
        work_status=status,
        work_machine=work_machine,
    )
    if notice:
        click.echo(notice)


def _latest_work_assignment(repo: str, issue: int) -> tuple[str, str, str]:
    """``(assignment_id, status, machine)`` of *repo*#*issue*'s newest
    work-like row, or ``("", "", "")`` (#2339).

    Fail-open at every layer, exactly like :func:`_issue_body` above: `add`
    is an interactive command whose whole job is the write it already did, so
    an unreachable daemon, a missing board, or a shape this version does not
    recognise must degrade to "no preflight notice", never an error.

    Reads the same ``BoardFetcher`` projection `tick` uses (daemon HTTP when
    a `board_service` is configured, the local DB otherwise) and applies
    ``coord.drive_state``'s own "latest by ``dispatched_at``, restricted to
    ``WORK_LIKE``" rule — the same row `coord drive`'s `_decide_advisory`
    branches on, so the two cannot disagree about which assignment is
    current. Deliberately NO GitHub leg: confirming a *genuine* zero-commit
    advisory is `coord retry`'s job, and it does that itself.
    """
    try:
        from coord.drive_state import BoardFetcher  # noqa: PLC0415

        payload = BoardFetcher().fetch()
        rows = [
            a
            for a in (payload.get("assignments") or [])
            if a.get("repo_name") == repo
            and a.get("issue_number") == issue
            and a.get("type") in WORK_LIKE
        ]
        if not rows:
            return ("", "", "")
        latest = max(rows, key=lambda r: r.get("dispatched_at") or 0.0)
        return (
            str(latest.get("assignment_id") or ""),
            str(latest.get("status") or ""),
            str(latest.get("machine_name") or ""),
        )
    except Exception:  # noqa: BLE001 — see docstring
        return ("", "", "")


# ── #2247: predicted file-overlap ordering ───────────────────────────────────


def _issue_body(repo_name: str, issue_number: int) -> str:
    """This issue's body from the coordinator's OWN issue store, or ``""``.

    Daemon (a thin client's canonical copy) first, then the local ``issues``
    cache. Deliberately NO GitHub leg: `add` is an interactive command, the
    overwhelmingly common case is an issue with no `## Files` block at all,
    and putting a live `gh` round-trip on every one of those to learn nothing
    is a bad trade against a feature whose whole design premise is that no
    prediction is a fine answer. An issue the board has never synced simply
    gets today's behaviour — and #2246's post-merge sweep is what catches the
    collisions prediction misses.

    Fail-open at every layer — a body we cannot read means no prediction.
    """
    try:
        from coord.client import fetch_issue, resolve_board_service  # noqa: PLC0415

        svc = resolve_board_service()
        if svc is not None:
            row = fetch_issue(svc, repo_name, int(issue_number))
            if row is not None:
                return str(row.get("body") or "")
    except Exception:  # noqa: BLE001 — see docstring
        pass
    try:
        from coord import sql  # noqa: PLC0415
        from coord.db import get_connection  # noqa: PLC0415

        row = sql.execute(
            get_connection(),
            "SELECT body FROM issues WHERE repo_name = ? AND number = ?",
            (repo_name, int(issue_number)),
        ).fetchone()
        return "" if row is None else str(row["body"] or "")
    except Exception:  # noqa: BLE001 — see docstring
        return ""


def _live_issue_body(repo_github: str, issue_number: int) -> str | None:
    """A live ``gh issue view`` body for the ONE entry actually being enqueued.

    #2601: `_issue_body` above is a cache read by design — cheap, and correct
    for the overwhelmingly common case (no ``## Files`` block at all) and for
    every OTHER issue's declaration this module consults for a footprint. But
    that same design let a `gh issue edit` made directly against the
    tracker — bypassing `coord.state.edit_issue_content`'s cache mirror — go
    unnoticed: the predictor kept citing the removed line forever, because
    nothing had ever told the cache the edit happened.

    Called ONLY for the candidate (see `_candidate_body`), and only when its
    cached body already parses to a declaration — never on the common
    empty-declaration path, so this does not reintroduce the per-``add``
    GitHub round-trip the module was built to avoid.

    Fails open like every other fetch here: ``None`` on any error, and the
    caller falls back to the cached body.
    """
    if not repo_github:
        return None
    try:
        from coord import github_ops  # noqa: PLC0415

        data = github_ops.get_issue(repo_github, int(issue_number))
    except Exception:  # noqa: BLE001 — see docstring
        return None
    if not data:
        return None
    return str(data.get("body") or "")


def _mirror_issue_body(repo_name: str, issue_number: int, body: str) -> None:
    """Write a freshly live-fetched body back into the local cache (#2601).

    Best-effort, mirroring `_edit_issue_content_local`'s own cache write: the
    live fetch above is authoritative, this only makes the freshness outlive
    the one predict call it was fetched for — a later `add` for a DIFFERENT
    issue that compares declaration-to-declaration against this one, or
    `overlap-report`, should see the same answer without a second round-trip.
    """
    try:
        from coord import sql  # noqa: PLC0415
        from coord.db import get_connection  # noqa: PLC0415

        conn = get_connection()
        sql.execute(
            conn,
            "UPDATE issues SET body = ?, synced_at = ? "
            "WHERE repo_name = ? AND number = ?",
            (body, time.time(), repo_name, int(issue_number)),
        )
        conn.commit()
    except Exception:  # noqa: BLE001 — the cache write is advisory
        pass


def _issue_body_synced_at(repo_name: str, issue_number: int) -> float | None:
    """Raw ``issues.synced_at`` for *repo_name*#*issue_number*, or ``None``.

    #2603: shared by `_cached_body_age_note` below (the CANDIDATE's own
    staleness note, on a live-refresh failure) and by `_predict_overlap`'s
    ``synced_at_fetcher`` passthrough to
    :func:`coord.overlap_predict.declared_footprints` (every OTHER `declared`
    footprint's cache age — those are never live-refreshed, so this is the
    only freshness signal available for them; see the module docstring for
    why re-reading them all live is out of scope).
    """
    try:
        from coord import sql  # noqa: PLC0415
        from coord.db import get_connection  # noqa: PLC0415

        row = sql.execute(
            get_connection(),
            "SELECT synced_at FROM issues WHERE repo_name = ? AND number = ?",
            (repo_name, int(issue_number)),
        ).fetchone()
    except Exception:  # noqa: BLE001 — an unreadable age is just unknown
        return None
    if row is None or not row["synced_at"]:
        return None
    return float(row["synced_at"])


def _cached_body_age_note(repo_name: str, issue_number: int) -> str:
    """#2601 point 1's fallback: when a live re-read wasn't possible, say how
    old the cached body actually is, so a stale prediction is at least
    visible instead of silently trusted.
    """
    synced_at = _issue_body_synced_at(repo_name, issue_number)
    if not synced_at:
        return (
            "note: predicted from a cached issue body of unknown age "
            "(live refresh failed) — the declaration may be stale"
        )
    age = _age_str(max(0.0, time.time() - synced_at))
    return (
        f"note: predicted from a cached issue body synced {age} ago "
        "(live refresh failed) — the declaration may be stale"
    )


def _declared_overlap_age_notes(prediction: Prediction, applied: list[str]) -> list[str]:
    """#2603: how old each APPLIED ``[declared]`` overlap's OTHER side is.

    `Overlap.describe()` cannot render this itself — it is a pure module
    with no wall clock (see its docstring) — so this is the CLI-layer half:
    for every ``declared`` overlap whose cache age we know (``synced_at`` was
    set by `_predict_overlap`'s ``synced_at_fetcher``), say how old that read
    was. Silent when unknown, same posture as the rest of this feature: a
    freshness signal we don't have is not manufactured, only shown when real.

    *applied* restricts this to the overlaps that actually landed in the
    entry's ``after=`` (i.e. ``auto_after``) — review of #2603's first
    iteration flagged that walking every predicted overlap regardless would
    surface a cache-age note describing an edge a cycle guard or
    ``--reject-after`` had just dropped, which the operator never sees
    applied and has no other cue was excluded.
    """
    notes: list[str] = []
    now = time.time()
    for overlap in prediction.overlaps:
        if overlap.key not in applied:
            continue
        if overlap.source != SOURCE_DECLARED or not overlap.synced_at:
            continue
        age = _age_str(max(0.0, now - overlap.synced_at))
        notes.append(
            f"note: {overlap.key}'s declared list was read from a cache "
            f"synced {age} ago"
        )
    return notes


def _candidate_body(
    repo_name: str, issue_number: int, repo_github: str,
) -> tuple[str, str]:
    """This entry's OWN body — refreshed live when staleness could matter (#2601).

    The natural correction to a bad prediction is editing the issue's ``##
    Files`` block and re-adding. That did nothing (#2601) because the
    predictor always read `_issue_body`'s cache, which a direct
    ``gh issue edit`` never invalidates.

    So the candidate gets one extra check the rest of the module does not:
    if its cached body already parses to a declaration, re-read it live and
    mirror the answer back into the cache. A body with NO cached declaration
    skips the live round-trip entirely — there is nothing to have gone
    stale, and a declaration ADDED since the last sync just falls back to
    today's "no prediction" (rule 3), exactly as an unreadable body would.

    Returns ``(body, staleness_note)``: *body* is what prediction runs
    against; *staleness_note* is non-empty only when a live re-read was
    warranted but failed.
    """
    cached = _issue_body(repo_name, issue_number)
    if not parse_declared_files(cached):
        return cached, ""
    fresh = _live_issue_body(repo_github, issue_number)
    if fresh is None:
        return cached, _cached_body_age_note(repo_name, issue_number)
    if fresh != cached:
        _mirror_issue_body(repo_name, issue_number, fresh)
    return fresh, ""


def _cached_facts_may_be_stale_merged_or_closed(repo: str, issue: int) -> bool:
    """True when the board's CURRENT cache already thinks *repo*#*issue* is
    done (#4365) — a merged work-like row, or a cached ``issues`` row
    reading ``closed`` — for this exact key.

    This is the gate `_force_live_issue_sync` checks before spending a live
    `gh issue view` round trip: an issue that has never merged or closed has
    nothing #4365's stale-reopen gap can bite (there is no stale `merged`/
    `closed` witness to correct), so skipping the live read for it keeps
    the ordinary `add` path exactly as cheap as it was before this existed.

    Fail-CLOSED (``False``) on an unreachable board — same read, same
    fallback :func:`_latest_work_assignment` already uses elsewhere in this
    module: a board this function cannot see has nothing it can confirm is
    stale either, so the live read is skipped, not forced.
    """
    try:
        from coord.drive_state import BoardFetcher  # noqa: PLC0415

        payload = BoardFetcher().fetch()
    except Exception:  # noqa: BLE001 — see docstring
        return False
    for row in payload.get("assignments") or []:
        if (
            row.get("repo_name") == repo
            and row.get("issue_number") == issue
            and (row.get("type") or "") in WORK_LIKE
            and row.get("status") == "merged"
        ):
            return True
    for row in payload.get("issues") or []:
        if row.get("repo_name") == repo and row.get("number") == issue and (
            str(row.get("state") or "").lower() == "closed"
        ):
            return True
    return False


def _force_live_issue_sync(cfg: Config | None, repo: str, issue: int) -> dict | None:
    """Live-refresh *repo*#*issue*'s own row in the ``issues`` cache (#4365),
    returning the raw `github_ops.get_issue` payload this call fetched (or
    ``None`` on any failure, or when nothing was fetched).

    `drive_queue_add` is the one place an operator can state "trust this
    issue's facts again, right now" — a `remove` + `add` requeue is the
    documented remedy after a reopen, but neither write touches the
    `issues` cache row `coord.drive_queue.IssueFacts.landed`/`.reopened`
    read off; that only refreshes on `coord.serve_app`'s own periodic
    issues-sync tick. A requeue landing between ticks reads whatever that
    tick last cached — confirmed live (coord-tui#134) as a `merged` row
    surviving a reopen for ~50 minutes, re-latching the freshly re-queued
    entry straight to `done`.

    Mirrors the same `state.upsert_issue` write path the TUI's own single-
    issue refresh uses (#2895) — one function answers "what does the cache
    say about this issue", never a second, divergent writer. Best-effort
    and fail-OPEN at every step, same posture as `_live_issue_body`/
    `_existing_pr_match` elsewhere in this module: an unresolvable repo, an
    offline `gh`, or a write failure just leaves the existing (possibly
    stale) cache row in place — never blocks the `add` itself.

    The returned payload (#4513) is what `drive_queue_add`'s own closed-
    issue refusal reads its verdict off, rather than spending a SECOND live
    `get_issue` round trip for the identical question right after this one
    — keeping that refusal exactly as cheap as this sync already is: gated
    on :func:`_cached_facts_may_be_stale_merged_or_closed`, never forced
    for an issue that has never merged or closed before.
    """
    repo_cfg = cfg.repo(repo) if cfg is not None else None
    repo_github = str(getattr(repo_cfg, "github", "") or "") if repo_cfg is not None else ""
    if not repo_github:
        return None
    try:
        from coord import github_ops  # noqa: PLC0415

        data = github_ops.get_issue(repo_github, int(issue))
    except Exception:  # noqa: BLE001 — see docstring
        return None
    if not data:
        return None
    try:
        from coord import state  # noqa: PLC0415

        # `state._upsert_issue_local` reads milestone as the FLAT
        # `milestone_number`/`milestone_title` fields (what the TUI
        # sends) — unlike `github_ops.get_open_issues`'s nested
        # `{"milestone": {...}}` shape, `get_issue`'s own `milestone`
        # field must be flattened here, or this write would silently
        # clobber an existing cached milestone to ``None``.
        milestone = data.get("milestone") or {}
        state.upsert_issue(
            repo,
            {
                "number": int(issue),
                "title": data.get("title", ""),
                "body": data.get("body", ""),
                "state": data.get("state", "") or "open",
                "labels": data.get("labels") or [],
                "milestone_number": milestone.get("number"),
                "milestone_title": milestone.get("title"),
                "stateReason": data.get("stateReason"),
            },
        )
    except Exception:  # noqa: BLE001 — the cache mirror is advisory
        pass
    return data


def _repo_coordinates(config_path: Path, repo: str) -> tuple[str, str] | None:
    """``(github slug, default branch)`` for *repo*, or ``None``."""
    try:
        from coord.commands._common import _load_config  # noqa: PLC0415

        repo_cfg = _load_config(config_path).repo(repo)
    except (Exception, SystemExit):  # noqa: BLE001 — a config that won't load
        # means no prediction. `SystemExit` is listed for the same reason as in
        # `validate_config_repo` (#2839 review): `_load_config` reports a
        # `ConfigError` as `click.echo` + `sys.exit(2)`, a `BaseException`, so
        # `except Exception` alone would abort `drive-queue add` here instead
        # of degrading to "no overlap prediction" as documented.
        return None
    if repo_cfg is None:
        return None
    return str(repo_cfg.github or ""), str(getattr(repo_cfg, "default_branch", "") or "main")


def _repo_surface_paths(config_path: Path, repo: str) -> tuple[str, ...]:
    """Flattened ``Repo.integration_surfaces`` (#4151) paths for *repo*.

    Same fail-open posture as `_repo_coordinates`: an unresolvable repo or
    a config that won't load yields no surfaces rather than raising —
    `predict_overlap`'s `surface_paths=()` default already degrades to
    the pre-#4154 behaviour, so a config problem here must not also break
    the overlap prediction it would otherwise still be able to make.
    """
    try:
        from coord.commands._common import _load_config  # noqa: PLC0415

        repo_cfg = _load_config(config_path).repo(repo)
    except (Exception, SystemExit):  # noqa: BLE001 — see `_repo_coordinates`
        return ()
    surfaces = list(getattr(repo_cfg, "integration_surfaces", None) or [])
    paths: list[str] = []
    for surface in surfaces:
        paths.extend(str(p) for p in (getattr(surface, "paths", None) or ()))
    return tuple(paths)


def _candidate_body_only(config_path: Path, repo: str, issue: int) -> str:
    """This candidate issue's own body, for a caller that needs its declared
    files text but not #2247's overlap prediction (#4008).

    `drive_queue_add` skips `_predict_overlap` entirely under
    `--no-predict-overlap`, but that flag's own help text promises only to
    skip the predicted file-overlap ORDERING — the coordinator-owned-doc
    enqueue warning is unrelated and must still see the candidate's body.
    Fail-open to ``""`` exactly like `_predict_overlap`'s own fallback for
    the same inputs (unresolvable repo, or no live read available).
    """
    coordinates = _repo_coordinates(config_path, repo)
    if coordinates is None:
        return ""
    repo_github, _base_branch = coordinates
    body, _staleness_note = _candidate_body(repo, issue, repo_github)
    return body


def _existing_pr_match(
    config_path: Path, repo: str, issue: int,
) -> "ExistingPrMatch | None":
    """#2377: resolve *repo*#*issue*'s conventional-branch PR, if any, to a
    go/no-go CI verdict — the one place that owns the `gh pr list` + checks
    read `coord.drive_queue.ExistingPrMatch` stays pure of.

    Fail-open at every layer (unreadable config, no GitHub slug, `gh`
    error, unreadable checks) — the same posture #2247's overlap prediction
    takes: a false "nothing found" costs an operator a wasted relaunch, but
    a false block on a healthy queue would be strictly worse (it IS the
    queue). `coord.github_ops.find_open_pr_for_branch_patterns` and
    `coord.ci_github.GitHubCi.list_checks_for_pr` already fail open on a
    transient `gh` error on their own; this only adds the same posture
    around the config/slug lookup wrapping them.

    `all_green` here is a narrower "safe to merge instead of relaunching"
    answer than `coord.merge_queue.plan()`'s own `PLAN_READY` verdict — it
    reads raw `failed_checks`/`in_flight_checks` only and does not account
    for `merge_queue._ci_checks_are_stale` (a green check that silently
    outlived a base move). The issue's own design accepted either condition
    ("all green OR `coord merge --plan` reads READY"), and `coord merge
    --only` re-runs its own full gate check before actually merging either
    way, so the worst case from the gap is a confusing round trip
    (recommended here, still BLOCKED there), never an incorrect merge.
    Wiring the fuller verdict in would need this call site to assemble
    `plan()`'s board/GhOps/smoke-verdict inputs for a single PR lookup — a
    bigger, riskier change than this fix-round's scope; left as a known gap
    rather than attempted half-wired.

    `missing_gates` (#3539), unlike `all_green`, DOES reuse the real gate
    decision — `coord.gates.build_gate_report`, the exact function `coord
    gates` prints and that wraps `coord.merge_queue`'s own
    `requires_review`/`scan_approved_reviews`/`requires_smoke`/
    `evaluate_smoke_verdict` — rather than a second guess, closing the
    quadraui#1109 gap: a PR can be all-green on CI while `coord gates`
    still reports `review`/`test` BLOCKED, and the #2377 guard's old
    "merge it" advice for an all-green PR was then impossible (`coord merge
    --only` itself refused with `enqueue blocked by review gate`). Only
    computed when `all_green` — a red PR's gate state is moot, the caller
    refuses on CI alone either way. Fails open toward "missing" (NEVER
    toward "satisfied"): an unreadable board/config, or a PR whose work
    chain `build_gate_report` can't resolve a decision for, reports every
    gate as still missing rather than claiming a merge is ready when a live
    `coord merge --only` might still refuse it (#2096: unconfirmed success
    is a defect).
    """
    coordinates = _repo_coordinates(config_path, repo)
    if coordinates is None:
        return None
    repo_github, _base_branch = coordinates
    if not repo_github:
        return None
    try:
        from coord import github_ops  # noqa: PLC0415

        pr = github_ops.find_open_pr_for_branch_patterns(
            repo_github, conventional_branch_patterns(issue)
        )
    except Exception:  # noqa: BLE001 — fail-open, see docstring
        pr = None
    if not pr:
        return None
    number = pr.get("number")
    if not isinstance(number, int):
        return None
    ci = None
    try:
        from coord.ci_github import GitHubCi  # noqa: PLC0415
        from coord.ci_store import failed_checks, in_flight_checks  # noqa: PLC0415

        ci = GitHubCi()
        checks = ci.list_checks_for_pr(repo_github, number)
    except Exception:  # noqa: BLE001 — fail-open: an unreadable check list
        # is not evidence of green OR red — treat it the same as "no checks
        # reported", which `all_green` below already reads as not-green
        # unless `expects_checks` can confirm this repo has no CI at all.
        checks = []
    if checks:
        all_green = not failed_checks(checks) and not in_flight_checks(checks)
    else:
        # #4479: an empty check list is ambiguous between "this repo has no
        # CI wired at all" (safe — nothing to block a relaunch on) and "CI
        # is expected here but never reported" (NOT green). Delegate to the
        # same `_ci_expects_checks` `coord.merge_queue` uses (#2096: one
        # question, one answer) rather than re-deriving its fail-closed
        # wrapper here.
        from coord.merge_queue import _ci_expects_checks  # noqa: PLC0415

        all_green = ci is not None and not _ci_expects_checks(ci, repo_github, number)
    missing_gates = _missing_required_gates(config_path, repo, issue) if all_green else ()
    return ExistingPrMatch(
        number=number,
        branch=str(pr.get("headRefName") or ""),
        url=str(pr.get("url") or ""),
        all_green=all_green,
        missing_gates=missing_gates,
    )


def _merged_pr_match(config_path: Path, repo: str, issue: int) -> "MergedPrMatch | None":
    """#4513: the first already-MERGED PR found on one of *issue*'s own
    ``issue-{N}-*`` remote branches, or ``None`` — the one place that owns
    the `gh pr list`/`matching-refs` read `coord.drive_queue.
    MergedPrMatch` stays pure of, mirroring :func:`_existing_pr_match`'s
    own split exactly.

    `coord.claim.list_matching_remote_branches` (not
    `github_ops.find_open_pr_for_branch_patterns`, which only ever finds
    an OPEN PR and so can never see one that already merged) is the real
    branch list; each candidate's own PR history is then read via
    `github_ops.find_latest_pr_for_branch`, which lists every state —
    OPEN, CLOSED, and MERGED — unlike `find_pr_for_branch`'s open-only
    read.

    Fail-open at every layer, same posture as `_existing_pr_match`: an
    unresolvable repo, no GitHub slug, or any `gh` error reads as "no
    merged PR found" — a false negative only costs a stray queue row a
    human notices and removes by hand; a false positive would refuse a
    legitimate `add`.
    """
    coordinates = _repo_coordinates(config_path, repo)
    if coordinates is None:
        return None
    repo_github, _base_branch = coordinates
    if not repo_github:
        return None
    try:
        from coord import claim, github_ops  # noqa: PLC0415

        branches = claim.list_matching_remote_branches(repo_github, issue)
    except Exception:  # noqa: BLE001 — fail-open, see docstring
        return None
    for branch in branches:
        try:
            pr = github_ops.find_latest_pr_for_branch(repo_github, branch)
        except Exception:  # noqa: BLE001 — fail-open, see docstring
            continue
        if not pr or str(pr.get("state") or "").upper() != "MERGED":
            continue
        number = pr.get("number")
        if not isinstance(number, int):
            continue
        return MergedPrMatch(
            number=number, branch=branch, url=str(pr.get("url") or ""),
        )
    return None


def _missing_required_gates(config_path: Path, repo: str, issue: int) -> tuple[str, ...]:
    """#3539: which of ``("review", "test")`` are still required-but-not-ok
    for *repo*#*issue*, per `coord.gates.build_gate_report` — the SAME
    review/test decision `coord gates` prints and `coord merge` itself
    gates on (#2096: one question, one answer; never a second, driftable
    guess at "is this PR actually ready").

    Fails open toward "missing", never toward "satisfied": any read failure
    (unreadable config, no board, an exception inside `build_gate_report`
    itself) or a report with no resolved decisions at all (no work-like
    assignment `build_gate_report` could select a winner from) reports
    BOTH gates missing. A false "missing" here costs one operator-visible
    resume note on an add that may turn out to be a no-op once the real
    gates are read live again a moment later; a false "satisfied" would
    reproduce the exact #3539 incident — advising ``coord merge --only``
    over a PR a live merge attempt still refuses.

    The board comes from ``coord.board_service.read_board()``, NOT
    ``coord.state.build_board()`` (#615/#906): `coord drive-queue add` has
    no whole-command daemon reroute, so a thin client reading the local DB
    here would see an empty board, resolve no decisions, and fail open to
    "both gates missing" on every add — technically safe, uselessly noisy.
    `read_board()` is the one place the local-vs-daemon decision is made
    (GET /board on a thin client, the local DB otherwise), which is also
    why no entry is needed in `tests/test_thin_client_board_audit.py`'s
    ``COMMANDS_ALLOWLIST``: there is no direct local-board call site to
    allowlist.
    """
    try:
        from coord import github_ops  # noqa: PLC0415
        from coord.board_service import read_board  # noqa: PLC0415
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.gates import build_gate_report  # noqa: PLC0415

        cfg = _load_config(config_path)
        board = read_board()
        report = build_gate_report(board, cfg, repo, issue, gh_ops=github_ops)
    except (Exception, SystemExit):  # noqa: BLE001 — fail-open to "missing"
        return ("review", "test")
    by_gate = {d.gate: d for d in report.decisions}
    missing = []
    for gate in ("review", "test"):
        decision = by_gate.get(gate)
        if decision is None or (decision.required and not decision.ok):
            missing.append(gate)
    return tuple(missing)


def _coordinator_doc_declared_warning(
    cfg: Config | None, repo: str, candidate_body: str,
) -> str:
    """Warn when THIS candidate's own ``## Files`` names a coordinator-owned
    doc (#4008).

    Reuses :func:`coord.models.coordinator_doc_overlap` — the exact
    predicate `coord.review`'s mandatory COORDINATOR-OWNED DOC EDITED gate
    applies to a real diff — against the paths `## Files` declares, so this
    enqueue-time warning can never disagree with what review would actually
    reject later. An issue whose `## Files` names such a path is guaranteed
    to merge `ISSUE_RESOLUTION: partial` after a wasted request-changes/fix
    round if nothing catches it earlier.

    Fail-open like every other `## Files` check in this module (#2247's
    "order/advise, never refuse" posture): an unloadable config or no
    declared files at all yield ``""``. A repo `coordinator.yml` has never
    heard of does NOT fail open here — `coordinator_owned_docs(None)`
    deliberately still returns the fleet-wide `("CLAUDE.md",)` default
    (its own #1388-style fail-open docstring), and the review gate this
    warning mirrors applies that same default regardless of whether the
    repo resolves. Returning early on an unresolved repo would leave this
    enqueue-time warning silent in exactly the case where the gate would
    still reject — pass `repo_cfg` through as `None` instead, since
    `coordinator_owned_docs` already tolerates that.
    """
    if cfg is None:
        return ""
    repo_cfg = cfg.repo(repo)
    declared = parse_declared_files(candidate_body)
    if not declared:
        return ""
    touched = coordinator_doc_overlap(declared, coordinator_owned_docs(repo_cfg))
    if not touched:
        return ""
    docs = ", ".join(f"`{p}`" for p in touched)
    return (
        f"warning: ## Files declares coordinator-owned doc(s) {docs} — only "
        "the coordinator writes docs (#2966). The Work briefing strips it "
        "into do-not-touch; a worker diff that edits it anyway still trips "
        "review's mandatory COORDINATOR-OWNED DOC EDITED gate (#4008)."
    )


def _record_coordinator_doc_declared(repo: str, issue: int, note: str) -> None:
    """Record the stripped coordinator-doc slice at enqueue time (#4008) —
    best-effort, audit-log only.

    Unlike `_record_overlap_prediction`'s two-sink posture, this has exactly
    one sink: the queue row's `last_reason` is tick-owned and gets
    overwritten on the entry's first attempt (and, within this same `add`
    call, by `_record_overlap_prediction` itself), so writing it here would
    just be clobbered — there is nowhere durable on the row to put it. This
    is observability only (`coord drive-queue overlap-report`-style
    after-the-fact scoring of the enqueue-time signal against what review
    actually rejected); #3945's board-doctor follow-through
    (`coord/board_doctor_followthrough.py`) does not read the audit log and
    gets no benefit from this call.
    """
    try:
        from coord.audit import record_audit  # noqa: PLC0415

        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type="coordinator_doc_declared",
            actor="drive-queue",
            summary=note,
            repo=repo,
            issue=issue,
        )
    except Exception:  # noqa: BLE001 — recording must never fail the enqueue
        pass


def _predict_overlap(
    config_path: Path, repo: str, issue: int, existing_entries: list[QueueEntry],
) -> tuple[Prediction, str, str, str]:
    """Compare this issue's declared files against work already in flight.

    Same-repo only: two repos' paths cannot collide, and comparing them would
    manufacture overlaps out of a shared filename. In-flight branches are
    checked first (ground truth); a queued entry with no branch yet is
    compared declaration-to-declaration, and only when it has one.

    Passes the repo's declared ``integration_surfaces`` (#4151) paths
    through to `predict_overlap` as `surface_paths` (#4154, via
    `_repo_surface_paths`), so an overlap confined entirely to a
    mechanically-derived file (a ratchet-test fixture, a generated
    baseline) never chains a `--after` edge on its own — milestone.py
    reuses this same function, so that caller is covered too.

    #4304: also classifies every directory token (candidate's own, plus
    every still-queued, not-yet-dispatched entry's) via
    `overlap_predict.fragment_directories` — one `gh` listing per distinct
    token, only when at least one is declared — and passes the result
    through as `fragment_directories`, so a bare `changelog.d/`
    declaration no longer chains against another issue's own, different,
    per-issue fragment file. An in-flight BRANCH footprint doesn't need
    this classification at all — its own real diff already says which of
    its files were newly ADDED (`inflight_footprints`'s
    `added_files_fetcher`), a stronger, ground-truth signal `predict_overlap`
    applies on its own.

    Returns ``(prediction, staleness_note, malformed_warning, candidate_body)``
    — see `_candidate_body` for when the staleness note is non-empty, and
    :func:`coord.overlap_predict.malformed_files_warning` (#3258) for the
    third: a `## Files` heading was present on THIS candidate but parsed to
    zero paths, so the declaration silently carried no ordering signal.
    Computed here (not just where `candidate` ends up empty below) because
    that IS the path a malformed declaration takes — rule 3 treats "no
    heading" and "an unparsed heading" identically for ordering purposes, but
    the operator reading `add`'s output must not. *candidate_body* is
    returned too (#4008) so a caller that needs this candidate's declared
    files for a DIFFERENT check (the coordinator-owned-doc warning) doesn't
    have to re-fetch — `_candidate_body`'s own live re-read is not free.

    Every OTHER body this consults (an in-flight branch's own declaration, an
    unrelated queued entry's) still comes from the plain cache: re-reading
    fifteen bodies live on every `add` is exactly the cost the module's
    docstring rejects, and #2601's own report is about correcting THIS
    entry's declaration, not anyone else's.
    """
    coordinates = _repo_coordinates(config_path, repo)
    if coordinates is None:
        return Prediction(), "", "", ""
    repo_github, base_branch = coordinates

    candidate_body, staleness_note = _candidate_body(repo, issue, repo_github)
    malformed_warning = malformed_files_warning(candidate_body)

    def body_fetcher(repo_name: str, number: int) -> str:
        if repo_name == repo and number == issue:
            return candidate_body
        return _issue_body(repo_name, number)

    candidate = collect_candidate_files(repo, issue, body_fetcher)
    if not candidate:
        # Rule 3: no prediction is a valid answer. Nothing is fetched, nothing
        # is compared, and the add is byte-identical to the pre-#2247 one —
        # except for `malformed_warning`, which fires precisely in this
        # branch when the empty candidate was a parse failure, not silence.
        return Prediction(), staleness_note, malformed_warning, candidate_body

    key = entry_key(repo, issue)
    footprints = inflight_footprints(
        repo, repo_github, base_branch, exclude_issue_number=issue,
    )
    covered = {key, *(f.key for f in footprints)}
    queued = [
        (e.repo, e.issue)
        for e in existing_entries
        if e.repo == repo
        and e.key not in covered
        and e.state not in TERMINAL_QUEUE_STATES
    ]
    footprints.extend(
        declared_footprints(
            queued,
            body_fetcher,
            exclude_keys=covered,
            synced_at_fetcher=_issue_body_synced_at,
        )
    )
    surface_paths = _repo_surface_paths(config_path, repo)
    # #4304: only a DECLARED footprint's directory tokens need classifying
    # — a BRANCH one's own `added`-file signal (from `inflight_footprints`)
    # already handles the ground-truth case, see `_path_match`. Candidate's
    # own directory tokens are included too: it is the author's bare
    # `changelog.d/` declaration that triggers the match in the first
    # place (quadraui#3224's real shape).
    directory_tokens = {p for p in candidate if p.endswith("/")}
    for fp in footprints:
        if fp.source == SOURCE_DECLARED:
            directory_tokens.update(p for p in fp.files if p.endswith("/"))
    frag_dirs = (
        fragment_directories(directory_tokens, repo_github, base_branch)
        if directory_tokens else frozenset()
    )
    return (
        predict_overlap(
            candidate, footprints, exclude_keys={key}, surface_paths=surface_paths,
            fragment_directories=frag_dirs,
        ),
        staleness_note,
        malformed_warning,
        candidate_body,
    )


def _applicable_auto_after(
    existing_entries: list[QueueEntry],
    repo: str,
    issue: int,
    after: list[str],
    prediction: Prediction,
    *,
    candidate_keys: Sequence[str] | None = None,
) -> list[str]:
    """The predicted pre-reqs that are actually safe to add.

    An INFERRED edge must never be able to fail an add the operator's own
    flags would have allowed, so each one is validated on its own and simply
    dropped if it would self-edge or close a cycle — the opposite posture to
    `validate_enqueue`'s treatment of an operator-declared `--after`, which is
    a typo worth reporting.

    #3395: *candidate_keys* narrows which of `prediction.after_keys` this
    call even considers — `None` (the default, unused by `drive_queue_add`'s
    own call today but kept for a caller that wants pre-#3395 behaviour, or
    a future direct test) keeps the pre-#3395 behaviour of trying all of
    them. `drive_queue_add` passes the FORWARD subset only:
    `_partition_overlap_after` has already routed the REVERSED ones (a
    newcomer positioned ahead of an overlapping, not-yet-dispatched entry) to
    `_apply_reversed_overlap_after` instead, and chaining this entry after
    them TOO would apply rule 2's edge twice, in both directions.
    """
    keys = prediction.after_keys if candidate_keys is None else tuple(candidate_keys)
    applied: list[str] = []
    for candidate_key in keys:
        if candidate_key in after or candidate_key in applied:
            continue
        try:
            validate_enqueue(
                existing_entries, repo, issue, [*after, *applied, candidate_key]
            )
        except QueueError:
            continue
        applied.append(candidate_key)
    return applied


def _resolve_effective_new_position(
    position: int | None, previous: QueueEntry | None,
) -> int | None:
    """#3395: the position this `add` actually leaves the entry at, for
    :func:`coord.overlap_predict.overlap_would_run_before` to compare against.

    An explicit ``--position`` wins outright. Otherwise, re-adding an
    already-queued entry keeps its CURRENT position — `enqueue_drive_queue`
    never moves a row unless `position` is given — so that position is what
    the entry will actually run at. A brand-new entry with no `--position`
    appends at the tail (``None``, `overlap_would_run_before`'s own "never
    ahead of anything" case) — there is no meaningful position yet.
    """
    if position is not None:
        return position
    if previous is not None:
        return previous.position
    return None


def _partition_overlap_after(
    existing_entries: list[QueueEntry],
    effective_position: int | None,
    prediction: Prediction,
    *,
    previous_position: int | None = None,
) -> tuple[list[str], list[tuple[QueueEntry, Overlap]]]:
    """#3395 rule 2: split predicted overlaps by which direction the
    ``--after`` edge belongs in.

    FORWARD (returned as plain keys, same shape `_applicable_auto_after`
    always took) is correct whenever the other side either is already
    running (`[branch]` — it started before this `add` regardless of queue
    position) or is queued but will still dispatch no earlier than this
    newcomer. REVERSE (returned paired with the other side's own
    `QueueEntry`, since applying it means writing to THAT row, not this one)
    is the case the issue is about: a `[declared]` overlap against an entry
    that is still queued but is about to be pushed BEHIND this newcomer in
    dispatch order. Chaining the newcomer after it there would force the
    newcomer to run last despite the operator's own `--position`, while the
    incumbent — now scheduled first — would carry no edge stopping it from
    colliding with the newcomer's fresher files.

    An overlap naming a key with no matching `QueueEntry` (the declared
    footprint disappeared between prediction and this call — a `remove` race,
    vanishingly rare) falls back to FORWARD: the safe, pre-#3395 default.

    ``previous_position`` is the target's OWN position before this call —
    `None` for a brand-new entry, the row's current position when this
    `add` is REPOSITIONING an already-queued entry. Passed straight through
    to `overlap_would_run_before`, which needs it to account for
    `_move_drive_queue_entry_local`'s remove-then-reinsert shift: without
    it, the direction decision compares `other`'s stale pre-removal
    position and can pick the REVERSE edge when FORWARD is actually correct
    (or vice versa) — see that function's docstring for the full case
    analysis.
    """
    entries_by_key = {e.key: e for e in existing_entries}
    forward: list[str] = []
    reverse: list[tuple[QueueEntry, Overlap]] = []
    for overlap in prediction.overlaps:
        other = entries_by_key.get(overlap.key)
        if (
            overlap.source == SOURCE_DECLARED
            and other is not None
            and overlap_would_run_before(
                effective_position,
                other.position,
                previous_position=previous_position,
            )
        ):
            reverse.append((other, overlap))
        else:
            forward.append(overlap.key)
    return forward, reverse


def _apply_reversed_overlap_after(
    existing_entries: list[QueueEntry],
    new_key: str,
    new_key_after: Sequence[str],
    reverse_candidates: list[tuple[QueueEntry, Overlap]],
) -> list[tuple[QueueEntry, Overlap]]:
    """#3395: apply the REVERSED edges `_partition_overlap_after` identified
    — chain each incumbent entry ``--after`` the newcomer, since the
    newcomer is the one that will actually dispatch first.

    Same fail-safe posture as `_applicable_auto_after`: a would-be cycle is
    silently dropped rather than failing this `add` (an INFERRED edge must
    never be able to refuse an operator's own `--position`), and an edge that
    already exists on the incumbent is left alone (no redundant write).
    Every OTHER operator-declared field on the incumbent's row (`machine`,
    the hold gate, `max_fix_rounds`, ...) is carried through unchanged —
    `enqueue_drive_queue` fully replaces those columns on every call, so
    omitting one here would silently clear it off a row this `add` was never
    asked to touch.

    ``new_key_after`` is the newcomer's OWN final ``--after`` list from this
    same `add` (operator-declared plus rule 1's forward auto-chains). The
    cycle check below builds its own edge graph rather than reusing
    `validate_enqueue` directly, because `existing_entries` is the pre-write
    snapshot: it never contains the newcomer's row (a brand-new entry) and,
    on a reposition, contains only its STALE pre-`add` edges — so a
    `validate_enqueue` call scoped to just the incumbent's candidate edge
    cannot see the newcomer's own outgoing edges and would miss a two-node
    cycle this single `add` invocation introduces (rule 1 chains the
    newcomer after an overlapping incumbent, rule 2 separately wants that
    same incumbent chained after the newcomer). Including `new_key_after` as
    the newcomer's node in the graph here closes that gap; the tick's own
    full-graph `find_cycle` would otherwise be the only thing to catch it,
    after the fact.
    """
    from coord.state import enqueue_drive_queue  # noqa: PLC0415

    applied: list[tuple[QueueEntry, Overlap]] = []
    base_edges: dict[str, list[str]] = {
        e.key: list(e.after) for e in existing_entries if e.key != new_key
    }
    base_edges[new_key] = [str(a) for a in new_key_after]
    for entry, overlap in reverse_candidates:
        if new_key in entry.after:
            applied.append((entry, overlap))
            continue
        new_after = [*entry.after, new_key]
        trial_edges = dict(base_edges)
        trial_edges[entry.key] = new_after
        if find_cycle(trial_edges) is not None:
            continue
        enqueue_drive_queue(
            entry.repo,
            entry.issue,
            machine=entry.machine or None,
            after=new_after,
            position=None,
            hold_after=entry.hold_after,
            hold_reason=entry.hold_reason,
            resume_when=entry.resume_when,
            hold_scope=entry.hold_scope,
            max_fix_rounds=entry.max_fix_rounds,
            no_acceptance=entry.no_acceptance,
            plan_destructive=entry.plan_destructive,
        )
        applied.append((entry, overlap))
        _record_reverse_overlap_prediction(entry.repo, entry.issue, new_key, overlap)
    return applied


def _reverse_overlap_reason(new_key: str, overlap: Overlap) -> str:
    """#3395: the one sentence shared by `add`'s stdout, the audit summary,
    and the INCUMBENT's own `last_reason` for a REVERSED edge — so all three
    surfaces agree on why a row this `add` never named got a new `after=`.
    """
    return (
        "predicted file overlap (#2247) — ordered "
        + overlap.describe_reversed(new_key)
        + " (#3395: this add was positioned ahead of an existing queued entry)"
    )


def _record_reverse_overlap_prediction(
    repo: str, issue: int, new_key: str, overlap: Overlap,
) -> None:
    """#3395: the audit + `last_reason` twin of `_record_overlap_prediction`
    for a REVERSED edge — recorded against *repo*/*issue*, the INCUMBENT
    entry that actually got the new `after=` write, not the entry `add` was
    called for. Mirrors `_record_overlap_prediction`'s two sinks (a durable
    audit row, plus the `last_reason` column an operator reading `coord
    drive-queue list` sees immediately) for the same reason: a `last_reason`
    the next tick attempt will overwrite is not durable, so the claim also
    needs a permanent home to be scored later.

    Kept as its own event rather than reusing `Prediction.audit_details()`
    verbatim: that payload's `after` list and `predicted_files` are framed
    from the CANDIDATE's point of view (`_predict_overlap` computed them
    that way), and reusing it here unedited would misrepresent whose files
    were actually being ordered against whose.
    """
    reason = _reverse_overlap_reason(new_key, overlap)
    details = {
        "predicted_files": list(overlap.files),
        "overlaps": [
            {
                "key": new_key,
                "source": overlap.source,
                "branch": overlap.branch,
                "head_sha": overlap.head_sha,
                "synced_at": overlap.synced_at,
                "liveness_checked": overlap.liveness_checked,
                "files": list(overlap.files),
            }
        ],
        "after": [new_key],
        # #3395: the one field with no forward-edge equivalent — lets a later
        # reader (a human, `overlap-report`) tell this row's `after=` was
        # rule 2's reversal, not an ordinary same-direction prediction.
        "reversed": True,
    }
    try:
        from coord.audit import record_audit  # noqa: PLC0415

        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_PREDICTED,
            actor="drive-queue",
            summary=reason,
            repo=repo,
            issue=issue,
            details=details,
        )
    except Exception:  # noqa: BLE001 — recording must never fail the enqueue
        pass
    try:
        from coord.state import update_drive_queue_entry  # noqa: PLC0415

        update_drive_queue_entry(repo, issue, last_reason=reason)
    except Exception:  # noqa: BLE001 — same
        pass


def _record_overlap_prediction(
    repo: str, issue: int, prediction: Prediction, applied: list[str],
) -> None:
    """Persist WHY this entry was ordered — on the row and in the audit log.

    Two sinks, deliberately. `last_reason` is what an operator reading `coord
    drive-queue list` sees immediately, but the tick owns that column and will
    overwrite it on the entry's first attempt. The audit row is the durable
    one, and it carries both sides' file lists so the claim can be scored
    later (`coord drive-queue overlap-report`) — without that, nobody can tell
    a working predictor from a lucky one.
    """
    details = prediction.audit_details()
    details["applied_after"] = list(applied)
    try:
        from coord.audit import record_audit  # noqa: PLC0415

        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_PREDICTED,
            actor="drive-queue",
            summary=prediction.reason,
            repo=repo,
            issue=issue,
            details=details,
        )
    except Exception:  # noqa: BLE001 — recording must never fail the enqueue
        pass
    try:
        from coord.state import update_drive_queue_entry  # noqa: PLC0415

        update_drive_queue_entry(repo, issue, last_reason=prediction.reason)
    except Exception:  # noqa: BLE001 — same
        pass


def _record_order_only_after(repo: str, issue: int, after: Sequence[str]) -> None:
    """#4263: persist that *after* — THIS add's own operator-declared
    `--after` edges, under `--order-only` — are ordering-only, not a real
    dependency. Same two-sink shape `_record_overlap_prediction` uses for
    a predicted edge: a durable `EVENT_ORDER_ONLY` audit row (what
    `coord.overlap_predict.order_only_after_targets` reads back — the
    provenance seam `coord.board_doctor.sweep_predicted_after_edges` uses
    to drop a stale one, exactly as it already does for a predicted edge),
    plus `last_reason` for an operator reading `coord drive-queue list`
    right now.

    Best-effort: a write failure here must never fail the enqueue that
    already happened.
    """
    from coord.overlap_predict import EVENT_ORDER_ONLY  # noqa: PLC0415

    reason = (
        "ordering-only (#4263), not a real dependency — --after "
        + ", ".join(after)
    )
    try:
        from coord.audit import record_audit  # noqa: PLC0415

        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_ORDER_ONLY,
            actor="drive-queue",
            summary=reason,
            repo=repo,
            issue=issue,
            details={"after": list(after)},
        )
    except Exception:  # noqa: BLE001 — recording must never fail the enqueue
        pass
    try:
        from coord.state import update_drive_queue_entry  # noqa: PLC0415

        update_drive_queue_entry(repo, issue, last_reason=reason)
    except Exception:  # noqa: BLE001 — same
        pass


def validate_hold_flags(
    hold_after: bool,
    hold_reason: str,
    resume_when: str,
    hold_scope: str = HOLD_SCOPE_ENTRY,
) -> None:
    """Refuse gate detail without a gate (#1757, extended by #2186).

    `--resume-when` / `--hold-reason` / a non-default `--scope` on an entry
    with no `--hold-after` would be stored and then never read — a silent
    no-op on the ONE flag whose whole job is to stop the queue (or narrow
    what it stops).  An operator who mistyped that has no signal at all that
    overnight sequencing will now blow straight through the deploy step, so
    this is a usage error, not a warning.
    """
    if hold_after:
        return
    offenders = [
        flag
        for flag, value in (
            ("--resume-when", resume_when),
            ("--hold-reason", hold_reason),
        )
        if value
    ]
    if hold_scope == HOLD_SCOPE_FLEET:
        offenders.append("--scope=fleet")
    if offenders:
        raise QueueError(
            f"{' and '.join(offenders)} require --hold-after "
            "(without it there is no gate to resume, explain, or scope)"
        )


def validate_config_repo(config_path: Path, repo: str) -> Config | None:
    """Refuse a repo coordinator.yml has never heard of.

    `coord drive <repo> <issue>` would fail at preflight anyway
    (``DriveStateError: repo ... is not in coordinator.yml``) — catching it at
    ``add`` time turns a mysterious tick-time block into an immediate typo
    report.  Fail-OPEN on a config that won't load at all: a thin client whose
    config cache is momentarily unreadable must still be able to queue work.

    Returns the loaded ``Config`` (``None`` when it could not be loaded, i.e.
    the fail-open path) so the caller does not have to load it a SECOND time
    — on a thin client each load is a `GET /config` round trip to the board
    daemon, and #2839's best-effort label write needs the same config only to
    resolve `repo`'s GitHub slug.

    ``SystemExit`` is caught alongside ``Exception`` deliberately (#2839
    review): ``_load_config`` reports a ``ConfigError`` as ``click.echo`` +
    ``sys.exit(2)``, which is a ``BaseException`` — so a bare ``except
    Exception`` here would NOT fail open at all, it would abort `add` with
    exit code 2, the exact opposite of this function's documented posture.
    """
    try:
        from coord.commands._common import _load_config  # noqa: PLC0415

        config = _load_config(config_path)
    except (Exception, SystemExit):  # noqa: BLE001 — see the fail-open note above
        return None
    if config.repo(repo) is None:
        known = ", ".join(sorted(r.name for r in config.repos)) or "(none)"
        raise QueueError(f"repo {repo!r} is not in coordinator.yml (known: {known})")
    return config


# ── list ─────────────────────────────────────────────────────────────────────

# `blocked`/`failed` are the two states #2183's re-diagnosis applies to: both
# are in `TERMINAL_QUEUE_STATES` (the tick will never look at this row's
# `after=` graph again), so both are exactly where a stale `after=` reading
# can survive indefinitely. `done` is also terminal but carries no live
# "why is this stuck" question — nothing to re-diagnose.
_DIAGNOSABLE_STATES = (STATE_BLOCKED, STATE_FAILED)

# How much of a (possibly multi-line, possibly paragraph-length) `last_reason`
# fits on the summary row itself, next to `attempts=`/`deferrals=`, without
# wrapping a normal terminal. The FULL text always still prints on the `last:`
# continuation line right below — this is only the on-row teaser.
_ROW_CAUSE_MAX_CHARS = 88

_BLOCKED_REMEDY = (
    "remedy: {state}'s `after=` graph above is never re-checked on its own "
    "— `coord drive-queue remove` + `add` only helps once the cause is "
    "actually fixed, not merely because a pre-req merged"
)

# #2362: a `blocked` row (never `failed` — the tick's `after=` resume sweep,
# `coord.drive_queue._reconcile_blocked_after`, is scoped to `blocked` only)
# whose OWN `last_reason` IS `_resolve_prereqs`'s "queued but blocked/failed
# — it will never satisfy" verdict is auto re-checked every tick, and
# resumes to `waiting` on its own the moment every named pre-req lands.
# `_BLOCKED_REMEDY` above is flatly wrong for exactly this row shape (it is
# in fact re-checked, on its own, without an operator) — this note replaces
# it there instead of merely appending, mirroring #2230's own concern: an
# operator told "never re-checked" for a row about to self-resume would
# either do a needless remove+add or race the automatic one.
_BLOCKED_AFTER_NOTE = (
    "remedy: {state}'s `after=` graph above IS re-checked automatically "
    "every tick (#2362) — once every named pre-req lands (`facts.landed`), "
    "this row resumes to `waiting` on its own, attempt budget reset; no "
    "operator remove+add needed. See `resumes=` above if it has already "
    "self-resumed and re-blocked for an unrelated reason."
)

# #2230: `blocked`'s MERGE GATE (as opposed to its `after=` graph, handled by
# `_BLOCKED_AFTER_NOTE`/`_BLOCKED_REMEDY` above) is no longer unconditionally
# terminal — see `coord.drive_queue.is_permanent_block_reason`/
# `_reconcile_blocked`. Shown only for `blocked` (never `failed`, which
# #2230 does not touch at all) so an operator reading `list` right after this
# ships doesn't have to go read the issue to learn their remove+add might be
# about to race an automatic resume.
_BLOCKED_GATE_NOTE = (
    "note: a re-evaluable blocked cause (i.e. not a #1844/#2019/#2972 "
    "permanent refusal) IS re-checked against the merge gate automatically "
    "(#2230) — see `resumes=` above if this row has already self-resumed "
    "and re-blocked"
)

# #2589: `_BLOCKED_GATE_NOTE` above is flatly wrong for a row whose cause is
# `coord.drive_queue.is_pre_dispatch_block_reason` — an empty-branch
# DONE/ADVISORY death (#2363) or a "no assignment was ever created" dispatch
# failure (#2273). Neither ever produced a branch or a PR, so there is no
# merge-queue row for #2230's `_blocked_gate_reading` to have ANY opinion
# about — it returns `None` ("no evidence either way") EVERY tick, forever,
# which is exactly the "will never satisfy" shape `_BLOCKED_AFTER_NOTE`
# already names for the `after=`-graph case. The claude-coordinator#2531
# incident this closes: the row's OWN reason recommended `coord retry` or
# `coord drive --no-acceptance` while this note, right below it, told the
# operator #2230 would clear it on its own — the opposite of true. Two
# distinct sentences (never "a live gate, confirmed clear" — this predicate
# fires when there never WAS a gate) so `attempts=N/N` reads as the headline
# it is, not a suffix the operator has to go hunting for.
#
# #2635: `pre_dispatch_terminal` (the row's caller) only reaches these two
# strings once `_fetch_live_dispatch_evidence` has already had its chance to
# override the dispatch-failure shape with positive proof otherwise (a board
# assignment or a remote branch a prior attempt left behind) — so by the
# time either note prints, "no branch/PR was ever created" is either an
# actual live-checked finding or, for the empty-branch shape (deliberately
# not live-re-checked here — see that function's docstring for why it
# doesn't need to be), the drive's own `branch_has_commits` verdict at exit
# time. Worded as "found" rather than "ever created": an honest report of
# what was looked for and not seen, not a metaphysical claim about all of
# history — the same posture #2273's own dispatch-failure note (in
# `coord.drive_queue._reconcile_running`) already takes for the per-run case.
_BLOCKED_TERMINAL_NOTE = (
    "NEEDS OPERATOR — attempts {attempts}/{attempts} exhausted, and this "
    "cause has no merge gate to re-check (#2589): no branch/PR was found "
    "for this issue, so #2230's automatic re-check has no evidence to "
    "act on and never will. `coord drive-queue remove` + `add` only helps "
    "once the underlying cause is actually fixed."
)
_BLOCKED_TERMINAL_NOTE_NO_ATTEMPTS = (
    "NEEDS OPERATOR — this cause has no merge gate to re-check (#2589): no "
    "branch/PR was found for this issue, so #2230's automatic "
    "re-check has no evidence to act on and never will. `coord drive-queue "
    "remove` + `add` only helps once the underlying cause is actually "
    "fixed."
)


def _row_cause(reason: str) -> str:
    """The first line of *reason*, clipped to fit the summary row (#2183)."""
    first_line = reason.strip().splitlines()[0] if reason.strip() else ""
    if len(first_line) > _ROW_CAUSE_MAX_CHARS:
        return first_line[: _ROW_CAUSE_MAX_CHARS - 1].rstrip() + "…"
    return first_line


def _board_for_list_diagnosis() -> BoardView | None:
    """The board, for `list`'s #2183 re-diagnosis — ``None`` when unreachable.

    Unlike `tick`, `list` is a read-only inspection command an operator runs
    often and expects to be fast and always available, so an unreachable
    board must never make it fail or hang the way `tick`'s fail-closed abort
    does. ``None`` here means "skip the re-diagnosis" — every row falls back
    to exactly today's rendering (the `after=` list unfiltered, no cause on
    the row itself), never a crash or a misleading empty board's worth of
    "everything is unsatisfied".
    """
    try:
        return _fetch_board_view()
    except Exception:  # noqa: BLE001 — see docstring: this must never fail `list`
        return None


def _fetch_tranche_prereq_members() -> dict[str, str]:
    """Every issue key an in-flight tranche row's closing PR will close,
    mapped to that row's master key (#4227) — `coord.drive_queue.
    tranche_prereq_members` over this tick's `tranche_rows`.

    This is the `after=` half of the tranche's presentation: a riding
    child has no `QueueEntry` of its own, so without this mapping an
    ordinary row declaring `after=<child>` reads that child as having
    landed long ago (`_after_satisfied`) or as unknown to the board
    (`_resolve_prereqs`) — see `tranche_prereq_members`' own module
    comment. Threaded into `plan_tick` and into `list`/`status`'s
    `diagnose_blocked_after` renders, so an operator's view and a live
    tick's verdict are derived from the same membership.

    `{}` on a thin client and `{}` on any read failure, the same
    best-effort posture `_advance_tranche_rows`/`_tranche_status_lines`
    take: the local `tranche_rows` table a thin client would read is not
    the daemon's, and an empty mapping is exactly the pre-tranche
    behaviour rather than a wrong one.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return {}
    try:
        from coord.drive_queue import tranche_prereq_members  # noqa: PLC0415
        from coord.models import TRANCHE_ROW_STATES  # noqa: PLC0415
        from coord.state import load_tranche_rows_in_states  # noqa: PLC0415

        return tranche_prereq_members(
            load_tranche_rows_in_states(TRANCHE_ROW_STATES)
        )
    except Exception:  # noqa: BLE001 — advisory read; never break list/tick
        return {}


def _fetch_ride_along_prereq_members() -> dict[str, str]:
    """Every issue key a ride-along bundle still has a say over, mapped to
    its anchor's key (#4245 part 7) — `coord.drive_queue.
    ride_along_prereq_members` over this tick's `"riding"`/`"done"`
    `ride_along_members` rows. The ride-along counterpart to
    :func:`_fetch_tranche_prereq_members` — same reason, same
    best-effort/thin-client posture. Both states, not just `"riding"`: see
    `ride_along_prereq_members`'s own docstring for why a `"done"` member
    still needs to be IN this map (so a dependent's `after=` edge can
    read it as satisfied) even though it is never deferred.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return {}
    try:
        from coord.drive_queue import ride_along_prereq_members  # noqa: PLC0415
        from coord.state import load_riding_members  # noqa: PLC0415

        return ride_along_prereq_members(load_riding_members(["riding", "done"]))
    except Exception:  # noqa: BLE001 — advisory read; never break list/tick
        return {}


def _drive_queue_list_read(
    repo: str | None,
) -> tuple[list[dict], DriveQueueRead | None, str | None]:
    """Fetch the rows `list` renders, distinguishing "daemon unreachable"
    from "genuinely empty" on a thin client (#2992).

    Returns ``(rows, failure, service_url)`` — ``failure`` is ``None`` on a
    successful read (rows may still be ``[]``, a genuinely drained queue)
    and a :class:`coord.client.DriveQueueRead` with ``ok=False`` when the
    daemon could not be read at all; ``service_url`` names the daemon the
    failed read targeted (``None`` in host mode). Host mode (no
    ``board_service`` configured) has no daemon to fail against, so it
    always reads the local DB and never returns a failure here — out of
    scope per #2992's own issue body (``coord/state.py``'s local-DB
    fallback is a separate seam).
    """
    from coord.client import fetch_drive_queue_result, resolve_board_service  # noqa: PLC0415
    from coord.state import list_drive_queue  # noqa: PLC0415

    svc = resolve_board_service()
    if svc is None:
        return list_drive_queue(repo), None, None
    result = fetch_drive_queue_result(svc, repo)
    if not result.ok:
        return [], result, svc.url
    return result.entries, None, svc.url


def _drive_queue_list_failure_text(service_url: str, error: str | None) -> str:
    """The `list` failure line — must read as unmistakably NOT "empty"
    (#2992's acceptance bar: never contains the words "queue is empty")."""
    return (
        f"(drive queue UNREADABLE — could not reach board daemon at "
        f"{service_url}: {error})"
    )


def _drive_queue_list_failure_json(service_url: str, error: str | None) -> str:
    """The `--json` failure payload — never a bare `[]` a caller could
    mistake for zero entries (#2992)."""
    return _json.dumps({"error": error, "service_url": service_url, "ok": False})


@drive_queue_group.command("list")
@click.option("--repo", "repo", default=None, help="Restrict to one repo (default: every repo).")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit the raw rows as JSON.")
@_CONFIG_OPTION
def drive_queue_list(repo: str | None, output_json: bool, config_path: Path) -> None:
    """Show the queue in run order."""
    rows, failure, service_url = _drive_queue_list_read(repo)
    if failure is not None:
        import sys as _sys  # noqa: PLC0415

        if output_json:
            click.echo(_drive_queue_list_failure_json(service_url, failure.error))
        else:
            click.echo(_drive_queue_list_failure_text(service_url, failure.error))
        _sys.exit(1)
    if output_json:
        click.echo(_json.dumps(rows))
        return
    if not rows:
        click.echo("(drive queue is empty)")
        return
    now = time.time()
    entries = entries_from_rows(rows)

    # #2972: all-time per-issue leg counts (#3060) so an operator can see the
    # fix-round ceiling's own count directly on the row — "diagnosable from
    # the queue rather than from `coord gates`" is the issue's own acceptance
    # bar. Best-effort, same posture as every other advisory board/DB read in
    # this command: a failure here must never turn a working `list` into a
    # broken one, it just leaves `fix_rounds=` off every row.
    try:
        from coord.state import leg_counts as _leg_counts  # noqa: PLC0415

        all_leg_counts = _leg_counts()
    except Exception:  # noqa: BLE001 — advisory read, see comment above
        all_leg_counts = {}
    fix_round_config_default = _pipeline_max_fix_rounds_default(config_path)

    # #4263: which of each row's own `after=` keys were declared
    # `--order-only` — shown distinctly below so an operator reading this
    # list can tell a real dependency apart from pure ordering at a
    # glance, the same way #2603 already does for a predicted edge's
    # provenance in `add`'s own output. Same best-effort posture as
    # `all_leg_counts` above: one audit read per row that actually HAS an
    # `after=`, never blocking the rest of the render on a failure.
    order_only_by_entry: dict[str, frozenset[str]] = {}
    if any(e.after for e in entries):
        try:
            from coord.overlap_predict import (  # noqa: PLC0415
                order_only_after_targets as _order_only_after_targets,
            )

            order_only_by_entry = {
                e.key: _order_only_after_targets(e.repo, e.issue)
                for e in entries
                if e.after
            }
        except Exception:  # noqa: BLE001 — advisory read, see comment above
            order_only_by_entry = {}

    # #2183: a `blocked`/`failed` row's `after=` graph needs to be re-checked
    # against the FULL queue (cross-repo pre-reqs), not just whatever `--repo`
    # filtered down to — otherwise a `--repo` view would misdiagnose an
    # out-of-repo pre-req as "unknown to the queue" purely from the filter,
    # not from anything actually true.
    from coord.state import list_drive_queue  # noqa: PLC0415

    all_entries = entries if repo is None else entries_from_rows(list_drive_queue())
    # A row with no `after=` at all has nothing for #2183's re-diagnosis to
    # do — criterion "entries with no after= are unaffected" — so both the
    # board fetch and the per-row diagnosis below are gated on `entry.after`
    # being non-empty, not just on the state being terminal.
    needs_diagnosis = any(
        e.state in _DIAGNOSABLE_STATES and e.after for e in entries
    )
    # #2635: a `blocked` row whose `last_reason` carries #2273's dispatch-
    # failure marker needs the SAME live board read `needs_diagnosis` above
    # already triggers for an `after=` diagnosis — see
    # `_fetch_live_dispatch_evidence`'s docstring for why a per-run reason
    # string alone cannot tell "this entry never dispatched anything, ever"
    # apart from "this LAUNCH dispatched nothing because an earlier attempt's
    # work was still in flight". Scoped tightly (dispatch-failure rows only,
    # never every `blocked` row) so a queue with none of this shape costs
    # nothing extra here, same posture as `needs_diagnosis` itself.
    needs_dispatch_evidence = any(
        e.state == STATE_BLOCKED and is_dispatch_failure_reason(e.last_reason)
        for e in entries
    )
    board = (
        _board_for_list_diagnosis()
        if (needs_diagnosis or needs_dispatch_evidence)
        else None
    )
    dispatch_evidence = (
        _fetch_live_dispatch_evidence(entries, board, config_path)
        if needs_dispatch_evidence
        else {}
    )
    states = {e.key: e.state for e in all_entries}
    # #3368: `diagnose_blocked_after`'s `dep_reasons` param, threaded through
    # here too — so `list`/`status`'s re-derived `dependency_reason` (below)
    # never disagrees with what a live tick would compute for the same
    # `after=` graph: a dep whose OWN `last_reason` is #2806's "unconfirmed
    # probe failure" text must read the same way here as it does in
    # `coord.drive_queue._resolve_prereqs`.
    dep_reasons = {e.key: e.last_reason for e in all_entries}
    # #4216: same "thread it through so a render never disagrees with a
    # live tick" rule as `dep_reasons` just above, for a dep's own active
    # `coord drive-queue note` record — see `_resolve_prereqs`'s
    # `dep_interventions` docstring. Run through `fresh_interventions` so a
    # record old enough to render `STALE` on its own held row (`now` above)
    # drops out here too, matching `plan_tick`'s `effective_interventions`.
    dep_interventions = fresh_interventions(
        {e.key: e.intervention for e in all_entries if e.intervention}, now,
    )
    # #4227: same "thread it through so a render never disagrees with a live
    # tick" rule again, for a dep that is riding an in-flight tranche row
    # instead of holding a queue row of its own — see
    # `_fetch_tranche_prereq_members`. Read only when a diagnosis is
    # actually going to run, matching `board` above.
    tranche_members = (
        _fetch_tranche_prereq_members() if board is not None else {}
    )
    # #4245 part 7: the identical pass-through for a dep riding (or
    # anchoring) an in-flight ride-along bundle instead of a tranche row.
    ride_along_members = (
        _fetch_ride_along_prereq_members() if board is not None else {}
    )
    cycle_keys: dict[str, str] = {}
    cycle = find_cycle({e.key: list(e.after) for e in all_entries})
    if cycle is not None:
        message = "dependency cycle: " + " -> ".join(cycle)
        for key in cycle:
            cycle_keys[key] = message

    # #3369: `states` above is a single static snapshot of the raw persisted
    # rows — sufficient for a dependent whose pre-req is DIRECTLY `blocked`
    # on #2806's unconfirmed-probe text (that shape is matched straight off
    # `dep_reasons`), but not for one two or more `after=` hops from it. A
    # live tick discovers that second hop in the SAME pass — position order
    # means `states[dep]` is already flipped to `waiting` by the time a
    # later entry's own verdict is derived (`plan_tick`'s `STATE_BLOCKED`
    # loop mutates `states` as it walks) — but `list` never runs a tick, so
    # without this it kept reporting "it will never satisfy" for every
    # entry beyond the first hop, contradicting what the very next real tick
    # would compute for the identical graph (the vimcode#1059..#1069
    # incident: six dependents chained behind one unconfirmed probe
    # failure). This mirrors `_reconcile_blocked_after`'s own resume guard,
    # entry by entry, walked in the same position order a real tick uses:
    # only a row whose OWN `last_reason` is already `_resolve_prereqs`'s
    # unsatisfiable-`after=` verdict (never a permanent #1844/#2019 refusal
    # or an unrelated cause) is a candidate, and it only cascades as
    # `waiting` here if a fresh `diagnose_blocked_after` — against this SAME
    # progressively-corrected view — agrees it is no longer unsatisfiable.
    cascaded_states = dict(states)
    if board is not None:
        for candidate in sorted(all_entries, key=lambda e: (e.position, e.key)):
            if candidate.state != STATE_BLOCKED or not candidate.after:
                continue
            if is_permanent_block_reason(candidate.last_reason):
                continue
            if not is_unsatisfiable_prereq_reason(candidate.last_reason):
                continue
            pre_diag = diagnose_blocked_after(
                candidate, board, cascaded_states, cycle_keys, dep_reasons=dep_reasons,
                dep_interventions=dep_interventions,
                tranche_members=tranche_members,
                ride_along_members=ride_along_members,
            )
            if not pre_diag.unsatisfiable:
                cascaded_states[candidate.key] = STATE_WAITING

    for entry in entries:
        diagnosed = (
            board is not None and entry.state in _DIAGNOSABLE_STATES and bool(entry.after)
        )
        unsatisfied = entry.after
        dependency_reason = ""
        if diagnosed:
            diagnosis = diagnose_blocked_after(
                entry, board, cascaded_states, cycle_keys, dep_reasons=dep_reasons,
                dep_interventions=dep_interventions,
                tranche_members=tranche_members,
                ride_along_members=ride_along_members,
            )
            unsatisfied = diagnosis.unsatisfied
            dependency_reason = diagnosis.dependency_reason

        # #2589: a `blocked` row whose cause never produced a branch/PR has
        # NOTHING for #2230's merge-gate sweep to re-check — see
        # `_BLOCKED_TERMINAL_NOTE`'s comment. Computed once per row and
        # consulted below both for the row's own headline (this must read as
        # terminal, not as "just blocked", the moment an operator sees it —
        # `attempts=N/N` is the fact that matters, not a suffix buried after
        # `deferrals=`) and for which remedy note prints.
        #
        # #2635: `dispatch_evidence` overrides the text-only verdict when
        # THIS entry (not just this run) has positive proof otherwise — a
        # board assignment or a remote branch a prior attempt already left
        # behind. See `_fetch_live_dispatch_evidence`'s docstring for why
        # this is scoped to the dispatch-failure shape only, never the
        # empty-branch one.
        pre_dispatch_terminal = entry.state == STATE_BLOCKED and (
            not is_permanent_block_reason(entry.last_reason)
            and is_pre_dispatch_block_reason(entry.last_reason)
            and not dispatch_evidence.get(entry.key, False)
        )

        # A diagnosed row whose block is NOT (or no longer) caused by its
        # `after=` graph gets its own cause on the state token itself — #2183
        # point 2: the terminal reason leads, not a dependency list that may
        # have nothing to do with it. A row that IS dependency-caused (or
        # wasn't diagnosed at all) keeps the plain state token unchanged.
        state_label = entry.state
        if pre_dispatch_terminal:
            state_label = f"{entry.state} [NEEDS OPERATOR]"
        elif diagnosed and not dependency_reason and entry.last_reason:
            state_label = f"{entry.state}: {_row_cause(entry.last_reason)}"

        bits = [f"{entry.position:>2}  {entry.key:<28} {state_label}"]
        if entry.machine:
            bits.append(f"machine={entry.machine}")
        # #4489/#4498: the in-flight pre-req (or inferred overlap edge,
        # #2247) this row's Work leg actually branched from instead of the
        # repo's base branch (#4497) — empty for every row in a repo that
        # hasn't opted into `pipeline.stacking`, which is every row today.
        if entry.stacked_on:
            bits.append(f"stacked_on={entry.stacked_on}")
        # Suppress `after=` entirely on a diagnosed row that is NOT
        # dependency-caused: every named pre-req is either satisfied or was
        # never the reason this row is stuck, so showing it invites exactly
        # the misreading #2183 exists to stop. Otherwise (not diagnosed, or
        # genuinely dependency-caused) show whatever is still unsatisfied.
        show_after = () if (diagnosed and not dependency_reason) else unsatisfied
        if show_after:
            # #4263: mark each key this row declared `--order-only` so an
            # operator can tell it apart from a real dependency without a
            # second command — the same distinction `add`'s own echo
            # makes at write time.
            order_only_keys = order_only_by_entry.get(entry.key, frozenset())
            rendered_after = ",".join(
                f"{key}(order-only)" if key in order_only_keys else key
                for key in show_after
            )
            bits.append(f"after={rendered_after}")
        if entry.attempts:
            bits.append(f"attempts={entry.attempts}")
        if entry.deferrals:
            bits.append(f"deferrals={entry.deferrals}")
        # #2972/#3463: the fix-round ceiling's OWN count, rendered with the
        # SAME meaning `coord drive`'s own `fix round N/M` lines use
        # (`coord/drive.py`) — fix rounds SPENT against `max_fix_rounds`, not
        # "every work-like leg including the initial one" against "budget +
        # 1". `lifetime_legs` is every WORK_LIKE leg `leg_counts()` has ever
        # seen for this issue, all-time, across every predecessor row; #3463
        # narrows that to `row_legs` — legs run since THIS row was last
        # (re-)declared by `enqueue_drive_queue` (`entry.legs_at_enqueue`),
        # the SAME baseline `remaining_fix_rounds` subtracts. Only shown once
        # this row has itself dispatched at least one leg — a `waiting`
        # entry that has never launched (or a freshly re-added row that
        # hasn't relaunched yet) has nothing to report, same as `attempts`/
        # `deferrals` above being suppressed at 0.
        lifetime_legs = sum(
            count
            for kind, count in all_leg_counts.get(entry.key, {}).items()
            if kind in WORK_LIKE
        )
        row_legs = max(lifetime_legs - entry.legs_at_enqueue, 0)
        if row_legs:
            effective_max = effective_max_fix_rounds(entry, fix_round_config_default)
            fix_rounds_spent = max(row_legs - 1, 0)
            # #3463: an overrun (the #3454 leak: a row that dispatched past
            # its own ceiling before the fix landed) must stay VISIBLE as an
            # overrun, not silently clamp back down to a reassuring `N/N` —
            # a gate that can never show its own failure state is not a
            # gate (epic #2096).
            overrun = "!" if fix_rounds_spent > effective_max else ""
            bits.append(f"fix_rounds={fix_rounds_spent}/{effective_max}{overrun}")
        if entry.resumes:
            # #2230: how many times the merge-gate sweep has auto-resumed
            # THIS row from `blocked` — the churn signal the issue asks to be
            # visible, not just logged in a tick's journal.
            bits.append(f"resumes={entry.resumes}/{MAX_BLOCKED_RESUMES}")
        # #3847: this issue's lifetime fix-it auto-rebudget leg — same
        # "diagnosable from the queue, not just a tick's journal" bar as
        # `fix_rounds=`/`resumes=` above, and the same remove+add-resistant
        # cap `_fixit_rebudget_eligible` (`coord/board_doctor_policy.py`)
        # itself gates on, so a row that looks fresh again after a
        # `drive-queue remove`+`add` still visibly shows it already spent
        # its one shot rather than looking like a brand-new row. Shown only
        # once the leg has actually been spent — same "suppress at 0"
        # posture as every other bit above. Best-effort: a read failure here
        # must never turn a working `list` into a broken one.
        try:
            parsed_key = parse_key(entry.key)
            if parsed_key is not None:
                from coord.state import (  # noqa: PLC0415
                    board_doctor_fixit_rebudget_spent,
                )

                repo_name, issue_number = parsed_key
                if board_doctor_fixit_rebudget_spent(repo_name, issue_number):
                    bits.append("fixit_rebudget=spent")
        except Exception:  # noqa: BLE001 — advisory read, see comment above
            pass
        if entry.hold_after:
            bits.append(f"hold={entry.hold_state or 'armed'}")
            if entry.hold_scope == HOLD_SCOPE_FLEET:
                bits.append("scope=fleet")
        click.echo("  ".join(bits))
        # #3369: a dependency-caused row's `last:` line is, by default, the
        # frozen `entry.last_reason` a PAST tick wrote — which can say "it
        # will never satisfy" about a pre-req whose OWN current state has
        # since turned out to be a retryable #2806 probe failure rather than
        # a confirmed-still-shut gate (#3368), or that only became true two
        # `after=` hops away from where the actual retry is happening (this
        # row's diagnosis cascades through `cascaded_states` above the same
        # way a live tick's own position-ordered walk would). `diagnosis.
        # dependency_reason` is already the CURRENT `_resolve_prereqs`
        # verdict against that same graph — showing it here instead of the
        # frozen text is the same "recomputed, never read off the frozen
        # last_reason" rule #2183 already applies to the `after=` list
        # itself (see `unsatisfied` above) and to which remedy note prints
        # below, just closing the one place that rule didn't yet reach: the
        # dependent's own headline reason. A row that is NOT dependency-
        # caused (no `after=`, or its real cause is unrelated to it) keeps
        # showing its own frozen `last_reason` exactly as before.
        using_fresh_reason = diagnosed and bool(dependency_reason)
        # #4216: an active `coord drive-queue note` record on THIS row wins
        # over both — the operator's own account of what is actually
        # happening outranks any `after=` re-diagnosis or frozen
        # `last_reason`, the same override `coord/serve_app.py`'s
        # board/drive-queue projections apply for coord-tui/the dashboard
        # (one function, one answer: #2096).
        intervention_reason = format_intervention_reason(entry.intervention, now)
        if intervention_reason is not None:
            display_reason = intervention_reason
            using_fresh_reason = True
        else:
            display_reason = dependency_reason if using_fresh_reason else entry.last_reason
        # The age suffix (#2133) times how long `entry.last_reason` has sat
        # unrevalidated — meaningless (and actively misleading, implying the
        # fresh sentence is itself stale) once that text has been swapped
        # for a diagnosis computed THIS call (or an active intervention
        # record, which carries its own staleness marker instead).
        age_suffix = "" if using_fresh_reason else _reason_age_suffix(entry, now)
        if display_reason:
            click.echo(f"      last{age_suffix}: {display_reason}")
        if diagnosed:
            # #2183 point 4: `blocked`/`failed` is terminal — say so where the
            # operator is already reading the row, not just in an unrelated
            # operator's hand-written `--hold-after` note.
            #
            # #2404: EXCEPT when this row's own `last_reason` is exactly the
            # unsatisfiable-`after=`-pre-req verdict on a `blocked` (not
            # `failed`) entry — that shape auto-resumes on its own every tick
            # (#2362), so the generic "never re-checked on its own" remedy
            # would be actively wrong for it; swap in the note that says so.
            if entry.state == STATE_BLOCKED and is_unsatisfiable_prereq_reason(
                entry.last_reason
            ):
                click.echo(f"      {_BLOCKED_AFTER_NOTE.format(state=entry.state)}")
            else:
                click.echo(f"      {_BLOCKED_REMEDY.format(state=entry.state)}")
        # #2230: independent of the `after=` diagnosis above (most `blocked`
        # rows have no `after=` at all — they blocked on attempts, not a
        # pre-req), so gated on the row's OWN state and cause, not `diagnosed`.
        #
        # #2404 review: EXCLUDE the unsatisfiable-`after=`-pre-req shape
        # `_BLOCKED_AFTER_NOTE` above already covers. #2230's sweep
        # (`_blocked_gate_reading`) returns `None` — "no evidence" — for an
        # entry that never reached the merge queue at all, which is exactly
        # what a purely `after=`-caused block is; showing this note there
        # would stack two auto-recheck notes citing two different issue
        # numbers under one row, one of which has nothing to say about that
        # row's actual cause. `is_permanent_block_reason` rows already skip
        # this note on their own; this adds the sibling exclusion so the two
        # notes stay mutually exclusive, matching what each mechanism can
        # actually promise for a given row.
        if (
            entry.state == STATE_BLOCKED
            and not is_permanent_block_reason(entry.last_reason)
            and not is_unsatisfiable_prereq_reason(entry.last_reason)
        ):
            if pre_dispatch_terminal:
                note = (
                    _BLOCKED_TERMINAL_NOTE.format(attempts=entry.attempts)
                    if entry.attempts
                    else _BLOCKED_TERMINAL_NOTE_NO_ATTEMPTS
                )
                click.echo(f"      {note}")
            else:
                click.echo(f"      {_BLOCKED_GATE_NOTE}")
        for line in _hold_lines(entry):
            click.echo(line)


def _reason_age_suffix(entry: QueueEntry, now: float) -> str:
    """`` (3h ago)`` / `` (42s ago)``, or ``''`` when the age is unknown.

    #2133: a `last_reason` is a snapshot taken the instant the tick (or a
    guard) wrote it — never re-validated — so displaying it bare lets an
    hours-old, no-longer-true observation read as current state (that
    misdirected a live diagnosis on #2104: `checks_failed` was still shown
    ~3 hours after the named checks had gone green, while the actual
    blocker — a later `request-changes` review — was nowhere in the
    output). Stamping the age doesn't make the reason current, but it stops
    it from being silently *mistaken* for current, which is the whole
    defect. Empty for `entry.reason_at is None` — a row predating #2133's
    migration, or an entry whose `last_reason` was never written through
    `update_drive_queue_entry` (e.g. hand-built in a test) — rather than
    guessing an age it doesn't have.
    """
    if entry.reason_at is None:
        return ""
    return f" ({_age_str(max(0.0, now - entry.reason_at))} ago)"


# #3983: `coord.drive_queue.format_coarse_duration` — imported under this
# module's own pre-existing name so every call site below (and the
# `describe_unreachable_wait`-driven alert text) renders "how long has this
# held" with the identical single-unit shape, never a second formatter that
# could drift from it.
_age_str = format_coarse_duration


def _hold_lines(entry: QueueEntry) -> list[str]:
    """The gate's rendering for `list` / `status`, or `[]` when there is none.

    Both verbs render through this one function so `list` and `status` can
    never disagree about whether the queue is held — the failure mode that
    makes an operator stop trusting either.
    """
    if not entry.hold_after:
        return []
    scope_suffix = (
        " [fleet-wide — holds everything, not just this entry's dependents]"
        if entry.hold_scope == HOLD_SCOPE_FLEET
        else ""
    )
    lines = [f"      hold-after: {entry.gate_reason}{scope_suffix}"]
    if entry.plan_destructive:
        lines.append(
            "      DESTRUCTIVE (destroy/replace) — resume-when is never "
            "honored here; release with `coord drive-queue apply-verdict "
            "--applied` or `coord drive-queue resume` (#3236)"
        )
    if entry.resume_when:
        probe = f"      resume-when: {entry.resume_when}"
        if entry.hold_probes:
            probe += f"  (failed {entry.hold_probes}×)"
        lines.append(probe)
    # #3236: the apply-verdict tri-state — the SAME function `coord gates`
    # renders through (`coord.drive_queue.apply_gate_status`), so the two
    # surfaces can never disagree about merged-not-applied vs applied vs
    # apply-failed (#2096). Suppressed for "pending" (armed, not fired) —
    # nothing has merged yet, so it would only restate the "hold-after:"
    # line above for every ORDINARY (non-apply-verdict) --hold-after entry.
    apply_state, apply_detail = apply_gate_status(entry)
    if apply_state and apply_state != "pending":
        lines.append(f"      apply: {apply_detail}")
    return lines


# ── #2235 Phase 0 stall log ──────────────────────────────────────────────────


def _record_block_log(events: list[dict[str, Any]]) -> int:
    """Append #2235's Phase-0 stall records.  Observability only.

    Best-effort by construction (:func:`coord.block_log.record` swallows its
    own errors) and, in the tick, called only AFTER ``_apply_writes`` — so the
    recording can neither precede nor influence the writes it describes.
    #2235's Phase 0 is explicitly *instrumentation*: it must change no merge,
    dispatch or attempt-accounting decision, and the cheapest way to guarantee
    that is for the log to sit downstream of every decision and be read by
    none of them.

    Returns how many events actually landed — :func:`coord.block_log.record`'s
    own count, ``0`` on a full disk / read-only ``$HOME`` / unserialisable
    event. Every tick call site treats this as fire-and-forget and ignores
    the count; ``drive_queue_log_intervention`` is the one caller that must
    not (#2540 review) — printing "logged" on the strength of "did not raise"
    alone is the "unconfirmed success" shape epic #2096's checklist forbids.
    """
    if not events:
        return 0
    from coord import block_log  # noqa: PLC0415

    return block_log.record(events)


def _record_operator_release_entry(
    entry: QueueEntry | None,
    *,
    resolution: str,
    latched_states: frozenset[str] = STALL_STATES,
    synthesize_enter: bool = False,
) -> None:
    """Log a stall a HUMAN just cleared, given the PRE-mutation entry.

    Shared tail of :func:`_record_operator_release` (``remove``, which only
    has a raw row) and ``coord drive-queue add`` (#3889 review — which
    already has a parsed :class:`~coord.drive_queue.QueueEntry` via
    ``entries_from_rows(list_drive_queue())``, so converting it to a row and
    back would be pure overhead). An entry whose state is not in
    *latched_states* logs nothing: re-adding a ``waiting``/``running`` entry
    is a routine metadata edit, and counting it as an intervention would
    inflate the one number #2235 wants to watch fall.

    *latched_states* defaults to the drive-queue's own ``blocked``/
    ``parked`` vocabulary (:data:`STALL_STATES`). ``coord merge
    --override-human-required`` passes a merge-queue-shaped stand-in
    :class:`~coord.drive_queue.QueueEntry` whose ``state`` is the merge
    queue's own ``human_required`` — a different vocabulary this function
    has no business hardcoding — so that caller supplies its own
    single-member set instead.

    *synthesize_enter* (#3898): ``remove``/``add`` only ever reach a row
    that got here via a drive-queue ``blocked``/``parked`` transition, which
    :func:`coord.block_log.plan_events` (or the launch-failure branch's own
    :func:`coord.block_log.enter_event`) already opened an episode for — so
    their ``resolve`` always has a matching ``enter`` to pair with.
    ``coord merge --override-human-required`` clears the merge queue's OWN
    ``human_required`` latch, which nothing anywhere ever opens an episode
    for (no caller in this tree passes ``state="human_required"`` to
    ``enter_event``, and ``plan_events`` only ever fires on the drive
    queue's own ``blocked``/``parked`` vocabulary) — so without this, that
    caller's ``resolve`` would be exactly the orphan :func:`coord.block_log.
    episodes`'s own docstring says it drops rather than synthesises, and the
    override would silently vanish from the #2235 corpus instead of
    downgrading the doctor's verdict. Set ``True`` only by a caller whose
    latch has no other opener; synthesizing one on TOP of an entry
    ``remove``/``add`` already have an open episode for would double-count.
    """
    if entry is None or entry.state not in latched_states:
        return
    from coord.block_log import enter_event, operator_resolution_event  # noqa: PLC0415

    events: list[dict[str, Any]] = []
    if synthesize_enter:
        # Source "operator", not the default "tick": nothing automated
        # observed this transition, a human action is what both opens and
        # closes it. Keyed by `entry.key` same as the `resolve` below, so a
        # drive-queue episode already open for this same key (the row is
        # ALSO sitting `blocked`/`parked` there) gets closed out as
        # unresolved rather than silently merged into this one — see
        # `episodes()`'s own "second enter" handling.
        events.append(
            enter_event(
                entry,
                state=entry.state,
                reason=entry.last_reason,
                host=_local_host_id(),
                source="operator",
            )
        )
    events.append(
        operator_resolution_event(entry, resolution=resolution, host=_local_host_id())
    )
    _record_block_log(events)


def _record_operator_release(row: Mapping[str, Any] | None, *, resolution: str) -> None:
    """Log a stall a HUMAN just cleared, if the row was actually stalled.

    Called with the PRE-mutation row, since the whole record is about the
    state that is being destroyed.  A row that was not ``blocked``/``parked``
    logs nothing: removing a ``done`` entry is housekeeping, and counting it
    as an intervention would inflate the one number #2235 wants to watch fall.
    """
    if row is None:
        return
    try:
        entry = entries_from_rows([row])[0]
    except (IndexError, KeyError, TypeError, ValueError):  # pragma: no cover
        return
    _record_operator_release_entry(entry, resolution=resolution)


# ── log-intervention (#2540) ─────────────────────────────────────────────────


@drive_queue_group.command("log-intervention")
@click.argument("repo")
@click.argument("issue", type=int)
@click.option(
    "--category",
    default="other",
    show_default=True,
    help=(
        "What kind of intervention this was. Free text, not a closed set — "
        "the documented starting buckets are: "
        + ", ".join(INTERVENTION_CATEGORIES)
        + "."
    ),
)
@click.option(
    "--note",
    default="",
    help="Optional free-text detail — what you actually did.",
)
@_CONFIG_OPTION
def drive_queue_log_intervention(
    repo: str, issue: int, category: str, note: str, config_path: Path
) -> None:
    """Record that a human acted on REPO ISSUE, outside the queue's own commands (#2540).

    `human_acted` in `coord drive-queue block-log` only ever recognised
    `remove`/`resume` and a Gate-A sign-off — the drive-queue command surface.
    Real recovery routinely happens elsewhere entirely: a manual git rebase /
    conflict resolution / `git push --force-with-lease`, a direct `coord
    test`/`coord merge --only`/`coord pr`/`coord fix` against the assignment
    underneath this entry, a `systemctl`/`coord agent update`/`coord diagnose
    --reset` on the machine running it. None of that touches this process's
    own write paths, so none of it was ever counted — a night of real manual
    recovery could read as `0 needed a human`.

    This command does not try to detect that after the fact (block-log
    recording never probes live state — see `coord/block_log.py`). It gives
    you a place to say so. Run it once per intervention, whenever you do one
    — during the recovery or shortly after, either is fine — and `block-log`
    folds it onto whichever episode was open for this key at the time, or, if
    it had already resolved by the time you got to logging it, the most
    recently closed one. It never guesses at *why* the entry was stalled or
    what specifically you fixed — `--note` is where that goes, verbatim.

    A REPO ISSUE this host has never recorded a stall for has nothing to
    attach this to — the record is still written (append-only, never lost),
    but this warns rather than pretending it landed somewhere.

    Runs against **this host's** block log only — it is per-host by design
    (see `coord/block_log.py`). Run it on the same host that recorded the
    original stall (usually the daemon host that ran the tick), not e.g. your
    laptop, or the write lands in a log `coord drive-queue block-log` on the
    host that actually stalled will never read.
    """
    from coord.block_log import episodes, intervention_event, read_events  # noqa: PLC0415

    key = entry_key(repo, issue)
    event = intervention_event(
        key=key, category=category, note=note, host=_local_host_id()
    )
    written = _record_block_log([event])
    if written < 1:
        raise click.ClickException(
            f"failed to log intervention against {key} — the block log did "
            "not accept the write (full disk, read-only $HOME, or an "
            "unserialisable record); nothing was recorded, try again"
        )

    # #2540 review: "did not raise" is not "landed" — read the log back and
    # confirm the record we just wrote is actually in it before telling the
    # operator it's logged. This reuses the same `read_events()` call
    # `episodes()` below already needs for the attach-to-episode check (one
    # membership check against it), rather than a second pass over the log.
    all_events = read_events()
    if event not in all_events:
        raise click.ClickException(
            f"failed to log intervention against {key} — the write reported "
            "success but the record could not be read back afterward; "
            "nothing is confirmed logged, try again"
        )

    matches = [ep for ep in episodes(all_events) if ep.get("key") == key]
    if not matches:
        click.echo(
            f"logged, but {key} has no recorded stall on this host's block "
            "log yet — it will not attach to an episode until one exists "
            "(see `coord drive-queue block-log`)",
            err=True,
        )
        return
    click.echo(f"logged a {category!r} intervention against {key}")


# ── note (#4216) ─────────────────────────────────────────────────────────────


@drive_queue_group.command("note")
@click.argument("repo")
@click.argument("issue", type=int)
@click.option(
    "--by", default="",
    help="Who performed the rescue — a person or agent identifier.",
)
@click.option(
    "--did", default="",
    help='What you actually did, in your own words (e.g. "force-pushed a '
    'rebase onto green main").',
)
@click.option(
    "--next", "next_step", default="",
    help='What should happen next (e.g. "CI rerun in flight, re-check in '
    '20m").',
)
@click.option(
    "--sha", default=None,
    help="The commit SHA the rescue landed, if any — shown alongside the note.",
)
@click.option(
    "--stale-after", "stale_after_seconds", type=float, default=None,
    help="Seconds after which this record reads as stale (default "
    f"{INTERVENTION_DEFAULT_STALE_SECONDS}s = 6h).",
)
@click.option(
    "--clear", "clear_flag", is_flag=True, default=False,
    help="Remove the current intervention record instead of writing one.",
)
@_CONFIG_OPTION
def drive_queue_note(
    repo: str,
    issue: int,
    by: str,
    did: str,
    next_step: str,
    sha: str | None,
    stale_after_seconds: float | None,
    clear_flag: bool,
    config_path: Path,
) -> None:
    """Record (or `--clear`) a note that a human/agent rescued REPO ISSUE
    outside the drive queue's own commands (#4216).

    The drive queue has no way to see a hand push, a fix to a red base, or a
    CI rerun done directly against GitHub — a blocked/parked row keeps
    showing its OLD gate reading (e.g. "blocked: fix-round ceiling") and its
    dependents keep showing "it will never satisfy", while the real state
    has already moved on. This command records your own account of what
    happened; it does not re-derive or verify anything live itself.

    Once recorded, the row's displayed reason in `coord drive-queue list`,
    the board API (coord-tui), and the dashboard all become `held: <--by>
    — <--did>; next: <--next>` instead of the stale reading underneath —
    and any dependent waiting on REPO ISSUE shows "waiting on ... (held by
    <--by>)" instead of "it will never satisfy", within one tick. The
    record goes stale after `--stale-after` seconds (default 6h) and then
    displays as stale rather than silently keeping on display. `--clear`
    removes it outright and restores the underlying reading; a row that
    reaches `done` on its own clears it automatically.
    """
    from coord.state import (  # noqa: PLC0415
        clear_drive_queue_intervention,
        get_drive_queue_entry,
        set_drive_queue_intervention,
    )

    key = entry_key(repo, issue)
    existing = get_drive_queue_entry(repo, issue)
    if existing is None:
        raise click.ClickException(f"{key} is not in the drive queue — nothing to note")

    if clear_flag:
        if by or did or next_step or sha or stale_after_seconds is not None:
            raise click.ClickException(
                "--clear cannot be combined with --by/--did/--next/--sha/--stale-after"
            )
        cleared = clear_drive_queue_intervention(repo, issue)
        if not cleared:
            raise click.ClickException(f"failed to clear the intervention record on {key}")
        # #2096: "did not raise" is not "cleared" — read the row back and
        # confirm before telling the operator it's gone, the same posture
        # `drive_queue_log_intervention` already applies to its own write.
        after = get_drive_queue_entry(repo, issue)
        if after is None or after.get("intervention_json"):
            raise click.ClickException(
                f"clear reported success but {key}'s record did not actually "
                "clear on read-back — try again"
            )
        click.echo(f"cleared the intervention record on {key}")
        return

    by = by.strip()
    did = did.strip()
    next_step = next_step.strip()
    missing = [
        flag for flag, value in (("--by", by), ("--did", did), ("--next", next_step))
        if not value
    ]
    if missing:
        raise click.ClickException(
            f"{', '.join(missing)} must not be empty (pass --clear instead "
            "to remove the current record)"
        )

    written = set_drive_queue_intervention(
        repo, issue, by=by, did=did, next_step=next_step, sha=sha,
        stale_after_seconds=stale_after_seconds,
    )
    if not written:
        raise click.ClickException(f"failed to record the intervention on {key}")
    # #2096: read the row back and confirm the record we just wrote is
    # actually what is stored before telling the operator it's recorded —
    # the same posture `drive_queue_log_intervention` already applies.
    after = get_drive_queue_entry(repo, issue)
    recorded = after.get("intervention_json") if after is not None else None
    if not isinstance(recorded, dict) or recorded.get("by") != by or recorded.get("did") != did:
        raise click.ClickException(
            f"note reported success but {key}'s record did not match on "
            "read-back — try again"
        )
    click.echo(f"recorded on {key}: {format_intervention_reason(recorded, time.time())}")
    click.echo(
        "this overrides the row's displayed reason in `coord drive-queue "
        "list`, the board API, and its dependents, until it goes stale, you "
        f"`coord drive-queue note {repo} {issue} --clear` it, or the row "
        "reaches `done`."
    )


# ── remove / move ────────────────────────────────────────────────────────────


@drive_queue_group.command("remove")
@click.argument("repo")
@click.argument("issue", type=int)
@_CONFIG_OPTION
def drive_queue_remove(repo: str, issue: int, config_path: Path) -> None:
    """Drop REPO ISSUE from the queue (positions are renumbered dense).

    #2839: deliberately does NOT touch the `coord`/`status:*` labels `add`
    applies — dropping out of the drive queue is not eviction from the
    Pipeline. `coord untrack` stays the only way to evict a card; do not
    "fix" this asymmetry by mirroring `add`'s label write here.

    #3282: also owns the driver it is orphaning. `coord.state.
    dequeue_drive_queue` dequeues the row AND attempts to kill its live
    `coord drive --tmux` session (:func:`coord.drive.stop_live_driver_session`
    — on whichever host actually performed the write: the daemon host for a
    thin-client dispatch, this machine for a local one; this CLI never probes
    its own host directly, since that would look for the session on the WRONG
    machine whenever this is run as a thin client). The row and the tmux
    session are two different systems that cannot be updated atomically, so
    the row is dequeued first (unchanged contract — an issue never in the
    queue still fails exactly as before) and the session-kill is best-effort
    second. Its failure is reported loudly (non-zero exit, session named)
    rather than silently claiming success while a driver keeps dispatching —
    the whole bug this closes. This is also the ONE code path every other
    "remove this drive-queue entry" surface (the dashboard's `remove` action,
    the board daemon's own `/drive-queue` `dequeue` route) shares — none of
    them can independently forget to own the driver they orphan.
    """
    from coord.state import dequeue_drive_queue, get_drive_queue_entry  # noqa: PLC0415

    # #2235 Phase 0: read the row BEFORE deleting it, because `remove` on a
    # `blocked`/`parked` entry IS the intervention the plan's success metric
    # counts — it is the documented one-key fix (`_requeue_command`), and the
    # only signal this fleet has that a human had to act. Read first or the
    # state and the stated reason are gone with the row. Failure to read is
    # silently tolerated: instrumentation must never be able to stop an
    # operator removing an entry.
    try:
        before = get_drive_queue_entry(repo, issue)
    except Exception:  # noqa: BLE001 — observability only, never blocks the remove
        before = None

    removal = dequeue_drive_queue(repo, issue)
    if not removal["removed"]:
        raise click.ClickException(f"{entry_key(repo, issue)} is not in the drive queue")
    _record_operator_release(before, resolution="operator_removed")

    # #4245 part 7: *repo*/*issue* may have been riding its own ride-along
    # bundle's ANCHOR — releasing its riders immediately, rather than
    # waiting for the next tick's `_reconcile_ride_along_bundles` to notice
    # the row is gone, same "the cause went away, act now" posture the
    # `QUEUE_ALERT_STAGE` dismissal just below already takes for its own
    # escalation. Best-effort: a failed read or release must never block
    # the remove itself — a bundle a later tick finds still `"riding"`
    # with no anchor row left will settle then instead.
    try:
        from coord.state import load_ride_along_for_anchor  # noqa: PLC0415

        riding = [
            m for m in load_ride_along_for_anchor(repo, issue) if m.state == "riding"
        ]
        if riding:
            _release_ride_along_members(repo, issue, riding)
    except Exception:  # noqa: BLE001 — best-effort; never blocks the remove
        pass

    # `remove` IS the "cause went away" signal for this entry's own
    # `QUEUE_ALERT_STAGE` escalation — the "pre-req X is queued but
    # blocked — it will never satisfy" record, among others; otherwise the
    # record sits open until the NEXT tick's own reaping pass notices the
    # row is gone. `drive_escalations` is one row per `(repo, issue)` with
    # `stage` as a plain column, and other callers (`coord drive`'s own
    # `--stage merge` / dead-end writes, `checks_stale`,
    # `board-doctor:<queue>`) can leave a record on this exact key for a
    # cause this removal does nothing about — a NEEDS_ATTENTION merge
    # verdict or a stale-checks block do not go away just because the row
    # left the drive queue. So read the record first and only dismiss it
    # when its stage is actually this tick's own `QUEUE_ALERT_STAGE`,
    # mirroring `coord.board_doctor_policy.dismiss_resolved_escalation`'s
    # same "only an escalation this module itself filed" guard. Any other
    # stage on the same key is left untouched. Best-effort: a failed read
    # or dismissal must never block the remove itself.
    try:
        from coord.state import dismiss_drive_escalation, get_drive_escalation  # noqa: PLC0415

        existing = get_drive_escalation(repo, issue)
        if existing is not None and existing.get("stage") == QUEUE_ALERT_STAGE:
            dismiss_drive_escalation(repo, issue)
    except Exception:  # noqa: BLE001 — cosmetic; never fail a remove on it
        pass

    session = removal["driver_session"]
    if session is None:
        # No live driver — behaves exactly as before #3282.
        click.echo(f"removed {entry_key(repo, issue)} from the drive queue")
        return
    if removal["driver_ok"]:
        click.echo(
            f"removed {entry_key(repo, issue)} from the drive queue "
            f"(killed driver session {session!r})"
        )
        return
    raise click.ClickException(
        f"removed {entry_key(repo, issue)} from the drive queue, but its live "
        f"driver session {session!r} could not be confirmed killed "
        f"({removal['driver_detail']}) — it may still be dispatching; kill it "
        f"manually with `tmux kill-session -t {session}` and verify with "
        f"`coord drive-stop {repo} {issue}`"
    )


#: Shapes an un-filled-in ``--reason`` template takes: an angle-bracketed
#: prompt (``<describe why the premise now holds>``) or a bare ellipsis
#: (``"..."``) — the two forms this repo's own remediation strings use.
_TEMPLATED_REASON_RE = re.compile(r"<[^<>]*>|^[.…\s]+$")


def _is_templated_reason(reason: str) -> bool:
    """True when *reason* is still a copy-pasted placeholder, not an assertion.

    #3339's premise recheck is "a human's explicit, auditable assertion …
    its mere presence — never inferred, never re-derived" (`coord/drive.py`'s
    `decide()`), so the one thing `--reason` must never accept is the template
    text out of a remediation string. Several surfaces print that chain with a
    placeholder in it — `coord diagnose`'s `refused_premise` finding, the
    premise park reason, and the `proposed_command` on the #3719 refusal-park
    escalation, which `coord escalate run` executes blind with no confirmation
    prompt. Rejecting the placeholder is what makes such a blind run exit
    non-zero (so nothing is requeued and the escalation is not dismissed)
    instead of recording a fabricated assertion and dispatching paid work at
    a premise nobody rechecked.

    The angle-bracket arm over-matches: a genuine reason that quotes a
    bracketed URL (`PR <https://…> landed`) is rejected too. That is the
    deliberate direction to err in — the rejection names the offending
    string and shows a usable example, so the cost is one retyped sentence,
    whereas the other direction records an assertion nobody made.
    """
    return bool(_TEMPLATED_REASON_RE.search(reason))


#: Terminal work statuses `clear-refusal` can record a recheck against —
#: `coord.drive.decide()`'s `refused_premise` (#3339) and `needs_decomposition`
#: (#3996) branches both read `work_premise_rechecked_at`/`_reason` back as
#: license to dispatch fresh work; see each branch's own docstring for why
#: neither has a mechanical way to notice its remedy landed on its own.
_CLEARABLE_REFUSAL_STATUSES = frozenset({"refused_premise", "needs_decomposition"})


@drive_queue_group.command("clear-refusal")
@click.argument("repo")
@click.argument("issue", type=int)
@click.option(
    "--reason", required=True,
    help="Why the premise now holds, or how the issue was decomposed/"
    're-scoped (e.g. "quadraui#971 landed, re-scoped to a pin move") — '
    "recorded on the assignment for the audit trail.",
)
@_CONFIG_OPTION
def drive_queue_clear_refusal(
    repo: str, issue: int, reason: str, config_path: Path
) -> None:
    """Clear a terminal `refused_premise`/`needs_decomposition` verdict on
    REPO#ISSUE (#3339, #3996).

    A `refused_premise` row (`coord.agent.REFUSED_PREMISE`, #3164) is a
    worker's correct, investigated finding that the issue's prerequisite did
    not exist yet — but that prerequisite CAN land later. A
    `needs_decomposition` row (`coord.agent.NEEDS_DECOMPOSITION`, #3931) is a
    worker's correct conclusion that the issue itself needs epic
    decomposition — but the issue CAN be decomposed and re-scoped under the
    same number. Unlike `refused_policy`, neither has a fully mechanical way
    for `coord drive` to notice the remedy landed: a title rewrite cannot
    make a missing prerequisite exist, and (for `needs_decomposition`) a
    body-only re-scope that keeps the same title leaves no mechanical
    signal either (`coord/drive.py`'s `decide()` DOES auto-detect a title
    rewrite for `needs_decomposition`, same as it already does for
    `refused_policy` — this command is for everything else). This command
    records your explicit assertion instead — on the refused assignment,
    which `coord drive`'s pre-dispatch check (`coord/drive.py`'s `decide()`)
    reads back and treats as license to dispatch fresh work instead of
    dying again on the same old verdict.

    This does NOT by itself make anything run: a `parked` drive-queue entry
    never resumes on its own (`coord.drive_queue`'s refusal pre-pass — same
    for `refused_policy`/`refused_premise`/`needs_decomposition`), so after
    clearing here you still need `coord drive-queue remove REPO ISSUE` +
    `add` to get a fresh queue row that will actually tick. Re-scope the
    issue FIRST if the remaining work has changed — this command only
    unblocks dispatch, it does not touch the issue body.

    `--reason` must be your own words. A still-templated placeholder — the
    `<...>`/`"..."` text the remediation chains printed by `coord diagnose`,
    the premise/decomposition park reasons and the #3719 refusal-park
    escalation all carry — is rejected, so running one of those chains
    verbatim (including blind, via `coord escalate run`) fails here rather
    than fabricating the assertion and redispatching paid work at an
    unverified premise.
    """
    from coord.drive_state import WORK_LIKE  # noqa: PLC0415
    from coord.state import mark_premise_rechecked  # noqa: PLC0415

    reason = reason.strip()
    if not reason:
        raise click.ClickException("--reason must not be empty")
    if _is_templated_reason(reason):
        raise click.ClickException(
            f"--reason is still the placeholder text ({reason!r}) — it must be "
            "your own assertion of why the premise now holds or how the "
            'issue was re-scoped (e.g. --reason "quadraui#971 landed, '
            're-scoped to a pin move"). This is recorded as a human\'s '
            "explicit, auditable claim, and `coord drive` dispatches fresh "
            "paid work off its mere presence, so it is never inferred and "
            "never filled in from a template."
        )

    aid, status, _machine = _latest_work_assignment(repo, issue)
    if not aid:
        raise click.ClickException(
            f"no work assignment found for {entry_key(repo, issue)} — "
            f"nothing to clear (checked the latest {'/'.join(sorted(WORK_LIKE))} row)"
        )
    if status not in _CLEARABLE_REFUSAL_STATUSES:
        raise click.ClickException(
            f"the latest work assignment for {entry_key(repo, issue)} "
            f"({aid}) is {status!r}, not one of "
            f"{sorted(_CLEARABLE_REFUSAL_STATUSES)} — nothing to clear. "
            "(`coord gates` shows the current work row.)"
        )

    mark_premise_rechecked(aid, reason)
    click.echo(
        f"recorded recheck on {aid} ({entry_key(repo, issue)}): {reason!r}"
    )
    click.echo(
        "the assignment itself is unchanged — this only clears `coord "
        "drive`'s pre-dispatch refusal. Next: `coord drive-queue remove "
        f"{repo} {issue}` + `add` to get a fresh queue row dispatching."
    )


@drive_queue_group.command("move")
@click.argument("repo")
@click.argument("issue", type=int)
@click.option("--to", "to_position", type=int, required=True, help="New 0-based position (clamped into range).")
@_CONFIG_OPTION
def drive_queue_move(repo: str, issue: int, to_position: int, config_path: Path) -> None:
    """Move REPO ISSUE to a new position in the queue."""
    from coord.state import move_drive_queue_entry  # noqa: PLC0415

    moved = move_drive_queue_entry(repo, issue, to_position)
    if not moved:
        raise click.ClickException(f"{entry_key(repo, issue)} is not in the drive queue")
    click.echo(f"moved {entry_key(repo, issue)} to position {to_position}")


# ── status ───────────────────────────────────────────────────────────────────


def _counts(rows: list[Mapping[str, Any]]) -> dict[str, int]:
    """State histogram for a queue read."""
    counts: dict[str, int] = {}
    for entry in entries_from_rows(rows):
        counts[entry.state] = counts.get(entry.state, 0) + 1
    return counts


def _queue_alert() -> dict | None:
    """The current queue-level alert record, if a tick raised one.

    Read back through the same synthetic escalation key the tick writes — see
    ``QUEUE_ALERT_REPO`` in coord/drive_queue.py for why that seam and not a
    synthetic ``drive_queue`` row.
    """
    from coord.state import get_drive_escalation  # noqa: PLC0415

    return get_drive_escalation(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)


def _unreachable_wait_alert_dict(rows: list[Mapping[str, Any]]) -> dict | None:
    """#2944's synthetic queue-level alert, or ``None`` when nothing qualifies.

    Computed fresh from the CURRENT queue rows on every call — deliberately
    independent of :func:`_queue_alert`'s per-tick escalation record, which a
    busy queue overwrites (and clears — see the tick's own ``else:
    _clear_queue_alert()`` branch) every single tick it finds *something*
    else to launch. A wedged entry with `attempts=0` sits in `blocked`/
    `parked` for as long as it likes regardless of what else the queue is
    doing, so its visibility must not depend on a tick ever having nothing
    better to report — see :func:`coord.drive_queue.detect_unreachable_waits`
    for the predicate and the #2900/#2907 incident this closes.
    """
    waits = detect_unreachable_waits(entries_from_rows(rows))
    if not waits:
        return None
    synthetic = unreachable_wait_alert(waits, now=time.time())
    return {
        "reason": synthetic.reason,
        "gate_readings": " | ".join(synthetic.details),
        "proposed_command": synthetic.command,
    }


def _current_pace_decision(config_path: Path) -> PaceDecision:
    """`coord drive-queue status`'s and `drive_queue_tick`'s SHARED pace
    reading (#4228): resolves this repo's `pacing:` config and hands it to
    `coord.usage_limits.current_pace_decision` (#4242) — the SAME probe +
    `evaluate_pace` call `coord.dispatch`'s per-dispatch mode choice uses —
    so the number a tick actually dispatches against (`coord.drive_queue.
    pace_adjusted_max_parallel`) and the number an operator reads from
    `status` can never silently disagree (#2096 "one question, one
    answer").

    Best-effort and never raises, the same posture `_tranche_status_lines`/
    `_fetch_tranche_prereq_members` take for a comparable "can this even be
    read right now" fallback — a missing/invalid ``coordinator.yml`` never
    fails `status` (or the whole tick) over it. But it must never CLAIM
    `pacing.enabled: false` for a config it never actually read: a
    `ConfigError` (missing file, bad YAML, or a rejected `pacing:` block —
    e.g. `pacing.enabled: true` with no `tz`, the exact first-run mistake
    `coord.config._parse_pacing` exists to catch) reports
    `status="unknown"` via `coord.usage_limits.
    pace_decision_for_unreadable_config` instead of silently substituting
    a fresh, disabled `PacingConfig()` — that substitution used to make
    this read as `"disabled"`, asserting an observed `pacing.enabled:
    false` the code never actually saw (#2096 "unconfirmed verdict";
    see that helper's own docstring for why `"unknown"` and not
    `"disabled"`). A config that genuinely has no `pacing:` block (or sets
    `enabled: false`) still parses cleanly and reaches `evaluate_pace`'s
    own `"disabled"` branch below.

    Unlike `_fetch_cordons`/`_fetch_no_eligible_host` (which DO warn on a
    config failure), this never echoes a warning either — `status` has
    never required a loadable config to run at all, and warning on every
    call for a `--config` path that simply doesn't resolve to anything
    would be noise, not signal. The DISTINCT `"unknown"` status is what
    lets a caller that cares (a test, a future stricter surface) tell the
    two causes apart without this function needing to print anything.
    Deliberately goes through `coord.commands._common.
    resolve_and_load_config` rather than `_load_config` — the latter is
    the CLI's own print-and-exit-2 boot path (right for a command whose
    ENTIRE job is to load config, wrong here, where a missing/invalid
    ``--config`` path must not take the whole command down — see that
    function's own docstring for why `coord.drive.Driver`'s per-poll
    reload makes the identical choice).

    When pacing is NOT enabled, the `/usage` probe is skipped entirely —
    `evaluate_pace`'s own disabled branch never inspects its `limits`
    argument, so there is no reason to pay that round trip on every
    tick/status call for a fleet that has not opted in (`pacing.enabled`
    defaults to `False`).
    """
    from coord.commands._common import resolve_and_load_config  # noqa: PLC0415
    from coord.usage_limits import (  # noqa: PLC0415
        current_pace_decision,
        pace_decision_for_unreadable_config,
    )

    try:
        pacing_cfg = resolve_and_load_config(config_path).pacing
    except Exception as e:  # noqa: BLE001 — see docstring (ConfigError is the
        # expected shape here, but a missing/invalid `--config` must not
        # take `status`/the whole tick down regardless of what it raises)
        return pace_decision_for_unreadable_config(e)

    return current_pace_decision(pacing_cfg)


def _tranche_status_lines() -> list[str]:
    """`coord drive-queue status`'s tranche block (#4227): every live
    tranche row's master/riding-children view, rendered by
    `coord.drive_queue.render_tranche_rows` — the one place a tranche row
    becomes visible to an operator reading `status` at all (see that
    module section's own module comment for why nothing else renders it:
    a `TrancheRow` is not a `QueueEntry`, so it never appears in the
    ordinary per-entry counts/rows above).

    Every state, not just the advanceable ones `_advance_tranche_rows`
    acts on — `"pending"`/`"failed"` rows are exactly as real to an
    operator watching the queue as `"dispatched"`/`"integrating"`/
    `"done"` ones.

    Best-effort and `[]` on a thin client (same `resolve_board_service`
    gate `_advance_tranche_rows`/`_requeue_tranche_rows` use): the local
    `tranche_rows` table a thin client would read from is not the
    daemon's, so rendering it here would show either nothing or a stale
    daemon-unrelated table — `[]` (no tranche block at all) is honest
    about that, where a wrong render would not be.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return []
    try:
        from coord.drive_queue import render_tranche_rows  # noqa: PLC0415
        from coord.models import TRANCHE_ROW_STATES  # noqa: PLC0415
        from coord.state import load_tranche_rows_in_states  # noqa: PLC0415

        rows = load_tranche_rows_in_states(TRANCHE_ROW_STATES)
    except Exception:  # noqa: BLE001 — advisory read; never break `status`
        return []
    return render_tranche_rows(rows)


def _ride_along_reason_text(member: "RideAlongMember") -> str:
    """The "riding with REPO#A" text `coord drive-queue status`
    (:func:`_ride_along_status_lines`) shows for a riding member, reused
    verbatim by `add`'s refusal of a currently-riding member (#4245 part
    7) — one question ("why is this issue not its own queue row"), one
    answer (#2096), never two independently-worded ones.
    """
    from coord.drive_queue import ride_along_anchor_key  # noqa: PLC0415

    return f"riding with {ride_along_anchor_key(member)}"


def _ride_along_status_lines() -> list[str]:
    """`coord drive-queue status`'s ride-along block (#4245 part 7): every
    currently-``"riding"`` member, one line each — the ride-along
    counterpart to :func:`_tranche_status_lines`.

    Unlike a tranche's master/children render, there is no master header
    line here: the anchor already has its own ordinary `QueueEntry` row,
    counted in `status`'s regular per-state counts above — only the
    members, which have none, need a line of their own.

    Best-effort and `[]` on a thin client, same posture as
    `_tranche_status_lines`: the local `ride_along_members` table a thin
    client would read from is not the daemon's.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return []
    try:
        from coord.drive_queue import ride_along_member_key  # noqa: PLC0415
        from coord.state import load_riding_members  # noqa: PLC0415

        members = load_riding_members(["riding"])
    except Exception:  # noqa: BLE001 — advisory read; never break `status`
        return []
    lines = []
    for member in sorted(
        members, key=lambda m: (m.anchor_repo, m.anchor_issue, m.member_issue)
    ):
        line = f"  {ride_along_member_key(member)}  {_ride_along_reason_text(member)}"
        if member.title:
            line += f"  ({member.title})"
        lines.append(line)
    return lines


@drive_queue_group.command("status")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit counts + alert as JSON.")
@_CONFIG_OPTION
def drive_queue_status(output_json: bool, config_path: Path) -> None:
    """Queue counts by state, plus the current queue-level alert."""
    from coord.state import list_drive_queue  # noqa: PLC0415

    rows = list_drive_queue()
    counts = _counts(rows)
    tranche_lines = _tranche_status_lines()
    ride_along_lines = _ride_along_status_lines()
    # #4228: the account's own budget pace against its target spend curve
    # — surfaced here so an operator reading `status` sees not just the
    # queue's state but WHY a tick is scaling concurrency or preferring a
    # single leg over a workflow/tranche one.
    pace_decision = _current_pace_decision(config_path)
    # #2944: a tick-raised alert (a HELD gate, a real BLOCKED-entry remedy)
    # takes priority when one exists — it is fresher and, on a busy queue,
    # `_unreachable_wait_alert_dict` would silently win-and-hide it every
    # time a real, actionable alert IS present.
    #
    # #3983: EXCEPT the one tick-raised shape that is itself a sentinel for
    # "nothing is actually broken" — `QUEUE_ALERT_NO_REMEDY_COMMAND` (step
    # 4's "nothing eligible to launch" write when every stalled entry is a
    # benign deferral, never an actual block). The quadraui#2341 incident: a
    # root parked `needs_decomposition` with 13 `waiting` dependents chained
    # on it via `after=` never reaches `blocked` at all — `_resolve_prereqs`
    # treats a `parked` pre-req as an ordinary unsatisfied deferral, not the
    # unsatisfiable-and-escalate shape it gives a `blocked`/`failed` one — so
    # EVERY tick re-wrote this exact no-remedy sentinel over the root's own
    # #2944/#2978 finding, and `status` never got a chance to name it. Same
    # benign-sentinel check `coord.notifier.collect.halted_drives` already
    # uses to keep this shape out of the pager — one question ("is this
    # tick-raised alert itself the thing, or just noise?"), one answer,
    # shared by both callers.
    tick_alert = _queue_alert()
    if tick_alert is not None and not is_benign_queue_alert_command(
        tick_alert.get("proposed_command")
    ):
        alert = tick_alert
    else:
        alert = _unreachable_wait_alert_dict(rows) or tick_alert
    # #3413: `alert["created_at"]` (present only for a tick-raised record —
    # `_unreachable_wait_alert_dict` is computed fresh on every call and
    # carries no timestamp of its own) now survives an unbroken same-reason
    # renewal (`_record_drive_escalation_local`'s #3413 fix) rather than
    # being rewritten to "now" every tick that still finds it true. That
    # makes its age mean "how long has THIS EXACT reason held, unbroken" —
    # a `dellserver is cordoned` alert reading 23m old while the timer fires
    # every 3 minutes is the tell that the tick is either not reaching this
    # check or evaluating a cordon view that disagrees with reality, exactly
    # the ambiguity that let a cleared release cordon's alert read as
    # current for the incident this issue is named after. Presenting the
    # STORED reason bare, with no age at all, is what let it read as live
    # state instead.
    alert_age_seconds: float | None = None
    if alert is not None:
        created_at = alert.get("created_at")
        if isinstance(created_at, (int, float)):
            alert_age_seconds = max(0.0, time.time() - created_at)
    held = fired_holds(entries_from_rows(rows))
    # #2587: read directly from the marker file, not from the last tick's
    # `TickPlan` — `status` may run between ticks (or on a machine that never
    # ticks at all), and the marker's own `deferrals`/TTL are exactly what an
    # operator needs to see this is a DELIBERATE hold, not a stalled queue.
    roll_pending = read_roll_pending()
    # #4564: computed fresh from the SAME marker file and THIS call's own
    # queue read — never from a prior tick's `TickPlan`/escalation row — for
    # the identical reason `roll_pending` itself is read directly above:
    # `status` must say the queue has been held long enough to be an
    # incident even on a machine that never ticks, or between ticks on one
    # that does. `None` below `describe_roll_pending_hold`'s own threshold,
    # exactly as the routine `roll_pending` line just above stays the only
    # thing shown.
    roll_pending_hold_line: str | None = None
    if roll_pending is not None:
        roll_pending_hold_line = describe_roll_pending_hold(
            roll_pending.describe(),
            age_seconds=max(0.0, time.time() - roll_pending.set_at),
            holders=running_entry_keys(entries_from_rows(rows)),
        )

    if output_json:
        click.echo(
            _json.dumps(
                {
                    "total": len(rows),
                    "counts": counts,
                    "alert": alert,
                    # #3413: how long the CURRENT alert reason has held,
                    # unbroken — `None` when there is no alert, or the
                    # alert is the synthetic #2944 wait-check (always fresh,
                    # never latched, so it has nothing to measure).
                    "alert_age_seconds": alert_age_seconds,
                    # #1757: typed, so a client (or a test) reads the gate
                    # without parsing the rendered sentence back out.
                    "held": [
                        {
                            "key": e.key,
                            "reason": e.gate_reason,
                            "resume_when": e.resume_when,
                            "probes": e.hold_probes,
                            # #2186: typed, so a client reads what this gate
                            # holds without parsing the `[fleet-wide ...]`
                            # suffix back out of the rendered text.
                            "scope": e.hold_scope,
                        }
                        for e in held
                    ],
                    "roll_pending": (
                        roll_pending.to_dict() if roll_pending is not None else None
                    ),
                    # #4564: the same "launch held: ..." text the text
                    # branch below prints once the hold crosses its
                    # threshold — `None` below that threshold or with no
                    # marker at all.
                    "roll_pending_hold": roll_pending_hold_line,
                    # #4227: the master-row/riding-children render, one
                    # string per line exactly as the text branch below
                    # prints it — a native `TrancheRow` is not a
                    # `QueueEntry`, so it is otherwise entirely absent from
                    # this payload's `counts`/`rows`.
                    "tranche_rows": tranche_lines,
                    # #4245 part 7: the identical one-string-per-line render
                    # for every currently-riding ride-along member, exactly
                    # as the text branch below prints it.
                    "ride_along_members": ride_along_lines,
                    # #4228: the same `PaceDecision` a tick scales its own
                    # concurrency by (`coord.drive_queue.
                    # pace_adjusted_max_parallel`) — typed, so a client
                    # reads the status/target/actual/mode without parsing
                    # the text line below back out.
                    "pace": pace_decision.to_dict(),
                }
            )
        )
        return

    if not rows:
        click.echo("drive queue: empty")
    else:
        ordered = [s for s in _STATE_ORDER if counts.get(s)]
        ordered += sorted(s for s in counts if s not in _STATE_ORDER)
        click.echo(
            "drive queue: " + " · ".join(f"{counts[s]} {s}" for s in ordered)
        )
    # #4227: printed right after the ordinary queue counts, above the
    # HELD/alert blocks below — a tranche row is queue state in its own
    # right, not an annotation on something else already printed.
    for line in tranche_lines:
        click.echo(line)
    # #4245 part 7: same placement logic as the tranche block above — a
    # riding ride-along member is queue state in its own right too.
    for line in ride_along_lines:
        click.echo(line)
    # #4228: same placement logic — the account's own spend pace is a
    # standing fact about this tick's own capacity/mode decisions, not a
    # footnote on the alert below.
    from coord.usage_limits import format_pace_decision  # noqa: PLC0415

    click.echo(format_pace_decision(pace_decision))
    # The gate goes ABOVE the alert: "HELD" is the state, the alert is the
    # note about it, and an operator scanning the first line must not have to
    # read three more to learn the queue has stopped.
    for entry in held:
        click.echo(f"HELD — {entry.gate_reason}")
        for line in _hold_lines(entry):
            click.echo(line)
        click.echo("      release with: coord drive-queue resume")
    if roll_pending is not None:
        # #2587: deliberately its OWN line, not folded into `alert:` below —
        # this is a benign, self-clearing, EXPECTED state ("the fleet is
        # about to upgrade itself"), not an anomaly needing operator action,
        # and #2587 is explicit that a held-for-a-roll queue must never read
        # as broken.
        age = max(0.0, time.time() - roll_pending.set_at)
        click.echo(
            f"{roll_pending.describe()} — set {age:.0f}s ago, "
            f"{roll_pending.deferrals}/{roll_pending.max_deferrals} deferrals, "
            f"launches nothing until the queue empties out or "
            f"{max(0.0, roll_pending.ttl_seconds - age):.0f}s pass"
        )
        if roll_pending_hold_line is not None:
            # #4564: unlike the line just above, THIS one is an incident —
            # the hold has gone on long enough that continuing to wait on
            # it silently is itself the wrong call. See `describe_
            # roll_pending_hold`'s own docstring for the threshold and the
            # incident it closes.
            click.echo(roll_pending_hold_line)
    if alert is not None:
        click.echo(f"alert: {alert.get('reason') or ''}")
        if alert_age_seconds is not None:
            # #3413: bare text reads as current state even when it is a
            # tick's stale, unbroken-since-last-time finding — see this
            # block's own comment above `alert_age_seconds` for the
            # incident this closes.
            click.echo(
                f"  (this exact reason has held {_age_str(alert_age_seconds)} "
                "straight — if that is longer than "
                f"~{_age_str(PRODUCTION_TICK_INTERVAL_HINT_SECONDS)} "
                "(production's tick cadence, "
                "deploy/coord-drive-queue.timer), distrust it and "
                "cross-check with `coord drive-queue tick --dry-run`)"
            )
        for detail in (alert.get("gate_readings") or "").split(" | "):
            if detail:
                click.echo(f"  {detail}")
    else:
        click.echo("alert: (none)")


@drive_queue_group.command("cancel-roll")
@click.option("--json", "output_json", is_flag=True, default=False,
              help="Emit the cancelled marker (and any cordons cleared with it) as JSON.")
def drive_queue_cancel_roll(output_json: bool) -> None:
    """Cancel a #2587 roll-pending marker so the queue resumes launching now.

    #2607: every OTHER queue-blocking state has an operator override — a
    held deploy gate has `coord drive-queue resume`, a release cordon has
    `coord release cordon --clear` — but the roll-pending marker had none.
    It is supposed to be self-bounding (a TTL / deferral ceiling —
    `RollPending.expired`), but a marker that keeps getting RE-ARMED before
    it ever expires never reaches that bound on its own (the defect #2607
    fixed at the write sites); this command is the escape hatch for while
    that marker is still live, and for any future case a re-arm loop is not
    yet ruled out for. Also clears any release cordon still open for the
    SAME target — the cordon a stalled `coord release propagate`/
    `nightly-window` run can leave behind — so cancelling actually frees the
    queue rather than trading one hold for another.

    Does NOT change the target: the next `coord release propagate`/
    `nightly-window` run re-arms a marker from scratch if the fleet is still
    behind. This only stops the CURRENT wait.

    #2889: also resets the roll LEDGER (`RollLedger`) — the cumulative
    frozen-time bookkeeping a fresh marker's own arm now checks — so an
    operator clearing a stuck marker also clears whatever run-up of
    cumulative frozen time and fresh-arm history led to it, exactly the
    "operator intervenes" escape hatch item 1's cumulative bound requires.
    Reset unconditionally, even when there is no LIVE marker to cancel: a
    ledger can be `escalated` (refusing every fresh arm) with nothing
    currently pending — its last marker already expired and cleared on its
    own — and that state needs the SAME override.
    """
    from coord.machine_pause import clear_cordon, cordons as read_cordons  # noqa: PLC0415

    pending = read_roll_pending()
    ledger = read_roll_ledger()
    ledger_had_history = ledger.marker_count > 0 or ledger.cumulative_frozen_seconds > 0
    cleared_cordons: list[str] = []
    if pending is not None:
        try:
            active_cordons = read_cordons()
        except Exception:  # noqa: BLE001 — best-effort; the marker clear below is load-bearing
            active_cordons = {}
        for name, cordon in active_cordons.items():
            if getattr(cordon, "target_version", None) != pending.target_version:
                continue
            try:
                if clear_cordon(name):
                    cleared_cordons.append(name)
            except Exception:  # noqa: BLE001 — best-effort; never block the marker clear on this
                pass
        clear_roll_pending()
    if ledger_had_history:
        reset_roll_ledger()

    if output_json:
        click.echo(
            _json.dumps(
                {
                    "cancelled": pending.to_dict() if pending is not None else None,
                    "cleared_cordons": sorted(cleared_cordons),
                    "ledger_reset": ledger.to_dict() if ledger_had_history else None,
                },
                sort_keys=True,
            )
        )
        return

    if pending is None and not ledger_had_history:
        click.echo("no roll-pending marker to cancel — the queue is not held for a roll")
        return
    if pending is not None:
        click.echo(
            f"cancelled {pending.describe()} — the drive-queue tick resumes "
            "launching immediately"
        )
    else:
        click.echo(
            "no roll-pending marker to cancel, but the roll ledger had "
            f"{ledger.cumulative_frozen_seconds:.0f}s cumulative frozen time "
            f"across {ledger.marker_count} marker generation(s)"
        )
    if cleared_cordons:
        click.echo(
            "also cleared cordon(s) still open for this target: "
            + ", ".join(sorted(cleared_cordons))
        )
    if ledger_had_history:
        click.echo(
            "also reset the #2889 roll ledger "
            f"({ledger.cumulative_frozen_seconds:.0f}s cumulative frozen time / "
            f"{ledger.marker_count} marker generation(s)) — a fresh arm is no "
            "longer refused for having run up that history"
        )
    if pending is not None:
        click.echo(
            "note: this only stops the current wait — the next `coord release "
            "propagate`/`nightly-window` run re-arms a fresh marker if the "
            "fleet is still behind"
        )


# ── block-log (#2235 Phase 0) ────────────────────────────────────────────────


def _episode_line(item: Mapping[str, Any]) -> str:
    """One episode, one line, ordered so the interesting column is first.

    ``stated`` and ``cause`` sit adjacent on purpose: #2235's whole finding is
    that they disagree five times out of seven, and a render that separates
    them makes the reader hold both in their head to notice.
    """
    key = str(item.get("key") or "?")
    state = str(item.get("state") or "?")
    stated = " ".join(str(item.get("stated_reason") or "(none)").split())
    if len(stated) > 90:
        stated = stated[:87] + "..."
    # #2540: whatever `coord drive-queue log-intervention` has recorded
    # against this episode, open or resolved — rendered the same way in
    # both branches below so an operator sees it whether the entry is still
    # stalled (they logged it live) or already closed (they logged it after).
    intervened = ", ".join(str(c) for c in (item.get("intervention_categories") or []))
    if not item.get("resolved"):
        line = f"{key:<28} {state:<8} STILL STALLED  stated: {stated}"
        if intervened:
            line += f"\n{'':<28} {'':<8}               intervened: {intervened}"
        # #2276 Phase 1.  An open episode used to have nothing in the `cause`
        # column at all — `summarize` bucketed it as `(unresolved)`. When the
        # diagnostician has been round, it does, and the CONTRADICTS marker is
        # what makes #2235's five-of-seven finding legible at a glance instead
        # of requiring the reader to hold both strings in their head.
        cause = " ".join(str(item.get("true_cause") or "").split())
        if cause:
            flag = (
                "  ← CONTRADICTS the stated reason"
                if item.get("diagnosis_contradicts_stated")
                else ""
            )
            confidence = str(item.get("diagnosis_confidence") or "?")
            line += (
                f"\n{'':<28} {'':<8}               cause:  {cause}"
                f"\n{'':<28} {'':<8}               "
                f"(diagnosed, confidence {confidence}){flag}"
            )
        return line
    mark = "HUMAN" if item.get("human_acted") else "auto "
    held = item.get("stalled_seconds")
    age = _age_str(float(held)) if held is not None else "?"
    cause = " ".join(str(item.get("true_cause") or "").split())
    line = (
        f"{key:<28} {state:<8} {mark} {age:>6}  stated: {stated}\n"
        f"{'':<28} {'':<8}              cause:  {cause}"
    )
    if intervened:
        # `cause` is still the auto mechanism's own account of what flipped
        # the state (#2540 never rewrites it) — this line is the separate,
        # explicit claim that a human was ALSO in the loop.
        line += f"\n{'':<28} {'':<8}              logged: {intervened}"
    return line


@drive_queue_group.command("block-log")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit episodes + summary as JSON.")
@click.option(
    "--days",
    type=float,
    default=14.0,
    show_default=True,
    help=(
        "Only episodes that STARTED within this many days. The default is "
        "#2235's own window — Phase 1's scope is gated on two weeks of this "
        "log, so two weeks is what the default report shows."
    ),
)
@_CONFIG_OPTION
def drive_queue_block_log(output_json: bool, days: float, config_path: Path) -> None:
    """Every stall this host recorded: stated reason vs. true cause (#2235).

    Phase 0 of the queue-rescue plan, and *only* Phase 0. Each `blocked`/
    `parked` transition is recorded as it happens, together with how the entry
    eventually got out, so the question "what actually stalls this queue, and
    how often did a human have to act?" is answered from two weeks of evidence
    rather than from one morning's triage.

    This command itself does not diagnose — it renders what other passes
    recorded. For a *resolved* episode, `cause` is still derived from the
    release the queue itself performed (a #2230 gate-clear, a #1891 CI
    resume, an operator's `remove`), never from a live re-check. For a
    still-open episode, `cause` may instead be a Phase 1 (#2276) live
    re-check's verdict — `coord drive-queue diagnose` or the notifier tick's
    `diagnose_pass` recorded it as a `diagnosis` event, and `_episode_line`
    renders it with a `(diagnosed, confidence ...)` tag so it reads distinct
    from a resolution-derived cause.

    Read the two summary numbers together: `human_acted` is the count #2235
    wants to see fall, but a queue that stops needing interventions by leaving
    everything stalled forever shows up as `open` climbing, not as success.
    `repeats` is the tripwire — the same repo stalling on the same stated
    reason twice is a bug report, not a rescue.

    `human_acted` folds in both how it always could tell (an operator's
    `remove`, a Gate-A sign-off) and #2540's `coord drive-queue
    log-intervention` records — the ones logged are called out separately in
    the summary line, because that count is the only one with an actual paper
    trail behind it (see `human_acted_logged` / `_episode_line`'s `logged:`
    row). It is still not a ceiling: an intervention nobody ran
    `log-intervention` for is invisible to this command by construction.
    """
    from coord.block_log import block_log_path, episodes, read_events, summarize  # noqa: PLC0415

    since = time.time() - days * 86400.0 if days > 0 else None
    events = read_events(since=since)
    items = episodes(events)
    stats = summarize(items)

    if output_json:
        click.echo(
            _json.dumps(
                {
                    "path": str(block_log_path()),
                    "days": days,
                    "summary": stats,
                    "episodes": items,
                }
            )
        )
        return

    if not items:
        click.echo(
            f"no stalls recorded in the last {days:g}d "
            f"({block_log_path()})"
        )
        return
    for item in items:
        click.echo(_episode_line(item))
    click.echo("")
    # #2540: call out how many of `human_acted` are backed by an actual
    # `log-intervention` record, but only when there is one to show — the
    # base sentence stays exactly what it always was otherwise, so a fleet
    # that has never run the new command reads no different than before.
    logged = stats.get("human_acted_logged") or 0
    human_note = f" ({logged} logged)" if logged else ""
    click.echo(
        f"{stats['episodes']} stall(s) in {days:g}d — "
        f"{stats['human_acted']} needed a human{human_note} · "
        f"{stats['auto_released']} released themselves · "
        f"{stats['open']} still stalled"
    )
    if stats["repeat_causes"]:
        click.echo("repeats (a repeat is a bug report, not a success):")
        for label, count in sorted(
            stats["repeat_causes"].items(), key=lambda kv: (-kv[1], kv[0])
        ):
            click.echo(f"  {count}× {label}")
    for line in _diagnosis_summary_lines(stats.get("diagnosis") or {}):
        click.echo(line)


def _diagnosis_summary_lines(diag: Mapping[str, Any]) -> list[str]:
    """#2276's success criterion, rendered as a measurement.

    The disagreement rate is printed as ``(not yet measurable)`` rather than
    ``0%`` until something scorable has resolved, because #2276 is explicit
    that the number must be *measured, not assumed* — and "0% wrong out of
    nothing" is the most flattering way there is to assume it.
    """
    if not diag.get("diagnosed"):
        return []
    lines = [
        f"diagnosed {diag['diagnosed']} stall(s) — "
        f"{diag.get('contradicted_stated_reason', 0)} contradicted the stated reason"
    ]
    rate = diag.get("disagreement_rate")
    scored = f"{diag.get('agreed', 0)} agreed · {diag.get('disagreed', 0)} disagreed"
    tail = (
        f"{rate * 100:.0f}% disagreement"
        if rate is not None
        else "disagreement rate: (not yet measurable — nothing scorable has resolved)"
    )
    lines.append(f"  vs. how they actually resolved: {scored} — {tail}")
    lines.append(
        f"  {diag.get('abstained', 0)} abstained (said unknown, which is not a "
        f"failure) · {diag.get('undecided', 0)} unscorable"
    )
    return lines


# ── diagnose (#2276 Phase 1) ─────────────────────────────────────────────────


def _diagnosis_lines(diagnosis: Any) -> list[str]:
    """One diagnosis, rendered.  ``stated`` and ``cause`` adjacent, as ever."""
    flag = " ← CONTRADICTS the stated reason" if diagnosis.contradicts_stated else ""
    trigger = f"  (triggered by: {diagnosis.trigger})" if diagnosis.trigger else ""
    lines = [
        f"{diagnosis.key} [{diagnosis.state}]{trigger}",
        f"  stated: {' '.join((diagnosis.stated_reason or '(none)').split())}",
        f"  cause:  {diagnosis.cause} (confidence {diagnosis.confidence}){flag}",
    ]
    if diagnosis.abstained:
        lines.append(
            "          unknown is a verdict, not a failure — the evidence "
            "below was too thin to name a cause"
        )
    lines.append("  evidence:")
    lines.extend(f"    - {line}" for line in diagnosis.evidence)
    return lines


@drive_queue_group.command("diagnose")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit diagnoses as JSON.")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Derive and print, but do not append the diagnosis to the block log.",
)
@_CONFIG_OPTION
def drive_queue_diagnose(output_json: bool, dry_run: bool, config_path: Path) -> None:
    """Re-derive the REAL blocker of every still-stalled entry (#2276 Phase 1).

    Read-only. It runs no `coord merge`, dispatches nothing, and writes nothing
    to the board or the queue — its single output is a `diagnosis` record in
    the Phase-0 block log, which no decision path reads.

    The queue's stated reason is an INPUT TO BE CONTRADICTED, never a starting
    hypothesis: #2235 found that five of seven overnight stalls named a symptom
    rather than a cause, so this asks GitHub, the live gate report and the
    agent's /health what is actually true right now, and only then checks
    whether the evidence still supports what the queue said.

    `unknown` is a first-class verdict. Thin evidence gets an abstention, not a
    guess — a confidently wrong cause is worse than no cause, because #2268's
    Phase 2 would inherit the confidence.

    It runs here, and in `coord serve`'s notifier tick, rather than as a
    dispatched worker: a diagnosis needs `gh`, and `gh` is denied to workers
    (#1483). The trigger in the daemon is #1632's own stall detector — there is
    deliberately no second definition of "stalled" anywhere in this path.

    That notifier-tick trigger only fires when `notifications.enabled` is
    true (`coord.notifier.service._tick` returns before `diagnose_pass` runs
    otherwise) — notifications are off by default in this repo, so on a
    fleet that has not turned them on, THIS command is the only live entry
    point into Phase 1.
    """
    from coord import block_log, queue_diagnose  # noqa: PLC0415
    from coord.board_service import is_remote  # noqa: PLC0415
    from coord.commands._common import _load_config  # noqa: PLC0415

    # #615/#906 guard: everything this command reads — the Phase-0 block log,
    # the queue rows, the board handed to GhLiveProbe — lives on the daemon
    # host, and the probes need `gh` (denied to workers, #1483). On a thin
    # client all three reads would be silently empty, so the "diagnosis"
    # would be a confident report about a queue that isn't there. Fail loud
    # instead (the exact #615 failure mode this audit exists to prevent).
    if is_remote():
        raise click.ClickException(
            "drive-queue diagnose reads the daemon host's block log, queue "
            "and board directly — run it there (a board_service-configured "
            "thin client would diagnose an empty queue)."
        )

    from coord.drive import list_drive_sessions  # noqa: PLC0415
    from coord.health.aggregate import local_fleet_health_block  # noqa: PLC0415
    from coord.state import build_board, list_drive_queue  # noqa: PLC0415

    config = _load_config(config_path)
    episodes = [
        ep for ep in block_log.episodes(block_log.read_events()) if not ep.get("resolved")
    ]
    entries = entries_from_rows(list_drive_queue())
    # #2276 review: without these two, `GhLiveProbe._health()` short-circuits
    # to `(None, None, [])` for every entry — `agent_reachable` and
    # `agent_has_session` are permanently unknown, which makes `dead-leg` and
    # `agent-unreachable` structurally unreachable verdicts from this command.
    # Same local-DB read `coord status` uses in host mode (status.py's own
    # `local_fleet_health_block` call) — no fresh /health round trip, just
    # the last tick's reported state; and the same `list_drive_sessions()`
    # this file already calls elsewhere (`_fetch_board_view`) for live tmux
    # session names.
    fleet_health = local_fleet_health_block([m.name for m in config.machines])
    live_sessions = frozenset(
        str(row["session_name"])
        for row in list_drive_sessions()
        if row.get("session_name")
    )
    probe = queue_diagnose.GhLiveProbe(
        config=config,
        board=build_board(),
        fleet_health=fleet_health,
        live_sessions=live_sessions,
        # #1870: that `list_drive_sessions()` above is a LOCAL tmux read, so
        # the probe has to know whose tmux it is. Without this an entry some
        # OTHER machine launched reads as "session absent" here and lands a
        # high-confidence `dead-leg` on a session that is very much alive —
        # the same trap `_reconcile_running` already sidesteps.
        local_host=_local_host_id(),
    )
    # `keys=None` — an operator asking directly wants every open episode
    # looked at, not just the ones the notifier happens to have raised this
    # minute. `limit=None` for the same reason, and because the per-pass cap
    # exists to protect `coord serve`'s 30 s tick, which this is not on: a cap
    # here would silently diagnose four of ten and print "4 diagnosed", which
    # reads as "that was all of them". The per-episode budget still applies,
    # so this cannot become a way to spend `gh` calls in a loop.
    diagnoses = queue_diagnose.run_pass(
        entries, episodes, probe=probe, keys=None, limit=None
    )

    if diagnoses and not dry_run:
        _record_block_log(
            [
                block_log.diagnosis_event(
                    key=d.key,
                    state=d.state,
                    stated_reason=d.stated_reason,
                    true_cause=d.true_cause,
                    cause=d.cause,
                    confidence=d.confidence,
                    evidence=d.evidence,
                    contradicts_stated=d.contradicts_stated,
                    trigger=d.trigger,
                    host=_local_host_id(),
                )
                for d in diagnoses
            ]
        )

    if output_json:
        click.echo(
            _json.dumps(
                {
                    "recorded": bool(diagnoses) and not dry_run,
                    "diagnoses": [
                        {
                            "key": d.key,
                            "state": d.state,
                            "stated_reason": d.stated_reason,
                            "cause": d.cause,
                            "true_cause": d.true_cause,
                            "confidence": d.confidence,
                            "evidence": list(d.evidence),
                            "contradicts_stated": d.contradicts_stated,
                            "trigger": d.trigger,
                        }
                        for d in diagnoses
                    ],
                }
            )
        )
        return

    if not diagnoses:
        click.echo(
            "nothing to diagnose: no open stall episode is both unexplained and "
            "still within its diagnosis budget"
        )
        return
    for diagnosis in diagnoses:
        for line in _diagnosis_lines(diagnosis):
            click.echo(line)
        click.echo("")
    contradicted = sum(1 for d in diagnoses if d.contradicts_stated)
    abstained = sum(1 for d in diagnoses if d.abstained)
    click.echo(
        f"{len(diagnoses)} diagnosed — {contradicted} contradicted the stated "
        f"reason · {abstained} abstained (unknown)"
    )
    click.echo(
        "nothing was mutated; read the outcome later with "
        "`coord drive-queue block-log`"
    )


# ── sweep (#3758) ────────────────────────────────────────────────────────────


@drive_queue_group.command("sweep")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit the sweep report as JSON.")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help=(
        "Classify and print; dispatch no auto-action/mechanical fix and "
        "persist/write/alert nothing. EXCEPTION (#3945): a `merged-partial` "
        "row still dispatches its own read-only `claude -p` plan leg (up to "
        "PLAN_LEG_TIMEOUT_SECONDS=20min) to render what it would propose — "
        "that leg edits nothing in the target repo, but it IS a real "
        "dispatch occupying a machine slot, unlike every other `--dry-run` "
        "path in this command."
    ),
)
@click.option(
    "--no-investigate",
    is_flag=True,
    default=False,
    help=(
        "Disarm the C1 investigate tier fleet-wide for this sweep, "
        "regardless of config (#3771) — rows that would have dispatched a "
        "fix-it leg fall back to the alert tier instead. The mechanical "
        "(C2/C3 allowlist) and alert (C4) tiers are unaffected."
    ),
)
@click.option(
    "--no-followthrough",
    is_flag=True,
    default=False,
    help=(
        "Disarm `merged-partial` follow-through fleet-wide for this "
        "sweep, regardless of any repo's own opt-in (#3945) — same kind "
        "of invocation-scoped kill switch `--no-investigate` is for the "
        "C1 tier. Every other row/tier is unaffected. Same effect as "
        "setting COORD_BOARD_DOCTOR_NO_FOLLOWTHROUGH for just this "
        "invocation."
    ),
)
@click.option(
    "--mechanical-only",
    is_flag=True,
    default=False,
    help=(
        "Restrict this sweep to the deterministic, pre-reviewed queue "
        "repairs (mark_done/clear_latch/merge/conflict_fix_redispatch/"
        "drive_queue_requeue/restage/drive_queue_add — "
        "coord.board_doctor_policy.mechanical_causes()) and drop every "
        "other row before it is even classified: no investigate-tier "
        "fix-it leg, no decomposition act, no `merged-partial` follow-"
        "through, no alert-tier escalation for a non-mechanical cause. "
        "Meant for a tight (sub-hourly) cadence alongside the full "
        "hourly sweep — see coord-board-doctor-fast.timer."
    ),
)
@click.option(
    "--relatedness-clusters",
    is_flag=True,
    default=False,
    help=(
        "Force this invocation's relatedness-cluster discovery sweep "
        "(#4435, coord.board_doctor.run_relatedness_cluster_sweep) ON "
        "regardless of `board_doctor.discover_relatedness_clusters` in "
        "coordinator.yml — a standalone, read-only pass that clusters "
        "open/unqueued/epic-less issues per configured repo and logs an "
        "advisory for any cluster confident enough to be worth filing an "
        "epic + `## Work order` for (never auto-filed). Suppressed "
        "automatically under `--mechanical-only`, same as every other "
        "non-mechanical pass here."
    ),
)
@_CONFIG_OPTION
def drive_queue_sweep(
    output_json: bool, dry_run: bool, no_investigate: bool, no_followthrough: bool,
    mechanical_only: bool, relatedness_clusters: bool, config_path: Path,
) -> None:
    """Board-doctor sweep: classify every stuck row, dispatch, record (#3758).

    This is the scheduled HARNESS #3745's epic asks for; it decides tier and
    dispatches but does not invent per-cause policy itself. For every stuck
    drive-queue or merge-queue row it classifies cause+tier via #2276 Phase 1
    (:mod:`coord.queue_diagnose`), hands auto-actionable causes to C2's
    allowlist and alert-only causes to C4's escalation path (both
    `coord.board_doctor_policy`, #2268). The allowlist names only the
    handful of causes with a known-safe, reviewed-in-advance fix — every
    other cause stays conservatively alert-tier — so an allowlisted cause's
    row gets its C3 action dispatched (board-mutating, within
    `SAFE_TIER_ACTIONS`) while everything else is recorded (or renewed) as a
    `drive_escalations` entry instead, and every decision is additionally
    logged with provenance in `board_meta`'s board-doctor log
    (`coord.state.board_doctor_decisions`), in the spirit of #1478's board
    comments.

    #3887 (#3875 ask A): the allowlist's mechanical actions include five
    queue repairs the sweep applies itself. Three go through the SAME
    closed #3881 investigator wrapper (`coord.board_doctor_permissions.
    dispatch_investigator_action`) a daemon-host investigator session
    would use via `coord drive-queue doctor-act` — `mark_done` (a PR
    merged out-of-band while the row sat running/blocked/waiting),
    `clear_latch` (a stale HUMAN_REQUIRED latch whose approval is already
    bound to the current branch content), and `merge` (a PENDING row
    that already reads green/approved/mergeable but the ordinary merge
    tick keeps missing). The fourth, `conflict_fix_redispatch`, is a
    sweep-only primitive pairing with #3871's own completion-time
    redispatch for a conflict-fix that completed clean but never moved the
    branch. #3901 (#3887 case 4's remainder) adds a fifth: `drive_queue_
    requeue` of a frozen `blocked`/`parked` row whose `--after` block cause
    no longer holds (`coord.board_doctor_policy._requeue_after_prereqs_
    landed`) — through the same investigator wrapper as the first three.
    Every one of these re-reads live state immediately before acting and
    audits with `actor="sweep"`, never `"board_doctor_investigator"` — the
    same precondition a human-attended `doctor-act` invocation gets, just
    applied without spending an investigator slot.

    A row stuck on the SAME cause for `coord.board_doctor.CONVERGENCE_LIMIT`
    (default 3) consecutive sweeps stops being re-acted on and falls back
    to the alert tier instead of auto-action looping forever. Escalating
    never means going silent afterward: a still-unresolved cause keeps
    getting re-alerted on an exponential backoff
    (`coord.state.BOARD_DOCTOR_BACKOFF_INITIAL_HOURS` doubling each firing
    up to `BOARD_DOCTOR_BACKOFF_CAP_HOURS`) rather than alerting once and
    then being ignored forever. `--dry-run` classifies and prints but
    mutates no convergence counter and dispatches no auto-action/mechanical
    fix — a sweep run right after a dry run sees exactly what the dry run
    saw for those rows. The one exception (#3945): a `merged-partial` row
    still dispatches its own read-only plan leg under `--dry-run` (it edits
    nothing in the target repo, but it IS a real `claude -p` leg occupying
    a machine slot for up to 20 minutes) so the rendered plan can be
    printed; writing the follow-ups/closing the issue is what `--dry-run`
    actually suppresses for that row.

    Meant to run on a schedule (`coord/deploy/coord-board-doctor.timer`,
    shipped disabled by default) as well as by hand; same `is_remote()`
    guard as `drive-queue diagnose`, for the same reason — the queues, the
    block log and `gh` all live on the daemon host.

    The C1 investigate tier (dispatching a fix-it leg rather than just an
    allowlisted mechanical action) is strictly more powerful than the rest
    of the sweep, so it is off unless BOTH `--dry-run` is dropped AND the
    target repo opts in via `repos[].board_doctor.investigate` in
    `coordinator.yml` (#3771). `--no-investigate` disarms that tier
    fleet-wide for this invocation regardless of any repo's opt-in, same as
    setting `board_doctor.investigate: false` at the top of
    `coordinator.yml` would for every future sweep — the mechanical and
    alert tiers keep running either way.

    `merged-partial` rows are resolved by a separate pass alongside the
    tier loop above, never through it (see `run_sweep`'s docstring).
    `--no-followthrough` disarms that pass fleet-wide for this invocation
    regardless of any repo's own `repos[].board_doctor.followthrough`
    opt-in — the same kind of kill switch `--no-investigate` is for the
    C1 tier.

    There is no `--no-finish` here: the finisher tier (Trigger A,
    #3835/#3837) fires off `coord.auto_loop.process_review_completion` at
    review-completion time, never from this sweep's own dispatch loop, so a
    kill switch scoped to this command would disarm nothing it does. Use
    `coord fix <REVIEW_ID> --no-finish` instead — that IS the call site
    where Trigger A fires.

    `--mechanical-only` narrows a single invocation to just the
    deterministic mechanical repairs (`coord.board_doctor.run_sweep`'s
    own `mechanical_causes` parameter) — a row outside that set is
    dropped before classification, so it is never auto-dispatched,
    never investigate-dispatched, never alerted on and never counted
    toward that row's own convergence/backoff clock by THIS invocation;
    only a full (non-`--mechanical-only`) sweep's absence check may ever
    treat a row as resolved. This is the shape a tight, sub-hourly
    cadence runs safely alongside the full hourly sweep: cheap, narrow,
    side-effect-bounded to the handful of causes `coord.
    board_doctor_policy.mechanical_causes()` names.

    #4435: the relatedness-cluster discovery pass is OFF by default (it
    pays for one fresh `gh issue list` per configured repo on top of the
    rest of this sweep) and never touches a drive-queue/merge-queue row
    at all — it scans every configured repo's own open, unqueued,
    epic-less issues directly and alerts on any cluster confident enough
    to be worth bundling into one epic. It reaches production two ways:
    set `board_doctor.discover_relatedness_clusters: true` in
    `coordinator.yml` so every scheduled sweep picks it up, or pass
    `--relatedness-clusters` to force it on for just this invocation
    (overriding config either way). `--mechanical-only` always suppresses
    it, same as every other non-mechanical pass here.
    """
    from coord import board_doctor, board_doctor_followthrough, board_doctor_policy  # noqa: PLC0415
    from coord.board_service import is_remote  # noqa: PLC0415
    from coord.commands._common import _load_config  # noqa: PLC0415

    if is_remote():
        raise click.ClickException(
            "drive-queue sweep reads the daemon host's queues, board and "
            "block log directly — run it there (a board_service-configured "
            "thin client would sweep an empty queue)."
        )

    config = _load_config(config_path)

    env_overrides = {
        board_doctor_policy.NO_INVESTIGATE_ENV_VAR: no_investigate,
    }
    previous_values = {name: os.environ.get(name) for name in env_overrides}
    for name, set_it in env_overrides.items():
        if set_it:
            os.environ[name] = "1"
    try:
        report = board_doctor.run_sweep(
            config=config,
            tier_of=board_doctor_policy.policy_tier_of,
            auto_dispatchers=board_doctor_policy.AUTO_DISPATCHERS,
            alert_dispatcher=board_doctor_policy.escalation_alert_dispatcher,
            dry_run=dry_run,
            escalation_resolver=board_doctor_policy.dismiss_resolved_escalation,
            convergence_bypass=board_doctor_policy.CONVERGENCE_BYPASS_DISPATCHERS,
            followthrough=not no_followthrough,
            mechanical_causes=(
                board_doctor_policy.mechanical_causes() if mechanical_only else None
            ),
            discover_relatedness_clusters_sweep=(
                True if relatedness_clusters else None
            ),
        )
    finally:
        # Restore rather than blindly delete: a caller already running with
        # a kill switch set via the environment (e.g. a wrapper script)
        # must not have it cleared out from under it by an unrelated
        # `--no-investigate` sweep invocation in the same process.
        for name, set_it in env_overrides.items():
            if not set_it:
                continue
            previous = previous_values[name]
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous

    if output_json:
        click.echo(
            _json.dumps(
                {
                    "sweep_id": report.sweep_id,
                    "dry_run": report.dry_run,
                    "rows_observed": report.rows_observed,
                    "decisions": [
                        {
                            "queue": d.queue,
                            "key": d.key,
                            "cause": d.cause,
                            "tier": d.tier,
                            "action": d.action,
                            "count": d.count,
                            "escalated": d.escalated,
                        }
                        for d in report.decisions
                    ],
                    "followthrough": [
                        {
                            "repo": f.repo_name,
                            "issue": f.issue_number,
                            "action": f.action,
                            "follow_ups": list(f.follow_ups),
                            "follow_up_keys": {
                                str(k): v for k, v in f.follow_up_keys.items()
                            },
                            "reasons": list(f.reasons),
                            "rendered_plan": f.rendered_plan,
                        }
                        for f in report.followthrough
                    ],
                    "refile": [
                        {
                            "repo": f.repo_name,
                            "issue": f.issue_number,
                            "action": f.action,
                            "follow_ups": list(f.follow_ups),
                            "follow_up_keys": {
                                str(k): v for k, v in f.follow_up_keys.items()
                            },
                            "reasons": list(f.reasons),
                            "rendered_plan": f.rendered_plan,
                        }
                        for f in report.refile
                    ],
                    "refile_closed": list(report.refile_closed),
                    "dropped_predicted_after_edges": list(
                        report.dropped_predicted_after_edges
                    ),
                    "conflict_fix_ceiling_pending": list(
                        report.conflict_fix_ceiling_pending
                    ),
                    "config_drift_fix": list(report.config_drift_fix),
                    "already_done_verify": list(report.already_done_verify),
                    "duplicate_verify": list(report.duplicate_verify),
                    "pending_upstream_gap_verify": list(
                        report.pending_upstream_gap_verify
                    ),
                }
            )
        )
        return

    if (
        not report.decisions
        and not report.followthrough
        and not report.refile
        and not report.refile_closed
        and not report.dropped_predicted_after_edges
        and not report.conflict_fix_ceiling_pending
        and not report.config_drift_fix
        and not report.already_done_verify
        and not report.duplicate_verify
        and not report.pending_upstream_gap_verify
    ):
        if mechanical_only:
            # #4027 review: this invocation deliberately dropped every
            # non-mechanical row before classification (see
            # `--mechanical-only`'s own help text above) — a plain "nothing
            # stuck" here would claim a health verdict this walk never
            # actually observed. A stuck-but-non-mechanical row may well
            # exist right now; only a full (non-`--mechanical-only`) sweep
            # can say otherwise.
            click.echo(
                "nothing stuck among the mechanical-only causes observed "
                "this pass (coord.board_doctor_policy.mechanical_causes()) "
                "— a full sweep without --mechanical-only is the only one "
                "that can say the board overall has nothing stuck"
            )
        else:
            click.echo(
                "nothing stuck: no drive-queue, merge-queue, or baseline-red row "
                "was observed"
            )
        return
    for d in report.decisions:
        escalated = " (escalated)" if d.escalated else ""
        click.echo(
            f"{d.queue}:{d.key} cause={d.cause} tier={d.tier} "
            f"action={d.action} count={d.count}{escalated}"
        )
    # #3945: `merged-partial` follow-through runs its own plan-leg/write
    # pipeline outside the tier loop above (see `run_sweep`'s docstring),
    # so it is reported separately rather than as a `Decision` row.
    # `--dry-run` prints exactly `render_plan()`'s rendering of what the
    # plan leg proposed — the #3864 acceptance item this closes — and
    # writes nothing, same guarantee the rest of this command gives.
    for f in report.followthrough:
        click.echo(f"\ndrive-queue:{f.repo_name}#{f.issue_number} merged-partial follow-through:")
        click.echo(f"  action={f.action}")
        if f.rendered_plan:
            for line in f.rendered_plan.splitlines():
                click.echo(f"  {line}")
        # `follow_up_keys` over `follow_ups` when both are populated: it
        # covers a resumed attempt's reused child issues and an
        # `already_covered_by` dedupe too, not just one freshly created
        # THIS run. Falls back to `follow_ups` so a caller that only sets
        # that list (every real `run_followthrough` call sets both) still
        # prints.
        filed_numbers = list(f.follow_up_keys.values()) or list(f.follow_ups)
        if f.action == board_doctor_followthrough.ACTION_FILED and filed_numbers:
            click.echo(
                "  filed: " + ", ".join(f"#{n}" for n in filed_numbers)
            )
        for reason in f.reasons:
            click.echo(f"  reason: {reason}")
    # #4038: `branch-merged-guard` auto-refile runs its own plan-leg/write
    # pipeline too, same "not a Decision row" shape as the follow-through
    # block above — reported in its own section rather than folded into
    # it, since the two causes resolve differently (step 4's deferred
    # close has no `merged-partial` analogue).
    for f in report.refile:
        click.echo(f"\ndrive-queue:{f.repo_name}#{f.issue_number} branch-merged-guard auto-refile:")
        click.echo(f"  action={f.action}")
        if f.rendered_plan:
            for line in f.rendered_plan.splitlines():
                click.echo(f"  {line}")
        filed_numbers = list(f.follow_up_keys.values()) or list(f.follow_ups)
        if f.action == board_doctor_followthrough.ACTION_REFILE_FILED and filed_numbers:
            click.echo(
                "  refiled as: " + ", ".join(f"#{n}" for n in filed_numbers)
            )
        for reason in f.reasons:
            click.echo(f"  reason: {reason}")
    if report.refile_closed:
        click.echo("\nrefile(s) superseded this round (replacement observed closed):")
        for outcome in report.refile_closed:
            click.echo(
                f"  {outcome.get('key')} -> #{outcome.get('refile_issue')} "
                f"({outcome.get('action')})"
            )
    # Its own section, independent of the tier loop and the follow-through
    # pass above: a dropped predicted `after=` edge is neither a `Decision`
    # nor a `Disposition`, and may be the ONLY thing this round touched —
    # the early "nothing stuck" return above already accounts for that.
    if report.dropped_predicted_after_edges:
        click.echo("\ndropped predicted after= edge(s):")
        for note in report.dropped_predicted_after_edges:
            click.echo(f"  {note}")
    # #4036: a ceiling-blocked drive-queue row diagnosed `CAUSE_CI_PENDING`
    # is resolved by its own requeue-after-conflict-fix pass rather than
    # the tier/`Decision` loop above — its own section, same "may be the
    # ONLY thing this round touched" shape as *dropped_predicted_after_edges*.
    if report.conflict_fix_ceiling_pending:
        click.echo("\nconflict-fix ceiling-pending row(s):")
        for outcome in report.conflict_fix_ceiling_pending:
            click.echo(
                f"  {outcome.get('repo')}#{outcome.get('issue')} "
                f"requeued={outcome.get('requeued')}: {outcome.get('detail')}"
            )
    # #4048: a `config-drift` row with its repo opted into
    # `board_doctor.config_drift_autofix` is resolved by its own
    # apply/refund/requeue pass rather than the tier/`Decision` loop
    # above — its own section, same "may be the ONLY thing this round
    # touched" shape as *conflict_fix_ceiling_pending* above.
    if report.config_drift_fix:
        click.echo("\nconfig-drift autofix row(s):")
        for outcome in report.config_drift_fix:
            click.echo(
                f"  {outcome.get('repo')}#{outcome.get('issue')} "
                f"applied={outcome.get('applied')} "
                f"requeued={outcome.get('requeued')} "
                f"refunded={outcome.get('refunded')}: {outcome.get('detail')}"
            )
    # #4261: an already-done premise refusal that board-doctor independently
    # re-verified — closed (or, under --dry-run, would-close) rather than
    # the tier/`Decision` loop's plain alert, same "own section, may be the
    # ONLY thing this round touched" shape as *config_drift_fix* above.
    if report.already_done_verify:
        click.echo("\nalready-done premise refusal(s) verified:")
        for outcome in report.already_done_verify:
            click.echo(
                f"  {outcome.get('repo')}#{outcome.get('issue')} "
                f"action={outcome.get('action')}: {outcome.get('detail')}"
            )
    # #4482: the duplicate-citation sibling of *already_done_verify* above --
    # same "own section, may be the ONLY thing this round touched" shape.
    if report.duplicate_verify:
        click.echo("\nduplicate-citing premise refusal(s) verified:")
        for outcome in report.duplicate_verify:
            click.echo(
                f"  {outcome.get('repo')}#{outcome.get('issue')} "
                f"action={outcome.get('action')}: {outcome.get('detail')}"
            )
    # #4481: a previously-filed, unverified `BLOCKED_ON_UPSTREAM` gap
    # board-doctor re-checked this round — confirmed (queued) or refuted
    # (closed, dependent's `after=` edge released) rather than left
    # stranding its dependent forever, same "own section" shape as
    # *already_done_verify*/*duplicate_verify* above.
    if report.pending_upstream_gap_verify:
        click.echo("\npending upstream-gap verification(s):")
        for outcome in report.pending_upstream_gap_verify:
            click.echo(
                f"  {outcome.get('repo')}#{outcome.get('issue')} "
                f"(blocking {outcome.get('downstream_repo')}#{outcome.get('downstream_issue')}) "
                f"action={outcome.get('action')}: {outcome.get('detail')}"
            )
    if dry_run:
        if report.followthrough or report.refile:
            click.echo(
                "--dry-run: no auto-action/mechanical fix was dispatched and no "
                "convergence state was persisted; the merged-partial/refile "
                "row(s) above still dispatched a real, read-only plan leg to "
                "render their plan — nothing was written to GitHub"
            )
        else:
            click.echo("--dry-run: nothing was dispatched and no convergence state was persisted")
    elif (
        report.decisions
        or report.followthrough
        or report.refile
        or report.refile_closed
        or report.conflict_fix_ceiling_pending
        or report.config_drift_fix
        or report.already_done_verify
        or report.duplicate_verify
        or report.pending_upstream_gap_verify
    ):
        click.echo(
            f"{report.rows_observed} row(s) observed and decided — read the log later with "
            "`coord drive-queue doctor-log`"
        )


# ── doctor act (#3881) ────────────────────────────────────────────────────────


@drive_queue_group.command("doctor-act")
@click.argument("action")
@click.argument("repo")
@click.argument("issue", type=int)
@click.option(
    "--reason",
    required=True,
    help="Why this action is being taken now — audited verbatim alongside the action.",
)
@click.option(
    "--review-assignment-id",
    default=None,
    help=(
        "bounce: the review assignment id whose request-changes verdict to "
        "bounce. raise_budget: the review assignment id to re-derive "
        "request-changes-with-findings eligibility from, live."
    ),
)
@click.option(
    "--sibling-repo",
    default=None,
    help="integration_fix: the repo whose own issue is the broken base/integration fix.",
)
@click.option(
    "--sibling-issue",
    type=int,
    default=None,
    help="integration_fix: the sibling issue number to dispatch a fix-it leg against.",
)
@click.option(
    "--cause",
    default="",
    help="integration_fix: the diagnosed cause, carried into the dispatched leg's briefing.",
)
@click.option(
    "--evidence",
    multiple=True,
    help="integration_fix: one line of supporting evidence (repeatable).",
)
@click.option("--stage", default=None, help="restage: 'test' or 'review'.")
@click.option(
    "--increment",
    type=int,
    default=2,
    show_default=True,
    help="raise_budget: how many fix rounds to add to the current ceiling.",
)
@_CONFIG_OPTION
def drive_queue_doctor_act(
    action: str,
    repo: str,
    issue: int,
    reason: str,
    review_assignment_id: str | None,
    sibling_repo: str | None,
    sibling_issue: int | None,
    cause: str,
    evidence: tuple[str, ...],
    stage: str | None,
    increment: int,
    config_path: Path,
) -> None:
    """The ONE audited, precondition-checked action a daemon-host
    investigator session may take against a stuck row (#3881).

    *action* is one of ``coord.board_doctor_permissions.INVESTIGATOR_
    ACTIONS`` — ``requeue``, ``raise_budget``, ``bounce``,
    ``integration_fix``, ``restage``, ``clear_latch``, ``merge``, or
    ``mark_done``. Every one of them re-reads live board/GitHub/merge-queue
    state immediately before acting, refuses (prints and exits 0, never an
    exception) when its own precondition no longer holds, and writes an
    audit row either way — see `coord.board_doctor_permissions` for each
    verb's exact precondition. This command is the ONLY way an unattended
    investigator session reaches any of them: it never runs
    `--dangerously-skip-permissions`, and the handlers behind it have no
    code path to `--force-merge`, `--override-human-required`, a sealed
    suite, an issue close/retitle/rescope, credentials, or
    `coordinator.yml`.

    Daemon-host only, same as `drive-queue sweep`/`diagnose` — the queues,
    board and merge queue all live there; a thin client would act on an
    empty local copy.
    """
    from coord.board_doctor_permissions import (  # noqa: PLC0415
        INVESTIGATOR_ACTIONS,
        dispatch_investigator_action,
    )
    from coord.board_service import is_remote  # noqa: PLC0415
    from coord.commands._common import _load_config  # noqa: PLC0415

    if is_remote():
        raise click.ClickException(
            "drive-queue doctor-act mutates the daemon host's queues, board "
            "and merge queue directly — run it there (a board_service-"
            "configured thin client would act on an empty local copy)."
        )
    if action not in INVESTIGATOR_ACTIONS:
        raise click.ClickException(
            f"unknown action {action!r} — must be one of "
            f"{sorted(INVESTIGATOR_ACTIONS)!r}"
        )

    config = _load_config(config_path)
    from coord.state import build_board  # noqa: PLC0415

    board = build_board()

    if action == "requeue":
        result = dispatch_investigator_action("requeue", repo, issue, board, reason=reason)
    elif action == "raise_budget":
        from coord import github_ops as gh_ops  # noqa: PLC0415

        result = dispatch_investigator_action(
            "raise_budget",
            repo,
            issue,
            board,
            config,
            gh_ops,
            review_assignment_id=review_assignment_id,
            reason=reason,
            increment=increment,
        )
    elif action == "bounce":
        if not review_assignment_id:
            raise click.ClickException("bounce requires --review-assignment-id")
        result = dispatch_investigator_action(
            "bounce", repo, issue, review_assignment_id, board, config, reason=reason,
        )
    elif action == "integration_fix":
        if not sibling_repo or sibling_issue is None:
            raise click.ClickException(
                "integration_fix requires --sibling-repo and --sibling-issue"
            )
        result = dispatch_investigator_action(
            "integration_fix",
            repo,
            issue,
            board,
            config,
            sibling_repo=sibling_repo,
            sibling_issue=sibling_issue,
            cause=cause,
            evidence=tuple(evidence),
            reason=reason,
        )
    elif action == "restage":
        if stage not in ("test", "review"):
            raise click.ClickException("restage requires --stage test|review")
        result = dispatch_investigator_action(
            "restage", repo, issue, board, config, stage=stage, reason=reason,
        )
    elif action in ("clear_latch", "merge"):
        from coord import github_ops as gh_ops  # noqa: PLC0415

        result = dispatch_investigator_action(
            action, repo, issue, board, config, gh_ops, reason=reason,
        )
    elif action == "mark_done":
        result = dispatch_investigator_action(
            "mark_done", repo, issue, board, config, reason=reason,
        )
    else:  # pragma: no cover — INVESTIGATOR_ACTIONS checked above
        raise click.ClickException(f"unhandled action {action!r}")

    click.echo(f"{action} {repo}#{issue}: acted={result['acted']} — {result['detail']}")


# ── doctor-log ───────────────────────────────────────────────────────────────


def _doctor_log_window_label(since_days: float) -> str:
    """Render ``--since`` for a log line — ``"0"`` means no limit, not a
    zero-day window, so it gets its own word rather than a misleading
    ``"0d"``."""
    return "all time" if since_days <= 0 else f"{since_days:g}d"


def _doctor_log_line(entry: Mapping[str, Any]) -> str:
    outcome = entry.get("outcome")
    outcome_suffix = f" outcome={outcome}" if outcome else ""
    line = (
        f"{entry.get('recorded_at', '?')}  {entry.get('queue', '?')}:{entry.get('key', '?')} "
        f"cause={entry.get('cause', '?')} action={entry.get('action', '?')}{outcome_suffix}"
    )
    if entry.get("action") == "alert":
        reason = _doctor_log_escalation_reason(entry)
        if reason:
            line += f" — {reason}"
    return line


def _doctor_log_escalation_reason(entry: Mapping[str, Any]) -> str | None:
    """The live `coord.state.drive_escalations` reason text for *entry*'s
    alert-tier row, when one is still on file for the same stage this
    entry's own queue maps to
    (`coord.board_doctor_policy._board_doctor_stage`).

    `coord.board_doctor_policy.escalation_alert_dispatcher`'s full
    diagnosis — cause with its confidence, evidence, what the doctor
    already tried, and 2-3 options each with a command — is filed into
    `drive_escalations`, not into the `board_doctor_decisions` row this
    function's caller otherwise renders unchanged; this is the one place
    `doctor-log` also reads that table, so the diagnosis reaches this
    surface instead of only the phone alert and the digest.

    Best-effort, read-only: an unparseable key, no escalation on file, a
    `coord.state` read failure, or a stage mismatch (a more specific
    escalation has since superseded this one) all return ``None`` — the
    plain ``cause=.../action=...`` line is still printed either way, this
    is enrichment, never a requirement.
    """
    parsed = parse_key(str(entry.get("key") or ""))
    if parsed is None:
        return None
    repo_name, issue_number = parsed
    try:
        from coord.board_doctor_policy import _board_doctor_stage  # noqa: PLC0415, SLF001
        from coord.state import get_drive_escalation  # noqa: PLC0415

        escalation = get_drive_escalation(repo_name, issue_number)
    except Exception:  # noqa: BLE001 — enrichment only, never blocks the log line
        return None
    if not escalation:
        return None
    if escalation.get("stage") != _board_doctor_stage(str(entry.get("queue") or "")):
        return None
    reason = str(escalation.get("reason") or "").strip()
    return reason or None


def _doctor_log_summary(
    entries: list[dict], *, since_days: float, repo: str | None, issue: int | None = None
) -> dict[str, Any]:
    """Aggregate a filtered :func:`coord.state.board_doctor_decisions` slice
    against the same window's block-log episodes, so an operator can read
    "what has the doctor fixed" next to "what did a human still have to do."

    ``rows_unstuck``/``rows_still_stuck``/``rows_pending`` count distinct
    ROWS (by ``key``), not decision entries: a row stuck for the whole
    window logs one ``unchanged`` decision per sweep, so counting entries
    would make ``rows_still_stuck`` grow with the sweep cadence instead of
    the stuck population. Each key's MOST RECENT action-tracked entry
    (``board_doctor_decisions`` returns oldest first) is the one that
    decides its bucket — a row can carry mixed outcomes across the window
    (e.g. `progressed` on one sweep, `unchanged` on a later one), and only
    the latest one answers "is it stuck NOW," not "was it ever."

    ``rows_unstuck`` counts only outcome ``"progressed"`` — the doctor's
    OWN confirmed action is what moved the row (#3889:
    `coord.state.evaluate_board_doctor_outcome`'s attribution rule).
    ``"progressed_by_other"`` (an operator action, or the ordinary drive
    loop, got there first) is counted separately in
    ``rows_unstuck_by_other`` so this number never credits the doctor for
    a human's fix. ``rows_pending`` (#3889) is the key's latest
    action-tracked entry still carrying ``outcome: None`` — logged, but no
    later sweep has re-observed the row yet to say whether it worked.
    """
    from coord import state  # noqa: PLC0415
    from coord.block_log import episodes, read_events  # noqa: PLC0415

    actions_taken = sum(
        1 for e in entries if e.get("action") in state.BOARD_DOCTOR_OUTCOME_ACTIONS
    )
    last_entry_by_key: dict[Any, dict] = {}
    for e in entries:
        if e.get("action") not in state.BOARD_DOCTOR_OUTCOME_ACTIONS:
            continue
        last_entry_by_key[e.get("key")] = e
    last_outcome_by_key = {k: v.get("outcome") for k, v in last_entry_by_key.items()}
    rows_unstuck = sum(1 for outcome in last_outcome_by_key.values() if outcome == "progressed")
    rows_unstuck_by_other = sum(
        1 for outcome in last_outcome_by_key.values() if outcome == "progressed_by_other"
    )
    rows_still_stuck = sum(
        1 for outcome in last_outcome_by_key.values() if outcome in ("unchanged", "regressed")
    )
    rows_pending = sum(1 for outcome in last_outcome_by_key.values() if outcome is None)
    acted_keys = {
        e.get("key") for e in entries if e.get("action") in state.BOARD_DOCTOR_OUTCOME_ACTIONS
    }

    since = time.time() - since_days * 86400.0 if since_days > 0 else None
    block_items = episodes(read_events(since=since))
    if repo is not None:
        block_items = [
            item for item in block_items
            if str(item.get("key") or "").rpartition("#")[0] == repo
        ]
    if issue is not None:
        block_items = [
            item for item in block_items
            if str(item.get("key") or "").rpartition("#")[2] == str(issue)
        ]
    missed = sorted(
        {
            str(item.get("key") or "")
            for item in block_items
            if item.get("human_acted") and str(item.get("key") or "") not in acted_keys
        }
    )

    return {
        "actions_taken": actions_taken,
        "rows_unstuck": rows_unstuck,
        "rows_unstuck_by_other": rows_unstuck_by_other,
        "rows_still_stuck": rows_still_stuck,
        "rows_pending": rows_pending,
        "human_interventions_missed": len(missed),
        "human_interventions_missed_keys": missed,
    }


@drive_queue_group.command("doctor-log")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit entries (or the summary) as JSON.")
@click.option(
    "--since",
    type=float,
    default=14.0,
    show_default=True,
    help="Only decisions recorded within this many days (0 = no limit).",
)
@click.option("--repo", default=None, help="Restrict to one repo.")
@click.option("--issue", type=int, default=None, help="Restrict to one issue number.")
@click.option("--action", "action_filter", default=None, help="Restrict to one action name (e.g. auto-dispatch, alert).")
@click.option("--limit", type=int, default=200, show_default=True, help="Max entries to print (ignored with --summary).")
@click.option(
    "--summary",
    "summary_mode",
    is_flag=True,
    default=False,
    help="Aggregate counts instead of the raw log: actions taken, rows unstuck, rows still "
    "stuck, and human interventions the doctor missed (cross-referenced from the block log).",
)
@click.option(
    "--backfill-outcomes",
    "backfill_outcomes_flag",
    is_flag=True,
    default=False,
    help="#3907: re-grade every outcome-pending/regradable entry against current state "
    "first, before printing — a one-shot catch-up for rows that were graded too early "
    "(or never re-graded) before this fix.",
)
@_CONFIG_OPTION
def drive_queue_doctor_log(
    output_json: bool,
    since: float,
    repo: str | None,
    issue: int | None,
    action_filter: str | None,
    limit: int,
    summary_mode: bool,
    backfill_outcomes_flag: bool,
    config_path: Path,
) -> None:
    """Read back `coord drive-queue sweep`'s durable decision/action log.

    The log lives in its own `board_doctor_log` table (#3889 — a single
    JSON blob before that), kept for `coordinator.yml`'s
    `board_doctor.log_retention_days` (`coord.state.BOARD_DOCTOR_LOG_RETENTION_DAYS`,
    default 90, when unset) and outcome-tracked: every `auto-dispatch`/
    `alert` decision gets an `outcome` filled in once a later sweep
    re-observes the same row — `"progressed"` (the doctor's own confirmed
    action moved it), `"progressed_by_other"` (an operator action or the
    ordinary drive loop got there first), `"unchanged"`, or `"regressed"`
    — so this answers "did it work, and was it really the doctor", not
    just "what did the doctor try."

    `--summary` is the fleet-health number this was built to drive down:
    `rows_still_stuck` trending to zero, `rows_pending` (logged, outcome
    not yet evaluated) shrinking rather than growing unbounded, and
    `human_interventions_missed` — a block-log episode a human had to act
    on (`coord drive-queue block-log`'s own `human_acted`) that this same
    window's log never shows an `auto-dispatch`/`alert` against — staying
    at zero. `rows_unstuck` only counts `"progressed"`;
    `rows_unstuck_by_other` is reported separately so this number never
    credits the doctor for a human's fix.

    `--backfill-outcomes` (#3907) re-grades every entry still open for a
    verdict — `None`, or `unchanged`/`regressed` — against the doctor's
    CURRENT per-row state before this command does anything else, so a
    row that merged (or otherwise resolved) since it was last graded
    reads `progressed`/`progressed_by_other` without needing a fresh
    sweep to walk past it again. Safe to run repeatedly: it only changes
    an entry whose re-evaluated outcome actually differs.

    Same `is_remote()` guard as `sweep`/`diagnose` — the decision log
    lives on the daemon host (unlike `block-log`, which reads a local
    file and has no such guard).
    """
    from coord import state  # noqa: PLC0415
    from coord.board_doctor import backfill_board_doctor_outcomes  # noqa: PLC0415
    from coord.board_service import is_remote  # noqa: PLC0415

    if is_remote():
        raise click.ClickException(
            "drive-queue doctor-log reads the daemon host's board_meta "
            "directly — run it there (a board_service-configured thin "
            "client would read an empty local copy)."
        )

    if summary_mode and limit != 200:
        click.echo("warning: --limit is ignored with --summary", err=True)

    if backfill_outcomes_flag:
        changed = backfill_board_doctor_outcomes()
        click.echo(f"backfilled {changed} outcome(s)", err=True)

    since_ts = time.time() - since * 86400.0 if since > 0 else None
    entries = state.board_doctor_decisions(
        since=since_ts, repo=repo, issue=issue, action=action_filter,
    )

    if summary_mode:
        summary = _doctor_log_summary(entries, since_days=since, repo=repo, issue=issue)
        if output_json:
            click.echo(_json.dumps(summary))
            return
        click.echo(
            f"{summary['actions_taken']} action(s) taken in {_doctor_log_window_label(since)} — "
            f"{summary['rows_unstuck']} row(s) unstuck · "
            f"{summary['rows_unstuck_by_other']} unstuck by other · "
            f"{summary['rows_still_stuck']} still stuck · "
            f"{summary['rows_pending']} pending"
        )
        if summary["human_interventions_missed"]:
            click.echo(
                f"{summary['human_interventions_missed']} human intervention(s) the doctor "
                "missed:"
            )
            for key in summary["human_interventions_missed_keys"]:
                click.echo(f"  {key}")
        else:
            click.echo("0 human interventions missed")
        return

    entries = entries if limit <= 0 else entries[-limit:]
    if output_json:
        click.echo(_json.dumps({"entries": entries}))
        return
    if not entries:
        click.echo(
            f"no board-doctor decisions recorded in the last {_doctor_log_window_label(since)}"
        )
        return
    for entry in entries:
        click.echo(_doctor_log_line(entry))


# ── overlap-report (#2247) ───────────────────────────────────────────────────


def _branch_index(board: Any, repo: str) -> dict[int, str]:
    """``issue number -> branch`` for every work-like assignment in *repo*.

    Reads ``completed`` as well as ``active``: scoring happens AFTER the work
    landed, which is precisely when its assignment is no longer active.
    """
    index: dict[int, str] = {}
    for bucket in ("active", "completed"):
        for a in list(getattr(board, bucket, ()) or []):
            if getattr(a, "type", "") not in WORK_LIKE:
                continue
            if getattr(a, "repo_name", "") != repo or not getattr(a, "branch", ""):
                continue
            index.setdefault(int(a.issue_number), str(a.branch))
    return index


@drive_queue_group.command("overlap-report")
@click.option("--repo", "repo", default=None, help="Restrict to one repo (default: every repo).")
@click.option("--limit", type=int, default=200, show_default=True, help="How many prediction rows to read back.")
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit the scored rows as JSON.")
@_CONFIG_OPTION
def drive_queue_overlap_report(
    repo: str | None, limit: int, output_json: bool, config_path: Path,
) -> None:
    """Score #2247's file-overlap predictions against what the branches DID touch.

    Every auto-`--after` this feature applied is a checkable claim ("these two
    file sets will intersect"). This reads those claims back out of the audit
    log and compares them to the real diffs, recording each verdict so a
    FALSE POSITIVE — an entry serialized for nothing — is a number rather than
    an anecdote. A prediction whose branches cannot be diffed yet is left
    unscored, not counted against the predictor.
    """
    from coord.audit import query_audit_log, record_audit  # noqa: PLC0415

    try:
        predicted = query_audit_log(
            event_type=EVENT_PREDICTED, category=AUDIT_CATEGORY, repo=repo, limit=limit,
        )
        already = query_audit_log(
            event_type=EVENT_SCORED, category=AUDIT_CATEGORY, repo=repo, limit=limit,
        )
    except Exception as exc:  # noqa: BLE001 — a read-only report never crashes
        raise click.ClickException(f"could not read the audit log: {exc}") from None

    scored_before = {
        (str((e.get("details") or {}).get("key") or ""),
         str((e.get("details") or {}).get("other_key") or ""))
        for e in already.get("entries") or []
    }
    records = predictions_from_audit(predicted.get("entries") or [])
    if not records:
        click.echo("overlap predictions: (none recorded)")
        return

    boards: dict[str, Any] = {}
    diffs: dict[tuple[str, str], list[str] | None] = {}

    def actual_files(repo_name: str, issue_number: int) -> list[str] | None:
        coordinates = _repo_coordinates(config_path, repo_name)
        if coordinates is None:
            return None
        repo_github, base_branch = coordinates
        if repo_name not in boards:
            try:
                from coord.board_service import read_board  # noqa: PLC0415

                boards[repo_name] = read_board()
            except Exception:  # noqa: BLE001 — unknown, never "no overlap"
                boards[repo_name] = None
        board = boards[repo_name]
        if board is None:
            return None
        branch = _branch_index(board, repo_name).get(int(issue_number))
        if not branch:
            return None
        cache_key = (repo_github, branch)
        if cache_key not in diffs:
            try:
                from coord import github_ops  # noqa: PLC0415

                diffs[cache_key] = github_ops.get_compare_files(
                    repo_github, base_branch, branch
                )
            except Exception:  # noqa: BLE001 — unknown, never "no overlap"
                diffs[cache_key] = None
        return diffs[cache_key]

    rows: list[dict[str, Any]] = []
    for record in records:
        other = parse_key(record["other_key"])
        outcome = OUTCOME_UNKNOWN
        if other is not None:
            outcome = classify_outcome(
                record["files"],
                actual_files(record["repo"], record["issue"]),
                actual_files(other[0], other[1]),
            )
        rows.append({**record, "outcome": outcome})
        if outcome == OUTCOME_UNKNOWN:
            continue
        if (record["key"], record["other_key"]) in scored_before:
            continue
        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_SCORED,
            actor="drive-queue",
            summary=f"{record['key']} ordered after {record['other_key']}: {outcome}",
            repo=record["repo"],
            issue=record["issue"],
            details={
                "key": record["key"],
                "other_key": record["other_key"],
                "outcome": outcome,
                "predicted_files": record["files"],
                "source": record["source"],
            },
        )

    accuracy = tally(r["outcome"] for r in rows)
    if output_json:
        click.echo(
            _json.dumps(
                {
                    "rows": rows,
                    "confirmed": accuracy.confirmed,
                    "false_positive": accuracy.false_positive,
                    "unknown": accuracy.unknown,
                    "precision": accuracy.precision,
                }
            )
        )
        return
    click.echo(f"overlap predictions: {accuracy.render()}")
    for row in rows:
        files = ", ".join(row["files"][:3]) or "(none)"
        click.echo(
            f"  {row['key']} after {row['other_key']} [{row['source']}] "
            f"{row['outcome']} — {files}"
        )


# ── resume (#1757) ───────────────────────────────────────────────────────────


@drive_queue_group.command("resume")
@click.argument("repo", required=False)
@click.argument("issue", type=int, required=False)
@_CONFIG_OPTION
def drive_queue_resume(repo: str | None, issue: int | None, config_path: Path) -> None:
    """Release a fired deploy gate so the next tick can launch again.

    With no arguments this releases every held gate — in practice there is at
    most one, because a held queue launches nothing and therefore cannot reach
    a second one. Pass REPO ISSUE to name a specific entry.

    The entry itself is NOT removed or re-run: the release is what unblocks
    the queue, not the held entry leaving it, so `list` keeps its run history.
    """
    from coord.state import list_drive_queue, update_drive_queue_entry  # noqa: PLC0415

    held = fired_holds(entries_from_rows(list_drive_queue()))
    if repo is not None:
        if issue is None:
            raise click.ClickException("give both REPO and ISSUE, or neither")
        wanted = entry_key(repo, issue)
        held = [e for e in held if e.key == wanted]
        if not held:
            raise click.ClickException(
                f"{wanted} has no fired deploy gate to release "
                "(see `coord drive-queue status`)"
            )
    if not held:
        # Exit non-zero: "resume" on a queue that was never held is an
        # operator misreading the board, and a silent success would confirm
        # the misreading.
        raise click.ClickException("no deploy gate is currently held")

    for entry in held:
        update_drive_queue_entry(
            entry.repo, entry.issue, hold_state=HOLD_RELEASED, hold_probes=0
        )
        click.echo(f"released the deploy gate on {entry.key}")
    _clear_queue_alert()
    click.echo("the next tick will launch the next eligible entry")


@drive_queue_group.command("apply-verdict")
@click.argument("repo")
@click.argument("issue", type=int)
@click.option(
    "--applied", "verdict", flag_value=APPLY_APPLIED,
    help="Record that `terraform apply` ran and completed — releases the held gate.",
)
@click.option(
    "--apply-failed", "verdict", flag_value=APPLY_FAILED,
    help="Record that `terraform apply` was attempted and failed — the gate stays held.",
)
@click.option(
    "--reason", default="",
    help="What happened. Required in spirit for --apply-failed; optional for --applied.",
)
@_CONFIG_OPTION
def drive_queue_apply_verdict(
    repo: str, issue: int, verdict: str | None, reason: str, config_path: Path
) -> None:
    """Record the OBSERVED outcome of a `terraform apply` for a deploy gate (#3236).

    Extends `--hold-after`'s deploy gate with the one thing `hold_state`
    alone cannot say: whether the apply actually ran. A bare `coord
    drive-queue resume` releases the gate on an operator's say-so with no
    evidence attached — this command is the accountable path: `--applied`
    records a real, after-the-fact observation AND releases the gate in the
    same write, so a release is never again indistinguishable from a mere
    "merged". `--apply-failed` records the attempt without releasing
    anything — the gate stays held until a human fixes it and tries again.

    `coord gates <repo> <issue>` and `coord drive-queue list`/`status` both
    read this verdict through the SAME function
    (`coord.drive_queue.apply_gate_status`), so they can never disagree
    about whether this entry is merged-not-applied, applied, or
    apply-failed.
    """
    if verdict is None:
        raise click.ClickException("specify --applied or --apply-failed")

    from coord.state import list_drive_queue, update_drive_queue_entry  # noqa: PLC0415

    entries = entries_from_rows(list_drive_queue(repo))
    wanted = entry_key(repo, issue)
    entry = next((e for e in entries if e.key == wanted), None)
    if entry is None:
        raise click.ClickException(f"{wanted} is not in the drive queue")
    if not entry.hold_after:
        raise click.ClickException(
            f"{wanted} has no deploy gate declared (--hold-after) — nothing "
            "to record an apply verdict against"
        )

    fields: dict[str, Any] = {
        "apply_verdict": verdict,
        "apply_verdict_reason": reason,
        "apply_verdict_at": time.time(),
    }
    released = False
    if verdict == APPLY_APPLIED and entry.hold_state == HOLD_FIRED:
        # The accountable release: this IS the observation #3236 asks for,
        # so it stands in for a separate `coord drive-queue resume` call —
        # same `hold_state`/`hold_probes` write that command makes, never a
        # second, drifting implementation of "how a gate releases" (#2096).
        fields["hold_state"] = HOLD_RELEASED
        fields["hold_probes"] = 0
        released = True

    update_drive_queue_entry(entry.repo, entry.issue, **fields)

    if released:
        _clear_queue_alert()
        click.echo(f"{wanted}: recorded apply verdict=applied — gate released")
        click.echo("the next tick will launch the next eligible entry")
    elif verdict == APPLY_APPLIED:
        click.echo(
            f"{wanted}: recorded apply verdict=applied (gate was not currently "
            f"fired — hold_state={entry.hold_state or 'none'}, nothing to release)"
        )
    else:
        click.echo(
            f"{wanted}: recorded apply verdict=apply_failed — gate stays held"
            + (f" ({reason})" if reason else "")
        )


def _clear_queue_alert() -> None:
    """Drop the queue-level HELD alert once its gate is released.

    Best-effort: the next tick overwrites (or re-raises) this record anyway,
    but leaving a stale "QUEUE HELD" sitting in `status` between the release
    and the next timer fire is exactly the kind of contradiction that trains
    an operator to stop reading alerts.
    """
    try:
        from coord.state import dismiss_drive_escalation  # noqa: PLC0415

        dismiss_drive_escalation(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
    except Exception:  # noqa: BLE001 — cosmetic; never fail a release on it
        pass


# ── board-read retry (#2159) ─────────────────────────────────────────────────
#
# A transient SQLite "database is locked" / SQLITE_BUSY on the board read is
# not evidence the board is broken — it is evidence something else (the
# daemon's own tick loop, `coord notify`, the web dashboard, another machine's
# drive-queue tick) was mid-write on the same DB at the exact instant this
# tick asked to read it. The read is idempotent — nothing has been decided
# yet — so retrying it a few times over a couple of seconds is strictly safer
# than the alternative: aborting the whole tick and leaving
# `coord-drive-queue.service` sitting `failed` over a one-off, millisecond-
# wide race (2026-08-12, dellserver, one tick in a 14-hour window).
#
# `coord.db._open` already sets `PRAGMA busy_timeout=5000` on the connection
# the local (daemon-host) board read goes through, so SQLite itself already
# retries internally for up to 5s before ever raising — this loop is the
# belt-and-braces layer above that: it also covers a thin client's board read
# (an HTTP round trip to the daemon, which cannot be taught a SQLite pragma)
# and the case where 5s of internal retry still wasn't enough. Any OTHER read
# failure — the daemon is genuinely unreachable, a malformed payload, a real
# non-transient error — does not match `_is_db_locked_error` and is re-raised
# on the FIRST attempt: retrying those would only delay the fail-closed abort
# this module's docstring requires.
_BOARD_READ_RETRY_ATTEMPTS = 3
_BOARD_READ_RETRY_BACKOFF_SECONDS = (0.5, 1.0)  # 2 sleeps across 3 attempts, ~2s total


def _is_db_locked_error(exc: BaseException) -> bool:
    """``True`` for the transient "database is locked" / SQLITE_BUSY class.

    Matched on the exception's message rather than restricted to
    ``sqlite3.OperationalError``: a thin client's board read goes through
    ``httpx`` against the daemon's ``GET /board``, so a locked DB on the
    daemon's end can surface here wrapped in whatever exception carries the
    daemon's error detail, not necessarily a local ``sqlite3`` exception.
    Every other read failure lacks this text and is unaffected.
    """
    return "database is locked" in str(exc).lower() or "sqlite_busy" in str(exc).lower()


def _fetch_board_view_with_retry() -> BoardView:
    """:func:`_fetch_board_view`, with a bounded retry for lock contention.

    Up to :data:`_BOARD_READ_RETRY_ATTEMPTS` reads, backing off
    :data:`_BOARD_READ_RETRY_BACKOFF_SECONDS` between them — but ONLY while
    the failure matches :func:`_is_db_locked_error`; anything else is
    re-raised immediately so the caller's existing fail-closed abort is
    unchanged. Logs once, at the tick level, when a retry actually recovered
    the read, so the contention stays visible rather than silently smoothed
    over — never once when the very first attempt already succeeded.
    """
    last_exc: Exception | None = None
    for attempt in range(_BOARD_READ_RETRY_ATTEMPTS):
        try:
            board = _fetch_board_view()
        except Exception as exc:  # noqa: BLE001 — re-raised below when not retryable
            if not _is_db_locked_error(exc) or attempt == _BOARD_READ_RETRY_ATTEMPTS - 1:
                raise
            last_exc = exc
            time.sleep(
                _BOARD_READ_RETRY_BACKOFF_SECONDS[
                    min(attempt, len(_BOARD_READ_RETRY_BACKOFF_SECONDS) - 1)
                ]
            )
            continue
        if last_exc is not None:
            click.echo(
                f"board read hit lock contention and recovered after {attempt} "
                f"retry(ies) (last error: {last_exc})"
            )
        return board
    raise AssertionError("unreachable — the loop above always returns or raises")


# ── tick ─────────────────────────────────────────────────────────────────────


def _local_issue_rows() -> list[dict]:
    """``issues`` rows straight from the local DB (daemon-host path only).

    ``BoardFetcher`` builds the standalone payload with
    ``coord.client.serialize_board``, which ships assignment rows and
    ``round_number`` and nothing else — no ``issues`` key at all.  The daemon's
    own ``GET /board`` (``coord.dao.board_projection``) DOES carry one, so a
    thin client already sees issue open/closed state and the daemon host would
    not.  Without this top-up a pre-req that is simply open-and-undispatched
    would look "unknown to the board" on the exact machine a systemd timer runs
    the tick on, and get blocked instead of deferred.

    Fail-soft: an unreadable/absent table degrades to ``[]``, which puts the
    daemon host back on the assignment-only signals rather than aborting.

    #3384: ``state_reason`` selected alongside ``state`` — this IS the
    ``coord drive-queue tick`` daemon-host path, so without it
    ``coord.drive_queue.IssueFacts.reopened`` would never populate on the
    one host that actually ticks the queue, and a reopened issue's stale
    ``merged`` witness would keep short-circuiting entries straight to
    ``done`` there regardless of the fix in ``build_board_view``.
    """
    from coord import sql  # noqa: PLC0415
    from coord.db import get_connection  # noqa: PLC0415

    try:
        rows = sql.execute(
            get_connection(),
            "SELECT repo_name, number, state, state_reason FROM issues",
        ).fetchall()
    except Exception:  # noqa: BLE001 — see the fail-soft note above
        return []
    return [dict(r) for r in rows]


def _local_merge_queue_rows() -> list[dict]:
    """``merge_queue`` rows straight from the local DB (daemon-host path only).

    Same gap as :func:`_local_issue_rows`, one table over: the standalone
    ``coord.client.serialize_board`` payload ships assignment rows and
    ``round_number`` only — no ``merge_queue`` (and no ``merge_plan``, which
    is computed, not stored) — so on the daemon host itself (no
    ``board_service`` configured, the tick reads the local DB directly)
    :func:`build_board_view`'s ``merge_ci_pending`` fact (#1891) would never
    see a checks-still-pending entry at all. ``merge_plan`` is deliberately
    NOT backfilled here — it needs a live ``config``/``ci_store`` to compute,
    and ``build_board_view`` already falls back to this raw table's ``error``
    column when the plan section is absent, exactly the fallback
    ``drive_state._merge_entry`` uses for the same gap.

    Fail-soft: an unreadable table degrades to ``[]``, same posture as
    :func:`_local_issue_rows`.
    """
    from coord import sql  # noqa: PLC0415
    from coord.db import get_connection  # noqa: PLC0415

    try:
        rows = sql.execute(
            get_connection(), "SELECT repo_name, issue_number, error FROM merge_queue"
        ).fetchall()
    except Exception:  # noqa: BLE001 — see the fail-soft note above
        return []
    return [dict(r) for r in rows]


def _local_host_id() -> str:
    """This machine's identity for #1870's launch-host / reconcile matching.

    Same normalisation every other host-locality check in this codebase uses
    (``coord/commands/sessions.py``, ``coord/commands/_common.py``,
    ``coord.interactive._get_local_short_hostname``): the short hostname,
    lowercased, domain suffix dropped — so a machine addressed as
    ``dellserver`` in one config and ``dellserver.local`` by DNS still
    compares equal to itself.
    """
    return socket.gethostname().split(".")[0].lower()


def _fetch_cordons() -> dict[str, str]:
    """``{machine: "cordoned: draining for v0.5.31"}`` (#2101).

    Daemon-aware (`coord.machine_pause.cordons()` routes to `GET /pause` on a
    thin client) and fail-SOFT: an unreadable cordon store degrades to "no
    cordons", the same posture `paused_set()` takes on every dispatch decision
    in this codebase. That is the right trade here even though the board fetch
    above fails CLOSED: a missed cordon costs one drive launched into a host
    about to roll (which `coord agent update` then refuses, leaving the entry
    to retry), whereas failing the whole tick closed on a cordon read would
    stop the queue on a network blip — the outage this issue exists to end,
    reintroduced by its own fix.
    """
    from coord.machine_pause import cordons as fetch_cordons  # noqa: PLC0415

    try:
        return {name: record.describe() for name, record in fetch_cordons().items()}
    except Exception as exc:  # noqa: BLE001 — see docstring
        click.echo(f"warning: could not read release cordons ({exc}) — "
                   "treating the fleet as uncordoned", err=True)
        return {}


def _fetch_no_eligible_host(
    entries: Sequence[QueueEntry], config_path: Path,
) -> dict[str, str]:
    """``{repo: "every host that can run REPO is paused, cordoned, or
    unreachable..."}`` for every repo with at least one UNPINNED entry
    among *entries* (whatever its `state` — only a `waiting` entry can
    actually be deferred off the back of this, so computing it for a
    `running`/`blocked`/`done` row too is harmless, just unused), when NONE
    of its capable machines currently survive
    `coord.drive_state.eligible_hosts_for_repo` (#3600).

    Restricted to repos actually present among *entries* with an unpinned
    row — a fleet with none costs nothing beyond building that set.
    Delegates the actual routability question to
    `coord.drive_state.eligible_hosts_for_repo` — the SAME function
    `coord.drive_state.pick_machine_choice` calls to build its own
    candidate list at actual-launch time (#2096/#2085, "one question, one
    answer"; before this both surfaces re-derived the question their own
    way — this one filtered on `can_work_on(repo)` + `paused_set()` only,
    so it silently disagreed with `pick_machine_choice`'s fuller filter
    the moment #2807's unreachable exclusion, or a credential_fetcher,
    fired). Provider capability is deliberately NOT part of that shared
    predicate — a provider mismatch is a *configuration* defect (#1906),
    not a "nothing survived pause/health filtering" condition, and must
    keep burning attempts/escalating rather than free-passing forever.

    Fail-SOFT exactly like `_fetch_cordons` just above, for the identical
    reason its own docstring gives: a missed defer here costs one burned
    attempt (the pre-#3600 status quo), whereas failing the whole tick
    closed on an unreadable config/pause/board read would stop the queue
    outright on a transient blip — worse than the thing #3600 exists to fix.
    """
    repos = {e.repo for e in entries if not e.machine}
    if not repos:
        return {}
    try:
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.drive_state import BoardFetcher, eligible_hosts_for_repo  # noqa: PLC0415

        cfg = _load_config(config_path)
        payload = BoardFetcher().fetch()
    except Exception as exc:  # noqa: BLE001 — see docstring
        click.echo(
            f"warning: could not resolve eligible hosts ({exc}) — "
            "treating every repo as having an eligible host", err=True,
        )
        return {}

    out: dict[str, str] = {}
    for repo in repos:
        declared = [m for m in cfg.machines if m.can_work_on(repo)]
        if not declared:
            # Unrelated to #3600: no machine declares this repo at all.
            # `coord.drive_state.pick_machine_choice`'s own "no unpaused
            # machine hosts {repo}" message already distinguishes that from
            # a cordon/pause — conflating the two here would blame the
            # wrong knob.
            continue
        hosts, _pause_read_error = eligible_hosts_for_repo(
            payload, repo, cfg,
        )
        if hosts:
            continue
        out[repo] = (
            f"every host that can run {repo} is paused, cordoned, or "
            "unreachable right now — deferring rather than launching into a "
            "`coord drive` that would resolve zero candidates (#3600)"
        )
    return out


def _fetch_editable_drift() -> tuple[str, str] | None:
    """``(repo_root, shown)`` when THIS host's own `coord` is an editable
    checkout that has drifted off its default branch, else ``None`` (#2314).

    Thin wrapper around ``coord.cli._editable_checkout_drift`` — the exact
    same read `coord.cli._warn_if_editable_checkout_moved` uses for its
    CLI-startup warning — reshaped to a plain ``(str, str)`` tuple so
    :func:`coord.drive_queue.plan_tick` (a pure function; see its module
    docstring) never has to import ``coord.cli`` or touch a ``Path``.
    Already fail-soft/best-effort at the source (see that function's
    docstring); this wrapper adds nothing on top beyond the reshape and the
    ``str(repo_root)`` conversion.

    Same ``"pytest" in sys.modules`` guard as
    ``_warn_if_editable_checkout_moved`` — for the identical reason: this
    repo's OWN test suite runs from an editable checkout on a feature
    branch as a matter of course (that is what a worker's worktree is), so
    without the guard every CLI-level `drive-queue tick` test would trip
    this exact gate on itself. `coord.drive_queue.plan_tick`'s own tests
    (tests/test_drive_queue.py) exercise the real gate logic directly via
    its ``editable_drift`` parameter, unaffected by this guard.
    """
    import sys as _sys  # noqa: PLC0415

    if "pytest" in _sys.modules:
        return None

    from coord.cli import _editable_checkout_drift  # noqa: PLC0415

    drift = _editable_checkout_drift()
    if drift is None:
        return None
    repo_root, shown = drift
    return (str(repo_root), shown)


# ── #2587: roll-pending marker store ──────────────────────────────────────────
#
# A plain JSON file, not a `board_meta` DB row: every reader/writer —
# `coord release propagate` / `coord release nightly-window`
# (`coord/commands/release.py`), this module's own `tick`, and `coord notify`
# (`coord/notify.py`) — runs ONLY on the daemon host in production
# (`deploy/coord-release-window.service`'s and `deploy/coord-notify.service`'s
# own headers both say so: `coord-drive-queue.timer`/`coord.db` exist there and
# nowhere else). There is therefore exactly one process family ever touching
# this file, on exactly one machine, and no daemon-routing/thin-client seam
# (`coord.board_service`) to plug into — the same reasoning
# `coord.machine_pause`'s local pause/cordon store predates its own daemon-aware
# half. Kept a standalone file (mirroring `coord.machine_pause`'s
# `paused_machines.json`) rather than a new `board_meta` key: unlike a cordon or
# a milestone drain, at most one roll is ever pending at a time, so there is no
# list to keep, and it lets `coord release propagate`/`nightly-window` set this
# marker without importing `coord.state`'s DB machinery at all.
_ROLL_PENDING_FILENAME = "roll_pending.json"


def roll_pending_path() -> Path:
    """Absolute path to the roll-pending marker file.

    ``$COORD_ROLL_PENDING_STATE`` overrides it — the same seam
    ``coord.notifier.store.state_path`` uses, so a test redirects this store
    with one env var rather than monkeypatching a private function
    (``_no_real_pause_store``'s (#2101) heavier-weight approach, from before
    this seam existed). Never let a test write the OPERATOR'S real
    ``~/.coord/roll_pending.json`` — a state file a test *can* write is a
    state file a test *will* write, and this one gates whether the daemon
    host's drive queue launches anything at all.
    """
    import os  # noqa: PLC0415

    from coord.platform_paths import default_coord_dir  # noqa: PLC0415

    override = os.environ.get("COORD_ROLL_PENDING_STATE")
    if override:
        return Path(override).expanduser()
    return default_coord_dir() / _ROLL_PENDING_FILENAME


def read_roll_pending() -> RollPending | None:
    """The current marker, or ``None`` when no roll is pending.

    Fail-soft on a missing/corrupt/hand-edited file — same posture
    :func:`_fetch_cordons` takes on an unreadable cordon store, and for the
    same reason: a marker this read cannot make sense of must read as "no
    roll pending" (resume launching), never as a reason to stop the tick.
    """
    path = roll_pending_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        click.echo(
            f"warning: could not read {path} ({exc}) — treating no roll as pending",
            err=True,
        )
        return None
    if not raw.strip():
        return None
    try:
        data = _json.loads(raw)
    except ValueError:
        click.echo(f"warning: {path} is not valid JSON — ignoring it", err=True)
        return None
    if not isinstance(data, dict) or not data:
        return None
    try:
        return RollPending.from_dict(data)
    except ValueError as exc:
        click.echo(f"warning: {path} is not a usable roll-pending record ({exc})", err=True)
        return None


def write_roll_pending(pending: RollPending) -> None:
    """Persist *pending*, overwriting whatever was there before.

    Used both for the INITIAL set (`coord release propagate`/
    `nightly-window`) and for this module's own re-write after bumping
    ``deferrals`` each tick it does not fire the roll.

    Atomic tempfile-then-rename — the same pattern
    `coord.machine_pause._save_state` uses for its own shared JSON state
    file. This one has THREE independent process families writing it (this
    module's own tick, and `coord release propagate`/`nightly-window`) with
    no cross-process lock between them (#2587 review) — a plain
    ``write_text`` is a real torn-read window a concurrent
    :func:`read_roll_pending` could land in, even though that reader's
    fail-soft parse degrades a torn read to "no marker" rather than raising.
    """
    import os  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    path = roll_pending_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _json.dumps(pending.to_dict(), sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".roll_pending.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def clear_roll_pending() -> None:
    """Drop the marker. A no-op (not an error) when nothing was pending."""
    path = roll_pending_path()
    try:
        path.unlink()
    except FileNotFoundError:
        pass


# ── #2889: the roll ledger — memory that survives a marker's own clear ──────

_ROLL_LEDGER_FILENAME = "roll_pending_ledger.json"


def roll_pending_ledger_path() -> Path:
    """Absolute path to the #2889 roll ledger.

    ``$COORD_ROLL_PENDING_LEDGER_STATE`` overrides it — same test-isolation
    seam as :func:`roll_pending_path`; never let a test write the operator's
    real ``~/.coord/roll_pending_ledger.json``.
    """
    import os  # noqa: PLC0415

    from coord.platform_paths import default_coord_dir  # noqa: PLC0415

    override = os.environ.get("COORD_ROLL_PENDING_LEDGER_STATE")
    if override:
        return Path(override).expanduser()
    return default_coord_dir() / _ROLL_LEDGER_FILENAME


def read_roll_ledger() -> RollLedger:
    """The current ledger — never ``None``: an absent/corrupt/hand-edited
    file reads as a fresh, empty ``RollLedger()``, the same fail-soft
    posture :func:`read_roll_pending` takes on its own file, and for the
    same reason — a ledger this cannot make sense of must never wedge future
    arms forever.
    """
    path = roll_pending_ledger_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return RollLedger()
    if not raw.strip():
        return RollLedger()
    try:
        data = _json.loads(raw)
    except ValueError:
        return RollLedger()
    if not isinstance(data, dict):
        return RollLedger()
    return RollLedger.from_dict(data)


def write_roll_ledger(ledger: RollLedger) -> None:
    """Persist *ledger*, overwriting whatever was there before. Same atomic
    tempfile-then-rename pattern as :func:`write_roll_pending`."""
    import os  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    path = roll_pending_ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _json.dumps(ledger.to_dict(), sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".roll-ledger.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def reset_roll_ledger() -> None:
    """Drop the ledger — a CONFIRMED roll or explicit operator intervention
    (`coord drive-queue cancel-roll`) both mean "clean slate": whatever ran
    up the cumulative bound is over. A no-op when there was nothing to
    reset."""
    path = roll_pending_ledger_path()
    try:
        path.unlink()
    except FileNotFoundError:
        pass


#: #2889's own escalation key — deliberately distinct from
#: `ROLL_PENDING_ALERT_STAGE` (a single expired marker) so the two can
#: coexist as separate rows: a marker expiring is routine (bounded by design,
#: #2587's whole point); the LEDGER crossing its cumulative bound is the
#: escalation that means "this has now failed to roll unattended several
#: times in a row — an operator needs to look, not just wait for the next
#: gap."
ROLL_LEDGER_ALERT_REPO = "(roll-pending)"
ROLL_LEDGER_ALERT_ISSUE = 0
ROLL_LEDGER_ALERT_STAGE = "roll-ledger-escalated"


def _escalate_roll_ledger(ledger: RollLedger, *, now: float) -> None:
    """Surface a ledger that just crossed its cumulative bound (#2889 item
    1's "escalate loudly") — mirrors `_escalate_roll_pending_expired` one
    level up: that one is routine (a single marker hit ITS OWN bound, exactly
    as designed); this one means the SAME target has now failed to roll
    unattended across `ledger.marker_count` separate marker generations, and
    arming a fresh one is refused until `coord drive-queue cancel-roll`
    clears this ledger.
    """
    from coord.state import record_drive_escalation  # noqa: PLC0415

    reason = (
        f"roll-pending ledger escalated: {ledger.cumulative_frozen_seconds:.0f}s "
        f"cumulative frozen time across {ledger.marker_count} marker "
        "generation(s), none of them confirming a roll — refusing to arm a "
        "fresh marker until `coord drive-queue cancel-roll` clears this "
        "ledger (#2889: a per-marker TTL bounds one marker; this bounds the "
        "RATE of fresh ones that follow)"
    )
    click.echo(f"warning: {reason}", err=True)
    try:
        record_drive_escalation(
            ROLL_LEDGER_ALERT_REPO,
            ROLL_LEDGER_ALERT_ISSUE,
            stage=ROLL_LEDGER_ALERT_STAGE,
            reason=reason,
            gate_readings=(
                f"cumulative_frozen_seconds={ledger.cumulative_frozen_seconds:.0f} | "
                f"bound={ROLL_LEDGER_CUMULATIVE_BOUND_SECONDS:.0f} | "
                f"marker_count={ledger.marker_count}"
            ),
            proposed_command="coord drive-queue cancel-roll",
        )
    except Exception as exc:  # noqa: BLE001 — the stderr line above is the
        # floor; an escalation table that cannot be written must not take
        # the message down with it.
        click.echo(f"  (could not record the roll-ledger escalation: {exc})", err=True)


def _roll_pending_may_fire(*, occupied: int, now: float, queue_rows) -> tuple[bool, str]:
    """Is it worth attempting to fire a pending roll THIS tick? (#2870 part 2)

    #2587's original rule was ``occupied == 0`` — this tick's own
    reconciliation (`_reconcile_running`'s ``occupies`` verdict) found
    literally nothing left running. That rule never learned #2854: `coord
    release propagate`'s own quiescence check
    (:func:`coord.release_propagate.assess_quiescence`) treats a `running`
    drive-queue row with no LIVE assignment right now, past its settle
    window, as genuinely idle — the row just hasn't reached a terminal state
    yet (nothing has reconciled it to ``done``). This tick's own ``occupied``
    count has no such reading: a between-legs row launched on a different
    host reads ``unknown`` here (#1870 — this tick's local tmux check proves
    nothing about a row launched elsewhere) and stays charged, forever,
    against an ``occupied == 0`` bar it can never clear. The 2026-08-28
    incident this closes: `coord release propagate`, run directly, reported
    ``quiescent — nothing in flight`` (between-legs, past the settle window)
    for the SAME row this tick's own ``occupied`` reading was still counting
    — so the tick never even ATTEMPTED the roll `coord release propagate`
    would have accepted.

    ``occupied == 0`` stays the cheap fast path — no extra board read. Only
    when it is nonzero does this re-derive the SAME between-legs/settle-
    window reading `coord release propagate` itself makes, from a fresh
    board fetch. This is an ADVISORY re-check, not the authoritative one:
    firing merely hands off to `coord-release-window.service`, which invokes
    `coord release propagate` for real (never `--force`) and simply defers
    again — costing nothing — if this read turns out to have been too
    optimistic. So there is no harm in checking, and every reason to: the
    alternative is a marker that can sit past its own between-legs row
    forever with `coord drive-queue status` reporting `alert: (none)` the
    whole time, because from the queue's own point of view nothing is wrong
    — it is waiting on a roll, exactly as designed.

    *queue_rows* are the SAME raw `drive_queue` rows this tick already read
    (`coord.state.list_drive_queue()`) — reused rather than re-fetched, and
    passed straight through as `assess_quiescence`'s ``queue_entries``: that
    function reads the raw ``state``/``repo_name``/``issue_number`` columns,
    not `QueueEntry` or `BoardView`'s reduced shapes.

    A board this cannot read degrades to "no, don't fire" (never raises) —
    the tick's own fail-closed abort already covers a board it cannot read
    for reconciliation; a re-check that itself cannot read the board must
    not provoke a fire it cannot justify.
    """
    if occupied == 0:
        return True, ""
    from coord import release_propagate as rp  # noqa: PLC0415

    try:
        payload = _fetch_board_payload()
    except Exception:  # noqa: BLE001 — see docstring: fail closed, never raise
        return False, ""
    quiescence = rp.assess_quiescence(
        queue_entries=queue_rows,
        assignments=payload.get("assignments") or [],
        issues=payload.get("issues") or [],
        now=now,
    )
    return quiescence.quiescent, quiescence.reason


def _fire_pending_roll(*, dry_run: bool = False) -> tuple[bool, str]:
    """Best-effort ``systemctl --user start --no-block
    coord-release-window.service`` (#2587 design point 3).

    ``--no-block`` (a.k.a. ``--job-mode=fail`` without ``--wait``, the
    systemctl default) is the whole point: this must return almost instantly
    and hand the actual roll off to a unit that outlives THIS tick's process
    tree, never a synchronous, in-process ``coord release propagate`` call —
    the roll swaps the venv the tick is executing from, so it must not be a
    child of the tick's own cgroup or share its lifetime. See
    ``deploy/coord-release-window.service`` for what that unit actually does.

    Returns ``(fired, detail)``, never raises — a `systemctl` this host
    cannot run (no systemd, PATH issue, unit not installed) must be a
    deferral the marker survives to retry next tick, not a crashed tick.

    #2889 item 4: ``--setenv=COORD_ROLL_INVOKER=drive-queue-tick`` tags THIS
    specific start with a caller identity `coord release nightly-window`
    (the spawned unit's `ExecStart=`) reads back and journals as
    `WindowRecord.invoked_by` — overriding the unit file's own static
    `Environment=` default for just this one invocation (systemd layers a
    transient `--setenv=` on top of a unit's static `Environment=`), so
    "what invoked this run" is answerable from `coord release
    window-history` instead of requiring a live reproduction.

    #4410: at least one host's ``systemctl`` build rejects ``--setenv=`` on
    a ``--user`` start outright (``unrecognized option '--setenv=...'`` —
    confirmed on dellserver, systemd 255/255.4-1ubuntu8.19; root cause not
    isolated, but the failure is 100% reproducible). That must not be a
    roll this host can never complete: on exactly that stderr signature,
    retry once via `_start_release_window_unit` without ``--setenv=`` —
    the roll itself still happens, at the cost of `invoked_by` reading the
    unit's own static ``timer-or-manual`` default instead of
    ``drive-queue-tick`` for that one invocation.
    """
    if dry_run:
        return True, "--dry-run: would run `systemctl --user start --no-block coord-release-window.service`"
    fired, detail = _start_release_window_unit(setenv=True)
    if not fired and "--setenv" in detail and "unrecognized option" in detail:
        fired, detail = _start_release_window_unit(setenv=False)
        if fired:
            detail += " (retried without --setenv=: unsupported by this host's systemctl, see #4410)"
    return fired, detail


def _start_release_window_unit(*, setenv: bool) -> tuple[bool, str]:
    """One ``systemctl --user start --no-block coord-release-window.service``
    attempt, with ``--setenv=COORD_ROLL_INVOKER=drive-queue-tick`` included
    only when *setenv* is true. Returns ``(fired, detail)``, never raises —
    see `_fire_pending_roll`'s own docstring for why.
    """
    argv = ["systemctl", "--user", "start", "--no-block"]
    if setenv:
        argv.append("--setenv=COORD_ROLL_INVOKER=drive-queue-tick")
    argv.append("coord-release-window.service")
    try:
        proc = subprocess.run(  # noqa: S603, S607 — fixed argv, no shell
            argv,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if proc.returncode == 0:
        return True, "started coord-release-window.service"
    detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
    return False, detail


def _bump_roll_pending_deferral(pending: RollPending) -> RollPending:
    """*pending* with ``deferrals`` incremented by one — every OTHER field
    (including ``set_at``, deliberately never refreshed) unchanged.

    Called once per tick this marker survives without firing — the tick-count
    half of #2587's bound (see `ROLL_PENDING_DEFAULT_MAX_DEFERRALS`'s
    comment). `set_at` stays frozen at the ORIGINAL set time so the TTL half
    of the bound measures real wall-clock age, not "time since last bumped" —
    a marker re-armed every tick would otherwise never age out on the clock
    at all, defeating the whole point of having two independent bounds.
    """
    import dataclasses as _dataclasses  # noqa: PLC0415

    return _dataclasses.replace(pending, deferrals=pending.deferrals + 1)


#: #2587's own escalation key — deliberately NOT `QUEUE_ALERT_REPO`/
#: `QUEUE_ALERT_ISSUE`: that single slot is overwritten (or cleared via
#: `_clear_queue_alert()`) by THIS SAME tick's `plan.alert` handling further
#: down, which would erase an expiry record the instant it was written (the
#: marker is already cleared by the time that code runs, so `plan.alert` is
#: back to whatever the rest of the tick decided). Mirrors
#: `coord.commands.release`'s `WINDOW_ALERT_REPO`/`WINDOW_ALERT_ISSUE`/
#: `WINDOW_ALERT_STAGE` — same shape, same reasoning, one escalation slot per
#: independent "this must be loud" condition.
ROLL_PENDING_ALERT_REPO = "(roll-pending)"
ROLL_PENDING_ALERT_ISSUE = 0
ROLL_PENDING_ALERT_STAGE = "roll-pending"


def _escalate_roll_pending_expired(
    pending: RollPending, *, now: float, holders: Sequence[str] = (),
) -> None:
    """Surface an expired roll-pending marker loudly (#2587's own "never
    silently held" requirement — mirrors `coord.commands.release.
    _escalate_window`'s "a skipped/failed night must be loud" reasoning, one
    level up: here it is a roll that never got its window, not a night that
    never rolled).

    #4564: *holders* — the row keys still occupying a slot at the moment the
    valve gave up (`running_entry_keys` on this tick's own queue read) — are
    named in the reason text via `coord.drive_queue.describe_roll_pending_
    expiry`, so the `drive_escalations` row this writes (the "decision log"
    an operator reaches for after the fact) says WHO the hold was waiting on
    instead of leaving that to be reconstructed by hand, same incident as
    `describe_roll_pending_hold`'s own docstring. The reason also names
    which version(s) the fleet is still skewed on, via `coord.release_window
    .describe_stale_version_skew` read against the most recent nightly-window
    journal entry — stale by design (no fresh fleet probe paid for here),
    good enough for "roughly how far behind is this" in an escalation line.
    """
    from coord import release_window as _release_window  # noqa: PLC0415
    from coord.platform_paths import default_coord_dir  # noqa: PLC0415
    from coord.state import record_drive_escalation  # noqa: PLC0415

    try:
        last_window_records = _release_window.read_records(
            default_coord_dir(), limit=1,
        )
    except Exception:  # noqa: BLE001 — a stale-skew phrase is best-effort;
        # the expiry escalation itself must still fire without it.
        last_window_records = []
    version_skew = _release_window.describe_stale_version_skew(
        last_window_records[-1] if last_window_records else None,
        pending.target_version,
    )
    reason = describe_roll_pending_expiry(
        pending, now=now, holders=holders, version_skew=version_skew,
    )
    click.echo(f"warning: {reason}", err=True)
    try:
        record_drive_escalation(
            ROLL_PENDING_ALERT_REPO,
            ROLL_PENDING_ALERT_ISSUE,
            stage=ROLL_PENDING_ALERT_STAGE,
            reason=reason,
            gate_readings=(
                f"target_version={pending.target_version} | reason={pending.reason} | "
                f"ttl_seconds={pending.ttl_seconds} | "
                f"deferrals={pending.deferrals}/{pending.max_deferrals} | "
                f"holders={','.join(holders) if holders else '(none)'}"
            ),
            proposed_command=(
                f"coord release propagate --target {pending.target_version}"
            ),
        )
    except Exception as exc:  # noqa: BLE001 — the stderr line above is the
        # floor; an escalation table that cannot be written must not take
        # the message down with it.
        click.echo(f"  (could not record the roll-pending escalation: {exc})", err=True)


# ── #2572: escalate a PERSISTENT self-cordon ────────────────────────────────
#
# #2569/#2570: from 03:43 to 04:23 this tick correctly refused to launch
# every single time (`_editable_drift_alert`'s well-written "no launch —
# this host's coord is an editable checkout ... not its default branch"
# message) and correctly re-recorded that SAME alert into `drive_escalations`
# every tick — but `record_drive_escalation`'s own
# `ON CONFLICT ... DO UPDATE SET ... created_at=excluded.created_at` means
# every one of those re-records resets the row's own timestamp, so nothing
# about the alert itself distinguishes "just noticed" from "been true for 40
# minutes". The only thing that was ever going to turn that alert into a
# phone push was a SEPARATE process — `coord notifier`'s own tick, reading
# this same table — and that process was dead from the identical root cause
# (#2570). This tick, unlike that one, kept running (successfully, on
# drifted code, but running) the entire window — so it is the one process
# that could have said something and didn't.
#
# This closes that gap: track how long the CURRENT drift reason has held,
# independent of the routine per-tick re-record above, and once it crosses
# `SELF_CORDON_ESCALATE_AFTER_SECONDS` push directly from THIS process —
# never through the notifier — so a dead notifier tick is no longer a single
# point of failure for this one condition. A plain JSON marker file, same
# pattern as `roll_pending.json` (`RollPending`) one level up: at most one
# self-cordon reason is ever active at a time, keyed by a wall-clock
# `first_seen_at` this module controls directly rather than trusting
# `drive_escalations.created_at`.
#
# #3413 update: `record_drive_escalation`'s `created_at=excluded.created_at`
# above is no longer unconditional — an unbroken same-reason renewal now
# PRESERVES it (`_record_drive_escalation_local`'s #3413 fix), so
# `drive_escalations.created_at` itself now answers "how long has this
# reason held" too, and `coord drive-queue status` shows it. This marker
# file stays: it exists to DRIVE a one-time push past a threshold with its
# own retry bookkeeping (`escalated_at`), which a bare timestamp field
# cannot do on its own — but the excuse for not trusting
# `drive_escalations.created_at` at all, given above, no longer holds.
_SELF_CORDON_STATE_FILENAME = "self_cordon_escalation.json"

#: How long the SAME drift reason must persist, unbroken, before this tick
#: pushes its own direct escalation. ~30 min per #2572 — long enough that a
#: transient/one-tick drift (a build, or an interactive `coord test` run
#: briefly checking out a branch on the shared checkout — see
#: `_fetch_editable_drift`'s docstring) never pages, short enough that it
#: still catches the 2026-08-22 incident's 40-minute window well before the
#: 11-hour outage it was part of.
SELF_CORDON_ESCALATE_AFTER_SECONDS = 1800

#: #2572's own escalation key — deliberately NOT `QUEUE_ALERT_REPO`/
#: `QUEUE_ALERT_ISSUE` (the routine per-tick `plan.alert` record, rewritten
#: every tick — see above) and NOT `ROLL_PENDING_ALERT_REPO`: a distinct slot
#: so this escalation persists independently of whatever the rest of the
#: tick's ordinary alert handling does to its own key.
SELF_CORDON_ALERT_REPO = "(drive-queue-self-cordon)"
SELF_CORDON_ALERT_ISSUE = 0
SELF_CORDON_ALERT_STAGE = "self-cordon"


def _self_cordon_state_path() -> Path:
    """Absolute path to the self-cordon persistence marker.

    ``$COORD_SELF_CORDON_STATE`` overrides it — same test-isolation seam as
    :func:`roll_pending_path`; never let a test touch the operator's real
    ``~/.coord/self_cordon_escalation.json``.
    """
    import os  # noqa: PLC0415

    from coord.platform_paths import default_coord_dir  # noqa: PLC0415

    override = os.environ.get("COORD_SELF_CORDON_STATE")
    if override:
        return Path(override).expanduser()
    return default_coord_dir() / _SELF_CORDON_STATE_FILENAME


def _read_self_cordon_state() -> dict | None:
    """The current marker, or ``None``.

    Fail-soft on anything unreadable — same posture as
    :func:`read_roll_pending`: a marker this can't parse must read as "no
    persistence tracked yet", never as a reason to stop the tick or raise.
    """
    path = _self_cordon_state_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if not raw.strip():
        return None
    try:
        data = _json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _write_self_cordon_state(data: dict) -> None:
    path = _self_cordon_state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_json.dumps(data, sort_keys=True), encoding="utf-8")
    except OSError:
        pass


def _clear_self_cordon_state() -> None:
    try:
        _self_cordon_state_path().unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _push_self_cordon_escalation(
    reason: str, *, age_seconds: float, config_path: Path | None
) -> bool:
    """The actual out-of-band push (#2572) — direct from THIS process, never
    routed through `coord notifier`'s own tick.

    Records into ``drive_escalations`` under :data:`SELF_CORDON_ALERT_REPO`
    (so ``coord drive-queue status`` / ``list_drive_escalations`` / the
    TUI's escalations panel show it like any other row), AND attempts a live
    ntfy push using the SAME transport/config `coord notifier` uses
    (``notifications:`` in coordinator.yml) — best-effort, never raises: a
    broken import/config or a failed record never takes the tick down with
    it, same isolation rule docs/NOTIFIER.md states for the notifier's own
    tick.

    Returns whether the caller may treat this occurrence as "escalated"
    (mark ``escalated_at`` so it does not fire again): ``True`` when the
    ntfy push actually landed, or when there was no push to *attempt*
    because notifications are disabled/unconfigured — a legitimate reason,
    not a failure. ``False`` when a push was attempted and failed (a
    transient ntfy outage, a raised exception building/sending it), so the
    caller leaves the marker unescalated and the next tick retries — same
    policy `coord.notifier.service.deliver`'s docstring states: "A failed
    send is not ledgered... an ntfy server that was down for an hour costs
    a delayed notification, not a lost one." Recording this push as
    escalated regardless of outcome would forfeit it permanently the moment
    a transient failure lined up with the 30-minute threshold — precisely
    the "the one channel that was supposed to reach a human silently
    didn't" failure class #2572 exists to close, one layer down.

    Deliberately bypasses quiet hours (unlike the notifier's own digest
    path, `coord.notifier.digest`) — this fires at most once per persisted
    incident, only after 30 minutes of an unbroken self-cordon, which is
    exactly the class of "time-critical, the system knows and the operator
    doesn't" event #1632's own quiet-hours doc calls out as the deliberate
    exception, not a routine notification an operator would want batched
    until morning.
    """
    from coord.state import record_drive_escalation  # noqa: PLC0415

    detail = (
        f"self-cordon has held for {age_seconds / 60:.0f}+ minutes with the "
        f"same reason and no operator action recorded: {reason}"
    )
    try:
        record_drive_escalation(
            SELF_CORDON_ALERT_REPO,
            SELF_CORDON_ALERT_ISSUE,
            stage=SELF_CORDON_ALERT_STAGE,
            reason=detail,
            gate_readings=f"age_seconds={age_seconds:.0f} | reason={reason}",
            proposed_command="git -C <repo_root> checkout main",
        )
    except Exception as exc:  # noqa: BLE001 — an escalation table that
        # cannot be written must not take the message down with it (mirrors
        # `_escalate_roll_pending_expired`'s identical guard just above this
        # function, and this function's own docstring promise to "never
        # raise").
        click.echo(f"  (could not record the self-cordon escalation: {exc})", err=True)
    click.echo(f"warning: {detail}", err=True)

    try:
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.notifier.models import Message  # noqa: PLC0415
        from coord.notifier.transport import build_transport, safe_send  # noqa: PLC0415

        cfg = _load_config(config_path)
        notif = getattr(cfg, "notifications", None)
        if notif is None or not getattr(notif, "enabled", False):
            # Nothing configured to push through — a legitimate reason not
            # to escalate-and-retry, same as `build_transport`'s own
            # "half-configured notifier is a notifier that says nothing"
            # fallback.
            return True
        transport = build_transport(notif)
        result = safe_send(
            transport,
            Message(
                title="coord drive-queue: stuck self-cordon",
                body=detail,
                tags=("rotating_light",),
                priority=4,
            ),
        )
        if not result.ok:
            click.echo(
                "  (self-cordon escalation push failed, will retry next "
                f"tick: {result.error or 'unknown transport failure'})",
                err=True,
            )
            return False
        return True
    except Exception as exc:  # noqa: BLE001 — this is an ADDITION on top of
        # the drive_escalations record above, which has already been
        # attempted by this point; a broken import/config here must never
        # take the tick down with it (same isolation rule docs/NOTIFIER.md
        # states for the notifier's own tick) — but it also means the push
        # itself never happened, so treat it like any other failed send:
        # retry next tick rather than forfeiting it silently.
        click.echo(f"  (could not push the self-cordon escalation: {exc})", err=True)
        return False


def _escalate_persistent_self_cordon(
    drift_reason: str, *, now: float, config_path: Path | None
) -> None:
    """Track how long *drift_reason* (``plan.drift_reason`` — empty when no
    self-cordon is active) has held, unbroken, and push once it crosses
    :data:`SELF_CORDON_ESCALATE_AFTER_SECONDS` (#2572).

    Deliberately separate from the routine `plan.alert` recording a few
    lines below this function's call site (which re-records the SAME
    reason, with a refreshed timestamp, every single tick — see this
    module's header comment above `_SELF_CORDON_STATE_FILENAME` for why
    that can't answer "how long has this been going on").
    """
    if not drift_reason:
        _clear_self_cordon_state()
        return

    state = _read_self_cordon_state()
    if not isinstance(state, dict) or state.get("reason") != drift_reason:
        # First tick with this exact reason (or the very first self-cordon
        # ever recorded on this host) — start the clock, nothing to push yet.
        _write_self_cordon_state(
            {"reason": drift_reason, "first_seen_at": now, "escalated_at": None}
        )
        return

    first_seen_at = state.get("first_seen_at")
    if not isinstance(first_seen_at, (int, float)):
        # Corrupt/hand-edited marker — restart the clock rather than guess.
        _write_self_cordon_state(
            {"reason": drift_reason, "first_seen_at": now, "escalated_at": None}
        )
        return

    age_seconds = max(0.0, now - first_seen_at)
    if age_seconds < SELF_CORDON_ESCALATE_AFTER_SECONDS:
        return
    if state.get("escalated_at") is not None:
        # Fire once per persisted occurrence — mirrors `coord notifier`'s own
        # "once per subject per condition, for ever" rule (docs/NOTIFIER.md)
        # so a stuck self-cordon does not re-page every tick for the rest of
        # its lifetime.
        return

    pushed = _push_self_cordon_escalation(
        drift_reason, age_seconds=age_seconds, config_path=config_path
    )
    if not pushed:
        # Push attempted and failed (transient ntfy outage, a raised
        # exception) — leave the marker as-is (`escalated_at` still `None`)
        # so the very next tick retries rather than forfeiting this
        # occurrence for the lifetime of the persisted reason (#2572 review).
        return
    state = dict(state)
    state["escalated_at"] = now
    _write_self_cordon_state(state)


# ── #3413 defect 2: a tick that never EVALUATES must not report success ─────
#
# The incident's second, more dangerous half: `coord-drive-queue.timer` was
# `active`, fired every ~3 minutes, and every `coord-drive-queue.service` run
# reported `Result=success` — yet queue rows went 23-60 minutes without a
# single re-evaluation (`reason_at` ages of 1401s/3609s/3609s), and a
# hand-run `coord drive-queue tick` launched on the first attempt the moment
# someone tried it.
#
# WHAT THIS DELIBERATELY DOES *NOT* CLAIM (#3413 review round 2). An earlier
# attempt at this guard asserted a specific root cause — "the LockBusy branch
# below is where every tick went" — and keyed its detection on how long an
# UNBROKEN lock-contention streak had run. That is wrong twice over, and the
# deployed unit's own config is what makes it wrong:
#
#   * `deploy/coord-drive-queue.service` sets `TimeoutStartSec=300`, so
#     systemd SIGTERM/SIGKILLs the whole `coord drive-queue tick` process at
#     300s. `coord/filelock.py`'s module docstring spells out the
#     consequence: `flock` "is released by the kernel when the holding
#     process dies", so a *systemd-invoked* tick cannot hold this lock much
#     past ~300s no matter how hard it hangs. A 600s unbroken-contention bar
#     was therefore unreachable for the very failure mode it was written for.
#   * Worse, a streak that resets on every successful acquire cannot see the
#     pattern the evidence actually supports. A tick that hangs, gets killed
#     at 300s, and is replaced 180s later by a fresh tick that hangs on the
#     IDENTICAL bug never accumulates more than a few minutes of contention
#     — each new (doomed) holder resets the clock — while the queue still
#     goes unevaluated for the better part of an hour. The incident's
#     journal reported `Result=success`, not `Result=timeout`/`signal`,
#     which does not fit a single 300s-killed holder either.
#
# So this guard is deliberately CAUSE-AGNOSTIC. It does not care whether a
# tick lost the race for the lock, hung inside `plan_tick`, hung in a board
# read, was killed by `TimeoutStartSec`, or short-circuited on some path not
# yet written. It measures the ONE quantity the incident is actually defined
# by and that every surface in the report agreed on: HOW LONG SINCE ANY TICK
# LAST COMPLETED A REAL EVALUATION OF THE QUEUE. That is a single timestamp
# on disk, not a per-process streak, so it SURVIVES ACROSS SEPARATE HOLDER
# PIDs — a fresh process inheriting the same hang inherits the same clock,
# which is exactly the case the streak version could never catch.
#
# `_note_drive_queue_evaluation` stamps it immediately after `plan_tick`
# returns — the moment rows have provably been re-evaluated and their
# `reason_at` re-stamped. Every tick checks it BEFORE doing anything else.
#
# Ruling in/out the systemd-vs-thin-client difference the issue also asks
# about: `_fetch_cordons()` (`coord.machine_pause.cordons()`) is
# daemon-aware — a thin client routes over HTTP to the daemon's `/pause`
# endpoint, which itself calls the identical `local_cordons()` this systemd
# unit calls in-process when it IS the daemon host (no `board_service`
# configured for itself, per `coord.machine_pause`'s own module docstring).
# Both paths resolve to the SAME on-disk cordon store on the SAME host with
# no divergent view possible — so a stale CORDON READ is ruled out as the
# cause. A tick that never reaches the cordon check at all is not, and that
# is precisely what this measures.

#: How long the queue may go without a completed evaluation before a tick
#: treats it as a defect rather than as quiet health (#3413).
#:
#: RECONCILED AGAINST THE DEPLOYED UNIT, which is the whole point — see the
#: section comment above for why the previous 600s bar was unreachable.
#: Worst-case LEGITIMATE gap between two completed evaluations, adding up
#: `deploy/coord-drive-queue.service` + `deploy/coord-drive-queue.timer`:
#:
#:     TimeoutStartSec=300     one tick hangs and is killed by systemd
#:   + OnUnitActiveSec=3min    the timer's own cadence before the next fire
#:   + AccuracySec=15s         the timer's permitted slop
#:   + ~120s                   that next tick's own `_LAUNCH_TIMEOUT_SECONDS`
#:   ─────────────
#:   ≈ 615s
#:
#: 900s therefore tolerates ONE full hang-and-recover cycle with ~5 minutes
#: of margin, and trips on the second — while still firing FAR inside the
#: 23-60 minutes of row staleness the incident actually ran up. Unlike a
#: contention streak, nothing resets this short of an evaluation that really
#: completed, so the repeated-hang pattern crosses it on schedule.
#:
#: RECONCILED AGAINST `ROLL_PENDING_DEFAULT_TTL_SECONDS` (3600s) TOO, which
#: is the other deployed bound this has to survive and the one that makes
#: the naive version of this guard unable to fail at all.
#:
#: An active `RollPending` marker forces `reconcile_only` on EVERY periodic
#: tick (`coord.commands.drive_queue`'s tick body) for up to a full hour
#: before `_escalate_roll_pending_expired` treats it as stuck — and a
#: capacity-0 tick returns at `plan_tick`'s step 3, BEFORE the step-4
#: `waiting` walk that is the only thing that re-stamps a row's `reason_at`.
#: That window (up to 3600s) covers the incident's entire observed staleness
#: range (1401-3609s) almost exactly, and the incident happened during a live
#: roll to v0.5.502 with the daemon host itself cordoned for it — precisely
#: the condition that arms a marker. So a first cut of this guard that
#: stamped the clock on every completed tick would have been reset by each of
#: those roll-held ticks and could never have crossed a 900s bar, for what is
#: at least as plausible a cause as anything else considered here.
#:
#: Rather than inflate 900s past 3600s — which would have thrown away the
#: fast detection this exists for, in every non-roll case — the clock PAUSES
#: for deliberate holds instead of resetting: `_note_drive_queue_hold`
#: credits held time, `_note_drive_queue_evaluation` (a real step-4 walk) is
#: the only thing that zeroes it. See `_drive_queue_evaluation_staleness`.
#: A roll can therefore hold the queue for its full hour without tripping
#: this, and the instant the hold lifts the clock RESUMES from where it
#: paused rather than starting over — so a queue that comes out of a roll
#: and then silently fails to walk still trips 900s later, not 900s after a
#: hold it has already left.
#:
#: The holds themselves stay bounded by their OWN, louder guards rather than
#: by this one: `ROLL_PENDING_DEFAULT_TTL_SECONDS` + `_escalate_roll_pending_
#: expired` + the cumulative `RollLedger` bound for a pending roll,
#: `_escalate_persistent_self_cordon` (30 min) for a fleet-scoped HELD gate
#: or self-cordon. Being at capacity is not bounded at all, because it is
#: the queue working exactly as intended.
DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS = 900.0

#: The most "the queue was deliberately held" one tick may excuse (#3413).
#:
#: A hold is only ever OBSERVED at the instant a tick completes under it, so
#: only the gap BETWEEN two observed-held ticks is ever credited at all (see
#: `_note_drive_queue_hold`). Capping even that keeps a single held tick from
#: excusing an unbounded silence: if two consecutive held ticks are more than
#: a full window apart, ticks were MISSING in between, and missing ticks are
#: not a hold — that is the very defect this measures.
DRIVE_QUEUE_HOLD_CREDIT_CAP_SECONDS = DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS

_DRIVE_QUEUE_EVALUATION_FILENAME = "drive_queue_evaluation.json"

#: #3413's own escalation key — distinct from `QUEUE_ALERT_REPO` (the
#: routine per-tick `plan.alert`, which by definition cannot be written by a
#: tick that never reached `plan_tick`) and from
#: `SELF_CORDON_ALERT_REPO`/`ROLL_PENDING_ALERT_REPO`: one slot per
#: independent "this must be loud" condition, same pattern as both.
EVALUATION_STALE_ALERT_REPO = "(drive-queue-not-evaluating)"
EVALUATION_STALE_ALERT_ISSUE = 0
EVALUATION_STALE_ALERT_STAGE = "queue-not-evaluating"


def _drive_queue_evaluation_path() -> Path:
    """Absolute path to the last-completed-evaluation marker (#3413).

    ``$COORD_DRIVE_QUEUE_EVALUATION_STATE`` overrides it — same
    test-isolation seam as :func:`roll_pending_path`/`_self_cordon_state_path`;
    never let a test touch the operator's real
    ``~/.coord/drive_queue_evaluation.json``.
    """
    import os  # noqa: PLC0415

    from coord.platform_paths import default_coord_dir  # noqa: PLC0415

    override = os.environ.get("COORD_DRIVE_QUEUE_EVALUATION_STATE")
    if override:
        return Path(override).expanduser()
    return default_coord_dir() / _DRIVE_QUEUE_EVALUATION_FILENAME


def _read_drive_queue_evaluation() -> dict | None:
    """The current marker, or ``None``.

    Fail-soft on anything unreadable — same posture as
    :func:`_read_self_cordon_state`: a marker this can't parse must read as
    "no evaluation clock yet", never as a reason to change the tick's exit
    code.
    """
    path = _drive_queue_evaluation_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if not raw.strip():
        return None
    try:
        data = _json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _write_drive_queue_evaluation(data: dict) -> None:
    path = _drive_queue_evaluation_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_json.dumps(data, sort_keys=True), encoding="utf-8")
    except OSError:
        pass


def _fresh_evaluation_state(now: float) -> dict:
    """The marker as it looks right after a real walk (#3413)."""
    return {
        "last_evaluated_at": now,
        "escalated_at": None,
        # Held-time accounting, all relative to `last_evaluated_at` above and
        # therefore all zeroed by the same walk that sets it.
        "held_seconds": 0.0,
        "held_since": None,
        "held_reason": "",
    }


def _note_drive_queue_evaluation(now: float) -> None:
    """Stamp "a tick just completed a real WALK of the queue" (#3413).

    Called after :func:`coord.drive_queue.plan_tick` returns AND ONLY WHEN
    ``plan.walked_queue`` is true — not on entry, not merely on "the process
    started", and (the #3413 review's blocking finding) not on a tick that
    completed without reaching the walk at all. Step 4 is the step that
    visits every ``waiting`` row and produces the writes that re-stamp their
    ``reason_at``, so ``walked_queue`` is the earliest point the claim in
    this function's name is actually true. A tick that dies, hangs until
    `TimeoutStartSec` kills it, or returns early from one of `plan_tick`'s
    five pre-walk exits deliberately leaves the previous stamp in place,
    which is what lets the NEXT tick — a different process entirely — see
    the gap.

    Also drops ``escalated_at`` and the held-time accounting: a completed
    walk ends whatever staleness episode was in progress, so a later episode
    escalates afresh instead of being deduplicated against a resolved one.
    """
    _write_drive_queue_evaluation(_fresh_evaluation_state(now))


def _note_drive_queue_hold(now: float, reason: str) -> None:
    """Record "a tick completed, but deliberately did not walk the queue".

    #3413's answer to the review finding that the old unconditional stamp was
    blind to `reconcile_only` — most importantly the roll-pending-forced kind,
    which can hold every tick for up to `ROLL_PENDING_DEFAULT_TTL_SECONDS`
    (3600s, a full hour) while rows' `reason_at` ages exactly as it did in the
    incident.

    The distinction this draws is the honest one, and it is deliberately NOT
    "did the tick succeed": these ticks succeeded, and they did real work
    (`plan_tick` steps 1/1b reconcile under every one of these holds). What
    they did not do is walk the `waiting` rows, so they may not claim the
    queue was evaluated.

    Crediting rather than stamping is the whole point. The clock PAUSES for
    the held window instead of restarting, so:

    * a legitimate hour-long roll never trips
      :data:`DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS`, and
    * the moment the hold lifts, the clock resumes from where it paused —
      a queue that comes out of a roll and then silently stops walking is
      caught one window later, not one window after a hold it has left.

    An unbroken reset (what a naive "stamp a different key" fix would do)
    would restore exactly the blindness the review rejected.
    """
    state = _read_drive_queue_evaluation()
    if not isinstance(state, dict) or not isinstance(
        state.get("last_evaluated_at"), (int, float)
    ):
        # No baseline to pause against — seed one, same posture as
        # `_drive_queue_evaluation_staleness`. A hold is not evidence the
        # queue is broken, so it must not manufacture staleness either.
        _write_drive_queue_evaluation(_fresh_evaluation_state(now))
        return
    state = dict(state)
    accrued = state.get("held_seconds")
    if not isinstance(accrued, (int, float)) or accrued < 0:
        accrued = 0.0
    previous = state.get("held_since")
    if isinstance(previous, (int, float)):
        # A hold was already observed; the gap since that observation is
        # credibly held time.
        credit = min(max(0.0, now - float(previous)), DRIVE_QUEUE_HOLD_CREDIT_CAP_SECONDS)
    else:
        # FIRST tick to observe this hold: it establishes the epoch and
        # excuses NOTHING. Only time between two observed-held ticks is
        # credited, never the gap back to the last walk — that gap is
        # exactly where a queue that silently stopped walking BEFORE a roll
        # was armed would hide, and crediting it would re-open the blindness
        # this whole mechanism exists to close. The cost is that the first
        # ~one tick interval of every genuine hold counts against the clock,
        # which is far inside the 900s bar.
        credit = 0.0
    state["held_seconds"] = float(accrued) + credit
    state["held_since"] = now
    state["held_reason"] = reason
    _write_drive_queue_evaluation(state)


def _drive_queue_evaluation_staleness(now: float) -> float:
    """Seconds the queue has gone UNWALKED, excluding deliberate holds (#3413).

    ``(now - last_evaluated_at) - held_seconds``: wall-clock since the last
    real walk, minus the time a tick actually observed the queue to be
    deliberately held (see :func:`_note_drive_queue_hold`). Held time is
    subtracted rather than resetting the baseline, so a hold pauses this
    clock and never rewinds it.

    Seeds the marker at *now* (returning ``0.0``) when there is none — a
    fresh install, or a host whose marker was wiped, has no baseline to
    measure against and must not be reported as stale on the strength of a
    missing file. The seed gives the very next tick a real baseline, so a
    host that is wedged from its first tick onward still trips the guard one
    full window later rather than never.
    """
    state = _read_drive_queue_evaluation()
    last = state.get("last_evaluated_at") if isinstance(state, dict) else None
    if not isinstance(last, (int, float)):
        _write_drive_queue_evaluation(_fresh_evaluation_state(now))
        return 0.0
    held = state.get("held_seconds") if isinstance(state, dict) else None
    if not isinstance(held, (int, float)) or held < 0:
        held = 0.0
    return max(0.0, (now - float(last)) - float(held))


def _escalate_stale_drive_queue_evaluation(
    *,
    age_seconds: float,
    now: float,
    config_path: Path | None,
    blocked: bool,
    dry_run: bool = False,
) -> None:
    """Push a durable, visible escalation once the queue has gone
    :data:`DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS` without a completed
    evaluation (#3413).

    Mirrors `_escalate_persistent_self_cordon`'s shape, one condition
    earlier: that function escalates a `plan_tick` finding that keeps
    recomputing to the same answer tick after tick; this one escalates the
    queue not being evaluated AT ALL, whatever the reason.

    ``blocked`` distinguishes the two callers, because they warrant
    different operator advice and different exit codes:

    * ``True``  — this tick could not even take the lock, so it is itself a
      pure no-op on top of an already-stale queue. The caller raises, so the
      systemd unit reports `Result=exit-code` instead of `Result=success`.
    * ``False`` — this tick DID take the lock and is about to evaluate. The
      staleness is a report on the window that just elapsed, not a reason to
      fail a run that is doing real work; the caller carries on. If this
      tick then hangs too, `TimeoutStartSec` makes that loud on its own
      (`Result=timeout`), and the next tick sees the same unmoved stamp.

    Fires once per staleness episode (``escalated_at`` gates re-firing);
    :func:`_note_drive_queue_evaluation` clears that gate the moment an
    evaluation completes, so a recurrence escalates again.

    Under ``dry_run`` the warning is still printed — it is the single most
    useful thing `tick --dry-run` can tell an operator who reached for it
    because the queue went quiet — but nothing durable is written and no
    push is sent, because `--dry-run`'s contract is that it takes no
    external action. The dedup marker is left untouched too, so a real tick
    still escalates properly afterwards.
    """
    from coord.state import record_drive_escalation  # noqa: PLC0415

    state = _read_drive_queue_evaluation() or {}
    if state.get("escalated_at") is not None and not dry_run:
        return
    if dry_run:
        tail = (
            "this is a --dry-run, so nothing has been recorded or pushed — "
            "run `coord drive-queue tick` for real to act on it."
        )
    elif blocked:
        tail = (
            "this tick could not take the drive-queue lock either, so it "
            "changed nothing and is failing rather than reporting success."
        )
    else:
        tail = (
            "this tick did take the lock and is evaluating now, but the "
            "window above went unevaluated."
        )
    detail = (
        f"no drive-queue tick has walked the queue in "
        f"{age_seconds / 60:.0f}+ minutes, while coord-drive-queue.timer "
        "fires every ~3 minutes (deploy/coord-drive-queue.timer) — so "
        "ticks have been running and returning without evaluating a single "
        "queue row, which reads from every operator surface as a queue that "
        "is simply idle (#3413). Time the queue was DELIBERATELY held (a "
        "pending roll, a release cordon, a fleet-scoped deploy gate, being "
        "at capacity, --reconcile-only) is already excluded from that "
        f"figure, so this is not a roll in progress. {tail} Check "
        "`systemctl --user status "
        "coord-drive-queue.service` for Result=timeout/signal (a tick "
        "hanging past TimeoutStartSec=300 and being killed), `coord "
        "drive-queue status` for a queue alert whose age exceeds the tick "
        "interval, and `coord drive-queue tick --dry-run` for what a live "
        "evaluation actually says."
    )
    if dry_run:
        # `--dry-run` promises no external action: warn, write nothing.
        click.echo(f"warning: {detail}", err=True)
        return
    try:
        record_drive_escalation(
            EVALUATION_STALE_ALERT_REPO,
            EVALUATION_STALE_ALERT_ISSUE,
            stage=EVALUATION_STALE_ALERT_STAGE,
            reason=detail,
            gate_readings=f"seconds_since_last_evaluation={age_seconds:.0f}",
            proposed_command="systemctl --user restart coord-drive-queue.service",
        )
    except Exception as exc:  # noqa: BLE001 — an escalation table that cannot
        # be written must not take the message down with it, same guard
        # `_escalate_roll_pending_expired`/`_push_self_cordon_escalation` use.
        click.echo(f"  (could not record the stale-evaluation escalation: {exc})", err=True)
    click.echo(f"warning: {detail}", err=True)

    # Best-effort live push, same transport/isolation contract
    # `_push_self_cordon_escalation` uses just above — a broken/unconfigured
    # notifier must never take the tick down with it, but a genuinely failed
    # send (as opposed to "nothing configured") must leave `escalated_at`
    # unset so the NEXT tick in this same episode retries rather than
    # forfeiting the one channel most likely to actually reach someone while
    # unattended.
    pushed = True
    try:
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.notifier.models import Message  # noqa: PLC0415
        from coord.notifier.transport import build_transport, safe_send  # noqa: PLC0415

        cfg = _load_config(config_path)
        notif = getattr(cfg, "notifications", None)
        if notif is not None and getattr(notif, "enabled", False):
            transport = build_transport(notif)
            result = safe_send(
                transport,
                Message(
                    title="coord drive-queue: not evaluating",
                    body=detail,
                    tags=("rotating_light",),
                    priority=4,
                ),
            )
            if not result.ok:
                pushed = False
                click.echo(
                    "  (stale-evaluation escalation push failed, will retry next "
                    f"tick: {result.error or 'unknown transport failure'})",
                    err=True,
                )
    except Exception as exc:  # noqa: BLE001 — this is an ADDITION on top of
        # the drive_escalations record above (already attempted); a broken
        # import/config here must never take the tick down with it, but it
        # also means the push never happened, so treat it like a failed
        # send: retry next tick.
        pushed = False
        click.echo(f"  (could not push the stale-evaluation escalation: {exc})", err=True)

    if not pushed:
        return
    state = dict(state)
    state["escalated_at"] = now
    _write_drive_queue_evaluation(state)


def _fetch_board_payload() -> dict:
    """The raw ``/board`` payload (+ standalone top-ups), untyped.

    Split out of :func:`_fetch_board_view` (#2870) so a caller that needs the
    RAW ``assignments``/``issues`` rows — not `BoardView`'s already-reduced
    per-issue facts — has one place to get them. :func:`coord.
    release_propagate.assess_quiescence` is exactly such a caller (#2870's
    between-legs settle-window re-check for the roll-pending fire condition,
    see :func:`_roll_pending_may_fire`): it reads raw assignment rows
    (``machine_name``/``dispatched_at``/``finished_at``) `BoardView` never
    carries at all.

    Raises whatever the fetch raised — same fail-closed contract as before
    this split.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415
    from coord.drive_state import BoardFetcher  # noqa: PLC0415

    payload = BoardFetcher().fetch()
    if not isinstance(payload, dict):
        raise ValueError(f"board payload is not an object: {type(payload).__name__}")
    # Standalone shape top-up, gated per-key rather than on "issues" alone
    # (#2040: BoardFetcher's own standalone path now supplies "issues" —
    # see coord.drive_state.BoardFetcher._fetch_local — so a single combined
    # gate on that key would silently stop topping up "merge_queue" too,
    # regressing #1891's merge_ci_pending signal on the daemon host). Each
    # top-up is independently gated on board_service being unset so a thin
    # client never reads its own local DB — both keys are always present in
    # the daemon's HTTP projection, even when empty.
    if resolve_board_service() is None:
        top_up: dict = {}
        if "issues" not in payload:
            top_up["issues"] = _local_issue_rows()
        if "merge_queue" not in payload:
            # #1891: same top-up, one table over — see _local_merge_queue_rows.
            top_up["merge_queue"] = _local_merge_queue_rows()
        if top_up:
            payload = {**payload, **top_up}
    return payload


def _fetch_board_view() -> BoardView:
    """Board + live drive sessions, typed.

    Raises whatever the fetch raised — the caller turns that into a fail-closed
    abort.  ``list_drive_sessions()`` is deliberately NOT allowed to fail the
    tick: it returns ``[]`` when tmux is unavailable, and the board's
    ``active_work`` signal still holds the capacity line in that case.

    #2972: also folds in #3060's ``coord.state.leg_counts()`` — the all-time,
    archive-spanning per-issue leg count `_reconcile_running`'s fix-round
    ceiling needs (see `IssueFacts.work_leg_count`). A read failure here must
    not abort a tick that would otherwise succeed, but (2972 review) it must
    ALSO not be swallowed so quietly that the ceiling silently stops firing:

    - Lock contention (:func:`_is_db_locked_error` — the same signature
      :func:`_fetch_board_view_with_retry` already retries the whole read
      for) is deliberately NOT caught here. Catching it at this layer would
      hand back ``work_leg_count=0`` for the rest of the tick instead of
      letting the retry wrapper one level up actually retry the read — one
      layer too early for that machinery to help, per the review. Letting it
      propagate means a transient lock is either recovered by the existing
      retry, or (if retries are exhausted) fails the tick closed, same as
      every other board-read failure — never a silent zero.
    - Anything else (daemon unreachable, a corrupt table, ...) a retry can't
      fix, so that part degrades to every `IssueFacts` reading
      `work_leg_count=0` — same fail-soft posture `effective_max_fix_rounds`
      already takes for an unreadable `pipeline.max_fix_rounds` — but it
      logs a visible warning first, so a persistent failure here reads as
      "ceiling data unreadable" rather than being indistinguishable from
      "this entry's budget is untouched".
    """
    from coord.drive import list_drive_sessions  # noqa: PLC0415
    from coord.state import leg_counts  # noqa: PLC0415

    payload = _fetch_board_payload()
    try:
        counts = leg_counts()
    except Exception as exc:  # noqa: BLE001 — advisory read, see docstring
        if _is_db_locked_error(exc):
            raise
        click.echo(
            f"warning: could not read drive-queue leg counts ({exc}) — "
            "work_leg_count defaulting to 0 this tick, so the #2972 "
            "fix-round ceiling cannot fire for any entry until this clears",
            err=True,
        )
        counts = {}
    return build_board_view(payload, list_drive_sessions(), leg_counts=counts)


def _fetch_exit_reasons(
    entries: list,
) -> tuple[dict[str, str], dict[str, bool], dict[str, bool]]:
    """The drive's own ``drive_exited`` summary — and whether it was
    PERMANENT (a pre-dispatch refusal, or a dead end) — for every ``running``
    entry THIS launch, keyed by entry key (#1845/#1844/#2019).

    ``coord.drive.Driver.run`` already writes the true reason a run stopped —
    a deliberate refusal narrated in full, not just an exit code — to the
    audit trail before it returns. Nothing downstream used to read it, so
    `_reconcile_running`'s "no session, no active work, nothing landed" death
    classifier (which also matches a clean, deliberate exit) always
    overwrote it with a synthesised "drive session died" reason. This is the
    one DB read the shell does to close that gap; `plan_tick`/
    `_reconcile_running` stay pure and just consume the result as data (like
    *probes*).

    Returns ``(reasons, refused, dead_end)``. *reasons* is the summary text,
    same as before #1844. *refused* is ``True`` for a key whose recorded
    ``details.exit_code`` equals ``coord.drive.EXIT_DISPATCH_REFUSED`` — a
    DETERMINISTIC pre-dispatch guard refusal (#1138's oracle-readiness gate,
    #1314's epic-target gate, or any other check `coord assign`/`coord
    approve-plan`/`coord fix` raises a plain ``ValueError`` for) rather than
    a transient crash. `_reconcile_running` uses this second mapping to skip
    straight to `blocked` without spending an attempt — see its ``refused``
    branch.

    *dead_end* (#2019) is the same signal for ``coord.drive.EXIT_DEAD_END``:
    the drive's dead-end predicate found the row terminal and unactionable
    and exited on the first poll rather than counting ``no state change``
    against an event that cannot happen. Same disposition as *refused*
    (`blocked`, no attempt spent), separate mapping so the blocked entry's
    ``last_reason`` names the real cause instead of claiming a pre-dispatch
    guard refused something.

    Scoped with ``since=entry.launched_at`` so a stale reason (or refusal)
    from a PRIOR attempt on the same (repo, issue) — the entry's key doesn't
    change across a retry — is never replayed as if it explained the run
    that just ended. An entry with no `launched_at` (a row from before this
    launch was stamped) is skipped; the caller's fallback wording covers it.

    Fail-soft per entry: an unreadable audit table degrades to "no reason
    known for this entry", never aborts the tick — same posture as
    :func:`_local_issue_rows`.
    """
    from coord.audit import query_audit_log  # noqa: PLC0415
    from coord.drive import EXIT_DEAD_END, EXIT_DISPATCH_REFUSED  # noqa: PLC0415

    reasons: dict[str, str] = {}
    refused: dict[str, bool] = {}
    dead_end: dict[str, bool] = {}
    for e in entries:
        if e.state != STATE_RUNNING or e.launched_at is None:
            continue
        try:
            result = query_audit_log(
                event_type="drive_exited",
                repo=e.repo,
                issue=e.issue,
                since=e.launched_at,
                limit=1,
            )
        except Exception:  # noqa: BLE001 — see the fail-soft note above
            continue
        rows = result.get("entries") or []
        if not rows:
            continue
        row = rows[0]
        summary = row.get("summary")
        if summary:
            reasons[e.key] = str(summary)
        details = row.get("details") or {}
        if details.get("exit_code") == EXIT_DISPATCH_REFUSED:
            refused[e.key] = True
        elif details.get("exit_code") == EXIT_DEAD_END:
            dead_end[e.key] = True
    return reasons, refused, dead_end


def _fetch_gate_a_pending(entries: list) -> dict[str, bool]:
    """``{entry_key: still_waiting_on_a_human}`` for every entry parked on a
    missing Gate-A sign-off (#2063).

    The ``(repo_name, milestone_number)`` pair comes out of the park
    reason's own marker (:func:`coord.gate_a.parse_park_marker`), so this is
    a pure board read — no ``gh`` call, and no work at all on a tick where
    nothing is parked that way.

    Fails **closed**: an entry whose verdict can't be read stays parked. The
    cost of being wrong in that direction is a parked row an operator can
    see and release; the cost of being wrong the other way is dispatching
    work against a contract nobody approved, which is the whole issue.
    """
    from coord.gate_a import approval_fingerprint, parse_park_marker  # noqa: PLC0415

    pending: dict[str, bool] = {}
    #: ``None`` marks "the board could not be read for this milestone".
    cache: dict[tuple[str, int], str | None] = {}
    for e in entries:
        if e.state != STATE_PARKED:
            continue
        parsed = parse_park_marker(getattr(e, "last_reason", "") or "")
        if parsed is None:
            continue
        repo_name, milestone_number, parked_fingerprint = parsed
        key = (repo_name, milestone_number)
        if key not in cache:
            try:
                from coord.state import get_gate_a_approval  # noqa: PLC0415

                raw = get_gate_a_approval(
                    repo_name=repo_name, milestone_number=milestone_number
                )
                cache[key] = approval_fingerprint(raw)
            except Exception:  # noqa: BLE001 — fail closed, stay parked
                cache[key] = None
        if cache[key] is None:
            pending[e.key] = True
            continue
        # Resume when the stored verdict has CHANGED since the park — not
        # merely when one exists. A `--changes` verdict refuses too, so
        # "exists" would resume, relaunch, refuse and re-park every tick
        # forever; "changed" bounds it at one relaunch per operator action.
        # The guard itself re-derives the real answer (including the
        # contract-SHA freshness check) on that relaunch, so this predicate
        # deliberately does not duplicate it.
        pending[e.key] = cache[key] == parked_fingerprint
    return pending


def _fetch_size_triage_pending(entries: list) -> dict[str, bool]:
    """``{entry_key: still_waiting_on_the_triage_leg}`` for every entry
    parked on `coord.dispatch.enforce_preflight_guard`'s size-triage-pending
    refusal (#3971, `coord.decomposition_chat.SIZE_TRIAGE_PENDING_MARKER`).

    Re-derives the SAME evidence `enforce_preflight_guard` itself consults
    on its next real invocation — a matching `review_target` row's own
    `status` column (#2096: one question, one answer) — rather than a
    second, independent notion of "is the triage done". Board read only, no
    `gh` call, and no work at all on a tick where nothing is parked this
    way (the common case).

    Reads the raw ``assignments`` rows out of :func:`_fetch_board_payload`
    rather than `coord.state.build_board`, for the #615 reason every other
    reader in this module routes: that fetch answers from the daemon's
    ``GET /board`` when ``board_service`` is configured and from the local
    DB only when it is not, so a thin client sees the real rows instead of
    an empty board. `BoardView` cannot answer this one — it reduces the
    board to per-issue facts and carries no ``review_target`` at all — and
    the triage row is keyed by ``review_target``, not by its issue.

    Fails **closed**, same posture as :func:`_fetch_gate_a_pending`: an
    entry whose triage status can't be confirmed stays parked. Being wrong
    that way costs a parked row an operator can see and release; being
    wrong the other way resumes Work dispatch while a paid triage session
    might still be about to propose splitting this issue into pieces no
    single worker should touch at once. A board the fetch CAN read that
    simply carries no row for this ``review_target`` is a different
    answer, not an unreadable one — nothing is in flight, so the entry
    resumes and the relaunch's own guard call re-derives the verdict.
    """
    from coord.decomposition_chat import (  # noqa: PLC0415
        is_size_triage_pending_reason,
        size_triage_review_target_for,
    )
    from coord.drive_state import TERMINAL_STATUSES  # noqa: PLC0415

    targets = [
        e for e in entries
        if e.state == STATE_PARKED
        and is_size_triage_pending_reason(getattr(e, "last_reason", "") or "")
    ]
    if not targets:
        return {}

    try:
        payload = _fetch_board_payload()
    except Exception:  # noqa: BLE001 — fail closed, stay parked
        return {e.key: True for e in targets}

    rows = payload.get("assignments") or []
    pending: dict[str, bool] = {}
    for e in targets:
        review_target = size_triage_review_target_for(e.issue)
        matches = [
            r for r in rows
            if (r.get("review_target") or "") == review_target
            and (r.get("repo_name") or "") == e.repo
        ]
        pending[e.key] = any(
            str(r.get("status") or "").lower() not in TERMINAL_STATUSES
            for r in matches
        )
    return pending


def _fetch_live_ci_gate(
    entries: list, config_path: Path | None
) -> tuple[dict[str, bool], dict[str, str]]:
    """``({entry_key: still_blocked}, {entry_key: reason})`` for every
    ``parked`` entry whose OWN park reason is CI-shaped
    (#1891/#1892/#2252/#2347) — a FRESH, single-entry re-derivation of the
    SAME gate ``coord merge --plan`` computes, taken live, right now, this
    tick (#2182).

    The second dict (#2347, extended by #2556) carries the reason text
    :func:`coord.merge_queue.entry_gate_status` returned alongside each
    still-blocked verdict, and is handed to :func:`coord.drive_queue.
    plan_tick` as its ``live_ci_gate_reason`` parameter, which now gives it
    a first, decisive job (#2556): when this text carries none of the
    self-refreshing prefixes (``is_ci_pending_reason``/``is_ci_infra_reason``/
    ``is_ci_flaky_reason``/``is_ci_unreadable_reason``), ``plan_tick``
    overrides the first dict's still-blocked verdict into a resume — a
    completed, *failing* CI run must never be indistinguishable from a slow
    one. When it DOES carry one of those prefixes, this reason is used the
    pre-#2556 way: only to rewrite a still-``parked`` entry's
    ``last_reason`` when the fresh reading is specifically "GitHub
    unreachable" (``is_ci_unreadable_reason``) and differs from what is
    currently stored. See ``plan_tick``'s own ``live_ci_gate_reason``
    docstring for the full account.

    THE GAP THIS CLOSES. On the daemon host — the only machine that ever
    runs this tick (``docs/AGENT_OPERATIONS.md``) — ``_fetch_board_view``
    reads the local DB directly and never populates ``merge_plan`` at all
    (see ``_local_merge_queue_rows``'s docstring): it is *computed*, not
    stored, and computing it needs a live ``ci_store``/``gh_ops`` this
    read-only board fetch deliberately does not build. So
    ``IssueFacts.merge_ci_pending_live`` is unconditionally ``False`` on
    every parked entry this tick ever sees, and the ONLY thing that used to
    release such a park was :data:`coord.drive_queue.PARK_STALE_SECONDS` —
    up to 45 minutes — even at the instant CI actually reports, because
    nothing on the read path ever re-checked. claude-coordinator#2159 is
    that gap caught live: at 03:25:46 UTC, ``coord merge --dry-run`` for the
    entry read READY (no gate objection) while ``coord drive-queue list``,
    reading the SAME board a moment later, still read ``parked`` — the two
    surfaces disagreeing about the exact same fact.

    THE FIX. Scoped to the bounded few entries actually sitting in
    ``parked`` on a CI reason right now (typically 0-1, never the whole
    merge queue — see :func:`coord.merge_queue.entry_gate_status`'s
    docstring for why this deliberately does NOT call the whole-queue
    :func:`coord.merge_queue.plan` instead), so paying for a live
    ``gh``-backed check per entry, every ~3-minute tick, is the same
    "small and predictable" cost an operator's own ``coord merge --plan``
    already pays on demand — not the unbounded per-tick GitHub polling
    #1344 removed from the read path.

    Fails OPEN per entry and CLOSED overall in the sense that matters: a key
    simply ABSENT from the returned dict (an unreadable config, a
    ``ci_store`` that failed to build, an entry ``coord.merge_queue.
    load_queue()`` no longer carries, or any other exception) leaves that
    entry to :func:`coord.drive_queue.plan_tick`'s pre-#2182 fallback — the
    #2158 :data:`~coord.drive_queue.PARK_STALE_SECONDS` ceiling — exactly as
    if this function had never run. A transient failure here degrades to
    the OLD (already-shipped, already-bounded) behaviour, never to a wedge
    and never to a wrongly-forced resume.

    Gated on ``resolve_board_service() is None`` (the daemon-host tick,
    same guard :func:`_fetch_board_view` uses for its own local-DB top-up):
    on a thin client the daemon's real ``GET /board`` already carries a live
    ``merge_plan`` section, so ``build_board_view`` already resolves
    ``merge_ci_pending_live=True`` there on its own and this function would
    have nothing to add — worse, ``coord.state.load_board()`` guards against
    being called from a thin client at all (#615).
    """
    from coord.merge_queue import (  # noqa: PLC0415
        is_ci_flaky_reason,
        is_ci_infra_reason,
        is_ci_pending_reason,
        is_ci_unreadable_reason,
    )

    # #4384: `is_ci_flaky_reason` (#2252's "re-running once before treating
    # as broken" park) belongs in this filter for the exact reason the
    # three siblings already are — it is self-refreshing (the rerun's
    # answer can land at any moment) and the docstring above already
    # described it as one of the covered classes. Leaving it out of this
    # OR left every #2252 park unreached by the live re-check below, so it
    # could only ever resume via the 45-minute `PARK_STALE_SECONDS`
    # ceiling (or longer, when the daemon-host tick's own `facts.
    # merge_ci_pending_live` fallback also reads stale) instead of the next
    # poll after the rerun actually completed.
    targets = [
        e for e in entries
        if e.state == STATE_PARKED
        and (
            is_ci_pending_reason(getattr(e, "last_reason", "") or "")
            or is_ci_infra_reason(getattr(e, "last_reason", "") or "")
            or is_ci_flaky_reason(getattr(e, "last_reason", "") or "")
            or is_ci_unreadable_reason(getattr(e, "last_reason", "") or "")
        )
    ]
    if not targets:
        return {}, {}

    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return {}, {}

    try:
        from coord import github_ops as _gh_ops  # noqa: PLC0415
        from coord import merge_queue as _mq  # noqa: PLC0415
        from coord.ci_store import build_ci_store  # noqa: PLC0415
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.state import load_board as _load_board  # noqa: PLC0415

        cfg = _load_config(config_path)
        board = _load_board()
        ci_store = build_ci_store(
            cfg.ci_store.type, host=cfg.ci_store.host, token_env=cfg.ci_store.token_env
        )
        queue_by_key = {
            entry_key(q.repo_name, q.issue_number): q for q in _mq.load_queue()
        }
    except Exception:  # noqa: BLE001 — see the fail-soft note above
        return {}, {}

    overrides: dict[str, bool] = {}
    reasons: dict[str, str] = {}
    for e in targets:
        q = queue_by_key.get(e.key)
        if q is None or not q.pr_number:
            continue
        try:
            status, reason = _mq.entry_gate_status(q, board, cfg, ci_store, _gh_ops)
        except Exception:  # noqa: BLE001 — leave this one entry to the ceiling
            continue
        overrides[e.key] = status != _mq.PLAN_READY
        if reason:
            reasons[e.key] = reason
    return overrides, reasons


def _index_merge_queue_by_key(rows: list, board: Any) -> dict[str, Any]:
    """``{entry_key: row}`` for every *rows* (``coord.merge_queue.QueuedMerge``),
    plus a SECOND key for each row's #1553 *effective* issue when it differs
    from the row's own ``issue_number`` (#3012).

    ``QueuedMerge.issue_number`` is always the assignment's BOOKED-TO issue —
    ``merge_queue.enqueue``/``refresh_entry_assignment`` set it straight from
    ``assignment.issue_number`` — which for an oracle-loop acceptance slice is
    the milestone's tracking/epic issue, never the slice's own issue. A
    drive-queue entry for the slice is keyed on the SLICE issue (`entry_key`
    over the queue row's own `.issue`, `coord/drive_queue.py`), so looking the
    merge row up by that key alone always misses it — reported as "no
    merge-queue row for this entry" (unreadable, "retry might help") even
    though the row exists, is perfectly readable, and may sit in a terminal
    state like `human_required` that no retry will ever change
    (coord-portal#164, 2026-08-31).

    Mirrors ``coord.gates.build_gate_report``'s own resolution (``a.issue_
    number == issue_number or effective_issue_number(a) == issue_number``) by
    cross-referencing each row's ``assignment_id`` against the board to find
    its ``for_issue_number``. Best-effort: a board that can't be walked (a
    bare stub in a unit test, or an ``assignment_id`` with no matching board
    row) just skips the second key — the row stays reachable by its own
    ``issue_number``, exactly as before this fix.
    """
    from coord.models import effective_issue_number  # noqa: PLC0415

    assignments_by_id: dict[str, Any] = {}
    try:
        assignments_by_id = {
            a.assignment_id: a
            for a in (list(board.active) + list(board.completed))
            if getattr(a, "assignment_id", None)
        }
    except Exception:  # noqa: BLE001 — best-effort enrichment only, see docstring
        assignments_by_id = {}

    indexed: dict[str, Any] = {}
    for q in rows:
        indexed.setdefault(entry_key(q.repo_name, q.issue_number), q)
        a = assignments_by_id.get(getattr(q, "assignment_id", None))
        if a is not None:
            effective = effective_issue_number(a)
            if effective and effective != q.issue_number:
                indexed.setdefault(entry_key(q.repo_name, effective), q)
    return indexed


def _resolve_winning_work_row_for_blocked_entry(
    board: Any, repo_name: str, issue_number: int
) -> Any | None:
    """The same-branch "winner" (:func:`coord.merge_queue.
    group_branch_candidates`) among *board*'s completed work for
    ``(repo_name, issue_number)`` — resolved the same way :func:`coord.gates.
    build_gate_report`/:func:`_index_merge_queue_by_key` resolve an
    acceptance-slice's epic-keyed row (#3012): a match on the row's own
    ``issue_number`` OR its :func:`~coord.models.effective_issue_number`.

    ``None`` when *board* carries no matching :data:`~coord.models.
    WORK_LIKE_TYPES` ``done`` row at all — the caller's signal that there is
    genuinely nothing here to evaluate (#3460).
    """
    from coord.models import WORK_LIKE_TYPES, effective_issue_number  # noqa: PLC0415

    from coord import merge_queue as _mq  # noqa: PLC0415

    completed = list(getattr(board, "completed", None) or [])
    matches = [
        a for a in completed
        if getattr(a, "repo_name", None) == repo_name
        and getattr(a, "type", None) in WORK_LIKE_TYPES
        and getattr(a, "status", None) == "done"
        and (
            getattr(a, "issue_number", None) == issue_number
            or effective_issue_number(a) == issue_number
        )
    ]
    if not matches:
        return None
    groups = _mq.group_branch_candidates(matches)
    if not groups:
        return None
    # #3460: matches are already scoped to one (repo, issue) pair, so every
    # group here is on the SAME branch in the overwhelming common case; the
    # rare "the issue's work moved branches across relaunches" shape just
    # picks the first (oldest-seen) branch group's own winner rather than
    # inventing a cross-branch tie-break this sweep has no stake in.
    winner, _superseded = groups[0]
    return winner


def _evaluate_blocked_entry_without_a_queue_row(
    e: Any, board: Any, cfg: Any, gh_ops: Any
) -> tuple[bool, str] | None:
    """#3460's no-queue-row fallback: when neither the queue nor the #2806
    self-heal produced a row for *e*, this is the difference between an
    honest "unreadable" (there is truly nothing to read) and the false one
    the #3460 incident reported — a gate that was, in fact, genuinely still
    shut (quadraui#1081: review request-changes outstanding, Test failed,
    fix rounds exhausted, and — because ``enqueue_approved_work``'s own
    self-heal drops any row that fails the review/smoke gates,
    ``coord/merge_queue.py:4973`` — NO queue row will EVER exist for it).

    Resolves the branch's winning work row directly
    (:func:`_resolve_winning_work_row_for_blocked_entry`) and evaluates it
    with the exact gates :func:`coord.merge_queue.enqueue_approved_work`
    itself checks — :func:`coord.merge_queue.live_gate_entry` (the #2085
    live-anchored synthetic entry) + :func:`coord.merge_queue.
    merge_gate_failures` (the reason-carrying twin of ``passes_merge_gates``,
    #946) — so this can never disagree with what ``enqueue_approved_work``
    itself would have concluded.

    Returns ``(True, reason)`` — CONFIRMED still shut, *reason* naming every
    failing gate — when :func:`merge_gate_failures` finds any. Returns
    ``(False, reason)`` when it finds none: the winning row clears every
    gate this sweep can check without a PR (CI is per-PR only, #1150), which
    mirrors exactly what would make ``enqueue_approved_work`` enqueue it —
    confirmed CLEAR, not "unreadable" (there is nothing left unresolved).
    Returns ``None`` — genuinely nothing to report — only when there is no
    winning work row at all (:func:`_resolve_winning_work_row_for_blocked_entry`
    returns ``None``) or this evaluation itself raises; the caller falls
    back to its own "no merge-queue row" unreadable note for either.
    """
    from coord import merge_queue as _mq  # noqa: PLC0415

    winner = _resolve_winning_work_row_for_blocked_entry(board, e.repo, e.issue)
    if winner is None:
        return None
    repo_cfg = cfg.repo(e.repo)
    if repo_cfg is None:
        return None
    from coord.branch_model import resolve_base_branch_for_issue_number  # noqa: PLC0415

    target_branch = resolve_base_branch_for_issue_number(
        repo_cfg, repo_cfg.github, getattr(winner, "issue_number", 0)
    )
    gate_entry = _mq.live_gate_entry(winner, repo_cfg.github, target_branch, gh_ops)
    failures = _mq.merge_gate_failures(gate_entry, cfg, board, gh_ops=gh_ops)
    if failures:
        return True, _mq.describe_merge_gate_failures(failures)
    return (
        False,
        "the branch's winning work row clears review/smoke/uat with no "
        "merge-queue row yet to check CI against (#3460)",
    )


def _fetch_live_blocked_gate(
    entries: list, config_path: Path | None
) -> tuple[dict[str, bool], dict[str, str], dict[str, str]]:
    """``({entry_key: still_blocked}, {entry_key: gate_reason},
    {entry_key: unreadable_reason})`` for every RE-EVALUABLE ``blocked``
    entry (#2230) — the counterpart of :func:`_fetch_live_ci_gate` above:
    same mechanism, same bound, a different queue state.

    THE SECOND DICT (#3460) is *live_ci_gate*/*live_ci_gate_reason*'s own
    split, mirrored here: whatever reason text produced the first dict's
    bool — from a direct :func:`coord.merge_queue.entry_gate_status` read
    when a queue row exists, or from :func:`
    _evaluate_blocked_entry_without_a_queue_row` when none does — so a
    CONFIRMED still-shut reading is never reported gate-reason-less the way
    the #3460 incident's "unconfirmed probe failure" text was. Present for
    every key also present in the first dict (whichever way it reads);
    absent otherwise, exactly like its CI-gate sibling.

    THE GAP THIS CLOSES. `blocked` used to be terminal: once
    `_reconcile_running` exhausted an entry's attempts, nothing ever asked
    again whether the gate it kept dying against had since cleared — even
    minutes later, even when `coord merge --only` would land it on the first
    try with no objection. quadraui#309 sat `blocked attempts=2` for ~11h on
    exactly that: `coord gates quadraui 309` read `merge: READY` for most of
    the window, and nothing in the queue ever looked again.

    NOT EVERY BLOCKED ENTRY QUALIFIES. `coord.drive_queue.
    is_permanent_block_reason` excludes #1844 (a pre-dispatch guard's
    refusal — deterministic, cannot change on retry) and #2019 (a dead-end
    row — also cannot change): paying for a live `gh`-backed call on either
    would be spending real cost to re-confirm an answer this function
    already knows without asking. Everything else that reached `blocked` —
    chiefly `exhausted`, a drive that died `max_attempts` times for whatever
    reason — is a candidate.

    THE COST. One `coord.merge_queue.entry_gate_status` call — the same live
    backend `coord merge --plan`/`--only` build — per QUALIFYING blocked
    entry, mirroring `_fetch_live_ci_gate`'s exact justification: bounded to
    the (typically 0-2) entries actually sitting in `blocked` right now, not
    the whole queue and not forever — an entry that resumes leaves `blocked`
    and stops costing anything; one confirmed still-shut is untouched and
    re-pays this same bounded cost next tick, identical to how a
    still-CI-pending `parked` entry already does. This no longer holds
    exactly once the #2806 self-heal below fires: `enqueue_approved_work`
    scans the WHOLE `board.completed` list, not just this tick's qualifying
    blocked entries, so an entry that will never earn a queue row (its Work
    never satisfies the review/smoke gates) repeats that full-board scan
    every tick indefinitely rather than paying a bounded per-entry cost —
    accepted for now since `coord serve`'s passive tick already runs the
    same call roughly every `COORD_RECONCILE_INTERVAL` (~30s), far more
    often than this tick's own cadence, so this self-heal is a rare-race
    backstop rather than the common path; revisit with a cooldown/backoff
    per entry if the full-board scan cost ever shows up in practice.

    #2806 SELF-HEAL. A qualifying entry with a real branch/PR behind it can
    still have no ``coord.merge_queue`` row yet — the merge queue is
    populated by ``enqueue_approved_work``, run independently (the board
    daemon's passive tick, or an operator's own ``coord merge``), not by
    this tick — so a board row that turned gate-clear only moments ago can
    race this exact read. `coord merge --only`'s #1845 fix hit the identical
    race and answered it by running `enqueue_approved_work` once, inline,
    before giving up; this mirrors that precedent: when at least one target
    has no queue row, one bounded `enqueue_approved_work(cfg, board)` call
    runs (never more than once per tick, whatever the target count), then
    every such target is looked up again against the refreshed queue before
    this function concedes it has nothing.

    #2806/#3460 VISIBILITY. `_fetch_live_ci_gate`'s sibling docstring, and
    this one before #2806, both described "a key ABSENT" as if it were one
    thing — it is actually several (no work row at all behind a missing
    queue row, that row's own evaluation raising, a queue row whose CI
    can't be confirmed without a PR, `entry_gate_status` raising, or the
    whole fetch failing closed before any entry is even tried) and NONE of
    them used to be logged anywhere, so a run of them looked, from the
    tick's own output, identical to the gate genuinely still being shut.
    Every one is now (a) logged here, so `journalctl` names the actual
    cause instead of silence, and (b) surfaced in the THIRD returned dict,
    keyed by entry, with a short human-readable reason — :func:`coord.
    drive_queue._reconcile_blocked_unreadable` turns a present key there
    into a distinct, operator-visible "could not read this gate" outcome
    instead of folding it into "still shut" the way an absent key from the
    FIRST dict alone always has and still does (see that function's
    docstring for why the two must never render identically).

    #3460's fix is entirely about SHRINKING this third dict's population in
    favour of the first two: the #3460 incident (quadraui#1081) was exactly
    a confirmed-still-shut gate — review request-changes outstanding, Test
    failed — reported as "unreadable" purely because ``enqueue_approved_
    work``'s #2806 self-heal above can never produce a queue row for a work
    row that fails the review/smoke gates (that self-heal enqueues ONLY
    gate-clear work — `coord/merge_queue.py:4973`), and a queue row without
    a PR number used to be conceded unreadable outright even though every
    gate but CI is answerable without one. Both shapes now get a direct
    evaluation first (:func:`_evaluate_blocked_entry_without_a_queue_row`
    for the former; a direct :func:`coord.merge_queue.entry_gate_status`
    call for the latter, since that function only *skips* its CI/epic-
    keyword checks without a PR — #1150 — it doesn't refuse to run without
    one) — "unreadable" is now reserved for when that evaluation itself
    finds genuinely nothing, or raises.

    Same fail-open-per-entry, fail-closed-overall contract as
    `_fetch_live_ci_gate` otherwise: a key ABSENT from the FIRST dict (no
    work row behind a missing queue row, a `ci_store` that failed to build,
    any exception) leaves that entry to `plan_tick`'s cheap board-only
    fallback (`IssueFacts.merge_gate_status`, populated for free on a thin
    client's live `/board`) — which on the daemon-host tick (the only host
    this actually runs on, `docs/DRIVE_QUEUE.md` §2) has no `merge_plan`
    section to read at all, so an absent key there means "no evidence,
    stays blocked, but distinctly reported as unreadable when the third
    dict says why" (`_reconcile_blocked` never guesses at a gate reading).
    """
    targets = [
        e for e in entries
        if e.state == STATE_BLOCKED
        and not is_permanent_block_reason(getattr(e, "last_reason", "") or "")
        # #3874: a row whose `last_reason` still names `_resolve_prereqs`'s
        # own unsatisfiable `after=` verdict
        # (`coord.drive_queue.is_unsatisfiable_prereq_reason`) is
        # `coord.drive_queue._reconcile_blocked_after`'s to resolve, from
        # the `after=` graph, not this probe's: a `waiting` entry that
        # never reached `running` has no branch, no PR and no merge-queue
        # row for THIS sweep to have any opinion about, the identical
        # category error `_reconcile_blocked` itself already refuses to
        # commit (see its own top-of-function guard). Probing it anyway
        # only ever comes back "no merge-queue row" below, reported as an
        # unconfirmed probe failure that implies a retry might help — when
        # the real answer is "wait for the `after=` graph, not a retry".
        and not is_unsatisfiable_prereq_reason(getattr(e, "last_reason", "") or "")
    ]
    if not targets:
        return {}, {}, {}

    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return {}, {}, {}

    try:
        from coord import github_ops as _gh_ops  # noqa: PLC0415
        from coord import merge_queue as _mq  # noqa: PLC0415
        from coord.ci_store import build_ci_store  # noqa: PLC0415
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.state import load_board as _load_board  # noqa: PLC0415

        cfg = _load_config(config_path)
        board = _load_board()
        ci_store = build_ci_store(
            cfg.ci_store.type, host=cfg.ci_store.host, token_env=cfg.ci_store.token_env
        )
        queue_by_key = _index_merge_queue_by_key(_mq.load_queue(), board)
    except Exception as exc:  # noqa: BLE001 — see the fail-soft note above
        log.warning(
            "blocked-gate sweep (#2806): could not build board/config/queue "
            "for this tick's %d qualifying blocked entr%s — every one falls "
            "back to the board-only reading, unreadable: %r",
            len(targets), "y" if len(targets) == 1 else "ies", exc,
        )
        return {}, {}, {}

    # #2806 self-heal: mirror `coord merge --only`'s #1845 fix — a target
    # with no queue row yet may simply not have been enqueued by
    # `enqueue_approved_work` (the board daemon's passive tick, or an
    # operator's own `coord merge`) since its board row turned gate-clear.
    # One bounded call, never more than once per tick.
    if any(queue_by_key.get(e.key) is None for e in targets):
        try:
            _mq.enqueue_approved_work(cfg, board)
            queue_by_key = _index_merge_queue_by_key(_mq.load_queue(), board)
        except Exception as exc:  # noqa: BLE001 — self-heal is best-effort
            log.warning(
                "blocked-gate sweep (#2806): enqueue_approved_work self-heal "
                "failed, continuing with the queue as already loaded: %r", exc,
            )

    overrides: dict[str, bool] = {}
    reasons: dict[str, str] = {}
    unreadable: dict[str, str] = {}
    for e in targets:
        q = queue_by_key.get(e.key)
        if q is None:
            # #3460: the self-heal above never produces a row for a work row
            # that fails the review/smoke gates (`enqueue_approved_work`
            # only enqueues gate-clear work) — exactly the shape this sweep
            # most needs to confirm. Evaluate the branch's winning work row
            # directly before conceding "unreadable".
            resolved = None
            if not is_pre_dispatch_block_reason(getattr(e, "last_reason", "") or ""):
                try:
                    resolved = _evaluate_blocked_entry_without_a_queue_row(
                        e, board, cfg, _gh_ops
                    )
                except Exception as exc:  # noqa: BLE001 — falls to "unreadable" below
                    log.warning(
                        "blocked-gate sweep (#3460): %s — evaluating the "
                        "winning work row directly raised: %r", e.key, exc,
                    )
                    resolved = None
            if resolved is not None:
                shut, reason = resolved
                overrides[e.key] = shut
                reasons[e.key] = reason
                log.info(
                    "blocked-gate sweep (#3460): %s — no merge-queue row, "
                    "but its winning work row evaluates directly: %s",
                    e.key, reason,
                )
                continue
            reason = "no merge-queue row for this entry, even after the self-heal enqueue attempt"
            # #2589/#2635: a genuinely pre-dispatch cause (no branch/PR was
            # EVER created) will never have a merge-queue row, forever — that
            # is already reported distinctly by `coord drive-queue list`'s
            # own #2589 terminal note, and reporting "unreadable" (which
            # reads as "retry might help") on top of it would contradict
            # that note. But #2635 also showed this TEXT classification can
            # be wrong per-run (a retry's own launch dispatched nothing only
            # because an earlier attempt's work was still in flight) — so it
            # only suppresses here, where there is in fact no queue row to
            # contradict it. The instant a queue row (with or without a PR
            # yet) or a probe result exists below, that positive evidence
            # wins outright and this text is never consulted again.
            if not is_pre_dispatch_block_reason(getattr(e, "last_reason", "") or ""):
                unreadable[e.key] = reason
                log.warning("blocked-gate sweep (#2806): %s — %s", e.key, reason)
            continue
        try:
            status, gate_reason = _mq.entry_gate_status(q, board, cfg, ci_store, _gh_ops)
        except Exception as exc:  # noqa: BLE001 — leave this one entry to the fallback
            reason = f"entry_gate_status raised: {exc!r}"
            unreadable[e.key] = reason
            log.warning("blocked-gate sweep (#2806): %s — %s", e.key, reason)
            continue
        if status == _mq.PLAN_BLOCKED:
            # #3460: confirmed still shut regardless of whether *q* carries
            # a PR yet — `entry_gate_status` only *skips* its CI/epic-
            # keyword checks without one (#1150: CI is checked per-PR), it
            # never refuses to evaluate the review/smoke/uat gates that
            # already produced this BLOCKED verdict.
            overrides[e.key] = True
            if gate_reason:
                reasons[e.key] = gate_reason
            continue
        # status == PLAN_READY. Confirmed clear only when a PR exists to
        # confirm CI against — without one, "ready" only means "every gate
        # this call could check without a PR is clear", which is NOT the
        # same claim `_blocked_gate_reading`'s `False` makes to the resume
        # path (#1150 applies to `enqueue_approved_work`'s own enqueue
        # decision, not to promising a live merge would succeed).
        if not q.pr_number:
            reason = "merge-queue row has no PR number yet (CI unverifiable without a PR)"
            unreadable[e.key] = reason
            log.warning("blocked-gate sweep (#2806): %s — %s", e.key, reason)
            continue
        overrides[e.key] = False
    return overrides, reasons, unreadable


def _fetch_live_test_routing_clear(
    entries: list, config_path: Path | None
) -> tuple[dict[str, bool], dict[str, str]]:
    """``({entry_key: now_routable}, {entry_key: human_reason})`` for every
    ``blocked`` entry whose dead end is a Test-stage ROUTING cause (#3695) —
    a sibling of :func:`_fetch_live_blocked_gate` for the one `(#2019)` shape
    that function's own `is_permanent_block_reason` filter deliberately
    excludes: fleet state (a machine merely busy, briefly unhealthy, or
    paused/cordoned at dispatch time), not a deterministic cause.

    THE GAP THIS CLOSES. `coord.dead_end`'s ``test_stage_blocked`` shape
    (#1672/#2019) is classified permanent by `is_permanent_block_reason`,
    so `_reconcile_blocked` never looks at it again — the row sits
    `blocked` forever until an operator runs `coord diagnose <repo> <N>
    --stage test --reset`, 27 times since August per the issue. Most of
    those causes self-clear within minutes on their own; nothing was ever
    asking again.

    THE CHEAP RE-CHECK, reused rather than re-derived (#2096/#2085 "one
    question, one answer"): :func:`coord.smoke.required_caps_from_test_reason`
    recovers the capability list :func:`coord.smoke._report_unroutable_smoke`
    originally embedded in the dead end's reason text, then :func:`coord.
    smoke.test_stage_routable_now` asks the SAME two questions dispatch-time
    `rank_smoke_machines` already answers — a capability-matched, unpaused,
    uncordoned, under-cap machine, cross-checked against the board daemon's
    own cached ``fleet_health`` reading — never a fresh per-candidate
    ``/health`` probe (that is dispatch-time's job, not a once-per-tick
    blocked-row re-check's).

    NOT EVERY BLOCKED ENTRY QUALIFIES. `required_caps_from_test_reason`
    returns ``None`` — and this function then skips the entry, leaving it
    absent from both returned dicts — for every other `(#2019)` shape (a
    guard refusal, a fix-round ceiling, an `after=` prerequisite,
    `test_stage_human_attended`, the #2272 mute-smoke-legs sibling) and for
    the "no machine declares this capability at all" config-gap case
    (scenario (c) in the issue): no amount of re-checking fixes an
    undeclared capability, so treating it as permanent is correct, not a
    bug — `coord.drive_queue.is_test_stage_routing_dead_end_reason` applies
    the identical exclusion on the pure side before ever consulting these
    dicts, so this function's own skip is belt-and-suspenders, not the only
    guard.

    Same fail-open-per-entry, fail-closed-overall contract as
    `_fetch_live_blocked_gate`: any exception while loading config/board, or
    while fetching the board-daemon payload, leaves BOTH dicts empty for
    every target — `_reconcile_blocked_test_routing` then does nothing for
    any of them (no live opinion means no auto-clear), exactly as a thin
    client with no board-service of its own already does nothing here.
    """
    targets = [
        e for e in entries
        if e.state == STATE_BLOCKED
        and is_test_stage_routing_dead_end_reason(getattr(e, "last_reason", "") or "")
    ]
    if not targets:
        return {}, {}

    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return {}, {}

    try:
        from coord import smoke as _smoke  # noqa: PLC0415
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.state import load_board as _load_board  # noqa: PLC0415

        cfg = _load_config(config_path)
        board = _load_board()
    except Exception as exc:  # noqa: BLE001 — see the fail-soft note above
        log.warning(
            "test-routing sweep (#3695): could not build board/config for "
            "this tick's %d qualifying blocked entr%s — every one is left "
            "to the pure side's own cheap board-only fallback: %r",
            len(targets), "y" if len(targets) == 1 else "ies", exc,
        )
        return {}, {}

    try:
        payload = _fetch_board_payload()
    except Exception as exc:  # noqa: BLE001 — health cross-check is best-effort
        log.warning(
            "test-routing sweep (#3695): could not fetch the board payload "
            "for the fleet-health cross-check — continuing with "
            "capability/pause/cordon routing only, no health reading: %r",
            exc,
        )
        payload = None

    clear: dict[str, bool] = {}
    reasons: dict[str, str] = {}
    for e in targets:
        reason = getattr(e, "last_reason", "") or ""
        required_caps = _smoke.required_caps_from_test_reason(reason)
        if required_caps is None:
            continue
        parsed = parse_key(e.key)
        if parsed is None:
            log.warning(
                "test-routing sweep (#3695): %s — key does not parse as "
                "repo#issue, skipping", e.key,
            )
            continue
        repo_name, _issue_num = parsed
        try:
            routable = _smoke.test_stage_routable_now(
                required_caps, repo_name, board, cfg, payload=payload
            )
        except Exception as exc:  # noqa: BLE001 — leave this one entry alone
            log.warning(
                "test-routing sweep (#3695): %s — test_stage_routable_now "
                "raised: %r", e.key, exc,
            )
            continue
        clear[e.key] = routable
        if routable:
            reasons[e.key] = (
                "a capability-matched machine is now free and healthy"
            )
    return clear, reasons


def _fetch_live_credential_routing_clear(
    entries: list, config_path: Path | None
) -> tuple[dict[str, bool], dict[str, str]]:
    """``({entry_key: now_routable}, {entry_key: human_reason})`` for every
    ``blocked`` entry whose cause is a Work-dispatch credential-probe
    refusal (#4004) — the Work-dispatch sibling of
    :func:`_fetch_live_test_routing_clear` immediately above.

    THE GAP THIS CLOSES. `coord.dispatch_liveness.check_dispatch_liveness`'s
    `PREDICATE_MACHINE_UNHEALTHY` refusal is a LIVE `/health`/credential
    probe reading — quadraui#2361 (2026-11-14): precision's probe read
    broken for ~90 minutes while `claude -p` itself worked fine throughout.
    `coord.drive_queue._reconcile_running`'s own early branch (#4004)
    already stops treating this ONE `(#1844)`-shaped refusal as permanent,
    but nothing fed it live evidence to actually self-clear on — this is
    that feed.

    THE CHEAP RE-CHECK, the SAME question dispatch-time routing already
    asks (#2096/#2085 "one question, one answer"): for each qualifying
    entry's repo, every machine `coord.dispatch.
    repo_capable_unpaused_candidates` returns — the SAME candidate filter
    `coord.dispatch.route_work_by_credential` calls at dispatch time, not a
    second hand-copied one — probed with
    `coord.network.claude_credential_reachable`. Clear the moment ANY ONE
    of them passes; this does not need to know which machine was
    originally refused (unlike the Test-stage routing sibling's capability
    recovery, a credential probe has nothing to do with WHICH machine
    failed, only whether ANY capable one is healthy now).

    NOT EVERY BLOCKED ENTRY QUALIFIES. `is_credential_probe_refusal_reason`
    returns `False` — and this function then skips the entry — for every
    other `(#1844)`-shaped refusal (an oracle-readiness/epic-target/TOS
    guard, the other two `check_dispatch_liveness` predicates) — none of
    those self-clear on a machine becoming routable.

    Same fail-open-per-entry, fail-closed-overall contract as
    `_fetch_live_test_routing_clear`: any exception while loading
    config/board, or while probing one entry's candidates, leaves that
    entry (or all of them) absent from both returned dicts — `_reconcile_
    blocked_credential_routing` then does nothing for it, exactly as "no
    live opinion" already means everywhere else in this sweep.
    """
    targets = [
        e for e in entries
        if e.state == STATE_BLOCKED
        and is_credential_probe_refusal_reason(getattr(e, "last_reason", "") or "")
    ]
    if not targets:
        return {}, {}

    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return {}, {}

    try:
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.dispatch import repo_capable_unpaused_candidates  # noqa: PLC0415
        from coord.machine_pause import paused_set  # noqa: PLC0415
        from coord.network import claude_credential_reachable  # noqa: PLC0415

        cfg = _load_config(config_path)
    except Exception as exc:  # noqa: BLE001 — see the fail-soft note above
        log.warning(
            "credential-routing sweep (#4004): could not load config for "
            "this tick's %d qualifying blocked entr%s — every one is left "
            "alone: %r",
            len(targets), "y" if len(targets) == 1 else "ies", exc,
        )
        return {}, {}

    paused = paused_set(cfg.machines)
    clear: dict[str, bool] = {}
    reasons: dict[str, str] = {}
    for e in targets:
        parsed = parse_key(e.key)
        if parsed is None:
            log.warning(
                "credential-routing sweep (#4004): %s — key does not parse "
                "as repo#issue, skipping", e.key,
            )
            continue
        repo_name, _issue_num = parsed
        candidates = repo_capable_unpaused_candidates(repo_name, cfg.machines, paused)
        routable = False
        routable_machine = None
        for m in candidates:
            try:
                if claude_credential_reachable(m):
                    routable = True
                    routable_machine = m.name
                    break
            except Exception as exc:  # noqa: BLE001 — one bad probe skips, not aborts
                log.warning(
                    "credential-routing sweep (#4004): %s — probing %r "
                    "raised: %r", e.key, m.name, exc,
                )
                continue
        clear[e.key] = routable
        if routable:
            reasons[e.key] = f"{routable_machine!r} now probes routable"
    return clear, reasons


def _fetch_live_running_merge_gate(
    entries: list, exit_reasons: Mapping[str, str], config_path: Path | None
) -> tuple[dict[str, bool], dict[str, str]]:
    """``({entry_key: still_blocked}, {entry_key: gate_reason})`` for every
    ``running`` entry whose OWN exit reason THIS tick already names a
    merge-stage death (:func:`coord.drive_queue.is_merge_stage_death_reason`,
    #3577/#4332) — the third sibling of ``_fetch_live_ci_gate``/
    ``_fetch_live_blocked_gate``: same bounded, single-entry
    :func:`coord.merge_queue.entry_gate_status` re-derivation, taken live,
    this tick, against the SAME live backend those two already pay for —
    only against ``running`` entries instead of ``parked``/``blocked`` ones.

    THE GAP THIS CLOSES. ``_reconcile_running``'s #2972 fix-round ceiling is
    a WORK budget; #3577 added an exemption for a death whose own evidence
    already shows no further work/fix leg is even on the table. But
    ``facts.merge_gate_status`` (the board's cached reading) comes from the
    board's ``merge_plan`` section, which the daemon host — the only
    machine ``coord drive-queue tick`` ever runs on — never populates (see
    ``BoardFetcher._fetch_local()``'s own docstring: "Deliberately NOT ...
    backfilled here"). Exactly the gap #2182/#2230 already closed for
    ``parked``/``blocked`` via ``_fetch_live_ci_gate``/
    ``_fetch_live_blocked_gate`` — without THIS fetch, ``_reconcile_running``'s
    exemption has no evidence on the one lane it exists for, and the
    vimcode#1703/PR#1714 incident it was written to close recurs unchanged.

    #4332: the target filter below uses :func:`coord.drive_queue.
    is_merge_stage_death_reason` — the SAME predicate `_reconcile_running`
    gates its exemption on — rather than
    :func:`coord.drive_queue.is_merge_gate_block_reason` alone. Before this,
    a death named only by #4120's deadline-exit shape (own deadline
    exceeded, review approved, Test passed) never made it into *targets* at
    all: no live probe ever ran for it, ``_reconcile_running``'s exemption
    had nothing but the dying drive's own stale text to go on, and the row
    landed ``blocked (#2972)`` every time — the exact claude-coordinator#4332
    incident. Using the shared predicate here means the two call sites can
    no longer drift back out of sync on which shapes count.

    Scoped to the bounded few ``running`` entries whose exit THIS tick
    already named one of these shapes (typically 0-1, never the whole
    queue) — the same "small and predictable" per-tick cost its two
    siblings already pay, not unbounded polling.

    Fails OPEN per entry and CLOSED overall, identically to
    ``_fetch_live_ci_gate``: a key ABSENT from the first dict (an unreadable
    config, a ``ci_store`` that failed to build, no merge-queue row for this
    entry even after the #4332 self-heal enqueue attempt below, a missing PR
    number, or any other exception) leaves that entry to
    ``_reconcile_running``'s own ``facts.merge_gate_status`` fallback — "no
    live evidence this tick, fall back to the board's cached reading" —
    exactly #3577's original (daemon-host-inert, thin-client-live)
    behaviour, never a wedge and never a wrongly-forced exemption.

    #4332: a deadline-exit death can be the FIRST tick this row is ever
    probed with a live backend — unlike the merge-gate-block shapes above
    (which only ever fire after `coord merge` has already tried and failed
    against a queue row that must therefore already exist), nothing
    guarantees `enqueue_approved_work` has run against this entry yet. One
    bounded self-heal call, same mechanism and same "at most once per tick"
    cost ``_fetch_live_blocked_gate``'s own #2806 self-heal already pays,
    covers that: a target still missing a row after it is left to the
    fallback above, honestly, rather than silently skipped as if it had
    never been a target at all.

    Gated on ``resolve_board_service() is None`` for the same reason as its
    two siblings: a thin client's live ``/board`` already carries a
    populated ``merge_plan`` section, so ``facts.merge_gate_status`` already
    answers this for free there.
    """
    targets = [
        e for e in entries
        if e.state == STATE_RUNNING
        and is_merge_stage_death_reason(exit_reasons.get(e.key))
    ]
    if not targets:
        return {}, {}

    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return {}, {}

    try:
        from coord import github_ops as _gh_ops  # noqa: PLC0415
        from coord import merge_queue as _mq  # noqa: PLC0415
        from coord.ci_store import build_ci_store  # noqa: PLC0415
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.state import load_board as _load_board  # noqa: PLC0415

        cfg = _load_config(config_path)
        board = _load_board()
        ci_store = build_ci_store(
            cfg.ci_store.type, host=cfg.ci_store.host, token_env=cfg.ci_store.token_env
        )
        queue_by_key = _index_merge_queue_by_key(_mq.load_queue(), board)
    except Exception:  # noqa: BLE001 — see the fail-soft note above
        return {}, {}

    # #4332 self-heal, mirroring `_fetch_live_blocked_gate`'s own #2806
    # one: a target with no queue row yet may simply not have been
    # enqueued by `enqueue_approved_work` (the daemon's passive tick, or an
    # operator's own `coord merge`) since its board row turned gate-clear —
    # most likely for a deadline-exit target, which (unlike a merge-gate-
    # block target) carries no guarantee a queue row already exists. One
    # bounded call, never more than once per tick.
    if any(queue_by_key.get(e.key) is None for e in targets):
        try:
            _mq.enqueue_approved_work(cfg, board)
            queue_by_key = _index_merge_queue_by_key(_mq.load_queue(), board)
        except Exception:  # noqa: BLE001 — self-heal is best-effort
            pass

    overrides: dict[str, bool] = {}
    reasons: dict[str, str] = {}
    for e in targets:
        q = queue_by_key.get(e.key)
        if q is None or not q.pr_number:
            continue
        try:
            status, reason = _mq.entry_gate_status(q, board, cfg, ci_store, _gh_ops)
        except Exception:  # noqa: BLE001 — leave this one entry to the fallback
            continue
        overrides[e.key] = status != _mq.PLAN_READY
        if reason:
            reasons[e.key] = reason
    return overrides, reasons


def _fetch_live_prereq_terminal(
    entries: list, board: Any, config_path: Path | None
) -> dict[str, bool]:
    """``{dep_key: True}`` for every ``after=`` pre-req the cached board
    cannot yet confirm landed, re-checked LIVE against GitHub (#2602) — the
    recovery-half counterpart of :func:`_fetch_live_ci_gate`/
    :func:`_fetch_live_blocked_gate`: same bounded per-tick mechanism, a
    different question.

    THE GAP THIS CLOSES. ``coord.drive_queue._resolve_prereqs`` trusts
    ``board.facts(dep).landed`` — a periodic ``/board`` build — before
    anything else. When a pre-req has JUST left the queue (its PR merged, its
    issue closed) and that cache hasn't caught up, ``_resolve_prereqs`` falls
    through to its last branch and marks every dependent entry chained
    ``--after`` it PERMANENTLY blocked — recoverable, before this, only by an
    operator ``remove`` + ``add`` (claude-coordinator#2602,
    coord-portal#145/#149/#150, 2026-08-22). This gives that branch one more
    chance: a live, per-dep ``github_ops.work_is_terminal`` read (issue
    closed OR PR merged) — the SAME positive-liveness test
    ``coord.overlap_predict``'s ``terminal_checker`` already uses for the
    sibling ``[branch]`` half of #2602 — taken THIS tick, before
    ``_resolve_prereqs`` ever reaches that branch, and again later in the
    same tick if the entry is instead already sitting ``blocked`` on that
    exact verdict (``coord.drive_queue._reconcile_blocked_after``'s #2602
    widening).

    BOUNDED THE SAME WAY ITS SIBLINGS ARE. Only deps named by an entry
    currently ``waiting`` or ``blocked`` with a non-empty ``after=``, and
    only those the board does NOT already resolve on its own
    (``facts.landed``, ``facts.active_work``, or a ``STATE_DONE`` hit in
    this tick's own pre-reconcile ``states`` — i.e. already known landed)
    make it into a live call. A queue with no unresolved ``after=`` edge
    costs nothing here, same as ``_fetch_live_blocked_gate`` costs nothing
    with no ``blocked`` rows.

    #4480: ``facts.open`` is NOT one of those exclusions on its own — a dep
    whose issue reads open gets its own, separate live call (branch-scoped
    ``pr_is_merged``, never the issue-closed ``work_is_terminal`` call the
    rest of this function makes) rather than being skipped outright, since
    a fork/non-default-branch hand merge leaves the issue open forever and
    ``facts.landed`` has no other way to ever see it land.
    ``states`` is approximated from *entries*' pre-tick ``state`` field
    (cheap, no I/O) rather than threaded from ``plan_tick``'s own
    in-progress reconcile — a false negative here (a dep this approximation
    still calls a live-check target, when the tick's own authoritative
    ``states`` would already have resolved it another way) costs one
    harmless extra ``gh`` read, never a wrong verdict: ``_resolve_prereqs``
    only ever consults this mapping in its OWN final branch, after its own
    ``states``/``facts`` checks have already returned. A false positive (a
    dep this skips that the tick's real walk would have reached the final
    branch for) simply leaves that one dep to the pre-#2602 fallback for
    this tick — caught on the next one.

    #2850 WIDENS THE BOUND, in two ways, both closing the same class of gap
    the incident exposed (a pre-req stuck under a stale/bogus queue row, not
    merely absent from the queue):

    * a dep whose queue row IS present now still gets a live call as long as
      that row isn't already ``STATE_DONE`` — before #2850 any dep present
      in ``states`` at all (``running``, ``waiting``, ``blocked``, ...) was
      excluded outright, on the (pre-#2850) assumption that "still queued"
      meant the local row was trustworthy. A `running` row that outlived the
      drive it named (the #2850 incident: a drive that exited 0 having
      merged, requeued into a `running` row nothing else re-checks) broke
      that assumption; ``coord.drive_queue._resolve_prereqs``'s matching
      #2850 change is what actually consults this for those deps.
    * every ``running`` entry's OWN key is also added as a target when it
      has no live tmux session (``board.live_sessions``) and the board does
      not yet show it landed — i.e. exactly the entries
      ``coord.drive_queue._reconcile_running`` is about to run its
      death/retry diagnosis on THIS tick. That function consults this same
      mapping, keyed by its OWN ``entry.key``, right before it would
      otherwise spend a requeue attempt — the "re-check before requeuing
      anything" half of #2850, independent of whatever (if anything) the
      drive's own exit reason said.
    """
    states = {e.key: e.state for e in entries}
    targets: set[str] = set()
    # #4480: a dep that has NO queue row at all (``dep not in states``) AND
    # reads `facts.open` is excluded from `targets` above (the live call
    # that builds `targets` only ever checks issue-closed, a guaranteed
    # no-op against an issue the cache already shows open) but gets its OWN
    # live probe here instead of being skipped outright: a hand-merged PR
    # into a fork's non-default branch never closes its issue, so
    # `facts.landed` never catches it either — `IssueFacts.landed`'s
    # `merged` witness is populated only from a work-like ASSIGNMENT
    # reaching `status == 'merged'`, which a hand merge with no coordinator
    # assignment behind it never produces. A live, branch-scoped
    # `pr_is_merged` read (`coord.github_ops.pr_is_merged`, the SAME
    # "quadraui case" primitive `IssueFacts.landed`'s own docstring already
    # names) is the only witness that can ever see this.
    #
    # Scoped to `dep not in states` ON PURPOSE, matching exactly the one
    # `_resolve_prereqs` shape this feeds (its `facts.open` branch, reached
    # only when `dep_state is None`): a dep that DOES have a queue row,
    # whatever its state, is a case `_resolve_prereqs` resolves through an
    # entirely different branch before `facts.open` is ever consulted, so a
    # live call for it here would be pure waste — the #2850 bogus-`running`
    # incident this module already handles via `targets` above, not this.
    open_targets: set[str] = set()
    for e in entries:
        if e.state not in (STATE_WAITING, STATE_BLOCKED) or not e.after:
            continue
        for dep in e.after:
            if dep in targets or dep in open_targets or states.get(dep) == STATE_DONE:
                continue
            facts = board.facts(dep)
            if facts.landed or facts.active_work:
                continue
            if facts.open:
                # The #2850 bogus-`running`-row dep (present in `states`
                # under some non-`STATE_DONE` value) is deliberately left
                # OUT of `open_targets` — it already has a real queue row,
                # which is exactly what keeps `_resolve_prereqs` from ever
                # reaching its `facts.open` branch for it at all (that dep
                # resolves through the `dep_state is not None` branch
                # instead, which the `targets`/`work_is_terminal` call
                # below already covers).
                #
                # #4480 review: a `reopened` dep is excluded outright, not
                # just left to the `pr_is_merged` probe below. `IssueFacts.
                # landed` refuses a `merged` witness on purpose while the
                # issue is open and reopened (#3384/#3380) — a second,
                # disagreeing answer to "has this dep landed?" from this
                # branch-scoped live probe would re-release the exact stale
                # merge that guard exists to block (the dep's old
                # `issue-N-*` branch tip is still the merged commit, since
                # no rework has pushed yet). One question, one answer.
                if dep not in states and not facts.reopened:
                    open_targets.add(dep)
                continue
            targets.add(dep)
    # #2850: a RUNNING entry about to be reconciled by `_reconcile_running`'s
    # death/retry logic THIS tick (no live session, and the board's own
    # cached facts don't show it landed) gets the identical live re-check —
    # bounded to exactly the entries that would otherwise risk a requeue.
    for e in entries:
        if e.state != STATE_RUNNING or e.key in targets:
            continue
        if e.key in board.live_sessions:
            continue
        if board.facts(e.key).landed:
            continue
        targets.add(e.key)
    # #3368: a `parked`/`blocked`/`failed` entry's OWN key gets the same
    # live re-check, bounded exactly like the #2850 `running` case just
    # above — the vimcode#1059 incident: a `blocked` row merged out of band
    # (an operator `coord drive` to completion) and stayed `blocked` forever
    # because `coord.drive_queue`'s #2055 re-check trusted only the cached
    # `board.facts(key).landed`, and this key was never added as a live-check
    # TARGET at all when no OTHER entry's `after=` happened to name it (a
    # leaf issue with no dependents chained behind it). Every dependent
    # ALREADY gets a live re-check of its pre-reqs via the loop above; a
    # `blocked`/`parked`/`failed` entry deserves the identical chance to
    # notice its OWN issue landed, whether or not anything is chained after
    # it — same "one question, one answer" reasoning the #2850 widening
    # above already established for `running`.
    for e in entries:
        if e.state not in (STATE_PARKED, STATE_BLOCKED, STATE_FAILED):
            continue
        if e.key in targets:
            continue
        if board.facts(e.key).landed:
            continue
        targets.add(e.key)
    # `STATE_MERGED_PARTIAL` deliberately gets NO entry here (#4218): its
    # own self-heal in `coord.drive_queue` rests on `facts.closed` alone,
    # never a live probe — see that sweep's comment for why a live
    # confirmation landing ahead of the cache would put it at odds with
    # the `#3863` done-row correction pass, which only ever reads the
    # cache.
    if not targets and not open_targets:
        return {}

    try:
        from coord import github_ops as _gh_ops  # noqa: PLC0415
        from coord.commands._common import _load_config  # noqa: PLC0415

        cfg = _load_config(config_path)
        github_by_repo = {r.name: r.github for r in cfg.repos}
    except Exception:  # noqa: BLE001 — see the fail-soft note above
        return {}

    out: dict[str, bool] = {}
    for dep in targets:
        parsed = parse_key(dep)
        if parsed is None:
            continue
        repo_name, issue_number = parsed
        repo_github = github_by_repo.get(repo_name)
        if not repo_github:
            continue
        try:
            # #2639 audit: intentionally left at the default
            # trust_issue_closed=True. `dep` is a drive-queue `repo#issue`
            # key, not a board assignment row, and the branch argument here
            # is always "" (no branch to check against a `--after` pre-req
            # key) — `work_is_terminal`'s `elif branch and pr_is_merged(...)`
            # never fires, so issue-closed IS the only signal this call can
            # ever use. Setting trust_issue_closed=False would make this
            # function permanently return nothing rather than fix a real
            # test-author aliasing bug: a `--after` pre-req is queued by its
            # own issue number (`coord drive-queue add REPO ISSUE`), not a
            # milestone tracking issue, so `issue_number` here is already
            # the dependency's own deliverable.
            if _gh_ops.work_is_terminal(repo_github, issue_number, ""):
                out[dep] = True
        except Exception:  # noqa: BLE001 — leave this one dep to the fallback
            continue
    # #4480: *dep*'s issue reads open on the cached board, so the
    # issue-closed probe above is a guaranteed no-op for it — the only
    # thing worth checking is whether a PR for its OWN branch already
    # merged. There is no stored branch name for a bare `repo#issue` key
    # (unlike a board assignment row), so this discovers it the same way
    # `_fetch_live_dispatch_evidence` discovers an undispatched entry's
    # branch: list the repo's remote branches and match the
    # `issue-{N}-*` naming convention `coord assign` always uses.
    for dep in open_targets:
        parsed = parse_key(dep)
        if parsed is None:
            continue
        repo_name, issue_number = parsed
        repo_github = github_by_repo.get(repo_name)
        if not repo_github:
            continue
        try:
            names = _gh_ops.list_remote_branch_names(repo_github)
        except Exception:  # noqa: BLE001 — leave this one dep to the fallback
            continue
        prefix = f"issue-{issue_number}-"
        for name in names:
            if not name.startswith(prefix):
                continue
            try:
                if _gh_ops.pr_is_merged(repo_github, name):
                    out[dep] = True
                    break
            except Exception:  # noqa: BLE001 — leave this one dep to the fallback
                continue
    return out


def _fetch_stack_candidates(
    entries: list, board: BoardView, config_path: Path | None
) -> "dict[str, StackPrereqFacts]":
    """``{dep_key: StackPrereqFacts}`` for every ``after=`` edge worth a
    LIVE #4497 stacking check this tick — the same bounded, fail-soft
    posture :func:`_fetch_live_prereq_terminal` takes just above: nothing
    here costs anything when no repo has opted into ``pipeline.stacking``
    (``coord.config.StackingConfig``), and otherwise only the deps that
    could plausibly matter (a `waiting` entry's own single remaining
    unmet edge, never every edge of every entry) ever reach a `gh` call.

    Threaded straight into ``plan_tick``'s ``stack_candidates`` parameter,
    which ``coord.drive_queue._resolve_prereqs`` consults for its
    one-level-only stacking pre-check — see both docstrings for the full
    reasoning. Returns ``{}`` on any config/board read failure (advisory,
    best-effort, mirroring :func:`_pipeline_max_fix_rounds_default`'s own
    posture): an empty mapping disables the pre-check entirely for this
    tick, never a false stack.
    """
    try:
        from coord.commands._common import _load_config  # noqa: PLC0415

        cfg = _load_config(config_path)
    except Exception:  # noqa: BLE001 — see the fail-soft note above
        return {}

    stacking_waiting = [
        e
        for e in entries
        if e.state == STATE_WAITING and e.after and cfg.pipeline.stacking.for_repo(e.repo)
    ]
    if not stacking_waiting:
        return {}

    states = {e.key: e.state for e in entries}
    candidate_deps: set[str] = set()
    for e in stacking_waiting:
        unmet = unmet_hard_after_for_stacking(e, board, states)
        if len(unmet) == 1:
            candidate_deps.add(unmet[0])
    if not candidate_deps:
        return {}

    try:
        from coord.board_service import read_board  # noqa: PLC0415

        raw_board = read_board()
    except Exception:  # noqa: BLE001 — see the fail-soft note above
        return {}

    from coord.branch_model import gather_stack_prereq_facts  # noqa: PLC0415

    github_by_repo = {r.name: r.github for r in cfg.repos}

    def _repo_github_for(repo_name: str) -> str | None:
        return github_by_repo.get(repo_name)

    out: dict[str, "StackPrereqFacts"] = {}
    for dep in candidate_deps:
        try:
            facts = gather_stack_prereq_facts(
                dep, repo_github_for=_repo_github_for, board=raw_board,
            )
        except Exception:  # noqa: BLE001 — leave this one dep to the fallback
            continue
        if facts is not None:
            out[dep] = facts
    return out


def _fetch_live_dispatch_evidence(
    entries: list, board: BoardView | None, config_path: Path | None
) -> dict[str, bool]:
    """``{entry_key: True}`` for every `blocked` entry whose `last_reason`
    carries #2273's "no assignment was ever created for this run" marker
    but which actually has positive evidence to the contrary (#2635) — the
    per-run/per-entry confusion :func:`coord.drive_queue.is_dispatch_failure_reason`
    cannot tell apart on its own: a retry's `last_reason` only ever
    describes what THAT launch dispatched, never what an EARLIER attempt on
    the SAME entry already left behind (a board assignment, a pushed
    branch). The claude-coordinator#2569 incident this closes: attempt 2
    dispatched nothing new only because attempt 1's work/test/smoke legs
    were still in flight — claim detection doing its job, not an
    infrastructure failure — yet the entry rendered NEEDS OPERATOR forever.

    Two sources, cheapest first, the same bounded/fail-soft posture as
    :func:`_fetch_live_prereq_terminal` just above:

    * the board itself (`board.facts(key)`, already fetched this call for
      `list`'s `after=` diagnosis, or fetched here on purpose when only
      this check needs it) — `active_work` (a live work-like row right
      now), `merged`, or `last_dispatched_at is not None` (SOME work-like
      assignment was ever dispatched for this issue, whatever launch
      created it — see `IssueFacts.last_dispatched_at`'s own docstring for
      why it is a high-water mark rather than scoped to the current run).
      Free: no extra I/O beyond a board this command may already hold.
    * a live remote-branch lookup (`coord.github_ops.list_remote_branch_names`,
      filtered to the `issue-{N}-*` prefix — the same positive-liveness
      shape `coord.claim`'s claim detection and `coord.issue_store`'s
      branch-fallback already trust), consulted only when the board itself
      shows nothing — so a `/board` read that has not yet caught up with a
      `coord assign` that just ran does not still read as "nothing was
      ever dispatched".

    Deliberately NOT computed for :func:`coord.drive_queue.is_empty_branch_death_reason`
    rows. Unlike the dispatch-failure marker, that one is already anchored
    to a LIVE check of the actual branch (`Driver.branch_has_commits`, a
    fresh `git fetch` + `rev-list` against the default branch at the moment
    the drive exited) rather than a per-run timestamp comparison, so it
    cannot go stale the same way: a retry can only ever produce that reason
    when the branch it just checked out genuinely carried zero commits,
    real prior-attempt commits and all (retries reuse the same deterministic
    branch name and check it out at the remote tip — see `agent.py`'s
    `setup_interactive_worktree`). Treating `last_dispatched_at` (a mere "an
    assignment existed at some point") as a rebuttal for THAT reason would
    be wrong in the other direction — a stale board row for a now-superseded
    attempt is not evidence of anything left for #2230's sweep to re-check.

    Fail-soft, same direction as #2602: any setup failure (no config, no
    ``gh``, an API error) returns whatever was already resolved from board
    facts alone — never invents evidence, never trusts a lookup it could
    not complete. Bounded the same way too: only entries actually reaching
    #2635's rendering with nothing already found do a live lookup at all.
    """
    evidence: dict[str, bool] = {}
    if board is None:
        return evidence

    targets: list = []
    for e in entries:
        if e.state != STATE_BLOCKED or is_permanent_block_reason(e.last_reason):
            continue
        if not is_dispatch_failure_reason(e.last_reason):
            continue
        facts = board.facts(e.key)
        if facts.known and (
            facts.active_work or facts.merged or facts.last_dispatched_at is not None
        ):
            evidence[e.key] = True
            continue
        targets.append(e)

    if not targets:
        return evidence

    try:
        from coord import github_ops as _gh_ops  # noqa: PLC0415
        from coord.commands._common import _load_config  # noqa: PLC0415

        cfg = _load_config(config_path)
        github_by_repo = {r.name: r.github for r in cfg.repos}
    except Exception:  # noqa: BLE001 — see docstring: fail soft to board-only evidence
        return evidence

    for e in targets:
        parsed = parse_key(e.key)
        if parsed is None:
            continue
        repo_name, issue_number = parsed
        repo_github = github_by_repo.get(repo_name)
        if not repo_github:
            continue
        try:
            names = _gh_ops.list_remote_branch_names(repo_github)
        except Exception:  # noqa: BLE001 — leave this one entry to the fallback
            continue
        prefix = f"issue-{issue_number}-"
        if any(name.startswith(prefix) for name in names):
            evidence[e.key] = True
    return evidence


def _advance_tranche_rows(config_path: Path) -> list[str]:
    """Advance every native tranche row that still has a step left to take
    (#4129/#4202) and return one report line per row.

    A `TrancheRow` is not a `QueueEntry` — it fans out to N children off
    one base sha instead of driving one issue — so it never goes through
    `plan_tick`'s one-launch-per-tick walk. This is its tick: load the
    rows, let `coord.drive_queue.tranche_rows_ready_to_advance` decide
    which ones are candidates, and hand each to `coord.drive.
    advance_tranche_row`, which owns the whole Test -> review -> PR
    ordering and takes exactly one step per call. Every decision lives in
    those two functions; this is only the I/O shell around them.

    Each row's own pool is the machines that can work on its repo and are
    not currently paused or cordoned (`coord.machine_pause.paused_set`
    with cordons included — the #3599 reason a drain must not keep
    receiving dispatches). A row with no eligible machine is reported and
    skipped: `advance_tranche_row` refuses an empty pool, and a Test
    verdict from a machine that was never eligible is worse than waiting.

    Best-effort throughout, like every other live re-read this tick runs:
    an unreadable config/board, or one row raising, costs that row this
    tick only and never the queue walk.

    Runs only on the daemon host: a thin client returns before the local
    board read is imported, because the tranche rows, the board and the
    legs it dispatches all live on the daemon host.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return []

    try:
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.drive import advance_tranche_row  # noqa: PLC0415
        from coord.drive_queue import (  # noqa: PLC0415
            TRANCHE_ADVANCEABLE_STATES,
            tranche_rows_ready_to_advance,
        )
        from coord.machine_pause import paused_set  # noqa: PLC0415
        from coord.models import Board  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            load_board,
            load_tranche_rows_in_states,
            save_tranche_row,
        )

        config = _load_config(config_path)
        rows = tranche_rows_ready_to_advance(
            load_tranche_rows_in_states(TRANCHE_ADVANCEABLE_STATES)
        )
        if not rows:
            return []
        # `load_board` returns None only when no board was ever saved —
        # genuinely "no legs have ever been dispatched", not "the board
        # could not be read" (that raises, and is caught below).
        board = load_board() or Board()
        paused = paused_set(config.machines, include_cordons=True)
    except Exception as exc:  # noqa: BLE001 — see docstring: this tick only
        return [f"(tranche rows not advanced this tick: {exc})"]

    lines: list[str] = []
    for row in rows:
        pool = [
            m.name for m in config.machines
            if m.can_work_on(row.repo_name) and m.name not in paused
        ]
        if not pool:
            lines.append(
                f"tranche row {row.id} ({row.repo_name}#{row.issue_number}): "
                "every machine for this repo is paused or cordoned — waiting"
            )
            continue
        before = row.state
        try:
            step = advance_tranche_row(row, config, pool, board)
        except Exception as exc:  # noqa: BLE001 — one row never breaks the tick
            lines.append(
                f"tranche row {row.id} ({row.repo_name}#{row.issue_number}): "
                f"could not advance: {exc}"
            )
            continue
        if row.state != before:
            save_tranche_row(row)
        lines.append(
            f"tranche row {row.id} ({row.repo_name}#{row.issue_number}): "
            f"{step['stage']} — {step['detail']}"
        )
    return lines


def _requeue_tranche_rows() -> list[str]:
    """Hand back every `"failed"` tranche row's children to the ordinary
    queue (#4227) and return one report line per row.

    Same shell/pure-decision split as `_advance_tranche_rows` just above:
    `coord.drive_queue.tranche_rows_ready_to_requeue` picks the rows,
    `coord.drive_queue.tranche_requeue_plan` decides what each one hands
    back, and this is only the I/O around those two pure functions —
    `coord.state.enqueue_drive_queue` each child as an ordinary row,
    stamp the plan's `remainder_note` onto it as `last_reason` so an
    operator reads WHY it reappeared, then `coord.state.delete_tranche_row`
    the row itself.

    That delete is load-bearing, not cleanup: `"failed"` never clears on
    its own (see `tranche_rows_ready_to_requeue`'s own docstring), so
    without it this would re-enqueue the SAME children, with a fresh
    `last_reason` overwrite each time, on every tick forever. Deleting the
    row is what makes the next tick's `load_tranche_rows_in_states(
    ("failed",))` stop returning it — the same role `save_tranche_row`'s
    state write plays for `tranche_rows_ready_to_dispatch`/
    `tranche_rows_ready_to_advance`.

    Best-effort, same posture as `_advance_tranche_rows`: an unreadable
    DB, or one row raising, costs that row this tick only — and crucially
    never re-deletes a row whose children failed to enqueue, so a
    transient write failure loses nothing (the row stays `"failed"` and
    is retried next tick).

    Runs only on the daemon host, same reason `_advance_tranche_rows`
    does: the local `tranche_rows` table a thin client would read from is
    not the daemon's.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return []

    try:
        from coord.drive_queue import (  # noqa: PLC0415
            tranche_requeue_plan,
            tranche_rows_ready_to_requeue,
        )
        from coord.state import (  # noqa: PLC0415
            delete_tranche_row,
            enqueue_drive_queue,
            load_tranche_rows_in_states,
            update_drive_queue_entry,
        )

        rows = tranche_rows_ready_to_requeue(load_tranche_rows_in_states(("failed",)))
    except Exception as exc:  # noqa: BLE001 — see docstring: this tick only
        return [f"(tranche rows not requeued this tick: {exc})"]
    if not rows:
        return []

    lines: list[str] = []
    for row in rows:
        try:
            plan = tranche_requeue_plan(row)
            for child in plan.requeue:
                enqueue_drive_queue(child.repo_name, child.issue_number)
                update_drive_queue_entry(
                    child.repo_name, child.issue_number,
                    last_reason=plan.remainder_note,
                )
            delete_tranche_row(row.id)
        except Exception as exc:  # noqa: BLE001 — one row never breaks the tick
            lines.append(
                f"tranche row {row.id} ({row.repo_name}#{row.issue_number}): "
                f"could not requeue: {exc}"
            )
            continue
        lines.append(
            f"tranche row {row.id} ({row.repo_name}#{row.issue_number}): "
            f"{plan.remainder_note}"
        )
    return lines


def _release_ride_along_members(
    anchor_repo: str, anchor_issue: int, members: Sequence["RideAlongMember"]
) -> list[str]:
    """Hand every one of *members* back to the ordinary queue as a plain
    `waiting` row (#4245 part 7), and mark the whole bundle `"released"` —
    the ride-along counterpart to `coord.drive_queue.tranche_requeue_plan`
    + `_requeue_tranche_rows`'s write half.

    A member that had a never-launched `waiting` row before it was
    bundled (`original_after`/`original_position` both set by the
    pre-start hook) gets it back exactly as it was; one that had none (it
    rode straight off the epic's own work order, never queued at all) is
    appended at the queue's tail — `enqueue_drive_queue`'s own
    `position=None` meaning.

    Called from two places: `remove` (the anchor's row is gone the
    instant an operator removes it — no reason to wait a tick) and
    `_reconcile_ride_along_bundles` (the anchor reached `"failed"` on its
    own, with no operator action at all).
    """
    from coord.state import (  # noqa: PLC0415
        enqueue_drive_queue,
        set_ride_along_state,
        update_drive_queue_entry,
    )

    anchor_key = entry_key(anchor_repo, anchor_issue)
    lines: list[str] = []
    for member in members:
        after = list(member.original_after) if member.original_after is not None else None
        enqueue_drive_queue(
            anchor_repo, member.member_issue, after=after, position=member.original_position,
        )
        update_drive_queue_entry(
            anchor_repo, member.member_issue,
            last_reason=(
                f"released from the ride-along bundle anchored by {anchor_key} "
                "— back in the queue as an ordinary row (#4245)"
            ),
        )
        lines.append(
            f"{entry_key(anchor_repo, member.member_issue)} released from the ride-along "
            f"bundle anchored by {anchor_key} — back in the queue"
        )
    set_ride_along_state(anchor_repo, anchor_issue, "released")
    return lines


def _reconcile_ride_along_bundles() -> list[str]:
    """Settle or release every in-flight ride-along bundle against its
    anchor's OWN current drive-queue row state (#4245 part 7) — run every
    tick, right alongside `_advance_tranche_rows`/`_requeue_tranche_rows`.

    `coord.drive_queue.ride_along_settlement` is the pure decision; this
    is only the I/O around it: group this tick's riding members by
    anchor, read the anchor's row (``None`` when it was removed), and
    either mark the bundle `"done"` or hand every member back via
    :func:`_release_ride_along_members`. A bundle whose anchor is still
    in flight (`ride_along_settlement` returns ``None``) is left alone —
    exactly the same "not every row has a step to take this tick" posture
    `tranche_rows_ready_to_advance`/`tranche_rows_ready_to_requeue` take.

    Best-effort, same posture as `_advance_tranche_rows`/
    `_requeue_tranche_rows`: an unreadable DB, or one bundle raising,
    costs that bundle this tick only. Runs only on the daemon host, same
    reason those two do — the local `ride_along_members` table a thin
    client would read from is not the daemon's.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return []

    try:
        from coord.drive_queue import ride_along_settlement  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            get_drive_queue_entry,
            load_riding_members,
            set_ride_along_state,
        )

        riding = load_riding_members(["riding"])
    except Exception as exc:  # noqa: BLE001 — see docstring: this tick only
        return [f"(ride-along bundles not reconciled this tick: {exc})"]
    if not riding:
        return []

    by_anchor: dict[tuple[str, int], list] = {}
    for member in riding:
        by_anchor.setdefault((member.anchor_repo, member.anchor_issue), []).append(member)

    lines: list[str] = []
    for (anchor_repo, anchor_issue), members in by_anchor.items():
        anchor_key = entry_key(anchor_repo, anchor_issue)
        try:
            anchor_entry = get_drive_queue_entry(anchor_repo, anchor_issue)
            anchor_state = anchor_entry.get("state") if anchor_entry is not None else None
            settlement = ride_along_settlement(anchor_state)
            if settlement is None:
                continue
            if settlement == "done":
                set_ride_along_state(anchor_repo, anchor_issue, "done")
                lines.append(
                    f"{anchor_key}: ride-along bundle settled done "
                    f"({len(members)} member(s))"
                )
            else:
                lines.extend(_release_ride_along_members(anchor_repo, anchor_issue, members))
        except Exception as exc:  # noqa: BLE001 — one bundle never breaks the tick
            lines.append(f"{anchor_key}: could not reconcile ride-along bundle: {exc}")
            continue
    return lines


def _fetch_merge_only_ready(
    entries: list,
    live_ci_gate: Mapping[str, bool],
    live_blocked_gate: Mapping[str, bool],
    config_path: Path | None = None,
) -> dict[str, bool]:
    """``{entry_key: True}`` for #2350's Merge-only fast path: every entry
    THIS tick's live gate re-check just found clear — a `parked` entry with
    ``live_ci_gate[key] is False``, a `blocked` one with
    ``live_blocked_gate[key] is False`` — whose board-recorded pipeline
    state ALSO shows Test already `passed` and Review already `approve`,
    meaning Merge was the only gate that was ever still shut.

    Scoped to exactly the entries about to reconcile `resumed` this tick —
    typically 0-2, the same bound :func:`_fetch_live_ci_gate`/
    :func:`_fetch_live_blocked_gate` already keep — so this never re-derives
    a gate reading of its own (that authority stays with *live_ci_gate*/
    *live_blocked_gate*, computed moments earlier in the same tick): it only
    adds two board-only reads (:func:`coord.merge_queue.has_approved_review`,
    :func:`coord.merge_queue.has_passed_test`) against the SAME local board
    those callers already loaded. Almost always cheap and I/O-free — but not
    unconditionally: ``has_approved_review`` can fall through to
    ``scan_approved_reviews``'s ``_backfill_branch_patch_id``, which does a
    live ``gh api compare`` round trip via *_gh_ops* when a stale-SHA review
    needs its patch-id computed on demand. That path is exception-guarded
    below and fails closed to the pre-#2350 `resumed` path like everything
    else here, so it is not unsafe — just not the zero-I/O read the rest of
    this docstring describes.

    Takes *config_path* only to resolve #3707's ancillary-rebase exemption
    inside ``has_approved_review`` consistently with every other merge-gate
    surface (#2096) — unlike both siblings, neither read otherwise needs a
    ``ci_store`` or live gate re-derivation, so that's the only reason a
    :class:`~coord.config.Config` is loaded here at all.

    Same fail-open-per-entry, fail-closed-overall contract as its siblings:
    a key ABSENT from the result (no queue row, an unreadable board or
    merge queue, any exception) simply takes the pre-#2350 `resumed` path —
    never a wrongly skipped relaunch.
    """
    targets = [
        e for e in entries
        if (e.state == STATE_PARKED and live_ci_gate.get(e.key) is False)
        or (e.state == STATE_BLOCKED and live_blocked_gate.get(e.key) is False)
    ]
    if not targets:
        return {}

    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return {}

    try:
        from coord import github_ops as _gh_ops  # noqa: PLC0415
        from coord import merge_queue as _mq  # noqa: PLC0415
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.state import load_board as _load_board  # noqa: PLC0415

        board = _load_board()
        cfg = _load_config(config_path)
        queue_by_key = {
            entry_key(q.repo_name, q.issue_number): q for q in _mq.load_queue()
        }
    except Exception:  # noqa: BLE001 — see the fail-soft note above
        return {}

    ready: dict[str, bool] = {}
    for e in targets:
        q = queue_by_key.get(e.key)
        if q is None:
            continue
        try:
            ready[e.key] = _mq.has_approved_review(
                q, board, _gh_ops, config=cfg
            ) and _mq.has_passed_test(q, board)
        except Exception:  # noqa: BLE001 — leave this one entry to the ordinary path
            continue
    return ready


def _pipeline_max_fix_rounds_default(config_path: Path | None) -> int | None:
    """``pipeline.max_fix_rounds`` off *config_path*, or ``None`` on any read
    failure (missing file, unreadable file, bad YAML) — the fail-soft
    advisory-read posture every other config peek in this module takes.

    #2972: the ONE place this reads — used by both :func:`_launch_argv` (to
    build the subprocess's own ``--max-fix-rounds``) and the tick's
    `plan_tick` call (to give `_reconcile_running`'s fix-round ceiling the
    identical number) — so a launch and the ceiling that gated it can never
    read two different config snapshots.

    Resolves through ``coord.commands._common.resolve_and_load_config`` —
    the same resolution ``_load_config`` itself delegates to (#2096: one
    question, one answer), but the layer BELOW its CLI exit handling.
    ``_load_config`` reports an unresolvable config as ``click.echo`` +
    ``sys.exit(2)``, and ``SystemExit`` is a ``BaseException``: through
    this function it escapes the ``except`` below, so the "``None`` on any
    read failure" the docstring promises would not hold and the caller
    would die mid-tick instead. Reading the non-exiting layer makes the
    failure an ordinary ``ConfigError``, which is what gets caught.
    """
    try:
        from coord.commands._common import resolve_and_load_config  # noqa: PLC0415

        return resolve_and_load_config(config_path).pipeline.max_fix_rounds
    except Exception:  # noqa: BLE001 — advisory read, see docstring
        return None


def _ride_along_triage_cleared(repo_name: str, issue_number: int) -> bool:
    """#4243 part 7: has a size-triage review for *issue_number* already
    reached a terminal status, for THIS repo, on the live board, with
    nothing matching still in flight? The ride-along pre-start hook's own
    ``triage_cleared`` input to `coord.preflight_size.choose_work_mode` —
    deliberately reproducing `coord.dispatch.enforce_preflight_guard`'s
    exact predicate (``matches and in_flight is None``, see its own
    docstring and the "already triaged" branch) rather than a second,
    independently-derived answer to the same question (#2096). This hook
    only reads (#4242 SPLIT-filing already happened for this issue, or
    never will) and never raises `DispatchRefused`, so the predicate is
    copied rather than called through `enforce_preflight_guard` itself.

    Routed through :func:`coord.board_service.read_board`, not
    `coord.state.load_board`, so this is safe to call on a thin client too.
    Best-effort: an unreadable board reads as "not cleared" (the narrower,
    safer default — the same one `choose_work_mode` falls back to for
    "never triaged at all").
    """
    try:
        from coord.board_service import read_board  # noqa: PLC0415
        from coord.dao import TERMINAL_STATUSES  # noqa: PLC0415
        from coord.decomposition_chat import size_triage_review_target_for  # noqa: PLC0415

        full_board = read_board()
    except Exception:  # noqa: BLE001 — advisory read, never blocks the hook
        return False
    review_target = size_triage_review_target_for(issue_number)
    matches = [
        a
        for a in (*full_board.active, *full_board.completed)
        if a.review_target == review_target and a.repo_name == repo_name
    ]
    in_flight = next((a for a in matches if a.status not in TERMINAL_STATUSES), None)
    return in_flight is None and bool(matches)


def _propose_and_bundle_ride_along(
    target: QueueEntry,
    entries: Sequence[QueueEntry],
    cfg: "Config | None",
) -> None:
    """#4243 part 7: just before *target* (the anchor) launches, bundle its
    qualifying same-epic siblings onto it (`coord.preflight_size.
    propose_ride_along`, part 6) so they ride the anchor's workflow-mode
    leg instead of ever launching on their own. Runs at most once per
    anchor — see the "no bundle already recorded" gate below.

    Runs only when, in order (each a `return` with nothing written):

    * *cfg* resolved and *target*'s repo has ``ride_along.enabled`` — the
      opt-in is off by default, so an un-opted-in repo's tick is byte-
      identical to pre-#4243;
    * *target* has no bundle already recorded
      (`coord.state.load_ride_along_for_anchor` has no member in a
      non-``"released"`` state for this anchor) — NOT keyed on
      ``target.attempts``, which resets to ``0`` on several already-
      launched resume paths and would otherwise let a later tick re-run
      this hook, fence the EXISTING riders out of the new proposal as
      already-claimed, and then `coord.state.save_ride_along`'s delete-
      then-reinsert wipe their member rows (including the
      ``original_after``/``original_position`` that is the only record
      of the queue rows this hook already deleted) with nothing left to
      ever release them;
    * the anchor's own issue is still open;
    * `coord.preflight_size.choose_work_mode` picks ``"workflow"`` for
      *target*, from the SAME inputs `coord.dispatch` itself feeds it — an
      issue's labels and `coord.preflight_size.score_issue_size` off one
      `coord.github_ops.get_issue`, :func:`_ride_along_triage_cleared`, and
      this tick's own pace decision — never a second, independently
      derived answer to "is this a workflow leg" (#2096);
    * the anchor has an open parent epic (`coord.parentage.
      MarkdownParentage`, resolved the exact way `coord.decomposition_chat.
      _find_parent_epic` does — not a second derivation of "whose child is
      this");
    * `propose_ride_along` actually returns a non-empty proposal.

    Best-effort end to end, same posture as `coord.dispatch.
    enforce_preflight_guard`'s own scoring pass: a GitHub fetch failure or
    an unparseable epic body both mean "nothing to bundle", and the anchor
    launches exactly as it would have without this hook. The one write
    this performs (`coord.state.save_ride_along`) only happens once a
    non-empty proposal exists, and the advisory comment it posts
    afterward (`coord.preflight_size.render_ride_along_advisory`) is
    itself best-effort — a comment failure never blocks the launch.
    """
    if cfg is None:
        return
    repo_cfg = cfg.repo(target.repo)
    if repo_cfg is None or not repo_cfg.ride_along.enabled:
        return

    from coord import github_ops  # noqa: PLC0415
    from coord.decomposition_chat import _find_parent_epic  # noqa: PLC0415
    from coord.drive_queue import tranche_riding_members  # noqa: PLC0415
    from coord.milestone_order import WorkOrderError, parse_work_order  # noqa: PLC0415
    from coord.models import TRANCHE_ROW_STATES, RideAlongMember  # noqa: PLC0415
    from coord.preflight_size import (  # noqa: PLC0415
        SiblingIssue,
        choose_work_mode,
        propose_ride_along,
        render_ride_along_advisory,
        score_issue_size,
    )
    from coord.state import (  # noqa: PLC0415
        dequeue_drive_queue,
        load_ride_along_for_anchor,
        load_riding_members,
        load_tranche_rows_in_states,
        save_ride_along,
    )

    # #4245: the gate is "this anchor already has a recorded bundle", not
    # "this is the anchor's first launch" (`target.attempts == 0`) — see
    # the docstring above for why `attempts` is unsound here. A member in
    # `"released"` was already handed back to the ordinary queue, so it
    # doesn't count as an existing bundle.
    existing_members = load_ride_along_for_anchor(repo_cfg.name, target.issue)
    if any(m.state != "released" for m in existing_members):
        return

    try:
        anchor_issue_data = github_ops.get_issue(repo_cfg.github, target.issue)
    except RuntimeError:
        return
    if str(anchor_issue_data.get("state") or "").upper() == "CLOSED":
        return

    thresholds = cfg.preflight_guard.for_repo(repo_cfg.name).resolve_thresholds()
    anchor_labels = [
        str(label.get("name") or "") for label in (anchor_issue_data.get("labels") or [])
    ]
    score = score_issue_size(
        body=anchor_issue_data.get("body"), labels=anchor_labels, thresholds=thresholds,
    )
    workflow_threshold = None
    if cfg.preflight_guard_enabled(repo_cfg.name):
        workflow_threshold = cfg.preflight_guard.for_repo(repo_cfg.name).workflow_threshold

    pace_decision = None
    if workflow_threshold is not None:
        from coord.usage_limits import current_pace_decision  # noqa: PLC0415

        pace_decision = current_pace_decision(cfg.pacing)

    mode = choose_work_mode(
        proposal_type="work",
        issue_labels=anchor_labels,
        score=score,
        triage_cleared=_ride_along_triage_cleared(repo_cfg.name, target.issue),
        pace=pace_decision,
        workflow_threshold=workflow_threshold,
    )
    if mode.mode != "workflow":
        return

    parent = _find_parent_epic(repo_cfg, target.issue)
    if parent is None:
        return
    try:
        epic_data = github_ops.get_issue(repo_cfg.github, parent.number)
    except RuntimeError:
        return
    try:
        work_order = parse_work_order(epic_data.get("body") or "")
    except WorkOrderError:
        return

    try:
        open_issues_by_number = {
            int(i["number"]): i for i in github_ops.get_open_issues(repo_cfg.github)
        }
    except RuntimeError:
        return

    # Every issue ALREADY riding some other anchor's bundle (ride-along) or
    # tranche row — fenced off from a second bundle the same "one question,
    # one answer" way `propose_ride_along`'s own `queued`/`in_other_tranche`
    # flags are meant to be read (#2096): a sibling with no queue row of its
    # own because it is already claimed elsewhere must not look "available".
    already_riding_ride_along = {
        m.member_issue for m in load_riding_members(["riding"]) if m.anchor_repo == repo_cfg.name
    }
    _tranche_key_prefix = f"{repo_cfg.name}#"
    already_riding_tranche = {
        int(key[len(_tranche_key_prefix):])
        for key in tranche_riding_members(load_tranche_rows_in_states(TRANCHE_ROW_STATES))
        if key.startswith(_tranche_key_prefix)
    }

    entries_by_key = {e.key: e for e in entries}
    siblings: dict[int, SiblingIssue] = {}
    for node in work_order.nodes:
        if node.issue_number == target.issue:
            continue
        issue_data = open_issues_by_number.get(node.issue_number)
        sibling_entry = entries_by_key.get(entry_key(repo_cfg.name, node.issue_number))
        # #4245: "queued" means any queue row other than a never-launched
        # one (`attempts == 0`) — that row is allowed to ride regardless
        # of whether this SAME tick already annotated it `blocked` (an
        # unmet `after=`, e.g. on another sibling) rather than `waiting`;
        # either way it has never actually launched.
        never_launched_waiting = (
            sibling_entry is not None
            and sibling_entry.state in (STATE_WAITING, STATE_BLOCKED)
            and sibling_entry.attempts == 0
        )
        queued = (
            (sibling_entry is not None and not never_launched_waiting)
            or node.issue_number in already_riding_ride_along
            or node.issue_number in already_riding_tranche
        )
        siblings[node.issue_number] = SiblingIssue(
            issue_number=node.issue_number,
            title=(issue_data or {}).get("title") or "",
            body=(issue_data or {}).get("body"),
            open=issue_data is not None,
            queued=queued,
        )

    max_combined_score = repo_cfg.ride_along.max_combined_score
    size_budget = (
        max_combined_score if max_combined_score is not None else thresholds.triage_threshold
    )

    proposal = propose_ride_along(
        repo_name=repo_cfg.name,
        anchor_issue_number=target.issue,
        anchor_issue_title=anchor_issue_data.get("title") or f"issue #{target.issue}",
        anchor_body=anchor_issue_data.get("body"),
        tracking_issue_number=parent.number,
        tracking_issue_title=epic_data.get("title") or f"issue #{parent.number}",
        tracking_issue_body=epic_data.get("body"),
        siblings=siblings,
        enabled=True,
        anchor_is_workflow=True,
        size_budget=size_budget,
        thresholds=thresholds,
        max_members=repo_cfg.ride_along.max_members,
    )
    if proposal is None or not proposal.riders:
        return

    members: list[RideAlongMember] = []
    for rider in proposal.riders:
        rider_entry = entries_by_key.get(entry_key(repo_cfg.name, rider.issue_number))
        original_after: tuple[str, ...] | None = None
        original_position: int | None = None
        if (
            rider_entry is not None
            and rider_entry.state in (STATE_WAITING, STATE_BLOCKED)
            and rider_entry.attempts == 0
        ):
            # #4245: a never-launched `waiting` row rides too — remove it
            # and remember its own `after=`/position so a later release
            # (anchor removed, or reaches `failed`) can hand it back
            # exactly as it was, instead of appending it at the tail.
            original_after = tuple(rider_entry.after)
            original_position = rider_entry.position
            # #4245: an automated removal, never a human veto — mirrors every
            # other automated `dequeue_drive_queue` caller (board_doctor_
            # permissions, upstream_gaps, decomposition_chat) so this bundling
            # never reads back in the audit log as an operator decision.
            dequeue_drive_queue(repo_cfg.name, rider.issue_number, operator=False)
        members.append(
            RideAlongMember(
                anchor_repo=repo_cfg.name,
                anchor_issue=target.issue,
                member_issue=rider.issue_number,
                title=rider.title,
                position=proposal.ordered_issue_numbers.index(rider.issue_number),
                state="riding",
                reason=rider.reason,
                original_after=original_after,
                original_position=original_position,
            )
        )

    save_ride_along(repo_cfg.name, target.issue, members)

    try:
        github_ops.post_issue_comment(
            repo_cfg.github, target.issue, render_ride_along_advisory(proposal)
        )
    except Exception:  # noqa: BLE001 — advisory comment only, never blocks the launch
        pass


def _launch_argv(
    entry: QueueEntry,
    config_path: Path | None,
    facts: IssueFacts | None = None,
    own_reason: str | None = None,
) -> list[str]:
    """The ``coord drive --tmux`` argv for *entry*.

    #1809: this is the argv the tick actually spawns as a subprocess (below,
    in the caller). When ``coord_argv()``'s PATH-less fallback was silently
    broken (no ``__main__`` guard on ``coord/cli.py``), that subprocess
    exited 0 having imported the module and run nothing — BEFORE ever
    reaching ``launch_drive_in_tmux``'s #1606 alive/log-growth verification.
    From the tick's side that is indistinguishable from a real launch that
    passed verification: both are "subprocess exited 0". That fully explains
    a launch reported as a success banner while its tmux session had already
    died — no separate bug in this module's returncode handling or in
    ``launch_drive_in_tmux``'s growth check (both were re-verified against
    the #1809 investigation and are correct: a non-zero exit is never
    counted as running — see ``test_a_failed_launch_is_a_consumed_attempt_
    not_a_running_entry`` — and the growth check does register an
    absent-before-launch log file that then gets written to, per
    ``test_session_dies_immediately_raises_instead_of_reporting_success``).
    Fixing the ``__main__`` guard closes this path too, since it is the same
    fallback the driver's own ``coord assign`` calls go through.

    #2604: always emits ``--max-fix-rounds`` (never left to `coord drive`'s
    own interactive default of 3) — see
    ``coord.drive_queue.effective_max_fix_rounds`` for the resolution order
    (entry override → ``pipeline.max_fix_rounds`` → the tick's own lower
    default). Reads the config here rather than threading it through the
    caller because every OTHER caller of this function already only has
    ``config_path``, the same shape ``_merge_only_argv`` takes — a config
    LOAD failure (unreadable file, bad YAML) falls back to the tick's default
    rather than aborting the launch, the same fail-soft posture the rest of
    this module takes for advisory reads.

    #2589: also emits ``--no-acceptance`` when ``entry.no_acceptance`` is
    set — the per-entry passthrough `coord drive-queue add --no-acceptance`
    stores. Unlike ``--max-fix-rounds`` this has no fleet-config fallback:
    it is opt-in-only, so an entry that never set it launches exactly as
    before this column existed.

    #2972: *facts* — when given, THIS entry's :class:`IssueFacts` off the
    same board read the tick's `plan_tick` call already used — narrows
    ``--max-fix-rounds`` further, from :func:`effective_max_fix_rounds`'s
    per-drive figure down to :func:`remaining_fix_rounds`'s REMAINING one:
    the whole point of #2972 is that a relaunch must get a SMALLER budget
    than the first launch got, not the same fresh one every time. ``None``
    (every caller predating this parameter, and any call site with no board
    read on hand) falls back to the plain per-drive figure — the exact
    pre-#2972 behaviour.

    #4117: *own_reason* — why *entry*'s last drive session stopped, read
    from the same two sources `_reconcile_running` itself reads (this
    tick's `drive_exited` summary when the death is this tick's, else the
    row's own persisted `last_reason`) and classified by the same
    :func:`is_review_fix_budget_stop_reason` that function's ceiling
    exemption consults, so the two cannot disagree about this entry.
    When it names a review-fix-budget stop, the #2972 narrowing above is
    skipped in favour of the plain per-drive `effective_max_fix_rounds`
    figure instead — the "fresh per-drive allowance"
    `_reconcile_running`'s own #4117 ceiling exemption decides for this
    exact shape. Without this, that exemption only widens the
    `_reconcile_running` CEILING CHECK; this function would still narrow
    the relaunch's own ``--max-fix-rounds`` down to
    `remaining_fix_rounds`, which is arithmetically always ``0`` for the
    shape the exemption targets (the fix rounds this drive already spent
    on an earlier Test failure are the same lifetime figure
    `remaining_fix_rounds` subtracts) — so the relaunch would die on
    `coord drive`'s own ``fix_rounds >= max_fix_rounds`` check with the
    identical message, spending a tmux launch and an `attempts` slot while
    dispatching zero fix legs. ``None`` (every caller predating this
    parameter) reproduces the pre-#4117 narrowing exactly.
    """
    from coord.drive import coord_argv  # noqa: PLC0415

    config_default = _pipeline_max_fix_rounds_default(config_path)
    if facts is None or is_review_fix_budget_stop_reason(own_reason):
        fix_rounds = effective_max_fix_rounds(entry, config_default)
    else:
        fix_rounds = remaining_fix_rounds(entry, facts, config_default)
    argv = coord_argv() + ["drive", entry.repo, str(entry.issue), "--tmux"]
    if entry.machine:
        argv += ["--machine", entry.machine]
    argv += ["--max-fix-rounds", str(fix_rounds)]
    if entry.no_acceptance:
        argv += ["--no-acceptance"]
    if config_path:
        argv += ["--config", str(config_path)]
    return argv


def _merge_only_argv(entry: QueueEntry, config_path: Path | None) -> list[str]:
    """The ``coord merge --only <repo>#<issue>`` argv for *entry* (#2350).

    Mirrors :func:`_launch_argv`'s exact shape — same ``coord_argv()`` base,
    same ``--config`` passthrough — for the direct-merge fast path instead
    of a fresh drive session. ``--only`` accepts the durable ``repo#issue``
    form (#1477), which is exactly ``entry.key``, so no assignment_id lookup
    is needed here.
    """
    from coord.drive import coord_argv  # noqa: PLC0415

    argv = coord_argv() + ["merge", "--only", entry.key]
    if config_path:
        argv += ["--config", str(config_path)]
    return argv


def _merge_only_landed(entry: QueueEntry) -> bool:
    """Did *entry* actually MERGE, per the merge-queue's own row — the one
    ground truth ``coord merge --only``'s exit code alone cannot supply.

    #2350: a ``--only`` run against an already-PENDING entry exits 0
    whether the attempt landed it, left it blocked on a gate, or routed it
    into a conflict-fix — see ``coord.commands.merge``'s ``--only`` handler,
    which prints a summary and returns unconditionally once ``process()``
    has run. Exit code alone is therefore not evidence of a landed merge;
    the queue row's own resulting state is.
    """
    from coord import merge_queue as _mq  # noqa: PLC0415

    try:
        rows = _mq.load_queue()
    except Exception:  # noqa: BLE001 — unreadable queue is not proof of a landed merge
        return False
    for q in rows:
        if entry_key(q.repo_name, q.issue_number) == entry.key:
            return q.state == _mq.MERGED
    return False


def _reconcile_stacked_children_best_effort(config_path: Path | None) -> None:
    """Best-effort call into ``coord.reconcile.reconcile_stacked_children``
    for THIS tick (#4491 tranche 3) — loads a fresh ``Board``/``Config`` and
    runs the sweep, echoing whatever it did.

    Never raises: an unreadable config/board, or the sweep itself raising,
    is swallowed and silently skipped — this tick's own queue-state
    reconciliation (the whole rest of ``drive_queue_tick``) must not be
    put at risk by a sweep that is also covered by the daemon's own
    periodic ``reconcile_board_merges`` tick regardless of whether this
    one runs at all. ``coord drive-queue tick`` is documented to run
    safely from any machine, including one with no local git checkout for
    any configured repo — on such a host every stacked row's rebase
    attempt declines gracefully on its own (see
    ``coord.merge_queue.apply_stacked_child_plan``'s own "no local repo
    checkout" decline), so calling this unconditionally here costs
    nothing on a host that cannot act on it.

    A board_service-configured thin client returns before importing the
    local board read: the board lives on the daemon host, whose own tick
    runs this sweep against the real copy.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return
    try:
        from coord.commands._common import resolve_and_load_config  # noqa: PLC0415
        from coord.reconcile import reconcile_stacked_children  # noqa: PLC0415
        from coord.state import load_board  # noqa: PLC0415

        config = resolve_and_load_config(config_path)
        board = load_board()
        if config is None or board is None:
            return
        for line in reconcile_stacked_children(board, config):
            click.echo(f"(stacked-child: {line})")
    except Exception:  # noqa: BLE001 — best-effort; see docstring
        pass


def _run_merge_only_candidates(plan: TickPlan, config_path: Path | None) -> None:
    """#2350: attempt ``coord merge --only`` directly, THIS tick, for every
    entry :func:`coord.drive_queue.plan_tick` marked ``merge_only`` — no
    relaunch, no capacity slot spent. Called AFTER ``_apply_writes(plan)``,
    same posture as the launch subprocess below it: the entry's real next
    state is decided from the live outcome of THIS attempt, not from
    anything ``plan_tick`` could have known when it returned — see
    :class:`~coord.drive_queue.Reconcile`'s ``merge_only`` outcome for why
    that Reconcile itself writes nothing.

    On success (the queue's own row now reads ``MERGED`` — see
    :func:`_merge_only_landed`): writes ``STATE_DONE`` directly, skipping
    the ``waiting``/relaunch cycle a NEXT tick's ordinary ``landed``
    re-check would otherwise need, and records a distinct #2350 block-log
    ``resolve`` (:func:`coord.block_log.merge_only_event`) so #2235's corpus
    can tell "the queue itself finished this" apart from "the state flipped
    and something else finished it" (``already-landed``/``auto-released``).

    On failure (the gate flipped shut again between the read and the
    attempt — a genuine race, not the common case; or the attempt itself hit
    something a single bounded try cannot resolve): falls back to EXACTLY
    the pre-#2350 ``resumed`` shape — ``STATE_WAITING``, ``attempts`` reset
    to 0, ``session_name`` cleared, ``resumes`` bumped for a ``blocked``- or
    ``running``-origin entry alike (mirroring ``_reconcile_blocked``'s own
    formula, so the oscillation ceiling — ``_reconcile_blocked``'s own, and
    `_reconcile_running`'s #3786 fast path reusing the same counter — still
    sees every chance this entry got, fast-path or not) — never worse than
    the status quo, and never a `coord drive --tmux` launch attempt spent
    retrying a race this bounded attempt already ruled out.
    """
    if not plan.merge_only:
        return

    from coord.block_log import (  # noqa: PLC0415
        enter_event,
        merge_only_event,
        merge_only_fallback_event,
    )
    from coord.state import update_drive_queue_entry  # noqa: PLC0415

    for target in plan.merge_only:
        # #3786: a `running`-origin candidate never went through the
        # `parked`/`blocked` path that opens #2235's episode on its own (see
        # `merge_only_event`'s docstring — it assumes that episode is already
        # open), so its `resolve` below would otherwise be an orphan the
        # corpus silently drops (`episodes()`'s own documented convention for
        # a `resolve` with no preceding `enter`). Open one here, synthetic,
        # the same way the launch-failure branch below already does for its
        # own invisible-to-`plan_events` transition.
        running_origin_enter: list[dict[str, Any]] = []
        if target.state == STATE_RUNNING:
            running_origin_enter.append(
                enter_event(
                    target,
                    state=STATE_RUNNING,
                    reason=target.last_reason or "merge gate read clear",
                    host=_local_host_id(),
                )
            )
        argv = _merge_only_argv(target, config_path)
        try:
            result = subprocess.run(  # noqa: S603 — argv built from coord_argv + typed row
                argv,
                capture_output=True,
                text=True,
                timeout=_MERGE_ONLY_TIMEOUT_SECONDS,
            )
            returncode = result.returncode
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            message = detail[-1] if detail else ""
        except (subprocess.SubprocessError, OSError) as exc:
            returncode, message = 1, str(exc)

        if returncode == 0 and _merge_only_landed(target):
            update_drive_queue_entry(
                target.repo,
                target.issue,
                state=STATE_DONE,
                last_reason=(
                    "merged directly from the tick — Test/Review were "
                    "already satisfied, Merge was the only gate left (#2350)"
                ),
                session_name=None,
            )
            _record_block_log(
                [*running_origin_enter, merge_only_event(target, host=_local_host_id())]
            )
            click.echo(f"merge-only: {target.key} merged directly from the tick")
            continue

        # #2350: the race case — fall back to exactly today's `resumed`
        # shape, never a consumed drive-queue attempt (this was never a
        # `coord drive --tmux` launch).
        reason = f"merge-only attempt for {target.key} did not land it this tick"
        if message:
            reason += f" ({message})"
        reason += " — falling back to an ordinary relaunch (#2350)"
        updates: dict[str, Any] = {
            "state": STATE_WAITING,
            "attempts": 0,
            "last_reason": reason,
            # Clear unconditionally — a `running`-origin entry still has its
            # dead session's name on the row at this point, and leaving it
            # would make `_rule_dead_leg` flag a live `waiting` row as a
            # "dead leg" for a session that was correctly torn down, not one
            # still stuck.
            "session_name": None,
        }
        if target.state in (STATE_BLOCKED, STATE_RUNNING):
            updates["resumes"] = target.resumes + 1
        update_drive_queue_entry(target.repo, target.issue, **updates)
        # #2350: this write bypassed `plan.writes()` entirely, so the
        # `plan_events` call below (keyed off the ORIGINAL plan) can never
        # see it — without recording it here, the episode `plan_events`
        # already opened for `target` when it first went `parked`/`blocked`
        # would never see a matching close.
        _record_block_log(
            [
                *running_origin_enter,
                merge_only_fallback_event(target, reason=reason, host=_local_host_id()),
            ]
        )
        click.echo(f"merge-only: {reason}")


# #3396: the `stage` this call site's escalations are recorded under —
# mirrors `ROLL_PENDING_ALERT_STAGE`/`SELF_CORDON_ALERT_STAGE` above, but
# keyed per-entry (the entry's own `(repo_name, issue_number)`) rather than a
# single fleet-wide slot, since more than one branch can be `checks_stale` at
# once. `_run_auto_revalidate_checks_stale`'s cleanup pass reads this same
# constant back to find which open escalations are its own to dismiss.
CHECKS_STALE_ALERT_STAGE = "checks_stale"


def _record_checks_stale_escalation(entry: "QueuedMerge", *, reason: str) -> None:
    """Write (or refresh) the durable, human-visible escalation for *entry*
    (#3396 item 2) — ``coord escalate list``/``coord escalate run`` and the
    TUI already surface this table for every other "needs a human" condition
    in this file; a `checks_stale` block that this tick cannot move forward
    on its own now reaches it too, instead of only ever reprinting the same
    diagnosis to the journal every ~3 minutes forever.

    Best-effort: a write failure here must not take down the rest of the
    tick — the caller already echoed the reason to stdout, which is the
    floor this falls back to.
    """
    try:
        from coord.state import record_drive_escalation  # noqa: PLC0415

        record_drive_escalation(
            entry.repo_name,
            entry.issue_number,
            stage=CHECKS_STALE_ALERT_STAGE,
            reason=reason,
            gate_readings=f"error={entry.error}" if entry.error else "gate: READY",
            proposed_command=(
                f"coord merge --only {entry.repo_name}#{entry.issue_number}"
            ),
            assignment_id=entry.assignment_id,
        )
    except Exception as exc:  # noqa: BLE001 — the stdout line is the floor
        click.echo(f"  (could not record the checks_stale escalation: {exc})")


def _fix_round_ceiling_blocked_keys(
    queue_entries: Iterable[QueueEntry],
) -> set[tuple[str, int]]:
    """#3454: ``(repo, issue)`` keys whose drive-queue row has already given
    up on the #2972 fix-round ceiling — a block means stop: nothing this
    module auto-dispatches should fire again for one of these until an
    operator runs ``coord drive-queue remove`` + ``add``.

    Delegates the actual predicate to :func:`coord.drive_queue.
    is_fix_round_ceiling_blocked` — the #3454 review's "one question, one
    answer" fix: ``coord.notify``'s stalled-pipeline sweep (a second,
    independent ``dispatch_conflict_fix`` caller) asks this SAME function
    per-row rather than re-deriving the ``state == blocked AND
    is_fix_round_ceiling_reason`` check here a second time.

    Pure, over an already-fetched entry list, so
    ``_run_auto_revalidate_checks_stale``'s use of it (skip a
    stale-rebase conflict-fix candidate whose OWN entry gave up this way) is
    testable without mocking the live board/ci_store/conflict_fix stack that
    function otherwise needs.
    """
    return {
        (e.repo, e.issue)
        for e in queue_entries
        if is_fix_round_ceiling_blocked(e.state, e.last_reason)
    }


def _run_auto_revalidate_checks_stale(config_path: Path | None) -> None:
    """#2535: unattended remedy for merge-queue entries blocked SOLELY on
    stale CI checks against an already-approved review — closing the gap
    where nothing periodic ever looks at such an entry on an operator's
    behalf (the trigger: #2530's Gate-A PR #2534 sat blocked 2026-08-21 on
    nothing but 210 unrelated merges having landed since its CI last ran).

    #3266: this used to auto-fire a ``gh run rerun`` (``CiStore.
    rerun_for_pr``) for exactly this shape, up to ``MAX_CI_STALE_RERUNS`` —
    the SAME primitive, and the SAME broken reasoning, ``merge_queue.
    process()``'s own #2197 auto-rerun used before that fix removed it
    there too: a ``gh run rerun`` replays the SAME event payload against
    the SAME base the stale checks already used, so it can never see a
    base that has since moved — which is the ONLY thing a staleness
    reading means. See ``MAX_CI_STALE_RERUNS``'s comment in
    ``coord/merge_queue.py`` and ``ci_stale_reason``'s docstring for the
    full reasoning. The actual remedy is a rebase onto the target branch
    followed by ``git push --force-with-lease`` — the only thing that
    produces a check against the CURRENT base.

    #3396: from #2535 through #3266 this call site only ever *reported*
    that remedy — it never performed it, so a `checks_stale` entry whose
    owning `coord drive` session had already exhausted its merge attempts
    and exited had NOTHING left watching it: this tick re-diagnosed the
    same block every ~3 minutes, forever, and the stale-rebase worker
    that exists for exactly this shape (:func:`coord.conflict_fix.
    dispatch_conflict_fix` with ``stale_rebase=True``, #3349) was never
    dispatched. #3349 already wired that worker into
    ``coord.notify``'s stalled-pipeline sweep (``merge_gate_checks_stale``),
    but that sweep only runs when ``coord notify`` is invoked and
    ``pipeline.auto_dispatch_stalled`` is on — it is not this tick, which
    runs unconditionally every few minutes on the daemon host. Per this
    repo's "one question, one answer" rule this call site now reuses the
    IDENTICAL dispatcher rather than re-deriving the decision: a
    content-preserving rebase gets force-pushed and the merge queue picks
    it up on its own next attempt, with no operator action, exactly like
    the #1090 reference case in the issue. A rebase that turns out to
    conflict (or change content) still refuses and escalates — the
    worker's own narrow briefing (:func:`coord.conflict_fix.
    build_stale_rebase_briefing`) enforces that, not this call site.

    Escalation (#3396 item 2): a candidate this function cannot move
    forward — a conflict-fix already tried and failed against this SAME
    error (:func:`coord.conflict_fix.has_prior_conflict_fix`), or dispatch
    itself declined (no capable/reachable machine, no ``repo_path``) — is
    recorded via :func:`coord.state.record_drive_escalation` under the
    entry's OWN ``(repo, issue)``, the same durable, human-visible table
    ``coord escalate list``/``coord escalate run`` already serve for every
    other "needs a human" condition in this file (see
    ``ROLL_PENDING_ALERT_REPO``/``SELF_CORDON_ALERT_REPO`` above for the
    established one-slot-per-condition pattern; this one is naturally
    keyed per-entry instead, since more than one branch can be
    ``checks_stale`` at once). Before #3396 a block that "needs a human"
    only ever reached this function's own stdout/journal line, printed
    again unchanged every tick — never a place an operator or the TUI
    would actually see it (the issue's own complaint: `coord drive-queue
    status` reporting ``alert: (none)`` throughout). A candidate that
    clears on its own (the rebase lands, or the base stops moving) is no
    longer in the next tick's *candidates* list, so its escalation (if any)
    is dismissed below — the table only ever holds genuinely-live blocks.

    Deliberately narrow — this is NOT ``merge.auto_drain`` reopened (that
    flag stays ``False`` by design; see ``docs/DRIVE_QUEUE.md`` and the
    2026-06-07 incident it guards against). This step never merges
    anything and never mutates the merge-queue row itself — it only ever
    dispatches the SAME bounded, self-refusing worker
    :func:`coord.conflict_fix.dispatch_conflict_fix` already provides
    for the identical shape reached from a live drive/stalled-pipeline
    sweep, gated by the SAME one-per-entry retry cap
    (:func:`coord.conflict_fix.has_prior_conflict_fix`) — so a second
    tick finding the same still-stale entry while a rebase attempt is
    already running/pending does nothing, and one that already failed
    escalates instead of retrying. It never touches an entry blocked on
    review, a real CI failure, or a conflict — only the exact shape
    :func:`coord.merge_queue.ci_revalidation_candidates` scopes
    ``--revalidate``'s (equally no-op) CI arm to (#1851/#1925): ``PENDING``,
    review approved, smoke fresh, CI checks green but predating the current
    base.

    ``MAX_CI_STALE_RERUNS``/``ci_stale_reruns`` are read nowhere in this
    function — nothing here increments or checks that budget, so a row
    already carrying a nonzero count from before #3266 is left exactly as
    ``process()`` leaves it (converges to 0 on the next genuinely-fresh
    reading, never incremented further by this call site).

    Cost-visible (#1632's posture): dispatching a worker is real, visible
    spend — a :func:`coord.audit.record_audit` (business tier) row marks
    it, distinct from the operational-tier rows for a declined/escalated
    candidate, so an operator watching the audit trail can tell "this tick
    spent a session" from "this tick only reported a block" at a glance.

    Deliberately NOT behind a new config flag — the worker it dispatches
    already carries its own bounded, self-refusing briefing and one-shot
    retry cap; there is nothing further to gate that
    ``pipeline.auto_dispatch_stalled`` (the flag guarding ``coord
    notify``'s unrelated, broader stalled-pipeline sweep) doesn't already
    cover for that other call site.

    Best-effort like every other optional step in this tick (conflict
    reconciliation in ``_auto_drain_tick``, the merge-only fast path above):
    a failure here must never abort the rest of the tick. Skipped entirely
    on a thin client — this daemon-host tick is the only place it ever
    runs, same guard :func:`_fetch_live_ci_gate`/
    :func:`_run_merge_only_candidates` use.

    Known race, widened by this change (#3396 review): this tick is a new,
    independent, ALWAYS-ON caller of ``dispatch_conflict_fix(...,
    stale_rebase=True)`` (``deploy/coord-drive-queue.service``/``.timer``),
    alongside ``coord notify``'s stalled-pipeline sweep (a separate systemd
    timer, see ``docs/AGENT_OPERATIONS.md``) and a live drive's own merge
    attempt — three independent callers for the identical shape now. The
    shared guard (``has_prior_conflict_fix``/``_has_active_conflict_fix``)
    is a plain board-snapshot read with no cross-process lock between them:
    if two of these fire within the same window for the same gate-READY
    ``checks_stale`` entry, both can independently observe "no prior fix in
    flight" and dispatch a duplicate stale-rebase worker. Wasted spend, not
    data loss — the second worker's push is a no-op or is itself refused —
    but this is the first caller to fire unconditionally on a fixed timer
    rather than behind a live drive or an opt-in flag, which widens the
    window. A real fix needs a cross-process claim (e.g. a DB-level lock
    keyed on the entry) rather than a snapshot read; tracked as a follow-up,
    not fixed here.

    #3859: a DIFFERENT race — not two callers duplicating a dispatch for the
    SAME entry, but repeated sibling PRs in the SAME repo each invalidating
    this entry's re-run CI before it can land (quadraui#1961's livelock).
    ``has_prior_conflict_fix``'s ``current_base_sha`` argument stops a base
    move from being misread as "the fix already failed" forever (see that
    function's own docstring); when a repo has opted into
    ``board_doctor.stale_race``, this tick also reserves the repo's merge
    gate for the first `checks_stale` row it dispatches each round
    (:func:`coord.board_doctor_policy._stale_race_tier_enabled`,
    `coord.state.reserve_merge_slot`) so a later sibling becoming
    merge-ready waits its turn instead of leapfrogging a row that is
    already mid-rebase. That reservation orders dispatches; it does not cap
    them, and is opt-in — so unconditionally (every repo, opted in or not),
    :func:`coord.conflict_fix.count_stale_rebase_attempts` bounds how many
    stale-rebase rows one merge entry may accumulate before this tick
    escalates with an accurate "lost N races" reason instead of retrying
    forever.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415

    if resolve_board_service() is not None:
        return

    try:
        from coord import github_ops as _gh_ops  # noqa: PLC0415
        from coord import merge_queue as _mq  # noqa: PLC0415
        from coord.audit import record_audit  # noqa: PLC0415
        from coord.ci_store import build_ci_store  # noqa: PLC0415
        from coord.commands._common import _load_config  # noqa: PLC0415
        from coord.conflict_fix import (  # noqa: PLC0415
            BLOCK_REASON_BASE_UNKNOWN,
            BLOCK_REASON_ORDINARY_FAILURE,
            BLOCK_REASON_SAME_BASE,
            MAX_STALE_REBASE_RACE_ATTEMPTS,
            _classify_prior_conflict_fix,
            _has_active_conflict_fix,
            count_stale_rebase_attempts,
            describe_conflict_fix_decline,
            dispatch_conflict_fix,
        )
        from coord.board_doctor_policy import (  # noqa: PLC0415
            STALE_RACE_RESERVATION_TTL_SECONDS,
            _stale_race_tier_enabled,
        )
        from coord.github_ops import GhTransientError  # noqa: PLC0415
        from coord.network import fetch_status  # noqa: PLC0415
        from coord.notify import STALE_REBASE_DEBOUNCE_SECONDS  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            dismiss_drive_escalation,
            get_merge_reservation,
            list_drive_escalations,
            list_drive_queue,
            list_merge_reservations,
            load_board as _load_board,
            release_merge_reservation,
            reserve_merge_slot,
        )

        cfg = _load_config(config_path)
        # #3396: `load_board()` can legitimately return `None` (no board data
        # at all yet). `ci_revalidation_candidates` already tolerates that
        # (its gate reads never dereference a `None` board when the gate they
        # guard isn't required), but `has_prior_conflict_fix`/
        # `dispatch_conflict_fix` below unconditionally walk
        # `board.active`/`board.completed` — an empty board is the correct
        # "no prior assignments exist" reading for both, and keeps the two
        # calls sharing the exact same object rather than one seeing `None`
        # and the other a stand-in.
        from coord.models import Board  # noqa: PLC0415

        board = _load_board() or Board()
        ci_store = build_ci_store(
            cfg.ci_store.type, host=cfg.ci_store.host, token_env=cfg.ci_store.token_env,
        )
        if ci_store is None or not ci_store.is_available:
            return
        items = _mq.load_queue()
        candidates = _mq.ci_revalidation_candidates(items, board, cfg, ci_store, _gh_ops)
        # #3454: an entry whose drive-queue row already gave up on the #2972
        # fix-round ceiling is PARKED — a block means stop, not "the driver
        # stopped but the pipeline is still live" (quadraui#1077: a
        # stale-rebase conflict-fix from THIS mechanism fired 6h07m after the
        # ceiling block, one of the paid legs the block's own "giving up"
        # wording told the operator would not happen). Filtered out of
        # `candidates` itself, not just the dispatch loop below, so the
        # escalation-cleanup pass right above also treats a newly-parked
        # entry as no-longer-live and dismisses any open `checks_stale`
        # escalation for it — the ceiling block's own reason is the one
        # surface an operator needs, not a second "needs a human" this
        # mechanism would otherwise keep alive for a row that already has
        # one. `is_fix_round_ceiling_blocked` (not the broader
        # `is_permanent_block_reason`) so a #1844/#2019 permanent block —
        # neither of which this mechanism has ever been asked to change —
        # keeps its pre-#3454 behaviour exactly. `coord.notify`'s stalled-
        # pipeline sweep — the THIRD, independent `dispatch_conflict_fix`
        # caller the #3454 review found unfiltered — now calls this exact
        # same predicate per-row rather than a separately-derived check.
        ceiling_blocked_keys = _fix_round_ceiling_blocked_keys(
            entries_from_rows(list_drive_queue())
        )
        candidates = [
            c
            for c in candidates
            if (c.repo_name, c.issue_number) not in ceiling_blocked_keys
        ]
    except Exception:  # noqa: BLE001 — best-effort, see docstring
        return

    # #3396 review: the cleanup pass below treats an escalation's absence
    # from *candidates* as "confirmed cleared" — that's only a safe reading
    # once we know `candidates` came from a REAL read, not from a
    # `ci_store` that was `None`/unavailable (which `ci_revalidation_
    # candidates` also answers with `[]`, indistinguishable by return value
    # alone from "genuinely nothing is stale"). The `ci_store.is_available`
    # check above, and the broader `except Exception: return` around this
    # whole block, both already `return` BEFORE this point on exactly that
    # ambiguous case — so reaching here at all already means the read was
    # real. Do not restructure this so cleanup can be reached without a
    # confirmed-available `ci_store` and a `ci_revalidation_candidates` call
    # that returned normally; that reintroduces the "unconfirmed success"
    # bug this comment describes (epic #2096: dismissing an escalation is
    # asserting "resolved" — only do it from an observation, not an
    # inability to look).
    #
    # #3396: drop any prior checks_stale escalation for an entry that is no
    # longer a candidate this tick — either it landed, or the base stopped
    # moving. Runs even when *candidates* is empty (that's the fully-healed
    # case). Best-effort: a read/write hiccup here must not stop the actual
    # dispatch loop below from running.
    try:
        live_keys = {(c.repo_name, c.issue_number) for c in candidates}
        for esc in list_drive_escalations():
            if esc.get("stage") != CHECKS_STALE_ALERT_STAGE:
                continue
            key = (esc.get("repo_name"), esc.get("issue_number"))
            if key not in live_keys:
                dismiss_drive_escalation(esc["repo_name"], esc["issue_number"])
    except Exception:  # noqa: BLE001 — best-effort, see docstring
        pass

    # #3859: release any merge-gate reservation whose holder stopped being a
    # live `checks_stale` candidate — it landed, or the base stopped moving.
    # Mirrors the escalation-dismissal pass above (same "absence from
    # *candidates* means confirmed resolved" reading, same best-effort
    # failure handling) — a reservation left dangling after its holder
    # resolved would otherwise block every sibling in the repo until the
    # TTL expires, rather than releasing the moment it is no longer needed.
    try:
        for repo_name, reservation in list_merge_reservations().items():
            holder = reservation.get("holder") or ""
            # #3859 review: parse through the one shared `"repo#N"` codec
            # (`coord.drive_queue.parse_key`) rather than a hand-rolled
            # `split("#", 1)` + `int()` — the latter diverges from
            # `parse_key`'s `rpartition` + `str.isdigit()` on a repo name
            # that itself contains a `#`, or a malformed trailing value
            # `int()` accepts (e.g. a leading `-`) that `isdigit()` would
            # reject (#3807).
            holder_key = parse_key(holder)
            if holder_key is not None and holder_key not in live_keys:
                release_merge_reservation(repo_name, holder)
    except Exception:  # noqa: BLE001 — best-effort, see docstring
        pass

    if not candidates:
        return

    for entry in candidates:
        label = f"{entry.repo_name} #{entry.issue_number} ({entry.branch})"
        # #3859 review: go through the one shared `"repo#N"` codec rather
        # than a hand-rolled f-string — see the release pass above for why
        # that divergence (#3807) matters.
        row_key = entry_key(entry.repo_name, entry.issue_number)

        # #4520: `candidates` was computed from `ci_revalidation_candidates`
        # (which trusts the drive-queue row's own, possibly stale, `state`)
        # a moment ago in this same tick — long enough for a sibling `coord
        # merge`/a human running `gh pr merge` to land this exact PR in
        # between. Re-check live, right before acting on it, rather than
        # trusting that snapshot: quadraui#4084/PR #4088 merged two minutes
        # before this tick still logged it `checks_stale` and attempted a
        # stale-rebase dispatch (#4511). `work_is_terminal` is the same
        # fail-open primitive `may_dispatch_rework` already uses inside
        # `dispatch_conflict_fix` itself — this check is strictly earlier,
        # so a merged/closed entry never reaches a `checks_stale` log line,
        # an escalation, or a dispatch attempt at all. Any escalation or
        # merge-gate reservation this now-resolved entry still held is
        # cleared immediately rather than left for the next tick's cleanup
        # passes above, which only look at entries NO LONGER in
        # *candidates* — this one still is, since that snapshot predates
        # the merge.
        #
        # `trust_issue_closed_for(entry.assignment_type)` rather than the
        # default `trust_issue_closed=True`: for a sealed-path author entry
        # (test-author/mock-author), `issue_number` is the milestone's
        # tracking issue, which stays closed for most of the milestone's
        # life regardless of whether THIS entry's own branch ever landed
        # (#2639) — trusting it here would silently skip remediation for
        # that row on every tick. Every other `work_is_terminal` call site
        # (`may_dispatch_rework`, `merge_queue` Gate 3,
        # `auto_loop._work_is_terminal`) already passes this.
        if _gh_ops.work_is_terminal(
            entry.repo_github,
            entry.issue_number,
            entry.branch,
            trust_issue_closed=trust_issue_closed_for(entry.assignment_type),
        ):
            try:
                dismiss_drive_escalation(entry.repo_name, entry.issue_number)
            except Exception:  # noqa: BLE001 — best-effort, see docstring
                pass
            release_merge_reservation(entry.repo_name, row_key)
            continue

        # #3859: `ci_revalidation_candidates` never populates
        # `target_branch_head_sha` (only `process()`'s own live merge
        # attempt does — see that field's docstring in `coord/merge_queue.py`),
        # so this tick fetches it itself, the same primitive `process()`
        # uses. Mutating `entry` directly (rather than threading a separate
        # variable through) means `build_stale_rebase_briefing` below picks
        # the SAME value up automatically when it stamps "Target base SHA:".
        #
        # #3859 review: `raise_on_transient=True` so a rate-limited/
        # unauthenticated read (`GhTransientError`) is distinguishable from
        # a confirmed-absent branch — without it, both looked like a bare
        # `None` and this tick would dispatch anyway with "Target base SHA:
        # unknown" stamped PERMANENTLY into that attempt's briefing,
        # blinding its own future `_dispatched_base_sha` comparison even
        # after the transient probe failure clears. On a confirmed transient
        # failure this candidate is skipped for the round entirely (deferred
        # to the next tick) rather than dispatched base-SHA-blind.
        try:
            entry.target_branch_head_sha = _gh_ops.get_branch_sha(
                entry.repo_github, entry.target_branch, raise_on_transient=True,
            )
        except GhTransientError as exc:
            click.echo(
                f"auto-revalidate: {label} is checks_stale — base-SHA probe "
                f"failed transiently ({exc}); deferring to the next tick "
                "rather than dispatching with an unknown base"
            )
            continue
        except Exception:  # noqa: BLE001 — best-effort, see docstring
            entry.target_branch_head_sha = None

        # `current_base_sha` lets `has_prior_conflict_fix` tell "a
        # stale-rebase attempt already failed against the base that is
        # STILL current" (a genuine block) apart from "it failed against a
        # base a sibling merge has since moved past" (stale evidence about
        # a block that no longer exists) — without it, ANY prior
        # failed/advisory attempt consumed the retry cap forever, even once
        # the base had moved again and a fresh rebase would have succeeded
        # (quadraui#1961).
        block_reason = _classify_prior_conflict_fix(
            board, entry.assignment_id, current_error=entry.error,
            current_base_sha=entry.target_branch_head_sha,
        )
        if block_reason is not None:
            if _has_active_conflict_fix(board, entry.assignment_id):
                # A stale-rebase attempt is already running/pending for this
                # entry (dispatched by this same tick earlier, a live drive,
                # or the `coord notify` sweep) — nothing to do, and nothing
                # to escalate: it will resolve, or fail and escalate, on its
                # own.
                click.echo(
                    f"auto-revalidate: {label} is checks_stale — a "
                    "stale-rebase conflict-fix is already in flight for it"
                )
                continue
            # A prior stale-rebase (or ordinary conflict-fix) attempt
            # already failed and the base has NOT moved since (or its own
            # target base could not be recovered) — the retry cap is spent,
            # and re-diagnosing it every tick forever is exactly the #3396
            # bug. Escalate once into the durable table instead of only
            # echoing.
            #
            # #3859 review: the wording now branches on *block_reason* —
            # only `BLOCK_REASON_SAME_BASE` confirms the base comparison
            # actually ran and found it unchanged; `BLOCK_REASON_BASE_
            # UNKNOWN` means the base could not be confirmed either way
            # (not "same", not "moved"), and `BLOCK_REASON_ORDINARY_FAILURE`
            # means a mechanical conflict-fix failed before any rebase was
            # even attempted against this specific base. Asserting "same
            # base" for all three was the exact unverified-claim defect
            # #3859 itself was filed to fix, just in different wording.
            if block_reason == BLOCK_REASON_SAME_BASE:
                reason = (
                    f"{label} is checks_stale and a prior stale-rebase "
                    "attempt already failed against the base that is still "
                    "current — a fresh rebase cannot clear it; needs a human"
                )
            elif block_reason == BLOCK_REASON_BASE_UNKNOWN:
                reason = (
                    f"{label} is checks_stale and a prior stale-rebase "
                    "attempt already failed, but the target base could not "
                    "be confirmed unchanged or moved — a fresh rebase is "
                    "not known to clear it; needs a human"
                )
            else:
                assert block_reason == BLOCK_REASON_ORDINARY_FAILURE
                reason = (
                    f"{label} is checks_stale and a prior mechanical "
                    "conflict-fix already failed — the automatic rebase "
                    "already gave up; needs a human"
                )
            click.echo(f"auto-revalidate: {reason}")
            record_audit(
                tier="operational", category="merge",
                event_type="merge_checks_stale_human_required",
                actor="drive-queue-tick",
                summary=reason,
                repo=entry.repo_name, issue=entry.issue_number,
                assignment_id=entry.assignment_id,
                details={"pr_number": entry.pr_number, "error": entry.error},
            )
            _record_checks_stale_escalation(entry, reason=reason)
            # #3859 review: a reservation this row held (if any) is now a
            # human's problem — release it so no sibling in the repo waits
            # out the full TTL behind a row that just paged an operator.
            release_merge_reservation(entry.repo_name, row_key)
            continue

        # #3859 review: the base-move skip above has no ceiling of its own —
        # bound the total number of stale-rebase rows this entry may
        # accumulate regardless of why each prior one didn't block (a
        # genuine failure, a base-move skip, or a clean success immediately
        # invalidated by the next sibling merge all look the same from
        # here: this PR keeps losing races against its own repo's merge
        # cadence). Applies unconditionally — not only on repos that opted
        # into the `stale_race` reservation tier below — since the
        # reservation orders dispatches, it does not cap them.
        # #4511: a mechanical update creates no board assignment, so it
        # cannot be counted the way `count_stale_rebase_attempts` counts
        # conflict-fix dispatches — `_mq.mechanical_rebase_attempts` reads
        # its own durable audit trail instead. Summed into the SAME cap: a
        # busy base that keeps outrunning this entry's CI must not be able
        # to restart it, mechanically, without limit, any more than it
        # could via the worker.
        race_attempts = count_stale_rebase_attempts(
            board, entry.assignment_id
        ) + _mq.mechanical_rebase_attempts(entry.assignment_id)
        if race_attempts >= MAX_STALE_REBASE_RACE_ATTEMPTS:
            reason = (
                f"{label} is checks_stale and has lost {race_attempts} "
                "stale-rebase races (mechanical or worker-dispatched) "
                "against sibling merges in this repo in a row — a fresh "
                "rebase keeps being invalidated before it can land; needs "
                "a human to break the cycle"
            )
            click.echo(f"auto-revalidate: {reason}")
            record_audit(
                tier="operational", category="merge",
                event_type="merge_checks_stale_human_required",
                actor="drive-queue-tick",
                summary=reason,
                repo=entry.repo_name, issue=entry.issue_number,
                assignment_id=entry.assignment_id,
                details={
                    "pr_number": entry.pr_number,
                    "stale_rebase_attempts": race_attempts,
                },
            )
            _record_checks_stale_escalation(entry, reason=reason)
            release_merge_reservation(entry.repo_name, row_key)
            continue

        # #3859: on by default for every repo (`_stale_race_tier_enabled`'s
        # fleet switch + per-repo switch, both defaulting True — a repo
        # opts out explicitly rather than opting in). When on, this repo's
        # merge gate is reserved for the FIRST `checks_stale` row to reach
        # here each round, so a sibling PR's CI finishing first can no
        # longer leapfrog a row that is already mid-rebase — an ordered
        # handoff instead of every loser restarting its own re-run from
        # scratch.
        if _stale_race_tier_enabled(entry.repo_name, cfg):
            reservation = get_merge_reservation(entry.repo_name)
            if reservation is not None and reservation.get("holder") != row_key:
                click.echo(
                    f"auto-revalidate: {label} is checks_stale — deferring "
                    f"to {entry.repo_name}'s merge-gate reservation held by "
                    f"{reservation.get('holder')} (#3859); will retry once "
                    "it releases or times out"
                )
                continue
            # #3859 review: `reserve_merge_slot`'s return value is the one
            # confirmation that THIS tick actually holds the gate — the
            # `get_merge_reservation` read above and this write are not
            # atomic with each other (`coord notify`'s sweep, or a second
            # concurrent tick, can claim the slot in between; see this
            # function's own docstring), so a caller that assumes success
            # from the absence of an exception can leapfrog a reservation
            # exactly like the race this mechanism exists to prevent (epic
            # #2096: derive "proceeding is safe" from the observed result
            # of the claim, never from an inability to look). A declined
            # claim defers exactly like losing the read-side check above.
            if not reserve_merge_slot(
                entry.repo_name, row_key, STALE_RACE_RESERVATION_TTL_SECONDS
            ):
                click.echo(
                    f"auto-revalidate: {label} is checks_stale — lost the "
                    f"race to claim {entry.repo_name}'s merge-gate "
                    "reservation to a concurrent tick; will retry next round"
                )
                continue

        # #4511: before falling back to a `claude -p` stale-rebase WORKER,
        # ask GitHub itself to rebase (or, for a repo that disallows a
        # rebase-merge, merge) the PR branch onto its current base — no
        # worker, no checkout, one API call plus a read-back confirming it
        # moved. Tried only after the #3859 reservation above is held: the
        # reservation orders sibling MERGES against this rebase, so a
        # sibling cannot land, move the base, and stale this row's fresh CI
        # before it merges. On success the reservation stays held, exactly
        # as for a dispatched worker — `_finalize_merged_entry` releases it
        # when this row merges on green CI, and the release pass above does
        # once the row stops being a candidate any other way.
        last_mech = _mq.last_mechanical_rebase_attempt_at(entry.assignment_id)
        if (
            last_mech is not None
            and time.time() - last_mech < STALE_REBASE_DEBOUNCE_SECONDS
        ):
            click.echo(
                f"auto-revalidate: {label} is checks_stale — last mechanical "
                f"branch update was {time.time() - last_mech:.0f}s ago, inside "
                f"the {STALE_REBASE_DEBOUNCE_SECONDS:.0f}s settle window "
                "(#3536); waiting for the base to settle"
            )
            continue
        mech = _mq.attempt_mechanical_checks_stale_rebase(entry, _gh_ops)
        if mech.outcome in (_mq.MECHANICAL_REBASE_UPDATED, _mq.MECHANICAL_REBASE_DIVERGED):
            click.echo(
                f"auto-revalidate: {label} is checks_stale — GitHub updated "
                f"the branch mechanically ({mech.old_branch_head_sha} -> "
                f"{mech.new_branch_head_sha}, #4511); "
                + (
                    "content-identical — the review/Test verdicts carry "
                    "forward, auto_drain merges on the next green CI"
                    if mech.outcome == _mq.MECHANICAL_REBASE_UPDATED
                    else "content changed by the update itself — the "
                    "existing staleness rules decide what still covers it"
                )
            )
            try:
                dismiss_drive_escalation(entry.repo_name, entry.issue_number)
            except Exception:  # noqa: BLE001 — best-effort, see docstring
                pass
            continue
        if mech.outcome in (_mq.MECHANICAL_REBASE_RACE, _mq.MECHANICAL_REBASE_ERROR):
            click.echo(
                f"auto-revalidate: {label} is checks_stale — mechanical "
                f"branch update {mech.outcome} (#4511): {mech.detail}; "
                "leaving it for the next tick rather than overwriting "
                "anything or spending a worker on it"
            )
            continue
        # mech.outcome is MECHANICAL_REBASE_CONFLICT (GitHub confirmed a
        # real conflict) or MECHANICAL_REBASE_UNAVAILABLE (this `gh_ops`
        # cannot update a branch, or the entry lacks the data it needs) —
        # fall through to the stale-rebase worker below.

        pick_out: list = []
        decline_reason_out: list = []
        fix = dispatch_conflict_fix(
            entry, board, cfg, stale_rebase=True,
            status_fetcher=fetch_status, machine_pick_out=pick_out,
            decline_reason_out=decline_reason_out,
        )
        if fix is not None:
            click.echo(
                f"auto-revalidate: {label} is checks_stale — dispatched a "
                f"stale-rebase conflict-fix ({fix.assignment_id}) to "
                f"{fix.machine_name} (#3396: no live drive needed)"
            )
            record_audit(
                tier="business", category="merge",
                event_type="merge_checks_stale_auto_rebase_dispatched",
                actor="drive-queue-tick",
                summary=(
                    f"stale-rebase conflict-fix dispatched: {label} → "
                    f"{fix.machine_name}"
                ),
                repo=entry.repo_name, issue=entry.issue_number,
                assignment_id=fix.assignment_id,
                details={
                    "pr_number": entry.pr_number,
                    "merge_entry_id": entry.assignment_id,
                },
            )
            # #3396 review: an earlier tick may have already written a
            # `checks_stale` escalation for this SAME entry (dispatch
            # declined that time — no machine, no repo_path) before a later
            # tick found dispatch available and actually fired the worker.
            # Without this, `coord escalate list`/the TUI keep showing
            # "needs a human" for an entry that in fact now has a
            # stale-rebase worker actively running against it, until it
            # eventually drops out of `candidates` entirely. Best-effort —
            # a dismissal failure here must not undo the dispatch above.
            try:
                dismiss_drive_escalation(entry.repo_name, entry.issue_number)
            except Exception:  # noqa: BLE001 — best-effort, see docstring
                pass
            continue

        # Dispatch declined before ever starting a rebase — no capable or
        # reachable machine, no `repo_path` configured, or a flapping agent
        # (#3353). Still `checks_stale`, still gate-ready, and still nobody
        # is going to clear it on its own — surface it the same durable way
        # a genuine retry-cap exhaustion does, rather than a print-only line
        # nothing but the journal ever sees.
        decline_reason = describe_conflict_fix_decline(pick_out, decline_reason_out)
        reason = (
            f"{label} is checks_stale with a content-preserving rebase "
            f"expected to clear it, but dispatch declined: {decline_reason}"
        )
        click.echo(f"auto-revalidate: {reason}")
        record_audit(
            tier="operational", category="merge",
            event_type="merge_checks_stale_parked",
            actor="drive-queue-tick",
            summary=(
                f"checks_stale: {label} needs a rebase, not a CI re-run "
                f"(#3266); auto-dispatch declined: {decline_reason} (#3396)"
            ),
            repo=entry.repo_name, issue=entry.issue_number,
            assignment_id=entry.assignment_id,
            details={"pr_number": entry.pr_number, "decline_reason": decline_reason},
        )
        _record_checks_stale_escalation(entry, reason=reason)
        # #3859 review: a decline parks this row exactly like the
        # genuine-failure escalation above — release any reservation it
        # held so a sibling in the repo is not blocked behind a row nobody
        # is dispatching against.
        release_merge_reservation(entry.repo_name, row_key)


def _run_resume_probe(entry: QueueEntry) -> ProbeResult:
    """Run one entry's ``--resume-when`` probe with a hard timeout.

    TRUST BOUNDARY — READ THIS BEFORE TOUCHING THE FUNCTION.
    ``resume_when`` is a SHELL command, executed by the tick, as the tick's
    user, on the daemon host.  That is deliberate, and it is acceptable for
    exactly one reason: the string is **operator-authored and
    operator-scoped**, the same trust level as the ``ExecStart=`` line of the
    systemd timer unit that invokes this tick in the first place.  It is:

    * NOT sent to a worker and never executed on a worker machine;
    * NOT derived from an issue body, a PR, a review comment, a plan, or any
      other model output;
    * NOT reachable by anything an agent writes — ``coord drive-queue add`` is
      the only writer of this column, and DQ-1's update whitelist
      (``coord.state._DRIVE_QUEUE_UPDATABLE``) deliberately excludes it, so
      not even the tick can rewrite its own probe.

    If any of those three ever stops being true, this is remote code execution
    on the daemon host and the feature must be redesigned — not patched.

    Fails CLOSED: a non-zero exit, a timeout, or a command that could not be
    spawned at all all keep the gate held.  A gate that releases because its
    probe crashed is a gate that never existed.
    """
    import os  # noqa: PLC0415
    import signal  # noqa: PLC0415

    try:
        proc = subprocess.Popen(  # noqa: S602 — operator-authored; see the trust note
            entry.resume_when,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            # Its own process GROUP, so a timeout can kill the whole tree.
            # `sh -c 'a | b'` leaves children that outlive the shell; killing
            # only the shell would leave a wedged probe holding the pipe and
            # the tick blocked in communicate() — a tick that stops ticking is
            # indistinguishable from a queue with nothing to do (#1616).
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        return ProbeResult(entry.key, False, f"could not run the probe: {exc}")

    try:
        out, _ = proc.communicate(timeout=RESUME_PROBE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            proc.communicate(timeout=2.0)
        except (subprocess.SubprocessError, OSError):
            pass
        return ProbeResult(
            entry.key,
            False,
            f"timed out after {RESUME_PROBE_TIMEOUT_SECONDS:.0f}s (killed)",
        )

    tail = (out or "").strip().splitlines()
    detail = f"exit {proc.returncode}"
    if proc.returncode != 0 and tail:
        detail += f": {tail[-1][:160]}"
    return ProbeResult(entry.key, proc.returncode == 0, detail)


def _apply_writes(plan: TickPlan) -> None:
    from coord.state import update_drive_queue_entry  # noqa: PLC0415

    for key, updates in plan.writes():
        parsed = parse_key(key)
        if parsed is None:
            continue
        update_drive_queue_entry(parsed[0], parsed[1], **updates)


def _escalate(
    repo: str,
    issue: int,
    *,
    reason: str,
    gates: str,
    command: str,
    assignment_id: str | None = None,
    written: set[tuple[str, int]] | None = None,
) -> None:
    """Write (or renew) REPO ISSUE's own `QUEUE_ALERT_STAGE` escalation.

    *written* (#4085) — when given — records the key THIS CALL just wrote,
    so :func:`_reap_resolved_drive_queue_escalations` (run once, later in
    the same tick) never dismisses a record this exact tick just raised,
    however the queue row otherwise reads. Every per-entry call site within
    :func:`drive_queue_tick` passes its own tick-scoped set; the one
    `QUEUE_ALERT_REPO`/`QUEUE_ALERT_ISSUE` sentinel call does not, since
    that record is a different kind of thing the reap pass already
    excludes by key.
    """
    from coord.state import record_drive_escalation  # noqa: PLC0415

    record_drive_escalation(
        repo,
        issue,
        stage=QUEUE_ALERT_STAGE,
        reason=reason,
        gate_readings=gates,
        proposed_command=command,
        assignment_id=assignment_id,
    )
    if written is not None:
        written.add((repo, issue))


def _confirmed_drive_queue_rows_by_key() -> dict[tuple[str, int], dict] | None:
    """A confirmed drive-queue read, keyed by `(repo, issue)` — or `None`
    when the read could not be confirmed.

    In host mode (no `board_service`), `coord.state.list_drive_queue()`
    reads the local DB directly: it either returns the real rows or raises,
    which the one caller here already treats as "skip the pass" via its own
    `try`/`except`. On a thin client it instead routes through
    `coord.client.fetch_drive_queue()`, which fails SOFT to `[]` on ANY
    daemon failure — a 404 from a daemon predating the `/drive-queue` route,
    a network error, bad JSON, *or* a genuinely empty queue, all collapsed
    to the same empty list (see that function's own docstring). Reaping
    against that collapsed result cannot tell "every row is gone" from
    "the read never happened", which would mass-dismiss every open
    per-entry escalation in the fleet on a single transient. Going through
    `coord.client.fetch_drive_queue_result` instead — the same primitive
    `coord drive-queue list` uses to keep "unreadable" out of "empty" —
    keeps that distinction here: a failed thin-client read returns `None`,
    never a dict that looks like a drained queue.
    """
    from coord.board_service import resolve as resolve_board_service  # noqa: PLC0415
    from coord.client import fetch_drive_queue_result  # noqa: PLC0415
    from coord.state import list_drive_queue  # noqa: PLC0415

    svc = resolve_board_service()
    if svc is None:
        rows = list_drive_queue()
    else:
        result = fetch_drive_queue_result(svc)
        if not result.ok:
            return None
        rows = result.entries
    return {(row.get("repo_name"), row.get("issue_number")): row for row in rows}


def _reap_resolved_drive_queue_escalations(
    escalated_this_tick: set[tuple[str, int]],
) -> None:
    """Dismiss every open `QUEUE_ALERT_STAGE` per-entry escalation whose own
    cause this tick just confirmed is gone (#4085).

    `_escalate` writes one of these records exactly once — the tick an
    entry first reaches `blocked`/`oscillating`/`gate_unreadable`/the
    #3719 refusal `parked` shapes — and nothing re-checks it afterwards.
    Unlike `CHECKS_STALE_ALERT_STAGE` (dropped once a row is no longer a
    live candidate, #3396) and the `board-doctor:<queue>` records
    (`board_doctor_policy.dismiss_resolved_escalation`), this stage had no
    equivalent: a row that resumes to `waiting` on a satisfiable edge, is
    removed and re-added, or leaves the queue entirely used to leave its
    "pre-req … it will never satisfy" (or any other per-entry) record open
    forever, burying genuinely live escalations behind stale ones.

    Mirrors the #3396 cleanup pass's posture exactly: "absence from a REAL
    observation means resolved", never "we didn't look so it must still be
    fine". The queue read here is taken fresh, AFTER this tick's own
    `_apply_writes(plan)` already landed — the post-action observation
    epic #2096 requires — never the pre-tick `entries` snapshot `plan_tick`
    reconciled against. Best-effort end to end: a failed re-read — see
    :func:`_confirmed_drive_queue_rows_by_key`, which tells "confirmed
    empty" apart from "could not read" rather than collapsing them — or
    any other hiccup, dismisses nothing rather than guessing, and none of
    this may turn an otherwise-successful tick into a reported CLI
    failure.

    *escalated_this_tick* is the set of (repo, issue) keys `_escalate`
    itself was just called for, THIS tick, elsewhere in
    :func:`drive_queue_tick` — never reaped, however stale the queue row
    this pass reads otherwise looks (#4085's own "never dismiss a record
    this same tick just (re)wrote" constraint).
    """
    try:
        from coord.state import (  # noqa: PLC0415
            dismiss_drive_escalation,
            list_drive_escalations,
        )

        escalations = [
            esc
            for esc in list_drive_escalations()
            if esc.get("stage") == QUEUE_ALERT_STAGE
            and (esc.get("repo_name"), esc.get("issue_number"))
            != (QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
        ]
        if not escalations:
            return
        rows_by_key = _confirmed_drive_queue_rows_by_key()
        if rows_by_key is None:
            # Could not confirm the read: an unreadable queue is not
            # "everything is gone", it is "we do not know", so skip the
            # whole pass rather than treating every open record as an
            # orphan.
            return
    except Exception:  # noqa: BLE001 — best-effort, see docstring: a failed
        # read must dismiss nothing, never guess.
        return

    reaped = 0
    for esc in escalations:
        key = (esc.get("repo_name"), esc.get("issue_number"))
        if key in escalated_this_tick:
            continue
        row = rows_by_key.get(key)
        reapable = (
            # Orphan: no drive-queue row at all — removed, or never added.
            row is None
            # Back to a healthy state — a satisfiable `after=` edge, a
            # merge-gate clear, an operator's own fix.
            or row.get("state") in (STATE_WAITING, STATE_RUNNING, STATE_DONE)
            # Still `blocked`/`parked`, but the row's own `last_reason` has
            # moved on to a cause nothing this tick escalated — the frozen
            # record describes a shape that no longer holds.
            or (row.get("last_reason") or "") != (esc.get("reason") or "")
        )
        if not reapable:
            # Still genuinely blocked/parked on the SAME cause this record
            # describes — nothing resolved, leave it open.
            continue
        try:
            if dismiss_drive_escalation(key[0], key[1]):
                reaped += 1
        except Exception:  # noqa: BLE001 — one failed dismissal must not
            # stop the rest of the pass from reaping what it safely can.
            continue
    if reaped:
        click.echo(
            f"(reaped {reaped} resolved drive-queue escalation(s) — #4085)"
        )


def _requeue_command(entry: QueueEntry | None, key: str) -> str:
    """The one-key fix for a blocked entry: drop it and re-add it clean.

    There is deliberately no ``coord drive-queue reset`` — DQ-1's update
    whitelist keeps run state out of the operator's write surface, so
    remove+add IS the reset (a fresh row is ``waiting`` with ``attempts=0``
    and no ``after``).  Re-adding without the bad ``--after`` is also the fix
    for an unsatisfiable pre-req.

    #2972 NOTE: this resets the queue ROW, not the fix-round ceiling — that
    budget is tracked against ``coord.state.leg_counts()``, which is scoped
    to the ISSUE and spans every past drive session for it (``assignments``
    + ``assignments_archive``), never reset by a remove+add cycle. An entry
    that previously exhausted its budget comes back looking fresh
    (``attempts=0``) but can still land on the ceiling on its first
    relaunch; ``coord drive-queue add --max-fix-rounds`` is the actual reset
    for that case.
    """
    parsed = parse_key(key)
    if parsed is None:
        return "coord drive-queue list"
    repo, issue = parsed
    tail = f" --machine {entry.machine}" if entry is not None and entry.machine else ""
    return (
        f"coord drive-queue remove {repo} {issue} && "
        f"coord drive-queue add {repo} {issue}{tail}"
    )


def _refusal_park_escalation_command(
    entry: QueueEntry | None,
    key: str,
    reason: str,
    kind: str,
    *,
    config_path: Path | None = None,
) -> str:
    """The command a #3719 policy-/premise-refusal `parked` escalation
    proposes.

    Both causes need a human DECISION first — retarget the issue (policy,
    #2234) or confirm the premise now holds (premise, #3164) — and neither
    decision is itself expressible as a blind CLI command: retargeting means
    rewriting the GitHub issue title by hand, and `clear-refusal` takes a
    free-text `--reason` only a human can write. `reason` (passed through
    verbatim as this escalation's own `reason=`) already states which
    decision is needed and why, so this only has to supply the mechanical
    half that runs once that decision is made.

    A parked `refused_premise`/`refused_policy` row IS a completed
    Work-stage assignment (that is what those statuses mean), so it gets
    the mechanical half from `_blocked_escalation_command` — the same
    function every other parked/blocked escalation uses — instead of a
    bespoke requeue: #2377's open-PR check (never propose a blind requeue
    when an out-of-band PR already exists for this entry) and #3539's
    plain-`add` carve-out (a green PR missing only its recorded gates)
    both apply here as they do for any other parked entry. One corner is
    inherited from #3539's own design rather than chosen here: it reasons
    from `state.work_aid` being unset, which for a refusal park it is not,
    so on a premise refusal whose issue has acquired a green out-of-band PR
    the plain `add` restarts the Work stage over that PR rather than
    running only the missing stages forward.

    For `kind == "premise"`, `coord drive`'s `decide()` reads the latest
    work assignment's own `work_status` column directly — independent of
    the drive-queue row or any PR — so ANY redispatch (the blind requeue
    OR the #3539 plain `add`) dies on the same refusal again unless
    `clear-refusal` first records that the premise now holds. Prepend
    that step whenever the delegated command would actually redispatch
    (still names `drive-queue add`); the inspect/merge-existing remedies
    propose no redispatch at all, so they need no such prefix. The policy
    case has no `clear-refusal` equivalent — #2234's refusal is cleared by
    retargeting the GitHub issue by hand, which a redispatch neither needs
    nor can bypass.

    The `--reason` this emits is a PLACEHOLDER, and this field is executed
    blind: `coord escalate run` shells the whole string out with no
    confirmation prompt, and `coord/reports.py` offers it as the card's
    "Recommended" option. That is safe only because
    :func:`_is_templated_reason` makes `clear-refusal` reject the
    placeholder, so a one-key run fails on the FIRST step — nothing is
    requeued, no premise assertion is recorded, and `escalate run` reports
    the failure instead of dismissing the escalation as resolved. Keep the
    two in step: an edit here that produces a reason `clear-refusal` would
    accept turns this into a blind command that fabricates the one value
    #3339 says must never be inferred.
    """
    tail = _blocked_escalation_command(entry, key, reason, config_path=config_path)
    if kind != "premise" or "drive-queue add" not in tail:
        return tail
    parsed = parse_key(key)
    if parsed is None:
        return tail
    repo, issue = parsed
    return (
        f"coord drive-queue clear-refusal {repo} {issue} "
        f'--reason "<describe why the premise now holds>" && {tail}'
    )


def _blocked_escalation_command(
    entry: QueueEntry | None,
    key: str,
    reason: str,
    *,
    config_path: Path | None = None,
) -> str:
    """The command a `blocked`/`oscillating` escalation should propose
    (#3016) — `_requeue_command` ONLY for a genuinely never-dispatched entry;
    a gate-specific remedy (or the safe read-only inspect fallback) whenever
    *reason* already names a merge-gate block.

    `_requeue_command` is right exactly once: nothing was ever dispatched
    for this row (or every dispatch attempt died before an assignment
    existed), so there is nothing left to lose by dropping and re-adding it.
    But `is_merge_gate_block_reason` names the other shape — Work/Test/
    Review already completed and it is the MERGE stage that is stuck — where
    the same requeue would discard that completed cycle instead of fixing
    the one gate actually blocking it. `merge_gate_remedy_command` is the
    one place that maps a merge-gate reason to its safe one-line fix (or, if
    none is known blind, the inspect command); this only decides WHICH of
    the two families applies.

    #2377: even when nothing names a merge-gate block, "nothing left to
    lose" from a blind requeue is only true when nothing ELSE has since
    fixed this entry by hand — the claude-coordinator#2283 incident: a
    manual `coord acceptance author` run outside the drive loop had already
    produced a green, ready-to-merge PR for this exact entry while it sat
    `blocked` on the empty-branch-death signature. So before falling back to
    `_requeue_command`, check GitHub for an OPEN PR on this entry's
    conventional branch name(s) and propose THAT remedy instead — merge it
    when every check is green, inspect it otherwise — never the requeue.
    *config_path* is optional (defaults to no check, i.e. today's unchanged
    behaviour) purely so every OTHER existing caller/test of this function
    that has no config to hand keeps working unchanged; the real `tick`
    call sites below always pass their own.

    #3539: `existing_pr_relaunch_remedy` returning ``None`` is no longer
    proof that *match* itself is ``None`` — a green PR with Test and/or
    Review never recorded ALSO returns ``None`` (see that function's own
    docstring), on purpose, so a plain `add` can resume on it. That case
    still HAS a PR and HAS been dispatched, so it must not fall through to
    `_requeue_command`'s blind ``remove && add`` either — remove would
    discard a completed, green work cycle for no reason. Propose the plain
    `add` (no `remove` first) instead; `_requeue_command` stays reserved for
    the one case its own docstring names: *match* itself is ``None``,
    i.e. nothing was ever dispatched for this row at all.
    """
    if is_merge_gate_block_reason(reason):
        parsed = parse_key(key)
        if parsed is not None:
            return merge_gate_remedy_command(reason, parsed[0], parsed[1])
    if config_path is not None:
        parsed = parse_key(key)
        if parsed is not None:
            repo, issue = parsed
            match = _existing_pr_match(config_path, repo, issue)
            remedy = existing_pr_relaunch_remedy(repo, issue, match)
            if remedy is not None:
                return remedy["command_or_action"]
            if match is not None:
                # #3539: green PR, gate(s) not yet recorded — resume via a
                # plain `add`, never the blind `remove && add` requeue below.
                return f"coord drive-queue add {repo} {issue}"
    return _requeue_command(entry, key)


def _run_test_failure_edge_sweep(plan, config) -> list[str]:
    """Run the board doctor's failure-EDGE pass for whatever *plan* just
    blocked on the #2972 fix-round ceiling, and return the lines to echo.

    This is the same-tick half of the board doctor: `coord.board_doctor.
    run_test_failure_edge_sweep` classifies those rows from their failing
    Test leg's own evidence and hands an investigate-eligible one to the
    same `coord.board_doctor_policy` callbacks the hourly sweep uses, so a
    branch-specific Test failure at the ceiling reaches the investigate
    tier minutes after the block rather than on the next hourly timer.

    Nothing here invents policy. Which rows are candidates is
    :func:`coord.drive_queue.ceiling_block_failure_edges`' pure read of
    ``plan.blocked``; whether any of them earns a leg is the doctor's own
    tier/convergence/capacity work; the per-repo ``repos[].board_doctor.
    investigate`` opt-in and the fleet-wide kill switch still gate the
    dispatch inside ``board_doctor_policy._investigate``.

    THREE WAYS THIS DECLINES, each reported rather than silent:

    * No ceiling block this tick — the common case. Returns ``[]`` without
      importing the board doctor or reading the board at all, so an
      ordinary tick pays nothing for this pass existing.
    * ``coord.board_service.is_remote()`` — the sweep reads the daemon
      host's queues, board and block log directly, exactly as `coord
      drive-queue sweep` does, while a tick is explicitly safe to run from
      any machine that can reach the board daemon. A thin client would
      sweep an empty queue, so it declines and says so; the daemon host's
      own tick (and, failing that, the hourly sweep) still covers the row.
    * An unreadable ``coordinator.yml`` (*config* ``None``) — the tick's
      own documented fail-open posture for every other config read on this
      path.

    A sweep that raises is caught and reported as a warning: this runs
    AFTER the tick's writes are already applied, so an advisory pass
    failing must never turn an already-successful tick into a CLI failure.
    """
    from coord.drive_queue import ceiling_block_failure_edges  # noqa: PLC0415

    keys = ceiling_block_failure_edges(plan)
    if not keys:
        return []

    from coord.board_service import is_remote  # noqa: PLC0415

    pairs = ", ".join(f"{repo}#{issue}" for repo, issue in keys)
    if is_remote():
        return [
            f"note: not running the same-tick Test-failure-edge pass for "
            f"{pairs} — it reads the daemon host's queues directly and this "
            f"tick is a thin client; the daemon host's board doctor covers it"
        ]
    if config is None:
        return [
            f"note: not running the same-tick Test-failure-edge pass for "
            f"{pairs} — this tick could not read coordinator.yml"
        ]

    from coord import board_doctor, board_doctor_policy  # noqa: PLC0415

    try:
        report = board_doctor.run_test_failure_edge_sweep(
            config=config,
            keys=keys,
            tier_of=board_doctor_policy.policy_tier_of,
            auto_dispatchers=board_doctor_policy.AUTO_DISPATCHERS,
            alert_dispatcher=board_doctor_policy.escalation_alert_dispatcher,
        )
    except Exception as exc:  # noqa: BLE001 — advisory, see docstring
        return [
            f"warning: the same-tick Test-failure-edge pass for {pairs} "
            f"failed ({exc}) — the hourly board-doctor sweep still covers "
            f"these rows"
        ]

    lines = [f"test-failure edge ({pairs}): {report.rows_observed} row(s)"]
    for decision in report.decisions:
        lines.append(
            f"  {decision.key}: {decision.cause} -> {decision.tier}/"
            f"{decision.action}"
        )
    return lines


@drive_queue_group.command("tick")
@click.option(
    "--max-parallel",
    type=int,
    default=None,
    help=(
        "Global concurrency ceiling. Capacity is counted from BOARD state, "
        "not from a session count, so a drive whose observer hit its "
        "deadline (#1660) still occupies a slot. Omit this flag to use "
        "pipeline.max_parallel from coordinator.yml (or, absent that, a "
        "derivation from the fleet's own shape — repo count times the "
        "resolved --max-parallel-per-repo, clamped to "
        "concurrency.max_workers, see coord.drive_queue."
        "default_max_parallel; falling back further, if the config itself "
        f"can't be read, to {DEFAULT_MAX_PARALLEL}, #3388) — passing it "
        "explicitly always wins over both. #3388: a hardcoded constant here "
        "(coord-drive-queue.service used to pin --max-parallel 4) silently "
        "starves every repo but the first couple once "
        "--max-parallel-per-repo can exceed 1 — prefer the config setting "
        "over a systemd drop-in for the same reason #2573 gives for "
        "--max-parallel-per-repo: a drop-in has to restate the packaged "
        "unit's whole ExecStart= to change just this flag, and that copy "
        "silently drifts from the packaged unit's other flags over time."
    ),
)
@click.option(
    "--max-parallel-per-repo",
    type=int,
    default=None,
    help=(
        "Per-repo concurrency ceiling, applied after --max-parallel (#1972). "
        "An entry whose repo is already at it DEFERS — position unchanged, no "
        "attempt spent — so the walk lands on the first entry from a repo with "
        "headroom: per-repo serialisation, cross-repo parallelism. 0 disables "
        "it, restoring one global counter. Omit this flag to use "
        "pipeline.max_parallel_per_repo from coordinator.yml (or, absent "
        f"that, {DEFAULT_MAX_PARALLEL_PER_REPO}, #2573) — passing it "
        "explicitly always wins over both. Prefer the config setting over a "
        "systemd drop-in for anything that needs to persist: a drop-in has "
        "to restate the packaged unit's whole ExecStart= to change just this "
        "flag, and that copy silently drifts from the packaged unit's other "
        "flags over time (#2573)."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print the resolved plan and mutate nothing.",
)
@click.option(
    "--reconcile-only",
    is_flag=True,
    default=False,
    help=(
        "Update the queue's view of reality and launch nothing (#2110). "
        "Every `running` entry is still checked against the board "
        "(done/blocked/parked/retry, exactly as a normal tick would), but no "
        "new `coord drive` is ever started this run, and no `coord merge "
        "--only` fast-path attempt (#2350) runs either — equivalent to "
        "`--max-parallel 0`. This is the missing primitive for the "
        "stop-the-timer-to-roll-the-fleet sequence: with the timer stopped, "
        "nothing reconciles a finished drive's `running` row, and that stale "
        "row alone can pin `coord release propagate` indefinitely. Run this "
        "once (by hand, timer still stopped) to drain it before propagating, "
        "then restart the timer."
    ),
)
@_CONFIG_OPTION
def drive_queue_tick(
    max_parallel: int | None,
    max_parallel_per_repo: int | None,
    dry_run: bool,
    reconcile_only: bool,
    config_path: Path,
) -> None:
    """Drain one step of the queue: reconcile, then launch at most one drive.

    Safe to run on any interval and from any machine that can reach the board
    daemon. A tick already in progress makes this a quiet no-op (exit 0) — a
    slow tick must never stack, and two ticks seconds apart are safe: a drive
    launched inside the startup grace window reconciles as `starting`
    (occupying a slot, attempts untouched) rather than as a death (#1794).
    #3413: that quiet exit-0 no-op holds only while the QUEUE ITSELF is still
    being evaluated on schedule. Every tick first reads how long it has been
    since any tick last WALKED THE QUEUE
    (`DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS`, below) — a cross-process
    timestamp, not a per-process streak — and once that exceeds one full
    hang-and-recover cycle of the deployed unit, a tick that ALSO cannot take
    the lock raises instead of exiting 0. A queue nobody has evaluated for
    the better part of an hour while the timer reports `Result=success` every
    three minutes is the incident this closes.
    Two ticks on DIFFERENT machines are also safe: liveness is always a local
    `tmux` read, so a tick reconciles only the entries it itself launched —
    one launched elsewhere reads as `unknown`, occupying its slot but never
    retried or relaunched, rather than being declared dead out from under the
    host actually running it (#1870).

    Capacity has two ceilings (#1972): the global `--max-parallel`, then
    `--max-parallel-per-repo`. Entries whose repo is already at the per-repo
    ceiling defer, so a tick with a claude-coordinator drive running skips the
    38 queued claude-coordinator entries behind it and launches the quadraui
    one — per-repo serialisation, cross-repo parallelism. `--dry-run` prints
    the per-repo breakdown so "why didn't item 2 go?" is answerable from the
    output alone.

    #2573: `--max-parallel-per-repo` resolves in this order — the flag on
    THIS invocation, when given; else `pipeline.max_parallel_per_repo` from
    `coordinator.yml`; else `coord.drive_queue.DEFAULT_MAX_PARALLEL_PER_REPO`
    (1). Set the fleet-wide value in `coordinator.yml`, not a systemd
    drop-in — a drop-in has to restate the packaged unit's entire
    `ExecStart=` to override one flag, and that copy silently drifts from
    the packaged unit (a dellserver drop-in built to carry this flag
    reverted #2314's pinned-venv `ExecStart=` right back to a
    worker-overwritable path as an unnoticed side effect).

    #3388: `--max-parallel` resolves the SAME way, one level up — the flag on
    THIS invocation, when given; else `pipeline.max_parallel` from
    `coordinator.yml`; else `coord.drive_queue.default_max_parallel`'s
    derivation from the fleet's own shape (repo count times the
    ALREADY-RESOLVED `--max-parallel-per-repo` above, clamped to
    `concurrency.max_workers`); else, only if the config itself could not be
    read at all, `coord.drive_queue.DEFAULT_MAX_PARALLEL` (1). A hardcoded
    `--max-parallel` on the deployed systemd unit is exactly the failure mode
    this closes: #2012 set it to the repo count when `--max-parallel-per-repo`
    always defaulted to 1, #2057 raised it once by hand for a fifth repo, and
    neither update survived #2573 letting the per-repo ceiling exceed 1 — two
    repos alone then reach a stale global ceiling and starve every other repo
    in the fleet, forever, however deep their own queues are.

    `--max-parallel 0` (or `--reconcile-only`, the readable spelling of the
    same thing — #2110) reconciles every `running` entry against the board and
    then stops: no capacity walk, no deferrals, no queue-level alert, no
    launch. Reconciliation (`plan_tick` step 1/1b: a finished entry moves to
    `done`, a permanently-refused one to `blocked`, a CI-pending one parks) is
    unconditional and runs regardless of capacity, which is what makes this
    safe to run with the periodic timer stopped — see
    `docs/AGENT_OPERATIONS.md`'s propagation section for why that combination
    used to deadlock.

    #2587: when a fleet roll is pending (`coord release propagate`/
    `nightly-window` set the marker instead of draining — see
    `coord.drive_queue.RollPending`), this tick refuses to LAUNCH, whatever
    `--max-parallel` says — the same capacity-0 posture `--reconcile-only`
    gives #2110 — and, once THIS tick's own reconciliation empties the queue
    out (zero entries still occupying a slot), fires the roll
    (`systemctl --user start --no-block coord-release-window.service`).
    Unlike an EXPLICIT `--reconcile-only`/`--max-parallel 0` run, a pending
    roll does not also skip the #2350 direct-merge fast path: merging an
    already-fully-approved entry is not "launching new work", and letting it
    proceed frees that entry rather than leaving it queued for the whole
    span the marker survives. Never stops `coord-drive-queue.timer` to reach
    the gap — see the marker's own docstring for why that would reproduce
    #2569. Firing the roll does NOT clear the marker itself — see
    `RollPending`'s own docstring for why that clear belongs solely to the
    spawned `coord-release-window.service`, once it has actually confirmed
    the roll.

    A tick that blocks a row on the #2972 fix-round ceiling also runs the
    board doctor's failure-edge pass for that row before it finishes
    (`coord.board_doctor.run_test_failure_edge_sweep`): the row is
    classified from its failing Test leg's own evidence and, when the
    failure is genuinely this branch's own, handed to the investigate tier
    straight away — minutes, not the up-to-an-hour wait for the scheduled
    `drive-queue sweep`. Narrow by construction: only the rows THIS tick
    blocked, only the causes a failing Test leg's evidence mints, the
    per-repo `repos[].board_doctor.investigate` opt-in still required, and
    nothing at all for a tick that blocked no such row. Skipped under
    `--reconcile-only`/`--max-parallel 0` (a fix-it leg is new work) and
    on a thin client, which cannot read the daemon host's queues.
    """
    from coord.filelock import FileLock, LockBusy, drive_queue_lock_path  # noqa: PLC0415
    from coord.state import list_drive_queue, update_drive_queue_entry  # noqa: PLC0415

    # Loaded at most once, shared by both ceilings' config-default resolution
    # below (#3388's `max_parallel` derivation needs the same config
    # `max_parallel_per_repo` already reads, plus `repos`/`concurrency`) —
    # `None` on the documented fail-open path, same posture as every other
    # best-effort config read on this path (an unreadable config must never
    # abort the tick).
    _resolved_config: Config | None = None
    _config_load_attempted = False

    def _config_for_defaults() -> Config | None:
        nonlocal _resolved_config, _config_load_attempted
        if not _config_load_attempted:
            _config_load_attempted = True
            try:
                from coord.commands._common import _load_config  # noqa: PLC0415

                _resolved_config = _load_config(config_path)
            except Exception:  # noqa: BLE001 — an unreadable config must not abort the tick
                _resolved_config = None
        return _resolved_config

    # #2573/#3408: an explicit `--max-parallel-per-repo` always wins; otherwise
    # fall back to the fleet-wide `pipeline.max_parallel_per_repo` in
    # coordinator.yml, and only then to the hardcoded default. Resolved
    # BEFORE `--max-parallel` (#3388's derivation multiplies BY this
    # already-resolved value) and before validation below, so a bad value
    # from either source is caught the same way regardless of which one
    # supplied it. `resolve_max_parallel_per_repo` is the SAME function
    # `coord config --effective` calls to report this ceiling's provenance
    # (#3408) — one resolution order lives in `coord.drive_queue`, not two
    # that could drift apart (#2085's "one question, one answer").
    _cfg = _config_for_defaults()
    _config_max_parallel_per_repo = (
        None if _cfg is None else _cfg.pipeline.max_parallel_per_repo
    )
    _flag_max_parallel_per_repo = max_parallel_per_repo
    _per_repo_resolution = resolve_max_parallel_per_repo(
        override_value=max_parallel_per_repo,
        override_source="--max-parallel-per-repo flag",
        config_value=_config_max_parallel_per_repo,
    )
    max_parallel_per_repo = _per_repo_resolution.value

    if max_parallel_per_repo < 0:
        raise click.ClickException(
            "--max-parallel-per-repo must be 0 (no per-repo ceiling) or more"
        )

    # #3423: each repo's OWN ceiling (`repos[].max_parallel`), layered on the
    # fleet-wide answer just resolved. Only the repos that actually DIFFER
    # are carried into the tick, so a fleet with no overrides produces the
    # identical `TickPlan` (and identical `render_plan` output) it did
    # before. `resolve_repo_ceilings` is the SAME function `coord config
    # --effective` reports through, for the same reason as the two ceilings
    # above: one resolution order, not two that could drift (#2085).
    _repo_ceilings = resolve_repo_ceilings(
        {} if _cfg is None else {r.name: r.max_parallel for r in _cfg.repos},
        fleet=_per_repo_resolution,
    )
    repo_max_parallel = effective_repo_capacities(
        _repo_ceilings, fleet_value=max_parallel_per_repo
    )
    # Emitted after the per-repo table exists so the #3408 warning can name
    # the repos whose own ceiling beats the flag anyway (#3423).
    _shadow_warning = flag_shadows_config_warning(
        flag_name="max-parallel-per-repo",
        override_value=_flag_max_parallel_per_repo,
        config_key="pipeline.max_parallel_per_repo",
        config_value=_config_max_parallel_per_repo,
        overridden_repos=sorted(repo_max_parallel),
    )
    if _shadow_warning:
        click.echo(_shadow_warning)

    # #3388/#3408: an explicit `--max-parallel` always wins; otherwise
    # `pipeline.max_parallel` from coordinator.yml; otherwise derive it from
    # the fleet's own shape (repo count * the per-repo ceiling just resolved
    # above, clamped to the fleet's real worker capacity) rather than fall
    # back to a hand-maintained constant that goes stale the moment either
    # side changes — see `coord.drive_queue.default_max_parallel`. Only when
    # the config itself could not be read at all (so neither the fleet
    # default nor the fleet shape is known) does this fall back to the
    # hardcoded `DEFAULT_MAX_PARALLEL`. Same shared function `coord config
    # --effective` reports through (#3408) — see the note above.
    _config_max_parallel = None if _cfg is None else _cfg.pipeline.max_parallel
    _shadow_warning = flag_shadows_config_warning(
        flag_name="max-parallel",
        override_value=max_parallel,
        config_key="pipeline.max_parallel",
        config_value=_config_max_parallel,
    )
    if _shadow_warning:
        click.echo(_shadow_warning)
    max_parallel = resolve_max_parallel(
        override_value=max_parallel,
        override_source="--max-parallel flag",
        config_value=_config_max_parallel,
        repo_count=0 if _cfg is None else len(_cfg.repos),
        max_parallel_per_repo=max_parallel_per_repo,
        max_workers_cap=0 if _cfg is None else _cfg.concurrency.max_workers,
        config_readable=_cfg is not None,
        # #3423: the derivation must sum the per-repo ceilings, not multiply
        # by the fleet default — raising one repo to 2 without widening the
        # global ceiling to match re-creates exactly the starvation #3388
        # was opened for.
        repo_overrides=repo_max_parallel,
    ).value

    if max_parallel < 0:
        raise click.ClickException(
            "--max-parallel must be at least 0 (0 = reconcile-only, launch "
            "nothing this run — see --reconcile-only)"
        )

    # #4228: scale the already-resolved, already-validated ceiling by the
    # account's own budget pace — behind the weekly target spend curve
    # raises it (buy wall-clock time while there's budget to spare), ahead
    # of it lowers it; see `coord.usage_limits.evaluate_pace` and
    # `coord.drive_queue.pace_adjusted_max_parallel`. Applied AFTER the
    # `< 0` check above (a bad `--max-parallel` is still caught before any
    # scaling) and BEFORE `reconcile_only`/`explicit_reconcile_only` are
    # derived from `max_parallel == 0` below — `pace_adjusted_max_parallel`
    # never turns a positive ceiling into 0 (floored at 1), so this cannot
    # change whether THIS tick is reconcile-only, only how many slots a
    # launching tick actually has. A fleet that has not opted into
    # `pacing:` (or whose probe has no usable reading) gets
    # `concurrency_multiplier == 1.0`, i.e. this is a no-op — today's
    # behaviour exactly. `_current_pace_decision` is the SAME reading
    # `coord drive-queue status` renders, so the number this tick
    # dispatches against and the number an operator sees can never
    # silently disagree (#2096).
    pace_decision = _current_pace_decision(config_path)
    max_parallel = pace_adjusted_max_parallel(
        max_parallel,
        pace_decision,
        max_workers_cap=0 if _cfg is None else _cfg.concurrency.max_workers,
    )

    # #2110: `--reconcile-only` and `--max-parallel 0` are the same request —
    # one flag is a mnemonic for the other rather than a second code path, so
    # there is exactly one way this behaves, not two that could drift apart.
    reconcile_only = reconcile_only or max_parallel == 0
    # #2587 review: captured BEFORE a pending roll (below) forces
    # `reconcile_only` too — this is the operator's own EXPLICIT request,
    # used only to gate the #2350 merge-only fast path and the #2535
    # CI-revalidate sweep (both real external actions that flag's contract
    # promises not to take). A roll-pending marker must NOT also suppress
    # those: merging an already-approved entry is not "launching new work",
    # and skipping it would leave a mergeable entry queued for the marker's
    # entire span for no reason connected to the roll.
    explicit_reconcile_only = reconcile_only

    # #3413: read the cross-process evaluation clock BEFORE taking the lock,
    # so both outcomes below see the same number. This is deliberately not a
    # lock-contention measurement — see the "#3413 defect 2" section above
    # `DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS` for why a per-process
    # contention streak cannot see the failure this exists to catch.
    #
    # Seeding (when no marker exists yet) is the only write this does, and is
    # safe under `--dry-run`: it records "the clock starts now", asserts
    # nothing about the queue, and is what gives a freshly-provisioned host a
    # baseline at all.
    _tick_now = time.time()
    _evaluation_age = _drive_queue_evaluation_staleness(_tick_now)
    _evaluation_stale = _evaluation_age >= DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS

    lock = FileLock(drive_queue_lock_path())
    try:
        lock.acquire(timeout=0.0)
    except LockBusy:
        # Quiet by design while the QUEUE is still being evaluated on
        # schedule: this is the normal outcome when a timer fires while the
        # previous tick is still working, and noise here would train the
        # operator to ignore the log (see
        # `test_tick_with_a_held_flock_exits_zero_without_touching_the_queue`,
        # which this must never break).
        click.echo("another drive-queue tick is running — skipping")
        if not _evaluation_stale:
            return
        # #3413: the queue has ALREADY gone a full window without a completed
        # evaluation, and this tick cannot take the lock either — so it is a
        # pure no-op stacked on top of a queue that is provably not being
        # evaluated. Fail loudly rather than adding one more `Result=success`.
        _escalate_stale_drive_queue_evaluation(
            age_seconds=_evaluation_age,
            now=_tick_now,
            config_path=config_path,
            blocked=True,
            dry_run=dry_run,
        )
        if dry_run:
            # A diagnostic must report, not fail. The warning above is the
            # whole point; the systemd unit never passes `--dry-run`
            # (deploy/coord-drive-queue.service's ExecStart), so the gate
            # that has to be able to fail still can.
            return
        raise click.ClickException(
            f"no drive-queue tick has walked the queue in "
            f"{_evaluation_age / 60:.0f}+ minutes and this one could not take "
            "the lock either — failing rather than reporting success silently "
            f"(#3413); see the recorded {EVALUATION_STALE_ALERT_STAGE!r} "
            "escalation for next steps"
        ) from None
    except OSError as exc:
        raise click.ClickException(f"could not take the drive-queue lock: {exc}") from None

    # #3413: this tick DID take the lock, so it is about to do real work —
    # a stale clock here is a report on the window that just elapsed, not a
    # reason to fail a run that is about to fix it. Record/push it (so the
    # gap leaves a durable trace even when the very next tick recovers, which
    # is exactly what happened in the incident when someone ran a tick by
    # hand) and carry on. If THIS tick hangs too, `TimeoutStartSec=300` in
    # deploy/coord-drive-queue.service makes that loud on its own
    # (`Result=timeout`, not `Result=success`) and the stamp below never
    # moves, so the next tick sees the same — now larger — gap.
    if _evaluation_stale:
        _escalate_stale_drive_queue_evaluation(
            age_seconds=_evaluation_age,
            now=_tick_now,
            config_path=config_path,
            blocked=False,
            dry_run=dry_run,
        )

    try:
        # FAIL CLOSED. An unreadable board is not "nothing is running"; it is
        # "we do not know what is running", and launching on that assumption is
        # how a sequential batch becomes concurrent on the fleet.
        try:
            board = _fetch_board_view_with_retry()
        except Exception as exc:  # noqa: BLE001 — every fetch failure is fatal here
            raise click.ClickException(
                f"could not read the board — aborting without launching anything: {exc}"
            ) from None

        # #2870: the raw rows are kept alongside the typed `entries` — see
        # `_roll_pending_may_fire`'s `queue_rows` parameter, which needs the
        # untyped `state`/`repo_name`/`issue_number` shape
        # `coord.release_propagate.assess_quiescence` reads, not `QueueEntry`.
        raw_queue_rows = list_drive_queue()
        entries = entries_from_rows(raw_queue_rows)

        # #2587: is a fleet roll queued for the next inter-drive gap? Read
        # BEFORE `effective_capacity` is resolved — a live, unexpired marker
        # forces this tick into the same capacity-0 posture `--reconcile-only`
        # already gives #2110 (see `RollPending`'s docstring for why this
        # reuses that path rather than inventing a new one): reconcile,
        # launch nothing. It does NOT also force `explicit_reconcile_only`
        # (captured above, BEFORE this), so the #2350 merge-only fast path
        # below still runs — see this function's own docstring for why.
        # An EXPIRED marker (TTL or deferral ceiling — `RollPending.expired`)
        # is dropped right here, loudly (`_escalate_roll_pending_expired`),
        # and this tick proceeds exactly as if no marker had ever been set —
        # the #2587 "never hold the queue down indefinitely" requirement.
        # #2889: before it is dropped, its lived duration is folded into the
        # roll LEDGER (`RollLedger`, `roll_pending_ledger.json`) — memory
        # that survives THIS clear, unlike the marker itself, so a fresh arm
        # right after this one cannot dodge the cumulative bound the way a
        # brand new `RollPending` dodges a single marker's own TTL. Crossing
        # that bound is its own, separate, louder escalation.
        now = time.time()
        roll_pending = read_roll_pending()
        if roll_pending is not None and roll_pending.expired(now):
            _escalate_roll_pending_expired(
                roll_pending, now=now, holders=running_entry_keys(entries),
            )
            ledger = read_roll_ledger()
            was_escalated = ledger.escalated
            ledger = ledger.record_expiry(roll_pending, now=now)
            write_roll_ledger(ledger)
            if ledger.escalated and not was_escalated:
                _escalate_roll_ledger(ledger, now=now)
            clear_roll_pending()
            roll_pending = None
        if roll_pending is not None:
            reconcile_only = True
        effective_capacity = 0 if reconcile_only else max_parallel

        # #1757: run each held gate's `--resume-when` BEFORE deciding
        # anything, and hand the results to `plan_tick` as data so the
        # decision half stays pure.  Deliberately skipped under `--dry-run`:
        # the probe is an arbitrary operator-authored shell command and
        # `--dry-run` promises to touch nothing.  The consequence — a dry run
        # reports the gate as still held even if the deploy just landed — is
        # stated in the output rather than left for the operator to discover.
        probes: dict[str, ProbeResult] = {}
        pending = pending_probe_targets(entries)
        if pending and dry_run:
            click.echo(
                f"(--dry-run: not running {len(pending)} --resume-when probe(s); "
                "a held gate below may already be releasable)"
            )
        elif not dry_run:
            for target in pending:
                probes[target.key] = _run_resume_probe(target)

        # #1845/#1844: the drive's own `drive_exited` summary — and, when it
        # was a PERMANENT pre-dispatch guard refusal, that fact too — for
        # each `running` entry, when one was recorded for THIS launch. Read
        # here (the shell) and handed to `plan_tick` as data, same as
        # `probes`, so a "no session, no active work, nothing landed"
        # reconcile can report the drive's real reason instead of a
        # synthesised "drive session died" for an exit that was actually
        # deliberate, and — when it was a deterministic refusal — block
        # immediately instead of spending an attempt on a guaranteed-to-fail
        # retry. #2019 adds a second permanent cause with the same handling:
        # a drive that exited on its own dead-end predicate.
        exit_reasons, exit_refused, exit_dead_end = _fetch_exit_reasons(entries)

        # #2063: for every entry parked on a missing Gate-A human sign-off,
        # re-read the recorded verdict so `plan_tick` can un-park it the tick
        # after the operator approves. Board-only (the (repo, milestone) pair
        # is embedded in the park reason's marker), so this costs nothing per
        # tick when no entry is parked that way — which is the common case.
        gate_a_pending = _fetch_gate_a_pending(entries)

        # #3971: the same live re-read, for every entry parked on a size-
        # triage review still in flight — see `_fetch_size_triage_pending`'s
        # docstring for the incident this closes (a flagged issue's
        # drive-queue row, and every `after=` dependent behind it, stuck
        # `blocked` even after the triage leg posted `proceed`).
        size_triage_pending = _fetch_size_triage_pending(entries)

        # #2182: for every entry parked on a CI reason, a fresh single-entry
        # re-derivation of its gate, taken live THIS tick — see
        # `_fetch_live_ci_gate`'s docstring for the gap this closes (a park
        # on the daemon-host tick could previously be released only by the
        # #2158 45-minute ceiling, never by CI actually reporting, because
        # this tick's board read never computes a live `merge_plan`).
        # #2347: the reason half — lets a still-parked entry's `last_reason`
        # be rewritten when the real cause is "GitHub unreachable" rather
        # than whatever it originally parked on; see `plan_tick`'s
        # `live_ci_gate_reason` parameter.
        live_ci_gate, live_ci_gate_reason = _fetch_live_ci_gate(entries, config_path)

        # #2230: the same live re-derivation, for RE-EVALUABLE `blocked`
        # entries — see `_fetch_live_blocked_gate`'s docstring for the gap
        # this closes (quadraui#309 sat `blocked` ~11h on a merge that was
        # landable for most of that window, and nothing ever looked again).
        live_blocked_gate, live_blocked_gate_reason, live_blocked_unreadable = (
            _fetch_live_blocked_gate(entries, config_path)
        )

        # #3695: the sibling re-check for the ONE `(#2019)` dead-end shape
        # `is_permanent_block_reason` deliberately excludes above — a
        # Test-stage ROUTING dead end whose cause is fleet state (a machine
        # merely busy, briefly unhealthy, or paused/cordoned), not anything
        # deterministic. See `_fetch_live_test_routing_clear`'s docstring
        # for the gap this closes (27 hand `--reset`s since August).
        live_test_routing_clear, live_test_routing_reason = (
            _fetch_live_test_routing_clear(entries, config_path)
        )

        # #4004: the Work-dispatch sibling of the #3695 recheck just above
        # — a credential-probe refusal is also fleet state (a live
        # `/health`/credential probe reading), not a permanent cause. See
        # `_fetch_live_credential_routing_clear`'s docstring for the gap
        # this closes (quadraui#2361 sat `blocked` until an operator ran
        # `doctor-act requeue` by hand).
        live_credential_routing_clear, live_credential_routing_reason = (
            _fetch_live_credential_routing_clear(entries, config_path)
        )

        # #3577: the same live re-derivation, for `running` entries whose
        # OWN exit this tick already named a merge-gate block — see
        # `_fetch_live_running_merge_gate`'s docstring for the gap this
        # closes (`_reconcile_running`'s fix-round-ceiling exemption reads
        # `facts.merge_gate_status`, which — like the CI/blocked gates above
        # — is never populated on the daemon-host tick without a live
        # re-derivation).
        live_running_merge_gate, live_running_merge_gate_reason = (
            _fetch_live_running_merge_gate(entries, exit_reasons, config_path)
        )

        # #2350: for every entry the two live re-checks above just found
        # clear, also confirm — from the board's own recorded Test/Review
        # verdicts — that Merge was the only gate ever still shut, so
        # `plan_tick` can attempt it directly this tick instead of spending
        # a relaunch. See `_fetch_merge_only_ready`'s docstring.
        merge_only_ready = _fetch_merge_only_ready(
            entries, live_ci_gate, live_blocked_gate, config_path
        )

        # #2602: a live re-check for every `after=` pre-req the cached board
        # cannot yet confirm landed — see `_fetch_live_prereq_terminal`'s
        # docstring for the gap this closes (a pre-req that merges/closes
        # between `/board` builds used to permanently block every dependent
        # chained `--after` it, recoverable only by a manual remove+add).
        live_prereq_terminal = _fetch_live_prereq_terminal(entries, board, config_path)

        # #4497: a live one-level-only stacking check for every `waiting`
        # entry (in a repo that opted into `pipeline.stacking`) whose ONLY
        # outstanding `after=` edge might be a legitimate stacking parent
        # — see `_fetch_stack_candidates`'s own docstring. Costs nothing
        # when no repo has opted in.
        stack_candidates = _fetch_stack_candidates(entries, board, config_path)

        # #4227: which issues an in-flight tranche row's single closing PR
        # is going to close — the children riding it have no queue row of
        # their own, so an `after=` edge naming one has nothing to read
        # without this. See `_fetch_tranche_prereq_members`.
        tranche_members = _fetch_tranche_prereq_members()

        # #4245 part 7: the identical mapping for an in-flight ride-along
        # bundle — see `_fetch_ride_along_prereq_members`.
        ride_along_members = _fetch_ride_along_prereq_members()

        # #2101: release cordons. THIS is the hole the issue names — the
        # queue's launcher had zero pause awareness (`coord/drive.py` checks
        # pause only when routing a *worker*), so a cordoned host kept getting
        # drive sessions launched on it and the fleet could never drain into
        # a rollable state.
        cordons = _fetch_cordons()

        # #3600: for every UNPINNED waiting entry, is EVERY machine capable
        # of its repo currently paused or cordoned? Before this, only a
        # PINNED entry's own cordon was checked (`_cordon_reason` above) —
        # an unpinned entry launched unconditionally and discovered the
        # empty candidate list only at actual `coord drive --tmux` launch
        # time, dying within its startup grace window having burned an
        # attempt (quadraui#1102/#1103, both went `blocked` during a
        # fleet-wide release cordon).
        no_eligible_host = _fetch_no_eligible_host(entries, config_path)

        # #2314: is THIS host's own `coord` a drifted editable checkout?
        # Escalates `coord.cli._warn_if_editable_checkout_moved` from an
        # advisory-only startup warning (nothing unattended ever reads) to
        # an actual refusal — see `_editable_drift_alert` and `plan_tick`'s
        # `editable_drift` parameter for the gate itself.
        editable_drift = _fetch_editable_drift()

        # #1794: the clock is the shell's to read, never `coord.drive_queue`'s.
        # It powers the startup grace window on both sides of the tick — a
        # drive launched seconds ago is `starting`, not dead, and cannot be
        # relaunched — so a tick that fires immediately after another (which
        # `docs/DRIVE_QUEUE.md` §2's install sequence reliably produces) sees
        # a running entry rather than a phantom death.
        #
        # #1870: same posture for the machine's own identity. Liveness is a
        # LOCAL tmux read; without `local_host` a tick on host B would read a
        # healthy drive launched on host A as dead the instant it fell out of
        # #1794's grace window, and reap it.
        plan = plan_tick(
            entries,
            board,
            effective_capacity,
            max_parallel_per_repo=max_parallel_per_repo,
            repo_max_parallel=repo_max_parallel,
            probes=probes,
            now=now,
            local_host=_local_host_id(),
            exit_reasons=exit_reasons,
            exit_refused=exit_refused,
            exit_dead_end=exit_dead_end,
            gate_a_pending=gate_a_pending,
            size_triage_pending=size_triage_pending,
            cordons=cordons,
            no_eligible_host=no_eligible_host,
            live_ci_gate=live_ci_gate,
            live_ci_gate_reason=live_ci_gate_reason,
            live_blocked_gate=live_blocked_gate,
            live_blocked_gate_reason=live_blocked_gate_reason,
            live_blocked_unreadable=live_blocked_unreadable,
            editable_drift=editable_drift,
            merge_only_ready=merge_only_ready,
            roll_pending_reason=roll_pending.describe() if roll_pending is not None else "",
            roll_pending_set_at=roll_pending.set_at if roll_pending is not None else None,
            live_prereq_terminal=live_prereq_terminal,
            stack_candidates=stack_candidates,
            # #2972: the SAME `pipeline.max_fix_rounds` reading `_launch_argv`
            # uses below (see `_pipeline_max_fix_rounds_default`'s docstring)
            # — so `_reconcile_running`'s fix-round ceiling and the launch it
            # gates never disagree about the budget.
            fix_round_config_default=_pipeline_max_fix_rounds_default(config_path),
            live_running_merge_gate=live_running_merge_gate,
            live_running_merge_gate_reason=live_running_merge_gate_reason,
            live_test_routing_clear=live_test_routing_clear,
            live_test_routing_reason=live_test_routing_reason,
            live_credential_routing_clear=live_credential_routing_clear,
            live_credential_routing_reason=live_credential_routing_reason,
            tranche_members=tranche_members,
            ride_along_members=ride_along_members,
        )

        if roll_pending is not None:
            # #2587: name the marker, not just the generic reconcile-only
            # notice below — an operator reading the journal should see WHY
            # without cross-referencing `coord drive-queue status`.
            click.echo(
                f"({roll_pending.describe()}: updating queue state, launching "
                f"nothing until the queue empties out — {plan.occupied} "
                "entries still occupying a slot)"
            )
        elif reconcile_only:
            # #2110: capacity 0 already makes `plan_tick` return before its
            # capacity walk (no deferrals, no queue-level alert, no launch —
            # see its docstring's step 3), so `plan.launch` is guaranteed
            # `None` below without any extra branching here. This line exists
            # purely so the log reads as an intentional reconcile-only run
            # rather than a queue that mysteriously stopped launching.
            click.echo("(--reconcile-only: updating queue state, launching nothing)")

        for line in render_plan(plan, dry_run=dry_run):
            click.echo(line)
        if dry_run:
            return

        _apply_writes(plan)

        # Native tranche rows advance on their own track, outside the
        # capacity walk above: a row's children are one dispatch, not one
        # launched drive per step, and the Test/review/PR tail launches no
        # drive at all. Deliberately AFTER the `dry_run` return just above
        # (it dispatches legs and opens a PR) and skipped under
        # `--reconcile-only`, which promises to start nothing new.
        if not reconcile_only:
            for line in _advance_tranche_rows(config_path):
                click.echo(line)
            # #4227: a row's advance above may itself have just set
            # `row.state = "failed"` (`integrate_tranche_row`'s merge-
            # declined branch) — this runs AFTER that save lands, in the
            # same tick, so a row never sits `"failed"` for one whole
            # extra tick before its children are handed back.
            for line in _requeue_tranche_rows():
                click.echo(line)
            # #4245 part 7: settle/release every in-flight ride-along
            # bundle against its anchor's own row, same placement logic
            # (and the same "after the state write that may have just
            # triggered it" reasoning) as the tranche pair just above.
            for line in _reconcile_ride_along_bundles():
                click.echo(line)

        # #3413: the writes have LANDED — but ONLY a tick that reached
        # `plan_tick`'s step-4 walk actually re-stamped every queue row's
        # `reason_at`, the exact quantity whose 23-60-minute ages were the
        # incident's core evidence. `plan.walked_queue` is that fact,
        # reported by the function that either walked or did not; see its
        # field comment for the five pre-walk exits that leave it False.
        #
        # The review round that rejected the first cut of this guard was
        # right about why an unconditional stamp here is worthless: a
        # roll-pending marker forces `reconcile_only` (just above) on EVERY
        # periodic tick for up to `ROLL_PENDING_DEFAULT_TTL_SECONDS` (3600s),
        # each of which reaches this line reporting `Result=success` while
        # walking nothing. Stamping on those would reset the clock every 3
        # minutes for an hour and the 900s bar could never be crossed — for
        # the cause the incident's own timeline fits best, since it happened
        # during a live roll with this very host cordoned for it.
        #
        # Holds are credited instead of stamped, so the clock PAUSES for a
        # legitimate roll and RESUMES — rather than restarting — the moment
        # it lifts. Every hold is separately bounded by its own louder guard
        # (see `DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS`), so nothing here
        # needs to re-litigate how long a roll may take.
        #
        # Deliberately AFTER the `dry_run` return above: `tick --dry-run` is
        # the command the operator reached for to DIAGNOSE this incident, and
        # it applies no writes, so no row's `reason_at` moves. Stamping the
        # clock from it would have the diagnostic silently paper over the
        # very staleness it was run to investigate. Equally deliberately
        # BEFORE the launch subprocess below: launching is not what this
        # measures, and a queue with nothing launchable is still being
        # walked perfectly well.
        if plan.walked_queue:
            _note_drive_queue_evaluation(time.time())
        else:
            # Name the hold honestly, in the operator's own vocabulary, so a
            # recorded pause can be traced back to the thing that caused it.
            # The three `*_reason` fields are mutually exclusive by
            # construction — each of `plan_tick`'s early returns sets only
            # its own, and none of them is part of `plan_base` — so the
            # order between them is presentation, not precedence. `plan.held`
            # is checked LAST of the specific cases because, unlike those, it
            # is derived from `holds` (which IS in `plan_base`) and so can be
            # populated on a return that stopped for some other reason
            # entirely. `at capacity` is the residual: step 3 with a real,
            # non-zero ceiling, which is the queue working as intended.
            if plan.roll_pending_reason:
                _hold_reason = plan.roll_pending_reason
            elif plan.cordon_reason:
                _hold_reason = f"host cordoned: {plan.cordon_reason}"
            elif plan.drift_reason:
                _hold_reason = f"editable checkout {plan.drift_reason}"
            elif explicit_reconcile_only:
                _hold_reason = "--reconcile-only (or --max-parallel 0)"
            elif plan.held is not None and plan.held.stops_fleet:
                _hold_reason = f"fleet-scoped deploy gate held: {plan.held.key}"
            else:
                _hold_reason = (
                    f"at capacity: {plan.occupied}/{plan.capacity} occupied"
                )
            _note_drive_queue_hold(time.time(), _hold_reason)

        # #2587: this tick's own reconciliation (just applied above) may have
        # been the very thing that emptied the queue out — `plan.occupied` is
        # the POST-reconcile reading (see `RollPending`'s docstring), so this
        # is the earliest point at which "the inter-drive gap arrived" can be
        # known. Fires the roll the INSTANT that is true, rather than polling
        # a separate bounded drain — the whole point of #2587. Skipped
        # entirely once `dry_run` has already returned above, matching
        # `--dry-run`'s "mutate nothing" contract for every other write in
        # this function.
        if roll_pending is not None:
            # #2870: `plan.occupied == 0` alone is the pre-#2854 reading —
            # a between-legs row with no live assignment right now, past
            # its settle window, can sit `occupied` here (e.g. #1870's
            # `unknown` verdict for a row launched on another host)
            # forever, even though `coord release propagate` itself would
            # already call the fleet quiescent for that exact row. See
            # `_roll_pending_may_fire`'s own docstring for the full
            # mechanism and the incident this closes.
            fire_ready, fire_note = _roll_pending_may_fire(
                occupied=plan.occupied, now=now, queue_rows=raw_queue_rows
            )
            if fire_ready:
                if plan.occupied and fire_note:
                    click.echo(
                        f"(queue still shows {plan.occupied} occupying a slot, "
                        f"but #2854's settle-window reading calls it quiescent — "
                        f"{fire_note} — attempting the roll anyway)"
                    )
                fired, detail = _fire_pending_roll()
                if fired:
                    # #2587 review: this must NOT clear the marker. `fired`
                    # here only means `systemctl --user start --no-block`
                    # returned 0 — i.e. the start request was ACCEPTED — not
                    # that a roll happened; `--no-block` returns the instant
                    # the job is queued, before the spawned unit has even
                    # begun executing, let alone reached its own read of this
                    # marker. Clearing it here, in this same statement, raced
                    # the freshly spawned `coord-release-window.service` out
                    # from under it on every real invocation: that process
                    # (`coord.commands.release.release_nightly_window`, run
                    # with no `--target`) re-resolves the target from scratch
                    # — a PyPI lookup plus a fleet-wide health gather, both
                    # real network I/O — before it ever reaches its own
                    # `existing = read_roll_pending()`. By then this tick's
                    # `clear_roll_pending()` had already run, so `existing`
                    # was always `None` and the spawned process took the "no
                    # marker pending -> (re)set one and return" branch
                    # instead of ever calling `coord release propagate` — the
                    # roll never actually happened, silently, forever.
                    #
                    # The marker now stays exactly as it was (nothing here
                    # rewrites `set_at`/`deferrals` either — this tick spends
                    # no deferral on a successful fire attempt) and is
                    # cleared ONLY by the spawned process itself, and only
                    # once it has confirmed the roll — see
                    # `release_nightly_window`'s "existing marker pending for
                    # THIS target" branch, which attempts `coord release
                    # propagate` and clears the marker on a verified/rolled/
                    # up-to-date outcome. A `systemctl --user start` against
                    # an already-active `Type=oneshot` unit is systemd's own
                    # no-op (see `deploy/coord-release-window.service`), so
                    # re-firing on every subsequent tick while that process
                    # is still mid-run (or has already finished and cleared
                    # the marker, in which case `roll_pending` reads `None`
                    # next tick and this branch is never reached again) costs
                    # nothing. Bounded, as ever, by the marker's own TTL — a
                    # roll that never confirms still self-clears, per
                    # `RollPending.expired`, rather than holding the queue
                    # down waiting for a confirmation that never comes.
                    click.echo(
                        f"requested roll for {roll_pending.describe()}: {detail} "
                        "— marker left in place; coord-release-window.service "
                        "clears it once `coord release propagate` confirms the "
                        "roll"
                    )
                else:
                    # Could not even hand off to systemd — stays pending, one
                    # deferral spent, retried next tick. Loud (stderr): a
                    # roll that is quiescent-ready but cannot be started is
                    # not the benign "still busy" case below.
                    bumped = _bump_roll_pending_deferral(roll_pending)
                    write_roll_pending(bumped)
                    click.echo(
                        f"roll pending for v{roll_pending.target_version}: queue is "
                        f"quiescent but could not start coord-release-window.service "
                        f"({detail}) — will retry next tick "
                        f"({bumped.deferrals}/{bumped.max_deferrals} deferrals)",
                        err=True,
                    )
            else:
                # Still busy — the normal, expected steady state while
                # waiting for a gap. Quiet on purpose: this is every tick's
                # cadence (every ~3 minutes in production) until the gap
                # arrives, same "benign, not a stall" reasoning
                # `Deferral.benign` already applies to a cordon/repo-limit/
                # backoff deferral elsewhere in this module.
                bumped = _bump_roll_pending_deferral(roll_pending)
                write_roll_pending(bumped)

        # #4491 tranche 3: keep every stacked row's branch tracking its
        # recorded parent — right before the merge attempts below, so a
        # row whose parent merged this same tick is already rebased past
        # it before `_run_merge_only_candidates`/a live `coord merge`
        # checks its gates. Best-effort and silent on any failure: the
        # daemon's own periodic `coord.reconcile.reconcile_board_merges`
        # tick (which this same sweep is also wired into) is the
        # authoritative, always-on path — this call only closes the race
        # for a tick running on a host with its own local checkout,
        # between this tick's reconciliation and a `coord merge` attempt
        # it triggers moments later. Skipped under `--reconcile-only`, for
        # the same reason sweep below skips a live external action.
        if not explicit_reconcile_only:
            _reconcile_stacked_children_best_effort(config_path)

        # #2350: attempt the direct merges `plan_tick` marked `merge_only`,
        # right after the rest of the plan's writes have landed. Skipped
        # under an EXPLICIT `--reconcile-only`/`--max-parallel 0`
        # (`explicit_reconcile_only`, captured above before a roll-pending
        # marker can force plain `reconcile_only`) — that mode's whole
        # contract is "update queue state, launch nothing", and a live
        # `coord merge --only` attempt is exactly the external action it
        # promises not to take, same posture as the launch subprocess
        # further down. Deliberately NOT skipped merely because a roll is
        # pending (#2587 review): merging an already-fully-approved entry
        # is not "launching new work" — it is completing work the queue
        # already decided to do — and letting it proceed frees that entry
        # instead of leaving it queued, unmerged, for the marker's entire
        # span for no reason connected to the roll.
        if not explicit_reconcile_only:
            _run_merge_only_candidates(plan, config_path)
        else:
            # A `parked`/`blocked`-origin candidate's row is already sitting
            # in that same state from an earlier tick, so skipping the merge
            # attempt here just leaves it exactly where `--reconcile-only`
            # promises to leave everything — unchanged. A `running`-origin
            # candidate (#3786) is different: its `merge_only` Reconcile
            # deliberately wrote no state (see its docstring), banking on
            # THIS call to decide the row's real next state live. Skip that
            # call under `--reconcile-only` and the row is stuck reading
            # `running` for a session this tick never actually touched —
            # invisible to `coord drive-queue diagnose`, whose dead-leg rule
            # only ever looks at `parked`/`blocked` rows. Defer it to
            # `waiting` instead: a state WRITE, not the external merge
            # attempt `--reconcile-only` refuses to make, so it still keeps
            # that mode's own promise.
            from coord.state import update_drive_queue_entry  # noqa: PLC0415

            for target in plan.merge_only:
                if target.state != STATE_RUNNING:
                    continue
                update_drive_queue_entry(
                    target.repo,
                    target.issue,
                    state=STATE_WAITING,
                    last_reason=(
                        f"{target.last_reason} — merge gate read clear, but "
                        "this tick ran --reconcile-only/--max-parallel 0, so "
                        "deferring the merge-only attempt rather than taking "
                        "it; will retry live on an ordinary tick"
                    ),
                    session_name=None,
                )

        # #2535: independent of the drive-queue plan above (this scans the
        # MERGE queue directly, not drive-queue rows) — best-effort
        # observability for any entry blocked solely on stale-but-green
        # checks with an already-approved review. #3266: no longer a CI
        # re-run — a same-base `gh run rerun` can never clear staleness, so
        # this only records an audit row now, never a `gh` mutation. Left
        # gated on the FULL `reconcile_only` (roll-pending included, unlike
        # the merge-only fast path just above) purely to keep this tick's
        # read-only surfaces consistent with each other while a roll is
        # pending, not because there is still an external action to defer.
        if not reconcile_only:
            _run_auto_revalidate_checks_stale(config_path)

        # #2235 Phase 0: record every entry this tick moved INTO or OUT OF
        # `blocked`/`parked`, with the reason the queue stated and — for a
        # release — what the release itself reveals about the true cause.
        # Derived entirely from `entries` (the pre-tick snapshot) and `plan`
        # (already decided, already applied); nothing is re-read and nothing
        # here feeds back into the tick.
        #
        # `_record_block_log` -> `block_log.record` already swallows its own
        # I/O errors, but `plan_events` itself is NOT wrapped there — it is a
        # pure function over `entries`/`plan` with no I/O to fail, but the
        # module's own invariant ("recording must never change a decision"
        # / "an observability append that can fail a tick is strictly worse
        # than no observability" — see `coord/block_log.py`'s docstring) means
        # even an unanticipated edge case here must not turn an
        # already-applied, already-successful tick into a reported CLI
        # failure. Broad and silent to match `_record_operator_release`'s own
        # defensive read above.
        try:
            from coord.block_log import plan_events  # noqa: PLC0415

            _record_block_log(
                plan_events(entries, plan, host=_local_host_id(), now=time.time())
            )
        except Exception:  # noqa: BLE001 — observability only, never blocks the tick
            pass

        by_key = {e.key: e for e in entries}
        # #4085: every per-entry `_escalate` call below records its key
        # here, so `_reap_resolved_drive_queue_escalations` (run once, at
        # the end of this tick's reconciliation) never dismisses a record
        # THIS tick just raised — see that function's own docstring.
        escalated_this_tick: set[tuple[str, int]] = set()
        for item in plan.blocked:
            parsed = parse_key(item.key)
            if parsed is None:
                continue
            entry = by_key.get(item.key)
            _escalate(
                parsed[0],
                parsed[1],
                reason=item.reason,
                gates=(
                    f"queue_state=blocked | position="
                    f"{entry.position if entry else '?'} | after="
                    f"{','.join(entry.after) if entry and entry.after else '(none)'}"
                ),
                command=_blocked_escalation_command(
                    entry, item.key, item.reason, config_path=config_path,
                ),
                written=escalated_this_tick,
            )

        # The same-tick board-doctor pass for the rows the loop above just
        # blocked on the #2972 fix-round ceiling: classify each from its
        # failing Test leg's own evidence and, when one reads as a real,
        # branch-specific failure, dispatch the investigate tier's leg now
        # rather than waiting up to an hour for the scheduled sweep. Run
        # here, right after the block's own escalation, so the two readings
        # of the same edge cannot disagree about which rows this tick
        # blocked. Skipped under `--reconcile-only`, which promises to
        # start nothing new, and already past the `--dry-run` return above.
        if not reconcile_only:
            for line in _run_test_failure_edge_sweep(plan, _config_for_defaults()):
                click.echo(line)

        # #2230: an entry #2230's sweep would have resumed, but has already
        # oscillated blocked/waiting :data:`MAX_BLOCKED_RESUMES` times — the
        # "say so out loud" half of the issue. This is a SEPARATE record from
        # the `plan.blocked` loop above (that one only fires the tick an
        # entry FIRST reaches `blocked`; this one fires on every tick the
        # ceiling stays hit, same posture the queue-level alert already takes
        # for an ongoing stall) so the escalation names the oscillation
        # itself, not just "still blocked".
        for item in plan.reconciles:
            if item.outcome != "oscillating":
                continue
            parsed = parse_key(item.key)
            if parsed is None:
                continue
            entry = by_key.get(item.key)
            _escalate(
                parsed[0],
                parsed[1],
                reason=item.reason,
                gates=(
                    f"queue_state=blocked | resumes={entry.resumes if entry else '?'}"
                    f"/{MAX_BLOCKED_RESUMES} | position="
                    f"{entry.position if entry else '?'}"
                ),
                command=_blocked_escalation_command(
                    entry, item.key, item.reason, config_path=config_path,
                ),
                written=escalated_this_tick,
            )

        # #2806: a `blocked` entry #2230's sweep targeted this tick, but whose
        # live gate probe came back with no evidence at all — a merge-queue
        # row not enqueued yet, a missing PR number, `entry_gate_status`
        # raising. Distinct from BOTH the silent "no evidence, never asked"
        # case (pre-#2806 behaviour, still silent) and the oscillating loop
        # above: this says "I tried to read this entry's gate and could not",
        # which must never render the same as "I read it and it is still
        # shut" — see `coord.drive_queue._reconcile_blocked_unreadable`'s
        # docstring for the incident (vimcode#555) this closes.
        for item in plan.reconciles:
            if item.outcome != "gate_unreadable":
                continue
            parsed = parse_key(item.key)
            if parsed is None:
                continue
            entry = by_key.get(item.key)
            # #3016: NEVER the `remove && add` requeue here — `item.reason`
            # already says "the next tick re-probes rather than guessing"
            # (#2806); a destructive requeue directly contradicts that, and
            # would additionally discard a completed Work/Test/Review cycle
            # for no reason connected to what actually failed (a probe, not
            # a gate). The read-only inspect command is the only thing safe
            # to propose when the tick itself does not yet know what shape
            # this block is.
            _escalate(
                parsed[0],
                parsed[1],
                reason=item.reason,
                gates=(
                    f"queue_state=blocked | gate_reading=unreadable | "
                    f"position={entry.position if entry else '?'}"
                ),
                command=merge_plan_inspect_command(parsed[0]),
                written=escalated_this_tick,
            )

        # #3719: a `parked` entry whose park reason names a policy (#2234)
        # or premise (#3164) refusal never resumes on its own — see
        # `plan_tick`'s pre-pass above (`is_policy_refusal_reason`/
        # `is_premise_refusal_reason` both just `continue`, leaving the
        # entry parked rather than falling through to the CI-park auto-
        # resume) — so without this it sits invisible until an operator
        # happens to notice it in `coord drive-queue list`. Gate-A
        # (#2063), throttle-skip (#2977), `merge_ci_pending` (#1891), and
        # the issue-cache-stale (#2858) parks are deliberately NOT swept
        # here: all four are documented, by the same pre-pass, to clear
        # themselves with no human decision needed — exactly the
        # auto-resolvable half #3719 says must NOT be escalated.
        #
        # This fires once: `plan.reconciles` only carries a `"parked"`
        # entry for *this* key on the single tick `_reconcile_running`
        # first parks it (a running entry hitting the refusal) — every
        # later tick the entry stays parked, the pre-pass above `continue`s
        # without emitting a `Reconcile` for it at all, so there is no
        # repeat entry here to re-escalate on.
        for item in plan.reconciles:
            if item.outcome != "parked":
                continue
            if not (
                is_policy_refusal_reason(item.reason)
                or is_premise_refusal_reason(item.reason)
            ):
                continue
            parsed = parse_key(item.key)
            if parsed is None:
                continue
            entry = by_key.get(item.key)
            kind = "premise" if is_premise_refusal_reason(item.reason) else "policy"
            # Best-effort, matching `_record_checks_stale_escalation`'s own
            # posture: the write above (`_apply_writes(plan)`) already
            # landed, so a failure recording the escalation itself must not
            # turn an otherwise-successful tick into a reported CLI failure.
            # The stdout line is the floor, and here it is load-bearing: the
            # sweep fires once per park, so a failure anywhere in this block
            # (including inside `_refusal_park_escalation_command`, which
            # reaches `gh` for #2377's open-PR check) loses this entry's ONLY
            # escalation permanently — it must at least leave a trace.
            try:
                aid, _status, _machine = _latest_work_assignment(
                    parsed[0], parsed[1]
                )
                _escalate(
                    parsed[0],
                    parsed[1],
                    reason=item.reason,
                    gates=(
                        f"queue_state=parked | refusal={kind} | position="
                        f"{entry.position if entry else '?'}"
                    ),
                    command=_refusal_park_escalation_command(
                        entry,
                        item.key,
                        item.reason,
                        kind,
                        config_path=config_path,
                    ),
                    assignment_id=aid or None,
                    written=escalated_this_tick,
                )
            except Exception as exc:  # noqa: BLE001 — the stdout line is the floor
                click.echo(
                    f"  (could not record the {kind}-refusal park escalation "
                    f"for {item.key}: {exc})"
                )

        # #3695 review finding 1: `_apply_writes(plan)` above only ever
        # touches `_DRIVE_QUEUE_UPDATABLE` columns on the DRIVE QUEUE row
        # itself (`update_drive_queue_entry`) — it has no way to reach the
        # parent work assignment's own `test_state`/`test_reason` columns.
        # A `test_routing_recovered` reconcile flips the queue row back to
        # `waiting`, but if the assignment's `test_state` is left at its
        # stale `blocked` reading, `dispatch_pending_smoke` keeps skipping
        # the row (it never considers a row whose `test_state` already
        # reads `blocked`) and `coord.dead_end.detect_dead_end` immediately
        # re-observes the same stale state and re-raises the dead end on
        # its very next look — the self-clear this issue exists to add
        # would silently do nothing in production. `coord.state
        # .reset_work_test_state` is the exact call `coord diagnose --stage
        # test --reset` itself makes (see `_reset_test_stage`) — this is
        # that same reset, fired automatically instead of by a human.
        #
        # #3695 review round 2: the reset is OBSERVED, never assumed. Its
        # return value (rows updated) is bound and a fresh
        # `test_reset_candidates` re-read confirms nothing is still set —
        # exactly what `coord.diagnose._reset_test_stage` does around the
        # same call, and what epic #2096 requires of any success report. An
        # unconfirmed clear takes the honest path instead: no
        # `test_routing_recovered` audit row, a warning plus its own
        # business-tier `test_routing_recovery_unconfirmed` row, and the queue
        # row put BACK to `blocked` (pre-tick attempts restored, the bumped
        # `resumes` kept so repeated failures still reach #2230's ceiling
        # and escalate). Leaving it `waiting` would launch a fresh Work leg
        # straight into the same poisoned gate — `build_gate_report` and
        # `dispatch_pending_smoke` both read that stale `blocked`
        # `test_state` — while the audit log claimed it had healed.
        unconfirmed_test_recovery: set[str] = set()
        from coord.audit import record_audit  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            reset_work_test_state,
            test_reset_candidates,
        )

        for item in plan.reconciles:
            if item.outcome != "test_routing_recovered":
                continue
            parsed = parse_key(item.key)
            if parsed is None:
                continue
            repo_name, issue_number = parsed
            updated = 0
            unconfirmed: str | None = None
            try:
                updated = reset_work_test_state(repo_name, issue_number)
                if not updated:
                    unconfirmed = (
                        "the reset matched no work assignment row for this "
                        "issue"
                    )
                else:
                    still_set = [
                        f"{aid} ({typ}): {ts}"
                        for aid, typ, ts in test_reset_candidates(
                            repo_name, issue_number
                        )
                        if ts
                    ]
                    if still_set:
                        unconfirmed = (
                            f"the reset reported {updated} row(s) updated, but "
                            f"test_state is STILL set on re-read for: "
                            f"{', '.join(still_set)}"
                        )
            except Exception as exc:  # noqa: BLE001 — never let a failed
                # reset turn an already-applied tick into a reported CLI
                # failure; it is reported through the row and the audit log
                # (below) instead, which is what an operator actually reads.
                unconfirmed = (
                    f"the reset raised {type(exc).__name__}: {exc}"
                    if str(exc)
                    else f"the reset raised {type(exc).__name__}"
                )
            if unconfirmed is None:
                record_audit(
                    tier="business",
                    category="test",
                    event_type="test_routing_recovered",
                    actor="drive-queue-tick",
                    summary=(
                        f"Test-stage routing dead end self-cleared: "
                        f"{repo_name}#{issue_number}"
                    ),
                    repo=repo_name,
                    issue=issue_number,
                    details={"reason": item.reason, "assignments_reset": updated},
                )
                continue
            unconfirmed_test_recovery.add(item.key)
            entry = by_key.get(item.key)
            reason = test_routing_recovery_unconfirmed_reason(
                entry.last_reason if entry else None, unconfirmed
            )
            log.warning(
                "test-routing self-clear (#3695) NOT confirmed for %s: %s",
                item.key,
                unconfirmed,
            )
            update_drive_queue_entry(
                repo_name,
                issue_number,
                state=STATE_BLOCKED,
                attempts=entry.attempts if entry else 0,
                last_reason=reason,
            )
            record_audit(
                # Business tier, same as the recovery it replaces: an
                # `operational` row is DROPPED outright under
                # `audit.level: business` (see `record_audit`), and the
                # failed half of a self-clear is exactly the row an
                # operator needs to still be there.
                tier="business",
                category="test",
                event_type="test_routing_recovery_unconfirmed",
                actor="drive-queue-tick",
                summary=(
                    f"Test-stage routing self-clear NOT confirmed, staying "
                    f"blocked: {repo_name}#{issue_number}"
                ),
                repo=repo_name,
                issue=issue_number,
                details={"observed": unconfirmed, "assignments_reset": updated},
            )
            click.echo(
                f"self-clear not confirmed for {item.key}: {unconfirmed} "
                "— left blocked (#3695)"
            )

        # #4004: the Work-dispatch sibling of `test_routing_recovered`'s
        # audit recording just above — but with no second table to confirm.
        # A credential-probe-refusal self-clear only ever touches the drive
        # queue row itself (`state`/`attempts`/`resumes`/`last_reason`, all
        # applied by `_apply_writes(plan)` above, same as every other
        # reconcile outcome) — unlike `test_routing_recovered`, there is no
        # parent assignment `test_state` to reset and re-confirm, so this is
        # unconditional, not gated behind an observe-then-record dance.
        # "RECORDING, NOT SILENCE" (`coord.dispatch_liveness`'s own framing):
        # a suppressed, permanent-looking block quietly turning routable
        # again is exactly the kind of recovery an operator needs visible in
        # `coord audit`, not just inferred from the row flipping back to
        # `waiting`.
        for item in plan.reconciles:
            if item.outcome != "credential_routing_recovered":
                continue
            parsed = parse_key(item.key)
            if parsed is None:
                continue
            repo_name, issue_number = parsed
            record_audit(
                tier="business",
                category="drive",
                event_type="credential_routing_recovered",
                actor="drive-queue-tick",
                summary=(
                    f"Work-dispatch credential-probe refusal self-cleared: "
                    f"{repo_name}#{issue_number}"
                ),
                repo=repo_name,
                issue=issue_number,
                details={"reason": item.reason},
            )

        if plan.alert is not None:
            _escalate(
                QUEUE_ALERT_REPO,
                QUEUE_ALERT_ISSUE,
                reason=plan.alert.reason,
                gates=" | ".join(plan.alert.details),
                command=plan.alert.command,
            )
        else:
            # #2381: ANY resolved alert-raising condition — a released hold,
            # a lapsed/cleared cordon, a fixed editable-drift checkout — must
            # drop the stale escalation record in the SAME tick it resolves,
            # or `status` (and the TUI/`decisions` report reading the same
            # record) keeps shouting the old reason while the queue is
            # demonstrably running again. This used to be gated on `any(h.
            # outcome == "released" for h in plan.holds)` — the deploy-gate
            # case only — so a cleared CORDON (no `plan.holds` entry at all)
            # never cleared its own stale alert. `_clear_queue_alert()` is a
            # no-op when there is nothing to dismiss, so calling it on every
            # alert-free tick is safe and cheap.
            _clear_queue_alert()

        # #2572: independent of the routine alert record just above.
        # `record_drive_escalation`'s `created_at` now survives an unbroken
        # same-reason renewal (#3413), so `status` can show how long this
        # exact drift reason has held — but that is a passive READ an
        # operator has to go look at. This function tracks the identical
        # "how long has THIS SPECIFIC reason held" quantity independently
        # (its own marker file, not `drive_escalations.created_at`) so it
        # can additionally push a direct escalation once it crosses
        # `SELF_CORDON_ESCALATE_AFTER_SECONDS`, without an operator needing
        # to have been watching `status` at all. See that function's own
        # docstring for the incident this closes.
        _escalate_persistent_self_cordon(
            plan.drift_reason, now=now, config_path=config_path
        )

        # #4085: the reaping half of this tick's per-entry escalations —
        # see `_reap_resolved_drive_queue_escalations`'s own docstring.
        # Placed here (after every per-entry `_escalate` call above, and
        # after `_apply_writes(plan)` already landed this tick's state
        # changes) so the fresh `list_drive_queue()` read it takes is a
        # REAL post-write observation, and `escalated_this_tick` already
        # holds every key this tick itself just (re)wrote.
        _reap_resolved_drive_queue_escalations(escalated_this_tick)

        target = plan.launch
        if target is None:
            return
        if target.key in unconfirmed_test_recovery:
            # The only reason this row was launchable at all is the
            # `test_routing_recovered` reconcile above, whose second half —
            # clearing the assignment's own `test_state` — was NOT observed
            # to land. The row is back to `blocked`; spending a Work leg on
            # a gate still reading `blocked` would just dead-end again.
            click.echo(
                f"no launch for {target.key}: its Test-stage self-clear was "
                "not confirmed this tick (#3695)"
            )
            return

        # #2972: pass this entry's own board facts so a relaunch's
        # `--max-fix-rounds` is narrowed to what's actually left (see
        # `_launch_argv`'s docstring) — `board` is this SAME tick's read, the
        # one `plan_tick` above already reconciled against.
        #
        # #4117: *own_reason* for the SAME narrowing decision — prefer
        # *exit_reasons*, this tick's own fresh `drive_exited` read, for an
        # entry relaunching in the SAME tick it just died in; fall back to
        # `target.last_reason`, the row's persisted reason as of the START
        # of this tick, for an entry whose relaunch was deferred to a LATER
        # tick — the common case, since #2273 paces every relaunch behind a
        # post-death backoff. `target` is no longer `STATE_RUNNING` by the
        # time that tick's `_fetch_exit_reasons` runs, so `exit_reasons` has
        # nothing for it, but the retry write that moved it to `waiting`
        # stamped its own death text into `last_reason`, and
        # `entries`/`target` were freshly re-read off the DB at the top of
        # THIS tick — so it is current, not stale. What survives in it by
        # then is the first line of that text plus the backoff sentence
        # (`_augment_backoff_reason`), which is why
        # `is_review_fix_budget_stop_reason` matches on the first line
        # alone — see its docstring.
        own_reason = exit_reasons.get(target.key) or target.last_reason

        # #4245 (part 7, #4220 Phase 2): just before this anchor launches,
        # bundle its qualifying same-epic siblings onto it — best-effort,
        # a no-op for every repo that hasn't opted into `ride_along`, and
        # a no-op once this anchor already has a recorded (non-released)
        # bundle (see the function's own docstring for the full gate).
        # Nothing about `_launch_argv`'s own argv changes; this only runs
        # first so a rider's row is already gone from the queue by the
        # time this launch actually starts.
        try:
            _propose_and_bundle_ride_along(target, entries, _config_for_defaults())
        except Exception:  # noqa: BLE001 — best-effort; never blocks the launch
            pass
        argv = _launch_argv(target, config_path, board.facts(target.key), own_reason)
        try:
            result = subprocess.run(  # noqa: S603 — argv built from coord_argv + typed row
                argv,
                capture_output=True,
                text=True,
                timeout=_LAUNCH_TIMEOUT_SECONDS,
            )
            returncode = result.returncode
            full_output = (result.stderr or result.stdout or "").strip()
            detail = full_output.splitlines()
            message = detail[-1] if detail else ""
        except (subprocess.SubprocessError, OSError) as exc:
            returncode, message = 1, str(exc)
            full_output = message

        # #3600 review round 1: a failed launch used to earn a free pass off
        # a bare substring match ("no unpaused machine" in the subprocess's
        # captured output) — a verdict derived from the SHAPE of an error
        # string, not from any observation of the fleet taken AFTER the
        # launch (epic #2096: "a verdict must come from a post-action
        # observation"). That substring also matches `coord.drive.preflight`'s
        # OTHER raise ("no unpaused machine advertises provider ... for
        # {repo}" — the #1906 provider-mismatch case, a *configuration*
        # defect that must keep burning attempts, not skate past them) and
        # conflated every cause of an empty `hosts` list ("no unpaused
        # machine hosts {repo}"), not just the #3600 pause/cordon/
        # unreachable one. RE-OBSERVE instead: ask the exact same question
        # `plan_tick`'s own precheck asked at the top of this tick
        # (`_fetch_no_eligible_host`, now built on
        # `coord.drive_state.eligible_hosts_for_repo` — the real predicate
        # `pick_machine_choice` filters its candidates against, see that
        # function's docstring), AGAIN, right now, for just this one target.
        # If it STILL reports this repo as hostless, the race #3600 exists to
        # excuse genuinely just happened a second ago; a provider mismatch or
        # any other launch failure never gets flagged by that function in
        # the first place, so this can never misfire the way the substring
        # match did.
        no_eligible_host_now = (
            _fetch_no_eligible_host([target], config_path)
            if returncode != 0
            else {}
        )
        if (
            returncode != 0
            and target.repo in no_eligible_host_now
            and target.deferrals < _NO_ELIGIBLE_HOST_FREE_PASS_MAX_DEFERRALS
        ):
            # Charging an attempt for a condition no retry could have
            # avoided is exactly the #3600 incident (quadraui#1102/#1103
            # going `blocked` on attempts=2 while a `--dry-run` moments
            # later, once the cordon lifted, resolved cleanly) — stay
            # `waiting`, attempts untouched, same posture as the benign
            # deferrals `plan_tick` itself never charges. `deferrals` DOES
            # move here (review non-blocking finding: the free pass used to
            # leave it untouched, unlike every `plan_tick` deferral, so
            # nothing could answer "how long has this been happening?"), and
            # is also what bounds `_NO_ELIGIBLE_HOST_FREE_PASS_MAX_DEFERRALS`
            # above — see that constant's docstring.
            reason = (
                f"no eligible host at launch time for {target.key} — "
                f"{no_eligible_host_now[target.repo]} "
                "(not counted against attempts — #3600)"
            )
            update_drive_queue_entry(
                target.repo,
                target.issue,
                state=STATE_WAITING,
                deferrals=target.deferrals + 1,
                last_reason=reason,
            )
            click.echo(
                f"no launch for {target.key}: {reason}"
            )
            return

        if returncode == 0:
            from coord.drive import drive_session_name  # noqa: PLC0415

            session = drive_session_name(target.repo, target.issue)
            update_drive_queue_entry(
                target.repo,
                target.issue,
                state=STATE_RUNNING,
                session_name=session,
                launched_at=time.time(),
                last_reason="",
                # #1870: stamp THIS host as the launcher so a later tick —
                # possibly on a different machine — knows whose tmux to trust.
                launch_host=_local_host_id(),
            )
            click.echo(f"launched {target.key} in tmux session {session!r}")
            return

        # #1606: `--tmux` only exits 0 once the session is live and writing its
        # run log, so a non-zero exit means nothing is running — record a
        # consumed attempt, never a running entry.
        #
        # #2230: `target` is `plan_tick`'s PRE-tick snapshot — its internal
        # `by_key` is never refreshed after step 1b's writes (see
        # `coord.drive_queue.plan_tick`'s own note on why `by_key` stays
        # frozen). An entry #2230's sweep just resumed from `blocked` had its
        # `attempts` reset to 0 by `_apply_writes` above; reading
        # `target.attempts` here would silently undo that reset the moment
        # the launch subprocess itself fails (before ever reaching tmux) —
        # rare, but exactly the "resumed only to give up again immediately"
        # failure the issue calls out by name. `plan.writes()` carries the
        # freshest resolved value for this key, the same one `_apply_writes`
        # already persisted; fall back to `target.attempts` only when this
        # tick wrote nothing for it (the common case — no reconcile touched
        # this entry's `attempts`).
        base_attempts = dict(plan.writes()).get(target.key, {}).get(
            "attempts", target.attempts
        )
        attempts = base_attempts + 1
        reason = (
            f"launch failed (exit {returncode}): {message}"
            if message
            else f"launch failed (exit {returncode})"
        )
        if attempts < DEFAULT_MAX_ATTEMPTS:
            update_drive_queue_entry(
                target.repo,
                target.issue,
                state=STATE_WAITING,
                attempts=attempts,
                last_reason=reason,
            )
        else:
            update_drive_queue_entry(
                target.repo,
                target.issue,
                state=STATE_BLOCKED,
                attempts=attempts,
                last_reason=reason,
            )
            _escalate(
                target.repo,
                target.issue,
                reason=reason,
                gates=f"queue_state=blocked | attempts={attempts}",
                # #2377: route through the same existing-PR check as the
                # `plan.blocked`/`oscillating` escalations above — a launch
                # subprocess failing to even start says nothing about
                # whether a PR from an earlier attempt (or a manual
                # recovery) already landed the fix.
                command=_blocked_escalation_command(
                    target, target.key, reason, config_path=config_path,
                ),
                written=escalated_this_tick,
            )
            # #2235 Phase 0: a launch that never reached tmux is #2235's own
            # `stick-demo#1` row. It blocks OUTSIDE the plan (the subprocess
            # exits after `_apply_writes`), so `plan_events` cannot see it.
            from coord.block_log import enter_event  # noqa: PLC0415

            _record_block_log(
                [
                    enter_event(
                        target,
                        state=STATE_BLOCKED,
                        reason=reason,
                        attempts=attempts,
                        host=_local_host_id(),
                    )
                ]
            )
        raise click.ClickException(reason)
    finally:
        lock.release()
