"""Black-box coverage for #2268's board-doctor policy (Phases 2 and 3).

Drives the real, externally-observable seams: :func:`policy_tier_of` against
:data:`coord.board_doctor_policy.ALLOWLIST`, and
:func:`escalation_alert_dispatcher` against the real `drive_escalations`
table via :mod:`coord.state` — the same pattern `tests/test_board_doctor.py`
uses for the harness it plugs into.
"""

from __future__ import annotations

import pytest

import coord.board_doctor_policy as board_doctor_policy
import coord.commands._common as common
from coord import queue_diagnose, state
from coord.board_doctor import (
    ALERT_SKIPPED,
    CAUSE_AFTER_PREREQS_LANDED,
    CAUSE_BASELINE_RED,
    CAUSE_BLOCKED_ON_PREREQ,
    CAUSE_CEILING_BLOCKED_MERGEABLE,
    CAUSE_CONFLICT_FIX_HEAD_UNMOVED,
    CAUSE_LATCH_STALE_MERGEABLE,
    CAUSE_MERGE_PENDING_STUCK,
    CAUSE_RESUME_CAP_STALE,
    CAUSE_SIZE_TRIAGE_PROCEEDED,
    CAUSE_SMOKE_NO_VERDICT,
    CAUSE_SMOKE_TIMEOUT_GREEN,
    CAUSE_STRANDED_PREREQ,
    CAUSE_TEST_FAILED,
    CAUSE_TEST_FAILED_AT_CEILING,
    CONVERGENCE_LIMIT,
    MERGE_PENDING_STALE_AFTER_SECONDS,
    TIER_ALERT,
    TIER_AUTO,
    TRIAGE_BUCKET_EVIDENCE_PREFIX,
    StuckRow,
    _confirm_merge_pending_stuck,
    _reclassify_after_prereqs_landed,
    _reclassify_blocked_on_prereq,
    _reclassify_no_pr_in_flight,
    _reclassify_size_triage_proceeded,
    _reclassify_stale_latch,
    _reclassify_test_failed,
    after_prereqs_landed_for_entry,
    blocked_on_prereq_dep_for_entry,
    latest_work_like_assignment_any_status,
    leg_died_of_agent_restart,
    merge_queue_rows,
    size_triage_proceeded_for_entry,
    sweep,
)
from coord.board_doctor_permissions import SweepPermissionError
from coord.board_doctor_policy import (
    ALLOWLIST,
    AUTO_DISPATCHERS,
    CAUSE_CI_TRIAGE_MECHANICAL,
    CEILING_SINGLE_CHECK_FIX_EVENT,
    CONVERGENCE_BYPASS_DISPATCHERS,
    INVESTIGATE_CAUSES,
    _ceiling_infra_restart_bypass,
    _ci_infra_rerun_counter_key,
    _ci_red_convergence_bypass,
    _ci_red_infra_rerun_bypass,
    _ci_red_mechanic_bypass,
    _clear_stale_latch,
    _dispatch_conflict_fix,
    _fixit_rebudget_eligible,
    _fixit_rebudget_environmental,
    _investigate,
    _merge_pending_stuck_row,
    _reconcile_merged_row,
    _redispatch_head_unmoved_conflict_fix,
    _register_auto_action,
    _requeue_after_prereqs_landed,
    _requeue_ceiling_blocked_mergeable,
    _requeue_never_dispatched,
    _requeue_resume_cap_stale,
    _requeue_size_triage_proceeded,
    _row_triage_bucket,
    _single_check_evidence_fix_bypass,
    dismiss_resolved_escalation,
    escalation_alert_dispatcher,
    make_investigate_capacity_check,
    policy_tier_of,
    write_drive_escalation,
)
from coord.ci_store import CheckRun, CIFailureDetail, JobRun
from coord.config import Config
from coord.drive_queue import (
    Blocked,
    Reconcile,
    TickPlan,
    branch_specific_test_failures,
    ceiling_block_failure_edges,
    parse_key,
)
from coord.models import Assignment, Board, Machine, Repo

_IN_FLIGHT_DETAIL = (
    "acme/widgets#40 already has a running or pending assignment — a "
    "fix-it leg is already in flight, not dispatching a second one"
)
_UNPINNABLE_DETAIL = (
    "acme/widgets#40 fix-it leg dispatch could not be confirmed started — "
    "no capable machine, an unreachable agent, or a declined dispatch"
)


@pytest.fixture(autouse=True)
def _no_drive_sessions(monkeypatch) -> None:
    # `_investigate_in_flight_count` (shared by the finisher tier's own
    # capacity check via `_at_repo_capacity`, #3837) also checks live
    # `coord drive` tmux sessions — keep that hermetic across this whole
    # module rather than in each capacity-check test class individually.
    monkeypatch.setattr("coord.drive.list_drive_sessions", lambda *a, **k: [])


def _row(
    key: str,
    cause: str,
    queue: str = "drive-queue",
    evidence: tuple[str, ...] = (),
    *,
    fresh: bool = True,
    confidence: str = queue_diagnose.CONFIDENCE_HIGH,
) -> StuckRow:
    return StuckRow(
        queue=queue,
        key=key,
        state="stuck",
        cause=cause,
        confidence=confidence,
        evidence=evidence or (f"cause={cause}",),
        fresh=fresh,
    )


def test_parse_row_key_is_the_one_shared_parser() -> None:
    # #3807: this module's private row-key splitter must be the same
    # function as coord.drive_queue.parse_key, not a second
    # implementation that happens to agree with it today.
    assert board_doctor_policy._parse_row_key is parse_key


class TestPolicyTierOf:
    def test_allowlist_holds_exactly_the_3760_entries(self) -> None:
        # No cause is pre-approved for auto-action without a reviewed,
        # known-safe fix behind it. #3760 names three: a
        # ceiling-blocked-but-mergeable row gets a fresh fix-round budget,
        # a row whose PR already merged gets reconciled, and a row whose
        # smoke leg produced no parseable verdict gets its Test verdict
        # cleared so it re-dispatches (Action 5, #2244). #3874 adds a
        # fourth: a row that was never dispatched at all gets requeued, the
        # mechanical equivalent of the operator remove+add that shape
        # otherwise needs. #3887 adds three more mechanical queue repairs,
        # each applied via the SAME #3881 investigator wrapper a
        # human-attended session would use. #3901 (#3887 case 4's
        # remainder) adds an eighth: a frozen blocked/parked row whose
        # `--after` prereqs have since landed gets the SAME requeue. Every
        # other cause stays alert-tier. #3918 adds a ninth: a diagnosed
        # merge-conflict gets the ordinary mechanical conflict-fix leg
        # dispatched directly, moved off the investigate tier so it never
        # competes with every other alert-eligible cause for that tier's
        # shared per-repo fix-it-leg budget. #3929 adds three more: a
        # confirmed-stale review/test gets a fresh restage (never the
        # generic fix-it leg, which cannot repair staleness by editing
        # code), and a never-attempted-but-otherwise-clear merge row
        # reuses the SAME "merge" action `CAUSE_MERGE_PENDING_STUCK`
        # already does. #3944 adds a thirteenth: a `waiting` row stranded
        # on an open, unqueued `after=` pre-req gets the pre-req enqueued.
        # #4045 adds a fourteenth: a row whose live gates already name a
        # dispatchable `next_action` that nothing has performed gets that
        # action re-derived fresh and performed directly. #4269 adds a
        # fifteenth: a `blocked` row the drive itself already diagnosed as
        # the #1526 review/merge-gate divergence reuses the SAME "merge"
        # action `CAUSE_MERGE_PENDING_STUCK` already does. #4301 adds a
        # sixteenth: a fix-round-ceiling row whose only red is a low-load
        # smoke timeout on a PR-CI-green branch is requeued at position 0.
        # #4310 adds a seventeenth: a `blocked` row stuck behind its own
        # stale resume-ceiling note while its `after=` graph now reads
        # entirely healthy gets the SAME requeue. #4483 adds an eighteenth:
        # a `blocked` row the drive itself already gave up on after
        # exhausting its whole `--max-merge-attempts` budget against CI
        # that was still genuinely running reuses the SAME "merge" action
        # `CAUSE_MERGE_GATE_DISAGREEMENT` already does. #4509 adds a
        # nineteenth: a `parked` row whose size-triage-pending refusal has
        # since been posted a verdict reuses the SAME requeue
        # `CAUSE_AFTER_PREREQS_LANDED`/`CAUSE_RESUME_CAP_STALE` already do.
        assert ALLOWLIST == {
            CAUSE_CEILING_BLOCKED_MERGEABLE: "drive_queue_requeue",
            queue_diagnose.CAUSE_PR_MERGED: "mark_done",
            CAUSE_SMOKE_NO_VERDICT: "smoke_requeue",
            queue_diagnose.CAUSE_NEVER_DISPATCHED: "drive_queue_requeue",
            CAUSE_SMOKE_TIMEOUT_GREEN: "drive_queue_requeue",
            CAUSE_LATCH_STALE_MERGEABLE: "clear_latch",
            CAUSE_MERGE_PENDING_STUCK: "merge",
            CAUSE_CONFLICT_FIX_HEAD_UNMOVED: "conflict_fix_redispatch",
            CAUSE_AFTER_PREREQS_LANDED: "drive_queue_requeue",
            queue_diagnose.CAUSE_MERGE_CONFLICT: "conflict_fix_dispatch",
            queue_diagnose.CAUSE_REVIEW_STALE: "restage",
            queue_diagnose.CAUSE_TEST_STALE: "restage",
            board_doctor_policy.CAUSE_MERGE_NEVER_ATTEMPTED: "merge",
            CAUSE_STRANDED_PREREQ: "drive_queue_add",
            board_doctor_policy.CAUSE_NEXT_ACTION_UNPERFORMED: "restage",
            board_doctor_policy.CAUSE_MERGE_GATE_DISAGREEMENT: "merge",
            board_doctor_policy.CAUSE_MERGE_ATTEMPTS_EXHAUSTED: "merge",
            CAUSE_RESUME_CAP_STALE: "drive_queue_requeue",
            CAUSE_SIZE_TRIAGE_PROCEEDED: "drive_queue_requeue",
        }

    def test_every_other_cause_is_alert_tier_today(self) -> None:
        # Causes with no safe mechanical fix AND no investigate-tier
        # dispatcher registered (#3769): "nothing actually wrong" states
        # (nothing-blocking, ci-green), a whole-repo condition no single
        # row can fix (baseline-red), and a genuinely unknown, never-
        # registered string. These must never collide with a real
        # queue_diagnose.CAUSE_* value — that would make this test
        # vacuous the moment the real cause gets routed to a tier.
        for cause in (
            "not-a-real-cause",
            "also-not-a-real-cause",
            queue_diagnose.CAUSE_NOTHING_BLOCKING,
            queue_diagnose.CAUSE_CI_GREEN,
            CAUSE_BASELINE_RED,
            # #3979: a terminal park has no external verdict to resume it,
            # so it must never auto-dispatch or compete for the shared
            # investigate-tier budget — see TestAlertResolutionTerminalPark
            # below for the alert text itself. `CAUSE_NEEDS_DECOMPOSITION`
            # is NOT in this tuple: it routes through its own
            # `DECOMPOSITION_CAUSES` act tier (a mechanically-gated split
            # filing, not a fix-it leg) — see `TestNeedsDecomposition
            # RoutesToTheActTier`/`TestNeedsDecompositionLegDispatcher` in
            # `tests/test_board_doctor.py`.
            queue_diagnose.CAUSE_PREMISE_REFUSAL,
            queue_diagnose.CAUSE_UPSTREAM_GAP_PARK,
        ):
            assert cause not in ALLOWLIST
            assert cause not in INVESTIGATE_CAUSES
            assert policy_tier_of(cause) == TIER_ALERT

    def test_needs_decomposition_is_auto_tier_via_the_decomposition_act_tier(
        self,
    ) -> None:
        """#3986: NOT the #3760 mechanical allowlist and NOT the #3769
        investigate tier — its own, separately-gated `DECOMPOSITION_CAUSES`
        route (see `policy_tier_of`'s own docstring)."""
        from coord.board_doctor_policy import DECOMPOSITION_CAUSES

        assert queue_diagnose.CAUSE_NEEDS_DECOMPOSITION not in ALLOWLIST
        assert queue_diagnose.CAUSE_NEEDS_DECOMPOSITION not in INVESTIGATE_CAUSES
        assert queue_diagnose.CAUSE_NEEDS_DECOMPOSITION in DECOMPOSITION_CAUSES
        assert policy_tier_of(queue_diagnose.CAUSE_NEEDS_DECOMPOSITION) == TIER_AUTO

    def test_registered_3760_causes_are_auto_tier(self) -> None:
        assert policy_tier_of(CAUSE_CEILING_BLOCKED_MERGEABLE) == TIER_AUTO
        assert policy_tier_of(queue_diagnose.CAUSE_PR_MERGED) == TIER_AUTO
        assert policy_tier_of(queue_diagnose.CAUSE_NEVER_DISPATCHED) == TIER_AUTO
        assert policy_tier_of(CAUSE_AFTER_PREREQS_LANDED) == TIER_AUTO
        assert policy_tier_of(CAUSE_RESUME_CAP_STALE) == TIER_AUTO
        assert policy_tier_of(CAUSE_SIZE_TRIAGE_PROCEEDED) == TIER_AUTO

    def test_investigate_eligible_causes_are_auto_tier_via_fixit_leg(self) -> None:
        # #3769: a cause with no safe mechanical fix still reaches
        # TIER_AUTO once it is routed to the investigate tier — it lands in
        # AUTO_DISPATCHERS (what the cause -> TIER_AUTO check actually
        # reads) but never in ALLOWLIST, which stays reserved for fixes
        # that touch the queue row itself (#3760).
        # #3918: CAUSE_MERGE_CONFLICT moved OFF this tier onto the
        # mechanical ALLOWLIST (`conflict_fix_dispatch`) — see
        # test_allowlist_holds_exactly_the_3760_entries.
        assert INVESTIGATE_CAUSES == {
            queue_diagnose.CAUSE_PR_CLOSED,
            queue_diagnose.CAUSE_DEAD_LEG,
            queue_diagnose.CAUSE_NO_PR,
            queue_diagnose.CAUSE_CI_RED,
            # #3882: a `ci-red` row whose own branch Test verdict already
            # read green — the merged-tree-only failure shape.
            queue_diagnose.CAUSE_INTEGRATION_RED,
            queue_diagnose.CAUSE_CI_PENDING,
            queue_diagnose.CAUSE_GATE_BLOCKED,
            queue_diagnose.CAUSE_AGENT_UNREACHABLE,
            queue_diagnose.CAUSE_UNKNOWN,
            # A row whose failing Test leg's own evidence names a real,
            # branch-specific failure — see
            # `coord.board_doctor._reclassify_test_failed`.
            CAUSE_TEST_FAILED,
            # The same evidence, but also at the #2972 fix-round ceiling.
            CAUSE_TEST_FAILED_AT_CEILING,
        }
        for cause in INVESTIGATE_CAUSES:
            assert policy_tier_of(cause) == TIER_AUTO
            assert cause in AUTO_DISPATCHERS
            assert cause not in ALLOWLIST

    def test_a_future_allowlist_entry_would_be_honored(self, monkeypatch) -> None:
        # Pins the seam itself, not a specific entry: if a cause is ever
        # registered for a real safe-tier action, policy_tier_of must
        # actually read the mappings rather than hardcoding "always alert".
        monkeypatch.setitem(ALLOWLIST, "probe_only_cause", "drive_queue_add")
        monkeypatch.setitem(AUTO_DISPATCHERS, "probe_only_cause", lambda row: True)
        assert policy_tier_of("probe_only_cause") == TIER_AUTO

    def test_allowlist_entry_without_a_dispatcher_stays_alert_tier(self, monkeypatch) -> None:
        # An allowlist entry with no real dispatcher behind it must never
        # silently promote to auto-tier — that would suppress the alert
        # while doing nothing.
        monkeypatch.setitem(ALLOWLIST, "probe_only_cause", "drive_queue_add")
        assert "probe_only_cause" not in AUTO_DISPATCHERS
        assert policy_tier_of("probe_only_cause") == TIER_ALERT

    def test_an_allowlist_entry_naming_an_unsafe_action_stays_alert_tier(
        self, monkeypatch
    ) -> None:
        # Guards against a future bug that assigns into ALLOWLIST /
        # AUTO_DISPATCHERS directly, bypassing _register_auto_action: an
        # entry naming an action outside SAFE_TIER_ACTIONS must not promote
        # to auto-tier even though both mappings "agree".
        monkeypatch.setitem(ALLOWLIST, "probe_only_cause", "force_merge")
        monkeypatch.setitem(AUTO_DISPATCHERS, "probe_only_cause", lambda row: True)
        assert policy_tier_of("probe_only_cause") == TIER_ALERT


class TestRegisterAutoAction:
    def test_registers_a_safe_tier_action_in_both_mappings(self, monkeypatch) -> None:
        calls: list[StuckRow] = []
        # Claim both keys through monkeypatch first — they are absent, so
        # its undo DELETES them — then let the real _register_auto_action
        # overwrite both. Same teardown as every neighbouring test, with no
        # hand-rolled finally block.
        monkeypatch.setitem(ALLOWLIST, "probe_only_cause", "unregistered")
        monkeypatch.setitem(AUTO_DISPATCHERS, "probe_only_cause", lambda row: None)

        _register_auto_action("probe_only_cause", "drive_queue_add", calls.append)

        assert ALLOWLIST["probe_only_cause"] == "drive_queue_add"
        assert policy_tier_of("probe_only_cause") == TIER_AUTO

        row = _row("acme/widgets#1", "probe_only_cause")
        AUTO_DISPATCHERS["probe_only_cause"](row)
        assert calls == [row]

    def test_refuses_to_register_an_action_outside_the_safe_tier(self) -> None:
        with pytest.raises(SweepPermissionError, match="force_merge"):
            _register_auto_action("probe_only_cause", "force_merge", lambda row: None)

        assert "probe_only_cause" not in ALLOWLIST
        assert "probe_only_cause" not in AUTO_DISPATCHERS


class TestEscalationAlertDispatcher:
    def test_drive_queue_row_files_a_real_escalation(self) -> None:
        row = _row("acme/widgets#1762", "merge_conflict")

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 1762)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"
        assert escalation["proposed_command"] == "coord status"
        assert "merge_conflict" in escalation["reason"]
        assert "acme/widgets#1762" in escalation["reason"]
        assert "cause=merge_conflict" in escalation["gate_readings"]

    def test_merge_queue_row_parses_the_same_repo_hash_issue_key(self) -> None:
        row = _row("acme/widgets#99", "gate_blocked", queue="merge-queue")

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 99)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:merge-queue"

    def test_renewing_the_same_cause_preserves_created_at(self) -> None:
        row = _row("acme/widgets#5", "ci_red")

        escalation_alert_dispatcher(row)
        first = state.get_drive_escalation("acme/widgets", 5)
        assert first is not None

        assert escalation_alert_dispatcher(row) is True
        second = state.get_drive_escalation("acme/widgets", 5)
        assert second is not None
        assert second["created_at"] == first["created_at"]

    def test_unparseable_key_does_not_raise(self) -> None:
        row = _row("no-hash-separator", "ci_red")

        # Must not raise — a malformed key is a dropped alert, not a crash.
        assert escalation_alert_dispatcher(row) is False

        assert state.list_drive_escalations() == []

    def test_empty_repo_name_is_rejected_without_writing(self) -> None:
        # A key like "#12" rpartitions to an empty repo_name — must not
        # write an escalation keyed on an empty repo.
        row = _row("#12", "ci_red")

        assert escalation_alert_dispatcher(row) is False

        assert state.list_drive_escalations() == []

    def test_negative_issue_number_is_rejected_without_writing(self) -> None:
        # #3807: a key like "repo#-5" must parse the same way everywhere —
        # the shared parser (coord.drive_queue.parse_key) requires a bare
        # digit string after the last "#", so a leading "-" is rejected
        # here exactly as it is by dismiss_resolved_escalation, instead of
        # one accepting it via int() and the other rejecting it.
        row = _row("acme/widgets#-5", "ci_red")

        assert escalation_alert_dispatcher(row) is False

        assert state.list_drive_escalations() == []

    def test_a_more_specific_existing_escalation_is_left_untouched(self) -> None:
        # A differently-staged escalation (e.g. filed by plan.blocked)
        # already covers this issue — the generic board-doctor alert must
        # not clobber its reason with "coord status".
        state.record_drive_escalation(
            "acme/widgets",
            7,
            stage="plan.blocked",
            reason="blocked on a human decision",
            gate_readings="",
            proposed_command="coord approve 7",
        )
        row = _row("acme/widgets#7", "ci_red")

        # Reported as skipped, NOT delivered: nothing board-doctor filed,
        # so `sweep` must not mark the row escalated and suppress the
        # alert forever — the covering escalation can be dismissed by its
        # own writer at any time.
        assert escalation_alert_dispatcher(row) == ALERT_SKIPPED

        escalation = state.get_drive_escalation("acme/widgets", 7)
        assert escalation is not None
        assert escalation["stage"] == "plan.blocked"
        assert escalation["reason"] == "blocked on a human decision"

    def test_the_alert_is_filed_once_a_covering_escalation_is_dismissed(self) -> None:
        state.record_drive_escalation(
            "acme/widgets",
            11,
            stage="plan.blocked",
            reason="blocked on a human decision",
            gate_readings="",
            proposed_command="coord approve 11",
        )
        row = _row("acme/widgets#11", "ci_red")
        assert escalation_alert_dispatcher(row) == ALERT_SKIPPED

        state.dismiss_drive_escalation("acme/widgets", 11)

        assert escalation_alert_dispatcher(row) is True
        escalation = state.get_drive_escalation("acme/widgets", 11)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"

    def test_a_relaunch_shaped_covering_escalation_is_overridden_by_fresh_ci_red_evidence(
        self,
    ) -> None:
        # #3999: the covering escalation's own remedy is a full `remove` +
        # `add` relaunch — the exact two-command string
        # `coord.commands.drive_queue._requeue_command` builds, and
        # exactly the dead end `coord drive-queue add` itself refuses
        # while the PR's checks are red. This row's fresh
        # CAUSE_INTEGRATION_RED evidence proves checks are red RIGHT NOW,
        # so that remedy is refused by current state and must not be left
        # standing as "cover" forever.
        state.record_drive_escalation(
            "acme/widgets",
            2347,
            stage="work",
            reason="per-leg spend ceiling breached",
            gate_readings="",
            proposed_command=(
                "coord drive-queue remove acme/widgets 2347 && "
                "coord drive-queue add acme/widgets 2347"
            ),
        )
        row = _row(
            "acme/widgets#2347",
            queue_diagnose.CAUSE_INTEGRATION_RED,
            evidence=("gh pr checks: failing — Wire types staleness",),
            fresh=True,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
        )

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 2347)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"
        assert "integration-red" in escalation["reason"]
        assert "Wire types staleness" in escalation["gate_readings"]

    def test_a_remove_only_covering_escalation_is_never_treated_as_refused(
        self,
    ) -> None:
        # #3999 blocking finding: `coord drive-queue remove <repo> <issue>`
        # ALONE (no paired `add`) — the shape
        # `coord.review.needs_redesign_escalation` actually writes for a
        # needs-redesign park — always succeeds regardless of check
        # state; only the `add` half of a full relaunch is ever refused
        # by `existing_pr_relaunch_remedy`. A remove-only remedy must
        # therefore never be second-guessed here, no matter how fresh or
        # check-shaped this row's own evidence is — overriding it would
        # destroy the needs-redesign record for a "fix" that was never
        # actually refused.
        state.record_drive_escalation(
            "acme/widgets",
            2350,
            stage="needs-redesign",
            reason="needs-redesign: hit the same mechanical gate 3 times",
            gate_readings="",
            proposed_command="coord drive-queue remove acme/widgets 2350",
        )
        row = _row(
            "acme/widgets#2350",
            queue_diagnose.CAUSE_INTEGRATION_RED,
            evidence=("gh pr checks: failing — Wire types staleness",),
            fresh=True,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
        )

        assert escalation_alert_dispatcher(row) == ALERT_SKIPPED

        escalation = state.get_drive_escalation("acme/widgets", 2350)
        assert escalation is not None
        assert escalation["stage"] == "needs-redesign"
        assert escalation["proposed_command"] == "coord drive-queue remove acme/widgets 2350"

    def test_a_non_relaunch_shaped_covering_escalation_is_still_left_untouched(
        self,
    ) -> None:
        # The override is narrow: a covering escalation whose remedy is
        # NOT a relaunch (nothing to do with checks being red) must not be
        # second-guessed just because this row also happens to read
        # CAUSE_INTEGRATION_RED — e.g. a spend-ceiling kill's own
        # "acknowledge the cost and retry" remedy is orthogonal to whether
        # the PR's checks are currently red.
        state.record_drive_escalation(
            "acme/widgets",
            2348,
            stage="work",
            reason="per-leg spend ceiling breached",
            gate_readings="",
            proposed_command="coord retry aid-1 --acknowledge-cost",
        )
        row = _row(
            "acme/widgets#2348",
            queue_diagnose.CAUSE_INTEGRATION_RED,
            fresh=True,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
        )

        assert escalation_alert_dispatcher(row) == ALERT_SKIPPED

        escalation = state.get_drive_escalation("acme/widgets", 2348)
        assert escalation is not None
        assert escalation["stage"] == "work"

    def test_a_relaunch_shaped_covering_escalation_is_left_untouched_for_a_stale_row(
        self,
    ) -> None:
        # #3777's same "new evidence only" bar: a row rebuilt from a
        # possibly arbitrarily old `block_log` entry proves nothing about
        # whether checks are red RIGHT NOW, so it must not override a
        # covering escalation either.
        state.record_drive_escalation(
            "acme/widgets",
            2349,
            stage="needs-redesign",
            reason="needs-redesign: hit the same mechanical gate 3 times",
            gate_readings="",
            proposed_command="coord drive-queue remove acme/widgets 2349",
        )
        row = _row(
            "acme/widgets#2349",
            queue_diagnose.CAUSE_INTEGRATION_RED,
            fresh=False,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
        )

        assert escalation_alert_dispatcher(row) == ALERT_SKIPPED

        escalation = state.get_drive_escalation("acme/widgets", 2349)
        assert escalation is not None
        assert escalation["stage"] == "needs-redesign"

    def test_write_drive_escalation_with_no_row_keeps_skip_only_behavior(
        self,
    ) -> None:
        # `coord.board_doctor._followthrough_notify` calls
        # `write_drive_escalation` with no `StuckRow` to check fresh
        # evidence against — a covering escalation must stay in place
        # exactly as it did before #3999's override existed, even one
        # whose own remedy IS relaunch-shaped, since there is no fresh
        # evidence here to prove that remedy refused right now.
        state.record_drive_escalation(
            "acme/widgets",
            2351,
            stage="work",
            reason="per-leg spend ceiling breached",
            gate_readings="",
            proposed_command=(
                "coord drive-queue remove acme/widgets 2351 && "
                "coord drive-queue add acme/widgets 2351"
            ),
        )

        result = write_drive_escalation(
            "acme/widgets",
            2351,
            stage="board-doctor:drive-queue",
            reason="board-doctor: drive-queue row stuck",
            gate_readings="queue=drive-queue | cause=integration_red",
            proposed_command="coord drive-queue diagnose --json",
            row=None,
        )

        assert result == ALERT_SKIPPED
        escalation = state.get_drive_escalation("acme/widgets", 2351)
        assert escalation is not None
        assert escalation["stage"] == "work"

    def test_a_write_failure_is_reported_as_not_delivered(self, monkeypatch) -> None:
        # The DB being unavailable must read as a failed alert, not as a
        # silently-swallowed success — `sweep` keys the "escalate exactly
        # once" suppression off this return value.
        def boom(*args, **kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(state, "record_drive_escalation", boom)

        assert escalation_alert_dispatcher(_row("acme/widgets#12", "ci_red")) is False
        assert state.list_drive_escalations() == []

    def test_a_write_that_does_not_read_back_is_reported_as_not_delivered(
        self, monkeypatch
    ) -> None:
        # Confirmation is an observation taken AFTER the write: a write
        # that reports no error but leaves nothing on file is a failure.
        monkeypatch.setattr(state, "record_drive_escalation", lambda *a, **k: None)

        assert escalation_alert_dispatcher(_row("acme/widgets#13", "ci_red")) is False

    def test_gate_blocked_merge_queue_row_gets_the_override_command(self) -> None:
        # #3761: on a merge-queue row this cause is only ever minted from
        # the queue's own `human_required` state, so the override is
        # always valid there — surfaced as a one-line, ready-to-run command
        # rather than the generic "coord status" pointer. The sweep itself
        # never runs it.
        row = _row(
            "acme/widgets#21", queue_diagnose.CAUSE_GATE_BLOCKED, queue="merge-queue"
        )

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 21)
        assert escalation is not None
        assert escalation["proposed_command"] == (
            "coord merge --only acme/widgets#21 "
            '--override-human-required "<reason the override is safe>"'
        )
        assert "--override-human-required" in escalation["reason"]

    def test_gate_blocked_drive_queue_row_points_at_diagnose_not_override(self) -> None:
        # #3761 review: on a drive-queue row this cause means generic
        # `live.gate_ready is False` (unapproved review, a different red
        # required check, or a non-mergeable PR) — NOT necessarily a
        # merge-queue `human_required` state, so `coord merge
        # --override-human-required` would hard-error there. The surfaced
        # command must be the read-only diagnose, not the override.
        row = _row(
            "acme/widgets#21", queue_diagnose.CAUSE_GATE_BLOCKED, queue="drive-queue"
        )

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 21)
        assert escalation is not None
        assert escalation["proposed_command"] == "coord drive-queue diagnose --json"
        assert "--override-human-required" not in escalation["proposed_command"]

    def test_baseline_red_row_keeps_coord_status_with_an_explanatory_reason(self) -> None:
        # #3761: there is no single per-row command that fixes a red base,
        # so the fallback command stays, but the reason explains why.
        row = _row("acme/widgets#0", CAUSE_BASELINE_RED)

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 0)
        assert escalation is not None
        assert escalation["proposed_command"] == "coord status"
        assert "merge base is red" in escalation["reason"]

    def test_an_unrelated_cause_keeps_the_generic_coord_status_default(self) -> None:
        row = _row("acme/widgets#22", "ci_red")

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 22)
        assert escalation is not None
        assert escalation["proposed_command"] == "coord status"

    def test_the_page_renders_cause_evidence_attempts_and_options_with_commands(
        self,
    ) -> None:
        """#3883 point 1: an escalation must hand the operator the FULL
        diagnosis — what is stuck, the cause with its evidence, what the
        doctor already tried and how it ended, and 2-3 concrete options
        each with an exact command, one marked recommended — rather than
        the bare `cause=... (escalated)` #3883 was filed to replace.
        """
        state.record_board_doctor_decision(
            {
                "sweep_id": "s-1", "queue": "drive-queue", "key": "acme/widgets#55",
                "cause": "gate-blocked", "tier": "alert", "action": "alert",
                "count": 1, "escalated": True, "confidence": "high",
                "evidence": [], "recorded_at": "2026-11-01T00:00:00+00:00",
            }
        )
        row = _row(
            "acme/widgets#55",
            queue_diagnose.CAUSE_GATE_BLOCKED,
            evidence=("coord gates: blocked — review not approved",),
        )

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 55)
        assert escalation is not None
        reason = escalation["reason"]
        # the cause, with its confidence:
        assert "cause=gate-blocked" in reason
        assert "confidence=high" in reason
        # what was already tried, and how it ended:
        assert "already tried: alert (outcome=" in reason
        # 2-3 options, each with its own exact command, one recommended:
        assert "options:" in reason
        assert "[recommended]" in reason
        assert "`coord drive-queue diagnose --json`" in reason
        # the evidence itself lives in `gate_readings`, the same
        # `drive_escalations` row `coord drive-queue doctor-log` now also
        # reads (via its own `reason` field) to surface this diagnosis:
        assert "coord gates: blocked — review not approved" in escalation["gate_readings"]

    def test_baseline_red_env_diagnosis_names_a_credential_and_its_host(
        self, monkeypatch,
    ) -> None:
        """#3883 point 2: a fake 401 from a re-run on the repo's own
        configured host surfaces a "renew credential" option naming that
        host — the coord#3870 shape (an expired opencode key on
        dellserver/precision) that used to cost a whole operator session
        to track down by hand.
        """
        import socket

        from coord.config import Machine, SmokeTestsConfig

        this_host = socket.gethostname()
        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")],
            machines=[Machine(name="m1", host=this_host, repos=["acme/widgets"])],
            smoke_tests=SmokeTestsConfig(default_command="pytest -q"),
        )
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)
        monkeypatch.setattr(
            board_doctor_policy,
            "_default_env_probe_runner",
            lambda host, command, **_kwargs: queue_diagnose.EnvProbeResult(
                exit_code=1,
                output="requests.exceptions.HTTPError: 401 Unauthorized from opencode",
            ),
        )
        row = _row("acme/widgets#0", CAUSE_BASELINE_RED)

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 0)
        assert escalation is not None
        reason = escalation["reason"]
        assert "renew credential" in reason
        assert this_host in reason

    def test_baseline_red_env_probe_never_runs_against_a_non_local_host(
        self, monkeypatch,
    ) -> None:
        """A machine declared for the repo that is NOT the host this
        process is running on must degrade straight to "can't tell"
        without ever invoking the probe runner — the fleet has no
        agent-HTTP exec primitive yet to reach a different host's
        environment from here, so a fake failing re-run must never be
        attributed to a host that was never actually probed.
        """
        from coord.config import Machine, SmokeTestsConfig

        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")],
            machines=[
                Machine(name="elsewhere", host="elsewhere.ts.net", repos=["acme/widgets"]),
            ],
            smoke_tests=SmokeTestsConfig(default_command="pytest -q"),
        )
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)

        def _must_not_run(host, command, **kwargs):
            raise AssertionError("the probe runner must not run for a non-local host")

        monkeypatch.setattr(
            board_doctor_policy, "_default_env_probe_runner", _must_not_run,
        )
        row = _row("acme/widgets#0", CAUSE_BASELINE_RED)

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 0)
        assert escalation is not None
        reason = escalation["reason"]
        assert "renew credential" not in reason
        assert "install" not in reason
        assert escalation["proposed_command"] == "coord status"

    def test_baseline_red_lost_work_names_a_possibly_lost_branch(
        self, monkeypatch,
    ) -> None:
        """#3883 point 3: a POSSIBLY-LOST branch whose own diff touches a
        file the re-run just reported failing is named in the page as a
        likely ready-made fix — the coord#3793 shape.
        """
        import socket

        from coord.config import Machine, SmokeTestsConfig

        this_host = socket.gethostname()
        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")],
            machines=[Machine(name="m1", host=this_host, repos=["acme/widgets"])],
            smoke_tests=SmokeTestsConfig(default_command="pytest -q"),
        )
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)
        monkeypatch.setattr(
            board_doctor_policy,
            "_default_env_probe_runner",
            lambda host, command, **_kwargs: queue_diagnose.EnvProbeResult(
                exit_code=1,
                output="FAILED tests/test_widgets.py::test_frobnicate - AssertionError",
            ),
        )
        board = Board(
            completed=[
                Assignment(
                    assignment_id="asn-lost-1",
                    repo_name="acme/widgets",
                    machine_name="m1",
                    issue_number=99,
                    issue_title="frobnicate",
                    status="merged",
                    branch="issue-99-frobnicate-fix",
                )
            ]
        )
        monkeypatch.setattr(state, "build_board", lambda: board)
        monkeypatch.setattr(
            "coord.branch_model.resolve_base_branch_for_issue_number",
            lambda *a, **k: "develop",
        )
        monkeypatch.setattr(
            "coord.github_ops.branch_exists_on_remote", lambda *a, **k: True,
        )
        monkeypatch.setattr(
            "coord.github_ops.pr_is_merged", lambda *a, **k: False,
        )
        monkeypatch.setattr(
            "coord.github_ops.branch_commits_ahead", lambda *a, **k: 2,
        )
        monkeypatch.setattr(
            "coord.github_ops.get_compare_files",
            lambda *a, **k: ["tests/test_widgets.py"],
        )
        monkeypatch.setattr(
            "coord.github_ops.get_repo_file",
            lambda repo, path, branch: f"content-on-{branch}",
        )
        row = _row("acme/widgets#0", CAUSE_BASELINE_RED)

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 0)
        assert escalation is not None
        assert "issue-99-frobnicate-fix" in escalation["reason"]

    def test_baseline_red_lost_work_skips_a_branch_already_landed_verbatim(
        self, monkeypatch,
    ) -> None:
        """A branch that is ahead of base but whose changed files are
        byte-identical to base's own copy already landed via rebase/squash
        — `coord.reconcile`'s own confirmed-clean rule — and must NOT be
        named as a likely ready-made fix.
        """
        import socket

        from coord.config import Machine, SmokeTestsConfig

        this_host = socket.gethostname()
        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")],
            machines=[Machine(name="m1", host=this_host, repos=["acme/widgets"])],
            smoke_tests=SmokeTestsConfig(default_command="pytest -q"),
        )
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)
        monkeypatch.setattr(
            board_doctor_policy,
            "_default_env_probe_runner",
            lambda host, command, **_kwargs: queue_diagnose.EnvProbeResult(
                exit_code=1,
                output="FAILED tests/test_widgets.py::test_frobnicate - AssertionError",
            ),
        )
        board = Board(
            completed=[
                Assignment(
                    assignment_id="asn-lost-2",
                    repo_name="acme/widgets",
                    machine_name="m1",
                    issue_number=100,
                    issue_title="frobnicate again",
                    status="merged",
                    branch="issue-100-frobnicate-fix",
                )
            ]
        )
        monkeypatch.setattr(state, "build_board", lambda: board)
        monkeypatch.setattr(
            "coord.branch_model.resolve_base_branch_for_issue_number",
            lambda *a, **k: "develop",
        )
        monkeypatch.setattr(
            "coord.github_ops.branch_exists_on_remote", lambda *a, **k: True,
        )
        monkeypatch.setattr(
            "coord.github_ops.pr_is_merged", lambda *a, **k: False,
        )
        monkeypatch.setattr(
            "coord.github_ops.branch_commits_ahead", lambda *a, **k: 2,
        )
        monkeypatch.setattr(
            "coord.github_ops.get_compare_files",
            lambda *a, **k: ["tests/test_widgets.py"],
        )
        # Byte-identical on both ends — a rebase/squash already landed it.
        monkeypatch.setattr(
            "coord.github_ops.get_repo_file", lambda repo, path, branch: "same content",
        )
        row = _row("acme/widgets#0", CAUSE_BASELINE_RED)

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 0)
        assert escalation is not None
        assert "issue-100-frobnicate-fix" not in escalation["reason"]

    def test_integration_red_confined_to_sealed_paths_pages_a_design_decision(
        self, monkeypatch,
    ) -> None:
        """A merged-tree failure whose only failing file — read off the
        failing CI job's own log excerpt, never its check NAME, since a
        check name never contains a path on this repo's own CI — is
        entirely within the repo's own sealed acceptance paths pages
        "needs a design decision" with the sealed lines, rather than the
        generic wording every other cause gets — the quadraui#2028 shape.
        """
        from coord.ci_store import CIFailureDetail
        from coord.config import AcceptanceDriverConfig

        config = Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])
        config.acceptance.drivers["acme/widgets"] = AcceptanceDriverConfig(kind="cli-pytest")
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)

        board = Board(
            active=[
                Assignment(
                    assignment_id="asn-61",
                    repo_name="acme/widgets",
                    machine_name="m1",
                    issue_number=61,
                    issue_title="widget",
                    status="in_review",
                    branch="issue-61-widget",
                )
            ]
        )
        monkeypatch.setattr(state, "build_board", lambda: board)
        monkeypatch.setattr(
            "coord.github_ops.find_pr_for_branch",
            lambda repo, branch: {"number": 77},
        )
        monkeypatch.setattr(
            "coord.ci_store.build_ci_store", lambda *a, **k: object(),
        )
        monkeypatch.setattr(
            "coord.ci_github.build_ci_failure_detail",
            lambda ci_store, repo, number: CIFailureDetail(
                check_name="coord acceptance run --all --ci (cli-pytest route, ms-37)",
                job_name="coord acceptance run --all --ci (cli-pytest route, ms-37)",
                step_name="pytest",
                log_excerpt=(
                    "FAILED tests/acceptance/test_descriptor.py::test_x - "
                    "AssertionError"
                ),
                run_url="https://example.com/run/1",
            ),
        )
        row = _row(
            "acme/widgets#61",
            queue_diagnose.CAUSE_INTEGRATION_RED,
            evidence=(
                "gh pr checks: 2 check(s) — 1 failure "
                "(coord acceptance run --all --ci (cli-pytest route, ms-37))",
            ),
        )

        assert escalation_alert_dispatcher(row) is True

        escalation = state.get_drive_escalation("acme/widgets", 61)
        assert escalation is not None
        reason = escalation["reason"]
        assert "needs a design decision" in reason
        assert "tests/acceptance/test_descriptor.py" in reason
        assert "redesign" in reason


