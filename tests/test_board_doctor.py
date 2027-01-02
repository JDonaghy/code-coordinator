"""Black-box coverage for the board-doctor sweep harness (#3758).

Drives :func:`coord.board_doctor.sweep` the same way the CLI's production
entry point (:func:`coord.board_doctor.run_sweep`) would — real
:mod:`coord.state` persistence, fake dispatcher callables standing in for
C3/C4 (not yet built) — and asserts on its externally-observable behavior:
every row gets classified, the matching dispatcher is called exactly once,
every decision is logged with cause + provenance, a row stuck on the same
cause past the convergence limit escalates exactly once and stops being
re-acted on, and ``dry_run=True`` mutates nothing.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from coord import queue_diagnose, state
from coord import board_doctor_followthrough as ft
from coord.board_doctor import (
    ACTION_ALREADY_DONE_VERIFIED_CLOSED,
    ACTION_BRANCH_MERGED_GUARD_FALSE_POSITIVE_REQUEUED,
    ACTION_MERGED_PARTIAL_REMAINDER_DONE,
    ACTION_MERGED_PARTIAL_REMAINDER_NOOP,
    ACTION_PREREQUISITE_CONFIRMED_REQUEUED,
    ACTION_PREREQUISITE_LOOP_GUARDED,
    ACTION_PREREQUISITE_UNVERIFIED,
    ALERT_SKIPPED,
    CAUSE_BASELINE_RED,
    CAUSE_BRANCH_MERGED_GUARD,
    CAUSE_BLOCKED_GATES_CLEAR,
    CAUSE_CEILING_BLOCKED_MERGEABLE,
    CAUSE_CHECKS_STALE_RACE,
    CAUSE_MERGE_ATTEMPTS_EXHAUSTED,
    CAUSE_MERGE_GATE_DISAGREEMENT,
    CAUSE_MERGE_NEVER_ATTEMPTED,
    CAUSE_MERGE_PENDING_STUCK,
    CAUSE_MERGED_PARTIAL,
    CAUSE_NEXT_ACTION_UNPERFORMED,
    CAUSE_OPEN_PR_STALL_CI_RERUN,
    CAUSE_OPEN_PR_STALL_CI_RERUN_EXHAUSTED,
    CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT,
    CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_CROSS_REPO,
    CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_UNADOPTABLE,
    CAUSE_OPEN_PR_STALL_NO_REASON,
    CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED,
    CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR,
    CAUSE_OPEN_PR_STALL_REVIEW_REDISPATCH_EXHAUSTED,
    CAUSE_OPEN_PR_STALL_WITH_REASON,
    CAUSE_PR_CLOSED_WITHOUT_MERGING,
    CAUSE_SIZE_TRIAGE_PROCEEDED,
    CAUSE_SMOKE_NO_VERDICT,
    CAUSE_STRANDED_PREREQ,
    CAUSE_STRANDED_PREREQ_BLOCKED,
    CAUSE_TEST_FAILED,
    CAUSE_TEST_FAILED_AT_CEILING,
    IDLE_FLEET_ROOT_QUEUE,
    MECHANICAL_MERGE_PENDING_STALE_AFTER_SECONDS,
    MECHANICAL_SWEEP_COUNTER_NAMESPACE,
    MERGE_PENDING_STALE_AFTER_SECONDS,
    NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS,
    RELATEDNESS_CLUSTER_ALERT_CONFIDENCE,
    STRANDED_PREREQ_OPT_OUT_LABEL,
    TEST_FAILURE_EDGE_COUNTER_NAMESPACE,
    TIER_ALERT,
    TIER_AUTO,
    ACTION_DUPLICATE_VERIFIED_CLOSED,
    AlreadyDoneVerification,
    StuckRow,
    _already_done_premise_candidates,
    _ceiling_blocked_ci_pending_candidates,
    _ceiling_blocked_integration_red_candidates,
    _dispatch_base_sync_fix,
    _done_rows_live_as_merged_partial,
    _episode_stuck_row,
    _issue_carries_epic_label,
    _reclassify_blocked_never_nothing_blocking,
    _reclassify_branch_merged_guard,
    _reclassify_ceiling_blocked,
    _reclassify_checks_stale_race,
    _reclassify_merge_attempts_exhausted,
    _reclassify_merge_gate_disagreement,
    _reclassify_merge_never_attempted,
    _reclassify_pr_closed_rows,
    _refresh_ceiling_blocked_settled_rows,
    _resolve_test_failure_evidence,
    acceptance_test_targets,
    already_done_premise_evidence,
    baseline_red_rows,
    branch_merged_guard_rows,
    build_refile_candidate,
    cited_prerequisite_evidence,
    config_drift_candidates,
    config_drift_rows,
    default_tier_of,
    dispatch_plan_leg,
    drive_queue_rows,
    drop_stale_predicted_after_edges,
    duplicate_citation_evidence,
    escalate_pr_closed_rows,
    extract_cited_prerequisite,
    idle_fleet_root_rows,
    merge_queue_rows,
    merged_partial_dependent_holds,
    merged_partial_rows,
    _merged_partial_remainder_refs,
    _premise_refusal_prerequisite_candidates,
    next_action_unperformed_rows,
    no_progress_rows,
    open_pr_stall_rows,
    predicted_after_target_drop_reason,
    relatedness_candidate_issues_for_repo,
    rescope_clear_evidence,
    run_already_done_verify_sweep,
    run_base_sync_fix_ceiling_sweep,
    run_conflict_fix_ceiling_pending_sweep,
    run_duplicate_verify_sweep,
    run_followthrough_sweep,
    run_merged_partial_remainder_done_sweep,
    run_open_pr_stall_sweep,
    run_pending_refile_close_sweep,
    run_prerequisite_recheck_sweep,
    run_refile_sweep,
    run_relatedness_cluster_sweep,
    run_rescope_clear_sweep,
    run_stuck_finalizing_heal_sweep,
    run_sweep,
    ACTION_RESCOPE_REQUEUED,
    CitedPrerequisite,
    RescopeClearEvidence,
    size_triage_proceeded_for_entry,
    smoke_no_verdict_rows,
    stranded_prereq_dep,
    stranded_prereq_guard,
    stranded_prereq_rows,
    sweep,
    sweep_merged_partial_dependent_holds,
    sweep_predicted_after_edges,
    verify_cited_prerequisite,
    _reclassify_size_triage_proceeded,
    verify_duplicate_citation,
)
from coord.config import (
    BoardDoctorConfig,
    Config,
    ConfigError,
    PreflightGuardConfig,
    PreflightGuardRepoConfig,
    _parse_board_doctor,
)
from coord.drive_queue import (
    BoardView,
    CONFLICT_FIX_PUSH_CI_GREEN,
    CONFLICT_FIX_PUSH_CI_PENDING,
    CONFLICT_FIX_PUSH_CI_RED,
    IssueFacts,
    QueueEntry,
    STATE_BLOCKED,
    STATE_DONE,
    STATE_FAILED,
    STATE_MERGED_PARTIAL,
    STATE_PARKED,
    STATE_RUNNING,
    STATE_WAITING,
    conflict_fix_push_ci_verdict,
    remaining_fix_rounds,
    requeue_after_conflict_fix,
)
from coord.models import Assignment, Board, BoardDoctorRepoConfig, Machine, Repo
from coord.queue_diagnose import CheckReading, LiveState
from coord.smoke import (
    ABANDONED_BACKGROUND_SMOKE_MARKER,
    ENVIRONMENTAL_SMOKE_MARKER,
    MUTE_SMOKE_LEG_BUDGET,
    TEST_STATE_BLOCKED,
    mute_smoke_tally,
)
from tests.conftest import block_log_records


def _row(key: str, cause: str, queue: str = "drive-queue", *, fresh: bool = False) -> StuckRow:
    return StuckRow(
        queue=queue,
        key=key,
        state="stuck",
        cause=cause,
        confidence="high",
        evidence=(f"cause={cause}",),
        fresh=fresh,
    )


class _Recorder:
    """Fake dispatcher that counts calls and records what it saw.

    Returns ``True`` so it also works as an *alert_dispatcher* under
    `sweep`'s confirmed-delivery contract — a fake standing in for a real
    dispatcher must report success the same way a real one would.
    """

    def __init__(self) -> None:
        self.calls: list[StuckRow] = []

    def __call__(self, row: StuckRow) -> bool:
        self.calls.append(row)
        return True

    @property
    def count(self) -> int:
        return len(self.calls)


def _always(tier: str):
    return lambda cause: tier  # noqa: ARG005


@pytest.fixture(autouse=True)
def _isolated_block_log(tmp_path, monkeypatch):
    """#3889: `sweep`'s outcome-backfill now also reads `coord.block_log`
    (:func:`coord.board_doctor._board_doctor_other_resolutions`) for
    attribution evidence whenever a decision is still pending a verdict.
    Isolate it for every test in this module so none of them can read —
    or be made flaky by — whatever happens to be in the real operator log
    at ``~/.coord/queue-block-log.jsonl``.
    """
    monkeypatch.setenv("COORD_BLOCK_LOG", str(tmp_path / "block-log.jsonl"))


def _seed_ceiling_blocked_entry(repo: str, issue: int) -> None:
    """A drive-queue row that already gave up on #2972's fix-round ceiling."""
    state.enqueue_drive_queue(repo, issue, after=[])
    state.update_drive_queue_entry(
        repo,
        issue,
        state="blocked",
        last_reason="giving up after 2 fix rounds (#2972)",
    )


class _FakeProbe:
    """A :class:`coord.queue_diagnose.LiveProbe` double keyed by ``repo#issue``."""

    def __init__(self, live_by_key: dict[str, LiveState | Exception]) -> None:
        self._live_by_key = live_by_key
        #: every key this probe was actually called with, in order — lets a
        #: test assert the probe was never reached (``calls == []``) rather
        #: than relying on an unconfigured key's ``AssertionError`` as a
        #: proxy, since production's ``except Exception`` would also catch
        #: that error and mask the short-circuit silently passing.
        self.calls: list[str] = []

    def probe(self, entry: QueueEntry) -> LiveState:
        key = f"{entry.repo}#{entry.issue}"
        self.calls.append(key)
        result = self._live_by_key.get(key)
        if isinstance(result, Exception):
            raise result
        if result is None:
            raise AssertionError(f"no fake live state configured for {key}")
        return result


class TestRefreshCeilingBlockedSettledRows:
    """#3777: one more live probe for a settled, ceiling-blocked episode."""

    def test_ceiling_blocked_episode_is_refreshed_to_pr_merged(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 101)
        entry = QueueEntry(repo="acme/widgets", issue=101)
        episode = {
            "key": "acme/widgets#101",
            "state": "stuck",
            "diagnosed_cause": queue_diagnose.CAUSE_MERGE_CONFLICT,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
            "diagnosis_evidence": ("pr: mergeable=False",),
        }
        probe = _FakeProbe({"acme/widgets#101": LiveState(pr_state="MERGED")})

        refreshed, remaining = _refresh_ceiling_blocked_settled_rows(
            [episode],
            entries_by_key={entry.key: entry},
            probe=probe,
            trigger="board-doctor-sweep",
        )

        assert remaining == []
        [row] = refreshed
        assert row.key == "acme/widgets#101"
        assert row.cause == queue_diagnose.CAUSE_PR_MERGED
        assert row.confidence == queue_diagnose.CONFIDENCE_HIGH
        assert row.fresh is True

    def test_episode_not_ceiling_blocked_is_left_in_remaining(self) -> None:
        # A drive-queue row IS seeded here, but it's still "running" — not
        # ceiling-blocked — so the ceiling predicate reads False and this
        # refresh path must never even reach the probe for it. (A prior
        # version of this test seeded no row at all, which only proved the
        # "no matching entry" branch, already covered separately below.)
        state.enqueue_drive_queue("acme/widgets", 102, after=[])
        entry = QueueEntry(repo="acme/widgets", issue=102)
        episode = {
            "key": "acme/widgets#102",
            "state": "stuck",
            "diagnosed_cause": queue_diagnose.CAUSE_MERGE_CONFLICT,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
        }
        probe = _FakeProbe({})

        refreshed, remaining = _refresh_ceiling_blocked_settled_rows(
            [episode],
            entries_by_key={entry.key: entry},
            probe=probe,
            trigger="board-doctor-sweep",
        )

        assert refreshed == []
        assert remaining == [episode]
        assert probe.calls == []

    def test_episode_with_no_matching_drive_queue_entry_is_left_in_remaining(self) -> None:
        episode = {
            "key": "acme/widgets#103",
            "state": "stuck",
            "diagnosed_cause": queue_diagnose.CAUSE_MERGE_CONFLICT,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
        }
        probe = _FakeProbe({})

        refreshed, remaining = _refresh_ceiling_blocked_settled_rows(
            [episode],
            entries_by_key={},
            probe=probe,
            trigger="board-doctor-sweep",
        )

        assert refreshed == []
        assert remaining == [episode]
        assert probe.calls == []

    def test_a_probe_failure_falls_back_to_remaining_instead_of_crashing(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 104)
        entry = QueueEntry(repo="acme/widgets", issue=104)
        episode = {
            "key": "acme/widgets#104",
            "state": "stuck",
            "diagnosed_cause": queue_diagnose.CAUSE_MERGE_CONFLICT,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
        }
        probe = _FakeProbe({"acme/widgets#104": RuntimeError("gh timed out")})

        refreshed, remaining = _refresh_ceiling_blocked_settled_rows(
            [episode],
            entries_by_key={entry.key: entry},
            probe=probe,
            trigger="board-doctor-sweep",
        )

        assert refreshed == []
        assert remaining == [episode]

    def test_ceiling_blocked_episode_still_blocked_keeps_its_cause(self) -> None:
        # The live probe confirms the row is still mid-conflict — the
        # refreshed diagnosis just re-derives the same cause from fresh
        # evidence rather than leaving a stale answer in place.
        _seed_ceiling_blocked_entry("acme/widgets", 105)
        entry = QueueEntry(repo="acme/widgets", issue=105)
        episode = {
            "key": "acme/widgets#105",
            "state": "stuck",
            "diagnosed_cause": queue_diagnose.CAUSE_MERGE_CONFLICT,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
        }
        probe = _FakeProbe({"acme/widgets#105": LiveState(mergeable=False)})

        refreshed, remaining = _refresh_ceiling_blocked_settled_rows(
            [episode],
            entries_by_key={entry.key: entry},
            probe=probe,
            trigger="board-doctor-sweep",
        )

        assert remaining == []
        [row] = refreshed
        assert row.cause == queue_diagnose.CAUSE_MERGE_CONFLICT
        assert row.fresh is True

    def test_inconclusive_refresh_keeps_the_prior_stored_cause_in_remaining(self) -> None:
        # A refresh probe that comes back empty must not downgrade a
        # previously settled, actionable stored cause (CAUSE_PR_MERGED
        # here) to CAUSE_UNKNOWN — the episode stays in `remaining` so
        # `_episode_stuck_row` reconstructs it from `block_log` exactly as
        # it would have without this refresh ever running.
        _seed_ceiling_blocked_entry("acme/widgets", 106)
        entry = QueueEntry(repo="acme/widgets", issue=106)
        episode = {
            "key": "acme/widgets#106",
            "state": "stuck",
            "diagnosed_cause": queue_diagnose.CAUSE_PR_MERGED,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
        }
        probe = _FakeProbe({"acme/widgets#106": LiveState()})

        refreshed, remaining = _refresh_ceiling_blocked_settled_rows(
            [episode],
            entries_by_key={entry.key: entry},
            probe=probe,
            trigger="board-doctor-sweep",
        )

        assert refreshed == []
        assert remaining == [episode]


class TestReclassifyCeilingBlocked:
    """#3760 Action 1: relabel a ceiling-blocked-but-live-clear row."""

    def test_nothing_blocking_row_is_reclassified(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 101)
        row = _row("acme/widgets#101", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_ceiling_blocked([row])

        assert out.cause == CAUSE_CEILING_BLOCKED_MERGEABLE
        assert out.evidence[:-1] == row.evidence
        assert "#2972" in out.evidence[-1]

    def test_stale_nothing_blocking_row_is_left_alone(self) -> None:
        # #3806: a row rebuilt from `block_log`'s *stored* diagnosis
        # (fresh=False, e.g. `_episode_stuck_row`'s reconstruction of a
        # settled episode) must never grant a fresh #2972 fix-round budget
        # — that stored "nothing blocking" verdict can be arbitrarily old,
        # taken before the PR went red or conflicted, and nothing
        # re-confirms it just because this sweep is replaying it.
        _seed_ceiling_blocked_entry("acme/widgets", 108)
        row = _row("acme/widgets#108", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=False)

        [out] = _reclassify_ceiling_blocked([row])

        assert out == row

    def test_ci_green_row_is_left_alone(self) -> None:
        # queue_diagnose._rule_ci_green fires on green checks alone and is
        # the LAST rule in _RULES order — reached precisely when the
        # stronger _rule_nothing_blocking (gate_ready + all green +
        # mergeable) did NOT fire. It is not proof the row is actually
        # clear, so it must not be promoted to auto-tier here.
        _seed_ceiling_blocked_entry("acme/widgets", 102)
        row = _row("acme/widgets#102", queue_diagnose.CAUSE_CI_GREEN, fresh=True)

        [out] = _reclassify_ceiling_blocked([row])

        assert out == row

    def test_ceiling_blocked_row_with_low_confidence_is_left_alone(self) -> None:
        # A CONFIDENCE_LOW verdict must never be promoted to auto-tier,
        # even when the cause itself is in _LIVE_CLEAR_CAUSES.
        _seed_ceiling_blocked_entry("acme/widgets", 107)
        row = StuckRow(
            queue="drive-queue",
            key="acme/widgets#107",
            state="stuck",
            cause=queue_diagnose.CAUSE_NOTHING_BLOCKING,
            confidence=queue_diagnose.CONFIDENCE_LOW,
            evidence=(f"cause={queue_diagnose.CAUSE_NOTHING_BLOCKING}",),
            fresh=True,
        )

        [out] = _reclassify_ceiling_blocked([row])

        assert out == row

    def test_live_clear_row_that_is_not_ceiling_blocked_is_left_alone(self) -> None:
        # No drive-queue row at all for this issue — "nothing to block on".
        row = _row("acme/widgets#103", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_ceiling_blocked([row])

        assert out == row

    def test_a_row_blocked_for_a_different_reason_is_left_alone(self) -> None:
        state.enqueue_drive_queue("acme/widgets", 104, after=[])
        state.update_drive_queue_entry(
            "acme/widgets",
            104,
            state="blocked",
            last_reason="merge conflict, no path forward",
        )
        row = _row("acme/widgets#104", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_ceiling_blocked([row])

        assert out == row

    def test_an_unrelated_cause_on_a_ceiling_blocked_row_is_left_alone(self) -> None:
        # The row IS ceiling-blocked, but this row's cause is not one of
        # the two "live reads completely clear" causes — must not relabel
        # every cause a ceiling-blocked row happens to carry.
        _seed_ceiling_blocked_entry("acme/widgets", 105)
        row = _row("acme/widgets#105", "merge_conflict", fresh=True)

        [out] = _reclassify_ceiling_blocked([row])

        assert out == row

    def test_merge_queue_rows_are_never_reclassified(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 106)
        row = _row(
            "acme/widgets#106",
            queue_diagnose.CAUSE_NOTHING_BLOCKING,
            queue="merge-queue",
            fresh=True,
        )

        [out] = _reclassify_ceiling_blocked([row])

        assert out == row

    def test_unparseable_key_is_left_alone(self) -> None:
        row = _row("no-hash-separator", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_ceiling_blocked([row])

        assert out == row

    def test_negative_issue_number_is_left_alone(self) -> None:
        # #3807: "repo#-5" must be rejected here exactly as it is by every
        # other row-key reader in this module and in board_doctor_policy —
        # all now share coord.drive_queue.parse_key, which requires a bare
        # digit tail and so never parses a leading "-".
        _seed_ceiling_blocked_entry("acme/widgets", 5)
        row = _row("acme/widgets#-5", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_ceiling_blocked([row])

        assert out == row


_STALE_RACE_GIVEUP_REASON = (
    "merge attempted 3 times without landing.\n"
    "   Last board state: status='CONFLICT' reason='none'\n"
    "   Last `coord merge --only` diagnostic:\n"
    "     CI stale: checks predate the current base — rebase onto main"
)


def _seed_stale_race_blocked_entry(repo: str, issue: int) -> None:
    """A drive-queue row whose owning drive died burning its whole
    merge-attempt budget against a `checks_stale`-rooted refusal (#3859,
    quadraui#1961's shape)."""
    state.enqueue_drive_queue(repo, issue, after=[])
    state.update_drive_queue_entry(
        repo, issue, state="blocked", last_reason=_STALE_RACE_GIVEUP_REASON,
    )


def _stale_race_config(repo: str, *, opted_in: bool = True) -> Config:
    """A `Config` whose fleet + per-repo `stale_race` opt-in are both set to
    *opted_in* — the same two-gate shape `_stale_race_tier_enabled` reads."""
    return Config(
        repos=[
            Repo(
                name=repo, github=repo,
                board_doctor=BoardDoctorRepoConfig(stale_race=opted_in),
            )
        ],
        machines=[],
        board_doctor=BoardDoctorConfig(stale_race=opted_in),
    )


class TestReclassifyChecksStaleRace:
    """#3859: relabel a checks-stale-race-but-live-clear row."""

    def test_nothing_blocking_row_is_reclassified(self) -> None:
        _seed_stale_race_blocked_entry("acme/widgets", 201)
        row = _row("acme/widgets#201", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_checks_stale_race(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out.cause == CAUSE_CHECKS_STALE_RACE
        assert out.evidence[:-1] == row.evidence
        assert "#3859" in out.evidence[-1]

    def test_repo_that_has_not_opted_in_is_left_alone(self) -> None:
        # Gating (#3859 review): the classification half of this feature
        # must not be live for a repo that never opted into the
        # `stale_race` tier, even though the row would otherwise qualify.
        _seed_stale_race_blocked_entry("acme/widgets", 299)
        row = _row("acme/widgets#299", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_checks_stale_race(
            [row], config=_stale_race_config("acme/widgets", opted_in=False)
        )

        assert out == row

    def test_stale_row_is_left_alone(self) -> None:
        _seed_stale_race_blocked_entry("acme/widgets", 202)
        row = _row("acme/widgets#202", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=False)

        [out] = _reclassify_checks_stale_race(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row

    def test_low_confidence_row_is_left_alone(self) -> None:
        _seed_stale_race_blocked_entry("acme/widgets", 203)
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#203", state="stuck",
            cause=queue_diagnose.CAUSE_NOTHING_BLOCKING,
            confidence=queue_diagnose.CONFIDENCE_LOW,
            evidence=(f"cause={queue_diagnose.CAUSE_NOTHING_BLOCKING}",),
            fresh=True,
        )

        [out] = _reclassify_checks_stale_race(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row

    def test_a_row_blocked_for_a_different_reason_is_left_alone(self) -> None:
        # Exhausted merge attempts, but the last diagnostic names a real
        # conflict, not CI staleness — must not relabel a genuine block.
        state.enqueue_drive_queue("acme/widgets", 204, after=[])
        state.update_drive_queue_entry(
            "acme/widgets", 204, state="blocked",
            last_reason=(
                "merge attempted 3 times without landing.\n"
                "   Last `coord merge --only` diagnostic:\n"
                "     merge conflict in foo.py"
            ),
        )
        row = _row("acme/widgets#204", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_checks_stale_race(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row

    def test_ceiling_blocked_row_is_reclassified_as_ceiling_not_stale_race(self) -> None:
        # The two reclassifiers key on disjoint marker text — a row that IS
        # #2972-ceiling-blocked (no "checks_stale" marker) must not also
        # match the stale-race predicate.
        _seed_ceiling_blocked_entry("acme/widgets", 205)
        row = _row("acme/widgets#205", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_checks_stale_race(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row

    def test_merge_queue_rows_are_never_reclassified(self) -> None:
        _seed_stale_race_blocked_entry("acme/widgets", 206)
        row = _row(
            "acme/widgets#206", queue_diagnose.CAUSE_NOTHING_BLOCKING,
            queue="merge-queue", fresh=True,
        )

        [out] = _reclassify_checks_stale_race(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row

    def test_unparseable_key_is_left_alone(self) -> None:
        row = _row("no-hash-separator", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_checks_stale_race(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row


_MERGE_ATTEMPTS_EXHAUSTED_REASON = (
    "drive exited for acme/widgets#401 (exit_code=1): merge attempted 3 "
    "times without landing.\n"
    "   Last board state: status='PENDING' reason='none'\n"
    "   Last `coord merge --only` diagnostic:\n"
    "     checks_pending — CI running: build, test, gtk\n"
    " (3/3 attempts) — giving up"
)


def _seed_merge_attempts_exhausted_blocked_entry(repo: str, issue: int) -> None:
    """A drive-queue row whose owning drive died burning its whole
    merge-attempt budget against CI that was still genuinely running right
    after a conflict-fix rebase restarted it (#4483, quadraui#3885's shape)."""
    state.enqueue_drive_queue(repo, issue, after=[])
    state.update_drive_queue_entry(
        repo, issue, state="blocked",
        last_reason=_MERGE_ATTEMPTS_EXHAUSTED_REASON,
    )


class TestReclassifyMergeAttemptsExhausted:
    """#4483: relabel a plain exhausted-merge-attempts-but-live-clear row."""

    def test_nothing_blocking_row_is_reclassified(self) -> None:
        _seed_merge_attempts_exhausted_blocked_entry("acme/widgets", 401)
        row = _row("acme/widgets#401", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_merge_attempts_exhausted(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out.cause == CAUSE_MERGE_ATTEMPTS_EXHAUSTED
        assert out.evidence[:-1] == row.evidence
        assert "#4483" in out.evidence[-1]

    def test_repo_that_has_not_opted_in_is_left_alone(self) -> None:
        _seed_merge_attempts_exhausted_blocked_entry("acme/widgets", 402)
        row = _row("acme/widgets#402", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_merge_attempts_exhausted(
            [row], config=_stale_race_config("acme/widgets", opted_in=False)
        )

        assert out == row

    def test_stale_row_is_left_alone(self) -> None:
        _seed_merge_attempts_exhausted_blocked_entry("acme/widgets", 403)
        row = _row("acme/widgets#403", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=False)

        [out] = _reclassify_merge_attempts_exhausted(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row

    def test_low_confidence_row_is_left_alone(self) -> None:
        _seed_merge_attempts_exhausted_blocked_entry("acme/widgets", 404)
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#404", state="stuck",
            cause=queue_diagnose.CAUSE_NOTHING_BLOCKING,
            confidence=queue_diagnose.CONFIDENCE_LOW,
            evidence=(f"cause={queue_diagnose.CAUSE_NOTHING_BLOCKING}",),
            fresh=True,
        )

        [out] = _reclassify_merge_attempts_exhausted(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row

    def test_ceiling_blocked_row_is_left_to_the_ceiling_reclassifier(self) -> None:
        # Disjoint marker text — a row that IS #2972-ceiling-blocked must
        # not also match this narrower predicate.
        _seed_ceiling_blocked_entry("acme/widgets", 405)
        row = _row("acme/widgets#405", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_merge_attempts_exhausted(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row

    def test_checks_stale_race_row_is_left_to_that_reclassifier(self) -> None:
        # Disjoint marker text — a row that IS the narrower quadraui#1961
        # checks-stale-race shape must not also match this predicate.
        _seed_stale_race_blocked_entry("acme/widgets", 406)
        row = _row("acme/widgets#406", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_merge_attempts_exhausted(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row

    def test_merge_queue_rows_are_never_reclassified(self) -> None:
        _seed_merge_attempts_exhausted_blocked_entry("acme/widgets", 407)
        row = _row(
            "acme/widgets#407", queue_diagnose.CAUSE_NOTHING_BLOCKING,
            queue="merge-queue", fresh=True,
        )

        [out] = _reclassify_merge_attempts_exhausted(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row

    def test_unparseable_key_is_left_alone(self) -> None:
        row = _row("no-hash-separator", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_merge_attempts_exhausted(
            [row], config=_stale_race_config("acme/widgets")
        )

        assert out == row


class TestReclassifyMergeGateDisagreement:
    """#4269: relabel a `blocked` row the drive itself already diagnosed as
    the #1526 review/merge-gate divergence."""

    _REASON = (
        "drive exited for acme/widgets#301 (exit_code=4): merge escalated: "
        "review_required — coord merge's own gate reports 'review required "
        "but not approved', but this driver's OWN view already shows "
        "review_verdict='approve' — the two cannot converge by retrying "
        "the identical `coord merge` command (#1526); a human must "
        "reconcile them"
    )

    def test_nothing_blocking_row_is_reclassified(self) -> None:
        entry = QueueEntry(
            repo="acme/widgets", issue=301, state=STATE_BLOCKED,
            last_reason=self._REASON,
        )
        row = _row("acme/widgets#301", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_merge_gate_disagreement([row], {entry.key: entry})

        assert out.cause == CAUSE_MERGE_GATE_DISAGREEMENT
        assert out.evidence[:-1] == row.evidence
        assert "#4269" in out.evidence[-1]

    def test_stale_row_is_left_alone(self) -> None:
        entry = QueueEntry(
            repo="acme/widgets", issue=302, state=STATE_BLOCKED,
            last_reason=self._REASON,
        )
        row = _row("acme/widgets#302", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=False)

        [out] = _reclassify_merge_gate_disagreement([row], {entry.key: entry})

        assert out == row

    def test_low_confidence_row_is_left_alone(self) -> None:
        entry = QueueEntry(
            repo="acme/widgets", issue=303, state=STATE_BLOCKED,
            last_reason=self._REASON,
        )
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#303", state="blocked",
            cause=queue_diagnose.CAUSE_NOTHING_BLOCKING,
            confidence=queue_diagnose.CONFIDENCE_LOW,
            evidence=(f"cause={queue_diagnose.CAUSE_NOTHING_BLOCKING}",),
            fresh=True,
        )

        [out] = _reclassify_merge_gate_disagreement([row], {entry.key: entry})

        assert out == row

    def test_row_whose_live_entry_is_not_actually_blocked_is_left_alone(self) -> None:
        # The last_reason text is matched regardless, so a row whose entry
        # has since moved off `blocked` (e.g. a stale reconstruction) must
        # not be reclassified off stale prose alone.
        entry = QueueEntry(
            repo="acme/widgets", issue=304, state=STATE_WAITING,
            last_reason=self._REASON,
        )
        row = _row("acme/widgets#304", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_merge_gate_disagreement([row], {entry.key: entry})

        assert out == row

    def test_row_with_an_unrelated_reason_is_left_alone(self) -> None:
        entry = QueueEntry(
            repo="acme/widgets", issue=305, state=STATE_BLOCKED,
            last_reason="merge conflict in foo.py",
        )
        row = _row("acme/widgets#305", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_merge_gate_disagreement([row], {entry.key: entry})

        assert out == row

    def test_merge_queue_rows_are_never_reclassified(self) -> None:
        entry = QueueEntry(
            repo="acme/widgets", issue=306, state=STATE_BLOCKED,
            last_reason=self._REASON,
        )
        row = _row(
            "acme/widgets#306", queue_diagnose.CAUSE_NOTHING_BLOCKING,
            queue="merge-queue", fresh=True,
        )

        [out] = _reclassify_merge_gate_disagreement([row], {entry.key: entry})

        assert out == row

    def test_no_matching_entry_is_left_alone(self) -> None:
        row = _row("acme/widgets#307", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_merge_gate_disagreement([row], {})

        assert out == row


class TestReclassifyBlockedNeverNothingBlocking:
    """#4269: a `blocked` drive-queue row must never be left classified
    `queue_diagnose.CAUSE_NOTHING_BLOCKING` — the catch-all that runs after
    every narrower reclassifier above has had its turn."""

    def test_blocked_nothing_blocking_row_is_renamed(self) -> None:
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#401", state=STATE_BLOCKED,
            cause=queue_diagnose.CAUSE_NOTHING_BLOCKING, confidence="medium",
            evidence=("gates: ready",),
        )

        [out] = _reclassify_blocked_never_nothing_blocking([row])

        assert out.cause == CAUSE_BLOCKED_GATES_CLEAR
        assert out.cause != queue_diagnose.CAUSE_NOTHING_BLOCKING
        assert out.evidence[:-1] == row.evidence
        assert "#4269" in out.evidence[-1]

    def test_non_blocked_row_is_left_alone(self) -> None:
        # `_row`'s default `state` is "stuck", not "blocked".
        row = _row("acme/widgets#402", queue_diagnose.CAUSE_NOTHING_BLOCKING)

        [out] = _reclassify_blocked_never_nothing_blocking([row])

        assert out == row

    def test_blocked_row_with_a_different_cause_is_left_alone(self) -> None:
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#403", state=STATE_BLOCKED,
            cause=queue_diagnose.CAUSE_MERGE_CONFLICT, confidence="high",
        )

        [out] = _reclassify_blocked_never_nothing_blocking([row])

        assert out == row

    def test_merge_queue_blocked_row_is_left_alone(self) -> None:
        # This catch-all only ever applies to a DRIVE-queue row — a
        # merge-queue row never carries `queue_diagnose` causes at all.
        row = StuckRow(
            queue="merge-queue", key="acme/widgets#404", state=STATE_BLOCKED,
            cause=queue_diagnose.CAUSE_NOTHING_BLOCKING, confidence="medium",
        )

        [out] = _reclassify_blocked_never_nothing_blocking([row])

        assert out == row

    def test_a_row_already_promoted_to_the_sharper_cause_is_left_alone(self) -> None:
        # By the time this catch-all runs, `_reclassify_merge_gate_
        # disagreement` has already had its turn — a row it promoted keeps
        # its sharper cause rather than being touched again here.
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#405", state=STATE_BLOCKED,
            cause=CAUSE_MERGE_GATE_DISAGREEMENT, confidence="medium",
        )

        [out] = _reclassify_blocked_never_nothing_blocking([row])

        assert out == row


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


class TestReclassifyMergeNeverAttempted:
    """#3929 (#3918 gap 1, second half), quadraui#2160: a merge-queue entry
    that has NEVER been attempted at all (``last_attempt is None``) is
    invisible to both :func:`coord.board_doctor.merge_queue_rows` and
    :data:`coord.board_doctor._MERGE_QUEUE_STUCK_CAUSE` — a no-progress
    drive-queue row stuck only because `coord merge` never got to it must
    be promoted to :data:`CAUSE_MERGE_NEVER_ATTEMPTED` instead of idling or
    escalating toward the deadline, but ONLY once a live re-check confirms
    every gate ahead of the merge attempt itself actually reads clear.
    """

    @staticmethod
    def _merge_entry(**overrides):
        from coord import merge_queue as mq

        base = dict(
            assignment_id="w2160", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2160-fix", target_branch="main", issue_number=2160,
            issue_title="Fix the thing", state=mq.PENDING, last_attempt=None,
            # No open PR and an explicit, gate-free required_gates list:
            # keeps `entry_gate_status` hermetic (no `gh` call at all), same
            # trick `tests/test_board_doctor_policy.py::
            # TestConfirmMergePendingStuck` uses — these tests exercise the
            # LIVE-CONFIRM CONTROL FLOW, not a live network read.
            pr_number=None, required_gates=["merge"], error="",
        )
        base.update(overrides)
        return mq.QueuedMerge(**base)

    def test_an_unknown_no_progress_row_with_a_never_attempted_merge_row_is_promoted(
        self,
    ) -> None:
        entry = self._merge_entry()
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_UNKNOWN, fresh=True)

        [out] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(),
        )

        assert out.cause == CAUSE_MERGE_NEVER_ATTEMPTED
        assert out.evidence[:-1] == row.evidence
        assert "last_attempt=None" in out.evidence[-1]

    def test_a_no_pr_row_with_a_never_attempted_merge_row_is_also_promoted(self) -> None:
        # `CAUSE_NO_PR` is the OTHER incoming cause this reclassifier may
        # promote away from (`_AFTER_PREREQS_LANDED_SAFE_CAUSES`) — a merge
        # never attempted at all usually means `coord merge` never even
        # created the PR yet.
        entry = self._merge_entry()
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_NO_PR, fresh=True)

        [out] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(),
        )

        assert out.cause == CAUSE_MERGE_NEVER_ATTEMPTED

    def test_an_attempted_and_refused_merge_row_keeps_todays_behaviour(self) -> None:
        """Acceptance item 3: a row whose merge WAS attempted (and is
        refused/pending its ordinary turn) must be left exactly as the
        caller already classified it — `last_attempt` set at all disables
        this reclassifier entirely, regardless of what the live gate would
        say."""
        entry = self._merge_entry(last_attempt=1000.0, error="review not approved")
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_UNKNOWN, fresh=True)

        [out] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(),
        )

        assert out == row

    def test_a_row_whose_gates_are_not_actually_clear_is_left_alone(self) -> None:
        # The merge gate itself still refuses (review required) — a
        # never-attempted merge row is not, on its own, proof the row is
        # ready for a merge attempt.
        entry = self._merge_entry(required_gates=["review", "merge"])
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_UNKNOWN, fresh=True)

        [out] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(),
        )

        assert out == row

    def test_drops_the_row_when_no_matching_merge_entry_is_found(self) -> None:
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_UNKNOWN, fresh=True)

        [out] = _reclassify_merge_never_attempted(
            [row], [], board=Board(), config=_widgets_config(),
        )

        assert out == row

    def test_a_row_whose_live_confirm_raises_is_left_alone(self, monkeypatch) -> None:
        def _boom(*a, **k):
            raise RuntimeError("gh hiccup")

        monkeypatch.setattr("coord.merge_queue.entry_gate_status", _boom)

        entry = self._merge_entry()
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_UNKNOWN, fresh=True)

        [out] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(),
        )

        assert out == row

    def test_leaves_other_causes_and_queues_untouched(self) -> None:
        other = _row("acme/widgets#1", queue_diagnose.CAUSE_PR_MERGED, queue="drive-queue")

        [out] = _reclassify_merge_never_attempted(
            [other], [], board=Board(), config=_widgets_config(),
        )

        assert out == other

    def test_merge_queue_rows_are_never_promoted(self) -> None:
        entry = self._merge_entry()
        row = _row(
            "acme/widgets#2160", queue_diagnose.CAUSE_UNKNOWN,
            queue="merge-queue", fresh=True,
        )

        [out] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(),
        )

        assert out == row

    def test_a_stale_episode_reconstruction_is_never_promoted(self) -> None:
        """Non-blocking review finding: `row.fresh=False` — a row rebuilt by
        `_episode_stuck_row` from an arbitrarily old stored `cause=unknown`
        — carries no live evidence of its own, same guard
        `_reclassify_after_prereqs_landed`/`_reclassify_ceiling_blocked`/
        `_reclassify_checks_stale_race` already apply."""
        entry = self._merge_entry()
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_UNKNOWN, fresh=False)

        [out] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(),
        )

        assert out == row

    def test_a_clear_gates_nothing_blocking_row_with_a_pr_is_also_promoted(self) -> None:
        """Non-blocking review finding: quadraui#2160's own shape is an open
        PR with every check green, review approved and `mergeable` true —
        `queue_diagnose._rule_nothing_blocking` reads that as `nothing-
        blocking`, not `unknown`/`no-pr`, so this cause must be eligible
        too."""
        entry = self._merge_entry()
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_NOTHING_BLOCKING, fresh=True)

        [out] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(),
        )

        assert out.cause == CAUSE_MERGE_NEVER_ATTEMPTED

    def test_a_freshly_enqueued_entry_is_not_raced_by_this_sweep(self) -> None:
        """Non-blocking review finding: a `PENDING`/`last_attempt is None`
        entry enqueued only moments ago is, per `merge_queue_rows`'s own
        reasoning for the STALE-pending shape, "very likely still alive and
        polling" under the ordinary auto-drain tick — this sweep must not
        race it with its own merge attempt before it has had a chance to
        age past `MERGE_PENDING_STALE_AFTER_SECONDS`."""
        now = 10_000.0
        entry = self._merge_entry(enqueued_at=now - 60.0)
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_UNKNOWN, fresh=True)

        [out] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(), now=now,
        )

        assert out == row

    def test_an_aged_past_the_bound_entry_is_still_promoted(self) -> None:
        now = 10_000.0
        entry = self._merge_entry(enqueued_at=now - MERGE_PENDING_STALE_AFTER_SECONDS - 1.0)
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_UNKNOWN, fresh=True)

        [out] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(), now=now,
        )

        assert out.cause == CAUSE_MERGE_NEVER_ATTEMPTED

    def test_stale_after_seconds_override_shortens_the_floor(self) -> None:
        """#4027 review: the motivating "green/approved/mergeable but the
        ordinary merge tick keeps missing it" row must not have to wait
        the full `MERGE_PENDING_STALE_AFTER_SECONDS` (30 minutes) for a
        tight-cadence (`mechanical_causes`-filtered) sweep — only for the
        plain, unfiltered one."""
        now = 10_000.0
        # Well past a 120s override, nowhere near the default 1800s floor.
        entry = self._merge_entry(enqueued_at=now - 130.0)
        row = _row("acme/widgets#2160", queue_diagnose.CAUSE_UNKNOWN, fresh=True)

        [default_floor] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(), now=now,
        )
        [tight_floor] = _reclassify_merge_never_attempted(
            [row], [entry], board=Board(), config=_widgets_config(), now=now,
            stale_after_seconds=120.0,
        )

        assert default_floor == row
        assert tight_floor.cause == CAUSE_MERGE_NEVER_ATTEMPTED


class TestMergeQueueRowsStaleAfterSecondsOverride:
    """#4027 review: :func:`merge_queue_rows`'s own staleness pre-filter for
    :data:`CAUSE_MERGE_PENDING_STUCK` must take the SAME *stale_after_seconds*
    override :func:`_reclassify_merge_never_attempted` does — both causes
    gate the motivating "green/approved/mergeable but the ordinary merge
    tick keeps missing it" row on the same floor, so a tight-cadence sweep
    needs both shortened together."""

    @staticmethod
    def _pending_entry(*, last_attempt):
        from coord import merge_queue as mq

        return mq.QueuedMerge(
            assignment_id="w1", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-1-fix", target_branch="main", issue_number=1,
            issue_title="Fix the thing", state=mq.PENDING, last_attempt=last_attempt,
        )

    def test_default_floor_leaves_a_recently_stale_row_alone(self) -> None:
        now = 10_000.0
        entry = self._pending_entry(last_attempt=now - 130.0)

        rows = merge_queue_rows([entry], now=now)

        assert rows == []

    def test_override_shortens_the_floor_for_the_same_row(self) -> None:
        now = 10_000.0
        entry = self._pending_entry(last_attempt=now - 130.0)

        rows = merge_queue_rows([entry], now=now, stale_after_seconds=120.0)

        assert [r.cause for r in rows] == [CAUSE_MERGE_PENDING_STUCK]


class TestMergeNeverAttemptedAndReviewTestStaleAreWiredToRealActions:
    """Acceptance (#3929): `CAUSE_REVIEW_STALE`/`CAUSE_TEST_STALE` dispatch
    a fresh review/test, and `CAUSE_MERGE_NEVER_ATTEMPTED` dispatches a
    merge attempt — never the generic investigate-tier fix-it leg. Asserts
    on `coord.board_doctor_policy`'s own closed allow-list (the same
    surface `coord.board_doctor.default_tier_of`/`sweep` consult), not a
    duplicate of that module's own dispatcher-level tests
    (`tests/test_board_doctor_policy.py`)."""

    def test_review_stale_and_test_stale_dispatch_a_restage_never_a_fixit_leg(self) -> None:
        import coord.board_doctor_policy as board_doctor_policy

        assert board_doctor_policy.ALLOWLIST[queue_diagnose.CAUSE_REVIEW_STALE] == "restage"
        assert board_doctor_policy.ALLOWLIST[queue_diagnose.CAUSE_TEST_STALE] == "restage"
        assert queue_diagnose.CAUSE_REVIEW_STALE not in board_doctor_policy.INVESTIGATE_CAUSES
        assert queue_diagnose.CAUSE_TEST_STALE not in board_doctor_policy.INVESTIGATE_CAUSES

    def test_merge_never_attempted_dispatches_a_merge_attempt(self) -> None:
        import coord.board_doctor_policy as board_doctor_policy

        assert board_doctor_policy.ALLOWLIST[CAUSE_MERGE_NEVER_ATTEMPTED] == "merge"
        assert CAUSE_MERGE_NEVER_ATTEMPTED not in board_doctor_policy.INVESTIGATE_CAUSES

    def test_merge_gate_disagreement_dispatches_a_merge_attempt(self) -> None:
        """#4269: a #1526-escalated row reuses the SAME `merge` action the
        two causes above dispatch, through `default_tier_of`'s real
        delegation to `coord.board_doctor_policy.policy_tier_of` — never the
        generic investigate-tier fix-it leg (there is nothing to fix; the
        gate is already clear)."""
        import coord.board_doctor_policy as board_doctor_policy

        assert board_doctor_policy.ALLOWLIST[CAUSE_MERGE_GATE_DISAGREEMENT] == "merge"
        assert CAUSE_MERGE_GATE_DISAGREEMENT not in board_doctor_policy.INVESTIGATE_CAUSES
        assert default_tier_of(CAUSE_MERGE_GATE_DISAGREEMENT) == TIER_AUTO


class TestSweepClassifiesAndDispatches:
    def test_two_rows_different_causes_each_dispatched_exactly_once(self) -> None:
        auto_row = _row("repo#1", "no_pr")
        alert_row = _row("repo#2", "merge_conflict")

        auto_dispatch = _Recorder()
        alert_dispatch = _Recorder()

        def tier_of(cause: str) -> str:
            return TIER_AUTO if cause == "no_pr" else TIER_ALERT

        report = sweep(
            [auto_row, alert_row],
            tier_of=tier_of,
            auto_dispatchers={"no_pr": auto_dispatch},
            alert_dispatcher=alert_dispatch,
            sweep_id="sweep-test-1",
        )

        assert len(report.decisions) == 2
        assert auto_dispatch.count == 1
        assert auto_dispatch.calls[0].key == "repo#1"
        assert alert_dispatch.count == 1
        assert alert_dispatch.calls[0].key == "repo#2"

        decisions_by_key = {d.key: d for d in report.decisions}
        assert decisions_by_key["repo#1"].action == "auto-dispatch"
        assert decisions_by_key["repo#1"].cause == "no_pr"
        assert decisions_by_key["repo#2"].action == "alert"
        assert decisions_by_key["repo#2"].cause == "merge_conflict"

        logged = state.board_doctor_decisions()
        assert len(logged) == 2
        logged_by_key = {entry["key"]: entry for entry in logged}
        assert logged_by_key["repo#1"]["cause"] == "no_pr"
        assert logged_by_key["repo#1"]["sweep_id"] == "sweep-test-1"
        assert logged_by_key["repo#1"]["evidence"] == ["cause=no_pr"]
        assert logged_by_key["repo#2"]["cause"] == "merge_conflict"
        assert logged_by_key["repo#2"]["action"] == "alert"

    def test_a_falsy_dispatcher_return_is_logged_as_a_noop_not_a_success(self) -> None:
        # An auto-dispatcher reporting "nothing to do" (a falsy return, not
        # an exception) must not be recorded as a confirmed "auto-dispatch"
        # — that would falsely claim the action actually happened.
        noop_row = _row("repo#3", "no_pr")

        report = sweep(
            [noop_row],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={"no_pr": lambda row: False},
            alert_dispatcher=_Recorder(),
            sweep_id="sweep-test-noop",
        )

        [decision] = report.decisions
        assert decision.action == "auto-dispatch-noop"

        logged = state.board_doctor_decisions()
        [entry] = [e for e in logged if e["key"] == "repo#3"]
        assert entry["action"] == "auto-dispatch-noop"


class TestAlertDeliveryIsConfirmed:
    """The failure half of the confirmed-delivery contract.

    `sweep` may only mark a row escalated — which permanently suppresses
    further alerts for that cause — when the dispatcher CONFIRMS delivery.
    These drive dispatchers that fail (falsy return), blow up (raise) and
    deliberately decline (`ALERT_SKIPPED`), and assert the sweep keeps
    retrying instead of recording a human as notified.
    """

    def test_falsy_return_reports_alert_failed_and_leaves_the_row_unescalated(
        self,
    ) -> None:
        key = "repo#201"

        report = sweep(
            [_row(key, "ci_red")],
            tier_of=_always(TIER_ALERT),
            alert_dispatcher=lambda row: False,  # noqa: ARG005
            sweep_id="sweep-failed-1",
        )

        decision = report.decisions[0]
        assert decision.action == "alert-failed"
        assert decision.escalated is False
        assert state.board_doctor_row_state("drive-queue", key)["escalated"] is False

        logged = state.board_doctor_decisions()
        assert [entry["action"] for entry in logged] == ["alert-failed"]

    def test_raising_dispatcher_reports_alert_failed_rather_than_crashing(self) -> None:
        key = "repo#202"

        def boom(row: StuckRow) -> bool:
            raise RuntimeError("database is locked")

        report = sweep(
            [_row(key, "ci_red")],
            tier_of=_always(TIER_ALERT),
            alert_dispatcher=boom,
        )

        decision = report.decisions[0]
        assert decision.action == "alert-failed"
        assert decision.escalated is False
        assert state.board_doctor_row_state("drive-queue", key)["escalated"] is False

    def test_a_failed_alert_is_re_attempted_by_the_next_sweep(self) -> None:
        """The whole point of not marking a failed alert escalated."""
        key = "repo#203"
        cause = "ci_red"
        attempts: list[StuckRow] = []
        delivers = False

        def flaky(row: StuckRow) -> bool:
            attempts.append(row)
            return delivers

        first = sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_ALERT),
            alert_dispatcher=flaky,
        )
        assert first.decisions[0].action == "alert-failed"
        assert len(attempts) == 1

        delivers = True
        second = sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_ALERT),
            alert_dispatcher=flaky,
        )
        assert len(attempts) == 2  # re-invoked, not suppressed
        assert second.decisions[0].action == "alert"
        assert second.decisions[0].escalated is True
        assert state.board_doctor_row_state("drive-queue", key)["escalated"] is True

        # Now that delivery IS confirmed, the "escalate exactly once"
        # contract takes over again.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_ALERT),
            alert_dispatcher=flaky,
        )
        assert len(attempts) == 2

    def test_a_failed_alert_on_the_convergence_fallback_also_retries(self) -> None:
        """The auto-tier path at the convergence limit uses the same seam."""
        key = "repo#204"
        cause = "ci_red"
        dispatch = _Recorder()
        attempts: list[StuckRow] = []

        def failing(row: StuckRow) -> bool:
            attempts.append(row)
            return False

        for _ in range(5):
            sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: dispatch},
                alert_dispatcher=failing,
                convergence_limit=3,
            )

        # Sweeps 1-2 auto-dispatch; sweeps 3-5 are at/past the limit and
        # each re-attempt the alert, because none of them was confirmed.
        assert dispatch.count == 2
        assert len(attempts) == 3
        assert state.board_doctor_row_state("drive-queue", key)["escalated"] is False

    def test_a_skipped_alert_is_labelled_distinctly_and_still_retried(self) -> None:
        """A dispatcher declining to file is not a delivered alert.

        `coord.board_doctor_policy.escalation_alert_dispatcher` returns
        this when a more specific escalation already covers the issue —
        nothing board-doctor filed, so nothing may be suppressed.
        """
        key = "repo#205"
        cause = "ci_red"
        attempts: list[StuckRow] = []

        def declining(row: StuckRow) -> str:
            attempts.append(row)
            return ALERT_SKIPPED

        first = sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_ALERT),
            alert_dispatcher=declining,
        )
        assert first.decisions[0].action == "alert-skipped"
        assert first.decisions[0].escalated is False
        assert state.board_doctor_row_state("drive-queue", key)["escalated"] is False

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_ALERT),
            alert_dispatcher=declining,
        )
        assert len(attempts) == 2


class TestConvergence:
    def test_same_cause_past_limit_escalates_exactly_once_and_stops_re_acting(
        self,
    ) -> None:
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#9"
        cause = "ci_red"

        for _ in range(5):
            sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: dispatch},
                alert_dispatcher=alert,
                convergence_limit=3,
            )

        # Sweeps 1-2 auto-dispatch (count < 3); sweep 3 is the first AT the
        # limit so it falls back to alert once; sweeps 4-5 must neither
        # re-dispatch the auto action nor re-alert.
        assert dispatch.count == 2
        assert alert.count == 1

        row_state = state.board_doctor_row_state("drive-queue", key)
        assert row_state["escalated"] is True
        assert row_state["cause"] == cause
        assert row_state["count"] == 5

    def test_cause_change_resets_convergence_counter(self) -> None:
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#10"

        for _ in range(3):
            sweep(
                [_row(key, "ci_red")],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={"ci_red": dispatch},
                alert_dispatcher=alert,
                convergence_limit=3,
            )
        # A new cause on this same row is a new problem, not a continuation.
        sweep(
            [_row(key, "no_pr")],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={"no_pr": dispatch},
            alert_dispatcher=alert,
            convergence_limit=3,
        )

        row_state = state.board_doctor_row_state("drive-queue", key)
        assert row_state["cause"] == "no_pr"
        assert row_state["count"] == 1
        assert row_state["escalated"] is False

    def test_row_absent_from_a_later_sweep_clears_its_counter(self) -> None:
        """A row that drops out of the walk (resolved) is no longer tracked.

        Without clearing, a later recurrence on the SAME cause would silently
        resume the stale count/escalation instead of starting over.
        """
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#11"
        cause = "ci_red"

        for _ in range(3):
            sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: dispatch},
                alert_dispatcher=alert,
                convergence_limit=3,
            )
        assert state.board_doctor_row_state("drive-queue", key)["count"] == 3

        # The row resolves — it no longer appears in the walk at all.
        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=3,
        )
        assert state.board_doctor_row_state("drive-queue", key) == {}

    def test_resolved_then_recurring_row_restarts_convergence_from_scratch(
        self,
    ) -> None:
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#12"
        cause = "ci_red"

        # Escalate past the limit.
        for _ in range(4):
            sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: dispatch},
                alert_dispatcher=alert,
                convergence_limit=3,
            )
        assert state.board_doctor_row_state("drive-queue", key)["escalated"] is True

        # Resolves for one sweep (absent from the walk) ...
        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=3,
        )

        # ... then recurs on the SAME cause. Without the clear-on-absence
        # mechanism this would resume at count=5/escalated=True and never
        # alert again; it must instead look exactly like a fresh row.
        alert.calls.clear()
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=3,
        )

        row_state = state.board_doctor_row_state("drive-queue", key)
        assert row_state["count"] == 1
        assert row_state["escalated"] is False

    def test_escalated_row_realerts_on_exponential_backoff_not_forever_silent(
        self,
    ) -> None:
        """A row that never gets better must not go quiet after its one
        alert — it keeps getting re-flagged, on a backoff that doubles
        each time it fires, rather than converging to permanent silence.
        """
        from datetime import datetime, timedelta, timezone

        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#13"
        cause = "ci_red"
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)

        # Sweeps 1-2 dispatch; sweep 3 hits the limit and alerts once.
        for i in range(3):
            sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: dispatch},
                alert_dispatcher=alert,
                convergence_limit=3,
                now=lambda i=i: base + timedelta(minutes=i),
            )
        assert alert.count == 1

        # Still inside the 1h initial backoff window: no re-alert yet.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=3,
            now=lambda: base + timedelta(minutes=30),
        )
        assert alert.count == 1

        # Past the 1h window (last alert fired at base+2min): re-alerts,
        # and the wait doubles to 2h.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=3,
            now=lambda: base + timedelta(hours=1, minutes=5),
        )
        assert alert.count == 2
        assert state.board_doctor_row_state("drive-queue", key)["backoff_hours"] == 2.0

        # Inside the NEW 2h window (last alert now at base+1h5min): no
        # re-alert yet.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=3,
            now=lambda: base + timedelta(hours=2, minutes=35),
        )
        assert alert.count == 2

    def test_row_absent_from_a_later_sweep_notifies_the_escalation_resolver(
        self,
    ) -> None:
        """A row dropping out of the walk gets its escalation dismissed.

        Mirrors `test_row_absent_from_a_later_sweep_clears_its_counter` but
        asserts on the ``escalation_resolver`` callback itself, since that
        is the hook `coord.board_doctor_policy.dismiss_resolved_escalation`
        plugs into.
        """
        dispatch = _Recorder()
        alert = _Recorder()
        resolved: list[tuple[str, str]] = []
        key = "repo#14"
        cause = "ci_red"

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            escalation_resolver=lambda queue, k: resolved.append((queue, k)),
        )
        assert resolved == []

        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            escalation_resolver=lambda queue, k: resolved.append((queue, k)),
        )
        assert resolved == [("drive-queue", key)]

    def test_a_raising_escalation_resolver_does_not_abort_the_clear_walk(self) -> None:
        """One row's cleanup blowing up must not strand the others."""
        dispatch = _Recorder()
        alert = _Recorder()
        keys = ("repo#15", "repo#16")
        cause = "ci_red"
        seen: list[tuple[str, str]] = []

        def exploding(queue: str, key: str) -> None:
            seen.append((queue, key))
            raise RuntimeError("escalation store unreachable")

        sweep(
            [_row(key, cause) for key in keys],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
        )

        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            escalation_resolver=exploding,
        )

        assert sorted(seen) == [("drive-queue", k) for k in keys]
        for key in keys:
            assert state.board_doctor_row_state("drive-queue", key) == {}

    def test_clear_absent_rows_false_leaves_a_partial_walks_counters_alone(
        self,
    ) -> None:
        """A caller intentionally driving a partial row subset opts out."""
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#13"
        cause = "ci_red"

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
        )
        assert state.board_doctor_row_state("drive-queue", key)["count"] == 1

        # A deliberately empty/partial walk with clear_absent_rows=False must
        # not treat this row as resolved.
        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            clear_absent_rows=False,
        )
        assert state.board_doctor_row_state("drive-queue", key)["count"] == 1

    def test_clear_absent_rows_false_leaves_the_outcome_log_entry_open(self) -> None:
        """#3907 review (blocking): a partial walk is a signal the caller
        has explicitly declared untrustworthy — ``_grade_open_outcomes``
        must not write a terminal ``progressed`` verdict for a row that
        is merely absent from a ``clear_absent_rows=False`` pass, the
        same contract :func:`sweep` itself upholds for the row's
        counter."""
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#14"
        cause = "ci_red"

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            sweep_id="sweep-1",
        )
        pending = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert pending[0]["outcome"] is None

        # A deliberately empty/partial walk with clear_absent_rows=False
        # must not grade this decision as resolved — the row was never
        # actually observed this pass.
        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            clear_absent_rows=False,
            sweep_id="sweep-2",
        )
        still_pending = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert still_pending[0]["outcome"] is None


class TestConvergenceBypass:
    """#4291: a cause with its own narrower cap (``convergence_bypass``)
    gets a chance to act — or deliver its own escalation — BEFORE the
    generic alert path fires once the row's shared ``convergence_limit``
    counter runs out, instead of the generic alert pre-empting it.
    """

    def test_bypass_returning_true_past_the_limit_skips_the_generic_alert(
        self,
    ) -> None:
        dispatch = _Recorder()
        alert = _Recorder()
        bypass = _Recorder()
        key = "repo#4291a"
        cause = "ci_red"

        report = None
        for _ in range(3):
            report = sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: dispatch},
                alert_dispatcher=alert,
                convergence_bypass={cause: bypass},
                convergence_limit=3,
            )

        # Sweeps 1-2 take the ordinary auto-dispatch branch (count < 3);
        # sweep 3 is the first AT the limit, where the bypass fires instead
        # of the generic alert.
        assert dispatch.count == 2
        assert bypass.count == 1
        assert alert.count == 0
        assert report.decisions[0].action == "convergence-bypass"

    def test_bypass_returning_false_past_the_limit_falls_back_to_the_alert(
        self,
    ) -> None:
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#4291b"
        cause = "ci_red"

        def _declining_bypass(row: StuckRow) -> bool:
            return False

        report = None
        for _ in range(3):
            report = sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: dispatch},
                alert_dispatcher=alert,
                convergence_bypass={cause: _declining_bypass},
                convergence_limit=3,
            )

        assert alert.count == 1
        assert report.decisions[0].action == "alert"

    def test_bypass_is_never_called_in_dry_run(self) -> None:
        bypass = _Recorder()
        alert = _Recorder()
        key = "repo#4291c"
        cause = "ci_red"

        # Two real sweeps get this row to count=2, still under the limit —
        # the third (dry-run) call is the first that would be AT the limit.
        for _ in range(2):
            sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: _Recorder()},
                alert_dispatcher=alert,
                convergence_bypass={cause: bypass},
                convergence_limit=3,
            )
        # Dry-run's own counter simulates the NEXT observation (count=3)
        # from the persisted count=2 above without writing it — so this
        # stays at the SAME `convergence_limit=3` as the real sweeps
        # above, genuinely testing "AT the limit", rather than switching
        # to a smaller limit just to reach it.
        report = sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: _Recorder()},
            alert_dispatcher=alert,
            convergence_bypass={cause: bypass},
            convergence_limit=3,
            dry_run=True,
        )

        assert bypass.count == 0
        assert report.decisions[0].action == "would-convergence-bypass"

    def test_no_bypass_registered_keeps_the_old_past_limit_behavior(
        self,
    ) -> None:
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#4291d"
        cause = "ci_red"

        report = None
        for _ in range(3):
            report = sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: dispatch},
                alert_dispatcher=alert,
                convergence_limit=3,
            )

        assert alert.count == 1
        assert report.decisions[0].action == "alert"


class TestSweepCounterNamespace:
    """#4027 review: a ``counter_namespace``-scoped call's convergence
    counter must be independent of a plain (unnamespaced) call's for the
    exact same ``(queue, key, cause)`` — otherwise a tight-cadence
    ``mechanical_causes`` sweep running 60x more often than the hourly one
    burns the SAME ``convergence_limit`` budget 60x faster, pre-empting
    the hourly sweep's own dispatch decision for a cause it never actually
    saw fail that many times itself."""

    def test_namespaced_and_plain_counters_are_independent(self) -> None:
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#42"
        cause = "ci_red"

        # Three fast-cadence (namespaced) observations reach the limit on
        # ITS OWN counter — never touching the plain counter for the same
        # row/cause.
        for _ in range(3):
            sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: dispatch},
                alert_dispatcher=alert,
                convergence_limit=3,
                counter_namespace=MECHANICAL_SWEEP_COUNTER_NAMESPACE,
            )
        assert dispatch.count == 2  # sweeps 1-2 dispatch; sweep 3 alerts instead
        assert alert.count == 1

        # The plain (unnamespaced) counter for the SAME row/cause is
        # completely untouched — still fresh, still under budget.
        plain_dispatch = _Recorder()
        plain_alert = _Recorder()
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: plain_dispatch},
            alert_dispatcher=plain_alert,
            convergence_limit=3,
        )

        assert plain_dispatch.count == 1
        assert plain_alert.count == 0
        plain_row_state = state.board_doctor_row_state("drive-queue", key)
        assert plain_row_state["count"] == 1
        assert plain_row_state["escalated"] is False

    def test_a_namespaced_counter_survives_its_own_sweeps_clear_absent_rows_pass(self) -> None:
        """A namespaced counter's own row IS present in the row set that
        wrote it — `clear_absent_rows`'s "is this row still present?" check
        must compare in the SAME (namespaced) key space the counter itself
        was written in, or every namespaced counter reads as absent the
        instant it is written and gets wiped before the next sweep ever
        sees it (the bug this test pins)."""
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#43"
        cause = "ci_red"

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=3,
            counter_namespace=MECHANICAL_SWEEP_COUNTER_NAMESPACE,
            clear_absent_rows=True,
        )

        row_state = state.board_doctor_row_state(
            "drive-queue", f"{key}::{MECHANICAL_SWEEP_COUNTER_NAMESPACE}",
        )
        assert row_state["count"] == 1

    def test_a_plain_sweep_keeps_a_namespaced_counter_for_a_row_it_still_sees(
        self,
    ) -> None:
        """The cross-call case: the fast (namespaced) pass writes a counter
        and escalates; the plain hourly pass then walks the SAME backing
        store with ``clear_absent_rows=True``. The row is still stuck and
        still in the hourly pass's own walk, so the namespaced counter must
        survive and the row's real escalation must NOT be dismissed — the
        hourly pass only ever holds plain keys in its presence set, so
        judging presence on the raw stored key would wipe every mechanical
        counter and dismiss its live escalation on every single tick.
        """
        key = "repo#44"
        cause = "ci_red"
        namespaced_key = f"{key}::{MECHANICAL_SWEEP_COUNTER_NAMESPACE}"
        resolved: list[tuple[str, str]] = []

        # Fast pass: three observations, so it escalates and persists that.
        for _ in range(3):
            sweep(
                [_row(key, cause)],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: _Recorder()},
                alert_dispatcher=_Recorder(),
                convergence_limit=3,
                counter_namespace=MECHANICAL_SWEEP_COUNTER_NAMESPACE,
                clear_absent_rows=False,
            )
        assert state.board_doctor_row_state("drive-queue", namespaced_key)["count"] == 3
        assert state.board_doctor_row_state("drive-queue", namespaced_key)["escalated"] is True

        # Plain hourly pass over the same still-stuck row.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: _Recorder()},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            escalation_resolver=lambda queue, k: resolved.append((queue, k)),
            clear_absent_rows=True,
        )

        surviving = state.board_doctor_row_state("drive-queue", namespaced_key)
        assert surviving, "the fast pass's counter was wiped by the hourly pass"
        assert surviving["count"] == 3
        assert surviving["escalated"] is True
        assert resolved == [], "the row is still stuck — its escalation must stand"

    def test_a_plain_sweep_clears_a_namespaced_counter_once_its_row_resolves(self) -> None:
        """The other half of the contract: a namespaced counter is not
        immortal. Once the real row genuinely leaves the full sweep's walk,
        the plain pass drops every counter stored for it — whichever
        namespace wrote it — and dismisses the row's escalation exactly
        once, under its real (un-namespaced) key.
        """
        key = "repo#45"
        cause = "ci_red"
        namespaced_key = f"{key}::{MECHANICAL_SWEEP_COUNTER_NAMESPACE}"
        resolved: list[tuple[str, str]] = []

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: _Recorder()},
            alert_dispatcher=_Recorder(),
            counter_namespace=MECHANICAL_SWEEP_COUNTER_NAMESPACE,
            clear_absent_rows=False,
        )
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: _Recorder()},
            alert_dispatcher=_Recorder(),
            clear_absent_rows=True,
        )
        assert state.board_doctor_row_state("drive-queue", namespaced_key)["count"] == 1

        # The row resolves — gone from the full sweep's walk entirely.
        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: _Recorder()},
            alert_dispatcher=_Recorder(),
            escalation_resolver=lambda queue, k: resolved.append((queue, k)),
            clear_absent_rows=True,
        )

        assert not state.board_doctor_row_state("drive-queue", namespaced_key)
        assert not state.board_doctor_row_state("drive-queue", key)
        # Two stored counters, one real row: dismissed once, un-namespaced.
        assert resolved == [("drive-queue", key)]

    def test_run_sweep_threads_the_mechanical_namespace(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod
        from coord.config import Config

        captured: dict = {}

        def _fake_sweep(rows, **kwargs):
            captured.update(kwargs)
            return board_doctor_mod.SweepReport(sweep_id="s1")

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([], Board()),
        )
        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            mechanical_causes=frozenset({CAUSE_MERGE_PENDING_STUCK}),
        )
        assert captured["counter_namespace"] == MECHANICAL_SWEEP_COUNTER_NAMESPACE

        captured.clear()
        board_doctor_mod.run_sweep(config=Config(repos=[], machines=[]))
        assert captured["counter_namespace"] is None


class TestRunSweepMechanicalFloorOverride:
    """#4027 review: a ``mechanical_causes``-filtered :func:`run_sweep`
    call must collect with :data:`MECHANICAL_MERGE_PENDING_STALE_AFTER_SECONDS`
    in place of the 30-minute :data:`MERGE_PENDING_STALE_AFTER_SECONDS`
    floor — the plain call keeps the 30-minute floor."""

    def test_mechanical_call_passes_the_tight_floor(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod
        from coord.config import Config

        captured: dict = {}

        def _fake_collect(*, config, **kwargs):
            captured.update(kwargs)
            return [], Board()

        monkeypatch.setattr(board_doctor_mod, "_collect_rows_with_board", _fake_collect)

        board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            mechanical_causes=frozenset({CAUSE_MERGE_PENDING_STUCK}),
        )
        assert (
            captured["merge_pending_stale_after_seconds"]
            == MECHANICAL_MERGE_PENDING_STALE_AFTER_SECONDS
        )

        captured.clear()
        board_doctor_mod.run_sweep(config=Config(repos=[], machines=[]))
        assert captured["merge_pending_stale_after_seconds"] is None


class TestOutcomeTracking:
    """A logged `auto-dispatch`/`alert` decision gets its own ``outcome``
    filled in once the row's state at a LATER sweep answers whether it
    actually worked — never left permanently ``None``.
    """

    def test_resolved_row_is_recorded_as_progressed(self) -> None:
        dispatch = _Recorder()
        key = "repo#20"
        cause = "ci_red"

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-1",
        )

        # The row resolves — absent from the next sweep's walk entirely.
        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-2",
        )

        logged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged[0]["outcome"] == "progressed"

    def test_still_stuck_on_the_same_cause_is_recorded_as_unchanged(self) -> None:
        """#3907: grading happens once the grace window has elapsed, not
        on the very next sweep — so this threads ``now=`` across a gap
        wider than the default `state.BOARD_DOCTOR_OUTCOME_GRACE_HOURS`.
        """
        from datetime import datetime, timezone

        dispatch = _Recorder()
        key = "repo#21"
        cause = "ci_red"
        t0 = 1_900_000_000.0

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
        )

        # Still stuck on the exact same cause, well past the grace window.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(
                t0 + state.BOARD_DOCTOR_OUTCOME_GRACE_HOURS * 3600.0 + 60.0, tz=timezone.utc,
            ),
        )

        logged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged[0]["outcome"] == "unchanged"

    def test_escalation_moments_after_dispatch_is_deferred_not_regressed(self) -> None:
        """#3907: the doctor's OWN next-sweep ``alert`` for the exact same
        cause, minutes after its ``auto-dispatch``, is not graded at all
        yet — the leg that dispatch launched has barely had time to
        start, let alone land, so there's no honest verdict to give.
        """
        from datetime import datetime, timezone

        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#22"
        cause = "ci_red"
        t0 = 1_900_000_000.0

        # First sweep: under the convergence limit (2), so it
        # auto-dispatches rather than alerting.
        report = sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
        )
        assert report.decisions[0].action == "auto-dispatch"

        # Ten minutes later: still the same cause, now AT the limit, so
        # the doctor escalates — its OWN action, taken while the leg the
        # first sweep launched is still almost certainly running.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(t0 + 600.0, tz=timezone.utc),
        )

        logged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged[0]["outcome"] is None

    def test_still_regressed_once_the_grace_window_has_genuinely_elapsed(self) -> None:
        """The deferral in the test above is not permanent silence: once
        `BOARD_DOCTOR_OUTCOME_GRACE_HOURS` has genuinely passed with no
        improvement, the decision DOES grade `regressed`."""
        from datetime import datetime, timezone

        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#22b"
        cause = "ci_red"
        t0 = 1_900_000_000.0

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
        )
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(t0 + 600.0, tz=timezone.utc),
        )
        # Well past the grace window, and the row is STILL stuck on the
        # exact same (now escalated) cause — this is genuinely bad news.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-3",
            now=lambda: datetime.fromtimestamp(
                t0 + state.BOARD_DOCTOR_OUTCOME_GRACE_HOURS * 3600.0 + 60.0, tz=timezone.utc,
            ),
        )

        logged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged[0]["outcome"] == "regressed"

    def test_regressed_decision_is_later_regraded_progressed_once_the_row_merges(
        self,
    ) -> None:
        """#3907 end to end: auto-dispatch, an alert the doctor raises on
        itself minutes later (deferred), still stuck once the grace
        window elapses (graded ``regressed``), and the row finally
        merges a couple of sweeps after that — the ORIGINAL decision's
        outcome flips from ``regressed`` to ``progressed`` rather than
        staying wrong forever."""
        from datetime import datetime, timezone

        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#22c"
        cause = "ci_red"
        t0 = 1_900_000_000.0

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
        )
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(t0 + 600.0, tz=timezone.utc),
        )
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-3",
            now=lambda: datetime.fromtimestamp(
                t0 + state.BOARD_DOCTOR_OUTCOME_GRACE_HOURS * 3600.0 + 60.0, tz=timezone.utc,
            ),
        )
        logged_after_sweep_3 = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged_after_sweep_3[0]["outcome"] == "regressed"

        # The fix leg finally lands — the row is gone from the walk.
        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-4",
            now=lambda: datetime.fromtimestamp(
                t0 + state.BOARD_DOCTOR_OUTCOME_GRACE_HOURS * 3600.0 + 7200.0, tz=timezone.utc,
            ),
        )

        logged_after_merge = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged_after_merge[0]["outcome"] == "progressed"

    def test_only_actionable_decisions_ever_get_an_outcome_key(self) -> None:
        """A `no-dispatcher`/`converged-noop`/deferred row was never
        actually acted on, so its decision must never claim a pending
        verdict that will never arrive.
        """
        key = "repo#23"
        cause = "unmapped-cause"

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
        )

        logged = [d for d in state.board_doctor_decisions() if d["key"] == key]
        assert logged[0]["action"] == "no-dispatcher"
        assert "outcome" not in logged[0]


class TestEvaluateBoardDoctorOutcomeAttribution:
    """#3889: :func:`coord.state.evaluate_board_doctor_outcome`'s
    ``attributed_to_other`` parameter — pure, so the attribution rule is
    testable without any block log or sweep machinery.
    """

    def test_resolved_with_no_attribution_evidence_is_progressed(self) -> None:
        assert state.evaluate_board_doctor_outcome(
            {"cause": "ci_red", "escalated": False}, None,
        ) == "progressed"

    def test_resolved_with_attribution_evidence_is_progressed_by_other(self) -> None:
        assert state.evaluate_board_doctor_outcome(
            {"cause": "ci_red", "escalated": False}, None,
            attributed_to_other=True,
        ) == "progressed_by_other"

    def test_a_changed_cause_with_attribution_evidence_is_also_progressed_by_other(
        self,
    ) -> None:
        decision = {"cause": "ci_red", "escalated": False}
        current = {"cause": "merge-conflict", "escalated": False}
        assert state.evaluate_board_doctor_outcome(
            decision, current, attributed_to_other=True,
        ) == "progressed_by_other"

    def test_attribution_evidence_never_changes_an_unchanged_verdict(self) -> None:
        same = {"cause": "ci_red", "escalated": False}
        assert state.evaluate_board_doctor_outcome(
            same, dict(same), attributed_to_other=True,
        ) == "unchanged"

    def test_attribution_evidence_never_changes_a_regressed_verdict(self) -> None:
        decision = {"cause": "ci_red", "escalated": False}
        current = {"cause": "ci_red", "escalated": True}
        assert state.evaluate_board_doctor_outcome(
            decision, current, attributed_to_other=True,
        ) == "regressed"


class TestRecordBoardDoctorOutcomeValidatesVocabulary:
    """#3889 review nit: :data:`coord.state.BOARD_DOCTOR_OUTCOME_VALUES` is
    a declared vocabulary — :func:`coord.state.record_board_doctor_outcome`
    must actually enforce it rather than silently accepting any string."""

    def test_a_value_outside_the_frozenset_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="BOARD_DOCTOR_OUTCOME_VALUES"):
            state.record_board_doctor_outcome("sweep-1", "drive-queue", "repo#1", "bogus")

    def test_every_declared_value_is_accepted(self) -> None:
        for outcome in state.BOARD_DOCTOR_OUTCOME_VALUES:
            # No matching row exists — this is a no-op, not an error; the
            # point is that a VALID outcome never raises.
            state.record_board_doctor_outcome("sweep-x", "drive-queue", "repo#9", outcome)


class TestSweepAttributesOutcomesHonestly:
    """#3889 end-to-end: the row that actually decides ``attributed_to_other``
    comes from :mod:`coord.block_log`, consulted by :func:`sweep`'s own
    outcome-backfill — a doctor action with no human evidence anywhere
    still reads as ``"progressed"`` (:class:`TestOutcomeTracking` already
    covers that); an operator action in the same window downgrades it.
    """

    def test_an_operator_remove_before_the_next_sweep_is_progressed_by_other(
        self,
    ) -> None:
        from datetime import datetime, timezone

        from coord.block_log import enter_event, operator_resolution_event, record
        from coord.drive_queue import QueueEntry as _QE

        key = "acme/widgets#302"
        cause = "ci_red"
        dispatch = _Recorder()
        t0 = 1_800_000_000.0

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
        )
        assert dispatch.count == 1

        # An operator ran `coord drive-queue remove` on the stalled entry
        # AFTER the decision above was recorded.
        entry = _QE(
            repo="acme/widgets", issue=302, state="blocked", attempts=1,
            last_reason="ci red",
        )
        record(
            [
                enter_event(entry, state="blocked", reason="ci red", now=t0 - 10.0),
                operator_resolution_event(
                    entry, resolution="operator_removed", now=t0 + 60.0,
                ),
            ]
        )

        # The row is gone from the very next sweep's walk entirely.
        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(t0 + 120.0, tz=timezone.utc),
        )

        logged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged[0]["outcome"] == "progressed_by_other"

    def test_an_operator_remove_BEFORE_the_decision_does_not_count(self) -> None:
        """A `human_acted` episode that resolved BEFORE this decision was
        even recorded is unrelated to it — attribution only looks forward
        from the decision's own ``recorded_at``."""
        from datetime import datetime, timezone

        from coord.block_log import enter_event, operator_resolution_event, record
        from coord.drive_queue import QueueEntry as _QE

        key = "acme/widgets#303"
        cause = "ci_red"
        dispatch = _Recorder()
        t0 = 1_800_000_000.0

        entry = _QE(
            repo="acme/widgets", issue=303, state="blocked", attempts=1,
            last_reason="ci red (earlier incident)",
        )
        record(
            [
                enter_event(entry, state="blocked", reason="earlier", now=t0 - 120.0),
                operator_resolution_event(
                    entry, resolution="operator_removed", now=t0 - 60.0,
                ),
            ]
        )

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
        )

        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(t0 + 120.0, tz=timezone.utc),
        )

        logged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged[0]["outcome"] == "progressed"

    def test_an_operator_requeue_add_before_the_next_sweep_is_progressed_by_other(
        self,
    ) -> None:
        """#3889 review: `coord drive-queue add` re-queuing a stalled row is
        the SAME operator intervention `remove` already logs (see
        :func:`coord.commands.drive_queue._record_operator_release_entry`)
        — it must downgrade the verdict exactly like a `remove` does, not
        silently keep crediting the doctor."""
        from datetime import datetime, timezone

        from coord.block_log import enter_event, operator_resolution_event, record
        from coord.drive_queue import QueueEntry as _QE

        key = "acme/widgets#304"
        cause = "ci_red"
        dispatch = _Recorder()
        t0 = 1_800_000_000.0

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
        )
        assert dispatch.count == 1

        # An operator ran `coord drive-queue add` over the stalled entry
        # (the #2972 "bump --max-fix-rounds and re-add" remedy) AFTER the
        # decision above was recorded — `_record_operator_release_entry`
        # logs this with `resolution="operator_requeued"`, not
        # `"operator_removed"`.
        entry = _QE(
            repo="acme/widgets", issue=304, state="blocked", attempts=1,
            last_reason="ci red",
        )
        record(
            [
                enter_event(entry, state="blocked", reason="ci red", now=t0 - 10.0),
                operator_resolution_event(
                    entry, resolution="operator_requeued", now=t0 + 60.0,
                ),
            ]
        )

        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(t0 + 120.0, tz=timezone.utc),
        )

        logged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged[0]["outcome"] == "progressed_by_other"

    def test_a_hand_merge_landed_resolution_before_the_next_sweep_is_progressed_by_other(
        self,
    ) -> None:
        """#3889 review: a hand merge / unrelated branch landing while the
        row sat blocked is `coord.block_log`'s ``_LANDED_CAUSE`` —
        ``human_acted=False`` but ``resolution == "landed"``. That is still
        "something other than the doctor's own confirmed action" (see
        `_LANDED_CAUSE`'s own docstring), so it must downgrade the verdict
        too, not just the `human_acted=True` releases."""
        from datetime import datetime, timezone

        from coord.block_log import enter_event, plan_events, record
        from coord.drive_queue import (
            QueueEntry as _QE,
            Reconcile,
            STATE_DONE,
            TickPlan,
        )

        key = "acme/widgets#305"
        cause = "ci_red"
        dispatch = _Recorder()
        t0 = 1_800_000_000.0

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
        )
        assert dispatch.count == 1

        # Something else (a hand merge, an unrelated branch) landed the
        # work while the entry sat `blocked` — the tick's own `done`
        # reconcile, recorded AFTER the decision above.
        reason = "done — merged by hand while blocked"
        entry = _QE(
            repo="acme/widgets", issue=305, state="blocked", attempts=1,
            last_reason="ci red",
        )
        plan = TickPlan(
            reconciles=(
                Reconcile(key, "done", reason,
                           updates={"state": STATE_DONE, "last_reason": reason}),
            ),
        )
        events = plan_events([entry], plan, now=t0 + 60.0)
        assert [e["resolution"] for e in events] == ["landed"]
        record(
            [enter_event(entry, state="blocked", reason="ci red", now=t0 - 10.0), *events]
        )

        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(t0 + 120.0, tz=timezone.utc),
        )

        logged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged[0]["outcome"] == "progressed_by_other"

    def test_an_override_human_required_before_the_next_sweep_is_progressed_by_other(
        self, monkeypatch,
    ) -> None:
        """`coord merge --override-human-required` releasing a latched
        merge-queue row is the SAME operator intervention `remove`/
        `add` already log, via :func:`coord.commands.drive_queue.
        _record_operator_release_entry` — it must downgrade the verdict
        exactly like those do, not leave the doctor crediting itself for a
        human's override.

        Drives the real helper (``synthesize_enter=True``, the merge
        queue's own ``human_required`` as the single latched state) rather
        than hand-writing an ``enter_event`` call directly — no production
        path ever calls ``enter_event(state="human_required", ...)`` itself,
        so a hand-written one could assert a log shape the command under
        test can never actually produce (#3898 review)."""
        from datetime import datetime, timezone

        from coord.commands.drive_queue import _record_operator_release_entry
        from coord.drive_queue import QueueEntry as _QE

        key = "acme/widgets#306"
        cause = "ci_red"
        dispatch = _Recorder()
        t0 = 1_800_000_000.0

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
        )
        assert dispatch.count == 1

        # An operator ran `coord merge --only --override-human-required`
        # on the latched entry AFTER the decision above was recorded — the
        # synthetic `enter` and the `resolve` land ten seconds apart, both
        # after `t0`, the same ordering `coord.commands.merge` produces.
        entry = _QE(
            repo="acme/widgets", issue=306, state="human_required",
            last_reason="gh pr merge ... not mergeable",
        )
        times = iter([t0 + 50.0, t0 + 60.0])
        monkeypatch.setattr("coord.block_log.time.time", lambda: next(times))
        _record_operator_release_entry(
            entry,
            resolution="operator_override",
            latched_states=frozenset({"human_required"}),
            synthesize_enter=True,
        )

        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=_Recorder(),
            convergence_limit=3,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(t0 + 120.0, tz=timezone.utc),
        )

        logged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged[0]["outcome"] == "progressed_by_other"


class TestQuadrauiAutoDispatchReplayAndBackfill:
    """#3907: replays the exact shape of the 2026-11-07 quadraui incident —
    ten ``auto-dispatch`` decisions that all read ``outcome=regressed``
    despite most of their rows later reaching a done-like drive-queue
    state (``done``/``merged``/``issue closed``). One parametrized sweep
    sequence — auto-dispatch, an alert the doctor raises on itself at the
    very next sweep, then a merge two sweeps later — replayed against each
    of the six quadraui keys the issue names, asserting every one ends
    ``progressed`` rather than permanently ``regressed``.
    """

    @pytest.mark.parametrize(
        "issue_number",
        [1960, 1965, 1974, 1975, 2035, 2103],
    )
    def test_quadraui_key_ends_progressed_after_the_merge(self, issue_number: int) -> None:
        from datetime import datetime, timezone

        dispatch = _Recorder()
        alert = _Recorder()
        key = f"quadraui#{issue_number}"
        cause = "ci_red"
        t0 = 1_900_000_000.0

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
        )

        # The doctor's own next-sweep alert — a Rust work/test/review
        # cycle on quadraui routinely runs past an hour, so the leg the
        # first sweep dispatched is almost certainly still running here.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(t0 + 3600.0, tz=timezone.utc),
        )
        pending_after_alert = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert pending_after_alert[0]["outcome"] is None

        # Two sweeps after the dispatch, the fix leg's PR merges — the row
        # is gone from the walk entirely.
        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-3",
            now=lambda: datetime.fromtimestamp(t0 + 7200.0, tz=timezone.utc),
        )

        logged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert logged[0]["outcome"] == "progressed"

    def test_backfill_corrects_an_already_regressed_entry_once_the_row_resolves(
        self,
    ) -> None:
        """#3907 point 5: the one-shot
        :func:`coord.board_doctor.backfill_board_doctor_outcomes` re-grades
        an EXISTING ``regressed`` entry against the doctor's current
        per-row state, without needing another :func:`sweep` call at all.
        """
        from datetime import datetime, timezone

        from coord.board_doctor import backfill_board_doctor_outcomes

        dispatch = _Recorder()
        alert = _Recorder()
        key = "quadraui#2035"
        cause = "ci_red"
        t0 = 1_900_000_000.0

        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-1",
            now=lambda: datetime.fromtimestamp(t0, tz=timezone.utc),
            outcome_grace_hours=0.0,
        )
        # Force the ORIGINAL bug's exact shape: graded `regressed` on the
        # very next sweep (grace disabled) while the row is still stuck on
        # the same cause, now escalated.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            convergence_limit=2,
            sweep_id="sweep-2",
            now=lambda: datetime.fromtimestamp(t0 + 600.0, tz=timezone.utc),
            outcome_grace_hours=0.0,
        )
        regressed = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert regressed[0]["outcome"] == "regressed"

        # The row resolves with no further sweep ever walking past it
        # again — `clear_board_doctor_row` has already dropped its
        # counter, so the key is no longer `tracked` at all.
        state.clear_board_doctor_row("drive-queue", key)

        changed = backfill_board_doctor_outcomes()
        assert changed >= 1

        regraded = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "sweep-1" and d["key"] == key
        ]
        assert regraded[0]["outcome"] == "progressed"

    def test_backfill_is_a_noop_when_nothing_is_open_for_grading(self) -> None:
        """A terminal entry (already ``progressed``) is seeded first so a
        ``0`` result means "correctly found nothing open", not "never
        looked" — an empty DB cannot distinguish the two."""
        from datetime import datetime, timezone

        from coord.board_doctor import backfill_board_doctor_outcomes

        state.record_board_doctor_decision(
            {
                "sweep_id": "s-1", "queue": "drive-queue", "key": "acme/x#1",
                "cause": "ci_red", "tier": "auto", "action": "auto-dispatch",
                "count": 1, "escalated": False, "confidence": "high",
                "evidence": [], "recorded_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        state.record_board_doctor_outcome("s-1", "drive-queue", "acme/x#1", "progressed")

        assert backfill_board_doctor_outcomes() == 0

        unchanged = [
            d for d in state.board_doctor_decisions()
            if d["sweep_id"] == "s-1" and d["key"] == "acme/x#1"
        ]
        assert unchanged[0]["outcome"] == "progressed"


class TestDecisionLogRetentionAndFilters:
    """A durable, filterable log — trimmed by AGE rather than
    a fixed entry count, and queryable by the same shape
    ``coord drive-queue doctor-log`` exposes.
    """

    def test_entries_older_than_the_retention_window_are_dropped(self) -> None:
        """#3889: retention is a dedicated prune (:func:`prune_board_doctor_log`),
        run once per sweep — not an implicit side effect of every single
        :func:`record_board_doctor_decision` call."""
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        old = now - timedelta(days=state.BOARD_DOCTOR_LOG_RETENTION_DAYS + 1)
        recent = now - timedelta(days=1)

        state.record_board_doctor_decision(
            {
                "sweep_id": "s-old", "queue": "drive-queue", "key": "acme/x#1",
                "cause": "ci_red", "tier": "auto", "action": "converged-noop",
                "count": 1, "escalated": False, "confidence": "high",
                "evidence": [], "recorded_at": old.isoformat(),
            }
        )
        state.record_board_doctor_decision(
            {
                "sweep_id": "s-recent", "queue": "drive-queue", "key": "acme/x#2",
                "cause": "ci_red", "tier": "auto", "action": "converged-noop",
                "count": 1, "escalated": False, "confidence": "high",
                "evidence": [], "recorded_at": recent.isoformat(),
            }
        )

        # Both present until the prune actually runs.
        keys = {d["key"] for d in state.board_doctor_decisions()}
        assert keys == {"acme/x#1", "acme/x#2"}

        deleted = state.prune_board_doctor_log(now=now)
        assert deleted == 1

        keys = {d["key"] for d in state.board_doctor_decisions()}
        assert keys == {"acme/x#2"}

    def test_prune_respects_a_custom_retention_days(self) -> None:
        """#3889 (#3875 ask C-adjacent): ``coordinator.yml``'s
        ``board_doctor.log_retention_days`` overrides the 90-day default —
        a 7-day window drops an 8-day-old entry the default would keep."""
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        eight_days_old = now - timedelta(days=8)

        state.record_board_doctor_decision(
            {
                "sweep_id": "s-1", "queue": "drive-queue", "key": "acme/x#1",
                "cause": "ci_red", "tier": "auto", "action": "converged-noop",
                "count": 1, "escalated": False, "confidence": "high",
                "evidence": [], "recorded_at": eight_days_old.isoformat(),
            }
        )

        # Default (90-day) retention keeps it.
        assert state.prune_board_doctor_log(now=now) == 0
        assert {d["key"] for d in state.board_doctor_decisions()} == {"acme/x#1"}

        # A 7-day retention window drops it.
        assert state.prune_board_doctor_log(retention_days=7, now=now) == 1
        assert state.board_doctor_decisions() == []

    def test_filters_by_repo_issue_and_action_and_since(self) -> None:
        from datetime import datetime, timedelta, timezone

        base = datetime.now(timezone.utc) - timedelta(days=1)
        for i, (key, action) in enumerate(
            [
                ("acme/x#1", "auto-dispatch"),
                ("acme/x#2", "alert"),
                ("acme/y#1", "auto-dispatch"),
            ]
        ):
            state.record_board_doctor_decision(
                {
                    "sweep_id": f"s-{i}", "queue": "drive-queue", "key": key,
                    "cause": "ci_red", "tier": "auto", "action": action,
                    "count": 1, "escalated": False, "confidence": "high",
                    "evidence": [], "recorded_at": (base + timedelta(minutes=i)).isoformat(),
                }
            )

        assert {d["key"] for d in state.board_doctor_decisions(repo="acme/x")} == {
            "acme/x#1", "acme/x#2",
        }
        assert {d["key"] for d in state.board_doctor_decisions(repo="acme/x", issue=1)} == {
            "acme/x#1",
        }
        assert {d["key"] for d in state.board_doctor_decisions(action="alert")} == {
            "acme/x#2",
        }
        since_ts = (base + timedelta(minutes=1)).timestamp()
        assert {d["key"] for d in state.board_doctor_decisions(since=since_ts)} == {
            "acme/x#2", "acme/y#1",
        }


class TestBaselineRedRows:
    """#3761: a red base poisons every row for the repo, collapsed to one."""

    def test_one_row_per_blocked_repo_regardless_of_streak_value(self) -> None:
        rows = baseline_red_rows({"acme/widgets": 3, "acme/gadgets": 9})

        assert {row.key for row in rows} == {"acme/widgets#0", "acme/gadgets#0"}
        for row in rows:
            assert row.queue == "baseline-red"
            assert row.cause == CAUSE_BASELINE_RED

    def test_evidence_carries_the_streak_count_not_the_repo_name(self) -> None:
        [row] = baseline_red_rows({"acme/widgets": 7})

        assert row.evidence == ("baseline_red_streak=7",)

    def test_empty_mapping_yields_no_rows(self) -> None:
        assert baseline_red_rows({}) == []

    def test_a_row_never_collides_with_a_real_per_issue_row(self) -> None:
        # Issue numbers on GitHub start at 1 — the synthetic row's issue
        # number is always 0, so no real per-issue row for the same repo
        # can ever share its key in escalation/convergence bookkeeping,
        # regardless of which issue number that real row happens to carry.
        [row] = baseline_red_rows({"acme/widgets": 3})

        repo_name, _, issue_text = row.key.rpartition("#")
        assert repo_name == "acme/widgets"
        assert int(issue_text) == 0


class TestBaseWorkflowCancelledOnlyRerun:
    """#4510 (quadraui#4026): a base-branch workflow run whose only
    non-success jobs are cancelled is not a red base — rerun it instead.

    Every test ties the live GH read to the SAME commit the streak's own
    LOCAL evidence is about (#4510 review, blocking finding 1): a
    *board* carrying a ``baseline_red``-confirmed verdict whose
    ``test_base_sha`` matches the mocked ``get_branch_sha`` return, unless
    a test is specifically about that tie-in failing to hold.
    """

    REPO_GITHUB = "acme/quadraui"
    BASE_SHA = "a" * 40

    @staticmethod
    def _run(
        run_id: str = "100", conclusion: str | None = "failure", name: str = "macOS",
        created_at: float = 0.0,
    ) -> "RunSummary":
        from coord.ci_store import RunSummary

        return RunSummary(
            run_id=run_id, name=name, status="completed", conclusion=conclusion,
            event="push", branch="develop", url="", created_at=created_at,
        )

    @staticmethod
    def _job(name: str, conclusion: str | None, job_id: str) -> "JobRun":
        from coord.ci_store import JobRun

        return JobRun(name=name, conclusion=conclusion, runner_name="", steps=[], job_id=job_id)

    def _fake_ci(self, *, runs, jobs_by_run, rerun_calls, rerun_ok=True):
        class _FakeCi:
            def list_runs_for_branch(self, repo, branch, *, event=None, limit=20):
                return runs

            def list_jobs_for_run(self, repo, run_id):
                return jobs_by_run.get(run_id, [])

            def rerun_job(self, repo, run_id, job_id):
                rerun_calls.append((repo, run_id, job_id))
                return rerun_ok

        return _FakeCi()

    def _config(self) -> Config:
        return Config(repos=[Repo(name="quadraui", github=self.REPO_GITHUB)], machines=[])

    def _board_with_red_streak(self, *, test_base_sha: str | None) -> Board:
        return Board(
            active=[],
            completed=[
                Assignment(
                    machine_name="m1", repo_name="quadraui", issue_number=1,
                    issue_title="t", type="work", test_state="skipped",
                    test_confirmation="baseline_red", test_base_sha=test_base_sha,
                ),
            ],
        )

    def _mock_branch_sha(self, monkeypatch, sha: str | None) -> None:
        monkeypatch.setattr("coord.github_ops.get_branch_sha", lambda *a, **k: sha)

    def test_cancelled_only_jobs_trigger_a_bounded_rerun_and_read_as_not_red(
        self, monkeypatch,
    ) -> None:
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import base_workflow_cancelled_only_rerun

        rerun_calls: list[tuple[str, str, str]] = []
        run = self._run()
        jobs = [
            self._job("macos (build, test, clippy)", "cancelled", "1"),
            self._job("gallery capture (macos)", "cancelled", "2"),
        ]
        monkeypatch.setattr(
            ci_store_mod, "build_ci_store",
            lambda *a, **k: self._fake_ci(
                runs=[run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls,
            ),
        )
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        result = base_workflow_cancelled_only_rerun("quadraui", self._config(), board)

        assert result is True
        assert rerun_calls == [
            (self.REPO_GITHUB, "100", "1"), (self.REPO_GITHUB, "100", "2"),
        ]

    def test_a_genuine_failure_job_still_reads_as_red(self, monkeypatch) -> None:
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import base_workflow_cancelled_only_rerun

        rerun_calls: list[tuple[str, str, str]] = []
        run = self._run()
        jobs = [
            self._job("macos (build, test, clippy)", "failure", "1"),
            self._job("gallery capture (macos)", "cancelled", "2"),
        ]
        monkeypatch.setattr(
            ci_store_mod, "build_ci_store",
            lambda *a, **k: self._fake_ci(
                runs=[run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls,
            ),
        )
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        result = base_workflow_cancelled_only_rerun("quadraui", self._config(), board)

        assert result is False
        assert rerun_calls == []

    def test_no_live_runs_found_leaves_the_streak_untouched(self, monkeypatch) -> None:
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import base_workflow_cancelled_only_rerun

        rerun_calls: list[tuple[str, str, str]] = []
        monkeypatch.setattr(
            ci_store_mod, "build_ci_store",
            lambda *a, **k: self._fake_ci(
                runs=[], jobs_by_run={}, rerun_calls=rerun_calls,
            ),
        )
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        result = base_workflow_cancelled_only_rerun("quadraui", self._config(), board)

        assert result is False
        assert rerun_calls == []

    def test_a_currently_green_run_is_not_treated_as_a_rerun_candidate(
        self, monkeypatch,
    ) -> None:
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import base_workflow_cancelled_only_rerun

        rerun_calls: list[tuple[str, str, str]] = []
        run = self._run(conclusion="success")
        monkeypatch.setattr(
            ci_store_mod, "build_ci_store",
            lambda *a, **k: self._fake_ci(
                runs=[run], jobs_by_run={}, rerun_calls=rerun_calls,
            ),
        )
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        result = base_workflow_cancelled_only_rerun("quadraui", self._config(), board)

        assert result is False
        assert rerun_calls == []

    def test_no_evidence_tying_the_streak_to_a_commit_leaves_it_untouched(
        self, monkeypatch,
    ) -> None:
        """#4510 review (blocking finding 1): an empty board (no
        ``test_base_sha`` recorded anywhere) must never read as "any
        commit matches" — this never even reaches a live `gh` call."""
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import base_workflow_cancelled_only_rerun

        rerun_calls: list[tuple[str, str, str]] = []
        run = self._run()
        jobs = [self._job("gallery capture (macos)", "cancelled", "2")]
        list_calls: list[str] = []

        def _fake_build(*a, **k):
            list_calls.append("called")
            return self._fake_ci(runs=[run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls)

        monkeypatch.setattr(ci_store_mod, "build_ci_store", _fake_build)
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)
        board = Board(active=[], completed=[])

        result = base_workflow_cancelled_only_rerun("quadraui", self._config(), board)

        assert result is False
        assert rerun_calls == []
        assert list_calls == []

    def test_a_base_that_has_moved_past_the_streaks_evidence_is_not_overridden(
        self, monkeypatch,
    ) -> None:
        """#4510 review (blocking finding 1): the streak's own evidence is
        about an OLDER commit than the base's current tip — a live read of
        the CURRENT tip says nothing about that streak."""
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import base_workflow_cancelled_only_rerun

        rerun_calls: list[tuple[str, str, str]] = []
        run = self._run()
        jobs = [self._job("gallery capture (macos)", "cancelled", "2")]
        list_calls: list[str] = []

        def _fake_build(*a, **k):
            list_calls.append("called")
            return self._fake_ci(runs=[run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls)

        monkeypatch.setattr(ci_store_mod, "build_ci_store", _fake_build)
        self._mock_branch_sha(monkeypatch, "c" * 40)  # current tip != streak's SHA
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        result = base_workflow_cancelled_only_rerun("quadraui", self._config(), board)

        assert result is False
        assert rerun_calls == []
        assert list_calls == []

    def test_a_red_run_on_another_workflow_is_never_masked_by_a_cancelled_one(
        self, monkeypatch,
    ) -> None:
        """#4510 review (blocking finding 1): a repo with several
        workflows per push — a cancelled-only `macOS` run must never hide
        a genuinely red `CI` run on the identical push."""
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import base_workflow_cancelled_only_rerun

        rerun_calls: list[tuple[str, str, str]] = []
        macos_run = self._run(run_id="100", name="macOS", conclusion="failure", created_at=2.0)
        ci_run = self._run(run_id="200", name="CI", conclusion="failure", created_at=1.0)
        jobs_by_run = {
            "100": [self._job("gallery capture (macos)", "cancelled", "2")],
            "200": [self._job("test (3.12)", "failure", "3")],
        }
        monkeypatch.setattr(
            ci_store_mod, "build_ci_store",
            lambda *a, **k: self._fake_ci(
                runs=[macos_run, ci_run], jobs_by_run=jobs_by_run, rerun_calls=rerun_calls,
            ),
        )
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        result = base_workflow_cancelled_only_rerun("quadraui", self._config(), board)

        assert result is False
        assert rerun_calls == []

    def test_skipped_jobs_are_not_rerun(self, monkeypatch) -> None:
        """Non-blocking review note: a `skipped` job is normally an
        intentional ``if:`` guard, so only `cancelled` jobs get a rerun
        request — `skipped` still reads as not-red in the classifier."""
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import base_workflow_cancelled_only_rerun

        rerun_calls: list[tuple[str, str, str]] = []
        run = self._run()
        jobs = [
            self._job("macos (build, test, clippy)", "cancelled", "1"),
            self._job("gallery capture (macos)", "skipped", "2"),
        ]
        monkeypatch.setattr(
            ci_store_mod, "build_ci_store",
            lambda *a, **k: self._fake_ci(
                runs=[run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls,
            ),
        )
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        result = base_workflow_cancelled_only_rerun("quadraui", self._config(), board)

        assert result is True
        assert rerun_calls == [(self.REPO_GITHUB, "100", "1")]

    def test_dry_run_fires_no_live_mutation(self, monkeypatch) -> None:
        """#4510 review (blocking finding 2): `--dry-run` must reach no
        `CiStore.rerun_job` call and leave the streak's suppression
        unchanged (the caller still folds this repo into the collapsed
        alert, same as before this classifier ran)."""
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import base_workflow_cancelled_only_rerun

        rerun_calls: list[tuple[str, str, str]] = []
        run = self._run()
        jobs = [
            self._job("macos (build, test, clippy)", "cancelled", "1"),
            self._job("gallery capture (macos)", "cancelled", "2"),
        ]
        monkeypatch.setattr(
            ci_store_mod, "build_ci_store",
            lambda *a, **k: self._fake_ci(
                runs=[run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls,
            ),
        )
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        result = base_workflow_cancelled_only_rerun(
            "quadraui", self._config(), board, dry_run=True,
        )

        assert result is False
        assert rerun_calls == []

    def test_rerun_budget_for_one_base_commit_is_bounded_and_escalates_past_cap(
        self, monkeypatch,
    ) -> None:
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import base_workflow_cancelled_only_rerun
        from coord.merge_queue import MAX_CI_STUCK_RERUNS

        rerun_calls: list[tuple[str, str, str]] = []
        run = self._run()
        jobs = [self._job("gallery capture (macos)", "cancelled", "2")]
        monkeypatch.setattr(
            ci_store_mod, "build_ci_store",
            lambda *a, **k: self._fake_ci(
                runs=[run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls,
            ),
        )
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)
        config = self._config()
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        # Spend the cap once per the base commit's own budget...
        for _ in range(MAX_CI_STUCK_RERUNS):
            assert base_workflow_cancelled_only_rerun("quadraui", config, board) is True

        spent_calls = len(rerun_calls)
        assert spent_calls > 0

        # #4510 review (blocking finding 1): past the cap this reports
        # `False` — never a silent `True` forever — so the ordinary
        # baseline-red alert path keeps the repo flagged red instead of
        # this bypass quietly releasing it, while spending no further
        # live rerun against the SAME base commit.
        assert base_workflow_cancelled_only_rerun("quadraui", config, board) is False
        assert len(rerun_calls) == spent_calls

    def test_suppression_is_withdrawn_for_a_cancelled_only_base_run(
        self, monkeypatch,
    ) -> None:
        """End-to-end (#4510 acceptance): a drive-queue row for a repo whose
        streak is past the limit is NOT folded into
        ``action="suppressed-baseline-red"`` when the repo's live base run
        is cancelled-only — the exact quadraui#4026 shape."""
        import coord.board_doctor as board_doctor_mod
        from coord import ci_store as ci_store_mod

        entries = [QueueEntry(repo="quadraui", issue=4026, state=STATE_BLOCKED)]
        episodes = [{
            "key": "quadraui#4026",
            "state": STATE_BLOCKED,
            "diagnosed_cause": queue_diagnose.CAUSE_NO_PR,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
            "diagnosis_evidence": (),
            "resolved": False,
            "diagnoses": 1,
        }]
        rerun_calls: list[tuple[str, str, str]] = []
        run = self._run()
        jobs = [
            self._job("macos (build, test, clippy)", "cancelled", "1"),
            self._job("gallery capture (macos)", "cancelled", "2"),
        ]
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        monkeypatch.setattr(board_doctor_mod, "merge_queue_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "merged_partial_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "no_progress_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "smoke_no_verdict_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "stranded_prereq_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "branch_merged_guard_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "config_drift_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod.queue_diagnose, "run_pass", lambda *a, **k: [])
        monkeypatch.setattr("coord.block_log.episodes", lambda *a, **k: episodes)
        monkeypatch.setattr("coord.block_log.read_events", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_view_with_retry",
            lambda: (_ for _ in ()).throw(RuntimeError("no board view in this test")),
        )
        monkeypatch.setattr("coord.commands.drive_queue._local_host_id", lambda: "host")
        monkeypatch.setattr("coord.drive.list_drive_sessions", lambda: [])
        monkeypatch.setattr(
            "coord.health.aggregate.local_fleet_health_block", lambda *a, **k: {},
        )
        monkeypatch.setattr("coord.merge_queue.load_queue", lambda: [])
        monkeypatch.setattr(
            "coord.state.baseline_red_merge_blocked", lambda *a, **k: True,
        )
        monkeypatch.setattr(
            "coord.state.baseline_red_streaks", lambda: {"quadraui": 5},
        )
        monkeypatch.setattr("coord.state.build_board", lambda: board)
        monkeypatch.setattr(
            "coord.state.list_drive_queue", lambda: [e.__dict__ for e in entries],
        )
        monkeypatch.setattr("coord.drive_queue.entries_from_rows", lambda rows: entries)
        monkeypatch.setattr("coord.drive_queue.read_systemd_max_parallel_flags", lambda: {})
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: False,
        )
        monkeypatch.setattr(
            ci_store_mod, "build_ci_store",
            lambda *a, **k: self._fake_ci(
                runs=[run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls,
            ),
        )
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)

        config = Config(repos=[Repo(name="quadraui", github=self.REPO_GITHUB)], machines=[])
        rows = board_doctor_mod.collect_rows(config=config)

        row = next(r for r in rows if r.key == "quadraui#4026")
        assert row.suppressed is False
        assert not any(r.queue == "baseline-red" for r in rows)
        assert rerun_calls

    def test_dry_run_does_not_fire_a_live_mutation_through_collect_rows(
        self, monkeypatch,
    ) -> None:
        """#4510 review (blocking finding 2): `collect_rows`/
        `_collect_rows_with_board` is documented as a pure, read-only
        walk — ``dry_run=True`` must reach no `CiStore.rerun_job` call,
        even though the repo is past `baseline_red_merge_blocked`'s
        limit."""
        import coord.board_doctor as board_doctor_mod
        from coord import ci_store as ci_store_mod

        entries = [QueueEntry(repo="quadraui", issue=4026, state=STATE_BLOCKED)]
        episodes = [{
            "key": "quadraui#4026",
            "state": STATE_BLOCKED,
            "diagnosed_cause": queue_diagnose.CAUSE_NO_PR,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
            "diagnosis_evidence": (),
            "resolved": False,
            "diagnoses": 1,
        }]
        rerun_calls: list[tuple[str, str, str]] = []
        run = self._run()
        jobs = [
            self._job("macos (build, test, clippy)", "cancelled", "1"),
            self._job("gallery capture (macos)", "cancelled", "2"),
        ]
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)

        monkeypatch.setattr(board_doctor_mod, "merge_queue_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "merged_partial_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "no_progress_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "smoke_no_verdict_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "stranded_prereq_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "branch_merged_guard_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "config_drift_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod.queue_diagnose, "run_pass", lambda *a, **k: [])
        monkeypatch.setattr("coord.block_log.episodes", lambda *a, **k: episodes)
        monkeypatch.setattr("coord.block_log.read_events", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_view_with_retry",
            lambda: (_ for _ in ()).throw(RuntimeError("no board view in this test")),
        )
        monkeypatch.setattr("coord.commands.drive_queue._local_host_id", lambda: "host")
        monkeypatch.setattr("coord.drive.list_drive_sessions", lambda: [])
        monkeypatch.setattr(
            "coord.health.aggregate.local_fleet_health_block", lambda *a, **k: {},
        )
        monkeypatch.setattr("coord.merge_queue.load_queue", lambda: [])
        monkeypatch.setattr(
            "coord.state.baseline_red_merge_blocked", lambda *a, **k: True,
        )
        monkeypatch.setattr(
            "coord.state.baseline_red_streaks", lambda: {"quadraui": 5},
        )
        monkeypatch.setattr("coord.state.build_board", lambda: board)
        monkeypatch.setattr(
            "coord.state.list_drive_queue", lambda: [e.__dict__ for e in entries],
        )
        monkeypatch.setattr("coord.drive_queue.entries_from_rows", lambda rows: entries)
        monkeypatch.setattr("coord.drive_queue.read_systemd_max_parallel_flags", lambda: {})
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: False,
        )
        monkeypatch.setattr(
            ci_store_mod, "build_ci_store",
            lambda *a, **k: self._fake_ci(
                runs=[run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls,
            ),
        )
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)

        config = Config(repos=[Repo(name="quadraui", github=self.REPO_GITHUB)], machines=[])
        rows = board_doctor_mod.collect_rows(config=config, dry_run=True)

        assert rerun_calls == []
        row = next(r for r in rows if r.key == "quadraui#4026")
        # Unchanged from before #4510 existed: `--dry-run` leaves the
        # repo's existing suppression in place rather than previewing a
        # live rerun it never actually fires.
        assert row.suppressed is True
        assert any(r.queue == "baseline-red" for r in rows)


class TestBaselineRedConvergesLikeAnyOtherAlertRow:
    """#3761 acceptance (a)+(d): one alert, never a second for the same cause."""

    def test_baseline_red_row_escalates_once_and_a_resweep_stays_quiet(self) -> None:
        # #3761 review: `policy_tier_of` (the real C2 policy, not a stubbed
        # `_always(TIER_ALERT)`) is what actually decides this — it is not
        # registered on `ALLOWLIST`, so this is load-bearing evidence that
        # a red base has no safe auto-fix, rather than a tautology.
        from coord.board_doctor_policy import policy_tier_of

        alert = _Recorder()
        auto = _Recorder()
        row = baseline_red_rows({"acme/widgets": 3})[0]

        for _ in range(4):
            sweep(
                [row],
                tier_of=policy_tier_of,
                auto_dispatchers={CAUSE_BASELINE_RED: auto},
                alert_dispatcher=alert,
            )

        # Alert-tier: never routed to an auto-action, no matter how many
        # sweeps see it — a red base has no safe auto-fix.
        assert auto.count == 0
        assert alert.count == 1


class TestNeverDispatchedRowReachesTheSweep:
    """#3874: `coord drive-queue sweep` must list, classify and auto-fix a
    never-dispatched `blocked` row instead of silently dropping it the
    moment `queue_diagnose` would otherwise abstain forever.

    End-to-end through the real adapters the CLI's own `collect_rows` uses
    — `queue_diagnose.run_pass` -> :func:`coord.board_doctor.drive_queue_rows`
    -> `sweep`, with the real `policy_tier_of` (not a stubbed `_always`), so
    this is load-bearing evidence the cause is actually wired to the
    `drive_queue_requeue` auto-action, not a tautology.
    """

    def test_a_never_dispatched_row_is_classified_and_auto_fixed(self) -> None:
        from coord.board_doctor_policy import policy_tier_of
        from coord.drive_queue import STATE_BLOCKED

        entry = QueueEntry(
            repo="acme/widgets",
            issue=2035,
            state=STATE_BLOCKED,
            attempts=0,
            last_reason=(
                "acme/widgets#2035's merge gate could not be read this tick "
                "(no merge-queue row for this entry, even after the "
                "self-heal enqueue attempt)"
            ),
        )
        episode = {
            "key": entry.key,
            "state": STATE_BLOCKED,
            "diagnoses": 0,
            "diagnosed_cause": "",
        }

        class _NoBranchProbe:
            def probe(self, entry_):
                return LiveState(
                    probe_errors=(f"gh: no branch known for {entry_.key}",),
                    no_assignment_ever=True,
                )

        diagnoses = queue_diagnose.run_pass([entry], [episode], probe=_NoBranchProbe())
        rows = drive_queue_rows(diagnoses)

        [row] = rows
        assert row.key == entry.key
        assert row.cause == queue_diagnose.CAUSE_NEVER_DISPATCHED

        auto = _Recorder()
        alert = _Recorder()
        sweep(
            rows,
            tier_of=policy_tier_of,
            auto_dispatchers={queue_diagnose.CAUSE_NEVER_DISPATCHED: auto},
            alert_dispatcher=alert,
        )
        assert auto.count == 1
        assert alert.count == 0


class TestNeedsDecompositionRowClassification:
    """#3979: a row the tick's own parked pre-pass already treats as
    terminal (a `WORK_OUTCOME: needs-decomposition` worker exit, parked by
    `coord.models.NEEDS_DECOMPOSITION_MARKER`) must classify as its own
    cause — never `queue_diagnose.CAUSE_NO_PR`, which IS investigate-
    eligible.

    See `TestNeedsDecompositionRoutesToTheActTier` and
    `TestNeedsDecompositionLegDispatcher` below for what the sweep does
    with this cause once classified — this class only pins the
    classification itself.

    Same end-to-end shape as `TestNeverDispatchedRowReachesTheSweep` above:
    `queue_diagnose.run_pass` -> `coord.board_doctor.drive_queue_rows` ->
    `sweep`, not a tautology.
    """

    def _rows(self) -> list:
        from coord.drive_queue import STATE_PARKED
        from coord.models import NEEDS_DECOMPOSITION_MARKER
        from coord.queue_diagnose import LiveState

        entry = QueueEntry(
            repo="acme/widgets",
            issue=3979,
            state=STATE_PARKED,
            attempts=1,
            last_reason=(
                f"{NEEDS_DECOMPOSITION_MARKER} split into: (1) the API "
                "surface, (2) the CLI wiring"
            ),
        )
        episode = {
            "key": entry.key,
            "state": STATE_PARKED,
            "diagnoses": 0,
            "diagnosed_cause": "",
        }

        class _NoPrProbe:
            def probe(self, entry_):
                return LiveState(pr_number=None, pr_state="none")

        diagnoses = queue_diagnose.run_pass([entry], [episode], probe=_NoPrProbe())
        return drive_queue_rows(diagnoses)

    def test_classifies_as_needs_decomposition_not_no_pr(self) -> None:
        [row] = self._rows()
        assert row.cause == queue_diagnose.CAUSE_NEEDS_DECOMPOSITION
        assert row.cause != queue_diagnose.CAUSE_NO_PR

    def test_dry_run_sweep_dispatches_nothing(self) -> None:
        from coord.board_doctor_policy import policy_tier_of

        rows = self._rows()
        auto = _Recorder()
        alert = _Recorder()
        sweep(
            rows,
            tier_of=policy_tier_of,
            auto_dispatchers={queue_diagnose.CAUSE_NEEDS_DECOMPOSITION: auto},
            alert_dispatcher=alert,
            dry_run=True,
        )
        assert auto.count == 0
        assert alert.count == 0


class TestNeedsDecompositionRoutesToTheActTier:
    """#3986: `CAUSE_NEEDS_DECOMPOSITION` now reaches `TIER_AUTO`, not the
    #3979 alert-only `TIER_ALERT` — the park #3979 classifies gets ONE
    read-only decomposition-followup leg dispatched against it before
    anything pages a human. `policy_tier_of` is the REAL C2 policy under
    test; only the dispatcher itself is faked here (the real one is
    exercised end to end by `TestNeedsDecompositionLegDispatcher` below) —
    this class is purely "does the row reach the right tier."
    """

    def _rows(self) -> list:
        return TestNeedsDecompositionRowClassification()._rows()

    def test_policy_tier_of_is_auto(self) -> None:
        from coord.board_doctor_policy import policy_tier_of

        assert policy_tier_of(queue_diagnose.CAUSE_NEEDS_DECOMPOSITION) == TIER_AUTO

    def test_real_sweep_now_dispatches_through_the_act_tier(self) -> None:
        from coord.board_doctor_policy import policy_tier_of

        rows = self._rows()
        auto = _Recorder()
        alert = _Recorder()
        sweep(
            rows,
            tier_of=policy_tier_of,
            auto_dispatchers={queue_diagnose.CAUSE_NEEDS_DECOMPOSITION: auto},
            alert_dispatcher=alert,
        )
        assert auto.count == 1
        assert alert.count == 0


class TestNeedsDecompositionLegDispatcher:
    """#3986 end to end through the REAL production dispatcher
    (`AUTO_DISPATCHERS[CAUSE_NEEDS_DECOMPOSITION]`, i.e.
    `coord.board_doctor_policy._decomposition_followthrough`) — not a
    fake. Covers the issue's own acceptance shape: a parked
    needs-decomposition row whose worker legs left three prose-only
    proposals (the quadraui#2341 shape) gets exactly one
    decomposition-followup leg dispatched, then — once that leg goes
    terminal with a verified split — the epic is filed, its 13 chained
    dependents are re-pointed off the superseded original, and a SECOND
    sweep dispatches nothing more because the row itself is gone.

    Only `coord.github_ops`/`coord.decomposition_chat.
    dispatch_size_triage_review`/`coord.notify._fetch_raw_log_text_by_id`
    are mocked — the drive-queue reads/writes, `coord.state.build_board`'s
    board-scan ledger check, `coord.preflight_size.verify_split_proposal`
    and `coord.decomposition_chat.file_and_queue_split_proposal`/
    `_repoint_queued_dependents_at_split` all run for real.
    """

    REPO = "widgets"
    ISSUE = 3979

    @staticmethod
    def _config(*, auto_split: bool = True) -> Config:
        config = Config(
            repos=[Repo(name="widgets", github="acme/widgets")],
            machines=[
                Machine(
                    name="dell64",
                    host="dell64.tail",
                    repos=["widgets"],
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

    def _prose_proposals(self, monkeypatch) -> None:
        """The quadraui#2341 shape's first half: three EARLIER worker legs
        each posted their own prose-only split proposal — #3980's
        auto-split could not file any of them verbatim, which is exactly
        why this row is still parked. `coord.github_ops.get_issue_comments`
        is the only seam `collect_needs_decomposition_comments` reads."""
        from coord.comments import format_needs_decomposition

        bodies = [
            format_needs_decomposition(
                assignment_id=f"leg-{i}",
                machine_name="dell64",
                repo_name=self.REPO,
                issue_number=self.ISSUE,
                reason=f"split along boundary {i}",
            )
            for i in range(1, 4)
        ]
        monkeypatch.setattr(
            "coord.github_ops.get_issue_comments",
            lambda *a, **k: [{"body": b} for b in bodies],
        )

    def _chained_dependents(self) -> list[tuple[str, int]]:
        """The quadraui#2341 shape's second half: 13 already-queued rows
        chained on the original issue (`coord.drive_queue.entry_key`),
        the #3984 re-point target."""
        from coord.drive_queue import entry_key
        from coord.state import enqueue_drive_queue

        original_key = entry_key(self.REPO, self.ISSUE)
        dependents = [(self.REPO, 4000 + i) for i in range(13)]
        for repo_name, issue_number in dependents:
            enqueue_drive_queue(repo_name, issue_number, after=[original_key])
        return dependents

    def test_repo_not_opted_into_auto_split_only_alerts(self, monkeypatch) -> None:
        import coord.commands._common as common
        from coord.board_doctor_policy import AUTO_DISPATCHERS

        monkeypatch.setattr(
            common, "resolve_and_load_config", lambda *a, **k: self._config(auto_split=False)
        )
        monkeypatch.setattr(
            "coord.decomposition_chat.dispatch_size_triage_review",
            lambda **k: (_ for _ in ()).throw(AssertionError("must not dispatch")),
        )

        dispatched = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())

        assert dispatched is False
        assert len(state.list_drive_escalations()) == 1

    def test_dispatches_one_leg_with_the_prior_proposals_then_leaves_an_in_flight_leg_alone(
        self, monkeypatch,
    ) -> None:
        import coord.commands._common as common
        from coord.board_doctor_policy import AUTO_DISPATCHERS
        from coord.decomposition_chat import board_doctor_decomposition_review_target_for

        config = self._config()
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"state": "OPEN", "title": "A giant issue", "body": "do it all"},
        )
        self._prose_proposals(monkeypatch)

        board = Board(active=[], completed=[])
        monkeypatch.setattr("coord.state.build_board", lambda: board)

        dispatch_calls: list[dict] = []

        def fake_dispatch(**kwargs):
            dispatch_calls.append(kwargs)
            return Assignment(
                machine_name="dell64", repo_name=self.REPO, issue_number=self.ISSUE,
                issue_title="[size-triage] A giant issue",
            )

        monkeypatch.setattr(
            "coord.decomposition_chat.dispatch_size_triage_review", fake_dispatch
        )

        assert AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row()) is True
        assert len(dispatch_calls) == 1
        assert len(dispatch_calls[0]["prior_proposals"]) == 3
        assert dispatch_calls[0]["review_target"] == (
            board_doctor_decomposition_review_target_for(self.ISSUE)
        )

        # A matching leg is now "running" on the board — a second sweep
        # must leave it alone (#3986: at most one leg per issue), with no
        # second dispatch and no alert.
        board.active.append(
            Assignment(
                machine_name="dell64", repo_name=self.REPO, issue_number=self.ISSUE,
                issue_title="[size-triage] A giant issue", status="running",
                review_target=board_doctor_decomposition_review_target_for(self.ISSUE),
                assignment_id="asn-decomp-1",
            )
        )
        assert AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row()) is False
        assert len(dispatch_calls) == 1
        assert state.list_drive_escalations() == []

    def test_dispatch_failure_produces_one_alert_and_no_assignment(
        self, monkeypatch,
    ) -> None:
        """A `SizeTriageError` out of `dispatch_size_triage_review` itself
        (an unreachable machine, a missing repo path, an HTTP failure) —
        distinct from a consume-side failure — alerts once and leaves no
        assignment behind to be mistaken for an in-flight leg later."""
        import coord.commands._common as common
        from coord.board_doctor_policy import AUTO_DISPATCHERS
        from coord.decomposition_chat import SizeTriageError

        config = self._config()
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"state": "OPEN", "title": "A giant issue", "body": "do it all"},
        )
        self._prose_proposals(monkeypatch)

        board = Board(active=[], completed=[])
        monkeypatch.setattr("coord.state.build_board", lambda: board)
        monkeypatch.setattr(
            "coord.decomposition_chat.dispatch_size_triage_review",
            lambda **k: (_ for _ in ()).throw(
                SizeTriageError("agent 'dell64' rejected the size-triage dispatch")
            ),
        )

        dispatched = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())

        assert dispatched is False
        assert board.active == []
        assert len(state.list_drive_escalations()) == 1

    def _terminal_board(self, *, raw_log: str, monkeypatch) -> Board:
        from coord.decomposition_chat import board_doctor_decomposition_review_target_for

        board = Board(
            active=[],
            completed=[
                Assignment(
                    machine_name="dell64", repo_name=self.REPO, issue_number=self.ISSUE,
                    issue_title="[size-triage] A giant issue", status="done",
                    review_target=board_doctor_decomposition_review_target_for(self.ISSUE),
                    assignment_id="asn-decomp-1", dispatched_at=1.0,
                ),
            ],
        )
        monkeypatch.setattr("coord.state.build_board", lambda: board)
        monkeypatch.setattr(
            "coord.notify._fetch_raw_log_text_by_id", lambda *a, **k: raw_log
        )
        return board

    def test_verified_split_files_the_epic_repoints_dependents_and_a_second_sweep_is_quiet(
        self, monkeypatch,
    ) -> None:
        import coord.commands._common as common

        config = self._config()
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)

        dependents = self._chained_dependents()

        # Child 2 shares a file with Child 1 (`coord/shared.py`) so
        # `verify_split_proposal`'s own `predict_overlap` chains it AFTER
        # Child 1 — a genuine ``C1 -> C2`` chain with ONE sink (C2), the
        # #3984 re-point target every dependent below must land on.
        raw_log = (
            "SIZE_TRIAGE_VERDICT: split\n"
            "## Child 1: API surface\n"
            "Do the API half.\n\n"
            "## Files\n"
            "- coord/shared.py\n"
            "- coord/api_part.py\n\n"
            "## Child 2: CLI wiring\n"
            "Do the CLI half.\n\n"
            "## Files\n"
            "- coord/shared.py\n"
            "- coord/cli_part.py\n\n"
            "END_SIZE_TRIAGE\n"
        )
        self._terminal_board(raw_log=raw_log, monkeypatch=monkeypatch)

        from coord.drive_queue import entry_key
        from coord.state import list_drive_queue

        issue_state = {"state": "OPEN"}
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {**issue_state, "title": "A giant issue"},
        )
        monkeypatch.setattr("coord.github_ops.get_open_issues", lambda *a, **k: [])

        with (
            patch("coord.github_ops.create_issue") as mock_create,
            patch("coord.github_ops.update_issue_body"),
            patch("coord.github_ops.close_issue") as mock_close,
            patch("coord.github_ops.get_issue_state", return_value="closed"),
        ):
            mock_create.side_effect = [
                {"number": 900, "url": "https://x/900"},  # epic
                {"number": 901, "url": "https://x/901"},  # Child 1
                {"number": 902, "url": "https://x/902"},  # Child 2
            ]

            from coord.board_doctor_policy import AUTO_DISPATCHERS

            result = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())

            assert result is True
            mock_close.assert_called_once()

            # All 13 chained dependents are re-pointed off the superseded
            # original onto the split's sink child (#3984).
            original_key = entry_key(self.REPO, self.ISSUE)
            sink_key = entry_key(self.REPO, 902)
            rows = {(e["repo_name"], e["issue_number"]): e for e in list_drive_queue()}
            for repo_name, issue_number in dependents:
                row = rows[(repo_name, issue_number)]
                assert row["after_json"] == [sink_key]
                assert original_key not in row["after_json"]

            # The original's own (parked) row is gone from the drive queue
            # entirely (`dispatch_sweep_action("drive_queue_remove", ...)`,
            # inside `AUTO_DISPATCHERS`'s own success path).
            assert (self.REPO, self.ISSUE) not in rows

            # The real-world consequence of filing the split is that
            # GitHub now reports the original as closed.
            issue_state["state"] = "CLOSED"

            # A SECOND sweep's `collect_rows` does NOT see an empty row
            # set here — `block_log`'s episode for this key was never
            # resolved (nothing in this path writes an `EVENT_RESOLVE`
            # record), so `_episode_stuck_row` rebuilds the exact same
            # stuck row from the episode's own stored diagnosis, and
            # `_decomposition_followthrough` matches the SAME terminal
            # assignment on the board again. The idempotency guard inside
            # `_consume_decomposition_leg` — re-reading the original's now
            # ``CLOSED`` GitHub state — is what actually stops a second
            # epic from being filed, not an empty row set.
            from coord.board_doctor import _episode_stuck_row

            episode = {
                "key": original_key,
                "state": "parked",
                "diagnosed_cause": queue_diagnose.CAUSE_NEEDS_DECOMPOSITION,
                "diagnosis_confidence": "high",
                "diagnosis_evidence": (),
            }
            second_row = _episode_stuck_row(episode)
            assert second_row is not None

            second_result = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](
                second_row
            )
            assert second_result is False
            assert mock_create.call_count == 3  # no fourth call — no new epic
            mock_close.assert_called_once()  # no second close
            assert state.list_drive_escalations() == []  # no new alert either

    def test_gate_rejected_split_produces_one_alert_and_files_nothing(
        self, monkeypatch,
    ) -> None:
        import coord.commands._common as common
        from coord.preflight_size import SplitVerification

        config = self._config()
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)

        raw_log = (
            "SIZE_TRIAGE_VERDICT: split\n"
            "## Child 1: Overlapping half\n"
            "Do it.\n\n"
            "## Files\n"
            "- coord/overlap.py\n\n"
            "END_SIZE_TRIAGE\n"
        )
        self._terminal_board(raw_log=raw_log, monkeypatch=monkeypatch)
        monkeypatch.setattr(
            "coord.preflight_size.verify_split_proposal",
            lambda proposal: SplitVerification(ok=False, reason="overlaps in-flight work"),
        )
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"state": "OPEN", "title": "A giant issue"},
        )
        monkeypatch.setattr("coord.github_ops.get_open_issues", lambda *a, **k: [])

        with patch("coord.github_ops.create_issue") as mock_create:
            from coord.board_doctor_policy import AUTO_DISPATCHERS

            first = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())
            assert first is False
            mock_create.assert_not_called()
            assert len(state.list_drive_escalations()) == 1

            # "Never relaunch the original Work leg" — a second sweep must
            # not file a second epic, and the alert stays a single row,
            # not a growing pile.
            second = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())
            assert second is False
            mock_create.assert_not_called()
            assert len(state.list_drive_escalations()) == 1

    def test_prose_only_response_produces_one_alert_and_files_nothing(
        self, monkeypatch,
    ) -> None:
        """The prose-only/truncated shape this issue exists for: the
        decomposition-followup leg's raw log carries no `SIZE_TRIAGE_
        VERDICT:` line at all — `parse_size_triage_response` raises
        `SizeTriageError` before `verify_split_proposal` is ever reached,
        which is a DIFFERENT failure path than the gate-rejection test
        above (that one parses fine and fails verification instead)."""
        import coord.commands._common as common

        config = self._config()
        monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)

        raw_log = (
            "I looked at this issue and I think it would be cleanest to "
            "split it along the API/CLI boundary, but I'm not going to "
            "commit to an exact file list here."
        )
        self._terminal_board(raw_log=raw_log, monkeypatch=monkeypatch)
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"state": "OPEN", "title": "A giant issue"},
        )
        monkeypatch.setattr("coord.github_ops.get_open_issues", lambda *a, **k: [])

        with patch("coord.github_ops.create_issue") as mock_create:
            from coord.board_doctor_policy import AUTO_DISPATCHERS

            result = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())
            assert result is False
            mock_create.assert_not_called()
            assert len(state.list_drive_escalations()) == 1

    def test_escaped_stream_json_log_still_parses_a_split(self, monkeypatch) -> None:
        """#4083: `_fetch_raw_log_text_by_id` returns the RAW
        ``claude -p --output-format stream-json`` log — the agent's final
        message lives inside it JSON-encoded, so a line break in the
        verdict is a literal two-character ``\\n`` in the raw text, not an
        actual newline. `_SIZE_TRIAGE_CHILD_HEADING_RE` is MULTILINE and
        never matches that, so feeding the raw log straight into
        `consume_split_verdict` (what every OTHER test in this class does,
        by constructing `raw_log` as already-decoded text) masked this.
        Decoding with `coord.upstream_gaps.final_message_from_log_text`
        first — the same way `coord.notify._capture_needs_decomposition_
        split` already does for the worker-message path — must recover
        the real newlines before the heading regex ever sees it."""
        import json as _json

        import coord.commands._common as common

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
            "END_SIZE_TRIAGE\n"
        )
        # A genuine stream-json log: each line is a JSON event, so the
        # final message's newlines round-trip as a literal `\n` substring
        # in `raw_log` itself — exactly the shape #4083 describes.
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
        self._terminal_board(raw_log=raw_log, monkeypatch=monkeypatch)
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"state": "OPEN", "title": "A giant issue"},
        )
        monkeypatch.setattr("coord.github_ops.get_open_issues", lambda *a, **k: [])

        consumed: list[str] = []

        def fake_consume_split_verdict(raw_response, **kwargs):
            consumed.append(raw_response)
            return 900

        monkeypatch.setattr(
            "coord.decomposition_chat.consume_split_verdict",
            fake_consume_split_verdict,
        )

        from coord.board_doctor_policy import AUTO_DISPATCHERS

        result = AUTO_DISPATCHERS[queue_diagnose.CAUSE_NEEDS_DECOMPOSITION](self._row())

        assert result is True
        assert len(consumed) == 1
        # The decoded text, not the raw stream-json log, reached the filer.
        assert consumed[0] == final_message
        assert "\\n" not in consumed[0]
        assert state.list_drive_escalations() == []


class TestParseNoProgressMinutes:
    """#3888 review: `no_progress_minutes` validates the same way its
    sibling `followthrough_cap` already does — tested here since
    `_parse_board_doctor` had no coverage of this branch at all."""

    def test_default_is_sixty(self) -> None:
        assert _parse_board_doctor(None).no_progress_minutes == 60

    def test_custom_value_is_accepted(self) -> None:
        cfg = _parse_board_doctor({"no_progress_minutes": 30})
        assert cfg.no_progress_minutes == 30

    def test_zero_is_rejected(self) -> None:
        with pytest.raises(ConfigError):
            _parse_board_doctor({"no_progress_minutes": 0})

    def test_non_integer_is_rejected(self) -> None:
        with pytest.raises(ConfigError):
            _parse_board_doctor({"no_progress_minutes": "60"})


class TestParseBoardDoctorLogAndBackoffKnobs:
    """#3889 (#3875 asks B/C): ``board_doctor.log_retention_days`` /
    ``backoff_initial_hours`` / ``backoff_cap_hours`` / ``fixit_leg_budget``
    — plus #3907's ``outcome_grace_hours`` — parse the same way every other
    knob in this section does."""

    def test_defaults_match_the_hardcoded_fallbacks(self) -> None:
        cfg = _parse_board_doctor(None)
        assert cfg.log_retention_days == 90
        assert cfg.backoff_initial_hours == 1.0
        assert cfg.backoff_cap_hours == 24.0
        assert cfg.fixit_leg_budget == 1
        assert cfg.outcome_grace_hours == 3.0

    def test_custom_values_are_accepted(self) -> None:
        cfg = _parse_board_doctor(
            {
                "log_retention_days": 30,
                "backoff_initial_hours": 2.0,
                "backoff_cap_hours": 48.0,
                "fixit_leg_budget": 3,
                "outcome_grace_hours": 6.0,
            }
        )
        assert cfg.log_retention_days == 30
        assert cfg.backoff_initial_hours == 2.0
        assert cfg.backoff_cap_hours == 48.0
        assert cfg.fixit_leg_budget == 3
        assert cfg.outcome_grace_hours == 6.0

    def test_outcome_grace_hours_rejects_non_positive(self) -> None:
        with pytest.raises(ConfigError, match="outcome_grace_hours"):
            _parse_board_doctor({"outcome_grace_hours": 0})

    def test_outcome_grace_hours_rejects_non_number(self) -> None:
        with pytest.raises(ConfigError, match="outcome_grace_hours"):
            _parse_board_doctor({"outcome_grace_hours": "6"})

    def test_log_retention_days_rejects_non_positive(self) -> None:
        with pytest.raises(ConfigError, match="log_retention_days"):
            _parse_board_doctor({"log_retention_days": 0})

    def test_backoff_initial_hours_rejects_non_positive(self) -> None:
        with pytest.raises(ConfigError, match="backoff_initial_hours"):
            _parse_board_doctor({"backoff_initial_hours": 0})

    def test_backoff_cap_hours_below_initial_is_rejected(self) -> None:
        with pytest.raises(ConfigError, match="backoff_cap_hours"):
            _parse_board_doctor({"backoff_initial_hours": 10.0, "backoff_cap_hours": 5.0})

    def test_a_config_setting_only_initial_above_the_default_cap_names_the_default(
        self,
    ) -> None:
        """#3889 review nit: a config that sets ONLY
        ``backoff_initial_hours`` above the untouched ``backoff_cap_hours``
        default must say the cap is the UNTOUCHED side, not just restate
        the invariant and leave an operator guessing which knob to fix."""
        with pytest.raises(ConfigError, match=r"defaults to 24\.0"):
            _parse_board_doctor({"backoff_initial_hours": 48.0})

    def test_fixit_leg_budget_rejects_non_positive(self) -> None:
        with pytest.raises(ConfigError, match="fixit_leg_budget"):
            _parse_board_doctor({"fixit_leg_budget": 0})

    def test_fixit_leg_budget_rejects_non_integer(self) -> None:
        with pytest.raises(ConfigError, match="fixit_leg_budget"):
            _parse_board_doctor({"fixit_leg_budget": "3"})

    def test_auto_split_defaults_true_and_parses(self) -> None:
        assert _parse_board_doctor(None).auto_split is True
        assert _parse_board_doctor({"auto_split": False}).auto_split is False

    def test_auto_split_rejects_non_boolean(self) -> None:
        with pytest.raises(ConfigError, match="auto_split"):
            _parse_board_doctor({"auto_split": "yes"})


class TestBoardDoctorLogKnobsTakeEffectWithoutRestart:
    """#3889 config acceptance: a changed knob affects the very next
    :func:`sweep`/:func:`prune_board_doctor_log` call — there is no cache
    to invalidate, no daemon to restart. Threading the value through a
    plain function argument (never a module-level constant baked in at
    import time) is what makes this true by construction."""

    def test_a_custom_retention_window_prunes_more_aggressively(self) -> None:
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        eight_days_old = now - timedelta(days=8)
        state.record_board_doctor_decision(
            {
                "sweep_id": "s-1", "queue": "drive-queue", "key": "acme/x#9",
                "cause": "ci_red", "tier": "auto", "action": "converged-noop",
                "count": 1, "escalated": False, "confidence": "high",
                "evidence": [], "recorded_at": eight_days_old.isoformat(),
            }
        )

        # The fleet default (90 days) keeps it...
        assert state.prune_board_doctor_log(now=now) == 0
        # ...but an operator who just tightened `board_doctor.log_retention_days`
        # to 7 sees it pruned on the very next call — no restart, no cache.
        assert state.prune_board_doctor_log(retention_days=7, now=now) == 1

    def test_a_custom_backoff_schedule_changes_when_the_next_alert_is_due(self) -> None:
        """A counter with no persisted ``backoff_hours`` (predating that
        field) falls back entirely to the caller-supplied
        *backoff_initial_hours* — the live config knob, once threaded
        through, decides the answer with no restart needed."""
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        legacy_counter = {
            "escalated": True,
            "last_alert_at": (now - timedelta(hours=3)).isoformat(),
        }

        # Under a 6h initial backoff, 3h elapsed is not due yet.
        assert state.board_doctor_alert_due(
            legacy_counter, now=now, backoff_initial_hours=6.0,
        ) is False
        # Under the OLD 1h default, the SAME 3h elapsed already IS due —
        # proof the custom schedule, not the elapsed time, decided it.
        assert state.board_doctor_alert_due(legacy_counter, now=now) is True

    def test_a_fresh_counter_starts_its_backoff_clock_at_the_custom_initial_value(self) -> None:
        counter = state.next_board_doctor_counter(
            None, "ci_red", backoff_initial_hours=6.0,
        )
        assert counter["backoff_hours"] == 6.0

    def test_run_sweep_threads_config_knobs_into_sweep(self, monkeypatch) -> None:
        """#3889 review non-blocking: the above prove the PARAMETERS work —
        nothing proved :func:`coord.board_doctor.run_sweep` actually reads
        them off ``config.board_doctor`` and passes them down. Stub
        ``collect_rows``/``sweep`` (both module-level names `run_sweep`
        resolves fresh on every call, so monkeypatching the module wins)
        and assert the knobs the production entry point owns —
        ``log_retention_days``/``backoff_initial_hours``/
        ``backoff_cap_hours``/#3907's ``outcome_grace_hours`` plus the
        already-threaded ``capacity_check`` — arrive at `sweep` unchanged."""
        import coord.board_doctor as board_doctor_mod
        from coord.config import BoardDoctorConfig, Config

        captured: dict = {}
        sentinel_report = board_doctor_mod.SweepReport(sweep_id="sentinel-report")

        def _fake_sweep(rows, **kwargs):
            captured.update(kwargs)
            captured["rows"] = rows
            return sentinel_report

        monkeypatch.setattr(board_doctor_mod, "collect_rows", lambda *, config: [])
        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        cfg = Config(
            repos=[],
            machines=[],
            board_doctor=BoardDoctorConfig(
                log_retention_days=7,
                backoff_initial_hours=6.0,
                backoff_cap_hours=12.0,
                fixit_leg_budget=2,
                outcome_grace_hours=9.0,
            ),
        )

        result = board_doctor_mod.run_sweep(config=cfg, capacity_check=None)

        # #3945: `run_sweep` now returns the SAME report object `sweep()`
        # built, only stamping `rows_observed` onto it (no merged-partial
        # rows here, so `followthrough` stays empty) — no longer a bare
        # passthrough, hence identity rather than equality to a sentinel
        # string.
        assert result is sentinel_report
        assert result.rows_observed == 0
        assert result.followthrough == []
        assert captured["log_retention_days"] == 7
        assert captured["backoff_initial_hours"] == 6.0
        assert captured["backoff_cap_hours"] == 12.0
        assert captured["outcome_grace_hours"] == 9.0
        assert captured["capacity_check"] is None


class TestNoProgressAgeSeconds:
    """Direct unit coverage of `_no_progress_age_seconds`'s stall-nudge
    branch, including the edge the black-box `no_progress_rows` tests
    cannot reach: a malformed `stalled_for` value.
    """

    def test_unparseable_stalled_for_falls_back_to_launched_at(self) -> None:
        from coord.board_doctor import _no_progress_age_seconds

        entry = QueueEntry(
            repo="acme/widgets", issue=1, state="running", launched_at=100.0,
        )
        age = _no_progress_age_seconds(
            entry, now=500.0, stall_nudge={"stalled_for": "not-a-number"},
        )
        assert age == 400.0

    def test_stall_nudge_with_stalled_for_none_falls_back_to_launched_at(self) -> None:
        from coord.board_doctor import _no_progress_age_seconds

        entry = QueueEntry(
            repo="acme/widgets", issue=1, state="running", launched_at=100.0,
        )
        age = _no_progress_age_seconds(
            entry, now=500.0, stall_nudge={"stalled_for": None},
        )
        assert age == 400.0


class TestFreshStallNudge:
    """Direct unit coverage of `_fresh_stall_nudge`: the #3918 review's
    recency/launch bound on a notifier stall-nudge record, isolated from
    the rest of `no_progress_rows`'s plumbing.
    """

    def test_none_nudge_stays_none(self) -> None:
        from coord.board_doctor import _fresh_stall_nudge

        assert _fresh_stall_nudge(
            None, now=100.0, launched_at=0.0, ttl_seconds=60.0,
        ) is None

    def test_missing_at_is_rejected(self) -> None:
        from coord.board_doctor import _fresh_stall_nudge

        assert _fresh_stall_nudge(
            {"stalled_for": 5.0}, now=100.0, launched_at=0.0, ttl_seconds=60.0,
        ) is None

    def test_unparseable_at_is_rejected(self) -> None:
        from coord.board_doctor import _fresh_stall_nudge

        assert _fresh_stall_nudge(
            {"at": "not-a-number", "stalled_for": 5.0},
            now=100.0, launched_at=0.0, ttl_seconds=60.0,
        ) is None

    def test_at_before_launched_at_is_rejected(self) -> None:
        from coord.board_doctor import _fresh_stall_nudge

        assert _fresh_stall_nudge(
            {"at": 50.0, "stalled_for": 5.0},
            now=100.0, launched_at=60.0, ttl_seconds=60.0,
        ) is None

    def test_at_past_ttl_is_rejected(self) -> None:
        from coord.board_doctor import _fresh_stall_nudge

        assert _fresh_stall_nudge(
            {"at": 0.0, "stalled_for": 5.0},
            now=200.0, launched_at=None, ttl_seconds=60.0,
        ) is None

    def test_fresh_nudge_within_bounds_passes_through(self) -> None:
        from coord.board_doctor import _fresh_stall_nudge

        nudge = {"at": 90.0, "stalled_for": 5.0}
        assert _fresh_stall_nudge(
            nudge, now=100.0, launched_at=60.0, ttl_seconds=60.0,
        ) is nudge

    def test_no_launched_at_known_skips_the_launch_bound(self) -> None:
        from coord.board_doctor import _fresh_stall_nudge

        nudge = {"at": 90.0, "stalled_for": 5.0}
        assert _fresh_stall_nudge(
            nudge, now=100.0, launched_at=None, ttl_seconds=60.0,
        ) is nudge


class TestNoProgressRows:
    """#3888: classify every no-progress drive-queue row, not just the
    subset `block_log`'s episode walk and :func:`merge_queue_rows` already
    cover. Replays the 2026-11-05 incident's three shapes (quadraui#2035 —
    a frozen `blocked` dependent; #2038 — a `running` row whose PR merged
    by hand; #2047 — a `waiting` row whose prereqs had all landed with a
    free repo slot sitting open) so all three reach the sweep's output.
    """

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])

    def test_running_no_session_no_activity_is_classified(self) -> None:
        # quadraui#2038 shape.
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2038,
            state="running",
            session_name="drive-acme-widgets-2038",
            launched_at=0.0,
        )
        probe = _FakeProbe({"acme/widgets#2038": LiveState(pr_state="MERGED")})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        [row] = rows
        assert row.key == entry.key
        assert row.cause == queue_diagnose.CAUSE_PR_MERGED
        assert "running-no-session-no-activity" in row.evidence[-1]

    def test_foreign_running_row_is_not_classified_dead(self) -> None:
        # #3888 review: a `running` row launched on another host must never
        # be judged dead off this (local) tmux read alone — the quadraui
        # cross-host shape the blocking review finding named.
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2039,
            state="running",
            launch_host="otherhost",
            launched_at=0.0,
        )
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
            local_host="thishost",
        )

        assert rows == []
        assert probe.calls == []

    def test_running_live_but_idle_is_classified(self) -> None:
        # #3918 / quadraui#2160 shape: the tmux session IS alive (so the
        # dead-leg check never matches), but `coord drive`'s own stall
        # nudge reports no state change for well past the no-progress
        # threshold. Must still reach this sweep's output instead of
        # being silently invisible just because a live session exists.
        from coord.notifier.store import record_nudge

        record_nudge("acme/widgets", 2160, at=100_000.0, stalled_for=9_000.0)

        entry = QueueEntry(
            repo="acme/widgets",
            issue=2160,
            state="running",
            session_name="drive-acme-widgets-2160",
            launched_at=100_000.0,
        )
        probe = _FakeProbe({"acme/widgets#2160": LiveState()})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset({"drive-acme-widgets-2160"}),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        [row] = rows
        assert row.key == entry.key
        assert row.cause == queue_diagnose.CAUSE_UNKNOWN
        assert "running-live-no-state-change" in row.evidence[-1]
        assert "150m" in row.evidence[-1]

    def test_running_live_but_idle_with_active_work_is_not_classified(self) -> None:
        # #3918 review (blocking): the issue's own condition is a `running`
        # entry with "nothing active" — a stall nudge alone must not
        # override a live, non-terminal work-like assignment the board
        # still has recorded for this row. The ordinary case of a live
        # session making real progress carries `active_work=True` for
        # almost its entire run, so this guard is what keeps that case
        # from reading as idle just because a nudge happens to be on file
        # from an earlier, now-resolved stall.
        from coord.notifier.store import record_nudge

        record_nudge("acme/widgets", 2163, at=100_000.0, stalled_for=9_000.0)

        entry = QueueEntry(
            repo="acme/widgets",
            issue=2163,
            state="running",
            session_name="drive-acme-widgets-2163",
            launched_at=100_000.0,
        )
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset({"drive-acme-widgets-2163"}),
            board_view=BoardView(
                issues={"acme/widgets#2163": IssueFacts(active_work=True)},
            ),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert rows == []

    def test_running_live_but_idle_under_threshold_is_not_classified(self) -> None:
        # A stall nudge that hasn't aged past `no_progress_minutes` yet is
        # not a no-progress row — same grace window every other shape gets.
        from coord.notifier.store import record_nudge

        record_nudge("acme/widgets", 2161, at=100_000.0, stalled_for=60.0)

        entry = QueueEntry(
            repo="acme/widgets",
            issue=2161,
            state="running",
            session_name="drive-acme-widgets-2161",
            launched_at=100_000.0,
        )
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset({"drive-acme-widgets-2161"}),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert rows == []

    def test_running_live_with_no_stall_nudge_is_not_classified(self) -> None:
        # A live session with no published nudge at all is the ordinary
        # "making progress" case — never flagged from liveness alone.
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2162,
            state="running",
            session_name="drive-acme-widgets-2162",
            launched_at=100_000.0,
        )
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset({"drive-acme-widgets-2162"}),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert rows == []

    def test_running_live_but_idle_nudge_predating_launch_is_not_classified(self) -> None:
        # #3918 review: a nudge dated BEFORE this session's own
        # `launched_at` describes an earlier (possibly already-ended)
        # session for the same (repo, issue) — it must not be read as
        # evidence about the current one just because the key matches.
        from coord.notifier.store import record_nudge

        record_nudge("acme/widgets", 2164, at=50_000.0, stalled_for=9_000.0)

        entry = QueueEntry(
            repo="acme/widgets",
            issue=2164,
            state="running",
            session_name="drive-acme-widgets-2164",
            launched_at=100_000.0,
        )
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset({"drive-acme-widgets-2164"}),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert rows == []

    def test_running_live_but_idle_nudge_past_ttl_is_not_classified(self) -> None:
        # #3918 review: `load_state` applies no expiry of its own, so a
        # record that has outlived the notifier's own `NUDGE_TTL_SECS`
        # must not be read as live evidence either, even when it postdates
        # `launched_at`.
        from coord.notifier.store import NUDGE_TTL_SECS, record_nudge

        launched_at = 100_000.0
        nudge_at = launched_at + 10.0
        now = nudge_at + NUDGE_TTL_SECS + 1.0
        record_nudge("acme/widgets", 2165, at=nudge_at, stalled_for=9_000.0)

        entry = QueueEntry(
            repo="acme/widgets",
            issue=2165,
            state="running",
            session_name="drive-acme-widgets-2165",
            launched_at=launched_at,
        )
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset({"drive-acme-widgets-2165"}),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=now,
        )

        assert rows == []

    def test_blocked_row_with_no_episode_is_classified_unknown_and_alerts(self) -> None:
        # quadraui#2035 shape: no probe evidence at all survives to explain
        # it, so this must land on `unknown` rather than being dropped.
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2035,
            state="blocked",
            last_reason="pre-req acme/widgets#2000 is queued but blocked",
            reason_at=0.0,
        )
        probe = _FakeProbe({"acme/widgets#2035": LiveState()})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        [row] = rows
        assert row.key == entry.key
        assert row.cause == queue_diagnose.CAUSE_UNKNOWN
        assert row.confidence == queue_diagnose.CONFIDENCE_NONE
        assert "pre-req acme/widgets#2000 is queued but blocked" in row.evidence[-1]
        # #3888 review nit: a `blocked` row's evidence must not claim no
        # episode exists at all — one may well exist, just dropped for a
        # stored `unknown` cause.
        assert "dropped" in row.evidence[-1]

    def test_waiting_with_prereqs_landed_and_free_slot_is_classified(self) -> None:
        # quadraui#2047 shape.
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2047,
            state="waiting",
            after=("acme/widgets#2000",),
            reason_at=0.0,
        )
        probe = _FakeProbe({"acme/widgets#2047": LiveState()})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(issues={"acme/widgets#2000": IssueFacts(issue_state="closed")}),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        [row] = rows
        assert row.key == entry.key
        assert row.cause == queue_diagnose.CAUSE_UNKNOWN
        assert "waiting-ready-not-launched" in row.evidence[-1]

    def test_waiting_with_prereq_done_in_queue_but_not_yet_landed_on_board(self) -> None:
        # #3888 review (non-blocking): `_resolve_prereqs` itself (#2715)
        # treats a dep as satisfied on EITHER `facts.landed` OR the dep's
        # own drive-queue row already reading `STATE_DONE_LIKE` — the
        # `issues` cache backing `landed` can run minutes behind a merge
        # the queue performed itself. This dep's row is `done`, not yet
        # reflected as `landed` on the board.
        from coord.drive_queue import STATE_DONE

        dep = QueueEntry(repo="acme/widgets", issue=2000, state=STATE_DONE)
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2047,
            state="waiting",
            after=("acme/widgets#2000",),
            reason_at=0.0,
        )
        probe = _FakeProbe({"acme/widgets#2047": LiveState()})

        rows = no_progress_rows(
            [dep, entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert {row.key for row in rows} == {entry.key}

    def test_waiting_follows_a_live_prereq_truth_over_a_stale_blocked_dep_row(
        self,
    ) -> None:
        """#3936, vimcode#2140's shape replayed for the no-progress sweep:
        the dep's own drive-queue row still reads `blocked` (a latched
        conclusion — the OLD check here, `dep_states.get(dep) in
        STATE_DONE_LIKE`, would read this dep as unsatisfied forever) and
        the board's own issue cache has not caught up either (`facts.landed`
        is also `False`) — but a LIVE `EntryTruth` supplied for this dep via
        `prereq_truth` says `next_action=mark_done` (the dep's feature
        shipped upstream even though its row never got rewritten). The
        actor must follow the live truth, not either persisted/stale
        reading, and classify the row `waiting-ready-not-launched`."""
        from coord.entry_truth import EntryTruth, NEXT_ACTION_MARK_DONE

        dep = QueueEntry(repo="acme/widgets", issue=2000, state="blocked")
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2047,
            state="waiting",
            after=("acme/widgets#2000",),
            reason_at=0.0,
        )
        probe = _FakeProbe({"acme/widgets#2047": LiveState()})
        dep_truth = EntryTruth(
            repo_name="acme/widgets",
            issue_number=2000,
            next_action=NEXT_ACTION_MARK_DONE,
            next_action_reason="PR merged; issue should close",
        )

        rows = no_progress_rows(
            [dep, entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
            prereq_truth={"acme/widgets#2000": dep_truth},
        )

        [row] = [r for r in rows if r.key == entry.key]
        assert "waiting-ready-not-launched" in row.evidence[-1]

    def test_waiting_still_reads_a_stale_blocked_dep_as_unsatisfied_with_no_truth_supplied(
        self,
    ) -> None:
        """Same stale-`blocked` dep row as above, but with no `prereq_truth`
        supplied at all (today's default) — the pre-#3936 board/queue-state
        reasoning must still apply unchanged, so the row is NOT classified."""
        dep = QueueEntry(repo="acme/widgets", issue=2000, state="blocked")
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2047,
            state="waiting",
            after=("acme/widgets#2000",),
            reason_at=0.0,
        )
        probe = _FakeProbe({"acme/widgets#2047": LiveState()})

        rows = no_progress_rows(
            [dep, entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert entry.key not in {r.key for r in rows}

    def test_waiting_probe_failure_escalate_truth_falls_through_to_board_facts(
        self,
    ) -> None:
        """Review fix (#3936): a dep's live `EntryTruth` reading `escalate`
        with `escalate_probe_failure=True` (a transient `gh` read failure,
        `coord.entry_truth._derive_next_action`) is INCONCLUSIVE, exactly
        like :func:`coord.drive_queue._prereq_truth_verdict` treats it — not
        a confirmed "not landed". The dep's own board facts already read
        `merged`, so the edge must still release."""
        from coord.entry_truth import EntryTruth, NEXT_ACTION_ESCALATE

        dep = QueueEntry(repo="acme/widgets", issue=2000, state="running")
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2047,
            state="waiting",
            after=("acme/widgets#2000",),
            reason_at=0.0,
        )
        probe = _FakeProbe({"acme/widgets#2047": LiveState()})
        dep_truth = EntryTruth(
            repo_name="acme/widgets",
            issue_number=2000,
            next_action=NEXT_ACTION_ESCALATE,
            next_action_reason="could not confirm branch head",
            escalate_probe_failure=True,
        )

        rows = no_progress_rows(
            [dep, entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(issues={"acme/widgets#2000": IssueFacts(merged=True)}),
            probe=probe,
            config=self._config(),
            now=100_000.0,
            prereq_truth={"acme/widgets#2000": dep_truth},
        )

        [row] = [r for r in rows if r.key == entry.key]
        assert "waiting-ready-not-launched" in row.evidence[-1]

    def test_waiting_done_dep_row_outranks_a_non_mark_done_live_truth(self) -> None:
        """Review fix (#3936): a dep whose OWN drive-queue row already
        reads `done` this tick must not be shadowed by a live truth whose
        verdict is anything other than `mark_done` (e.g. `merge`, read off a
        slightly-behind PR state) — the same ordering
        :func:`coord.drive_queue._resolve_prereqs` enforces (#2715 before
        #3934's own truth check)."""
        from coord.drive_queue import STATE_DONE
        from coord.entry_truth import EntryTruth, NEXT_ACTION_MERGE

        dep = QueueEntry(repo="acme/widgets", issue=2000, state=STATE_DONE)
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2047,
            state="waiting",
            after=("acme/widgets#2000",),
            reason_at=0.0,
        )
        probe = _FakeProbe({"acme/widgets#2047": LiveState()})
        dep_truth = EntryTruth(
            repo_name="acme/widgets",
            issue_number=2000,
            next_action=NEXT_ACTION_MERGE,
            next_action_reason="PR is mergeable, not yet merged",
        )

        rows = no_progress_rows(
            [dep, entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
            prereq_truth={"acme/widgets#2000": dep_truth},
        )

        [row] = [r for r in rows if r.key == entry.key]
        assert "waiting-ready-not-launched" in row.evidence[-1]

    def test_all_three_2026_11_05_shapes_reach_one_sweep_output(self) -> None:
        # Three different repos — each shape's own fixture is independently
        # the ONLY row that could occupy its own repo's capacity, so a
        # free-slot check on one shape can never accidentally exclude
        # another. See `test_same_repo_2026_11_05_shapes_reach_one_sweep_
        # output` below for the actual incident shape, all in one repo.
        running = QueueEntry(
            repo="acme/widgets",
            issue=2038,
            state="running",
            session_name="drive-acme-widgets-2038",
            launched_at=0.0,
        )
        blocked = QueueEntry(
            repo="acme/sprockets",
            issue=2035,
            state="blocked",
            last_reason="pre-req acme/sprockets#2000 is queued but blocked",
            reason_at=0.0,
        )
        waiting = QueueEntry(
            repo="acme/gadgets",
            issue=2047,
            state="waiting",
            after=("acme/gadgets#2000",),
            reason_at=0.0,
        )
        probe = _FakeProbe(
            {
                "acme/widgets#2038": LiveState(),
                "acme/sprockets#2035": LiveState(),
                "acme/gadgets#2047": LiveState(),
            }
        )

        rows = no_progress_rows(
            [running, blocked, waiting],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(issues={"acme/gadgets#2000": IssueFacts(issue_state="closed")}),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert {row.key for row in rows} == {running.key, blocked.key, waiting.key}

    def test_same_repo_2026_11_05_shapes_reach_one_sweep_output(self) -> None:
        # #3888 review blocking finding: the real 2026-11-05 incident put
        # all three rows in ONE repo (`DEFAULT_MAX_PARALLEL_PER_REPO == 1`),
        # with the `running` row itself the phantom quadraui#2038 shape (PR
        # merged by hand). A raw `state == running` occupancy count would
        # keep counting that phantom row as occupying the repo's only slot
        # forever, permanently excluding the `waiting` row from
        # classification — reproducing the incident rather than replaying
        # it as a fixed regression test. Taking occupancy from
        # `compute_running_occupancy` (the scheduler's own verdict) instead
        # sees `facts.landed` on the phantom row and frees the slot.
        running = QueueEntry(
            repo="acme/widgets",
            issue=2038,
            state="running",
            session_name="drive-acme-widgets-2038",
            launched_at=0.0,
        )
        blocked = QueueEntry(
            repo="acme/widgets",
            issue=2035,
            state="blocked",
            last_reason="pre-req acme/widgets#2000 is queued but blocked",
            reason_at=0.0,
        )
        waiting = QueueEntry(
            repo="acme/widgets",
            issue=2047,
            state="waiting",
            after=("acme/widgets#2000",),
            reason_at=0.0,
        )
        probe = _FakeProbe(
            {
                "acme/widgets#2038": LiveState(pr_state="MERGED"),
                "acme/widgets#2035": LiveState(),
                "acme/widgets#2047": LiveState(),
            }
        )

        rows = no_progress_rows(
            [running, blocked, waiting],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(
                issues={
                    # The phantom `running` row's own key reads `landed`
                    # (merged by hand) — this is what frees its repo slot.
                    "acme/widgets#2038": IssueFacts(issue_state="closed"),
                    "acme/widgets#2000": IssueFacts(issue_state="closed"),
                }
            ),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert {row.key for row in rows} == {running.key, blocked.key, waiting.key}

    def test_row_inside_the_no_progress_window_is_not_classified(self) -> None:
        entry = QueueEntry(repo="acme/widgets", issue=2036, state="blocked", reason_at=99_000.0)
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert rows == []
        assert probe.calls == []

    def test_already_covered_key_is_skipped(self) -> None:
        entry = QueueEntry(repo="acme/widgets", issue=2037, state="blocked", reason_at=0.0)
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset({entry.key}),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert rows == []
        assert probe.calls == []

    def test_waiting_row_with_unlanded_prereq_is_not_classified(self) -> None:
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2048,
            state="waiting",
            after=("acme/widgets#2000",),
            reason_at=0.0,
        )
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(issues={"acme/widgets#2000": IssueFacts(issue_state="open")}),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert rows == []
        assert probe.calls == []

    def test_waiting_row_with_no_free_repo_slot_is_not_classified(self) -> None:
        # Occupies the repo's only slot (default ceiling 1), but recently
        # enough itself (``launched_at`` 100s old) that it is not, on its
        # own, a no-progress row this pass would also report.
        running_entry = QueueEntry(
            repo="acme/widgets", issue=2049, state="running", launched_at=99_900.0,
        )
        waiting_entry = QueueEntry(
            repo="acme/widgets", issue=2050, state="waiting", after=(), reason_at=0.0,
        )
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [running_entry, waiting_entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert rows == []
        assert probe.calls == []

    def test_running_row_with_live_session_is_not_classified(self) -> None:
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2051,
            state="running",
            session_name="drive-acme-widgets-2051",
            launched_at=0.0,
        )
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset({"drive-acme-widgets-2051"}),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert rows == []
        assert probe.calls == []

    def test_running_row_with_active_assignment_is_not_classified(self) -> None:
        entry = QueueEntry(repo="acme/widgets", issue=2052, state="running", launched_at=0.0)
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(issues={entry.key: IssueFacts(active_work=True)}),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert rows == []
        assert probe.calls == []

    def test_a_probe_failure_still_classifies_unknown_instead_of_dropping(self) -> None:
        entry = QueueEntry(repo="acme/widgets", issue=2053, state="blocked", reason_at=0.0)
        probe = _FakeProbe({"acme/widgets#2053": RuntimeError("gh timed out")})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        [row] = rows
        assert row.cause == queue_diagnose.CAUSE_UNKNOWN

    def test_probe_budget_exhaustion_still_classifies_unknown_not_dropped(self) -> None:
        # #3888 review nit: once the per-sweep probe cap is spent, a
        # further matching row must still be returned (never silently
        # dropped) — just unprobed, as `unknown`, for the next sweep to
        # pick up.
        from coord.board_doctor import _NO_PROGRESS_PROBE_CAP

        entries = [
            QueueEntry(
                repo="acme/widgets", issue=3000 + i, state="blocked", reason_at=0.0,
            )
            for i in range(_NO_PROGRESS_PROBE_CAP + 1)
        ]
        probe = _FakeProbe(
            {e.key: LiveState() for e in entries}
        )

        rows = no_progress_rows(
            entries,
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )

        assert len(rows) == len(entries)
        assert len(probe.calls) == _NO_PROGRESS_PROBE_CAP
        unprobed = [row for row in rows if row.key not in probe.calls]
        assert len(unprobed) == 1
        assert unprobed[0].cause == queue_diagnose.CAUSE_UNKNOWN

    def test_no_progress_blocked_row_is_reclassified_as_ceiling_blocked(self) -> None:
        # #3888 review blocking finding: `collect_rows` must run the SAME
        # #2972 fix-round-ceiling reclassifier over a no-progress row that
        # it already runs over an episode-sourced row. This composes the
        # two pure building blocks the way the fixed `collect_rows` now
        # orders them, standing in for that (otherwise untestable, fully
        # impure) wiring.
        _seed_ceiling_blocked_entry("acme/widgets", 2972)
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2972,
            state="blocked",
            last_reason="giving up after 2 fix rounds (#2972)",
            reason_at=0.0,
        )
        live = LiveState(
            pr_number=1,
            pr_state="OPEN",
            mergeable=True,
            checks=(queue_diagnose.CheckReading("test", "success"),),
            gate_ready=True,
            agent_reachable=True,
        )
        probe = _FakeProbe({"acme/widgets#2972": live})

        rows = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=self._config(),
            now=100_000.0,
        )
        [row] = rows
        assert row.cause == queue_diagnose.CAUSE_NOTHING_BLOCKING
        assert row.fresh is True

        [reclassified] = _reclassify_ceiling_blocked(rows)
        assert reclassified.cause == CAUSE_CEILING_BLOCKED_MERGEABLE

    def test_repo_ceiling_honours_systemd_max_parallel_per_repo_override(self) -> None:
        # A `--max-parallel-per-repo` baked into the daemon host's
        # installed systemd unit outranks `coordinator.yml` for the REAL
        # tick (`resolve_max_parallel_per_repo`'s own contract) —
        # `_repo_parallel_ceiling` must read the same override, not only
        # `coordinator.yml`, so a fleet running a lower systemd override
        # never has the doctor compute a HIGHER ceiling than the tick ever
        # enforces.
        from coord.board_doctor import _repo_parallel_ceiling

        config = self._config()
        config.pipeline.max_parallel_per_repo = 5

        # No systemd override known (default posture, e.g. a non-daemon
        # host): `coordinator.yml`'s own value wins, same as #3888.
        assert _repo_parallel_ceiling(
            "acme/widgets", config=config, systemd_flags={}
        ) == 5
        # The daemon host's installed unit hardcodes a lower ceiling: that
        # number must win, exactly like `resolve_concurrency_report` (the
        # SAME resolution the real tick uses) already honours.
        assert _repo_parallel_ceiling(
            "acme/widgets",
            config=config,
            systemd_flags={"max_parallel_per_repo": 2},
        ) == 2

    def test_systemd_flags_read_sees_a_dropin_override(self, tmp_path) -> None:
        # The packaged `coord-drive-queue.service` deliberately omits
        # `--max-parallel-per-repo` from its own `ExecStart=` line — a host
        # that carries that flag at all does so via a
        # `coord-drive-queue.service.d/*.conf` drop-in, systemd's own
        # mechanism for overriding one unit without copying its whole
        # `ExecStart=`. A reader that only opens the main unit file can
        # never see that value.
        from coord.drive_queue import read_systemd_max_parallel_flags

        unit_path = tmp_path / "coord-drive-queue.service"
        unit_path.write_text(
            "[Service]\n"
            "ExecStart=/h/.coord-venv/bin/coord drive-queue tick --config x\n"
        )
        dropin_dir = tmp_path / "coord-drive-queue.service.d"
        dropin_dir.mkdir()
        (dropin_dir / "override.conf").write_text(
            "[Service]\n"
            "ExecStart=\n"
            "ExecStart=/h/.coord-venv/bin/coord drive-queue tick --config x "
            "--max-parallel-per-repo 2\n"
        )

        assert read_systemd_max_parallel_flags(unit_path) == {
            "max_parallel_per_repo": 2
        }

    def test_systemd_flags_read_ignores_dropin_without_main_unit(self, tmp_path) -> None:
        # A drop-in with no unit to override means nothing to systemd
        # either — this must read as "no override known" (`{}`), the same
        # as an absent unit today, never crash or invent a flag.
        from coord.drive_queue import read_systemd_max_parallel_flags

        unit_path = tmp_path / "coord-drive-queue.service"
        dropin_dir = tmp_path / "coord-drive-queue.service.d"
        dropin_dir.mkdir()
        (dropin_dir / "override.conf").write_text(
            "[Service]\nExecStart=/x --max-parallel-per-repo 2\n"
        )

        assert read_systemd_max_parallel_flags(unit_path) == {}

    def _systemd_override_fixture(self):
        """The shared N(=ceiling) `running` + aged-out `waiting` fixture
        both systemd-override tests below replay — one `running` row
        launched on a FOREIGN host, plus a `waiting` row whose `after=`
        deps have all landed. Returns ``(config, entries, board_view,
        live_sessions, probe)`` so each test only has to vary the
        ``systemd_flags`` it passes into :func:`no_progress_rows`.
        """
        config = self._config()
        config.pipeline.max_parallel_per_repo = 5
        # `ConcurrencyConfig.max_workers` defaults to 2 — raised here so
        # the FLEET-wide gate this fixture is not exercising never binds
        # first and masks the repo-ceiling behaviour both tests below are
        # actually checking.
        config.concurrency.max_workers = 10

        running_local = QueueEntry(
            repo="acme/widgets",
            issue=2137,
            state="running",
            session_name="drive-acme-widgets-2137",
            launched_at=0.0,
        )
        running_foreign = QueueEntry(
            repo="acme/widgets",
            issue=2138,
            state="running",
            launch_host="otherhost",
            launched_at=0.0,
        )
        waiting = QueueEntry(
            repo="acme/widgets",
            issue=2139,
            state="waiting",
            after=("acme/widgets#2000",),
            reason_at=0.0,
        )
        board_view = BoardView(
            issues={"acme/widgets#2000": IssueFacts(issue_state="closed")},
            # `BoardView.live_sessions` keys on `repo#issue`, the SAME
            # occupancy verdict `_reconcile_running` reads — distinct from
            # the top-level `live_sessions` collection below (local tmux
            # session NAMES, used only by the `running` no-progress
            # shape's own liveness check).
            live_sessions=frozenset({running_local.key}),
        )
        return (
            config,
            [running_local, running_foreign, waiting],
            board_view,
            frozenset({"drive-acme-widgets-2137"}),
            _FakeProbe({}),
        )

    def test_waiting_row_deferred_by_systemd_override_is_not_classified(self) -> None:
        # Regression: the repo's effective ceiling is the daemon host's
        # systemd-unit override (2), lower than `coordinator.yml`'s
        # `pipeline.max_parallel_per_repo` (5) — the exact
        # 2026-11-07T18:26Z quadraui#2137-et-al. shape: the tick's own
        # capacity read (2/2, deferring) must be the SAME number the
        # doctor reads, so this produces ZERO no-progress rows and ZERO
        # escalations for the repo, never `waiting-ready-not-launched`.
        config, entries, board_view, live_sessions, probe = self._systemd_override_fixture()

        rows = no_progress_rows(
            entries,
            covered_keys=frozenset(),
            live_sessions=live_sessions,
            board_view=board_view,
            probe=probe,
            config=config,
            now=100_000.0,
            local_host="thishost",
            systemd_flags={"max_parallel_per_repo": 2},
        )

        assert rows == []
        assert probe.calls == []

    def test_waiting_row_without_override_still_classifies_at_ceiling_five(self) -> None:
        # Companion to the regression above: the IDENTICAL fixture (2
        # `running` rows, ceiling-eligible `waiting` row) with NO systemd
        # override known. `coordinator.yml`'s own ceiling (5) then has
        # room for the repo's 2 occupied slots, so the row IS classified —
        # proving the override test above passes BECAUSE of the override,
        # not because this fixture was never classifiable at all.
        config, entries, board_view, live_sessions, probe = self._systemd_override_fixture()

        rows = no_progress_rows(
            entries,
            covered_keys=frozenset(),
            live_sessions=live_sessions,
            board_view=board_view,
            probe=probe,
            config=config,
            now=100_000.0,
            local_host="thishost",
            systemd_flags={},
        )

        [row] = rows
        assert row.key == "acme/widgets#2139"
        assert "waiting-ready-not-launched" in row.evidence[-1]

    def test_waiting_row_deferred_by_fleet_capacity_is_not_classified(self) -> None:
        # A `waiting` row with room under its OWN repo's ceiling must
        # still not be classified no-progress while the FLEET-wide
        # `--max-parallel` ceiling is full — the identical "queue working
        # as intended" shape as the repo-ceiling case above, one level up.
        # `plan_tick`'s own global early return only refreshes a `waiting`
        # row's prereq text (`counted=False`) and never writes a capacity
        # reason, so a row deferred only at this level reads a
        # `last_reason` that names no capacity at all.
        config = Config(
            repos=[
                Repo(name="acme/widgets", github="acme/widgets", max_parallel=3),
                Repo(name="acme/other", github="acme/other", max_parallel=3),
            ],
            machines=[],
        )
        config.pipeline.max_parallel = 2

        running_a = QueueEntry(
            repo="acme/other", issue=3001, state="running",
            session_name="drive-acme-other-3001", launched_at=0.0,
        )
        running_b = QueueEntry(
            repo="acme/other", issue=3002, state="running",
            session_name="drive-acme-other-3002", launched_at=0.0,
        )
        waiting = QueueEntry(
            repo="acme/widgets",
            issue=3003,
            state="waiting",
            after=("acme/widgets#2000",),
            reason_at=0.0,
        )
        probe = _FakeProbe({})

        rows = no_progress_rows(
            [running_a, running_b, waiting],
            covered_keys=frozenset(),
            live_sessions=frozenset(
                {"drive-acme-other-3001", "drive-acme-other-3002"}
            ),
            board_view=BoardView(
                issues={"acme/widgets#2000": IssueFacts(issue_state="closed")},
                live_sessions=frozenset({running_a.key, running_b.key}),
            ),
            probe=probe,
            config=config,
            now=100_000.0,
            local_host="thishost",
        )

        assert rows == []
        assert probe.calls == []


class TestIntegrationRedClassification:
    """#3882: a `ci-red` row whose own branch Test verdict already read
    green must classify as `integration-red` — the merged-tree-only
    failure shape (quadraui#2028) a fix leg built from the branch alone
    can never reproduce. A row whose branch Test verdict is ALSO red (or
    simply unread) must stay plain `ci-red`: collapsing an unread verdict
    into "integration" would manufacture a confidently-wrong cause out of
    a probe gap."""

    @staticmethod
    def _entry() -> QueueEntry:
        from coord.drive_queue import STATE_BLOCKED

        return QueueEntry(
            repo="acme/widgets", issue=2028, state=STATE_BLOCKED, attempts=1,
            last_reason="checks failed: build (failure)",
        )

    def test_ci_red_with_green_branch_test_is_integration_red(self) -> None:
        from coord.queue_diagnose import CheckReading

        live = LiveState(
            checks=(CheckReading(name="build", conclusion="failure"),),
            branch_test_state="passed",
        )
        diagnosis = queue_diagnose.diagnose(self._entry(), live)
        assert diagnosis.cause == queue_diagnose.CAUSE_INTEGRATION_RED

    def test_ci_red_with_red_branch_test_stays_plain_ci_red(self) -> None:
        from coord.queue_diagnose import CheckReading

        live = LiveState(
            checks=(CheckReading(name="build", conclusion="failure"),),
            branch_test_state="failed",
        )
        diagnosis = queue_diagnose.diagnose(self._entry(), live)
        assert diagnosis.cause == queue_diagnose.CAUSE_CI_RED
        # The branch Test reading is visible in the record even though it
        # wasn't decisive — an operator reading a `ci-red` diagnosis can see
        # why it did NOT come back `integration-red`.
        assert any(
            "coord gates (test decision): branch Test verdict reads 'failed'" in line
            for line in diagnosis.evidence
        )

    def test_ci_red_with_unread_branch_test_stays_plain_ci_red(self) -> None:
        from coord.queue_diagnose import CheckReading

        live = LiveState(
            checks=(CheckReading(name="build", conclusion="failure"),),
            branch_test_state=None,
        )
        diagnosis = queue_diagnose.diagnose(self._entry(), live)
        assert diagnosis.cause == queue_diagnose.CAUSE_CI_RED

    def test_ci_red_with_skipped_branch_test_stays_plain_ci_red(self) -> None:
        """A `skipped` Test verdict is a structural claim about the SHAPE
        of the diff ("nothing to smoke-test"), never a claim the code
        behaved correctly at this SHA — there is no confirmed green half
        to split the CI failure away from, so this must NOT read as
        `integration-red`. A `baseline_red`-confirmed skip in particular
        means the BASE is what's broken; relabeling it `integration-red`
        would steer it away from `coord.board_doctor.CAUSE_BASELINE_RED`,
        the cause that actually names that shape."""
        from coord.queue_diagnose import CheckReading

        live = LiveState(
            checks=(CheckReading(name="build", conclusion="failure"),),
            branch_test_state="skipped",
        )
        diagnosis = queue_diagnose.diagnose(self._entry(), live)
        assert diagnosis.cause == queue_diagnose.CAUSE_CI_RED


class TestIntegrationRedRowReachesTheInvestigateTier:
    """End-to-end through the real adapters, the same shape as
    `TestNeverDispatchedRowReachesTheSweep` — load-bearing evidence the
    cause is actually wired to the `drive_queue_requeue`-style fixit-leg
    auto-dispatcher via the real `policy_tier_of`, not a tautology."""

    def test_an_integration_red_row_is_classified_and_investigated(self) -> None:
        from coord.board_doctor_policy import policy_tier_of
        from coord.drive_queue import STATE_BLOCKED
        from coord.queue_diagnose import CheckReading

        entry = QueueEntry(
            repo="acme/widgets", issue=2028, state=STATE_BLOCKED, attempts=1,
            last_reason="checks failed: build (failure)",
        )
        episode = {
            "key": entry.key, "state": STATE_BLOCKED, "diagnoses": 0,
            "diagnosed_cause": "",
        }

        class _Probe:
            def probe(self, entry_):
                return LiveState(
                    checks=(CheckReading(name="build", conclusion="failure"),),
                    branch_test_state="passed",
                )

        diagnoses = queue_diagnose.run_pass([entry], [episode], probe=_Probe())
        rows = drive_queue_rows(diagnoses)

        [row] = rows
        assert row.key == entry.key
        assert row.cause == queue_diagnose.CAUSE_INTEGRATION_RED

        auto = _Recorder()
        alert = _Recorder()
        sweep(
            rows,
            tier_of=policy_tier_of,
            auto_dispatchers={queue_diagnose.CAUSE_INTEGRATION_RED: auto},
            alert_dispatcher=alert,
        )
        assert auto.count == 1
        assert alert.count == 0


class TestLiveBaseCiOverridesStaleSuppression(TestBaseWorkflowCancelledOnlyRerun):
    """#4561 (quadraui#4103/PR#4161): `collect_rows` re-checks the base
    branch's CURRENT live CI every sweep before trusting a persisted
    baseline-red streak — a base that recovered hours ago must not keep
    suppressing a row forever. Reuses the parent class's CI/board/branch
    mocking helpers, which exercise the identical live-probe wiring."""

    def _entries_and_episodes(
        self, *, cause: str, evidence: tuple[str, ...] = (),
    ) -> tuple[list[QueueEntry], list[dict]]:
        entries = [QueueEntry(repo="quadraui", issue=4026, state=STATE_BLOCKED, attempts=3)]
        episodes = [{
            "key": "quadraui#4026",
            "state": STATE_BLOCKED,
            "diagnosed_cause": cause,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
            "diagnosis_evidence": evidence,
            "resolved": False,
            "diagnoses": 1,
        }]
        return entries, episodes

    def _wire_common_mocks(
        self, monkeypatch, *, entries, episodes, board, ci_store,
    ) -> None:
        import coord.board_doctor as board_doctor_mod
        from coord import ci_store as ci_store_mod

        monkeypatch.setattr(board_doctor_mod, "merge_queue_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "merged_partial_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "no_progress_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "smoke_no_verdict_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "stranded_prereq_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "branch_merged_guard_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "config_drift_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod.queue_diagnose, "run_pass", lambda *a, **k: [])
        monkeypatch.setattr("coord.block_log.episodes", lambda *a, **k: episodes)
        monkeypatch.setattr("coord.block_log.read_events", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_view_with_retry",
            lambda: (_ for _ in ()).throw(RuntimeError("no board view in this test")),
        )
        monkeypatch.setattr("coord.commands.drive_queue._local_host_id", lambda: "host")
        monkeypatch.setattr("coord.drive.list_drive_sessions", lambda: [])
        monkeypatch.setattr(
            "coord.health.aggregate.local_fleet_health_block", lambda *a, **k: {},
        )
        monkeypatch.setattr("coord.merge_queue.load_queue", lambda: [])
        monkeypatch.setattr("coord.state.build_board", lambda: board)
        monkeypatch.setattr(
            "coord.state.list_drive_queue", lambda: [e.__dict__ for e in entries],
        )
        monkeypatch.setattr("coord.drive_queue.entries_from_rows", lambda rows: entries)
        monkeypatch.setattr("coord.drive_queue.read_systemd_max_parallel_flags", lambda: {})
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: False,
        )
        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: ci_store)

    def test_a_base_confirmed_green_right_now_withdraws_the_suppression(
        self, monkeypatch,
    ) -> None:
        """Acceptance #1: row with red PR checks, base CI green at its
        latest run (the prior red base run is now superseded) — the
        doctor withdraws the suppression entirely rather than folding it
        into `action="suppressed-baseline-red"`, leaving it free to reach
        the ordinary CI-fix dispatch path (already wired/tested
        separately for `CAUSE_INTEGRATION_RED`, see
        `TestIntegrationRedRowReachesTheInvestigateTier`)."""
        import coord.board_doctor as board_doctor_mod

        entries, episodes = self._entries_and_episodes(
            cause=queue_diagnose.CAUSE_INTEGRATION_RED,
            evidence=("gh pr checks: failing — fold_cost_a, fold_cost_b",),
        )
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)
        rerun_calls: list[tuple[str, str, str]] = []
        # The base's CURRENT latest push-triggered run is green — the
        # persisted streak is about an OLDER, now-superseded red run.
        green_run = self._run(conclusion="success", created_at=99.0)
        ci = self._fake_ci(runs=[green_run], jobs_by_run={}, rerun_calls=rerun_calls)
        self._wire_common_mocks(
            monkeypatch, entries=entries, episodes=episodes, board=board, ci_store=ci,
        )
        monkeypatch.setattr("coord.state.baseline_red_merge_blocked", lambda *a, **k: True)
        monkeypatch.setattr("coord.state.baseline_red_streaks", lambda: {"quadraui": 5})
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)

        rows = board_doctor_mod.collect_rows(config=self._config())

        row = next(r for r in rows if r.key == "quadraui#4026")
        assert row.suppressed is False
        assert rerun_calls == []

        # #4561 review (non-blocking #3): drive the withdrawn row through
        # the real `sweep`/`policy_tier_of` pair too — not just check
        # `suppressed is False` and lean on a separate test class's proof
        # that an unsuppressed `CAUSE_INTEGRATION_RED` row dispatches.
        # This is the acceptance criterion's own wording: "the doctor
        # dispatches a CI-fix, not suppressed-baseline-red".
        from coord.board_doctor_policy import policy_tier_of

        auto = _Recorder()
        alert = _Recorder()
        report = sweep(
            rows,
            tier_of=policy_tier_of,
            auto_dispatchers={queue_diagnose.CAUSE_INTEGRATION_RED: auto},
            alert_dispatcher=alert,
        )
        row_decision = next(d for d in report.decisions if d.key == "quadraui#4026")
        assert row_decision.action != "suppressed-baseline-red"
        assert auto.count == 1
        assert auto.calls[0].key == "quadraui#4026"

    def test_a_base_still_red_on_the_same_checks_keeps_the_suppression(
        self, monkeypatch,
    ) -> None:
        """Contrast case: the base's live CI is STILL genuinely red, on
        the SAME job name this row's own PR checks are failing on —
        suppression holds, and the row's evidence gains the live
        base-run marker `sweep`'s own per-row escalation tracking
        (#4561) reads back."""
        import coord.board_doctor as board_doctor_mod

        entries, episodes = self._entries_and_episodes(
            cause=queue_diagnose.CAUSE_INTEGRATION_RED,
            evidence=("gh pr checks: failing — fold_cost_a",),
        )
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)
        rerun_calls: list[tuple[str, str, str]] = []
        red_run = self._run(conclusion="failure", created_at=99.0)
        jobs = [self._job("fold_cost_a", "failure", "1")]
        ci = self._fake_ci(
            runs=[red_run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls,
        )
        self._wire_common_mocks(
            monkeypatch, entries=entries, episodes=episodes, board=board, ci_store=ci,
        )
        monkeypatch.setattr("coord.state.baseline_red_merge_blocked", lambda *a, **k: True)
        monkeypatch.setattr("coord.state.baseline_red_streaks", lambda: {"quadraui": 5})
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)

        rows = board_doctor_mod.collect_rows(config=self._config())

        row = next(r for r in rows if r.key == "quadraui#4026")
        assert row.suppressed is True
        assert any(e.startswith("base_red_run: ") for e in row.evidence)
        assert any(r.queue == "baseline-red" for r in rows)

    def test_a_comma_containing_job_name_still_matches_whole(
        self, monkeypatch,
    ) -> None:
        """#4561 blocking review: a real check name can itself contain a
        comma (quadraui's macOS job is literally ``macos (build, test,
        clippy)``). The row's own evidence and the base's live-red job
        name are the SAME comma-containing name on both sides — this
        must still read as "explained by the base" (suppression holds),
        not get shredded by a naive split on ``","`` into fragments that
        then fail to match the base's own (unsplit) job name at all."""
        import coord.board_doctor as board_doctor_mod

        entries, episodes = self._entries_and_episodes(
            cause=queue_diagnose.CAUSE_INTEGRATION_RED,
            evidence=("gh pr checks: failing — macos (build, test, clippy)",),
        )
        board = self._board_with_red_streak(test_base_sha=self.BASE_SHA)
        rerun_calls: list[tuple[str, str, str]] = []
        red_run = self._run(conclusion="failure", created_at=99.0)
        jobs = [self._job("macos (build, test, clippy)", "failure", "1")]
        ci = self._fake_ci(
            runs=[red_run], jobs_by_run={"100": jobs}, rerun_calls=rerun_calls,
        )
        self._wire_common_mocks(
            monkeypatch, entries=entries, episodes=episodes, board=board, ci_store=ci,
        )
        monkeypatch.setattr("coord.state.baseline_red_merge_blocked", lambda *a, **k: True)
        monkeypatch.setattr("coord.state.baseline_red_streaks", lambda: {"quadraui": 5})
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)

        rows = board_doctor_mod.collect_rows(config=self._config())

        row = next(r for r in rows if r.key == "quadraui#4026")
        assert row.suppressed is True
        assert any(e.startswith("base_red_run: ") for e in row.evidence)
        assert any(r.queue == "baseline-red" for r in rows)


class TestCurrentBaseCiVerdict(TestBaseWorkflowCancelledOnlyRerun):
    """#4561 blocking review: `current_base_ci_verdict` must never read
    green from a still-running newest push — it has to pick the latest
    COMPLETED run per workflow, not simply the latest run by timestamp.
    Reuses the parent class's `_run`/`_job`/`_fake_ci`/`_config`/
    `_mock_branch_sha` helpers."""

    def test_an_in_progress_newest_run_never_masks_an_older_red_run(
        self, monkeypatch,
    ) -> None:
        """The newest push on the workflow is still running
        (``status="in_progress"``, ``conclusion=None`` because it has not
        finished, not because it passed); an OLDER, already-completed run
        on the SAME workflow is genuinely red. The verdict must read RED
        off the older completed run rather than GREEN off the in-flight
        one's missing conclusion."""
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import BASE_CI_VERDICT_RED, current_base_ci_verdict
        from coord.ci_store import RunSummary

        in_progress = RunSummary(
            run_id="200", name="macOS", status="in_progress", conclusion=None,
            event="push", branch="develop", url="", created_at=200.0,
        )
        old_red = self._run(run_id="100", name="macOS", conclusion="failure", created_at=100.0)
        jobs = [self._job("macos (build, test, clippy)", "failure", "1")]
        ci = self._fake_ci(
            runs=[in_progress, old_red], jobs_by_run={"100": jobs}, rerun_calls=[],
        )
        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: ci)
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)

        verdict, red_names, head_sha = current_base_ci_verdict("quadraui", self._config())

        assert verdict == BASE_CI_VERDICT_RED
        assert "macos (build, test, clippy)" in red_names
        assert head_sha == self.BASE_SHA

    def test_a_workflow_with_only_unfinished_runs_reads_unknown_not_green(
        self, monkeypatch,
    ) -> None:
        """No completed run at all exists for the workflow yet — there is
        no evidence to read, so this must never default to GREEN just
        because nothing has failed YET."""
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import BASE_CI_VERDICT_UNKNOWN, current_base_ci_verdict
        from coord.ci_store import RunSummary

        in_progress = RunSummary(
            run_id="200", name="macOS", status="in_progress", conclusion=None,
            event="push", branch="develop", url="", created_at=200.0,
        )
        ci = self._fake_ci(runs=[in_progress], jobs_by_run={}, rerun_calls=[])
        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: ci)
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)

        verdict, red_names, head_sha = current_base_ci_verdict("quadraui", self._config())

        assert verdict == BASE_CI_VERDICT_UNKNOWN
        assert red_names == frozenset()

    def test_every_workflow_green_on_its_latest_completed_run_reads_green(
        self, monkeypatch,
    ) -> None:
        """Contrast: every distinct workflow's latest COMPLETED run is
        green — the ordinary, unambiguous green case still reads green."""
        from coord import ci_store as ci_store_mod
        from coord.board_doctor_policy import BASE_CI_VERDICT_GREEN, current_base_ci_verdict

        macos_run = self._run(run_id="100", name="macOS", conclusion="success", created_at=100.0)
        linux_run = self._run(run_id="101", name="linux", conclusion="success", created_at=100.0)
        ci = self._fake_ci(
            runs=[macos_run, linux_run], jobs_by_run={}, rerun_calls=[],
        )
        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: ci)
        self._mock_branch_sha(monkeypatch, self.BASE_SHA)

        verdict, red_names, head_sha = current_base_ci_verdict("quadraui", self._config())

        assert verdict == BASE_CI_VERDICT_GREEN
        assert red_names == frozenset()


class TestSuppressedRowEscalatesAfterSustainedLiveRedConfirmation:
    """#4561 acceptance #2: a row `_suppress_if_blocked` stamped with a
    live, THIS-sweep confirmation that the base is still red on (some
    of) this row's own failing checks keeps ``suppressed=True`` (no
    C2/C3 dispatch — the collapsed repo-wide alert still covers the
    tier/auto decision) but, unlike a plain #3761 suppression, escalates
    ONE targeted push once that holds for more than
    ``coord.board_doctor.BASELINE_RED_SUPPRESSION_ESCALATE_AFTER``
    consecutive sweeps on an UNCHANGED failing-check signature."""

    @staticmethod
    def _suppressed_row() -> StuckRow:
        return replace(
            _row("acme/widgets#4103", queue_diagnose.CAUSE_INTEGRATION_RED),
            suppressed=True,
            evidence=(
                "gh pr checks: failing — fold_cost_a, fold_cost_b",
                "base_red_run: acme/widgets@deadbeefcafe0123456789 — "
                "failing: fold_cost_a, fold_cost_b",
            ),
        )

    def test_holds_silently_for_the_first_n_sweeps(self) -> None:
        from coord.board_doctor import BASELINE_RED_SUPPRESSION_ESCALATE_AFTER

        alert = _Recorder()
        row = self._suppressed_row()
        report = None
        for _ in range(BASELINE_RED_SUPPRESSION_ESCALATE_AFTER):
            report = sweep([row], tier_of=_always(TIER_ALERT), alert_dispatcher=alert)

        assert alert.count == 0
        [decision] = report.decisions
        assert decision.action == "suppressed-baseline-red"
        assert decision.escalated is False

    def test_escalates_once_past_the_sweep_budget_and_then_backs_off(self) -> None:
        from coord.board_doctor import BASELINE_RED_SUPPRESSION_ESCALATE_AFTER

        alert = _Recorder()
        row = self._suppressed_row()
        report = None
        for _ in range(BASELINE_RED_SUPPRESSION_ESCALATE_AFTER + 1):
            report = sweep([row], tier_of=_always(TIER_ALERT), alert_dispatcher=alert)

        assert alert.count == 1
        [decision] = report.decisions
        assert decision.action == "suppressed-baseline-red-escalated"
        assert decision.escalated is True
        # The delivered push gets the row's OWN evidence — the failing
        # checks and the base run this sweep believes is red — never a
        # generic "something somewhere is suppressed" text.
        assert alert.calls[0].key == row.key
        assert any(e.startswith("base_red_run: ") for e in alert.calls[0].evidence)

        # One more sweep on the exact same signature does not re-alert
        # immediately — the same exponential-backoff contract every
        # other alert-tier row in this module already gets.
        report = sweep([row], tier_of=_always(TIER_ALERT), alert_dispatcher=alert)
        assert alert.count == 1
        [decision] = report.decisions
        assert decision.action == "suppressed-baseline-red"
        assert decision.escalated is True

    def test_a_changed_failing_check_signature_resets_the_count(self) -> None:
        from coord.board_doctor import BASELINE_RED_SUPPRESSION_ESCALATE_AFTER

        alert = _Recorder()
        row = self._suppressed_row()
        for _ in range(BASELINE_RED_SUPPRESSION_ESCALATE_AFTER):
            sweep([row], tier_of=_always(TIER_ALERT), alert_dispatcher=alert)

        different_row = replace(
            row,
            evidence=(
                "gh pr checks: failing — a_totally_different_check",
                "base_red_run: acme/widgets@cafebabef00d0123456789 — "
                "failing: a_totally_different_check",
            ),
        )
        report = sweep([different_row], tier_of=_always(TIER_ALERT), alert_dispatcher=alert)

        assert alert.count == 0
        [decision] = report.decisions
        assert decision.count == 1
        assert decision.escalated is False

    def test_a_moved_base_commit_on_the_same_failing_names_keeps_accumulating(
        self,
    ) -> None:
        """#4561 non-blocking review: the base SHA in the stamped marker
        moves (a new commit landed on the base and it is STILL red on
        the identical job names) — the escalation count must keep
        accumulating toward the threshold rather than resetting to 1,
        since the signature this counts against is the failing-names
        tail, never the commit SHA."""
        from coord.board_doctor import BASELINE_RED_SUPPRESSION_ESCALATE_AFTER

        alert = _Recorder()
        row = self._suppressed_row()
        report = None
        for sweep_index in range(BASELINE_RED_SUPPRESSION_ESCALATE_AFTER):
            sha = f"{sweep_index:012x}"
            moved_sha_row = replace(
                row,
                evidence=(
                    "gh pr checks: failing — fold_cost_a, fold_cost_b",
                    f"base_red_run: acme/widgets@{sha} — failing: fold_cost_a, fold_cost_b",
                ),
            )
            report = sweep([moved_sha_row], tier_of=_always(TIER_ALERT), alert_dispatcher=alert)

        assert alert.count == 0
        [decision] = report.decisions
        assert decision.count == BASELINE_RED_SUPPRESSION_ESCALATE_AFTER
        assert decision.escalated is False

    def test_a_row_suppressed_for_an_unrelated_reason_never_escalates(self) -> None:
        """No `base_red_run:` marker at all (an in-flight fold, a
        ceiling-pending/base-sync-fix dispatch confirmation, or a
        blocked_streaks fold this sweep could not live-confirm) keeps
        the pre-#4561 #3761 contract exactly: frozen counter, never
        escalates, however many sweeps see it."""
        alert = _Recorder()
        row = replace(_row("acme/widgets#9", queue_diagnose.CAUSE_CI_PENDING), suppressed=True)
        report = None
        for _ in range(10):
            report = sweep([row], tier_of=_always(TIER_ALERT), alert_dispatcher=alert)

        assert alert.count == 0
        [decision] = report.decisions
        assert decision.action == "suppressed-baseline-red"
        assert decision.escalated is False


class TestIdleFleetRootNeverMisreportsNeverDispatched:
    """#4561 acceptance #3: a root with real dispatch history (a PR,
    assignments, several work/conflict-fix legs still under their own
    retry budget) must never be asserted "never dispatched" just because
    no episode happens to cover it this sweep — the literal
    quadraui#4103/PR#4161 queue-alert wording this closes."""

    def test_a_root_with_attempts_and_no_dispatch_failure_marker_is_not_never_dispatched(
        self,
    ) -> None:
        """No episode covers this key, and the entry does not match
        `is_unreachable_wait_shape` either (real attempts, no #2273
        marker) — this fallback has no SPECIFIC cause to report, but it
        still names the real state honestly (`CAUSE_UNKNOWN` plus the
        entry's own attempts/last_reason) rather than staying silent or
        guessing "never dispatched"."""
        entry = QueueEntry(
            repo="acme/widgets", issue=4103, state=STATE_BLOCKED, attempts=5,
            last_reason="checks failed: fold_cost_a (failure)",
        )

        [row] = idle_fleet_root_rows([entry], [])

        assert row.cause == queue_diagnose.CAUSE_UNKNOWN
        assert not any("never dispatched" in line for line in row.evidence)
        assert any("attempts=5" in line for line in row.evidence)
        assert any("fold_cost_a" in line for line in row.evidence)

    def test_a_root_with_no_shape_match_but_a_permanent_block_marker_still_alerts_honestly(
        self,
    ) -> None:
        """The one case this fallback DOES still alert on without a
        matching row/shape: the entry's own `last_reason` already names
        a definitive permanent-block marker (#1844/#2019/#2972/#3522) —
        honest enough to page on, never "never dispatched"."""
        entry = QueueEntry(
            repo="acme/widgets", issue=4105, state=STATE_BLOCKED, attempts=5,
            last_reason="fix-round ceiling reached (#2972): giving up after 3 rounds",
        )

        [row] = idle_fleet_root_rows([entry], [])

        assert row.cause == queue_diagnose.CAUSE_UNKNOWN
        assert not any("never dispatched" in line for line in row.evidence)

    def test_a_genuinely_wedged_dispatch_failure_root_still_classifies_correctly(
        self,
    ) -> None:
        """Contrast: #4561 narrows the FALLBACK only — an entry that
        genuinely matches `is_unreachable_wait_shape`'s dispatch-failure
        branch (attempts spent, the #2273 "no assignment was ever
        created" marker, no live episode either) still reaches
        `classify_unreachable_wait_cause`'s real verdict."""
        entry = QueueEntry(
            repo="acme/widgets", issue=4104, state=STATE_BLOCKED, attempts=3,
            last_reason=(
                "retry exhausted: no assignment was ever created for this "
                "run (attempt 3/3)"
            ),
        )

        [row] = idle_fleet_root_rows([entry], [])

        from coord.drive_queue import UNREACHABLE_WAIT_CAUSE_DISPATCH_FAILURE

        assert row.cause == UNREACHABLE_WAIT_CAUSE_DISPATCH_FAILURE


class TestSuppressedRowsStayPresentForClearAbsentRows:
    """#3761 review (blocking finding #1).

    `collect_rows` folds a red-base repo's real rows into one collapsed
    baseline-red alert by marking each real row ``suppressed=True`` rather
    than dropping it from the row set. This class is the direct regression
    test for the bug that would reappear if a future change went back to
    dropping them: ``clear_absent_rows`` (default on) must not mistake a
    merely-*suppressed* row for a genuinely-absent one — it should neither
    clear its convergence counter nor notify ``escalation_resolver`` — while
    a row that is truly gone from the sweep must still get both.
    """

    def test_a_suppressed_row_keeps_its_counter_and_is_never_cleared(self) -> None:
        dispatch = _Recorder()
        alert = _Recorder()
        resolved: list[tuple[str, str]] = []
        key = "repo#21"
        cause = "ci_red"

        # Build up a counter as an ordinary auto-tier row first.
        sweep(
            [_row(key, cause)],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
        )
        assert dispatch.count == 1
        assert state.board_doctor_row_state("drive-queue", key)["count"] == 1

        # The repo's base goes red: the row is now folded into the
        # baseline-red alert and shows up here only as `suppressed=True`.
        suppressed_row = replace(_row(key, cause), suppressed=True)
        for _ in range(3):
            sweep(
                [suppressed_row],
                tier_of=_always(TIER_AUTO),
                auto_dispatchers={cause: dispatch},
                alert_dispatcher=alert,
                escalation_resolver=lambda queue, k: resolved.append((queue, k)),
            )

        # Neither dispatch path runs for a suppressed row, no matter how
        # many sweeps see it, and its prior counter is left untouched —
        # `clear_absent_rows` must treat it as present, not resolved.
        assert dispatch.count == 1
        assert alert.count == 0
        assert resolved == []
        assert state.board_doctor_row_state("drive-queue", key)["count"] == 1

        # Contrast: once the row is genuinely gone (not merely suppressed —
        # e.g. the base went green and the row itself also resolved), the
        # ordinary clear-on-absence path still fires exactly as before.
        sweep(
            [],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={cause: dispatch},
            alert_dispatcher=alert,
            escalation_resolver=lambda queue, k: resolved.append((queue, k)),
        )
        assert resolved == [("drive-queue", key)]
        assert state.board_doctor_row_state("drive-queue", key) == {}

    def test_a_suppressed_row_is_logged_but_never_escalates(self) -> None:
        alert = _Recorder()
        key = "repo#22"
        cause = "ci_red"
        suppressed_row = replace(_row(key, cause), suppressed=True)

        report = None
        for _ in range(5):
            report = sweep(
                [suppressed_row],
                tier_of=_always(TIER_ALERT),
                alert_dispatcher=alert,
            )

        # Never alerted, however many sweeps see it past the convergence
        # limit — the collapsed baseline-red row is what alerts instead.
        assert alert.count == 0
        assert report is not None
        [decision] = report.decisions
        assert decision.action == "suppressed-baseline-red"
        assert decision.escalated is False


class TestDryRun:
    def test_dry_run_dispatches_nothing_and_persists_no_counter(self) -> None:
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#42"

        before = state.board_doctor_row_state("drive-queue", key)
        assert before == {}

        report = sweep(
            [_row(key, "no_pr")],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={"no_pr": dispatch},
            alert_dispatcher=alert,
            dry_run=True,
        )

        assert dispatch.count == 0
        assert alert.count == 0
        assert report.dry_run is True
        assert report.decisions[0].dry_run is True
        # classified and logged in the report, but nothing persisted
        assert report.decisions[0].cause == "no_pr"

        after = state.board_doctor_row_state("drive-queue", key)
        assert after == {}
        assert state.board_doctor_decisions() == []

    def test_dry_run_after_real_sweeps_does_not_advance_the_counter(self) -> None:
        dispatch = _Recorder()
        alert = _Recorder()
        key = "repo#43"

        sweep(
            [_row(key, "no_pr")],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={"no_pr": dispatch},
            alert_dispatcher=alert,
        )
        before = state.board_doctor_row_state("drive-queue", key)
        assert before["count"] == 1

        sweep(
            [_row(key, "no_pr")],
            tier_of=_always(TIER_AUTO),
            auto_dispatchers={"no_pr": dispatch},
            alert_dispatcher=alert,
            dry_run=True,
        )

        after = state.board_doctor_row_state("drive-queue", key)
        assert after == before
        assert dispatch.count == 1  # only the real sweep dispatched


def _parked_assignment(
    *,
    assignment_id: str,
    repo: str,
    issue: int,
    type: str = "work",  # noqa: A002
    test_reason: str | None = None,
) -> Assignment:
    return Assignment(
        machine_name="m1",
        repo_name=repo,
        issue_number=issue,
        issue_title=f"issue-{issue}-x",
        assignment_id=assignment_id,
        status="done",
        branch=f"issue-{issue}-x",
        type=type,
        test_state=TEST_STATE_BLOCKED,
        test_reason=test_reason if test_reason is not None else mute_smoke_tally(MUTE_SMOKE_LEG_BUDGET),
    )


class TestSmokeNoVerdictRows:
    """#3760 Action 5 / #2244: `smoke_no_verdict_rows` is the detector half
    of `coord.board_doctor_permissions.sweep_smoke_requeue` — it must only
    surface a row the handler can actually clear.
    """

    def test_a_row_parked_at_the_mute_budget_is_selected(self) -> None:
        board = Board(
            completed=[
                _parked_assignment(assignment_id="aid-x", repo="acme/widgets", issue=1),
            ]
        )

        [row] = smoke_no_verdict_rows(board)

        assert row.queue == "smoke-no-verdict"
        assert row.key == "acme/widgets#1"
        assert row.cause == CAUSE_SMOKE_NO_VERDICT
        assert row.evidence == (f"mute_smoke_legs={MUTE_SMOKE_LEG_BUDGET}",)

    def test_a_row_below_the_mute_budget_is_not_selected(self) -> None:
        board = Board(
            completed=[
                _parked_assignment(
                    assignment_id="aid-x",
                    repo="acme/widgets",
                    issue=2,
                    test_reason=mute_smoke_tally(MUTE_SMOKE_LEG_BUDGET - 1),
                ),
            ]
        )

        assert smoke_no_verdict_rows(board) == []

    def test_a_row_not_parked_at_all_is_not_selected(self) -> None:
        board = Board(
            completed=[
                Assignment(
                    machine_name="m1",
                    repo_name="acme/widgets",
                    issue_number=3,
                    issue_title="issue-3-x",
                    assignment_id="aid-x",
                    status="done",
                    test_state="passed",
                ),
            ]
        )

        assert smoke_no_verdict_rows(board) == []

    def test_a_3315_environmental_retry_park_is_not_picked_up(self) -> None:
        # Its own tally marker text does not match `mute_smoke_legs`'s
        # regex, so this cause never fires for it.
        board = Board(
            completed=[
                _parked_assignment(
                    assignment_id="aid-x",
                    repo="acme/widgets",
                    issue=4,
                    test_reason=ENVIRONMENTAL_SMOKE_MARKER,
                ),
            ]
        )

        assert smoke_no_verdict_rows(board) == []

    def test_a_3737_abandoned_background_park_is_not_picked_up(self) -> None:
        board = Board(
            completed=[
                _parked_assignment(
                    assignment_id="aid-x",
                    repo="acme/widgets",
                    issue=5,
                    test_reason=ABANDONED_BACKGROUND_SMOKE_MARKER,
                ),
            ]
        )

        assert smoke_no_verdict_rows(board) == []

    def test_a_test_author_row_at_the_mute_budget_is_not_selected(self) -> None:
        # `coord.state.reset_work_test_state`/`test_reset_candidates` can
        # only clear this type with an `assignment_id` this detector has no
        # row to carry (`StuckRow` has no such field) — surfacing it here
        # would mint a row `sweep_smoke_requeue` could never actually clear.
        board = Board(
            completed=[
                _parked_assignment(
                    assignment_id="aid-x",
                    repo="acme/widgets",
                    issue=6,
                    type="test-author",
                ),
            ]
        )

        assert smoke_no_verdict_rows(board) == []

    def test_two_parked_rows_on_the_same_issue_collapse_to_one(self) -> None:
        board = Board(
            completed=[
                _parked_assignment(assignment_id="aid-a", repo="acme/widgets", issue=7),
                _parked_assignment(assignment_id="aid-b", repo="acme/widgets", issue=7),
            ]
        )

        rows = smoke_no_verdict_rows(board)

        assert [row.key for row in rows] == ["acme/widgets#7"]

    def test_rows_on_different_issues_both_surface(self) -> None:
        board = Board(
            completed=[
                _parked_assignment(assignment_id="aid-a", repo="acme/widgets", issue=8),
                _parked_assignment(assignment_id="aid-b", repo="acme/gadgets", issue=9),
            ]
        )

        rows = smoke_no_verdict_rows(board)

        assert {row.key for row in rows} == {"acme/widgets#8", "acme/gadgets#9"}

    def test_active_assignments_are_also_scanned(self) -> None:
        board = Board(
            active=[
                _parked_assignment(assignment_id="aid-x", repo="acme/widgets", issue=10),
            ]
        )

        [row] = smoke_no_verdict_rows(board)

        assert row.key == "acme/widgets#10"


class TestNextActionUnperformedRows:
    """#4045: classify a row whose live gates already name a dispatchable
    ``next_action`` that nothing has performed — the quadraui#2744 shape
    (a fix leg's own review bound to the wrong assignment, so its gates kept
    reading ``next_action=dispatch_review`` for ~50 minutes with no leg in
    flight) and the quadraui#2528/#2531 ``next_action=merge`` shape.
    """

    @staticmethod
    def _truth(next_action: str, reason: str = "x"):
        return SimpleNamespace(next_action=next_action, next_action_reason=reason)

    def test_dispatch_review_is_classified_once_aged_past_the_threshold(self) -> None:
        from coord.entry_truth import NEXT_ACTION_DISPATCH_REVIEW

        entry = QueueEntry(
            repo="acme/widgets", issue=2744, state="running", launched_at=0.0,
        )

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: self._truth(NEXT_ACTION_DISPATCH_REVIEW),
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        [row] = rows
        assert row.key == entry.key
        assert row.cause == CAUSE_NEXT_ACTION_UNPERFORMED
        assert row.fresh is True
        assert "dispatch_review" in row.evidence[-1]

    def test_merge_is_classified_once_aged_past_the_threshold(self) -> None:
        from coord.entry_truth import NEXT_ACTION_MERGE

        entry = QueueEntry(repo="acme/widgets", issue=2528, state="blocked", reason_at=0.0)

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: self._truth(NEXT_ACTION_MERGE),
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        [row] = rows
        assert row.cause == CAUSE_NEXT_ACTION_UNPERFORMED
        assert "merge" in row.evidence[-1]

    def test_a_leg_in_flight_is_left_alone(self) -> None:
        # `reconcile_entry`'s own worker-status check already resolves to
        # WAIT whenever a leg is in flight — never read as dispatchable.
        from coord.entry_truth import NEXT_ACTION_WAIT

        entry = QueueEntry(repo="acme/widgets", issue=2745, state="running", launched_at=0.0)

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: self._truth(NEXT_ACTION_WAIT),
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        assert rows == []

    def test_escalate_and_unknown_are_also_left_alone(self) -> None:
        from coord.entry_truth import NEXT_ACTION_ESCALATE, NEXT_ACTION_UNKNOWN

        entry = QueueEntry(repo="acme/widgets", issue=2746, state="running", launched_at=0.0)

        for action in (NEXT_ACTION_ESCALATE, NEXT_ACTION_UNKNOWN):
            rows = next_action_unperformed_rows(
                [entry],
                covered_keys=frozenset(),
                truth_of=lambda e, action=action: self._truth(action),
                now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
            )
            assert rows == []

    def test_dispatch_test_is_excluded_even_when_aged_past_the_threshold(self) -> None:
        # #4045 review: `reconcile_entry`'s `latest_worker_status` check is
        # scoped to `WORK_LIKE_TYPES` — a `smoke` leg in flight is invisible
        # to it, so `dispatch_test` must never be treated as dispatchable
        # here (the restage it would otherwise trigger clears a live
        # `test_state="running"` marker with no liveness check at all).
        from coord.entry_truth import NEXT_ACTION_DISPATCH_TEST

        entry = QueueEntry(repo="acme/widgets", issue=2752, state="running", launched_at=0.0)

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: self._truth(NEXT_ACTION_DISPATCH_TEST),
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        assert rows == []

    def test_under_the_threshold_is_not_classified(self) -> None:
        from coord.entry_truth import NEXT_ACTION_DISPATCH_REVIEW

        entry = QueueEntry(repo="acme/widgets", issue=2747, state="running", launched_at=0.0)

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: self._truth(NEXT_ACTION_DISPATCH_REVIEW),
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS - 1.0,
        )

        assert rows == []

    def test_an_already_covered_key_is_skipped_without_probing(self) -> None:
        from coord.entry_truth import NEXT_ACTION_DISPATCH_REVIEW

        entry = QueueEntry(repo="acme/widgets", issue=2748, state="running", launched_at=0.0)
        calls: list[str] = []

        def _truth_of(e):
            calls.append(e.key)
            return self._truth(NEXT_ACTION_DISPATCH_REVIEW)

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset({entry.key}),
            truth_of=_truth_of,
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        assert rows == []
        assert calls == []

    def test_a_done_like_state_is_never_classified(self) -> None:
        from coord.entry_truth import NEXT_ACTION_MERGE

        entry = QueueEntry(repo="acme/widgets", issue=2749, state="done", reason_at=0.0)

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: self._truth(NEXT_ACTION_MERGE),
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        assert rows == []

    def test_a_probe_failure_is_a_confirmed_skip_not_a_crash(self) -> None:
        entry = QueueEntry(repo="acme/widgets", issue=2750, state="running", launched_at=0.0)

        def _raise(e):
            raise RuntimeError("gh unreachable")

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=_raise,
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        assert rows == []

    def test_a_none_truth_is_read_as_nothing_to_say(self) -> None:
        entry = QueueEntry(repo="acme/widgets", issue=2751, state="running", launched_at=0.0)

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: None,
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        assert rows == []

    def test_waiting_row_with_every_prereq_landed_overrides_the_stale_stranded_text(
        self,
    ) -> None:
        # The exact collision this cause must win: `last_reason` still
        # reads the stale "waiting on X (open, not queued)" text
        # `stranded_prereq_rows` keys off, but the dep has genuinely landed
        # by now, and this row's OWN gates read a live, dispatchable
        # `next_action`.
        from coord.entry_truth import NEXT_ACTION_MERGE

        entry = QueueEntry(
            repo="acme/widgets", issue=2744, state="waiting",
            after=("acme/widgets#2172",), reason_at=0.0,
            last_reason="waiting on acme/widgets#2172 (open, not queued)",
        )

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: self._truth(NEXT_ACTION_MERGE),
            board_view=BoardView(
                issues={"acme/widgets#2172": IssueFacts(issue_state="closed")},
            ),
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        [row] = rows
        assert row.cause == CAUSE_NEXT_ACTION_UNPERFORMED

    def test_waiting_row_with_an_unlanded_prereq_is_left_for_stranded_prereq(self) -> None:
        from coord.entry_truth import NEXT_ACTION_MERGE

        entry = QueueEntry(
            repo="acme/widgets", issue=2174, state="waiting",
            after=("acme/widgets#2172",), reason_at=0.0,
            last_reason="waiting on acme/widgets#2172 (open, not queued)",
        )

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: self._truth(NEXT_ACTION_MERGE),
            board_view=BoardView(
                issues={"acme/widgets#2172": IssueFacts(issue_state="open")},
            ),
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        assert rows == []

    def test_waiting_row_fails_closed_with_no_board_view_supplied(self) -> None:
        from coord.entry_truth import NEXT_ACTION_MERGE

        entry = QueueEntry(
            repo="acme/widgets", issue=2175, state="waiting",
            after=("acme/widgets#2172",), reason_at=0.0,
            last_reason="waiting on acme/widgets#2172 (open, not queued)",
        )

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: self._truth(NEXT_ACTION_MERGE),
            board_view=None,
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        assert rows == []

    def test_probe_cap_bounds_how_many_rows_are_probed_per_sweep(self) -> None:
        from coord.entry_truth import NEXT_ACTION_MERGE

        entries = [
            QueueEntry(repo="acme/widgets", issue=2800 + i, state="running", launched_at=0.0)
            for i in range(3)
        ]
        calls: list[str] = []

        def _truth_of(e):
            calls.append(e.key)
            return self._truth(NEXT_ACTION_MERGE)

        rows = next_action_unperformed_rows(
            entries,
            covered_keys=frozenset(),
            truth_of=_truth_of,
            probe_cap=1,
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
        )

        assert len(calls) == 1
        assert len(rows) == 1

    def test_truth_cache_is_populated_for_every_live_read(self) -> None:
        # #4351: `escalate_pr_closed_rows` reuses this cache rather than
        # probing the same row a second time — populated for EVERY row this
        # call actually read live, whether or not its own `next_action`
        # turned out dispatchable.
        from coord.entry_truth import NEXT_ACTION_ESCALATE

        entry = QueueEntry(repo="acme/widgets", issue=2753, state="running", launched_at=0.0)
        truth_cache: dict = {}

        rows = next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: self._truth(NEXT_ACTION_ESCALATE, "PR closed without merging"),
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
            truth_cache=truth_cache,
        )

        assert rows == []  # escalate is never this cause's concern
        assert truth_cache[entry.key].next_action == NEXT_ACTION_ESCALATE

    def test_truth_cache_records_a_none_result_too(self) -> None:
        entry = QueueEntry(repo="acme/widgets", issue=2754, state="running", launched_at=0.0)
        truth_cache: dict = {}

        next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=lambda e: None,
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
            truth_cache=truth_cache,
        )

        assert entry.key in truth_cache
        assert truth_cache[entry.key] is None

    def test_truth_cache_is_not_populated_on_a_probe_failure(self) -> None:
        entry = QueueEntry(repo="acme/widgets", issue=2755, state="running", launched_at=0.0)
        truth_cache: dict = {}

        def _raise(e):
            raise RuntimeError("gh unreachable")

        next_action_unperformed_rows(
            [entry],
            covered_keys=frozenset(),
            truth_of=_raise,
            now=NEXT_ACTION_UNPERFORMED_STALE_AFTER_SECONDS + 1.0,
            truth_cache=truth_cache,
        )

        assert entry.key not in truth_cache


class TestEscalatePrClosedRows:
    """#4351: name the "approved + tested, PR closed without merging" shape
    `coord.entry_truth.reconcile_entry` already derives as
    ``next_action=escalate`` — the gap that let vimcode#1810 sit unnoticed
    until an operator happened to run ``coord gates`` directly.
    """

    @staticmethod
    def _truth(next_action: str, pr_state: str, reason: str = "PR closed without merging"):
        return SimpleNamespace(
            next_action=next_action, next_action_reason=reason, pr_state=pr_state,
        )

    def test_escalate_with_pr_state_closed_is_classified(self) -> None:
        from coord.entry_truth import NEXT_ACTION_ESCALATE

        entry = QueueEntry(repo="acme/widgets", issue=1810, state="running", launched_at=0.0)
        truth_cache = {entry.key: self._truth(NEXT_ACTION_ESCALATE, "closed")}

        [row] = escalate_pr_closed_rows(
            [entry], covered_keys=frozenset(), truth_cache=truth_cache,
        )

        assert row.key == entry.key
        assert row.cause == CAUSE_PR_CLOSED_WITHOUT_MERGING
        assert row.fresh is True
        assert "closed" in row.evidence[-1].lower()

    def test_escalate_for_a_different_reason_is_left_alone(self) -> None:
        # Only the confirmed-closed-PR shape is this cause's concern — a
        # refused-premise/needs-decomposition/latched-merge-gate escalate
        # (pr_state != "closed") has its own existing causes elsewhere.
        from coord.entry_truth import NEXT_ACTION_ESCALATE

        entry = QueueEntry(repo="acme/widgets", issue=1811, state="running", launched_at=0.0)
        truth_cache = {
            entry.key: self._truth(NEXT_ACTION_ESCALATE, "none", "merge gate blocked"),
        }

        rows = escalate_pr_closed_rows(
            [entry], covered_keys=frozenset(), truth_cache=truth_cache,
        )

        assert rows == []

    def test_a_dispatchable_next_action_is_left_alone(self) -> None:
        from coord.entry_truth import NEXT_ACTION_MERGE

        entry = QueueEntry(repo="acme/widgets", issue=1812, state="running", launched_at=0.0)
        truth_cache = {entry.key: self._truth(NEXT_ACTION_MERGE, "closed")}

        rows = escalate_pr_closed_rows(
            [entry], covered_keys=frozenset(), truth_cache=truth_cache,
        )

        assert rows == []

    def test_a_row_absent_from_the_cache_is_skipped_not_probed(self) -> None:
        # Never calls `coord.queue_diagnose.live_entry_truth` itself — a row
        # `next_action_unperformed_rows` didn't get around to probing this
        # tick is simply absent from the cache, picked up next tick instead.
        entry = QueueEntry(repo="acme/widgets", issue=1813, state="running", launched_at=0.0)

        rows = escalate_pr_closed_rows(
            [entry], covered_keys=frozenset(), truth_cache={},
        )

        assert rows == []

    def test_an_already_covered_key_is_skipped(self) -> None:
        from coord.entry_truth import NEXT_ACTION_ESCALATE

        entry = QueueEntry(repo="acme/widgets", issue=1814, state="running", launched_at=0.0)
        truth_cache = {entry.key: self._truth(NEXT_ACTION_ESCALATE, "closed")}

        rows = escalate_pr_closed_rows(
            [entry], covered_keys=frozenset({entry.key}), truth_cache=truth_cache,
        )

        assert rows == []


class TestReclassifyPrClosedRows:
    """A row an EARLIER pass (`no_progress_rows`, the episode walk, or
    `merge_queue_rows`) already claimed and labelled the coarser
    `queue_diagnose.CAUSE_PR_CLOSED` before `escalate_pr_closed_rows` ever
    got a look at it still ends up wearing
    `CAUSE_PR_CLOSED_WITHOUT_MERGING` once its live gates confirm every
    other gate passed — so the sharper cause (and the `coord status` block
    that filters on it) stays visible for as long as the row stays stuck,
    not only in the narrow window before `no_progress_minutes` claims it.
    """

    @staticmethod
    def _truth(next_action: str, pr_state: str, reason: str = "PR closed without merging"):
        return SimpleNamespace(
            next_action=next_action, next_action_reason=reason, pr_state=pr_state,
        )

    def test_upgrades_an_already_claimed_pr_closed_row(self) -> None:
        from coord.entry_truth import NEXT_ACTION_ESCALATE

        entry = QueueEntry(repo="acme/widgets", issue=1810, state="running", launched_at=0.0)
        row = StuckRow(
            queue="drive-queue",
            key=entry.key,
            state=entry.state,
            cause=queue_diagnose.CAUSE_PR_CLOSED,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=("stale pr-closed evidence from an earlier pass",),
        )

        [out] = _reclassify_pr_closed_rows(
            [row],
            {entry.key: entry},
            truth_of=lambda e: self._truth(NEXT_ACTION_ESCALATE, "closed"),
        )

        assert out.key == entry.key
        assert out.cause == CAUSE_PR_CLOSED_WITHOUT_MERGING
        assert out.fresh is True

    def test_no_progress_rows_claim_gets_upgraded_too(self) -> None:
        # Once a `running` row with a finished leg ages past
        # `no_progress_minutes`, `no_progress_rows` — not
        # `escalate_pr_closed_rows` — is the pass that claims it, and it
        # only ever mints the coarser `queue_diagnose.CAUSE_PR_CLOSED`.
        # Drives the REAL `no_progress_rows` classifier first, then
        # confirms this reclassifier still upgrades its output — the
        # wiring between the two passes, not just the leaf classifier in
        # isolation.
        from coord.entry_truth import NEXT_ACTION_ESCALATE

        entry = QueueEntry(
            repo="acme/widgets",
            issue=1810,
            state="running",
            session_name="drive-acme-widgets-1810",
            launched_at=0.0,
        )
        probe = _FakeProbe({"acme/widgets#1810": LiveState(pr_state="CLOSED")})

        [claimed] = no_progress_rows(
            [entry],
            covered_keys=frozenset(),
            live_sessions=frozenset(),
            board_view=BoardView(),
            probe=probe,
            config=Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[]),
            now=100_000.0,
        )
        assert claimed.cause == queue_diagnose.CAUSE_PR_CLOSED

        [out] = _reclassify_pr_closed_rows(
            [claimed],
            {entry.key: entry},
            truth_of=lambda e: self._truth(NEXT_ACTION_ESCALATE, "closed"),
        )

        assert out.cause == CAUSE_PR_CLOSED_WITHOUT_MERGING
        assert out.fresh is True

    def test_other_causes_pass_through_unchanged(self) -> None:
        entry = QueueEntry(repo="acme/widgets", issue=1815, state="running", launched_at=0.0)
        row = StuckRow(
            queue="drive-queue", key=entry.key, state=entry.state,
            cause=queue_diagnose.CAUSE_PR_MERGED, confidence=queue_diagnose.CONFIDENCE_HIGH,
        )

        def _explode(e):
            raise AssertionError("must never probe a row that is not pr-closed")

        [out] = _reclassify_pr_closed_rows([row], {entry.key: entry}, truth_of=_explode)

        assert out is row

    def test_still_blocked_truth_leaves_the_row_at_pr_closed(self) -> None:
        # Every other gate has NOT actually passed yet — must not upgrade.
        from coord.entry_truth import NEXT_ACTION_DISPATCH_REVIEW

        entry = QueueEntry(repo="acme/widgets", issue=1816, state="running", launched_at=0.0)
        row = StuckRow(
            queue="drive-queue", key=entry.key, state=entry.state,
            cause=queue_diagnose.CAUSE_PR_CLOSED, confidence=queue_diagnose.CONFIDENCE_HIGH,
        )

        [out] = _reclassify_pr_closed_rows(
            [row],
            {entry.key: entry},
            truth_of=lambda e: self._truth(NEXT_ACTION_DISPATCH_REVIEW, "closed"),
        )

        assert out is row

    def test_a_probe_failure_leaves_the_row_at_pr_closed(self) -> None:
        entry = QueueEntry(repo="acme/widgets", issue=1817, state="running", launched_at=0.0)
        row = StuckRow(
            queue="drive-queue", key=entry.key, state=entry.state,
            cause=queue_diagnose.CAUSE_PR_CLOSED, confidence=queue_diagnose.CONFIDENCE_HIGH,
        )

        def _raise(e):
            raise RuntimeError("gh unreachable")

        [out] = _reclassify_pr_closed_rows([row], {entry.key: entry}, truth_of=_raise)

        assert out is row

    def test_an_unknown_entry_is_left_alone(self) -> None:
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#1818", state="running",
            cause=queue_diagnose.CAUSE_PR_CLOSED, confidence=queue_diagnose.CONFIDENCE_HIGH,
        )

        def _explode(e):
            raise AssertionError("must never probe a row with no matching entry")

        [out] = _reclassify_pr_closed_rows([row], {}, truth_of=_explode)

        assert out is row

    def test_probe_cap_limits_refreshes_per_tick(self) -> None:
        from coord.entry_truth import NEXT_ACTION_ESCALATE

        entries_by_key = {}
        rows = []
        for issue in (1820, 1821):
            entry = QueueEntry(repo="acme/widgets", issue=issue, state="running", launched_at=0.0)
            entries_by_key[entry.key] = entry
            rows.append(
                StuckRow(
                    queue="drive-queue", key=entry.key, state=entry.state,
                    cause=queue_diagnose.CAUSE_PR_CLOSED, confidence=queue_diagnose.CONFIDENCE_HIGH,
                )
            )
        calls: list[str] = []

        def _truth_of(e):
            calls.append(e.key)
            return self._truth(NEXT_ACTION_ESCALATE, "closed")

        out = _reclassify_pr_closed_rows(
            rows, entries_by_key, truth_of=_truth_of, probe_cap=1,
        )

        assert len(calls) == 1
        upgraded = [r for r in out if r.cause == CAUSE_PR_CLOSED_WITHOUT_MERGING]
        unchanged = [r for r in out if r.cause == queue_diagnose.CAUSE_PR_CLOSED]
        assert len(upgraded) == 1
        assert len(unchanged) == 1


class TestNextActionUnperformedAllowlist:
    """#4045: the cause is registered on the C2 auto allow-list, never the
    generic investigate tier — the fix is a direct gated primitive
    (restage/merge/mark_done), not a fresh fix-it leg."""

    def test_allowlisted_as_restage_never_the_generic_fixit_leg(self) -> None:
        import coord.board_doctor_policy as board_doctor_policy

        assert board_doctor_policy.ALLOWLIST[CAUSE_NEXT_ACTION_UNPERFORMED] == "restage"
        assert CAUSE_NEXT_ACTION_UNPERFORMED not in board_doctor_policy.INVESTIGATE_CAUSES
        assert default_tier_of(CAUSE_NEXT_ACTION_UNPERFORMED) == TIER_AUTO


class TestNextActionUnperformedDispatcher:
    """#4045 acceptance: the auto tier re-derives the row's live gates right
    before acting and performs the matching gated primitive through the
    REAL :mod:`coord.board_doctor_permissions` plumbing. Only
    ``coord.entry_truth.reconcile_entry`` is stubbed (its own derivation is
    covered end-to-end by ``tests/test_entry_truth.py``); everything below
    it — ``sweep_restage``'s own "newest completed work leg" pick,
    ``coord.merge_queue``'s own merge primitives — is the REAL code.
    """

    @staticmethod
    def _config(
        *, investigate: bool = True, triage: bool = True, fixit_leg_budget: int = 1,
    ) -> Config:
        # The ci-fix/ci-rerun remedy for an idle `dispatch_ci_fix` row
        # dispatches through the SAME investigate-tier opt-in and
        # triage-tier opt-in every other fix-it-leg/triage-first edge
        # requires — opted IN by default here so the happy-path tests
        # below keep exercising the remedy itself; the opt-out/budget
        # tests pass `investigate=False`/`triage=False`/a tight
        # `fixit_leg_budget` explicitly.
        return Config(
            repos=[
                Repo(
                    name="acme/widgets", github="acme/widgets",
                    board_doctor=BoardDoctorRepoConfig(
                        investigate=investigate, triage=triage,
                    ),
                ),
            ],
            machines=[],
            board_doctor=BoardDoctorConfig(fixit_leg_budget=fixit_leg_budget),
        )

    def _wire_board_and_config(self, monkeypatch, board: Board, config: Config) -> None:
        import coord.board_doctor_policy as policy

        monkeypatch.setattr(
            policy, "_resolve_board_and_config_for_mechanical_action",
            lambda *a, **k: (board, config),
        )

    def _dispatch(self, row: StuckRow) -> bool:
        from coord.board_doctor_policy import AUTO_DISPATCHERS

        return AUTO_DISPATCHERS[CAUSE_NEXT_ACTION_UNPERFORMED](row)

    def test_dispatches_a_review_of_the_newest_work_leg(self, monkeypatch) -> None:
        # quadraui#2744 shape: the chain root's own review verdict is
        # recorded against the ROOT assignment, so the newer fix leg still
        # reads as never-reviewed.
        root = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=2744,
            issue_title="t", assignment_id="root", type="work", status="done",
            branch="issue-2744-root", dispatched_at=1.0,
        )
        root_review = Assignment(
            machine_name="m2", repo_name="acme/widgets", issue_number=2744,
            issue_title="t", assignment_id="root-review", type="review",
            status="done", review_of_assignment_id="root",
            review_verdict="request_changes", dispatched_at=2.0,
        )
        fix = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=2744,
            issue_title="t", assignment_id="fix", type="work", status="done",
            branch="issue-2744-fix", dispatched_at=3.0, test_state="passed",
        )
        board = Board(active=[], completed=[root, root_review, fix])
        config = self._config()
        self._wire_board_and_config(monkeypatch, board, config)

        from coord.entry_truth import NEXT_ACTION_DISPATCH_REVIEW

        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_DISPATCH_REVIEW,
                next_action_reason="review required but not approved",
            ),
        )

        dispatched_against: list[Assignment] = []

        def _fake_dispatch_review(work, b, c):
            dispatched_against.append(work)
            work.review_state = "dispatched"
            return SimpleNamespace(assignment_id="review-fresh")

        monkeypatch.setattr("coord.review.dispatch_review", _fake_dispatch_review)

        row = _row("acme/widgets#2744", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is True
        assert dispatched_against == [fix]

    def test_runs_the_gated_merge_for_an_approved_green_row(self, monkeypatch) -> None:
        from coord import merge_queue as mq
        from coord.entry_truth import NEXT_ACTION_MERGE

        board = Board()
        config = self._config()
        self._wire_board_and_config(monkeypatch, board, config)

        entry = mq.QueuedMerge(
            assignment_id="w1", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-2528-fix", target_branch="main", issue_number=2528,
            issue_title="t", state=mq.PENDING,
        )
        mq.save_queue([entry])

        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_MERGE, next_action_reason="all gates clear",
            ),
        )
        monkeypatch.setattr("coord.merge_queue.has_approved_review", lambda *a, **k: True)
        landed_kind = next(iter(mq.MERGE_LANDED_KINDS))
        monkeypatch.setattr(
            "coord.merge_queue.process",
            lambda *a, **k: [SimpleNamespace(kind=landed_kind, message="merged")],
        )

        row = _row("acme/widgets#2528", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is True

    def test_a_row_whose_live_gates_no_longer_read_dispatchable_is_a_confirmed_noop(
        self, monkeypatch,
    ) -> None:
        # Reality moved on between classification and this call (e.g. an
        # operator already dispatched it by hand) — never a false success.
        from coord.entry_truth import NEXT_ACTION_WAIT

        board = Board()
        config = self._config()
        self._wire_board_and_config(monkeypatch, board, config)
        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_WAIT, next_action_reason="a leg is now in flight",
            ),
        )

        row = _row("acme/widgets#9999", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is False

    def test_a_fresh_dispatch_test_truth_is_a_confirmed_noop_never_a_restage(
        self, monkeypatch,
    ) -> None:
        # #4045 review: even if a row were ever classified under this cause
        # with a next_action that has since read `dispatch_test` (excluded
        # from the classifier, but re-derived fresh here regardless), this
        # must fall to the "no longer dispatchable" branch rather than
        # restaging the Test stage unconditionally — restaging a genuinely
        # live smoke leg this way wipes its in-flight marker with no
        # liveness check at all.
        from coord.entry_truth import NEXT_ACTION_DISPATCH_TEST

        board = Board()
        config = self._config()
        self._wire_board_and_config(monkeypatch, board, config)
        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_DISPATCH_TEST,
                next_action_reason="test required but not yet passed",
            ),
        )

        restage_calls: list[tuple] = []
        monkeypatch.setattr(
            "coord.board_doctor_policy.dispatch_investigator_action",
            lambda *a, **k: restage_calls.append((a, k)) or {"acted": True},
        )

        row = _row("acme/widgets#9998", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is False
        assert restage_calls == []

    def test_dispatch_ci_fix_reruns_ci_for_an_infra_triaged_failure(
        self, monkeypatch,
    ) -> None:
        # #4290: a row idle on `next_action=dispatch_ci_fix` whose live CI
        # failure triages as a lost/cancelled runner gets a plain CI
        # rerun, never an ordinary fix-it leg.
        from coord.board_doctor_policy import _ci_infra_rerun_counter_key
        from coord.ci_store import CIFailureDetail
        from coord.entry_truth import NEXT_ACTION_DISPATCH_CI_FIX

        board = Board()
        config = self._config()
        self._wire_board_and_config(monkeypatch, board, config)

        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_DISPATCH_CI_FIX,
                next_action_reason="a required CI check failed",
                pr_number=7, head_sha="sha-infra",
            ),
        )

        import coord.board_doctor_permissions as board_doctor_permissions
        import coord.ci_github as ci_github
        import coord.ci_store as ci_store_mod

        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        monkeypatch.setattr(ci_github, "build_ci_failure_detail", lambda *a, **k: detail)

        class _FakeStore:
            def __init__(self) -> None:
                self.calls: list[tuple] = []

            def rerun_failed_for_pr(self, repo: str, number: int) -> bool:
                self.calls.append((repo, number))
                return True

        store = _FakeStore()
        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: store)
        monkeypatch.setattr(
            board_doctor_permissions, "_in_flight_work_detail", lambda *a, **k: None,
        )

        fixit_calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_dispatch_fixit_leg",
            lambda *a, **k: fixit_calls.append((a, k))
            or {"dispatched": True, "assignment_id": "x", "machine": "m", "detail": "x"},
        )

        row = _row("acme/widgets#4290", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is True
        assert store.calls == [("acme/widgets", 7)]
        assert fixit_calls == []
        counter = state.board_doctor_row_state(
            "drive-queue", _ci_infra_rerun_counter_key(row, "sha-infra"),
        )
        assert counter.get("count") == 1

    def test_dispatch_ci_fix_past_the_rerun_cap_declines_without_rerunning(
        self, monkeypatch,
    ) -> None:
        # #4290 acceptance: respect the existing per-head-SHA rerun cap.
        from coord.board_doctor_policy import _ci_infra_rerun_counter_key
        from coord.ci_store import CIFailureDetail
        from coord.entry_truth import NEXT_ACTION_DISPATCH_CI_FIX
        from coord.merge_queue import MAX_CI_INFRA_RERUNS

        board = Board()
        config = self._config()
        self._wire_board_and_config(monkeypatch, board, config)

        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_DISPATCH_CI_FIX,
                next_action_reason="a required CI check failed",
                pr_number=8, head_sha="sha-infra-capped",
            ),
        )

        import coord.board_doctor_permissions as board_doctor_permissions
        import coord.ci_github as ci_github
        import coord.ci_store as ci_store_mod

        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        monkeypatch.setattr(ci_github, "build_ci_failure_detail", lambda *a, **k: detail)

        class _FakeStore:
            def __init__(self) -> None:
                self.calls: list[tuple] = []

            def rerun_failed_for_pr(self, repo: str, number: int) -> bool:
                self.calls.append((repo, number))
                return True

        store = _FakeStore()
        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: store)
        monkeypatch.setattr(
            board_doctor_permissions, "_in_flight_work_detail", lambda *a, **k: None,
        )

        row = _row("acme/widgets#4291", CAUSE_NEXT_ACTION_UNPERFORMED)
        counter_key = _ci_infra_rerun_counter_key(row, "sha-infra-capped")
        for _ in range(MAX_CI_INFRA_RERUNS):
            state.record_board_doctor_observation("drive-queue", counter_key, "ci_infra_rerun")

        performed = self._dispatch(row)

        assert performed is False
        assert store.calls == []

    def test_dispatch_ci_fix_dispatches_a_fixit_leg_for_a_substantive_failure(
        self, monkeypatch,
    ) -> None:
        # #4290 acceptance: a substantive (non-infra) CI-red failure
        # dispatches the ordinary ci-fix leg, within the fix-round ceiling.
        from coord.ci_store import CIFailureDetail
        from coord.entry_truth import NEXT_ACTION_DISPATCH_CI_FIX

        board = Board()
        config = self._config()
        self._wire_board_and_config(monkeypatch, board, config)

        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_DISPATCH_CI_FIX,
                next_action_reason="a required CI check failed",
                pr_number=9, head_sha="sha-substantive",
            ),
        )

        import coord.board_doctor_permissions as board_doctor_permissions
        import coord.ci_github as ci_github
        import coord.drive_queue as drive_queue_mod

        detail = CIFailureDetail(
            check_name="tests", job_name="tests", step_name="pytest",
            log_excerpt=(
                "FAILED tests/test_widget.py::test_shape\n"
                "E   AssertionError: widget shape is wrong\n"
            ),
        )
        monkeypatch.setattr(ci_github, "build_ci_failure_detail", lambda *a, **k: detail)
        monkeypatch.setattr(
            drive_queue_mod, "fix_round_ceiling_blocked_for_issue", lambda *a, **k: False,
        )

        fixit_calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_dispatch_fixit_leg",
            lambda *a, **k: fixit_calls.append((a, k))
            or {
                "dispatched": True, "assignment_id": "fix-aid", "machine": "m1",
                "detail": "dispatched",
            },
        )

        row = _row("acme/widgets#4292", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is True
        assert len(fixit_calls) == 1
        args, kwargs = fixit_calls[0]
        assert args[:2] == ("acme/widgets", 4292)
        assert kwargs["cause"] == CAUSE_NEXT_ACTION_UNPERFORMED

    def test_dispatch_ci_fix_respects_the_fix_round_ceiling(self, monkeypatch) -> None:
        # #4290 acceptance: respect the existing fix-round ceiling — a
        # substantive failure on a ceiling-blocked issue is a confirmed
        # no-op, never a second fix-it leg.
        from coord.ci_store import CIFailureDetail
        from coord.entry_truth import NEXT_ACTION_DISPATCH_CI_FIX

        board = Board()
        config = self._config()
        self._wire_board_and_config(monkeypatch, board, config)

        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_DISPATCH_CI_FIX,
                next_action_reason="a required CI check failed",
                pr_number=10, head_sha="sha-ceiling",
            ),
        )

        import coord.board_doctor_permissions as board_doctor_permissions
        import coord.ci_github as ci_github
        import coord.drive_queue as drive_queue_mod

        detail = CIFailureDetail(
            check_name="tests", job_name="tests", step_name="pytest",
            log_excerpt=(
                "FAILED tests/test_widget.py::test_shape\n"
                "E   AssertionError: widget shape is wrong\n"
            ),
        )
        monkeypatch.setattr(ci_github, "build_ci_failure_detail", lambda *a, **k: detail)
        monkeypatch.setattr(
            drive_queue_mod, "fix_round_ceiling_blocked_for_issue", lambda *a, **k: True,
        )

        fixit_calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_dispatch_fixit_leg",
            lambda *a, **k: fixit_calls.append((a, k)) or {"dispatched": True},
        )

        row = _row("acme/widgets#4293", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is False
        assert fixit_calls == []

    def test_dispatch_ci_fix_declines_the_fixit_leg_when_investigate_tier_not_opted_in(
        self, monkeypatch,
    ) -> None:
        # `CAUSE_NEXT_ACTION_UNPERFORMED` is a mechanical-tier cause, so
        # nothing upstream already checks the investigate tier's per-repo
        # opt-in before this falls through to an ordinary fix-it leg — a
        # repo that never opted into `board_doctor.investigate` must get
        # no leg, same as every other investigate-tier dispatch.
        from coord.ci_store import CIFailureDetail
        from coord.entry_truth import NEXT_ACTION_DISPATCH_CI_FIX

        board = Board()
        config = self._config(investigate=False)
        self._wire_board_and_config(monkeypatch, board, config)

        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_DISPATCH_CI_FIX,
                next_action_reason="a required CI check failed",
                pr_number=11, head_sha="sha-no-investigate",
            ),
        )

        import coord.board_doctor_permissions as board_doctor_permissions
        import coord.ci_github as ci_github
        import coord.drive_queue as drive_queue_mod

        detail = CIFailureDetail(
            check_name="tests", job_name="tests", step_name="pytest",
            log_excerpt=(
                "FAILED tests/test_widget.py::test_shape\n"
                "E   AssertionError: widget shape is wrong\n"
            ),
        )
        monkeypatch.setattr(ci_github, "build_ci_failure_detail", lambda *a, **k: detail)
        monkeypatch.setattr(
            drive_queue_mod, "fix_round_ceiling_blocked_for_issue", lambda *a, **k: False,
        )

        fixit_calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_dispatch_fixit_leg",
            lambda *a, **k: fixit_calls.append((a, k)) or {"dispatched": True},
        )

        row = _row("acme/widgets#4294", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is False
        assert fixit_calls == []

    def test_dispatch_ci_fix_declines_the_fixit_leg_at_its_own_budget(
        self, monkeypatch,
    ) -> None:
        # The fix-it-leg dispatch below respects the SAME per-repo
        # `fixit_leg_budget` `InvestigateCapacityGate` enforces for every
        # `INVESTIGATE_CAUSES` row — a repo already at its budget gets no
        # leg for this cause either, even though
        # `CAUSE_NEXT_ACTION_UNPERFORMED` is outside `INVESTIGATE_CAUSES`
        # and so `InvestigateCapacityGate` itself never sees (or defers)
        # this row.
        from coord.ci_store import CIFailureDetail
        from coord.entry_truth import NEXT_ACTION_DISPATCH_CI_FIX

        board = Board()
        config = self._config(fixit_leg_budget=1)
        self._wire_board_and_config(monkeypatch, board, config)

        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_DISPATCH_CI_FIX,
                next_action_reason="a required CI check failed",
                pr_number=12, head_sha="sha-at-budget",
            ),
        )

        import coord.board_doctor_permissions as board_doctor_permissions
        import coord.board_doctor_policy as policy
        import coord.ci_github as ci_github
        import coord.drive_queue as drive_queue_mod

        detail = CIFailureDetail(
            check_name="tests", job_name="tests", step_name="pytest",
            log_excerpt=(
                "FAILED tests/test_widget.py::test_shape\n"
                "E   AssertionError: widget shape is wrong\n"
            ),
        )
        monkeypatch.setattr(ci_github, "build_ci_failure_detail", lambda *a, **k: detail)
        monkeypatch.setattr(
            drive_queue_mod, "fix_round_ceiling_blocked_for_issue", lambda *a, **k: False,
        )
        # Simulate the repo already at its one-leg budget — the real
        # signal is a `fixit_leg_dispatched` audit entry for a still
        # running/pending assignment; stubbing `_at_fixit_leg_capacity`
        # itself keeps this test independent of the audit-log plumbing
        # `tests/test_board_doctor_policy.py` already covers directly.
        monkeypatch.setattr(policy, "_at_fixit_leg_capacity", lambda *a, **k: True)

        fixit_calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_dispatch_fixit_leg",
            lambda *a, **k: fixit_calls.append((a, k)) or {"dispatched": True},
        )

        row = _row("acme/widgets#4295", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is False
        assert fixit_calls == []

    def test_dispatch_ci_fix_skips_classification_when_triage_tier_not_opted_in(
        self, monkeypatch,
    ) -> None:
        # The classifier itself does not run ahead of the triage-tier
        # opt-in — a repo that has not opted into `board_doctor.triage`
        # gets NO verdict at all, so an infra-shaped failure falls
        # through to the ordinary fix-it leg instead of a CI rerun
        # (mirrors `_ci_red_infra_rerun_bypass`'s own upstream gate).
        from coord.ci_store import CIFailureDetail
        from coord.entry_truth import NEXT_ACTION_DISPATCH_CI_FIX

        board = Board()
        config = self._config(triage=False)
        self._wire_board_and_config(monkeypatch, board, config)

        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_DISPATCH_CI_FIX,
                next_action_reason="a required CI check failed",
                pr_number=13, head_sha="sha-no-triage",
            ),
        )

        import coord.board_doctor_permissions as board_doctor_permissions
        import coord.ci_github as ci_github
        import coord.drive_queue as drive_queue_mod

        classify_calls: list[tuple] = []
        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        monkeypatch.setattr(
            ci_github, "build_ci_failure_detail",
            lambda *a, **k: classify_calls.append((a, k)) or detail,
        )
        monkeypatch.setattr(
            drive_queue_mod, "fix_round_ceiling_blocked_for_issue", lambda *a, **k: False,
        )

        fixit_calls: list[tuple] = []
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_dispatch_fixit_leg",
            lambda *a, **k: fixit_calls.append((a, k))
            or {
                "dispatched": True, "assignment_id": "fix-aid", "machine": "m1",
                "detail": "dispatched",
            },
        )

        row = _row("acme/widgets#4296", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is True
        assert classify_calls == []
        assert len(fixit_calls) == 1

    def test_dispatch_ci_fix_infra_rerun_refuses_with_no_head_sha(
        self, monkeypatch,
    ) -> None:
        # An empty head SHA must not share a single counter bucket across
        # every row that ever reads one — refuse rather than rerun.
        from coord.ci_store import CIFailureDetail
        from coord.entry_truth import NEXT_ACTION_DISPATCH_CI_FIX

        board = Board()
        config = self._config()
        self._wire_board_and_config(monkeypatch, board, config)

        monkeypatch.setattr(
            "coord.entry_truth.reconcile_entry",
            lambda *a, **k: SimpleNamespace(
                next_action=NEXT_ACTION_DISPATCH_CI_FIX,
                next_action_reason="a required CI check failed",
                pr_number=14, head_sha="",
            ),
        )

        import coord.board_doctor_permissions as board_doctor_permissions
        import coord.ci_github as ci_github
        import coord.ci_store as ci_store_mod

        detail = CIFailureDetail(
            check_name="tui + win — windows-latest", job_name="tui + win",
            step_name="Set up job", log_excerpt="", verdictless_job=True,
        )
        monkeypatch.setattr(ci_github, "build_ci_failure_detail", lambda *a, **k: detail)

        class _FakeStore:
            def rerun_failed_for_pr(self, repo: str, number: int) -> bool:
                raise AssertionError("must not rerun with no head SHA")

        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: _FakeStore())
        monkeypatch.setattr(
            board_doctor_permissions, "_in_flight_work_detail", lambda *a, **k: None,
        )

        row = _row("acme/widgets#4297", CAUSE_NEXT_ACTION_UNPERFORMED)
        performed = self._dispatch(row)

        assert performed is False


class TestStrandedPrereqDep:
    """#3944: :func:`stranded_prereq_dep` is the one place outside
    `coord.drive_queue` that knows `_resolve_prereqs`'s "open, not queued"
    verdict text."""

    def test_matches_the_exact_verdict_text(self) -> None:
        assert (
            stranded_prereq_dep("waiting on quadraui#2172 (open, not queued)")
            == "quadraui#2172"
        )

    def test_none_for_other_waiting_reasons(self) -> None:
        assert stranded_prereq_dep("waiting on quadraui#2172 (queued, waiting)") is None
        assert stranded_prereq_dep("waiting on quadraui#2172 (work in flight, not queued)") is None
        assert stranded_prereq_dep("") is None
        assert stranded_prereq_dep(None) is None

    def test_none_for_trailing_garbage(self) -> None:
        # The real verdict never has anything after the closing paren; a
        # reason that merely CONTAINS the marker must not match.
        assert stranded_prereq_dep("waiting on quadraui#2172 (open, not queued) — retrying") is None


class TestStrandedPrereqGuard:
    """#3944's "Must NOT auto-queue" list: epic, operator opt-out label,
    operator-removed history, and an unresolvable repo must all refuse —
    and fail CLOSED (refuse) on a `gh` read it could not complete."""

    @staticmethod
    def _config() -> Config:
        return Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[],
        )

    def test_open_plain_issue_may_be_queued(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.github_ops.get_issue", lambda *a, **k: {"labels": []},
        )
        guard = stranded_prereq_guard("quadraui#2172", self._config())
        assert guard.may_queue is True

    def test_unparseable_key_is_refused(self) -> None:
        guard = stranded_prereq_guard("not-a-key", self._config())
        assert guard.may_queue is False

    def test_unknown_repo_is_refused(self) -> None:
        guard = stranded_prereq_guard("vimcode#50", self._config())
        assert guard.may_queue is False
        assert "coordinator.yml" in guard.reason

    def test_epic_is_refused(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"labels": [{"name": "epic"}]},
        )
        guard = stranded_prereq_guard("quadraui#2283", self._config())
        assert guard.may_queue is False
        assert "epic" in guard.reason

    def test_opt_out_label_is_refused(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"labels": [{"name": STRANDED_PREREQ_OPT_OUT_LABEL}]},
        )
        guard = stranded_prereq_guard("quadraui#2283", self._config())
        assert guard.may_queue is False
        assert STRANDED_PREREQ_OPT_OUT_LABEL in guard.reason

    def test_operator_removed_is_refused_without_even_reading_github(
        self, monkeypatch
    ) -> None:
        # The real production write: `coord drive-queue remove` (CLI's own
        # `operator=True` default) against a `waiting` row — the exact
        # shape `block_log`'s `STALL_STATES` gate could never record, since
        # `waiting` isn't `blocked`/`parked`. Reads back through the shared
        # `audit_log`, not the per-host `block_log`.
        def _boom(*a, **k):
            raise AssertionError("must not read GitHub once operator-removed is confirmed")

        monkeypatch.setattr("coord.github_ops.get_issue", _boom)
        state.enqueue_drive_queue("quadraui", 2172)
        state.dequeue_drive_queue("quadraui", 2172)

        guard = stranded_prereq_guard("quadraui#2172", self._config())
        assert guard.may_queue is False
        assert "operator" in guard.reason

    def test_a_later_automated_removal_does_not_inherit_the_operator_flag(
        self, monkeypatch
    ) -> None:
        # The MOST RECENT removal decides: an operator's `remove`, followed
        # by the row getting re-added and later removed again by an
        # AUTOMATED path (`operator=False` — e.g. `board_doctor_
        # permissions`'s own gated dequeue, or `upstream_gaps`'s remove-
        # then-re-add), must not still read as a standing human veto.
        state.enqueue_drive_queue("quadraui", 2172)
        state.dequeue_drive_queue("quadraui", 2172)
        state.enqueue_drive_queue("quadraui", 2172)
        state.dequeue_drive_queue("quadraui", 2172, operator=False)

        monkeypatch.setattr("coord.github_ops.get_issue", lambda *a, **k: {"labels": []})
        guard = stranded_prereq_guard("quadraui#2172", self._config())
        assert guard.may_queue is True

    def test_no_removal_history_is_not_treated_as_removed(self) -> None:
        # Absence of a record is not evidence of a human decision — a key
        # that was simply never queued, or queued and left alone, must not
        # refuse on this check alone.
        from coord.board_doctor import _dep_last_operator_removed

        assert _dep_last_operator_removed("quadraui", 2172) is False

    def test_gh_read_failure_is_refused_not_assumed_safe(self, monkeypatch) -> None:
        def _boom(*a, **k):
            raise RuntimeError("gh: rate limited")

        monkeypatch.setattr("coord.github_ops.get_issue", _boom)
        guard = stranded_prereq_guard("quadraui#2172", self._config())
        assert guard.may_queue is False
        assert "could not read" in guard.reason

    def test_empty_label_read_is_refused_not_assumed_safe(self, monkeypatch) -> None:
        # `github_ops.get_issue` fails OPEN to `{}` on an exit-0 `gh` that
        # emitted empty/malformed stdout — distinct from the raising case
        # above, and from a genuinely label-less issue (`{"labels": []}`,
        # which `test_open_plain_issue_may_be_queued` already covers as
        # auto-queueable). Both must refuse, never fall through to "no
        # labels, so no epic/opt-out" by default.
        monkeypatch.setattr("coord.github_ops.get_issue", lambda *a, **k: {})
        guard = stranded_prereq_guard("quadraui#2172", self._config())
        assert guard.may_queue is False
        assert "could not read" in guard.reason


class TestStrandedPrereqRows:
    """#3944: the classifier that walks every current `waiting` entry and
    produces :data:`CAUSE_STRANDED_PREREQ` / :data:`CAUSE_STRANDED_PREREQ_
    BLOCKED` rows — the shape neither the episode walk nor
    :func:`no_progress_rows` ever sees (quadraui#2174/#2178, 960+
    deferrals)."""

    @staticmethod
    def _config() -> Config:
        return Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[],
        )

    def test_a_stranded_waiting_row_is_flagged_auto_queueable(self, monkeypatch) -> None:
        monkeypatch.setattr("coord.github_ops.get_issue", lambda *a, **k: {"labels": []})
        entry = QueueEntry(
            repo="quadraui", issue=2174, state="waiting",
            after=("quadraui#2172",),
            last_reason="waiting on quadraui#2172 (open, not queued)",
            deferrals=960,
        )

        [row] = stranded_prereq_rows([entry], config=self._config())

        assert row.key == "quadraui#2174"
        assert row.cause == CAUSE_STRANDED_PREREQ
        assert "quadraui#2172" in row.evidence[0]
        assert row.fresh is True

    def test_an_epic_dep_is_flagged_blocked_not_auto_queueable(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"labels": [{"name": "epic"}]},
        )
        entry = QueueEntry(
            repo="vimcode", issue=2141, state="waiting",
            after=("quadraui#2283",),
            last_reason="waiting on quadraui#2283 (open, not queued)",
        )

        [row] = stranded_prereq_rows(
            [entry],
            config=Config(
                repos=[
                    Repo(name="quadraui", github="acme/quadraui"),
                    Repo(name="vimcode", github="acme/vimcode"),
                ],
                machines=[],
            ),
        )

        assert row.key == "vimcode#2141"
        assert row.cause == CAUSE_STRANDED_PREREQ_BLOCKED
        assert "epic" in row.evidence[0]

    def test_a_non_stranded_waiting_row_is_not_flagged(self) -> None:
        entry = QueueEntry(
            repo="quadraui", issue=1, state="waiting",
            after=("quadraui#2",),
            last_reason="waiting on quadraui#2 (queued, waiting)",
        )
        assert stranded_prereq_rows([entry], config=self._config()) == []

    def test_a_non_waiting_row_is_never_flagged_even_with_matching_text(self) -> None:
        # Defensive: the shape is only ever meaningful for `waiting` —
        # `_resolve_prereqs` never writes this text for any other state.
        entry = QueueEntry(
            repo="quadraui", issue=2174, state="blocked",
            after=("quadraui#2172",),
            last_reason="waiting on quadraui#2172 (open, not queued)",
        )
        assert stranded_prereq_rows([entry], config=self._config()) == []

    def test_declined_cause_routes_to_the_alert_tier(self) -> None:
        from coord.board_doctor_policy import policy_tier_of

        assert policy_tier_of(CAUSE_STRANDED_PREREQ_BLOCKED) == TIER_ALERT


class TestQueueStrandedPrereqDispatcher:
    """#3944: end to end through the REAL `coord.board_doctor_policy`
    dispatcher (not a fake) — settle window, idempotency, and same-repo vs.
    cross-repo placement, the load-bearing evidence this cause is actually
    wired up rather than a tautology.
    """

    @staticmethod
    def _config() -> Config:
        return Config(
            repos=[
                Repo(name="quadraui", github="acme/quadraui"),
                Repo(name="vimcode", github="acme/vimcode"),
            ],
            machines=[],
        )

    @pytest.fixture(autouse=True)
    def _wire_seams(self, monkeypatch):
        """Every test in this class hits the same two external seams: the
        epic/opt-out label read (`coord.github_ops.get_issue`) and the
        audit comment (`coord.github_ops.post_issue_comment`) — stubbed
        here so no test needs to re-declare them, and so a comment attempt
        is recorded (``self.comments``) instead of reaching the real `gh`
        seam `_wire_config` cannot stub (#1484)."""
        self.comments: list[tuple[str, int, str]] = []
        monkeypatch.setattr("coord.github_ops.get_issue", lambda *a, **k: {"labels": []})
        monkeypatch.setattr(
            "coord.github_ops.post_issue_comment",
            lambda repo, issue, body, **k: self.comments.append((repo, issue, body)),
        )
        self._monkeypatch = monkeypatch

    def _wire_config(self, config) -> None:
        import coord.commands._common as common

        self._monkeypatch.setattr(common, "resolve_and_load_config", lambda *a, **k: config)

    def _sweep(self, config, *, sweep_id: str):
        from coord.board_doctor_policy import AUTO_DISPATCHERS, policy_tier_of

        rows = stranded_prereq_rows(
            [QueueEntry.from_row(r) for r in state.list_drive_queue()], config=config,
        )
        return sweep(
            rows,
            tier_of=policy_tier_of,
            auto_dispatchers=AUTO_DISPATCHERS,
            alert_dispatcher=_Recorder(),
            sweep_id=sweep_id,
        )

    def test_not_enqueued_before_the_settle_window(self) -> None:
        config = self._config()
        self._wire_config(config)

        state.enqueue_drive_queue("quadraui", 2174, after=["quadraui#2172"])
        state.update_drive_queue_entry(
            "quadraui", 2174, state="waiting",
            last_reason="waiting on quadraui#2172 (open, not queued)",
        )

        report = self._sweep(config, sweep_id="sweep-1")

        [decision] = [d for d in report.decisions if d.key == "quadraui#2174"]
        assert decision.cause == CAUSE_STRANDED_PREREQ
        assert decision.action == "auto-dispatch-noop"
        assert state.get_drive_queue_entry("quadraui", 2172) is None
        assert self.comments == []

    def test_second_sweep_enqueues_at_the_dependents_position(self) -> None:
        config = self._config()
        self._wire_config(config)

        # Another row ahead of the dependent, so the dependent's own
        # position is NOT 0 — the dep must land exactly there, pushing the
        # dependent back by one, not at the front of the whole repo queue.
        state.enqueue_drive_queue("quadraui", 999)
        state.enqueue_drive_queue("quadraui", 2174, after=["quadraui#2172"])
        state.update_drive_queue_entry(
            "quadraui", 2174, state="waiting",
            last_reason="waiting on quadraui#2172 (open, not queued)",
        )
        dependent_position_before = state.get_drive_queue_entry("quadraui", 2174)["position"]

        self._sweep(config, sweep_id="sweep-1")
        report = self._sweep(config, sweep_id="sweep-2")

        [decision] = [d for d in report.decisions if d.key == "quadraui#2174"]
        assert decision.action == "auto-dispatch"

        dep_row = state.get_drive_queue_entry("quadraui", 2172)
        assert dep_row is not None
        assert dep_row["state"] == "waiting"
        assert dep_row["machine"] in ("", None)
        assert dep_row["position"] == dependent_position_before

        # `coord drive-queue list`'s own order is by position — the dep is
        # now ahead of the dependent it was stranding.
        ordered = [r["issue_number"] for r in state.list_drive_queue("quadraui")]
        assert ordered.index(2172) < ordered.index(2174)

        # The audit comment on the dependent names both issues (#3944).
        [(repo, issue, body)] = self.comments
        assert (repo, issue) == ("acme/quadraui", 2174)
        assert "quadraui#2172" in body and "quadraui#2174" in body

    def test_third_sweep_is_idempotent(self) -> None:
        config = self._config()
        self._wire_config(config)

        state.enqueue_drive_queue(
            "quadraui", 2174, after=["quadraui#2172"], machine="laptop",
        )
        state.update_drive_queue_entry(
            "quadraui", 2174, state="waiting",
            last_reason="waiting on quadraui#2172 (open, not queued)",
        )

        self._sweep(config, sweep_id="sweep-1")
        self._sweep(config, sweep_id="sweep-2")
        dep_after_first_enqueue = state.get_drive_queue_entry("quadraui", 2172)
        dependent_after_first_enqueue = state.get_drive_queue_entry("quadraui", 2174)

        # A third sweep still classifies the dependent as stranded (its
        # OWN `after=` text hasn't changed — nothing in this harness runs
        # the real tick that would flip it) — the dep is already queued,
        # so `queue_prereq` must report "left as-is", never resetting its
        # machine/after/position, and the dependent's own declared fields
        # (machine="laptop") must never be rewritten either.
        self._sweep(config, sweep_id="sweep-3")

        assert state.get_drive_queue_entry("quadraui", 2172) == dep_after_first_enqueue
        dependent_now = state.get_drive_queue_entry("quadraui", 2174)
        assert dependent_now["machine"] == "laptop"
        assert dependent_now["after_json"] == dependent_after_first_enqueue["after_json"]
        # Only the ONE enqueue (sweep-2) ever wrote a comment.
        assert len(self.comments) == 1

    def test_cross_repo_dep_lands_at_the_front_of_its_own_repo_queue(self) -> None:
        config = self._config()
        self._wire_config(config)

        # An existing backlog in the pre-req's repo — the pre-req must
        # still jump to the front, not sink behind it (same rule
        # `_queue_upstream` already applies to a blocker).
        state.enqueue_drive_queue("quadraui", 601)
        state.enqueue_drive_queue("quadraui", 602)
        state.enqueue_drive_queue("vimcode", 2141, after=["quadraui#2172"])
        state.update_drive_queue_entry(
            "vimcode", 2141, state="waiting",
            last_reason="waiting on quadraui#2172 (open, not queued)",
        )

        self._sweep(config, sweep_id="sweep-1")
        self._sweep(config, sweep_id="sweep-2")

        ordered = [r["issue_number"] for r in state.list_drive_queue("quadraui")]
        assert ordered == [2172, 601, 602]

    def test_an_epic_dep_is_never_enqueued_even_past_the_settle_window(self) -> None:
        config = self._config()
        self._wire_config(config)
        self._monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda *a, **k: {"labels": [{"name": "epic"}]},
        )

        state.enqueue_drive_queue("vimcode", 2141, after=["quadraui#2283"])
        state.update_drive_queue_entry(
            "vimcode", 2141, state="waiting",
            last_reason="waiting on quadraui#2283 (open, not queued)",
        )

        self._sweep(config, sweep_id="sweep-1")
        report = self._sweep(config, sweep_id="sweep-2")

        assert state.get_drive_queue_entry("quadraui", 2283) is None
        [decision] = [d for d in report.decisions if d.key == "vimcode#2141"]
        assert decision.cause == CAUSE_STRANDED_PREREQ_BLOCKED
        assert decision.tier == TIER_ALERT
        assert self.comments == []


# ── Merged-partial follow-through wiring (#3945) ────────────────────────────


class TestMergedPartialRows:
    """:func:`merged_partial_rows` — the `StuckRow` source that feeds
    :func:`run_followthrough_sweep`."""

    def test_a_merged_partial_entry_is_flagged(self) -> None:
        entry = QueueEntry(
            repo="quadraui", issue=2180, state=STATE_MERGED_PARTIAL,
            last_reason="merged, ISSUE_RESOLUTION: partial",
        )
        [row] = merged_partial_rows([entry])
        assert row.key == "quadraui#2180"
        assert row.queue == "drive-queue"
        assert row.cause == CAUSE_MERGED_PARTIAL
        assert row.fresh is True
        assert "last_reason=merged, ISSUE_RESOLUTION: partial" in row.evidence

    def test_a_done_or_waiting_entry_is_not_flagged(self) -> None:
        done = QueueEntry(repo="quadraui", issue=1, state="done")
        waiting = QueueEntry(repo="quadraui", issue=2, state=STATE_WAITING)
        assert merged_partial_rows([done, waiting]) == []

    def test_collect_rows_feeds_merged_partial_rows(self, monkeypatch) -> None:
        """#3945: a `merged-partial` row carries no `block_log` episode and
        no merge-queue entry, so without this wiring it is invisible to
        :func:`coord.board_doctor.collect_rows` entirely."""
        import coord.board_doctor as board_doctor_mod

        entry = QueueEntry(repo="quadraui", issue=2180, state=STATE_MERGED_PARTIAL)
        monkeypatch.setattr(board_doctor_mod, "merge_queue_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "merged_partial_rows", lambda entries: (
            merged_partial_rows(entries)
        ))
        monkeypatch.setattr(board_doctor_mod, "no_progress_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "smoke_no_verdict_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "stranded_prereq_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod.queue_diagnose, "run_pass", lambda *a, **k: [])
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
        monkeypatch.setattr("coord.commands.drive_queue._local_host_id", lambda: "host")
        monkeypatch.setattr("coord.drive.list_drive_sessions", lambda: [])
        monkeypatch.setattr(
            "coord.health.aggregate.local_fleet_health_block", lambda *a, **k: {},
        )
        monkeypatch.setattr("coord.merge_queue.load_queue", lambda: [])
        monkeypatch.setattr("coord.state.baseline_red_merge_blocked", lambda *a, **k: False)
        monkeypatch.setattr("coord.state.baseline_red_streaks", lambda: {})
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        monkeypatch.setattr("coord.state.list_drive_queue", lambda: [entry.__dict__])
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: [entry],
        )
        monkeypatch.setattr(
            "coord.drive_queue.read_systemd_max_parallel_flags", lambda: {},
        )

        config = Config(repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[])
        rows = board_doctor_mod.collect_rows(config=config)

        assert any(r.key == "quadraui#2180" and r.cause == CAUSE_MERGED_PARTIAL for r in rows)

    def test_collect_rows_prefers_live_merged_partial_over_a_stale_settled_episode(
        self, monkeypatch,
    ) -> None:
        """A `block_log` episode settled on `CAUSE_PREMISE_REFUSAL` before
        the row's PR merged with `ISSUE_RESOLUTION: partial` must not
        permanently shadow the row's own live `merged-partial` state:
        `_episode_stuck_row` suppresses the stale episode row for a key
        whose live state has moved to `merged-partial`, so the row
        surfaces under its real, current cause (and so
        `run_followthrough_sweep`, gated on
        `cause == CAUSE_MERGED_PARTIAL`, can see it)."""
        import coord.board_doctor as board_doctor_mod

        key = "quadraui#2180"
        entry = QueueEntry(
            repo="quadraui", issue=2180, state=STATE_MERGED_PARTIAL,
            last_reason="merged, ISSUE_RESOLUTION: partial",
        )
        episode = {
            "key": key,
            "state": STATE_PARKED,
            "diagnosed_cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
            "diagnosis_evidence": ("last_reason: premise-refusal park",),
            "resolved": False,
            "diagnoses": 1,
        }
        monkeypatch.setattr(board_doctor_mod, "merge_queue_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "merged_partial_rows", lambda entries: (
            merged_partial_rows(entries)
        ))
        monkeypatch.setattr(board_doctor_mod, "no_progress_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "smoke_no_verdict_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "stranded_prereq_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "branch_merged_guard_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "config_drift_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod.queue_diagnose, "run_pass", lambda *a, **k: [])
        monkeypatch.setattr(
            board_doctor_mod, "_refresh_ceiling_blocked_settled_rows",
            lambda *a, **k: ([], []),
        )
        monkeypatch.setattr("coord.block_log.episodes", lambda *a, **k: [episode])
        monkeypatch.setattr("coord.block_log.read_events", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_view_with_retry",
            lambda: (_ for _ in ()).throw(RuntimeError("no board view in this test")),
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
        monkeypatch.setattr("coord.state.list_drive_queue", lambda: [entry.__dict__])
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: [entry],
        )
        monkeypatch.setattr(
            "coord.drive_queue.read_systemd_max_parallel_flags", lambda: {},
        )

        config = Config(repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[])
        rows = board_doctor_mod.collect_rows(config=config)

        matching = [r for r in rows if r.key == key]
        assert len(matching) == 1
        assert matching[0].cause == CAUSE_MERGED_PARTIAL
        assert not any(r.cause == queue_diagnose.CAUSE_PREMISE_REFUSAL for r in rows)


# ── #4513: a `merged-partial` row whose own issue (and remainder) is
# already closed ────────────────────────────────────────────────────────


class TestMergedPartialRemainderRefs:
    """:func:`_merged_partial_remainder_refs` — the two independent
    sources :func:`run_merged_partial_remainder_done_sweep` reads a
    remainder off."""

    def test_reads_the_decision_logs_own_filed_follow_ups(self) -> None:
        decisions = [
            {
                "key": "quadraui#3669", "cause": CAUSE_MERGED_PARTIAL,
                "action": ft.ACTION_FILED, "follow_ups": [3720],
            },
        ]
        assert _merged_partial_remainder_refs(
            "quadraui#3669", None, decisions=decisions,
        ) == [("quadraui", 3720)]

    def test_ignores_a_rejected_entrys_follow_ups(self) -> None:
        """Only `ACTION_FILED`/`ACTION_ALL_LANDED` is trusted — a plan
        that was ultimately rejected names no real remainder."""
        decisions = [
            {
                "key": "quadraui#3669", "cause": CAUSE_MERGED_PARTIAL,
                "action": ft.ACTION_REJECTED, "follow_ups": [3720],
            },
        ]
        assert _merged_partial_remainder_refs(
            "quadraui#3669", None, decisions=decisions,
        ) == []

    def test_only_the_latest_entry_for_the_key_counts(self) -> None:
        """An earlier `ACTION_FILED` superseded by a later entry (for
        whatever reason) must not win just because it is the one that
        named a follow-up — the SAME "latest entry overall, not latest
        filtered by action" rule `pending_refiles` already follows."""
        decisions = [
            {
                "key": "quadraui#3669", "cause": CAUSE_MERGED_PARTIAL,
                "action": ft.ACTION_FILED, "follow_ups": [3720],
            },
            {
                "key": "quadraui#3669", "cause": CAUSE_MERGED_PARTIAL,
                "action": ft.ACTION_REJECTED, "follow_ups": [],
            },
        ]
        assert _merged_partial_remainder_refs(
            "quadraui#3669", None, decisions=decisions,
        ) == []

    def test_reads_a_hand_written_remainder_section(self) -> None:
        body = (
            "Some description.\n\n"
            "## Remainder\n\n"
            "Refiled as #3720.\n\n"
            "## Files\n- coord/x.py\n"
        )
        assert _merged_partial_remainder_refs(
            "quadraui#3669", body, decisions=[],
        ) == [("quadraui", 3720)]

    def test_a_remainder_section_can_name_a_different_repo(self) -> None:
        body = "## Remainder\nFiled as other-repo#42 instead.\n"
        assert _merged_partial_remainder_refs(
            "quadraui#3669", body, decisions=[],
        ) == [("other-repo", 42)]

    def test_combines_both_sources_without_duplicates(self) -> None:
        decisions = [
            {
                "key": "quadraui#3669", "cause": CAUSE_MERGED_PARTIAL,
                "action": ft.ACTION_FILED, "follow_ups": [3720],
            },
        ]
        body = "## Remainder\nAlso see #3720 and #3721.\n"
        assert _merged_partial_remainder_refs(
            "quadraui#3669", body, decisions=decisions,
        ) == [("quadraui", 3720), ("quadraui", 3721)]

    def test_no_body_and_no_decision_log_entry_names_nothing(self) -> None:
        assert _merged_partial_remainder_refs(
            "quadraui#3669", None, decisions=[],
        ) == []

    def test_never_names_the_row_itself(self) -> None:
        body = "## Remainder\nSee #3669 and #3720.\n"
        assert _merged_partial_remainder_refs(
            "quadraui#3669", body, decisions=[],
        ) == [("quadraui", 3720)]


class TestRunMergedPartialRemainderDoneSweep:
    """:func:`run_merged_partial_remainder_done_sweep` — removes a stale
    `merged-partial` drive-queue row once its own issue AND its
    remainder(s) are both closed. Nothing is written to GitHub; only the
    stale row is dequeued."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[])

    @staticmethod
    def _row() -> StuckRow:
        return _row("quadraui#3669", CAUSE_MERGED_PARTIAL)

    def test_removes_the_row_once_issue_and_remainder_are_both_closed(self) -> None:
        removed: list[tuple] = []
        recorded: list[dict] = []
        decisions = [
            {
                "key": "quadraui#3669", "cause": CAUSE_MERGED_PARTIAL,
                "action": ft.ACTION_FILED, "follow_ups": [3720],
            },
        ]

        results = run_merged_partial_remainder_done_sweep(
            [self._row()], config=self._config(), dry_run=False,
            issue_closed=lambda repo, issue: True,
            issue_body_fetcher=lambda repo, issue: None,
            decisions=decisions,
            remover=lambda repo, issue: (removed.append((repo, issue)), True)[1],
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "quadraui", "issue": 3669,
            "action": ACTION_MERGED_PARTIAL_REMAINDER_DONE,
            "detail": (
                "quadraui#3669: issue closed, remainder(s) quadraui#3720 "
                "also closed — removing the stale merged-partial row"
            ),
            "removed": True,
        }]
        assert removed == [("quadraui", 3669)]
        assert len(recorded) == 1
        assert recorded[0]["action"] == ACTION_MERGED_PARTIAL_REMAINDER_DONE
        assert recorded[0]["cause"] == CAUSE_MERGED_PARTIAL
        assert recorded[0]["key"] == "quadraui#3669"
        assert recorded[0]["removed"] is True

    def test_a_remover_that_confirms_nothing_removed_records_the_noop_action(self) -> None:
        """#4513 review: `remove()` can run with no exception yet report
        `removed=False` (the row was already gone, e.g. a concurrent
        `coord drive-queue remove`) — that must record a DISTINCT action
        from the confirmed-removed case, never
        `ACTION_MERGED_PARTIAL_REMAINDER_DONE`, so `run_sweep`'s
        withdrawal (gated on that exact action) never drops a row that is
        still there."""
        recorded: list[dict] = []
        decisions = [
            {
                "key": "quadraui#3669", "cause": CAUSE_MERGED_PARTIAL,
                "action": ft.ACTION_FILED, "follow_ups": [3720],
            },
        ]

        results = run_merged_partial_remainder_done_sweep(
            [self._row()], config=self._config(), dry_run=False,
            issue_closed=lambda repo, issue: True,
            issue_body_fetcher=lambda repo, issue: None,
            decisions=decisions,
            remover=lambda repo, issue: False,
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "quadraui", "issue": 3669,
            "action": ACTION_MERGED_PARTIAL_REMAINDER_NOOP,
            "detail": (
                "quadraui#3669: issue closed, remainder(s) quadraui#3720 "
                "also closed — removing the stale merged-partial row"
            ),
            "removed": False,
        }]
        assert len(recorded) == 1
        assert recorded[0]["action"] == ACTION_MERGED_PARTIAL_REMAINDER_NOOP
        assert recorded[0]["removed"] is False

    def test_a_still_open_issue_is_never_acted_on(self) -> None:
        decisions = [
            {
                "key": "quadraui#3669", "cause": CAUSE_MERGED_PARTIAL,
                "action": ft.ACTION_FILED, "follow_ups": [3720],
            },
        ]

        results = run_merged_partial_remainder_done_sweep(
            [self._row()], config=self._config(), dry_run=False,
            issue_closed=lambda repo, issue: issue != 3669,
            issue_body_fetcher=lambda repo, issue: None,
            decisions=decisions,
        )

        assert results == []

    def test_a_closed_issue_with_no_named_remainder_is_never_acted_on(self) -> None:
        results = run_merged_partial_remainder_done_sweep(
            [self._row()], config=self._config(), dry_run=False,
            issue_closed=lambda repo, issue: True,
            issue_body_fetcher=lambda repo, issue: None,
            decisions=[],
        )

        assert results == []

    def test_a_still_open_remainder_is_never_acted_on(self) -> None:
        decisions = [
            {
                "key": "quadraui#3669", "cause": CAUSE_MERGED_PARTIAL,
                "action": ft.ACTION_FILED, "follow_ups": [3720],
            },
        ]

        results = run_merged_partial_remainder_done_sweep(
            [self._row()], config=self._config(), dry_run=False,
            issue_closed=lambda repo, issue: issue != 3720,
            issue_body_fetcher=lambda repo, issue: None,
            decisions=decisions,
        )

        assert results == []

    def test_dry_run_reports_would_remove_and_writes_nothing(self) -> None:
        removed: list[tuple] = []
        recorded: list[dict] = []
        decisions = [
            {
                "key": "quadraui#3669", "cause": CAUSE_MERGED_PARTIAL,
                "action": ft.ACTION_FILED, "follow_ups": [3720],
            },
        ]

        results = run_merged_partial_remainder_done_sweep(
            [self._row()], config=self._config(), dry_run=True,
            issue_closed=lambda repo, issue: True,
            issue_body_fetcher=lambda repo, issue: None,
            decisions=decisions,
            remover=lambda repo, issue: (removed.append((repo, issue)), True)[1],
            record=lambda entry: recorded.append(entry),
        )

        assert [r["action"] for r in results] == ["would-remove"]
        assert removed == []
        assert recorded == []

    def test_a_non_merged_partial_row_is_skipped(self) -> None:
        results = run_merged_partial_remainder_done_sweep(
            [_row("quadraui#3669", queue_diagnose.CAUSE_PREMISE_REFUSAL)],
            config=self._config(), dry_run=False,
            issue_closed=lambda repo, issue: True,
            decisions=[],
        )

        assert results == []


# ── #4430: a `done` row mis-tagged before the #3863 self-heal caught it ────


class TestDoneRowsLiveAsMergedPartial:
    """:func:`_done_rows_live_as_merged_partial` — the sweep-time
    re-derivation that closes the #4430 gap: a row the #3863 race (or any
    earlier cause) wrote ``done`` instead of ``merged-partial`` stayed
    invisible to `merged_partial_rows` forever unless `coord drive-queue
    tick`'s own `#3863` self-heal happened to run first."""

    def test_a_done_row_whose_board_reads_merged_partial_is_healed(self) -> None:
        entry = QueueEntry(repo="quadraui", issue=2262, state=STATE_DONE)
        board_view = BoardView(
            issues={
                "quadraui#2262": IssueFacts(
                    known=True, merged=True, merge_resolution="partial",
                ),
            },
        )
        [healed] = _done_rows_live_as_merged_partial([entry], board_view)
        assert healed.state == STATE_MERGED_PARTIAL
        assert "corrected from a stale `done` row" in healed.last_reason

    def test_a_done_row_that_is_cleanly_resolved_is_left_alone(self) -> None:
        entry = QueueEntry(repo="quadraui", issue=1650, state=STATE_DONE)
        board_view = BoardView(
            issues={"quadraui#1650": IssueFacts(known=True, merged=True)},
        )
        assert _done_rows_live_as_merged_partial([entry], board_view) == []

    def test_a_non_done_row_is_never_considered(self) -> None:
        waiting = QueueEntry(repo="quadraui", issue=2, state=STATE_WAITING)
        board_view = BoardView(
            issues={
                "quadraui#2": IssueFacts(
                    known=True, merged=True, merge_resolution="partial",
                ),
            },
        )
        assert _done_rows_live_as_merged_partial([waiting], board_view) == []

    def test_collect_rows_surfaces_a_done_row_the_board_knows_is_merged_partial(
        self, monkeypatch,
    ) -> None:
        """The incident this closes (#4430, vimcode#2262): a drive-queue
        row stuck mis-tagged `done` must become visible to the
        `merged-partial` followthrough feed the moment `collect_rows`
        looks at it, independent of whether `coord drive-queue tick` has
        run."""
        import coord.board_doctor as board_doctor_mod

        key = "quadraui#2262"
        entry = QueueEntry(repo="quadraui", issue=2262, state=STATE_DONE)
        board_view = BoardView(
            issues={
                key: IssueFacts(known=True, merged=True, merge_resolution="partial"),
            },
        )
        monkeypatch.setattr(board_doctor_mod, "merge_queue_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "merged_partial_rows", lambda entries: (
            merged_partial_rows(entries)
        ))
        monkeypatch.setattr(board_doctor_mod, "no_progress_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "smoke_no_verdict_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "stranded_prereq_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod.queue_diagnose, "run_pass", lambda *a, **k: [])
        monkeypatch.setattr(
            board_doctor_mod, "_refresh_ceiling_blocked_settled_rows",
            lambda *a, **k: ([], []),
        )
        monkeypatch.setattr("coord.block_log.episodes", lambda *a, **k: [])
        monkeypatch.setattr("coord.block_log.read_events", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_view_with_retry",
            lambda: board_view,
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
        monkeypatch.setattr("coord.state.list_drive_queue", lambda: [entry.__dict__])
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: [entry],
        )
        monkeypatch.setattr(
            "coord.drive_queue.read_systemd_max_parallel_flags", lambda: {},
        )

        config = Config(repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[])
        rows = board_doctor_mod.collect_rows(config=config)

        matching = [r for r in rows if r.key == key]
        assert len(matching) == 1
        assert matching[0].cause == CAUSE_MERGED_PARTIAL


class TestCollectRowsOnlySweepsLiveQueueRows:
    """#4039: a row removed from the live drive-queue must stop producing
    a `StuckRow` the moment it leaves — never resurrected from a
    `block_log` episode `needs_diagnosis` has already concluded (and so
    never re-probes), which is the exact shape that kept
    quadraui#2467/#2537 showing up in every hourly sweep log for hours
    after they were removed from the queue.
    """

    def _episode(self, key: str) -> dict:
        return {
            "key": key,
            "state": STATE_PARKED,
            "diagnosed_cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
            "diagnosis_evidence": ("last_reason: premise-refusal park",),
            "resolved": False,
            "diagnoses": 1,
        }

    def _collect(self, monkeypatch, *, live_entry: QueueEntry | None) -> list[StuckRow]:
        import coord.board_doctor as board_doctor_mod

        key = "quadraui#2467"
        episode = self._episode(key)
        monkeypatch.setattr(board_doctor_mod, "merge_queue_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "merged_partial_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "no_progress_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "smoke_no_verdict_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "stranded_prereq_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "branch_merged_guard_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "config_drift_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod.queue_diagnose, "run_pass", lambda *a, **k: [])
        monkeypatch.setattr("coord.block_log.episodes", lambda *a, **k: [episode])
        monkeypatch.setattr("coord.block_log.read_events", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_view_with_retry",
            lambda: (_ for _ in ()).throw(RuntimeError("no board view in this test")),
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
        live_entries = [live_entry] if live_entry is not None else []
        monkeypatch.setattr(
            "coord.state.list_drive_queue",
            lambda: [live_entry.__dict__] if live_entry is not None else [],
        )
        monkeypatch.setattr(
            "coord.drive_queue.entries_from_rows", lambda rows: live_entries,
        )
        monkeypatch.setattr(
            "coord.drive_queue.read_systemd_max_parallel_flags", lambda: {},
        )

        config = Config(repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[])
        return board_doctor_mod.collect_rows(config=config)

    def test_a_row_removed_from_the_live_queue_yields_nothing(self, monkeypatch) -> None:
        rows = self._collect(monkeypatch, live_entry=None)

        assert rows == []

    def test_a_row_still_live_is_still_rebuilt_from_its_settled_episode(
        self, monkeypatch,
    ) -> None:
        """Control: the same settled-episode reconstruction this fix
        gates must still fire for a row that genuinely IS still in the
        queue — #4039 narrows `_episode_stuck_row`'s reach, it must not
        remove it."""
        live_entry = QueueEntry(repo="quadraui", issue=2467, state=STATE_PARKED)

        rows = self._collect(monkeypatch, live_entry=live_entry)

        assert any(
            r.key == "quadraui#2467" and r.cause == queue_diagnose.CAUSE_PREMISE_REFUSAL
            for r in rows
        )

    def test_a_row_that_went_done_is_not_rebuilt_from_its_settled_episode(
        self, monkeypatch,
    ) -> None:
        """#4135/quadraui#2825: the drive-queue row is still ON the live
        queue (so the #4039 presence check above does not drop it) but has
        since moved to `STATE_DONE` — e.g. the PR merged after `block_log`
        settled this episode's stored diagnosis. The live row's `done`
        state must win over the stale stored cause; rebuilding a stuck row
        here is exactly the "acted on state that was already settled"
        shape this issue closes."""
        live_entry = QueueEntry(repo="quadraui", issue=2467, state=STATE_DONE)

        rows = self._collect(monkeypatch, live_entry=live_entry)

        assert rows == []

    def test_a_row_that_went_merged_partial_is_not_rebuilt_from_its_settled_episode(
        self, monkeypatch,
    ) -> None:
        """Same shape as the `STATE_DONE` case above, for a row whose PR
        merged with `ISSUE_RESOLUTION: partial` after `block_log` settled
        this episode's stored `premise-refusal` diagnosis: the stale
        cause is not rebuilt here. A caller that also wires the real
        `merged_partial_rows` (see `TestMergedPartialRows`) is what then
        surfaces the row under its own, current cause instead."""
        live_entry = QueueEntry(repo="quadraui", issue=2467, state=STATE_MERGED_PARTIAL)

        rows = self._collect(monkeypatch, live_entry=live_entry)

        assert rows == []


class TestResolveTestFailureEvidence:
    """#4210's own resolver — the real, board-aware source
    `_collect_rows_with_board` reads instead of the three mappings staying
    permanently ``None`` in production."""

    def _assignment(self, issue: int, reason: str, **kw) -> Assignment:
        base = dict(
            machine_name="m1", repo_name="acme/widgets", issue_number=issue,
            issue_title="t", type="work", test_state="failed", test_reason=reason,
        )
        base.update(kw)
        return Assignment(**base)

    def test_extracts_own_and_base_failing_tests_by_repo(self) -> None:
        board = Board(
            active=[],
            completed=[
                self._assignment(
                    40, "FAILED tests/test_thin_client_board_audit.py::test_x - boom",
                ),
                self._assignment(
                    99,
                    "baseline-red (#2170), also fails on main:\n"
                    "FAILED tests/test_populated_home.py::test_y - boom",
                    test_state="skipped", test_confirmation="baseline_red",
                ),
            ],
        )

        own, base, bucket = _resolve_test_failure_evidence(board, config=None)

        assert own == {
            "acme/widgets#40": ("tests/test_thin_client_board_audit.py::test_x",),
        }
        assert base == {"acme/widgets": ("tests/test_populated_home.py::test_y",)}
        assert bucket == {}

    def test_ignores_assignments_with_no_parseable_failure(self) -> None:
        board = Board(
            active=[],
            completed=[self._assignment(40, "the build timed out, no test names here")],
        )

        own, base, bucket = _resolve_test_failure_evidence(board, config=None)

        assert own == {}
        assert base == {}
        assert bucket == {}

    def test_resolves_a_triage_bucket_only_for_a_branch_specific_ceiling_row(
        self, monkeypatch,
    ) -> None:
        calls: list[str] = []

        def _fake_triage_tier_enabled(repo_name, config):
            return True

        def _fake_triage_failure(*, evidence, failure_reason):
            calls.append(failure_reason)
            from coord.failure_triage import BUCKET_MECHANICAL, ProposedScope, TriageVerdict

            return TriageVerdict(
                bucket=BUCKET_MECHANICAL, diagnosis="d", repro_capability=None,
                proposed_scope=ProposedScope(), confidence=0.9, via="deterministic:mechanical:test",
            )

        monkeypatch.setattr(
            "coord.board_doctor_policy._triage_tier_enabled", _fake_triage_tier_enabled,
        )
        monkeypatch.setattr(
            "coord.failure_triage.triage_failure", _fake_triage_failure,
        )
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: issue_number == 40,
        )

        board = Board(
            active=[],
            completed=[
                # At the ceiling — eligible for triage.
                self._assignment(
                    40, "FAILED tests/test_thin_client_board_audit.py::test_x - boom",
                ),
                # NOT at the ceiling — must never pay for triage.
                self._assignment(
                    41, "FAILED tests/test_other.py::test_z - boom",
                ),
            ],
        )

        own, base, bucket = _resolve_test_failure_evidence(board, config=None)

        assert bucket == {"acme/widgets#40": "mechanical"}
        assert calls == ["FAILED tests/test_thin_client_board_audit.py::test_x - boom"]


class TestCollectRowsResolvesTestFailureEvidenceForRealCaller:
    """#4210: `coord.board_doctor.run_sweep` is the one production caller
    that passes ``resolve_test_failure_evidence=True`` — this drives the
    ACTUAL "subtract, not mask" fold end to end, through `collect_rows`
    against a real :class:`Board`, rather than hand-building a
    :class:`StuckRow` and calling `_reclassify_test_failed` directly (that
    coverage already lives in ``tests/test_board_doctor_policy.py``). A
    red base poisons both issues' episodes identically; only the one whose
    OWN failing test is NOT also on the base survives un-suppressed.
    """

    def _episode(self, key: str) -> dict:
        return {
            "key": key,
            "state": STATE_BLOCKED,
            "diagnosed_cause": queue_diagnose.CAUSE_CI_PENDING,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
            "diagnosis_evidence": ("last_reason: ci pending",),
            "resolved": False,
            "diagnoses": 1,
        }

    def _collect(self, monkeypatch, *, board: Board) -> list[StuckRow]:
        import coord.board_doctor as board_doctor_mod

        entries = [
            QueueEntry(repo="acme/widgets", issue=40, state=STATE_BLOCKED),
            QueueEntry(repo="acme/widgets", issue=41, state=STATE_BLOCKED),
        ]
        episodes = [self._episode("acme/widgets#40"), self._episode("acme/widgets#41")]

        monkeypatch.setattr(board_doctor_mod, "merge_queue_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "merged_partial_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "no_progress_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "smoke_no_verdict_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "stranded_prereq_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "branch_merged_guard_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod, "config_drift_rows", lambda *a, **k: [])
        monkeypatch.setattr(board_doctor_mod.queue_diagnose, "run_pass", lambda *a, **k: [])
        monkeypatch.setattr("coord.block_log.episodes", lambda *a, **k: episodes)
        monkeypatch.setattr("coord.block_log.read_events", lambda *a, **k: [])
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_view_with_retry",
            lambda: (_ for _ in ()).throw(RuntimeError("no board view in this test")),
        )
        monkeypatch.setattr("coord.commands.drive_queue._local_host_id", lambda: "host")
        monkeypatch.setattr("coord.drive.list_drive_sessions", lambda: [])
        monkeypatch.setattr(
            "coord.health.aggregate.local_fleet_health_block", lambda *a, **k: {},
        )
        monkeypatch.setattr("coord.merge_queue.load_queue", lambda: [])
        # The repo's base IS red right now (the #4202 shape: main also
        # failing on an unrelated test) — every row for this repo would be
        # folded into the collapsed baseline-red alert were it not for the
        # per-row subtraction this test exists to prove.
        monkeypatch.setattr("coord.state.baseline_red_merge_blocked", lambda *a, **k: True)
        monkeypatch.setattr(
            "coord.state.baseline_red_streaks", lambda: {"acme/widgets": 5},
        )
        # #4510: this test is about the per-row subtraction, not the live
        # base-workflow-run bypass — keep it off (and avoid a real `gh`
        # call) so this test's own streak reading is trusted unconditionally,
        # exactly like it was before #4510 existed.
        monkeypatch.setattr(
            "coord.board_doctor_policy.base_workflow_cancelled_only_rerun",
            lambda *a, **k: False,
        )
        monkeypatch.setattr("coord.state.build_board", lambda: board)
        monkeypatch.setattr(
            "coord.state.list_drive_queue", lambda: [e.__dict__ for e in entries],
        )
        monkeypatch.setattr("coord.drive_queue.entries_from_rows", lambda rows: entries)
        monkeypatch.setattr("coord.drive_queue.read_systemd_max_parallel_flags", lambda: {})
        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: False,
        )

        config = Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])
        return board_doctor_mod.collect_rows(
            config=config, resolve_test_failure_evidence=True,
        )

    def test_branch_specific_failure_survives_a_red_base_unsuppressed(
        self, monkeypatch,
    ) -> None:
        board = Board(
            active=[],
            completed=[
                # #40's own Test leg: fails on a test that is NOT also
                # failing on the base.
                Assignment(
                    machine_name="m1", repo_name="acme/widgets", issue_number=40,
                    issue_title="t", type="work", test_state="failed",
                    test_reason="FAILED tests/test_thin_client_board_audit.py::test_x - boom",
                ),
                # The base's own currently-red test, self-reported
                # baseline-red on a DIFFERENT issue's leg — real,
                # board-recorded evidence for `baseline_red_failing_tests`.
                Assignment(
                    machine_name="m1", repo_name="acme/widgets", issue_number=99,
                    issue_title="t", type="work", test_state="skipped",
                    test_reason=(
                        "baseline-red (#2170), also fails on main:\n"
                        "FAILED tests/test_populated_home.py::test_y - boom"
                    ),
                    test_confirmation="baseline_red",
                ),
                # #41's own Test leg: fails on the SAME test as the base —
                # fully explained, the acceptance case 2 shape.
                Assignment(
                    machine_name="m1", repo_name="acme/widgets", issue_number=41,
                    issue_title="t", type="work", test_state="failed",
                    test_reason="FAILED tests/test_populated_home.py::test_y - boom",
                ),
            ],
        )

        rows = self._collect(monkeypatch, board=board)

        branch_specific = next(r for r in rows if r.key == "acme/widgets#40")
        assert branch_specific.cause == CAUSE_TEST_FAILED
        assert branch_specific.suppressed is False

        base_explained = next(r for r in rows if r.key == "acme/widgets#41")
        assert base_explained.suppressed is True


class TestIdleFleetRootRows:
    """A repo with 0 `running` drive-queue rows collapses every row that
    is merely cascading off an unsatisfied ``after=`` down to just the
    root(s) actually stuck, one :class:`StuckRow` per root — never one
    per dependent."""

    def _parked_root(self, repo: str, issue: int) -> QueueEntry:
        from coord.models import PREMISE_REFUSAL_MARKER

        return QueueEntry(
            repo=repo, issue=issue, state=STATE_PARKED,
            last_reason=f"blocked {PREMISE_REFUSAL_MARKER} missing prerequisite",
        )

    def _waiting_dependent(self, repo: str, issue: int, root: QueueEntry) -> QueueEntry:
        """A row chained behind a `parked` root — `_resolve_prereqs`
        leaves this `waiting`, never `blocked` (real production text)."""
        return QueueEntry(
            repo=repo, issue=issue, state=STATE_WAITING, after=(root.key,),
            last_reason=f"waiting on {root.key} (queued, {root.state})",
        )

    def test_two_parked_roots_with_24_waiting_dependents_yield_two_alerts(self) -> None:
        """The 2026-11-19 quadraui incident shape: two `parked` roots, 24
        rows chained behind them left `waiting` (never `blocked`) — the
        repo has 0 `running` rows, so it is idle, and the root alert must
        still fire despite every dependent reading `waiting`."""
        repo = "quadraui"
        root_a = self._parked_root(repo, 2695)
        root_b = self._parked_root(repo, 2531)
        entries = [root_a, root_b]
        for i in range(24):
            root = root_a if i % 2 == 0 else root_b
            entries.append(self._waiting_dependent(repo, 3000 + i, root))

        alerts = idle_fleet_root_rows(entries)

        assert len(entries) == 26
        assert {a.key for a in alerts} == {root_a.key, root_b.key}
        assert all(a.queue == IDLE_FLEET_ROOT_QUEUE for a in alerts)
        assert all(a.cause == queue_diagnose.CAUSE_PREMISE_REFUSAL for a in alerts)
        for alert in alerts:
            assert any("0 running drive-queue rows" in e for e in alert.evidence)
            assert any("12 row(s) queued behind this root" in e for e in alert.evidence)

    def test_a_removed_row_yields_nothing(self) -> None:
        """A row no longer in *entries* — removed from the live queue —
        leaves no trace at all, root or dependent."""
        assert idle_fleet_root_rows([]) == []

    def test_a_repo_with_a_running_row_is_not_idle(self) -> None:
        repo = "quadraui"
        root = self._parked_root(repo, 2695)
        busy = QueueEntry(repo=repo, issue=1, state=STATE_RUNNING)
        dep = self._waiting_dependent(repo, 2, root)

        assert idle_fleet_root_rows([root, busy, dep]) == []

    def test_a_blocked_root_whose_dependents_cascade_to_blocked_yields_one_alert(
        self,
    ) -> None:
        """A `blocked` (not `parked`) root's dependents DO cascade to
        `blocked` themselves (`_resolve_prereqs`'s unsatisfiable verdict),
        but each carries the cascade's own ``it will never satisfy`` text
        — never the root's — so only the root itself qualifies."""
        from coord.models import PREMISE_REFUSAL_MARKER

        repo = "quadraui"
        root = QueueEntry(
            repo=repo, issue=2695, state=STATE_BLOCKED,
            last_reason=f"blocked {PREMISE_REFUSAL_MARKER} missing prerequisite",
        )
        dep = QueueEntry(
            repo=repo, issue=3000, state=STATE_BLOCKED, after=(root.key,),
            last_reason=f"pre-req {root.key} is queued but {root.state} — it will never satisfy",
        )

        alerts = idle_fleet_root_rows([root, dep])

        assert [a.key for a in alerts] == [root.key]
        assert alerts[0].cause == queue_diagnose.CAUSE_PREMISE_REFUSAL

    def test_a_cause_this_epic_already_auto_fixes_is_not_double_alerted(self) -> None:
        """`CAUSE_NEVER_DISPATCHED` already has a registered `requeue`
        handler (`coord.board_doctor_policy`'s mechanical tier) that acts
        on the root directly — a second, redundant page adds nothing."""
        repo = "quadraui"
        # No terminal-park marker, no attempts — the plain #2944
        # never-dispatched shape.
        root = QueueEntry(repo=repo, issue=2695, state=STATE_PARKED)

        assert idle_fleet_root_rows([root]) == []

    def test_a_permanent_block_marker_still_alerts(self) -> None:
        """A #1844/#2019/#2972/#3522 permanent block is exactly the shape
        "no handler in this epic will fix automatically" describes — it
        must not be excluded the way `coord.drive_queue.
        is_unreachable_wait_shape` excludes it for its OWN (different)
        purpose."""
        repo = "quadraui"
        root = QueueEntry(
            repo=repo, issue=2695, state=STATE_BLOCKED, attempts=1,
            last_reason="guard refused the relaunch (#1844)",
        )
        diagnosed_row = StuckRow(
            queue="drive-queue", key=root.key, state=STATE_BLOCKED,
            cause=queue_diagnose.CAUSE_GATE_BLOCKED, confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=("guard refused the relaunch (#1844)",), fresh=True,
        )

        alerts = idle_fleet_root_rows([root], [diagnosed_row])

        assert [a.key for a in alerts] == [root.key]
        assert alerts[0].cause == queue_diagnose.CAUSE_GATE_BLOCKED

    def test_an_exhausted_investigate_tier_cause_still_alerts_via_its_2972_marker(
        self,
    ) -> None:
        """`CAUSE_CI_RED` has its own investigate-tier auto fix-it-leg
        handler (`default_tier_of` reads it as auto) — but once that
        handler's own retry budget is exhausted, `coord.drive_queue`'s
        #2972 fix-round-ceiling writer stamps its marker straight into
        `last_reason`, superseding the plain "still red" text. The
        normally-auto cause must not keep this root unpaged once that
        marker is present — the handler that cause names has, in fact,
        already given up on this exact row."""
        repo = "quadraui"
        root = QueueEntry(
            repo=repo, issue=2695, state=STATE_BLOCKED, attempts=5,
            last_reason="fix-round ceiling reached across relaunches (#2972): still ci-red",
        )
        diagnosed_row = StuckRow(
            queue="drive-queue", key=root.key, state=STATE_BLOCKED,
            cause=queue_diagnose.CAUSE_CI_RED, confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=("the required check is still red",), fresh=True,
        )
        assert default_tier_of(queue_diagnose.CAUSE_CI_RED) == TIER_AUTO

        alerts = idle_fleet_root_rows([root], [diagnosed_row])

        assert [a.key for a in alerts] == [root.key]
        assert alerts[0].cause == queue_diagnose.CAUSE_CI_RED

    def test_a_repo_with_no_rows_at_all_is_not_idle(self) -> None:
        repo = "quadraui"
        done = QueueEntry(repo=repo, issue=1, state="done")

        assert idle_fleet_root_rows([done]) == []

    def test_a_baseline_red_repo_is_skipped_in_favor_of_the_repo_wide_alert(self) -> None:
        """`baseline_red_rows` already files the one repo-wide alert a
        streak-blocked repo needs — this must not also fire a second,
        fallback-classified page for the same repo."""
        repo = "quadraui"
        root = self._parked_root(repo, 2695)

        assert idle_fleet_root_rows([root], blocked_streaks={repo: 5}) == []


class TestPostIdleFleetRootAlert:
    """#4039: :func:`coord.notify.post_idle_fleet_root_alert` — the
    delivery half, independent of `drive_escalations`."""

    def _row(self) -> StuckRow:
        return StuckRow(
            queue=IDLE_FLEET_ROOT_QUEUE, key="quadraui#2695", state=STATE_PARKED,
            cause=queue_diagnose.CAUSE_PREMISE_REFUSAL,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
            evidence=("quadraui: 0 running/waiting drive-queue rows", "12 row(s) queued behind this root"),
        )

    def test_writes_a_drive_escalation_the_notifier_will_page_on(self) -> None:
        """The write goes through `write_drive_escalation` — the SAME
        path `coord.notifier.collect.halted_drives` reads to build the
        actual ntfy push, unlike a GitHub issue comment, which pages
        nobody."""
        from coord import notify

        result = notify.post_idle_fleet_root_alert(self._row())

        assert result is True
        escalation = state.get_drive_escalation("(idle-fleet-root:quadraui)", 2695)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:idle-fleet-root"
        assert "premise-refusal" in escalation["reason"]
        assert "12 row(s) queued behind this root" in escalation["reason"]

    def test_does_not_collide_with_the_roots_own_ordinary_escalation(self) -> None:
        """The root's own ``(repo, issue)`` already owns a
        `board-doctor:drive-queue` escalation slot — writing the
        idle-fleet-root alert must land under its OWN synthetic key,
        never overwrite that row."""
        from coord import notify

        state.record_drive_escalation(
            "quadraui", 2695,
            stage="board-doctor:drive-queue",
            reason="board-doctor: drive-queue row stuck",
            gate_readings="queue=drive-queue | cause=premise-refusal",
            proposed_command="coord drive-queue list --repo quadraui",
        )

        result = notify.post_idle_fleet_root_alert(self._row())

        assert result is True
        own_row_escalation = state.get_drive_escalation("quadraui", 2695)
        assert own_row_escalation is not None
        assert own_row_escalation["stage"] == "board-doctor:drive-queue"
        root_alert = state.get_drive_escalation("(idle-fleet-root:quadraui)", 2695)
        assert root_alert is not None
        assert root_alert["stage"] == "board-doctor:idle-fleet-root"

    def test_an_unparseable_key_returns_false_not_an_exception(self) -> None:
        from coord import notify

        bad_row = StuckRow(
            queue=IDLE_FLEET_ROOT_QUEUE, key="not-a-repo-issue-key", state=STATE_PARKED,
            cause=queue_diagnose.CAUSE_PREMISE_REFUSAL,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
        )

        assert notify.post_idle_fleet_root_alert(bad_row) is False

    def test_a_failed_write_returns_false_not_an_exception(self, monkeypatch) -> None:
        from coord import notify

        def _raise(*a, **k):
            raise RuntimeError("db exploded")

        monkeypatch.setattr("coord.state.record_drive_escalation", _raise)

        assert notify.post_idle_fleet_root_alert(self._row()) is False


class TestRunSweepRoutesIdleFleetRootAlerts:
    """`run_sweep`'s own `_route_alert` wrapper: an `idle-fleet-root` row
    must reach `coord.notify.post_idle_fleet_root_alert`, never the
    ordinary *alert_dispatcher* — and every other row must still reach
    *alert_dispatcher* unchanged."""

    def test_idle_fleet_root_row_routes_to_the_notify_alert(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod
        from coord import notify

        captured: dict = {}

        def _fake_sweep(rows, **kwargs):
            captured.update(kwargs)
            return board_doctor_mod.SweepReport(sweep_id="s1")

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([], Board()),
        )
        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        notify_calls: list = []
        monkeypatch.setattr(
            notify, "post_idle_fleet_root_alert",
            lambda row: notify_calls.append(row) or True,
        )
        ordinary_calls: list = []

        board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            alert_dispatcher=lambda row: ordinary_calls.append(row) or True,
        )

        root_row = StuckRow(
            queue=IDLE_FLEET_ROOT_QUEUE, key="quadraui#2695", state=STATE_PARKED,
            cause=queue_diagnose.CAUSE_PREMISE_REFUSAL,
            confidence=queue_diagnose.CONFIDENCE_HIGH,
        )
        drive_row = _row("quadraui#1", "merge-conflict")

        assert captured["alert_dispatcher"](root_row) is True
        assert notify_calls == [root_row]
        assert ordinary_calls == []

        assert captured["alert_dispatcher"](drive_row) is True
        assert ordinary_calls == [drive_row]

    def test_no_dispatcher_means_no_routing_wrapper(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        captured: dict = {}

        def _fake_sweep(rows, **kwargs):
            captured.update(kwargs)
            return board_doctor_mod.SweepReport(sweep_id="s1")

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([], Board()),
        )
        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        board_doctor_mod.run_sweep(config=Config(repos=[], machines=[]))

        assert captured["alert_dispatcher"] is None


class TestBuildPartialMerge:
    """:func:`build_partial_merge` — the real (best-effort)
    :class:`~coord.board_doctor_followthrough.PartialMerge` builder."""

    def test_pulls_issue_epic_and_resolution_text(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        def fake_get_issue(repo, number):
            if number == 101:
                return {
                    "number": 101, "title": "Do A and B", "body": "Do A. Do B.",
                    "milestone": {"title": "M1"},
                }
            if number == 50:
                return {"number": 50, "title": "Epic", "body": "## Work order\n- #101\n"}
            raise AssertionError(f"unexpected issue number {number}")

        monkeypatch.setattr("coord.github_ops.get_issue", fake_get_issue)
        monkeypatch.setattr(
            "coord.github_ops.get_issue_parent", lambda repo, number: {"number": 50},
        )
        monkeypatch.setattr(
            "coord.github_ops.get_repo_file", lambda repo, path, branch="develop": "rules",
        )

        board = Board(completed=[
            Assignment(
                machine_name="m", repo_name="quadraui", issue_number=101,
                issue_title="Do A and B", type="work", status="done",
                completion_summary="ISSUE_RESOLUTION: partial — B remains",
            ),
        ])

        partial = board_doctor_mod.build_partial_merge(
            "quadraui", 101, config=Config(repos=[], machines=[]), board=board,
        )

        assert partial.repo_name == "quadraui" and partial.issue_number == 101
        assert partial.title == "Do A and B"
        assert partial.epic_number == 50
        assert "## Work order" in partial.epic_body
        assert partial.resolution_text == "ISSUE_RESOLUTION: partial — B remains"
        assert partial.milestone == "M1"
        assert partial.claude_md == "rules"

    def test_degrades_gracefully_without_epic_or_claude_md(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda repo, number: {"number": number, "title": "T", "body": "B"},
        )
        monkeypatch.setattr(
            "coord.github_ops.get_issue_parent", lambda repo, number: None,
        )
        monkeypatch.setattr(
            "coord.github_ops.get_repo_file",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no CLAUDE.md")),
        )

        partial = board_doctor_mod.build_partial_merge(
            "quadraui", 42, config=Config(repos=[], machines=[]), board=Board(),
        )

        assert partial.epic_number is None and partial.epic_body == ""
        assert partial.claude_md == "" and partial.resolution_text == ""

    def test_epic_candidates_from_milestone_when_no_live_parent(self, monkeypatch) -> None:
        """No live sub-issue parent: every open ``epic``-labelled issue under
        the row's milestone becomes a candidate, excluding the row itself,
        non-epic issues, and any candidate whose body read fails."""
        import coord.board_doctor as board_doctor_mod

        epic = [{"name": "epic"}]
        bodies = {40: "## Sub-issues\n- [ ] #4314\n", 41: "other epic"}

        def fake_get_issue(repo, number):
            if number == 4314:
                return {
                    "number": 4314, "title": "T", "body": "B",
                    "milestone": {"title": "M85"},
                }
            if number == 42:
                raise RuntimeError("unreadable")
            return {"number": number, "body": bodies[number]}

        ms_calls: list[tuple[str, str]] = []

        def fake_ms_issues(repo, title, *, state="all"):
            ms_calls.append((title, state))
            return [
                {"number": 4314, "labels": epic},
                {"number": 40, "labels": epic},
                {"number": 41, "labels": [{"name": "bug"}, {"name": "epic"}]},
                {"number": 42, "labels": epic},
                {"number": 43, "labels": [{"name": "bug"}]},
            ]

        monkeypatch.setattr("coord.github_ops.get_issue", fake_get_issue)
        monkeypatch.setattr("coord.github_ops.get_issue_parent", lambda repo, number: None)
        monkeypatch.setattr("coord.github_ops.get_milestone_issues", fake_ms_issues)
        monkeypatch.setattr("coord.github_ops.get_repo_file", lambda *a, **k: "")

        partial = board_doctor_mod.build_partial_merge(
            "quadraui", 4314, config=Config(repos=[], machines=[]), board=Board(),
        )

        assert ms_calls == [("M85", "open")]
        assert [(c.number, c.body) for c in partial.epic_candidates] == [
            (40, bodies[40]), (41, bodies[41]),
        ]
        assert partial.epic_number is None

    def test_no_epic_candidates_when_live_parent_or_milestone_read_fails(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda repo, number: {
                "number": number, "title": "T", "body": "B",
                "milestone": {"title": "M85"},
            },
        )
        monkeypatch.setattr("coord.github_ops.get_repo_file", lambda *a, **k: "")
        monkeypatch.setattr(
            "coord.github_ops.get_milestone_issues",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("gh down")),
        )
        monkeypatch.setattr("coord.github_ops.get_issue_parent", lambda repo, number: None)
        partial = board_doctor_mod.build_partial_merge(
            "quadraui", 7, config=Config(repos=[], machines=[]), board=Board(),
        )
        assert partial.epic_candidates == ()

        def must_not_call(*a, **k):
            raise AssertionError("milestone lookup must be skipped with a live parent")

        monkeypatch.setattr("coord.github_ops.get_milestone_issues", must_not_call)
        monkeypatch.setattr(
            "coord.github_ops.get_issue_parent", lambda repo, number: {"number": 50},
        )
        partial = board_doctor_mod.build_partial_merge(
            "quadraui", 7, config=Config(repos=[], machines=[]), board=Board(),
        )
        assert partial.epic_number == 50 and partial.epic_candidates == ()


class _FakeFollowThroughWriter:
    def __init__(self) -> None:
        self.closed: list[int] = []
        self.comments: list[tuple[int, str]] = []

    def create_issue(self, repo_name, *, title, body, milestone):
        return 999

    def add_child(self, repo_name, *, epic, child, after):
        pass

    def get_issue_body(self, repo_name, number):
        return ""

    def set_issue_body(self, repo_name, number, body):
        pass

    def close_issue(self, repo_name, number, *, comment):
        self.closed.append(number)

    def comment_issue(self, repo_name, number, *, body):
        self.comments.append((number, body))


class TestRunFollowthroughSweep:
    """:func:`run_followthrough_sweep` — the production wiring between a
    `merged-partial` :class:`StuckRow` and
    :func:`coord.board_doctor_followthrough.run_followthrough`."""

    @staticmethod
    def _config(*, opted_in: bool = True) -> Config:
        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(followthrough=opted_in),
        )
        return Config(repos=[repo], machines=[])

    @staticmethod
    def _fake_plan_leg(plan: dict):
        import json as _json

        def leg(prompt, *, partial, config):
            return ft.PlanLegResult(
                assignment_id="plan-1",
                output="```json\n" + _json.dumps(plan) + "\n```",
            )
        return leg

    ALL_LANDED_PLAN = {
        "items": [{"item": "A", "verified_still_missing": False, "evidence": "a.py:1"}],
        "follow_ups": [],
    }

    #: #4457: a confirmed `BLOCKED_ON_UPSTREAM` gap means the remainder is
    #: NOT landed — `validate_plan` rejects `ALL_LANDED_PLAN` for one, so
    #: the upstream-blocked tests below need a plan that actually files a
    #: follow-up instead.
    UPSTREAM_FOLLOWUP_PLAN = {
        "items": [{"item": "B", "verified_still_missing": True, "evidence": "needs upstream"}],
        "follow_ups": [{"key": "a", "title": "t1", "body": ""}],
    }

    def _row(self, issue: int = 2180) -> StuckRow:
        return StuckRow(
            queue="drive-queue", key=f"quadraui#{issue}", state=STATE_MERGED_PARTIAL,
            cause=CAUSE_MERGED_PARTIAL, confidence="high",
        )

    def _stub_build_partial_merge(self, monkeypatch, *, epic_body: str = "") -> None:
        monkeypatch.setattr(
            "coord.board_doctor.build_partial_merge",
            lambda repo_name, issue_number, *, config, board: ft.PartialMerge(
                repo_name=repo_name, issue_number=issue_number, title="T", body="B",
                epic_body=epic_body,
            ),
        )

    def test_eligible_row_runs_followthrough_and_closes(self, monkeypatch) -> None:
        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        writer = _FakeFollowThroughWriter()

        dispositions = run_followthrough_sweep(
            [self._row()],
            config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(self.ALL_LANDED_PLAN),
            writer=writer,
            issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_ALL_LANDED
        assert writer.closed == [2180]

    def test_dry_run_writes_nothing(self, monkeypatch) -> None:
        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        writer = _FakeFollowThroughWriter()

        dispositions = run_followthrough_sweep(
            [self._row()],
            config=self._config(),
            dry_run=True,
            plan_leg_dispatcher=self._fake_plan_leg(self.ALL_LANDED_PLAN),
            writer=writer,
            issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        assert dispositions[0].dry_run is True
        assert writer.closed == []

    def test_a_row_not_cause_merged_partial_is_skipped(self, monkeypatch) -> None:
        other_row = StuckRow(
            queue="drive-queue", key="quadraui#9", state="blocked",
            cause="merge-conflict", confidence="high",
        )
        dispositions = run_followthrough_sweep(
            [other_row], config=self._config(), issue_open=lambda r, n: True,
        )
        assert dispositions == []

    def test_a_suppressed_row_is_skipped(self, monkeypatch) -> None:
        row = replace(self._row(), suppressed=True)
        dispositions = run_followthrough_sweep(
            [row], config=self._config(), issue_open=lambda r, n: True,
        )
        assert dispositions == []

    def test_a_repo_without_opt_in_is_skipped(self, monkeypatch) -> None:
        dispositions = run_followthrough_sweep(
            [self._row()], config=self._config(opted_in=False),
            issue_open=lambda r, n: True,
        )
        assert dispositions == []

    def test_an_already_closed_issue_is_skipped(self, monkeypatch) -> None:
        dispositions = run_followthrough_sweep(
            [self._row()], config=self._config(), issue_open=lambda r, n: False,
        )
        assert dispositions == []

    def test_a_flaky_open_check_does_not_sink_the_sweep(self, monkeypatch) -> None:
        def boom(repo, number):
            raise RuntimeError("gh timeout")

        dispositions = run_followthrough_sweep(
            [self._row()], config=self._config(), issue_open=boom,
        )
        assert dispositions == []

    def test_max_rows_bounds_dispatches_per_sweep(self, monkeypatch) -> None:
        """#3945 review: without a ceiling, N eligible rows in one sweep
        means N serialized 20-minute plan legs. A row past *max_rows* is
        simply left for the next sweep — no disposition, no alert."""
        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        writer = _FakeFollowThroughWriter()
        rows = [self._row(2180), self._row(2181), self._row(2182)]

        dispositions = run_followthrough_sweep(
            rows, config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(self.ALL_LANDED_PLAN),
            writer=writer, issue_open=lambda repo, number: True,
            max_rows=2,
        )

        assert len(dispositions) == 2
        assert {d.issue_number for d in dispositions} == {2180, 2181}

    # ── #4079c review: upstream-parked rows don't loop or starve the sweep

    _UPSTREAM_RESOLUTION = (
        "ISSUE_RESOLUTION: partial — blocked on upstream (BLOCKED_ON_UPSTREAM above)\n\n"
        "BLOCKED_ON_UPSTREAM: quadracalc: some gap\nsome detail\n"
    )

    def _stub_build_partial_merge_upstream(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.board_doctor.build_partial_merge",
            lambda repo_name, issue_number, *, config, board: ft.PartialMerge(
                repo_name=repo_name, issue_number=issue_number, title="T", body="B",
                resolution_text=self._UPSTREAM_RESOLUTION,
            ),
        )

    def _stub_process_upstream_gaps_filed(self, monkeypatch, *, number: int = 9100) -> None:
        monkeypatch.setattr(
            "coord.board_doctor._process_upstream_gaps_for_followthrough",
            lambda final_message, *, config, repo_name, issue_number: [
                SimpleNamespace(
                    gap=SimpleNamespace(repo="quadracalc", title="some gap"),
                    status="filed", number=number, detail="", parked=False,
                    upstream_repo="quadracalc",
                ),
            ],
        )

    def test_upstream_blocked_row_counts_as_a_dispatch_slot_once_filed(
        self, monkeypatch,
    ) -> None:
        """#4457: an upstream-blocked row no longer short-circuits before
        the plan leg forever — once its gap is filed/linked it falls
        through into the ordinary plan-leg flow and resolves, so it counts
        toward `max_rows` exactly like any other dispatched row (unlike
        `ACTION_ALREADY_COVERED`, which truly never resolves on its own)."""
        self._stub_build_partial_merge_upstream(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        self._stub_process_upstream_gaps_filed(monkeypatch)
        writer = _FakeFollowThroughWriter()
        rows = [self._row(2180), self._row(2181)]

        dispositions = run_followthrough_sweep(
            rows, config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(self.UPSTREAM_FOLLOWUP_PLAN),
            writer=writer, issue_open=lambda repo, number: True,
            max_rows=1,
        )

        # The cap stopped the sweep after the first row — the second is
        # left for the next sweep, same as `test_max_rows_bounds_dispatches
        # _per_sweep` for an ordinary row.
        assert len(dispositions) == 1
        assert dispositions[0].issue_number == 2180
        assert dispositions[0].action == ft.ACTION_FILED
        assert writer.closed == [2180]
        # The upstream-gap note is folded into the close comment, not
        # posted as its own comment (#4457).
        assert writer.comments == []

    def test_upstream_blocked_row_recorded_before_the_rework_is_migrated(
        self, monkeypatch,
    ) -> None:
        """Migration (#4457): a row whose LATEST decision-log entry already
        reads `ACTION_UPSTREAM_PARKED` from before this rework is not
        skipped forever — the very next sweep that re-selects the same
        still-open, still-eligible row just runs the ordinary flow again
        and resolves it, same as a row with no such history."""
        self._stub_build_partial_merge_upstream(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        self._stub_process_upstream_gaps_filed(monkeypatch)
        state.record_board_doctor_decision({
            "queue": "drive-queue",
            "key": "quadraui#2180",
            "cause": CAUSE_MERGED_PARTIAL,
            "action": ft.ACTION_UPSTREAM_PARKED,
            "dry_run": False,
            "plan_leg_assignment_id": None,
            "follow_ups": [],
            "follow_up_keys": {},
            "deduped": {},
            "queued": {},
            "reasons": [],
            "evidence": [],
        })
        writer = _FakeFollowThroughWriter()

        dispositions = run_followthrough_sweep(
            [self._row(2180)], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(self.UPSTREAM_FOLLOWUP_PLAN),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_FILED
        assert writer.closed == [2180]
        # The upstream-gap note is folded into the close comment, not
        # posted as its own comment (#4457).
        assert writer.comments == []

    def test_upstream_blocked_row_all_landed_plan_does_not_close_the_parent(
        self, monkeypatch,
    ) -> None:
        """#4457 review: a confirmed `BLOCKED_ON_UPSTREAM` gap must never
        close the parent on the strength of a plan that reports everything
        already landed — that plan files no follow-up, so the just-
        confirmed upstream dependency would have nothing left waiting on
        it. Rejected instead, same as any other invalid plan."""
        self._stub_build_partial_merge_upstream(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        self._stub_process_upstream_gaps_filed(monkeypatch)
        writer = _FakeFollowThroughWriter()

        dispositions = run_followthrough_sweep(
            [self._row(2180)], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(self.ALL_LANDED_PLAN),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_REJECTED
        assert writer.closed == []
        assert writer.comments == []

    # ── #3945 review: the #3864 acceptance cases through the WIRED path,
    # exercising `run_followthrough_sweep`'s own `cap`/`backends`/
    # `epic_exists`/`milestone_exists` arguments rather than only
    # `validate_plan`/`run_followthrough` directly — this is exactly where
    # the `epic_exists` arity bug hid (a plan setting `fu.epic` never ran
    # through this function before).

    def test_over_cap_plan_rejects_through_the_wired_path(self, monkeypatch) -> None:
        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        writer = _FakeFollowThroughWriter()
        config = replace(
            self._config(), board_doctor=BoardDoctorConfig(followthrough_cap=1),
        )
        plan = {
            "items": [{"item": "B", "verified_still_missing": True}],
            "follow_ups": [
                {"key": "a", "title": "t1", "body": ""},
                {"key": "b", "title": "t2", "body": ""},
            ],
        }

        dispositions = run_followthrough_sweep(
            [self._row()], config=config,
            plan_leg_dispatcher=self._fake_plan_leg(plan),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_REJECTED
        assert any("over the per-issue cap of 1" in r for r in dispositions[0].reasons)
        assert writer.closed == []

    def test_cross_backend_plan_rejects_through_the_wired_path(self, monkeypatch) -> None:
        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        writer = _FakeFollowThroughWriter()
        config = replace(
            self._config(),
            preflight_guard=PreflightGuardConfig(
                repos={
                    "quadraui": PreflightGuardRepoConfig(backends=("gtk", "tui", "cocoa")),
                },
            ),
        )
        plan = {
            "items": [{"item": "B", "verified_still_missing": True}],
            "follow_ups": [{"key": "x", "title": "Port B to gtk and tui", "body": "both"}],
        }

        dispositions = run_followthrough_sweep(
            [self._row()], config=config,
            plan_leg_dispatcher=self._fake_plan_leg(plan),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_REJECTED
        assert any("crosses backends (gtk, tui)" in r for r in dispositions[0].reasons)
        assert writer.closed == []

    def test_epic_missing_rejects_through_the_wired_path(self, monkeypatch) -> None:
        """#3945 review: `epic_exists` is wired with the fixed arity
        (`epic_exists(fu.epic)`, one arg) and addressed by the repo's
        GitHub slug, never the local repo name."""
        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        writer = _FakeFollowThroughWriter()
        seen_repos: list[str] = []

        def fake_get_issue(repo_name, issue_number):
            seen_repos.append(repo_name)
            return {} if issue_number == 999 else {"number": issue_number}

        monkeypatch.setattr("coord.github_ops.get_issue", fake_get_issue)
        plan = {
            "items": [{"item": "B", "verified_still_missing": True}],
            "follow_ups": [
                {"key": "a", "title": "t1", "body": "", "epic": 999},
            ],
        }

        dispositions = run_followthrough_sweep(
            [self._row()], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(plan),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_REJECTED
        assert any("epic #999 does not exist" in r for r in dispositions[0].reasons)
        assert writer.closed == []
        # Addressed GitHub by the SLUG (`acme/quadraui`), never the local
        # `coordinator.yml` name (`quadraui`).
        assert seen_repos and all(r == "acme/quadraui" for r in seen_repos)

    def test_after_edge_to_closed_issue_dropped_through_the_wired_path(
        self, monkeypatch,
    ) -> None:
        """#4293: `issue_closed` is forwarded to `run_followthrough` as its
        own `issue_closed` — a follow-up's `after` edge naming an issue
        this confirms CLOSED is dropped rather than rejecting the whole
        plan over it not being declared in the epic's `## Work order`."""
        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        writer = _FakeFollowThroughWriter()
        plan = {
            "items": [{"item": "B", "verified_still_missing": True}],
            "follow_ups": [
                {"key": "a", "title": "t1", "body": "", "after": ["#4270"]},
            ],
        }

        dispositions = run_followthrough_sweep(
            [self._row()], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(plan),
            writer=writer, issue_open=lambda repo, number: True,
            issue_closed=lambda repo, number: number == 4270,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_FILED
        assert any(
            "4270" in r and "dropped" in r for r in dispositions[0].reasons
        ), dispositions[0].reasons
        assert writer.closed == [2180]

    def test_milestone_missing_rejects_through_the_wired_path(self, monkeypatch) -> None:
        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        writer = _FakeFollowThroughWriter()
        seen_repos: list[str] = []

        def fake_get_repo_milestones(repo_name, state="open"):
            seen_repos.append(repo_name)
            return [{"title": "M1"}]

        monkeypatch.setattr("coord.github_ops.get_repo_milestones", fake_get_repo_milestones)
        plan = {
            "items": [{"item": "B", "verified_still_missing": True}],
            "follow_ups": [
                {"key": "a", "title": "t1", "body": "", "milestone": "nope"},
            ],
        }

        dispositions = run_followthrough_sweep(
            [self._row()], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(plan),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_REJECTED
        assert any("milestone 'nope' does not exist" in r for r in dispositions[0].reasons)
        assert writer.closed == []
        assert seen_repos and all(r == "acme/quadraui" for r in seen_repos)

    def test_depth_limit_pages_through_the_wired_path(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.board_doctor.build_partial_merge",
            lambda repo_name, issue_number, *, config, board: ft.PartialMerge(
                repo_name=repo_name, issue_number=issue_number, title="T",
                body=f"B\n{ft.FOLLOWTHROUGH_MARKER.format(issue=1)}",
            ),
        )
        monkeypatch.setattr("coord.state.build_board", lambda: Board())
        writer = _FakeFollowThroughWriter()
        paged: list[tuple[str, str]] = []
        monkeypatch.setattr(
            "coord.board_doctor._followthrough_notify",
            lambda repo, number, stage, subject, body: paged.append((stage, subject)),
        )

        def boom_plan_leg(prompt, *, partial, config):
            raise AssertionError("must not dispatch a plan leg for a depth-limited row")

        dispositions = run_followthrough_sweep(
            [self._row()], config=self._config(),
            plan_leg_dispatcher=boom_plan_leg,
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_DEPTH_PAGED
        assert writer.closed == []
        assert len(paged) == 1 and "followthrough-page" in paged[0][0]


class TestRunSweepFollowthroughWiring:
    """:func:`run_sweep`'s own split: `merged-partial` rows never reach
    :func:`sweep`'s tier loop — they're resolved by *followthrough_sweep*
    instead and reported separately."""

    def test_merged_partial_rows_bypass_the_tier_loop(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        rows = [
            _row("quadraui#1", "merge-conflict"),
            self_row := StuckRow(
                queue="drive-queue", key="quadraui#2180", state=STATE_MERGED_PARTIAL,
                cause=CAUSE_MERGED_PARTIAL, confidence="high",
            ),
        ]
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: (rows, Board()),
        )

        captured_followthrough_rows: list = []
        captured_board = []

        def _fake_followthrough_sweep(ft_rows, *, config, board, dry_run):
            captured_followthrough_rows.extend(ft_rows)
            captured_board.append(board)
            return ["sentinel-disposition"]

        config = Config(repos=[], machines=[])
        report = board_doctor_mod.run_sweep(
            config=config,
            tier_of=lambda cause: TIER_ALERT,
            alert_dispatcher=lambda row: True,
            followthrough_sweep=_fake_followthrough_sweep,
        )

        # Only the non-merged-partial row went through the tier loop.
        assert [d.key for d in report.decisions] == ["quadraui#1"]
        # The merged-partial row was handed to the dedicated pass instead.
        assert captured_followthrough_rows == [self_row]
        assert report.followthrough == ["sentinel-disposition"]
        # Still counted for the "nothing stuck" honesty check (#3758).
        assert report.rows_observed == 2
        # The SAME Board `_collect_rows_with_board` already built is handed
        # to the followthrough pass — never a second `build_board` read.
        assert len(captured_board) == 1 and isinstance(captured_board[0], Board)

    def test_followthrough_false_disarms_the_pass(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        row = StuckRow(
            queue="drive-queue", key="quadraui#2180", state=STATE_MERGED_PARTIAL,
            cause=CAUSE_MERGED_PARTIAL, confidence="high",
        )
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([row], Board()),
        )
        called = []

        report = board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            followthrough=False,
            followthrough_sweep=lambda *a, **k: called.append(1) or [],
        )

        assert called == []
        assert report.followthrough == []


class TestRunSweepRefileWiring:
    """:func:`run_sweep`'s own split for a `branch-merged-guard` row: it
    is pulled out of the tier loop and handed to *refile_sweep* ONLY when
    it is actually eligible to be refiled THIS call (``auto_refile`` AND
    the row's own repo opted in via ``board_doctor.auto_refile: true``) —
    a repo that has not opted in (the fleet default) keeps seeing the row
    on the ordinary alert/mechanical path instead of it vanishing from
    both `report.decisions` and `report.refile`."""

    def test_opted_in_row_bypasses_the_tier_loop(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        rows = [
            _row("quadraui#1", "merge-conflict"),
            guard_row := StuckRow(
                queue="drive-queue", key="quadraui#2467", state=STATE_BLOCKED,
                cause=CAUSE_BRANCH_MERGED_GUARD, confidence="high",
            ),
        ]
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: (rows, Board()),
        )
        captured_refile_rows: list = []

        def _fake_refile_sweep(refile_rows, *, config, board, dry_run):
            captured_refile_rows.extend(refile_rows)
            return ["sentinel-disposition"]

        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(auto_refile=True),
        )
        config = Config(repos=[repo], machines=[])

        report = board_doctor_mod.run_sweep(
            config=config,
            tier_of=lambda cause: TIER_ALERT,
            alert_dispatcher=lambda row: True,
            refile_sweep=_fake_refile_sweep,
        )

        # Only the non-guard row reached the tier loop.
        assert [d.key for d in report.decisions] == ["quadraui#1"]
        # The opted-in guard row was handed to the dedicated pass instead.
        assert captured_refile_rows == [guard_row]
        assert report.refile == ["sentinel-disposition"]
        assert report.rows_observed == 2

    def test_not_opted_in_row_stays_on_the_alert_path(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        guard_row = StuckRow(
            queue="drive-queue", key="quadraui#2467", state=STATE_BLOCKED,
            cause=CAUSE_BRANCH_MERGED_GUARD, confidence="high",
        )
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([guard_row], Board()),
        )
        refile_called = []

        report = board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),  # no repo entry => not opted in
            tier_of=lambda cause: TIER_ALERT,
            alert_dispatcher=lambda row: True,
            refile_sweep=lambda *a, **k: refile_called.append(1) or [],
        )

        # The row stayed on the ordinary tier loop — it still alerts and
        # still lands in `touched`, so a live escalation for it is never
        # dismissed by `clear_absent_rows` — rather than vanishing from
        # both `report.decisions` and `report.refile`.
        assert [d.key for d in report.decisions] == ["quadraui#2467"]
        assert refile_called == []
        assert report.refile == []

    def test_auto_refile_false_disarms_the_pass(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        guard_row = StuckRow(
            queue="drive-queue", key="quadraui#2467", state=STATE_BLOCKED,
            cause=CAUSE_BRANCH_MERGED_GUARD, confidence="high",
        )
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([guard_row], Board()),
        )
        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(auto_refile=True),
        )
        refile_called = []

        report = board_doctor_mod.run_sweep(
            config=Config(repos=[repo], machines=[]),
            tier_of=lambda cause: TIER_ALERT,
            alert_dispatcher=lambda row: True,
            auto_refile=False,
            refile_sweep=lambda *a, **k: refile_called.append(1) or [],
        )

        assert refile_called == []
        assert report.refile == []
        assert [d.key for d in report.decisions] == ["quadraui#2467"]


class TestRunSweepMechanicalCausesFilter:
    """``mechanical_causes`` (the tight-cadence entry point) must drop
    every row outside the named set BEFORE classification — never merely
    suppress its dispatch — and must never let this narrower view wipe a
    non-mechanical row's convergence counter."""

    def test_only_named_causes_reach_sweep(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        rows = [
            _row("quadraui#1", CAUSE_MERGE_PENDING_STUCK),
            _row("quadraui#2", "ci_red"),
            StuckRow(
                queue="drive-queue", key="quadraui#3", state=STATE_MERGED_PARTIAL,
                cause=CAUSE_MERGED_PARTIAL, confidence="high",
            ),
        ]
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: (rows, Board()),
        )
        followthrough_called = []

        def _fake_followthrough_sweep(*args, **kwargs):
            followthrough_called.append(1)
            return []

        report = board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            tier_of=lambda cause: TIER_AUTO if cause == CAUSE_MERGE_PENDING_STUCK else TIER_ALERT,
            auto_dispatchers={CAUSE_MERGE_PENDING_STUCK: lambda row: True},
            alert_dispatcher=lambda row: True,
            mechanical_causes=frozenset({CAUSE_MERGE_PENDING_STUCK}),
            followthrough_sweep=_fake_followthrough_sweep,
        )

        # Only the mechanical row reached the tier loop — the `ci_red` row
        # and the `merged-partial` row were both dropped before
        # classification, never alerted on, never handed to followthrough.
        assert [d.key for d in report.decisions] == ["quadraui#1"]
        assert followthrough_called == []
        assert report.followthrough == []
        assert report.rows_observed == 1

    def test_clear_absent_rows_is_forced_off(self, monkeypatch) -> None:
        """A row this invocation's own filter excludes must never be read
        by `sweep`'s own ``clear_absent_rows`` as "resolved" — that would
        wipe a non-mechanical row's convergence/escalation state on every
        tight-cadence tick, purely because this narrower view never
        looked at it."""
        import coord.board_doctor as board_doctor_mod

        captured: dict = {}

        def _fake_sweep(rows, **kwargs):
            captured.update(kwargs)
            return board_doctor_mod.SweepReport(sweep_id="s1")

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([], Board()),
        )
        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            mechanical_causes=frozenset({CAUSE_MERGE_PENDING_STUCK}),
        )

        assert captured["clear_absent_rows"] is False

    def test_mechanical_causes_none_keeps_clear_absent_rows_on(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        captured: dict = {}

        def _fake_sweep(rows, **kwargs):
            captured.update(kwargs)
            return board_doctor_mod.SweepReport(sweep_id="s1")

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([], Board()),
        )
        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        board_doctor_mod.run_sweep(config=Config(repos=[], machines=[]))

        assert captured["clear_absent_rows"] is True


class TestMechanicalCausesPolicy:
    """:func:`coord.board_doctor_policy.mechanical_causes` names exactly
    the deterministic, pre-reviewed queue repairs — never an
    investigate- or decomposition-tier cause, even though both also
    read :data:`coord.board_doctor.TIER_AUTO` from `policy_tier_of`."""

    def test_names_only_allowlist_causes(self) -> None:
        from coord import board_doctor_policy

        causes = board_doctor_policy.mechanical_causes()

        assert CAUSE_MERGE_NEVER_ATTEMPTED in causes
        assert CAUSE_MERGE_PENDING_STUCK in causes
        for cause in causes:
            assert cause in board_doctor_policy.ALLOWLIST

    def test_excludes_investigate_and_decomposition_causes(self) -> None:
        from coord import board_doctor_policy

        causes = board_doctor_policy.mechanical_causes()

        # `INVESTIGATE_CAUSES`/`DECOMPOSITION_CAUSES` are disjoint from
        # `ALLOWLIST` by construction (`_register_investigate_action`/
        # `_register_decomposition_action` never touch `ALLOWLIST`), so
        # the two intersection checks above cannot fail for the reason
        # their old assertion-only form implied. Pin the actual contract
        # instead: exactly the causes `policy_tier_of` reaches TIER_AUTO
        # on via the mechanical route.
        assert causes == {
            cause
            for cause in board_doctor_policy.ALLOWLIST
            if board_doctor_policy.policy_tier_of(cause) == TIER_AUTO
        }
        assert not (causes & board_doctor_policy.INVESTIGATE_CAUSES)
        assert not (causes & board_doctor_policy.DECOMPOSITION_CAUSES)
        assert queue_diagnose.CAUSE_CI_RED not in causes


class TestDriveQueueSweepCliFollowthroughOutput:
    """CLI-level black-box coverage (#3864's open AC item, closed by
    #3945): ``coord drive-queue sweep --dry-run`` prints
    :func:`~coord.board_doctor_followthrough.render_plan`'s rendering of a
    `merged-partial` follow-through and writes nothing."""

    @staticmethod
    def _invoke(monkeypatch, *, dry_run: bool, followthrough_report):
        from click.testing import CliRunner

        from coord.commands.drive_queue import drive_queue_sweep

        monkeypatch.setattr("coord.board_service.is_remote", lambda: False)
        monkeypatch.setattr(
            "coord.commands._common._load_config",
            lambda path, **k: Config(repos=[], machines=[]),
        )
        monkeypatch.setattr(
            "coord.board_doctor.run_sweep", lambda **k: followthrough_report,
        )

        runner = CliRunner()
        args = ["--dry-run"] if dry_run else []
        return runner.invoke(drive_queue_sweep, args)

    def test_no_followthrough_flag_reaches_run_sweep(self, monkeypatch) -> None:
        """#3945 review: `run_sweep`'s own `followthrough` kwarg must be
        reachable from the CLI, not just the env var."""
        from click.testing import CliRunner

        from coord.commands.drive_queue import drive_queue_sweep

        captured_kwargs: dict = {}

        monkeypatch.setattr("coord.board_service.is_remote", lambda: False)
        monkeypatch.setattr(
            "coord.commands._common._load_config",
            lambda path, **k: Config(repos=[], machines=[]),
        )

        def fake_run_sweep(**kwargs):
            captured_kwargs.update(kwargs)
            import coord.board_doctor as board_doctor_mod

            return board_doctor_mod.SweepReport(sweep_id="s1", rows_observed=0)

        monkeypatch.setattr("coord.board_doctor.run_sweep", fake_run_sweep)

        runner = CliRunner()
        result = runner.invoke(drive_queue_sweep, ["--no-followthrough"])

        assert result.exit_code == 0, result.output
        assert captured_kwargs["followthrough"] is False

    def test_relatedness_clusters_flag_forces_the_sweep_on(self, monkeypatch) -> None:
        """#4435 review: the relatedness-cluster sweep must be reachable
        from the CLI, not just a `coordinator.yml` edit."""
        from click.testing import CliRunner

        from coord.commands.drive_queue import drive_queue_sweep

        captured_kwargs: dict = {}

        monkeypatch.setattr("coord.board_service.is_remote", lambda: False)
        monkeypatch.setattr(
            "coord.commands._common._load_config",
            lambda path, **k: Config(repos=[], machines=[]),
        )

        def fake_run_sweep(**kwargs):
            captured_kwargs.update(kwargs)
            import coord.board_doctor as board_doctor_mod

            return board_doctor_mod.SweepReport(sweep_id="s1", rows_observed=0)

        monkeypatch.setattr("coord.board_doctor.run_sweep", fake_run_sweep)

        runner = CliRunner()
        result = runner.invoke(drive_queue_sweep, ["--relatedness-clusters"])

        assert result.exit_code == 0, result.output
        assert captured_kwargs["discover_relatedness_clusters_sweep"] is True

    def test_omitting_the_relatedness_clusters_flag_defers_to_config(
        self, monkeypatch,
    ) -> None:
        """Absent the flag, `run_sweep` must see ``None`` (defer to
        `coordinator.yml`), never a hardcoded ``False`` that would
        override a config opt-in."""
        from click.testing import CliRunner

        from coord.commands.drive_queue import drive_queue_sweep

        captured_kwargs: dict = {}

        monkeypatch.setattr("coord.board_service.is_remote", lambda: False)
        monkeypatch.setattr(
            "coord.commands._common._load_config",
            lambda path, **k: Config(repos=[], machines=[]),
        )

        def fake_run_sweep(**kwargs):
            captured_kwargs.update(kwargs)
            import coord.board_doctor as board_doctor_mod

            return board_doctor_mod.SweepReport(sweep_id="s1", rows_observed=0)

        monkeypatch.setattr("coord.board_doctor.run_sweep", fake_run_sweep)

        runner = CliRunner()
        result = runner.invoke(drive_queue_sweep, [])

        assert result.exit_code == 0, result.output
        assert captured_kwargs["discover_relatedness_clusters_sweep"] is None

    def test_dry_run_prints_the_rendered_plan_and_writes_nothing(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        disposition = ft.Disposition(
            repo_name="quadraui", issue_number=2180, action=ft.ACTION_FILED,
            dry_run=True, follow_ups=[],
            rendered_plan=(
                "Remaining items:\n  - [still missing] B\n"
                "Proposed follow-ups:\n  - [a] Implement B core"
            ),
        )
        report = board_doctor_mod.SweepReport(
            sweep_id="s1", dry_run=True, decisions=[], rows_observed=1,
            followthrough=[disposition],
        )

        result = self._invoke(monkeypatch, dry_run=True, followthrough_report=report)

        assert result.exit_code == 0, result.output
        assert "quadraui#2180 merged-partial follow-through" in result.output
        assert "[still missing] B" in result.output
        assert "Implement B core" in result.output
        # The printed promise must not claim nothing was dispatched — a
        # merged-partial row's own read-only plan leg IS a real dispatch
        # even under --dry-run (#3945 review).
        assert "nothing was dispatched" not in result.output
        assert "still dispatched a real, read-only plan leg" in result.output
        # Dry-run action is still ACTION_FILED (what WOULD be filed) but no
        # issue numbers were actually created, so the "filed:" line (which
        # only fires for a real, non-dry-run file) must not appear.
        assert "filed:" not in result.output

    def test_real_run_reports_what_was_filed(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        disposition = ft.Disposition(
            repo_name="quadraui", issue_number=2180, action=ft.ACTION_FILED,
            dry_run=False, follow_ups=[300, 301],
            rendered_plan="Remaining items:\n  - [still missing] B",
        )
        report = board_doctor_mod.SweepReport(
            sweep_id="s1", dry_run=False, decisions=[], rows_observed=1,
            followthrough=[disposition],
        )

        result = self._invoke(monkeypatch, dry_run=False, followthrough_report=report)

        assert result.exit_code == 0, result.output
        assert "filed: #300, #301" in result.output


class TestDispatchPlanLeg:
    """:func:`dispatch_plan_leg` — the real `plan_leg` seam: dispatches a
    headless `type="plan"` leg through the agent, polls `/status` until
    terminal, and reads the raw transcript back."""

    @staticmethod
    def _config() -> Config:
        return Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")],
            machines=[
                Machine(
                    name="box", host="box.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/src/quadraui"},
                ),
            ],
        )

    @staticmethod
    def _partial() -> ft.PartialMerge:
        return ft.PartialMerge(
            repo_name="quadraui", issue_number=2180, title="T", body="B",
            github_repo="acme/quadraui",
        )

    def test_happy_path_polls_until_done_and_returns_the_transcript(self, monkeypatch) -> None:
        from coord.network import StatusResult

        # The first call is `select_fix_machine`'s own pre-dispatch
        # reachability probe (discarded — it predates the assignment even
        # existing); the real poll loop starts from the second.
        statuses = iter(["running", "running", "done"])
        sleeps: list[float] = []

        def fake_dispatch(proposal, config, **kwargs):
            assert proposal.type == "plan"
            assert proposal.system_prompt == "PROMPT"
            assert proposal.repo_name == "quadraui"
            return {"id": "assign-1"}

        def fake_status_fetcher(machine):
            return StatusResult(
                data={"active": [{"id": "assign-1", "status": next(statuses)}], "completed": []},
            )

        monkeypatch.setattr("coord.dispatch.dispatch", fake_dispatch)
        recorded = []
        monkeypatch.setattr(
            "coord.state.record_dispatched_assignment",
            lambda *, assignment, repo_github: recorded.append((assignment, repo_github)),
        )

        result = dispatch_plan_leg(
            "PROMPT",
            partial=self._partial(),
            config=self._config(),
            status_fetcher=fake_status_fetcher,
            text_fetcher=lambda host, aid: "the plan text",
            sleep=sleeps.append,
            now=iter([0.0, 1.0, 2.0, 3.0]).__next__,
        )

        assert result.assignment_id == "assign-1"
        assert result.output == "the plan text"
        assert len(sleeps) == 1  # one non-terminal poll before "done"
        # #3945 review: the leg must be visible to `coord status`/cost
        # attribution for the up-to-20-minutes it occupies a slot, same as
        # every other non-CLI dispatcher's `dispatch* -> record_dispatched_
        # assignment` pattern.
        assert len(recorded) == 1
        assignment, repo_github = recorded[0]
        assert assignment.assignment_id == "assign-1"
        assert assignment.machine_name == "box"
        assert repo_github == "acme/quadraui"

    def test_no_reachable_machine_raises(self, monkeypatch) -> None:
        from coord.network import StatusResult

        monkeypatch.setattr(
            "coord.dispatch.dispatch",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not dispatch")),
        )

        with pytest.raises(RuntimeError, match="no machine reachable"):
            dispatch_plan_leg(
                "PROMPT",
                partial=self._partial(),
                config=Config(repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[]),
                status_fetcher=lambda m: StatusResult(error="unreachable"),
            )

    def test_timeout_raises_with_the_last_observed_status(self, monkeypatch) -> None:
        from coord.network import StatusResult

        monkeypatch.setattr(
            "coord.dispatch.dispatch", lambda proposal, config, **kwargs: {"id": "assign-1"},
        )
        clock = iter([0.0, 5.0, 25.0])

        def fake_status_fetcher(machine):
            return StatusResult(
                data={"active": [{"id": "assign-1", "status": "running"}], "completed": []},
            )

        with pytest.raises(RuntimeError, match="did not reach a terminal state"):
            dispatch_plan_leg(
                "PROMPT",
                partial=self._partial(),
                config=self._config(),
                status_fetcher=fake_status_fetcher,
                sleep=lambda s: None,
                now=clock.__next__,
                timeout_seconds=20.0,
            )


class TestCeilingBlockedClassifiesByLastFailingGate:
    """#4033: a drive-queue row that already gave up on the #2972 fix-round
    ceiling gets no further diagnosis pass and no further relaunch, so the
    cause this one classification names is the only chance any
    auto-dispatcher or alert ever gets to point at the real blocker. A
    standing merge conflict must not win over a currently-failing gate just
    because `_rule_conflict` runs ahead of the gate/CI rules for an
    ordinary row — once nothing will retry this row, a standing conflict
    is only the real story when nothing else is also wrong.
    """

    @staticmethod
    def _ceiling_blocked_entry(issue: int) -> QueueEntry:
        return QueueEntry(
            repo="acme/widgets",
            issue=issue,
            state=STATE_BLOCKED,
            attempts=3,
            last_reason=(
                "fix-round ceiling reached across relaunches (#2972): giving up"
            ),
        )

    def test_a_ceiling_row_whose_last_smoke_failed_classifies_by_the_smoke_failure(
        self,
    ) -> None:
        # quadraui#2695's shape: a dell64 smoke stage failing identically
        # every round, with the branch ALSO conflicting with develop
        # (secondary, per the incident's own read).
        live = LiveState(
            pr_number=42,
            pr_state="OPEN",
            mergeable=False,
            gate_ready=False,
            gate_blockers=("test: no example target named win_panel",),
        )
        diagnosis = queue_diagnose.diagnose(self._ceiling_blocked_entry(2695), live)

        assert diagnosis.cause != queue_diagnose.CAUSE_MERGE_CONFLICT
        assert diagnosis.cause == queue_diagnose.CAUSE_GATE_BLOCKED
        assert any(
            "no example target named win_panel" in line for line in diagnosis.evidence
        )

    def test_a_ceiling_row_whose_last_review_requested_changes_classifies_by_the_review_block(
        self,
    ) -> None:
        # quadraui#2531's shape: a review `request-changes` with a blocking
        # finding left after the last fix round, with the branch ALSO
        # carrying a standing conflict.
        live = LiveState(
            pr_number=43,
            pr_state="OPEN",
            mergeable=False,
            gate_ready=False,
            gate_blockers=("review: review required but not approved",),
        )
        diagnosis = queue_diagnose.diagnose(self._ceiling_blocked_entry(2531), live)

        assert diagnosis.cause != queue_diagnose.CAUSE_MERGE_CONFLICT
        assert diagnosis.cause == queue_diagnose.CAUSE_GATE_BLOCKED
        assert any(
            "review required but not approved" in line for line in diagnosis.evidence
        )

    def test_a_pure_standing_conflict_with_nothing_else_wrong_still_classifies_as_conflict(
        self,
    ) -> None:
        # The conflict-fix mechanical action still has a real job here —
        # only reclassify away from it when a real gate is ALSO failing.
        live = LiveState(
            pr_number=44,
            pr_state="OPEN",
            mergeable=False,
            gate_ready=True,
            gate_blockers=(),
        )
        diagnosis = queue_diagnose.diagnose(self._ceiling_blocked_entry(9001), live)

        assert diagnosis.cause == queue_diagnose.CAUSE_MERGE_CONFLICT

    def test_a_non_ceiling_blocked_row_keeps_leading_with_the_conflict(self) -> None:
        # A row that WILL get another diagnosis pass is unaffected by this
        # reordering — naming the conflict first is still a safe, cheap
        # first move there, and a later pass catches a gate still failing
        # once the conflict clears.
        entry = QueueEntry(
            repo="acme/widgets",
            issue=2700,
            state=STATE_BLOCKED,
            attempts=1,
            last_reason="checks failed: build (failure)",
        )
        live = LiveState(
            pr_number=45,
            pr_state="OPEN",
            mergeable=False,
            gate_ready=False,
            gate_blockers=("test: no example target named win_panel",),
        )
        diagnosis = queue_diagnose.diagnose(entry, live)

        assert diagnosis.cause == queue_diagnose.CAUSE_MERGE_CONFLICT

    def test_ceiling_blocked_rule_order_has_every_rule_the_ordinary_order_has(
        self,
    ) -> None:
        # `_RULES_CEILING_BLOCKED` is derived from `_RULES` (moving
        # `_rule_conflict` after `_rule_gate_blocked`), not hand-copied —
        # this guards against the two ever silently drifting apart again
        # if a rule is added to/removed from `_RULES` later.
        assert set(queue_diagnose._RULES) == set(queue_diagnose._RULES_CEILING_BLOCKED)
        assert len(queue_diagnose._RULES) == len(queue_diagnose._RULES_CEILING_BLOCKED)


class TestCeilingBlockedGateBlockedRowRoutesToTheMatchingHandlerAndStillAlerts:
    """#4033: once the diagnosis correctly names the failing gate instead
    of the standing conflict, the EXISTING cause-routing table
    (`coord.board_doctor_policy.policy_tier_of`/`AUTO_DISPATCHERS`) already
    sends it to the fixit-leg investigate tier rather than the mechanical
    conflict-fix allowlist action — no new dispatcher needs wiring up.

    This exercises the REAL `AUTO_DISPATCHERS[CAUSE_GATE_BLOCKED]` entry
    (`_investigate`, through its own `_register_investigate_action`
    gating) and the REAL `write_drive_escalation`, not fakes standing in
    for either: `_investigate` itself consults
    `coord.drive_queue.fix_round_ceiling_blocked_for_issue` before
    anything else and — because `gate-blocked` is not one of the three
    `_FIXIT_REBUDGET_ENVIRONMENTAL_CAUSES` — correctly declines to spend
    another fix-it leg on a row that already gave up on the #2972
    ceiling, falling back to the alert tier instead. The real production
    shape this issue is about is that fallback alert then getting
    silently skipped behind the ceiling's own covering escalation (a
    `remove && add` relaunch command that `_requeue_command`'s own
    docstring says never resets the ceiling) — so the assertion that
    matters is not just "a handler ran", it is "a real alert for the real
    cause landed," which only holds once `write_drive_escalation`'s dead-
    cover check also refuses a relaunch-shaped remedy for an issue that
    is itself ceiling-blocked.
    """

    def test_gate_blocked_ceiling_row_declines_another_leg_and_still_alerts_for_real(
        self, monkeypatch,
    ) -> None:
        from coord.board_doctor_policy import AUTO_DISPATCHERS

        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )

        # The #2972 ceiling escalation a real `plan.blocked`-shaped tick
        # would already have on file for this issue (`coord.commands.
        # drive_queue._blocked_escalation_command` falling through to
        # `_requeue_command`) — a DIFFERENT stage than the board-doctor
        # alert below, and it names a command, so the pre-#4033 dead-cover
        # check alone (blank `proposed_command` only) would still defer to
        # it forever.
        state.record_drive_escalation(
            "acme/widgets",
            2695,
            stage="drive-queue",
            reason="fix-round ceiling reached across relaunches (#2972)",
            gate_readings="",
            proposed_command=(
                "coord drive-queue remove acme/widgets 2695 && "
                "coord drive-queue add acme/widgets 2695"
            ),
        )

        row = _row(
            "acme/widgets#2695", queue_diagnose.CAUSE_GATE_BLOCKED,
            fresh=True,
        )

        dispatched = AUTO_DISPATCHERS[queue_diagnose.CAUSE_GATE_BLOCKED](row)

        # No second fix-it leg — the ceiling correctly still blocks it.
        assert dispatched is False

        # But the row is NOT left silently uncovered: the real alert
        # fired with the row's own cause, overriding the dead relaunch
        # cover instead of deferring to it.
        escalation = state.get_drive_escalation("acme/widgets", 2695)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"
        assert "gate-blocked" in escalation["gate_readings"]


class TestCoveringEscalationMustNameAConcreteAction:
    """#4033: `write_drive_escalation` must not defer to a covering,
    different-stage escalation that names no `proposed_command` at all —
    deferring there would leave the row with no alert and no actionable
    next step, the exact silent gap the #2972 ceiling's own fallback alert
    hit every hour against a cover with nothing behind it."""

    def test_a_covering_escalation_with_no_proposed_command_is_not_deferred_to(
        self,
    ) -> None:
        from coord.board_doctor_policy import write_drive_escalation

        state.record_drive_escalation(
            "acme/widgets",
            3001,
            stage="plan.blocked",
            reason="plan.blocked: waiting on a dependency",
            gate_readings="",
            proposed_command="",
        )

        result = write_drive_escalation(
            "acme/widgets",
            3001,
            stage="board-doctor:drive-queue",
            reason="board-doctor: drive-queue row stuck",
            gate_readings="queue=drive-queue | cause=gate-blocked",
            proposed_command="coord status",
        )

        assert result is True
        escalation = state.get_drive_escalation("acme/widgets", 3001)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:drive-queue"
        assert escalation["proposed_command"] == "coord status"

    def test_a_covering_escalation_with_a_real_proposed_command_is_still_deferred_to(
        self,
    ) -> None:
        from coord.board_doctor_policy import write_drive_escalation

        state.record_drive_escalation(
            "acme/widgets",
            3002,
            stage="plan.blocked",
            reason="plan.blocked: waiting on a dependency",
            gate_readings="",
            proposed_command="coord plan --dry-run",
        )

        result = write_drive_escalation(
            "acme/widgets",
            3002,
            stage="board-doctor:drive-queue",
            reason="board-doctor: drive-queue row stuck",
            gate_readings="queue=drive-queue | cause=gate-blocked",
            proposed_command="coord status",
        )

        assert result == ALERT_SKIPPED
        escalation = state.get_drive_escalation("acme/widgets", 3002)
        assert escalation is not None
        assert escalation["stage"] == "plan.blocked"


class TestPredictedAfterTargetDropReason:
    """#4037: :func:`predicted_after_target_drop_reason`'s four droppable
    target shapes, plus the cases that must NOT drop."""

    def test_dequeued_and_open_target_drops(self) -> None:
        reason = predicted_after_target_drop_reason(
            "quadraui#2532", {}, issue_open=lambda repo, issue: True,
        )
        assert reason == "dequeued"

    def test_dequeued_but_closed_target_is_kept(self) -> None:
        # A closed/merged target is `_resolve_prereqs`'s own satisfied case,
        # not a stale edge -- this predicate must never claim one is.
        reason = predicted_after_target_drop_reason(
            "quadraui#2532", {}, issue_open=lambda repo, issue: False,
        )
        assert reason == ""

    def test_blocked_target_drops(self) -> None:
        target = QueueEntry(repo="quadraui", issue=2695, state=STATE_BLOCKED)
        reason = predicted_after_target_drop_reason(target.key, {target.key: target})
        assert reason == "blocked"

    def test_parked_target_drops(self) -> None:
        target = QueueEntry(repo="quadraui", issue=2695, state=STATE_PARKED)
        reason = predicted_after_target_drop_reason(target.key, {target.key: target})
        assert reason == "parked"

    def test_waiting_behind_a_blocked_row_drops_transitively(self) -> None:
        root = QueueEntry(repo="quadraui", issue=2695, state=STATE_BLOCKED)
        mid = QueueEntry(
            repo="quadraui", issue=2731, state=STATE_WAITING, after=(root.key,),
        )
        entries_by_key = {root.key: root, mid.key: mid}

        reason = predicted_after_target_drop_reason(mid.key, entries_by_key)

        assert reason == "blocked chain"

    def test_never_launched_but_otherwise_healthy_target_is_kept(self) -> None:
        """An unstarted target with nothing blocking it may simply be next
        in line — dropping on launch status alone would delete the exact
        declared-vs-declared edge the predictor writes for two rows that
        both have no branch yet."""
        target = QueueEntry(repo="quadraui", issue=2712, state=STATE_WAITING)
        assert target.attempts == 0 and target.launched_at is None

        reason = predicted_after_target_drop_reason(target.key, {target.key: target})

        assert reason == ""

    def test_never_launched_and_chained_behind_blocked_drops_as_blocked_chain(
        self,
    ) -> None:
        """An unstarted target chained behind a blocked/parked row IS
        droppable — but via the blocked-chain shape, never a standalone
        "never launched" one."""
        root = QueueEntry(repo="quadraui", issue=2695, state=STATE_BLOCKED)
        target = QueueEntry(
            repo="quadraui", issue=2712, state=STATE_WAITING, after=(root.key,),
        )
        assert target.attempts == 0 and target.launched_at is None
        entries_by_key = {root.key: root, target.key: target}

        reason = predicted_after_target_drop_reason(target.key, entries_by_key)

        assert reason == "blocked chain"

    def test_dequeued_check_resolves_the_github_slug_before_opening(self) -> None:
        """The local `coordinator.yml` repo name is not a slug `gh`
        accepts — the dequeued-and-open check must address GitHub by the
        configured ``github:`` slug, never the bare local name."""
        from coord.config import Config, Repo

        config = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[],
        )
        seen: list[str] = []

        def _issue_open(repo: str, issue: int) -> bool:
            seen.append(repo)
            return True

        reason = predicted_after_target_drop_reason(
            "quadraui#2532", {}, config=config, issue_open=_issue_open,
        )

        assert reason == "dequeued"
        assert seen == ["acme/quadraui"]

    def test_dequeued_check_without_config_falls_back_to_the_local_name(self) -> None:
        seen: list[str] = []

        def _issue_open(repo: str, issue: int) -> bool:
            seen.append(repo)
            return True

        predicted_after_target_drop_reason(
            "quadraui#2532", {}, issue_open=_issue_open,
        )

        assert seen == ["quadraui"]

    def test_a_running_target_with_no_blocked_chain_is_kept(self) -> None:
        target = QueueEntry(
            repo="quadraui", issue=2712, state=STATE_RUNNING,
            attempts=1, launched_at=100.0,
        )

        reason = predicted_after_target_drop_reason(target.key, {target.key: target})

        assert reason == ""


class TestDropStalePredictedAfterEdges:
    """#4037 acceptance shapes: a predicted edge into a dequeued or blocked
    row is dropped; an operator-declared edge to the same kind of row never
    is."""

    def test_2537_shape_predicted_edge_to_a_dequeued_row_is_dropped(self) -> None:
        """quadraui#2537 waited forever on quadraui#2532, which had been
        deferred and dequeued — the edge came from the predictor sharing
        `extra_paint.rs`, not a real dependency."""
        entry = QueueEntry(
            repo="quadraui", issue=2537, state=STATE_WAITING,
            after=("quadraui#2532",),
        )

        notes = drop_stale_predicted_after_edges(
            [entry],
            predicted_keys_for=lambda e: frozenset({"quadraui#2532"}),
            issue_open=lambda repo, issue: True,
        )

        assert notes == [
            "quadraui#2537: edge dropped: quadraui#2532 (predicted, target dequeued)"
        ]

    def test_2534_shape_predicted_edges_into_a_blocked_chain_are_dropped(self) -> None:
        """quadraui#2534 waited on four MCP/CellGrid rows — all of them
        unstarted AND blocked behind quadraui#2695 — every edge came from
        the predictor sharing `leaf.rs`/`a11y/`."""
        root = QueueEntry(repo="quadraui", issue=2695, state=STATE_BLOCKED)
        mid = QueueEntry(
            repo="quadraui", issue=2731, state=STATE_WAITING, after=(root.key,),
        )
        never_started_a = QueueEntry(
            repo="quadraui", issue=2713, state=STATE_WAITING, after=(root.key,),
        )
        never_started_b = QueueEntry(
            repo="quadraui", issue=2725, state=STATE_WAITING, after=(root.key,),
        )
        entry = QueueEntry(
            repo="quadraui", issue=2534, state=STATE_WAITING,
            after=(root.key, mid.key, never_started_a.key, never_started_b.key),
        )
        predicted = frozenset(entry.after)

        notes = drop_stale_predicted_after_edges(
            [root, mid, never_started_a, never_started_b, entry],
            predicted_keys_for=lambda e: predicted if e.key == entry.key else frozenset(),
        )

        assert notes == [
            f"{entry.key}: edge dropped: {root.key} (predicted, target blocked)",
            f"{entry.key}: edge dropped: {mid.key} (predicted, target blocked chain)",
            f"{entry.key}: edge dropped: {never_started_a.key} "
            "(predicted, target blocked chain)",
            f"{entry.key}: edge dropped: {never_started_b.key} "
            "(predicted, target blocked chain)",
        ]

    def test_operator_after_to_a_blocked_row_is_kept(self) -> None:
        """An operator's own ``--after`` (or an epic's ``{after:}``) to a
        blocked row must never be dropped — only the predictor's edges are
        candidates, whatever the target looks like."""
        target = QueueEntry(repo="quadraui", issue=2000, state=STATE_BLOCKED)
        entry = QueueEntry(
            repo="quadraui", issue=2001, state=STATE_WAITING, after=(target.key,),
        )

        notes = drop_stale_predicted_after_edges(
            [target, entry], predicted_keys_for=lambda e: frozenset(),
        )

        assert notes == []

    def test_write_after_receives_only_the_surviving_edges(self) -> None:
        target = QueueEntry(repo="quadraui", issue=2000, state=STATE_BLOCKED)
        kept = QueueEntry(
            repo="quadraui", issue=1999, state=STATE_RUNNING,
            attempts=1, launched_at=1.0,
        )
        entry = QueueEntry(
            repo="quadraui", issue=2001, state=STATE_WAITING,
            after=(target.key, kept.key),
        )
        writes: list[tuple[str, tuple[str, ...]]] = []

        notes = drop_stale_predicted_after_edges(
            [target, kept, entry],
            predicted_keys_for=lambda e: (
                frozenset({target.key, kept.key}) if e.key == entry.key else frozenset()
            ),
            write_after=lambda e, after: writes.append((e.key, tuple(after))),
        )

        assert writes == [(entry.key, (kept.key,))]
        assert notes == [
            f"{entry.key}: edge dropped: {target.key} (predicted, target blocked)"
        ]

    def test_write_after_is_never_called_with_nothing_to_drop(self) -> None:
        kept = QueueEntry(
            repo="quadraui", issue=1999, state=STATE_RUNNING,
            attempts=1, launched_at=1.0,
        )
        entry = QueueEntry(
            repo="quadraui", issue=2001, state=STATE_WAITING, after=(kept.key,),
        )
        writes: list[tuple[str, tuple[str, ...]]] = []

        notes = drop_stale_predicted_after_edges(
            [kept, entry],
            predicted_keys_for=lambda e: frozenset({kept.key}),
            write_after=lambda e, after: writes.append((e.key, tuple(after))),
        )

        assert notes == []
        assert writes == []

    def test_record_drop_receives_the_dropped_edges_for_a_changed_entry(self) -> None:
        """Each drop is recorded on the row (the issue's own acceptance
        text), not only returned in this call's notes — *record_drop* is
        the seam a caller uses to persist that durably."""
        target = QueueEntry(repo="quadraui", issue=2000, state=STATE_BLOCKED)
        entry = QueueEntry(
            repo="quadraui", issue=2001, state=STATE_WAITING, after=(target.key,),
        )
        recorded: list[tuple[str, tuple[tuple[str, str], ...]]] = []

        notes = drop_stale_predicted_after_edges(
            [target, entry],
            predicted_keys_for=lambda e: frozenset({target.key}),
            write_after=lambda e, after: None,
            record_drop=lambda e, drops: recorded.append((e.key, tuple(drops))),
        )

        assert recorded == [(entry.key, ((target.key, "blocked"),))]
        assert notes == [
            f"{entry.key}: edge dropped: {target.key} (predicted, target blocked)"
        ]

    def test_record_drop_is_never_called_with_nothing_to_drop(self) -> None:
        kept = QueueEntry(
            repo="quadraui", issue=1999, state=STATE_RUNNING,
            attempts=1, launched_at=1.0,
        )
        entry = QueueEntry(
            repo="quadraui", issue=2001, state=STATE_WAITING, after=(kept.key,),
        )
        recorded: list[tuple[str, tuple[tuple[str, str], ...]]] = []

        drop_stale_predicted_after_edges(
            [kept, entry],
            predicted_keys_for=lambda e: frozenset({kept.key}),
            record_drop=lambda e, drops: recorded.append((e.key, tuple(drops))),
        )

        assert recorded == []


class TestSweepPredictedAfterEdgesIntegration:
    """#4037: the production wiring, end-to-end through the real audit log
    and drive-queue DB — exactly the provenance
    :func:`coord.overlap_predict.predicted_after_targets` reads and the
    write :func:`coord.drive_queue.write_queue_after` performs."""

    def test_real_predicted_edge_to_a_dequeued_target_is_dropped_and_persisted(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod
        from coord.audit import record_audit
        from coord.drive_queue import entries_from_rows
        from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED
        from coord.state import enqueue_drive_queue, list_drive_queue

        enqueue_drive_queue("quadraui", 2537, after=["quadraui#2532"])
        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_PREDICTED,
            actor="drive-queue",
            summary="predicted file overlap (#2247) — ordered --after quadraui#2532",
            repo="quadraui",
            issue=2537,
            details={
                "predicted_files": ["src/extra_paint.rs"],
                "overlaps": [{"key": "quadraui#2532", "source": "declared"}],
                "after": ["quadraui#2532"],
                "applied_after": ["quadraui#2532"],
            },
        )
        monkeypatch.setattr(board_doctor_mod, "_issue_open", lambda repo, issue: True)

        notes = sweep_predicted_after_edges()

        assert notes == [
            "quadraui#2537: edge dropped: quadraui#2532 (predicted, target dequeued)"
        ]
        [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 2537]
        assert entry.after == ()

    def test_real_drop_is_recorded_on_the_row_and_in_the_audit_log(
        self, monkeypatch,
    ) -> None:
        """Acceptance: "each drop is recorded on the row" — not only
        returned from this call. Checked against the real `last_reason`
        column and the real audit log, the same two sinks
        `_record_overlap_prediction` uses for the opposite event."""
        import coord.board_doctor as board_doctor_mod
        from coord.audit import query_audit_log, record_audit
        from coord.overlap_predict import (
            AUDIT_CATEGORY,
            EVENT_PREDICTED,
            EVENT_PREDICTED_DROPPED,
        )
        from coord.state import enqueue_drive_queue, list_drive_queue

        enqueue_drive_queue("quadraui", 2540, after=["quadraui#2541"])
        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_PREDICTED,
            actor="drive-queue",
            summary="predicted file overlap",
            repo="quadraui",
            issue=2540,
            details={"applied_after": ["quadraui#2541"], "after": ["quadraui#2541"]},
        )
        monkeypatch.setattr(board_doctor_mod, "_issue_open", lambda repo, issue: True)

        sweep_predicted_after_edges()

        [row] = [r for r in list_drive_queue() if r["issue_number"] == 2540]
        assert row["last_reason"] == (
            "edge dropped: quadraui#2541 (predicted, target dequeued)"
        )
        dropped_events = query_audit_log(
            event_type=EVENT_PREDICTED_DROPPED, category=AUDIT_CATEGORY,
            repo="quadraui", issue=2540,
        )
        assert len(dropped_events["entries"]) == 1

    def test_dry_run_computes_but_never_writes(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod
        from coord.audit import record_audit
        from coord.drive_queue import entries_from_rows
        from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED
        from coord.state import enqueue_drive_queue, list_drive_queue

        enqueue_drive_queue("quadraui", 2538, after=["quadraui#2533"])
        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_PREDICTED,
            actor="drive-queue",
            summary="predicted file overlap (#2247)",
            repo="quadraui",
            issue=2538,
            details={"applied_after": ["quadraui#2533"], "after": ["quadraui#2533"]},
        )
        monkeypatch.setattr(board_doctor_mod, "_issue_open", lambda repo, issue: True)

        notes = sweep_predicted_after_edges(dry_run=True)

        assert notes == [
            "quadraui#2538: edge dropped: quadraui#2533 (predicted, target dequeued)"
        ]
        [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 2538]
        assert entry.after == ("quadraui#2533",)

    def test_an_operators_after_edge_with_no_predicted_record_is_kept(self) -> None:
        """No :data:`EVENT_PREDICTED` audit row was ever written for this
        entry's own ``add`` — the SAME shape an operator's own ``--after``
        (never passed through the predictor) produces — so nothing in the
        sweep's provenance read says "predicted", and the edge survives
        even though its target never queued at all."""
        from coord.drive_queue import entries_from_rows
        from coord.state import enqueue_drive_queue, list_drive_queue

        enqueue_drive_queue("quadraui", 2539, after=["quadraui#9999"])

        notes = sweep_predicted_after_edges()

        assert notes == []
        [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 2539]
        assert entry.after == ("quadraui#9999",)


class TestDropStaleOrderOnlyAfterEdges:
    """#4263: an `--order-only` edge gets the SAME #4037 drop rules as a
    predicted one — dropped the moment its target is stuck — while a
    plain `--after` edge in the same position is kept, and the two kinds
    never cross-contaminate each other's provenance."""

    def test_order_only_edge_to_a_blocked_row_is_dropped(self) -> None:
        target = QueueEntry(repo="quadraui", issue=3200, state=STATE_BLOCKED)
        entry = QueueEntry(
            repo="quadraui", issue=3090, state=STATE_WAITING, after=(target.key,),
        )

        notes = drop_stale_predicted_after_edges(
            [target, entry],
            predicted_keys_for=lambda e: frozenset(),
            order_only_keys_for=lambda e: frozenset({target.key}),
        )

        assert notes == [
            f"{entry.key}: edge dropped: {target.key} (order-only, target blocked)"
        ]

    # The issue's own named shape — quadraui#3200 hitting the fix-round
    # ceiling and seven rows chained on it purely for file ordering sitting
    # stuck behind it — is covered by the integration test below,
    # `test_a_ceiling_blocked_order_only_target_is_dropped_with_audit_row_
    # and_last_reason`, which seeds a REAL ceiling stop via
    # `_seed_ceiling_blocked_entry`. A `blocked` state ceiling-stop reads
    # identically to any other `blocked` target to this pure-logic sweep,
    # so no separate unit test duplicates the one above.

    def test_plain_after_edge_in_the_same_position_is_kept(self) -> None:
        """A plain operator `--after` to the SAME blocked target, from a
        row no provenance seam names, survives untouched."""
        target = QueueEntry(repo="quadraui", issue=3200, state=STATE_BLOCKED)
        entry = QueueEntry(
            repo="quadraui", issue=3091, state=STATE_WAITING, after=(target.key,),
        )

        notes = drop_stale_predicted_after_edges(
            [target, entry],
            predicted_keys_for=lambda e: frozenset(),
            order_only_keys_for=lambda e: frozenset(),
        )

        assert notes == []
        assert entry.after == (target.key,)

    def test_predicted_and_order_only_edges_are_dropped_and_recorded_separately(
        self,
    ) -> None:
        predicted_target = QueueEntry(repo="quadraui", issue=2532, state=STATE_BLOCKED)
        order_only_target = QueueEntry(repo="quadraui", issue=3200, state=STATE_BLOCKED)
        kept = QueueEntry(
            repo="quadraui", issue=1999, state=STATE_RUNNING,
            attempts=1, launched_at=1.0,
        )
        entry = QueueEntry(
            repo="quadraui", issue=3090, state=STATE_WAITING,
            after=(predicted_target.key, order_only_target.key, kept.key),
        )
        predicted_recorded: list[tuple[str, tuple[tuple[str, str], ...]]] = []
        order_only_recorded: list[tuple[str, tuple[tuple[str, str], ...]]] = []
        writes: list[tuple[str, tuple[str, ...]]] = []

        notes = drop_stale_predicted_after_edges(
            [predicted_target, order_only_target, kept, entry],
            predicted_keys_for=lambda e: (
                frozenset({predicted_target.key}) if e.key == entry.key else frozenset()
            ),
            order_only_keys_for=lambda e: (
                frozenset({order_only_target.key}) if e.key == entry.key else frozenset()
            ),
            write_after=lambda e, after: writes.append((e.key, tuple(after))),
            record_drop=lambda e, drops: predicted_recorded.append((e.key, tuple(drops))),
            record_order_only_drop=lambda e, drops: order_only_recorded.append(
                (e.key, tuple(drops))
            ),
        )

        assert notes == [
            f"{entry.key}: edge dropped: {predicted_target.key} (predicted, target blocked)",
            f"{entry.key}: edge dropped: {order_only_target.key} (order-only, target blocked)",
        ]
        assert predicted_recorded == [(entry.key, ((predicted_target.key, "blocked"),))]
        assert order_only_recorded == [(entry.key, ((order_only_target.key, "blocked"),))]
        assert writes == [(entry.key, (kept.key,))]

    def test_order_only_keys_for_defaults_to_no_candidates(self) -> None:
        """Omitting *order_only_keys_for* entirely must reproduce #4037's
        exact pre-#4263 behaviour — an operator `--after` to a blocked row
        is kept, with no order-only pass run at all."""
        target = QueueEntry(repo="quadraui", issue=2000, state=STATE_BLOCKED)
        entry = QueueEntry(
            repo="quadraui", issue=2001, state=STATE_WAITING, after=(target.key,),
        )

        notes = drop_stale_predicted_after_edges(
            [target, entry], predicted_keys_for=lambda e: frozenset(),
        )

        assert notes == []


class TestSweepOrderOnlyAfterEdgesIntegration:
    """#4263: the production wiring, end-to-end through the real audit log
    and drive-queue DB — exactly the provenance
    :func:`coord.overlap_predict.order_only_after_targets` reads and
    :func:`coord.drive_queue.record_order_only_after_drop` writes."""

    def test_real_order_only_edge_to_a_dequeued_target_is_dropped_and_persisted(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod
        from coord.audit import query_audit_log, record_audit
        from coord.drive_queue import entries_from_rows
        from coord.overlap_predict import AUDIT_CATEGORY, EVENT_ORDER_ONLY, EVENT_ORDER_ONLY_DROPPED
        from coord.state import enqueue_drive_queue, list_drive_queue

        enqueue_drive_queue("quadraui", 3090, after=["quadraui#3200"])
        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_ORDER_ONLY,
            actor="drive-queue",
            summary="ordering-only (#4263), not a real dependency",
            repo="quadraui",
            issue=3090,
            details={"after": ["quadraui#3200"]},
        )
        monkeypatch.setattr(board_doctor_mod, "_issue_open", lambda repo, issue: True)

        notes = sweep_predicted_after_edges()

        assert notes == [
            "quadraui#3090: edge dropped: quadraui#3200 (order-only, target dequeued)"
        ]
        [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 3090]
        assert entry.after == ()
        dropped_events = query_audit_log(
            event_type=EVENT_ORDER_ONLY_DROPPED, category=AUDIT_CATEGORY,
            repo="quadraui", issue=3090,
        )
        assert len(dropped_events["entries"]) == 1

    def test_a_ceiling_blocked_order_only_target_is_dropped_with_audit_row_and_last_reason(
        self, monkeypatch,
    ) -> None:
        """The issue's own acceptance shape, end to end: an `--order-only`
        edge pointed at a row that gave up on the #2972 fix-round ceiling
        is dropped, with a durable audit row AND an immediately-visible
        `last_reason`."""
        import coord.board_doctor as board_doctor_mod
        from coord.audit import query_audit_log, record_audit
        from coord.overlap_predict import AUDIT_CATEGORY, EVENT_ORDER_ONLY, EVENT_ORDER_ONLY_DROPPED
        from coord.state import enqueue_drive_queue, list_drive_queue

        _seed_ceiling_blocked_entry("quadraui", 3200)
        enqueue_drive_queue("quadraui", 3090, after=["quadraui#3200"])
        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_ORDER_ONLY,
            actor="drive-queue",
            summary="ordering-only (#4263), not a real dependency",
            repo="quadraui",
            issue=3090,
            details={"after": ["quadraui#3200"]},
        )
        monkeypatch.setattr(board_doctor_mod, "_issue_open", lambda repo, issue: True)

        notes = sweep_predicted_after_edges()

        assert notes == [
            "quadraui#3090: edge dropped: quadraui#3200 (order-only, target blocked)"
        ]
        [row] = [r for r in list_drive_queue() if r["issue_number"] == 3090]
        assert row["last_reason"] == (
            "edge dropped: quadraui#3200 (order-only, target blocked)"
        )
        dropped_events = query_audit_log(
            event_type=EVENT_ORDER_ONLY_DROPPED, category=AUDIT_CATEGORY,
            repo="quadraui", issue=3090,
        )
        assert len(dropped_events["entries"]) == 1

    def test_a_plain_after_edge_in_the_same_position_is_kept(self, monkeypatch) -> None:
        """No `EVENT_ORDER_ONLY` (or `EVENT_PREDICTED`) audit row was ever
        written for this entry's own `add` — the plain `--after` shape —
        so the edge survives even though its target gave up on the
        ceiling."""
        import coord.board_doctor as board_doctor_mod
        from coord.drive_queue import entries_from_rows
        from coord.state import enqueue_drive_queue, list_drive_queue

        _seed_ceiling_blocked_entry("quadraui", 3200)
        enqueue_drive_queue("quadraui", 3194, after=["quadraui#3200"])
        monkeypatch.setattr(board_doctor_mod, "_issue_open", lambda repo, issue: True)

        notes = sweep_predicted_after_edges()

        assert notes == []
        [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 3194]
        assert entry.after == ("quadraui#3200",)


class TestSplitRepointCarriesPredictedProvenance:
    """#4263: a split re-point that lands a dependent's edge onto the
    sink children must not silently turn a PREDICTED edge into an
    untouchable operator-looking one — see
    :func:`coord.drive_queue.record_predicted_after_split_rewrite` and its
    call site in
    :func:`coord.decomposition_chat._repoint_queued_dependents_at_split`.
    """

    def test_a_predicted_edge_survives_the_rewrite_as_predicted(self) -> None:
        from coord.audit import record_audit
        from coord.drive_queue import (
            entry_key,
            record_predicted_after_split_rewrite,
            rewrite_after_for_split,
        )
        from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED, predicted_after_targets

        original_key = entry_key("quadraui", 3089)
        sink_keys = [entry_key("quadraui", 3202)]
        dependent_repo, dependent_issue = "quadraui", 3090
        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_PREDICTED,
            actor="drive-queue",
            summary="predicted file overlap (#2247)",
            repo=dependent_repo,
            issue=dependent_issue,
            details={"applied_after": [original_key], "after": [original_key]},
        )

        new_after = rewrite_after_for_split([original_key], original_key, sink_keys)
        record_predicted_after_split_rewrite(
            dependent_repo, dependent_issue, original_key, sink_keys,
        )

        assert new_after == sink_keys
        assert sink_keys[0] in predicted_after_targets(dependent_repo, dependent_issue)

    def test_an_operator_edge_is_rewritten_with_no_new_provenance_record(self) -> None:
        """No :data:`EVENT_PREDICTED` row was ever written for this
        dependent — an operator's own `--after` — so the rewrite carries
        nothing new across the split."""
        from coord.drive_queue import entry_key, record_predicted_after_split_rewrite
        from coord.overlap_predict import predicted_after_targets

        original_key = entry_key("quadraui", 3089)
        sink_keys = [entry_key("quadraui", 3202)]
        dependent_repo, dependent_issue = "quadraui", 3091

        record_predicted_after_split_rewrite(
            dependent_repo, dependent_issue, original_key, sink_keys,
        )

        assert predicted_after_targets(dependent_repo, dependent_issue) == frozenset()

    def test_end_to_end_through_the_real_repoint_helper(self) -> None:
        """Drives `_repoint_queued_dependents_at_split` itself — the exact
        quadraui#3089 -> #3200 -> #3202 shape the issue names — and
        confirms the re-pointed dependent's new edge reads back as
        predicted."""
        from coord.audit import record_audit
        from coord.decomposition_chat import _repoint_queued_dependents_at_split
        from coord.drive_queue import entries_from_rows, entry_key
        from coord.milestone_order import WorkOrderNode
        from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED, predicted_after_targets
        from coord.state import enqueue_drive_queue, list_drive_queue

        original_key = entry_key("quadraui", 3089)
        enqueue_drive_queue("quadraui", 3090, after=[original_key])
        record_audit(
            tier="business",
            category=AUDIT_CATEGORY,
            event_type=EVENT_PREDICTED,
            actor="drive-queue",
            summary="predicted file overlap (#2247)",
            repo="quadraui",
            issue=3090,
            details={"applied_after": [original_key], "after": [original_key]},
        )
        remapped_nodes = (
            WorkOrderNode(issue_number=3200),
            WorkOrderNode(issue_number=3201, after=(3200,)),
            WorkOrderNode(issue_number=3202, after=(3201,)),
        )

        _repoint_queued_dependents_at_split(
            repo_name="quadraui",
            original_issue=3089,
            epic_number=3199,
            remapped_nodes=remapped_nodes,
            origin="test",
        )

        sink_key = entry_key("quadraui", 3202)
        [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 3090]
        assert entry.after == (sink_key,)
        assert sink_key in predicted_after_targets("quadraui", 3090)


class TestMergedPartialDependentHolds:
    """#4177: a dependent's own ``after=`` edge is satisfied the instant its
    prerequisite's PR merges, whatever ``ISSUE_RESOLUTION:`` it carried —
    these are the shapes that hold it anyway until the remainder lands."""

    def test_a_waiting_dependent_of_an_open_merged_partial_prereq_is_held(
        self,
    ) -> None:
        prereq = QueueEntry(
            repo="quadraui", issue=2984, state=STATE_MERGED_PARTIAL,
        )
        dependent = QueueEntry(
            repo="quadraui", issue=2986, state=STATE_WAITING,
            after=(prereq.key,),
        )
        held: list[tuple[str, str]] = []
        recorded: list[tuple[str, str, tuple[str, ...]]] = []

        notes = merged_partial_dependent_holds(
            [prereq, dependent],
            issue_open=lambda repo, issue: True,
            hold=lambda e, reason: held.append((e.key, reason)),
            record=lambda e, action, deps: recorded.append((e.key, action, deps)),
        )

        assert notes == [f"{dependent.key}: held: waiting on {prereq.key}"]
        [(key, reason)] = held
        assert key == dependent.key
        assert queue_diagnose.is_partial_remainder_hold_reason(reason)
        assert prereq.key in reason
        assert recorded == [(dependent.key, "held", (prereq.key,))]

    def test_a_dependent_of_a_merged_partial_prereq_whose_issue_already_closed_is_not_held(
        self,
    ) -> None:
        """The remainder was filed (or the issue otherwise resolved) and
        closed — the row's own `state` column has not caught up yet (#3945
        never dequeues a `merged-partial` row), but the live issue state
        already says there is nothing left to wait for."""
        prereq = QueueEntry(
            repo="quadraui", issue=2984, state=STATE_MERGED_PARTIAL,
        )
        dependent = QueueEntry(
            repo="quadraui", issue=2986, state=STATE_WAITING,
            after=(prereq.key,),
        )
        held: list[tuple[str, str]] = []

        notes = merged_partial_dependent_holds(
            [prereq, dependent],
            issue_open=lambda repo, issue: False,
            hold=lambda e, reason: held.append((e.key, reason)),
        )

        assert notes == []
        assert held == []

    def test_a_running_or_already_blocked_entry_is_never_newly_held(self) -> None:
        """Only a dispatchable `waiting` row is a hold candidate — a row
        already `running` (launched before the prereq went partial) or
        `blocked` for an unrelated reason is left exactly as it is."""
        prereq = QueueEntry(
            repo="quadraui", issue=2984, state=STATE_MERGED_PARTIAL,
        )
        running = QueueEntry(
            repo="quadraui", issue=2985, state=STATE_RUNNING,
            attempts=1, launched_at=1.0, after=(prereq.key,),
        )
        blocked_other = QueueEntry(
            repo="quadraui", issue=2987, state=STATE_BLOCKED,
            last_reason="(#1844) guard refusal", after=(prereq.key,),
        )
        held: list[str] = []

        notes = merged_partial_dependent_holds(
            [prereq, running, blocked_other],
            issue_open=lambda repo, issue: True,
            hold=lambda e, reason: held.append(e.key),
        )

        assert notes == []
        assert held == []

    def test_a_held_entry_is_released_once_the_remainder_is_filed(self) -> None:
        """The prereq's issue closed (the remainder was filed): the
        dependent, previously held by THIS module's own marker, resumes."""
        prereq = QueueEntry(
            repo="quadraui", issue=2984, state=STATE_MERGED_PARTIAL,
        )
        held_reason = queue_diagnose.partial_remainder_hold_reason((prereq.key,))
        dependent = QueueEntry(
            repo="quadraui", issue=2986, state=STATE_BLOCKED,
            last_reason=held_reason, after=(prereq.key,),
        )
        released: list[str] = []
        recorded: list[tuple[str, str, tuple[str, ...]]] = []

        notes = merged_partial_dependent_holds(
            [prereq, dependent],
            issue_open=lambda repo, issue: False,
            release=lambda e: released.append(e.key),
            record=lambda e, action, deps: recorded.append((e.key, action, deps)),
        )

        assert notes == [f"{dependent.key}: released: merged-partial remainder resolved"]
        assert released == [dependent.key]
        assert recorded == [(dependent.key, "released", (prereq.key,))]

    def test_a_blocked_entry_for_an_unrelated_reason_is_never_released(self) -> None:
        """A `blocked` row this module never held (no marker in
        `last_reason`) must never be resumed just because its `after=`
        prereq happens to no longer be an unresolved merged-partial one —
        that is a different reconciler's row to manage."""
        dependent = QueueEntry(
            repo="quadraui", issue=2987, state=STATE_BLOCKED,
            last_reason="(#1844) guard refusal",
        )
        released: list[str] = []

        notes = merged_partial_dependent_holds(
            [dependent], issue_open=lambda repo, issue: False,
            release=lambda e: released.append(e.key),
        )

        assert notes == []
        assert released == []

    def test_a_dep_dequeued_entirely_is_treated_as_resolved_not_held_forever(self) -> None:
        """A prereq row absent from the live queue (an operator `remove`,
        or any other sweep that dequeued it) is not a candidate for
        holding forever — only a row THIS cause still names counts."""
        dependent = QueueEntry(
            repo="quadraui", issue=2986, state=STATE_WAITING,
            after=("quadraui#2984",),
        )
        held: list[str] = []

        notes = merged_partial_dependent_holds(
            [dependent], issue_open=lambda repo, issue: True,
            hold=lambda e, reason: held.append(e.key),
        )

        assert notes == []
        assert held == []

    def test_multiple_unresolved_prereqs_are_all_named_in_the_hold_reason(self) -> None:
        first = QueueEntry(repo="quadraui", issue=2984, state=STATE_MERGED_PARTIAL)
        second = QueueEntry(repo="quadraui", issue=2985, state=STATE_MERGED_PARTIAL)
        dependent = QueueEntry(
            repo="quadraui", issue=2986, state=STATE_WAITING,
            after=(first.key, second.key),
        )
        recorded: list[tuple[str, str, tuple[str, ...]]] = []

        notes = merged_partial_dependent_holds(
            [first, second, dependent],
            issue_open=lambda repo, issue: True,
            record=lambda e, action, deps: recorded.append((e.key, action, deps)),
        )

        assert notes == [f"{dependent.key}: held: waiting on {first.key}, {second.key}"]
        assert recorded == [(dependent.key, "held", (first.key, second.key))]

    def test_the_hold_marker_is_recognised_as_a_permanent_block_by_drive_queue(
        self,
    ) -> None:
        """(#4177) must be one of `coord.drive_queue._PERMANENT_BLOCK_
        MARKERS`, or the tick's own unreachable-wait/after= reconcilers
        would silently resume a held row out from under this sweep — see
        `coord.drive_queue._PERMANENT_BLOCK_MARKERS`'s own `(#4177)` entry."""
        from coord.drive_queue import is_permanent_block_reason

        reason = queue_diagnose.partial_remainder_hold_reason(("quadraui#2984",))

        assert is_permanent_block_reason(reason)

    def test_an_issue_open_resolver_that_raises_holds_rather_than_releases(
        self,
    ) -> None:
        """An unreadable `gh` response must never release a hold: release
        is the PERMISSIVE direction here (it resumes dispatch into the gap
        this hold exists to prevent), so a resolver exception reads as
        "still unresolved", the opposite of `_issue_open`'s own
        fail-closed-on-uncertainty default used elsewhere in this module."""
        prereq = QueueEntry(
            repo="quadraui", issue=2984, state=STATE_MERGED_PARTIAL,
        )
        held_reason = queue_diagnose.partial_remainder_hold_reason((prereq.key,))
        dependent = QueueEntry(
            repo="quadraui", issue=2986, state=STATE_BLOCKED,
            last_reason=held_reason, after=(prereq.key,),
        )
        released: list[str] = []

        def _boom(repo: str, issue: int) -> bool:
            raise RuntimeError("gh: rate limited")

        notes = merged_partial_dependent_holds(
            [prereq, dependent],
            issue_open=_boom,
            release=lambda e: released.append(e.key),
        )

        assert notes == []
        assert released == []

    def test_the_default_resolver_holds_on_an_unreadable_gh_response(
        self,
    ) -> None:
        """`_dep_issue_still_unresolved` — the production default — must
        read `get_issue_state`'s `None` ("couldn't tell") as unresolved,
        not as a positive `"closed"` signal; only a confirmed `"closed"`
        reading may release."""
        from coord.board_doctor import _dep_issue_still_unresolved

        with patch(
            "coord.github_ops.get_issue_state", lambda repo, issue: None,
        ):
            assert _dep_issue_still_unresolved("quadraui", 2984) is True
        with patch(
            "coord.github_ops.get_issue_state", lambda repo, issue: "open",
        ):
            assert _dep_issue_still_unresolved("quadraui", 2984) is True
        with patch(
            "coord.github_ops.get_issue_state", lambda repo, issue: "closed",
        ):
            assert _dep_issue_still_unresolved("quadraui", 2984) is False

    def test_an_order_only_edge_to_an_upstream_parked_remainder_is_never_held(
        self,
    ) -> None:
        """#4268: the prereq's issue is still open (parked as an upstream
        tracker, not closed) — but the dependent's edge to it is purely
        ordering, so this must never hold at all, let alone need an
        operator remove+add."""
        prereq = QueueEntry(
            repo="quadrafiles", issue=66, state=STATE_MERGED_PARTIAL,
        )
        dependent = QueueEntry(
            repo="quadrafiles", issue=70, state=STATE_WAITING,
            after=(prereq.key,),
        )
        held: list[str] = []

        notes = merged_partial_dependent_holds(
            [prereq, dependent],
            issue_open=lambda repo, issue: True,
            hold=lambda e, reason: held.append(e.key),
            is_ordering_only_after=lambda repo, issue, dep: True,
            is_remainder_upstream_parked=lambda repo, issue: True,
        )

        assert notes == []
        assert held == []

    def test_an_already_held_order_only_dependent_releases_with_no_remove_add(
        self,
    ) -> None:
        """#4268's own acceptance bar: a dependent THIS sweep already held
        on an earlier pass resumes the moment the remainder is confirmed
        upstream-parked — no operator remove+add required."""
        prereq = QueueEntry(
            repo="quadrafiles", issue=69, state=STATE_MERGED_PARTIAL,
        )
        held_reason = queue_diagnose.partial_remainder_hold_reason((prereq.key,))
        dependent = QueueEntry(
            repo="quadrafiles", issue=107, state=STATE_BLOCKED,
            last_reason=held_reason, after=(prereq.key,),
        )
        released: list[str] = []

        notes = merged_partial_dependent_holds(
            [prereq, dependent],
            issue_open=lambda repo, issue: True,
            release=lambda e: released.append(e.key),
            is_ordering_only_after=lambda repo, issue, dep: True,
            is_remainder_upstream_parked=lambda repo, issue: True,
        )

        assert notes == [f"{dependent.key}: released: merged-partial remainder resolved"]
        assert released == [dependent.key]

    def test_a_plain_declared_edge_to_an_upstream_parked_remainder_still_holds(
        self,
    ) -> None:
        """#4268's other half: an operator/epic plain `--after` edge is
        unaffected by the remainder being upstream-parked — it keeps
        waiting for the prereq's own issue to actually close."""
        prereq = QueueEntry(
            repo="quadrafiles", issue=66, state=STATE_MERGED_PARTIAL,
        )
        dependent = QueueEntry(
            repo="quadrafiles", issue=70, state=STATE_WAITING,
            after=(prereq.key,),
        )
        held: list[str] = []

        notes = merged_partial_dependent_holds(
            [prereq, dependent],
            issue_open=lambda repo, issue: True,
            hold=lambda e, reason: held.append(e.key),
            is_ordering_only_after=lambda repo, issue, dep: False,
            is_remainder_upstream_parked=lambda repo, issue: True,
        )

        assert notes == [f"{dependent.key}: held: waiting on {prereq.key}"]
        assert held == [dependent.key]

    def test_a_plain_declared_edge_to_a_parked_remainder_names_the_ref_and_remedy(
        self,
    ) -> None:
        """(#4450) A hard edge that stays held because the remainder is
        parked upstream — not durably recorded as 'not yet filed' — must
        still name the upstream ref and the `--order-only` remedy, rather
        than the plain #4177 text that implies nothing happened yet."""
        prereq = QueueEntry(
            repo="quadrafiles", issue=66, state=STATE_MERGED_PARTIAL,
        )
        dependent = QueueEntry(
            repo="quadrafiles", issue=70, state=STATE_WAITING,
            after=(prereq.key,),
        )
        held_reasons: dict[str, str] = {}

        notes = merged_partial_dependent_holds(
            [prereq, dependent],
            issue_open=lambda repo, issue: True,
            hold=lambda e, reason: held_reasons.__setitem__(e.key, reason),
            is_ordering_only_after=lambda repo, issue, dep: False,
            is_remainder_upstream_parked=lambda repo, issue: True,
            remainder_upstream_park_ref=lambda repo, issue: "quadraui#3536",
        )

        assert notes == [f"{dependent.key}: held: waiting on {prereq.key}"]
        reason = held_reasons[dependent.key]
        assert "parked on upstream quadraui#3536" in reason
        assert "--order-only" in reason
        assert dependent.key in reason
        assert "not been filed yet" not in reason
        assert queue_diagnose.is_partial_remainder_hold_reason(reason)

    def test_a_plain_edge_to_a_park_with_no_recorded_ref_still_names_the_remedy(
        self,
    ) -> None:
        """A park that recorded no ref still releases an order-only edge, so
        the hard-edge hold reason names `--order-only` rather than "not been
        filed yet"; a dep that is not parked keeps the plain #4177 text."""
        parked = QueueEntry(repo="quadrafiles", issue=66, state=STATE_MERGED_PARTIAL)
        unparked = QueueEntry(repo="quadrafiles", issue=67, state=STATE_MERGED_PARTIAL)
        dependent = QueueEntry(
            repo="quadrafiles", issue=70, state=STATE_WAITING,
            after=(parked.key,),
        )
        other = QueueEntry(
            repo="quadrafiles", issue=71, state=STATE_WAITING,
            after=(unparked.key,),
        )
        held_reasons: dict[str, str] = {}

        merged_partial_dependent_holds(
            [parked, unparked, dependent, other],
            issue_open=lambda repo, issue: True,
            hold=lambda e, reason: held_reasons.__setitem__(e.key, reason),
            is_ordering_only_after=lambda repo, issue, dep: False,
            is_remainder_upstream_parked=lambda repo, issue: issue == 66,
            remainder_upstream_park_ref=lambda repo, issue: None,
        )

        reason = held_reasons[dependent.key]
        assert "parked on upstream an upstream issue" in reason
        assert f"add --order-only to {dependent.key}'s edge(s)" in reason
        assert "not been filed yet" not in reason
        assert queue_diagnose.is_partial_remainder_hold_reason(reason)
        assert "not been filed yet" in held_reasons[other.key]

    def test_an_order_only_edge_whose_remainder_is_not_yet_tracked_still_holds(
        self,
    ) -> None:
        """An order-only edge alone is not enough — the remainder must ALSO
        be confirmed parked; a still-pending follow-through (no disposition
        recorded yet) keeps the hold exactly as before #4268."""
        prereq = QueueEntry(
            repo="quadrafiles", issue=66, state=STATE_MERGED_PARTIAL,
        )
        dependent = QueueEntry(
            repo="quadrafiles", issue=70, state=STATE_WAITING,
            after=(prereq.key,),
        )
        held: list[str] = []

        notes = merged_partial_dependent_holds(
            [prereq, dependent],
            issue_open=lambda repo, issue: True,
            hold=lambda e, reason: held.append(e.key),
            is_ordering_only_after=lambda repo, issue, dep: True,
            is_remainder_upstream_parked=lambda repo, issue: False,
        )

        assert notes == [f"{dependent.key}: held: waiting on {prereq.key}"]
        assert held == [dependent.key]

    def test_an_ordering_checker_that_raises_holds_rather_than_releases(
        self,
    ) -> None:
        """Same fail-closed posture as *issue_open*'s own exception case: an
        unreadable ordering/parked check must never release a hold."""
        prereq = QueueEntry(
            repo="quadrafiles", issue=66, state=STATE_MERGED_PARTIAL,
        )
        dependent = QueueEntry(
            repo="quadrafiles", issue=70, state=STATE_WAITING,
            after=(prereq.key,),
        )
        held: list[str] = []

        def _boom(*args: object) -> bool:
            raise RuntimeError("audit log unreachable")

        notes = merged_partial_dependent_holds(
            [prereq, dependent],
            issue_open=lambda repo, issue: True,
            hold=lambda e, reason: held.append(e.key),
            is_ordering_only_after=_boom,
            is_remainder_upstream_parked=lambda repo, issue: True,
        )

        assert notes == [f"{dependent.key}: held: waiting on {prereq.key}"]
        assert held == [dependent.key]


class TestSweepMergedPartialDependentHoldsIntegration:
    """#4177: the production wiring, end-to-end through the real audit log
    and drive-queue DB."""

    def test_real_held_entry_is_persisted_blocked_with_the_marker_reason(self) -> None:
        from coord.drive_queue import entries_from_rows
        from coord.state import enqueue_drive_queue, list_drive_queue

        enqueue_drive_queue("quadraui", 2984)
        state.update_drive_queue_entry(
            "quadraui", 2984, state=STATE_MERGED_PARTIAL,
        )
        enqueue_drive_queue("quadraui", 2986, after=["quadraui#2984"])

        with patch("coord.board_doctor._dep_issue_still_unresolved", lambda repo, issue: True):
            notes = sweep_merged_partial_dependent_holds()

        assert notes == ["quadraui#2986: held: waiting on quadraui#2984"]
        [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 2986]
        assert entry.state == STATE_BLOCKED
        assert queue_diagnose.is_partial_remainder_hold_reason(entry.last_reason)

    def test_real_hold_is_recorded_in_the_audit_log(self) -> None:
        from coord.audit import query_audit_log
        from coord.board_doctor import (
            AUDIT_CATEGORY_PARTIAL_REMAINDER_HOLD,
            EVENT_PARTIAL_REMAINDER_HELD,
        )
        from coord.state import enqueue_drive_queue

        enqueue_drive_queue("quadraui", 2984)
        state.update_drive_queue_entry(
            "quadraui", 2984, state=STATE_MERGED_PARTIAL,
        )
        enqueue_drive_queue("quadraui", 2990, after=["quadraui#2984"])

        with patch("coord.board_doctor._dep_issue_still_unresolved", lambda repo, issue: True):
            sweep_merged_partial_dependent_holds()

        events = query_audit_log(
            event_type=EVENT_PARTIAL_REMAINDER_HELD,
            category=AUDIT_CATEGORY_PARTIAL_REMAINDER_HOLD,
            repo="quadraui", issue=2990,
        )
        assert len(events["entries"]) == 1

    def test_real_held_entry_is_released_once_the_prereq_issue_closes(self) -> None:
        from coord.drive_queue import entries_from_rows
        from coord.state import enqueue_drive_queue, list_drive_queue

        enqueue_drive_queue("quadraui", 2984)
        state.update_drive_queue_entry(
            "quadraui", 2984, state=STATE_MERGED_PARTIAL,
        )
        enqueue_drive_queue("quadraui", 2991, after=["quadraui#2984"])
        held_reason = queue_diagnose.partial_remainder_hold_reason(
            ("quadraui#2984",),
        )
        state.update_drive_queue_entry(
            "quadraui", 2991, state=STATE_BLOCKED, last_reason=held_reason,
        )

        with patch("coord.board_doctor._dep_issue_still_unresolved", lambda repo, issue: False):
            notes = sweep_merged_partial_dependent_holds()

        assert notes == [
            "quadraui#2991: released: merged-partial remainder resolved"
        ]
        [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 2991]
        assert entry.state == STATE_WAITING

    def test_dry_run_computes_but_never_writes(self) -> None:
        from coord.drive_queue import entries_from_rows
        from coord.state import enqueue_drive_queue, list_drive_queue

        enqueue_drive_queue("quadraui", 2984)
        state.update_drive_queue_entry(
            "quadraui", 2984, state=STATE_MERGED_PARTIAL,
        )
        enqueue_drive_queue("quadraui", 2992, after=["quadraui#2984"])

        with patch("coord.board_doctor._dep_issue_still_unresolved", lambda repo, issue: True):
            notes = sweep_merged_partial_dependent_holds(dry_run=True)

        assert notes == ["quadraui#2992: held: waiting on quadraui#2984"]
        [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 2992]
        assert entry.state == STATE_WAITING

    def test_a_dropped_audit_record_is_logged_not_silent(self, caplog) -> None:
        """The hold/release row write still lands even when `record_audit`
        itself raises — but the dropped record must be OBSERVABLE: #4177
        requires an audit trail for every hold, so losing one with no
        trace anywhere is itself a defect worth a human's attention."""
        import logging

        from coord.drive_queue import entries_from_rows
        from coord.state import enqueue_drive_queue, list_drive_queue

        enqueue_drive_queue("quadraui", 2984)
        state.update_drive_queue_entry(
            "quadraui", 2984, state=STATE_MERGED_PARTIAL,
        )
        enqueue_drive_queue("quadraui", 2993, after=["quadraui#2984"])

        with (
            patch(
                "coord.board_doctor._dep_issue_still_unresolved",
                lambda repo, issue: True,
            ),
            patch(
                "coord.audit.record_audit",
                side_effect=RuntimeError("db locked"),
            ),
            caplog.at_level(logging.WARNING, logger="coord.board_doctor"),
        ):
            notes = sweep_merged_partial_dependent_holds()

        assert notes == ["quadraui#2993: held: waiting on quadraui#2984"]
        [entry] = [e for e in entries_from_rows(list_drive_queue()) if e.issue == 2993]
        assert entry.state == STATE_BLOCKED
        assert any(
            "merged-partial dependent hold audit record failed" in r.message
            for r in caplog.records
        )


class TestRunSweepHoldsMergedPartialDependents:
    """#4177: :func:`run_sweep` wires the hold sweep in the same advisory,
    kill-switched way it already wires :func:`sweep_predicted_after_edges`
    (#4037)."""

    def test_run_sweep_reports_held_dependents(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([], Board()),
        )
        config = Config(repos=[], machines=[])

        def fake_hold_sweep(*, dry_run, config):
            return ["quadraui#2986: held: waiting on quadraui#2984"]

        report = board_doctor_mod.run_sweep(
            config=config,
            followthrough=False,
            drop_predicted_after_edges=False,
            auto_refile=False,
            conflict_fix_ceiling_requeue=False,
            config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
            merged_partial_dependent_hold_sweep=fake_hold_sweep,
        )

        assert report.held_merged_partial_dependents == [
            "quadraui#2986: held: waiting on quadraui#2984"
        ]

    def test_hold_merged_partial_dependents_false_disables_the_pass(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([], Board()),
        )
        config = Config(repos=[], machines=[])
        calls: list[Any] = []

        def fake_hold_sweep(*, dry_run, config):
            calls.append(1)
            return []

        board_doctor_mod.run_sweep(
            config=config,
            followthrough=False,
            drop_predicted_after_edges=False,
            auto_refile=False,
            conflict_fix_ceiling_requeue=False,
            config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
            hold_merged_partial_dependents=False,
            merged_partial_dependent_hold_sweep=fake_hold_sweep,
        )

        assert calls == []

    def test_a_failed_hold_sweep_is_advisory_and_never_sinks_the_report(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([], Board()),
        )
        config = Config(repos=[], machines=[])

        def failing_hold_sweep(*, dry_run, config):
            raise RuntimeError("boom")

        report = board_doctor_mod.run_sweep(
            config=config,
            followthrough=False,
            drop_predicted_after_edges=False,
            auto_refile=False,
            conflict_fix_ceiling_requeue=False,
            config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
            merged_partial_dependent_hold_sweep=failing_hold_sweep,
        )

        assert report.held_merged_partial_dependents == []


class TestSelfCorrectionAfterDropIsExistingBehaviour:
    """#4037: dropping a stale predicted edge must never disable the
    ordinary predictor. The moment a previously-dropped target has a REAL
    branch again, :func:`coord.overlap_predict.predict_overlap` — entirely
    unchanged by this sweep — still orders a fresh candidate against it."""

    def test_predict_overlap_still_orders_against_the_relaunched_target(self) -> None:
        from coord.overlap_predict import SOURCE_BRANCH, Footprint, predict_overlap

        footprints = [
            Footprint(
                key="quadraui#2532",
                issue_number=2532,
                files=("src/extra_paint.rs",),
                source=SOURCE_BRANCH,
                branch="quadraui-2532-fix",
            ),
        ]

        prediction = predict_overlap(
            candidate_files=["src/extra_paint.rs"], footprints=footprints,
        )

        assert prediction.after_keys == ("quadraui#2532",)


class TestBranchMergedGuardRows:
    """:func:`branch_merged_guard_rows` — the `StuckRow` source that feeds
    :func:`run_refile_sweep` (#4038)."""

    def test_a_branch_merged_guard_entry_is_flagged(self) -> None:
        from coord.dispatch_liveness import BRANCH_MERGED_GUARD_MARKER

        entry = QueueEntry(
            repo="quadraui", issue=2467, state=STATE_BLOCKED,
            last_reason=(
                "quadraui#2467's branch has already merged into the target "
                f"branch — dispatching now cannot matter (#3376). "
                f"{BRANCH_MERGED_GUARD_MARKER} — refused by a pre-dispatch "
                "guard, which cannot change on retry (#1844); blocking "
                "without spending an attempt"
            ),
        )
        [row] = branch_merged_guard_rows([entry])
        assert row.key == "quadraui#2467"
        assert row.queue == "drive-queue"
        assert row.cause == CAUSE_BRANCH_MERGED_GUARD
        assert row.fresh is True

    def test_a_plain_blocked_entry_is_not_flagged(self) -> None:
        plain = QueueEntry(
            repo="quadraui", issue=1, state=STATE_BLOCKED,
            last_reason="refused by a pre-dispatch guard (#1844)",
        )
        waiting = QueueEntry(repo="quadraui", issue=2, state=STATE_WAITING)
        assert branch_merged_guard_rows([plain, waiting]) == []


class TestReclassifyBranchMergedGuard:
    """:func:`_reclassify_branch_merged_guard` must win over whatever cause
    the episode walk already assigned, since the marker is deterministic
    and the episode walk's own guess can be wrong (#4038)."""

    def test_overrides_an_existing_generic_cause(self) -> None:
        from coord.dispatch_liveness import BRANCH_MERGED_GUARD_MARKER

        entry = QueueEntry(
            repo="quadraui", issue=2467, state=STATE_BLOCKED,
            last_reason=f"some refusal text {BRANCH_MERGED_GUARD_MARKER}",
        )
        row = StuckRow(
            queue="drive-queue", key="quadraui#2467", state=STATE_BLOCKED,
            cause=queue_diagnose.CAUSE_UNKNOWN, confidence="low",
        )
        [reclassified] = _reclassify_branch_merged_guard(
            [row], {"quadraui#2467": entry},
        )
        assert reclassified.cause == CAUSE_BRANCH_MERGED_GUARD

    def test_leaves_an_unrelated_row_untouched(self) -> None:
        entry = QueueEntry(
            repo="quadraui", issue=9, state=STATE_BLOCKED,
            last_reason="refused by a pre-dispatch guard (#1844)",
        )
        row = StuckRow(
            queue="drive-queue", key="quadraui#9", state=STATE_BLOCKED,
            cause=queue_diagnose.CAUSE_GATE_BLOCKED, confidence="high",
        )
        [reclassified] = _reclassify_branch_merged_guard(
            [row], {"quadraui#9": entry},
        )
        assert reclassified.cause == queue_diagnose.CAUSE_GATE_BLOCKED


class TestBuildRefileCandidate:
    """:func:`build_refile_candidate` — the real (best-effort)
    :class:`~coord.board_doctor_followthrough.RefileCandidate` builder."""

    def test_pulls_issue_epic_and_queue_snapshot(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        def fake_get_issue(repo, number):
            if number == 2467:
                return {
                    "number": 2467, "title": "Py-port the app layer",
                    "body": "Do A. Do B.", "milestone": {"title": "M1"},
                    "labels": [{"name": "backend:python"}],
                }
            raise AssertionError(f"unexpected issue number {number}")

        monkeypatch.setattr("coord.github_ops.get_issue", fake_get_issue)
        monkeypatch.setattr(
            "coord.github_ops.get_issue_parent", lambda repo, number: {"number": 50},
        )
        entry = QueueEntry(
            repo="quadraui", issue=2467, position=3, state=STATE_BLOCKED,
            after=("quadraui#2400",), machine="precision",
        )

        candidate = board_doctor_mod.build_refile_candidate(
            "quadraui", 2467, config=Config(repos=[], machines=[]), entry=entry,
        )

        assert candidate.repo_name == "quadraui" and candidate.issue_number == 2467
        assert candidate.title == "Py-port the app layer"
        assert candidate.epic_number == 50
        assert candidate.milestone == "M1"
        assert candidate.labels == ("backend:python",)
        assert candidate.queue_position == 3
        assert candidate.queue_after == ("quadraui#2400",)
        assert candidate.queue_machine == "precision"


class _FakeRefileWriter:
    def __init__(self, *, new_number: int = 2739) -> None:
        self.new_number = new_number
        self.created: list[tuple[str, str]] = []
        self.closed: list[int] = []
        self.commented: list[tuple[int, str]] = []
        self.epic_bodies: dict[int, str] = {}
        self.linked: list[tuple[int, int]] = []

    def create_issue(self, repo_name, *, title, body, milestone, labels=()):
        self.created.append((title, body))
        return self.new_number

    def add_child(self, repo_name, *, epic, child, after):
        self.linked.append((epic, child))

    def get_issue_body(self, repo_name, number):
        return self.epic_bodies.get(number, "")

    def set_issue_body(self, repo_name, number, body):
        self.epic_bodies[number] = body

    def close_issue(self, repo_name, number, *, comment):
        self.closed.append(number)

    def comment_issue(self, repo_name, number, *, body):
        self.commented.append((number, body))


class TestRunRefileSweep:
    """:func:`run_refile_sweep` — the production wiring between a
    `branch-merged-guard` :class:`StuckRow` and
    :func:`coord.board_doctor_followthrough.run_refile` (#4038)."""

    @pytest.fixture(autouse=True)
    def _default_still_merged(self, monkeypatch):
        """#4061: `run_refile_sweep` re-checks liveness
        (`coord.claim.any_matching_branch_merged`) before refiling anything
        — every test in this class except the dedicated false-positive one
        below exercises the ordinary "genuinely merged" shape, so default
        the live recheck to `True` here rather than repeating this stub in
        every single test."""
        monkeypatch.setattr(
            "coord.claim.any_matching_branch_merged", lambda *a, **k: True
        )

    @staticmethod
    def _config(*, opted_in: bool = True) -> Config:
        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(auto_refile=opted_in),
        )
        return Config(repos=[repo], machines=[])

    @staticmethod
    def _fake_plan_leg(remainder_on_default_branch: bool, evidence: str = "e"):
        import json as _json

        def leg(prompt, *, partial, config):
            payload = {
                "remainder_on_default_branch": remainder_on_default_branch,
                "evidence": evidence,
            }
            return ft.PlanLegResult(
                assignment_id="plan-1", output="```json\n" + _json.dumps(payload) + "\n```",
            )
        return leg

    def _row(self, issue: int = 2467) -> StuckRow:
        return StuckRow(
            queue="drive-queue", key=f"quadraui#{issue}", state=STATE_BLOCKED,
            cause=CAUSE_BRANCH_MERGED_GUARD, confidence="high",
        )

    def _stub_get_issue(self, monkeypatch, *, epic_number: int | None = None) -> None:
        def fake_get_issue(repo, number):
            return {"number": number, "title": "T", "body": "B"}
        monkeypatch.setattr("coord.github_ops.get_issue", fake_get_issue)
        monkeypatch.setattr(
            "coord.github_ops.get_issue_parent",
            lambda repo, number: {"number": epic_number} if epic_number else None,
        )

    def test_remainder_absent_refiles_moves_the_row_and_repoints_dependents(
        self, monkeypatch,
    ) -> None:
        """The #2467 shape: a guard refusal with the remainder still
        missing produces a refile, a moved drive-queue row (same position,
        same `after=`), and a re-pointed dependent."""
        self._stub_get_issue(monkeypatch)
        state.enqueue_drive_queue("quadraui", 2467, after=["quadraui#2400"])
        state.enqueue_drive_queue("quadraui", 2468, after=["quadraui#2467"])
        writer = _FakeRefileWriter(new_number=2739)

        dispositions = run_refile_sweep(
            [self._row()], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(False, "B is not on develop"),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        disposition = dispositions[0]
        assert disposition.action == ft.ACTION_REFILE_FILED
        assert disposition.follow_ups == [2739]
        assert writer.created and writer.created[0][0] == "T (refile of #2467)"
        assert writer.commented and writer.commented[0][0] == 2467
        assert writer.closed == []  # not closed yet — deferred to step 4

        rows = state.list_drive_queue()
        by_issue = {r["issue_number"]: r for r in rows}
        assert 2467 not in by_issue
        assert 2739 in by_issue
        assert by_issue[2739]["after_json"] == ["quadraui#2400"]
        assert by_issue[2468]["after_json"] == ["quadraui#2739"]
        # #2467 was the head of the queue (position 0) — the refile must
        # inherit that slot, not get appended behind the whole queue
        # (which would put its own dependent, #2468, ahead of it).
        assert by_issue[2739]["position"] == 0
        assert by_issue[2468]["position"] == 1

    def test_remainder_present_closes_the_issue_as_done(self, monkeypatch) -> None:
        self._stub_get_issue(monkeypatch)
        state.enqueue_drive_queue("quadraui", 2467)
        writer = _FakeRefileWriter()

        dispositions = run_refile_sweep(
            [self._row()], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(True, "B already on develop"),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_REFILE_ALL_LANDED
        assert writer.closed == [2467]
        assert writer.created == []

    def test_a_repo_without_opt_in_is_skipped(self, monkeypatch) -> None:
        state.enqueue_drive_queue("quadraui", 2467)
        dispositions = run_refile_sweep(
            [self._row()], config=self._config(opted_in=False),
            issue_open=lambda r, n: True,
        )
        assert dispositions == []

    def test_an_already_closed_issue_is_skipped(self, monkeypatch) -> None:
        state.enqueue_drive_queue("quadraui", 2467)
        dispositions = run_refile_sweep(
            [self._row()], config=self._config(), issue_open=lambda r, n: False,
        )
        assert dispositions == []

    def test_a_row_with_no_matching_queue_entry_is_skipped(self, monkeypatch) -> None:
        """The original row was already refiled by an earlier iteration
        (or a concurrent writer) — retrying would refile it twice."""
        dispositions = run_refile_sweep(
            [self._row()], config=self._config(), issue_open=lambda r, n: True,
        )
        assert dispositions == []

    def test_a_row_matched_twice_in_one_sweep_refiles_only_once(
        self, monkeypatch,
    ) -> None:
        """The same key reaching *rows* twice in one call (e.g. a
        `premise-refusal` episode history reclassified to
        `branch-merged-guard` AND the orphan belt-and-braces scan both
        surfacing it) must file exactly one replacement, not one per
        occurrence — `entries_by_key` is one snapshot read ONCE before the
        loop, so the second occurrence still finds the stale, not-yet-
        dequeued original entry."""
        self._stub_get_issue(monkeypatch)
        state.enqueue_drive_queue("quadraui", 2467)
        writer = _FakeRefileWriter(new_number=2739)

        dispositions = run_refile_sweep(
            [self._row(), self._row()], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(False, "B is not on develop"),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 2
        assert dispositions[0].action == ft.ACTION_REFILE_FILED
        assert dispositions[0].follow_ups == [2739]
        assert dispositions[1].action == ft.ACTION_REFILE_ALREADY_FILED
        assert dispositions[1].follow_ups == [2739]
        assert len(writer.created) == 1

        rows = state.list_drive_queue()
        by_issue = {r["issue_number"]: r for r in rows}
        assert 2467 not in by_issue
        assert 2739 in by_issue

    def test_a_row_whose_write_fails_after_minting_is_not_refiled_again(
        self, monkeypatch,
    ) -> None:
        """`run_refile` sets `follow_up_keys["refile"]` the moment the
        replacement issue is created, before `comment_issue` runs — so a
        `comment_issue` failure still leaves a real, already-created issue
        number behind even though the action comes back
        `ACTION_REFILE_WRITE_FAILED`. A second occurrence of the same key
        in this same sweep must reuse that number, not mint another one."""
        self._stub_get_issue(monkeypatch)
        state.enqueue_drive_queue("quadraui", 2467)

        class _FailCommentWriter(_FakeRefileWriter):
            def comment_issue(self, repo_name, number, *, body):
                raise RuntimeError("transient GitHub write failure")

        writer = _FailCommentWriter(new_number=2739)

        dispositions = run_refile_sweep(
            [self._row(), self._row()], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(False, "B is not on develop"),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 2
        assert dispositions[0].action == ft.ACTION_REFILE_WRITE_FAILED
        assert dispositions[0].follow_ups == [2739]
        assert dispositions[1].action == ft.ACTION_REFILE_ALREADY_FILED
        assert dispositions[1].follow_ups == [2739]
        assert len(writer.created) == 1

    def test_a_later_sweep_does_not_refile_the_same_row_again(
        self, monkeypatch,
    ) -> None:
        """Once a key's refile is recorded as
        :data:`ft.ACTION_REFILE_FILED`, a SEPARATE, later call to
        :func:`run_refile_sweep` (the durable decision log, not this
        call's own in-memory state) must still reuse it rather than
        filing a second one."""
        self._stub_get_issue(monkeypatch)
        state.enqueue_drive_queue("quadraui", 2467)
        writer = _FakeRefileWriter(new_number=2739)

        first = run_refile_sweep(
            [self._row()], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(False, "B is not on develop"),
            writer=writer, issue_open=lambda repo, number: True,
        )
        assert first[0].action == ft.ACTION_REFILE_FILED

        # Simulate the row reappearing in a later sweep's own fresh
        # `rows`/`entries_by_key` (a re-diagnosis pass surfacing the same
        # key again before the original issue is observed closed).
        state.enqueue_drive_queue("quadraui", 2467)
        second = run_refile_sweep(
            [self._row()], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(False, "B is not on develop"),
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(second) == 1
        assert second[0].action == ft.ACTION_REFILE_ALREADY_FILED
        assert second[0].follow_ups == [2739]
        assert len(writer.created) == 1

        # No second replacement issue was filed, but the manual
        # re-`enqueue_drive_queue("quadraui", 2467)` above (standing in for
        # a re-diagnosis pass finding the original row again) is itself
        # outside `run_refile_sweep`'s control — it leaves both the
        # original row and the one refile queued, which is the correct
        # "exactly one refile issue, one queue row per issue" end state.
        rows = state.list_drive_queue()
        by_issue = {r["issue_number"]: r for r in rows}
        assert sorted(by_issue) == [2467, 2739]

    def test_live_recheck_false_positive_requeues_instead_of_refiling(
        self, monkeypatch,
    ) -> None:
        """#4061: quadraui#2539's exact shape — a `branch-merged-guard` row
        whose stored refusal is now a false positive (a zero-commit work
        leg's own residue branch, never a real merge) must be requeued,
        not refiled: there is no remainder to split off when nothing ever
        landed on the original issue."""
        self._stub_get_issue(monkeypatch)
        monkeypatch.setattr(
            "coord.claim.any_matching_branch_merged", lambda *a, **k: False
        )
        state.enqueue_drive_queue("quadraui", 2467)
        writer = _FakeRefileWriter(new_number=2739)

        def _leg(prompt, *, partial, config):
            raise AssertionError(
                "must not dispatch a plan leg for a false-positive row"
            )

        dispositions = run_refile_sweep(
            [self._row()], config=self._config(),
            plan_leg_dispatcher=_leg,
            writer=writer, issue_open=lambda repo, number: True,
        )

        assert len(dispositions) == 1
        disposition = dispositions[0]
        assert disposition.action == ACTION_BRANCH_MERGED_GUARD_FALSE_POSITIVE_REQUEUED
        assert disposition.follow_ups == []
        assert not writer.created

        # The original issue stayed queued (requeued, not replaced) — no
        # refile issue was ever minted.
        rows = state.list_drive_queue()
        by_issue = {r["issue_number"]: r for r in rows}
        assert sorted(by_issue) == [2467]

    def test_live_recheck_false_positive_dry_run_does_not_mutate_the_queue(
        self, monkeypatch,
    ) -> None:
        """#4061: `dry_run=True` must report the same false-positive verdict
        without actually touching the drive queue — same contract
        `run_refile`'s own dry-run path gives for an ordinary refile."""
        self._stub_get_issue(monkeypatch)
        monkeypatch.setattr(
            "coord.claim.any_matching_branch_merged", lambda *a, **k: False
        )
        state.enqueue_drive_queue("quadraui", 2467)
        writer = _FakeRefileWriter(new_number=2739)

        dispositions = run_refile_sweep(
            [self._row()], config=self._config(),
            plan_leg_dispatcher=self._fake_plan_leg(False, "unused"),
            writer=writer, issue_open=lambda repo, number: True,
            dry_run=True,
        )

        assert len(dispositions) == 1
        assert (
            dispositions[0].action
            == ACTION_BRANCH_MERGED_GUARD_FALSE_POSITIVE_REQUEUED
        )
        assert dispositions[0].dry_run is True
        assert not writer.created
        rows = state.list_drive_queue()
        by_issue = {r["issue_number"]: r for r in rows}
        assert sorted(by_issue) == [2467]


class TestRunPendingRefileCloseSweep:
    """:func:`run_pending_refile_close_sweep` — step 4's deferred close:
    "once the refile merges, close #N as superseded" (#4038)."""

    def test_closes_the_original_once_the_refile_is_observed_closed(self) -> None:
        state.record_board_doctor_decision({
            "queue": "drive-queue",
            "key": "quadraui#2467",
            "cause": CAUSE_BRANCH_MERGED_GUARD,
            "action": ft.ACTION_REFILE_FILED,
            "dry_run": False,
            "plan_leg_assignment_id": "plan-1",
            "follow_ups": [2739],
            "follow_up_keys": {"refile": 2739},
            "deduped": {},
            "queued": {},
            "reasons": [],
            "evidence": [ft.PENDING_REFILE_CLOSE_EVIDENCE_PREFIX + '{"refile_issue": 2739}'],
        })
        writer = _FakeRefileWriter()

        results = run_pending_refile_close_sweep(
            config=Config(repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[]),
            issue_closed=lambda repo, number: number == 2739,
            writer=writer,
        )

        assert len(results) == 1
        assert results[0]["action"] == ft.ACTION_REFILE_SUPERSEDED
        assert writer.closed == [2467]

    def test_leaves_it_alone_while_the_refile_is_still_open(self) -> None:
        state.record_board_doctor_decision({
            "queue": "drive-queue",
            "key": "quadraui#2467",
            "cause": CAUSE_BRANCH_MERGED_GUARD,
            "action": ft.ACTION_REFILE_FILED,
            "dry_run": False,
            "plan_leg_assignment_id": "plan-1",
            "follow_ups": [2739],
            "follow_up_keys": {"refile": 2739},
            "deduped": {},
            "queued": {},
            "reasons": [],
            "evidence": [ft.PENDING_REFILE_CLOSE_EVIDENCE_PREFIX + '{"refile_issue": 2739}'],
        })
        writer = _FakeRefileWriter()

        results = run_pending_refile_close_sweep(
            config=Config(repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[]),
            issue_closed=lambda repo, number: False,
            writer=writer,
        )

        assert results == []
        assert writer.closed == []

    def test_dry_run_writes_nothing(self) -> None:
        state.record_board_doctor_decision({
            "queue": "drive-queue",
            "key": "quadraui#2467",
            "cause": CAUSE_BRANCH_MERGED_GUARD,
            "action": ft.ACTION_REFILE_FILED,
            "dry_run": False,
            "plan_leg_assignment_id": "plan-1",
            "follow_ups": [2739],
            "follow_up_keys": {"refile": 2739},
            "deduped": {},
            "queued": {},
            "reasons": [],
            "evidence": [ft.PENDING_REFILE_CLOSE_EVIDENCE_PREFIX + '{"refile_issue": 2739}'],
        })
        writer = _FakeRefileWriter()

        results = run_pending_refile_close_sweep(
            config=Config(repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[]),
            issue_closed=lambda repo, number: True,
            writer=writer,
            dry_run=True,
        )

        assert len(results) == 1 and results[0]["action"] == "would-close"
        assert writer.closed == []


class TestAutoRefileEnabled:
    """:func:`coord.board_doctor_followthrough.auto_refile_enabled` — the
    #4038 opt-in gate: ``board_doctor.auto_refile: true`` fleet-wide AND
    the per-repo opt-in."""

    def test_enabled_by_default(self) -> None:
        """#4357: both the fleet-wide and per-repo switches default
        `True` — a repo participates without an explicit opt-in."""
        repo = Repo(name="quadraui", github="acme/quadraui")
        config = Config(repos=[repo], machines=[])
        assert ft.auto_refile_enabled("quadraui", config) is True

    def test_disabled_when_repo_opts_out(self) -> None:
        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(auto_refile=False),
        )
        config = Config(repos=[repo], machines=[])
        assert ft.auto_refile_enabled("quadraui", config) is False

    def test_fleet_kill_switch_disarms_a_repo_that_opted_in(self) -> None:
        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(auto_refile=True),
        )
        config = Config(
            repos=[repo], machines=[], board_doctor=BoardDoctorConfig(auto_refile=False),
        )
        assert ft.auto_refile_enabled("quadraui", config) is False


class TestRunRefileDirect:
    """:func:`coord.board_doctor_followthrough.run_refile` exercised
    directly (not through the sweep) — the epic sub-issue swap and the
    depth limit, which :class:`TestRunRefileSweep` does not touch."""

    @staticmethod
    def _candidate(**overrides) -> "ft.RefileCandidate":
        base = dict(
            repo_name="quadraui", issue_number=2467, title="Py-port",
            body="Do A. Do B.", github_repo="acme/quadraui",
        )
        base.update(overrides)
        return ft.RefileCandidate(**base)

    @staticmethod
    def _fake_plan_leg(remainder_on_default_branch: bool):
        import json as _json

        def leg(prompt):
            payload = {"remainder_on_default_branch": remainder_on_default_branch}
            return ft.PlanLegResult(
                assignment_id="plan-1", output="```json\n" + _json.dumps(payload) + "\n```",
            )
        return leg

    def test_refile_swaps_the_old_reference_in_the_epic_body(self) -> None:
        writer = _FakeRefileWriter(new_number=2739)
        writer.epic_bodies[50] = "## Sub-issues\n- [ ] #2467 — app layer\n"
        candidate = self._candidate(epic_number=50)
        recorded: list[dict] = []

        disposition = ft.run_refile(
            candidate,
            plan_leg=self._fake_plan_leg(False),
            writer=writer,
            alert=lambda *a: None,
            record=recorded.append,
            requeue=lambda candidate, new_number: None,
        )

        assert disposition.action == ft.ACTION_REFILE_FILED
        assert writer.linked == [(50, 2739)]
        assert "#2739" in writer.epic_bodies[50]
        assert "#2467" not in writer.epic_bodies[50]
        assert recorded and recorded[0]["action"] == ft.ACTION_REFILE_FILED

    def test_depth_limit_pages_instead_of_recursing(self) -> None:
        candidate = self._candidate(
            body=f"B\n{ft.REFILE_MARKER.format(issue=1)}",
        )
        writer = _FakeRefileWriter()
        paged: list[tuple[str, str]] = []

        def boom_plan_leg(prompt):
            raise AssertionError("must not dispatch a plan leg for a depth-limited row")

        disposition = ft.run_refile(
            candidate, plan_leg=boom_plan_leg, writer=writer,
            alert=lambda subject, body: paged.append((subject, body)),
            record=lambda entry: None,
        )

        assert disposition.action == ft.ACTION_REFILE_DEPTH_PAGED
        assert writer.created == [] and writer.closed == []
        assert len(paged) == 1

    def test_refile_note_is_present_in_the_filed_body(self) -> None:
        writer = _FakeRefileWriter(new_number=2739)
        candidate = self._candidate()

        ft.run_refile(
            candidate, plan_leg=self._fake_plan_leg(False), writer=writer,
            alert=lambda *a: None, record=lambda entry: None,
            requeue=lambda candidate, new_number: None,
        )

        [(title, body)] = writer.created
        assert title == "Py-port (refile of #2467)"
        assert "Refiled from #2467 for execution" in body
        assert "issue-2467-*" in body
        assert "#3376" in body


class TestClassifySplitFindings:
    """:func:`coord.board_doctor_followthrough.classify_split_findings` —
    #4034 point 1's own unit tests."""

    def test_a_missing_scope_only_set_is_eligible(self) -> None:
        verdict = ft.classify_split_findings([
            "nothing in the crate consumes `ItemsWindow` in layout or paint",
            "the new flag is not implemented in the CLI parser",
        ])
        assert verdict.eligible is True
        assert len(verdict.findings) == 2

    def test_an_issue_resolution_partial_naming_the_gap_is_eligible(self) -> None:
        verdict = ft.classify_split_findings([
            "ISSUE_RESOLUTION: partial — the dashboard half never landed",
        ])
        assert verdict.eligible is True

    def test_any_wrong_code_finding_blocks_the_split(self) -> None:
        verdict = ft.classify_split_findings([
            "nothing in the crate consumes `ItemsWindow` in layout or paint",
            "`coord/board_doctor.py:120` reads the wrong field and corrupts "
            "the written row",
        ])
        assert verdict.eligible is False
        assert "delivered code" in verdict.reason

    def test_a_nit_only_set_is_not_eligible(self) -> None:
        """An empty blocking-findings set (nit-only reviews never add to
        this list — #3835's Finisher tier handles them, never this
        disposition) has nothing to classify."""
        verdict = ft.classify_split_findings([])
        assert verdict.eligible is False
        assert verdict.findings == ()

    def test_blank_findings_are_ignored_not_misread_as_missing_scope(self) -> None:
        verdict = ft.classify_split_findings(["   ", ""])
        assert verdict.eligible is False


class TestSplitBlockingFindings:
    """:func:`coord.board_doctor_followthrough.split_blocking_findings`."""

    def test_splits_one_finding_per_top_level_bullet(self) -> None:
        text = (
            "- (from #4033) first finding, with\n"
            "  a continuation line.\n"
            "- (from #4037) second finding."
        )
        findings = ft.split_blocking_findings(text)
        assert len(findings) == 2
        assert findings[0].startswith("- (from #4033) first finding")
        assert "continuation line" in findings[0]
        assert findings[1].startswith("- (from #4037) second finding")

    def test_no_bullets_returns_the_whole_text_as_one_finding(self) -> None:
        assert ft.split_blocking_findings("just prose, no list") == ["just prose, no list"]

    def test_blank_text_returns_nothing(self) -> None:
        assert ft.split_blocking_findings("   ") == []


class TestAutoSplitEnabled:
    """:func:`coord.board_doctor_followthrough.auto_split_enabled` — the
    #4034 opt-in gate: ``board_doctor.auto_split: true`` fleet-wide AND the
    per-repo opt-in."""

    def test_enabled_by_default(self) -> None:
        """#4357: both the fleet-wide and per-repo switches default
        `True` — a repo participates without an explicit opt-in."""
        repo = Repo(name="quadraui", github="acme/quadraui")
        config = Config(repos=[repo], machines=[])
        assert ft.auto_split_enabled("quadraui", config) is True

    def test_disabled_when_repo_opts_out(self) -> None:
        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(auto_split=False),
        )
        config = Config(repos=[repo], machines=[])
        assert ft.auto_split_enabled("quadraui", config) is False

    def test_fleet_kill_switch_disarms_a_repo_that_opted_in(self) -> None:
        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(auto_split=True),
        )
        config = Config(
            repos=[repo], machines=[], board_doctor=BoardDoctorConfig(auto_split=False),
        )
        assert ft.auto_split_enabled("quadraui", config) is False

    def test_env_var_kill_switch(self, monkeypatch) -> None:
        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(auto_split=True),
        )
        config = Config(repos=[repo], machines=[])
        monkeypatch.setenv("COORD_BOARD_DOCTOR_NO_AUTO_SPLIT", "1")
        assert ft.auto_split_enabled("quadraui", config) is False


class TestBuildAutoSplitCandidate:
    """:func:`coord.board_doctor.build_auto_split_candidate` — the real
    :class:`~coord.board_doctor_followthrough.AutoSplitCandidate` builder."""

    def test_pulls_issue_epic_and_queue_snapshot(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        def fake_get_issue(repo, number):
            if number == 2531:
                return {
                    "number": 2531, "title": "ItemsWindow index-space fix",
                    "body": "Do A.", "milestone": {"title": "M1"},
                    "labels": [{"name": "backend:rust"}],
                }
            raise AssertionError(f"unexpected issue number {number}")

        monkeypatch.setattr("coord.github_ops.get_issue", fake_get_issue)
        monkeypatch.setattr(
            "coord.github_ops.get_issue_parent", lambda repo, number: {"number": 50},
        )
        entry = QueueEntry(
            repo="quadraui", issue=2531, position=2, state=STATE_BLOCKED,
            after=("quadraui#2400",), machine="precision",
        )

        candidate = board_doctor_mod.build_auto_split_candidate(
            "quadraui", 2531, config=Config(repos=[], machines=[]), entry=entry,
            findings=("no consumer of ItemsWindow",),
        )

        assert candidate.repo_name == "quadraui" and candidate.issue_number == 2531
        assert candidate.title == "ItemsWindow index-space fix"
        assert candidate.epic_number == 50
        assert candidate.milestone == "M1"
        assert candidate.labels == ("backend:rust",)
        assert candidate.queue_position == 2
        assert candidate.queue_after == ("quadraui#2400",)
        assert candidate.queue_machine == "precision"
        assert candidate.findings == ("no consumer of ItemsWindow",)


class _FakeAutoSplitWriter:
    def __init__(self, *, new_number: int = 2744) -> None:
        self.new_number = new_number
        self.created: list[tuple[str, str]] = []
        self.commented: list[tuple[int, str]] = []
        self.bodies: dict[int, str] = {}
        self.linked: list[tuple[int, int]] = []

    def create_issue(self, repo_name, *, title, body, milestone, labels=()):
        self.created.append((title, body))
        return self.new_number

    def add_child(self, repo_name, *, epic, child, after):
        self.linked.append((epic, child))

    def get_issue_body(self, repo_name, number):
        return self.bodies.get(number, "")

    def set_issue_body(self, repo_name, number, body):
        self.bodies[number] = body

    def close_issue(self, repo_name, number, *, comment):
        raise AssertionError("auto-split must never close the original")

    def comment_issue(self, repo_name, number, *, body):
        self.commented.append((number, body))


class TestRunAutoSplitForRow:
    """:func:`coord.board_doctor.run_auto_split_for_row` — the real wiring
    between a ceiling-blocked drive-queue row and
    :func:`coord.board_doctor_followthrough.run_auto_split` (#4034). This is
    the issue's own end-to-end acceptance: a ceiling row with one
    missing-scope finding produces a follow-up issue, a rescoped body, a
    review reset and a requeued row, with no operator call."""

    REPO = "quadraui"
    ISSUE = 2531

    @staticmethod
    def _config(*, opted_in: bool = True) -> Config:
        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(auto_split=opted_in),
        )
        return Config(repos=[repo], machines=[])

    def _stub_github(self, monkeypatch, *, epic_number: int | None = None) -> None:
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda repo, number: {
                "number": number, "title": "ItemsWindow index-space fix",
                "body": "## What\n\nFix the index math.\n\n## Acceptance\n\n"
                "- `src/items.rs` consumers all use the fixed index\n",
            },
        )
        monkeypatch.setattr(
            "coord.github_ops.get_issue_parent",
            lambda repo, number: {"number": epic_number} if epic_number else None,
        )

    def _stub_review(self, monkeypatch, *, assignment_id: str = "review-1") -> None:
        review = Assignment(
            machine_name="precision", repo_name=self.REPO, issue_number=self.ISSUE,
            issue_title="T", assignment_id=assignment_id, status="done",
            branch=f"issue-{self.ISSUE}-fix", dispatched_at=1.0, finished_at=2.0,
            type="review", review_of_assignment_id="work-1",
        )
        self._board = Board(active=[], completed=[review])
        monkeypatch.setattr(
            "coord.review.fetch_review_findings_from_github",
            lambda repo_github, issue_number, aid: SimpleNamespace(
                verdict="request-changes",
                body=(
                    "## Blocking findings\n\n"
                    "- nothing in the crate consumes `ItemsWindow` in "
                    "layout or paint\n"
                ),
            ),
        )

    def test_files_a_follow_up_rescopes_resets_and_requeues(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        self._stub_github(monkeypatch)
        self._stub_review(monkeypatch)
        state.enqueue_drive_queue(self.REPO, self.ISSUE, after=["quadraui#2400"])
        writer = _FakeAutoSplitWriter(new_number=2744)
        reset_calls: list[tuple[str, int]] = []

        disposition = board_doctor_mod.run_auto_split_for_row(
            self.REPO, self.ISSUE, config=self._config(), board=self._board,
            writer=writer, reset_review=lambda r, n: reset_calls.append((r, n)),
        )

        assert disposition is not None
        assert disposition.action == ft.ACTION_AUTO_SPLIT_FILED
        assert disposition.follow_ups == [2744]

        # A follow-up issue was filed quoting the missing-scope finding.
        [(title, body)] = writer.created
        assert title == "ItemsWindow index-space fix (split from #2531)"
        assert "nothing in the crate consumes" in body
        assert ft.AUTO_SPLIT_MARKER.format(issue=self.ISSUE) in body

        # The original was rescoped with a dated note, never closed.
        rescoped = writer.bodies[self.ISSUE]
        assert "Rescoped" in rescoped
        assert "#2744" in rescoped

        # The review stage was reset — no operator call.
        assert reset_calls == [(self.REPO, self.ISSUE)]

        # A pointer comment landed on the original.
        assert writer.commented and writer.commented[0][0] == self.ISSUE

        # The original row was re-added unchanged, and the follow-up is
        # queued right behind it.
        rows = state.list_drive_queue()
        by_issue = {r["issue_number"]: r for r in rows}
        assert self.ISSUE in by_issue
        assert by_issue[self.ISSUE]["after_json"] == ["quadraui#2400"]
        assert 2744 in by_issue
        assert by_issue[2744]["after_json"] == [f"quadraui#{self.ISSUE}"]

    def test_a_repo_without_opt_in_declines(self, monkeypatch) -> None:
        self._stub_github(monkeypatch)
        self._stub_review(monkeypatch)
        state.enqueue_drive_queue(self.REPO, self.ISSUE)
        import coord.board_doctor as board_doctor_mod

        disposition = board_doctor_mod.run_auto_split_for_row(
            self.REPO, self.ISSUE, config=self._config(opted_in=False), board=self._board,
        )

        assert disposition is None

    def test_a_wrong_code_finding_declines_rather_than_splitting(self, monkeypatch) -> None:
        self._stub_github(monkeypatch)
        self._stub_review(monkeypatch)
        monkeypatch.setattr(
            "coord.review.fetch_review_findings_from_github",
            lambda repo_github, issue_number, aid: SimpleNamespace(
                verdict="request-changes",
                body=(
                    "## Blocking findings\n\n"
                    "- `src/items.rs:40` reads the wrong field and corrupts "
                    "the index\n"
                ),
            ),
        )
        state.enqueue_drive_queue(self.REPO, self.ISSUE)
        import coord.board_doctor as board_doctor_mod

        disposition = board_doctor_mod.run_auto_split_for_row(
            self.REPO, self.ISSUE, config=self._config(), board=self._board,
        )

        assert disposition is None

    def test_no_live_queue_row_declines(self, monkeypatch) -> None:
        self._stub_github(monkeypatch)
        self._stub_review(monkeypatch)
        import coord.board_doctor as board_doctor_mod

        disposition = board_doctor_mod.run_auto_split_for_row(
            self.REPO, self.ISSUE, config=self._config(), board=self._board,
        )

        assert disposition is None

    def test_a_reset_that_cannot_stop_the_live_session_is_a_write_failure(
        self, monkeypatch,
    ) -> None:
        """#4034 review (#2096): `diagnose_stage(reset=True)` has non-raising
        failure paths — it can report `needs_reset=True` without actually
        clearing the review stage (e.g. it could not stop the live
        session). The mere absence of an exception from that call must not
        read as "reset and requeue succeeded"; it has to surface as
        `ACTION_AUTO_SPLIT_WRITE_FAILED`, with the original never requeued
        behind a review stage that is still blocking it."""
        self._stub_github(monkeypatch)
        self._stub_review(monkeypatch)
        state.enqueue_drive_queue(self.REPO, self.ISSUE)
        writer = _FakeAutoSplitWriter(new_number=2744)
        import coord.board_doctor as board_doctor_mod
        from coord.diagnose import DiagnoseResult

        monkeypatch.setattr(
            "coord.diagnose.diagnose_stage",
            lambda board, config, repo, issue, stage, reset, dry_run: DiagnoseResult(
                repo_name=repo, issue_number=issue, stage=stage,
                recovered=False, needs_reset=True,
                findings=["could not stop the live session"],
            ),
        )

        disposition = board_doctor_mod.run_auto_split_for_row(
            self.REPO, self.ISSUE, config=self._config(), board=self._board,
            writer=writer,
        )

        assert disposition.action == ft.ACTION_AUTO_SPLIT_WRITE_FAILED
        # The original was never re-added behind a still-blocked review.
        rows = state.list_drive_queue()
        assert len([r for r in rows if r["issue_number"] == self.ISSUE]) == 1

    def test_adds_to_the_epics_sub_issues_checklist_when_present(self, monkeypatch) -> None:
        self._stub_github(monkeypatch, epic_number=50)
        self._stub_review(monkeypatch)
        state.enqueue_drive_queue(self.REPO, self.ISSUE)
        writer = _FakeAutoSplitWriter(new_number=2744)
        # #4034 review: a hand-written, checkbox-free row carrying its own
        # trailing prose must come back byte-for-byte, not rewritten as a
        # bare `- [ ] #2531` — `_splice_epic_checklists` guards exactly
        # this (unlike a hand-rolled parse/render round trip through
        # `WorkOrderNode`, which has no free-text field to carry it).
        writer.bodies[50] = (
            "Epic body.\n\n## Sub-issues\n- #2531 — tranche 2 of #101\n\n"
            "## Notes\nkeep me\n"
        )
        import coord.board_doctor as board_doctor_mod

        disposition = board_doctor_mod.run_auto_split_for_row(
            self.REPO, self.ISSUE, config=self._config(), board=self._board,
            writer=writer, reset_review=lambda r, n: None,
        )

        assert disposition.action == ft.ACTION_AUTO_SPLIT_FILED
        assert writer.linked == [(50, 2744)]
        epic_body = writer.bodies[50]
        assert "#2744" in epic_body
        # The original's hand-written row survives byte-for-byte, prose and all.
        assert "- #2531 — tranche 2 of #101" in epic_body
        assert "- [ ] #2531" not in epic_body  # not rewritten into the checkbox grammar
        assert "keep me" in epic_body  # #4034: add-child must not strip rows


class TestRunAutoSplitDirect:
    """:func:`coord.board_doctor_followthrough.run_auto_split` exercised
    directly (not through :func:`run_auto_split_for_row`) — the depth limit
    and write-failure paths :class:`TestRunAutoSplitForRow` does not touch."""

    @staticmethod
    def _candidate(**overrides) -> "ft.AutoSplitCandidate":
        base = dict(
            repo_name="quadraui", issue_number=2531, title="Index-space fix",
            body="Do A.", github_repo="acme/quadraui",
            findings=("no consumer of `ItemsWindow` in layout or paint",),
        )
        base.update(overrides)
        return ft.AutoSplitCandidate(**base)

    def test_depth_limit_pages_instead_of_recursing(self) -> None:
        candidate = self._candidate(
            body=f"B\n{ft.AUTO_SPLIT_MARKER.format(issue=1)}",
        )
        writer = _FakeAutoSplitWriter()
        paged: list[tuple[str, str]] = []

        disposition = ft.run_auto_split(
            candidate, writer=writer,
            alert=lambda subject, body: paged.append((subject, body)),
            record=lambda entry: None,
        )

        assert disposition.action == ft.ACTION_AUTO_SPLIT_DEPTH_PAGED
        assert writer.created == []
        assert len(paged) == 1

    def test_write_failure_alerts_with_what_was_filed_so_far(self) -> None:
        candidate = self._candidate()
        writer = _FakeAutoSplitWriter(new_number=2744)

        def boom_set_body(repo_name, number, body):
            raise RuntimeError("gh is down")

        writer.set_issue_body = boom_set_body
        alerted: list[tuple[str, str]] = []
        recorded: list[dict] = []

        disposition = ft.run_auto_split(
            candidate, writer=writer,
            alert=lambda subject, body: alerted.append((subject, body)),
            record=recorded.append,
        )

        assert disposition.action == ft.ACTION_AUTO_SPLIT_WRITE_FAILED
        assert disposition.follow_ups == [2744]
        assert alerted and "#2744" in alerted[0][1]
        assert recorded and recorded[0]["action"] == ft.ACTION_AUTO_SPLIT_WRITE_FAILED

    def test_dry_run_writes_nothing(self) -> None:
        candidate = self._candidate()
        writer = _FakeAutoSplitWriter()

        disposition = ft.run_auto_split(
            candidate, writer=writer, alert=lambda *a: None,
            record=lambda entry: (_ for _ in ()).throw(
                AssertionError("dry_run must not record"),
            ),
            dry_run=True,
        )

        assert disposition.action == ft.ACTION_AUTO_SPLIT_FILED
        assert writer.created == []

    def test_malformed_epic_sub_issues_fails_write_rather_than_wiping_it(self) -> None:
        """#4034 review: a `## Sub-issues` section that merely fails to
        parse (here, the SAME issue number declared twice) must not come
        back as a single bare row replacing every existing one —
        `_splice_epic_checklists` raises, and `run_auto_split` must report
        that as a write failure, with the epic body left untouched."""
        candidate = self._candidate(epic_number=50)
        writer = _FakeAutoSplitWriter(new_number=2744)
        writer.bodies[50] = "Epic body.\n\n## Sub-issues\n- #10\n- #10\n"
        alerted: list[tuple[str, str]] = []
        recorded: list[dict] = []

        disposition = ft.run_auto_split(
            candidate, writer=writer,
            alert=lambda subject, body: alerted.append((subject, body)),
            record=recorded.append,
        )

        assert disposition.action == ft.ACTION_AUTO_SPLIT_WRITE_FAILED
        assert alerted
        # The malformed section was never overwritten with a lossy rewrite.
        assert writer.bodies[50] == "Epic body.\n\n## Sub-issues\n- #10\n- #10\n"

    def test_epic_with_no_checklist_at_all_fails_rather_than_wiping_it(self) -> None:
        """#4034 review: an epic body with neither `## Work order` nor
        `## Sub-issues` has nowhere to splice an `{after: #orig}` edge
        that still parses, since `#orig` itself is never declared in a
        brand-new section — this must surface as a write failure, with
        the epic body never set to the unparseable result, rather than
        landing a checklist `parse_sub_issues` can no longer read."""
        candidate = self._candidate(epic_number=50)
        writer = _FakeAutoSplitWriter(new_number=2744)
        writer.bodies[50] = "Epic body.\n\nNo checklist here.\n"
        alerted: list[tuple[str, str]] = []

        disposition = ft.run_auto_split(
            candidate, writer=writer,
            alert=lambda subject, body: alerted.append((subject, body)),
            record=lambda entry: None,
        )

        assert disposition.action == ft.ACTION_AUTO_SPLIT_WRITE_FAILED
        assert alerted
        assert writer.bodies[50] == "Epic body.\n\nNo checklist here.\n"


class TestTryAutoSplit:
    """:func:`coord.board_doctor_policy._try_auto_split` — the confirmed-
    success wiring :func:`coord.board_doctor_policy._investigate` consults
    before paging a human for a ceiling-blocked row (#4034)."""

    def test_true_only_when_the_disposition_confirms_filed(self, monkeypatch) -> None:
        import coord.board_doctor_policy as board_doctor_policy_mod

        monkeypatch.setattr(
            "coord.commands._common.resolve_and_load_config",
            lambda *a, **k: Config(repos=[], machines=[]),
        )
        monkeypatch.setattr("coord.state.build_board", lambda: Board(active=[], completed=[]))
        monkeypatch.setattr(
            "coord.board_doctor.run_auto_split_for_row",
            lambda *a, **k: ft.Disposition(
                repo_name="quadraui", issue_number=2531,
                action=ft.ACTION_AUTO_SPLIT_FILED, cause=ft.AUTO_SPLIT_CAUSE,
            ),
        )

        assert board_doctor_policy_mod._try_auto_split("quadraui", 2531) is True

    def test_false_when_the_disposition_is_a_write_failure(self, monkeypatch) -> None:
        """A disposition object coming back is not the same as it having
        confirmed success (#2096) — a write-failed split must still fall
        through to the caller's own alert fallback."""
        import coord.board_doctor_policy as board_doctor_policy_mod

        monkeypatch.setattr(
            "coord.commands._common.resolve_and_load_config",
            lambda *a, **k: Config(repos=[], machines=[]),
        )
        monkeypatch.setattr("coord.state.build_board", lambda: Board(active=[], completed=[]))
        monkeypatch.setattr(
            "coord.board_doctor.run_auto_split_for_row",
            lambda *a, **k: ft.Disposition(
                repo_name="quadraui", issue_number=2531,
                action=ft.ACTION_AUTO_SPLIT_WRITE_FAILED, cause=ft.AUTO_SPLIT_CAUSE,
            ),
        )

        assert board_doctor_policy_mod._try_auto_split("quadraui", 2531) is False

    def test_false_when_not_eligible_at_all(self, monkeypatch) -> None:
        import coord.board_doctor_policy as board_doctor_policy_mod

        monkeypatch.setattr(
            "coord.commands._common.resolve_and_load_config",
            lambda *a, **k: Config(repos=[], machines=[]),
        )
        monkeypatch.setattr("coord.state.build_board", lambda: Board(active=[], completed=[]))
        monkeypatch.setattr(
            "coord.board_doctor.run_auto_split_for_row", lambda *a, **k: None,
        )

        assert board_doctor_policy_mod._try_auto_split("quadraui", 2531) is False


class TestTryAutoSplitExceptionShielding:
    """#4034 review: `_try_auto_split` only catches `ConfigError` itself,
    but `_investigate`'s own call site (and `coord.board_doctor.sweep`'s
    bare `performed = dispatcher(row)` beyond it) has no shield of its
    own — an uncaught exception there would abort the WHOLE sweep. A
    GitHub blip out of `build_auto_split_candidate` or the review-stage
    reset must instead read as a declined split and fall through to
    `_alert_fallback`, exactly like any other decline."""

    def test_an_exception_out_of_try_auto_split_does_not_escape_investigate(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor_policy as board_doctor_policy_mod

        monkeypatch.setattr(
            "coord.drive_queue.fix_round_ceiling_blocked_for_issue",
            lambda repo_name, issue_number: True,
        )
        monkeypatch.setattr(
            board_doctor_policy_mod, "_try_auto_split",
            lambda repo_name, issue_number: (_ for _ in ()).throw(
                RuntimeError("GitHub 503"),
            ),
        )
        alerted: list[str] = []
        monkeypatch.setattr(
            board_doctor_policy_mod, "_alert_fallback",
            lambda row: alerted.append(row.key),
        )

        # `gate-blocked` is not one of `_FIXIT_REBUDGET_ENVIRONMENTAL_CAUSES`,
        # so `_fixit_rebudget_eligible` declines and `_investigate` reaches
        # `_try_auto_split` on the ceiling-blocked path.
        row = _row("acme/widgets#2695", queue_diagnose.CAUSE_GATE_BLOCKED, fresh=True)

        dispatched = board_doctor_policy_mod._investigate(row)

        assert dispatched is False
        assert alerted == ["acme/widgets#2695"]


# ── #4035: board doctor config drift ────────────────────────────────────────

import coord.board_doctor_policy as board_doctor_policy_mod  # noqa: E402
import coord.smoke as smoke  # noqa: E402


class TestExtractDanglingCargoTarget:
    """`coord.queue_diagnose.extract_dangling_cargo_target` — the pure
    cargo-error-wording parser both the Detect-step classifier and this
    test suite build on."""

    def test_an_example_target_is_extracted(self) -> None:
        assert queue_diagnose.extract_dangling_cargo_target(
            "error: no example target named `win_panel` in `quadraui` package"
        ) == ("example", "win_panel")

    def test_a_bin_target_is_extracted(self) -> None:
        assert queue_diagnose.extract_dangling_cargo_target(
            "error: no bin target named `old_tool`"
        ) == ("bin", "old_tool")

    def test_an_ordinary_test_failure_extracts_nothing(self) -> None:
        assert queue_diagnose.extract_dangling_cargo_target(
            "FAILED tests/test_panel.py::test_render - AssertionError"
        ) is None

    def test_empty_output_extracts_nothing(self) -> None:
        assert queue_diagnose.extract_dangling_cargo_target("") is None
        assert queue_diagnose.extract_dangling_cargo_target(None) is None


class TestClassifyConfigDrift:
    """`coord.queue_diagnose.classify_config_drift` — acceptance #1: the
    quadraui#2695 shape classifies as config-drift, not a test failure."""

    def test_the_2695_shape_classifies_as_config_drift(self) -> None:
        test_reason = (
            "error: no example target named `win_panel` in `quadraui` package"
        )
        deleted_paths = ["examples/win_panel.rs"]

        assert queue_diagnose.classify_config_drift(test_reason, deleted_paths) == (
            "example", "win_panel",
        )

    def test_a_named_target_the_diff_does_not_delete_is_not_config_drift(self) -> None:
        # The target is dangling for some OTHER reason (a real regression)
        # — this must never guess config drift just because the error text
        # matches the shape.
        test_reason = (
            "error: no example target named `win_panel` in `quadraui` package"
        )
        deleted_paths = ["examples/some_other_example.rs"]

        assert queue_diagnose.classify_config_drift(test_reason, deleted_paths) is None

    def test_an_ordinary_failure_is_not_config_drift(self) -> None:
        assert queue_diagnose.classify_config_drift(
            "FAILED tests/test_panel.py::test_render - AssertionError",
            ["examples/win_panel.rs"],
        ) is None

    def test_no_reason_is_not_config_drift(self) -> None:
        assert queue_diagnose.classify_config_drift(None, ["examples/win_panel.rs"]) is None


class TestCargoTargetCommandParsing:
    """`coord.smoke`'s command-TEXT side of #4035 — the pre-smoke check's
    own building blocks."""

    def test_cargo_target_source_path_maps_kind_to_directory(self) -> None:
        assert smoke.cargo_target_source_path("example", "win_panel") == (
            "examples/win_panel.rs"
        )
        assert smoke.cargo_target_source_path("bin", "old_tool") == "src/bin/old_tool.rs"
        assert smoke.cargo_target_source_path("unknown_kind", "x") is None

    def test_cargo_target_touches_path_matches_exact_and_suffix(self) -> None:
        assert smoke.cargo_target_touches_path(
            "example", "win_panel", ["examples/win_panel.rs"]
        )
        assert smoke.cargo_target_touches_path(
            "example", "win_panel", ["crates/quadraui/examples/win_panel.rs"]
        )
        assert not smoke.cargo_target_touches_path(
            "example", "win_panel", ["examples/other.rs"]
        )

    def test_cargo_target_flags_in_command_finds_every_occurrence(self) -> None:
        command = "cargo clippy --example win_panel -- -D warnings && cargo test --bin old_tool"

        assert smoke.cargo_target_flags_in_command(command) == [
            ("example", "win_panel", "--example win_panel"),
            ("bin", "old_tool", "--bin old_tool"),
        ]

    def test_config_drift_target_in_command_flags_a_deleted_example(self) -> None:
        # Acceptance #2: the pre-smoke check flags a diff that deletes an
        # example named in the smoke command.
        command = "cargo clippy --workspace --example win_panel -- -D warnings"

        assert smoke.config_drift_target_in_command(
            command, ["examples/win_panel.rs"]
        ) == ("example", "win_panel", "--example win_panel")

    def test_config_drift_target_in_command_is_none_when_nothing_deleted(self) -> None:
        command = "cargo clippy --workspace --example win_panel -- -D warnings"

        assert smoke.config_drift_target_in_command(command, ["src/lib.rs"]) is None

    def test_config_drift_target_in_command_is_none_for_a_plain_command(self) -> None:
        assert smoke.config_drift_target_in_command(
            "cargo test --workspace", ["examples/win_panel.rs"],
        ) is None


class TestRemoveDanglingTargetToken:
    """`coord.smoke.remove_dangling_target_token` — acceptance #3: the fix
    path edits only the matched token."""

    def test_a_token_appearing_once_is_removed(self) -> None:
        command = "cargo clippy --workspace --example win_panel -- -D warnings"

        result = smoke.remove_dangling_target_token(command, "--example win_panel")

        assert result == "cargo clippy --workspace -- -D warnings"
        assert "win_panel" not in result

    def test_a_token_absent_from_the_command_is_a_no_op(self) -> None:
        command = "cargo clippy --workspace -- -D warnings"

        assert smoke.remove_dangling_target_token(command, "--example win_panel") is None

    def test_a_token_appearing_more_than_once_is_a_no_op(self) -> None:
        # Ambiguous: which occurrence actually dangles is not knowable from
        # the token text alone, so this refuses rather than guessing.
        command = (
            "cargo clippy --example win_panel && cargo build --example win_panel"
        )

        assert smoke.remove_dangling_target_token(command, "--example win_panel") is None

    def test_whitespace_elsewhere_in_the_command_is_left_untouched(self) -> None:
        # Only the gap the removed token leaves behind may be closed — a
        # pre-existing double space somewhere else in the command is not
        # part of the matched token and must survive unedited.
        command = "cargo clippy  --workspace --example win_panel -- -D warnings"

        result = smoke.remove_dangling_target_token(command, "--example win_panel")

        assert result == "cargo clippy  --workspace -- -D warnings"


class TestGateConfigDriftTargetDeleted:
    """`coord.smoke._gate_config_drift_target_deleted` — the Prevent-step
    gate wired into `_dispatch_smoke_legs` itself."""

    @staticmethod
    def _assignment() -> Assignment:
        return Assignment(
            machine_name="m1",
            repo_name="widgets",
            issue_number=2695,
            issue_title="issue-2695-remove-panel",
            assignment_id="aid-2695",
            status="done",
            branch="issue-2695-remove-panel",
            type="work",
        )

    @staticmethod
    def _config(ci_command: str) -> Config:
        return Config(
            repos=[Repo(name="widgets", github="acme/widgets", ci_command=ci_command)],
            machines=[],
        )

    def test_a_confirmed_deleted_target_blocks_dispatch(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.smoke._fetch_deleted_files",
            lambda repo_github, branch: ["examples/win_panel.rs"],
        )
        recorded: dict[str, object] = {}
        monkeypatch.setattr(
            "coord.state.record_test_verdict",
            lambda **kwargs: recorded.update(kwargs),
        )

        completed = self._assignment()
        config = self._config("cargo clippy --workspace --example win_panel")
        repo = config.repo("widgets")

        blocked = smoke._gate_config_drift_target_deleted(
            completed, config, repo=repo, touched=["examples/win_panel.rs"],
        )

        assert blocked is True
        assert completed.test_state == TEST_STATE_BLOCKED
        assert "win_panel" in (completed.test_reason or "")
        assert recorded["test_state"] == TEST_STATE_BLOCKED

    def test_no_deleted_files_never_blocks(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.smoke._fetch_deleted_files", lambda repo_github, branch: [],
        )
        completed = self._assignment()
        config = self._config("cargo clippy --workspace --example win_panel")
        repo = config.repo("widgets")

        blocked = smoke._gate_config_drift_target_deleted(
            completed, config, repo=repo, touched=[],
        )

        assert blocked is False
        assert completed.test_state is None

    def test_a_command_naming_no_cargo_target_never_blocks(self, monkeypatch) -> None:
        # Also the #4035 review's cost fix: a command naming no cargo
        # target at all must rule itself out WITHOUT ever calling the
        # `gh`-backed `_fetch_deleted_files`.
        def _unexpected(repo_github: str, branch: str) -> list[str]:
            raise AssertionError("_fetch_deleted_files must not be called")

        monkeypatch.setattr("coord.smoke._fetch_deleted_files", _unexpected)
        completed = self._assignment()
        config = self._config("npm test")
        repo = config.repo("widgets")

        blocked = smoke._gate_config_drift_target_deleted(
            completed, config, repo=repo, touched=[],
        )

        assert blocked is False
        assert completed.test_state is None


class TestConfigDriftRows:
    """`coord.board_doctor.config_drift_rows` — the Detect-step sweep
    source feeding this cause into the board doctor."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="widgets", github="acme/widgets")], machines=[])

    @staticmethod
    def _config_with_ci_command(ci_command: str) -> Config:
        return Config(
            repos=[Repo(name="widgets", github="acme/widgets", ci_command=ci_command)],
            machines=[],
        )

    def test_a_confirmed_dangling_target_produces_a_config_drift_row(self) -> None:
        assignment = Assignment(
            machine_name="m1",
            repo_name="widgets",
            issue_number=2695,
            issue_title="issue-2695-remove-panel",
            assignment_id="aid-2695",
            status="done",
            branch="issue-2695-remove-panel",
            type="work",
            test_state="failed",
            test_reason=(
                "error: no example target named `win_panel` in `quadraui` package"
            ),
        )
        board = Board(completed=[assignment])

        rows = config_drift_rows(
            board,
            self._config_with_ci_command(
                "cargo clippy --workspace --example win_panel"
            ),
            diff_lookup=lambda repo_github, branch: ["examples/win_panel.rs"],
        )

        [row] = rows
        assert row.queue == "config-drift"
        assert row.key == "widgets#2695"
        assert row.cause == queue_diagnose.CAUSE_CONFIG_DRIFT
        assert "win_panel" in row.evidence[0]

    def test_no_resolvable_command_produces_no_row(self) -> None:
        # The repo has no ci_command/default_command/test_command at all —
        # the cause can't be confirmed against anything TODAY, so this
        # must not mint a row off the stored `test_reason` snapshot alone.
        assignment = Assignment(
            machine_name="m1",
            repo_name="widgets",
            issue_number=2695,
            issue_title="issue-2695-remove-panel",
            assignment_id="aid-2695",
            status="done",
            branch="issue-2695-remove-panel",
            type="work",
            test_state="failed",
            test_reason=(
                "error: no example target named `win_panel` in `quadraui` package"
            ),
        )
        board = Board(completed=[assignment])

        rows = config_drift_rows(
            board, self._config(),
            diff_lookup=lambda repo_github, branch: ["examples/win_panel.rs"],
        )

        assert rows == []

    def test_a_command_that_no_longer_names_the_token_produces_no_row(self) -> None:
        # The stored `test_reason` is a stale snapshot: coordinator.yml has
        # already moved past `--example win_panel` since that round. The
        # cause must be disconfirmed by TODAY's resolved command, not kept
        # alive by the stale text (#4035 review — "a snapshot too stale to
        # contradict anything").
        assignment = Assignment(
            machine_name="m1",
            repo_name="widgets",
            issue_number=2695,
            issue_title="issue-2695-remove-panel",
            assignment_id="aid-2695",
            status="done",
            branch="issue-2695-remove-panel",
            type="work",
            test_state="failed",
            test_reason=(
                "error: no example target named `win_panel` in `quadraui` package"
            ),
        )
        board = Board(completed=[assignment])

        rows = config_drift_rows(
            board,
            self._config_with_ci_command("cargo clippy --workspace"),
            diff_lookup=lambda repo_github, branch: ["examples/win_panel.rs"],
        )

        assert rows == []

    def test_a_configured_command_surfaces_the_exact_one_line_patch(self) -> None:
        # When the repo's TODAY-configured command still names the same
        # target, the evidence is `plan_config_drift_fix`'s own alert
        # message — the exact one-line coordinator.yml patch — not just a
        # generic "confirmed deleted" note.
        config = Config(
            repos=[
                Repo(
                    name="widgets", github="acme/widgets",
                    ci_command="cargo clippy --workspace --example win_panel",
                ),
            ],
            machines=[],
        )
        assignment = Assignment(
            machine_name="m1",
            repo_name="widgets",
            issue_number=2695,
            issue_title="issue-2695-remove-panel",
            assignment_id="aid-2695",
            status="done",
            branch="issue-2695-remove-panel",
            type="work",
            test_state="failed",
            test_reason=(
                "error: no example target named `win_panel` in `quadraui` package"
            ),
        )
        board = Board(completed=[assignment])

        [row] = config_drift_rows(
            board, config,
            diff_lookup=lambda repo_github, branch: ["examples/win_panel.rs"],
        )

        assert "--example win_panel" in row.evidence[0]
        assert "repos[widgets].ci_command" in row.evidence[0]

    def test_an_ordinary_failure_produces_no_row(self) -> None:
        assignment = Assignment(
            machine_name="m1",
            repo_name="widgets",
            issue_number=2696,
            issue_title="issue-2696-x",
            assignment_id="aid-2696",
            status="done",
            branch="issue-2696-x",
            type="work",
            test_state="failed",
            test_reason="FAILED tests/test_panel.py::test_render - AssertionError",
        )
        board = Board(completed=[assignment])

        rows = config_drift_rows(
            board, self._config(),
            diff_lookup=lambda repo_github, branch: ["examples/win_panel.rs"],
        )

        assert rows == []

    def test_an_ordinary_failure_never_calls_the_diff_lookup(self) -> None:
        # The cheap local parse of `test_reason` must rule this out BEFORE
        # a `gh`-backed `diff_lookup` is ever called (#4035 review: don't
        # spend fleet-wide `gh` traffic before the cheap filter).
        assignment = Assignment(
            machine_name="m1",
            repo_name="widgets",
            issue_number=2696,
            issue_title="issue-2696-x",
            assignment_id="aid-2696",
            status="done",
            branch="issue-2696-x",
            type="work",
            test_state="failed",
            test_reason="FAILED tests/test_panel.py::test_render - AssertionError",
        )
        board = Board(completed=[assignment])

        def _lookup(repo_github: str, branch: str) -> list[str]:
            raise AssertionError("diff_lookup must not be called")

        rows = config_drift_rows(board, self._config(), diff_lookup=_lookup)

        assert rows == []

    def test_a_dangling_target_the_diff_does_not_delete_produces_no_row(self) -> None:
        # The deleted-files lookup confirms SOMETHING was deleted, but not
        # the target the error names — a real regression, not drift.
        assignment = Assignment(
            machine_name="m1",
            repo_name="widgets",
            issue_number=2697,
            issue_title="issue-2697-x",
            assignment_id="aid-2697",
            status="done",
            branch="issue-2697-x",
            type="work",
            test_state="failed",
            test_reason=(
                "error: no example target named `win_panel` in `quadraui` package"
            ),
        )
        board = Board(completed=[assignment])

        rows = config_drift_rows(
            board, self._config(),
            diff_lookup=lambda repo_github, branch: ["examples/unrelated.rs"],
        )

        assert rows == []

    def test_a_passing_row_produces_no_row(self) -> None:
        assignment = Assignment(
            machine_name="m1",
            repo_name="widgets",
            issue_number=2698,
            issue_title="issue-2698-x",
            assignment_id="aid-2698",
            status="done",
            branch="issue-2698-x",
            type="work",
            test_state="passed",
        )
        board = Board(completed=[assignment])

        rows = config_drift_rows(
            board, self._config(),
            diff_lookup=lambda repo_github, branch: ["examples/win_panel.rs"],
        )

        assert rows == []

    def test_rounds_consumed_counts_only_the_matching_drift_signature(
        self,
    ) -> None:
        # quadraui#2695's own board shape: every failing round names the
        # SAME dangling target. `rounds_consumed` must come out of
        # `config_drift_candidates` itself — never a value a caller
        # supplies — and must NOT fold in a leg that failed on some
        # OTHER target for the same issue.
        config = self._config_with_ci_command(
            "cargo clippy --workspace --example win_panel"
        )
        matching = [
            Assignment(
                machine_name="m1",
                repo_name="widgets",
                issue_number=2695,
                issue_title="issue-2695-remove-panel",
                assignment_id=f"aid-2695-{i}",
                status="done",
                branch="issue-2695-remove-panel",
                type="work",
                test_state="failed",
                test_reason=(
                    "error: no example target named `win_panel` in "
                    "`quadraui` package"
                ),
            )
            for i in range(3)
        ]
        other_signature = Assignment(
            machine_name="m1",
            repo_name="widgets",
            issue_number=2695,
            issue_title="issue-2695-remove-panel",
            assignment_id="aid-2695-other",
            status="done",
            branch="issue-2695-remove-panel",
            type="work",
            test_state="failed",
            test_reason=(
                "error: no example target named `other_panel` in "
                "`quadraui` package"
            ),
        )
        board = Board(completed=[*matching, other_signature])

        [candidate] = config_drift_candidates(
            board, config,
            diff_lookup=lambda repo_github, branch: ["examples/win_panel.rs"],
        )

        assert candidate.kind == "example"
        assert candidate.name == "win_panel"
        assert candidate.rounds_consumed == 3


class TestPlanConfigDriftFix:
    """`coord.board_doctor_policy.plan_config_drift_fix` — acceptance #3:
    the fix path edits only the matched token, and the opt-in gate decides
    whether it is actually applied or only alerted."""

    @staticmethod
    def _config(*, autofix: bool) -> Config:
        return Config(
            repos=[
                Repo(
                    name="widgets", github="acme/widgets",
                    board_doctor=BoardDoctorRepoConfig(config_drift_autofix=autofix),
                ),
            ],
            machines=[],
        )

    def test_opted_in_with_a_single_match_computes_the_patch(self) -> None:
        plan = board_doctor_policy_mod.plan_config_drift_fix(
            "widgets",
            command="cargo clippy --workspace --example win_panel -- -D warnings",
            source="repos[widgets].ci_command",
            token="--example win_panel",
            config=self._config(autofix=True),
        )

        assert plan.enabled is True
        assert plan.patched_command == "cargo clippy --workspace -- -D warnings"
        # Nothing applies this patch today — the wording must stay
        # prospective ("apply this patch"), never claim the edit already
        # happened (#4035 review).
        assert "removed" not in plan.alert_message
        assert "apply" in plan.alert_message
        assert "cargo clippy --workspace -- -D warnings" in plan.alert_message

    def test_opted_out_never_applies_but_still_alerts_with_the_one_line_patch(
        self,
    ) -> None:
        plan = board_doctor_policy_mod.plan_config_drift_fix(
            "widgets",
            command="cargo clippy --workspace --example win_panel -- -D warnings",
            source="repos[widgets].ci_command",
            token="--example win_panel",
            config=self._config(autofix=False),
        )

        assert plan.enabled is False
        assert plan.patched_command is None
        assert "--example win_panel" in plan.alert_message
        assert "repos[widgets].ci_command" in plan.alert_message

    def test_opted_in_but_the_token_is_absent_is_a_no_op_plus_alert(self) -> None:
        plan = board_doctor_policy_mod.plan_config_drift_fix(
            "widgets",
            command="cargo clippy --workspace -- -D warnings",
            source="repos[widgets].ci_command",
            token="--example win_panel",
            config=self._config(autofix=True),
        )

        assert plan.enabled is True
        assert plan.patched_command is None
        assert "--example win_panel" in plan.alert_message

    def test_opted_in_but_the_token_is_ambiguous_is_a_no_op_plus_alert(self) -> None:
        command = (
            "cargo clippy --example win_panel && cargo build --example win_panel"
        )
        plan = board_doctor_policy_mod.plan_config_drift_fix(
            "widgets",
            command=command,
            source="repos[widgets].ci_command",
            token="--example win_panel",
            config=self._config(autofix=True),
        )

        assert plan.enabled is True
        assert plan.patched_command is None


# -- #4048: config-drift Apply step — commit the one-token removal in the
# coord-settings checkout, then Refund + requeue -------------------------


class TestApplyConfigDriftFixToCoordSettings:
    """`coord.board_doctor.apply_config_drift_fix_to_coord_settings` —
    acceptance #1: a temporary ``coord-settings`` git repo with a
    symlinked config. Commits a one-token removal and nothing else, and
    refuses when the token isn't present or matches more than once."""

    _COMMAND = "cargo clippy --workspace --example win_panel -- -D warnings"
    _TOKEN = "--example win_panel"
    _PATCHED = "cargo clippy --workspace -- -D warnings"

    @staticmethod
    def _git(repo_dir, *args: str) -> str:
        import subprocess

        result = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True, text=True, check=True,
        )
        return result.stdout

    def _make_coord_settings_repo(self, tmp_path, *, body: str):
        settings_dir = tmp_path / "coord-settings"
        settings_dir.mkdir()
        self._git(settings_dir, "init", "-q")
        self._git(settings_dir, "config", "user.email", "doctor@example.com")
        self._git(settings_dir, "config", "user.name", "Board Doctor")
        real_config = settings_dir / "coordinator.yml"
        real_config.write_text(body)
        self._git(settings_dir, "add", "coordinator.yml")
        self._git(settings_dir, "commit", "-q", "-m", "initial")

        symlink_path = tmp_path / "coordinator.yml"
        symlink_path.symlink_to(real_config)
        return settings_dir, real_config, symlink_path

    def test_commits_a_one_token_removal_and_nothing_else(self, tmp_path) -> None:
        from coord.board_doctor import apply_config_drift_fix_to_coord_settings

        settings_dir, real_config, symlink_path = self._make_coord_settings_repo(
            tmp_path,
            body=(
                "repos:\n"
                "  - name: widgets\n"
                f"    ci_command: {self._COMMAND}\n"
            ),
        )
        before_log = self._git(settings_dir, "log", "--oneline")

        result = apply_config_drift_fix_to_coord_settings(
            config_path=symlink_path,
            command=self._COMMAND,
            token=self._TOKEN,
            patched_command=self._PATCHED,
            repo_name="widgets",
            issue_number=2695,
        )

        assert result.applied is True
        new_text = real_config.read_text()
        assert self._TOKEN not in new_text
        assert self._PATCHED in new_text
        # Nothing but the command line changed.
        assert new_text == (
            "repos:\n  - name: widgets\n    ci_command: " + self._PATCHED + "\n"
        )
        # Exactly one new commit, touching exactly one file.
        after_log = self._git(settings_dir, "log", "--oneline")
        assert after_log.count("\n") == before_log.count("\n") + 1
        changed = self._git(
            settings_dir, "show", "--name-only", "--format=", "HEAD",
        )
        assert changed.strip() == "coordinator.yml"
        # The working tree is clean — the removal was committed, nothing
        # left dangling.
        status = self._git(settings_dir, "status", "--porcelain")
        assert status == ""

    def test_refuses_when_the_token_is_absent(self, tmp_path) -> None:
        from coord.board_doctor import apply_config_drift_fix_to_coord_settings

        settings_dir, real_config, symlink_path = self._make_coord_settings_repo(
            tmp_path,
            body="repos:\n  - name: widgets\n    ci_command: cargo clippy --workspace -- -D warnings\n",
        )
        before_log = self._git(settings_dir, "log", "--oneline")
        before_text = real_config.read_text()

        result = apply_config_drift_fix_to_coord_settings(
            config_path=symlink_path,
            command=self._COMMAND,
            token=self._TOKEN,
            patched_command=self._PATCHED,
            repo_name="widgets",
            issue_number=2695,
        )

        assert result.applied is False
        assert "0 time(s)" in result.detail
        assert real_config.read_text() == before_text
        after_log = self._git(settings_dir, "log", "--oneline")
        assert after_log == before_log

    def test_refuses_when_the_token_matches_more_than_once(self, tmp_path) -> None:
        from coord.board_doctor import apply_config_drift_fix_to_coord_settings

        body = (
            "repos:\n"
            "  - name: widgets\n"
            f"    ci_command: {self._COMMAND}\n"
            "  - name: other\n"
            f"    ci_command: {self._COMMAND}\n"
        )
        settings_dir, real_config, symlink_path = self._make_coord_settings_repo(
            tmp_path, body=body,
        )
        before_log = self._git(settings_dir, "log", "--oneline")

        result = apply_config_drift_fix_to_coord_settings(
            config_path=symlink_path,
            command=self._COMMAND,
            token=self._TOKEN,
            patched_command=self._PATCHED,
            repo_name="widgets",
            issue_number=2695,
        )

        assert result.applied is False
        assert "2 time(s)" in result.detail
        assert real_config.read_text() == body
        after_log = self._git(settings_dir, "log", "--oneline")
        assert after_log == before_log

    def test_refuses_onto_an_already_dirty_checkout(self, tmp_path) -> None:
        # An operator mid-edit of the live symlink already has an
        # uncommitted change sitting in exactly this file (#4048 review).
        # The doctor must refuse rather than overwrite it.
        from coord.board_doctor import apply_config_drift_fix_to_coord_settings

        settings_dir, real_config, symlink_path = self._make_coord_settings_repo(
            tmp_path,
            body=(
                "repos:\n"
                "  - name: widgets\n"
                f"    ci_command: {self._COMMAND}\n"
            ),
        )
        in_progress_edit = (
            "repos:\n"
            "  - name: widgets\n"
            f"    ci_command: {self._COMMAND}\n"
            "  - name: new-repo-a-human-is-adding\n"
        )
        real_config.write_text(in_progress_edit)
        before_log = self._git(settings_dir, "log", "--oneline")

        result = apply_config_drift_fix_to_coord_settings(
            config_path=symlink_path,
            command=self._COMMAND,
            token=self._TOKEN,
            patched_command=self._PATCHED,
            repo_name="widgets",
            issue_number=2695,
        )

        assert result.applied is False
        assert "dirty" in result.detail or "uncommitted" in result.detail
        # The human's in-progress edit is untouched, not clobbered or
        # committed.
        assert real_config.read_text() == in_progress_edit
        after_log = self._git(settings_dir, "log", "--oneline")
        assert after_log == before_log
        status = self._git(settings_dir, "status", "--porcelain")
        assert status.strip() != ""

    def test_refuses_onto_a_checkout_behind_its_upstream(self, tmp_path) -> None:
        # Nothing may commit onto a stale base: the later `git push`
        # would fail non-fast-forward while this function still reported
        # `applied=True`, refunding a fix round while the fleet's
        # canonical config has already diverged (#4048 review).
        from coord.board_doctor import apply_config_drift_fix_to_coord_settings

        origin_dir = tmp_path / "origin.git"
        self._git(tmp_path, "init", "-q", "--bare", str(origin_dir))

        settings_dir = tmp_path / "coord-settings"
        self._git(tmp_path, "clone", "-q", str(origin_dir), str(settings_dir))
        self._git(settings_dir, "config", "user.email", "doctor@example.com")
        self._git(settings_dir, "config", "user.name", "Board Doctor")
        real_config = settings_dir / "coordinator.yml"
        real_config.write_text(
            "repos:\n  - name: widgets\n    ci_command: " + self._COMMAND + "\n"
        )
        self._git(settings_dir, "add", "coordinator.yml")
        self._git(settings_dir, "commit", "-q", "-m", "initial")
        self._git(settings_dir, "push", "-q", "-u", "origin", "HEAD")

        # Someone else pushes a config change this checkout never pulled.
        other_clone = tmp_path / "other-clone"
        self._git(tmp_path, "clone", "-q", str(origin_dir), str(other_clone))
        self._git(other_clone, "config", "user.email", "other@example.com")
        self._git(other_clone, "config", "user.name", "Other")
        (other_clone / "unrelated.txt").write_text("x\n")
        self._git(other_clone, "add", "unrelated.txt")
        self._git(other_clone, "commit", "-q", "-m", "unrelated upstream change")
        self._git(other_clone, "push", "-q")

        symlink_path = tmp_path / "coordinator.yml"
        symlink_path.symlink_to(real_config)
        before_log = self._git(settings_dir, "log", "--oneline")

        result = apply_config_drift_fix_to_coord_settings(
            config_path=symlink_path,
            command=self._COMMAND,
            token=self._TOKEN,
            patched_command=self._PATCHED,
            repo_name="widgets",
            issue_number=2695,
        )

        assert result.applied is False
        assert "behind" in result.detail
        assert real_config.read_text() == (
            "repos:\n  - name: widgets\n    ci_command: " + self._COMMAND + "\n"
        )
        after_log = self._git(settings_dir, "log", "--oneline")
        assert after_log == before_log


class TestRunConfigDriftFixSweep:
    """`coord.board_doctor.run_config_drift_fix_sweep` — the Apply then
    Refund+requeue orchestration, with the Apply step injected so this
    never touches a real git checkout."""

    @staticmethod
    def _candidate(*, enabled: bool, patched_command: str | None):
        import coord.board_doctor as board_doctor_mod

        plan = board_doctor_policy_mod.ConfigDriftFix(
            enabled=enabled, patched_command=patched_command,
            alert_message="apply this patch",
        )
        return board_doctor_mod.ConfigDriftCandidate(
            repo_name="widgets", issue_number=2695, kind="example", name="win_panel",
            token="--example win_panel",
            command="cargo clippy --workspace --example win_panel -- -D warnings",
            source="repos[widgets].ci_command",
            plan=plan,
            rounds_consumed=2,
        )

    def test_opted_out_candidate_is_skipped_entirely(self) -> None:
        import coord.board_doctor as board_doctor_mod

        candidate = self._candidate(enabled=False, patched_command=None)
        apply_calls = []

        results = board_doctor_mod.run_config_drift_fix_sweep(
            [candidate], config=Config(repos=[], machines=[]),
            apply_fn=lambda **kw: apply_calls.append(kw),
        )

        assert results == []
        assert apply_calls == []

    def test_applied_and_confirmed_refunds_and_requeues(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod
        import coord.board_doctor_permissions as permissions_mod
        import coord.state as state_mod

        candidate = self._candidate(enabled=True, patched_command="cargo clippy --workspace -- -D warnings")

        reset_calls = []
        monkeypatch.setattr(
            state_mod, "reset_work_test_state",
            lambda *a, **k: reset_calls.append((a, k)) or 1,
        )
        monkeypatch.setattr(
            state_mod, "test_reset_candidates",
            lambda *a, **k: [("aid-1", "work", None)],
        )
        budget_calls = []

        def _fake_raise(repo_name, issue_number, config, *, increment):
            budget_calls.append((repo_name, issue_number, increment))
            return {"raised": True, "entry_id": 1, "new_max_fix_rounds": 4, "detail": "raised"}

        monkeypatch.setattr(permissions_mod, "sweep_raise_fixit_budget", _fake_raise)

        def fake_apply(**kwargs):
            return board_doctor_mod.ConfigDriftApplyResult(applied=True, detail="committed")

        results = board_doctor_mod.run_config_drift_fix_sweep(
            [candidate], config=Config(repos=[], machines=[]), apply_fn=fake_apply,
        )

        [outcome] = results
        assert outcome["applied"] is True
        assert outcome["requeued"] is True
        assert outcome["refunded"] is True
        assert len(reset_calls) == 1
        assert budget_calls == [("widgets", 2695, candidate.rounds_consumed)]

    def test_unconfirmed_reset_blocks_the_refund(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod
        import coord.board_doctor_permissions as permissions_mod
        import coord.state as state_mod

        candidate = self._candidate(enabled=True, patched_command="cargo clippy --workspace -- -D warnings")

        monkeypatch.setattr(state_mod, "reset_work_test_state", lambda *a, **k: 1)
        monkeypatch.setattr(
            state_mod, "test_reset_candidates",
            lambda *a, **k: [("aid-1", "work", "failed")],
        )
        budget_calls = []
        monkeypatch.setattr(
            permissions_mod, "sweep_raise_fixit_budget",
            lambda *a, **k: budget_calls.append((a, k)) or {"raised": True},
        )

        def fake_apply(**kwargs):
            return board_doctor_mod.ConfigDriftApplyResult(applied=True, detail="committed")

        results = board_doctor_mod.run_config_drift_fix_sweep(
            [candidate], config=Config(repos=[], machines=[]), apply_fn=fake_apply,
        )

        [outcome] = results
        assert outcome["applied"] is True
        assert outcome["requeued"] is False
        assert outcome["refunded"] is False
        assert budget_calls == []

    def test_apply_failure_never_touches_the_test_stage_or_budget(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod
        import coord.board_doctor_permissions as permissions_mod
        import coord.state as state_mod

        candidate = self._candidate(enabled=True, patched_command="cargo clippy --workspace -- -D warnings")

        reset_calls = []
        monkeypatch.setattr(
            state_mod, "reset_work_test_state",
            lambda *a, **k: reset_calls.append(1) or 1,
        )
        budget_calls = []
        monkeypatch.setattr(
            permissions_mod, "sweep_raise_fixit_budget",
            lambda *a, **k: budget_calls.append(1) or {"raised": True},
        )

        def fake_apply(**kwargs):
            return board_doctor_mod.ConfigDriftApplyResult(
                applied=False, detail="ambiguous token",
            )

        results = board_doctor_mod.run_config_drift_fix_sweep(
            [candidate], config=Config(repos=[], machines=[]), apply_fn=fake_apply,
        )

        [outcome] = results
        assert outcome["applied"] is False
        assert outcome["requeued"] is False
        assert outcome["refunded"] is False
        assert reset_calls == []
        assert budget_calls == []


class TestRunSweepConfigDriftFix:
    """`coord.board_doctor.run_sweep`'s own #4048 wiring: quadraui#2695's
    board shape (every failing round the same drift signature) is
    refunded, its Test-stage verdict reset, and the row put back to
    ``waiting`` — ONLY once the Apply step actually commits; opted out,
    nothing is written and the alert carries the exact one-line patch."""

    @staticmethod
    def _config(*, autofix: bool) -> Config:
        return Config(
            repos=[
                Repo(
                    name="widgets", github="acme/widgets",
                    board_doctor=BoardDoctorRepoConfig(config_drift_autofix=autofix),
                ),
            ],
            machines=[],
        )

    @staticmethod
    def _candidate(config: Config):
        import coord.board_doctor as board_doctor_mod

        plan = board_doctor_policy_mod.plan_config_drift_fix(
            "widgets",
            command="cargo clippy --workspace --example win_panel -- -D warnings",
            source="repos[widgets].ci_command",
            token="--example win_panel",
            config=config,
        )
        return board_doctor_mod.ConfigDriftCandidate(
            repo_name="widgets", issue_number=2695, kind="example", name="win_panel",
            token="--example win_panel",
            command="cargo clippy --workspace --example win_panel -- -D warnings",
            source="repos[widgets].ci_command",
            plan=plan,
            rounds_consumed=2,
        )

    @staticmethod
    def _row(candidate) -> StuckRow:
        return StuckRow(
            queue="config-drift", key="widgets#2695", state="blocked",
            cause=queue_diagnose.CAUSE_CONFIG_DRIFT, confidence="high",
            evidence=(candidate.plan.alert_message,), fresh=True,
        )

    def test_opted_in_and_confirmed_refunds_resets_and_requeues(
        self, monkeypatch, coord_db,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        config = self._config(autofix=True)
        candidate = self._candidate(config)
        row = self._row(candidate)

        # quadraui#2695's shape: a ceiling-blocked drive-queue row whose
        # every observed round failed on the SAME drift signature.
        state.enqueue_drive_queue("widgets", 2695, max_fix_rounds=2)
        state.update_drive_queue_entry(
            "widgets", 2695, state=STATE_BLOCKED, last_reason="(#2972) ceiling",
        )
        for i in range(3):
            aid = f"aid-2695-{i}"
            coord_db.execute(
                "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
                "issue_number, issue_title, branch, type, status) "
                "VALUES (?, 'm1', 'widgets', 2695, 't', 'issue-2695-remove-panel', "
                "'work', 'done')",
                (aid,),
            )
            coord_db.commit()
            state.record_test_verdict(
                assignment_id=aid, test_state="failed",
                test_reason=(
                    "error: no example target named `win_panel` in `quadraui` "
                    "package"
                ),
            )

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([row], Board()),
        )
        monkeypatch.setattr(
            board_doctor_mod, "config_drift_candidates", lambda *a, **k: [candidate],
        )
        applied_calls = []

        def fake_apply(**kwargs):
            applied_calls.append(kwargs)
            return board_doctor_mod.ConfigDriftApplyResult(applied=True, detail="committed")

        def _fix_sweep(candidates, *, config):
            return board_doctor_mod.run_config_drift_fix_sweep(
                candidates, config=config, apply_fn=fake_apply,
            )

        alerted = []
        report = board_doctor_mod.run_sweep(
            config=config,
            tier_of=lambda cause: TIER_ALERT,
            alert_dispatcher=lambda r: alerted.append(r) or True,
            config_drift_fix_sweep=_fix_sweep,
        )

        assert len(applied_calls) == 1
        [outcome] = report.config_drift_fix
        assert outcome["applied"] is True
        assert outcome["requeued"] is True
        assert outcome["refunded"] is True
        # The row never reached the ordinary alert path — resolved, not
        # merely attempted.
        assert alerted == []
        assert report.decisions == []
        # Every leg's Test-stage verdict actually cleared.
        for i in range(3):
            assert state.load_assignment_test_state(f"aid-2695-{i}") is None
        # The fix-round ceiling is refunded and the row is back to
        # `waiting`, at its position with its declaration intact.
        entry = state.get_drive_queue_entry("widgets", 2695)
        assert entry is not None
        assert entry["state"] == STATE_WAITING
        assert entry["max_fix_rounds"] == 2 + candidate.rounds_consumed

    def test_opted_out_writes_nothing_and_alerts_with_the_patch(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        config = self._config(autofix=False)
        candidate = self._candidate(config)
        row = self._row(candidate)

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([row], Board()),
        )
        monkeypatch.setattr(
            board_doctor_mod, "config_drift_candidates", lambda *a, **k: [candidate],
        )
        apply_calls = []

        def must_not_apply(**kwargs):
            apply_calls.append(kwargs)
            return board_doctor_mod.ConfigDriftApplyResult(applied=True, detail="committed")

        def _fix_sweep(candidates, *, config):
            return board_doctor_mod.run_config_drift_fix_sweep(
                candidates, config=config, apply_fn=must_not_apply,
            )

        alerted = []
        report = board_doctor_mod.run_sweep(
            config=config,
            tier_of=lambda cause: TIER_ALERT,
            alert_dispatcher=lambda r: alerted.append(r) or True,
            config_drift_fix_sweep=_fix_sweep,
        )

        # Not opted in, so the Apply step is never even attempted.
        assert apply_calls == []
        assert report.config_drift_fix == []
        # The row stayed on the ordinary alert path and alerted with the
        # exact one-line patch.
        assert [r.key for r in alerted] == ["widgets#2695"]
        assert alerted[0].evidence == (candidate.plan.alert_message,)
        assert "--example win_panel" in candidate.plan.alert_message


# -- #4036: conflict-fix on a ceiling-blocked row, verified, finished to a
# requeue ----------------------------------------------------------------


class TestConflictFixDoesNotSpendTheFixRoundBudget:
    """#4036 Budget: a type="conflict-fix" leg is not WORK_LIKE --
    dispatching one for a ceiling-blocked row must neither consume nor be
    refused by the #2972 fix-round ceiling, because a conflict is caused
    by the base branch moving, not by the worker."""

    @staticmethod
    def _entry(**overrides):
        from coord import merge_queue as mq

        base = dict(
            assignment_id="abc123", repo_name="acme/widgets", repo_github="acme/widgets",
            branch="issue-301-fix", target_branch="main", issue_number=301,
            issue_title="Fix the thing", state=mq.CONFLICT, pr_number=42,
            pr_url="https://github.com/acme/widgets/pull/42",
            error="Merge conflict in foo.py",
        )
        base.update(overrides)
        return mq.QueuedMerge(**base)

    @staticmethod
    def _config() -> Config:
        return Config(
            repos=[Repo(
                name="acme/widgets", github="acme/widgets",
                default_branch="main", test_command="pytest",
            )],
            machines=[Machine(
                name="laptop", host="laptop.tail", repos=["acme/widgets"],
                repo_paths={"acme/widgets": "/work/widgets"},
            )],
        )

    def test_dispatching_a_conflict_fix_on_a_ceiling_blocked_row_does_not_increment_fix_rounds(
        self,
    ) -> None:
        from coord.conflict_fix import dispatch_conflict_fix

        _seed_ceiling_blocked_entry("acme/widgets", 301)
        entry = QueueEntry.from_row(state.get_drive_queue_entry("acme/widgets", 301))
        # One unconditional work leg plus every fix round the default
        # budget (`DEFAULT_TICK_MAX_FIX_ROUNDS`) allows, all already spent
        # -- the row genuinely has nothing left, matching its own stored
        # `state="blocked"`/`last_reason` (#2972).
        from coord.drive_queue import DEFAULT_TICK_MAX_FIX_ROUNDS

        facts = IssueFacts(
            work_leg_count=entry.legs_at_enqueue + 1 + DEFAULT_TICK_MAX_FIX_ROUNDS,
        )

        before = remaining_fix_rounds(entry, facts, config_default=None)
        assert before == 0  # already ceiling-blocked -- this row's whole point

        class _FakeHTTPClient:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict]] = []

            def post(self, url, *, json, timeout):
                self.calls.append((url, json))
                return SimpleNamespace(
                    raise_for_status=lambda: None,
                    json=lambda: {"id": "fix-1"},
                )

        board = Board()
        fix = dispatch_conflict_fix(
            self._entry(), board, self._config(),
            http_client=_FakeHTTPClient(), prefer_machine="laptop",
        )

        # The dispatch is NOT refused merely because the row's own
        # drive-queue entry already gave up on the #2972 ceiling --
        # dispatch_conflict_fix's retry-cap check never consults it.
        assert fix is not None
        assert fix.type == "conflict-fix"

        # And the fresh conflict-fix Assignment is not WORK_LIKE, so it
        # never changes what remaining_fix_rounds reads for this issue --
        # the ceiling this row already hit stays exactly where it was.
        after = remaining_fix_rounds(entry, facts, config_default=None)
        assert after == before == 0


class TestConflictFixPushCiVerdict:
    """#4036 Requeue: classify a just-pushed conflict-fix branch's live
    checks into red/pending/green -- the one distinction #2377/#3539's
    `coord drive-queue add` refusal ("its checks are not all green")
    conflates, which is what stranded the #4036 incident's manual
    recovery."""

    def test_no_checks_reported_yet_reads_pending(self) -> None:
        assert conflict_fix_push_ci_verdict(()) == CONFLICT_FIX_PUSH_CI_PENDING

    def test_a_still_running_check_reads_pending_even_if_others_passed(self) -> None:
        assert (
            conflict_fix_push_ci_verdict(("success", "pending"))
            == CONFLICT_FIX_PUSH_CI_PENDING
        )

    def test_an_unknown_reading_is_never_upgraded_to_green(self) -> None:
        assert (
            conflict_fix_push_ci_verdict(("success", "unknown"))
            == CONFLICT_FIX_PUSH_CI_PENDING
        )

    def test_a_failed_check_reads_red_even_alongside_a_pending_one(self) -> None:
        assert (
            conflict_fix_push_ci_verdict(("pending", "failure"))
            == CONFLICT_FIX_PUSH_CI_RED
        )

    def test_every_check_passed_reads_green(self) -> None:
        assert (
            conflict_fix_push_ci_verdict(("success", "success"))
            == CONFLICT_FIX_PUSH_CI_GREEN
        )


class TestRequeueAfterConflictFix:
    """#4036 Requeue: coord.drive_queue.requeue_after_conflict_fix --
    pending checks defer with NO mutation (retried later, not dropped);
    red checks refuse with no mutation; green checks remove-then-re-add
    the row at its original position/edges and reset the stale smoke/
    review stage."""

    def test_pending_checks_defer_without_touching_the_queue(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 401)
        before = state.get_drive_queue_entry("acme/widgets", 401)

        result = requeue_after_conflict_fix(
            "acme/widgets", 401, ci_verdict=CONFLICT_FIX_PUSH_CI_PENDING,
        )

        assert result["requeued"] is False
        assert "retried on a later sweep" in result["detail"]
        after = state.get_drive_queue_entry("acme/widgets", 401)
        assert after == before  # untouched -- nothing removed, nothing re-added

    def test_red_checks_refuse_without_touching_the_queue(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 402)
        before = state.get_drive_queue_entry("acme/widgets", 402)

        result = requeue_after_conflict_fix(
            "acme/widgets", 402, ci_verdict=CONFLICT_FIX_PUSH_CI_RED,
        )

        assert result["requeued"] is False
        assert "alert tier" in result["detail"]
        after = state.get_drive_queue_entry("acme/widgets", 402)
        assert after == before

    def test_not_in_the_queue_at_all_is_a_confirmed_no_op(self) -> None:
        result = requeue_after_conflict_fix(
            "acme/widgets", 499, ci_verdict=CONFLICT_FIX_PUSH_CI_GREEN,
        )

        assert result["requeued"] is False
        assert "nothing to requeue" in result["detail"]

    def test_green_checks_requeue_at_the_original_position_with_edges_preserved(
        self,
    ) -> None:
        state.enqueue_drive_queue(
            "acme/widgets", 403, after=["acme/widgets#1"],
            machine="laptop", max_fix_rounds=5,
        )
        state.enqueue_drive_queue("acme/widgets", 404, after=["acme/widgets#403"])
        state.update_drive_queue_entry(
            "acme/widgets", 403,
            state="blocked",
            last_reason="giving up after 2 fix rounds (#2972)",
        )
        rows_by_issue = {r["issue_number"]: r for r in state.list_drive_queue("acme/widgets")}
        original_position = rows_by_issue[403]["position"]

        # Stale verdicts from the PRE-fix head -- must be reset, not
        # carried forward onto the new head the conflict-fix just pushed.
        state.record_dispatched_assignment(
            assignment=Assignment(
                machine_name="laptop", repo_name="acme/widgets", issue_number=403,
                issue_title="x", assignment_id="work-403", status="done", type="work",
                review_state="approve", review_verdict="approve",
                test_state="passed", test_reason="ok",
            ),
            repo_github="acme/widgets",
        )

        result = requeue_after_conflict_fix(
            "acme/widgets", 403, ci_verdict=CONFLICT_FIX_PUSH_CI_GREEN,
        )

        assert result["requeued"] is True

        rows_by_issue = {r["issue_number"]: r for r in state.list_drive_queue("acme/widgets")}
        row = rows_by_issue[403]
        assert row["state"] == STATE_WAITING  # no longer `blocked`
        assert row["position"] == original_position
        assert row["after_json"] == ["acme/widgets#1"]
        assert row["machine"] == "laptop"
        assert row["max_fix_rounds"] == 5
        # The dependent's own `after=` still points at #403 -- the row was
        # put back under the SAME key, never a new issue number.
        assert rows_by_issue[404]["after_json"] == ["acme/widgets#403"]

        board = state.build_board()
        [work] = [
            a for a in board.active + board.completed if a.assignment_id == "work-403"
        ]
        assert work.review_state != "approve"
        assert work.test_state is None

    def test_green_checks_on_a_mid_flight_deploy_gate_is_refused_without_mutation(
        self,
    ) -> None:
        """#4036 review (blocking finding #2): a green CI verdict must not
        bypass the #1757 deploy-gate guard that
        `coord.board_doctor_permissions.sweep_drive_queue_requeue` already
        enforces -- a row sitting at `hold_state="fired"` or "released"
        would come back `armed`/`hold_probes=0` from any re-write, which is
        a run-state change the sweep has no permission to make in either
        direction."""
        _seed_ceiling_blocked_entry("acme/widgets", 407)
        state.update_drive_queue_entry(
            "acme/widgets", 407, hold_state="fired", hold_probes=3,
        )
        before = state.get_drive_queue_entry("acme/widgets", 407)

        result = requeue_after_conflict_fix(
            "acme/widgets", 407, ci_verdict=CONFLICT_FIX_PUSH_CI_GREEN,
        )

        assert result["requeued"] is False
        assert "deploy gate" in result["detail"]
        after = state.get_drive_queue_entry("acme/widgets", 407)
        assert after == before  # untouched -- nothing removed, nothing re-added


class TestCeilingBlockedCiPendingCandidates:
    """#4036: coord.board_doctor._ceiling_blocked_ci_pending_candidates --
    the narrow filter that picks out exactly the rows
    run_conflict_fix_ceiling_pending_sweep should act on."""

    def test_ceiling_blocked_fresh_ci_pending_row_is_a_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 501)
        row = _row("acme/widgets#501", queue_diagnose.CAUSE_CI_PENDING, fresh=True)

        assert _ceiling_blocked_ci_pending_candidates([row]) == [("acme/widgets", 501)]

    def test_stale_row_is_not_a_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 502)
        row = _row("acme/widgets#502", queue_diagnose.CAUSE_CI_PENDING, fresh=False)

        assert _ceiling_blocked_ci_pending_candidates([row]) == []

    def test_not_ceiling_blocked_row_is_not_a_candidate(self) -> None:
        row = _row("acme/widgets#503", queue_diagnose.CAUSE_CI_PENDING, fresh=True)

        assert _ceiling_blocked_ci_pending_candidates([row]) == []

    def test_unrelated_cause_on_a_ceiling_blocked_row_is_not_a_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 504)
        row = _row("acme/widgets#504", queue_diagnose.CAUSE_MERGE_CONFLICT, fresh=True)

        assert _ceiling_blocked_ci_pending_candidates([row]) == []

    def test_merge_queue_row_is_not_a_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 505)
        row = _row(
            "acme/widgets#505", queue_diagnose.CAUSE_CI_PENDING,
            queue="merge-queue", fresh=True,
        )

        assert _ceiling_blocked_ci_pending_candidates([row]) == []

    def test_duplicate_rows_for_the_same_issue_dedupe_to_one_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 506)
        row = _row("acme/widgets#506", queue_diagnose.CAUSE_CI_PENDING, fresh=True)

        assert _ceiling_blocked_ci_pending_candidates([row, row]) == [
            ("acme/widgets", 506),
        ]

    def test_low_confidence_row_is_not_a_candidate(self) -> None:
        """A `CAUSE_CI_PENDING` verdict the live probe itself only half-
        trusted (`probe_errors` downgraded it to CONFIDENCE_LOW) has not
        actually established this row is CI-pending at all -- same guard
        `_reclassify_ceiling_blocked` applies to its own reclassification."""
        _seed_ceiling_blocked_entry("acme/widgets", 507)
        row = replace(
            _row("acme/widgets#507", queue_diagnose.CAUSE_CI_PENDING, fresh=True),
            confidence=queue_diagnose.CONFIDENCE_LOW,
        )

        assert _ceiling_blocked_ci_pending_candidates([row]) == []


class TestRunConflictFixCeilingPendingSweep:
    """#4036: coord.board_doctor.run_conflict_fix_ceiling_pending_sweep --
    wires each candidate's live checks to coord.drive_queue.
    requeue_after_conflict_fix via injected check_fetcher/requeuer
    doubles, so this needs no live `gh` call."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[], machines=[])

    def test_reports_one_result_per_candidate_using_the_injected_doubles(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 601)
        row = _row("acme/widgets#601", queue_diagnose.CAUSE_CI_PENDING, fresh=True)

        fetched: list[tuple[str, int]] = []
        requeued: list[tuple[str, int, str]] = []

        def _fetcher(repo_name, issue_number):
            fetched.append((repo_name, issue_number))
            return ("success", "pending"), True

        def _requeuer(repo_name, issue_number, *, ci_verdict):
            requeued.append((repo_name, issue_number, ci_verdict))
            return {"requeued": False, "detail": "waiting"}

        results = run_conflict_fix_ceiling_pending_sweep(
            [row], config=self._config(),
            evidence_fetcher=_fetcher, requeuer=_requeuer,
        )

        assert fetched == [("acme/widgets", 601)]
        assert requeued == [("acme/widgets", 601, CONFLICT_FIX_PUSH_CI_PENDING)]
        assert results == [
            {"repo": "acme/widgets", "issue": 601, "requeued": False, "detail": "waiting"},
        ]

    def test_no_candidates_calls_neither_double(self) -> None:
        row = _row("acme/widgets#602", queue_diagnose.CAUSE_GATE_BLOCKED, fresh=True)
        called = []

        results = run_conflict_fix_ceiling_pending_sweep(
            [row], config=self._config(),
            evidence_fetcher=lambda *a: called.append(a) or (None, False),
            requeuer=lambda *a, **k: called.append((a, k)) or {"requeued": False, "detail": ""},
        )

        assert results == []
        assert called == []

    def test_a_candidate_with_no_branch_moved_evidence_is_deferred_without_calling_the_requeuer(
        self,
    ) -> None:
        """#4036 review (blocking finding #5): a ceiling-blocked row whose
        checks happen to be pending for some unrelated reason -- nothing
        has actually been pushed since its recorded verdict -- must never
        reach the requeuer: that would reset a verdict that still covers
        the current head and hand the row a fresh #2972 fix-round budget
        it was never owed."""
        _seed_ceiling_blocked_entry("acme/widgets", 603)
        row = _row("acme/widgets#603", queue_diagnose.CAUSE_CI_PENDING, fresh=True)
        requeuer_calls = []

        results = run_conflict_fix_ceiling_pending_sweep(
            [row], config=self._config(),
            evidence_fetcher=lambda *a: (("pending",), False),
            requeuer=lambda *a, **k: requeuer_calls.append((a, k)) or {
                "requeued": True, "detail": "should never be reached",
            },
        )

        assert requeuer_calls == []
        assert results == [{
            "repo": "acme/widgets", "issue": 603, "requeued": False,
            "detail": (
                "acme/widgets#603: no live evidence yet that a "
                "conflict-fix push moved this branch past its recorded "
                "review/test verdict — waiting for that confirmation "
                "before resetting the stage or spending a fresh "
                "fix-round budget"
            ),
        }]


class TestRunSweepConflictFixCeilingPending:
    """#4036: coord.board_doctor.run_sweep pulls a ceiling-blocked
    CAUSE_CI_PENDING row out of the generic tier/auto_dispatchers path
    entirely -- the acceptance's own test: a requeue attempted while CI is
    pending is retried LATER (next sweep), never dropped."""

    def test_pending_row_skips_the_generic_dispatcher_and_is_retried_later(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 701)
        pending_row = _row("acme/widgets#701", queue_diagnose.CAUSE_CI_PENDING, fresh=True)
        other_row = _row("acme/widgets#702", queue_diagnose.CAUSE_GATE_BLOCKED, fresh=True)

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([pending_row, other_row], Board()),
        )

        captured_other_rows: list = []

        def _fake_sweep(rows, **kwargs):
            captured_other_rows.extend(rows)
            return board_doctor_mod.SweepReport(sweep_id="s1")

        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        def _fake_ceiling_sweep(rows, *, config):
            assert pending_row in rows
            return [{
                "repo": "acme/widgets", "issue": 701, "requeued": False,
                "detail": "still pending -- retried on a later sweep",
            }]

        report = board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            conflict_fix_ceiling_sweep=_fake_ceiling_sweep,
        )

        # Never handed to the generic dispatcher -- a registered
        # `CAUSE_CI_PENDING` investigate-tier dispatcher exists, but this
        # row is already known not to need one (a conflict-fix leg already
        # pushed a resolution), so nothing here must burn that fix-it-leg
        # budget trying to act on a row that isn't actually broken.
        assert pending_row not in captured_other_rows
        assert other_row in captured_other_rows

        # Not dropped: reported with a confirmed outcome that says it will
        # be retried, and the row itself was never touched (still queued,
        # still `blocked`) for the NEXT sweep to pick back up.
        assert report.conflict_fix_ceiling_pending == [{
            "repo": "acme/widgets", "issue": 701, "requeued": False,
            "detail": "still pending -- retried on a later sweep",
        }]
        row = state.get_drive_queue_entry("acme/widgets", 701)
        assert row["state"] == "blocked"

    def test_a_prior_escalations_convergence_counter_is_preserved_while_ceiling_pending(
        self, monkeypatch,
    ) -> None:
        """#4036 review (blocking finding #4): excluding a ceiling-pending
        row from the generic tier/dispatch path must mark it
        ``suppressed=True`` (present) rather than drop it outright --
        dropping it would make `sweep`'s own `clear_absent_rows` (on by
        default for a plain, non-mechanical call) read the vanish as
        "resolved" and both wipe its convergence counter and tell
        *escalation_resolver* to dismiss a live escalation the row may have
        earned under a DIFFERENT, earlier cause, even though nothing about
        this row has actually been confirmed fixed yet."""
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 706)
        key = "acme/widgets#706"

        # Build up a real escalation under the ordinary alert tier first,
        # as if this row alerted on some earlier cause before a
        # conflict-fix leg ever pushed anything.
        sweep([_row(key, "merge-conflict")], tier_of=_always(TIER_ALERT), alert_dispatcher=lambda row: True)
        assert state.board_doctor_row_state("drive-queue", key)["escalated"] is True

        pending_row = _row("acme/widgets#706", queue_diagnose.CAUSE_CI_PENDING, fresh=True)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([pending_row], Board()),
        )

        resolved: list[tuple[str, str]] = []
        board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            escalation_resolver=lambda queue, k: resolved.append((queue, k)),
            conflict_fix_ceiling_sweep=lambda rows, **kw: [{
                "repo": "acme/widgets", "issue": 706, "requeued": False,
                "detail": "still pending",
            }],
        )

        assert resolved == []
        row_state = state.board_doctor_row_state("drive-queue", key)
        assert row_state["escalated"] is True
        assert row_state["count"] >= 1

    def test_dry_run_never_invokes_the_ceiling_sweep(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 703)
        pending_row = _row("acme/widgets#703", queue_diagnose.CAUSE_CI_PENDING, fresh=True)

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([pending_row], Board()),
        )
        monkeypatch.setattr(
            board_doctor_mod, "sweep",
            lambda rows, **kwargs: board_doctor_mod.SweepReport(sweep_id="s1"),
        )

        called = []
        report = board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            dry_run=True,
            conflict_fix_ceiling_sweep=lambda rows, **kw: called.append(rows) or [],
        )

        assert called == []
        assert report.conflict_fix_ceiling_pending == []

    def test_opt_out_flag_leaves_the_row_on_the_generic_path(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 704)
        pending_row = _row("acme/widgets#704", queue_diagnose.CAUSE_CI_PENDING, fresh=True)

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([pending_row], Board()),
        )

        captured_other_rows: list = []

        def _fake_sweep(rows, **kwargs):
            captured_other_rows.extend(rows)
            return board_doctor_mod.SweepReport(sweep_id="s1")

        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        called = []
        board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            conflict_fix_ceiling_requeue=False,
            conflict_fix_ceiling_sweep=lambda rows, **kw: called.append(rows) or [],
        )

        assert called == []
        assert pending_row in captured_other_rows


class TestCeilingBlockedIntegrationRedCandidates:
    """#4050: coord.board_doctor._ceiling_blocked_integration_red_candidates
    -- the narrow filter that picks out exactly the rows
    run_base_sync_fix_ceiling_sweep should act on. Mirrors
    TestCeilingBlockedCiPendingCandidates (#4036) exactly, swapping the
    cause this carve-out exists for."""

    def test_ceiling_blocked_fresh_integration_red_row_is_a_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 2726)
        row = _row("acme/widgets#2726", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True)

        assert _ceiling_blocked_integration_red_candidates([row]) == [
            ("acme/widgets", 2726),
        ]

    def test_stale_row_is_not_a_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 802)
        row = _row("acme/widgets#802", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=False)

        assert _ceiling_blocked_integration_red_candidates([row]) == []

    def test_not_ceiling_blocked_row_is_not_a_candidate(self) -> None:
        row = _row("acme/widgets#803", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True)

        assert _ceiling_blocked_integration_red_candidates([row]) == []

    def test_unrelated_cause_on_a_ceiling_blocked_row_is_not_a_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 804)
        row = _row("acme/widgets#804", queue_diagnose.CAUSE_CI_PENDING, fresh=True)

        assert _ceiling_blocked_integration_red_candidates([row]) == []

    def test_merge_queue_row_is_not_a_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 805)
        row = _row(
            "acme/widgets#805", queue_diagnose.CAUSE_INTEGRATION_RED,
            queue="merge-queue", fresh=True,
        )

        assert _ceiling_blocked_integration_red_candidates([row]) == []

    def test_duplicate_rows_for_the_same_issue_dedupe_to_one_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 806)
        row = _row("acme/widgets#806", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True)

        assert _ceiling_blocked_integration_red_candidates([row, row]) == [
            ("acme/widgets", 806),
        ]

    def test_low_confidence_row_is_not_a_candidate(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 807)
        row = replace(
            _row("acme/widgets#807", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True),
            confidence=queue_diagnose.CONFIDENCE_LOW,
        )

        assert _ceiling_blocked_integration_red_candidates([row]) == []


class TestLiveBaseSyncFixEvidence:
    """#4050: coord.board_doctor._live_base_sync_fix_evidence -- the fresh
    re-probe that must confirm the premise (cause still integration-red,
    AND coord gates itself confirms a BASE MOVED divergence) before a
    budget-free dispatch is ever authorized."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[], machines=[])

    def test_no_drive_queue_row_is_not_confirmed(self) -> None:
        import coord.board_doctor as board_doctor_mod

        confirmed, detail = board_doctor_mod._live_base_sync_fix_evidence(
            "acme/widgets", 2900, config=self._config(),
        )

        assert confirmed is False
        assert "no drive-queue row" in detail

    def test_a_probe_failure_is_not_confirmed(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 2901)
        monkeypatch.setattr(
            queue_diagnose, "GhLiveProbe",
            lambda **kw: SimpleNamespace(probe=lambda entry: (_ for _ in ()).throw(
                RuntimeError("gh timed out"),
            )),
        )

        confirmed, detail = board_doctor_mod._live_base_sync_fix_evidence(
            "acme/widgets", 2901, config=self._config(),
        )

        assert confirmed is False
        assert "re-probe failed" in detail

    def test_a_live_reading_that_no_longer_confirms_the_cause_is_not_confirmed(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 2902)
        live = LiveState(mergeable=True, gate_ready=True, checks=())
        monkeypatch.setattr(
            queue_diagnose, "GhLiveProbe",
            lambda **kw: SimpleNamespace(probe=lambda entry: live),
        )

        confirmed, detail = board_doctor_mod._live_base_sync_fix_evidence(
            "acme/widgets", 2902, config=self._config(),
        )

        assert confirmed is False
        assert "no longer confirms integration-red" in detail

    def test_a_confirmed_cause_with_no_base_moved_note_is_not_confirmed(
        self, monkeypatch,
    ) -> None:
        """#4050's own premise: `integration-red` alone (red checks, a
        green branch Test verdict) is not enough to spend the budget-free
        lane -- `coord gates` must positively confirm the BASE MOVED
        divergence too."""
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 2903)
        live = LiveState(
            checks=(CheckReading(name="ci", conclusion="failure"),),
            branch_test_state="passed",
            base_moved_note=None,
        )
        monkeypatch.setattr(
            queue_diagnose, "GhLiveProbe",
            lambda **kw: SimpleNamespace(probe=lambda entry: live),
        )

        confirmed, detail = board_doctor_mod._live_base_sync_fix_evidence(
            "acme/widgets", 2903, config=self._config(),
        )

        assert confirmed is False
        assert "does not confirm a BASE MOVED divergence" in detail

    def test_a_confirmed_integration_red_cause_with_a_base_moved_note_is_confirmed(
        self, monkeypatch,
    ) -> None:
        """The quadraui#2726 shape: no textual conflict, the branch's own
        Test verdict already reads green, CI is red on the merge ref, and
        `coord gates` positively confirms the base moved."""
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 2726)
        live = LiveState(
            checks=(CheckReading(name="ci", conclusion="failure"),),
            branch_test_state="passed",
            base_moved_note="base moved: 3 commits ahead of the branch point",
        )
        monkeypatch.setattr(
            queue_diagnose, "GhLiveProbe",
            lambda **kw: SimpleNamespace(probe=lambda entry: live),
        )

        confirmed, detail = board_doctor_mod._live_base_sync_fix_evidence(
            "acme/widgets", 2726, config=self._config(),
        )

        assert confirmed is True
        assert "base moved: 3 commits" in detail


class TestDispatchBaseSyncFix:
    """#4050: coord.board_doctor._dispatch_base_sync_fix -- finds the live
    merge-queue entry and dispatches the budget-free base-sync-fix
    conflict-fix leg via coord.conflict_fix.dispatch_conflict_fix(...,
    base_sync_fix=True), persisting the board only on a confirmed
    dispatch."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])

    @staticmethod
    def _seed_merge_entry(issue_number: int) -> None:
        from coord import merge_queue as mq

        mq.save_queue([
            mq.QueuedMerge(
                assignment_id=f"w{issue_number}", repo_name="acme/widgets",
                repo_github="acme/widgets", branch=f"issue-{issue_number}-fix",
                target_branch="main", issue_number=issue_number,
                issue_title="t", state=mq.PENDING,
            ),
        ])

    def test_no_merge_queue_entry_is_not_dispatched(self) -> None:
        result = _dispatch_base_sync_fix("acme/widgets", 2904, config=self._config())

        assert result == {
            "dispatched": False,
            "detail": "acme/widgets#2904 has no merge-queue entry",
        }

    def test_dispatch_conflict_fix_declining_is_not_dispatched(self, monkeypatch) -> None:
        self._seed_merge_entry(2905)
        monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", lambda *a, **k: None)

        result = _dispatch_base_sync_fix("acme/widgets", 2905, config=self._config())

        assert result["dispatched"] is False
        assert "could not be dispatched" in result["detail"]

    def test_a_confirmed_dispatch_passes_base_sync_fix_and_writes_the_board(
        self, monkeypatch,
    ) -> None:
        self._seed_merge_entry(2726)
        captured_kwargs: dict = {}

        def _fake_dispatch(entry, board, config, **kwargs):
            captured_kwargs.update(kwargs)
            fix = Assignment(
                machine_name="laptop", repo_name=entry.repo_name,
                issue_number=entry.issue_number, issue_title="[base-sync-fix] t",
                assignment_id="fix-2726", status="running", branch=entry.branch,
                type="conflict-fix",
            )
            board.active.append(fix)
            return fix

        written: list[Board] = []
        monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", _fake_dispatch)
        monkeypatch.setattr(
            "coord.board_service.write_board", lambda board: written.append(board),
        )

        result = _dispatch_base_sync_fix("acme/widgets", 2726, config=self._config())

        assert result == {
            "dispatched": True,
            "detail": "acme/widgets#2726: dispatched base-sync-fix fix-2726 on laptop",
        }
        assert captured_kwargs["base_sync_fix"] is True
        assert len(written) == 1
        assert any(a.assignment_id == "fix-2726" for a in written[0].active)


class TestRunBaseSyncFixCeilingSweep:
    """#4050: coord.board_doctor.run_base_sync_fix_ceiling_sweep -- wires
    each candidate's fresh evidence confirmation to a dispatch via
    injected evidence_fetcher/dispatcher doubles, mirroring
    TestRunConflictFixCeilingPendingSweep (#4036) exactly."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[], machines=[])

    def test_reports_one_result_per_candidate_using_the_injected_doubles(self) -> None:
        _seed_ceiling_blocked_entry("acme/widgets", 2726)
        row = _row("acme/widgets#2726", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True)

        fetched: list[tuple[str, int]] = []
        dispatched: list[tuple[str, int]] = []

        def _fetcher(repo_name, issue_number):
            fetched.append((repo_name, issue_number))
            return True, "confirmed"

        def _dispatcher(repo_name, issue_number):
            dispatched.append((repo_name, issue_number))
            return {"dispatched": True, "detail": "dispatched fix-2726 on laptop"}

        results = run_base_sync_fix_ceiling_sweep(
            [row], config=self._config(),
            evidence_fetcher=_fetcher, dispatcher=_dispatcher,
        )

        assert fetched == [("acme/widgets", 2726)]
        assert dispatched == [("acme/widgets", 2726)]
        assert results == [{
            "repo": "acme/widgets", "issue": 2726, "dispatched": True,
            "detail": "dispatched fix-2726 on laptop",
        }]

    def test_no_candidates_calls_neither_double(self) -> None:
        row = _row("acme/widgets#808", queue_diagnose.CAUSE_GATE_BLOCKED, fresh=True)
        called = []

        results = run_base_sync_fix_ceiling_sweep(
            [row], config=self._config(),
            evidence_fetcher=lambda *a: called.append(a) or (False, ""),
            dispatcher=lambda *a: called.append(a) or {"dispatched": False, "detail": ""},
        )

        assert results == []
        assert called == []

    def test_a_candidate_with_no_confirmation_is_deferred_without_dispatching(
        self,
    ) -> None:
        """#4036 review's own "never assume the premise" rule, applied to
        this cause: an unconfirmed evidence read must never reach the
        dispatcher -- that would spend the budget-free lane on a row
        whose live gates do not actually confirm the BASE MOVED
        divergence."""
        _seed_ceiling_blocked_entry("acme/widgets", 2906)
        row = _row("acme/widgets#2906", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True)
        dispatcher_calls = []

        results = run_base_sync_fix_ceiling_sweep(
            [row], config=self._config(),
            evidence_fetcher=lambda *a: (False, "not confirmed yet"),
            dispatcher=lambda *a: dispatcher_calls.append(a) or {
                "dispatched": True, "detail": "should never be reached",
            },
        )

        assert dispatcher_calls == []
        assert results == [{
            "repo": "acme/widgets", "issue": 2906, "dispatched": False,
            "detail": "not confirmed yet",
        }]


class TestRunSweepBaseSyncFixCeiling:
    """#4050: coord.board_doctor.run_sweep pulls a ceiling-blocked
    CAUSE_INTEGRATION_RED row out of the generic tier/auto_dispatchers path
    entirely -- the quadraui#2726 acceptance shape: a row ceiling-blocked
    (4 work legs against a budget of 3) with `next_action: dispatch_ci_fix`
    gets the budget-free base-sync-fix lane instead of the #3454 stop."""

    def test_ceiling_blocked_row_skips_the_generic_dispatcher_and_is_dispatched(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 2726)
        integration_red_row = _row(
            "acme/widgets#2726", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True,
        )
        other_row = _row("acme/widgets#2727", queue_diagnose.CAUSE_GATE_BLOCKED, fresh=True)

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([integration_red_row, other_row], Board()),
        )

        captured_other_rows: list = []

        def _fake_sweep(rows, **kwargs):
            captured_other_rows.extend(rows)
            return board_doctor_mod.SweepReport(sweep_id="s1")

        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        def _fake_ceiling_sweep(rows, *, config):
            assert integration_red_row in rows
            return [{
                "repo": "acme/widgets", "issue": 2726, "dispatched": True,
                "detail": "dispatched base-sync-fix fix-2726 on laptop",
            }]

        report = board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            base_sync_fix_ceiling_sweep=_fake_ceiling_sweep,
        )

        # Never handed to the generic dispatcher: #3454 already refuses a
        # fresh fix-it leg against a row this ceiling-blocked, so this row
        # must never reach that path at all -- it is already known to
        # have a budget-free remedy instead.
        assert integration_red_row not in captured_other_rows
        assert other_row in captured_other_rows

        assert report.base_sync_fix_ceiling_dispatch == [{
            "repo": "acme/widgets", "issue": 2726, "dispatched": True,
            "detail": "dispatched base-sync-fix fix-2726 on laptop",
        }]

    def test_a_confirmed_dispatch_suppresses_and_preserves_a_prior_escalation(
        self, monkeypatch,
    ) -> None:
        """A row only ever reaches ``suppressed=True`` here on a THIS-round
        `dispatched=True` confirmation (#4050 review) -- when it does, the
        suppression must still behave exactly like the #4036 sibling's own
        equivalent test: excluding the row from the generic tier/dispatch
        path marks it `suppressed=True` (present) rather than dropping it
        outright, so a live escalation already earned under the SAME cause
        is preserved rather than reset to a fresh convergence cycle."""
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 2728)
        key = "acme/widgets#2728"

        sweep(
            [_row(key, queue_diagnose.CAUSE_INTEGRATION_RED)],
            tier_of=_always(TIER_ALERT), alert_dispatcher=lambda row: True,
        )
        assert state.board_doctor_row_state("drive-queue", key)["escalated"] is True

        integration_red_row = _row(
            "acme/widgets#2728", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True,
        )
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([integration_red_row], Board()),
        )

        resolved: list[tuple[str, str]] = []
        board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            escalation_resolver=lambda queue, k: resolved.append((queue, k)),
            base_sync_fix_ceiling_sweep=lambda rows, **kw: [{
                "repo": "acme/widgets", "issue": 2728, "dispatched": True,
                "detail": "dispatched base-sync-fix fix-2728 on laptop",
            }],
        )

        assert resolved == []
        row_state = state.board_doctor_row_state("drive-queue", key)
        assert row_state["escalated"] is True
        # Suppressed, so the counter from the earlier escalation is READ
        # back (not re-incremented) -- it stays at the count that earlier
        # `sweep()` call left it at.
        assert row_state["count"] == 1

    def test_an_unconfirmed_candidate_is_never_suppressed_and_still_reaches_a_human(
        self, monkeypatch,
    ) -> None:
        """#4050 review (blocking): `CAUSE_INTEGRATION_RED` does not
        self-clear the way `CAUSE_CI_PENDING` does, so a candidate whose
        premise never reconfirms -- or whose dispatch finds the retry cap
        already spent -- must stay on the ordinary tier/alert path, not
        vanish into a permanently-frozen `suppressed=True` with no
        counter movement and no escalation ever. A NEVER-before-escalated
        candidate must still converge and reach a human once
        `convergence_limit` is hit, exactly like a row with no budget-free
        remedy at all."""
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 2904)
        key = "acme/widgets#2904"
        integration_red_row = _row(key, queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([integration_red_row], Board()),
        )

        alerted: list[str] = []
        report = board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            convergence_limit=1,
            alert_dispatcher=lambda row: alerted.append(row.key) or True,
            base_sync_fix_ceiling_sweep=lambda rows, **kw: [{
                "repo": "acme/widgets", "issue": 2904, "dispatched": False,
                "detail": "not confirmed yet",
            }],
        )

        assert alerted == [key]
        row_state = state.board_doctor_row_state("drive-queue", key)
        assert row_state["escalated"] is True
        assert report.base_sync_fix_ceiling_dispatch == [{
            "repo": "acme/widgets", "issue": 2904, "dispatched": False,
            "detail": "not confirmed yet",
        }]
        assert row_state["count"] >= 1

    def test_dry_run_never_invokes_the_ceiling_sweep(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 2729)
        integration_red_row = _row(
            "acme/widgets#2729", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True,
        )

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([integration_red_row], Board()),
        )
        monkeypatch.setattr(
            board_doctor_mod, "sweep",
            lambda rows, **kwargs: board_doctor_mod.SweepReport(sweep_id="s1"),
        )

        called = []
        report = board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            dry_run=True,
            base_sync_fix_ceiling_sweep=lambda rows, **kw: called.append(rows) or [],
        )

        assert called == []
        assert report.base_sync_fix_ceiling_dispatch == []

    def test_opt_out_flag_leaves_the_row_on_the_generic_path(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        _seed_ceiling_blocked_entry("acme/widgets", 2730)
        integration_red_row = _row(
            "acme/widgets#2730", queue_diagnose.CAUSE_INTEGRATION_RED, fresh=True,
        )

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda *, config, **_: ([integration_red_row], Board()),
        )

        captured_other_rows: list = []

        def _fake_sweep(rows, **kwargs):
            captured_other_rows.extend(rows)
            return board_doctor_mod.SweepReport(sweep_id="s1")

        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        called = []
        board_doctor_mod.run_sweep(
            config=Config(repos=[], machines=[]),
            base_sync_fix_ceiling_dispatch=False,
            base_sync_fix_ceiling_sweep=lambda rows, **kw: called.append(rows) or [],
        )

        assert called == []
        assert integration_red_row in captured_other_rows


class TestRunTestFailureEdgeSweep:
    """#4210's same-tick entry point: a drive-queue tick hands the rows it
    JUST blocked on the #2972 fix-round ceiling straight to the board
    doctor, so a branch-specific Test failure reaches the investigate tier
    minutes after the block rather than on the next hourly timer.

    Scope is the whole contract here — the pass must look at the keys it
    was given and nothing else, and at the two causes a failing Test leg's
    own evidence mints and nothing else, because every other row is still
    the hourly sweep's to decide.
    """

    def _rows(self) -> list[StuckRow]:
        return [
            # In scope: the #4202 shape.
            StuckRow(
                queue="drive-queue", key="acme/widgets#40", state="blocked",
                cause=CAUSE_TEST_FAILED_AT_CEILING, confidence="high",
                evidence=("failing_test=tests/test_thin_client_board_audit.py::test_x",),
                fresh=True,
            ),
            # Right cause, wrong key — a row this tick did not block.
            StuckRow(
                queue="drive-queue", key="acme/widgets#41", state="blocked",
                cause=CAUSE_TEST_FAILED, confidence="high", fresh=True,
            ),
            # Right key, wrong cause — still the hourly sweep's to decide.
            _row("acme/widgets#40", queue_diagnose.CAUSE_CI_RED, fresh=True),
            # Right key and cause, but the MERGE queue's row for it.
            StuckRow(
                queue="merge-queue", key="acme/widgets#40", state="pending",
                cause=CAUSE_TEST_FAILED_AT_CEILING, confidence="high", fresh=True,
            ),
        ]

    def test_dispatches_only_for_the_row_this_tick_blocked(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: (self._rows(), Board()),
        )
        investigate = _Recorder()

        report = board_doctor_mod.run_test_failure_edge_sweep(
            config=Config(repos=[], machines=[]),
            keys=[("acme/widgets", 40)],
            auto_dispatchers={
                CAUSE_TEST_FAILED: investigate,
                CAUSE_TEST_FAILED_AT_CEILING: investigate,
            },
            alert_dispatcher=_Recorder(),
            capacity_check=None,
        )

        assert [(d.queue, d.key, d.cause) for d in report.decisions] == [
            ("drive-queue", "acme/widgets#40", CAUSE_TEST_FAILED_AT_CEILING),
        ]
        assert report.rows_observed == 1
        assert investigate.count == 1
        assert [r.key for r in investigate.calls] == ["acme/widgets#40"]

    def test_empty_keys_never_reads_the_board(self, monkeypatch) -> None:
        """A tick that blocked nothing on the ceiling — the overwhelming
        majority — must not pay for a board walk just because this pass
        exists.
        """
        import coord.board_doctor as board_doctor_mod

        def _explode(**_):
            raise AssertionError("the board must not be read for an empty scope")

        monkeypatch.setattr(board_doctor_mod, "_collect_rows_with_board", _explode)
        investigate = _Recorder()

        report = board_doctor_mod.run_test_failure_edge_sweep(
            config=Config(repos=[], machines=[]),
            keys=[],
            auto_dispatchers={CAUSE_TEST_FAILED_AT_CEILING: investigate},
        )

        assert report.decisions == []
        assert report.rows_observed == 0
        assert investigate.count == 0

    def test_uses_its_own_counter_namespace_and_clears_no_absent_rows(
        self, monkeypatch,
    ) -> None:
        """The pass fires on a tick's cadence, so sharing the hourly
        sweep's convergence counter would burn `CONVERGENCE_LIMIT` for
        these causes far faster than the hourly call expects; and its row
        set is a deliberate subset, so a row outside it must never read as
        "resolved".
        """
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: (self._rows(), Board()),
        )
        captured: dict = {}

        def _fake_sweep(rows, **kwargs):
            captured["rows"] = list(rows)
            captured.update(kwargs)
            return board_doctor_mod.SweepReport(sweep_id="s1")

        monkeypatch.setattr(board_doctor_mod, "sweep", _fake_sweep)

        board_doctor_mod.run_test_failure_edge_sweep(
            config=Config(repos=[], machines=[]),
            keys=[("acme/widgets", 40)],
        )

        assert captured["counter_namespace"] == TEST_FAILURE_EDGE_COUNTER_NAMESPACE
        assert captured["counter_namespace"] != MECHANICAL_SWEEP_COUNTER_NAMESPACE
        assert captured["clear_absent_rows"] is False
        assert [r.key for r in captured["rows"]] == ["acme/widgets#40"]

    def test_a_substantive_ceiling_row_escalates_once_and_gets_no_leg(
        self, monkeypatch,
    ) -> None:
        """Acceptance case 3 at the harness level: dispatch policy is
        entirely the caller's callbacks', so a dispatcher that declines
        (what `board_doctor_policy._investigate` does for a ceiling row
        whose triage verdict is not ``mechanical``) leaves exactly one
        alert-free ``auto-dispatch-noop`` decision and no second attempt.
        """
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: (self._rows(), Board()),
        )
        declines: list[StuckRow] = []

        report = board_doctor_mod.run_test_failure_edge_sweep(
            config=Config(repos=[], machines=[]),
            keys=[("acme/widgets", 40)],
            auto_dispatchers={
                CAUSE_TEST_FAILED_AT_CEILING: (
                    lambda row: declines.append(row) or False
                ),
            },
            capacity_check=None,
        )

        assert len(declines) == 1
        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]


class TestAcceptanceTestTargets:
    """#4261: coord.board_doctor.acceptance_test_targets -- pulls test file
    paths named in an issue's own ``## Acceptance`` section, so the already-
    done verification pass can run them in addition to the repo's
    configured ``test_command``."""

    def test_no_body_returns_nothing(self) -> None:
        assert acceptance_test_targets(None) == ()
        assert acceptance_test_targets("") == ()

    def test_no_acceptance_section_returns_nothing(self) -> None:
        body = "## Problem\nsomething broke\n\n## Files\n- coord/x.py\n"
        assert acceptance_test_targets(body) == ()

    def test_names_test_files_in_the_acceptance_section_only(self) -> None:
        body = (
            "## Problem\nSee `coord/board_doctor.py`.\n\n"
            "## Acceptance\n"
            "Unit tests over the sweep:\n"
            "- `tests/test_board_doctor.py::TestFoo::test_bar`\n"
            "- `tests/test_board_doctor_policy.py`\n\n"
            "## Files\n- coord/board_doctor.py\n"
        )
        assert acceptance_test_targets(body) == (
            "tests/test_board_doctor.py::TestFoo::test_bar",
            "tests/test_board_doctor_policy.py",
        )

    def test_deduplicates_in_first_seen_order(self) -> None:
        body = (
            "## Acceptance\n"
            "- `tests/test_board_doctor.py`\n"
            "- `tests/test_board_doctor.py`\n"
            "- `tests/test_board_doctor_policy.py`\n"
        )
        assert acceptance_test_targets(body) == (
            "tests/test_board_doctor.py",
            "tests/test_board_doctor_policy.py",
        )


class TestAlreadyDoneVerifyCommand:
    """#4261: coord.board_doctor._already_done_verify_command -- augments a
    pytest-shaped test_command with named acceptance files, leaving any
    other command untouched (appending unknown args to an arbitrary shell
    command risks breaking it rather than narrowing it)."""

    def test_no_targets_is_a_no_op(self) -> None:
        import coord.board_doctor as board_doctor_mod

        assert board_doctor_mod._already_done_verify_command(
            "pytest tests/", (),
        ) == "pytest tests/"

    def test_pytest_command_gets_targets_appended(self) -> None:
        import coord.board_doctor as board_doctor_mod

        assert board_doctor_mod._already_done_verify_command(
            "pytest", ("tests/test_x.py", "tests/test_y.py::test_z"),
        ) == "pytest tests/test_x.py tests/test_y.py::test_z"

    def test_non_pytest_command_is_left_unchanged(self) -> None:
        import coord.board_doctor as board_doctor_mod

        assert board_doctor_mod._already_done_verify_command(
            "make test", ("tests/test_x.py",),
        ) == "make test"


class TestAlreadyDonePremiseEvidence:
    """#4261: coord.board_doctor.already_done_premise_evidence -- reads the
    worker's own #3164 refused_premise comment back off GitHub and
    re-classifies it with the SAME classifier the reap used, rather than a
    second, independently-maintained guess."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])

    def test_an_already_done_marker_reads_already_done(self) -> None:
        from coord.comments import format_refused_premise

        body = format_refused_premise(
            assignment_id="a1", machine_name="laptop", repo_name="acme/widgets",
            issue_number=65,
            reason=(
                "WORK_OUTCOME: already-done — already implemented and "
                "merged by #63; both acceptance bullets confirmed, tests pass."
            ),
        )
        with patch("coord.github_ops.get_issue_comments", return_value=[{"body": body}]):
            outcome, note = already_done_premise_evidence(
                "acme/widgets", 65, config=self._config(),
            )

        assert outcome == "already_done"
        assert "already implemented and merged by #63" in note

    def test_a_missing_prerequisite_never_reads_already_done(self) -> None:
        from coord.comments import format_refused_premise

        body = format_refused_premise(
            assignment_id="a2", machine_name="laptop", repo_name="acme/widgets",
            issue_number=66,
            reason="The prerequisite does not exist yet on main.",
        )
        with patch("coord.github_ops.get_issue_comments", return_value=[{"body": body}]):
            outcome, note = already_done_premise_evidence(
                "acme/widgets", 66, config=self._config(),
            )

        assert outcome != "already_done"
        assert "prerequisite" in note

    def test_no_refused_premise_comment_is_no_evidence(self) -> None:
        with patch("coord.github_ops.get_issue_comments", return_value=[]):
            outcome, note = already_done_premise_evidence(
                "acme/widgets", 67, config=self._config(),
            )

        assert outcome is None
        assert note == ""

    def test_an_unreadable_comment_history_is_no_evidence(self) -> None:
        with patch(
            "coord.github_ops.get_issue_comments",
            side_effect=RuntimeError("gh unreachable"),
        ):
            outcome, note = already_done_premise_evidence(
                "acme/widgets", 68, config=self._config(),
            )

        assert outcome is None
        assert note == ""

    def test_the_last_matching_comment_wins(self) -> None:
        from coord.comments import format_refused_premise

        first = format_refused_premise(
            assignment_id="a3", machine_name="laptop", repo_name="acme/widgets",
            issue_number=69, reason="The prerequisite does not exist yet.",
        )
        second = format_refused_premise(
            assignment_id="a4", machine_name="laptop", repo_name="acme/widgets",
            issue_number=69,
            reason="WORK_OUTCOME: already-done — shipped already in #63.",
        )
        with patch(
            "coord.github_ops.get_issue_comments",
            return_value=[{"body": first}, {"body": second}],
        ):
            outcome, note = already_done_premise_evidence(
                "acme/widgets", 69, config=self._config(),
            )

        assert outcome == "already_done"
        assert "shipped already in #63" in note


class TestAlreadyDonePremiseCandidates:
    """#4261: coord.board_doctor._already_done_premise_candidates -- only a
    drive-queue CAUSE_PREMISE_REFUSAL row whose repo opted into
    board_doctor.auto_close_already_done is a candidate; the opt-in is
    checked before any gh call this sweep would otherwise spend."""

    def test_opted_in_premise_refusal_row_is_a_candidate(self) -> None:
        config = Config(repos=[
            Repo(
                name="acme/widgets", github="acme/widgets",
                board_doctor=BoardDoctorRepoConfig(auto_close_already_done=True),
            ),
        ], machines=[])
        row = _row("acme/widgets#65", queue_diagnose.CAUSE_PREMISE_REFUSAL)

        assert _already_done_premise_candidates([row], config=config) == [
            ("acme/widgets", 65),
        ]

    def test_not_opted_in_repo_is_never_a_candidate(self) -> None:
        config = Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])
        row = _row("acme/widgets#65", queue_diagnose.CAUSE_PREMISE_REFUSAL)

        assert _already_done_premise_candidates([row], config=config) == []

    def test_a_different_cause_is_never_a_candidate(self) -> None:
        config = Config(repos=[
            Repo(
                name="acme/widgets", github="acme/widgets",
                board_doctor=BoardDoctorRepoConfig(auto_close_already_done=True),
            ),
        ], machines=[])
        row = _row("acme/widgets#65", queue_diagnose.CAUSE_NEEDS_DECOMPOSITION)

        assert _already_done_premise_candidates([row], config=config) == []

    def test_a_merge_queue_row_is_never_a_candidate(self) -> None:
        config = Config(repos=[
            Repo(
                name="acme/widgets", github="acme/widgets",
                board_doctor=BoardDoctorRepoConfig(auto_close_already_done=True),
            ),
        ], machines=[])
        row = _row(
            "acme/widgets#65", queue_diagnose.CAUSE_PREMISE_REFUSAL, queue="merge-queue",
        )

        assert _already_done_premise_candidates([row], config=config) == []


class TestVerifyAlreadyDonePremise:
    """#4261: coord.board_doctor.verify_already_done_premise -- always
    independently re-runs the suite via the confirm seam (default
    coord.confirm_test.confirm_branch) rather than trusting the worker's
    own claim; never acts on an unconfirmed premise."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])

    def test_a_confirmed_result_reports_the_sha_and_command(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        captured: dict = {}

        def _confirm(repo_name, branch, config, *, runner=None):
            captured["repo_name"] = repo_name
            captured["branch"] = branch
            return SimpleNamespace(confirmed=True, command="pytest", reason="")

        monkeypatch.setattr(
            "coord.github_ops.get_branch_sha", lambda repo, branch: "deadbeef1234",
        )

        result = board_doctor_mod.verify_already_done_premise(
            "acme/widgets", 65, config=self._config(), confirm=_confirm,
        )

        assert result.confirmed is True
        assert result.commit_sha == "deadbeef1234"
        assert "pytest" in result.detail
        assert "origin/main" in result.detail
        assert captured == {"repo_name": "acme/widgets", "branch": "main"}

    def test_names_acceptance_targets_in_the_detail(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        def _confirm(repo_name, branch, config, *, runner=None):
            return SimpleNamespace(confirmed=True, command="pytest", reason="")

        monkeypatch.setattr(
            "coord.github_ops.get_branch_sha", lambda repo, branch: "",
        )

        result = board_doctor_mod.verify_already_done_premise(
            "acme/widgets", 65, config=self._config(),
            issue_body="## Acceptance\n- `tests/test_x.py`\n",
            confirm=_confirm,
        )

        assert result.confirmed is True
        assert "tests/test_x.py" in result.detail

    def test_an_unconfirmed_result_is_never_treated_as_a_pass(self) -> None:
        import coord.board_doctor as board_doctor_mod

        def _confirm(repo_name, branch, config, *, runner=None):
            return SimpleNamespace(
                confirmed=False, command="pytest", reason="2 tests failed",
            )

        result = board_doctor_mod.verify_already_done_premise(
            "acme/widgets", 65, config=self._config(), confirm=_confirm,
        )

        assert result.confirmed is False
        assert "2 tests failed" in result.detail

    def test_the_runner_seam_augments_confirm_branchs_own_resolved_command(
        self,
    ) -> None:
        """The wrapped runner must run the command *confirm_branch* itself
        resolved (``ci_command`` precedence included) plus acceptance
        targets -- never a second, independently re-derived command."""
        import coord.board_doctor as board_doctor_mod

        seen_commands: list[str] = []

        def _confirm(repo_name, branch, config, *, runner=None):
            result = runner("pytest tests/", "/tmp/doesnotmatter", 60)
            seen_commands.append("recorded")
            return SimpleNamespace(confirmed=result.returncode == 0, command="pytest tests/", reason="")

        def _fake_shell_runner(command, cwd, timeout):
            seen_commands.append(command)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch("coord.revalidate._shell_runner", _fake_shell_runner):
            result = board_doctor_mod.verify_already_done_premise(
                "acme/widgets", 65, config=self._config(),
                issue_body="## Acceptance\n- `tests/test_x.py`\n",
                confirm=_confirm,
            )

        assert result.confirmed is True
        assert seen_commands[0] == "pytest tests/ tests/test_x.py"


class TestRunAlreadyDoneVerifySweep:
    """#4261's own acceptance bullets, at the sweep level: an already-done
    refusal in an opted-in repo with a passing verification closes +
    dequeues + audits; a failing verification or missing evidence keeps
    today's alert; a non-opted-in repo is untouched; dry run reports
    would-close."""

    @staticmethod
    def _config(*, opted_in: bool = True) -> Config:
        return Config(repos=[
            Repo(
                name="acme/widgets", github="acme/widgets",
                board_doctor=BoardDoctorRepoConfig(auto_close_already_done=opted_in),
            ),
        ], machines=[])

    @staticmethod
    def _row() -> StuckRow:
        return _row("acme/widgets#65", queue_diagnose.CAUSE_PREMISE_REFUSAL)

    def test_already_done_plus_passing_verification_closes_dequeues_and_audits(
        self,
    ) -> None:
        closed: list[tuple] = []
        removed: list[tuple] = []
        recorded: list[dict] = []

        results = run_already_done_verify_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: ("already_done", "shipped in #63; tests pass"),
            verifier=lambda repo, issue, body: AlreadyDoneVerification(
                True, "ran `pytest` at origin/main (abc123) and it passed", "abc123",
            ),
            closer=lambda repo, issue, comment: closed.append((repo, issue, comment)),
            remover=lambda repo, issue: (removed.append((repo, issue)), True)[1],
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "acme/widgets", "issue": 65, "action": "closed",
            "detail": (
                "acme/widgets#65: already-done premise refusal verified — "
                "ran `pytest` at origin/main (abc123) and it passed"
            ),
            "removed": True,
        }]
        assert len(closed) == 1
        assert closed[0][:2] == ("acme/widgets", 65)
        assert "shipped in #63; tests pass" in closed[0][2]
        assert removed == [("acme/widgets", 65)]
        assert len(recorded) == 1
        assert recorded[0]["action"] == ACTION_ALREADY_DONE_VERIFIED_CLOSED
        assert recorded[0]["cause"] == queue_diagnose.CAUSE_PREMISE_REFUSAL
        assert recorded[0]["key"] == "acme/widgets#65"
        assert recorded[0]["removed"] is True

    def test_a_failing_verification_alerts_and_never_closes(self) -> None:
        closed: list[tuple] = []
        removed: list[tuple] = []
        recorded: list[dict] = []

        results = run_already_done_verify_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: ("already_done", "shipped in #63"),
            verifier=lambda repo, issue, body: AlreadyDoneVerification(
                False, "2 tests failed at origin/main",
            ),
            closer=lambda repo, issue, comment: closed.append((repo, issue)),
            remover=lambda repo, issue: removed.append((repo, issue)),
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "acme/widgets", "issue": 65, "action": "verify-failed",
            "detail": "2 tests failed at origin/main",
        }]
        assert closed == []
        assert removed == []
        assert recorded == []

    def test_a_missing_prerequisite_is_never_acted_on(self) -> None:
        verifier_calls: list[tuple] = []

        results = run_already_done_verify_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: ("premise", "the dependency is not landed yet"),
            verifier=lambda repo, issue, body: verifier_calls.append((repo, issue)) or (
                AlreadyDoneVerification(True, "ran and passed", "abc123")
            ),
        )

        assert results == []
        assert verifier_calls == []

    def test_no_evidence_at_all_is_never_acted_on(self) -> None:
        results = run_already_done_verify_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: (None, ""),
        )

        assert results == []

    def test_a_repo_that_is_not_opted_in_is_never_acted_on(self) -> None:
        verifier_calls: list[tuple] = []

        results = run_already_done_verify_sweep(
            [self._row()], config=self._config(opted_in=False), dry_run=False,
            evidence_fetcher=lambda repo, issue: ("already_done", "shipped in #63"),
            verifier=lambda repo, issue, body: verifier_calls.append((repo, issue)) or (
                AlreadyDoneVerification(True, "ran and passed", "abc123")
            ),
        )

        assert results == []
        assert verifier_calls == []

    def test_dry_run_reports_would_close_and_mutates_nothing(self) -> None:
        closed: list[tuple] = []
        removed: list[tuple] = []
        recorded: list[dict] = []

        results = run_already_done_verify_sweep(
            [self._row()], config=self._config(), dry_run=True,
            evidence_fetcher=lambda repo, issue: ("already_done", "shipped in #63"),
            verifier=lambda repo, issue, body: AlreadyDoneVerification(
                True, "ran `pytest` at origin/main and it passed", "abc123",
            ),
            closer=lambda repo, issue, comment: closed.append((repo, issue)),
            remover=lambda repo, issue: removed.append((repo, issue)),
            record=lambda entry: recorded.append(entry),
        )

        assert len(results) == 1
        assert results[0]["action"] == "would-close"
        assert closed == []
        assert removed == []
        assert recorded == []

    def test_a_failed_close_is_reported_and_never_dequeues(self) -> None:
        removed: list[tuple] = []

        def _closer(repo, issue, comment):
            raise RuntimeError("gh issue close failed")

        results = run_already_done_verify_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: ("already_done", "shipped in #63"),
            verifier=lambda repo, issue, body: AlreadyDoneVerification(
                True, "ran and passed", "abc123",
            ),
            closer=_closer,
            remover=lambda repo, issue: removed.append((repo, issue)),
        )

        assert results == [{
            "repo": "acme/widgets", "issue": 65, "action": "close-failed",
            "detail": "gh issue close failed",
        }]
        assert removed == []

    def test_the_default_remover_dequeues_as_an_automated_self_heal(
        self, monkeypatch,
    ) -> None:
        """The default remover must pass `operator=False` to `coord.state.
        dequeue_drive_queue` -- it records an automated sweep's own self-
        heal, not a human operator's decision, which is what the stranded-
        prereq guard reads back."""
        dequeue_calls: list[tuple] = []

        def _fake_dequeue(repo_name, issue_number, *, operator=True):
            dequeue_calls.append((repo_name, issue_number, operator))
            return {"removed": True}

        monkeypatch.setattr("coord.state.dequeue_drive_queue", _fake_dequeue)
        monkeypatch.setattr(
            "coord.github_ops.close_issue", lambda *a, **k: None,
        )
        monkeypatch.setattr(
            "coord.github_ops.get_issue", lambda *a, **k: {},
        )
        recorded: list[dict] = []

        results = run_already_done_verify_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: ("already_done", "shipped in #63"),
            verifier=lambda repo, issue, body: AlreadyDoneVerification(
                True, "ran and passed", "abc123",
            ),
            record=lambda entry: recorded.append(entry),
        )

        assert dequeue_calls == [("acme/widgets", 65, False)]
        assert results[0]["action"] == "closed"
        assert results[0]["removed"] is True
        assert recorded[0]["removed"] is True


class TestRunSweepAlreadyDoneIntegration:
    """#4261: coord.board_doctor.run_sweep withdraws a row this round's
    already-done verify sweep actually closed from the ordinary alert
    path -- the same "withdraw only what this round confirmed" rule
    run_base_sync_fix_ceiling_sweep's own wiring follows -- and leaves
    every other premise-refusal row (verification failed, no evidence,
    not opted in) exactly on today's alert tier."""

    @staticmethod
    def _config(*, opted_in: bool = True) -> Config:
        return Config(repos=[
            Repo(
                name="acme/widgets", github="acme/widgets",
                board_doctor=BoardDoctorRepoConfig(auto_close_already_done=opted_in),
            ),
        ], machines=[])

    def test_a_closed_row_never_reaches_the_alert_dispatcher(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        row = _row("acme/widgets#65", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )
        alerted: list[StuckRow] = []

        report = board_doctor_mod.run_sweep(
            config=self._config(),
            alert_dispatcher=lambda r: alerted.append(r) or True,
            already_done_verify_sweep=lambda rows, **kw: [
                {"repo": "acme/widgets", "issue": 65, "action": "closed", "detail": "closed"},
            ],
            duplicate_verify_sweep=lambda rows, **kw: [],
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert alerted == []
        assert report.already_done_verify == [
            {"repo": "acme/widgets", "issue": 65, "action": "closed", "detail": "closed"},
        ]

    def test_a_verify_failed_row_still_reaches_the_alert_dispatcher(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        row = _row("acme/widgets#66", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )
        alerted: list[StuckRow] = []

        report = board_doctor_mod.run_sweep(
            config=self._config(),
            alert_dispatcher=lambda r: alerted.append(r) or True,
            already_done_verify_sweep=lambda rows, **kw: [
                {"repo": "acme/widgets", "issue": 66, "action": "verify-failed", "detail": "failed"},
            ],
            duplicate_verify_sweep=lambda rows, **kw: [],
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert [r.key for r in alerted] == ["acme/widgets#66"]
        assert report.already_done_verify == [
            {"repo": "acme/widgets", "issue": 66, "action": "verify-failed", "detail": "failed"},
        ]

    def test_dry_run_still_reports_would_close_through_the_real_sweep(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        row = _row("acme/widgets#67", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )

        report = board_doctor_mod.run_sweep(
            config=self._config(), dry_run=True,
            already_done_verify_sweep=lambda rows, **kw: [
                {"repo": "acme/widgets", "issue": 67, "action": "would-close", "detail": "would close"},
            ],
            duplicate_verify_sweep=lambda rows, **kw: [],
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert report.already_done_verify == [
            {"repo": "acme/widgets", "issue": 67, "action": "would-close", "detail": "would close"},
        ]


class TestDuplicateCitationEvidence:
    """#4482: coord.board_doctor.duplicate_citation_evidence -- reads the
    SAME worker note already_done_premise_evidence reads, and hands it to
    coord.worker_events.extract_duplicate_citation rather than a second,
    independently-maintained guess."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])

    def test_a_duplicate_citing_note_extracts_sha_and_issue(self) -> None:
        from coord.comments import format_refused_premise
        from coord.worker_events import DuplicateCitation

        body = format_refused_premise(
            assignment_id="a1", machine_name="laptop", repo_name="acme/widgets",
            issue_number=65,
            reason=(
                "This is a duplicate of #3647, already merged as `8413a672c`, "
                "with the same rect behaviour."
            ),
        )
        with patch("coord.github_ops.get_issue_comments", return_value=[{"body": body}]):
            citation, note = duplicate_citation_evidence(
                "acme/widgets", 65, config=self._config(),
            )

        assert citation == DuplicateCitation(sha="8413a672c", issue_number=3647)
        assert "duplicate of #3647" in note

    def test_a_missing_prerequisite_note_is_no_citation(self) -> None:
        from coord.comments import format_refused_premise

        body = format_refused_premise(
            assignment_id="a2", machine_name="laptop", repo_name="acme/widgets",
            issue_number=66,
            reason="The prerequisite does not exist yet on main.",
        )
        with patch("coord.github_ops.get_issue_comments", return_value=[{"body": body}]):
            citation, note = duplicate_citation_evidence(
                "acme/widgets", 66, config=self._config(),
            )

        assert citation is None
        assert "prerequisite" in note

    def test_no_refused_premise_comment_is_no_evidence(self) -> None:
        with patch("coord.github_ops.get_issue_comments", return_value=[]):
            citation, note = duplicate_citation_evidence(
                "acme/widgets", 67, config=self._config(),
            )

        assert citation is None
        assert note == ""

    def test_citing_the_note_s_own_issue_number_excludes_the_issue_citation(self) -> None:
        """#4482 review: a note's `#N` happening to equal the issue IT is
        on proves nothing about a duplicate elsewhere."""
        from coord.comments import format_refused_premise
        from coord.worker_events import DuplicateCitation

        body = format_refused_premise(
            assignment_id="a3", machine_name="laptop", repo_name="acme/widgets",
            issue_number=65,
            reason="This is a duplicate of #65, already merged as `8413a672c`.",
        )
        with patch("coord.github_ops.get_issue_comments", return_value=[{"body": body}]):
            citation, _note = duplicate_citation_evidence(
                "acme/widgets", 65, config=self._config(),
            )

        assert citation == DuplicateCitation(sha="8413a672c", issue_number=None)


class TestVerifyDuplicateCitation:
    """#4482: coord.board_doctor.verify_duplicate_citation -- always
    independently re-checks the cited SHA/issue against real git/GitHub
    state rather than trusting the worker's own claim."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])

    def test_a_reachable_sha_confirms(self) -> None:
        from coord.worker_events import DuplicateCitation

        with patch(
            "coord.github_ops.is_commit_reachable_from_branch", return_value=True,
        ) as mock_reachable:
            result = verify_duplicate_citation(
                "acme/widgets", 65,
                DuplicateCitation(sha="8413a672c", issue_number=3647),
                config=self._config(),
            )

        assert result.confirmed is True
        assert result.commit_sha == "8413a672c"
        assert "8413a672c" in result.detail
        mock_reachable.assert_called_once_with("acme/widgets", "main", "8413a672c")

    def test_an_unreachable_sha_falls_back_to_the_issue_check(self) -> None:
        from coord.worker_events import DuplicateCitation

        with patch(
            "coord.github_ops.is_commit_reachable_from_branch", return_value=False,
        ), patch(
            "coord.github_ops.issue_closed_by_merged_pr", return_value="deadbeef1234",
        ):
            result = verify_duplicate_citation(
                "acme/widgets", 65,
                DuplicateCitation(sha="8413a672c", issue_number=3647),
                config=self._config(),
            )

        assert result.confirmed is True
        assert result.commit_sha == "deadbeef1234"

    def test_issue_only_citation_checks_closed_by_merged_pr(self) -> None:
        from coord.worker_events import DuplicateCitation

        with patch(
            "coord.github_ops.issue_closed_by_merged_pr", return_value="deadbeef1234",
        ) as mock_closed:
            result = verify_duplicate_citation(
                "acme/widgets", 65,
                DuplicateCitation(sha="", issue_number=3647),
                config=self._config(),
            )

        assert result.confirmed is True
        mock_closed.assert_called_once_with("acme/widgets", 3647)

    def test_neither_check_confirming_fails_closed(self) -> None:
        from coord.worker_events import DuplicateCitation

        with patch(
            "coord.github_ops.is_commit_reachable_from_branch", return_value=False,
        ), patch(
            "coord.github_ops.issue_closed_by_merged_pr", return_value=None,
        ):
            result = verify_duplicate_citation(
                "acme/widgets", 65,
                DuplicateCitation(sha="8413a672c", issue_number=3647),
                config=self._config(),
            )

        assert result.confirmed is False

    def test_an_unconfirmed_sha_reachability_is_never_treated_as_a_pass(self) -> None:
        """`is_commit_reachable_from_branch` returning `None` ("couldn't
        tell") must not read as either a pass OR skip the issue fallback."""
        from coord.worker_events import DuplicateCitation

        with patch(
            "coord.github_ops.is_commit_reachable_from_branch", return_value=None,
        ), patch(
            "coord.github_ops.issue_closed_by_merged_pr", return_value="deadbeef1234",
        ):
            result = verify_duplicate_citation(
                "acme/widgets", 65,
                DuplicateCitation(sha="8413a672c", issue_number=3647),
                config=self._config(),
            )

        assert result.confirmed is True
        assert result.commit_sha == "deadbeef1234"

    def test_a_cited_sha_that_is_just_the_branch_tip_proves_nothing(self) -> None:
        """#4482 review: a note that merely quotes the base-tip SHA the
        worker happened to run on (always trivially "reachable from
        itself") must not confirm — it falls through to the issue check,
        and fails closed when that is absent too."""
        from coord.worker_events import DuplicateCitation

        with patch(
            "coord.github_ops.get_branch_sha", return_value="b58b11dc73a1" + "0" * 28,
        ), patch(
            "coord.github_ops.is_commit_reachable_from_branch",
        ) as mock_reachable:
            result = verify_duplicate_citation(
                "acme/widgets", 65,
                DuplicateCitation(sha="b58b11dc73a1", issue_number=None),
                config=self._config(),
            )

        mock_reachable.assert_not_called()
        assert result.confirmed is False
        assert "own current tip" in result.detail

    def test_a_cited_sha_that_differs_from_the_branch_tip_still_checks_reachability(
        self,
    ) -> None:
        from coord.worker_events import DuplicateCitation

        with patch(
            "coord.github_ops.get_branch_sha", return_value="deadbeef" + "0" * 32,
        ), patch(
            "coord.github_ops.is_commit_reachable_from_branch", return_value=True,
        ) as mock_reachable:
            result = verify_duplicate_citation(
                "acme/widgets", 65,
                DuplicateCitation(sha="8413a672c", issue_number=None),
                config=self._config(),
            )

        mock_reachable.assert_called_once_with("acme/widgets", "main", "8413a672c")
        assert result.confirmed is True


class TestRunDuplicateVerifySweep:
    """#4482's own acceptance bullets, at the sweep level: a duplicate
    citation in an opted-in repo with a confirmed verification closes +
    dequeues + audits as 'not planned'; a failing verification or missing
    citation keeps today's alert; a key already closed by the #4261
    already-done sweep this round is never re-verified."""

    @staticmethod
    def _config(*, opted_in: bool = True) -> Config:
        return Config(repos=[
            Repo(
                name="acme/widgets", github="acme/widgets",
                board_doctor=BoardDoctorRepoConfig(auto_close_already_done=opted_in),
            ),
        ], machines=[])

    @staticmethod
    def _row() -> StuckRow:
        return _row("acme/widgets#65", queue_diagnose.CAUSE_PREMISE_REFUSAL)

    def test_confirmed_citation_closes_not_planned_dequeues_and_audits(self) -> None:
        from coord.worker_events import DuplicateCitation

        closed: list[tuple] = []
        removed: list[tuple] = []
        recorded: list[dict] = []

        results = run_duplicate_verify_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: (
                DuplicateCitation(sha="8413a672c", issue_number=3647),
                "duplicate of #3647, already merged as `8413a672c`",
            ),
            verifier=lambda repo, issue, citation: AlreadyDoneVerification(
                True, "commit `8413a672c` is reachable from `origin/main`", "8413a672c",
            ),
            closer=lambda repo, issue, comment: closed.append((repo, issue, comment)),
            remover=lambda repo, issue: (removed.append((repo, issue)), True)[1],
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "acme/widgets", "issue": 65,
            "action": "closed",
            "detail": (
                "acme/widgets#65: duplicate premise refusal verified — "
                "commit `8413a672c` is reachable from `origin/main`"
            ),
            "removed": True,
        }]
        assert len(closed) == 1
        assert closed[0][:2] == ("acme/widgets", 65)
        assert "duplicate of #3647" in closed[0][2]
        assert removed == [("acme/widgets", 65)]
        assert len(recorded) == 1
        assert recorded[0]["action"] == ACTION_DUPLICATE_VERIFIED_CLOSED
        assert recorded[0]["cause"] == queue_diagnose.CAUSE_PREMISE_REFUSAL

    def test_a_failing_verification_alerts_and_never_closes(self) -> None:
        from coord.worker_events import DuplicateCitation

        closed: list[tuple] = []

        results = run_duplicate_verify_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: (
                DuplicateCitation(sha="8413a672c", issue_number=None),
                "already merged as `8413a672c`",
            ),
            verifier=lambda repo, issue, citation: AlreadyDoneVerification(
                False, "commit `8413a672c` is not confirmed reachable",
            ),
            closer=lambda repo, issue, comment: closed.append((repo, issue)),
        )

        assert results == [{
            "repo": "acme/widgets", "issue": 65, "action": "verify-failed",
            "detail": "commit `8413a672c` is not confirmed reachable",
        }]
        assert closed == []

    def test_no_citation_is_never_acted_on(self) -> None:
        verifier_calls: list[tuple] = []

        results = run_duplicate_verify_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: (None, "the dependency is not landed yet"),
            verifier=lambda repo, issue, citation: verifier_calls.append((repo, issue)),
        )

        assert results == []
        assert verifier_calls == []

    def test_a_repo_that_is_not_opted_in_is_never_acted_on(self) -> None:
        from coord.worker_events import DuplicateCitation

        verifier_calls: list[tuple] = []

        results = run_duplicate_verify_sweep(
            [self._row()], config=self._config(opted_in=False), dry_run=False,
            evidence_fetcher=lambda repo, issue: (
                DuplicateCitation(sha="8413a672c", issue_number=None), "already merged",
            ),
            verifier=lambda repo, issue, citation: verifier_calls.append((repo, issue)),
        )

        assert results == []
        assert verifier_calls == []

    def test_an_excluded_key_is_never_re_verified(self) -> None:
        """A key THIS round's already-done sweep already closed must never
        be re-read/re-verified by the duplicate sweep."""
        from coord.worker_events import DuplicateCitation

        evidence_calls: list[tuple] = []

        results = run_duplicate_verify_sweep(
            [self._row()], config=self._config(), dry_run=False,
            exclude=frozenset({("acme/widgets", 65)}),
            evidence_fetcher=lambda repo, issue: evidence_calls.append((repo, issue)) or (
                DuplicateCitation(sha="8413a672c", issue_number=None), "already merged"
            ),
        )

        assert results == []
        assert evidence_calls == []

    def test_dry_run_reports_would_close_and_mutates_nothing(self) -> None:
        from coord.worker_events import DuplicateCitation

        closed: list[tuple] = []
        removed: list[tuple] = []
        recorded: list[dict] = []

        results = run_duplicate_verify_sweep(
            [self._row()], config=self._config(), dry_run=True,
            evidence_fetcher=lambda repo, issue: (
                DuplicateCitation(sha="8413a672c", issue_number=None), "already merged",
            ),
            verifier=lambda repo, issue, citation: AlreadyDoneVerification(
                True, "commit reachable", "8413a672c",
            ),
            closer=lambda repo, issue, comment: closed.append((repo, issue)),
            remover=lambda repo, issue: removed.append((repo, issue)),
            record=lambda entry: recorded.append(entry),
        )

        assert len(results) == 1
        assert results[0]["action"] == "would-close"
        assert closed == []
        assert removed == []
        assert recorded == []

    def test_the_default_closer_passes_the_not_planned_reason(self) -> None:
        from coord.worker_events import DuplicateCitation

        close_calls: list[dict] = []

        def _fake_close_issue(repo, issue_number, *, comment=None, reason=None, force=False):
            close_calls.append({"repo": repo, "issue": issue_number, "reason": reason})

        with patch("coord.github_ops.close_issue", side_effect=_fake_close_issue), \
             patch("coord.state.dequeue_drive_queue", return_value={"removed": True}):
            results = run_duplicate_verify_sweep(
                [self._row()], config=self._config(), dry_run=False,
                evidence_fetcher=lambda repo, issue: (
                    DuplicateCitation(sha="8413a672c", issue_number=None), "already merged",
                ),
                verifier=lambda repo, issue, citation: AlreadyDoneVerification(
                    True, "commit reachable", "8413a672c",
                ),
            )

        assert results[0]["action"] == "closed"
        assert close_calls == [{"repo": "acme/widgets", "issue": 65, "reason": "not_planned"}]

    def test_the_default_remover_dequeues_as_an_automated_self_heal(self) -> None:
        from coord.worker_events import DuplicateCitation

        dequeue_calls: list[tuple] = []

        def _fake_dequeue(repo_name, issue_number, *, operator=True):
            dequeue_calls.append((repo_name, issue_number, operator))
            return {"removed": True}

        with patch("coord.state.dequeue_drive_queue", side_effect=_fake_dequeue), \
             patch("coord.github_ops.close_issue", return_value=None), \
             patch("coord.github_ops.get_issue", return_value={}):
            results = run_duplicate_verify_sweep(
                [self._row()], config=self._config(), dry_run=False,
                evidence_fetcher=lambda repo, issue: (
                    DuplicateCitation(sha="8413a672c", issue_number=None), "already merged",
                ),
                verifier=lambda repo, issue, citation: AlreadyDoneVerification(
                    True, "commit reachable", "8413a672c",
                ),
            )

        assert dequeue_calls == [("acme/widgets", 65, False)]
        assert results[0]["action"] == "closed"


class TestRunSweepDuplicateIntegration:
    """#4482: coord.board_doctor.run_sweep withdraws a row THIS round's
    duplicate verify sweep actually closed from the ordinary alert path,
    the same way #4261's already-done sweep's own closed keys already do
    -- and the two sweeps' closed keys union so a row closed by either
    lane is dropped."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[
            Repo(
                name="acme/widgets", github="acme/widgets",
                board_doctor=BoardDoctorRepoConfig(auto_close_already_done=True),
            ),
        ], machines=[])

    def test_a_row_closed_by_the_duplicate_sweep_never_reaches_the_alert_dispatcher(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        row = _row("acme/widgets#65", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )
        alerted: list[StuckRow] = []

        report = board_doctor_mod.run_sweep(
            config=self._config(),
            alert_dispatcher=lambda r: alerted.append(r) or True,
            already_done_verify_sweep=lambda rows, **kw: [],
            duplicate_verify_sweep=lambda rows, **kw: [
                {"repo": "acme/widgets", "issue": 65, "action": "closed", "detail": "closed"},
            ],
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert alerted == []
        assert report.duplicate_verify == [
            {"repo": "acme/widgets", "issue": 65, "action": "closed", "detail": "closed"},
        ]

    def test_the_already_done_sweeps_own_closed_keys_are_passed_as_exclude(
        self, monkeypatch,
    ) -> None:
        """The duplicate sweep must never re-verify a key the already-done
        sweep already confirmed and closed THIS round."""
        import coord.board_doctor as board_doctor_mod

        row = _row("acme/widgets#65", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )
        seen_excludes: list[frozenset] = []

        def _fake_duplicate_sweep(rows, *, config, dry_run, exclude):
            seen_excludes.append(exclude)
            return []

        board_doctor_mod.run_sweep(
            config=self._config(),
            already_done_verify_sweep=lambda rows, **kw: [
                {"repo": "acme/widgets", "issue": 65, "action": "closed", "detail": "closed"},
            ],
            duplicate_verify_sweep=_fake_duplicate_sweep,
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert seen_excludes == [frozenset({("acme/widgets", 65)})]


# ── #4507: clear a premise-refusal park that predates its re-scope ─────────


class TestEpisodeStuckRowDropsLiveWaitingOrRunning:
    """#4507: `_episode_stuck_row` must not rebuild `CAUSE_PREMISE_REFUSAL`
    (or any other settled episode) from a stale stored diagnosis once the
    live drive-queue row has moved to `STATE_WAITING`/`STATE_RUNNING` --
    the two states a `clear-refusal` + `remove`+`add` cycle actually
    produces. `STATE_DONE`/`STATE_MERGED_PARTIAL` were already covered."""

    @staticmethod
    def _episode(key: str) -> dict:
        return {
            "key": key,
            "state": STATE_PARKED,
            "diagnosed_cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
            "diagnosis_confidence": queue_diagnose.CONFIDENCE_HIGH,
            "diagnosis_evidence": ("last_reason: premise-refusal park",),
            "resolved": False,
            "diagnoses": 1,
        }

    def test_a_waiting_live_row_suppresses_the_stale_episode(self) -> None:
        key = "quadraui#3997"
        entries_by_key = {key: QueueEntry(repo="quadraui", issue=3997, state=STATE_WAITING)}
        assert _episode_stuck_row(self._episode(key), entries_by_key=entries_by_key) is None

    def test_a_running_live_row_suppresses_the_stale_episode(self) -> None:
        key = "quadraui#3997"
        entries_by_key = {key: QueueEntry(repo="quadraui", issue=3997, state=STATE_RUNNING)}
        assert _episode_stuck_row(self._episode(key), entries_by_key=entries_by_key) is None

    def test_a_still_parked_live_row_still_rebuilds_the_episode(self) -> None:
        """A row genuinely still parked (not yet cleared) keeps getting its
        stored cause rebuilt -- this guard must only suppress the two
        LIVE states a clear actually produces, never the parked state
        itself."""
        key = "quadraui#3997"
        entries_by_key = {key: QueueEntry(repo="quadraui", issue=3997, state=STATE_PARKED)}
        row = _episode_stuck_row(self._episode(key), entries_by_key=entries_by_key)
        assert row is not None
        assert row.cause == queue_diagnose.CAUSE_PREMISE_REFUSAL

    def test_no_live_entries_map_still_rebuilds_the_episode(self) -> None:
        """`entries_by_key=None` (the default) skips this check entirely --
        a caller with no live rows on hand never crashes."""
        row = _episode_stuck_row(self._episode("quadraui#3997"))
        assert row is not None


class TestRescopeClearEvidence:
    """#4507: `rescope_clear_evidence` -- the timestamp comparison between
    a #3164/#3931 refusal's own `finished_at` and the issue's own latest
    title/body edit (`coord.github_ops.get_issue_edit_timestamps` --
    GraphQL `lastEditedAt` and `RenamedTitleEvent`, deliberately never
    REST `updatedAt`: that field also bumps on a comment, which would
    make the coordinator's own post-refusal comment read as a re-scope)."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="quadraui", github="JDonaghy/quadraui")], machines=[])

    @staticmethod
    def _board(*, status: str = "refused_premise", finished_at: float = 1000.0) -> Board:
        return Board(completed=[
            Assignment(
                machine_name="m1", repo_name="quadraui", issue_number=3997,
                issue_title="x", status=status, type="work",
                assignment_id="a-3997", finished_at=finished_at, dispatched_at=900.0,
            ),
        ])

    def test_a_refusal_older_than_the_issue_body_edit_reads_stale(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.github_ops.get_issue_edit_timestamps",
            lambda *a, **k: {"bodyEditedAt": "2026-07-02T18:28:00Z", "titleEditedAt": None},
        )
        evidence = rescope_clear_evidence(
            "quadraui", 3997, config=self._config(),
            board=self._board(finished_at=1000.0),
        )
        assert evidence.stale is True
        assert evidence.assignment_id == "a-3997"
        assert "re-scope" in evidence.reason

    def test_a_refusal_older_than_the_issue_title_edit_reads_stale(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.github_ops.get_issue_edit_timestamps",
            lambda *a, **k: {"bodyEditedAt": None, "titleEditedAt": "2026-07-02T18:28:00Z"},
        )
        evidence = rescope_clear_evidence(
            "quadraui", 3997, config=self._config(),
            board=self._board(finished_at=1000.0),
        )
        assert evidence.stale is True

    def test_a_refusal_that_still_postdates_the_edit_is_not_stale(self, monkeypatch) -> None:
        # The issue's own last edit resolves to an epoch time BEFORE the
        # refusal's own `finished_at` (1000.0) -- the refusal still
        # describes the issue as it stands.
        monkeypatch.setattr(
            "coord.github_ops.get_issue_edit_timestamps",
            lambda *a, **k: {
                "bodyEditedAt": "1970-01-01T00:00:00Z", "titleEditedAt": None,
            },
        )
        evidence = rescope_clear_evidence(
            "quadraui", 3997, config=self._config(), board=self._board(finished_at=1000.0),
        )
        assert evidence.stale is False
        assert "postdates" in evidence.detail

    def test_a_post_refusal_comment_is_not_an_edit_and_is_not_stale(self, monkeypatch) -> None:
        # #4507 review: the coordinator's own `post_refused_premise`/
        # `post_needs_decomposition` comment lands on GitHub strictly
        # AFTER the refusal (bumping REST `updatedAt`), but is neither a
        # body edit nor a title rename -- `get_issue_edit_timestamps`
        # reports no edit at all, so this must read `stale=False`, not
        # `True`. This is the #4507 review's regression case: a refusal at
        # T0, a coordinator comment at T1 > T0, no title/body edit.
        monkeypatch.setattr(
            "coord.github_ops.get_issue_edit_timestamps",
            lambda *a, **k: {"bodyEditedAt": None, "titleEditedAt": None},
        )
        evidence = rescope_clear_evidence(
            "quadraui", 3997, config=self._config(), board=self._board(finished_at=1000.0),
        )
        assert evidence.stale is False

    def test_no_refusal_assignment_is_not_stale(self, monkeypatch) -> None:
        evidence = rescope_clear_evidence(
            "quadraui", 3997, config=self._config(), board=Board(),
        )
        assert evidence.stale is False

    def test_a_non_refusal_status_is_not_stale(self, monkeypatch) -> None:
        evidence = rescope_clear_evidence(
            "quadraui", 3997, config=self._config(),
            board=self._board(status="done"),
        )
        assert evidence.stale is False

    def test_an_unreadable_issue_edit_time_is_not_stale(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.github_ops.get_issue_edit_timestamps",
            lambda *a, **k: {"bodyEditedAt": None, "titleEditedAt": None},
        )
        evidence = rescope_clear_evidence(
            "quadraui", 3997, config=self._config(), board=self._board(),
        )
        assert evidence.stale is False

    def test_a_github_read_failure_is_not_stale(self, monkeypatch) -> None:
        def _raise(*a, **k):
            raise RuntimeError("gh unreachable")

        monkeypatch.setattr("coord.github_ops.get_issue_edit_timestamps", _raise)
        evidence = rescope_clear_evidence(
            "quadraui", 3997, config=self._config(), board=self._board(),
        )
        assert evidence.stale is False


class TestRunRescopeClearSweep:
    """#4507's own acceptance bullet, at the sweep level: a replay of
    quadraui#3997's state (refusal at T0, issue edited at T1 > T0, row
    parked) clears the refusal and requeues, with no alert produced."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="quadraui", github="JDonaghy/quadraui")], machines=[])

    @staticmethod
    def _row() -> StuckRow:
        return _row("quadraui#3997", queue_diagnose.CAUSE_PREMISE_REFUSAL)

    def test_a_stale_refusal_is_cleared_and_requeued(self) -> None:
        cleared: list[tuple] = []
        requeued: list[tuple] = []
        recorded: list[dict] = []

        results = run_rescope_clear_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: RescopeClearEvidence(
                True, "quadraui#3997: stale", assignment_id="a-3997",
                reason="refusal at T0 predates edit at T1",
            ),
            clearer=lambda assignment_id, reason: cleared.append((assignment_id, reason)),
            requeuer=lambda repo, issue: (
                requeued.append((repo, issue)) or {"requeued": True}
            ),
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "quadraui", "issue": 3997, "action": "requeued",
            "detail": "quadraui#3997: stale",
        }]
        assert cleared == [("a-3997", "refusal at T0 predates edit at T1")]
        assert requeued == [("quadraui", 3997)]
        assert len(recorded) == 1
        assert recorded[0]["action"] == ACTION_RESCOPE_REQUEUED
        assert recorded[0]["cause"] == queue_diagnose.CAUSE_PREMISE_REFUSAL
        assert recorded[0]["key"] == "quadraui#3997"
        assert recorded[0]["tier"] == TIER_AUTO

    def test_a_confirmed_requeue_closes_the_block_log_episode(self, tmp_path) -> None:
        """#4507 requirement 2: closing the `block_log` episode here is
        what keeps a LATER read of that log (`coord drive-queue block-log`)
        from showing this stall as open forever -- exercised through the
        REAL default `block_log_record` (this module's own autouse
        `_isolated_block_log` fixture points `COORD_BLOCK_LOG` at this
        same `tmp_path`), not an injected fake."""
        results = run_rescope_clear_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: RescopeClearEvidence(
                True, "quadraui#3997: stale", assignment_id="a-3997", reason="r",
            ),
            clearer=lambda assignment_id, reason: None,
            requeuer=lambda repo, issue: {"requeued": True},
            record=lambda entry: None,
        )

        assert results[0]["action"] == "requeued"
        [event] = block_log_records(tmp_path / "block-log.jsonl")
        assert event["event"] == "resolve"
        assert event["key"] == "quadraui#3997"
        assert event["resolution"] == "rescope_cleared"
        assert event["human_acted"] is False
        assert event["source"] == "sweep"
        assert "rescope-cleared" in event["true_cause"]

    def test_a_block_log_failure_never_undoes_the_requeue(self) -> None:
        def _raising_block_log_record(events):
            raise RuntimeError("disk full")

        results = run_rescope_clear_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: RescopeClearEvidence(
                True, "quadraui#3997: stale", assignment_id="a-3997", reason="r",
            ),
            clearer=lambda assignment_id, reason: None,
            requeuer=lambda repo, issue: {"requeued": True},
            record=lambda entry: None,
            block_log_record=_raising_block_log_record,
        )

        assert results == [{
            "repo": "quadraui", "issue": 3997, "action": "requeued",
            "detail": "quadraui#3997: stale",
        }]

    def test_a_non_stale_refusal_is_never_acted_on(self) -> None:
        requeue_calls: list[tuple] = []

        results = run_rescope_clear_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: RescopeClearEvidence(False, "not stale"),
            requeuer=lambda repo, issue: requeue_calls.append((repo, issue)) or {"requeued": True},
        )

        assert results == []
        assert requeue_calls == []

    def test_an_excluded_key_is_never_acted_on(self) -> None:
        evidence_calls: list[tuple] = []

        results = run_rescope_clear_sweep(
            [self._row()], config=self._config(), dry_run=False,
            exclude={("quadraui", 3997)},
            evidence_fetcher=lambda repo, issue: evidence_calls.append((repo, issue)) or (
                RescopeClearEvidence(True, "stale", assignment_id="a", reason="r")
            ),
        )

        assert results == []
        assert evidence_calls == []

    def test_dry_run_reports_would_requeue_and_mutates_nothing(self) -> None:
        cleared: list[tuple] = []
        requeued: list[tuple] = []

        results = run_rescope_clear_sweep(
            [self._row()], config=self._config(), dry_run=True,
            evidence_fetcher=lambda repo, issue: RescopeClearEvidence(
                True, "quadraui#3997: stale", assignment_id="a-3997", reason="r",
            ),
            clearer=lambda assignment_id, reason: cleared.append((assignment_id, reason)),
            requeuer=lambda repo, issue: requeued.append((repo, issue)) or {"requeued": True},
        )

        assert results == [{
            "repo": "quadraui", "issue": 3997, "action": "would-requeue",
            "detail": "quadraui#3997: stale",
        }]
        assert cleared == []
        assert requeued == []

    def test_a_clear_failure_never_attempts_the_requeue(self) -> None:
        requeue_calls: list[tuple] = []

        def _raising_clearer(assignment_id, reason):
            raise RuntimeError("daemon unreachable")

        results = run_rescope_clear_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: RescopeClearEvidence(
                True, "stale", assignment_id="a-3997", reason="r",
            ),
            clearer=_raising_clearer,
            requeuer=lambda repo, issue: requeue_calls.append((repo, issue)) or {"requeued": True},
        )

        assert results == [{
            "repo": "quadraui", "issue": 3997, "action": "clear-failed",
            "detail": "daemon unreachable",
        }]
        assert requeue_calls == []

    def test_a_requeue_failure_is_reported_after_a_successful_clear(self) -> None:
        cleared: list[tuple] = []

        def _raising_requeuer(repo, issue):
            raise RuntimeError("row vanished mid-requeue")

        results = run_rescope_clear_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: RescopeClearEvidence(
                True, "stale", assignment_id="a-3997", reason="r",
            ),
            clearer=lambda assignment_id, reason: cleared.append((assignment_id, reason)),
            requeuer=_raising_requeuer,
        )

        assert results == [{
            "repo": "quadraui", "issue": 3997, "action": "requeue-failed",
            "detail": "row vanished mid-requeue",
        }]
        assert cleared == [("a-3997", "r")]

    def test_a_requeue_noop_is_reported_and_never_recorded(self) -> None:
        recorded: list[dict] = []

        results = run_rescope_clear_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: RescopeClearEvidence(
                True, "stale", assignment_id="a-3997", reason="r",
            ),
            clearer=lambda assignment_id, reason: None,
            requeuer=lambda repo, issue: {
                "requeued": False, "detail": "not in the drive queue",
            },
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "quadraui", "issue": 3997, "action": "requeue-noop",
            "detail": "not in the drive queue",
        }]
        assert recorded == []


class TestRunSweepRescopeClearIntegration:
    """#4507: coord.board_doctor.run_sweep withdraws a row THIS round's
    rescope-clear sweep actually requeued from the ordinary alert path --
    the row produces no alert, matching the #4261/#4482 "withdraw only
    what this round confirmed" rule exactly."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="quadraui", github="JDonaghy/quadraui")], machines=[])

    def test_a_row_requeued_by_the_rescope_sweep_never_reaches_the_alert_dispatcher(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        row = _row("quadraui#3997", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )
        alerted: list[StuckRow] = []

        report = board_doctor_mod.run_sweep(
            config=self._config(),
            alert_dispatcher=lambda r: alerted.append(r) or True,
            already_done_verify_sweep=lambda rows, **kw: [],
            duplicate_verify_sweep=lambda rows, **kw: [],
            rescope_clear_sweep=lambda rows, **kw: [
                {"repo": "quadraui", "issue": 3997, "action": "requeued", "detail": "cleared"},
            ],
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert alerted == []
        assert report.rescope_clear == [
            {"repo": "quadraui", "issue": 3997, "action": "requeued", "detail": "cleared"},
        ]

    def test_a_row_the_sweep_leaves_alone_still_alerts(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        row = _row("quadraui#3998", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )
        alerted: list[StuckRow] = []

        report = board_doctor_mod.run_sweep(
            config=self._config(),
            alert_dispatcher=lambda r: alerted.append(r) or True,
            already_done_verify_sweep=lambda rows, **kw: [],
            duplicate_verify_sweep=lambda rows, **kw: [],
            rescope_clear_sweep=lambda rows, **kw: [],
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert [r.key for r in alerted] == ["quadraui#3998"]
        assert report.rescope_clear == []

    def test_the_already_done_and_duplicate_closed_keys_are_passed_as_exclude(
        self, monkeypatch,
    ) -> None:
        """The rescope-clear sweep must never re-act on a key either
        premise-refusal sweep already closed THIS round."""
        import coord.board_doctor as board_doctor_mod

        row = _row("quadraui#3997", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )
        seen_excludes: list[frozenset] = []

        def _fake_rescope_sweep(rows, *, config, board, dry_run, exclude):
            seen_excludes.append(exclude)
            return []

        board_doctor_mod.run_sweep(
            config=self._config(),
            already_done_verify_sweep=lambda rows, **kw: [
                {"repo": "quadraui", "issue": 3997, "action": "closed", "detail": "closed"},
            ],
            duplicate_verify_sweep=lambda rows, **kw: [],
            rescope_clear_sweep=_fake_rescope_sweep,
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert seen_excludes == [frozenset({("quadraui", 3997)})]


class TestExtractCitedPrerequisite:
    """#4562: coord.board_doctor.extract_cited_prerequisite -- binds a
    checkable citation (a blocking issue/PR number, a decision id, or a
    docs/decisions/ path) to specific phrasings, same discipline as #4482's
    coord.worker_events.extract_duplicate_citation: a bare `#N`/`D-N`
    floating anywhere in the note must never count."""

    def test_a_decision_id_and_path_are_both_extracted(self) -> None:
        prereq = extract_cited_prerequisite(
            "quadraui's rule D-040 says an issue touching frame_tree.rs "
            "needs a covering entry in docs/decisions/DECISIONS.md before "
            "this can land."
        )

        assert prereq is not None
        assert prereq.decision_id == "D-040"
        assert prereq.decision_path == "docs/decisions/DECISIONS.md"
        assert prereq.issue_number is None

    def test_a_blocking_issue_phrase_is_extracted(self) -> None:
        prereq = extract_cited_prerequisite("blocked on #4107 landing first.")

        assert prereq is not None
        assert prereq.issue_number == 4107
        assert prereq.decision_id is None

    def test_every_recognised_blocking_phrase_extracts(self) -> None:
        for phrase in (
            "blocked on #10", "waiting on #10", "depends on #10",
            "needs #10", "requires #10", "prerequisite is #10",
            "pending #10", "until #10",
        ):
            prereq = extract_cited_prerequisite(phrase)
            assert prereq is not None and prereq.issue_number == 10, phrase

    def test_a_bare_issue_number_is_never_extracted(self) -> None:
        prereq = extract_cited_prerequisite("see #4107 for related context.")

        assert prereq is None

    def test_citing_the_parked_issue_itself_is_excluded(self) -> None:
        prereq = extract_cited_prerequisite(
            "blocked on #4120 landing first.", own_issue_number=4120,
        )

        assert prereq is None

    def test_no_citation_at_all_is_none(self) -> None:
        assert extract_cited_prerequisite("The prerequisite does not exist yet.") is None

    def test_empty_text_is_none(self) -> None:
        assert extract_cited_prerequisite(None) is None
        assert extract_cited_prerequisite("") is None


class TestCitedPrerequisiteEvidence:
    """#4562: coord.board_doctor.cited_prerequisite_evidence -- reads the
    worker's own #3164 refused_premise comment back off GitHub and extracts
    a checkable citation from it, rather than a second, independently
    maintained guess."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="quadraui", github="JDonaghy/quadraui")], machines=[])

    def test_a_decision_citing_refusal_reads_the_citation(self) -> None:
        from coord.comments import format_refused_premise

        body = format_refused_premise(
            assignment_id="a1", machine_name="laptop", repo_name="quadraui",
            issue_number=4120,
            reason=(
                "quadraui's rule D-040 needs a covering entry in "
                "docs/decisions/DECISIONS.md before this can land."
            ),
        )
        with patch("coord.github_ops.get_issue_comments", return_value=[{"body": body}]):
            prereq, note = cited_prerequisite_evidence(
                "quadraui", 4120, config=self._config(),
            )

        assert prereq is not None
        assert prereq.decision_id == "D-040"
        assert "covering entry" in note

    def test_no_refused_premise_comment_is_no_evidence(self) -> None:
        with patch("coord.github_ops.get_issue_comments", return_value=[]):
            prereq, note = cited_prerequisite_evidence(
                "quadraui", 4120, config=self._config(),
            )

        assert prereq is None
        assert note == ""

    def test_an_unreadable_comment_history_is_no_evidence(self) -> None:
        with patch(
            "coord.github_ops.get_issue_comments",
            side_effect=RuntimeError("gh unreachable"),
        ):
            prereq, note = cited_prerequisite_evidence(
                "quadraui", 4120, config=self._config(),
            )

        assert prereq is None
        assert note == ""


class TestVerifyCitedPrerequisite:
    """#4562: coord.board_doctor.verify_cited_prerequisite -- independently
    re-confirms a worker's own cited prerequisite against real GitHub/repo
    state, never the worker's own say-so."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="quadraui", github="JDonaghy/quadraui")], machines=[])

    def test_a_merged_cited_issue_confirms(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.github_ops.issue_closed_by_merged_pr",
            lambda repo, issue: "8413a672c" if issue == 4107 else None,
        )

        result = verify_cited_prerequisite(
            "quadraui", 4120, CitedPrerequisite(issue_number=4107), config=self._config(),
        )

        assert result.confirmed is True
        assert "#4107" in result.detail
        assert result.commit_sha == "8413a672c"

    def test_an_open_cited_issue_does_not_confirm(self, monkeypatch) -> None:
        # #4562 acceptance 2: the refusal cites an issue that is still open.
        monkeypatch.setattr(
            "coord.github_ops.issue_closed_by_merged_pr", lambda repo, issue: None,
        )

        result = verify_cited_prerequisite(
            "quadraui", 4120, CitedPrerequisite(issue_number=4107), config=self._config(),
        )

        assert result.confirmed is False
        assert "#4107" in result.detail

    def test_an_unreachable_issue_check_does_not_confirm(self, monkeypatch) -> None:
        def _raise(repo, issue):
            raise RuntimeError("gh unreachable")

        monkeypatch.setattr("coord.github_ops.issue_closed_by_merged_pr", _raise)

        result = verify_cited_prerequisite(
            "quadraui", 4120, CitedPrerequisite(issue_number=4107), config=self._config(),
        )

        assert result.confirmed is False

    def test_a_decision_doc_naming_the_parked_issue_confirms(self, monkeypatch) -> None:
        # #4562 acceptance 1: quadraui#4120's own D-041 decision entry
        # landed, naming #4120-#4122 by number -- the decision doc at base
        # HEAD now mentions the PARKED issue's own number.
        monkeypatch.setattr(
            "coord.github_ops.get_repo_file",
            lambda repo, path, branch: "### D-041\nCovers #4120-#4122, #4107 and #4109.\n",
        )

        result = verify_cited_prerequisite(
            "quadraui", 4120,
            CitedPrerequisite(decision_id="D-040", decision_path="docs/decisions/DECISIONS.md"),
            config=self._config(),
        )

        assert result.confirmed is True
        assert "#4120" in result.detail

    def test_a_doc_naming_only_the_cited_rule_id_never_confirms(self, monkeypatch) -> None:
        # #4562 review: the cited `D-040` is the RULE that requires a
        # covering entry, not the missing entry itself -- it is already
        # written in the doc at the moment the worker refuses. A doc that
        # names only the cited rule id, with no `#<issue>` marker for the
        # PARKED issue, must never confirm -- that would auto-clear every
        # such refusal on the very first sweep regardless of whether a
        # covering entry was ever added.
        monkeypatch.setattr(
            "coord.github_ops.get_repo_file",
            lambda repo, path, branch: "### D-040\nAny issue touching frame_tree.rs needs a "
            "covering entry in this doc.\n",
        )

        result = verify_cited_prerequisite(
            "quadraui", 4199, CitedPrerequisite(decision_id="D-040"), config=self._config(),
        )

        assert result.confirmed is False
        assert "D-040" in result.detail
        assert "#4199" in result.detail

    def test_a_longer_shared_prefix_number_never_false_positives(self, monkeypatch) -> None:
        # #4562 review: `#4120`/`D-040` must not match as a bare substring
        # of a LONGER number/id sharing the same prefix (`#41200`, `D-0401`).
        monkeypatch.setattr(
            "coord.github_ops.get_repo_file",
            lambda repo, path, branch: "covers #41200 and D-0401, not the cited ones.",
        )

        result = verify_cited_prerequisite(
            "quadraui", 4120, CitedPrerequisite(decision_id="D-040"), config=self._config(),
        )

        assert result.confirmed is False

    def test_a_decision_doc_naming_neither_does_not_confirm(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.github_ops.get_repo_file",
            lambda repo, path, branch: "### D-039\nunrelated.\n",
        )

        result = verify_cited_prerequisite(
            "quadraui", 4120, CitedPrerequisite(decision_id="D-040"), config=self._config(),
        )

        assert result.confirmed is False
        assert "#4120" in result.detail
        assert "D-040" in result.detail

    def test_an_unreadable_decision_doc_does_not_confirm(self, monkeypatch) -> None:
        def _raise(repo, path, branch):
            raise RuntimeError("404")

        monkeypatch.setattr("coord.github_ops.get_repo_file", _raise)

        result = verify_cited_prerequisite(
            "quadraui", 4120, CitedPrerequisite(decision_id="D-040"), config=self._config(),
        )

        assert result.confirmed is False

    def test_an_issue_citation_is_tried_before_a_decision_citation(self, monkeypatch) -> None:
        calls: list[str] = []
        monkeypatch.setattr(
            "coord.github_ops.issue_closed_by_merged_pr",
            lambda repo, issue: calls.append("issue") or "sha123",
        )
        monkeypatch.setattr(
            "coord.github_ops.get_repo_file",
            lambda repo, path, branch: calls.append("doc") or "",
        )

        result = verify_cited_prerequisite(
            "quadraui", 4120,
            CitedPrerequisite(issue_number=4107, decision_id="D-040"),
            config=self._config(),
        )

        assert result.confirmed is True
        assert calls == ["issue"]


class TestPremiseRefusalPrerequisiteCandidates:
    """#4562: coord.board_doctor._premise_refusal_prerequisite_candidates --
    every drive-queue CAUSE_PREMISE_REFUSAL row not in *exclude*, with no
    per-repo opt-in (unlike #4261/#4482's own auto_close_already_done)."""

    def test_a_premise_refusal_row_is_a_candidate(self) -> None:
        row = _row("quadraui#4120", queue_diagnose.CAUSE_PREMISE_REFUSAL)

        assert _premise_refusal_prerequisite_candidates([row]) == [("quadraui", 4120)]

    def test_a_different_cause_is_never_a_candidate(self) -> None:
        row = _row("quadraui#4120", queue_diagnose.CAUSE_NEEDS_DECOMPOSITION)

        assert _premise_refusal_prerequisite_candidates([row]) == []

    def test_a_merge_queue_row_is_never_a_candidate(self) -> None:
        row = _row("quadraui#4120", queue_diagnose.CAUSE_PREMISE_REFUSAL, queue="merge-queue")

        assert _premise_refusal_prerequisite_candidates([row]) == []

    def test_an_excluded_key_is_dropped(self) -> None:
        row = _row("quadraui#4120", queue_diagnose.CAUSE_PREMISE_REFUSAL)

        assert _premise_refusal_prerequisite_candidates(
            [row], exclude={("quadraui", 4120)},
        ) == []


class TestRunPrerequisiteRecheckSweep:
    """#4562's own acceptance bullets, at the sweep level: a confirmed
    citation clears the refusal and requeues the row; an unconfirmed one is
    recorded but never acted on, naming the still-missing prerequisite."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="quadraui", github="JDonaghy/quadraui")], machines=[])

    @staticmethod
    def _row() -> StuckRow:
        return _row("quadraui#4120", queue_diagnose.CAUSE_PREMISE_REFUSAL)

    @staticmethod
    def _board() -> Board:
        return Board(completed=[
            Assignment(
                machine_name="m1", repo_name="quadraui", issue_number=4120,
                issue_title="x", status="refused_premise", type="work",
                assignment_id="a-4120", finished_at=1000.0, dispatched_at=900.0,
            ),
        ])

    def test_a_confirmed_citation_clears_and_requeues_the_row(self) -> None:
        """#4562 acceptance 1: the refusal cites D-040's covering entry;
        the decision doc now names the parked issue -- confirmed, cleared,
        and requeued, exactly the clear-refusal + remove + add an operator
        would otherwise run by hand."""
        cleared: list[tuple] = []
        requeued: list[tuple] = []
        recorded: list[dict] = []

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False, board=self._board(),
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(
                    decision_id="D-040", decision_path="docs/decisions/DECISIONS.md",
                ),
                "needs D-040's covering entry",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(
                True,
                "`docs/decisions/DECISIONS.md` at `origin/main` now names "
                "#4120 directly",
            ),
            clearer=lambda assignment_id, reason: cleared.append((assignment_id, reason)),
            requeuer=lambda repo, issue: (
                requeued.append((repo, issue)) or {"requeued": True}
            ),
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "quadraui", "issue": 4120, "action": "requeued",
            "detail": (
                "quadraui#4120: cited prerequisite confirmed — "
                "`docs/decisions/DECISIONS.md` at `origin/main` now names "
                "#4120 directly"
            ),
        }]
        assert len(cleared) == 1
        assert cleared[0][0] == "a-4120"
        assert "cited prerequisite confirmed" in cleared[0][1]
        assert requeued == [("quadraui", 4120)]
        assert len(recorded) == 1
        assert recorded[0]["action"] == ACTION_PREREQUISITE_CONFIRMED_REQUEUED
        assert recorded[0]["cause"] == queue_diagnose.CAUSE_PREMISE_REFUSAL
        assert recorded[0]["key"] == "quadraui#4120"
        assert recorded[0]["tier"] == TIER_AUTO

    def test_a_second_refusal_after_an_auto_clear_is_not_cleared_again(self) -> None:
        """#4562 review: the refuse -> auto-clear -> redispatch -> refuse-
        again loop. A redispatched worker refuses again, citing the same
        still-true prerequisite (a new assignment id, the same D-NNN/#N).
        This key already has an `ACTION_PREREQUISITE_CONFIRMED_REQUEUED`
        record against it from an earlier round -- the attempt cap must
        fire instead of clearing a second time."""
        cleared: list[tuple] = []
        requeued: list[tuple] = []
        recorded: list[dict] = []
        prior_decisions = [{
            "queue": "drive-queue", "key": "quadraui#4120",
            "action": ACTION_PREREQUISITE_CONFIRMED_REQUEUED,
        }]

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False, board=self._board(),
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(
                    decision_id="D-040", decision_path="docs/decisions/DECISIONS.md",
                ),
                "needs D-040's covering entry",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(
                True,
                "`docs/decisions/DECISIONS.md` at `origin/main` now names "
                "#4120 directly",
            ),
            clearer=lambda assignment_id, reason: cleared.append((assignment_id, reason)),
            requeuer=lambda repo, issue: (
                requeued.append((repo, issue)) or {"requeued": True}
            ),
            record=lambda entry: recorded.append(entry),
            decisions_reader=lambda: prior_decisions,
        )

        assert [r["action"] for r in results] == ["loop-guarded"]
        assert cleared == []
        assert requeued == []
        assert len(recorded) == 1
        assert recorded[0]["action"] == ACTION_PREREQUISITE_LOOP_GUARDED
        assert recorded[0]["key"] == "quadraui#4120"

    def test_an_open_cited_issue_is_recorded_but_never_acted_on(self) -> None:
        """#4562 acceptance 2: the refusal cites an issue that is still
        open -- no action, and the decision log names the open
        prerequisite."""
        requeue_calls: list[tuple] = []
        cleared: list[tuple] = []
        recorded: list[dict] = []

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(issue_number=4107), "blocked on #4107 landing first",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(
                False,
                "quadraui#4120: the cited prerequisite #4107 is not "
                "confirmed closed by a merged PR yet",
            ),
            clearer=lambda assignment_id, reason: cleared.append((assignment_id, reason)),
            requeuer=lambda repo, issue: (
                requeue_calls.append((repo, issue)) or {"requeued": True}
            ),
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "quadraui", "issue": 4120, "action": "unverified",
            "detail": (
                "quadraui#4120: the cited prerequisite #4107 is not "
                "confirmed closed by a merged PR yet"
            ),
        }]
        assert requeue_calls == []
        assert cleared == []
        assert len(recorded) == 1
        assert recorded[0]["action"] == ACTION_PREREQUISITE_UNVERIFIED
        assert recorded[0]["cause"] == queue_diagnose.CAUSE_PREMISE_REFUSAL
        assert recorded[0]["key"] == "quadraui#4120"
        assert "#4107" in recorded[0]["evidence"][0]

    def test_an_unchanged_unverified_detail_is_not_recorded_again(self) -> None:
        """#4562 review (non-blocking): a long-lived park must not grow the
        decision log by one row every sweep for a fact that never
        changed -- a prior `ACTION_PREREQUISITE_UNVERIFIED` record with the
        SAME evidence for this key suppresses the repeat write."""
        recorded: list[dict] = []
        same_detail = (
            "quadraui#4120: the cited prerequisite #4107 is not confirmed "
            "closed by a merged PR yet"
        )

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(issue_number=4107), "blocked on #4107 landing first",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(False, same_detail),
            record=lambda entry: recorded.append(entry),
            decisions_reader=lambda: [{
                "queue": "drive-queue", "key": "quadraui#4120",
                "action": ACTION_PREREQUISITE_UNVERIFIED,
                "evidence": [same_detail],
            }],
        )

        assert results == [{
            "repo": "quadraui", "issue": 4120, "action": "unverified",
            "detail": same_detail,
        }]
        assert recorded == []

    def test_a_changed_unverified_detail_is_recorded_again(self) -> None:
        """The dedup above must never suppress a genuinely NEW detail (the
        cited prerequisite's own state actually changed since last
        round)."""
        recorded: list[dict] = []
        new_detail = "quadraui#4120: the cited prerequisite #4107 is still open"

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(issue_number=4107), "blocked on #4107 landing first",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(False, new_detail),
            record=lambda entry: recorded.append(entry),
            decisions_reader=lambda: [{
                "queue": "drive-queue", "key": "quadraui#4120",
                "action": ACTION_PREREQUISITE_UNVERIFIED,
                "evidence": ["quadraui#4120: a stale, earlier detail"],
            }],
        )

        assert results == [{
            "repo": "quadraui", "issue": 4120, "action": "unverified",
            "detail": new_detail,
        }]
        assert len(recorded) == 1
        assert recorded[0]["evidence"] == [new_detail]

    def test_no_checkable_citation_is_never_acted_on(self) -> None:
        verifier_calls: list[tuple] = []
        recorded: list[dict] = []

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False,
            evidence_fetcher=lambda repo, issue: (None, ""),
            verifier=lambda repo, issue, prereq: verifier_calls.append((repo, issue)) or (
                AlreadyDoneVerification(True, "confirmed")
            ),
            record=lambda entry: recorded.append(entry),
        )

        assert results == []
        assert verifier_calls == []
        assert recorded == []

    def test_an_excluded_key_is_never_acted_on(self) -> None:
        evidence_calls: list[tuple] = []

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False,
            exclude={("quadraui", 4120)},
            evidence_fetcher=lambda repo, issue: evidence_calls.append((repo, issue)) or (
                None, ""
            ),
        )

        assert results == []
        assert evidence_calls == []

    def test_dry_run_reports_would_requeue_and_mutates_nothing(self) -> None:
        cleared: list[tuple] = []
        requeued: list[tuple] = []

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=True, board=self._board(),
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(issue_number=4107), "blocked on #4107",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(True, "confirmed"),
            clearer=lambda assignment_id, reason: cleared.append((assignment_id, reason)),
            requeuer=lambda repo, issue: requeued.append((repo, issue)) or {"requeued": True},
        )

        assert results == [{
            "repo": "quadraui", "issue": 4120, "action": "would-requeue",
            "detail": "quadraui#4120: cited prerequisite confirmed — confirmed",
        }]
        assert cleared == []
        assert requeued == []

    def test_dry_run_still_records_an_unverified_decision(self) -> None:
        """Unlike the confirmed clear+requeue branch, an unverified record
        costs nothing and claims no mutation -- it is recorded even under
        `--dry-run`."""
        recorded: list[dict] = []

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=True,
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(issue_number=4107), "blocked on #4107",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(False, "still open"),
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "quadraui", "issue": 4120, "action": "unverified",
            "detail": "still open",
        }]
        assert len(recorded) == 1
        assert recorded[0]["dry_run"] is True

    def test_no_clearable_assignment_reports_clear_failed(self) -> None:
        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False, board=Board(),
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(issue_number=4107), "blocked on #4107",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(True, "confirmed"),
        )

        assert results == [{
            "repo": "quadraui", "issue": 4120, "action": "clear-failed",
            "detail": (
                "quadraui#4120: no refused_premise/needs_decomposition "
                "assignment found on this board"
            ),
        }]

    def test_a_clear_failure_never_attempts_the_requeue(self) -> None:
        requeue_calls: list[tuple] = []

        def _raising_clearer(assignment_id, reason):
            raise RuntimeError("daemon unreachable")

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False, board=self._board(),
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(issue_number=4107), "blocked on #4107",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(True, "confirmed"),
            clearer=_raising_clearer,
            requeuer=lambda repo, issue: (
                requeue_calls.append((repo, issue)) or {"requeued": True}
            ),
        )

        assert results == [{
            "repo": "quadraui", "issue": 4120, "action": "clear-failed",
            "detail": "daemon unreachable",
        }]
        assert requeue_calls == []

    def test_a_requeue_failure_is_reported_after_a_successful_clear(self) -> None:
        cleared: list[tuple] = []

        def _raising_requeuer(repo, issue):
            raise RuntimeError("row vanished mid-requeue")

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False, board=self._board(),
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(issue_number=4107), "blocked on #4107",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(True, "confirmed"),
            clearer=lambda assignment_id, reason: cleared.append((assignment_id, reason)),
            requeuer=_raising_requeuer,
        )

        assert results == [{
            "repo": "quadraui", "issue": 4120, "action": "requeue-failed",
            "detail": "row vanished mid-requeue",
        }]
        assert len(cleared) == 1

    def test_a_requeue_noop_is_reported_and_never_recorded(self) -> None:
        recorded: list[dict] = []

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False, board=self._board(),
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(issue_number=4107), "blocked on #4107",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(True, "confirmed"),
            clearer=lambda assignment_id, reason: None,
            requeuer=lambda repo, issue: {
                "requeued": False, "detail": "not in the drive queue",
            },
            record=lambda entry: recorded.append(entry),
        )

        assert results == [{
            "repo": "quadraui", "issue": 4120, "action": "requeue-noop",
            "detail": "not in the drive queue",
        }]
        assert recorded == []


class TestRunPrerequisiteRecheckSweepDaemonPersistence:
    """#4562 acceptance 3: the clear is performed on the daemon path --
    the SAME `coord.state.mark_premise_rechecked` write `coord drive-queue
    clear-refusal` itself makes -- and a persisted re-read confirms it.
    Drives the REAL default *clearer* (never injects one) end to end
    against the isolated test DB the autouse `coord_db` fixture installs,
    then re-reads the assignment row back to confirm the reason actually
    persisted, not merely that the call did not raise."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="quadraui", github="JDonaghy/quadraui")], machines=[])

    @staticmethod
    def _row() -> StuckRow:
        return _row("quadraui#4120", queue_diagnose.CAUSE_PREMISE_REFUSAL)

    def test_the_default_clearer_persists_through_the_real_write_path(self) -> None:
        from coord.comments import EVENT_REFUSED_PREMISE

        state.record_dispatched_assignment(
            assignment=Assignment(
                machine_name="laptop", repo_name="quadraui", issue_number=4120,
                issue_title="x", assignment_id="a-4120", type="work",
            ),
            repo_github="JDonaghy/quadraui",
        )
        # #3164's real reap-time transition -- the SAME `mark_notified`
        # write `coord.notify`'s own refusal path makes, so the seeded row
        # reads `status="refused_premise"` exactly the way a real park does,
        # not a `record_dispatched_assignment`-only row (which always reads
        # "running").
        state.mark_notified("a-4120", EVENT_REFUSED_PREMISE)

        results = run_prerequisite_recheck_sweep(
            [self._row()], config=self._config(), dry_run=False,
            board=state.build_board(),
            evidence_fetcher=lambda repo, issue: (
                CitedPrerequisite(
                    decision_id="D-040", decision_path="docs/decisions/DECISIONS.md",
                ),
                "needs D-040's covering entry",
            ),
            verifier=lambda repo, issue, prereq: AlreadyDoneVerification(
                True, "now names #4120 directly",
            ),
            requeuer=lambda repo, issue: {"requeued": True},
            record=lambda entry: None,
        )

        assert results[0]["action"] == "requeued"

        reread = state.build_board()
        [assignment] = [
            a for a in reread.completed if a.assignment_id == "a-4120"
        ]
        assert assignment.premise_rechecked_at is not None
        assert assignment.premise_rechecked_reason is not None
        assert "cited prerequisite confirmed" in assignment.premise_rechecked_reason


class TestRunSweepPrerequisiteRecheckIntegration:
    """#4562: coord.board_doctor.run_sweep withdraws a row THIS round's
    prerequisite-recheck sweep actually requeued from the ordinary alert
    path -- the row produces no alert. An unverified outcome, in contrast,
    leaves the row exactly where the ordinary alert tier found it."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="quadraui", github="JDonaghy/quadraui")], machines=[])

    def test_a_row_requeued_by_the_prerequisite_sweep_never_reaches_the_alert_dispatcher(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        row = _row("quadraui#4120", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )
        alerted: list[StuckRow] = []

        report = board_doctor_mod.run_sweep(
            config=self._config(),
            alert_dispatcher=lambda r: alerted.append(r) or True,
            already_done_verify_sweep=lambda rows, **kw: [],
            duplicate_verify_sweep=lambda rows, **kw: [],
            rescope_clear_sweep=lambda rows, **kw: [],
            prerequisite_recheck_sweep=lambda rows, **kw: [
                {"repo": "quadraui", "issue": 4120, "action": "requeued", "detail": "cleared"},
            ],
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert alerted == []
        assert report.prerequisite_recheck == [
            {"repo": "quadraui", "issue": 4120, "action": "requeued", "detail": "cleared"},
        ]

    def test_an_unverified_outcome_still_alerts(self, monkeypatch) -> None:
        import coord.board_doctor as board_doctor_mod

        row = _row("quadraui#4121", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )
        alerted: list[StuckRow] = []

        report = board_doctor_mod.run_sweep(
            config=self._config(),
            alert_dispatcher=lambda r: alerted.append(r) or True,
            already_done_verify_sweep=lambda rows, **kw: [],
            duplicate_verify_sweep=lambda rows, **kw: [],
            rescope_clear_sweep=lambda rows, **kw: [],
            prerequisite_recheck_sweep=lambda rows, **kw: [
                {"repo": "quadraui", "issue": 4121, "action": "unverified", "detail": "still open"},
            ],
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert [r.key for r in alerted] == ["quadraui#4121"]
        assert report.prerequisite_recheck == [
            {"repo": "quadraui", "issue": 4121, "action": "unverified", "detail": "still open"},
        ]

    def test_the_rescope_and_premise_refusal_closed_keys_are_passed_as_exclude(
        self, monkeypatch,
    ) -> None:
        """The prerequisite-recheck sweep must never re-act on a key any
        other premise-refusal sweep already resolved THIS round."""
        import coord.board_doctor as board_doctor_mod

        row = _row("quadraui#4120", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([row], Board()),
        )
        seen_excludes: list[frozenset] = []

        def _fake_prerequisite_sweep(rows, *, config, board, dry_run, exclude):
            seen_excludes.append(exclude)
            return []

        board_doctor_mod.run_sweep(
            config=self._config(),
            already_done_verify_sweep=lambda rows, **kw: [],
            duplicate_verify_sweep=lambda rows, **kw: [],
            rescope_clear_sweep=lambda rows, **kw: [
                {"repo": "quadraui", "issue": 4120, "action": "requeued", "detail": "r"},
            ],
            prerequisite_recheck_sweep=_fake_prerequisite_sweep,
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False,
        )

        assert seen_excludes == [frozenset({("quadraui", 4120)})]


class TestAlertResolutionNamesUnverifiedPrerequisite:
    """#4562: when the doctor's own prerequisite-recheck sweep could not
    confirm a cited prerequisite, board_doctor_policy's own
    `_alert_resolution` names the SPECIFIC prerequisite it could not verify
    in the escalation it hands to a human, rather than only the generic
    "once the missing prerequisite it named is confirmed" text."""

    def test_an_unverified_decision_is_named_in_the_escalation_suffix(self) -> None:
        import coord.board_doctor_policy as board_doctor_policy

        state.record_board_doctor_decision({
            "queue": "drive-queue",
            "key": "quadraui#4120",
            "cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
            "tier": TIER_ALERT,
            "action": ACTION_PREREQUISITE_UNVERIFIED,
            "count": 0,
            "escalated": False,
            "confidence": "medium",
            "evidence": ["quadraui#4120: the cited prerequisite #4107 is still open"],
            "dry_run": False,
        })

        row = _row("quadraui#4120", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        suffix, _command = board_doctor_policy._alert_resolution(row, "quadraui", 4120)

        assert "#4107" in suffix
        assert "still open" in suffix

    def test_no_recorded_decision_leaves_the_generic_text_unchanged(self) -> None:
        import coord.board_doctor_policy as board_doctor_policy

        row = _row("quadraui#4122", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        suffix, _command = board_doctor_policy._alert_resolution(row, "quadraui", 4122)

        assert "once the missing prerequisite" in suffix
        assert "recheck could not" not in suffix

    def test_a_loop_guarded_decision_is_named_in_the_escalation_suffix(self) -> None:
        """#4562 review: a row the attempt cap left parked (a second
        refusal after an earlier auto-clear) must also name itself in the
        escalation, the same as an unconfirmed prerequisite does."""
        import coord.board_doctor_policy as board_doctor_policy

        state.record_board_doctor_decision({
            "queue": "drive-queue",
            "key": "quadraui#4123",
            "cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
            "tier": TIER_ALERT,
            "action": ACTION_PREREQUISITE_LOOP_GUARDED,
            "count": 0,
            "escalated": False,
            "confidence": "medium",
            "evidence": [
                "quadraui#4123: cited prerequisite confirmed again — but this "
                "key already auto-cleared once before",
            ],
            "dry_run": False,
        })

        row = _row("quadraui#4123", queue_diagnose.CAUSE_PREMISE_REFUSAL)
        suffix, _command = board_doctor_policy._alert_resolution(row, "quadraui", 4123)

        assert "already auto-cleared once before" in suffix


class TestIssueCarriesEpicLabel:
    """#4435: ``_issue_carries_epic_label`` is the one place
    ``run_relatedness_cluster_sweep`` decides "is this issue itself an
    epic", keyed off the same ``TRACKING_ISSUE_LABEL`` constant
    ``coord.github_ops.is_epic_issue`` checks."""

    def test_a_plain_issue_is_not_an_epic(self) -> None:
        assert _issue_carries_epic_label({"number": 1, "labels": []}) is False

    def test_an_issue_with_no_labels_key_is_not_an_epic(self) -> None:
        assert _issue_carries_epic_label({"number": 1}) is False

    def test_an_issue_carrying_the_epic_label_is_an_epic(self) -> None:
        issue = {"number": 1, "labels": [{"name": "bug"}, {"name": "epic"}]}
        assert _issue_carries_epic_label(issue) is True


class TestRelatednessCandidateIssuesForRepo:
    """#4435: ``relatedness_candidate_issues_for_repo`` filters GitHub's
    raw ``gh issue list`` dicts down to open/unqueued/epic-less and
    converts the survivors to ``CandidateIssue`` for
    ``discover_relatedness_clusters``."""

    _RAW_ISSUES = [
        {
            "number": 10,
            "title": "no spacing primitive: Button",
            "body": "## Files\n- widgets/button.py",
            "createdAt": "2026-12-01T10:00:00Z",
            "author": {"login": "alice"},
            "labels": [],
        },
        {
            "number": 11,
            "title": "tracking: spacing work",
            "body": "",
            "createdAt": "2026-12-01T10:05:00Z",
            "author": {"login": "alice"},
            "labels": [{"name": "epic"}],
        },
        {
            "number": 12,
            "title": "already queued fix",
            "body": "",
            "createdAt": "2026-12-01T10:10:00Z",
            "author": {"login": "bob"},
            "labels": [],
        },
    ]

    def test_excludes_epics_and_queued_issues_keeping_the_rest(self) -> None:
        candidates = relatedness_candidate_issues_for_repo(
            "acme/widgets",
            github_repo="acme/widgets",
            queued_issue_numbers={12},
            list_issues=lambda _repo: self._RAW_ISSUES,
        )

        assert [c.issue_number for c in candidates] == [10]

    def test_resolves_author_login_and_created_at_from_raw_gh_fields(self) -> None:
        candidates = relatedness_candidate_issues_for_repo(
            "acme/widgets",
            github_repo="acme/widgets",
            queued_issue_numbers=set(),
            list_issues=lambda _repo: [self._RAW_ISSUES[0]],
        )

        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate.title == "no spacing primitive: Button"
        assert candidate.body == "## Files\n- widgets/button.py"
        assert candidate.author == "alice"
        assert candidate.created_at == pytest.approx(
            datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        )

    def test_a_blank_or_unparseable_created_at_degrades_to_zero(self) -> None:
        issue = dict(self._RAW_ISSUES[0], createdAt="not-a-date")
        candidates = relatedness_candidate_issues_for_repo(
            "acme/widgets",
            github_repo="acme/widgets",
            queued_issue_numbers=set(),
            list_issues=lambda _repo: [issue],
        )

        assert candidates[0].created_at == 0.0

    def test_a_non_mapping_author_field_degrades_to_blank(self) -> None:
        issue = dict(self._RAW_ISSUES[0], author=None)
        candidates = relatedness_candidate_issues_for_repo(
            "acme/widgets",
            github_repo="acme/widgets",
            queued_issue_numbers=set(),
            list_issues=lambda _repo: [issue],
        )

        assert candidates[0].author == ""

    def test_excludes_an_existing_epics_work_order_members_even_unlabeled(
        self,
    ) -> None:
        # #4435 review: "epic-less" must drop more than the epic issue
        # itself — a sibling the epic's own `## Work order` already claims
        # is exactly the false-positive bundling noise #4421 warns against,
        # even though #10 itself carries no epic label of its own.
        issues = [
            {
                "number": 10,
                "title": "no spacing primitive: Button",
                "body": "## Files\n- widgets/button.py",
                "createdAt": "2026-12-01T10:00:00Z",
                "author": {"login": "alice"},
                "labels": [],
            },
            {
                "number": 40,
                "title": "tracking: spacing work",
                "body": "## Work order\n- [ ] #10\n- [ ] #41",
                "createdAt": "2026-12-01T09:00:00Z",
                "author": {"login": "alice"},
                "labels": [{"name": "epic"}],
            },
            {
                "number": 50,
                "title": "unrelated standalone bug",
                "body": "",
                "createdAt": "2026-12-01T11:00:00Z",
                "author": {"login": "carol"},
                "labels": [],
            },
        ]

        candidates = relatedness_candidate_issues_for_repo(
            "acme/widgets",
            github_repo="acme/widgets",
            queued_issue_numbers=set(),
            list_issues=lambda _repo: issues,
        )

        assert [c.issue_number for c in candidates] == [50]

    def test_excludes_an_existing_epics_sub_issues_members_too(self) -> None:
        issues = [
            {
                "number": 10,
                "title": "no spacing primitive: Button",
                "body": "## Files\n- widgets/button.py",
                "createdAt": "2026-12-01T10:00:00Z",
                "author": {"login": "alice"},
                "labels": [],
            },
            {
                "number": 40,
                "title": "tracking: spacing work",
                "body": "## Sub-issues\n- [ ] #10",
                "createdAt": "2026-12-01T09:00:00Z",
                "author": {"login": "alice"},
                "labels": [{"name": "epic"}],
            },
        ]

        candidates = relatedness_candidate_issues_for_repo(
            "acme/widgets",
            github_repo="acme/widgets",
            queued_issue_numbers=set(),
            list_issues=lambda _repo: issues,
        )

        assert [c.issue_number for c in candidates] == []

    def test_an_epic_with_an_unparseable_work_order_never_sinks_the_rest(
        self,
    ) -> None:
        issues = [
            {
                "number": 10,
                "title": "standalone bug",
                "body": "",
                "createdAt": "2026-12-01T10:00:00Z",
                "author": {"login": "alice"},
                "labels": [],
            },
            {
                "number": 40,
                "title": "broken epic",
                "body": "## Work order\n- [ ] #10 {after: #999999}",
                "createdAt": "2026-12-01T09:00:00Z",
                "author": {"login": "alice"},
                "labels": [{"name": "epic"}],
            },
        ]

        candidates = relatedness_candidate_issues_for_repo(
            "acme/widgets",
            github_repo="acme/widgets",
            queued_issue_numbers=set(),
            list_issues=lambda _repo: issues,
        )

        # The malformed work order (an `after:` target not itself declared
        # in the same block) fails to parse — #10 is left un-excluded
        # rather than the whole exclusion set blowing up.
        assert [c.issue_number for c in candidates] == [10]


class TestRunRelatednessClusterSweep:
    """#4435: ``run_relatedness_cluster_sweep`` is the standalone,
    read-only sweep that clusters open/unqueued/epic-less issues per repo
    and alerts on any cluster crossing the confidence gate — it never
    files or edits anything itself."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[
            Repo(name="acme/widgets", github="acme/widgets"),
        ], machines=[])

    _CLUSTERABLE_ISSUES = [
        {
            "number": 20,
            "title": "no inter-item spacing primitive: Button",
            "body": "## Files\n- widgets/button.py\n- widgets/spacing.py",
            "createdAt": "2026-12-01T10:00:00Z",
            "author": {"login": "alice"},
            "labels": [],
        },
        {
            "number": 21,
            "title": "no inter-item spacing primitive: Checkbox",
            "body": "## Files\n- widgets/checkbox.py\n- widgets/spacing.py",
            "createdAt": "2026-12-01T10:30:00Z",
            "author": {"login": "alice"},
            "labels": [],
        },
    ]

    def test_a_confident_cluster_is_alerted_and_reported(self) -> None:
        alerted: list[tuple[str, object]] = []

        results = run_relatedness_cluster_sweep(
            config=self._config(),
            list_issues=lambda _repo: self._CLUSTERABLE_ISSUES,
            queued_issue_numbers_by_repo={"acme/widgets": set()},
            alert_dispatcher=lambda repo_name, cluster: alerted.append(
                (repo_name, cluster)
            ) or True,
        )

        assert len(results) == 1
        result = results[0]
        assert result["repo"] == "acme/widgets"
        assert result["issue_numbers"] == [20, 21]
        assert result["alerted"] is True
        assert result["confidence"] >= RELATEDNESS_CLUSTER_ALERT_CONFIDENCE
        assert len(alerted) == 1
        assert alerted[0][0] == "acme/widgets"

    def test_unrelated_issues_never_cluster_or_alert(self) -> None:
        unrelated = [
            {
                "number": 30, "title": "fix typo in README", "body": "",
                "createdAt": "", "author": {}, "labels": [],
            },
            {
                "number": 31, "title": "crash on startup", "body": "",
                "createdAt": "", "author": {}, "labels": [],
            },
        ]
        alerted: list[object] = []

        results = run_relatedness_cluster_sweep(
            config=self._config(),
            list_issues=lambda _repo: unrelated,
            queued_issue_numbers_by_repo={"acme/widgets": set()},
            alert_dispatcher=lambda repo_name, cluster: alerted.append(cluster) or True,
        )

        assert results == []
        assert alerted == []

    def test_a_cluster_below_the_confidence_gate_is_dropped_not_alerted(self) -> None:
        alerted: list[object] = []

        results = run_relatedness_cluster_sweep(
            config=self._config(),
            list_issues=lambda _repo: self._CLUSTERABLE_ISSUES,
            queued_issue_numbers_by_repo={"acme/widgets": set()},
            alert_dispatcher=lambda repo_name, cluster: alerted.append(cluster) or True,
            min_confidence=1.01,
        )

        assert results == []
        assert alerted == []

    def test_never_auto_files_only_ever_calls_the_alert_dispatcher(self) -> None:
        calls: list[str] = []

        def recording_dispatcher(repo_name: str, cluster: object) -> bool:
            calls.append(repo_name)
            return True

        run_relatedness_cluster_sweep(
            config=self._config(),
            list_issues=lambda _repo: self._CLUSTERABLE_ISSUES,
            queued_issue_numbers_by_repo={"acme/widgets": set()},
            alert_dispatcher=recording_dispatcher,
        )

        # The only externally-observable effect of a confident cluster is
        # one call to *alert_dispatcher* — nothing here ever calls
        # `coord.github_ops.create_issue`/`edit_issue`/`add_sub_issue` or
        # any other mutating GitHub write.
        assert calls == ["acme/widgets"]

    def test_a_gh_read_failure_for_one_repo_never_sinks_the_rest_of_the_sweep(self) -> None:
        def flaky_list_issues(github_repo: str) -> list[dict]:
            if github_repo == "acme/broken":
                raise RuntimeError("gh: rate limited")
            return self._CLUSTERABLE_ISSUES

        config = Config(repos=[
            Repo(name="acme/broken", github="acme/broken"),
            Repo(name="acme/widgets", github="acme/widgets"),
        ], machines=[])

        results = run_relatedness_cluster_sweep(
            config=config,
            list_issues=flaky_list_issues,
            queued_issue_numbers_by_repo={"acme/broken": set(), "acme/widgets": set()},
            alert_dispatcher=lambda repo_name, cluster: True,
        )

        assert [r["repo"] for r in results] == ["acme/widgets"]

    def test_queued_issue_numbers_are_resolved_from_the_live_drive_queue_by_default(
        self, monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            state, "list_drive_queue",
            lambda: [{"repo_name": "acme/widgets", "issue_number": 21}],
        )
        alerted: list[object] = []

        results = run_relatedness_cluster_sweep(
            config=self._config(),
            list_issues=lambda _repo: self._CLUSTERABLE_ISSUES,
            alert_dispatcher=lambda repo_name, cluster: alerted.append(cluster) or True,
        )

        # #21 is already queued, so only #20 survives — too few members
        # left to form a cluster at all.
        assert results == []
        assert alerted == []


class TestRunSweepRelatednessClusterIntegration:
    """#4435: ``coord.board_doctor.run_sweep`` wires the relatedness-
    cluster sweep in as its own standalone pass, never through the
    StuckRow/queue_diagnose cause-tier pipeline."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])

    def _run_sweep_with_no_rows(self, monkeypatch, **overrides):
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([], Board()),
        )
        return board_doctor_mod.run_sweep(
            config=self._config(),
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False, auto_close_already_done=False,
            **overrides,
        )

    def test_defaults_off_so_an_ordinary_sweep_never_pays_for_a_live_gh_read(
        self, monkeypatch,
    ) -> None:
        def never_call(**_kwargs):
            raise AssertionError(
                "run_sweep must not call the relatedness-cluster sweep "
                "unless discover_relatedness_clusters_sweep=True"
            )

        report = self._run_sweep_with_no_rows(
            monkeypatch, relatedness_cluster_sweep=never_call,
        )

        assert report.relatedness_clusters == []

    def test_opting_in_reports_the_sweeps_own_result_onto_relatedness_clusters(
        self, monkeypatch,
    ) -> None:
        fake_result = [{
            "repo": "acme/widgets", "issue_numbers": [20, 21],
            "confidence": 0.8, "rationale": "2 issues cluster", "alerted": True,
        }]

        report = self._run_sweep_with_no_rows(
            monkeypatch,
            discover_relatedness_clusters_sweep=True,
            relatedness_cluster_sweep=lambda **_kw: fake_result,
        )

        assert report.relatedness_clusters == fake_result

    def test_a_failure_in_the_relatedness_sweep_never_sinks_the_rest_of_the_report(
        self, monkeypatch,
    ) -> None:
        def boom(**_kw):
            raise RuntimeError("gh: rate limited")

        report = self._run_sweep_with_no_rows(
            monkeypatch,
            discover_relatedness_clusters_sweep=True,
            relatedness_cluster_sweep=boom,
        )

        # Advisory-only: a failed pass reports nothing but the rest of the
        # sweep (and the CLI's exit 0) is unaffected.
        assert report.relatedness_clusters == []

    def test_config_opt_in_enables_it_with_no_explicit_kwarg(
        self, monkeypatch,
    ) -> None:
        # #4435 review: this must be reachable in production with no
        # caller passing `discover_relatedness_clusters_sweep` at all —
        # `coord drive-queue sweep` (absent `--relatedness-clusters`)
        # doesn't — so `board_doctor.discover_relatedness_clusters: true`
        # in coordinator.yml alone must be enough to arm it.
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([], Board()),
        )
        fake_result = [{
            "repo": "acme/widgets", "issue_numbers": [20, 21],
            "confidence": 0.8, "rationale": "2 issues cluster", "alerted": True,
        }]
        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")],
            machines=[],
            board_doctor=BoardDoctorConfig(discover_relatedness_clusters=True),
        )

        report = board_doctor_mod.run_sweep(
            config=config,
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False, auto_close_already_done=False,
            relatedness_cluster_sweep=lambda **_kw: fake_result,
        )

        assert report.relatedness_clusters == fake_result

    def test_an_explicit_false_kwarg_overrides_a_true_config(
        self, monkeypatch,
    ) -> None:
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([], Board()),
        )

        def never_call(**_kwargs):
            raise AssertionError(
                "an explicit discover_relatedness_clusters_sweep=False "
                "kwarg must win over a True config value"
            )

        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")],
            machines=[],
            board_doctor=BoardDoctorConfig(discover_relatedness_clusters=True),
        )

        report = board_doctor_mod.run_sweep(
            config=config,
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False, auto_close_already_done=False,
            discover_relatedness_clusters_sweep=False,
            relatedness_cluster_sweep=never_call,
        )

        assert report.relatedness_clusters == []


def test_run_pending_upstream_gap_verify_sweep_delegates_to_upstream_gaps(
    monkeypatch,
) -> None:
    """#4481: the thin seam forwards *config*/*dry_run* unchanged to
    :func:`coord.upstream_gaps.run_pending_gap_verify_sweep` — the same
    "sweep calls into the module that owns the shape" wiring
    :func:`_process_upstream_gaps_for_followthrough` already uses."""
    import coord.board_doctor as board_doctor_mod
    import coord.upstream_gaps as upstream_gaps_mod

    seen: dict[str, Any] = {}

    def fake(*, config, dry_run):
        seen["config"] = config
        seen["dry_run"] = dry_run
        return [{"repo": "quadraui", "issue": 501}]

    monkeypatch.setattr(upstream_gaps_mod, "run_pending_gap_verify_sweep", fake)
    config = Config(repos=[], machines=[])

    result = board_doctor_mod.run_pending_upstream_gap_verify_sweep(
        dry_run=True, config=config,
    )

    assert result == [{"repo": "quadraui", "issue": 501}]
    assert seen == {"config": config, "dry_run": True}


class TestRunSweepVerifiesPendingUpstreamGaps:
    """#4481: ``run_sweep`` wires the pending upstream-gap verification
    sweep in the same advisory, kill-switched way it already wires
    :func:`sweep_predicted_after_edges`/:func:`sweep_merged_partial_
    dependent_holds` — a standalone pass over the live queue, never
    through the StuckRow/queue_diagnose cause-tier pipeline."""

    def _run_sweep_with_no_rows(self, monkeypatch, **overrides):
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([], Board()),
        )
        config = Config(repos=[], machines=[])
        return board_doctor_mod.run_sweep(
            config=config,
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False, auto_close_already_done=False,
            **overrides,
        )

    def test_default_on_reports_the_sweeps_own_result(self, monkeypatch) -> None:
        fake_result = [{
            "repo": "quadraui", "issue": 501, "downstream_repo": "vimcode",
            "downstream_issue": 42, "action": "queued", "detail": "confirmed real",
        }]

        report = self._run_sweep_with_no_rows(
            monkeypatch, pending_upstream_gap_verify_sweep=lambda **_kw: fake_result,
        )

        assert report.pending_upstream_gap_verify == fake_result

    def test_dry_run_is_threaded_through(self, monkeypatch) -> None:
        seen: dict[str, Any] = {}

        def fake_sweep(*, dry_run, config):
            seen["dry_run"] = dry_run
            return []

        self._run_sweep_with_no_rows(
            monkeypatch, dry_run=True, pending_upstream_gap_verify_sweep=fake_sweep,
        )

        assert seen["dry_run"] is True

    def test_explicit_false_disables_the_pass(self, monkeypatch) -> None:
        def never_call(**_kwargs):
            raise AssertionError(
                "run_sweep must not call the pending upstream-gap verify "
                "sweep when verify_pending_upstream_gaps=False"
            )

        report = self._run_sweep_with_no_rows(
            monkeypatch,
            verify_pending_upstream_gaps=False,
            pending_upstream_gap_verify_sweep=never_call,
        )

        assert report.pending_upstream_gap_verify == []

    def test_a_failure_is_advisory_and_never_sinks_the_report(self, monkeypatch) -> None:
        def boom(**_kw):
            raise RuntimeError("daemon unreachable")

        report = self._run_sweep_with_no_rows(
            monkeypatch, pending_upstream_gap_verify_sweep=boom,
        )

        assert report.pending_upstream_gap_verify == []

    def test_mechanical_causes_filter_skips_the_pass(self, monkeypatch) -> None:
        def never_call(**_kwargs):
            raise AssertionError(
                "a mechanical_causes-filtered call must never pay for this "
                "sweep's own extra queue read"
            )

        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([], Board()),
        )
        config = Config(repos=[], machines=[])

        report = board_doctor_mod.run_sweep(
            config=config,
            mechanical_causes=frozenset({queue_diagnose.CAUSE_UNKNOWN}),
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False, auto_close_already_done=False,
            pending_upstream_gap_verify_sweep=never_call,
        )

        assert report.pending_upstream_gap_verify == []


class TestRunSweepHealsStuckFinalizingRows:
    """#4556 review: `run_stuck_finalizing_heal_sweep` had no caller outside
    its own tests — this is the wiring that actually puts it on the fleet's
    clock. `run_sweep` is the production entry point `coord drive-queue
    sweep` calls with no overrides, so this class proves every plain
    (non-mechanical) round now runs the heal too, same advisory,
    best-effort shape as `TestRunSweepVerifiesPendingUpstreamGaps` above."""

    def _run_sweep_with_no_rows(self, monkeypatch, *, config=None, **overrides):
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_collect_rows_with_board",
            lambda **_: ([], Board()),
        )
        if config is None:
            config = Config(repos=[], machines=[])
        return board_doctor_mod.run_sweep(
            config=config,
            auto_refile=False, followthrough=False,
            drop_predicted_after_edges=False, hold_merged_partial_dependents=False,
            conflict_fix_ceiling_requeue=False, config_drift_autofix_apply=False,
            base_sync_fix_ceiling_dispatch=False, auto_close_already_done=False,
            **overrides,
        )

    def test_default_on_reports_the_sweeps_own_result(self, monkeypatch) -> None:
        fake_result = [{
            "repo": "acme/widgets", "issue": 40, "assignment_id": "st1",
            "action": "drove status to terminal via mark_notified",
            "detail": "size-triage leg wedged at status='finalizing'",
        }]

        report = self._run_sweep_with_no_rows(
            monkeypatch, stuck_finalizing_heal_sweep=lambda **_kw: fake_result,
        )

        assert report.stuck_finalizing_healed == fake_result

    def test_dry_run_is_threaded_through(self, monkeypatch) -> None:
        seen: dict[str, Any] = {}

        def fake_sweep(*, config, dry_run):
            seen["dry_run"] = dry_run
            return []

        self._run_sweep_with_no_rows(
            monkeypatch, dry_run=True, stuck_finalizing_heal_sweep=fake_sweep,
        )

        assert seen["dry_run"] is True

    def test_mechanical_causes_filter_skips_the_pass(self, monkeypatch) -> None:
        def never_call(**_kwargs):
            raise AssertionError(
                "a mechanical_causes-filtered call must never run the "
                "stuck-finalizing heal — that pass is not one of "
                "board_doctor_policy.mechanical_causes()"
            )

        report = self._run_sweep_with_no_rows(
            monkeypatch,
            mechanical_causes=frozenset({queue_diagnose.CAUSE_UNKNOWN}),
            stuck_finalizing_heal_sweep=never_call,
        )

        assert report.stuck_finalizing_healed == []

    def test_a_failure_is_advisory_and_never_sinks_the_report(self, monkeypatch) -> None:
        def boom(**_kw):
            raise RuntimeError("daemon unreachable")

        report = self._run_sweep_with_no_rows(
            monkeypatch, stuck_finalizing_heal_sweep=boom,
        )

        assert report.stuck_finalizing_healed == []

    def test_config_flag_off_disables_the_real_default_sweep(self, monkeypatch) -> None:
        """#4556 review: `auto_heal_stuck_finalizing=False` (mirroring
        `auto_heal_stuck_test_state`) must reach the REAL default
        `run_stuck_finalizing_heal_sweep`, not just an injected stand-in —
        this exercises that function's own config gate, not `run_sweep`'s
        plumbing around it."""
        import coord.board_doctor as board_doctor_mod

        monkeypatch.setattr(
            board_doctor_mod, "_build_board_once", lambda: Board(active=[], completed=[]),
        )

        def never_call(*_a, **_kw):
            raise AssertionError(
                "auto_heal_stuck_finalizing=False must stop this before "
                "coord.diagnose.sweep_stuck_finalizing_rows is ever reached"
            )

        monkeypatch.setattr(
            "coord.diagnose.sweep_stuck_finalizing_rows", never_call,
        )
        config = Config(repos=[], machines=[])
        config.pipeline.auto_heal_stuck_finalizing = False

        report = self._run_sweep_with_no_rows(monkeypatch, config=config)

        assert report.stuck_finalizing_healed == []


class TestOpenPrStallRows:
    """coord.board_doctor.open_pr_stall_rows -- the impure collector for
    the open-PR stall sweep: walks every configured repo's open PRs on an
    issue-{N}-* branch and classifies the ones whose drive-queue row is a
    terminal failure, skipping anything the merge queue already owns and
    anything with no drive-queue assignment at all."""

    @staticmethod
    def _config(*repos: Repo) -> Config:
        return Config(
            repos=list(repos) or [Repo(name="acme/widgets", github="acme/widgets")],
            machines=[],
        )

    @staticmethod
    def _wrapped_drive_exit_reason(
        repo: str, issue: int, inner_reason: str, *, exit_code: int = 1,
    ) -> str:
        """Builds a REAL drive-queue ``last_reason`` by calling
        `coord.drive.Driver._drive_exit_summary` itself (#4454 review round
        1), rather than hand-typing the ``f"drive exited for {ident}
        (exit_code=...): {message}"`` envelope — a hand-typed copy is
        exactly what let an earlier round of this test seed a shape no
        real drive-queue row ever has (the CI prefix at position 0,
        instead of mid-string)."""
        from coord.drive import Driver, DriveOptions  # noqa: PLC0415

        driver = Driver(
            repo=repo, issue=issue,
            opts=DriveOptions(machine="precision", poll=1.0),
            config=None,
        )
        driver._last_exit_message = inner_reason
        summary, _details = driver._drive_exit_summary(exit_code, None)
        return summary

    def test_a_terminal_failure_with_no_reason_is_classified_no_reason(self) -> None:
        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 10, "title": "x", "headRefName": "issue-501-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": "",
            },
            queue_items=[],
        )

        assert len(rows) == 1
        assert rows[0].key == "acme/widgets#501"
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_NO_REASON
        assert rows[0].fresh is True
        assert rows[0].evidence == ("pr=#10",)

    def test_a_terminal_failure_with_a_reason_is_classified_with_reason(self) -> None:
        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 11, "title": "x", "headRefName": "issue-502-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": "out of disk space",
            },
            queue_items=[],
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_WITH_REASON
        assert rows[0].evidence == ("pr=#11", "out of disk space")

    def test_a_reason_less_failure_already_redispatched_is_classified_exhausted(
        self,
    ) -> None:
        """A reason-less terminal failure whose
        *already_redispatched* check reports the row's one bounded
        re-dispatch as already spent is classified
        ``CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED`` — paged, not
        auto-dispatched again — regardless of what the generic
        board-doctor convergence counter (which the hourly sweep's
        ``clear_absent_rows`` can wipe) currently reads."""
        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 18, "title": "x", "headRefName": "issue-508-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": "",
            },
            queue_items=[],
            already_redispatched=lambda repo, issue: True,
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED
        assert rows[0].evidence[0] == "pr=#18"
        assert "already auto-redispatched" in rows[0].evidence[1]

    def test_a_terminal_failure_with_a_verdictless_ci_reason_is_classified_ci_rerun(
        self,
    ) -> None:
        """#4454: a `CI infra:` reading (every failing check verdictless
        — says nothing about the code, i.e. unrelated to the diff) is a
        CI-rerun candidate, not a plain human-paged
        ``CAUSE_OPEN_PR_STALL_WITH_REASON`` — even wrapped in the REAL
        ``drive exited for ... (exit_code=...): ...`` envelope a terminal
        drive-queue row actually carries (review round 1: a hand-typed
        bare-prefix reason never occurs in production)."""
        from coord.merge_queue import CI_INFRA_PREFIX

        inner = f"{CI_INFRA_PREFIX} windows (cancelled) — no verdict about the code"
        reason = self._wrapped_drive_exit_reason("acme/widgets", 901, inner)
        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 30, "title": "x", "headRefName": "issue-901-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": reason,
            },
            queue_items=[],
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_CI_RERUN
        assert rows[0].evidence == ("pr=#30", reason)

    def test_a_terminal_failure_with_a_plain_ci_failed_reason_is_classified_ci_rerun(
        self,
    ) -> None:
        """#4454: a plain terminal `CI failed:` reading — the quadraui#1942
        release-ordering shape, where the failing job ran but for a reason
        outside the diff entirely — is the SAME CI-rerun candidate as the
        verdictless shape above, also wrapped in the real drive-exit
        envelope."""
        from coord.merge_queue import CI_FAILED_PREFIX

        inner = f"{CI_FAILED_PREFIX} cargo publish --dry-run (failure)"
        reason = self._wrapped_drive_exit_reason("acme/widgets", 902, inner)
        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 31, "title": "x", "headRefName": "issue-902-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": reason,
            },
            queue_items=[],
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_CI_RERUN
        assert rows[0].evidence == ("pr=#31", reason)

    def test_a_ci_rerun_already_redispatched_is_classified_exhausted(self) -> None:
        from coord.merge_queue import CI_FAILED_PREFIX

        inner = f"{CI_FAILED_PREFIX} checks failed: windows"
        reason = self._wrapped_drive_exit_reason("acme/widgets", 903, inner)
        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 32, "title": "x", "headRefName": "issue-903-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": reason,
            },
            queue_items=[],
            ci_already_redispatched=lambda repo, issue: True,
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_CI_RERUN_EXHAUSTED
        assert rows[0].evidence[0] == "pr=#32"
        assert "already auto-reran CI once" in rows[0].evidence[-1]

    def test_a_quadraui_1942_shaped_reason_is_classified_ci_rerun(self) -> None:
        """#4454 review round 1: the parent issue's OWN quoted stall shape
        (quadraui#1942's release-ordering `cargo publish --dry-run`
        failure, reaching the drive-queue row wrapped by
        `Driver._drive_exit_summary`, never as a bare `CI failed:` prefix
        at position 0) must classify as a CI-rerun candidate — the exact
        production input the earlier (now-fixed) `startswith`-based
        classifier could never match."""
        from coord.merge_queue import CI_FAILED_PREFIX

        inner = f"{CI_FAILED_PREFIX} cargo publish --dry-run (failure)"
        reason = self._wrapped_drive_exit_reason(
            "quadraui/quadraui", 1942, inner, exit_code=4,
        )
        assert reason.startswith("drive exited for quadraui/quadraui#1942")
        assert not reason.startswith(CI_FAILED_PREFIX)
        assert CI_FAILED_PREFIX in reason

        rows = open_pr_stall_rows(
            self._config(Repo(name="quadraui/quadraui", github="quadraui/quadraui")),
            list_open_prs=lambda repo: [
                {"number": 99, "title": "x", "headRefName": "issue-1942-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": reason,
            },
            queue_items=[],
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_CI_RERUN

    def test_a_row_already_live_in_the_merge_queue_is_skipped(self) -> None:
        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 12, "title": "x", "headRefName": "issue-503-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": "",
            },
            queue_items=[
                SimpleNamespace(repo_name="acme/widgets", issue_number=503, state="pending"),
            ],
        )

        assert rows == []

    def test_a_pr_with_no_drive_queue_row_but_an_existing_assignment_is_skipped(
        self,
    ) -> None:
        """A drive-queue row can go missing (pruned, or removed by hand)
        while a real `coord` board assignment for the issue still exists
        somewhere (active or completed) — that is a DIFFERENT fact from
        #4455's "opened outside `coord` entirely" shape, so this sweep
        leaves it alone rather than adopting on top of an existing row."""
        existing = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=504,
            issue_title="t", assignment_id="work-504", type="work",
            status="done", branch="issue-504-fix", dispatched_at=1.0,
        )
        board = Board(active=[], completed=[existing])

        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 13, "title": "x", "headRefName": "issue-504-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: None,
            queue_items=[],
            board=board,
        )

        assert rows == []

    def test_a_pr_with_only_a_size_triage_assignment_is_still_adoptable(
        self,
    ) -> None:
        """#4463 live case (quadraui#3636): the issue's ONLY board row is a
        `size-triage` leg — read-only, never pushes code, and done on a
        DIFFERENT branch (`issue-{N}-size-triage-...`) than the PR this
        sweep is looking at. That must not count as "already tracked" —
        otherwise the issue is permanently unadoptable even though nothing
        real has claimed the PR's actual branch."""
        config = self._config(
            Repo(name="acme/widgets", github="acme/widgets"),
        )
        config.machines.append(
            Machine(name="laptop", host="laptop.tail", repos=["acme/widgets"]),
        )
        size_triage = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=504,
            issue_title="t", assignment_id="triage-504", type="size-triage",
            status="done", branch="issue-504-size-triage-widget",
            dispatched_at=1.0,
        )
        board = Board(active=[], completed=[size_triage])

        rows = open_pr_stall_rows(
            config,
            list_open_prs=lambda repo: [
                {"number": 13, "title": "fix the thing", "headRefName": "issue-504-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: None,
            queue_items=[],
            board=board,
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT
        assert rows[0].key == "acme/widgets#504"

    def test_a_pr_with_a_work_like_assignment_on_a_different_branch_is_still_adoptable(
        self,
    ) -> None:
        """A work-like row DOES exist for this issue, but it tracks a
        different branch than the open PR — it is real work, just not a
        claim on *this* branch, so the PR is still adoptable (#4463)."""
        config = self._config(
            Repo(name="acme/widgets", github="acme/widgets"),
        )
        config.machines.append(
            Machine(name="laptop", host="laptop.tail", repos=["acme/widgets"]),
        )
        other_branch_work = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=504,
            issue_title="t", assignment_id="work-old-504", type="work",
            status="done", branch="issue-504-an-older-attempt", dispatched_at=1.0,
        )
        board = Board(active=[], completed=[other_branch_work])

        rows = open_pr_stall_rows(
            config,
            list_open_prs=lambda repo: [
                {"number": 13, "title": "fix the thing", "headRefName": "issue-504-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: None,
            queue_items=[],
            board=board,
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT
        assert rows[0].key == "acme/widgets#504"

    def test_a_pr_with_no_drive_queue_row_and_no_assignment_is_adoptable(
        self,
    ) -> None:
        """#4455: a PR on an `issue-{N}-*` branch with NO `coord` board
        assignment at all (the claude-coordinator #4446/#4448 shape) is
        classified as mechanically adoptable once a configured machine can
        work on the repo."""
        config = self._config(
            Repo(name="acme/widgets", github="acme/widgets"),
        )
        config.machines.append(
            Machine(name="laptop", host="laptop.tail", repos=["acme/widgets"]),
        )

        rows = open_pr_stall_rows(
            config,
            list_open_prs=lambda repo: [
                {"number": 13, "title": "fix the thing", "headRefName": "issue-504-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: None,
            queue_items=[],
            board=Board(active=[], completed=[]),
        )

        assert len(rows) == 1
        assert rows[0].key == "acme/widgets#504"
        assert rows[0].state == "unassigned"
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT
        assert rows[0].evidence[0] == "pr=#13"
        assert "branch=issue-504-fix" in rows[0].evidence
        assert "title=fix the thing" in rows[0].evidence

    def test_a_pr_with_no_drive_queue_row_and_no_capable_machine_is_unadoptable(
        self,
    ) -> None:
        """The SAME no-assignment shape, but no configured machine declares
        the repo in its own `repos` — adoption is not mechanically possible,
        so this reads straight to the paged, not auto-actionable, cause."""
        rows = open_pr_stall_rows(
            self._config(),  # no machines configured at all
            list_open_prs=lambda repo: [
                {"number": 14, "title": "x", "headRefName": "issue-505-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: None,
            queue_items=[],
            board=Board(active=[], completed=[]),
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_UNADOPTABLE
        assert rows[0].evidence[0] == "pr=#14"
        assert "no configured machine" in rows[0].evidence[1]

    def test_a_fork_pr_is_never_classified_as_adoptable(self) -> None:
        """#4455 review: `headRefName` is just the bare branch name — a PR
        from a fork can still be named `issue-{N}-*` by coincidence, but
        its branch lives on the fork, not this repo's own remote. Even
        with a capable machine configured, `isCrossRepository=true` must
        route this to the paged, cross-repo cause, never the adoptable
        one — adoption must never run against an outside contributor's
        diff."""
        config = self._config(
            Repo(name="acme/widgets", github="acme/widgets"),
        )
        config.machines.append(
            Machine(name="laptop", host="laptop.tail", repos=["acme/widgets"]),
        )

        rows = open_pr_stall_rows(
            config,
            list_open_prs=lambda repo: [
                {
                    "number": 15, "title": "fork fix",
                    "headRefName": "issue-506-fix", "isCrossRepository": True,
                },
            ],
            get_drive_queue_entry=lambda repo, issue: None,
            queue_items=[],
            board=Board(active=[], completed=[]),
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_CROSS_REPO
        assert rows[0].evidence[0] == "pr=#15"
        assert "fork" in rows[0].evidence[1]

    def test_a_non_failed_row_is_not_yet_classified_by_this_sweep(self) -> None:
        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 14, "title": "x", "headRefName": "issue-505-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_BLOCKED, "last_reason": "",
            },
            queue_items=[],
        )

        assert rows == []

    def test_a_branch_not_named_for_an_issue_is_ignored(self) -> None:
        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 15, "title": "x", "headRefName": "release-branch"},
            ],
            get_drive_queue_entry=lambda repo, issue: (_ for _ in ()).throw(
                AssertionError("must never look up a non-issue branch")
            ),
            queue_items=[],
        )

        assert rows == []

    def test_an_unreachable_repo_is_skipped_without_sinking_the_whole_walk(self) -> None:
        config = self._config(
            Repo(name="acme/broken", github="acme/broken"),
            Repo(name="acme/widgets", github="acme/widgets"),
        )

        def _list(repo):
            if repo == "acme/broken":
                raise RuntimeError("gh: rate limited")
            return [{"number": 16, "title": "x", "headRefName": "issue-506-fix"}]

        rows = open_pr_stall_rows(
            config,
            list_open_prs=_list,
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": "",
            },
            queue_items=[],
        )

        assert len(rows) == 1
        assert rows[0].key == "acme/widgets#506"

    @staticmethod
    def _work_and_dead_review(
        issue_number: int, *, failure_reason: str, review_verdict: str | None = None,
    ) -> tuple[Assignment, Assignment]:
        work = Assignment(
            machine_name="m1", repo_name="acme/widgets", issue_number=issue_number,
            issue_title="t", assignment_id=f"work-{issue_number}", type="work",
            status="done", branch=f"issue-{issue_number}-fix", dispatched_at=1.0,
        )
        review = Assignment(
            machine_name="m2", repo_name="acme/widgets", issue_number=issue_number,
            issue_title="t", assignment_id=f"review-{issue_number}", type="review",
            status="failed", review_of_assignment_id=work.assignment_id,
            failure_reason=failure_reason, review_verdict=review_verdict,
            dispatched_at=2.0,
        )
        return work, review

    def test_a_non_terminal_row_with_a_review_killed_by_infra_is_classified_review_infra_error(
        self,
    ) -> None:
        work, review = self._work_and_dead_review(
            701, failure_reason="No space left on device",
        )
        board = Board(active=[], completed=[work, review])

        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 19, "title": "x", "headRefName": "issue-701-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_WAITING, "last_reason": "",
            },
            queue_items=[],
            board=board,
        )

        assert len(rows) == 1
        assert rows[0].key == "acme/widgets#701"
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR
        assert rows[0].evidence[0] == "pr=#19"
        assert "review-701 failed" in rows[0].evidence[1]

    def test_a_review_infra_error_already_redispatched_is_classified_exhausted(
        self,
    ) -> None:
        work, review = self._work_and_dead_review(
            702, failure_reason="ENOSPC",
        )
        board = Board(active=[], completed=[work, review])

        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 20, "title": "x", "headRefName": "issue-702-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_WAITING, "last_reason": "",
            },
            queue_items=[],
            board=board,
            review_already_redispatched=lambda repo, issue: True,
        )

        assert len(rows) == 1
        assert rows[0].cause == CAUSE_OPEN_PR_STALL_REVIEW_REDISPATCH_EXHAUSTED
        assert "already auto-redispatched this review once" in rows[0].evidence[-1]

    def test_a_dead_review_that_failed_for_a_work_reason_is_not_classified(self) -> None:
        """A review that died with a plain work-failure summary (no
        environmental signal `coord.failure_class.classify_failure`
        recognises) is a human's content problem, not this sweep's."""
        work, review = self._work_and_dead_review(
            703, failure_reason="the reviewer posted substantive findings "
            "then the connection to github.com timed out before it could "
            "record REVIEW_VERDICT",
        )
        board = Board(active=[], completed=[work, review])

        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 21, "title": "x", "headRefName": "issue-703-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_WAITING, "last_reason": "",
            },
            queue_items=[],
            board=board,
        )

        assert rows == []

    def test_a_review_already_carrying_a_verdict_is_not_classified(self) -> None:
        """The MOST RECENT review for the issue already reached a verdict
        -- even though its own `status` happens to be `"failed"` (a stale
        row shape this sweep must not misread) -- so there is nothing dead
        to re-dispatch."""
        work, review = self._work_and_dead_review(
            704, failure_reason="No space left on device",
            review_verdict="request-changes",
        )
        board = Board(active=[], completed=[work, review])

        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 22, "title": "x", "headRefName": "issue-704-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_WAITING, "last_reason": "",
            },
            queue_items=[],
            board=board,
        )

        assert rows == []

    def test_an_older_dead_review_superseded_by_a_newer_one_is_not_reclassified(
        self,
    ) -> None:
        work, dead_review = self._work_and_dead_review(
            705, failure_reason="No space left on device",
        )
        newer_review = Assignment(
            machine_name="m3", repo_name="acme/widgets", issue_number=705,
            issue_title="t", assignment_id="review-705-retry", type="review",
            status="done", review_of_assignment_id=work.assignment_id,
            review_verdict="approve", dispatched_at=5.0,
        )
        board = Board(active=[], completed=[work, dead_review, newer_review])

        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 23, "title": "x", "headRefName": "issue-705-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_WAITING, "last_reason": "",
            },
            queue_items=[],
            board=board,
        )

        assert rows == []

    def test_a_row_with_no_review_assignment_at_all_is_not_classified(self) -> None:
        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 24, "title": "x", "headRefName": "issue-706-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_WAITING, "last_reason": "",
            },
            queue_items=[],
            board=Board(active=[], completed=[]),
        )

        assert rows == []

    def test_a_done_row_is_never_classified_review_infra_even_with_a_dead_review(
        self,
    ) -> None:
        """#4453 review (blocking): ``STATE_DONE`` means merged or
        issue-closed, not "the work leg itself finished" -- a row already
        in that state is excluded exactly like
        :func:`coord.drive_queue.may_dispatch_rework` excludes it, even
        when the board shape underneath (an unresolved work leg behind a
        dead review) would otherwise match."""
        work, review = self._work_and_dead_review(
            707, failure_reason="No space left on device",
        )
        board = Board(active=[], completed=[work, review])

        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 26, "title": "x", "headRefName": "issue-707-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_DONE, "last_reason": "",
            },
            queue_items=[],
            board=board,
        )

        assert rows == []

    def test_a_row_whose_latest_work_leg_already_has_a_verdict_is_not_classified(
        self,
    ) -> None:
        """A stale `failed` review row behind a work leg that already
        carries a propagated verdict (a later, successful review round)
        must not resurrect the dead one -- the pipeline has already moved
        on."""
        work, review = self._work_and_dead_review(
            708, failure_reason="No space left on device",
        )
        work.review_verdict = "approve"
        board = Board(active=[], completed=[work, review])

        rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 27, "title": "x", "headRefName": "issue-708-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_WAITING, "last_reason": "",
            },
            queue_items=[],
            board=board,
        )

        assert rows == []


class _FakeReviewDispatchHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeReviewDispatchHTTPClient:
    """Stands in for the `httpx.Client` :func:`coord.review.dispatch_review`
    would otherwise use for its real agent `/assign` POST — the ONE live
    network call left once every other optional fetcher is given an
    in-memory stub, matching the recipe `tests/test_review.py` already
    uses for its own non-refusal `dispatch_review` coverage."""

    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.calls: list[tuple[str, dict]] = []

    def post(self, url: str, *, json: dict, timeout: float):
        self.calls.append((url, json))
        return _FakeReviewDispatchHTTPResponse(self._payload)


class TestOpenPrStallReviewRedispatchRealDispatchChain:
    """#4453 review (blocking): the review-infra-error classification must
    never disagree with the REAL refusal gate the actual dispatch path
    consults — :func:`coord.drive_queue.may_dispatch_rework`, reached via
    :func:`coord.board_doctor_permissions.sweep_restage` ->
    :func:`coord.review.dispatch_review`. Every other test in this module
    covering :data:`CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR`'s dispatch
    side monkeypatches `sweep_restage`/`dispatch_review` wholesale, which
    would have passed unchanged even with the old `STATE_DONE`-gated,
    permanently-self-defeating classifier this class guards against
    regressing to. These two tests run the REAL chain end to end,
    stubbing only the drive-queue DB read and (for the dispatching case)
    the final agent HTTP POST."""

    @staticmethod
    def _config() -> Config:
        return Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets", default_branch="main")],
            machines=[
                Machine(
                    name="laptop", host="laptop.tail", capabilities=["python"],
                    repos=["acme/widgets"], repo_paths={"acme/widgets": "/work/widgets"},
                ),
                Machine(
                    name="server", host="server.tail", capabilities=["python"],
                    repos=["acme/widgets"], repo_paths={"acme/widgets": "/srv/widgets"},
                ),
            ],
        )

    @staticmethod
    def _work(issue_number: int) -> Assignment:
        return Assignment(
            machine_name="laptop", repo_name="acme/widgets", issue_number=issue_number,
            issue_title="t", assignment_id=f"work-{issue_number}", type="work",
            status="done", branch=f"issue-{issue_number}-fix", test_state="passed",
            dispatched_at=1.0, finished_at=2.0,
        )

    def test_a_merged_done_row_is_refused_by_the_real_dispatch_chain(
        self, monkeypatch,
    ) -> None:
        """A drive-queue row already `STATE_DONE` (merged/issue-closed)
        must refuse all the way through `sweep_restage` -> the real
        `dispatch_review` -> the real `may_dispatch_rework` -- never
        reaching the atomic dispatch claim, let alone an agent POST."""
        from coord.board_doctor_permissions import sweep_restage
        from coord.drive_queue import STATE_DONE

        config = self._config()
        work = self._work(740)
        board = Board(active=[], completed=[work])

        monkeypatch.setattr(
            "coord.state.get_drive_queue_entry",
            lambda repo, issue: {
                "repo_name": repo, "issue_number": issue, "state": STATE_DONE,
            },
        )

        result = sweep_restage("acme/widgets", 740, board, config, stage="review")

        assert result["restaged"] is False
        assert "made no dispatch" in result["detail"]
        assert "done" in (work.review_dispatch_reason or "")

    def test_a_non_done_row_actually_dispatches_through_the_real_chain(
        self, monkeypatch,
    ) -> None:
        """The SAME shape, but with a drive-queue row that is NOT
        `STATE_DONE` (the actual open-PR-stall shape this sweep exists
        for) -- `may_dispatch_rework` must let it through, and a review
        assignment actually gets dispatched."""
        from coord.drive_queue import STATE_WAITING
        from coord.review import dispatch_review

        config = self._config()
        work = self._work(741)
        board = Board(active=[], completed=[work])

        monkeypatch.setattr(
            "coord.state.get_drive_queue_entry",
            lambda repo, issue: {
                "repo_name": repo, "issue_number": issue, "state": STATE_WAITING,
            },
        )

        client = _FakeReviewDispatchHTTPClient({"id": "review-id-741"})
        result = dispatch_review(
            work, board, config,
            http_client=client,
            pr_lookup=lambda repo_github, **kw: {
                "number": 42, "url": "https://github.com/acme/widgets/pull/42",
                "existed": True,
            },
            claude_md_reader=lambda p: "# Project rules\n",
            issue_body_fetcher=lambda repo, num: "issue body text",
            now=123.0,
            remote_branch_checker=lambda repo, branch: True,
        )

        assert result is not None
        assert result.type == "review"
        assert result.assignment_id == "review-id-741"
        assert len(client.calls) == 1


class TestRunOpenPrStallSweep:
    """coord.board_doctor.run_open_pr_stall_sweep -- the dispatch half:
    a reason-less terminal failure gets ONE bounded auto re-dispatch; a
    repeat occurrence of the SAME cause, or one that carries a recorded
    reason, is paged instead."""

    def test_no_reason_cause_is_auto_dispatched_once(self) -> None:
        row = _row("acme/widgets#601", CAUSE_OPEN_PR_STALL_NO_REASON, fresh=True)
        redispatched: list[str] = []

        report = run_open_pr_stall_sweep(
            [row],
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_NO_REASON: (
                    lambda r: redispatched.append(r.key) or True
                ),
            },
            alert_dispatcher=lambda r: (_ for _ in ()).throw(
                AssertionError("must not page on the first occurrence")
            ),
        )

        assert redispatched == ["acme/widgets#601"]
        assert [d.action for d in report.decisions] == ["auto-dispatch"]

    def test_with_reason_cause_is_paged_not_redispatched(self) -> None:
        row = _row("acme/widgets#602", CAUSE_OPEN_PR_STALL_WITH_REASON, fresh=True)
        paged: list[str] = []

        report = run_open_pr_stall_sweep(
            [row],
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_NO_REASON: lambda r: (_ for _ in ()).throw(
                    AssertionError("must never auto-dispatch a with-reason row")
                ),
            },
            alert_dispatcher=lambda r: paged.append(r.key) or True,
        )

        assert paged == ["acme/widgets#602"]
        assert [d.action for d in report.decisions] == ["alert"]

    def test_a_second_consecutive_occurrence_is_paged_instead_of_redispatched_again(
        self,
    ) -> None:
        row = _row("acme/widgets#603", CAUSE_OPEN_PR_STALL_NO_REASON, fresh=True)
        redispatched: list[str] = []
        paged: list[str] = []
        kwargs = dict(
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_NO_REASON: (
                    lambda r: redispatched.append(r.key) or True
                ),
            },
            alert_dispatcher=lambda r: paged.append(r.key) or True,
        )

        first = run_open_pr_stall_sweep([row], **kwargs)
        second = run_open_pr_stall_sweep([row], **kwargs)

        assert redispatched == ["acme/widgets#603"]
        assert paged == ["acme/widgets#603"]
        assert [d.action for d in first.decisions] == ["auto-dispatch"]
        assert [d.action for d in second.decisions] == ["alert"]

    def test_dry_run_dispatches_nothing(self) -> None:
        row = _row("acme/widgets#604", CAUSE_OPEN_PR_STALL_NO_REASON, fresh=True)
        called: list[str] = []

        report = run_open_pr_stall_sweep(
            [row],
            dry_run=True,
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_NO_REASON: lambda r: called.append(r.key) or True,
            },
        )

        assert called == []
        assert [d.action for d in report.decisions] == ["auto-dispatch"]
        assert report.dry_run is True

    def test_default_redispatcher_delegates_to_sweep_drive_queue_requeue(
        self, monkeypatch,
    ) -> None:
        from coord import board_doctor_permissions

        calls: list[tuple[str, int]] = []

        def _fake_requeue(repo_name, issue_number, **kwargs):
            calls.append((repo_name, issue_number))
            return {"requeued": True, "entry_id": 1, "removal": None, "detail": "ok"}

        monkeypatch.setattr(
            board_doctor_permissions, "sweep_drive_queue_requeue", _fake_requeue,
        )
        row = _row("acme/widgets#605", CAUSE_OPEN_PR_STALL_NO_REASON, fresh=True)

        report = run_open_pr_stall_sweep([row])

        assert calls == [("acme/widgets", 605)]
        assert [d.action for d in report.decisions] == ["auto-dispatch"]

    def test_default_redispatcher_reports_a_noop_when_requeue_refuses(
        self, monkeypatch,
    ) -> None:
        from coord import board_doctor_permissions

        monkeypatch.setattr(
            board_doctor_permissions, "sweep_drive_queue_requeue",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("deploy gate fired")),
        )
        row = _row("acme/widgets#607", CAUSE_OPEN_PR_STALL_NO_REASON, fresh=True)

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

    def test_default_pager_records_an_audit_row_naming_the_reason(
        self, monkeypatch,
    ) -> None:
        from coord import audit as audit_mod

        recorded: list[dict] = []
        monkeypatch.setattr(
            audit_mod, "record_audit", lambda **kwargs: recorded.append(kwargs),
        )
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#606", state=STATE_FAILED,
            cause=CAUSE_OPEN_PR_STALL_WITH_REASON, confidence="high",
            evidence=("pr=#17", "disk full"), fresh=True,
        )

        report = run_open_pr_stall_sweep([row])

        assert len(recorded) == 1
        assert "disk full" in recorded[0]["summary"]
        assert recorded[0]["repo"] == "acme/widgets"
        assert recorded[0]["issue"] == 606
        assert [d.action for d in report.decisions] == ["alert"]

    def test_default_redispatch_records_a_durable_audit_marker_on_success(
        self, monkeypatch,
    ) -> None:
        """The marker :func:`open_pr_stall_rows`'s default
        *already_redispatched* check reads back — see the big durability
        regression below for why this has to be an audit row rather than
        the generic convergence counter."""
        from coord import board_doctor_permissions

        monkeypatch.setattr(
            board_doctor_permissions, "sweep_drive_queue_requeue",
            lambda *a, **k: {"requeued": True, "entry_id": 1, "removal": None, "detail": "ok"},
        )
        row = _row("acme/widgets#608", CAUSE_OPEN_PR_STALL_NO_REASON, fresh=True)

        run_open_pr_stall_sweep([row])

        from coord.audit import query_audit_log

        result = query_audit_log(
            event_type="open_pr_stall_redispatched", repo="acme/widgets", issue=608,
        )
        assert len(result["entries"]) == 1

    def test_default_redispatch_records_nothing_on_a_noop(self, monkeypatch) -> None:
        from coord import board_doctor_permissions

        monkeypatch.setattr(
            board_doctor_permissions, "sweep_drive_queue_requeue",
            lambda *a, **k: {"requeued": False, "entry_id": None, "removal": None, "detail": "gone"},
        )
        row = _row("acme/widgets#609", CAUSE_OPEN_PR_STALL_NO_REASON, fresh=True)

        run_open_pr_stall_sweep([row])

        from coord.audit import query_audit_log

        result = query_audit_log(
            event_type="open_pr_stall_redispatched", repo="acme/widgets", issue=609,
        )
        assert result["entries"] == []

    @staticmethod
    def _stub_mechanical_config(monkeypatch) -> None:
        """Stand in for :func:`coord.board_doctor_policy.
        _resolve_board_and_config_for_mechanical_action`'s own
        ``resolve_and_load_config`` call, so
        :func:`coord.board_doctor._default_open_pr_stall_review_redispatch`
        can resolve a ``(board, config)`` pair in a test sandbox with no
        real ``coordinator.yml`` on disk."""
        import coord.commands._common as common

        monkeypatch.setattr(
            common, "resolve_and_load_config",
            lambda *a, **k: Config(repos=[], machines=[]),
        )

    def test_review_infra_error_cause_is_auto_dispatched_once(self) -> None:
        row = _row("acme/widgets#620", CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR, fresh=True)
        redispatched: list[str] = []

        report = run_open_pr_stall_sweep(
            [row],
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR: (
                    lambda r: redispatched.append(r.key) or True
                ),
            },
            alert_dispatcher=lambda r: (_ for _ in ()).throw(
                AssertionError("must not page on the first occurrence")
            ),
        )

        assert redispatched == ["acme/widgets#620"]
        assert [d.action for d in report.decisions] == ["auto-dispatch"]

    def test_review_exhausted_cause_is_paged_not_redispatched(self) -> None:
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#621", state=STATE_DONE,
            cause=CAUSE_OPEN_PR_STALL_REVIEW_REDISPATCH_EXHAUSTED, confidence="high",
            evidence=("pr=#25", "review review-621 failed: environmental (disk)"),
            fresh=True,
        )
        paged: list[str] = []

        report = run_open_pr_stall_sweep(
            [row],
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR: lambda r: (_ for _ in ()).throw(
                    AssertionError("must never auto-dispatch an exhausted row")
                ),
            },
            alert_dispatcher=lambda r: paged.append(r.key) or True,
        )

        assert paged == ["acme/widgets#621"]
        assert [d.action for d in report.decisions] == ["alert"]

    def test_default_review_redispatcher_delegates_to_sweep_restage(
        self, monkeypatch,
    ) -> None:
        from coord import board_doctor_permissions

        self._stub_mechanical_config(monkeypatch)
        calls: list[tuple[str, int, str]] = []

        def _fake_restage(repo_name, issue_number, board, config, *, stage):
            calls.append((repo_name, issue_number, stage))
            return {"restaged": True, "detail": "ok"}

        monkeypatch.setattr(board_doctor_permissions, "sweep_restage", _fake_restage)
        row = _row("acme/widgets#622", CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR, fresh=True)

        report = run_open_pr_stall_sweep([row])

        assert calls == [("acme/widgets", 622, "review")]
        assert [d.action for d in report.decisions] == ["auto-dispatch"]

    def test_default_review_redispatcher_reports_a_noop_when_restage_declines(
        self, monkeypatch,
    ) -> None:
        from coord import board_doctor_permissions

        self._stub_mechanical_config(monkeypatch)
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_restage",
            lambda *a, **k: {
                "restaged": False, "detail": "no completed work assignment",
            },
        )
        row = _row("acme/widgets#623", CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR, fresh=True)

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

    def test_default_review_redispatch_records_a_durable_audit_marker_on_success(
        self, monkeypatch,
    ) -> None:
        from coord import board_doctor_permissions

        self._stub_mechanical_config(monkeypatch)
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_restage",
            lambda *a, **k: {"restaged": True, "detail": "ok"},
        )
        row = _row("acme/widgets#624", CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR, fresh=True)

        run_open_pr_stall_sweep([row])

        from coord.audit import query_audit_log

        result = query_audit_log(
            event_type="open_pr_stall_review_redispatched",
            repo="acme/widgets", issue=624,
        )
        assert len(result["entries"]) == 1

    def test_default_review_redispatch_records_nothing_on_a_noop(
        self, monkeypatch,
    ) -> None:
        from coord import board_doctor_permissions

        self._stub_mechanical_config(monkeypatch)
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_restage",
            lambda *a, **k: {
                "restaged": False, "detail": "no completed work assignment",
            },
        )
        row = _row("acme/widgets#625", CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR, fresh=True)

        run_open_pr_stall_sweep([row])

        from coord.audit import query_audit_log

        result = query_audit_log(
            event_type="open_pr_stall_review_redispatched",
            repo="acme/widgets", issue=625,
        )
        assert result["entries"] == []

    def test_default_review_redispatcher_returns_false_when_config_unresolvable(
        self, monkeypatch,
    ) -> None:
        """A config/board load failure (no ``coordinator.yml`` reachable,
        a board read error) must degrade to a no-op, exactly like a
        refused restage — never propagate and crash the sweep tick."""
        import coord.commands._common as common

        monkeypatch.setattr(
            common, "resolve_and_load_config",
            lambda *a, **k: (_ for _ in ()).throw(ConfigError("no coordinator.yml")),
        )
        row = _row("acme/widgets#626", CAUSE_OPEN_PR_STALL_REVIEW_INFRA_ERROR, fresh=True)

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

    def test_ci_rerun_cause_is_auto_dispatched_once(self) -> None:
        row = _row("acme/widgets#640", CAUSE_OPEN_PR_STALL_CI_RERUN, fresh=True)
        reran: list[str] = []

        report = run_open_pr_stall_sweep(
            [row],
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_CI_RERUN: lambda r: reran.append(r.key) or True,
            },
            alert_dispatcher=lambda r: (_ for _ in ()).throw(
                AssertionError("must not page on the first occurrence")
            ),
        )

        assert reran == ["acme/widgets#640"]
        assert [d.action for d in report.decisions] == ["auto-dispatch"]

    def test_ci_rerun_exhausted_cause_is_paged_not_redispatched(self) -> None:
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#639", state=STATE_FAILED,
            cause=CAUSE_OPEN_PR_STALL_CI_RERUN_EXHAUSTED, confidence="high",
            evidence=("pr=#29", "CI failed: checks failed: windows"),
            fresh=True,
        )
        paged: list[str] = []

        report = run_open_pr_stall_sweep(
            [row],
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_CI_RERUN: lambda r: (_ for _ in ()).throw(
                    AssertionError("must never auto-dispatch an exhausted row")
                ),
            },
            alert_dispatcher=lambda r: paged.append(r.key) or True,
        )

        assert paged == ["acme/widgets#639"]
        assert [d.action for d in report.decisions] == ["alert"]

    @staticmethod
    def _stub_mechanical_config_with_repo(monkeypatch) -> None:
        """Like :func:`_stub_mechanical_config` above, but with a real repo
        declared — :func:`coord.board_doctor._default_open_pr_stall_ci_rerun`
        needs ``config.repos`` to resolve the repo's own ``github`` slug for
        the `CiStore` call, unlike the review redispatcher above (which
        never needs a repo lookup at all)."""
        import coord.commands._common as common

        monkeypatch.setattr(
            common, "resolve_and_load_config",
            lambda *a, **k: Config(
                repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[],
            ),
        )

    def test_default_ci_rerun_dispatcher_delegates_to_rerun_failed_for_pr(
        self, monkeypatch,
    ) -> None:
        from coord import board_doctor_permissions
        from coord import ci_store as ci_store_mod

        self._stub_mechanical_config_with_repo(monkeypatch)
        calls: list[tuple[str, int]] = []

        class _FakeCi:
            def rerun_failed_for_pr(self, repo, number):
                calls.append((repo, number))
                return True

        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: _FakeCi())
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_drive_queue_requeue",
            lambda *a, **k: {"requeued": True, "entry_id": 1, "removal": None, "detail": "ok"},
        )
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#641", state=STATE_FAILED,
            cause=CAUSE_OPEN_PR_STALL_CI_RERUN, confidence="high",
            evidence=("pr=#99", "CI failed: checks failed: windows"), fresh=True,
        )

        report = run_open_pr_stall_sweep([row])

        assert calls == [("acme/widgets", 99)]
        assert [d.action for d in report.decisions] == ["auto-dispatch"]

    def test_default_ci_rerun_dispatcher_reports_a_noop_when_rerun_declines(
        self, monkeypatch,
    ) -> None:
        from coord import ci_store as ci_store_mod

        self._stub_mechanical_config_with_repo(monkeypatch)

        class _FakeCi:
            def rerun_failed_for_pr(self, repo, number):
                return False

        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: _FakeCi())
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#642", state=STATE_FAILED,
            cause=CAUSE_OPEN_PR_STALL_CI_RERUN, confidence="high",
            evidence=("pr=#100", "CI failed: checks failed: windows"), fresh=True,
        )

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

    def test_default_ci_rerun_returns_false_when_pr_number_missing(self) -> None:
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#645", state=STATE_FAILED,
            cause=CAUSE_OPEN_PR_STALL_CI_RERUN, confidence="high",
            evidence=("CI failed: checks failed: windows",), fresh=True,
        )

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

    def test_default_ci_rerun_returns_false_when_backend_lacks_rerun_failed_for_pr(
        self, monkeypatch,
    ) -> None:
        from coord import ci_store as ci_store_mod

        self._stub_mechanical_config_with_repo(monkeypatch)

        class _NoRerunCi:
            """Stand-in for a `CiStore` that predates #2252 (`rerun_failed_
            for_pr` is duck-typed — see that method's own docstring)."""

        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: _NoRerunCi())
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#646", state=STATE_FAILED,
            cause=CAUSE_OPEN_PR_STALL_CI_RERUN, confidence="high",
            evidence=("pr=#103", "CI failed: checks failed: windows"), fresh=True,
        )

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

    def test_default_ci_rerun_returns_false_when_config_unresolvable(
        self, monkeypatch,
    ) -> None:
        import coord.commands._common as common

        monkeypatch.setattr(
            common, "resolve_and_load_config",
            lambda *a, **k: (_ for _ in ()).throw(ConfigError("no coordinator.yml")),
        )
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#647", state=STATE_FAILED,
            cause=CAUSE_OPEN_PR_STALL_CI_RERUN, confidence="high",
            evidence=("pr=#104", "CI failed: checks failed: windows"), fresh=True,
        )

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

    def test_default_ci_rerun_records_a_durable_audit_marker_on_success(
        self, monkeypatch,
    ) -> None:
        from coord import board_doctor_permissions
        from coord import ci_store as ci_store_mod

        self._stub_mechanical_config_with_repo(monkeypatch)

        class _FakeCi:
            def rerun_failed_for_pr(self, repo, number):
                return True

        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: _FakeCi())
        monkeypatch.setattr(
            board_doctor_permissions, "sweep_drive_queue_requeue",
            lambda *a, **k: {"requeued": True, "entry_id": 1, "removal": None, "detail": "ok"},
        )
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#643", state=STATE_FAILED,
            cause=CAUSE_OPEN_PR_STALL_CI_RERUN, confidence="high",
            evidence=("pr=#101", "CI failed: checks failed: windows"), fresh=True,
        )

        run_open_pr_stall_sweep([row])

        from coord.audit import query_audit_log

        result = query_audit_log(
            event_type="open_pr_stall_ci_reran", repo="acme/widgets", issue=643,
        )
        assert len(result["entries"]) == 1

    def test_default_ci_rerun_records_nothing_on_a_noop(self, monkeypatch) -> None:
        from coord import ci_store as ci_store_mod

        self._stub_mechanical_config_with_repo(monkeypatch)

        class _FakeCi:
            def rerun_failed_for_pr(self, repo, number):
                return False

        monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: _FakeCi())
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#644", state=STATE_FAILED,
            cause=CAUSE_OPEN_PR_STALL_CI_RERUN, confidence="high",
            evidence=("pr=#102", "CI failed: checks failed: windows"), fresh=True,
        )

        run_open_pr_stall_sweep([row])

        from coord.audit import query_audit_log

        result = query_audit_log(
            event_type="open_pr_stall_ci_reran", repo="acme/widgets", issue=644,
        )
        assert result["entries"] == []

    def test_no_assignment_cause_is_auto_dispatched_once(self) -> None:
        row = _row("acme/widgets#650", CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT, fresh=True)
        adopted: list[str] = []

        report = run_open_pr_stall_sweep(
            [row],
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT: (
                    lambda r: adopted.append(r.key) or True
                ),
            },
            alert_dispatcher=lambda r: (_ for _ in ()).throw(
                AssertionError("must not page on the first occurrence")
            ),
        )

        assert adopted == ["acme/widgets#650"]
        assert [d.action for d in report.decisions] == ["auto-dispatch"]

    def test_no_assignment_unadoptable_cause_is_paged_not_adopted(self) -> None:
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#651", state="unassigned",
            cause=CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_UNADOPTABLE, confidence="high",
            evidence=(
                "pr=#103",
                "no configured machine declares 'acme/widgets' in its repos "
                "— cannot adopt it automatically",
                "branch=issue-651-fix", "title=x",
            ),
            fresh=True,
        )
        paged: list[str] = []

        report = run_open_pr_stall_sweep(
            [row],
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT: lambda r: (_ for _ in ()).throw(
                    AssertionError("must never try to adopt an unadoptable row")
                ),
            },
            alert_dispatcher=lambda r: paged.append(r.key) or True,
        )

        assert paged == ["acme/widgets#651"]
        assert [d.action for d in report.decisions] == ["alert"]

    def test_no_assignment_cross_repo_cause_is_paged_not_adopted(self) -> None:
        """#4455 review: a fork PR is classified
        `CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_CROSS_REPO`, never the adoptable
        cause — proving the sweep's own dispatch map never hands a
        cross-repo row to the adopt action, regardless of a capable
        machine being configured."""
        row = StuckRow(
            queue="drive-queue", key="acme/widgets#652", state="unassigned",
            cause=CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT_CROSS_REPO, confidence="high",
            evidence=(
                "pr=#104",
                "no coord board assignment exists for this PR, and its head "
                "branch is on a fork (isCrossRepository) rather than this "
                "repo's own remote — cannot adopt it automatically",
                "branch=issue-652-fix", "title=x",
            ),
            fresh=True,
        )
        paged: list[str] = []

        report = run_open_pr_stall_sweep(
            [row],
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT: lambda r: (_ for _ in ()).throw(
                    AssertionError("must never try to adopt a cross-repo row")
                ),
            },
            alert_dispatcher=lambda r: paged.append(r.key) or True,
        )

        assert paged == ["acme/widgets#652"]
        assert [d.action for d in report.decisions] == ["alert"]

    @staticmethod
    def _stub_mechanical_config_with_capable_machine(monkeypatch) -> None:
        """Like :func:`_stub_mechanical_config_with_repo` above, but with a
        machine declaring the repo — :func:`coord.board_doctor.
        _default_open_pr_stall_adopt` needs a real, configured machine name
        to build the adopted assignment (#4455)."""
        import coord.commands._common as common

        monkeypatch.setattr(
            common, "resolve_and_load_config",
            lambda *a, **k: Config(
                repos=[Repo(name="acme/widgets", github="acme/widgets")],
                machines=[
                    Machine(name="laptop", host="laptop.tail", repos=["acme/widgets"]),
                ],
            ),
        )

    @staticmethod
    def _no_assignment_row(key: str, pr_number: int, branch: str, title: str) -> StuckRow:
        return StuckRow(
            queue="drive-queue", key=key, state="unassigned",
            cause=CAUSE_OPEN_PR_STALL_NO_ASSIGNMENT, confidence="high",
            evidence=(
                f"pr=#{pr_number}", "no coord board assignment exists for this PR",
                f"branch={branch}", f"title={title}",
            ),
            fresh=True,
        )

    def test_default_adopt_dispatcher_adopts_the_branch_as_a_done_work_assignment(
        self, monkeypatch,
    ) -> None:
        from coord.gates import assignments_for_issue
        from coord.state import build_board

        self._stub_mechanical_config_with_capable_machine(monkeypatch)
        row = self._no_assignment_row(
            "acme/widgets#660", 104, "issue-660-fix", "fix the thing",
        )

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch"]
        adopted = assignments_for_issue(build_board(), "acme/widgets", 660)
        assert len(adopted) == 1
        assert adopted[0].assignment_id == "adopted-acme/widgets-660"
        assert adopted[0].status == "done"
        assert adopted[0].branch == "issue-660-fix"
        assert adopted[0].issue_title == "fix the thing"
        assert adopted[0].review_state == "pending"

        from coord.audit import query_audit_log

        result = query_audit_log(
            event_type="open_pr_stall_adopted", repo="acme/widgets", issue=660,
        )
        assert len(result["entries"]) == 1

    def test_default_adopt_dispatcher_reports_a_noop_when_no_capable_machine(
        self, monkeypatch,
    ) -> None:
        """A row classified adoptable at collect time, but a fresh config
        at dispatch time has no capable machine after all — the dispatcher
        re-checks rather than trusting the classify-time snapshot, and
        degrades to a no-op rather than raising or writing a broken row."""
        import coord.commands._common as common

        monkeypatch.setattr(
            common, "resolve_and_load_config",
            lambda *a, **k: Config(
                repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[],
            ),
        )
        row = self._no_assignment_row(
            "acme/widgets#661", 105, "issue-661-fix", "x",
        )

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

        from coord.gates import assignments_for_issue
        from coord.state import build_board

        assert assignments_for_issue(build_board(), "acme/widgets", 661) == []

    def test_default_adopt_dispatcher_reports_a_noop_when_already_assigned(
        self, monkeypatch,
    ) -> None:
        """A real assignment appears for this (repo, issue) between
        collect and dispatch (e.g. a concurrent ``coord assign`` adopted it
        first) — never write a second, phantom completed row on top."""
        from coord.state import save_board

        self._stub_mechanical_config_with_capable_machine(monkeypatch)
        existing = Assignment(
            machine_name="laptop", repo_name="acme/widgets", issue_number=662,
            issue_title="t", assignment_id="work-662", type="work",
            status="done", branch="issue-662-fix", dispatched_at=1.0,
        )
        save_board(Board(active=[], completed=[existing]))
        row = self._no_assignment_row(
            "acme/widgets#662", 106, "issue-662-fix", "x",
        )

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

        from coord.gates import assignments_for_issue
        from coord.state import build_board

        assignments = assignments_for_issue(build_board(), "acme/widgets", 662)
        assert [a.assignment_id for a in assignments] == ["work-662"]

    def test_default_adopt_dispatcher_reports_a_noop_when_assigned_with_no_branch_yet(
        self, monkeypatch,
    ) -> None:
        """#4463 review: a real work row can finish `status=done` with
        `branch=None` before the #611/#1083 backfill sweep fills it in
        from the pushed branch. That window must still count as "already
        assigned" for ANY branch on this issue — a strict branch-equality
        check would miss it and write a second, phantom completed row
        next to the real one."""
        from coord.state import save_board

        self._stub_mechanical_config_with_capable_machine(monkeypatch)
        existing = Assignment(
            machine_name="laptop", repo_name="acme/widgets", issue_number=665,
            issue_title="t", assignment_id="work-665", type="work",
            status="done", branch=None, dispatched_at=1.0,
        )
        save_board(Board(active=[], completed=[existing]))
        row = self._no_assignment_row(
            "acme/widgets#665", 109, "issue-665-fix", "x",
        )

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

        from coord.gates import assignments_for_issue
        from coord.state import build_board

        assignments = assignments_for_issue(build_board(), "acme/widgets", 665)
        assert [a.assignment_id for a in assignments] == ["work-665"]

    def test_default_adopt_dispatcher_still_adopts_over_a_size_triage_row(
        self, monkeypatch,
    ) -> None:
        """#4463: a `size-triage` row for this issue appears between
        collect and dispatch — e.g. a milestone's pre-start size-triage
        pass finished independently of this sweep. Unlike a real work-like
        row, that must NOT block the re-check: the adopt still goes
        through, landing a SECOND completed row (the size-triage leg
        stays as-is; nothing dedupes across types) rather than reporting a
        false noop that would leave the PR permanently unadoptable."""
        from coord.state import build_board, save_board

        self._stub_mechanical_config_with_capable_machine(monkeypatch)
        size_triage = Assignment(
            machine_name="laptop", repo_name="acme/widgets", issue_number=664,
            issue_title="t", assignment_id="triage-664", type="size-triage",
            status="done", branch="issue-664-size-triage-widget", dispatched_at=1.0,
        )
        save_board(Board(active=[], completed=[size_triage]))
        row = self._no_assignment_row(
            "acme/widgets#664", 108, "issue-664-fix", "x",
        )

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch"]

        from coord.gates import assignments_for_issue

        assignments = assignments_for_issue(build_board(), "acme/widgets", 664)
        assert {a.assignment_id for a in assignments} == {
            "triage-664", "adopted-acme/widgets-664",
        }

    def test_default_adopt_dispatcher_reports_a_noop_when_write_does_not_confirm(
        self, monkeypatch,
    ) -> None:
        """#2096: a reported success must come from an observation taken
        AFTER the write, never the mere absence of an exception from
        `write_board` itself. When the post-write re-read
        (`_default_open_pr_stall_adopt`'s own `read_board()` call) does
        NOT show the adopted row — the write raced with something else,
        or landed on a different copy of the board than this re-read sees
        — this must report `auto-dispatch-noop`, with NO audit row for
        the adopt, rather than claiming a confirmed adopt that may not
        have actually landed."""
        import coord.board_service as board_service_mod
        from coord.models import Board as _Board

        self._stub_mechanical_config_with_capable_machine(monkeypatch)
        monkeypatch.setattr(
            board_service_mod, "read_board", lambda: _Board(active=[], completed=[]),
        )
        row = self._no_assignment_row(
            "acme/widgets#663", 107, "issue-663-fix", "x",
        )

        report = run_open_pr_stall_sweep([row])

        assert [d.action for d in report.decisions] == ["auto-dispatch-noop"]

        from coord.audit import query_audit_log

        result = query_audit_log(
            event_type="open_pr_stall_adopted", repo="acme/widgets", issue=663,
        )
        assert result["entries"] == []


class TestOpenPrStallRedispatchSurvivesHourlyClear:
    """The ONE bounded re-dispatch must still be exactly one in
    production, where the hourly ``coord drive-queue
    sweep`` (:func:`run_sweep` -> :func:`sweep` with
    ``clear_absent_rows=True``) runs between the re-dispatch and the
    re-dispatched leg's next failure — and that full-sweep clear loop
    wipes EVERY board-doctor counter (including namespaced ones written
    by other callers) whose row is absent from ITS OWN current stuck set,
    which this row always is while sitting ``running``/``waiting``
    instead of ``failed``.

    This reproduces that exact sequence end to end: redispatch via the
    REAL default dispatcher (so the real audit-log write happens), run a
    full ``sweep([], clear_absent_rows=True)`` against an otherwise-empty
    stuck set in between (the hourly sweep seeing nothing else stuck,
    exactly as it would while this leg is still running), then confirm
    the row's SECOND reason-less terminal failure is classified
    ``CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED`` and paged — never
    auto-dispatched a second time.
    """

    @staticmethod
    def _config() -> Config:
        return Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[],
        )

    def test_second_occurrence_after_an_intervening_full_sweep_is_still_paged(
        self, monkeypatch,
    ) -> None:
        from coord import board_doctor, board_doctor_permissions

        monkeypatch.setattr(
            board_doctor_permissions, "sweep_drive_queue_requeue",
            lambda *a, **k: {"requeued": True, "entry_id": 1, "removal": None, "detail": "ok"},
        )

        # First occurrence: reason-less terminal failure, classified and
        # auto-dispatched (the REAL default dispatcher, so it records the
        # durable audit marker for real).
        first_rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 20, "title": "x", "headRefName": "issue-610-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": "",
            },
            queue_items=[],
        )
        assert [r.cause for r in first_rows] == [CAUSE_OPEN_PR_STALL_NO_REASON]

        redispatched: list[str] = []
        first_report = run_open_pr_stall_sweep(
            first_rows,
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_NO_REASON: (
                    lambda r: redispatched.append(r.key)
                    or board_doctor._default_open_pr_stall_redispatch(r)
                ),
            },
        )
        assert redispatched == ["acme/widgets#610"]
        assert [d.action for d in first_report.decisions] == ["auto-dispatch"]

        # Between occurrences: the row is now `running`/`waiting`, so it is
        # absent from the hourly sweep's own stuck-row walk. A full
        # `sweep(..., clear_absent_rows=True)` call over an otherwise-empty
        # stuck set reproduces that exactly — this is the call the review
        # identified as wiping the generic convergence counter.
        sweep([], clear_absent_rows=True)

        # Second occurrence: the SAME row, terminally failed again with no
        # reason recorded. The durable audit marker (not the
        # just-cleared convergence counter) is what must now classify it
        # as exhausted.
        second_rows = open_pr_stall_rows(
            self._config(),
            list_open_prs=lambda repo: [
                {"number": 20, "title": "x", "headRefName": "issue-610-fix"},
            ],
            get_drive_queue_entry=lambda repo, issue: {
                "repo_name": repo, "issue_number": issue,
                "state": STATE_FAILED, "last_reason": "",
            },
            queue_items=[],
        )
        assert [r.cause for r in second_rows] == [
            CAUSE_OPEN_PR_STALL_REDISPATCH_EXHAUSTED,
        ]

        paged: list[str] = []
        second_report = run_open_pr_stall_sweep(
            second_rows,
            auto_dispatchers={
                CAUSE_OPEN_PR_STALL_NO_REASON: lambda r: (_ for _ in ()).throw(
                    AssertionError("must never auto-dispatch a second time")
                ),
            },
            alert_dispatcher=lambda r: paged.append(r.key) or True,
        )
        assert paged == ["acme/widgets#610"]
        assert [d.action for d in second_report.decisions] == ["alert"]


# ── #4556: generalize the #2803 stuck-verdict heal to size-triage/review ───


class TestRunStuckFinalizingHealSweep:
    """:func:`run_stuck_finalizing_heal_sweep` is the thin board-doctor
    entry point over :func:`coord.diagnose.sweep_stuck_finalizing_rows` —
    this class only exercises the wiring (board default, dict conversion,
    dry_run passthrough); the heal logic itself is covered in
    ``tests/test_diagnose.py``."""

    @staticmethod
    def _config() -> Config:
        return Config(repos=[Repo(name="acme/widgets", github="acme/widgets")], machines=[])

    def test_converts_each_heal_into_a_plain_dict(self) -> None:
        from coord.diagnose import StuckFinalizingHeal

        def _fake_sweep(board, config, *, now=None, dry_run=False):
            assert board is SENTINEL_BOARD
            assert dry_run is False
            return [
                StuckFinalizingHeal(
                    assignment_id="st1", machine_name="precision",
                    repo_name="acme/widgets", issue_number=40,
                    detail="size-triage leg wedged at status='finalizing'",
                    action="drove status to terminal via mark_notified",
                ),
            ]

        SENTINEL_BOARD = Board(active=[], completed=[])
        results = run_stuck_finalizing_heal_sweep(
            config=self._config(), board=SENTINEL_BOARD, sweep_fn=_fake_sweep,
        )

        assert results == [{
            "repo": "acme/widgets", "issue": 40, "assignment_id": "st1",
            "action": "drove status to terminal via mark_notified",
            "detail": "size-triage leg wedged at status='finalizing'",
        }]

    def test_dry_run_is_threaded_through_to_the_sweep(self) -> None:
        seen: dict = {}

        def _fake_sweep(board, config, *, now=None, dry_run=False):
            seen["dry_run"] = dry_run
            return []

        run_stuck_finalizing_heal_sweep(
            config=self._config(), board=Board(active=[], completed=[]),
            dry_run=True, sweep_fn=_fake_sweep,
        )

        assert seen["dry_run"] is True

    def test_defaults_to_a_fresh_board_when_none_given(self, monkeypatch) -> None:
        built = Board(active=[], completed=[])
        monkeypatch.setattr(
            "coord.board_doctor._build_board_once", lambda: built,
        )
        seen: dict = {}

        def _fake_sweep(board, config, *, now=None, dry_run=False):
            seen["board"] = board
            return []

        run_stuck_finalizing_heal_sweep(config=self._config(), sweep_fn=_fake_sweep)

        assert seen["board"] is built


class TestStuckFinalizingHealResumesSizeTriageDispatch:
    """#4556's own acceptance bar: once the generalized heal drives a
    size-triage leg's `status='finalizing'` row to terminal, the EXISTING
    (unmodified) size-triage-pending park check
    (:func:`size_triage_proceeded_for_entry` /
    :func:`_reclassify_size_triage_proceeded`, #4509) must read it as
    resumable — the drive-queue row this park gated dispatches again,
    with no further board-doctor change needed to make that happen."""

    @staticmethod
    def _parked_entry() -> QueueEntry:
        return QueueEntry(
            repo="acme/widgets", issue=40, position=1, state=STATE_PARKED,
            last_reason=(
                "issue #40 flagged by the preflight size scorer (score 6/1): "
                "3 file(s) declared. A size-triage review is running on "
                "'precision' (review_target='size-triage-40') — retry once "
                "it posts its verdict. [size-triage-pending]"
            ),
        )

    def test_still_parked_while_the_triage_leg_is_finalizing(self, monkeypatch) -> None:
        entry = self._parked_entry()
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: {"assignments": [{
                "review_target": "size-triage-40", "repo_name": "acme/widgets",
                "status": "finalizing",
            }]},
        )

        assert size_triage_proceeded_for_entry(entry) is False

    def test_resumes_once_the_heal_drives_the_leg_to_done(self, monkeypatch) -> None:
        entry = self._parked_entry()
        entries_by_key = {entry.key: entry}
        # The board-doctor heal's own write landed — the size-triage leg's
        # row now reads terminal, exactly as `run_stuck_finalizing_heal_
        # sweep` -> `coord.diagnose.sweep_stuck_finalizing_rows` leaves it.
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: {"assignments": [{
                "review_target": "size-triage-40", "repo_name": "acme/widgets",
                "status": "done",
            }]},
        )

        assert size_triage_proceeded_for_entry(entry) is True

        reclassified = _reclassify_size_triage_proceeded(
            [_row("acme/widgets#40", queue_diagnose.CAUSE_UNKNOWN, fresh=True)],
            entries_by_key,
        )

        assert reclassified[0].cause == CAUSE_SIZE_TRIAGE_PROCEEDED

    def test_the_heal_sweep_itself_is_what_drives_the_leg_to_done(
        self, monkeypatch,
    ) -> None:
        """#4556 review: the test above starts from a board already reading
        `done` — it only shows the park check trusts a terminal row, never
        that the heal is what PRODUCES one. Run the real sweep, through
        :func:`run_stuck_finalizing_heal_sweep`, against a stubbed
        `finalizing` row, and confirm `size_triage_proceeded_for_entry`
        then reads the heal's OWN write as resumable — the heal-to-dispatch
        path end to end, not just the park check in isolation."""
        import time  # noqa: PLC0415

        entry = self._parked_entry()
        entries_by_key = {entry.key: entry}

        now = time.time()
        finalizing = Assignment(
            machine_name="precision", repo_name="acme/widgets",
            issue_number=40, issue_title="t", assignment_id="st-40",
            type="review", status="finalizing",
            review_target="size-triage-40", branch="issue-40-foo",
            dispatched_at=now - 7200, finished_at=now - 7200,
        )
        board = Board(active=[finalizing], completed=[])

        monkeypatch.setattr(
            "coord.state.load_notified",
            lambda: {"st-40": {"event": "completion", "posted_at": now}},
        )
        written: dict = {}
        monkeypatch.setattr(
            "coord.state.mark_notified",
            lambda aid, event, **kw: written.setdefault((aid, event), kw),
        )
        healed_board = Board(active=[], completed=[
            Assignment(
                machine_name="precision", repo_name="acme/widgets",
                issue_number=40, issue_title="t", assignment_id="st-40",
                type="review", status="done",
            ),
        ])
        monkeypatch.setattr("coord.board_service.read_board", lambda: healed_board)

        config = Config(
            repos=[Repo(name="acme/widgets", github="acme/widgets")],
            machines=[],
        )
        healed = run_stuck_finalizing_heal_sweep(config=config, board=board)

        assert [h["assignment_id"] for h in healed] == ["st-40"]
        assert ("st-40", "completion") in written

        # The heal wrote through `mark_notified`, not a board mutation this
        # test can see directly — stand in for the post-heal board read
        # `size_triage_proceeded_for_entry` does via `_fetch_board_payload`,
        # exactly as the heal itself just confirmed via `read_board` above.
        monkeypatch.setattr(
            "coord.commands.drive_queue._fetch_board_payload",
            lambda: {"assignments": [{
                "review_target": "size-triage-40", "repo_name": "acme/widgets",
                "status": "done",
            }]},
        )

        assert size_triage_proceeded_for_entry(entry) is True

        reclassified = _reclassify_size_triage_proceeded(
            [_row("acme/widgets#40", queue_diagnose.CAUSE_UNKNOWN, fresh=True)],
            entries_by_key,
        )

        assert reclassified[0].cause == CAUSE_SIZE_TRIAGE_PROCEEDED


# ── #4564: which roll-pending holders are themselves why the hold extends ──


class TestRollPendingHoldExtenders:
    """`coord.board_doctor.roll_pending_hold_extenders` — pure, read-only
    classification over already-resolved boolean maps (never a board/
    merge-queue fetch of its own — see its own docstring for why)."""

    def test_no_maps_means_nothing_qualifies(self):
        from coord.board_doctor import roll_pending_hold_extenders

        assert roll_pending_hold_extenders(
            ("vimcode#2366", "claude-coordinator#9001"),
        ) == ()

    def test_over_fix_ceiling_qualifies(self):
        from coord.board_doctor import roll_pending_hold_extenders

        assert roll_pending_hold_extenders(
            ("vimcode#2366", "claude-coordinator#9001"),
            over_fix_ceiling={"vimcode#2366": True},
        ) == ("vimcode#2366",)

    def test_merge_attempt_failing_qualifies(self):
        from coord.board_doctor import roll_pending_hold_extenders

        assert roll_pending_hold_extenders(
            ("vimcode#2366", "claude-coordinator#9001"),
            merge_attempt_failing={"claude-coordinator#9001": True},
        ) == ("claude-coordinator#9001",)

    def test_both_extenders_at_once_are_both_named_sorted(self):
        from coord.board_doctor import roll_pending_hold_extenders

        assert roll_pending_hold_extenders(
            ("vimcode#2366", "claude-coordinator#9001"),
            over_fix_ceiling={"vimcode#2366": True},
            merge_attempt_failing={"claude-coordinator#9001": True},
        ) == ("claude-coordinator#9001", "vimcode#2366")

    def test_a_row_not_in_holders_is_never_named_even_if_it_qualifies(self):
        """The holders list is the whole scope — a row that happens to be
        over its fix ceiling or merge-failing but is NOT currently
        occupying a slot has nothing to do with a roll-pending hold at
        all."""
        from coord.board_doctor import roll_pending_hold_extenders

        assert roll_pending_hold_extenders(
            ("vimcode#2366",),
            over_fix_ceiling={"some-other-repo#1": True},
        ) == ()

    def test_false_values_do_not_qualify(self):
        from coord.board_doctor import roll_pending_hold_extenders

        assert roll_pending_hold_extenders(
            ("vimcode#2366",),
            over_fix_ceiling={"vimcode#2366": False},
            merge_attempt_failing={"vimcode#2366": False},
        ) == ()
