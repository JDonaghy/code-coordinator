"""Unit tests for coord/drive_queue.py — the pure half of the drive queue (#1754).

The CLI-level suite (tests/test_cli_drive_queue.py) is the acceptance bar; this
file pins the decisions themselves, the same way tests/test_drive.py pins
``coord.drive.decide`` rather than ``Driver.run``. The two rules that get the
most attention here are the ones that caused real incidents:

* capacity counted from BOARD state, so a drive whose observer hit its
  ``EXIT_DEADLINE`` (#1660) still occupies a slot (2026-08-01);
* unsatisfiable vs merely-unsatisfied, so a pre-req that will never land
  escalates instead of deferring forever;
* the startup grace window (#1794), so a tick firing seconds after a launch
  cannot declare a still-starting drive dead (2026-08-03).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from coord.drive_queue import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_TICK_MAX_FIX_ROUNDS,
    DISPATCH_FAILURE_MIN_BACKOFF_SECONDS,
    DRIVE_STARTUP_GRACE_SECONDS,
    EMPTY_BRANCH_MAX_ATTEMPTS,
    HOLD_ARMED,
    HOLD_FIRED,
    HOLD_RELEASED,
    HOLD_SCOPE_ENTRY,
    HOLD_SCOPE_FLEET,
    PARK_STALE_SECONDS,
    STATE_BLOCKED,
    STATE_DONE,
    STATE_FAILED,
    STATE_MERGED_PARTIAL,
    STATE_PARKED,
    STATE_RUNNING,
    STATE_WAITING,
    QUEUE_ALERT_NO_REMEDY_COMMAND,
    UNREACHABLE_WAIT_CAUSE_DISPATCH_FAILURE,
    UNREACHABLE_WAIT_CAUSE_NEEDS_DECOMPOSITION,
    UNREACHABLE_WAIT_CAUSE_NEVER_DISPATCHED,
    UNREACHABLE_WAIT_CAUSE_OPEN_UNQUEUED_PREREQ,
    UNREACHABLE_WAIT_CAUSE_PREMISE_REFUSAL,
    UNREACHABLE_WAIT_CAUSE_UPSTREAM_GAP_PARK,
    UNREACHABLE_WAIT_MIN_DEFERRALS,
    BoardView,
    ExistingPrMatch,
    IssueFacts,
    MergedPrMatch,
    ProbeResult,
    QueueEntry,
    QueueError,
    add_preflight_notice,
    build_board_view,
    classify_unreachable_wait_cause,
    closed_or_merged_add_refusal,
    conventional_branch_patterns,
    describe_roll_pending_expiry,
    describe_roll_pending_hold,
    describe_unreachable_wait,
    detect_unreachable_waits,
    diagnose_blocked_after,
    is_benign_queue_alert_command,
    is_open_unqueued_prereq_reason,
    is_unreachable_wait,
    is_unreachable_wait_shape,
    compute_leg_counts,
    dispatch_type_for_labels,
    effective_max_fix_rounds,
    entries_from_rows,
    entry_key,
    existing_pr_add_resume_note,
    existing_pr_relaunch_remedy,
    find_cycle,
    is_empty_branch_death_reason,
    is_merge_gate_block_reason,
    INFRA_FAILED_LAUNCH_KEY,
    merge_gate_remedy_command,
    merge_plan_inspect_command,
    parse_after_spec,
    parse_key,
    plan_tick,
    remaining_fix_rounds,
    render_plan,
    rewrite_after_for_split,
    ROLL_PENDING_HOLD_ALERT_AFTER_SECONDS,
    running_entry_keys,
    sink_children,
    summarize_drive_queue,
    total_fix_round_budget,
    unmet_hard_after_for_stacking,
    unreachable_wait_alert,
    unreachable_wait_remedy_command,
    validate_enqueue,
)
from coord.drive_queue import RollPending
from coord.commands.drive_queue import _merged_pr_match as _REAL_MERGED_PR_MATCH
from coord.branch_model import StackPrereqFacts
from coord.entry_truth import (
    NEXT_ACTION_ESCALATE,
    NEXT_ACTION_MARK_DONE,
    NEXT_ACTION_UNKNOWN,
    EntryTruth,
)
from coord.models import (
    EPIC_DECOMPOSE_TYPE,
    MERGE_LANDED_MARKER,
    NEEDS_DECOMPOSITION_MARKER,
    PREMISE_REFUSAL_MARKER,
    TRANSIENT_DISPATCH_RETRY_EXHAUSTED_MARKER,
    UPSTREAM_GAP_PARK_MARKER,
)

REPO = "claude-coordinator"

# A fixed wall clock for the #1794 startup-window tests. `plan_tick` takes
# `now` as a parameter precisely so these need no monkeypatching and no real
# sleeping — the module still never reads the clock itself.
NOW = 1_800_000_000.0


def entry(issue: int, **kw) -> QueueEntry:
    base: dict = {"repo": REPO, "issue": issue, "position": issue}
    base.update(kw)
    return QueueEntry(**base)


class TestDispatchTypeForLabels:
    """#3132: `coord drive-queue add <repo> <epic>` must select
    `type="epic-decompose"` for an epic-labelled issue without the operator
    passing a flag — this is the pure decision `coord.drive.decide()`'s WORK
    stage consults (via `state.issue_labels`, already on hand off `/board`,
    no extra I/O) every tick, so the selection is never stale relative to
    the issue's current labels."""

    def test_epic_label_selects_epic_decompose(self) -> None:
        assert dispatch_type_for_labels(["epic"]) == EPIC_DECOMPOSE_TYPE

    def test_epic_label_among_others_still_selects_epic_decompose(self) -> None:
        assert dispatch_type_for_labels(["bug", "epic", "priority:high"]) == (
            EPIC_DECOMPOSE_TYPE
        )

    def test_ordinary_issue_selects_work(self) -> None:
        assert dispatch_type_for_labels(["bug"]) == "work"

    def test_no_labels_selects_work(self) -> None:
        assert dispatch_type_for_labels([]) == "work"

    def test_none_labels_selects_work(self) -> None:
        """Fail-soft: an issue this driver knows nothing about (labels not
        yet resolved) must never accidentally read as an epic."""
        assert dispatch_type_for_labels(None) == "work"


def board(
    *,
    merged: tuple[int, ...] = (),
    closed: tuple[int, ...] = (),
    open_: tuple[int, ...] = (),
    reopened: tuple[int, ...] = (),
    active: tuple[int, ...] = (),
    sessions: tuple[int, ...] = (),
    ci_pending: tuple[int, ...] = (),
    ci_pending_live: tuple[int, ...] = (),
    ci_absent: tuple[int, ...] = (),
    # #3502: issues whose merged work-like assignment carried a non-default
    # `ISSUE_RESOLUTION:` marker — `merge_resolution` maps the issue number
    # to the exact value ("partial"/"investigation"); `partial` is a
    # shorthand tuple for the common "partial" case.
    partial: tuple[int, ...] = (),
    merge_resolution: dict[int, str] | None = None,
    # #3931: issues whose `refused_premise` row was specifically the
    # "already implemented" shape — see `IssueFacts.already_done`.
    already_done: tuple[int, ...] = (),
) -> BoardView:
    facts: dict[str, IssueFacts] = {}
    merge_resolution = merge_resolution or {}
    for issue in {
        *merged, *closed, *open_, *reopened, *active,
        *ci_pending, *ci_pending_live, *ci_absent, *partial, *merge_resolution,
        *already_done,
    }:
        facts[entry_key(REPO, issue)] = IssueFacts(
            known=True,
            issue_state=(
                "closed" if issue in closed else ("open" if issue in open_ or issue in reopened else "")
            ),
            merged=issue in merged,
            already_done=issue in already_done,
            merge_resolution=(
                merge_resolution.get(issue)
                or ("partial" if issue in partial else "resolved")
            ),
            # #3384: GitHub's own witness that a human explicitly reopened
            # this issue — see `IssueFacts.reopened`.
            reopened=issue in reopened,
            active_work=issue in active,
            # #1891: the board's current read of this issue's merge gate —
            # nothing stronger than "CI checks have not reported yet".
            merge_ci_pending=issue in ci_pending or issue in ci_pending_live,
            # #2158: *ci_pending* is the un-refreshable reading (the raw
            # `merge_queue` row's frozen `error`, which only a live `coord
            # merge` rewrites); *ci_pending_live* is the self-refreshing one
            # (the `merge_plan` row's own reason, re-derived every board
            # build). Only the former ages out.
            merge_ci_pending_live=issue in ci_pending_live,
            merge_ci_pending_reason=(
                "CI running: test (3.12)"
                if issue in ci_pending or issue in ci_pending_live
                else ""
            ),
            # #3254: the board's current read of this issue's merge gate
            # names #1904's `checks_absent` — deliberately a SEPARATE fact
            # from `merge_ci_pending` above; see `IssueFacts.merge_ci_absent`.
            merge_ci_absent=issue in ci_absent,
            merge_ci_absent_reason=(
                "CI never ran: no checks reported for PR #99 though this "
                "repo declares CI — merging would run untested code"
                if issue in ci_absent
                else ""
            ),
        )
    return BoardView(
        issues=facts,
        live_sessions=frozenset(entry_key(REPO, i) for i in sessions),
    )


# ── IssueFacts.landed / #3384's reopened override ───────────────────────────


def test_landed_is_false_for_a_bare_merged_witness_on_a_reopened_issue():
    facts = IssueFacts(known=True, issue_state="open", merged=True, reopened=True)
    assert not facts.landed


def test_landed_is_true_for_a_merged_issue_that_simply_never_closed():
    # The quadraui case #611 exists for: `reopened` is never set for an
    # issue that has never been closed, so a bare `merged` witness still
    # counts.
    facts = IssueFacts(known=True, issue_state="open", merged=True, reopened=False)
    assert facts.landed


def test_landed_prefers_closed_over_a_stale_reopened_flag():
    # `closed` wins outright, even over a (stale, or defensively-set)
    # `reopened` reading — a merge that legitimately re-closes a reopened
    # issue is still done.
    facts = IssueFacts(
        known=True, issue_state="closed", merged=True, reopened=True,
    )
    assert facts.landed


def test_reopened_alone_with_no_merge_record_is_still_not_landed():
    facts = IssueFacts(known=True, issue_state="open", reopened=True)
    assert not facts.landed


# ── #3502: IssueFacts.merged_partial / _merge_landed_state ──────────────────


def test_merged_partial_true_for_a_merged_issue_with_a_non_resolved_marker():
    facts = IssueFacts(
        known=True, issue_state="open", merged=True, merge_resolution="partial",
    )
    assert facts.merged_partial
    assert facts.landed  # still landed — nothing left to dispatch


def test_merged_partial_false_for_the_default_resolved_marker():
    facts = IssueFacts(
        known=True, issue_state="open", merged=True, merge_resolution="resolved",
    )
    assert not facts.merged_partial


def test_merged_partial_false_when_the_issue_is_closed():
    # A closed issue is its own, stronger "done" signal — closing wins even
    # if an earlier merge carried a non-default marker.
    facts = IssueFacts(
        known=True, issue_state="closed", merged=True, merge_resolution="partial",
    )
    assert not facts.merged_partial
    assert facts.landed


def test_merged_partial_false_when_not_merged_at_all():
    facts = IssueFacts(known=True, issue_state="closed", merge_resolution="partial")
    assert not facts.merged_partial


def test_merge_landed_state_is_state_done_for_a_clean_merge():
    from coord.drive_queue import STATE_DONE, _merge_landed_state

    facts = IssueFacts(known=True, issue_state="open", merged=True)
    state, witness = _merge_landed_state(facts)
    assert state == STATE_DONE
    assert witness == "merged"


def test_merge_landed_state_is_state_merged_partial_for_a_partial_marker():
    from coord.drive_queue import _merge_landed_state

    facts = IssueFacts(
        known=True, issue_state="open", merged=True, merge_resolution="partial",
    )
    state, witness = _merge_landed_state(facts)
    assert state == STATE_MERGED_PARTIAL
    assert "partial" in witness


# ── #3863: `_merge_landed_state`'s `confirmed_merged` override ─────────────


def test_confirmed_merged_reads_partial_even_though_facts_merged_is_still_stale():
    """The race: a caller (the `own_reason` branch, the one call site whose
    live evidence actually IS a merge confirmation — see `_merge_landed_
    state`'s own docstring and the `live_prereq_terminal` branch's #3863
    review comment for why that OTHER caller does not use this override)
    already has LIVE evidence this landed, but the cached board's
    `facts.merged` has not caught up yet (`coord.reconcile.py`'s own,
    separate, later flip of `assignments.status` from `done` to `merged`)
    — `facts.merge_resolution` can still be a real "partial" reading even
    while `facts.merged` is `False`, because it is sourced the moment the
    work leg finishes, independent of that later flip. Without
    `confirmed_merged=True`, `facts.merged_partial` is unconditionally
    `False` here (it requires `facts.merged`), so this is the literal shape
    of the quadraui#1960/#1963/#1964 incident this issue reports."""
    from coord.drive_queue import _merge_landed_state

    facts = IssueFacts(
        known=True, issue_state="open", merged=False, merge_resolution="partial",
    )
    assert not facts.merged_partial  # the stale-cache reading, unconfirmed

    state, witness = _merge_landed_state(facts, confirmed_merged=True)
    assert state == STATE_MERGED_PARTIAL
    assert "partial" in witness


def test_confirmed_merged_still_reads_plain_done_for_a_resolved_marker():
    from coord.drive_queue import STATE_DONE, _merge_landed_state

    facts = IssueFacts(
        known=True, issue_state="open", merged=False, merge_resolution="resolved",
    )
    state, witness = _merge_landed_state(facts, confirmed_merged=True)
    assert state == STATE_DONE
    assert witness == "merged"


def test_confirmed_merged_never_overrides_a_human_close():
    """A human closing the issue is its own, stronger "done" signal
    (`IssueFacts.merged_partial`'s own docstring) — `confirmed_merged` must
    not resurrect a stale `merge_resolution` marker over that."""
    from coord.drive_queue import STATE_DONE, _merge_landed_state

    facts = IssueFacts(
        known=True, issue_state="closed", merged=False, merge_resolution="partial",
    )
    state, _witness = _merge_landed_state(facts, confirmed_merged=True)
    assert state == STATE_DONE


# ── keys and --after parsing ─────────────────────────────────────────────────


def test_entry_key_and_parse_key_round_trip():
    assert entry_key(REPO, 1650) == f"{REPO}#1650"
    assert parse_key(f"{REPO}#1650") == (REPO, 1650)


def test_parse_key_rejects_a_non_numeric_tail():
    assert parse_key("claude-coordinator#abc") is None
    assert parse_key("claude-coordinator") is None


def test_bare_numbers_resolve_against_the_entrys_own_repo():
    assert parse_after_spec("1650,1651", REPO) == [
        f"{REPO}#1650",
        f"{REPO}#1651",
    ]


def test_qualified_and_bare_after_entries_mix():
    assert parse_after_spec(("1650", "quadraui#302"), REPO) == [
        f"{REPO}#1650",
        "quadraui#302",
    ]


def test_duplicate_after_entries_collapse_in_declaration_order():
    assert parse_after_spec("1650,1651,1650", REPO) == [
        f"{REPO}#1650",
        f"{REPO}#1651",
    ]


def test_a_malformed_after_entry_raises_rather_than_being_dropped():
    # A silently dropped pre-req launches work early — the exact failure this
    # feature exists to prevent.
    with pytest.raises(QueueError, match="malformed"):
        parse_after_spec("not-an-issue", REPO)


# ── split-supersede dependent re-pointing (#3984) ────────────────────────────


def test_sink_children_excludes_a_node_something_else_depends_on():
    """#3984: split into `C1 -> C2` plus a parallel `C3` — C1 is excluded
    (C2 depends on it), C2 and C3 are each a chain's own tail."""
    from coord.milestone_order import WorkOrderNode

    nodes = (
        WorkOrderNode(issue_number=501, after=()),
        WorkOrderNode(issue_number=502, after=(501,)),
        WorkOrderNode(issue_number=503, after=()),
    )
    assert sink_children(nodes) == [502, 503]


def test_sink_children_of_a_single_linear_chain_is_just_the_tail():
    from coord.milestone_order import WorkOrderNode

    nodes = (
        WorkOrderNode(issue_number=501, after=()),
        WorkOrderNode(issue_number=502, after=(501,)),
        WorkOrderNode(issue_number=503, after=(502,)),
    )
    assert sink_children(nodes) == [503]


def test_rewrite_after_for_split_drops_original_and_appends_sinks():
    """D1's `after=O` becomes `after=C2,C3` — the acceptance shape."""
    assert rewrite_after_for_split(
        ["repo#99"], "repo#99", ["repo#502", "repo#503"]
    ) == ["repo#502", "repo#503"]


def test_rewrite_after_for_split_keeps_other_prereqs_before_the_sinks():
    """D2's `after=O,X` becomes `after=X,C2,C3` — the OTHER pre-req (`X`) is
    kept, the superseded original is dropped, and the sink children are
    appended after it, not spliced into O's old position."""
    assert rewrite_after_for_split(
        ["repo#99", "repo#300"], "repo#99", ["repo#502", "repo#503"]
    ) == ["repo#300", "repo#502", "repo#503"]


def test_rewrite_after_for_split_is_a_no_op_when_original_key_absent():
    assert rewrite_after_for_split(
        ["repo#300"], "repo#99", ["repo#502", "repo#503"]
    ) == ["repo#300"]


def test_rewrite_after_for_split_deduplicates_an_already_named_sink():
    assert rewrite_after_for_split(
        ["repo#99", "repo#502"], "repo#99", ["repo#502", "repo#503"]
    ) == ["repo#502", "repo#503"]


# ── cycle validation (the `add` gate) ────────────────────────────────────────


def test_find_cycle_reports_the_loop_members():
    cycle = find_cycle({"a": ["b"], "b": ["c"], "c": ["a"]})
    assert cycle is not None
    assert set(cycle) == {"a", "b", "c"}


def test_find_cycle_ignores_edges_pointing_outside_the_queue():
    assert find_cycle({"a": ["not-queued"]}) is None


def test_validate_enqueue_refuses_a_self_edge():
    with pytest.raises(QueueError, match="cannot depend on itself"):
        validate_enqueue([], REPO, 1650, [entry_key(REPO, 1650)])


def test_validate_enqueue_refuses_a_two_node_cycle():
    existing = [entry(1650, after=(entry_key(REPO, 1654),))]
    with pytest.raises(QueueError, match="dependency cycle"):
        validate_enqueue(existing, REPO, 1654, [entry_key(REPO, 1650)])


def test_validate_enqueue_allows_a_prereq_that_is_not_queued():
    # `--after` is often "run this after that other thing merges", and that
    # other thing may never be queued at all. Satisfiability is a tick
    # question, not a write-time one.
    validate_enqueue([], REPO, 1654, ["quadraui#302"])


def test_validate_enqueue_uses_the_new_edges_not_the_stored_ones():
    # enqueue upserts, so re-adding 1650 with no `--after` must be judged on
    # the edges being WRITTEN — which is what makes remove+add the documented
    # escape from a queue that has somehow acquired a cycle.
    existing = [
        entry(1650, after=(entry_key(REPO, 1654),)),
        entry(1654, after=(entry_key(REPO, 1650),)),
    ]
    validate_enqueue(existing, REPO, 1650, [])


# ── building the board view ──────────────────────────────────────────────────


def test_build_board_view_reads_merge_and_activity_from_work_like_rows():
    view = build_board_view(
        {
            "assignments": [
                {"repo_name": REPO, "issue_number": 1650, "type": "work", "status": "merged"},
                {"repo_name": REPO, "issue_number": 1654, "type": "work", "status": "running"},
                # A review row must not make 1660 look like live WORK.
                {"repo_name": REPO, "issue_number": 1660, "type": "review", "status": "running"},
            ],
            "issues": [
                {"repo_name": REPO, "number": 1654, "state": "open", "synced_at": 1_700_000_000.0},
                {"repo_name": REPO, "number": 1650, "state": "closed"},
            ],
        },
        [{"repo": REPO, "issue": 1654}],
    )
    assert view.facts(entry_key(REPO, 1650)).landed
    assert view.facts(entry_key(REPO, 1654)).active_work
    assert view.facts(entry_key(REPO, 1654)).open
    assert not view.facts(entry_key(REPO, 1660)).active_work
    assert view.live_sessions == frozenset({entry_key(REPO, 1654)})
    # #2858: `synced_at`, when the `/board` payload carries it, is threaded
    # onto `IssueFacts.issue_synced_at` -- a row that never carried it (1650
    # here) stays `None`, the safe "not stale" default.
    assert view.facts(entry_key(REPO, 1654)).issue_synced_at == 1_700_000_000.0
    assert view.facts(entry_key(REPO, 1650)).issue_synced_at is None


def test_build_board_view_reads_a_partial_issue_resolution_marker():
    # #3502: a merged work-like row's own `completion_summary` carries the
    # `ISSUE_RESOLUTION:` marker this reads off, with no extra `gh` call.
    view = build_board_view(
        {
            "assignments": [
                {
                    "repo_name": REPO, "issue_number": 1864, "type": "work",
                    "status": "merged",
                    "completion_summary": (
                        "Fixed the symptom.\n\nISSUE_RESOLUTION: partial — "
                        "root cause elsewhere."
                    ),
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 1864))
    assert facts.merged
    assert facts.merge_resolution == "partial"
    assert facts.merged_partial


def test_build_board_view_defaults_merge_resolution_to_resolved():
    # No `completion_summary` at all (every pre-#3502 row) must not flag
    # as partial.
    view = build_board_view(
        {
            "assignments": [
                {"repo_name": REPO, "issue_number": 1650, "type": "work", "status": "merged"},
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 1650))
    assert facts.merge_resolution == "resolved"
    assert not facts.merged_partial


def test_build_board_view_reads_already_done_off_a_refused_premise_row():
    # #3931: a `refused_premise` row's own `completion_summary` carries an
    # explicit `WORK_OUTCOME: already-done` marker — the ONLY way this flag
    # is ever set True (the #3923 prose heuristic alone classifies the same
    # finding as `"premise"`, never `"already_done"` — see the negative
    # case below). Read with no extra `gh` call, same precedent as
    # `merge_resolution` above.
    view = build_board_view(
        {
            "assignments": [
                {
                    "repo_name": REPO, "issue_number": 2256, "type": "work",
                    "status": "refused_premise",
                    "completion_summary": (
                        "RowAlign and FormSpacing::padding are already "
                        "fully implemented and merged into `develop`.\n"
                        "WORK_OUTCOME: already-done — see grep output above"
                    ),
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 2256))
    assert facts.already_done


def test_build_board_view_does_not_flag_already_done_prose_without_a_marker():
    """The #3923 prose heuristic alone (no `WORK_OUTCOME:` marker) matches
    this text as an "already implemented" `refused_premise`
    (`classify_zero_commit_refusal` → `"premise"`), but
    `classify_zero_commit_outcome` only ever returns `"already_done"` from
    an EXPLICIT marker — so this flag stays `False` even though the prose
    reads exactly like the positive-marker test above. Closes the gap the
    #3931 review flagged: a comment overclaiming prose coverage here would
    be masking that every pre-#3931-marker already-done park still fails to
    release its dependents."""
    view = build_board_view(
        {
            "assignments": [
                {
                    "repo_name": REPO, "issue_number": 2258, "type": "work",
                    "status": "refused_premise",
                    "completion_summary": (
                        "RowAlign and FormSpacing::padding are already "
                        "fully implemented and merged into `develop`."
                    ),
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 2258))
    assert not facts.already_done


def test_build_board_view_does_not_flag_a_generic_premise_refusal_as_already_done():
    view = build_board_view(
        {
            "assignments": [
                {
                    "repo_name": REPO, "issue_number": 812, "type": "work",
                    "status": "refused_premise",
                    "completion_summary": (
                        "Investigated the stated dependency: it is only "
                        "about 8% met, so the premise is false — there is "
                        "nothing correct to build yet."
                    ),
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 812))
    assert not facts.already_done


def test_build_board_view_already_done_defaults_false_with_no_summary():
    view = build_board_view(
        {
            "assignments": [
                {
                    "repo_name": REPO, "issue_number": 2257, "type": "work",
                    "status": "refused_premise",
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 2257))
    assert not facts.already_done


def test_build_board_view_ignores_issue_resolution_marker_for_mock_author():
    # #3502 review (non-blocking concern): `mock-author`/`test-author`/
    # `epic-decompose` rows are WORK_LIKE but never in CLOSES_ISSUE_TYPES —
    # their `issue_number` is the milestone's tracking issue, never closed
    # on merge (#1077). Even if such a leg's final message happens to carry
    # an `ISSUE_RESOLUTION:` marker (the worker instructions don't exclude
    # those types), echoing it here would read `merged-partial` for a row
    # `merge_queue.py`'s actual close/comment decision never treats as
    # partial — a meaningless, confusing display state.
    view = build_board_view(
        {
            "assignments": [
                {
                    "repo_name": REPO, "issue_number": 1864, "type": "mock-author",
                    "status": "merged",
                    "completion_summary": "ISSUE_RESOLUTION: partial — n/a",
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 1864))
    assert facts.merged
    assert facts.merge_resolution == "resolved"
    assert not facts.merged_partial


def test_build_board_view_reads_a_partial_marker_off_a_done_not_yet_merged_row():
    # #3863: `completion_summary` is captured the moment a work assignment
    # leaves `running` — well before the SEPARATE, later flip from `done`
    # to `merged` (`coord.reconcile.py`'s own sweep). A row whose status
    # snapshot still reads `done` must already surface its marker, not
    # wait for the `merged` flip to catch up — that lag is exactly the
    # quadraui#1960/#1963/#1964 incident this issue reports.
    view = build_board_view(
        {
            "assignments": [
                {
                    "repo_name": REPO, "issue_number": 1960, "type": "work",
                    "status": "done",
                    "completion_summary": (
                        "Fixed the symptom.\n\nISSUE_RESOLUTION: partial — "
                        "root cause elsewhere."
                    ),
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 1960))
    assert not facts.merged  # status hasn't flipped yet
    assert facts.merge_resolution == "partial"


def test_build_board_view_done_row_with_no_summary_leaves_resolution_at_default():
    view = build_board_view(
        {
            "assignments": [
                {"repo_name": REPO, "issue_number": 1650, "type": "work", "status": "done"},
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 1650))
    assert facts.merge_resolution == "resolved"


def test_build_board_view_merged_row_wins_over_a_later_done_row_in_the_payload():
    # #3863 (review): `/board`'s `assignments` list has no `ORDER BY` and a
    # landed issue can carry MANY work-like rows for the same key — the one
    # `merged` row plus every other leg, which stays `status='done'` forever
    # (`coord.state.mark_assignment_merged` flips only the merged row). If
    # this `done` row for a SUPERSEDED/abandoned leg happens to be visited
    # AFTER the authoritative `merged` row, it must not overwrite that
    # row's real `partial` reading with its own default `resolved`.
    view = build_board_view(
        {
            "assignments": [
                {
                    "repo_name": REPO, "issue_number": 1960, "type": "work",
                    "status": "merged",
                    "completion_summary": (
                        "Fixed the symptom.\n\nISSUE_RESOLUTION: partial — "
                        "root cause elsewhere."
                    ),
                },
                {
                    "repo_name": REPO, "issue_number": 1960, "type": "work",
                    "status": "done",
                    "completion_summary": "All good.\n\nISSUE_RESOLUTION: resolved",
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 1960))
    assert facts.merged
    assert facts.merge_resolution == "partial"
    assert facts.merged_partial


def test_build_board_view_merged_row_wins_over_an_earlier_done_row_in_the_payload():
    # Mirror of the above: a stale `done` leg carrying a non-default marker
    # (from an earlier, abandoned/superseded attempt) visited BEFORE the
    # real merged row must not survive that row's own `resolved` reading.
    view = build_board_view(
        {
            "assignments": [
                {
                    "repo_name": REPO, "issue_number": 1960, "type": "work",
                    "status": "done",
                    "completion_summary": (
                        "Abandoned attempt.\n\nISSUE_RESOLUTION: partial — "
                        "superseded."
                    ),
                },
                {
                    "repo_name": REPO, "issue_number": 1960, "type": "work",
                    "status": "merged",
                    "completion_summary": "All good.\n\nISSUE_RESOLUTION: resolved",
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 1960))
    assert facts.merged
    assert facts.merge_resolution == "resolved"
    assert not facts.merged_partial


def test_build_board_view_reads_merge_ci_pending_from_the_live_plan_reason():
    """#1891: the live `merge_plan` section (board-render time) is the
    primary source — mirrors `drive_state._merge_entry`'s own resolution."""
    view = build_board_view(
        {
            "merge_plan": [
                {
                    "repo_name": REPO, "issue_number": 1650,
                    "reason": "CI running: build, lint",
                },
                {
                    "repo_name": REPO, "issue_number": 1654,
                    "reason": "CI failed: build (failure)",
                },
            ],
            "merge_queue": [
                {"repo_name": REPO, "issue_number": 1650, "error": None},
                {"repo_name": REPO, "issue_number": 1654, "error": None},
            ],
        },
        [],
    )
    assert view.facts(entry_key(REPO, 1650)).merge_ci_pending
    assert not view.facts(entry_key(REPO, 1654)).merge_ci_pending


def test_build_board_view_falls_back_to_the_raw_queue_rows_persisted_error():
    """#1891: when the live plan's re-evaluation comes back with no reason
    (e.g. a `_gate_refresher` snapshot that lagged or gapped a real `coord
    merge` attempt's fresher read — see `CI_PENDING_PREFIX`'s docstring),
    `merge_ci_pending` still sees the checks-pending signal through the raw
    `merge_queue` row's own persisted `error` — exactly the fallback
    `drive_state._merge_entry` uses for `merge_reason`."""
    view = build_board_view(
        {
            "merge_plan": [
                {"repo_name": REPO, "issue_number": 1650, "reason": None},
            ],
            "merge_queue": [
                {
                    "repo_name": REPO, "issue_number": 1650,
                    "error": "CI running: build",
                },
            ],
        },
        [],
    )
    assert view.facts(entry_key(REPO, 1650)).merge_ci_pending


def test_build_board_view_ci_pending_is_false_with_no_merge_sections_at_all():
    """A board payload predating #1891 (or a standalone fetch with neither
    section populated) degrades to `merge_ci_pending=False` everywhere,
    never raises."""
    view = build_board_view({"assignments": [], "issues": []}, [])
    assert not view.facts(entry_key(REPO, 1650)).merge_ci_pending


# ── #3254: `checks_absent` — terminal, NOT self-refreshing ─────────────────


def test_build_board_view_reads_merge_ci_absent_from_the_live_plan_reason():
    """#3254: `_entry_gate_status` (board-render time) computes #1904's
    `checks_absent` classification directly — no extra `gh` call needed,
    unlike #1892's infra classification — so the live `merge_plan` reason
    already carries it whenever it applies."""
    view = build_board_view(
        {
            "merge_plan": [
                {
                    "repo_name": REPO, "issue_number": 3254,
                    "reason": (
                        "CI never ran: no checks reported for PR #99 though "
                        "this repo declares CI — merging would run untested "
                        "code"
                    ),
                },
                {
                    "repo_name": REPO, "issue_number": 3255,
                    "reason": "CI running: build, lint",
                },
            ],
            "merge_queue": [
                {"repo_name": REPO, "issue_number": 3254, "error": None},
                {"repo_name": REPO, "issue_number": 3255, "error": None},
            ],
        },
        [],
    )
    absent = view.facts(entry_key(REPO, 3254))
    assert absent.merge_ci_absent
    assert absent.merge_ci_absent_reason.startswith("CI never ran:")
    # `merge_ci_pending` must NOT also read True for this entry — the two
    # facts are mutually exclusive and get OPPOSITE treatment downstream.
    assert not absent.merge_ci_pending

    pending = view.facts(entry_key(REPO, 3255))
    assert pending.merge_ci_pending
    assert not pending.merge_ci_absent


def test_build_board_view_ci_absent_is_false_with_no_merge_sections_at_all():
    view = build_board_view({"assignments": [], "issues": []}, [])
    assert not view.facts(entry_key(REPO, 1650)).merge_ci_absent


def test_build_board_view_does_not_flag_a_genuine_checks_failed_entry_as_absent():
    """Regression: a plain 'checks failed' reason must not be misread as
    `checks_absent` — the two are distinct #1904/#1892 classifications."""
    view = build_board_view(
        {
            "merge_plan": [
                {
                    "repo_name": REPO, "issue_number": 3256,
                    "reason": "checks failed: build (failure)",
                },
            ],
            "merge_queue": [
                {"repo_name": REPO, "issue_number": 3256, "error": None},
            ],
        },
        [],
    )
    assert not view.facts(entry_key(REPO, 3256)).merge_ci_absent


# ── #1892: the sibling trigger — a verdictless CI failure ──────────────────

def test_build_board_view_reads_merge_ci_pending_from_a_ci_infra_raw_row():
    """#1892: `_entry_gate_status` (board-render time) never computes the
    CI_INFRA_PREFIX classification — it needs an extra `gh api .../jobs`
    call the board *read* path must never make (`coord.gate_snapshot`'s
    Invariant 1). Only a LIVE `coord merge` attempt computes it and persists
    it onto the raw `merge_queue` row's `error`; the live `merge_plan`
    reason for the SAME entry still reads the generic "checks failed: ..."
    wording. `build_board_view` must prefer the raw row's more specific
    reading — mirroring `drive_state._merge_entry`'s identical recovery —
    or a verdictless failure would never park at all."""
    view = build_board_view(
        {
            "merge_plan": [
                {
                    "repo_name": REPO, "issue_number": 1892,
                    "reason": "checks failed: e2e (cancelled)",
                },
            ],
            "merge_queue": [
                {
                    "repo_name": REPO, "issue_number": 1892,
                    "error": (
                        "CI infra: e2e (cancelled) — no verdict about the "
                        "code (never assigned a runner, or died before "
                        "checkout)"
                    ),
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 1892))
    assert facts.merge_ci_pending
    assert facts.merge_ci_pending_reason.startswith("CI infra:")


def test_build_board_view_does_not_park_a_genuine_checks_failed_entry():
    """Regression: a plain 'checks failed' reason on BOTH the plan and the
    raw row — no #1892 classification anywhere — must not park."""
    view = build_board_view(
        {
            "merge_plan": [
                {
                    "repo_name": REPO, "issue_number": 1893,
                    "reason": "checks failed: build (failure)",
                },
            ],
            "merge_queue": [
                {
                    "repo_name": REPO, "issue_number": 1893,
                    "error": "checks failed: build (failure)",
                },
            ],
        },
        [],
    )
    assert not view.facts(entry_key(REPO, 1893)).merge_ci_pending


def test_build_board_view_live_ci_infra_plan_reason_also_parks():
    """If a future refactor DOES let the plan itself carry the #1892
    wording, `build_board_view` must still recognise it directly — the raw-
    row cross-check is a fallback, not the only path."""
    view = build_board_view(
        {
            "merge_plan": [
                {
                    "repo_name": REPO, "issue_number": 1894,
                    "reason": "CI infra: e2e (cancelled)",
                },
            ],
            "merge_queue": [
                {"repo_name": REPO, "issue_number": 1894, "error": None},
            ],
        },
        [],
    )
    assert view.facts(entry_key(REPO, 1894)).merge_ci_pending


# ── #2252: the OTHER sibling trigger — a genuinely-verdicted failure mid its
# one #2252 re-check ────────────────────────────────────────────────────────

def test_build_board_view_reads_merge_ci_pending_from_a_ci_flaky_raw_row():
    """#2252: same recovery as the #1892 test above — `_entry_gate_status`
    has no notion of the raw row's `ci_flaky_reruns`/`ci_flaky_pending`
    state (only a LIVE `coord merge` attempt tracks it), so the live
    `merge_plan` reason for the SAME entry still reads the generic "checks
    failed: ..." wording while the raw row carries the more specific
    CI_FLAKY_PREFIX one. `build_board_view` must prefer the raw reading or
    a pending flake re-check would never park — it would sit as a plain
    `checks_failed` block and burn a drive-queue launch attempt on the
    exact transient #2252 exists to catch."""
    view = build_board_view(
        {
            "merge_plan": [
                {
                    "repo_name": REPO, "issue_number": 2252,
                    "reason": "checks failed: build (failure)",
                },
            ],
            "merge_queue": [
                {
                    "repo_name": REPO, "issue_number": 2252,
                    "error": (
                        "CI re-checking: build (failure) — re-running once "
                        "before treating as broken (1/1, #2252)"
                    ),
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 2252))
    assert facts.merge_ci_pending
    assert facts.merge_ci_pending_reason.startswith("CI re-checking:")


def test_build_board_view_live_ci_flaky_plan_reason_also_parks():
    """If a future refactor DOES let the plan itself carry the #2252
    wording, `build_board_view` must still recognise it directly — the raw-
    row cross-check is a fallback, not the only path."""
    view = build_board_view(
        {
            "merge_plan": [
                {
                    "repo_name": REPO, "issue_number": 2253,
                    "reason": "CI re-checking: build (failure)",
                },
            ],
            "merge_queue": [
                {"repo_name": REPO, "issue_number": 2253, "error": None},
            ],
        },
        [],
    )
    assert view.facts(entry_key(REPO, 2253)).merge_ci_pending


# ── #2347: a THIRD sibling trigger — the check-list FETCH itself failed
# (GitHub unreachable), not a real CI verdict of any shape. Unlike #1892/
# #2252 above, this needs NO raw-row recovery test — `_entry_gate_status`
# computes the classification directly (no extra I/O needed, see
# `coord.merge_queue._ci_unreadable_reason`'s docstring), so the LIVE
# `merge_plan` reason already carries it whenever it applies.

def test_build_board_view_reads_merge_ci_pending_from_a_ci_unreadable_plan_reason():
    """#2347: unlike #1892/#2252, the live `merge_plan` reason ALONE is
    enough — no raw `merge_queue` row recovery needed."""
    view = build_board_view(
        {
            "merge_plan": [
                {
                    "repo_name": REPO, "issue_number": 2347,
                    "reason": (
                        "CI unreadable: coord: could not read CI status for "
                        "acme/api#99 (HTTP 503) (unknown) — GitHub could not "
                        "be reached to read CI status; this is not a CI result"
                    ),
                },
            ],
            "merge_queue": [
                {"repo_name": REPO, "issue_number": 2347, "error": None},
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 2347))
    assert facts.merge_ci_pending
    assert facts.merge_ci_pending_reason.startswith("CI unreadable:")


# ── #2158: the frozen `error` string vs the live CI rollup ─────────────────
#
# The raw `merge_queue` row's `error` is written by a live `coord merge`
# attempt and by NOTHING else. For a `parked` entry — which by construction
# runs no merge — it is frozen at the attempt that parked it, so believing it
# over the board's own fresh reading makes the predicate that RELEASES the
# park refreshable only by the action the park WITHHOLDS.
#
# claude-coordinator#2138 (2026-08-12): CI run 31570947900 completed green at
# 06:48:51; the park was written at 06:49:32 quoting "CI running: …"; the
# entry then did not move for 7h25m, over a fully satisfied gate, until an
# unrelated merge happened to rewrite the board.


def _plan_row(issue: int, *, reason=None, ci_summary=None) -> dict:
    """One `/board` `merge_plan` row, shaped as `serve_app` ships it
    (`dataclasses.asdict` of a `PlannedMerge`, so `ci_summary` is a nested
    dict of `coord.ci_store.CiCheckSummary`)."""
    return {
        "repo_name": REPO,
        "issue_number": issue,
        "reason": reason,
        "ci_summary": ci_summary,
    }


def _rollup(passed: int = 0, failed: int = 0, running: int = 0) -> dict:
    return {
        "passed": passed,
        "failed": failed,
        "running": running,
        "failed_names": [],
        "first_failed_url": None,
    }


def test_build_board_view_drops_a_stale_ci_error_the_live_rollup_contradicts():
    """THE #2158 regression, at the fact level.

    The plan re-derived this entry clean (no reason of its own) AND its
    `ci_summary` — `summarize_counts` over the very checks that re-derivation
    consulted — says all 8 checks finished green. The raw row's "CI running:"
    is therefore a frozen write-path string that CI has already outrun, and
    must not hold the park.
    """
    view = build_board_view(
        {
            "merge_plan": [_plan_row(2138, reason=None, ci_summary=_rollup(passed=8))],
            "merge_queue": [
                {
                    "repo_name": REPO, "issue_number": 2138,
                    "error": (
                        "CI running: no-gh-on-path, test (3.13), test (3.12)"
                    ),
                },
            ],
        },
        [],
    )
    assert not view.facts(entry_key(REPO, 2138)).merge_ci_pending


def test_build_board_view_keeps_the_park_while_the_rollup_shows_checks_in_flight():
    """The other half: checks genuinely still running is NOT evidence against
    the persisted reading — it agrees with it. Stays parked, no hot loop."""
    view = build_board_view(
        {
            "merge_plan": [
                _plan_row(2138, reason=None, ci_summary=_rollup(passed=5, running=3)),
            ],
            "merge_queue": [
                {"repo_name": REPO, "issue_number": 2138, "error": "CI running: test"},
            ],
        },
        [],
    )
    assert view.facts(entry_key(REPO, 2138)).merge_ci_pending


def test_build_board_view_keeps_the_park_when_the_plan_carries_no_rollup():
    """Fail closed, and leave #1891 exactly as it was: absence of a rollup
    (no PR yet, no `ci_store`, a gate snapshot that has not fetched this PR)
    is not evidence of anything. Only a POSITIVE all-green reading overrides
    the persisted string."""
    view = build_board_view(
        {
            "merge_plan": [_plan_row(2138, reason=None, ci_summary=None)],
            "merge_queue": [
                {"repo_name": REPO, "issue_number": 2138, "error": "CI running: test"},
            ],
        },
        [],
    )
    assert view.facts(entry_key(REPO, 2138)).merge_ci_pending


def test_build_board_view_keeps_a_ci_infra_park_while_the_rollup_shows_red():
    """#1892's classification lives ONLY on the raw row — the plan can never
    re-derive it. So a rollup that still shows a failed check is not evidence
    the verdictless failure has cleared, and the #2158 override must not fire
    on it. (An all-green rollup would; see the next test.)"""
    view = build_board_view(
        {
            "merge_plan": [
                _plan_row(1892, reason=None, ci_summary=_rollup(passed=7, failed=1)),
            ],
            "merge_queue": [
                {
                    "repo_name": REPO, "issue_number": 1892,
                    "error": "CI infra: e2e (cancelled) — no verdict about the code",
                },
            ],
        },
        [],
    )
    assert view.facts(entry_key(REPO, 1892)).merge_ci_pending


def test_build_board_view_releases_a_ci_infra_park_once_the_rerun_lands_green():
    """The #1892 auto-rerun landing is exactly what un-parks that entry — and
    an all-green rollup is how the read path can see it happen, without a
    live `coord merge` to rewrite the raw row."""
    view = build_board_view(
        {
            "merge_plan": [_plan_row(1892, reason=None, ci_summary=_rollup(passed=8))],
            "merge_queue": [
                {
                    "repo_name": REPO, "issue_number": 1892,
                    "error": "CI infra: e2e (cancelled) — no verdict about the code",
                },
            ],
        },
        [],
    )
    assert not view.facts(entry_key(REPO, 1892)).merge_ci_pending


def test_build_board_view_flags_a_ci_infra_override_as_unrefreshable():
    """The realistic #1892-override pairing (review finding on #2158's first
    diff): `_entry_gate_status` re-derives a LIVE, non-infra "CI failed: ..."
    reason on the SAME `checks` read that produced a red `ci_summary` — a
    generic verdict is exactly what a still-failing CI-infra check looks like
    from the plan's side, since the plan can never compute the infra
    classification itself (#1892). The raw row still carries the frozen "CI
    infra:" string from the live merge attempt that parked this entry, so the
    #1892 override fires and `reason` ends up being that raw string — NOT the
    live plan one.

    `merge_ci_pending_live` must follow `reason`'s actual provenance, not
    `bool(plan_reason)`: a non-empty plan reason lost the override fight here,
    so this reading is exactly as unrefreshable as if the plan had been
    silent, and `plan_tick`'s `PARK_STALE_SECONDS` ceiling must still apply to
    it. Before the fix this asserted `merge_ci_pending_live=True` — the same
    "held with no ceiling" bug #2158 was written to close, just reached via a
    plan row that isn't empty."""
    view = build_board_view(
        {
            "merge_plan": [
                _plan_row(
                    1892,
                    reason="CI failed: test (3.12)",
                    ci_summary=_rollup(passed=7, failed=1),
                ),
            ],
            "merge_queue": [
                {
                    "repo_name": REPO, "issue_number": 1892,
                    "error": "CI infra: e2e (cancelled) — no verdict about the code",
                },
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 1892))
    assert facts.merge_ci_pending
    assert facts.merge_ci_pending_reason == (
        "CI infra: e2e (cancelled) — no verdict about the code"
    )
    assert not facts.merge_ci_pending_live


def test_build_board_view_never_lets_a_rollup_overrule_a_live_plan_objection():
    """A non-empty plan reason is the live gate still objecting. It wins
    outright — the override only ever applies where the plan is silent."""
    view = build_board_view(
        {
            "merge_plan": [
                _plan_row(
                    2138,
                    reason="CI running: test (3.12)",
                    # Contradictory on purpose: a rollup that lagged the gate.
                    ci_summary=_rollup(passed=8),
                ),
            ],
            "merge_queue": [{"repo_name": REPO, "issue_number": 2138, "error": None}],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 2138))
    assert facts.merge_ci_pending
    assert facts.merge_ci_pending_live


def test_build_board_view_marks_a_raw_only_ci_reading_as_unrefreshable():
    """Provenance (#2158): a reading with no live plan reason behind it is
    flagged `merge_ci_pending_live=False`, which is what lets `plan_tick` age
    it out instead of trusting it forever."""
    view = build_board_view(
        {
            "merge_plan": [],
            "merge_queue": [
                {"repo_name": REPO, "issue_number": 2138, "error": "CI running: test"},
            ],
        },
        [],
    )
    facts = view.facts(entry_key(REPO, 2138))
    assert facts.merge_ci_pending
    assert not facts.merge_ci_pending_live


def test_build_board_view_survives_a_malformed_ci_rollup():
    """A rollup that is not a readable mapping of ints is not evidence — the
    park stands, and nothing raises."""
    for summary in ("green", 3, {"passed": "eight", "failed": 0, "running": 0}, []):
        view = build_board_view(
            {
                "merge_plan": [_plan_row(2138, reason=None, ci_summary=summary)],
                "merge_queue": [
                    {
                        "repo_name": REPO, "issue_number": 2138,
                        "error": "CI running: test",
                    },
                ],
            },
            [],
        )
        assert view.facts(entry_key(REPO, 2138)).merge_ci_pending, summary


def test_unknown_issues_report_nothing_rather_than_raising():
    view = build_board_view({}, [])
    facts = view.facts("nope#1")
    assert not facts.known and not facts.landed and not facts.active_work


def test_entries_from_rows_types_after_json_in_either_encoding():
    typed = entries_from_rows(
        [
            {"repo_name": REPO, "issue_number": 2, "position": 1, "after_json": '["a#1"]'},
            {"repo_name": REPO, "issue_number": 1, "position": 0, "after_json": ["b#2"]},
            {"repo_name": REPO, "issue_number": 3, "position": 2, "after_json": "{oops"},
        ]
    )
    assert [e.issue for e in typed] == [1, 2, 3]
    assert typed[0].after == ("b#2",)
    assert typed[1].after == ("a#1",)
    assert typed[2].after == ()


# ── #4496 stacked_on storage plumbing (no behaviour change yet) ────────────


def test_from_row_defaults_stacked_on_to_unset_for_a_row_predating_the_column():
    """A row written before #4496's migration (no ``stacked_on`` key at
    all) reads identically to an explicit ``""`` — "not stacked", today's
    behaviour for every row since nothing resolves a real value yet."""
    e = QueueEntry.from_row({"repo_name": REPO, "issue_number": 1})
    assert e.stacked_on == ""


def test_from_row_parses_a_real_stacked_on_value():
    e = QueueEntry.from_row(
        {"repo_name": REPO, "issue_number": 1, "stacked_on": "acme#99@abc123"}
    )
    assert e.stacked_on == "acme#99@abc123"


def test_stacked_on_round_trips_through_enqueue_and_update(coord_db):
    """The storage plumbing end to end: `enqueue_drive_queue` writes the
    column's default, `update_drive_queue_entry` can set a real value, and
    `QueueEntry.from_row` reads it back — the place the dispatch-side
    follow-up tranche writes to and `coord drive-queue list`/`coord gates`
    read from."""
    from coord.state import enqueue_drive_queue, list_drive_queue, update_drive_queue_entry

    enqueue_drive_queue(REPO, 55)
    [row] = [r for r in list_drive_queue() if r["issue_number"] == 55]
    assert row["stacked_on"] == ""

    assert update_drive_queue_entry(REPO, 55, stacked_on="acme#54@deadbeef")
    [row] = [r for r in list_drive_queue() if r["issue_number"] == 55]
    assert row["stacked_on"] == "acme#54@deadbeef"
    assert entries_from_rows([row])[0].stacked_on == "acme#54@deadbeef"


# ── write_queue_after / record_predicted_after_drop ─────────────────────────


def test_write_queue_after_replaces_edges_without_touching_the_gate(coord_db):
    """A fired deploy gate and an already-consumed fix-round baseline must
    survive a write that only means to drop a stale `after=` edge — unlike
    `enqueue_drive_queue`'s own full-row upsert, which would re-arm the gate
    and restamp the baseline on every call."""
    from coord.drive_queue import HOLD_FIRED, entries_from_rows, write_queue_after
    from coord.state import enqueue_drive_queue, list_drive_queue, update_drive_queue_entry

    enqueue_drive_queue(
        REPO, 42, after=["acme#1", "acme#2"], hold_after=True,
    )
    update_drive_queue_entry(REPO, 42, hold_state=HOLD_FIRED, hold_probes=3)

    [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 42]
    write_queue_after(entry, ["acme#2"])

    [row] = [r for r in list_drive_queue() if r["issue_number"] == 42]
    assert row["after_json"] == ["acme#2"]
    assert row["hold_state"] == HOLD_FIRED
    assert row["hold_probes"] == 3


def test_record_predicted_after_drop_writes_last_reason_and_audit_row(coord_db):
    from coord.audit import query_audit_log
    from coord.drive_queue import QueueEntry, record_predicted_after_drop
    from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED_DROPPED
    from coord.state import enqueue_drive_queue, list_drive_queue

    enqueue_drive_queue(REPO, 43, after=["acme#1"])
    entry = QueueEntry(repo=REPO, issue=43, after=("acme#1",))

    record_predicted_after_drop(entry, [("acme#1", "blocked")])

    [row] = [r for r in list_drive_queue() if r["issue_number"] == 43]
    assert row["last_reason"] == "edge dropped: acme#1 (predicted, target blocked)"
    logged = query_audit_log(
        event_type=EVENT_PREDICTED_DROPPED, category=AUDIT_CATEGORY,
        repo=REPO, issue=43,
    )
    assert len(logged["entries"]) == 1


def test_record_predicted_after_drop_is_a_noop_with_nothing_to_record(coord_db):
    from coord.audit import query_audit_log
    from coord.drive_queue import QueueEntry, record_predicted_after_drop
    from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED_DROPPED
    from coord.state import enqueue_drive_queue, list_drive_queue

    enqueue_drive_queue(REPO, 44, after=["acme#1"])
    entry = QueueEntry(repo=REPO, issue=44, after=("acme#1",))

    record_predicted_after_drop(entry, [])

    [row] = [r for r in list_drive_queue() if r["issue_number"] == 44]
    assert row["last_reason"] == ""
    logged = query_audit_log(
        event_type=EVENT_PREDICTED_DROPPED, category=AUDIT_CATEGORY,
        repo=REPO, issue=44,
    )
    assert logged["entries"] == []


# ── record_order_only_after_drop (#4263) ────────────────────────────────────


def test_record_order_only_after_drop_writes_last_reason_and_audit_row(coord_db):
    from coord.audit import query_audit_log
    from coord.drive_queue import QueueEntry, record_order_only_after_drop
    from coord.overlap_predict import AUDIT_CATEGORY, EVENT_ORDER_ONLY_DROPPED
    from coord.state import enqueue_drive_queue, list_drive_queue

    enqueue_drive_queue(REPO, 45, after=["acme#1"])
    entry = QueueEntry(repo=REPO, issue=45, after=("acme#1",))

    record_order_only_after_drop(entry, [("acme#1", "blocked")])

    [row] = [r for r in list_drive_queue() if r["issue_number"] == 45]
    assert row["last_reason"] == "edge dropped: acme#1 (order-only, target blocked)"
    logged = query_audit_log(
        event_type=EVENT_ORDER_ONLY_DROPPED, category=AUDIT_CATEGORY,
        repo=REPO, issue=45,
    )
    assert len(logged["entries"]) == 1


def test_record_order_only_after_drop_is_a_noop_with_nothing_to_record(coord_db):
    from coord.audit import query_audit_log
    from coord.drive_queue import QueueEntry, record_order_only_after_drop
    from coord.overlap_predict import AUDIT_CATEGORY, EVENT_ORDER_ONLY_DROPPED
    from coord.state import enqueue_drive_queue, list_drive_queue

    enqueue_drive_queue(REPO, 46, after=["acme#1"])
    entry = QueueEntry(repo=REPO, issue=46, after=("acme#1",))

    record_order_only_after_drop(entry, [])

    [row] = [r for r in list_drive_queue() if r["issue_number"] == 46]
    assert row["last_reason"] == ""
    logged = query_audit_log(
        event_type=EVENT_ORDER_ONLY_DROPPED, category=AUDIT_CATEGORY,
        repo=REPO, issue=46,
    )
    assert logged["entries"] == []


# ── record_predicted_after_split_rewrite (#4263) ────────────────────────────


def test_split_rewrite_carries_predicted_provenance_to_the_sink_key(coord_db):
    from coord.audit import record_audit
    from coord.drive_queue import entry_key, record_predicted_after_split_rewrite
    from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED, predicted_after_targets

    original_key = entry_key(REPO, 3089)
    sink_key = entry_key(REPO, 3202)
    record_audit(
        tier="business",
        category=AUDIT_CATEGORY,
        event_type=EVENT_PREDICTED,
        actor="drive-queue",
        summary="predicted file overlap (#2247)",
        repo=REPO,
        issue=3090,
        details={"applied_after": [original_key], "after": [original_key]},
    )

    record_predicted_after_split_rewrite(REPO, 3090, original_key, [sink_key])

    assert sink_key in predicted_after_targets(REPO, 3090)


def test_split_rewrite_carries_order_only_provenance_to_the_sink_key(coord_db):
    """A dependent chained on the split issue with `--order-only` must land
    on the sink key still recognised as order-only (#4263 review) —
    otherwise the sweep can never drop it when the sink is stuck."""
    from coord.audit import record_audit
    from coord.drive_queue import entry_key, record_predicted_after_split_rewrite
    from coord.overlap_predict import (
        AUDIT_CATEGORY,
        EVENT_ORDER_ONLY,
        order_only_after_targets,
    )

    original_key = entry_key(REPO, 3089)
    sink_key = entry_key(REPO, 3202)
    record_audit(
        tier="business",
        category=AUDIT_CATEGORY,
        event_type=EVENT_ORDER_ONLY,
        actor="drive-queue",
        summary="ordering-only (#4263), not a real dependency",
        repo=REPO,
        issue=3092,
        details={"after": [original_key]},
    )

    record_predicted_after_split_rewrite(REPO, 3092, original_key, [sink_key])

    assert sink_key in order_only_after_targets(REPO, 3092)


def test_split_rewrite_is_a_noop_for_an_edge_with_no_predicted_record(coord_db):
    """An operator's own `--after` (never predicted) must not pick up a
    brand-new predicted record just because it happened to be rewritten by
    a split."""
    from coord.drive_queue import entry_key, record_predicted_after_split_rewrite
    from coord.overlap_predict import predicted_after_targets

    original_key = entry_key(REPO, 3089)
    sink_key = entry_key(REPO, 3202)

    record_predicted_after_split_rewrite(REPO, 3091, original_key, [sink_key])

    assert predicted_after_targets(REPO, 3091) == frozenset()


# ── `add --order-only` / `--after-order` CLI flag (#4263) ───────────────────


class TestOrderOnlyAfterCliFlag:
    """`coord drive-queue add --after N --order-only` must record the
    edge with #4037's predicted-style provenance, refuse without
    `--after`, echo the marking, and `list` must show it distinctly."""

    @pytest.fixture
    def cli(self, tmp_path: Path):
        config_path = _launch_argv_config(tmp_path)

        def run(*args: str):
            from click.testing import CliRunner

            from coord.cli import main

            return CliRunner().invoke(
                main, ["drive-queue", *args, "--config", str(config_path)]
            )

        return run

    def test_requires_after(self, cli, coord_db):
        result = cli("add", REPO, "4263", "--order-only")

        assert result.exit_code != 0
        assert "--order-only requires --after" in result.output

    def test_after_order_is_accepted_as_an_alias(self, cli, coord_db):
        result = cli(
            "add", REPO, "4263", "--after", "3200", "--after-order",
            "--no-predict-overlap",
        )

        assert result.exit_code == 0, result.output

    def test_order_only_edge_is_recorded_with_predicted_style_provenance(
        self, cli, coord_db,
    ):
        from coord.overlap_predict import order_only_after_targets

        result = cli(
            "add", REPO, "3090", "--after", "3200", "--order-only",
            "--no-predict-overlap",
        )

        assert result.exit_code == 0, result.output
        assert f"order-only: {REPO}#3200" in result.output
        assert f"{REPO}#3200" in order_only_after_targets(REPO, 3090)

    def test_plain_after_without_the_flag_is_not_recorded_as_order_only(
        self, cli, coord_db,
    ):
        from coord.overlap_predict import order_only_after_targets

        result = cli(
            "add", REPO, "3091", "--after", "3200", "--no-predict-overlap",
        )

        assert result.exit_code == 0, result.output
        assert order_only_after_targets(REPO, 3091) == frozenset()

    def test_list_marks_the_order_only_edge_distinctly(self, cli, coord_db):
        result = cli(
            "add", REPO, "3090", "--after", "3200", "--order-only",
            "--no-predict-overlap",
        )
        assert result.exit_code == 0, result.output

        listed = cli("list")

        assert listed.exit_code == 0, listed.output
        assert f"after={REPO}#3200(order-only)" in listed.output


# ── #4513: `add` on a closed (or already-merged) issue, end to end ─────────
#
# quadraui#4023: `coord drive-queue add quadraui 4023` ran minutes after PR
# #4042 merged and the issue closed — `add` accepted it, leaving a fresh
# `waiting` row with nothing left to drive. Drives the real CLI (per this
# repo's CLAUDE.md black-box rule) rather than `closed_or_merged_add_
# refusal` alone, so a broken wire-up between the live reads and the pure
# decision fails here too.


class TestClosedOrMergedAddRefusalCli:
    @pytest.fixture(autouse=True)
    def _real_merged_pr_match(self, monkeypatch):
        """Undo conftest's autouse "no merged PR" default so these tests
        drive the real probe, with only its `gh` leaves mocked."""
        monkeypatch.setattr(
            "coord.commands.drive_queue._merged_pr_match", _REAL_MERGED_PR_MATCH
        )

    @pytest.fixture
    def cli(self, tmp_path: Path):
        config_path = _launch_argv_config(tmp_path)

        def run(*args: str):
            from click.testing import CliRunner

            from coord.cli import main

            return CliRunner().invoke(
                main, ["drive-queue", *args, "--config", str(config_path)]
            )

        return run

    def test_refuses_a_freshly_closed_issue_and_queues_no_row(
        self, cli, coord_db, monkeypatch,
    ):
        # The stale-cache gate (#4365) needs a reason to spend a live read
        # at all — a merged `type=work` row is exactly the shape the real
        # incident left behind seconds before the re-add.
        _insert_assignment_leg(
            coord_db, assignment_id="a-4513-merged", issue_number=4023,
            status="merged", assignment_type="work",
        )
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {
                "number": 4023, "title": "t", "body": "", "state": "CLOSED",
                "milestone": None, "labels": [], "stateReason": "",
            },
        )
        monkeypatch.setattr(
            "coord.claim.list_matching_remote_branches", lambda *a, **k: [],
        )

        result = cli("add", REPO, "4023")

        assert result.exit_code != 0
        assert "4023" in result.output
        assert "closed" in result.output
        from coord.state import list_drive_queue  # noqa: PLC0415

        rows = entries_from_rows(list_drive_queue())
        assert entry_key(REPO, 4023) not in {e.key for e in rows}

    def test_an_open_issue_with_an_already_merged_branch_is_not_refused(
        self, cli, coord_db, monkeypatch,
    ):
        """#4513 review: the issue itself reads OPEN — a merged PR on an
        old `issue-{N}-*` branch alone must NOT refuse. Without
        `issue_closed`, this is exactly the shape `coord drive-queue
        remove` + `add` leaves behind on a reopened issue (the old work
        branch's PR still reads MERGED), and also an operator re-adding a
        still-open `merged-partial` issue to drive its own remainder —
        both legitimate adds that a standalone merged-PR refusal would
        permanently block."""
        monkeypatch.setattr(
            "coord.claim.list_matching_remote_branches",
            lambda *a, **k: ["issue-4023-fix"],
        )
        monkeypatch.setattr(
            "coord.github_ops.find_latest_pr_for_branch",
            lambda *a, **k: {
                "number": 4042,
                "url": "https://github.com/example/quadraui/pull/4042",
                "state": "MERGED",
            },
        )

        result = cli("add", REPO, "4023")

        assert result.exit_code == 0, result.output
        from coord.state import list_drive_queue  # noqa: PLC0415

        rows = entries_from_rows(list_drive_queue())
        assert entry_key(REPO, 4023) in {e.key for e in rows}

    def test_a_reopened_issue_requeued_after_remove_succeeds_despite_the_old_merged_pr(
        self, cli, coord_db, monkeypatch,
    ):
        """#4513 review, the exact #4365 requeue remedy: `coord drive-queue
        remove` then `add` on a reopened issue. After `remove`, `previous`
        is `None`, so the #4513 guard runs again; the OLD work branch's PR
        still reads MERGED even though the issue is open (reopened) again.
        That combination must not permanently refuse the documented
        remedy."""
        _insert_assignment_leg(
            coord_db, assignment_id="a-4513-merged", issue_number=4023,
            status="merged", assignment_type="work",
        )
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {
                "number": 4023, "title": "t", "body": "", "state": "OPEN",
                "milestone": None, "labels": [], "stateReason": "reopened",
            },
        )
        monkeypatch.setattr(
            "coord.claim.list_matching_remote_branches",
            lambda *a, **k: ["issue-4023-fix"],
        )
        monkeypatch.setattr(
            "coord.github_ops.find_latest_pr_for_branch",
            lambda *a, **k: {
                "number": 4042,
                "url": "https://github.com/example/quadraui/pull/4042",
                "state": "MERGED",
            },
        )

        first_add = cli("add", REPO, "4023")
        assert first_add.exit_code == 0, first_add.output

        remove_result = cli("remove", REPO, "4023")
        assert remove_result.exit_code == 0, remove_result.output

        result = cli("add", REPO, "4023")

        assert result.exit_code == 0, result.output
        from coord.state import list_drive_queue  # noqa: PLC0415

        rows = entries_from_rows(list_drive_queue())
        assert entry_key(REPO, 4023) in {e.key for e in rows}


# ── compute_leg_counts: per-issue assignment leg counts (#3060) ─────────────


def test_compute_leg_counts_groups_by_issue_key_and_type():
    counts = compute_leg_counts([
        (REPO, 1, "work"),
        (REPO, 1, "work"),
        (REPO, 1, "review"),
        ("web", 9, "smoke"),
    ])
    assert counts == {
        entry_key(REPO, 1): {"work": 2, "review": 1},
        entry_key("web", 9): {"smoke": 1},
    }


def test_compute_leg_counts_returns_only_types_actually_present():
    """No fixed `{work, review, smoke}` shape — a type nobody dispatched
    never appears, and (the flip side, #3060's acceptance bar) a type this
    function has never heard of shows up automatically with no code change:
    the grouping is by whatever string sits in the `type` column."""
    counts = compute_leg_counts([(REPO, 1, "a-brand-new-assignment-type")])
    assert counts == {entry_key(REPO, 1): {"a-brand-new-assignment-type": 1}}


def test_compute_leg_counts_empty_input_is_empty_map():
    assert compute_leg_counts([]) == {}


def test_compute_leg_counts_treats_falsy_type_as_work():
    """A row with no `type` (empty string / None, e.g. a hand-built test
    fixture) counts as `work` — the same default `assignments.type` and
    `coord.models.Assignment.type` both carry."""
    counts = compute_leg_counts([(REPO, 1, ""), (REPO, 1, None)])
    assert counts == {entry_key(REPO, 1): {"work": 2}}


# ── #2972: a relaunch resumes the fix-round budget, never restarts it ───────
#
# quadraui#625: a drive-queue entry's session died, was relaunched, died
# again, was relaunched again — and EACH relaunch's `coord drive
# --max-fix-rounds` was computed from `pipeline.max_fix_rounds` alone, with
# no memory of what a prior (dead) session had already spent. Four `[work]`
# legs ran against a nominal budget of `work + 2 fixes = 3`, and the queue
# row read `running attempts=1` the entire time — nothing about it looked
# wrong. These tests pin the fix: `IssueFacts.work_leg_count` (fed by #3060's
# all-time, archive-spanning `leg_counts()`) makes the budget a property of
# the ENTRY's whole history, not of whichever drive session happens to be
# running right now.


def test_remaining_fix_rounds_is_unchanged_for_a_fresh_entry():
    """Zero legs ever run — `remaining_fix_rounds` must read back exactly
    `effective_max_fix_rounds`, the pre-#2972 number, or every entry's FIRST
    launch would get a narrower budget than it used to."""
    e = entry(1650, max_fix_rounds=2)
    facts = IssueFacts(known=True, work_leg_count=0)
    assert remaining_fix_rounds(e, facts, None) == effective_max_fix_rounds(e, None) == 2


def test_remaining_fix_rounds_shrinks_as_legs_accumulate():
    """`max_fix_rounds=2` ⇒ total budget 3 (1 work + 2 fixes). The one
    unconditional work leg costs nothing; each leg after that is a spent fix
    round."""
    e = entry(1650, max_fix_rounds=2)
    assert remaining_fix_rounds(e, IssueFacts(known=True, work_leg_count=1), None) == 2
    assert remaining_fix_rounds(e, IssueFacts(known=True, work_leg_count=2), None) == 1
    assert remaining_fix_rounds(e, IssueFacts(known=True, work_leg_count=3), None) == 0


def test_remaining_fix_rounds_never_negative():
    """A count that has overshot the budget (a stale re-add against an
    issue's old history, a hand-edited row) still reads `0`, never negative —
    `_reconcile_running` treats `<= 0` as the ceiling, not `== 0` alone."""
    e = entry(1650, max_fix_rounds=2)
    facts = IssueFacts(known=True, work_leg_count=50)
    assert remaining_fix_rounds(e, facts, None) == 0


def test_total_fix_round_budget_is_work_plus_fix_rounds():
    e = entry(1650, max_fix_rounds=2)
    assert total_fix_round_budget(e, None) == 3
    default_e = entry(1650)
    assert total_fix_round_budget(default_e, None) == DEFAULT_TICK_MAX_FIX_ROUNDS + 1


# ── #3463: a re-added row's budget is measured from ITS OWN baseline ────────
#
# `IssueFacts.work_leg_count` is a LIFETIME, cross-row count — every
# predecessor row this (repo, issue) has ever had contributes to it. Before
# #3463, `remaining_fix_rounds` compared that raw lifetime figure against
# `max_fix_rounds`, so a fresh row re-added (`coord drive-queue remove` +
# `add`) after its issue had already burned through 5 lifetime legs read
# back almost no budget at all — exactly the opposite of what the #3454
# ceiling message promises ("remove + add ... is the only way to give it
# another attempt"). `entry.legs_at_enqueue` is the lifetime count AS OF the
# row's own `enqueue_drive_queue` call — see `coord.state.
# _enqueue_drive_queue_local` for where it is stamped — so a row's own spend
# is `work_leg_count - legs_at_enqueue`, never the raw lifetime total.


def test_remaining_fix_rounds_gives_a_re_added_row_its_full_budget():
    """quadraui#1081's exact shape: `--max-fix-rounds 5`, re-added when the
    issue already has 5 lifetime work legs. Current main (pre-#3463) reads
    this back as `1` (`5 - 4` against `effective_max_fix_rounds`) — this
    pins the fix: a freshly re-added row (no legs of its OWN yet) gets its
    full `max_fix_rounds` back, not a near-exhausted one inherited from
    every predecessor row's history."""
    e = entry(1081, max_fix_rounds=5, legs_at_enqueue=5)
    facts = IssueFacts(known=True, work_leg_count=5)
    assert remaining_fix_rounds(e, facts, None) == 5


def test_remaining_fix_rounds_still_shrinks_across_relaunches_of_the_re_added_row():
    """The #2972 no-fresh-budget-on-relaunch guarantee is unchanged for the
    re-added row ITSELF: two more legs run against it (still no new `add`,
    so `legs_at_enqueue` does not move) shrinks its remaining budget by the
    one fix round actually spent, same as any other row."""
    e = entry(1081, max_fix_rounds=5, legs_at_enqueue=5)
    facts = IssueFacts(known=True, work_leg_count=7)
    assert remaining_fix_rounds(e, facts, None) == 4


def test_remaining_fix_rounds_legs_at_enqueue_default_matches_pre_3463_behaviour():
    """A row predating the `legs_at_enqueue` column (or one that has never
    been re-added) reads `legs_at_enqueue == 0` — reproducing the pre-#3463
    `work_leg_count - 1` formula exactly, byte for byte."""
    e = entry(1650, max_fix_rounds=2)
    assert e.legs_at_enqueue == 0
    assert remaining_fix_rounds(e, IssueFacts(known=True, work_leg_count=2), None) == 1


def test_build_board_view_folds_leg_counts_into_work_leg_count():
    """Only WORK_LIKE types count as a work leg — a `review`/`smoke` leg on
    the SAME issue must never inflate the fix-round budget's own count."""
    key = entry_key(REPO, 1650)
    view = build_board_view(
        {},
        leg_counts={key: {"work": 3, "review": 5, "smoke": 2}},
    )
    assert view.facts(key).work_leg_count == 3


def test_build_board_view_leg_counts_default_leaves_work_leg_count_at_zero():
    """No *leg_counts* at all (every pre-#2972 caller) — the field defaults
    to 0, which `remaining_fix_rounds` reads as "budget untouched"."""
    view = build_board_view({"assignments": [
        {"repo_name": REPO, "issue_number": 1650, "type": "work", "status": "running"},
    ]})
    assert view.facts(entry_key(REPO, 1650)).work_leg_count == 0


# ── #3998: a leg that never started a worker session is not a fix round ────
#
# `coord.state._leg_counts_local` folds a WORK_LIKE issue's infra-failed-
# launch count (a worktree-setup failure, a pre-session API/HTTP error, a
# #3912 conflicting-worktree refusal) under the reserved
# `INFRA_FAILED_LAUNCH_KEY` pseudo-type rather than under the leg's own real
# type — these tests pin what `build_board_view` does with that key.


def test_build_board_view_excludes_infra_failed_launches_from_work_leg_count():
    """`INFRA_FAILED_LAUNCH_KEY` is never a member of `WORK_LIKE`, so it must
    not inflate `work_leg_count` the way a real `"work"` count would."""
    key = entry_key(REPO, 1650)
    view = build_board_view(
        {},
        leg_counts={key: {"work": 2, INFRA_FAILED_LAUNCH_KEY: 2}},
    )
    facts = view.facts(key)
    assert facts.work_leg_count == 2
    assert facts.infra_failed_leg_count == 2


def test_build_board_view_infra_failed_leg_count_defaults_to_zero():
    key = entry_key(REPO, 1650)
    view = build_board_view({}, leg_counts={key: {"work": 2}})
    assert view.facts(key).infra_failed_leg_count == 0


def test_build_board_view_leg_counts_covers_an_issue_absent_from_the_rest_of_the_payload():
    """An issue whose entire history has aged into `assignments_archive`
    (#3060) — nothing about it in `issues`/`assignments`/`merge_plan` — still
    gets a slot, so a long-lived entry never loses the ceiling that matters
    most for it."""
    key = entry_key(REPO, 1650)
    view = build_board_view({}, leg_counts={key: {"work": 4}})
    facts = view.facts(key)
    assert facts.work_leg_count == 4
    assert facts.known is True


def _dead_running_entry(*, max_fix_rounds: int = 2, attempts: int = 0) -> QueueEntry:
    return entry(
        1650,
        state=STATE_RUNNING,
        attempts=attempts,
        max_fix_rounds=max_fix_rounds,
        launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
    )


def test_a_relaunch_within_budget_still_retries_normally():
    """1 leg spent (the initial work) against a 3-leg budget — comfortably
    under the ceiling, so the ordinary attempts-based retry fires unchanged."""
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=1)
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick([_dead_running_entry()], view, capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "retry"
    assert plan.reconciles[0].updates["attempts"] == 1


def test_a_relaunch_at_the_ceiling_blocks_instead_of_retrying():
    """3 legs already run against a `max_fix_rounds=2` (budget 3) entry — the
    ceiling fires BEFORE the ordinary attempts check ever runs, even though
    `attempts` (0) is nowhere near `max_attempts`."""
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=3)
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        [_dead_running_entry(attempts=0)],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
    )
    assert plan.reconciles[0].outcome == "exhausted"
    assert plan.reconciles[0].updates == {}  # attempts left untouched
    assert len(plan.blocked) == 1
    blocked = plan.blocked[0]
    assert blocked.updates["state"] == STATE_BLOCKED
    assert "fix-round ceiling" in blocked.reason
    assert "3 work leg(s)" in blocked.reason
    assert "budget of 3" in blocked.reason


def test_ceiling_block_reason_reports_infra_failed_launches_separately():
    """#3998: quadraui#2347's exact shape — a worktree-setup failure and a
    #3912 conflicting-worktree refusal, neither of which ever started a
    worker session. `facts.infra_failed_leg_count` must be named in the
    block reason, visibly separate from the real `work_leg_count`, so an
    operator reading the ceiling message is never left to wonder whether a
    never-started launch is hiding inside the "work leg(s)" figure."""
    facts = IssueFacts(
        known=True, issue_state="open", work_leg_count=3, infra_failed_leg_count=2,
    )
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        [_dead_running_entry(attempts=0)],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
    )
    assert len(plan.blocked) == 1
    reason = plan.blocked[0].reason
    assert "3 work leg(s)" in reason
    assert "2 lifetime infra-failed launch(es)" in reason
    assert "not counted against this row's budget" in reason


def test_ceiling_block_reason_omits_the_infra_note_when_there_are_none():
    """The common case (`infra_failed_leg_count == 0`) must not grow a
    dangling "+ 0 infra-failed launch(es)" clause."""
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=3)
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        [_dead_running_entry(attempts=0)],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
    )
    assert "infra-failed" not in plan.blocked[0].reason


def test_a_relaunch_past_the_ceiling_also_blocks():
    """Comfortably over budget (a stale re-add, a hand-edited count) still
    blocks — the check is `<=`, not `==`."""
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=9)
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick([_dead_running_entry()], view, capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "exhausted"


# ── #3998: coord.state's own split of real vs infra-failed launches ────────
#
# `build_board_view`'s fold (pinned above) trusts whatever `coord.state.
# leg_counts()`/`_leg_counts_local()` hand it — these exercise THAT split
# against a real DB, the quadraui#2347 evidence table itself: a worktree-
# setup failure and a `#3912` conflicting-worktree refusal, both status
# `failed` with no `claude_session_id` ever captured, alongside the two
# real `done` legs that actually ran.
#
# These are `coord.state`-internal, DB-backed tests, which this module's own
# docstring scopes to "the pure half" — they live here rather than in
# `tests/test_state.py` because #3998's briefing named only this file for
# test changes; they hit `coord_db` directly (unlike this module's usual
# `coord.state`-patching style) for the same reason the functions under
# test do: `_leg_counts_local`/`_work_leg_count_for_issue_local` only make
# sense against real `assignments`/`assignments_archive` rows.


def _insert_assignment_leg(
    conn,
    *,
    assignment_id: str,
    issue_number: int = 1650,
    status: str = "done",
    assignment_type: str = "work",
    claude_session_id: str | None = "a-real-session-id",
    failure_reason: str | None = None,
    unreachable_count: int = 0,
    cost_usd: float | None = None,
) -> None:
    conn.execute(
        """INSERT INTO assignments
           (assignment_id, machine_name, repo_name, repo_github,
            issue_number, issue_title, status, type, claude_session_id,
            failure_reason, unreachable_count, cost_usd)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            assignment_id,
            "dell64",
            REPO,
            "acme/" + REPO,
            issue_number,
            "Some issue",
            status,
            assignment_type,
            claude_session_id,
            failure_reason,
            unreachable_count,
            cost_usd,
        ),
    )
    conn.commit()


def test_leg_counts_local_excludes_a_never_started_launch(coord_db):
    """quadraui#2347's exact shape: a worktree-setup failure
    (`a367583a5247`) and a #3912 conflicting-worktree refusal
    (`704ee7e88fd9`) — both `status='failed'`, neither ever captured a
    `claude_session_id` — must not count as real work legs, while the two
    `done` legs that actually ran (`fbc1554e1abd`, `74b7a803cbdf`) still do."""
    from coord.state import _leg_counts_local

    _insert_assignment_leg(
        coord_db, assignment_id="a367583a5247", status="failed",
        claude_session_id=None,
    )
    _insert_assignment_leg(
        coord_db, assignment_id="704ee7e88fd9", status="failed",
        claude_session_id=None,
    )
    _insert_assignment_leg(coord_db, assignment_id="fbc1554e1abd", status="done")
    _insert_assignment_leg(coord_db, assignment_id="74b7a803cbdf", status="done")

    counts = _leg_counts_local()
    by_type = counts[entry_key(REPO, 1650)]
    assert by_type["work"] == 2
    assert by_type[INFRA_FAILED_LAUNCH_KEY] == 2


def test_leg_counts_local_excludes_a_pre_spawn_setup_failure_with_text(coord_db):
    """coord#3654/#4018: `coord.reconcile` now falls back to
    `AgentAssignment.error` (the agent's own "worktree setup failed: ..."
    text) when stamping `failure_reason` for a pre-spawn failure, so the
    row's `failure_reason` is no longer empty the way the plain #3998
    exclusion assumed. A leg whose ONLY non-empty signal is that
    agent-authored setup-failure text must still exclude as a never-
    started launch — never-started two dispatchers racing the same
    branch's worktree (#3654) must not burn a real `fix_rounds` unit just
    because the resulting failure now carries a diagnostic string."""
    from coord.state import _leg_counts_local

    _insert_assignment_leg(
        coord_db, assignment_id="setup-failed-with-text", status="failed",
        claude_session_id=None,
        failure_reason="worktree setup failed: branch already checked out",
    )
    _insert_assignment_leg(coord_db, assignment_id="fbc1554e1abd", status="done")

    counts = _leg_counts_local()
    by_type = counts[entry_key(REPO, 1650)]
    assert by_type["work"] == 1
    assert by_type[INFRA_FAILED_LAUNCH_KEY] == 1


def test_leg_counts_local_counts_a_failed_leg_with_a_session_as_real(coord_db):
    """A `failed` leg that DID capture a session id (the worker started,
    then crashed) is a real attempt and must count as a normal `work` leg,
    not an infra-failed launch — `status` alone must never decide this."""
    from coord.state import _leg_counts_local

    _insert_assignment_leg(
        coord_db, assignment_id="crashed-mid-run", status="failed",
        claude_session_id="sess-123",
    )

    counts = _leg_counts_local()
    by_type = counts[entry_key(REPO, 1650)]
    assert by_type["work"] == 1
    assert INFRA_FAILED_LAUNCH_KEY not in by_type


@pytest.mark.parametrize(
    "witness_kwargs",
    [
        pytest.param({"failure_reason": "usage-limit"}, id="failure_reason"),
        pytest.param({"unreachable_count": 3}, id="unreachable_count"),
        pytest.param({"cost_usd": 1.23}, id="cost_usd"),
    ],
)
def test_leg_counts_local_counts_a_failed_leg_with_run_evidence_as_real(
    coord_db, witness_kwargs
):
    """`status='failed'` with no `claude_session_id` is NOT sufficient on
    its own to exclude a leg: the #3314 capture race drops a session id
    for a leg that DID run, and `coord.reconcile`'s stale-host sweep
    terminates a leg via `mark_failed_by_id` with no `/status` entry to
    capture a session id from at all — both land in this exact shape. Any
    ONE positive witness that a session actually ran (a `failure_reason`
    `coord.reconcile` stamps, a nonzero `unreachable_count` from the
    stale-host sweep, or a billed `cost_usd`) must be enough to still
    count the leg as real work, never as an infra-failed launch."""
    from coord.state import _leg_counts_local

    _insert_assignment_leg(
        coord_db, assignment_id="ran-but-no-session-id", status="failed",
        claude_session_id=None, **witness_kwargs,
    )

    counts = _leg_counts_local()
    by_type = counts[entry_key(REPO, 1650)]
    assert by_type["work"] == 1
    assert INFRA_FAILED_LAUNCH_KEY not in by_type


def test_work_leg_count_for_issue_local_excludes_infra_failed_launches(coord_db):
    """`_enqueue_drive_queue_local`'s `legs_at_enqueue` baseline must use the
    SAME real-leg-only definition `_leg_counts_local` does, or a freshly
    re-added row's budget would be computed against two different
    counts."""
    from coord.db import get_connection
    from coord.state import _work_leg_count_for_issue_local

    _insert_assignment_leg(
        coord_db, assignment_id="a367583a5247", status="failed",
        claude_session_id=None,
    )
    _insert_assignment_leg(coord_db, assignment_id="fbc1554e1abd", status="done")

    conn = get_connection()
    assert _work_leg_count_for_issue_local(conn, REPO, 1650) == 1


def test_work_leg_count_for_issue_local_excludes_a_pre_spawn_setup_failure_with_text(
    coord_db,
):
    """Same #3654/#4018 shape as `test_leg_counts_local_excludes_a_pre_
    spawn_setup_failure_with_text`, pinned against the `legs_at_enqueue`
    baseline path instead — a freshly re-added row must not start its
    budget already down one unit for a leg that never spawned a worker."""
    from coord.db import get_connection
    from coord.state import _work_leg_count_for_issue_local

    _insert_assignment_leg(
        coord_db, assignment_id="setup-failed-with-text", status="failed",
        claude_session_id=None,
        failure_reason="worktree setup failed: branch already checked out",
    )
    _insert_assignment_leg(coord_db, assignment_id="fbc1554e1abd", status="done")

    conn = get_connection()
    assert _work_leg_count_for_issue_local(conn, REPO, 1650) == 1


def test_work_leg_count_for_issue_local_counts_a_failed_leg_with_run_evidence(
    coord_db,
):
    """Same inverse shape as `test_leg_counts_local_counts_a_failed_leg_
    with_run_evidence_as_real`, pinned against `_work_leg_count_for_issue_
    local` directly (#3654: it now shares `_is_infra_failed_launch` with
    `_leg_counts_local` rather than its own SQL predicate) — a `failed` leg
    with no `claude_session_id` but a nonzero `unreachable_count` (the
    stale-host reconcile sweep) still counts toward the budget baseline."""
    from coord.db import get_connection
    from coord.state import _work_leg_count_for_issue_local

    _insert_assignment_leg(
        coord_db, assignment_id="host-went-unreachable-mid-run", status="failed",
        claude_session_id=None, unreachable_count=5,
    )

    conn = get_connection()
    assert _work_leg_count_for_issue_local(conn, REPO, 1650) == 1


# ── #3577: a merge-stage exit must not be charged to the fix-round budget ───
#
# vimcode#1703/PR#1714, 2026-10-04 UTC: a drive died with "merge attempted 3
# times without landing" while Review/Test were already green on its SHA.
# The #2972 ceiling (4 work legs against a budget of 3) still fired,
# permanently blocking the row with #3454's "Stopped — remove+add is the
# only way" wording — and the daemon's own auto-drain merged the PR four
# minutes later anyway. Both halves of that verdict were wrong: a
# merge-stage death spends no new work/fix leg, so the WORK budget was never
# the real constraint, and "nothing more will fire" was false in practice.


def test_a_merge_stage_exit_with_a_clear_gate_is_exempt_from_the_ceiling():
    """Work legs are AT the ceiling, but `own_reason` names a merge-gate
    block and the board's merge-plan reading is already `PLAN_READY`
    (review approved, test passed, nothing left but merge mechanics) — the
    #2972 ceiling must not fire. #3786: rather than falling through to the
    ordinary attempts-based `retry` (which would write `waiting` and sit
    behind brand-new Work/fix dispatch in the launch walk), the entry gets
    a direct `merge_only` outcome this same tick — the same fast path
    `_reconcile_blocked`'s gate sweep already uses for `parked`/`blocked`
    rows, now reachable straight from `running` without a relaunch."""
    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=1): merge attempted 3 times "
        "without landing."
    )
    facts = IssueFacts(
        known=True,
        issue_state="open",
        work_leg_count=4,
        merge_gate_status="READY",
    )
    view = BoardView(issues={key: facts})
    dead = _dead_running_entry(max_fix_rounds=2, attempts=0)
    plan = plan_tick(
        [dead],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "merge_only"
    assert own_reason in reconcile.reason
    assert "fix-round ceiling" not in reconcile.reason
    assert "(#2972)" not in reconcile.reason
    assert len(plan.blocked) == 0
    assert plan.merge_only == (dead,)


def test_a_merge_stage_exit_still_blocks_the_ceiling_without_a_clear_gate():
    """Same work-leg count, same merge-gate-block reason text — but the
    board does NOT (yet) show `PLAN_READY`, e.g. the latest leg's Review
    came back `request-changes` or Test is still `failing`. The #2972
    ceiling must still fire: this entry DOES need a new work/fix leg, which
    is exactly the budget it has run out of."""
    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=1): merge attempted 3 times "
        "without landing."
    )
    facts = IssueFacts(
        known=True,
        issue_state="open",
        work_leg_count=4,
        merge_gate_status="BLOCKED",
    )
    view = BoardView(issues={key: facts})
    plan = plan_tick(
        [_dead_running_entry(max_fix_rounds=2, attempts=0)],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "exhausted"
    assert "fix-round ceiling" in reconcile.reason
    assert "(#2972)" in reconcile.reason
    assert len(plan.blocked) == 1


def test_a_review_fix_budget_stop_is_exempt_from_the_ceiling_and_retries():
    """#4117: a drive died on `_decide_review`'s "review requested changes
    after N fix round(s) this drive — stopping" give-up — THIS drive
    session's own narrower `--max-fix-rounds` ran out while fixing an
    earlier Test failure, not the issue's `max_review_iterations` budget
    (the message says so itself). Work legs already run against this row
    sit exactly AT the #2972 lifetime ceiling too (both budgets are
    resolved from the same `effective_max_fix_rounds` figure), so without
    the #4117 exemption this would wrongly go `exhausted`/`blocked` — the
    claude-coordinator#4117 incident (quadraui#2870): 5h13m idle with the
    review's own budget nowhere near exhausted. It must instead fall
    through to the ordinary `retry`, giving the next relaunch a fresh
    per-drive budget so the still-unanswered review fix can dispatch."""
    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=1): review requested changes "
        "after 2 fix round(s) this drive — stopping.\n"
        "   (review iteration 1/5 is NOT exhausted; this drive's own "
        "--max-fix-rounds is.)\n"
        "   Findings: coord log rev1\n"
        "   Continue by hand: coord assign --interactive --fix-of rev1"
    )
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=3)
    view = BoardView(issues={key: facts})
    plan = plan_tick(
        [_dead_running_entry(max_fix_rounds=2, attempts=0)],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "retry"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 1
    assert own_reason in reconcile.reason
    assert "fix-round ceiling" not in reconcile.reason
    assert "(#2972)" not in reconcile.reason
    assert len(plan.blocked) == 0


def test_a_plain_fix_round_ceiling_exit_still_blocks_despite_the_4117_exemption():
    """Same work-leg count, but `own_reason` names an unrecognized death
    with no marker at all, not the #4117 review-fix-budget-stop shape —
    the new exemption must not accidentally widen to every ceiling exit."""
    key = entry_key(REPO, 1650)
    own_reason = "some other death with no recognised marker at all"
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=3)
    view = BoardView(issues={key: facts})
    plan = plan_tick(
        [_dead_running_entry(max_fix_rounds=2, attempts=0)],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "exhausted"
    assert "fix-round ceiling" in reconcile.reason
    assert "(#2972)" in reconcile.reason
    assert len(plan.blocked) == 1


def test_a_deadline_merge_only_exit_still_blocks_but_names_the_real_cause():
    """#4120 (quadraui#3009): `own_reason` carries `coord.drive`'s own
    deadline+approved+passed annotation — this drive died on ITS OWN
    wall-clock budget with nothing left to fix, not a failed work/fix leg.
    The #2972 disposition is UNCHANGED (still `exhausted`/`blocked` — see
    `_is_deadline_merge_only_exit_reason`'s own docstring for why this is
    wording-only), but the reason must name the real cause instead of
    reading as a bare fix-round ceiling."""
    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=3): deadline of 240m exceeded "
        "— review approved and Test passed; the only gate still open is "
        "merge/CI (#4120): no work/fix leg is owed here, this is a "
        "merge-only wait, not a fix-round ceiling"
    )
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=3)
    view = BoardView(issues={key: facts})
    plan = plan_tick(
        [_dead_running_entry(max_fix_rounds=2, attempts=0)],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "exhausted"
    assert "fix-round ceiling" in reconcile.reason
    assert "(#2972)" in reconcile.reason
    assert "NOTE (#4120)" in reconcile.reason
    assert "nothing left to fix" in reconcile.reason
    assert len(plan.blocked) == 1


def test_is_deadline_merge_only_exit_reason_matches_only_that_shape():
    from coord.drive_queue import _is_deadline_merge_only_exit_reason

    full = (
        "deadline of 240m exceeded — review approved and Test passed; the "
        "only gate still open is merge/CI (#4120): no work/fix leg is "
        "owed here, this is a merge-only wait, not a fix-round ceiling"
    )
    assert _is_deadline_merge_only_exit_reason(full)
    # A bare deadline exceeded with no #4120 annotation (review not yet
    # approved, or Test not yet passed at the moment of death) must not
    # match.
    assert not _is_deadline_merge_only_exit_reason("deadline of 240m exceeded")
    assert not _is_deadline_merge_only_exit_reason(None)
    assert not _is_deadline_merge_only_exit_reason("")
    # The unrelated #2972 lifetime ceiling wording must never match either.
    assert not _is_deadline_merge_only_exit_reason(
        "fix-round ceiling reached across relaunches (#2972): 3 work "
        "leg(s) already run against this row's own budget of 3"
    )


def test_a_deadline_merge_only_exit_with_a_live_clear_gate_exempts_the_ceiling():
    """#4332 (follow-up on #4120's "Expected #1"): the SAME deadline-exit
    shape as test_a_deadline_merge_only_exit_still_blocks_but_names_the_
    real_cause, but this time with a `live_running_merge_gate` override
    confirming `PLAN_READY` for this entry — exactly what `coord.
    commands.drive_queue._fetch_live_running_merge_gate` would hand
    `plan_tick` in production on the very next tick after the dead drive's
    own deadline exit. This is the live hand-off the issue asked for: the
    row goes straight to `merge_only` instead of burning its #2972 lifetime
    budget and landing `blocked`."""
    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=3): deadline of 240m exceeded "
        "— review approved and Test passed; the only gate still open is "
        "merge/CI (#4120): no work/fix leg is owed here, this is a "
        "merge-only wait, not a fix-round ceiling"
    )
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=3)
    view = BoardView(issues={key: facts})
    dead = _dead_running_entry(max_fix_rounds=2, attempts=0)
    plan = plan_tick(
        [dead],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
        live_running_merge_gate={key: False},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "merge_only"
    assert own_reason in reconcile.reason
    assert "(#2972)" not in reconcile.reason
    assert len(plan.blocked) == 0
    assert plan.merge_only == (dead,)


def test_a_deadline_merge_only_exit_with_a_live_shut_gate_keeps_the_ceiling():
    """The inverse: a `live_running_merge_gate` override confirming the
    gate is STILL shut (``True``) — e.g. CI went red between the dying
    drive's own last read and this tick's live probe — must not be
    mistaken for an exemption. The deadline-exit own_reason's OWN stale
    text is never enough on its own; only a FRESH confirmed-clear reading
    is."""
    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=3): deadline of 240m exceeded "
        "— review approved and Test passed; the only gate still open is "
        "merge/CI (#4120): no work/fix leg is owed here, this is a "
        "merge-only wait, not a fix-round ceiling"
    )
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=3)
    view = BoardView(issues={key: facts})
    plan = plan_tick(
        [_dead_running_entry(max_fix_rounds=2, attempts=0)],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
        live_running_merge_gate={key: True},
        live_running_merge_gate_reason={key: "CI now failing"},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "exhausted"
    assert "fix-round ceiling" in reconcile.reason
    assert "(#2972)" in reconcile.reason
    assert "NOTE (#4120)" in reconcile.reason
    assert "CI now failing" in reconcile.reason
    assert len(plan.blocked) == 1


def test_is_review_fix_budget_stop_reason_matches_only_that_shape():
    from coord.drive_queue import is_review_fix_budget_stop_reason

    full = (
        "review requested changes after 2 fix round(s) this drive — "
        "stopping.\n   (review iteration 1/5 is NOT exhausted; this "
        "drive's own --max-fix-rounds is.)"
    )
    assert is_review_fix_budget_stop_reason(full)
    # The unrelated #2972 lifetime ceiling wording must never match.
    assert not is_review_fix_budget_stop_reason(
        "fix-round ceiling reached across relaunches (#2972): 3 work "
        "leg(s) already run against this row's own budget of 3"
    )
    # `coord.drive`'s neighbouring review-stage give-ups are different
    # decisions (the issue's own review loop IS exhausted; auto_loop is
    # off) and must not borrow this exemption.
    assert not is_review_fix_budget_stop_reason(
        "review requested changes and the fix loop is exhausted\n"
        "   (5 rounds, cap 5)."
    )
    assert not is_review_fix_budget_stop_reason(
        "review requested changes but pipeline.auto_loop is OFF — the "
        "review→fix path is switched off in coordinator.yml"
    )
    assert not is_review_fix_budget_stop_reason("")
    assert not is_review_fix_budget_stop_reason(None)


def test_is_review_fix_budget_stop_reason_survives_the_backoff_rewrite():
    """The tick that actually relaunches is a LATER one than the death
    (#2273 paces every relaunch behind a post-death backoff), so the text
    this predicate is asked about there is the row's persisted
    `last_reason` — which `_augment_backoff_reason` has reduced to the
    first line of the original cause plus a fresh backoff sentence. A
    predicate that needed the message's second-line "is NOT exhausted"
    clause read False on exactly that tick, so the relaunch was budgeted
    with the lifetime remainder (0) and died without dispatching
    anything. Built through the real `_augment_backoff_reason` rather
    than a hand-written approximation of its output, so the two cannot
    drift apart.
    """
    from coord.drive_queue import (
        _augment_backoff_reason,
        is_review_fix_budget_stop_reason,
    )

    death = (
        "drive exited for claude-coordinator#1650 (exit_code=1): review "
        "requested changes after 2 fix round(s) this drive — stopping.\n"
        "   (review iteration 1/5 is NOT exhausted; this drive's own "
        "--max-fix-rounds is.)\n"
        "   Findings: coord log rev1"
    )
    stored = _augment_backoff_reason(
        f"{death} (attempt 1/2) — requeued at position 0",
        "retry backoff: the previous attempt failed 0s ago, next attempt "
        "permitted in 60s",
    )
    # The clause the predicate used to require really is gone by then.
    assert "is NOT exhausted" not in stored
    assert is_review_fix_budget_stop_reason(stored)


def _launch_argv_config(tmp_path: Path) -> Path:
    """A minimal real `coordinator.yml` for the `_launch_argv` tests below.

    They must hand `_launch_argv` an EXPLICIT config path: `None` resolves
    to ``$HOME/.coord/coordinator.yml``, so a unit test passing `None`
    reads (or fails to read) whatever the machine it runs on happens to
    have — green on a coordinator host, red in a thin-client ``$HOME``
    with no `coordinator.yml` at all, which is what
    `scripts/run_tests_in_populated_home.sh` synthesizes and what every
    fleet client really looks like. This file names no `pipeline:` block,
    so `pipeline.max_fix_rounds` is the built-in default and the entry's
    own `max_fix_rounds` override is what decides the figure under test.
    """
    path = tmp_path / "coordinator.yml"
    path.write_text(
        "repos:\n"
        f"  - name: {REPO}\n"
        f"    github: john/{REPO}\n"
        "    default_branch: main\n"
        "machines:\n"
        "  - name: dellserver\n"
        "    host: dellserver\n"
        f"    repos: [{REPO}]\n"
    )
    return path


def test_launch_argv_widens_back_to_the_per_drive_figure_for_a_review_fix_budget_stop(
    tmp_path: Path,
):
    """#4117: the #2972 ceiling CHECK is only half of what blocked the
    quadraui#2870 incident — `_reconcile_running`'s exemption above makes
    the row fall through to `retry` rather than `exhausted`, but the
    relaunch's own `coord drive --tmux --max-fix-rounds` argv is built by
    `coord.commands.drive_queue._launch_argv`, a SEPARATE function that
    narrows the figure via `remaining_fix_rounds` — the exact same lifetime
    budget the ceiling check just exempted. Walking the issue's own numbers
    (`max_fix_rounds=2`, `work_leg_count=3`, `legs_at_enqueue=0`):
    `remaining_fix_rounds` = `2 - (3-0-1)` = 0, so without `own_reason`
    threaded through too, this relaunch would still be launched with
    `--max-fix-rounds 0` and die immediately on `coord drive`'s own ceiling
    check — zero fix legs dispatched, despite the #4117 exemption firing.
    Passing the review-fix-budget-stop `own_reason` through must instead
    widen the figure back to `effective_max_fix_rounds`'s plain per-drive
    allowance (2), the "fresh per-drive allowance" the exemption's own
    reason text promises."""
    from coord.commands.drive_queue import _launch_argv

    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=1): review requested changes "
        "after 2 fix round(s) this drive — stopping.\n"
        "   (review iteration 1/5 is NOT exhausted; this drive's own "
        "--max-fix-rounds is.)"
    )
    row = entry(1650, max_fix_rounds=2)
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=3)

    argv = _launch_argv(row, _launch_argv_config(tmp_path), facts, own_reason)
    assert "--max-fix-rounds" in argv
    assert argv[argv.index("--max-fix-rounds") + 1] == "2"


def test_launch_argv_still_narrows_for_an_ordinary_death_at_the_same_leg_count(
    tmp_path: Path,
):
    """Same entry/facts as above, but `own_reason` names an UNRELATED death
    (or is absent) — the #4117 widening must not leak into the ordinary
    #2972 narrowing path, which `remaining_fix_rounds` still computes as 0
    for this leg count."""
    from coord.commands.drive_queue import _launch_argv

    row = entry(1650, max_fix_rounds=2)
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=3)
    config_path = _launch_argv_config(tmp_path)

    argv = _launch_argv(row, config_path, facts, "some other death, no marker at all")
    assert argv[argv.index("--max-fix-rounds") + 1] == "0"

    argv_no_reason = _launch_argv(row, config_path, facts, None)
    assert argv_no_reason[argv_no_reason.index("--max-fix-rounds") + 1] == "0"


def test_the_fix_round_config_peek_fails_soft_on_an_unresolvable_config(
    tmp_path: Path,
):
    """The `--max-fix-rounds` figure both `_launch_argv` and the tick's
    `plan_tick` call read their config default from is an ADVISORY peek:
    it must degrade to `None` (built-in default) when the config cannot be
    resolved at all, never take the tick down with it.

    `_load_config` reports an unresolvable config as `click.echo` +
    `sys.exit(2)`, and `SystemExit` is a `BaseException` — it escapes an
    `except Exception`. So a peek routed through that wrapper killed the
    launch path outright on any machine whose config does not resolve: a
    thin client with no `~/.coord/coordinator.yml`, exactly the shape
    `scripts/run_tests_in_populated_home.sh` synthesizes. Pinned on both
    halves: the peek returning `None`, and `_launch_argv` still producing
    a launchable argv (with the entry's own per-drive figure) over the
    same unresolvable path.
    """
    from coord.commands.drive_queue import (
        _launch_argv,
        _pipeline_max_fix_rounds_default,
    )

    missing = tmp_path / "definitely-absent" / "coordinator.yml"
    assert _pipeline_max_fix_rounds_default(missing) is None

    row = entry(1650, max_fix_rounds=2)
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=1)
    argv = _launch_argv(row, missing, facts, None)
    assert argv[argv.index("--max-fix-rounds") + 1] == "2"


def test_the_daemon_host_shape_never_exempts_the_ceiling_without_a_live_override():
    """Review finding (fix round 1): on the daemon host `facts.
    merge_gate_status` is ALWAYS `""` — `BoardFetcher._fetch_local()` never
    populates `merge_plan` at all — so the ORIGINAL #3577 patch's exemption
    (gated solely on `facts.merge_gate_status == PLAN_READY`) could never
    fire there, even for the exact vimcode#1703/PR#1714 shape it was written
    to close. This pins that gap: the SAME work-leg count and merge-gate
    death as test_a_merge_stage_exit_with_a_clear_gate_is_exempt_from_the_
    ceiling above, but with `merge_gate_status=""` (the daemon-host reading)
    and NO `live_running_merge_gate` override — the ceiling still fires."""
    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=1): merge attempted 3 times "
        "without landing."
    )
    facts = IssueFacts(
        known=True,
        issue_state="open",
        work_leg_count=4,
        merge_gate_status="",
    )
    view = BoardView(issues={key: facts})
    plan = plan_tick(
        [_dead_running_entry(max_fix_rounds=2, attempts=0)],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "exhausted"
    assert "fix-round ceiling" in reconcile.reason
    assert "(#2972)" in reconcile.reason
    assert len(plan.blocked) == 1


def test_a_live_running_merge_gate_override_exempts_the_ceiling_on_the_daemon_host_shape():
    """The actual fix (#3577 fix round 1): with the SAME daemon-host shape
    as test_the_daemon_host_shape_never_exempts_the_ceiling_without_a_live_
    override (``merge_gate_status=""``), a `live_running_merge_gate`
    override confirming `PLAN_READY` for this entry — exactly what
    `coord.commands.drive_queue._fetch_live_running_merge_gate`'s bounded,
    THIS-tick `entry_gate_status` re-derivation would hand `plan_tick` in
    production — IS enough to exempt the ceiling. This is the evidence the
    exemption is actually reachable on the one host `coord drive-queue
    tick` ever runs on, not just in a test that hands `IssueFacts` a
    pre-populated `merge_plan` reading no production caller ever builds.
    The exemption fast-tracks straight to `merge_only` — see
    test_a_merge_stage_exit_with_a_clear_gate_is_exempt_from_the_ceiling —
    rather than falling through to `retry`."""
    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=1): merge attempted 3 times "
        "without landing."
    )
    facts = IssueFacts(
        known=True,
        issue_state="open",
        work_leg_count=4,
        merge_gate_status="",
    )
    view = BoardView(issues={key: facts})
    dead = _dead_running_entry(max_fix_rounds=2, attempts=0)
    plan = plan_tick(
        [dead],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
        live_running_merge_gate={key: False},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "merge_only"
    assert own_reason in reconcile.reason
    assert "fix-round ceiling" not in reconcile.reason
    assert "(#2972)" not in reconcile.reason
    assert len(plan.blocked) == 0
    assert plan.merge_only == (dead,)


def test_a_live_running_merge_gate_override_confirming_still_blocked_keeps_the_ceiling():
    """The inverse: a `live_running_merge_gate` override confirming the
    gate is STILL shut (``True``) must not be mistaken for an exemption —
    only a confirmed-`False` (PLAN_READY) reading exempts the ceiling. Also
    pins that the live override's reason surfaces in the ceiling's own
    message for operator visibility."""
    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=1): merge attempted 3 times "
        "without landing."
    )
    facts = IssueFacts(
        known=True,
        issue_state="open",
        work_leg_count=4,
        merge_gate_status="",
    )
    view = BoardView(issues={key: facts})
    plan = plan_tick(
        [_dead_running_entry(max_fix_rounds=2, attempts=0)],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
        live_running_merge_gate={key: True},
        live_running_merge_gate_reason={key: "review not approved"},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "exhausted"
    assert "fix-round ceiling" in reconcile.reason
    assert "(#2972)" in reconcile.reason
    assert "review not approved" in reconcile.reason
    assert len(plan.blocked) == 1


# ── #3786: fast-track an approved+green merge-stage exit ahead of new work ──


def test_a_merge_stage_exit_with_a_clear_gate_is_attempted_the_same_tick_new_work_launches():
    """The issue's own acceptance criterion: an approved+green PR merges
    before the queue dispatches unrelated new work that could move its
    base. A merge-gate-clear `running` exit (position 1650) and a brand
    new `waiting` entry at a LOWER position (100, so the ordinary
    one-launch-per-tick walk would pick it first) land in the SAME
    `plan_tick`. The dead entry never enters that walk at all: it is
    attempted via `coord merge --only` (`plan.merge_only`) on THIS tick,
    independent of capacity and the launch walk's own selection of the
    new entry."""
    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=1): merge attempted 3 times "
        "without landing."
    )
    facts = IssueFacts(
        known=True,
        issue_state="open",
        work_leg_count=4,
        merge_gate_status="READY",
    )
    view = BoardView(issues={key: facts, entry_key(REPO, 100): IssueFacts(known=True)})
    dead = _dead_running_entry(max_fix_rounds=2, attempts=0)
    new_work = entry(100, position=100)
    plan = plan_tick(
        [dead, new_work],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
    )
    assert plan.merge_only == (dead,)
    assert plan.launch is not None and plan.launch.issue == 100


def test_a_running_origin_merge_only_fast_path_that_never_lands_still_hits_the_oscillating_ceiling():
    """The failing side of the fast path: the gate reads clear every single
    tick, but `coord merge --only` never actually lands it (base drift, a
    conflict) — so `_run_merge_only_candidates`'s fallback bumps `resumes`
    on this running-origin row each time, exactly like a `blocked`-origin
    one. This drives that counter across `MAX_BLOCKED_RESUMES` ticks by
    hand (the counter the real fallback bumps) to confirm the ceiling
    added above is actually reachable — not permanently dead code — for an
    entry that only ever enters the `merge_only` branch, never the ordinary
    `retry`/attempts-based one."""
    from coord.drive_queue import MAX_BLOCKED_RESUMES

    key = entry_key(REPO, 1650)
    own_reason = (
        f"drive exited for {key} (exit_code=1): merge attempted 3 times "
        "without landing."
    )
    facts = IssueFacts(
        known=True,
        issue_state="open",
        work_leg_count=4,
        merge_gate_status="READY",
    )
    view = BoardView(issues={key: facts})

    for resumes in range(MAX_BLOCKED_RESUMES):
        dead = entry(
            1650,
            state=STATE_RUNNING,
            attempts=0,
            resumes=resumes,
            max_fix_rounds=2,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
        plan = plan_tick(
            [dead],
            view,
            capacity=1,
            now=NOW,
            fix_round_config_default=None,
            exit_reasons={key: own_reason},
        )
        reconcile = plan.reconciles[0]
        assert reconcile.outcome == "merge_only", (resumes, reconcile.outcome)
        assert plan.merge_only == (dead,)
        assert len(plan.blocked) == 0

    # One more failed landing attempt bumps `resumes` to the ceiling itself
    # (the fallback's own `target.resumes + 1`) — the NEXT tick must stop
    # offering `merge_only` and block instead, rather than relaunching the
    # fast path forever against a PR that can't actually land.
    dead_at_ceiling = entry(
        1650,
        state=STATE_RUNNING,
        attempts=0,
        resumes=MAX_BLOCKED_RESUMES,
        max_fix_rounds=2,
        launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
    )
    plan = plan_tick(
        [dead_at_ceiling],
        view,
        capacity=1,
        now=NOW,
        fix_round_config_default=None,
        exit_reasons={key: own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "oscillating"
    assert str(MAX_BLOCKED_RESUMES) in reconcile.reason
    assert plan.merge_only == ()
    assert len(plan.blocked) == 1
    assert plan.blocked[0].updates["state"] == STATE_BLOCKED


def test_the_fix_round_ceiling_reads_pipeline_max_fix_rounds_when_the_entry_has_no_override():
    """`fix_round_config_default` (the shell's `pipeline.max_fix_rounds`
    read) resolves the SAME way `effective_max_fix_rounds` always has — an
    entry with no override and a fleet default of 1 has a 2-leg budget."""
    facts = IssueFacts(known=True, issue_state="open", work_leg_count=2)
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    e = entry(
        1650,
        state=STATE_RUNNING,
        launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
    )
    plan = plan_tick([e], view, capacity=1, now=NOW, fix_round_config_default=1)
    assert plan.reconciles[0].outcome == "exhausted"
    assert "budget of 2" in plan.blocked[0].reason


def test_a_relaunched_entry_never_exceeds_its_total_fix_round_budget():
    """The issue's own acceptance criterion: an entry with `max_fix_rounds=2`
    (budget 3) that is relaunched twice runs AT MOST 3 work legs total —
    simulated as three successive tick/death cycles, each seeing one more
    board-confirmed leg than the last.

    `max_attempts` is generous (5) here so the ordinary attempts ceiling
    never interferes — this test is isolating the SEPARATE #2972 budget, not
    re-testing #2273's attempts machinery.
    """
    key = entry_key(REPO, 1650)
    attempts_spent = 0
    retries = 0
    outcome = None
    for legs_so_far in (1, 2, 3):
        facts = IssueFacts(known=True, issue_state="open", work_leg_count=legs_so_far)
        view = BoardView(issues={key: facts})
        e = _dead_running_entry(attempts=attempts_spent)
        plan = plan_tick([e], view, capacity=1, now=NOW, max_attempts=5)
        outcome = plan.reconciles[0].outcome
        if outcome == "retry":
            retries += 1
            attempts_spent = plan.reconciles[0].updates["attempts"]
        else:
            break
    # Two legitimate relaunches (legs_so_far=1 and 2), then the third death —
    # now sitting at the full 3-leg budget — blocks instead of relaunching a
    # fourth time.
    assert retries == 2
    assert outcome == "exhausted"
    assert plan.blocked[0].updates["state"] == STATE_BLOCKED


# ── plan_tick: the launch decision ───────────────────────────────────────────


def test_first_eligible_wins_the_head_is_not_special():
    entries = [
        entry(1650, position=0, after=("quadraui#302",)),
        entry(1654, position=1),
    ]
    plan = plan_tick(entries, board(open_=(302,)), capacity=1)
    assert plan.launch is not None
    assert plan.launch.issue == 1654


def test_a_deferred_entry_keeps_its_position_and_counts_a_deferral():
    entries = [
        entry(1650, position=0, after=(entry_key(REPO, 1),), deferrals=3),
        entry(1654, position=1),
    ]
    plan = plan_tick(entries, board(open_=(1,)), capacity=1)
    assert [d.key for d in plan.deferrals] == [entry_key(REPO, 1650)]
    updates = plan.deferrals[0].updates
    assert updates["deferrals"] == 4
    assert "position" not in updates  # deferral never reorders (#1750 design note)
    assert "1" in updates["last_reason"]


def test_a_merged_prereq_satisfies_and_so_does_a_closed_issue():
    merged_dep = plan_tick(
        [entry(1654, after=(entry_key(REPO, 1650),))], board(merged=(1650,)), capacity=1
    )
    closed_dep = plan_tick(
        [entry(1654, after=(entry_key(REPO, 1650),))], board(closed=(1650,)), capacity=1
    )
    assert merged_dep.launch is not None
    assert closed_dep.launch is not None


class TestReleaseGatedUpstreamGap:
    """#4346: an `after=` edge auto-filed from a `BLOCKED_ON_UPSTREAM`
    marker must not read a closed/merged dep as satisfying it — the
    quadrafiles#149 incident, where quadraui#3295 closed the moment its PR
    merged to `develop`, 9 commits ahead of quadraui's last PyPI release,
    and the generic `facts.landed` auto-resume (#2362) re-dispatched the
    dependent anyway."""

    def test_a_release_gated_dep_blocks_even_when_closed(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.drive_queue.is_release_gated_upstream_gap",
            lambda entry_repo, entry_issue, dep: True,
        )
        plan = plan_tick(
            [entry(1654, after=(entry_key(REPO, 1650),))], board(closed=(1650,)), capacity=1,
        )
        assert plan.launch is None
        assert [b.key for b in plan.blocked] == [entry_key(REPO, 1654)]
        assert "BLOCKED_ON_UPSTREAM" in plan.blocked[0].reason
        assert "release" in plan.blocked[0].reason

    def test_a_release_gated_dep_blocks_even_when_its_own_queue_row_reads_done(
        self, monkeypatch,
    ) -> None:
        """Same gate, reached via the #2715 `dep_state in STATE_DONE_LIKE`
        branch instead of the `facts.landed` one — the dep's OWN row landed
        through this SAME coordinator's merge queue (quadraui is a managed
        repo), which is exactly as much a close/merge witness as the board
        cache, never a release one."""
        monkeypatch.setattr(
            "coord.drive_queue.is_release_gated_upstream_gap",
            lambda entry_repo, entry_issue, dep: True,
        )
        dep_key = entry_key(REPO, 1650)
        entries = [
            entry(1650, position=0, state=STATE_DONE),
            entry(1654, position=1, after=(dep_key,), state=STATE_WAITING),
        ]
        plan = plan_tick(entries, board(), capacity=2)
        assert plan.launch is None
        assert [b.key for b in plan.blocked] == [entry_key(REPO, 1654)]

    def test_a_release_gated_dep_blocks_even_via_a_live_terminal_recheck(
        self, monkeypatch,
    ) -> None:
        """Same gate, reached via #2602's `live_prereq_terminal` recovery
        signal instead of the cached board — the exact race this gate must
        survive: the dep has JUST closed/merged and the board cache has not
        caught up, which is precisely when an un-gated live recheck would
        otherwise resume the dependent before an operator ever sees the
        release question."""
        monkeypatch.setattr(
            "coord.drive_queue.is_release_gated_upstream_gap",
            lambda entry_repo, entry_issue, dep: True,
        )
        dep_key = entry_key(REPO, 1650)
        entries = [entry(1654, after=(dep_key,))]
        plan = plan_tick(
            entries, board(), capacity=1, live_prereq_terminal={dep_key: True},
        )
        assert plan.launch is None
        assert [b.key for b in plan.blocked] == [entry_key(REPO, 1654)]
        assert "BLOCKED_ON_UPSTREAM" in plan.blocked[0].reason

    def test_a_release_gated_dep_blocks_even_with_a_mark_done_live_truth(
        self, monkeypatch,
    ) -> None:
        """Same gate, reached via a `MARK_DONE` live `EntryTruth` — a richer
        live read than `facts.landed`/`STATE_DONE_LIKE`, but still only a
        close/merge witness for a release-gated dep, never a release one."""
        monkeypatch.setattr(
            "coord.drive_queue.is_release_gated_upstream_gap",
            lambda entry_repo, entry_issue, dep: True,
        )
        dep_key = entry_key(REPO, 1650)
        entries = [entry(1654, after=(dep_key,))]
        plan = plan_tick(
            entries, board(), capacity=1,
            prereq_truth={
                dep_key: EntryTruth(
                    repo_name=REPO,
                    issue_number=1650,
                    next_action=NEXT_ACTION_MARK_DONE,
                ),
            },
        )
        assert plan.launch is None
        assert [b.key for b in plan.blocked] == [entry_key(REPO, 1654)]
        assert "BLOCKED_ON_UPSTREAM" in plan.blocked[0].reason

    def test_a_non_gated_dep_is_unaffected(self, monkeypatch) -> None:
        """The overwhelming common case — a plain operator/epic `after=`
        edge — must launch exactly as before: the gate is a no-op unless
        `is_release_gated_upstream_gap` says otherwise."""
        monkeypatch.setattr(
            "coord.drive_queue.is_release_gated_upstream_gap",
            lambda entry_repo, entry_issue, dep: False,
        )
        plan = plan_tick(
            [entry(1654, after=(entry_key(REPO, 1650),))], board(closed=(1650,)), capacity=1,
        )
        assert plan.launch is not None and plan.launch.issue == 1654

    def test_diagnose_blocked_after_keeps_a_release_gated_dep_unsatisfied(
        self, monkeypatch,
    ) -> None:
        """#2183 rendering must agree with the live verdict: a release-gated
        dep that merely closed stays in `unsatisfied`, it does not silently
        drop out just because `facts.landed` reads true."""
        monkeypatch.setattr(
            "coord.drive_queue.is_release_gated_upstream_gap",
            lambda entry_repo, entry_issue, dep: True,
        )
        dep_key = entry_key(REPO, 1650)
        diagnosis = diagnose_blocked_after(
            entry(1654, after=(dep_key,)), board(closed=(1650,)), {}, {},
        )
        assert dep_key in diagnosis.unsatisfied
        assert diagnosis.unsatisfiable is True

    def test_diagnose_blocked_after_keeps_a_release_gated_dep_unsatisfied_via_live_terminal(
        self, monkeypatch,
    ) -> None:
        """Same #2183 rendering agreement, but via the `live_prereq_terminal`
        signal instead of `facts.landed` — `_dep_landed` must gate on every
        signal that would otherwise read the dep as satisfied, not just the
        board-cache ones."""
        monkeypatch.setattr(
            "coord.drive_queue.is_release_gated_upstream_gap",
            lambda entry_repo, entry_issue, dep: True,
        )
        dep_key = entry_key(REPO, 1650)
        diagnosis = diagnose_blocked_after(
            entry(1654, after=(dep_key,)), board(), {}, {},
            live_prereq_terminal={dep_key: True},
        )
        assert dep_key in diagnosis.unsatisfied
        assert diagnosis.unsatisfiable is True


# Captured at collection time, before conftest's autouse
# `_no_real_release_dependencies` stubs the module attribute out per test.
from coord.drive_queue import _release_dependencies as _real_release_dependencies  # noqa: E402

_RELEASE_DEPS_CONFIG = """\
repos:
  - name: quadrafiles
    github: acme/quadrafiles
    release_dependencies: [quadraui]
  - name: quadraui
    github: acme/quadraui
  - name: vimcode
    github: acme/vimcode
    depends_on: [quadraui]

machines:
  - name: laptop
    host: laptop.tailnet
    capabilities: [python]
    repos: [quadrafiles, quadraui, vimcode]
"""


class TestConfiguredReleaseDependencies:
    """#4346: a repo's configured `release_dependencies` gates EVERY
    `after=` edge into those repos, however the edge was added — the
    incident's own quadrafiles#149 after=quadraui#3295 edge was chained by
    hand, so the auto-filed-gap ledger check alone never saw it. Runs the
    real config path end to end: nothing in this class stubs
    `is_release_gated_upstream_gap`."""

    @pytest.fixture(autouse=True)
    def _real_config(self, monkeypatch, tmp_path):
        import coord.drive_queue as dq  # noqa: PLC0415

        path = tmp_path / "coordinator.yml"
        path.write_text(_RELEASE_DEPS_CONFIG)
        monkeypatch.setenv("COORD_CONFIG", str(path))
        monkeypatch.setattr(dq, "_release_dependencies", _real_release_dependencies)
        monkeypatch.setattr(dq, "_RELEASE_DEPS_CACHE", {})
        # No auto-filed gap anywhere: only the config relationship can gate.
        monkeypatch.setattr(
            "coord.upstream_gaps.is_upstream_gap_prereq", lambda *a, **k: False,
        )

    @staticmethod
    def _closed(key: str) -> BoardView:
        return BoardView(issues={key: IssueFacts(known=True, issue_state="closed")})

    def test_a_hand_chained_edge_into_a_release_dependency_blocks_on_close(self) -> None:
        dep_key = "quadraui#3295"
        plan = plan_tick(
            [QueueEntry(repo="quadrafiles", issue=149, position=0, after=(dep_key,))],
            self._closed(dep_key),
            capacity=1,
        )
        assert plan.launch is None
        assert [b.key for b in plan.blocked] == ["quadrafiles#149"]
        assert "release_dependencies" in plan.blocked[0].reason
        assert dep_key in plan.blocked[0].reason

    def test_a_live_terminal_recheck_into_a_release_dependency_still_blocks(self) -> None:
        dep_key = "quadraui#3295"
        plan = plan_tick(
            [QueueEntry(repo="quadrafiles", issue=149, position=0, after=(dep_key,))],
            BoardView(),
            capacity=1,
            live_prereq_terminal={dep_key: True},
        )
        assert plan.launch is None
        assert [b.key for b in plan.blocked] == ["quadrafiles#149"]

    def test_a_source_dependency_still_resumes_on_close(self) -> None:
        """`depends_on` (a source/git-rev consumer, e.g. vimcode) is NOT a
        release dependency: its edge resumes on close exactly as before."""
        dep_key = "quadraui#3295"
        plan = plan_tick(
            [QueueEntry(repo="vimcode", issue=7, position=0, after=(dep_key,))],
            self._closed(dep_key),
            capacity=1,
        )
        assert plan.launch is not None and plan.launch.issue == 7

    def test_a_same_repo_edge_is_never_release_gated(self) -> None:
        dep_key = "quadrafiles#148"
        plan = plan_tick(
            [QueueEntry(repo="quadrafiles", issue=149, position=0, after=(dep_key,))],
            self._closed(dep_key),
            capacity=1,
        )
        assert plan.launch is not None and plan.launch.issue == 149

    def test_seam_answers_from_config(self) -> None:
        from coord.drive_queue import is_release_gated_upstream_gap  # noqa: PLC0415

        assert is_release_gated_upstream_gap("quadrafiles", 149, "quadraui#3295") is True
        assert is_release_gated_upstream_gap("vimcode", 7, "quadraui#3295") is False
        assert is_release_gated_upstream_gap("quadrafiles", 149, "vimcode#1") is False

    def test_an_unloadable_config_declares_nothing(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setenv("COORD_CONFIG", str(tmp_path / "missing.yml"))
        assert _real_release_dependencies("quadrafiles") == frozenset()


def test_an_unknown_prereq_is_unsatisfiable_and_does_not_consume_an_attempt():
    entries = [entry(1654, after=("ghost#99",))]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.launch is None
    assert [b.key for b in plan.blocked] == [entry_key(REPO, 1654)]
    updates = plan.blocked[0].updates
    assert updates["state"] == STATE_BLOCKED
    assert "attempts" not in updates
    assert "ghost#99" in updates["last_reason"]


def test_a_live_confirmed_terminal_prereq_satisfies_even_when_the_board_is_unknown():
    """#2602 recovery half: the cached board has no row at all for the dep
    (the exact "unknown issue" shape that used to permanently block, e.g. a
    pre-req that just merged/closed faster than the periodic `/board` build
    could catch up) — but this tick's live re-check
    (`coord.commands.drive_queue._fetch_live_prereq_terminal`) confirms it
    already landed. That must read as satisfied, not blocked."""
    entries = [entry(1654, after=("ghost#99",))]
    plan = plan_tick(
        entries, board(), capacity=1, live_prereq_terminal={"ghost#99": True}
    )
    assert plan.launch is not None
    assert plan.launch.issue == 1654
    assert plan.blocked == ()


def test_a_prereq_queued_but_blocked_is_unsatisfiable():
    entries = [
        entry(1650, position=0, state=STATE_BLOCKED),
        entry(1654, position=1, after=(entry_key(REPO, 1650),)),
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.launch is None
    assert [b.key for b in plan.blocked] == [entry_key(REPO, 1654)]
    assert "never satisfy" in plan.blocked[0].reason


def test_a_prereq_with_live_work_but_no_issue_row_defers_rather_than_blocks():
    # The standalone `serialize_board` payload ships assignments only, so the
    # daemon host sees no `issues` rows — an in-flight pre-req must still read
    # as "not yet", not as "unknown".
    entries = [entry(1654, after=(entry_key(REPO, 1650),))]
    plan = plan_tick(entries, board(active=(1650,)), capacity=1)
    assert plan.launch is None
    assert plan.blocked == ()
    assert "work in flight" in plan.deferrals[0].reason


def test_a_cycle_discovered_at_tick_time_blocks_every_member():
    entries = [
        entry(1650, position=0, after=(entry_key(REPO, 1654),)),
        entry(1654, position=1, after=(entry_key(REPO, 1650),)),
    ]
    plan = plan_tick(entries, board(), capacity=2)
    assert plan.launch is None
    assert {b.key for b in plan.blocked} == {
        entry_key(REPO, 1650),
        entry_key(REPO, 1654),
    }
    assert all("cycle" in b.reason for b in plan.blocked)


def test_nothing_eligible_records_exactly_one_queue_level_alert():
    entries = [
        entry(1650, position=0, after=("ghost#1",)),
        entry(1654, position=1, after=("ghost#2",)),
    ]
    plan = plan_tick(entries, board(), capacity=2)
    assert plan.launch is None
    assert plan.alert is not None
    assert "nothing eligible" in plan.alert.reason
    assert len(plan.alert.details) == 2


def test_an_empty_queue_raises_no_alert():
    assert plan_tick([], board(), capacity=1).alert is None


def test_terminal_entries_are_neither_launched_nor_alerted_on():
    entries = [entry(1650, state=STATE_DONE), entry(1654, state=STATE_BLOCKED)]
    plan = plan_tick(entries, board(), capacity=2)
    assert plan.launch is None
    assert plan.alert is None
    assert plan.writes() == []


# ── plan_tick: capacity ──────────────────────────────────────────────────────


def test_a_live_session_occupies_a_slot_and_blocks_the_launch():
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        entry(1654, position=1),
    ]
    plan = plan_tick(entries, board(sessions=(1650,), active=(1650,)), capacity=1)
    assert plan.occupied == 1
    assert plan.launch is None
    assert plan.alert is None  # at capacity is the queue working, not a problem


def test_a_deadline_expired_drive_still_occupies_a_slot():
    # #1660 / the 2026-08-01 incident: `coord drive` returned EXIT_DEADLINE, so
    # the tmux session is gone — but the worker, test and review are still
    # running on the fleet. Counting this as free is how a sequential batch
    # became concurrent.
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        entry(1654, position=1),
    ]
    plan = plan_tick(entries, board(active=(1650,)), capacity=1)
    assert plan.occupied == 1
    assert plan.launch is None
    assert [r.outcome for r in plan.reconciles] == ["held"]
    # The row stays `running` — nothing relaunches it while its work is live.
    assert "state" not in plan.reconciles[0].updates


def test_capacity_above_one_launches_while_another_drive_runs():
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        entry(1654, position=1),
    ]
    # Both entries are the SAME repo, so #1972's per-repo ceiling has to be
    # raised for the global ceiling to be the thing under test here — with the
    # default of 1 this queue deliberately defers (the test right below).
    plan = plan_tick(
        entries, board(sessions=(1650,)), capacity=2, max_parallel_per_repo=2
    )
    assert plan.occupied == 1
    assert plan.launch is not None and plan.launch.issue == 1654


def test_only_one_entry_launches_per_tick():
    entries = [entry(1650, position=0), entry(1654, position=1)]
    plan = plan_tick(entries, board(), capacity=5)
    assert plan.launch is not None and plan.launch.issue == 1650
    # #3461: the OTHER row is never launched, retried, or escalated — but its
    # `last_reason` (previously "", never set) does refresh, so the report
    # cell it feeds does not stay blank/stale for as long as this entry sits
    # behind its own repo's in-flight slot.
    assert len(plan.writes()) == 1
    key, updates = plan.writes()[0]
    assert key == entry_key(REPO, 1654)
    assert updates == {"last_reason": plan.deferrals[0].reason}


def test_entries_after_the_launch_are_reported_but_never_counted():
    entries = [
        entry(1650, position=0),
        entry(1654, position=1, after=(entry_key(REPO, 1650),), deferrals=0),
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.launch is not None and plan.launch.issue == 1650
    assert [d.key for d in plan.deferrals] == [entry_key(REPO, 1654)]
    assert plan.deferrals[0].counted is False
    # #3461: `counted` staying `False` means no attempt is spent and no
    # `deferrals` bump — but the TEXT still refreshes (from "" to the fresh
    # "waiting on ..." reading), so `writes()` is no longer empty even though
    # this tick launched exactly one row.
    assert plan.deferrals[0].updates == {"last_reason": plan.deferrals[0].reason}
    assert plan.writes() == [
        (entry_key(REPO, 1654), {"last_reason": plan.deferrals[0].reason})
    ]
    text = "\n".join(render_plan(plan))
    assert f"defer {entry_key(REPO, 1654)}" in text
    assert entry_key(REPO, 1650) in text
    assert "not reached this tick" in text


# ── plan_tick: the per-repo ceiling (#1972) ─────────────────────────────────
#
# Per-repo serialisation, cross-repo parallelism. The hazard that forced
# serialisation is intra-repo (a merge stales the Test verdicts of the other
# queued branches in THAT repo), so repo is the axis along which extra
# parallelism is safe. Before this, `--max-parallel` was one global counter:
# capacity 3 with a 39-entry claude-coordinator queue would launch the two
# entries most likely to stale each other and never reach the quadraui entry
# that could have run for free.


def cross_repo_board(
    *,
    open_: tuple[str, ...] = (),
    sessions: tuple[str, ...] = (),
    active: tuple[str, ...] = (),
) -> BoardView:
    """A board keyed by fully-qualified ``repo#N``, for the multi-repo tests.

    The module-level ``board()`` helper hardcodes ``REPO``, which is exactly
    the single-repo assumption #1972 exists to break.
    """
    facts = {
        key: IssueFacts(
            known=True,
            issue_state="open",
            active_work=key in active,
        )
        for key in {*open_, *active, *sessions}
    }
    return BoardView(issues=facts, live_sessions=frozenset(sessions))


def other(issue: int, repo: str, position: int, **kw) -> QueueEntry:
    return QueueEntry(repo=repo, issue=issue, position=position, **kw)


def test_a_second_repo_rides_alongside_an_in_progress_repo():
    """#1972's headline scenario, asserted end to end.

    Capacity 3. Position 0 is a claude-coordinator drive in progress;
    positions 1..38 are claude-coordinator and blocked BY DESIGN; position 39
    is quadraui. The tick must launch the quadraui entry — the walk already
    skips deferred entries, so all this needs is for the same-repo entries to
    actually defer.
    """
    entries = [entry(1650, position=0, state=STATE_RUNNING)]
    entries += [entry(1700 + i, position=i + 1) for i in range(38)]
    entries.append(other(302, "quadraui", position=39))
    board_view = cross_repo_board(
        sessions=(entry_key(REPO, 1650),),
        active=(entry_key(REPO, 1650),),
        open_=tuple(entry_key(REPO, 1700 + i) for i in range(38))
        + ("quadraui#302",),
    )

    plan = plan_tick(entries, board_view, capacity=3)

    assert plan.launch is not None
    assert plan.launch.key == "quadraui#302"
    assert plan.occupied == 1
    assert plan.repo_occupied == {REPO: 1}


def test_same_repo_entries_defer_rather_than_block():
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        entry(1654, position=1, deferrals=2),
        other(302, "quadraui", position=2),
    ]
    plan = plan_tick(
        entries,
        cross_repo_board(
            sessions=(entry_key(REPO, 1650),),
            open_=(entry_key(REPO, 1654), "quadraui#302"),
        ),
        capacity=3,
    )
    assert plan.launch is not None and plan.launch.key == "quadraui#302"
    assert plan.blocked == ()  # a defer, never a block
    deferral = next(d for d in plan.deferrals if d.key == entry_key(REPO, 1654))
    assert deferral.repo_limited is True
    # Position untouched, no attempt consumed — only the deferral counter and
    # the reason an operator reads in `coord drive-queue list` move.
    assert set(deferral.updates) == {"deferrals", "last_reason"}
    assert deferral.updates["deferrals"] == 3
    assert "at its limit (1/1)" in deferral.reason


def test_the_per_repo_ceiling_is_configurable():
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        entry(1654, position=1),
    ]
    board_view = cross_repo_board(
        sessions=(entry_key(REPO, 1650),), open_=(entry_key(REPO, 1654),)
    )
    assert plan_tick(entries, board_view, capacity=3).launch is None
    raised = plan_tick(entries, board_view, capacity=3, max_parallel_per_repo=2)
    assert raised.launch is not None and raised.launch.issue == 1654
    # 0 disables the ceiling entirely — one global counter, as before #1972.
    off = plan_tick(entries, board_view, capacity=3, max_parallel_per_repo=0)
    assert off.launch is not None and off.launch.issue == 1654


def test_the_global_ceiling_still_wins_over_a_repo_with_headroom():
    """Both apply, GLOBAL first — a full fleet launches nothing, any repo."""
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        other(302, "quadraui", position=1),
    ]
    plan = plan_tick(
        entries,
        cross_repo_board(
            sessions=(entry_key(REPO, 1650),), open_=("quadraui#302",)
        ),
        capacity=1,
    )
    assert plan.launch is None
    assert plan.deferrals == ()  # the walk never ran; at capacity is not a defer


def test_a_repo_limited_queue_is_saturated_not_stalled():
    """No queue-level alert: this is the queue working, like at-capacity."""
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        entry(1654, position=1),
    ]
    plan = plan_tick(
        entries,
        cross_repo_board(
            sessions=(entry_key(REPO, 1650),), open_=(entry_key(REPO, 1654),)
        ),
        capacity=3,
    )
    assert plan.launch is None
    assert plan.alert is None
    text = "\n".join(render_plan(plan))
    assert "per-repo: claude-coordinator 1/1" in text
    assert "every waiting entry's repo is at its per-repo limit" in text


def test_a_mixed_benign_defer_set_names_every_cause_in_the_summary():
    """Post-review nit fix: a MIXED benign set (one repo-limited entry, one
    backing off after a retry) must name BOTH causes in the one-line "no
    launch" summary — the earlier `cordoned > repo_limited > backing_off`
    elif chain let the first-matching cause's message silently stand in for
    the whole line, dropping whichever cause lost that race even though
    both are still both true this tick."""
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        entry(1654, position=1),  # claude-coordinator's one slot is taken
        other(
            302,
            "quadraui",
            position=2,
            state=STATE_WAITING,
            attempts=1,
            retry_backoff_at=NOW - 10.0,
        ),
    ]
    plan = plan_tick(
        entries,
        cross_repo_board(
            sessions=(entry_key(REPO, 1650),),
            open_=(entry_key(REPO, 1654), "quadraui#302"),
        ),
        capacity=3,
        now=NOW,
    )
    assert plan.launch is None
    assert plan.alert is None  # both causes are benign — no queue-level alert
    assert {d.repo_limited for d in plan.deferrals} == {True, False}
    assert {d.backing_off for d in plan.deferrals} == {True, False}
    text = "\n".join(render_plan(plan))
    assert "mixed causes" in text
    assert "repo-limited" in text
    assert "pacing a retry after a recent failure" in text


def test_a_genuinely_stuck_entry_still_alerts_alongside_a_repo_limit_defer():
    """Mixed tick: something really is stuck, so the alert names all of it."""
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        entry(1654, position=1),
        other(302, "quadraui", position=2, after=("quadraui#1",)),
    ]
    plan = plan_tick(
        entries,
        cross_repo_board(
            sessions=(entry_key(REPO, 1650),), open_=(entry_key(REPO, 1654),)
        ),
        capacity=3,
    )
    assert plan.launch is None
    assert plan.alert is not None
    assert len(plan.alert.details) == 2  # both deferrals explained


def test_the_launch_takes_its_own_repos_slot_in_the_report_only_tail():
    """`--dry-run` must not call the next same-repo entry eligible."""
    entries = [
        other(302, "quadraui", position=0),
        other(303, "quadraui", position=1),
    ]
    plan = plan_tick(
        entries,
        cross_repo_board(open_=("quadraui#302", "quadraui#303")),
        capacity=3,
    )
    assert plan.launch is not None and plan.launch.issue == 302
    assert [d.key for d in plan.deferrals] == ["quadraui#303"]
    assert plan.deferrals[0].counted is False  # never competed for the slot
    assert "at its limit (1/1)" in plan.deferrals[0].reason
    # #3461: the TEXT still refreshes even though nothing here counts as a
    # deferral — this entry's stored `last_reason` was "" (never set), so
    # the first tick that reaches it writes the fresh reading...
    assert plan.deferrals[0].updates == {"last_reason": plan.deferrals[0].reason}
    assert plan.writes() == [("quadraui#303", {"last_reason": plan.deferrals[0].reason})]
    # ...but a SECOND tick against a row that already carries that exact
    # text writes nothing — no churn once the reading stops changing.
    stable_entries = [
        other(302, "quadraui", position=0),
        other(303, "quadraui", position=1, last_reason=plan.deferrals[0].reason),
    ]
    plan2 = plan_tick(
        stable_entries,
        cross_repo_board(open_=("quadraui#302", "quadraui#303")),
        capacity=3,
    )
    assert plan2.deferrals[0].updates == {}
    assert plan2.writes() == []


def test_an_unsatisfiable_prereq_still_blocks_inside_a_full_repo():
    """Capacity is not an excuse to sit on a permanently broken entry."""
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        entry(1654, position=1, after=("ghost#1",)),
    ]
    plan = plan_tick(
        entries,
        cross_repo_board(sessions=(entry_key(REPO, 1650),)),
        capacity=3,
    )
    assert [b.key for b in plan.blocked] == [entry_key(REPO, 1654)]
    assert plan.alert is not None  # blocked is a stall, and stalls escalate


def test_the_capacity_line_shows_the_per_repo_breakdown():
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        other(302, "quadraui", position=1, state=STATE_RUNNING),
        entry(1654, position=2),
    ]
    plan = plan_tick(
        entries,
        cross_repo_board(
            sessions=(entry_key(REPO, 1650), "quadraui#302"),
            open_=(entry_key(REPO, 1654),),
        ),
        capacity=4,
    )
    text = "\n".join(render_plan(plan, dry_run=True))
    assert "2/4 occupied" in text
    assert "per-repo: claude-coordinator 1/1, quadraui 1/1" in text
    # #1660's caveat, restated where it now bites one repo instead of the queue.
    assert "counted from board state" in text


def test_a_plan_without_a_per_repo_ceiling_renders_the_original_line():
    entries = [entry(1650, position=0)]
    plan = plan_tick(entries, board(), capacity=1, max_parallel_per_repo=0)
    assert "per-repo" not in "\n".join(render_plan(plan))


# ── plan_tick: #3461 — a waiting entry's `last_reason` must not freeze ──────


def test_stale_last_reason_refreshes_while_the_queue_sits_at_capacity():
    """The steady state of a deep queue is AT CAPACITY, not mid-walk — before
    #3461 that early return produced no deferral at all, so a dependent's
    `last_reason` could quote a pre-req's LONG-GONE `blocked` state for as
    long as the queue stayed full."""
    dep_key = entry_key(REPO, 1650)
    stale_reason = (
        f"waiting on {dep_key} (queued, blocked, but its own gate reading is "
        "an unconfirmed probe failure, not a confirmed-still-shut gate — "
        "retrying, not blocked permanently, #3368)"
    )
    entries = [
        # Occupies the queue's only slot — recently launched, so #1794's
        # startup grace keeps it counted even with no live session yet.
        entry(1600, position=0, state=STATE_RUNNING, launched_at=NOW - 41.0),
        # X: was `blocked` (the stale text above quotes it), has SINCE been
        # removed and re-added as `waiting` — exactly the #3461 incident.
        entry(1650, position=1, state=STATE_WAITING),
        entry(
            1654,
            position=2,
            after=(dep_key,),
            last_reason=stale_reason,
            deferrals=3,
        ),
    ]
    plan = plan_tick(entries, board(open_=(1650, 1654)), capacity=1, now=NOW)
    assert plan.launch is None
    assert plan.occupied == plan.capacity == 1  # the whole point: AT capacity
    dep_update = next(d for d in plan.deferrals if d.key == entry_key(REPO, 1654))
    assert dep_update.counted is False  # never competed for a slot
    assert dep_update.reason == f"waiting on {dep_key} (queued, waiting)"
    assert dep_update.reason != stale_reason
    assert dep_update.updates == {"last_reason": dep_update.reason}
    # A text refresh is not a counted deferral: the persisted `deferrals`
    # counter must not move.
    assert "deferrals" not in dep_update.updates
    # `writes()` also carries #1794's own "still starting" reconcile note for
    # the running entry — unrelated to this fix — so check D's write by key
    # rather than asserting the whole list.
    assert dict(plan.writes())[entry_key(REPO, 1654)] == {
        "last_reason": dep_update.reason
    }


def test_stale_last_reason_refreshes_in_the_report_only_tail():
    """Same staleness, different cause: D is walked AFTER this tick's own
    launch already won, so the pre-#3461 report-only pass discarded its
    freshly re-derived reason instead of persisting it."""
    dep_key = entry_key(REPO, 1650)
    stale_reason = (
        f"waiting on {dep_key} (queued, blocked, but its own gate reading is "
        "an unconfirmed probe failure, not a confirmed-still-shut gate — "
        "retrying, not blocked permanently, #3368)"
    )
    entries = [
        # X: fully eligible, wins this tick's one launch.
        entry(1650, position=0),
        entry(
            1654,
            position=1,
            after=(dep_key,),
            last_reason=stale_reason,
            deferrals=3,
        ),
    ]
    plan = plan_tick(entries, board(open_=(1650, 1654)), capacity=1)
    assert plan.launch is not None and plan.launch.issue == 1650
    dep_update = next(d for d in plan.deferrals if d.key == entry_key(REPO, 1654))
    assert dep_update.counted is False
    assert dep_update.reason == f"waiting on {dep_key} (queued, waiting)"
    assert dep_update.reason != stale_reason
    assert dep_update.updates == {"last_reason": dep_update.reason}
    assert "deferrals" not in dep_update.updates


def test_an_unchanged_reason_writes_nothing_even_when_reported():
    """No churn: once a `waiting` entry's stored `last_reason` already
    matches what this tick would derive, refreshing it again is a no-op —
    at capacity and in the report-only tail alike."""
    dep_key = entry_key(REPO, 1650)
    current_reason = f"waiting on {dep_key} (queued, waiting)"

    at_capacity_entries = [
        entry(1600, position=0, state=STATE_RUNNING, launched_at=NOW - 41.0),
        entry(1650, position=1, state=STATE_WAITING),
        entry(
            1654,
            position=2,
            after=(dep_key,),
            last_reason=current_reason,
            deferrals=3,
        ),
    ]
    at_capacity_plan = plan_tick(
        at_capacity_entries, board(open_=(1650, 1654)), capacity=1, now=NOW
    )
    # #1794's own "still starting" reconcile note for the running entry is
    # unrelated to this fix and writes every tick regardless — what matters
    # here is that D's OWN row (whose text hasn't changed) gets no write.
    assert entry_key(REPO, 1654) not in dict(at_capacity_plan.writes())

    report_only_entries = [
        entry(1650, position=0),
        entry(
            1654,
            position=1,
            after=(dep_key,),
            last_reason=current_reason,
            deferrals=3,
        ),
    ]
    report_only_plan = plan_tick(
        report_only_entries, board(open_=(1650, 1654)), capacity=1
    )
    assert report_only_plan.launch is not None
    assert report_only_plan.writes() == []


# ── plan_tick: reconciliation ────────────────────────────────────────────────


def test_a_finished_drive_becomes_done():
    entries = [entry(1650, state=STATE_RUNNING)]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=1)
    assert plan.reconciles[0].outcome == "done"
    assert plan.reconciles[0].updates["state"] == STATE_DONE
    assert plan.occupied == 0


# ── plan_tick: a `waiting` entry whose issue already landed (#1873) ─────────
#
# The launch-side counterpart to test_a_finished_drive_becomes_done above:
# that test covers an entry `_reconcile_running` catches because it was
# actually launched.  A `waiting` entry never reaches that function at all —
# #1864 was the live incident: its work landed inside #1862's PR and the
# issue closed, but the queue row was never touched and `drive-queue tick`
# was about to burn a full drive re-discovering that.


def test_a_waiting_entry_whose_issue_is_closed_reconciles_to_done_unlaunched():
    entries = [entry(1864)]
    plan = plan_tick(entries, board(closed=(1864,)), capacity=1)
    assert plan.launch is None
    assert [r.outcome for r in plan.reconciles] == ["done"]
    reconcile = plan.reconciles[0]
    assert reconcile.updates["state"] == STATE_DONE
    assert "never launched" in reconcile.reason
    assert "closed" in reconcile.reason


def test_a_waiting_entry_whose_work_merged_but_issue_still_open_also_reconciles():
    # #611 is why both witnesses exist: merged work can leave an issue open.
    entries = [entry(1864)]
    plan = plan_tick(entries, board(merged=(1864,), open_=(1864,)), capacity=1)
    assert plan.launch is None
    assert [r.outcome for r in plan.reconciles] == ["done"]
    reconcile = plan.reconciles[0]
    assert reconcile.updates["state"] == STATE_DONE
    assert "merged" in reconcile.reason


# ── plan_tick: a merged-but-not-resolved issue (#3502) ──────────────────────
#
# claude-coordinator#3502: merging the PR behind a work-like assignment
# must not read as plain "done" when the worker/reviewer marked the issue
# as not fully resolved — the queue (and anything watching it) must show
# this distinctly so the issue's remaining work doesn't silently vanish.


def test_a_waiting_entry_with_a_partial_marker_reconciles_to_merged_partial():
    entries = [entry(1864)]
    plan = plan_tick(
        entries, board(merged=(1864,), open_=(1864,), partial=(1864,)), capacity=1,
    )
    assert plan.launch is None
    assert [r.outcome for r in plan.reconciles] == ["done"]
    reconcile = plan.reconciles[0]
    assert reconcile.updates["state"] == STATE_MERGED_PARTIAL
    assert reconcile.updates["state"] != STATE_DONE


def test_a_waiting_entry_with_a_resolved_marker_still_reconciles_to_done():
    # Explicit "resolved" (today's default) behaves exactly like the
    # pre-#3502 unmarked case.
    entries = [entry(1864)]
    plan = plan_tick(
        entries,
        board(merged=(1864,), open_=(1864,), merge_resolution={1864: "resolved"}),
        capacity=1,
    )
    reconcile = plan.reconciles[0]
    assert reconcile.updates["state"] == STATE_DONE


def test_a_closed_issue_with_a_stale_partial_marker_still_reads_as_done():
    # A human closing the issue is its own, stronger "done" signal — an
    # earlier merge's partial marker must not override it.
    entries = [entry(1864)]
    plan = plan_tick(
        entries, board(merged=(1864,), closed=(1864,), partial=(1864,)), capacity=1,
    )
    reconcile = plan.reconciles[0]
    assert reconcile.updates["state"] == STATE_DONE


def test_merged_partial_is_a_terminal_queue_state():
    from coord.drive_queue import TERMINAL_QUEUE_STATES

    assert STATE_MERGED_PARTIAL in TERMINAL_QUEUE_STATES


def test_merged_partial_still_open_defers_a_dependents_after_clause():
    # #4177: the CODE landed, but a dependent chained `--after` this entry
    # needs whatever the `ISSUE_RESOLUTION: partial` merge skipped — #3945's
    # follow-through is what eventually files the remainder issue and
    # closes this one. Until that happens, `facts.landed` alone must NOT
    # release the edge: the dependent defers instead, the live-tick half of
    # the hold `coord.board_doctor.sweep_merged_partial_dependent_holds`
    # repairs/releases on an hourly cadence.
    entries = [
        entry(1864, position=0, after=()),
        entry(1865, position=1, after=(entry_key(REPO, 1864),)),
    ]
    plan = plan_tick(
        entries, board(merged=(1864,), open_=(1864,), partial=(1864,)), capacity=1,
    )
    assert plan.launch is None
    [deferral] = plan.deferrals
    assert deferral.key == entry_key(REPO, 1865)
    assert "ISSUE_RESOLUTION: partial" in deferral.reason


def test_merged_partial_once_closed_satisfies_a_dependents_after_clause():
    # Once the remainder is filed (or the issue is otherwise closed), the
    # edge releases — only the still-open window withholds dispatch.
    entries = [
        entry(1864, position=0, after=()),
        entry(1865, position=1, after=(entry_key(REPO, 1864),)),
    ]
    plan = plan_tick(
        entries, board(merged=(1864,), closed=(1864,), partial=(1864,)), capacity=1,
    )
    assert plan.launch is not None
    assert plan.launch.issue == 1865


def test_a_merged_partial_queue_row_still_defers_when_the_cache_has_not_caught_up():
    # #4177: the queue's OWN row already reconciled *dep* to
    # `merged-partial` this tick, but the cached board facts for it have
    # not refreshed to show `merged` yet (`facts.landed` false — the same
    # race #2715 documents for plain `done`). The row is at least as
    # trustworthy as `facts.landed`, so this must defer on the SAME
    # `facts.open` signal rather than falling through to the pre-#4177
    # "queue row says merged-partial, treat it as satisfied" behavior.
    dep_key = entry_key(REPO, 1960)
    entries = [
        entry(1960, position=0, state=STATE_MERGED_PARTIAL),
        entry(1965, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(entries, board(open_=(1960,)), capacity=2)
    assert plan.launch is None
    [deferral] = plan.deferrals
    assert deferral.key == entry_key(REPO, 1965)
    assert "merged-partial" in deferral.reason


def test_a_merged_partial_queue_row_launches_once_facts_show_the_issue_closed():
    dep_key = entry_key(REPO, 1960)
    entries = [
        entry(1960, position=0, state=STATE_MERGED_PARTIAL),
        entry(1965, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(entries, board(closed=(1960,)), capacity=2)
    assert plan.launch is not None and plan.launch.issue == 1965


# ── #4268: an ordering-only edge to a merged-partial, upstream-parked
# remainder counts as landed ─────────────────────────────────────────────
#
# quadrafiles#70/#71/#72/#74/#75/#107 chained a predicted (or declared
# `--order-only`) `after=` edge onto quadrafiles#69/#66 purely because they
# touch the same files, not because they need the remainder #3945's
# follow-through would otherwise file. Once that follow-through parks the
# remainder on an upstream gap (`coord.board_doctor_followthrough.
# upstream_parked_keys`), the original issue stays open FOREVER — #4177's
# pre-#4268 deferral would wait on that forever too, needing an operator
# remove+add. The merged code is already on the default branch, which is
# all a file-ordering edge ever needed.


def test_an_order_only_edge_to_an_upstream_parked_remainder_launches(monkeypatch):
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: True,
    )
    monkeypatch.setattr(
        "coord.drive_queue.is_merged_partial_remainder_upstream_parked",
        lambda repo, issue: True,
    )
    dep_key = entry_key(REPO, 69)
    entries = [
        entry(69, position=0, after=()),
        entry(70, position=1, after=(dep_key,)),
    ]
    plan = plan_tick(
        entries, board(merged=(69,), open_=(69,), partial=(69,)), capacity=1,
    )
    assert plan.launch is not None
    assert plan.launch.issue == 70


def test_an_order_only_edge_to_a_merged_partial_row_launches_too(monkeypatch):
    # The #4177 live-tick half: the queue's OWN row already reconciled the
    # dep to `merged-partial` ahead of the `facts` cache catching up — same
    # #4268 exception, reached by the OTHER signal.
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: True,
    )
    monkeypatch.setattr(
        "coord.drive_queue.is_merged_partial_remainder_upstream_parked",
        lambda repo, issue: True,
    )
    dep_key = entry_key(REPO, 1960)
    entries = [
        entry(1960, position=0, state=STATE_MERGED_PARTIAL),
        entry(1965, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(entries, board(open_=(1960,)), capacity=2)
    assert plan.launch is not None and plan.launch.issue == 1965


def test_a_plain_declared_edge_to_an_upstream_parked_remainder_still_defers(
    monkeypatch,
):
    # #4268's other half: an operator/epic plain `--after` edge is
    # unaffected by the remainder being upstream-parked — only a
    # predicted/order-only edge may skip ahead of the issue closing.
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: False,
    )
    monkeypatch.setattr(
        "coord.drive_queue.is_merged_partial_remainder_upstream_parked",
        lambda repo, issue: True,
    )
    entries = [
        entry(69, position=0, after=()),
        entry(70, position=1, after=(entry_key(REPO, 69),)),
    ]
    plan = plan_tick(
        entries, board(merged=(69,), open_=(69,), partial=(69,)), capacity=1,
    )
    assert plan.launch is None
    [deferral] = plan.deferrals
    assert deferral.key == entry_key(REPO, 70)
    assert "ISSUE_RESOLUTION: partial" in deferral.reason


def test_a_plain_declared_edge_names_the_parked_upstream_ref_and_remedy(
    monkeypatch,
):
    """#4450: a HARD edge still defers (unchanged #4268 behaviour), but the
    deferral reason now names the upstream issue the remainder was parked
    on and the `--order-only` remedy, instead of the misleading "remainder
    not yet filed" text — that remainder WAS filed, just upstream."""
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: False,
    )
    monkeypatch.setattr(
        "coord.drive_queue.is_merged_partial_remainder_upstream_parked",
        lambda repo, issue: True,
    )
    monkeypatch.setattr(
        "coord.drive_queue.merged_partial_remainder_upstream_park_ref",
        lambda repo, issue: "quadraui#3536",
    )
    entries = [
        entry(69, position=0, after=()),
        entry(70, position=1, after=(entry_key(REPO, 69),)),
    ]
    plan = plan_tick(
        entries, board(merged=(69,), open_=(69,), partial=(69,)), capacity=1,
    )
    assert plan.launch is None
    [deferral] = plan.deferrals
    assert deferral.key == entry_key(REPO, 70)
    assert "quadraui#3536" in deferral.reason
    assert "--order-only" in deferral.reason
    assert "not yet filed" not in deferral.reason


def test_an_order_only_edge_to_an_already_filed_upstream_gap_launches_via_real_log(
    monkeypatch, coord_db,
):
    """#4450's own round-trip, through the REAL decision-log read — not a
    monkeypatched `is_merged_partial_remainder_upstream_parked` — covering
    the exact gap `is_ordering_only_after_edge`/`is_merged_partial_
    remainder_upstream_parked` being individually correct left open: that
    `coord.board_doctor_followthrough.run_followthrough`'s own durable
    write for an `"already-filed"` gap outcome is what the dispatcher's
    live read actually sees. :func:`coord.state.record_board_doctor_decision`
    seeds the same row :func:`coord.board_doctor_followthrough.
    run_followthrough` would have written for quadpad#32's own repro."""
    from coord.board_doctor_followthrough import (
        ACTION_UPSTREAM_PARKED,
        UPSTREAM_PARKED_REF_PREFIX,
    )
    from coord.state import record_board_doctor_decision

    record_board_doctor_decision({
        "queue": "drive-queue",
        "key": entry_key(REPO, 69),
        "cause": "merged-partial",
        "action": ACTION_UPSTREAM_PARKED,
        "reasons": [],
        "evidence": [
            "1 BLOCKED_ON_UPSTREAM marker(s) filed/linked; parent left "
            "open as the tracker",
            f"{UPSTREAM_PARKED_REF_PREFIX}quadraui#3536",
        ],
    })

    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: True,
    )
    entries = [
        entry(69, position=0, after=()),
        entry(70, position=1, after=(entry_key(REPO, 69),)),
    ]
    plan = plan_tick(
        entries, board(merged=(69,), open_=(69,), partial=(69,)), capacity=1,
    )
    assert plan.launch is not None
    assert plan.launch.issue == 70


def test_an_order_only_edge_whose_remainder_is_not_parked_still_defers(monkeypatch):
    # An order-only edge alone is not enough — the remainder must ALSO be
    # confirmed parked; a still-pending (or filed-elsewhere) follow-through
    # keeps the pre-#4268 deferral exactly as before.
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: True,
    )
    monkeypatch.setattr(
        "coord.drive_queue.is_merged_partial_remainder_upstream_parked",
        lambda repo, issue: False,
    )
    entries = [
        entry(69, position=0, after=()),
        entry(70, position=1, after=(entry_key(REPO, 69),)),
    ]
    plan = plan_tick(
        entries, board(merged=(69,), open_=(69,), partial=(69,)), capacity=1,
    )
    assert plan.launch is None
    [deferral] = plan.deferrals
    assert deferral.key == entry_key(REPO, 70)
    # The deferral says the order-only edge WAS seen, so an operator can
    # tell a missing park record apart from a missing order-only record.
    assert "order-only" in deferral.reason
    assert "no upstream-park record" in deferral.reason
    assert "add --order-only" not in deferral.reason


def test_a_hard_edge_to_a_park_with_no_recorded_ref_still_names_the_remedy(
    monkeypatch,
):
    # A park that recorded no ref (written before refs were recorded, or a
    # `not-a-gap` outcome) still releases an order-only edge, so a hard
    # edge to it must name `--order-only`, not "remainder not yet filed".
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: False,
    )
    monkeypatch.setattr(
        "coord.drive_queue.is_merged_partial_remainder_upstream_parked",
        lambda repo, issue: True,
    )
    monkeypatch.setattr(
        "coord.drive_queue.merged_partial_remainder_upstream_park_ref",
        lambda repo, issue: None,
    )
    entries = [
        entry(69, position=0, after=()),
        entry(70, position=1, after=(entry_key(REPO, 69),)),
    ]
    plan = plan_tick(
        entries, board(merged=(69,), open_=(69,), partial=(69,)), capacity=1,
    )
    assert plan.launch is None
    [deferral] = plan.deferrals
    assert "parked on upstream an upstream issue" in deferral.reason
    assert f"add --order-only to {entry_key(REPO, 70)}'s edge" in deferral.reason
    assert "not yet filed" not in deferral.reason


def test_a_plain_edge_to_an_unparked_remainder_keeps_the_4177_text(monkeypatch):
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: False,
    )
    monkeypatch.setattr(
        "coord.drive_queue.is_merged_partial_remainder_upstream_parked",
        lambda repo, issue: False,
    )
    entries = [
        entry(69, position=0, after=()),
        entry(70, position=1, after=(entry_key(REPO, 69),)),
    ]
    plan = plan_tick(
        entries, board(merged=(69,), open_=(69,), partial=(69,)), capacity=1,
    )
    [deferral] = plan.deferrals
    assert deferral.reason.endswith("remainder not yet filed, #4177)")


def test_an_ordering_only_check_that_raises_still_defers(monkeypatch):
    # Uncertain reads as unresolved — same fail-closed posture every other
    # live check in `_resolve_prereqs` takes.
    def _boom(*args: object) -> bool:
        raise RuntimeError("audit log unreachable")

    monkeypatch.setattr("coord.drive_queue.is_ordering_only_after_edge", _boom)
    entries = [
        entry(69, position=0, after=()),
        entry(70, position=1, after=(entry_key(REPO, 69),)),
    ]
    plan = plan_tick(
        entries, board(merged=(69,), open_=(69,), partial=(69,)), capacity=1,
    )
    assert plan.launch is None
    [deferral] = plan.deferrals
    assert deferral.key == entry_key(REPO, 70)


def test_the_real_default_checkers_read_through_to_the_real_modules(monkeypatch):
    # The injectable seams default to the REAL implementations when the
    # caller supplies none — confirm the production path (no monkeypatch
    # beyond the audit/decision-log reads themselves) wires up end to end,
    # not just that the test double shape is honoured.
    from coord import board_doctor_followthrough, overlap_predict

    dep_key = entry_key(REPO, 69)
    monkeypatch.setattr(
        overlap_predict, "predicted_after_targets", lambda repo, issue: frozenset(),
    )
    monkeypatch.setattr(
        overlap_predict,
        "order_only_after_targets",
        lambda repo, issue: frozenset({dep_key}) if (repo, issue) == (REPO, 70) else frozenset(),
    )
    monkeypatch.setattr(
        board_doctor_followthrough,
        "upstream_parked_keys",
        lambda decisions: {dep_key},
    )
    monkeypatch.setattr("coord.state.board_doctor_decisions", lambda **kwargs: [])
    entries = [
        entry(69, position=0, after=()),
        entry(70, position=1, after=(dep_key,)),
    ]
    plan = plan_tick(
        entries, board(merged=(69,), open_=(69,), partial=(69,)), capacity=1,
    )
    assert plan.launch is not None
    assert plan.launch.issue == 70


# ── #4480: an `after=` edge to a dep that is open on GitHub but has no
# queue row at all — the beekeeper-quadraui#20/21/22/23/19 shape (a
# hand-merged fork PR into a non-default branch never closes its issue).
# An order-only edge has nothing left to order behind once that dep is
# unqueued, so it releases; a hard edge still defers, UNLESS a live recheck
# this tick already confirms the dep's own branch merged.


def test_an_order_only_edge_to_an_open_unqueued_prereq_launches(monkeypatch):
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: True,
    )
    dep_key = entry_key(REPO, 18)
    entries = [entry(22, position=0, after=(dep_key,))]
    plan = plan_tick(entries, board(open_=(18,)), capacity=1)
    assert plan.launch is not None
    assert plan.launch.issue == 22


def test_a_plain_edge_to_an_open_unqueued_prereq_still_defers(monkeypatch):
    """Unaffected control case: a plain operator/epic edge keeps the
    pre-#4480 deferral — only a declared/predicted order-only edge may
    skip ahead of a dep that was never queued."""
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: False,
    )
    dep_key = entry_key(REPO, 18)
    entries = [entry(22, position=0, after=(dep_key,))]
    plan = plan_tick(entries, board(open_=(18,)), capacity=1)
    assert plan.launch is None
    [deferral] = plan.deferrals
    assert deferral.key == entry_key(REPO, 22)
    assert deferral.reason == f"waiting on {dep_key} (open, not queued)"


def test_a_hard_edge_to_an_open_unqueued_prereq_launches_via_live_terminal_recheck(
    monkeypatch,
):
    """#4480's third fix: a dep that stays open forever (a hand-merged PR
    into a non-default branch) is only ever caught by a LIVE recheck —
    `live_prereq_terminal` confirming *this tick* that its own branch
    already merged, the same #2602 recovery signal every other "treat dep
    as landed" branch in `_resolve_prereqs` already trusts."""
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: False,
    )
    dep_key = entry_key(REPO, 18)
    entries = [entry(22, position=0, after=(dep_key,))]
    plan = plan_tick(
        entries, board(open_=(18,)), capacity=1,
        live_prereq_terminal={dep_key: True},
    )
    assert plan.launch is not None
    assert plan.launch.issue == 22


def test_a_release_gated_open_unqueued_prereq_blocks_despite_the_live_recheck(
    monkeypatch,
):
    """#4346's gate applies here too: a release-gated dep (an auto-filed
    `BLOCKED_ON_UPSTREAM` package dependency) that merely merged its own
    branch is not the same fact as a published release."""
    monkeypatch.setattr(
        "coord.drive_queue.is_ordering_only_after_edge", lambda repo, issue, dep: False,
    )
    monkeypatch.setattr(
        "coord.drive_queue.is_release_gated_upstream_gap",
        lambda entry_repo, entry_issue, dep: True,
    )
    dep_key = entry_key(REPO, 18)
    entries = [entry(22, position=0, after=(dep_key,))]
    plan = plan_tick(
        entries, board(open_=(18,)), capacity=1,
        live_prereq_terminal={dep_key: True},
    )
    assert plan.launch is None
    assert [b.key for b in plan.blocked] == [entry_key(REPO, 22)]


# ── plan_tick: self-healing a `done` row written before the board caught
# up (#3863) ─────────────────────────────────────────────────────────────
#
# claude-coordinator#3863: quadraui#1960/#1963/#1964 each landed `state=
# done` instead of `merged-partial` because the reconcile tick that wrote
# them ran before the cached board caught up with the merge-time
# `ISSUE_RESOLUTION:`. Going forward, `_merge_landed_state`'s
# `confirmed_merged` override (pinned above) closes that race — but a row
# ALREADY written `done` gets no further re-check anywhere else in this
# module, so this pass re-derives every `done` row against the CURRENT
# board every tick and corrects it in place.


def test_a_done_row_with_an_open_partial_marked_issue_corrects_to_merged_partial():
    entries = [entry(1960, state=STATE_DONE)]
    plan = plan_tick(
        entries, board(merged=(1960,), open_=(1960,), partial=(1960,)), capacity=1,
    )
    reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 1960))
    assert reconcile.updates["state"] == STATE_MERGED_PARTIAL
    # #3863 (review): the reason now uses the SAME `done ({witness})` shape
    # the live #1891/#2850 paths already write (routed through the one
    # `_merge_landed_state` implementation, not a re-derived string), with
    # only a trailing clause marking it a retroactive correction.
    for text in (reconcile.reason, reconcile.updates["last_reason"]):
        assert text.startswith("done (")
        assert "intentionally left open" in text
        assert "corrected" in text


def test_a_done_row_for_a_cleanly_resolved_issue_is_left_untouched():
    entries = [entry(1650, state=STATE_DONE)]
    plan = plan_tick(
        entries, board(merged=(1650,), open_=(1650,)), capacity=1,
    )
    assert plan.reconciles == ()


def test_a_merged_partial_row_is_not_re_reconciled_every_tick():
    # Already correctly classified — the correction pass only targets
    # `STATE_DONE` rows, never re-walks a row it (or the normal `#3502`
    # path) already wrote `merged-partial`.
    entries = [entry(1960, state=STATE_MERGED_PARTIAL)]
    plan = plan_tick(
        entries, board(merged=(1960,), open_=(1960,), partial=(1960,)), capacity=1,
    )
    assert plan.reconciles == ()


# ── plan_tick: a reopened issue's stale `merged` witness (#3384) ────────────
#
# claude-coordinator#3384: a PR merged with its goal unmet, the issue was
# reopened (`gh issue reopen`), and a freshly re-queued entry still
# short-circuited straight to `done` on the strength of the stale `merged`
# record — silently skipping the work AND releasing every entry gated
# `--after` it. These pin the fix: `IssueFacts.reopened` (GitHub's own
# `stateReason == "reopened"` witness) overrides a bare `merged` reading,
# but never a `closed` one — a merge that legitimately re-closes a reopened
# issue is still done.


def test_a_reopened_issues_stale_merged_witness_does_not_reconcile_to_done():
    entries = [entry(3380)]
    plan = plan_tick(entries, board(merged=(3380,), reopened=(3380,)), capacity=1)
    assert plan.reconciles == ()
    assert plan.launch is not None and plan.launch.issue == 3380


def test_a_reopened_but_since_reclosed_issue_still_reconciles_to_done():
    # `closed` wins outright — reopening does not permanently poison an
    # issue that later legitimately closes again.
    entries = [entry(3380)]
    plan = plan_tick(entries, board(merged=(3380,), closed=(3380,)), capacity=1)
    assert [r.outcome for r in plan.reconciles] == ["done"]


def test_a_reopened_prereq_does_not_release_its_dependent():
    # The other half of #3384: every entry gated `--after` the reopened
    # issue must stay shut, not be released by its stale `merged` witness.
    entries = [
        entry(3380, position=0, after=()),
        entry(3383, position=1, after=(entry_key(REPO, 3380),)),
    ]
    plan = plan_tick(
        entries, board(merged=(3380,), reopened=(3380,)), capacity=2
    )
    assert plan.launch is not None and plan.launch.issue == 3380
    assert plan.blocked == ()
    outcomes = {r.key: r.outcome for r in plan.reconciles}
    assert entry_key(REPO, 3383) not in outcomes


def test_a_landed_waiting_entry_does_not_consume_an_attempt():
    entries = [entry(1864, attempts=2)]
    plan = plan_tick(entries, board(closed=(1864,)), capacity=1)
    updates = plan.reconciles[0].updates
    assert "attempts" not in updates


def test_a_landed_waiting_entrys_reason_is_distinct_from_a_real_completion():
    # The reason text must not read as "a drive ran and finished" — nothing
    # was ever launched for this entry.
    entries = [entry(1864)]
    plan = plan_tick(entries, board(closed=(1864,)), capacity=1)
    reason = plan.reconciles[0].reason
    assert "drive finished" not in reason
    assert "never launched" in reason


def test_a_genuinely_open_waiting_entry_still_launches():
    entries = [entry(1864)]
    plan = plan_tick(entries, board(open_=(1864,)), capacity=1)
    assert plan.launch is not None and plan.launch.issue == 1864
    assert plan.reconciles == ()


def test_a_landed_entry_does_not_block_downstream_after_entries():
    # `_resolve_prereqs` already reads `facts.landed` straight off the board
    # (:707) — it does not care whether the pre-req's own queue row ever
    # transitioned to `done`.  A landed-but-still-`waiting` upstream entry
    # must not stall its successor.
    entries = [
        entry(1864, position=0, after=()),
        entry(1866, position=1, after=(entry_key(REPO, 1864),)),
    ]
    plan = plan_tick(entries, board(closed=(1864,)), capacity=2)
    assert plan.launch is not None and plan.launch.issue == 1866
    outcomes = {r.key: r.outcome for r in plan.reconciles}
    assert outcomes[entry_key(REPO, 1864)] == "done"


def test_a_landed_entry_writes_are_applied_through_the_normal_writes_path():
    # The `Reconcile` this produces must flow through `TickPlan.writes()` the
    # same as every other reconcile — no separate plumbing for #1873's case.
    entries = [entry(1864)]
    plan = plan_tick(entries, board(closed=(1864,)), capacity=1)
    writes = dict(plan.writes())
    assert writes[entry_key(REPO, 1864)]["state"] == STATE_DONE
    assert "attempts" not in writes[entry_key(REPO, 1864)]


def test_a_landed_waiting_entry_does_not_raise_a_stalled_alert():
    # The exact #1864 reproduction from the review: a single `waiting` entry
    # whose issue is closed.  `plan.launch` being `None` is correct, but
    # `plan.alert` must ALSO be `None` — the tick reconciled the entry
    # cleanly, it did not stall.  Before this fix, the `waiting` snapshot
    # taken before the walk still counted this entry as "considered", and it
    # has no `details` line (it was never deferred or blocked), so the queue
    # escalated a `QUEUE: STALLED` record for a tick that had nothing wrong.
    entries = [entry(1864)]
    plan = plan_tick(entries, board(closed=(1864,)), capacity=1)
    assert plan.launch is None
    assert plan.alert is None


def test_a_mixed_queue_only_counts_the_genuinely_blocked_entry_in_the_alert():
    # One entry reconciles via #1873 (closed, never launched); the other is
    # genuinely unsatisfiable and blocks.  The alert must describe ONLY the
    # blocked entry — "considered N" and `len(details)` must agree, or the
    # alert contradicts `coord drive-queue status` two lines below it.
    entries = [
        entry(1864, position=0),
        entry(1654, position=1, after=("ghost#99",)),
    ]
    plan = plan_tick(entries, board(closed=(1864,)), capacity=2)
    assert plan.launch is None
    assert plan.alert is not None
    assert "considered 1 waiting entry" in plan.alert.reason
    assert len(plan.alert.details) == 1
    assert entry_key(REPO, 1654) in plan.alert.details[0]
    assert entry_key(REPO, 1864) not in " ".join(plan.alert.details)


def test_a_landed_entry_with_an_unsatisfiable_prereq_still_reconciles_to_done():
    # Ordering matters: the entry's own board state is checked BEFORE its
    # `after=` graph, so a landed entry whose pre-req is unsatisfiable (here,
    # unknown) reconciles to `done` rather than being routed into BLOCKED —
    # which would escalate and demand a manual `remove && add` for an entry
    # that is already finished.
    entries = [entry(1864, after=("ghost#99",))]
    plan = plan_tick(entries, board(closed=(1864,)), capacity=1)
    assert plan.launch is None
    assert plan.blocked == ()
    assert [r.outcome for r in plan.reconciles] == ["done"]
    assert plan.reconciles[0].updates["state"] == STATE_DONE
    assert plan.alert is None


def test_a_dead_drive_is_requeued_at_the_same_position_with_an_attempt_spent():
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(entries, board(), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "retry"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 1
    assert "position" not in reconcile.updates
    # …and it is eligible again on this same tick.
    assert plan.launch is not None and plan.launch.issue == 1650
    # No `launched_at` and no `now`, so #1794's startup window does not apply:
    # a row with nothing to measure keeps the pre-#1794 behaviour exactly.
    assert entries[0].launched_at is None


def test_a_dead_drive_with_a_launch_stamp_still_dies_once_the_window_passes():
    """The `launched_at` path, not just the "no stamp to measure" one.

    #2273 superseded the OLD same-tick-relaunch assertion this test used to
    make: dying past #1794's startup window is no longer enough to relaunch
    in the SAME tick with a real clock — see
    `test_a_dead_drive_with_a_real_clock_paces_its_next_attempt_2273` right
    below for the backoff itself. This test now pins the earlier half only:
    the death is still correctly detected as `retry` (not `starting`, not
    `unknown`) once the window is past.
    """
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_RUNNING,
            attempts=0,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    plan = plan_tick(entries, board(), capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "retry"
    assert plan.reconciles[0].updates["attempts"] == 1


# ── plan_tick: post-death retry spacing (#2273) ──────────────────────────────
#
# 2026-08-15: quadraui#508 and coord-portal#83 each burned their entire
# two-attempt budget inside ~6 minutes — nothing paced the SECOND attempt
# beyond ordinary tick cadence, so a transient dispatch blip converted
# straight into a permanently-parked entry. These tests pin the fix: a
# `retry`-reconciled entry (or one already sitting `waiting` from an earlier
# one) is not relaunched until real wall-clock time — not just another tick —
# has passed.


def test_a_dead_drive_with_a_real_clock_paces_its_next_attempt_2273():
    """The regression: WITH a real clock, a `retry` this tick must NOT
    relaunch in the same tick — that immediate relaunch is exactly what let
    quadraui#508's two attempts land six minutes apart."""
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_RUNNING,
            attempts=0,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    plan = plan_tick(entries, board(), capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "retry"
    assert plan.launch is None
    backoff = [d for d in plan.deferrals if d.key == entry_key(REPO, 1650)]
    assert len(backoff) == 1
    assert backoff[0].backing_off is True
    assert "retry backoff" in backoff[0].reason
    # Benign — this is the fleet pacing itself, not a stall an operator needs
    # to see paged for every tick of the wait.
    assert backoff[0].benign is True


def test_a_dead_drive_relaunches_once_the_backoff_elapses():
    """A SECOND tick, comfortably past `RETRY_BACKOFF_SECONDS[0]` (60s),
    launches normally — the backoff paces the retry, it does not cancel it."""
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_WAITING,
            attempts=1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 200.0,
            retry_backoff_at=NOW - 61.0,
        )
    ]
    plan = plan_tick(entries, board(), capacity=1, now=NOW)
    assert plan.launch is not None and plan.launch.issue == 1650


def test_the_backoff_widens_with_the_attempt_number():
    """`RETRY_BACKOFF_SECONDS[1]` (5 min) applies before a SECOND retry, not
    just the first — 61s (enough for attempt 1) is not enough for attempt 2."""
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_WAITING,
            attempts=2,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 400.0,
            retry_backoff_at=NOW - 61.0,
        )
    ]
    plan = plan_tick(entries, board(), capacity=1, max_attempts=3, now=NOW)
    assert plan.launch is None
    assert any(d.backing_off for d in plan.deferrals)


def test_the_backoff_deferrals_own_write_never_moves_its_own_anchor():
    """THE #2273 post-review "moving target" regression.

    Production runs a 180s tick against a (now #3145-widened, 660s)
    dispatch-failure floor — shorter than the backoff it is supposed to
    pace. Before this fix, the backoff-deferral's own per-tick status write
    (`deferrals`/`last_reason`) re-stamped `reason_at`, which
    `_retry_backoff_reason` also read its anchor from — so every tick that
    observed the entry still backing off reset the very clock the backoff
    was measured against, and `age` never grew past one tick interval. It
    could never finish waiting.

    Reproduced here WITHOUT any DB layer: each simulated tick applies only
    the fields the deferral's own `updates` dict actually contains back onto
    the entry (exactly what `_apply_writes`/`_update_drive_queue_entry_local`
    would persist) — `retry_backoff_at` must never be one of them, and the
    entry must still relaunch once real elapsed time (measured from the
    ORIGINAL death, never refreshed) clears the widened dispatch-failure
    floor.
    """
    death = NOW
    live = entry(
        1650,
        position=3,
        state=STATE_WAITING,
        attempts=1,
        launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 400.0,
        retry_backoff_at=death,
    )
    # No board-visible assignment at all — the exact #2273 direction-2 tier
    # (DISPATCH_FAILURE_MIN_BACKOFF_SECONDS, 660s as of #3145) this issue's
    # incident hit.
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})

    # Several ticks, each only 60s apart — shorter than the 660s floor —
    # simulating the production 180s timer against it. `age` measured from
    # the fixed `death` anchor never reaches 660s across any of these (max
    # 599s, at the last iteration), so every one must still defer.
    for tick_now in (death, death + 60, death + 120, death + 599):
        plan = plan_tick([live], view, capacity=1, now=tick_now)
        assert plan.launch is None
        backoff = [d for d in plan.deferrals if d.key == entry_key(REPO, 1650)]
        assert len(backoff) == 1 and backoff[0].backing_off is True
        # THE regression check: the deferral's own persisted write must
        # never touch the anchor it is itself measured against.
        assert "retry_backoff_at" not in backoff[0].updates
        live = entry(
            1650,
            position=3,
            state=STATE_WAITING,
            attempts=1,
            launched_at=live.launched_at,
            retry_backoff_at=live.retry_backoff_at,  # untouched, as above
            deferrals=live.deferrals + 1,
            last_reason=backoff[0].reason,
        )

    # 665s after the ORIGINAL death — past the 660s floor — relaunches.
    plan = plan_tick([live], view, capacity=1, now=death + 665)
    assert plan.launch is not None and plan.launch.issue == 1650


def test_omitting_the_clock_disables_the_backoff_entirely():
    """`now=None` is the pure-logic caller's opt-out — same posture #1794's
    own window already takes (`test_omitting_the_clock_disables_the_window_
    entirely`)."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles[0].outcome == "retry"
    assert plan.launch is not None and plan.launch.issue == 1650


def test_a_2230_resume_is_never_backed_off():
    """A `blocked` entry #2230 resumes on POSITIVE gate evidence must launch
    in the SAME tick, unpaced — its `attempts` reset to 0 is real evidence
    the condition cleared, unlike a plain `retry`, which has none."""
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_BLOCKED,
            attempts=DEFAULT_MAX_ATTEMPTS,
            last_reason="checks failed: lint",
            reason_at=NOW - 5.0,
        )
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        now=NOW,
        live_blocked_gate={entry_key(REPO, 1650): False},
    )
    assert [r.outcome for r in plan.reconciles] == ["resumed"]
    assert plan.launch is not None and plan.launch.issue == 1650


def test_a_dispatch_failure_that_created_no_assignment_backs_off_longer():
    """#2273 direction 2: a died launch with NO board-visible assignment gets
    at least `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS`, wider than the plain
    `RETRY_BACKOFF_SECONDS[0]` a code-side death would get."""
    launched_at = NOW - DRIVE_STARTUP_GRACE_SECONDS - 400.0
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_WAITING,
            attempts=1,
            launched_at=launched_at,
            # Comfortably past RETRY_BACKOFF_SECONDS[0] (60s) but nowhere
            # near DISPATCH_FAILURE_MIN_BACKOFF_SECONDS (660s as of #3145).
            retry_backoff_at=NOW - 90.0,
        )
    ]
    facts = IssueFacts(known=True, issue_state="open")  # no assignment at all
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(entries, view, capacity=1, now=NOW)
    assert plan.launch is None
    backoff = [d for d in plan.deferrals if d.key == entry_key(REPO, 1650)]
    assert len(backoff) == 1 and backoff[0].backing_off is True


def test_the_dispatch_failure_backoff_outlasts_a_pre_stash_build_stall():
    """#3145's second acceptance bullet, as a gate that can actually fail.

    The bullet: "#2273's retry spacing should not exhaust the drive-queue
    attempt budget within a single agent-stall window." `DEFAULT_MAX_ATTEMPTS`
    is 2, so `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS` is the ONLY gap between a
    died launch's first and last chance — and on 2026-09-05 both of
    vimcode#821's attempts (bare `httpx` timeouts, `assign()` never reached,
    so `_dispatch_produced_nothing` is true) landed inside one dellserver
    stall and spent the whole budget. The best-documented cause of such a
    stall is bounded by `coord.agent.PRE_STASH_BUILD_TIMEOUT_SECONDS`, so the
    fix is that the gap must be wider than that ceiling.

    Until this test, that relationship existed only as prose at the constant
    and as hand-copied `600`/`660` literals in two modules — the shape #2085
    calls split-brain, and a "gate" with no reachable failing verdict: every
    other backoff test observes only that SOME window exists, and passes just
    as happily against the 300.0 floor that produced the incident. Both halves
    below fail if either constant moves alone:

    1. the ordering between the two modules' numbers, asserted directly; and
    2. what that ordering buys, driven through the real `plan_tick`: a tick
       fired at the very last instant of a full-length pre-stash-build stall
       must STILL defer, and only a tick past the floor may relaunch. Part 2
       is the one that matters — it is the planner's own verdict, not
       arithmetic about the planner's inputs.
    """
    # Imported here, not at module scope: `coord.agent` is a heavy module and
    # the dependency direction is agent -> drive_queue, never back. The
    # cross-module link deliberately lives in this test rather than in
    # `coord/drive_queue.py`'s import block.
    from coord.agent import PRE_STASH_BUILD_TIMEOUT_SECONDS  # noqa: PLC0415

    # (1) The ordering. A margin, not just `>=`: a retry firing at the exact
    # instant a stall ends still races it.
    assert DISPATCH_FAILURE_MIN_BACKOFF_SECONDS > PRE_STASH_BUILD_TIMEOUT_SECONDS, (
        f"the dispatch-failure retry gap ({DISPATCH_FAILURE_MIN_BACKOFF_SECONDS}s) "
        f"is not wider than the pre-stash build stall it must outlast "
        f"({PRE_STASH_BUILD_TIMEOUT_SECONDS}s) — with DEFAULT_MAX_ATTEMPTS="
        f"{DEFAULT_MAX_ATTEMPTS} that single gap is the entire retry budget, so "
        "both attempts can again be spent inside one agent stall (#3145)"
    )

    # (2) What it buys. The death is recorded the moment the stall begins; the
    # stall runs its full ceiling; a tick at that exact moment must not
    # relaunch into it.
    death = NOW
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_WAITING,
            attempts=1,
            launched_at=death - DRIVE_STARTUP_GRACE_SECONDS - 60.0,
            retry_backoff_at=death,
        )
    ]
    # No board-visible assignment at all — `_dispatch_produced_nothing` is
    # true, which is exactly the client-side-timeout-against-a-stalled-agent
    # shape the widened floor is for.
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})

    still_stalled = plan_tick(
        entries, view, capacity=1, now=death + PRE_STASH_BUILD_TIMEOUT_SECONDS
    )
    assert still_stalled.launch is None, (
        "the last attempt was relaunched while a full-length pre-stash build "
        "could still be holding the agent — the #3145 incident exactly"
    )
    backoff = [d for d in still_stalled.deferrals if d.key == entry_key(REPO, 1650)]
    assert len(backoff) == 1 and backoff[0].backing_off is True

    # And the window does end: past the floor, the same entry relaunches. A
    # gate that only ever defers would pass part 2 vacuously.
    cleared = plan_tick(
        entries,
        view,
        capacity=1,
        now=death + DISPATCH_FAILURE_MIN_BACKOFF_SECONDS + 1.0,
    )
    assert cleared.launch is not None and cleared.launch.issue == 1650


def test_a_merge_gate_block_retry_does_not_get_the_widened_backoff():
    """#2424 follow-up: identical setup to the test above (no board-visible
    assignment for this launch — by itself indistinguishable from a genuine
    dispatch failure) EXCEPT the entry's own `last_reason` already names a
    merge-gate block. `_retry_backoff_reason` must not widen the spacing to
    `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS` (660s as of #3145) on top of a reason that
    already says the real cause is a merge-gate block, not a dispatch
    failure — the same "one question, one answer" fix `_is_merge_gate_block_
    reason` already applies to the escalation text, now also applied to the
    retry-pacing decision that answers the same question independently."""
    launched_at = NOW - DRIVE_STARTUP_GRACE_SECONDS - 400.0
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_WAITING,
            attempts=1,
            launched_at=launched_at,
            # Same 90s elapsed as the widened-backoff test above: clears the
            # plain RETRY_BACKOFF_SECONDS[0] (60s) but not the widened 660s
            # floor (#3145).
            retry_backoff_at=NOW - 90.0,
            last_reason=(
                "merge attempted 3 times without landing. (attempt 2/5) — "
                "requeued at position 3"
            ),
        )
    ]
    facts = IssueFacts(known=True, issue_state="open")  # no assignment at all
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(entries, view, capacity=1, now=NOW)
    assert plan.launch is not None and plan.launch.issue == 1650


def test_a_transient_dispatch_retry_exhausted_row_relaunches_before_a_waiting_sibling():
    """#4533 acceptance bullet 3: after a transient-error drive exit, the
    next tick launches that row BEFORE another waiting row in the same
    one-slot repo.

    The died row's `last_reason` carries `TRANSIENT_DISPATCH_RETRY_
    EXHAUSTED_MARKER` — `coord/drive.py`'s `Driver._run_fix_dispatch`
    already spent its own bounded in-process retry budget (3 attempts over
    ~5 minutes) against the transient failure before giving up, so the
    #2273 retry-spacing window buys nothing further and must not cost this
    row its place. `retry_backoff_at` is set to `NOW` itself (the death
    just happened, the worst case for the ordinary #2273 window, which
    would otherwise defer this row for a full `RETRY_BACKOFF_SECONDS[0]`
    (60s) before it could even be considered) so a plain retry — without
    the #4533 bypass — would lose the very next tick's slot to the sibling
    row below, reproducing the claude-coordinator#4511 incident.
    """
    died_reason = (
        "coord fix b8221de3a38b failed to dispatch.\n"
        f"   {TRANSIENT_DISPATCH_RETRY_EXHAUSTED_MARKER}"
    )
    entries = [
        entry(
            4511,
            position=1,
            state=STATE_WAITING,
            attempts=1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 60.0,
            retry_backoff_at=NOW,
            last_reason=died_reason,
        ),
        # A second, later-queued row in the SAME repo, merely waiting its
        # turn — no death, no backoff, eligible the instant a slot frees.
        entry(4513, position=2, state=STATE_WAITING),
    ]
    facts = {
        entry_key(REPO, 4511): IssueFacts(known=True, issue_state="open"),
        entry_key(REPO, 4513): IssueFacts(known=True, issue_state="open"),
    }
    view = BoardView(issues=facts)
    plan = plan_tick(entries, view, capacity=1, now=NOW)
    assert plan.launch is not None and plan.launch.issue == 4511, (
        "the transient-retry-exhausted row did not win the freed slot over "
        "a sibling merely waiting its turn — #4533's 'keep the slot' "
        "criterion regressed"
    )


def test_prior_done_work_does_not_get_the_widened_backoff():
    """claude-coordinator#3239: the retry-pacing sibling of
    `test_exhausted_prior_done_work_does_not_get_the_dispatch_note` below —
    `_retry_backoff_reason` and `_reconcile_running` both call the same
    `_is_dispatch_only_failure` now, so a relaunch that found a PRIOR
    attempt's work already `done` must not get the widened
    `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS` floor here either, for the
    identical reason the give-up wording must not name a dispatch failure:
    nothing about this death is a dispatch-layer problem."""
    launched_at = NOW - DRIVE_STARTUP_GRACE_SECONDS - 400.0
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_WAITING,
            attempts=1,
            launched_at=launched_at,
            # Same 90s elapsed as the widened-backoff test above: clears the
            # plain RETRY_BACKOFF_SECONDS[0] (60s) but not the widened 660s
            # floor (#3145) — so this only launches if the floor correctly
            # does NOT apply.
            retry_backoff_at=NOW - 90.0,
            last_reason="drive exited for claude-coordinator#1650 "
            "(exit_code=3): deadline of 240m exceeded",
        )
    ]
    facts = IssueFacts(known=True, issue_state="open", work_done=True)
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(entries, view, capacity=1, now=NOW)
    assert plan.launch is not None and plan.launch.issue == 1650


def test_a_dispatched_run_that_died_later_gets_the_plain_backoff_only():
    """The counterpart: a launch that DID dispatch (an assignment exists,
    created after `launched_at`) is NOT treated as a pure dispatch failure —
    90s already clears the plain 60s backoff even though it would not clear
    the widened one."""
    launched_at = NOW - DRIVE_STARTUP_GRACE_SECONDS - 400.0
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_WAITING,
            attempts=1,
            launched_at=launched_at,
            retry_backoff_at=NOW - 90.0,
        )
    ]
    facts = IssueFacts(
        known=True, issue_state="open", last_dispatched_at=launched_at + 5.0
    )
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(entries, view, capacity=1, now=NOW)
    assert plan.launch is not None and plan.launch.issue == 1650


def test_exhausted_reason_names_a_dispatch_only_failure():
    """The give-up escalation text itself must say "no assignment" plainly —
    the point of #2273 direction 3 is that a human reading it does not need
    to reconstruct that from a bare exit code.

    No `exit_reasons` entry is supplied here, so `own_reason` is empty —
    this is the #2442 reap shape (a killed/crashed session, not a clean
    exit): the note must name the effect ("no assignment was ever created")
    without asserting the unknowable cause. See
    `test_exhausted_dispatch_only_with_own_reason_still_names_infra_failure`
    for the sibling case where `own_reason` IS present and the confident
    "likely an infrastructure/dispatch-layer failure" wording is still
    correct."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=DEFAULT_MAX_ATTEMPTS - 1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(entries, view, capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "exhausted"
    reason = plan.blocked[0].reason
    assert "no assignment was ever created for this run" in reason
    assert "the session left no exit reason to diagnose why" in reason
    assert "infrastructure/dispatch-layer failure" not in reason


def test_exhausted_dispatch_only_with_own_reason_still_names_infra_failure():
    """#2442 sibling: when `own_reason` IS present (a clean exit, not a
    reap) and it does not name a merge-gate block, the confident "likely an
    infrastructure/dispatch-layer failure" wording is still correct — only
    the reap-without-exit-reason case (no `own_reason` at all) gets the
    softened wording."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=DEFAULT_MAX_ATTEMPTS - 1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = "drive exited for claude-coordinator#1650 (exit_code=1): boom"
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        entries, view, capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "exhausted"
    reason = plan.blocked[0].reason
    assert "no assignment was ever created for this run" in reason
    assert "likely an infrastructure/dispatch-layer failure" in reason
    assert "left no exit reason to diagnose why" not in reason


def test_exhausted_merge_gate_block_does_not_get_the_dispatch_note():
    """#2424: claude-coordinator#2405 / coord-web#2 — a relaunch whose only
    job is retrying the Merge stage dispatches no NEW assignment by design
    (Work/Test/Review already completed), so `_dispatch_produced_nothing`'s
    comparison reads exactly like a genuine dispatch failure. The own exit
    reason already names the real cause (a merge-gate block); the #2273 note
    must not be layered on top of it, or an operator reading the escalation
    is misdirected toward `drive-queue remove && add` (a wasted Work/Test/
    Review cycle) instead of `coord merge --revalidate`."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=DEFAULT_MAX_ATTEMPTS - 1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = (
        "drive exited for claude-coordinator#1650 (exit_code=1): merge "
        "attempted 3 times without landing.\n"
        "   Last board state: status='CONFLICT' reason='smoke test verdict "
        "is stale'"
    )
    # No assignment dispatched AFTER `launched_at` — exactly the shape a
    # merge-only relaunch produces, and exactly what used to trip the #2273
    # note despite three real assignments already having done real work.
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        entries, view, capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "exhausted"
    reason = plan.blocked[0].reason
    assert own_reason in reason
    assert "no assignment was ever created" not in reason
    assert "infrastructure/dispatch-layer failure" not in reason


def test_exhausted_checks_failed_does_not_get_the_dispatch_note():
    """Same #2424 fix, the red-CI shape (coord-web#2): `own_reason` names a
    `checks_failed` merge-gate block, not a dispatch failure."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=DEFAULT_MAX_ATTEMPTS - 1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = (
        "drive exited for claude-coordinator#1650 (exit_code=1): merge "
        "attempted 3 times without landing.\n"
        "   Last board state: status='CONFLICT' reason='checks failed: "
        "checks'"
    )
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        entries, view, capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "exhausted"
    reason = plan.blocked[0].reason
    assert "no assignment was ever created" not in reason


def test_exhausted_prior_done_work_does_not_get_the_dispatch_note():
    """claude-coordinator#3239/#3226: a FOURTH false-positive shape, the same
    class as #2424/#2334/#2442 above but not keyed off `own_reason` text at
    all — the real incident died on a bare `"deadline of 240m exceeded"`,
    which none of those three classifiers can match, while a `done`, pushed,
    unreviewed `epic-decompose` work row plainly sat on the board (`coord
    gates` showed `status=done` with a real `branch`, `test_state=None`,
    `review_state=None`) for the entire 8-hour window this cost.

    `facts.work_done=True` is the positive, independent witness that a PRIOR
    attempt's dispatch reached `coord assign` and ran the work to
    completion — so attempt 2 correctly dispatched nothing more (there was
    nothing left to dispatch), and `_dispatch_produced_nothing`'s bare
    timestamp comparison must not be read as evidence of a dispatch-layer
    failure. Getting this backwards is worse than a wasted retry: the
    "likely an infrastructure/dispatch-layer failure, not a code defect"
    wording actively misdirects an operator away from the real, complete,
    reviewable implementation already sitting on the branch."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=DEFAULT_MAX_ATTEMPTS - 1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = (
        "drive exited for claude-coordinator#1650 (exit_code=3): deadline "
        "of 240m exceeded"
    )
    # No assignment dispatched AFTER `launched_at` (attempt 2 dispatched
    # nothing — the work was already done), but `work_done=True` witnesses
    # that an EARLIER attempt's dispatch plainly succeeded.
    facts = IssueFacts(known=True, issue_state="open", work_done=True)
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        entries, view, capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "exhausted"
    reason = plan.blocked[0].reason
    assert own_reason in reason
    assert "no assignment was ever created" not in reason
    assert "infrastructure/dispatch-layer failure" not in reason


def test_exhausted_checks_absent_does_not_get_the_dispatch_note():
    """#3254 fix: `own_reason` names the FIFTH merge-gate-block shape —
    `coord/drive.py`'s `_decide_merge` dying immediately on
    `is_ci_absent_reason(state.merge_reason)` (``checks_absent``: this repo
    declares CI but the PR reported zero checks). This is exactly the #2424
    incident class reproduced for that fifth shape: `_reconcile_running`
    only takes the dedicated zero-attempt `merge_ci_absent` fast path when
    the BOARD's own read of that fact has already caught up (laggy by this
    file's own repeated warnings elsewhere, e.g. #2808/#2814/#2858); absent
    that, this generic `dispatch_only`/`exhausted` path is what actually
    runs, and `own_reason` — which already names the real cause — must not
    get the misleading dispatch-failure note layered on top of it."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=DEFAULT_MAX_ATTEMPTS - 1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = (
        "drive exited for claude-coordinator#1650 (exit_code=1): CI never "
        "ran: no checks reported for PR #3250 though this repo declares CI "
        "— merging would run untested code — push a new commit; this gate "
        "cannot clear on retry (#3254). No number of `coord merge` attempts "
        "re-fires the `pull_request` webhook that creates a check suite for "
        "this branch; only a new commit does. Investigate why CI never "
        "triggered for this PR, then push a fix (even a trivial commit) for "
        "a fresh check suite — or, once you have confirmed it is safe: "
        "coord merge --only claude-coordinator#1650 --force-merge"
    )
    # No `merge_ci_absent` fact on this read — mirrors the race where the
    # board hasn't caught up to the die yet, so only `own_reason` text is
    # available to classify the death correctly.
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        entries, view, capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "exhausted"
    reason = plan.blocked[0].reason
    assert own_reason in reason
    assert "no assignment was ever created" not in reason
    assert "infrastructure/dispatch-layer failure" not in reason


def test_exhausted_immediate_escalation_merge_status_does_not_get_the_dispatch_note():
    """#2424's fourth documented shape: `_escalate_merge`'s #1505
    immediate-escalation path (`coord/drive.py:2809`), whose `Action.message`
    is `f"merge escalated: {reason}\\n   gates: {gates_summary}\\n..."`
    (`coord/drive.py:2836`) and whose `reason` for a terminal/unrecognized
    merge status is `f"merge_status={status or '(empty)'} — no number of
    retries..."`. `_drive_exit_summary` then wraps that whole message as
    `f"drive exited for {ident} (exit_code={exit_code}): {reason}"`
    (`coord/drive.py:3677`) before it is read back verbatim as `own_reason` —
    so the real string never STARTS WITH "merge_status=", it merely CONTAINS
    it (both in the `reason` line and again in `gates_summary`'s own
    `merge_status=...` pair). A prior `.startswith("merge_status=")` check
    left this one shape unmatched — dead code against real data — so a drive
    that hit this exact path still got the false #2273 dispatch-note."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=DEFAULT_MAX_ATTEMPTS - 1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = (
        "drive exited for claude-coordinator#1650 (exit_code=1): merge "
        "escalated: merge_status=CONFLICT — no number of retries changes "
        "this; escalating on first encounter instead of burning the "
        "merge-attempt budget (#1505)\n"
        "   gates: merge_status=CONFLICT | merge_reason=(none) | "
        "review_verdict=approved | test_state=passed | pr_url=(none)\n"
        "   proposed: coord merge --plan --repo claude-coordinator   "
        "# inspect the gates, then decide\n"
        "   Recorded on the board — see: coord escalate list --repo "
        "claude-coordinator"
    )
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        entries, view, capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "exhausted"
    reason = plan.blocked[0].reason
    assert own_reason in reason
    assert "no assignment was ever created" not in reason
    assert "infrastructure/dispatch-layer failure" not in reason


def test_exhausted_empty_branch_advisory_does_not_get_the_dispatch_note():
    """#2334: the queue's own misdiagnosis half of the issue. `own_reason`
    here is `_decide_advisory`'s #2416 exhaustion message — `coord drive`
    read a terminal, zero-commit ADVISORY row, spent its own bounded
    `coord retry` budget on it, and gave up. That is `coord drive`
    DECLINING to dispatch anything further, not a dispatch-layer failure —
    the #2273 note ("likely an infrastructure/dispatch-layer failure, not a
    code defect") directly contradicts `own_reason`'s own "this needs an
    operator decision: coord retry ..." wording, exactly the space-invaders#3
    incident the issue documents. `_is_empty_branch_death_reason` is the
    same additive-note guard `_is_merge_gate_block_reason` already provides
    for a merge-gate death — see the sibling tests above."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=EMPTY_BRANCH_MAX_ATTEMPTS - 1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = (
        "drive exited for claude-coordinator#1650 (exit_code=1): work w1 "
        "exited ADVISORY with no commits on its branch 1 time(s) in a row "
        "(budget 1, #2416) — nothing was pushed, so there is nothing to "
        "test, review, or merge, and retrying has not produced a different "
        "outcome.\n"
        "   inspect: coord log w1 --machine precision\n"
        "   this needs an operator decision: coord retry w1 by hand once "
        "the underlying blocker is understood, or dispatch an independent "
        "follow-up issue if another attempt at this one is not the right "
        "fix."
    )
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        entries, view, capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "exhausted"
    reason = plan.blocked[0].reason
    assert own_reason in reason
    assert "no assignment was ever created" not in reason
    assert "infrastructure/dispatch-layer failure" not in reason


def test_exhausted_empty_branch_acceptance_author_does_not_get_the_dispatch_note():
    """#2334's own mirrored acceptance-author shape — the exact wording
    `_decide_acceptance_author`'s bounded retry now produces once its
    budget is spent (claude-coordinator#2531: six attempts burned on this
    exact reason, each also carrying the misleading dispatch-layer note)."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=EMPTY_BRANCH_MAX_ATTEMPTS - 1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = (
        "drive exited for claude-coordinator#1650 (exit_code=1): "
        "acceptance author ta1 exited ADVISORY with no commits on its "
        "branch 1 time(s) in a row (budget 1, #2334) — nothing was "
        "authored, so there is no slice to land, and retrying has not "
        "produced a different outcome."
    )
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        entries, view, capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "exhausted"
    reason = plan.blocked[0].reason
    assert own_reason in reason
    assert "no assignment was ever created" not in reason
    assert "infrastructure/dispatch-layer failure" not in reason


def test_a_genuine_dispatch_failure_still_gets_the_note_alongside_own_reason():
    """Regression guard for #2424's fix: an own_reason that does NOT name a
    merge-gate block (a genuine pre-`coord assign` crash) must still get the
    #2273 note — the fix narrows the false-positive, it does not remove the
    signal entirely."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=DEFAULT_MAX_ATTEMPTS - 1,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = (
        "drive exited for claude-coordinator#1650 (exit_code=1): unhandled "
        "exception in dispatch"
    )
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(
        entries, view, capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "exhausted"
    reason = plan.blocked[0].reason
    assert own_reason in reason
    assert "no assignment was ever created for this run" in reason


def test_a_dead_drive_out_of_attempts_blocks_and_escalates():
    entries = [
        entry(1650, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles[0].outcome == "exhausted"
    assert [b.key for b in plan.blocked] == [entry_key(REPO, 1650)]
    assert plan.blocked[0].updates["state"] == STATE_BLOCKED
    assert plan.blocked[0].updates["attempts"] == DEFAULT_MAX_ATTEMPTS
    assert plan.launch is None


def test_max_attempts_is_injectable():
    entries = [entry(1650, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(entries, board(), capacity=1, max_attempts=1)
    assert plan.reconciles[0].outcome == "exhausted"


# ── plan_tick: the drive's own exit reason wins over "died" (#1845/#1844) ────
#
# `_reconcile_running`'s death branch ("no session, no active work, nothing
# landed") also matches a drive that exited DELIBERATELY — a clean
# `exit_code=1` after diagnosing its own blocker (a merge-queue race in
# #1845, an oracle refusal in #1844) — and used to overwrite that already-
# recorded diagnosis with a synthesised "drive session died" every time. The
# shell reads the drive's own `drive_exited` audit summary and hands it in as
# `exit_reasons`; these tests pin what `_reconcile_running` does with it.


def test_a_dead_drives_own_exit_reason_replaces_the_synthesised_death():
    """#1845: a drive that exited on its own diagnosis must have THAT
    diagnosis carried forward as `last_reason`, not "drive session died"."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    own_reason = (
        "drive exited for api#1650 (exit_code=1): merge attempted 3 times "
        "without landing."
    )
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "retry"  # state transition is unchanged
    assert own_reason in reconcile.reason
    assert own_reason in reconcile.updates["last_reason"]
    assert "drive session died" not in reconcile.reason


def test_an_exhausted_drives_own_exit_reason_replaces_the_synthesised_death():
    """Same fix, at the `exhausted` branch — no regression on retry exhausting
    to `blocked` (the path that recovered #1845's overnight incidents)."""
    entries = [
        entry(1650, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    own_reason = (
        "drive exited for api#1650 (exit_code=1): a permanent refusal, not "
        "a crash"
    )
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "exhausted"
    assert own_reason in plan.blocked[0].reason
    assert own_reason in plan.blocked[0].updates["last_reason"]
    assert "drive session died" not in plan.blocked[0].reason
    # The reason changed; the outcome — still exhausts, still blocks — did not.
    assert plan.blocked[0].updates["state"] == STATE_BLOCKED
    assert plan.blocked[0].updates["attempts"] == DEFAULT_MAX_ATTEMPTS


def test_no_exit_reason_falls_back_to_the_synthesised_death_wording():
    """No regression: a genuine crash (no `drive_exited` row, or the shell's
    audit fetch came back empty) keeps the pre-#1845 wording exactly."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(entries, board(), capacity=1, exit_reasons={})
    assert (
        "drive session died without landing the work"
        in plan.reconciles[0].reason
    )


# ═══════════════════════════════════════════════════════════════════════════
# #2363: the "claimed success, wrote nothing" signature — an acceptance-author
# or plain work session that exited DONE/ADVISORY claiming success while its
# branch carried zero commits (`coord/drive.py:850-865`, `:887-918`, and
# `_decide_advisory`) — gets a WIDER attempt budget than
# `DEFAULT_MAX_ATTEMPTS` before blocking. Every recorded instance of this
# shape in `~/.coord/queue-block-log.jsonl` self-healed 0% of the time inside
# the default ceiling (the issue's own evidence table); this is additive —
# every OTHER death reason keeps today's flat ceiling unchanged.
# ═══════════════════════════════════════════════════════════════════════════

ACCEPTANCE_ADVISORY_EMPTY_BRANCH_REASON = (
    "acceptance author api#42 exited ADVISORY with no commits on its branch "
    "— nothing was authored, so there is no slice to land.\n"
    "   inspect: coord log api#42 --machine dellserver\n"
    "   Continue by hand, or re-run coord drive with --no-acceptance to "
    "skip JIT authoring."
)
ACCEPTANCE_DONE_EMPTY_BRANCH_REASON = (
    "acceptance author api#42 exited DONE, but its branch 'work/api-1650' "
    "carries no commits — nothing was authored, so there is no slice to "
    "land, and DONE is terminal: it will never change on its own.\n"
    "   inspect: coord log api#42 --machine dellserver\n"
    "   Re-author by hand: coord acceptance author claude-coordinator "
    "1600 --issue 1650\n"
    "   or re-run coord drive with --no-acceptance to skip JIT authoring."
)
WORK_ADVISORY_EMPTY_BRANCH_REASON = (
    "work api#42 exited ADVISORY with no commits on its branch —\n"
    "   nothing was pushed, so there is nothing to test, review, or merge.\n"
    "   inspect: coord log api#42 --machine dellserver"
)


@pytest.mark.parametrize(
    "own_reason",
    [
        ACCEPTANCE_ADVISORY_EMPTY_BRANCH_REASON,
        ACCEPTANCE_DONE_EMPTY_BRANCH_REASON,
        WORK_ADVISORY_EMPTY_BRANCH_REASON,
    ],
)
def test_empty_branch_death_survives_past_the_default_attempt_ceiling(own_reason):
    """#2363 acceptance: a `DEFAULT_MAX_ATTEMPTS`-th death of this shape must
    NOT yet be blocked — the whole point is a wider budget than the flat
    ceiling every other death reason gets."""
    entries = [
        entry(1650, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "retry"
    assert plan.blocked == ()
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == DEFAULT_MAX_ATTEMPTS
    assert f"{DEFAULT_MAX_ATTEMPTS}/{EMPTY_BRANCH_MAX_ATTEMPTS}" in reconcile.reason
    assert "#2363" in reconcile.reason
    assert own_reason in reconcile.reason


def test_empty_branch_death_still_blocks_once_its_own_wider_budget_is_exhausted():
    """No silent infinite retry: once `EMPTY_BRANCH_MAX_ATTEMPTS` is itself
    hit, the entry blocks with the same diagnosis-and-recovery text the
    drive itself wrote (`own_reason`, verbatim — the `coord log`/`coord
    acceptance author` instructions an operator would otherwise have to
    reconstruct by hand)."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=EMPTY_BRANCH_MAX_ATTEMPTS - 1,
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1650): ACCEPTANCE_DONE_EMPTY_BRANCH_REASON},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "exhausted"
    assert plan.blocked[0].updates["state"] == STATE_BLOCKED
    assert plan.blocked[0].updates["attempts"] == EMPTY_BRANCH_MAX_ATTEMPTS
    assert ACCEPTANCE_DONE_EMPTY_BRANCH_REASON in plan.blocked[0].reason
    assert "coord acceptance author claude-coordinator 1600" in plan.blocked[0].reason


def test_a_non_empty_branch_death_keeps_the_default_attempt_ceiling():
    """Additive, not a global increase: an ordinary drive death (a genuine
    code-defect exit) must still block at the plain `DEFAULT_MAX_ATTEMPTS`,
    unaffected by #2363."""
    entries = [
        entry(1650, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    own_reason = "drive exited for api#1650 (exit_code=1): a genuine test failure"
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "exhausted"
    assert plan.blocked[0].updates["attempts"] == DEFAULT_MAX_ATTEMPTS
    assert "#2363" not in plan.blocked[0].reason


def test_finished_with_no_branch_reason_is_not_classified_as_empty_branch_death():
    """The `_decide` 'done'-status-with-no-branch shape (`work ... finished
    with no branch — nothing was pushed (0-commit advisory)`) is a THIRD,
    narrower reading `coord/drive.py` can produce — it is not one of the two
    shapes #2363's acceptance criteria name, has no evidence of its own in
    `queue-block-log.jsonl`, and must keep the default ceiling rather than
    being silently folded into the wider one."""
    entries = [
        entry(1650, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    own_reason = (
        "work api#1650 finished with no branch — nothing was pushed "
        "(0-commit advisory).\n"
        "   inspect: coord log api#1650 --machine dellserver"
    )
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "exhausted"
    assert plan.blocked[0].updates["attempts"] == DEFAULT_MAX_ATTEMPTS


# ═══════════════════════════════════════════════════════════════════════════
# #2411: `last_reason` must not go blind mid-backoff. Before this fix,
# `_backoff_reason` (`plan_tick`'s waiting walk) persisted `_retry_backoff_
# reason`'s purely mechanical "next attempt permitted in Ns" sentence as the
# entry's WHOLE `last_reason` on every tick spent backing off — overwriting
# the real death cause `_reconcile_running`'s `retry` branch had just
# recorded, visible for exactly one tick and then gone. An entry stuck
# backing off on a widened #2363 empty-branch budget (claude-coordinator
# #2005's own repro) could burn most of its 6-attempt ceiling with `coord
# drive-queue list` showing nothing but spacing text the whole time.
# ═══════════════════════════════════════════════════════════════════════════


def test_augment_backoff_reason_keeps_the_first_line_of_the_previous_reason():
    """Direct unit test of the combinator: the real cause leads, the fresh
    backoff sentence follows on its own line."""
    from coord.drive_queue import _augment_backoff_reason

    combined = _augment_backoff_reason(
        "work api#1650 exited ADVISORY with no commits on its branch — "
        "nothing was pushed (attempt 1/6) — requeued at position 3",
        "retry backoff: the previous attempt failed 5s ago, next attempt "
        "permitted in 55s (60s spacing after 1 attempt(s) — #2273, so a "
        "transient dispatch failure cannot spend the whole retry budget "
        "inside one tick cadence)",
    )
    lines = combined.splitlines()
    assert len(lines) == 2
    assert lines[0] == (
        "work api#1650 exited ADVISORY with no commits on its branch — "
        "nothing was pushed (attempt 1/6) — requeued at position 3"
    )
    # 3-space continuation indent, matching `coord/drive.py`'s own
    # multi-line exit reasons.
    assert lines[1].startswith("   retry backoff:")


def test_augment_backoff_reason_is_idempotent_across_repeated_calls():
    """#2411's anti-growth property: feeding a PREVIOUS combined (two-line)
    result back in as *previous_reason* — exactly what happens tick over
    tick, since the combined text is what gets persisted to `last_reason` —
    must not accumulate a third line. The base line the second call reads
    back out has to be the ORIGINAL cause, not the first call's backoff
    sentence."""
    from coord.drive_queue import _augment_backoff_reason

    first = _augment_backoff_reason(
        "own cause here", "retry backoff: attempt 1 text"
    )
    second = _augment_backoff_reason(first, "retry backoff: attempt 1 text, later")
    assert second.splitlines() == [
        "own cause here",
        "   retry backoff: attempt 1 text, later",
    ]


def test_augment_backoff_reason_falls_back_to_the_backoff_text_alone():
    """No prior reason to keep (a fresh row, or one hand-built in a test,
    same as `entry()`'s `last_reason=""` default) — degrades to exactly the
    pre-#2411 text."""
    from coord.drive_queue import _augment_backoff_reason

    assert _augment_backoff_reason("", "retry backoff: ...") == "retry backoff: ..."
    assert (
        _augment_backoff_reason("   \n  ", "retry backoff: ...")
        == "retry backoff: ..."
    )


def test_a_dead_drives_own_reason_survives_into_the_same_ticks_backoff():
    """A death and its backoff check can land in the SAME tick (a `running`
    entry reconciled straight to `waiting` in step 1, then walked for backoff
    in step 4 — see `test_a_dead_drive_with_a_real_clock_paces_its_next_
    attempt_2273`). The `own_reason` `_reconcile_running` just recorded must
    already be in the deferral's reason, not just on the NEXT tick — this is
    what `effective_last_reason` (the same "prefer this tick's fresh write"
    trick `effective_attempts`/`retry_backoff_at_map` already use) is for."""
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_RUNNING,
            attempts=0,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = (
        "work api#1650 exited ADVISORY with no commits on its branch — "
        "nothing was pushed"
    )
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "retry"
    assert plan.launch is None
    backoff = [d for d in plan.deferrals if d.key == entry_key(REPO, 1650)]
    assert len(backoff) == 1 and backoff[0].backing_off is True
    assert own_reason in backoff[0].reason
    assert "retry backoff" in backoff[0].reason
    # The persisted write carries the same combined text an operator would
    # see on the next `coord drive-queue list` — the whole point of #2411.
    assert own_reason in backoff[0].updates["last_reason"]


def test_the_real_death_cause_survives_multiple_backoff_ticks_2411():
    """The full incident repro: an empty-branch death (#2363's widened
    budget — claude-coordinator#2005's own shape) sits `waiting` across
    SEVERAL ticks of backoff. Every tick's `last_reason` must still name the
    real cause on its first line — not just the tick that recorded the
    death — and the text must never grow past two lines."""
    own_reason = (
        "acceptance author api#42 exited DONE, but its branch carries no "
        "commits — nothing was authored, so there is no slice to land"
    )
    launched_at = NOW - DRIVE_STARTUP_GRACE_SECONDS - 1
    entries = [
        entry(
            1650,
            position=3,
            state=STATE_RUNNING,
            attempts=0,
            launched_at=launched_at,
        )
    ]
    # No board-visible assignment (`last_dispatched_at` unset) — the #2273
    # dispatch-only tier, so the backoff floor is
    # DISPATCH_FAILURE_MIN_BACKOFF_SECONDS (660s as of #3145), comfortably wider than
    # the plain RETRY_BACKOFF_SECONDS[0] (60s) this test's tick spacing
    # would otherwise outrun.
    facts = IssueFacts(known=True, issue_state="open")
    view = BoardView(issues={entry_key(REPO, 1650): facts})

    # Tick 1: the death itself. Not yet backing off (retry_backoff_at == now
    # == age 0), so this only pins the recorded reason.
    plan = plan_tick(
        entries, view, capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "retry"
    assert own_reason in reconcile.updates["last_reason"]
    # The FULL death-tick reason (own_reason plus the #2273/#2363 notes
    # `_reconcile_running` appends) — this, not the bare `own_reason`, is
    # what every later backoff tick's first line must keep verbatim.
    death_reason = reconcile.updates["last_reason"]
    assert "#2363" in death_reason  # sanity: this IS the widened-budget shape
    live = entry(
        1650,
        position=3,
        state=STATE_WAITING,
        attempts=reconcile.updates["attempts"],
        launched_at=launched_at,
        last_reason=reconcile.updates["last_reason"],
        retry_backoff_at=reconcile.updates["retry_backoff_at"],
    )

    # Several later ticks, comfortably inside the widened dispatch-failure
    # backoff floor (DISPATCH_FAILURE_MIN_BACKOFF_SECONDS == 660s as of #3145 — no
    # board-visible assignment was ever created for this synthetic entry).
    for tick_now in (NOW + 30, NOW + 90, NOW + 200):
        plan = plan_tick([live], view, capacity=1, now=tick_now)
        assert plan.launch is None
        backoff = [d for d in plan.deferrals if d.key == entry_key(REPO, 1650)]
        assert len(backoff) == 1 and backoff[0].backing_off is True
        reason = backoff[0].updates["last_reason"]
        lines = reason.splitlines()
        assert len(lines) == 2, f"expected exactly 2 lines, got: {lines!r}"
        assert lines[0] == death_reason
        assert lines[1].strip().startswith("retry backoff:")
        live = entry(
            1650,
            position=3,
            state=STATE_WAITING,
            attempts=live.attempts,
            launched_at=live.launched_at,
            retry_backoff_at=live.retry_backoff_at,
            deferrals=live.deferrals + 1,
            last_reason=reason,
        )


# ═══════════════════════════════════════════════════════════════════════════
# #1891: `parked` — a CI verdict that has not arrived must not consume merge
# budget. Same "no session, no active work, nothing landed" evidence as
# `retry`/`exhausted`, but the board's OWN current read of the issue names
# nothing stronger than "CI checks have not reported yet"
# (`IssueFacts.merge_ci_pending`) — so this goes straight to `STATE_PARKED`
# instead: no attempt spent, no `blocked`, no escalation, and — unlike
# `blocked` — no operator command needed to release it. See
# `coord.drive_queue.STATE_PARKED`'s docstring.
# ═══════════════════════════════════════════════════════════════════════════


def test_a_dead_drive_still_ci_pending_parks_without_spending_an_attempt():
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(entries, board(ci_pending=(1650,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.updates["state"] == "parked"
    assert "attempts" not in reconcile.updates
    assert plan.blocked == ()
    assert plan.launch is None  # nothing to launch — it is parked, not waiting


def test_a_parked_entry_never_reaches_blocked_even_deep_into_the_attempt_budget():
    """The whole point: an entry that would have exhausted retries (attempts
    already at max_attempts - 1) still parks, not blocks, when the board
    shows nothing but CI silence — attempts genuinely never move."""
    entries = [
        entry(1650, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    plan = plan_tick(entries, board(ci_pending=(1650,)), capacity=1)
    assert plan.reconciles[0].outcome == "parked"
    assert plan.blocked == ()
    assert plan.alert is None


def test_an_honest_ci_pending_park_still_says_no_operator_needed():
    """Regression for #4072: an ordinary, self-refreshing "still running"
    park must keep its original #1891 wording — only the #4070 stuck
    shape below gets the sharper copy."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(entries, board(ci_pending=(1650,)), capacity=1)
    reason = plan.reconciles[0].reason
    assert "no operator needed" in reason
    assert "coord ci rerun" not in reason


def test_a_checks_jobs_desync_park_names_the_manual_rerun_command_not_no_operator_needed():
    """#4072: a #4070 checks/jobs-desync park (`CI stuck:` in the board's
    own `merge_ci_pending_reason`) is NOT a self-refreshing "still running"
    read — GitHub's checks surface being wedged does not clear on its own
    the way an honest pending check does, and the merge-queue sweep's own
    bounded auto-heal (`coord.merge_queue.MAX_CI_STUCK_RERUNS`) hands a
    human the exact `coord ci rerun ... --stuck` command once its budget is
    exhausted. The #1891 park's "no operator needed" claim must not survive
    next to that — it must name the manual command instead."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    stuck_board = BoardView(
        issues={
            entry_key(REPO, 1650): IssueFacts(
                known=True,
                merge_ci_pending=True,
                merge_ci_pending_reason=(
                    "CI stuck: build — auto-rerun budget exhausted (1/1); "
                    "needs a human — `coord ci rerun claude-coordinator 99 "
                    "--run 1 --job 2 --stuck`"
                ),
            )
        }
    )
    plan = plan_tick(entries, stuck_board, capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.updates["state"] == "parked"
    assert "attempts" not in reconcile.updates
    reason = reconcile.reason
    assert "no operator needed" not in reason
    assert "coord ci rerun" in reason
    assert "--stuck" in reason
    assert reason.startswith("CI stuck:")


# ── #3254: `checks_absent` blocks (not parks), and never spends an attempt ─


def test_a_dead_drive_ci_absent_blocks_without_spending_an_attempt():
    """Acceptance (#3254): unlike `ci_pending`, `checks_absent` cannot
    self-refresh — parking on it would be an indefinite livelock — so a dead
    drive on such an entry goes straight to `blocked`, exactly like
    `refused`/`dead_end`, without spending a launch attempt."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(entries, board(ci_absent=(1650,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "ci_absent"
    assert reconcile.occupies is False
    # Mirrors the `refused`/`dead_end` contract exactly: NOT `retry`/
    # `exhausted` — no attempt spent, checked on both the reconcile and the
    # paired `Blocked` (a bare `0` would also satisfy "attempts == 0" but
    # wrongly imply a write happened).
    assert "attempts" not in reconcile.updates
    assert [b.key for b in plan.blocked] == [entry_key(REPO, 1650)]
    blocked = plan.blocked[0]
    assert "attempts" not in blocked.updates
    assert blocked.updates["state"] == STATE_BLOCKED
    assert "CI never ran" in blocked.reason
    assert "push a new commit" in blocked.reason
    assert blocked.reason == blocked.updates["last_reason"]


def test_a_ci_absent_block_never_reaches_exhausted_even_deep_into_the_budget():
    """Mirrors the #1891 CI-pending park's own equivalent test: an entry
    that would have exhausted retries (attempts already at
    max_attempts - 1) still blocks via the dedicated `ci_absent` branch, not
    the generic `retry`/`exhausted` path — attempts genuinely never move."""
    entries = [
        entry(1650, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    plan = plan_tick(entries, board(ci_absent=(1650,)), capacity=1)
    assert plan.reconciles[0].outcome == "ci_absent"
    assert plan.blocked[0].updates.get("attempts") is None


def test_a_ci_absent_block_is_not_permanent_and_resumes_once_the_gate_clears():
    """Unlike `refused`/`dead_end` (#1844/#2019), a `checks_absent` block is
    NOT tagged with a `_PERMANENT_BLOCK_MARKERS` marker — a new commit can
    genuinely clear the gate, so the entry must still get the ordinary
    #2230 `_reconcile_blocked` live-gate recheck and resume automatically,
    the same generic mechanism any other re-evaluable `blocked` entry gets."""
    from coord.drive_queue import is_permanent_block_reason

    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(entries, board(ci_absent=(1650,)), capacity=1)
    reason = plan.blocked[0].reason
    assert not is_permanent_block_reason(reason)

    # A LATER tick: the entry is now persisted `blocked` (with that reason),
    # and a fresh commit has cleared the board's merge gate — the ordinary
    # #2230 resume path must fire, exactly like any other re-evaluable
    # `blocked` entry (no bespoke `checks_absent` resume logic needed).
    blocked_entries = [
        entry(1650, position=3, state=STATE_BLOCKED, attempts=0, last_reason=reason)
    ]
    cleared_board = BoardView(
        issues={entry_key(REPO, 1650): IssueFacts(known=True, merge_gate_status="READY")}
    )
    plan2 = plan_tick(blocked_entries, cleared_board, capacity=1)
    resumed = [r for r in plan2.reconciles if r.key == entry_key(REPO, 1650)]
    assert [r.outcome for r in resumed] == ["resumed"]
    assert resumed[0].updates["state"] == STATE_WAITING


# ═══════════════════════════════════════════════════════════════════════════
# #2858: a `running` entry whose board `issues` cache row is STALE must not
# have a negative `landed` reading (still "open") trusted enough to spend a
# retry/exhausted attempt on — the cache may simply not have caught up with
# a merge/close yet (a starved `coord.serve_app._sync_issues_tick`). Same
# "park, don't spend an attempt" treatment as #1891's CI-pending case just
# above; `_issue_cache_stale` is the predicate, `ISSUE_CACHE_STALE_CEILING_S`
# the threshold (aliased from `coord.issues_sync_status.
# STALENESS_WARN_SECONDS` — the same point `coord.health` starts warning).
# ═══════════════════════════════════════════════════════════════════════════


def _stale_open_board(*, synced_at: float, active: bool = False) -> BoardView:
    facts = IssueFacts(
        known=True, issue_state="open", issue_synced_at=synced_at, active_work=active,
    )
    return BoardView(issues={entry_key(REPO, 1650): facts})


def test_a_dead_drive_with_a_stale_cache_parks_instead_of_retrying():
    from coord.drive_queue import ISSUE_CACHE_STALE_CEILING_S

    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    stale_board = _stale_open_board(
        synced_at=NOW - ISSUE_CACHE_STALE_CEILING_S - 1.0
    )
    plan = plan_tick(entries, stale_board, capacity=1, now=NOW)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.updates["state"] == "parked"
    assert "attempts" not in reconcile.updates
    assert plan.blocked == ()
    assert plan.launch is None
    assert "stale" in reconcile.reason


def test_a_stale_cache_park_never_reaches_blocked_even_deep_into_the_budget():
    """Mirrors the #1891 CI-pending sibling: attempts genuinely never move,
    however close to the ceiling the entry already was."""
    from coord.drive_queue import ISSUE_CACHE_STALE_CEILING_S

    entries = [entry(1650, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)]
    stale_board = _stale_open_board(
        synced_at=NOW - ISSUE_CACHE_STALE_CEILING_S - 1.0
    )
    plan = plan_tick(entries, stale_board, capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "parked"
    assert plan.blocked == ()
    assert plan.alert is None


def test_a_dead_drive_with_a_fresh_cache_still_retries_normally():
    """A cache row synced comfortably within the ceiling is trusted exactly
    as before #2858 — the negative `landed` reading stands, and a dead
    drive with nothing else going for it still retries."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    fresh_board = _stale_open_board(synced_at=NOW - 5.0)
    plan = plan_tick(entries, fresh_board, capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "retry"


def test_a_dead_drive_with_no_synced_at_at_all_still_retries_normally():
    """#2858 backward compatibility: `issue_synced_at=None` (every board
    payload/test fixture that predates this field, or a board with no
    `issues` row at all for this key) must never be treated as stale — the
    safe default is trusting the cache exactly as it always did."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(entries, board(open_=(1650,)), capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "retry"


def test_stale_cache_never_overrides_a_positive_landed_reading():
    """Staleness only ever softens a NEGATIVE `landed` reading — a stale
    cache that already shows the issue merged/closed is still trusted
    outright and reconciles straight to `done`, same as always."""
    from coord.drive_queue import ISSUE_CACHE_STALE_CEILING_S

    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    facts = IssueFacts(
        known=True, issue_state="closed",
        issue_synced_at=NOW - ISSUE_CACHE_STALE_CEILING_S - 1.0,
    )
    stale_but_closed = BoardView(issues={entry_key(REPO, 1650): facts})
    plan = plan_tick(entries, stale_but_closed, capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "done"


def test_a_parked_entry_resumes_to_waiting_and_launches_once_ci_reports():
    """Acceptance: a parked entry resumes automatically on a later tick once
    checks report, with no operator command — modelled here as the SAME
    entry, now persisted as `parked`, ticked again against a board that no
    longer shows `merge_ci_pending` for it."""
    entries = [entry(1650, position=3, state="parked", attempts=0)]
    plan = plan_tick(entries, board(), capacity=1)  # ci_pending cleared
    resumed = [r for r in plan.reconciles if r.key == entry_key(REPO, 1650)]
    assert [r.outcome for r in resumed] == ["resumed"]
    assert resumed[0].updates["state"] == STATE_WAITING
    # #2273 post-review: resets `attempts` to 0 on resume, same as #2230's
    # blocked-resume — positive evidence the gate cleared, so the NEXT
    # launch (if this one also dies) must not be paced against a stale
    # attempt count left over from before this entry ever parked.
    assert resumed[0].updates["attempts"] == 0
    # …and it falls straight into this SAME tick's launch selection — no
    # human, no separate tick required.
    assert plan.launch is not None and plan.launch.issue == 1650


def test_a_still_parked_entry_is_not_relaunched_while_ci_is_still_pending():
    entries = [entry(1650, position=3, state="parked", attempts=0)]
    plan = plan_tick(entries, board(ci_pending=(1650,)), capacity=1)
    assert plan.reconciles == ()  # still gated — nothing to report or write
    assert plan.launch is None


# ── #2347: rewrite `last_reason` while still parked, when the real cause has
# become "GitHub unreachable" ────────────────────────────────────────────────
#
# The gap: #1891/#1892's "CONFIRMED still shut ⇒ no reconcile, no write,
# nothing to report" rule (see `test_a_still_parked_entry_is_not_relaunched_
# while_ci_is_still_pending` above) is correct for a genuine ongoing wait —
# but leaves `last_reason` FROZEN at whatever it said when the entry first
# parked, even across a run of *unrelated* transient GitHub API failures on
# every later tick's own re-check. The observed incident: a stale "CI
# running: … launched 1691s ago" reason survived a run of HTTP 503s for most
# of `PARK_STALE_SECONDS` with no operator-visible signal that GitHub — not
# CI — was the actual blocker. `live_ci_gate_reason` carries this tick's
# fresh reading through so the still-parked entry's `last_reason` can be
# corrected without resuming it or spending an attempt.


def test_plan_tick_rewrites_last_reason_when_still_parked_but_now_unreadable():
    entries = [
        entry(
            2347, position=3, state="parked", attempts=0,
            last_reason="CI running: build, lint (launched 1691s ago)",
        )
    ]
    live_reason = (
        "CI unreadable: coord: could not read CI status for acme/api#99 "
        "(HTTP 503) (unknown) — GitHub could not be reached to read CI "
        "status; this is not a CI result"
    )
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        live_ci_gate={entry_key(REPO, 2347): True},
        live_ci_gate_reason={entry_key(REPO, 2347): live_reason},
    )
    reconciles = [r for r in plan.reconciles if r.key == entry_key(REPO, 2347)]
    assert [r.outcome for r in reconciles] == ["reparked"]
    reconcile = reconciles[0]
    assert "state" not in reconcile.updates  # stays parked — no state write
    assert "attempts" not in reconcile.updates  # no attempt spent
    assert "GitHub could not be reached" in reconcile.updates["last_reason"]
    assert plan.launch is None


def test_plan_tick_does_not_rewrite_when_the_reason_is_already_current():
    """No duplicate reconcile spam once `last_reason` already reflects the
    live GitHub-unreachable reading."""
    live_reason = "CI unreadable: coord: could not read CI status (unknown)"
    entries = [
        entry(2347, position=3, state="parked", attempts=0, last_reason=live_reason)
    ]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        live_ci_gate={entry_key(REPO, 2347): True},
        live_ci_gate_reason={entry_key(REPO, 2347): live_reason},
    )
    assert not any(r.key == entry_key(REPO, 2347) for r in plan.reconciles)


def test_plan_tick_still_reports_nothing_with_no_live_reason_supplied():
    """Baseline unchanged: absent `live_ci_gate_reason` (the entry isn't
    CI-unreadable, or the shell's live check couldn't classify it) keeps
    #1891/#1892's original "still shut ⇒ no reconcile, no write" behaviour —
    #2347 only ADDS a narrower case, never removes the baseline."""
    entries = [
        entry(
            2347, position=3, state="parked", attempts=0,
            last_reason="CI running: build, lint",
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        live_ci_gate={entry_key(REPO, 2347): True},
    )
    assert not any(r.key == entry_key(REPO, 2347) for r in plan.reconciles)


def test_plan_tick_does_not_rewrite_a_still_pending_reason_as_unreadable():
    """Only a live reading that is ITSELF `CI_UNREADABLE_PREFIX`-shaped
    triggers the rewrite — a fresh, still-genuinely-pending reading (the
    live re-check succeeded, CI is simply still running) must not be
    misread as the #2347 case."""
    entries = [
        entry(
            2347, position=3, state="parked", attempts=0,
            last_reason="CI running: build, lint",
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        live_ci_gate={entry_key(REPO, 2347): True},
        live_ci_gate_reason={entry_key(REPO, 2347): "CI running: build, lint, windows"},
    )
    assert not any(r.key == entry_key(REPO, 2347) for r in plan.reconciles)


# ── #2556: a terminal (not just pending) live CI reading must resume a
# `parked` entry, and must do so even at capacity ──────────────────────────
#
# The gap #2347 left behind: `live_ci_gate[key] = True` means only "the fresh
# read isn't PLAN_READY" — true both while checks are still genuinely running
# AND once they've reported a confirmed FAILURE. Before this, both shapes hit
# the same "still shut ⇒ stay parked" branch, and only the narrower
# `CI_UNREADABLE_PREFIX` shape got its `last_reason` rewritten. A completed,
# failing run was therefore indistinguishable from a slow one — coord-portal
# #131 sat parked 1h40m past its watched check reporting FAILURE, with the
# `last_reason` still reading "CI running: ..." the whole time.


def test_a_parked_entry_resumes_on_a_confirmed_ci_failure():
    """The core regression: a fresh, terminal ("CI failed: ...") live reading
    must resume the entry from `parked`, not re-confirm the park — so it
    falls into the normal `waiting`/launch path and a relaunched `coord
    drive` can route it through the existing checks_failed handling."""
    entries = [
        entry(
            2556, position=3, state="parked", attempts=0,
            last_reason="CI running: e2e smoke (playwright), launched 2789s ago",
        )
    ]
    live_reason = "CI failed: e2e smoke (playwright) (FAILURE)"
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        live_ci_gate={entry_key(REPO, 2556): True},
        live_ci_gate_reason={entry_key(REPO, 2556): live_reason},
    )
    resumed = [r for r in plan.reconciles if r.key == entry_key(REPO, 2556)]
    assert [r.outcome for r in resumed] == ["resumed"]
    assert resumed[0].updates["state"] == STATE_WAITING
    # No attempt spent — a fresh GitHub read is not a failed launch attempt.
    assert resumed[0].updates["attempts"] == 0
    assert "CI failed" in resumed[0].updates["last_reason"]
    # Falls straight into this SAME tick's launch selection.
    assert plan.launch is not None and plan.launch.issue == 2556


def test_a_parked_entry_resumes_on_confirmed_ci_failure_even_at_capacity():
    """Acceptance: this re-evaluation happens even when the fleet is fully
    occupied — #1891 step 1b runs before the capacity check, not after, so a
    full fleet must never freeze a parked row that has real evidence to act
    on."""
    running = running_since(1762, 5.0)
    parked = entry(
        2556, position=3, state="parked", attempts=0,
        last_reason="CI running: e2e smoke (playwright), launched 2789s ago",
    )
    live_reason = "CI failed: e2e smoke (playwright) (FAILURE)"
    plan = plan_tick(
        [running, parked],
        board(sessions=(1762,)),
        capacity=1,  # the one slot is already occupied by `running`
        now=NOW,
        live_ci_gate={entry_key(REPO, 2556): True},
        live_ci_gate_reason={entry_key(REPO, 2556): live_reason},
    )
    assert plan.occupied == 1
    assert plan.free_slots == 0
    resumed = [r for r in plan.reconciles if r.key == entry_key(REPO, 2556)]
    assert [r.outcome for r in resumed] == ["resumed"]
    assert resumed[0].updates["state"] == STATE_WAITING
    # No free slot, so nothing launches this tick — but the row itself has
    # left `parked`, which is the whole point: it no longer wedges silently.
    assert plan.launch is None


def test_a_parked_entry_still_stays_parked_while_genuinely_pending():
    """Baseline unchanged: a fresh reading that is STILL `CI_PENDING_PREFIX`
    shaped (checks exist, still running) must not be mistaken for a terminal
    read — this is the ordinary #1891/#2182 "still shut" case."""
    entries = [
        entry(
            2556, position=3, state="parked", attempts=0,
            last_reason="CI running: e2e smoke (playwright), launched 2789s ago",
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        live_ci_gate={entry_key(REPO, 2556): True},
        live_ci_gate_reason={
            entry_key(REPO, 2556): "CI running: e2e smoke (playwright)"
        },
    )
    assert not any(r.key == entry_key(REPO, 2556) for r in plan.reconciles)
    assert plan.launch is None


# ── #2158: a park that cannot refresh itself must age out ──────────────────


def test_a_park_on_an_unrefreshable_reading_ages_out_to_waiting():
    """THE #2158 regression, at the decision level.

    `merge_ci_pending` here is `merge_ci_pending_live=False` — it came only
    from the raw `merge_queue` row's persisted `error`, which no read path
    rewrites. Nothing on this tick's lane can ever refresh it (the board has
    no `merge_plan` section — the daemon-host tick — or the plan carried no
    rollup), so past `PARK_STALE_SECONDS` the tick stops believing it rather
    than holding the entry forever.
    """
    entries = [
        entry(
            2138, position=3, state="parked", attempts=0,
            last_reason="CI running: test (3.12) — parking without spending an attempt",
            reason_at=NOW - PARK_STALE_SECONDS - 60,
        )
    ]
    plan = plan_tick(entries, board(ci_pending=(2138,)), capacity=1, now=NOW)
    resumed = [r for r in plan.reconciles if r.key == entry_key(REPO, 2138)]
    assert [r.outcome for r in resumed] == ["resumed"]
    assert resumed[0].updates["state"] == STATE_WAITING
    # #2273 post-review: see the #1891 resume test above — same reset.
    assert resumed[0].updates["attempts"] == 0
    assert "#2158" in resumed[0].reason
    # It does NOT claim CI reported — nothing here knows that.
    assert "have reported" not in resumed[0].reason
    # …and falls into this same tick's launch selection.
    assert plan.launch is not None and plan.launch.issue == 2138


def test_a_park_on_an_unrefreshable_reading_is_held_until_the_ceiling():
    """No hot loop: the ceiling is a backstop, not a second CI timeout. A
    park younger than it stays exactly where it is."""
    entries = [
        entry(
            2138, position=3, state="parked", attempts=0,
            reason_at=NOW - PARK_STALE_SECONDS + 60,
        )
    ]
    plan = plan_tick(entries, board(ci_pending=(2138,)), capacity=1, now=NOW)
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_park_on_a_live_plan_reason_never_ages_out():
    """A reading the board re-derives on every build is not stale, however
    old the park is — it will go false by itself the moment CI reports, and
    resuming over a live objection is the hot loop #1891 exists to avoid."""
    entries = [
        entry(
            2138, position=3, state="parked", attempts=0,
            reason_at=NOW - 30 * 3600,  # 30 hours, far past the ceiling
        )
    ]
    plan = plan_tick(entries, board(ci_pending_live=(2138,)), capacity=1, now=NOW)
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_park_with_no_capture_time_stays_parked():
    """Fail closed on an unmeasurable age: a row predating #2133's `reason_at`
    (or one whose `last_reason` is still '') must degrade to today's
    behaviour, not to a park that expires by accident."""
    entries = [entry(2138, position=3, state="parked", attempts=0, reason_at=None)]
    plan = plan_tick(entries, board(ci_pending=(2138,)), capacity=1, now=NOW)
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_park_stamped_in_the_future_stays_parked():
    """A clock that jumped backwards must not expire a park it cannot age."""
    entries = [
        entry(2138, position=3, state="parked", attempts=0, reason_at=NOW + 10_000)
    ]
    plan = plan_tick(entries, board(ci_pending=(2138,)), capacity=1, now=NOW)
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_pure_logic_tick_with_no_clock_never_expires_a_park():
    """`plan_tick` still reads no clock of its own — a caller that passes none
    gets the pre-#2158 behaviour, not an entry aged against `None`."""
    entries = [entry(2138, position=3, state="parked", attempts=0, reason_at=1.0)]
    plan = plan_tick(entries, board(ci_pending=(2138,)), capacity=1)
    assert plan.reconciles == ()
    assert plan.launch is None


def test_an_aged_gate_a_park_is_still_gated_on_the_human():
    """#2063 stays fail-closed THROUGH the #2158 expiry: a Gate-A park waits
    on a human, not on CI, so ageing the CI reading out must not release it.
    """
    from coord import gate_a

    marker = f"parked ... {gate_a.park_marker('api', 37)}"
    entries = [
        entry(
            2138, position=3, state="parked", attempts=0,
            last_reason=marker,
            reason_at=NOW - PARK_STALE_SECONDS - 60,
        )
    ]
    plan = plan_tick(
        entries,
        board(ci_pending=(2138,)),
        capacity=1,
        now=NOW,
        gate_a_pending={entry_key(REPO, 2138): True},
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_parked_entry_that_lands_while_parked_reconciles_to_done():
    entries = [entry(1650, position=3, state="parked", attempts=0)]
    plan = plan_tick(entries, board(merged=(1650,), ci_pending=(1650,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE
    assert plan.launch is None


# ═══════════════════════════════════════════════════════════════════════════
# #2234: a policy refusal — a worker that reaped `coord.agent.REFUSED_POLICY`
# (clean exit, 0 commits, its own final message cites a standing repo-rule
# prohibition) — parks like Gate-A (#2063) rather than blocking like a
# genuine #1844 pre-dispatch refusal. UNLIKE Gate-A it never resumes itself:
# a Gate-A park waits on a human VERDICT that can arrive; this waits on a
# human doing coordinator-side work that nothing on the board signals when
# it's done, so the only symmetry with Gate-A is "park instead of blocked,
# no attempt spent" — see coord.models.is_policy_refusal_reason's docstring.
# ═══════════════════════════════════════════════════════════════════════════

POLICY_REFUSAL_REASON = (
    "drive exited for claude-coordinator#2195 (exit_code=1): work "
    "b1a090a5e011 refused on a standing repo-rule prohibition rather than "
    "doing the dispatched work — the worker did the CORRECT thing (#2234). "
    "[refused-by-policy #2234]"
)


def test_a_policy_refusal_parks_without_spending_an_attempt():
    """The #2234 acceptance criterion, asserted the way #1844's sibling test
    does: on the attempt counter AND the terminal bucket, not just the verb."""
    entries = [entry(2195, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 2195): POLICY_REFUSAL_REASON},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.updates["state"] == "parked"
    assert "attempts" not in reconcile.updates
    assert plan.blocked == ()  # NOT terminal `blocked`
    assert plan.launch is None
    assert POLICY_REFUSAL_REASON in reconcile.reason
    assert POLICY_REFUSAL_REASON in reconcile.updates["last_reason"]


def test_a_policy_refusal_park_reason_names_a_remedy_that_actually_clears_it():
    """#2871: before this fix, the printed remedy (`coord drive-queue
    remove` once handled) was misleading — `coord.drive.decide()` re-read
    the SAME stale `refused_policy` row on every relaunch regardless of
    what the issue said by then, so `remove`+`add` looked like the fix but
    did nothing. The park reason must name the precondition that actually
    matters (retargeting the issue) rather than pure queue surgery."""
    entries = [entry(2195, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 2195): POLICY_REFUSAL_REASON},
    )
    reason = plan.reconciles[0].reason
    assert "retarget the issue" in reason
    assert "dispatches fresh work automatically" in reason


def test_a_policy_refusal_parks_even_on_a_fresh_entrys_first_tick():
    entries = [entry(2195, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 2195): POLICY_REFUSAL_REASON},
    )
    assert plan.reconciles[0].outcome == "parked"
    assert plan.blocked == ()
    assert plan.launch is None


def test_a_policy_refusal_deep_into_the_attempt_budget_still_spends_none():
    entries = [
        entry(2195, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 2195): POLICY_REFUSAL_REASON},
    )
    assert plan.reconciles[0].outcome == "parked"  # not "exhausted"
    assert plan.blocked == ()


def test_a_parked_policy_refusal_does_not_auto_resume_next_tick():
    """The bug this fix exists to prevent: a parked entry with no
    `merge_ci_pending` reads exactly like a CI park whose gate has cleared,
    and the pre-#2234 pre-pass would flip it straight back to `waiting` —
    relaunching `coord drive` into the identical refusal every tick,
    forever, without ever spending an attempt or ever stopping either."""
    entries = [
        entry(2195, position=3, state="parked", attempts=0,
              last_reason=POLICY_REFUSAL_REASON)
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()  # left alone — still parked
    assert plan.launch is None


def test_a_parked_policy_refusal_stays_parked_through_the_2158_ceiling():
    """Unlike a CI park, this never ages out — there is no refreshable
    reading; the standing rule it names does not get less standing with
    time, so #2158's staleness ceiling must not apply to it."""
    entries = [
        entry(
            2195, position=3, state="parked", attempts=0,
            last_reason=POLICY_REFUSAL_REASON,
            reason_at=NOW - PARK_STALE_SECONDS - 60,
        )
    ]
    plan = plan_tick(entries, board(), capacity=1, now=NOW)
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_policy_refusal_still_reconciles_to_done_if_it_lands_by_hand():
    """The #2055 landed-check still applies on top of #2234: a human doing
    the coordinator-side work and merging it out of band must not leave the
    entry parked forever — it is re-checked against the board like every
    other parked entry."""
    entries = [entry(2195, position=3, state="parked", attempts=0,
                      last_reason=POLICY_REFUSAL_REASON)]
    plan = plan_tick(entries, board(merged=(2195,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE


# ═══════════════════════════════════════════════════════════════════════════
# #3164: a premise refusal — a worker that reaped `coord.agent.
# REFUSED_PREMISE` (clean exit, 0 commits, its own final message reports an
# investigated, refuted issue premise rather than a repo-rule prohibition) —
# parks exactly like a policy refusal (#2234) above: same no-attempt-spent
# accounting, same "never auto-resumes" posture. The ONLY thing that differs
# is the remediation TEXT — it must not suggest a title retarget, since
# rewriting a title cannot make a missing prerequisite exist. This is a
# classification and messaging change, not a control-flow change (per the
# issue's own framing), so most of these tests are the #2234 suite above
# with the reason swapped — the point is proving the control flow really did
# come along unchanged.
# ═══════════════════════════════════════════════════════════════════════════

PREMISE_REFUSAL_REASON = (
    "drive exited for quadraui#812 (exit_code=1): work 721861c90bf3 refused "
    "on the issue's own false premise rather than doing the dispatched "
    "work — the worker did the CORRECT thing (#3164). "
    f"{PREMISE_REFUSAL_MARKER}"
)


def test_a_premise_refusal_parks_without_spending_an_attempt():
    """AC3: the same #2234-style acceptance criterion, asserted the same
    way — on the attempt counter AND the terminal bucket, not just the verb."""
    entries = [entry(812, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 812): PREMISE_REFUSAL_REASON},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.updates["state"] == "parked"
    assert "attempts" not in reconcile.updates
    assert plan.blocked == ()  # NOT terminal `blocked`
    assert plan.launch is None
    assert PREMISE_REFUSAL_REASON in reconcile.reason
    assert PREMISE_REFUSAL_REASON in reconcile.updates["last_reason"]


def test_a_premise_refusal_park_reason_does_not_suggest_a_retarget():
    """AC2: the #3164 headline fix. A policy refusal's park reason correctly
    tells the operator to retarget the issue's title — but that advice is
    actively wrong for a premise refusal (no title fixes a missing
    prerequisite), so the reason text must say something ELSE entirely."""
    entries = [entry(812, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 812): PREMISE_REFUSAL_REASON},
    )
    reason = plan.reconciles[0].reason
    assert "retarget" not in reason
    assert "rewrite its title" not in reason
    assert "Re-scope or close the issue" in reason
    assert "after=" in reason


def test_a_premise_refusal_parks_even_on_a_fresh_entrys_first_tick():
    entries = [entry(812, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 812): PREMISE_REFUSAL_REASON},
    )
    assert plan.reconciles[0].outcome == "parked"
    assert plan.blocked == ()
    assert plan.launch is None


def test_a_premise_refusal_deep_into_the_attempt_budget_still_spends_none():
    entries = [
        entry(812, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 812): PREMISE_REFUSAL_REASON},
    )
    assert plan.reconciles[0].outcome == "parked"  # not "exhausted"
    assert plan.blocked == ()


def test_a_parked_premise_refusal_does_not_auto_resume_next_tick():
    """Mirrors the #2234 policy-park regression guard: a parked entry with
    no `merge_ci_pending` reads exactly like a CI park whose gate has
    cleared, and without the #3164 pre-pass check this would flip straight
    back to `waiting` and relaunch into the identical refusal forever."""
    entries = [
        entry(812, position=3, state="parked", attempts=0,
              last_reason=PREMISE_REFUSAL_REASON)
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()  # left alone — still parked
    assert plan.launch is None


def test_a_parked_premise_refusal_stays_parked_through_the_2158_ceiling():
    """Unlike a CI park, this never ages out — the missing prerequisite it
    names does not start existing on a timer, so #2158's staleness ceiling
    must not apply to it either."""
    entries = [
        entry(
            812, position=3, state="parked", attempts=0,
            last_reason=PREMISE_REFUSAL_REASON,
            reason_at=NOW - PARK_STALE_SECONDS - 60,
        )
    ]
    plan = plan_tick(entries, board(), capacity=1, now=NOW)
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_premise_refusal_still_reconciles_to_done_if_it_lands_by_hand():
    """AC4 (round-trip): the #2055 landed-check still applies on top of
    #3164 — a human re-scoping the issue and merging it out of band must
    not leave the entry parked forever."""
    entries = [entry(812, position=3, state="parked", attempts=0,
                      last_reason=PREMISE_REFUSAL_REASON)]
    plan = plan_tick(entries, board(merged=(812,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE


def test_a_premise_refusal_and_a_policy_refusal_are_never_conflated():
    """AC4: both verdicts round-trip through the SAME queue-row mechanism
    (parked state + last_reason text) but must stay texually distinguishable
    from each other — an operator (or `coord drive-queue list`) reading
    `last_reason` must be able to tell which one this is."""
    entries = [
        entry(812, position=1, state=STATE_RUNNING, attempts=0),
        entry(2195, position=2, state=STATE_RUNNING, attempts=0),
    ]
    plan = plan_tick(
        entries, board(), capacity=2,
        exit_reasons={
            entry_key(REPO, 812): PREMISE_REFUSAL_REASON,
            entry_key(REPO, 2195): POLICY_REFUSAL_REASON,
        },
    )
    by_key = {r.key: r for r in plan.reconciles}
    premise_reason = by_key[entry_key(REPO, 812)].reason
    policy_reason = by_key[entry_key(REPO, 2195)].reason
    assert premise_reason != policy_reason
    assert "retarget" not in premise_reason
    assert "retarget" in policy_reason


# ═══════════════════════════════════════════════════════════════════════════
# #3931 item 3: a needs-decomposition leg — a worker that reaped
# `coord.agent.NEEDS_DECOMPOSITION` (clean exit, 0 commits, its own final
# message or `WORK_OUTCOME:` marker concludes the issue needs epic
# decomposition) — parks exactly like a premise refusal above: same
# no-attempt-spent accounting, same "never auto-resumes" posture. #3996:
# unlike the original #3931 cut, this park is no longer a dead end — the
# remedy text names decompose + close/re-scope AND the same two escape
# hatches `refused_policy`/`refused_premise` already have (an automatic
# retarget-staleness check in `coord.drive.decide()`, or `clear-refusal`'s
# manual recheck) — see tests/test_drive.py's `needs_decomposition` section
# for the `decide()` half of this.
# ═══════════════════════════════════════════════════════════════════════════

NEEDS_DECOMPOSITION_REASON = (
    "drive exited for quadraui#3922 (exit_code=1): work 70028f73bfbb "
    "concluded the issue needs epic decomposition rather than one leg of "
    "work — the worker did the CORRECT thing (#3931). "
    f"{NEEDS_DECOMPOSITION_MARKER}"
)


def test_a_needs_decomposition_leg_parks_without_spending_an_attempt():
    entries = [entry(3922, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 3922): NEEDS_DECOMPOSITION_REASON},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.updates["state"] == "parked"
    assert "attempts" not in reconcile.updates
    assert plan.blocked == ()  # NOT terminal `blocked`
    assert plan.launch is None  # NOT relaunched — this is item 3's whole point
    assert NEEDS_DECOMPOSITION_REASON in reconcile.reason
    assert NEEDS_DECOMPOSITION_REASON in reconcile.updates["last_reason"]


def test_a_needs_decomposition_park_reason_names_both_escape_hatches():
    """#3996: the park is no longer a dead end — the reason text must name
    BOTH ways the coordinator can clear it once the issue is actually
    decomposed/re-scoped: an automatic retarget (title rewrite) or the
    manual `clear-refusal`."""
    entries = [entry(3922, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 3922): NEEDS_DECOMPOSITION_REASON},
    )
    reason = plan.reconciles[0].reason
    assert "retarget" in reason.lower()
    assert "clear-refusal" in reason
    assert "decompose" in reason


def test_a_parked_needs_decomposition_leg_does_not_auto_resume_next_tick():
    """Without the #3931 pre-pass check this reads exactly like a cleared
    CI park and would flip back to `waiting`, relaunching into the identical
    split proposal every tick — #3922's incident (three legs, ~$0.90, same
    answer) replayed forever."""
    entries = [
        entry(3922, position=3, state="parked", attempts=0,
              last_reason=NEEDS_DECOMPOSITION_REASON)
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()  # left alone — still parked
    assert plan.launch is None


def test_a_parked_needs_decomposition_leg_still_reconciles_to_done_if_it_lands_by_hand():
    """A human decomposing the issue and merging it out of band must not
    leave the entry parked forever — the #2055 landed-check still applies."""
    entries = [entry(3922, position=3, state="parked", attempts=0,
                      last_reason=NEEDS_DECOMPOSITION_REASON)]
    plan = plan_tick(entries, board(merged=(3922,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE


def test_a_needs_decomposition_leg_and_a_premise_refusal_are_never_conflated():
    entries = [
        entry(3922, position=1, state=STATE_RUNNING, attempts=0),
        entry(812, position=2, state=STATE_RUNNING, attempts=0),
    ]
    plan = plan_tick(
        entries, board(), capacity=2,
        exit_reasons={
            entry_key(REPO, 3922): NEEDS_DECOMPOSITION_REASON,
            entry_key(REPO, 812): PREMISE_REFUSAL_REASON,
        },
    )
    by_key = {r.key: r for r in plan.reconciles}
    decomp_reason = by_key[entry_key(REPO, 3922)].reason
    premise_reason = by_key[entry_key(REPO, 812)].reason
    assert decomp_reason != premise_reason
    assert "decompose" in decomp_reason
    assert "decompose" not in premise_reason


# ═══════════════════════════════════════════════════════════════════════════
# #3977: an upstream-gap park — `coord.upstream_gaps._park_queue_row` writes
# `UPSTREAM_GAP_PARK_MARKER` into a downstream row's `last_reason` directly
# (never through `coord.drive.decide`'s `exit_reasons`/`own_reason` path the
# three parks above go through, since this one fires from a coordinator-side
# gap check, not a worker leg's own exit), when a symbol the worker named
# turned out to be on the upstream default branch already — unreleased, not
# missing — or a dedup match closed too recently to trust a re-file. Same
# "no external verdict to poll for" posture as a policy/premise refusal or a
# needs-decomposition park: nothing on the board signals a release landing
# or a coordinator's confirmation, so this must never auto-resume either.
# ═══════════════════════════════════════════════════════════════════════════

UPSTREAM_GAP_PARK_REASON = (
    "blocked on upstream quadraui release: `RowAlign` (layout.rs:1) already "
    f"on quadraui@main, unreleased {UPSTREAM_GAP_PARK_MARKER}"
)


def test_a_parked_upstream_gap_does_not_auto_resume_next_tick():
    """Without the #3977 pre-pass check this reads exactly like a cleared
    CI park (this row was never in the merge queue) and would flip back to
    `waiting` with `attempts` reset, relaunching a worker straight into
    re-emitting the identical marker every tick — the park/relaunch bounce
    #2234's own comment (the sibling check right above this one in
    production code) exists to prevent, replayed here for a park written
    outside `coord/drive_queue.py` entirely."""
    entries = [
        entry(2114, position=3, state="parked", attempts=0,
              last_reason=UPSTREAM_GAP_PARK_REASON)
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()  # left alone — still parked
    assert plan.launch is None


def test_a_parked_upstream_gap_still_reconciles_to_done_if_it_lands_by_hand():
    """A human confirming the release landed and merging out of band must
    not leave the entry parked forever — the #2055 landed-check still
    applies on top of #3977, same as every other park shape."""
    entries = [entry(2114, position=3, state="parked", attempts=0,
                      last_reason=UPSTREAM_GAP_PARK_REASON)]
    plan = plan_tick(entries, board(merged=(2114,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE


# ═══════════════════════════════════════════════════════════════════════════
# #3931 item 4: an `after=` pre-req parked `refused_premise` on the
# "already implemented" finding satisfies its dependent immediately.
#
# Before this, a dependent chained `--after` an already-done park read
# "waiting on {dep} (queued, parked)" forever — correct that nothing was
# dispatching the pre-req (an operator's `clear-refusal` is needed before
# THAT row un-parks), wrong that the dependent had anything left to wait
# for: the whole reason for the park is that the prerequisite already
# exists. `IssueFacts.already_done` (set by `build_board_view` off the
# SAME `completion_summary` column every other board-derived field reads)
# is what `_resolve_prereqs` now checks alongside `facts.landed`.
# ═══════════════════════════════════════════════════════════════════════════


def test_after_prereq_parked_as_already_done_satisfies_its_dependent():
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_PARKED, attempts=0,
              last_reason=f"already implemented — {PREMISE_REFUSAL_MARKER}"),
        entry(1654, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(entries, board(already_done=(1650,)), capacity=2)
    assert plan.launch is not None and plan.launch.issue == 1654
    # The dependent itself must not show up as blocked/deferred by its
    # already-done pre-req — nothing to reconcile about it this tick.
    assert not any(r.key == entry_key(REPO, 1654) for r in plan.reconciles)


def test_after_prereq_parked_as_a_generic_premise_refusal_still_waits():
    """The negative case: a GENERIC premise refusal (prerequisite unmet, not
    already satisfied) must NOT release a dependent — the dependent
    genuinely has nothing to build against yet, same as before #3931."""
    dep_key = entry_key(REPO, 812)
    entries = [
        entry(812, position=0, state=STATE_PARKED, attempts=0,
              last_reason=f"prerequisite unmet — {PREMISE_REFUSAL_MARKER}"),
        entry(1654, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(entries, board(), capacity=2)
    assert plan.launch is None


def test_after_prereq_parked_as_already_done_then_reopened_does_not_release_dependent():
    """#3384's `reopened` override, replayed through the #3931 `already_done`
    door: `already_done` is read off a HISTORICAL `refused_premise` row's
    `completion_summary` and is never invalidated on its own, so if the
    issue is later reopened — GitHub's own witness that the earlier finding
    did not actually finish the work — this must stop releasing the
    dependent, exactly like `IssueFacts.landed`'s own `reopened` override.
    Without this, claude-coordinator#3380's incident (every entry gated
    `--after` it released anyway) replays through the new door."""
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_PARKED, attempts=0,
              last_reason=f"already implemented — {PREMISE_REFUSAL_MARKER}"),
        entry(1654, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(
        entries, board(already_done=(1650,), reopened=(1650,)), capacity=2,
    )
    assert plan.launch is None


# ═══════════════════════════════════════════════════════════════════════════
# #2977: a throttle-SKIPPED `gh` call — `_gh`'s pre-call guard found a shared
# GitHub rate-limit backoff (coord.github_throttle) already active and
# raised `GhRateLimitError(from_cache=True)` WITHOUT ever making a network
# call — must not be charged like a real dispatch failure. It parks (like
# Gate-A/policy above) rather than blocking, spends no attempt, AND —
# unlike Gate-A/policy, which wait on an external verdict — resumes itself
# the instant the embedded wall-clock `until=` timestamp passes, no live
# re-check and no operator action needed. coord-portal#161, 2026-08-30: two
# such skips in a row parked the keystone of a 9-entry milestone.
# ═══════════════════════════════════════════════════════════════════════════


def _throttle_skip_reason(*, now: float, retry_after_s: float = 59.0) -> str:
    """A realistic `own_reason` string for a `running` entry whose launch
    died on a throttle-skipped `coord assign` — i.e. exactly what
    `coord/commands/drive_queue.py`'s `_fetch_exit_reasons` would read back
    from the `drive_exited` audit row once `coord.drive.Driver._spawn`
    folds the child's stderr (built by `coord/commands/dispatch.py`'s
    `assign` command from `github_ops.format_throttle_skip_reason`) into
    the summary — see this module's own #2977 comment for the full chain.
    """
    from coord.github_ops import GhRateLimitError, format_throttle_skip_reason

    exc = GhRateLimitError(
        "gh issue view 161 --repo JDonaghy/coord-portal --json "
        "number,title,body,state,milestone,labels skipped: GitHub "
        "secondary_rate_limit backoff active for "
        f"{retry_after_s:.0f}s more (status=403, "
        "request_id=A654:2496C0:1E674B6:66A49BB:6A94A599)",
        status_code=403,
        request_id="A654:2496C0:1E674B6:66A49BB:6A94A599",
        retry_after_s=retry_after_s,
        secondary=True,
        from_cache=True,
    )
    skip_reason = format_throttle_skip_reason(exc, now=now)
    return (
        f"drive exited for {REPO}#161 (exit_code=75): coord assign precision "
        f"{REPO} 161 --driven-by drive:{REPO}#161 exited 75\n   output: "
        f"error: could not fetch issue #161: {skip_reason}"
    )


def test_format_and_parse_throttle_skip_reason_round_trip():
    """The seam `coord/drive_queue.py` actually depends on: the marker and
    the absolute `until=` timestamp `format_throttle_skip_reason` embeds
    must survive being read back by `is_throttle_skip_reason`/
    `parse_throttle_skip_until` with no clock and no I/O."""
    from coord.github_ops import (
        GhRateLimitError,
        format_throttle_skip_reason,
        is_throttle_skip_reason,
        parse_throttle_skip_until,
    )

    exc = GhRateLimitError(
        "gh ... skipped: GitHub secondary_rate_limit backoff active for "
        "10s more (status=403, request_id=abc)",
        retry_after_s=10.0, secondary=True, from_cache=True,
    )
    reason = format_throttle_skip_reason(exc, now=NOW)
    assert is_throttle_skip_reason(reason)
    assert parse_throttle_skip_until(reason) == pytest.approx(NOW + 10.0)
    assert not is_throttle_skip_reason("an ordinary death, nothing to do with gh")
    assert parse_throttle_skip_until("an ordinary death") is None


def test_a_throttle_skipped_gh_call_parks_without_spending_an_attempt():
    reason = _throttle_skip_reason(now=NOW)
    entries = [entry(161, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 161): reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.updates["state"] == STATE_PARKED
    assert "attempts" not in reconcile.updates
    assert plan.blocked == ()  # NOT terminal `blocked`
    assert plan.launch is None


def test_a_throttle_skipped_gh_call_deep_into_the_attempt_budget_still_spends_none():
    reason = _throttle_skip_reason(now=NOW)
    entries = [entry(161, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 161): reason},
    )
    assert plan.reconciles[0].outcome == "parked"  # not "exhausted"
    assert plan.blocked == ()


def test_a_parked_throttle_skip_stays_parked_before_the_backoff_clears():
    reason = _throttle_skip_reason(now=NOW, retry_after_s=120.0)
    entries = [
        entry(161, position=3, state="parked", attempts=0,
              last_reason=reason, reason_at=NOW)
    ]
    plan = plan_tick(entries, board(), capacity=1, now=NOW + 30.0)
    assert plan.reconciles == ()  # still parked — backoff has not cleared yet
    assert plan.launch is None


def test_a_parked_throttle_skip_resumes_the_instant_the_backoff_clears():
    """The acceptance criterion: no operator action, no `remove`+`add` — the
    entry wakes itself exactly when `Backoff.until` passes."""
    reason = _throttle_skip_reason(now=NOW, retry_after_s=59.0)
    entries = [
        entry(161, position=3, state="parked", attempts=1,
              last_reason=reason, reason_at=NOW)
    ]
    plan = plan_tick(entries, board(), capacity=1, now=NOW + 60.0)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0


def test_a_parked_throttle_skip_with_no_clock_never_resumes():
    """`now=None` (a pure-logic caller) must never guess a resume — same
    fail-closed posture #1794's grace window uses for the same input."""
    reason = _throttle_skip_reason(now=NOW, retry_after_s=1.0)
    entries = [
        entry(161, position=3, state="parked", attempts=0, last_reason=reason)
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()


def test_a_parked_throttle_skip_with_unparseable_until_resumes_past_the_2158_ceiling():
    """Defensive: text carrying the marker with no parseable `until=` (a
    hand-edited row, or a future format change) must still be FINITE — never
    a silent infinite park — bounded by the same `PARK_STALE_SECONDS`
    ceiling #2158 already gives the CI park."""
    from coord.github_ops import THROTTLE_SKIP_MARKER

    reason = f"drive exited: {THROTTLE_SKIP_MARKER} gh skipped, no until recorded"
    entries = [
        entry(161, position=3, state="parked", attempts=0,
              last_reason=reason, reason_at=NOW - PARK_STALE_SECONDS - 60)
    ]
    plan = plan_tick(entries, board(), capacity=1, now=NOW)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING


def test_a_throttle_skip_still_reconciles_to_done_if_it_lands_by_hand():
    reason = _throttle_skip_reason(now=NOW)
    entries = [entry(161, position=3, state="parked", attempts=0,
                      last_reason=reason)]
    plan = plan_tick(entries, board(merged=(161,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE


# ═══════════════════════════════════════════════════════════════════════════
# #4353: a Work dispatch refused because every candidate machine is reserved
# for a sole-capability Test leg (#4130) is transient and entirely self-
# clearing — the reservation lifts the instant that Test leg finishes — so
# it must not be charged like a real dispatch failure either. Before this,
# the refusal reached here as an ordinary non-zero exit and fell through to
# the generic `_dispatch_produced_nothing` accounting, spending an attempt;
# two independent rows (quadraui#1943, quadraui#3253) each burned their
# whole 2-attempt budget on it within minutes of each other and parked
# `NEEDS OPERATOR` for a condition that had already cleared by the time
# anyone looked.
# ═══════════════════════════════════════════════════════════════════════════


def _test_reservation_refusal_reason(*, issue: int = 161) -> str:
    """A realistic `own_reason` string for a `running` entry whose launch
    died on `coord.dispatch.route_work_by_test_reservation`'s refusal — i.e.
    what `coord/commands/drive_queue.py`'s `_fetch_exit_reasons` would read
    back from the `drive_exited` audit row once `coord.drive.Driver._spawn`
    folds the child's stderr (`coord/commands/dispatch_workers.py`'s
    `click.echo(f"  dispatch failed: {e}", err=True)` for the plain
    `ValueError` `dispatch()` raises) into the summary — mirrors
    `_throttle_skip_reason`'s shape above for the #2977 park it tests.
    """
    detail = (
        "macmini (reserved for a sole-capability Test leg (#4130)); "
        "dell64 (reserved for a sole-capability Test leg (#4130))"
    )
    refusal = (
        f"no machine can take this {REPO!r} dispatch right now — every "
        f"candidate is reserved for a sole-capability Test leg: {detail} — "
        "nothing dispatched (#4130)"
    )
    return (
        f"drive exited for {REPO}#{issue} (exit_code=1): coord assign "
        f"macmini {REPO} {issue} --driven-by drive:{REPO}#{issue} exited 1\n"
        f"   output: dispatch failed: {refusal}"
    )


def test_a_test_reservation_refusal_parks_without_spending_an_attempt():
    reason = _test_reservation_refusal_reason()
    entries = [entry(161, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 161): reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.updates["state"] == STATE_PARKED
    assert "attempts" not in reconcile.updates
    assert plan.blocked == ()  # NOT terminal `blocked`
    assert plan.launch is None


def test_a_test_reservation_refusal_deep_into_the_attempt_budget_still_spends_none():
    reason = _test_reservation_refusal_reason()
    entries = [entry(161, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 161): reason},
    )
    assert plan.reconciles[0].outcome == "parked"  # not "exhausted"
    assert plan.blocked == ()


def test_a_parked_test_reservation_stays_parked_before_the_backoff_clears():
    reason = _test_reservation_refusal_reason()
    entries = [
        entry(161, position=3, state="parked", attempts=0,
              last_reason=reason, reason_at=NOW)
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        now=NOW + DISPATCH_FAILURE_MIN_BACKOFF_SECONDS - 1.0,
    )
    assert plan.reconciles == ()  # still parked — backoff has not cleared yet
    assert plan.launch is None


def test_a_parked_test_reservation_resumes_once_the_backoff_passes():
    """The acceptance criterion (#4353): no operator action, no `remove` +
    `add` — the row requeues itself once the reservation has had real time
    to clear, with its attempt budget intact."""
    reason = _test_reservation_refusal_reason()
    entries = [
        entry(161, position=3, state="parked", attempts=1,
              last_reason=reason, reason_at=NOW)
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        now=NOW + DISPATCH_FAILURE_MIN_BACKOFF_SECONDS + 1.0,
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0


def test_a_parked_test_reservation_with_no_clock_never_resumes():
    """`now=None` (a pure-logic caller) must never guess a resume — same
    fail-closed posture #1794's grace window and the #2977 throttle-skip
    park use for the same input."""
    reason = _test_reservation_refusal_reason()
    entries = [
        entry(161, position=3, state="parked", attempts=0, last_reason=reason)
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()


def test_a_test_reservation_refusal_still_reconciles_to_done_if_it_lands_by_hand():
    reason = _test_reservation_refusal_reason()
    entries = [entry(161, position=3, state="parked", attempts=0,
                      last_reason=reason)]
    plan = plan_tick(entries, board(merged=(161,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE


# ═══════════════════════════════════════════════════════════════════════════
# A Work/Test dispatch refused because this machine's free disk space is
# below `cargo_cache.free_floor_bytes()` is transient and entirely
# self-clearing — the floor is re-evaluated fresh on every `/assign`
# attempt (`AgentServer._low_disk_reason`) — so it must not be charged like
# a real dispatch failure either. Mirrors the Test-reservation park's own
# test shape above byte-for-byte: same parks-without-spending-an-attempt
# outcome, same backoff-gated resume.
# ═══════════════════════════════════════════════════════════════════════════


def _low_disk_hold_reason(*, issue: int = 171) -> str:
    """A realistic `own_reason` string for a `running` entry whose launch
    died on `AgentServer.assign`'s low-disk refusal — i.e. what
    `coord/commands/drive_queue.py`'s `_fetch_exit_reasons` would read back
    from the `drive_exited` audit row once `coord.drive.Driver._spawn`
    folds the child's stderr into the summary — mirrors
    `_test_reservation_refusal_reason`'s shape above for the Test-
    reservation park it tests.
    """
    from coord.cargo_cache import LOW_DISK_HOLD_MARKER

    refusal = (
        "laptop rejected the assignment: refusing to accept a 'work' "
        "assignment on this machine: free disk space (1.0G) is below the "
        f"10.0G floor (COORD_CARGO_FREE_FLOOR_GB). Retry once space is "
        f"freed. {LOW_DISK_HOLD_MARKER}"
    )
    return (
        f"drive exited for {REPO}#{issue} (exit_code=5): dispatch refused: "
        f"{refusal}"
    )


def test_a_low_disk_hold_refusal_parks_without_spending_an_attempt():
    reason = _low_disk_hold_reason()
    entries = [entry(171, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 171): reason},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.updates["state"] == STATE_PARKED
    assert "attempts" not in reconcile.updates
    assert plan.blocked == ()  # NOT terminal `blocked`
    assert plan.launch is None


def test_a_low_disk_hold_refusal_deep_into_the_attempt_budget_still_spends_none():
    reason = _low_disk_hold_reason()
    entries = [entry(171, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 171): reason},
    )
    assert plan.reconciles[0].outcome == "parked"  # not "exhausted"
    assert plan.blocked == ()


def test_a_parked_low_disk_hold_stays_parked_before_the_backoff_clears():
    reason = _low_disk_hold_reason()
    entries = [
        entry(171, position=3, state="parked", attempts=0,
              last_reason=reason, reason_at=NOW)
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        now=NOW + DISPATCH_FAILURE_MIN_BACKOFF_SECONDS - 1.0,
    )
    assert plan.reconciles == ()  # still parked — backoff has not cleared yet
    assert plan.launch is None


def test_a_parked_low_disk_hold_resumes_once_the_backoff_passes():
    """No operator action, no `remove` + `add` — the row requeues itself
    once the floor has had real time to clear, with its attempt budget
    intact."""
    reason = _low_disk_hold_reason()
    entries = [
        entry(171, position=3, state="parked", attempts=1,
              last_reason=reason, reason_at=NOW)
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        now=NOW + DISPATCH_FAILURE_MIN_BACKOFF_SECONDS + 1.0,
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0


def test_a_parked_low_disk_hold_with_no_clock_never_resumes():
    """`now=None` (a pure-logic caller) must never guess a resume — same
    fail-closed posture the Test-reservation park uses for the same
    input."""
    reason = _low_disk_hold_reason()
    entries = [
        entry(171, position=3, state="parked", attempts=0, last_reason=reason)
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()


def test_a_low_disk_hold_refusal_still_reconciles_to_done_if_it_lands_by_hand():
    reason = _low_disk_hold_reason()
    entries = [entry(171, position=3, state="parked", attempts=0,
                      last_reason=reason)]
    plan = plan_tick(entries, board(merged=(171,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE


# ═══════════════════════════════════════════════════════════════════════════
# #2850: a drive that exits 0 having MERGED must reconcile straight to
# `done`, never `retry` — before this fix, `own_reason` carried the drive's
# own "✓ MERGED — … has landed" text but `_reconcile_running` never read it
# for anything but the gate_a/policy/refused/dead_end special cases, so a
# confirmed-landed drive fell all the way through to the generic "no
# session, no active work, nothing landed" death diagnosis and got
# requeued — the reported vimcode#536 incident. Two independent recoveries,
# reproduced separately: `own_reason` naming a confirmed merge (#2850 fix 1),
# and a live re-check confirming landed independent of `own_reason` (#2850
# fix 2) — and, on the DEPENDENT side, a pre-req's queue row no longer
# shadowing that same live re-check just because it is present and not yet
# `done` (#2850 fix 3).
# ═══════════════════════════════════════════════════════════════════════════

MERGED_OWN_REASON = (
    "drive exited for claude-coordinator#1650 (exit_code=0): ✓ MERGED — "
    f"issue-1650-example has landed on develop\n   {MERGE_LANDED_MARKER}"
)


def test_an_own_reason_confirming_merge_reconciles_to_done_not_retry():
    """#2850 fix 1, the literal reported shape: exit_code=0, `own_reason`
    narrates a confirmed merge — must mark `done` on the FIRST tick that
    observes it, not spend a retry attempt requeuing a launch with nothing
    left to do."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1650): MERGED_OWN_REASON},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE
    assert "attempts" not in reconcile.updates  # never spent
    assert plan.blocked == ()
    assert plan.launch is None


def test_an_own_reason_confirming_a_partial_merge_reconciles_to_merged_partial():
    """#3863: the quadraui#1960/#1963/#1964 incident — the drive's own exit
    already confirms (via a LIVE `verify_merged`) that this landed as a
    merge whose `ISSUE_RESOLUTION:` is `partial`, but the cached board's
    `assignments.status` has not yet flipped `done` -> `merged` (a
    SEPARATE, later write — `coord.reconcile.py`'s own sweep), so
    `facts.merged` is still `False` on the snapshot this tick reads.
    Before the fix this read `facts.merged_partial` as `False` (it
    requires `facts.merged`) and wrote plain `STATE_DONE` — losing the
    "intentionally left open" signal entirely."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries,
        board(merge_resolution={1650: "partial"}),  # NOT in `merged=` — stale cache
        capacity=1,
        exit_reasons={entry_key(REPO, 1650): MERGED_OWN_REASON},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_MERGED_PARTIAL
    assert "attempts" not in reconcile.updates  # never spent
    assert plan.blocked == ()


def test_a_live_recheck_confirming_closed_reconciles_to_done_not_merged_partial():
    """#3863 (review): `_fetch_live_prereq_terminal`'s one live call,
    `work_is_terminal(repo_github, issue_number, "")`, always passes
    `branch=""` (its own #2639 audit comment explains why), so
    `work_is_terminal`'s `elif branch and pr_is_merged(...)` can never
    fire there — a `True` reading in `live_prereq_terminal` is PROVABLY a
    closed-issue confirmation, never a merged-PR one. A stale
    `merge_resolution: partial` left over from an earlier, unrelated merge
    record must NOT turn this into `merged-partial`: a close is `landed`'s
    own "closed wins outright" case — plain `done`, regardless of what an
    earlier merge's resolution said (`IssueFacts.merged_partial`'s own
    docstring excludes the closed case for exactly this reason)."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=0,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    plan = plan_tick(
        entries,
        board(merge_resolution={1650: "partial"}),
        capacity=1,
        now=NOW,
        live_prereq_terminal={entry_key(REPO, 1650): True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE
    assert plan.blocked == ()


def test_a_merge_landed_own_reason_wins_even_deep_into_the_attempt_budget():
    entries = [
        entry(1650, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1650): MERGED_OWN_REASON},
    )
    assert plan.reconciles[0].outcome == "done"  # not "exhausted"
    assert plan.blocked == ()


def test_an_own_reason_that_merely_mentions_merge_without_the_marker_still_retries():
    """The marker, not the human-readable "MERGED" text, is what decides
    this — a reason that talks ABOUT a merge (e.g. a merge-gate failure
    diagnosis) without #2850's `MERGE_LANDED_MARKER` must not be
    misread as a confirmed landing."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=0,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    own_reason = (
        "drive exited for claude-coordinator#1650 (exit_code=1): merge "
        "attempted 3 times without landing."
    )
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        exit_reasons={entry_key(REPO, 1650): own_reason},
    )
    assert plan.reconciles[0].outcome == "retry"


def test_a_live_recheck_marks_a_dead_running_entry_done_with_no_own_reason_at_all():
    """#2850 fix 2: `live_prereq_terminal` is now ALSO consulted for a
    `running` entry's OWN key, independent of whatever (if anything) its
    `own_reason` says — a crash that left no exit reason at all, or an exit
    reason unrelated to landing, must still be caught if a live re-check
    this tick confirms the issue already closed or merged."""
    entries = [
        entry(
            1650,
            state=STATE_RUNNING,
            attempts=0,
            launched_at=NOW - DRIVE_STARTUP_GRACE_SECONDS - 1,
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        live_prereq_terminal={entry_key(REPO, 1650): True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE
    assert plan.blocked == ()


def test_a_dependent_is_released_when_its_queued_but_not_done_prereq_has_live_landed():
    """#2850 fix 3: `_resolve_prereqs`'s `dep_state is not None` branch used
    to return "waiting on {dep} (queued, {dep_state})" unconditionally for
    any state short of `done` — never consulting `live_prereq_terminal`,
    unlike its own final branch for a dep absent from the queue altogether
    (#2602). A pre-req sitting in the queue under ANY other state must
    release its dependent the moment a live re-check confirms it actually
    landed. Position 0 goes to the DEPENDENT (not the pre-req) so a passing
    assertion on ``plan.launch`` is unambiguous — `plan_tick` launches at
    most one entry per tick, position order first, so a `STATE_WAITING`
    pre-req sitting at an earlier position would otherwise win the single
    launch slot on its own unrelated eligibility and mask the very thing
    under test."""
    entries = [
        entry(1654, position=0, after=(entry_key(REPO, 1650),)),
        entry(1650, position=1, state=STATE_WAITING),
    ]
    plan = plan_tick(
        entries, board(), capacity=2,
        live_prereq_terminal={entry_key(REPO, 1650): True},
    )
    assert plan.launch is not None
    assert plan.launch.issue == 1654


def test_a_dependent_is_released_when_its_prereq_is_wrongly_stuck_running():
    """The exact reported incident, reproduced end to end: a pre-req sits in
    a bogus `running` row (a drive that exited 0 having merged, requeued —
    the shape #2850 fixes 1/2 now prevent, but this pins the DEPENDENT side
    even if some other cause ever leaves a pre-req wrongly `running` again).
    A live re-check confirming the pre-req landed must release the
    dependent on THIS tick, whatever the pre-req's own row still claims —
    and the pre-req's own bogus `running` row is corrected in the SAME
    tick, not requeued into yet another relaunch."""
    entries = [
        entry(1650, position=0, state=STATE_RUNNING),
        entry(1654, position=1, after=(entry_key(REPO, 1650),)),
    ]
    plan = plan_tick(
        entries, board(), capacity=2,
        live_prereq_terminal={entry_key(REPO, 1650): True},
    )
    assert plan.launch is not None
    assert plan.launch.issue == 1654
    prereq_reconcile = next(
        r for r in plan.reconciles if r.key == entry_key(REPO, 1650)
    )
    assert prereq_reconcile.outcome == "done"


def test_a_dependent_is_released_when_its_prereq_is_blocked_but_live_landed():
    """Fix 3 pinned in ISOLATION from fix 2: a `blocked` pre-req never goes
    through `_reconcile_running`'s step-1 walk at all (that loop only
    touches `STATE_RUNNING` rows), so `states[dep]` stays `STATE_BLOCKED`
    for the whole tick — the ONLY thing that can release the dependent here
    is `_resolve_prereqs` itself consulting `live_prereq_terminal`. Before
    #2850 this branch (`dep_state in (STATE_BLOCKED, STATE_FAILED)`)
    returned "it will never satisfy" unconditionally, matching #2055's own
    rationale for re-checking a `blocked` pre-req's OWN row — a human can
    merge a blocked issue's work out of band just as easily as a running
    one's."""
    entries = [
        entry(1654, position=0, after=(entry_key(REPO, 1650),)),
        entry(1650, position=1, state=STATE_BLOCKED, attempts=2),
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        live_prereq_terminal={entry_key(REPO, 1650): True},
    )
    assert plan.launch is not None
    assert plan.launch.issue == 1654


# ── #2055: `blocked`/`failed` re-checked against the board too ─────────────
#
# #1891's landed re-check above was `parked`-only. `blocked`/`failed` got no
# such check, so an entry that merges by hand while blocked showed as
# `blocked` forever — the board never asked again. These extend the SAME
# `landed` branch to `blocked`/`failed`, without granting them the `parked`
# branch's CI-pending resume (that would resurrect a gave-up entry for
# dispatch, which is explicitly not the fix). See #1956 for the live
# instance this was spotted from.
# ═══════════════════════════════════════════════════════════════════════════


def test_a_blocked_entry_that_lands_reconciles_to_done():
    entries = [entry(1650, position=3, state=STATE_BLOCKED, attempts=2)]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE
    assert plan.launch is None


def test_a_blocked_entry_that_closed_without_merging_also_reconciles_to_done():
    entries = [entry(1650, position=3, state=STATE_BLOCKED, attempts=2)]
    plan = plan_tick(entries, board(closed=(1650,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE


def test_a_blocked_entrys_reopened_issue_is_not_resurrected_to_done():
    # #3384: the same reopened override applies here — a `blocked` entry
    # whose issue merged and was later reopened for incomplete work must
    # NOT be waved through to `done` on the stale `merged` record.
    entries = [entry(3380, position=3, state=STATE_BLOCKED, attempts=2)]
    plan = plan_tick(
        entries, board(merged=(3380,), reopened=(3380,)), capacity=1
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_still_blocked_entry_is_left_untouched_not_resumed_to_waiting():
    """The whole point of scoping this to the `landed` branch only: a
    blocked entry whose issue has NOT landed must stay blocked — it must
    NOT fall into the `parked` branch's CI-pending resume, which would
    relaunch a gave-up entry outside its attempt budget."""
    entries = [entry(1650, position=3, state=STATE_BLOCKED, attempts=2)]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()  # nothing to report or write
    assert plan.launch is None


def test_a_failed_entry_that_lands_reconciles_to_done():
    entries = [entry(1650, position=3, state=STATE_FAILED, attempts=2)]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE


def test_a_still_failed_entry_is_left_untouched():
    entries = [entry(1650, position=3, state=STATE_FAILED, attempts=2)]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()
    assert plan.launch is None


# ── #2230: `blocked` reconciliation — re-evaluable vs permanent ────────────
#
# quadraui#309 sat `blocked attempts=2` for ~11h while its merge was landable
# for most of that window. These pin the split: a `blocked` entry whose cause
# is a re-evaluable gate reading resumes, with attempts reset, the moment
# that reading clears; a PERMANENTLY-blocked entry (#1844/#2019) never does,
# however clear the gate reads; and an entry with no evidence either way is
# left exactly as untouched as #2055 already pinned above.


def _blocked_entry(issue: int, **kw) -> QueueEntry:
    kw.setdefault("state", STATE_BLOCKED)
    kw.setdefault("attempts", DEFAULT_MAX_ATTEMPTS)
    kw.setdefault(
        "last_reason",
        "drive session died without landing the work, launched 90s ago "
        f"(attempt {DEFAULT_MAX_ATTEMPTS}/{DEFAULT_MAX_ATTEMPTS}) — giving up",
    )
    return entry(issue, **kw)


def test_a_blocked_entry_whose_live_gate_reads_clear_resumes_with_attempts_reset():
    entries = [_blocked_entry(309, position=3, resumes=0)]
    plan = plan_tick(
        entries, board(), capacity=1, live_blocked_gate={entry_key(REPO, 309): False}
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert reconcile.updates["resumes"] == 1
    # …and it falls straight into this SAME tick's launch selection, exactly
    # like a released `parked`/deploy-gate entry already does.
    assert plan.launch is not None and plan.launch.issue == 309


def test_a_blocked_entry_whose_live_gate_still_reads_blocked_stays_blocked():
    entries = [_blocked_entry(309, position=3)]
    plan = plan_tick(
        entries, board(), capacity=1, live_blocked_gate={entry_key(REPO, 309): True}
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_blocked_entry_with_no_gate_evidence_stays_blocked_untouched():
    """No live override, no cached board signal: #2230's sweep never
    guesses — same outcome as pre-#2230 (`test_a_still_blocked_entry_is_left_
    untouched_not_resumed_to_waiting` above), now pinned with the new
    parameter wired in and explicitly empty."""
    entries = [_blocked_entry(309, position=3)]
    plan = plan_tick(entries, board(), capacity=1, live_blocked_gate={})
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_blocked_entry_with_the_2273_dispatch_failure_text_still_resumes_on_a_clear_gate():
    """#2635: `_reconcile_blocked`'s own resume mechanism (`_blocked_gate_
    reading` + `live_blocked_gate`) never consulted `is_pre_dispatch_block_
    reason`/`is_dispatch_failure_reason` in the first place — only
    `is_permanent_block_reason` gates it. Pinning that explicitly, with the
    EXACT #2273 wording named in the claude-coordinator#2569 incident, so a
    future change cannot accidentally wire that text classification into
    this mechanical resume path and re-strand a live entry: the bug #2635
    reports is confined to `coord.commands.drive_queue`'s `list` rendering,
    never this reconcile."""
    entries = [
        _blocked_entry(
            2569,
            position=3,
            last_reason=(
                "drive exited for claude-coordinator#2569 (exit_code=3): "
                "deadline of 240m exceeded (2/2 attempts) — giving up — no "
                "assignment was ever created for this run (#2273): likely "
                "an infrastructure/dispatch-layer failure, not a code defect"
            ),
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, live_blocked_gate={entry_key(REPO, 2569): False}
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert plan.launch is not None and plan.launch.issue == 2569


# ── #2806: "could not read" vs "confirmed still shut" ──────────────────────
#
# vimcode#555 sat `blocked` across four ticks with its merge gate fully clear
# because `_fetch_live_blocked_gate`'s probe came back with no key for it —
# silently, and indistinguishably from a gate the sweep had genuinely
# re-confirmed still shut (both used to collapse into `_reconcile_blocked`
# returning `None`, no report, no write). `live_blocked_unreadable` is the
# shell's way of saying WHICH of the two happened; these pin the split.


def test_a_blocked_entry_the_probe_could_not_read_reports_distinctly():
    """A present `live_blocked_unreadable` note — the shell's live probe was
    attempted against this exact entry and still came back with no gate
    reading — must produce its OWN outcome, distinct from both `resumed` and
    silence, and must not touch `state`/`attempts` (no evidence means no
    relaunch, only a distinct report)."""
    entries = [_blocked_entry(555, position=1)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={
            entry_key(REPO, 555): "no merge-queue row for this entry, even "
            "after the self-heal enqueue attempt"
        },
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "gate_unreadable"
    assert "state" not in reconcile.updates
    assert "could not be read" in reconcile.reason
    assert "no merge-queue row" in reconcile.reason
    assert plan.launch is None


def test_a_blocked_entry_with_no_unreadable_note_stays_exactly_silent():
    """The pre-#2806 shape: no `live_blocked_gate` key AND no
    `live_blocked_unreadable` note (the probe was never even attempted —
    e.g. the whole fetch failed closed before reaching any entry) must
    still render as it always has — nothing to report, nothing to write."""
    entries = [_blocked_entry(555, position=1)]
    plan = plan_tick(
        entries, board(), capacity=1, live_blocked_gate={}, live_blocked_unreadable={}
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_an_unreadable_note_never_overrides_a_confirmed_still_shut_reading():
    """A `live_blocked_gate[key] is True` reading — CONFIRMED still shut —
    must win even if `live_blocked_unreadable` also carries a (stale/
    unrelated) note for the same key: confirmed evidence outranks "could not
    read", which only ever applies when there is no reading at all."""
    entries = [_blocked_entry(555, position=1)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={entry_key(REPO, 555): True},
        live_blocked_unreadable={entry_key(REPO, 555): "stale note"},
    )
    assert plan.reconciles == ()
    assert plan.launch is None


# ── #3460: a CONFIRMED still-shut reading must show its reason, and must ────
# never clobber the entry's original block cause doing so
#
# claude-coordinator#3460 (quadraui#1081): the #2806 sweep's shell used to
# misreport a genuinely still-shut merge gate as an "unconfirmed probe
# failure" (no merge-queue row exists for an entry whose Work fails the
# review/smoke gates — `enqueue_approved_work`'s self-heal can never
# enqueue it). Once the shell correctly classifies this as confirmed-shut
# (`live_blocked_gate[key] is True`) and names why (`live_blocked_gate_
# reason[key]`), `_reconcile_blocked` must show that reason — but the
# original `last_reason` (a #2972 fix-round-ceiling marker, an ordinary
# "exhausted" text, ...) must survive, since later ticks' classifiers read
# only that field.


def test_a_confirmed_still_shut_reading_with_a_reason_surfaces_it_without_dropping_the_original_cause():
    original = (
        "drive session died without landing the work, launched 90s ago "
        "(attempt 2/2) — giving up"
    )
    entries = [_blocked_entry(555, position=1, last_reason=original)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={entry_key(REPO, 555): True},
        live_blocked_gate_reason={
            entry_key(REPO, 555): "review gate — review required but not "
            "approved; smoke gate — test verdict missing"
        },
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "gate_confirmed_shut"
    assert "state" not in reconcile.updates
    # The original cause is still there, verbatim...
    assert original in reconcile.updates["last_reason"]
    # ...with the fresh gate reason layered on top, not replacing it.
    assert "review gate" in reconcile.updates["last_reason"]
    assert "smoke gate" in reconcile.updates["last_reason"]
    assert plan.launch is None


def test_a_confirmed_still_shut_reading_with_no_reason_stays_exactly_silent():
    """No `live_blocked_gate_reason` entry for this key (the pre-#3460
    shape, or a reading that came off the cached board rather than a fresh
    live re-check) — nothing new to say, so nothing is written, exactly as
    before #3460."""
    entries = [_blocked_entry(309, position=3)]
    plan = plan_tick(
        entries, board(), capacity=1, live_blocked_gate={entry_key(REPO, 309): True}
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_confirmed_still_shut_reading_does_not_repeat_the_same_write_every_tick():
    """An unchanged gate reason across two consecutive ticks must not grow
    `last_reason` without bound — the second tick's write, computed against
    the FIRST tick's already-annotated `last_reason`, must equal the first
    tick's write byte for byte."""
    original = (
        "drive session died without landing the work, launched 90s ago "
        "(attempt 2/2) — giving up"
    )
    reason_map = {
        entry_key(REPO, 555): "review gate — review required but not approved"
    }
    entries = [_blocked_entry(555, position=1, last_reason=original)]
    plan1 = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={entry_key(REPO, 555): True},
        live_blocked_gate_reason=reason_map,
    )
    first_write = plan1.reconciles[0].updates["last_reason"]

    entries2 = [_blocked_entry(555, position=1, last_reason=first_write)]
    plan2 = plan_tick(
        entries2,
        board(),
        capacity=1,
        live_blocked_gate={entry_key(REPO, 555): True},
        live_blocked_gate_reason=reason_map,
    )
    # Same reason, same tick's-worth of new information -> no new write at
    # all (idempotent), not a second copy of the same note appended.
    assert plan2.reconciles == ()


def test_the_confirmed_still_shut_last_reason_is_never_an_unconfirmed_probe_reason():
    """#3368's own dependent-verdict logic reads `is_unconfirmed_block_
    reason` off a pre-req's `last_reason` to tell "probe merely failed,
    retrying" apart from "confirmed still shut". The text
    `_reconcile_blocked` writes for a CONFIRMED reading must never trip that
    check — the exact #3460 incident: quadraui#1081's dependents all quoted
    "retrying, not blocked permanently" about a gate this sweep HAD in fact
    already confirmed shut."""
    from coord.drive_queue import is_unconfirmed_block_reason

    original = "drive session died without landing the work — giving up"
    entries = [_blocked_entry(555, position=1, last_reason=original)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={entry_key(REPO, 555): True},
        live_blocked_gate_reason={
            entry_key(REPO, 555): "review gate — review required but not approved"
        },
    )
    written = plan.reconciles[0].updates["last_reason"]
    assert not is_unconfirmed_block_reason(written)


def test_an_unreadable_probe_note_layers_on_top_of_the_original_cause_not_over_it():
    """#3460's other half: `_reconcile_blocked_unreadable`'s write must not
    replace `last_reason` wholesale — a marker classifier (`is_permanent_
    block_reason`/`is_dispatch_failure_reason`/...) on a LATER tick reads
    only that field, so overwriting it destroys the only signal those
    classifiers have. Uses the #2273 dispatch-failure marker — a marker
    that (unlike `(#2972)`, permanently excluded from this sweep since
    #3454) is still a live #2230 sweep target, so this exercises the
    ACTUAL write path rather than the early permanent-block return."""
    original = (
        "drive exited for claude-coordinator#1077 (exit_code=3): deadline "
        "of 240m exceeded (2/2 attempts) — giving up — no assignment was "
        "ever created for this run (#2273): likely an infrastructure/"
        "dispatch-layer failure, not a code defect"
    )
    entries = [_blocked_entry(1077, position=1, last_reason=original)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={
            entry_key(REPO, 1077): "no merge-queue row for this entry, even "
            "after the self-heal enqueue attempt"
        },
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "gate_unreadable"
    written = reconcile.updates["last_reason"]
    assert original in written
    assert "could not be read" in written
    assert "#2273" in written


def test_a_pre_dispatch_reason_text_does_not_suppress_a_real_unreadable_note():
    """#2635's own lesson, applied to #2806: `is_pre_dispatch_block_reason`'s
    text match is per-RUN, not per-ENTRY, and can be wrong — a retry's own
    launch can carry the #2273 marker purely because an earlier attempt's
    work was still in flight, even though a real branch/PR exists. So the
    PURE reconcile layer must not re-derive that suppression from the text
    itself: it trusts whatever `live_blocked_unreadable` the shell handed
    it. The shell (`coord.commands.drive_queue._fetch_live_blocked_gate`)
    is where the #2589 pre-dispatch suppression actually lives now — it
    only omits a key when it ALSO found no merge-queue row at all, never
    on the text alone once real evidence (any queue row, even without a PR
    yet) exists. A present key here therefore always means something worth
    reporting."""
    entries = [
        _blocked_entry(
            2569,
            position=1,
            last_reason=(
                "drive exited for claude-coordinator#2569 (exit_code=3): "
                "deadline of 240m exceeded (2/2 attempts) — giving up — no "
                "assignment was ever created for this run (#2273): likely "
                "an infrastructure/dispatch-layer failure, not a code defect"
            ),
        )
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={
            entry_key(REPO, 2569): "merge-queue row has no PR number yet"
        },
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "gate_unreadable"
    assert plan.launch is None


def test_a_permanently_refused_entry_never_reports_unreadable():
    """#1844: a permanent guard refusal is excluded before `_blocked_gate_
    reading` is even consulted — an unreadable note for it (which the shell
    should never produce in the first place, since `_fetch_live_blocked_
    gate` also excludes these) must still not surface a report."""
    entries = [
        _blocked_entry(
            70,
            position=1,
            last_reason=(
                "dispatch failed: ... (exit_code=5) — refused by a "
                "pre-dispatch guard, which cannot change on retry (#1844); "
                "blocking without spending an attempt"
            ),
        )
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={entry_key(REPO, 70): "entry_gate_status raised"},
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_permanently_refused_blocked_entry_is_never_resumed():
    """#1844: even a live gate reading of 'clear now' must not resume a
    permanent refusal — relaunching a deterministic guard refusal changes
    nothing, so this sweep must not even ask."""
    entries = [
        _blocked_entry(
            70,
            position=1,
            last_reason=(
                "dispatch failed: ... (exit_code=5) — refused by a "
                "pre-dispatch guard, which cannot change on retry (#1844); "
                "blocking without spending an attempt"
            ),
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, live_blocked_gate={entry_key(REPO, 70): False}
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_dead_end_blocked_entry_is_never_resumed():
    """#2019: same posture as the #1844 refusal above."""
    entries = [
        _blocked_entry(
            88,
            position=1,
            last_reason=(
                "the board row is terminal and unactionable (nothing "
                "active, no gate transition available), which cannot "
                "change on retry (#2019); blocking without spending an "
                "attempt"
            ),
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, live_blocked_gate={entry_key(REPO, 88): False}
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_fix_round_ceiling_blocked_entry_is_never_resumed():
    """#3454: same posture as the #1844/#2019 permanent blocks above — a
    #2972 fix-round-ceiling give-up must not auto-resume just because the
    merge gate reads clear again. Before this fix, `_reconcile_blocked`
    treated this reason as an ordinary re-checkable `exhausted` (#309's
    shape) and would have relaunched with `attempts` reset to 0 — handing
    the entry a fresh work-leg budget the ceiling exists to deny, exactly
    the quadraui#625 silent-reset bug #2972 itself closed for the ordinary
    retry path. Contrast with
    test_a_blocked_entry_whose_live_gate_reads_clear_resumes_with_attempts_reset,
    where an entry blocked for an ordinary reason DOES resume on identical
    gate evidence."""
    entries = [
        _blocked_entry(
            1077,
            position=1,
            last_reason=(
                "fix-round ceiling reached across relaunches (#2972): 3 "
                "work leg(s) already run against a budget of 3 (1 work "
                "dispatch + 2 fix round(s)) — giving up rather than "
                "relaunching with a fresh budget. Stopped (#3454): no "
                "further relaunch, gate-clear resume, or auto-dispatched "
                "stale-rebase conflict-fix (from any of this fleet's "
                "independent dispatchers) will fire for this entry — "
                "`coord drive-queue remove claude-coordinator 1077` + "
                "`add` (a fresh row) is the only way to give it another "
                "attempt."
            ),
        )
    ]
    key = entry_key(REPO, 1077)
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={key: False},  # gate reads clear
        merge_only_ready={key: True},  # even Merge-only-ready must not fire
    )
    assert plan.reconciles == ()
    assert plan.blocked == ()
    assert plan.merge_only == ()
    assert plan.launch is None


def test_an_issue_resolution_reword_blocked_entry_is_never_resumed():
    """#3522: same posture as the #1844/#2019/#2972 permanent blocks above —
    a drive that exhausted its merge attempts against the
    `issue_resolution_closing_keyword_in_commit` gate must not auto-resume
    just because the merge gate reads clear again. The gate's own text gets
    embedded verbatim into `_die`'s "merge attempted N times without
    landing" diagnostic, carrying the `(#3522)` marker — this is the EXACT
    claude-coordinator#3519 deadlock: `coord merge` refused three times,
    the drive died into `blocked`, and this sweep's resume (`resumes=1/3`,
    `2/3`, `3/3`) kept relaunching into the identical, unfixable-by-
    relaunch refusal because nothing told it the refusal could not change
    on retry. The real remedy (a reword-commit worker, dispatched straight
    from the merge gate — see `coord.merge_queue.process`) runs entirely
    outside this sweep; a relaunch here could only duplicate that spend."""
    entries = [
        _blocked_entry(
            3519,
            position=1,
            last_reason=(
                "merge attempted 3 times without landing.\n"
                "   Last board state: status='PENDING' reason='none'\n"
                "   Last `coord merge --only` diagnostic:\n"
                "     a commit message on this branch contains a closing "
                "keyword (Closes/Fixes/Resolves) for #3519, but this PR is "
                "marked `ISSUE_RESOLUTION: partial` — GitHub would "
                "auto-close the issue on merge regardless of the PR body "
                "(#3502). Reword the commit message(s) to 'refs #N' and "
                "push, or pass --force-merge to merge anyway (the issue "
                "WILL still auto-close). The coordinator dispatches an "
                "automatic reword-commit worker for this (#3522); resuming "
                "a drive session cannot fix it on its own.\n"
                "   Inspect the gates: coord merge --plan --repo "
                "claude-coordinator"
            ),
        )
    ]
    key = entry_key(REPO, 3519)
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={key: False},  # gate reads clear
        merge_only_ready={key: True},  # even Merge-only-ready must not fire
    )
    assert plan.reconciles == ()
    assert plan.blocked == ()
    assert plan.merge_only == ()
    assert plan.launch is None


def test_fix_round_ceiling_blocked_keys_finds_only_2972_blocked_rows():
    """#3454: `coord.commands.drive_queue._fix_round_ceiling_blocked_keys` —
    the filter `_run_auto_revalidate_checks_stale` uses so it never
    re-dispatches a stale-rebase conflict-fix for an entry that already gave
    up on the ceiling (quadraui#1077: this mechanism fired one 6h07m after
    the block). A `waiting`/`running` row and a `blocked` row for an
    UNRELATED (#1844) reason must both be left out — only a genuinely
    #2972-blocked row counts."""
    from coord.commands.drive_queue import _fix_round_ceiling_blocked_keys

    ceiling_reason = (
        "fix-round ceiling reached across relaunches (#2972): 3 work "
        "leg(s) already run against a budget of 3 — giving up"
    )
    entries = [
        entry(1077, state=STATE_BLOCKED, last_reason=ceiling_reason),
        entry(
            70,
            state=STATE_BLOCKED,
            last_reason=(
                "... (#1844); blocking without spending an attempt"
            ),
        ),
        entry(309, state=STATE_WAITING, last_reason=""),
    ]
    assert _fix_round_ceiling_blocked_keys(entries) == {(REPO, 1077)}


def test_a_blocked_entry_that_has_hit_the_resume_ceiling_stays_blocked_and_says_so():
    """#2230's churn bound: an entry already resumed MAX_BLOCKED_RESUMES times
    must not oscillate forever — it stays `blocked`, but `last_reason` is
    rewritten so the oscillation itself is visible, not silently swallowed."""
    from coord.drive_queue import MAX_BLOCKED_RESUMES

    entries = [_blocked_entry(309, position=3, resumes=MAX_BLOCKED_RESUMES)]
    plan = plan_tick(
        entries, board(), capacity=1, live_blocked_gate={entry_key(REPO, 309): False}
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "oscillating"
    assert "state" not in reconcile.updates  # stays blocked — no state write
    assert "resumes" not in reconcile.updates  # ceiling hit: not bumped again
    assert str(MAX_BLOCKED_RESUMES) in reconcile.reason
    assert plan.launch is None


# ── #3536: stagger a mass gate-clear resume ─────────────────────────────────
#
# The 2026-10-02 incident: #3386's baseline-red latch cleared for a whole
# repo's worth of `blocked` rows at once (about a dozen). Pre-#3536,
# `_reconcile_blocked` hands back `resumed` for EVERY one of them on the
# SAME tick — each then driving its own live `gh` re-checks on the very next
# poll, which is exactly the synchronized-poll pattern that trips GitHub's
# secondary rate limit fleet-wide. These pin the fix: only
# `max_resumes_per_tick_per_repo` confirmed-clear resumes release per repo
# per tick; the rest stay `blocked`, untouched, and get first refusal next
# tick.


def test_a_mass_gate_clear_releases_only_the_stagger_cap_this_tick():
    entries = [
        _blocked_entry(301, position=1, resumes=0),
        _blocked_entry(302, position=2, resumes=0),
        _blocked_entry(303, position=3, resumes=0),
    ]
    live_gate = {entry_key(REPO, i): False for i in (301, 302, 303)}
    plan = plan_tick(entries, board(), capacity=3, live_blocked_gate=live_gate)

    by_key = {r.key: r for r in plan.reconciles}
    resumed = [k for k, r in by_key.items() if r.outcome == "resumed"]
    staggered = [k for k, r in by_key.items() if r.outcome == "resume_staggered"]
    # Default cap is 2 — the two earliest-positioned rows win this tick's
    # slots; the third is staggered.
    assert sorted(resumed) == sorted([entry_key(REPO, 301), entry_key(REPO, 302)])
    assert staggered == [entry_key(REPO, 303)]

    staggered_reconcile = by_key[entry_key(REPO, 303)]
    assert "state" not in staggered_reconcile.updates  # stays blocked
    assert "resumes" not in staggered_reconcile.updates  # budget not spent
    assert "#3536" in staggered_reconcile.reason


def test_a_staggered_entry_resumes_once_its_turn_comes_on_a_later_tick():
    """The row staggered above gets first refusal on the very next tick,
    once the two ahead of it have already moved off `blocked` (persisted by
    the caller as `waiting`, mirroring `plan.reconciles[*].updates["state"]`
    from the prior tick)."""
    entries = [
        entry(301, position=1, state=STATE_WAITING),
        entry(302, position=2, state=STATE_WAITING),
        _blocked_entry(303, position=3, resumes=0),
    ]
    plan = plan_tick(
        entries, board(), capacity=3,
        live_blocked_gate={entry_key(REPO, 303): False},
    )
    reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 303))
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING


def test_max_resumes_per_tick_per_repo_none_disables_the_stagger():
    """``None`` is an explicit opt-out back to pre-#3536, unstaggered
    behaviour — every pre-#3536 test fixture (a single blocked entry) never
    exercised this cap at all, so disabling it must reproduce the old
    "everything confirmed clear resumes immediately" outcome exactly."""
    entries = [
        _blocked_entry(301, position=1, resumes=0),
        _blocked_entry(302, position=2, resumes=0),
        _blocked_entry(303, position=3, resumes=0),
    ]
    live_gate = {entry_key(REPO, i): False for i in (301, 302, 303)}
    plan = plan_tick(
        entries, board(), capacity=3, live_blocked_gate=live_gate,
        max_resumes_per_tick_per_repo=None,
    )
    outcomes = {r.key: r.outcome for r in plan.reconciles}
    assert all(o == "resumed" for o in outcomes.values())


def test_the_stagger_cap_is_scoped_per_repo():
    """Two repos each clearing their own two-row backlog in the same tick
    both release in full — the cap bounds one repo's burst, not the whole
    fleet's aggregate (that's `github_throttle`'s token bucket's job, not
    this queue's)."""
    entries = [
        _blocked_entry(301, position=1, resumes=0),
        _blocked_entry(302, position=2, resumes=0),
        entry(
            401, position=3, repo="otherrepo", state=STATE_BLOCKED,
            attempts=DEFAULT_MAX_ATTEMPTS, resumes=0,
            last_reason="drive session died without landing the work — giving up",
        ),
        entry(
            402, position=4, repo="otherrepo", state=STATE_BLOCKED,
            attempts=DEFAULT_MAX_ATTEMPTS, resumes=0,
            last_reason="drive session died without landing the work — giving up",
        ),
    ]
    live_gate = {
        entry_key(REPO, 301): False,
        entry_key(REPO, 302): False,
        entry_key("otherrepo", 401): False,
        entry_key("otherrepo", 402): False,
    }
    plan = plan_tick(entries, board(), capacity=4, live_blocked_gate=live_gate)
    outcomes = {r.key: r.outcome for r in plan.reconciles}
    assert outcomes[entry_key(REPO, 301)] == "resumed"
    assert outcomes[entry_key(REPO, 302)] == "resumed"
    assert outcomes[entry_key("otherrepo", 401)] == "resumed"
    assert outcomes[entry_key("otherrepo", 402)] == "resumed"


def test_a_mass_after_prereq_cascade_is_also_staggered():
    """#3536 review follow-up: the stagger cap above was initially scoped
    to `_reconcile_blocked`'s own gate-clear path only, excluding
    `_reconcile_blocked_after`'s `after=` prereq-chain resume (#2362) on
    the theory that a `waiting`-side cascade "is not the shape that trips
    a rate limit the same way." But issue #3536's own ask #1 explicitly
    names the #2362 path alongside #2230/#3386, and the underlying danger
    is identical: one dep (1650) landing clears the SAME unsatisfiable
    verdict for every row chained `--after` it, all on the SAME tick, each
    then driving its own live `gh` re-checks on the very next poll. This
    pins the fix: the `after=` cascade now counts against the SAME
    per-repo stagger cap as a merge-gate latch clear."""
    dep_key = entry_key(REPO, 1650)
    entries = [entry(1650, position=0, state=STATE_DONE)] + [
        entry(
            1654 + i,
            position=1 + i,
            after=(dep_key,),
            state=STATE_BLOCKED,
            attempts=2,
            resumes=0,
            last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
        )
        for i in range(3)
    ]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=4)

    by_key = {r.key: r for r in plan.reconciles}
    resumed = [k for k, r in by_key.items() if r.outcome == "resumed"]
    staggered = [k for k, r in by_key.items() if r.outcome == "resume_staggered"]
    # Default cap is 2 — the two earliest-positioned rows win this tick's
    # slots; the third is staggered exactly like a #2230 gate-clear mass
    # resume would be.
    assert sorted(resumed) == sorted(
        [entry_key(REPO, 1654), entry_key(REPO, 1655)]
    )
    assert staggered == [entry_key(REPO, 1656)]

    staggered_reconcile = by_key[entry_key(REPO, 1656)]
    assert "state" not in staggered_reconcile.updates  # stays blocked
    assert "resumes" not in staggered_reconcile.updates  # budget not spent
    assert "#3536" in staggered_reconcile.reason


def test_a_staggered_after_prereq_resume_keeps_its_marker_for_the_next_tick():
    """#3874: the stagger reconcile must not overwrite `last_reason` for a
    `resumed` outcome that came from `_reconcile_blocked_after`'s own
    `after=` resume — `updates` must be entirely empty, so the entry keeps
    the `is_unsatisfiable_prereq_reason` marker that function needs to
    recognise it again.

    Writing the "resuming on a later tick" text into `last_reason` here
    (what `_refresh_only` would do) destroys that marker: the text does not
    match `is_unsatisfiable_prereq_reason`, so the VERY NEXT tick cannot
    resume #1656 through `_reconcile_blocked_after` again and the row falls
    to `_reconcile_blocked`'s merge-gate probe, which has no branch/PR to
    read for a never-dispatched entry and reports "could not be read"
    forever (the quadraui#2035 incident). This pins both halves: the
    stagger write is a true no-op, and a LATER tick with a free slot
    resumes for real."""
    import dataclasses

    dep_key = entry_key(REPO, 1650)
    entries = [entry(1650, position=0, state=STATE_DONE)] + [
        entry(
            1654 + i,
            position=1 + i,
            after=(dep_key,),
            state=STATE_BLOCKED,
            attempts=2,
            resumes=0,
            last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
        )
        for i in range(3)
    ]
    tick1 = plan_tick(entries, board(merged=(1650,)), capacity=4)

    by_key = {r.key: r for r in tick1.reconciles}
    staggered_reconcile = by_key[entry_key(REPO, 1656)]
    assert staggered_reconcile.outcome == "resume_staggered"
    # The whole point: nothing is written at all, not even `last_reason`.
    assert staggered_reconcile.updates == {}

    # Tick 2: capacity frees up (the other two rows are no longer `blocked`)
    # and #1656's `last_reason` is STILL the original marker. Threaded
    # through `dataclasses.replace` with tick 1's own (empty) `updates`
    # rather than hand-built fresh — a genuine round trip, so a future
    # change that goes back to writing the stagger note into `last_reason`
    # fails here instead of only in the `updates == {}` assertion above.
    original_1656 = next(e for e in entries if e.issue == 1656)
    still_blocked = dataclasses.replace(
        original_1656, position=3, **staggered_reconcile.updates
    )
    tick2 = plan_tick(
        [entry(1650, position=0, state=STATE_DONE), still_blocked],
        board(merged=(1650,)),
        capacity=4,
    )
    reconcile = next(r for r in tick2.reconciles if r.key == entry_key(REPO, 1656))
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING


# ── #2935: a never-dispatched after=-blocked entry must never reach the ────
# merge-gate sweep at all
#
# claude-coordinator#2935: a `waiting` entry blocked by `_resolve_prereqs`'s
# own unsatisfiable `after=` verdict has no assignment and no branch — there
# is categorically no merge-queue row for #2230's sweep to have an opinion
# about, "unreadable" or otherwise. Before this fix, `_reconcile_blocked`
# never special-cased this shape: it fell through to `_blocked_gate_reading`
# (which correctly finds no evidence) and then to `_reconcile_blocked_
# unreadable`, which — whenever the shell's live probe had actually been
# attempted (`live_blocked_unreadable` carrying a note, exactly what
# `coord.commands.drive_queue._fetch_live_blocked_gate`'s #2806 self-heal
# produces for a row with no merge-queue row) — WROTE `last_reason` to a
# "could not be read" sentence. That overwrite destroyed the only marker
# `_reconcile_blocked_after` uses to recognise this row as after=-caused at
# all, so every later tick — even long after the prerequisite landed — took
# the SAME "no evidence, probe unreadable" branch forever: a permanent
# block, never resumed. These pin the fix: the merge-gate sweep must bail
# out before ever consulting `live_blocked_unreadable` for this shape, and
# the entry must still resume once its prereq actually lands.


def test_a_never_dispatched_after_blocked_entry_never_reports_gate_unreadable():
    """The shell's live probe (a real `live_blocked_unreadable` note, the
    exact shape `_fetch_live_blocked_gate` emits for a row with no
    merge-queue row) must not produce a `gate_unreadable` reconcile — or any
    write at all — for an entry whose only cause is an unsatisfiable
    `after=` verdict with its prereq still not landed."""
    dep_key = entry_key(REPO, 2897)
    entries = [
        entry(2897, position=0, state=STATE_BLOCKED),
        _blocked_entry(
            2899,
            position=1,
            after=(dep_key,),
            last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
        ),
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={
            entry_key(REPO, 2899): "no merge-queue row for this entry, even "
            "after the self-heal enqueue attempt"
        },
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_never_dispatched_after_blocked_entry_still_resumes_once_its_prereq_lands():
    """End-to-end regression for the #2935 incident: a tick where the
    prereq has NOT yet landed and the shell's probe comes back unreadable
    must leave `last_reason` untouched (nothing in `plan.reconciles` to
    write) — so a LATER tick, once the prereq lands, still recognises the
    original marker and resumes normally, exactly as it would have if the
    spurious probe had never run."""
    dep_key = entry_key(REPO, 2897)
    blocked_dep = entry(2897, position=0, state=STATE_BLOCKED)
    dependent = _blocked_entry(
        2899,
        position=1,
        after=(dep_key,),
        resumes=0,
        last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
    )

    # Tick 1: prereq still blocked, shell's probe comes back unreadable —
    # must be a total no-op (the #2935 fix).
    tick1 = plan_tick(
        [blocked_dep, dependent],
        board(),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={
            entry_key(REPO, 2899): "no merge-queue row for this entry, even "
            "after the self-heal enqueue attempt"
        },
    )
    assert tick1.reconciles == ()

    # Tick 2: the prereq has since landed. `dependent`'s `last_reason` is
    # STILL the original unsatisfiable-prereq marker — untouched by tick 1 —
    # so `_reconcile_blocked_after` recognises it and resumes it, even
    # though a merge-gate probe against it failed in between.
    tick2 = plan_tick(
        [entry(2897, position=0, state=STATE_DONE), dependent],
        board(merged=(2897,)),
        capacity=1,
    )
    reconcile = next(r for r in tick2.reconciles if r.key == entry_key(REPO, 2899))
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert tick2.launch is not None and tick2.launch.issue == 2899


# ── #2920: a never-dispatched entry auto-heals off a merge gate it can ─────
# ── never satisfy, instead of being re-probed forever ──────────────────────
#
# claude-coordinator#1945/#1946/#2867 and quadraui#1846/#1847 all reached
# `blocked` on a merge-gate probe despite having no board assignment and no
# remote branch — nothing a merge gate could ever read. #2230's sweep kept
# re-stamping the same "could not be read" sentence every tick forever, and
# only an operator `coord drive-queue remove` + `add` ever cleared the row.
# `_reconcile_blocked_unreachable` performs that same remove+add
# automatically, on the first tick that sees the row, for the one shape it can
# prove is safe: `attempts == 0` on the ledger (never dispatched), this tick's
# own gate probe coming back with nothing to read, no live gate verdict either
# way, and a board observation that no work-like assignment exists for the
# issue at all.


def _unreadable_reason(number: int) -> str:
    """The #2806 failed-probe sentence `_reconcile_blocked_unreadable` stamps."""
    return (
        f"{REPO}#{number}s merge gate could not be read this tick (no "
        "merge-queue row for this entry, even after the self-heal enqueue "
        "attempt) — this is NOT a confirmed-still-shut gate, only a failed "
        "probe; the #2230 sweep will try again next tick rather than guessing "
        "(#2806)"
    )


def test_a_never_dispatched_blocked_entry_auto_resets_to_waiting():
    entries = [
        _blocked_entry(
            1945,
            position=1,
            attempts=0,
            deferrals=UNREACHABLE_WAIT_MIN_DEFERRALS + 1,
            resumes=0,
            last_reason=_unreadable_reason(1945),
        )
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={entry_key(REPO, 1945): "no merge-queue row"},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "unreachable_reset"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert reconcile.updates["resumes"] == 1
    assert plan.launch is not None and plan.launch.issue == 1945


def test_a_blocked_entry_that_was_actually_dispatched_does_not_auto_reset():
    entries = [
        _blocked_entry(
            1946,
            position=1,
            attempts=DEFAULT_MAX_ATTEMPTS,
            deferrals=UNREACHABLE_WAIT_MIN_DEFERRALS + 1,
            resumes=0,
            last_reason=_unreadable_reason(1946),
        )
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={entry_key(REPO, 1946): "no merge-queue row"},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome != "unreachable_reset"
    assert reconcile.outcome == "gate_unreadable"
    assert "state" not in reconcile.updates
    assert plan.launch is None


def test_a_never_deferred_blocked_entry_auto_resets_within_one_tick():
    # The recovery bound has to hold for a row that raced straight from
    # `waiting` to `blocked` on its first tick: `deferrals` is frozen once a
    # row leaves `waiting`, so that row reads `deferrals=0` for as long as it
    # stays wedged and a deferral-counting grace window would never mature
    # for it. The heal is grounded on the live board observation instead, so
    # one tick is the whole bound.
    entries = [
        _blocked_entry(
            1947,
            position=1,
            attempts=0,
            deferrals=0,
            resumes=0,
            last_reason=_unreadable_reason(1947),
        )
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={entry_key(REPO, 1947): "no merge-queue row"},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "unreachable_reset"
    assert reconcile.updates["state"] == STATE_WAITING
    assert plan.launch is not None and plan.launch.issue == 1947


def test_a_blocked_entry_whose_gate_still_reads_shut_does_not_auto_reset():
    # A live gate verdict of ANY kind means the merge queue holds a real row
    # for this entry, so the block is a genuine wait rather than the wedge:
    # `_reconcile_blocked` owns it, and a reset here would preempt its own
    # resume path with a bare `waiting` that relaunches nothing.
    entries = [
        _blocked_entry(
            1949,
            position=1,
            attempts=0,
            deferrals=UNREACHABLE_WAIT_MIN_DEFERRALS + 1,
            resumes=0,
            last_reason=_unreadable_reason(1949),
        )
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={entry_key(REPO, 1949): True},
        live_blocked_unreadable={entry_key(REPO, 1949): "no merge-queue row"},
    )
    assert all(r.outcome != "unreachable_reset" for r in plan.reconciles)
    assert plan.launch is None


def test_a_blocked_entry_with_no_gate_probe_this_tick_does_not_auto_reset():
    # The heal fires on a probe that was attempted and came back with nothing
    # to read — not on a tick that never probed this entry at all. Without a
    # probe observation there is no evidence the row is wedged rather than
    # simply held by one of the other `blocked` reconcilers.
    entries = [
        _blocked_entry(
            1950,
            position=1,
            attempts=0,
            deferrals=UNREACHABLE_WAIT_MIN_DEFERRALS + 1,
            resumes=0,
            last_reason=_unreadable_reason(1950),
        )
    ]
    plan = plan_tick(entries, board(), capacity=1, live_blocked_gate={})
    assert all(r.outcome != "unreachable_reset" for r in plan.reconciles)
    assert plan.launch is None


def test_a_never_dispatched_looking_entry_with_a_real_board_assignment_does_not_auto_reset():
    # #2920 review, finding 1: a successful launch never increments
    # `attempts` (only a death/failed-launch path does) — so an entry can
    # read `attempts == 0` on the ledger while a real work assignment, with
    # a real branch and PR, already exists on the board and is wedged on
    # the #3254 `checks_absent` merge-gate block (which itself never
    # touches `attempts` either). Auto-resetting that row to `waiting`
    # would orphan the real PR and fire a duplicate Work dispatch — the
    # `active=` board fact must block the reset even though the ledger
    # shape alone looks identical to the genuinely-never-dispatched case.
    entries = [
        _blocked_entry(
            1948,
            position=1,
            attempts=0,
            deferrals=UNREACHABLE_WAIT_MIN_DEFERRALS + 1,
            resumes=0,
            last_reason=_unreadable_reason(1948),
        )
    ]
    plan = plan_tick(
        entries,
        board(active=(1948,)),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={entry_key(REPO, 1948): "no merge-queue row"},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome != "unreachable_reset"
    assert reconcile.outcome == "gate_unreadable"
    assert "state" not in reconcile.updates
    assert plan.launch is None


def test_a_never_dispatched_blocked_entry_with_an_unsatisfiable_after_is_left_to_that_guard():
    dep_key = entry_key(REPO, 2897)
    entries = [
        entry(2897, position=0, state=STATE_BLOCKED),
        _blocked_entry(
            2899,
            position=1,
            attempts=0,
            deferrals=UNREACHABLE_WAIT_MIN_DEFERRALS + 1,
            after=(dep_key,),
            last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
        ),
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={},
        live_blocked_unreadable={entry_key(REPO, 2899): "no merge-queue row"},
    )
    # The #2935 unsatisfiable-`after=` guard owns this entry's fate, not the
    # #2920 auto-heal — neither reconciler should touch it this tick.
    assert plan.reconciles == ()
    assert plan.launch is None


# ── #2362: a blocked entry resumes once its unsatisfiable after= lands ─────
#
# `_resolve_prereqs` blocks a `waiting` entry the instant one of its named
# `after=` pre-reqs is itself `blocked`/`failed` — correctly, since an entry
# whose pre-req is provably dead cannot ever satisfy on its own. But once
# blocked, the entry is terminal for dispatch and step 4 (where
# `_resolve_prereqs` lives) never looks at it again — #2230's gate re-check
# has NOTHING to say here either, because `_blocked_gate_reading` returns
# `None` ("no evidence") for an entry that never reached the merge queue.
# Without this sweep, claude-coordinator#2284-#2288 (the live incident that
# prompted this issue) would stay `blocked` forever, even once their prereq
# chain's root cause (#2283) reaches `done` — exactly what happened twice
# before an operator noticed and hand-removed/re-added the rows.


def test_a_blocked_entry_resumes_once_its_unsatisfiable_prereq_lands():
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(
            1654,
            position=1,
            after=(dep_key,),
            state=STATE_BLOCKED,
            attempts=2,
            resumes=0,
            last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
        ),
    ]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=2)
    reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 1654))
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert reconcile.updates["resumes"] == 1
    # …and falls straight into this SAME tick's launch selection, exactly
    # like #2230's gate-cleared resume already does.
    assert plan.launch is not None and plan.launch.issue == 1654


def test_a_blocked_entry_stays_blocked_while_its_prereq_is_still_blocked():
    """The dependent's own re-derivation must agree with `_resolve_prereqs`:
    if the pre-req has NOT landed (still `blocked` itself), nothing resumes —
    the "it will never satisfy" reason is still true."""
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_BLOCKED),
        entry(
            1654,
            position=1,
            after=(dep_key,),
            state=STATE_BLOCKED,
            attempts=2,
            last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
        ),
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()
    assert plan.launch is None


# ── #3368: an unconfirmed pre-req block must never render as terminal ──────
#
# `_reconcile_blocked_unreadable`'s #2806 "gate could not be read this tick"
# verdict is EXPLICITLY retryable — its own text says so ("NOT a
# confirmed-still-shut gate, only a failed probe"). Before this,
# `_resolve_prereqs` collapsed that shape into the SAME "it will never
# satisfy" verdict a genuinely dead/permanently-blocked pre-req gets,
# contradicting the very reason it was quoting — the vimcode#1059 incident's
# second defect: one row called its own state a retryable probe failure,
# while six dependents rendered that same state as permanent.


def test_a_waiting_entry_defers_rather_than_blocks_when_its_prereq_is_blocked_only_on_an_unconfirmed_probe_failure():
    dep_key = entry_key(REPO, 1059)
    dep_reason = (
        f"{dep_key}'s merge gate could not be read this tick (no PR number "
        "yet) — this is NOT a confirmed-still-shut gate, only a failed "
        "probe; #2230's sweep will try again next tick rather than "
        "guessing (#2806)"
    )
    entries = [
        entry(1059, position=0, state=STATE_BLOCKED, last_reason=dep_reason),
        entry(1060, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(entries, board(), capacity=1)
    # An ordinary deferral — NOT a block-and-escalate: the entry keeps its
    # position, spends no attempt budget, and is free to try again next tick.
    assert plan.blocked == ()
    assert len(plan.deferrals) == 1
    deferral = plan.deferrals[0]
    assert deferral.key == entry_key(REPO, 1060)
    assert "it will never satisfy" not in deferral.reason
    assert "retrying" in deferral.reason
    assert "unconfirmed probe failure" in deferral.reason


def test_a_waiting_entry_still_blocks_when_its_prereq_is_blocked_for_a_confirmed_reason():
    """The #3368 carve-out is scoped to the #2806 marker text ONLY — an
    ordinary confirmed-still-shut gate (or any other blocked cause) keeps
    the pre-#3368 "it will never satisfy" verdict exactly as before."""
    dep_key = entry_key(REPO, 1059)
    entries = [
        entry(
            1059,
            position=0,
            state=STATE_BLOCKED,
            last_reason="checks_failed: test (3.12) — confirmed still red",
        ),
        entry(1060, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert len(plan.blocked) == 1
    blocked = plan.blocked[0]
    assert blocked.key == entry_key(REPO, 1060)
    assert "it will never satisfy" in blocked.reason


def test_a_blocked_entry_resumes_once_its_prereqs_block_turns_out_to_be_an_unconfirmed_probe_failure():
    """A dependent already `blocked` on the frozen (pre-#3368) "it will
    never satisfy" verdict must still resume once a FRESH re-derivation
    (`_reconcile_blocked_after`, #2362) finds the named pre-req's CURRENT
    block cause is #2806's unconfirmed-probe-failure marker — the same
    self-heal #2362 already gives a pre-req that landed, extended to a
    pre-req that merely turned out to be retryable rather than dead."""
    dep_key = entry_key(REPO, 1059)
    dep_reason = (
        f"{dep_key}'s merge gate could not be read this tick (no PR number "
        "yet) — this is NOT a confirmed-still-shut gate, only a failed "
        "probe; #2230's sweep will try again next tick rather than "
        "guessing (#2806)"
    )
    entries = [
        entry(1059, position=0, state=STATE_BLOCKED, last_reason=dep_reason),
        entry(
            1060,
            position=1,
            after=(dep_key,),
            state=STATE_BLOCKED,
            attempts=2,
            resumes=0,
            last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
        ),
    ]
    plan = plan_tick(entries, board(), capacity=2)
    reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 1060))
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert "it will never satisfy" not in reconcile.reason


def test_a_blocked_entry_with_an_unrelated_cause_is_not_resumed_by_a_landed_prereq():
    """A `blocked` entry that merely HAS an `after=` list, but whose
    `last_reason` names a DIFFERENT cause (exhausted attempts, not an
    unsatisfiable pre-req), must not be resumed just because that pre-req
    later lands — that would be a false resume of an entry the queue
    genuinely gave up on for an unrelated reason."""
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(
            1654,
            position=1,
            after=(entry_key(REPO, 1650),),
            state=STATE_BLOCKED,
            attempts=2,
            last_reason=(
                "drive session died without landing the work 2/2 times — giving up"
            ),
        ),
    ]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=1)
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_permanently_blocked_entry_is_not_resumed_even_once_its_after_lands():
    """#1844/#2019 permanent-block markers outrank #2362 exactly like they
    outrank #2230 — a deterministic refusal cannot be un-refused by an
    unrelated pre-req landing."""
    entries = [
        entry(
            1654,
            position=1,
            after=(entry_key(REPO, 1650),),
            state=STATE_BLOCKED,
            attempts=0,
            last_reason=(
                "dispatch failed: ... (exit_code=5) — refused by a "
                "pre-dispatch guard, which cannot change on retry (#1844); "
                "blocking without spending an attempt"
            ),
        )
    ]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=1)
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_parked_entry_whose_after_lands_resumes_to_waiting():
    """#4380: a `parked` row never actually gets parked BECAUSE of its
    `after=` graph (only the waiting walk's unsatisfiable-verdict branch
    writes that, and it always writes `blocked`, never `parked`) — every
    REAL park write stamps its own, unrelated cause. This pins the actual
    production shape: the row parked on an ordinary #1891 CI-pending
    reading (stale, nothing to do with `after=`), and its named pre-req has
    SINCE landed — `_reconcile_parked_after` must notice from the live
    board directly and resume it, not board-doctor's slower #3901 sweep
    alone."""
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(
            1655,
            position=1,
            after=(dep_key,),
            state=STATE_PARKED,
            attempts=0,
            resumes=0,
            last_reason=(
                "CI checks have not reported yet, launched 42s ago — "
                "parking without spending an attempt; the queue resumes "
                "it automatically once they do, no operator needed (#1891)"
            ),
        ),
    ]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=1)
    reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 1655))
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert reconcile.updates["resumes"] == 1


def test_a_parked_entry_on_an_unrelated_terminal_cause_is_untouched_by_the_after_resume():
    """The #4380 `parked` resume above stays scoped exactly like its
    `blocked` sibling (`test_a_permanently_blocked_entry_is_not_resumed_
    even_once_its_after_lands`): a row `parked` on one of the five "no
    external verdict to poll for" markers (here, a generic premise refusal)
    must be untouched even though its `after=` pre-req has already landed —
    an operator must clear it by hand regardless."""
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(
            1656,
            position=1,
            after=(dep_key,),
            state=STATE_PARKED,
            attempts=0,
            last_reason=f"prerequisite unmet — {PREMISE_REFUSAL_MARKER}",
        ),
    ]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=2)
    assert not any(
        r.key == entry_key(REPO, 1656) and r.outcome == "resumed"
        for r in plan.reconciles
    )


def test_a_gate_a_parked_entry_is_not_resumed_by_a_landed_prereq():
    """#4380: a Gate-A park is raised PRE-dispatch, so the row has no
    active work, PR or merge CI — none of `_reconcile_parked_after`'s
    facts-based exclusions fire. A satisfied `after=` graph says nothing
    about the human sign-off it waits on: resuming it would re-dispatch
    straight back into the same refusal every tick."""
    from coord import gate_a

    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(
            1658,
            position=1,
            after=(dep_key,),
            state=STATE_PARKED,
            attempts=0,
            last_reason=f"parked ... {gate_a.park_marker('api', 37)}",
        ),
    ]
    plan = plan_tick(
        entries,
        board(merged=(1650,)),
        capacity=2,
        gate_a_pending={entry_key(REPO, 1658): True},
    )
    assert not any(r.key == entry_key(REPO, 1658) for r in plan.reconciles)
    assert plan.launch is None


def test_a_size_triage_pending_parked_entry_is_not_resumed_by_a_landed_prereq():
    """#4380: same as the Gate-A case — a size-triage-pending park resumes
    only once the triage verdict posts, never because an unrelated
    `after=` pre-req landed."""
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(
            1659,
            position=1,
            after=(dep_key,),
            state=STATE_PARKED,
            attempts=0,
            last_reason=TRIAGE_PENDING_REFUSAL,
        ),
    ]
    plan = plan_tick(
        entries,
        board(merged=(1650,)),
        capacity=2,
        size_triage_pending={entry_key(REPO, 1659): True},
    )
    assert not any(r.key == entry_key(REPO, 1659) for r in plan.reconciles)
    assert plan.launch is None


def test_a_parked_entry_with_live_merge_ci_in_flight_is_not_resumed_by_a_landed_prereq():
    """#4380: unlike `blocked` (which `_resolve_prereqs` only ever marks
    PRE-dispatch), every real `parked` write happens AFTER at least one
    `coord drive` launch, so a `parked` row can have genuine, in-flight
    merge-queue progress — here, its own PR with CI still pending. Even
    though its named `after=` pre-req has landed, `_reconcile_parked_after`
    must leave this row alone rather than reset it to `waiting` and
    duplicate/clobber that real progress; the ordinary #1891 CI-pending
    machinery stays the one re-checking it."""
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(
            1657,
            position=1,
            after=(dep_key,),
            state=STATE_PARKED,
            attempts=1,
            last_reason=(
                "CI checks have not reported yet, launched 42s ago — "
                "parking without spending an attempt; the queue resumes "
                "it automatically once they do, no operator needed (#1891)"
            ),
        ),
    ]
    plan = plan_tick(entries, board(merged=(1650,), ci_pending=(1657,)), capacity=2)
    assert not any(
        r.key == entry_key(REPO, 1657) and r.outcome == "resumed"
        for r in plan.reconciles
    )


# ── #3934: a pre-req's live EntryTruth decides the after= edge, never its ──
# own queue-row `state` — a stored conclusion that stays put even after a
# DIFFERENT actor changes the pre-req's reality without rewriting that row.
# Replays vimcode#2140: pre-req quadraui#2256 sat `blocked`, so
# `_resolve_prereqs` called the dependent's edge "will never satisfy" — but
# the feature it named had already shipped upstream, and #2140 itself merged
# outside the queue while quadraui#2256's row still showed `blocked`.


def test_vimcode_2140_blocked_prereq_with_live_truth_mark_done_releases_the_dependent():
    """A pre-req sitting `blocked` in the queue (matching #2140's incident
    shape) must release its dependent the instant a live `EntryTruth` for
    that pre-req reads `mark_done` — whatever the pre-req's OWN row still
    claims. Mirrors `test_a_dependent_is_released_when_its_prereq_is_
    blocked_but_live_landed` (#2850's `live_prereq_terminal`), but for the
    richer EntryTruth read #3934 wires in instead."""
    dep_key = entry_key(REPO, 2256)
    entries = [
        entry(2140, position=0, after=(dep_key,)),
        entry(2256, position=1, state=STATE_BLOCKED, attempts=2),
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        prereq_truth={
            dep_key: EntryTruth(
                repo_name=REPO,
                issue_number=2256,
                next_action=NEXT_ACTION_MARK_DONE,
                next_action_reason="PR merged; issue should close",
            ),
        },
    )
    assert plan.launch is not None
    assert plan.launch.issue == 2140


def test_a_blocked_dependent_resumes_once_its_prereqs_live_truth_says_mark_done():
    """The #2362 self-heal (`_reconcile_blocked_after`) must ALSO consult a
    live `EntryTruth`, not just `_resolve_prereqs`'s own launch-walk call —
    a dependent already `blocked` on the frozen "it will never satisfy"
    verdict resumes the moment a fresh live truth for the named pre-req
    reads `mark_done`."""
    dep_key = entry_key(REPO, 2256)
    entries = [
        entry(2256, position=0, state=STATE_BLOCKED, last_reason="blocked: red CI"),
        entry(
            2140,
            position=1,
            after=(dep_key,),
            state=STATE_BLOCKED,
            attempts=2,
            resumes=0,
            last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
        ),
    ]
    plan = plan_tick(
        entries, board(), capacity=2,
        prereq_truth={
            dep_key: EntryTruth(
                repo_name=REPO, issue_number=2256, next_action=NEXT_ACTION_MARK_DONE,
            ),
        },
    )
    reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 2140))
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert "it will never satisfy" not in reconcile.reason


def test_prereq_truth_escalate_blocks_the_dependent_even_though_its_queue_row_reads_waiting():
    """A pre-req's own queue row can read `waiting` (merely "still queued",
    an ordinary deferral by `dep_state` alone) while its LIVE truth already
    knows better — a CONFIRMED fact (here: the pre-req's PR closed without
    merging, `escalate_probe_failure=False`) says it is genuinely stuck
    needing an operator. Once a truth is supplied, it is the ONLY thing
    that decides the edge; the dep's row `state` is display-only (#3934's
    rule), so this reads unsatisfiable even though `dep_state` alone would
    merely defer."""
    dep_key = entry_key(REPO, 2256)
    entries = [
        # The dependent sits at position 0 so the main launch walk reaches
        # IT first, before the pre-req (position 1, itself launchable) can
        # steal this tick's one launch slot — see `test_a_dependent_is_
        # released_when_its_queued_but_not_done_prereq_has_live_landed`'s
        # own comment for why position order matters here.
        entry(2140, position=0, after=(dep_key,)),
        entry(2256, position=1, state=STATE_WAITING),
    ]
    plan = plan_tick(
        entries, board(), capacity=2,
        prereq_truth={
            dep_key: EntryTruth(
                repo_name=REPO,
                issue_number=2256,
                next_action=NEXT_ACTION_ESCALATE,
                next_action_reason="PR closed without merging",
                escalate_probe_failure=False,
            ),
        },
    )
    # `plan.launch`, if any, is pre-req 2256 itself (launchable on its own
    # merits) — never dependent 2140, which the `blocked` assertions below
    # already carry the test for.
    assert plan.launch is None or plan.launch.issue == 2256
    blocked = next(b for b in plan.blocked if b.key == entry_key(REPO, 2140))
    assert "it will never satisfy without operator action" in blocked.reason
    assert "PR closed without merging" in blocked.reason


def test_prereq_truth_escalate_probe_failure_is_an_ordinary_deferral_not_a_block():
    """An ESCALATE caused by a FAILED live probe (`escalate_probe_failure`)
    — the branch head or PR state could not be confirmed — is inconclusive,
    never a confirmed block: unlike a confirmed escalate (the test above),
    this must fall through to the dep's own `dep_state` reasoning exactly
    like `NEXT_ACTION_UNKNOWN` does, so the dependent merely defers and
    retries next tick instead of latching `blocked` on a transient `gh`
    read failure."""
    dep_key = entry_key(REPO, 2256)
    entries = [
        entry(2140, position=0, after=(dep_key,)),
        entry(2256, position=1, state=STATE_WAITING),
    ]
    plan = plan_tick(
        entries, board(), capacity=2,
        prereq_truth={
            dep_key: EntryTruth(
                repo_name=REPO,
                issue_number=2256,
                next_action=NEXT_ACTION_ESCALATE,
                next_action_reason="branch head could not be read live",
                escalate_probe_failure=True,
            ),
        },
    )
    assert plan.blocked == ()
    deferral = next(d for d in plan.deferrals if d.key == entry_key(REPO, 2140))
    assert "it will never satisfy" not in deferral.reason


def test_prereq_truth_unknown_falls_back_to_the_pre_3934_dep_state_reasoning():
    """`NEXT_ACTION_UNKNOWN` means no live access was even gathered for the
    dep this tick — the same "nothing to go on" as the dep being absent from
    `prereq_truth` at all. The #3368 unconfirmed-probe-failure carve-out
    (which `EntryTruth` has no equivalent vocabulary for) must still apply
    unchanged in that case."""
    dep_key = entry_key(REPO, 1059)
    dep_reason = (
        f"{dep_key}'s merge gate could not be read this tick (no PR number "
        "yet) — this is NOT a confirmed-still-shut gate, only a failed "
        "probe; #2230's sweep will try again next tick rather than "
        "guessing (#2806)"
    )
    entries = [
        entry(1059, position=0, state=STATE_BLOCKED, last_reason=dep_reason),
        entry(1060, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        prereq_truth={
            dep_key: EntryTruth(
                repo_name=REPO, issue_number=1059, next_action=NEXT_ACTION_UNKNOWN,
            ),
        },
    )
    assert plan.blocked == ()
    deferral = next(d for d in plan.deferrals if d.key == entry_key(REPO, 1060))
    assert "it will never satisfy" not in deferral.reason
    assert "retrying" in deferral.reason


def test_summarize_drive_queue_eligible_count_follows_live_truth_not_dep_state():
    """`summarize_drive_queue`'s `eligible` count (via `_after_satisfied`)
    must agree with a live tick's own verdict: a `waiting` dependent whose
    pre-req row still reads `blocked` is NOT eligible by `dep_state` alone,
    but IS once a live truth for that pre-req reads `mark_done`."""
    dep_key = entry_key(REPO, 2256)
    entries = [
        entry(2256, position=0, state=STATE_BLOCKED),
        entry(2140, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    without_truth = summarize_drive_queue(entries)
    assert without_truth.eligible == 0
    with_truth = summarize_drive_queue(
        entries,
        prereq_truth={
            dep_key: EntryTruth(
                repo_name=REPO, issue_number=2256, next_action=NEXT_ACTION_MARK_DONE,
            ),
        },
    )
    assert with_truth.eligible == 1


def test_summarize_drive_queue_eligible_count_respects_the_release_gate(monkeypatch):
    """#4346: `_after_satisfied` (and therefore `DriveQueueSummary.eligible`)
    must agree with `_resolve_prereqs`'s own verdict on a release-gated dep
    — a `done` pre-req must not count as eligible here while the next tick
    still blocks the dependent on it (#2096, one question one answer)."""
    monkeypatch.setattr(
        "coord.drive_queue.is_release_gated_upstream_gap",
        lambda entry_repo, entry_issue, dep: True,
    )
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(1654, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    summary = summarize_drive_queue(entries)
    assert summary.eligible == 0


def test_summarize_drive_queue_ride_along_deferral_is_not_a_stall():
    """#4245 part 7: a `waiting` row that is unsatisfied for a genuine,
    unrelated reason AND also names a riding ride-along member in its
    `after=` must land in `tranche_deferred` (work moving, just not its
    own row), not plain `waiting`/non-eligible, once the bundle's
    membership mapping is supplied — exactly like a tranche deferral.
    Without the mapping, the SAME queue (whose only `waiting` row is this
    one) wrongly reads `level == "stalled"`; with it, the deferral is
    recognised and the level is no longer `"stalled"`."""
    rider_key = entry_key(REPO, 2256)
    anchor_key = entry_key(REPO, 2200)
    unrelated_key = entry_key(REPO, 9999)
    # `unrelated_key` has no entry either, but a live truth makes it
    # genuinely unsatisfied on its own — this isolates the ride-along
    # mapping's effect on `tranche_deferred`/`level` from the (separate,
    # pre-existing) "absent dep reads as satisfied" default.
    truth = {
        unrelated_key: EntryTruth(
            repo_name=REPO,
            issue_number=9999,
            next_action=NEXT_ACTION_ESCALATE,
            escalate_probe_failure=False,
        ),
    }
    # The rider has no entry of its own — it is riding, so its queue row
    # was removed when the bundle formed.
    entries = [
        entry(2140, position=1, after=(unrelated_key, rider_key), state=STATE_WAITING),
    ]
    without_members = summarize_drive_queue(entries, prereq_truth=truth)
    assert without_members.eligible == 0
    assert without_members.level == "stalled"

    with_members = summarize_drive_queue(
        entries, prereq_truth=truth, ride_along_members={rider_key: anchor_key}
    )
    assert with_members.eligible == 0
    assert with_members.level != "stalled"


def test_prereq_truth_never_shadows_the_already_done_board_signal():
    """#3931's `already_done` ("premise-refused on the specific 'already
    implemented' finding") is a board-level signal `EntryTruth` does not
    yet have its own equivalent of — `_derive_next_action` reads ANY
    `refused_premise` worker outcome as `escalate`, generic or
    already-done alike. A live truth reading `escalate` for such a dep
    must NOT override `facts.already_done`'s own, more-informed
    "satisfied" verdict — `facts` is consulted first, exactly as it was
    before #3934."""
    dep_key = entry_key(REPO, 2256)
    entries = [
        entry(2256, position=0, state=STATE_PARKED, attempts=0,
              last_reason=f"already implemented — {PREMISE_REFUSAL_MARKER}"),
        entry(2140, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(
        entries, board(already_done=(2256,)), capacity=2,
        prereq_truth={
            dep_key: EntryTruth(
                repo_name=REPO,
                issue_number=2256,
                next_action=NEXT_ACTION_ESCALATE,
                next_action_reason=(
                    "latest worker leg exited 'refused_premise' — needs "
                    "operator recovery, not another dispatch"
                ),
            ),
        },
    )
    assert plan.launch is not None and plan.launch.issue == 2140


def test_after_satisfied_fired_gate_outranks_a_mark_done_truth():
    """`_after_satisfied`'s `_entry_is_holding` check is consulted BEFORE
    *prereq_truth* — a pre-req's own `--hold-after` gate having FIRED is a
    later, stronger fact than a live `mark_done` truth read before that
    gate fired, and must still hold the dependent regardless of what the
    truth says."""
    dep_key = entry_key(REPO, 2256)
    entries = [
        held(2256),
        entry(2140, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    summary = summarize_drive_queue(
        entries,
        prereq_truth={
            dep_key: EntryTruth(
                repo_name=REPO, issue_number=2256, next_action=NEXT_ACTION_MARK_DONE,
            ),
        },
    )
    assert summary.eligible == 0


def test_prereq_truth_never_shadows_a_dep_state_already_done_row():
    """A pre-req the QUEUE ITSELF confirmed `done` this tick (`dep_state in
    STATE_DONE_LIKE`) is at least as trustworthy a positive signal as
    `facts.landed`/`already_done` (see the test above) — it must not be
    shadowed by a live truth whose own probe happens to fail against that
    same pre-req. Without this ordering a confirmed merge would
    permanently block its dependent on nothing more than a flaky `gh`
    read."""
    dep_key = entry_key(REPO, 2256)
    entries = [
        entry(2256, position=0, state=STATE_DONE),
        entry(2140, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(
        entries, board(), capacity=2,
        prereq_truth={
            dep_key: EntryTruth(
                repo_name=REPO,
                issue_number=2256,
                next_action=NEXT_ACTION_ESCALATE,
                next_action_reason="PR closed without merging",
                escalate_probe_failure=False,
            ),
        },
    )
    assert plan.launch is not None and plan.launch.issue == 2140


# ── #2602 recovery half: a live re-check resumes the "unknown pre-req" ────
# blocked shape too, not just "queued but blocked/failed" (#2362's original
# scope). Before this, `pre-req is not queued, not merged and not open on
# the board` was PERMANENT — the module docstring said so outright — and
# claude-coordinator#2602 (coord-portal#145/#149/#150, 2026-08-22) is the
# live incident: a pre-req that merged/closed left the queue faster than the
# periodic `/board` build could catch up, and every entry chained `--after`
# it sat `blocked` until an operator hand-removed and re-added them.


def test_a_blocked_entry_resumes_once_a_live_recheck_confirms_its_unknown_prereq_landed():
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(
            1654,
            position=1,
            after=(dep_key,),
            state=STATE_BLOCKED,
            attempts=2,
            resumes=0,
            last_reason=(
                f"pre-req {dep_key} is not queued, not merged and not open on "
                "the board (unknown issue, or the board has not synced it — "
                "try `coord sync`)"
            ),
        ),
    ]
    # The cached board still has NOTHING for the dep (exactly the incident
    # shape) — only the live re-check confirms it landed.
    plan = plan_tick(
        entries, board(), capacity=1, live_prereq_terminal={dep_key: True}
    )
    reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 1654))
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert reconcile.updates["resumes"] == 1
    assert plan.launch is not None and plan.launch.issue == 1654


def test_a_blocked_entry_with_the_unknown_prereq_reason_stays_blocked_without_live_evidence():
    """Same shape as above, but no live re-check ran this tick (or it ran and
    came back inconclusive) — this must stay EXACTLY the pre-#2602 behaviour:
    still blocked, no false resume from board facts alone."""
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(
            1654,
            position=1,
            after=(dep_key,),
            state=STATE_BLOCKED,
            attempts=2,
            last_reason=(
                f"pre-req {dep_key} is not queued, not merged and not open on "
                "the board (unknown issue, or the board has not synced it — "
                "try `coord sync`)"
            ),
        ),
    ]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles == ()
    assert plan.launch is None


# ── #2715: the queue's OWN `done` record satisfies a pre-req immediately ───
#
# `_resolve_prereqs` had exactly one proof a pre-req was satisfied —
# `board.facts(dep).landed`, i.e. the CACHED `issues` row — with no case for
# the dep's own `states` entry already reading `STATE_DONE`. That cache is a
# periodic `/board` build, not a live read, so a pre-req the queue itself
# just merged (e.g. #2350's `coord merge --only` fast path, which writes
# `STATE_DONE` straight from the merge queue's own confirmed `MERGED` row —
# see `_run_merge_only_candidates` in coord/commands/drive_queue.py) reads as
# still-outstanding here for however long that cache takes to catch up —
# observed at over 10 minutes / three ticks on claude-coordinator#2706
# (2026-08-24). Every `STATE_DONE` write in the queue is gated on a landed
# fact (either `board.facts(...).landed` itself, or the merge queue's own
# live-verified `MERGED` row), never written speculatively — so the dep's own
# `states` entry reading `done` is exactly as trustworthy as `facts.landed`,
# and does not need to wait for the cache to independently confirm it.


def test_a_waiting_entrys_prereq_is_satisfied_by_the_queues_own_done_state_before_the_board_cache_catches_up():
    """The dep's queue row already reads `STATE_DONE` (the queue's own
    record of having landed it), but the cached board has NOT caught up yet
    — `board()` here carries nothing for the dep at all, exactly like a
    stale `issues` cache. A `waiting` entry naming it as a pre-req must
    launch THIS tick rather than defer on 'waiting on ... (queued, done)'."""
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(1654, position=1, after=(dep_key,), state=STATE_WAITING),
    ]
    plan = plan_tick(entries, board(), capacity=2)
    assert plan.deferrals == ()
    assert plan.blocked == ()
    assert plan.launch is not None and plan.launch.issue == 1654


def test_a_blocked_entry_resumes_once_its_prereqs_queue_row_reads_done_even_before_the_board_cache_catches_up():
    """The exact claude-coordinator#2706 shape: #1654(-analog) was already
    `blocked` on #1650(-analog) reading `blocked` at the time — an
    unsatisfiable verdict, correctly recorded. #1650 then landed via the
    queue's own #2350 merge-only fast path, flipping its OWN row straight to
    `STATE_DONE` — but the cached board (`board()` here, carrying nothing for
    #1650) has not caught up. Before #2715 this sat blocked for however long
    that cache took (observed 10m14s / three ticks live); the fix must
    resume it on the very next tick, no cache round trip required."""
    dep_key = entry_key(REPO, 1650)
    entries = [
        entry(
            1650,
            position=0,
            state=STATE_DONE,
            last_reason=(
                "merged directly from the tick — Test/Review were already "
                "satisfied, Merge was the only gate left (#2350)"
            ),
        ),
        entry(
            1654,
            position=1,
            after=(dep_key,),
            state=STATE_BLOCKED,
            attempts=2,
            resumes=0,
            last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
        ),
    ]
    plan = plan_tick(entries, board(), capacity=2)
    reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 1654))
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert reconcile.updates["resumes"] == 1
    # …and falls straight into this SAME tick's launch selection — no cache
    # round trip, no extra tick spent doing nothing (#2715).
    assert plan.launch is not None and plan.launch.issue == 1654


# ── #2756: partial satisfaction — resume to `waiting`, not stay `blocked` ──
#
# `_resolve_prereqs` walks `entry.after` in order and returns the FIRST
# unsatisfiable verdict it finds, so a `blocked` entry's frozen `last_reason`
# may name only ONE of several pre-reqs. Before this fix, `_reconcile_blocked_
# after` only resumed once EVERY named pre-req had landed (`dependency_reason`
# empty) — so an entry stayed `blocked`, wearing its now-false "will never
# satisfy" reason about a pre-req that had already cleared, for as long as ANY
# *other* pre-req remained merely in flight. claude-coordinator#2741
# (2026-08-24) is the live incident: nine `after=` entries from an overly
# broad `tests/` declaration, one of which (#2731) merged while five others
# were still queued/running — the row stayed red with a false claim about
# #2731 specifically until the slowest sibling finally landed.


def test_a_blocked_entry_resumes_to_waiting_when_its_unsatisfiable_prereq_clears_but_a_sibling_prereq_is_still_in_flight():
    """The #2741 shape, minimised: two named pre-reqs, one dead (the one the
    frozen `last_reason` names) and one merely queued. Once the dead one
    lands, the re-derived verdict is no longer unsatisfiable — even though
    the second pre-req is still outstanding — so the entry must resume to
    `waiting` (an accurate, live "waiting on ..." reason takes over on the
    next real tick) rather than stay `blocked` asserting an impossibility
    about a pre-req that already merged.

    #4310: this resume spends no `resumes` budget at all — the surviving
    pre-req is merely queued/waiting, never itself `blocked`/`failed`, so
    this is not the row's own failure and must not count against the SAME
    cap an unrelated dispatch failure of its own would later need."""
    dep_done = entry_key(REPO, 1650)
    dep_waiting = entry_key(REPO, 1651)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(1651, position=1, state=STATE_WAITING),
        entry(
            1654,
            position=2,
            after=(dep_done, dep_waiting),
            state=STATE_BLOCKED,
            attempts=2,
            resumes=0,
            last_reason=f"pre-req {dep_done} is queued but blocked — it will never satisfy",
        ),
    ]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=3)
    reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 1654))
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert "resumes" not in reconcile.updates
    # It does NOT launch this same tick — `dep_waiting` has not landed — but
    # critically it is no longer pinned `blocked`; it falls into step 4's
    # ordinary deferral, exactly like any other `waiting` entry with an
    # outstanding pre-req.
    assert plan.launch is None or plan.launch.issue != 1654


def test_a_blocked_entry_stays_blocked_when_a_different_named_prereq_is_independently_unsatisfiable():
    """Guard against over-widening the resume: the FIRST dep clears, but a
    SECOND named pre-req is independently dead (itself `blocked`/`failed`).
    The re-derived verdict is STILL unsatisfiable — just for a different
    dep — so #2756 must not resume this entry; only the merely-in-flight
    case should."""
    dep_done = entry_key(REPO, 1650)
    dep_dead = entry_key(REPO, 1651)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(1651, position=1, state=STATE_FAILED),
        entry(
            1654,
            position=2,
            after=(dep_done, dep_dead),
            state=STATE_BLOCKED,
            attempts=2,
            last_reason=f"pre-req {dep_done} is queued but blocked — it will never satisfy",
        ),
    ]
    plan = plan_tick(entries, board(merged=(1650,)), capacity=3)
    assert all(r.key != entry_key(REPO, 1654) for r in plan.reconciles)
    assert plan.launch is None


# ── #2404 review: a CHAINED (two-hop) after= block, not just single-hop ────
#
# The live incident this issue is about (claude-coordinator#2284-#2288) was
# never a single `after=` edge: #2284-#2288 all declared `after=2283`, and
# #2283 was ITSELF `blocked` on `after=2282` — a two-hop chain (root 2282 ->
# middle 2283 -> leaf 2284..2288), not the one-hop shape every test above
# pins. `_reconcile_blocked_after`'s resume check is driven entirely by
# `board.facts(dep).landed` — a real, board-derived merge fact, never by a
# dependency's in-tick `states` entry — so in principle each hop should
# resolve independently the moment ITS OWN named pre-req actually lands,
# with no special-casing needed for the chain shape. These two tests are the
# repro the review asked for: they exercise `plan_tick` against an actual
# two-hop graph to confirm that holds (it does), and pin the one subtlety a
# naive "chain" fix could get wrong — a leaf must not resume just because
# its immediate pre-req was ITSELF re-queued to `waiting` this same tick;
# only that pre-req actually landing (merged/closed) may resume the leaf.


def test_a_two_hop_after_chain_resumes_in_one_tick_once_both_hops_have_landed():
    """The exact live-incident shape: by the time anyone looked, BOTH the
    root (2282-analog) and the middle (2283-analog) pre-reqs had already
    merged — the middle's queue row just hadn't been reconciled yet. A
    single tick must resolve the WHOLE chain: the middle reconciles to
    `done` via #2055's landed check, and the leaf (2284..2288-analog),
    reading the middle's REAL board fact rather than its stale on-disk
    `blocked` state, resumes to `waiting` in that same tick — no operator
    action, and no second tick needed once both merges are real."""
    root = entry_key(REPO, 1650)
    middle = entry_key(REPO, 1654)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(
            1654,
            position=1,
            after=(root,),
            state=STATE_BLOCKED,
            attempts=2,
            last_reason=f"pre-req {root} is queued but blocked — it will never satisfy",
        ),
        entry(
            1658,
            position=2,
            after=(middle,),
            state=STATE_BLOCKED,
            attempts=1,
            last_reason=f"pre-req {middle} is queued but blocked — it will never satisfy",
        ),
    ]
    # Both the root AND the middle have actually merged — mirrors the live
    # incident, where #2283 (middle) itself showed `done — issue already
    # merged while blocked (#2055)` once anyone looked.
    plan = plan_tick(entries, board(merged=(1650, 1654)), capacity=3)

    middle_reconcile = next(r for r in plan.reconciles if r.key == middle)
    assert middle_reconcile.outcome == "done"
    assert middle_reconcile.updates["state"] == STATE_DONE

    leaf_reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 1658))
    assert leaf_reconcile.outcome == "resumed"
    assert leaf_reconcile.updates["state"] == STATE_WAITING
    assert leaf_reconcile.updates["attempts"] == 0
    assert leaf_reconcile.updates["resumes"] == 1

    # …and, exactly like the single-hop case, the freshly-resumed leaf falls
    # straight into this SAME tick's launch selection.
    assert plan.launch is not None and plan.launch.issue == 1658


def test_a_two_hop_after_chain_leaf_cascades_to_waiting_but_does_not_launch_until_its_own_prereq_lands():
    """Once the root lands, the middle resumes to `waiting` THIS tick
    (single-hop #2362 behaviour) — and, because the root is fully landed,
    the middle also happens to be immediately launchable and takes this
    tick's `plan.launch`. The leaf's own named pre-req is the MIDDLE, which
    has only been re-queued, not merged — so the leaf must NOT be treated
    as satisfied/launchable, even though `states[middle]` already reads
    `waiting` by the time the leaf is walked in this same tick.

    #2756: the middle is no longer `blocked`/`failed` either, though — so
    the leaf's frozen "it will never satisfy" claim about the middle is now
    equally false, one hop up the chain from the issue's original repro.
    The same partial-satisfaction resume that clears the middle must
    cascade to the leaf too: it comes back `waiting`, with a live
    "waiting on middle" reason, rather than staying pinned `blocked` with a
    stale, now-false reason of its own. Resuming to `waiting` is NOT the
    same as declaring it launchable — :func:`_resolve_prereqs` still gates
    the leaf's actual launch on the middle reaching real `facts.landed`,
    which is the guard against a naive "propagate through `states`" chain
    fix this test originally pinned."""
    root = entry_key(REPO, 1650)
    middle = entry_key(REPO, 1654)
    entries = [
        entry(1650, position=0, state=STATE_DONE),
        entry(
            1654,
            position=1,
            after=(root,),
            state=STATE_BLOCKED,
            attempts=2,
            last_reason=f"pre-req {root} is queued but blocked — it will never satisfy",
        ),
        entry(
            1658,
            position=2,
            after=(middle,),
            state=STATE_BLOCKED,
            attempts=1,
            last_reason=f"pre-req {middle} is queued but blocked — it will never satisfy",
        ),
    ]
    # Only the root has landed — the middle has not (it is only about to be
    # re-queued to `waiting` THIS tick, not merged).
    plan = plan_tick(entries, board(merged=(1650,)), capacity=3)

    middle_reconcile = next(r for r in plan.reconciles if r.key == middle)
    assert middle_reconcile.outcome == "resumed"
    assert middle_reconcile.updates["state"] == STATE_WAITING
    # The middle's OWN pre-req (root) is fully landed, so it is immediately
    # launchable and claims this tick's single launch slot.
    assert plan.launch is not None and plan.launch.issue == 1654

    # The leaf ALSO resumes to `waiting` this same tick — no longer pinned
    # `blocked` with a false "will never satisfy" claim about the middle —
    # but it is not the one that launches: its own pre-req (the middle) has
    # not itself reached `facts.landed` yet.
    leaf_reconcile = next(r for r in plan.reconciles if r.key == entry_key(REPO, 1658))
    assert leaf_reconcile.outcome == "resumed"
    assert leaf_reconcile.updates["state"] == STATE_WAITING
    assert plan.launch.issue != 1658


def test_is_unsatisfiable_prereq_reason_recognises_only_the_exact_verdict_shapes():
    from coord.drive_queue import _is_unsatisfiable_prereq_reason

    assert _is_unsatisfiable_prereq_reason(
        "pre-req claude-coordinator#1650 is queued but blocked — it will never satisfy"
    )
    # #2602: the "unknown to the cached board" verdict is now ALSO recognised
    # — `_reconcile_blocked_after`'s self-heal covers it too, given a live
    # re-check.
    assert _is_unsatisfiable_prereq_reason(
        "pre-req claude-coordinator#1650 is not queued, not merged and not "
        "open on the board (unknown issue, or the board has not synced it "
        "— try `coord sync`)"
    )
    assert not _is_unsatisfiable_prereq_reason("dependency cycle: a -> b -> a")
    assert not _is_unsatisfiable_prereq_reason(
        "drive session died without landing the work 2/2 times — giving up"
    )
    assert not _is_unsatisfiable_prereq_reason("")
    assert not _is_unsatisfiable_prereq_reason(None)


def test_a_blocked_entry_that_lands_still_reconciles_to_done_before_any_gate_check():
    """#2055's landed check runs BEFORE #2230's gate re-check — a merged
    issue reconciles to `done` even if a live override would say 'blocked'."""
    entries = [_blocked_entry(309, position=3)]
    plan = plan_tick(
        entries,
        board(merged=(309,)),
        capacity=1,
        live_blocked_gate={entry_key(REPO, 309): True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
    assert reconcile.updates["state"] == STATE_DONE


def test_a_blocked_entry_resumes_from_the_cheap_cached_board_signal_too():
    """No live override at all (the thin-client lane, where `/board` already
    carries a `merge_plan` section for free) — `IssueFacts.merge_gate_status`
    alone is enough evidence to resume."""
    key = entry_key(REPO, 309)
    view = BoardView(issues={key: IssueFacts(known=True, merge_gate_status="READY")})
    entries = [_blocked_entry(309, position=3)]
    plan = plan_tick(entries, view, capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0


def test_a_blocked_entry_stays_blocked_on_a_cached_still_blocked_board_signal():
    key = entry_key(REPO, 309)
    view = BoardView(
        issues={key: IssueFacts(known=True, merge_gate_status="BLOCKED")}
    )
    entries = [_blocked_entry(309, position=3)]
    plan = plan_tick(entries, view, capacity=1)
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_blocked_entry_takes_the_merge_only_path_when_test_review_are_also_clear():
    """#2350: Merge is the only remaining gate — the board already shows
    Test passed and Review approved — so the tick attempts `coord merge
    --only` directly instead of writing `STATE_WAITING` for a relaunch."""
    key = entry_key(REPO, 309)
    entries = [_blocked_entry(309, position=3, resumes=0)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={key: False},
        merge_only_ready={key: True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "merge_only"
    # No state write here — the shell decides the entry's real next state
    # from the live outcome of the merge attempt (see `Reconcile`'s
    # `merge_only` outcome docstring).
    assert reconcile.updates == {}
    assert plan.merge_only == (entries[0],)
    # No capacity spent, no relaunch competing for a slot.
    assert plan.launch is None


def test_a_blocked_entry_with_review_still_pending_falls_through_to_the_ordinary_resume():
    """The negative case: the gate reads clear, but `merge_only_ready` is
    False (Test not yet run, or Review not yet in) — the shortcut must not
    fire early; this takes EXACTLY the pre-#2350 `resumed` path."""
    key = entry_key(REPO, 309)
    entries = [_blocked_entry(309, position=3, resumes=0)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={key: False},
        merge_only_ready={key: False},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["resumes"] == 1
    assert plan.merge_only == ()
    assert plan.launch is not None and plan.launch.issue == 309


def test_a_blocked_entry_with_no_merge_only_signal_at_all_also_falls_through():
    """Absence (the shell's `_fetch_merge_only_ready` never computed a
    reading for this key — no PR yet, an unreadable config, etc.) must
    degrade to today's behaviour too, not just an explicit `False`."""
    key = entry_key(REPO, 309)
    entries = [_blocked_entry(309, position=3, resumes=0)]
    plan = plan_tick(
        entries, board(), capacity=1, live_blocked_gate={key: False}
    )
    assert plan.reconciles[0].outcome == "resumed"
    assert plan.merge_only == ()


def test_a_blocked_entry_past_the_resume_ceiling_never_takes_the_merge_only_path():
    """The #2230 oscillation ceiling outranks #2350: an entry that has
    already cycled MAX_BLOCKED_RESUMES times stays blocked — whether the
    next chance would have been a relaunch or a direct merge attempt."""
    from coord.drive_queue import MAX_BLOCKED_RESUMES

    key = entry_key(REPO, 309)
    entries = [_blocked_entry(309, position=3, resumes=MAX_BLOCKED_RESUMES)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_blocked_gate={key: False},
        merge_only_ready={key: True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "oscillating"
    assert plan.merge_only == ()
    assert plan.launch is None


def test_a_parked_entry_takes_the_merge_only_path_on_a_live_gate_recheck():
    """The `parked` counterpart (#1891/#2182's live re-check), via the SAME
    `live_ci_gate`-clear branch a `resumed` reconcile would otherwise take."""
    key = entry_key(REPO, 2350)
    entries = [entry(2350, position=3, state="parked", attempts=0)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_ci_gate={key: False},
        merge_only_ready={key: True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "merge_only"
    assert reconcile.updates == {}
    assert plan.merge_only == (entries[0],)
    assert plan.launch is None


def test_a_parked_entry_with_review_still_pending_falls_through_to_the_ordinary_resume():
    key = entry_key(REPO, 2350)
    entries = [entry(2350, position=3, state="parked", attempts=0)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_ci_gate={key: False},
        merge_only_ready={key: False},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert plan.merge_only == ()
    assert plan.launch is not None and plan.launch.issue == 2350


def test_is_permanent_block_reason_recognises_all_known_markers_and_nothing_else():
    from coord.drive_queue import is_permanent_block_reason

    assert is_permanent_block_reason("... (#1844); blocking without spending an attempt")
    assert is_permanent_block_reason("... (#2019); blocking without spending an attempt")
    # #3454: the #2972 fix-round ceiling joined the permanent set — see
    # test_a_fix_round_ceiling_block_never_auto_resumes below for why.
    assert is_permanent_block_reason(
        "fix-round ceiling reached across relaunches (#2972): 3 work leg(s) "
        "already run against a budget of 3 — giving up"
    )
    # #3522: the issue_resolution_closing_keyword_in_commit refusal — see
    # test_an_issue_resolution_reword_blocked_entry_is_never_resumed below.
    assert is_permanent_block_reason(
        "merge attempted 3 times without landing.\n   Last board state: "
        "status='PENDING' reason='a commit message on this branch "
        "contains a closing keyword ... (#3522)'"
    )
    assert not is_permanent_block_reason(
        "drive session died without landing the work 2/2 times — giving up"
    )
    assert not is_permanent_block_reason("")
    assert not is_permanent_block_reason(None)


def test_is_fix_round_ceiling_reason_matches_only_the_2972_marker():
    """#3454: the narrower predicate `coord.commands.drive_queue` uses to
    also stop its OWN independent stale-rebase auto-dispatch — must not
    fire for the OTHER two permanent-block markers, or that other call site
    would silently widen to #1844/#2019 rows too."""
    from coord.drive_queue import is_fix_round_ceiling_reason

    assert is_fix_round_ceiling_reason(
        "fix-round ceiling reached across relaunches (#2972): giving up"
    )
    assert not is_fix_round_ceiling_reason(
        "... (#1844); blocking without spending an attempt"
    )
    assert not is_fix_round_ceiling_reason(
        "... (#2019); blocking without spending an attempt"
    )
    assert not is_fix_round_ceiling_reason(
        "drive session died without landing the work 2/2 times — giving up"
    )
    assert not is_fix_round_ceiling_reason("")
    assert not is_fix_round_ceiling_reason(None)


def test_is_fix_round_ceiling_blocked_requires_both_state_and_reason():
    """#3454 review: `is_fix_round_ceiling_blocked` is the ONE predicate
    `coord.commands.drive_queue` (via `_fix_round_ceiling_blocked_keys`) AND
    `coord.notify` (via `_fix_round_ceiling_blocked_for_work`) now both
    call — must require the LIVE `blocked` state, not just a reason string
    that merely mentions #2972 (e.g. a stale/archived one from a row an
    operator already removed and re-added)."""
    from coord.drive_queue import STATE_BLOCKED, STATE_WAITING, is_fix_round_ceiling_blocked

    ceiling_reason = "fix-round ceiling reached across relaunches (#2972): giving up"
    assert is_fix_round_ceiling_blocked(STATE_BLOCKED, ceiling_reason)
    assert not is_fix_round_ceiling_blocked(STATE_WAITING, ceiling_reason)
    assert not is_fix_round_ceiling_blocked(
        STATE_BLOCKED, "... (#1844); blocking without spending an attempt"
    )
    assert not is_fix_round_ceiling_blocked(STATE_BLOCKED, None)


def test_fix_round_ceiling_blocked_for_issue_reads_live_row_through_the_predicate():
    """#3756: `fix_round_ceiling_blocked_for_issue` is the ONE lookup every
    dispatcher — not just `coord.commands.drive_queue` and `coord.notify`,
    but now `coord.auto_loop`'s review→fix path too — must call instead of
    re-deriving "is this (repo, issue) ceiling-blocked" from a row it reads
    itself. Exercise the real read (`coord.state.get_drive_queue_entry`) and
    the real `QueueEntry.from_row` + `is_fix_round_ceiling_blocked` wiring,
    not a mock of the wrapper itself."""
    from unittest.mock import patch

    from coord.drive_queue import STATE_BLOCKED, STATE_WAITING, fix_round_ceiling_blocked_for_issue

    blocked_row = {
        "repo_name": REPO,
        "issue_number": 3756,
        "state": STATE_BLOCKED,
        "last_reason": "fix-round ceiling reached across relaunches (#2972): giving up",
    }
    with patch("coord.state.get_drive_queue_entry", return_value=blocked_row):
        assert fix_round_ceiling_blocked_for_issue(REPO, 3756) is True

    waiting_row = dict(blocked_row, state=STATE_WAITING)
    with patch("coord.state.get_drive_queue_entry", return_value=waiting_row):
        assert fix_round_ceiling_blocked_for_issue(REPO, 3756) is False

    with patch("coord.state.get_drive_queue_entry", return_value=None):
        assert fix_round_ceiling_blocked_for_issue(REPO, 3756) is False


def test_conflict_fix_leg_is_noop_only_when_head_unchanged_and_mergeable():
    """#4563: the whole definition of a no-op conflict-fix leg — the
    branch's head never moved AND GitHub already reported it cleanly
    mergeable, so the leg had nothing to fix in the first place.

    *head_unmoved* is taken as a plain bool — the same verdict
    ``coord.reconcile._head_unmoved_verdict`` already computes — rather
    than a pair of SHAs, so there is only ever one function answering "did
    this leg's branch move?" (#4563 review)."""
    from coord.drive_queue import conflict_fix_leg_was_noop

    assert conflict_fix_leg_was_noop(head_unmoved=True, mergeable=True)
    # Head moved — real progress, never a no-op, whatever `mergeable` reads.
    assert not conflict_fix_leg_was_noop(head_unmoved=False, mergeable=True)
    # Head unchanged, but a real (or unknown) conflict — not proven to be a
    # no-op; could be a genuine, unresolved failure.
    assert not conflict_fix_leg_was_noop(head_unmoved=True, mergeable=False)
    assert not conflict_fix_leg_was_noop(head_unmoved=True, mergeable=None)


def test_update_conflict_fix_noop_streak_accumulates_and_resets():
    """#4563 acceptance: a conflict-fix that moves the head is still
    progress and resets the no-op count — never just one more tick of the
    same streak."""
    from coord.drive_queue import update_conflict_fix_noop_streak

    streak = 0
    streak = update_conflict_fix_noop_streak(streak, leg_was_noop=True)
    assert streak == 1
    streak = update_conflict_fix_noop_streak(streak, leg_was_noop=True)
    assert streak == 2
    # A leg that actually moved the head (or fixed a real conflict) resets
    # the streak back to zero — it is progress, not a third no-op.
    streak = update_conflict_fix_noop_streak(streak, leg_was_noop=False)
    assert streak == 0


def test_next_action_stays_on_conflict_fix_below_the_noop_ceiling():
    """A single no-op is not yet distinguishable from a live race — the
    drive keeps trying conflict-fix until the streak actually reaches the
    ceiling."""
    from coord.drive_queue import (
        CONFLICT_FIX_ACTION_CONFLICT_FIX,
        next_action_for_conflict_fix_noop_streak,
    )

    assert (
        next_action_for_conflict_fix_noop_streak(0, ci_red=False)
        == CONFLICT_FIX_ACTION_CONFLICT_FIX
    )
    assert (
        next_action_for_conflict_fix_noop_streak(1, ci_red=True)
        == CONFLICT_FIX_ACTION_CONFLICT_FIX
    )


def test_next_action_after_two_noops_with_red_ci_is_ci_fix():
    """#4563 acceptance: two no-op conflict-fix completions on an unchanged
    head, PR mergeable, CI red: the next action is `ci-fix` — the real,
    fixable problem quadraui#4103 actually had."""
    from coord.drive_queue import (
        CONFLICT_FIX_ACTION_CI_FIX,
        conflict_fix_leg_was_noop,
        next_action_for_conflict_fix_noop_streak,
        update_conflict_fix_noop_streak,
    )

    streak = 0
    for _ in range(2):
        was_noop = conflict_fix_leg_was_noop(head_unmoved=True, mergeable=True)
        assert was_noop
        streak = update_conflict_fix_noop_streak(streak, leg_was_noop=was_noop)

    assert (
        next_action_for_conflict_fix_noop_streak(streak, ci_red=True)
        == CONFLICT_FIX_ACTION_CI_FIX
    )


def test_next_action_after_two_noops_with_green_ci_escalates_once():
    """#4563: no conflict, no red CI, and the same leg type has already
    proven twice it does nothing — escalate once, then go quiet for this
    same streak rather than re-paging on every later tick."""
    from coord.drive_queue import (
        CONFLICT_FIX_ACTION_ESCALATE,
        CONFLICT_FIX_ACTION_NONE,
        next_action_for_conflict_fix_noop_streak,
    )

    assert (
        next_action_for_conflict_fix_noop_streak(2, ci_red=False)
        == CONFLICT_FIX_ACTION_ESCALATE
    )
    assert (
        next_action_for_conflict_fix_noop_streak(
            2, ci_red=False, already_escalated=True
        )
        == CONFLICT_FIX_ACTION_NONE
    )


def test_conflict_fix_noop_escalation_reason_names_the_legs_and_is_recognised():
    """#4563 acceptance ("escalates once, naming the legs"): the
    escalation text names the actual no-op legs, and the marker it carries
    round-trips through `is_conflict_fix_noop_escalated_reason`."""
    from coord.drive_queue import (
        conflict_fix_noop_escalation_reason,
        is_conflict_fix_noop_escalated_reason,
    )

    reason = conflict_fix_noop_escalation_reason(["88ca6f31", "74fa6749"])
    assert "88ca6f31" in reason
    assert "74fa6749" in reason
    assert "2 consecutive" in reason
    assert is_conflict_fix_noop_escalated_reason(reason)
    assert not is_conflict_fix_noop_escalated_reason("merge attempted 3 times")
    assert not is_conflict_fix_noop_escalated_reason(None)


def test_conflict_fix_noop_escalation_reason_says_unknown_for_no_identifiers():
    """#4563 review (nit): an empty `leg_identifiers` has no observed
    count to report — say "unknown" rather than fabricating one from the
    ceiling constant."""
    from coord.drive_queue import (
        conflict_fix_noop_escalation_reason,
        is_conflict_fix_noop_escalated_reason,
    )

    reason = conflict_fix_noop_escalation_reason([])
    assert "unknown consecutive" in reason
    assert not is_conflict_fix_noop_escalated_reason("")


def test_is_checks_stale_race_giveup_reason_requires_both_markers():
    """#3859: the quadraui#1961 shape — a drive that burned its whole
    merge-attempt budget, whose LAST diagnostic named CI staleness — is
    distinct from any other exhausted-attempts give-up."""
    from coord.drive_queue import is_checks_stale_race_giveup_reason

    assert is_checks_stale_race_giveup_reason(
        "merge attempted 3 times without landing.\n"
        "   Last board state: status='CONFLICT' reason='none'\n"
        "   Last `coord merge --only` diagnostic:\n"
        "     CI stale: checks predate the current base — rebase onto main"
    )
    # Exhausted attempts, but the last diagnostic names a real conflict,
    # not staleness.
    assert not is_checks_stale_race_giveup_reason(
        "merge attempted 3 times without landing.\n"
        "   Last board state: status='CONFLICT' reason='none'\n"
        "   Last `coord merge --only` diagnostic:\n"
        "     merge conflict in foo.py"
    )
    # CI-stale text with no "merge attempted" give-up wording at all.
    assert not is_checks_stale_race_giveup_reason(
        "CI stale: checks predate the current base — rebase onto main"
    )
    assert not is_checks_stale_race_giveup_reason("")
    assert not is_checks_stale_race_giveup_reason(None)


def test_checks_stale_race_giveup_for_issue_reads_live_row_through_the_predicate():
    """Mirrors `test_fix_round_ceiling_blocked_for_issue_reads_live_row_
    through_the_predicate` exactly — the live `blocked` state is required,
    not just a reason string that happens to mention both markers."""
    from unittest.mock import patch

    from coord.drive_queue import (
        STATE_BLOCKED,
        STATE_WAITING,
        checks_stale_race_giveup_for_issue,
    )

    stale_race_reason = (
        "merge attempted 3 times without landing.\n"
        "   Last `coord merge --only` diagnostic:\n"
        "     CI stale: checks predate the current base — rebase onto main"
    )
    blocked_row = {
        "repo_name": REPO, "issue_number": 1961,
        "state": STATE_BLOCKED, "last_reason": stale_race_reason,
    }
    with patch("coord.state.get_drive_queue_entry", return_value=blocked_row):
        assert checks_stale_race_giveup_for_issue(REPO, 1961) is True

    waiting_row = dict(blocked_row, state=STATE_WAITING)
    with patch("coord.state.get_drive_queue_entry", return_value=waiting_row):
        assert checks_stale_race_giveup_for_issue(REPO, 1961) is False


def test_is_merge_attempts_exhausted_giveup_reason_excludes_the_two_narrower_siblings():
    """#4483: the plain quadraui#3885 shape — exhausted ``--max-merge-
    attempts`` against a diagnostic that names neither a sibling-merge race
    nor the SEPARATE #2972 lifetime fix-round ceiling."""
    from coord.drive_queue import is_merge_attempts_exhausted_giveup_reason

    assert is_merge_attempts_exhausted_giveup_reason(
        "drive exited for acme/widgets#3885 (exit_code=1): merge attempted "
        "3 times without landing.\n"
        "   Last board state: status='PENDING' reason='none'\n"
        "   Last `coord merge --only` diagnostic:\n"
        "     checks_pending — CI running: build, test, gtk\n"
        " (3/3 attempts) — giving up"
    )
    # The narrower checks-stale-race shape stays `is_checks_stale_race_
    # giveup_reason`'s alone.
    assert not is_merge_attempts_exhausted_giveup_reason(
        "merge attempted 3 times without landing.\n"
        "   Last `coord merge --only` diagnostic:\n"
        "     CI stale: checks predate the current base — rebase onto main"
    )
    # The SEPARATE #2972 lifetime fix-round ceiling stays
    # `is_fix_round_ceiling_reason`'s alone, even when its own prose
    # happens to also quote a merge-attempted death.
    assert not is_merge_attempts_exhausted_giveup_reason(
        "fix-round ceiling reached across relaunches (#2972): 2 work "
        "leg(s) already run — giving up (merge gate: merge attempted 3 "
        "times without landing)"
    )
    assert not is_merge_attempts_exhausted_giveup_reason("")
    assert not is_merge_attempts_exhausted_giveup_reason(None)


def test_merge_attempts_exhausted_blocked_for_issue_reads_live_row_through_the_predicate():
    """Mirrors `test_checks_stale_race_giveup_for_issue_reads_live_row_
    through_the_predicate` exactly — the live `blocked` state is required,
    not just a reason string that happens to match the marker."""
    from unittest.mock import patch

    from coord.drive_queue import (
        STATE_BLOCKED,
        STATE_WAITING,
        merge_attempts_exhausted_blocked_for_issue,
    )

    reason = (
        "merge attempted 3 times without landing.\n"
        "   Last `coord merge --only` diagnostic:\n"
        "     checks_pending — CI running: build, test, gtk\n"
        " (3/3 attempts) — giving up"
    )
    blocked_row = {
        "repo_name": REPO, "issue_number": 3885,
        "state": STATE_BLOCKED, "last_reason": reason,
    }
    with patch("coord.state.get_drive_queue_entry", return_value=blocked_row):
        assert merge_attempts_exhausted_blocked_for_issue(REPO, 3885) is True

    waiting_row = dict(blocked_row, state=STATE_WAITING)
    with patch("coord.state.get_drive_queue_entry", return_value=waiting_row):
        assert merge_attempts_exhausted_blocked_for_issue(REPO, 3885) is False

    with patch("coord.state.get_drive_queue_entry", return_value=None):
        assert merge_attempts_exhausted_blocked_for_issue(REPO, 3885) is False


def test_a_genuinely_dead_drive_without_ci_pending_still_retries_normally():
    """No regression: without `merge_ci_pending`, a dead drive takes the
    EXACT pre-#1891 path — this is byte-for-byte
    `test_a_dead_drive_is_requeued_at_the_same_position_with_an_attempt_spent`
    with an explicit (empty) `board()`, pinning that the new branch is
    opt-in, not a default."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(entries, board(), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "retry"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 1


# ── plan_tick: a permanent dispatch refusal blocks straight away (#1844) ────
#
# The defect #1845 did NOT fix: `_reconcile_running`'s death branch treats a
# drive refused by a deterministic pre-dispatch guard (`enforce_oracle_
# readiness`, `enforce_epic_dispatch_guard`) exactly like a genuine crash —
# it retries the identical guaranteed-to-fail dispatch, burns an attempt, and
# only reaches `blocked` after `max_attempts` is exhausted. This is the exact
# #1817 overnight shape: two identical, fully actionable refusals were
# retried and only THEN blocked, discarding the guard's own remedy along the
# way (`exit_reasons` alone, #1845's fix, only changes the WORDING of that
# outcome — see the tests above). `exit_refused` is what changes the
# DECISION: straight to `blocked`, attempts untouched, on the FIRST tick.


REFUSAL = (
    "drive exited for claude-coordinator#1817 (exit_code=5): dispatch failed: "
    "Issue #1817 is part of oracle-opted-in milestone ms-51 (Gate A "
    "satisfied) but has no acceptance slice yet — run `coord acceptance "
    "author claude-coordinator <tracking_issue> --issue 1817` first."
)


def test_a_permanent_refusal_blocks_immediately_with_attempts_unspent():
    """The acceptance criterion, asserted the way the issue insists on: on
    the attempt counter, not just the final state."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1650): REFUSAL},
        exit_refused={entry_key(REPO, 1650): True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "refused"
    assert reconcile.occupies is False
    # NOT `retry`: no requeue, no attempt spent — check both the reconcile
    # and the paired Blocked never touch `attempts` at all (a bare `0` would
    # also satisfy "attempts == 0" but wrongly imply a write happened).
    assert "attempts" not in reconcile.updates
    assert [b.key for b in plan.blocked] == [entry_key(REPO, 1650)]
    blocked = plan.blocked[0]
    assert "attempts" not in blocked.updates
    assert blocked.updates["state"] == STATE_BLOCKED
    # The guard's own message — remedy included — survives verbatim into
    # both the reconcile log line and what `coord drive-queue list`/`status`
    # will show as `last_reason`.
    assert REFUSAL in reconcile.reason
    assert REFUSAL in blocked.reason
    assert REFUSAL in blocked.updates["last_reason"]
    assert "coord acceptance author" in blocked.updates["last_reason"]
    assert "drive session died" not in blocked.reason


def test_a_permanent_refusal_blocks_even_on_a_fresh_entrys_first_tick():
    """Not just "no MORE attempts spent" — no attempt at all, ever, for a
    refusal observed on attempt 0. `entry.attempts` (the pre-tick value)
    must be what an operator sees after re-adding this exact entry."""
    entries = [entry(1817, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1817): REFUSAL},
        exit_refused={entry_key(REPO, 1817): True},
    )
    assert plan.reconciles[0].outcome == "refused"
    assert plan.blocked[0].updates.get("attempts") is None
    assert plan.launch is None


def test_exit_reason_without_the_refused_flag_still_retries_normally():
    """`exit_reasons` alone (a genuine death that happened to narrate why,
    #1845) must NOT trip the new `refused` branch — only `exit_refused`
    does. No regression on the #1845 behaviour pinned above."""
    entries = [entry(1650, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1650): REFUSAL},
        exit_refused={},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "retry"
    assert reconcile.updates["attempts"] == 1


def test_a_refused_entry_deep_into_its_attempt_budget_still_spends_none():
    """`exit_refused` short-circuits regardless of how many attempts this
    entry has already burned on genuine deaths — the LAST attempt is not
    "closer to exhausted", it is still a refusal, still costs nothing."""
    entries = [
        entry(1817, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1817): REFUSAL},
        exit_refused={entry_key(REPO, 1817): True},
    )
    assert plan.reconciles[0].outcome == "refused"  # not "exhausted"
    assert "attempts" not in plan.blocked[0].updates


def test_a_genuine_death_still_retries_and_exhausts_with_no_refused_flag():
    """Regression bar: the retry mechanism this issue explicitly leaves
    alone. Three genuine deaths recovered on attempt 2 the same overnight
    run #1844 is named for — this must keep working exactly as #1794/#1845
    left it when `exit_refused` says nothing (the default, `None`)."""
    entries = [entry(1650, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)]
    plan = plan_tick(entries, board(), capacity=1)
    assert plan.reconciles[0].outcome == "exhausted"
    assert plan.blocked[0].updates["attempts"] == DEFAULT_MAX_ATTEMPTS


# ── plan_tick: a size-triage-pending refusal parks, not blocks (#3971) ───────
#
# quadraui#2304 (2026-11-10 UTC): `coord.dispatch.enforce_preflight_guard`'s
# "a size-triage review is running — retry once it posts its verdict"
# refusal reaches `coord drive`'s subprocess boundary with the SAME
# `EXIT_DISPATCH_REFUSED` code every OTHER `DispatchRefused` carries (#1844)
# — but unlike those, it is TEMPORARY: the condition clears the moment the
# triage leg posts a verdict, no operator action needed. Before this, it
# fell into the generic `exit_refused` → `blocked` branch and stayed blocked
# forever, cascading `blocked` onto every `after=` dependent, even after the
# triage leg returned `proceed` three minutes later.

TRIAGE_PENDING_REFUSAL = (
    "drive exited for claude-coordinator#2304 (exit_code=5): dispatch "
    "failed: issue #2304 flagged by the preflight size scorer (score "
    "4/4): 3 file(s) declared. A size-triage review is running on "
    "'dell64' (review_target='size-triage-2304') — retry once it posts "
    "its verdict. [size-triage-pending]"
)


def test_a_size_triage_pending_refusal_parks_with_attempts_unspent():
    """The acceptance bar: NOT `blocked` — `parked`, same "no attempt
    spent" contract #1844's `refused` branch gives a genuinely permanent
    guard refusal, but recoverable without queue surgery."""
    entries = [entry(2304, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 2304): TRIAGE_PENDING_REFUSAL},
        exit_refused={entry_key(REPO, 2304): True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.occupies is False
    assert reconcile.updates["state"] == STATE_PARKED
    assert "attempts" not in reconcile.updates
    assert plan.blocked == ()
    assert TRIAGE_PENDING_REFUSAL in reconcile.reason


def test_a_parked_triage_pending_entry_stays_parked_while_still_in_flight():
    """`size_triage_pending` defaults every unresolved entry to "still
    waiting" (fail closed) — the same posture `_fetch_gate_a_pending` takes
    for an unreadable verdict."""
    entries = [
        entry(
            2304, position=3, state=STATE_PARKED, attempts=0,
            last_reason=TRIAGE_PENDING_REFUSAL,
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        size_triage_pending={entry_key(REPO, 2304): True},
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_parked_triage_pending_entry_resumes_once_the_verdict_posts():
    """Once the shell confirms the matching `review_target` assignment went
    terminal, the entry resumes to `waiting` — with `attempts` reset to 0
    (#2273's convention for every positive-evidence resume) — so the next
    real `coord assign`/`coord fix`/`coord approve-plan` dispatch runs
    `enforce_preflight_guard` again and consumes whatever verdict actually
    posted (PROCEED falls through to Work; SPLIT supersedes the entry)."""
    entries = [
        entry(
            2304, position=3, state=STATE_PARKED, attempts=2,
            last_reason=TRIAGE_PENDING_REFUSAL,
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        size_triage_pending={entry_key(REPO, 2304): False},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0


def test_a_size_triage_pending_park_resumes_on_verdict_even_with_a_blocked_after_prereq():
    """#4509 regression: reproduces the quadraui#4026 incident's full entry
    shape through `plan_tick` — a size-triage-pending park chained `after=`
    a pre-req that is itself `blocked` (the exact shape the board-doctor's
    generic rules read as `blocked-on-prereq`). `plan_tick`'s own #3971
    branch still resumes it the moment `size_triage_pending` reads cleared:
    `_reconcile_parked_after`'s #4380 self-heal declines for ANY size-
    triage-pending park before that branch is even reached (its own
    `is_size_triage_pending_reason` guard, independent of `after=` at all),
    so a blocked (or any other unsatisfied) pre-req can never stop this
    resume. This is the tick-side half of #4509: the predicate the ordinary
    tick and the board-doctor backstop share already gives the right answer
    for this exact state."""
    dep_key = entry_key(REPO, 4020)
    entries = [
        entry(4020, position=0, state=STATE_BLOCKED, attempts=1),
        entry(
            4026, position=1, after=(dep_key,), state=STATE_PARKED,
            attempts=0, last_reason=TRIAGE_PENDING_REFUSAL,
        ),
    ]
    plan = plan_tick(
        entries, board(), capacity=2,
        size_triage_pending={entry_key(REPO, 4026): False},
    )
    reconcile = next(
        r for r in plan.reconciles if r.key == entry_key(REPO, 4026)
    )
    assert reconcile.outcome == "resumed"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0


# ── #4004: a Work dispatch refused by the live credential/health probe is
# RE-EVALUABLE, not permanent (#1844) ────────────────────────────────────────
#
# quadraui#2361 (2026-11-14): precision's `/health` was intermittently slow
# enough that `coord.dispatch_liveness.check_dispatch_liveness`'s
# `PREDICATE_MACHINE_UNHEALTHY` refused the dispatch, which reaches `coord
# drive`'s subprocess boundary with the SAME `EXIT_DISPATCH_REFUSED` code
# every OTHER `DispatchRefused` carries (#1844) — but `claude -p` on
# precision worked fine minutes later. Before this, it fell into the
# generic `exit_refused` → `blocked` branch and stayed blocked forever
# (and #2362 cascaded `blocked` onto every `after=` dependent), requiring
# `coord drive-queue doctor-act requeue` by hand.

CREDENTIAL_REFUSAL = (
    "drive exited for claude-coordinator#2361 (exit_code=5): dispatch "
    "failed: machine 'precision' failed a live health/credential probe — "
    "not routable (#3371/#3376): re-authenticate (`claude` or `claude "
    "setup-token`) on that host, or approve/assign this to a different "
    "machine. [credential-probe-refusal #4004]"
)


def test_a_credential_probe_refusal_blocks_as_re_evaluable_not_permanent():
    """The acceptance bar: NOT the generic `refused` outcome — a distinct
    `credential_blocked` one, with NONE of `_PERMANENT_BLOCK_MARKERS`' own
    text in the stored reason, so a later tick's `is_permanent_block_
    reason` reads `False` for this row."""
    from coord.drive_queue import is_permanent_block_reason

    entries = [entry(2361, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 2361): CREDENTIAL_REFUSAL},
        exit_refused={entry_key(REPO, 2361): True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "credential_blocked"
    assert reconcile.occupies is False
    assert "attempts" not in reconcile.updates
    blocked = plan.blocked[0]
    assert blocked.updates["state"] == STATE_BLOCKED
    assert CREDENTIAL_REFUSAL in blocked.updates["last_reason"]
    assert not is_permanent_block_reason(blocked.updates["last_reason"])
    assert "(#1844)" not in blocked.updates["last_reason"]


def test_a_credential_probe_refusal_stays_blocked_while_still_unroutable():
    """No live evidence, or still-refused evidence, leaves the row
    untouched — the no-opinion convention every other live recheck in this
    module shares."""
    entries = [
        entry(
            2361, position=3, state=STATE_BLOCKED,
            last_reason=CREDENTIAL_REFUSAL,
        )
    ]
    plan_no_evidence = plan_tick(
        entries, board(), capacity=1, live_credential_routing_clear={},
    )
    assert plan_no_evidence.reconciles == ()
    assert plan_no_evidence.launch is None

    plan_still_refused = plan_tick(
        entries, board(), capacity=1,
        live_credential_routing_clear={entry_key(REPO, 2361): False},
    )
    assert plan_still_refused.reconciles == ()
    assert plan_still_refused.launch is None


def test_a_credential_probe_refusal_resumes_when_a_machine_probes_routable():
    """Scenario (a): the shell's live re-check confirms a capable machine
    now probes routable — the row returns to `waiting` with its attempt
    budget reset, no operator action, falling straight into this tick's
    launch selection."""
    entries = [
        entry(
            2361, position=3, state=STATE_BLOCKED,
            last_reason=CREDENTIAL_REFUSAL,
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        live_credential_routing_clear={entry_key(REPO, 2361): True},
        live_credential_routing_reason={
            entry_key(REPO, 2361): "macmini now probes routable"
        },
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "credential_routing_recovered"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert reconcile.updates["resumes"] == 1
    assert "macmini now probes routable" in reconcile.reason
    assert plan.launch is not None and plan.launch.issue == 2361


def test_a_credential_probe_refusal_inside_its_grace_window_is_not_resumed_yet():
    """#3536-style anti-flap, same as the Test-stage routing sibling: a
    row whose `last_reason` was recorded less than
    `CREDENTIAL_ROUTING_RECHECK_GRACE_SECONDS` ago must not be bounced back
    to `waiting` on this same tick."""
    from coord.drive_queue import CREDENTIAL_ROUTING_RECHECK_GRACE_SECONDS

    entries = [
        entry(
            2361, position=3, state=STATE_BLOCKED,
            last_reason=CREDENTIAL_REFUSAL,
            reason_at=NOW - (CREDENTIAL_ROUTING_RECHECK_GRACE_SECONDS / 2),
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW,
        live_credential_routing_clear={entry_key(REPO, 2361): True},
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_credential_probe_refusal_past_max_resumes_reports_oscillating():
    """#2230's churn bound applies here too, layering the note on top of
    the original cause rather than replacing it wholesale — a wholesale
    replacement would strip `CREDENTIAL_PROBE_REFUSAL_MARKER` and make the
    row fall out of `is_credential_probe_refusal_reason` on the very next
    tick."""
    from coord.drive_queue import MAX_BLOCKED_RESUMES, is_permanent_block_reason
    from coord.dispatch_liveness import is_credential_probe_refusal_reason

    entries = [
        entry(
            2361, position=3, state=STATE_BLOCKED,
            last_reason=CREDENTIAL_REFUSAL, resumes=MAX_BLOCKED_RESUMES,
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1,
        live_credential_routing_clear={entry_key(REPO, 2361): True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "oscillating"
    assert reconcile.updates.get("state") != STATE_WAITING
    assert str(MAX_BLOCKED_RESUMES) in reconcile.reason
    assert plan.launch is None

    noted_reason = reconcile.updates["last_reason"]
    assert is_credential_probe_refusal_reason(noted_reason)
    assert not is_permanent_block_reason(noted_reason)

    entries_again = [
        entry(
            2361, position=3, state=STATE_BLOCKED,
            last_reason=noted_reason, resumes=MAX_BLOCKED_RESUMES,
        )
    ]
    plan_again = plan_tick(
        entries_again, board(), capacity=1,
        live_credential_routing_clear={entry_key(REPO, 2361): True},
    )
    assert plan_again.reconciles == ()
    assert plan_again.launch is None


def test_an_unrelated_1844_refusal_never_gets_the_credential_treatment():
    """`is_credential_probe_refusal_reason` is marker-based — an ordinary
    oracle-readiness/epic-guard refusal (no `CREDENTIAL_PROBE_REFUSAL_
    MARKER`) must still get the generic PERMANENT `refused` treatment,
    unchanged by this issue."""
    entries = [entry(1817, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1817): REFUSAL},
        exit_refused={entry_key(REPO, 1817): True},
    )
    assert plan.reconciles[0].outcome == "refused"


def test_a_mass_credential_routing_recovery_is_also_staggered():
    """#3536 review (round 1 of #4004): one host's credential/health probe
    coming back routable is the SAME many-rows-one-latch clear shape as a
    merge-gate latch (#2230) or an `after=` prereq cascade (#2362) — one
    `coord drive-queue` tick's live re-check can confirm EVERY row blocked
    on that host at once, each then driving its own live `gh` re-checks on
    the very next poll. `credential_routing_recovered` must count against
    the SAME per-repo `max_resumes_per_tick_per_repo` stagger cap, not
    release unthrottled as a fourth, uncapped path."""
    entries = [
        entry(
            2361 + i, position=i, state=STATE_BLOCKED,
            last_reason=CREDENTIAL_REFUSAL, resumes=0,
        )
        for i in range(3)
    ]
    plan = plan_tick(
        entries, board(), capacity=4,
        live_credential_routing_clear={
            entry_key(REPO, 2361 + i): True for i in range(3)
        },
    )
    by_key = {r.key: r for r in plan.reconciles}
    resumed = [k for k, r in by_key.items() if r.outcome == "credential_routing_recovered"]
    staggered = [k for k, r in by_key.items() if r.outcome == "resume_staggered"]
    # Default cap is 2 — the two earliest-positioned rows recover this
    # tick; the third is staggered exactly like a #2230/#2362 mass clear
    # would be.
    assert sorted(resumed) == sorted(
        [entry_key(REPO, 2361), entry_key(REPO, 2362)]
    )
    assert staggered == [entry_key(REPO, 2363)]

    staggered_reconcile = by_key[entry_key(REPO, 2363)]
    assert "state" not in staggered_reconcile.updates  # stays blocked
    assert "resumes" not in staggered_reconcile.updates  # budget not spent
    assert "#3536" in staggered_reconcile.reason


# ── plan_tick: a dead-end exit blocks the entry (#2019) ──────────────────────
#
# The second PERMANENT cause, sharing #1844's branch. Before #2019 this shape
# never reached the queue at all — the drive did not exit, it counted `no
# state change` for 140 minutes while holding the tmux session, the queue slot
# and (since #1972) the whole repo's capacity lane. Now it exits within one
# poll, and the tick's job is to make that visible in `coord drive-queue
# list`/`status` with the SPECIFIC reason, without spending an attempt on a
# relaunch that would reproduce the identical dead end.

DEAD_END_REASON = (
    "drive exited for claude-coordinator#1956 (exit_code=6): DEAD END "
    "[review_terminal_no_verdict] — this row is terminal and unactionable; "
    "exiting instead of polling (#2019).\n   review c9b489b2333e reached "
    "status=done carrying NO verdict.\n   Recover: coord report-result "
    "--assignment c9b489b2333e --status done --verdict "
    "<approve|request-changes> --verdict-source recovered ..."
)


def test_a_dead_end_exit_blocks_immediately_with_attempts_unspent():
    """#2019 acceptance: "the queue entry is left `blocked` with a reason
    naming the specific dead end and the recovery command"."""
    entries = [entry(1956, position=3, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1956): DEAD_END_REASON},
        exit_dead_end={entry_key(REPO, 1956): True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "dead_end"
    assert reconcile.occupies is False
    # No relaunch, no attempt spent — a dead end is not a flaky death.
    assert "attempts" not in reconcile.updates
    assert plan.launch is None
    blocked = plan.blocked[0]
    assert blocked.key == entry_key(REPO, 1956)
    assert "attempts" not in blocked.updates
    assert blocked.updates["state"] == STATE_BLOCKED
    # The specific dead end AND its recovery command reach `last_reason`,
    # which is what `coord drive-queue list`/`status` render. "no state
    # change in 140.558m" is what this replaces.
    last_reason = blocked.updates["last_reason"]
    assert "review_terminal_no_verdict" in last_reason
    assert "coord report-result --assignment c9b489b2333e" in last_reason
    assert "drive session died" not in last_reason


def test_a_dead_end_reason_is_not_reported_as_a_pre_dispatch_refusal():
    """Two permanent causes, one branch — but never one wording. #1844's
    "refused by a pre-dispatch guard" would send an operator hunting for a
    guard that never fired."""
    entries = [entry(1956, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1956): DEAD_END_REASON},
        exit_dead_end={entry_key(REPO, 1956): True},
    )
    reason = plan.blocked[0].reason
    assert "pre-dispatch guard" not in reason
    assert "terminal and unactionable" in reason
    assert "#2019" in reason


def test_a_dead_end_entry_deep_into_its_attempt_budget_still_spends_none():
    """Same short-circuit property #1844 asserts: how many attempts a genuine
    death already burned is irrelevant — a dead end still costs nothing and
    reports as `dead_end`, never `exhausted`."""
    entries = [entry(1956, state=STATE_RUNNING, attempts=DEFAULT_MAX_ATTEMPTS - 1)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1956): DEAD_END_REASON},
        exit_dead_end={entry_key(REPO, 1956): True},
    )
    assert plan.reconciles[0].outcome == "dead_end"
    assert "attempts" not in plan.blocked[0].updates


def test_exit_reason_without_the_dead_end_flag_still_retries_normally():
    """The #1845 regression bar, restated for the new flag: narrating a
    reason must not by itself block anything."""
    entries = [entry(1956, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1956): DEAD_END_REASON},
        exit_dead_end={},
    )
    assert plan.reconciles[0].outcome == "retry"
    assert plan.reconciles[0].updates["attempts"] == 1


def test_refused_still_wins_and_still_reads_as_refused():
    """#1844's path must be untouched by #2019 sharing its branch. The two
    exit codes are mutually exclusive by construction, but if both flags ever
    arrive for one key the pre-dispatch wording is what shows."""
    entries = [entry(1817, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, board(), capacity=1,
        exit_reasons={entry_key(REPO, 1817): REFUSAL},
        exit_refused={entry_key(REPO, 1817): True},
        exit_dead_end={entry_key(REPO, 1817): True},
    )
    assert plan.reconciles[0].outcome == "refused"
    assert "pre-dispatch guard" in plan.blocked[0].reason


# ── plan_tick: the startup grace window (#1794) ──────────────────────────────
#
# 2026-08-03, the first unattended run of the #1756 timer: a tick 40s after a
# launch found no tmux session and no board work (the drive was still coming
# up — measured 19:13:09 launch → 19:15:22 `drive loop started`), fell through
# every branch of `_reconcile_running` to `retry`, spent an attempt, and
# launched a SECOND `coord drive` for the same issue. The two ticks were 40s
# apart because `docs/DRIVE_QUEUE.md` §2's install sequence fires one
# (`enable --now`) and then its own verification step fires another.


def running_since(issue: int, age: float, **kw) -> QueueEntry:
    """A `running` entry launched *age* seconds before :data:`NOW`."""
    return entry(issue, state=STATE_RUNNING, launched_at=NOW - age, **kw)


def test_a_tick_seconds_after_the_launch_leaves_the_entry_running():
    """THE regression for #1794 — the 40s-later tick from the incident."""
    entries = [running_since(1762, 40.0, position=1, attempts=0)]
    plan = plan_tick(entries, board(), capacity=1, now=NOW)

    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "starting"
    assert reconcile.occupies is True
    # The three things the incident got wrong, asserted one by one.
    assert "state" not in reconcile.updates  # stays `running`
    assert "attempts" not in reconcile.updates  # no attempt spent
    assert plan.launch is None  # no duplicate drive
    assert plan.occupied == 1
    assert "40s ago" in reconcile.reason


def test_a_starting_drive_holds_its_slot_against_the_rest_of_the_queue():
    entries = [
        running_since(1762, 5.0, position=0),
        entry(1763, position=1),
    ]
    plan = plan_tick(entries, board(open_=(1763,)), capacity=1, now=NOW)
    assert plan.occupied == 1
    assert plan.launch is None
    # At capacity is the queue working, not a stall — no escalation.
    assert plan.alert is None


def test_a_starting_entry_is_never_relaunched_even_if_something_requeues_it():
    """The launch-side half of the guard.

    A `waiting` row with a fresh `launched_at` means a drive went up moments
    ago whatever the queue state now says. Starting a second one is exactly
    the #1794 failure, so the walk refuses it rather than leaning on `coord
    drive`'s per-issue flock to catch it.
    """
    entries = [entry(1762, position=0, launched_at=NOW - 10.0, deferrals=0)]
    plan = plan_tick(entries, board(), capacity=1, now=NOW)
    assert plan.launch is None
    assert [d.key for d in plan.deferrals] == [entry_key(REPO, 1762)]
    assert "second `coord drive` is refused" in plan.deferrals[0].reason
    assert plan.deferrals[0].updates["deferrals"] == 1


def test_the_window_never_starves_a_later_entry_that_is_genuinely_ready():
    """The cooldown defers ONE entry; it does not close the queue."""
    entries = [
        entry(1762, position=0, launched_at=NOW - 10.0),
        entry(1763, position=1),
    ]
    plan = plan_tick(entries, board(), capacity=2, now=NOW)
    assert plan.launch is not None and plan.launch.issue == 1763


def test_a_live_session_still_wins_over_the_startup_window():
    entries = [running_since(1762, 5.0)]
    plan = plan_tick(entries, board(sessions=(1762,)), capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "alive"


def test_a_merged_issue_still_wins_over_the_startup_window():
    entries = [running_since(1762, 5.0)]
    plan = plan_tick(entries, board(merged=(1762,)), capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "done"
    assert plan.reconciles[0].updates["state"] == STATE_DONE


def test_1660_held_is_unchanged_by_the_startup_window():
    """#1660's `held` keeps its own branch, inside the window and outside it."""
    for age in (5.0, DRIVE_STARTUP_GRACE_SECONDS + 60.0):
        plan = plan_tick(
            [running_since(1762, age)], board(active=(1762,)), capacity=1, now=NOW
        )
        assert plan.reconciles[0].outcome == "held", age
        assert plan.reconciles[0].occupies is True
        assert "state" not in plan.reconciles[0].updates
        assert plan.launch is None


def test_death_detection_still_reaches_blocked_at_max_attempts():
    """The window delays a death by at most one interval; it never hides one."""
    old = DRIVE_STARTUP_GRACE_SECONDS + 1
    first = plan_tick(
        [running_since(1762, old, attempts=0)], board(), capacity=1, now=NOW
    )
    assert first.reconciles[0].outcome == "retry"
    assert first.reconciles[0].updates["attempts"] == 1

    second = plan_tick(
        [running_since(1762, old, attempts=DEFAULT_MAX_ATTEMPTS - 1)],
        board(),
        capacity=1,
        now=NOW,
    )
    assert second.reconciles[0].outcome == "exhausted"
    assert [b.key for b in second.blocked] == [entry_key(REPO, 1762)]
    assert second.blocked[0].updates["state"] == STATE_BLOCKED
    assert second.blocked[0].updates["attempts"] == DEFAULT_MAX_ATTEMPTS


def test_a_row_with_no_launch_stamp_keeps_the_pre_1794_behaviour():
    """A pre-DQ-1 row, or one a human flipped to `running` by hand."""
    plan = plan_tick(
        [entry(1762, state=STATE_RUNNING, launched_at=None)],
        board(),
        capacity=1,
        now=NOW,
    )
    assert plan.reconciles[0].outcome == "retry"


def test_a_backwards_clock_jump_cannot_pin_an_entry_in_the_window():
    """A `launched_at` in the future must not make an entry un-retryable."""
    plan = plan_tick(
        [entry(1762, state=STATE_RUNNING, launched_at=NOW + 10_000.0)],
        board(),
        capacity=1,
        now=NOW,
    )
    assert plan.reconciles[0].outcome == "retry"


def test_omitting_the_clock_disables_the_window_entirely():
    """`now=None` is the pure-logic caller's opt-out, not a silent grace."""
    plan = plan_tick([running_since(1762, 5.0)], board(), capacity=1)
    assert plan.reconciles[0].outcome == "retry"


def test_the_grace_window_is_injectable():
    entries = [running_since(1762, 60.0)]
    assert (
        plan_tick(entries, board(), capacity=1, now=NOW, grace_seconds=30.0)
        .reconciles[0]
        .outcome
        == "retry"
    )
    assert (
        plan_tick(entries, board(), capacity=1, now=NOW, grace_seconds=120.0)
        .reconciles[0]
        .outcome
        == "starting"
    )


def test_the_default_window_clears_the_measured_startup_time():
    """~2 min measured on a loaded dellserver; the default must beat it."""
    assert DRIVE_STARTUP_GRACE_SECONDS >= 300.0


# ── plan_tick: the cross-host guard (#1870) ──────────────────────────────────
#
# 2026-08-06: two live `coord drive` sessions on the same issue at once. One
# was launched by hand on `elitebook` and was 47 minutes (2841s) into a
# healthy run — `work=done`, `test=running`. The other was a duplicate the
# TIMER's own tick launched on `dellserver` after concluding, from ITS local
# (and therefore blind) tmux read, that the elitebook session had "died
# without landing the work". #1794's grace window does not help here: the
# session was three orders of magnitude past any plausible grace and still
# invisible — the miss is not transient, it is structural, because liveness
# is always a local `tmux list-sessions` and the queue is fleet-global.


def test_a_drive_launched_on_another_host_is_unknown_not_dead():
    """THE regression for #1870 — the elitebook/dellserver duplicate launch."""
    entries = [
        running_since(
            1811,
            DRIVE_STARTUP_GRACE_SECONDS + 2841.0,
            position=0,
            attempts=0,
            launch_host="elitebook",
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW, local_host="dellserver"
    )

    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "unknown"
    assert reconcile.occupies is True
    # The three things the incident got wrong, asserted one by one — the same
    # shape as #1794's own regression test above.
    assert "state" not in reconcile.updates  # stays `running`
    assert "attempts" not in reconcile.updates  # no attempt spent
    assert plan.launch is None  # no duplicate drive
    assert plan.occupied == 1
    assert "elitebook" in reconcile.reason
    assert "dellserver" in reconcile.reason


def test_a_cross_host_entry_is_never_relaunched_even_with_free_capacity():
    """AC: no second drive for an entry with a live session on another host."""
    entries = [
        running_since(
            1811,
            DRIVE_STARTUP_GRACE_SECONDS + 100.0,
            position=0,
            launch_host="elitebook",
        ),
        entry(1812, position=1),
    ]
    plan = plan_tick(
        entries,
        board(open_=(1812,)),
        capacity=5,
        now=NOW,
        local_host="dellserver",
        # Same repo on both rows: the #1870 guard is what this test is about,
        # so #1972's per-repo ceiling is raised out of the way (with the
        # default of 1, #1811's cross-host slot would legitimately defer
        # #1812 and the assertion below would be testing the wrong feature).
        max_parallel_per_repo=5,
    )
    # Free capacity and a fully eligible successor — #1812 launches, #1811
    # does not get a second drive.
    assert plan.launch is not None and plan.launch.issue == 1812
    assert plan.occupied == 1


def test_a_same_host_entry_still_reconciles_normally():
    """The guard is scoped to a MISMATCH — this host's own launch is unaffected."""
    entries = [
        running_since(
            1811,
            DRIVE_STARTUP_GRACE_SECONDS + 1.0,
            attempts=0,
            launch_host="dellserver",
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW, local_host="dellserver"
    )
    assert plan.reconciles[0].outcome == "retry"
    assert plan.reconciles[0].updates["attempts"] == 1


def test_the_host_match_is_case_insensitive():
    entries = [
        running_since(
            1811,
            DRIVE_STARTUP_GRACE_SECONDS + 1.0,
            launch_host="DellServer",
        )
    ]
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW, local_host="dellserver"
    )
    assert plan.reconciles[0].outcome == "retry"


def test_an_entry_with_no_recorded_launch_host_keeps_the_pre_1870_behaviour():
    """AC: entries predating the column (or hand-edited) behave exactly as today."""
    entries = [
        running_since(1811, DRIVE_STARTUP_GRACE_SECONDS + 1.0, attempts=0)
    ]
    assert entries[0].launch_host == ""
    plan = plan_tick(
        entries, board(), capacity=1, now=NOW, local_host="dellserver"
    )
    assert plan.reconciles[0].outcome == "retry"


def test_omitting_local_host_disables_the_cross_host_check_entirely():
    """`local_host=None` is the pure-logic caller's opt-out, like `now=None`."""
    entries = [
        running_since(
            1811,
            DRIVE_STARTUP_GRACE_SECONDS + 1.0,
            launch_host="elitebook",
        )
    ]
    plan = plan_tick(entries, board(), capacity=1, now=NOW)
    assert plan.reconciles[0].outcome == "retry"


def test_a_live_session_still_wins_over_a_host_mismatch():
    """A real positive signal always outranks the cross-host guard."""
    entries = [running_since(1811, 5.0, launch_host="elitebook")]
    plan = plan_tick(
        entries,
        board(sessions=(1811,)),
        capacity=1,
        now=NOW,
        local_host="dellserver",
    )
    assert plan.reconciles[0].outcome == "alive"


def test_active_work_still_wins_over_a_host_mismatch():
    """#1660's `held` is a board-global fact; it must not be shadowed by #1870."""
    entries = [running_since(1811, 5.0, launch_host="elitebook")]
    plan = plan_tick(
        entries,
        board(active=(1811,)),
        capacity=1,
        now=NOW,
        local_host="dellserver",
    )
    assert plan.reconciles[0].outcome == "held"


def test_landed_still_wins_over_a_host_mismatch():
    entries = [running_since(1811, 5.0, launch_host="elitebook")]
    plan = plan_tick(
        entries,
        board(merged=(1811,)),
        capacity=1,
        now=NOW,
        local_host="dellserver",
    )
    assert plan.reconciles[0].outcome == "done"


def test_a_cross_host_entry_holds_its_slot_against_the_rest_of_the_queue():
    entries = [
        running_since(1811, 5.0, position=0, launch_host="elitebook"),
        entry(1812, position=1),
    ]
    plan = plan_tick(
        entries, board(open_=(1812,)), capacity=1, now=NOW, local_host="dellserver"
    )
    assert plan.occupied == 1
    assert plan.launch is None
    # At capacity is the queue working, not a stall — no escalation.
    assert plan.alert is None


# ── rendering ────────────────────────────────────────────────────────────────


def test_render_plan_names_the_launch_and_the_defer_reason():
    entries = [
        entry(1650, position=0, after=(entry_key(REPO, 1),)),
        entry(1654, position=1, machine="dellserver"),
    ]
    lines = render_plan(
        plan_tick(entries, board(open_=(1,)), capacity=1), dry_run=True
    )
    text = "\n".join(lines)
    assert "would launch claude-coordinator#1654 on dellserver" in text
    assert "defer claude-coordinator#1650" in text
    assert "0/1 occupied" in text


def test_render_plan_narrates_a_starting_drive_and_the_full_slot():
    """#1794 was diagnosed from a journal, so the journal has to say it."""
    entries = [
        entry(1762, position=0, state=STATE_RUNNING, launched_at=NOW - 41.0),
        entry(1763, position=1),
    ]
    text = "\n".join(
        render_plan(plan_tick(entries, board(open_=(1763,)), capacity=1, now=NOW))
    )
    assert "reconcile claude-coordinator#1762: starting" in text
    assert "startup grace window (#1794)" in text
    assert "no launch — at capacity (1/1 occupied)" in text
    assert "retry" not in text


def test_render_plan_narrates_a_cross_host_entry_as_unknown():
    """#1870 was diagnosed from a journal too; the journal has to say it."""
    entries = [
        entry(
            1811,
            position=0,
            state=STATE_RUNNING,
            launched_at=NOW - (DRIVE_STARTUP_GRACE_SECONDS + 2841.0),
            launch_host="elitebook",
        ),
    ]
    text = "\n".join(
        render_plan(
            plan_tick(entries, board(), capacity=1, now=NOW, local_host="dellserver")
        )
    )
    assert "reconcile claude-coordinator#1811: unknown" in text
    assert "elitebook" in text
    assert "not this host" in text
    assert "no launch — at capacity (1/1 occupied)" in text
    assert "retry" not in text


# ── plan_tick: deploy gates (#1757, scoped by #2186) ─────────────────────────
#
# `merged != live`. These pin the decision half of the gate: what fires it,
# what does NOT fire it, and — since #2186 — HOW FAR a fired gate reaches.
# The default scope (`entry`, unset in `held()` below) holds only entries
# that name the gated key in their own `after=`; `HOLD_SCOPE_FLEET` is the
# pre-#2186 whole-queue stop, kept for an explicit `--scope=fleet`.


def held(issue: int, **kw) -> QueueEntry:
    """A `--hold-after` entry whose gate has already fired (default scope)."""
    base = {
        "state": STATE_DONE,
        "hold_after": True,
        "hold_reason": "restart coord-serve",
        "hold_state": HOLD_FIRED,
    }
    base.update(kw)
    return entry(issue, **base)


def test_a_gate_fires_the_tick_its_entry_reaches_done():
    plan = plan_tick(
        [
            entry(
                1,
                state=STATE_RUNNING,
                hold_after=True,
                hold_reason="deploy",
                hold_state=HOLD_ARMED,
            ),
            entry(2, after=(entry_key(REPO, 1),)),
        ],
        board(merged=(1,), open_=(2,)),
        capacity=1,
    )
    assert plan.launch is None
    assert plan.held is not None
    assert plan.held.outcome == "fired"
    assert plan.held.scope == HOLD_SCOPE_ENTRY
    assert dict(plan.writes())[entry_key(REPO, 1)]["hold_state"] == HOLD_FIRED


def test_2186_a_fired_entry_scoped_gate_does_not_block_an_unrelated_successor():
    """THE #2186 fix, in one assertion: entry-scoped is the default.

    Black-box acceptance scenario from the issue: a fired gate on entry A
    (position 0) and a fully eligible, UNRELATED entry B (position 1) — B
    launches in the same tick, even though A's gate is still closed.
    """
    plan = plan_tick(
        [held(1), entry(2)],
        board(open_=(2,)),
        capacity=4,
    )
    assert plan.free_slots == 4
    assert plan.launch is not None and plan.launch.issue == 2
    # The gate is still on record as closed — it just never stopped the tick.
    assert plan.held is not None
    assert plan.held.outcome == "held"
    assert not plan.held.stops_fleet


def test_a_fired_entry_scoped_gate_still_holds_its_own_dependent():
    """The other half of #2186: scoping the hold must not mean removing it."""
    plan = plan_tick(
        [held(1), entry(2, after=(entry_key(REPO, 1),))],
        board(),
        capacity=4,
    )
    assert plan.launch is None
    assert [d.key for d in plan.deferrals] == [entry_key(REPO, 2)]
    reason = plan.deferrals[0].reason
    assert "deploy gate" in reason
    assert "restart coord-serve" in reason
    # #2186 acceptance: the reason is written to the row every tick (via the
    # ordinary deferral path), not frozen the way a queue-wide short-circuit
    # would leave it — this is what keeps `coord drive-queue list` honest.
    assert dict(plan.writes())[entry_key(REPO, 2)]["last_reason"] == reason


def test_a_fired_fleet_scoped_gate_still_blocks_a_fully_eligible_successor():
    """The pre-#2186 behaviour, preserved for an explicit `--scope=fleet`."""
    plan = plan_tick(
        [held(1, hold_scope=HOLD_SCOPE_FLEET), entry(2)],
        board(open_=(2,)),
        capacity=4,
    )
    assert plan.free_slots == 4
    assert plan.launch is None
    assert plan.deferrals == ()
    assert "restart coord-serve" in plan.alert.reason
    assert plan.alert.command == "coord drive-queue resume"
    assert plan.held.stops_fleet


def test_an_armed_gate_on_an_unlanded_entry_holds_nothing():
    plan = plan_tick(
        [entry(1, hold_after=True, hold_state=HOLD_ARMED), entry(2)],
        board(open_=(1, 2)),
        capacity=1,
    )
    assert plan.held is None
    assert plan.launch is not None and plan.launch.issue == 1


def test_a_released_gate_holds_nothing():
    plan = plan_tick(
        [held(1, hold_state=HOLD_RELEASED), entry(2)],
        board(open_=(2,)),
        capacity=1,
    )
    assert plan.held is None
    assert plan.launch is not None and plan.launch.issue == 2


def test_a_hold_after_entry_that_dies_out_of_attempts_blocks_and_never_fires():
    """`blocked` already stops the queue — a second alert would just be noise."""
    plan = plan_tick(
        [
            entry(
                1,
                state=STATE_RUNNING,
                attempts=DEFAULT_MAX_ATTEMPTS - 1,
                hold_after=True,
                hold_state=HOLD_ARMED,
            )
        ],
        board(),
        capacity=1,
    )
    assert plan.held is None
    assert plan.holds == ()
    assert [b.key for b in plan.blocked] == [entry_key(REPO, 1)]
    assert "HELD" not in (plan.alert.reason if plan.alert else "")


def test_a_failing_probe_stays_held_and_increments_a_typed_attempt_count():
    key = entry_key(REPO, 1)
    plan = plan_tick(
        [
            held(1, resume_when="curl -sf x", hold_probes=2),
            entry(2, after=(key,)),
        ],
        board(open_=(2,)),
        capacity=1,
        probes={key: ProbeResult(key, False, "exit 7")},
    )
    assert plan.launch is None
    assert plan.held.probes == 3
    assert dict(plan.writes())[key]["hold_probes"] == 3
    # #2186: the dependent's own deferral carries the probe detail now — the
    # fleet-wide `QUEUE HELD` alert this used to come from only fires for an
    # explicit `--scope=fleet` gate.
    alert_text = " ".join(plan.alert.details) if plan.alert else ""
    assert "attempt 3 failed" in alert_text
    assert dict(plan.writes())[entry_key(REPO, 2)]["last_reason"] == (
        plan.deferrals[0].reason
    )


def test_a_passing_probe_releases_and_launches_in_the_same_tick():
    key = entry_key(REPO, 1)
    plan = plan_tick(
        [held(1, resume_when="curl -sf x", hold_probes=4), entry(2)],
        board(open_=(2,)),
        capacity=1,
        probes={key: ProbeResult(key, True, "exit 0")},
    )
    assert plan.held is None
    assert plan.launch is not None and plan.launch.issue == 2
    writes = dict(plan.writes())
    assert writes[key]["hold_state"] == HOLD_RELEASED
    assert writes[key]["hold_probes"] == 0
    assert plan.alert is None


def test_a_fleet_scoped_gate_with_no_probe_result_stays_held_and_writes_nothing():
    """Manual-resume-only, and a probe the shell could not run. Fail closed."""
    plan = plan_tick(
        [held(1, hold_scope=HOLD_SCOPE_FLEET), entry(2)],
        board(open_=(2,)),
        capacity=1,
    )
    assert plan.launch is None
    assert plan.writes() == []
    assert "release manually" in " ".join(plan.alert.details)


def test_an_entry_scoped_gate_with_no_probe_result_defers_its_dependent_live():
    """Same fail-closed rule, but scoped: only the dependent is affected, and
    its reason is written fresh every tick rather than frozen."""
    plan = plan_tick(
        [held(1), entry(2, after=(entry_key(REPO, 1),))],
        board(),
        capacity=4,
    )
    assert plan.launch is None
    assert len(plan.deferrals) == 1
    d = plan.deferrals[0]
    assert d.key == entry_key(REPO, 2)
    assert "restart coord-serve" in d.reason
    assert dict(plan.writes())[entry_key(REPO, 2)]["last_reason"] == d.reason


def test_only_an_already_fired_gate_is_offered_for_probing():
    from coord.drive_queue import pending_probe_targets

    entries = [
        entry(1, hold_after=True, hold_state=HOLD_ARMED, resume_when="a"),
        held(2, resume_when="b"),
        held(3),  # fired, but no probe declared
        held(4, hold_state=HOLD_RELEASED, resume_when="d"),
    ]
    assert [e.issue for e in pending_probe_targets(entries)] == [2]


# ── apply-verdict gate (#3236) ────────────────────────────────────────────────
#
# "merged is not applied", the deploy gate's terraform-flavored extension:
# a fired gate now carries an OBSERVED apply_verdict, distinct from
# hold_state; and a `plan_destructive` entry must NEVER auto-resume via
# `resume_when`, no matter what a probe reports — checked both at the
# probe-offering boundary (`pending_probe_targets`) and again at resolution
# (`_resolve_holds`/`plan_tick`), so neither enforcement point alone is load
# bearing.


def test_a_destructive_fired_gate_is_never_offered_for_probing():
    from coord.drive_queue import pending_probe_targets

    entries = [held(1, resume_when="curl -sf x", plan_destructive=True)]
    assert pending_probe_targets(entries) == []


def test_a_destructive_fired_gate_ignores_a_passing_probe_and_stays_held():
    """THE #3236 hard rule, pinned at the point that matters most: even a
    `ProbeResult(ok=True)` handed straight to `plan_tick` — the shape
    `pending_probe_targets` excluding the entry cannot itself prevent, if
    some other caller built the mapping by hand — must not release a
    destructive gate. Contrast with `test_a_passing_probe_releases_and_
    launches_in_the_same_tick` above, the identical setup minus
    `plan_destructive`, which DOES release."""
    key = entry_key(REPO, 1)
    plan = plan_tick(
        [
            held(1, resume_when="curl -sf x", plan_destructive=True),
            entry(2, after=(key,)),
        ],
        board(),
        capacity=4,
        probes={key: ProbeResult(key, True, "exit 0")},
    )
    assert plan.launch is None
    assert plan.held is not None
    assert plan.held.outcome == "held"
    assert "destroy/replace" in plan.held.reason
    assert "apply-verdict" in plan.held.reason
    writes = dict(plan.writes())
    # No hold_state write at all — a destructive gate's probe result never
    # touches the row, matching the fail-closed "no probe declared" shape.
    assert key not in writes or writes[key].get("hold_state") != HOLD_RELEASED


def test_a_non_destructive_fired_gate_still_releases_on_a_passing_probe():
    """Same setup, `plan_destructive=False` (the default) — #3236 must not
    have widened the hard rule to entries that never opted into it."""
    key = entry_key(REPO, 1)
    plan = plan_tick(
        [held(1, resume_when="curl -sf x"), entry(2)],
        board(open_=(2,)),
        capacity=1,
        probes={key: ProbeResult(key, True, "exit 0")},
    )
    assert plan.held is None
    assert plan.launch is not None and plan.launch.issue == 2
    assert dict(plan.writes())[key]["hold_state"] == HOLD_RELEASED


def test_plan_is_destructive_detects_a_bare_delete():
    from coord.drive_queue import plan_is_destructive

    plan = {
        "resource_changes": [
            {"change": {"actions": ["update"]}},
            {"change": {"actions": ["delete"]}},
        ]
    }
    assert plan_is_destructive(plan) is True


def test_plan_is_destructive_detects_both_replace_orderings():
    from coord.drive_queue import plan_is_destructive

    assert plan_is_destructive(
        {"resource_changes": [{"change": {"actions": ["delete", "create"]}}]}
    ) is True
    assert plan_is_destructive(
        {"resource_changes": [{"change": {"actions": ["create", "delete"]}}]}
    ) is True


def test_plan_is_destructive_false_for_purely_additive_changes():
    from coord.drive_queue import plan_is_destructive

    plan = {
        "resource_changes": [
            {"change": {"actions": ["no-op"]}},
            {"change": {"actions": ["create"]}},
            {"change": {"actions": ["update"]}},
        ]
    }
    assert plan_is_destructive(plan) is False


def test_plan_is_destructive_fails_closed_on_unparseable_shapes():
    """#3236: "cannot confirm this is safe" reads as destructive, never as
    additive — the same fail-closed posture `ProbeResult`'s own docstring
    already requires of the ordinary resume-when probe."""
    from coord.drive_queue import plan_is_destructive

    assert plan_is_destructive({}) is True
    assert plan_is_destructive({"resource_changes": "not-a-list"}) is True
    assert plan_is_destructive({"resource_changes": [{"change": "nope"}]}) is True
    assert plan_is_destructive(
        {"resource_changes": [{"change": {"actions": "nope"}}]}
    ) is True


def test_validate_apply_gate_refuses_resume_when_with_a_destructive_plan():
    from coord.drive_queue import QueueError, validate_apply_gate

    with pytest.raises(QueueError, match="resume-when"):
        validate_apply_gate("curl -sf x", True)


def test_validate_apply_gate_allows_resume_when_without_a_destructive_plan():
    from coord.drive_queue import validate_apply_gate

    validate_apply_gate("curl -sf x", False)  # must not raise
    validate_apply_gate("", True)  # no resume_when at all — nothing to refuse


def test_apply_gate_status_no_gate_declared():
    from coord.drive_queue import apply_gate_status

    assert apply_gate_status(entry(1)) == ("", "")


def test_apply_gate_status_armed_but_not_fired():
    from coord.drive_queue import apply_gate_status

    state, detail = apply_gate_status(
        entry(1, hold_after=True, hold_state=HOLD_ARMED)
    )
    assert state == "pending"
    assert "not yet merged" in detail


def test_apply_gate_status_merged_not_applied():
    from coord.drive_queue import apply_gate_status

    state, detail = apply_gate_status(held(1))
    assert state == "merged_not_applied"
    assert "not yet applied" in detail


def test_apply_gate_status_released_without_a_verdict_still_reads_unapplied():
    """The #2096 fix in one assertion: a bare `coord drive-queue resume`
    must never be read as "applied" — that is the exact unconfirmed-success
    shape #3236 exists to close."""
    from coord.drive_queue import apply_gate_status

    state, detail = apply_gate_status(held(1, hold_state=HOLD_RELEASED))
    assert state == "merged_not_applied"
    assert "without a recorded apply verdict" in detail


def test_apply_gate_status_applied():
    from coord.drive_queue import APPLY_APPLIED, apply_gate_status

    state, detail = apply_gate_status(
        held(1, apply_verdict=APPLY_APPLIED, apply_verdict_reason="ran clean")
    )
    assert state == "applied"
    assert "ran clean" in detail


def test_apply_gate_status_apply_failed():
    from coord.drive_queue import APPLY_FAILED, apply_gate_status

    state, detail = apply_gate_status(
        held(1, apply_verdict=APPLY_FAILED, apply_verdict_reason="state lock timeout")
    )
    assert state == "apply_failed"
    assert "state lock timeout" in detail


def test_render_plan_says_why_a_fleet_scoped_hold_stopped_everything():
    plan = plan_tick(
        [held(1, hold_scope=HOLD_SCOPE_FLEET), entry(2)],
        board(open_=(2,)),
        capacity=1,
    )
    text = "\n".join(render_plan(plan))
    assert "hold claude-coordinator#1: held" in text
    assert "[scope=fleet]" in text
    assert "no launch — HELD" in text
    assert "fleet-wide" in text
    assert "coord drive-queue resume" in text


def test_render_plan_narrates_an_entry_scoped_hold_as_a_defer_not_a_queue_stop():
    plan = plan_tick(
        [held(1), entry(2, after=(entry_key(REPO, 1),))],
        board(),
        capacity=1,
    )
    text = "\n".join(render_plan(plan))
    assert "hold claude-coordinator#1: held" in text
    assert "[scope=fleet]" not in text
    assert "no launch — HELD" not in text
    assert (
        f"defer {entry_key(REPO, 2)}: waiting on {entry_key(REPO, 1)}'s deploy gate"
        in text
    )


# ══════════════════════════════════════════════════════════════════════════
# #2314: the tick refuses to launch when THIS host's own `coord` is a
# drifted editable checkout — escalating `coord.cli`'s advisory-only
# `_warn_if_editable_checkout_moved` warning into an actual refusal. Mirrors
# the #2101 cordon tests in tests/test_release_cordon_2101.py: same shape
# (host-scoped, reconciliation still runs, launch is refused before
# capacity), different trigger.
# ══════════════════════════════════════════════════════════════════════════


def test_the_tick_refuses_to_launch_when_this_hosts_coord_has_drifted():
    plan = plan_tick(
        [entry(1)],
        board(open_=(1,)),
        capacity=1,
        editable_drift=("/home/dev/src/code-coordinator", "'issue-9999-scratch'"),
    )

    assert plan.launch is None
    assert plan.drift_reason == (
        "drifted onto 'issue-9999-scratch' (/home/dev/src/code-coordinator)"
    )
    # Same "say why" contract the #2101 cordon alert carries.
    assert plan.alert is not None
    assert "issue-9999-scratch" in plan.alert.reason
    assert plan.alert.command == "git -C /home/dev/src/code-coordinator checkout main"
    assert any("issue-9999-scratch" in line for line in render_plan(plan))


def test_a_clean_checkout_launches_normally():
    """`editable_drift=None` (the default, and what a release install or a
    checkout still cleanly on `main` produces) must not change behaviour at
    all — this is the overwhelming common case."""
    plan = plan_tick(
        [entry(1)],
        board(open_=(1,)),
        capacity=1,
        editable_drift=None,
    )

    assert plan.launch is not None
    assert plan.drift_reason == ""


def test_a_drifted_tick_still_reconciles_so_the_drift_can_actually_be_fixed():
    """Same #2110 reasoning the cordon gate already relies on: a refusal
    that also froze the queue's view of reality would leave a finished
    drive's `running` row pinning propagation forever. A drifted tick is
    exactly `--reconcile-only`, not a frozen one."""
    b = board(closed=(1,))
    plan = plan_tick(
        [entry(1, state=STATE_RUNNING, launch_host="dellserver")],
        b,
        capacity=1,
        local_host="dellserver",
        editable_drift=("/home/dev/src/code-coordinator", "'stale-branch'"),
    )

    assert plan.launch is None
    assert [r.outcome for r in plan.reconciles] == ["done"]
    assert plan.writes(), "the drained row must still be written back"


def test_drift_is_checked_even_when_no_cordon_is_present():
    """The drift gate must not accidentally be wired as cordon-only —
    exercising it with `cordons=None`/no `local_host` (the shape a
    single-machine dev fleet actually passes) still refuses to launch."""
    plan = plan_tick(
        [entry(1)],
        board(open_=(1,)),
        capacity=1,
        cordons=None,
        editable_drift=("/home/dev/src/code-coordinator", "(detached HEAD)"),
    )
    assert plan.launch is None
    assert "detached HEAD" in plan.drift_reason


# ── #2339: `add`-time preflight for a terminal zero-commit ADVISORY ──────────


_EMPTY_BRANCH_REASON = (
    "drive exited for claude-coordinator#3 (exit_code=1): work adv-1 exited "
    "ADVISORY with no commits on its branch 1 time(s) in a row (budget 1, "
    "#2416) — nothing was pushed, so there is nothing to test, review, or "
    "merge."
)


def test_preflight_is_silent_for_an_unqueued_issue_with_no_advisory_row():
    assert add_preflight_notice(REPO, 3, None) == ""
    assert (
        add_preflight_notice(REPO, 3, entry(3), work_aid="a1", work_status="running")
        == ""
    )


def test_preflight_names_coord_retry_with_the_real_assignment_id():
    notice = add_preflight_notice(
        REPO, 3, None, work_aid="adv-1", work_status="advisory", work_machine="precision"
    )
    assert "coord retry adv-1" in notice
    assert "TERMINAL" in notice
    assert "#1606" in notice
    # The escape hatch for the OTHER advisory shape is named too, so an
    # operator whose branch does carry commits is not sent down a path
    # `coord retry` will refuse.
    assert "--accept-advisory" in notice
    assert "coord log adv-1 --machine precision" in notice


def test_preflight_reports_a_stuck_entry_that_this_add_did_not_requeue():
    notice = add_preflight_notice(
        REPO, 3, entry(3, state=STATE_BLOCKED, attempts=2), work_aid="", work_status=""
    )
    assert "did NOT requeue it" in notice
    assert "2 attempt(s) spent" in notice
    assert f"coord drive-queue remove {REPO} 3" in notice
    # No board row was resolvable, so nothing claims to know the cause.
    assert "coord retry" not in notice


def test_preflight_reports_both_halves_cause_before_mechanical_reset():
    notice = add_preflight_notice(
        REPO,
        3,
        entry(3, state=STATE_BLOCKED, attempts=2, last_reason=_EMPTY_BRANCH_REASON),
        work_aid="adv-1",
        work_status="advisory",
    )
    lines = notice.splitlines()
    assert "coord retry adv-1" in notice
    assert "did NOT requeue it" in notice
    # Cause first, mechanical reset second — an operator who runs the
    # remove+add without clearing the row just burns the attempts again.
    retry_at = next(i for i, line in enumerate(lines) if "coord retry adv-1" in line)
    requeue_at = next(i for i, line in enumerate(lines) if "did NOT requeue it" in line)
    assert retry_at < requeue_at


def test_preflight_falls_back_to_the_queues_own_recorded_death():
    """The board leg failed (or the row was already cleared), but the entry's
    own `last_reason` is the zero-commit shape `coord drive` writes."""
    notice = add_preflight_notice(
        REPO, 3, entry(3, last_reason=_EMPTY_BRANCH_REASON)
    )
    assert "zero-commit" in notice
    assert "coord retry <assignment_id>" in notice
    # No id was resolvable, so none is invented.
    assert "coord retry adv-1" not in notice


def test_a_running_entrys_ordinary_death_gets_no_zero_commit_note():
    assert is_empty_branch_death_reason("drive exited: CI red on issue-3") is False
    assert add_preflight_notice(REPO, 3, entry(3, last_reason="CI red")) == ""


def test_is_empty_branch_death_reason_matches_the_drive_advisory_text():
    assert is_empty_branch_death_reason(_EMPTY_BRANCH_REASON) is True
    assert is_empty_branch_death_reason(None) is False


# ── #2944: the guaranteed-false wait — `state ∈ {blocked, parked}`, ─────────
# `attempts == 0`, past the grace window. See claude-coordinator#2900/#2907:
# both sat this way for 10h/22.7h with `coord drive-queue status` reading
# `alert: (none)` the entire time, because nothing was ever launched for
# them, so no sweep — #2230's merge-gate probe included — could ever have
# anything positive to report.


def test_detect_unreachable_waits_flags_a_never_dispatched_blocked_entry():
    stuck = entry(
        2900,
        state=STATE_BLOCKED,
        attempts=0,
        deferrals=207,
        last_reason="exhausted 2/2 attempts",
    )
    waits = detect_unreachable_waits([stuck])
    assert [w.key for w in waits] == [entry_key(REPO, 2900)]
    assert waits[0].deferrals == 207
    assert waits[0].state == STATE_BLOCKED


def test_detect_unreachable_waits_flags_a_never_dispatched_parked_entry():
    # `parked` realistically implies `attempts > 0` (a park is only ever set
    # after a real merge attempt), but the predicate is defined over the
    # state alone — see the module docstring on why this checks the SHAPE,
    # not the mechanism that is known to produce it today.
    stuck = entry(2907, state=STATE_PARKED, attempts=0, deferrals=186)
    waits = detect_unreachable_waits([stuck])
    assert [w.key for w in waits] == [entry_key(REPO, 2907)]


@pytest.mark.parametrize(
    "last_reason",
    ["CI running: build, lint", "CI stuck: build — auto-rerun 1/1 triggered"],
)
def test_detect_unreachable_waits_excludes_a_live_ci_pending_park(last_reason):
    """#4072: a row parked on `CI running:`/`CI stuck:` has, by
    construction, a real branch/PR/merge-queue row behind it
    (`coord.drive_queue._reconcile_running`'s #1891/#4070 park never fires
    without one) — so it fails `is_unreachable_wait_shape`'s own invariant
    even though `attempts == 0` still reads True (the park never spends an
    attempt). Must not surface on `coord drive-queue status`'s alert, `coord
    doctor`'s WARN or the notifier's `HaltedDrive`, all of which key off
    `detect_unreachable_waits`/`describe_unreachable_wait` with no
    pre-filter of their own."""
    stuck = entry(
        2908, state=STATE_PARKED, attempts=0, deferrals=186,
        last_reason=last_reason,
    )
    assert detect_unreachable_waits([stuck]) == []


def test_detect_unreachable_waits_does_not_trip_below_the_grace_threshold():
    """A genuinely transient block — freshly blocked, few deferrals — must
    not trip: that would false-positive on the very first tick a `waiting`
    entry lands in `blocked` at all."""
    fresh = entry(1, state=STATE_BLOCKED, attempts=0, deferrals=0)
    at_threshold = entry(
        2, state=STATE_BLOCKED, attempts=0, deferrals=UNREACHABLE_WAIT_MIN_DEFERRALS
    )
    assert detect_unreachable_waits([fresh, at_threshold]) == []
    just_past = entry(
        3,
        state=STATE_BLOCKED,
        attempts=0,
        deferrals=UNREACHABLE_WAIT_MIN_DEFERRALS + 1,
    )
    assert [w.key for w in detect_unreachable_waits([just_past])] == [
        entry_key(REPO, 3)
    ]


def test_detect_unreachable_waits_does_not_trip_for_a_real_attempt():
    """`attempts > 0` means the entry WAS dispatched at least once — it has
    (or had) a real branch/PR/merge-queue row, so a long `blocked` wait is a
    legitimate wait on a real gate, not an unreachable one."""
    real_attempt = entry(4, state=STATE_BLOCKED, attempts=1, deferrals=500)
    assert detect_unreachable_waits([real_attempt]) == []


def test_detect_unreachable_waits_ignores_waiting_and_running_states():
    waiting = entry(5, state=STATE_WAITING, attempts=0, deferrals=500)
    running = entry(6, state=STATE_RUNNING, attempts=0, deferrals=500)
    assert detect_unreachable_waits([waiting, running]) == []


def test_unreachable_wait_alert_names_the_entry_deferrals_and_remedy():
    waits = detect_unreachable_waits(
        [entry(2900, state=STATE_BLOCKED, attempts=0, deferrals=207)]
    )
    alert = unreachable_wait_alert(waits)
    assert f"{REPO}#2900" in alert.reason
    assert "207 deferrals" in alert.reason
    assert "coord drive-queue remove" in alert.command
    assert "coord drive-queue add" in alert.command


# ── #2978: root-only, and the #2273-exhausted root is no longer excluded ────
#
# #2944's alert got today's ms-5 incident exactly backwards: it named eight
# dependents that needed nothing (each blocked on an unsatisfiable `after=`
# pre-req — #2756's to self-heal) and omitted the one entry — the root,
# `attempts > 0` — that actually needed an operator. These tests pin both
# halves of the fix plus the exact incident shape as a regression.

_DISPATCH_FAILURE_REASON = (
    "drive session died without landing the work (2/2 attempts) — giving up "
    "— no assignment was ever created for this run (#2273): likely an "
    "infrastructure/dispatch-layer failure, not a code defect"
)


def test_detect_unreachable_waits_excludes_an_unsatisfiable_after_block():
    """#2756 owns this shape (`_reconcile_blocked_after` self-heals it the
    moment the named pre-req clears) — it must never also be a #2944
    target, no matter how many deferrals it has accumulated."""
    dep_key = entry_key(REPO, 161)
    dependent = entry(
        162,
        state=STATE_BLOCKED,
        attempts=0,
        deferrals=40,
        after=(dep_key,),
        last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
    )
    assert detect_unreachable_waits([dependent]) == []


def test_detect_unreachable_waits_flags_an_exhausted_dispatch_layer_root():
    """#2978: an entry that exhausted its attempts without #2273's dispatch
    layer ever producing a board-visible assignment IS the #2944 shape —
    `attempts > 0` alone must no longer exclude it."""
    root = entry(
        161,
        state=STATE_BLOCKED,
        attempts=2,
        deferrals=1,
        last_reason=_DISPATCH_FAILURE_REASON,
    )
    waits = detect_unreachable_waits([root])
    assert [w.key for w in waits] == [entry_key(REPO, 161)]


def test_detect_unreachable_waits_still_ignores_a_real_dispatched_attempt():
    """An ordinary `blocked` entry with `attempts > 0` and a last_reason that
    does NOT carry #2273's dispatch-failure marker is still excluded — it
    was dispatched, has (or had) a real branch/PR, and is a legitimate wait,
    not an unreachable one."""
    real_attempt = entry(
        4, state=STATE_BLOCKED, attempts=1, deferrals=500, last_reason="CI red"
    )
    assert detect_unreachable_waits([real_attempt]) == []


def test_detect_unreachable_waits_reproduces_the_ms5_incident_shape():
    """The exact claude-coordinator#2978 incident: one root `blocked
    attempts=2` with a #2273 dispatch-layer death, and eight dependents
    chained behind it via `after=`, each blocked with the frozen
    unsatisfiable-pre-req caption. The alert must name the root only — none
    of the eight dependents, and the root's `dependents` count must be 8 so
    the rendered alert can tell the operator they self-heal."""
    root_key = entry_key(REPO, 161)
    root = entry(
        161,
        state=STATE_BLOCKED,
        attempts=2,
        deferrals=1,
        last_reason=_DISPATCH_FAILURE_REASON,
    )
    dependents = [
        entry(
            issue,
            state=STATE_BLOCKED,
            attempts=0,
            deferrals=40,
            after=(root_key,),
            last_reason=f"pre-req {root_key} is queued but blocked — it will never satisfy",
        )
        for issue in range(162, 170)
    ]
    assert len(dependents) == 8

    waits = detect_unreachable_waits([root, *dependents])
    assert [w.key for w in waits] == [root_key]
    assert waits[0].dependents == 8

    alert = unreachable_wait_alert(waits)
    assert root_key in alert.reason
    for dep in dependents:
        assert dep.key not in alert.reason
    assert "8 dependent entries" in alert.reason
    assert "self-heal" in alert.reason


# ── #3983: the quadraui#2341 incident — a `parked` needs-decomposition root
# with `attempts=0` and a chain of `waiting` (never-`blocked`) dependents.
# Unlike #2978's shape above, the dependents here never reach `blocked` —
# `_resolve_prereqs` gives a `parked` pre-req an ordinary unsatisfied
# deferral, not the unsatisfiable-and-escalate verdict a `blocked`/`failed`
# one gets — so they carry none of the "it will never satisfy" caption and
# would not exercise the `_is_unsatisfiable_prereq_reason` exclusion at all.
# This pins that the root itself still qualifies on its own last_reason,
# with the dependent count read off `after=` regardless of the dependents'
# own (irrelevant) state.


def test_detect_unreachable_waits_reproduces_the_3983_incident_shape():
    root_key = entry_key(REPO, 2341)
    root = entry(
        2341,
        state=STATE_PARKED,
        attempts=0,
        deferrals=380,
        last_reason=(
            f"pre-dispatch refusal (needs_decomposition, 13h old) — the "
            f"worker concluded the issue itself needs epic decomposition. "
            f"{NEEDS_DECOMPOSITION_MARKER} — parking without spending an "
            "attempt (#3931); needs the coordinator, not a relaunch."
        ),
    )
    dependents = [
        entry(issue, state=STATE_WAITING, attempts=0, deferrals=40, after=(root_key,))
        for issue in range(3000, 3013)
    ]

    waits = detect_unreachable_waits([root, *dependents])
    assert [w.key for w in waits] == [root_key]
    assert waits[0].dependents == 13
    # #3983 review: the root's cause is classified (#3979's shape), not
    # just its raw state/deferral count — and that classification is what
    # a cause-specific remedy switches on, not a blanket requeue.
    assert waits[0].cause == UNREACHABLE_WAIT_CAUSE_NEEDS_DECOMPOSITION
    assert "coord drive-queue remove" not in unreachable_wait_remedy_command(waits[0])

    alert = unreachable_wait_alert(waits)
    assert root_key in alert.reason
    for dep in dependents:
        assert dep.key not in alert.reason
    assert "13 dependent entries" in alert.reason
    assert "needs-decomposition" in alert.reason


def test_detect_unreachable_waits_does_not_claim_a_chain_with_no_dependents():
    root = entry(
        2341,
        state=STATE_PARKED,
        attempts=0,
        deferrals=380,
        last_reason=f"needs_decomposition park. {NEEDS_DECOMPOSITION_MARKER}",
    )
    waits = detect_unreachable_waits([root])
    assert len(waits) == 1
    assert waits[0].dependents == 0

    alert = unreachable_wait_alert(waits)
    assert entry_key(REPO, 2341) in alert.reason
    assert "self-heal" not in alert.reason
    assert "dependent entr" not in alert.reason


# ── #3983 review: cause classification + a cause-specific remedy, never ────
# the blanket `remove`+`add` for the three terminal-park shapes. The
# generic (never-dispatched / exhausted-dispatch-layer) shapes keep the
# original remedy — only a row whose OWN `last_reason` already asserts no
# relaunch can resolve it gets routed to the read-only fallback.


@pytest.mark.parametrize(
    "last_reason",
    ["CI running: build, lint", "CI stuck: build — auto-rerun 1/1 triggered"],
)
def test_is_unreachable_wait_shape_excludes_a_live_ci_pending_park(last_reason):
    """#4072: direct unit coverage of the predicate the review asked for —
    `attempts == 0` alone would otherwise still read True for this row (the
    CI-pending park never spends an attempt), so the explicit
    `is_ci_pending_reason` exclusion is load-bearing, not redundant with
    the attempts check above it."""
    stuck = entry(2909, state=STATE_PARKED, attempts=0, last_reason=last_reason)
    assert is_unreachable_wait_shape(stuck) is False


def test_classify_unreachable_wait_cause_recognises_all_three_terminal_parks():
    needs_decomp = entry(
        1, state=STATE_PARKED, attempts=0,
        last_reason=f"park. {NEEDS_DECOMPOSITION_MARKER}",
    )
    premise = entry(
        2, state=STATE_PARKED, attempts=0,
        last_reason=f"park. {PREMISE_REFUSAL_MARKER}",
    )
    upstream_gap = entry(
        3, state=STATE_PARKED, attempts=0,
        last_reason=f"park. {UPSTREAM_GAP_PARK_MARKER}",
    )
    never_dispatched = entry(4, state=STATE_BLOCKED, attempts=0, last_reason="")
    dispatch_failure = entry(
        5, state=STATE_BLOCKED, attempts=2,
        last_reason=_DISPATCH_FAILURE_REASON,
    )
    assert classify_unreachable_wait_cause(needs_decomp) == UNREACHABLE_WAIT_CAUSE_NEEDS_DECOMPOSITION
    assert classify_unreachable_wait_cause(premise) == UNREACHABLE_WAIT_CAUSE_PREMISE_REFUSAL
    assert classify_unreachable_wait_cause(upstream_gap) == UNREACHABLE_WAIT_CAUSE_UPSTREAM_GAP_PARK
    assert classify_unreachable_wait_cause(never_dispatched) == UNREACHABLE_WAIT_CAUSE_NEVER_DISPATCHED
    assert classify_unreachable_wait_cause(dispatch_failure) == UNREACHABLE_WAIT_CAUSE_DISPATCH_FAILURE


@pytest.mark.parametrize(
    "marker", [PREMISE_REFUSAL_MARKER, NEEDS_DECOMPOSITION_MARKER, UPSTREAM_GAP_PARK_MARKER]
)
def test_unreachable_wait_remedy_command_never_proposes_requeue_for_a_terminal_park(marker):
    """#3983: for every terminal-park cause, `remove`+`add` would only
    relaunch the drive straight back into re-emitting the identical park
    (the needs-decomposition #3922 incident) — the remedy must be the
    read-only `coord drive-queue list` fallback instead, same posture as
    #3016's `merge_gate_remedy_command` for its own no-safe-command shapes.
    """
    root = entry(2341, state=STATE_PARKED, attempts=0, deferrals=380, last_reason=f"park. {marker}")
    waits = detect_unreachable_waits([root])
    command = unreachable_wait_remedy_command(waits[0])
    assert "remove" not in command
    assert "coord drive-queue list" in command
    assert REPO in command


def test_unreachable_wait_remedy_command_still_proposes_requeue_for_a_generic_wait():
    root = entry(2900, state=STATE_BLOCKED, attempts=0, deferrals=207)
    waits = detect_unreachable_waits([root])
    command = unreachable_wait_remedy_command(waits[0])
    assert command == (
        f"coord drive-queue remove {REPO} 2900 && coord drive-queue add {REPO} 2900"
    )


def test_is_benign_queue_alert_command_normalizes_like_both_callers_expect():
    """#3983 review: `coord drive-queue status` and the notifier's
    `halted_drives` must ask this exact same question the same way — a
    raw, un-normalized comparison (whitespace, `None`) must not silently
    disagree with the `str(...).strip()` form either call site used to
    write by hand."""
    assert is_benign_queue_alert_command(QUEUE_ALERT_NO_REMEDY_COMMAND) is True
    assert is_benign_queue_alert_command(f"  {QUEUE_ALERT_NO_REMEDY_COMMAND}  ") is True
    assert is_benign_queue_alert_command(None) is False
    assert is_benign_queue_alert_command("") is False
    assert is_benign_queue_alert_command("coord drive-queue resume") is False


def test_unreachable_wait_alert_falls_back_to_a_read_only_command_for_mixed_causes():
    """Several roots of DIFFERENT causes have no single command that is
    safe for all of them — never silently pick one entry's remedy (or the
    destructive blanket requeue) and apply it fleet-wide."""
    needs_decomp = entry(
        1, state=STATE_PARKED, attempts=0, deferrals=10,
        last_reason=f"x {NEEDS_DECOMPOSITION_MARKER}",
    )
    generic = entry(2, state=STATE_BLOCKED, attempts=0, deferrals=10)
    waits = detect_unreachable_waits([needs_decomp, generic])
    alert = unreachable_wait_alert(waits)
    assert "remove" not in alert.command
    assert "coord drive-queue list" in alert.command


def test_describe_unreachable_wait_names_the_cause_and_age_when_a_clock_is_given():
    root = entry(
        2341, state=STATE_PARKED, attempts=0, deferrals=380,
        last_reason=f"park. {NEEDS_DECOMPOSITION_MARKER}", reason_at=1_000.0,
    )
    waits = detect_unreachable_waits([root])
    rendered = describe_unreachable_wait(waits[0], now=1_000.0 + 13 * 3600)
    assert "needs-decomposition" in rendered
    assert "stuck 13h" in rendered
    # No clock given: the age clause degrades away rather than guessing one.
    assert "stuck" not in describe_unreachable_wait(waits[0])


# ── #4480: a HARD `--after` edge to a dep that is open on GitHub but has no
# queue row is a THIRD `is_unreachable_wait_shape`, for `waiting` rather than
# `blocked`/`parked` rows — the beekeeper-quadraui#22 incident (deferrals=129,
# `alert: (none)` the whole time).


def test_is_unreachable_wait_shape_recognises_an_open_unqueued_prereq_wait():
    stuck = entry(
        22, state=STATE_WAITING, attempts=0, deferrals=130,
        last_reason=f"waiting on {entry_key(REPO, 18)} (open, not queued)",
    )
    assert is_unreachable_wait_shape(stuck) is True
    assert classify_unreachable_wait_cause(stuck) == UNREACHABLE_WAIT_CAUSE_OPEN_UNQUEUED_PREREQ


def test_is_unreachable_wait_shape_rejects_a_plain_waiting_row():
    """A `waiting` row deferring for any OTHER reason (a plain in-flight
    pre-req, a pace hold, ...) must not be flagged — this shape is scoped
    exactly to `_resolve_prereqs`'s own "open, not queued" text."""
    plain = entry(23, state=STATE_WAITING, attempts=0, deferrals=130, last_reason="")
    assert is_unreachable_wait_shape(plain) is False
    queued_dep = entry(
        24, state=STATE_WAITING, attempts=0, deferrals=130,
        last_reason=f"waiting on {entry_key(REPO, 18)} (queued, running)",
    )
    assert is_unreachable_wait_shape(queued_dep) is False


def test_open_unqueued_prereq_wait_needs_the_grace_window():
    """Same `min_deferrals` grace every other ledger-only shape gets — a
    row that just started deferring this way is not yet evidence of
    anything, regardless of `attempts`."""
    fresh = entry(
        22, state=STATE_WAITING, attempts=3, deferrals=1,
        last_reason=f"waiting on {entry_key(REPO, 18)} (open, not queued)",
    )
    assert is_unreachable_wait_shape(fresh) is True
    assert is_unreachable_wait(fresh) is False

    stuck = entry(
        22, state=STATE_WAITING, attempts=3,
        deferrals=UNREACHABLE_WAIT_MIN_DEFERRALS + 1,
        last_reason=f"waiting on {entry_key(REPO, 18)} (open, not queued)",
    )
    assert is_unreachable_wait(stuck) is True


def test_detect_unreachable_waits_names_both_issues_and_falls_back_to_list():
    """#4480's own ask: "raise a status alert naming both issues" — the
    dependent (`w.key`) and the pre-req (embedded in `w.last_reason`, which
    `describe_unreachable_wait` now quotes verbatim). The remedy is the
    read-only fallback, never `remove`+`add` on the dependent — re-declaring
    the identical edge to the identical unqueued dep fixes nothing."""
    dep_key = entry_key(REPO, 18)
    root = entry(
        22, state=STATE_WAITING, attempts=0,
        deferrals=UNREACHABLE_WAIT_MIN_DEFERRALS + 1,
        last_reason=f"waiting on {dep_key} (open, not queued)",
    )
    waits = detect_unreachable_waits([root])
    assert len(waits) == 1
    assert waits[0].cause == UNREACHABLE_WAIT_CAUSE_OPEN_UNQUEUED_PREREQ

    rendered = describe_unreachable_wait(waits[0])
    assert entry_key(REPO, 22) in rendered
    assert dep_key in rendered

    command = unreachable_wait_remedy_command(waits[0])
    assert "remove" not in command
    assert "coord drive-queue list" in command

    alert = unreachable_wait_alert(waits)
    assert entry_key(REPO, 22) in alert.reason
    assert dep_key in alert.reason


def test_is_open_unqueued_prereq_reason_matches_only_that_marker():
    assert is_open_unqueued_prereq_reason("waiting on x#1 (open, not queued)")
    assert not is_open_unqueued_prereq_reason("waiting on x#1 (queued, waiting)")
    assert not is_open_unqueued_prereq_reason(None)
    assert not is_open_unqueued_prereq_reason("")


# ── #3016: the escalation-time remedy for a merge-gate block must be the ──
# gate-specific fix, never the blanket `drive-queue remove && add` requeue —
# a requeue discards a completed Work/Test/Review cycle instead of fixing
# the one gate actually stuck. `merge_gate_remedy_command` is the mapping;
# `is_merge_gate_block_reason` (already exercised elsewhere via #2424) is
# what a caller gates on before reaching for it.


def test_merge_gate_remedy_command_is_the_2983_regression_fixture():
    """The exact claude-coordinator#2983 shape (2026-08-31): a `merge
    attempted N times without landing` death whose OWN reason already names
    `coord merge --revalidate` as the fix must map to a scoped revalidate
    command, never a requeue."""
    reason = (
        "drive exited (exit_code=1): merge attempted 3 times without "
        "landing.\n   Last board state: status='PENDING' reason='CI stale: "
        "checks predate the current base (...); auto-rerun budget exhausted "
        "(2/2) — re-run CI (`coord merge --revalidate`) before merging'"
    )
    assert is_merge_gate_block_reason(reason) is True
    command = merge_gate_remedy_command(reason, REPO, 2983)
    assert command == f"coord merge --revalidate --only {REPO}#2983"
    assert "drive-queue remove" not in command
    assert "drive-queue add" not in command


def test_merge_gate_remedy_command_handles_a_stale_smoke_verdict():
    """The #1479 staleness race — `is_stale_smoke_reason` matches even
    without the `CI stale:` prefix at all — same remedy, same reasoning."""
    reason = "smoke test verdict is stale: recorded against base abc123, base is now def456"
    assert is_merge_gate_block_reason(reason) is True
    command = merge_gate_remedy_command(reason, REPO, 1650)
    assert command == f"coord merge --revalidate --only {REPO}#1650"


def test_merge_gate_remedy_command_falls_back_to_inspect_for_red_ci():
    """`checks failed` (red CI) has no safe one-line auto-fix — the correct
    remedy is "fix the named check", which is not a command this can hand
    an operator to run blind. Falls back to the read-only inspect command
    rather than a requeue or a guess."""
    reason = "checks failed: build (exit 1)"
    assert is_merge_gate_block_reason(reason) is True
    command = merge_gate_remedy_command(reason, REPO, 1650)
    assert command == merge_plan_inspect_command(REPO)
    assert "revalidate" not in command
    assert "drive-queue remove" not in command


def test_merge_gate_remedy_command_recognizes_a_stale_checks_failed_reason():
    """#1986: a RED check that predates the current base still carries the
    plain `checks failed` prefix (`coord/merge_queue.py`'s
    `checks_failed_stale_suffix` only ever APPENDS to it) — so this must
    keep matching here exactly as the bare #2983-less red-CI shape does
    above, not fall through to "not a merge-gate block" just because the
    message now also names the stale base."""
    reason = (
        "checks failed: windows (failure) — but that run predates the "
        "current base (ran against main as of 2026-08-07T03:33:48Z, main "
        "now 2026-08-08T01:02:03Z) — rebase onto main and push (`git push "
        "--force-with-lease`) and let CI re-run before trusting this "
        "result; a CI re-run against the same base cannot see a moved base"
    )
    assert is_merge_gate_block_reason(reason) is True
    command = merge_gate_remedy_command(reason, REPO, 1986)
    assert command == merge_plan_inspect_command(REPO)
    assert "revalidate" not in command
    assert "drive-queue remove" not in command


def test_merge_gate_remedy_command_falls_back_to_inspect_for_review_required():
    reason = (
        "review_required — coord merge's own gate reports 'review missing', "
        "but this driver's OWN view already shows review_verdict='approved'"
    )
    assert is_merge_gate_block_reason(reason) is True
    assert merge_gate_remedy_command(reason, REPO, 1650) == merge_plan_inspect_command(REPO)


def test_merge_gate_remedy_command_falls_back_to_inspect_for_smoke_required():
    reason = "smoke_required — coord merge's own gate reports 'no verdict'"
    assert is_merge_gate_block_reason(reason) is True
    assert merge_gate_remedy_command(reason, REPO, 1650) == merge_plan_inspect_command(REPO)


def test_merge_gate_remedy_command_falls_back_to_inspect_for_opaque_merge_status():
    reason = "merge_status=NEEDS_ATTENTION — no number of retries changes this"
    assert is_merge_gate_block_reason(reason) is True
    assert merge_gate_remedy_command(reason, REPO, 1650) == merge_plan_inspect_command(REPO)


def test_merge_gate_remedy_command_falls_back_to_inspect_for_checks_absent():
    """#3254's fifth shape: `checks_absent` (zero checks ever reported for
    the PR) is a merge-gate block — `is_merge_gate_block_reason` must
    recognize it — but has no single command that is always both correct
    and safe to run blind (pushing a commit is a code change, not a `coord`
    command, and `--force-merge` skips CI outright). Falls back to the same
    read-only inspect command as the other unresolvable shapes."""
    reason = (
        "CI never ran: no checks reported for PR #3250 though this repo "
        "declares CI — merging would run untested code — push a new "
        "commit; this gate cannot clear on retry (#3254). No number of "
        "`coord merge` attempts re-fires the `pull_request` webhook that "
        "creates a check suite for this branch; only a new commit does."
    )
    assert is_merge_gate_block_reason(reason) is True
    command = merge_gate_remedy_command(reason, REPO, 1650)
    assert command == merge_plan_inspect_command(REPO)
    assert "revalidate" not in command
    assert "drive-queue remove" not in command


def test_merge_gate_remedy_command_is_the_safe_inspect_fallback_for_none_and_non_block_reasons():
    """Never raises — called on a reason that isn't a merge-gate block at
    all (or is missing entirely), it still returns the safe, read-only
    fallback rather than asserting a precondition on its caller."""
    assert merge_gate_remedy_command(None, REPO, 1650) == merge_plan_inspect_command(REPO)
    ordinary = "no candidate machine available for claude-coordinator#1650"
    assert is_merge_gate_block_reason(ordinary) is False
    assert merge_gate_remedy_command(ordinary, REPO, 1650) == merge_plan_inspect_command(REPO)


# ── #2377: don't relaunch over an already-fixed PR ──────────────────────────
#
# The live incident: claude-coordinator#2283's entry was `blocked` on the
# #2363 empty-branch-death signature, and the recommended remedy was a blind
# `coord drive-queue remove 2283 && coord drive-queue add 2283` — blind to PR
# #2353 already carrying the correctly re-authored, all-green work. These
# cover the two PURE functions the fix is built from; `tests/
# test_cli_drive_queue.py` covers the `add`-time refusal and the tick's
# escalation-command override end to end.


def test_conventional_branch_patterns_match_both_named_shapes():
    patterns = conventional_branch_patterns(2283)
    assert "issue-2283-*" in patterns
    assert "test-author-ms-*-slice-2283" in patterns
    import fnmatch

    # The real #2283 incident's own branch name (a work dispatch would use
    # this shape with a different, descriptive slug).
    assert any(
        fnmatch.fnmatch("issue-2283-drive-queue-reliability", p) for p in patterns
    )
    # The oracle-loop JIT acceptance-author shape, wildcarded on milestone.
    assert any(fnmatch.fnmatch("test-author-ms-65-slice-2283", p) for p in patterns)
    # Never a false positive on an unrelated, merely-similar issue number.
    assert not any(fnmatch.fnmatch("issue-22830-foo", p) for p in patterns)
    assert not any(
        fnmatch.fnmatch("test-author-ms-65-slice-22830", p) for p in patterns
    )


def test_existing_pr_relaunch_remedy_is_none_without_a_match():
    """#2377's unconditional default: no PR found on the conventional branch
    name(s) — start fresh, today's only behaviour, unchanged."""
    assert existing_pr_relaunch_remedy(REPO, 2283, None) is None


def test_existing_pr_relaunch_remedy_recommends_merging_a_green_pr():
    match = ExistingPrMatch(
        number=2353, branch="test-author-ms-65-slice-2283",
        url="https://github.com/example/claude-coordinator/pull/2353",
        all_green=True,
    )
    remedy = existing_pr_relaunch_remedy(REPO, 2283, match)
    assert remedy is not None
    assert remedy["command_or_action"] == f"coord merge --only {REPO}#2283"
    assert "2353" in remedy["what_happens"]
    assert "drive-queue remove" not in remedy["command_or_action"]
    assert "drive-queue add" not in remedy["command_or_action"]


def test_existing_pr_relaunch_remedy_refuses_the_relaunch_even_when_red():
    """A red/stale-checks PR is NOT a green light to requeue either — #2377's
    design note: something else may already be mid-fixing that branch, and a
    fresh drive on top of it risks clobbering it mid-flight. The gate must
    be able to say "not ready" too: this match is deliberately `all_green=
    False`, so the assertion below only holds if the function can actually
    produce the non-merge branch."""
    match = ExistingPrMatch(
        number=2353, branch="test-author-ms-65-slice-2283",
        url="https://github.com/example/claude-coordinator/pull/2353",
        all_green=False,
    )
    remedy = existing_pr_relaunch_remedy(REPO, 2283, match)
    assert remedy is not None
    assert remedy["command_or_action"] != f"coord merge --only {REPO}#2283"
    assert "coord merge --only" not in remedy["command_or_action"]
    assert "drive-queue remove" not in remedy["command_or_action"]
    assert "2353" in remedy["what_happens"]
    # Review nit on #2377: reuses `merge_plan_inspect_command` rather than a
    # second hardcoded copy of the same string.
    assert remedy["command_or_action"] == merge_plan_inspect_command(REPO)


# ── #3539: green PR, but Test and/or Review never recorded ─────────────────
#
# The live incident: quadraui#1109 (PR #1253) had its Test stage dead-end on
# an unrelated capability-probe failure, a `coord fix` worker then repaired
# the PR's only red CI job, and once every check went green the #2377 guard
# refused the re-add with "merge it instead" — but `coord gates` showed BOTH
# `review` and `test` BLOCKED, and `coord merge --only` itself refused with
# "enqueue blocked by review gate". The guard must tell these two "green"
# shapes apart.


def test_existing_pr_relaunch_remedy_recommends_merging_a_fully_gated_green_pr():
    """Unchanged #2377 behaviour, now spelled out explicitly for the shape
    `missing_gates` is empty on: every required gate already satisfied —
    still refuse, still "merge it"."""
    match = ExistingPrMatch(
        number=1253, branch="issue-1109-fix",
        url="https://github.com/example/quadraui/pull/1253",
        all_green=True,
        missing_gates=(),
    )
    remedy = existing_pr_relaunch_remedy("quadraui", 1109, match)
    assert remedy is not None
    assert remedy["command_or_action"] == "coord merge --only quadraui#1109"
    assert "1253" in remedy["what_happens"]


def test_existing_pr_relaunch_remedy_accepts_a_green_pr_missing_both_gates():
    """#3539's actual fix: CI green, but review AND test were never
    recorded — `None` (accept the `add`, resume on the existing branch),
    never the impossible "merge it" advice."""
    match = ExistingPrMatch(
        number=1253, branch="issue-1109-fix",
        url="https://github.com/example/quadraui/pull/1253",
        all_green=True,
        missing_gates=("review", "test"),
    )
    assert existing_pr_relaunch_remedy("quadraui", 1109, match) is None


def test_existing_pr_relaunch_remedy_accepts_a_green_pr_missing_one_gate():
    """Same fix, the partial shape — only ONE gate missing (e.g. review
    approved, test never dispatched) is still "accept", not "merge it"."""
    match = ExistingPrMatch(
        number=1253, branch="issue-1109-fix",
        url="https://github.com/example/quadraui/pull/1253",
        all_green=True,
        missing_gates=("test",),
    )
    assert existing_pr_relaunch_remedy("quadraui", 1109, match) is None


def test_existing_pr_relaunch_remedy_still_refuses_fix_forward_when_red_with_missing_gates():
    """A red PR is refused on CI alone, same as before #3539 — missing
    gates are moot (and, realistically, implied) when checks are not even
    green yet. `missing_gates` is populated here to prove the red-check
    branch is checked FIRST and never looks at it."""
    match = ExistingPrMatch(
        number=1253, branch="issue-1109-fix",
        url="https://github.com/example/quadraui/pull/1253",
        all_green=False,
        missing_gates=("review", "test"),
    )
    remedy = existing_pr_relaunch_remedy("quadraui", 1109, match)
    assert remedy is not None
    assert "coord merge --only" not in remedy["command_or_action"]
    assert remedy["command_or_action"] == merge_plan_inspect_command("quadraui")


# ── #4554: `existing_pr_add_resume_note` — `add` itself never refuses on an
# existing PR's account; it echoes this note instead of the refusal dict
# `existing_pr_relaunch_remedy` still produces for its one remaining caller
# (the escalation-message writer, pinned separately above). Same four
# shapes, deliberately never raising anything — every assertion here is on
# the STRING content, proving the row stays queued no matter which shape
# fires.


def test_existing_pr_add_resume_note_is_empty_without_a_match():
    assert existing_pr_add_resume_note(REPO, 2283, None) == ""


def test_existing_pr_add_resume_note_describes_a_fix_forward_when_red():
    """quadraui#4102: a red PR used to refuse the `add` outright ("fix it
    forward yourself"). The note now says the NEXT dispatch will do exactly
    that — never a new Work leg, never a refusal."""
    match = ExistingPrMatch(
        number=4125, branch="issue-4102-fix",
        url="https://github.com/example/quadraui/pull/4125",
        all_green=False,
    )
    note = existing_pr_add_resume_note("quadraui", 4102, match)
    assert "4125" in note
    assert "fix forward" in note
    assert "coord merge --only" not in note
    assert "never a new Work leg" in note


def test_existing_pr_add_resume_note_describes_the_missing_gates_shape():
    """#3539's own resume note, unchanged in substance now that it is
    produced by this function instead of being inlined at the call site."""
    match = ExistingPrMatch(
        number=1253, branch="issue-1109-fix",
        url="https://github.com/example/quadraui/pull/1253",
        all_green=True,
        missing_gates=("review", "test"),
    )
    note = existing_pr_add_resume_note("quadraui", 1109, match)
    assert "1253" in note
    assert "review and test" in note
    assert "gates are not yet recorded" in note
    assert "coord gates quadraui 1109" in note


def test_existing_pr_add_resume_note_describes_a_straight_merge_when_fully_green():
    """quadraui#4139: a fully green, fully gated PR used to refuse the `add`
    ("merge it instead"). The note now says the NEXT dispatch merges it
    directly — never a refusal leaving the issue unowned."""
    match = ExistingPrMatch(
        number=4143, branch="issue-4139-fix",
        url="https://github.com/example/quadraui/pull/4143",
        all_green=True,
        missing_gates=(),
    )
    note = existing_pr_add_resume_note("quadraui", 4139, match)
    assert "4143" in note
    assert "coord merge --only" in note
    assert "every gate is already clear" in note


# ── #4554 review: `existing_pr_add_resume_note`'s "safe to resume" claim
# depends on the board actually carrying a WORK_LIKE row for (repo, issue)
# — the caller (`coord.commands.drive_queue.drive_queue_add`) confirms that
# BEFORE trusting the note, and raises this refusal instead when it can't.


def test_existing_pr_add_refusal_without_board_work_names_the_pr_and_issue():
    from coord.drive_queue import existing_pr_add_refusal_without_board_work

    match = ExistingPrMatch(
        number=2353, branch="test-author-ms-65-slice-2283",
        url="https://github.com/example/claude-coordinator/pull/2353",
        all_green=True,
    )
    refusal = existing_pr_add_refusal_without_board_work(REPO, 2283, match)
    assert "claude-coordinator#2283" in refusal
    assert "2353" in refusal
    assert "no work/fix leg on record" in refusal


# ── #4513: `closed_or_merged_add_refusal` — refuse `add` for an issue that
# is already closed, or whose own branch's PR already merged. Sits beside
# the #2377 open-PR guard above, but answers a different question: that one
# guards relaunching OVER live work; this one guards there being nothing
# left to queue at all. ──────────────────────────────────────────────────


def test_closed_or_merged_add_refusal_is_none_when_open_and_unmerged():
    """The ordinary case — neither signal fired — lets `add` proceed."""
    assert closed_or_merged_add_refusal(
        "quadraui", 4023, issue_closed=False, merged_pr=None,
    ) is None


def test_closed_or_merged_add_refusal_refuses_a_closed_issue():
    reason = closed_or_merged_add_refusal(
        "quadraui", 4023, issue_closed=True, merged_pr=None,
    )
    assert reason is not None
    assert "quadraui#4023" in reason
    assert "closed" in reason


def test_closed_or_merged_add_refusal_is_none_for_a_merged_branch_on_an_open_issue():
    """#4513 review: a merged PR alone, on an issue that still reads OPEN,
    must never refuse — that is exactly the shape left behind by `coord
    drive-queue remove` + `add` on a reopened issue, and by re-adding a
    still-open `merged-partial` issue to drive its own remainder. Only
    `issue_closed` can trigger a refusal; `merged_pr` just names the PR
    in that message."""
    match = MergedPrMatch(
        number=4042, branch="issue-4023-fix",
        url="https://github.com/example/quadraui/pull/4042",
    )
    reason = closed_or_merged_add_refusal(
        "quadraui", 4023, issue_closed=False, merged_pr=match,
    )
    assert reason is None


def test_closed_or_merged_add_refusal_folds_a_merged_pr_into_the_closed_message():
    """Both signals fired at once (the ordinary shape — the merge itself
    closed the issue): one message, not two separate reasons."""
    match = MergedPrMatch(
        number=4042, branch="issue-4023-fix",
        url="https://github.com/example/quadraui/pull/4042",
    )
    reason = closed_or_merged_add_refusal(
        "quadraui", 4023, issue_closed=True, merged_pr=match,
    )
    assert reason is not None
    assert "closed" in reason
    assert "4042" in reason


# ── #4513: `_merged_pr_match` — the live read behind `closed_or_merged_
# add_refusal`'s `merged_pr` argument. Mirrors `_missing_required_gates`'
# own monkeypatch style below: the config load and the two `gh` reads are
# each pinned independently rather than invoking a real `gh`. ─────────────


def test_merged_pr_match_finds_an_already_merged_pr(monkeypatch):
    _merged_pr_match = _REAL_MERGED_PR_MATCH

    monkeypatch.setattr(
        "coord.commands._common._load_config",
        lambda *a, **k: SimpleNamespace(
            repo=lambda name: SimpleNamespace(github="example/quadraui", default_branch="main"),
        ),
    )
    monkeypatch.setattr(
        "coord.claim.list_matching_remote_branches",
        lambda repo_github, issue: ["issue-4023-fix"],
    )
    monkeypatch.setattr(
        "coord.github_ops.find_latest_pr_for_branch",
        lambda repo_github, branch: {
            "number": 4042,
            "url": "https://github.com/example/quadraui/pull/4042",
            "state": "MERGED",
        },
    )

    match = _merged_pr_match(Path("/dev/null"), "quadraui", 4023)
    assert match is not None
    assert match.number == 4042
    assert match.branch == "issue-4023-fix"


def test_merged_pr_match_is_none_for_a_still_open_pr(monkeypatch):
    _merged_pr_match = _REAL_MERGED_PR_MATCH

    monkeypatch.setattr(
        "coord.commands._common._load_config",
        lambda *a, **k: SimpleNamespace(
            repo=lambda name: SimpleNamespace(github="example/quadraui", default_branch="main"),
        ),
    )
    monkeypatch.setattr(
        "coord.claim.list_matching_remote_branches",
        lambda repo_github, issue: ["issue-4023-fix"],
    )
    monkeypatch.setattr(
        "coord.github_ops.find_latest_pr_for_branch",
        lambda repo_github, branch: {
            "number": 4042,
            "url": "https://github.com/example/quadraui/pull/4042",
            "state": "OPEN",
        },
    )

    assert _merged_pr_match(Path("/dev/null"), "quadraui", 4023) is None


def test_merged_pr_match_fails_open_on_an_unresolvable_repo(monkeypatch):
    _merged_pr_match = _REAL_MERGED_PR_MATCH

    monkeypatch.setattr(
        "coord.commands._common._load_config",
        lambda *a, **k: SimpleNamespace(repo=lambda name: None),
    )

    assert _merged_pr_match(Path("/dev/null"), "quadraui", 4023) is None


def test_merged_pr_match_fails_open_on_a_gh_error(monkeypatch):
    _merged_pr_match = _REAL_MERGED_PR_MATCH

    monkeypatch.setattr(
        "coord.commands._common._load_config",
        lambda *a, **k: SimpleNamespace(
            repo=lambda name: SimpleNamespace(github="example/quadraui", default_branch="main"),
        ),
    )

    def _boom(*a, **k):
        raise RuntimeError("gh unreachable")

    monkeypatch.setattr("coord.claim.list_matching_remote_branches", _boom)

    assert _merged_pr_match(Path("/dev/null"), "quadraui", 4023) is None


# ── #3539: `_missing_required_gates` — the live read `_existing_pr_match`
# feeds `missing_gates` from, pinned directly since it is the one place
# that reuses `coord.gates.build_gate_report` (#2096: one question, one
# answer) rather than a second, driftable guess at gate state. ───────────


def test_missing_required_gates_reports_only_the_unsatisfied_gate(monkeypatch):
    from coord.commands.drive_queue import _missing_required_gates
    from coord.gates import GateDecision, GateReport

    report = GateReport(repo_name="quadraui", issue_number=1109)
    report.decisions = [
        GateDecision(gate="review", required=True, ok=False, reason="review required but not approved"),
        GateDecision(gate="test", required=True, ok=True),
    ]
    monkeypatch.setattr("coord.gates.build_gate_report", lambda *a, **k: report)
    monkeypatch.setattr("coord.commands._common._load_config", lambda *a, **k: object())
    monkeypatch.setattr("coord.board_service.read_board", lambda *a, **k: object())

    assert _missing_required_gates(Path("/dev/null"), "quadraui", 1109) == ("review",)


def test_missing_required_gates_empty_when_both_satisfied(monkeypatch):
    from coord.commands.drive_queue import _missing_required_gates
    from coord.gates import GateDecision, GateReport

    report = GateReport(repo_name="quadraui", issue_number=1109)
    report.decisions = [
        GateDecision(gate="review", required=True, ok=True),
        GateDecision(gate="test", required=False, ok=True),
    ]
    monkeypatch.setattr("coord.gates.build_gate_report", lambda *a, **k: report)
    monkeypatch.setattr("coord.commands._common._load_config", lambda *a, **k: object())
    monkeypatch.setattr("coord.board_service.read_board", lambda *a, **k: object())

    assert _missing_required_gates(Path("/dev/null"), "quadraui", 1109) == ()


def test_missing_required_gates_fails_open_to_missing_on_a_read_error(monkeypatch):
    """#2096: a read that cannot confirm the gate is satisfied must never
    report it as satisfied — an exception anywhere in the live read (here:
    `build_gate_report` itself blowing up) reports BOTH gates missing, the
    safe default, never `()`."""
    from coord.commands.drive_queue import _missing_required_gates

    def _boom(*a, **k):
        raise RuntimeError("gh unreachable")

    monkeypatch.setattr("coord.gates.build_gate_report", _boom)
    monkeypatch.setattr("coord.commands._common._load_config", lambda *a, **k: object())
    monkeypatch.setattr("coord.board_service.read_board", lambda *a, **k: object())

    assert _missing_required_gates(Path("/dev/null"), "quadraui", 1109) == ("review", "test")


def test_missing_required_gates_fails_open_when_no_decision_could_be_resolved(monkeypatch):
    """A report with no resolved decisions at all (e.g. no work-like
    assignment `build_gate_report` could select a winner from) is "unknown",
    never "satisfied" — same fail-open default as a hard read error."""
    from coord.commands.drive_queue import _missing_required_gates
    from coord.gates import GateReport

    report = GateReport(repo_name="quadraui", issue_number=1109)
    report.notes = ["no assignments found on the board for quadraui#1109"]
    monkeypatch.setattr("coord.gates.build_gate_report", lambda *a, **k: report)
    monkeypatch.setattr("coord.commands._common._load_config", lambda *a, **k: object())
    monkeypatch.setattr("coord.board_service.read_board", lambda *a, **k: object())

    assert _missing_required_gates(Path("/dev/null"), "quadraui", 1109) == ("review", "test")


def test_missing_required_gates_reads_the_board_through_the_daemon_aware_seam(monkeypatch):
    """#615/#906: `coord drive-queue add` has no whole-command daemon
    reroute, so this gate read must go through
    `coord.board_service.read_board()` (GET /board on a thin client) and
    never `coord.state.build_board()` directly — a thin client reading the
    local DB would see an empty board and fail open to "both gates missing"
    on every add. Pinned by making the local read EXPLODE: a regression back
    to `build_board()` is swallowed by the fail-open `except` and shows up
    here as ("review", "test") instead of the real ().
    """
    from coord.commands.drive_queue import _missing_required_gates
    from coord.gates import GateDecision, GateReport

    sentinel_board = object()
    seen: list[object] = []

    report = GateReport(repo_name="quadraui", issue_number=1109)
    report.decisions = [
        GateDecision(gate="review", required=True, ok=True),
        GateDecision(gate="test", required=True, ok=True),
    ]

    def _build_gate_report(board, *a, **k):
        seen.append(board)
        return report

    def _local_board_is_forbidden(*a, **k):
        raise AssertionError("read the local board instead of board_service.read_board()")

    monkeypatch.setattr("coord.gates.build_gate_report", _build_gate_report)
    monkeypatch.setattr("coord.commands._common._load_config", lambda *a, **k: object())
    monkeypatch.setattr("coord.board_service.read_board", lambda *a, **k: sentinel_board)
    monkeypatch.setattr("coord.state.build_board", _local_board_is_forbidden)
    monkeypatch.setattr("coord.state.load_board", _local_board_is_forbidden)

    assert _missing_required_gates(Path("/dev/null"), "quadraui", 1109) == ()
    assert seen == [sentinel_board]


class TestDriveQueueListReadDistinguishesFailureFromEmpty:
    """#2992: `coord drive-queue list` must not report a daemon it could
    not read as "the queue is empty" — those are two different facts and
    the CLI collapsed them to the same rendering.

    Unlike the rest of this file, these exercise `coord/commands/
    drive_queue.py` (the CLI shell, imported directly rather than through
    `CliRunner` for most cases — plus one end-to-end pair at the bottom for
    the exact rendered text) — scoped here per the #2992 briefing's own
    file list rather than `tests/test_cli_drive_queue.py`, which is the
    CLI black-box suite for everything else in this command group.
    """

    @staticmethod
    def _svc():
        import coord.client as cc

        return cc.ServiceConfig(url="http://daemon:7435")

    def test_host_mode_has_no_daemon_to_fail_against(self, monkeypatch):
        """No `board_service` configured (the suite-wide default, #584/#590)
        — #2992 is scoped to the thin-client path, so host mode must keep
        reading the local DB exactly as before and never report a
        `failure`."""
        import coord.state as state
        from coord.commands import drive_queue as dq

        monkeypatch.setattr(state, "list_drive_queue", lambda repo=None: [{"issue_number": 1}])

        rows, failure, service_url = dq._drive_queue_list_read(None)

        assert rows == [{"issue_number": 1}]
        assert failure is None
        assert service_url is None

    def test_thin_client_daemon_failure_is_reported_not_collapsed_to_empty(self, monkeypatch):
        import coord.client as cc
        from coord.commands import drive_queue as dq

        svc = self._svc()
        monkeypatch.setattr(cc, "resolve_board_service", lambda: svc)
        monkeypatch.setattr(
            cc,
            "fetch_drive_queue_result",
            lambda svc, repo=None, **kw: cc.DriveQueueRead(ok=False, entries=[], error="boom"),
        )

        rows, failure, service_url = dq._drive_queue_list_read(None)

        assert rows == []
        assert failure is not None
        assert failure.ok is False
        assert failure.error == "boom"
        assert service_url == svc.url

    def test_thin_client_genuinely_empty_queue_reads_as_success(self, monkeypatch):
        import coord.client as cc
        from coord.commands import drive_queue as dq

        svc = self._svc()
        monkeypatch.setattr(cc, "resolve_board_service", lambda: svc)
        monkeypatch.setattr(
            cc,
            "fetch_drive_queue_result",
            lambda svc, repo=None, **kw: cc.DriveQueueRead(ok=True, entries=[]),
        )

        rows, failure, service_url = dq._drive_queue_list_read(None)

        assert rows == []
        assert failure is None
        assert service_url == svc.url

    def test_thin_client_populated_queue_passes_the_real_rows_through(self, monkeypatch):
        import coord.client as cc
        from coord.commands import drive_queue as dq

        svc = self._svc()
        real_rows = [{"issue_number": 1}, {"issue_number": 2}]
        monkeypatch.setattr(cc, "resolve_board_service", lambda: svc)
        monkeypatch.setattr(
            cc,
            "fetch_drive_queue_result",
            lambda svc, repo=None, **kw: cc.DriveQueueRead(ok=True, entries=real_rows),
        )

        rows, failure, service_url = dq._drive_queue_list_read(None)

        assert rows == real_rows
        assert failure is None
        assert service_url == svc.url

    def test_the_three_read_outcomes_are_mutually_distinguishable(self, monkeypatch):
        """Empty / transport-failure / populated must never produce the
        same `(rows, failure, service_url)` shape — the issue's own
        acceptance bar, at the routing layer."""
        import coord.client as cc
        from coord.commands import drive_queue as dq

        svc = self._svc()
        monkeypatch.setattr(cc, "resolve_board_service", lambda: svc)

        monkeypatch.setattr(
            cc,
            "fetch_drive_queue_result",
            lambda svc, repo=None, **kw: cc.DriveQueueRead(ok=True, entries=[{"issue_number": 1}]),
        )
        populated = dq._drive_queue_list_read(None)

        monkeypatch.setattr(
            cc, "fetch_drive_queue_result",
            lambda svc, repo=None, **kw: cc.DriveQueueRead(ok=True, entries=[]),
        )
        empty = dq._drive_queue_list_read(None)

        monkeypatch.setattr(
            cc, "fetch_drive_queue_result",
            lambda svc, repo=None, **kw: cc.DriveQueueRead(ok=False, entries=[], error="503"),
        )
        errored = dq._drive_queue_list_read(None)

        assert populated != empty
        assert empty != errored
        assert populated != errored
        assert empty[1] is None and errored[1] is not None

    def test_failure_text_never_says_queue_is_empty_and_names_the_daemon(self):
        from coord.commands import drive_queue as dq

        text = dq._drive_queue_list_failure_text(
            "http://daemon:7435", "HTTP 503 from http://daemon:7435/drive-queue"
        )

        assert "queue is empty" not in text
        assert "http://daemon:7435" in text
        assert "503" in text

    def test_failure_json_is_never_a_bare_empty_list(self):
        import json

        from coord.commands import drive_queue as dq

        payload = dq._drive_queue_list_failure_json("http://daemon:7435", "boom")

        assert payload != "[]"
        decoded = json.loads(payload)
        assert decoded["ok"] is False
        assert decoded["service_url"] == "http://daemon:7435"
        assert decoded["error"] == "boom"

    def test_cli_end_to_end_reports_daemon_failure_not_empty_queue(self, monkeypatch, tmp_path):
        """The actual `coord drive-queue list` invocation: a failed read
        must render neither `(drive queue is empty)` nor a bare `[]`, and
        must exit non-zero so scripts branching on it notice."""
        import coord.client as cc
        from click.testing import CliRunner

        from coord.cli import main

        svc = self._svc()
        monkeypatch.setattr(cc, "resolve_board_service", lambda: svc)
        monkeypatch.setattr(
            cc,
            "fetch_drive_queue_result",
            lambda svc, repo=None, **kw: cc.DriveQueueRead(
                ok=False, entries=[], error="HTTP 503 from http://daemon:7435/drive-queue"
            ),
        )
        config_path = tmp_path / "coordinator.yml"
        config_path.write_text("repos: []\nmachines: []\n")

        result = CliRunner().invoke(
            main, ["drive-queue", "list", "--config", str(config_path)]
        )

        assert result.exit_code != 0
        assert "queue is empty" not in result.output
        assert "http://daemon:7435" in result.output

        json_result = CliRunner().invoke(
            main, ["drive-queue", "list", "--json", "--config", str(config_path)]
        )
        assert json_result.exit_code != 0
        assert json_result.output.strip() != "[]"

    def test_cli_end_to_end_reports_a_genuinely_empty_queue_unchanged(
        self, monkeypatch, tmp_path
    ):
        """The other half of the pair above: a real empty queue must keep
        printing exactly today's message, on the exact same thin-client
        code path a failed read now diverges from."""
        import coord.client as cc
        from click.testing import CliRunner

        from coord.cli import main

        svc = self._svc()
        monkeypatch.setattr(cc, "resolve_board_service", lambda: svc)
        monkeypatch.setattr(
            cc,
            "fetch_drive_queue_result",
            lambda svc, repo=None, **kw: cc.DriveQueueRead(ok=True, entries=[]),
        )
        config_path = tmp_path / "coordinator.yml"
        config_path.write_text("repos: []\nmachines: []\n")

        result = CliRunner().invoke(
            main, ["drive-queue", "list", "--config", str(config_path)]
        )

        assert result.exit_code == 0
        assert result.output.strip() == "(drive queue is empty)"


# ── #3695: Test-stage routing dead-ends that are only transient fleet state
# must re-check routability every tick, instead of staying `blocked` forever
# the way every other `(#2019)` dead end correctly does. ────────────────────
#
# `_reconcile_blocked_test_routing` is the new sibling to `_reconcile_blocked`
# that `plan_tick` runs first: it only fires when `is_test_stage_routing_
# dead_end_reason(entry.last_reason)` is True (the ONE `(#1672)+(#2019)`
# dead-end shape caused by fleet state, never a guard refusal, config gap,
# or any other `(#2019)` shape), and only when the shell's live probe
# (`live_test_routing_clear`) says a capability-matched machine is now free
# and healthy.

_TEST_ROUTING_REASON = (
    "the Test stage for claude-coordinator#3600-work is BLOCKED: Test stage "
    "cannot be routed: every machine that declares capability [gtk] for "
    "repo 'claude-coordinator' is paused or inside its quiet-hours window "
    "right now: desktop-a. (#2636) — coord.smoke.dispatch_smoke found no "
    "capability-matched machine and recorded 'blocked' rather than "
    "re-probing a broken fleet on every tick (#1672). It will not try "
    "again on its own, so waiting for a verdict here waits forever "
    "(#2019). Fix the fleet (or the capability rules), then clear the "
    "marker."
)

_TEST_ROUTING_NO_CONFIGURED_MACHINE_REASON = (
    "the Test stage for claude-coordinator#3600-work is BLOCKED: Test stage "
    "cannot be routed: no configured machine declares capability [gtk] AND "
    "can build repo 'claude-coordinator' — the Test stage cannot run for "
    "this completion until a capable machine is added. — "
    "coord.smoke.dispatch_smoke found no capability-matched machine and "
    "recorded 'blocked' rather than re-probing a broken fleet on every "
    "tick (#1672). It will not try again on its own, so waiting for a "
    "verdict here waits forever (#2019). Fix the fleet (or the capability "
    "rules), then clear the marker."
)

_TEST_ROUTING_GUARD_REFUSAL_REASON = (
    "drive refused to launch claude-coordinator#3600: the diff touches a "
    "sealed acceptance path (#1844): this is an unconditional, mandatory "
    "stop, not something a later tick can re-check (#2019)"
)


def test_a_blocked_test_routing_dead_end_resumes_when_the_fleet_frees_up():
    """Scenario (a): a capability-matched machine is now free and healthy —
    the row must clear exactly like `coord diagnose --stage test --reset`
    would, and fall straight into this tick's launch selection."""
    entries = [_blocked_entry(3600, position=3, last_reason=_TEST_ROUTING_REASON)]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_test_routing_clear={entry_key(REPO, 3600): True},
        live_test_routing_reason={
            entry_key(REPO, 3600): "a capability-matched machine is now free and healthy"
        },
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "test_routing_recovered"
    assert reconcile.updates["state"] == STATE_WAITING
    assert reconcile.updates["attempts"] == 0
    assert reconcile.updates["resumes"] == 1
    assert plan.launch is not None and plan.launch.issue == 3600


def test_a_blocked_test_routing_dead_end_stays_blocked_while_still_unroutable():
    """Scenario (b): the capable machine is still busy/unhealthy, or there
    is simply no live evidence either way — the row is left untouched,
    same as the pre-existing `live_blocked_gate` no-evidence convention."""
    entries = [_blocked_entry(3600, position=3, last_reason=_TEST_ROUTING_REASON)]

    plan_still_blocked = plan_tick(
        entries,
        board(),
        capacity=1,
        live_test_routing_clear={entry_key(REPO, 3600): False},
    )
    assert plan_still_blocked.reconciles == ()
    assert plan_still_blocked.launch is None

    plan_no_evidence = plan_tick(
        entries, board(), capacity=1, live_test_routing_clear={}
    )
    assert plan_no_evidence.reconciles == ()
    assert plan_no_evidence.launch is None


def test_a_test_routing_dead_end_with_no_configured_machine_stays_blocked():
    """Scenario (c): the dead end's embedded cause is "no configured
    machine declares capability X" — a config problem, not fleet state.
    `coord.smoke.required_caps_from_test_reason` returns `None` for this
    message shape (pinned separately in `tests/test_smoke.py`), so the
    shell never populates a live reading for this key at all; here we pin
    that an empty/absent reading leaves the row blocked exactly like any
    other no-evidence case, never guessing it is routable."""
    entries = [
        _blocked_entry(
            3600, position=3, last_reason=_TEST_ROUTING_NO_CONFIGURED_MACHINE_REASON
        )
    ]
    plan = plan_tick(entries, board(), capacity=1, live_test_routing_clear={})
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_guard_refusal_dead_end_never_resumes_even_if_mislabeled_clear():
    """Scenario (d): an `(#1844)` guard refusal is NOT a Test-stage routing
    dead end (no `(#1672)` marker at all) — `is_test_stage_routing_dead_end_
    reason` must gate on the predicate, not merely on absent evidence, so
    even a deliberately contradicting `live_test_routing_clear=True` reading
    must never resume it."""
    entries = [
        _blocked_entry(
            3600, position=3, last_reason=_TEST_ROUTING_GUARD_REFUSAL_REASON
        )
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_test_routing_clear={entry_key(REPO, 3600): True},
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_test_routing_dead_end_inside_its_grace_window_is_not_resumed_yet():
    """#3536-style anti-flap: even with a clear live reading, a row whose
    `last_reason` was recorded less than `TEST_STAGE_ROUTING_RECHECK_GRACE_
    SECONDS` ago must not be bounced back to `waiting` on this same tick —
    a flapping machine must not thrash the row."""
    from coord.drive_queue import TEST_STAGE_ROUTING_RECHECK_GRACE_SECONDS

    entries = [
        _blocked_entry(
            3600,
            position=3,
            last_reason=_TEST_ROUTING_REASON,
            reason_at=NOW - (TEST_STAGE_ROUTING_RECHECK_GRACE_SECONDS / 2),
        )
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        now=NOW,
        live_test_routing_clear={entry_key(REPO, 3600): True},
    )
    assert plan.reconciles == ()
    assert plan.launch is None


def test_a_test_routing_dead_end_past_max_resumes_reports_oscillating_not_waiting():
    """#2230's churn bound applies here too: an entry that has already
    resumed `MAX_BLOCKED_RESUMES` times must stop auto-resuming and instead
    report an `oscillating` note, staying blocked.

    #3695 review finding 2: the oscillating write must layer this tick's
    finding on TOP of the entry's original `(#1672)`/`(#2019)` cause,
    never replace it outright — a wholesale replacement would strip both
    markers and make the row fall out of `is_test_stage_routing_dead_end_
    reason` AND `is_permanent_block_reason` on the very next tick, handing
    it to the unrelated merge-gate `_reconcile_blocked` path and bypassing
    this oscillation ceiling entirely. Also pin the idempotent no-op: a
    second tick that would produce the exact same note must not re-stamp
    an identical string forever."""
    from coord.drive_queue import (
        MAX_BLOCKED_RESUMES,
        is_permanent_block_reason,
        is_test_stage_routing_dead_end_reason,
    )

    entries = [
        _blocked_entry(
            3600,
            position=3,
            last_reason=_TEST_ROUTING_REASON,
            resumes=MAX_BLOCKED_RESUMES,
        )
    ]
    plan = plan_tick(
        entries,
        board(),
        capacity=1,
        live_test_routing_clear={entry_key(REPO, 3600): True},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "oscillating"
    assert reconcile.updates.get("state") != STATE_WAITING
    assert str(MAX_BLOCKED_RESUMES) in reconcile.reason
    assert plan.launch is None

    noted_reason = reconcile.updates["last_reason"]
    # The original cause's markers must survive the note being appended —
    # otherwise the row falls out of BOTH classifications on the next tick.
    assert is_test_stage_routing_dead_end_reason(noted_reason)
    assert is_permanent_block_reason(noted_reason)
    assert "#1672" in noted_reason
    assert "#2019" in noted_reason

    # A second tick that sees the SAME already-noted reason, with nothing
    # new to say, must be a no-op rather than re-stamping an identical
    # string forever (the `reason == entry.last_reason` short-circuit).
    entries_again = [
        _blocked_entry(
            3600,
            position=3,
            last_reason=noted_reason,
            resumes=MAX_BLOCKED_RESUMES,
        )
    ]
    plan_again = plan_tick(
        entries_again,
        board(),
        capacity=1,
        live_test_routing_clear={entry_key(REPO, 3600): True},
    )
    assert plan_again.reconciles == ()
    assert plan_again.launch is None


def test_an_unconfirmed_test_state_reset_reason_keeps_the_dead_end_markers():
    """#3695 review round 2: when the self-clear's second half — clearing the
    assignment's own `test_state` — is not observed to land, the shell puts
    the row back to `blocked` carrying this text. Like the oscillating note
    above it must LAYER on the original cause: strip `(#1672)`/`(#2019)` and
    the next tick stops recognising the row as a Test-routing dead end (so it
    never retries the self-clear) and stops treating it as permanent at all.
    It must also say what was actually observed, so the audit trail and
    `status` never read as a recovery."""
    from coord.drive_queue import (
        is_permanent_block_reason,
        is_test_stage_routing_dead_end_reason,
        test_routing_recovery_unconfirmed_reason,
    )

    observed = "the reset raised OperationalError: database is locked"
    reason = test_routing_recovery_unconfirmed_reason(_TEST_ROUTING_REASON, observed)

    assert is_test_stage_routing_dead_end_reason(reason)
    assert is_permanent_block_reason(reason)
    assert "#1672" in reason and "#2019" in reason
    assert _TEST_ROUTING_REASON.split(" — ")[0] in reason
    assert observed in reason
    assert "NOT confirmed" in reason

    # Re-composing over an already-noted reason replaces the note instead of
    # growing the string forever (the `_strip_test_routing_probe_note` half
    # of the convention).
    again = test_routing_recovery_unconfirmed_reason(reason, observed)
    assert again == reason

    # With no original cause to layer onto, the note stands alone rather
    # than emitting a dangling separator.
    assert not test_routing_recovery_unconfirmed_reason("", observed).startswith(" —")


# ── #4117: board-doctor remedy for "newest review is request-changes, no
# newer work leg" ────────────────────────────────────────────────────────


def _assignment(
    *, assignment_type: str, dispatched_at: float, assignment_id: str,
    review_verdict: str | None = None, review_target: str | None = None,
):
    from coord.models import Assignment

    return Assignment(
        machine_name="m1",
        repo_name=REPO,
        issue_number=1650,
        issue_title="t",
        assignment_id=assignment_id,
        type=assignment_type,
        status="done",
        dispatched_at=dispatched_at,
        review_verdict=review_verdict,
        review_target=review_target,
    )


def test_review_fix_remedy_target_fires_when_newest_review_requests_changes():
    """#4117: the newest review for this issue recorded request-changes and
    no work-like leg has been dispatched since — the remedy is a fix off
    THAT review, named by its assignment id."""
    from coord.board_doctor_policy import review_fix_remedy_target
    from coord.models import Board

    work = _assignment(assignment_type="work", dispatched_at=NOW - 100, assignment_id="work1")
    review = _assignment(
        assignment_type="review", dispatched_at=NOW - 50, assignment_id="rev1",
        review_verdict="request-changes",
    )
    board = Board(completed=[work, review])
    assert review_fix_remedy_target(board, REPO, 1650) == "rev1"


def test_review_fix_remedy_target_is_none_once_a_newer_work_leg_exists():
    """A fix (or any other work-like leg) already followed the review — its
    OWN eventual review is the open question now, not this stale one."""
    from coord.board_doctor_policy import review_fix_remedy_target
    from coord.models import Board

    review = _assignment(
        assignment_type="review", dispatched_at=NOW - 50, assignment_id="rev1",
        review_verdict="request-changes",
    )
    fix = _assignment(assignment_type="work", dispatched_at=NOW - 10, assignment_id="fix1")
    board = Board(completed=[review, fix])
    assert review_fix_remedy_target(board, REPO, 1650) is None


def test_review_fix_remedy_target_is_none_when_the_newest_review_approved():
    """An ordinary approved review names no fix target at all."""
    from coord.board_doctor_policy import review_fix_remedy_target
    from coord.models import Board

    review = _assignment(
        assignment_type="review", dispatched_at=NOW - 50, assignment_id="rev1",
        review_verdict="approve",
    )
    board = Board(completed=[review])
    assert review_fix_remedy_target(board, REPO, 1650) is None


def test_review_fix_remedy_target_is_none_with_no_review_at_all():
    from coord.board_doctor_policy import review_fix_remedy_target
    from coord.models import Board

    work = _assignment(assignment_type="work", dispatched_at=NOW - 100, assignment_id="work1")
    board = Board(completed=[work])
    assert review_fix_remedy_target(board, REPO, 1650) is None


def test_review_fix_remedy_target_is_none_when_a_newer_review_has_no_verdict_yet():
    """#4117 review: an older review recorded request-changes, but a NEWER
    review for the same row has not posted a verdict at all yet — still
    running/pending, or a crashed leg whose verdict never propagated
    (quadraui#2873). The older request-changes verdict is not this row's
    newest word, so bouncing off it would race the in-flight review —
    `review_fix_remedy_target` must refuse rather than pick the stale
    verdicted review just because it is the newest VERDICTED one."""
    from coord.board_doctor_policy import review_fix_remedy_target
    from coord.models import Board

    stale_review = _assignment(
        assignment_type="review", dispatched_at=NOW - 50, assignment_id="rev1",
        review_verdict="request-changes",
    )
    in_flight_review = _assignment(
        assignment_type="review", dispatched_at=NOW - 10, assignment_id="rev2",
        review_verdict=None,
    )
    board = Board(completed=[stale_review, in_flight_review])
    assert review_fix_remedy_target(board, REPO, 1650) is None


def test_next_action_unperformed_is_the_mechanical_route_not_the_capacity_gated_one():
    """#4117 acceptance: the `CAUSE_NEXT_ACTION_UNPERFORMED` remedy
    (`_perform_next_action_unperformed`, which now picks `fix-from-review`
    over `restage(review)` when `review_fix_remedy_target` fires) is
    registered on the #3760 MECHANICAL route — never the #3769 investigate
    route `InvestigateCapacityGate` paces — so this remedy is never
    deferred by that gate."""
    from coord.board_doctor import CAUSE_NEXT_ACTION_UNPERFORMED, TIER_AUTO
    from coord.board_doctor_policy import (
        INVESTIGATE_CAUSES,
        _is_mechanical_route,
        policy_tier_of,
    )

    assert CAUSE_NEXT_ACTION_UNPERFORMED not in INVESTIGATE_CAUSES
    assert _is_mechanical_route(CAUSE_NEXT_ACTION_UNPERFORMED)
    assert policy_tier_of(CAUSE_NEXT_ACTION_UNPERFORMED) == TIER_AUTO


def _next_action_unperformed_row():
    from coord.board_doctor import CAUSE_NEXT_ACTION_UNPERFORMED, StuckRow

    return StuckRow(
        queue="drive-queue",
        key=f"{REPO}#1650",
        state="stuck",
        cause=CAUSE_NEXT_ACTION_UNPERFORMED,
        confidence="high",
        evidence=(f"cause={CAUSE_NEXT_ACTION_UNPERFORMED}",),
    )


def _wire_next_action_unperformed(monkeypatch, board, config, *, next_action) -> None:
    import coord.board_doctor_policy as policy

    monkeypatch.setattr(
        policy, "_resolve_board_and_config_for_mechanical_action",
        lambda *a, **k: (board, config),
    )
    monkeypatch.setattr(
        "coord.entry_truth.reconcile_entry",
        lambda *a, **k: SimpleNamespace(
            next_action=next_action, next_action_reason="review required but not approved",
        ),
    )


def test_perform_next_action_unperformed_dispatches_a_bounce_off_a_request_changes_review(
    monkeypatch,
):
    """#4117 acceptance: with a `request-changes` review as the newest
    review for this row and nothing else in flight,
    `_perform_next_action_unperformed` reaches `dispatch_sweep_action(
    "bounce", ...)` — the real production wiring, not just
    `review_fix_remedy_target` in isolation."""
    from coord.board_doctor_policy import AUTO_DISPATCHERS
    from coord.config import Config
    from coord.entry_truth import NEXT_ACTION_DISPATCH_REVIEW
    from coord.models import Board

    review = _assignment(
        assignment_type="review", dispatched_at=NOW - 50, assignment_id="rev1",
        review_verdict="request-changes",
    )
    board = Board(completed=[review])
    config = Config(repos=[], machines=[])
    _wire_next_action_unperformed(
        monkeypatch, board, config, next_action=NEXT_ACTION_DISPATCH_REVIEW,
    )
    monkeypatch.setattr("coord.drive.list_drive_sessions", list)

    bounce_calls: list[tuple] = []
    monkeypatch.setattr(
        "coord.board_doctor_policy.dispatch_sweep_action",
        lambda *a, **k: bounce_calls.append(a) or {"bounced": True},
    )

    from coord.board_doctor_policy import CAUSE_NEXT_ACTION_UNPERFORMED

    performed = AUTO_DISPATCHERS[CAUSE_NEXT_ACTION_UNPERFORMED](
        _next_action_unperformed_row(),
    )

    assert performed is True
    assert bounce_calls == [("bounce", REPO, 1650, "rev1", board, config)]


def test_perform_next_action_unperformed_refuses_to_bounce_onto_a_live_drive_session(
    monkeypatch,
):
    """#4117 review: a live `coord drive` session is already running
    against this row (the live-drive half `_in_flight_work_detail` checks
    that the predecessor `restage(review)` remedy was safe against, and
    this `fix-from-review` remedy was not) — the bounce must be refused,
    never dispatched out from under it."""
    from coord.board_doctor_policy import (
        AUTO_DISPATCHERS,
        CAUSE_NEXT_ACTION_UNPERFORMED,
    )
    from coord.config import Config
    from coord.entry_truth import NEXT_ACTION_DISPATCH_REVIEW
    from coord.models import Board

    review = _assignment(
        assignment_type="review", dispatched_at=NOW - 50, assignment_id="rev1",
        review_verdict="request-changes",
    )
    board = Board(completed=[review])
    config = Config(repos=[], machines=[])
    _wire_next_action_unperformed(
        monkeypatch, board, config, next_action=NEXT_ACTION_DISPATCH_REVIEW,
    )
    monkeypatch.setattr(
        "coord.drive.list_drive_sessions",
        lambda: [{"repo": REPO, "issue": 1650, "session_name": "drive-1650"}],
    )

    bounce_calls: list[tuple] = []
    monkeypatch.setattr(
        "coord.board_doctor_policy.dispatch_sweep_action",
        lambda *a, **k: bounce_calls.append(a) or {"bounced": True},
    )

    performed = AUTO_DISPATCHERS[CAUSE_NEXT_ACTION_UNPERFORMED](
        _next_action_unperformed_row(),
    )

    assert performed is False
    assert bounce_calls == []


# ── #4489/#4497: one-level-only branch stacking ─────────────────────────────


def _stack_facts(issue: int, **kw) -> StackPrereqFacts:
    base = dict(
        repo=REPO, issue=issue, branch=f"issue-{issue}-x", head_sha="deadbeef",
        pr_open=True, approved=True, already_stacked=False,
    )
    base.update(kw)
    return StackPrereqFacts(**base)


class TestUnmetHardAfterForStacking:
    def test_landed_dep_is_not_unmet(self) -> None:
        dep_key = entry_key(REPO, 1650)
        e = entry(1654, after=(dep_key,))
        states = {dep_key: STATE_DONE}
        b = board(merged=(1650,))
        assert unmet_hard_after_for_stacking(e, b, states) == []

    def test_still_running_dep_is_unmet(self) -> None:
        dep_key = entry_key(REPO, 1650)
        e = entry(1654, after=(dep_key,))
        states = {dep_key: STATE_RUNNING}
        assert unmet_hard_after_for_stacking(e, board(), states) == [dep_key]

    def test_release_gated_dep_counts_as_unmet_even_when_closed(self) -> None:
        """#4346: a release-gated dep (auto-filed BLOCKED_ON_UPSTREAM gap)
        that merely closed/merged is NOT actually satisfied — this helper
        must agree with `_resolve_prereqs`'s own `_release_gate_verdict`
        gate rather than treating the close alone as landed."""
        from unittest.mock import patch

        dep_key = entry_key(REPO, 1650)
        e = entry(1654, after=(dep_key,))
        states = {dep_key: STATE_DONE}
        b = board(merged=(1650,))
        with patch("coord.drive_queue.is_release_gated_upstream_gap", return_value=True):
            assert unmet_hard_after_for_stacking(e, b, states) == [dep_key]

    def test_multiple_edges_mixed(self) -> None:
        dep1 = entry_key(REPO, 1650)
        dep2 = entry_key(REPO, 1651)
        e = entry(1654, after=(dep1, dep2))
        states = {dep1: STATE_DONE, dep2: STATE_RUNNING}
        b = board(merged=(1650,))
        assert unmet_hard_after_for_stacking(e, b, states) == [dep2]


class TestResolvePrereqsStacking:
    def test_waiting_entry_with_one_stackable_prereq_launches(self) -> None:
        """#4497 end to end through `plan_tick`: a row whose ONLY unmet
        hard pre-req is itself in flight and approved launches THIS tick
        — unlike the pre-#4497 default of waiting for it to land — when
        the shell supplies a qualifying `StackPrereqFacts` for it."""
        dep_key = entry_key(REPO, 1650)
        entries = [
            entry(1654, position=0, after=(dep_key,)),
            entry(1650, position=1, state=STATE_BLOCKED),
        ]
        plan = plan_tick(
            entries, board(), capacity=2,
            stack_candidates={dep_key: _stack_facts(1650)},
        )
        assert plan.launch is not None
        assert plan.launch.issue == 1654

    def test_no_stack_candidates_keeps_pre_4497_behavior(self) -> None:
        """Regression test: with no `stack_candidates` at all (every repo
        that hasn't opted into `pipeline.stacking`), the SAME row stays
        `waiting` on its unmet pre-req exactly as before #4497."""
        dep_key = entry_key(REPO, 1650)
        entries = [
            entry(1654, position=0, after=(dep_key,)),
            entry(1650, position=1, state=STATE_BLOCKED),
        ]
        plan = plan_tick(entries, board(), capacity=2)
        assert plan.launch is None

    def test_two_unmet_prereqs_does_not_stack(self) -> None:
        """#4489's own scope: stacking only ever fires for exactly ONE
        outstanding edge — a row with two unmet pre-reqs keeps waiting for
        both, however qualified one of them is."""
        dep1 = entry_key(REPO, 1650)
        dep2 = entry_key(REPO, 1651)
        entries = [
            entry(1654, position=0, after=(dep1, dep2)),
            entry(1650, position=1, state=STATE_BLOCKED),
            entry(1651, position=2, state=STATE_BLOCKED),
        ]
        plan = plan_tick(
            entries, board(), capacity=3,
            stack_candidates={dep1: _stack_facts(1650)},
        )
        assert plan.launch is None

    def test_candidate_missing_approval_does_not_stack(self) -> None:
        dep_key = entry_key(REPO, 1650)
        entries = [
            entry(1654, position=0, after=(dep_key,)),
            entry(1650, position=1, state=STATE_BLOCKED),
        ]
        plan = plan_tick(
            entries, board(), capacity=2,
            stack_candidates={dep_key: _stack_facts(1650, approved=False)},
        )
        assert plan.launch is None

    def test_candidate_already_stacked_does_not_stack(self) -> None:
        """#4489's one-level-only guard: never chain onto a parent that is
        itself stacked on another parent."""
        dep_key = entry_key(REPO, 1650)
        entries = [
            entry(1654, position=0, after=(dep_key,)),
            entry(1650, position=1, state=STATE_BLOCKED),
        ]
        plan = plan_tick(
            entries, board(), capacity=2,
            stack_candidates={dep_key: _stack_facts(1650, already_stacked=True)},
        )
        assert plan.launch is None


# ── #4554 review: decide()-level proof for `add`'s two resume shapes ───────
#
# `existing_pr_add_resume_note` predicts what the NEXT dispatch does once
# `add` queues a row over a matched PR — "fix it forward" for red CI,
# `coord merge --only` for an all-green, gate-clear PR. Every test above
# that exercises those predictions only asserts on the CLI's own echoed
# text (`tests/test_cli_drive_queue.py`) or the note string in isolation
# — never on `coord.drive.decide` given the board state a re-added row
# would actually see. These run the real `coord.drive_state.project` ->
# `coord.drive.decide` pipeline over a payload carrying the prior
# work/test/review rows, confirming the fact the resume note's whole
# safety claim rests on: `decide()` resumes on the SAME `work_aid` —
# never a fresh Work leg — and drives straight toward a fix or a merge.


def _drive_decide_config():
    from coord.config import Config
    from coord.models import Machine, Repo

    return Config(
        repos=[
            Repo(
                name=REPO,
                github="john/claude-coordinator",
                default_branch="main",
                test_command="pytest -q",
            )
        ],
        machines=[Machine(name="precision", host="precision", repos=[REPO])],
    )


def test_decide_on_a_red_pr_payload_resumes_toward_a_fix_never_a_fresh_work_leg():
    """The red-CI shape `existing_pr_add_resume_note` describes: the board
    already carries a `done` work row whose Test stage came back `failed`
    (the red check(s) the matched PR carried when `add` resumed onto it).
    `decide()`'s first action on that exact state must move this row
    toward a fix — never dispatch a brand-new Work leg over the existing
    branch, which is exactly the #2377/#4554 clobber the board-work-row
    check in `coord.commands.drive_queue.drive_queue_add` guards against."""
    from coord.drive import DriveCounters, DriveOptions, decide
    from coord.drive_state import project
    from tests.test_drive import FakeVerifier

    payload = {
        "assignments": [
            {
                "repo_name": REPO,
                "issue_number": 2283,
                "type": "work",
                "status": "done",
                "assignment_id": "w1",
                "branch": "test-author-ms-65-slice-2283",
                "test_state": "failed",
                "test_reason": "3 failed",
                "dispatched_at": 100.0,
            },
        ],
    }
    state = project(payload, REPO, 2283, _drive_decide_config())
    # The resume note's whole "safe to resume" claim rests on this.
    assert state.work_aid == "w1"

    action = decide(
        state, DriveOptions(machine="precision"), DriveCounters(),
        FakeVerifier(), machine="precision",
    )

    assert not action.is_exit
    assert action.command and action.command[0] in ("diagnose", "fix")


def test_decide_on_a_green_gate_clear_pr_payload_merges_first():
    """The fully-green shape: Test passed AND Review approved. The resume
    note claims `add` "queues the row straight onto the Merge stage" and
    "the next dispatch runs `coord merge --only` itself" — true only if
    `decide()`'s FIRST action on this exact payload really is a merge
    dispatch, not a wait or a fresh Work leg."""
    from coord.drive import DriveCounters, DriveOptions, decide
    from coord.drive_state import project
    from tests.test_drive import FakeVerifier

    payload = {
        "assignments": [
            {
                "repo_name": REPO,
                "issue_number": 1753,
                "type": "work",
                "status": "done",
                "assignment_id": "w1",
                "branch": "issue-1753-some-fix",
                "test_state": "passed",
                "dispatched_at": 100.0,
            },
            {
                "repo_name": REPO,
                "issue_number": 1753,
                "type": "review",
                "status": "done",
                "assignment_id": "r1",
                "review_of_assignment_id": "w1",
                "review_verdict": "approve",
                "dispatched_at": 150.0,
            },
        ],
    }
    state = project(payload, REPO, 1753, _drive_decide_config())
    assert state.work_aid == "w1"

    action = decide(
        state, DriveOptions(machine="precision"), DriveCounters(),
        FakeVerifier(), machine="precision",
    )

    assert action.command == ("merge", "--only", "w1", "--method", "rebase")


# ── #4564: name a roll-pending hold that has gone on too long ──────────────


class TestRunningEntryKeys:
    def test_names_only_the_running_rows_sorted(self) -> None:
        running_a = entry(1700, state=STATE_RUNNING)
        running_b = entry(1699, state=STATE_RUNNING)
        waiting = entry(1701, state=STATE_WAITING)
        assert running_entry_keys([running_a, running_b, waiting]) == (
            entry_key(REPO, 1699), entry_key(REPO, 1700),
        )

    def test_empty_with_nothing_running(self) -> None:
        assert running_entry_keys([entry(1700, state=STATE_WAITING)]) == ()


class TestDescribeRollPendingHold:
    def test_below_threshold_returns_none(self) -> None:
        assert describe_roll_pending_hold(
            "roll pending: v0.5.1011 (nightly-window)",
            age_seconds=ROLL_PENDING_HOLD_ALERT_AFTER_SECONDS - 1.0,
            holders=(entry_key(REPO, 1650),),
        ) is None

    def test_past_threshold_names_the_version_holders_and_duration(self) -> None:
        line = describe_roll_pending_hold(
            "roll pending: v0.5.1011 (nightly-window)",
            age_seconds=3653.0,
            holders=("vimcode#2366", "claude-coordinator#9001"),
        )
        assert line is not None
        assert line.startswith("launch held: ")
        assert "roll pending: v0.5.1011 (nightly-window)" in line
        assert "vimcode#2366" in line
        assert "claude-coordinator#9001" in line
        assert "held for" in line

    def test_at_the_threshold_exactly_is_past_it(self) -> None:
        """The boundary reads as "held long enough", not "not quite yet" —
        `age_seconds >= threshold_seconds` is the incident's own 900s line,
        not 900.0001s."""
        line = describe_roll_pending_hold(
            "roll pending: v0.5.1",
            age_seconds=ROLL_PENDING_HOLD_ALERT_AFTER_SECONDS,
            holders=(),
        )
        assert line is not None

    def test_no_holders_names_that_explicitly(self) -> None:
        line = describe_roll_pending_hold(
            "roll pending: v0.5.1", age_seconds=3653.0, holders=(),
        )
        assert line is not None
        assert "nothing currently occupying a slot" in line

    def test_custom_threshold_is_honoured(self) -> None:
        assert describe_roll_pending_hold(
            "roll pending: v0.5.1", age_seconds=30.0, holders=(),
            threshold_seconds=10.0,
        ) is not None


class TestPlanTickRollPendingHoldAlert:
    """#4564: `plan_tick` itself raises the SAME alert `coord drive-queue
    status` renders, once a roll-pending hold crosses the #4564 threshold —
    the exact shape the 2026 incident lacked: `v0.5.1011 nightly-window`
    held launch for 3653s/19 ticks with `TickPlan.alert` staying `None` the
    entire time."""

    def test_a_fresh_hold_raises_no_alert(self) -> None:
        running = entry(1650, state=STATE_RUNNING)
        b = board(open_=(1650,), sessions=(1650,))

        plan = plan_tick(
            [running], b, capacity=5, now=NOW,
            roll_pending_reason="roll pending: v9.9.9",
            roll_pending_set_at=NOW - 10.0,
        )
        assert plan.alert is None
        assert plan.roll_pending_holders == (entry_key(REPO, 1650),)

    def test_a_hold_past_the_threshold_raises_a_named_alert(self) -> None:
        running = entry(1650, state=STATE_RUNNING)
        b = board(open_=(1650,), sessions=(1650,))

        plan = plan_tick(
            [running], b, capacity=5, now=NOW,
            roll_pending_reason="roll pending: v9.9.9",
            roll_pending_set_at=NOW - ROLL_PENDING_HOLD_ALERT_AFTER_SECONDS - 1.0,
        )
        assert plan.alert is not None
        assert "launch held" in plan.alert.reason
        assert entry_key(REPO, 1650) in plan.alert.reason
        # #4564: never the benign no-remedy sentinel — this alert means the
        # opposite of "nothing actually broken".
        assert not is_benign_queue_alert_command(plan.alert.command)

    def test_no_roll_pending_set_at_never_alerts_even_past_what_would_be_the_threshold(
        self,
    ) -> None:
        """Backward compatibility (#4564): a caller that never learned about
        `roll_pending_set_at` (passes nothing, the pre-#4564 default) gets
        the exact pre-#4564 behaviour — reconcile, launch nothing, no
        alert — never a crash and never a surprise new alert it did not ask
        for."""
        running = entry(1650, state=STATE_RUNNING)
        b = board(open_=(1650,), sessions=(1650,))

        plan = plan_tick(
            [running], b, capacity=5, now=NOW,
            roll_pending_reason="roll pending: v9.9.9",
        )
        assert plan.alert is None


class TestDescribeRollPendingExpiry:
    def test_names_the_holders_and_the_target_version(self) -> None:
        pending = RollPending(
            target_version="0.5.1011", set_at=NOW - 3653.0, reason="nightly-window",
            deferrals=19,
        )
        reason = describe_roll_pending_expiry(
            pending, now=NOW, holders=("vimcode#2366", "claude-coordinator#9001"),
        )
        assert "0.5.1011" in reason
        assert "vimcode#2366" in reason
        assert "claude-coordinator#9001" in reason
        assert "19" in reason
        assert "expired" in reason

    def test_no_holders_names_that_explicitly(self) -> None:
        pending = RollPending(target_version="0.5.1011", set_at=NOW - 10.0)
        reason = describe_roll_pending_expiry(pending, now=NOW, holders=())
        assert "nothing currently occupying a slot" in reason

    def test_version_skew_is_appended_when_given(self) -> None:
        pending = RollPending(target_version="0.5.1011", set_at=NOW - 10.0)
        reason = describe_roll_pending_expiry(
            pending, now=NOW, holders=(),
            version_skew="last observed on v0.5.1001, target v0.5.1011",
        )
        assert "last observed on v0.5.1001, target v0.5.1011" in reason

    def test_version_skew_omitted_when_empty(self) -> None:
        pending = RollPending(target_version="0.5.1011", set_at=NOW - 10.0)
        reason = describe_roll_pending_expiry(
            pending, now=NOW, holders=(), version_skew="",
        )
        assert "; " not in reason