class TestTerminalParkAlert:
    """#3979: a row the sweep classifies as a terminal park (needs-
    decomposition/premise-refusal/upstream-gap) must alert with the real
    action named, never the generic ``coord status`` fallback — and must
    never escalate to the investigate tier. #3986 moved
    ``CAUSE_NEEDS_DECOMPOSITION`` specifically onto its own decomposition
    act tier (see ``test_sweep_now_dispatches_through_the_decomposition_
    act_tier_for_a_needs_decomposition_row`` below) — its own alert text
    (:func:`_alert_resolution`'s cause-specific action) is now the
    FALLBACK that tier reaches on a failed/rejected leg, not this row's
    first-line disposition; `premise-refusal`/`upstream-gap-park` are
    unaffected and still never auto-dispatch at all."""

    @pytest.mark.parametrize(
        ("cause", "expected_fragment"),
        [
            (queue_diagnose.CAUSE_NEEDS_DECOMPOSITION, "decompose"),
            (queue_diagnose.CAUSE_PREMISE_REFUSAL, "re-scope"),
            (queue_diagnose.CAUSE_UPSTREAM_GAP_PARK, "release"),
        ],
    )
    def test_alert_names_the_real_action_not_coord_status(
        self, cause: str, expected_fragment: str,
    ) -> None:
        row = _row(f"acme/widgets#{hash(cause) % 1000}", cause)

        assert escalation_alert_dispatcher(row) is True

        repo, issue = board_doctor_policy._parse_row_key(row.key)
        escalation = state.get_drive_escalation(repo, issue)
        assert escalation is not None
        assert escalation["proposed_command"] != "coord status"
        assert escalation["proposed_command"].startswith("coord log ")
        assert expected_fragment in escalation["reason"]
        assert "parked terminal" in escalation["reason"]

    def test_sweep_now_dispatches_through_the_decomposition_act_tier_for_a_needs_decomposition_row(
        self,
    ) -> None:
        # #3986: not in ALLOWLIST/INVESTIGATE_CAUSES (never a fix-it leg or
        # a mechanical requeue) but now in its OWN DECOMPOSITION_CAUSES
        # route -> policy_tier_of reads TIER_AUTO. See
        # `tests/test_board_doctor.py::TestNeedsDecompositionLegDispatcher`
        # for the real dispatcher end to end.
        from coord.board_doctor_policy import DECOMPOSITION_CAUSES

        assert queue_diagnose.CAUSE_NEEDS_DECOMPOSITION not in ALLOWLIST
        assert queue_diagnose.CAUSE_NEEDS_DECOMPOSITION not in INVESTIGATE_CAUSES
        assert queue_diagnose.CAUSE_NEEDS_DECOMPOSITION in DECOMPOSITION_CAUSES
        assert policy_tier_of(queue_diagnose.CAUSE_NEEDS_DECOMPOSITION) == TIER_AUTO

    def test_premise_refusals_default_tier_is_unaffected_by_4261(self) -> None:
        """#4261's auto-close-already-done opt-in acts OUTSIDE this
        module's tier/auto_dispatchers loop entirely (a pre-`sweep()`
        withdrawal, mirroring `coord.board_doctor.run_base_sync_fix_
        ceiling_sweep`'s own shape) — never by promoting
        ``CAUSE_PREMISE_REFUSAL`` onto an auto-tier route the way #3986
        did for ``CAUSE_NEEDS_DECOMPOSITION``. `policy_tier_of` cannot see
        a row's own opt-in (it is keyed on the cause string alone), so a
        row whose evidence does not confirm already-done — the common
        case, and the only one this test's own cause label can represent —
        must always keep reading plain `TIER_ALERT`, opted in or not."""
        assert queue_diagnose.CAUSE_PREMISE_REFUSAL not in ALLOWLIST
        assert queue_diagnose.CAUSE_PREMISE_REFUSAL not in INVESTIGATE_CAUSES
        from coord.board_doctor_policy import DECOMPOSITION_CAUSES

        assert queue_diagnose.CAUSE_PREMISE_REFUSAL not in DECOMPOSITION_CAUSES
        assert policy_tier_of(queue_diagnose.CAUSE_PREMISE_REFUSAL) == TIER_ALERT


class TestClassifyEnvProbeOutput:
    """The text classifier behind the baseline-red env diagnosis."""

    def test_names_the_provider_whose_credential_failed(self) -> None:
        category, name = queue_diagnose.classify_env_probe_output(
            "opencode: 401 Unauthorized — invalid api key",
        )
        assert category == queue_diagnose.ENV_DIAGNOSIS_CREDENTIAL
        assert name == "opencode"

    def test_names_the_forge_by_its_full_name(self) -> None:
        category, name = queue_diagnose.classify_env_probe_output(
            "github: HTTP 403 Forbidden",
        )
        assert category == queue_diagnose.ENV_DIAGNOSIS_CREDENTIAL
        assert name == "github"

    def test_an_unrecognised_provider_is_still_a_credential_failure(self) -> None:
        """A provider nobody listed must not be mis-named just because an
        English word in the output happens to contain a short abbreviation
        of some other provider — the category is what drives the option,
        and ``None`` is a legitimate name.
        """
        category, name = queue_diagnose.classify_env_probe_output(
            "forgeproxy: authentication failed halfway through the highlighted run",
        )
        assert category == queue_diagnose.ENV_DIAGNOSIS_CREDENTIAL
        assert name is None

    def test_a_missing_tool_is_named_from_the_shells_own_wording(self) -> None:
        category, name = queue_diagnose.classify_env_probe_output(
            "/bin/sh: line 1: pytest: command not found",
        )
        assert category == queue_diagnose.ENV_DIAGNOSIS_MISSING_TOOL
        assert name == "pytest"

    def test_an_ordinary_test_failure_is_a_red_base(self) -> None:
        category, name = queue_diagnose.classify_env_probe_output(
            "FAILED tests/test_widget.py::test_spin - AssertionError\n1 failed",
        )
        assert category == queue_diagnose.ENV_DIAGNOSIS_BASE_RED
        assert name is None

    def test_a_bare_line_number_matching_401_or_403_stays_a_red_base(self) -> None:
        """A pytest traceback's line number (``:403:``) and a pass/fail
        count (``1401 passed``) must never read as a credential failure —
        only a status code WITH its HTTP wording should.
        """
        category, name = queue_diagnose.classify_env_probe_output(
            "tests/test_widget.py:403: AssertionError\n1 failed, 1401 passed",
        )
        assert category == queue_diagnose.ENV_DIAGNOSIS_BASE_RED
        assert name is None


class TestIsSealedConfinedFailure:
    """The pure predicate behind the point-4 design-decision page."""

    def test_every_failing_path_under_a_directory_sealed_path_is_confined(self) -> None:
        assert queue_diagnose.is_sealed_confined_failure(
            ("tests/acceptance/ms-37/test_descriptor.py",), ("tests/acceptance/",),
        ) is True

    def test_a_failing_path_outside_every_sealed_path_is_not_confined(self) -> None:
        assert queue_diagnose.is_sealed_confined_failure(
            ("coord/board_doctor_policy.py",), ("tests/acceptance/",),
        ) is False

    def test_a_mix_of_sealed_and_unsealed_paths_is_not_confined(self) -> None:
        assert queue_diagnose.is_sealed_confined_failure(
            ("tests/acceptance/test_descriptor.py", "coord/dispatch.py"),
            ("tests/acceptance/",),
        ) is False

    def test_a_file_sealed_path_requires_an_exact_or_suffix_match(self) -> None:
        """An `entrypoint:`-style sealed path with no trailing slash names
        ONE exact file — a failing path that merely shares a substring with
        it must not be read as confined (the trailing-slash branch's
        substring rule is for directories only).
        """
        assert queue_diagnose.is_sealed_confined_failure(
            ("tui/tests/acceptance.rs",), ("tui/tests/acceptance.rs",),
        ) is True
        assert queue_diagnose.is_sealed_confined_failure(
            ("tui/tests/acceptance.rs.bak",), ("tui/tests/acceptance.rs",),
        ) is False

    def test_no_failing_paths_is_never_confined(self) -> None:
        assert queue_diagnose.is_sealed_confined_failure((), ("tests/acceptance/",)) is False

    def test_no_sealed_paths_is_never_confined(self) -> None:
        assert queue_diagnose.is_sealed_confined_failure(("tests/acceptance/test_x.py",), ()) is False


class TestRootPushDue:
    """:func:`coord.board_doctor_policy.root_push_due` — the pure #4264
    guarantee-delivery clock, no DB and no real clock involved."""

    def test_never_delivered_is_always_due(self) -> None:
        assert board_doctor_policy.root_push_due(
            last_delivered_at=None, now=1_000.0, redeliver_interval_hours=6.0,
        ) is True

    def test_delivered_within_the_interval_is_not_due(self) -> None:
        assert board_doctor_policy.root_push_due(
            last_delivered_at=1_000.0, now=1_000.0 + 5 * 3600.0,
            redeliver_interval_hours=6.0,
        ) is False

    def test_delivered_past_the_interval_is_due_again(self) -> None:
        assert board_doctor_policy.root_push_due(
            last_delivered_at=1_000.0, now=1_000.0 + 7 * 3600.0,
            redeliver_interval_hours=6.0,
        ) is True

    def test_exactly_at_the_boundary_is_due(self) -> None:
        assert board_doctor_policy.root_push_due(
            last_delivered_at=1_000.0, now=1_000.0 + 6 * 3600.0,
            redeliver_interval_hours=6.0,
        ) is True


class TestAlertSkippedLogsCoveringEscalation:
    """#4264: ``action=alert-skipped`` must name which escalation covered
    the row and when (if ever) it was actually delivered — not just that
    something covered it."""

    def test_logs_the_covering_stage_and_never_delivered(self, capsys) -> None:
        state.record_drive_escalation(
            "acme/widgets", 77, stage="plan.blocked",
            reason="blocked on a human decision", gate_readings="",
            proposed_command="coord approve 77",
        )

        result = write_drive_escalation(
            "acme/widgets", 77, stage="board-doctor:drive-queue",
            reason="board-doctor: drive-queue row stuck",
            gate_readings="queue=drive-queue | cause=ci_red",
            proposed_command="coord status",
            row=_row("acme/widgets#77", "ci_red"),
        )

        assert result == ALERT_SKIPPED
        err = capsys.readouterr().err
        assert "action=alert-skipped" in err
        assert "acme/widgets" in err and "77" in err
        assert "plan.blocked" in err
        assert "never delivered to the phone" in err

    def test_logs_a_real_delivered_at_when_the_notifier_actually_pushed(
        self, capsys, monkeypatch,
    ) -> None:
        from coord.notifier.models import CONDITION_DRIVE_HALTED
        from coord.notifier.store import NotifierState

        state.record_drive_escalation(
            "acme/widgets", 78, stage="plan.blocked",
            reason="blocked on a human decision", gate_readings="",
            proposed_command="coord approve 78",
        )
        fired_at = 1_700_000_000.0
        fake_state = NotifierState(
            ledger={
                f"drive:acme/widgets#78:{CONDITION_DRIVE_HALTED}": {
                    "subject": "drive:acme/widgets#78",
                    "condition": CONDITION_DRIVE_HALTED,
                    "fired_at": fired_at,
                },
            },
        )
        monkeypatch.setattr(
            "coord.notifier.store.load_state", lambda: fake_state,
        )

        result = write_drive_escalation(
            "acme/widgets", 78, stage="board-doctor:drive-queue",
            reason="board-doctor: drive-queue row stuck",
            gate_readings="queue=drive-queue | cause=ci_red",
            proposed_command="coord status",
            row=_row("acme/widgets#78", "ci_red"),
        )

        assert result == ALERT_SKIPPED
        err = capsys.readouterr().err
        assert "action=alert-skipped" in err
        assert "plan.blocked" in err
        assert "2023-" in err  # 1_700_000_000 is in November 2023, UTC


class TestStalledRootGuaranteeWiring:
    """#4264: `escalation_alert_dispatcher` guarantees a genuine root its
    own push via `coord.notify.ensure_stalled_root_push` whenever
    `write_drive_escalation` defers to a covering escalation — but never
    for a cascaded dependent, which is what keeps this at one push per
    root no matter how many dependents also hit `alert-skipped`."""

    def _cover(self, repo: str, issue: int) -> None:
        state.record_drive_escalation(
            repo, issue, stage="plan.blocked",
            reason="blocked on a human decision", gate_readings="",
            proposed_command="coord approve " + str(issue),
        )

    def _backdate_reason_at(self, repo: str, issue: int, seconds_ago: float) -> None:
        """Simulate a root that has sat `blocked`/`parked` on its current
        ``last_reason`` for *seconds_ago* seconds — #4264's own "for more
        than 60 minutes" bar reads this back via `QueueEntry.reason_at`.
        `coord.state.update_drive_queue_entry` stamps it to the real wall
        clock itself (#2133), so a test wanting an OLD stall has to reach
        past that API, exactly like `tests/test_cli_drive_queue.py` already
        does for the same column.
        """
        import time as _time

        conn = state.get_connection()
        conn.execute(
            "UPDATE drive_queue SET reason_at = ? "
            "WHERE repo_name = ? AND issue_number = ?",
            (_time.time() - seconds_ago, repo, issue),
        )
        conn.commit()

    def test_a_covered_root_with_dependents_triggers_the_guarantee(
        self, monkeypatch,
    ) -> None:
        state.enqueue_drive_queue("acme/widgets", 100)
        state.update_drive_queue_entry(
            "acme/widgets", 100, state="blocked",
            last_reason="guard refused the relaunch (#1844)",
        )
        self._backdate_reason_at("acme/widgets", 100, 2 * 3600.0)
        state.enqueue_drive_queue("acme/widgets", 101, after=["acme/widgets#100"])
        state.update_drive_queue_entry(
            "acme/widgets", 101, state="blocked",
            last_reason="pre-req acme/widgets#100 is queued but blocked — "
            "it will never satisfy",
        )
        self._cover("acme/widgets", 100)

        calls: list[dict] = []
        monkeypatch.setattr(
            "coord.notify.ensure_stalled_root_push",
            lambda row, **kw: calls.append({"row": row, **kw}) or True,
        )

        result = escalation_alert_dispatcher(_row("acme/widgets#100", "ci_red"))

        assert result == ALERT_SKIPPED
        assert len(calls) == 1
        assert calls[0]["row"].key == "acme/widgets#100"
        assert calls[0]["blocked_dependents"] == 1
        assert calls[0]["other_delivered_at"] is None

    def test_the_covering_escalations_real_delivered_at_is_passed_through(
        self, monkeypatch,
    ) -> None:
        """#4264: dedup is by ROOT, not by stage — `ensure_stalled_root_push`
        needs to know whether the COVERING escalation already reached the
        phone, which `_covering_escalation_delivered_at` answers from the
        notifier's own ledger, never from `drive_escalations` alone."""
        from coord.notifier.models import CONDITION_DRIVE_HALTED
        from coord.notifier.store import NotifierState

        state.enqueue_drive_queue("acme/widgets", 110)
        state.update_drive_queue_entry(
            "acme/widgets", 110, state="blocked",
            last_reason="guard refused the relaunch (#1844)",
        )
        self._backdate_reason_at("acme/widgets", 110, 2 * 3600.0)
        self._cover("acme/widgets", 110)
        fired_at = 1_700_000_000.0
        fake_state = NotifierState(
            ledger={
                f"drive:acme/widgets#110:{CONDITION_DRIVE_HALTED}": {
                    "subject": "drive:acme/widgets#110",
                    "condition": CONDITION_DRIVE_HALTED,
                    "fired_at": fired_at,
                },
            },
        )
        monkeypatch.setattr("coord.notifier.store.load_state", lambda: fake_state)

        calls: list[dict] = []
        monkeypatch.setattr(
            "coord.notify.ensure_stalled_root_push",
            lambda row, **kw: calls.append({"row": row, **kw}) or True,
        )

        escalation_alert_dispatcher(_row("acme/widgets#110", "ci_red"))

        assert len(calls) == 1
        assert calls[0]["other_delivered_at"] == fired_at

    def test_a_freshly_stuck_root_does_not_yet_trigger_the_guarantee(
        self, monkeypatch,
    ) -> None:
        """#4264's own bar: a root only needs this guarantee once it has
        been stuck for more than 60 minutes — `update_drive_queue_entry`
        just stamped `reason_at` to right now, so this must stay quiet."""
        state.enqueue_drive_queue("acme/widgets", 150)
        state.update_drive_queue_entry(
            "acme/widgets", 150, state="blocked",
            last_reason="guard refused the relaunch (#1844)",
        )
        state.enqueue_drive_queue("acme/widgets", 151, after=["acme/widgets#150"])
        state.update_drive_queue_entry(
            "acme/widgets", 151, state="blocked",
            last_reason="pre-req acme/widgets#150 is queued but blocked — "
            "it will never satisfy",
        )
        self._cover("acme/widgets", 150)

        calls: list[dict] = []
        monkeypatch.setattr(
            "coord.notify.ensure_stalled_root_push",
            lambda row, **kw: calls.append({"row": row, **kw}) or True,
        )

        result = escalation_alert_dispatcher(_row("acme/widgets#150", "ci_red"))

        assert result == ALERT_SKIPPED
        assert calls == []

    def test_a_cascaded_dependent_never_triggers_the_guarantee(
        self, monkeypatch,
    ) -> None:
        state.enqueue_drive_queue("acme/widgets", 200)
        state.update_drive_queue_entry(
            "acme/widgets", 200, state="blocked",
            last_reason="guard refused the relaunch (#1844)",
        )
        state.enqueue_drive_queue("acme/widgets", 201, after=["acme/widgets#200"])
        state.update_drive_queue_entry(
            "acme/widgets", 201, state="blocked",
            last_reason="pre-req acme/widgets#200 is queued but blocked — "
            "it will never satisfy",
        )
        self._cover("acme/widgets", 201)

        calls: list[dict] = []
        monkeypatch.setattr(
            "coord.notify.ensure_stalled_root_push",
            lambda row, **kw: calls.append({"row": row, **kw}) or True,
        )

        result = escalation_alert_dispatcher(_row("acme/widgets#201", "ci_red"))

        assert result == ALERT_SKIPPED
        assert calls == []

    def test_an_uncovered_row_never_triggers_the_guarantee(
        self, monkeypatch,
    ) -> None:
        # No covering escalation at all here — `write_drive_escalation`
        # files board-doctor's own alert directly, so the #4264 guarantee
        # (which exists only to patch over a SKIPPED alert) has nothing to
        # add.
        state.enqueue_drive_queue("acme/widgets", 300)
        state.update_drive_queue_entry(
            "acme/widgets", 300, state="blocked",
            last_reason="guard refused the relaunch (#1844)",
        )

        calls: list[dict] = []
        monkeypatch.setattr(
            "coord.notify.ensure_stalled_root_push",
            lambda row, **kw: calls.append({"row": row, **kw}) or True,
        )

        result = escalation_alert_dispatcher(_row("acme/widgets#300", "ci_red"))

        assert result is True
        assert calls == []


class TestDismissResolvedEscalation:
    def test_dismisses_an_escalation_this_module_filed(self) -> None:
        row = _row("acme/widgets#8", "ci_red")
        escalation_alert_dispatcher(row)
        assert state.get_drive_escalation("acme/widgets", 8) is not None

        dismiss_resolved_escalation("drive-queue", "acme/widgets#8")

        assert state.get_drive_escalation("acme/widgets", 8) is None

    def test_leaves_a_differently_staged_escalation_untouched(self) -> None:
        state.record_drive_escalation(
            "acme/widgets",
            9,
            stage="plan.blocked",
            reason="blocked on a human decision",
            gate_readings="",
            proposed_command="coord approve 9",
        )

        dismiss_resolved_escalation("drive-queue", "acme/widgets#9")

        escalation = state.get_drive_escalation("acme/widgets", 9)
        assert escalation is not None
        assert escalation["stage"] == "plan.blocked"

    def test_malformed_key_does_not_raise(self) -> None:
        # Must not raise — a malformed key means nothing to clean up.
        dismiss_resolved_escalation("drive-queue", "no-hash-separator")
        dismiss_resolved_escalation("drive-queue", "#12")

    def test_negative_issue_number_does_not_raise_or_dismiss(self) -> None:
        # #3807: "repo#-5" must be rejected here exactly as it is by
        # escalation_alert_dispatcher — both now route through the same
        # coord.drive_queue.parse_key, which requires a bare digit tail.
        state.record_drive_escalation(
            "acme/widgets",
            5,
            stage="board-doctor:drive-queue",
            reason="ci_red",
            gate_readings="",
            proposed_command="coord status",
        )

        dismiss_resolved_escalation("drive-queue", "acme/widgets#-5")

        assert state.get_drive_escalation("acme/widgets", 5) is not None

    def test_missing_escalation_does_not_raise(self) -> None:
        dismiss_resolved_escalation("drive-queue", "acme/widgets#404")

    def test_clears_the_stalled_root_guarantees_own_guard_row(self) -> None:
        """#4264: once the real row resolves (drops out of the sweep), the
        guarantee's own ``(stalled-root:<repo>)`` bookkeeping row for the
        SAME issue number must be cleared too — otherwise it stays open
        forever in `escalate list`/`drive-queue status`/the PWA, long after
        the root it described stopped being stuck."""
        from coord import notify as notify_mod

        row = _row("acme/widgets#10", "ci_red")
        delivered = notify_mod.ensure_stalled_root_push(
            row, blocked_dependents=2, now=1_000.0, notifier=lambda title, body: True,
        )
        assert delivered is True
        assert state.get_drive_escalation("(stalled-root:acme/widgets)", 10) is not None

        dismiss_resolved_escalation("drive-queue", "acme/widgets#10")

        assert state.get_drive_escalation("(stalled-root:acme/widgets)", 10) is None

    def test_leaves_a_differently_staged_guard_looking_row_untouched(self) -> None:
        """A ``(stalled-root:<repo>)`` row some OTHER stage wrote (never
        actually produced by this guarantee) is not this function's to
        clear — only its own ``board-doctor:stalled-root`` stage qualifies,
        same rule as the real escalation above."""
        state.record_drive_escalation(
            "(stalled-root:acme/widgets)",
            11,
            stage="plan.blocked",
            reason="unrelated",
            gate_readings="",
            proposed_command="",
        )

        dismiss_resolved_escalation("drive-queue", "acme/widgets#11")

        escalation = state.get_drive_escalation("(stalled-root:acme/widgets)", 11)
        assert escalation is not None
        assert escalation["stage"] == "plan.blocked"


class TestInvestigate:
    """#3769's C1 wiring: `_investigate` is the one handler behind every
    entry in :data:`INVESTIGATE_CAUSES`.
    """

    def test_dispatches_a_fixit_leg_when_the_drive_loop_has_given_up(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: object())
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {
                "dispatched": True,
                "assignment_id": "asn-1",
                "machine": "mac1",
                "detail": "acme/widgets#40 fix-it leg dispatched to mac1 (iteration 1)",
            },
        )
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        assert _investigate(row) is True
        # A started leg is not an alert-worthy outcome.
        assert state.list_drive_escalations() == []

    @pytest.mark.parametrize(
        "cause", [queue_diagnose.CAUSE_CI_RED, queue_diagnose.CAUSE_INTEGRATION_RED],
    )
    def test_ci_shaped_causes_carry_the_merge_ref_instruction(
        self, monkeypatch, cause,
    ) -> None:
        """`_fixit_leg_briefing` (`coord.board_doctor_permissions`) has no
        merge-ref/CI-excerpt section of its own the way
        `coord.ci_fix.build_ci_fix_briefing` does — it only ever renders
        *evidence* verbatim. So a dispatched `ci-red`/`integration-red`
        fix-it leg must get the merge-the-base instruction THERE, or the
        leg reproduces nothing but the branch, exactly the blind spot
        this cause exists to close."""
        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[],
        )
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: config)
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: Board(active=[]))
        monkeypatch.setattr(
            "coord.branch_model.resolve_base_branch_for_issue_number",
            lambda *a, **k: "develop",
        )

        captured: dict = {}

        def fake_dispatch(action, repo_name, issue_number, board, config, **kwargs):
            captured["evidence"] = kwargs["evidence"]
            return {
                "dispatched": True, "assignment_id": "asn-1", "machine": "mac1",
                "detail": "dispatched",
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)

        row = _row("acme/widgets#40", cause, evidence=("gh pr checks: failing — build",))

        assert _investigate(row) is True
        briefing_evidence = "\n".join(captured["evidence"])
        assert "git fetch origin && git rebase origin/develop" in briefing_evidence
        assert "merge ref" in briefing_evidence
        # The diagnosis's own decisive line (the closest thing to a CI
        # excerpt this tier has) is preserved, not replaced.
        assert "gh pr checks: failing — build" in captured["evidence"]

    def test_non_ci_shaped_cause_gets_no_merge_ref_instruction(
        self, monkeypatch,
    ) -> None:
        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[],
        )
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: config)
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: Board(active=[]))

        captured: dict = {}

        def fake_dispatch(action, repo_name, issue_number, board, config, **kwargs):
            captured["evidence"] = kwargs["evidence"]
            return {
                "dispatched": True, "assignment_id": "asn-1", "machine": "mac1",
                "detail": "dispatched",
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)

        row = _row(
            "acme/widgets#40", queue_diagnose.CAUSE_MERGE_CONFLICT,
            evidence=("gh pr view: mergeable=NO",),
        )

        assert _investigate(row) is True
        assert captured["evidence"] == ("gh pr view: mergeable=NO",)

    def test_leaves_an_in_flight_row_alone(self, monkeypatch) -> None:
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: object())
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {
                "dispatched": False,
                "assignment_id": None,
                "machine": None,
                "detail": _IN_FLIGHT_DETAIL,
            },
        )
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        assert _investigate(row) is False
        # The drive loop (or a prior fix-it leg) is already on this row —
        # left alone, no human-visible alert filed.
        assert state.list_drive_escalations() == []

    def test_falls_back_to_the_alert_tier_when_no_machine_can_be_pinned(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: object())
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {
                "dispatched": False,
                "assignment_id": None,
                "machine": None,
                "detail": _UNPINNABLE_DETAIL,
            },
        )
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        assert _investigate(row) is False
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"

    def test_falls_back_to_the_alert_tier_when_config_cannot_be_resolved(
        self, monkeypatch
    ) -> None:
        def boom(path, **kwargs):
            raise common.ConfigError("no config file found")

        monkeypatch.setattr(common, "resolve_and_load_config", boom)
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        assert _investigate(row) is False
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None

    def test_never_dispatches_a_fixit_leg_for_a_sealed_confined_integration_red(
        self, monkeypatch,
    ) -> None:
        # A merged-tree failure confined to the repo's own sealed
        # acceptance paths is never fixable by a retry — a fix-it leg
        # would only re-confirm the `STUCK:` its own ci-fix briefing
        # already refuses to touch, so this must page a design decision
        # instead of dispatching.
        from coord.ci_store import CIFailureDetail
        from coord.config import AcceptanceDriverConfig

        config = Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])
        config.acceptance.drivers["acme/widgets"] = AcceptanceDriverConfig(kind="cli-pytest")
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: config)
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)

        board = Board(
            active=[
                Assignment(
                    assignment_id="asn-61",
                    repo_name="acme/widgets",
                    machine_name="m1",
                    issue_number=61,
                    issue_title="widget",
                    status="in_review",
                    branch="issue-61-widget",
                )
            ]
        )
        monkeypatch.setattr(state, "build_board", lambda: board)
        monkeypatch.setattr(
            "coord.github_ops.find_pr_for_branch",
            lambda repo, branch: {"number": 77},
        )
        monkeypatch.setattr(
            "coord.ci_store.build_ci_store", lambda *a, **k: object(),
        )
        monkeypatch.setattr(
            "coord.ci_github.build_ci_failure_detail",
            lambda ci_store, repo, number: CIFailureDetail(
                check_name="coord acceptance run --all --ci (cli-pytest route, ms-37)",
                job_name="coord acceptance run --all --ci (cli-pytest route, ms-37)",
                step_name="pytest",
                log_excerpt=(
                    "FAILED tests/acceptance/test_descriptor.py::test_x - "
                    "AssertionError"
                ),
                run_url="https://example.com/run/1",
            ),
        )

        def dispatch_must_not_be_called(*args, **kwargs):
            raise AssertionError(
                "dispatch_sweep_action must not run for a sealed-confined row"
            )

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_be_called
        )
        row = _row(
            "acme/widgets#61",
            queue_diagnose.CAUSE_INTEGRATION_RED,
            evidence=(
                "gh pr checks: 1 check(s) — 1 failure "
                "(coord acceptance run --all --ci (cli-pytest route, ms-37))",
            ),
        )

        assert _investigate(row) is False
        escalation = state.get_drive_escalation("acme/widgets", 61)
        assert escalation is not None
        assert "needs a design decision" in escalation["reason"]

    def test_falls_back_to_the_alert_tier_when_the_fix_round_ceiling_blocks_it(
        self, monkeypatch
    ) -> None:
        # #3756/#3454: an issue whose drive-queue row already gave up on the
        # #2972 fix-round ceiling must not get an unbounded stream of
        # investigate-dispatched legs on top of that (vimcode#2018's ~14
        # legs/$31 overnight is exactly the failure mode this guards
        # against) — `_investigate` must consult the ceiling BEFORE it ever
        # resolves config or calls `dispatch_sweep_action`.
        calls: list[tuple[str, int]] = []

        def fake_ceiling_blocked(repo_name: str, issue_number: int) -> bool:
            calls.append((repo_name, issue_number))
            return True

        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            fake_ceiling_blocked,
        )

        # #4034: once the ceiling blocks, `_investigate` tries the
        # auto-split disposition before falling back to the alert tier —
        # that lookup resolves ITS OWN config, independently of the
        # dispatch path below (never opted in here, since no repo is
        # declared, so it declines and `_investigate` still falls through
        # to its own alert without ever calling `dispatch_sweep_action`).
        monkeypatch.setattr(
            common, "resolve_and_load_config", lambda *a, **k: Config(repos=[], machines=[]),
        )

        def dispatch_must_not_be_called(*args, **kwargs):
            raise AssertionError(
                "dispatch_sweep_action must not run once the ceiling check blocks"
            )

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_be_called
        )

        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        assert _investigate(row) is False
        assert calls == [("acme/widgets", 40)]

        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"

    def test_ceiling_bypass_dispatches_a_fixit_leg_for_a_fresh_ci_green_row(
        self, monkeypatch
    ) -> None:
        # #3777: the ceiling exists to stop a BLIND relaunch loop, not to
        # suppress a fix-it leg a fresh, environmental diagnosis
        # specifically calls for — a `ci-green` row (checks are green now,
        # whatever broke them before has cleared) still dispatches even
        # though the drive-queue row already gave up on the #2972 ceiling.
        # #3918: `CAUSE_MERGE_CONFLICT` no longer exercises this bypass at
        # all — it moved off the investigate tier onto the mechanical
        # `conflict_fix_dispatch` allow-list action, which this ceiling
        # never gates in the first place.
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: object())
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {
                "dispatched": True,
                "assignment_id": "asn-1",
                "machine": "mac1",
                "detail": "acme/widgets#40 fix-it leg dispatched to mac1 (iteration 1)",
            },
        )
        row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_CI_GREEN,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=True,
        )

        assert _investigate(row) is True
        assert state.list_drive_escalations() == []

    def test_ceiling_bypass_dispatches_a_fixit_leg_for_a_fresh_integration_red_row(
        self, monkeypatch
    ) -> None:
        # #3999 (quadraui#2347): a ceiling-blocked row whose live checks
        # are red, but whose own branch Test-gate verdict already read
        # green, is exactly the "fresh, narrow, evidence-bearing"
        # diagnosis #3777's bypass exists for, not the blind-relaunch
        # shape the ceiling guards against — board-doctor must not
        # dead-end on `auto-dispatch-noop` while this leg is still
        # available.
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[],
        )
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: config)
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: Board(active=[]))
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {
                "dispatched": True,
                "assignment_id": "asn-1",
                "machine": "mac1",
                "detail": "acme/widgets#40 fix-it leg dispatched to mac1 (iteration 1)",
            },
        )
        row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_INTEGRATION_RED,
            evidence=(
                "gh pr checks: failing — Wire types staleness — but this "
                "branch's own latest Test-gate verdict is 'passed'",
            ),
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            fresh=True,
        )

        assert _investigate(row) is True
        assert state.list_drive_escalations() == []

    def test_ceiling_still_blocks_a_merge_conflict_row(self, monkeypatch) -> None:
        # #3918: `CAUSE_MERGE_CONFLICT` is not in `INVESTIGATE_CAUSES`
        # anymore, so `_fixit_rebudget_environmental` never admits it — a
        # ceiling-blocked merge-conflict row (if `_investigate` were ever
        # called for one, which the real sweep no longer does) falls back
        # to the alert tier exactly like any other ceiling-blocked row.
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )

        # #4034: see `test_falls_back_to_the_alert_tier_when_the_fix_round_
        # ceiling_blocks_it`'s own comment — the auto-split lookup resolves
        # its own config, but declines (no repo declared) and never
        # dispatches anything.
        monkeypatch.setattr(
            common, "resolve_and_load_config", lambda *a, **k: Config(repos=[], machines=[]),
        )

        def dispatch_must_not_be_called(*args, **kwargs):
            raise AssertionError(
                "dispatch_sweep_action must not run once the ceiling check blocks"
            )

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_be_called
        )

        row = StuckRow(
            queue="drive-queue",
            key="acme/widgets#40",
            state="stuck",
            cause=queue_diagnose.CAUSE_MERGE_CONFLICT,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=("cause=merge-conflict",),
            fresh=True,
        )

        assert _investigate(row) is False
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"

    def test_ceiling_still_blocks_a_stale_ci_green_row(
        self, monkeypatch
    ) -> None:
        # #3777: an environmental row is only new evidence when it is this
        # sweep's own live verdict (`StuckRow.fresh`) — a row reconstructed
        # from a possibly arbitrarily-old stored `block_log` diagnosis
        # (`fresh=False`, e.g. via `coord.board_doctor._episode_stuck_row`)
        # must not bypass the ceiling just because it happens to carry an
        # otherwise-environmental cause/confidence pair.
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )

        # #4034: see `test_falls_back_to_the_alert_tier_when_the_fix_round_
        # ceiling_blocks_it`'s own comment.
        monkeypatch.setattr(
            common, "resolve_and_load_config", lambda *a, **k: Config(repos=[], machines=[]),
        )

        def dispatch_must_not_be_called(*args, **kwargs):
            raise AssertionError(
                "dispatch_sweep_action must not run once the ceiling check blocks"
            )

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_be_called
        )

        row = StuckRow(
            queue="drive-queue",
            key="acme/widgets#40",
            state="stuck",
            cause=queue_diagnose.CAUSE_CI_GREEN,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            evidence=("cause=ci-green",),
            fresh=False,
        )

        assert _investigate(row) is False
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"

    def test_unparseable_key_does_not_raise(self) -> None:
        row = _row("no-hash-separator", queue_diagnose.CAUSE_CI_RED)

        assert _investigate(row) is False
        assert state.list_drive_escalations() == []


class TestInvestigateLeakedReviewClaim:
    """#4003: a `gate-blocked` drive-queue row releases a leaked
    review-dispatch claim behind its own work leg BEFORE falling through
    to the generic fix-it-leg dispatch — dispatching a brand new WORK leg
    for already-completed work fixes nothing when the real blocker is a
    review that never got (re-)dispatched because its own claim leaked.
    The claude-coordinator#3998 incident this closes never got past
    `auto-dispatch-noop` x2 -> `alert` -> `converged-noop`, because
    nothing in this tier ever looked at the claim.
    """

    @staticmethod
    def _work(repo_name="acme/widgets", issue_number=40, assignment_id="w1"):
        return Assignment(
            machine_name="mac1",
            repo_name=repo_name,
            issue_number=issue_number,
            issue_title="Some work",
            assignment_id=assignment_id,
            type="work",
            status="done",
        )

    @staticmethod
    def _backdate_claim(assignment_id: str) -> None:
        from coord import sql

        conn = state.get_connection()
        sql.execute(
            conn,
            "UPDATE review_claims SET claimed_at=? WHERE of_assignment_id=?",
            (state.time.time() - state.REVIEW_CLAIM_LEAK_GRACE_SECS - 1.0, assignment_id),
        )
        conn.commit()

    def test_releases_a_leaked_claim_instead_of_dispatching_a_fixit_leg(
        self, monkeypatch,
    ) -> None:
        # The release now runs AFTER the config-load/tier-opt-in/sealed-
        # confined gates (#4003 review) — it mutates `review_claims`, so a
        # repo that opted out of the investigate tier must see no mutation,
        # not just no fix-it leg. Mocked the same way the sibling tests
        # below already do.
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: Board(completed=[self._work()]))
        assert state.claim_review_dispatch("w1") is True
        self._backdate_claim("w1")

        def dispatch_must_not_be_called(*a, **k):
            raise AssertionError(
                "dispatch_sweep_action must not run once the leaked claim "
                "is released"
            )

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_be_called
        )

        row = _row("acme/widgets#40", queue_diagnose.CAUSE_GATE_BLOCKED)

        assert _investigate(row) is True
        assert state.has_review_claim("w1") is False
        # A confirmed release is not alert-worthy.
        assert state.list_drive_escalations() == []

    def test_fresh_claim_falls_through_to_the_fixit_leg_dispatch(
        self, monkeypatch,
    ) -> None:
        """Inside the grace window — or backed by a live review — this
        must not touch the claim; the row falls through to the ordinary
        investigate-tier dispatch exactly as before #4003."""
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: Board(completed=[self._work()]))
        assert state.claim_review_dispatch("w1") is True  # fresh — no backdate

        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {
                "dispatched": True, "assignment_id": "asn-1", "machine": "mac1",
                "detail": "dispatched",
            },
        )

        row = _row("acme/widgets#40", queue_diagnose.CAUSE_GATE_BLOCKED)

        assert _investigate(row) is True
        # The claim is untouched — still held, by the "live" dispatch this
        # fresh claim stands in for.
        assert state.has_review_claim("w1") is True

    def test_release_not_confirmed_falls_through_to_the_fixit_leg_dispatch(
        self, monkeypatch,
    ) -> None:
        """The release is attempted but doesn't persist (the #3998 incident
        shape: a release call that reports success without actually
        clearing the row) — `has_review_claim`'s re-read still finds it, so
        this must report `False` (nothing released) and fall through to the
        ordinary fix-it-leg dispatch rather than claiming a release that
        never landed."""
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: Board(completed=[self._work()]))
        assert state.claim_review_dispatch("w1") is True
        self._backdate_claim("w1")
        # Simulate a release call that returns without raising but never
        # actually removes the row.
        monkeypatch.setattr(state, "release_review_dispatch_claim", lambda *a, **k: None)

        dispatched = {}

        def _record_dispatch(*a, **k):
            dispatched["called"] = True
            return {
                "dispatched": True, "assignment_id": "asn-1", "machine": "mac1",
                "detail": "dispatched",
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", _record_dispatch)

        row = _row("acme/widgets#40", queue_diagnose.CAUSE_GATE_BLOCKED)

        assert _investigate(row) is True
        assert dispatched.get("called") is True
        # The claim is still held — the release never persisted.
        assert state.has_review_claim("w1") is True

    def test_merge_queue_row_is_left_to_the_ordinary_path(
        self, monkeypatch,
    ) -> None:
        """Only a drive-queue `gate-blocked` row is this shape — a
        merge-queue `gate-blocked` row means a required CI check is red
        (`_MERGE_QUEUE_STUCK_CAUSE`), an unrelated question this check
        must not answer."""
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: Board(completed=[self._work()]))
        assert state.claim_review_dispatch("w1") is True
        self._backdate_claim("w1")

        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {
                "dispatched": True, "assignment_id": "asn-1", "machine": "mac1",
                "detail": "dispatched",
            },
        )

        row = _row(
            "acme/widgets#40", queue_diagnose.CAUSE_GATE_BLOCKED, queue="merge-queue",
        )

        assert _investigate(row) is True
        assert state.has_review_claim("w1") is True


class TestFixitRebudgetEnvironmental:
    """#3847's pure classifier: cause/confidence/freshness only, zero
    `coord.state` reads — the half of :func:`_fixit_rebudget_eligible`
    that never costs anything regardless of how many rows a sweep
    classifies.
    """

    def test_merge_conflict_is_no_longer_environmental_even_at_high_confidence(
        self,
    ) -> None:
        # #3918: CAUSE_MERGE_CONFLICT moved OFF the investigate tier onto
        # the mechanical `conflict_fix_dispatch` allow-list action, which
        # this ceiling never gates — there is no `_investigate` call for
        # this cause left to rebudget, so it reads as flailing (never
        # environmental) regardless of confidence.
        row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_MERGE_CONFLICT,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            fresh=True,
        )

        assert _fixit_rebudget_environmental(row) is False

    def test_medium_confidence_merge_conflict_is_flailing(self) -> None:
        row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_MERGE_CONFLICT,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=True,
        )

        assert _fixit_rebudget_environmental(row) is False

    def test_ceiling_blocked_mergeable_at_medium_confidence_is_environmental(
        self,
    ) -> None:
        # queue_diagnose never assigns this cause CONFIDENCE_HIGH, so the
        # bar is "not LOW" rather than "exactly HIGH" (otherwise this
        # cause could never be admitted at all).
        row = _row(
            "acme/widgets#40",
            CAUSE_CEILING_BLOCKED_MERGEABLE,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=True,
        )

        assert _fixit_rebudget_environmental(row) is True

    def test_ci_green_at_medium_confidence_is_environmental(self) -> None:
        row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_CI_GREEN,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=True,
        )

        assert _fixit_rebudget_environmental(row) is True

    def test_low_confidence_ci_green_is_flailing(self) -> None:
        row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_CI_GREEN,
            confidence=queue_diagnose.CONFIDENCE_LOW,
            fresh=True,
        )

        assert _fixit_rebudget_environmental(row) is False

    def test_integration_red_at_high_confidence_is_environmental(self) -> None:
        # #3999: by definition the branch's own latest Test-gate verdict
        # already read green — the live-red check is a property of the
        # merge-ref combination, not a flailing retry on an unresolved
        # local regression. `queue_diagnose` only ever mints this cause at
        # CONFIDENCE_HIGH (`_rule_integration_red`), so this is the one
        # real-world confidence it is ever observed at.
        row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_INTEGRATION_RED,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            fresh=True,
        )

        assert _fixit_rebudget_environmental(row) is True

    def test_plain_ci_red_stays_flailing_even_though_integration_red_is_admitted(
        self,
    ) -> None:
        # CAUSE_CI_RED (unlike CAUSE_INTEGRATION_RED) covers the shape
        # where the branch's OWN diff is also broken, not just the merge-
        # ref combination — admitting it here would rebudget a blind
        # relaunch on a genuinely still-broken branch.
        row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_CI_RED,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            fresh=True,
        )

        assert _fixit_rebudget_environmental(row) is False

    def test_a_stale_row_never_reads_as_environmental(self) -> None:
        # #3777: cause/confidence only carry "new evidence" meaning when
        # THIS sweep computed them live — a row rebuilt from a possibly
        # arbitrarily old `block_log` entry must not bypass anything on
        # the strength of a stale verdict.
        row = _row(
            "acme/widgets#40",
            CAUSE_CEILING_BLOCKED_MERGEABLE,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=False,
        )

        assert _fixit_rebudget_environmental(row) is False

    def test_an_unrelated_cause_is_flailing_regardless_of_confidence(self) -> None:
        row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_CI_RED,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            fresh=True,
        )

        assert _fixit_rebudget_environmental(row) is False

    def test_never_touches_coord_state(self, monkeypatch) -> None:
        # #3767: the classifier itself must add zero cost to the
        # decision path — not even a state-module import, let alone a
        # DB read or an LLM/agent dispatch.
        import coord.state as real_state

        def boom(*args, **kwargs):
            raise AssertionError(
                "the pure classifier must never call into coord.state"
            )

        monkeypatch.setattr(real_state, "board_doctor_fixit_rebudget_spent", boom)
        monkeypatch.setattr(
            real_state, "record_board_doctor_fixit_rebudget_spent", boom
        )

        row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_CI_GREEN,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=True,
        )

        assert _fixit_rebudget_environmental(row) is True


class TestFixitRebudgetEligible:
    """The gated half of #3847's decision: the global, remove+add-
    resistant cap layered on top of :func:`_fixit_rebudget_environmental`.
    """

    def _environmental_row(self) -> StuckRow:
        return _row(
            "acme/widgets#40",
            CAUSE_CEILING_BLOCKED_MERGEABLE,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=True,
        )

    def test_environmental_and_unspent_is_eligible(self) -> None:
        row = self._environmental_row()

        assert _fixit_rebudget_eligible(row, "acme/widgets", 40) is True

    def test_flailing_and_unspent_is_not_eligible(self) -> None:
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        assert _fixit_rebudget_eligible(row, "acme/widgets", 40) is False

    def test_environmental_but_already_spent_is_not_eligible(self) -> None:
        state.record_board_doctor_fixit_rebudget_spent("acme/widgets", 40)
        row = self._environmental_row()

        assert _fixit_rebudget_eligible(row, "acme/widgets", 40) is False

    def test_spent_marker_is_scoped_to_its_own_issue(self) -> None:
        state.record_board_doctor_fixit_rebudget_spent("acme/widgets", 40)
        row = self._environmental_row()

        assert _fixit_rebudget_eligible(row, "acme/widgets", 41) is True
        assert _fixit_rebudget_eligible(row, "other/repo", 40) is True


class TestRequeueCeilingBlockedMergeable:
    """#3760 Action 1, previously covered only via the allowlist's
    cause->action string mapping — this exercises the function's actual
    behavior, gated through #3847's shared eligibility check.
    """

    def _row(
        self, confidence: str = queue_diagnose.CONFIDENCE_MEDIUM
    ) -> StuckRow:
        return _row(
            "acme/widgets#40",
            CAUSE_CEILING_BLOCKED_MERGEABLE,
            confidence=confidence,
            fresh=True,
        )

    def test_dispatches_and_records_the_spend_on_confirmed_requeue(
        self, monkeypatch
    ) -> None:
        calls: list[tuple] = []

        def fake_dispatch(action, repo_name, issue_number, *args, **kwargs):
            calls.append((action, repo_name, issue_number))
            return {"requeued": True, "detail": "requeued"}

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", fake_dispatch
        )

        row = self._row()

        assert _requeue_ceiling_blocked_mergeable(row) is True
        assert calls == [("drive_queue_requeue", "acme/widgets", 40)]
        assert state.board_doctor_fixit_rebudget_spent("acme/widgets", 40) is True

    def test_already_spent_refuses_without_dispatching(self, monkeypatch) -> None:
        state.record_board_doctor_fixit_rebudget_spent("acme/widgets", 40)

        def boom(*args, **kwargs):
            raise AssertionError(
                "dispatch_sweep_action must not run once the row already "
                "spent its one lifetime fix-it auto-rebudget leg"
            )

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", boom)

        row = self._row()

        assert _requeue_ceiling_blocked_mergeable(row) is False

    def test_flailing_row_refuses_without_dispatching(self, monkeypatch) -> None:
        def boom(*args, **kwargs):
            raise AssertionError(
                "dispatch_sweep_action must not run for a flailing row"
            )

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", boom)

        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        assert _requeue_ceiling_blocked_mergeable(row) is False
        assert state.board_doctor_fixit_rebudget_spent("acme/widgets", 40) is False

    def test_a_reported_noop_does_not_burn_the_lifetime_leg(self, monkeypatch) -> None:
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {"requeued": False, "detail": "no longer queued"},
        )

        row = self._row()

        assert _requeue_ceiling_blocked_mergeable(row) is False
        assert state.board_doctor_fixit_rebudget_spent("acme/widgets", 40) is False

    def test_unparseable_key_does_not_raise(self) -> None:
        row = _row(
            "no-hash-separator",
            CAUSE_CEILING_BLOCKED_MERGEABLE,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=True,
        )

        assert _requeue_ceiling_blocked_mergeable(row) is False


class TestRequeueNeverDispatched:
    """#3874: `queue_diagnose.CAUSE_NEVER_DISPATCHED` fires straight off a
    live signal — no eligibility gate like #3847's rebudget — but the
    action still re-confirms "nothing was ever dispatched" against the
    board before it removes anything, because a `StuckRow` rebuilt from a
    STORED diagnosis (`coord.board_doctor._episode_stuck_row`, `fresh=
    False`) can be arbitrarily old."""

    def _row(self) -> StuckRow:
        return _row(
            "acme/widgets#2035",
            queue_diagnose.CAUSE_NEVER_DISPATCHED,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            fresh=True,
        )

    def _empty_board(self, monkeypatch) -> None:
        monkeypatch.setattr(state, "build_board", lambda: Board())

    def _board_with_live_work(self, monkeypatch) -> None:
        monkeypatch.setattr(
            state,
            "build_board",
            lambda: Board(
                active=[
                    Assignment(
                        machine_name="mac1",
                        repo_name="acme/widgets",
                        issue_number=2035,
                        issue_title="t",
                        status="running",
                        type="work",
                        branch="issue-2035-live",
                    )
                ]
            ),
        )

    def test_dispatches_the_requeue(self, monkeypatch) -> None:
        calls: list[tuple] = []

        def fake_dispatch(action, repo_name, issue_number, *args, **kwargs):
            calls.append((action, repo_name, issue_number))
            return {"requeued": True, "detail": "requeued"}

        self._empty_board(monkeypatch)
        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", fake_dispatch
        )

        assert _requeue_never_dispatched(self._row()) is True
        assert calls == [("drive_queue_requeue", "acme/widgets", 2035)]

    def test_a_reported_noop_returns_false(self, monkeypatch) -> None:
        self._empty_board(monkeypatch)
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {"requeued": False, "detail": "no longer queued"},
        )

        assert _requeue_never_dispatched(self._row()) is False

    def test_a_mid_flight_deploy_gate_refusal_returns_false(self, monkeypatch) -> None:
        def boom(*a, **k):
            raise SweepPermissionError("acme/widgets#2035's deploy gate is mid-flight")

        self._empty_board(monkeypatch)
        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", boom)

        assert _requeue_never_dispatched(self._row()) is False

    def test_unparseable_key_does_not_raise(self) -> None:
        row = _row(
            "no-hash-separator",
            queue_diagnose.CAUSE_NEVER_DISPATCHED,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            fresh=True,
        )

        assert _requeue_never_dispatched(row) is False

    def test_a_row_that_now_has_live_work_is_never_requeued(self, monkeypatch) -> None:
        """The hazard the re-check exists for: a stored `never-dispatched`
        verdict reaching the sweep after the issue HAS been dispatched.
        `drive_queue_requeue` is a remove plus a re-add, so firing it here
        would orphan the live branch and re-dispatch Work on top of it."""
        calls: list[tuple] = []

        self._board_with_live_work(monkeypatch)
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: calls.append(a) or {"requeued": True},
        )

        assert _requeue_never_dispatched(self._row()) is False
        assert calls == []

    def test_an_unreadable_board_refuses_rather_than_assuming_empty(
        self, monkeypatch
    ) -> None:
        """A board read that raises says nothing about whether work exists,
        so it must fail closed — the same "absence of a reading is not a
        reading" rule `queue_diagnose` mints the cause under."""
        calls: list[tuple] = []

        def boom() -> Board:
            raise TimeoutError("board read timed out")

        monkeypatch.setattr(state, "build_board", boom)
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: calls.append(a) or {"requeued": True},
        )

        assert _requeue_never_dispatched(self._row()) is False
        assert calls == []

    def test_the_recheck_matches_a_tracking_issue_assignment(
        self, monkeypatch
    ) -> None:
        """The re-check reuses `coord.gates.assignments_for_issue`, so an
        assignment booked to a tracking issue but FOR this one (#1553's
        effective issue) counts as dispatched here too — one question, one
        answer, rather than a second `issue_number ==` scan."""
        monkeypatch.setattr(
            state,
            "build_board",
            lambda: Board(
                completed=[
                    Assignment(
                        machine_name="mac1",
                        repo_name="acme/widgets",
                        issue_number=9000,
                        for_issue_number=2035,
                        issue_title="t",
                        status="completed",
                        type="work",
                    )
                ]
            ),
        )

        assert (
            board_doctor_policy._never_dispatched_still_true("acme/widgets", 2035)
            is False
        )

    @pytest.mark.parametrize("prefix", ["CI running:", "CI stuck:"])
    def test_a_live_ci_pending_park_refuses_the_requeue_even_with_an_empty_board(
        self, monkeypatch, coord_db, prefix,
    ) -> None:
        """#4072: a `drive_queue` row whose LIVE `last_reason` already names
        a "CI running:"/"CI stuck:" park was, by construction, dispatched —
        `coord.drive_queue._reconcile_running`'s #1891/#4070 park never
        writes that text without a real branch/PR behind it. The board scan
        `assignments_for_issue` only covers `board.active`/`board.completed`,
        so an assignment that has since aged into the drive-queue's own
        archive reads identically to "never happened" there — exactly the
        false-empty-board shape this guards against. The drive-queue entry's
        own fresher text must win and refuse the requeue, even though the
        board read below reports zero assignments."""
        self._empty_board(monkeypatch)
        state.enqueue_drive_queue("acme/widgets", 2035)
        state.update_drive_queue_entry(
            "acme/widgets", 2035, last_reason=f"{prefix} build, lint",
        )

        assert (
            board_doctor_policy._never_dispatched_still_true("acme/widgets", 2035)
            is False
        )

    def test_the_requeue_itself_is_refused_for_a_live_ci_pending_park(
        self, monkeypatch, coord_db,
    ) -> None:
        """Same #4072 shape, through the public :func:`_requeue_never_
        dispatched` entry point — the dispatch must never fire."""
        calls: list[tuple] = []

        self._empty_board(monkeypatch)
        state.enqueue_drive_queue("acme/widgets", 2035)
        state.update_drive_queue_entry(
            "acme/widgets", 2035, last_reason="CI stuck: build — auto-rerun 1/1 triggered",
        )
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: calls.append(a) or {"requeued": True},
        )

        assert _requeue_never_dispatched(self._row()) is False
        assert calls == []

    def test_an_unreadable_drive_queue_entry_refuses_rather_than_assuming_absent(
        self, monkeypatch,
    ) -> None:
        """A drive-queue read that raises says nothing about whether this
        row is really a live CI park, so it must fail closed exactly like
        an unreadable board does."""
        calls: list[tuple] = []

        def boom(repo_name, issue_number):
            raise TimeoutError("drive-queue read timed out")

        self._empty_board(monkeypatch)
        monkeypatch.setattr(state, "get_drive_queue_entry", boom)
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: calls.append(a) or {"requeued": True},
        )

        assert _requeue_never_dispatched(self._row()) is False
        assert calls == []


class TestFixitRebudgetGlobalCap:
    """#3847's load-bearing safety property: at most one auto-rebudget
    per issue, fleet-wide, surviving a `drive-queue remove`+`add` — not a
    per-row budget either call site can reset on its own.
    """

    def test_a_second_ceiling_hit_stays_terminal_across_remove_and_add(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {"requeued": True, "detail": "requeued"},
        )

        first_row = _row(
            "acme/widgets#40",
            CAUSE_CEILING_BLOCKED_MERGEABLE,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=True,
        )
        assert _requeue_ceiling_blocked_mergeable(first_row) is True

        # Simulate `drive-queue remove`+`add`: a brand-new row for the
        # SAME (repo, issue), freshly re-diagnosed as environmental all
        # over again — the row-level `fresh` flag and ceiling check both
        # reset, but the global cap must not.
        second_row = _row(
            "acme/widgets#40",
            CAUSE_CEILING_BLOCKED_MERGEABLE,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=True,
        )

        def boom(*args, **kwargs):
            raise AssertionError(
                "dispatch_sweep_action must not run a second time for an "
                "issue that already spent its one lifetime fix-it "
                "auto-rebudget leg"
            )

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", boom)

        assert _requeue_ceiling_blocked_mergeable(second_row) is False

    def test_the_cap_is_shared_across_both_call_sites(self, monkeypatch) -> None:
        # Spend the lifetime leg via the mechanical requeue call site...
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {"requeued": True, "detail": "requeued"},
        )
        requeue_row = _row(
            "acme/widgets#40",
            CAUSE_CEILING_BLOCKED_MERGEABLE,
            confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            fresh=True,
        )
        assert _requeue_ceiling_blocked_mergeable(requeue_row) is True

        # ...and confirm the investigate tier's independent ceiling-bypass
        # branch, for the SAME issue, is also refused — proving this is
        # one shared cap, not two call sites each keeping their own
        # judgment (#2096).
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )

        # #4034: see `test_falls_back_to_the_alert_tier_when_the_fix_round_
        # ceiling_blocks_it`'s own comment.
        monkeypatch.setattr(
            common, "resolve_and_load_config", lambda *a, **k: Config(repos=[], machines=[]),
        )

        investigate_row = _row(
            "acme/widgets#40",
            queue_diagnose.CAUSE_MERGE_CONFLICT,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            fresh=True,
        )

        assert _investigate(investigate_row) is False
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"


class TestInvestigateCapacityCheck:
    """The investigate tier's own per-repo fix-it-leg budget
    (`FIXIT_LEG_BUDGET_DEFAULT`, deliberately independent of a repo's
    `max_parallel` throughput ceiling) bounds how many fix-it legs one
    sweep dispatches — the rest defer to the next hourly sweep instead of
    fanning out unbounded. #3918: a deferred row's convergence counter
    still bumps ("this cause observed again" regardless of whether this
    sweep's own budget let it act), and a deferral that recurs for
    `CONVERGENCE_LIMIT` consecutive sweeps escalates exactly like any
    other row past the limit — see `TestDeferredRowEscalates` below. Every
    test here is given a `max_parallel` far above the budget, so a
    dispatch that got through on ordinary queue capacity rather than the
    budget would show up as a failure here.
    """

    @staticmethod
    def _config(max_parallel: int) -> Config:
        return Config(
            repos=[
                Repo(name="acme/widgets", github="acme/widgets", max_parallel=max_parallel)
            ],
            machines=[],
        )

    def test_at_the_cap_the_rest_defer_with_no_escalation(self, monkeypatch) -> None:
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: Board(active=[]))

        dispatched: list[str] = []

        def fake_dispatch(action, repo_name, issue_number, board, config, **kwargs):
            dispatched.append(f"{repo_name}#{issue_number}")
            return {
                "dispatched": True,
                "assignment_id": "asn-1",
                "machine": "mac1",
                "detail": "dispatched",
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)

        def alert_must_not_fire(row: StuckRow):
            raise AssertionError("a deferred row must never reach the alert tier")

        config = self._config(max_parallel=5)
        capacity_check = make_investigate_capacity_check(config)
        cause = queue_diagnose.CAUSE_CI_RED
        rows = [_row(f"acme/widgets#{n}", cause) for n in (40, 41, 42)]

        report = sweep(
            rows,
            tier_of=policy_tier_of,
            auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=alert_must_not_fire,
            capacity_check=capacity_check,
        )

        actions = {d.key: d.action for d in report.decisions}
        assert actions["acme/widgets#40"] == "auto-dispatch"
        assert actions["acme/widgets#41"] == "investigate-deferred"
        assert actions["acme/widgets#42"] == "investigate-deferred"
        assert dispatched == ["acme/widgets#40"]

        # #3918: a deferred row's convergence counter DOES bump now — "this
        # cause observed again" is true whether or not this sweep's own
        # budget let it act on that observation — but one sweep is nowhere
        # near `CONVERGENCE_LIMIT`, so neither deferred row escalates yet.
        assert state.board_doctor_row_state("drive-queue", "acme/widgets#41")["count"] == 1
        assert state.board_doctor_row_state("drive-queue", "acme/widgets#42")["count"] == 1
        for d in report.decisions:
            if d.action == "investigate-deferred":
                assert d.escalated is False
        assert state.list_drive_escalations() == []

    def test_the_next_sweep_dispatches_the_deferred_row(self, monkeypatch) -> None:
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: Board(active=[]))

        dispatched: list[str] = []

        def fake_dispatch(action, repo_name, issue_number, board, config, **kwargs):
            dispatched.append(f"{repo_name}#{issue_number}")
            return {
                "dispatched": True,
                "assignment_id": "asn-1",
                "machine": "mac1",
                "detail": "dispatched",
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)

        config = self._config(max_parallel=5)
        cause = queue_diagnose.CAUSE_CI_RED
        rows = [_row(f"acme/widgets#{n}", cause) for n in (40, 41, 42)]

        # First sweep: one gate, built fresh for this sweep (as a real
        # hourly sweep does) — only the first row gets through.
        sweep(
            rows,
            tier_of=policy_tier_of,
            auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False,
            capacity_check=make_investigate_capacity_check(config),
        )
        assert dispatched == ["acme/widgets#40"]

        # Second (hourly) sweep: row 40 has since resolved (no longer part
        # of the stuck set `collect_rows` would hand `sweep`) and its slot
        # is free again — a brand-new gate, same board/config, now lets
        # row 41 through instead of re-dispatching row 40 a second time.
        # This is the actual acceptance criterion: "the next sweep
        # dispatches the next one," not the same row forever.
        rows2 = [_row(f"acme/widgets#{n}", cause) for n in (41, 42)]
        report2 = sweep(
            rows2,
            tier_of=policy_tier_of,
            auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False,
            capacity_check=make_investigate_capacity_check(config),
        )

        actions2 = {d.key: d.action for d in report2.decisions}
        assert actions2["acme/widgets#41"] == "auto-dispatch"
        assert actions2["acme/widgets#42"] == "investigate-deferred"
        assert dispatched == ["acme/widgets#40", "acme/widgets#41"]

    def test_ordinary_work_does_not_count_toward_the_fixit_budget(self, monkeypatch) -> None:
        # The fix-it-leg budget is the doctor's OWN, separate from a
        # repo's `max_parallel` ceiling — an ordinary "work" assignment
        # busy on the repo's normal queue must not starve the investigate
        # tier.
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        busy_board = Board(
            active=[
                Assignment(
                    machine_name="mac1",
                    repo_name="acme/widgets",
                    issue_number=40,
                    issue_title="t",
                    status="running",
                    type="work",
                )
            ]
        )
        monkeypatch.setattr(state, "build_board", lambda: busy_board)

        dispatched: list[str] = []

        def fake_dispatch(action, repo_name, issue_number, board, config, **kwargs):
            dispatched.append(f"{repo_name}#{issue_number}")
            return {
                "dispatched": True,
                "assignment_id": "asn-41",
                "machine": "mac1",
                "detail": "dispatched",
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)

        config = self._config(max_parallel=1)
        capacity_check = make_investigate_capacity_check(config)
        cause = queue_diagnose.CAUSE_CI_RED
        rows = [_row("acme/widgets#41", cause)]

        report = sweep(
            rows,
            tier_of=policy_tier_of,
            auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False,
            capacity_check=capacity_check,
        )

        # `max_parallel=1`, and that single slot already busy with
        # ordinary work: a gate keyed off the repo's throughput ceiling
        # would defer this row; the dedicated budget dispatches it.
        assert report.decisions[0].action == "auto-dispatch"
        assert dispatched == ["acme/widgets#41"]

    def test_a_dispatched_fixit_leg_counts_toward_its_own_budget(self, monkeypatch) -> None:
        # Only a leg THIS doctor dispatched — identified by the
        # `fixit_leg_dispatched` audit event it wrote on its own confirmed
        # dispatch — occupies the dedicated budget.
        from coord.audit import record_audit

        record_audit(
            tier="operational",
            category="board_doctor",
            event_type="fixit_leg_dispatched",
            actor="daemon",
            summary="board-doctor dispatched a fix-it leg",
            repo="acme/widgets",
            issue=40,
            assignment_id="asn-40",
            machine="mac1",
        )
        busy_board = Board(
            active=[
                Assignment(
                    machine_name="mac1",
                    repo_name="acme/widgets",
                    issue_number=40,
                    issue_title="t",
                    status="running",
                    type="work",
                    assignment_id="asn-40",
                )
            ]
        )
        monkeypatch.setattr(state, "build_board", lambda: busy_board)

        def dispatch_must_not_be_called(*args, **kwargs):
            raise AssertionError("an at-capacity repo must not dispatch")

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_be_called
        )

        config = self._config(max_parallel=5)
        capacity_check = make_investigate_capacity_check(config)
        cause = queue_diagnose.CAUSE_CI_RED
        rows = [_row("acme/widgets#41", cause)]

        report = sweep(
            rows,
            tier_of=policy_tier_of,
            auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False,
            capacity_check=capacity_check,
        )

        assert report.decisions[0].action == "investigate-deferred"

    def test_a_non_investigate_cause_is_never_capacity_gated(self) -> None:
        # #3760's C2 allowlist (mechanical fixes) is untouched by the
        # investigate tier's cap — only INVESTIGATE_CAUSES rows ever reach
        # the gate's cap-comparison logic at all.
        config = self._config(max_parallel=1)
        capacity_check = make_investigate_capacity_check(config)
        row = _row("acme/widgets#40", CAUSE_CEILING_BLOCKED_MERGEABLE)

        assert capacity_check(row) is False

    def test_an_unlimited_repo_still_gets_only_its_fixit_budget(
        self, monkeypatch
    ) -> None:
        # `max_parallel=0` means "no per-repo ceiling at all" for ordinary
        # drive-queue throughput — it does NOT buy unlimited fix-it legs.
        # Such a repo still dispatches when its budget is free, and still
        # defers once a leg this doctor started occupies it.
        from coord.audit import record_audit

        config = self._config(max_parallel=0)
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        monkeypatch.setattr(state, "build_board", lambda: Board(active=[]))
        assert make_investigate_capacity_check(config)(row) is False

        record_audit(
            tier="operational",
            category="board_doctor",
            event_type="fixit_leg_dispatched",
            actor="daemon",
            summary="board-doctor dispatched a fix-it leg",
            repo="acme/widgets",
            issue=41,
            assignment_id="asn-41",
            machine="mac1",
        )
        monkeypatch.setattr(
            state,
            "build_board",
            lambda: Board(
                active=[
                    Assignment(
                        machine_name="mac1",
                        repo_name="acme/widgets",
                        issue_number=41,
                        issue_title="t",
                        status="running",
                        type="work",
                        assignment_id="asn-41",
                    )
                ]
            ),
        )
        assert make_investigate_capacity_check(config)(row) is True


class TestDeferredRowEscalates:
    """#3918: a row the investigate tier's capacity gate keeps deferring
    must still escalate once it has recurred for `CONVERGENCE_LIMIT`
    consecutive sweeps — never deferred forever with a frozen counter
    (quadraui#2160: six consecutive hourly sweeps all logged
    `investigate-deferred, count=0`).
    """

    def test_deferral_bumps_the_convergence_counter(self, monkeypatch) -> None:
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        def always_defer(row: StuckRow) -> bool:
            return True

        report = sweep(
            [row],
            tier_of=policy_tier_of,
            auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False,
            capacity_check=always_defer,
        )

        assert report.decisions[0].action == "investigate-deferred"
        assert report.decisions[0].count == 1
        assert state.board_doctor_row_state("drive-queue", "acme/widgets#40")["count"] == 1

    def test_deferral_past_the_convergence_limit_escalates(self, monkeypatch) -> None:
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        def always_defer(row: StuckRow) -> bool:
            return True

        alerted: list[str] = []

        def alert_dispatcher(row: StuckRow) -> bool:
            alerted.append(row.key)
            return True

        last_report = None
        for _ in range(CONVERGENCE_LIMIT):
            last_report = sweep(
                [row],
                tier_of=policy_tier_of,
                auto_dispatchers=AUTO_DISPATCHERS,
                alert_dispatcher=alert_dispatcher,
                capacity_check=always_defer,
            )

        # The first CONVERGENCE_LIMIT - 1 sweeps only bumped the counter;
        # the one that pushes count to CONVERGENCE_LIMIT escalates instead
        # of deferring forever.
        assert alerted == ["acme/widgets#40"]
        decision = last_report.decisions[0]
        assert decision.action == "alert"
        assert decision.escalated is True
        assert decision.count == CONVERGENCE_LIMIT
        assert (
            state.board_doctor_row_state("drive-queue", "acme/widgets#40")["escalated"]
            is True
        )

    def test_a_row_let_through_never_escalates_via_the_deferred_path(
        self, monkeypatch
    ) -> None:
        # A row that is never actually capacity-deferred must not pick up
        # any side effect from the deferred branch at all.
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

        def never_defer(row: StuckRow) -> bool:
            return False

        def alert_must_not_fire(row: StuckRow) -> bool:
            raise AssertionError("a freshly-observed row must not alert yet")

        report = sweep(
            [row],
            tier_of=policy_tier_of,
            auto_dispatchers={queue_diagnose.CAUSE_CI_RED: lambda row: True},
            alert_dispatcher=alert_must_not_fire,
            capacity_check=never_defer,
        )

        assert report.decisions[0].action == "auto-dispatch"
        assert report.decisions[0].count == 1


class TestDispatchConflictFixMechanical:
    """#3918: `queue_diagnose.CAUSE_MERGE_CONFLICT` dispatches the ordinary
    mechanical conflict-fix leg directly (`conflict_fix_dispatch`) rather
    than competing for the investigate tier's shared fix-it-leg budget.
    """

    def test_dispatches_through_the_sweep_action(self, monkeypatch) -> None:
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(state, "build_board", lambda: object())
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {"dispatched": True, "detail": "dispatched conflict-fix-1"},
        )
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_MERGE_CONFLICT)

        assert _dispatch_conflict_fix(row) is True

    def test_a_declined_dispatch_is_a_confirmed_noop_not_an_alert(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(state, "build_board", lambda: object())
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {"dispatched": False, "detail": "no merge-queue entry"},
        )
        row = _row("acme/widgets#40", queue_diagnose.CAUSE_MERGE_CONFLICT)

        assert _dispatch_conflict_fix(row) is False
        # No `drive_escalations` row — a mechanical allow-list action has
        # no alert-fallback of its own, unlike `_investigate`.
        assert state.get_drive_escalation("acme/widgets", 40) is None

    def test_unparseable_key_does_not_raise(self) -> None:
        row = _row("no-hash-separator", queue_diagnose.CAUSE_MERGE_CONFLICT)

        assert _dispatch_conflict_fix(row) is False


class TestFixitLegBudgetConfigKnob:
    """#3889 review / #3902 item 5: `config.board_doctor.fixit_leg_budget`
    must actually reach `_at_fixit_leg_capacity` through `InvestigateCapacityGate`
    — not just exist as an unread knob — in BOTH directions, plus the
    constructor's own fail-closed `except` branch for a value that cannot
    be read as a positive int."""

    @staticmethod
    def _busy_board() -> Board:
        return Board(active=[
            Assignment(
                machine_name="mac1", repo_name="acme/widgets", issue_number=40,
                issue_title="t", status="running", type="work", assignment_id="asn-40",
            )
        ])

    @staticmethod
    def _record_one_fixit_leg_dispatched() -> None:
        from coord.audit import record_audit

        record_audit(
            tier="operational", category="board_doctor",
            event_type="fixit_leg_dispatched", actor="daemon",
            summary="board-doctor dispatched a fix-it leg",
            repo="acme/widgets", issue=40, assignment_id="asn-40", machine="mac1",
        )

    def test_budget_of_one_blocks_a_second_leg(self, monkeypatch) -> None:
        from coord.config import BoardDoctorConfig

        self._record_one_fixit_leg_dispatched()
        monkeypatch.setattr(state, "build_board", self._busy_board)

        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets", max_parallel=5)],
            machines=[], board_doctor=BoardDoctorConfig(fixit_leg_budget=1),
        )
        capacity_check = make_investigate_capacity_check(config)
        row = _row("acme/widgets#41", queue_diagnose.CAUSE_CI_RED)

        # One leg already in flight, budget=1 — at capacity, defer.
        assert capacity_check(row) is True

    def test_budget_of_three_does_not_block_a_second_leg(self, monkeypatch) -> None:
        from coord.config import BoardDoctorConfig

        self._record_one_fixit_leg_dispatched()
        monkeypatch.setattr(state, "build_board", self._busy_board)

        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets", max_parallel=5)],
            machines=[], board_doctor=BoardDoctorConfig(fixit_leg_budget=3),
        )
        capacity_check = make_investigate_capacity_check(config)
        row = _row("acme/widgets#41", queue_diagnose.CAUSE_CI_RED)

        # Same one-in-flight board, but budget=3 — still room; the SAME
        # board state that blocks at budget=1 above must not block here,
        # which is only true if the configured value actually reaches the
        # comparison rather than the hardcoded default being used instead.
        assert capacity_check(row) is False

    def test_an_unreadable_budget_fails_closed_to_the_default(self, monkeypatch) -> None:
        from coord.config import BoardDoctorConfig

        self._record_one_fixit_leg_dispatched()
        monkeypatch.setattr(state, "build_board", self._busy_board)

        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets", max_parallel=5)],
            machines=[], board_doctor=BoardDoctorConfig(),
        )
        # `_parse_board_doctor` already refuses this at config-load time —
        # this bypasses it to pin `InvestigateCapacityGate.__init__`'s own
        # defensive `except` branch directly, for a bad value that somehow
        # reached the dataclass anyway (e.g. a future caller that builds
        # `Config`/`BoardDoctorConfig` by hand, never through the parser).
        config.board_doctor.fixit_leg_budget = "not-an-int"  # type: ignore[assignment]

        capacity_check = make_investigate_capacity_check(config)
        row = _row("acme/widgets#41", queue_diagnose.CAUSE_CI_RED)

        # Fails closed to FIXIT_LEG_BUDGET_DEFAULT (1) — one leg already in
        # flight is therefore at capacity, same as an explicit budget=1.
        assert capacity_check(row) is True


class TestInvestigateConvergence:
    def test_same_row_escalates_once_after_the_convergence_limit(
        self, monkeypatch
    ) -> None:
        # #3769's last acceptance criterion: this is `coord.board_doctor
        # .sweep`'s existing #3758 convergence contract (untouched by this
        # issue) exercised against the real `policy_tier_of` /
        # `AUTO_DISPATCHERS` / `escalation_alert_dispatcher` this module
        # wires in, not a new mechanism — the same row left alone every
        # sweep (drive loop still on it, so `_investigate` never alerts on
        # its own) nonetheless escalates exactly once once the sweep count
        # reaches CONVERGENCE_LIMIT, and stops being handed to
        # `_investigate` at all after that.
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: object())

        calls: list[int] = []

        def fake_dispatch(*args, **kwargs):
            calls.append(1)
            return {
                "dispatched": False,
                "assignment_id": None,
                "machine": None,
                "detail": _IN_FLIGHT_DETAIL,
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)

        escalation_calls: list[StuckRow] = []

        def counting_alert_dispatcher(row: StuckRow):
            escalation_calls.append(row)
            return escalation_alert_dispatcher(row)

        key = "acme/widgets#40"
        cause = queue_diagnose.CAUSE_CI_RED
        for _ in range(5):
            sweep(
                [_row(key, cause)],
                tier_of=policy_tier_of,
                auto_dispatchers=AUTO_DISPATCHERS,
                alert_dispatcher=counting_alert_dispatcher,
                convergence_limit=CONVERGENCE_LIMIT,
            )

        # Sweeps 1-2 dispatch (left alone, no alert); sweep 3 hits the
        # convergence limit and escalates via the alert tier exactly once,
        # bypassing `_investigate` entirely; sweeps 4-5 neither re-dispatch
        # nor re-alert. Counting the alert dispatcher's own calls (not just
        # the end-state escalation row) pins "exactly once", not merely
        # "at least once".
        assert len(calls) == CONVERGENCE_LIMIT - 1
        assert len(escalation_calls) == 1
        row_state = state.board_doctor_row_state("drive-queue", key)
        assert row_state["escalated"] is True

        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None


class TestFinisherTierEnabled:
    """#3835 Trigger A: `_finisher_tier_enabled` mirrors
    `_investigate_tier_enabled`'s three independent gates, but reads the
    `finish`-named fields.
    """

    @staticmethod
    def _config(*, fleet_finish: bool, repo_finish: bool) -> Config:
        from coord.config import BoardDoctorConfig
        from coord.models import BoardDoctorRepoConfig

        return Config(
            repos=[
                Repo(
                    name="acme/widgets",
                    github="acme/widgets",
                    board_doctor=BoardDoctorRepoConfig(finish=repo_finish),
                )
            ],
            machines=[],
            board_doctor=BoardDoctorConfig(finish=fleet_finish),
        )

    def test_disabled_when_repo_has_not_opted_in(self) -> None:
        config = self._config(fleet_finish=True, repo_finish=False)
        assert board_doctor_policy._finisher_tier_enabled("acme/widgets", config) is False

    def test_disabled_when_fleet_switch_is_off(self) -> None:
        config = self._config(fleet_finish=False, repo_finish=True)
        assert board_doctor_policy._finisher_tier_enabled("acme/widgets", config) is False

    def test_enabled_when_both_gates_are_on(self) -> None:
        config = self._config(fleet_finish=True, repo_finish=True)
        assert board_doctor_policy._finisher_tier_enabled("acme/widgets", config) is True

    def test_env_var_kill_switch_overrides_everything(self, monkeypatch) -> None:
        monkeypatch.setenv(board_doctor_policy.NO_FINISHER_ENV_VAR, "1")
        config = self._config(fleet_finish=True, repo_finish=True)
        assert board_doctor_policy._finisher_tier_enabled("acme/widgets", config) is False

    def test_unknown_repo_is_disabled(self) -> None:
        config = self._config(fleet_finish=True, repo_finish=True)
        assert board_doctor_policy._finisher_tier_enabled("no-such-repo", config) is False


class TestStaleRaceTierEnabled:
    """#3859/#4023: `_stale_race_tier_enabled` has the same three-gate shape
    as `_investigate_tier_enabled`/`_finisher_tier_enabled`, reading the
    `stale_race`-named fields — but the per-repo field's polarity is
    flipped (default `True`, a repo opts OUT rather than in), since this
    disposition only orders retries a repo is already exposed to.
    """

    @staticmethod
    def _config(*, fleet_stale_race: bool, repo_stale_race: bool) -> Config:
        from coord.config import BoardDoctorConfig
        from coord.models import BoardDoctorRepoConfig

        return Config(
            repos=[
                Repo(
                    name="acme/widgets",
                    github="acme/widgets",
                    board_doctor=BoardDoctorRepoConfig(stale_race=repo_stale_race),
                )
            ],
            machines=[],
            board_doctor=BoardDoctorConfig(stale_race=fleet_stale_race),
        )

    def test_enabled_by_default_with_no_explicit_config(self) -> None:
        """#4023: a repo that declares no `board_doctor:` block at all, and
        a fleet with no `board_doctor.stale_race:` override, still gets the
        disposition — neither switch requires an explicit opt-in commit to
        coordinator.yml."""
        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")],
            machines=[],
        )
        assert board_doctor_policy._stale_race_tier_enabled("acme/widgets", config) is True

    def test_disabled_when_repo_has_explicitly_opted_out(self) -> None:
        config = self._config(fleet_stale_race=True, repo_stale_race=False)
        assert board_doctor_policy._stale_race_tier_enabled("acme/widgets", config) is False

    def test_disabled_when_fleet_switch_is_off(self) -> None:
        config = self._config(fleet_stale_race=False, repo_stale_race=True)
        assert board_doctor_policy._stale_race_tier_enabled("acme/widgets", config) is False

    def test_enabled_when_both_gates_are_on(self) -> None:
        config = self._config(fleet_stale_race=True, repo_stale_race=True)
        assert board_doctor_policy._stale_race_tier_enabled("acme/widgets", config) is True

    def test_env_var_kill_switch_overrides_everything(self, monkeypatch) -> None:
        monkeypatch.setenv(board_doctor_policy.NO_STALE_RACE_ENV_VAR, "1")
        config = self._config(fleet_stale_race=True, repo_stale_race=True)
        assert board_doctor_policy._stale_race_tier_enabled("acme/widgets", config) is False

    def test_unknown_repo_is_disabled(self) -> None:
        config = self._config(fleet_stale_race=True, repo_stale_race=True)
        assert board_doctor_policy._stale_race_tier_enabled("no-such-repo", config) is False


class TestDispatchNitOnlyFinisher:
    """#3835 Trigger A: `dispatch_nit_only_finisher` is a plain, directly
    called function — not part of the `StuckRow` sweep's
    `ALLOWLIST`/`AUTO_DISPATCHERS` machinery — so it is exercised here
    directly rather than through `sweep`/`policy_tier_of`.
    """


    def test_returns_false_without_dispatching_when_tier_disabled(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            board_doctor_policy, "_finisher_tier_enabled", lambda *a, **k: False
        )

        def dispatch_must_not_be_called(*args, **kwargs):
            raise AssertionError("tier-off must never reach dispatch_sweep_action")

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_be_called
        )
        config = Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])

        result = board_doctor_policy.dispatch_nit_only_finisher(
            "acme/widgets", 40, Board(), config
        )

        assert result is False

    def test_returns_true_when_the_sweep_action_dispatches(self, monkeypatch) -> None:
        monkeypatch.setattr(
            board_doctor_policy, "_finisher_tier_enabled", lambda *a, **k: True
        )
        calls: list[tuple] = []

        def fake_dispatch(action, *args, **kwargs):
            calls.append((action, args, kwargs))
            return {
                "dispatched": True,
                "assignment_id": "asn-1",
                "machine": "mac1",
                "detail": "acme/widgets#40 finisher leg dispatched to mac1",
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)
        config = Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])
        board = Board()

        result = board_doctor_policy.dispatch_nit_only_finisher(
            "acme/widgets", 40, board, config, evidence=("blocking=0",)
        )

        assert result is True
        assert len(calls) == 1
        action, args, kwargs = calls[0]
        assert action == board_doctor_policy._FINISHER_ACTION
        assert args == ("acme/widgets", 40, board, config)
        assert kwargs["cause"] == board_doctor_policy.CAUSE_NIT_ONLY_REQUEST_CHANGES
        assert kwargs["evidence"] == ("blocking=0",)

    def test_returns_false_when_the_sweep_action_declines(self, monkeypatch) -> None:
        monkeypatch.setattr(
            board_doctor_policy, "_finisher_tier_enabled", lambda *a, **k: True
        )
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {
                "dispatched": False,
                "assignment_id": None,
                "machine": None,
                "detail": _IN_FLIGHT_DETAIL,
            },
        )
        config = Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])

        result = board_doctor_policy.dispatch_nit_only_finisher(
            "acme/widgets", 40, Board(), config
        )

        assert result is False


class TestFinisherCapacityCheck:
    """#3837: the finisher tier's per-repo cap, resolved via the same
    shared `_at_repo_capacity` helper the investigate tier's
    `InvestigateCapacityGate` uses, but called inline on every
    `dispatch_nit_only_finisher` call rather than via a gate built once per
    sweep — there is no sweep here, just the one call site.
    """

    @staticmethod
    def _config(max_parallel: int) -> Config:
        from coord.config import BoardDoctorConfig
        from coord.models import BoardDoctorRepoConfig

        return Config(
            repos=[
                Repo(
                    name="acme/widgets",
                    github="acme/widgets",
                    max_parallel=max_parallel,
                    board_doctor=BoardDoctorRepoConfig(finish=True),
                )
            ],
            machines=[],
            board_doctor=BoardDoctorConfig(finish=True),
        )

    def test_at_capacity_does_not_dispatch(self, monkeypatch) -> None:
        busy_board = Board(
            active=[
                Assignment(
                    machine_name="mac1",
                    repo_name="acme/widgets",
                    issue_number=40,
                    issue_title="t",
                    status="running",
                    type="work",
                )
            ]
        )

        def dispatch_must_not_be_called(*args, **kwargs):
            raise AssertionError("an at-capacity repo must not dispatch a finisher leg")

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_be_called
        )
        config = self._config(max_parallel=1)

        result = board_doctor_policy.dispatch_nit_only_finisher(
            "acme/widgets", 41, busy_board, config
        )

        assert result is False

    def test_below_capacity_dispatches(self, monkeypatch) -> None:
        calls: list[tuple] = []

        def fake_dispatch(action, *args, **kwargs):
            calls.append((action, args, kwargs))
            return {
                "dispatched": True,
                "assignment_id": "asn-1",
                "machine": "mac1",
                "detail": "acme/widgets#41 finisher leg dispatched to mac1",
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)
        config = self._config(max_parallel=2)
        board = Board(
            active=[
                Assignment(
                    machine_name="mac1",
                    repo_name="acme/widgets",
                    issue_number=40,
                    issue_title="t",
                    status="running",
                    type="work",
                )
            ]
        )

        result = board_doctor_policy.dispatch_nit_only_finisher(
            "acme/widgets", 41, board, config
        )

        assert result is True
        assert len(calls) == 1

    def test_zero_max_parallel_means_unlimited_not_zero_capacity(self, monkeypatch) -> None:
        # `max_parallel=0` means "no per-repo ceiling at all", mirroring
        # `coord.drive_queue`'s own resolution semantics — never "never
        # dispatch" — same contract the investigate tier's capacity check
        # already guarantees, exercised here against the delegating
        # finisher-tier wrapper instead.
        calls: list[tuple] = []

        def fake_dispatch(action, *args, **kwargs):
            calls.append((action, args, kwargs))
            return {
                "dispatched": True,
                "assignment_id": "asn-1",
                "machine": "mac1",
                "detail": "acme/widgets#41 finisher leg dispatched to mac1",
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)
        config = self._config(max_parallel=0)
        busy_board = Board(
            active=[
                Assignment(
                    machine_name="mac1",
                    repo_name="acme/widgets",
                    issue_number=40,
                    issue_title="t",
                    status="running",
                    type="work",
                )
            ]
        )

        result = board_doctor_policy.dispatch_nit_only_finisher(
            "acme/widgets", 41, busy_board, config
        )

        assert result is True
        assert len(calls) == 1


# ── #3881: investigator recommendation replay ────────────────────────────


class TestRecommendInvestigatorAction:
    """Replays the shape of each historical row #3881's own evidence table
    names, confirming `recommend_investigator_action` names the verb that
    actually fixed it — and that `coord.board_doctor_permissions`'s
    wrapper (not this function) is still the one that decides whether
    acting on that recommendation is safe right now."""

    def test_frozen_blocked_rows_recommend_requeue(self) -> None:
        # quadraui#2035/#2047/#2045/#2051/#2052/#2058/#2059, coord#3875.
        row = _row("acme/widgets#2035", queue_diagnose.CAUSE_NEVER_DISPATCHED)

        assert board_doctor_policy.recommend_investigator_action(row) == "requeue"

    def test_ceiling_blocked_mergeable_recommends_requeue(self) -> None:
        row = _row("acme/widgets#3874b", board_doctor_policy.CAUSE_CEILING_BLOCKED_MERGEABLE)

        assert board_doctor_policy.recommend_investigator_action(row) == "requeue"

    def test_pr_merged_recommends_mark_done(self) -> None:
        # quadraui#2038: merged by hand, the queue slot still held.
        row = _row("acme/widgets#2038", queue_diagnose.CAUSE_PR_MERGED)

        assert board_doctor_policy.recommend_investigator_action(row) == "mark_done"

    def test_baseline_red_recommends_integration_fix(self) -> None:
        # coord#3870: a repo-wide baseline-red streak.
        row = _row("acme/widgets#0", board_doctor_policy.CAUSE_BASELINE_RED)

        assert board_doctor_policy.recommend_investigator_action(row) == "integration_fix"

    def test_a_cause_with_no_mechanical_recommendation_is_judgment_not_a_guess(self) -> None:
        # A gate-blocked HUMAN_REQUIRED latch is only sometimes a
        # clear_latch candidate (conflict-fix-retry-cap + rebaseable) —
        # this function must not guess that it always is.
        row = _row("acme/widgets#2034", queue_diagnose.CAUSE_GATE_BLOCKED)

        assert board_doctor_policy.recommend_investigator_action(row) is None

    def test_every_recommended_verb_is_in_the_investigators_closed_set(self) -> None:
        from coord.board_doctor_permissions import INVESTIGATOR_ACTIONS

        for verb in board_doctor_policy.INVESTIGATOR_RECOMMENDED_ACTION.values():
            assert verb in INVESTIGATOR_ACTIONS

    def test_recommendation_alone_does_not_bypass_the_wrappers_own_precondition(
        self,
    ) -> None:
        # coord#3875's already-requeued-by-the-time-we-looked shape: the
        # recommendation still names "requeue", but the row is no longer
        # queued (a human, or an earlier sweep, already handled it) — the
        # wrapper must refuse cleanly rather than trust the recommendation.
        from coord import state
        from coord.board_doctor_permissions import investigator_requeue

        row = _row("acme/widgets#3875", queue_diagnose.CAUSE_NEVER_DISPATCHED)
        assert board_doctor_policy.recommend_investigator_action(row) == "requeue"
        assert state.get_drive_queue_entry("acme/widgets", 3875) is None

        result = investigator_requeue(
            "acme/widgets", 3875, Board(), reason="recommended requeue, already gone",
        )

        assert result["acted"] is False
        assert "not in the drive queue" in result["detail"]


# ── #3887 (#3875 ask A): the sweep applies the commonest queue repairs ─────
# itself, via the SAME #3881 wrapper, with no agent session and no
# `max_parallel` slot — replaying the cases the issue's own evidence table
# names.


class TestMergeQueueRowHeadUnmovedAndStalePendingClassification:
    """`coord.board_doctor.merge_queue_rows`'s two #3887 refinements: a
    sharper reading of live evidence it already has (the HUMAN_REQUIRED
    head-unmoved shape), and a first classification for a shape it
    otherwise never looks at at all (a PENDING entry stale since its last
    attempt)."""

    @staticmethod
    def _entry(**overrides):
        from coord import merge_queue as mq

        base = dict(
            assignment_id="w1", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-1-fix", target_branch="main", issue_number=1,
            issue_title="Fix the thing",
        )
        base.update(overrides)
        return mq.QueuedMerge(**base)

    def test_head_unmoved_human_required_gets_the_sharper_cause(self) -> None:
        from coord import merge_queue as mq

        entry = self._entry(
            state=mq.HUMAN_REQUIRED,
            error=(
                f"conflict-fix failed; the {mq.CONFLICT_FIX_HEAD_UNMOVED_SIGNAL} "
                "(still deadbeef) — the push appears to be missing, and a "
                "fresh automated conflict-fix could not be dispatched"
            ),
        )

        rows = merge_queue_rows([entry])

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_CONFLICT_FIX_HEAD_UNMOVED

    def test_ordinary_human_required_keeps_the_generic_cause(self) -> None:
        from coord import merge_queue as mq

        entry = self._entry(state=mq.HUMAN_REQUIRED, error="conflict-fix worker did not resolve")

        rows = merge_queue_rows([entry])

        assert len(rows) == 1
        assert rows[0].cause == queue_diagnose.CAUSE_GATE_BLOCKED

    def test_stale_pending_entry_gets_flagged(self) -> None:
        from coord import merge_queue as mq

        entry = self._entry(state=mq.PENDING, last_attempt=1000.0)

        rows = merge_queue_rows([entry], now=1000.0 + MERGE_PENDING_STALE_AFTER_SECONDS)

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_MERGE_PENDING_STUCK

    def test_freshly_attempted_pending_entry_is_not_this_doctors_problem(self) -> None:
        # Waiting its ordinary turn — must never be flagged, or every
        # routine PENDING row would alert after a few sweeps.
        from coord import merge_queue as mq

        entry = self._entry(state=mq.PENDING, last_attempt=1000.0)

        rows = merge_queue_rows([entry], now=1000.0 + 60.0)

        assert rows == []

    def test_pending_entry_never_attempted_is_not_this_doctors_problem(self) -> None:
        from coord import merge_queue as mq

        entry = self._entry(state=mq.PENDING, last_attempt=None)

        rows = merge_queue_rows([entry], now=1_000_000.0)

        assert rows == []

    def test_stale_merging_entry_gets_flagged(self) -> None:
        """#4332 (follow-up on #4120's own "Expected #1"): a row still
        `merging` past the staleness floor means the single `process()`
        call that set `state=MERGING`/`last_attempt=now` right before
        attempting the merge never returned — a crash, not a live
        attempt — so it gets the SAME `CAUSE_MERGE_PENDING_STUCK`
        candidate a stale `pending` row does, not silence."""
        from coord import merge_queue as mq

        entry = self._entry(state=mq.MERGING, last_attempt=1000.0)

        rows = merge_queue_rows([entry], now=1000.0 + MERGE_PENDING_STALE_AFTER_SECONDS)

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_MERGE_PENDING_STUCK

    def test_freshly_attempted_merging_entry_is_not_this_doctors_problem(self) -> None:
        # A merge attempt that is still genuinely in flight — must never
        # be flagged just because its state happens to read `merging`.
        from coord import merge_queue as mq

        entry = self._entry(state=mq.MERGING, last_attempt=1000.0)

        rows = merge_queue_rows([entry], now=1000.0 + 60.0)

        assert rows == []

    def test_merging_entry_never_attempted_is_not_this_doctors_problem(self) -> None:
        from coord import merge_queue as mq

        entry = self._entry(state=mq.MERGING, last_attempt=None)

        rows = merge_queue_rows([entry], now=1_000_000.0)

        assert rows == []


class TestConfirmMergePendingStuck:
    """#3887 review: `merge_queue_rows`'s ``last_attempt``-staleness read is
    only a cheap candidate filter — it fires on two healthy shapes
    (CI re-running after a conflict-fix rebase; a row deferred behind
    another entry's #3886 per-repo merge-gate reservation) that are not
    actually stuck. `_confirm_merge_pending_stuck` re-confirms live via
    `coord.merge_queue.entry_gate_status` before the cause survives."""

    @staticmethod
    def _entry(**overrides):
        from coord import merge_queue as mq

        base = dict(
            assignment_id="w2045", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2045-fix", target_branch="main", issue_number=2045,
            issue_title="Fix the thing", state=mq.PENDING, last_attempt=1000.0,
            # No open PR and an explicit, gate-free required_gates list:
            # keeps `entry_gate_status` hermetic (no `gh` call at all) so
            # these tests exercise the LIVE-CONFIRM CONTROL FLOW, not a
            # live network read.
            pr_number=None, required_gates=["merge"],
        )
        base.update(overrides)
        return mq.QueuedMerge(**base)

    @staticmethod
    def _row() -> StuckRow:
        return StuckRow(
            queue="merge-queue", key="acme/widgets#2045", state="pending",
            cause=CAUSE_MERGE_PENDING_STUCK, confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(), fresh=True,
        )

    def test_keeps_the_cause_when_the_live_gate_reads_ready(self) -> None:
        entry = self._entry()
        confirmed = _confirm_merge_pending_stuck(
            [self._row()], [entry], board=Board(), config=_widgets_config(),
        )
        assert len(confirmed) == 1
        assert confirmed[0].cause == CAUSE_MERGE_PENDING_STUCK

    def test_keeps_the_cause_for_a_merging_candidate_when_the_live_gate_reads_ready(
        self,
    ) -> None:
        """#4332: `_entry_gate_status` never reads the entry's own stored
        ``state`` (see its docstring) — a candidate `merge_queue_rows`
        minted off a stale ``merging`` row is confirmed through the exact
        same live re-check as a stale ``pending`` one."""
        from coord import merge_queue as mq

        entry = self._entry(state=mq.MERGING)
        confirmed = _confirm_merge_pending_stuck(
            [self._row()], [entry], board=Board(), config=_widgets_config(),
        )
        assert len(confirmed) == 1
        assert confirmed[0].cause == CAUSE_MERGE_PENDING_STUCK

    def test_drops_the_row_when_deferred_behind_a_merge_gate_reservation(self) -> None:
        # #3886: a DIFFERENT entry in the same repo holds the reservation —
        # `last_attempt` is stale only because this row has been correctly
        # waiting its turn, not because the merge tick is missing it.
        from coord.state import reserve_merge_slot

        entry = self._entry()
        assert reserve_merge_slot("acme/widgets", "acme/widgets#9999", 3600.0)

        confirmed = _confirm_merge_pending_stuck(
            [self._row()], [entry], board=Board(), config=_widgets_config(),
        )
        assert confirmed == []

    def test_drops_the_row_when_no_matching_entry_is_found(self) -> None:
        confirmed = _confirm_merge_pending_stuck(
            [self._row()], [], board=Board(), config=_widgets_config(),
        )
        assert confirmed == []

    def test_drops_the_row_when_the_live_confirm_raises(self, monkeypatch) -> None:
        def _boom(*a, **k):
            raise RuntimeError("gh hiccup")

        monkeypatch.setattr("coord.merge_queue.entry_gate_status", _boom)

        entry = self._entry()
        confirmed = _confirm_merge_pending_stuck(
            [self._row()], [entry], board=Board(), config=_widgets_config(),
        )
        assert confirmed == []

    def test_leaves_other_causes_and_queues_untouched(self) -> None:
        other = _row("acme/widgets#1", queue_diagnose.CAUSE_PR_MERGED, queue="drive-queue")
        confirmed = _confirm_merge_pending_stuck(
            [other], [], board=Board(), config=_widgets_config(),
        )
        assert confirmed == [other]

    def test_confirms_the_row_on_a_verdictless_ci_failure_with_everything_else_clear(
        self, monkeypatch,
    ) -> None:
        """#4120 (quadraui#3009): every gate `entry_gate_status` checks
        before CI already read clear — only its `CI_FAILED_PREFIX` block
        remains — and the failing check is classified verdictless (never
        assigned a runner). This is NOT `PLAN_READY`, but it is the exact
        shape a live drive's own #1892 auto-rerun would already have
        handled; this sweep must confirm it too, so a dead drive does not
        leave it permanently stuck."""
        from coord import merge_queue as mq
        from coord.ci_store import JobRun

        entry = self._entry(pr_number=42)
        monkeypatch.setattr(
            mq, "entry_gate_status",
            lambda *a, **k: (
                mq.PLAN_BLOCKED,
                f"{mq.CI_FAILED_PREFIX} wheel (macos-latest) (cancelled)",
            ),
        )

        class _FakeCi:
            is_available = True

            def list_checks_for_pr(self, repo, number):
                return [
                    CheckRun(
                        name="wheel (macos-latest)", status="completed",
                        conclusion="cancelled", url="", run_id="999",
                        started_at=None, completed_at=None,
                    ),
                ]

            def list_jobs_for_run(self, repo, run_id):
                return [
                    JobRun(
                        name="wheel (macos-latest)", conclusion="cancelled",
                        runner_name="", steps=[],
                    ),
                ]

        monkeypatch.setattr("coord.ci_store.build_ci_store", lambda *a, **k: _FakeCi())

        confirmed = _confirm_merge_pending_stuck(
            [self._row()], [entry], board=Board(), config=_widgets_config(),
        )

        assert len(confirmed) == 1
        assert confirmed[0].cause == CAUSE_MERGE_PENDING_STUCK
        assert any("#4120" in e for e in confirmed[0].evidence)

    def test_does_not_confirm_a_plain_ci_failed_block_that_is_not_verdictless(
        self, monkeypatch,
    ) -> None:
        """A genuinely red check (a real test failure, not a never-assigned
        runner) must NOT be confirmed by the #4120 fallback — only
        `coord.merge_queue.ci_infra_reason` saying so makes this row safe
        to hand to `process()` outside a live drive."""
        from coord import merge_queue as mq
        from coord.ci_store import JobRun, JobStep

        entry = self._entry(pr_number=42)
        monkeypatch.setattr(
            mq, "entry_gate_status",
            lambda *a, **k: (
                mq.PLAN_BLOCKED,
                f"{mq.CI_FAILED_PREFIX} pytest (failure)",
            ),
        )

        class _FakeCi:
            is_available = True

            def list_checks_for_pr(self, repo, number):
                return [
                    CheckRun(
                        name="pytest", status="completed", conclusion="failure",
                        url="", run_id="999", started_at=None, completed_at=None,
                    ),
                ]

            def list_jobs_for_run(self, repo, run_id):
                return [
                    JobRun(
                        name="pytest", conclusion="failure", runner_name="r1",
                        steps=[JobStep(name="Run pytest", conclusion="failure")],
                    ),
                ]

        monkeypatch.setattr("coord.ci_store.build_ci_store", lambda *a, **k: _FakeCi())

        confirmed = _confirm_merge_pending_stuck(
            [self._row()], [entry], board=Board(), config=_widgets_config(),
        )

        assert confirmed == []


class TestReclassifyStaleLatch:
    """#3887 case 2, quadraui#2034: a CONFLICT/HUMAN_REQUIRED merge-queue
    row whose approval is already confirmed bound to the current branch
    content gets promoted to the mechanical `clear_latch` cause — a row
    whose approval is NOT confirmed, or a drive-queue row carrying the
    same cause NAME by coincidence, is left alone."""

    @staticmethod
    def _merge_row(cause: str) -> StuckRow:
        return StuckRow(
            queue="merge-queue",
            key="acme/widgets#2034",
            state="human_required",
            cause=cause,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=("merge_queue.state=human_required",),
            fresh=True,
        )

    @staticmethod
    def _entry():
        from coord import merge_queue as mq

        return mq.QueuedMerge(
            assignment_id="w1", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2034-fix", target_branch="main", issue_number=2034,
            issue_title="Fix the thing", state=mq.HUMAN_REQUIRED,
        )

    def test_promotes_once_approval_is_bound_to_current_content(self, monkeypatch) -> None:
        from coord import merge_queue as mq

        entry = self._entry()
        monkeypatch.setattr(mq, "has_approved_review", lambda *a, **k: True)
        row = self._merge_row(queue_diagnose.CAUSE_GATE_BLOCKED)

        reclassified = _reclassify_stale_latch(
            [row], [entry], board=Board(), config=Config(repos=[], machines=[]),
        )

        assert reclassified[0].cause == CAUSE_LATCH_STALE_MERGEABLE

    def test_leaves_the_row_alone_when_approval_is_not_bound(self, monkeypatch) -> None:
        from coord import merge_queue as mq

        entry = self._entry()
        monkeypatch.setattr(mq, "has_approved_review", lambda *a, **k: False)
        row = self._merge_row(queue_diagnose.CAUSE_MERGE_CONFLICT)

        reclassified = _reclassify_stale_latch(
            [row], [entry], board=Board(), config=Config(repos=[], machines=[]),
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_MERGE_CONFLICT

    def test_never_promotes_a_genuine_live_conflict_even_with_bound_approval(
        self, monkeypatch,
    ) -> None:
        # #3887 review: CAUSE_MERGE_CONFLICT means GitHub's own live
        # `mergeable is False` reading — approval bound to current content
        # does not establish that a REAL conflict has cleared, so this row
        # must keep CAUSE_MERGE_CONFLICT (and its own #3769 investigate-lane
        # conflict-fix remediation) rather than being relabelled into the
        # mechanical `clear_latch` dead end, even when approval is bound.
        from coord import merge_queue as mq

        entry = self._entry()
        monkeypatch.setattr(mq, "has_approved_review", lambda *a, **k: True)
        row = self._merge_row(queue_diagnose.CAUSE_MERGE_CONFLICT)

        reclassified = _reclassify_stale_latch(
            [row], [entry], board=Board(), config=Config(repos=[], machines=[]),
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_MERGE_CONFLICT
        # Still routes to its own #3918 mechanical conflict-fix dispatch,
        # not the `clear_latch` allowlist entry this reclassifier would
        # otherwise promote a stale, non-conflict latch to — the whole
        # point of not relabelling it.
        assert ALLOWLIST.get(queue_diagnose.CAUSE_MERGE_CONFLICT) == "conflict_fix_dispatch"
        assert ALLOWLIST.get(queue_diagnose.CAUSE_MERGE_CONFLICT) != "clear_latch"
        assert policy_tier_of(queue_diagnose.CAUSE_MERGE_CONFLICT) == TIER_AUTO

    def test_never_touches_a_drive_queue_row_with_the_same_cause_name(self, monkeypatch) -> None:
        from coord import merge_queue as mq

        entry = self._entry()
        monkeypatch.setattr(mq, "has_approved_review", lambda *a, **k: True)
        row = StuckRow(
            queue="drive-queue",
            key="acme/widgets#2034",
            state="blocked",
            cause=queue_diagnose.CAUSE_GATE_BLOCKED,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(),
            fresh=True,
        )

        reclassified = _reclassify_stale_latch(
            [row], [entry], board=Board(), config=Config(repos=[], machines=[]),
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_GATE_BLOCKED


def _widgets_config() -> Config:
    repo = Repo(
        name="acme/widgets", github="acme/widgets",
        default_branch="main", test_command="pytest",
    )
    return Config(
        repos=[repo],
        machines=[
            Machine(
                name="laptop", host="laptop.tail",
                repos=["acme/widgets"], repo_paths={"acme/widgets": "/work"},
            ),
        ],
    )


class TestClearStaleLatchEndToEnd:
    """#3887 case 2: the sweep clears a stale latch itself, via the SAME
    #3881 wrapper a human-attended investigator session would use."""

    def test_clears_the_latch_in_one_sweep(self, monkeypatch) -> None:
        from coord import merge_queue as mq
        from coord.audit import query_audit_log

        entry = mq.QueuedMerge(
            assignment_id="w2034", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2034-fix", target_branch="main", issue_number=2034,
            issue_title="Fix the thing", state=mq.HUMAN_REQUIRED, pr_number=9,
        )
        mq.save_queue([entry])

        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())
        monkeypatch.setattr(mq, "has_approved_review", lambda *a, **k: True)
        captured: dict = {}

        def _fake_reconcile(gh_ops, **kwargs):
            captured.update(kwargs)
            return [mq.MergeEvent(entry, "reopened", "cleared for real")]

        monkeypatch.setattr(mq, "reconcile_conflict_entries", _fake_reconcile)

        row = StuckRow(
            queue="merge-queue", key="acme/widgets#2034", state="human_required",
            cause=CAUSE_LATCH_STALE_MERGEABLE, confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(), fresh=True,
        )

        report = sweep(
            [row], tier_of=policy_tier_of, auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False, sweep_id="sweep-2034-latch",
        )

        assert report.decisions[0].tier == TIER_AUTO
        assert report.decisions[0].action == "auto-dispatch"

        # #3887 review: the audit ROW itself, not just the kwarg this
        # dispatcher passed, must carry the sweep's own attribution.
        log = query_audit_log(event_type="investigator_clear_latch", repo="acme/widgets", issue=2034)
        assert len(log["entries"]) == 1
        assert log["entries"][0]["actor"] == "sweep"
        # #3902 review: pin the `only=` SCOPE itself — a caller that
        # dropped it (or named the wrong row) would pass this test as
        # written before this assertion.
        assert captured.get("only") == ("acme/widgets", 2034)

    def test_a_second_sweep_on_the_same_row_is_a_noop(self, monkeypatch) -> None:
        # Once cleared, `reconcile_conflict_entries` no longer returns an
        # event for this row (it is PENDING, not latched) — a second sweep
        # pass re-handed the SAME StuckRow (production would have stopped
        # classifying this cause for it by now; this pins the handler's
        # own idempotence regardless) must not re-mutate or re-report it.
        from coord import merge_queue as mq

        entry = mq.QueuedMerge(
            assignment_id="w2034b", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2034b-fix", target_branch="main", issue_number=20342,
            issue_title="Fix the thing", state=mq.HUMAN_REQUIRED, pr_number=9,
        )
        mq.save_queue([entry])

        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())
        monkeypatch.setattr(mq, "has_approved_review", lambda *a, **k: True)
        reconcile_only_calls: list = []

        def _reconcile(gh_ops, **kwargs):
            reconcile_only_calls.append(kwargs.get("only"))
            queue = mq.load_queue()
            live = next(e for e in queue if e.assignment_id == "w2034b")
            if live.state != mq.HUMAN_REQUIRED:
                return []
            live.state = mq.PENDING
            mq.save_queue(queue)
            return [mq.MergeEvent(live, "reopened", "cleared for real")]

        monkeypatch.setattr(mq, "reconcile_conflict_entries", _reconcile)

        row = StuckRow(
            queue="merge-queue", key="acme/widgets#20342", state="human_required",
            cause=CAUSE_LATCH_STALE_MERGEABLE, confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(), fresh=True,
        )

        first = sweep(
            [row], tier_of=policy_tier_of, auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False, sweep_id="sweep-20342-latch-first",
        )
        assert first.decisions[0].action == "auto-dispatch"
        assert mq.load_queue()[0].state == mq.PENDING
        # #3902 review: pin the `only=` SCOPE this dispatcher passed, not
        # merely that the fake tolerated whatever kwarg arrived.
        assert reconcile_only_calls[-1] == ("acme/widgets", 20342)

        second = sweep(
            [row], tier_of=policy_tier_of, auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False, sweep_id="sweep-20342-latch-second",
        )
        assert second.decisions[0].action == "auto-dispatch-noop"
        assert mq.load_queue()[0].state == mq.PENDING

    def test_already_fixed_when_we_act_refuses_with_no_write(self, monkeypatch) -> None:
        # A human (or an earlier sweep) already un-latched this row by the
        # time this one acts — no write, no false success.
        from coord import merge_queue as mq

        entry = mq.QueuedMerge(
            assignment_id="w2035", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2035-fix", target_branch="main", issue_number=2035,
            issue_title="Fix the thing", state=mq.PENDING,
        )
        mq.save_queue([entry])
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        row = StuckRow(
            queue="merge-queue", key="acme/widgets#2035", state="human_required",
            cause=CAUSE_LATCH_STALE_MERGEABLE, confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(), fresh=True,
        )

        report = sweep(
            [row], tier_of=policy_tier_of, auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False, sweep_id="sweep-2035-already-fixed",
        )

        assert report.decisions[0].action == "auto-dispatch-noop"
        assert mq.load_queue()[0].state == mq.PENDING


class TestMergePendingStuckEndToEnd:
    """#3887 case 5: the sweep merges a stale, green/approved PENDING row
    itself, via plain `coord merge --only` (#3881's wrapper)."""

    def test_merges_a_stale_pending_green_approved_row(self, monkeypatch) -> None:
        from coord import merge_queue as mq
        from coord.audit import query_audit_log

        entry = mq.QueuedMerge(
            assignment_id="w2045", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2045-fix", target_branch="main", issue_number=2045,
            issue_title="Fix the thing", state=mq.PENDING, last_attempt=1.0,
        )
        mq.save_queue([entry])

        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())
        monkeypatch.setattr(mq, "has_approved_review", lambda *a, **k: True)
        monkeypatch.setattr(
            mq, "process",
            lambda items, gh_ops, **kwargs: [mq.MergeEvent(entry, "merged", "merged cleanly")],
        )

        row = StuckRow(
            queue="merge-queue", key="acme/widgets#2045", state="pending",
            cause=CAUSE_MERGE_PENDING_STUCK, confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(), fresh=True,
        )

        report = sweep(
            [row], tier_of=policy_tier_of, auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False, sweep_id="sweep-2045-pending",
        )

        assert report.decisions[0].tier == TIER_AUTO
        assert report.decisions[0].action == "auto-dispatch"

        # #3887 review: the audit ROW itself, not just the kwarg this
        # dispatcher passed, must carry the sweep's own attribution.
        log = query_audit_log(event_type="investigator_merge", repo="acme/widgets", issue=2045)
        assert len(log["entries"]) == 1
        assert log["entries"][0]["actor"] == "sweep"

    def test_already_fixed_when_we_act_refuses_with_no_write(self, monkeypatch) -> None:
        # The row merged (by the daemon's own ordinary tick) between this
        # sweep's diagnosis and its act — `investigator_merge`'s own
        # `entry.state != PENDING` precondition refuses cleanly.
        from coord import merge_queue as mq

        entry = mq.QueuedMerge(
            assignment_id="w2046", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2046-fix", target_branch="main", issue_number=2046,
            issue_title="Fix the thing", state=mq.MERGED, last_attempt=1.0,
        )
        mq.save_queue([entry])
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        row = StuckRow(
            queue="merge-queue", key="acme/widgets#2046", state="pending",
            cause=CAUSE_MERGE_PENDING_STUCK, confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(), fresh=True,
        )

        report = sweep(
            [row], tier_of=policy_tier_of, auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False, sweep_id="sweep-2046-already-fixed",
        )

        assert report.decisions[0].action == "auto-dispatch-noop"
        assert mq.load_queue()[0].state == mq.MERGED


class TestRedispatchHeadUnmovedConflictFixEndToEnd:
    """#3887 case 3, pairs with #3871: the periodic net for #3871's own
    synchronous completion-time redispatch, for when that one-shot
    attempt had no capable machine right then — still within the SAME
    retry cap, never a fresh budget."""

    def test_redispatches_within_the_existing_retry_cap(self, monkeypatch) -> None:
        from coord import merge_queue as mq

        entry = mq.QueuedMerge(
            assignment_id="w2059", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2059-fix", target_branch="main", issue_number=2059,
            issue_title="Fix the thing", state=mq.HUMAN_REQUIRED,
            error=(
                f"conflict-fix failed; the {mq.CONFLICT_FIX_HEAD_UNMOVED_SIGNAL} "
                "(still deadbeef) — the push appears to be missing, and a "
                "fresh automated conflict-fix could not be dispatched"
            ),
        )
        mq.save_queue([entry])
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        fake_fix = Assignment(
            machine_name="laptop", repo_name="acme/widgets", issue_number=2059,
            issue_title="t", assignment_id="fix-2", type="conflict-fix", status="pending",
        )
        monkeypatch.setattr(
            "coord.conflict_fix.dispatch_conflict_fix",
            lambda entry_, board, config, **kwargs: fake_fix,
        )

        row = StuckRow(
            queue="merge-queue", key="acme/widgets#2059", state="human_required",
            cause=CAUSE_CONFLICT_FIX_HEAD_UNMOVED, confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(), fresh=True,
        )

        report = sweep(
            [row], tier_of=policy_tier_of, auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False, sweep_id="sweep-2059-head-unmoved",
        )

        assert report.decisions[0].tier == TIER_AUTO
        assert report.decisions[0].action == "auto-dispatch"
        after = mq.load_queue()[0]
        assert after.state == mq.CONFLICT
        assert "fix-2" in after.error

    def test_already_fixed_when_we_act_refuses_with_no_write(self, monkeypatch) -> None:
        # #3871's own synchronous redispatch already fired by the time
        # this sweep acts — the row is no longer the head-unmoved shape,
        # so the periodic net must not attempt a second dispatch.
        from coord import merge_queue as mq

        entry = mq.QueuedMerge(
            assignment_id="w2060", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2060-fix", target_branch="main", issue_number=2060,
            issue_title="Fix the thing", state=mq.CONFLICT,
            error="conflict-fix failed",
        )
        mq.save_queue([entry])
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        def _must_not_dispatch(*a, **k):
            raise AssertionError(
                "must not attempt a redispatch once the row is no longer "
                "the head-unmoved HUMAN_REQUIRED shape"
            )

        monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", _must_not_dispatch)

        row = StuckRow(
            queue="merge-queue", key="acme/widgets#2060", state="conflict",
            cause=CAUSE_CONFLICT_FIX_HEAD_UNMOVED, confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(), fresh=True,
        )

        report = sweep(
            [row], tier_of=policy_tier_of, auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=lambda row: False, sweep_id="sweep-2060-already-fixed",
        )

        assert report.decisions[0].action == "auto-dispatch-noop"
        assert mq.load_queue()[0].state == mq.CONFLICT


class TestMechanicalRepairsAuditAsSweep:
    """#3887 acceptance: audit events this module's four new/changed
    dispatchers write must carry ``actor="sweep"`` — never
    ``"board_doctor_investigator"`` (the human-attended CLI's own
    attribution) — so #3875's outcome tracking credits the doctor, not a
    session that never ran."""

    def test_reconcile_merged_row_dispatches_mark_done_as_sweep(self, monkeypatch) -> None:
        captured: dict = {}

        def fake_dispatch(action, repo_name, issue_number, *args, **kwargs):
            captured["action"] = action
            captured["actor"] = kwargs.get("actor")
            return {"acted": True, "action": action, "repo": repo_name, "issue": issue_number, "detail": "ok"}

        monkeypatch.setattr(board_doctor_policy, "dispatch_investigator_action", fake_dispatch)
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        row = _row("acme/widgets#1", queue_diagnose.CAUSE_PR_MERGED, queue="drive-queue")
        assert _reconcile_merged_row(row) is True
        assert captured["action"] == "mark_done"
        assert captured["actor"] == "sweep"

    def test_reconcile_merged_row_real_dispatch_audits_mark_done_as_sweep(
        self, monkeypatch,
    ) -> None:
        # #3902 review: the test above only confirms `dispatch_investigator_
        # action` was CALLED with `actor="sweep"` — it mocks the dispatcher
        # itself, so it can never catch a bug in `_investigator_result`'s own
        # audit write. This drives the REAL `dispatch_investigator_action` →
        # `investigator_mark_done` → `_investigator_result` path and reads
        # the audit ROW back, mirroring the clear_latch/merge end-to-end
        # tests below.
        from coord import github_ops
        from coord.audit import query_audit_log

        assignment = Assignment(
            machine_name="laptop", repo_name="acme/widgets", issue_number=82,
            issue_title="t", status="done", type="work", branch="issue-82-fix",
            assignment_id="w82",
        )
        board = Board(completed=[assignment])
        monkeypatch.setattr(github_ops, "work_is_terminal", lambda *a, **k: True)
        monkeypatch.setattr(github_ops, "list_open_prs", lambda repo: [])
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())
        monkeypatch.setattr(state, "build_board", lambda: board)

        row = _row("acme/widgets#82", queue_diagnose.CAUSE_PR_MERGED, queue="drive-queue")
        assert _reconcile_merged_row(row) is True

        log = query_audit_log(event_type="investigator_mark_done", repo="acme/widgets", issue=82)
        assert len(log["entries"]) == 1
        assert log["entries"][0]["actor"] == "sweep"

    def test_clear_stale_latch_dispatches_clear_latch_as_sweep(self, monkeypatch) -> None:
        captured: dict = {}

        def fake_dispatch(action, repo_name, issue_number, *args, **kwargs):
            captured["action"] = action
            captured["actor"] = kwargs.get("actor")
            return {"acted": True, "action": action, "repo": repo_name, "issue": issue_number, "detail": "ok"}

        monkeypatch.setattr(board_doctor_policy, "dispatch_investigator_action", fake_dispatch)
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        row = _row("acme/widgets#2034", CAUSE_LATCH_STALE_MERGEABLE, queue="merge-queue")
        assert _clear_stale_latch(row) is True
        assert captured["action"] == "clear_latch"
        assert captured["actor"] == "sweep"

    def test_merge_pending_stuck_dispatches_merge_as_sweep(self, monkeypatch) -> None:
        captured: dict = {}

        def fake_dispatch(action, repo_name, issue_number, *args, **kwargs):
            captured["action"] = action
            captured["actor"] = kwargs.get("actor")
            captured["allow_fix_dispatch"] = kwargs.get("allow_fix_dispatch")
            return {"acted": True, "action": action, "repo": repo_name, "issue": issue_number, "detail": "ok"}

        monkeypatch.setattr(board_doctor_policy, "dispatch_investigator_action", fake_dispatch)
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        row = _row("acme/widgets#2045", CAUSE_MERGE_PENDING_STUCK, queue="merge-queue")
        assert _merge_pending_stuck_row(row) is True
        assert captured["action"] == "merge"
        assert captured["actor"] == "sweep"
        # #3902 item 3: this unattended mechanical-tier caller must pass
        # `allow_fix_dispatch=False` — never routed through
        # `InvestigateCapacityGate`/`fixit_leg_budget`, so it must not let
        # `investigator_merge`'s own post-merge fan-out start a leg.
        assert captured["allow_fix_dispatch"] is False

    def test_redispatch_head_unmoved_conflict_fix_audits_as_sweep(self, monkeypatch) -> None:
        # No #3881 investigator verb exists for this shape (#3871 built it
        # as a sweep-only primitive), so this one dispatches via
        # `dispatch_sweep_action` and audits itself, directly, with
        # ``actor="sweep"`` — not through `_investigator_result` at all.
        # Drives the real handler (not a mocked dispatch boundary, unlike
        # the three tests above) so the audit row under test is the one
        # `sweep_redispatch_head_unmoved_conflict_fix` itself writes.
        from coord import merge_queue as mq
        from coord.audit import query_audit_log

        entry = mq.QueuedMerge(
            assignment_id="w2059", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2059-fix", target_branch="main", issue_number=2059,
            issue_title="Fix the thing", state=mq.HUMAN_REQUIRED,
            error=(
                f"conflict-fix failed; the {mq.CONFLICT_FIX_HEAD_UNMOVED_SIGNAL} "
                "(still deadbeef) — the push appears to be missing, and a "
                "fresh automated conflict-fix could not be dispatched"
            ),
        )
        mq.save_queue([entry])
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())
        fake_fix = Assignment(
            machine_name="laptop", repo_name="acme/widgets", issue_number=2059,
            issue_title="t", assignment_id="fix-2", type="conflict-fix", status="pending",
        )
        monkeypatch.setattr(
            "coord.conflict_fix.dispatch_conflict_fix",
            lambda entry_, board, config, **kwargs: fake_fix,
        )

        row = _row("acme/widgets#2059", CAUSE_CONFLICT_FIX_HEAD_UNMOVED, queue="merge-queue")
        assert _redispatch_head_unmoved_conflict_fix(row) is True

        log = query_audit_log(event_type="conflict_fix_redispatched", repo="acme/widgets", issue=2059)
        assert len(log["entries"]) == 1
        assert log["entries"][0]["actor"] == "sweep"


class TestMechanicalDispatchersNeverAbortTheSweep:
    """#3887 review: `coord.board_doctor.sweep` calls ``performed =
    dispatcher(row)`` with no shield of its own (reintroducing #3805's
    whole-sweep abort otherwise) — every live-GitHub/network-bound call
    these four #3887 mechanical dispatchers reach must report an uncaught
    exception as a confirmed no-op instead of letting it propagate."""

    def test_reconcile_merged_row_reports_instead_of_raising(self, monkeypatch) -> None:
        def _boom(*a, **k):
            raise RuntimeError("gh hiccup")

        monkeypatch.setattr(board_doctor_policy, "dispatch_investigator_action", _boom)
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        row = _row("acme/widgets#1", queue_diagnose.CAUSE_PR_MERGED, queue="drive-queue")
        assert _reconcile_merged_row(row) is False

    def test_clear_stale_latch_reports_instead_of_raising(self, monkeypatch) -> None:
        def _boom(*a, **k):
            raise RuntimeError("gh hiccup")

        monkeypatch.setattr(board_doctor_policy, "dispatch_investigator_action", _boom)
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        row = _row("acme/widgets#2034", CAUSE_LATCH_STALE_MERGEABLE, queue="merge-queue")
        assert _clear_stale_latch(row) is False

    def test_merge_pending_stuck_reports_instead_of_raising(self, monkeypatch) -> None:
        def _boom(*a, **k):
            raise RuntimeError("gh hiccup")

        monkeypatch.setattr(board_doctor_policy, "dispatch_investigator_action", _boom)
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        row = _row("acme/widgets#2045", CAUSE_MERGE_PENDING_STUCK, queue="merge-queue")
        assert _merge_pending_stuck_row(row) is False

    def test_redispatch_head_unmoved_conflict_fix_reports_instead_of_raising(
        self, monkeypatch,
    ) -> None:
        def _boom(*a, **k):
            raise RuntimeError("gh hiccup")

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", _boom)
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        row = _row("acme/widgets#2059", CAUSE_CONFLICT_FIX_HEAD_UNMOVED, queue="merge-queue")
        assert _redispatch_head_unmoved_conflict_fix(row) is False

    def test_board_read_failure_also_reports_instead_of_raising(self, monkeypatch) -> None:
        # #3887 review nit: `_resolve_board_and_config_for_mechanical_action`
        # used to call `build_board()` outside any guard — a board-read
        # failure must land exactly like a config-load failure, not
        # propagate into the (now-shielded, but this still must not rely
        # on that) dispatcher call above.
        def _boom_board():
            raise RuntimeError("db locked")

        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())
        monkeypatch.setattr("coord.state.build_board", _boom_board)

        row = _row("acme/widgets#2045", CAUSE_MERGE_PENDING_STUCK, queue="merge-queue")
        assert _merge_pending_stuck_row(row) is False

    def test_a_raising_dispatcher_does_not_abort_the_rest_of_the_sweep(self, monkeypatch) -> None:
        # The actual #3805 shape: one row's mechanical action raises; the
        # sweep must still classify/dispatch every row ordered after it.
        def _boom(*a, **k):
            raise RuntimeError("gh hiccup")

        monkeypatch.setattr(board_doctor_policy, "dispatch_investigator_action", _boom)
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())

        raising_row = _row("acme/widgets#2034", CAUSE_LATCH_STALE_MERGEABLE, queue="merge-queue")
        later_row = _row("acme/widgets#99", CAUSE_SMOKE_NO_VERDICT, queue="smoke-no-verdict")

        called: list[str] = []

        def _smoke_ok(row: StuckRow) -> bool:
            called.append(row.key)
            return True

        dispatchers = dict(AUTO_DISPATCHERS)
        dispatchers[CAUSE_SMOKE_NO_VERDICT] = _smoke_ok

        report = sweep(
            [raising_row, later_row], tier_of=policy_tier_of, auto_dispatchers=dispatchers,
            alert_dispatcher=lambda row: False, sweep_id="sweep-abort-guard",
        )

        assert report.decisions[0].action == "auto-dispatch-noop"
        assert report.decisions[1].action == "auto-dispatch"
        assert called == ["acme/widgets#99"]


# ── #3901 (#3887 case 4's remainder): a frozen blocked/parked row whose
# `--after` prereqs have since landed gets requeued too, not just the
# never-dispatched shape #3874 already covers ──────────────────────────────


def _after_entry(**kw):
    from coord.drive_queue import QueueEntry

    base: dict = {
        "repo": "acme/widgets",
        "issue": 40,
        "position": 1,
        "state": "blocked",
        "after": ("acme/widgets#39",),
        "last_reason": (
            "pre-req acme/widgets#39 is queued but blocked — it will never "
            "satisfy"
        ),
    }
    base.update(kw)
    return QueueEntry(**base)


def _dispatched_board(issue: int = 40) -> Board:
    return Board(
        completed=[
            Assignment(
                machine_name="laptop", repo_name="acme/widgets", issue_number=issue,
                issue_title="t", status="done", type="work",
                branch=f"issue-{issue}-fix", assignment_id=f"w{issue}",
            )
        ],
    )


def _landed_board_view(key: str):
    from coord.drive_queue import BoardView, IssueFacts

    return BoardView(issues={key: IssueFacts(known=True, merged=True, issue_state="")})


class TestAfterPrereqsLandedForEntry:
    """The ONE predicate :func:`_reclassify_after_prereqs_landed`
    (classification) and :func:`_requeue_after_prereqs_landed` (the
    pre-dispatch live re-check) both call — never two independently
    re-derived answers to the same question (#2096)."""

    def test_true_once_the_dep_is_done_in_the_queue(self) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert (
            after_prereqs_landed_for_entry(entry, entries_by_key, _dispatched_board())
            is True
        )

    def test_true_when_the_dep_left_the_queue_but_a_board_view_confirms_landed(
        self,
    ) -> None:
        entry = _after_entry()
        entries_by_key = {entry.key: entry}  # the dep is no longer queued at all

        assert (
            after_prereqs_landed_for_entry(
                entry,
                entries_by_key,
                _dispatched_board(),
                _landed_board_view("acme/widgets#39"),
            )
            is True
        )

    def test_false_without_a_board_view_when_the_dep_left_the_queue(self) -> None:
        # No way to confirm the dep landed without a BoardView to read
        # `.facts()` off — this must refuse, never guess "landed" from
        # absence alone (#2096: unconfirmed success is a defect).
        entry = _after_entry()
        entries_by_key = {entry.key: entry}

        assert (
            after_prereqs_landed_for_entry(entry, entries_by_key, _dispatched_board())
            is False
        )

    def test_false_for_a_row_blocked_on_an_unrelated_reason(self) -> None:
        entry = _after_entry(last_reason="merge conflict detected on this branch")
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert (
            after_prereqs_landed_for_entry(entry, entries_by_key, _dispatched_board())
            is False
        )

    def test_false_when_a_named_prereq_is_still_in_flight(self) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="waiting", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert (
            after_prereqs_landed_for_entry(entry, entries_by_key, _dispatched_board())
            is False
        )

    def test_false_when_the_row_was_never_dispatched(self) -> None:
        # The #3874 `CAUSE_NEVER_DISPATCHED` -> `drive_queue_requeue` wiring
        # already covers this shape — this predicate is deliberately its
        # complement, not a second path to the same place.
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert (
            after_prereqs_landed_for_entry(entry, entries_by_key, Board()) is False
        )

    def test_false_once_an_operator_already_resumed_the_row(self) -> None:
        # The row is back to `waiting` — no longer `blocked`/`parked` — so
        # this predicate must read "no longer this shape", which is what
        # lets the SAME call double as the dispatcher's live pre-write
        # re-check.
        entry = _after_entry(state="waiting")
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert (
            after_prereqs_landed_for_entry(entry, entries_by_key, _dispatched_board())
            is False
        )


class TestReclassifyAfterPrereqsLanded:
    def _row(self, **kw) -> StuckRow:
        base = dict(
            queue="drive-queue", key="acme/widgets#40", state="blocked",
            cause=queue_diagnose.CAUSE_UNKNOWN, confidence=queue_diagnose.CONFIDENCE_NONE,
            evidence=(), fresh=True,
        )
        base.update(kw)
        return StuckRow(**base)

    def test_promotes_a_fresh_row_whose_prereq_landed(self) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        reclassified = _reclassify_after_prereqs_landed(
            [self._row()], entries_by_key, board=_dispatched_board(),
        )

        assert reclassified[0].cause == CAUSE_AFTER_PREREQS_LANDED

    def test_promotes_a_row_whose_incoming_cause_is_no_pr(self) -> None:
        # #3901 review: `CAUSE_NO_PR` is the OTHER safe incoming cause —
        # the PR probe ran and positively confirmed no PR exists, which is
        # not a competing, already-actionable verdict about the entry's own
        # PR lifecycle (unlike `CAUSE_PR_MERGED`/`CAUSE_MERGE_CONFLICT`/etc).
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        row = self._row(
            cause=queue_diagnose.CAUSE_NO_PR, confidence=queue_diagnose.CONFIDENCE_MEDIUM,
        )
        reclassified = _reclassify_after_prereqs_landed(
            [row], entries_by_key, board=_dispatched_board(),
        )

        assert reclassified[0].cause == CAUSE_AFTER_PREREQS_LANDED

    @pytest.mark.parametrize(
        "cause",
        [
            queue_diagnose.CAUSE_PR_MERGED,
            queue_diagnose.CAUSE_MERGE_CONFLICT,
            queue_diagnose.CAUSE_CI_RED,
            queue_diagnose.CAUSE_CI_PENDING,
            queue_diagnose.CAUSE_GATE_BLOCKED,
        ],
    )
    def test_never_overwrites_an_already_actionable_incoming_cause(self, cause) -> None:
        # #3901 review: a row matching the after=-landed SHAPE can still
        # carry live evidence about a DIFFERENT, already-actionable blocker
        # on its own PR (e.g. `CAUSE_PR_MERGED` -> `mark_done`, which frees
        # the stale assignment slot). Promoting it to
        # `CAUSE_AFTER_PREREQS_LANDED` instead would relabel it into a
        # blunt remove+re-add, losing the dispatch that cause exists to
        # trigger — exactly the failure mode `_reclassify_stale_latch`
        # excludes `CAUSE_MERGE_CONFLICT` for.
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        row = self._row(cause=cause, confidence=queue_diagnose.CONFIDENCE_HIGH)
        reclassified = _reclassify_after_prereqs_landed(
            [row], entries_by_key, board=_dispatched_board(),
        )

        assert reclassified[0].cause == cause

    def test_leaves_a_stale_episode_row_alone(self) -> None:
        # `fresh=False` — a reconstructed episode diagnosis — must never be
        # promoted: the live entry could have changed shape since whatever
        # sweep concluded that stored cause.
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        reclassified = _reclassify_after_prereqs_landed(
            [self._row(fresh=False)], entries_by_key, board=_dispatched_board(),
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN

    def test_leaves_a_merge_queue_row_with_the_same_key_alone(self) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        reclassified = _reclassify_after_prereqs_landed(
            [self._row(queue="merge-queue")], entries_by_key, board=_dispatched_board(),
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN

    def test_leaves_a_row_with_no_matching_live_entry_alone(self) -> None:
        reclassified = _reclassify_after_prereqs_landed(
            [self._row()], {}, board=_dispatched_board(),
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN


class TestBlockedOnPrereqDepForEntry:
    """The ONE predicate :func:`_reclassify_blocked_on_prereq` uses —
    the deliberate complement of :func:`after_prereqs_landed_for_entry`:
    this looks for a named pre-req that is itself stuck, not landed
    (#4003)."""

    def test_names_the_dep_when_it_is_itself_blocked(self) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="blocked", last_reason="x")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert blocked_on_prereq_dep_for_entry(entry, entries_by_key) == dep.key

    def test_names_the_dep_when_it_is_itself_failed(self) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="failed", last_reason="x")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert blocked_on_prereq_dep_for_entry(entry, entries_by_key) == dep.key

    def test_none_when_the_dep_has_landed(self) -> None:
        # The complement shape — `after_prereqs_landed_for_entry`'s own
        # case — must never also match here.
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert blocked_on_prereq_dep_for_entry(entry, entries_by_key) is None

    def test_none_when_the_dep_is_merely_in_flight(self) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="waiting", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert blocked_on_prereq_dep_for_entry(entry, entries_by_key) is None

    def test_none_when_the_dep_left_the_queue(self) -> None:
        entry = _after_entry()
        entries_by_key = {entry.key: entry}

        assert blocked_on_prereq_dep_for_entry(entry, entries_by_key) is None

    def test_none_for_a_row_blocked_on_an_unrelated_reason(self) -> None:
        entry = _after_entry(last_reason="merge conflict detected on this branch")
        dep = _after_entry(issue=39, position=0, after=(), state="blocked", last_reason="x")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert blocked_on_prereq_dep_for_entry(entry, entries_by_key) is None

    def test_none_once_an_operator_already_resumed_the_row(self) -> None:
        entry = _after_entry(state="waiting")
        dep = _after_entry(issue=39, position=0, after=(), state="blocked", last_reason="x")
        entries_by_key = {entry.key: entry, dep.key: dep}

        assert blocked_on_prereq_dep_for_entry(entry, entries_by_key) is None


class TestReclassifyBlockedOnPrereq:
    def _row(self, **kw) -> StuckRow:
        base = dict(
            queue="drive-queue", key="acme/widgets#40", state="blocked",
            cause=queue_diagnose.CAUSE_UNKNOWN, confidence=queue_diagnose.CONFIDENCE_NONE,
            evidence=(), fresh=True,
        )
        base.update(kw)
        return StuckRow(**base)

    def test_promotes_a_row_blocked_behind_a_blocked_prereq(self) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="blocked", last_reason="x")
        entries_by_key = {entry.key: entry, dep.key: dep}

        reclassified = _reclassify_blocked_on_prereq([self._row()], entries_by_key)

        assert reclassified[0].cause == CAUSE_BLOCKED_ON_PREREQ
        assert any(dep.key in e for e in reclassified[0].evidence)

    def test_never_double_classifies_a_row_the_landed_reclassifier_already_promoted(
        self,
    ) -> None:
        # #4003: the two reclassifiers are mutually exclusive verdicts for
        # the SAME question — a row the landed reclassifier already
        # promoted must never also match here.
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        entries_by_key = {entry.key: entry, dep.key: dep}
        row = self._row(cause=CAUSE_AFTER_PREREQS_LANDED)

        reclassified = _reclassify_blocked_on_prereq([row], entries_by_key)

        assert reclassified[0].cause == CAUSE_AFTER_PREREQS_LANDED

    def test_leaves_a_stale_episode_row_alone(self) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="blocked", last_reason="x")
        entries_by_key = {entry.key: entry, dep.key: dep}

        reclassified = _reclassify_blocked_on_prereq(
            [self._row(fresh=False)], entries_by_key,
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN

    def test_leaves_a_merge_queue_row_with_the_same_key_alone(self) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="blocked", last_reason="x")
        entries_by_key = {entry.key: entry, dep.key: dep}

        reclassified = _reclassify_blocked_on_prereq(
            [self._row(queue="merge-queue")], entries_by_key,
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN

    def test_blocked_on_prereq_is_alert_tier_not_investigate(self) -> None:
        # #4003: fixing this row means fixing the NAMED pre-req, not
        # dispatching another leg against this one — never registered on
        # any auto/investigate tier.
        assert policy_tier_of(CAUSE_BLOCKED_ON_PREREQ) == TIER_ALERT
        assert CAUSE_BLOCKED_ON_PREREQ not in INVESTIGATE_CAUSES
        assert CAUSE_BLOCKED_ON_PREREQ not in ALLOWLIST


class TestRequeueAfterPrereqsLanded:
    """#3901 acceptance: a worked row blocked on `--after X`, X now landed,
    is requeued exactly once; an already-fixed row, or one blocked for an
    unrelated reason, is left alone with no write."""

    def _row(self) -> StuckRow:
        return _row(
            "acme/widgets#40", CAUSE_AFTER_PREREQS_LANDED,
            confidence=queue_diagnose.CONFIDENCE_NONE, fresh=True,
        )

    def _patch_live_reads(self, monkeypatch, *, entries, board_view=None) -> None:
        monkeypatch.setattr(state, "build_board", lambda: _dispatched_board())
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: list(entries),
        )
        monkeypatch.setattr(state, "list_drive_queue", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_view_with_retry",
            lambda: board_view if board_view is not None else _landed_board_view(
                "acme/widgets#39"
            ),
        )

    def test_dispatches_the_requeue_once(self, monkeypatch) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        self._patch_live_reads(monkeypatch, entries=[entry, dep])

        calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_investigator_action",
            lambda action, repo_name, issue_number, board, **kwargs: (
                calls.append((action, repo_name, issue_number, kwargs.get("actor")))
                or {"acted": True, "detail": "requeued"}
            ),
        )

        assert _requeue_after_prereqs_landed(self._row()) is True
        assert calls == [("requeue", "acme/widgets", 40, "sweep")]

    def test_dispatches_through_the_audited_investigator_requeue_verb(
        self, monkeypatch,
    ) -> None:
        # #3901 review: the sweep's own board mutation must be audited
        # `actor="sweep"` (Expected #1) — the real `investigator_requeue`
        # (never a mocked `dispatch_investigator_action`) is what writes
        # that `coord.audit.record_audit` row, so this drives it for real
        # and reads the audit log back, the same pattern
        # `TestMechanicalRepairsAuditAsSweep` uses for the other three
        # mechanical dispatchers.
        from coord.audit import query_audit_log

        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        self._patch_live_reads(monkeypatch, entries=[entry, dep])
        monkeypatch.setattr(
            "coord.board_doctor_permissions.sweep_drive_queue_requeue",
            lambda repo_name, issue_number: {
                "requeued": True, "detail": "requeued",
            },
        )

        assert _requeue_after_prereqs_landed(self._row()) is True

        log = query_audit_log(
            event_type="investigator_requeue", repo="acme/widgets", issue=40,
        )
        assert len(log["entries"]) == 1
        assert log["entries"][0]["actor"] == "sweep"

    def test_refuses_when_the_board_shows_in_flight_work(self, monkeypatch) -> None:
        # #3901 review: this cause's own precondition REQUIRES a dispatch
        # (`after_prereqs_landed_for_entry` needs a non-empty
        # `assignments_for_issue`), unlike the two other `drive_queue_
        # requeue` callers — so unlike them, this one MUST refuse a row
        # whose work assignment still reads `running`/`pending`, or it
        # would yank the row out from under a leg actively using it.
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        self._patch_live_reads(monkeypatch, entries=[entry, dep])
        monkeypatch.setattr(
            state,
            "build_board",
            lambda: Board(
                active=[
                    Assignment(
                        machine_name="laptop", repo_name="acme/widgets",
                        issue_number=40, issue_title="t", status="running",
                        type="work", branch="issue-40-fix", assignment_id="w40",
                    ),
                ],
            ),
        )

        calls: list[tuple] = []
        monkeypatch.setattr(
            "coord.board_doctor_permissions.sweep_drive_queue_requeue",
            lambda *a, **k: calls.append(a) or {"requeued": True, "detail": "requeued"},
        )

        assert _requeue_after_prereqs_landed(self._row()) is False
        assert calls == []

    def test_a_second_sweep_on_an_already_resumed_row_is_a_noop(self, monkeypatch) -> None:
        # Simulates the SAME row, re-read live, the tick after the first
        # `drive_queue_requeue` already put it back as `waiting` — the
        # "already fixed" shape the acceptance criteria name explicitly.
        resumed = _after_entry(state="waiting", attempts=0)
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        self._patch_live_reads(monkeypatch, entries=[resumed, dep])

        calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_investigator_action",
            lambda *a, **k: calls.append(a) or {"acted": True, "detail": "requeued"},
        )

        assert _requeue_after_prereqs_landed(self._row()) is False
        assert calls == []

    def test_a_row_blocked_for_an_unrelated_reason_is_never_requeued(
        self, monkeypatch,
    ) -> None:
        entry = _after_entry(last_reason="merge conflict detected on this branch")
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        self._patch_live_reads(monkeypatch, entries=[entry, dep])

        calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_investigator_action",
            lambda *a, **k: calls.append(a) or {"acted": True, "detail": "requeued"},
        )

        assert _requeue_after_prereqs_landed(self._row()) is False
        assert calls == []

    def test_a_reported_noop_returns_false(self, monkeypatch) -> None:
        entry = _after_entry()
        dep = _after_entry(issue=39, position=0, after=(), state="done", last_reason="")
        self._patch_live_reads(monkeypatch, entries=[entry, dep])
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_investigator_action",
            lambda *a, **k: {"acted": False, "detail": "no longer queued"},
        )

        assert _requeue_after_prereqs_landed(self._row()) is False

    def test_unparseable_key_does_not_raise(self) -> None:
        row = _row(
            "no-hash-separator", CAUSE_AFTER_PREREQS_LANDED,
            confidence=queue_diagnose.CONFIDENCE_NONE, fresh=True,
        )

        assert _requeue_after_prereqs_landed(row) is False

    def test_a_raising_live_read_reports_instead_of_raising(self, monkeypatch) -> None:
        # `_run_mechanical_action` shields this dispatcher exactly like the
        # four #3887 ones — a live board/queue read is network-bound and
        # must never abort the whole sweep.
        monkeypatch.setattr(
            state, "build_board", lambda: (_ for _ in ()).throw(RuntimeError("db locked")),
        )

        assert _requeue_after_prereqs_landed(self._row()) is False


class TestRequeueResumeCapStale:
    """#4310: :func:`_requeue_resume_cap_stale` re-derives
    :func:`resume_cap_stale_for_entry` live immediately before dispatching,
    and — #4310 review — spends this cause's own one lifetime auto-requeue
    leg (`coord.state.board_doctor_resume_cap_stale_spent`) only once the
    requeue is CONFIRMED, never on a reported no-op."""

    def _row(self) -> StuckRow:
        return _row(
            "acme/widgets#40", CAUSE_RESUME_CAP_STALE,
            confidence=queue_diagnose.CONFIDENCE_NONE, fresh=True,
        )

    def _entries(self):
        from coord.drive_queue import MAX_BLOCKED_RESUMES, QueueEntry

        entry = QueueEntry(
            repo="acme/widgets", issue=40, position=1, state="blocked",
            after=("acme/widgets#39",), resumes=MAX_BLOCKED_RESUMES,
            last_reason="an unrelated note overwrote this row's cause",
        )
        dep = QueueEntry(
            repo="acme/widgets", issue=39, position=0, state="waiting",
        )
        return [entry, dep]

    def test_dispatches_and_records_the_spend_on_confirmed_requeue(
        self, monkeypatch,
    ) -> None:
        monkeypatch.setattr(state, "list_drive_queue", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: self._entries(),
        )
        calls: list[tuple] = []

        def fake_dispatch(action, repo_name, issue_number, *args, **kwargs):
            calls.append((action, repo_name, issue_number))
            return {"requeued": True, "detail": "requeued"}

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", fake_dispatch,
        )

        assert _requeue_resume_cap_stale(self._row()) is True
        assert calls == [("drive_queue_requeue", "acme/widgets", 40)]
        assert state.board_doctor_resume_cap_stale_spent("acme/widgets", 40) is True

    def test_already_spent_refuses_without_dispatching(self, monkeypatch) -> None:
        state.record_board_doctor_resume_cap_stale_spent("acme/widgets", 40)
        monkeypatch.setattr(state, "list_drive_queue", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: self._entries(),
        )

        def boom(*args, **kwargs):
            raise AssertionError(
                "dispatch_sweep_action must not run once this issue already "
                "spent its one lifetime resume-cap-stale auto-requeue leg"
            )

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", boom)

        assert _requeue_resume_cap_stale(self._row()) is False

    def test_a_reported_noop_does_not_burn_the_lifetime_leg(self, monkeypatch) -> None:
        monkeypatch.setattr(state, "list_drive_queue", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: self._entries(),
        )
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_sweep_action",
            lambda *a, **k: {"requeued": False, "detail": "no longer queued"},
        )

        assert _requeue_resume_cap_stale(self._row()) is False
        assert state.board_doctor_resume_cap_stale_spent("acme/widgets", 40) is False

    def test_a_row_no_longer_matching_the_shape_is_a_noop(self, monkeypatch) -> None:
        # The live entry has since self-resumed (`waiting`, not `blocked`)
        # — the SAME re-derivation that lets an operator's hand `remove`+
        # `add` win a race must also decline here.
        from coord.drive_queue import MAX_BLOCKED_RESUMES, QueueEntry

        resumed = QueueEntry(
            repo="acme/widgets", issue=40, position=1, state="waiting",
            resumes=MAX_BLOCKED_RESUMES,
        )
        monkeypatch.setattr(state, "list_drive_queue", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: [resumed],
        )

        def boom(*args, **kwargs):
            raise AssertionError("dispatch_sweep_action must not run")

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", boom)

        assert _requeue_resume_cap_stale(self._row()) is False

    def test_unparseable_key_does_not_raise(self) -> None:
        row = _row(
            "no-hash-separator", CAUSE_RESUME_CAP_STALE,
            confidence=queue_diagnose.CONFIDENCE_NONE, fresh=True,
        )

        assert _requeue_resume_cap_stale(row) is False


# ── #4509: a `parked` row whose size-triage-pending refusal has since been
# posted a verdict gets the SAME requeue `CAUSE_AFTER_PREREQS_LANDED`/
# `CAUSE_RESUME_CAP_STALE` already do ────────────────────────────────────────


def _triage_entry(**kw):
    from coord.drive_queue import QueueEntry

    base: dict = {
        "repo": "acme/widgets",
        "issue": 40,
        "position": 1,
        "state": "parked",
        "last_reason": (
            "issue #40 flagged by the preflight size scorer (score 6/1): "
            "3 file(s) declared. A size-triage review is running on "
            "'dell64' (review_target='size-triage-40') — retry once it "
            "posts its verdict. [size-triage-pending]"
        ),
    }
    base.update(kw)
    return QueueEntry(**base)


def _triage_board_payload(
    status: str, *, review_target: str = "size-triage-40",
    repo_name: str = "acme/widgets",
) -> dict:
    return {
        "assignments": [
            {
                "review_target": review_target,
                "repo_name": repo_name,
                "status": status,
            },
        ],
    }


class TestSizeTriageProceededForEntry:
    """The ONE predicate :func:`_reclassify_size_triage_proceeded`
    (classification) and :func:`_requeue_size_triage_proceeded` (the
    pre-dispatch live re-check) both call — never two independently
    re-derived answers to the same question (#2096)."""

    def test_true_once_the_matching_leg_goes_terminal(self, monkeypatch) -> None:
        entry = _triage_entry()
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: _triage_board_payload("done"),
        )

        assert size_triage_proceeded_for_entry(entry) is True

    def test_false_while_the_leg_is_still_running(self, monkeypatch) -> None:
        entry = _triage_entry()
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: _triage_board_payload("running"),
        )

        assert size_triage_proceeded_for_entry(entry) is False

    def test_false_for_a_row_not_parked_on_this_marker(self) -> None:
        entry = _triage_entry(last_reason="merge conflict detected on this branch")

        assert size_triage_proceeded_for_entry(entry) is False

    def test_false_once_an_operator_already_resumed_the_row(self) -> None:
        # Back to `waiting` — no longer `parked` — so this predicate must
        # read "no longer this shape", which is what lets the SAME call
        # double as the dispatcher's live pre-write re-check.
        entry = _triage_entry(state="waiting")

        assert size_triage_proceeded_for_entry(entry) is False

    def test_fails_closed_when_the_board_read_raises(self, monkeypatch) -> None:
        entry = _triage_entry()
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: (_ for _ in ()).throw(RuntimeError("db locked")),
        )

        assert size_triage_proceeded_for_entry(entry) is False


class TestReclassifySizeTriageProceeded:
    def _row(self, **kw) -> StuckRow:
        base = dict(
            queue="drive-queue", key="acme/widgets#40", state="parked",
            cause=queue_diagnose.CAUSE_UNKNOWN, confidence=queue_diagnose.CONFIDENCE_NONE,
            evidence=(), fresh=True,
        )
        base.update(kw)
        return StuckRow(**base)

    @pytest.mark.parametrize(
        "cause",
        [
            queue_diagnose.CAUSE_UNKNOWN,
            queue_diagnose.CAUSE_NO_PR,
            CAUSE_BLOCKED_ON_PREREQ,
            CAUSE_STRANDED_PREREQ,
        ],
    )
    def test_promotes_regardless_of_the_incoming_cause(self, monkeypatch, cause) -> None:
        # quadraui#4026: the row drifted through `blocked-on-prereq`,
        # `stranded-prereq-blocked` and `no-pr` across successive sweeps —
        # this must relabel it correctly no matter which one it currently
        # carries, unlike `_reclassify_after_prereqs_landed`'s narrower
        # incoming-cause gate.
        entry = _triage_entry()
        entries_by_key = {entry.key: entry}
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: _triage_board_payload("done"),
        )

        reclassified = _reclassify_size_triage_proceeded(
            [self._row(cause=cause)], entries_by_key,
        )

        assert reclassified[0].cause == CAUSE_SIZE_TRIAGE_PROCEEDED

    def test_leaves_a_still_pending_row_alone(self, monkeypatch) -> None:
        entry = _triage_entry()
        entries_by_key = {entry.key: entry}
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: _triage_board_payload("running"),
        )

        reclassified = _reclassify_size_triage_proceeded(
            [self._row()], entries_by_key,
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN

    def test_leaves_a_stale_episode_row_alone(self, monkeypatch) -> None:
        # `fresh=False` — a reconstructed episode diagnosis — must never be
        # promoted: the live entry could have changed shape since whatever
        # sweep concluded that stored cause.
        entry = _triage_entry()
        entries_by_key = {entry.key: entry}
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: _triage_board_payload("done"),
        )

        reclassified = _reclassify_size_triage_proceeded(
            [self._row(fresh=False)], entries_by_key,
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN

    def test_leaves_a_merge_queue_row_with_the_same_key_alone(self, monkeypatch) -> None:
        entry = _triage_entry()
        entries_by_key = {entry.key: entry}
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: _triage_board_payload("done"),
        )

        reclassified = _reclassify_size_triage_proceeded(
            [self._row(queue="merge-queue")], entries_by_key,
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN

    def test_leaves_a_row_with_no_matching_live_entry_alone(self) -> None:
        reclassified = _reclassify_size_triage_proceeded([self._row()], {})

        assert reclassified[0].cause == queue_diagnose.CAUSE_UNKNOWN

    def test_is_alert_tier_when_unrecognised_not_blocked_on_prereq(self) -> None:
        assert CAUSE_SIZE_TRIAGE_PROCEEDED != CAUSE_BLOCKED_ON_PREREQ

    def test_collect_rows_never_lands_blocked_on_prereq_for_this_shape(
        self, monkeypatch,
    ) -> None:
        """#4509 acceptance, end-to-end through
        :func:`coord.board_doctor.collect_rows`'s real pipeline order
        (quadraui#4026's shape): a `parked` size-triage-pending row whose
        `after=` names a dep that is itself `blocked` — exactly the shape
        `_reclassify_blocked_on_prereq`/`_reclassify_after_prereqs_landed`
        would otherwise compete to claim once `queue_diagnose.run_pass`
        hands either of them `CAUSE_NO_PR` (no PR exists yet — the row was
        refused pre-dispatch) — still lands on `size-triage-proceeded`,
        never `blocked-on-prereq`, because :func:`_reclassify_size_triage_
        proceeded` runs first and relabels off *entry.last_reason* alone,
        before either of those two ever gets a turn."""
        import coord.board_doctor as board_doctor_mod
        from coord.drive_queue import STATE_BLOCKED, QueueEntry

        dep_entry = QueueEntry(
            repo="acme/widgets", issue=39, position=0, state=STATE_BLOCKED,
        )
        entry = _triage_entry(after=("acme/widgets#39",))
        entries = [dep_entry, entry]

        monkeypatch.setattr(
            board_doctor_mod.queue_diagnose, "run_pass",
            lambda *a, **k: [
                queue_diagnose.Diagnosis(
                    key=entry.key,
                    state=entry.state,
                    stated_reason=entry.last_reason,
                    cause=queue_diagnose.CAUSE_NO_PR,
                    confidence=queue_diagnose.CONFIDENCE_HIGH,
                    evidence=("no PR exists for this issue yet",),
                )
            ],
        )
        monkeypatch.setattr(board_doctor_mod, "merge_queue_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "merged_partial_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "no_progress_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "smoke_no_verdict_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "stranded_prereq_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "branch_merged_guard_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "host_unreachable_rows", lambda *a, **k: [])
        monkeypatch.setattr(
            board_doctor_mod, "_refresh_ceiling_blocked_settled_rows",
            lambda *a, **k: ([], []),
        )
        monkeypatch.setattr("coord.block_log.episodes", lambda *a, **k: [])
        monkeypatch.setattr("coord.block_log.read_events", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_view_with_retry",
            lambda: (_ for _ in ()).throw(RuntimeError("no board view in this test")),
        )
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: _triage_board_payload("done"),
        )
        monkeypatch.setattr("coord.commands.drive_queue._local_host_id", lambda: "host")
        monkeypatch.setattr("coord.drive.list_drive_sessions", lambda: [])
        monkeypatch.setattr(
            "coord.health.aggregate.local_fleet_health_block", lambda *a, **k: {},
        )
        monkeypatch.setattr("coord.merge_queue.load_queue", lambda: [])
        monkeypatch.setattr("coord.state.baseline_red_merge_blocked", lambda *a, **k: False)
        monkeypatch.setattr("coord.state.baseline_red_streaks", lambda: {})
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        monkeypatch.setattr(
            "coord.state.list_drive_queue", lambda: [e.__dict__ for e in entries],
        )
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: entries,
        )
        monkeypatch.setattr(
            "coord.drive_queue.read_systemd_max_parallel_flags", lambda: {},
        )

        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[],
        )
        rows = board_doctor_mod.collect_rows(config=config)

        [row] = [r for r in rows if r.key == entry.key]
        assert row.cause == CAUSE_SIZE_TRIAGE_PROCEEDED
        assert row.cause != CAUSE_BLOCKED_ON_PREREQ


class TestRequeueSizeTriageProceeded:
    """#4509 acceptance: a `parked` row whose size-triage-pending park has
    posted a verdict is requeued exactly once; a still-pending row, or one
    an operator already resumed, is left alone with no write."""

    def _row(self) -> StuckRow:
        return _row(
            "acme/widgets#40", CAUSE_SIZE_TRIAGE_PROCEEDED,
            confidence=queue_diagnose.CONFIDENCE_NONE, fresh=True,
        )

    def _patch_live_reads(self, monkeypatch, *, entries, board_payload) -> None:
        monkeypatch.setattr(state, "build_board", lambda: _dispatched_board())
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: list(entries),
        )
        monkeypatch.setattr(state, "list_drive_queue", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: board_payload,
        )

    def test_dispatches_the_requeue_once(self, monkeypatch) -> None:
        entry = _triage_entry()
        self._patch_live_reads(
            monkeypatch, entries=[entry], board_payload=_triage_board_payload("done"),
        )

        calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_investigator_action",
            lambda action, repo_name, issue_number, board, **kwargs: (
                calls.append((action, repo_name, issue_number, kwargs.get("actor")))
                or {"acted": True, "detail": "requeued"}
            ),
        )

        assert _requeue_size_triage_proceeded(self._row()) is True
        assert calls == [("requeue", "acme/widgets", 40, "sweep")]

    def test_a_still_pending_row_is_never_requeued(self, monkeypatch) -> None:
        entry = _triage_entry()
        self._patch_live_reads(
            monkeypatch, entries=[entry], board_payload=_triage_board_payload("running"),
        )

        calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_investigator_action",
            lambda *a, **k: calls.append(a) or {"acted": True, "detail": "requeued"},
        )

        assert _requeue_size_triage_proceeded(self._row()) is False
        assert calls == []

    def test_a_second_sweep_on_an_already_resumed_row_is_a_noop(self, monkeypatch) -> None:
        # Simulates the SAME row, re-read live, the tick after the first
        # `drive_queue_requeue` already put it back as `waiting`.
        resumed = _triage_entry(state="waiting", attempts=0)
        self._patch_live_reads(
            monkeypatch, entries=[resumed], board_payload=_triage_board_payload("done"),
        )

        calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_investigator_action",
            lambda *a, **k: calls.append(a) or {"acted": True, "detail": "requeued"},
        )

        assert _requeue_size_triage_proceeded(self._row()) is False
        assert calls == []

    def test_a_reported_noop_returns_false(self, monkeypatch) -> None:
        entry = _triage_entry()
        self._patch_live_reads(
            monkeypatch, entries=[entry], board_payload=_triage_board_payload("done"),
        )
        monkeypatch.setattr(
            board_doctor_policy,
            "dispatch_investigator_action",
            lambda *a, **k: {"acted": False, "detail": "no longer queued"},
        )

        assert _requeue_size_triage_proceeded(self._row()) is False

    def test_unparseable_key_does_not_raise(self) -> None:
        row = _row(
            "no-hash-separator", CAUSE_SIZE_TRIAGE_PROCEEDED,
            confidence=queue_diagnose.CONFIDENCE_NONE, fresh=True,
        )

        assert _requeue_size_triage_proceeded(row) is False

    def test_a_raising_live_read_reports_instead_of_raising(self, monkeypatch) -> None:
        # `_run_mechanical_action` shields this dispatcher exactly like the
        # other `drive_queue_requeue` callers — a live board/queue read is
        # network-bound and must never abort the whole sweep.
        monkeypatch.setattr(
            state, "build_board", lambda: (_ for _ in ()).throw(RuntimeError("db locked")),
        )

        assert _requeue_size_triage_proceeded(self._row()) is False


class TestSweepMarkDoneThenTickWritesMergedPartial:
    """#3901 (#3887 case 1's partial variant, never confirmed by a test):
    `sweep_mark_done` only ever flips a `done` work assignment to
    `merged` (`coord.reconcile.reconcile_board_merges`'s own #609 sweep) —
    the drive-queue row itself only ever gets corrected to
    `merged-partial` on the NEXT tick, via `coord.drive_queue._merge_
    landed_state`'s #3863 self-heal pass. This drives both REAL functions
    in sequence (never mocking the mechanism under test) to confirm the
    row actually ends up `merged-partial`, not `done`."""

    def test_sweep_mark_done_then_a_tick_lands_merged_partial(self, monkeypatch) -> None:
        from coord import github_ops
        from coord.drive_queue import (
            STATE_DONE,
            STATE_MERGED_PARTIAL,
            QueueEntry,
            build_board_view,
            plan_tick,
        )
        from coord.reconcile import reconcile_board_merges

        assignment = Assignment(
            machine_name="laptop", repo_name="acme/widgets", issue_number=80,
            issue_title="t", status="done", type="work", branch="issue-80-fix",
            assignment_id="w80",
            completion_summary=(
                "All done.\n\nISSUE_RESOLUTION: partial — blocked on upstream\n"
            ),
        )
        board = Board(completed=[assignment])
        # Network-bound probes `reconcile_board_merges` would otherwise hit
        # for this candidate — stubbed the same way `tests/test_reconcile_
        # merges.py`'s own `_patch_probes` does, never touching a real `gh`.
        monkeypatch.setattr(github_ops, "work_is_terminal", lambda *a, **k: True)
        monkeypatch.setattr(github_ops, "list_open_prs", lambda repo: [])

        actions = reconcile_board_merges(
            board, _widgets_config(), repo="acme/widgets", issue=80, dry_run=False,
        )

        assert any(action.startswith("mark merged") for action in actions)
        assert board.completed[0].status == "merged"

        # #951/#609: `state.mark_assignment_merged` et al. write against
        # this test's own sandboxed local DB; `assignment_id="w80"` was
        # never inserted there, so every one of those writes no-ops
        # silently (each is documented to do exactly that for a missing
        # row) — harmless, and lets this test exercise the REAL #609 flip
        # rather than a mock of it.

        payload = {
            "assignments": [
                {
                    "repo_name": "acme/widgets",
                    "issue_number": 80,
                    "type": "work",
                    "status": board.completed[0].status,
                    "completion_summary": board.completed[0].completion_summary,
                },
            ],
        }
        board_view = build_board_view(payload)
        entries = [QueueEntry(repo="acme/widgets", issue=80, position=1, state=STATE_DONE)]

        plan = plan_tick(entries, board_view, capacity=1)

        reconcile = next(r for r in plan.reconciles if r.key == "acme/widgets#80")
        assert reconcile.updates["state"] == STATE_MERGED_PARTIAL

    def test_sweep_mark_done_dispatcher_then_a_tick_lands_merged_partial(
        self, monkeypatch,
    ) -> None:
        # #3901 review: the test above confirms the #3863 tick self-heal in
        # isolation; this one additionally confirms the SWEEP's own
        # `mark_done` dispatcher (`_reconcile_merged_row`, which the issue's
        # acceptance item actually names) reaches that same self-heal —
        # never a bare `reconcile_board_merges` call this class's name
        # otherwise implies was already covered.
        from coord import github_ops
        from coord.drive_queue import (
            STATE_DONE,
            STATE_MERGED_PARTIAL,
            QueueEntry,
            build_board_view,
            plan_tick,
        )

        assignment = Assignment(
            machine_name="laptop", repo_name="acme/widgets", issue_number=81,
            issue_title="t", status="done", type="work", branch="issue-81-fix",
            assignment_id="w81",
            completion_summary=(
                "All done.\n\nISSUE_RESOLUTION: partial — blocked on upstream\n"
            ),
        )
        board = Board(completed=[assignment])
        monkeypatch.setattr(github_ops, "work_is_terminal", lambda *a, **k: True)
        monkeypatch.setattr(github_ops, "list_open_prs", lambda repo: [])
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: _widgets_config())
        monkeypatch.setattr(state, "build_board", lambda: board)

        row = _row("acme/widgets#81", queue_diagnose.CAUSE_PR_MERGED, queue="drive-queue")
        assert _reconcile_merged_row(row) is True
        assert board.completed[0].status == "merged"

        payload = {
            "assignments": [
                {
                    "repo_name": "acme/widgets",
                    "issue_number": 81,
                    "type": "work",
                    "status": board.completed[0].status,
                    "completion_summary": board.completed[0].completion_summary,
                },
            ],
        }
        board_view = build_board_view(payload)
        entries = [QueueEntry(repo="acme/widgets", issue=81, position=1, state=STATE_DONE)]

        plan = plan_tick(entries, board_view, capacity=1)

        reconcile = next(r for r in plan.reconciles if r.key == "acme/widgets#81")
        assert reconcile.updates["state"] == STATE_MERGED_PARTIAL


class TestBranchSpecificTestFailures:
    """#4210's pure subtraction primitive — the "subtract, not mask" half
    of the baseline-red fix, shared by `coord.board_doctor.
    _reclassify_test_failed` and any future caller (#2096).
    """

    def test_subtracts_the_shared_failure(self) -> None:
        assert branch_specific_test_failures(
            ("tests/test_a.py::test_x", "tests/test_b.py::test_y"),
            ("tests/test_a.py::test_x",),
        ) == ("tests/test_b.py::test_y",)

    def test_empty_when_every_own_failure_is_also_on_the_base(self) -> None:
        assert branch_specific_test_failures(
            ("tests/test_a.py::test_x",), ("tests/test_a.py::test_x",),
        ) == ()

    def test_empty_for_no_own_failures(self) -> None:
        assert branch_specific_test_failures((), ("tests/test_a.py::test_x",)) == ()

    def test_everything_kept_when_base_has_no_failures(self) -> None:
        assert branch_specific_test_failures(
            ("tests/test_a.py::test_x",), (),
        ) == ("tests/test_a.py::test_x",)

    def test_order_preserving_and_deduplicated(self) -> None:
        assert branch_specific_test_failures(
            ("t2", "t1", "t2", "t3"), ("t3",),
        ) == ("t2", "t1")


class TestCeilingBlockFailureEdges:
    """#4210's pure read of the FAILURE EDGE: which rows a tick itself
    just blocked on the #2972 fix-round ceiling, i.e. which rows the
    same-tick board-doctor pass (`coord.board_doctor.
    run_test_failure_edge_sweep`) is allowed to look at this tick.
    """

    def _ceiling(self, key: str) -> Blocked:
        return Blocked(
            key=key,
            reason=(
                "fix-round ceiling reached across relaunches (#2972): 3 work "
                "leg(s) already run against this row's own budget of 3"
            ),
        )

    def test_picks_only_the_ceiling_blocks(self) -> None:
        plan = TickPlan(
            blocked=(
                self._ceiling("acme/widgets#40"),
                Blocked(key="acme/widgets#41", reason="dead end (#2019)"),
                Blocked(
                    key="acme/widgets#42",
                    reason="pre-dispatch guard refused (#1844)",
                ),
                Blocked(key="acme/widgets#43", reason="attempts 3/3 exhausted"),
            ),
        )

        assert ceiling_block_failure_edges(plan) == (("acme/widgets", 40),)

    def test_empty_when_this_tick_blocked_nothing(self) -> None:
        assert ceiling_block_failure_edges(TickPlan()) == ()

    def test_a_row_already_blocked_before_this_tick_is_not_a_candidate(self) -> None:
        """``plan.blocked`` is only what THIS tick moves into ``blocked``.
        A row carrying the same ceiling reason that is merely still sitting
        there arrives as a `Reconcile`, never a `Blocked` — so it is not
        re-offered to the edge pass on every subsequent tick.
        """
        plan = TickPlan(
            reconciles=(
                Reconcile(
                    "acme/widgets#40",
                    "exhausted",
                    "fix-round ceiling reached across relaunches (#2972): ...",
                ),
            ),
        )

        assert ceiling_block_failure_edges(plan) == ()

    def test_order_preserving_and_deduplicated(self) -> None:
        plan = TickPlan(
            blocked=(
                self._ceiling("acme/widgets#41"),
                self._ceiling("acme/widgets#40"),
                self._ceiling("acme/widgets#41"),
            ),
        )

        assert ceiling_block_failure_edges(plan) == (
            ("acme/widgets", 41), ("acme/widgets", 40),
        )

    def test_an_unparseable_key_is_skipped(self) -> None:
        plan = TickPlan(blocked=(self._ceiling("not-a-key"),))

        assert ceiling_block_failure_edges(plan) == ()


class TestReclassifyTestFailed:
    """#4210: classify a row from its failing Test leg's own evidence,
    never the generic live-check/next-action wording — the #4202
    incident's own shape.
    """

    def _row(self, **kw) -> StuckRow:
        base = dict(
            queue="drive-queue", key="acme/widgets#40", state="blocked",
            cause=queue_diagnose.CAUSE_CI_PENDING, confidence=queue_diagnose.CONFIDENCE_MEDIUM,
            evidence=(), fresh=True, suppressed=False,
        )
        base.update(kw)
        return StuckRow(**base)

    def test_leaves_a_row_with_no_evidence_entirely_unchanged(self) -> None:
        row = self._row()
        reclassified = _reclassify_test_failed([row], failing_tests_by_key={})
        assert reclassified[0] == row

    def test_leaves_a_row_fully_explained_by_the_base_unchanged(self) -> None:
        # Acceptance case 2: the same failing test also fails on the base
        # — nothing here is the branch's own doing, so the existing
        # baseline-red fold must still be free to suppress it.
        row = self._row()
        reclassified = _reclassify_test_failed(
            [row],
            failing_tests_by_key={"acme/widgets#40": ("tests/test_a.py::test_thin_client",)},
            base_failing_tests_by_repo={
                "acme/widgets": ("tests/test_a.py::test_thin_client",),
            },
        )
        assert reclassified[0].cause == queue_diagnose.CAUSE_CI_PENDING
        assert reclassified[0].suppressed is False

    def test_classifies_test_failed_at_ceiling_when_branch_specific_and_at_ceiling(
        self, monkeypatch,
    ) -> None:
        # Acceptance case 1 (the #4202 replay): one failing test is NOT
        # also failing on the base, and the row's own drive-queue entry
        # has already exhausted the #2972 ceiling.
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        row = self._row(suppressed=True)

        reclassified = _reclassify_test_failed(
            [row],
            failing_tests_by_key={
                "acme/widgets#40": ("tests/test_thin_client_board_audit",),
            },
            base_failing_tests_by_repo={"acme/widgets": ("tests/test_populated_home",)},
            triage_bucket_by_key={"acme/widgets#40": "mechanical"},
        )

        result = reclassified[0]
        assert result.cause == CAUSE_TEST_FAILED_AT_CEILING
        # #4210: "subtract, not mask" — a genuinely branch-specific
        # failure is never withdrawn, even if it arrived already
        # suppressed from an earlier pass.
        assert result.suppressed is False
        assert result.fresh is True
        assert "failing_test=tests/test_thin_client_board_audit" in result.evidence
        assert f"{TRIAGE_BUCKET_EVIDENCE_PREFIX}mechanical" in result.evidence

    def test_classifies_plain_test_failed_when_not_at_the_ceiling(
        self, monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: False,
        )
        row = self._row()

        reclassified = _reclassify_test_failed(
            [row],
            failing_tests_by_key={"acme/widgets#40": ("tests/test_x.py::test_y",)},
        )

        assert reclassified[0].cause == CAUSE_TEST_FAILED

    def test_never_overwrites_a_row_with_no_parseable_key(self, monkeypatch) -> None:
        row = self._row(key="not-a-valid-key")

        reclassified = _reclassify_test_failed(
            [row], failing_tests_by_key={"not-a-valid-key": ("tests/test_x.py::test_y",)},
        )

        assert reclassified[0].cause == queue_diagnose.CAUSE_CI_PENDING


class TestFixitRebudgetEnvironmentalTestFailedAtCeiling:
    """#4210: the triage-bucket-keyed admission path, independent of
    :data:`_FIXIT_REBUDGET_ENVIRONMENTAL_CAUSES`/``confidence``.
    """

    def _row(self, bucket: str | None, **kw) -> StuckRow:
        evidence = ("failing_test=tests/test_x.py::test_y",)
        if bucket is not None:
            evidence = (*evidence, f"{TRIAGE_BUCKET_EVIDENCE_PREFIX}{bucket}")
        base = dict(
            queue="drive-queue", key="acme/widgets#40", state="blocked",
            cause=CAUSE_TEST_FAILED_AT_CEILING, confidence=queue_diagnose.CONFIDENCE_NONE,
            evidence=evidence, fresh=True,
        )
        base.update(kw)
        return StuckRow(**base)

    def test_mechanical_bucket_is_environmental(self) -> None:
        assert _fixit_rebudget_environmental(self._row("mechanical")) is True

    def test_substantive_bucket_is_flailing(self) -> None:
        assert _fixit_rebudget_environmental(self._row("substantive")) is False

    def test_no_bucket_at_all_is_flailing(self) -> None:
        assert _fixit_rebudget_environmental(self._row(None)) is False

    def test_a_stale_row_never_reads_as_environmental_even_mechanical(self) -> None:
        assert _fixit_rebudget_environmental(self._row("mechanical", fresh=False)) is False

    def test_row_triage_bucket_reads_the_marker_back(self) -> None:
        row = self._row("mechanical")
        assert _row_triage_bucket(row) == "mechanical"

    def test_row_triage_bucket_is_none_when_absent(self) -> None:
        row = self._row(None)
        assert _row_triage_bucket(row) is None


class TestInvestigateTestFailedAtCeiling:
    """#4210 end-to-end (within `_investigate`'s own existing wiring): a
    row this sweep reclassified to `CAUSE_TEST_FAILED_AT_CEILING` reaches
    exactly the SAME ceiling-bypass/alert-fallback branches every other
    investigate-eligible cause does — one more confirmation that
    `_reclassify_test_failed` producing the right cause is sufficient; no
    bespoke dispatch path was added for it (#2096).
    """

    def _mechanical_row(self) -> StuckRow:
        reclassified = _reclassify_test_failed(
            [
                StuckRow(
                    queue="drive-queue", key="acme/widgets#40", state="blocked",
                    cause=queue_diagnose.CAUSE_CI_PENDING,
                    confidence=queue_diagnose.CONFIDENCE_MEDIUM,
                    evidence=(), fresh=True, suppressed=True,
                )
            ],
            failing_tests_by_key={
                "acme/widgets#40": ("tests/test_thin_client_board_audit",),
            },
            base_failing_tests_by_repo={"acme/widgets": ("tests/test_populated_home",)},
            triage_bucket_by_key={"acme/widgets#40": "mechanical"},
        )
        return reclassified[0]

    def test_replay_of_4202_dispatches_one_investigate_leg_at_the_ceiling(
        self, monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        monkeypatch.setattr(common, "resolve_and_load_config", lambda path, **k: object())
        monkeypatch.setattr(board_doctor_policy, "_investigate_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(state, "build_board", lambda: object())
        dispatched: list[str] = []

        def fake_dispatch(*a, **k):
            dispatched.append("leg")
            return {
                "dispatched": True, "assignment_id": "asn-1", "machine": "mac1",
                "detail": "dispatched",
            }

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)

        row = self._mechanical_row()
        assert row.cause == CAUSE_TEST_FAILED_AT_CEILING
        assert row.suppressed is False

        assert _investigate(row) is True
        assert dispatched == ["leg"]
        assert state.list_drive_escalations() == []

    def test_substantive_verdict_escalates_once_with_no_leg(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        monkeypatch.setattr(
            common, "resolve_and_load_config", lambda *a, **k: Config(repos=[], machines=[]),
        )

        def dispatch_must_not_be_called(*args, **kwargs):
            raise AssertionError(
                "dispatch_sweep_action must not run for a substantive "
                "test-failed-at-ceiling row"
            )

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_be_called
        )

        reclassified = _reclassify_test_failed(
            [
                StuckRow(
                    queue="drive-queue", key="acme/widgets#40", state="blocked",
                    cause=queue_diagnose.CAUSE_CI_PENDING,
                    confidence=queue_diagnose.CONFIDENCE_MEDIUM,
                    evidence=(), fresh=True, suppressed=True,
                )
            ],
            failing_tests_by_key={
                "acme/widgets#40": ("tests/test_thin_client_board_audit",),
            },
            base_failing_tests_by_repo={"acme/widgets": ("tests/test_populated_home",)},
            triage_bucket_by_key={"acme/widgets#40": "substantive"},
        )
        row = reclassified[0]
        assert row.cause == CAUSE_TEST_FAILED_AT_CEILING

        assert _investigate(row) is False
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"


class TestCiRedMechanicalCeilingBypass:
    """#4262 (quadraui#3200): a `CAUSE_CI_RED` row whose drive-queue entry
    already hit the #2972 ceiling, and has already spent its one lifetime
    #3847 rebudget leg on this issue, still gets ONE #4094 mechanic leg
    when its CURRENT live CI failure triages `BUCKET_MECHANICAL` — checked
    BEFORE `_fixit_rebudget_eligible`, which this exact shape (ceiling-
    blocked AND rebudget already spent) would otherwise refuse."""

    def _row(self) -> StuckRow:
        return StuckRow(
            queue="drive-queue", key="acme/widgets#40", state="blocked",
            cause=queue_diagnose.CAUSE_CI_RED,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=("gh pr checks: failing — Wire types",), fresh=True,
            suppressed=True,
        )

    def _patch_resolution(
        self, monkeypatch, *, detail: CIFailureDetail, pr_number: int = 7,
        branch_sha: str = "sha-ci-red",
    ) -> None:
        repo = Repo(name="acme/widgets", github="acme/widgets", default_branch="main")
        config = Config(repos=[repo], machines=[])
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)
        monkeypatch.setattr(board_doctor_policy, "_triage_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(board_doctor_policy, "_issue_branch", lambda *a, **k: "issue-40-fix")
        monkeypatch.setattr(state, "build_board", lambda: object())

        import coord.branch_model as branch_model
        import coord.ci_github as ci_github
        import coord.ci_store as ci_store
        import coord.github_ops as github_ops

        monkeypatch.setattr(
            github_ops, "find_pr_for_branch", lambda *a, **k: {"number": pr_number},
        )
        monkeypatch.setattr(github_ops, "get_pr_head_sha", lambda *a, **k: branch_sha)
        monkeypatch.setattr(github_ops, "get_compare_diff", lambda *a, **k: None)
        monkeypatch.setattr(github_ops, "get_issue", lambda *a, **k: {"body": ""})
        monkeypatch.setattr(
            branch_model, "resolve_base_branch_for_issue_number", lambda *a, **k: "main",
        )
        monkeypatch.setattr(ci_store, "build_ci_store", lambda *a, **k: object())
        monkeypatch.setattr(ci_github, "build_ci_failure_detail", lambda *a, **k: detail)

    def test_mechanical_verdict_bypasses_ceiling_and_spent_rebudget(
        self, monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        detail = CIFailureDetail(
            check_name="Wire types (generated .pyi / .d.ts) staleness + type-check",
            job_name="wire-types", step_name="Run python3 scripts/gen_wire_types.py",
            log_excerpt="generated/types.pyi is out of date\n",
        )
        self._patch_resolution(monkeypatch, detail=detail)
        # The #3847 lifetime rebudget is already spent for this issue — the
        # exact quadraui#3200 refusal shape — so `_fixit_rebudget_eligible`
        # alone would refuse; the mechanical bypass must still fire.
        monkeypatch.setattr(
            "coord.state.board_doctor_fixit_rebudget_spent", lambda *a, **k: True,
        )

        dispatched: list[tuple] = []

        def fake_mech_dispatch(
            repo_name, issue_number, b, cfg, *, verdict, branch_sha, cause=None, **k,
        ):
            dispatched.append((repo_name, issue_number, verdict.bucket, branch_sha, cause))
            return True

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_mechanic_leg_for_triage", fake_mech_dispatch,
        )

        def dispatch_must_not_run(*a, **k):
            raise AssertionError("ordinary dispatch_sweep_action must not run")

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_run)

        row = self._row()
        assert _investigate(row) is True
        assert dispatched == [
            ("acme/widgets", 40, "mechanical", "sha-ci-red", CAUSE_CI_TRIAGE_MECHANICAL),
        ]
        assert state.list_drive_escalations() == []

    def test_mechanical_verdict_bypasses_ceiling_with_empty_log_excerpt(
        self, monkeypatch,
    ) -> None:
        """Mirrors `test_ci_fix.py`'s
        `test_wire_types_check_name_classifies_mechanical_with_empty_excerpt`
        through THIS board-doctor path: quadraui#3200's own CI check carries
        no matching diagnostics at all, so
        `coord.ci_github._extract_relevant_log_lines` leaves
        `detail.log_excerpt` empty and only the check/job/step name signals
        the failure. The bypass must still reach `triage_ci_failure` (via
        `_ci_triage_text`) rather than bailing out on the empty excerpt
        before ever calling it.
        """
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        detail = CIFailureDetail(
            check_name="Wire types (generated .pyi / .d.ts) staleness + type-check",
            job_name="wire-types",
            step_name="Run python3 scripts/gen_wire_types.py --check",
            log_excerpt="",
            no_diagnostics_matched=True,
        )
        self._patch_resolution(monkeypatch, detail=detail)
        monkeypatch.setattr(
            "coord.state.board_doctor_fixit_rebudget_spent", lambda *a, **k: True,
        )

        dispatched: list[tuple] = []

        def fake_mech_dispatch(
            repo_name, issue_number, b, cfg, *, verdict, branch_sha, cause=None, **k,
        ):
            dispatched.append((repo_name, issue_number, verdict.bucket, branch_sha, cause))
            return True

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_mechanic_leg_for_triage", fake_mech_dispatch,
        )

        def dispatch_must_not_run(*a, **k):
            raise AssertionError("ordinary dispatch_sweep_action must not run")

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_run)

        row = self._row()
        assert _investigate(row) is True
        assert dispatched == [
            ("acme/widgets", 40, "mechanical", "sha-ci-red", CAUSE_CI_TRIAGE_MECHANICAL),
        ]
        assert state.list_drive_escalations() == []

    def test_substantive_verdict_falls_through_to_rebudget_refusal(
        self, monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        detail = CIFailureDetail(
            check_name="tests", job_name="tests", step_name="pytest",
            log_excerpt=(
                "FAILED tests/test_widget.py::test_shape\n"
                "E   AssertionError: widget shape is wrong\n"
            ),
        )
        self._patch_resolution(monkeypatch, detail=detail)

        import subprocess

        monkeypatch.setattr(
            subprocess, "run",
            lambda *a, **k: type(
                "Result", (), {"returncode": 1, "stdout": "", "stderr": "no claude binary"},
            )(),
        )

        def dispatch_must_not_run(*a, **k):
            raise AssertionError("no mechanic leg for a substantive verdict")

        monkeypatch.setattr(
            board_doctor_policy, "dispatch_mechanic_leg_for_triage", dispatch_must_not_run,
        )

        row = self._row()
        assert _ci_red_mechanic_bypass(row, "acme/widgets", 40) is False
        # CAUSE_CI_RED is not in the #3847 environmental-causes set, so
        # `_fixit_rebudget_eligible` refuses too — `_investigate` falls
        # through to its alert fallback exactly like any other
        # ceiling-blocked, non-environmental cause.
        assert _investigate(row) is False
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None


class TestCeilingInfraRestartBypass:
    """#4508: a ceiling-blocked row whose CURRENT head leg died because the
    agent hosting it restarted mid-run must not stay stuck behind that
    leg — it never produced a worker result, so it is not evidence the
    work is broken.
    """

    def _row(self) -> StuckRow:
        return _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

    def _board_with_latest(self, assignment: Assignment) -> Board:
        return Board(active=[], completed=[assignment])

    def test_leg_died_of_agent_restart_predicate(self) -> None:
        restarted = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=40,
            issue_title="t", status="failed",
            failure_reason="agent restarted; subprocess lost",
        )
        ordinary_failure = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=40,
            issue_title="t", status="failed", failure_reason="tests failed",
        )
        assert leg_died_of_agent_restart(restarted) is True
        assert leg_died_of_agent_restart(ordinary_failure) is False
        assert leg_died_of_agent_restart(None) is False

    def test_latest_work_like_assignment_any_status_picks_the_newest(self) -> None:
        older = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=40,
            issue_title="t", status="done", type="work", dispatched_at=1.0,
        )
        newer = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=40,
            issue_title="t", status="failed", type="work", dispatched_at=2.0,
            failure_reason="agent restarted; subprocess lost",
        )
        board = Board(active=[], completed=[older, newer])

        assert latest_work_like_assignment_any_status(
            "acme/widgets", 40, board,
        ) is newer

    def test_dispatches_requeue_and_spends_no_rebudget_on_a_restart_kill(
        self, monkeypatch,
    ) -> None:
        restarted = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=40,
            issue_title="t", status="failed", type="work",
            assignment_id="a69b55a00b41",
            failure_reason="agent restarted; subprocess lost",
        )
        monkeypatch.setattr(state, "build_board", lambda: self._board_with_latest(restarted))

        calls: list[tuple] = []

        def fake_dispatch(action, repo_name, issue_number, *args, **kwargs):
            calls.append((action, repo_name, issue_number))
            return {"requeued": True, "detail": "requeued"}

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)

        row = self._row()
        assert _ceiling_infra_restart_bypass(row, "acme/widgets", 40) is True
        assert calls == [("drive_queue_requeue", "acme/widgets", 40)]
        # #4508's own point: this must spend neither the #2972 ceiling's
        # own budget signal nor the #3847 lifetime rebudget.
        assert state.board_doctor_fixit_rebudget_spent("acme/widgets", 40) is False

    def test_an_ordinary_work_failure_does_not_bypass(self, monkeypatch) -> None:
        ordinary = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=40,
            issue_title="t", status="failed", type="work",
            failure_reason="tests failed: 2 assertions",
        )
        monkeypatch.setattr(state, "build_board", lambda: self._board_with_latest(ordinary))

        def boom(*a, **k):
            raise AssertionError("must not requeue a row whose latest leg is an ordinary failure")

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", boom)

        row = self._row()
        assert _ceiling_infra_restart_bypass(row, "acme/widgets", 40) is False

    def test_investigate_prefers_the_restart_bypass_over_the_rebudget_refusal(
        self, monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        # Already spent — the ordinary ceiling path would refuse outright.
        state.record_board_doctor_fixit_rebudget_spent("acme/widgets", 40)
        restarted = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=40,
            issue_title="t", status="failed", type="work",
            failure_reason="agent restarted; subprocess lost",
        )
        monkeypatch.setattr(state, "build_board", lambda: self._board_with_latest(restarted))

        calls: list[tuple] = []

        def fake_dispatch(action, repo_name, issue_number, *args, **kwargs):
            calls.append((action, repo_name, issue_number))
            return {"requeued": True, "detail": "requeued"}

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)

        row = self._row()
        assert _investigate(row) is True
        assert calls == [("drive_queue_requeue", "acme/widgets", 40)]
        assert state.list_drive_escalations() == []


class _FakeSingleCheckCiStore:
    """Minimal `coord.ci_store.CiStore`-shaped double for #4508's
    single-check bypass: `list_checks_for_pr` (what `failing_required_
    check_names` needs) plus `list_jobs_for_run` (what resolves the one
    failing check's own job, so `_single_check_raw_job_log` can fetch its
    RAW log via `coord.github_ops.get_job_log`).
    """

    def __init__(self, checks: list[CheckRun], jobs: list[JobRun]) -> None:
        self._checks = checks
        self._jobs = jobs

    def list_checks_for_pr(self, repo: str, pr_number: int) -> list[CheckRun]:
        return self._checks

    def list_jobs_for_run(self, repo: str, run_id: str) -> list[JobRun]:
        return self._jobs


class TestCeilingSingleCheckEvidenceFixBypass:
    """#4508: a ceiling-blocked row whose PR has exactly one failing
    required check, and whose RAW job log triages deterministically (a
    ratchet, here), gets ONE targeted fix leg briefed with the extracted
    failure evidence — replaying quadraui#4025's own shape: the lone
    failing check is "Backend line-count ratchet", over its bound.
    """

    _RATCHET_LOG = (
        "Checking backend line counts...\n"
        "path                      loc   min   max   verdict\n"
        "quadraui-binding-core/src 15537 15496 15536 OVER\n"
        "FAILED: backend line-count ratchet tripped\n"
    )

    def _row(self) -> StuckRow:
        return _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED)

    def _patch_resolution(
        self, monkeypatch, *, raw_log: str, pr_number: int = 7, branch_sha: str = "sha-ratchet",
        check_name: str = "Backend line-count ratchet",
    ) -> _FakeSingleCheckCiStore:
        repo = Repo(name="acme/widgets", github="acme/widgets", default_branch="main")
        config = Config(repos=[repo], machines=[])
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)
        monkeypatch.setattr(board_doctor_policy, "_issue_branch", lambda *a, **k: "issue-40-fix")
        monkeypatch.setattr(state, "build_board", lambda: object())

        import coord.ci_github as ci_github
        import coord.ci_store as ci_store
        import coord.github_ops as github_ops

        monkeypatch.setattr(
            github_ops, "find_pr_for_branch", lambda *a, **k: {"number": pr_number},
        )
        monkeypatch.setattr(github_ops, "get_pr_head_sha", lambda *a, **k: branch_sha)
        monkeypatch.setattr(github_ops, "get_job_log", lambda *a, **k: raw_log)

        check = CheckRun(
            name=check_name, status="completed", conclusion="failure",
            url="https://github.com/acme/widgets/actions/runs/999",
            run_id="999", started_at=None, completed_at=None,
        )
        job = JobRun(
            name=check_name, conclusion="failure", runner_name="runner-1",
            steps=[], job_id="12345",
        )
        fake_store = _FakeSingleCheckCiStore(checks=[check], jobs=[job])
        monkeypatch.setattr(ci_store, "build_ci_store", lambda *a, **k: fake_store)
        monkeypatch.setattr(
            ci_github, "failing_required_check_names",
            lambda store, repo_github, pr: [check_name],
        )
        return fake_store

    def test_dispatches_one_fix_with_check_name_and_numbers_then_requeues(
        self, monkeypatch,
    ) -> None:
        self._patch_resolution(monkeypatch, raw_log=self._RATCHET_LOG)

        requeue_calls: list[tuple] = []

        def fake_dispatch(action, repo_name, issue_number, *args, **kwargs):
            requeue_calls.append((action, repo_name, issue_number))
            return {"requeued": True, "detail": "requeued"}

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", fake_dispatch)

        row = self._row()
        assert _single_check_evidence_fix_bypass(row, "acme/widgets", 40) is True
        assert requeue_calls == [("drive_queue_requeue", "acme/widgets", 40)]

        pinned = state.issue_context_block("acme/widgets", 40)
        assert "Backend line-count ratchet" in pinned
        assert "15537" in pinned
        assert "15536" in pinned
        assert "OVER" in pinned

        audit = state.list_audit_log(
            event_type=CEILING_SINGLE_CHECK_FIX_EVENT, repo="acme/widgets", issue=40,
        )
        entries = audit.get("entries") or ()
        assert len(entries) == 1
        assert entries[0]["details"]["sha"] == "sha-ratchet"
        assert entries[0]["details"]["check"] == "Backend line-count ratchet"

    def test_second_attempt_at_the_same_sha_and_check_is_a_noop(
        self, monkeypatch,
    ) -> None:
        self._patch_resolution(monkeypatch, raw_log=self._RATCHET_LOG)
        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action",
            lambda *a, **k: {"requeued": True, "detail": "requeued"},
        )

        row = self._row()
        assert _single_check_evidence_fix_bypass(row, "acme/widgets", 40) is True

        def boom(*a, **k):
            raise AssertionError("must not dispatch a second fix for the same (row, check, sha)")

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", boom)

        assert _single_check_evidence_fix_bypass(row, "acme/widgets", 40) is False

    def test_a_fresh_sha_gets_its_own_attempt(self, monkeypatch) -> None:
        self._patch_resolution(monkeypatch, raw_log=self._RATCHET_LOG, branch_sha="sha-one")
        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action",
            lambda *a, **k: {"requeued": True, "detail": "requeued"},
        )
        row = self._row()
        assert _single_check_evidence_fix_bypass(row, "acme/widgets", 40) is True

        self._patch_resolution(monkeypatch, raw_log=self._RATCHET_LOG, branch_sha="sha-two")
        calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action",
            lambda action, repo_name, issue_number, *a, **k: (
                calls.append((action, repo_name, issue_number))
                or {"requeued": True, "detail": "requeued"}
            ),
        )
        assert _single_check_evidence_fix_bypass(row, "acme/widgets", 40) is True
        assert calls == [("drive_queue_requeue", "acme/widgets", 40)]

    def test_two_failing_required_checks_is_not_single_check(self, monkeypatch) -> None:
        self._patch_resolution(monkeypatch, raw_log=self._RATCHET_LOG)
        import coord.ci_github as ci_github

        monkeypatch.setattr(
            ci_github, "failing_required_check_names",
            lambda *a, **k: ["Backend line-count ratchet", "Some other check"],
        )

        def boom(*a, **k):
            raise AssertionError("must not dispatch when more than one check is failing")

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", boom)

        row = self._row()
        assert _single_check_evidence_fix_bypass(row, "acme/widgets", 40) is False

    def test_non_deterministic_raw_log_does_not_dispatch(self, monkeypatch) -> None:
        self._patch_resolution(
            monkeypatch,
            raw_log="some unrelated informational output with no known failure signal\n",
        )

        def boom(*a, **k):
            raise AssertionError("must not dispatch without a deterministic signal")

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", boom)

        row = self._row()
        assert _single_check_evidence_fix_bypass(row, "acme/widgets", 40) is False

    def test_investigate_reaches_the_single_check_bypass_past_a_spent_rebudget(
        self, monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        state.record_board_doctor_fixit_rebudget_spent("acme/widgets", 40)
        self._patch_resolution(monkeypatch, raw_log=self._RATCHET_LOG)
        monkeypatch.setattr(
            board_doctor_policy, "dispatch_sweep_action",
            lambda *a, **k: {"requeued": True, "detail": "requeued"},
        )

        row = self._row()
        assert _investigate(row) is True
        assert state.list_drive_escalations() == []


class _FakeInfraCiStore:
    """A minimal `coord.ci_store.CiStore`-shaped double exposing
    `rerun_failed_for_pr` and (#4292) `list_checks_for_pr` — the methods
    :func:`board_doctor_policy._ci_red_infra_rerun_bypass` and
    :func:`board_doctor_policy._failing_jobs_label` call.

    *checks*, when given, is what `list_checks_for_pr` reports — letting a
    test assert every still-failing required job gets named, not just the
    one :class:`CIFailureDetail` happens to describe. Left ``None`` (the
    default every pre-#4292 test still constructs), `list_checks_for_pr`
    reports nothing, so `_failing_jobs_label` falls back to *detail*'s own
    single name exactly as it did before this roster existed.
    """

    def __init__(self, *, ok: bool = True, checks: "list[CheckRun] | None" = None) -> None:
        self.ok = ok
        self.calls: list[tuple[str, int]] = []
        self.checks = checks or []

    def rerun_failed_for_pr(self, repo: str, number: int) -> bool:
        self.calls.append((repo, number))
        return self.ok

    def list_checks_for_pr(self, repo: str, number: int) -> "list[CheckRun]":
        return self.checks


class TestCiRedInfraRerunBypass:
    """#4282 (quadraui#3204): a `CAUSE_CI_RED`/`CAUSE_INTEGRATION_RED` row
    whose CURRENT live CI failure is a lost/cancelled runner gets a plain
    `coord ci rerun ... --failed` instead of an ordinary fix-it leg, capped
    per head SHA, escalating once past the cap — never silently
    `converged-noop` forever."""

    def _row(self) -> StuckRow:
        return StuckRow(
            queue="drive-queue", key="acme/widgets#40", state="blocked",
            cause=queue_diagnose.CAUSE_CI_RED,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=("gh pr checks: failing — tui + win — windows-latest",),
            fresh=True,
        )

    def _patch_resolution(
        self, monkeypatch, *, detail: CIFailureDetail, ci_store=None,
        pr_number: int = 7, branch_sha: str = "sha-infra-red",
        in_flight_detail: str | None = None,
    ) -> _FakeInfraCiStore:
        repo = Repo(name="acme/widgets", github="acme/widgets", default_branch="main")
        config = Config(repos=[repo], machines=[])
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)
        monkeypatch.setattr(board_doctor_policy, "_triage_tier_enabled", lambda *a, **k: True)
        monkeypatch.setattr(board_doctor_policy, "_issue_branch", lambda *a, **k: "issue-40-fix")
        monkeypatch.setattr(state, "build_board", lambda: object())

        import coord.board_doctor_permissions as board_doctor_permissions
        import coord.ci_github as ci_github
        import coord.ci_store as ci_store_mod
        import coord.github_ops as github_ops

        monkeypatch.setattr(
            board_doctor_permissions, "_in_flight_work_detail",
            lambda *a, **k: in_flight_detail,
        )
        monkeypatch.setattr(
            github_ops, "find_pr_for_branch", lambda *a, **k: {"number": pr_number},
        )
        monkeypatch.setattr(github_ops, "get_pr_head_sha", lambda *a, **k: branch_sha)
        store = ci_store if ci_store is not None else _FakeInfraCiStore()
        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: store)
        monkeypatch.setattr(ci_github, "build_ci_failure_detail", lambda *a, **k: detail)
        return store

    def test_infra_verdict_triggers_rerun_under_cap(self, monkeypatch) -> None:
        # The exact quadraui#3204 shape: no error was ever produced, and
        # the job/step METADATA (not log-text emptiness — #4282 review)
        # says it never got past runner setup.
        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        store = self._patch_resolution(monkeypatch, detail=detail)

        row = self._row()
        assert _ci_red_infra_rerun_bypass(row, "acme/widgets", 40) is True
        assert store.calls == [("acme/widgets", 7)]
        assert state.list_drive_escalations() == []
        counter = state.board_doctor_row_state(
            "drive-queue", _ci_infra_rerun_counter_key(row, "sha-infra-red"),
        )
        assert counter.get("count") == 1

    def test_infra_verdict_past_the_cap_escalates_once_without_rerunning(
        self, monkeypatch,
    ) -> None:
        from coord.merge_queue import MAX_CI_INFRA_RERUNS

        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        store = self._patch_resolution(monkeypatch, detail=detail)
        row = self._row()
        counter_key = _ci_infra_rerun_counter_key(row, "sha-infra-red")
        for _ in range(MAX_CI_INFRA_RERUNS):
            state.record_board_doctor_observation(
                "drive-queue", counter_key, "ci_infra_rerun",
            )

        assert _ci_red_infra_rerun_bypass(row, "acme/widgets", 40) is True
        # Already at the cap — no further `gh run rerun --failed` call.
        assert store.calls == []
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None

    def test_substantive_verdict_falls_through_without_rerunning(
        self, monkeypatch,
    ) -> None:
        detail = CIFailureDetail(
            check_name="tests", job_name="tests", step_name="pytest",
            log_excerpt=(
                "FAILED tests/test_widget.py::test_shape\n"
                "E   AssertionError: widget shape is wrong\n"
            ),
        )
        store = self._patch_resolution(monkeypatch, detail=detail)

        row = self._row()
        assert _ci_red_infra_rerun_bypass(row, "acme/widgets", 40) is False
        assert store.calls == []
        assert state.list_drive_escalations() == []

    def test_real_failure_with_filtered_empty_excerpt_does_not_rerun(
        self, monkeypatch,
    ) -> None:
        # #4282 review's exact bug: `detail.log_excerpt` is already
        # filtered down to rustc/`##[error]`/Rust-test-harness shapes
        # (`coord.ci_github._extract_relevant_log_lines`), so a pytest
        # failure in a non-Rust repo comes back as `""` just like a
        # genuinely dead job's would. `verdictless_job=False` (the job's
        # own step metadata shows it ran well past setup) must be what
        # keeps this from being misclassified as infra, not the emptiness
        # of the excerpt text.
        detail = CIFailureDetail(
            check_name="tests", job_name="tests", step_name="pytest",
            log_excerpt="", verdictless_job=False,
        )
        store = self._patch_resolution(monkeypatch, detail=detail)

        row = self._row()
        assert _ci_red_infra_rerun_bypass(row, "acme/widgets", 40) is False
        assert store.calls == []
        assert state.list_drive_escalations() == []

    def test_in_flight_leg_declines_without_touching_ci(self, monkeypatch) -> None:
        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        store = self._patch_resolution(
            monkeypatch, detail=detail,
            in_flight_detail=(
                "acme/widgets#40 already has a running or pending "
                "assignment — a CI infra rerun is already in flight, not "
                "acting a second time"
            ),
        )

        row = self._row()
        assert _ci_red_infra_rerun_bypass(row, "acme/widgets", 40) is False
        assert store.calls == []

    def test_wired_into_investigate_before_the_ceiling_check(
        self, monkeypatch,
    ) -> None:
        """An infra-triaged row gets its rerun even when the #2972 ceiling
        has ALSO fired — unlike the mechanical bypass, this one does not
        wait for the ceiling at all."""
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        detail = CIFailureDetail(
            check_name="wheel (macos-latest)", job_name="wheel", log_excerpt="",
            verdictless_job=True,
        )
        store = self._patch_resolution(monkeypatch, detail=detail)

        def dispatch_must_not_run(*a, **k):
            raise AssertionError("no ordinary fix-it leg for an infra verdict")

        monkeypatch.setattr(board_doctor_policy, "dispatch_sweep_action", dispatch_must_not_run)

        row = self._row()
        assert _investigate(row) is True
        assert store.calls == [("acme/widgets", 7)]

    def test_requested_rerun_names_every_failing_required_job(
        self, monkeypatch,
    ) -> None:
        """#4292: the audit/log line says a rerun was REQUESTED — what the
        `gh run rerun --failed` exit code actually confirms — never
        "reran", which would claim the CI run itself finished. Names every
        currently-failing required check (`coord.ci_github.
        failing_required_check_names`), not just the single one
        `CIFailureDetail` happens to describe."""
        from coord.audit import query_audit_log

        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        checks = [
            CheckRun(
                name="tui + win — windows-latest", status="completed",
                conclusion="failure", url="", run_id="1",
                started_at=None, completed_at=None,
            ),
            CheckRun(
                name="tui + mac — macos-latest", status="completed",
                conclusion="failure", url="", run_id="2",
                started_at=None, completed_at=None,
            ),
        ]
        store = self._patch_resolution(
            monkeypatch, detail=detail, ci_store=_FakeInfraCiStore(checks=checks),
        )

        row = self._row()
        assert _ci_red_infra_rerun_bypass(row, "acme/widgets", 40) is True
        assert store.calls == [("acme/widgets", 7)]

        log = query_audit_log(event_type="ci_infra_rerun", repo="acme/widgets", issue=40)
        assert len(log["entries"]) == 1
        summary = log["entries"][0]["summary"]
        assert "requested rerun of" in summary
        assert "reran" not in summary
        assert "tui + win — windows-latest" in summary
        assert "tui + mac — macos-latest" in summary

    def test_cap_exceeded_escalation_names_every_failing_required_job(
        self, monkeypatch,
    ) -> None:
        """#4292: past the cap, the escalation must list every job still
        red — `build_ci_failure_detail` (which produced *detail*)
        deliberately describes only ONE of several simultaneously-failing
        checks (see its own docstring), so naming just that one would hide
        every other still-red required job from the human being paged."""
        from coord.merge_queue import MAX_CI_INFRA_RERUNS

        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        checks = [
            CheckRun(
                name="tui + win — windows-latest", status="completed",
                conclusion="failure", url="", run_id="1",
                started_at=None, completed_at=None,
            ),
            CheckRun(
                name="tui + mac — macos-latest", status="completed",
                conclusion="failure", url="", run_id="2",
                started_at=None, completed_at=None,
            ),
        ]
        store = self._patch_resolution(
            monkeypatch, detail=detail, ci_store=_FakeInfraCiStore(checks=checks),
        )
        row = self._row()
        counter_key = _ci_infra_rerun_counter_key(row, "sha-infra-red")
        for _ in range(MAX_CI_INFRA_RERUNS):
            state.record_board_doctor_observation(
                "drive-queue", counter_key, "ci_infra_rerun",
            )

        assert _ci_red_infra_rerun_bypass(row, "acme/widgets", 40) is True
        assert store.calls == []
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None
        gate_readings = escalation["gate_readings"]
        assert "tui + win — windows-latest" in gate_readings
        assert "tui + mac — macos-latest" in gate_readings

    def test_stale_head_sha_counter_pruned_once_branch_moves_on(
        self, monkeypatch,
    ) -> None:
        """#4292: a per-head-SHA `ci_infra_rerun` counter for a SHA that is
        no longer this row's live head is dropped the next time this path
        resolves a fresh head SHA. `coord.board_doctor.sweep`'s own
        absent-row cleanup (`board_doctor_tracked_rows`/
        `clear_board_doctor_row`) never reaches it on its own — the ROW
        itself (queue, row.key) is still present every sweep, just pointed
        at a newer SHA, so without this the SHA-keyed counters pile up
        forever across pushes."""
        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        self._patch_resolution(monkeypatch, detail=detail, branch_sha="sha-old")
        row = self._row()
        assert _ci_red_infra_rerun_bypass(row, "acme/widgets", 40) is True

        old_counter_key = _ci_infra_rerun_counter_key(row, "sha-old")
        assert state.board_doctor_row_state("drive-queue", old_counter_key) != {}

        self._patch_resolution(monkeypatch, detail=detail, branch_sha="sha-new")
        assert _ci_red_infra_rerun_bypass(row, "acme/widgets", 40) is True

        new_counter_key = _ci_infra_rerun_counter_key(row, "sha-new")
        assert state.board_doctor_row_state("drive-queue", old_counter_key) == {}
        assert state.board_doctor_row_state("drive-queue", new_counter_key) != {}


class TestCiRedConvergenceBypass(TestCiRedInfraRerunBypass):
    """#4291: the SAME infra-rerun-cap bypass, reached through
    :data:`CONVERGENCE_BYPASS_DISPATCHERS` / :func:`_ci_red_convergence_bypass`
    — the row-only wrapper `coord.board_doctor.sweep`'s own
    ``convergence_bypass`` hook calls once the row's generic convergence
    counter has ALREADY run out, so this cap's own escalation still fires
    instead of being pre-empted by the generic converged-noop alert."""

    def test_registered_for_both_ci_shaped_causes(self) -> None:
        assert CONVERGENCE_BYPASS_DISPATCHERS[queue_diagnose.CAUSE_CI_RED] is (
            _ci_red_convergence_bypass
        )
        assert CONVERGENCE_BYPASS_DISPATCHERS[queue_diagnose.CAUSE_INTEGRATION_RED] is (
            _ci_red_convergence_bypass
        )

    def test_wrapper_reruns_under_cap_from_just_the_row(self, monkeypatch) -> None:
        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        store = self._patch_resolution(monkeypatch, detail=detail)

        row = self._row()
        assert _ci_red_convergence_bypass(row) is True
        assert store.calls == [("acme/widgets", 7)]
        assert state.list_drive_escalations() == []

    def test_wrapper_escalates_past_the_cap_from_just_the_row(self, monkeypatch) -> None:
        from coord.merge_queue import MAX_CI_INFRA_RERUNS

        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        store = self._patch_resolution(monkeypatch, detail=detail)
        row = self._row()
        counter_key = _ci_infra_rerun_counter_key(row, "sha-infra-red")
        for _ in range(MAX_CI_INFRA_RERUNS):
            state.record_board_doctor_observation(
                "drive-queue", counter_key, "ci_infra_rerun",
            )

        # This is exactly #4291's complaint: past CONVERGENCE_LIMIT, the
        # sweep's tier dispatch stops calling `_investigate` (and so stops
        # reaching `_ci_red_infra_rerun_bypass`) at all — the wrapper this
        # issue adds is what lets the cap's own escalation still fire from
        # `sweep`'s `convergence_bypass` hook instead.
        assert _ci_red_convergence_bypass(row) is True
        assert store.calls == []
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None

    def test_wrapper_returns_false_when_cap_escalation_not_confirmed(
        self, monkeypatch,
    ) -> None:
        """#4291 review: `escalation_alert_dispatcher` failing (or
        returning :data:`ALERT_SKIPPED`) past the rerun cap must NOT look
        like "fully handled" to `sweep`'s ``convergence_bypass`` hook —
        the wrapper's own contract (``require_confirmed_escalation=True``)
        is exactly what tells `_ci_red_infra_rerun_bypass` to surface that
        instead of papering over it with an unconditional ``True``."""
        from coord.merge_queue import MAX_CI_INFRA_RERUNS

        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        self._patch_resolution(monkeypatch, detail=detail)
        monkeypatch.setattr(
            board_doctor_policy, "escalation_alert_dispatcher", lambda row: False,
        )
        row = self._row()
        counter_key = _ci_infra_rerun_counter_key(row, "sha-infra-red")
        for _ in range(MAX_CI_INFRA_RERUNS):
            state.record_board_doctor_observation(
                "drive-queue", counter_key, "ci_infra_rerun",
            )

        assert _ci_red_convergence_bypass(row) is False
        assert state.get_drive_escalation("acme/widgets", 40) is None

    def test_sweep_still_alerts_when_cap_escalation_fails_past_convergence_limit(
        self, monkeypatch,
    ) -> None:
        """Companion to ``test_sweep_reaches_the_rerun_cap_escalation_...``
        above: when the cap's own escalation attempt does NOT confirm
        delivery, the generic alert path must still run — never a silent
        ``action="convergence-bypass"`` recorded for an alert that never
        fired (#4291 review's exact regression)."""
        from coord.board_doctor import sweep
        from coord.merge_queue import MAX_CI_INFRA_RERUNS

        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        self._patch_resolution(monkeypatch, detail=detail)
        monkeypatch.setattr(
            board_doctor_policy, "escalation_alert_dispatcher", lambda row: False,
        )

        row = self._row()
        counter_key = _ci_infra_rerun_counter_key(row, "sha-infra-red")
        for _ in range(MAX_CI_INFRA_RERUNS):
            state.record_board_doctor_observation(
                "drive-queue", counter_key, "ci_infra_rerun",
            )

        generic_alert_calls = []

        def generic_alert(row: StuckRow) -> bool:
            generic_alert_calls.append(row)
            return True

        for _ in range(3):
            report = sweep(
                [row],
                auto_dispatchers=AUTO_DISPATCHERS,
                alert_dispatcher=generic_alert,
                convergence_bypass=CONVERGENCE_BYPASS_DISPATCHERS,
                convergence_limit=3,
            )

        assert report.decisions[0].action != "convergence-bypass"
        assert generic_alert_calls

    def test_wrapper_declines_on_an_unparseable_key(self) -> None:
        row = StuckRow(
            queue="drive-queue", key="not-a-repo-issue-key", state="blocked",
            cause=queue_diagnose.CAUSE_CI_RED,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=(), fresh=True,
        )
        assert _ci_red_convergence_bypass(row) is False

    def test_sweep_reaches_the_rerun_cap_escalation_past_convergence_limit(
        self, monkeypatch,
    ) -> None:
        """End-to-end through `coord.board_doctor.sweep` itself (#4291's
        acceptance bar): a `CAUSE_CI_RED` row past `CONVERGENCE_LIMIT`
        reaches the rerun-cap escalation, not the generic converged-noop
        alert."""
        from coord.board_doctor import sweep
        from coord.merge_queue import MAX_CI_INFRA_RERUNS

        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        self._patch_resolution(monkeypatch, detail=detail)

        row = self._row()
        counter_key = _ci_infra_rerun_counter_key(row, "sha-infra-red")
        for _ in range(MAX_CI_INFRA_RERUNS):
            state.record_board_doctor_observation(
                "drive-queue", counter_key, "ci_infra_rerun",
            )

        def alert_must_not_run(*a, **k):
            raise AssertionError(
                "the generic alert path must not pre-empt the rerun-cap's "
                "own escalation"
            )

        for _ in range(3):
            report = sweep(
                [row],
                auto_dispatchers=AUTO_DISPATCHERS,
                alert_dispatcher=alert_must_not_run,
                convergence_bypass=CONVERGENCE_BYPASS_DISPATCHERS,
                convergence_limit=3,
            )

        assert report.decisions[0].action == "convergence-bypass"
        escalation = state.get_drive_escalation("acme/widgets", 40)
        assert escalation is not None


class TestNeedsDecompositionReplayEscapedThreeChildVerdict:
    """#4215 item 3 ("auto-split no-ops on a valid verdict"): replays the
    exact shape #4211's live incident reported -- a terminal decomposition-
    followup leg (``47e87b6dae54`` in that incident) whose own final
    message is a valid ``SIZE_TRIAGE_VERDICT: split`` / three ``## Child
    N:`` blocks / ``END_SIZE_TRIAGE`` verdict, fetched as the RAW
    ``claude -p --output-format stream-json`` log (so the verdict's own
    line breaks are a literal two-character ``\\n`` in *that* text, not a
    real newline) through
    :func:`coord.board_doctor_policy._consume_decomposition_leg`'s
    production entry point (``AUTO_DISPATCHERS[CAUSE_NEEDS_DECOMPOSITION]``).

    ``final_message_from_log_text`` already decodes this shape correctly
    before ever handing the text to ``consume_split_verdict`` -- this is a
    same-shape regression guard in THIS module's own test file rather than
    relying solely on ``tests/test_board_doctor.py``'s existing coverage of
    that decode step, since a future change to either file must not
    silently reopen the gap for the other. The escaped-log hypothesis the
    issue asked to verify is therefore NOT what produced the incident's
    two ``auto-dispatch-noop`` lines; what did is replayed verbatim by
    ``TestNeedsDecompositionGateRejectedVerdictIsWhyTheSweepNoOpped``
    below, off ``47e87b6dae54``'s own recorded verdict.
    """

    REPO = "widgets"
    ISSUE = 4211

    @staticmethod
    def _config() -> Config:
        config = Config(
            repos=[Repo(name="widgets", github="acme/widgets")],
            machines=[
                Machine(
                    name="dell64", host="dell64.tail", repos=["widgets"],
                    repo_paths={"widgets": "/home/dell64/widgets"},
                ),
            ],
        )
        config.decomposition.auto_split.enabled = True
        return config

    def _row(self) -> StuckRow:
        from coord.models import NEEDS_DECOMPOSITION_MARKER

        return StuckRow(
            queue="drive-queue",
            key=f"{self.REPO}#{self.ISSUE}",
            state="parked",
            cause=queue_diagnose.CAUSE_NEEDS_DECOMPOSITION,
            confidence="high",
            evidence=(f"last_reason: {NEEDS_DECOMPOSITION_MARKER} ...",),
        )

    def test_three_child_verdict_in_a_raw_stream_json_log_still_files(
        self, monkeypatch,
    ) -> None:
        import json as _json

        from coord.decomposition_chat import board_doctor_decomposition_review_target_for

        config = self._config()
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)

        final_message = (
            "SIZE_TRIAGE_VERDICT: split\n"
            "## Child 1: API surface\n"
            "Do the API half.\n\n"
            "## Files\n"
            "- coord/api_part.py\n\n"
            "## Child 2: CLI wiring\n"
            "Do the CLI half.\n\n"
            "## Files\n"
            "- coord/cli_part.py\n\n"
            "## Child 3: Docs\n"
            "Write the docs.\n\n"
            "## Files\n"
            "- docs/part.md\n\n"
            "END_SIZE_TRIAGE\n"
        )
        # A genuine stream-json log: each line is its own JSON event, so
        # the verdict's newlines round-trip as a literal `\n` substring in
        # `raw_log` itself -- exactly the shape the incident reported.
        raw_log = "\n".join(
            _json.dumps(e)
            for e in [
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "thinking..."}]},
                },
                {"type": "result", "result": final_message},
            ]
        )
        assert "\\n" in raw_log  # the escaped shape this test guards against

        board = Board(
            active=[],
            completed=[
                Assignment(
                    machine_name="dell64", repo_name=self.REPO, issue_number=self.ISSUE,
                    issue_title="[size-triage] A giant issue", status="done",
                    review_target=board_doctor_decomposition_review_target_for(self.ISSUE),
                    assignment_id="47e87b6dae54", dispatched_at=1.0,
                ),
            ],
        )
        monkeypatch.setattr("coord.state.build_board", lambda: board)
        monkeypatch.setattr(
            "coord.notify._fetch_raw_log_text_by_id", lambda *a, **k: raw_log
        )
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"state": "OPEN", "title": "A giant issue"},
        )
        monkeypatch.setattr("coord.github_ops.get_open_issues", lambda *a, **k: [])

        consumed: list[str] = []

        def fake_consume_split_verdict(raw_response, **kwargs):
            consumed.append(raw_response)
            return 9000

        monkeypatch.setattr(
            "coord.decomposition_chat.consume_split_verdict", fake_consume_split_verdict,
        )

        result = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())

        assert result is True
        assert len(consumed) == 1
        # The decoded verdict text -- real newlines, all three children --
        # reached the filer, not the raw escaped stream-json log.
        assert consumed[0] == final_message
        assert "\\n" not in consumed[0]
        assert consumed[0].count("## Child") == 3
        assert state.list_drive_escalations() == []


class TestNeedsDecompositionGateRejectedVerdictIsWhyTheSweepNoOpped:
    """#4215 item 3, root-caused: the verdict assignment ``47e87b6dae54``
    actually produced for claude-coordinator#4211 is replayed VERBATIM
    below (:data:`VERDICT`, copied from that leg's own recorded
    ``stream-json`` log) through the whole production chain --
    ``final_message_from_log_text`` -> ``parse_size_triage_response`` ->
    ``coord.preflight_size.verify_split_proposal`` -- with nothing in that
    chain faked.

    It decodes and parses cleanly into three children, and
    ``verify_split_proposal`` then REFUSES it: Child 2's scope prose says
    "depends on Child 1 landing first" while declaring no ``After: Child
    1`` line, which is a prose-only dependency (that gate's check 3,
    #4064). ``consume_split_verdict`` turns the refusal into
    ``SizeTriageError``, so ``_consume_decomposition_leg`` returns
    ``False`` and `sweep` records ``action="auto-dispatch-noop"`` -- the
    exact line the live sweeps logged, for a verdict that is *syntactically*
    a valid three-child split and semantically not a fileable one. The
    reason can never change by itself (a terminal leg's log is immutable),
    which is why two sweeps in a row produced the identical no-op.

    The production behaviour this locks in is that the gate's own reason
    text -- which names the offending child and the one-line edit that
    would make the split fileable -- reaches the row's escalation, instead
    of only the sweep process's stderr.
    """

    REPO = "widgets"
    ISSUE = 4211

    #: ``47e87b6dae54``'s verdict, verbatim: a `split` verdict, three
    #: children, each with a `## Files` scope, and Child 2 naming its
    #: dependency on Child 1 in prose only.
    VERDICT = (
        'SIZE_TRIAGE_VERDICT: split\n'
        '## Child 1: Intervention record per drive-queue row (`coord drive-queue note`)\n'
        'Add a persisted, timestamped intervention record (by/did/next/sha) on a '
        'drive-queue row. New `coord drive-queue note <repo> <N> --by --did --next '
        "[--sha]` CLI command writes it; the row's displayed reason becomes `held: "
        "<who> — <did>; next: <next>` in `drive-queue list`, the board API, and "
        "dependents' reasons (`waiting on #N (held by <who>)` instead of \"will "
        'never satisfy"). A record goes stale after a configurable window (default '
        '6h) and renders as stale.\n'
        '\n'
        '## Files\n'
        '- coord/state.py\n'
        '- coord/commands/drive_queue.py\n'
        '- coord/drive_queue.py\n'
        '- coord/serve_app.py\n'
        '- tests/test_drive_queue_intervention.py\n'
        '\n'
        '## Child 2: Detect out-of-band rescue pushes and auto-resume with missing '
        'gates only\n'
        "When a blocked/held row's branch head moves to a commit no coord leg "
        'pushed, automatically record `held: out-of-band push <sha>` (reusing Child '
        "1's record storage — depends on Child 1 landing first). Separately, when "
        "such a row's PR goes CI-green on a head newer than the last coord push, "
        'the tick dispatches only the missing pipeline gates (Test, then review) on '
        'the existing branch — no new Work leg, no fix-round spend, no remove+add; '
        'a red result afterward returns to blocked with the record kept. These two '
        "are combined because the issue's own replay acceptance test (#4202 shape) "
        'exercises detection and resume together as one flow.\n'
        '\n'
        '## Files\n'
        '- coord/reconcile.py\n'
        '- coord/drive_queue.py\n'
        '- coord/state.py\n'
        '- coord/serve_app.py\n'
        '- tests/test_drive_queue_rescue_resume.py\n'
        '\n'
        '## Child 3: Settle stale `merged-partial` rows when their issue closes\n'
        'Extend the existing live self-heal recheck loop '
        "(`drive_queue.py`'s `STATE_PARKED/STATE_BLOCKED/STATE_FAILED` sweep) to "
        'also cover `STATE_MERGED_PARTIAL`: when such a '
        "row's issue closes (via follow-through filing the remainder, or by hand), "
        'move the row to `done` with the closing reason, and have dependents '
        'resolve it as landed. An open `merged-partial` row whose issue '
        'follow-through declined to split keeps showing that reason instead of the '
        "stale merge line. This is independent of Child 1/2's intervention-record "
        'infrastructure.\n'
        '\n'
        '## Files\n'
        '- coord/drive_queue.py\n'
        '- coord/reconcile.py\n'
        '- tests/test_drive_queue_merged_partial_settle.py\n'
        'END_SIZE_TRIAGE\n'
    )

    @staticmethod
    def _config() -> Config:
        config = Config(
            repos=[Repo(name="widgets", github="acme/widgets")],
            machines=[
                Machine(
                    name="dell64", host="dell64.tail", repos=["widgets"],
                    repo_paths={"widgets": "/home/dell64/widgets"},
                ),
            ],
        )
        config.decomposition.auto_split.enabled = True
        return config

    def _row(self) -> StuckRow:
        from coord.models import NEEDS_DECOMPOSITION_MARKER

        return StuckRow(
            queue="drive-queue",
            key=f"{self.REPO}#{self.ISSUE}",
            state="parked",
            cause=queue_diagnose.CAUSE_NEEDS_DECOMPOSITION,
            confidence="high",
            evidence=(f"last_reason: {NEEDS_DECOMPOSITION_MARKER} ...",),
        )

    def _arrange(self, monkeypatch) -> list[str]:
        """Wire the live-incident board/log/GitHub reads and return the
        list every attempted ``create_issue`` call appends to."""
        import json as _json

        from coord.decomposition_chat import (
            board_doctor_decomposition_review_target_for,
        )

        config = self._config()
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)

        raw_log = "\n".join(
            _json.dumps(e)
            for e in [
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "reading..."}]},
                },
                {"type": "result", "result": self.VERDICT},
            ]
        )
        board = Board(
            active=[],
            completed=[
                Assignment(
                    machine_name="dell64", repo_name=self.REPO, issue_number=self.ISSUE,
                    issue_title="[size-triage] A giant scheduler issue", status="done",
                    review_target=board_doctor_decomposition_review_target_for(self.ISSUE),
                    assignment_id="47e87b6dae54", dispatched_at=1.0,
                ),
            ],
        )
        monkeypatch.setattr("coord.state.build_board", lambda: board)
        monkeypatch.setattr(
            "coord.notify._fetch_raw_log_text_by_id", lambda *a, **k: raw_log
        )
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {
                "state": "OPEN", "title": "A giant scheduler issue", "body": "...",
            },
        )
        monkeypatch.setattr("coord.github_ops.get_open_issues", lambda *a, **k: [])

        filed: list[str] = []

        def _record_created(repo_github, title, body, **kwargs):
            filed.append(title)
            return 9001

        monkeypatch.setattr("coord.github_ops.create_issue", _record_created)
        return filed

    def test_the_real_verdict_decodes_and_parses_but_the_gate_refuses_it(self) -> None:
        # The escaped-log hypothesis, falsified at the source: the decode
        # and the parser both succeed on this exact text, and all three
        # children survive -- `verify_split_proposal` is the step that
        # refuses, naming Child 2's prose-only dependency.
        from coord.decomposition_chat import parse_size_triage_response
        from coord.preflight_size import verify_split_proposal

        proposal = parse_size_triage_response(
            self.VERDICT,
            repo_name=self.REPO,
            issue_number=self.ISSUE,
            issue_title="A giant scheduler issue",
        )
        assert proposal is not None
        assert len(proposal.chunks) == 3
        assert all(chunk.files_likely for chunk in proposal.chunks)
        assert proposal.chunks[1].after == ()

        verification = verify_split_proposal(proposal)
        assert verification.ok is False
        assert "child 2" in verification.reason
        assert "After: Child 1" in verification.reason

    def test_the_sweep_noops_and_the_escalation_carries_the_gates_reason(
        self, monkeypatch,
    ) -> None:
        filed = self._arrange(monkeypatch)

        result = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())

        # The `auto-dispatch-noop` the live sweeps recorded, with nothing
        # filed on GitHub -- the gate refused before any epic was created.
        assert result is False
        assert filed == []

        escalation = state.get_drive_escalation(self.REPO, self.ISSUE)
        assert escalation is not None
        readings = escalation["gate_readings"]
        assert "decomposition-followup verdict not filed" in readings
        assert "verify_split_proposal" in readings
        # The remediation an operator can act on, verbatim from the gate.
        assert "child 2" in readings
        assert "After: Child 1" in readings


class TestNeedsDecompositionDeclineReasonsReachTheEscalation:
    """`sweep` records every ``False`` the decomposition act tier returns
    as the same bare ``action="auto-dispatch-noop"``, so the tier's own
    decline reason only reaches an operator through the alert it files.
    Two of the dozen declines that are NOT a verdict problem — the tier
    disarmed for this repo, and the followup leg's dispatch refused — must
    say which one they are in the escalation.
    """

    REPO = "widgets"
    ISSUE = 4211

    @staticmethod
    def _config(*, auto_split: bool = True) -> Config:
        config = Config(
            repos=[Repo(name="widgets", github="acme/widgets")],
            machines=[
                Machine(
                    name="dell64", host="dell64.tail", repos=["widgets"],
                    repo_paths={"widgets": "/home/dell64/widgets"},
                ),
            ],
        )
        config.decomposition.auto_split.enabled = auto_split
        return config

    def _row(self) -> StuckRow:
        from coord.models import NEEDS_DECOMPOSITION_MARKER

        return StuckRow(
            queue="drive-queue",
            key=f"{self.REPO}#{self.ISSUE}",
            state="parked",
            cause=queue_diagnose.CAUSE_NEEDS_DECOMPOSITION,
            confidence="high",
            evidence=(f"last_reason: {NEEDS_DECOMPOSITION_MARKER} ...",),
        )

    def test_a_disarmed_tier_names_the_switch_in_the_escalation(
        self, monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            common, "resolve_and_load_config",
            lambda *a, **k: self._config(auto_split=False),
        )

        assert (
            AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())
            is False
        )

        escalation = state.get_drive_escalation(self.REPO, self.ISSUE)
        assert escalation is not None
        assert "decomposition.auto_split is disarmed" in escalation["gate_readings"]

    def test_a_refused_leg_dispatch_names_the_refusal_in_the_escalation(
        self, monkeypatch,
    ) -> None:
        from coord.decomposition_chat import SizeTriageError

        monkeypatch.setattr(
            common, "resolve_and_load_config", lambda *a, **k: self._config()
        )
        monkeypatch.setattr("coord.state.build_board", lambda: Board(active=[], completed=[]))
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"state": "OPEN", "title": "A giant issue", "body": "..."},
        )
        monkeypatch.setattr("coord.github_ops.get_issue_comments", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.decomposition_chat.dispatch_size_triage_review",
            lambda **k: (_ for _ in ()).throw(
                SizeTriageError("agent 'dell64' rejected the size-triage dispatch: 503")
            ),
        )

        assert (
            AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())
            is False
        )

        escalation = state.get_drive_escalation(self.REPO, self.ISSUE)
        assert escalation is not None
        readings = escalation["gate_readings"]
        assert "decomposition-followup leg not dispatched" in readings
        assert "rejected the size-triage dispatch: 503" in readings


class TestConsumeDecompositionLegClosedOriginalDequeuesStaleRow:
    """A ``needs-decomposition`` row whose terminal decomposition-followup
    leg's original issue reads ``CLOSED`` on GitHub, but whose own
    drive-queue row was never dequeued (an operator closing it by hand; an
    earlier split whose own ``drive_queue_remove`` lost the race) must not
    silently no-op forever: ``_consume_decomposition_leg`` best-effort
    dequeues the stale row itself so a later sweep stops re-presenting it.
    """

    REPO = "widgets"
    ISSUE = 4211

    @staticmethod
    def _config() -> Config:
        config = Config(
            repos=[Repo(name="widgets", github="acme/widgets")],
            machines=[
                Machine(
                    name="dell64", host="dell64.tail", repos=["widgets"],
                    repo_paths={"widgets": "/home/dell64/widgets"},
                ),
            ],
        )
        config.decomposition.auto_split.enabled = True
        return config

    def _row(self) -> StuckRow:
        from coord.models import NEEDS_DECOMPOSITION_MARKER

        return StuckRow(
            queue="drive-queue",
            key=f"{self.REPO}#{self.ISSUE}",
            state="parked",
            cause=queue_diagnose.CAUSE_NEEDS_DECOMPOSITION,
            confidence="high",
            evidence=(f"last_reason: {NEEDS_DECOMPOSITION_MARKER} ...",),
        )

    def _board(self) -> Board:
        from coord.decomposition_chat import board_doctor_decomposition_review_target_for

        return Board(
            active=[],
            completed=[
                Assignment(
                    machine_name="dell64", repo_name=self.REPO, issue_number=self.ISSUE,
                    issue_title="[size-triage] A giant issue", status="done",
                    review_target=board_doctor_decomposition_review_target_for(self.ISSUE),
                    assignment_id="47e87b6dae54", dispatched_at=1.0,
                ),
            ],
        )

    def test_a_stale_row_is_dequeued_and_the_leg_noops_quietly(
        self, monkeypatch,
    ) -> None:
        config = self._config()
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)
        monkeypatch.setattr("coord.state.build_board", lambda: self._board())
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"state": "CLOSED", "title": "A giant issue"},
        )
        state.enqueue_drive_queue(self.REPO, self.ISSUE)

        result = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())

        assert result is False
        assert state.list_drive_escalations() == []
        rows = {(e["repo_name"], e["issue_number"]) for e in state.list_drive_queue()}
        assert (self.REPO, self.ISSUE) not in rows

    def test_a_row_already_gone_still_noops_quietly(self, monkeypatch) -> None:
        # No drive-queue row to remove at all (the common steady state once
        # the first stale sweep already cleaned it up) — still a quiet
        # no-op, not a crash or a spurious alert.
        config = self._config()
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)
        monkeypatch.setattr("coord.state.build_board", lambda: self._board())
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"state": "CLOSED", "title": "A giant issue"},
        )

        result = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())

        assert result is False
        assert state.list_drive_escalations() == []


class TestReclassifyNoPrInFlight:
    """#4215 item 5 (quadraui-files#59: a false escalation): a `no-pr` row
    with work already in flight against its own issue is marked
    ``suppressed=True`` — present (so `sweep`'s own `clear_absent_rows`
    walk, and any live escalation already filed, are left alone) but
    withdrawn from THIS sweep's tier/dispatch decision, the same
    ``suppressed`` carve-out `collect_rows`'s baseline-red block already
    uses, rather than dropped from the row list outright (#3761's own
    rationale: dropping it would wipe its convergence counter and dismiss
    a live escalation for a cause that is not actually resolved).

    "In flight" is decided by `coord.board_doctor_permissions.
    _in_flight_work_detail` — the one answer `sweep_dispatch_fixit_leg`
    and the #3881 investigator already share — not a second,
    independently-derived predicate.
    """

    def _row(self, key: str = "acme/widgets#59") -> StuckRow:
        return _row(key, queue_diagnose.CAUSE_NO_PR)

    def test_a_running_assignment_suppresses_the_row(self) -> None:
        board = Board(
            active=[
                Assignment(
                    machine_name="dell64", repo_name="acme/widgets", issue_number=59,
                    issue_title="widget", status="running", assignment_id="dfc4dfdf6716",
                ),
            ],
            completed=[],
        )

        out = _reclassify_no_pr_in_flight([self._row()], board)

        assert [row.key for row in out] == ["acme/widgets#59"]
        assert out[0].suppressed is True

    def test_a_pending_assignment_also_suppresses_the_row(self) -> None:
        board = Board(
            active=[
                Assignment(
                    machine_name="dell64", repo_name="acme/widgets", issue_number=59,
                    issue_title="widget", status="pending",
                ),
            ],
            completed=[],
        )

        out = _reclassify_no_pr_in_flight([self._row()], board)

        assert out[0].suppressed is True

    def test_a_live_drive_session_with_no_board_assignment_also_suppresses(
        self, monkeypatch,
    ) -> None:
        # The shape the old, re-derived predicate (any non-terminal
        # assignment) missed entirely: a live `coord drive` tmux session
        # carries no board assignment at all, so only a check that also
        # consults `coord.drive.list_drive_sessions` (as
        # `_in_flight_work_detail` does) catches it.
        monkeypatch.setattr(
            "coord.drive.list_drive_sessions",
            lambda: [{"repo": "acme/widgets", "issue": 59, "session_name": "drive-59"}],
        )

        out = _reclassify_no_pr_in_flight([self._row()], Board(active=[], completed=[]))

        assert out[0].suppressed is True

    def test_a_running_review_leg_does_not_suppress(self) -> None:
        # #4215 review: a `review`/`plan`/`size-triage` leg is NOT
        # work-like — `_in_flight_work_detail` deliberately does not count
        # it, so this row stays un-suppressed instead of withdrawing for a
        # leg that was never dispatched to fix anything.
        board = Board(
            active=[
                Assignment(
                    machine_name="dell64", repo_name="acme/widgets", issue_number=59,
                    issue_title="widget", status="running", type="review",
                ),
            ],
            completed=[],
        )

        out = _reclassify_no_pr_in_flight([self._row()], board)

        assert [row.key for row in out] == ["acme/widgets#59"]
        assert out[0].suppressed is False

    def test_only_a_terminal_assignment_leaves_the_row_unsuppressed(self) -> None:
        board = Board(
            active=[],
            completed=[
                Assignment(
                    machine_name="dell64", repo_name="acme/widgets", issue_number=59,
                    issue_title="widget", status="done",
                ),
            ],
        )

        out = _reclassify_no_pr_in_flight([self._row()], board)

        assert [row.key for row in out] == ["acme/widgets#59"]
        assert out[0].suppressed is False

    def test_no_assignment_at_all_leaves_the_row_unsuppressed(self) -> None:
        out = _reclassify_no_pr_in_flight([self._row()], Board(active=[], completed=[]))

        assert [row.key for row in out] == ["acme/widgets#59"]
        assert out[0].suppressed is False

    def test_a_live_assignment_for_a_different_issue_does_not_suppress(self) -> None:
        board = Board(
            active=[
                Assignment(
                    machine_name="dell64", repo_name="acme/widgets", issue_number=60,
                    issue_title="other widget", status="running",
                ),
            ],
            completed=[],
        )

        out = _reclassify_no_pr_in_flight([self._row()], board)

        assert [row.key for row in out] == ["acme/widgets#59"]
        assert out[0].suppressed is False

    def test_a_non_no_pr_cause_is_never_touched(self) -> None:
        board = Board(
            active=[
                Assignment(
                    machine_name="dell64", repo_name="acme/widgets", issue_number=59,
                    issue_title="widget", status="running",
                ),
            ],
            completed=[],
        )
        row = _row("acme/widgets#59", queue_diagnose.CAUSE_CI_RED)

        out = _reclassify_no_pr_in_flight([row], board)

        assert out == [row]

    def test_merge_queue_rows_are_never_touched(self) -> None:
        board = Board(
            active=[
                Assignment(
                    machine_name="dell64", repo_name="acme/widgets", issue_number=59,
                    issue_title="widget", status="running",
                ),
            ],
            completed=[],
        )
        row = _row(
            "acme/widgets#59", queue_diagnose.CAUSE_NO_PR, queue="merge-queue",
        )

        out = _reclassify_no_pr_in_flight([row], board)

        assert out == [row]
